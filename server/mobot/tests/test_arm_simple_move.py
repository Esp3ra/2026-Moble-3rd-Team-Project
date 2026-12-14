"""Saved Cartesian moves with an injected SDK; no robot or camera acceptance."""
from collections import defaultdict, deque
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from devices.mycobot_pi.simple_move import FRAME, SimpleMover, pose, read_points, save_point


TARGET = [100., 20., 180., -50., 30., 15.]
START = [80., 20., 170., -50., 30., 15.]


class Sdk:
    """Default idle endpoint replies, with post-send overrides per method."""
    def __init__(self):
        self.calls = []
        self.responses = defaultdict(deque)
        self.target = None
        self.ack = 1
        self.frame = dict(FRAME)

    def response(self, method, default):
        self.calls.append((method, ()))
        value = self.responses[method].popleft() if self.target is not None and self.responses[method] else default
        if isinstance(value, BaseException):
            raise value
        if callable(value):
            return value()
        return value

    def get_reference_frame(self): return self.response('get_reference_frame', self.frame['reference_frame'])
    def get_end_type(self): return self.response('get_end_type', self.frame['end_type'])
    def get_fresh_mode(self): return self.response('get_fresh_mode', self.frame['fresh_mode'])
    def get_error_information(self): return self.response('get_error_information', 0)
    def get_coords(self): return self.response('get_coords', list(self.target or START))
    def is_moving(self): return self.response('is_moving', 0)
    def stop(self): return self.response('stop', 1)
    def clear_queue(self): return self.response('clear_queue', 1)

    def send_coords(self, target, speed, mode):
        self.calls.append(('send_coords', (list(target), speed, mode)))
        self.target = list(target)
        if isinstance(self.ack, BaseException):
            raise self.ack
        return self.ack


class SimpleMoveTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.
        self.sdk = Sdk()
        self.mover = SimpleMover(self.sdk, speed=5, timeout=5,
                                 clock=lambda: self.now, sleep=self.sleep)

    def sleep(self, seconds): self.now += seconds
    def count(self, name): return sum(method == name for method, _ in self.sdk.calls)

    def assert_stopped_once(self):
        self.assertEqual(self.count('send_coords'), 1)
        self.assertEqual(self.count('stop'), 1)
        self.assertEqual(self.count('clear_queue'), 1)
        self.assertTrue(self.mover.blocked)
        self.assertEqual(self.mover.last['state'], 'interrupted')

    def test_one_linear_target_and_three_observed_stopped_endpoint_samples(self):
        result = self.mover.move(TARGET)
        self.assertEqual(result['state'], 'arrived')
        self.assertEqual(result['actual'], TARGET)
        self.assertEqual(result['api_calls'], 1)
        self.assertEqual([args for name, args in self.sdk.calls if name == 'send_coords'], [(TARGET, 5, 1)])
        self.assertEqual(self.count('get_coords'), 5)  # Two start samples plus three endpoint samples.
        self.assertEqual(self.count('stop'), 0)
        self.assertEqual(self.count('clear_queue'), 0)

    def test_moving_samples_do_not_read_or_guard_intermediate_coordinates(self):
        self.sdk.responses['is_moving'].extend([1, 1, 1, 0, 0, 0])
        result = self.mover.move(TARGET)
        self.assertEqual(result['state'], 'arrived')
        sent = next(i for i, call in enumerate(self.sdk.calls) if call[0] == 'send_coords')
        after = [name for name, _ in self.sdk.calls[sent+1:]]
        self.assertEqual(after[:6], ['get_error_information', 'is_moving'] * 3)
        self.assertEqual(self.count('get_coords'), 5)
        self.assertEqual(self.count('send_coords'), 1)

    def test_one_missed_query_retries_read_without_resending_target(self):
        self.sdk.responses['is_moving'].extend([None, 1, 0, 0, 0])
        self.sdk.responses['get_coords'].extend([OSError('read lost'), TARGET])
        self.sdk.responses['get_error_information'].extend([-1, 0])
        result = self.mover.move(TARGET)
        self.assertEqual(result['state'], 'arrived')
        self.assertEqual(self.count('send_coords'), 1)
        self.assertEqual(self.count('stop'), 0)
        self.assertEqual(self.count('get_coords'), 6)

    def test_two_missed_reads_stop_without_target_reissue(self):
        self.sdk.responses['is_moving'].extend([None, -1])
        with self.assertRaisesRegex(RuntimeError, 'is_moving'):
            self.mover.move(TARGET)
        self.assert_stopped_once()

    def test_boolean_moving_does_not_mean_stopped(self):
        self.sdk.responses['is_moving'].extend([False, False])
        with self.assertRaises(RuntimeError): self.mover.move(TARGET)
        self.assert_stopped_once()

    def test_positive_fault_is_not_retried_away(self):
        self.sdk.responses['get_error_information'].extend([19, 0])
        with self.assertRaisesRegex(RuntimeError, '19'):
            self.mover.move(TARGET)
        self.assertEqual(list(self.sdk.responses['get_error_information']), [0])
        self.assert_stopped_once()

    def test_unknown_ack_or_send_exception_stops_without_reissue(self):
        for ack in (None, 0, -1, True, OSError('send failed')):
            with self.subTest(ack=ack):
                self.setUp()
                self.sdk.ack = ack
                with self.assertRaises((RuntimeError, OSError)):
                    self.mover.move(TARGET)
                self.assert_stopped_once()

    def test_timeout_outside_endpoint_stops_instead_of_correcting(self):
        self.sdk.responses['get_coords'].extend([START] * 20)
        with self.assertRaises(TimeoutError): self.mover.move(TARGET)
        self.assert_stopped_once()
        self.assertNotEqual(self.mover.last['actual'], TARGET)

    def test_timeout_during_last_coordinate_reply_cannot_complete(self):
        def delayed_target():
            self.now += 10
            return TARGET
        self.sdk.responses['get_coords'].extend([TARGET, TARGET, delayed_target])
        with self.assertRaises(TimeoutError): self.mover.move(TARGET)
        self.assert_stopped_once()

    def test_ctrl_c_after_send_stops_and_clears(self):
        self.sdk.responses['get_error_information'].append(KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt): self.mover.move(TARGET)
        self.assert_stopped_once()

    def test_queue_clear_still_attempted_when_stop_throws(self):
        self.sdk.ack = None
        self.sdk.responses['stop'].append(OSError('stop transport failure'))
        with self.assertRaises(RuntimeError): self.mover.move(TARGET)
        self.assert_stopped_once()
        self.assertIn('stop transport failure', self.mover.last['stop']['stop'])
        self.assertEqual(self.mover.last['stop']['clear_queue'], 1)

    def test_repeated_ctrl_c_during_cleanup_cannot_skip_stop_or_queue_clear(self):
        for interrupted_methods in (('stop',), ('clear_queue',), ('stop', 'clear_queue')):
            with self.subTest(interrupted_methods=interrupted_methods):
                self.setUp()
                self.sdk.responses['get_error_information'].append(KeyboardInterrupt())
                for method in interrupted_methods:
                    self.sdk.responses[method].append(KeyboardInterrupt())
                with self.assertRaises(KeyboardInterrupt): self.mover.move(TARGET)
                self.assert_stopped_once()
                self.assertEqual(self.mover.last['stop']['moving'], 0)
                for method in interrupted_methods:
                    self.assertIsInstance(self.mover.last['stop'][method], str)

    def test_ambiguous_stop_ack_remains_visible_even_if_idle_read_succeeds(self):
        self.sdk.ack = None
        self.sdk.responses['stop'].append(None)
        with self.assertRaises(RuntimeError): self.mover.move(TARGET)
        self.assert_stopped_once()
        self.assertIsInstance(self.mover.last['stop']['stop'], str)
        self.assertEqual(self.mover.last['stop']['moving'], 0)

    def test_stopped_session_rejects_further_moves_without_new_write(self):
        self.sdk.ack = None
        with self.assertRaises(RuntimeError): self.mover.move(TARGET)
        calls = list(self.sdk.calls)
        with self.assertRaises(RuntimeError): self.mover.move(TARGET)
        self.assertEqual(self.sdk.calls, calls)

    def test_frame_mismatch_rejects_before_any_target_or_settings_write(self):
        for field in FRAME:
            with self.subTest(frame=field):
                self.setUp()
                self.sdk.frame[field] = 1
                with self.assertRaises(RuntimeError): self.mover.move(TARGET)
                self.assertEqual(self.count('send_coords'), 0)
                self.assertTrue(all(name.startswith(('get_', 'is_')) for name, _ in self.sdk.calls))

    def test_snapshot_only_reads_stable_pose(self):
        self.assertEqual(self.mover.snapshot(), START)
        self.assertTrue(all(name.startswith(('get_', 'is_')) for name, _ in self.sdk.calls))

    def test_invalid_target_rejected_before_device_reads(self):
        for target in ([1, 2], [True, 0, 0, 0, 0, 0], [float('nan'), 0, 0, 0, 0, 0],
                       [float('inf'), 0, 0, 0, 0, 0], [1001, 0, 0, 0, 0, 0], [0, 0, 0, 181, 0, 0]):
            with self.subTest(target=target):
                with self.assertRaises(ValueError): self.mover.move(target)
                self.assertEqual(self.sdk.calls, [])

    def test_all_zero_is_not_a_home_command_and_never_contacts_device(self):
        with self.assertRaisesRegex(ValueError, '초기 자세 복귀'):
            self.mover.move([0, 0, 0, 0, 0, 0])
        self.assertEqual(self.sdk.calls, [])

    def test_zero_orientation_with_real_xyz_is_allowed(self):
        result = self.mover.move(TARGET[:3]+[0, 0, 0])
        self.assertEqual(result['state'], 'arrived')
        self.assertEqual(self.count('send_coords'), 1)

    def test_error33_is_reported_as_path_failure_without_retry_or_reset(self):
        self.sdk.responses['get_error_information'].append(33)
        with self.assertRaisesRegex(RuntimeError, '33: 직선 경로'):
            self.mover.move(TARGET)
        self.assert_stopped_once()
        self.assertEqual(self.count('clear_error_information'), 0)


class RetryingWireSdk:
    """SDK transport retries, distinct from application-level method calls."""
    def __init__(self):
        self.writes = []
        self.attempts = 2
        self.failure = None
        self.read_replies = deque([None, [1.] * 6])

    def _write(self, packet, *, binary=True):
        self.writes.append((packet, binary))
        if self.failure:
            raise self.failure
        return len(packet)

    def mutation(self, *args):
        for _ in range(self.attempts):
            self._write(b'target', binary=True)
        return 1

    send_angles = send_coords = set_gripper_value = mutation
    release_servo = focus_servo = stop = clear_queue = mutation
    gripper_stop = clear_error_information = mutation

    def get_angles(self):
        for _ in range(2):
            self._write(b'read', binary=False)
        return self.read_replies.popleft()


class MutationTransportTests(unittest.TestCase):
    def test_each_current_mutation_blocks_second_physical_write(self):
        for method in ('send_angles', 'send_coords', 'set_gripper_value', 'release_servo',
                       'focus_servo', 'stop', 'clear_queue', 'gripper_stop', 'clear_error_information'):
            with self.subTest(method=method):
                sdk = RetryingWireSdk()
                with self.assertRaisesRegex(RuntimeError, '중복 명령 전송.*'+method):
                    SimpleMover(sdk).call(method)
                self.assertEqual(sdk.writes, [(b'target', True)])
                self.assertNotIn('_write', sdk.__dict__)

    def test_read_transport_and_application_retries_remain_allowed(self):
        sdk = RetryingWireSdk()
        actual = SimpleMover(sdk).read('get_angles', lambda x: isinstance(x, list))
        self.assertEqual(actual, [1.] * 6)
        self.assertEqual(sdk.writes, [(b'read', False)] * 4)
        self.assertNotIn('_write', sdk.__dict__)

    def test_instance_write_restored_after_success_and_duplicate_failure(self):
        for attempts in (1, 2):
            with self.subTest(attempts=attempts):
                sdk = RetryingWireSdk()
                sdk.attempts = attempts
                original = sdk._write
                sdk._write = original
                mover = SimpleMover(sdk)
                if attempts == 1:
                    self.assertEqual(mover.call('send_angles'), 1)
                else:
                    with self.assertRaises(RuntimeError): mover.call('send_angles')
                self.assertIs(sdk.__dict__['_write'], original)

    def test_first_write_exception_is_preserved_and_class_write_restored(self):
        sdk = RetryingWireSdk()
        sdk.failure = OSError('serial write failed')
        with self.assertRaisesRegex(OSError, 'serial write failed'):
            SimpleMover(sdk).call('send_angles')
        self.assertEqual(len(sdk.writes), 1)
        self.assertNotIn('_write', sdk.__dict__)

    def test_sdk_cannot_retry_a_write_that_raised_or_swallow_guard_error(self):
        sdk = RetryingWireSdk()
        sdk.failure = OSError('first attempt uncertain')
        def catch_every_error():
            for _ in range(2):
                try: sdk._write(b'target', binary=True)
                except Exception: pass
            return 1
        sdk.send_angles = catch_every_error
        with self.assertRaisesRegex(RuntimeError, '중복 명령 전송'):
            SimpleMover(sdk).call('send_angles')
        self.assertEqual(len(sdk.writes), 1)
        self.assertNotIn('_write', sdk.__dict__)

    def test_sdk_without_transport_hook_keeps_existing_behavior(self):
        sdk = Sdk()
        self.assertEqual(SimpleMover(sdk).call('send_coords', TARGET, 5, 1), 1)
        self.assertEqual(sdk.target, TARGET)
        self.assertFalse(hasattr(sdk, '_write'))

    def test_duplicate_transport_failure_still_stops_and_clears(self):
        sdk = Sdk()
        packets = []
        original = lambda packet: packets.append(packet)
        sdk._write = original
        def resend(*args):
            sdk._write(b'move')
            sdk._write(b'move')
            return 1
        sdk.send_coords = resend
        sdk.stop = lambda: (sdk._write(b'stop'), 1)[1]
        sdk.clear_queue = lambda: (sdk._write(b'clear'), 1)[1]
        now = [0.]
        mover = SimpleMover(sdk, clock=lambda: now[0], sleep=lambda n: now.__setitem__(0, now[0]+n))
        with self.assertRaisesRegex(RuntimeError, '중복 명령 전송'): mover.move(TARGET)
        self.assertEqual(packets, [b'move', b'stop', b'clear'])
        self.assertTrue(mover.blocked)
        self.assertIs(sdk._write, original)


class SavedPointTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name)/'private'/'points.json'

    def test_missing_file_is_empty_and_does_not_create_it(self):
        self.assertEqual(read_points(self.path), {'format': 1, 'frame': FRAME, 'points': {}})
        self.assertFalse(self.path.exists())

    def test_save_roundtrip_includes_frame_units_order_and_timestamp(self):
        save_point(self.path, '픽업', TARGET)
        data = read_points(self.path)
        self.assertEqual(data['format'], 1)
        self.assertEqual(data['frame'], FRAME)
        self.assertEqual(data['points']['픽업']['coords'], TARGET)
        self.assertTrue(data['points']['픽업']['saved_at'].endswith('+00:00'))
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_duplicate_requires_explicit_replace_and_preserves_existing_file(self):
        save_point(self.path, 'pickup', TARGET)
        before = self.path.read_bytes()
        with self.assertRaises(ValueError): save_point(self.path, 'pickup', START)
        self.assertEqual(self.path.read_bytes(), before)
        save_point(self.path, 'pickup', START, replace=True)
        self.assertEqual(read_points(self.path)['points']['pickup']['coords'], START)

    def test_bad_name_or_coordinates_cannot_create_a_file(self):
        for name, coords in (('', TARGET), ('two words', TARGET), ('x', [1, 2]), ('x', [0, 0, 0, 0, False, 0])):
            with self.subTest(name=name, coords=coords):
                with self.assertRaises(ValueError): save_point(self.path, name, coords)
                self.assertFalse(self.path.exists())

    def test_wrong_frame_or_bad_stored_coords_are_rejected(self):
        self.path.parent.mkdir(parents=True)
        data = {'format': 1, 'frame': dict(FRAME, end_type=1), 'points': {}}
        self.path.write_text(json.dumps(data), encoding='utf-8')
        with self.assertRaises(ValueError): read_points(self.path)
        data.update(frame=FRAME, points={'bad': {'coords': [0, 0, 0, 0, 0, float('nan')]}})
        self.path.write_text(json.dumps(data), encoding='utf-8')
        with self.assertRaises(ValueError): read_points(self.path)

    def test_invalid_top_level_schema_and_boolean_version_or_frame_are_rejected(self):
        self.path.parent.mkdir(parents=True)
        valid = {'format': 1, 'frame': dict(FRAME), 'points': {}}
        cases = [[], None, {}, dict(valid, format=True), dict(valid, format=1.0),
                 dict(valid, frame=None), dict(valid, frame=[]), dict(valid, points=[])]
        for key in FRAME:
            cases.append(dict(valid, frame=dict(FRAME, **{key: False})))
            cases.append(dict(valid, frame=dict(FRAME, **{key: 0.0})))
        for data in cases:
            with self.subTest(data=data):
                self.path.write_text(json.dumps(data), encoding='utf-8')
                with self.assertRaises(ValueError): read_points(self.path)

    def test_malformed_point_rows_raise_clear_validation_error(self):
        self.path.parent.mkdir(parents=True)
        for point in (None, [], TARGET, 7, {}, {'coords': None}, {'coords': '1 2 3 4 5 6'}):
            with self.subTest(point=point):
                data = {'format': 1, 'frame': FRAME, 'points': {'bad': point}}
                self.path.write_text(json.dumps(data), encoding='utf-8')
                with self.assertRaises(ValueError): read_points(self.path)
if __name__ == '__main__':
    unittest.main()
