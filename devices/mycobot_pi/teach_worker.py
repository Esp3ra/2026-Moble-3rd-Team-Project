"""Single-UART-owner JSON-line worker for the operator teaching application.

No camera, automatic homing, torque tuning, implicit grip, or motion retry.
Only the main thread touches the SDK. Input/watchdog threads request cancellation.
"""
import argparse
from copy import deepcopy
import contextlib
import json
import math
import os
from pathlib import Path
import queue
import signal
import sys
import threading
import time
import uuid

try:
    from .simple_move import SimpleMover, connect, error, pose, ERROR_MESSAGES
    from .teach_model import validate_step
except ImportError:
    from simple_move import SimpleMover, connect, error, pose, ERROR_MESSAGES
    from teach_model import validate_step


CAPTURE_STABLE_WINDOW_SECONDS = 2.0
CAPTURE_TIMEOUT_SECONDS = 15.0
CAPTURE_MIN_SAMPLES = 5
CAPTURE_PAIR_TOLERANCE_DEG = .2
MOVE_STABLE_WINDOW_SECONDS = 1.0
MOVE_MIN_STABLE_SAMPLES = 3
MOVE_JOINT_STABILITY_DEG = .2
MOVE_POSITION_STABILITY_MM = 1.0
MOVE_ORIENTATION_STABILITY_DEG = .5
POSITION_DIAGNOSTICS_TIMEOUT_SECONDS = 15.0
GRIP_ARM_CHANGE_LIMIT_DEG = 2.0


def read_response_diagnostic(value):
    """Bounded numeric-only preview: never stringify unexpected SDK objects."""
    def scalar(item):
        if item is None or type(item) is bool:
            return item
        if type(item) in (int, float):
            if type(item) is float and not math.isfinite(item):
                return 'NaN' if math.isnan(item) else 'Infinity' if item > 0 else '-Infinity'
            return item if abs(item) <= 1e12 else '<out of range>'
        return '<not recorded>'

    kind = type(value)
    return dict(response_type=kind.__name__[:80],
                response_length=len(value) if kind in (list, tuple, dict, str, bytes, bytearray) else None,
                response_preview=[scalar(item) for item in value[:8]] if kind in (list, tuple) else scalar(value))


class Cancelled(RuntimeError):
    pass


class Terminated(Cancelled):
    """Process shutdown must exit rather than become a recoverable UI error."""


class TeachController:
    def __init__(self, sdk, cancel=None, emit=None, journal=None, clock=time.monotonic, sleep=time.sleep, gate=None, restore_state=True):
        self.io = SimpleMover(sdk, clock=clock, sleep=sleep)
        self.cancel = cancel or threading.Event()
        self.emit = emit or (lambda event, data: None)
        self.clock, self.sleep = clock, sleep
        # Optional production control hook. The GUI retains its existing
        # cancellation policy; only the UART owner ever invokes this hook.
        self.gate, self.calling_gate = gate, False
        self.journal = Path(journal) if journal else None
        self.mode, self.needs_hold, self.blocked = 'holding', False, False
        self.active, self.cleanup = False, False
        self.session = uuid.uuid4().hex
        self.last_result = None
        self.motion_observation = None
        self.last_grip_observation = None
        self.grip_observation_pending = False
        self.step_context = None
        if self.journal:
            self.journal.parent.mkdir(parents=True, exist_ok=True)
            saved = self.journal.with_suffix('.state.json')
            if restore_state and saved.exists():
                previous = json.loads(saved.read_text(encoding='utf-8'))
                self.needs_hold = previous.get('needs_hold') is not False
                self.blocked = previous.get('blocked') is not False or previous.get('active') is not False
                self.mode = 'released' if self.needs_hold else 'blocked' if self.blocked else 'holding'

    def record(self, event, **data):
        if self.journal:
            with self.journal.open('a', encoding='utf-8') as output:
                output.write(json.dumps(dict(time=time.time(), session=self.session, event=event, **data), ensure_ascii=False)+'\n')
                output.flush()

    def persist(self):
        if self.journal:
            path = self.journal.with_suffix('.state.json')
            pending = path.with_suffix('.tmp')
            pending.write_text(json.dumps(dict(needs_hold=self.needs_hold, blocked=self.blocked,
                                               active=self.active, mode=self.mode)), encoding='utf-8')
            os.replace(str(pending), str(path))

    def checkpoint(self, deadline=None):
        if not self.cleanup and self.cancel.is_set():
            raise Cancelled('사용자 정지 또는 연결 감시로 중단했습니다. 자동 재개하지 않습니다.')
        if not self.cleanup and self.gate is not None and not self.calling_gate:
            self.calling_gate = True
            try:
                self.gate()
            finally:
                self.calling_gate = False
            if self.cancel.is_set():
                raise Cancelled('사용자 정지 또는 연결 감시로 중단했습니다. 자동 재개하지 않습니다.')
        if deadline is not None and self.clock() >= deadline:
            raise TimeoutError('동작 완료 확인 시간이 초과됐습니다.')

    def call(self, method, *args):
        self.checkpoint()
        result = self.io.call(method, *args)
        self.checkpoint()
        return result

    def read(self, method, valid, *args, deadline=None):
        for attempt in range(1, 3):
            self.checkpoint(deadline)
            started = self.clock()
            try:
                value = self.call(method, *args)
            except (OSError, TimeoutError) as exc:
                self.record('read_miss', method=method, reason='exception', message=str(exc),
                            attempt=attempt, elapsed_ms=round((self.clock()-started)*1000, 3),
                            step_context=deepcopy(self.step_context))
            else:
                elapsed_ms = round((self.clock()-started)*1000, 3)
                self.checkpoint(deadline)
                if valid(value):
                    return value
                self.record('read_miss', method=method, reason='invalid_result', attempt=attempt,
                            elapsed_ms=elapsed_ms, step_context=deepcopy(self.step_context),
                            **read_response_diagnostic(value))
            self.checkpoint(deadline)
        raise RuntimeError('상태 응답 확인 실패: '+method)

    @staticmethod
    def six(value):
        return isinstance(value, list) and len(value) == 6 and all(type(x) in (int, float) and math.isfinite(x) for x in value)

    def bit(self, name, deadline=None):
        return self.read(name, lambda x: type(x) is int and x in (0, 1), deadline=deadline)

    def fault(self, allow=False, deadline=None):
        value = self.read('get_error_information', lambda x: type(x) is int and x >= 0, deadline=deadline)
        if value and not allow:
            raise RuntimeError('장치 오류 '+str(value)+': '+ERROR_MESSAGES.get(value, '장치 상태를 확인하세요.'))
        return value

    def frames(self, deadline=None):
        for method in ('get_reference_frame', 'get_end_type', 'get_fresh_mode'):
            if self.bit(method, deadline) != 0:
                raise RuntimeError('BASE/FLANGE/보간 모드가 다릅니다: '+method)

    def snapshot(self, deadline=None):
        self.frames(deadline)
        data = dict(angles=self.read('get_angles', self.six, deadline=deadline),
                    coords=self.read('get_coords', self.six, deadline=deadline),
                    gripper=self.read('get_gripper_value', lambda x: type(x) is int and 0 <= x <= 100, deadline=deadline),
                    fault=self.fault(allow=True, deadline=deadline), moving=self.bit('is_moving', deadline),
                    gripper_moving=self.bit('is_gripper_moving', deadline), enabled=self.bit('is_all_servo_enable', deadline))
        # Temperature is informational and never synthesized from a failed reply.
        try:
            temps = self.call('get_servo_temps')
            data['temperatures'] = temps if self.six(temps) else None
        except (OSError, TimeoutError):
            data['temperatures'] = None
        if data['fault']:
            self.blocked = True
        if data['enabled'] != 1:
            self.needs_hold = True
        self.mode = 'released' if self.needs_hold else 'blocked' if self.blocked else 'holding'
        data['mode'] = self.mode
        self.persist()
        self.checkpoint(deadline)
        return data

    def ready(self, deadline=None):
        if self.needs_hold:
            raise RuntimeError('관절이 풀렸거나 고정 확인이 필요합니다. 팔을 받친 채 고정부터 하세요.')
        if self.blocked:
            raise RuntimeError('중단 상태입니다. 현장 확인 후 오류 확인/복구를 눌러야 합니다.')
        self.frames(deadline)
        self.fault(deadline=deadline)
        if self.bit('is_moving', deadline) or self.bit('is_gripper_moving', deadline) or self.bit('is_all_servo_enable', deadline) != 1:
            raise RuntimeError('팔·집게 정지와 관절 연결 상태를 확인할 수 없습니다.')

    def position_diagnostics(self):
        """Read register 23 twice through the existing UART owner; never write."""
        deadline = self.clock()+POSITION_DIAGNOSTICS_TIMEOUT_SECONDS
        self.last_result = None
        self.ready(deadline)
        reads = []
        for _ in range(2):
            values = []
            reads.append(values)
            for joint in range(1, 7):
                self.checkpoint(deadline)
                self.fault(deadline=deadline)
                try:
                    # No read() retry: precisely two API reads per joint on
                    # success, and no fabricated value on unsupported replies.
                    value = self.call('get_servo_data', joint, 23)
                except Cancelled:
                    raise
                except (AttributeError, NotImplementedError, OSError) as exc:
                    raise RuntimeError('위치 설정 진단 실패: J%s 주소 23 읽기: %s' %
                                       (joint, str(exc) or type(exc).__name__)) from exc
                self.checkpoint(deadline)
                if type(value) is not int or not 0 <= value <= 255:
                    raise RuntimeError('위치 설정 진단 실패: J%s 주소 23 응답이 유효한 정수 바이트가 아닙니다: %r' %
                                       (joint, value))
                values.append(value)
        snapshot = self.snapshot(deadline)
        if snapshot['fault']:
            raise RuntimeError('위치 설정 진단 중 장치 오류: '+str(snapshot['fault']))
        self.checkpoint(deadline)
        consistent = reads[0] == reads[1]
        values = list(reads[1]) if consistent else None
        result = dict(snapshot=snapshot, servo_position_register23=values,
                      consistent=consistent, reads=reads,
                      meanings=[{0: 'smooth', 4: 'precision'}.get(a, 'unknown')
                                if a == b else 'unknown' for a, b in zip(*reads)])
        self.last_result = deepcopy(result)
        self.record('position_diagnostics', **result)
        return result

    def capture(self):
        deadline = self.clock()+CAPTURE_TIMEOUT_SECONDS
        self.ready(deadline)
        rows = []
        while True:
            before = self.read('get_angles', self.six, deadline=deadline)
            row = self.snapshot(deadline)
            after = self.read('get_angles', self.six, deadline=deadline)
            self.checkpoint(deadline)
            if row['mode'] != 'holding' or row['moving'] or row['gripper_moving'] or row['fault'] or row['enabled'] != 1:
                raise RuntimeError('목표 자세와 관절 고정·팔·집게 정지 상태를 확인한 뒤 저장하세요.')
            # Bracket the entire snapshot so its angles and coordinates come
            # from one stationary observation, never from averaged poses.
            paired_error = max(max(values)-min(values) for values in zip(before, row['angles'], after))
            if paired_error > CAPTURE_PAIR_TOLERANCE_DEG:
                self.record('capture_sample_rejected', joint_span_deg=paired_error)
                raise RuntimeError('목표 자세 관측 중 관절이 달라져 저장하지 않았습니다. 기존 저장 자세는 유지됩니다.')
            if any(max(abs(a-b) for a,b in zip(previous['angles'], row['angles'])) > .5 or
                   error(previous['coords'],row['coords'])[0] > 1 or
                   error(previous['coords'],row['coords'])[1] > .5 for _, previous in rows):
                raise RuntimeError('목표 자세가 확인 중 달라져 저장하지 않았습니다. 처진 위치로 목표를 바꾸지 않습니다.')
            rows.append((self.clock(), deepcopy(row)))
            stable_seconds = rows[-1][0]-rows[0][0]
            if len(rows) >= CAPTURE_MIN_SAMPLES and stable_seconds >= CAPTURE_STABLE_WINDOW_SECONDS:
                self.checkpoint(deadline)
                self.record('capture_complete', stable_seconds=stable_seconds, samples=len(rows),
                            target_source='first_observation')
                # Preserve the operator's first intended pose, including when
                # later observations vary slightly within the accepted bounds.
                return rows[0][1]
            self.sleep(min(.2, max(0, deadline-self.clock())))
            self.checkpoint(deadline)

    def acknowledge(self, method, *args):
        self.record('command', method=method, args=args)
        reply = self.call(method, *args)
        self.record('acknowledgement', method=method, reply=reply)
        if type(reply) is not int or reply != 1:
            raise RuntimeError('명령 접수 응답이 불명확합니다. 재전송하지 않습니다: '+method)

    def halt(self, stop_gripper=True):
        self.cleanup = True
        result = {}
        self.blocked = True
        self.mode = 'released' if self.needs_hold else 'blocked'
        try:
            for name in ('stop', 'clear_queue'):
                try:
                    value = self.io.call(name)
                    result[name] = value if type(value) is int and value == 1 else '응답 불명: '+repr(value)
                except BaseException as exc:
                    result[name] = str(exc) or type(exc).__name__
            try:
                moving = self.io.read('is_gripper_moving', lambda x: type(x) is int and x in (0, 1))
                if moving == 1 and stop_gripper:
                    result['gripper_stop'] = self.io.call('gripper_stop')
                result['gripper_moving'] = self.io.read('is_gripper_moving', lambda x: type(x) is int and x in (0, 1))
            except BaseException as exc:
                result['gripper_moving'] = str(exc) or type(exc).__name__
            try:
                result['moving'] = self.io.read('is_moving', lambda x: type(x) is int and x in (0, 1))
            except BaseException as exc:
                result['moving'] = str(exc) or type(exc).__name__
        finally:
            self.active = False
            self.cleanup = False
            self.persist()
        self.record('halt', result=result)
        return result

    def move(self, step):
        self.motion_observation = None
        self.ready()
        began = self.clock()
        deadline = began+60
        self.acknowledge('send_angles', step['angles'], step['speed'])
        stable_rows = []
        observed_samples = 0
        while True:
            self.checkpoint(deadline)
            self.sleep(.3)
            self.checkpoint(deadline)
            self.fault(deadline=deadline)
            moving = self.bit('is_moving', deadline)
            if moving:
                stable_rows.clear()
                continue
            before = self.read('get_angles', self.six, deadline=deadline)
            coords = self.read('get_coords', self.six, deadline=deadline)
            angles = self.read('get_angles', self.six, deadline=deadline)
            delta = max(abs(a-b) for a,b in zip(angles, step['angles']))
            distance, angle = error(coords, step['coords'])
            # A stopped flag can precede the servo's final settling. Bracket
            # coordinates with angles and require a whole stable time window.
            # Residual error against the taught target remains diagnostic only.
            moving = self.bit('is_moving', deadline)
            observed_samples += 1
            sampled_at = self.clock()
            paired_span = max(abs(a-b) for a,b in zip(before, angles))
            reset_reason = None
            if moving:
                reset_reason = 'arm_moving'
            elif paired_span > MOVE_JOINT_STABILITY_DEG+1e-9:
                reset_reason = 'joint_sample_changed'
            sample_valid = reset_reason is None
            if not sample_valid:
                stable_rows.clear()
            else:
                # Compare against every sample, including both angle reads,
                # rather than only the last sample: slow drift must not pass.
                for _, old_before, old_angles, old_coords in stable_rows:
                    span = max(max(values)-min(values)
                               for values in zip(old_before, old_angles, before, angles))
                    position_span, orientation_span = error(coords, old_coords)
                    if (span > MOVE_JOINT_STABILITY_DEG+1e-9 or
                            position_span > MOVE_POSITION_STABILITY_MM+1e-9 or
                            orientation_span > MOVE_ORIENTATION_STABILITY_DEG+1e-9):
                        reset_reason = 'pose_changed'
                        stable_rows.clear()
                        break
                stable_rows.append((sampled_at, before, angles, coords))
            stable_seconds = sampled_at-stable_rows[0][0] if stable_rows else 0.
            pose_stable = (len(stable_rows) >= MOVE_MIN_STABLE_SAMPLES and
                           stable_seconds >= MOVE_STABLE_WINDOW_SECONDS)
            stability = dict(arrival_policy='controller_stopped_and_pose_stable',
                             pose_stable=pose_stable, stable_seconds=stable_seconds,
                             required_stable_seconds=MOVE_STABLE_WINDOW_SECONDS,
                             required_stable_samples=MOVE_MIN_STABLE_SAMPLES,
                             observed_samples=observed_samples, stable_samples=len(stable_rows),
                             settled_samples=len(stable_rows))
            observation = dict(angles=angles, coords=coords, joint_error_deg=delta,
                               position_error_mm=distance, angle_error_deg=angle,
                               elapsed_seconds=sampled_at-began, angles_before=before,
                               paired_joint_span_deg=paired_span, sample_valid=sample_valid,
                               moving=moving, stability_reset_reason=reset_reason,
                               target_angles=step['angles'], target_coords=step['coords'],
                               pose_error_is_diagnostic=True, target_pose_verified=False,
                               **stability)
            self.motion_observation = observation
            self.record('motion_observation', **observation)
            self.emit('motion_observation', observation)
            self.checkpoint(deadline)
            if pose_stable:
                self.fault(deadline=deadline)
                self.checkpoint(deadline)
                return dict(angles=angles, coords=coords, joint_error_deg=delta,
                            position_error_mm=distance, angle_error_deg=angle,
                            elapsed_seconds=observation['elapsed_seconds'],
                            pose_error_is_diagnostic=True, target_pose_verified=False,
                            **stability)

    def publish_grip_observation(self, observation):
        # Keep the offending/partial sample, never just the previous good one.
        self.last_grip_observation = deepcopy(observation)
        self.record('gripper_observation', **observation)
        self.emit('gripper_observation', deepcopy(observation))

    def grip(self, step):
        began = self.clock()
        deadline = began+20
        self.ready(deadline)
        anchor = self.read('get_angles', self.six, deadline=deadline)
        baseline = dict(phase='before_command', sample_stage='command_ack', sample_index=0,
                        step_context=deepcopy(self.step_context), anchor_angles=list(anchor),
                        angles=None, joint_delta_deg=None, arm_delta_deg=None,
                        changed_joints=[], arm_moving=None, guard_reason=None,
                        arm_change_limit_deg=GRIP_ARM_CHANGE_LIMIT_DEG,
                        requested=step['value'], actual=None, moving=None,
                        expect_min=step['expect_min'], expect_max=step['expect_max'],
                        elapsed_seconds=self.clock()-began, settled_samples=0)
        self.last_grip_observation = deepcopy(baseline)
        self.record('gripper_baseline', **baseline)
        self.acknowledge('set_gripper_value', step['value'], step['speed'])
        settled = 0
        sample_index = 0
        while True:
            self.checkpoint(deadline)
            self.sleep(.3)
            self.checkpoint(deadline)
            sample_index += 1
            observation = dict(baseline, phase='monitoring', sample_index=sample_index,
                               settled_samples=settled, sample_stage='fault')
            try:
                self.fault(deadline=deadline)
                observation['sample_stage'] = 'arm_motion'
                observation['arm_moving'] = self.bit('is_moving', deadline)
                if observation['arm_moving']:
                    observation['guard_reason'] = 'arm_moving'
                    raise RuntimeError('집게 동작 중 팔이 움직인다는 응답이 있습니다.')
                observation['sample_stage'] = 'angles'
                current = self.read('get_angles', self.six, deadline=deadline)
                deltas = [b-a for a, b in zip(anchor, current)]
                observation.update(angles=list(current), joint_delta_deg=deltas,
                                   arm_delta_deg=max(abs(x) for x in deltas),
                                   changed_joints=[i+1 for i, x in enumerate(deltas)
                                                   if abs(x) > GRIP_ARM_CHANGE_LIMIT_DEG])
                observation['sample_stage'] = 'pose_guard'
                if observation['changed_joints']:
                    observation['guard_reason'] = 'arm_pose_changed'
                    raise RuntimeError('집게 동작 중 팔 자세가 달라졌습니다.')
                observation['sample_stage'] = 'gripper_value'
                value = self.read('get_gripper_value', lambda x: type(x) is int and 0 <= x <= 100, deadline=deadline)
                observation['actual'] = value
                observation['sample_stage'] = 'gripper_motion'
                moving = self.bit('is_gripper_moving', deadline)
                settled = settled+1 if moving == 0 else 0
                observation.update(moving=moving, settled_samples=settled, sample_stage='complete')
            except BaseException:
                # Preserve evidence in memory; defer disk/protocol output until
                # after halt so diagnostics cannot delay stopping the device.
                observation['elapsed_seconds'] = self.clock()-began
                self.last_grip_observation = deepcopy(observation)
                self.grip_observation_pending = True
                raise
            observation['elapsed_seconds'] = self.clock()-began
            self.publish_grip_observation(observation)
            self.checkpoint(deadline)
            if settled >= 3:
                if not step['expect_min'] <= value <= step['expect_max']:
                    raise RuntimeError('집게 정지값 %s이 등록 범위 %s~%s 밖입니다.' % (value,step['expect_min'],step['expect_max']))
                return dict(gripper=value, requested=step['value'], physical_grasp_verified=False)

    def home(self, speed=5):
        self.ready()
        target = [0.0]*6
        coords = self.read('angles_to_coords', self.six, target)
        step = dict(kind='move', label='관절 0도 자세', angles=target, coords=coords, speed=speed)
        validate_step(step, expanded=True)
        return self.move(step)

    def execute(self, step, context=None):
        self.motion_observation = None
        self.last_grip_observation = None
        self.grip_observation_pending = False
        step = validate_step(deepcopy(step), expanded=True)
        self.step_context = dict(index=None, total=None, label=step['label'], kind=step['kind'])
        if context is not None:
            self.step_context.update(context)
        self.record('step_start', step_context=self.step_context, step=step)
        if step['kind'] == 'move':
            return self.move(step)
        if step['kind'] == 'grip':
            return self.grip(step)
        end = self.clock()+step['seconds']
        while self.clock() < end:
            self.checkpoint()
            self.sleep(min(.1,end-self.clock()))
        self.checkpoint()
        return {'waited_seconds': step['seconds']}

    def run(self, steps):
        if not isinstance(steps, list) or not 1 <= len(steps) <= 300:
            raise ValueError('등록된 동작 1~300개가 필요합니다.')
        steps = [validate_step(deepcopy(x), expanded=True) for x in steps]
        if steps[0]['kind'] != 'move':
            raise ValueError('시퀀스 첫 동작은 시작 자세여야 합니다.')
        self.ready()
        angles = self.read('get_angles', self.six)
        if max(abs(a-b) for a,b in zip(angles,steps[0]['angles'])) > 3:
            raise ValueError('현재 자세가 첫 위치와 다릅니다. 먼저 첫 위치를 선택해 단일 이동 시험을 하세요.')
        results = []
        for i, step in enumerate(steps):
            self.checkpoint()
            self.emit('progress', {'index': i+1, 'total': len(steps), 'label': step['label']})
            result = self.execute(step, context=dict(index=i+1, total=len(steps)))
            results.append(result)
            self.record('step_complete', index=i, step=step, result=result)
        self.checkpoint()
        return dict(completed_steps=len(results), results=results, physical_assembly_verified=False)

    def release(self):
        self.ready()
        self.acknowledge('stop'); self.acknowledge('clear_queue')
        self.needs_hold = True
        self.mode = 'released'
        self.persist()  # Retain partial-release evidence even if connection drops.
        for joint in range(1,7):
            self.acknowledge('release_servo', joint)
        return dict(mode='released', gripper_unchanged=True, message='J1~J6 해제 요청 완료. 팔을 계속 받치고, 맞춘 뒤 고정하세요.')

    def hold(self):
        self.fault()
        self.acknowledge('stop'); self.acknowledge('clear_queue')
        self.needs_hold = True
        self.persist()
        for joint in range(1,7):
            self.acknowledge('focus_servo', joint)
            if self.read('is_servo_enable',lambda x: type(x) is int and x in (0,1),joint) != 1:
                raise RuntimeError('관절 고정 응답 미확인. 계속 받치세요: J'+str(joint))
        self.needs_hold, self.blocked, self.mode = False, False, 'holding'
        self.persist()
        result = self.snapshot()
        if result['mode'] != 'holding':
            raise RuntimeError('관절 고정 후 상태를 확인하지 못했습니다. 팔을 계속 받치세요.')
        result.update(capture_required=True, support_release_verified=False,
                      message='J1~J6 고정 응답을 확인했습니다. 의도한 목표 자세를 유지한 채 별도로 자세를 저장하세요. 손 지지 해제 후의 자세 유지는 별도로 확인해야 합니다.')
        return result

    def joint_control_ready(self, holding=False):
        # Other joints may intentionally be released during individual teach.
        # A hold can resolve an earlier blocked state; a release cannot.
        if self.blocked and not holding:
            raise RuntimeError('중단 상태입니다. 관절 고정 또는 오류 확인/복구부터 하세요.')
        self.frames()
        self.fault()
        if self.bit('is_moving') or self.bit('is_gripper_moving'):
            raise RuntimeError('개별 관절 조정 전에 팔과 집게가 정지해야 합니다.')

    def _joint_control(self, joint, holding):
        # Persist uncertainty before stop/clear or a selected-servo command.
        # An ambiguous focus acknowledgement must never enable movement.
        self.needs_hold, self.mode = True, 'released'
        self.persist()
        self.acknowledge('stop'); self.acknowledge('clear_queue')
        self.fault()
        if self.bit('is_moving') or self.bit('is_gripper_moving'):
            raise RuntimeError('개별 관절 조정 전 정지 상태를 확인하지 못했습니다.')
        self.acknowledge('focus_servo' if holding else 'release_servo', joint)
        states = [self.read('is_servo_enable', lambda x: type(x) is int and x in (0, 1), axis)
                  for axis in range(1, 7)]
        if states[joint-1] != int(holding):
            raise RuntimeError('선택 관절의 %s 응답을 확인하지 못했습니다. 계속 받치세요: J%s' %
                               ('고정' if holding else '해제', joint))
        result = self.snapshot()
        if result['fault'] or result['moving'] or result['gripper_moving']:
            raise RuntimeError('개별 관절 조정 후 오류 또는 움직임이 감지됐습니다. 계속 받치세요.')
        all_held = all(state == 1 for state in states)
        if result['enabled'] != int(all_held):
            raise RuntimeError('개별 관절 상태와 전체 고정 응답이 일치하지 않습니다. 계속 받치세요.')
        if holding and all_held:
            self.needs_hold, self.blocked, self.mode = False, False, 'holding'
        # Partial holds leave both the support requirement and any earlier
        # blocked state in place until all six joints are positively verified.
        self.persist()
        result.update(joint=joint, joint_states=states, needs_hold=self.needs_hold,
                      blocked=self.blocked, mode=self.mode, gripper_unchanged=True,
                      support_release_verified=False,
                      capture_required=holding and all_held,
                      message=('J%s 고정 확인. %s' %
                               (joint, '모든 관절 고정이 확인됐습니다. 목표 자세는 별도로 저장하세요.'
                                if all_held else '아직 풀린 관절이 있습니다. 팔을 계속 받치세요.'))
                              if holding else 'J%s 해제 확인. 팔·손목·부품을 계속 받치세요.' % joint)
        return result

    def release_joint(self, joint):
        return self._joint_control(joint, holding=False)

    def hold_joint(self, joint):
        return self._joint_control(joint, holding=True)

    def recover(self):
        code = self.fault(allow=True)
        if code not in (0,32,33,34):
            raise RuntimeError('자동 해제 대상이 아닌 장치 오류입니다: '+str(code))
        stopped = self.halt()
        if any(type(stopped.get(k)) is not int or stopped[k] != wanted
               for k,wanted in (('stop',1),('clear_queue',1),('moving',0),('gripper_moving',0))):
            raise RuntimeError('정지·대기열 정리를 확인하지 못해 오류를 해제하지 않았습니다.')
        if code:
            self.acknowledge('clear_error_information')
        for _ in range(3):
            self.fault(); self.sleep(.2)
        self.blocked = False
        self.mode = 'released' if self.needs_hold else 'holding'
        self.persist()
        return self.snapshot()

    def handle(self, op, args):
        # Validation/read-only failures belong to this request, not the last
        # movement. serve() must never attach an earlier failure as new evidence.
        self.last_result = None
        if op == 'stop':
            return self.halt()
        if op in ('snapshot','capture','position_diagnostics'):
            return getattr(self,op)()
        if op in ('release','hold','release_joint','hold_joint') and args.get('supported') is not True:
            raise ValueError('팔·손목·잡힌 부품을 받친 확인이 필요합니다.')
        if op in ('move','grip','run','recover','home') and args.get('confirmed') is not True:
            raise ValueError('현장 확인 후 실행 버튼을 눌러주세요.')
        if type(args.get('simulation',False)) is not bool:
            raise ValueError('연습 모드 표시가 올바르지 않습니다.')
        if args.get('simulation') is True:
            raise ValueError('연습 프로젝트는 실제 로봇에서 실행할 수 없습니다.')
        if op not in ('release','hold','release_joint','hold_joint','move','grip','run','recover','home'):
            raise ValueError('지원하지 않는 요청입니다: '+str(op))
        if op in ('release_joint','hold_joint'):
            if type(args.get('joint')) is not int or not 1 <= args['joint'] <= 6:
                raise ValueError('관절 번호는 1~6의 정수입니다.')
            # Reject non-idle or invalid preconditions without issuing stop,
            # queue-clear, servo or gripper commands as validation side effects.
            self.joint_control_ready(holding=op == 'hold_joint')
        if op in ('move','grip'):
            step = dict(args, kind=op, label=args.get('label','단일 시험'))
            validate_step(step, expanded=True)
        if op == 'home' and (type(args.get('speed',5)) is not int or not 1 <= args.get('speed',5) <= 100):
            raise ValueError('이동 속도는 1~100의 정수입니다.')
        if op == 'run':
            # Validate the entire list before any possible motion.
            if not isinstance(args.get('steps'), list) or not 1 <= len(args['steps']) <= 300:
                raise ValueError('실행 동작 목록이 필요합니다.')
            for step in args['steps']:
                validate_step(step, expanded=True)
            if args['steps'][0]['kind'] != 'move':
                raise ValueError('시퀀스 첫 동작은 시작 자세여야 합니다.')
        self.active = True
        self.motion_observation = None
        self.last_grip_observation = None
        self.grip_observation_pending = False
        self.step_context = None
        self.persist()
        self.record('operation_start', op=op, args=args)
        try:
            if op in ('move','grip'):
                result = self.execute(step)
            elif op == 'run':
                result = self.run(args['steps'])
            elif op == 'home':
                result = self.home(args.get('speed',5))
            elif op in ('release_joint','hold_joint'):
                result = getattr(self,op)(args['joint'])
            else:
                result = getattr(self,op)()
            self.checkpoint()
            self.last_result = result
            self.record('operation_complete', op=op, result=result)
            return result
        except BaseException as exc:
            stop = self.halt(stop_gripper=op not in ('release_joint','hold_joint'))
            self.last_result = dict(message=str(exc) or type(exc).__name__, stop=stop, mode=self.mode)
            if self.step_context is not None:
                self.last_result['step_context'] = deepcopy(self.step_context)
            if self.motion_observation is not None:
                # This is the last pre-halt observation, not a new state read.
                self.last_result['observation'] = deepcopy(self.motion_observation)
            if self.last_grip_observation is not None:
                self.last_result['gripper_observation'] = deepcopy(self.last_grip_observation)
            if self.grip_observation_pending:
                try:
                    self.record('gripper_observation', **self.last_grip_observation)
                except Exception as log_error:
                    self.last_result['diagnostic_log_error'] = str(log_error)
                finally:
                    self.grip_observation_pending = False
            self.record('operation_incomplete', op=op, **self.last_result)
            raise
        finally:
            self.active = False
            self.persist()


def serve(controller):
    requests = queue.Queue()
    protocol_output = sys.stdout
    busy, closed = threading.Event(), threading.Event()
    output_lock = threading.Lock()
    last_input = [time.monotonic()]
    current_id = [None]

    def send(event, data, request_id=None, ok=True):
        row = {'id':request_id, 'event':event, 'ok':ok, 'data':data}
        if not ok:
            row['message'] = data.get('message','요청 실패')
        try:
            with output_lock:
                protocol_output.write(json.dumps(row,ensure_ascii=False)+'\n'); protocol_output.flush()
        except (BrokenPipeError,OSError):
            controller.cancel.set(); closed.set()

    controller.emit = lambda event,data: send(event,data,current_id[0])

    def reader():
        try:
            for line in sys.stdin:
                last_input[0] = time.monotonic()
                if len(line) > 262144:
                    send('error',{'message':'요청이 너무 큽니다.'},ok=False); continue
                try:
                    request = json.loads(line)
                    if not isinstance(request,dict) or not isinstance(request.get('id'),str):
                        raise ValueError('요청 ID가 필요합니다.')
                except (ValueError,TypeError) as exc:
                    send('error',{'message':str(exc)},ok=False); continue
                op=request.get('op')
                if op == 'ping':
                    send('pong',{},request['id']); continue
                if op in ('stop','disconnect'):
                    controller.cancel.set()
                    requests.put(request)
                elif busy.is_set():
                    send('error',{'message':'다른 동작이 진행 중입니다.'},request['id'],False)
                else:
                    busy.set(); requests.put(request)
        finally:
            closed.set(); controller.cancel.set(); requests.put({'id':'connection_closed','op':'disconnect'})

    def watchdog():
        while not closed.wait(.5):
            if time.monotonic()-last_input[0] > 10:
                controller.cancel.set(); closed.set()
                requests.put({'id':'heartbeat_lost','op':'disconnect'})
                return

    threading.Thread(target=reader,daemon=True).start()
    threading.Thread(target=watchdog,daemon=True).start()
    send('ready',{'session':controller.session,'pid':os.getpid(),'mode':controller.mode,'motion_started':False})
    try:
        while True:
            request=requests.get()
            current_id[0]=request['id']
            op=request.get('op')
            if op == 'disconnect':
                # Even if the previous movement already stopped, queued device
                # targets are cleared before releasing serial ownership.
                with contextlib.redirect_stdout(sys.stderr):
                    stopped = controller.halt()
                send('result',stopped,request['id']); break
            if op == 'stop':
                with contextlib.redirect_stdout(sys.stderr):
                    stopped = controller.halt()
                send('result',stopped,request['id'])
                controller.cancel.clear(); busy.clear(); continue
            if closed.is_set():
                continue
            try:
                with contextlib.redirect_stdout(sys.stderr):
                    data=controller.handle(op,request)
                send('result',data,request['id'])
            except (Terminated, SystemExit, KeyboardInterrupt):
                raise
            except BaseException as exc:
                send('error',dict(message=str(exc) or type(exc).__name__, mode=controller.mode,
                                  last_result=controller.last_result),request['id'],False)
            finally:
                busy.clear()
    finally:
        closed.set()
        if controller.active:
            controller.halt()


def main():
    p=argparse.ArgumentParser(description='MOBOT joint-pose teaching worker')
    p.add_argument('--journal',type=Path,required=True)
    p.add_argument('--port',default='/dev/ttyAMA0')
    args=p.parse_args()
    with contextlib.redirect_stdout(sys.stderr):
        sdk=connect(args.port)
    controller = None
    try:
        controller=TeachController(sdk,journal=args.journal)
        def cancelled(*_):
            controller.cancel.set()
            raise Terminated('프로세스 종료 요청')
        for name in ('SIGINT','SIGTERM','SIGHUP'):
            if hasattr(signal,name): signal.signal(getattr(signal,name),cancelled)
        serve(controller)
    except BaseException:
        if controller is not None:
            with contextlib.redirect_stdout(sys.stderr):
                controller.halt()
        raise
    finally:
        sdk._serial_port.close()


if __name__ == '__main__':
    main()
