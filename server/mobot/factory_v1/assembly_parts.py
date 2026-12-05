"""Private calibrated-part scope; public order IDs and contracts stay unchanged."""
from .common import SPEC, require, spec

IDS = tuple(code for choices in SPEC.values() for code in choices)


def enabled_parts(profile):
    values = profile.get('enabled_parts', list(IDS))
    require(isinstance(values, list) and bool(values)
            and all(isinstance(code, str) and code in IDS for code in values)
            and len(values) == len(set(values)),
            'enabled_parts에는 중복 없는 주문 부품 ID를 등록하세요.', 422, 'STALE_CALIBRATION')
    require(all(set(values).intersection(choices) for choices in SPEC.values()),
            '머리·왼팔·오른팔을 각각 한 종류 이상 준비하세요.', 422, 'STALE_CALIBRATION')
    return tuple(code for code in IDS if code in values)


def require_enabled_order(profile, specification):
    order = spec(specification)
    allowed = enabled_parts(profile)
    missing = [code for code in order.values() if code not in allowed]
    require(not missing, '아직 조립 준비가 되지 않은 부품: '+', '.join(missing),
            422, 'STALE_CALIBRATION')
    return order
