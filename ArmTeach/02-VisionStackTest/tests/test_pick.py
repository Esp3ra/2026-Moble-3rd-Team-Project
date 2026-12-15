"""Source tracking and one-shot pickup, using no physical devices."""
from pathlib import Path
import sys
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
import numpy as np
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from robot import StackRecipe,RobotAdapter,corrected_pick,plan_pick,run_plan
from runtime import PickGuard


def recipe():
    return StackRecipe(pick=[170,20,90,180,0,0],place=[210,0,100,180,0,0],
        home=[0]*6,reference=[160,20,0],layer_height=10,layers=3,lift_mm=30,
        workspace=[50,250,-100,100,50,250],speed=25)


class PickTests(unittest.TestCase):
    def setUp(self):
        self.frame={'source':'demo','shape':(800,600),'frame':np.zeros((2,2,3),np.uint8),
                    'timestamp':time.monotonic(),'capture_ok':True,'pose':(160,20,0)}
        self.monitor=Mock()
        self.worker=SimpleNamespace(snapshot=lambda:self.frame,monitor=self.monitor)
        self.guard=PickGuard(self.worker,[160,20,0],'demo',(800,600))

    def test_corrects_source_not_destination(self):
        c=corrected_pick(recipe(),[180,10,90])
        self.assertEqual(c,[180,20,90,180,0,90])

    def test_pick_has_no_home_release_or_place(self):
        steps=plan_pick(recipe(),[170,10,0])
        self.assertEqual(len(steps),5)
        self.assertEqual(steps[-1].phase,'carry')
        self.assertTrue(all(s.kind!='move_angles' for s in steps))
        self.assertEqual(steps[2].value[:3],[180,10,90])
        self.assertEqual(steps[-1].value[:3],[180,10,120])
        arm=RobotAdapter();arm.connect()
        try:
            run_plan(arm,steps)
            self.assertEqual(arm.robot.g,recipe().close_value)
            self.assertFalse(any(a[0]=='release' for a in arm.actions))
        finally:arm.disconnect()

    def test_source_loss_before_close_blocks(self):
        self.monitor.guard.side_effect=RuntimeError('target lost')
        with self.assertRaisesRegex(RuntimeError,'target lost'):self.guard.begin_close()
        self.assertFalse(self.guard.committed)

    def test_held_object_can_leave_tracking_plane(self):
        self.guard.begin_close()
        self.monitor.guard.side_effect=RuntimeError('object lifted')
        self.frame['pose']=None
        self.guard()
        with self.assertRaises(RuntimeError):self.guard.begin_close()

    def test_camera_loss_still_blocks_after_close(self):
        self.guard.begin_close()
        self.frame['capture_ok']=False
        with self.assertRaises(RuntimeError):self.guard()

    def test_stale_or_changed_frame_still_blocks_after_close(self):
        self.guard.begin_close()
        self.frame['timestamp']=time.monotonic()-2
        with self.assertRaises(RuntimeError):self.guard()
        self.frame['timestamp']=time.monotonic()
        self.frame['shape']=(640,480)
        with self.assertRaises(RuntimeError):self.guard()

    def test_move_before_close_cancels_without_closing(self):
        arm=RobotAdapter();arm.connect()
        steps=plan_pick(recipe(),[160,20,0])
        def before(i,step):
            if step.phase=='grasp_commit':
                self.monitor.guard.side_effect=RuntimeError('target moved')
                self.guard.begin_close()
        try:
            with self.assertRaisesRegex(RuntimeError,'target moved'):
                run_plan(arm,steps,self.guard,before)
            self.assertFalse(any(a[0]=='gripper' and a[1]==recipe().close_value for a in arm.actions))
        finally:arm.disconnect()

    def test_pick_outside_envelope_rejected(self):
        with self.assertRaises(ValueError):plan_pick(recipe(),[249,20,0])


if __name__=='__main__':unittest.main()
