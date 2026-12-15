import unittest
from unittest.mock import patch
import threading
from joint_encoder import encoder_target, encoder_angle
from robot import RobotAdapter


class EncoderTests(unittest.TestCase):
    def test_recorded_polarity_and_one_degree_quantization(self):
        for axis, polarity in enumerate((-1,-1,1,-1,-1,-1)):
            for sign in (-1,1):
                target, angle=encoder_target(axis,2048,0.,sign)
                self.assertEqual(target,2048+polarity*sign*11)
                self.assertAlmostEqual(angle,sign*.966796875)

    def test_invalid_and_mismatched_feedback_never_produces_target(self):
        for value in (None, True, -1, 4096, 2048.0):
            with self.assertRaises(ValueError): encoder_angle(0,value)
        with self.assertRaises(RuntimeError): encoder_target(0,2048,1.,1.)
        with self.assertRaises(ValueError): encoder_target(0,0,180.,1.)
