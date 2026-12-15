import math
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from runtime import CaptureWorker, DemoScene, PoseMonitor


class MonitorTests(unittest.TestCase):
    def stable(self, monitor, pose=(100, 20, 179), start=10):
        for i in range(6):
            monitor.update(pose, start + i * .07)
        return start + .35

    def test_stable_and_stale(self):
        monitor = PoseMonitor()
        now = self.stable(monitor)
        self.assertEqual(monitor.stable_pose(now), (100, 20, 179))
        with self.assertRaises(ValueError):
            monitor.stable_pose(now + .61)

    def test_duplicate_frames_do_not_establish_stability(self):
        monitor = PoseMonitor()
        for _ in range(10):
            monitor.update((1, 2, 3), 10.)
        with self.assertRaises(ValueError):
            monitor.stable_pose(10.1)

    def test_loss_clears_history(self):
        monitor = PoseMonitor()
        now = self.stable(monitor)
        monitor.update(None, now + .02)
        with self.assertRaises(RuntimeError):
            monitor.guard((100, 20, 179), now=now + .02)
        monitor.update((100, 20, 179), now + .03)
        with self.assertRaises(ValueError):
            monitor.stable_pose(now + .03)

    def test_nan_and_long_gap_reset_history(self):
        monitor = PoseMonitor()
        now = self.stable(monitor)
        monitor.update((math.nan, 0, 0), now + .01)
        with self.assertRaises(ValueError):
            monitor.stable_pose(now + .01)
        now = self.stable(monitor, start=20)
        monitor.update((100, 20, 179), now + .7)
        with self.assertRaises(ValueError):
            monitor.stable_pose(now + .7)

    def test_movement_and_guard_threshold(self):
        monitor = PoseMonitor()
        for i in range(6):
            monitor.update((100 + i, 20, 0), 10 + i * .07)
        with self.assertRaises(ValueError):
            monitor.stable_pose(10.35)
        now = self.stable(monitor, (110, 20, 0), start=20)
        with self.assertRaises(RuntimeError):
            monitor.guard((100, 20, 0), now=now)
        self.assertEqual(monitor.guard((110, 20, 0), now=now), (110, 20, 0))

    def test_wrapped_angle_stability(self):
        monitor = PoseMonitor(jitter_yaw=3)
        for i in range(6):
            monitor.update((0, 0, 179.5 if i % 2 == 0 else -179.5), 10 + i * .07)
        result = monitor.stable_pose(10.35)
        self.assertAlmostEqual(abs(result[2]), 180.)
        monitor.guard((0, 0, -180), now=10.35)

    def test_future_timestamp_rejected(self):
        monitor = PoseMonitor()
        self.stable(monitor)
        with self.assertRaises(ValueError):
            monitor.stable_pose(9.)


class NoDetector:
    is_taught = False


class DetectionCenterTests(unittest.TestCase):
    def setUp(self):
        self.worker = CaptureWorker(NoDetector())

    def observe(self, timestamp, point=(301.2345, 201.5678), shape=(640, 480)):
        detection = None if point is None else SimpleNamespace(
            center_px=point, timestamp=timestamp, score=.95, method='color')
        with self.worker._state_lock:
            self.worker._data.update(capture_ok=True, detection=detection,
                timestamp=timestamp, source='camera:1', shape=shape, pose=None,
                error='카메라와 로봇 좌표 보정이 필요합니다.')
            self.worker._record_center(detection, timestamp, shape)

    def fill(self):
        for i in range(7):
            self.observe(10 + i * .05)

    def test_subpixel_center_available_before_mapping_and_metadata_retained(self):
        self.fill()
        result = self.worker.stable_detection_center(now=10.31)
        np.testing.assert_allclose(result['center_px'], [301.2345, 201.5678], atol=1e-10)
        self.assertEqual(result['sample_count'], 7)
        self.assertEqual(result['source'], 'camera:1')
        self.assertEqual(result['shape'], [640, 480])
        self.assertIsNone(self.worker.calibration)

    def test_duplicate_frames_stale_future_and_movement_are_rejected(self):
        for i in range(10):
            self.observe(10)
        with self.assertRaises(ValueError):
            self.worker.stable_detection_center(now=10.1)
        self.fill()
        for now in (10.61, 10.29):
            with self.assertRaises(ValueError):
                self.worker.stable_detection_center(now=now)
        self.observe(10.35, (304.3, 201.5))
        with self.assertRaisesRegex(ValueError, '흔들'):
            self.worker.stable_detection_center(now=10.36)

    def test_loss_invalidate_failure_stop_and_resolution_change_clear_evidence(self):
        resets = [lambda: self.observe(10.31, None), self.worker.invalidate,
                  lambda: self.worker._publish_failure(self.worker._generation, 'camera:1', 'lost'),
                  self.worker.stop, lambda: self.observe(10.35, shape=(800, 600))]
        for reset in resets:
            with self.subTest(reset=reset):
                self.fill()
                reset()
                with self.assertRaises(ValueError):
                    self.worker.stable_detection_center(now=10.36)


class RuntimeTests(unittest.TestCase):
    def test_color_center_domain_without_box_extrapolation(self):
        from vision import Calibration, Detector
        frame = np.full((600, 800, 3), 25, np.uint8)
        cv2.rectangle(frame, (340, 210), (460, 390), (40, 180, 60), -1)
        detector = Detector(); detector.teach(frame, (335, 205, 130, 190), method='color')
        worker = CaptureWorker(detector)
        cal = Calibration().fit([[370, 270], [430, 270], [430, 330], [370, 330]],
                                [[100, 0], [112, 0], [112, 12], [100, 12]])
        worker.calibration = cal
        worker.scene.render = lambda: frame.copy()
        try:
            worker.start_demo()
            deadline = time.monotonic() + 2
            while worker.snapshot()['detection'] is None and time.monotonic() < deadline:
                time.sleep(.02)
            snap = worker.snapshot()
            self.assertIsNotNone(snap['detection'])
            self.assertTrue(any(not cal.contains(p) for p in snap['detection'].corners))
            np.testing.assert_allclose(snap['pose'], (106., 6., 0.), atol=1e-9)
            # Moving the center outside the calibrated hull still blocks mapping.
            shifted = cv2.warpAffine(frame, np.float32([[1, 0, 100], [0, 1, 0]]), (800, 600))
            worker.scene.render = lambda: shifted.copy()
            worker.invalidate()
            deadline = time.monotonic() + 2
            while worker.snapshot()['detection'] is None and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertIsNone(worker.snapshot()['pose'])
            self.assertIn('영역 밖', worker.snapshot()['error'])
        finally:
            worker.stop()

    def test_template_box_must_still_fit_calibration_hull(self):
        from vision import Calibration, Detector
        detector = Detector(); worker = CaptureWorker(detector)
        detector.teach(worker.scene.render(), worker.scene.roi)
        worker.calibration = Calibration().fit([[370, 270], [430, 270], [430, 330], [370, 330]],
                                              [[100, 0], [112, 0], [112, 12], [100, 12]])
        try:
            worker.start_demo()
            deadline = time.monotonic() + 2
            while worker.snapshot()['detection'] is None and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertIsNotNone(worker.snapshot()['detection'])
            self.assertIsNone(worker.snapshot()['pose'])
            self.assertIn('영역 밖', worker.snapshot()['error'])
        finally:
            worker.stop()

    def test_real_detector_pipeline_tracks_translation_rotation_and_loss(self):
        from vision import Calibration, Detector
        detector = Detector()
        worker = CaptureWorker(detector)
        detector.teach(worker.scene.render(), worker.scene.roi)
        calibration = Calibration()
        calibration.fit([[0, 0], [800, 0], [800, 600], [0, 600]],
                        [[100, -100], [260, -100], [260, 20], [100, 20]])
        worker.calibration = calibration

        def wait_stable():
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                try:
                    return worker.monitor.stable_pose()
                except ValueError:
                    time.sleep(.03)
            self.fail("Generated object did not produce a stable pose")

        try:
            worker.start_demo()
            original = wait_stable()
            self.assertAlmostEqual(original[0], 180, delta=.5)
            self.assertAlmostEqual(original[1], -40, delta=.5)
            worker.scene.set_pose(440, 320, 15)
            worker.invalidate()
            moved = wait_stable()
            self.assertAlmostEqual(moved[0], 188, delta=.5)
            self.assertAlmostEqual(moved[1], -36, delta=.5)
            self.assertAlmostEqual(moved[2], 15, delta=1)
            with self.assertRaises(RuntimeError):
                worker.monitor.guard(original)
            worker.scene.hide = True
            deadline = time.monotonic() + 1
            while worker.snapshot()["pose"] is not None and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertIsNone(worker.snapshot()["pose"])
            with self.assertRaises(RuntimeError):
                worker.monitor.guard(moved)
        finally:
            worker.stop()

    def test_demo_has_texture_and_pose_changes_frame(self):
        scene = DemoScene()
        a = scene.render()
        features = cv2.ORB_create(nfeatures=700, edgeThreshold=12, patchSize=15).detect(a, None)
        self.assertGreater(len(features), 80)
        self.assertEqual(a.shape, (600, 800, 3))
        self.assertEqual(scene.roi, (320, 240, 160, 120))
        scene.set_pose(480, 330, 25)
        self.assertFalse(np.array_equal(a, scene.render()))
        scene.hide = True
        hidden = scene.render()
        self.assertFalse(np.array_equal(hidden, a))

    def test_demo_worker_no_camera_open_and_stop_invalidates(self):
        worker = CaptureWorker(NoDetector())
        with patch("runtime.cv2.VideoCapture") as capture:
            worker.start_demo()
            deadline = time.monotonic() + 2
            while worker.snapshot()["frame"] is None and time.monotonic() < deadline:
                time.sleep(.02)
            snap = worker.snapshot()
            self.assertEqual(snap["source"], "demo")
            self.assertEqual(snap["shape"], (800, 600))
            self.assertIsNotNone(snap["frame"])
            self.assertIsNone(snap["pose"])
            capture.assert_not_called()
            worker.stop()
        self.assertEqual(worker.snapshot()["source"], "stopped")
        self.assertIsNone(worker.snapshot()["frame"])
        with self.assertRaises(ValueError):
            worker.monitor.stable_pose()

    def test_camera_failure_does_not_reuse_previous_pose(self):
        class BadCamera:
            def isOpened(self): return False
            def release(self): pass
        worker = CaptureWorker(NoDetector())
        with patch("runtime.cv2.VideoCapture", return_value=BadCamera()):
            worker.start_camera(0)
            time.sleep(.08)
            snap = worker.snapshot()
            self.assertEqual(snap["source"], "camera:0")
            self.assertIn("카메라", snap["error"])
            self.assertIsNone(snap["pose"])
            worker.stop()

    def test_source_switch_fences_late_camera_frame(self):
        entered, resume = threading.Event(), threading.Event()
        class SlowCamera:
            def isOpened(self): return True
            def set(self, *args): pass
            def read(self):
                entered.set()
                resume.wait(2)
                return True, np.zeros((100, 100, 3), np.uint8)
            def release(self): pass
        worker = CaptureWorker(NoDetector())
        with patch("runtime.cv2.VideoCapture", return_value=SlowCamera()):
            worker.start_camera(0)
            self.assertTrue(entered.wait(1))
            began = time.monotonic()
            worker.start_demo()
            self.assertLess(time.monotonic() - began, .8)
            resume.set()
            time.sleep(.15)
            snap = worker.snapshot()
            self.assertEqual(snap["source"], "demo")
            self.assertEqual(snap["shape"], (800, 600))
            worker.stop()


if __name__ == "__main__":
    unittest.main()
