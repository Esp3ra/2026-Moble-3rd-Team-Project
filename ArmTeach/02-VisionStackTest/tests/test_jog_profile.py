import unittest
from jog_profile import observed_step


class ObservedProfileTests(unittest.TestCase):
    def test_measured_axes_and_directions(self):
        for axis,negative,positive in ((0,2.5,2.5),(1,1.5,1.5),(2,1.5,1.5),(5,2,1.5)):
            self.assertEqual(observed_step(axis,-1,False,'192.0.2.25'),negative)
            self.assertEqual(observed_step(axis,1,False,'192.0.2.25'),positive)

    def test_wrist_positive_steps_reverified_with_preserved_controller_goals(self):
        for axis,step in ((3,2.),(4,2.5)):
            self.assertEqual(observed_step(axis,-1,False,'192.0.2.25'),step)
            self.assertEqual(observed_step(axis,1,False,'192.0.2.25'),step)

    def test_profile_cannot_silently_apply_to_another_robot(self):
        with self.assertRaises(ValueError):observed_step(0,1,False,'192.0.2.12')
        self.assertEqual(observed_step(0,1,True,'192.0.2.12'),1)
