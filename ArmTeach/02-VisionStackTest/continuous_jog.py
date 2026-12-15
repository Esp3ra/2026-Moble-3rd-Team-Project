"""Time-limited single-servo motion; no settle/restart per increment.

The bridge anchors the holding offset once, advances the target at 0.5 deg/s,
and bounds its lead over live feedback. Delays/stalls cannot bank target jumps.
Only release/fault issues STOP; measured velocity depends on servo mechanics.
"""
import time

from robot import Cancelled, angles, coords_checked, in_workspace, integer
from fine_jog import NoJogResponse, UnselectedAxisMotion


class SlowContinuousCycle(RuntimeError):
    """A complete, correlated reply was late; distinct from a lost socket."""


def run(watch,axis,direction,keep_running,ui_alive,requested_at=None,lead=1.5,
        smooth=False,travel_limit=None):
    integer(axis,0,5,'축'); integer(direction,0,1,'방향')
    if smooth and (lead!=5. or travel_limit not in (None,10.) or travel_limit is not None and axis!=1):
        raise ValueError('부드러운 연속 이동의 비교 범위를 확인하세요.')
    if not smooth and (isinstance(lead,bool) or lead not in (.5,1.,1.5,2.,2.5,3.) or travel_limit is not None):
        raise ValueError('연속 목표 여유는 0.5°~3°이어야 합니다.')
    a=watch.adapter
    if a._operation.locked() and not watch.monitor_busy.is_set():
        raise RuntimeError('다른 동작 중입니다. 수동 명령을 대기열에 넣지 않았습니다.')
    if not a._operation.acquire(timeout=.3):
        raise RuntimeError('다른 동작 중입니다. 수동 명령을 대기열에 넣지 않았습니다.')
    pressed=time.monotonic() if requested_at is None else requested_at
    sign=1 if direction else -1
    initial=None
    failure=None
    holding_offset=None
    sent_count=0
    maximum_position=None
    first_command=None
    stable_feedback=[]
    limit_stopped=False
    trace=None
    if smooth:
        trace={'mode':'held-smooth-stream','axis':axis+1,'direction':sign,
               'travel_limit_deg':travel_limit,'simulated':a.simulate,
               'started_unix_seconds':time.time(),'samples':[],'goals':[]}
        a.last_smooth_trace=trace
    watch.last_start_latency=None

    def guard():
        if not keep_running():raise Cancelled('누름 해제')
        if not ui_alive():raise RuntimeError('화면 응답이 멈춰 정지합니다.')
        if watch.closed.is_set():raise Cancelled('수동 허용 해제')

    def query(key):
        try:return watch.query(key,guard)
        except TimeoutError as exc:
            # Framed transport failures close the socket and raise
            # ConnectionError. This timeout means the correlated reply was
            # consumed successfully but exceeded the motion-cycle budget.
            if not a.connected:raise
            raise SlowContinuousCycle('통신 응답 지연으로 연속 이동을 멈췄습니다.') from exc

    try:
        try:
            a._guard(guard);watch.check()
            if smooth:
                with a._io:
                    a._guard(guard);a._required().smooth_stream_version()
            if time.monotonic()-watch.stamps['angles']>watch.MAX_START_AGE:
                query('angles')
            with watch.lock:initial=list(watch.state['angles'])
            if trace is not None:trace['initial_angles']=initial[:]
            actual=initial[:]
            last_progress=initial[axis]
            response_at=time.monotonic()
            watch.warned_axes.clear()
            while True:
                a._guard(guard);watch.check()
                watch.check_other_axes(initial,actual,axis)
                watch.check_other_axes(a.jog_reference,actual,axis)
                future=actual[:];future[axis]=round(actual[axis]+sign*lead,2)
                angles(future)
                if not a.simulate and watch.workspace is not None:
                    with a._io:
                        a._guard(guard)
                        projected=coords_checked(a._required().angles_to_coords(future))
                    if not in_workspace(projected,watch.workspace):
                        raise RuntimeError('다음 연속 목표가 미세조정 범위 밖입니다.')
                with a._io:
                    a._guard(guard)
                    sent=time.monotonic()
                    if smooth:
                        ack=a._required().manual_smooth_stream(joint_id=axis+1,direction=direction,travel_limit=travel_limit)
                    else:
                        ack=a._required().manual_stream(joint_id=axis+1,direction=direction,lead=lead)
                sent_count+=1
                if ack!=1:raise RuntimeError('연속 관절 목표 응답을 확인하지 못했습니다.')
                if watch.last_start_latency is None:watch.last_start_latency=sent-pressed
                info=a._required().last_stream_goal
                if first_command is None:first_command=sent
                if trace is not None:
                    trace['goals'].append(dict(info,seconds=sent-first_command))
                if holding_offset is None:
                    holding_offset=info['previous']-info['origin']
                    pace='부드러운 연속 · 제조사 최저 속도' if smooth else '목표 진행 0.5°/초'
                    watch.on_report(f'연속 시작 J{axis+1}: {pace} · 최대 여유 {lead:g}° · 서버에서 속도 단위·유지 목표 확인 · 선택 축만 전송')
                maximum_position=info['sent']-holding_offset
                a.jog_targets[axis]=info['sent']
                if time.monotonic()-sent>watch.MAX_CYCLE:
                    raise SlowContinuousCycle('연속 명령 응답이 늦어 정지합니다. 밀린 명령은 보내지 않습니다.')
                # Feedback and health are read between updates. There is NO
                # is_moving()==0 requirement and NO intermediate STOP/finish.
                end_wait=sent+.10
                while time.monotonic()<end_wait:
                    a._guard(guard);time.sleep(.005)
                actual=query('angles')
                if trace is not None:
                    trace['samples'].append({'seconds':time.monotonic()-first_command,'angles':actual[:]})
                watch.check_other_axes(initial,actual,axis)
                watch.check_other_axes(a.jog_reference,actual,axis)
                if ((actual[axis]-initial[axis])*sign < -.3 or
                        (actual[axis]-maximum_position)*sign > .3):
                    raise RuntimeError('선택 관절이 연속 목표의 방향·범위를 벗어났습니다.')
                oldest=min(watch.FIELDS,key=lambda k:watch.stamps[k])
                query(oldest);watch.check()
                if smooth and info.get('limit_goal_sent'):
                    stable_feedback.append((time.monotonic(),actual[axis]))
                    while max(q for _,q in stable_feedback)-min(q for _,q in stable_feedback)>watch.SETTLED_SPREAD:
                        stable_feedback.pop(0)
                    if (len(stable_feedback)>=3 and stable_feedback[-1][0]-stable_feedback[0][0]>=.6 and
                            abs(actual[axis]-initial[axis])>=watch.MIN_RESPONSE):
                        with a._io:
                            a._guard(guard);selected=a._required().precise_state(axis+1)
                        if selected['enabled']!=1:raise RuntimeError('선택 관절 토크가 해제됐습니다.')
                        if selected['moving']==0:
                            limit_stopped=True
                            watch.on_report('10° 비교 범위 종료 · 실제 도달 오차는 별도 기록 · 다시 누르기 전 추가 목표 없음')
                            break
                if (actual[axis]-last_progress)*sign>=watch.MIN_RESPONSE:
                    last_progress=actual[axis];response_at=time.monotonic()
                elif time.monotonic()-response_at>watch.RESPONSE_TIMEOUT:
                    raise NoJogResponse('연속 목표에 실측 반응이 없습니다. 목표 여유를 누적하지 않고 정지합니다.')
        except Cancelled:
            if keep_running() and not watch.closed.is_set():failure=Cancelled('정지 요청')
        except Exception as exc:
            failure=exc
        finally:
            stopping=time.monotonic()
            stopped=a.stop(include_gripper=False,manual=True)
            watch.last_stop_latency=time.monotonic()-stopping
            watch.on_report(f'연속 정지 J{axis+1}: 갱신 {sent_count}회 / 누름 시작 후 {time.monotonic()-pressed:.3f}초 / 응답 {stopped["arm_acknowledged"]} / 선택 축만 STOP · 추가 목표 없음')
        if not stopped['arm_acknowledged']:
            raise RuntimeError('STOP 응답을 확인하지 못했습니다. 실제 정지를 확인하세요.')
        previous=None
        deadline=time.monotonic()+watch.STOP_SETTLE_TIMEOUT
        while True:
            state=a.read_state(check_frames=False)
            state['enabled']=watch.query('enabled')
            with watch.lock:
                watch.state.update(state)
                for key in state:
                    if key in watch.stamps:watch.stamps[key]=time.monotonic()
            stable=previous is not None and max(abs(x-y) for x,y in zip(previous,state['angles']))<=watch.SETTLED_SPREAD
            if state['moving']==0 and stable:break
            if time.monotonic()>=deadline:raise RuntimeError('연속 STOP 후 정지 상태를 확인하지 못했습니다.')
            previous=state['angles'][:]
            time.sleep(.05)
        if initial is not None:
            if state['enabled']!=1 or state['error']!=0 or state['servo_status']!=[0]*6:
                raise RuntimeError('연속 STOP 후 토크·서보 상태를 확인하세요.')
            # Publish the measured selected pose even if another axis faults;
            # never rebase unselected reference angles on a drifted sample.
            a.jog_reference[axis]=state['angles'][axis]
            if holding_offset is not None:
                a.jog_targets[axis]=round(state['angles'][axis]+holding_offset,2)
            watch.idle_reference=list(a.jog_reference)
            watch.report_delta(initial,state['angles'],axis)
            watch.check_other_axes(a.jog_reference,state['angles'],axis)
            if ((state['angles'][axis]-initial[axis])*sign<-.3 or
                    maximum_position is not None and (state['angles'][axis]-maximum_position)*sign>.3):
                raise RuntimeError('연속 STOP 후 선택 관절이 명령 방향·범위를 벗어났습니다.')
            if watch.transient_recovered(failure,axis,initial,previous,state['angles']):
                watch.check(require_fresh=False)
                state['manual_pause']=(f'J{failure.joint} 순간 변동 {failure.delta:+.2f}°로 연속 이동 중단 · '
                                       '정지·복귀 확인 · 자동 재개 없음 · 다음 누름 가능')
                watch.on_report(state['manual_pause'])
                failure=None
            if isinstance(failure,SlowContinuousCycle) and a.connected:
                watch.check(require_fresh=False)
                state['manual_pause']='통신 지연으로 정지 · 정상 응답·정지 확인 · 자동 재개 없음 · 다음 누름 가능'
                watch.on_report(state['manual_pause'])
                failure=None
        if failure is not None:raise failure
        if trace is not None:
            trace.update(final_angles=state['angles'][:],elapsed_seconds=time.monotonic()-pressed,
                         limit_stopped=limit_stopped,stop_acknowledged=stopped['arm_acknowledged'],
                         first_command_latency_seconds=watch.last_start_latency,
                         stop_ack_seconds=watch.last_stop_latency)
        return state
    except Exception as exc:
        if trace is not None:
            trace.update(failure=str(exc),elapsed_seconds=time.monotonic()-pressed)
        if not isinstance(exc,NoJogResponse):
            with watch.lock:watch.fault=str(exc)
            watch.close()
        raise
    finally:
        a._operation.release()
