"""Runs the Windows C# YOLO inspector on CAM1 frames that the server already owns.

The inspector never opens a camera. The server collects up to three distinct CAM1 frames of the
same stop, writes them to a private temporary folder, and RobotCamera.exe evaluates them against
the taught head/left/right regions. The first frame represents the inspection (frame_id,
captured_at, archived photo, QR). A part is MISSING only when three distinct frames show no
detection in its slot, the slot shows almost no part colour, and nearly all of the slot matches the
body-only empty reference photo (empty.jpg); fewer frames, occlusion or doubtful detections stay UNKNOWN.
"""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import uuid4

import cv2
import numpy as np


SLOTS = ("head", "left", "right")
SPEC_KEYS = ("target_head_id", "target_arm_l_id", "target_arm_r_id")
SLOT_CODES = {"head": ("H1", "H2"), "left": ("L1", "L2", "L3"), "right": ("R1", "R2", "R3")}
ALL_CODES = frozenset(code for codes in SLOT_CODES.values() for code in codes)
ROTATIONS = (0, 90, 180, 270)
PROFILE_NAME = "yolo-regions.json"
EMPTY_NAME = "empty.jpg"
REQUIRED_FRAMES = 3
PREVIEW_MIN_SCORE = 0.60
# Same limits as InspectionEngine.cs. Field test 2026-12-09: empty slots 0-8% changed cells and
# <=0.2% coloured pixels; attached parts 29-58% changed cells and 24-39% coloured pixels.
CHANGED_CELLS_LIMIT = 0.15
COLORED_LIMIT = 0.01
DEFAULT_TIMEOUT_SECONDS = 15.0
BELOW_NORMAL_PRIORITY = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class InspectorError(RuntimeError):
    """The C# inspector could not produce a trustworthy observation."""


def display_to_raw(region, rotation):
    """Converts a region marked on the clockwise-rotated view into source-frame coordinates."""
    left, top, right, bottom = region
    return {
        0: [left, top, right, bottom],
        90: [top, 1 - right, bottom, 1 - left],
        180: [1 - right, 1 - bottom, 1 - left, 1 - top],
        270: [1 - bottom, left, 1 - top, right],
    }[rotation]


def _number(value):
    return type(value) in (int, float) and np.isfinite(value)


def load_profile(path):
    """Reads the taught regions. Returns (raw regions, frame size or None, calibration id).

    Accepted formats:
    - {"camera_id":"CAM1","coordinate_space":"RAW_NORMALIZED_LTRB","frame_size":[w,h],"regions":[...]}
      written by `RobotCamera.exe --edit-regions` and the mixed trial.
    - {"rotation":R,"regions":[...]} older exports whose regions follow the rotated display.
    QR ROI files use another format and are rejected.
    """
    contents = Path(path).read_bytes()
    data = json.loads(contents.decode("utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("regions"), list):
        raise ValueError("검사 영역 파일에 regions 목록이 필요합니다.")
    if "coordinate_space" in data:
        size = data.get("frame_size")
        if (data.get("camera_id") != "CAM1" or data["coordinate_space"] != "RAW_NORMALIZED_LTRB" or "rotation" in data
                or not isinstance(size, list) or len(size) != 2 or any(type(side) is not int or side <= 0 for side in size)):
            raise ValueError("검사 영역은 회전 전 CAM1 원본 좌표여야 합니다.")
        frame_size, rotation = tuple(size), 0
        if data.get("slots", list(SLOTS)) != list(SLOTS):
            raise ValueError("검사 영역 순서는 머리·왼팔·오른팔이어야 합니다.")
    else:
        frame_size, rotation = None, data.get("rotation", 0)
    if type(rotation) is not int or rotation not in ROTATIONS or len(data["regions"]) != 3:
        raise ValueError("검사 영역 3개와 회전값을 확인하세요.")
    raw = []
    for region in data["regions"]:
        if not isinstance(region, list) or len(region) != 4 or not all(_number(v) for v in region):
            raise ValueError("검사 영역은 [left, top, right, bottom] 숫자 4개여야 합니다.")
        left, top, right, bottom = region
        if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
            raise ValueError("검사 영역은 영상 안의 정규화 좌표여야 합니다.")
        box = display_to_raw(region, rotation)
        if any(box[0] < other[2] and other[0] < box[2] and box[1] < other[3] and other[1] < box[3] for other in raw):
            raise ValueError("검사 영역은 서로 겹칠 수 없습니다.")
        raw.append([float(v) for v in box])
    return raw, frame_size, "yolo-regions:" + sha256(contents).hexdigest()[:32]


def _file_digest(path):
    digest = sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class CSharpInspector:
    """Same interface as AutomaticInspector: accepts_frame() and inspect_product()."""

    @classmethod
    def from_settings(cls, folder, settings, server_root):
        options = settings.get("csharp_inspector") or {}
        default = Path(server_root) / "assembly_vision/windows_inspector/bin/Release/net48/win-x64/RobotCamera.exe"
        executable = Path(options.get("executable") or default)
        timeout = options.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
        empty = Path(options.get("empty_image") or Path(folder) / EMPTY_NAME)
        return cls(executable, Path(folder) / PROFILE_NAME, settings.get("inspection_rotation", 0), timeout,
                   empty_path=empty)

    def __init__(self, executable, profile_path, rotation=0, timeout_seconds=DEFAULT_TIMEOUT_SECONDS, runner=subprocess.run,
                 empty_path=None):
        if type(rotation) is not int or rotation not in ROTATIONS:
            raise ValueError("검사 영상의 시계 방향 회전은 0, 90, 180, 270으로 지정하세요.")
        if not _number(timeout_seconds) or not 1 <= timeout_seconds <= 60:
            raise ValueError("C# 검사 제한 시간은 1~60초로 지정하세요.")
        self.executable, self.profile_path = Path(executable), Path(profile_path)
        self.model = self.executable.parent / "model/best.onnx"
        self.classes = self.executable.parent / "model/classes.txt"
        self.rotation, self.timeout, self.runner = rotation, float(timeout_seconds), runner
        self.lock = Lock()
        self._model_version = None
        self._profile = None
        self.empty_path = Path(empty_path) if empty_path is not None else None
        self._empty = None

    def files_ready(self):
        return all(path.is_file() for path in (self.executable, self.model, self.classes))

    def profile(self):
        # Readiness is polled by the control loop; reread the small file only when it changes.
        stat = self.profile_path.stat()
        key = (stat.st_mtime_ns, stat.st_size)
        if self._profile is None or self._profile[0] != key:
            self._profile = (key, load_profile(self.profile_path))
        return self._profile[1]

    def empty_reference(self, size):
        """Returns the body-only reference as PNG bytes when it matches the CAM1 frame size, else None.

        EXIF orientation is ignored: the photo must be a raw CAM1 frame taken at the same pose.
        """
        if self.empty_path is None:
            return None
        try:
            stat = self.empty_path.stat()
        except OSError:
            return None
        key = (stat.st_mtime_ns, stat.st_size)
        if self._empty is None or self._empty[0] != key:
            encoded = None
            try:
                contents = self.empty_path.read_bytes()
                image = cv2.imdecode(np.frombuffer(contents, np.uint8),
                    cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION) if contents else None
                if image is not None:
                    ok, data = cv2.imencode(".png", image)
                    encoded = ((image.shape[1], image.shape[0]), data.tobytes()) if ok else None
            except (OSError, cv2.error):
                # An optional empty-slot reference must not prevent normal part detection.
                # Retry transient read/decode errors on the next inspection.
                return None
            self._empty = (key, encoded)
        encoded = self._empty[1]
        return encoded[1] if encoded is not None and encoded[0] == tuple(size) else None

    def accepts_frame(self, frame):
        if not self.files_ready() or frame is None or frame.dtype != np.uint8 or frame.ndim != 3 or frame.shape[2] != 3:
            return False
        try:
            _, size, _ = self.profile()
        except (OSError, ValueError, TypeError, KeyError):
            return False
        return size is None or size == (frame.shape[1], frame.shape[0])

    @property
    def model_version(self):
        if self._model_version is None:
            self._model_version = "onnx-sha256:" + _file_digest(self.model)[:32]
        return self._model_version

    def _run(self, frames, regions, expected, empty=None):
        with TemporaryDirectory(prefix="mobot-cam1-inspect-") as folder:
            root = Path(folder)
            profile = root / "regions.json"
            photos = []
            for index, frame in enumerate(frames):
                ok, encoded = cv2.imencode(".png", frame)
                if not ok:
                    raise InspectorError("검사 프레임을 저장하지 못했습니다.")
                photo = root / f"frame{index + 1}.png"
                photo.write_bytes(encoded.tobytes())
                photos.append(str(photo))
            profile.write_text(json.dumps(regions), encoding="ascii")
            arguments = [str(self.executable), "--inspect-images", str(profile), *expected, *photos,
                         "--rotate", str(self.rotation)]
            if empty is not None:
                reference = root / "empty.png"
                reference.write_bytes(empty)
                arguments += ["--empty", str(reference)]
            try:
                result = self.runner(arguments, cwd=str(self.executable.parent), capture_output=True,
                                     timeout=self.timeout, check=False,
                                     creationflags=BELOW_NORMAL_PRIORITY | NO_WINDOW if os.name == "nt" else 0)
            except subprocess.TimeoutExpired as error:
                raise InspectorError(f"C# 검사기가 {self.timeout:g}초 안에 끝나지 않았습니다.") from error
            except OSError as error:
                raise InspectorError("C# 검사기를 실행하지 못했습니다.") from error
        if result.returncode != 0:
            detail = (result.stderr or b"").decode("utf-8", "replace").strip().splitlines()
            raise InspectorError("C# 검사기 오류: " + (detail[0][:200] if detail else f"종료 코드 {result.returncode}"))
        try:
            return json.loads((result.stdout or b"").decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise InspectorError("C# 검사기 출력이 JSON이 아닙니다.") from error

    def _observations(self, data, expected, frame, frame_count=1, empty_used=False):
        if not isinstance(data, dict):
            raise InspectorError("C# 검사 결과 형식이 다릅니다.")
        if data.get("frame_count") != frame_count or data.get("expected") != dict(zip(SLOTS, expected)):
            raise InspectorError("다른 프레임 또는 주문의 C# 검사 결과입니다.")
        if data.get("frame_size") != [frame.shape[1], frame.shape[0]] or data.get("rotation") != self.rotation:
            raise InspectorError("C# 검사 프레임 크기·회전이 서버 프레임과 다릅니다.")
        rows = data.get("observations")
        if not isinstance(rows, dict) or set(rows) != set(SLOTS):
            raise InspectorError("머리·왼팔·오른팔 관측이 모두 필요합니다.")
        evidence = data.get("empty_evidence")
        if empty_used and (not isinstance(evidence, dict) or set(evidence) != set(SLOTS)):
            raise InspectorError("빈 슬롯 기준 비교 결과가 없습니다.")
        observations = {}
        for slot in SLOTS:
            row = rows[slot]
            if not isinstance(row, dict):
                raise InspectorError("관측 형식이 다릅니다.")
            kind, code, confidence = row.get("observation"), row.get("observed_id"), row.get("confidence")
            if kind == "SEEN":
                # The observed label stays as detected, even when it differs from the order.
                if code not in ALL_CODES or not _number(confidence) or not 0 <= confidence <= 1:
                    raise InspectorError("검출 라벨 또는 신뢰도가 잘못됐습니다.")
            elif kind == "UNKNOWN":
                if code is not None or confidence is not None:
                    raise InspectorError("미확정 관측에는 라벨을 넣을 수 없습니다.")
            elif kind == "MISSING":
                # MISSING is accepted only with three distinct frames that all match the empty-slot photo.
                proof = evidence.get(slot) if empty_used else None
                if (frame_count < REQUIRED_FRAMES or data.get("distinct_frames") != frame_count
                        or not isinstance(proof, dict) or proof.get("usable") is not True
                        or proof.get("matched") is not True
                        or not _number(proof.get("max_changed_cells")) or not _number(proof.get("max_colored"))
                        or not 0 <= proof["max_changed_cells"] <= CHANGED_CELLS_LIMIT
                        or not 0 <= proof["max_colored"] < COLORED_LIMIT):
                    raise InspectorError("빈 슬롯 기준 비교 없이 부품 누락을 확정할 수 없습니다.")
                if code is not None or confidence is not None:
                    raise InspectorError("누락 관측에는 라벨을 넣을 수 없습니다.")
            else:
                raise InspectorError("관측 분류가 잘못됐습니다.")
            observations[slot] = {"observation": kind, "observed_id": code,
                                  "confidence": None if confidence is None else round(float(confidence), 4)}
        return observations

    def inspect_product(self, *, cycle_id, inspection_id, frame, frame_id, captured_at, qr_read, spec, preview=None,
                        extra_frames=()):
        """`frame` represents the inspection; `extra_frames` are later CAM1 frames of the same stop."""
        expected = [spec[key] for key in SPEC_KEYS]
        if any(code not in SLOT_CODES[slot] for slot, code in zip(SLOTS, expected)):
            raise InspectorError("주문 부품 코드를 확인하세요.")
        if not self.files_ready():
            raise InspectorError("RobotCamera.exe 또는 model\\best.onnx·classes.txt가 없습니다.")
        regions, size, calibration_id = self.profile()
        if frame is None or (size is not None and size != (frame.shape[1], frame.shape[0])):
            raise InspectorError("CAM1 해상도가 검사 영역 기준과 다릅니다. 영역을 다시 지정하세요.")
        frames, seen = [], set()
        for candidate in (frame, *extra_frames):
            if candidate is None or candidate.shape != frame.shape or candidate.dtype != frame.dtype:
                continue
            digest = sha256(np.ascontiguousarray(candidate).tobytes()).digest()
            if digest not in seen:
                seen.add(digest)
                frames.append(candidate)
            if len(frames) == REQUIRED_FRAMES:
                break
        empty = self.empty_reference((frame.shape[1], frame.shape[0])) if len(frames) == REQUIRED_FRAMES else None
        if not self.lock.acquire(timeout=1):
            raise InspectorError("다른 C# 검사가 실행 중입니다.")
        try:
            data = self._run(frames, regions, expected, empty)
        finally:
            self.lock.release()
        observations = self._observations(data, expected, frame, len(frames), empty is not None)
        if preview is not None:
            boxes = []
            detections = data.get("detections")
            if (data.get("coordinate_space") == "RAW_NORMALIZED_LTRB"
                    and isinstance(detections, list) and detections and isinstance(detections[0], list)):
                # Only the first frame matches the pixels shown in this preview.
                for hit in detections[0]:
                    if not isinstance(hit, dict):
                        continue
                    code, score, box = hit.get("part_id"), hit.get("score"), hit.get("box")
                    if (isinstance(code, str) and code in ALL_CODES and _number(score)
                            and PREVIEW_MIN_SCORE <= score <= 1 and isinstance(box, list) and len(box) == 4
                            and all(_number(value) and 0 <= value <= 1 for value in box)
                            and box[0] < box[2] and box[1] < box[3]):
                        boxes.append((box, code, False))
            # These regions already use the same raw coordinates as the inspected frame.
            boxes.extend((box, f"MISSING {part[0]}", True) for slot, part, box in zip(SLOTS, expected, regions)
                         if observations[slot]["observation"] == "MISSING")
            if boxes:
                preview(frame, boxes)
        return {
            "cycle_id": cycle_id, "inspection_id": inspection_id, "frame_id": frame_id,
            "captured_at": captured_at, "image_ref": uuid4().hex, "qr_read": qr_read,
            "model_version": self.model_version, "calibration_id": calibration_id,
            **observations,
        }
