"""Continuous held-target path. These checks do not assert physical smoothness."""
import threading
import time
import unittest
from unittest.mock import patch

import test_continuous_jog as continuous_tests
from joint_encoder import POLARITY
from robot import RobotAdapter


class SmoothProtocolTests(unittest.TestCase):
    def setUp(self):
        h=continuous_tests.ContinuousProtocolTests();h.setUp();self.h=h

    def move(self,joint=2,direction=1,limit=None):
        return self.h.client.manual_smooth_stream(joint_id=joint,direction=direction,travel_limit=limit)

    def test_capability_no_servo_access(self):
        self.assertEqual(self.h.client.smooth_stream_version(),1)
        self.h.server.read.assert_not_called();self.h.server.write_goal.assert_not_called()

    def test_twelve_directions_extend_before_arrival_without_intermediate_stop(self):
        for joint in range(1,7):
            for direction in (0,1):
                with self.subTest(joint=joint,direction=direction):
                    self.setUp();h=self.h
                    sign=POLARITY[joint-1]*(1 if direction else -1)
                    h.goals[joint-1]=2042
                    self.move(joint,direction)
                    h.server.write_goal.assert_called_once_with(joint,2042+sign*56,50,1)
                    h.moving[joint-1]=1
                    for travel in (12,24,40,60,72):
                        h.positions[joint-1]=2048+sign*travel
                        self.move(joint,direction)
                        self.assertEqual(h.goals[joint-1],2042+sign*(travel+56))
                    self.assertEqual(sum(c.args==(joint,66) for c in h.server.read.call_args_list),1)
                    self.assertTrue(all(c.args[0]==joint and c.args[2:]==(50,1) for c in h.server.write_goal.call_args_list))
                    h.client.precise_stop()
                    self.assertEqual(h.goals[joint-1],2042+sign*72)
                    self.assertIsNone(h.server.smooth_stream)
                    self.assertTrue(all(h.goals[i]==2048 for i in range(6) if i!=joint-1))

    def test_stalled_feedback_never_accumulates_targets_or_elapsed_budget(self):
        self.move()
        for _ in range(60):
            self.h.now+=10;self.move()
        self.h.server.write_goal.assert_called_once_with(2,1992,50,1)
        self.h.positions[1]=2036;self.move()
        self.assertEqual(self.h.goals[1],1980)

    def test_jitter_does_not_reverse_or_rewrite_each_encoder_count(self):
        self.move()
        for p in (2047,2048,2046,2042):
            self.h.positions[1]=p;self.move()
        self.assertEqual(self.h.server.write_goal.call_count,1)
        self.h.positions[1]=2040;self.move()
        self.assertEqual(self.h.goals[1],1984)

    def test_ten_degree_cap_never_extends_past_112_counts(self):
        for direction in (0,1):
            self.setUp();h=self.h;sign=1 if direction==0 else -1
            self.move(direction=direction,limit=10.)
            for travel in (15,39,54,58,80,106,110,112):
                h.positions[1]=2048+sign*travel
                self.move(direction=direction,limit=10.)
                self.assertLessEqual(abs(h.goals[1]-2048),112)
            self.assertTrue(h.client.last_stream_goal['limit_goal_sent'])
            self.assertEqual(h.goals[1],2048+sign*112)

    def test_change_axis_direction_or_mode_stops_without_new_target(self):
        for alternative in ('axis','direction','legacy','click'):
            self.setUp();self.move();h=self.h
            with self.assertRaises(RuntimeError):
                if alternative=='axis':self.move(joint=3)
                elif alternative=='direction':self.move(direction=0)
                elif alternative=='legacy':h.client.manual_stream(joint_id=2,direction=1,lead=1.5)
                else:h.client.manual_step([0.,1.,0.,0.,0.,0.],1,joint_id=2,direction=1)
            self.assertEqual(h.server.write_goal.call_count,2) # initial, selected STOP
            self.assertTrue(all(c.args[0]==2 for c in h.server.write_goal.call_args_list))

    def test_limit_external_change_and_overshoot_reject(self):
        self.h.positions[0]=136;self.h.goals[0]=136
        with self.assertRaisesRegex(RuntimeError,'Joint limit'):self.move(joint=1)
        self.h.server.write_goal.assert_not_called()
        self.setUp();self.move();self.h.goals[1]-=8
        with self.assertRaisesRegex(RuntimeError,'outside'):self.move()
        self.assertEqual(self.h.server.write_goal.call_count,2)
        self.setUp();self.move();self.h.positions[1]=1980
        with self.assertRaisesRegex(RuntimeError,'exceeded'):self.move()
        self.assertEqual(self.h.server.write_goal.call_count,2)

    def test_lost_ack_stops_selected_axis_without_retry(self):
        self.h.server.write_goal.side_effect=[TimeoutError('lost ACK'),None]
        with self.assertRaisesRegex(RuntimeError,'lost ACK'):self.move(joint=3,direction=0)
        self.assertEqual([c.args for c in self.h.server.write_goal.call_args_list],[(3,1992,50,1),(3,2048,50,1)])

    def test_torque_mode_initial_motion_unchanged(self):
        for address,value in ((40,b'\x00'),(33,b'\x01'),(66,b'\x01')):
            self.setUp();read=self.h.server.read.side_effect
            self.h.server.read.side_effect=lambda j,a,n=1:value if a==address else read(j,a,n)
            with self.assertRaises(RuntimeError):self.move()
            self.h.server.write_goal.assert_not_called()


class SmoothRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.arm=RobotAdapter();self.arm.connect();self.arm.hold();self.arm.prepare_fine_jog()
        self.held=threading.Event();self.held.set()
    def tearDown(self):self.arm.disconnect()
    def run_hold(self,axis=1,limit=None,alive=lambda:True):
        return self.arm.jog_smooth_continuous(axis,1,None,self.held.is_set,alive,travel_limit=limit)

    def test_real_progress_extends_while_moving_and_release_is_one_stop(self):
        timer=threading.Timer(.5,self.held.clear);timer.start()
        try:state=self.run_hold()
        finally:timer.cancel()
        moves=[a for a in self.arm.actions if a[0]=='smooth_stream']
        self.assertGreaterEqual(len(moves),3)
        self.assertTrue(all(a[1:4]==(2,1,None) for a in moves))
        self.assertGreater(state['angles'][1],.4)
        self.assertEqual(sum(a[0]=='stop' for a in self.arm.actions),1)
        self.assertFalse(any(a[0] in ('manual_step','hold_target','release','move_angles','gripper_stop') for a in self.arm.actions))
        trace=self.arm.last_smooth_trace
        self.assertTrue(trace['stop_acknowledged']);self.assertTrue(trace['simulated'])
        count=len(self.arm.actions);time.sleep(.1);self.assertEqual(len(self.arm.actions),count)

    def test_release_before_first_goal_never_moves(self):
        self.held.clear();self.run_hold()
        self.assertFalse(any(a[0]=='smooth_stream' for a in self.arm.actions))

    def test_ten_degree_trial_stops_without_restarting_when_still_held(self):
        state=self.run_hold(limit=10.)
        self.assertTrue(self.held.is_set())
        self.assertLessEqual(state['angles'][1],10.)
        self.assertGreater(state['angles'][1],9.)
        self.assertTrue(self.arm.last_smooth_trace['limit_stopped'])
        self.assertEqual(sum(a[0]=='stop' for a in self.arm.actions),1)
        self.assertFalse(self.arm.last_smooth_trace.get('failure'))

    def test_release_during_ack_no_next_target(self):
        original=self.arm.robot.manual_smooth_stream
        def release(**kwargs):
            result=original(**kwargs);self.held.clear();return result
        with patch.object(self.arm.robot,'manual_smooth_stream',side_effect=release):self.run_hold()
        self.assertEqual(sum(a[0]=='smooth_stream' for a in self.arm.actions),1)
        self.assertEqual(sum(a[0]=='stop' for a in self.arm.actions),1)

    def test_other_axis_drift_stops_without_replenishing(self):
        original=self.arm.robot.manual_smooth_stream
        def drift(**kwargs):
            result=original(**kwargs);self.arm.robot.q[4]=.7;return result
        with patch.object(self.arm.robot,'manual_smooth_stream',side_effect=drift),self.assertRaisesRegex(RuntimeError,'J5'):
            self.run_hold()
        self.assertEqual(sum(a[0]=='smooth_stream' for a in self.arm.actions),1)
        self.assertTrue(self.arm.last_stop['arm_acknowledged'])

    def test_temperature_and_heartbeat_keep_existing_stop_rules(self):
        with self.assertRaisesRegex(RuntimeError,'화면 응답'):
            self.run_hold(alive=lambda:not any(a[0]=='smooth_stream' for a in self.arm.actions))
        self.assertTrue(self.arm.last_stop['arm_acknowledged'])
        self.assertEqual(sum(a[0]=='smooth_stream' for a in self.arm.actions),1)

    def test_lost_reply_no_auto_reconnect_or_retry(self):
        with patch.object(self.arm.robot,'manual_smooth_stream',side_effect=ConnectionError('lost')),self.assertRaises(ConnectionError):
            self.run_hold()
        self.assertTrue(self.arm.fine_jog.closed.is_set())


if __name__=='__main__':unittest.main()
