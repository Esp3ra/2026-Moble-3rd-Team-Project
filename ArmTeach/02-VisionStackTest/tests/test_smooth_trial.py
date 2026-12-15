"""Bounded held-motion comparison; software doubles do not prove smoothness."""
import threading
import unittest
from unittest.mock import patch

import test_precise_jog as protocol_tests
from precise_jog import frame
from robot import RobotAdapter
from joint_encoder import encoder_angle, DEGREES_PER_COUNT, POLARITY


class SmoothTrialProtocolTests(unittest.TestCase):
    def setUp(self):
        harness=protocol_tests.PreciseProtocolTests()
        self.server=harness.server()
        self.client,self.requests=harness.client(self.server)

    def test_capability_is_read_only(self):
        self.assertEqual(self.client.smooth_trial_version(),4)
        self.server.read.assert_not_called()
        self.server.write_goal.assert_not_called()

    def test_all_twelve_directions_one_native_goal_for_small_click_and_large_hold(self):
        for distance in (6,11,17,23,28,34,56,112):
            for joint in range(1,7):
                for direction in (0,1):
                    self.setUp()
                    target=2048+POLARITY[joint-1]*(1 if direction else -1)*distance
                    q=[0.]*6;q[joint-1]=encoder_angle(joint-1,target)
                    self.client.manual_smooth_trial(q,1,joint_id=joint,direction=direction)
                    self.server.write_goal.assert_called_once_with(joint,target,50,1)
                    self.assertEqual(self.requests[0][7],16)
                    for _ in range(3):self.client.precise_state(joint)
                    self.assertEqual(self.server.write_goal.call_count,1)

    def test_invalid_joint_or_above_ten_degree_trial_bound_never_writes_goal(self):
        for joint,target in ((0,1992),(7,1992),(2,1935),(2,2161)):
            self.setUp()
            sign=1 if target>2048 else 0
            result=self.server.handle(frame(16,bytes([joint])+target.to_bytes(2,'big')+bytes([sign,1])))
            self.assertEqual(result[8],1)
            self.server.write_goal.assert_not_called()

    def test_legacy_manual_limit_stays_below_five_degrees(self):
        result=self.server.handle(frame(1,b'\x02\x07\xc8\x00'))
        self.assertEqual(result[8],1)
        self.server.write_goal.assert_not_called()

    def test_second_goal_is_rejected_and_stopped_without_retarget(self):
        q=[0.]*6;q[1]=encoder_angle(1,1936)
        self.client.manual_smooth_trial(q,1,joint_id=2,direction=1)
        with self.assertRaisesRegex(RuntimeError,'requires STOP'):
            self.client.manual_smooth_trial(q,1,joint_id=2,direction=1)
        self.assertEqual([c.args for c in self.server.write_goal.call_args_list],
                         [(2,1936,50,1),(2,2048,50,1)])

    def test_old_capability_fails_closed(self):
        for old in (b'\x01',b'\x02',b'\x03'):
            with patch.object(self.client,'_precise',return_value=old):
                with self.assertRaises(RuntimeError):self.client.smooth_trial_version()
        self.server.write_goal.assert_not_called()

    def test_speed_two_keeps_atomic_goal_and_stop_preserves_speed_and_hold_offset(self):
        # Loaded joint keeps its existing holding effort at start and STOP.
        original=self.server.read.side_effect
        self.server.read.side_effect=lambda j,a,n=1: ((2055).to_bytes(2,'little') if a in (42,67) else original(j,a,n))
        q=[0.]*6;q[0]=encoder_angle(0,1992)
        self.client.manual_smooth_trial(q,2,joint_id=1,direction=1)
        self.server.write_goal.assert_called_once_with(1,1999,100,1)
        self.assertEqual(self.client.last_manual_goal['raw_speed_command'],100)
        self.assertEqual(self.client.last_manual_goal['speed_level'],2)
        self.server.position=lambda j:2025
        self.client.precise_stop()
        self.assertEqual(self.server.write_goal.call_args.args,(1,2032,100,1))
        self.assertTrue(all(c.args[0]==1 for c in self.server.read.call_args_list))

    def test_speed_unit_is_derived_from_phase_without_changing_phase(self):
        original=self.server.read.side_effect
        self.server.read.side_effect=lambda j,a,n=1: b'\x00' if a==18 else original(j,a,n)
        q=[0.]*6;q[0]=encoder_angle(0,1992)
        self.client.manual_smooth_trial(q,2,joint_id=1,direction=1)
        self.server.write_goal.assert_called_once_with(1,1992,2,1)
        self.assertEqual(self.client.last_manual_goal['raw_speed_command'],2)

    def test_invalid_speed_rejected_by_client_and_server_before_native_write(self):
        for speed in (0,3,50,True,1.5):
            with self.assertRaises(ValueError):self.client.manual_smooth_trial([1]*6,speed,joint_id=1,direction=1)
        self.assertEqual(self.requests,[])
        for payload in (b'\x01\x07\xc8\x00',b'\x01\x07\xc8\x00\x00',b'\x01\x07\xc8\x00\x03'):
            self.assertEqual(self.server.handle(frame(16,payload))[8],1)
        self.server.read.assert_not_called();self.server.write_goal.assert_not_called()

    def test_mismatched_speed_ack_is_not_accepted_as_success(self):
        reply=b''.join(n.to_bytes(2,'big') for n in (2048,1992,2048,1992,50))
        q=[0.]*6;q[0]=encoder_angle(0,1992)
        with patch.object(self.client,'_precise',return_value=reply):
            with self.assertRaisesRegex(ConnectionError,'속도 응답'):
                self.client.manual_smooth_trial(q,2,joint_id=1,direction=1)


class SmoothTrialRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.arm=RobotAdapter();self.arm.connect();self.arm.hold()
        self.arm.prepare_fine_jog()
        self.held=threading.Event();self.held.set()

    def tearDown(self):self.arm.disconnect()

    def run_trial(self,axis=1,limit=5.):
        return self.arm.jog_smooth_trial(axis,1,None,self.held.is_set,lambda:True,travel_limit=limit)

    def test_held_input_sends_only_one_goal_and_records_feedback(self):
        state=self.run_trial()
        moves=[a for a in self.arm.actions if a[0]=='smooth_trial']
        self.assertEqual(len(moves),1)
        self.assertAlmostEqual(state['angles'][1],56*DEGREES_PER_COUNT)
        self.assertEqual(sum(a[0]=='hold_target' for a in self.arm.actions),1)
        self.assertFalse(any(a[0] in ('manual_stream','move_angles','release') for a in self.arm.actions))
        self.assertTrue(self.arm.last_smooth_trace['completed'])
        self.assertGreaterEqual(len(self.arm.last_smooth_trace['samples']),3)

    def test_ten_degree_hold_has_one_goal_no_replenishment_and_exact_trace(self):
        state=self.run_trial(limit=10.)
        moves=[a for a in self.arm.actions if a[0]=='smooth_trial']
        self.assertEqual(len(moves),1)
        self.assertAlmostEqual(state['angles'][1],112*DEGREES_PER_COUNT)
        trace=self.arm.last_smooth_trace
        self.assertEqual(trace['travel_limit_deg'],10.)
        self.assertEqual(trace['motion_goal_count'],1)
        self.assertTrue(trace['stop_acknowledged'])
        self.assertFalse(any(a[0] in ('smooth_stream','manual_stream','move_angles','release') for a in self.arm.actions))

    def test_ten_degree_release_during_motion_stops_without_second_goal(self):
        original=self.arm.robot.manual_smooth_trial
        def begin(q,speed,**kwargs):
            result=original(q,speed,**kwargs)
            self.arm.robot.q[1]=2.
            self.held.clear()
            return result
        with patch.object(self.arm.robot,'manual_smooth_trial',side_effect=begin):
            state=self.run_trial(limit=10.)
        self.assertEqual(state['angles'][1],2.)
        self.assertEqual(sum(a[0]=='smooth_trial' for a in self.arm.actions),1)
        self.assertEqual(sum(a[0]=='stop' for a in self.arm.actions),1)
        self.assertFalse(self.arm.last_smooth_trace['completed'])

    def test_lost_motion_ack_never_retries(self):
        def lost(*args,**kwargs):raise ConnectionError('ACK lost')
        with patch.object(self.arm.robot,'manual_smooth_trial',side_effect=lost) as move:
            with self.assertRaises(ConnectionError):self.run_trial(limit=10.)
        move.assert_called_once()
        self.assertEqual(self.arm.last_smooth_trace['motion_goal_count'],1)
        self.assertEqual(sum(a[0]=='stop' for a in self.arm.actions),1)

    def test_release_before_start_sends_no_goal(self):
        self.held.clear();self.run_trial()
        self.assertFalse(any(a[0]=='smooth_trial' for a in self.arm.actions))

    def test_release_during_goal_ack_cancels_without_resending(self):
        original=self.arm.robot.manual_smooth_trial
        def release(q,speed,**kwargs):
            result=original(q,speed,**kwargs)
            self.arm.robot.q[1]=.2
            self.held.clear()
            return result
        with patch.object(self.arm.robot,'manual_smooth_trial',side_effect=release):
            self.run_trial()
        self.assertEqual(sum(a[0]=='smooth_trial' for a in self.arm.actions),1)
        self.assertEqual(sum(a[0]=='stop' for a in self.arm.actions),1)
        self.assertFalse(self.arm.last_smooth_trace['completed'])

    def test_zero_moving_flag_during_progress_does_not_stop_at_first_plateau(self):
        original=self.arm.robot.manual_smooth_trial
        target=[None]; reads=[0]
        def begin(q,speed,**kwargs):
            result=original(q,speed,**kwargs)
            target[0]=q[1];self.arm.robot.q[1]=0.
            return result
        def feedback():
            if target[0] is not None:
                reads[0]+=1
                self.arm.robot.q[1]=min(target[0],(reads[0]//3)*.8)
            return self.arm.robot.q[:]
        with patch.object(self.arm.robot,'manual_smooth_trial',side_effect=begin), \
             patch.object(self.arm.robot,'get_angles',side_effect=feedback):
            state=self.run_trial()
        self.assertAlmostEqual(state['angles'][1],target[0])
        self.assertEqual(sum(a[0]=='smooth_trial' for a in self.arm.actions),1)
        self.assertFalse(any(a[0]=='stop' for a in self.arm.actions))

    def test_invalid_axes_are_rejected_before_motion(self):
        for axis in (-1,6,True):
            self.arm.last_smooth_trace={'completed':True,'old_record':True}
            with self.assertRaises(ValueError):self.run_trial(axis)
            self.assertIsNone(self.arm.last_smooth_trace)
        self.assertFalse(any(a[0]=='smooth_trial' for a in self.arm.actions))

    def test_speed_two_reaches_runner_and_trace_with_one_goal(self):
        state=self.arm.jog_smooth_trial(0,1,None,self.held.is_set,lambda:True,travel_limit=5.,speed_level=2)
        moves=[a for a in self.arm.actions if a[0]=='smooth_trial']
        self.assertEqual(len(moves),1);self.assertEqual(moves[0][2],2)
        self.assertAlmostEqual(state['angles'][0],56*DEGREES_PER_COUNT)
        self.assertEqual(self.arm.last_smooth_trace['speed_level'],2)

    def test_invalid_speed_fails_before_motor_command(self):
        for speed in (0,3,True,1.5):
            with self.assertRaises(ValueError):
                self.arm.jog_smooth_trial(0,1,None,self.held.is_set,lambda:True,speed_level=speed)
        self.assertFalse(any(a[0]=='smooth_trial' for a in self.arm.actions))

    def test_all_axes_and_directions_finish_only_selected_goal(self):
        for axis in range(6):
            for direction in (0,1):
                before=self.arm.robot.get_angles();count=len(self.arm.actions)
                # A new UI input resets the previous completed STOP request.
                self.arm.reset_stop(permit=self.held.is_set)
                result=self.arm.jog_smooth_trial(axis,direction,None,self.held.is_set,lambda:True,travel_limit=1.5)
                delta=[round(y-x,5) for x,y in zip(before,result['angles'])]
                self.assertAlmostEqual(delta[axis],(1 if direction else -1)*17*DEGREES_PER_COUNT,places=4)
                self.assertTrue(all(v==0 for i,v in enumerate(delta) if i!=axis))
                actions=self.arm.actions[count:]
                moves=[a for a in actions if a[0]=='smooth_trial']
                self.assertEqual(len(moves),1);self.assertEqual(moves[0][3:5],(axis+1,direction))
                self.assertTrue(self.arm.last_smooth_trace['completed'])

    def test_stable_partial_travel_keeps_goal_but_does_not_claim_arrival_or_retry(self):
        from fine_jog import PartialJogResponse
        original=self.arm.robot.manual_smooth_trial
        def partial(q,speed,**kwargs):
            result=original(q,speed,**kwargs);self.arm.robot.q[3]=.4;return result
        with patch.object(self.arm.robot,'manual_smooth_trial',side_effect=partial):
            with self.assertRaises(PartialJogResponse):self.run_trial(axis=3,limit=1.5)
        self.assertEqual(sum(a[0]=='smooth_trial' for a in self.arm.actions),1)
        self.assertEqual(sum(a[0]=='hold_target' for a in self.arm.actions),1)
        self.assertFalse(self.arm.last_smooth_trace['completed'])
        self.assertIsNone(self.arm.fine_jog.fault)


if __name__=='__main__':unittest.main()
