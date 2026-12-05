"""Offline composition of the nine taught part roles into 18 order candidates.

No robot SDK, connection, execution or production approval is performed here.
Full routes are preserved only through explicit order-to-sequence overrides.
"""
import argparse
from copy import deepcopy
import hashlib
import itertools
import json
from pathlib import Path

try:
    from .teach_model import build_assembly, resolve_sequence, validate_project
except ImportError:  # Direct standalone CLI, including a packaged source ZIP.
    from teach_model import build_assembly, resolve_sequence, validate_project


ROLE_METADATA = {
    'B': ('B', None), 'H1': ('H1', None), 'H2': ('H2', None),
    'L1': ('A1', 'left'), 'L2': ('A2', 'left'), 'L3': ('A3', 'left'),
    'R1': ('A1', 'right'), 'R2': ('A2', 'right'), 'R3': ('A3', 'right'),
}
_BOUNDARY_IDS = {
    'B': 'BODY', 'H1': 'HEAD1', 'H2': 'HEAD2',
    'L1': 'ARM1_L', 'L2': 'ARM2_L', 'L3': 'ARM3_L',
    'R1': 'ARM1_R', 'R2': 'ARM2_R', 'R3': 'ARM3_R',
}
SPEC_FIELDS = ('target_head_id', 'target_arm_l_id', 'target_arm_r_id')
GENERATED_PREFIX = 'CATALOG_V1_'


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _json_bytes(value):
    """The output file encoding, also used for the reported file SHA-256."""
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)+'\n').encode('utf-8')


def _sha(content):
    return hashlib.sha256(content).hexdigest()


def _digest(value):
    return _sha(json.dumps(value, ensure_ascii=False, sort_keys=True,
                           separators=(',', ':'), allow_nan=False).encode('utf-8'))


def _spec(value):
    _require(isinstance(value, dict) and set(value) == set(SPEC_FIELDS), '주문 spec 필드를 확인하세요.')
    wanted = tuple(value[field] for field in SPEC_FIELDS)
    allowed = (('H1', 'H2'), ('L1', 'L2', 'L3'), ('R1', 'R2', 'R3'))
    _require(all(type(code) is str and code in choices for code, choices in zip(wanted, allowed)),
             '주문은 H1~H2 / L1~L3 / R1~R3 조합이어야 합니다.')
    return wanted


def _select_roles(program, roles):
    explicit = {} if roles is None else roles
    _require(isinstance(explicit, dict) and set(explicit) <= set(ROLE_METADATA),
             'roles는 B, H1, H2, L1~L3, R1~R3의 시퀀스 ID 매핑이어야 합니다.')
    selected = {}
    for role, metadata in ROLE_METADATA.items():
        candidates = [key for key, route in program['sequences'].items()
                      if (route['part'], route['side']) == metadata]
        if role in explicit:
            key = explicit[role]
            _require(type(key) is str and key in candidates,
                     role+'에 지정한 시퀀스의 부품/방향이 맞지 않습니다.')
        else:
            _require(len(candidates) == 1,
                     role+'의 부품 경로가 없거나 중복됩니다. roles로 사용할 ID를 명시하세요.')
            key = candidates[0]
        selected[role] = key
    return selected


def _check_route(program, key, standby_id):
    route = program['sequences'][key]
    expanded = resolve_sequence(program, key)
    raw = route['steps']
    _require(raw[0]['kind'] == raw[-1]['kind'] == 'move'
             and raw[0]['pose'] == raw[-1]['pose'] == standby_id,
             key+': 공통 대기 pose ID에서 시작하고 같은 ID로 끝나야 합니다.')
    _require(len(raw) <= 256, key+': 경로는 256단계 이하이어야 합니다.')
    grips = [step for step in raw if step['kind'] == 'grip']
    _require(grips and 90 <= grips[-1]['value'] <= 100
             and 90 <= grips[-1]['expect_min'] <= grips[-1]['expect_max'] <= 100,
             key+': 마지막 집게 명령과 읽힘 범위는 빈 집게 90~100이어야 합니다.')
    return expanded


def compile_catalog(program_bytes, overrides=None, roles=None):
    """Return a detached candidate program and every H/L/R order mapping.

    ``roles`` optionally maps B/H1/H2/L1..L3/R1..R3 to exact source sequence
    IDs. Unspecified roles must have one metadata match. ``overrides`` is a
    list of {spec: {target_head_id, target_arm_l_id, target_arm_r_id},
    sequence_id: ...}; no display name, GUI selection or full-route guessing
    is used. Inputs are never modified, and generated ID collisions fail.
    """
    _require(type(program_bytes) is bytes, 'program_bytes는 UTF-8 파일 바이트여야 합니다.')
    try:
        program = validate_project(json.loads(program_bytes.decode('utf-8-sig')))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError('등록 파일의 UTF-8 JSON 형식을 확인하세요: '+str(exc)) from exc
    _require(program.get('simulation', False) is False, '모의 등록 파일은 운영 후보로 조합하지 않습니다.')
    selected = _select_roles(program, roles)
    body = program['sequences'][selected['B']]['steps']
    _require(body and body[0]['kind'] == 'move', '몸통 경로의 시작 대기 자세가 필요합니다.')
    standby_id = body[0]['pose']
    for key in selected.values():
        _check_route(program, key, standby_id)

    explicit = [] if overrides is None else overrides
    _require(isinstance(explicit, list), 'overrides는 주문 spec과 sequence_id 목록이어야 합니다.')
    override_map = {}
    for entry in explicit:
        _require(isinstance(entry, dict) and set(entry) == {'spec', 'sequence_id'},
                 'override에는 spec과 sequence_id만 지정하세요.')
        wanted = _spec(entry['spec'])
        _require(wanted not in override_map, 'override 주문 조합이 중복됩니다.')
        key = entry['sequence_id']
        _require(type(key) is str and key in program['sequences'], 'override 전체 시퀀스가 없습니다.')
        route = program['sequences'][key]
        _require(route['part'] is None and route['side'] is None,
                 'override에는 부품 경로가 아닌 전체 시퀀스를 지정하세요.')
        _check_route(program, key, standby_id)
        override_map[wanted] = key

    composed = deepcopy(program)
    # build_assembly reserves BODY for its body role. Normalize all nine IDs
    # only in this validation view: a valid source may use BODY for a head and
    # another ID for the body. Never rename/replace the original output routes.
    boundary_view = deepcopy(program)
    boundary_view['sequences'] = {
        _BOUNDARY_IDS[role]: deepcopy(program['sequences'][source])
        for role, source in selected.items()
    }
    boundary_view['assembly'] = dict(head='HEAD1', left='ARM1_L', right='ARM1_R', include_body=True)
    orders, reports = [], []
    for head, left, right in itertools.product(('H1', 'H2'), ('L1', 'L2', 'L3'), ('R1', 'R2', 'R3')):
        wanted = (head, left, right)
        specification = dict(zip(SPEC_FIELDS, wanted))
        parts = [selected[role] for role in ('B', head, left, right)]
        # Validate every selected part transition even if an explicit existing
        # whole route is preserved for this particular order.
        build_assembly(boundary_view, *(_BOUNDARY_IDS[role] for role in wanted), include_body=True)
        if wanted in override_map:
            key, origin = override_map[wanted], 'override'
            sources = [key]
        else:
            key = GENERATED_PREFIX+'_'.join(wanted)
            _require(key not in composed['sequences'], '생성할 시퀀스 ID가 이미 있습니다: '+key)
            raw = [deepcopy(step) for source in parts for step in program['sequences'][source]['steps']]
            composed['sequences'][key] = dict(
                name='주문 조합 · {} · {} · {}'.format(head, left, right),
                part=None, side=None, steps=raw)
            origin, sources = 'generated', parts
        expanded = _check_route(composed, key, standby_id)
        orders.append(dict(spec=deepcopy(specification), sequence_id=key))
        reports.append(dict(
            spec=deepcopy(specification), sequence_id=key, origin=origin,
            source_sequence_ids=sources[:],
            source_sequence_sha256={source: _digest(program['sequences'][source]) for source in sources},
            step_count=len(composed['sequences'][key]['steps']),
            raw_steps_sha256=_digest(composed['sequences'][key]['steps']),
            resolved_steps_sha256=_digest(expanded)))
    validate_project(composed)
    return dict(version=1, approved=False, robot_connected=False,
                source_sha256=_sha(program_bytes), standby_pose_id=standby_id,
                roles=deepcopy(selected), program=composed, orders=orders, routes=reports,
                program_sha256=_sha(_json_bytes(composed)), orders_sha256=_sha(_json_bytes(orders)))


def write_catalog(catalog, output_dir):
    """Write only a new directory; leave existing files and folders untouched."""
    _require(catalog.get('approved') is False and catalog.get('robot_connected') is False,
             '카탈로그는 승인되지 않은 오프라인 후보로만 내보냅니다.')
    output_dir = Path(output_dir)
    report = {key: value for key, value in catalog.items() if key not in ('program', 'orders')}
    files = {
        'composed-program.json': _json_bytes(catalog['program']),
        'order-map.json': _json_bytes(catalog['orders']),
        'report.json': _json_bytes(report),
    }
    _require(_sha(files['composed-program.json']) == catalog.get('program_sha256')
             and _sha(files['order-map.json']) == catalog.get('orders_sha256'),
             '컴파일 후 카탈로그 내용이 변경됐습니다. 다시 컴파일하세요.')
    # Exclusive directory creation also covers a target created during compile.
    output_dir.mkdir(parents=True, exist_ok=False)
    created = []
    try:
        for name, content in files.items():
            path = output_dir/name
            with path.open('xb') as output:
                created.append(path)
                output.write(content)
    except Exception:
        for path in created:
            path.unlink()
        # If another actor added a file, never remove that file or its folder.
        try:
            output_dir.rmdir()
        except OSError:
            pass
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description='Compose 18 taught order candidates; no robot connection or approval')
    parser.add_argument('--program', type=Path, required=True)
    parser.add_argument('--overrides', type=Path, help='JSON list of explicit spec/sequence_id full-route overrides')
    parser.add_argument('--roles', type=Path, help='JSON object mapping B/H1/H2/L1..L3/R1..R3 to sequence IDs')
    parser.add_argument('--output-dir', type=Path, required=True, help='Must be a new directory')
    args = parser.parse_args(argv)
    try:
        overrides = json.loads(args.overrides.read_text(encoding='utf-8-sig')) if args.overrides else None
        roles = json.loads(args.roles.read_text(encoding='utf-8-sig')) if args.roles else None
        result = compile_catalog(args.program.read_bytes(), overrides=overrides, roles=roles)
        write_catalog(result, args.output_dir)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(dict(approved=False, robot_connected=False, order_count=len(result['orders']),
                         generated_count=sum(row['origin'] == 'generated' for row in result['routes']),
                         preserved_count=sum(row['origin'] == 'override' for row in result['routes']),
                         output_dir=str(args.output_dir)), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
