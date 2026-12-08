"""Order recipes in ROBOT_BASE/GRIP_CENTER; no substitute parts or guessed poses."""
import copy
import math

import numpy as np
from factory_v1 import contracts
from factory_v1.common import require
from factory_v1.assembly_parts import IDS, enabled_parts, require_enabled_order
from factory_v1.pose_math import AXES, vector, errors, age_ms, transform, coordinates

SLOTS = {'HEAD': 'target_head_id', 'LEFT': 'target_arm_l_id', 'RIGHT': 'target_arm_r_id'}
# Order IDs retain the attachment side. Only L1/R1 physical equivalence has
# been confirmed; matching numbers alone do not authorize other shared bins.
PHYSICAL_IDS = {code: ('ARM1' if code in ('L1', 'R1') else code) for code in IDS}
PICK_FIELDS = ('pick', 'to_pick', 'pick_exit', 'open_value', 'close_value', 'held_range')


class Profile:
    """Private taught calibration. Example values never establish approval."""
    def __init__(self, data):
        self.data = copy.deepcopy(data)

    def validate(self):
        p = self.data
        require(p.get('approved') is True and p.get('full_route_verified') is True,
                '전체 팔·배선·카메라 여유를 검증한 실측 프로필이 필요합니다.', 422, 'STALE_CALIBRATION')
        require(isinstance(p.get('calibration_id'), str) and p['calibration_id'], '보정 ID가 필요합니다.')
        require(age_ms(p['valid_until']) < 0, '실측 프로필 유효 기간이 지났습니다.', 422, 'STALE_CALIBRATION')
        require(contracts.valid_order(p.get('part_order')), '검증된 장착 순서가 필요합니다.')
        for key in ('pose_max_age_ms', 'move_timeout_s', 'grip_timeout_s', 'placement_timeout_s',
                    'position_tolerance_mm', 'angle_tolerance_deg', 'max_segment_mm',
                    'max_segment_deg', 'placement_shift_mm', 'placement_angle_deg'):
            require(type(p.get(key)) in (int, float) and math.isfinite(p[key]) and p[key] > 0, '프로필 수치 오류: '+key)
        for key in ('speed', 'gripper_speed'):
            require(type(p.get(key)) is int and 1 <= p[key] <= 10, '최초 조립 속도는 1~10입니다.')
        require(set(p.get('bounds', {})) == set(AXES), '6축 작업 공간을 등록하세요.')
        for limits in p['bounds'].values():
            require(isinstance(limits, list) and len(limits) == 2 and all(type(x) in (int, float) and math.isfinite(x) for x in limits) and limits[0] < limits[1], '작업 공간 범위 오류')
        self.check_point(p['standby'])
        vector(p['tool_reference'])
        active = enabled_parts(p)
        require(isinstance(p.get('parts'), dict) and set(active) <= set(p['parts']) <= set(IDS),
                '준비된 주문 부품의 위치를 모두 등록하세요.', 422, 'STALE_CALIBRATION')
        for code in active:
            recipe = p['parts'][code]
            require(isinstance(recipe, dict), '부품 설정 오류: '+code, 422, 'STALE_CALIBRATION')
            require(recipe.get('approved') is True and isinstance(recipe.get('supply_slot'), str) and recipe['supply_slot'], '배치·검증되지 않은 부품: '+code, 422, 'STALE_CALIBRATION')
            for key in ('pick', 'place_reference'): self.check_point(recipe[key])
            for key in ('to_pick', 'pick_exit', 'to_place', 'place_exit', 'to_standby'):
                require(isinstance(recipe.get(key), list) and bool(recipe[key]), '경유점이 필요합니다: '+code+'/'+key)
                for point in recipe[key]: self.check_point(point)
            require(recipe['to_standby'][-1] == p['standby'], '부품 작업은 검증 대기 자세에서 끝나야 합니다.')
            for key in ('open_value', 'close_value'):
                require(type(recipe.get(key)) is int and 0 <= recipe[key] <= 100, '집게 요청값 오류')
            limits = recipe.get('held_range')
            require(isinstance(limits, list) and len(limits) == 2 and all(type(x) is int for x in limits)
                    and 0 <= recipe['close_value'] < limits[0] <= limits[1] < recipe['open_value'] <= 100,
                    '빈 집게 닫힘과 구별되는 실측 파지 범위가 필요합니다.')
        sources = {}
        for code in active:
            recipe = p['parts'][code]
            slot = recipe['supply_slot']
            if slot in sources:
                other_code, other = sources[slot]
                require(PHYSICAL_IDS[code] == PHYSICAL_IDS[other_code],
                        '동일 부품으로 확인되지 않은 종류끼리는 공급 칸을 공유할 수 없습니다.')
                require(all(recipe[key] == other[key] for key in PICK_FIELDS),
                        '공용 공급 칸의 집기 위치·경로·파지 설정이 서로 다릅니다: '+slot,
                        422, 'STALE_CALIBRATION')
            else:
                sources[slot] = (code, recipe)
        for code in active: self.paths(code, p['parts'][code]['place_reference'])
        return self

    def check_point(self, point):
        point = vector(point)
        require(all(self.data['bounds'][key][0] <= value <= self.data['bounds'][key][1]
                    for key, value in zip(AXES, point)), '승인 작업 공간 밖입니다.', 422, 'STALE_CALIBRATION')
        return point

    def check_pose(self, pose, fresh=True):
        contracts.validate_pose(pose)
        require(pose['calibration_id'] == self.data['calibration_id'], '보정 ID 불일치', 422, 'STALE_CALIBRATION')
        if fresh: require(0 <= age_ms(pose['captured_at']) <= self.data['pose_max_age_ms'], 'CAM2 좌표가 오래됐습니다.', 422, 'STALE_CALIBRATION')
        return self.check_point([pose[key] for key in AXES])

    def validate_command(self, command):
        self.validate()
        contracts.command(command)
        params = command['params']
        require(command['device_id'] == 'ARM' and command['action'] == 'ASSEMBLE'
                and params.get('pose_policy') == 'REFRESH_BETWEEN_PARTS', 'CAM2 갱신 조립 명령이 필요합니다.', 422, 'UNSUPPORTED_VERSION')
        require(params['part_order'] == self.data['part_order'], '승인된 장착 순서와 다릅니다.', 422, 'CONFLICT')
        poses = params['initial_poses']
        require_enabled_order(self.data, poses['spec'])
        for part, field in SLOTS.items():
            code = poses['spec'][field]
            pick = self.check_pose(poses['points'][part.lower()+'_pick'])
            place = self.check_pose(poses['points'][part.lower()+'_place'])
            require(max(errors(pick, self.data['parts'][code]['pick'])) < .001,
                    '주문 부품과 공급 위치가 다릅니다: '+code, 422, 'STALE_CALIBRATION')
            self.paths(code, place)
        return copy.deepcopy(poses['spec'])

    def paths(self, code, place):
        require(code in enabled_parts(self.data), '조립 준비가 되지 않은 부품: '+str(code), 422, 'STALE_CALIBRATION')
        r, p = self.data['parts'][code], self.data
        distance, angle = errors(place, r['place_reference'])
        require(distance <= p['placement_shift_mm'] and angle <= p['placement_angle_deg'],
                '장착 보정이 검증된 경로 범위를 벗어났습니다.', 422, 'STALE_CALIBRATION')
        delta = transform(place) @ np.linalg.inv(transform(r['place_reference']))
        corrected = lambda points: [coordinates(delta @ transform(point)) for point in points]
        paths = dict(to_pick=copy.deepcopy(r['to_pick'])+[r['pick']], pick_exit=copy.deepcopy(r['pick_exit']),
                     to_place=corrected(r['to_place'])+[place], place_exit=corrected(r['place_exit']),
                     to_standby=copy.deepcopy(r['to_standby']))
        previous = p['standby']
        for path in paths.values():
            for point in path:
                self.check_point(point)
                d, a = errors(previous, point)
                require(d <= p['max_segment_mm'] and a <= p['max_segment_deg']
                        and max(abs(x-y) for x, y in zip(previous[3:], point[3:])) <= p['max_segment_deg'],
                        '경유점 간 이동이 검증 범위를 벗어났습니다.', 422, 'STALE_CALIBRATION')
                previous = point
        return paths


class Assembly:
    def __init__(self, profile, driver, audit):
        self.profile, self.driver, self.audit = profile, driver, audit

    def part(self, specification, part, place, gate):
        require_enabled_order(self.profile.data, specification)
        code = specification[SLOTS[part]]
        p, r = self.profile.data, self.profile.data['parts'][code]
        paths = self.profile.paths(code, self.profile.check_pose(place))
        driver = self.driver
        driver.at(p['standby'])
        self.audit('PART_STARTED', dict(part=part, part_id=code,
                                       physical_part_id=PHYSICAL_IDS[code], supply_slot=r['supply_slot']))
        opened = [r['open_value']-2, min(100, r['open_value']+2)]
        driver.grip(r['open_value'], opened, gate)
        for point in paths['to_pick']: driver.move(point, gate)
        driver.grip(r['close_value'], r['held_range'], gate)
        for point in paths['pick_exit']: driver.move(point, gate)
        driver.verify('HELD', code, specification, gate)
        self.profile.check_pose(place)  # Pickup must not outlive the CAM2 position lease.
        for point in paths['to_place']: driver.move(point, gate)
        driver.grip(r['open_value'], opened, gate)
        for key in ('place_exit', 'to_standby'):
            for point in paths[key]: driver.move(point, gate)
        driver.at(p['standby'])
        driver.verify('PLACED', code, specification, gate)
        driver.verify('EMPTY', code, specification, gate)
        self.audit('PART_VERIFIED', dict(part=part, part_id=code))
