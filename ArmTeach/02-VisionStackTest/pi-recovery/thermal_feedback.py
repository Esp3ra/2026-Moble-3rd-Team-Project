"""Apply the bench temperature limits to time-stamped servo feedback on the Pi."""
from contextlib import contextmanager
import sqlite3
import time

from bridge_framing import Frames


LIMITS = (60, 60, 60, 70, 60, 60)
TRIP_SECONDS = 2.0
COOL_SECONDS = 5.0
MAX_SAMPLE_GAP = 0.8
PROBE_INTERVAL = 0.35
TEMPERATURE_REGISTER = 63
STATUS_MAGIC = b'\xfeTH1'
STATUS_QUERY = b'\xfe\xfe\x05' + STATUS_MAGIC + b'\xfa'
TIMED_MAGIC = b'\xfeTH2'
TIMED_QUERY = b'\xfe\xfe\x05' + TIMED_MAGIC + b'\xfa'
GRIPPER_STOP = bytes.fromhex('fe fe 06 67 00 00 01 01 fa')
ARM_STOP = bytes.fromhex('fe fe 02 29 fa')


class ThermalTrip(RuntimeError):
    # Set only when the UART gate prevented this goal from being transmitted.
    unsent_goal_joint = None


def safe_during_fault(frame):
    op, data = frame[3], frame[4:-1]
    if op == 0xfe:
        if not data.startswith(b'PJ1') or len(data) < 4:
            return False
        command, args = data[3], data[4:]
        return (command in (0, 2, 3, 5, 7, 17, 19, 20, 22)
                or (command in (21, 25, 26) and args == b'\x00'))
    # The SDK's gripper_stop shares an opcode with gripper movement.
    if frame == GRIPPER_STOP:
        return True
    # Stop, power-off and operator-requested release remain available.
    if op in (0x11, 0x26, 0x29, 0x34) and not data:
        return True
    if op in (0x13, 0x56):
        return True
    return op in (0x01, 0x02, 0x03, 0x04, 0x07, 0x12, 0x17, 0x20, 0x23, 0x2a,
                  0x2b, 0x3b, 0x3d, 0x4a, 0x4b, 0x50, 0x51, 0x53, 0x62, 0x65,
                  0x69, 0x82, 0x84, 0x86, 0x88, 0x8a, 0x8d, 0xad, 0xe1, 0xe2,
                  0xe3, 0xe4, 0xe5, 0xd5)


class TemperatureFeedback:
    def __init__(self, logger, database=None, clock=time.monotonic):
        self.logger = logger
        self.clock = clock
        self.sync_reads = {}
        self.direct_reads = {}
        self.fault = None
        self.store = None
        self.pending_record = False
        self.storage_error = False
        self.stop_unconfirmed = False
        self.high = {}
        self.cool = {}
        self.reason = None
        self.last_probe = float('-inf')
        if database is not None:
            self.store = sqlite3.connect(str(database), timeout=.1, isolation_level=None)
            self.store.execute('CREATE TABLE IF NOT EXISTS thermal_fault '
                               '(id INTEGER PRIMARY KEY CHECK(id=1), joint INTEGER NOT NULL, '
                               'temperature INTEGER NOT NULL, detected_utc TEXT DEFAULT CURRENT_TIMESTAMP)')
            columns = {r[1] for r in self.store.execute('PRAGMA table_info(thermal_fault)')}
            if 'reason' not in columns:
                self.store.execute("ALTER TABLE thermal_fault ADD COLUMN reason TEXT NOT NULL DEFAULT 'legacy'")
            self.store.execute('CREATE TABLE IF NOT EXISTS thermal_history '
                               '(joint INTEGER, temperature INTEGER, reason TEXT, detected_utc TEXT, '
                               'recovered_utc TEXT DEFAULT CURRENT_TIMESTAMP)')
            row = self.store.execute('SELECT joint,temperature,reason FROM thermal_fault WHERE id=1').fetchone()
            if row is not None:
                self.fault, self.reason = row[:2], row[2]
                self.stop_unconfirmed = self.reason == 'stop-unconfirmed'
            if self.fault is not None:
                joint, temperature = self.fault
                if not (1 <= joint <= 6 and 0 <= temperature <= 255 and
                        (temperature == 0 or temperature >= LIMITS[joint-1])):
                    raise ValueError('Invalid persisted thermal fault')

    def trip(self, joint, temperature, reason):
        if self.fault is not None:
            return
        self.fault = (joint, temperature)
        self.reason = reason
        self.pending_record = True
        self.cool.clear()
        self.high.clear()

    def _cool_sample(self, key, normal, now):
        if not normal:
            self.cool.clear()
        elif self.fault is not None:
            first, last = self.cool.get(key, (now, now))
            self.cool[key] = (first if now - last <= MAX_SAMPLE_GAP else now, now)

    def observe(self, joint, temperature, source='wire'):
        now = self.clock()
        normal = 0 < temperature < LIMITS[joint-1]
        self._cool_sample((joint, 'temperature'), normal, now)
        key = (joint, source)
        if key in self.high and now-self.high[key][1] > MAX_SAMPLE_GAP:
            self.trip(joint, 0, 'missing')
            return
        if normal:
            self.high.pop(key, None)
            return
        if temperature in (0, 255):
            self.trip(joint, temperature, 'invalid')
            return
        if self.fault is not None:
            return
        first, last, _ = self.high.get(key, (now, now, temperature))
        if now - first >= TRIP_SECONDS:
            self.trip(joint, temperature, 'sustained')
        else:
            self.high[key] = (first, now, temperature)

    def servo_status(self, joint, status):
        self._cool_sample((joint, 'status'), status == 0, self.clock())
        if status & 4:
            # A device-issued overheat alarm takes effect immediately. Value 0
            # is the wire sentinel for a fault without a temperature reading.
            self.trip(joint, 0, 'device')

    def expire(self):
        now = self.clock()
        for (joint, _), (_, last, _) in self.high.items():
            if now - last >= MAX_SAMPLE_GAP:
                self.trip(joint, 0, 'missing')
                return

    def next_check(self):
        now = self.clock()
        if self.fault is not None:
            if self.stop_unconfirmed or self.storage_error:
                return None
            return max(0., self.last_probe + PROBE_INTERVAL - now)
        if not self.high:
            return None
        oldest = min(last for _, last, _ in self.high.values())
        return max(0., oldest + PROBE_INTERVAL - now)

    def ready_to_recover(self):
        if not self.fault or self.pending_record or self.stop_unconfirmed or self.storage_error:
            return False
        now = self.clock()
        if len(self.cool) != 12:
            return False
        latest_start = max(first for first,_ in self.cool.values())
        oldest_sample = min(last for _,last in self.cool.values())
        return now-oldest_sample <= MAX_SAMPLE_GAP and oldest_sample-latest_start >= COOL_SECONDS

    def recover(self):
        if not self.ready_to_recover():
            return False
        if self.store is not None:
            try:
                self.store.execute('BEGIN IMMEDIATE')
                self.store.execute('INSERT INTO thermal_history(joint,temperature,reason,detected_utc) '
                                   'SELECT joint,temperature,reason,detected_utc FROM thermal_fault WHERE id=1')
                self.store.execute('DELETE FROM thermal_fault WHERE id=1')
                self.store.execute('COMMIT')
            except sqlite3.Error:
                if self.store.in_transaction:
                    self.store.rollback()
                self.storage_error = True
                self.logger.exception('Could not archive thermal stop; motion remains inhibited')
                return False
        self.logger.info('Thermal input normal for %.1fs; ready for a new command', COOL_SECONDS)
        self.fault = self.reason = None
        self.cool.clear()
        return True

    def record_fault(self):
        # Do disk I/O only after pending movement has been interrupted.
        if not self.pending_record:
            return
        self.pending_record = False
        joint, temperature = self.fault
        self.logger.error('Motion inhibited: J%d %s (temperature byte %d, limit %d C)',
                          joint, self.reason, temperature, LIMITS[joint-1])
        if self.store is not None:
            try:
                self.store.execute('INSERT OR IGNORE INTO thermal_fault (id,joint,temperature,reason) '
                                   'VALUES (1,?,?,?)', (*self.fault, self.reason))
                if self.stop_unconfirmed:
                    self.store.execute("UPDATE thermal_fault SET reason='stop-unconfirmed' WHERE id=1")
            except sqlite3.Error:
                self.storage_error = True
                self.logger.exception('Thermal fault retained in memory; persistent write failed')

    def lost_context(self):
        # After missing serial bytes, the next response could belong to a
        # different register read. Resume attribution at a new read header.
        self.sync_reads.clear()
        self.direct_reads.clear()

    def status(self, denied_opcode=None, magic=STATUS_MAGIC, fault=None):
        joint, temperature = fault or self.fault or (0, 0)
        flags = int(denied_opcode is not None) | (int(self.stop_unconfirmed) << 1) | (int(self.storage_error) << 2)
        payload = magic + bytes([flags, joint, temperature, denied_opcode or 0])
        return b'\xfe\xfe' + bytes([len(payload)+1]) + payload + b'\xfa'

    def sent(self, packet):
        if not packet.startswith(b'\xff\xff'):
            return
        joint = packet[2]
        self.direct_reads.pop(joint, None)
        if len(packet) == 8 and packet[4] == 2:
            self.direct_reads[joint] = (packet[5], packet[6], self.clock()+.35)

    def servo(self, packet):
        joint, code, data = packet[2], packet[4], packet[5:-1]
        if joint == 0xfe:
            self.sync_reads.clear()
            if code == 0x82 and len(data) >= 3:
                window = (data[0], data[1], self.clock()+.75)
                self.sync_reads.update((axis, window) for axis in data[2:] if 1 <= axis <= 6)
            return
        if not 1 <= joint <= 6:
            return
        # A status packet does not carry a register address. Correlate it to
        # a read of this ID and length. Discard ambiguous overlapping reads.
        if code == 2 and tuple(data) == self.direct_reads.get(joint, ())[:2]:
            return  # Echo of our direct register read.
        windows = set()
        now = self.clock()
        for pending in (self.sync_reads, self.direct_reads):
            window = pending.get(joint)
            if window is None:
                continue
            if now > window[2]:
                del pending[joint]
            elif window[1] == len(data):
                del pending[joint]
                windows.add(window[:2])
        if len(windows) == 1:
            address, size = windows.pop()
            if code:
                if code & 4:
                    self.servo_status(joint, code)
                return
            if address <= 65 < address + size:
                self.servo_status(joint, data[65-address])
            if address <= TEMPERATURE_REGISTER < address + size:
                self.observe(joint, data[TEMPERATURE_REGISTER-address])


class WatchedSerial:
    """One UART reader. Both native replies and direct jog transactions pass here."""
    def __init__(self, port, feedback):
        self.port = port
        self.feedback = feedback
        self.frames = Frames(servo_observer=feedback.servo, on_serial_gap=feedback.lost_context,
                             api_observer=self._native_feedback)
        self.guarding_request = False

    def __getattr__(self, name):
        return getattr(self.port, name)

    @contextmanager
    def guard_request(self, enabled):
        previous = self.guarding_request
        self.guarding_request = enabled
        try:
            yield
        finally:
            self.guarding_request = previous

    def _native_feedback(self, frame):
        if frame[3] == 0xe5 and len(frame[4:-1]) in (6, 7):
            for joint, value in enumerate(frame[4:10], 1):
                self.feedback.observe(joint, value, 'api')
        elif frame[3] == 0xe4 and len(frame[4:-1]) in (6, 7):
            for joint, value in enumerate(frame[4:10], 1):
                self.feedback.servo_status(joint, value)

    def _observe(self, data):
        self.frames.feed(data)

    def drain(self):
        # Consume the bytes already queued, including those left by a former
        # TCP client. Keep partial frames for the next read.
        remaining = self.port.in_waiting
        while remaining > 0:
            data = self.port.read(min(remaining, 2048))
            if not data:
                break
            self._observe(data)
            remaining -= len(data)

    def check(self):
        self.feedback.expire()
        if self.guarding_request and self.feedback.fault is not None:
            raise ThermalTrip('Servo J%d reported %d C; motion inhibited' % self.feedback.fault)

    def read(self, size):
        data = self.port.read(size)
        self._observe(data)
        return data

    def write(self, data):
        packet = bytes(data)
        if self.guarding_request and not (packet.startswith(b'\xff\xff') and packet[4] == 2):
            self.drain()
        try:
            self.check()
        except ThermalTrip as exc:
            if packet.startswith(b'\xff\xff') and packet[4:6] == b'\x03\x29':
                exc.unsent_goal_joint = packet[2]
            raise
        self.feedback.sent(packet)
        return self.port.write(data)
