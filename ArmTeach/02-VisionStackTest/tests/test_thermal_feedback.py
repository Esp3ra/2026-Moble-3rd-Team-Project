"""Archived servo traffic and a simulated serial line. No hardware connection."""
from datetime import datetime
import importlib.util
import json
import logging
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'pi-recovery'))
from bridge_framing import Frames, read_reply
from framed_socket import FramedMyCobotSocket
from precise_jog import PreciseJog, frame as precise_frame
from robot import RobotAdapter
from temperature_check import TemperatureReader, assess_temperature, collect
from thermal_feedback import (ARM_STOP, COOL_SECONDS, GRIPPER_STOP, LIMITS, MAX_SAMPLE_GAP,
                              STATUS_QUERY, TRIP_SECONDS, TemperatureFeedback, WatchedSerial)

RECORD = ROOT / 'test-artifacts/resume-20261119-open-gripper/j2-single-positive-01.json'
BUS_LOG = ROOT / 'test-artifacts/resume-20261116-camera-moved/pi-j3-150-event.log'
# Same SYNC_READ header as the complete recorded 1..7 servo poll in BUS_LOG.
SYNC = bytes.fromhex('ff ff fe 0b 82 38 0f 01 02 03 04 05 06 07 11')
READ_ANGLES = bytes.fromhex('fe fe 02 20 fa')
CLOSE_GRIPPER = bytes.fromhex('fe fe 04 67 19 19 fa')
MOVE = bytes.fromhex('fe fe 06 21 02 00 69 01 fa')
LOG = logging.getLogger('offline-thermal-test')
LOG.addHandler(logging.NullHandler())
LOG.propagate = False


def historic_events():
    with RECORD.open(encoding='utf-8-sig') as source:
        return json.load(source)['archived_temperature_evidence']['j3_packet_details']['over_threshold_events_and_neighbors']


def wire(joint, operation, data=b''):
    body = bytes([joint,len(data)+2,operation]) + bytes(data)
    return b'\xff\xff' + body + bytes([255 - sum(body) % 256])


def raw_sample(joint, temperature, status=0):
    values = bytearray(15)
    values[7] = temperature
    values[9] = status
    return wire(joint, 0, values)


def native(op, payload=b''):
    return b'\xfe\xfe' + bytes([len(payload)+2, op]) + payload + b'\xfa'


class SerialLine:
    def __init__(self):
        self.buffer = bytearray()
        self.sent = []
        self.inject = {}

    @property
    def in_waiting(self):
        return len(self.buffer)

    def read(self, size):
        chunk = bytes(self.buffer[:size])
        del self.buffer[:size]
        return chunk

    def flush(self):
        pass

    def write(self, data):
        packet = bytes(data)
        self.sent.append(packet)
        self.buffer.extend(self.inject.pop(packet, b''))
        if packet.startswith(b'\xfe\xfe'):
            replies = {0x07:bytes(2), 0x20:bytes(12), 0x23:bytes(12), 0x2b:b'\x00',
                       0x65:b'\x50', 0x69:b'\x00', 0x86:b'\x00', 0x8a:b'\x00',
                       0xe4:bytes(6), 0xe5:bytes([35]*6)}
            self.buffer.extend(native(packet[3], replies.get(packet[3], b'\x01')))
        else:
            joint, operation = packet[2], packet[4]
            result = b''
            if operation == 2:
                address, size = packet[5:7]
                registers = {18:4, 33:0, 40:1, 41:1, 42:2745, 56:2757, 63:35, 66:0, 67:2745, 82:50, 83:1}
                result = registers[address].to_bytes(size, 'little')
            self.buffer.extend(wire(joint, 0, result))
        return len(packet)


def make_bridge(database=None):
    vendor = types.ModuleType('Server_280')
    vendor.MycobotServer, vendor.GPIO, vendor.get_logger = object, Mock(), Mock()
    spec = importlib.util.spec_from_file_location('offline_thermal_bridge', ROOT / 'pi-recovery/safe_bridge.py')
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {'Server_280':vendor}):
        spec.loader.exec_module(module)
    bridge = module.SafeMycobotServer.__new__(module.SafeMycobotServer)
    bridge.logger = LOG
    bridge.feedback = TemperatureFeedback(LOG, database)
    bridge.mc = WatchedSerial(SerialLine(), bridge.feedback)
    bridge.precise = PreciseJog(bridge.mc, LOG, lambda:bridge.mc.guard_request(False), bridge.mc.check)
    bridge.native_stops = set()
    bridge.thermal_stop_attempted = False
    bridge.report_thermal = False
    bridge.write = bridge.mc.write
    return bridge


class ConnectedClient:
    """Pass SDK writes to production dispatch and fragment replies over a local socket."""
    def __init__(self, bridge):
        self.bridge = bridge
        self.sock, self.peer = socket.socketpair()
        self.client = object.__new__(FramedMyCobotSocket)
        self.client.sock = self.sock
        self.client._rx = bytearray()
        self.client.lock = threading.Lock()
        self.client.reply_timeout = .5
        self.client.raw_thermal_fault = None
        self.client.raw_thermal_supported = False
        self.client.discarded_replies = 0
        self.client.connection_error = None
        self.client._write = lambda frame, method:bridge.respond(self, bytes(frame))

    def sendall(self, data):
        self.peer.sendall(data[:3])
        self.peer.sendall(data[3:])

    def query(self, request):
        self.bridge.respond(self, request)
        return self.client._read(request[3])

    def close(self):
        self.peer.close()
        self.sock.close()


class TemperatureTests(unittest.TestCase):
    def prime_high(self, bridge, joint, value, source='wire'):
        """The next independent high sample will reach the two-second boundary."""
        clock = bridge.feedback.clock = Mock(return_value=0.)
        for t in (0., .5, 1., 1.5):
            clock.return_value = t
            if source == 'wire':
                bridge.mc._observe(SYNC + raw_sample(joint, value))
            else:
                values = [35]*6
                values[joint-1] = value
                bridge.mc._observe(native(0xe5, bytes(values)))
        clock.return_value = TRIP_SECONDS
        self.assertIsNone(bridge.feedback.fault)
        return clock

    @unittest.skipUnless(RECORD.is_file(), 'Local-only field recording not supplied')
    def test_archived_short_peaks_do_not_stop_at_any_packet_split(self):
        events = historic_events()
        self.assertEqual([event['peak']['payload'][7] for event in events], [150,97,61])
        for event in events:
            parts = [SYNC + bytes.fromhex(event[stage]['hex']) for stage in ('before','peak','after')]
            trace = b''.join(parts)
            for split in range(len(trace)+1):
                feedback = TemperatureFeedback(LOG)
                observed = WatchedSerial(SerialLine(), feedback)
                observed._observe(trace[:split])
                observed._observe(trace[split:])
                self.assertIsNone(feedback.fault)
                self.assertFalse(feedback.high)
            observed = WatchedSerial(SerialLine(), TemperatureFeedback(LOG))
            for i, part in enumerate(parts):
                for byte in part:
                    observed._observe(bytes([byte]))
                self.assertIsNone(observed.feedback.fault)
                self.assertEqual(bool(observed.feedback.high), i == 1)

    @unittest.skipUnless(BUS_LOG.is_file(), 'Local-only field recording not supplied')
    def test_unedited_bus_log_observes_short_j3_peak_without_latching(self):
        observed = WatchedSerial(SerialLine(), TemperatureFeedback(LOG))
        saw_header = False
        peaks = []
        for line in BUS_LOG.read_text(encoding='utf-8-sig').splitlines():
            if 'servo bus: ' not in line:
                continue
            packet = bytes.fromhex(line.split('servo bus: ', 1)[1])
            saw_header |= packet == SYNC
            observed._observe(packet)
            if (3,'wire') in observed.feedback.high:
                peaks.append(observed.feedback.high[3,'wire'][2])
        self.assertTrue(saw_header)
        self.assertIn(150, peaks)
        self.assertIsNone(observed.feedback.fault)

    def test_unknown_register_checksum_duplicate_and_gripper_are_not_joint_temperatures(self):
        observed = WatchedSerial(SerialLine(), TemperatureFeedback(LOG))
        good = raw_sample(3,150)
        invalid = good[:-1] + bytes([good[-1]^1])
        wrong_window = wire(254, 0x82, bytes([0x10, 15, 3]))
        for piece in (good, wrong_window+good, SYNC+invalid, SYNC+raw_sample(7,150),
                      SYNC+raw_sample(3,32)+good, native(0x20, SYNC+good)):
            observed._observe(piece)
            self.assertIsNone(observed.feedback.fault)

    def test_all_six_thresholds_equality_invalid_zero_and_direct_register(self):
        for joint, limit in enumerate(LIMITS, 1):
            clock = Mock(return_value=0.)
            feedback = TemperatureFeedback(LOG, clock=clock)
            observed = WatchedSerial(SerialLine(), feedback)
            observed._observe(SYNC+raw_sample(joint,limit-1))
            self.assertIsNone(feedback.fault)
            observed._observe(SYNC+raw_sample(joint,limit))
            for t in (.5, 1., 1.5, 1.999):
                clock.return_value = t
                observed._observe(SYNC+raw_sample(joint,limit))
                self.assertIsNone(feedback.fault)
            clock.return_value = 2.
            observed._observe(SYNC+raw_sample(joint,limit))
            self.assertEqual(feedback.fault,(joint,limit))
        feedback = TemperatureFeedback(LOG)
        request = wire(3, 2, [63,1])
        feedback.sent(request)
        observed = WatchedSerial(SerialLine(), feedback)
        observed._observe(request + wire(3,0,[0]))
        self.assertEqual(feedback.fault, (3,0))

    def test_ambiguous_overlapping_windows_are_discarded(self):
        bridge = make_bridge()
        bridge.mc._observe(SYNC)
        bridge.feedback.sent(wire(3,2,[20,15]))
        bridge.mc._observe(raw_sample(3,150))
        self.assertIsNone(bridge.feedback.fault)

    def test_gap_and_expired_poll_cannot_label_unrelated_status(self):
        clock = Mock(return_value=0.)
        feedback = TemperatureFeedback(LOG, clock=clock)
        observed = WatchedSerial(SerialLine(), feedback)
        observed._observe(SYNC)
        clock.return_value = 2.
        observed._observe(raw_sample(3,150))
        observed._observe(SYNC+b'noise'+raw_sample(3,150))
        self.assertIsNone(feedback.fault)
        observed._observe(SYNC+raw_sample(3,61))
        self.assertIsNone(feedback.fault)
        self.assertIn((3,'wire'),feedback.high)

    def test_same_chunk_native_normal_reply_does_not_erase_raw_peak(self):
        bridge = make_bridge()
        cmd = native(0xe5)
        bridge.mc.port.buffer.extend(SYNC + raw_sample(3,97) + native(0xe5, bytes([35]*6)))
        result = read_reply(bridge.mc,cmd,LOG)
        self.assertEqual(list(result[4:-1]), [35]*6)
        self.assertIsNone(bridge.feedback.fault)
        self.assertIn((3,'wire'),bridge.feedback.high)

    def test_first_fault_remains_first_when_native_and_servo_packets_coalesce(self):
        bridge = make_bridge()
        self.prime_high(bridge,3,61,'api')
        bridge.mc._observe(native(0xe5,bytes([35,35,61,35,35,35])) + SYNC+raw_sample(3,150))
        self.assertEqual(bridge.feedback.fault,(3,61))

    def test_fault_refuses_native_precise_gpio_and_new_grip_but_keeps_read_stop_release(self):
        bridge = make_bridge()
        peer = ConnectedClient(bridge)
        self.addCleanup(peer.close)
        peer.client.enable_thermal_reports()
        self.assertTrue(peer.client.raw_thermal_supported)
        self.prime_high(bridge,3,150)
        bridge.mc.port.buffer.extend(SYNC+raw_sample(3,150)+SYNC+raw_sample(3,35))
        for command in (MOVE, precise_frame(16, bytes.fromhex('02 0a b9 00 01')),
                        precise_frame(8,bytes(24)), precise_frame(21,b'\x01'),
                        CLOSE_GRIPPER, native(0xac,b'\x01\x01'), native(0x34,b'\x01\x01')):
            with self.assertRaisesRegex(RuntimeError,'J3.*150'):
                peer.query(command)
        self.assertEqual(bridge.mc.port.sent,[])
        for command in (READ_ANGLES, native(0xe5), ARM_STOP, GRIPPER_STOP, native(0x13)):
            self.assertEqual(peer.query(command)[3], command[3])
        self.assertEqual(bridge.mc.port.sent,[READ_ANGLES,native(0xe5),ARM_STOP,GRIPPER_STOP,native(0x13)])
        self.assertTrue(peer.client.connected)
        self.assertIn('150',peer.client.thermal_warning)

    def test_mid_preflight_fault_on_unselected_servo_sends_no_goal(self):
        bridge = make_bridge()
        peer = ConnectedClient(bridge)
        self.addCleanup(peer.close)
        peer.client.enable_thermal_reports()
        first_read = wire(2,2,[40,1])
        self.prime_high(bridge,3,97)
        bridge.mc.port.inject[first_read] = SYNC + raw_sample(3,97)
        with self.assertRaisesRegex(RuntimeError,'J3.*97'):
            peer.query(precise_frame(16, bytes.fromhex('02 0a b9 00 01')))
        self.assertEqual(bridge.mc.port.sent,[first_read])

    def test_active_j2_stops_once_and_restores_original_loaded_holding_goal(self):
        bridge = make_bridge()
        peer = ConnectedClient(bridge)
        self.addCleanup(peer.close)
        peer.client.enable_thermal_reports()
        command = precise_frame(16,bytes.fromhex('02 0a b9 00 01'))
        self.assertEqual(peer.query(command)[8],0)
        self.assertTrue(bridge.precise.has_motion)
        self.prime_high(bridge,3,150)
        bridge.mc.port.buffer.extend(SYNC+raw_sample(3,150)+SYNC+raw_sample(3,35))
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError,'J3.*150'):
                peer.query(command)
        writes = [p for p in bridge.mc.port.sent if p[4]==3]
        self.assertEqual([p.hex(' ') for p in writes], [
            'ff ff 02 0a 03 29 01 ad 0a 00 00 32 00 dd',
            'ff ff 02 0a 03 29 01 b9 0a 00 00 32 00 d1'])
        self.assertFalse(bridge.precise.has_motion)

    def test_trip_at_last_write_boundary_never_writes_first_goal_or_replacement_hold(self):
        bridge = make_bridge()
        peer = ConnectedClient(bridge)
        self.addCleanup(peer.close)
        peer.client.enable_thermal_reports()
        write_goal = bridge.precise.write_goal
        def late_fault(*args):
            self.prime_high(bridge,3,150)
            bridge.mc.port.buffer.extend(SYNC+raw_sample(3,150))
            return write_goal(*args)
        bridge.precise.write_goal = late_fault
        with self.assertRaisesRegex(RuntimeError,'J3.*150'):
            peer.query(precise_frame(16,bytes.fromhex('02 0a b9 00 01')))
        self.assertFalse(bridge.precise.has_motion)
        self.assertFalse(any(p[4] == 3 for p in bridge.mc.port.sent))

    def test_native_motion_ack_after_trip_is_not_reported_as_success(self):
        for motion, stop in ((MOVE,ARM_STOP),(CLOSE_GRIPPER,GRIPPER_STOP)):
            bridge = make_bridge()
            peer = ConnectedClient(bridge)
            self.addCleanup(peer.close)
            peer.client.enable_thermal_reports()
            self.prime_high(bridge,3,61)
            bridge.mc.port.inject[motion] = SYNC+raw_sample(3,61)
            with self.assertRaisesRegex(RuntimeError,'J3.*61'):
                peer.query(motion)
            peer.query(READ_ANGLES)
            self.assertEqual(bridge.mc.port.sent,[motion,stop,READ_ANGLES])

    def test_idle_uart_stops_native_move_even_without_another_client_request(self):
        bridge = make_bridge()
        peer = ConnectedClient(bridge)
        self.addCleanup(peer.close)
        peer.query(MOVE)
        self.prime_high(bridge,3,150)
        bridge.mc.port.buffer.extend(SYNC+raw_sample(3,150)+SYNC+raw_sample(3,35))
        endpoint = object()
        with patch('select.select', side_effect=[([bridge.mc.port],[],[]),([endpoint],[],[])]):
            bridge.wait_input(endpoint)
        self.assertEqual(bridge.mc.port.sent,[MOVE,ARM_STOP])
        self.assertEqual(bridge.feedback.fault,(3,150))
        self.assertFalse(bridge.feedback.stop_unconfirmed)

    def test_uart_chatter_does_not_renew_client_watchdog(self):
        bridge = make_bridge()
        with patch('select.select',return_value=([bridge.mc.port],[],[])) as select_call, \
             patch('time.monotonic',side_effect=[10.,10.1,10.4,10.81]):
            with self.assertRaisesRegex(TimeoutError,'watchdog'):
                bridge.wait_input(object(), .8)
        self.assertEqual(select_call.call_count,2)
        self.assertAlmostEqual(select_call.call_args.args[3], .4)

    def test_stop_or_storage_failure_keeps_block_and_exposes_reason_to_pc(self):
        bridge = make_bridge()
        peer = ConnectedClient(bridge)
        self.addCleanup(peer.close)
        peer.client.enable_thermal_reports()
        peer.query(MOVE)
        bridge.read = Mock(return_value=native(0x29,b'\x00'))
        bridge.feedback.store = Mock()
        bridge.feedback.store.execute.side_effect = sqlite3.OperationalError('read only')
        self.prime_high(bridge,3,97)
        bridge.mc.port.buffer.extend(SYNC + raw_sample(3,97))
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError,'J3.*97.*정지.*저장'):
                peer.query(MOVE)
        self.assertEqual(bridge.mc.port.sent,[MOVE,ARM_STOP])

    def test_operator_app_over_local_tcp_preserves_fresh_temperature_and_separate_fault(self):
        bridge = make_bridge()
        with socket.socket() as listener:
            listener.bind(('127.0.0.1',0))
            listener.listen(1)
            listener.settimeout(3)
            errors = []
            def serve():
                try:
                    conn,_ = listener.accept()
                    with conn:
                        conn.settimeout(3)
                        parser = Frames()
                        while True:
                            data = conn.recv(1024)
                            if not data:break
                            for command in parser.feed(data):
                                bridge.respond(conn,command)
                except Exception as exc:errors.append(repr(exc))
            worker = threading.Thread(target=serve,daemon=True)
            worker.start()
            adapter = RobotAdapter(False,'127.0.0.1',listener.getsockname()[1])
            try:
                state = adapter.connect()
                self.assertIsNone(state['thermal_warning'])
                self.prime_high(bridge,3,150)
                bridge.mc.port.buffer.extend(SYNC+raw_sample(3,150)+SYNC+raw_sample(3,35))
                state = adapter.read_state()
                self.assertEqual(state['temps'],[35.]*6)
                self.assertIn('J3 온도 응답 150',state['thermal_warning'])
                with self.assertRaisesRegex(RuntimeError,'J3.*150'):
                    adapter.hold()
                with self.assertRaisesRegex(RuntimeError,'J3.*150'):
                    adapter.robot.send_angle(2,1,1)
                ack = adapter.stop()
                self.assertTrue(ack['arm_acknowledged'] and ack['gripper_acknowledged'])
                self.assertTrue(adapter.connected)
                self.assertFalse(any(p[3] in (0x18,0x21,0x22) for p in bridge.mc.port.sent))
            finally:
                adapter.disconnect()
                worker.join(4)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors,[])

    def test_new_client_and_reopened_database_remember_fault_without_uart_writes(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'thermal-fault.sqlite3'
            bridge = make_bridge(path)
            try:
                self.prime_high(bridge,3,150)
                bridge.mc.port.buffer.extend(SYNC+raw_sample(3,150)+SYNC+raw_sample(3,35))
                for _ in range(2):
                    peer = ConnectedClient(bridge)
                    try:
                        peer.client.enable_thermal_reports()
                        self.assertEqual(peer.client.raw_thermal_fault,(3,150))
                    finally:peer.close()
                self.assertEqual(bridge.mc.port.sent,[])
            finally:bridge.feedback.store.close()
            restart = make_bridge(path)
            try:
                self.assertEqual(restart.feedback.fault,(3,150))
                self.assertEqual(restart.mc.port.sent,[])
            finally:restart.feedback.store.close()

    def test_app_refuses_live_connection_if_old_bridge_cannot_confirm_guard(self):
        adapter = RobotAdapter(simulate=False)
        fake = Mock()
        fake.enable_thermal_reports.side_effect = RuntimeError('Pi 온도 감시 버전 확인 필요')
        with patch('framed_socket.FramedMyCobotSocket',return_value=fake):
            with self.assertRaisesRegex(RuntimeError,'온도 감시'):
                adapter.connect()
        self.assertIsNone(adapter.robot)
        fake.send_angles.assert_not_called()

    def test_student_check_uses_only_two_native_reads_with_existing_server(self):
        client_socket, controller = socket.socketpair()
        self.addCleanup(controller.close)
        self.addCleanup(client_socket.close)
        controller.settimeout(2)
        requests = []
        errors = []
        def serve():
            parser = Frames()
            try:
                while len(requests) < 2:
                    for packet in parser.feed(controller.recv(1024)):
                        requests.append(packet)
                        data = bytes([41,33,35,54,33,34]) if packet[3] == 0xe5 else b'\x61'
                        controller.sendall(native(packet[3],data))
            except Exception as exc:errors.append(str(exc))
        worker = threading.Thread(target=serve,daemon=True)
        worker.start()
        with patch.object(TemperatureReader,'connect_socket',return_value=client_socket):
            client = TemperatureReader('127.0.0.1',9000)
        try:
            for forbidden in (MOVE, ARM_STOP, GRIPPER_STOP, native(0x13), precise_frame(16),
                              STATUS_QUERY, native(0x53, bytes((1, 63))), native(0x53, bytes((3, 62)))):
                with self.assertRaisesRegex(ValueError,'온도 조회만'):
                    client._write(forbidden,'socket')
            report = {'samples':[]}
            now = [0.]
            collect(client, report, .1, show=lambda msg:None, clock=lambda:now[0],
                    sleep=lambda dt:now.__setitem__(0, now[0]+dt))
            self.assertEqual(report['trends']['J3_register']['result'], '지속 여부 미확인')
            self.assertEqual(report['samples'][0]['j3_register_C'],97)
            self.assertEqual(report['samples'][0]['bulk_C'][2],35)
            self.assertEqual(len(report['samples']),1)
        finally:
            client.close()
            worker.join(3)
        self.assertEqual(errors,[])
        self.assertEqual(requests, [native(0xe5), native(0x53, bytes((3, 63)))])

    def test_student_check_clear_window_has_no_motion_permission_and_keeps_partial_error(self):
        client = Mock(guarded=False, thermal_warning=None, joint=3)
        client.get_servo_temps_bulk.return_value = [35]*6
        client.get_servo_data.return_value = 34
        report = {'samples':[]}
        now = [0.]
        collect(client, report, 1., show=lambda msg:None, clock=lambda:now[0],
                sleep=lambda dt:now.__setitem__(0, now[0]+dt))
        self.assertEqual(len(report['samples']),2)
        self.assertIn('관측 시간',report['result'])
        client.get_servo_data.side_effect = TimeoutError('read lost')
        partial = {'samples':[]}
        with self.assertRaises(TimeoutError):collect(client,partial,2,show=lambda msg:None)
        self.assertEqual(partial['samples'][0]['bulk_C'],[35]*6)
        self.assertNotIn('j3_register_C',partial['samples'][0])
        self.assertEqual(partial['trends']['J3_register']['result'], '판정 보류')
        self.assertNotIn('result',partial)

    def test_stored_alarm_and_each_temperature_source_are_assessed_separately(self):
        client = Mock(guarded=True, thermal_warning='J1 온도 응답 63°C 기록', joint=1)
        client.get_servo_temps_bulk.side_effect = [[t, 35, 35, 65, 35, 35] for t in (47, 63, 47, 47)]
        client.get_servo_data.side_effect = [61, 62, 62, 47]
        now = [0.]
        report = {'samples': []}
        collect(client, report, 2., show=lambda msg:None, clock=lambda:now[0],
                sleep=lambda dt:now.__setitem__(0, now[0]+dt))
        self.assertEqual(report['guard_warning'], client.thermal_warning)
        self.assertEqual(report['trends']['bulk_J1']['result'], '단발 초과 후 복귀')
        self.assertEqual(report['trends']['J1_register']['result'], '고온 응답 지속')
        self.assertEqual(report['trends']['bulk_J4']['result'], '관측 중 초과 없음')
        self.assertEqual([call.args for call in client.get_servo_data.call_args_list], [(1, 63)] * 4)
        self.assertIn('보호 정지 기록', report['result'])

    @unittest.skipUnless(RECORD.with_name('site-02-j1-temperature-hold-150901.json').is_file(),
                         'Local-only field recording not supplied')
    def test_archived_j1_high_is_bracketed_by_two_real_below_limit_replies(self):
        path = RECORD.with_name('site-02-j1-temperature-hold-150901.json')
        raw = json.loads(path.read_text(encoding='utf-8-sig'))['raw']
        peak = raw['first'][0]
        readings = []
        bridge = make_bridge()
        peer = ConnectedClient(bridge)
        self.addCleanup(peer.close)
        peer.client.enable_thermal_reports()
        peer.query(MOVE)
        clock = bridge.feedback.clock = Mock(return_value=0.)
        operator = RobotAdapter(False)
        operator.robot = peer.client
        for row in (peak['before'][-1], peak['sample'], raw['after'][0]):
            packet = bytes.fromhex(row['frame'])
            self.assertEqual(sum(packet[2:]) % 256, 255)
            self.assertEqual(packet[2], 1)
            self.assertEqual(packet[12], row['temp'])
            at = datetime.strptime(row['pi_t'], '%H:%M:%S,%f')
            if not readings:
                start = at
            readings.append(((at - start).total_seconds(), packet[12]))
            clock.return_value = readings[-1][0]
            bridge.mc.port.buffer.extend(SYNC + packet)
            peer.query(READ_ANGLES)
            operator.check_temperatures([packet[12],35,35,35,35,35])
        self.assertEqual(readings, [(0., 47), (.013, 63), (.043, 47)])
        assessment = assess_temperature(readings, 60)
        self.assertEqual(assessment['result'], '단발 초과 후 복귀')
        self.assertEqual(assessment['events'][0]['count'], 1)
        self.assertFalse(bridge.feedback.high)
        self.assertIsNone(peer.client.thermal_warning)
        self.assertEqual(bridge.mc.port.sent, [MOVE, READ_ANGLES, READ_ANGLES, READ_ANGLES])

    def test_cooling_enables_only_new_input_and_preserves_trip_history(self):
        with tempfile.TemporaryDirectory() as folder:
            bridge = make_bridge(Path(folder)/'thermal.sqlite3')
            peer = ConnectedClient(bridge)
            try:
                peer.client.enable_thermal_reports()
                peer.query(MOVE)
                clock = self.prime_high(bridge,1,63)
                bridge.mc.port.buffer.extend(SYNC + raw_sample(1,63))
                peer.query(READ_ANGLES)
                self.assertIn('J1',peer.client.thermal_warning)
                # Run the production scheduler and its read-only probes.
                for idx in range(1, 15):
                    clock.return_value = 2. + .4*idx
                    bridge.service_thermal()
                    if idx < 14:
                        self.assertIsNotNone(bridge.feedback.fault)
                self.assertIsNone(bridge.feedback.fault)
                self.assertEqual(bridge.mc.port.sent.count(ARM_STOP), 1)
                self.assertEqual(bridge.mc.port.sent.count(MOVE), 1)
                self.assertFalse(any(p[3] in (0x18,0x57) for p in bridge.mc.port.sent))
                self.assertEqual(bridge.feedback.store.execute(
                    'SELECT joint,temperature,reason FROM thermal_history').fetchall(), [(1,63,'sustained')])
                # Stale input is denied until the client sees normal feedback.
                with self.assertRaisesRegex(RuntimeError,'J1'):
                    peer.query(MOVE)
                peer.query(READ_ANGLES)
                self.assertIn('J1',peer.client.thermal_warning)
                with self.assertRaisesRegex(RuntimeError,'J1'):
                    peer.query(MOVE)
                peer.client.enable_thermal_reports()
                self.assertIsNone(peer.client.thermal_warning)
                self.assertEqual(peer.query(MOVE)[4:-1], b'\x01')
                self.assertEqual(bridge.mc.port.sent.count(MOVE), 2)
                self.prime_high(bridge,2,62)
                bridge.mc._observe(SYNC+raw_sample(2,62))
                peer.query(READ_ANGLES)
                self.assertEqual(bridge.mc.port.sent.count(ARM_STOP), 2)
            finally:
                peer.close()
                bridge.feedback.store.close()

    def test_device_alarm_freshness_stale_data_and_incomplete_cooldown(self):
        bridge = make_bridge()
        clock = bridge.feedback.clock = Mock(return_value=0.)
        bridge.mc._observe(SYNC + raw_sample(4,40,status=4))
        self.assertEqual(bridge.feedback.reason,'device')
        bridge.stop_on_feedback()
        for n in range(16):
            clock.return_value = n*.4
            bridge.mc._observe(native(0xe5,bytes([35]*6)))
        self.assertFalse(bridge.feedback.ready_to_recover())  # missing servo status
        for n in range(15):
            clock.return_value = 7. + n*.4
            flags = [0,0,0,0,0,0] if n != 10 else [0,0,0,4,0,0]
            bridge.mc._observe(native(0xe5,bytes([35]*6)) + native(0xe4,bytes(flags)))
        self.assertFalse(bridge.feedback.ready_to_recover())  # alarm reset the normal window
        bridge.mc._observe(native(0xe5,bytes([35]*6)) + native(0xe4,bytes(6)))
        clock.return_value += COOL_SECONDS
        self.assertFalse(bridge.feedback.ready_to_recover())  # cached values do not count
        other = make_bridge()
        other.feedback.clock = clock
        other.mc._observe(SYNC + raw_sample(1,63))
        clock.return_value += MAX_SAMPLE_GAP + .01
        other.stop_on_feedback()
        self.assertEqual(other.feedback.reason,'missing')

    def test_existing_v516_stop_requires_fresh_cooling_and_remains_in_history(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'thermal.sqlite3'
            with sqlite3.connect(path) as original:
                original.execute('CREATE TABLE thermal_fault(id INTEGER PRIMARY KEY,joint INTEGER,'
                                 'temperature INTEGER,detected_utc TEXT)')
                original.execute("INSERT INTO thermal_fault VALUES(1,1,63,'2026-11-19 06:09:00')")
            original.close()
            bridge = make_bridge(path)
            try:
                clock = bridge.feedback.clock = Mock(return_value=0.)
                bridge.stop_on_feedback()
                self.assertEqual(bridge.feedback.fault,(1,63))
                for n in range(16):
                    clock.return_value = .4*n
                    bridge.service_thermal()
                self.assertIsNone(bridge.feedback.fault)
                self.assertEqual(bridge.feedback.store.execute(
                    'SELECT joint,temperature,reason,detected_utc FROM thermal_history').fetchone(),
                    (1,63,'legacy','2026-11-19 06:09:00'))
                self.assertTrue(all(p[3] in (0xe4,0xe5,0x07,0x2b,0x69) for p in bridge.mc.port.sent))
            finally:
                bridge.feedback.store.close()

    def test_recovery_checks_both_controller_error_bytes_and_gripper_idle(self):
        bridge = make_bridge()
        clock = bridge.feedback.clock = Mock(return_value=0.)
        bridge.feedback.trip(1,63,'sustained')
        bridge.stop_on_feedback()
        for n in range(13):
            clock.return_value = n*.4
            bridge.mc._observe(native(0xe5,bytes([42]*6)) + native(0xe4,bytes(6)))
        for n,(op,reply) in enumerate(((7,b'\x00\x01'),(7,b'\x01\x00'),(0x69,b'\x01'))):
            clock.return_value = 5.2+n*.4
            bridge.mc.port.inject[native(op)] = native(op,reply)
            bridge.service_thermal()
            self.assertEqual(bridge.feedback.fault,(1,63))
        clock.return_value = 6.4
        bridge.service_thermal()
        self.assertIsNone(bridge.feedback.fault)
        self.assertTrue(all(p[3] in (0xe4,0xe5,7,0x2b,0x69) for p in bridge.mc.port.sent))

    def test_gaps_duplicates_short_bursts_and_invalid_values_do_not_confirm_duration(self):
        for readings in (
            [(0., 61), (.01, 62), (.02, 63)],
            [(0., 61), (0., 61), (1., 63)],
            [(0., 61), (.5, 62), (3., 63)],
            [(0., 61), (.5, 0), (1., 62)],
        ):
            with self.subTest(readings=readings):
                self.assertEqual(assess_temperature(readings, 60)['result'], '지속 여부 미확인')
        unknown = assess_temperature([(0., 47), (.5, None), (1., 47)], 60)
        self.assertEqual((unknown['result'], unknown['invalid_reads']), ('판정 보류', 1))
        repeated = assess_temperature([(0, 47), (.1, 61), (.2, 47), (.3, 61), (.4, 47)], 60)
        self.assertEqual(repeated['result'], '반복 초과 · 신호 점검')
        self.assertEqual([e['count'] for e in repeated['events']], [1, 1])


if __name__ == '__main__':
    unittest.main()
