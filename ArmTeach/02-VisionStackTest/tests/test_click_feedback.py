"""Recorded click endpoint regressions; no physical dynamics simulation."""
import unittest
import test_precise_jog as protocol_tests
from precise_jog import frame
from fine_jog import click_arrived
from joint_encoder import POLARITY,encoder_angle


class ClickArrivalTests(unittest.TestCase):
    def test_decimal_feedback_uses_same_quantized_endpoint_as_pi(self):
        self.assertTrue(click_arrived(1,6.41,6.62))
        self.assertFalse(click_arrived(1,6.32,6.62))
        for axis in range(6):
            target=round(2048+POLARITY[axis]*6.62/(360/4096))
            for error in range(-4,5):
                measured=round(encoder_angle(axis,target+error),2)
                self.assertEqual(click_arrived(axis,measured,6.62),abs(error)<=2)

    def test_failed_trim_extension_is_not_available_in_deployed_controller(self):
        server=protocol_tests.PreciseProtocolTests().server()
        client,_=protocol_tests.PreciseProtocolTests().client(server)
        client.manual_step([1]*6,1,joint_id=2,direction=1)
        response=server.handle(frame(11))
        self.assertEqual(response[8],1)
        self.assertEqual([c.args for c in server.write_goal.call_args_list],
                         [(2,2037,50,1),(2,2048,50,1)])
        self.assertIsNone(server.active)


if __name__=='__main__':unittest.main()
