"""Bounded single-servo teaching through the PJ1 bridge extension.

Selected goals advance only after measured response, with a bounded lead.
Unselected goals never rebase on measured positional error.
Server-verified minimum speed / acceleration 1 is not guaranteed velocity. Release stops
only the commanded servo. No other joint target is written by this path.
"""
import threading
import time

from robot import angles, coords_checked, in_workspace, Cancelled, integer, numbers
from joint_encoder import POLARITY, DEGREES_PER_COUNT


def click_arrived(axis, actual, requested):
    # Compare the SAME quantized endpoint used by the Pi. For example,
    # 6.62 deg is sent as encoder 1973 (6.5918 deg); feedback 6.41 is
    # encoder 1975. Rounded decimal comparison wrongly rejected 2 counts.
    count=lambda angle:round(2048+POLARITY[axis]*angle/DEGREES_PER_COUNT)
    return abs(count(actual)-count(requested))<=2


class NoJogResponse(RuntimeError):
    """Bounded target had no measurable response; only recover after STOP."""


class PartialJogResponse(NoJogResponse):
    """Stable, bounded physical motion that did not reach the target."""


class UnselectedAxisMotion(RuntimeError):
    """A measured excursion, distinct from a transport or servo fault."""
    def __init__(self, joint, delta, commanded):
        self.joint = joint
        self.delta = delta
        super().__init__(f'선택하지 않은 J{joint}이 {delta:+.2f}° 변해 정지합니다. 명령 축 J{commanded}; 실물 자세·서보 확인 필요')


class FineJog:
    PERIOD = .05
    RESPONSE_TIMEOUT = 6.
    MIN_RESPONSE = .2
    SETTLED_SPREAD = .12
    OTHER_AXIS_TOLERANCE = .5
    PRECISION_WARNING = .3
    # This is a motion pause threshold, NOT the socket lifetime. A slow but
    # complete reply is consumed before STOP; it must not poison the stream.
    MAX_CYCLE = .5
    MAX_HEALTH_AGE = 3.
    MAX_START_AGE = .3
    STOP_SETTLE_TIMEOUT = 2.
    FIELDS = ('enabled', 'temps', 'servo_status', 'error', 'coords')
    METHODS = {'enabled':'are_servos_held', 'temps':'get_servo_temps',
               'servo_status':'get_servo_status', 'error':'get_error_information',
               'reference_frame':'get_reference_frame', 'end_type':'get_end_type',
               'coords':'get_coords', 'angles':'get_angles','moving':'is_moving'}

    def __init__(self, adapter, workspace, state):
        self.adapter = adapter
        self.workspace = list(workspace) if workspace is not None else None
        self.state = dict(state)
        self.stamps = {k:time.monotonic() for k in self.METHODS}
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.fault = None
        self.last_latency = None
        self.last_start_latency = None
        self.last_stop_latency = None
        self.thread = None
        self.monitor_busy = threading.Event()
        self.pending_start = threading.Event()
        self.idle_reference = list(adapter.jog_reference or state['angles'])
        self.on_report = lambda message: None
        self.warned_axes = set()

    def report_delta(self, initial, actual, axis):
        delta = [round(new-old, 2) for old,new in zip(initial,actual)]
        self.on_report('관절 실측 변화: ' + ' / '.join(f'J{i+1} {d:+.2f}°' for i,d in enumerate(delta)))
        self.check_other_axes(initial, actual, axis)

    def check_other_axes(self, initial, actual, axis):
        for i,(old,new) in enumerate(zip(initial,actual)):
            if i != axis and abs(new-old) > self.OTHER_AXIS_TOLERANCE:
                raise UnselectedAxisMotion(i+1, new-old, axis+1)
            if i != axis and abs(new-old) > self.PRECISION_WARNING and i not in self.warned_axes:
                self.warned_axes.add(i)
                self.on_report(f'정밀도 주의: J{i+1} 실측 {new-old:+.2f}° 변동 · 누적 0.5° 초과 시 정지')

    def transient_recovered(self, failure, axis, initial, previous, current):
        """Require the offending joint to return, without treating a warning
        on a different joint as an unrecovered fault. No baseline is rebased.
        Both post-STOP samples must satisfy both original baselines.
        """
        if not isinstance(failure,UnselectedAxisMotion) or abs(failure.delta)>1. or previous is None:
            return False
        offender=failure.joint-1
        return all(abs(sample[i]-baseline[i]) <=
                   (self.PRECISION_WARNING if i==offender else self.OTHER_AXIS_TOLERANCE)
                   for sample in (previous,current)
                   for baseline in (initial,self.adapter.jog_reference)
                   for i in range(6) if i!=axis)

    def start(self):
        self.thread = threading.Thread(target=self._monitor, daemon=True)
        self.thread.start()

    def close(self, wait=False):
        self.closed.set()
        if wait and self.thread and self.thread is not threading.current_thread():
            self.thread.join(1.)

    def snapshot(self):
        with self.lock:
            state=dict(self.state)
            state['_angles_at']=self.stamps['angles']
            return state, self.fault

    def check(self, require_enabled=True, require_fresh=True):
        with self.lock:
            if self.closed.is_set(): raise RuntimeError('미세조정 연결 상태를 다시 확인하세요.')
            if self.fault: raise RuntimeError(self.fault)
            if require_fresh and any(time.monotonic()-self.stamps[k] > self.MAX_HEALTH_AGE for k in self.FIELDS):
                raise RuntimeError('상태 정보가 오래돼 이동하지 않습니다. 통신 상태를 확인하세요.')
            state = dict(self.state)
        if state['servo_status'] != [0]*6 or state['error'] != 0:
            raise RuntimeError('로봇이 서보 오류를 보고했습니다.')
        self.adapter.check_temperatures(state['temps'])
        if type(state['enabled']) is not int or state['enabled'] not in (0,1):
            raise RuntimeError('토크 상태 응답이 올바르지 않습니다.')
        if require_enabled and state['enabled'] != 1:
            raise RuntimeError('자세 유지가 해제됐습니다. 토크를 자동으로 켜지 않습니다.')
        if self.workspace is not None and not in_workspace(state['coords'], self.workspace):
            raise RuntimeError('현재 위치가 미세조정 범위 밖입니다.')

    def query(self, key, guard=None):
        a = self.adapter
        with a._io:
            if guard: a._guard(guard)
            began = time.monotonic()
            value = getattr(a._required(), self.METHODS[key])()
            if key == 'temps': value = a.record_temperatures(value)
            elapsed = time.monotonic()-began
            if guard: a._guard(guard)
        if guard is not None and elapsed > self.MAX_CYCLE:
            raise TimeoutError('통신이 느려 미세조정을 중단합니다. 밀린 명령은 보내지 않습니다.')
        if key == 'angles': value = angles(value)
        elif key == 'coords': value = numbers(value,6,'현재 좌표 응답')
        elif key == 'temps': value = numbers(value,6,'온도 응답')
        with self.lock:
            self.state[key] = value
            self.stamps[key] = time.monotonic()
            self.last_latency = elapsed
        return value

    def _monitor(self):
        fields = [x for k in self.FIELDS for x in ('angles',k)]
        index = 0
        while not self.closed.is_set():
            if self.pending_start.is_set():
                self.closed.wait(.01)
                continue
            if self.adapter._operation.acquire(blocking=False):
                try:
                    self.monitor_busy.set()
                    if self.closed.is_set(): return
                    if self.adapter.j1_profile_close_requested.is_set():
                        self.adapter.disable_j1_profile()
                    key=fields[index % len(fields)]
                    value=self.query(key)
                    index += 1
                    self.check(require_enabled=False,require_fresh=False)
                    if key=='angles' and self.state.get('enabled')==1:
                        for i,(old,new) in enumerate(zip(self.idle_reference,value)):
                            if abs(new-old)>self.OTHER_AXIS_TOLERANCE:
                                # Native STOP rewrites all six holding goals.
                                # Idle PJ1 STOP has no active joint to write;
                                # latch cancellation without rebasing the arm.
                                self.adapter.stop(include_gripper=False,manual=True)
                                raise RuntimeError(f'대기 중 J{i+1}이 기준보다 {new-old:+.2f}° 변했습니다. 자세 유지 상태를 확인하세요.')
                except Exception as exc:
                    if self.adapter.j1_profile_enabled:
                        try:self.adapter.disable_j1_profile()
                        except Exception as restore_error:exc=RuntimeError(str(exc)+' / '+str(restore_error))
                    with self.lock: self.fault = str(exc)
                    self.closed.set()
                    return
                finally:
                    self.monitor_busy.clear()
                    self.adapter._operation.release()
            self.closed.wait(.06)

    def run(self, axis, direction, keep_running, ui_alive, requested_at=None, step=1.,repeat=True,
            smooth_trial=False,speed_level=1,j1_profile=False):
        integer(axis,0,5,'축'); integer(direction,0,1,'방향')
        integer(speed_level,1,2 if smooth_trial else 1,'저속 단계')
        if smooth_trial and (isinstance(step,bool) or step not in (.5,1.,1.5,2.,2.5,3.,5.,10.) or repeat):
            raise ValueError('저속 고정 목표는 0.5°~3°, 5°, 10° 중 한 번만 지원합니다.')
        if not smooth_trial and (isinstance(step,bool) or step not in (.5,1.,1.5,2.,2.5,3.)):
            raise ValueError('조정 각도는 0.5°~3° 사이의 0.5° 단위여야 합니다.')
        a = self.adapter
        if j1_profile and (axis!=0 or not smooth_trial or step!=10. or repeat or speed_level!=2 or not a.j1_profile_enabled):
            raise ValueError('J1 개선 모드를 준비한 뒤 J1 10° 버튼으로 시험하세요.')
        if a.j1_profile_enabled and not j1_profile:
            raise ValueError('다른 조작 전 J1 개선 모드를 해제하세요.')
        # An idle telemetry query may own the operation lock briefly. There
        # is no queue for another motion; only this monitor is allowed to run.
        if a._operation.locked() and not self.monitor_busy.is_set():
            raise RuntimeError('다른 동작 중입니다. 수동 명령을 대기열에 넣지 않았습니다.')
        if not a._operation.acquire(timeout=.3):
            raise RuntimeError('다른 동작 중입니다. 수동 명령을 대기열에 넣지 않았습니다.')
        pressed = time.monotonic() if requested_at is None else requested_at
        # Keep the transport's normal 1s reply deadline during motion as well.
        # No additional target is sent while a query/ACK is outstanding.
        self.last_start_latency = None
        sign = 1 if direction else -1
        if smooth_trial:
            a.last_smooth_trace={'mode':'single-fixed-goal','axis':axis+1,
                                 'direction':sign,'samples':[],'completed':False,
                                 'travel_limit_deg':step,'motion_goal_count':0,
                                 'speed_level':speed_level,'acceleration_command':1,
                                 'simulated':a.simulate,'started_unix_seconds':time.time()}
            a.last_smooth_trace['j1_direction_matched_tail_profile']=j1_profile
        def guard():
            if not keep_running(): raise Cancelled('누름 해제')
            if not ui_alive(): raise RuntimeError('화면 응답이 멈춰 정지합니다.')
            if self.closed.is_set(): raise Cancelled('수동 허용 해제')
        failure=None
        in_flight=False
        keep_stationary_goal=False
        try:
            try:
                a._guard(guard); self.check()
                if smooth_trial:
                    with a._io:
                        a._guard(guard)
                        a._required().smooth_trial_version()
                # A longer idle health poll can age the last angle sample.
                # Refresh once on this press instead of faulting the entire
                # panel and requiring the user to reconnect/reclick.
                with self.lock:
                    refresh_angles=time.monotonic()-self.stamps['angles'] > self.MAX_START_AGE
                if refresh_angles:
                    self.query('angles',guard)
                with self.lock:
                    initial = list(self.state['angles'])
                actual=initial[:]
                if smooth_trial:a.last_smooth_trace['initial_angles']=initial[:]
                self.warned_axes.clear()
                while True:
                    a._guard(guard)
                    self.check()
                    start=actual[axis]
                    # Cached goals support projection/display only. PJ1 adds
                    # the requested delta to this servo's live holding goal;
                    # no other servo goal is transmitted.
                    future=a.jog_targets[:]
                    hold_offset=future[axis]-start
                    # Express the requested delta relative to fresh feedback.
                    # The server preserves the selected servo's holding error.
                    target_angle=round(start+sign*step,2)
                    if smooth_trial:
                        # One native target, strictly below the selected range.
                        # Never replenish/rewrite this goal while the button is held.
                        start_count=round(2048+POLARITY[axis]*start/DEGREES_PER_COUNT)
                        counts=(56 if step==5. else 112 if step==10. else round(step/DEGREES_PER_COUNT))
                        target_count=start_count+POLARITY[axis]*sign*counts
                        target_angle=POLARITY[axis]*(target_count-2048)*DEGREES_PER_COUNT
                    future[axis]=target_angle
                    angles(future)
                    if abs(target_angle-start)>step+2:
                        raise RuntimeError('미실행 목표가 실제 위치보다 앞서 추가 명령을 중단합니다.')
                    self.check_other_axes(a.jog_reference,actual,axis)
                    if not a.simulate and self.workspace is not None:
                        with a._io:
                            a._guard(guard)
                            projected=coords_checked(a._required().angles_to_coords(future))
                        if not in_workspace(projected,self.workspace):
                            raise RuntimeError('다음 목표가 미세조정 범위 밖입니다.')
                    a._guard(guard)
                    with a._io:
                        a._guard(guard)
                        sent = time.monotonic()
                        method=(a._required().manual_j1_profile_trial if j1_profile else
                                a._required().manual_smooth_trial if smooth_trial
                                else a._required().manual_step)
                        if smooth_trial:
                            # Count attempted goals too: a missing ACK must not
                            # hide that motion may already have reached the servo.
                            a.last_smooth_trace['motion_goal_count']+=1
                        ack = method(future,speed_level,joint_id=axis+1,direction=direction)
                    self.on_report(f'전송 J{axis+1}: 실측 {start:.2f}° / 목표 {target_angle:.2f}° / 증분 {step:g}° / 속도 단계 {speed_level} / 다른 축 목표 전송 없음')
                    sent_goal=getattr(a._required(),'last_manual_goal',None)
                    if smooth_trial:
                        a.last_smooth_trace.update(requested_angle=target_angle,goal_report=sent_goal)
                    if sent_goal:
                        self.on_report(f'J{axis+1} 제어 기준 {sent_goal["previous"]:.2f}° → 전송 목표 {sent_goal["sent"]:.2f}° · 선택 축만 적용')
                        if smooth_trial:self.on_report(f'서버 확인: 속도 원시값 {sent_goal["raw_speed_command"]} · 가속도 1 · 이동 목표 1회')
                    if ack != 1: raise RuntimeError('관절 목표 응답을 확인하지 못했습니다.')
                    a.jog_targets=future[:]
                    in_flight=True
                    if time.monotonic()-sent > self.MAX_CYCLE:
                        raise TimeoutError('이동 명령 응답이 늦어 정지합니다.')
                    if self.last_start_latency is None: self.last_start_latency=sent-pressed
                    # Keep this one goal unchanged until measured movement
                    # settles. Partial physical travel is not target arrival;
                    # the next goal uses the newly measured angle instead.
                    settled=[]
                    stable_feedback=[]
                    while True:
                        end_wait=time.monotonic()+self.PERIOD
                        while time.monotonic()<end_wait:
                            a._guard(guard)
                            time.sleep(.005)
                        actual=self.query('angles',guard)
                        if j1_profile:
                            with a._io:
                                a._guard(guard)
                                flags=a._required().j1_profile_advance()
                            if flags not in (3,7):raise RuntimeError('J1 개선 모드가 해제돼 정지합니다.')
                            if flags==7 and not a.last_smooth_trace.get('tail_speed_reduced'):
                                a.last_smooth_trace['tail_speed_reduced']=True
                                self.on_report('J1 끝 구간 감속 확인 · 속도 2→1 · 위치 목표 유지')
                        if smooth_trial:
                            a.last_smooth_trace['samples'].append({'seconds':time.monotonic()-sent,
                                                                  'angles':actual[:]})
                        self.check_other_axes(initial,actual,axis)
                        self.check_other_axes(a.jog_reference,actual,axis)
                        travel=(actual[axis]-start)*sign
                        if travel < -.3 or travel > step+.3:
                            raise RuntimeError(f'선택 관절이 허용한 {step:g}° 목표 구간을 벗어나 정지합니다.')
                        # Short presses must not starve the same health field.
                        oldest=min(self.FIELDS,key=lambda k:self.stamps[k])
                        self.query(oldest,guard)
                        self.check()
                        settled=(settled+[actual[axis]])[-2:]
                        stable_feedback.append((time.monotonic(),actual[axis]))
                        while max(q for _,q in stable_feedback)-min(q for _,q in stable_feedback)>self.SETTLED_SPREAD:
                            stable_feedback.pop(0)
                        smooth_settled=(len(stable_feedback)>=3 and
                                        stable_feedback[-1][0]-stable_feedback[0][0]>=.6)
                        if (travel>=self.MIN_RESPONSE and len(settled)==2 and
                            max(settled)-min(settled)<=self.SETTLED_SPREAD):
                            with a._io:
                                a._guard(guard)
                                selected=a._required().precise_state(axis+1)
                            if selected['enabled']!=1:raise RuntimeError('선택 관절 토크가 해제됐습니다.')
                            moving=selected['moving']
                            if type(moving) is not int or moving not in (0,1):
                                raise RuntimeError('이동 상태 응답 오류')
                            if moving==0 and click_arrived(axis,actual[axis],target_angle) and (not smooth_trial or smooth_settled):
                                self.on_report(f'J{axis+1} 정지 실측 {actual[axis]:.2f}° · 이번 이동 {actual[axis]-start:+.2f}° · 목표 차이 {actual[axis]-target_angle:+.2f}°')
                                in_flight=False
                                break
                            if moving==0 and (not smooth_trial or smooth_settled):
                                keep_stationary_goal=True
                                raise PartialJogResponse(f'J{axis+1} 목표 미도착: 요청 {target_angle:.2f}°, 실제 {actual[axis]:.2f}° (이동 {actual[axis]-start:+.2f}°). 추가 보정·다음 목표를 보내지 않았습니다.')
                        if time.monotonic()-sent>self.RESPONSE_TIMEOUT:
                            error_type=NoJogResponse if abs(travel)<self.MIN_RESPONSE else RuntimeError
                            if (error_type is NoJogResponse and len(settled)==2 and
                                    max(settled)-min(settled)<=self.SETTLED_SPREAD):
                                with a._io:
                                    a._guard(guard)
                                    selected=a._required().precise_state(axis+1)
                                    a._guard(guard)
                                # A stationary deadband response is not target
                                # arrival. Keep that bounded holding goal:
                                # rolling it back made loaded J4 drop on STOP.
                                keep_stationary_goal=(selected['moving']==0 and selected['enabled']==1)
                            raise error_type(f'J{axis+1} 반응·정지 확인 실패: 시작 {start:.2f}°, 목표 {future[axis]:.2f}°, 실제 {actual[axis]:.2f}°. 다음 목표를 보내지 않았습니다.')
                    if not repeat: break
            except Cancelled:
                if keep_running() and not self.closed.is_set(): failure=Cancelled('정지 요청')
            except Exception as exc:
                failure=exc
            finally:
                stopping=time.monotonic()
                completed=keep_stationary_goal or ('initial' in locals() and not in_flight and failure is None and not repeat)
                stopped=a.stop(include_gripper=False,manual=True,completed=completed)
                self.last_stop_latency=time.monotonic()-stopping
                action='정지 확인 · 기존 목표 유지' if completed else '선택 관절 정지'
                self.on_report(f'{action}: 누름 시작 후 {time.monotonic()-pressed:.3f}초 / 응답 {stopped["arm_acknowledged"]} / 다른 축·그리퍼 명령 없음')
            if not stopped['arm_acknowledged']:
                raise RuntimeError('STOP 응답을 확인하지 못했습니다. 실제 정지를 확인하세요.')
            # A STOP ACK is not physical settling. Poll read-only and always
            # publish the final pose, including when it cannot settle in time.
            deadline=time.monotonic()+self.STOP_SETTLE_TIMEOUT
            previous=None
            while True:
                state=a.read_state(check_frames=False)
                state['enabled']=self.query('enabled')
                with self.lock:
                    self.state.update(state)
                    for key in state:
                        if key in self.stamps:self.stamps[key]=time.monotonic()
                if 'initial' in locals():self.check_other_axes(initial,state['angles'],axis)
                stable=(previous is not None and max(abs(x-y) for x,y in zip(previous,state['angles']))<=self.SETTLED_SPREAD)
                if state['moving']==0 and stable:break
                if time.monotonic()>=deadline:
                    reason='STOP 후 정지 상태를 확인하지 못했습니다.'
                    if failure is not None:reason=str(failure)+' / '+reason
                    raise RuntimeError(reason)
                previous=state['angles'][:]
                time.sleep(.05)
            if 'initial' in locals():
                a.jog_reference[axis]=state['angles'][axis]
            if 'start' in locals():
                final_travel=(state['angles'][axis]-start)*sign
                if final_travel<-.3 or final_travel>step+.3:
                    reason=f'정지 후 J{axis+1} 실측 변화 {state["angles"][axis]-start:+.2f}°가 선택한 {step:g}° 방향·범위를 벗어났습니다.'
                    if failure is not None:reason=str(failure)+' / '+reason
                    raise RuntimeError(reason)
                if completed and failure is None and not click_arrived(axis,state['angles'][axis],target_angle):
                    raise RuntimeError(f'J{axis+1} 정지 후 목표 미도착: 목표 {target_angle:.2f}°, 실제 {state["angles"][axis]:.2f}°')
            # A released button may interrupt an unfinished target. Freeze
            # ONLY that axis's cached target using its pre-move holding offset;
            # do not resend its unfinished goal when another axis is pressed.
            # This updates memory only: no movement is issued after release.
            if in_flight and (failure is None or isinstance(failure,Cancelled)):
                frozen=a.jog_targets[:]
                frozen[axis]=round(state['angles'][axis]+hold_offset,2)
                angles(frozen)
                a.jog_targets=frozen
                self.on_report(f'중간 정지 J{axis+1}: 미실행 목표 캐시 폐기 · 실제 유지 목표는 다음 누름 때 재조회 · 추가 전송 없음')
            # Also inspect short presses cancelled before the first feedback
            # sample. Previously those bypassed all unselected-axis checks.
            if 'initial' in locals(): self.report_delta(initial,state['angles'],axis)
            if 'initial' in locals():
                self.check_other_axes(a.jog_reference,state['angles'],axis)
            self.idle_reference=list(a.jog_reference)
            # A real J4 excursion was followed by return to its original pose
            # within one read interval. STOP still happens on the FIRST sample;
            # never debounce it or resume the interrupted target/held button.
            # Only keep the panel usable after TWO stationary samples return
            # with the offending joint in the tighter band of both baselines.
            # Other axes must still be below their unchanged STOP threshold.
            # Persistent,
            # large, unhealthy or unverified excursions remain latched faults.
            if (in_flight and self.transient_recovered(
                    failure,axis,initial,previous,state['angles'])):
                self.check(require_fresh=False)
                state['manual_pause']=(f'J{failure.joint} 순간 변동 {failure.delta:+.2f}°로 동작 중단 · '
                                       '정지·위치 복귀 확인 · 자동 재개 없음 · 다음 클릭 가능')
                self.on_report(state['manual_pause'])
                # Memory only; the bridge already froze the selected servo.
                a.jog_targets[axis]=round(state['angles'][axis]+hold_offset,2)
                failure=None
            if smooth_trial:
                a.last_smooth_trace.update(completed=completed and failure is None,final_angles=state['angles'][:],
                                          elapsed_seconds=time.monotonic()-pressed,
                                          stop_acknowledged=stopped['arm_acknowledged'],
                                          first_command_latency_seconds=self.last_start_latency,
                                          stop_ack_seconds=self.last_stop_latency)
            if failure is not None: raise failure
            return state
        except Exception as exc:
            if smooth_trial:
                a.last_smooth_trace['failure']=str(exc)
                a.last_smooth_trace['elapsed_seconds']=time.monotonic()-pressed
            if isinstance(exc,NoJogResponse):
                # STOP and stationary feedback above succeeded. Keep readout
                # alive; the next explicit click can use a different increment.
                detail='부분 이동 · 목표 미도착' if isinstance(exc,PartialJogResponse) else '움직임 없음'
                self.on_report(detail+' · 정지 확인 완료 · 유지 목표 보존 · 자동 재시도 없음 · 다음 조작 가능')
                raise
            with self.lock: self.fault=str(exc)
            self.close()
            raise
        finally:
            try:
                if j1_profile and (self.fault or a.j1_profile_close_requested.is_set()):
                    a.disable_j1_profile()
            finally:a._operation.release()
