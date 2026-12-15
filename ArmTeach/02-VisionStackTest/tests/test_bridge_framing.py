from pathlib import Path
import sys
import unittest
from unittest.mock import Mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'pi-recovery'))
from bridge_framing import Frames,read_reply


class BridgeTests(unittest.TestCase):
    def test_joint_one_calibration_success_ack_matches_request(self):
        command=bytes.fromhex('fe fe 03 54 01 fa')
        port=Mock();port.read.side_effect=[bytes([v]) for v in command]
        log=Mock()
        self.assertEqual(read_reply(port,command,log,accept_identical=True),command)
        log.warning.assert_not_called()
        port.write.assert_not_called()

    def test_serial_servo_packets_are_skipped_whole_even_with_api_header_inside(self):
        payload=bytes.fromhex('01 06 00 fe fe 01 02')
        packet=b'\xff\xff'+payload+bytes([255-(sum(payload)&255)])
        reply=bytes.fromhex('fefe033a01fa')
        log=Mock(); parser=Frames(serial_logger=log); output=[]
        for byte in packet+reply:
            output.extend(parser.feed(bytes([byte])))
        self.assertEqual(output,[reply])
        log.warning.assert_not_called()
        log.debug.assert_called_once()
        with self.assertRaises(ValueError): Frames().feed(packet)

    def test_split_and_coalesced_tcp_requests(self):
        a=bytes.fromhex('fe fe 06 21 03 ff 8b 01 fa')
        b=bytes.fromhex('fe fe 02 20 fa')
        p=Frames()
        self.assertEqual(p.feed(a[:2]),[])
        self.assertEqual(p.feed(a[2:]+b[:4]),[a])
        self.assertEqual(p.feed(b[4:]),[b])

    def test_stop_discards_actual_observed_wrong_led_ack_and_reads_stop(self):
        cmd=bytes.fromhex('fe fe 02 29 fa')
        wrong=bytes.fromhex('fe fe 03 6a 01 fa')
        right=bytes.fromhex('fe fe 03 29 01 fa')
        port=Mock(); port.read.side_effect=[bytes([v]) for v in cmd+wrong+right]
        log=Mock()
        self.assertEqual(read_reply(port,cmd,log),right)
        self.assertEqual(log.warning.call_count,2)
        port.write.assert_not_called()

    def test_no_matching_reply_fails_without_resend(self):
        port=Mock(); port.read.return_value=b''
        with self.assertRaises(TimeoutError):
            read_reply(port,bytes.fromhex('fe fe 02 29 fa'),Mock(),timeout=.001)
        port.write.assert_not_called()

    def test_serial_noise_is_logged_and_resynchronized_without_retry(self):
        cmd=bytes.fromhex('fefe0220fa')
        reply=bytes.fromhex('fefe0e20')+bytes(12)+b'\xfa'
        port=Mock(); port.read.side_effect=[bytes([v]) for v in b'\x00\xff\xfe\x00'+reply]
        log=Mock()
        self.assertEqual(read_reply(port,cmd,log),reply)
        self.assertEqual(log.warning.call_count,4)
        port.write.assert_not_called()

    def test_bad_frame_rejected_and_footer_inside_payload_allowed(self):
        for data in (b'abc',bytes.fromhex('fefe0120fa'),bytes.fromhex('fefe032000ff')):
            with self.assertRaises(ValueError):Frames().feed(data)
        frame=bytes.fromhex('fefe0420fa00fa')
        self.assertEqual(Frames().feed(frame),[frame])

    def test_large_firmware_diagnostic_does_not_log_each_byte_or_lose_reply(self):
        command=bytes.fromhex('fefe0265fa');reply=bytes.fromhex('fefe036558fa')
        diagnostic=b'DEBUG motor values: '+b'0 '*900+b'\n'
        chunks=[diagnostic[:1000],diagnostic[1000:]+reply]
        port=Mock();port.in_waiting=1024;port.read.side_effect=chunks
        logger=Mock()
        self.assertEqual(read_reply(port,command,logger),reply)
        self.assertEqual(logger.warning.call_count,5) # Four examples + total.
        self.assertEqual(port.read.call_count,2)
