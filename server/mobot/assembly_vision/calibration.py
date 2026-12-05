"""CAM2 black rectangular body marker -> existing six-point PoseSet contract.

Uses measured intrinsics, camera-to-base registration and marker-to-grip offsets.
No hard-coded image scale, robot pose, camera device index or stock layout.
"""
import json
import os
from pathlib import Path

import cv2
import numpy as np
from factory_v1.common import require, identifier
from factory_v1.assembly_parts import enabled_parts, require_enabled_order
from factory_v1.pose_math import AXES, age_ms, errors, transform, coordinates, vector
from .evidence import image_file


def rigid(value):
    m = np.asarray(value, dtype=float)
    require(m.shape == (4, 4) and np.isfinite(m).all() and np.allclose(m[3], [0, 0, 0, 1])
            and np.allclose(m[:3, :3].T @ m[:3, :3], np.eye(3), atol=1e-5)
            and abs(np.linalg.det(m[:3, :3])-1) < 1e-5, '실측 강체 변환이 필요합니다.', 422, 'STALE_CALIBRATION')
    return m


class Locator:
    def __init__(self, calibration, arm_profile, directory):
        self.c, self.arm, self.directory = calibration, arm_profile, Path(directory)
        c = calibration
        require(arm_profile.get('approved') is True and arm_profile.get('full_route_verified') is True
                and age_ms(arm_profile['valid_until']) < 0, 'ARM 실측 프로필을 확인하세요.', 422, 'STALE_CALIBRATION')
        require(c.get('approved') is True and c.get('calibration_id') == arm_profile['calibration_id'] and age_ms(c['valid_until']) < 0,
                'CAM2-로봇 베이스 실측 승인이 필요합니다.', 422, 'STALE_CALIBRATION')
        active = enabled_parts(arm_profile)
        require(isinstance(c.get('marker_to_grip'), dict) and set(active) <= set(c['marker_to_grip'])
                and isinstance(arm_profile.get('parts'), dict) and set(active) <= set(arm_profile['parts']),
                '준비된 부품의 공급 위치와 장착 변환을 등록하세요.', 422, 'STALE_CALIBRATION')
        for code in active: vector(c['marker_to_grip'][code])
        self.base_from_camera = rigid(c['base_from_camera'])
        self.k = np.asarray(c['camera_matrix'], dtype=float)
        self.dist = np.asarray(c['distortion'], dtype=float)
        require(self.k.shape == (3, 3) and np.isfinite(self.k).all() and self.k[0, 0] > 0 and self.k[1, 1] > 0 and np.isfinite(self.dist).all(), '카메라 내부 보정 오류')
        w, h = c['marker_size_mm']
        require(w > 0 and h > 0, '몸통 검은 마커의 실측 폭·높이가 필요합니다.')
        self.object_points = np.array([[-w/2, -h/2, 0], [w/2, -h/2, 0], [w/2, h/2, 0], [-w/2, h/2, 0]], dtype=np.float64)
        require(bool(c.get('anchors')), 'CAM2 고정 배경 기준이 필요합니다.')
        self.anchors = [(row, image_file(self.directory/row['template'])) for row in c['anchors']]

    def marker(self, frame):
        c = self.c
        require(list(frame.shape[1::-1]) == c['image_size'], 'CAM2 크기가 달라졌습니다.', 422, 'STALE_CALIBRATION')
        for row, template in self.anchors:
            x, y, w, h = row['roi']
            patch = frame[y:y+h, x:x+w]
            require(patch.shape == template.shape and float(np.std(template)) >= 8 and float(np.std(patch)) >= 8
                    and float(cv2.matchTemplate(patch, template, cv2.TM_CCOEFF_NORMED)[0, 0]) >= c['anchor_min_score'],
                    'CAM2 위치·배경이 달라졌습니다.', 422, 'STALE_CALIBRATION')
        x, y, w, h = c['body_marker_roi']
        gray = cv2.cvtColor(frame[y:y+h, x:x+w], cv2.COLOR_BGR2GRAY)
        _, binary = cv2.threshold(gray, c['black_threshold'], 255, cv2.THRESH_BINARY_INV)
        contours, _ = cv2.findContours(binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        candidates = []
        for contour in contours:
            quad = cv2.approxPolyDP(contour, .02*cv2.arcLength(contour, True), True)
            if len(quad) != 4 or not cv2.isContourConvex(quad): continue
            area = abs(cv2.contourArea(quad))
            if not c['marker_area_px'][0] <= area <= c['marker_area_px'][1]: continue
            points = quad[:, 0, :].astype(np.float64)+[x, y]
            # Sort around center, then anchor top-left. Reversed/rotated detections
            # must still pass the measured 3D pose prior below.
            center = points.mean(axis=0)
            points = points[np.argsort(np.arctan2(points[:, 1]-center[1], points[:, 0]-center[0]))]
            points = np.roll(points, -int(np.argmin(points.sum(axis=1))), axis=0)
            candidates.append(points)
        require(len(candidates) == 1, '몸통 마커가 없거나 여러 개입니다.', 422, 'STALE_CALIBRATION')
        return self.pose_from_corners(candidates[0])

    def pose_from_corners(self, points):
        c = self.c
        count, rotations, translations, _ = cv2.solvePnPGeneric(self.object_points, np.asarray(points, dtype=np.float64), self.k, self.dist, flags=cv2.SOLVEPNP_IPPE)
        solutions = []
        for rvec, tvec in zip(rotations, translations):
            if float(tvec[2, 0]) <= 0: continue
            projected, _ = cv2.projectPoints(self.object_points, rvec, tvec, self.k, self.dist)
            error = float(np.sqrt(np.mean(np.sum((projected[:, 0]-points)**2, axis=1))))
            camera_from_marker = np.eye(4)
            camera_from_marker[:3, :3] = cv2.Rodrigues(rvec)[0]
            camera_from_marker[:3, 3] = tvec[:, 0]
            base_from_marker = self.base_from_camera @ camera_from_marker
            d, a = errors(coordinates(base_from_marker), c['marker_reference_pose'])
            if error <= c['max_reprojection_px'] and d <= c['max_body_shift_mm'] and a <= c['max_body_angle_deg']:
                solutions.append((error, base_from_marker))
        require(bool(solutions), '실측 범위에서 몸통 자세를 구할 수 없습니다.', 422, 'STALE_CALIBRATION')
        solutions.sort(key=lambda item: item[0])
        if len(solutions) > 1 and solutions[1][0]-solutions[0][0] < .2:
            d, a = errors(coordinates(solutions[0][1]), coordinates(solutions[1][1]))
            require(d < .1 and a < .1, '마커 자세가 두 가지로 해석됩니다.', 422, 'STALE_CALIBRATION')
        return solutions[0][1]

    def locate(self, specification, frame, captured_at):
        require_enabled_order(self.arm, specification)
        require(0 <= age_ms(captured_at) <= self.arm['pose_max_age_ms'], 'CAM2 프레임이 오래됐습니다.', 422, 'STALE_CALIBRATION')
        body = self.marker(frame)
        points = {}
        for part, key in {'HEAD': 'target_head_id', 'LEFT': 'target_arm_l_id', 'RIGHT': 'target_arm_r_id'}.items():
            code = specification[key]
            recipe = self.arm['parts'][code]
            require(recipe.get('approved') is True and recipe.get('supply_slot'), '부품 공급 칸을 등록하세요.', 422, 'STALE_CALIBRATION')
            pick = vector(recipe['pick'])
            place = coordinates(body @ transform(self.c['marker_to_grip'][code]))
            d, a = errors(place, recipe['place_reference'])
            require(d <= self.arm['placement_shift_mm'] and a <= self.arm['placement_angle_deg'], '장착 보정 범위를 벗어났습니다.', 422, 'STALE_CALIBRATION')
            for suffix, position in (('pick', pick), ('place', place)):
                require(all(self.arm['bounds'][key][0] <= value <= self.arm['bounds'][key][1] for key, value in zip(AXES, position)), '로봇 작업 공간 밖입니다.', 422, 'STALE_CALIBRATION')
                points[part.lower()+'_'+suffix] = dict(frame='ROBOT_BASE', tool_frame='GRIP_CENTER',
                    calibration_id=self.c['calibration_id'], captured_at=captured_at, **dict(zip(AXES, position)))
        return dict(spec=dict(specification), points=points)


def locate_assembly(*, cycle_id, spec, calibration_id, camera_id, frame, frame_id, captured_at):
    identifier(cycle_id)
    require(camera_id == 'cam2' and isinstance(frame_id, str) and bool(frame_id), 'CAM2 프레임이 필요합니다.')
    filename = os.environ.get('MOBOT_ASSEMBLY_CALIBRATION')
    require(bool(filename), 'CAM2 실측 프로필 경로를 등록하세요.', 422, 'STALE_CALIBRATION')
    path = Path(filename)
    calibration = json.loads(path.read_text(encoding='utf-8-sig'))
    require(calibration.get('calibration_id') == calibration_id, '서버 보정 ID가 다릅니다.', 422, 'STALE_CALIBRATION')
    arm_path = Path(calibration['arm_profile_path'])
    if not arm_path.is_absolute(): arm_path = path.parent/arm_path
    arm = json.loads(arm_path.read_text(encoding='utf-8-sig'))
    return Locator(calibration, arm, path.parent).locate(spec, frame, captured_at)
