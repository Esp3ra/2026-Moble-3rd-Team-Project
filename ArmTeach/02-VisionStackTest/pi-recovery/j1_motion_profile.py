"""Opt-in J1 lab profile verified at the upright 2026-11-18 posture.

P20 is temporary SRAM state. No torque enable, EEPROM unlock, other-axis
write, target replenishment or automatic retry is permitted here.
"""

UPRIGHT = (2014, 2038, 1995, 1126, 1553)
CONFIG = {18:4, 21:20, 22:20, 23:0, 26:3, 27:3, 33:0, 40:1, 55:1}


def byte(jog, joint, address):
    data = jog.read(joint, address)
    if len(data) != 1:
        raise RuntimeError('Invalid J1 profile register reply')
    return data[0]


def word(jog, joint, address):
    data = jog.read(joint, address, 2)
    if len(data) != 2:
        raise RuntimeError('Invalid J1 profile word reply')
    return int.from_bytes(data, 'little')


def send_matched_goal(jog, target, sign):
    """One <=112-count J1 goal with the measured holding bias direction."""
    if type(target) is not int or not 0 <= target <= 4095 or type(sign) is not int or sign not in (-1, 1):
        raise ValueError('Invalid J1 target/direction')
    if jog.active is not None or jog.stream is not None or jog.smooth_stream is not None or jog.group.active:
        raise RuntimeError('Another motion is active')
    if any(byte(jog, 1, a) != v for a, v in CONFIG.items()):
        raise RuntimeError('J1 diagnostic configuration does not match')
    for joint, reference in enumerate(UPRIGHT, 2):
        if abs(jog.position(joint) - reference) > 22:
            raise RuntimeError('Outside the verified upright comparison posture')
    start = jog.position(1)
    delta = target - start
    if not 110 <= delta * sign <= 112 or byte(jog, 1, 66) != 0:
        raise RuntimeError('Stale target or J1 not stationary')
    old_goal = jog.holding_goal(1, start)
    old_offset = old_goal - start
    if not 1 <= abs(old_offset) <= 8:
        raise RuntimeError('Holding error is outside the observed 1..8-count comparison range')
    matched_offset = sign * abs(old_offset)
    effective_origin = start + matched_offset
    sent = target + matched_offset
    if not 0 <= sent <= 4095 or not -168 <= -(sent - 2048) * 360 / 4096 <= 168:
        raise RuntimeError('Joint limit')
    jog.motion_speed *= 2
    jog.motion = (start, effective_origin, delta)
    jog.active = 1  # Retain STOP context even if the write ACK is lost.
    jog.write_goal(1, sent, jog.motion_speed, 1)
    return {'start_encoder':start, 'requested_encoder':target, 'previous_encoder':old_goal,
            'effective_origin_encoder':effective_origin, 'sent_encoder':sent,
            'raw_speed_command':jog.motion_speed, 'old_holding_offset_counts':old_offset,
            'matched_holding_offset_counts':matched_offset, 'direction_matched_J1_diagnostic':True}


def reduce_tail_speed(jog, expected_goal):
    """One speed-only write 100->50; preserve position and STOP bias."""
    if type(expected_goal) is not int or not 0 <= expected_goal <= 4095:
        raise ValueError('Invalid tail comparison goal')
    if (jog.active != 1 or jog.motion is None or jog.motion_speed != 100 or
            jog.stream is not None or jog.smooth_stream is not None or jog.group.active):
        raise RuntimeError('Tail speed change requires the active J1 speed2 trial')
    moving = byte(jog, 1, 66)
    if moving == 0:
        return {'applied':False, 'reason':'already stopped'}
    if moving != 1:
        raise RuntimeError('Invalid J1 moving status')
    if any(byte(jog, 1, a) != v for a, v in ((18,4), (33,0), (40,1), (55,1))):
        raise RuntimeError('J1 mode/torque/lock changed before tail reduction')
    goal = word(jog, 1, 42)
    speed = word(jog, 1, 46)
    if goal != expected_goal or speed != 100:
        raise RuntimeError('Active goal/speed changed before tail reduction')
    jog.motion_speed = 50  # A lost ACK must not restore the higher STOP speed.
    jog.transaction(1, 3, bytes([46,50,0]), 0)
    readback, final_goal = word(jog, 1, 46), word(jog, 1, 42)
    if readback != 50 or final_goal != goal:
        raise RuntimeError('Tail reduction readback mismatch')
    return {'applied':True, 'old_raw_speed':100, 'new_raw_speed':50,
            'goal_before':goal, 'goal_after':final_goal, 'position_write_count':0}


class J1ProfileSession:
    """Prepare once, move on a fresh button press, restore explicitly/on close."""
    def __init__(self, jog):
        self.jog = jog
        self.original = None
        self.ready = False
        self.goal = None
        self.tail_attempted = False
        self.tail_applied = False

    @property
    def armed(self):
        # Marked before P write; uncertain ACK still requires restoration.
        return self.original is not None

    def flags(self):
        return int(self.armed) | (int(self.ready) << 1) | (int(self.tail_applied) << 2)

    def _health(self):
        started = self.jog.clock()
        positions = []
        moving = []
        for joint in range(1, 7):
            raw = self.jog.read(joint, 56, 15)
            if len(raw) != 15:
                raise RuntimeError('Invalid J1 preparation feedback')
            position = int.from_bytes(raw[:2], 'little')
            if (not 0 <= position <= 4095 or raw[10] not in (0,1) or raw[9] != 0 or
                    raw[7] >= (70 if joint == 4 else 60) or byte(self.jog, joint, 40) != 1):
                raise RuntimeError('J1 profile temperature/servo/torque fault')
            positions.append(position)
            moving.append(raw[10])
        if self.jog.clock() - started > .8:
            raise RuntimeError('J1 profile feedback too slow')
        return positions, moving

    def _write_p(self, value):
        if value not in (15,20) or byte(self.jog, 1, 55) != 1:
            raise RuntimeError('J1 P write refused; EEPROM lock must remain 1')
        self.jog.transaction(1, 3, bytes([21,value]), 0)
        if byte(self.jog, 1, 21) != value or byte(self.jog, 1, 55) != 1:
            raise RuntimeError('J1 P readback failed')

    def begin(self):
        if self.armed or self.jog.has_motion:
            raise RuntimeError('Stop and close the previous J1 profile first')
        expected = dict(CONFIG)
        expected[21] = 15
        if any(byte(self.jog, 1, a) != v for a, v in expected.items()):
            raise RuntimeError('Expected original J1 settings before preparation')
        origin, moving = self._health()
        if any(moving) or any(abs(a-b) > 22 for a, b in zip(origin[1:], UPRIGHT)):
            raise RuntimeError('J1 comparison requires the verified stationary upright posture')
        holding = self.jog.holding_goal(1, origin[0])
        if abs(holding-origin[0]) > 16:
            raise RuntimeError('Initial holding error exceeds preparation limit')
        self.origin = origin
        self.holding = holding
        self.prepared_at = self.jog.clock()
        self.stable_at = self.prepared_at
        self.last_encoder = origin[0]
        self.original = 15
        self.ready = False
        self._write_p(20)
        return self.flags()

    def poll_ready(self):
        if not self.armed:
            return 0
        positions, moving = self._health()
        if any(abs(a-b) > 5 for a, b in zip(positions[1:], self.origin[1:])):
            raise RuntimeError('Unselected joint moved during J1 profile')
        if not self.ready:
            if not min(self.origin[0],self.holding)-4 <= positions[0] <= max(self.origin[0],self.holding)+4:
                raise RuntimeError('J1 moved outside its preparation envelope')
            if any(moving) or abs(positions[0]-self.last_encoder) > 1:
                self.stable_at = self.jog.clock()
            self.last_encoder = positions[0]
            self.ready = self.jog.clock()-self.prepared_at >= 3 and self.jog.clock()-self.stable_at >= .6
        return self.flags()

    def start(self, target, sign):
        if not self.ready or not self.armed:
            raise RuntimeError('Prepare J1 profile before pressing a direction')
        positions, moving = self._health()
        if any(moving) or any(abs(a-b) > 5 for a, b in zip(positions[1:], self.origin[1:])):
            raise RuntimeError('J1 profile baseline changed before movement')
        self.goal = None
        self.tail_attempted = self.tail_applied = False
        self.goal = send_matched_goal(self.jog, target, sign)
        return self.goal

    def advance(self):
        if not self.armed or not self.ready:
            raise RuntimeError('J1 profile is no longer ready')
        if self.jog.active != 1 or self.goal is None:
            return self.flags()
        positions, moving = self._health()
        g = self.goal
        if any(abs(a-b) > 5 for a, b in zip(positions[1:], self.origin[1:])):
            raise RuntimeError('Unselected joint moved during J1 profile')
        if not min(g['start_encoder'],g['requested_encoder'])-4 <= positions[0] <= max(g['start_encoder'],g['requested_encoder'])+4:
            raise RuntimeError('J1 left its bounded profile path')
        sign = 1 if g['requested_encoder'] > g['start_encoder'] else -1
        remaining = (g['requested_encoder']-positions[0])*sign
        if not self.tail_attempted and moving[0] and 0 < remaining <= 52:
            self.tail_attempted = True
            result = reduce_tail_speed(self.jog, g['sent_encoder'])
            self.tail_applied = result['applied']
        return self.flags()

    def end_motion(self):
        self.goal = None

    def disable(self):
        if not self.armed:
            return 0
        self.ready = False
        self._write_p(self.original)
        self.original = None
        self.goal = None
        self.tail_attempted = self.tail_applied = False
        return 0
