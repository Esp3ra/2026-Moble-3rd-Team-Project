import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import cv2
import numpy as np

from assembly_vision.inspection import AutomaticInspector, Box, Detection
from factory_v1 import contracts
from factory_v1.common import now
from factory_v1.vision import PcVision


PARTS = (
    Detection("H1", .9, Box(164, 61, 236, 130)),
    Detection("L1", .9, Box(245, 133, 303, 218)),
    Detection("R3", .9, Box(97, 133, 155, 218)),
)
SPEC = dict(target_head_id="H1", target_arm_l_id="L1", target_arm_r_id="R3")


def draw_scene(parts=PARTS):
    frame = np.full((360, 400, 3), 52, dtype=np.uint8)
    cv2.rectangle(frame, (155, 129), (245, 246), (220, 220, 220), -1)
    cv2.rectangle(frame, (159, 246), (179, 286), (225, 225, 225), -1)
    cv2.rectangle(frame, (214, 246), (236, 292), (235, 235, 235), -1)
    for item in parts:
        item.box.crop(frame)[:] = (90, 225, 120)
    return frame


class InspectorTests(unittest.TestCase):
    def check(self, inspector, frame, preview=None):
        result = inspector.inspect_product(
            cycle_id=str(uuid4()), inspection_id=str(uuid4()), frame=frame,
            frame_id="frame", captured_at=now(), qr_read="PALLET-01", preview=preview,
        )
        contracts.vision(result)
        return result

    def test_regions_follow_the_torso_and_wrong_class_remains_in_its_observed_slot(self):
        detector = Mock(version="test")
        detector.detect.return_value = PARTS
        reference = draw_scene()
        inspector = AutomaticInspector(detector, reference)
        frame = cv2.warpAffine(reference, np.float32([[1, 0, 27], [0, 1, 5]]), (400, 360))
        detector.detect.return_value = [
            Detection(("R1" if item.code == "L1" else item.code), item.score, item.box.move(27, 5))
            for item in PARTS
        ]
        value = self.check(inspector, frame)
        self.assertEqual(value["left"]["observed_id"], "R1")
        self.assertEqual(contracts.inspect_result(value, SPEC, "PALLET-01", 3)[0], "MISMATCH")

    def test_missing_requires_matching_empty_appearance(self):
        detector = Mock(version="test")
        detector.detect.side_effect = [PARTS, (), PARTS[:1] + PARTS[2:], PARTS[:1] + PARTS[2:]]
        reference, empty = draw_scene(), draw_scene(())
        inspector = AutomaticInspector(detector, reference, empty)
        preview = Mock()
        missing = self.check(inspector, draw_scene(PARTS[:1] + PARTS[2:]), preview)
        self.assertEqual(missing["left"]["observation"], "MISSING")
        self.assertEqual([(label, is_missing) for _, label, is_missing in preview.call_args.args[1]],
                         [("H1", False), ("R3", False), ("MISSING L", True)])
        obscured = reference.copy()
        PARTS[1].box.crop(obscured)[:] = (170, 170, 170)
        self.assertEqual(self.check(inspector, obscured, preview)["left"]["observation"], "UNKNOWN")
        self.assertFalse(any(is_missing for _, _, is_missing in preview.call_args.args[1]))
        unaligned = self.check(inspector, np.zeros_like(reference))
        self.assertTrue(all(unaligned[slot]["observation"] == "UNKNOWN" for slot in ("head", "left", "right")))

    def test_empty_detection_without_reference_is_held(self):
        detector = Mock(version="test")
        detector.detect.side_effect = [PARTS, PARTS[:1] + PARTS[2:]]
        inspector = AutomaticInspector(detector, draw_scene())
        result = self.check(inspector, draw_scene(PARTS[:1] + PARTS[2:]))
        self.assertEqual(contracts.inspect_result(result, SPEC, "PALLET-01", 3)[0], "INDETERMINATE")

    def test_close_score_peaks_belong_to_the_same_torso_position(self):
        detector = Mock(version="test")
        detector.detect.return_value = PARTS
        frame = draw_scene()
        inspector = AutomaticInspector(detector, frame)
        search_radius = round(max(frame.shape[:2]) * .09)
        scores = np.zeros((2 * search_radius + 1, 2 * search_radius + 1), dtype=np.float32)
        scores[search_radius, search_radius] = 1.0
        scores[search_radius, search_radius + 2] = 0.995
        scores[search_radius, search_radius + 20] = 0.90
        with patch("assembly_vision.inspection.cv2.matchTemplate", return_value=scores):
            result = self.check(inspector, frame)
        self.assertEqual(contracts.inspect_result(result, SPEC, "PALLET-01", 3)[0], "PASS")

    def test_cam1_uses_raw_frame_for_both_qr_and_automatic_inspection(self):
        with tempfile.TemporaryDirectory() as folder:
            app = SimpleNamespace(logger=Mock(), config={
                "ORDER_DB": str(Path(folder) / "orders.sqlite3"),
                "V1_SETTINGS": dict(
                    inspection_camera="cam1", auto_inspection=True, vision_profile_approved=True, inspection_rotation=90,
                    camera_indices={"cam1": 0, "cam3": 0},
                ),
            })
            detector = Mock(version="test")
            detector.detect.return_value = PARTS
            upright = draw_scene()
            frame = cv2.rotate(upright, cv2.ROTATE_90_COUNTERCLOCKWISE)
            inspector = AutomaticInspector(detector, frame, rotation=90)
            with patch.object(AutomaticInspector, "from_directory", return_value=inspector) as load:
                vision = PcVision(app)
            load.assert_called_once_with(Path(folder) / "assembly-vision", rotation=90)
            sample = (frame, "cam1-frame", now())
            vision.frames["cam1"] = vision.frames["cam3"] = (time.monotonic(), *sample)
            self.assertTrue(vision.inspection_ready())
            raw_jpeg, stamp = vision.jpeg("cam3")

            detector.detect.return_value = PARTS
            started = time.monotonic()
            with patch.object(vision.qr, "read_now", return_value={"pallet_id": "PALLET-01"}) as read:
                result = vision.run_inspection("job", lambda preview: vision.inspect_product(
                    str(uuid4()), str(uuid4()), SPEC, "PALLET-01", sample, publish_preview=preview))
            finished = time.monotonic()
            # A viewer that first polls after inference still sees the inspected frame.
            annotated, preview_stamp = vision.jpeg("cam3")
            self.assertEqual(preview_stamp, stamp)
            raw_view = cv2.imdecode(np.frombuffer(annotated, dtype=np.uint8), cv2.IMREAD_COLOR)
            self.assertEqual(raw_view.shape, frame.shape)
            preview = cv2.rotate(raw_view, cv2.ROTATE_90_CLOCKWISE)
            for hit in PARTS:
                blue, green, red = preview[hit.box.y2-1, int(hit.box.center[0])]
                self.assertGreater(green, 185)
                self.assertGreater(red, 105)
                self.assertLess(blue, 110)
            self.assertEqual(vision.jpeg("cam1"), (raw_jpeg, stamp))
            expiry = vision.inspection_preview_until
            self.assertLessEqual(started + 5, expiry)
            self.assertLessEqual(expiry, finished + 5)
            with patch("factory_v1.vision.time.monotonic", return_value=expiry - 0.01):
                self.assertEqual(vision.jpeg("cam3"), (annotated, stamp))
            with patch("factory_v1.vision.time.monotonic", return_value=expiry):
                vision.frames["cam3"] = (expiry, *sample)
                self.assertEqual(vision.jpeg("cam3"), (raw_jpeg, stamp))
            self.assertEqual(vision.inspection_image(result["image_ref"]), raw_jpeg)
            self.assertIs(read.call_args.args[0][0], frame)
            np.testing.assert_array_equal(detector.detect.call_args.args[0], upright)
            self.assertEqual((result["frame_id"], result["captured_at"]), sample[1:])
            self.assertEqual(contracts.inspect_result(result, SPEC, "PALLET-01", 3)[0], "PASS")
            self.assertTrue(vision.inspection_image(result["image_ref"]))
