"""Exercise the real-mode branch against a deterministic device double."""
import unittest
from unittest.mock import Mock,patch
from robot import RobotAdapter,Cancelled


class DirectXYTests(unittest.TestCase):
    def setUp(self):
        self.arm=RobotAdapter();self.arm.connect();self.arm.simulate=False
        self.r=self.arm.robot;self.r.enabled=True
        self.r.connected=True
        self.ref=self.r.c[:];self.offset=[0,0,100]
        self.r.coordinated_version=Mock(return_value=1)
        self.r.solve_inv_kinematics=Mock(side_effect=lambda c,q:[(c[0]-150)/2,c[1]/2,0,0,0,0])
        self.r.angles_to_coords=Mock(side_effect=lambda q:[150+q[0]*2,q[1]*2,180,180,0,0])
        self.r.coordinated_begin=Mock(side_effect=self.begin)
        self.r.coordinated_advance=Mock(side_effect=self.advance)
        self.r.coordinated_finish=Mock(return_value=1)
        self.r.send_coords=Mock(side_effect=AssertionError('Native coordinate move forbidden'))
        self.r.send_angles=Mock(side_effect=AssertionError('Native all-angle move forbidden'))

    def tearDown(self):self.arm.disconnect()

    def begin(self,start,target):self.target=target;return {'test_double':True}

    def advance(self):
        self.r.q=self.target[:];self.r.c=self.r.angles_to_coords(self.r.q)
        return {'goal_sent':True}

    def move(self):return self.arm.move_teaching_xy(self.ref,self.offset,2,0)

    def test_real_branch_uses_coordinated_goals_and_records_actual_feedback(self):
        result=self.move()
        self.assertAlmostEqual(result['tcp_actual'][0],152)
        self.r.coordinated_begin.assert_called_once()
        self.r.coordinated_finish.assert_called_once()
        self.r.send_coords.assert_not_called();self.r.send_angles.assert_not_called()
        self.assertTrue(self.arm.last_xy_trace['completed'])
        self.assertEqual(len(self.arm.last_xy_trace['samples']),2)

    def test_missing_capability_has_no_native_fallback(self):
        self.r.coordinated_version.side_effect=RuntimeError('old server')
        with self.assertRaisesRegex(RuntimeError,'old server'):self.move()
        self.r.coordinated_begin.assert_not_called();self.r.send_coords.assert_not_called()

    def test_sag_and_uncommanded_joint_motion_stop_before_success(self):
        for mode in ('height','other_joint'):
            with self.subTest(mode=mode):
                self.arm.reset_stop();self.r.q=[0]*6;self.r.c=self.ref[:]
                def bad():
                    result=self.advance()
                    if mode=='height':self.r.c[2]-=2
                    else:self.r.q[4]=1
                    return result
                self.r.coordinated_advance.side_effect=bad
                with self.assertRaises(RuntimeError):self.move()
                self.r.coordinated_finish.assert_not_called()
                self.assertFalse(self.arm.last_xy_trace['completed'])
                self.assertTrue(self.arm.last_stop['arm_acknowledged'])

    def test_stop_during_group_iteration_does_not_finish_or_restart(self):
        def stop():self.arm.cancel.set();return {'goal_sent':False}
        self.r.coordinated_advance.side_effect=stop
        with self.assertRaises(Cancelled):self.move()
        self.r.coordinated_finish.assert_not_called()
        self.assertEqual(self.r.coordinated_advance.call_count,1)

    def test_server_failure_between_samples_refreshes_post_stop_pose(self):
        def failure():
            self.r.q[0]=.2;self.r.c[0]=150.4
            raise RuntimeError('server interval')
        self.r.coordinated_advance.side_effect=failure
        with self.assertRaisesRegex(RuntimeError,'server interval'):self.move()
        self.assertEqual(self.arm.last_xy_trace['last_state']['angles'][0],.2)
        self.assertEqual(self.arm.last_xy_trace['post_stop_state']['coords'][0],150.4)

    def test_large_joint_solution_or_curved_height_path_block_before_begin(self):
        self.r.solve_inv_kinematics.return_value=[4,0,0,0,0,0]
        self.r.solve_inv_kinematics.side_effect=None
        with patch.object(self.arm,'preflight'),self.assertRaisesRegex(ValueError,'3°'):
            self.move()
        self.arm.reset_stop()
        self.r.solve_inv_kinematics.return_value=[1,0,0,0,0,0]
        original=self.r.angles_to_coords.side_effect
        def hump(q):
            c=original(q)
            if .3<q[0]<.7:c[2]+=2
            return c
        self.r.angles_to_coords.side_effect=hump
        with self.assertRaisesRegex(ValueError,'관절 경로'):self.move()
        self.r.coordinated_begin.assert_not_called()


if __name__=='__main__':unittest.main()
