"""Gripper reply/cancellation contracts; fake SDK only, no physical acceptance."""
import unittest

from tests.test_arm_assembly import FakeSdk, fixture
from factory_v1.common import Fault
from devices.mycobot_pi.driver import MyCobotDriver, ReadUnavailable


class GripFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.t, self.calls, self.cancelled = 0., [], False
        self.sdk, self.profile = FakeSdk(), fixture()
        test = self

        class Evidence:
            def check(self, *args, **kwargs): test.calls.append('evidence')

        self.driver = MyCobotDriver({}, self.profile, Evidence(), self.sdk,
                                   clock=lambda: self.t, sleep=self.sleep)
        for name in ('set_gripper_value', 'get_error_information', 'get_gripper_value', 'is_gripper_moving', 'get_coords'):
            original = getattr(self.sdk, name)

            def record(*args, _name=name, _original=original):
                self.calls.append(_name)
                return _original(*args)

            setattr(self.sdk, name, record)

    def sleep(self, seconds): self.t += seconds

    def gate(self):
        if self.cancelled: raise RuntimeError('operator cancelled')
        return False

    def grip(self): self.driver.grip(48, [49, 53], self.gate)

    def test_three_measured_stopped_samples_and_one_target(self):
        self.grip()
        self.assertEqual(self.calls.count('set_gripper_value'), 1)
        self.assertEqual(self.calls.count('is_gripper_moving'), 3)

    def test_rejected_ack_never_queries_or_resends_grip(self):
        for invalid in (None, -1, 0, True):
            with self.subTest(ack=invalid):
                self.setUp()
                self.sdk.set_gripper_value = lambda *args: self.calls.append('set_gripper_value') or invalid
                with self.assertRaises(Fault): self.grip()
                self.assertEqual(self.calls.count('set_gripper_value'), 1)
                self.assertNotIn('get_gripper_value', self.calls)

    def test_bad_jaw_reply_fails_before_moving_query(self):
        self.sdk.get_gripper_value = lambda: None
        with self.assertRaises(Fault): self.grip()
        self.assertNotIn('is_gripper_moving', self.calls)
        self.assertEqual(self.calls.count('set_gripper_value'), 1)

    def test_positive_fault_fails_before_camera_or_grip_reads(self):
        self.sdk.get_error_information = lambda: 19 if 'set_gripper_value' in self.calls else 0
        with self.assertRaises(Fault): self.grip()
        self.assertEqual(self.calls.count('evidence'), 1)
        self.assertNotIn('get_gripper_value', self.calls)

    def test_boolean_moving_is_not_integer_stopped(self):
        self.sdk.is_gripper_moving = lambda: False
        with self.assertRaises(Fault): self.grip()
        self.assertEqual(self.calls.count('set_gripper_value'), 1)

    def test_cancel_during_final_moving_read_cannot_complete(self):
        original = self.sdk.is_gripper_moving

        def delayed():
            value = original()
            if self.calls.count('is_gripper_moving') == 3: self.cancelled = True
            return value

        self.sdk.is_gripper_moving = delayed
        with self.assertRaisesRegex(RuntimeError, 'operator cancelled'): self.grip()
        self.assertEqual(self.calls.count('set_gripper_value'), 1)

    def test_last_reply_after_deadline_cannot_complete(self):
        original = self.sdk.is_gripper_moving

        def delayed():
            value = original()
            if self.calls.count('is_gripper_moving') == 3: self.sleep(.8)
            return value

        self.sdk.is_gripper_moving = delayed
        with self.assertRaises(TimeoutError): self.grip()
        self.assertEqual(self.calls.count('set_gripper_value'), 1)

    def test_pause_resume_during_last_reply_is_not_success_or_resend(self):
        def gate(): return self.calls.count('is_gripper_moving') == 3
        with self.assertRaises(Fault): self.driver.grip(48, [49, 53], gate)
        self.assertEqual(self.calls.count('set_gripper_value'), 1)

    def test_cancel_during_preflight_camera_never_sends_target(self):
        self.driver.evidence.check = lambda *args, **kwargs: setattr(self, 'cancelled', True)
        with self.assertRaisesRegex(RuntimeError, 'operator cancelled'): self.grip()
        self.assertNotIn('set_gripper_value', self.calls)

    def test_cancel_after_fault_read_precedes_camera(self):
        original = self.sdk.get_error_information

        def delayed():
            value = original()
            if 'set_gripper_value' in self.calls: self.cancelled = True
            return value

        self.sdk.get_error_information = delayed
        with self.assertRaisesRegex(RuntimeError, 'operator cancelled'): self.grip()
        self.assertEqual(self.calls.count('evidence'), 1)
        self.assertNotIn('get_gripper_value', self.calls)

    def test_valid_position_or_angle_drift_fails_without_retry(self):
        for index in (0, 3):
            with self.subTest(axis=index):
                self.setUp()
                original = self.sdk.get_coords

                def drift():
                    pose = original()
                    if 'set_gripper_value' in self.calls: pose[index] += 2
                    return pose

                self.sdk.get_coords = drift
                with self.assertRaises(Fault): self.grip()
                self.assertEqual(self.calls.count('get_coords'), 2)
                self.assertEqual(self.calls.count('set_gripper_value'), 1)
                self.assertEqual(self.driver.last_grip['read_failures'], [])
                self.assertNotEqual(self.driver.last_grip['last_pose'], self.driver.last_grip['pose_anchor'])
                self.assertEqual(self.profile['position_tolerance_mm'], .5)

    def test_one_missing_pose_recovers_with_fresh_read_and_no_new_target(self):
        original = self.sdk.get_coords

        def missing_once():
            pose = original()
            return -1 if self.calls.count('get_coords') == 2 else pose

        self.sdk.get_coords = missing_once
        self.grip()
        self.assertEqual(self.calls.count('set_gripper_value'), 1)
        self.assertEqual(self.calls.count('get_coords'), 5)
        self.assertEqual(len(self.driver.last_grip['read_failures']), 1)
        self.assertEqual(self.driver.last_grip['state'], 'measured_stopped_grip')

    def test_repeated_missing_pose_stops_without_resend(self):
        original = self.sdk.get_coords

        def missing():
            pose = original()
            return None if 'set_gripper_value' in self.calls else pose

        self.sdk.get_coords = missing
        with self.assertRaises(ReadUnavailable): self.grip()
        self.assertEqual(self.calls.count('get_coords'), 3)
        self.assertEqual(self.calls.count('set_gripper_value'), 1)

    def test_cancel_during_pose_read_is_not_hidden_as_missing_reply(self):
        original = self.sdk.get_coords

        def delayed():
            pose = original()
            if 'set_gripper_value' in self.calls:
                self.sleep(.5)
                self.cancelled = True
            return pose

        self.sdk.get_coords = delayed
        with self.assertRaisesRegex(RuntimeError, 'operator cancelled'): self.grip()
        self.assertEqual(self.calls.count('get_coords'), 2)
        self.assertEqual(self.calls.count('set_gripper_value'), 1)
        self.assertEqual(self.driver.last_grip['read_failures'], [])

    def test_nonfinite_pose_is_invalid_not_missing(self):
        original = self.sdk.get_coords

        def invalid():
            pose = original()
            if 'set_gripper_value' in self.calls: pose[0] = float('nan')
            return pose

        self.sdk.get_coords = invalid
        with self.assertRaises(Fault): self.grip()
        self.assertEqual(self.calls.count('get_coords'), 2)
        self.assertEqual(self.driver.last_grip['read_failures'], [])


if __name__ == '__main__': unittest.main()
