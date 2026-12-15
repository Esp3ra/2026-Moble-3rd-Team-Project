"""Small coordinated teaching increments using volatile servo goals only.

Uses the same measured encoder convention and holding-offset rule as PJ1
manual jogging. No torque, EEPROM, calibration, or native trajectory writes.
The PC must additionally check the Cartesian path and live tool position.
"""
import time

POLARITY = (-1, -1, 1, -1, -1, -1)
LIMITS = ((-168,168),(-140,140),(-150,150),(-150,150),(-155,160),(-180,180))
COUNTS_PER_SECOND = .5 * 4096 / 360
# A one-count arrival barrier deadlocked on the real servo's static gap.
# Advance lagging axes along the finite path, but pause an axis that has
# physically run ahead. A stalled axis never pushes another farther forward.
# No feedback-error goals beyond the fixed endpoint. PC checks TCP height.
FINAL_RESPONSE_TIMEOUT = 3.
FINAL_ERROR = 2


class CoordinatedJog:
    def __init__(self, bus):
        self.bus = bus
        self.clock = time.monotonic
        self.active = False
        self.touched = set()

    def begin(self, expected, targets):
        if self.active or self.bus.active is not None:
            raise RuntimeError('Stop the previous motion before XY teaching')
        if len(expected) != 6 or len(targets) != 6 or any(type(x) is not int or not 0 <= x <= 4095 for x in expected+targets):
            raise ValueError('Invalid coordinated encoders')
        origins, goals, raw_goals, deltas, speeds = [], [], [], [], []
        sentinels = []
        for i in range(6):
            joint = i+1
            if self.bus.read(joint,33) != b'\x00':
                raise RuntimeError('Position mode required')
            phase = self.bus.read(joint,18)[0]
            scale = self.bus.read(joint,82)[0]
            minimum = self.bus.read(joint,83)[0]
            speed = minimum*(scale if phase & 4 else 1)
            # Read-only factory fields. Fine-speed mode has 50 command
            # units per physical speed unit on this hardware. Raw 1 is
            # below its first effective speed step, not 0.5 degree/s.
            if scale != 50 or minimum != 1 or speed not in (1,50):
                raise RuntimeError('Unverified servo speed scale/minimum')
            settings = self.bus.read(joint,40,8)
            feedback = self.bus.read(joint,56,13)
            if settings[0] != 1 or feedback[10] != 0:
                raise RuntimeError('Torque ON and stationary servos required')
            temp = feedback[7]
            if not 0 < temp < (70 if joint == 4 else 60):
                raise RuntimeError('Servo temperature outside experiment limit')
            origin = int.from_bytes(feedback[:2],'little')
            if not 0 <= origin <= 4095 or abs(origin-expected[i]) > 2:
                raise RuntimeError('Pose changed before XY command')
            raw_goal = int.from_bytes(settings[2:4],'little')
            sentinel = (raw_goal in (0,2048) and not phase & 8 and
                        settings[1] == 0 and settings[4:] == bytes(4))
            # Boot left command register 42 at 0 (captured 2026-11-17);
            # native STOP leaves 2048. Both are inactive ONLY with zero
            # acc/time/speed and phase BIT3 clear (speed 0 means stopped).
            # Preserve the real holding target in feedback 67:69, not the
            # zero-valued boot command and not the loaded actual position.
            # Using present position here discards the loaded servo's bias.
            # Vendor table: ftservo.github.io/ftservo-wiki/reference/parameter/memory-sts/
            effective_goal = int.from_bytes(feedback[11:13],'little')
            goal = effective_goal if sentinel else raw_goal
            if not 0 <= effective_goal <= 4095 or (not sentinel and abs(effective_goal-raw_goal)>2):
                raise RuntimeError('Servo J%d internal target is not settled (command=%d, internal=%d)'%
                                   (joint,raw_goal,effective_goal))
            if not 0 <= goal <= 4095 or abs(goal-origin) > 35:
                raise RuntimeError('Holding error exceeds 3 degrees')
            delta = targets[i]-origin
            if abs(delta) > 35:
                raise ValueError('XY joint increment exceeds 3 degrees')
            for position in (targets[i],goal+delta):
                angle = POLARITY[i]*(position-2048)*360/4096
                if not 0 <= position <= 4095 or not LIMITS[i][0] <= angle <= LIMITS[i][1]:
                    raise ValueError('XY joint limit')
            origins.append(origin); goals.append(goal); raw_goals.append(raw_goal)
            deltas.append(delta); sentinels.append(int(sentinel))
            speeds.append(speed)
        if not any(deltas):
            raise ValueError('XY goal has no encoder increment')
        self.origins, self.goals, self.deltas = origins, goals, deltas
        self.speeds = speeds
        self.last_goals = raw_goals
        self.increments = [0]*6
        self.stage_started = None
        self.endpoint_at = [None]*6
        self.credits = [0.]*6
        self.span = max(abs(x) for x in deltas)
        self.stage = 0
        self.budget = 0.
        self.stamp = self.clock()
        self.touched = set()
        self.active = True
        # Begin is read-only; the first explicit advance sends the first step.
        return b''.join(v.to_bytes(2,'big') for v in origins+goals)+bytes(sentinels)

    def advance(self):
        if not self.active:
            raise RuntimeError('No coordinated teaching motion')
        now = self.clock()
        elapsed = max(0.,min(now-self.stamp,.2))
        self.budget = min(self.span,self.budget+elapsed*COUNTS_PER_SECOND)
        self.credits = [min(1.,c+elapsed*COUNTS_PER_SECOND) for c in self.credits]
        self.stamp = now
        feedback = [self.bus.read(j,56,13) for j in range(1,7)]
        current = [int.from_bytes(f[:2],'little') for f in feedback]
        for i,value in enumerate(current):
            if not 0 < feedback[i][7] < (70 if i == 3 else 60):
                raise RuntimeError('Servo temperature outside experiment limit')
            lo,hi = sorted((self.origins[i],self.origins[i]+self.increments[i]))
            if not lo-4 <= value <= hi+4:
                raise RuntimeError('XY J%d encoder %d left interval %d..%d'%(i+1,value,lo-4,hi+4))
            if int.from_bytes(self.bus.read(i+1,42,2),'little') != self.last_goals[i]:
                raise RuntimeError('XY servo goal changed outside this controller')
        # The physical responses differ even under identical timed writes.
        # Ignore <=2-count axes for synchronization (already within the final
        # tolerance), and treat a nearly arrived axis as finished. Otherwise
        # one quantized tiny axis could deadlock all of the larger axes.
        progress = [max(0,(v-o)*(1 if d>=0 else -1))
                    for v,o,d in zip(current,self.origins,self.deltas)]
        fractions = [min(1.,p/abs(d)) for p,d in zip(progress,self.deltas)
                     if abs(d)>FINAL_ERROR and abs(d)-p>FINAL_ERROR]
        slowest = min(fractions) if fractions else 1.
        if self.stage < self.span and self.budget >= self.stage+1:
            self.stage += 1
        for i,delta in enumerate(self.deltas):
            planned = abs(round(delta*self.stage/self.span))
            distance = min(planned,abs(self.increments[i])+1)
            if distance <= abs(self.increments[i]) or self.credits[i]<1.:
                continue
            # Do not continue a fast axis while a loaded axis has not moved.
            # One-count allowance is for encoder quantization, NOT a further
            # command lookahead. A lagging axis can use its remaining nominal
            # goal to overcome its static gap, never an extra correction.
            if (abs(delta)>FINAL_ERROR and
                    progress[i] > slowest*abs(delta)+1.):
                continue
            increment = distance*(1 if delta>=0 else -1)
            goal = self.goals[i]+increment
            self._check_goal(i,goal,current[i])
            self.increments[i] = increment
            self.touched.add(i)  # Include lost ACKs in bounded STOP handling.
            self.last_goals[i] = goal
            self.credits[i] = 0.
            self.bus.write_goal(i+1,goal,self.speeds[i],1)
            if increment == delta:
                self.endpoint_at[i] = now
        complete = self.increments == self.deltas
        lagging = []
        for i,delta in enumerate(self.deltas):
            # Intermediate lag is expected with quantized/frictional motion.
            # Check overshoot against the finite endpoint, not a just-sent
            # intermediate setpoint. The encoder interval above still bounds
            # instantaneous motion to the requested progress plus four counts.
            error = self.origins[i]+self.deltas[i]-current[i]
            if abs(error) <= FINAL_ERROR:
                continue
            if delta and error*delta < 0:
                raise RuntimeError('XY J%d overshot its encoder target'%(i+1))
            lagging.append('J%d'%(i+1))
        exhausted = ['J%d'%(i+1) for i,d in enumerate(self.deltas)
                     if self.endpoint_at[i] is not None and
                     abs(self.origins[i]+d-current[i])>FINAL_ERROR and
                     now-self.endpoint_at[i]>=FINAL_RESPONSE_TIMEOUT]
        if exhausted:
            raise RuntimeError('XY %s did not reach the bounded final target; other axes paused'%','.join(exhausted))
        return (b''.join(v.to_bytes(2,'big') for v in current)+bytes([int(complete)])+
                bytes(6))

    def finish(self):
        if not self.active or self.increments != self.deltas:
            raise RuntimeError('Coordinated goal has not finished')
        if any(self.bus.read(i+1,66) != b'\x00' for i in self.touched):
            raise RuntimeError('Coordinated servo is still moving')
        if any(abs(self.bus.position(i+1)-(self.origins[i]+self.deltas[i]))>FINAL_ERROR
               for i in range(6)):
            raise RuntimeError('Coordinated encoders have not arrived')
        self.active = False
        self.touched.clear()

    @staticmethod
    def _check_goal(i,goal,current):
        angle = POLARITY[i]*(goal-2048)*360/4096
        if (not 0 <= goal <= 4095 or abs(goal-current)>35 or
                not LIMITS[i][0] <= angle <= LIMITS[i][1]):
            raise RuntimeError('XY correction exceeds holding/joint limit')

    def stop(self):
        if not self.active:
            return
        errors = []
        for i in sorted(self.touched):
            try:
                current = self.bus.position(i+1)
                sign = 1 if self.increments[i] >= 0 else -1
                progress = max(0,min(abs(self.increments[i]),sign*(current-self.origins[i])))
                # Cancel unfinished nominal progress and retain the initial
                # load bias. Never chase the stopped position with extra goals.
                self.bus.write_goal(i+1,self.goals[i]+sign*progress,self.speeds[i],1)
            except Exception as exc:
                errors.append('J%d: %s'%(i+1,exc))
        self.active = False
        self.touched.clear()
        if errors:
            raise RuntimeError('Coordinated STOP not acknowledged: '+'; '.join(errors))
