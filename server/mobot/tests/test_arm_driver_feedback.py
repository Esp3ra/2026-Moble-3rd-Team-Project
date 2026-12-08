"""Read recovery/arrival contracts with a fake SDK; no hardware acceptance."""
import unittest
from tests.test_arm_assembly import FakeSdk, fixture
from factory_v1.common import Fault
from devices.mycobot_pi.driver import MyCobotDriver, ReadUnavailable


class Sdk(FakeSdk):
    def __init__(self):
        super().__init__()
        self.calls=[]
        self.moving_values=[]
        self.arrival_values=[]
        self.fault_values=[]
        self.coords_values=[]
        self.after_send=None
    def send_coords(self, pose, speed, mode):
        self.calls.append(('send_coords',pose[:]))
        result=super().send_coords(pose,speed,mode)
        if self.after_send:self.after_send()
        return result
    def response(self, name, queue, default):
        self.calls.append((name,None))
        value=queue.pop(0) if self.target is not None and queue else default
        if isinstance(value,Exception):raise value
        return value
    def get_angles_coords(self):raise AssertionError('Unverified D5 GRIP_CENTER frame must not be used')
    def get_coords(self):return self.response('get_coords',self.coords_values,self.pose[:])
    def is_in_position(self,target,mode):
        assert mode==1
        return self.response('is_in_position',self.arrival_values,super().is_in_position(target,mode))
    def get_error_information(self):return self.response('get_error_information',self.fault_values,0)
    def is_moving(self):
        return self.response('is_moving',self.moving_values,0)


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.t=0.;self.sdk=Sdk();self.guards=0
        test=self
        class Evidence:
            def check(self,*args,**kwargs):test.guards+=1
        self.profile=fixture();self.profile['move_timeout_s']=6
        self.driver=MyCobotDriver({},self.profile,Evidence(),self.sdk,clock=lambda:self.t,sleep=self.sleep)
        self.target=[0.,0.,20.,0.,0.,0.]
    def sleep(self,seconds):self.t+=seconds
    def run_move(self,gate=lambda:False):self.driver.move(self.target,gate)
    def assert_one_send(self):self.assertEqual(sum(n=='send_coords' for n,_ in self.sdk.calls),1)
    def test_delayed_valid_sdk_read_over_half_second_is_accepted(self):
        read=self.sdk.get_coords
        def delayed():
            if self.sdk.target is not None:self.sleep(1.008)
            return read()
        self.sdk.get_coords=delayed
        self.run_move()
        self.assertEqual(self.driver.last_motion['state'],'measured_arrival')
        self.assert_one_send()
    def test_missing_position_recovers_from_fresh_coords_without_resend(self):
        self.sdk.coords_values=[-1]
        self.run_move()
        self.assert_one_send()
        self.assertTrue(any(r['method']=='get_coords' for r in self.driver.last_motion['read_failures']))
    def test_missing_arrival_reply_refreshes_actual_pose_and_recovers(self):
        self.sdk.arrival_values=[-1,TimeoutError('temporary read loss'),1,1,1]
        self.run_move()
        names=[n for n,_ in self.sdk.calls];i=names.index('is_in_position')
        self.assertEqual(names[i+1],'get_coords')
        self.assert_one_send()
    def test_two_position_reads_missing_never_claim_completion(self):
        self.sdk.coords_values=[-1,None]
        with self.assertRaises(ReadUnavailable):self.run_move()
        self.assert_one_send()
        self.assertNotEqual(self.driver.last_motion['state'],'measured_arrival')
    def test_continually_missing_arrival_reply_stops_at_segment_deadline(self):
        self.sdk.arrival_values=[None]*200
        with self.assertRaises(RuntimeError):self.run_move()
        self.assertGreaterEqual(self.t,self.profile['move_timeout_s'])
        self.assert_one_send()
        self.assertIsNone(self.driver.last_motion['in_position'])
    def test_positive_fault_stops_without_position_fallback(self):
        self.sdk.fault_values=[19]
        with self.assertRaises(Fault):self.run_move()
        self.assertEqual(sum(n=='get_coords' for n,_ in self.sdk.calls),1)
        self.assert_one_send()
    def test_one_fault_query_loss_requires_fresh_pose_and_valid_fault_retry(self):
        self.sdk.fault_values=[None,0]
        self.run_move()
        names=[n for n,_ in self.sdk.calls];i=names.index('send_coords')
        self.assertEqual(names[i+1:i+4],['get_error_information','get_coords','get_error_information'])
        self.assert_one_send()
    def test_repeated_unknown_fault_stops(self):
        self.sdk.fault_values=[-1,-1]
        with self.assertRaises(Fault):self.run_move()
        self.assert_one_send()
    def test_valid_out_of_corridor_pose_is_not_hidden_by_second_read(self):
        bad=self.target[:];bad[0]=3
        self.sdk.coords_values=[bad,self.target[:]]
        with self.assertRaises(Fault):self.run_move()
        self.assertEqual(sum(n=='get_coords' for n,_ in self.sdk.calls),2)
    def test_stable_short_of_target_reports_error_without_widening_tolerance(self):
        self.sdk.after_send=lambda:setattr(self.sdk,'pose',[0.,0.,18.,0.,0.,0.])
        self.sdk.arrival_values=[1,1,1]
        with self.assertRaisesRegex(RuntimeError,'허용오차 밖'):self.run_move()
        self.assertEqual(self.driver.last_motion['state'],'stable_outside_tolerance')
        self.assertLess(self.t,1)
        self.assertEqual(self.profile['position_tolerance_mm'],.5)
        self.assert_one_send()
    def test_slow_approach_outside_tolerance_is_not_false_stationary_failure(self):
        self.sdk.coords_values=[[0.,0.,z,0.,0.,0.] for z in (18.,18.2,18.4,18.6,18.8,19.,19.2,19.4,19.6,19.8,20.)]
        self.sdk.arrival_values=[1]*30
        self.sdk.moving_values=[1]*6+[0]
        self.run_move()
        self.assertEqual(self.driver.last_motion['state'],'measured_arrival')
        self.assert_one_send()
    def test_unknown_arrival_is_not_synthesized_as_stopped_or_arrived(self):
        self.sdk.arrival_values=[None]*200
        self.profile['move_timeout_s']=.35
        with self.assertRaises(RuntimeError):self.run_move()
        self.assertIsNone(self.driver.last_motion['in_position'])
    def test_cancel_after_delayed_read_is_honored_before_next_query(self):
        read=self.sdk.get_coords
        def delayed():
            if self.sdk.target is not None:self.sleep(1)
            return read()
        self.sdk.get_coords=delayed
        def gate():
            if self.t>=1:raise RuntimeError('cancelled')
            return False
        with self.assertRaisesRegex(RuntimeError,'cancelled'):self.run_move(gate)
        self.assertFalse(any(n=='is_in_position' for n,_ in self.sdk.calls))
        self.assert_one_send()
    def test_cancel_during_preflight_is_checked_before_command(self):
        read=self.sdk.get_coords
        def delayed():self.sleep(1);return read()
        self.sdk.get_coords=delayed
        def gate():
            if self.t>=1:raise RuntimeError('cancelled before command')
            return False
        with self.assertRaisesRegex(RuntimeError,'cancelled before command'):self.run_move(gate)
        self.assertFalse(any(n=='send_coords' for n,_ in self.sdk.calls))
    def test_reply_after_overall_deadline_cannot_complete(self):
        read=self.sdk.get_coords
        def delayed():
            if self.sdk.target is not None:self.sleep(1.1)
            return read()
        self.sdk.get_coords=delayed
        self.profile['move_timeout_s']=1
        with self.assertRaises(TimeoutError):self.run_move()
        self.assert_one_send()
    def test_read_exceeding_two_second_budget_is_not_hidden_by_fallback(self):
        read=self.sdk.get_coords
        def delayed():
            if self.sdk.target is not None:self.sleep(2.01)
            return read()
        self.sdk.get_coords=delayed
        with self.assertRaises(Fault):self.run_move()
        self.assertEqual(sum(n=='get_coords' for n,_ in self.sdk.calls),2)
        self.assert_one_send()
    def test_final_stop_requires_zero_after_three_stable_arrival_samples(self):
        self.sdk.moving_values=[1,None,0]
        self.run_move()
        names=[n for n,_ in self.sdk.calls]
        self.assertEqual(names[:names.index('is_moving')].count('is_in_position'),3)
        self.assertEqual(names.count('is_moving'),3)
        self.assertEqual(self.driver.last_motion['final_moving'],0)
        self.assert_one_send()
    def test_final_stop_cannot_hide_pose_change_during_stop_query(self):
        def stopped():
            self.sdk.pose[0]=3
            return 0
        self.sdk.is_moving=stopped
        with self.assertRaises(Fault):self.run_move()
        self.assertNotEqual(self.driver.last_motion['state'],'measured_arrival')
        self.assert_one_send()
    def test_unknown_final_stop_never_completes(self):
        self.sdk.moving_values=[None]*100
        self.profile['move_timeout_s']=1
        with self.assertRaises(RuntimeError):self.run_move()
        self.assertNotEqual(self.driver.last_motion['state'],'measured_arrival')
        self.assert_one_send()
    def test_explicit_resume_discards_old_arrival_samples(self):
        resumed=False
        def gate():
            nonlocal resumed
            if not resumed and sum(n=='is_in_position' for n,_ in self.sdk.calls)==2:
                resumed=True
                return True
            return False
        self.run_move(gate)
        names=[n for n,_ in self.sdk.calls]
        second_send=names.index('send_coords',names.index('send_coords')+1)
        self.assertEqual(names[second_send:].count('is_in_position'),3)
        self.assertEqual(names.count('send_coords'),2)
        self.assertEqual(self.driver.last_motion['state'],'measured_arrival')
    def test_halt_stop_failure_still_clears_and_checks_both_states(self):
        calls=[]
        def stop():
            calls.append('stop')
            raise OSError('stop failed')
        self.sdk.stop=stop
        self.sdk.clear_queue=lambda:calls.append('clear') or 1
        self.sdk.is_moving=lambda:calls.append('arm') or 0
        self.sdk.is_gripper_moving=lambda:calls.append('grip') or 0
        with self.assertRaises(Fault):self.driver.halt()
        self.assertEqual(calls,['stop','clear','arm','grip'])
        self.assertTrue(self.driver.last_halt['verified_idle'])
    def test_halt_rejected_stop_is_reported_even_if_idle_is_observed(self):
        for rejected in (-1,0,None):
            with self.subTest(ack=rejected):
                calls=[]
                self.sdk.stop=lambda:rejected
                self.sdk.clear_queue=lambda:calls.append('clear') or 1
                with self.assertRaises(Fault):self.driver.halt()
                self.assertEqual(calls,['clear'])
                self.assertTrue(self.driver.last_halt['verified_idle'])
                self.assertEqual(self.driver.last_halt['stop_acknowledgement'],rejected)
    def test_halt_rejected_gripper_stop_is_reported_after_idle(self):
        states=iter([1,0])
        self.sdk.is_gripper_moving=lambda:next(states)
        self.sdk.gripper_stop=lambda:-1
        with self.assertRaises(Fault):self.driver.halt()
        self.assertTrue(self.driver.last_halt['verified_idle'])
        self.assertEqual(self.driver.last_halt['gripper_stop_acknowledgement'],-1)
    def test_halt_clear_failure_still_checks_both_states(self):
        calls=[]
        self.sdk.clear_queue=lambda:None
        self.sdk.is_moving=lambda:calls.append('arm') or 0
        self.sdk.is_gripper_moving=lambda:calls.append('grip') or 0
        with self.assertRaises(Fault):self.driver.halt()
        self.assertEqual(calls,['arm','grip'])
    def test_halt_single_read_failure_recovers_without_touching_loaded_grip(self):
        self.sdk.moving_values=[TimeoutError('query failed'),0]
        self.sdk.target=self.target
        self.sdk.gripper_stop=lambda:self.fail('stationary grip must remain untouched')
        self.sdk.set_gripper_value=lambda *args:self.fail('loaded grip must remain untouched')
        self.driver.halt()
        self.assertTrue(self.driver.last_halt['verified_idle'])
        self.assertTrue(self.driver.last_halt['read_failures'])
    def test_halt_missing_arm_feedback_still_checks_and_stops_moving_gripper(self):
        calls=[]
        self.sdk.clear_queue=lambda:calls.append('clear') or 1
        self.sdk.is_moving=lambda:None
        self.sdk.is_gripper_moving=lambda:1 if 'gripper_stop' not in calls else 0
        self.sdk.gripper_stop=lambda:calls.append('gripper_stop') or 1
        with self.assertRaises(RuntimeError):self.driver.halt()
        self.assertEqual(calls,['clear','gripper_stop'])
        self.assertFalse(self.driver.last_halt['verified_idle'])
    def test_vision_failure_is_not_transient_serial_failure(self):
        original=self.driver.evidence.check
        def check(*args,**kwargs):
            if self.sdk.target is not None:raise RuntimeError('camera guard failed')
            return original(*args,**kwargs)
        self.driver.evidence.check=check
        with self.assertRaisesRegex(RuntimeError,'camera guard'):self.run_move()
        self.assert_one_send()

    def test_legacy_commands_block_sdk_transport_retransmission(self):
        from tests.test_arm_simple_move import RetryingWireSdk
        for method in ('send_coords', 'set_gripper_value'):
            with self.subTest(method=method):
                self.driver.sdk = RetryingWireSdk()
                with self.assertRaisesRegex(RuntimeError, '중복 명령 전송'):
                    self.driver.call(method)
                self.assertEqual(self.driver.sdk.writes, [(b'target', True)])
                self.assertNotIn('_write', self.driver.sdk.__dict__)

    def test_legacy_halt_guards_each_write_and_still_checks_idle(self):
        writes = []
        self.sdk._write = lambda packet: writes.append(packet)
        def retry(name):
            def send():
                for _ in range(3): self.sdk._write(name)
                return 1
            return send
        self.sdk.stop = retry('stop')
        self.sdk.clear_queue = retry('clear_queue')
        self.sdk.gripper_stop = retry('gripper_stop')
        self.sdk.is_moving = lambda: 0
        grip = iter([1, 0])
        self.sdk.is_gripper_moving = lambda: next(grip)
        with self.assertRaises(Fault): self.driver.halt()
        self.assertEqual(writes, ['stop', 'clear_queue', 'gripper_stop'])
        self.assertTrue(self.driver.last_halt['verified_idle'])
        self.assertEqual(len(self.driver.last_halt['command_failures']), 3)

    def test_legacy_reads_can_retry_transport_without_resending_motion(self):
        from tests.test_arm_simple_move import RetryingWireSdk
        self.driver.sdk = RetryingWireSdk()
        self.assertIsNone(self.driver.call('get_angles'))
        self.assertEqual(self.driver.call('get_angles'), [1.] * 6)
        self.assertEqual(self.driver.sdk.writes, [(b'read', False)] * 4)


if __name__=='__main__':unittest.main()
