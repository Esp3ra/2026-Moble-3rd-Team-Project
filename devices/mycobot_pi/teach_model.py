"""Offline recipe storage for taught joint poses and assembly sequences.

This module never imports a robot SDK, opens a camera or executes a recipe.
Coordinates are retained as observations; movement replays saved joint angles.
"""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import uuid


FRAME = {'reference_frame': 0, 'end_type': 0, 'fresh_mode': 0}
JOINT_LIMITS = ((-168, 168), (-140, 140), (-150, 150),
                (-150, 150), (-155, 160), (-180, 180))
PARTS = {'B': '몸통', 'H1': '머리 1', 'H2': '머리 2',
         'A1': '팔 1', 'A2': '팔 2', 'A3': '팔 3'}
SEQUENCE_LABELS = {'BODY': '몸통 집기·놓기', 'HEAD1': '머리 1 장착', 'HEAD2': '머리 2 장착',
                   'ARM1_L': '팔 1 왼쪽 장착', 'ARM1_R': '팔 1 오른쪽 장착',
                   'ARM2_L': '팔 2 왼쪽 장착', 'ARM2_R': '팔 2 오른쪽 장착',
                   'ARM3_L': '팔 3 왼쪽 장착', 'ARM3_R': '팔 3 오른쪽 장착',
                   'COMMON': '공통 대기·복귀'}


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _text(value, field):
    _require(isinstance(value, str) and bool(value.strip()) and len(value) <= 160
             and not any(x in value for x in ('\x00', '\n', '\r')), field+'을 확인하세요.')
    return value


def _number(value, low, high, field, integer=False):
    allowed = (int,) if integer else (int, float)
    _require(type(value) in allowed and low <= value <= high and math.isfinite(value),
             field+' 범위를 확인하세요: '+str(low)+'~'+str(high))
    return value


def _six(value, field, bounds):
    _require(isinstance(value, (list, tuple)) and len(value) == 6, field+'은 숫자 6개여야 합니다.')
    for index, (number, limits) in enumerate(zip(value, bounds)):
        _number(number, limits[0], limits[1], field+' '+str(index+1))
    return value


def _angles(value):
    return _six(value, '관절 각도', JOINT_LIMITS)


def _coords(value):
    return _six(value, '실측 좌표', ((-1000, 1000),)*3+((-180, 180),)*3)


def new_project():
    sequences = {}
    for key, name in SEQUENCE_LABELS.items():
        if key == 'BODY':
            part, side = 'B', None
        elif key.startswith('HEAD'):
            part, side = 'H'+key[-1], None
        elif key.startswith('ARM'):
            part, side = 'A'+key[3], 'left' if key.endswith('_L') else 'right'
        else:
            part, side = None, None
        sequences[key] = {'name': name, 'part': part, 'side': side, 'steps': []}
    return {'version': 1, 'simulation': False, 'robot': {'model': 'myCobot280', 'frame': dict(FRAME)},
            'poses': {}, 'sequences': sequences,
            'assembly': {'head': 'HEAD1', 'left': 'ARM1_L', 'right': 'ARM1_R', 'include_body': True}}


def validate_step(step, expanded=False):
    _require(isinstance(step, dict), '동작 항목은 객체여야 합니다.')
    kind = step.get('kind')
    _require(kind in ('move', 'grip', 'wait'), '지원하지 않는 동작 종류입니다.')
    if kind == 'move':
        _number(step.get('speed'), 1, 100, '이동 속도', integer=True)
        if expanded:
            _text(step.get('label'), '위치 이름')
            _angles(step.get('angles'))
            _coords(step.get('coords'))
        else:
            _text(step.get('pose'), '저장 위치 ID')
    elif kind == 'grip':
        _text(step.get('label'), '집게 동작 이름')
        for key, name in (('value', '집게 요청값'), ('expect_min', '집게 확인 최솟값'),
                          ('expect_max', '집게 확인 최댓값')):
            _number(step.get(key), 0, 100, name, integer=True)
        _number(step.get('speed'), 1, 100, '집게 속도', integer=True)
        _require(step['expect_min'] <= step['expect_max'], '집게 확인 최솟값이 최댓값보다 큽니다.')
    else:
        _text(step.get('label'), '대기 동작 이름')
        _number(step.get('seconds'), 0, 30, '대기 시간(초)')
    return step


def _validate_pose(point):
    _require(isinstance(point, dict), '저장 위치 항목의 형식이 잘못됐습니다.')
    _text(point.get('name'), '위치 이름')
    _angles(point.get('angles'))
    _coords(point.get('coords'))
    _number(point.get('gripper'), 0, 100, '저장한 집게 값', integer=True)
    timestamp = point.get('recorded_at')
    _text(timestamp, '위치 저장 시각')
    try:
        when = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
    except ValueError:
        raise ValueError('위치 저장 시각은 시간대가 있는 ISO 형식이어야 합니다.')
    _require(when.tzinfo is not None, '위치 저장 시각에 시간대가 필요합니다.')


def _route_role(data, key, allowed_parts, side, field):
    _text(key, field)
    route = data['sequences'].get(key)
    _require(route is not None, field+' 시퀀스가 없습니다: '+key)
    _require(route['part'] in allowed_parts and route['side'] == side,
             field+'의 부품 또는 장착 방향이 맞지 않습니다.')


def validate_project(data):
    _require(isinstance(data, dict) and type(data.get('version')) is int and data['version'] == 1,
             '지원하지 않는 조립 파일 형식입니다.')
    _require(type(data.get('simulation', False)) is bool, '모의 실행 파일 표시를 확인하세요.')
    robot = data.get('robot')
    _require(isinstance(robot, dict) and robot.get('model') == 'myCobot280', '로봇 모델이 다릅니다.')
    frame = robot.get('frame')
    _require(isinstance(frame, dict) and frame == FRAME
             and all(type(x) is int for x in frame.values()), 'BASE/FLANGE/보간 모드 저장 파일이 아닙니다.')
    poses, sequences = data.get('poses'), data.get('sequences')
    _require(isinstance(poses, dict) and isinstance(sequences, dict), '위치·시퀀스 목록의 형식이 잘못됐습니다.')
    for key, point in poses.items():
        _text(key, '위치 ID')
        _validate_pose(point)
    for key, route in sequences.items():
        _text(key, '시퀀스 ID')
        _require(isinstance(route, dict), '시퀀스 항목의 형식이 잘못됐습니다.')
        _text(route.get('name'), '시퀀스 이름')
        part, side = route.get('part'), route.get('side')
        _require(part is None or type(part) is str and part in PARTS, '등록되지 않은 부품 종류입니다.')
        _require(side in (None, 'left', 'right'), '장착 방향은 왼쪽·오른쪽 중 하나여야 합니다.')
        _require((part in ('A1', 'A2', 'A3') and side in ('left', 'right')) or
                 (part not in ('A1', 'A2', 'A3') and side is None), '부품과 장착 방향이 맞지 않습니다.')
        steps = route.get('steps')
        _require(isinstance(steps, list), '시퀀스 동작 목록이 잘못됐습니다.')
        for step in steps:
            validate_step(step)
            if step['kind'] == 'move':
                _require(step['pose'] in poses, '시퀀스에서 사용하는 저장 위치가 없습니다: '+step['pose'])
    selection = data.get('assembly')
    _require(isinstance(selection, dict) and type(selection.get('include_body')) is bool,
             '조립 선택 설정을 확인하세요.')
    _route_role(data, selection.get('head'), ('H1', 'H2'), None, '머리')
    _route_role(data, selection.get('left'), ('A1', 'A2', 'A3'), 'left', '왼팔')
    _route_role(data, selection.get('right'), ('A1', 'A2', 'A3'), 'right', '오른팔')
    if selection['include_body']:
        _route_role(data, 'BODY', ('B',), None, '몸통')
    return data


def _project_bytes(path):
    try:
        return Path(path).read_bytes()
    except FileNotFoundError:
        return None


def _revision(content):
    return None if content is None else hashlib.sha256(content).hexdigest()


def project_revision(path):
    """Fingerprint the exact on-disk bytes; None means the file is absent."""
    return _revision(_project_bytes(path))


def load_project_snapshot(path):
    """Read data and its revision together so a later save can detect changes."""
    content = _project_bytes(path)
    if content is None:
        return new_project(), None
    try:
        data = json.loads(content.decode('utf-8-sig'))
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise ValueError('조립 파일을 읽을 수 없습니다. 기존 파일과 .bak 백업을 보존하세요: '+str(exc))
    return validate_project(data), _revision(content)


def load_project(path):
    return load_project_snapshot(path)[0]


def _atomic_bytes(path, content):
    descriptor, temporary = tempfile.mkstemp(prefix=path.name+'.', suffix='.tmp', dir=str(path.parent))
    try:
        with os.fdopen(descriptor, 'wb') as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


_UNCHECKED_REVISION = object()


def save_project(path, data, *, expected_revision=_UNCHECKED_REVISION):
    """Atomically save, optionally refusing to replace an externally edited file.

    Existing non-editor callers can omit the revision. Editors pass the revision
    returned by load_project_snapshot/save_project, including None for new files.
    The exclusive sidecar serializes this check and replacement across editors.
    """
    validate_project(data)
    try:
        content = (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)+'\n').encode('utf-8')
    except (ValueError, TypeError) as exc:
        raise ValueError('저장할 수 없는 값이 있습니다: '+str(exc))
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = Path(str(path)+'.lock')
    try:
        descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise ValueError('다른 창에서 저장 중이거나 이전 저장 잠금이 남아 있습니다. 파일을 확인한 뒤 다시 저장하세요.')
    try:
        os.close(descriptor)
        previous = _project_bytes(path)
        if expected_revision is not _UNCHECKED_REVISION and _revision(previous) != expected_revision:
            raise ValueError('등록 파일이 외부에서 변경되거나 삭제됐습니다. 실행하지 않았습니다. 파일을 다시 열거나 다른 이름으로 저장하세요.')
        if previous != content:
            if previous is not None:
                _atomic_bytes(Path(str(path)+'.bak'), previous)
            _atomic_bytes(path, content)
        return _revision(content)
    finally:
        lock_path.unlink()


def save_pose(data, name, snapshot, pose_id=None):
    validate_project(data)
    _text(name, '위치 이름')
    _require(isinstance(snapshot, dict), '현재 위치 응답이 없습니다.')
    if pose_id is not None:
        _text(pose_id, '위치 ID')
        _require(pose_id in data['poses'], '갱신할 저장 위치가 없습니다.')
    point = {'name': name.strip(), 'angles': deepcopy(snapshot.get('angles')),
             'coords': deepcopy(snapshot.get('coords')), 'gripper': snapshot.get('gripper'),
             'recorded_at': datetime.now(timezone.utc).isoformat()}
    _validate_pose(point)
    key = pose_id or uuid.uuid4().hex
    data['poses'][key] = point
    return key


def resolve_sequence(data, sequence_id):
    validate_project(data)
    _text(sequence_id, '시퀀스 ID')
    route = data['sequences'].get(sequence_id)
    _require(route is not None, '시퀀스가 없습니다: '+sequence_id)
    _require(bool(route['steps']), '아직 동작을 등록하지 않은 시퀀스입니다: '+route['name'])
    _require(route['steps'][0]['kind'] == 'move', '시퀀스의 첫 동작은 저장 위치 이동이어야 합니다: '+route['name'])
    expanded = []
    for step in route['steps']:
        if step['kind'] == 'move':
            point = data['poses'][step['pose']]
            row = {'kind': 'move', 'label': point['name'], 'angles': deepcopy(point['angles']),
                   'coords': deepcopy(point['coords']), 'speed': step['speed']}
        else:
            row = deepcopy(step)
        validate_step(row, expanded=True)
        expanded.append(row)
    return expanded


def build_assembly(data, head, left, right, include_body=True):
    validate_project(data)
    _require(type(include_body) is bool, '몸통 포함 여부를 확인하세요.')
    _route_role(data, head, ('H1', 'H2'), None, '머리')
    _route_role(data, left, ('A1', 'A2', 'A3'), 'left', '왼팔')
    _route_role(data, right, ('A1', 'A2', 'A3'), 'right', '오른팔')
    keys = (['BODY'] if include_body else [])+[head, left, right]
    result = []
    previous_end, previous_key = None, None
    for key in keys:
        if key == 'BODY':
            _route_role(data, key, ('B',), None, '몸통')
        steps = resolve_sequence(data, key)
        start = steps[0]
        if previous_end is not None:
            joint_error = max(abs(a-b) for a,b in zip(previous_end['angles'],start['angles']))
            xyz_error = math.sqrt(sum((a-b)**2 for a,b in zip(previous_end['coords'][:3],start['coords'][:3])))
            rpy_error = max(abs((a-b+180) % 360-180)
                            for a,b in zip(previous_end['coords'][3:],start['coords'][3:]))
            _require(joint_error <= 3 and xyz_error <= 3 and rpy_error <= 3,
                     '시퀀스 연결 위치가 다릅니다: '+data['sequences'][previous_key]['name']+' → '+data['sequences'][key]['name']+
                     '. 공통 대기 자세로 끝내고 다음 시퀀스도 같은 자세에서 시작하세요.')
        result.extend(steps)
        previous_end = next(step for step in reversed(steps) if step['kind'] == 'move')
        previous_key = key
    return result
