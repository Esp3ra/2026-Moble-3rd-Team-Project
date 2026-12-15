from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from robot import RobotAdapter, Cancelled
from fine_jog import FineJog, NoJogResponse, PartialJogResponse
from joint_encoder import encoder_angle, DEGREES_PER_COUNT
BOUNDS=[120,180,-30,30,150,210]

class HoldJogTests(unittest.TestCase):
    def test_both_directions_use_selected_feedback_preserving_other_goals(self):
        # Recorded failure: J1 actual -2.90, cached goal -3.70. A +1.5
        # click used to send -2.20, only +0.70 from feedback.
        for axis in range(6):
            for direction in (0,1):
                self.arm.stop_fine_jog(wait=True)
                self.arm.jog_targets=None; self.arm.jog_reference=None
                self.arm.robot.q=[-.3]*6
                self.arm.robot.planned=[-.3]*6
                self.arm.robot.q[axis]=-2.90
                self.arm.robot.planned[axis]=-3.70 if direction else -2.10
                self.prepare(); self.held.set()
                before=self.arm.robot.q[:]; goals=self.arm.jog_targets[:]
                self.arm.jog_hold(axis,direction,BOUNDS,self.held.is_set,lambda:True,step=1.5,repeat=False)
                sent=self.moves()[-1][1]
                self.assertAlmostEqual(sent[axis],before[axis]+(1.5 if direction else -1.5))
                for other in range(6):
                    if other!=axis: self.assertEqual(sent[other],goals[other])

    def test_interrupted_goal_is_not_resumed_by_a_different_joint(self):
        self.prepare(); original=self.arm.robot.manual_step
        def interrupted(target,speed,**kwargs):
            ack=original(target,speed,**kwargs)
            self.arm.robot.q[3]=.2
            self.held.clear();return ack
        with patch.object(self.arm.robot,'manual_step',side_effect=interrupted):self.run_jog()
        self.assertAlmostEqual(self.arm.jog_targets[3],.2)
        self.arm.reset_stop();self.arm.prepare_fine_jog(BOUNDS)
        self.assertAlmostEqual(self.arm.jog_targets[3],.2)
        self.held.set()
        self.arm.jog_hold(0,1,BOUNDS,self.held.is_set,lambda:True,repeat=False)
        self.assertAlmostEqual(self.arm.robot.q[3],.2)

    def test_failed_selected_motion_records_post_stop_pose_before_reprepare(self):
        self.prepare(); original=self.arm.robot.manual_step
        def overshoot(target,speed,**kwargs):
            ack=original(target,speed,**kwargs);self.arm.robot.q[3]+= .41;return ack
        with patch.object(self.arm.robot,'manual_step',side_effect=overshoot),self.assertRaisesRegex(RuntimeError,'목표 구간'):
            self.run_jog()
        self.assertAlmostEqual(self.arm.jog_reference[3],1.41)
        self.arm.reset_stop();self.arm.prepare_fine_jog(BOUNDS)
        self.assertIsNone(self.arm.fine_jog.fault)

    def test_loaded_joint_goals_do_not_ratchet_across_presses(self):
        self.arm.robot.q[4]=.4
        self.prepare(); goals=[]
        original=self.arm.robot.manual_step
        def loaded(target,speed,**kwargs):
            goals.append(target[:]); ack=original(target,speed,**kwargs)
            self.arm.robot.q[4]=.4 # Loaded axis stays put; no holding target is reissued.
            self.held.clear(); return ack
        with patch.object(self.arm.robot,'manual_step',side_effect=loaded):
            for _ in range(5):
                self.held.set(); self.arm.reset_stop(); self.run_jog()
        self.assertEqual([q[4] for q in goals],[.4]*5)
        self.assertAlmostEqual(self.arm.robot.q[4],.4)

    def test_unselected_reference_does_not_rebase_between_presses(self):
        self.prepare(); original=self.arm.robot.manual_step
        def drift(target,speed,**kwargs):
            old=self.arm.robot.q[4]; ack=original(target,speed,**kwargs)
            self.arm.robot.q[4]=old+.3;self.held.clear();return ack
        with patch.object(self.arm.robot,'manual_step',side_effect=drift):
            self.run_jog();self.held.set();self.arm.reset_stop()
            with self.assertRaisesRegex(RuntimeError,'선택하지 않은 J5'):self.run_jog()

    def test_single_step_never_repeats_even_with_button_held(self):
        self.prepare()
        self.arm.jog_hold(3,1,BOUNDS,self.held.is_set,lambda:True,step=1.,repeat=False)
        self.assertEqual(len(self.moves()),1)
        self.assertEqual(self.arm.robot.q[3],1.)
        self.assertTrue(self.arm.last_stop['arm_acknowledged'])

    def test_pointer_release_stops_arm_only_explicit_stop_still_stops_both(self):
        self.prepare(); original=self.arm.robot.manual_step
        def once(*args,**kwargs):
            ack=original(*args,**kwargs); self.held.clear(); return ack
        with patch.object(self.arm.robot,'manual_step',side_effect=once): self.run_jog()
        self.assertTrue(self.arm.last_stop['arm_acknowledged'])
        self.assertFalse(self.arm.last_stop['gripper_requested'])
        self.assertNotIn(('gripper_stop',),self.arm.actions)
        self.arm.stop()
        self.assertTrue(self.arm.last_stop['gripper_requested'])
        self.assertTrue(self.arm.last_stop['gripper_acknowledged'])

    def setUp(self):
        self.arm=RobotAdapter(); self.arm.connect(); self.arm.hold()
        self.held=threading.Event(); self.held.set()
    def tearDown(self): self.arm.disconnect()
    def moves(self): return [a for a in self.arm.actions if a[0] in ('set_encoder','manual_step','move_angles','jog_angle','move_coords')]
    def prepare(self):
        self.arm.reset_stop()
        self.arm.prepare_fine_jog(BOUNDS)
    def run_jog(self,axis=3,direction=1,alive=lambda:True):
        return self.arm.jog_hold(axis,direction,BOUNDS,self.held.is_set,alive)
    def test_all_twelve_directions_only_send_selected_axis(self):
        for axis in range(6):
            for direction in (0,1):
                self.held.set(); self.prepare()
                before=self.arm.robot.q[:]; count=len(self.moves())
                timer=threading.Timer(.24,self.held.clear); timer.start()
                result=self.run_jog(axis,direction); timer.join()
                sent=self.moves()[count:]
                self.assertGreater(len(sent),0)
                self.assertTrue(all(m[0]=='manual_step' and m[2]==1 and all(m[1][i]==before[i] for i in range(6) if i!=axis) for m in sent))
                self.assertGreater((result['angles'][axis]-before[axis])*(1 if direction else -1),0)
                for i in range(6):
                    if i!=axis: self.assertEqual(result['angles'][i],before[i])
                self.assertEqual(result['moving'],0)
                self.assertTrue(self.arm.robot.enabled)
    def test_one_goal_at_a_time_waits_for_measured_settling(self):
        self.prepare(); sent=[]; original=self.arm.robot.manual_step
        def record(*args,**kwargs):
            sent.append((time.monotonic(),args[0][3])); return original(*args,**kwargs)
        timer=threading.Timer(1.06,self.held.clear); timer.start()
        with patch.object(self.arm.robot,'manual_step',side_effect=record): self.run_jog()
        timer.join()
        self.assertGreaterEqual(len(sent),2)
        for (t0,q0),(t1,q1) in zip(sent,sent[1:]):
            self.assertAlmostEqual(q1-q0,1.,places=6)
            self.assertGreaterEqual(t1-t0,.09)  # Two feedback samples, no .5s dwell.
        self.assertLess(sent[1][0]-sent[0][0],.45)
        self.assertTrue(self.arm.robot.enabled)
    def test_release_before_start_never_sends_motion(self):
        self.prepare(); self.held.clear(); self.run_jog()
        self.assertEqual(self.moves(),[])
    def test_no_torque_unknown_enable_and_unprepared_reject(self):
        with self.assertRaisesRegex(RuntimeError,'연결 상태'): self.run_jog()
        for enabled in (None,True):
            self.arm.reset_stop()
            with patch.object(self.arm.robot,'is_all_servo_enable',return_value=enabled), self.assertRaisesRegex(RuntimeError,'자세 유지'):
                self.arm.prepare_fine_jog(BOUNDS)
        with patch.object(self.arm.robot,'is_all_servo_enable',return_value=0):
            self.prepare()
            with self.assertRaisesRegex(RuntimeError,'자세 유지'): self.run_jog()
        self.assertEqual(self.moves(),[])
    def test_stop_latch_and_busy_no_queue(self):
        self.prepare(); self.arm.stop()
        with self.assertRaises(Cancelled): self.run_jog()
        self.prepare()
        self.arm.fine_jog.close(wait=True)
        with self.arm._operation,self.assertRaisesRegex(RuntimeError,'대기열'): self.run_jog()
        self.assertEqual(self.moves(),[])
    def test_ui_loss_after_first_target_stops(self):
        self.prepare()
        with self.assertRaisesRegex(RuntimeError,'화면 응답'):
            self.run_jog(alive=lambda:not self.moves())
        self.assertEqual(len(self.moves()),1)
        self.assertEqual(self.arm.robot.q[3],1.)
    def test_other_joint_change_stops_before_second_target(self):
        self.prepare(); original=self.arm.robot.manual_step
        def move(*args,**kwargs):
            ack=original(*args,**kwargs); self.arm.robot.q[5]+=2.1; return ack
        with patch.object(self.arm.robot,'manual_step',side_effect=move),self.assertRaisesRegex(RuntimeError,'선택하지 않은 J6'):
            self.run_jog()
        self.assertEqual(len(self.moves()),1)

    def test_transient_other_axis_stops_first_then_allows_only_a_new_press(self):
        self.prepare(); watch=self.arm.fine_jog
        original_move=self.arm.robot.manual_step
        original_stop=self.arm.robot.precise_stop
        before=self.arm.robot.q[:]
        def move(*args,**kwargs):
            ack=original_move(*args,**kwargs)
            self.arm.robot.q[4]=before[4]+.61
            return ack
        def stop():
            self.assertAlmostEqual(self.arm.robot.q[4]-before[4],.61)
            ack=original_stop()
            self.arm.robot.q[4]=before[4]+.09
            return ack
        with patch.object(self.arm.robot,'manual_step',side_effect=move), \
             patch.object(self.arm.robot,'precise_stop',side_effect=stop) as stopped:
            state=self.run_jog()  # held remains set: must NOT send a second goal
        stopped.assert_called_once_with()
        self.assertEqual(len(self.moves()),1)
        self.assertIn('자동 재개 없음',state['manual_pause'])
        self.assertIsNone(watch.fault)
        self.assertFalse(watch.closed.is_set())
        self.assertEqual(self.arm.jog_reference[4],before[4])
        self.arm.reset_stop()
        self.arm.jog_hold(3,0,BOUNDS,self.held.is_set,lambda:True,repeat=False)
        self.assertEqual(len(self.moves()),2)

    def test_recovery_requires_small_excursion_return_and_healthy_torque(self):
        for peak,remaining,enabled in ((1.2,.0,1),(.61,.4,1),(.61,.09,0)):
            with self.subTest(peak=peak,remaining=remaining,enabled=enabled):
                self.arm.stop_fine_jog(wait=True)
                self.arm.jog_targets=None; self.arm.jog_reference=None
                self.arm.robot.q=[0.]*6; self.arm.robot.planned=[0.]*6
                self.arm.robot.enabled=True; self.prepare(); self.held.set()
                watch=self.arm.fine_jog
                original_move=self.arm.robot.manual_step
                original_stop=self.arm.robot.precise_stop
                def move(*args,**kwargs):
                    ack=original_move(*args,**kwargs);self.arm.robot.q[4]=peak;return ack
                def stop():
                    ack=original_stop();self.arm.robot.q[4]=remaining
                    self.arm.robot.enabled=bool(enabled);return ack
                with patch.object(self.arm.robot,'manual_step',side_effect=move), \
                     patch.object(self.arm.robot,'precise_stop',side_effect=stop), \
                     self.assertRaises(RuntimeError):
                    self.run_jog()
                self.assertTrue(watch.closed.is_set())
                self.assertIsNotNone(watch.fault)
    def test_delay_and_release_during_query_prevent_late_motion(self):
        self.prepare(); original=self.arm.robot.get_angles
        def slow(): time.sleep(.3); return original()
        timer=threading.Timer(.04,self.held.clear); timer.start()
        with patch.object(self.arm.robot,'get_angles',side_effect=slow): self.run_jog()
        timer.join(); self.assertLessEqual(len(self.moves()),1)
    def test_reported_error_workspace_and_joint_limit(self):
        with patch.object(self.arm.robot,'get_error_information',return_value=1),self.assertRaises(RuntimeError): self.prepare()
        self.arm.robot.c[0]=250
        with self.assertRaises(ValueError): self.prepare()
        self.arm.robot.c[0]=150; self.arm.robot.q[3]=150; self.arm.robot.planned=self.arm.robot.q[:]; self.prepare()
        with self.assertRaises(ValueError): self.run_jog()
        self.assertEqual(self.moves(),[])
    def test_manual_without_xyz_envelope_or_fk_below_j4_cutoff(self):
        self.arm.robot.c[2]=420.6
        with patch.object(self.arm.robot,'get_servo_temps',return_value=[30,30,30,69,30,30]):
            self.arm.prepare_fine_jog()
            timer=threading.Timer(.24,self.held.clear); timer.start()
            self.arm.jog_hold(0,1,None,self.held.is_set,lambda:True)
            timer.join()
        self.assertGreater(len(self.moves()),0)
    def test_stale_health_and_lost_torque_block(self):
        self.prepare(); watch=self.arm.fine_jog
        watch.closed.set(); watch.thread.join(); watch.closed.clear()
        watch.stamps['temps']-=4
        with self.assertRaisesRegex(RuntimeError,'오래'): self.run_jog()
        self.assertEqual(self.moves(),[])
    def test_motor_ignoring_targets_does_not_accumulate_unbounded_goal(self):
        self.prepare()
        with patch.object(self.arm.robot,'manual_step',return_value=1) as send,self.assertRaisesRegex(RuntimeError,'반응·정지 확인 실패'):
            self.run_jog()
        self.assertEqual(send.call_count,1)
        self.assertEqual(self.arm.robot.q[3],0.)
    def test_sdk_single_axis_encoding_without_connection(self):
        from pymycobot.generate import CommandGenerator
        from pymycobot.common import ProtocolCode
        class Offline:
            calibration_parameters=staticmethod(lambda **kw:None)
            _angle2int=staticmethod(lambda v:int(v*100))
            def _mesg(self,*args,**kwargs): return args,kwargs
        args,kw=CommandGenerator.send_angle(Offline(),4,.05,1)
        self.assertEqual(args,(ProtocolCode.SEND_ANGLE,4,[5],1))
        self.assertEqual(int(args[0]),0x21)

    def test_half_degree_all_axes_both_directions(self):
        for axis in range(6):
            for direction in (0,1):
                self.held.set(); self.prepare()
                before=self.arm.robot.q[:]
                original=self.arm.robot.manual_step
                def once(*args,**kwargs):
                    result=original(*args,**kwargs); self.held.clear(); return result
                with patch.object(self.arm.robot,'manual_step',side_effect=once):
                    state=self.arm.jog_hold(axis,direction,BOUNDS,self.held.is_set,lambda:True,step=.5)
                self.assertAlmostEqual(state['angles'][axis]-before[axis],0.5*(1 if direction else -1))
                for other in range(6):
                    if other!=axis: self.assertEqual(before[other],state['angles'][other])

    def test_short_press_other_axis_drift_is_detected_after_stop(self):
        self.prepare(); original=self.arm.robot.manual_step
        def once(*args,**kwargs):
            result=original(*args,**kwargs)
            self.arm.robot.q[4]+=2.1
            self.held.clear()  # Before first movement feedback query.
            return result
        with patch.object(self.arm.robot,'manual_step',side_effect=once),self.assertRaisesRegex(RuntimeError,'선택하지 않은 J5'):
            self.run_jog()
        self.assertEqual(len(self.moves()),1)
        self.assertTrue(self.arm.fine_jog.closed.is_set())

    def test_repeated_short_presses_refresh_torque_timestamp(self):
        self.prepare(); original=self.arm.robot.manual_step
        watch=self.arm.fine_jog
        def once(*args,**kwargs):
            result=original(*args,**kwargs); self.held.clear(); return result
        with patch.object(self.arm.robot,'manual_step',side_effect=once):
            for _ in range(5):
                self.held.set(); self.arm.reset_stop()
                before=watch.stamps['enabled']
                self.run_jog()
                self.assertGreater(watch.stamps['enabled'],before)

    def test_idle_drift_is_not_rebased_on_each_sample(self):
        self.prepare(); watch=self.arm.fine_jog
        self.arm.robot.q[4]=2.1
        deadline=time.monotonic()+2
        while not watch.closed.is_set() and time.monotonic()<deadline: time.sleep(.02)
        self.assertTrue(watch.closed.is_set())
        self.assertIn('대기 중 J5',watch.fault)
        self.assertEqual(self.moves(),[])

    def test_idle_drift_never_rewrites_all_joint_holding_targets(self):
        self.prepare(); watch=self.arm.fine_jog
        with patch.object(self.arm.robot,'precise_stop',return_value=1) as precise, \
             patch.object(self.arm.robot,'stop',return_value=1) as native, \
             patch.object(self.arm.robot,'gripper_stop',return_value=1) as gripper:
            self.arm.robot.q[4]=2.1
            self.assertTrue(watch.closed.wait(2))
            self.assertIn('대기 중 J5',watch.fault)
            precise.assert_called_once_with()
            native.assert_not_called()
            gripper.assert_not_called()
        self.assertEqual(self.moves(),[])

    def test_idle_timeout_is_not_replaced_by_motion_timeout(self):
        self.arm.robot.reply_timeout=1.0
        self.prepare()
        self.assertEqual(self.arm.robot.reply_timeout,1.0)
        watch=self.arm.fine_jog
        original=self.arm.robot.get_angles
        with patch.object(self.arm.robot,'get_angles',side_effect=lambda:(time.sleep(.3),original())[1]):
            watch.query('angles')  # Read-only latency is not a motion deadline.
        self.assertFalse(watch.closed.is_set())
        observed=[]; send=self.arm.robot.manual_step
        def record(*args,**kwargs):
            observed.append(self.arm.robot.reply_timeout)
            return send(*args,**kwargs)
        timer=threading.Timer(.24,self.held.clear); timer.start()
        with patch.object(self.arm.robot,'manual_step',side_effect=record): self.run_jog()
        timer.join()
        self.assertTrue(observed); self.assertTrue(all(t==1.0 for t in observed))
        self.assertEqual(self.arm.robot.reply_timeout,1.0)

    def test_200ms_angle_reply_during_hold_keeps_connection_and_never_catches_up(self):
        self.arm.robot.reply_timeout=1.0
        self.prepare()
        original=self.arm.robot.get_angles; send=self.arm.robot.manual_step
        sent=[]
        def slow_angles():
            time.sleep(.2)
            self.assertEqual(self.arm.robot.reply_timeout,1.0)
            return original()
        def record(*args,**kwargs):
            sent.append((time.monotonic(),args[0][3])); return send(*args,**kwargs)
        timer=threading.Timer(.95,self.held.clear); timer.start()
        with patch.object(self.arm.robot,'get_angles',side_effect=slow_angles),patch.object(self.arm.robot,'manual_step',side_effect=record):
            state=self.run_jog()
        timer.join()
        self.assertGreater(len(sent),0)
        self.assertTrue(self.arm.connected); self.assertTrue(self.arm.robot.enabled)
        self.assertEqual(state['moving'],0)
        for (t0,q0),(t1,q1) in zip(sent,sent[1:]):
            self.assertGreaterEqual(t1-t0,.19)
            self.assertAlmostEqual(q1-q0,1.)

    def test_excessive_query_delay_stops_without_closing_connection(self):
        self.prepare()
        original=self.arm.robot.get_angles
        def slow(): time.sleep(.6); return original()
        with patch.object(self.arm.robot,'get_angles',side_effect=slow),self.assertRaisesRegex(TimeoutError,'통신이 느려'):
            self.run_jog()
        self.assertEqual(len(self.moves()),1)
        self.assertTrue(self.arm.connected)
        self.assertTrue(self.arm.robot.enabled)
        self.assertTrue(self.arm.last_stop['arm_acknowledged'])

    def test_first_target_is_sent_before_any_foreground_query(self):
        self.prepare(); watch=self.arm.fine_jog
        watch.closed.set(); watch.thread.join(); watch.closed.clear()
        watch.stamps['angles']=time.monotonic()
        original_query=watch.query
        def query(*args,**kwargs):
            self.assertGreater(len(self.moves()),0,'First target waits on foreground query')
            return original_query(*args,**kwargs)
        timer=threading.Timer(.22,self.held.clear); timer.start()
        with patch.object(watch,'query',side_effect=query): self.run_jog()
        timer.join()
        self.assertLess(watch.last_start_latency,.05)

    def test_stale_cached_angle_is_refreshed_before_one_click_target(self):
        self.prepare(); watch=self.arm.fine_jog
        watch.closed.set(); watch.thread.join(); watch.closed.clear()
        watch.stamps['angles']-=.5
        self.arm.robot.q[3]=.25
        self.arm.jog_hold(3,1,BOUNDS,self.held.is_set,lambda:True,step=1.,repeat=False)
        self.assertEqual(len(self.moves()),1)
        self.assertEqual(self.moves()[0][1][3],1.25)
        self.assertIsNone(watch.fault)

    def test_failed_angle_refresh_never_sends_a_target(self):
        self.prepare(); watch=self.arm.fine_jog
        watch.closed.set(); watch.thread.join(); watch.closed.clear()
        watch.stamps['angles']-=.5
        with patch.object(self.arm.robot,'get_angles',side_effect=TimeoutError('read failed')):
            with self.assertRaises(Exception):
                self.arm.jog_hold(3,1,BOUNDS,self.held.is_set,lambda:True,repeat=False)
        self.assertEqual(self.moves(),[])

    def test_partial_response_never_becomes_arrival_or_another_requested_target(self):
        self.prepare(); goals=[]
        def partial(target,speed,**kwargs):
            goals.append(target[3])
            self.arm.robot.q[3]+=.52
            return 1
        timer=threading.Timer(.25,self.held.clear); timer.start()
        with patch.object(self.arm.robot,'manual_step',side_effect=partial):
            with self.assertRaises(PartialJogResponse):self.run_jog()
        self.assertIsNone(self.arm.fine_jog.fault)
        self.assertFalse(self.arm.fine_jog.closed.is_set())
        timer.join()
        self.assertEqual(len(goals),1)
        self.assertAlmostEqual(goals[0],1.)

    def test_partial_click_within_motion_threshold_but_outside_arrival_is_failure(self):
        self.prepare();watch=self.arm.fine_jog;messages=[]
        watch.on_report=messages.append
        def partial(*args,**kwargs):self.arm.robot.q[3]=.52;return 1
        with patch.object(watch,'RESPONSE_TIMEOUT',.2),patch.object(self.arm.robot,'manual_step',side_effect=partial):
            with self.assertRaisesRegex(PartialJogResponse,'목표 미도착'):
                self.arm.jog_hold(3,1,BOUNDS,self.held.is_set,lambda:True,step=1.,repeat=False)
        self.assertFalse(any('정지 실측' in text for text in messages))

    def test_unsettled_feedback_never_gets_second_goal(self):
        self.prepare(); original=self.arm.robot.get_angles; samples=[]
        def jitter():
            if self.moves():
                samples.append(1)
                self.arm.robot.q[3]=.5 if len(samples)%2 else .75
            return original()
        with patch.object(self.arm.robot,'get_angles',side_effect=jitter),self.assertRaisesRegex(RuntimeError,'반응·정지 확인 실패'):
            self.run_jog()
        self.assertEqual(len(self.moves()),1)

    def test_stop_transient_moving_is_polled_without_reissuing_motion(self):
        self.prepare();watch=self.arm.fine_jog
        original_stop=self.arm.robot.precise_stop
        stopped=[False]; polls=[0]
        def stop():stopped[0]=True;return original_stop()
        def moving():
            if stopped[0]:polls[0]+=1
            return int(stopped[0] and polls[0]<3)
        timer=threading.Timer(.18,self.held.clear);timer.start()
        with patch.object(self.arm.robot,'precise_stop',side_effect=stop),patch.object(self.arm.robot,'is_moving',side_effect=moving):
            state=self.run_jog()
        timer.join()
        self.assertEqual(state['moving'],0)
        self.assertGreaterEqual(polls[0],3)
        self.assertIsNone(watch.fault)

    def test_no_response_keeps_readout_available_only_after_verified_stop(self):
        self.prepare();watch=self.arm.fine_jog
        with patch.object(watch,'RESPONSE_TIMEOUT',.15),patch.object(self.arm.robot,'manual_step',return_value=1):
            with self.assertRaises(NoJogResponse):self.run_jog()
        self.assertFalse(watch.closed.is_set())
        self.assertIsNone(watch.fault)
        self.assertEqual(watch.snapshot()[0]['moving'],0)

    def test_stationary_deadband_keeps_holding_goal_instead_of_rollback(self):
        self.prepare();watch=self.arm.fine_jog
        with patch.object(watch,'RESPONSE_TIMEOUT',.15), \
             patch.object(self.arm.robot,'manual_step',return_value=1), \
             patch.object(self.arm.robot,'precise_stop') as stop, \
             patch.object(self.arm.robot,'precise_finish',return_value=1) as finish:
            with self.assertRaises(NoJogResponse):self.run_jog()
            finish.assert_called_once_with()
            stop.assert_not_called()
        self.assertFalse(watch.closed.is_set())

    def test_opposite_motion_after_final_ack_cannot_be_reported_as_no_response(self):
        self.prepare();watch=self.arm.fine_jog
        def finish():self.arm.robot.q[3]=-1.;return 1
        with patch.object(watch,'RESPONSE_TIMEOUT',.15), \
             patch.object(self.arm.robot,'manual_step',return_value=1), \
             patch.object(self.arm.robot,'precise_finish',side_effect=finish):
            with self.assertRaisesRegex(RuntimeError,'정지 후 J4'):
                self.run_jog()
        self.assertTrue(watch.closed.is_set())
        self.assertEqual(watch.snapshot()[0]['angles'][3],-1.)

    def test_stop_failure_preserves_original_reason_and_latest_feedback(self):
        self.prepare();watch=self.arm.fine_jog
        def stop():self.arm.robot.q[3]=.1;return 1
        with patch.object(watch,'RESPONSE_TIMEOUT',.1),patch.object(watch,'STOP_SETTLE_TIMEOUT',.1),patch.object(self.arm.robot,'manual_step',return_value=1),patch.object(self.arm.robot,'precise_stop',side_effect=stop),patch.object(self.arm.robot,'is_moving',return_value=1):
            with self.assertRaisesRegex(RuntimeError,'반응·정지 확인 실패.*STOP 후 정지'):
                self.run_jog()
        self.assertEqual(watch.snapshot()[0]['angles'][3],.1)
        self.assertTrue(watch.closed.is_set())

    def test_disarm_then_disconnect_joins_readonly_monitor_without_stop(self):
        self.prepare();watch=self.arm.fine_jog
        watch.close(wait=True);watch.closed.clear()
        entered=threading.Event();finish_query=threading.Event()
        original=watch.query
        def pending_read(*args,**kwargs):
            entered.set();finish_query.wait(.6);return original(*args,**kwargs)
        with patch.object(watch,'query',side_effect=pending_read):
            watch.start();self.assertTrue(entered.wait(1))
            self.arm.stop_fine_jog(wait=False)
            timer=threading.Timer(.05,finish_query.set);timer.start()
            with patch.object(self.arm,'stop') as stop:
                self.arm.disconnect()
                stop.assert_not_called()
            timer.join()
        self.assertFalse(watch.thread.is_alive())

    def test_manual_press_waits_for_inflight_read_without_another_monitor_poll(self):
        self.prepare();watch=self.arm.fine_jog
        watch.close(wait=True);watch.closed.clear()
        entered=threading.Event();original=watch.query;calls=[]
        def query(*args,**kwargs):
            calls.append(args[0])
            if len(calls)==1:entered.set();time.sleep(.45)
            return original(*args,**kwargs)
        with patch.object(watch,'query',side_effect=query):
            watch.start();self.assertTrue(entered.wait(1))
            watch.pending_start.set()
            try:
                self.arm.reset_stop(permit=self.held.is_set)
                self.assertEqual(len(calls),1)
                self.arm.jog_hold(0,1,BOUNDS,self.held.is_set,lambda:True,repeat=False)
            finally:watch.pending_start.clear()
        self.assertEqual(len(self.moves()),1)
        self.assertIsNone(watch.fault)

    def test_stop_during_read_wait_cannot_be_cleared_by_pending_press(self):
        self.prepare();watch=self.arm.fine_jog
        watch.close(wait=True);watch.closed.clear()
        entered=threading.Event();original=watch.query
        def query(*args,**kwargs):entered.set();time.sleep(.45);return original(*args,**kwargs)
        def cancel():self.held.clear();self.arm.cancel.set()
        with patch.object(watch,'query',side_effect=query):
            watch.start();self.assertTrue(entered.wait(1));watch.pending_start.set()
            timer=threading.Timer(.05,cancel);timer.start()
            try:
                with self.assertRaises(Cancelled):self.arm.reset_stop(permit=self.held.is_set)
            finally:timer.join();watch.pending_start.clear()
        self.assertTrue(self.arm.cancel.is_set())
        self.assertEqual(self.moves(),[])

if __name__=='__main__': unittest.main()
