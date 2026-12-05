"""Injected-SDK teaching worker checks. No robot, SSH or camera access."""
from collections import defaultdict, deque
from copy import deepcopy
import json
import io
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from devices.mycobot_pi import teach_worker
from devices.mycobot_pi.teach_worker import Cancelled, TeachController, Terminated


ANGLES = [20., -80., 40., 50., -10., 15.]
COORDS = [25., 205., 168., -54., 40., 27.]
MOVE = {'kind': 'move', 'label': '몸통 위', 'angles': ANGLES, 'coords': COORDS, 'speed': 5}
GRIP = {'kind': 'grip', 'label': '잡기', 'value': 48, 'speed': 5, 'expect_min': 48, 'expect_max': 55}
WAIT = {'kind': 'wait', 'label': '대기', 'seconds': .5}


class FakeSdk:
    def __init__(self):
        self.calls = []
        self.responses = defaultdict(deque)
        self.hooks = {}
        self.angles, self.coords = list(ANGLES), list(COORDS)
        self.destinations = {tuple(ANGLES): list(COORDS)}
        self.destinations[(0.,)*6] = [45.6, -63.4, 420.9, -90., 0., -90.]
        self.jaw, self.fault, self.arm_moving, self.jaw_moving = 60, 0, 0, 0
        self.joints = {i: 1 for i in range(1, 7)}
        self.grip_feedback = 52
        self.servo_register23 = [0, 4, 0, 4, 0, 0]

    def reply(self, name, args, default):
        self.calls.append((name, args))
        if name in self.hooks:
            self.hooks[name](self, *args)
        value = self.responses[name].popleft() if self.responses[name] else default
        if isinstance(value, BaseException):
            raise value
        return value() if callable(value) else deepcopy(value)

    def get_reference_frame(self): return self.reply('get_reference_frame', (), 0)
    def get_end_type(self): return self.reply('get_end_type', (), 0)
    def get_fresh_mode(self): return self.reply('get_fresh_mode', (), 0)
    def get_angles(self): return self.reply('get_angles', (), self.angles)
    def get_coords(self): return self.reply('get_coords', (), self.coords)
    def get_gripper_value(self): return self.reply('get_gripper_value', (), self.jaw)
    def get_error_information(self): return self.reply('get_error_information', (), self.fault)
    def is_moving(self): return self.reply('is_moving', (), self.arm_moving)
    def is_gripper_moving(self): return self.reply('is_gripper_moving', (), self.jaw_moving)
    def is_all_servo_enable(self): return self.reply('is_all_servo_enable', (), int(all(self.joints.values())))
    def is_servo_enable(self, joint): return self.reply('is_servo_enable', (joint,), self.joints[joint])
    def get_servo_temps(self): return self.reply('get_servo_temps', (), [35]*6)
    def get_servo_data(self, joint, address):
        return self.reply('get_servo_data', (joint, address), self.servo_register23[joint-1])
    def angles_to_coords(self, angles):
        return self.reply('angles_to_coords', (list(angles),), self.destinations[tuple(angles)])
    def stop(self):
        self.arm_moving = 0
        return self.reply('stop', (), 1)
    def clear_queue(self): return self.reply('clear_queue', (), 1)
    def gripper_stop(self):
        self.jaw_moving = 0
        return self.reply('gripper_stop', (), 1)
    def clear_error_information(self):
        self.fault = 0
        return self.reply('clear_error_information', (), 1)
    def release_servo(self, joint):
        self.joints[joint] = 0
        return self.reply('release_servo', (joint,), 1)
    def focus_servo(self, joint):
        self.joints[joint] = 1
        return self.reply('focus_servo', (joint,), 1)
    def send_angles(self, angles, speed):
        self.angles = list(angles)
        self.coords = list(self.destinations.get(tuple(angles), self.coords))
        return self.reply('send_angles', (list(angles), speed), 1)
    def set_gripper_value(self, value, speed):
        self.jaw = self.grip_feedback
        return self.reply('set_gripper_value', (value, speed), 1)


class TeachWorkerTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.
        self.sdk = FakeSdk()
        self.cancel = threading.Event()
        self.events = []
        self.sleep_hook = None
        self.controller = TeachController(self.sdk, self.cancel, self.emit,
                                          clock=lambda: self.now, sleep=self.sleep)

    def emit(self, event, data): self.events.append((event, data))
    def sleep(self, seconds):
        self.now += seconds
        if self.sleep_hook: self.sleep_hook(seconds)
    def count(self, name): return sum(n == name for n, _ in self.sdk.calls)
    def writes(self): return [n for n, _ in self.sdk.calls if not n.startswith(('get_', 'is_'))]
    def execute(self, step):
        args = dict(step, confirmed=True)
        return self.controller.handle(step['kind'], args)

    def assert_halted(self):
        self.assertTrue(self.controller.blocked)
        self.assertFalse(self.controller.active)
        self.assertGreaterEqual(self.count('stop'), 1)
        self.assertGreaterEqual(self.count('clear_queue'), 1)

    def test_construction_snapshot_capture_and_ready_never_write(self):
        self.assertEqual(self.sdk.calls, [])
        self.controller.ready()
        snapshot = self.controller.handle('snapshot', {})
        captured = self.controller.handle('capture', {})
        self.assertEqual(snapshot['angles'], ANGLES)
        self.assertEqual(captured['coords'], COORDS)
        self.assertEqual(captured['gripper'], 60)
        self.assertEqual(self.writes(), [])

    def test_position_diagnostics_reads_each_joint_twice_without_device_writes(self):
        result = self.controller.handle('position_diagnostics', {})
        self.assertEqual(result['snapshot']['angles'], ANGLES)
        self.assertEqual(result['snapshot']['coords'], COORDS)
        self.assertEqual(result['servo_position_register23'], [0, 4, 0, 4, 0, 0])
        self.assertEqual(result['reads'], [[0, 4, 0, 4, 0, 0]]*2)
        self.assertEqual(result['meanings'], ['smooth', 'precision', 'smooth', 'precision', 'smooth', 'smooth'])
        self.assertTrue(result['consistent'])
        self.assertEqual([args for name, args in self.sdk.calls if name == 'get_servo_data'],
                         [(joint, 23) for joint in range(1, 7)]*2)
        self.assertEqual(self.writes(), [])
        self.assertFalse(self.controller.active)
        self.assertFalse(self.controller.blocked)

    def test_position_diagnostics_keeps_unknown_and_inconsistent_raw_values(self):
        for second_value in (17, 4):
            with self.subTest(second_value=second_value):
                self.setUp()
                first = [17, 0, 4, 255, 0, 4]
                second = [second_value]+first[1:]
                self.sdk.responses['get_servo_data'].extend(first+second)
                result = self.controller.handle('position_diagnostics', {})
                self.assertEqual(result['reads'], [first, second])
                self.assertEqual(result['consistent'], first == second)
                self.assertEqual(result['servo_position_register23'], first if first == second else None)
                self.assertEqual(result['meanings'][0], 'unknown')
                self.assertEqual(result['meanings'][3], 'unknown')
                self.assertEqual(self.count('get_servo_data'), 12)
                self.assertEqual(self.writes(), [])

    def test_position_diagnostics_invalid_or_unsupported_read_fails_without_retry_or_halt(self):
        for response in (None, True, -1, 256, 4.0, '4', [4], OSError('UART read failed'),
                         NotImplementedError('unsupported'), AttributeError('no such SDK method')):
            with self.subTest(response=repr(response)):
                self.setUp()
                self.controller.last_result = {'old_move': True}
                self.sdk.responses['get_servo_data'].append(response)
                with self.assertRaisesRegex(RuntimeError, '위치 설정 진단 실패'):
                    self.controller.handle('position_diagnostics', {})
                self.assertEqual(self.count('get_servo_data'), 1)
                self.assertEqual(self.writes(), [])
                self.assertIsNone(self.controller.last_result)
                self.assertFalse(self.controller.blocked)

    def test_position_diagnostics_requires_idle_held_fault_free_preflight(self):
        for condition in ('blocked', 'released', 'fault', 'moving', 'cancel'):
            with self.subTest(condition=condition):
                self.setUp()
                if condition == 'blocked': self.controller.blocked = True
                elif condition == 'released': self.controller.needs_hold = True
                elif condition == 'fault': self.sdk.fault = 19
                elif condition == 'moving': self.sdk.arm_moving = 1
                else: self.cancel.set()
                with self.assertRaises((Cancelled, RuntimeError)):
                    self.controller.handle('position_diagnostics', {})
                self.assertEqual(self.count('get_servo_data'), 0)
                self.assertEqual(self.writes(), [])

    def test_position_diagnostics_deadline_bounds_preflight_registers_and_snapshot(self):
        for method, expected_reads in (('get_reference_frame', 0), ('get_servo_data', 1), ('get_coords', 12)):
            with self.subTest(method=method):
                self.setUp()
                def exceed_deadline(*_): self.now += 16
                self.sdk.hooks[method] = exceed_deadline
                with self.assertRaises(TimeoutError):
                    self.controller.handle('position_diagnostics', {})
                self.assertEqual(self.count('get_servo_data'), expected_reads)
                self.assertEqual(self.sdk.calls[-1][0], method)
                self.assertEqual(self.writes(), [])
                self.assertIsNone(self.controller.last_result)

    def test_position_diagnostics_cancel_or_new_fault_stops_reading_without_halt(self):
        for failure in ('cancel', 'fault', 'final_fault'):
            with self.subTest(failure=failure):
                self.setUp()
                def interrupt_diagnostic(*_):
                    count = self.count('get_servo_data')
                    if failure == 'cancel' and count == 2: self.cancel.set()
                    elif failure == 'fault' and count == 2: self.sdk.fault = 19
                    elif failure == 'final_fault' and count == 12: self.sdk.fault = 19
                self.sdk.hooks['get_servo_data'] = interrupt_diagnostic
                with self.assertRaises((Cancelled, RuntimeError)):
                    self.controller.handle('position_diagnostics', {})
                self.assertEqual(self.count('get_servo_data'), 12 if failure == 'final_fault' else 2)
                self.assertEqual(self.writes(), [])
                self.assertIsNone(self.controller.last_result)

    def test_mutations_require_operator_confirmation_before_even_querying(self):
        cases = [('move', MOVE), ('grip', GRIP), ('run', {'steps': [MOVE]}),
                 ('release', {}), ('hold', {}), ('recover', {}), ('home', {})]
        for op, args in cases:
            with self.subTest(op=op):
                self.setUp()
                with self.assertRaises(ValueError): self.controller.handle(op, args)
                self.assertEqual(self.sdk.calls, [])

    def test_simulation_project_is_rejected_for_live_actions(self):
        for op, args in [('move', MOVE), ('grip', GRIP), ('run', {'steps': [MOVE]}),
                         ('release', {}), ('hold', {}), ('recover', {}), ('home', {})]:
            with self.subTest(op=op):
                self.setUp()
                with self.assertRaisesRegex(ValueError, '연습 프로젝트'):
                    self.controller.handle(op, dict(args, confirmed=True, supported=True, simulation=True))
                self.assertEqual(self.sdk.calls, [])

    def test_invalid_step_and_invalid_later_run_step_do_not_write(self):
        bad = dict(MOVE, angles=[0, -141, 0, 0, 0, 0])
        for op, args in [('move', bad), ('run', {'steps': [MOVE, bad]}),
                         ('grip', dict(GRIP, value=True)), ('run', {'steps': []})]:
            with self.subTest(op=op, args=args):
                self.setUp()
                with self.assertRaises(ValueError): self.controller.handle(op, dict(args, confirmed=True))
                self.assertEqual(self.sdk.calls, [])

    def test_nonmove_first_run_step_is_rejected_before_device_writes(self):
        with self.assertRaisesRegex(ValueError, '첫 동작'):
            self.controller.handle('run', {'steps': [GRIP, MOVE], 'confirmed': True})
        self.assertEqual(self.writes(), [])

    def test_single_move_sends_joint_target_once_and_observes_stability(self):
        result = self.execute(MOVE)
        self.assertEqual(result['angles'], ANGLES)
        self.assertEqual(result['coords'], COORDS)
        self.assertEqual(self.count('send_angles'), 1)
        self.assertEqual(self.count('send_coords'), 0)
        self.assertEqual(self.writes(), ['send_angles'])
        self.assertFalse(self.controller.active)
        self.assertEqual(result['arrival_policy'], 'controller_stopped_and_pose_stable')
        self.assertTrue(result['pose_stable'])
        self.assertFalse(result['target_pose_verified'])
        self.assertTrue(result['pose_error_is_diagnostic'])
        self.assertGreaterEqual(result['stable_seconds'], 1.)
        self.assertEqual(result['required_stable_seconds'], 1.)
        self.assertEqual(result['required_stable_samples'], 3)
        self.assertEqual(result['observed_samples'], 5)
        self.assertEqual(result['stable_samples'], result['settled_samples'])
        self.assertEqual(result['stable_samples'], 5)

    def test_home_explicitly_sends_six_zero_joint_angles_not_cartesian_origin(self):
        result = self.controller.handle('home', {'confirmed':True, 'speed':5})
        sends = [args for name,args in self.sdk.calls if name == 'send_angles']
        self.assertEqual(sends, [([0.]*6,5)])
        self.assertEqual(result['angles'], [0.]*6)
        self.assertEqual(result['coords'], self.sdk.destinations[(0.,)*6])
        self.assertEqual(self.writes(), ['angles_to_coords','send_angles'])
        self.assertEqual(self.count('send_coords'), 0)

    def test_home_refuses_bad_speed_or_missing_fk_without_moving(self):
        for speed in (True, 0, 101):
            with self.subTest(speed=speed):
                self.setUp()
                with self.assertRaises(ValueError):
                    self.controller.handle('home', {'confirmed':True, 'speed':speed})
                self.assertEqual(self.sdk.calls, [])
        self.setUp()
        self.sdk.responses['angles_to_coords'].extend([None, None])
        with self.assertRaisesRegex(RuntimeError, 'angles_to_coords'):
            self.controller.handle('home', {'confirmed':True})
        self.assertEqual(self.count('send_angles'), 0)
        self.assert_halted()

    def test_missed_read_retries_only_the_read(self):
        def after_send(sdk, *_):
            sdk.responses['get_error_information'].extend([-1, 0])
            sdk.responses['is_moving'].extend([None, 0])
            sdk.responses['get_angles'].extend([OSError('temporary'), ANGLES])
        self.sdk.hooks['send_angles'] = after_send
        self.execute(MOVE)
        self.assertEqual(self.count('send_angles'), 1)
        self.assertEqual(self.writes(), ['send_angles'])

    def test_repeated_missing_reads_halt_and_do_not_reissue_target(self):
        self.sdk.hooks['send_angles'] = lambda sdk,*_: sdk.responses['is_moving'].extend([None, -1])
        with self.assertRaisesRegex(RuntimeError, 'is_moving'): self.execute(MOVE)
        self.assertEqual(self.count('send_angles'), 1)
        self.assert_halted()

    def test_positive_error_halts_without_automatic_error_clear(self):
        self.sdk.hooks['send_angles'] = lambda sdk,*_: sdk.responses['get_error_information'].extend([33, 0])
        with self.assertRaisesRegex(RuntimeError, '33'): self.execute(MOVE)
        self.assertEqual(self.count('send_angles'), 1)
        self.assertEqual(self.count('clear_error_information'), 0)
        self.assertEqual(list(self.sdk.responses['get_error_information']), [0])
        self.assert_halted()

    def test_cancel_during_send_ack_wins_over_success(self):
        self.sdk.hooks['send_angles'] = lambda *_: self.cancel.set()
        with self.assertRaises(Cancelled): self.execute(MOVE)
        self.assertEqual(self.count('send_angles'), 1)
        self.assert_halted()
        self.assertNotIn('angles', self.controller.last_result)

    def test_capture_cancel_during_observation_wait_does_not_return_pose(self):
        sleeps = []
        def cancel_last(_):
            sleeps.append(1)
            if len(sleeps) == 3: self.cancel.set()
        self.sleep_hook = cancel_last
        with self.assertRaises(Cancelled): self.controller.handle('capture', {})
        self.assertEqual(self.writes(), [])

    def test_capture_rejects_one_time_sag_instead_of_replacing_the_intended_pose(self):
        sagged_angles = [ANGLES[0]+1.2]+ANGLES[1:]
        sagged_coords = COORDS[:2]+[COORDS[2]-3.5]+COORDS[3:]
        def sag_after_early_samples(_):
            if self.now >= .8:
                self.sdk.angles = sagged_angles[:]
                self.sdk.coords = sagged_coords[:]
        self.sleep_hook = sag_after_early_samples
        with self.assertRaisesRegex(RuntimeError, '목표 자세가 확인 중 달라져'):
            self.controller.handle('capture', {})
        self.assertGreaterEqual(self.now, .8)
        self.assertLess(self.now, 2)
        self.assertEqual(self.writes(), [])

    def test_capture_preserves_first_observation_without_initial_wait_or_averaging(self):
        capture_times = []
        self.sdk.hooks['get_coords'] = lambda *_: capture_times.append(self.now)
        def small_variation(_):
            if self.now >= .6:
                self.sdk.angles = [ANGLES[0]+.2]+ANGLES[1:]
                self.sdk.coords = COORDS[:2]+[COORDS[2]-.5]+COORDS[3:]
                self.sdk.jaw = 61
        self.sleep_hook = small_variation
        result = self.controller.handle('capture', {})
        self.assertEqual(capture_times[0], 0)
        self.assertEqual(result['angles'], ANGLES)
        self.assertEqual(result['coords'], COORDS)
        self.assertEqual(result['gripper'], 60)
        self.assertNotEqual(result['angles'], self.sdk.angles)
        self.assertGreaterEqual(self.now, 2)
        self.assertLess(self.now, 3)
        self.assertEqual(self.writes(), [])

    def test_capture_requires_five_observations_even_when_queries_are_slow(self):
        def slow_temperature(*_): self.now += .65
        self.sdk.hooks['get_servo_temps'] = slow_temperature
        result = self.controller.handle('capture', {})
        self.assertEqual(result['angles'], ANGLES)
        self.assertEqual(self.count('get_servo_temps'), 5)
        self.assertGreaterEqual(self.now, 4)
        self.assertEqual(self.writes(), [])

    def test_capture_gradual_persistent_drift_is_rejected_without_reanchoring(self):
        def drift(_):
            elapsed = self.now
            self.sdk.angles = [ANGLES[0]+elapsed*.4]+ANGLES[1:]
            self.sdk.coords = COORDS[:2]+[COORDS[2]-elapsed]+COORDS[3:]
        self.sleep_hook = drift
        with self.assertRaisesRegex(RuntimeError, '목표 자세가 확인 중 달라져'):
            self.controller.handle('capture', {})
        self.assertLess(self.now, 2)
        self.assertEqual(self.writes(), [])

    def test_capture_inconsistent_angle_bracket_fails_instead_of_restarting_window(self):
        inconsistent = []
        def change_during_coordinate_read(sdk):
            if self.now >= .8 and not inconsistent:
                sdk.responses['get_angles'].append([ANGLES[0]+.3]+ANGLES[1:])
                inconsistent.append(self.now)
        self.sdk.hooks['get_coords'] = change_during_coordinate_read
        with self.assertRaisesRegex(RuntimeError, '목표 자세 관측 중 관절이 달라져'):
            self.controller.handle('capture', {})
        self.assertEqual(len(inconsistent), 1)
        self.assertEqual(self.now, inconsistent[0])
        self.assertEqual(self.writes(), [])

    def test_capture_inconsistent_first_observation_fails_without_accepting_later_pose(self):
        self.sdk.responses['get_angles'].extend((ANGLES, ANGLES, [ANGLES[0]+.3]+ANGLES[1:]))
        with self.assertRaisesRegex(RuntimeError, '목표 자세 관측 중 관절이 달라져'):
            self.controller.handle('capture', {})
        self.assertEqual(self.now, 0)
        self.assertEqual(self.count('get_coords'), 1)
        self.assertEqual(self.writes(), [])

    def test_capture_state_change_after_initial_ready_fails_without_writing(self):
        for state, value in (('fault', 19), ('arm_moving', 1), ('jaw_moving', 1),
                             ('joints', {i: int(i != 6) for i in range(1,7)})):
            with self.subTest(state=state):
                self.setUp()
                def change_after_wait(_, state=state, value=value):
                    if self.now >= .8:
                        setattr(self.sdk, state, value)
                self.sleep_hook = change_after_wait
                with self.assertRaises(RuntimeError): self.controller.handle('capture', {})
                self.assertEqual(self.writes(), [])

    def test_capture_cancel_on_final_bracket_query_wins_over_stability(self):
        def cancel_final_query(*_):
            if self.now >= 2 and self.count('get_angles') % 3 == 0:
                self.cancel.set()
        self.sdk.hooks['get_angles'] = cancel_final_query
        with self.assertRaises(Cancelled): self.controller.handle('capture', {})
        self.assertGreaterEqual(self.now, 2)
        self.assertEqual(self.writes(), [])

    def test_capture_deadline_is_checked_after_each_query_before_later_queries(self):
        starts = []
        def slow_query(*_):
            starts.append(self.now)
            self.now += .4
        for name in ('get_reference_frame', 'get_end_type', 'get_fresh_mode', 'get_angles',
                     'get_coords', 'get_gripper_value', 'get_error_information', 'is_moving',
                     'is_gripper_moving', 'is_all_servo_enable', 'get_servo_temps'):
            self.sdk.hooks[name] = slow_query
        with self.assertRaises(TimeoutError): self.controller.handle('capture', {})
        self.assertTrue(starts)
        self.assertTrue(all(start < 15 for start in starts))
        self.assertLess(self.now, 15.5)
        self.assertEqual(self.writes(), [])

    def test_stopped_move_reports_large_coordinate_and_orientation_residuals_without_retry(self):
        self.sdk.destinations[tuple(ANGLES)] = [100, 100, 100, 0, 0, 0]
        result = self.execute(MOVE)
        self.assertEqual(result['coords'], [100, 100, 100, 0, 0, 0])
        self.assertGreater(result['position_error_mm'], 100)
        self.assertEqual(result['angle_error_deg'], 54)
        self.assertEqual(self.observations()[-1]['target_coords'], COORDS)
        self.assertEqual(self.count('send_angles'), 1)
        self.assertEqual(self.writes(), ['send_angles'])
        self.assertFalse(self.controller.blocked)

    def test_stopped_move_reports_joint_residual_without_correction(self):
        def remain_off_target(sdk, *_): sdk.angles = [25]+ANGLES[1:]
        self.sdk.hooks['send_angles'] = remain_off_target
        result = self.execute(MOVE)
        self.assertEqual(result['joint_error_deg'], 5)
        self.assertEqual(result['angles'], [25]+ANGLES[1:])
        self.assertEqual(self.observations()[-1]['target_angles'], ANGLES)
        self.assertEqual(self.count('send_angles'), 1)
        self.assertEqual(self.writes(), ['send_angles'])
        self.assertFalse(self.controller.blocked)

    def observations(self):
        return [row for event, row in self.events if event == 'motion_observation']

    def test_false_stopped_flag_with_j4_settling_delays_following_grip(self):
        # Same pattern as the field report: moving=0, but J4 keeps settling.
        j4_offsets = deque([1.41, 1.41, 1.06, .71, .16, -.09])
        last_change = []
        def settle_after_command(_):
            if j4_offsets:
                self.sdk.angles[3] = ANGLES[3]+j4_offsets.popleft()
                last_change[:] = [self.now]
        self.sleep_hook = settle_after_command
        grip_times = []
        self.sdk.hooks['set_gripper_value'] = lambda *_: grip_times.append(self.now)
        result = self.controller.handle('run', {'steps': [MOVE, GRIP], 'confirmed': True})
        rows = self.observations()
        self.assertEqual(result['completed_steps'], 2)
        self.assertFalse(rows[2]['pose_stable'])
        self.assertEqual(rows[2]['settled_samples'], 1)
        self.assertGreaterEqual(grip_times[0]-last_change[0], 1.)
        self.assertTrue(rows[-1]['pose_stable'])
        self.assertEqual(self.writes(), ['send_angles', 'set_gripper_value'])

    def test_angles_bracketing_coordinate_read_rejects_inconsistent_sample(self):
        def change_during_first_coords(sdk):
            if self.count('get_coords') == 1:
                sdk.angles[3] += .5
        self.sdk.hooks['get_coords'] = change_during_first_coords
        result = self.execute(MOVE)
        rows = self.observations()
        self.assertFalse(rows[0]['sample_valid'])
        self.assertEqual(rows[0]['stability_reset_reason'], 'joint_sample_changed')
        self.assertEqual(rows[0]['settled_samples'], 0)
        self.assertAlmostEqual(rows[0]['paired_joint_span_deg'], .5)
        self.assertEqual(rows[0]['angles_before'], ANGLES)
        self.assertEqual(rows[0]['angles'][3], ANGLES[3]+.5)
        self.assertEqual(result['observed_samples'], 6)
        self.assertEqual(result['stable_samples'], 5)
        self.assertEqual(self.writes(), ['send_angles'])

    def test_stability_checks_every_pair_not_only_first_or_adjacent_sample(self):
        offsets = deque([0., -.15, .15])
        def cross_both_sides_of_anchor(_):
            if offsets:
                self.sdk.angles[0] = ANGLES[0]+offsets.popleft()
        self.sleep_hook = cross_both_sides_of_anchor
        self.execute(MOVE)
        rows = self.observations()
        self.assertEqual([r['settled_samples'] for r in rows], [1, 2, 1, 2, 3, 4, 5])
        self.assertEqual(rows[2]['stability_reset_reason'], 'pose_changed')
        self.assertEqual(self.count('send_angles'), 1)

    def test_slow_cumulative_drift_never_completes_or_sends_following_grip(self):
        for drift_kind in ('joints', 'position', 'orientation'):
            with self.subTest(drift_kind=drift_kind):
                self.setUp()
                ticks = []
                def drift_each_sample(_):
                    ticks.append(1)
                    if drift_kind == 'joints':
                        self.sdk.angles[0] = ANGLES[0]+.08*len(ticks)
                    elif drift_kind == 'position':
                        self.sdk.coords[0] = COORDS[0]+.4*len(ticks)
                    else:
                        self.sdk.coords[3] = COORDS[3]+.2*len(ticks)
                self.sleep_hook = drift_each_sample
                with self.assertRaises(TimeoutError):
                    self.controller.handle('run', {'steps': [MOVE, GRIP], 'confirmed': True})
                self.assertTrue(self.observations())
                self.assertFalse(any(r['pose_stable'] for r in self.observations()))
                self.assertLessEqual(max(r['settled_samples'] for r in self.observations()), 3)
                self.assertGreaterEqual(self.now, 60.)
                self.assertLess(self.now, 60.4)
                self.assertEqual(self.count('send_angles'), 1)
                self.assertEqual(self.count('set_gripper_value'), 0)
                self.assert_halted()

    def test_all_bracketed_angles_count_toward_the_whole_window_joint_span(self):
        # Both individual brackets are <=.2 degrees and the after values are
        # close, but the full observed range crosses the window tolerance.
        self.sdk.responses['get_angles'].extend([
            [ANGLES[0]-.19]+ANGLES[1:], ANGLES,
            [ANGLES[0]+.1]+ANGLES[1:], [ANGLES[0]+.19]+ANGLES[1:],
        ])
        self.execute(MOVE)
        rows = self.observations()
        self.assertTrue(rows[0]['sample_valid'])
        self.assertTrue(rows[1]['sample_valid'])
        self.assertEqual(rows[1]['settled_samples'], 1)
        self.assertEqual(rows[1]['stability_reset_reason'], 'pose_changed')
        self.assertEqual(self.count('send_angles'), 1)

    def test_wrapped_orientation_is_compared_as_an_angle_for_stability(self):
        self.sdk.destinations[tuple(ANGLES)] = COORDS[:3]+[179.9]+COORDS[4:]
        self.sdk.responses['get_coords'].append(COORDS[:3]+[-179.9]+COORDS[4:])
        result = self.execute(MOVE)
        self.assertTrue(result['pose_stable'])
        self.assertEqual([r['settled_samples'] for r in self.observations()], [1, 2, 3, 4, 5])
        self.assertEqual(self.writes(), ['send_angles'])

    def test_move_cannot_succeed_if_final_stability_emit_passes_deadline(self):
        def expire_on_stability(event, row):
            self.emit(event, row)
            if event == 'motion_observation' and row['pose_stable']:
                self.now += 61
        self.controller.emit = expire_on_stability
        with self.assertRaises(TimeoutError):
            self.controller.handle('run', {'steps': [MOVE, GRIP], 'confirmed': True})
        self.assertEqual(self.count('send_angles'), 1)
        self.assertEqual(self.count('set_gripper_value'), 0)
        self.assert_halted()

    def test_cancel_on_final_angle_bracket_prevents_success_and_following_grip(self):
        def cancel_final_after_read(*_):
            if self.now >= 1.5 and self.count('get_angles') % 2 == 1:
                self.cancel.set()
        # run() reads one angle set before the paired observations.
        self.sdk.hooks['get_angles'] = cancel_final_after_read
        with self.assertRaises(Cancelled):
            self.controller.handle('run', {'steps': [MOVE, GRIP], 'confirmed': True})
        self.assertEqual(self.count('send_angles'), 1)
        self.assertEqual(self.count('set_gripper_value'), 0)
        self.assert_halted()

    def test_transient_coordinate_change_restarts_stability_window(self):
        self.sdk.responses['get_coords'].append([COORDS[0]+3.4]+COORDS[1:])
        result = self.execute(MOVE)
        self.assertEqual(result['coords'], COORDS)
        self.assertEqual([r['settled_samples'] for r in self.observations()], [1, 1, 2, 3, 4, 5])
        self.assertAlmostEqual(self.observations()[0]['position_error_mm'], 3.4)
        self.assertEqual(self.count('get_coords'), 6)
        self.assertEqual(self.count('send_angles'), 1)
        self.assertEqual(self.count('stop'), 0)

    def test_stopped_observations_can_span_old_six_second_window(self):
        def query_time(*_): self.now += 3
        self.sdk.hooks['get_coords'] = query_time
        self.sdk.destinations[tuple(ANGLES)] = [COORDS[0]+4.03]+COORDS[1:]
        result = self.execute(MOVE)
        rows = self.observations()
        self.assertEqual([r['settled_samples'] for r in rows], [1, 2, 3])
        self.assertGreater(rows[-1]['elapsed_seconds']-rows[0]['elapsed_seconds'], 6)
        self.assertLess(result['elapsed_seconds'], 60)
        self.assertAlmostEqual(result['position_error_mm'], 4.03)
        self.assertEqual(self.count('send_angles'), 1)
        self.assertEqual(self.count('stop'), 0)

    def test_residual_oscillation_across_old_boundary_does_not_block_stopped_move(self):
        self.sdk.responses['get_coords'].extend(
            [[COORDS[0]+delta]+COORDS[1:] for delta in [2.9, 3.1]*20])
        result = self.execute(MOVE)
        self.assertEqual([r['settled_samples'] for r in self.observations()], [1, 2, 3, 4, 5])
        self.assertAlmostEqual(result['position_error_mm'], 2.9)
        self.assertEqual(self.count('send_angles'), 1)
        self.assertEqual(self.count('stop'), 0)

    def test_persistent_residual_is_retained_in_success_diagnostics(self):
        actual = [COORDS[0]+3.4]+COORDS[1:]
        self.sdk.destinations[tuple(ANGLES)] = actual
        result = self.execute(MOVE)
        observed = self.observations()[-1]
        self.assertEqual(observed['coords'], actual)
        self.assertEqual(observed['target_coords'], COORDS)
        self.assertAlmostEqual(observed['position_error_mm'], 3.4)
        self.assertEqual(observed['joint_error_deg'], 0)
        self.assertEqual(observed['settled_samples'], 5)
        self.assertEqual(self.controller.last_result, result)
        self.assertEqual(self.count('send_angles'), 1)
        self.assertEqual(self.count('stop'), 0)

    def test_orientation_residual_is_diagnostic_and_does_not_reset_stopped_samples(self):
        self.sdk.destinations[tuple(ANGLES)] = COORDS[:3]+[COORDS[3]+3.1]+COORDS[4:]
        result = self.execute(MOVE)
        self.assertAlmostEqual(result['angle_error_deg'], 3.1)
        self.assertEqual([r['settled_samples'] for r in self.observations()], [1, 2, 3, 4, 5])
        self.assertEqual(self.count('send_angles'), 1)
        self.assertEqual(self.count('stop'), 0)

    def test_resumed_motion_resets_stopped_samples(self):
        def after_send(sdk, *_):
            # Two stopped observations (each bracketed), motion, then a new window.
            sdk.responses['is_moving'].extend([0,0,0,0,1,0,0,0,0,0,0])
        self.sdk.hooks['send_angles'] = after_send
        result = self.execute(MOVE)
        self.assertEqual(result['coords'], COORDS)
        self.assertEqual([r['settled_samples'] for r in self.observations()], [1, 2, 1, 2, 3, 4, 5])
        self.assertEqual(self.count('get_coords'), 7)
        self.assertEqual(self.count('send_angles'), 1)

    def test_motion_resuming_during_pose_read_discards_that_stopped_observation(self):
        def resume_during_second_pose(sdk):
            if self.count('get_coords') == 2:
                sdk.responses['is_moving'].append(1)
        self.sdk.hooks['get_coords'] = resume_during_second_pose
        result = self.execute(MOVE)
        self.assertEqual(result['coords'], COORDS)
        positive = [r['settled_samples'] for r in self.observations() if r['settled_samples']]
        self.assertEqual(positive, [1, 1, 2, 3, 4, 5])
        self.assertEqual(self.count('get_coords'), 7)
        self.assertEqual(self.count('send_angles'), 1)
        self.assertEqual(self.count('stop'), 0)

    def test_repeated_motion_resumption_cannot_extend_total_deadline(self):
        def after_send(sdk, *_):
            next_moving = [0]
            def alternating_motion(read_sdk):
                read_sdk.responses['is_moving'].append(next_moving[0])
                next_moving[0] = 1-next_moving[0]
            sdk.hooks['is_moving'] = alternating_motion
        self.sdk.hooks['send_angles'] = after_send
        with self.assertRaises(TimeoutError): self.execute(MOVE)
        self.assertGreaterEqual(self.now, 60.)
        self.assertLess(self.now, 60.4)
        self.assertEqual(self.count('send_angles'), 1)
        self.assert_halted()

    def test_final_coordinate_read_cannot_return_success_after_total_deadline(self):
        def delayed():
            self.now += 61
            return list(COORDS)
        self.sdk.responses['get_coords'].extend([COORDS, COORDS, delayed])
        with self.assertRaises(TimeoutError): self.execute(MOVE)
        self.assertEqual(self.count('send_angles'), 1)
        self.assert_halted()

    def test_sequence_continues_after_3_033_mm_residual_without_target_retry(self):
        self.sdk.destinations[tuple(ANGLES)] = [COORDS[0]+3.033]+COORDS[1:]
        next_angles = [ANGLES[0]+10]+ANGLES[1:]
        next_coords = [COORDS[0]+20]+COORDS[1:]
        self.sdk.destinations[tuple(next_angles)] = next_coords
        next_move = dict(MOVE, label='다음 위치', angles=next_angles, coords=next_coords)
        result = self.controller.handle('run', {'steps': [MOVE, GRIP, next_move], 'confirmed': True})
        self.assertEqual(result['completed_steps'], 3)
        self.assertAlmostEqual(result['results'][0]['position_error_mm'], 3.033)
        self.assertEqual(result['results'][1]['gripper'], 52)
        self.assertEqual(result['results'][2]['angles'], next_angles)
        self.assertEqual(self.writes(), ['send_angles', 'set_gripper_value', 'send_angles'])
        self.assertFalse(self.controller.blocked)

    def test_fault_or_cancel_at_stopped_completion_prevents_next_sequence_command(self):
        for failure in ('fault', 'cancel'):
            with self.subTest(failure=failure):
                self.setUp()
                self.sdk.destinations[tuple(ANGLES)] = [COORDS[0]+3.033]+COORDS[1:]
                def interrupt_on_final_observation(event, row):
                    self.emit(event, row)
                    if event == 'motion_observation' and row['pose_stable']:
                        if failure == 'fault': self.sdk.fault = 19
                        else: self.cancel.set()
                self.controller.emit = interrupt_on_final_observation
                with self.assertRaises((Cancelled, RuntimeError)):
                    self.controller.handle('run', {'steps': [MOVE, GRIP], 'confirmed': True})
                self.assertEqual(self.count('send_angles'), 1)
                self.assertEqual(self.count('set_gripper_value'), 0)
                self.assert_halted()

    def test_stationary_settling_keeps_cancel_fault_and_read_failures_immediate(self):
        for failure in ('cancel', 'fault', 'read'):
            with self.subTest(failure=failure):
                self.setUp()
                def after_first_sample(event, row):
                    self.emit(event, row)
                    if event != 'motion_observation': return
                    if failure == 'cancel': self.cancel.set()
                    elif failure == 'fault': self.sdk.fault = 19
                    else: self.sdk.responses['get_coords'].extend([None, None])
                self.controller.emit = after_first_sample
                with self.assertRaises((Cancelled, RuntimeError)): self.execute(MOVE)
                self.assertLess(self.now, 1.)
                self.assertEqual(len(self.observations()), 1)
                self.assertEqual(self.count('send_angles'), 1)
                self.assert_halted()

    def test_observations_are_journaled_and_do_not_leak_into_later_grip_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)/'motion.jsonl'
            self.controller.journal = path
            self.execute(MOVE)
            rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
            recorded = [row for row in rows if row['event'] == 'motion_observation']
            self.assertEqual(len(recorded), 5)
            self.assertEqual(recorded[-1]['settled_samples'], 5)
            self.assertEqual(recorded[-1]['angles'], ANGLES)
            self.sdk.grip_feedback = 80
            with self.assertRaisesRegex(RuntimeError, '등록 범위'): self.execute(GRIP)
            self.assertNotIn('observation', self.controller.last_result)

    def test_unknown_ack_never_reissues_target(self):
        for ack in (None, True, -1, OSError('lost acknowledgement')):
            with self.subTest(ack=ack):
                self.setUp(); self.sdk.responses['send_angles'].append(ack)
                with self.assertRaises((RuntimeError, OSError)): self.execute(MOVE)
                self.assertEqual(self.count('send_angles'), 1)
                self.assert_halted()

    def test_halt_always_attempts_clear_even_if_stop_fails_or_interrupted(self):
        for failure in (OSError('stop failed'), KeyboardInterrupt()):
            with self.subTest(failure=failure):
                self.setUp(); self.sdk.responses['stop'].append(failure)
                result = self.controller.handle('stop', {})
                self.assertEqual(self.count('stop'), 1)
                self.assertEqual(self.count('clear_queue'), 1)
                self.assertIsInstance(result['stop'], str)
                self.assertEqual(result['clear_queue'], 1)
                self.assert_halted()

    def test_halt_keeps_stationary_gripper_and_stops_only_moving_gripper(self):
        result = self.controller.halt()
        self.assertEqual(self.count('gripper_stop'), 0)
        self.assertEqual(self.count('set_gripper_value'), 0)
        self.sdk.jaw_moving = 1
        result = self.controller.halt()
        self.assertEqual(self.count('gripper_stop'), 1)
        self.assertEqual(result['gripper_moving'], 0)
        self.assertEqual(self.count('set_gripper_value'), 0)

    def test_grip_verifies_expected_range_but_does_not_claim_physical_grasp(self):
        result = self.execute(GRIP)
        self.assertEqual(result['gripper'], 52)
        self.assertEqual(result['requested'], 48)
        self.assertFalse(result['physical_grasp_verified'])
        self.assertEqual(self.writes(), ['set_gripper_value'])
        observations = [row for event, row in self.events if event == 'gripper_observation']
        self.assertEqual([row['settled_samples'] for row in observations], [1, 2, 3])
        expected = dict(requested=48, actual=52, moving=0, expect_min=48,
                        expect_max=55, elapsed_seconds=self.now, settled_samples=3,
                        arm_delta_deg=0)
        self.assertEqual({key: observations[-1][key] for key in expected}, expected)
        self.assertEqual(observations[-1]['anchor_angles'], ANGLES)
        self.assertEqual(observations[-1]['joint_delta_deg'], [0]*6)
        self.assertEqual(observations[-1]['sample_stage'], 'complete')

    def test_grip_timeout_preserves_last_observation_without_accepting_stalled_value(self):
        self.sdk.hooks['set_gripper_value'] = lambda sdk,*_: setattr(sdk, 'jaw_moving', 1)
        with self.assertRaises(TimeoutError): self.execute(GRIP)
        observations = [row for event, row in self.events if event == 'gripper_observation']
        self.assertGreater(len(observations), 3)
        self.assertTrue(all(row['actual'] == 52 and row['moving'] == 1 and
                            row['settled_samples'] == 0 for row in observations))
        self.assertLess(observations[-1]['elapsed_seconds'], 20)
        self.assertGreaterEqual(self.now, 20)
        self.assertLess(self.now, 20.4)
        self.assertEqual(self.controller.last_result['gripper_observation'], observations[-1])
        self.assertNotIn('observation', self.controller.last_result)
        self.assertEqual(self.count('set_gripper_value'), 1)
        self.assertEqual(self.count('gripper_stop'), 1)  # Existing failure cleanup only.
        self.assert_halted()

    def test_grip_observation_is_journaled_and_attached_to_range_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)/'grip.jsonl'
            self.controller.journal = path
            self.sdk.grip_feedback = 80
            with self.assertRaisesRegex(RuntimeError, '등록 범위'): self.execute(GRIP)
            rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
            observed = [row for row in rows if row['event'] == 'gripper_observation']
            incomplete = [row for row in rows if row['event'] == 'operation_incomplete'][-1]
            self.assertEqual(len(observed), 3)
            self.assertEqual(observed[-1]['actual'], 80)
            self.assertEqual(observed[-1]['settled_samples'], 3)
            self.assertEqual(incomplete['gripper_observation'], self.controller.last_grip_observation)
            self.assertNotIn('observation', incomplete)

    def test_grip_deadline_bounds_preflight_and_each_running_query(self):
        phases = {
            'preflight': ('get_reference_frame', 'get_end_type', 'get_fresh_mode',
                          'get_error_information', 'is_moving', 'is_gripper_moving',
                          'is_all_servo_enable', 'get_angles'),
            'running': ('get_error_information', 'is_moving', 'get_angles',
                        'get_gripper_value', 'is_gripper_moving'),
        }
        for phase, methods in phases.items():
            for method in methods:
                with self.subTest(phase=phase, method=method):
                    self.setUp()
                    expired_at = []
                    def expire_query(sdk, *_):
                        if not self.controller.cleanup:
                            expired_at.append(len(sdk.calls))
                            self.now += 21
                    if phase == 'preflight':
                        self.sdk.hooks[method] = expire_query
                    else:
                        def after_command(sdk, *_): sdk.hooks[method] = expire_query
                        self.sdk.hooks['set_gripper_value'] = after_command
                    with self.assertRaises(TimeoutError): self.execute(GRIP)
                    self.assertEqual(len(expired_at), 1)
                    # After the overdue query, only failure cleanup may begin.
                    self.assertEqual(self.sdk.calls[expired_at[0]][0], 'stop')
                    self.assertEqual(self.count('set_gripper_value'), int(phase == 'running'))
                    self.assert_halted()

    def test_grip_cannot_succeed_when_final_observation_emission_passes_deadline(self):
        def delay_final_observation(event, row):
            self.emit(event, row)
            if event == 'gripper_observation' and row['settled_samples'] == 3:
                self.now += 21
        self.controller.emit = delay_final_observation
        with self.assertRaises(TimeoutError): self.execute(GRIP)
        self.assertEqual(self.controller.last_result['gripper_observation']['settled_samples'], 3)
        self.assertEqual(self.count('set_gripper_value'), 1)
        self.assert_halted()

    def test_grip_observation_does_not_leak_into_next_sequence_step_failure(self):
        for next_step in (MOVE, GRIP):
            with self.subTest(kind=next_step['kind']):
                self.setUp()
                method = 'send_angles' if next_step['kind'] == 'move' else 'set_gripper_value'
                def fail_next_command(sdk, *_):
                    if self.count(method) == 2:
                        sdk.responses[method].append(None)
                self.sdk.hooks[method] = fail_next_command
                with self.assertRaisesRegex(RuntimeError, '접수 응답'):
                    self.controller.handle('run', {'steps': [MOVE, GRIP, next_step], 'confirmed': True})
                if next_step['kind'] == 'move':
                    self.assertIsNone(self.controller.last_grip_observation)
                    self.assertNotIn('gripper_observation', self.controller.last_result)
                else:
                    observation = self.controller.last_result['gripper_observation']
                    self.assertEqual(observation['phase'], 'before_command')
                    self.assertIsNone(observation['actual'])
                    self.assertEqual(observation['step_context']['index'], 3)
                self.assertNotIn('observation', self.controller.last_result)
                self.assert_halted()

    def test_grip_observation_does_not_leak_into_next_nonstep_operation_failure(self):
        self.execute(GRIP)
        self.sdk.fault = 19
        with self.assertRaisesRegex(RuntimeError, '장치 오류'):
            self.controller.handle('recover', {'confirmed': True})
        self.assertIsNone(self.controller.last_grip_observation)
        self.assertNotIn('gripper_observation', self.controller.last_result)
        self.assert_halted()

    def test_grip_fault_cancel_or_missing_read_preserves_evidence_and_prevents_next_step(self):
        for failure in ('cancel', 'fault', 'read', 'arm_motion', 'arm_delta'):
            with self.subTest(failure=failure):
                self.setUp()
                def interrupt_after_observation(event, row):
                    self.emit(event, row)
                    if event != 'gripper_observation': return
                    if failure == 'cancel': self.cancel.set()
                    elif failure == 'fault': self.sdk.fault = 19
                    elif failure == 'read': self.sdk.responses['get_gripper_value'].extend([None, None])
                    elif failure == 'arm_motion': self.sdk.arm_moving = 1
                    else: self.sdk.angles[0] += 3
                self.controller.emit = interrupt_after_observation
                with self.assertRaises((Cancelled, RuntimeError)):
                    self.controller.handle('run', {'steps': [MOVE, GRIP, MOVE], 'confirmed': True})
                observation = self.controller.last_result['gripper_observation']
                self.assertEqual(observation['actual'], 52 if failure == 'cancel' else None)
                if failure == 'arm_delta':
                    self.assertEqual(observation['joint_delta_deg'], [3, 0, 0, 0, 0, 0])
                    self.assertEqual(observation['guard_reason'], 'arm_pose_changed')
                elif failure == 'arm_motion':
                    self.assertEqual(observation['arm_moving'], 1)
                    self.assertIsNone(observation['angles'])
                self.assertNotIn('observation', self.controller.last_result)
                self.assertEqual(self.count('set_gripper_value'), 1)
                self.assertEqual(self.count('send_angles'), 1)
                self.assert_halted()

    def test_grip_outside_range_prevents_following_move(self):
        self.sdk.grip_feedback = 80
        steps = [MOVE, GRIP, dict(MOVE, label='다음 위치')]
        with self.assertRaisesRegex(RuntimeError, '등록 범위'):
            self.controller.handle('run', {'steps': steps, 'confirmed': True})
        self.assertEqual(self.count('send_angles'), 1)
        self.assertEqual(self.count('set_gripper_value'), 1)
        self.assert_halted()

    def test_grip_detects_arm_motion_and_does_not_continue(self):
        self.sdk.hooks['set_gripper_value'] = lambda sdk,*_: setattr(sdk, 'arm_moving', 1)
        with self.assertRaisesRegex(RuntimeError, '팔이 움직'): self.execute(GRIP)
        self.assert_halted()

    def test_first_offending_grip_sample_is_preserved_then_journaled_after_halt(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)/'grip.jsonl'
            self.controller.journal = path
            def shifted(sdk, *_): sdk.angles[3] -= 3.25
            self.sdk.hooks['set_gripper_value'] = shifted
            with self.assertRaisesRegex(RuntimeError, '팔 자세'):
                self.controller.handle('run', {'steps': [MOVE, GRIP, MOVE], 'confirmed': True})
            rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
            sample = self.controller.last_result['gripper_observation']
            self.assertEqual(sample['anchor_angles'], ANGLES)
            self.assertEqual(sample['angles'], ANGLES[:3]+[46.75]+ANGLES[4:])
            self.assertEqual(sample['changed_joints'], [4])
            self.assertEqual(sample['joint_delta_deg'], [0, 0, 0, -3.25, 0, 0])
            self.assertEqual(sample['arm_delta_deg'], 3.25)
            self.assertEqual(sample['sample_index'], 1)
            self.assertIsNone(sample['actual'])
            self.assertEqual(self.controller.last_result['step_context'],
                             dict(index=2, total=3, label='잡기', kind='grip'))
            events = [row['event'] for row in rows]
            self.assertLess(events.index('halt'), events.index('gripper_observation'))
            self.assertEqual([r['step_context']['index'] for r in rows if r['event']=='step_start'], [1, 2])
            self.assertEqual(self.count('send_angles'), 1)
            # No additional evidence queries between detecting drift and stopping.
            stop_at = next(i for i, (name, _) in enumerate(self.sdk.calls) if name == 'stop')
            self.assertEqual(self.sdk.calls[stop_at-1][0], 'get_angles')

    def test_failure_diagnostic_output_does_not_delay_halt_or_hide_original_error(self):
        self.sdk.hooks['set_gripper_value'] = lambda sdk, *_: sdk.angles.__setitem__(3, 53.25)
        recorded = []
        def record(event, **data):
            recorded.append(event)
            if event == 'gripper_observation':
                self.assertEqual(self.count('stop'), 1)
                self.assertEqual(self.count('clear_queue'), 1)
                raise OSError('diagnostic disk unavailable')
        self.controller.record = record
        def emit(event, data):
            if event == 'gripper_observation':
                self.fail('Failed sample must not block on protocol output before halt')
        self.controller.emit = emit
        with self.assertRaisesRegex(RuntimeError, '팔 자세'): self.execute(GRIP)
        self.assertEqual(self.controller.last_result['gripper_observation']['changed_joints'], [4])
        self.assertEqual(self.controller.last_result['diagnostic_log_error'], 'diagnostic disk unavailable')
        self.assertIn('operation_incomplete', recorded)

    def test_grip_partial_sample_keeps_new_angles_if_gripper_feedback_is_missing(self):
        def after_command(sdk, *_):
            sdk.angles[1] += .75
            sdk.responses['get_gripper_value'].extend([None, None])
        self.sdk.hooks['set_gripper_value'] = after_command
        with self.assertRaisesRegex(RuntimeError, '상태 응답'): self.execute(GRIP)
        sample = self.controller.last_result['gripper_observation']
        self.assertEqual(sample['joint_delta_deg'], [0, .75, 0, 0, 0, 0])
        self.assertEqual(sample['sample_stage'], 'gripper_value')
        self.assertIsNone(sample['actual'])
        self.assertIsNone(sample['moving'])
        self.assertEqual(sample['changed_joints'], [])

    def test_step_context_does_not_leak_into_following_nonstep_failure(self):
        self.execute(GRIP)
        self.sdk.fault = 19
        with self.assertRaisesRegex(RuntimeError, '장치 오류'):
            self.controller.handle('recover', {'confirmed': True})
        self.assertNotIn('step_context', self.controller.last_result)

    def test_early_validation_and_read_only_failures_do_not_reuse_prior_result(self):
        for op, args in (('move', {}), ('release', {}), ('unsupported', {}), ('capture', {})):
            with self.subTest(op=op):
                self.setUp()
                self.sdk.hooks['set_gripper_value'] = lambda sdk, *_: sdk.angles.__setitem__(3, 53.25)
                with self.assertRaisesRegex(RuntimeError, '팔 자세'): self.execute(GRIP)
                self.assertIn('gripper_observation', self.controller.last_result)
                writes_before = self.writes()
                with self.assertRaises((ValueError, RuntimeError)):
                    self.controller.handle(op, args)
                self.assertIsNone(self.controller.last_result)
                self.assertEqual(self.writes(), writes_before)

    def test_release_targets_exactly_joints_one_through_six_and_no_gripper(self):
        result = self.controller.handle('release', {'supported': True})
        self.assertEqual([args for name,args in self.sdk.calls if name == 'release_servo'], [(i,) for i in range(1,7)])
        self.assertTrue(self.controller.needs_hold)
        self.assertEqual(result['mode'], 'released')
        self.assertTrue(result['gripper_unchanged'])
        self.assertEqual(self.count('set_gripper_value'), 0)
        self.assertEqual(self.count('release_all_servos'), 0)

    def test_individual_joint_args_support_and_simulation_are_validated_before_io(self):
        for op in ('release_joint', 'hold_joint'):
            invalid = [dict(joint=joint, supported=True) for joint in
                       (None, True, False, 0, 7, 1.0, '1', [1])]
            invalid += [dict(joint=2, supported=supported) for supported in (None, False, 1, 'yes')]
            invalid += [dict(joint=2, supported=True, simulation=simulation) for simulation in (True, 1, 'false')]
            for args in invalid:
                with self.subTest(op=op, args=args):
                    self.setUp()
                    with self.assertRaises(ValueError): self.controller.handle(op, args)
                    self.assertEqual(self.sdk.calls, [])

    def test_release_joint_writes_only_selected_axis_and_reports_all_states(self):
        result = self.controller.handle('release_joint', {'joint': 2, 'supported': True})
        self.assertEqual(self.writes(), ['stop', 'clear_queue', 'release_servo'])
        self.assertEqual([args for name, args in self.sdk.calls if name == 'release_servo'], [(2,)])
        self.assertEqual([args for name, args in self.sdk.calls if name == 'is_servo_enable'],
                         [(axis,) for axis in range(1, 7)])
        self.assertEqual(result['joint_states'], [1, 0, 1, 1, 1, 1])
        self.assertEqual(result['mode'], 'released')
        self.assertTrue(result['needs_hold'])
        self.assertTrue(result['gripper_unchanged'])
        self.assertEqual(self.sdk.jaw, 60)
        self.assertFalse(result['support_release_verified'])

    def test_hold_joint_can_recover_blocked_state_only_when_all_axes_are_held(self):
        self.controller.needs_hold = self.controller.blocked = True
        self.sdk.joints[4] = 0
        result = self.controller.handle('hold_joint', {'joint': 4, 'supported': True})
        self.assertEqual(self.writes(), ['stop', 'clear_queue', 'focus_servo'])
        self.assertEqual([args for name, args in self.sdk.calls if name == 'focus_servo'], [(4,)])
        self.assertEqual(result['joint_states'], [1]*6)
        self.assertEqual(result['mode'], 'holding')
        self.assertFalse(result['needs_hold'])
        self.assertFalse(result['blocked'])
        self.assertTrue(result['capture_required'])
        self.assertFalse(result['support_release_verified'])
        self.assertTrue(result['gripper_unchanged'])

    def test_multiple_releases_and_partial_hold_keep_all_motion_and_capture_disabled(self):
        self.controller.handle('release_joint', {'joint': 2, 'supported': True})
        self.controller.handle('release_joint', {'joint': 4, 'supported': True})
        partial = self.controller.handle('hold_joint', {'joint': 2, 'supported': True})
        self.assertEqual(partial['joint_states'], [1, 1, 1, 0, 1, 1])
        self.assertTrue(partial['needs_hold'])
        self.assertEqual(partial['mode'], 'released')
        self.assertFalse(partial['capture_required'])
        for op, args in (('move', dict(MOVE, confirmed=True)), ('grip', dict(GRIP, confirmed=True)),
                         ('run', {'steps': [MOVE, GRIP], 'confirmed': True}), ('capture', {})):
            with self.subTest(op=op):
                with self.assertRaisesRegex(RuntimeError, '고정'):
                    self.controller.handle(op, args)
        self.assertEqual(self.count('send_angles'), 0)
        self.assertEqual(self.count('set_gripper_value'), 0)
        self.assertEqual(self.count('gripper_stop'), 0)
        completed = self.controller.handle('hold_joint', {'joint': 4, 'supported': True})
        self.assertFalse(completed['needs_hold'])
        self.assertFalse(completed['blocked'])
        self.assertEqual([args for name, args in self.sdk.calls if name == 'release_servo'], [(2,), (4,)])
        self.assertEqual([args for name, args in self.sdk.calls if name == 'focus_servo'], [(2,), (4,)])
        self.controller.ready()

    def test_individual_joint_preflight_rejects_motion_fault_and_blocked_release_without_writes(self):
        for op in ('release_joint', 'hold_joint'):
            for condition in ('fault', 'moving', 'gripper_moving', 'cancel', 'blocked'):
                if op == 'hold_joint' and condition == 'blocked': continue
                with self.subTest(op=op, condition=condition):
                    self.setUp()
                    if condition == 'fault': self.sdk.fault = 19
                    elif condition == 'moving': self.sdk.arm_moving = 1
                    elif condition == 'gripper_moving': self.sdk.jaw_moving = 1
                    elif condition == 'blocked': self.controller.blocked = True
                    else: self.cancel.set()
                    with self.assertRaises((RuntimeError, Cancelled)):
                        self.controller.handle(op, {'joint': 2, 'supported': True})
                    self.assertEqual(self.writes(), [])

    def test_individual_servo_unknown_ack_persists_support_requirement_before_any_write(self):
        for op, method in (('release_joint', 'release_servo'), ('hold_joint', 'focus_servo')):
            for failed_method in ('stop', method):
                with self.subTest(op=op, failed_method=failed_method), tempfile.TemporaryDirectory() as temporary:
                    self.setUp()
                    path = Path(temporary)/'events.jsonl'
                    self.controller.journal = path
                    before_write = []
                    def inspect_persisted_support(*_):
                        before_write.append(json.loads(path.with_suffix('.state.json').read_text(encoding='utf-8')))
                    self.sdk.hooks[failed_method] = inspect_persisted_support
                    self.sdk.responses[failed_method].append(None)
                    with self.assertRaisesRegex(RuntimeError, '접수 응답'):
                        self.controller.handle(op, {'joint': 2, 'supported': True})
                    self.assertTrue(before_write)
                    self.assertTrue(before_write[0]['needs_hold'])
                    self.assertTrue(self.controller.needs_hold)
                    restarted = TeachController(self.sdk, journal=path)
                    self.assertTrue(restarted.needs_hold)
                    self.assertTrue(restarted.blocked)
                    self.assertEqual(self.count('set_gripper_value'), 0)
                    self.assertEqual(self.count('gripper_stop'), 0)
                    self.assertEqual(self.count(method), int(failed_method == method))

    def test_partial_hold_failure_never_claims_all_axes_held_or_writes_to_gripper(self):
        for failure in ('selected_disabled', 'unknown_other', 'snapshot_mismatch', 'fault', 'gripper_moving', 'cancel'):
            with self.subTest(failure=failure):
                self.setUp()
                self.controller.needs_hold = True
                self.sdk.joints[2] = 0
                def after_focus(sdk, *_):
                    if failure == 'selected_disabled': sdk.joints[2] = 0
                    elif failure == 'unknown_other': sdk.responses['is_servo_enable'].extend([1, 1, None, None])
                    elif failure == 'snapshot_mismatch': sdk.responses['is_all_servo_enable'].append(0)
                    elif failure == 'fault': sdk.fault = 19
                    elif failure == 'gripper_moving': sdk.jaw_moving = 1
                    else: self.cancel.set()
                self.sdk.hooks['focus_servo'] = after_focus
                with self.assertRaises((RuntimeError, Cancelled)):
                    self.controller.handle('hold_joint', {'joint': 2, 'supported': True})
                self.assertTrue(self.controller.needs_hold)
                self.assertTrue(self.controller.blocked)
                self.assertEqual(self.controller.mode, 'released')
                self.assertEqual([args for name, args in self.sdk.calls if name == 'focus_servo'], [(2,)])
                self.assertEqual(self.count('release_servo'), 0)
                self.assertEqual(self.count('set_gripper_value'), 0)
                self.assertEqual(self.count('gripper_stop'), 0)

    def test_individual_release_state_survives_restart_until_last_axis_is_held(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)/'events.jsonl'
            self.controller.journal = path
            self.controller.handle('release_joint', {'joint': 2, 'supported': True})
            self.controller.handle('release_joint', {'joint': 4, 'supported': True})
            restarted = TeachController(self.sdk, journal=path, clock=lambda:self.now, sleep=self.sleep)
            self.assertTrue(restarted.needs_hold)
            partial = restarted.handle('hold_joint', {'joint': 2, 'supported': True})
            self.assertTrue(partial['needs_hold'])
            again = TeachController(self.sdk, journal=path, clock=lambda:self.now, sleep=self.sleep)
            self.assertTrue(again.needs_hold)
            with self.assertRaises(RuntimeError): again.ready()
            final = again.handle('hold_joint', {'joint': 4, 'supported': True})
            self.assertFalse(final['needs_hold'])
            self.assertFalse(final['blocked'])
            self.assertEqual(final['joint_states'], [1]*6)
            self.assertFalse(TeachController(self.sdk, journal=path).needs_hold)

    def test_partial_release_keeps_needs_hold_and_blocks_moves(self):
        self.sdk.responses['release_servo'].extend([1, None])
        with self.assertRaises(RuntimeError): self.controller.handle('release', {'supported': True})
        self.assertTrue(self.controller.needs_hold)
        self.assertEqual(self.controller.mode, 'released')
        self.assertEqual(self.count('release_servo'), 2)
        with self.assertRaises(RuntimeError): self.execute(MOVE)
        self.assertEqual(self.count('send_angles'), 0)

    def test_hold_focuses_only_six_joints_without_claiming_hand_off_stability(self):
        self.controller.needs_hold = True
        self.sdk.joints = {i: 0 for i in range(1,7)}
        result = self.controller.handle('hold', {'supported': True})
        self.assertEqual([args for name,args in self.sdk.calls if name == 'focus_servo'], [(i,) for i in range(1,7)])
        self.assertEqual(result['mode'], 'holding')
        self.assertFalse(self.controller.needs_hold)
        self.assertEqual(self.now, 0)
        self.assertEqual(self.count('get_coords'), 1)
        self.assertTrue(result['capture_required'])
        self.assertFalse(result['support_release_verified'])
        self.assertIn('별도로 자세를 저장', result['message'])
        self.assertIn('의도한 목표 자세를 유지한 채', result['message'])
        self.assertNotIn('손을 완전히 뗀 뒤', result['message'])
        self.assertEqual(self.count('send_angles'), 0)
        self.assertEqual(self.count('set_gripper_value'), 0)

    def test_failed_hold_keeps_support_required(self):
        self.controller.needs_hold = True
        self.sdk.responses['is_servo_enable'].extend([1, 0])
        with self.assertRaisesRegex(RuntimeError, '고정 응답'):
            self.controller.handle('hold', {'supported': True})
        self.assertTrue(self.controller.needs_hold)
        self.assertEqual(self.count('focus_servo'), 2)

    def test_run_start_must_match_first_taught_joint_pose(self):
        self.sdk.angles = [40]+ANGLES[1:]
        with self.assertRaisesRegex(ValueError, '첫 위치와 다릅니다'):
            self.controller.handle('run', {'steps': [MOVE, GRIP], 'confirmed': True})
        self.assertEqual(self.count('send_angles'), 0)
        self.assertEqual(self.count('set_gripper_value'), 0)

    def test_run_preserves_order_and_reports_only_execution_not_assembly_quality(self):
        result = self.controller.handle('run', {'steps': [MOVE, GRIP, WAIT], 'confirmed': True})
        self.assertEqual(result['completed_steps'], 3)
        self.assertFalse(result['physical_assembly_verified'])
        self.assertEqual(self.writes(), ['send_angles', 'set_gripper_value'])
        self.assertEqual([x['index'] for event,x in self.events if event == 'progress'], [1,2,3])

    def test_cancel_during_wait_prevents_next_move(self):
        def cancel_wait(_):
            progress = [row for event, row in self.events if event == 'progress']
            if progress and progress[-1]['index'] == 2:
                self.cancel.set()
        self.sleep_hook = cancel_wait
        with self.assertRaises(Cancelled):
            self.controller.handle('run', {'steps': [MOVE, WAIT, MOVE], 'confirmed': True})
        self.assertEqual(self.count('send_angles'), 1)
        self.assert_halted()

    def test_explicit_recovery_clears_only_kinematics_errors_after_stop(self):
        for code in (32, 33, 34):
            with self.subTest(code=code):
                self.setUp(); self.sdk.fault = code; self.controller.blocked = True
                result = self.controller.handle('recover', {'confirmed': True})
                writes = self.writes()
                self.assertEqual(writes, ['stop', 'clear_queue', 'clear_error_information'])
                self.assertEqual(result['fault'], 0)
                self.assertFalse(self.controller.blocked)
                self.assertEqual(self.count('send_angles'), 0)

    def test_recovery_refuses_other_faults_or_failed_stop_confirmation(self):
        self.sdk.fault = 19
        with self.assertRaisesRegex(RuntimeError, '해제 대상이 아닌'):
            self.controller.handle('recover', {'confirmed': True})
        self.assertEqual(self.count('clear_error_information'), 0)
        self.setUp(); self.sdk.fault = 33; self.sdk.responses['stop'].append(None)
        with self.assertRaisesRegex(RuntimeError, '정지·대기열'):
            self.controller.handle('recover', {'confirmed': True})
        self.assertEqual(self.count('clear_error_information'), 0)

    def test_zero_error_recovery_never_sends_clear_error_or_motion(self):
        self.controller.blocked = True
        result = self.controller.handle('recover', {'confirmed': True})
        self.assertEqual(result['fault'], 0)
        self.assertEqual(self.count('clear_error_information'), 0)
        self.assertEqual(self.count('send_angles'), 0)

    def test_state_journal_preserves_partial_release_across_restart(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)/'events.jsonl'
            self.controller = TeachController(self.sdk, self.cancel, journal=path,
                                              clock=lambda:self.now,sleep=self.sleep)
            self.sdk.responses['release_servo'].extend([1, None])
            with self.assertRaises(RuntimeError): self.controller.handle('release', {'supported':True})
            restarted = TeachController(FakeSdk(), journal=path)
            self.assertTrue(restarted.needs_hold)
            self.assertTrue(restarted.blocked)
            self.assertEqual(restarted.mode, 'released')
            with self.assertRaises(RuntimeError): restarted.ready()
            self.assertTrue(path.exists())


class ProtocolInput:
    def __init__(self):
        self.lines = queue.Queue()
        self.closed = False
    def __iter__(self): return self
    def __next__(self):
        value = self.lines.get()
        if value is None: raise StopIteration
        return value
    def send(self, request): self.lines.put(json.dumps(request)+'\n')
    def close(self):
        if not self.closed:
            self.closed = True
            self.lines.put(None)


class ProtocolOutput:
    def __init__(self):
        self.lock = threading.Condition()
        self.text = ''
    def write(self, text):
        with self.lock:
            self.text += text
            self.lock.notify_all()
        return len(text)
    def flush(self): pass
    def rows(self):
        with self.lock:
            return [json.loads(line) for line in self.text.splitlines() if line.strip()]
    def wait_for(self, predicate, timeout=2):
        deadline = time.monotonic()+timeout
        with self.lock:
            while True:
                rows = [json.loads(line) for line in self.text.splitlines() if line.strip()]
                match = next((row for row in rows if predicate(row)), None)
                if match is not None: return match
                remaining = deadline-time.monotonic()
                if remaining <= 0: raise AssertionError('Protocol response not received: '+self.text)
                self.lock.wait(remaining)


class ProtocolHarness:
    """In-memory stdin/stdout, with every SDK call still directed to a fake."""
    def __init__(self, controller, fake_time=None):
        self.controller = controller
        self.input, self.output, self.errors = ProtocolInput(), ProtocolOutput(), io.StringIO()
        self.exception = None
        self.patchers = [patch.object(teach_worker.sys,'stdin',self.input),
                         patch.object(teach_worker.sys,'stdout',self.output),
                         patch.object(teach_worker.sys,'stderr',self.errors)]
        if fake_time is not None: self.patchers.append(patch.object(teach_worker,'time',fake_time))
        # SIGALRM belongs to the live Pi main thread. This test runs a fake
        # controller in a test thread and performs no serial/time-bound calls.
        controller.io.call = lambda method,*args: getattr(controller.io.sdk,method)(*args)
        self.thread = threading.Thread(target=self.run, daemon=True)
    def run(self):
        try: teach_worker.serve(self.controller)
        except BaseException as exc: self.exception = exc
    def __enter__(self):
        for item in self.patchers: item.start()
        self.thread.start()
        self.output.wait_for(lambda row:row['event']=='ready')
        return self
    def __exit__(self, *unused):
        self.input.close()
        self.thread.join(2)
        for item in reversed(self.patchers): item.stop()
        if self.thread.is_alive(): raise AssertionError('Protocol worker did not exit after EOF')


class TeachProtocolTests(unittest.TestCase):
    def setUp(self):
        self.sdk = FakeSdk()
        self.controller = TeachController(self.sdk, sleep=lambda _:time.sleep(.01))

    def count(self, name): return sum(n == name for n,_ in self.sdk.calls)
    def moving_request(self): return dict(MOVE, id='move1', op='move', confirmed=True)
    def keep_moving(self):
        sent = threading.Event()
        def hook(sdk,*_):
            sdk.arm_moving = 1
            sent.set()
        self.sdk.hooks['send_angles'] = hook
        return sent

    def test_eof_without_commands_halts_and_exits_without_motion(self):
        with ProtocolHarness(self.controller) as session:
            session.input.close()
            session.thread.join(2)
            self.assertFalse(session.thread.is_alive())
            result = session.output.wait_for(lambda row:row.get('id')=='connection_closed')
            self.assertEqual(result['data']['moving'], 0)
            self.assertEqual(self.count('send_angles'), 0)
            self.assertGreaterEqual(self.count('stop'),1)
            self.assertGreaterEqual(self.count('clear_queue'),1)

    def test_eof_during_move_cancels_and_never_reports_arrival(self):
        sent = self.keep_moving()
        with ProtocolHarness(self.controller) as session:
            session.input.send(self.moving_request())
            self.assertTrue(sent.wait(2))
            session.input.close()
            session.thread.join(2)
            self.assertFalse(session.thread.is_alive())
            rows = session.output.rows()
            result = [row for row in rows if row.get('id')=='move1' and row['event'] in ('result','error')]
            self.assertEqual(len(result),1)
            self.assertEqual(result[0]['event'],'error')
            self.assertEqual(self.count('send_angles'),1)
            self.assertGreaterEqual(self.count('clear_queue'),1)

    def test_stop_during_move_cancels_but_keeps_connection_available(self):
        sent = self.keep_moving()
        with ProtocolHarness(self.controller) as session:
            session.input.send(self.moving_request())
            self.assertTrue(sent.wait(2))
            session.input.send({'id':'stop1','op':'stop'})
            error = session.output.wait_for(lambda row:row.get('id')=='move1' and row['event']=='error')
            stopped = session.output.wait_for(lambda row:row.get('id')=='stop1' and row['event']=='result')
            self.assertFalse(error['ok'])
            self.assertEqual(stopped['data']['moving'],0)
            session.input.send({'id':'state1','op':'snapshot'})
            status = session.output.wait_for(lambda row:row.get('id')=='state1' and row['event']=='result')
            self.assertEqual(status['data']['mode'],'blocked')
            self.assertTrue(session.thread.is_alive())
            self.assertEqual(self.count('send_angles'),1)

    def test_process_termination_during_command_exits_after_halt(self):
        def terminate(*_): raise Terminated('simulated process signal')
        self.sdk.hooks['send_angles'] = terminate
        with ProtocolHarness(self.controller) as session:
            session.input.send(self.moving_request())
            session.thread.join(2)
            self.assertFalse(session.thread.is_alive())
            self.assertIsInstance(session.exception,Terminated)
            self.assertEqual(self.count('send_angles'),1)
            self.assertGreaterEqual(self.count('clear_queue'),1)
            self.assertFalse(any(row.get('id')=='move1' and row['event']=='result' for row in session.output.rows()))

    def test_stop_and_disconnect_sdk_chatter_stays_off_json_stdout(self):
        self.sdk.hooks['stop'] = lambda *_:print('SDK stop chatter')
        with ProtocolHarness(self.controller) as session:
            session.input.send({'id':'stop1','op':'stop'})
            session.output.wait_for(lambda row:row.get('id')=='stop1' and row['event']=='result')
            session.input.send({'id':'bye','op':'disconnect'})
            session.output.wait_for(lambda row:row.get('id')=='bye' and row['event']=='result')
            session.thread.join(2)
            self.assertNotIn('SDK stop chatter',session.output.text)
            self.assertIn('SDK stop chatter',session.errors.getvalue())
            self.assertFalse(session.thread.is_alive())

    def test_missing_heartbeat_halts_and_exits(self):
        reads = []
        def clock():
            reads.append(1)
            return 0 if len(reads)==1 else 11
        fake_time = SimpleNamespace(monotonic=clock, time=time.time)
        with ProtocolHarness(self.controller,fake_time) as session:
            result = session.output.wait_for(lambda row:row.get('id')=='heartbeat_lost',timeout=2)
            session.thread.join(2)
            self.assertEqual(result['data']['moving'],0)
            self.assertFalse(session.thread.is_alive())
            self.assertEqual(self.count('send_angles'),0)
            self.assertGreaterEqual(self.count('clear_queue'),1)


if __name__ == '__main__':
    unittest.main()
