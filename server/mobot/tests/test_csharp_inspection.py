import json
import os
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import numpy as np
from werkzeug.security import generate_password_hash

from app import create_app
from assembly_vision.csharp_inspector import CSharpInspector, InspectorError, display_to_raw, load_profile
from factory_v1 import contracts
from factory_v1.common import now, uid
from factory_v1.devices import SimDevice
from factory_v1.vision import INSPECTION_PENDING, PcVision
from orders import connect


SPEC = dict(target_head_id="H2", target_arm_l_id="L3", target_arm_r_id="R1")
REGIONS = [[0.35, 0.05, 0.65, 0.3], [0.62, 0.35, 0.95, 0.75], [0.05, 0.35, 0.38, 0.75]]


def write_profile(folder, size=(1920, 1080), regions=REGIONS, **extra):
    path = Path(folder) / "yolo-regions.json"
    path.write_text(json.dumps(dict(camera_id="CAM1", coordinate_space="RAW_NORMALIZED_LTRB",
                                    frame_size=list(size), regions=regions, **extra)), encoding="utf-8")
    return path


def install_inspector_files(folder):
    exe = Path(folder) / "bin/RobotCamera.exe"
    (exe.parent / "model").mkdir(parents=True)
    exe.write_bytes(b"stand-in")
    (exe.parent / "model/best.onnx").write_bytes(b"model-bytes")
    (exe.parent / "model/classes.txt").write_text("classes", encoding="utf-8")
    return exe


def seen(code, confidence=0.91):
    return dict(observation="SEEN", observed_id=code, confidence=confidence)


UNKNOWN = dict(observation="UNKNOWN", observed_id=None, confidence=None)


class FakeRunner:
    """Stands in for RobotCamera.exe and records the exact command line and inputs."""

    def __init__(self, observations=None, **overrides):
        self.observations = observations
        self.overrides = overrides
        self.calls = []
        self.error = None

    def __call__(self, arguments, **options):
        if self.error:
            raise self.error
        regions = json.loads(Path(arguments[2]).read_text(encoding="ascii"))
        frame_path = Path(arguments[6])
        self.calls.append(dict(arguments=arguments, options=options, regions=regions,
                               frame_exists=frame_path.is_file()))
        expected = dict(zip(("head", "left", "right"), arguments[3:6]))
        rotation = int(arguments[arguments.index("--rotate") + 1])
        observations = self.observations or {slot: seen(code) for slot, code in expected.items()}
        body = dict(verdict="PASS", frame_count=1, expected=expected, observations=observations, defects=[],
                    reasons=[], rotation=rotation, coordinate_space="RAW_NORMALIZED_LTRB",
                    frame_size=self.overrides.pop("frame_size", [1920, 1080]), detections=[[]])
        body.update({k: v for k, v in self.overrides.items() if k not in ("stdout", "stderr", "returncode")})
        stdout = self.overrides.get("stdout", json.dumps(body).encode())
        return SimpleNamespace(returncode=self.overrides.get("returncode", 0), stdout=stdout,
                               stderr=self.overrides.get("stderr", b""))


class ProfileTests(unittest.TestCase):
    def test_raw_profile_keeps_source_coordinates_and_frame_size(self):
        with tempfile.TemporaryDirectory() as folder:
            regions, size, calibration = load_profile(write_profile(folder, display_rotation=90,
                                                                    slots=["head", "left", "right"]))
        self.assertEqual(regions, REGIONS)
        self.assertEqual(size, (1920, 1080))
        self.assertTrue(calibration.startswith("yolo-regions:") and len(calibration) <= 100)

    def test_display_regions_are_converted_like_the_rotated_view(self):
        # Clockwise 90°: a region on the right of the displayed image lies near the top of the source.
        self.assertEqual(display_to_raw([0.1, 0.2, 0.3, 0.4], 90), [0.2, 0.7, 0.4, 0.9])
        for rotation in (0, 90, 180, 270):
            box = display_to_raw([0.1, 0.2, 0.3, 0.4], rotation)
            self.assertAlmostEqual((box[2] - box[0]) * (box[3] - box[1]), 0.04)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "legacy.json"
            path.write_text(json.dumps({"rotation": 90, "regions": [[0.1, 0.2, 0.3, 0.4], [0.5, 0.2, 0.7, 0.4],
                                                                     [0.1, 0.6, 0.3, 0.8]]}))
            regions, size, _ = load_profile(path)
        self.assertIsNone(size)
        np.testing.assert_allclose(regions[0], [0.2, 0.7, 0.4, 0.9])

    def test_qr_roi_overlap_and_wrong_order_are_rejected(self):
        bad = [
            {"x": 0.1, "y": 0.1, "width": 0.2, "height": 0.2},  # QR ROI style
            dict(camera_id="CAM1", coordinate_space="RAW_NORMALIZED_LTRB", frame_size=[1920, 1080],
                 regions=[[0, 0, 0.5, 0.5], [0.4, 0.4, 0.9, 0.9], [0.9, 0.9, 1, 1]]),
            dict(camera_id="CAM1", coordinate_space="RAW_NORMALIZED_LTRB", frame_size=[1920, 1080],
                 regions=REGIONS, slots=["left", "head", "right"]),
            dict(camera_id="CAM1", coordinate_space="RAW_NORMALIZED_LTRB", frame_size=[1920, 1080],
                 regions=REGIONS, rotation=90),
            dict(camera_id="CAM2", coordinate_space="RAW_NORMALIZED_LTRB", frame_size=[1920, 1080], regions=REGIONS),
        ]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "profile.json"
            for data in bad:
                path.write_text(json.dumps(data))
                with self.subTest(data=data), self.assertRaises(ValueError):
                    load_profile(path)


class InspectorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.exe = install_inspector_files(self.folder)
        write_profile(self.folder)
        self.frame = np.zeros((1080, 1920, 3), dtype=np.uint8)

    def make(self, runner, rotation=90):
        return CSharpInspector(self.exe, self.folder / "yolo-regions.json", rotation, 15, runner=runner)

    def inspect(self, inspector, spec=SPEC):
        result = inspector.inspect_product(cycle_id=str(uuid4()), inspection_id=str(uuid4()), frame=self.frame,
                                           frame_id="cam1-frame", captured_at=now(), qr_read="PALLET-01", spec=spec)
        contracts.vision(result)
        return result

    def test_command_line_uses_source_regions_order_codes_and_rotation(self):
        runner = FakeRunner()
        result = self.inspect(self.make(runner))
        call = runner.calls[0]
        self.assertEqual(call["arguments"][1], "--inspect-images")
        self.assertEqual(call["arguments"][3:6], ["H2", "L3", "R1"])
        self.assertEqual(call["arguments"][-2:], ["--rotate", "90"])
        self.assertEqual(call["regions"], REGIONS)
        self.assertTrue(call["frame_exists"])
        self.assertEqual(call["options"]["timeout"], 15.0)
        self.assertEqual(call["options"]["cwd"], str(self.exe.parent))
        self.assertEqual((result["frame_id"], result["qr_read"]), ("cam1-frame", "PALLET-01"))
        self.assertTrue(result["model_version"].startswith("onnx-sha256:"))
        self.assertEqual(contracts.inspect_result(result, SPEC, "PALLET-01", 3)[0], "PASS")

    def test_observed_label_is_not_replaced_by_the_order(self):
        runner = FakeRunner({"head": seen("H2"), "left": seen("R1", 0.88), "right": seen("R1")})
        result = self.inspect(self.make(runner))
        self.assertEqual(result["left"], seen("R1", 0.88))
        verdict, reasons, destination = contracts.inspect_result(result, SPEC, "PALLET-01", 3)
        self.assertEqual((verdict, reasons, destination), ("MISMATCH", ["WRONG_PART"], None))

    def test_single_frame_cannot_confirm_missing_and_unknown_is_held(self):
        held = self.inspect(self.make(FakeRunner({"head": seen("H2"), "left": UNKNOWN, "right": seen("R1")})))
        self.assertEqual(contracts.inspect_result(held, SPEC, "PALLET-01", 3)[0], "INDETERMINATE")
        missing = {"head": seen("H2"), "left": dict(observation="MISSING", observed_id=None, confidence=None),
                   "right": seen("R1")}
        with self.assertRaises(InspectorError):
            self.inspect(self.make(FakeRunner(missing)))

    def test_invalid_process_results_never_become_observations(self):
        cases = {
            "timeout": FakeRunner(),
            "launch": FakeRunner(),
            "exit": FakeRunner(returncode=1, stderr="model missing".encode()),
            "json": FakeRunner(stdout=b"ONNX OK"),
            "order": FakeRunner(expected={"head": "H1", "left": "L3", "right": "R1"}),
            "frames": FakeRunner(frame_count=3),
            "size": FakeRunner(frame_size=[1280, 720]),
            "rotation": FakeRunner(rotation=0),
            "label": FakeRunner({"head": seen("X9"), "left": seen("L3"), "right": seen("R1")}),
            "confidence": FakeRunner({"head": seen("H2", 1.4), "left": seen("L3"), "right": seen("R1")}),
            "unknown-label": FakeRunner({"head": dict(observation="UNKNOWN", observed_id="H2", confidence=0.3),
                                         "left": seen("L3"), "right": seen("R1")}),
            "slots": FakeRunner({"head": seen("H2"), "left": seen("L3")}),
        }
        cases["timeout"].error = subprocess.TimeoutExpired("RobotCamera.exe", 15)
        cases["launch"].error = FileNotFoundError("RobotCamera.exe")
        for name, runner in cases.items():
            with self.subTest(name), self.assertRaises(InspectorError):
                self.inspect(self.make(runner))

    def test_readiness_requires_files_profile_and_matching_frame(self):
        inspector = self.make(FakeRunner())
        self.assertTrue(inspector.accepts_frame(self.frame))
        self.assertFalse(inspector.accepts_frame(np.zeros((720, 1280, 3), dtype=np.uint8)))
        (self.folder / "yolo-regions.json").write_text("{}")
        self.assertFalse(inspector.accepts_frame(self.frame))
        write_profile(self.folder)
        (self.exe.parent / "model/best.onnx").unlink()
        self.assertFalse(inspector.accepts_frame(self.frame))
        with self.assertRaises(InspectorError):
            self.inspect(inspector)

    def test_preview_uses_the_same_regions_and_frame_as_the_csharp_job(self):
        runner = FakeRunner()
        inspector = self.make(runner)
        preview = Mock()
        result = inspector.inspect_product(
            cycle_id=str(uuid4()), inspection_id=str(uuid4()), frame=self.frame,
            frame_id="cam1-frame", captured_at=now(), qr_read="PALLET-01", spec=SPEC, preview=preview,
        )
        self.assertIs(preview.call_args.args[0], self.frame)
        self.assertEqual(preview.call_args.args[1], runner.calls[0]["regions"])
        self.assertEqual(result["left"]["observed_id"], "L3")
        contracts.vision(result)

    def test_concurrent_runs_are_refused(self):
        runner = FakeRunner()
        inspector = self.make(runner)
        inspector.lock = Mock(acquire=Mock(return_value=False))
        with self.assertRaises(InspectorError):
            self.inspect(inspector)
        self.assertEqual(runner.calls, [])

    def test_vision_uses_the_same_raw_frame_for_qr_inspection_and_archive(self):
        with tempfile.TemporaryDirectory() as folder:
            app = SimpleNamespace(logger=Mock(), config={
                "ORDER_DB": str(Path(folder) / "orders.sqlite3"),
                "V1_SETTINGS": dict(inspection_camera="cam1", auto_inspection=True, vision_profile_approved=True,
                                    inspection_rotation=90, inspection_engine="CSHARP",
                                    csharp_inspector=dict(executable=str(self.exe), timeout_seconds=12)),
            })
            (Path(folder) / "assembly-vision").mkdir()
            write_profile(Path(folder) / "assembly-vision")
            vision = PcVision(app)
            self.addCleanup(vision.close)
            self.assertIsInstance(vision.auto_inspector, CSharpInspector)
            self.assertEqual((vision.auto_inspector.rotation, vision.auto_inspector.timeout), (90, 12.0))
            runner = vision.auto_inspector.runner = FakeRunner()
            sample = (self.frame, "cam1-frame", now())
            vision.frames["cam1"] = (time.monotonic(), *sample)
            self.assertTrue(vision.inspection_ready())
            with patch.object(vision.qr, "read_now", return_value={"pallet_id": "PALLET-01"}) as read:
                result = vision.inspect_product(str(uuid4()), str(uuid4()), SPEC, "PALLET-01", sample)
            self.assertIs(read.call_args.args[0][0], self.frame)
            self.assertEqual(runner.calls[0]["arguments"][3:6], ["H2", "L3", "R1"])
            self.assertEqual((result["frame_id"], result["captured_at"]), sample[1:])
            self.assertTrue(vision.inspection_image(result["image_ref"]))

    def test_python_engine_remains_the_default(self):
        with tempfile.TemporaryDirectory() as folder:
            app = SimpleNamespace(logger=Mock(), config={
                "ORDER_DB": str(Path(folder) / "orders.sqlite3"),
                "V1_SETTINGS": dict(inspection_camera="cam1", auto_inspection=True, vision_profile_approved=True),
            })
            with patch("assembly_vision.inspection.AutomaticInspector.from_directory", return_value="python") as load:
                vision = PcVision(app)
            self.assertEqual(vision.auto_inspector, "python")
            self.assertIsNone(vision.inspection_worker)
            load.assert_called_once()
            self.assertEqual(vision.run_inspection("job", lambda preview: "inline"), "inline")


class BackgroundTaskTests(unittest.TestCase):
    def make(self):
        with tempfile.TemporaryDirectory() as folder:
            app = SimpleNamespace(logger=Mock(), config={"ORDER_DB": str(Path(folder) / "o.sqlite3"), "V1_SETTINGS": {}})
            vision = PcVision(app, simulation=True)
        vision.inspection_worker = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(vision.close)
        return vision

    def test_result_belongs_to_one_job_and_is_collected_once(self):
        vision = self.make()
        self.assertIs(vision.run_inspection("job-1", lambda preview: {"value": 1}), INSPECTION_PENDING)
        deadline = time.monotonic() + 5
        while (result := vision.run_inspection("job-1", lambda preview: {"value": 2})) is INSPECTION_PENDING:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        self.assertEqual(result, {"value": 1})
        # A different job never receives the earlier job's observation.
        self.assertIs(vision.run_inspection("job-2", lambda preview: {"value": 3}), INSPECTION_PENDING)

    def test_discard_removes_boxes_and_an_old_worker_cannot_restore_them(self):
        vision = self.make()
        before, release = Event(), Event()
        ready = np.zeros((480, 640, 3), dtype=np.uint8)

        def work(preview):
            preview(ready, REGIONS, None, "preview")
            before.set()
            release.wait(3)
            preview(ready, REGIONS, None, "stale")

        self.assertIs(vision.run_inspection("old-job", work), INSPECTION_PENDING)
        future = vision.inspection_task[1]
        try:
            self.assertTrue(before.wait(3))
            self.assertEqual(vision.jpeg("cam3")[1], "preview")
            vision.discard_inspection()
            self.assertNotEqual(vision.jpeg("cam3")[1], "preview")
        finally:
            release.set()
        future.result(timeout=3)
        self.assertNotEqual(vision.jpeg("cam3")[1], "stale")

    def test_discarded_result_releases_its_archived_frame(self):
        vision = self.make()
        vision.images["img"] = b"jpeg"
        vision.run_inspection("job-1", lambda preview: {"image_ref": "img"})
        time.sleep(0.2)
        vision.discard_inspection()
        time.sleep(0.1)
        self.assertIsNone(vision.inspection_image("img"))


class CameraAliasTests(unittest.TestCase):
    def test_cam3_alias_of_cam1_reuses_the_same_jpeg(self):
        with tempfile.TemporaryDirectory() as folder:
            app = SimpleNamespace(logger=Mock(), config={"ORDER_DB": str(Path(folder) / "o.sqlite3"), "V1_SETTINGS": {}})
            vision = PcVision(app)
        self.addCleanup(vision.close)
        sample = (time.monotonic(), np.zeros((1080, 1920, 3), dtype=np.uint8), "frame-1", now())
        vision.frames["cam1"] = vision.frames["cam3"] = sample
        self.assertTrue(vision.ready()["cam3"])
        with patch("factory_v1.vision.cv2.imencode", wraps=__import__("cv2").imencode) as encode:
            first, second = vision.jpeg("cam1"), vision.jpeg("cam3")
        self.assertEqual(encode.call_count, 1)
        self.assertIs(first[0], second[0])


class EngineFlowTests(unittest.TestCase):
    """Isolated DB and device doubles: the real engine entry point with the background C# path."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.path = self.folder / "test.sqlite3"
        with patch.dict(os.environ, {"MOBOT_DB": str(self.path), "MOBOT_V1_MODE": "SIMULATION"}):
            self.app = create_app()
        self.app.config.update(V1_BACKGROUND=False)
        self.engine = self.app.extensions["factory_v1"]
        self.addCleanup(self.engine.close)
        self.now = 100.
        self.engine.clock = lambda: self.now
        self.engine.clients = {device: SimDevice(device, clock=lambda: self.now) for device in ("LINE", "ARM", "AGV")}
        with closing(connect(self.path)) as db, db:
            db.execute("INSERT INTO ACCOUNTS(role_id,login_id,name,password_hash) VALUES(2,'admin','관리자',?)",
                       (generate_password_hash("test"),))
        self.client = self.app.test_client()
        token = self.client.post("/api/v1/auth/login", json={"login_id": "admin", "password": "test"}).json["token"]
        self.auth = {"Authorization": "Bearer " + token}
        exe = install_inspector_files(self.folder)
        write_profile(self.folder)
        self.runner = FakeRunner()
        self.inspector = CSharpInspector(exe, self.folder / "yolo-regions.json", 90, 15, runner=self.runner)
        vision = self.engine.vision
        vision.inspection_worker = ThreadPoolExecutor(max_workers=1)
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        self.gate = None
        self.inspection_started = Event()

        def inspect(data):
            if self.gate is not None:
                self.inspection_started.set()
                self.gate.wait()
            result = self.inspector.inspect_product(
                cycle_id=data["cycle_id"], inspection_id=data["inspection_id"], frame=frame,
                frame_id=data["frame_id"], captured_at=data["captured_at"], qr_read=data["qr_read"],
                spec=self.spec)
            data.update({key: result[key] for key in ("model_version", "calibration_id", "head", "left", "right")})

        vision.inspection_override = inspect
        self.engine.tick()

    def run_cycle(self, head="H2", left="L3", right="R1", ticks=400):
        self.spec = dict(target_head_id=head, target_arm_l_id=left, target_arm_r_id=right)
        order = dict(request_id=uid(), company="시험", phone="010-0000-0000", address="경기도 광주시",
                     spec=self.spec, payment_method="card")
        created = self.client.post("/api/v1/orders", json=order).json
        self.client.post(f"/api/v1/orders/{created['order_id']}/accept", json={"request_id": uid()}, headers=self.auth)
        started = self.client.post("/api/v1/plant/actions", json={"request_id": uid(), "action": "START"}, headers=self.auth)
        self.assertEqual(started.status_code, 202, started.json)
        for _ in range(ticks):
            self.step()
            if self.gate is not None and self.inspection_started.is_set():
                break
            with closing(connect(self.path)) as db:
                if db.execute("SELECT 1 FROM V1_INSPECTIONS WHERE body IS NOT NULL").fetchone() and \
                        db.execute("SELECT 1 FROM V1_COMMANDS WHERE action='MOVE_TO_PICKUP'").fetchone():
                    break

    def rows(self):
        with closing(connect(self.path)) as db:
            inspection = db.execute("SELECT * FROM V1_INSPECTIONS").fetchone()
            pickup = db.execute("SELECT count(*) FROM V1_COMMANDS WHERE action='MOVE_TO_PICKUP'").fetchone()[0]
            plant = db.execute("SELECT state FROM V1_PLANT").fetchone()[0]
        return inspection, pickup, plant

    def test_saved_pass_with_photo_is_required_before_ir2_transfer(self):
        self.run_cycle()
        inspection, pickup, _ = self.rows()
        body, vision = json.loads(inspection["body"]), json.loads(inspection["vision"])
        self.assertEqual(body["verdict"], "PASS")
        self.assertEqual(vision["calibration_id"], self.inspector.profile()[2])
        self.assertEqual(vision["left"]["observed_id"], "L3")
        self.assertEqual((vision["cycle_id"], vision["inspection_id"]), (inspection["cycle_id"], inspection["inspection_id"]))
        self.assertIsNotNone(inspection["image"])
        self.assertEqual(pickup, 1)
        image = self.client.get(f"/api/v1/inspections/{inspection['inspection_id']}/image", headers=self.auth)
        self.assertEqual(image.status_code, 200)

    def test_mismatch_is_saved_and_the_belt_stays_stopped(self):
        self.runner.observations = {"head": seen("H2"), "left": seen("L1"), "right": seen("R1")}
        self.run_cycle(ticks=200)
        inspection, pickup, _ = self.rows()
        body = json.loads(inspection["body"])
        self.assertEqual((body["verdict"], body["dispatch_station"]), ("MISMATCH", None))
        self.assertEqual(pickup, 0)

    def test_inspector_timeout_holds_without_inspection_result_or_transfer(self):
        self.runner.error = subprocess.TimeoutExpired("RobotCamera.exe", 15)
        self.run_cycle(ticks=200)
        inspection, pickup, plant = self.rows()
        self.assertIsNone(inspection["body"])
        self.assertEqual(pickup, 0)
        self.assertEqual(plant, "RECOVERY_REQUIRED")

    def test_control_ticks_continue_while_the_inspector_runs(self):
        self.gate = Event()
        self.addCleanup(self.gate.set)
        self.spec = SPEC

        def check_control_progress():
            self.run_cycle(ticks=120)
            self.assertTrue(self.inspection_started.is_set())
            inspection, pickup, plant = self.rows()
            self.assertIsNone(inspection["body"])
            self.assertEqual((pickup, plant), (0, "RUNNING"))
            for _ in range(20):
                self.now += .25
                self.engine.tick()
            self.assertFalse(self.gate.is_set())
            self.assertIsNone(self.rows()[0]["body"])

        # The gate stays closed until control ticks finish. The timeout detects a
        # deadlock; it is not a CPU/disk speed assertion or an automatic release.
        with ThreadPoolExecutor(max_workers=1) as control:
            try:
                control.submit(check_control_progress).result(timeout=30)
            except TimeoutError:
                self.fail("Control ticks waited for the blocked inspection worker")
            finally:
                self.gate.set()
        self.run_cycle_more()
        inspection, pickup, _ = self.rows()
        self.assertEqual(json.loads(inspection["body"])["verdict"], "PASS")
        self.assertEqual(pickup, 1)

    def step(self):
        self.now += .25
        self.engine.tick()
        task = self.engine.vision.inspection_task
        if task is not None and (self.gate is None or self.gate.is_set()):
            wait([task[1]])  # explicit completion of the unblocked worker, no timing assumption

    def run_cycle_more(self, ticks=200):
        for _ in range(ticks):
            self.step()
            with closing(connect(self.path)) as db:
                if db.execute("SELECT 1 FROM V1_COMMANDS WHERE action='MOVE_TO_PICKUP'").fetchone():
                    return


class FakeMonotonic:
    """Controls the frame clock used by the engine and vision; everything else uses the real time module."""

    def __init__(self):
        self.value = 1000.0

    def monotonic(self):
        return self.value

    def __getattr__(self, name):
        return getattr(time, name)


class GatedInspector:
    """CAM1 inspector double. Each call can be held open, so work started before a pause finishes late."""

    def __init__(self):
        self.calls = []
        self.hold = True
        self.retry_preview_when_released = False

    def accepts_frame(self, frame):
        return frame is not None

    def inspect_product(self, *, cycle_id, inspection_id, frame, frame_id, captured_at, qr_read, spec, preview=None):
        call = SimpleNamespace(frame_id=frame_id, inspection_id=inspection_id, started=Event(), release=Event(),
                               preview_retried=Event(), finish=Event(), finished=Event(), image_ref=uuid4().hex)
        if not self.hold:
            call.release.set()
        self.calls.append(call)
        if preview is not None:
            preview(frame, REGIONS)
        call.started.set()
        call.release.wait()
        if preview is not None and self.retry_preview_when_released:
            preview(frame, REGIONS)
            call.preview_retried.set()
            call.finish.wait()
        observations = {slot: seen(spec[key]) for slot, key in
                        zip(("head", "left", "right"), ("target_head_id", "target_arm_l_id", "target_arm_r_id"))}
        call.finished.set()
        return dict(cycle_id=cycle_id, inspection_id=inspection_id, frame_id=frame_id, captured_at=captured_at,
                    image_ref=call.image_ref, qr_read=qr_read, model_version="test-model",
                    calibration_id="test-regions", **observations)


class PauseResumeInspectionTests(unittest.TestCase):
    """Real PAUSE/RESUME API and the HARDWARE frame path, with device, inspector, DB and clock doubles."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "test.sqlite3"
        with patch.dict(os.environ, {"MOBOT_DB": str(self.path), "MOBOT_V1_MODE": "SIMULATION"}):
            self.app = create_app()
        self.app.config.update(V1_BACKGROUND=False)
        self.engine = self.app.extensions["factory_v1"]
        self.addCleanup(self.engine.close)
        self.now = 100.
        self.engine.clock = lambda: self.now
        self.engine.clients = {device: SimDevice(device, clock=lambda: self.now) for device in ("LINE", "ARM", "AGV")}
        with closing(connect(self.path)) as db, db:
            db.execute("INSERT INTO ACCOUNTS(role_id,login_id,name,password_hash) VALUES(2,'admin','관리자',?)",
                       (generate_password_hash("test"),))
        self.client = self.app.test_client()
        token = self.client.post("/api/v1/auth/login", json={"login_id": "admin", "password": "test"}).json["token"]
        self.auth = {"Authorization": "Bearer " + token}
        self.clock = FakeMonotonic()
        for target in ("factory_v1.engine.time", "factory_v1.vision.time"):
            patcher = patch(target, self.clock)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.inspector = GatedInspector()
        self.addCleanup(lambda: [call.release.set() for call in self.inspector.calls])
        vision = self.engine.vision
        vision.inspection_worker = ThreadPoolExecutor(max_workers=1)
        vision.qr.read_now = lambda sample: {"pallet_id": None}
        self.released = []
        original_release = vision.release_image
        vision.release_image = lambda ref: (self.released.append(ref), original_release(ref))
        # The simulated cycle reaches the inspection; from the INSPECT job on, the HARDWARE frame path is used.
        original_start = self.engine.start_inspection

        def start_inspection(db, cycle, command_id):
            original_start(db, cycle, command_id)
            self.app.config["V1_MODE"] = "HARDWARE"
            vision.simulation = False
            vision.config.update(inspection_camera="cam1", auto_inspection=True, vision_profile_approved=True)
            vision.inspection_engine = "CSHARP"
            vision.auto_inspector = self.inspector

        self.engine.start_inspection = start_inspection
        self.engine.tick()

    def tick(self, n=1):
        for _ in range(n):
            self.now += .25
            self.engine.tick()

    def frame(self, frame_id):
        self.clock.value += 0.1
        sample = (self.clock.value, np.zeros((1080, 1920, 3), dtype=np.uint8), frame_id, now())
        self.engine.vision.frames["cam1"] = self.engine.vision.frames["cam3"] = sample

    def action(self, name):
        response = self.client.post("/api/v1/plant/actions", json={"request_id": uid(), "action": name}, headers=self.auth)
        self.assertEqual(response.status_code, 202, response.json)

    def plant_state(self):
        return self.client.get("/api/v1/plant", headers=self.auth).json["state"]

    def tick_until_state(self, state):
        for _ in range(40):
            if self.plant_state() == state:
                return
            self.tick()
        self.fail(f"plant did not reach {state}")

    def db(self):
        with closing(connect(self.path)) as db:
            inspections = db.execute("SELECT * FROM V1_INSPECTIONS").fetchall()
            pickups = db.execute("SELECT count(*) FROM V1_COMMANDS WHERE action='MOVE_TO_PICKUP'").fetchone()[0]
            job = db.execute("SELECT * FROM V1_VISION_JOBS WHERE action='INSPECT' ORDER BY rowid DESC").fetchone()
        return inspections, pickups, job

    def start_inspection_before_pause(self):
        order = dict(request_id=uid(), company="시험", phone="010-0000-0000", address="경기도 광주시",
                     spec=SPEC, payment_method="card")
        created = self.client.post("/api/v1/orders", json=order).json
        self.client.post(f"/api/v1/orders/{created['order_id']}/accept", json={"request_id": uid()}, headers=self.auth)
        self.action("START")
        for _ in range(200):
            self.tick()
            if self.app.config["V1_MODE"] == "HARDWARE":
                break
        self.assertEqual(self.app.config["V1_MODE"], "HARDWARE")
        self.tick()  # this controller records the INSPECT job's frame baseline
        self.frame("BEFORE_PAUSE")
        self.tick()  # the worker starts on BEFORE_PAUSE and stays blocked
        self.assertEqual(len(self.inspector.calls), 1)
        self.inspector.calls[0].started.wait()
        inspections, pickups, job = self.db()
        self.assertEqual((len(inspections), inspections[0]["body"], pickups, job["state"]), (1, None, 0, "PENDING"))
        return inspections[0]["inspection_id"], self.inspector.calls[0]

    def assert_no_verdict_or_transfer(self):
        inspections, pickups, job = self.db()
        self.assertEqual(len(inspections), 1)
        self.assertIsNone(inspections[0]["body"])
        self.assertIsNone(inspections[0]["image"])
        self.assertEqual(pickups, 0)
        self.assertEqual(job["state"], "PENDING")

    def finish_after_resume(self, inspection_id, before):
        self.inspector.hold = False
        self.frame("AFTER_RESUME")
        self.tick()  # starts the new attempt (a stale task is replaced, never collected)
        current = self.inspector.calls[-1]
        self.assertEqual(current.frame_id, "AFTER_RESUME")
        current.finished.wait()
        wait([self.engine.vision.inspection_task[1]])
        self.tick()  # collects and records the new attempt
        inspections, pickups, job = self.db()
        self.assertEqual(len(inspections), 1)
        row = inspections[0]
        body, vision = json.loads(row["body"]), json.loads(row["vision"])
        self.assertEqual((row["inspection_id"], body["verdict"], body["frame_id"]), (inspection_id, "PASS", "AFTER_RESUME"))
        self.assertEqual((vision["inspection_id"], vision["image_ref"]), (inspection_id, current.image_ref))
        self.assertIsNotNone(row["image"])
        self.assertEqual((pickups, job["state"]), (1, "DONE"))
        # Repeated ticks and a duplicate completion neither store again nor transfer again.
        self.tick(10)
        stale = self.engine.internal_event(row["cycle_id"], "INSPECTION_CAPTURED", vision)
        self.engine.record(stale)
        inspections, pickups, _ = self.db()
        self.assertEqual((len(inspections), json.loads(inspections[0]["body"])["frame_id"], pickups), (1, "AFTER_RESUME", 1))
        self.assertNotIn(before.image_ref, self.engine.vision.images)

    def test_resume_requires_a_frame_captured_after_resuming(self):
        inspection_id, before = self.start_inspection_before_pause()
        self.action("PAUSE")
        self.tick_until_state("PAUSED")  # control ticks keep running while the worker is blocked
        self.action("RESUME")
        self.tick_until_state("RUNNING")
        # BEFORE_PAUSE is still younger than two seconds, but no frame arrived after resuming.
        self.clock.value += 0.5
        self.tick(5)
        self.assertEqual(len(self.inspector.calls), 1)
        self.assert_no_verdict_or_transfer()
        # The discarded attempt finishes late: its result and photo are dropped.
        before.release.set()
        before.finished.wait()
        self.tick(5)
        self.assert_no_verdict_or_transfer()
        self.assertIn(before.image_ref, self.released)
        self.finish_after_resume(inspection_id, before)

    def test_pause_and_resume_clear_cam3_boxes_before_the_next_vision_tick(self):
        vision = self.engine.vision
        vision.config["camera_indices"] = {"cam1": 0, "cam3": 0}
        self.inspector.retry_preview_when_released = True
        inspection_id, before = self.start_inspection_before_pause()
        self.addCleanup(before.finish.set)

        def jpeg(camera):
            response = self.client.get(f"/api/v1/cameras/{camera}/frame", headers=self.auth)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content_type, "image/jpeg")
            return response.data, response.headers["X-Captured-At"]

        raw, captured = jpeg("CAM1")
        shown, shown_at = jpeg("CAM3")
        self.assertNotEqual(shown, raw)
        self.assertEqual(shown_at, captured)

        # Neither PAUSE nor RESUME gets help from the background vision tick.
        with patch.object(self.engine, "run_vision_jobs"):
            self.action("PAUSE")
            self.assertTrue(jpeg("CAM3") == (raw, captured), "CAM3 kept an overlay after PAUSE was accepted")
            self.tick_until_state("PAUSED")
            self.action("RESUME")
            self.tick_until_state("RUNNING")
            self.assertTrue(jpeg("CAM3") == (raw, captured), "CAM3 kept an overlay before a new frame arrived")
            before.release.set()
            self.assertTrue(before.preview_retried.wait(3))
            # The old worker remains blocked here, so its finally block cannot conceal stale publication.
            self.assertTrue(jpeg("CAM3") == (raw, captured), "The previous worker republished an invalidated overlay")
            before.finish.set()
            self.assertTrue(before.finished.wait(3))

        self.inspector.retry_preview_when_released = False
        self.tick()  # establish a new capture baseline before the next CAM1 frame
        self.assert_no_verdict_or_transfer()
        self.finish_after_resume(inspection_id, before)

    def test_fast_pause_and_resume_without_a_vision_tick_cannot_reuse_earlier_work(self):
        inspection_id, before = self.start_inspection_before_pause()
        # Device events complete PAUSE and RESUME while the control loop never reaches the vision step.
        with patch.object(self.engine, "run_vision_jobs"):
            self.action("PAUSE")
            self.tick_until_state("PAUSED")
            before.release.set()  # the earlier attempt completes while held
            before.finished.wait()
            self.action("RESUME")
            self.tick_until_state("RUNNING")
        wait([self.engine.vision.inspection_task[1]])
        self.clock.value += 0.5
        self.tick(5)
        self.assertEqual(len(self.inspector.calls), 1)
        self.assert_no_verdict_or_transfer()
        self.finish_after_resume(inspection_id, before)
        self.assertIn(before.image_ref, self.released)


if __name__ == "__main__":
    unittest.main()
