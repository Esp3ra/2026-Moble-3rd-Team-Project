"""One request / one framed reply. Never retry a robot command on timeout."""
import socket
import time
from pymycobot import MyCobot280Socket


class FramedMyCobotSocket(MyCobot280Socket):
    GUARD_STATUS = b'\xfe\xfe\x05\xfeTH2\xfa'
    def get_servo_temps_bulk(self):
        """Explicit name for the native E5 query in comparison diagnostics."""
        return super().get_servo_temps()

    def __init__(self, *args, **kwargs):
        self.reply_timeout = 1.0
        self._rx = bytearray()
        self.discarded_replies = 0
        self.connection_error = None
        self.raw_thermal_supported = False
        self.timed_thermal_supported = False
        self.raw_thermal_fault = None
        self.thermal_flags = 0
        super().__init__(*args, **kwargs)

    @property
    def thermal_warning(self):
        if self.raw_thermal_fault is None:
            return None
        joint, value = self.raw_thermal_fault
        extra = ''
        if self.thermal_flags & 2:extra += ' 정지 또는 유지 설정 복구 응답을 확인하지 못했습니다.'
        if self.thermal_flags & 4:extra += ' Pi에 기록을 저장하지 못했습니다.'
        detail = f'온도 응답 {value}°C' if 0 < value < 255 else '서보 경보 또는 온도 피드백 이상'
        return f'J{joint} {detail} · 보호 정지. 정상 온도와 서보 상태를 확인 중입니다.' + extra

    def _thermal_notice(self, frame, genre):
        if len(frame) != 12:
            raise ConnectionError('Pi 온도 감시 응답 길이 오류')
        flags, joint, value, opcode = frame[7:11]
        denied = flags & 1
        if (flags & ~7 or not 0 <= joint <= 6 or
                (joint == 0 and (value != 0 or flags)) or
                (joint and 0 < value < (70 if joint == 4 else 60)) or
                opcode != (genre if denied else 0)):
            raise ConnectionError('Pi 온도 감시 응답 내용 오류')
        self.raw_thermal_supported = True
        self.timed_thermal_supported = frame[3:7] == b'\xfeTH2'
        self.raw_thermal_fault = (joint, value) if joint else None
        self.thermal_flags = flags
        if denied:
            raise RuntimeError(self.thermal_warning)

    def enable_thermal_reports(self):
        with self.lock:
            self._write(self.GUARD_STATUS,'socket')
            try:
                self._read(0xfe, 'socket', expect_thermal=True)
                if not self.timed_thermal_supported:
                    raise ConnectionError('지속 온도 판정이 가능한 Pi 서버(v5.17)가 필요합니다.')
            except (OSError, RuntimeError) as exc:
                raise RuntimeError('Pi의 서보 온도 감시 응답을 확인하지 못했습니다. '
                                   f'Pi 서버 버전과 연결을 확인하세요. {exc}') from exc

    @property
    def connected(self):
        return self.sock is not None and self.sock.fileno() != -1

    def _ensure_connected(self):
        if not self.connected:
            reason = self.connection_error or '연결이 종료됐습니다.'
            raise ConnectionError(f'{reason} 장치 연결 버튼으로 다시 연결하세요.')

    def _write(self, command, method=None):
        # The SDK silently skips a write on a closed socket, then tries recv.
        # Keep the first failure instead of replacing it with WinError 10038.
        self._ensure_connected()
        try:
            return super()._write(command, method)
        except OSError as exc:
            self.connection_error = f'로봇 명령 전송 실패: {exc}'
            self.sock.close()
            raise

    def connect_socket(self):
        sock = socket.create_connection((self.SERVER_IP, self.SERVER_PORT), timeout=2.)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return sock

    def _mesg(self, genre, *args, **kwargs):
        self._ensure_connected()
        # The 280 server returns command ACKs even for SDK _async writes.
        # Consume them here; otherwise the next query sees a stale ACK.
        kwargs['_async'] = False
        return super()._mesg(genre, *args, **kwargs)

    def _precise(self, command, payload=b''):
        label='상공 연속 이동' if command in (25,26) else ('높이 고정 XY 제어' if command in (7,8,9,10) else '단일 관절 제어')
        body=b'\xfePJ1'+bytes([command])+payload
        request=b'\xfe\xfe'+bytes([len(body)+1])+body+b'\xfa'
        with self.lock:
            self._write(request,'socket')
            reply=self._read(0xfe,'socket')
        if len(reply)<10 or reply[4:8]!=b'PJ1'+bytes([command]):
            raise ConnectionError(label+' 서버 버전/응답이 맞지 않습니다.')
        if reply[8]!=0:raise RuntimeError(label+': '+reply[9:-1].decode('utf-8',errors='replace'))
        return reply[9:-1]

    def precise_version(self):
        if self._precise(0)!=b'\x08':raise RuntimeError('Pi 서버를 유지 목표 보존 제어 v8 지원판으로 갱신하세요.')
        return 8

    def smooth_session(self, enabled):
        value = bytes([int(enabled)])
        if self._precise(26, value) != value:
            raise ConnectionError('상공 이동 연결 감시 상태를 확인하지 못했습니다.')

    def coordinated_version(self):
        if self._precise(7)!=b'\x06':
            raise RuntimeError('Pi 서버에 높이 고정 XY6 제어 지원이 필요합니다.')
        return 6

    def coordinated_begin(self,start,target):
        from joint_encoder import POLARITY,DEGREES_PER_COUNT
        from robot import angles
        values=[round(2048+POLARITY[i]*q/DEGREES_PER_COUNT)
                for row in (angles(start),angles(target)) for i,q in enumerate(row)]
        if any(not 0<=v<=4095 for v in values):raise ValueError('XY 엔코더 범위 오류')
        result=self._precise(8,b''.join(v.to_bytes(2,'big') for v in values))
        if len(result)!=30 or any(v not in (0,1) for v in result[24:]):
            raise ConnectionError('XY 시작 응답 오류')
        words=[int.from_bytes(result[i:i+2],'big') for i in range(0,24,2)]
        if any(v>4095 for v in words) or any(abs(v-e)>2 for v,e in zip(words[:6],values[:6])):
            raise ConnectionError('XY 시작 위치 응답 불일치')
        return {'origin_encoders':words[:6],'holding_goals':words[6:],'native_stop_sentinels':list(result[24:])}

    def coordinated_advance(self):
        result=self._precise(9)
        if len(result)!=19 or result[12] not in (0,1):raise ConnectionError('XY 진행 응답 오류')
        values=[int.from_bytes(result[i:i+2],'big') for i in range(0,12,2)]
        if any(v>4095 for v in values):raise ConnectionError('XY 엔코더 응답 오류')
        correction=[int.from_bytes(result[i:i+1],'big',signed=True) for i in range(13,19)]
        if any(correction):raise ConnectionError('XY 추가 보정 목표가 감지됐습니다. 서버 버전을 확인하세요.')
        return {'encoders':values,'goal_sent':bool(result[12]),'correction_counts':correction}

    def coordinated_finish(self):
        if self._precise(10)!=b'':raise ConnectionError('XY 완료 응답 오류')
        return 1

    def manual_stream(self,*,joint_id,direction,lead):
        from joint_encoder import POLARITY,DEGREES_PER_COUNT,encoder_angle
        if type(joint_id) is not int or not 1<=joint_id<=6 or direction not in (0,1) or isinstance(lead,bool) or lead not in (.5,1.,1.5,2.,2.5,3.):
            raise ValueError('연속 관절 제어 범위 오류')
        sign=POLARITY[joint_id-1]*(1 if direction else -1)
        count=round(lead/DEGREES_PER_COUNT)
        result=self._precise(6,bytes([joint_id,int(sign>0),count]))
        if len(result)!=8:raise ConnectionError('연속 관절 응답 길이 오류')
        current,origin,old_goal,goal=[int.from_bytes(result[i:i+2],'big') for i in range(0,8,2)]
        if any(v>4095 for v in (current,origin,old_goal,goal)) or not -4<=sign*(goal-current-(old_goal-origin))<=count+4:
            raise ConnectionError('연속 관절 목표 불일치')
        self.last_stream_goal={'current':encoder_angle(joint_id-1,current),
                               'origin':encoder_angle(joint_id-1,origin),
                               'previous':encoder_angle(joint_id-1,old_goal),
                               'sent':encoder_angle(joint_id-1,goal)}
        return 1

    def are_servos_held(self):
        # Vendor is_all_servo_enable is documented as connection status; it
        # may remain 1 after RELEASE. Read actual torque enable (SRAM 40).
        # One network round trip; the Pi reads all six SRAM torque flags.
        values=self._precise(5)
        if len(values)!=6 or any(v not in (0,1) for v in values):
            raise ConnectionError('서보 실제 토크 상태 응답 오류')
        return int(all(values))

    def smooth_stream_version(self):
        if self._precise(19)!=b'\x01':
            raise RuntimeError('Pi 서버에 부드러운 연속 이동 지원이 필요합니다.')
        return 1

    def manual_smooth_stream(self,*,joint_id,direction,travel_limit=None):
        from joint_encoder import POLARITY,encoder_angle
        if (type(joint_id) is not int or not 1<=joint_id<=6 or direction not in (0,1) or
                travel_limit not in (None,10.) or travel_limit is not None and joint_id!=2):
            raise ValueError('부드러운 연속 이동 범위 오류')
        sign=POLARITY[joint_id-1]*(1 if direction else -1)
        limit=112 if travel_limit is not None else 0
        result=self._precise(18,bytes([joint_id,int(sign>0),56])+limit.to_bytes(2,'big'))
        if len(result)!=9 or result[8] not in (0,1):
            raise ConnectionError('부드러운 연속 이동 응답 오류')
        current,origin,old_goal,goal=[int.from_bytes(result[i:i+2],'big') for i in range(0,8,2)]
        progress=sign*(goal-old_goal)
        if (any(v>4095 for v in (current,origin,old_goal,goal)) or
                not -4<=sign*(goal-current-(old_goal-origin))<=60 or
                progress<1 or limit and progress>limit or
                bool(result[8])!=bool(limit and progress==limit)):
            raise ConnectionError('부드러운 연속 이동 목표 불일치')
        self.last_stream_goal={'current':encoder_angle(joint_id-1,current),
                               'origin':encoder_angle(joint_id-1,origin),
                               'previous':encoder_angle(joint_id-1,old_goal),
                               'sent':encoder_angle(joint_id-1,goal),
                               'limit_goal_sent':bool(result[8])}
        return 1

    def manual_step(self,targets,speed,*,joint_id,direction):
        return self._manual_target(1,targets,speed,joint_id=joint_id,direction=direction)

    def smooth_trial_version(self):
        if self._precise(17)!=b'\x04':
            raise RuntimeError('Pi 서버에 속도 단계 고정 목표 v4 지원이 필요합니다.')
        return 4

    def manual_smooth_trial(self,targets,speed,*,joint_id,direction):
        return self._manual_target(16,targets,speed,joint_id=joint_id,direction=direction)

    def j1_profile_version(self):
        if self._precise(20)!=b'\x01':
            raise RuntimeError('Pi 서버에 J1 방향 보정·감속 모드 지원이 필요합니다.')
        return 1

    def _j1_profile_flags(self,command,payload=b''):
        result=self._precise(command,payload)
        if len(result)!=1 or result[0] not in (0,1,3,7):
            raise ConnectionError('J1 개선 모드 상태 응답 오류')
        return result[0]

    def j1_profile_enable(self):
        if self._j1_profile_flags(21,b'\x01')!=1:
            raise ConnectionError('J1 준비 시작 응답 오류')
        return 1

    def j1_profile_disable(self):
        if self._j1_profile_flags(21,b'\x00')!=0:
            raise ConnectionError('J1 원래 설정 복구 응답 오류')
        return 1

    def j1_profile_status(self):
        return self._j1_profile_flags(22)

    def j1_profile_advance(self):
        return self._j1_profile_flags(24)

    def manual_j1_profile_trial(self,targets,speed,*,joint_id,direction):
        if joint_id!=1 or type(speed) is not int or speed!=2 or direction not in (0,1):
            raise ValueError('J1 개선 모드는 J1 속도2만 지원합니다.')
        from joint_encoder import POLARITY,DEGREES_PER_COUNT,encoder_angle
        target=round(2048+POLARITY[0]*targets[0]/DEGREES_PER_COUNT)
        sign=POLARITY[0]*(1 if direction else -1)
        result=self._precise(23,target.to_bytes(2,'big')+bytes([int(sign>0)]))
        if len(result)!=12:raise ConnectionError('J1 개선 목표 응답 길이 오류')
        start,requested,old,effective,sent,raw_speed=[int.from_bytes(result[i:i+2],'big') for i in range(0,12,2)]
        if (requested!=target or sent-effective!=requested-start or raw_speed!=100 or
                not 1<=abs(old-start)<=8 or effective-start!=sign*abs(old-start)):
            raise ConnectionError('J1 방향 보정 목표 불일치')
        self.last_manual_goal={'start':encoder_angle(0,start),'previous':encoder_angle(0,effective),
            'original_previous':encoder_angle(0,old),'sent':encoder_angle(0,sent),
            'speed_level':2,'raw_speed_command':100,'acceleration_command':1,
            'j1_direction_matched_profile':True,'matched_bias_counts':effective-start}
        return 1

    def _manual_target(self,command,targets,speed,*,joint_id,direction):
        from joint_encoder import POLARITY,DEGREES_PER_COUNT
        if (type(speed) is not int or speed not in ((1,2) if command==16 else (1,)) or
                type(joint_id) is not int or not 1<=joint_id<=6 or direction not in (0,1)):
            raise ValueError('단일 관절 목표 범위 오류')
        target=round(2048+POLARITY[joint_id-1]*targets[joint_id-1]/DEGREES_PER_COUNT)
        sign=POLARITY[joint_id-1]*(1 if direction else -1)
        payload=bytes([joint_id])+target.to_bytes(2,'big')+bytes([int(sign>0)])
        if command==16:payload+=bytes([speed])
        result=self._precise(command,payload)
        if len(result)!=(10 if command==16 else 8):raise ConnectionError('단일 관절 목표 응답 길이 오류')
        start,requested,old_goal,servo_goal=[int.from_bytes(result[i:i+2],'big') for i in range(0,8,2)]
        if requested!=target or servo_goal-old_goal!=requested-start:
            raise ConnectionError('단일 관절 목표 불일치')
        from joint_encoder import encoder_angle
        self.last_manual_goal={'start':encoder_angle(joint_id-1,start),
                              'previous':encoder_angle(joint_id-1,old_goal),
                              'sent':encoder_angle(joint_id-1,servo_goal)}
        if command==16:
            raw_speed=int.from_bytes(result[8:10],'big')
            if raw_speed not in (speed,50*speed):raise ConnectionError('단일 관절 속도 응답 불일치')
            self.last_manual_goal.update(speed_level=speed,raw_speed_command=raw_speed,acceleration_command=1)
        return 1

    def precise_stop(self):
        if self._precise(2)!=b'':raise ConnectionError('단일 관절 정지 응답 오류')
        return 1

    def precise_finish(self):
        if self._precise(4)!=b'':raise ConnectionError('단일 관절 완료 응답 오류')
        return 1

    def precise_state(self,joint):
        result=self._precise(3,bytes([joint]))
        if len(result)!=4 or result[2] not in (0,1) or result[3] not in (0,1):
            raise ConnectionError('단일 관절 상태 응답 오류')
        return {'encoder':int.from_bytes(result[:2],'big'),'moving':result[2],'enabled':result[3]}

    def _read(self, genre, method=None, **kwargs):
        self._ensure_connected()
        deadline = time.monotonic() + self.reply_timeout
        try:
            while True:
                while len(self._rx) >= 3:
                    if self._rx[:2] != b'\xfe\xfe':
                        raise ConnectionError('잘못된 로봇 응답 헤더')
                    length = self._rx[2]
                    if not 2 <= length <= 128:
                        raise ConnectionError('잘못된 로봇 응답 길이')
                    total = length + 3
                    if len(self._rx) < total:
                        break
                    frame = bytes(self._rx[:total]); del self._rx[:total]
                    if frame[-1] != 0xfa:
                        raise ConnectionError('잘못된 로봇 응답 끝 표시')
                    if frame[3:7] in (b'\xfeTH1', b'\xfeTH2'):
                        self._thermal_notice(frame, genre)
                        if kwargs.get('expect_thermal'):
                            return frame
                        continue
                    if kwargs.get('expect_thermal'):
                        raise ConnectionError('Pi 서버의 서보 온도 감시 버전이 맞지 않습니다.')
                    if frame[3] == genre:
                        return frame
                    self.discarded_replies += 1
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('로봇 응답 지연: 재전송 없이 연결을 닫았습니다. 다시 연결하세요.')
                self.sock.settimeout(remaining)
                chunk = self.sock.recv(1024)
                if not chunk:
                    raise ConnectionError('로봇 제어 연결이 끊겼습니다.')
                self._rx.extend(chunk)
        except (OSError, ConnectionError) as exc:
            # After a lost reply, a late same-opcode response cannot safely be
            # attributed to another request. Fail closed until reconnect.
            if isinstance(exc, TimeoutError):
                self.connection_error = f'로봇 응답 시간 초과 ({self.reply_timeout:g}초, 명령 0x{genre:02X}).'
            else:
                self.connection_error = f'로봇 통신 종료: {exc}'
            self.sock.close()
            raise ConnectionError(self.connection_error + ' 재전송 없이 연결을 닫았습니다.') from exc
