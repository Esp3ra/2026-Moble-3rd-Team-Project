"""Operator-supervised BASE/FLANGE coordinate moves, independent of assembly.

Importing, --help and --list never open the robot port. Only an explicit `go`
command moves the arm. No camera, gripper, torque, tuning or recovery writes.
"""
import argparse
import contextlib
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import shlex
import signal
import subprocess
import tempfile
import time


FRAME = {'reference_frame': 0, 'end_type': 0, 'fresh_mode': 0}
MUTATING_METHODS = frozenset({
    'send_angles', 'send_coords', 'set_gripper_value', 'release_servo',
    'focus_servo', 'stop', 'clear_queue', 'gripper_stop', 'clear_error_information',
})
ERROR_MESSAGES = {
    32: '목표 좌표에 도달할 관절 자세를 계산할 수 없습니다.',
    33: '직선 경로에서 이어지는 관절 자세를 찾지 못했습니다.',
    34: '직선 경로에서 이어지는 관절 자세를 찾지 못했습니다.',
}


def pose(value):
    if (not isinstance(value, (list, tuple)) or len(value) != 6 or
            any(type(x) not in (int, float) or not math.isfinite(x) for x in value)):
        raise ValueError('좌표는 X Y Z RX RY RZ 순서의 유한 숫자 6개입니다.')
    if any(abs(x) > 1000 for x in value[:3]) or any(abs(x) > 180 for x in value[3:]):
        raise ValueError('단위·좌표 범위를 확인하세요: mm, 각도 -180~180도.')
    return list(value)


def error(actual, target):
    distance = math.sqrt(sum((x-y)**2 for x, y in zip(actual[:3], target[:3])))
    angle = max(abs((x-y+180) % 360-180) for x, y in zip(actual[3:], target[3:]))
    return distance, angle


def read_points(path):
    if not path.exists():
        return {'format': 1, 'frame': dict(FRAME), 'points': {}}
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    if (not isinstance(data, dict) or type(data.get('format')) is not int or data['format'] != 1 or
            data.get('frame') != FRAME or
            any(type(x) is not int for x in data['frame'].values()) or
            not isinstance(data.get('points'), dict)):
        raise ValueError('단순 이동용 BASE/FLANGE 저장 파일이 아닙니다.')
    for point in data['points'].values():
        if not isinstance(point, dict):
            raise ValueError('저장 위치 항목의 형식이 잘못됐습니다.')
        pose(point.get('coords'))
    return data


def save_point(path, name, coords, replace=False):
    if not name or any(c.isspace() for c in name):
        raise ValueError('위치 이름에는 공백을 넣지 마세요.')
    data = read_points(path)
    if name in data['points'] and not replace:
        raise ValueError('이미 있는 이름입니다. 덮어쓰려면 save 이름 replace를 사용하세요.')
    data['points'][name] = {'coords': pose(coords), 'saved_at': datetime.now(timezone.utc).isoformat()}
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=path.name+'.', dir=str(path.parent))
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
            json.dump(data, output, ensure_ascii=False, indent=2)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextlib.contextmanager
def single_mutation_write(sdk, method):
    original = getattr(sdk, '_write', None)
    if method not in MUTATING_METHODS or not callable(original):
        yield
        return
    # The controller owns this SDK exclusively. Do not change its class or
    # installed package, and preserve whether _write was an instance field.
    fields = getattr(sdk, '__dict__', {})
    had_field = '_write' in fields
    previous = fields.get('_write')
    attempts = 0
    def guarded_write(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts > 1:
            raise RuntimeError('SDK의 중복 명령 전송을 차단했습니다: '+method+
                               '. 첫 전송의 실행 여부를 확인한 뒤 복구하세요.')
        return original(*args, **kwargs)
    sdk._write = guarded_write
    try:
        yield
        # Also fail closed if an SDK happens to swallow the guard error.
        if attempts > 1:
            raise RuntimeError('SDK의 중복 명령 전송을 차단했습니다: '+method)
    finally:
        if had_field:
            sdk._write = previous
        else:
            del sdk._write

class SimpleMover:
    def __init__(self, sdk, speed=5, timeout=60, clock=time.monotonic, sleep=time.sleep):
        if type(speed) is not int or not 1 <= speed <= 100:
            raise ValueError('속도는 1~100입니다.')
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 1 <= timeout <= 300:
            raise ValueError('도착 제한 시간은 1~300초입니다.')
        self.sdk, self.speed, self.timeout = sdk, speed, timeout
        self.clock, self.sleep = clock, sleep
        self.blocked = False
        self.last = None

    def call(self, method, *args):
        with single_mutation_write(self.sdk, method):
            return self._timed_call(method, *args)

    def _timed_call(self, method, *args):
        # The live entry point runs on the Pi main thread. Bound a stuck SDK
        # call without leaving another thread accessing the same serial port.
        if not hasattr(signal, 'SIGALRM'):
            return getattr(self.sdk, method)(*args)
        def expired(*_):
            raise TimeoutError('장치 응답 시간 초과: '+method)
        previous = signal.signal(signal.SIGALRM, expired)
        signal.setitimer(signal.ITIMER_REAL, 2)
        try:
            return getattr(self.sdk, method)(*args)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)

    def read(self, method, validator):
        # A missed query never resends the target. Each individual read gets
        # one fresh retry; a positive device error is handled by its caller.
        for _ in range(2):
            try:
                result = self.call(method)
                if validator(result):
                    return result
            except (OSError, TimeoutError):
                pass
        raise RuntimeError('상태 응답을 확인할 수 없습니다: '+method)

    def check_frame(self):
        for key, wanted in FRAME.items():
            actual = self.read('get_'+key, lambda x: type(x) is int and x in (0, 1))
            if actual != wanted:
                raise RuntimeError('BASE/FLANGE/보간 모드가 다릅니다: '+key+'='+str(actual))

    def fault(self):
        code = self.read('get_error_information', lambda x: type(x) is int and x >= 0)
        if code:
            detail = ERROR_MESSAGES.get(code, '장치 상태를 확인하세요.')
            raise RuntimeError('장치 오류 '+str(code)+': '+detail+' 같은 목표를 자동 재시도하지 않습니다.')

    def coords(self):
        def valid(value):
            try:
                pose(value)
                return True
            except ValueError:
                return False
        return pose(self.read('get_coords', valid))

    def moving(self):
        return self.read('is_moving', lambda x: type(x) is int and x in (0, 1))

    def snapshot(self):
        self.check_frame()
        self.fault()
        if self.moving() != 0:
            raise RuntimeError('움직이는 중에는 위치를 저장하거나 새 이동을 시작할 수 없습니다.')
        first = self.coords()
        self.sleep(.25)
        second = self.coords()
        self.fault()
        if self.moving() != 0 or any(x > .5 for x in error(first, second)):
            raise RuntimeError('현재 자세가 안정되지 않았습니다.')
        return second

    def stop(self):
        self.blocked = True
        result = {}
        # Attempt both even if the first fails. Never open the held gripper.
        for method in ('stop', 'clear_queue'):
            try:
                value = self.call(method)
                result[method] = value if type(value) is int and value == 1 else '응답 불명: '+repr(value)
            except BaseException as exc:
                result[method] = str(exc)
        try:
            result['moving'] = self.moving()
        except BaseException as exc:
            result['moving'] = str(exc)
        return result

    def move(self, target):
        if self.blocked:
            raise RuntimeError('중단 후 추가 이동은 잠겼습니다. 현장 상태를 확인한 뒤 프로그램을 다시 시작하세요.')
        target = pose(target)
        if all(x == 0 for x in target):
            raise ValueError('좌표 0 0 0 0 0 0은 초기 자세 복귀 명령이 아닙니다. '
                             '로봇 베이스 원점으로 보내는 목표이므로 전송하지 않습니다. '
                             '저장한 위치 이름을 사용하세요(예: go b).')
        start = self.snapshot()
        self.last = {'target': target, 'start': start, 'state': 'sending', 'api_calls': 0}
        began = self.clock()
        try:
            # One SDK invocation; call() also blocks SDK transport retransmits.
            self.last['api_calls'] += 1
            ack = self.call('send_coords', target, self.speed, 1)
            self.last['ack'] = ack
            if type(ack) is not int or ack != 1:
                raise RuntimeError('접수 응답이 불명확합니다. 이동을 재전송하지 않습니다.')
            self.last['state'] = 'waiting'
            settled = 0
            while self.clock()-began < self.timeout:
                self.sleep(.5)
                self.fault()
                moving = self.moving()
                if moving:
                    settled = 0
                    continue
                actual = self.coords()
                distance, angle = error(actual, target)
                self.last.update(actual=actual, position_error_mm=distance, angle_error_deg=angle)
                if self.clock()-began >= self.timeout:
                    break
                # Only endpoint checks: no intermediate position/corridor or
                # camera correction, and no automatic corrective move.
                settled = settled+1 if distance <= 3 and angle <= 3 else 0
                if settled >= 3:
                    self.last['state'] = 'arrived'
                    return dict(self.last)
            raise TimeoutError('제한 시간 내 실측 도착을 확인하지 못했습니다.')
        except BaseException as exc:
            self.last['state'] = 'interrupted'
            self.last['error'] = str(exc) or type(exc).__name__
            self.last['stop'] = self.stop()
            raise


def connect(port):
    import fcntl
    import termios
    from pymycobot.mycobot280 import MyCobot280
    try:
        from .query_transport import install_query_transport
    except ImportError:
        from query_transport import install_query_transport
    occupied = subprocess.run(['fuser', port], capture_output=True, timeout=2)
    if occupied.returncode != 1 or occupied.stderr.strip():
        raise RuntimeError('다른 프로그램이 로봇 포트를 사용 중이거나 소유권 확인에 실패했습니다.')
    sdk = MyCobot280(port, 1000000, timeout=.1)
    try:
        fcntl.ioctl(sdk._serial_port.fileno(), termios.TIOCEXCL)
        install_query_transport(sdk)
    except BaseException:
        sdk._serial_port.close()
        raise
    return sdk


def main():
    parser = argparse.ArgumentParser(description='MOBOT 단순 좌표 이동 — BASE/FLANGE, mm/degree')
    parser.add_argument('--poses', type=Path, default=Path.home()/'.local/state/mobot/simple-points.json')
    parser.add_argument('--port', default='/dev/ttyAMA0')
    parser.add_argument('--speed', type=int, default=5)
    parser.add_argument('--timeout', type=float, default=60)
    parser.add_argument('--list', action='store_true', help='저장 좌표만 표시. 로봇 연결 없음.')
    args = parser.parse_args()
    data = read_points(args.poses)
    if args.list:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    # Validate settings before opening the hardware.
    mover = SimpleMover(None, args.speed, args.timeout)
    sdk = connect(args.port)
    mover.sdk = sdk
    def terminated(*_):
        raise KeyboardInterrupt()
    previous_signals = {}
    for name in ('SIGTERM', 'SIGHUP'):
        if hasattr(signal, name):
            number = getattr(signal, name)
            previous_signals[number] = signal.signal(number, terminated)
    exit_code = 0
    try:
        mover.check_frame()
        print('현재 위치 자동 복귀 없음. 집게·토크는 유지합니다.')
        print('where: 현재 좌표 / save 이름 [replace]: 저장 / list: 목록')
        print('go 이름 또는 go X Y Z RX RY RZ: 해당 좌표로 직선 이동')
        print('좌표 0 0 0 0 0 0은 초기 자세 복귀가 아닙니다. 저장 위치 이름을 사용하세요.')
        print('stop 또는 이동 중 Ctrl+C: 정지 / q: 종료')
        print('전체 경로를 현장에서 확인한 뒤 go를 입력하세요. 카메라 자동 감시는 없습니다.')
        while True:
            try:
                words = shlex.split(input('좌표 > '))
                if not words:
                    continue
                action, values = words[0].lower(), words[1:]
                if action == 'q' and not values:
                    break
                if action == 'where' and not values:
                    print(mover.snapshot())
                elif action == 'save' and (len(values) == 1 or len(values) == 2 and values[1] == 'replace'):
                    current = mover.snapshot()
                    save_point(args.poses, values[0], current, len(values) == 2)
                    print('저장:', values[0], current)
                elif action == 'list' and not values:
                    print(json.dumps(read_points(args.poses)['points'], ensure_ascii=False, indent=2))
                elif action == 'go' and len(values) in (1, 6):
                    target = (read_points(args.poses)['points'][values[0]]['coords'] if len(values) == 1
                              else [float(x) for x in values])
                    print(json.dumps(mover.move(target), ensure_ascii=False))
                elif action == 'stop' and not values:
                    print(json.dumps(mover.stop(), ensure_ascii=False))
                else:
                    print('사용법: where / save 이름 [replace] / list / go 이름 / go X Y Z RX RY RZ / stop / q')
            except (EOFError, KeyboardInterrupt):
                # move() requests stop before propagating cancellation. Keep
                # its outcome visible instead of silently exiting on Ctrl+C.
                if mover.blocked:
                    print(json.dumps(mover.last or {}, ensure_ascii=False))
                    exit_code = 1
                break
            except Exception as exc:
                print('미완료:', exc)
                if mover.blocked:
                    print(json.dumps(mover.last or {}, ensure_ascii=False))
                    exit_code = 1
                    break
    finally:
        for number, handler in previous_signals.items():
            signal.signal(number, handler)
        sdk._serial_port.close()
    return exit_code


if __name__ == '__main__':
    raise SystemExit(main())
