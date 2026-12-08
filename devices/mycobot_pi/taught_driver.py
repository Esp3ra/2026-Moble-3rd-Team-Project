"""Production joint-route execution using the same controller as Teach Studio.

The service main thread owns UART and its bounded SIGALRM SDK calls. HTTP and
event threads never touch the SDK. A paused in-flight route is not replayed.
Controller completion is deliberately not physical assembly verification.
"""
from copy import deepcopy
import json
from pathlib import Path
import threading
import time

from factory_v1.common import require
from .simple_move import connect
from .teach_worker import TeachController


class TaughtDriver:
    def __init__(self, config, profile, sdk=None, clock=time.monotonic, sleep=time.sleep):
        self.config, self.profile = config, profile
        self.sdk, self.clock, self.sleep = sdk, clock, sleep
        self.controller = None
        self.command = None
        self.gate = lambda: None
        self.audit = lambda *_: None
        self.deadline = None
        self.last_halt = None

    def bind(self, gate, audit):
        self.gate, self.audit = gate, audit

    def _checkpoint(self):
        if self.deadline is not None:
            require(self.clock() < self.deadline, '티칭 조립 전체 실행 시간이 초과됐습니다.',
                    503, 'RECONCILE_REQUIRED', 'OPERATOR')
        self.gate()
        if self.deadline is not None:
            require(self.clock() < self.deadline, '티칭 조립 전체 실행 시간이 초과됐습니다.',
                    503, 'RECONCILE_REQUIRED', 'OPERATOR')

    def _handoff(self):
        path = Path(self.config.get('teach_state_path') or
                    self.profile.data['handoff']['teach_state_path'])
        try:
            state = json.loads(path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError) as exc:
            raise RuntimeError('티칭 인계 상태 파일을 읽을 수 없습니다: '+str(exc)) from exc
        require(isinstance(state, dict) and state.get('needs_hold') is False
                and state.get('active') is False,
                '티칭 관절 고정·종료 인계를 확인하세요. 생산 모드에서 관절을 자동 고정하지 않습니다.',
                503, 'RECONCILE_REQUIRED', 'OPERATOR')
        # Normal GUI disconnect also sets blocked. Preserve that information;
        # physical current-state reads and the production journal decide readiness.
        self.audit('TEACH_HANDOFF', {k: state.get(k) for k in ('needs_hold', 'active', 'blocked', 'mode')})

    def connect(self):
        require(threading.current_thread() is threading.main_thread(),
                '티칭 운영 UART는 메인 스레드에서만 열 수 있습니다.', 503, 'DEVICE_UNAVAILABLE')
        self.profile.validate()
        self._handoff()
        if self.sdk is None:
            self.sdk = connect(self.config['serial_port'])
        journal = self.config.get('taught_journal_path')
        self.controller = TeachController(self.sdk, emit=self._observe, journal=journal,
                                          clock=self.clock, sleep=self.sleep, gate=self._checkpoint,
                                          restore_state=False)
        self._idle()
        self.at(self.profile.data['standby'])
        self.empty()

    def _observe(self, event, data):
        self.audit('TAUGHT_'+event.upper(), deepcopy(data))

    def _idle(self):
        require(self.controller is not None, '로봇 연결이 없습니다.', 503, 'DEVICE_UNAVAILABLE')
        self.controller.ready()
        # The aggregate flag alone does not prove that all six joints stayed enabled.
        for joint in range(1, 7):
            value = self.controller.read('is_servo_enable', lambda x: type(x) is int and x in (0, 1), joint)
            require(value == 1, 'J%s 관절 고정 확인이 필요합니다.' % joint,
                    503, 'RECONCILE_REQUIRED', 'OPERATOR')

    def empty(self):
        low, high = self.profile.data['handoff']['empty_gripper_range']
        value = self.controller.read('get_gripper_value', lambda x: type(x) is int and 0 <= x <= 100)
        require(low <= value <= high, '빈 집게 인계 범위와 현재 읽힘이 다릅니다.',
                503, 'RECONCILE_REQUIRED', 'OPERATOR')
        return value

    def health(self):
        self._idle()

    def at(self, target):
        self._idle()
        angles = self.controller.read('get_angles', self.controller.six)
        tolerance = self.profile.data.get('standby_tolerance_deg', 3.0)
        require(max(abs(a-b) for a, b in zip(angles, target['angles'])) <= tolerance,
                '저장된 시작·대기 관절 자세와 다릅니다. 자동 원점 이동을 하지 않습니다.',
                503, 'RECONCILE_REQUIRED', 'OPERATOR')
        return angles

    def begin(self, command):
        self.profile.validate_command(command)
        self.command = deepcopy(command)
        self.at(self.profile.data['standby'])
        self.empty()

    def execute_steps(self, steps):
        # The immutable route is resolved once by the adapter, never reloaded
        # while a command is running. No name-based physical-verification claims.
        self.deadline = self.clock()+self.profile.data.get('cycle_timeout_seconds', 300)
        try:
            result = self.controller.handle('run', {'steps': deepcopy(steps), 'confirmed': True})
            self._checkpoint()
            self.at(self.profile.data['standby'])
            self.empty()
            self._checkpoint()
            return result
        finally:
            self.deadline = None

    def halt(self):
        require(self.controller is not None, '연결 전이라 정지를 확인할 수 없습니다.',
                503, 'RECONCILE_REQUIRED', 'OPERATOR')
        result = self.controller.halt()
        verified = all(type(result.get(key)) is int and result[key] == wanted
                       for key, wanted in (('stop', 1), ('clear_queue', 1),
                                           ('moving', 0), ('gripper_moving', 0)))
        if 'gripper_stop' in result:
            verified = verified and type(result['gripper_stop']) is int and result['gripper_stop'] == 1
        self.last_halt = dict(result, verified_idle=verified)
        require(verified, '팔·집게 정지와 대기열 정리를 확인하지 못했습니다.',
                503, 'RECONCILE_REQUIRED', 'OPERATOR')
        return self.last_halt

    def resume_check(self):
        # Only an idle pause may resume. An interrupted physical route already
        # marks the adapter UNKNOWN and requires offline reconciliation.
        require(self.deadline is None, '중간 티칭 경로는 자동 재개하지 않습니다.',
                503, 'RECONCILE_REQUIRED', 'OPERATOR')
        self.controller.frames()
        self.controller.fault()
        require(self.controller.bit('is_moving') == 0 and self.controller.bit('is_gripper_moving') == 0
                and self.controller.bit('is_all_servo_enable') == 1,
                '관절 고정·정지 상태를 확인하세요.', 503, 'RECONCILE_REQUIRED', 'OPERATOR')
        self.controller.blocked = False
        try:
            self.at(self.profile.data['standby'])
            self.empty()
        except BaseException:
            self.controller.blocked = True
            raise

    def close(self):
        if self.sdk is not None:
            try:
                if self.controller is not None:
                    self.halt()
            finally:
                serial = getattr(self.sdk, '_serial_port', None)
                if serial is not None:
                    serial.close()
