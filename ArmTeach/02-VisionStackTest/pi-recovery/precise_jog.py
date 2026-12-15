"""PJ1 extension: bounded, single-servo SRAM motion; no EEPROM/torque writes.

Framing FE FE length FE 'PJ1' command payload FA is local to this bridge.
Never forward this extension to the ATOM controller. All lengths/checksums
and the selected servo reply are checked. A lost motion ACK is never retried.
Servo register layout: manufacturer ftservo/FTServo_Arduino/src/SMS_STS.h.
"""
import time
from contextlib import nullcontext
from thermal_feedback import ThermalTrip

OP = 0xFE
MAGIC = b'PJ1'
POLARITY = (-1, -1, 1, -1, -1, -1)
LIMITS = ((-168,168),(-140,140),(-150,150),(-150,150),(-155,160),(-180,180))
# Read each selected servo's speed scale. Time pacing, not an unsupported
# sub-minimum raw speed, limits continuous nominal goals to 0.5 degree/s.
CONTINUOUS_DEGREES_PER_SECOND = .5
COUNTS_PER_SECOND = CONTINUOUS_DEGREES_PER_SECOND * 4096 / 360


def frame(command, payload=b''):
    body = bytes([OP])+MAGIC+bytes([command])+payload
    return b'\xfe\xfe'+bytes([len(body)+1])+body+b'\xfa'


class PreciseJog:
    def __init__(self, port, logger, recovery_context=nullcontext, check_feedback=None):
        self.port=port
        self.logger=logger
        self.recovery_context=recovery_context
        self.check_feedback=check_feedback
        self.active=None
        self.motion=None
        self.stream=None
        self.smooth_stream=None
        self.clock=time.monotonic
        self.stream_stamp=None
        self.stream_budget=0.
        self.motion_speed=None
        from coordinated_jog import CoordinatedJog
        self.group=CoordinatedJog(self)
        from j1_motion_profile import J1ProfileSession
        self.j1_profile=J1ProfileSession(self)

    @property
    def has_motion(self):
        return self.active is not None or self.group.active

    @property
    def needs_watchdog(self):
        return self.has_motion or self.j1_profile.armed

    def disconnect(self):
        with self.recovery_context():
            try:self.stop()
            finally:self.j1_profile.disable()

    def transaction(self,joint,operation,data,expected):
        body=bytes([joint,len(data)+2,operation])+bytes(data)
        packet=b'\xff\xff'+body+bytes([255-(sum(body)&255)])
        self.logger.info('direct servo TX: %s',packet.hex(' '))
        self.port.write(packet)
        self.port.flush()
        buf=bytearray()
        deadline=time.monotonic()+.35
        while time.monotonic()<deadline:
            buf.extend(self.port.read(1))
            while len(buf)>=4:
                if buf[:2]!=b'\xff\xff':
                    del buf[0]
                    continue
                length=buf[3]
                if not 2<=length<=250:
                    del buf[0]
                    continue
                if len(buf)<length+4:break
                reply=bytes(buf[:length+4]);del buf[:length+4]
                if reply==packet:continue
                if (sum(reply[2:])&255)!=255:raise RuntimeError('Servo checksum mismatch')
                if reply[2]!=joint:continue
                self.logger.info('direct servo RX: %s',reply.hex(' '))
                if reply[4]:raise RuntimeError('Servo %d reports error 0x%02x'%(joint,reply[4]))
                result=reply[5:-1]
                if len(result)!=expected:raise RuntimeError('Servo reply length mismatch')
                # Finish consuming this reply before STOP reads the same UART.
                if self.check_feedback is not None:self.check_feedback()
                return result
        raise TimeoutError('Servo response timeout; no retransmission')

    def read(self,joint,address,size=1):
        return self.transaction(joint,2,[address,size],size)

    def position(self,joint):
        result=int.from_bytes(self.read(joint,56,2),'little')
        if not 0<=result<=4095:raise RuntimeError('Servo encoder outside single-turn range')
        return result

    def write_goal(self,joint,target,speed,acc):
        # One atomic write. Never split the two position bytes: crossing a
        # byte boundary could otherwise temporarily command a large rotation.
        data=bytes([41,acc])+target.to_bytes(2,'little')+bytes(2)+speed.to_bytes(2,'little')
        return self.transaction(joint,3,data,0)

    def holding_goal(self,joint,current):
        """Use the actual holding target after boot/native STOP, not feedback.

        Recorded J2 failure 2026-11-17 14:49: actual=2554, held goal=2543.
        Rebasing to actual then writing 2553 removed most holding effort and
        moved the arm opposite the requested direction. No torque/PID writes.
        """
        phase=self.read(joint,18)[0]
        raw=int.from_bytes(self.read(joint,42,2),'little')
        sentinel=(raw in (0,2048) and not phase & 8 and
                  self.read(joint,41)==b'\x00' and self.read(joint,44,4)==bytes(4))
        internal=int.from_bytes(self.read(joint,67,2),'little')
        if not 0<=internal<=4095 or (not sentinel and abs(internal-raw)>2):
            raise RuntimeError('Internal holding target is not settled')
        goal=internal if sentinel else raw
        if not 0<=goal<=4095 or abs(goal-current)>35:
            raise RuntimeError('Holding error exceeds 3 degrees')
        scale=self.read(joint,82)[0];minimum=self.read(joint,83)[0]
        if scale!=50 or minimum!=1:
            raise RuntimeError('Unverified servo speed scale/minimum')
        self.motion_speed=minimum*(scale if phase & 4 else 1)
        self.logger.info('holding origin J%d: actual=%d command=%d internal=%d sentinel=%d raw_speed=%d',joint,current,raw,internal,sentinel,self.motion_speed)
        return goal

    def stop(self):
        with self.recovery_context():
            self._stop_motion()

    def _stop_motion(self):
        self.group.stop()
        if self.active is None:return
        joint=self.active
        current=self.position(joint)
        # Keep the pre-move holding error. Writing feedback as the goal removes
        # the effort holding a loaded joint and ratchets it down on every STOP.
        # Cancel only the unfinished increment, bounded to this one command.
        start,old_goal,delta=self.motion
        sign=1 if delta>0 else -1
        progress=max(0,min(abs(delta),(current-start)*sign))
        frozen=old_goal+sign*progress
        self.logger.info('precise stop J%d: actual=%d hold_goal=%d',joint,current,frozen)
        self.write_goal(joint,frozen,self.motion_speed,1)
        self._clear_single_motion()

    def _clear_single_motion(self):
        self.active=None
        self.motion=None
        self.stream=None
        self.smooth_stream=None
        self.stream_stamp=None
        self.stream_budget=0.
        self.motion_speed=None
        self.j1_profile.end_motion()

    def stream_goal(self,joint,sign,lead):
        """Sliding position lookahead. Never wait for each goal to settle.

        Clock advances the goal at 0.5 deg/s, with at most one initial encoder
        count. Feedback only bounds the lead; it does not determine velocity.
        A late packet cannot catch up a missed interval. Preserve the ORIGINAL
        holding offset rather than adding it again. SRAM position mode only.
        """
        if self.smooth_stream is not None:
            raise RuntimeError('Stop smooth motion before changing mode')
        if not 1<=joint<=6 or sign not in (-1,1) or not 1<=lead<=35:
            raise ValueError('Invalid continuous joint/direction/lookahead')
        if self.read(joint,40)!=b'\x01':raise RuntimeError('Torque is OFF; no automatic enable')
        current=self.position(joint)
        if self.stream is None:
            if self.active is not None:raise RuntimeError('Stop the previous joint before continuous motion')
            if self.read(joint,33)!=b'\x00':raise RuntimeError('Position mode required')
            if self.read(joint,66)!=b'\x00':raise RuntimeError('Selected servo has not stopped')
            old_goal=self.holding_goal(joint,current)
            origin=current
            previous=None
            budget=1. # One encoder count, not a full lookahead jump on press.
        else:
            stream_joint,stream_sign,stream_lead,origin,old_goal,previous=self.stream
            if (joint,sign,lead)!=(stream_joint,stream_sign,stream_lead):
                raise RuntimeError('Stop before changing continuous axis/direction/lookahead')
            if int.from_bytes(self.read(joint,42,2),'little')!=previous:
                raise RuntimeError('Continuous goal changed outside this controller')
            if sign*(current-(previous-(old_goal-origin)))>4:
                raise RuntimeError('Continuous joint exceeded the last bounded goal')
            # Cap each fresh interval. Even after a delayed network packet,
            # never spend accumulated wall time in a sudden catch-up move.
            budget=self.stream_budget+max(0.,min(self.clock()-self.stream_stamp,.2))*COUNTS_PER_SECOND
        progress=(current-origin)*sign
        if progress < -4:raise RuntimeError('Continuous joint moved in the opposite direction')
        # Ignore encoder jitter toward the old position; never reverse the
        # goal or repeatedly add the lookahead while actual position is stuck.
        distance=min(int(budget),max(0,progress)+lead)
        if previous is not None:distance=max(distance,(previous-old_goal)*sign)
        goal=old_goal+sign*distance
        if abs(goal-current-(old_goal-origin))>lead+4:
            raise RuntimeError('Continuous feedback lag exceeds lookahead')
        angle=POLARITY[joint-1]*(goal-2048)*360/4096
        lo,hi=LIMITS[joint-1]
        if not 0<=goal<=4095 or not lo<=angle<=hi:raise ValueError('Joint limit')
        self.active=joint
        self.motion=(origin,old_goal,sign*distance)  # STOP preserves initial holding effort.
        self.stream=(joint,sign,lead,origin,old_goal,goal)
        self.stream_stamp=self.clock()
        # Discard budget beyond the bounded lead; a stalled axis cannot bank
        # time and spend it when an obstruction/load suddenly disappears.
        self.stream_budget=float(distance)+(budget-int(budget))
        if goal!=previous:
            self.logger.info('continuous move J%d: actual=%d origin=%d old_goal=%d lead=%d servo_goal=%d',joint,current,origin,old_goal,lead,goal)
            self.write_goal(joint,goal,self.motion_speed,1)
        return b''.join(v.to_bytes(2,'big') for v in (current,origin,old_goal,goal))

    def smooth_goal(self,joint,sign,lead,limit):
        """Keep a bounded target ahead of feedback; let the servo pace motion.

        Unlike the 0.5 deg/s clock stream, do not make the servo arrive at tiny
        endpoints. Extend only after measured progress. No stalled-axis target
        accumulation, no intermediate STOP, no PID/EEPROM/mode/torque changes.
        limit=112 is the J2 <=10 degree comparison; zero is held continuous.
        """
        if (not 1<=joint<=6 or sign not in (-1,1) or lead!=56 or
                limit not in (0,112) or limit and joint!=2):
            raise ValueError('Invalid smooth joint/direction/bounded range')
        if self.stream is not None:
            raise RuntimeError('Stop timed motion before changing mode')
        if self.read(joint,40)!=b'\x01':
            raise RuntimeError('Torque is OFF; no automatic enable')
        current=self.position(joint)
        if self.smooth_stream is None:
            if self.active is not None:raise RuntimeError('Stop before smooth motion')
            if self.read(joint,33)!=b'\x00':raise RuntimeError('Position mode required')
            if self.read(joint,66)!=b'\x00':raise RuntimeError('Selected servo has not stopped')
            old_goal=self.holding_goal(joint,current)
            origin=current;previous=None
        else:
            old_joint,old_sign,old_lead,old_limit,origin,old_goal,previous=self.smooth_stream
            if (joint,sign,lead,limit)!=(old_joint,old_sign,old_lead,old_limit):
                raise RuntimeError('Stop before changing smooth axis/direction/range')
            if int.from_bytes(self.read(joint,42,2),'little')!=previous:
                raise RuntimeError('Smooth goal changed outside this controller')
            if sign*(current-(previous-(old_goal-origin)))>4:
                raise RuntimeError('Smooth joint exceeded the last bounded goal')
        progress=(current-origin)*sign
        if progress < -4:raise RuntimeError('Smooth joint moved in the opposite direction')
        distance=max(0,progress)+lead
        if limit:distance=min(distance,limit)
        if previous is not None:
            previous_distance=(previous-old_goal)*sign
            # Replenish before the endpoint; avoid rewriting on every count.
            if distance-previous_distance<8 and not (limit and distance==limit):distance=previous_distance
        goal=old_goal+sign*distance
        if abs(goal-current-(old_goal-origin))>lead+4:
            raise RuntimeError('Smooth feedback lag exceeds lookahead')
        angle=POLARITY[joint-1]*(goal-2048)*360/4096
        lo,hi=LIMITS[joint-1]
        if not 0<=goal<=4095 or not lo<=angle<=hi:raise ValueError('Joint limit')
        self.active=joint
        self.motion=(origin,old_goal,sign*distance)
        self.smooth_stream=(joint,sign,lead,limit,origin,old_goal,goal)
        if goal!=previous:
            self.logger.info('smooth move J%d: actual=%d origin=%d old_goal=%d lead=%d limit=%d servo_goal=%d',joint,current,origin,old_goal,lead,limit,goal)
            self.write_goal(joint,goal,self.motion_speed,1)
        return b''.join(v.to_bytes(2,'big') for v in (current,origin,old_goal,goal))+bytes([bool(limit and distance>=limit)])

    def handle(self,request):
        if request[3]!=OP or request[4:7]!=MAGIC:raise ValueError('Unknown bridge extension')
        command=request[7];data=request[8:-1]
        previous_joint, previous_motion, previous_speed = self.active, self.motion, self.motion_speed
        previous_increments = {i:self.group.increments[i] for i in self.group.touched}
        try:
            if self.group.active and command not in (0,2,3,5,7,9,10):
                raise RuntimeError('Stop XY teaching before another motion')
            if self.j1_profile.armed and command not in (0,2,3,4,5,7,17,19,20,21,22,23,24):
                raise RuntimeError('Close the J1 profile before another motion mode')
            if command==0 and not data:
                result=b'\x08' # preserved holding goals; no automatic click trim
            elif command==20 and not data:
                result=b'\x01'  # Opt-in J1 prepared P20 / matched bias / one tail speed write.
            elif command==21 and data in (b'\x00',b'\x01'):
                if data==b'\x01':result=bytes([self.j1_profile.begin()])
                else:
                    self.stop()
                    result=bytes([self.j1_profile.disable()])
            elif command==22 and not data:
                result=bytes([self.j1_profile.poll_ready()])
            elif command==23 and len(data)==3 and data[2] in (0,1):
                goal=self.j1_profile.start(int.from_bytes(data[:2],'big'),1 if data[2] else -1)
                result=b''.join(goal[key].to_bytes(2,'big') for key in ('start_encoder','requested_encoder',
                    'previous_encoder','effective_origin_encoder','sent_encoder','raw_speed_command'))
            elif command==24 and not data:
                result=bytes([self.j1_profile.advance()])
            elif command==17 and not data:
                result=b'\x04'  # Fixed goal plus explicit speed level and speed ACK.
            elif command==19 and not data:
                result=b'\x01'  # Feedback-replenished held smooth motion.
            elif command==18 and len(data)==5 and data[1] in (0,1):
                result=self.smooth_goal(data[0],1 if data[1] else -1,data[2],int.from_bytes(data[3:5],'big'))
            elif (command==1 and len(data)==4) or (command==16 and len(data)==5):
                if self.stream is not None or self.smooth_stream is not None:raise RuntimeError('Stop continuous motion before a click')
                joint=data[0]
                speed_level=data[4] if command==16 else 1
                if speed_level not in (1,2):raise ValueError('Invalid fixed-goal speed level')
                if command==16 and self.active is not None:
                    raise RuntimeError('Fixed-goal trial requires STOP before another goal')
                target=int.from_bytes(data[1:3],'big')
                sign=1 if data[3]==1 else -1
                if not 1<=joint<=6 or data[3] not in (0,1):raise ValueError('Invalid joint/direction')
                if self.active is not None and self.active!=joint:
                    raise RuntimeError('Stop the previous joint before changing axis')
                if self.read(joint,40)!=b'\x01':raise RuntimeError('Torque is OFF; no automatic enable')
                if self.read(joint,33)!=b'\x00':raise RuntimeError('Position mode required')
                start=self.position(joint)
                maximum=112 if command==16 else 35  # Trial: 9.844 degrees; legacy steps unchanged.
                if not 1<=(target-start)*sign<=maximum:
                    raise ValueError('Stale/different direction goal or outside bounded step')
                if self.read(joint,66)!=b'\x00':raise RuntimeError('Selected servo has not stopped')
                old_goal=self.holding_goal(joint,start)
                self.motion_speed*=speed_level
                delta=target-start
                servo_goal=old_goal+delta
                angle=POLARITY[joint-1]*(servo_goal-2048)*360/4096
                lo,hi=LIMITS[joint-1]
                if not 0<=servo_goal<=4095 or not lo<=angle<=hi:raise ValueError('Joint limit')
                self.motion=(start,old_goal,delta)
                self.active=joint # Set BEFORE write, including lost ACKs.
                self.logger.info('precise move J%d: actual=%d old_goal=%d delta=%d servo_goal=%d speed_level=%d raw_speed=%d',joint,start,old_goal,delta,servo_goal,speed_level,self.motion_speed)
                self.write_goal(joint,servo_goal,self.motion_speed,1)
                result=b''.join(v.to_bytes(2,'big') for v in (start,target,old_goal,servo_goal))
                if command==16:result+=self.motion_speed.to_bytes(2,'big')
            elif command==2 and not data:
                self.stop();result=b''
            elif command==3 and len(data)==1 and 1<=data[0]<=6:
                joint=data[0]
                result=self.position(joint).to_bytes(2,'big')+self.read(joint,66)+self.read(joint,40)
            elif command==4 and not data:
                if self.stream is not None or self.smooth_stream is not None:raise RuntimeError('Continuous motion requires STOP')
                if self.active is not None and self.read(self.active,66)!=b'\x00':
                    raise RuntimeError('Servo still moving; cannot finish')
                # A completed bounded move keeps its exact goal. No STOP or
                # replacement position is written, even when TCP later closes.
                self.active=None;self.motion=None;self.j1_profile.end_motion();result=b''
            elif command==5 and not data:
                result=b''.join(self.read(joint,40) for joint in range(1,7))
                if len(result)!=6 or any(v not in (0,1) for v in result):
                    raise RuntimeError('Invalid torque state')
            elif command==6 and len(data)==3 and data[1] in (0,1):
                result=self.stream_goal(data[0],1 if data[1] else -1,data[2])
            elif command==7 and not data:
                result=b'\x06'  # Physical progress gates; fixed finite endpoints.
            elif command==8 and len(data)==24:
                values=[int.from_bytes(data[i:i+2],'big') for i in range(0,24,2)]
                result=self.group.begin(values[:6],values[6:])
            elif command==9 and not data:
                result=self.group.advance()
            elif command==10 and not data:
                self.group.finish();result=b''
            else:raise ValueError('Invalid PJ1 request')
            return frame(command,b'\x00'+result)
        except ThermalTrip as exc:
            # The bridge invokes the existing selected-axis STOP once, outside
            # the guarded request so its recovery reads/writes can complete.
            joint = exc.unsent_goal_joint
            if joint is not None:
                if self.active == joint:
                    if previous_joint == joint:
                        self.motion, self.motion_speed = previous_motion, previous_speed
                    else:
                        self._clear_single_motion()
                axis = joint-1
                if axis in previous_increments:
                    self.group.increments[axis] = previous_increments[axis]
                else:
                    self.group.touched.discard(axis)
            raise
        except Exception as exc:
            self.logger.exception('precise jog rejected/stopped')
            try:self.stop()
            except Exception:self.logger.exception('single-servo STOP not acknowledged')
            try:
                with self.recovery_context():self.j1_profile.disable()
            except Exception as restore_error:
                self.logger.exception('J1 original P restoration not acknowledged')
                exc=RuntimeError(str(exc)+' / J1 P restore failed: '+str(restore_error))
            return frame(command,b'\x01'+str(exc).encode('utf-8')[:90])
