"""Validate unfinished, offline camera teaching records. No device I/O."""
from robot import coords_checked, integer, numbers
from tool_geometry import tool_point


SCHEMA = "observed_calibration_work_in_progress"


def geometry_binding(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("집게 보정 정보가 올바르지 않습니다.")
    reference = coords_checked(value["reference_flange_coords"])
    offset = numbers(value["offset_local_mm"], 3, "집기 중심 오프셋")
    tool_point(reference, offset)
    return {"reference_flange_coords": reference, "offset_local_mm": offset}


def parse_record(data):
    if data.get("schema") != SCHEMA:
        raise ValueError("교시 기록 버전이 다릅니다.")
    binding = geometry_binding(data.get("tool_geometry"))
    if binding is None or data.get("method") != "color" or data.get("yaw_correction") is not False:
        raise ValueError("이 교시 기록은 집게 보정과 색상 중심 인식이 필요합니다.")
    rows = data.get("pairs")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise ValueError("유효한 교시점이 필요합니다.")
    pairs = []
    for row in rows:
        pixel = numbers(row["pixel"], 2, "영상 점")
        xy = numbers(row["robot_xy_mm"], 2, "로봇 XY")
        if any(not 0 <= v <= 16384 for v in pixel) or any(abs(v) > 281.45 for v in xy):
            raise ValueError("교시점이 입력 범위를 벗어났습니다.")
        pairs.append([pixel, xy])
    return {"binding": binding, "pairs": pairs,
            "camera_index": integer(data["camera_index"], 0, 20, "카메라 번호"),
            "open_value": integer(data["gripper_open"], 0, 100, "집게 열기"),
            "close_value": integer(data["gripper_close"], 0, 100, "집게 닫기")}
