"""Read-only temperature trends from the six-joint report and one servo register."""
import argparse
from datetime import datetime
import json
import math
import os
from pathlib import Path
import time

from framed_socket import FramedMyCobotSocket


LIMITS_C = (60, 60, 60, 70, 60, 60)
# Diagnostic sampling criteria. The motion server owns its own stop conditions.
MIN_HIGH_READS = 3
MIN_HIGH_SECONDS = 1.0
MAX_SAMPLE_GAP = 1.0


class TemperatureReader(FramedMyCobotSocket):
    def __init__(self, host, port, guarded=False, joint=3):
        if type(joint) is not int or not 1 <= joint <= 6:
            raise ValueError('온도 조회 관절은 1~6입니다.')
        self.guarded = guarded
        self.joint = joint
        self.reads = (bytes.fromhex('fe fe 02 e5 fa'),
                      bytes((0xfe, 0xfe, 4, 0x53, joint, 63, 0xfa)))
        super().__init__(host, port)

    def _write(self, command, method=None):
        packet = bytes(command)
        if packet not in self.reads and not (self.guarded and packet == self.GUARD_STATUS):
            raise ValueError('온도 점검에서는 온도 조회만 전송할 수 있습니다.')
        return super()._write(command, method)


def timestamp():
    return datetime.now().astimezone().isoformat(timespec='milliseconds')


def assess_temperature(readings, limit):
    """Classify timestamped replies from one joint and one acquisition path."""
    events = []
    high = []
    normal_before = False
    previous = None
    invalid = gaps = valid = 0

    def finish_high(normal_after):
        if not high:
            return
        span = high[-1][0] - high[0][0]
        if len(high) >= MIN_HIGH_READS and span >= MIN_HIGH_SECONDS:
            result = '고온 응답 지속'
        elif len(high) == 1 and normal_before and normal_after:
            result = '단발 초과 후 복귀'
        else:
            result = '지속 여부 미확인'
        events.append(dict(result=result, count=len(high), first_s=high[0][0],
                           last_s=high[-1][0], span_s=span, peak_C=max(v for _, v in high),
                           below_before=normal_before, below_after=normal_after))
        high.clear()

    for at, value in readings:
        if type(value) is int and previous == (at, value):
            continue
        if previous is not None and not 0 < at - previous[0] <= MAX_SAMPLE_GAP:
            gaps += 1
            finish_high(False)
            previous = None
        if type(value) is not int or not 0 < value <= 255:
            invalid += 1
            finish_high(False)
            previous = None
            continue
        valid += 1
        if value >= limit:
            if not high:
                normal_before = previous is not None and previous[1] < limit
            high.append((at, value))
        else:
            finish_high(True)
        previous = (at, value)
    finish_high(False)

    if any(e['result'] == '고온 응답 지속' for e in events):
        result = '고온 응답 지속'
    elif len(events) > 1 and any(e['below_after'] for e in events[:-1]):
        result = '반복 초과 · 신호 점검'
    elif len(events) > 1:
        result = '지속 여부 미확인'
    elif events:
        result = events[0]['result']
    elif invalid or gaps or not valid:
        result = '판정 보류'
    else:
        result = '관측 중 초과 없음'
    return dict(result=result, limit_C=limit, valid_reads=valid, invalid_reads=invalid,
                gaps=gaps, events=events)


def collect(client, report, seconds, show=print, clock=time.monotonic, sleep=time.sleep):
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError('점검 시간은 양수여야 합니다.')
    if client.guarded:
        client.enable_thermal_reports()
    joint = client.joint
    report['joint'] = joint
    report['guard_warning'] = client.thermal_warning
    if report['guard_warning']:
        show('보호 정지 기록 · ' + report['guard_warning'])
    bulk_series = [[] for _ in LIMITS_C]
    direct_series = []
    direct_key = f'J{joint}_register'
    start = clock()
    deadline = start + seconds
    try:
        while not report['samples'] or clock() < deadline:
            row = {'requested_at': timestamp()}
            report['samples'].append(row)
            bulk = client.get_servo_temps_bulk()
            elapsed = clock() - start
            row.update(bulk_at=timestamp(), bulk_C=bulk, bulk_elapsed_s=elapsed)
            if not isinstance(bulk, (list, tuple)) or len(bulk) != 6:
                raise ValueError('6축 온도 응답을 확인할 수 없습니다.')
            for series, value in zip(bulk_series, bulk):
                series.append((elapsed, value))
            value = client.get_servo_data(joint, 63)
            elapsed = clock() - start
            row.update({f'j{joint}_register_at': timestamp(), f'j{joint}_register_C': value,
                        'direct_elapsed_s': elapsed})
            direct_series.append((elapsed, value))
            show('6축 ' + ' / '.join(str(v) for v in bulk) + f' °C · J{joint} 개별 {value} °C')
            sleep(max(0., min(.5, deadline - clock())))
    finally:
        report['guard_warning'] = client.thermal_warning or report['guard_warning']
        report['criteria'] = dict(min_high_reads=MIN_HIGH_READS, min_high_s=MIN_HIGH_SECONDS,
                                  max_gap_s=MAX_SAMPLE_GAP)
        report['trends'] = {f'bulk_J{i}': assess_temperature(series, LIMITS_C[i - 1])
                            for i, series in enumerate(bulk_series, 1)}
        report['trends'][direct_key] = assess_temperature(direct_series, LIMITS_C[joint - 1])
    exceptional = []
    for key, trend in report['trends'].items():
        if trend['result'] != '관측 중 초과 없음':
            detail = f"{key} {trend['result']}"
            if trend['invalid_reads'] or trend['gaps']:
                detail += f" (무효 {trend['invalid_reads']}회, 조회 간격 초과·역전 {trend['gaps']}회)"
            exceptional.append(detail)
    report['result'] = ' / '.join(exceptional) if exceptional else '관측 시간 동안 기준 초과 없음'
    if report['guard_warning']:
        report['result'] += ' · 보호 정지 기록 있음'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='192.0.2.25')
    parser.add_argument('--port', type=int, default=9000)
    parser.add_argument('--seconds', type=float, default=30.)
    parser.add_argument('--guarded', action='store_true', help='v5.17 Pi 서버의 현재 온도 정지 상태도 조회')
    parser.add_argument('--joint', type=int, choices=range(1, 7), default=3,
                        help='6축 조회와 별도로 읽을 개별 온도 관절 번호 (기본 J3)')
    args = parser.parse_args()
    folder = Path(os.environ.get('LOCALAPPDATA',Path.home()))/'vision-stack-test'/'temperature-checks'
    folder.mkdir(exist_ok=True, parents=True)
    output = folder/(datetime.now().strftime('%Y%m%d-%H%M%S-%f')+'.json')
    report = {'began':timestamp(),'guarded':args.guarded,'requested_seconds':args.seconds,'samples':[]}
    client = None
    print(f'온도 읽기 전용 점검 · 6축 온도와 J{args.joint} 개별 온도 비교')
    print('두 값은 같은 서보의 측정값입니다. 점검 중 Ctrl+C로 끝낼 수 있습니다.')
    try:
        client = TemperatureReader(args.host, args.port, args.guarded, args.joint)
        collect(client,report,args.seconds)
    except KeyboardInterrupt:
        report['result'] = '사용자 중단'
    except (OSError, ValueError, RuntimeError) as exc:
        report.update(result='조회 미완료',reason=str(exc))
    finally:
        if client is not None:
            client.close()
        report['finished'] = timestamp()
        temp = output.with_suffix('.tmp')
        temp.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n', encoding='utf-8')
        temp.replace(output)
    print(report['result'], report.get('reason',''))
    print('기록', output)
    return 0 if report['result'] == '관측 시간 동안 기준 초과 없음' else 1


if __name__ == '__main__':
    raise SystemExit(main())
