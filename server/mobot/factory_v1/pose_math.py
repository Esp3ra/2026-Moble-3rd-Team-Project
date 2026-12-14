"""Pure six-axis pose math shared by PC calibration and the ARM device."""
import math
from datetime import datetime, timezone
import numpy as np
from .common import require, utc

AXES = ('x_mm', 'y_mm', 'z_mm', 'rx_deg', 'ry_deg', 'rz_deg')

def vector(value):
    require(isinstance(value, list) and len(value) == 6 and all(
        type(x) in (int, float) and math.isfinite(x) for x in value), '유한한 6축 좌표가 필요합니다.')
    return list(value)


def rotation(pose):
    x, y, z = map(math.radians, pose[3:])
    cx, sx, cy, sy, cz, sz = math.cos(x), math.sin(x), math.cos(y), math.sin(y), math.cos(z), math.sin(z)
    return np.array([[cz*cy, cz*sy*sx-sz*cx, cz*sy*cx+sz*sx],
                     [sz*cy, sz*sy*sx+cz*cx, sz*sy*cx-cz*sx], [-sy, cy*sx, cy*cx]])


def errors(a, b):
    distance = float(np.linalg.norm(np.array(a[:3])-b[:3]))
    cosine = (float(np.trace(rotation(a).T @ rotation(b)))-1)/2
    return distance, math.degrees(math.acos(max(-1., min(1., cosine))))


def age_ms(stamp):
    utc(stamp)
    return (datetime.now(timezone.utc)-datetime.fromisoformat(stamp.replace('Z', '+00:00'))).total_seconds()*1000


def transform(pose):
    pose = vector(pose)
    result = np.eye(4)
    result[:3, :3] = rotation(pose)
    result[:3, 3] = pose[:3]
    return result


def coordinates(matrix):
    r = matrix[:3, :3]
    y = math.atan2(-r[2, 0], math.hypot(r[0, 0], r[1, 0]))
    if abs(math.cos(y)) > 1e-8:
        x, z = math.atan2(r[2, 1], r[2, 2]), math.atan2(r[1, 0], r[0, 0])
    else:
        x, z = math.atan2(-r[1, 2], r[1, 1]), 0.
    return [*map(float, matrix[:3, 3]), *map(math.degrees, (x, y, z))]
