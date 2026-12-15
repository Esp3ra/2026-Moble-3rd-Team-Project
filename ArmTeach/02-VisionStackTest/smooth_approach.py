"""Track one native Cartesian approach using independent joint and tool feedback."""
import math
import time

import numpy as np

from robot import angles, coords_checked, in_workspace, numbers, wrap
from tool_geometry import tool_point


def joint_at(rows, distances, at):
    i = min(len(rows) - 2, max(0, int(np.searchsorted(distances, at, side="right")) - 1))
    fraction = (at - distances[i]) / (distances[i + 1] - distances[i])
    return rows[i] + fraction * (rows[i + 1] - rows[i])


def nearest(rows, distances, observed, low, high):
    first = max(0, int(np.searchsorted(distances, low)) - 1)
    last = min(len(rows) - 1, max(first + 1, int(np.searchsorted(distances, high))))
    starts = rows[first:last]
    segments = rows[first + 1:last + 1] - starts
    lengths = np.sum(segments * segments, axis=1)
    fractions = np.clip(np.sum((observed - starts) * segments, axis=1) / np.maximum(lengths, 1e-12), 0., 1.)
    residuals = np.linalg.norm(starts + fractions[:, None] * segments - observed, axis=1)
    k = int(np.argmin(residuals))
    i = k + first
    return float(distances[i] + fractions[k] * (distances[i + 1] - distances[i])), float(residuals[k])


class ApproachPath:
    def __init__(self, waypoints, fk, workspace, offset):
        joints = np.asarray([angles(q) for q in waypoints], dtype=float)
        if len(joints) < 2:
            raise ValueError("상공 접근에 시작과 끝 관절 자세가 필요합니다.")
        lengths = np.max(np.abs(np.diff(joints, axis=0)), axis=1)
        joints = joints[np.r_[True, lengths > 1e-7]]
        if len(joints) < 2:
            raise ValueError("상공 접근 거리 0")
        lengths = np.r_[0., np.cumsum(np.max(np.abs(np.diff(joints, axis=0)), axis=1))]
        self.length = float(lengths[-1])
        # Retain every original corner. Add samples no further than one degree apart.
        self.s = np.unique(np.r_[lengths, np.linspace(0., self.length, int(math.ceil(self.length)) + 1)])
        self.q = np.asarray([joint_at(joints, lengths, x) for x in self.s])
        self.flange = np.asarray([coords_checked(fk(row.tolist())) for row in self.q])
        if any(not in_workspace(row, workspace) for row in self.flange):
            raise ValueError("상공 경로가 확인한 작업 범위 밖입니다.")
        self.tip = np.asarray([tool_point(row.tolist(), offset) for row in self.flange])
        self.workspace = workspace
        self.offset = offset

    def locate(self, q, flange, last, upper):
        low, high = max(0., last - 3.), min(self.length, upper + 3.)
        at, angular_error = nearest(self.q, self.s, q, low, high)
        _, flange_error = nearest(self.flange[:, :3], self.s, flange[:3], low, high)
        tip = tool_point(flange, self.offset)
        _, tip_error = nearest(self.tip, self.s, tip, low, high)
        if (angular_error > 3.5 or max(flange_error, tip_error) > 8. or
                not in_workspace(flange, self.workspace) or at < last - 1.5 or at > upper + 1.5):
            raise RuntimeError(f"상공 경로 이탈 · 집게 {tip_error:.1f}mm / 손목 {flange_error:.1f}mm / 관절 {angular_error:.1f}°")
        return at, tip_error, flange_error


def follow(path, speed, pose, send_once, health, moving, guard, clock=time.monotonic, sleep=time.sleep):
    """One native motion command, followed exclusively by observations until STOP/arrival."""
    guard()
    initial = numbers(pose(), 12, "이동 전 관절·손목 조회")
    if max(abs(x-y) for x,y in zip(initial[:6],path.q[0])) > .4:
        raise RuntimeError("목표 전송 직전 팔이 움직였습니다.")
    guard()
    start = clock()
    if send_once() != 1:
        raise ConnectionError("단일 상공 목표 응답 없음")
    if clock() - start > .5:
        raise TimeoutError("상공 목표 확인 응답 지연")
    best = progress = 0.
    progressed_at = last_tick = clock()
    previous = None
    last_motion = settle_at = None
    max_pause = 0.
    stats = {"goals":1, "samples":0, "moving_updates":0,
             "max_tip_error_mm":0., "max_flange_error_mm":0.}
    deadline = max(8., path.length / max(1., min(float(speed),10.)) * 4. + 6.)
    while clock()-start < deadline:
        guard()
        values = numbers(pose(),12,"관절·손목 동시 조회")
        guard()
        now = clock()
        if now-last_tick > .55:
            raise TimeoutError("연속 이동 중 자세 피드백 지연")
        last_tick = now
        q, f = values[:6], values[6:]
        at, tip_error, flange_error = path.locate(q,f,progress,path.length)
        progress = max(progress,at)
        stats["samples"] += 1
        stats["max_tip_error_mm"] = max(stats["max_tip_error_mm"],tip_error)
        stats["max_flange_error_mm"] = max(stats["max_flange_error_mm"],flange_error)
        if previous is not None and .1*path.length < at < .9*path.length:
            if max(abs(x-y) for x,y in zip(q,previous)) >= .08:
                stats["moving_updates"] += 1
                if last_motion is not None:
                    max_pause=max(max_pause,now-last_motion)
                last_motion=now
        else:
            last_motion=None
        previous=q
        if at > best+.15:
            best,progressed_at=at,now
        tip=tool_point(f,path.offset)
        left=math.dist(tip,path.tip[-1])
        close=(max(abs(x-y) for x,y in zip(q,path.q[-1]))<=1.5 and left<=4. and
               max(abs(x-y) for x,y in zip(f[:3],path.flange[-1,:3]))<=1.5 and
               max(abs(wrap(x-y)) for x,y in zip(f[3:],path.flange[-1,3:]))<=2.)
        if close and moving()==0:
            if settle_at is None:
                settle_at=now
            elif now-settle_at>=.18:
                guard()
                return dict(stats,duration_s=now-start,longest_mid_feedback_interval_s=max_pause,
                            angles=q,coords=f,tool=tip)
        else:
            settle_at=None
        if now-progressed_at>3.:
            raise RuntimeError(f"상공 목표 미도착 · 집게 잔여 {left:.1f}mm · 목표 1회 전송 후 정지")
        health()
        sleep(max(.005,.085-(clock()-now)))
    raise TimeoutError("단일 상공 목표 도착 확인 시간 초과")
