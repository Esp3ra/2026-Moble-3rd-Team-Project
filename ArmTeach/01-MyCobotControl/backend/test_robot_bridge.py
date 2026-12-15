import importlib.util
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest

spec=importlib.util.spec_from_file_location("robot_bridge",Path(__file__).with_name("robot_bridge.py"))
bridge=importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


class ControlSafetyTests(unittest.TestCase):
    def setUp(self):
        self.folder=tempfile.TemporaryDirectory()
        self.root=Path(self.folder.name)
        self.service=bridge.RobotService(self.root)
        self.service.connect({"simulate":True})

    def tearDown(self):
        self.service.disconnect();self.folder.cleanup()

    def test_connect_never_moves_or_enables_torque(self):
        self.assertEqual(self.service.robot.actions,[])
        self.assertIn("상태 미확인",self.service.torque)

    def test_simulated_capture_cannot_overwrite_real_pose(self):
        sentinel={"angles_deg":[1,2,3,4,5,6],"name":"real"}
        bridge.atomic_json(self.root/"poses"/"real.json",sentinel)
        self.service.capture({"name":"real"})
        self.assertEqual(json.loads((self.root/"poses"/"real.json").read_text(encoding="utf-8")),sentinel)
        self.assertTrue((self.root/"poses-sim"/"real.json").exists())

    def test_known_table_contact_blocks_whole_sequence_before_motion(self):
        bridge.atomic_json(self.service.pose_dir/"unsafe.json",{"angles_deg":[0]*6,"validation":{"needs_reteach":True}})
        with self.assertRaisesRegex(RuntimeError,"책상 접촉"):
            self.service.sequence({"steps":[{"kind":"home"},{"kind":"pose","pose_id":"unsafe"}]})
        self.assertEqual(self.service.robot.actions,[])

    def test_out_of_range_target_never_reaches_robot(self):
        with self.assertRaisesRegex(ValueError,"J5"):
            self.service.move_angles({"angles":[0,0,0,0,161,0]})
        self.assertEqual(self.service.robot.actions,[])

    def test_stop_during_motion_does_not_execute_next_gripper_step(self):
        self.service.robot.minimum_duration=1.5
        timer=threading.Timer(.22,self.service.stop_event.set);timer.start()
        try:
            with self.assertRaises(bridge.Cancelled):
                self.service.sequence({"steps":[{"kind":"home"},{"kind":"close"}]})
        finally:timer.join()
        self.assertFalse(any(a[0]=="gripper" for a in self.service.robot.actions))

    def test_missing_error_telemetry_is_not_treated_as_no_error(self):
        self.service.robot.get_error_information=lambda:None
        with self.assertRaisesRegex(RuntimeError,"오류 코드"):
            self.service.safe_state()

    def test_releasing_reports_request_without_fabricated_torque_verification(self):
        state=self.service.release()
        self.assertIn("RELEASE 전송",state["torque"])
        self.assertIn(("release",),self.service.robot.actions)

    def test_raw_gripper_value_102_is_preserved_and_not_sent_as_command(self):
        self.service.robot.gs=self.service.robot.gt=102
        saved=self.service.capture({"name":"opened"})
        data=json.loads(self.service.pose_path(saved["id"]).read_text(encoding="utf-8"))
        self.assertEqual(data["gripper"]["raw_readback"],102)
        self.assertIsNone(data["gripper"]["reported_value_0_100"])
        self.assertEqual(self.service.robot.actions,[])

    def test_legacy_open_placeholder_does_not_become_a_close_command(self):
        prepared=self.service.prepare_sequence([{"kind":"open","value":0}])
        self.assertEqual(prepared[0]["value"],99)
        self.assertEqual(self.service.robot.actions,[])

    def test_taught_opening_value_is_preserved_in_sequence(self):
        prepared=self.service.prepare_sequence([{"kind":"open","value":87}])
        self.assertEqual(prepared[0]["value"],87)
        self.assertEqual(self.service.robot.actions,[])


    def body_args(self):
        pose = self.service.capture({"name":"몸통", "purpose":"body_pick"})
        return {"id":pose["id"], "height_mm":20, "speed":20,
                "contact_speed":6, "position_tolerance_mm":1}

    def test_small_jog_needs_measured_motion(self):
        robot = self.service.robot
        robot.send_angle = lambda joint,value,speed,_async: robot.actions.append(("requested",joint,value))
        with self.assertRaisesRegex(RuntimeError,"진행 정체"):
            self.service.jog({"joint":1,"delta":1,"tolerance":2})
        self.assertEqual([a for a in robot.actions if a[0]=="requested"], [("requested",1,-9)])

    def test_only_edited_joints_move_and_empty_selection_preserves_torque(self):
        robot = self.service.robot
        self.service.move_angles({"angles":[0]*6, "edited_joints":[]})
        self.assertEqual(robot.actions, [])
        result = self.service.move_angles({"angles":[1,0,0,0,0,0], "edited_joints":[1]})
        self.assertEqual(result["angles"], [1,-20,20,0,0,0])
        self.assertEqual(sum(a[0]=="move" for a in robot.actions), 1)

    def test_jog_rejects_excessive_step_before_motion(self):
        with self.assertRaises(ValueError):
            self.service.jog({"joint":1,"delta":10.1})
        self.assertEqual(self.service.robot.actions, [])

    def test_body_closes_at_taught_pose_and_waits_for_confirmed_lift(self):
        options = self.body_args()
        result = self.service.body_pick(options)
        actions = self.service.robot.actions
        self.assertTrue(result["body_lift_pending"])
        path = [(a[1][2],a[2]) for a in actions if a[0]=="linear"]
        self.assertEqual(path, [(240,20),(220,6)])
        self.assertEqual([a[1] for a in actions if a[0]=="gripper"], [99,0])
        self.assertEqual(self.service.speed,20)
        self.assertFalse(self.service.body_lift({"grasp_confirmed":True})["body_lift_pending"])
        self.assertEqual([a[1][2] for a in actions if a[0]=="linear"], [240,220,240])
        with self.assertRaises(ValueError):
            self.service.body_lift({"grasp_confirmed":True})

    def test_body_requires_dedicated_pose_and_reachable_approach_before_opening(self):
        pose = self.service.capture({"name":"일반 위치"})
        options = self.body_args()
        with self.assertRaisesRegex(ValueError,"몸통 집기 탭"):
            self.service.body_pick({**options,"id":pose["id"]})
        robot = self.service.robot
        solve = robot.solve_inv_kinematics
        robot.solve_inv_kinematics = lambda coords,seed: [999]*6 if coords[2]>220 else solve(coords,seed)
        with self.assertRaises(ValueError):
            self.service.body_pick(options)
        self.assertEqual(robot.actions, [])

    def test_interrupted_descent_never_closes_or_arms_lift(self):
        robot = self.service.robot
        send = robot.send_coords
        def interrupt(coords,speed,mode,_async):
            send(coords,speed,mode,_async)
            if coords[2]==220:
                self.service.stop_event.set()
        robot.send_coords = interrupt
        with self.assertRaises(bridge.Cancelled):
            self.service.body_pick(self.body_args())
        self.assertIsNone(self.service.pending_pick)
        self.assertNotIn(("gripper",0), robot.actions)

    def test_stop_discards_lift_and_position_change_blocks_lift(self):
        options = self.body_args()
        self.service.body_pick(options)
        self.service.stop()
        self.assertIsNone(self.service.pending_pick)
        self.service.stop_event.clear()
        self.service.body_pick(options)
        self.service.robot.target[0] += 8
        with self.assertRaisesRegex(RuntimeError,"집기 자세"):
            self.service.body_lift({"grasp_confirmed":True})
        self.assertIsNone(self.service.pending_pick)
        self.assertEqual(sum(a[0]=="linear" for a in self.service.robot.actions), 4)

    def test_unconfirmed_lift_is_not_sent(self):
        self.service.body_pick(self.body_args())
        with self.assertRaisesRegex(ValueError,"파지 확인"):
            self.service.body_lift({})
        self.assertEqual(sum(a[0]=="linear" for a in self.service.robot.actions), 2)

if __name__=="__main__":
    unittest.main(verbosity=2)
