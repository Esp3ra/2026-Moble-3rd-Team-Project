"""Tk UI/state checks using synthetic images and simulated robot only."""
from pathlib import Path
import json
import sys
import tempfile
import time
import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import App
from robot import RobotAdapter


class AppTests(unittest.TestCase):
    def prepare_j1_improved_mode(self):
        self.app._connect();self.pump_until(lambda:not self.app.busy)
        self.app._robot_action('hold');self.pump_until(lambda:not self.app.busy)
        panel=self.app.manual
        self.app.notebook.select(panel.frame);self.root.update()
        panel.j1_profile.set(True);panel.toggle_j1_profile()
        self.pump_until(lambda:not self.app.busy)
        self.assertTrue(self.app.robot.j1_profile_enabled)
        self.errors.assert_not_called()
        return panel

    def test_j1_profile_prepare_and_short_click_use_one_bounded_goal(self):
        panel=self.prepare_j1_improved_mode()
        self.assertEqual(panel.step.get(),'10');self.assertEqual(panel.smooth_range.get(),'10')
        self.assertFalse(any(a[0]=='j1_profile_goal' for a in self.app.robot.actions))
        self.assertTrue(all(b.instate(['disabled']) for b in panel.buttons[2:]))
        panel.single.set(True);panel.press(0,1);panel.release()
        self.pump_until(lambda:not self.app.busy)
        goals=[a for a in self.app.robot.actions if a[0]=='j1_profile_goal']
        self.assertEqual(len(goals),1);self.assertEqual(goals[0][2:],(2,1,1))
        self.assertTrue(self.app.robot.last_smooth_trace['completed'])
        self.assertTrue(self.app.robot.j1_profile_enabled)
        self.errors.assert_not_called()

    def test_j1_profile_hold_release_stops_without_repeating_target(self):
        panel=self.prepare_j1_improved_mode();robot=self.app.robot.robot
        def begin(q,speed,*,joint_id,direction):
            robot.actions.append(('j1_profile_goal',q[:],speed,joint_id,direction))
            robot.smooth_limit=q[0];robot.jogging=(0,1 if direction else -1)
            robot.jog_time=time.monotonic()
            return 1
        robot.manual_j1_profile_trial=begin
        panel.single.set(False);panel.press(0,1)
        self.pump_until(lambda:robot.q[0]>.25)
        panel.release();self.pump_until(lambda:not self.app.busy)
        self.assertIsNone(robot.jogging)
        self.assertGreater(robot.q[0],0);self.assertLess(robot.q[0],9.)
        self.assertEqual(sum(a[0]=='j1_profile_goal' for a in robot.actions),1)
        self.assertTrue(self.app.robot.j1_profile_enabled)
        self.errors.assert_not_called()

    def test_leaving_j1_profile_tab_restores_original_configuration(self):
        panel=self.prepare_j1_improved_mode()
        self.app.notebook.select(0);self.root.update()
        self.pump_until(lambda:not self.app.robot.j1_profile_enabled)
        self.assertFalse(panel.j1_profile.get())
        self.assertEqual(sum(a[0]=='j1_profile_disable' for a in self.app.robot.actions),1)
        self.assertFalse(any(a[0]=='j1_profile_goal' for a in self.app.robot.actions))
        self.errors.assert_not_called()

    def prepare_xy(self):
        self.app.robot=RobotAdapter(); state=self.app.robot.connect()
        self.app.robot.robot.enabled=True
        self.app.tool_teaching={'offset_local_mm':[0,0,100], 'reference_flange_coords':state['coords'][:]}
        self.app.xy_teach.set_reference(state,'test reference')
        self.app.notebook.select(self.app.xy_teach.frame)
        self.root.update()
        return state

    def test_xy_reference_does_not_change_camera_calibration_or_send_motion(self):
        self.prepare_xy()
        pairs=json.loads(json.dumps(self.app.pairs)); checks=self.app.checks[:]
        self.app.xy_teach.capture_reference()
        self.pump_until(lambda:not self.app.busy)
        self.assertEqual(self.app.robot.actions,[])
        self.assertEqual(self.app.pairs,pairs); self.assertEqual(self.app.checks,checks)
        self.assertIn('80.00',self.app.xy_teach.reference_text.get())
        self.assertIn('높이 차이 +0.00',self.app.xy_teach.position.get())
        self.errors.assert_not_called()

    def test_resume_only_profile_restores_detector_but_requires_motion_workspace(self):
        path=self.folder/'resume.json'
        with patch('app.filedialog.asksaveasfilename',return_value=str(path)):
            self.app._save_profile()
        record=json.loads(path.read_text(encoding='utf-8'))
        record['motion_setup_required']=True
        path.write_text(json.dumps(record),encoding='utf-8')
        with patch('app.filedialog.askopenfilename',return_value=str(path)):
            self.app._load_profile()
        self.assertTrue(self.app.detector.is_taught)
        self.assertEqual(self.app.vars['workspace'].get(),'')
        self.assertIsNone(self.app.robot)
        self.assertFalse(self.app.arm_live.get())
        self.errors.assert_not_called()

    def test_xy_button_sends_single_move_and_busy_click_does_not_queue(self):
        import threading
        self.prepare_xy()
        entered=threading.Event(); release=threading.Event()
        original=self.app.robot.move_teaching_xy
        def delayed(*args,**kwargs):
            entered.set(); release.wait(3)
            return original(*args,**kwargs)
        with patch.object(self.app.robot,'move_teaching_xy',side_effect=delayed) as move:
            self.app.xy_teach.buttons[(0,1)].invoke()
            self.pump_until(entered.is_set)
            self.app.xy_teach.buttons[(1,1)].invoke()
            release.set()
            self.pump_until(lambda:not self.app.busy)
            self.assertEqual(move.call_count,1)
        self.assertEqual(self.app.robot.robot.c,[152,0,180,180,0,0])
        self.assertFalse(self.app.xy_teach.active)
        self.errors.assert_not_called()

    def test_xy_stop_during_preparation_cannot_be_cleared_by_pending_job(self):
        import threading
        self.prepare_xy()
        entered=threading.Event(); release=threading.Event()
        original=self.app.robot.stop_fine_jog
        def delayed(*args,**kwargs):
            entered.set(); release.wait(3); return original(*args,**kwargs)
        with patch.object(self.app.robot,'stop_fine_jog',side_effect=delayed):
            self.app.xy_teach.move(0,1)
            self.pump_until(entered.is_set)
            self.app._stop(); release.set()
            self.pump_until(lambda:not self.app.busy and not self.app.stop_pending.is_set())
        self.assertFalse(any(a[0]=='move_coords' for a in self.app.robot.actions))
        self.assertTrue(self.app.robot.cancel.is_set())
        self.assertFalse(self.app.xy_teach.active)

    def test_failed_xy_updates_feedback_without_restarting_watch_and_saves_failure(self):
        self.prepare_xy()
        original=self.app.robot.robot.send_coords
        def sag(target,*args,**kwargs):
            original(target,*args,**kwargs)
            self.app.robot.robot.c[2]+=1.2
        with patch.object(self.app.robot.robot,'send_coords',side_effect=sag):
            self.app.xy_teach.move(0,1)
            self.pump_until(lambda:not self.app.busy)
        files=list((self.folder/'simulation'/'xy-tests').glob('*.json'))
        self.assertEqual(len(files),1)
        trace=json.loads(files[0].read_text(encoding='utf-8'))
        self.assertFalse(trace['completed'])
        self.assertIn('도착 오차',trace['error'])
        self.assertIn('+1.20',self.app.xy_teach.position.get())
        self.assertIsNone(self.app.robot.fine_jog)

    def test_xy_record_saves_raw_pose_and_geometry_without_fabricating_a_calibration_pair(self):
        self.prepare_xy()
        pairs=json.loads(json.dumps(self.app.pairs)); checks=self.app.checks[:]
        self.app.xy_teach.record_point()
        self.pump_until(lambda:not self.app.busy)
        files=list((self.folder/'simulation'/'manual-poses').glob('*.json'))
        self.assertEqual(len(files),1)
        record=json.loads(files[0].read_text(encoding='utf-8'))
        self.assertEqual(record['state']['coords'],[150,0,180,180,0,0])
        self.assertEqual(record['teaching_plane']['offset'],[0,0,100])
        self.assertFalse(record['physical_alignment_verified'])
        self.assertEqual(self.app.pairs,pairs); self.assertEqual(self.app.checks,checks)
        self.assertEqual(self.app.robot.actions,[])
        self.errors.assert_not_called()

    @staticmethod
    def teaching_record():
        return {"schema": "observed_calibration_work_in_progress", "method": "color",
                "yaw_correction": False, "camera_index": 1, "gripper_open": 90,
                "gripper_close": 25, "tool_geometry": {"offset_local_mm": [0, 0, 100],
                "reference_flange_coords": [-202.5, -117.1, 168.1, -178.49, .59, 46.93]},
                "pairs": [{"pixel": [241.87, 178.1], "robot_xy_mm": [-202.5, -117.1]},
                          {"pixel": [326.32, 149.95], "robot_xy_mm": [-202.24, -193.89]}],
                "independent_validation_points": [{"error_mm": 0}],
                "validated_for_robot_motion": True}  # Must never be trusted.

    def test_partial_record_load_restores_observations_without_motion_or_validation(self):
        self.app.mode.set("실물 myCobot"); self.app._mode_changed()
        path = self.folder / "draft.json"
        path.write_text(json.dumps(self.teaching_record()), encoding="utf-8")
        with patch("app.filedialog.askopenfilename", return_value=str(path)), patch.object(RobotAdapter, "connect") as connect:
            self.app._load_profile()
            connect.assert_not_called()
        self.assertEqual(len(self.app.pairs), 2)
        self.assertEqual(len(self.app.pair_view.get_children()), 2)
        self.assertEqual(self.app.vars['close_value'].get(), '25')
        self.assertEqual(self.app.camera_index.get(), '1')
        self.assertEqual(self.app.test_mode.get(), 'pick')
        self.assertFalse(self.app.yaw_correction.get())
        self.assertFalse(self.app.arm_live.get())
        self.assertIsNone(self.app.reference)
        self.assertIsNone(self.app.worker.calibration)
        self.assertIsNone(self.app.robot)
        self.assertEqual(self.app.checks, [])
        self.assertFalse(self.app.detector.is_taught)
        self.assertTrue(self.app.needs_reconcile)
        self.camera_mock.assert_not_called()
        self.errors.assert_not_called()

    def test_invalid_or_cross_mode_record_does_not_replace_current_state(self):
        previous = self.app.reference[:]
        with self.assertRaisesRegex(ValueError, '실물 모드'):
            self.app._restore_teaching_record(self.teaching_record())
        self.assertEqual(self.app.reference, previous)
        self.app.mode.set("실물 myCobot"); self.app._mode_changed()
        self.app._restore_teaching_record(self.teaching_record())
        before = self.app.pairs[:]
        bad = self.teaching_record()
        bad['tool_geometry']['offset_local_mm'] = [0, 0, 1000]
        with self.assertRaises(ValueError):
            self.app._restore_teaching_record(bad)
        self.assertEqual(self.app.pairs, before)
        bad = self.teaching_record(); bad['pairs'][1]['pixel'] = [float('nan'), 1]
        with self.assertRaises(ValueError):
            self.app._restore_teaching_record(bad)
        self.assertEqual(self.app.pairs, before)

    def test_tool_binding_roundtrip_and_changed_orientation_rejection(self):
        self.app.test_mode.set('pick')
        self.app.reference_kind = 'pick'
        self.app.yaw_correction.set(False)
        pick = self.app._recipe().pick
        self.app.tool_teaching = {'offset_local_mm': [0, 0, 100], 'reference_flange_coords': list(pick)}
        path = self.folder / 'binding.json'
        with patch('app.filedialog.asksaveasfilename', return_value=str(path)):
            self.app._save_profile()
        self.app.tool_teaching = None
        with patch('app.filedialog.askopenfilename', return_value=str(path)):
            self.app._load_profile()
        self.assertEqual(self.app.tool_teaching['offset_local_mm'], [0, 0, 100])
        self.app._recipe()
        changed = list(pick); changed[5] += 1
        self.app.vars['pick'].set(', '.join(map(str, changed)))
        with self.assertRaisesRegex(ValueError, '기준 방향'):
            self.app._recipe()
        self.errors.assert_not_called()

    def test_current_xy_applies_tool_binding_without_sending_a_move(self):
        self.app._connect(); self.pump_until(lambda: not self.app.busy)
        state = self.app.robot.capture_state()
        state['coords'] = [-198.3, -187.8, 167.4, -178.34, 4.45, 58.01]
        self.app.tool_teaching = self.teaching_record()['tool_geometry']
        before = self.app.robot.actions[:]
        with patch.object(self.app.robot, 'capture_state', return_value=state):
            self.app.manual.calibration_xy()
            self.pump_until(lambda: not self.app.busy)
        self.assertEqual(self.app.cal_x.get(), '-202.24')
        self.assertEqual(self.app.cal_y.get(), '-193.89')
        self.assertEqual(self.app.robot.actions, before)
        self.errors.assert_not_called()

    def test_detected_center_selection_preserves_xy_and_does_not_touch_robot(self):
        self.app._connect(); self.pump_until(lambda: not self.app.busy)
        self.app.cal_x.set('123.456'); self.app.cal_y.set('-78.901')
        pairs = json.loads(json.dumps(self.app.pairs))
        checks = self.app.checks[:]
        reference = self.app.reference[:]
        actions = self.app.robot.actions[:]
        self.app._select_detection_center()
        self.assertEqual(self.app.selected_point_evidence['selection'], 'detection_center')
        self.assertEqual(list(self.app.selected_point), self.app.selected_point_evidence['center_px'])
        self.assertEqual((self.app.cal_x.get(), self.app.cal_y.get()), ('123.456', '-78.901'))
        self.assertEqual(self.app.pairs, pairs)
        self.assertEqual(self.app.checks, checks)
        self.assertEqual(self.app.reference, reference)
        self.assertEqual(self.app.robot.actions, actions)
        self.errors.assert_not_called()

    def test_failed_center_selection_keeps_previous_selection_and_no_validation_added(self):
        self.app.selected_point = (12.3, 45.6)
        checks = self.app.checks[:]
        with patch.object(self.app.worker, 'stable_detection_center', side_effect=ValueError('stale')):
            self.app._select_detection_center()
        self.assertEqual(self.app.selected_point, (12.3, 45.6))
        self.assertEqual(self.app.checks, checks)
        self.errors.assert_called_once()

    def test_validation_keeps_full_precision_center_and_logs_evidence(self):
        self.app._select_detection_center()
        point = self.app.selected_point
        predicted = self.app.worker.calibration.map_point(point)
        self.app.cal_x.set(str(predicted[0] + 3.5)); self.app.cal_y.set(str(predicted[1]))
        self.app.checks = []
        self.app._check_calibration()
        check = self.app.checks[-1]
        self.assertEqual(check['pixel'], list(point))
        self.assertAlmostEqual(check['error_mm'], 3.5)
        self.assertEqual(check['selection_evidence']['selection'], 'detection_center')
        self.assertIn('보정 검증 상세:', self.app.log_path.read_text(encoding='utf-8'))
        self.errors.assert_not_called()

    def test_manual_single_step_survives_pointer_release_but_finishes_once(self):
        self.app._connect();self.pump_until(lambda:not self.app.busy)
        self.app._robot_action('hold');self.pump_until(lambda:not self.app.busy)
        panel=self.app.manual;self.app.notebook.select(panel.frame)
        self.assertFalse(panel.single.get())  # Continuous teaching is the new default.
        panel.single.set(True)  # Explicit clicks still finish a single step.
        panel.press(0,1);panel.release()
        self.pump_until(lambda:not self.app.busy)
        moves=[a for a in self.app.robot.actions if a[0]=='manual_step']
        self.assertEqual(len(moves),1)
        self.assertFalse(panel.active)
        self.assertFalse(panel.held.is_set())

    def test_smooth_trial_ui_requires_held_input_and_saves_separate_trace(self):
        self.app._connect();self.pump_until(lambda:not self.app.busy)
        self.app._robot_action('hold');self.pump_until(lambda:not self.app.busy)
        panel=self.app.manual;self.app.notebook.select(panel.frame)
        panel.smooth_trial.set(True)
        panel.single.set(False)
        panel.press(1,1)
        self.pump_until(lambda:any(a[0]=='smooth_trial' for a in self.app.robot.actions))
        self.assertFalse(panel.single_active)
        panel.release()
        self.pump_until(lambda:not self.app.busy)
        traces=list((self.folder/'simulation'/'motion-quality').glob('*.json'))
        self.assertEqual(len(traces),1)
        record=json.loads(traces[0].read_text(encoding='utf-8'))
        self.assertTrue(record['simulated'])
        self.assertEqual(record['axis'],2)
        self.assertEqual(record['travel_limit_deg'],10.)
        self.assertEqual(record['motion_goal_count'],1)
        self.assertEqual(record['input_mode'],'hold')
        self.assertFalse(any(a[0]=='smooth_stream' for a in self.app.robot.actions))

    def test_smooth_is_default_and_click_finishes_once_despite_mouse_release(self):
        self.assertTrue(self.default_smooth)
        self.app._connect();self.pump_until(lambda:not self.app.busy)
        self.app._robot_action('hold');self.pump_until(lambda:not self.app.busy)
        panel=self.app.manual;self.app.notebook.select(panel.frame)
        panel.smooth_trial.set(True);panel.single.set(True);panel.step.set('1.5')
        for axis,sign in ((0,1),(1,-1),(2,1),(3,-1),(4,1),(5,-1)):
            panel.press(axis,sign);panel.release()
            self.pump_until(lambda:not self.app.busy)
            trace=self.app.robot.last_smooth_trace
            self.assertEqual(trace['axis'],axis+1);self.assertEqual(trace['direction'],sign)
            self.assertEqual(trace['travel_limit_deg'],1.5)
            self.assertEqual(trace['input_mode'],'click')
            self.assertTrue(trace['completed'])
            self.assertEqual(trace['motion_goal_count'],1)
            self.assertIn('오차 범위 내 정지',self.app.status.get())
        self.assertEqual(sum(a[0]=='smooth_trial' for a in self.app.robot.actions),6)
        self.assertFalse(any(a[0]=='smooth_stream' for a in self.app.robot.actions))

    def test_smooth_click_explicit_stop_still_cancels_goal(self):
        self.app._connect();self.pump_until(lambda:not self.app.busy)
        self.app._robot_action('hold');self.pump_until(lambda:not self.app.busy)
        panel=self.app.manual;self.app.notebook.select(panel.frame)
        panel.smooth_trial.set(True);panel.single.set(True);panel.step.set('5')
        panel.press(4,1)
        self.pump_until(lambda:any(a[0]=='smooth_trial' for a in self.app.robot.actions))
        self.app._stop()
        self.pump_until(lambda:not self.app.busy and not self.app.stop_pending.is_set())
        self.assertEqual(sum(a[0]=='smooth_trial' for a in self.app.robot.actions),1)
        self.assertTrue(any(a[0]=='stop' for a in self.app.robot.actions))
        self.assertFalse(panel.active)

    def test_smooth_cancel_before_runner_does_not_resave_previous_trace(self):
        from robot import Cancelled
        self.app._connect();self.pump_until(lambda:not self.app.busy)
        self.app._robot_action('hold');self.pump_until(lambda:not self.app.busy)
        panel=self.app.manual;self.app.notebook.select(panel.frame)
        panel.smooth_trial.set(True)
        self.app.robot.last_smooth_trace={'simulated':True,'old_trace':True}
        with patch.object(self.app.robot,'reset_stop',side_effect=Cancelled('cancel before runner')):
            panel.press(1,1)
            self.pump_until(lambda:not self.app.busy)
        self.assertIsNone(self.app.robot.last_smooth_trace)
        self.assertFalse(list((self.folder/'simulation'/'motion-quality').glob('*.json')))
        self.assertFalse(any(a[0]=='smooth_trial' for a in self.app.robot.actions))

    def test_motion_modes_enable_only_the_relevant_angle_field_without_moving(self):
        panel=self.app.manual
        panel.single.set(False)
        self.assertIn('누름 모드',panel.mode_text.get())
        self.assertIn('disabled',panel.click_angle.state())
        self.assertNotIn('disabled',panel.hold_range.state())
        panel.single.set(True);panel.step.set('5')
        self.assertIn('클릭 모드',panel.mode_text.get());self.assertIn('5°',panel.mode_text.get())
        self.assertNotIn('disabled',panel.click_angle.state())
        self.assertIn('disabled',panel.hold_range.state())
        self.assertIsNone(self.app.robot)

    def test_j1_speed_choice_does_not_change_other_axes_and_locks_during_move(self):
        self.app._connect();self.pump_until(lambda:not self.app.busy)
        self.app._robot_action('hold');self.pump_until(lambda:not self.app.busy)
        panel=self.app.manual;self.app.notebook.select(panel.frame)
        panel.smooth_trial.set(True);panel.single.set(True);panel.step.set('5');panel.j1_speed.set('2')
        for axis,expected in ((0,2),(1,1)):
            panel.press(axis,1);panel.release()
            self.assertIn('disabled',panel.click_angle.state())
            self.assertIn('disabled',panel.speed_choice.state())
            self.assertTrue(all('disabled' in b.state() for b in panel.mode_buttons))
            self.pump_until(lambda:not self.app.busy)
            trace=self.app.robot.last_smooth_trace
            self.assertEqual(trace['input_mode'],'click');self.assertEqual(trace['speed_level'],expected)
            self.assertEqual(trace['motion_goal_count'],1)
            self.assertNotIn('disabled',panel.speed_choice.state())
        moves=[a for a in self.app.robot.actions if a[0]=='smooth_trial']
        self.assertEqual([m[2] for m in moves],[2,1])

    def test_read_reprepares_faulted_monitor_without_enabling_torque(self):
        self.app._connect();self.pump_until(lambda:not self.app.busy)
        watch=self.app.robot.fine_jog
        watch.close(wait=True);watch.fault='stale health'
        count=len(self.app.robot.actions)
        self.app._read();self.pump_until(lambda:not self.app.busy)
        self.assertIsNot(self.app.robot.fine_jog,watch)
        self.assertIsNone(self.app.robot.fine_jog.fault)
        self.assertEqual(len(self.app.robot.actions),count)

    def test_read_recovers_drift_fault_but_preserves_other_holding_goals(self):
        self.app._connect();self.pump_until(lambda:not self.app.busy)
        self.app._robot_action('hold');self.pump_until(lambda:not self.app.busy)
        arm=self.app.robot; goals=arm.jog_targets[:]
        arm.robot.q[3]=.6
        self.pump_until(lambda:bool(arm.fine_jog.fault))
        before=len(arm.actions)
        self.app._read();self.pump_until(lambda:not self.app.busy)
        self.assertIsNone(arm.fine_jog.fault)
        self.assertEqual(arm.jog_reference[3],.6)
        self.assertEqual(arm.jog_targets,goals)
        self.assertEqual(len(arm.actions),before)

    def test_release_never_restarts_monitor_even_when_enable_reply_stays_one(self):
        self.app._connect(); self.pump_until(lambda:not self.app.busy)
        self.app._robot_action('hold'); self.pump_until(lambda:not self.app.busy)
        with patch('app.messagebox.askokcancel',return_value=True):
            self.app._robot_action('release')
        self.pump_until(lambda:not self.app.busy)
        self.assertTrue(self.app.robot.released_by_app)
        self.assertIsNone(self.app.robot.fine_jog)
        with patch.object(self.app.robot.robot,'is_all_servo_enable',return_value=1):
            before=len(self.app.robot.actions)
            self.app.manual.prepare()
            self.app.manual.press(0,1)
            self.root.update()
            self.assertIsNone(self.app.robot.fine_jog)
            self.assertEqual(len(self.app.robot.actions),before)
        self.app._robot_action('hold'); self.pump_until(lambda:not self.app.busy)
        self.assertFalse(self.app.robot.released_by_app)
        self.assertIsNotNone(self.app.robot.fine_jog)

    def test_operator_log_survives_visible_log_trimming(self):
        self.app._log('joint-log-sentinel')
        for i in range(160): self.app._log(f'entry {i}')
        self.assertIn('joint-log-sentinel',self.app.log_path.read_text(encoding='utf-8'))
        self.assertNotIn('joint-log-sentinel',self.app.log_box.get('1.0','end'))
        self.assertIsNone(self.app.log_error)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.camera_patch = patch("runtime.cv2.VideoCapture", side_effect=AssertionError("Tests must not open a camera"))
        self.camera_mock = self.camera_patch.start()
        self.addCleanup(self.camera_patch.stop)
        self.dialog_patch = patch("app.messagebox.showerror")
        self.errors = self.dialog_patch.start()
        self.addCleanup(self.dialog_patch.stop)
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.root.withdraw()
        self.callback_errors = []
        self.root.report_callback_exception = lambda *args: self.callback_errors.append(args)
        self.app = App(self.root, self.folder)
        self.default_smooth=self.app.manual.smooth_trial.get()
        # Existing cases cover the retained legacy code path explicitly.
        # Dedicated smooth cases below exercise the new user-facing default.
        self.app.manual.smooth_trial.set(False)
        self.wait_stable()

    def tearDown(self):
        if hasattr(self, "app"):
            self.app.busy = False
            self.app._close()
            deadline = time.monotonic() + 3
            while not self.app.closed and time.monotonic() < deadline:
                self.root.update()
                time.sleep(.01)
            self.assertTrue(self.app.closed, "Async close failed to finish")
            self.assertEqual(self.callback_errors, [], "Tk callback raised an exception")

    def pump_until(self, condition, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update()
            if condition():
                return
            time.sleep(.02)
        self.fail("UI action did not finish before timeout")

    def wait_stable(self):
        def stable():
            try:
                self.app.worker.monitor.stable_pose()
                return True
            except ValueError:
                return False
        self.pump_until(stable)

    def test_startup_is_demo_and_has_no_device_connection(self):
        self.assertEqual(self.app.mode.get(), "모의장치")
        self.assertIsNone(self.app.robot)
        self.assertEqual(self.app.worker.snapshot()["source"], "demo")
        self.assertTrue(self.app.detector.is_taught)
        self.assertFalse(self.app.arm_live.get())
        self.camera_mock.assert_not_called()
        self.errors.assert_not_called()

    def test_server_start_is_explicit_async_and_does_not_connect_robot(self):
        with patch('app.start_pi_server',return_value={'status':'already_running','pid':2734,'port':9000}) as start:
            self.app._start_server()
            start.assert_not_called()
            self.app.mode.set('실물 myCobot'); self.app._mode_changed()
            self.app._start_server()
            self.pump_until(lambda:not self.app.busy)
            start.assert_called_once_with('192.0.2.25')
            self.assertIn('이미 실행 중',self.app.status.get())
            self.assertIsNone(self.app.robot)
        self.errors.assert_not_called()

    def test_manual_single_joint_and_save_without_camera_calibration(self):
        self.app._connect()
        self.pump_until(lambda:not self.app.busy)
        self.app._robot_action('hold')
        self.pump_until(lambda:not self.app.busy)
        panel=self.app.manual
        panel.single.set(False)
        self.app.notebook.select(panel.frame)
        self.assertIsNone(panel.window_range)
        self.assertIsNotNone(self.app.robot.fine_jog)
        panel.press(5,1)
        panel.press(0,1)  # Busy press must not be queued.
        self.pump_until(lambda:self.app.robot.robot.q[5]>.4)
        panel.release()
        self.pump_until(lambda:not self.app.busy)
        self.pump_until(lambda:not self.app.stop_pending.is_set())
        motions=[a for a in self.app.robot.actions if a[0] in ('manual_stream','manual_step','move_angles','jog_angle','send_angle','set_encoder')]
        self.assertGreater(len(motions),0)
        self.assertTrue(all(a[0]=='manual_stream' and a[1:3]==(6,1) for a in motions))
        self.assertEqual(self.app.robot.robot.q[:5],[0.]*5)
        stopped=self.app.robot.robot.q[5]
        panel.capture()
        self.pump_until(lambda:not self.app.busy)
        paths=list((self.folder/'simulation'/'manual-poses').glob('*.json'))
        self.assertEqual(len(paths),1)
        record=json.loads(paths[0].read_text(encoding='utf-8'))
        self.assertEqual(record['state']['angles'][-1],stopped)
        panel.saved=None
        with patch('manual.filedialog.askopenfilename',return_value=str(paths[0])):
            panel.load()
        self.assertEqual(panel.saved['angles'][-1],stopped)
        self.assertFalse(panel.allowed.get())
        panel.use_pick()
        self.assertIn('180.00',self.app.vars['pick'].get())
        panel.calibration_xy()
        self.pump_until(lambda:not self.app.busy)
        self.assertEqual(self.app.cal_x.get(),'150.00')
        self.assertEqual(self.app.cal_y.get(),'0.00')
        self.errors.assert_not_called()

    def test_manual_torque_off_never_moves_and_stop_disarms(self):
        self.app._connect()
        self.pump_until(lambda:not self.app.busy)
        panel=self.app.manual
        panel.press(0,1)
        self.pump_until(lambda:not self.app.busy)
        self.assertFalse(any(a[0] in ('manual_step','send_angle','move_angles','set_encoder') for a in self.app.robot.actions))
        self.assertFalse(self.app.robot.robot.enabled)
        panel.allowed.set(True)
        self.app._stop()
        self.pump_until(lambda:not self.app.stop_pending.is_set())
        self.assertFalse(panel.allowed.get())

    def test_disconnected_monitor_updates_banner_and_reports_original_fault_once(self):
        self.app._connect(); self.pump_until(lambda:not self.app.busy)
        watch=self.app.robot.fine_jog
        watch.close(wait=True)
        watch.fault='응답 시간 초과 (1초, 명령 0x20).'
        from unittest.mock import PropertyMock
        with patch.object(RobotAdapter,'connected',new_callable=PropertyMock,return_value=False), patch.object(self.app,'_log') as log:
            self.app.manual.refresh(); self.app.manual.refresh()
            self.assertIn('연결 끊김',self.app.connection.get())
            log.assert_called_once()
            with self.assertRaisesRegex(ConnectionError,'장치 연결'): self.app._require_robot()

    def test_manual_repeated_press_after_stop_without_permission_or_auto_torque(self):
        self.app._connect(); self.pump_until(lambda:not self.app.busy)
        self.assertEqual(self.app.robot.actions,[])
        self.app._robot_action('hold'); self.pump_until(lambda:not self.app.busy)
        panel=self.app.manual
        self.app.notebook.select(panel.frame); self.root.update()
        for axis in (1,3):
            before=self.app.robot.robot.q[axis]
            began=time.monotonic(); panel.press(axis,1)
            self.assertLess(time.monotonic()-began,.1,'Pointer handler blocks on robot IO')
            self.pump_until(lambda:self.app.robot.robot.q[axis]>before)
            self.app._stop()
            self.pump_until(lambda:not self.app.busy and not self.app.stop_pending.is_set())
            self.assertTrue(self.app.robot.robot.enabled)
        with patch('app.messagebox.askokcancel',return_value=True): self.app._robot_action('release')
        self.pump_until(lambda:not self.app.busy)
        count=sum(a[0] in ('manual_step','send_angle','move_angles','set_encoder') for a in self.app.robot.actions)
        panel.press(0,1); self.pump_until(lambda:not self.app.busy)
        self.assertEqual(sum(a[0] in ('manual_step','send_angle','move_angles','set_encoder') for a in self.app.robot.actions),count)
        self.assertFalse(self.app.robot.robot.enabled)

    def test_manual_layout_fits_default_and_minimum_window(self):
        self.root.deiconify()
        self.app.notebook.select(self.app.manual.frame)
        self.app.manual.show_state({'angles':[-124.18,-62.31,-20.47,-9.58,-3.6,57.83],
                                    'coords':[-220.6,-113.2,112.4,0,0,0],
                                    'temps':[46,34,34,42,35,36],
                                    'thermal_warning':'J3 온도 응답 150°C 기록 · 추가 이동 보류. 장비 점검이 필요합니다.'})
        self.assertIn('150°C',self.app.manual.position.get())
        self.app.manual.range_text.set('현재 위치 중심 ±20mm 제한 적용 · 충돌 검사는 별도')
        self.app.manual.saved_text.set('불러옴: 20261111-174500-123456.json · 이동 없음')
        def leaves(widget):
            children=widget.winfo_children()
            if not children:
                yield widget
            for child in children: yield from leaves(child)
        for size in ('2200x1500','1800x1280'):
            self.root.geometry(size)
            for panel in self.app.notebook.winfo_children():
                self.app.notebook.select(panel)
                self.root.update()
                for w in leaves(panel):
                    self.assertTrue(w.winfo_ismapped(),str(w))
                    x=w.winfo_rootx()-panel.winfo_rootx()
                    y=w.winfo_rooty()-panel.winfo_rooty()
                    with self.subTest(size=size,widget=str(w)):
                        self.assertGreaterEqual(x,-1)
                        self.assertGreaterEqual(y,-1)
                        self.assertLessEqual(x+w.winfo_width(),panel.winfo_width()+1)
                        self.assertLessEqual(y+w.winfo_height(),panel.winfo_height()+1)
                        self.assertGreaterEqual(w.winfo_height()+2,w.winfo_reqheight())
        self.root.withdraw()

    def test_manual_pointer_bindings_map_all_twelve_buttons(self):
        self.root.deiconify()
        panel=self.app.manual
        self.app.notebook.select(panel.frame)
        self.root.update()
        with patch.object(panel,'press',return_value='break') as pressed:
            for i,button in enumerate(panel.buttons):
                button.event_generate('<ButtonPress-1>',x=5,y=5)
                self.root.update()
                pressed.assert_called_with(i//2,-1 if i%2==0 else 1,button)
        self.root.withdraw()

    def test_manual_release_leave_focus_and_tab_stop_paths(self):
        panel=self.app.manual
        panel.single.set(False)
        self.root.deiconify(); self.app.notebook.select(panel.frame); self.root.update()
        with patch.object(self.app,'_stop') as stop:
            for event in ('<ButtonRelease-1>','<Leave>'):
                panel.active=True; panel.held.set()
                panel.buttons[6].event_generate(event,x=5,y=5)
                self.root.update()
                self.assertFalse(panel.held.is_set())
                stop.assert_not_called()  # Jog worker owns STOP; no duplicate worker.
            panel.active=True
            with patch.object(self.root,'focus_displayof',return_value=None): panel.check_focus()
            stop.assert_called_with()
            self.app.notebook.select(0); self.root.update()
            stop.assert_called_with()
        panel.finish(); self.root.withdraw()

    def test_pick_requires_source_reference_and_uses_moved_source(self):
        self.app.test_mode.set('pick')
        self.app.yaw_correction.set(False)
        with self.assertRaisesRegex(ValueError,'역할'):
            self.app._make_plan()
        self.app._remember_reference()
        self.app.vars['place'].set('')
        self.app.vars['home'].set('')
        self.app.vars['layers'].set('')
        self.app.vars['layer_height'].set('')
        self.app.worker.scene.set_pose(450,320,0)
        self.app.worker.invalidate()
        self.wait_stable()
        recipe,target,steps=self.app._make_plan()
        self.assertEqual(len(steps),5)
        self.assertAlmostEqual(steps[2].value[0],recipe.pick[0]+target[0]-recipe.reference[0])
        self.app._connect()
        self.pump_until(lambda:not self.app.busy)
        self.app._preview()
        self.app._run()
        self.pump_until(lambda:not self.app.busy)
        record,_=self.app.last_result
        self.assertEqual(record['test'],'pick')
        self.assertTrue(record['program_completed'])
        self.assertTrue(record['source_tracking_finished_at_close'])
        self.assertEqual(self.app.stack_index,0)
        self.assertEqual(self.app.robot.robot.g,recipe.close_value)
        self.errors.assert_not_called()

    def test_fixed_and_moved_plans_are_different(self):
        recipe, reference, fixed = self.app._make_plan()
        self.assertEqual(len(fixed), 11)
        self.app.worker.scene.set_pose(450, 320, 15)
        self.app.worker.invalidate()
        self.wait_stable()
        with self.assertRaisesRegex(ValueError, "정위치"):
            self.app._make_plan()
        self.app.test_mode.set("moved")
        _, target, moved = self.app._make_plan()
        self.assertGreater(target[0] - reference[0], 8)
        original_place = next(s.value for s in fixed if s.label == "놓기 위치로 하강")
        moved_place = next(s.value for s in moved if s.label == "놓기 위치로 하강")
        self.assertGreater(moved_place[0] - original_place[0], 8)
        self.assertGreater(moved_place[5], 10)
        self.camera_mock.assert_not_called()

    def test_profile_roundtrip_clears_live_permission_and_checkpoints(self):
        path = self.folder/"profile.json"
        original = self.app.vars["pick"].get()
        with patch("app.filedialog.asksaveasfilename", return_value=str(path)):
            self.app._save_profile()
        self.assertTrue(path.is_file())
        self.assertTrue(path.with_suffix(".npz").is_file())
        stored = json.loads(path.read_text(encoding="utf-8"))
        self.assertTrue(stored["simulated"])
        self.app.vars["pick"].set("120, -50, 80, 180, 0, 0")
        self.app.arm_live.set(True)
        self.app.checks = [{"error_mm": 0.1}, {"error_mm": 0.2}]
        with patch("app.filedialog.askopenfilename", return_value=str(path)):
            self.app._load_profile()
        self.assertEqual(self.app.vars["pick"].get(), original)
        self.assertEqual(self.app.checks, [])
        self.assertFalse(self.app.arm_live.get())
        self.assertIsNone(self.app.robot)
        self.assertTrue(self.app.detector.is_taught)
        self.errors.assert_not_called()

    def test_reteaching_target_requires_reference_and_checks_again(self):
        self.app.checks = [{"error_mm": .1}, {"error_mm": .1}]
        self.app.last_snapshot = self.app.worker.snapshot()
        self.app.render_transform = (1., 0., 0.)
        self.app._select()
        self.app._mouse_down(SimpleNamespace(x=320, y=240))
        self.app._mouse_up(SimpleNamespace(x=480, y=360))
        self.assertTrue(self.app.detector.is_taught)
        self.assertIsNone(self.app.reference)
        self.assertEqual(self.app.checks, [])
        self.assertFalse(self.app.selecting)
        self.wait_stable()
        self.app._remember_reference()
        self.assertAlmostEqual(self.app.reference[0], 180, delta=.5)
        self.errors.assert_not_called()

    def test_calibration_pair_and_independent_checkpoint_workflow(self):
        for point in [(20, 20), (780, 20), (780, 580), (20, 580)]:
            self.app.selected_point = point
            self.app.cal_x.set(str(100 + point[0] * .2))
            self.app.cal_y.set(str(-100 + point[1] * .2))
            self.app._add_pair()
        self.app._fit()
        self.assertIsNotNone(self.app.worker.calibration)
        self.assertIsNone(self.app.reference)
        for point in [(250, 200), (550, 400)]:
            self.app.selected_point = point
            self.app.cal_x.set(str(100 + point[0] * .2))
            self.app.cal_y.set(str(-100 + point[1] * .2))
            self.app._check_calibration()
        self.assertEqual(len(self.app.checks), 2)
        self.assertTrue(all(row["error_mm"] < .001 for row in self.app.checks))
        self.wait_stable()
        self.app._remember_reference()
        self.assertIsNotNone(self.app.reference)
        self.errors.assert_not_called()

    def test_live_mode_clears_simulated_tracking_and_taught_values(self):
        self.app.manual.q[0].set('99.00°')
        self.app.mode.set("실물 myCobot")
        self.app._mode_changed()
        self.assertIsNone(self.app.robot)
        self.assertIsNone(self.app.reference)
        self.assertIsNone(self.app.worker.calibration)
        self.assertFalse(self.app.detector.is_taught)
        self.assertEqual(self.app.worker.snapshot()["source"], "stopped")
        self.assertEqual(self.app.manual.q[0].get(),'—')
        for key in ("pick", "place", "home", "workspace"):
            self.assertEqual(self.app.vars[key].get(), "")
        self.camera_mock.assert_not_called()

    def test_one_layer_simulation_saves_unverified_physical_result(self):
        self.app._connect()
        self.pump_until(lambda: not self.app.busy)
        self.assertTrue(self.app.robot.simulate)
        self.assertEqual(self.app.robot.actions, [])
        self.app._preview()
        self.app._run()
        self.pump_until(lambda: not self.app.busy)
        self.assertIsNotNone(self.app.last_result)
        record, path = self.app.last_result
        self.assertTrue(record["program_completed"])
        self.assertTrue(record["simulated"])
        self.assertEqual(record["physical_result"], "not_applicable")
        self.assertEqual(self.app.stack_index, 1)
        self.assertTrue(path.is_file())
        self.assertIn(self.folder, path.parents)
        self.assertEqual(len(record["events"]), 11)
        self.camera_mock.assert_not_called()
        self.errors.assert_not_called()

    def test_profile_cannot_cross_simulation_and_live_modes(self):
        path = self.folder/"simulation.json"
        with patch("app.filedialog.asksaveasfilename", return_value=str(path)):
            self.app._save_profile()
        self.app.mode.set("실물 myCobot")
        self.app._mode_changed()
        with patch("app.filedialog.askopenfilename", return_value=str(path)):
            self.app._load_profile()
        self.errors.assert_called_once()
        self.assertFalse(self.app.detector.is_taught)
        self.assertIsNone(self.app.worker.calibration)

    def test_changed_conditions_invalidate_reviewed_live_plan_without_motion(self):
        # This is still a fake SDK device and synthetic frame source. A source
        # metadata double exercises the real-mode validation branch only.
        arm = RobotAdapter(simulate=True)
        arm.connect()
        arm.simulate = False
        self.app.robot = arm
        self.app.calibration_source = "camera:0"
        self.app.checks = [{"error_mm": .1}, {"error_mm": .1}]
        snapshot = self.app.worker.snapshot()
        snapshot["source"] = "camera:0"
        try:
            with patch.object(self.app.worker, "snapshot", return_value=snapshot), patch("app.run_plan") as run:
                self.app._preview()
                self.assertTrue(self.app.pending_plan)
                self.app.vars["speed"].set("30")
                self.app.arm_live.set(True)
                self.app._run()
                self.assertFalse(self.app.busy)
                self.errors.assert_called_once()
                run.assert_not_called()
                self.assertEqual(arm.actions, [])
        finally:
            arm.simulate = True

    def test_real_layer_advances_only_after_manual_success_record(self):
        record = {"program_completed": True, "simulated": False, "layer": 1,
                  "physical_result": "unconfirmed"}
        path = self.folder/"mock-real-result.json"
        self.app._trial_done((record, path))
        self.assertEqual(self.app.stack_index, 0)
        self.assertTrue(self.app.needs_reconcile)
        with patch("app.simpledialog.askstring", return_value="Unit test manual verdict; no hardware"):
            self.app._record_verdict("success")
        self.assertEqual(self.app.stack_index, 1)
        self.assertFalse(self.app.needs_reconcile)
        stored = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(stored["physical_result"], "success")
        self.assertIn("Unit test", stored["observation"])


if __name__ == "__main__":
    unittest.main()
