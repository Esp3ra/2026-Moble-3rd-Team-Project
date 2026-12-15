"""Stacking plans and a guarded, opt-in myCobot adapter.

The default device is a software double, NOT a dynamics/collision simulator.
All coordinates are SDK flange/tool coordinates in the robot base frame (mm,
degrees). Teach all poses with the same TCP/tool reference settings. Camera
calibration must refer to the tracked feature plane, not an assumed table plane.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from functools import partial
import math
import socket
import threading
import time
from typing import Callable

LIMITS = ((-168,168),(-140,140),(-150,150),(-150,150),(-155,160),(-180,180))
Guard = Callable[[], None]


class Cancelled(RuntimeError):
    pass


def numbers(values, count, name):
    if not isinstance(values, (list, tuple)) or len(values) != count:
        raise ValueError(f"{name}: 숫자 {count}개가 필요합니다.")
    if any(isinstance(v, bool) or not isinstance(v, (int,float)) or not math.isfinite(v) for v in values):
        raise ValueError(f"{name}: 유한한 숫자만 사용할 수 있습니다.")
    return [float(v) for v in values]


def angles(values):
    q = numbers(values, 6, "관절 각도")
    for i, (v,(lo,hi)) in enumerate(zip(q,LIMITS)):
        if not lo <= v <= hi:
            raise ValueError(f"J{i+1} 허용 범위 {lo}~{hi}° 초과")
    return q


def wrap(deg):
    return (deg+180.) % 360. - 180.


def integer(value, low, high, name):
    if isinstance(value,bool) or not isinstance(value,int) or not low <= value <= high:
        raise ValueError(f"{name}: 정수 {low}~{high}를 입력하세요.")
    return value


def coords_checked(values):
    c = numbers(values,6,"좌표")
    if not -281.45 <= c[0] <= 281.45 or not -281.45 <= c[1] <= 281.45 or not -70 <= c[2] <= 412.67:
        raise ValueError("SDK 좌표 입력 범위를 벗어났습니다.")
    if any(not -180 <= a <= 180 for a in c[3:]):
        raise ValueError("자세 각도 범위는 -180~180°입니다.")
    return c


def workspace_checked(values):
    w = numbers(values,6,"작업 범위")
    if any(w[i] >= w[i+1] for i in (0,2,4)):
        raise ValueError("작업 범위의 최소값은 최대값보다 작아야 합니다.")
    if w[0]<-281.45 or w[1]>281.45 or w[2]<-281.45 or w[3]>281.45 or w[4]<-70 or w[5]>412.67:
        raise ValueError("작업 범위가 SDK 범위를 벗어났습니다.")
    return w


def in_workspace(c,w):
    return all(w[i*2] <= c[i] <= w[i*2+1] for i in range(3))


@dataclass
class StackRecipe:
    pick: list
    place: list
    home: list
    reference: list
    layer_height: float
    layers: int
    lift_mm: float
    workspace: list
    speed: int = 25
    open_value: int = 90
    close_value: int = 20
    yaw_correction: bool = True

    def validate(self):
        self.pick = coords_checked(self.pick)
        self.place = coords_checked(self.place)
        self.home = angles(self.home)
        self.reference = numbers(self.reference,3,"기준 물체 위치")
        self.workspace = workspace_checked(self.workspace)
        integer(self.layers,1,20,"쌓는 개수")
        integer(self.speed,1,100,"속도 설정값")
        integer(self.open_value,0,100,"집게 열림")
        integer(self.close_value,0,100,"집게 닫힘")
        self.layer_height, self.lift_mm = numbers([self.layer_height,self.lift_mm],2,"높이")
        if not 0 < self.layer_height <= 100 or not 5 <= self.lift_mm <= 150:
            raise ValueError("층 높이 0초과~100mm, 접근 높이 5~150mm가 필요합니다.")
        if self.open_value <= self.close_value:
            raise ValueError("집게 열림 값은 닫힘 값보다 커야 합니다.")
        if not isinstance(self.yaw_correction,bool):
            raise ValueError("yaw_correction은 true/false여야 합니다.")
        if not in_workspace(self.pick,self.workspace) or not in_workspace(self.place,self.workspace):
            raise ValueError("집기/놓기 좌표가 작업 범위를 벗어났습니다.")
        return self

    def to_dict(self):
        self.validate()
        return asdict(self)

    @classmethod
    def from_dict(cls,data):
        if not isinstance(data,dict):
            raise ValueError("레시피는 JSON 객체여야 합니다.")
        try:
            return cls(**data).validate()
        except TypeError as exc:
            raise ValueError("레시피 필수 항목 또는 알 수 없는 항목을 확인하세요.") from exc


def corrected_place(recipe, target_pose, layer_index=0):
    recipe.validate()
    target = numbers(target_pose,3,"현재 물체 위치")
    integer(layer_index,0,recipe.layers-1,"층 번호")
    delta = wrap(target[2]-recipe.reference[2])
    if not recipe.yaw_correction:
        # A color centroid alone cannot determine yaw. Translation-only is
        # explicitly selected; callers must constrain physical orientation.
        delta = 0.
    a = math.radians(delta)
    dx,dy = recipe.place[0]-recipe.reference[0], recipe.place[1]-recipe.reference[1]
    output = recipe.place[:]
    output[0] = target[0]+math.cos(a)*dx-math.sin(a)*dy
    output[1] = target[1]+math.sin(a)*dx+math.cos(a)*dy
    output[2] += layer_index*recipe.layer_height
    # SDK Euler convention R = Rz(rz) Ry(ry) Rx(rx). Left-multiplying R by
    # world-Z yaw therefore changes rz only; rx/ry stay unchanged, including
    # tilted tool poses. This is NOT an increment about the tool-local Z.
    output[5] = wrap(output[5]+delta)
    coords_checked(output)
    if not in_workspace(output,recipe.workspace):
        raise ValueError("보정된 놓기 좌표가 작업 범위를 벗어났습니다.")
    return output


@dataclass(frozen=True)
class Step:
    kind: str
    value: list | int | float
    label: str
    phase: str
    speed: int = 25
    workspace: tuple = ()
    layer: int = 0


def plan_stack(recipe, target_pose):
    """Build complete sequence; source must be replenished at the taught pose.

    A common clearance Z is used for horizontal transfer. It is a user-taught
    clearance envelope, not an automatically collision-free path.
    """
    recipe.validate()
    places = [corrected_place(recipe,target_pose,i) for i in range(recipe.layers)]
    travel_z = max(recipe.pick[2],*(p[2] for p in places))+recipe.lift_mm
    steps=[]
    def add(kind,value,label,phase,layer=0):
        steps.append(Step(kind,value,label,phase,recipe.speed,tuple(recipe.workspace),layer))
    for i,place in enumerate(places):
        add("move_angles",recipe.home[:],f"{i+1}층 · 시작 대기 자세", "return",i)
        above_pick=recipe.pick[:]; above_pick[2]=travel_z
        above_place=place[:]; above_place[2]=travel_z
        add("move_coords",above_pick,f"{i+1}층 · 집기 상공", "pick",i)
        add("gripper",recipe.open_value,"집게 열기", "pick",i)
        add("move_coords",recipe.pick[:],"집기 위치로 하강", "pick",i)
        add("gripper",recipe.close_value,"집게 닫기 · 파지 성공은 별도 확인", "pick",i)
        add("move_coords",above_pick,"집은 위치에서 수직 상승", "transfer",i)
        add("move_coords",above_place,"보정된 놓기 위치 상공", "transfer",i)
        add("move_coords",place,"놓기 위치로 하강", "place",i)
        add("gripper",recipe.open_value,"집게 열어 놓기", "place",i)
        add("move_coords",above_place,"놓은 위치에서 수직 상승", "return",i)
        add("move_angles",recipe.home[:],"대기 자세 복귀", "return",i)
    validate_steps(steps)
    return steps


def corrected_pick(recipe, target_pose):
    """The taught pick TCP offset is attached to the tracked source object."""
    recipe.validate()
    return corrected_place(replace(recipe, place=recipe.pick[:], layers=1), target_pose, 0)


def plan_pick(recipe, target_pose):
    """One pick and vertical lift. Ends holding; no home, release or repeat.

    Vision must remain valid through descent. At the close step, the caller
    verifies the final object position once and switches from planar target
    monitoring to camera-health/robot feedback, since a grasped object leaves
    the calibrated plane. Grasp success still requires physical observation.
    """
    pick=corrected_pick(recipe,target_pose)
    above=pick[:]; above[2]+=recipe.lift_mm
    w=tuple(recipe.workspace)
    def step(kind,value,label,phase):
        return Step(kind,value,label,phase,recipe.speed,w,0)
    steps=[step("move_coords",above,"대상 물체 상공까지 부드럽게 접근","approach"),
           step("gripper",recipe.open_value,"집게 열기","pick"),
           step("move_coords",pick,"보정된 집기 위치로 하강","pick"),
           step("gripper",recipe.close_value,"집게 닫기 · 파지 여부는 별도 확인","grasp_commit"),
           step("move_coords",above,"수직 상승 · 집게 유지","carry")]
    return validate_steps(steps)


def validate_steps(steps):
    if not isinstance(steps,list) or not 1 <= len(steps) <= 250:
        raise ValueError("실행 순서가 비었거나 너무 깁니다.")
    for step in steps:
        if not isinstance(step,Step): raise ValueError("알 수 없는 동작 형식")
        integer(step.speed,1,100,"속도")
        w=workspace_checked(list(step.workspace))
        if step.kind=="move_coords":
            if not in_workspace(coords_checked(step.value),w):
                raise ValueError(f"{step.label}: 접근/이동 좌표가 작업 범위 밖입니다.")
        elif step.kind=="move_angles": angles(step.value)
        elif step.kind=="gripper": integer(step.value,0,100,"집게 값")
        else: raise ValueError(f"알 수 없는 동작: {step.kind}")
    return steps


class _FakeRobot:
    """Immediate kinematic test double. Never reports physical grasp success."""
    def __init__(self):
        self.q=[0.]*6; self.c=[150.,0.,180.,180.,0.,0.]; self.g=90
        self.actions=[]; self.enabled=False; self.jogging=None; self.jog_time=0.
        self.planned=self.q[:]
    def get_angles_plan(self): return self.planned[:]
    def get_angles(self):
        if self.jogging:
            axis,sign=self.jogging
            now=time.monotonic()
            self.q[axis]+=sign*2*(now-self.jog_time)
            limit=getattr(self,'smooth_limit',None)
            if limit is not None and (self.q[axis]-limit)*sign>=0:
                self.q[axis]=limit;self.jogging=None
            self.jog_time=now
        return self.q[:]
    def get_coords(self): return self.c[:]
    def get_reference_frame(self): return 0
    def get_end_type(self): return 0
    def get_gripper_value(self): return self.g
    def get_servo_temps(self): return [30]*6
    def get_servo_status(self): return [0]*6
    def get_error_information(self): return 0
    def is_moving(self): return int(self.jogging is not None)
    def is_gripper_moving(self): return 0
    def send_coords(self,c,speed,mode=1,_async=True):
        self.actions.append(("move_coords",c[:],speed,mode)); self.c=c[:]
    def send_angles(self,q,speed,_async=True):
        self.actions.append(("move_angles",q[:],speed)); self.q=q[:]
        self.planned=q[:]
        self.c=[150.,0.,180.,180.,0.,0.]
        return 1
    def precise_version(self):return 8
    def manual_stream(self,*,joint_id,direction,lead):
        # Time-based software double only; real servo behavior is tested live.
        self.get_angles()
        axis=joint_id-1;sign=1 if direction else -1
        self.actions.append(('manual_stream',joint_id,direction,lead))
        self.last_stream_goal={'current':self.q[axis],'origin':self.q[axis],
                               'previous':self.q[axis],'sent':self.q[axis]+sign*lead}
        self.jogging=(axis,sign);self.jog_time=time.monotonic()
        return 1
    def manual_step(self,q,speed,*,joint_id,direction):
        # Ideal movement test double; protocol quantization is tested separately.
        self.actions.append(('manual_step',q[:],speed,joint_id,direction))
        self.q[joint_id-1]=q[joint_id-1]
        return 1
    def precise_stop(self):return self.stop()
    def precise_finish(self):self.actions.append(('hold_target',));return 1
    def smooth_trial_version(self):return 4
    def manual_smooth_trial(self,q,speed,*,joint_id,direction):
        result=self.manual_step(q,speed,joint_id=joint_id,direction=direction)
        self.actions[-1]=('smooth_trial',q[:],speed,joint_id,direction)
        return result
    def j1_profile_version(self):return 1
    def j1_profile_enable(self):
        if not self.enabled:raise RuntimeError('Torque OFF')
        self.profile_ready=True;self.actions.append(('j1_profile_enable',));return 1
    def j1_profile_disable(self):
        self.profile_ready=False;self.actions.append(('j1_profile_disable',));return 1
    def j1_profile_status(self):return 3 if getattr(self,'profile_ready',False) else 0
    def j1_profile_advance(self):return self.j1_profile_status()
    def manual_j1_profile_trial(self,q,speed,*,joint_id,direction):
        if self.j1_profile_status()!=3 or joint_id!=1 or speed!=2:raise RuntimeError('J1 profile not ready')
        result=self.manual_smooth_trial(q,speed,joint_id=joint_id,direction=direction)
        self.actions[-1]=('j1_profile_goal',q[:],speed,joint_id,direction)
        return result
    def smooth_stream_version(self):return 1
    def manual_smooth_stream(self,*,joint_id,direction,travel_limit=None):
        # A moving software double; not evidence of physical servo quality.
        self.get_angles()
        axis=joint_id-1;sign=1 if direction else -1
        if getattr(self,'smooth_origin',None) is None:
            self.smooth_origin=self.q[axis]
        goal=self.q[axis]+sign*56*360/4096
        if travel_limit is not None:
            limit=self.smooth_origin+sign*112*360/4096
            goal=min(goal,limit) if sign>0 else max(goal,limit)
        self.smooth_limit=limit if travel_limit is not None else None
        self.last_stream_goal={'current':self.q[axis],'origin':self.smooth_origin,
                               'previous':self.smooth_origin,'sent':goal,
                               'limit_goal_sent':travel_limit is not None and goal==limit}
        self.actions.append(('smooth_stream',joint_id,direction,travel_limit,goal))
        self.jogging=(axis,sign);self.jog_time=time.monotonic()
        return 1
    def precise_state(self,joint):
        return {'encoder':self.get_encoder(joint),'moving':self.is_moving(),'enabled':int(self.enabled)}
    def send_angle(self,joint_id,degree,speed):
        self.actions.append(('send_angle',joint_id,degree,speed))
        self.q[joint_id-1]=degree
        return 1
    def get_encoder(self,joint_id):
        from joint_encoder import POLARITY, DEGREES_PER_COUNT
        return round(2048 + POLARITY[joint_id-1]*self.q[joint_id-1]/DEGREES_PER_COUNT)
    def set_encoder(self,joint_id,encoder,speed):
        from joint_encoder import encoder_angle
        self.actions.append(('set_encoder',joint_id,encoder,speed))
        self.q[joint_id-1]=encoder_angle(joint_id-1,encoder)
        return 1
    def set_gripper_value(self,value,speed):
        self.actions.append(("gripper",value,speed)); self.g=value
    def jog_angle(self,joint_id,direction,speed,_async=True):
        self.actions.append(('jog_angle',joint_id,direction,speed))
        self.jogging=(joint_id-1,1 if direction else -1); self.jog_time=time.monotonic()
    def stop(self):
        self.get_angles(); self.jogging=None; self.smooth_origin=None; self.smooth_limit=None; self.actions.append(("stop",)); return 1
    def gripper_stop(self): self.actions.append(("gripper_stop",)); return 1
    def is_all_servo_enable(self): return int(self.enabled)
    def are_servos_held(self):return self.is_all_servo_enable()
    def release_all_servos(self): self.actions.append(("release",)); self.enabled=False; return 1
    def focus_all_servos(self): self.actions.append(("hold",)); self.enabled=True; self.planned=self.q[:]; return 1
    def close(self): pass


class RobotAdapter:
    def __init__(self,simulate=True,host="192.0.2.25",port=9000):
        self.simulate=bool(simulate); self.host=host; self.port=int(port)
        self.robot=None
        self.released_by_app=False
        self.cancel=threading.Event()
        self._operation=threading.Lock()
        self._io=threading.RLock()
        # Operator's experiment cutoffs (2026-11-13), not rated servo limits.
        # Only J4 changes; firmware-reported errors always take precedence.
        self.temperature_limits=(60.,60.,60.,70.,60.,60.)
        self.motion_timeout=30.; self.stall_timeout=4.
        self.poll_seconds=.02 if self.simulate else .12
        self.last_stop=None
        self._frame_metadata=None
        self.fine_jog=None
        self.jog_targets=None
        self.jog_reference=None
        self.last_xy_trace=None
        self.last_smooth_trace=None
        self._temperature_samples=[]
        self.j1_profile_enabled=False
        self.j1_profile_close_requested=threading.Event()

    @property
    def actions(self):
        return getattr(self.robot,"actions",[])

    def _required(self):
        if self.robot is None: raise ConnectionError("로봇 연결이 없습니다.")
        return self.robot

    @property
    def connected(self):
        return self.robot is not None and (self.simulate or self.robot.connected)

    def connect(self):
        if self.robot is not None: raise RuntimeError("이미 연결되어 있습니다.")
        self._temperature_samples=[]
        if self.simulate:
            self.robot=_FakeRobot()
        else:
            from framed_socket import FramedMyCobotSocket
            try:
                self.robot=FramedMyCobotSocket(self.host,self.port)
            except TimeoutError as exc:
                raise ConnectionError(f"{self.host}:{self.port} 네트워크 연결 시간 초과. Pi 전원·현재 IP·같은 네트워크 연결을 확인하세요. 로봇 상태 조회 전 단계에서 실패했습니다.") from exc
            except ConnectionRefusedError as exc:
                raise ConnectionError(f"{self.host}:{self.port} 연결 거부. Pi의 로봇 제어 서버가 실행 중이며 이 포트를 사용하는지 확인하세요.") from exc
            except OSError as exc:
                raise ConnectionError(f"{self.host}:{self.port} 네트워크 연결 실패: {exc}") from exc
            self.robot.sock.settimeout(2.)
        self.cancel.clear()
        try:
            if not self.simulate:self.robot.enable_thermal_reports()
            return self.read_state()
        except Exception:
            self.disconnect(); raise

    def disconnect(self):
        self.stop_fine_jog(wait=True)
        if not self._operation.acquire(blocking=False):
            self.stop()
            raise RuntimeError("정지 처리 후 동작 종료를 기다리고 연결을 해제하세요.")
        try:
            with self._io:
                if self.robot is not None: self.robot.close()
                self.robot=None
                self.jog_targets=None
                self.jog_reference=None
        finally: self._operation.release()

    def _read_state_locked(self,guard=None,cancel_sensitive=False,check_frames=True):
        r=self._required()
        def query(method):
            if cancel_sensitive: self._guard(guard)
            try:
                result=method()
            except (TimeoutError, OSError) as exc:
                raise ConnectionError(f"제어 서버 연결 후 {method.__name__} 조회 응답 실패: {exc}. Pi 서버·로봇 제어부 전원·다른 제어 프로그램의 동시 연결을 확인하세요.") from exc
            if cancel_sensitive: self._guard(guard)
            return result
        if self.simulate:
            self._frame_metadata={"reference_frame":0,"end_type":0}
        elif check_frames or self._frame_metadata is None:
            try:
                reference=query(r.get_reference_frame)
                end_type=query(r.get_end_type)
            except AttributeError as exc:
                raise RuntimeError("SDK에서 좌표계 조회를 지원하지 않습니다. 실물 실행을 차단했습니다.") from exc
            if isinstance(reference,bool) or isinstance(end_type,bool) or reference!=0 or end_type!=0:
                raise RuntimeError(f"실물은 베이스 좌표계(0)·플랜지 끝단(0)이 필요합니다. 현재 {reference}/{end_type}; 설정은 자동 변경하지 않습니다.")
            self._frame_metadata={"reference_frame":reference,"end_type":end_type}
        # Firmware telemetry can exceed the SDK's allowed *command* envelope
        # (e.g. Z=420.6 in an upright pose). Display finite feedback faithfully;
        # keep command and preflight workspace limits unchanged.
        return {"angles":angles(query(r.get_angles)),"coords":numbers(query(r.get_coords),6,"현재 좌표 응답"),
                "gripper":query(r.get_gripper_value),"temps":self.record_temperatures(query(r.get_servo_temps)),
                "servo_status":query(r.get_servo_status),"error":query(r.get_error_information),
                "moving":query(r.is_moving),"simulated":self.simulate,"connected":True,
                "thermal_warning":getattr(r,"thermal_warning",None),
                **self._frame_metadata}

    def read_state(self,*,guard=None,cancel_sensitive=False,check_frames=True):
        with self._io: return self._read_state_locked(guard,cancel_sensitive,check_frames)

    def capture_state(self):
        """Read three stationary samples for teaching, including after RELEASE.

        This is read-only and intentionally ignores the STOP latch. The
        operation lock prevents a new motion starting between the samples.
        """
        self.stop_fine_jog(wait=True)
        if not self._operation.acquire(blocking=False):
            raise RuntimeError("동작 중에는 좌표를 저장할 수 없습니다.")
        try:
            samples=[]
            for i in range(3):
                state=self.read_state()
                self._healthy(state)
                if state["moving"] != 0:
                    raise RuntimeError("팔을 멈춘 뒤 현재 위치를 저장하세요.")
                samples.append(state)
                if i<2: time.sleep(.12)
            if any(max(s["angles"][i] for s in samples)-min(s["angles"][i] for s in samples)>.75 for i in range(6)):
                raise RuntimeError("관절이 움직이고 있습니다. 자세를 고정한 뒤 다시 저장하세요.")
            if any(max(s["coords"][i] for s in samples)-min(s["coords"][i] for s in samples)>1. for i in range(3)):
                raise RuntimeError("끝단 위치가 움직이고 있습니다. 자세를 고정한 뒤 다시 저장하세요.")
            result=dict(samples[-1])
            result["capture_samples"]=3
            return result
        finally:
            self._operation.release()

    def _healthy(self,state):
        if state["servo_status"] != [0]*6 or state["error"] != 0:
            raise RuntimeError(f"로봇 오류: {state['servo_status']} / {state['error']}")
        self.check_temperatures(state["temps"])
        if state["moving"] not in (0,1): raise ConnectionError("이동 상태 응답 오류")

    def poll_thermal_recovery(self):
        # Only the idle UI calls this. A running job cannot re-arm its own goals.
        with self._io:
            self._required().enable_thermal_reports()
            return self._read_state_locked(check_frames=False)

    def record_temperatures(self,values):
        """Keep only actual read timestamps; cached health checks are not reads.

        Display the raw measurement. The connected Pi times physical samples.
        Both callers hold the IO lock, so samples retain their acquisition order.
        """
        temps=numbers(values,6,"모터 온도")
        self._temperature_samples=(self._temperature_samples+[(time.monotonic(),temps[:])])[-2:]
        return temps

    def check_temperatures(self,values):
        temps=numbers(values,6,"모터 온도")
        warning=getattr(self.robot,'thermal_warning',None)
        if warning:raise RuntimeError(warning)
        for joint,(temp,limit) in enumerate(zip(temps,self.temperature_limits),1):
            if temp <= 0 or temp >= 255:
                raise RuntimeError(f"J{joint} 온도 응답 오류: {temp:g}°C")
            if temp >= limit and getattr(self.robot,'timed_thermal_supported',False) is not True:
                context=""
                if len(self._temperature_samples)==2:
                    previous,current=self._temperature_samples
                    if current[1]==temps:
                        context=(f" 직전 조회 {previous[1][joint-1]:g}°C → {temp:g}°C"
                                 f" (조회 간격 {current[0]-previous[0]:.3f}초).")
                raise RuntimeError(f"J{joint} 온도 응답 {temp:g}°C · 시험 중지 기준 {limit:g}°C 도달."
                                   f"{context} 실제 발열 또는 온도 측정 이상을 확인하세요. 자동 재개하지 않습니다.")

    def _guard(self,guard):
        if self.cancel.is_set(): raise Cancelled("STOP 요청으로 순서를 중단했습니다.")
        if guard: guard()
        if self.cancel.is_set(): raise Cancelled("STOP 요청으로 순서를 중단했습니다.")

    def reset_stop(self, permit=None):
        watch=self.fine_jog
        # An already-running read has the normal 1 s transport deadline.
        # Do not mistake that read for a motion or drop a valid manual press
        # after only .3 s. Actual operations still have no motion queue.
        timeout=1.1 if watch and watch.monitor_busy.is_set() else 0
        if not self._operation.acquire(timeout=timeout):
            raise RuntimeError("동작 중 STOP을 해제할 수 없습니다.")
        try:
            if permit is not None and not permit():
                raise Cancelled('조회 대기 중 누름 해제 또는 STOP 요청')
            self.cancel.clear()
        finally: self._operation.release()

    def stop(self, include_gripper=True, *, manual=False, completed=False):
        self.cancel.set()
        result={"requested":True,"arm_acknowledged":False,"gripper_acknowledged":False}
        result['gripper_requested']=include_gripper
        # Queries are bounded by the per-socket timeout. The event is set before
        # waiting for IO, so no subsequent movement can start after STOP.
        with self._io:
            if self.robot is not None:
                method=(self.robot.precise_finish if completed else self.robot.precise_stop) if manual else self.robot.stop
                methods=[("arm",method)]
                if include_gripper: methods.append(("gripper",self.robot.gripper_stop))
                for name,method in methods:
                    try: result[name+"_acknowledged"] = method()==1
                    except Exception as exc: result[name+"_error"]=str(exc)
        self.last_stop=result
        return result

    def hold(self):
        self._guard(None)
        if self.j1_profile_enabled:self.stop_fine_jog(wait=True)
        with self._operation,self._io:
            self._guard(None)
            state=self._read_state_locked(cancel_sensitive=True); self._healthy(state)
            if state["moving"] != 0: raise RuntimeError("움직이는 동안 유지 명령을 보낼 수 없습니다.")
            result=self._required().focus_all_servos()
            if result != 1:
                raise RuntimeError("자세 유지 요청의 장치 응답을 확인하지 못했습니다. 이동을 시작하지 않습니다.")
            self.released_by_app=False
            self.jog_targets=None
            self.jog_reference=None
            return {"hold_requested":True,"acknowledged":result==1}

    def release(self):
        self.stop_fine_jog(wait=True)
        result=self.stop()
        if not result["arm_acknowledged"]:
            raise RuntimeError("팔 정지 요청의 장치 응답을 확인하지 못해 RELEASE하지 않았습니다.")
        if not self._operation.acquire(blocking=False):
            raise RuntimeError("진행 중인 동작이 종료된 뒤 RELEASE를 누르세요.")
        try:
            with self._io:
                state=self._read_state_locked()
                if state["moving"] != 0: raise RuntimeError("정지 상태를 확인하지 못해 RELEASE하지 않았습니다.")
                # Even if the ACK is lost, do not infer torque from the
                # device's generic enable query or restart a jog monitor.
                self.released_by_app=True
                ack=self._required().release_all_servos()
                result.update(release_requested=True,release_acknowledged=ack==1)
                return result
        finally: self._operation.release()

    def preflight(self,steps,guard=None):
        validate_steps(steps)
        self._guard(guard)
        state=self.read_state(guard=guard,cancel_sensitive=True); self._healthy(state)
        if state["moving"] != 0: raise RuntimeError("이미 이동 중입니다.")
        if not in_workspace(state["coords"],list(steps[0].workspace)):
            raise ValueError("현재 위치가 작업 범위 밖입니다. 범위와 시작 자세를 확인하세요.")
        # Numerical reachability and sparse path sampling are NOT collision
        # checking. The operator must clear the whole taught travel envelope.
        approaches = {}
        if self.simulate: return approaches
        seed=state["angles"]; current=state["coords"]
        with self._io:
            r=self._required()
            for index, step in enumerate(steps):
                self._guard(guard)
                w=list(step.workspace)
                if step.kind=="move_angles":
                    for k in range(1,11):
                        self._guard(guard)
                        q=[a+(b-a)*k/10 for a,b in zip(seed,step.value)]
                        c=coords_checked(r.angles_to_coords(q))
                        if not in_workspace(c,w): raise ValueError("대기 자세 관절 이동 경로가 작업 범위 밖입니다.")
                    seed=step.value[:]; current=c
                elif step.kind=="move_coords":
                    if not in_workspace(current,w): raise ValueError("현재 위치가 작업 범위 밖입니다.")
                    approach = step.phase == "approach"
                    route = [seed[:]] if approach else None
                    # Position samples plus shortest Euler interpolation provide
                    # a conservative feasibility screen; firmware interpolates
                    # the actual tool orientation during linear execution.
                    count=max(1,math.ceil(math.dist(current[:3],step.value[:3])/10))
                    if approach:
                        count=max(count, math.ceil(max(abs(wrap(x-y)) for x,y in zip(step.value[3:],current[3:]))/4.))
                    for k in range(1,count+1):
                        self._guard(guard)
                        t=k/count
                        c=[current[i]+(step.value[i]-current[i])*t for i in range(3)]
                        c += [wrap(current[i]+wrap(step.value[i]-current[i])*t) for i in range(3,6)]
                        next_seed=angles(r.solve_inv_kinematics(c,seed))
                        if max(abs(a-b) for a,b in zip(next_seed,seed))>45:
                            raise ValueError("인접 경로에서 관절 해가 크게 바뀝니다. 경로/자세를 다시 가르치세요.")
                        seed=next_seed
                        if approach: route.append(seed[:])
                        fk=coords_checked(r.angles_to_coords(seed))
                        if max(abs(fk[i]-c[i]) for i in range(3))>2 or max(abs(wrap(fk[i]-c[i])) for i in range(3,6))>3:
                            raise ValueError("이동 경로의 좌표/자세 해를 확인하지 못했습니다.")
                    current=step.value[:]
                    if approach: approaches[index]=route
        return approaches

    def stop_fine_jog(self, wait=False):
        # UI disarm may request an asynchronous close before disconnect calls
        # us again. Keep that monitor reachable until its final IO releases the
        # operation lock; otherwise an idle disconnect looks like active motion
        # and wrongly sends a global STOP.
        pending=getattr(self,'_closing_jogs',[])
        watch=self.fine_jog
        if watch is not None:
            watch.close(False)
            pending.append(watch)
            self.fine_jog=None
        self._closing_jogs=pending
        if wait:
            for old in pending:
                old.close(True)
                if old.thread and old.thread.is_alive():
                    raise RuntimeError('상태 조회 종료를 기다리는 중입니다. 잠시 후 다시 연결하세요.')
            self._closing_jogs=[]
            self.disable_j1_profile()
        else:
            self._closing_jogs=[old for old in pending if old.thread and old.thread.is_alive()]

    def disable_j1_profile(self):
        if not self.j1_profile_enabled:
            self.j1_profile_close_requested.clear()
            return
        with self._io:
            try:
                if self._required().j1_profile_disable()!=1:
                    raise RuntimeError('J1 원래 설정 복구 응답 오류')
            except Exception:
                # EOF also invokes the Pi's restoration finally block. Do not
                # falsely mark an unacknowledged restoration as successful.
                self._required().close()
                raise
            self.j1_profile_enabled=False
            self.j1_profile_close_requested.clear()

    def prepare_j1_profile(self, workspace=None):
        """Explicit GUI preparation; never called by connect or normal jog."""
        from fine_jog import FineJog
        self.stop_fine_jog(wait=True)
        with self._operation:
            self._guard(None)
            state=self.read_state(check_frames=False);self._healthy(state)
            if state['moving']!=0:raise RuntimeError('정지 후 J1 개선 모드를 준비하세요.')
            with self._io:
                r=self._required();r.j1_profile_version()
                if r.are_servos_held()!=1:raise RuntimeError('자세 유지 ON 후 J1 모드를 준비하세요.')
                self.j1_profile_enabled=True  # Includes an enable ACK loss.
                self.j1_profile_close_requested.clear()
                try:r.j1_profile_enable()
                except Exception:
                    self.disable_j1_profile()
                    raise
            try:
                deadline=time.monotonic()+5.
                while True:
                    self._guard(None)
                    if self.j1_profile_close_requested.is_set():raise Cancelled('J1 모드 준비 취소')
                    with self._io:flags=r.j1_profile_status()
                    if flags in (3,7):break
                    if flags!=1 or time.monotonic()>=deadline:
                        raise RuntimeError('J1 자세 안정·준비 완료를 확인하지 못했습니다.')
                    time.sleep(.08)
                state=self.read_state(check_frames=False);self._healthy(state)
                state['enabled']=1
                self.jog_targets=state['angles'][:];self.jog_reference=state['angles'][:]
                watch=FineJog(self,workspace,state);self.fine_jog=watch
            except Exception:
                self.disable_j1_profile()
                raise
        watch.start()
        return state

    def prepare_fine_jog(self, workspace=None, *, reset_reference=False):
        from fine_jog import FineJog
        if self.released_by_app:
            raise RuntimeError('RELEASE 상태입니다. 자세 유지 ON 후 미세조정을 준비하세요.')
        w=workspace_checked(workspace) if workspace is not None else None
        self.stop_fine_jog(wait=True)
        with self._operation:
            self._guard(None)
            state=self.read_state(check_frames=False)
            if state['servo_status']!=[0]*6 or state['error']!=0:
                raise RuntimeError('로봇이 서보 오류를 보고했습니다.')
            self.check_temperatures(state['temps'])
            if state['moving']!=0: raise RuntimeError('정지한 뒤 미세조정을 준비하세요.')
            if w is not None and not in_workspace(state['coords'],w): raise ValueError('현재 위치가 작업 범위 밖입니다.')
            with self._io:
                enabled=self._required().are_servos_held()
            if type(enabled) is not int or enabled not in (0,1):
                raise RuntimeError('자세 유지 상태 응답을 확인하지 못했습니다.')
            state['enabled']=enabled
            with self._io:
                self._required().precise_version()
            # No controller trajectory goals are sent by manual jog. These
            # cached values are for display/projection only, never other axes.
            if self.jog_targets is None:
                self.jog_reference=state['angles'][:]
                self.jog_targets=state['angles'][:]
            elif reset_reference:
                # Explicit operator read/re-arm acknowledges a new stationary
                # observation. Never rebase the controller's holding targets.
                self.jog_reference=state['angles'][:]
            self._guard(None)
            watch=FineJog(self,w,state)
            self.fine_jog=watch
        watch.start()
        return state

    def jog_hold(self,axis,direction,workspace,keep_running,ui_alive,requested_at=None,step=1.,repeat=True):
        integer(axis,0,5,'축'); integer(direction,0,1,'방향')
        if self.fine_jog is None: raise RuntimeError('미세조정 연결 상태를 먼저 확인하세요.')
        if self.fine_jog.workspace != (workspace_checked(workspace) if workspace is not None else None):
            raise RuntimeError('작업 범위가 변경돼 다시 준비해야 합니다.')
        return self.fine_jog.run(axis,direction,keep_running,ui_alive,requested_at,step,repeat)

    def jog_continuous(self,axis,direction,workspace,keep_running,ui_alive,requested_at=None,lead=1.5):
        if self.fine_jog is None:raise RuntimeError('미세조정 연결 상태를 먼저 확인하세요.')
        if workspace!=self.fine_jog.workspace:raise RuntimeError('미세조정 범위가 변경됐습니다. 상태를 다시 조회하세요.')
        from continuous_jog import run
        return run(self.fine_jog,axis,direction,keep_running,ui_alive,requested_at,lead)

    def jog_smooth_trial(self,axis,direction,workspace,keep_running,ui_alive,requested_at=None,travel_limit=5.,speed_level=1,j1_profile=False):
        self.last_smooth_trace=None
        integer(axis,0,5,'축'); integer(direction,0,1,'방향')
        if self.fine_jog is None:raise RuntimeError('미세조정 연결 상태를 먼저 확인하세요.')
        if workspace!=self.fine_jog.workspace:raise RuntimeError('작업 범위가 변경됐습니다.')
        return self.fine_jog.run(axis,direction,keep_running,ui_alive,requested_at,
                                 travel_limit,False,smooth_trial=True,speed_level=speed_level,j1_profile=j1_profile)

    def jog_smooth_continuous(self,axis,direction,workspace,keep_running,ui_alive,requested_at=None,travel_limit=None):
        self.last_smooth_trace=None
        if self.fine_jog is None:raise RuntimeError('미세조정 연결 상태를 먼저 확인하세요.')
        if workspace!=self.fine_jog.workspace:raise RuntimeError('작업 범위가 변경됐습니다.')
        from continuous_jog import run
        return run(self.fine_jog,axis,direction,keep_running,ui_alive,requested_at,
                   lead=5.,smooth=True,travel_limit=travel_limit)

    def _motion(self,kind,target,speed,guard):
        self.jog_targets=None
        self.jog_reference=None
        integer(speed,1,100,"속도")
        target=coords_checked(target) if kind=="coords" else angles(target)
        with self._operation:
            return self._motion_locked(kind,target,speed,guard)

    def _motion_locked(self,kind,target,speed,guard):
        """Caller owns _operation for the whole command/feedback transaction."""
        self._guard(guard)
        state=self.read_state(guard=guard,cancel_sensitive=True); self._healthy(state)
        if state["moving"] != 0: raise RuntimeError("이미 이동 중입니다.")
        with self._io:
            self._guard(guard)
            r=self._required()
            if kind=="coords": r.send_coords(target,speed,mode=1,_async=True)
            else: r.send_angles(target,speed,_async=True)
        began=time.monotonic(); progress=began; last_frame_check=began; best=float("inf"); stable=0
        while time.monotonic()-began < self.motion_timeout:
            self._guard(guard)
            check_frames=time.monotonic()-last_frame_check>=1.
            state=self.read_state(guard=guard,cancel_sensitive=True,check_frames=check_frames); self._healthy(state)
            if check_frames: last_frame_check=time.monotonic()
            actual=state["coords" if kind=="coords" else "angles"]
            errors=[abs(wrap(a-b)) if kind=="coords" and i>=3 else abs(a-b) for i,(a,b) in enumerate(zip(actual,target))]
            reached=max(errors[:3])<=1.5 and max(errors[3:])<=2 if kind=="coords" else max(errors)<=1.5
            stable=stable+1 if reached and state["moving"]==0 else 0
            if stable>=2: return state
            error=max(errors); now=time.monotonic()
            if error < best-.1: best=error; progress=now
            if not reached and now-progress>self.stall_timeout: raise RuntimeError("이동 진행이 정체되어 중단합니다.")
            time.sleep(self.poll_seconds)
        raise TimeoutError("이동 도착 확인 시간 초과")

    def move_teaching_xy(self,reference,offset,dx,dy,guard=None):
        """Explicit single XY teaching step; never enables torque or clears STOP.

        This coordinates several joints to preserve the tool pose. It is not
        the single-motor jog path and does not use camera predictions.
        """
        from tool_geometry import fixed_height_xy_target, tool_point, teaching_plane_error
        reference=coords_checked(reference)
        self._guard(guard)
        if self.released_by_app:
            raise RuntimeError('RELEASE 상태입니다. 자세 유지 ON 후 조작하세요.')
        self.stop_fine_jog(wait=True)
        if not self._operation.acquire(blocking=False):
            raise RuntimeError('다른 동작 처리 중입니다. XY 이동은 예약하지 않습니다.')
        self.last_xy_trace={'reference':list(reference),'offset':list(offset),
                            'delta_xy':[dx,dy],'simulated':self.simulate,'samples':[]}
        try:
            self._guard(guard)
            state=self.read_state(guard=guard,cancel_sensitive=True); self._healthy(state)
            if state['moving'] != 0: raise RuntimeError('정지한 뒤 XY 교시를 시작하세요.')
            with self._io:
                if self._required().are_servos_held() != 1:
                    raise RuntimeError('토크 OFF 상태입니다. 자세 유지 ON 후 조작하세요.')
            target=coords_checked(fixed_height_xy_target(reference,state['coords'],offset,dx,dy))
            self.last_xy_trace.update(start=state,target=target,last_state=state)
            # Limit this transaction to a local box. IK/FK also screens each
            # short path. Neither is a collision model of the workbench.
            limits=((-281.45,281.45),(-281.45,281.45),(-70,412.67))
            workspace=tuple(v for i,(lo,hi) in enumerate(limits)
                            for v in (max(lo,min(state['coords'][i],target[i])-2),
                                      min(hi,max(state['coords'][i],target[i])+2)))
            self.preflight([Step('move_coords',target,'높이 고정 XY 교시','teach',1,workspace)],guard)
            self._guard(guard)
            # IK may take time. Recheck the start instead of executing an old
            # target after somebody moved the arm during that read-only work.
            fresh=self.read_state(guard=guard,cancel_sensitive=True); self._healthy(fresh)
            if (fresh['moving'] != 0 or max(abs(a-b) for a,b in zip(fresh['angles'],state['angles'])) > .5
                    or math.dist(fresh['coords'][:3],state['coords'][:3]) > 1):
                raise RuntimeError('경로 확인 중 자세가 바뀌었습니다. 현재 상태를 다시 조회하세요.')
            with self._io:
                if self._required().are_servos_held() != 1:
                    raise RuntimeError('경로 확인 중 토크가 해제됐습니다.')
            self.jog_targets=None; self.jog_reference=None
            if self.simulate:
                result=self._motion_locked('coords',target,1,guard)
            else:
                result=self._teaching_coordinated(state,target,reference,offset,guard)
            self.last_xy_trace['last_state']=result
            actual=tool_point(result['coords'],offset); expected=tool_point(target,offset)
            dz,da=teaching_plane_error(reference,result['coords'],offset)
            axis=0 if dx else 1; sign=1 if (dx or dy)>0 else -1
            if (actual[axis]-tool_point(state['coords'],offset)[axis])*sign < .2:
                raise RuntimeError('XY 교시 이동 응답이 0.2mm 미만입니다. 목표를 누적하지 않습니다.')
            if math.dist(actual[:2],expected[:2]) > 1 or abs(dz)>1 or da>1:
                raise RuntimeError(f'XY 교시 도착 오차: XY {math.dist(actual[:2],expected[:2]):.2f}mm / 높이 {dz:+.2f}mm / 방향 {da:.2f}°')
            value={'state':result,'target':target,'tcp_actual':actual,
                    'tcp_target':expected,'height_error_mm':dz,'orientation_error_deg':da,
                    'start':state,'physical_alignment_verified':False}
            self.last_xy_trace.update(completed=True,result=value)
            return value
        except Exception as exc:
            response=self.stop()
            self.last_xy_trace.update(completed=False,error=str(exc),stop_response=response)
            # A Pi guard can fail between client telemetry samples. Show and
            # retain a fresh post-STOP reading, not the pre-failure pose.
            try:
                stopped=self.read_state()
                self.last_xy_trace.update(last_state=stopped,post_stop_state=stopped)
            except Exception as read_error:
                self.last_xy_trace['post_stop_read_error']=str(read_error)
            raise
        finally:
            self._operation.release()

    def _teaching_coordinated(self,start,target,reference,offset,guard):
        """Small joint path with live TCP checks; never use native send_coords.

        The native coordinate path replaced loaded joints' holding goals and
        lowered this arm in the physical 2026-11-17 tests. PJ1 advances only
        the requested increments and retains each measured holding offset.
        """
        from tool_geometry import tool_point,teaching_plane_error
        with self._io:
            r=self._required()
            r.coordinated_version()
            target_q=angles(r.solve_inv_kinematics(target,start['angles']))
        if max(abs(a-b) for a,b in zip(target_q,start['angles']))>3:
            raise ValueError('XY 관절 변화가 3°를 넘습니다. 이동량을 줄이세요.')
        self.last_xy_trace['joint_target']=target_q
        expected=tool_point(target,offset)
        origin=tool_point(start['coords'],offset)
        # Check the joint interpolation actually used by PJ1, not only the
        # manufacturer's Cartesian path. This does not model obstacles.
        for k in range(1,9):
            self._guard(guard)
            q=[a+(b-a)*k/8 for a,b in zip(start['angles'],target_q)]
            with self._io: c=coords_checked(r.angles_to_coords(q))
            tcp=tool_point(c,offset)
            dz,da=teaching_plane_error(reference,c,offset)
            line=[origin[i]+(expected[i]-origin[i])*k/8 for i in range(2)]
            if abs(dz)>1 or da>1 or math.dist(tcp[:2],line)>1:
                raise ValueError('XY 관절 경로가 기준 높이/방향을 유지하지 못합니다.')
        fresh=self.read_state(guard=guard,cancel_sensitive=True)
        self._healthy(fresh)
        if fresh['moving']!=0 or max(abs(a-b) for a,b in zip(fresh['angles'],start['angles']))>.15:
            raise RuntimeError('XY 시작 전 자세가 바뀌었습니다. 다시 조회하세요.')
        with self._io:
            self._guard(guard)
            self.last_xy_trace['servo_start']=r.coordinated_begin(start['angles'],target_q)
        began=progress=time.monotonic(); best=float('inf'); stable=0; nominal_at=None
        while time.monotonic()-began < self.motion_timeout:
            self._guard(guard)
            with self._io: reply=r.coordinated_advance()
            state=self.read_state(guard=guard,cancel_sensitive=True,check_frames=False)
            self.last_xy_trace['last_state']=state
            self._healthy(state)
            tcp=tool_point(state['coords'],offset)
            dz,da=teaching_plane_error(reference,state['coords'],offset)
            entry={'elapsed_s':round(time.monotonic()-began,3),'state':state,
                   'tcp':tcp,'height_error_mm':dz,'orientation_error_deg':da,
                   'goal_sent':reply['goal_sent'],
                   'correction_counts':reply.get('correction_counts',[0]*6)}
            self.last_xy_trace['samples'].append(entry)
            if abs(dz)>1.5 or da>1.5:
                raise RuntimeError(f'XY 이동 중 높이 {dz:+.2f}mm / 방향 {da:.2f}° 변동으로 정지합니다.')
            if any(not min(a,b)-1.5<=v<=max(a,b)+1.5 for a,b,v in zip(origin[:2],expected[:2],tcp[:2])):
                raise RuntimeError('XY 위치가 작은 이동 구간을 벗어났습니다.')
            if any(not min(a,b)-.4<=v<=max(a,b)+.4 for a,b,v in zip(start['angles'],target_q,state['angles'])):
                raise RuntimeError('XY 관절이 계획한 작은 이동 구간을 벗어났습니다.')
            error=max(abs(a-b) for a,b in zip(target_q,state['angles']))
            reached=(reply['goal_sent'] and state['moving']==0 and error<=.25 and
                     math.dist(tcp[:2],expected[:2])<=1 and abs(dz)<=1 and da<=1)
            stable=stable+1 if reached else 0
            axis=0 if abs(expected[0]-origin[0])>=abs(expected[1]-origin[1]) else 1
            if stable>=2:
                sign=1 if expected[axis]>origin[axis] else -1
                if (tcp[axis]-origin[axis])*sign<.2:
                    raise RuntimeError('XY 교시 이동 응답이 0.2mm 미만입니다. 목표를 누적하지 않습니다.')
                with self._io:
                    self._guard(guard)
                    r.coordinated_finish()
                return state
            now=time.monotonic()
            if error<best-.05:best=error;progress=now
            if reply['goal_sent'] and nominal_at is None:
                nominal_at=now; progress=now
            # XY6 pauses leading axes until slower axes physically progress.
            # It never expands the endpoint. Keep the final watchdog too.
            if nominal_at is not None and now-progress>max(self.stall_timeout,8.):
                raise RuntimeError(f'XY 이동 정체: 관절 오차 {error:.2f}° / 높이 {dz:+.2f}mm / 방향 {da:.2f}°')
            time.sleep(.02)
        raise TimeoutError('XY 이동 도착 확인 시간 초과')

    def move_smooth_approach(self, waypoints, speed, workspace, tool_offset, guard=None, *, target_coords):
        """Send one linear approach target and verify the measured path and settled endpoint."""
        from smooth_approach import ApproachPath, follow
        from tool_geometry import tool_point
        integer(speed,1,100,"속도")
        w=workspace_checked(list(workspace))
        offset=numbers(list(tool_offset),3,"집기 중심 오프셋")
        def checked(fn,*args):
            with self._io:
                self._guard(guard)
                return fn(*args)
        with self._operation:
            self._guard(guard)
            r=self._required()
            b=self.read_state()
            self._healthy(b)
            if b['moving'] != 0 or checked(r.are_servos_held) != 1:
                raise RuntimeError('상공 이동은 자세 유지 중인 정지 상태에서 시작하세요.')
            if checked(r.get_fresh_mode) != 1:
                raise RuntimeError('로봇을 최신 목표 우선 모드로 설정한 뒤 상공 이동을 시작하세요.')
            if not waypoints or max(abs(x-y) for x,y in zip(angles(waypoints[0]),b['angles'])) > 1.:
                raise RuntimeError('확인한 상공 경로의 시작 자세가 바뀌었습니다.')
            endpoint = coords_checked(target_coords)
            if max(max(abs(x-y) for x,y in zip(angles(q),waypoints[0])) for q in waypoints) < .01:
                if (max(abs(x-y) for x,y in zip(endpoint[:3],b['coords'][:3])) <= 1.5 and
                        max(abs(wrap(x-y)) for x,y in zip(endpoint[3:],b['coords'][3:])) <= 2. and
                        math.dist(tool_point(endpoint,offset),tool_point(b['coords'],offset)) <= 4.):
                    return b
                raise RuntimeError('상공 자세는 같지만 위치가 목표와 다릅니다.')
            path=ApproachPath(waypoints,lambda q:checked(r.angles_to_coords,q),w,offset)
            if (max(abs(x-y) for x,y in zip(endpoint[:3],path.flange[-1,:3])) > 2. or
                    max(abs(wrap(x-y)) for x,y in zip(endpoint[3:],path.flange[-1,3:])) > 2.):
                raise RuntimeError('상공 경로와 요청한 끝점이 다릅니다.')
            def send_once():
                return checked(r.send_coords, endpoint, speed, 1)
            def check_temps():
                self.check_temperatures(self.record_temperatures(checked(r.get_servo_temps)))
                return True
            checks=(check_temps, lambda: checked(r.get_servo_status)==[0]*6,
                    lambda: checked(r.get_error_information)==0, lambda: checked(r.are_servos_held)==1,
                    lambda: abs(checked(r.get_gripper_value)-b['gripper'])<=2)
            if not all(check() for check in checks):
                raise RuntimeError('상공 이동 전 서보·토크·집게 상태가 달라졌습니다.')
            check_index=0
            def health():
                nonlocal check_index
                if not checks[check_index]():
                    raise RuntimeError('상공 이동 중 서보·토크·집게 상태가 달라졌습니다.')
                check_index=(check_index+1)%len(checks)
            current=checked(r.get_angles_coords)
            if (max(abs(x-y) for x,y in zip(numbers(current,12,'경로 시작 확인')[:6],b['angles'])) > .3 or
                    checked(r.is_moving) != 0):
                raise RuntimeError('경로 계산 중 팔 자세가 바뀌었습니다.')
            checked(r.smooth_session,True)
            try:
                result=follow(path,speed,lambda:checked(r.get_angles_coords),send_once,health,
                              lambda:checked(r.is_moving),lambda:self._guard(guard))
                if not all(check() for check in checks):
                    raise RuntimeError('상공 도착 후 서보·토크·집게 상태가 달라졌습니다.')
            finally:
                # If TCP dropped, the Pi stops its last accepted motion locally.
                with self._io:
                    if self.connected: r.smooth_session(False)
            end_time=time.monotonic()+2.
            settled=0
            previous=None
            while time.monotonic()<end_time:
                final=self.read_state(guard=guard,cancel_sensitive=True,check_frames=False)
                self._healthy(final)
                if (final['moving']==0 and previous is not None and
                        max(abs(x-y) for x,y in zip(previous,final['angles']))<=.18):
                    settled+=1
                    if settled>=2: break
                else: settled=0
                previous=final['angles']
                time.sleep(.05)
            else: raise RuntimeError('상공 이동 정지 후 자세가 안정되지 않았습니다.')
            end_f=final['coords']
            end_tip=tool_point(end_f,offset)
            if (max(abs(x-y) for x,y in zip(endpoint[:3],end_f[:3]))>1.5 or
                    max(abs(wrap(x-y)) for x,y in zip(endpoint[3:],end_f[3:]))>2. or
                    math.dist(tool_point(endpoint,offset),end_tip)>4. or
                    max(abs(x-y) for x,y in zip(path.q[-1],final['angles']))>1.5):
                raise RuntimeError('정지 후 실측 상공 자세가 요청한 끝점에 도달하지 않았습니다.')
            return dict(result,angles=final['angles'],coords=end_f,tool=end_tip)

    def move_coords(self,coords,speed=25,guard=None):
        try: return self._motion("coords",coords,speed,guard)
        except Exception:
            self.stop(); raise

    def move_angles(self,angles,speed=25,guard=None):
        try: return self._motion("angles",angles,speed,guard)
        except Exception:
            self.stop(); raise

    def gripper(self,value,speed=25,guard=None):
        try: return self._gripper(value,speed,guard)
        except Exception:
            self.stop(); raise

    def _gripper(self,value,speed=25,guard=None):
        integer(value,0,100,"집게 값"); integer(speed,1,100,"속도")
        with self._operation:
            self._guard(guard)
            state=self.read_state(guard=guard,cancel_sensitive=True); self._healthy(state)
            if state["moving"] != 0: raise RuntimeError("팔이 이동 중이어서 집게 동작을 시작하지 않았습니다.")
            with self._io:
                self._guard(guard)
                self._required().set_gripper_value(value,speed)
            began=time.monotonic(); stable=0; health_at=began
            while time.monotonic()-began<6:
                self._guard(guard)
                if time.monotonic()-health_at>=.5:
                    state=self.read_state(guard=guard,cancel_sensitive=True,check_frames=False)
                    self._healthy(state)
                    health_at=time.monotonic()
                with self._io:
                    actual=self._required().get_gripper_value()
                    moving=self._required().is_gripper_moving()
                if isinstance(actual,bool) or not isinstance(actual,(int,float)) or not math.isfinite(actual) or not -5<=actual<=110 or moving not in (0,1):
                    raise ConnectionError("집게 피드백 오류")
                stable=stable+1 if abs(actual-value)<=5 and moving==0 else 0
                if stable>=2:
                    return {"command_completed":True,"gripper":actual,"object_grasp_confirmed":None}
                time.sleep(self.poll_seconds)
            raise TimeoutError("집게 목표 개도에 도달하지 못했습니다. 파지/접촉을 확인하세요.")


def run_plan(adapter,steps,guard=None,on_step=None,tool_offset=(0.,0.,0.)):
    """One run, no automatic retry/retraction/release. STOP keeps existing torque.

    on_step(index, step) is called before a step. guard() runs before sending
    commands and while waiting. It must raise on lost/stale/moving target data.
    """
    validate_steps(steps)
    completed=0
    try:
        approaches=adapter.preflight(steps,guard)
        adapter._guard(guard)
        adapter.hold()
        for index,step in enumerate(steps):
            adapter._guard(guard)
            if on_step: on_step(index,step)
            adapter._guard(guard)
            if approaches and index in approaches:
                adapter.move_smooth_approach(approaches[index],step.speed,step.workspace,tool_offset,guard,
                                             target_coords=step.value)
            elif step.kind=="move_coords": adapter.move_coords(step.value,step.speed,guard)
            elif step.kind=="move_angles": adapter.move_angles(step.value,step.speed,guard)
            else: adapter.gripper(step.value,step.speed,guard)
            completed+=1
        return {"program_completed":True,"steps_completed":completed,"physical_stacking_verified":False,"simulated":adapter.simulate}
    except Exception:
        adapter.stop()
        raise
