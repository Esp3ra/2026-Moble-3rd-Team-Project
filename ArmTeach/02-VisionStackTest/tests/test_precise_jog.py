import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'pi-recovery'))
from precise_jog import PreciseJog,frame
from framed_socket import FramedMyCobotSocket
from joint_encoder import POLARITY,encoder_angle


class PreciseProtocolTests(unittest.TestCase):
    def server(self):
        server=PreciseJog(Mock(),Mock())
        def read(j,a,n=1):
            return {18:b'\x04',40:b'\x01',33:b'\x00',41:b'\x01',42:(2048).to_bytes(2,'little'),44:bytes(4),56:(2048).to_bytes(2,'little'),66:b'\x00',67:(2048).to_bytes(2,'little'),82:b'\x32',83:b'\x01'}[a]
        server.read=Mock(side_effect=read)
        server.write_goal=Mock()
        return server

    def client(self,server):
        client=object.__new__(FramedMyCobotSocket)
        client.lock=threading.Lock()
        requests=[]
        client._write=lambda request,method:requests.append(request)
        client._read=lambda op,method:server.handle(requests[-1])
        return client,requests

    def test_capability_query_is_read_only(self):
        server=self.server();client,requests=self.client(server)
        self.assertEqual(client.precise_version(),8)
        server.read.assert_not_called();server.write_goal.assert_not_called()
        self.assertEqual(requests,[bytes.fromhex('fe fe 06 fe 50 4a 31 00 fa')])

    def test_torque_indicator_reads_all_six_actual_registers_not_connection_flag(self):
        server=self.server();client,requests=self.client(server)
        client.is_all_servo_enable=Mock(return_value=1)
        for values,expected in [([1]*6,1),([1,1,0,1,1,1],0),([0]*6,0)]:
            requests.clear()
            server.read=Mock(side_effect=[bytes([v]) for v in values])
            self.assertEqual(client.are_servos_held(),expected)
            self.assertEqual([c.args for c in server.read.call_args_list],[(j,40) for j in range(1,7)])
            self.assertEqual(len(requests),1)
            server.write_goal.assert_not_called()
        client.is_all_servo_enable.assert_not_called()
        client._precise=Mock(return_value=bytes([1,1,255,1,1,1]))
        with self.assertRaises(ConnectionError):client.are_servos_held()

    def test_all_twelve_directions_send_only_requested_joint_and_quantized_goal(self):
        for joint in range(1,7):
            for direction in (0,1):
                server=self.server();client,requests=self.client(server)
                targets=[12.]*6 # Unselected values must never go to the bus.
                targets[joint-1]=1.5 if direction else -1.5
                self.assertEqual(client.manual_step(targets,1,joint_id=joint,direction=direction),1)
                target=2048+POLARITY[joint-1]*(17 if direction else -17)
                server.write_goal.assert_called_once_with(joint,target,50,1)
                self.assertEqual(len(requests[0]),13)
                actual=encoder_angle(joint-1,target)
                self.assertGreater(actual*(1 if direction else -1),0)
                self.assertLess(abs(actual-targets[joint-1]),.088)
                client.precise_stop()
                self.assertEqual(server.write_goal.call_args.args,(joint,2048,50,1))
                self.assertIsNone(server.active)

    def test_wrong_direction_large_delta_and_limit_rejected_without_motion(self):
        for target,sign in [(2000,0),(2040,1),(4095,1),(2048,1)]:
            server=self.server()
            response=server.handle(frame(1,bytes([1])+target.to_bytes(2,'big')+bytes([sign])))
            self.assertEqual(response[8],1)
            server.write_goal.assert_not_called()

    def test_torque_off_does_not_auto_enable(self):
        server=self.server();server.read.return_value=b'\x00';server.read.side_effect=None
        response=server.handle(frame(1,b'\x01\x07\xf5\x00'))
        self.assertEqual(response[8],1)
        server.write_goal.assert_not_called()

    def test_new_axis_rejected_until_previous_stop(self):
        server=self.server();client,_=self.client(server)
        client.manual_step([1]*6,1,joint_id=1,direction=1)
        with self.assertRaisesRegex(RuntimeError,'previous joint'):
            client.manual_step([1]*6,1,joint_id=2,direction=1)
        self.assertEqual([c.args[0] for c in server.write_goal.call_args_list],[1,1])

    def test_atomic_word_and_checksum_across_byte_boundary(self):
        # Crossing 0x0800 -> 0x07ff is ONE write, never two transient goals.
        port=Mock();ack=bytes.fromhex('ff ff 04 02 00 f9')
        port.read.side_effect=[bytes([v]) for v in ack]
        server=PreciseJog(port,Mock());server.write_goal(4,2047,1,1)
        packet=port.write.call_args.args[0]
        self.assertEqual(packet[2:-1],bytes.fromhex('04 0a 03 29 01 ff 07 00 00 01 00'))
        self.assertEqual(sum(packet[2:])&255,255)
        port.write.assert_called_once()

    def test_lost_motion_ack_is_not_retried_and_stop_attempts_same_joint(self):
        server=self.server()
        server.write_goal.side_effect=[TimeoutError('ACK lost'),None]
        reply=server.handle(frame(1,b'\x02\x07\xf5\x00'))
        self.assertEqual(reply[8],1)
        self.assertEqual([c.args for c in server.write_goal.call_args_list],[(2,2037,50,1),(2,2048,50,1)])

    def test_loaded_joint_increment_and_cancel_preserve_holding_error(self):
        # Real J4 failure: actual 2062, previous goal 2048. Feedback-as-goal
        # cancelled the holding effort, then the joint sagged another degree.
        for sign in (-1,1):
            server=self.server();base_read=server.read.side_effect
            position=[2062]
            server.read.side_effect=lambda j,a,n=1: position[0].to_bytes(2,'little') if a==56 else base_read(j,a,n)
            request=2062+11*sign
            reply=server.handle(frame(1,bytes([4])+request.to_bytes(2,'big')+bytes([int(sign>0)])))
            self.assertEqual(reply[8],0)
            server.write_goal.assert_called_once_with(4,2048+11*sign,50,1)
            position[0]+=5*sign
            server.stop()
            self.assertEqual(server.write_goal.call_args.args,(4,2048+5*sign,50,1))
            self.assertEqual([c.args[0] for c in server.write_goal.call_args_list],[4,4])

    def test_large_holding_error_and_moving_servo_reject_without_write(self):
        for address,value in [(42,(2100).to_bytes(2,'little')),(66,b'\x01')]:
            server=self.server();read=server.read.side_effect
            server.read.side_effect=lambda j,a,n=1: value if a==address else read(j,a,n)
            response=server.handle(frame(1,b'\x01\x07\xf5\x00'))
            self.assertEqual(response[8],1)
            server.write_goal.assert_not_called()

    def test_native_stop_sentinel_preserves_internal_hold_not_actual_position(self):
        # Observed: native STOP leaves J2 at 6.15 degrees but writes goal 2048,
        # acc/time/speed 0. It must not block forever or move toward zero.
        for joint in range(1,7):
            for sign in (-1,1):
                with self.subTest(joint=joint,sign=sign):
                    server=self.server();read=server.read.side_effect;start=2118
                    def stopped(j,a,n=1):
                        if a==41:return b'\x00'
                        if a==56:return start.to_bytes(2,'little')
                        if a==67:return (start-13).to_bytes(2,'little')
                        return read(j,a,n)
                    server.read.side_effect=stopped
                    target=start+17*sign
                    reply=server.handle(frame(1,bytes([joint])+target.to_bytes(2,'big')+bytes([int(sign>0)])))
                    self.assertEqual(reply[8],0)
                    server.write_goal.assert_called_once_with(joint,target-13,50,1)
                    server.stop()
                    self.assertEqual(server.write_goal.call_args.args,(joint,start-13,50,1))
                    self.assertEqual([call.args[0] for call in server.write_goal.call_args_list],[joint,joint])

    def test_large_non_sentinel_holding_error_is_not_silently_rebased(self):
        for acc,time_speed in [(b'\x01',bytes(4)),(b'\x00',b'\x00\x00\x06\x00')]:
            server=self.server();read=server.read.side_effect
            def values(j,a,n=1):
                if a==41:return acc
                if a==44:return time_speed
                if a==56:return (2118).to_bytes(2,'little')
                return read(j,a,n)
            server.read.side_effect=values
            reply=server.handle(frame(1,b'\x02\x08\x57\x00'))
            self.assertEqual(reply[8],1)
            server.write_goal.assert_not_called()

    def test_completed_goal_survives_disconnect_without_a_stop_write(self):
        server=self.server();client,_=self.client(server)
        client.manual_step([1]*6,1,joint_id=1,direction=1)
        self.assertEqual(client.precise_finish(),1)
        server.stop() # socket close/finally
        server.write_goal.assert_called_once()

    def test_mismatched_extension_reply_not_accepted(self):
        server=self.server();client,_=self.client(server)
        client._read=lambda *a:frame(3,b'\x00\x01')
        with self.assertRaises(ConnectionError):client.precise_version()

    def test_servo_error_reply_is_not_acknowledged(self):
        port=Mock();port.read.side_effect=[bytes([v]) for v in bytes.fromhex('ff ff 02 02 08 f3')]
        server=PreciseJog(port,Mock())
        with self.assertRaisesRegex(RuntimeError,'reports error'):server.write_goal(2,2050,1,1)
        port.write.assert_called_once()

if __name__=='__main__':unittest.main()
