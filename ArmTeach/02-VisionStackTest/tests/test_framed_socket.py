from pathlib import Path
import sys
import socket
import threading
import time
import unittest
from unittest.mock import Mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from framed_socket import FramedMyCobotSocket


class StreamTests(unittest.TestCase):
    def client(self,chunks):
        r=object.__new__(FramedMyCobotSocket)
        r.sock=Mock(); r.sock.recv.side_effect=chunks
        r._rx=bytearray(); r.reply_timeout=.05; r.discarded_replies=0
        r.connection_error=None
        return r

    def test_fragmented_and_coalesced_frames_skip_old_ack(self):
        ack=bytes.fromhex('fefe033001fa')
        result=bytes.fromhex('fefe032b00fa')
        r=self.client([ack[:1],ack[1:]+result[:3],result[3:]])
        self.assertEqual(r._read(0x2b),result)
        self.assertEqual(r.discarded_replies,1)

    def test_timeout_closes_socket_and_never_retries_write(self):
        r=self.client([socket.timeout('slow')])
        r._write=Mock(); r._flatten=lambda x:x
        with self.assertRaisesRegex(ConnectionError,'응답 시간 초과') as failure:
            r._res([254,254,5,33,4,0,5,1,250],True,0x21)
        self.assertIsInstance(failure.exception.__cause__,TimeoutError)
        r._write.assert_called_once()
        r.sock.close.assert_called_once()

    def test_closed_socket_keeps_first_failure_and_does_not_read_or_write(self):
        r=self.client([socket.timeout('slow')])
        with self.assertRaises(ConnectionError): r._read(0x20)
        r.sock.fileno.return_value=-1
        calls=r.sock.recv.call_count
        for command in (lambda:r.get_angles(),lambda:r._read(0x20)):
            with self.assertRaisesRegex(ConnectionError,'응답 시간 초과.*장치 연결'): command()
        self.assertEqual(r.sock.recv.call_count,calls)
        r.sock.sendall.assert_not_called()

    def test_malformed_and_disconnect_fail_closed(self):
        for packet in (b'',bytes.fromhex('fefe012bfa'),bytes.fromhex('fefe032b00ff')):
            r=self.client([packet])
            with self.assertRaises(ConnectionError): r._read(0x2b)
            r.sock.close.assert_called_once()

    def test_fragment_with_embedded_footer_uses_length(self):
        packet=bytes.fromhex('fefe0420fa00fa')
        r=self.client([packet[:5],packet[5:]])
        self.assertEqual(r._read(0x20),packet)

    def test_loopback_sdk_consumes_motion_ack_before_next_query(self):
        # Local TCP peer only; no physical device or camera.
        listener=socket.socket(); listener.bind(('127.0.0.1',0)); listener.listen(1)
        self.addCleanup(listener.close)
        packets=[]; failures=[]
        def server():
            try:
                conn,_=listener.accept()
                with conn:
                    conn.settimeout(3)
                    for reply in (bytes.fromhex('fefe032201fa'),bytes.fromhex('fefe032b00fa')):
                        packet=b''
                        while len(packet)<3: packet+=conn.recv(3-len(packet))
                        total=packet[2]+3
                        while len(packet)<total: packet+=conn.recv(total-len(packet))
                        packets.append(packet)
                        conn.sendall(reply[:2]); conn.sendall(reply[2:])
            except Exception as exc: failures.append(exc)
        worker=threading.Thread(target=server,daemon=True); worker.start()
        robot=FramedMyCobotSocket('127.0.0.1',listener.getsockname()[1])
        try:
            self.assertEqual(robot.send_angles([1.,-2.,3.,4.5,-5.,6.],1,_async=True),1)
            self.assertEqual(robot.is_moving(),0)
        finally: robot.sock.close()
        worker.join(3)
        self.assertFalse(worker.is_alive()); self.assertEqual(failures,[])
        self.assertEqual([p[3] for p in packets],[0x22,0x2b])
        import struct
        self.assertEqual(packets[0],b'\xfe\xfe\x0f\x22'+struct.pack('>6h',100,-200,300,450,-500,600)+b'\x01\xfa')

    def test_loopback_encoder_ack_and_exact_joint_payload(self):
        # Local TCP peer only; no physical device or camera.
        listener=socket.socket(); listener.bind(('127.0.0.1',0)); listener.listen(1)
        self.addCleanup(listener.close)
        packets=[]; failures=[]
        def server():
            try:
                conn,_=listener.accept()
                with conn:
                    conn.settimeout(3)
                    for reply in (bytes.fromhex('fefe033a01fa'),bytes.fromhex('fefe032b00fa')):
                        packet=b''
                        while len(packet)<3: packet+=conn.recv(3-len(packet))
                        total=packet[2]+3
                        while len(packet)<total: packet+=conn.recv(total-len(packet))
                        packets.append(packet)
                        conn.sendall(reply[:2]); conn.sendall(reply[2:])
            except Exception as exc: failures.append(exc)
        worker=threading.Thread(target=server,daemon=True); worker.start()
        robot=FramedMyCobotSocket('127.0.0.1',listener.getsockname()[1])
        try:
            self.assertEqual(robot.set_encoder(3,2059,1),1)
            self.assertEqual(robot.is_moving(),0)
        finally: robot.sock.close()
        worker.join(3)
        self.assertFalse(worker.is_alive()); self.assertEqual(failures,[])
        self.assertEqual([p[3] for p in packets],[0x3a,0x2b])
        import struct
        self.assertEqual(packets[0],bytes.fromhex('fefe063a03080b01fa'))

    def test_300ms_tcp_reply_keeps_socket_open_for_next_query(self):
        listener=socket.socket(); listener.bind(('127.0.0.1',0)); listener.listen(1)
        self.addCleanup(listener.close)
        failures=[]; received=[]
        def server():
            try:
                conn,_=listener.accept()
                with conn:
                    conn.settimeout(3)
                    for reply in (bytes.fromhex('fefe0e20')+b'\x00'*12+b'\xfa',bytes.fromhex('fefe032b00fa')):
                        packet=b''
                        while len(packet)<5: packet+=conn.recv(5-len(packet))
                        received.append(packet[3])
                        time.sleep(.3)
                        conn.sendall(reply)
            except Exception as exc: failures.append(exc)
        worker=threading.Thread(target=server,daemon=True); worker.start()
        robot=FramedMyCobotSocket('127.0.0.1',listener.getsockname()[1])
        try:
            self.assertEqual(robot.get_angles(),[0.]*6)
            self.assertTrue(robot.connected)
            self.assertEqual(robot.is_moving(),0)
            self.assertTrue(robot.connected)
        finally: robot.close()
        worker.join(3)
        self.assertEqual(failures,[]); self.assertEqual(received,[0x20,0x2b])

if __name__=='__main__': unittest.main()
