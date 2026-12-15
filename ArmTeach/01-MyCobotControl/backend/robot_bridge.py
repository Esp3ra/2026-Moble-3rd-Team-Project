"""JSON-lines desktop bridge. Startup and connection never enable torque or move.

The worker owns the SDK socket; a STOP request sets a cancellation event immediately.
Connection queries are never interpreted as torque verification. Simulated data has
its own pose directory and cannot overwrite the real robot's taught positions.
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import queue
import re
import socket
import statistics
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from functools import partial

LIMITS = [(-168, 168), (-140, 140), (-150, 150), (-150, 150), (-155, 160), (-180, 180)]
ZERO = [0.0] * 6
DISPLAY_NAMES = {"bottlecap_pick": "병뚜껑 집는 위치", "bottlecap_place": "병뚜껑 놓는 위치"}


class Cancelled(RuntimeError):
    pass


def six(values):
    return isinstance(values, (list, tuple)) and len(values) == 6 and all(
        isinstance(v, (int, float)) and math.isfinite(v) for v in values
    )


def checked_angles(values):
    if not six(values):
        raise ValueError("6축 각도 6개를 입력하세요.")
    for i, (v, (low, high)) in enumerate(zip(values, LIMITS)):
        if not low <= v <= high:
            raise ValueError(f"J{i+1}: 허용 범위는 {low}~{high}°입니다. 입력: {v}°")
    return [float(v) for v in values]


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    return json.loads(path.read_text(encoding="utf-8"))


class FakeRobot:
    """Deliberately simple software double, not a physical robot simulator."""
    def __init__(self):
        self.q = [-10., -20., 20., 0., 0., 0.]
        self.start = self.q[:]
        self.target = self.q[:]
        self.started = 0.
        self.duration = 0.
        self.grip = 99.
        self.gs = 99.
        self.gt = 99.
        self.gstart = 0.
        self.actions = []
        self.minimum_duration = .18

    def get_angles(self):
        t = 1. if self.duration == 0 else min(1., (time.monotonic()-self.started)/self.duration)
        self.q = [round(x+(y-x)*t, 2) for x, y in zip(self.start, self.target)]
        return self.q[:]

    def send_angles(self, q, speed, _async=True):
        self.start = self.get_angles()
        self.target = list(q)
        self.started = time.monotonic()
        self.duration = max(self.minimum_duration, max(abs(x-y) for x,y in zip(q,self.start))/180)
        self.actions.append(("move", list(q)))

    def send_angle(self, joint, value, speed, _async=True):
        q = self.get_angles(); q[joint-1] = value
        self.send_angles(q, speed, _async)

    def send_coords(self, coords, speed, mode, _async=True):
        if mode != 1:
            raise ValueError("expected a linear move")
        self.send_angles(self.solve_inv_kinematics(coords, self.get_angles()), speed, _async)
        self.actions[-1] = ("linear", list(coords), speed)

    def is_moving(self):
        self.get_angles()
        return int(time.monotonic()-self.started < self.duration)

    def stop(self):
        self.q = self.get_angles(); self.target = self.q[:]; self.duration = 0
        self.actions.append(("stop",)); return 1

    def focus_all_servos(self):
        self.actions.append(("hold",)); return None

    def release_all_servos(self):
        self.actions.append(("release",)); return None

    def get_servo_status(self): return [0]*6
    def get_servo_temps(self): return [31, 30, 31, 32, 30, 30]
    def get_error_information(self): return 0
    def clear_error_information(self): return None
    def get_coords(self): return self.angles_to_coords(self.get_angles())
    def angles_to_coords(self, q): return [q[0], q[1], 200+q[2], q[3], q[4], q[5]]
    def solve_inv_kinematics(self, target, seed): return [target[0],target[1],target[2]-200,*target[3:]]

    def set_gripper_value(self, value, speed):
        self.gs = self.get_gripper_value(); self.gt = value; self.gstart = time.monotonic()
        self.actions.append(("gripper", value)); return None

    def set_gripper_state(self, flag, speed):
        if flag == 254:
            self.gripper_stop(); self.actions.append(("gripper_release",))
        else:
            self.set_gripper_value(99 if flag == 0 else 0, speed)

    def get_gripper_value(self):
        t = min(1., (time.monotonic()-self.gstart)/.3)
        self.grip = self.gs+(self.gt-self.gs)*t
        return round(self.grip)

    def is_gripper_moving(self): return int(time.monotonic()-self.gstart < .3)
    def gripper_stop(self):
        self.gs = self.gt = self.get_gripper_value(); self.gstart = 0.; return 1
    def close(self): return None


class RobotService:
    def __init__(self, data_dir, event=lambda *args: None):
        self.data_dir = Path(data_dir)
        self.event = event
        self.robot = None
        self.pending_pick = None
        self.simulated = False
        self.stop_event = threading.Event()
        self.torque = "상태 미확인"
        self.speed = 25
        self.tolerance = 2.
        self.stop_temperature = 60.
        self.busy = False
        self.last_state = {"connected": False}
        self.host = "192.0.2.25"
        self.port = 9000

    @property
    def pose_dir(self):
        return self.data_dir/("poses-sim" if self.simulated else "poses")

    def log(self, text): self.event("log", {"message": text})
    def check_stop(self):
        if self.stop_event.is_set(): raise Cancelled("사용자 STOP으로 중단했습니다.")

    def settings(self, args):
        speed = int(args.get("speed", self.speed))
        tolerance = float(args.get("tolerance", self.tolerance))
        stop_temperature = float(args.get("stop_temperature", self.stop_temperature))
        if not 1 <= speed <= 100: raise ValueError("속도는 1~100입니다.")
        if not .5 <= tolerance <= 5: raise ValueError("도착 허용 오차는 0.5~5°입니다.")
        if not 40 <= stop_temperature <= 70: raise ValueError("시험 중단 온도는 40~70°C입니다.")
        self.speed, self.tolerance, self.stop_temperature = speed, tolerance, stop_temperature

    def require_robot(self):
        if self.robot is None: raise ConnectionError("먼저 연결 버튼을 누르세요.")
        return self.robot

    def connect(self, args):
        self.disconnect()
        self.simulated = bool(args.get("simulate", False))
        self.host = str(args.get("host", "192.0.2.25"))
        self.port = int(args.get("port", 9000))
        if self.simulated:
            self.robot = FakeRobot()
            self.pose_dir.mkdir(parents=True, exist_ok=True)
            if not list(self.pose_dir.glob("*.json")):
                for name in ("bottlecap_pick", "bottlecap_place"):
                    source = self.data_dir/"poses"/(name+".json")
                    if source.exists():
                        data = json.loads(source.read_text(encoding="utf-8"))
                        data["simulated"] = True
                        atomic_json(self.pose_dir/source.name, data)
        else:
            from pymycobot import MyCobot280Socket
            socket.setdefaulttimeout(4)
            self.robot = MyCobot280Socket(self.host, self.port)
            self.robot._read = partial(self.robot._read, timeout=1.5)
        self.torque = "상태 미확인 · 연결만 완료"
        self.log("모의장치 연결" if self.simulated else f"연결 완료: {self.host}:{self.port} (이동 명령 없음)")
        return self.state()

    def disconnect(self):
        self.pending_pick = None
        if self.robot is not None:
            self.robot.close(); self.robot = None
        self.torque = "연결 해제"
        self.last_state = {"connected": False, "simulated": self.simulated, "torque": self.torque}
        return self.last_state

    def state(self):
        if self.robot is None: return self.last_state
        r = self.robot
        q = r.get_angles()
        if not six(q): raise ConnectionError("관절 각도 응답이 없습니다. 연결을 확인하세요.")
        coords = r.get_coords()
        temps = r.get_servo_temps()
        status = r.get_servo_status()
        error = r.get_error_information()
        self.last_state = {"connected": True, "simulated": self.simulated, "angles": q,
            "coords": coords if six(coords) else None, "temps": temps if six(temps) else None,
            "servo_status": status, "error": error, "gripper": r.get_gripper_value(),
            "moving": r.is_moving(), "torque": self.torque, "busy": self.busy,
            "body_lift_pending": self.pending_pick is not None}
        self.event("state", self.last_state)
        return self.last_state

    def safe_state(self, allow_error=None):
        state = self.state()
        if not state.get("connected"): raise ConnectionError("로봇 연결이 없습니다.")
        if state["servo_status"] != [0]*6:
            raise RuntimeError("서보 오류: "+str(state["servo_status"]))
        allowed_errors = (0,) if allow_error is None else (0, allow_error)
        if state["error"] not in allowed_errors:
            raise RuntimeError("로봇 오류 코드: "+str(state["error"]))
        if state["temps"] is None or any(not 0 < x < self.stop_temperature for x in state["temps"]):
            raise RuntimeError(f"사용자 시험 중단 온도 {self.stop_temperature:g}°C에 도달했거나 온도 조회가 실패했습니다.")
        return state

    def stop(self):
        self.pending_pick = None
        self.stop_event.set()
        result = {"stop_requested": True}
        if self.robot:
            try: result["arm_stop"] = self.robot.stop()
            except Exception as exc: result["arm_stop_error"] = str(exc)
            try: result["gripper_stop"] = self.robot.gripper_stop()
            except Exception as exc: result["gripper_stop_error"] = str(exc)
        self.log("STOP 요청 처리 · 토크 RELEASE는 별도 버튼입니다.")
        return result

    def hold(self):
        self.pending_pick = None
        self.check_stop()
        r = self.require_robot()
        r.focus_all_servos()
        self.torque = "자세 유지 ON 요청"
        self.log("현재 자세 유지 토크 ON 요청")
        return self.state()

    def release(self):
        self.stop()
        self.require_robot().release_all_servos()
        self.torque = "RELEASE 전송 · 수동이동 상태 확인"
        self.log("RELEASE 전송(기본 댐핑). 팔을 받치고 수동이동 상태를 확인하세요.")
        return self.state()

    def pose_path(self, pose_id):
        if not pose_id or Path(pose_id).name != pose_id or pose_id in (".", ".."):
            raise ValueError("잘못된 위치 ID입니다.")
        return self.pose_dir/(pose_id+".json")

    def list_poses(self):
        self.pose_dir.mkdir(parents=True, exist_ok=True)
        output = []
        for path in sorted(self.pose_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
                q = data.get("angles_deg", data.get("custom_angles"))
                if not six(q): continue
                valid = all(low <= v <= high for v, (low, high) in zip(q, LIMITS))
                output.append({"id": path.stem, "name": data.get("display_name", DISPLAY_NAMES.get(path.stem, data.get("name",path.stem))),
                    "purpose": data.get("purpose"), "angles": q, "coords": data.get("sdk_coords"), "gripper": data.get("gripper",{}).get("raw_readback"),
                    "needs_reteach": bool(data.get("validation",{}).get("needs_reteach")) or not valid,
                    "simulated": self.simulated})
            except (ValueError, OSError):
                self.log("읽을 수 없는 위치 파일: "+path.name)
        return output

    def get_pose(self, pose_id, for_motion=True):
        for pose in self.list_poses():
            if pose["id"] == pose_id:
                if for_motion and pose["needs_reteach"]:
                    raise RuntimeError(pose["name"]+": 책상 접촉 또는 범위 초과 기록이 있습니다. 높이를 수정한 뒤 다시 저장하세요.")
                return pose
        raise ValueError("저장 위치를 찾을 수 없습니다: "+str(pose_id))

    def capture(self, args):
        r = self.require_robot()
        if r.is_moving() != 0: raise RuntimeError("팔을 멈춘 뒤 저장하세요.")
        samples = []
        for _ in range(3):
            self.check_stop()
            q = r.get_angles()
            if not six(q): raise ConnectionError("각도 조회 실패")
            samples.append(q); time.sleep(.12)
        if max(max(v)-min(v) for v in zip(*samples)) > .75:
            raise RuntimeError("팔이 움직이고 있습니다. 자세를 잠시 유지한 뒤 저장하세요.")
        q = [round(statistics.median(v),2) for v in zip(*samples)]
        name = str(args.get("name", "새 위치")).strip()[:80]
        if not name: raise ValueError("위치 이름을 입력하세요.")
        pose_id = args.get("id")
        if self.pending_pick and self.pending_pick["pose_id"] == pose_id:
            self.pending_pick = None
        if pose_id:
            path = self.pose_path(pose_id)
            if not path.exists(): raise ValueError("덮어쓸 위치가 없습니다.")
        else:
            pose_id = re.sub(r"[^\w-]+", "_", name).strip("_")[:45] or "pose"
            base = pose_id; number = 2
            while self.pose_path(pose_id).exists():
                pose_id = base+"_"+str(number); number += 1
            path = self.pose_path(pose_id)
        grip = r.get_gripper_value()
        coords = r.get_coords()
        valid = all(low <= v <= high for v, (low,high) in zip(q,LIMITS))
        if args.get("purpose") == "body_pick" and (not valid or not six(coords)):
            raise ValueError("몸통 집기에 사용할 수 있는 관절 각도와 SDK 좌표를 확인하세요.")
        data = {"schema_version": 1, "name":pose_id, "display_name":name, "host":self.host,"port":self.port,
            "saved_at_utc": datetime.now(timezone.utc).isoformat(), "angles_deg":q,
            "sdk_coords":coords if six(coords) else None, "capture_samples":samples,
            "gripper":{"raw_readback":grip,"reported_value_0_100":grip if isinstance(grip,(int,float)) and 0<=grip<=100 else None},
            "torque_command_state_at_capture":self.torque,"within_joint_limits":[low<=v<=high for v,(low,high) in zip(q,LIMITS)],
            "validation":{"needs_reteach":not valid,"physical_clearance":"user_taught_not_automatically_verified"},
            "simulated":self.simulated,"calibration_changed":False}
        if args.get("purpose") == "body_pick":
            data["purpose"] = "body_pick"
        stored = atomic_json(path,data)
        if stored["angles_deg"] != q: raise RuntimeError("위치 저장 검증 실패")
        self.log(f"위치 저장: {name} / "+str(q))
        return {"id":pose_id,"angles":q,"poses":self.list_poses()}

    def delete_pose(self, args):
        path = self.pose_path(str(args["id"]))
        if self.pending_pick and self.pending_pick["pose_id"] == path.stem:
            self.pending_pick = None
        path.unlink()
        return self.list_poses()

    def move(self, target, args=None, joint=None):
        self.pending_pick = None
        self.settings(args or {})
        checked_angles(target)
        self.check_stop()
        r = self.require_robot()
        current = r.get_angles()
        if not six(current): raise ConnectionError("현재 각도 조회 실패")
        recovery = joint is not None and not LIMITS[joint-1][0] <= current[joint-1] <= LIMITS[joint-1][1]
        if recovery:
            if abs(target[joint-1]-current[joint-1]) > 15:
                raise ValueError("범위 밖 축은 15° 이내의 범위 안 목표로 저속 복귀하세요.")
            speed = min(5,self.speed)
        else:
            checked_angles(current); speed = self.speed
        before = self.safe_state(allow_error=joint if recovery else None)
        if before["moving"] != 0: raise RuntimeError("이미 이동 중입니다. STOP 후 다시 시도하세요.")
        self.check_stop()
        if self.torque != "자세 유지 ON 요청":
            r.focus_all_servos(); self.torque = "자세 유지 ON 요청"
        self.check_stop()
        self.log("이동 전: "+str(current)+" → 목표: "+str(target)+f" / 속도 {speed}")
        if joint is None: r.send_angles(target,speed,_async=True)
        else: r.send_angle(joint,target[joint-1],speed,_async=True)
        started = time.monotonic(); best = [abs(x-y) for x,y in zip(current,target)]
        # A 1-degree jog must not pass solely because the global tolerance is 2 degrees.
        tolerances = [min(self.tolerance, max(.05, distance*.4)) if distance else self.tolerance for distance in best]
        progress = [started]*6; stable = 0; last_thermal = started
        time.sleep(.18)
        while time.monotonic()-started < 30:
            self.check_stop()
            q = r.get_angles()
            if not six(q): raise ConnectionError("이동 중 각도 응답이 없습니다.")
            if any(not min(x,y)-3 <= v <= max(x,y)+3 for v,x,y in zip(q,current,target)):
                raise RuntimeError("예상 이동 범위를 벗어났습니다.")
            if r.get_servo_status() != [0]*6: raise RuntimeError("이동 중 서보 오류가 발생했습니다.")
            now = time.monotonic()
            if now-last_thermal >= 1:
                temps = r.get_servo_temps()
                if not six(temps) or any(not 0<t<self.stop_temperature for t in temps):
                    raise RuntimeError("시험 중단 온도 도달 또는 온도 조회 실패")
                last_thermal = now
            errors = [abs(x-y) for x,y in zip(q,target)]
            indices = range(6) if joint is None else [joint-1]
            for i in indices:
                if errors[i] < best[i]-.15: best[i] = errors[i]; progress[i] = now
                if errors[i] > tolerances[i] and now-progress[i] > 2.2:
                    raise RuntimeError(f"J{i+1} 진행 정체: 목표 {target[i]:.2f}°, 실측 {q[i]:.2f}°, 오차 {errors[i]:.2f}°")
            reached = all(errors[i] <= tolerances[i] for i in indices)
            stable = stable+1 if reached and r.is_moving()==0 else 0
            if stable >= 2:
                if recovery and all(low<=v<=high for v,(low,high) in zip(q,LIMITS)) and r.get_error_information()==joint:
                    r.clear_error_information()
                state = self.safe_state()
                self.log("이동 후: "+str(state["angles"])+f" / 최대 오차 {max(errors[i] for i in indices):.2f}°")
                return state
            self.event("angles", {"angles":q})
            time.sleep(.1)
        raise TimeoutError("30초 내 도착하지 못해 중단했습니다.")

    def move_angles(self, args):
        target = checked_angles(args["angles"])
        if "edited_joints" in args:
            axes = args["edited_joints"]
            if not isinstance(axes, list) or any(type(i) is not int or not 1 <= i <= 6 for i in axes):
                raise ValueError("편집한 축 번호가 잘못되었습니다.")
            if not axes:
                return self.state()
            current = checked_angles(self.require_robot().get_angles())
            target = [v if i in axes else current[i-1] for i,v in enumerate(target,1)]
        return self.move(target, args)

    def move_pose(self,args):
        return self.move(self.get_pose(str(args["id"]))["angles"],args)

    def home(self,args): return self.move(ZERO,args)

    def single(self,args):
        joint = int(args["joint"])
        if joint not in range(1,7): raise ValueError("축 번호는 1~6입니다.")
        q = self.require_robot().get_angles()
        if not six(q): raise ConnectionError("각도 응답 없음")
        q[joint-1] = float(args["value"])
        # Only the selected axis may start outside its range; all targets must be valid.
        return self.move(q,args,joint)

    def jog(self,args):
        joint = int(args["joint"])
        q = self.require_robot().get_angles()
        if not six(q) or joint not in range(1,7): raise ValueError("축/각도 조회 오류")
        delta = float(args["delta"])
        if not math.isfinite(delta) or not .09999 <= abs(delta) <= 10:
            raise ValueError("각도 조그는 한 번에 0.1~10°입니다.")
        q[joint-1] += delta
        return self.move(q, args, joint)

    def elevated_pose(self, pose_id, delta):
        pose = self.get_pose(pose_id)
        r = self.require_robot()
        coords = r.angles_to_coords(pose["angles"])
        if not six(coords): raise RuntimeError("좌표 변환 응답이 없습니다.")
        coords[2] += delta
        return self.ik_target(coords,pose["angles"])

    def ik_target(self,coords,seed):
        r = self.require_robot()
        q = checked_angles(r.solve_inv_kinematics(coords,seed))
        actual = r.angles_to_coords(q)
        if not six(actual) or max(abs(actual[i]-coords[i]) for i in range(3))>1:
            raise RuntimeError("해당 좌표에 도달하는 관절 해를 확인하지 못했습니다.")
        if max(abs((actual[i]-coords[i]+180)%360-180) for i in range(3,6))>2:
            raise RuntimeError("목표 자세 방향을 만족하지 못합니다.")
        return q

    def jog_xyz(self,args):
        axis = int(args["axis"])
        if axis not in range(3): raise ValueError("XYZ 축 번호 오류")
        r = self.require_robot(); q = r.get_angles(); coords = r.get_coords()
        if not six(q) or not six(coords): raise RuntimeError("현재 좌표 조회 실패")
        delta = float(args["delta"])
        if not math.isfinite(delta) or abs(delta)>30: raise ValueError("XYZ 조그는 한 번에 30mm 이내입니다.")
        coords[axis] += delta
        return self.move(self.ik_target(coords,q),args)

    def gripper(self,args):
        self.pending_pick = None
        self.settings(args); self.check_stop()
        r = self.require_robot(); action = str(args.get("action","open"))
        if action not in ("open","close","value","stop","release"):
            raise ValueError("지원하지 않는 집게 동작입니다.")
        if action == "stop": return {"result":r.gripper_stop()}
        if action == "release":
            r.set_gripper_state(254,self.speed); return {"release_command_sent":True}
        initial = r.get_gripper_value()
        if not isinstance(initial,(int,float)) or not -5<=initial<=110:
            raise RuntimeError("집게 값 조회 실패")
        value = int(args.get("value",99 if action=="open" else 0))
        if not 0<=value<=100: raise ValueError("집게 명령값은 0~100입니다.")
        if action=="close": r.set_gripper_state(1,self.speed)
        else: r.set_gripper_value(value,self.speed)
        self.log(f"집게 {action} 전송 / 속도 {self.speed}")
        started = time.monotonic(); previous = None; stable_since = None
        while time.monotonic()-started < 6:
            self.check_stop()
            actual = r.get_gripper_value(); moving = r.is_gripper_moving()
            if not isinstance(actual,(int,float)) or not -5<=actual<=110: raise RuntimeError("집게 피드백 손실")
            self.event("gripper", {"value":actual,"moving":moving})
            changed = abs(actual-initial)>=3
            if previous is not None and abs(actual-previous)<=1:
                if stable_since is None: stable_since=time.monotonic()
            else: stable_since=None
            reached = abs(actual-value)<=5 if action in ("open","value") else changed
            settled = moving==0 or (stable_since is not None and time.monotonic()-stable_since>=1.5 and time.monotonic()-started>=3)
            if reached and settled:
                return {"value":actual,"moving":moving,"command_sent":True,"object_grasp_confirmed":None}
            previous=actual; time.sleep(.15)
        r.gripper_stop()
        raise RuntimeError("집게의 도착/접촉 상태를 확인하지 못했습니다. 손이나 책상과의 접촉을 확인하세요.")

    @staticmethod
    def sdk_pose_matches(actual, target, mm, deg):
        if not six(actual):
            return False
        return (math.dist(actual[:3], target[:3]) <= mm and
                all(abs((a-b+180)%360-180) <= deg for a,b in zip(actual[3:],target[3:])))

    def require_pick_position(self, target, mm):
        state = self.safe_state()
        if state["moving"] != 0 or not self.sdk_pose_matches(state["coords"], target, mm, self.tolerance):
            raise RuntimeError("집기 자세 도착을 확인하지 못했습니다. 현재 위치를 확인하세요.")
        self.check_stop()
        return state

    def pick_linear(self, target, speed, mm, *, vertical_from=None):
        r = self.require_robot()
        initial = self.safe_state()
        if initial["moving"] != 0 or not six(initial["coords"]):
            raise RuntimeError("현재 정지 자세를 확인할 수 없습니다.")
        if vertical_from is not None:
            self.require_pick_position(vertical_from, mm)
        if self.torque != "자세 유지 ON 요청":
            self.hold()
        self.check_stop()
        # A single native linear move. Poll actual pose without resending the goal.
        r.send_coords(list(target), speed, 1, _async=True)
        deadline = time.monotonic() + 30
        stable = 0
        while time.monotonic() < deadline:
            self.check_stop()
            state = self.safe_state()
            q, actual, moving = state["angles"], state["coords"], state["moving"]
            checked_angles(q)
            if not six(actual) or moving not in (0, 1):
                raise RuntimeError("직선 이동 피드백 손실")
            if vertical_from is not None:
                low, high = sorted((vertical_from[2],target[2]))
                on_line = [*target[:2], actual[2], *target[3:]]
                if not low-mm <= actual[2] <= high+mm or not self.sdk_pose_matches(actual, on_line, mm, self.tolerance):
                    raise RuntimeError("집기 수직 경로 이탈")
            stable = stable + 1 if moving == 0 and self.sdk_pose_matches(actual, target, mm, self.tolerance) else 0
            if stable >= 2 and time.monotonic() < deadline:
                self.check_stop()
                return
            self.stop_event.wait(.1)
        raise RuntimeError("직선 이동 도착 시간 초과")

    def body_pick(self, args):
        self.pending_pick = None
        self.settings(args)
        self.check_stop()
        pose = self.get_pose(str(args["id"]))
        if pose.get("purpose") != "body_pick":
            raise ValueError("몸통 집기 탭에서 기억한 공급대 위치를 선택하세요.")
        target = pose["coords"]
        if not six(target):
            raise ValueError("SDK 좌표가 있는 몸통 집기 위치를 다시 저장하세요.")
        height = float(args["height_mm"])
        mm = float(args["position_tolerance_mm"])
        contact_speed = int(args["contact_speed"])
        if not 5 <= height <= 30 or not .2 <= mm <= 3 or height <= 2*mm:
            raise ValueError("접근 높이 5~30mm, 위치 오차 0.2~3mm이며 높이는 오차의 두 배를 넘어야 합니다.")
        if not 1 <= contact_speed <= self.speed:
            raise ValueError("집기 속도는 1부터 이송 속도까지 설정하세요.")
        above = target.copy()
        above[2] += height
        self.ik_target(target, pose["angles"])
        self.ik_target(above, pose["angles"])
        initial = self.safe_state()
        checked_angles(initial["angles"])
        if initial["moving"] != 0 or not six(initial["coords"]):
            raise RuntimeError("팔이 멈추고 현재 좌표가 확인된 뒤 집기를 시작하세요.")
        self.log("몸통 집기: 집게 열기")
        opened = self.gripper({**args,"action":"open","value":99})
        if opened["moving"] != 0:
            raise RuntimeError("집게 열림 후 정지를 확인하지 못했습니다.")
        self.log("몸통 집기: 집기 위치 상공으로 직선 이동")
        self.pick_linear(above, self.speed, mm)
        self.log("몸통 집기: 수직 하강")
        self.pick_linear(target, contact_speed, mm, vertical_from=above)
        self.require_pick_position(target, mm)
        travel_speed = self.speed
        try:
            closed = self.gripper({**args,"action":"close","speed":contact_speed})
        finally:
            self.speed = travel_speed
        if closed["moving"] != 0 or closed["value"] >= opened["value"]-2:
            raise RuntimeError("집게 닫힘 피드백을 확인하지 못했습니다.")
        self.require_pick_position(target, mm)
        self.pending_pick = {"target":target,"above":above,"speed":contact_speed,
                             "mm":mm,"deg":self.tolerance,"grip":closed["value"],"pose_id":pose["id"]}
        self.log("집게 닫힘 · 몸통을 잡았는지 확인한 뒤 상승하세요.")
        return self.state()

    def body_lift(self, args):
        self.check_stop()
        pending, self.pending_pick = self.pending_pick, None
        if not pending or args.get("grasp_confirmed") is not True:
            raise ValueError("몸통 집기 후 파지 확인이 필요합니다.")
        self.tolerance = pending["deg"]
        state = self.require_pick_position(pending["target"], pending["mm"])
        if (not isinstance(state["gripper"], (int,float)) or
                not abs(state["gripper"]-pending["grip"]) <= 3 or self.robot.is_gripper_moving() != 0):
            raise RuntimeError("집게 개도 또는 정지 상태가 달라졌습니다. 파지를 다시 확인하세요.")
        self.pick_linear(pending["above"], pending["speed"], pending["mm"], vertical_from=pending["target"])
        self.log("몸통 집기: 확인한 파지 자세에서 수직 상승 완료")
        return self.state()

    def prepare_sequence(self, steps):
        if not isinstance(steps,list) or not 1<=len(steps)<=100:
            raise ValueError("순서는 1~100단계로 구성하세요.")
        prepared=[]
        for step in steps:
            kind = step.get("kind")
            row=dict(step)
            if kind=="pose": row["target"] = self.get_pose(str(step["pose_id"]))["angles"]
            elif kind=="above": row["target"] = self.elevated_pose(str(step["pose_id"]),float(step.get("value",30)))
            elif kind=="home": row["target"] = ZERO[:]
            elif kind=="wait":
                if not 0<=float(step.get("value",1))<=60: raise ValueError("대기는 0~60초입니다.")
            elif kind=="z":
                distance=float(step.get("value",30))
                if not math.isfinite(distance) or abs(distance)>30:
                    raise ValueError("순서의 Z 이동은 한 번에 30mm 이내입니다.")
            elif kind=="open":
                # Early sequence files used zero as an unused placeholder.
                # Preserve their original open-to-99 meaning, never close to zero.
                value=int(step.get("value",99) or 99)
                if not 1<=value<=100:
                    raise ValueError("집게 열기 개도는 1~100입니다.")
                row["value"]=value
            elif kind not in ("open","close","z"):
                raise ValueError("지원하지 않는 단계 종류: "+str(kind))
            prepared.append(row)
        return prepared

    def sequence(self,args):
        self.settings(args)
        steps = self.prepare_sequence(args["steps"])
        cycles = int(args.get("cycles",1))
        if not 1<=cycles<=20: raise ValueError("반복은 1~20회입니다.")
        report={"started_at_utc":datetime.now(timezone.utc).isoformat(),"simulated":self.simulated,"completed":False,"speed":self.speed,"tolerance_deg":self.tolerance,"stop_temperature":self.stop_temperature,"steps":[],"object_transfer_confirmed":None}
        try:
            for cycle in range(cycles):
                for index,step in enumerate(steps):
                    self.check_stop()
                    self.event("progress", {"step":index,"total":len(steps),"cycle":cycle+1,"cycles":cycles,"label":step.get("label",step["kind"])})
                    kind=step["kind"]
                    self.log(f"{cycle+1}회 {index+1}/{len(steps)}: "+step.get("label",kind))
                    if kind in ("pose","above","home"): result=self.move(step["target"],args)
                    elif kind in ("open","close"): result=self.gripper({**args,"action":kind,"value":step.get("value",99 if kind=="open" else 0)})
                    elif kind=="z": result=self.jog_xyz({**args,"axis":2,"delta":float(step.get("value",30))})
                    else:
                        end=time.monotonic()+float(step.get("value",1))
                        while time.monotonic()<end: self.check_stop(); time.sleep(.05)
                        result={"wait_seconds":step.get("value",1)}
                    report["steps"].append({"index":index,"cycle":cycle+1,"step":step,"result":result})
            report["completed"]=True
            return {"completed":True,"state":self.state(),"steps":len(report["steps"]),"object_transfer_confirmed":None}
        except Exception as exc:
            report["error"]=str(exc); raise
        finally:
            stamp=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            atomic_json(self.data_dir/"results"/("sequence_"+("sim_" if self.simulated else "real_")+stamp+".json"),report)

    def server_start(self,args):
        target=str(args.get("ssh_target","mycobot"))
        if not re.fullmatch(r"[A-Za-z0-9_.@:-]+",target) or target.startswith("-"):
            raise ValueError("SSH 대상 이름을 확인하세요.")
        remote = '''from pathlib import Path
import hashlib,subprocess,time
root=Path.home() / 'mycobot-test'
expected={'start_server.py':'04584bb63ecc2a29929716527c6188c655f3c1a51eac661045a6811725cfcc17','Server_280.py':'58668451bb6260b673f3f2df146df993b05e9902a78d6da68f487d6009d11cb3'}
for name,wanted in expected.items():
    if hashlib.sha256((root/name).read_bytes()).hexdigest()!=wanted:
        raise SystemExit('Server source changed; inspect it before starting')
ports=subprocess.run(['ss','-ltn'],stdout=subprocess.PIPE,text=True,timeout=5).stdout
if ':9000' not in ports:
    users=subprocess.run(['sudo','-n','fuser','/dev/ttyAMA0'],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,timeout=5)
    if users.returncode!=1 or users.stdout.strip():
        raise SystemExit('UART is in use or ownership could not be checked')
    with (root/'tcp_server.log').open('a') as log:
        process=subprocess.Popen(['/usr/bin/python3','-u',str(root/'start_server.py')],cwd=str(root),stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
    time.sleep(2)
    print('Started server PID',process.pid)
else: print('Server already listening')
'''
        completed=subprocess.run(["ssh","-o","BatchMode=yes","-o","ConnectTimeout=8","-o","ConnectionAttempts=1",target,"python3 -u -"],input=remote,encoding="utf-8",errors="replace",stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=25,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        text=(completed.stdout+"\n"+completed.stderr).strip()
        self.log(text)
        if completed.returncode: raise ConnectionError(text or "Pi 서버 시작 실패")
        return {"message":text,"motion_command_sent":False}


MOTION_COMMANDS={"hold","move_angles","move_pose","home","single","jog","jog_xyz","gripper","sequence","body_pick","body_lift"}


def serve(data_dir):
    protocol = sys.stdout
    sys.stdout = sys.stderr  # SDK diagnostic prints must never corrupt the protocol.
    lock = threading.Lock()
    def emit(message):
        with lock:
            protocol.write(json.dumps(message,ensure_ascii=False,allow_nan=False)+"\n"); protocol.flush()
    service=RobotService(data_dir,lambda name,data:emit({"event":name,"data":data}))
    pending=queue.PriorityQueue(); counter=itertools.count(); generation=[0]
    dispatch_lock = threading.Lock()
    def worker():
        while True:
            _,_,request=pending.get()
            if request is None: return
            command=request.get("command"); args=request.get("args") or {}; request_id=request.get("id")
            moving=command in MOTION_COMMANDS
            try:
                if moving or command == "capture":
                    with dispatch_lock:
                        if request["generation"] != generation[0]:
                            raise Cancelled("STOP 전에 대기 중이던 동작을 취소했습니다.")
                        service.stop_event.clear()
                    service.busy = moving
                if command=="stop": result=service.stop()
                elif command=="release": result=service.release()
                elif command=="connect": result=service.connect(args)
                elif command=="disconnect": result=service.disconnect()
                elif command=="read": result=service.state()
                elif command=="poses": result=service.list_poses()
                elif command=="capture":
                    result=service.capture(args)
                elif command=="delete_pose": result=service.delete_pose(args)
                elif command=="server_start": result=service.server_start(args)
                elif command in MOTION_COMMANDS: result=getattr(service,command)(args) if command!="hold" else service.hold()
                else: raise ValueError("지원하지 않는 명령: "+str(command))
                emit({"id":request_id,"ok":True,"result":result})
            except Exception as exc:
                if moving: service.stop()
                if isinstance(exc,(OSError,ConnectionError,TimeoutError)) and not isinstance(exc,Cancelled):
                    service.disconnect(); emit({"event":"state","data":service.last_state})
                emit({"id":request_id,"ok":False,"error":str(exc),"error_type":type(exc).__name__})
            finally:
                service.busy=False
    thread=threading.Thread(target=worker,daemon=True); thread.start()
    emit({"event":"ready","data":{"limits":LIMITS,"data_dir":str(data_dir)}})
    try:
        for line in sys.stdin:
            try:
                request=json.loads(line)
                with dispatch_lock:
                    if request.get("command") in ("stop","release"):
                        generation[0]+=1; service.stop_event.set()
                    request["generation"]=generation[0]
                priority=0 if request.get("command") in ("stop","release") else 10
                pending.put((priority,next(counter),request))
            except Exception as exc:
                emit({"ok":False,"error":"入力/입력 오류: "+str(exc)})
    finally:
        with dispatch_lock:
            generation[0] += 1
            service.stop_event.set()
        pending.put((100,next(counter),None))
        thread.join(timeout=6)
        if not thread.is_alive(): service.disconnect()


if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--data-dir",type=Path,default=Path(os.environ.get("LOCALAPPDATA",Path.home()))/"mycobot-control")
    args=parser.parse_args()
    serve(args.data_dir)
