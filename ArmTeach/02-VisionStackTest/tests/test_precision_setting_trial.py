"""Safety/control-flow tests; fake responses are not physical acceptance."""
import unittest
from unittest.mock import Mock
from precision_setting_trial import run_trial, run_j1_fixed_comparison, run_j1_motion_profile, run_j1_proportional_comparison, profile_snapshot, arrival_assessment, read_word, DirectSerialClient, is_settled, snapshot, HealthSnapshotError


class Clock:
    def __init__(self): self.now = 0.
    def __call__(self): return self.now
    def sleep(self, seconds): self.now += seconds


class Client:
    nonpersistent_precision_write = True
    def __init__(self):
        self.joint = 2
        self.settings = [0] * 6
        self.encoders = [2048] * 6
        self.words = {67: 2048}
        self.lock = 1
        self.deadbands = {26: [3] * 6, 27: [3] * 6}
        self.calls = []
        self.connected = True
        self.moves = True
        self.fail_write_ack = False
        self.drift_other = False
        self.stop_calls = 0
    def precise_version(self): return 8
    def get_servo_data(self, j, address):
        if address == 23: return self.settings[j-1]
        if address == 55: return self.lock
        if address in self.deadbands: return self.deadbands[address][j-1]
        if address == 67: return self.words[67] & 255
        if address == 68: return self.words[67] >> 8
        raise AssertionError(address)
    def precise_state(self, j):
        if self.drift_other and self.settings[1] == 4 and j == 4:
            return {'encoder': 2058, 'enabled': 1, 'moving': 0}
        return {'encoder': self.encoders[j-1], 'enabled': 1, 'moving': 0}
    def get_servo_temps(self): return [35] * 6
    def get_servo_status(self): return [0] * 6
    def get_error_information(self): return 0
    def set_servo_data(self, j, address, value):
        self.calls.append(('setting', j, address, value))
        assert j == self.joint and address in (23, 26, 27)
        if address == 23: self.settings[j-1] = value
        else: self.deadbands[address][j-1] = value
        if self.fail_write_ack and value == 4:
            raise TimeoutError('ACK lost after applied write')
    def manual_step(self, q, speed, **kwargs):
        self.calls.append(('motion', speed, kwargs))
        assert kwargs['joint_id'] == self.joint and kwargs['direction'] in (-1, 1)
        index = self.joint - 1
        self.last_manual_goal = {'sent': q[index]}
        if self.moves: self.encoders[index] = round(2048-q[index]/(360/4096))
    def precise_finish(self): self.calls.append(('finish',))
    def precise_stop(self): self.stop_calls += 1


class J1Client(Client):
    def __init__(self):
        super().__init__();self.joint=1;self.words[67]=2057
        self.setup_converges=True;self.fixed_called=False;self.motion_ack_lost=False
    def precise_state(self,j):
        if j==1 and self.settings[0]==4 and self.setup_converges and not self.fixed_called:
            self.encoders[0]=self.words[67]
        if self.drift_other and self.settings[0]==4:self.encoders[2]=2058
        return {'encoder':self.encoders[j-1],'enabled':1,'moving':0}
    def manual_fixed_goal(self,target,direction,step_degrees=5,speed_level=2):
        self.fixed_called=True;self.calls.append(('fixed_goal',target,direction))
        self.last_manual_goal={'start_encoder':self.encoders[0],'requested_encoder':target,
                              'previous_encoder':self.words[67],'sent_encoder':target,'raw_speed_command':speed_level*50}
        self.words[67]=target
        if self.moves:self.encoders[0]=target
        if self.motion_ack_lost:raise TimeoutError('Motion ACK lost')


class ProfileClient(J1Client):
    def __init__(self,clock):
        super().__init__();self.clock=clock;self.hot=False;self.profile_drift=False
        self.jog=Mock();self.jog.read.side_effect=self.read_block
    def get_servo_data(self,j,address):
        if address in (21,22):return 15 if address==21 else 20
        if address==40:return 1
        return super().get_servo_data(j,address)
    def read_block(self,joint,address,size):
        assert (address,size)==(56,15)
        self.clock.sleep(.012)
        q=self.encoders[joint-1]
        if self.profile_drift and self.fixed_called and joint==4:q+=10
        raw=bytearray(15);raw[:2]=q.to_bytes(2,'little')
        raw[6]=120;raw[7]=98 if self.hot and self.fixed_called and joint==6 else 35
        raw[11:13]=(self.words[67] if joint==1 else q).to_bytes(2,'little')
        return bytes(raw)


class ProportionalClient(ProfileClient):
    def __init__(self,clock):
        super().__init__(clock);self.p=15;self.fail_p_ack=False;self.fail_p_restore=False
    def get_servo_data(self,j,a):
        if j==1 and a==21:return self.p
        return super().get_servo_data(j,a)
    def set_servo_data(self,j,a,v):
        if (j,a)==(1,21):
            self.calls.append(('setting',j,a,v))
            if self.fail_p_restore and v==15:raise TimeoutError('P restore failure')
            self.p=v
            if self.fail_p_ack and v==20:raise TimeoutError('P write ACK lost')
        else:super().set_servo_data(j,a,v)
    def manual_j1_direction_matched_goal(self,target,direction):
        assert self.p==20 and self.settings[0]==0
        self.manual_fixed_goal(target,direction,step_degrees=10)
        self.last_manual_goal['direction_matched_J1_diagnostic']=True


class GradualProportionalClient(ProportionalClient):
    """Fake gradual travel to exercise the single speed-change transition."""
    def __init__(self,clock):
        super().__init__(clock);self.tail_ack_lost=False;self.tail_calls=0
        self.motion_target=None;self.words[67]=2054
    def manual_fixed_goal(self,target,direction,step_degrees=5,speed_level=2):
        start=self.encoders[0]
        super().manual_fixed_goal(target,direction,step_degrees,speed_level)
        self.encoders[0]=start;self.motion_target=target
    def manual_j1_direction_matched_goal(self,target,direction):
        old_goal=self.words[67];start=self.encoders[0]
        super().manual_j1_direction_matched_goal(target,direction)
        bias=-direction*abs(old_goal-start)
        self.words[67]=target+bias
        self.last_manual_goal.update(previous_encoder=old_goal,sent_encoder=target+bias,
                                     effective_origin_encoder=start+bias,matched_holding_offset_counts=bias)
    def read_block(self,joint,address,size):
        if self.fixed_called and joint==1 and self.moves:
            remaining=self.motion_target-self.encoders[0]
            self.encoders[0]+=max(-8,min(8,remaining))
        raw=bytearray(super().read_block(joint,address,size))
        if joint==1 and self.fixed_called:
            raw[10]=int(self.encoders[0]!=self.motion_target)
        return bytes(raw)
    def reduce_profile_tail_speed(self,goal):
        self.tail_calls+=1;self.calls.append(('speed_only',goal))
        assert self.tail_calls==1 and goal==self.words[67]
        if self.tail_ack_lost:raise TimeoutError('Tail speed ACK lost')
        return {'applied':True,'old_raw_speed':100,'new_raw_speed':50,
                'goal_before':goal,'goal_after':goal,'position_write_count':0}


class TailSpeedComparisonTests(unittest.TestCase):
    def run_case(self,c,r,apply=True,**kwargs):
        run_j1_proportional_comparison(c,r,apply=apply,slow_tail=True,
                                      clock=c.clock,sleep=c.clock.sleep,**kwargs)
    def writer(self):
        import sys
        from pathlib import Path
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'pi-recovery'))
        from precise_jog import PreciseJog
        c=DirectSerialClient.__new__(DirectSerialClient);c.joint=1
        c.jog=PreciseJog(Mock(),Mock());c.jog.active=1
        c.jog.motion=(1986,1992,112);c.jog.motion_speed=100
        registers={18:4,33:0,40:1,55:1,66:1,42:2104,46:100}
        def read(j,a,n=1):
            self.assertEqual(j,1)
            return registers[a].to_bytes(n,'little')
        def write(j,command,data,count):
            self.assertEqual((j,command,data,count),(1,3,b'\x2e\x32\x00',0))
            registers[46]=50
        c.jog.read=Mock(side_effect=read);c.jog.transaction=Mock(side_effect=write)
        c.jog.write_goal=Mock()
        return c,registers
    def test_exactly_one_speed_only_write_without_position_rewrite(self):
        c,registers=self.writer();r=c.reduce_profile_tail_speed(2104)
        c.jog.transaction.assert_called_once_with(1,3,b'\x2e\x32\x00',0)
        c.jog.write_goal.assert_not_called()
        self.assertTrue(r['applied']);self.assertEqual(registers[42],2104)
        self.assertEqual(c.jog.motion_speed,50)
        with self.assertRaises(RuntimeError):c.reduce_profile_tail_speed(2104)
        self.assertEqual(c.jog.transaction.call_count,1)
    def test_lost_speed_ack_does_not_retry_and_STOP_uses_lower_speed(self):
        c,registers=self.writer();c.jog.transaction.side_effect=TimeoutError('ACK lost')
        with self.assertRaises(TimeoutError):c.reduce_profile_tail_speed(2104)
        c.jog.transaction.assert_called_once();self.assertEqual(c.jog.motion_speed,50)
        registers[56]=2050;registers[67]=2070
        c.jog.stop()
        self.assertEqual(c.jog.write_goal.call_args.args[2],50)
    def test_changed_goal_or_speed_is_rejected_before_write(self):
        for address,value in ((42,2105),(46,50),(46,0)):
            c,registers=self.writer();registers[address]=value
            with self.assertRaises(RuntimeError):c.reduce_profile_tail_speed(2104)
            c.jog.transaction.assert_not_called()
            self.assertEqual(c.jog.motion_speed,100)
    def test_changed_mode_torque_lock_or_bad_moving_status_blocks_write(self):
        for address,value in ((18,0),(33,1),(40,0),(55,0),(66,2)):
            c,registers=self.writer();registers[address]=value
            with self.assertRaises(RuntimeError):c.reduce_profile_tail_speed(2104)
            c.jog.transaction.assert_not_called()
    def test_invalid_input_or_wrong_active_axis_blocks_before_bus_access(self):
        for goal in (None,True,-1,4096,2104.0):
            c,registers=self.writer()
            with self.assertRaises(ValueError):c.reduce_profile_tail_speed(goal)
            c.jog.read.assert_not_called();c.jog.transaction.assert_not_called()
        for joint,active,speed in ((2,1,100),(1,2,100),(1,None,100),(1,1,50)):
            c,registers=self.writer();c.joint=joint;c.jog.active=active;c.jog.motion_speed=speed
            with self.assertRaises(RuntimeError):c.reduce_profile_tail_speed(2104)
            c.jog.read.assert_not_called();c.jog.transaction.assert_not_called()
    def test_stopped_before_write_is_recorded_as_not_applied(self):
        c,registers=self.writer();registers[66]=0
        self.assertFalse(c.reduce_profile_tail_speed(2104)['applied'])
        c.jog.transaction.assert_not_called();self.assertEqual(c.jog.motion_speed,100)
    def test_wrong_readback_is_not_silently_passed_or_retried(self):
        for changed_address,value in ((46,100),(42,2105)):
            c,registers=self.writer()
            def mismatch(*args):
                registers[46]=50;registers[changed_address]=value
            c.jog.transaction.side_effect=mismatch
            with self.assertRaisesRegex(RuntimeError,'readback'):c.reduce_profile_tail_speed(2104)
            c.jog.transaction.assert_called_once();self.assertEqual(c.jog.motion_speed,50)
    def test_both_directions_reduce_once_in_tail_and_restore_P(self):
        for direction in (-1,1):
            c=GradualProportionalClient(Clock());r={};self.run_case(c,r,direction=direction)
            p=r['motion_profile'];self.assertTrue(p['tail_speed_change']['applied'])
            self.assertTrue(0<p['tail_speed_trigger']['remaining_counts']<=52)
            self.assertEqual(c.tail_calls,1)
            self.assertEqual(sum(call[0]=='fixed_goal' for call in c.calls),1)
            self.assertTrue(r['restored'] and r['retained_after_restore'] and r['arrival_passed'])
            self.assertEqual(c.stop_calls,0)
    def test_tail_failure_stops_and_restores_without_new_motion_or_retry(self):
        c=GradualProportionalClient(Clock());c.tail_ack_lost=True;r={}
        with self.assertRaises(TimeoutError):self.run_case(c,r)
        self.assertEqual(c.tail_calls,1);self.assertEqual(c.stop_calls,1)
        self.assertEqual(sum(call[0]=='fixed_goal' for call in c.calls),1)
        self.assertTrue(r['restored']);self.assertFalse(r['arrival_passed'])
    def test_no_tail_trigger_is_not_claimed_as_speed_change(self):
        c=ProportionalClient(Clock());r={};self.run_case(c,r)
        self.assertFalse(r['motion_profile']['tail_speed_write_attempted'])
        self.assertNotIn('tail_speed_change',r['motion_profile'])
        self.assertTrue(r['restored'])
    def test_default_readonly_never_changes_P_speed_or_position(self):
        c=GradualProportionalClient(Clock());r={};self.run_case(c,r,apply=False)
        self.assertEqual(c.calls,[]);self.assertEqual(c.tail_calls,0)
    def test_direction_matched_target_and_tail_speed_can_be_explicitly_combined(self):
        for direction in (-1,1):
            c=GradualProportionalClient(Clock());r={}
            self.run_case(c,r,direction=direction,direction_matched=True)
            p=r['motion_profile'];goal=p['goal_report']
            self.assertEqual(goal['sent_encoder'],goal['requested_encoder']-direction*6)
            self.assertEqual(p['tail_speed_change']['goal_after'],goal['sent_encoder'])
            self.assertEqual(c.tail_calls,1)
            self.assertEqual(sum(x[0]=='fixed_goal' for x in c.calls),1)
            self.assertTrue(r['restored'] and r['retained_after_restore'])
    def test_direction_matched_tail_ACK_loss_stops_and_restores(self):
        c=GradualProportionalClient(Clock());c.tail_ack_lost=True;r={}
        with self.assertRaises(TimeoutError):self.run_case(c,r,direction_matched=True)
        self.assertTrue(r['restored']);self.assertEqual(c.tail_calls,1)
        self.assertEqual(c.stop_calls,1)
        self.assertEqual(sum(x[0]=='fixed_goal' for x in c.calls),1)
    def test_cannot_start_tail_at_speed1_even_with_direction_compensation(self):
        for function in (run_j1_proportional_comparison,run_j1_motion_profile):
            for extra in ({'speed_level':1},{'speed_level':1,'direction_matched':True}):
                c=GradualProportionalClient(Clock())
                with self.assertRaises(ValueError):
                    function(c,{},apply=True,slow_tail=True,clock=c.clock,sleep=c.clock.sleep,**extra)
                self.assertEqual(c.calls,[])


class ProportionalComparisonTests(unittest.TestCase):
    def run_case(self,c,r,apply=True,direction=1):
        run_j1_proportional_comparison(c,r,apply=apply,direction=direction,clock=c.clock,sleep=c.clock.sleep)
    def test_reverse_direction_is_one_goal_and_restores_P(self):
        c=ProportionalClient(Clock());r={};self.run_case(c,r,direction=-1)
        self.assertEqual([x for x in c.calls if x[0]=='fixed_goal'],[('fixed_goal',2160,-1)])
        self.assertTrue(r['restored'] and r['arrival_passed'] and r['retained_after_restore'])
    def test_explicit_direction_matched_mode_restores_original_P(self):
        c=ProportionalClient(Clock());r={}
        run_j1_proportional_comparison(c,r,apply=True,direction_matched=True,clock=c.clock,sleep=c.clock.sleep)
        self.assertTrue(r['direction_matched_requested'] and r['restored'])
        self.assertTrue(r['motion_profile']['goal_report']['direction_matched_J1_diagnostic'])
        self.assertEqual(sum(x[0]=='fixed_goal' for x in c.calls),1)
    def test_speed_one_comparison_keeps_one_goal_and_restores_P(self):
        c=ProportionalClient(Clock());r={}
        run_j1_proportional_comparison(c,r,apply=True,direction=-1,speed_level=1,clock=c.clock,sleep=c.clock.sleep)
        self.assertTrue(r['restored']);self.assertEqual(r['motion_profile']['goal_report']['raw_speed_command'],50)
        self.assertEqual([x for x in c.calls if x[0]=='fixed_goal'],[('fixed_goal',2160,-1)])
        self.assertEqual([x for x in c.calls if x[0]=='setting'],[('setting',1,21,20),('setting',1,21,15)])
    def test_invalid_or_combined_speed_comparisons_do_not_write_parameters(self):
        for speed,matched in ((0,False),(3,False),(True,False),(1,True)):
            c=ProportionalClient(Clock())
            with self.assertRaises(ValueError):
                run_j1_proportional_comparison(c,{},apply=True,speed_level=speed,direction_matched=matched)
            self.assertEqual(c.calls,[])
    def test_restore_shift_does_not_count_as_retained_arrival(self):
        c=ProportionalClient(Clock());r={};setter=c.set_servo_data
        def write(j,a,v):
            setter(j,a,v)
            if (j,a,v)==(1,21,15):c.encoders[0]+=3
        c.set_servo_data=write;self.run_case(c,r)
        self.assertTrue(r['restored']);self.assertFalse(r['retained_after_restore'])
        self.assertIn('not retained',r['final_check_failure'])
    def test_default_reads_only_and_does_not_change_P(self):
        c=ProportionalClient(Clock());r={};self.run_case(c,r,False)
        self.assertEqual(c.calls,[])
    def test_only_P_is_temporarily_changed_and_restored_after_single_goal(self):
        c=ProportionalClient(Clock());r={};self.run_case(c,r)
        self.assertEqual([x for x in c.calls if x[0]=='setting'],[('setting',1,21,20),('setting',1,21,15)])
        self.assertEqual(sum(x[0]=='fixed_goal' for x in c.calls),1)
        self.assertTrue(r['restored']);self.assertTrue(r['arrival_passed'])
        self.assertEqual(c.settings,[0]*6);self.assertEqual(c.deadbands,{26:[3]*6,27:[3]*6})
    def test_lost_setting_ack_restores_without_motion(self):
        c=ProportionalClient(Clock());c.fail_p_ack=True;r={}
        with self.assertRaises(TimeoutError):self.run_case(c,r)
        self.assertTrue(r['restored']);self.assertFalse(c.fixed_called)
    def test_motion_ack_failure_stops_and_restores_P(self):
        c=ProportionalClient(Clock());c.motion_ack_lost=True;r={}
        with self.assertRaises(TimeoutError):self.run_case(c,r)
        self.assertTrue(r['restored']);self.assertEqual(c.stop_calls,1)
    def test_hot_during_motion_stops_and_restores_P(self):
        c=ProportionalClient(Clock());c.hot=True;r={}
        with self.assertRaises(HealthSnapshotError):self.run_case(c,r)
        self.assertTrue(r['restored']);self.assertEqual(c.stop_calls,1)
    def test_changed_baseline_P_blocks_without_write(self):
        c=ProportionalClient(Clock());c.p=16
        with self.assertRaisesRegex(RuntimeError,'Expected original'):self.run_case(c,{})
        self.assertEqual(c.calls,[])
    def test_failed_restore_is_visible(self):
        c=ProportionalClient(Clock());c.fail_p_restore=True;r={};self.run_case(c,r)
        self.assertFalse(r['restored']);self.assertIn('P restore failure',r['restore_failure'])
    def test_direct_P_write_never_unlocks_and_rejects_unapproved_values_or_axes(self):
        c=DirectSerialClient.__new__(DirectSerialClient);c.joint=1;c.jog=Mock();c.jog.read.return_value=b'\x01'
        c.set_servo_data(1,21,20);c.set_servo_data(1,21,15)
        self.assertEqual([x.args for x in c.jog.transaction.call_args_list],[(1,3,bytes([21,20]),0),(1,3,bytes([21,15]),0)])
        for args in ((1,21,32),(2,21,20),(1,22,8),(1,55,0)):
            with self.assertRaises(ValueError):c.set_servo_data(*args)
        c.joint=2
        with self.assertRaises(ValueError):c.set_servo_data(2,21,20)


class DirectionMatchedWriterTests(unittest.TestCase):
    def client(self,old_offset=5):
        import sys
        from pathlib import Path
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'pi-recovery'))
        from precise_jog import PreciseJog
        c=DirectSerialClient.__new__(DirectSerialClient);c.joint=1;c.jog=PreciseJog(Mock(),Mock())
        positions={1:1875,2:2014,3:2038,4:1995,5:1126,6:1553}
        params={18:4,21:20,22:20,23:0,26:3,27:3,33:0,40:1,41:1,55:1,66:0,82:50,83:1}
        old_goal=1875+old_offset
        def read(j,a,n=1):
            if a==56:return positions[j].to_bytes(2,'little')
            if a in (42,67):return old_goal.to_bytes(2,'little')
            if a==44:return bytes(4)
            return bytes([params[a]])
        c.jog.read=Mock(side_effect=read);c.jog.write_goal=Mock()
        return c,positions,params
    def test_only_selected_J1_goal_has_direction_matched_bias(self):
        for direction,old_offset,matched in ((1,5,-5),(-1,-6,6)):
            c,positions,params=self.client(old_offset)
            target=1875-direction*112;c.manual_j1_direction_matched_goal(target,direction)
            c.jog.write_goal.assert_called_once_with(1,target+matched,100,1)
            self.assertEqual(c.jog.motion,(1875,1875+matched,-direction*112))
            self.assertEqual(c.last_manual_goal['previous_encoder'],1875+old_offset)
            self.assertEqual(c.last_manual_goal['matched_holding_offset_counts'],matched)
    def test_STOP_uses_new_bias_without_reintroducing_opposite_bias(self):
        for direction,old_offset,matched in ((1,5,-5),(-1,-6,6)):
            c,positions,params=self.client(old_offset)
            c.manual_j1_direction_matched_goal(1875-direction*112,direction)
            positions[1]-=direction*35;c.jog.stop()
            self.assertEqual(c.jog.write_goal.call_args.args,(1,positions[1]+matched,100,1))
            self.assertIsNone(c.jog.active)
    def test_tail_speed_change_then_STOP_keeps_matched_bias_and_lower_speed(self):
        for direction,old_offset,matched in ((1,5,-5),(-1,-6,6)):
            c,positions,params=self.client(old_offset);original_read=c.jog.read.side_effect
            state={'goal':1875+old_offset,'speed':0}
            def read(j,a,n=1):
                if a in (42,67):return state['goal'].to_bytes(2,'little')
                if a==46:return state['speed'].to_bytes(2,'little')
                return original_read(j,a,n)
            def goal(j,target,speed,acc):state.update(goal=target,speed=speed)
            def speed_only(j,command,data,count):
                self.assertEqual((j,command,data,count),(1,3,b'\x2e\x32\x00',0))
                state['speed']=50
            c.jog.read=Mock(side_effect=read);c.jog.write_goal=Mock(side_effect=goal)
            c.jog.transaction=Mock(side_effect=speed_only)
            target=1875-direction*112;c.manual_j1_direction_matched_goal(target,direction)
            params[66]=1
            r=c.reduce_profile_tail_speed(target+matched)
            self.assertTrue(r['applied']);self.assertEqual(state['goal'],target+matched)
            self.assertEqual(c.jog.write_goal.call_count,1)
            positions[1]-=direction*75;c.jog.stop()
            self.assertEqual(c.jog.write_goal.call_args.args,(1,positions[1]+matched,50,1))
            c.jog.transaction.assert_called_once()
    def test_zero_or_large_holding_error_is_not_guessed(self):
        for offset in (0,9,-9):
            c,_,_=self.client(offset)
            with self.assertRaisesRegex(RuntimeError,'Holding error'):c.manual_j1_direction_matched_goal(1763,1)
            c.jog.write_goal.assert_not_called()
    def test_wrong_parameter_or_posture_blocks_before_goal(self):
        c,_,params=self.client();params[21]=15
        with self.assertRaisesRegex(RuntimeError,'configuration'):c.manual_j1_direction_matched_goal(1763,1)
        c.jog.write_goal.assert_not_called()
        c,positions,_=self.client();positions[2]+=23
        with self.assertRaisesRegex(RuntimeError,'posture'):c.manual_j1_direction_matched_goal(1763,1)
        c.jog.write_goal.assert_not_called()
    def test_wrong_axis_or_active_motion_does_not_send(self):
        c,_,_=self.client();c.joint=2
        with self.assertRaises(ValueError):c.manual_j1_direction_matched_goal(1763,1)
        c.jog.read.assert_not_called();c.jog.write_goal.assert_not_called()
        c,_,_=self.client();c.jog.active=2
        with self.assertRaisesRegex(RuntimeError,'active'):c.manual_j1_direction_matched_goal(1763,1)
        c.jog.write_goal.assert_not_called()
    def test_wrong_direction_or_outside_nominal_limit_blocks_goal(self):
        for target in (1762,1987):
            c,_,_=self.client()
            with self.assertRaisesRegex(RuntimeError,'Stale'):c.manual_j1_direction_matched_goal(target,1)
            c.jog.write_goal.assert_not_called()
    def test_lost_goal_ACK_leaves_axis_marked_for_STOP_not_retry(self):
        c,_,_=self.client();c.jog.write_goal.side_effect=TimeoutError('ACK lost')
        with self.assertRaises(TimeoutError):c.manual_j1_direction_matched_goal(1763,1)
        self.assertEqual(c.jog.active,1);self.assertEqual(c.jog.write_goal.call_count,1)


class MotionProfileTests(unittest.TestCase):
    def test_recorded_P20_actual_arrival_is_not_rejected_by_holding_compensation(self):
        r=arrival_assessment(1774,1774,1768,True)
        self.assertTrue(r['arrival_passed'])
        self.assertEqual(r['sent_error_counts'],6)
        self.assertFalse(r['legacy_combined_arrival_passed'])
    def test_actual_miss_is_not_accepted_even_when_servo_goal_matches(self):
        r=arrival_assessment(1768,1774,1768,True)
        self.assertFalse(r['arrival_passed'])
    def test_physical_two_count_limit_and_stability_remain_required(self):
        for actual,stationary,expected in ((1776,True,True),(1777,True,False),(1774,False,False)):
            self.assertEqual(arrival_assessment(actual,1774,1768,stationary)['arrival_passed'],expected)
    def test_profile_accepts_physical_goal_and_keeps_compensation_in_evidence(self):
        c=ProfileClient(Clock());r={};move=c.manual_fixed_goal
        def compensated(target,direction,step_degrees=5,speed_level=2):
            move(target,direction,step_degrees,speed_level)
            c.last_manual_goal['sent_encoder']=target-6;c.words[67]=target-6
        c.manual_fixed_goal=compensated;self.run_profile(c,r)
        self.assertTrue(r['arrival_passed']);self.assertFalse(r['legacy_combined_arrival_passed'])
        self.assertEqual(r['sent_error_counts'],6)
    def run_profile(self,c,r,apply=True):
        run_j1_motion_profile(c,r,apply=apply,clock=c.clock,sleep=c.clock.sleep)
    def test_readonly_never_sends_goal_or_parameter(self):
        c=ProfileClient(Clock());r={};self.run_profile(c,r,False)
        self.assertEqual(c.calls,[])
    def test_single_goal_and_original_settings_preserved(self):
        c=ProfileClient(Clock());r={};self.run_profile(c,r)
        self.assertEqual([x for x in c.calls if x[0]=='fixed_goal'],[('fixed_goal',1936,1)])
        self.assertFalse(any(x[0]=='setting' for x in c.calls))
        self.assertTrue(r['arrival_passed'] and r['settings_unchanged'] and r['profile_completed'])
        self.assertGreater(len(r['profile_samples']),30)
        self.assertEqual(c.stop_calls,0)
    def test_stationary_shortfall_is_not_passed_or_retried(self):
        c=ProfileClient(Clock());c.moves=False;r={};self.run_profile(c,r)
        self.assertFalse(r['arrival_passed']);self.assertTrue(r['profile_completed'])
        self.assertEqual(sum(x[0]=='fixed_goal' for x in c.calls),1)
    def test_bad_temperature_after_start_stops_without_retry(self):
        c=ProfileClient(Clock());c.hot=True;r={}
        with self.assertRaises(HealthSnapshotError):self.run_profile(c,r)
        self.assertEqual(c.stop_calls,1);self.assertTrue(r['settings_unchanged'])
        self.assertEqual(sum(x[0]=='fixed_goal' for x in c.calls),1)
    def test_other_axis_drift_stops_without_parameter_write(self):
        c=ProfileClient(Clock());c.profile_drift=True;r={}
        with self.assertRaisesRegex(RuntimeError,'Unselected'):self.run_profile(c,r)
        self.assertEqual(c.stop_calls,1);self.assertTrue(r['settings_unchanged'])
    def test_lost_motion_ack_does_not_repeat_goal(self):
        c=ProfileClient(Clock());c.motion_ack_lost=True;r={}
        with self.assertRaises(TimeoutError):self.run_profile(c,r)
        self.assertEqual(c.stop_calls,1)
        self.assertEqual(sum(x[0]=='fixed_goal' for x in c.calls),1)
    def test_nonbaseline_I_is_rejected_without_changes(self):
        c=ProfileClient(Clock());c.settings[0]=4
        with self.assertRaisesRegex(RuntimeError,'I=0'):self.run_profile(c,{})
        self.assertEqual(c.calls,[])
    def test_recorded_block_preserves_temperature_voltage_and_goal_offsets(self):
        c=ProfileClient(Clock())
        c.jog.read.side_effect=None
        c.jog.read.return_value=bytes.fromhex('cb 07 00 00 19 04 48 1e 00 00 00 d2 07 00 00')
        r=profile_snapshot(c,c.clock)
        self.assertEqual(r['encoders'],[1995]*6)
        self.assertEqual(r['temperatures'],[30]*6)
        self.assertEqual(r['feedback'][0]['voltage_raw'],72)
        self.assertEqual(r['feedback'][0]['internal_goal'],2002)


class J1FixedComparisonTests(unittest.TestCase):
    def run_case(self,c,r,apply=False,direction=1,step_degrees=5):
        clock=Clock()
        run_j1_fixed_comparison(c,r,apply=apply,direction=direction,step_degrees=step_degrees,clock=clock,sleep=clock.sleep)

    def test_ten_degree_comparison_is_one_bounded_goal_and_restores_I_only(self):
        for direction in (-1,1):
            c,r=J1Client(),{};self.run_case(c,r,True,direction,step_degrees=10)
            self.assertEqual([call for call in c.calls if call[0]=='fixed_goal'],[('fixed_goal',2057-direction*112,direction)])
            self.assertEqual([call for call in c.calls if call[0]=='setting'],[('setting',1,23,4),('setting',1,23,0)])
            self.assertEqual(r['requested_step_degrees'],10)
            self.assertEqual(r['commanded_step_degrees'],9.84375)
            self.assertTrue(r['arrival_passed'] and r['restored'] and r['retained_after_restore'])
            self.assertEqual(c.encoders[1:],[2048]*5)

    def test_unapproved_step_is_rejected_before_hardware_access(self):
        for step in (0,1,9,11,20,True):
            c=Mock()
            with self.assertRaises(ValueError):self.run_case(c,{},True,step_degrees=step)
            self.assertEqual(c.mock_calls,[])

    def test_default_read_only_has_no_setting_or_goal(self):
        c,r=J1Client(),{};self.run_case(c,r)
        self.assertEqual(c.calls,[]);self.assertFalse(r['motion_attempted'])
        self.assertAlmostEqual(r['setup_correction_deg'],-9*360/4096)

    def test_setup_settles_then_single_five_degree_goal_and_I_only_restore_both_directions(self):
        for direction in (-1,1):
            c,r=J1Client(),{};self.run_case(c,r,True,direction)
            self.assertTrue(r['arrival_passed']);self.assertTrue(r['restored'])
            self.assertTrue(r['retained_after_restore']);self.assertEqual(r['setup_error_counts'],0)
            self.assertEqual([call for call in c.calls if call[0]=='setting'],[('setting',1,23,4),('setting',1,23,0)])
            self.assertEqual([call for call in c.calls if call[0]=='fixed_goal'],[('fixed_goal',2057-direction*56,direction)])
            self.assertEqual(c.deadbands,{26:[3]*6,27:[3]*6})
            self.assertEqual(c.encoders[1:],[2048]*5)

    def test_unconverged_setup_restores_without_goal(self):
        c,r=J1Client(),{};c.setup_converges=False
        with self.assertRaisesRegex(RuntimeError,'did not settle'):self.run_case(c,r,True)
        self.assertTrue(r['restored']);self.assertFalse(c.fixed_called)

    def test_setup_other_axis_drift_restores_without_goal(self):
        c,r=J1Client(),{};c.drift_other=True
        with self.assertRaisesRegex(RuntimeError,'Unselected'):self.run_case(c,r,True)
        self.assertTrue(r['restored']);self.assertFalse(c.fixed_called)

    def test_hot_before_setting_does_not_write(self):
        c,r=J1Client(),{};c.get_servo_temps=lambda:[61,35,35,35,35,35]
        with self.assertRaisesRegex(RuntimeError,'Temperature'):self.run_case(c,r,True)
        self.assertEqual(c.calls,[])

    def test_temperature_failure_preserves_actual_axis_and_full_fault_sample(self):
        c,r=J1Client(),{};c.get_servo_temps=lambda:[44,36,31,62,42,98]
        with self.assertRaises(HealthSnapshotError) as caught:self.run_case(c,r,True)
        self.assertIn('J6=98 C (limit 60 C)',str(caught.exception))
        self.assertEqual(caught.exception.sample['temperatures'],[44,36,31,62,42,98])
        self.assertEqual(caught.exception.sample['encoders'],[2048]*6)
        self.assertEqual(c.calls,[])

    def test_J4_existing_70_limit_and_invalid_temperature_payload_are_unchanged(self):
        c=J1Client();c.get_servo_temps=lambda:[35,35,35,69,35,35]
        self.assertEqual(snapshot(c)['temperatures'][3],69)
        for data in ([35,35,35,70,35,35],[35]*5,None):
            c.get_servo_temps=lambda:data
            with self.assertRaises(HealthSnapshotError):snapshot(c)

    def test_recorded_J6_packet_decodes_98_without_mixing_joint_or_byte(self):
        import sys
        from pathlib import Path
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'pi-recovery'))
        from precise_jog import PreciseJog
        port=Mock();port.read.side_effect=[bytes([b]) for b in bytes.fromhex('ff ff 06 03 00 62 94')]
        jog=PreciseJog(port,Mock())
        self.assertEqual(jog.read(6,63),bytes([98]))
        self.assertEqual(port.write.call_args.args[0],bytes.fromhex('ff ff 06 04 02 3f 01 b3'))

    def test_hot_after_setting_restores_without_goal(self):
        c,r=J1Client(),{};c.get_servo_temps=lambda:[61 if c.settings[0]==4 else 35]*6
        with self.assertRaisesRegex(RuntimeError,'Temperature'):self.run_case(c,r,True)
        self.assertTrue(r['restored']);self.assertFalse(c.fixed_called)

    def test_setup_error_above_limit_fails_before_write(self):
        c,r=J1Client(),{};c.words[67]=2065
        with self.assertRaisesRegex(RuntimeError,'setup limit'):self.run_case(c,r,True)
        self.assertEqual(c.calls,[])

    def test_lost_setting_ack_still_restores_without_goal(self):
        c,r=J1Client(),{};c.fail_write_ack=True
        with self.assertRaises(TimeoutError):self.run_case(c,r,True)
        self.assertTrue(r['restored']);self.assertFalse(c.fixed_called)

    def test_lost_motion_ack_stops_restores_and_never_retries(self):
        c,r=J1Client(),{};c.motion_ack_lost=True
        with self.assertRaises(TimeoutError):self.run_case(c,r,True)
        self.assertTrue(r['restored']);self.assertEqual(c.stop_calls,1)
        self.assertEqual(sum(call[0]=='fixed_goal' for call in c.calls),1)

    def test_no_arrival_stops_restores_without_correction_goal(self):
        c,r=J1Client(),{};c.moves=False
        with self.assertRaisesRegex(RuntimeError,'not reached'):self.run_case(c,r,True)
        self.assertTrue(r['restored']);self.assertFalse(r['arrival_passed'])
        self.assertEqual(c.stop_calls,1);self.assertEqual(sum(call[0]=='fixed_goal' for call in c.calls),1)

    def test_restore_failure_is_explicit(self):
        c,r=J1Client(),{};setter=c.set_servo_data
        def set_value(j,address,value):
            if value==0:raise TimeoutError('restore failed')
            setter(j,address,value)
        c.set_servo_data=set_value;self.run_case(c,r,True)
        self.assertFalse(r['restored']);self.assertIn('restore failed',r['restore_failure'])

    def test_shift_after_restore_is_not_silently_passed(self):
        c,r=J1Client(),{};setter=c.set_servo_data
        def set_value(j,address,value):
            setter(j,address,value)
            if value==0:c.encoders[0]+=3
        c.set_servo_data=set_value;self.run_case(c,r,True)
        self.assertTrue(r['arrival_passed']);self.assertFalse(r['retained_after_restore'])
        self.assertIn('not retained',r['final_check_failure'])

    def test_fixed_goal_writer_accepts_only_J1_five_degrees_and_preserves_other_axes(self):
        import sys
        from pathlib import Path
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'pi-recovery'))
        from precise_jog import PreciseJog
        registers={18:b'\x04',40:b'\x01',33:b'\x00',41:b'\x01',42:(2048).to_bytes(2,'little'),44:bytes(4),
                   56:(2048).to_bytes(2,'little'),66:b'\x00',67:(2048).to_bytes(2,'little'),82:b'\x32',83:b'\x01'}
        for step,counts in ((5,56),(10,112)):
            for direction in (-1,1):
                for speed in (1,2):
                    c=DirectSerialClient.__new__(DirectSerialClient);c.joint=1;c.jog=PreciseJog(Mock(),Mock())
                    c.jog.read=Mock(side_effect=lambda j,a,n=1:registers[a]);c.jog.write_goal=Mock()
                    c.manual_fixed_goal(2048-direction*counts,direction,step_degrees=step,speed_level=speed)
                    c.jog.write_goal.assert_called_once_with(1,2048-direction*counts,50*speed,1)
                    self.assertEqual(c.last_manual_goal['raw_speed_command'],50*speed)
        for counts in (56,109,113,114,120):
            c=DirectSerialClient.__new__(DirectSerialClient);c.joint=1;c.jog=PreciseJog(Mock(),Mock())
            c.jog.read=Mock(side_effect=lambda j,a,n=1:registers[a]);c.jog.write_goal=Mock()
            with self.assertRaises(ValueError):c.manual_fixed_goal(2048-counts,1,step_degrees=10)
            c.jog.write_goal.assert_not_called()
        c=DirectSerialClient.__new__(DirectSerialClient);c.joint=2;c.jog=Mock()
        with self.assertRaises(ValueError):c.manual_fixed_goal(1992,1)
        c.jog.read.assert_not_called();c.jog.write_goal.assert_not_called()

    def test_fixed_goal_never_accepts_zero_or_unverified_speed(self):
        for speed in (0,3,True,.5):
            c=DirectSerialClient.__new__(DirectSerialClient);c.joint=1;c.jog=Mock()
            with self.assertRaises(ValueError):c.manual_fixed_goal(1936,1,step_degrees=10,speed_level=speed)
            c.jog.read.assert_not_called();c.jog.write_goal.assert_not_called()


class PrecisionSettingTrialTests(unittest.TestCase):
    def run_case(self, client, report, apply, narrow=False, direction=1, joint=2, hold_only=False):
        clock = Clock()
        run_trial(client, report, apply=apply, narrow_deadband=narrow,
                  direction=direction, joint=joint, hold_only=hold_only,
                  clock=clock, sleep=clock.sleep)

    def test_hold_only_sends_no_goal_and_restores_after_no_response(self):
        c, r = Client(), {}
        c.joint = 4
        c.words[67] = 2035
        self.run_case(c, r, True, narrow=True, joint=4, hold_only=True)
        self.assertFalse(r['motion_attempted'])
        self.assertFalse(r['hold_converged'])
        self.assertTrue(r['restored'])
        self.assertEqual(r['hold_error_before_counts'], -13)
        self.assertFalse(any(call[0] == 'motion' for call in c.calls))

    def test_hold_only_convergence_is_measured_without_new_goal(self):
        c, r = Client(), {}
        c.joint = 4
        c.words[67] = 2035
        original_state = c.precise_state
        def state(j):
            if c.settings[3] == 4: c.encoders[3] = 2036
            return original_state(j)
        c.precise_state = state
        self.run_case(c, r, True, narrow=True, joint=4, hold_only=True)
        self.assertTrue(r['hold_converged'])
        self.assertTrue(r['restored'])
        self.assertFalse(r['motion_attempted'])
        self.assertEqual(c.stop_calls, 0)

    def test_hold_only_refuses_excessive_existing_error_before_write(self):
        c, r = Client(), {}
        c.joint = 4
        c.words[67] = 2030
        with self.assertRaisesRegex(RuntimeError, 'holding error'):
            self.run_case(c, r, True, narrow=True, joint=4, hold_only=True)
        self.assertEqual(c.calls, [])

    def test_hold_only_refuses_j2_and_requires_explicit_apply(self):
        for joint, apply in ((2, True), (4, False)):
            c, r = Client(), {}
            with self.assertRaises(ValueError):
                self.run_case(c, r, apply, joint=joint, hold_only=True)
            self.assertEqual(c.calls, [])

    def test_direct_adapter_both_directions_pass_real_protocol_handler(self):
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'pi-recovery'))
        from precise_jog import PreciseJog
        registers = {18:b'\x04',40:b'\x01',33:b'\x00',41:b'\x01',
                     42:(2048).to_bytes(2,'little'),44:bytes(4),
                     56:(2048).to_bytes(2,'little'),66:b'\x00',
                     67:(2048).to_bytes(2,'little'),82:b'\x32',83:b'\x01'}
        for joint, direction in ((2,-1),(2,1),(4,-1),(4,1)):
            with self.subTest(joint=joint, direction=direction):
                c = DirectSerialClient.__new__(DirectSerialClient)
                c.joint = joint
                c.jog = PreciseJog(Mock(), Mock())
                c.jog.read = Mock(side_effect=lambda j,a,n=1: registers[a])
                c.jog.write_goal = Mock()
                q = [0.] * 6
                q[joint-1] = float(direction)
                c.manual_step(q, 1, joint_id=joint, direction=direction)
                c.jog.write_goal.assert_called_once_with(joint, 2048-11*direction, 50, 1)
                self.assertGreater(c.last_manual_goal['sent']*direction, 0)

    def test_j4_diagnostic_does_not_change_j2_settings_or_position(self):
        for direction in (-1, 1):
            c, r = Client(), {}
            c.joint = 4
            self.run_case(c, r, True, narrow=True, direction=direction, joint=4)
            self.assertTrue(r['arrival_passed'])
            self.assertTrue(r['restored'])
            self.assertEqual(c.encoders[1], 2048)
            self.assertTrue(all(call[1] == 4 for call in c.calls if call[0] == 'setting'))
            self.assertEqual(r['initial_deadbands'], r['final_deadbands'])

    def test_j4_writer_refuses_other_joint_before_bus_access(self):
        c = DirectSerialClient.__new__(DirectSerialClient)
        c.joint = 4
        c.jog = Mock()
        with self.assertRaises(ValueError): c.set_servo_data(2, 23, 4)
        with self.assertRaises(ValueError):
            c.manual_step([0., 1., 0., 0., 0., 0.], 1, joint_id=2, direction=1)
        c.jog.read.assert_not_called()
        c.jog.transaction.assert_not_called()

    def test_unsupported_joint_cannot_read_or_move_robot(self):
        c, r = Client(), {}
        with self.assertRaises(ValueError): self.run_case(c, r, True, joint=1)
        self.assertEqual(c.calls, [])

    def test_reverse_direction_sends_one_negative_step_and_restores(self):
        c, r = Client(), {}
        self.run_case(c, r, True, narrow=True, direction=-1)
        self.assertEqual(r['direction'], -1)
        self.assertEqual(r['requested_angles'][1], -1.)
        self.assertEqual(r['sent_encoder'], 2059)
        self.assertTrue(r['arrival_passed'])
        self.assertTrue(r['restored'])
        self.assertEqual(sum(x[0] == 'motion' for x in c.calls), 1)

    def test_invalid_direction_cannot_read_or_move_robot(self):
        c, r = Client(), {}
        with self.assertRaises(ValueError):
            self.run_case(c, r, True, narrow=True, direction=0)
        self.assertEqual(c.calls, [])

    def test_arrival_uses_sent_goal_but_preserves_nominal_request(self):
        c, r = Client(), {}
        c.words[67] = 2050
        actual_motion = c.manual_step
        def step(q, speed, **kwargs):
            actual_motion(q, speed, **kwargs)
            c.encoders[1] += 3  # 2 count prior offset plus 1 count deadband.
            c.last_manual_goal['sent'] = (2048 - (r['requested_encoder']+2)) * (360/4096)
        c.manual_step = step
        self.run_case(c, r, True, narrow=True, direction=-1)
        self.assertEqual(r['requested_encoder'], 2059)
        self.assertEqual(r['sent_encoder'], 2061)
        self.assertTrue(r['arrival_passed'])
        self.assertEqual(r['final_state']['encoders'][1]-r['requested_encoder'], 3)

    def test_default_is_read_only(self):
        c, r = Client(), {}
        self.run_case(c, r, False)
        self.assertEqual(c.calls, [])
        self.assertFalse(r['motion_attempted'])

    def test_success_changes_only_j2_then_restores_all_original_settings(self):
        c, r = Client(), {}
        self.run_case(c, r, True)
        self.assertTrue(r['arrival_passed'])
        self.assertTrue(r['restored'])
        self.assertNotIn('final_check_failure', r)
        self.assertEqual([x for x in c.calls if x[0] == 'setting'],
                         [('setting', 2, 23, 4), ('setting', 2, 23, 0)])
        self.assertEqual(sum(x[0] == 'motion' for x in c.calls), 1)

    def test_lost_setting_ack_still_restores_and_sends_no_motion(self):
        c, r = Client(), {}
        c.fail_write_ack = True
        with self.assertRaises(TimeoutError): self.run_case(c, r, True)
        self.assertTrue(r['restored'])
        self.assertFalse(r['motion_attempted'])

    def test_no_motion_does_not_accumulate_targets_and_restores(self):
        c, r = Client(), {}
        c.moves = False
        with self.assertRaisesRegex(RuntimeError, 'not reached'): self.run_case(c, r, True)
        self.assertEqual(sum(x[0] == 'motion' for x in c.calls), 1)
        self.assertEqual(c.stop_calls, 1)
        self.assertTrue(r['restored'])
        self.assertFalse(r['arrival_passed'])

    def test_nonselected_axis_drift_restores_before_any_motion(self):
        c, r = Client(), {}
        c.drift_other = True
        with self.assertRaisesRegex(RuntimeError, 'Unselected'): self.run_case(c, r, True)
        self.assertTrue(r['restored'])
        self.assertFalse(r['motion_attempted'])

    def test_existing_holding_error_aborts_before_setting_write(self):
        c, r = Client(), {}
        c.words[67] = 2060
        with self.assertRaisesRegex(RuntimeError, 'holding error'): self.run_case(c, r, True)
        self.assertEqual(c.calls, [])

    def test_unlocked_configuration_is_not_automatically_changed(self):
        c, r = Client(), {}
        c.lock = 0
        with self.assertRaisesRegex(RuntimeError, 'nonpersistent'): self.run_case(c, r, True)
        self.assertEqual(c.calls, [])

    def test_stable_word_bytes_preserve_upper_bits(self):
        c = Client()
        c.words[67] = 1989
        self.assertEqual(read_word(c, 2, 67), 1989)

    def test_native_implicit_eeprom_writer_is_blocked(self):
        c, r = Client(), {}
        c.nonpersistent_precision_write = False
        with self.assertRaisesRegex(RuntimeError, 'implicitly'): self.run_case(c, r, True)
        self.assertEqual(c.calls, [])

    def test_direct_setting_write_does_not_unlock_or_write_other_registers(self):
        c = DirectSerialClient.__new__(DirectSerialClient)
        c.joint = 2
        c.jog = Mock()
        c.jog.read.return_value = b'\x01'
        c.set_servo_data(2, 23, 4)
        c.jog.transaction.assert_called_once_with(2, 3, bytes([23, 4]), 0)
        for args in ((1, 23, 4), (2, 55, 0), (2, 23, 10), (2, 40, 0)):
            with self.assertRaises(ValueError): c.set_servo_data(*args)
        self.assertEqual(c.jog.transaction.call_count, 1)

    def test_direct_writer_refuses_unlocked_servo_without_changing_lock(self):
        c = DirectSerialClient.__new__(DirectSerialClient)
        c.joint = 2
        c.jog = Mock()
        c.jog.read.return_value = b'\x00'
        with self.assertRaisesRegex(RuntimeError, 'no write'): c.set_servo_data(2, 23, 4)
        c.jog.transaction.assert_not_called()

    def test_stationary_feedback_at_half_second_cadence_can_settle(self):
        history = []
        self.assertFalse(is_settled(history, 0., 1981))
        self.assertFalse(is_settled(history, .5, 1981))
        self.assertTrue(is_settled(history, 1., 1981))
        self.assertFalse(is_settled(history, 1.5, 1978))

    def test_deadband_trial_restores_all_three_bytes(self):
        c, r = Client(), {}
        self.run_case(c, r, True, narrow=True)
        self.assertEqual(r['applied_deadbands'], [1, 1])
        self.assertTrue(r['restored'])
        self.assertEqual(r['initial_deadbands'], r['final_deadbands'])
        self.assertEqual([x for x in c.calls if x[0] == 'setting'],
                         [('setting', 2, 26, 1), ('setting', 2, 27, 1), ('setting', 2, 23, 4),
                          ('setting', 2, 23, 0), ('setting', 2, 26, 3), ('setting', 2, 27, 3)])

    def test_deadbands_restore_if_precision_write_ack_is_lost(self):
        c, r = Client(), {}
        c.fail_write_ack = True
        with self.assertRaises(TimeoutError): self.run_case(c, r, True, narrow=True)
        self.assertTrue(r['restored'])
        self.assertEqual(r['initial_deadbands'], r['final_deadbands'])
        self.assertFalse(r['motion_attempted'])

    def test_failed_restore_still_attempts_other_original_bytes(self):
        c, r = Client(), {}
        actual_write = c.set_servo_data
        def write(j, a, v):
            if a == 23 and v == 0: raise TimeoutError('restore ACK lost')
            actual_write(j, a, v)
        c.set_servo_data = write
        self.run_case(c, r, True, narrow=True)
        self.assertFalse(r['restored'])
        self.assertIn('restore_failure', r)
        self.assertEqual(c.deadbands, {26: [3]*6, 27: [3]*6})


if __name__ == '__main__': unittest.main()
