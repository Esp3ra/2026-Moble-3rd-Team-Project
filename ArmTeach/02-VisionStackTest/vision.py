"""Markerless planar tracking. No robot connection or motion is performed here.

Template tracking requires visible, unique texture. Color tracking only estimates
translation; it cannot identify the heading of a uniformly colored object.
Calibrate at the height of the tracked feature plane, with the camera fixed.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import time

import cv2
import numpy as np


@dataclass(frozen=True)
class Detection:
    center_px: tuple[float, float]
    yaw_deg: float
    corners: np.ndarray
    score: float
    timestamp: float
    method: str


def _frame(frame):
    if not isinstance(frame, np.ndarray) or frame.dtype != np.uint8 or frame.ndim != 3 or frame.shape[2] != 3:
        raise ValueError("BGR uint8 카메라 이미지가 필요합니다.")
    if min(frame.shape[:2]) < 16:
        raise ValueError("이미지가 너무 작습니다.")
    return frame


def _project(points, matrix):
    points = np.asarray(points, dtype=np.float64).reshape(-1, 2)
    homogeneous = np.column_stack((points, np.ones(len(points)))) @ matrix.T
    if np.any(np.abs(homogeneous[:, 2]) < 1e-9):
        raise ValueError("좌표 변환이 특이점에 도달했습니다.")
    projected = homogeneous[:, :2] / homogeneous[:, 2:3]
    if not np.isfinite(projected).all():
        raise ValueError("유효하지 않은 좌표 변환입니다.")
    return projected


class Detector:
    def __init__(self):
        self.orb = cv2.ORB_create(nfeatures=1000, edgeThreshold=10, patchSize=21, fastThreshold=10)
        self.clear()

    def clear(self):
        self.template = None
        self.method = "template"
        self.keypoints = None
        self.descriptors = None
        self.color = None
        self.reference_area = 0.0

    @property
    def is_taught(self):
        return self.template is not None

    def describe(self):
        if not self.is_taught:
            return "대상을 등록하세요."
        if self.method == "color":
            return "색상 인식 · 위치만 보정 (방향 판별 불가)"
        return f"특징점 인식 · 등록 특징 {len(self.keypoints)}개"

    def teach(self, frame_bgr, roi, method="template"):
        frame = _frame(frame_bgr)
        if method not in ("template", "color"):
            raise ValueError("인식 방식은 template 또는 color입니다.")
        x, y, w, h = map(int, roi)
        if min(w, h) < 40 or x < 0 or y < 0 or x+w > frame.shape[1] or y+h > frame.shape[0]:
            raise ValueError("영상 안에서 가로·세로 40픽셀 이상의 영역을 선택하세요.")
        template = frame[y:y+h, x:x+w].copy()
        if method == "template":
            keypoints, descriptors = self.orb.detectAndCompute(cv2.cvtColor(template, cv2.COLOR_BGR2GRAY), None)
            if descriptors is None or len(keypoints) < 20:
                raise ValueError("무늬가 부족합니다. 고유한 모서리·무늬를 포함하거나 색상 방식을 선택하세요.")
            self.clear()
            self.keypoints, self.descriptors = keypoints, descriptors
        else:
            hsv = cv2.cvtColor(template, cv2.COLOR_BGR2HSV)
            samples = hsv[(hsv[:, :, 1] > 60) & (hsv[:, :, 2] > 40)]
            if len(samples) < w*h*.12:
                raise ValueError("선명한 색상 영역이 부족합니다. 흰색·회색은 특징점 방식을 사용하세요.")
            phase = samples[:, 0].astype(float) * math.pi / 90
            direction = np.mean(np.exp(1j*phase))
            if abs(direction) < .65:
                raise ValueError("여러 색상이 섞였습니다. 한 가지 색상의 물체를 선택하세요.")
            color = (float((np.angle(direction)*90/math.pi) % 180),
                     float(max(50, np.median(samples[:, 1])*.55)),
                     float(max(25, np.median(samples[:, 2])*.35)))
            mask = self._color_mask(template, color)
            contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            areas = sorted((cv2.contourArea(c) for c in contours), reverse=True)
            if not areas or areas[0] < w*h*.10 or (len(areas)>1 and areas[1] > areas[0]*.5):
                raise ValueError("등록 영역에서 하나의 색상 물체를 분리하지 못했습니다.")
            self.clear()
            self.color, self.reference_area = color, areas[0]
        self.template, self.method = template, method
        return self.describe()

    @staticmethod
    def _color_mask(frame, color):
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        hue = hsv[:, :, 0].astype(float)
        distance = np.abs(hue-color[0])
        distance = np.minimum(distance, 180-distance)
        mask = ((distance <= 12) & (hsv[:, :, 1] >= color[1]) & (hsv[:, :, 2] >= color[2])).astype(np.uint8)*255
        return cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))

    def detect(self, frame_bgr, timestamp=None):
        frame = _frame(frame_bgr)
        if not self.is_taught:
            return None
        stamp = time.monotonic() if timestamp is None else float(timestamp)
        if not math.isfinite(stamp):
            raise ValueError("유효하지 않은 영상 시간입니다.")
        if self.method == "color":
            return self._detect_color(frame, stamp)
        return self._detect_template(frame, stamp)

    def _detect_color(self, frame, stamp):
        mask = self._color_mask(frame, self.color)
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        candidates = sorted(((cv2.contourArea(c), c) for c in contours if
                             self.reference_area*.4 <= cv2.contourArea(c) <= self.reference_area*2.2),
                            key=lambda pair: pair[0], reverse=True)
        if not candidates or (len(candidates)>1 and candidates[1][0] >= candidates[0][0]*.6):
            return None
        area, contour = candidates[0]
        x, y, w, h = cv2.boundingRect(contour)
        if x <= 1 or y <= 1 or x+w >= frame.shape[1]-1 or y+h >= frame.shape[0]-1:
            return None
        moment = cv2.moments(contour)
        if moment["m00"] <= 0:
            return None
        center = (moment["m10"]/moment["m00"], moment["m01"]/moment["m00"])
        corners = cv2.boxPoints(cv2.minAreaRect(contour))
        score = min(area/self.reference_area, self.reference_area/area)
        return Detection(center, 0., corners, float(score), stamp, "color")

    def _valid_model(self, matrix, template_points, image_points, mask, image_shape):
        if matrix is None or mask is None or not np.isfinite(matrix).all():
            return None
        inliers = mask.ravel().astype(bool)
        if inliers.sum() < 10 or inliers.mean() < .50:
            return None
        h, w = self.template.shape[:2]
        coverage = cv2.contourArea(cv2.convexHull(template_points[inliers].astype(np.float32))) / (w*h)
        if coverage < .20:
            return None
        try:
            corners = _project([[0,0],[w-1,0],[w-1,h-1],[0,h-1]], matrix)
        except ValueError:
            return None
        contour = corners.astype(np.float32)
        signed_area = cv2.contourArea(contour, oriented=True)
        if not cv2.isContourConvex(contour) or not .30*w*h < signed_area < 3*w*h:
            return None
        height, width = image_shape[:2]
        if np.any(corners < 1) or np.any(corners[:,0] >= width-1) or np.any(corners[:,1] >= height-1):
            return None
        edges = np.roll(corners, -1, axis=0)-corners
        lengths = np.linalg.norm(edges, axis=1)
        if np.min(lengths) < 20 or max(lengths[0]/lengths[2], lengths[2]/lengths[0],
                                        lengths[1]/lengths[3], lengths[3]/lengths[1]) > 1.8:
            return None
        cosines = np.sum(edges*np.roll(edges,-1,axis=0),axis=1)/(lengths*np.roll(lengths,-1))
        if np.max(np.abs(cosines)) > .65:
            return None
        residual = np.linalg.norm(_project(template_points[inliers],matrix)-image_points[inliers],axis=1)
        if np.median(residual) > 2.5:
            return None
        return corners, inliers, coverage

    def _detect_template(self, frame, stamp):
        keypoints, descriptors = self.orb.detectAndCompute(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), None)
        if descriptors is None or len(descriptors) < 12:
            return None
        matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
        pairs = matcher.knnMatch(self.descriptors, descriptors, k=2)
        matches = [p[0] for p in pairs if len(p)==2 and p[0].distance < .72*p[1].distance]
        # Each observed feature may be used once, otherwise a tiny repeated motif
        # could supply a misleading number of nominal matches.
        unique = {}
        for match in sorted(matches,key=lambda m:m.distance):
            unique.setdefault(match.trainIdx,match)
        matches = list(unique.values())
        if len(matches) < 12:
            return None
        source = np.array([self.keypoints[m.queryIdx].pt for m in matches],dtype=np.float32)
        target = np.array([keypoints[m.trainIdx].pt for m in matches],dtype=np.float32)
        matrix, mask = cv2.findHomography(source,target,cv2.RANSAC,3.0,maxIters=1500,confidence=.995)
        model = self._valid_model(matrix,source,target,mask,frame.shape)
        if model is None:
            return None
        corners, inliers, coverage = model
        # A second credible target means identity is ambiguous: fail closed.
        if (~inliers).sum() >= max(12,inliers.sum()*.65):
            alternate, alternate_mask = cv2.findHomography(source[~inliers],target[~inliers],cv2.RANSAC,3.)
            if self._valid_model(alternate,source[~inliers],target[~inliers],alternate_mask,frame.shape) is not None:
                return None
        # Ratio matching can prefer one of two identical objects. Mask the first
        # candidate and repeat matching against the remaining image features.
        # Simply checking first-pass outliers misses this important case.
        contour = corners.astype(np.float32)
        outside = [i for i,k in enumerate(keypoints) if cv2.pointPolygonTest(contour,k.pt,True) < -5]
        if len(outside) >= 12:
            remaining = descriptors[outside]
            other_pairs = matcher.knnMatch(self.descriptors,remaining,k=2)
            other_unique = {}
            good = [p[0] for p in other_pairs if len(p)==2 and p[0].distance < .72*p[1].distance]
            for match in sorted(good,key=lambda m:m.distance):
                other_unique.setdefault(match.trainIdx,match)
            other = list(other_unique.values())
            if len(other) >= 12:
                second_source = np.array([self.keypoints[m.queryIdx].pt for m in other],dtype=np.float32)
                second_target = np.array([keypoints[outside[m.trainIdx]].pt for m in other],dtype=np.float32)
                alternate,alternate_mask = cv2.findHomography(second_source,second_target,cv2.RANSAC,3.)
                if self._valid_model(alternate,second_source,second_target,alternate_mask,frame.shape) is not None:
                    return None
        h, w = self.template.shape[:2]
        axis = _project([[w/2,h/2],[w/2+20,h/2]],matrix)
        heading = axis[1]-axis[0]
        yaw = math.degrees(math.atan2(heading[1],heading[0]))
        score = float(min(1.,inliers.mean()*.7 + min(1.,coverage/.6)*.3))
        return Detection(tuple(map(float,axis[0])),yaw,corners,score,stamp,"template")

    def save(self, path):
        if not self.is_taught:
            raise ValueError("등록된 대상이 없습니다.")
        destination = Path(path)
        with destination.open("wb") as stream:
            np.savez_compressed(stream,template=self.template,method=np.array(self.method),version=np.array(1))

    def load(self, path):
        with np.load(path,allow_pickle=False) as data:
            if int(data["version"]) != 1:
                raise ValueError("지원하지 않는 대상 파일입니다.")
            template = data["template"].copy()
            method = str(data["method"].item())
        _frame(template)
        return self.teach(template,(0,0,template.shape[1],template.shape[0]),method)


class Calibration:
    """Maps pixels on ONE fixed-height plane into robot base X/Y millimetres.

    Four pairs fit exactly and do not independently prove accuracy. Use more
    pairs and validate separate points physically before enabling robot motion.
    """
    def __init__(self):
        self.matrix = None
        self.image_points = None
        self.robot_points = None
        self.residual_mm = None

    @property
    def is_calibrated(self):
        return self.matrix is not None

    def fit(self, image_points, robot_points):
        image = np.asarray(image_points,dtype=np.float64)
        robot = np.asarray(robot_points,dtype=np.float64)
        if image.ndim!=2 or image.shape[1]!=2 or robot.shape!=image.shape or len(image)<4:
            raise ValueError("영상 좌표와 로봇 XY 좌표를 최소 4쌍 입력하세요.")
        if not np.isfinite(image).all() or not np.isfinite(robot).all():
            raise ValueError("좌표는 유한한 숫자여야 합니다.")
        for points, minimum, area_minimum in ((image,3.,40.),(robot,.3,1.)):
            if len(np.unique(points,axis=0)) != len(points):
                raise ValueError("같은 보정점을 중복 입력할 수 없습니다.")
            singular = np.linalg.svd(points-points.mean(axis=0),compute_uv=False)
            if singular[-1] < minimum or cv2.contourArea(cv2.convexHull(points.astype(np.float32))) < area_minimum:
                raise ValueError("보정점을 한 직선에 두지 말고 작업 영역에 넓게 배치하세요.")
        matrix, _ = cv2.findHomography(image,robot,0)
        if matrix is None or not np.isfinite(matrix).all() or abs(np.linalg.det(matrix)) < 1e-10:
            raise ValueError("보정 좌표로 유효한 평면 변환을 계산할 수 없습니다.")
        projected = _project(image,matrix)
        residual = float(np.max(np.linalg.norm(projected-robot,axis=1)))
        if residual > 2.:
            raise ValueError(f"보정점 오차 {residual:.2f} mm가 2 mm를 넘습니다. 좌표를 확인하세요.")
        # Reject horizon crossings inside the calibrated region.
        denominators = np.column_stack((image,np.ones(len(image)))) @ matrix[2]
        if denominators.min() <= 0 <= denominators.max():
            raise ValueError("보정 영역에 변환 특이점이 있습니다.")
        self.matrix,self.image_points,self.robot_points,self.residual_mm = matrix,image,robot,residual
        return self

    def contains(self, point):
        if self.matrix is None:
            return False
        if len(point)!=2 or not np.isfinite(point).all():
            return False
        hull = cv2.convexHull(self.image_points.astype(np.float32))
        return cv2.pointPolygonTest(hull,tuple(map(float,point)),False)>=0

    def map_point(self, point):
        if self.matrix is None:
            raise ValueError("카메라 좌표 보정을 먼저 완료하세요.")
        if not self.contains(point):
            raise ValueError("대상이 보정 영역 밖에 있습니다.")
        return tuple(map(float,_project([point],self.matrix)[0]))

    def map_detection(self, detection):
        x,y = self.map_point(detection.center_px)
        if detection.method == "color":
            return x,y,0.
        angle = math.radians(detection.yaw_deg)
        point = np.array(detection.center_px)+20*np.array([math.cos(angle),math.sin(angle)])
        end = _project([point],self.matrix)[0]
        yaw = math.degrees(math.atan2(end[1]-y,end[0]-x))
        return x,y,yaw

    def to_dict(self):
        if self.matrix is None:
            raise ValueError("저장할 보정값이 없습니다.")
        return {"version":1,"image_points":self.image_points.tolist(),"robot_points":self.robot_points.tolist(),
                "residual_mm":self.residual_mm,"plane":"tracked feature height; fixed camera"}

    @classmethod
    def from_dict(cls,data):
        if data.get("version") != 1:
            raise ValueError("지원하지 않는 보정 파일입니다.")
        return cls().fit(data["image_points"],data["robot_points"])
