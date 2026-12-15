"""Offline flange/tool geometry for camera teaching; never controls hardware.

myCobot reports base-frame flange XYZ and roll/pitch/yaw in degrees.
Rotation is Rz(yaw) @ Ry(pitch) @ Rx(roll), matching pymycobot.tool_coords.
The measured offset is flange-local XYZ in mm. An on-axis gripper can use
[0, 0, measured_length]; a side-mounted tool needs all three measured offsets.
"""
import math


def _vector(values, length, label):
    try:
        values = list(values)
    except TypeError as exc:
        raise ValueError(f'{label}: {length}개 숫자가 필요합니다.') from exc
    if len(values) != length or any(isinstance(v, bool) for v in values):
        raise ValueError(f'{label}: {length}개 숫자가 필요합니다.')
    try:
        values = [float(v) for v in values]
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{label}: 유효한 숫자가 필요합니다.') from exc
    if not all(math.isfinite(v) for v in values):
        raise ValueError(f'{label}: 유한한 숫자가 필요합니다.')
    return values


def _rotated_offset(coords, offset_mm):
    x, y, z = _vector(offset_mm, 3, '집기 중심 오프셋 mm')
    if math.sqrt(x*x+y*y+z*z) > 300:
        raise ValueError('집기 중심 오프셋이 300mm를 넘습니다. 단위를 확인하세요.')
    rx, ry, rz = (math.radians(v) for v in coords[3:])
    # Apply the local X, Y and Z rotations in that order.
    y, z = math.cos(rx)*y-math.sin(rx)*z, math.sin(rx)*y+math.cos(rx)*z
    x, z = math.cos(ry)*x+math.sin(ry)*z, -math.sin(ry)*x+math.cos(ry)*z
    x, y = math.cos(rz)*x-math.sin(rz)*y, math.sin(rz)*x+math.cos(rz)*y
    return [x, y, z]


def tool_point(flange_coords, offset_mm):
    """Return the gripping center in the base frame, without sending motion."""
    coords = _vector(flange_coords, 6, '플랜지 좌표')
    return [a+b for a, b in zip(coords[:3], _rotated_offset(coords, offset_mm))]


def normalize_taught_pose(reference_coords, taught_coords, offset_mm):
    """Equivalent flange pose with the reference orientation and same tool point.

    Use returned XY as a calibration pair only when the operator aligned the
    gripping center with the SAME tracked object feature. Check height and
    independent validation points separately. This is NOT a motion command,
    reachability/collision check, or permission to execute the returned pose.
    A calibration built this way is tied to the reference orientation/offset.
    """
    reference = _vector(reference_coords, 6, '기준 플랜지 좌표')
    taught = _vector(taught_coords, 6, '교시 플랜지 좌표')
    point = tool_point(taught, offset_mm)
    reference_offset = _rotated_offset(reference, offset_mm)
    return [a-b for a, b in zip(point, reference_offset)] + reference[3:]


def teaching_plane_error(reference_coords, current_coords, offset_mm):
    """Reported TCP height/orientation difference; not table-height metrology."""
    reference = _vector(reference_coords, 6, '높이 기준 자세')
    current = _vector(current_coords, 6, '현재 자세')
    dz = tool_point(current, offset_mm)[2] - tool_point(reference, offset_mm)[2]
    da = max(abs((b-a+180.) % 360.-180.) for a, b in zip(reference[3:], current[3:]))
    return dz, da


def fixed_height_xy_target(reference_coords, current_coords, offset_mm, dx, dy):
    """One small base-frame XY step, with the saved TCP Z and orientation.

    Refuse a distant/raised starting pose: an XY button must not silently
    become a descent or a wrist reorientation. No motion is performed here.
    """
    reference = _vector(reference_coords, 6, '높이 기준 자세')
    current = _vector(current_coords, 6, '현재 자세')
    dx, dy = _vector([dx, dy], 2, 'XY 이동량 mm')
    if (dx == 0) == (dy == 0) or not 0 < math.hypot(dx, dy) <= 5:
        raise ValueError('X 또는 Y 한 축만 0 초과 5mm 이하로 이동하세요.')
    dz, da = teaching_plane_error(reference, current, offset_mm)
    if abs(dz) > 2 or da > 2:
        raise ValueError(f'높이/기울기 기준과 차이가 큽니다 (Z {dz:+.2f}mm, 방향 {da:.2f}°). '
                         '먼저 관절 미세조정으로 기준 자세 가까이 맞추세요.')
    point = tool_point(current, offset_mm)
    point[0] += dx
    point[1] += dy
    point[2] = tool_point(reference, offset_mm)[2]
    shift = _rotated_offset(reference, offset_mm)
    return [a-b for a, b in zip(point, shift)] + reference[3:]
