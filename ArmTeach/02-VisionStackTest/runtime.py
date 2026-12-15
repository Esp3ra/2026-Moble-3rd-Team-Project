"""Camera/demo acquisition and conservative tracking guards.

No robot SDK is imported here. The demo is a generated image source, not a
physical simulator. A frame timestamp is the local capture/read time; it is
not a hardware camera exposure timestamp or a real-time latency guarantee.
"""
from __future__ import annotations

from collections import deque
import math
import threading
import time
from typing import TYPE_CHECKING

import cv2
import numpy as np

if TYPE_CHECKING:
    from vision import Calibration, Detector


def angle_delta(a: float, b: float) -> float:
    return (float(a) - float(b) + 180.0) % 360.0 - 180.0


class PickGuard:
    """Track the source until closing starts; never track a lifted object as XY.

    Loss before closing fails closed. After the one-time transition, fresh
    camera frames and robot telemetry remain required, but source visibility
    is not a grasp-success sensor. The transition cannot be entered twice.
    """
    def __init__(self, worker, target, source, shape):
        self.worker=worker
        self.target=tuple(target)
        self.source=source
        self.shape=tuple(shape)
        self.committed=False

    def __call__(self):
        snap=self.worker.snapshot()
        if snap['source']!=self.source or tuple(snap['shape'])!=self.shape:
            raise RuntimeError("집기 중 영상 입력 또는 해상도가 바뀌었습니다.")
        age=time.monotonic()-snap['timestamp']
        if not snap.get('capture_ok',False) or snap['frame'] is None or not math.isfinite(age) or not 0<=age<=.6:
            raise RuntimeError("집기 중 최신 카메라 영상을 확인하지 못했습니다.")
        if not self.committed:
            self.worker.monitor.guard(self.target,max_shift=3,max_yaw=5)

    def begin_close(self):
        if self.committed:
            raise RuntimeError("집기 전환은 한 번만 허용됩니다.")
        self()
        self.committed=True


class PoseMonitor:
    """Thread-safe, fail-closed stability and observation freshness filter."""

    def __init__(self, min_samples=5, min_duration=.3, max_age=.6,
                 jitter_mm=1.5, jitter_yaw=2.0, window=.55):
        values = (min_duration, max_age, jitter_mm, jitter_yaw, window)
        if min_samples < 2 or any(not math.isfinite(float(x)) or x <= 0 for x in values):
            raise ValueError("안정화 설정값이 올바르지 않습니다.")
        if window < min_duration:
            raise ValueError("관찰 창은 안정화 시간 이상이어야 합니다.")
        self.min_samples = int(min_samples)
        self.min_duration = float(min_duration)
        self.max_age = float(max_age)
        self.jitter_mm = float(jitter_mm)
        self.jitter_yaw = float(jitter_yaw)
        self.window = float(window)
        self._lock = threading.RLock()
        self._samples = deque(maxlen=100)
        self.last_error = "아직 위치를 인식하지 못했습니다."

    def clear(self, reason="위치 관찰을 다시 시작합니다."):
        with self._lock:
            self._samples.clear()
            self.last_error = str(reason)

    def update(self, pose, timestamp):
        try:
            valid = (pose is not None and len(pose) == 3 and
                     all(math.isfinite(float(v)) for v in pose) and
                     math.isfinite(float(timestamp)))
        except (TypeError, ValueError, OverflowError):
            valid = False
        if not valid:
            self.clear("대상을 놓쳤거나 위치값이 유효하지 않습니다.")
            return
        pose = tuple(float(v) for v in pose)
        timestamp = float(timestamp)
        with self._lock:
            if self._samples:
                previous = self._samples[-1][0]
                if timestamp == previous:
                    return  # Repainting one camera frame is not another sample.
                if timestamp < previous or timestamp - previous > self.max_age:
                    self._samples.clear()
            self._samples.append((timestamp, pose))
            while self._samples and timestamp - self._samples[0][0] > self.window:
                self._samples.popleft()
            self.last_error = "위치가 안정될 때까지 관찰 중입니다."

    def stable_pose(self, now=None):
        now = time.monotonic() if now is None else float(now)
        with self._lock:
            samples = list(self._samples)
            error = self.last_error
        if not math.isfinite(now) or not samples:
            raise ValueError(error)
        age = now - samples[-1][0]
        if age > self.max_age or age < -.1:
            raise ValueError("영상이 오래됐거나 촬영 시간이 올바르지 않습니다.")
        if len(samples) < self.min_samples or samples[-1][0] - samples[0][0] < self.min_duration - 1e-9:
            raise ValueError("위치가 안정될 때까지 관찰 중입니다.")
        latest = samples[-1][1]
        if any(math.hypot(p[0] - latest[0], p[1] - latest[1]) > self.jitter_mm
               or abs(angle_delta(p[2], latest[2])) > self.jitter_yaw for _, p in samples):
            raise ValueError("대상이 움직이고 있습니다. 정지한 뒤 다시 실행하세요.")
        points = [p for _, p in samples]
        # Circular averaging preserves a heading near ±180 instead of yielding 0.
        yaw = latest[2] + sum(angle_delta(p[2], latest[2]) for p in points) / len(points)
        return (sum(p[0] for p in points) / len(points),
                sum(p[1] for p in points) / len(points), angle_delta(yaw, 0))

    def guard(self, expected, max_shift=3, max_yaw=5, now=None):
        if len(expected) != 3 or not all(math.isfinite(float(x)) for x in expected):
            raise RuntimeError("비교할 기준 위치가 올바르지 않습니다.")
        if not all(math.isfinite(float(x)) and x > 0 for x in (max_shift, max_yaw)):
            raise RuntimeError("이동 감시 허용값이 올바르지 않습니다.")
        try:
            pose = self.stable_pose(now)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        distance = math.hypot(pose[0] - expected[0], pose[1] - expected[1])
        rotation = abs(angle_delta(pose[2], expected[2]))
        if distance > max_shift or rotation > max_yaw:
            raise RuntimeError(f"대상 이동 감지: {distance:.2f} mm / {rotation:.2f}°. 동작 중단.")
        return pose


class DemoScene:
    """Deterministic textured, markerless synthetic target for software tests."""

    width = 800
    height = 600

    def __init__(self):
        self._lock = threading.RLock()
        self._pose = (400., 300., 0.)
        self.hide = False
        rng = np.random.default_rng(20261111)
        self._texture = np.full((120, 160, 3), (65, 153, 205), np.uint8)
        # Irregular material-like texture, not a QR/fiducial or semantic model.
        for _ in range(170):
            x, y = int(rng.integers(5, 155)), int(rng.integers(5, 115))
            radius = int(rng.integers(1, 5))
            level = int(rng.choice([25, 50, 230, 250]))
            cv2.circle(self._texture, (x, y), radius, (level, level, level), -1)
        cv2.line(self._texture, (12, 18), (48, 94), (30, 55, 80), 3)
        cv2.rectangle(self._texture, (111, 70), (145, 104), (220, 210, 80), 2)

    @property
    def pose(self):
        with self._lock:
            return self._pose

    @property
    def roi(self):
        x, y, angle = self.pose
        a = math.radians(angle)
        half_w = 80 * abs(math.cos(a)) + 60 * abs(math.sin(a))
        half_h = 80 * abs(math.sin(a)) + 60 * abs(math.cos(a))
        x0, y0 = max(0, int(x - half_w)), max(0, int(y - half_h))
        x1, y1 = min(self.width, int(math.ceil(x + half_w))), min(self.height, int(math.ceil(y + half_h)))
        return (x0, y0, x1 - x0, y1 - y0)

    def set_pose(self, x, y, yaw):
        pose = tuple(float(v) for v in (x, y, yaw))
        if not all(math.isfinite(v) for v in pose):
            raise ValueError("모의 대상 위치가 올바르지 않습니다.")
        with self._lock:
            self._pose = (pose[0], pose[1], angle_delta(pose[2], 0))

    def render(self):
        image = np.full((self.height, self.width, 3), (38, 34, 29), np.uint8)
        for x in range(0, self.width, 40):
            cv2.line(image, (x, 0), (x, self.height - 1), (48, 44, 38), 1)
        for y in range(0, self.height, 40):
            cv2.line(image, (0, y), (self.width - 1, y), (48, 44, 38), 1)
        if self.hide:
            return image
        x, y, yaw = self.pose
        # Positive yaw follows image axes (right -> down), as Detection does.
        a = math.radians(yaw)
        c, s = math.cos(a), math.sin(a)
        matrix = np.array([[c, -s, x - c * 80 + s * 60],
                           [s, c, y - s * 80 - c * 60]], np.float32)
        warped = cv2.warpAffine(self._texture, matrix, (self.width, self.height))
        mask = cv2.warpAffine(np.full((120, 160), 255, np.uint8), matrix,
                              (self.width, self.height), flags=cv2.INTER_NEAREST)
        image[mask > 0] = warped[mask > 0]
        return image


class CaptureWorker:
    """Latest-frame-only worker; stale observations cannot authorize a move.

    Mutate ``detector``/``calibration`` under ``lock`` and then call invalidate().
    A blocked camera read can leave a daemon thread alive, but source revision
    fencing prevents it publishing after a stop or source change. The monitor's
    age limit rejects an observation while a camera backend is blocked.
    """

    def __init__(self, detector: Detector, calibration: Calibration | None = None):
        self.detector = detector
        self.calibration = calibration
        self.lock = threading.RLock()
        self._state_lock = threading.RLock()
        self.scene = DemoScene()
        self.monitor = PoseMonitor()
        self._generation = 0
        self._revision = 0
        self._thread = None
        self._stop_event = threading.Event()
        self._data = self._empty("stopped", "영상을 시작하세요.")
        self._center_samples = deque(maxlen=32)
        self._center_shape = None

    @staticmethod
    def _empty(source, error):
        return {"frame": None, "detection": None, "pose": None, "timestamp": 0.,
                "source": source, "error": error, "shape": (0, 0), "capture_ok": False}

    def snapshot(self):
        with self._state_lock:
            data = self._data.copy()
            if data["frame"] is not None:
                data["frame"] = data["frame"].copy()
        return data

    def _record_center(self, detection, timestamp, shape):
        """Called under _state_lock; pixel evidence needs no robot calibration."""
        if detection is None:
            self._center_samples.clear()
            return
        point = tuple(float(v) for v in detection.center_px)
        valid = (len(point) == 2 and all(math.isfinite(v) for v in point)
                 and math.isfinite(timestamp) and detection.timestamp == timestamp
                 and math.isfinite(detection.score)
                 and 0 <= point[0] < shape[0] and 0 <= point[1] < shape[1])
        if not valid:
            self._center_samples.clear()
            return
        if self._center_shape != tuple(shape):
            self._center_samples.clear()
        self._center_shape = tuple(shape)
        if self._center_samples:
            previous = self._center_samples[-1]
            if timestamp == previous[0]:
                return
            if (timestamp < previous[0] or timestamp - previous[0] > .3
                    or detection.method != previous[2]):
                self._center_samples.clear()
        self._center_samples.append((timestamp, point, detection.method, float(detection.score)))
        while self._center_samples and timestamp - self._center_samples[0][0] > .5:
            self._center_samples.popleft()

    def stable_detection_center(self, now=None):
        """Select an observed image center without mouse/scale rounding or motion."""
        now = time.monotonic() if now is None else float(now)
        with self._state_lock:
            samples = list(self._center_samples)
            data = self._data.copy()
        if not data['capture_ok'] or data['detection'] is None or not samples:
            raise ValueError("대상 전체가 보이고 인식 상자가 유지될 때 다시 선택하세요.")
        age = now - samples[-1][0]
        if not math.isfinite(age) or not 0 <= age <= .3:
            raise ValueError("인식 영상이 오래됐습니다. 최신 영상 수신 후 다시 선택하세요.")
        duration = samples[-1][0] - samples[0][0]
        if len(samples) < 5 or duration < .25 - 1e-9:
            raise ValueError("인식 중심을 관찰 중입니다. 원통을 멈춰두고 잠시 후 다시 선택하세요.")
        points = np.asarray([s[1] for s in samples], dtype=float)
        # A fresh stable window, not repeated snapshots of a single camera frame.
        spread = float(np.linalg.norm(points - points[-1], axis=1).max())
        if spread > 1.0:
            raise ValueError("인식 중심이 흔들립니다. 손·집게·케이블을 비킨 뒤 다시 선택하세요.")
        center = points.mean(axis=0)
        return {"selection": "detection_center", "center_px": center.tolist(),
                "sample_count": len(samples), "duration_s": duration, "spread_px": spread,
                "timestamp_monotonic": samples[-1][0], "source": data['source'],
                "shape": list(data['shape']), "detector_method": samples[-1][2],
                "minimum_score": min(s[3] for s in samples)}

    def invalidate(self, reason="설정이 변경되어 위치를 다시 인식합니다."):
        with self._state_lock:
            self._revision += 1
            self._data.update(detection=None, pose=None, error=reason)
            self._center_samples.clear()
            self.monitor.clear(reason)

    def _start(self, source, camera_index=None):
        self.stop()
        with self._state_lock:
            self._generation += 1
            generation = self._generation
            self._data = self._empty(source, "첫 영상 수신을 기다립니다.")
            stop_event = threading.Event()
            self._stop_event = stop_event
            self._thread = threading.Thread(target=self._run,
                args=(generation, source, camera_index, stop_event), daemon=True,
                name="vision-stack-capture")
            self._thread.start()

    def start_demo(self):
        self._start("demo")

    def start_camera(self, index=0):
        if isinstance(index, bool) or int(index) != index or int(index) < 0:
            raise ValueError("카메라 번호는 0 이상의 정수입니다.")
        self._start(f"camera:{int(index)}", int(index))

    def stop(self):
        with self._state_lock:
            self._generation += 1
            self._stop_event.set()
            thread = self._thread
            self._thread = None
            self._data = self._empty("stopped", "영상이 중지되었습니다.")
            self._center_samples.clear()
            self.monitor.clear("영상이 중지되었습니다.")
        if thread is not None and thread is not threading.current_thread():
            thread.join(.25)

    def _publish_failure(self, generation, source, message):
        with self._state_lock:
            if generation != self._generation:
                return
            self._data.update(detection=None, pose=None, error=message, source=source, capture_ok=False)
            self._center_samples.clear()
            self.monitor.clear(message)

    def _run(self, generation, source, camera_index, stop_event):
        cap = None
        try:
            if camera_index is not None:
                cap = cv2.VideoCapture(camera_index)
                if not cap.isOpened():
                    raise RuntimeError("카메라를 열 수 없습니다. 번호와 다른 앱 사용 여부를 확인하세요.")
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)  # Backend may ignore this.
            while not stop_event.is_set():
                started = time.monotonic()
                if cap is None:
                    frame = self.scene.render()
                else:
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        self._publish_failure(generation, source, "카메라 영상 수신에 실패했습니다.")
                        stop_event.wait(.1)
                        continue
                timestamp = time.monotonic()
                with self._state_lock:
                    revision = self._revision
                    if generation != self._generation:
                        break
                detection, pose, error = None, None, ""
                try:
                    with self.lock:
                        if self.detector.is_taught:
                            detection = self.detector.detect(frame, timestamp=timestamp)
                            if detection is None:
                                error = "대상을 인식하지 못했습니다."
                            elif self.calibration is None:
                                error = "카메라와 로봇 좌표 보정이 필요합니다."
                            elif not self.calibration.contains(detection.center_px) or (
                                detection.method != "color" and any(
                                    not self.calibration.contains(point) for point in detection.corners)):
                                error = "대상이 보정한 영상 영역 밖에 있습니다."
                            else:
                                pose = tuple(self.calibration.map_detection(detection))
                        else:
                            error = "인식 대상을 화면에서 등록하세요."
                except Exception as exc:
                    detection, pose = None, None
                    error = f"인식 처리 오류: {exc}"
                with self._state_lock:
                    if generation != self._generation:
                        break
                    if revision != self._revision:
                        continue
                    self._data = {"frame": frame, "detection": detection, "pose": pose,
                                  "timestamp": timestamp, "source": source, "error": error,
                                  "capture_ok": True,
                                  "shape": (int(frame.shape[1]), int(frame.shape[0]))}
                    self._record_center(detection, timestamp, self._data['shape'])
                    self.monitor.update(pose, timestamp)
                stop_event.wait(max(0., .045 - (time.monotonic() - started)))
        except Exception as exc:
            self._publish_failure(generation, source, str(exc))
        finally:
            if cap is not None:
                cap.release()
