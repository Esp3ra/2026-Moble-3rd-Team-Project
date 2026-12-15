import math
import unittest

import numpy as np
from pymycobot.tool_coords import CvtEulerAngleToRotationMatrix

from tool_geometry import normalize_taught_pose, tool_point, fixed_height_xy_target


class ToolGeometryTests(unittest.TestCase):
    def test_xy_step_preserves_reference_tcp_height_and_rotation_for_tilted_tool(self):
        reference = [-244.2,-107.5,168.1,-174.64,.82,69.87]
        offset = np.array([3.,-2.,100.])
        current = reference[:]
        current[0] += 5; current[2] += .8; current[3] += .5
        actual = np.array(current[:3]) + CvtEulerAngleToRotationMatrix(np.radians(current[3:])) @ offset
        base = np.array(reference[:3]) + CvtEulerAngleToRotationMatrix(np.radians(reference[3:])) @ offset
        target = fixed_height_xy_target(reference,current,offset,0,-2)
        expected = [actual[0],actual[1]-2,base[2]]
        np.testing.assert_allclose(tool_point(target,offset),expected,atol=1e-10)
        self.assertEqual(target[3:],reference[3:])

    def test_xy_button_cannot_become_unexpected_descent_or_rotation(self):
        reference = [100,20,150,180,0,0]
        for current in ([100,20,170,180,0,0], [100,20,150,180,0,10]):
            with self.assertRaisesRegex(ValueError,'기준과 차이'):
                fixed_height_xy_target(reference,current,[0,0,100],2,0)
        wrapped = [100,20,150,-180,0,0]
        np.testing.assert_allclose(fixed_height_xy_target(reference,wrapped,[0,0,100],2,0)[:3],[102,20,150],atol=1e-10)
        for delta in ((0,0),(1,1),(6,0),(float('nan'),0)):
            with self.assertRaises(ValueError):
                fixed_height_xy_target(reference,reference,[0,0,100],*delta)

    def test_downward_gripper_uses_positive_local_z(self):
        np.testing.assert_allclose(
            tool_point([100, 20, 150, 180, 0, 0], [0, 0, 100]),
            [100, 20, 50], atol=1e-10)

    def test_each_axis_rotation_and_lateral_offsets(self):
        for pose, expected in [
            ([0, 0, 0, 90, 0, 0], [10, -30, 20]),
            ([0, 0, 0, 0, 90, 0], [30, 20, -10]),
            ([0, 0, 0, 0, 0, 90], [-20, 10, 30]),
        ]:
            np.testing.assert_allclose(tool_point(pose, [10, 20, 30]), expected, atol=1e-10)

    def test_equivalent_pose_preserves_actual_grip_point(self):
        reference = [100, 20, 150, 180, 0, 0]
        offset = np.array([2, -3, 100.])
        target_point = np.array([110., -40., 50.])
        for orientation in ([170, 12, 55], [-178, 4.5, 58], [45, -60, 179], [0, 90, 30]):
            matrix = CvtEulerAngleToRotationMatrix(np.radians(orientation))
            taught = list(target_point-matrix@offset) + orientation
            normalized = normalize_taught_pose(reference, taught, offset)
            np.testing.assert_allclose(tool_point(normalized, offset), target_point, atol=1e-10)
            self.assertEqual(normalized[3:], reference[3:])

    def test_same_orientation_does_not_change_measured_position(self):
        reference = [-202.5, -117.1, 168.1, -178.49, .59, 46.93]
        taught = [-150, -170, 170] + reference[3:]
        np.testing.assert_allclose(normalize_taught_pose(reference, taught, [0, 0, 100]), taught)

    def test_first_and_second_saved_pose_matches_sdk_rotation(self):
        reference = [-202.5, -117.1, 168.1, -178.49, .59, 46.93]
        taught = [-198.3, -187.8, 167.4, -178.34, 4.45, 58.01]
        offset = np.array([0, 0, 100.])
        expected = np.array(taught[:3]) + (
            CvtEulerAngleToRotationMatrix(np.radians(taught[3:]))
            - CvtEulerAngleToRotationMatrix(np.radians(reference[3:]))) @ offset
        actual = normalize_taught_pose(reference, taught, offset)
        np.testing.assert_allclose(actual[:3], expected, atol=1e-10)
        self.assertGreater(math.dist(actual[:2], taught[:2]), 5.)
        self.assertLess(abs(actual[2]-reference[2]), 1.)

    def test_invalid_units_nan_and_incomplete_pose_rejected(self):
        pose = [0, 0, 100, 180, 0, 0]
        for bad in ([0, 0, 1000], [0, 0, math.nan], [0, 0, math.inf], [False, 0, 100], [0, 100]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                tool_point(pose, bad)
        for bad in ([0]*5, [0, 0, 0, True, 0, 0], [0, 0, math.nan, 0, 0, 0]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                normalize_taught_pose(pose, bad, [0, 0, 100])


if __name__ == '__main__':
    unittest.main()
