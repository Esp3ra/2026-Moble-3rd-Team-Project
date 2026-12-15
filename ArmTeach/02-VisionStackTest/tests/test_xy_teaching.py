"""Fixed-height teaching: simulated transport, never physical acceptance."""
import unittest
from unittest.mock import patch

from robot import RobotAdapter, Cancelled


class XYTeachingTests(unittest.TestCase):
    def setUp(self):
        self.arm = RobotAdapter()
        self.arm.connect()
        self.ref = [150,0,180,180,0,0]
        self.offset = [0,0,100]
        self.arm.robot.enabled = True

    def tearDown(self):
        self.arm.disconnect()

    def move(self, dx=2, dy=0):
        return self.arm.move_teaching_xy(self.ref,self.offset,dx,dy)

    def movements(self):
        return [a for a in self.arm.actions if a[0]=='move_coords']

    def test_all_four_xy_directions_hold_height_and_orientation_without_hold_release_or_gripper(self):
        for dx,dy in ((2,0),(-2,0),(0,2),(0,-2)):
            result=self.move(dx,dy)
            self.assertAlmostEqual(result['tcp_actual'][2],80)
            self.assertEqual(result['state']['coords'][3:],[180,0,0])
            self.assertFalse(result['physical_alignment_verified'])
        self.assertEqual(len(self.movements()),4)
        for actual,expected in zip(self.arm.robot.c,self.ref):
            self.assertAlmostEqual(actual,expected,places=9)
        self.assertTrue(all(a[2:]==(1,1) for a in self.movements()))
        self.assertFalse(any(a[0] in ('hold','release','gripper') for a in self.arm.actions))

    def test_stop_latch_and_torque_off_cannot_start_movement(self):
        self.arm.stop()
        with self.assertRaises(Cancelled): self.move()
        self.arm.reset_stop(); self.arm.robot.enabled=False
        with self.assertRaisesRegex(RuntimeError,'토크 OFF'): self.move()
        self.assertEqual(self.movements(),[])

    def test_raised_pose_and_temperature_fault_do_not_move(self):
        self.arm.robot.c[2]+=20
        with self.assertRaisesRegex(ValueError,'기준과 차이'): self.move()
        self.arm.reset_stop(); self.arm.robot.c=self.ref[:]
        with patch.object(self.arm.robot,'get_servo_temps',return_value=[60,30,30,30,30,30]):
            with self.assertRaises(RuntimeError): self.move()
        self.assertEqual(self.movements(),[])

    def test_ik_failure_or_stop_during_preflight_does_not_send_target(self):
        with patch.object(self.arm,'preflight',side_effect=ValueError('IK path rejected')):
            with self.assertRaisesRegex(ValueError,'IK path'): self.move()
        self.arm.reset_stop()
        with patch.object(self.arm,'preflight',side_effect=lambda *args:self.arm.cancel.set()):
            with self.assertRaises(Cancelled): self.move()
        self.assertEqual(self.movements(),[])

    def test_pose_changed_during_preflight_is_rejected(self):
        def drift(*args): self.arm.robot.q[3]+=1
        with patch.object(self.arm,'preflight',side_effect=drift):
            with self.assertRaisesRegex(RuntimeError,'자세가 바뀌'): self.move()
        self.assertEqual(self.movements(),[])

    def test_busy_operation_is_not_queued(self):
        self.arm._operation.acquire()
        try:
            with self.assertRaisesRegex(RuntimeError,'예약하지'): self.move()
        finally: self.arm._operation.release()
        self.assertEqual(self.arm.actions,[])

    def test_no_response_is_not_reported_as_one_mm_success(self):
        with patch.object(self.arm.robot,'send_coords'):
            with self.assertRaisesRegex(RuntimeError,'0.2mm'): self.move(1,0)

    def test_height_error_at_arrival_is_not_accepted(self):
        original=self.arm.robot.send_coords
        def off_height(target,*args,**kwargs):
            original(target,*args,**kwargs); self.arm.robot.c[2]+=1.2
        with patch.object(self.arm.robot,'send_coords',side_effect=off_height):
            with self.assertRaisesRegex(RuntimeError,'도착 오차'): self.move()
        self.assertTrue(self.arm.last_stop['requested'])


if __name__=='__main__': unittest.main()
