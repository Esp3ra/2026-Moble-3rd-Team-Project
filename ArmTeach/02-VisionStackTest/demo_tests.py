"""Run reproducible software experiments. This script has no live-device mode.

Generated camera frames pass through the real vision implementation; arm calls
use RobotAdapter(simulate=True). Passing proves software behavior only, never
physical grasping, stacking precision, camera latency, or collision clearance.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import time

import cv2

from runtime import CaptureWorker
from vision import Calibration, Detector
from robot import RobotAdapter, StackRecipe, corrected_place, plan_stack, run_plan


def wait_until(condition, message, timeout=4):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(.02)
    raise AssertionError(message)


def stable(worker):
    def value():
        try:
            return worker.monitor.stable_pose()
        except ValueError:
            return None
    return wait_until(value, "합성 영상의 위치가 안정되지 않았습니다.")


def make_worker():
    detector = Detector()
    worker = CaptureWorker(detector)
    detector.teach(worker.scene.render(), worker.scene.roi)
    calibration = Calibration()
    calibration.fit([[0, 0], [800, 0], [800, 600], [0, 600]],
                    [[100, -100], [260, -100], [260, 20], [100, 20]])
    worker.calibration = calibration
    worker.start_demo()
    return worker


def make_recipe(reference):
    return StackRecipe(
        pick=[150, -70, 80, 180, 0, 0],
        place=[reference[0] + 10, reference[1], 80, 180, 0, 0],
        home=[0, -20, 30, 0, 0, 0], reference=list(reference),
        layer_height=10, layers=1, lift_mm=40,
        workspace=[100, 260, -100, 20, 40, 250], speed=25,
    ).validate()


def perform(worker, recipe, target, on_step=None):
    arm = RobotAdapter(simulate=True)
    arm.connect()
    steps = plan_stack(recipe, target)
    output = {"completed": False, "error": None, "actions": []}
    try:
        output["result"] = run_plan(
            arm, steps,
            guard=lambda: worker.monitor.guard(target),
            on_step=on_step,
        )
        output["completed"] = True
    except Exception as exc:
        output["error"] = str(exc)
    finally:
        output["actions"] = list(arm.actions)
        output["stop"] = arm.last_stop
        arm.disconnect()
    return output


def run_experiments():
    report = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "input": "generated_images", "robot": "software_double",
        "physical_stacking_verified": False,
        "limitations": "No real camera, robot, grasp, collision or assembly accuracy was tested.",
        "cases": [],
    }
    worker = make_worker()
    images = {}
    try:
        reference = stable(worker)
        recipe = make_recipe(reference)
        images["01-fixed.png"] = worker.scene.render()
        fixed = perform(worker, recipe, reference)
        report["cases"].append({
            "name": "fixed_position_program", "expected": "program completes",
            "passed": bool(fixed["completed"] and not fixed["result"]["physical_stacking_verified"]),
            "observation": fixed,
        })

        worker.scene.set_pose(455, 325, 18)
        worker.invalidate()
        moved_pose = stable(worker)
        images["02-displaced.png"] = worker.scene.render()
        mismatch = perform(worker, recipe, reference)
        motion_kinds = {"hold", "move_coords", "move_angles", "gripper", "release"}
        report["cases"].append({
            "name": "fixed_position_rejects_displacement",
            "expected": "reject before motion/hold/gripper", "pose": list(moved_pose),
            "passed": bool(not mismatch["completed"] and mismatch["error"] and
                           not any(a[0] in motion_kinds for a in mismatch["actions"])),
            "observation": mismatch,
        })

        displaced = perform(worker, recipe, moved_pose)
        corrected = corrected_place(recipe, moved_pose)
        expected = [191 + 10 * math.cos(math.radians(18)),
                    -35 + 10 * math.sin(math.radians(18))]
        xy_error = math.dist(corrected[:2], expected)
        report["cases"].append({
            "name": "displaced_target_corrected_program", "expected": "re-detect and complete at corrected target",
            "passed": bool(displaced["completed"] and xy_error < 1),
            "observed_target": corrected, "synthetic_expected_xy": expected,
            "synthetic_xy_error_mm": xy_error, "observation": displaced,
        })

        def push_before_gripper(index, step):
            if step.kind == "gripper":
                captured = worker.snapshot()["timestamp"]
                worker.scene.set_pose(385, 300, 0)
                wait_until(lambda: worker.snapshot()["timestamp"] > captured and
                           (worker.snapshot()["pose"] is None or
                            math.dist(worker.snapshot()["pose"][:2], moved_pose[:2]) > 5),
                           "Injected movement was not detected")

        pushed = perform(worker, recipe, moved_pose, push_before_gripper)
        report["cases"].append({
            "name": "movement_during_program_aborts",
            "expected": "stop without the following gripper command or release",
            "passed": bool(not pushed["completed"] and pushed["stop"] and
                           pushed["stop"]["requested"] and
                           not any(a[0] in ("gripper", "release") for a in pushed["actions"])),
            "observation": pushed,
        })

        current = stable(worker)
        def hide_before_gripper(index, step):
            if step.kind == "gripper":
                captured = worker.snapshot()["timestamp"]
                worker.scene.hide = True
                wait_until(lambda: worker.snapshot()["timestamp"] > captured and
                           worker.snapshot()["pose"] is None,
                           "Injected target loss was not detected")

        lost = perform(worker, recipe, current, hide_before_gripper)
        images["03-hidden.png"] = worker.scene.render()
        report["cases"].append({
            "name": "lost_target_aborts",
            "expected": "stop without the following gripper command or release",
            "passed": bool(not lost["completed"] and lost["stop"] and
                           lost["stop"]["requested"] and
                           not any(a[0] in ("gripper", "release") for a in lost["actions"])),
            "observation": lost,
        })
        report["all_passed"] = all(case["passed"] for case in report["cases"])
        report["case_count"] = len(report["cases"])
        return report, images
    finally:
        worker.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("test-artifacts/demo-report.json"))
    parser.add_argument("--images", action="store_true", help="Save generated test scenes beside the report")
    args = parser.parse_args()
    report, images = run_experiments()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    if args.images:
        for name, frame in images.items():
            # imencode + Python file IO supports Windows paths with Korean text.
            ok, encoded = cv2.imencode(".png", frame)
            if not ok:
                raise RuntimeError("Generated scene PNG encoding failed")
            (args.output.parent/name).write_bytes(encoded.tobytes())
    print(json.dumps({"all_passed": report["all_passed"], "case_count": report["case_count"],
                      "physical_stacking_verified": False, "report": str(args.output)}, ensure_ascii=True))
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
