"""Single-owner myCobot driver; six-axis linear targets, measured completion."""
import json
import math
import subprocess
import time
import urllib.request
from urllib.parse import urlsplit

import numpy as np
from factory_v1.common import require, uid
from .assembly import age_ms, errors, vector
from .simple_move import single_mutation_write


class ReadUnavailable(RuntimeError):
    """No usable read response; never a reason to resend a motion command."""


class SegmentResumed(Exception):
    """The operator resumed a halted segment; discard pre-resume observations."""


class VisionEvidence:
    """Private PC evidence service. No cached success or optional bypass."""
    def __init__(self, config, calibration_id):
        self.config, self.calibration_id = config, calibration_id
        url = urlsplit(config['url'])
        require(url.scheme == 'https' or url.scheme == 'http' and url.hostname == '127.0.0.1', '관측 연결은 HTTPS 또는 로컬 터널이어야 합니다.')
        require(not url.username and not url.password and not url.query and not url.fragment, '관측 기본 주소 오류')
        require(isinstance(config.get('token'), str) and len(config['token']) >= 32, '관측 인증키가 필요합니다.')

    def check(self, phase, code=None, specification=None, command=None):
        if specification is None and command:
            specification = command.get('params', {}).get('initial_poses', {}).get('spec')
        body = dict(request_id=uid(), calibration_id=self.calibration_id, phase=phase, part_id=code,
                    spec=specification, command_id=command['command_id'] if command else None,
                    cycle_id=command['cycle_id'] if command else None)
        request = urllib.request.Request(self.config['url'].rstrip('/')+'/observe', data=json.dumps(body).encode(),
                    headers={'Authorization': 'Bearer '+self.config['token'], 'Content-Type': 'application/json'})
        with urllib.request.urlopen(request, timeout=1) as response:
            result = json.load(response)
        require(result.get('request_id') == body['request_id'] and result.get('calibration_id') == self.calibration_id
                and result.get('verified') is True and isinstance(result.get('frame_id'), str)
                and 0 <= age_ms(result['captured_at']) <= 1000,
                '새 카메라 관측으로 상태를 확인할 수 없습니다.', 503, 'RECONCILE_REQUIRED')
        return result


class MyCobotDriver:
    def __init__(self, config, profile, evidence, sdk=None, clock=time.monotonic, sleep=time.sleep):
        self.config, self.p, self.evidence = config, profile, evidence
        self.sdk, self.clock, self.sleep = sdk, clock, sleep
        self.command = None
        self.last_motion = None

    def connect(self):
        if self.sdk is None:
            # fuser before open plus TIOCEXCL after open excludes other calibration tools.
            import fcntl
            import termios
            from pymycobot.mycobot280 import MyCobot280
            occupied = subprocess.run(['fuser', self.config['serial_port']], capture_output=True, timeout=2)
            require(occupied.returncode == 1 and not occupied.stderr.strip(), '로봇 포트를 다른 프로그램이 사용하거나 소유권을 확인할 수 없습니다.', 503, 'DEVICE_UNAVAILABLE')
            self.sdk = MyCobot280(self.config['serial_port'], self.config.get('baudrate', 1000000), timeout=.1)
            try: fcntl.ioctl(self.sdk._serial_port.fileno(), termios.TIOCEXCL)
            except Exception:
                self.sdk._serial_port.close()
                raise
        self.check_frames()
        self.health()

    def call(self, name, *args):
        started = self.clock()
        with single_mutation_write(self.sdk, name):
            value = getattr(self.sdk, name)(*args)
        # SDK 3.9.9 can spend three 0.5s receive attempts on one getter.
        # This checks elapsed time after return; it is not a hung-call watchdog.
        if name.startswith(('get_', 'is_')):
            require(self.clock()-started <= 2, '로봇 조회 응답 시간이 2초를 넘었습니다: '+name,
                    503, 'RECONCILE_REQUIRED')
        else:
            require(self.clock()-started <= .5, '로봇 명령 응답이 지연됐습니다.', 503, 'RECONCILE_REQUIRED')
        return value

    @staticmethod
    def _finite_list(value, length):
        return isinstance(value, list) and len(value) == length and all(
            type(x) in (int, float) and math.isfinite(x) for x in value)

    def _motion_read(self, name, args, checkpoint):
        checkpoint()
        try:
            value = self.call(name, *args)
        except (TimeoutError, OSError, ReadUnavailable) as error:
            value = None
            self.last_motion['read_failures'].append(dict(method=name, error=str(error)))
        checkpoint()  # Cancel/deadline/resume takes precedence over a delayed reply.
        return value

    def _measured_pose(self, checkpoint, start, target):
        # Production uses GRIP_CENTER/tool_reference. D5's frame equivalence
        # has not been established for that configuration; keep get_coords.
        for _ in range(2):
            value = self._motion_read('get_coords', (), checkpoint)
            if not self._finite_list(value, 6):
                self.last_motion['read_failures'].append(dict(method='get_coords', value=value))
                continue
            pose = vector(value)
            # A valid but unsafe pose is never hidden by reading a second source.
            self._corridor(start, target, pose)
            self.last_motion.update(last_pose=pose, pose_source='get_coords')
            return pose
        raise ReadUnavailable('실제 위치 응답을 모두 잃었습니다. 이동 명령을 재전송하지 않습니다.')

    def check_frames(self):
        require(self.call('get_reference_frame') == 0 and self.call('get_end_type') == 1
                and self.call('get_fresh_mode') == 0, 'ROBOT_BASE/GRIP_CENTER/보간 모드(fresh_mode=0) 보정이 필요합니다.', 422, 'STALE_CALIBRATION')
        tool = vector(self.call('get_tool_reference'))
        d, a = errors(tool, self.p['tool_reference'])
        require(d <= .1 and a <= .1, '집게 중심 보정이 다릅니다.', 422, 'STALE_CALIBRATION')

    def health(self):
        require(self.call('get_error_information') == 0, '로봇 보호 상태를 확인하세요.', 503, 'RECONCILE_REQUIRED')
        self.evidence.check('GUARD', command=self.command)

    def begin(self, command):
        self.command = command
        self.check_frames()
        self.health()
        self.at(self.p['standby'])
        self.evidence.check('EMPTY', command=command)

    def at(self, target):
        pose = vector(self.call('get_coords'))
        d, a = errors(pose, target)
        require(self.call('is_moving') == 0 and d <= self.p['position_tolerance_mm'] and a <= self.p['angle_tolerance_deg'],
                '팔 위치·각도가 검증 위치와 다릅니다.', 503, 'RECONCILE_REQUIRED')
        return pose

    def move(self, target, gate):
        target = vector(target)
        gate()
        self.check_frames()
        self.health()
        start = vector(self.call('get_coords'))
        d, a = errors(start, target)
        require(d <= self.p['max_segment_mm']+self.p['position_tolerance_mm'] and a <= self.p['max_segment_deg']+self.p['angle_tolerance_deg']
                and max(abs(x-y) for x, y in zip(start[3:], target[3:])) <= self.p['max_segment_deg']+self.p['angle_tolerance_deg'],
                '현재 위치에서 검증 경로를 시작할 수 없습니다.', 503, 'RECONCILE_REQUIRED')
        self.last_motion = dict(state='command_pending', target=target, read_failures=[], command_count=0)
        deadline, settled, outside, previous = self.clock()+self.p['move_timeout_s'], 0, 0, None

        def send_target():
            self.last_motion['command_count'] += 1
            acknowledgement = self.call('send_coords', target, self.p['speed'], 1)
            self.last_motion['acknowledgement'] = acknowledgement
            require(type(acknowledgement) is int and acknowledgement == 1,
                    '이동 명령 접수 응답이 없습니다. 자동 재전송하지 않습니다.', 503, 'RECONCILE_REQUIRED')
            self.last_motion['state'] = 'awaiting_measured_arrival'
            self.sleep(.1)

        def checkpoint():
            if gate():
                # Only explicit PAUSE/RESUME may reissue the halted segment.
                self.check_frames()
                self.health()
                self._corridor(start, target, vector(self.call('get_coords')))
                require(self.clock() < deadline, '이동 재개 기한이 지났습니다.', 503, 'RECONCILE_REQUIRED')
                send_target()
                raise SegmentResumed()
            if self.clock() >= deadline:
                raise TimeoutError('실측 도착 확인 기한이 지났습니다. 자동 재시도하지 않습니다.')

        if gate():
            self.check_frames()
            self.health()
            self._corridor(start, target, vector(self.call('get_coords')))
        require(self.clock() < deadline, '이동 시작 기한이 지났습니다.', 503, 'RECONCILE_REQUIRED')
        send_target()
        while self.clock() < deadline:
            try:
                checkpoint()
                fault = self._motion_read('get_error_information', (), checkpoint)
                if type(fault) is not int or fault < 0:
                    # One transient fault read can recover only with fresh actual
                    # pose and a second valid fault reply, never cached health.
                    self._measured_pose(checkpoint, start, target)
                    fault = self._motion_read('get_error_information', (), checkpoint)
                require(type(fault) is int and fault == 0, '로봇 보호 상태를 확인하세요.', 503, 'RECONCILE_REQUIRED')
                self.evidence.check('GUARD', command=self.command)
                pose = self._measured_pose(checkpoint, start, target)
                arrived = self._motion_read('is_in_position', (target, 1), checkpoint)
                if type(arrived) is not int or arrived not in (0, 1):
                    self.last_motion['read_failures'].append(dict(method='is_in_position', value=arrived))
                    arrived = None
                    pose = self._measured_pose(checkpoint, start, target)
                self.last_motion['in_position'] = arrived  # Unknown is not stopped.
                d, a = errors(pose, target)
                within = d <= self.p['position_tolerance_mm'] and a <= self.p['angle_tolerance_deg']
                stable = previous is None or all(x <= bound for x, bound in zip(
                    errors(previous, pose), (self.p['position_tolerance_mm'], self.p['angle_tolerance_deg'])))
                settled = settled+1 if arrived == 1 and within and stable else 0
                outside = outside+1 if arrived == 1 and not within and stable else 0
                previous = pose
                # Small sample deltas alone do not prove a slow arm is stopped.
                if settled >= 3 or outside >= 3:
                    stopped = self._motion_read('is_moving', (), checkpoint)
                    self.last_motion['final_moving'] = stopped
                    if type(stopped) is int and stopped == 0:
                        final_pose = self._measured_pose(checkpoint, start, target)
                        d, a = errors(final_pose, target)
                        if d <= self.p['position_tolerance_mm'] and a <= self.p['angle_tolerance_deg']:
                            if settled >= 3:
                                self.last_motion['state'] = 'measured_arrival'
                                return
                            outside = 0
                        elif outside >= 3:
                            self.last_motion.update(state='stable_outside_tolerance', position_error_mm=d, angle_error_deg=a)
                            raise RuntimeError('도착·정지 응답은 있지만 실측 위치·각도가 허용오차 밖에서 안정됐습니다. '
                                               f'위치 {d:.3f}mm, 각도 {a:.3f}도; 다음 구간을 보내지 않습니다.')
                        settled, previous = 0, final_pose
                    if type(stopped) is not int or stopped not in (0, 1):
                        self.last_motion['read_failures'].append(dict(method='is_moving', value=stopped))
            except SegmentResumed:
                settled, outside, previous = 0, 0, None
                continue
            self.sleep(.1)
        raise RuntimeError('목표 위치·각도 도착 시간 초과; 자동 재시도하지 않습니다.')

    def _corridor(self, start, target, pose):
        a, b, p = np.array(start[:3]), np.array(target[:3]), np.array(pose[:3])
        line = b-a
        fraction = max(0., min(1., float((p-a) @ line / (line @ line)))) if line @ line > 1e-9 else 0.
        cross = float(np.linalg.norm(p-(a+fraction*line)))
        # For rotation moves allow only the taught angular span plus measured tolerance.
        _, span = errors(start, target)
        _, da = errors(start, pose)
        _, db = errors(target, pose)
        require(cross <= self.p['position_tolerance_mm'] and da+db <= span+self.p['angle_tolerance_deg'],
                '직선 경로 또는 집게 각도가 벗어났습니다.', 503, 'RECONCILE_REQUIRED')

    def grip(self, value, accepted, gate):
        gate()
        self.health()
        deadline, settled = self.clock()+self.p['grip_timeout_s'], 0
        self.last_grip = dict(state='command_pending', requested_value=value, command_count=0, read_failures=[])

        def checkpoint():
            require(not gate(), '집게 동작 중 정지됐습니다. 파지 상태를 확인하세요.', 503, 'RECONCILE_REQUIRED')
            if self.clock() >= deadline:
                raise TimeoutError('집게 실측 확인 기한이 지났습니다. 자동 재전송하지 않습니다.')

        def read(name, *args):
            checkpoint()
            if name == 'set_gripper_value': self.last_grip['command_count'] += 1
            result = self.call(name, *args)
            checkpoint()  # A delayed final reply cannot override PAUSE/cancel/deadline.
            return result

        def measured_pose(anchor=None):
            for attempt in range(2):
                try:
                    result = read('get_coords')
                except (TimeoutError, OSError, ReadUnavailable) as error:
                    checkpoint()  # A real deadline/cancel is not a missing reply to retry.
                    self.last_grip['read_failures'].append(dict(method='get_coords', error=str(error), attempt=attempt+1))
                    continue
                missing = result is None or type(result) is int and result == -1 or isinstance(result, list) and not result
                if missing:
                    self.last_grip['read_failures'].append(dict(method='get_coords', value=result, attempt=attempt+1))
                    continue
                require(self._finite_list(result, 6), '집게 동작 중 팔 위치 응답이 잘못됐습니다.', 503, 'RECONCILE_REQUIRED')
                pose = vector(result)
                self.last_grip['last_pose'] = pose
                if anchor is not None:
                    distance, angle = errors(anchor, pose)
                    self.last_grip.update(position_error_mm=distance, angle_error_deg=angle)
                    require(distance <= self.p['position_tolerance_mm'] and angle <= self.p['angle_tolerance_deg'],
                            '집게 동작 중 팔 위치·각도가 벗어났습니다.', 503, 'RECONCILE_REQUIRED')
                return pose
            raise ReadUnavailable('집게 동작 중 팔 위치 응답을 모두 잃었습니다. 명령을 재전송하지 않습니다.')

        anchor = measured_pose()
        self.last_grip['pose_anchor'] = anchor
        acknowledgement = read('set_gripper_value', value, self.p['gripper_speed'])
        self.last_grip['acknowledgement'] = acknowledgement
        require(type(acknowledgement) is int and acknowledgement == 1,
                '집게 명령 접수 응답이 없습니다. 자동 재전송하지 않습니다.', 503, 'RECONCILE_REQUIRED')
        self.last_grip['state'] = 'awaiting_measured_grip'
        self.sleep(.1)
        while self.clock() < deadline:
            fault = read('get_error_information')
            require(type(fault) is int and fault == 0, '로봇 보호 상태를 확인하세요.', 503, 'RECONCILE_REQUIRED')
            self.evidence.check('GUARD', command=self.command)
            checkpoint()
            observed = read('get_gripper_value')
            require(type(observed) is int and 0 <= observed <= 100, '집게 위치 응답이 없습니다.', 503, 'RECONCILE_REQUIRED')
            moving = read('is_gripper_moving')
            require(type(moving) is int and moving in (0, 1), '집게 동작 상태 응답이 없습니다.', 503, 'RECONCILE_REQUIRED')
            measured_pose(anchor)
            self.last_grip.update(observed_value=observed, moving=moving)
            settled = settled+1 if moving == 0 and accepted[0] <= observed <= accepted[1] else 0
            if settled >= 3:
                checkpoint()
                self.last_grip['state'] = 'measured_stopped_grip'
                return
            self.sleep(.1)
        raise RuntimeError('집게 요청값과 실측 파지 범위를 확인할 수 없습니다.')

    def verify(self, phase, code, specification, gate):
        gate()
        self.evidence.check(phase, code, specification, self.command)

    def halt(self):
        if self.sdk is None: raise RuntimeError('로봇 연결 없음; 정지 확인 불가')
        failures, reads = [], []
        self.last_halt = dict(command_failures=failures, read_failures=reads, verified_idle=False)
        # Queue cleanup must still run when stop or a telemetry query fails.
        try:
            stopped = self.call('stop')
            self.last_halt['stop_acknowledgement'] = stopped
            require(type(stopped) is int and stopped == 1, '정지 명령 접수 응답 없음', 503, 'RECONCILE_REQUIRED')
        except Exception as error: failures.append('stop: '+str(error))
        try:
            require(self.call('clear_queue') == 1, '이동 대기열 삭제 응답 없음', 503, 'RECONCILE_REQUIRED')
        except Exception as error: failures.append('clear_queue: '+str(error))
        grip_stop_sent = False
        for _ in range(10):
            self.sleep(.1)
            states = {}
            for name in ('is_moving', 'is_gripper_moving'):
                try:
                    value = self.call(name)
                    require(type(value) is int and value in (0, 1), '정지 상태 응답 없음', 503, 'RECONCILE_REQUIRED')
                    states[name] = value
                except Exception as error: reads.append(name+': '+str(error))
            # Preserve an already stationary loaded grip; do not resend its value.
            if states.get('is_gripper_moving') == 1 and not grip_stop_sent:
                grip_stop_sent = True
                try:
                    grip_stopped = self.call('gripper_stop')
                    self.last_halt['gripper_stop_acknowledgement'] = grip_stopped
                    require(type(grip_stopped) is int and grip_stopped == 1, '집게 정지 명령 접수 응답 없음', 503, 'RECONCILE_REQUIRED')
                except Exception as error: failures.append('gripper_stop: '+str(error))
            if states.get('is_moving') == 0 and states.get('is_gripper_moving') == 0:
                self.last_halt['verified_idle'] = True
                require(not failures, '정지는 관측됐지만 명령 실패가 있습니다: '+'; '.join(failures), 503, 'RECONCILE_REQUIRED')
                return
        raise RuntimeError('팔·집게 정지를 확인할 수 없습니다. '+'; '.join(failures+reads[-2:]))

    def resume_check(self):
        # Do not SDK.resume(): it could replay a buffered pre-pause target.
        self.check_frames()
        self.health()
        require(self.call('is_moving') == 0 and self.call('is_gripper_moving') == 0, '정지 상태가 아닙니다.', 503, 'RECONCILE_REQUIRED')

    def close(self):
        if self.sdk is not None:
            try: self.halt()
            finally:
                if hasattr(self.sdk, '_serial_port'): self.sdk._serial_port.close()
