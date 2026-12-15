"""Framing and reply-correlation patch around the unmodified vendor demo."""
import select
import socket
import time
from pathlib import Path
import serial
from Server_280 import MycobotServer, GPIO, get_logger
from bridge_framing import Frames, read_reply
from precise_jog import PreciseJog, OP
from thermal_feedback import (ARM_STOP, GRIPPER_STOP, STATUS_MAGIC, STATUS_QUERY, TIMED_MAGIC,
                              TIMED_QUERY, TemperatureFeedback, ThermalTrip,
                              WatchedSerial, safe_during_fault)


READ_POSE = bytes.fromhex('fe fe 02 d5 fa')
READ_ANGLES = bytes.fromhex('fe fe 02 20 fa')


class SafeMycobotServer(MycobotServer):
    def __init__(self,host,port,serial_num='/dev/ttyAMA0',baud=1000000):
        GPIO.setwarnings(False)
        self.logger=get_logger('AS')
        self.s=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
        self.s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        self.s.bind((host,port))
        self.s.listen(1)
        self.feedback=TemperatureFeedback(self.logger, Path(__file__).with_name('thermal-fault.sqlite3'))
        self.mc=WatchedSerial(serial.Serial(serial_num,baud,timeout=.05,exclusive=True), self.feedback)
        self.precise=PreciseJog(self.mc,self.logger,lambda:self.mc.guard_request(False),self.mc.check)
        self.native_stops=set()
        self.smooth_session=False
        self.smooth_goal_active=False
        self.smooth_stop_unconfirmed=False
        self.single_goal_sent=False
        self.thermal_stop_attempted=False
        self.connect()

    def read(self,command):
        # Calibration/focus of ID 1 has the same bytes as its success ACK.
        # Observed 0x54 ACK was previously discarded as an echo. Consumers
        # must still read back the calibrated zero and actual torque state.
        return read_reply(self.mc,command,self.logger,
                          timeout=1.5 if command[3]==0x54 else .75,
                          accept_identical=command[3] in (0x54,0x57))

    def stop_on_feedback(self):
        self.feedback.expire()
        if self.feedback.fault is None or self.thermal_stop_attempted:
            return
        self.thermal_stop_attempted = True
        self.feedback.last_probe = self.feedback.clock()
        self.recovery_barrier = self.feedback.fault
        if self.precise.needs_watchdog:
            try:
                self.precise.disconnect()
            except Exception:
                self.feedback.stop_unconfirmed = True
                self.logger.exception('Thermal trip: precise STOP or profile restoration unconfirmed')
        stops = self.native_stops | ({ARM_STOP} if getattr(self, 'smooth_goal_active', False) else set())
        for stop in sorted(stops):
            try:
                self.write(stop)
                reply = self.read(stop)
                if reply[4:-1] != b'\x01':
                    raise RuntimeError('STOP not acknowledged')
            except Exception:
                self.feedback.stop_unconfirmed = True
                self.logger.exception('Thermal trip: native 0x%02X STOP unconfirmed; no retry', stop[3])
        self.native_stops.clear()
        self.smooth_goal_active = False
        self.feedback.record_fault()

    def thermal_probe(self, op, count):
        # Allowlisted, read-only queries on the same UART between requests.
        command = bytes((0xfe, 0xfe, 2, op, 0xfa))
        self.mc.write(command)
        reply = read_reply(self.mc, command, self.logger, timeout=.2)
        values = reply[4:-1]
        if op == 0x07 and len(values) in (1, 2):
            return values  # Firmware revisions report the controller error as a byte or a word.
        if len(values) not in ((count, 7) if count == 6 else (count,)):
            raise ValueError('Invalid 0x%02x probe length: %d' % (op, len(values)))
        return values[:count]

    def service_thermal(self):
        self.stop_on_feedback()
        feedback = self.feedback
        if feedback.next_check() != 0.:
            return
        now = feedback.clock()
        feedback.last_probe = now
        try:
            if feedback.fault:
                self.thermal_probe(0xe5, 6)
                self.thermal_probe(0xe4, 6)
                if (feedback.ready_to_recover() and not any(self.thermal_probe(0x07, 1))
                        and self.thermal_probe(0x2b, 1) == b'\x00'
                        and self.thermal_probe(0x69, 1) == b'\x00'):
                    if feedback.recover():
                        self.thermal_stop_attempted = False
            else:
                # One fresh read per event-loop turn; prioritize the oldest.
                key, (_, last, _) = min(feedback.high.items(), key=lambda item:item[1][1])
                joint, source = key
                if source == 'api':
                    self.thermal_probe(0xe5, 6)
                else:
                    self.precise.read(joint, 63)
                if key in feedback.high and feedback.high[key][1] <= last:
                    feedback.trip(joint, 0, 'missing')
        except (OSError, ValueError, RuntimeError) as exc:
            feedback.cool.clear()
            if feedback.fault is None:
                feedback.trip(joint, 0, 'missing')
            self.logger.warning('Temperature check unavailable: %s', exc)
        self.stop_on_feedback()

    def wait_input(self, endpoint, timeout=None):
        # UART and TCP share one event loop, including while waiting for a client.
        # Serial traffic must not extend the previous client watchdog deadline.
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise TimeoutError('Client control watchdog')
            thermal_wait = self.feedback.next_check()
            wait = remaining if thermal_wait is None else (
                thermal_wait if remaining is None else min(thermal_wait, remaining))
            ready, _, _ = select.select([endpoint, self.mc.port], [], [], wait)
            if not ready:
                if thermal_wait is None or (remaining is not None and remaining <= thermal_wait):
                    raise TimeoutError('Client control watchdog')
                self.service_thermal()
                continue
            if self.mc.port in ready:
                self.mc.drain()
                self.service_thermal()
            if endpoint in ready:
                return

    def end_smooth_session(self):
        try:
            if getattr(self, 'smooth_goal_active', False):
                self.smooth_stop_unconfirmed = True
                self.write(ARM_STOP)
                if self.read(ARM_STOP)[4:-1] != b'\x01':
                    raise RuntimeError('Smooth approach STOP not acknowledged')
                self.native_stops.discard(ARM_STOP)
                self.smooth_stop_unconfirmed = False
        finally:
            self.smooth_goal_active = False
            self.smooth_session = False
            self.single_goal_sent = False

    def read_approach_pose(self):
        """Recover a damaged read with fresh joint feedback and FK of that same sample."""
        deadline = time.monotonic() + .24

        def sample(request, size, until):
            if time.monotonic() >= until:
                raise TimeoutError('Approach pose sample expired')
            self.write(request)
            reply = read_reply(self.mc, request, self.logger, timeout=max(0., until - time.monotonic()))
            if time.monotonic() > until:
                raise TimeoutError('Late approach pose sample')
            if len(reply[4:-1]) != size:
                raise ValueError('Wrong approach pose sample length')
            return reply[4:-1]

        if not self.split_approach_pose:
            try:
                payload = sample(READ_POSE, 24, time.monotonic() + .10)
                return b'\xfe\xfe\x1a\xd5' + payload + b'\xfa'
            except (TimeoutError, ValueError):
                # Delayed D5 replies can no longer match either replacement query.
                # Keep using those distinct opcodes for the rest of this session.
                self.split_approach_pose = True
                self.logger.warning('Damaged or late D5: switching to fresh joint and FK feedback')
                self.stop_on_feedback()
                self.mc.drain()

        joints = sample(READ_ANGLES, 12, min(deadline, time.monotonic() + .10))
        # GET_COORDS with six measured angle words is the ATOM's read-only FK call.
        fk_request = b'\xfe\xfe\x0e\x23' + joints + b'\xfa'
        coords = sample(fk_request, 12, deadline)
        return b'\xfe\xfe\x1a\xd5' + joints + coords + b'\xfa'

    def dispatch(self, frame):
        op = frame[3]
        if getattr(self, 'smooth_stop_unconfirmed', False) and not safe_during_fault(frame):
            raise RuntimeError('Read stationary arm status after unconfirmed STOP')
        if op == OP and frame[4:7] == b'PJ1' and frame[7] in (25,26) and frame[8:-1] in (b'\x00', b'\x01'):
            enabling = frame[8] == 1
            if enabling:
                if self.precise.needs_watchdog or self.native_stops or getattr(self, 'smooth_session', False):
                    raise RuntimeError('Another motion is active')
                self.smooth_session = frame[7]
                self.single_goal_sent = False
                self.split_approach_pose = False
            else:
                self.end_smooth_session()
            return b'\xfe\xfe\x08\xfePJ1' + bytes([frame[7],0,int(enabling)]) + b'\xfa'
        if op == OP:
            return self.precise.handle(frame)
        if op == 0xaa:
            GPIO.setmode(GPIO.BCM if frame[4] == 0 else GPIO.BOARD)
            return None
        if op == 0xab:
            GPIO.setup(frame[4], GPIO.OUT if frame[5] else GPIO.IN)
            return None
        if op == 0xac:
            GPIO.output(frame[4], frame[5])
            return None
        if op == 0xad:
            return bytes([GPIO.input(frame[4])])
        if self.precise.j1_profile.armed or self.precise.group.active:
            if op == 0x29:
                # Native STOP erases loaded holding goals. Use the selected
                # servo/group STOP and restore the prepared J1 session.
                self.precise.disconnect()
                return bytes.fromhex('fe fe 03 29 01 fa')
            if op not in (0x07,0x20,0x23,0x2b,0x53,0x65,0x86,0x8a,0x8d,0xe4,0xe5):
                raise RuntimeError('Stop the current precise control before a native write')
        if op == 0x29:
            self.precise.stop()
        if frame == READ_POSE and getattr(self, 'smooth_session', False) == 26:
            return self.read_approach_pose()
        if op in (0x22,0x25,0x3e) and getattr(self, 'smooth_session', False):
            # Mark before TX; a lost native acknowledgement can still mean motion.
            if self.smooth_session == 26:
                if self.single_goal_sent:
                    raise RuntimeError('Only one native goal per approach is allowed')
                self.single_goal_sent = True
            self.smooth_goal_active = True
        self.write(frame)
        if op in (0x21,0x22,0x24,0x25,0x28,0x2e,0x30,0x31,0x32,0x33,0x37,0x3a,0x3c,0x3e) or (op == 0x34 and frame[4:-1]):
            self.native_stops.add(ARM_STOP)
        elif op in (0x66,0x67) and frame != GRIPPER_STOP:
            self.native_stops.add(GRIPPER_STOP)
        result = self.read(frame)
        if op in (0x11, 0x13) and result[4:-1] == b'\x01':
            self.native_stops.clear()
        if (op == 0x29 and result[4:-1] == b'\x01') or (op == 0x2b and result[4:-1] == b'\x00'):
            self.native_stops.discard(ARM_STOP)
            self.smooth_stop_unconfirmed = False
        if op == 0x29 and result[4:-1] == b'\x01':
            self.smooth_goal_active = False
        if (frame == GRIPPER_STOP and result[4:-1] == b'\x01') or (op == 0x69 and result[4:-1] == b'\x00'):
            self.native_stops.discard(GRIPPER_STOP)
        return result

    def respond(self, conn, frame):
        self.mc.drain()
        self.stop_on_feedback()
        if frame in (STATUS_QUERY, TIMED_QUERY):
            self.report_thermal = True
            self.report_magic = TIMED_MAGIC if frame == TIMED_QUERY else STATUS_MAGIC
            conn.sendall(self.feedback.status(magic=self.report_magic))
            if not self.feedback.fault:
                self.recovery_barrier = None
            self.service_thermal()
            return
        guarded = not safe_during_fault(frame)
        magic = getattr(self, 'report_magic', STATUS_MAGIC)
        barrier = getattr(self, 'recovery_barrier', None)
        if not self.feedback.fault and barrier and guarded:
            # A held key or buffered goal from before the trip must not resume.
            # The idle client acknowledges recovery with a status handshake.
            conn.sendall(self.feedback.status(frame[3], magic, fault=barrier))
            return
        result = None
        if not (guarded and self.feedback.fault):
            try:
                with self.mc.guard_request(guarded):
                    result = self.dispatch(frame)
            except ThermalTrip:
                pass
        self.stop_on_feedback()
        if self.feedback.fault and (guarded or self.report_thermal):
            conn.sendall(self.feedback.status(frame[3] if guarded else None, magic))
            if guarded:
                self.service_thermal()
                return
        elif barrier and not guarded and self.report_thermal:
            conn.sendall(self.feedback.status(magic=magic, fault=barrier))
        if result is not None:
            self.logger.info('return datas: %s', [hex(v) for v in result])
            conn.sendall(result)
        self.service_thermal()

    def connect(self):
        while True:
            self.wait_input(self.s)
            conn, addr = self.s.accept()
            self.logger.info('client connected: %s', addr)
            with conn:
                try:
                    conn.setsockopt(socket.IPPROTO_TCP,socket.TCP_NODELAY,1)
                    self.mc.drain()
                    self.stop_on_feedback()
                    self.report_thermal = False
                    parser = Frames()
                    while True:
                        timeout = .8 if self.precise.needs_watchdog or self.smooth_session else None
                        conn.settimeout(timeout)
                        self.wait_input(conn, timeout)
                        data = conn.recv(1024)
                        if not data:
                            break
                        for frame in parser.feed(data):
                            self.logger.info('get command: %s', [hex(v) for v in frame])
                            self.respond(conn, frame)
                except Exception:
                    self.logger.exception('client closed on protocol error; no retry')
                finally:
                    try:
                        self.stop_on_feedback()
                        self.end_smooth_session()
                        if not self.thermal_stop_attempted:self.precise.disconnect()
                    except Exception:self.logger.exception('disconnect STOP/J1 P restoration not acknowledged')
            self.logger.info('client disconnected')
