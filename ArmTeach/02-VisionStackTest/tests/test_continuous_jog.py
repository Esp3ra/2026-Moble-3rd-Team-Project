import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock,patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'pi-recovery'))
from precise_jog import PreciseJog,frame
from framed_socket import FramedMyCobotSocket
from joint_encoder import POLARITY
from robot import RobotAdapter


class ContinuousProtocolTests(unittest.TestCase):
    def setUp(self):
        self.positions=[2048]*6;self.goals=[2048]*6;self.moving=[0]*6
        self.server=PreciseJog(Mock(),Mock())
        self.now=0.;self.server.clock=lambda:self.now
        def read(j,a,n=1):
            return {18:b'\x04',82:b'\x32',83:b'\x01',40:b'\x01',33:b'\x00',41:b'\x01',44:bytes(4),
                    42:self.goals[j-1].to_bytes(2,'little'),
                    67:self.goals[j-1].to_bytes(2,'little'),
                    56:self.positions[j-1].to_bytes(2,'little'),66:bytes([self.moving[j-1]])}[a]
        def write(j,g,s,a):self.goals[j-1]=g
        self.server.read=Mock(side_effect=read)
        self.server.write_goal=Mock(side_effect=write)
        self.client=object.__new__(FramedMyCobotSocket)
        self.requests=[];self.client.lock=threading.Lock()
        self.client._write=lambda request,method:self.requests.append(request)
        self.client._read=lambda op,method:self.server.handle(self.requests[-1])

    def test_all_twelve_directions_update_while_moving_without_intermediate_stop(self):
        for j in range(1,7):
            for direction in (0,1):
                self.setUp()
                sign=POLARITY[j-1]*(1 if direction else -1)
                self.goals[j-1]=2042  # Preserve a nonzero holding offset once.
                self.client.manual_stream(joint_id=j,direction=direction,lead=1.5)
                self.moving[j-1]=1
                for travel in (1,2,3):
                    self.now+=.2
                    self.positions[j-1]=2048+sign*travel
                    self.client.manual_stream(joint_id=j,direction=direction,lead=1.5)
                    self.assertEqual(self.goals[j-1],2042+sign*int(1+self.now*.5*4096/360))
                self.assertEqual([call.args[0] for call in self.server.write_goal.call_args_list],[j]*4)
                self.assertTrue(all(call.args[2:]==(50,1) for call in self.server.write_goal.call_args_list))
                self.assertEqual(sum(call.args==(j,66) for call in self.server.read.call_args_list),1)
                self.client.precise_stop()
                self.assertEqual(self.goals[j-1],2042+sign*3)
                self.assertIsNone(self.server.active);self.assertIsNone(self.server.stream)
                for other in range(6):
                    if other!=j-1:self.assertEqual(self.goals[other],2048)

    def test_blocked_axis_does_not_accumulate_goals(self):
        for _ in range(80):
            self.now+=.2
            self.client.manual_stream(joint_id=2,direction=1,lead=1.5)
        self.assertEqual(self.goals[1],2031)
        self.assertTrue(all(call.args[1]>=2031 for call in self.server.write_goal.call_args_list))
        count=self.server.write_goal.call_count
        self.now+=60
        self.client.manual_stream(joint_id=2,direction=1,lead=1.5)
        self.assertEqual(self.server.write_goal.call_count,count)
        self.client.precise_stop()
        self.assertEqual(self.server.write_goal.call_args.args,(2,2048,50,1))

    def test_recorded_stop_rebase_would_command_opposite_direction_and_is_removed(self):
        # 14:49:52 J2 actual=2554, internal=2543. Old code sent 2553,
        # releasing the holding bias; actual moved to 2564 (opposite +).
        self.positions[1]=2554;self.goals[1]=2048
        original=self.server.read.side_effect
        def stopped(j,a,n=1):
            if a==41:return b'\x00'
            if a==67:return (2543).to_bytes(2,'little')
            return original(j,a,n)
        self.server.read.side_effect=stopped
        self.client.manual_stream(joint_id=2,direction=1,lead=1.5)
        self.server.write_goal.assert_called_once_with(2,2542,50,1)
        self.client.precise_stop()
        self.assertEqual(self.server.write_goal.call_args.args,(2,2543,50,1))

    def test_boot_zero_preserves_nonzero_internal_target(self):
        self.positions[1]=1985;self.goals[1]=0;original=self.server.read.side_effect
        def boot(j,a,n=1):
            if a==41:return b'\x00'
            if a==67:return (1979).to_bytes(2,'little')
            return original(j,a,n)
        self.server.read.side_effect=boot
        self.client.manual_stream(joint_id=2,direction=1,lead=1.5)
        self.server.write_goal.assert_called_once_with(2,1978,50,1)

    def test_unsettled_internal_target_or_unknown_speed_blocks_before_write(self):
        for address,value in [(67,(2100).to_bytes(2,'little')),(82,b'\x01'),(83,b'\x00')]:
            self.setUp();read=self.server.read.side_effect
            self.server.read.side_effect=lambda j,a,n=1:value if a==address else read(j,a,n)
            with self.assertRaises(RuntimeError):self.client.manual_stream(joint_id=2,direction=1,lead=1.5)
            self.server.write_goal.assert_not_called()

    def test_normal_speed_scale_uses_raw_one_and_never_reconfigures_servo(self):
        read=self.server.read.side_effect
        self.server.read.side_effect=lambda j,a,n=1:b'\x00' if a==18 else read(j,a,n)
        self.client.manual_stream(joint_id=2,direction=1,lead=1.5)
        self.server.write_goal.assert_called_once_with(2,2047,1,1)

    def test_encoder_jitter_never_reverses_goal_and_stop_is_not_feedback_rebase(self):
        self.goals[3]=2034
        for pos in (2048,2047,2048,2046):
            self.now+=.2
            self.positions[3]=pos
            self.client.manual_stream(joint_id=4,direction=1,lead=2.)
        values=[call.args[1] for call in self.server.write_goal.call_args_list]
        self.assertEqual(values,sorted(set(values),reverse=True))
        self.client.precise_stop()
        self.assertEqual(self.goals[3],2032)  # current 2046 + original offset -14

    def test_axis_direction_lead_changes_require_stop(self):
        for j,d,lead in ((3,1,1.5),(2,0,1.5),(2,1,2.)):
            self.setUp();self.client.manual_stream(joint_id=2,direction=1,lead=1.5)
            with self.assertRaisesRegex(RuntimeError,'Stop before'):
                self.client.manual_stream(joint_id=j,direction=d,lead=lead)
            self.assertTrue(all(call.args[0]==2 for call in self.server.write_goal.call_args_list))
            self.assertIsNone(self.server.active)

    def test_joint_limit_and_external_goal_change_stop_without_another_target(self):
        self.positions[0]=136;self.goals[0]=136 # J1 approximately +168 degrees
        with self.assertRaisesRegex(RuntimeError,'Joint limit'):
            self.client.manual_stream(joint_id=1,direction=1,lead=1.5)
        self.server.write_goal.assert_not_called()
        self.setUp();self.client.manual_stream(joint_id=2,direction=1,lead=1.5)
        self.goals[1]-=4
        with self.assertRaisesRegex(RuntimeError,'outside'):
            self.client.manual_stream(joint_id=2,direction=1,lead=1.5)
        self.assertEqual(self.server.write_goal.call_count,2) # initial + STOP only

    def test_lost_ack_stops_same_axis_once_without_retransmitting_goal(self):
        self.server.write_goal.side_effect=[TimeoutError('lost ACK'),None]
        with self.assertRaisesRegex(RuntimeError,'lost ACK'):
            self.client.manual_stream(joint_id=3,direction=0,lead=1.5)
        self.assertEqual([c.args for c in self.server.write_goal.call_args_list],[(3,2047,50,1),(3,2048,50,1)])

    def test_old_server_is_rejected_before_stream(self):
        self.client._precise=Mock(return_value=b'\x03')
        with self.assertRaisesRegex(RuntimeError,'v8'):self.client.precise_version()
        self.server.write_goal.assert_not_called()

    def test_torque_mode_initial_motion_and_overshoot_do_not_allow_extra_target(self):
        for address,value in ((40,b'\x00'),(33,b'\x01'),(66,b'\x01')):
            self.setUp();read=self.server.read.side_effect
            self.server.read.side_effect=lambda j,a,n=1: value if a==address else read(j,a,n)
            with self.assertRaises(RuntimeError):
                self.client.manual_stream(joint_id=1,direction=1,lead=1.5)
            self.server.write_goal.assert_not_called()
        self.setUp();self.client.manual_stream(joint_id=2,direction=1,lead=1.5)
        self.positions[1]=2010 # Unexpected motion beyond last goal 2031.
        with self.assertRaisesRegex(RuntimeError,'exceeded'):
            self.client.manual_stream(joint_id=2,direction=1,lead=1.5)
        self.assertEqual(self.server.write_goal.call_count,2) # first goal + STOP

    def test_clock_caps_target_rate_even_when_feedback_follows_instantly(self):
        self.client.manual_stream(joint_id=2,direction=1,lead=1.5)
        for _ in range(20):
            self.positions[1]=self.goals[1]
            self.now+=.1
            self.client.manual_stream(joint_id=2,direction=1,lead=1.5)
        self.assertLessEqual(2048-self.goals[1],int(1+self.now*.5*4096/360))
        self.assertGreater(2048-self.goals[1],9)
        previous=self.goals[1]
        self.now+=8
        self.positions[1]=previous
        self.client.manual_stream(joint_id=2,direction=1,lead=1.5)
        self.assertLessEqual(previous-self.goals[1],2) # no eight-second catch-up


class ContinuousRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.arm=RobotAdapter();self.arm.connect();self.arm.hold()
        self.arm.prepare_fine_jog();self.held=threading.Event();self.held.set()
    def tearDown(self):self.arm.disconnect()
    def run_hold(self,axis=1,direction=1,alive=lambda:True):
        return self.arm.jog_continuous(axis,direction,None,self.held.is_set,alive,lead=1.5)

    def test_stream_does_not_wait_for_stationary_state_and_release_stops_once(self):
        timer=threading.Timer(.45,self.held.clear);timer.start()
        state=self.run_hold();timer.join()
        actions=self.arm.actions
        stream=[a for a in actions if a[0]=='manual_stream']
        self.assertGreaterEqual(len(stream),3)
        self.assertTrue(all(a[1:3]==(2,1) for a in stream))
        self.assertGreater(state['angles'][1],.4)
        self.assertEqual(state['moving'],0)
        self.assertEqual(sum(a[0]=='stop' for a in actions),1)
        self.assertFalse(any(a[0] in ('manual_step','hold_target','move_angles','gripper_stop') for a in actions))
        count=len(actions);time.sleep(.12);self.assertEqual(len(actions),count)

    def test_release_before_start_no_target(self):
        self.held.clear();self.run_hold()
        self.assertFalse(any(a[0]=='manual_stream' for a in self.arm.actions))

    def test_j4_temperature_at_70_stops_stream_and_never_resumes(self):
        original=self.arm.robot.manual_stream
        def heat(**kwargs):
            result=original(**kwargs)
            self.arm.robot.get_servo_temps=lambda:[30,30,30,70,30,30]
            return result
        with patch.object(self.arm.robot,'manual_stream',side_effect=heat),self.assertRaisesRegex(RuntimeError,'J4.*70'):
            self.run_hold()
        self.assertTrue(self.arm.last_stop['arm_acknowledged'])
        self.assertTrue(self.arm.fine_jog.closed.is_set())
        self.assertTrue(self.arm.cancel.is_set())
        count=len(self.arm.actions);time.sleep(.12)
        self.assertEqual(len(self.arm.actions),count)
        self.assertFalse(any(a[0] in ('release','gripper_stop') for a in self.arm.actions))

    def test_j4_temperature_below_70_allows_explicit_held_motion(self):
        self.arm.robot.get_servo_temps=lambda:[30,30,30,69,30,30]
        self.arm.fine_jog.query('temps')
        timer=threading.Timer(.35,self.held.clear);timer.start()
        try:self.run_hold()
        finally:timer.cancel()
        self.assertTrue(any(a[0]=='manual_stream' for a in self.arm.actions))
        self.assertIsNone(self.arm.fine_jog.fault)

    def test_other_axis_motion_stops_before_second_target(self):
        original=self.arm.robot.manual_stream
        def drift(**kwargs):
            result=original(**kwargs);self.arm.robot.q[4]=.7;return result
        with patch.object(self.arm.robot,'manual_stream',side_effect=drift),self.assertRaisesRegex(RuntimeError,'J5'):
            self.run_hold()
        self.assertEqual(sum(a[0]=='manual_stream' for a in self.arm.actions),1)
        self.assertTrue(self.arm.last_stop['arm_acknowledged'])

    def test_release_during_delayed_reply_never_sends_next_goal(self):
        original=self.arm.robot.get_angles
        def slow():time.sleep(.15);return original()
        timer=threading.Timer(.04,self.held.clear);timer.start()
        with patch.object(self.arm.robot,'get_angles',side_effect=slow):self.run_hold()
        timer.join()
        self.assertLessEqual(sum(a[0]=='manual_stream' for a in self.arm.actions),1)

    def test_ui_heartbeat_loss_stops_after_first_stream(self):
        with self.assertRaisesRegex(RuntimeError,'화면 응답'):
            self.run_hold(alive=lambda:not any(a[0]=='manual_stream' for a in self.arm.actions))
        self.assertEqual(sum(a[0]=='manual_stream' for a in self.arm.actions),1)
        self.assertTrue(self.arm.last_stop['arm_acknowledged'])

    def test_late_complete_ack_stops_without_latching_or_automatic_resume(self):
        original=self.arm.robot.manual_stream
        def delayed(**kwargs):
            result=original(**kwargs);time.sleep(.55);return result
        with patch.object(self.arm.robot,'manual_stream',side_effect=delayed):
            result=self.run_hold()
        self.assertIn('다음 누름 가능',result['manual_pause'])
        self.assertIsNone(self.arm.fine_jog.fault)
        self.assertFalse(self.arm.fine_jog.closed.is_set())
        self.assertEqual(sum(a[0]=='manual_stream' for a in self.arm.actions),1)
        self.assertEqual(result['moving'],0)
        self.assertTrue(self.arm.last_stop['arm_acknowledged'])

    def test_lost_connection_cannot_be_soft_recovered(self):
        with patch.object(self.arm.robot,'manual_stream',side_effect=ConnectionError('reply lost')),self.assertRaises(ConnectionError):
            self.run_hold()
        self.assertTrue(self.arm.fine_jog.closed.is_set())

    def test_returned_j4_does_not_latch_because_j5_is_only_in_warning_band(self):
        # Reproduce 15:13 GUI trace: J4 -0.79 -> -0.09, J5 cumulative -0.35.
        self.arm.robot.q[4]=-.17
        self.arm.fine_jog.query('angles')
        original_move=self.arm.robot.manual_stream
        original_stop=self.arm.robot.precise_stop
        def move(**kwargs):
            result=original_move(**kwargs)
            self.arm.robot.q[3]=-.79
            self.arm.robot.q[4]=-.35
            return result
        def stop():
            result=original_stop()
            self.arm.robot.q[3]=-.09
            return result
        with patch.object(self.arm.robot,'manual_stream',side_effect=move), \
             patch.object(self.arm.robot,'precise_stop',side_effect=stop):
            result=self.run_hold()
        self.assertIn('다음 누름 가능',result['manual_pause'])
        self.assertIsNone(self.arm.fine_jog.fault)
        self.assertEqual(sum(a[0]=='manual_stream' for a in self.arm.actions),1)
        self.assertEqual(sum(a[0]=='stop' for a in self.arm.actions),1)
        self.assertEqual(self.arm.jog_reference[3:5],[0.,0.])

    def test_recovery_keeps_failed_joint_and_other_joint_thresholds(self):
        from fine_jog import UnselectedAxisMotion
        watch=self.arm.fine_jog
        failure=UnselectedAxisMotion(4,-.79,2)
        initial=[0.,0.,0.,0.,-.17,0.]
        for fourth,fifth in ((-.31,-.35),(-.09,-.51)):
            q=[0.,0.,0.,fourth,fifth,0.]
            self.assertFalse(watch.transient_recovered(failure,1,initial,q,q))
        good=[0.,0.,0.,-.09,-.35,0.]
        self.assertTrue(watch.transient_recovered(failure,1,initial,good,good))
        bad_first=[0.,0.,0.,-.6,-.35,0.]
        self.assertFalse(watch.transient_recovered(failure,1,initial,bad_first,good))


if __name__=='__main__':unittest.main()
