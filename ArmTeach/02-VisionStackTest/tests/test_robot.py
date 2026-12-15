import math
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from robot import (RobotAdapter,StackRecipe,Step,Cancelled,corrected_place,
                   plan_stack,run_plan,validate_steps)


def recipe(**changes):
    data=dict(pick=[110,-40,90,180,0,0],place=[180,20,100,180,0,0],
              home=[0]*6,reference=[160,20,0],layer_height=12,layers=2,
              lift_mm=30,workspace=[50,240,-100,100,50,230],speed=25,
              open_value=90,close_value=20,yaw_correction=True)
    data.update(changes)
    return StackRecipe(**data).validate()


class RecipeTests(unittest.TestCase):
    def test_reject_nan_and_boolean_and_unknown(self):
        for changes in (dict(layer_height=math.nan),dict(layers=True),
                        dict(speed=25.0),dict(lift_mm=math.inf),dict(yaw_correction="yes")):
            with self.subTest(changes=changes), self.assertRaises(ValueError): recipe(**changes)
        with self.assertRaises(ValueError): StackRecipe.from_dict({**recipe().to_dict(),"unexpected":3})

    def test_serialization(self):
        original=recipe()
        self.assertEqual(original.to_dict(),StackRecipe.from_dict(original.to_dict()).to_dict())

    def test_translation_rotation_and_layer(self):
        result=corrected_place(recipe(),[170,10,90],1)
        self.assertAlmostEqual(result[0],170)
        self.assertAlmostEqual(result[1],30)
        self.assertEqual(result[2],112)
        self.assertEqual(result[3:],[180,0,90])

    def test_world_z_yaw_on_tilted_pose(self):
        # Rz(delta)*Rz(rz)*Ry(ry)*Rx(rx), not local tool rotation.
        result=corrected_place(recipe(place=[180,20,100,37,24,150]),[160,20,60],0)
        self.assertEqual(result[3:],[37,24,-150])

    def test_no_yaw_for_translation_only(self):
        result=corrected_place(recipe(yaw_correction=False),[170,10,90],0)
        self.assertEqual(result,[190,10,100,180,0,0])

    def test_outside_workspace_and_stack_clearance(self):
        with self.assertRaises(ValueError): plan_stack(recipe(),[240,20,0])
        with self.assertRaises(ValueError): plan_stack(recipe(layers=20),[160,20,0])

    def test_layer_filter_keeps_home_and_safe_vertical_approaches(self):
        steps=plan_stack(recipe(),[165,25,0])
        for i in (0,1):
            one=[s for s in steps if s.layer==i]
            self.assertEqual(len(one),11)
            self.assertEqual(one[0].kind,"move_angles")
            self.assertEqual(one[-1].kind,"move_angles")
            low=next(s.value for s in one if s.label=="놓기 위치로 하강")
            high=next(s.value for s in one if s.label=="보정된 놓기 위치 상공")
            self.assertEqual(low[:2],high[:2]); self.assertGreater(high[2],low[2])


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.arm=RobotAdapter(); self.arm.connect()
        self.steps=[s for s in plan_stack(recipe(),[160,20,0]) if s.layer==0]

    def tearDown(self):
        self.arm.disconnect()

    def test_connection_is_read_only(self):
        self.assertEqual(self.arm.actions,[])

    def test_feedback_outside_command_envelope_can_be_read_but_not_commanded(self):
        self.arm.robot.c=[7.9,-17.9,420.6,-90.16,-43.06,-3.83]
        self.assertEqual(self.arm.read_state()['coords'][2],420.6)
        self.assertEqual(self.arm.actions,[])
        with self.assertRaisesRegex(ValueError,'SDK'):
            self.arm.move_coords(self.arm.robot.c)
        self.assertFalse(any(a[0]=='move_coords' for a in self.arm.actions))

    def test_network_timeout_reports_connection_stage(self):
        arm=RobotAdapter(simulate=False)
        with patch('robot.socket.create_connection',side_effect=TimeoutError('timed out')):
            with self.assertRaisesRegex(ConnectionError,'네트워크 연결 시간 초과'):
                arm.connect()
        self.assertIsNone(arm.robot)

    def test_connection_refused_reports_server_stage(self):
        arm=RobotAdapter(simulate=False)
        with patch('robot.socket.create_connection',side_effect=ConnectionRefusedError('refused')):
            with self.assertRaisesRegex(ConnectionError,'연결 거부'):
                arm.connect()
        self.assertIsNone(arm.robot)

    def test_read_timeout_reports_query_stage(self):
        def get_angles():
            raise TimeoutError('timed out')
        self.arm.robot.get_angles=get_angles
        with self.assertRaisesRegex(ConnectionError,'get_angles 조회 응답 실패'):
            self.arm.read_state()
        self.assertEqual(self.arm.actions,[])

    def test_simulated_program_is_not_physical_acceptance(self):
        rows=[]
        result=run_plan(self.arm,self.steps,on_step=lambda i,s:rows.append(i))
        self.assertTrue(result["program_completed"])
        self.assertFalse(result["physical_stacking_verified"])
        self.assertEqual(len(rows),11)
        self.assertFalse(any(a[0]=="release" for a in self.arm.actions))
        self.assertTrue(all(a[3]==1 for a in self.arm.actions if a[0]=="move_coords"))

    def test_entire_plan_rejected_before_commands(self):
        bad=self.steps+[Step("move_coords",[999,0,0,0,0,0],"bad","place",workspace=tuple(recipe().workspace))]
        with self.assertRaises(ValueError): run_plan(self.arm,bad)
        self.assertEqual(self.arm.actions,[])

    def test_guard_loss_prevents_following_gripper(self):
        def on_step(i,step):
            if step.kind=="gripper": self.arm.cancel.set()
        with self.assertRaises(Cancelled): run_plan(self.arm,self.steps,on_step=on_step)
        self.assertFalse(any(a[0] in ("gripper","release") for a in self.arm.actions))
        self.assertTrue(self.arm.last_stop["requested"])

    def test_tracking_failure_stops_and_does_not_release(self):
        count=0
        def guard():
            nonlocal count
            count+=1
            if count>12: raise RuntimeError("대상 인식 손실")
        with self.assertRaisesRegex(RuntimeError,"인식 손실"): run_plan(self.arm,self.steps,guard)
        self.assertTrue(self.arm.cancel.is_set())
        self.assertFalse(any(a[0]=="release" for a in self.arm.actions))

    def test_stop_latch_requires_explicit_reset(self):
        result=self.arm.stop()
        self.assertTrue(result["arm_acknowledged"])
        with self.assertRaises(Cancelled): run_plan(self.arm,self.steps)
        self.arm.reset_stop()
        self.assertTrue(run_plan(self.arm,self.steps)["program_completed"])

    def test_stop_failure_not_claimed_as_acknowledged(self):
        def broken(): raise ConnectionError("link gone")
        self.arm.robot.stop=broken
        result=self.arm.stop()
        self.assertFalse(result["arm_acknowledged"])
        self.assertEqual(result["arm_error"],"link gone")

    def test_feedback_failure_stops_before_more_steps(self):
        original=self.arm.robot.get_coords
        def on_step(i,s):
            if i==1: self.arm.robot.get_coords=lambda:None
        with self.assertRaises(ValueError): run_plan(self.arm,self.steps,on_step=on_step)
        self.assertFalse(any(a[0]=="gripper" for a in self.arm.actions))
        self.arm.robot.get_coords=original

    def test_temperature_rejected_before_hold(self):
        self.arm.robot.get_servo_temps=lambda:[65]*6
        with self.assertRaisesRegex(RuntimeError,"온도"): run_plan(self.arm,self.steps)
        self.assertFalse(any(a[0]=="hold" for a in self.arm.actions))

    def test_j4_experiment_cutoff_is_separate_from_other_axes(self):
        state=self.arm.read_state()
        for temp in (60.,69.9):
            state['temps']=[30.,30.,30.,temp,30.,30.]
            self.arm._healthy(state)
        state['temps'][3]=70.
        with self.assertRaisesRegex(RuntimeError,'J4.*70'):
            self.arm._healthy(state)
        for axis in (0,1,2,4,5):
            state['temps']=[30.]*6;state['temps'][axis]=60.
            with self.assertRaisesRegex(RuntimeError,f'J{axis+1}.*60'):
                self.arm._healthy(state)

    def test_temperature_policy_never_ignores_servo_errors_or_bad_readings(self):
        state=self.arm.read_state();state['temps'][3]=65.
        state['servo_status']=[0,0,0,4,0,0]
        with self.assertRaisesRegex(RuntimeError,'로봇 오류'):
            self.arm._healthy(state)
        for values in ([30.]*5,[30.,30.,30.,float('nan'),30.,30.],
                       [30.,30.,30.,0.,30.,30.]):
            with self.assertRaises((ValueError,RuntimeError)):
                self.arm.check_temperatures(values)

    def test_jog_preparation_at_j4_cutoff_sends_no_motion_or_hold(self):
        self.arm.robot.get_servo_temps=lambda:[30,30,30,70,30,30]
        with self.assertRaisesRegex(RuntimeError,'J4.*70'):
            self.arm.prepare_fine_jog()
        self.assertFalse(any(a[0] in ('hold','manual_step','manual_stream') for a in self.arm.actions))

    def test_temperature_spike_is_not_filtered_and_cached_checks_do_not_fake_time(self):
        # Actual J3 response sequence captured on 2026-11-17: 33, 132, 33.
        normal=[43.,40.,33.,36.,32.,35.]
        high=normal[:];high[2]=132.
        self.arm._temperature_samples=[]
        with patch('robot.time.monotonic',return_value=10.):
            self.arm.record_temperatures(normal)
        for _ in range(5): self.arm.check_temperatures(normal)
        with patch('robot.time.monotonic',return_value=10.168):
            self.arm.record_temperatures(high)
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError,r'J3.*132.*33.*132.*0\.168'):
                self.arm.check_temperatures(high)
        with patch('robot.time.monotonic',return_value=10.336):
            self.arm.record_temperatures(normal)
        self.arm.check_temperatures(normal)
        self.assertEqual(self.arm.actions,[])

    def test_gripper_temperature_crossing_stops_without_release(self):
        self.arm.robot.get_servo_temps=lambda:[30,30,30,69,30,30]
        original=self.arm.robot.set_gripper_value
        def heat(*args):
            result=original(*args)
            self.arm.robot.get_servo_temps=lambda:[30,30,30,70,30,30]
            return result
        with patch.object(self.arm.robot,'set_gripper_value',side_effect=heat), \
             patch.object(self.arm.robot,'is_gripper_moving',return_value=1), \
             self.assertRaisesRegex(RuntimeError,'J4.*70'):
            self.arm.gripper(25)
        self.assertTrue(self.arm.last_stop['arm_acknowledged'])
        self.assertFalse(any(a[0]=='release' for a in self.arm.actions))

    def test_release_is_explicit_and_does_not_move(self):
        result=self.arm.release()
        self.assertTrue(result["release_requested"])
        self.assertEqual([a[0] for a in self.arm.actions],["stop","gripper_stop","release"])

    def test_stop_can_interrupt_a_wait(self):
        self.arm.robot.send_coords=lambda *args,**kwargs:None
        self.arm.robot.is_moving=lambda:0
        started=threading.Event(); errors=[]
        def guard(): started.set()
        def move():
            try: self.arm.move_coords([180,0,180,180,0,0],guard=guard)
            except Exception as exc: errors.append(exc)
        worker=threading.Thread(target=move); worker.start()
        self.assertTrue(started.wait(1)); self.arm.stop(); worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertIsInstance(errors[0],Cancelled)

    def test_cancel_is_checked_between_telemetry_queries(self):
        original=self.arm.robot.get_angles
        def cancel_after_angle():
            self.arm.cancel.set()
            return original()
        self.arm.robot.get_angles=cancel_after_angle
        self.arm.robot.get_coords=lambda:self.fail("STOP 뒤 후속 조회가 실행됐습니다")
        with self.assertRaises(Cancelled):
            self.arm.read_state(cancel_sensitive=True)

    def test_start_outside_workspace_rejects_before_hold(self):
        self.arm.robot.c=[0,0,180,180,0,0]
        with self.assertRaisesRegex(ValueError,"현재 위치"):
            run_plan(self.arm,self.steps)
        self.assertFalse(any(a[0] in ("hold","move_angles","move_coords") for a in self.arm.actions))

    def test_gripper_rejects_arm_already_moving(self):
        self.arm.robot.is_moving=lambda:1
        with self.assertRaisesRegex(RuntimeError,"팔이 이동 중"):
            self.arm.gripper(20)
        self.assertFalse(any(a[0]=="gripper" for a in self.arm.actions))

    def test_real_frame_defaults_required_and_reported(self):
        self.arm.simulate=False  # Existing fake SDK; never opens a socket.
        self.arm.robot.get_reference_frame=lambda:0
        self.arm.robot.get_end_type=lambda:0
        state=self.arm.read_state()
        self.assertEqual((state["reference_frame"],state["end_type"]),(0,0))
        self.arm.robot.get_end_type=lambda:1
        with self.assertRaisesRegex(RuntimeError,"플랜지"):
            self.arm.read_state()
        self.assertEqual(self.arm.actions,[])

    def test_unknown_real_frame_blocks_preflight(self):
        self.arm.simulate=False
        self.arm.robot.get_reference_frame=lambda:-1
        self.arm.robot.get_end_type=lambda:0
        with self.assertRaisesRegex(RuntimeError,"좌표계"):
            run_plan(self.arm,self.steps)
        self.assertFalse(any(a[0] in ("hold","move_coords","move_angles") for a in self.arm.actions))

    def test_failed_hold_ack_never_moves(self):
        self.arm.robot.focus_all_servos=lambda:-1
        with self.assertRaisesRegex(RuntimeError,"유지 요청"):
            run_plan(self.arm,self.steps)
        self.assertFalse(any(a[0] in ("move_coords","move_angles","gripper") for a in self.arm.actions))

    def test_release_requires_stop_ack(self):
        self.arm.robot.stop=lambda:-1
        with self.assertRaisesRegex(RuntimeError,"RELEASE"):
            self.arm.release()
        self.assertFalse(any(a[0]=="release" for a in self.arm.actions))

    def test_capture_after_release_is_read_only(self):
        self.arm.release()
        before=list(self.arm.actions)
        state=self.arm.capture_state()
        self.assertEqual(state["capture_samples"],3)
        self.assertEqual(self.arm.actions,before)
        self.assertTrue(self.arm.cancel.is_set())

    def test_capture_rejects_actual_motion(self):
        self.arm.robot.is_moving=lambda:1
        with self.assertRaisesRegex(RuntimeError,"멈춘 뒤"):
            self.arm.capture_state()
        self.assertEqual(self.arm.actions,[])

    def test_capture_rejects_joint_drift(self):
        samples=iter(([0]*6,[.5,0,0,0,0,0],[1.,0,0,0,0,0]))
        self.arm.robot.get_angles=lambda:next(samples)
        with self.assertRaisesRegex(RuntimeError,"관절이 움직"):
            self.arm.capture_state()
        self.assertEqual(self.arm.actions,[])

    def test_capture_rejects_cartesian_drift(self):
        samples=iter(([150,0,180,180,0,0],[150.6,0,180,180,0,0],[151.2,0,180,180,0,0]))
        self.arm.robot.get_coords=lambda:next(samples)
        with self.assertRaisesRegex(RuntimeError,"끝단 위치"):
            self.arm.capture_state()
        self.assertEqual(self.arm.actions,[])

    def test_capture_rejects_active_operation(self):
        self.arm._operation.acquire()
        try:
            with self.assertRaisesRegex(RuntimeError,"동작 중"):
                self.arm.capture_state()
        finally: self.arm._operation.release()


if __name__=="__main__": unittest.main()
