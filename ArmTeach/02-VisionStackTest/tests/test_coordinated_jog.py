"""Protocol/loaded-servo doubles. These are not physical accuracy evidence."""
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'pi-recovery'))
from precise_jog import PreciseJog,frame
from framed_socket import FramedMyCobotSocket


class CoordinatedTests(unittest.TestCase):
    def setUp(self):
        self.server=PreciseJog(Mock(),Mock())
        self.pos=[2048]*6
        self.goals=[2048,2038,2058,2034,2048,2048]
        self.bias=[g-p for g,p in zip(self.goals,self.pos)]
        self.writes=[];self.now=0.
        self.server.group.clock=lambda:self.now
        self.server.read=self.read
        self.server.write_goal=self.write

    def read(self,joint,address,size=1):
        i=joint-1
        memory=bytearray(90)
        memory[18]=4;memory[82]=50;memory[83]=1
        memory[40]=1;memory[41]=1
        memory[42:44]=self.goals[i].to_bytes(2,'little')
        memory[46]=1
        memory[56:58]=self.pos[i].to_bytes(2,'little')
        memory[63]=30
        memory[67:69]=(self.pos[i]+self.bias[i]).to_bytes(2,'little')
        return bytes(memory[address:address+size])

    def write(self,joint,goal,speed,acc):
        self.writes.append((joint,goal,speed,acc))
        i=joint-1;self.goals[i]=goal
        self.pos[i]=goal-self.bias[i]

    def begin(self,deltas):
        target=[p+d for p,d in zip(self.pos,deltas)]
        return self.server.group.begin(self.pos[:],target)

    def advance(self,elapsed=.2):
        self.now+=elapsed
        return self.server.group.advance()

    def test_begin_and_capability_are_read_only(self):
        self.assertEqual(self.server.handle(frame(7)),frame(7,b'\x00\x06'))
        self.assertEqual(len(self.begin([0,8,-16,9,0,0])),30)
        self.assertEqual(self.writes,[])
        self.assertTrue(self.server.has_motion)

    def test_client_roundtrip_polarity_payload_and_completion(self):
        client=object.__new__(FramedMyCobotSocket);client.lock=threading.Lock()
        requests=[]
        client._write=lambda payload,method:requests.append(payload)
        client._read=lambda op,method:self.server.handle(requests[-1])
        self.assertEqual(client.coordinated_version(),6)
        info=client.coordinated_begin([0]*6,[0,.8,-1.2,.8,0,0])
        self.assertEqual(info['holding_goals'],self.goals)
        for _ in range(20):
            self.now+=.2
            result=client.coordinated_advance()
        self.assertTrue(result['goal_sent'])
        self.assertEqual(result['correction_counts'],[0]*6)
        self.assertEqual(self.pos,[2048,2039,2034,2039,2048,2048])
        self.assertEqual(client.coordinated_finish(),1)
        self.assertFalse(self.server.has_motion)

    def test_partial_stop_failure_still_attempts_other_touched_axes(self):
        self.begin([0,10,-10,0,0,0]);self.advance()
        original=self.server.position
        def fail(j):
            if j==2:raise TimeoutError('unreachable servo')
            return original(j)
        self.server.position=fail
        before=len(self.writes)
        with self.assertRaisesRegex(RuntimeError,'STOP not acknowledged'):
            self.server.stop()
        self.assertEqual([x[0] for x in self.writes[before:]],[3])

    def test_coordinated_progress_preserves_each_holding_offset_and_untouched_joints(self):
        origins=self.pos[:];goals=self.goals[:];delta=[0,8,-16,9,0,0]
        self.begin(delta)
        for _ in range(20):self.advance()
        self.assertEqual(self.pos,[p+d for p,d in zip(origins,delta)])
        self.assertEqual(self.goals,[g+d for g,d in zip(goals,delta)])
        self.assertEqual({w[0] for w in self.writes},{2,3,4})
        self.assertTrue(all(w[2:]==(50,1) for w in self.writes))
        self.server.group.finish()
        count=len(self.writes);self.server.stop()
        self.assertEqual(len(self.writes),count)

    def test_delayed_packet_does_not_jump_to_final_goal(self):
        self.begin([0,30,-15,0,0,0]);self.advance(50)
        self.assertLessEqual(abs(self.pos[1]-2048),2)
        self.assertLessEqual(abs(self.pos[2]-2048),1)

    def test_stop_freezes_only_progress_and_preserves_load_bias(self):
        self.begin([0,30,-15,0,0,0])
        for _ in range(4):self.advance()
        before=self.pos[:];bias=self.bias[:]
        self.server.stop()
        self.assertEqual(self.pos,before)
        self.assertEqual([g-p for g,p in zip(self.goals,self.pos)],bias)
        self.assertFalse(self.server.has_motion)

    def test_native_stop_sentinel_never_commands_zero_or_unchanged_axes(self):
        self.pos=[3500,2400,1600,2100,2000,1400]
        self.goals=[2048]*6;self.bias=[0,-13,6,-13,-1,-4]
        read=self.server.read
        def sentinel(j,a,n=1):
            if a==40 and n==8:return b'\x01\x00\x00\x08'+bytes(4)
            return read(j,a,n)
        self.server.read=sentinel
        self.begin([0,0,10,0,0,0]);self.advance()
        self.assertEqual([x[0] for x in self.writes],[3])
        self.assertEqual(self.writes[0][1],1607)
        self.assertEqual(self.pos[2],1601)

    def test_invalid_internal_holding_target_blocks_without_writes(self):
        read=self.server.read
        def invalid(j,a,n=1):
            data=bytearray(read(j,a,n))
            if a==56 and n==13:data[11:13]=(6000).to_bytes(2,'little')
            return bytes(data)
        self.server.read=invalid
        with self.assertRaisesRegex(RuntimeError,'internal target'):self.begin([0,10,0,0,0,0])
        self.assertEqual(self.writes,[])

    def test_recorded_boot_zero_goal_uses_actual_holding_target_without_zero_move(self):
        # Real J1 packet: torque=1, acc/goal/time/speed=0, position=3863,
        # internal holding target=3862. A boot value is not a pending 0 goal.
        self.pos=[3863,2553,1562,2149,2020,1535]
        self.goals=[0]*6;self.bias=[-1,-10,6,-13,-1,0]
        read=self.server.read
        def boot(j,a,n=1):
            if a==40 and n==8:return b'\x01'+bytes(7)
            if a==42 and n==2:return self.goals[j-1].to_bytes(2,'little')
            return read(j,a,n)
        self.server.read=boot
        result=self.begin([-1,0,0,0,0,0])
        self.assertEqual(result[-6:],bytes([1]*6))
        self.assertEqual(self.writes,[])
        self.advance()
        self.assertEqual(self.writes,[(1,3861,50,1)])
        self.assertEqual(self.pos,[3862,2553,1562,2149,2020,1535])

    def test_zero_goal_is_not_boot_if_speed_zero_means_maximum_or_command_active(self):
        for field in ('phase','acceleration','time','speed'):
            with self.subTest(field=field):
                self.setUp();self.goals=[0]*6;read=self.server.read
                def active(j,a,n=1):
                    if a==18 and field=='phase':return b'\x0c'
                    if a==40 and n==8:
                        data=bytearray(b'\x01'+bytes(7))
                        if field=='acceleration':data[1]=1
                        elif field=='time':data[4]=1
                        elif field=='speed':data[6]=50
                        return bytes(data)
                    return read(j,a,n)
                self.server.read=active
                with self.assertRaisesRegex(RuntimeError,'internal target'):
                    self.begin([1,0,0,0,0,0])
                self.assertEqual(self.writes,[])

    def test_large_delta_stale_pose_off_torque_moving_or_temperature_reject_before_write(self):
        for case in ('large','stale','torque','moving','temperature'):
            with self.subTest(case=case):
                self.setUp();read=self.server.read
                def modified(j,a,n=1):
                    value=bytearray(read(j,a,n))
                    if a==40 and case=='torque':value[0]=0
                    if a==56 and n==13 and case=='moving':value[10]=1
                    if a==56 and n==13 and case=='temperature':value[7]=70
                    return bytes(value)
                self.server.read=modified
                expected=self.pos[:];target=self.pos[:];target[1]+=36 if case=='large' else 10
                if case=='stale':expected[2]+=3
                with self.assertRaises((RuntimeError,ValueError)):
                    self.server.group.begin(expected,target)
                self.assertEqual(self.writes,[])

    def test_other_motion_is_rejected_while_group_is_active(self):
        self.begin([0,10,0,0,0,0])
        self.assertEqual(self.server.handle(frame(6,bytes([1,1,10])))[8],1)
        self.assertEqual(self.writes,[])

    def test_goal_tampering_and_uncommanded_axis_drift_are_rejected(self):
        self.begin([0,10,0,0,0,0]);self.goals[3]+=1
        with self.assertRaisesRegex(RuntimeError,'outside'):self.advance()
        self.server.stop();self.setUp();self.begin([0,10,0,0,0,0]);self.pos[4]+=5
        with self.assertRaisesRegex(RuntimeError,'interval'):self.advance()

    def test_lost_ack_stops_touched_axes_without_replaying_increment(self):
        self.begin([0,10,-10,0,0,0])
        original=self.server.write_goal;failed=[False]
        def lose_ack(j,g,s,a):
            original(j,g,s,a)
            if not failed[0]:failed[0]=True;raise TimeoutError('ACK lost')
        self.server.write_goal=lose_ack;self.now=.2
        reply=self.server.handle(frame(9))
        self.assertEqual(reply[8],1)
        self.assertFalse(self.server.has_motion)
        self.assertEqual([w[0] for w in self.writes],[2,2])
        self.assertEqual(self.writes[0][1],self.writes[1][1])

    def test_recorded_j3_jump_never_causes_goals_beyond_requested_endpoint(self):
        # Hardware trace: J3 stayed at 1241 while its goal fell from 1247 to
        # 1238, then jumped to 1231 at goal 1237. Replay only that observed
        # response, not an assumption of smooth one-count servo movement.
        self.pos=[3591,2397,1241,2021,2067,1352]
        self.goals=[3587,2379,1247,2008,2066,1348]
        self.bias=[g-p for g,p in zip(self.goals,self.pos)]
        def recorded(j,g,s,a):
            self.writes.append((j,g,s,a));self.goals[j-1]=g
            if j==3 and g<=1237:self.pos[2]=1231
        self.server.write_goal=recorded
        original_goals=self.goals[:];delta=[-2,-6,-10,-4,0,-2]
        self.begin(delta)
        with self.assertRaisesRegex(RuntimeError,'bounded final target'):
            for _ in range(100):self.advance()
        self.assertEqual(self.pos[2],1231)
        self.assertEqual(min(w[1] for w in self.writes if w[0]==3),1237)
        for j,g,_,_ in self.writes:
            self.assertLessEqual(original_goals[j-1]+delta[j-1],g)
            self.assertLessEqual(g,original_goals[j-1])
        self.assertTrue(all(w[0] in (1,2,3,4,6) for w in self.writes))

    def test_no_response_stops_without_extra_goal_and_stop_cancels_pending_goal(self):
        def frozen(j,g,s,a):
            self.writes.append((j,g,s,a));self.goals[j-1]=g
        self.server.write_goal=frozen
        goals=self.goals[:];self.begin([0,-10,0,0,0,0])
        with self.assertRaisesRegex(RuntimeError,'bounded final target'):
            for _ in range(90):self.advance()
        self.assertEqual(self.goals[1],goals[1]+self.server.group.increments[1])
        self.assertEqual(self.goals[1],goals[1]-10)
        self.assertEqual(len(self.writes),10)
        self.server.stop()
        self.assertEqual(self.goals,goals)
        self.assertFalse(self.server.has_motion)

    def test_moving_feedback_does_not_deadlock_nominal_path_or_expand_endpoint(self):
        def frozen(j,g,s,a):self.goals[j-1]=g;self.writes.append((j,g,s,a))
        self.server.write_goal=frozen
        self.begin([0,10,0,0,0,0])
        for _ in range(4):self.advance()
        read=self.server.read
        def moving(j,a,n=1):
            if a==66:return b'\x01'
            data=bytearray(read(j,a,n))
            if a==56 and n==13:data[10]=1
            return bytes(data)
        self.server.read=moving
        for _ in range(10):self.advance()
        self.assertEqual(self.server.group.stage,10)
        self.assertEqual(self.goals[1],self.server.group.goals[1]+10)
        self.assertEqual(len(self.writes),10)
        with self.assertRaisesRegex(RuntimeError,'still moving'):self.server.group.finish()
        self.server.read=read
        before=list(self.writes)
        with self.assertRaisesRegex(RuntimeError,'bounded final target'):self.advance(50)
        self.assertEqual(self.writes,before)

    def test_stalled_axis_does_not_drive_other_axes_to_their_endpoint(self):
        original=self.server.write_goal
        def uneven(j,g,s,a):
            if j==2:self.goals[1]=g;self.writes.append((j,g,s,a))
            else:original(j,g,s,a)
        self.server.write_goal=uneven
        self.begin([0,-6,-10,-4,0,0])
        with self.assertRaisesRegex(RuntimeError,'bounded final target'):
            for _ in range(100):self.advance()
        self.assertEqual(self.pos[1],2048)
        self.assertLessEqual(2048-self.pos[2],2)
        self.assertLessEqual(2048-self.pos[3],2)
        self.assertFalse(self.server.group.increments==self.server.group.deltas)
        self.assertEqual(self.server.group.increments[1],-6)

    def test_recorded_fast_j3_freezes_while_j2_uses_only_its_remaining_nominal_goal(self):
        # 14:32 hardware: J3 moved four counts after four nominal counts,
        # while J2/J4 did not move. Later J3 received nine and moved eight;
        # that continued J3 advance caused the height failure. Replay the
        # first observed response and require J3 writes to stop there.
        self.pos=[3863,2554,1562,2149,2020,1535]
        self.goals=[3862,2543,1568,2136,2019,1535]
        self.bias=[g-p for g,p in zip(self.goals,self.pos)]
        def recorded(j,g,s,a):
            self.writes.append((j,g,s,a));self.goals[j-1]=g
            if j==3 and g<=1564:self.pos[2]=1558
        self.server.write_goal=recorded
        self.begin([-1,-10,-18,-8,0,-1])
        with self.assertRaisesRegex(RuntimeError,'J[24].*bounded final target'):
            for _ in range(100):self.advance()
        self.assertEqual(min(w[1] for w in self.writes if w[0]==3),1564)
        self.assertEqual(self.goals[1],2533)
        self.assertEqual(self.goals[3],2128)
        self.assertEqual(self.pos[1],2554)

    def test_lagging_axis_can_catch_up_without_frozen_one_count_barrier(self):
        calls=[]
        def threshold(j,g,s,a):
            self.writes.append((j,g,s,a));self.goals[j-1]=g
            desired=g-self.bias[j-1]
            minimum=5 if j==2 else 3
            if abs(desired-self.pos[j-1])>=minimum:self.pos[j-1]=desired
            calls.append(self.pos[:])
        self.server.write_goal=threshold
        self.begin([0,-10,-18,-9,0,0])
        for _ in range(70):
            self.advance()
            if self.server.group.increments==self.server.group.deltas:
                break
        self.server.group.finish()
        # This is a behavioral double, not a prediction of the real motor.
        self.assertEqual(self.pos,[2048,2038,2030,2039,2048,2048])
        self.assertTrue(all(abs(q[2]-2048)<=18 for q in calls))

    def test_paused_axis_does_not_spend_stale_clock_credit_in_a_burst(self):
        self.begin([0,10,10,0,0,0])
        self.advance()
        before=len(self.writes)
        for _ in range(20):self.advance(.001)
        self.assertEqual(len(self.writes),before)

    def test_quantized_servos_can_finish_a_finite_path_without_one_count_barrier(self):
        def quantized(j,g,s,a):
            self.writes.append((j,g,s,a));self.goals[j-1]=g
            desired=g-self.bias[j-1]
            if abs(desired-self.pos[j-1])>=3:self.pos[j-1]=desired
        self.server.write_goal=quantized
        self.begin([0,-12,-18,-9,0,0])
        for _ in range(40):self.advance()
        self.server.group.finish()
        self.assertEqual(self.pos,[2048,2036,2030,2039,2048,2048])
        self.assertEqual(self.server.group.increments,[0,-12,-18,-9,0,0])

    def test_overshoot_is_not_chased_with_reversing_corrections(self):
        self.begin([0,10,0,0,0,0])
        for _ in range(12):self.advance()
        self.pos[1]=2061
        before=list(self.writes)
        with self.assertRaisesRegex(RuntimeError,'overshot'):
            for _ in range(5):self.advance()
        self.assertEqual(self.writes,before)

    def test_temperature_rise_blocks_advance_before_next_goal(self):
        self.begin([0,10,0,0,0,0]);read=self.server.read
        def hot(j,a,n=1):
            data=bytearray(read(j,a,n))
            if a==56 and n==13 and j==2:data[7]=60
            return bytes(data)
        self.server.read=hot
        with self.assertRaisesRegex(RuntimeError,'temperature'):self.advance()
        self.assertEqual(self.writes,[])

    def test_unverified_speed_scale_blocks_before_writes(self):
        read=self.server.read
        self.server.read=lambda j,a,n=1:b'\x00' if a==82 else read(j,a,n)
        with self.assertRaisesRegex(RuntimeError,'speed scale'):self.begin([0,5,0,0,0,0])
        self.assertEqual(self.writes,[])

    def test_normal_speed_units_use_one_without_reconfiguring_phase(self):
        read=self.server.read
        self.server.read=lambda j,a,n=1:b'\x00' if a==18 else read(j,a,n)
        self.begin([0,5,0,0,0,0]);self.advance()
        self.assertTrue(self.writes)
        self.assertTrue(all(w[2:]==(1,1) for w in self.writes))

    def test_xy1_server_or_corrupt_correction_reply_are_not_accepted(self):
        client=object.__new__(FramedMyCobotSocket)
        client._precise=Mock(return_value=b'\x01')
        with self.assertRaisesRegex(RuntimeError,'XY6'):client.coordinated_version()
        client._precise.return_value=b'\x04'
        with self.assertRaisesRegex(RuntimeError,'XY6'):client.coordinated_version()
        client._precise.return_value=b'\x05'
        with self.assertRaisesRegex(RuntimeError,'XY6'):client.coordinated_version()
        client._precise.return_value=bytes(13)+bytes([1,0,0,0,0,0])
        with self.assertRaisesRegex(ConnectionError,'추가 보정'):client.coordinated_advance()


if __name__=='__main__':unittest.main()
