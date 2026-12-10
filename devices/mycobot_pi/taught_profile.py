"""Pinned, offline production bundles for already-tested complete taught routes.

The practice selection is never an order default. Coordinates remain observations;
no Cartesian conversion, sequence composition or robot connection happens here.
"""
import argparse
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re

from factory_v1 import contracts
from factory_v1.common import digest, object_fields, require, spec, text
from .teach_model import FRAME, resolve_sequence, validate_project

MODE = 'taught_joint_v1'
ORDER = ['BODY', 'HEAD', 'LEFT', 'RIGHT']


def bundle_digest(data):
    return digest({key: value for key, value in data.items() if key != 'route_sha256'})


def _require_json_types(data):
    # JSON canonicalization treats tuples as lists. Do not let a type-changing
    # in-memory mutation reuse a structural validation with the same digest.
    pending = [data]
    while pending:
        value = pending.pop()
        kind = type(value)
        if kind is dict:
            require(all(type(key) is str for key in value), '프로필 JSON 키 형식 오류')
            pending.extend(value.values())
        elif kind is list:
            pending.extend(value)
        else:
            require(kind in (str, int, float, bool, type(None)), '프로필 JSON 값 형식 오류')


def sequence_ids(specification):
    """Role mapping only; it does not approve or concatenate individual routes."""
    value = spec(specification)
    return ['BODY', 'HEAD'+value['target_head_id'][1:],
            'ARM'+value['target_arm_l_id'][1:]+'_L',
            'ARM'+value['target_arm_r_id'][1:]+'_R']


def _time(value):
    require(isinstance(value, str), '승인 시각을 확인하세요.')
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise ValueError('시간대가 있는 승인 시각이 필요합니다.')
    require(stamp.tzinfo is not None, '승인 시각에 시간대가 필요합니다.')
    return stamp


class TaughtProfile:
    def __init__(self, data):
        self._data = deepcopy(data)
        self.route_sha256 = bundle_digest(self._data)
        self._validated_digest = None

    @property
    def data(self):
        return deepcopy(self._data)

    @property
    def rework_enabled(self):
        return bool(self._data.get('rework_routes'))

    def _checked_steps(self, program, route, sequence_id):
        steps = resolve_sequence(program, sequence_id)
        require(len(steps) <= 256, '운영 경로는 256단계 이하입니다.')
        raw = route['steps']
        require(raw[0]['kind'] == raw[-1]['kind'] == 'move'
                and raw[0]['pose'] == raw[-1]['pose'] == self._data['standby_pose_id'],
                '운영 경로는 승인한 공통 대기 자세에서 시작하고 끝나야 합니다.')
        limits = self._data['handoff']['empty_gripper_range']
        grips = [row for row in steps if row['kind'] == 'grip']
        require(grips and limits[0] <= grips[-1]['value'] <= limits[1]
                and limits[0] <= grips[-1]['expect_min'] <= grips[-1]['expect_max'] <= limits[1],
                '마지막 집게 동작은 승인한 빈 집게 범위여야 합니다.')
        return steps

    def validate(self, require_approved=True):
        p = self._data
        object_fields(p, ('version', 'execution_mode', 'route_id', 'route_sha256',
                         'source_sha256', 'layout_id', 'approved', 'approval',
                         'frame', 'part_order', 'standby_pose_id', 'standby',
                         'handoff', 'cycle_timeout_seconds', 'orders', 'program'), ('rework_routes',))
        require(type(p['version']) is int and p['version'] == 1 and p['execution_mode'] == MODE,
                '티칭 운영 묶음 형식이 다릅니다.')
        for field in ('route_id', 'layout_id'):
            text(p[field], 100)
        for field in ('source_sha256', 'route_sha256'):
            require(isinstance(p[field], str) and re.fullmatch('[0-9a-f]{64}', p[field]), '경로 해시 오류')
        require(p['route_sha256'] == self.route_sha256, '운영 경로가 변경되었습니다.', 422, 'STALE_CALIBRATION')
        require(type(p['approved']) is bool, '운영 승인 표시 오류')
        if require_approved:
            require(p['approved'], '운영 후보입니다. 실제 경로 검증과 명시적 승인이 필요합니다.', 422, 'STALE_CALIBRATION')
        object_fields(p['approval'], ('approved_by', 'approved_at', 'valid_until', 'evidence'))
        if p['approved']:
            a = p['approval']
            text(a['approved_by'], 100)
            text(a['evidence'], 400)
            approved, expiry = _time(a['approved_at']), _time(a['valid_until'])
            require(approved <= datetime.now(timezone.utc) < expiry,
                    '승인 시각 또는 유효기간을 확인하세요.', 422, 'STALE_CALIBRATION')
        # Status polling shares the UART owner's lock. Revalidating every route
        # here can delay that owner's reads. Cache only successful structure
        # checks; approval/time checks above still run on every call. Hash the
        # current snapshot so even private in-memory edits cannot reuse it.
        current_digest = bundle_digest(p)
        require(current_digest == self.route_sha256,
                '운영 경로가 변경되었습니다.', 422, 'STALE_CALIBRATION')
        _require_json_types(p)
        if current_digest == self._validated_digest:
            return self
        require(p['frame'] == FRAME and all(type(x) is int for x in p['frame'].values()), 'BASE/FLANGE 프레임 오류')
        require(p['part_order'] == ORDER, '몸통 → 머리 → 왼팔 → 오른팔 순서가 필요합니다.')
        require(type(p['cycle_timeout_seconds']) in (int, float) and 1 <= p['cycle_timeout_seconds'] <= 1800,
                '전체 실행 기한은 1~1800초입니다.')
        handoff = p['handoff']
        object_fields(handoff, ('teach_state_path', 'empty_gripper_range'))
        text(handoff['teach_state_path'], 500)
        limits = handoff['empty_gripper_range']
        require(isinstance(limits, list) and len(limits) == 2 and all(type(x) is int for x in limits)
                and 0 <= limits[0] <= limits[1] <= 100, '빈 집게 읽힘 범위 오류')
        program = validate_project(p['program'])
        require(program.get('simulation', False) is False, '모의 티칭 파일은 운영에 사용할 수 없습니다.')
        standby = program['poses'].get(p['standby_pose_id'])
        require(standby is not None, '공통 대기 자세가 없습니다.')
        require(p['standby'] == {k: standby[k] for k in ('angles', 'coords')}, '공통 대기 자세 내용이 다릅니다.')
        require(isinstance(p['orders'], list) and 1 <= len(p['orders']) <= 18, '승인할 주문 조합을 명시하세요.')
        seen = set()
        for entry in p['orders']:
            object_fields(entry, ('spec', 'sequence_id'))
            fingerprint = digest(spec(entry['spec']))
            require(fingerprint not in seen, '주문 조합 매핑이 중복됩니다.')
            seen.add(fingerprint)
            route = program['sequences'].get(entry['sequence_id'])
            require(route is not None and route['part'] is None and route['side'] is None,
                    '검증한 전체 조립 시퀀스를 지정하세요. 부품별 경로를 자동 결합하지 않습니다.')
            self._checked_steps(program, route, entry['sequence_id'])
        reworks = p.get('rework_routes', [])
        require(isinstance(reworks, list) and len(reworks) <= 54, '재작업 경로 목록 형식 오류')
        rework_keys = set()
        for entry in reworks:
            object_fields(entry, ('spec','slot','sequence_id','evidence'))
            order, slot = spec(entry['spec']), entry['slot']
            require(type(slot) is str and slot in contracts.REWORK_SLOTS, '재작업 부위 오류')
            fingerprint = digest(order)
            key = (fingerprint,slot)
            require(fingerprint in seen and key not in rework_keys, '재작업 경로는 승인한 주문·부위마다 한 개입니다.')
            rework_keys.add(key)
            text(entry['evidence'],400)
            text(entry['sequence_id'],160)
            route = program['sequences'].get(entry['sequence_id'])
            side, field = contracts.REWORK_SLOTS[slot]
            code = order[field]
            metadata = (code,None) if slot=='HEAD' else ('A'+code[-1],side)
            require(route is not None and (route['part'],route['side'])==metadata,
                    '재작업 경로의 부품과 방향이 주문의 누락 부위와 다릅니다.')
            self._checked_steps(program, route, entry['sequence_id'])
        self._validated_digest = current_digest
        return self

    def resolve_order(self, specification):
        self.validate()
        wanted = spec(specification)
        entry = next((row for row in self._data['orders'] if row['spec'] == wanted), None)
        require(entry is not None, '검증하지 않은 주문 조합입니다.', 422, 'STALE_CALIBRATION')
        return resolve_sequence(self._data['program'], entry['sequence_id'])

    def validate_command(self, command):
        self.validate()
        contracts.command(command)
        require(command['device_id'] == 'ARM' and command['action'] in ('ASSEMBLE',contracts.REWORK_ACTION),
                'ARM 조립·재작업 명령이 아닙니다.')
        params = command['params']
        require(params.get('execution_mode') == MODE and params.get('route_id') == self._data['route_id']
                and params.get('route_sha256') == self.route_sha256,
                '서버와 ARM의 승인 경로가 다릅니다.', 422, 'STALE_CALIBRATION')
        if command['action']==contracts.REWORK_ACTION:
            self.resolve_rework(params['spec'], params['slot'])
        else:
            self.resolve_order(params['spec'])
        return deepcopy(params['spec'])

    def resolve_rework(self, specification, slot):
        self.validate()
        wanted = spec(specification)
        entry = next((row for row in self._data.get('rework_routes', [])
                      if row['spec']==wanted and row['slot']==slot),None)
        require(entry is not None, '검증한 주문·부위 재작업 경로가 없습니다.',422,'STALE_CALIBRATION')
        return resolve_sequence(self._data['program'],entry['sequence_id'])

    def server_settings(self):
        self.validate(require_approved=False)
        orders = [deepcopy(row['spec']) for row in self._data['orders']]
        settings = dict(execution_mode=MODE, taught_route_id=self._data['route_id'],
                    taught_route_sha256=self.route_sha256,
                    enabled_parts=sorted({code for order in orders for code in order.values()}),
                    allowed_specs=orders)
        if self.rework_enabled:
            settings['allowed_rework'] = [{'spec':deepcopy(row['spec']),'slot':row['slot']}
                                          for row in self._data['rework_routes']]
        return settings


def export_bundle(program_bytes, orders, route_id, layout_id, teach_state_path,
                  *, approved_by=None, valid_until=None, evidence=None, cycle_timeout_seconds=600,
                  rework_routes=None):
    """Export exact full-route references. No default GUI selection or implied approval."""
    program = validate_project(json.loads(program_bytes.decode('utf-8-sig')))
    require(bool(orders), '주문과 전체 시퀀스 매핑이 필요합니다.')
    first = program['sequences'].get(orders[0]['sequence_id'])
    require(first and first['steps'] and first['steps'][0]['kind'] == 'move', '전체 시퀀스의 시작 자세가 없습니다.')
    standby_id = first['steps'][0]['pose']
    standby = program['poses'][standby_id]
    approved = approved_by is not None
    data = dict(version=1, execution_mode=MODE, route_id=route_id, source_sha256=hashlib.sha256(program_bytes).hexdigest(),
                layout_id=layout_id, approved=approved,
                approval=dict(approved_by=approved_by, approved_at=datetime.now(timezone.utc).isoformat() if approved else None,
                              valid_until=valid_until, evidence=evidence),
                frame=deepcopy(FRAME), part_order=ORDER[:], standby_pose_id=standby_id,
                standby={k: deepcopy(standby[k]) for k in ('angles', 'coords')},
                handoff=dict(teach_state_path=teach_state_path, empty_gripper_range=[90, 100]),
                cycle_timeout_seconds=cycle_timeout_seconds, orders=deepcopy(orders), program=deepcopy(program))
    if rework_routes is not None:
        data['rework_routes'] = deepcopy(rework_routes)
    data['route_sha256'] = bundle_digest(data)
    TaughtProfile(data).validate(require_approved=approved)
    return data


def main():
    parser = argparse.ArgumentParser(description='Export mapped taught routes; never connects to hardware')
    parser.add_argument('--program', type=Path, required=True)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument('--sequence', help='One complete sequence, paired with --head/--left/--right')
    selection.add_argument('--orders', type=Path, help='JSON order-map list, including a generated 18-order catalog')
    parser.add_argument('--head', choices=('H1', 'H2'))
    parser.add_argument('--left', choices=('L1', 'L2', 'L3'))
    parser.add_argument('--right', choices=('R1', 'R2', 'R3'))
    parser.add_argument('--route-id', required=True)
    parser.add_argument('--layout-id', required=True)
    parser.add_argument('--teach-state', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--approved-by', help='Explicit production route approval; omitted exports a non-executable candidate')
    parser.add_argument('--valid-until')
    parser.add_argument('--evidence', help='Reference to the exact full-route physical acceptance record')
    parser.add_argument('--rework-routes', type=Path, help='JSON list of tested order/slot/sequence/evidence mappings')
    args = parser.parse_args()
    require(not args.output.exists(), '기존 운영 묶음을 덮어쓰지 않습니다.')
    if args.orders is not None:
        if any(value is not None for value in (args.head, args.left, args.right)):
            parser.error('--orders cannot be combined with --head/--left/--right')
        mapping = json.loads(args.orders.read_text(encoding='utf-8-sig'))
        require(isinstance(mapping, list) and 1 <= len(mapping) <= 18, '주문 매핑은 1~18개 목록이어야 합니다.')
        for entry in mapping:
            object_fields(entry, ('spec', 'sequence_id'))
            spec(entry['spec'])
            text(entry['sequence_id'], 160)
    else:
        if any(value is None for value in (args.head, args.left, args.right)):
            parser.error('--sequence requires --head, --left and --right')
        mapping = [dict(spec=dict(target_head_id=args.head, target_arm_l_id=args.left, target_arm_r_id=args.right),
                        sequence_id=args.sequence)]
    rework_routes = json.loads(args.rework_routes.read_text(encoding='utf-8-sig')) if args.rework_routes else None
    data = export_bundle(args.program.read_bytes(), mapping, args.route_id, args.layout_id, args.teach_state,
                         approved_by=args.approved_by, valid_until=args.valid_until, evidence=args.evidence,
                         rework_routes=rework_routes)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x', encoding='utf-8') as output:
        json.dump(data, output, ensure_ascii=False, indent=2, allow_nan=False)
        output.write('\n')
    print(json.dumps(dict(approved=data['approved'], robot_connected=False,
                         arm=TaughtProfile(data).server_settings()), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
