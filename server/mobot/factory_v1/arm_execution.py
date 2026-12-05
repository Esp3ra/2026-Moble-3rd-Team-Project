"""Private execution selection; customer order fields remain unchanged."""
import copy

from . import contracts
from .assembly_parts import enabled_parts, require_enabled_order
from .common import dump, object_fields, require, spec

LEGACY_MODE = contracts.LEGACY_MODE


class ArmExecution:
    def __init__(self, settings):
        raw = copy.deepcopy(settings.get('arm', {}))
        object_fields(raw, (), ('execution_mode', 'taught_route_id', 'taught_route_sha256', 'enabled_parts', 'allowed_specs'))
        self.mode = raw.get('execution_mode', LEGACY_MODE)
        require(self.mode in (LEGACY_MODE, contracts.TAUGHT_MODE), 'ARM 실행 방식 설정 오류')
        self.taught = self.mode == contracts.TAUGHT_MODE
        if self.taught:
            object_fields(raw, ('execution_mode', 'taught_route_id', 'taught_route_sha256', 'enabled_parts', 'allowed_specs'))
            contracts.route_identity(raw['taught_route_id'], raw['taught_route_sha256'])
            enabled_parts(raw)
            values = raw['allowed_specs']
            require(isinstance(values, list) and 1 <= len(values) <= 18, '검증된 주문 조합을 하나 이상 설정하세요.')
            for value in values:
                require_enabled_order(raw, value)
            require(len({dump(spec(value)) for value in values}) == len(values), '중복된 티칭 승인 조합입니다.')
        else:
            object_fields(raw, (), ('execution_mode',))
        self.config = raw

    def require_order(self, specification):
        value = spec(specification)
        if self.taught:
            require_enabled_order(self.config, value)
            require(value in self.config['allowed_specs'], '검증되지 않은 티칭 주문 조합입니다.', 422, 'STALE_CALIBRATION', 'OPERATOR')
        return value

    def params(self, specification):
        require(self.taught, '티칭 실행 방식이 아닙니다.', 422, 'UNSUPPORTED_VERSION')
        return dict(execution_mode=self.mode, route_id=self.config['taught_route_id'],
                    route_sha256=self.config['taught_route_sha256'], spec=self.require_order(specification),
                    part_order=list(contracts.TAUGHT_PARTS))
