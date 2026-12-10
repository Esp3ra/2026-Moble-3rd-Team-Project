"""Correlate read-only MyCobot280 replies without adding serial writes.

The pinned SDK stops reading at the first frame, even for another command or
joint. Keep its three empty-read retries and parser, but discard unrelated
frames within the existing read budget. Mutation acknowledgements are untouched.
"""
import json
import logging
import time


LOG = logging.getLogger('mobot.arm.query_transport')


QUERY_CODES = (
    'GET_REFERENCE_FRAME', 'GET_END_TYPE', 'GET_FRESH_MODE', 'GET_ERROR_INFO',
    'IS_MOVING', 'IS_GRIPPER_MOVING', 'IS_ALL_SERVO_ENABLE', 'IS_SERVO_ENABLE',
    'GET_ANGLES', 'GET_COORDS', 'GET_GRIPPER_VALUE',
)
SDK_CALL_TIMEOUT_SECONDS = 2.0
SDK_READ_TIMEOUT_SECONDS = .5


def log_mismatch(event):
    LOG.warning('ARM_QUERY_FRAME_MISMATCH %s', json.dumps(event, separators=(',', ':'), allow_nan=False))


class QueryTransport:
    def __init__(self, sdk, protocol, clock=time.monotonic, on_mismatch=None):
        self.sdk, self.clock = sdk, clock
        self.on_mismatch = log_mismatch if on_mismatch is None else on_mismatch
        self.query_codes = frozenset(getattr(protocol, name) for name in QUERY_CODES)
        self.servo_code = protocol.IS_SERVO_ENABLE
        self.original_res, self.original_read = sdk._res, sdk._read
        self.context = None
        self.last_mismatches = []

    def res(self, real_command, has_reply, genre):
        if genre not in self.query_codes:
            return self.original_res(real_command, has_reply, genre)
        joint = None
        if genre == self.servo_code:
            request = self.sdk._flatten(real_command)
            if (len(request) != 6 or list(request[:2]) != [254, 254]
                    or request[2] != 3 or request[3] != genre or request[-1] != 250
                    or type(request[4]) is not int or not 1 <= request[4] <= 6):
                raise ValueError('관절 상태 조회 요청 형식을 확인할 수 없습니다.')
            joint = request[4]
        previous = self.context
        self.last_mismatches = []
        self.context = dict(opcode=genre, joint=joint, started=self.clock(), discarded=0)
        try:
            result = self.original_res(real_command, has_reply, genre)
            self.check_deadline()
            return result
        finally:
            self.context = previous

    def check_deadline(self):
        if self.clock() >= self.context['started']+SDK_CALL_TIMEOUT_SECONDS:
            raise TimeoutError('장치 조회 응답 구분 시간이 초과됐습니다.')

    def read(self, genre, *args, **kwargs):
        context = self.context
        if context is None or genre != context['opcode']:
            return self.original_read(genre, *args, **kwargs)
        # MyCobot280 3.9.9 _res calls _read(genre). Do not guess a changed SDK
        # positional signature or apply serial framing to socket/CRC readers.
        if args or kwargs.get('method') is not None or kwargs.get('_class') is not None:
            raise ValueError('지원하지 않는 SDK 조회 읽기 형식입니다.')
        timeout = kwargs.get('timeout')
        budget = SDK_READ_TIMEOUT_SECONDS if timeout is None else min(float(timeout), SDK_READ_TIMEOUT_SECONDS)
        deadline = min(self.clock()+budget, context['started']+SDK_CALL_TIMEOUT_SECONDS)
        while True:
            self.check_deadline()
            remaining = deadline-self.clock()
            if remaining <= 0:
                return b''
            options = dict(kwargs, timeout=remaining)
            data = self.original_read(genre, **options)
            self.check_deadline()
            if data is None or (type(data) in (bytes, bytearray) and not data):
                return data  # Leave empty-read retries entirely to the SDK.
            numeric = type(data) in (bytes, bytearray)
            length = len(data) if numeric else 0
            header = numeric and length >= 4 and data[:2] == b'\xfe\xfe'
            received = data[3] if header else None
            declared = data[2] if header else None
            frame = header and length >= 5 and length == declared+3 and data[-1] == 250
            received_joint = data[4] if frame and received == self.servo_code and length == 7 else None
            if (frame and received == genre
                    and (context['joint'] is None or received_joint == context['joint'])):
                return data
            context['discarded'] += 1
            if len(self.last_mismatches) < 8:
                # Only numeric envelope metadata, never arbitrary payloads,
                # credentials, object reprs or unsolicited device text.
                event = dict(requested_opcode=genre, received_opcode=received,
                             frame_length=length, declared_length=declared,
                             requested_joint=context['joint'], received_joint=received_joint,
                             discarded=context['discarded'],
                             elapsed_ms=round((self.clock()-context['started'])*1000, 3))
                self.last_mismatches.append(event)
                if self.on_mismatch is not None:
                    self.on_mismatch(dict(event))


def install_query_transport(sdk, protocol=None, clock=time.monotonic, on_mismatch=None):
    """Install on one exclusive SDK instance; construction performs no I/O."""
    installed = getattr(sdk, '_mobot_query_transport', None)
    if installed is not None:
        return installed
    if protocol is None:
        from pymycobot.common import ProtocolCode
        protocol = ProtocolCode
    transport = QueryTransport(sdk, protocol, clock, on_mismatch)
    sdk._res, sdk._read = transport.res, transport.read
    sdk._mobot_query_transport = transport
    return transport
