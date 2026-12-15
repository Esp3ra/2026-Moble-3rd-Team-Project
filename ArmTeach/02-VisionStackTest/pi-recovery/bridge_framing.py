"""Length-framed transport helpers; no hardware access on import."""
import time


class Frames:
    def __init__(self,serial_logger=None,servo_observer=None,on_serial_gap=None,api_observer=None):
        self.buffer=bytearray()
        self.serial_logger=serial_logger
        self.servo_observer=servo_observer
        self.on_serial_gap=on_serial_gap
        self.api_observer=api_observer
        self.discarded_bytes=0

    def invalid(self,reason):
        if self.serial_logger is None and self.servo_observer is None: raise ValueError(reason)
        self.discarded_bytes+=1
        if self.on_serial_gap is not None:self.on_serial_gap()
        # Firmware occasionally prints a long ASCII diagnostic. Logging each
        # byte made a valid reply miss its deadline. Preserve the first bytes
        # and the total count without hundreds of synchronous log writes.
        if self.serial_logger is not None and self.discarded_bytes<=4:
            self.serial_logger.warning('serial framing: %s; discard 0x%02X',reason,self.buffer[0])
        del self.buffer[0]

    def feed(self,data):
        self.buffer.extend(data)
        result=[]
        while len(self.buffer)>=3:
            # ATOM also exposes valid Feetech servo-bus packets. They are not
            # FE FE API replies; skip the complete checksum-verified packet,
            # rather than logging each byte as corrupt serial input.
            if (self.serial_logger is not None or self.servo_observer is not None) and self.buffer[:2]==b'\xff\xff':
                if len(self.buffer)<4: break
                length=self.buffer[3]
                if not 2<=length<=250:
                    self.invalid('Invalid servo packet length'); continue
                size=length+4
                if len(self.buffer)<size: break
                packet=bytes(self.buffer[:size])
                if sum(packet[2:]) & 255 != 255:
                    self.invalid('Invalid servo packet checksum'); continue
                del self.buffer[:size]
                if self.serial_logger is not None:
                    self.serial_logger.debug('servo bus: %s',packet.hex(' '))
                if self.servo_observer is not None:
                    self.servo_observer(packet)
                continue
            if self.buffer[:2]!=b'\xfe\xfe':
                self.invalid('Invalid frame header'); continue
            length=self.buffer[2]
            if not 2<=length<=128:
                self.invalid('Invalid frame length'); continue
            size=length+3
            if len(self.buffer)<size: break
            frame=bytes(self.buffer[:size])
            if frame[-1]!=0xfa:
                self.invalid('Invalid frame footer'); continue
            del self.buffer[:size]
            if self.api_observer is not None:self.api_observer(frame)
            result.append(frame)
        return result


def read_reply(serial_port,command,logger,timeout=.75,accept_identical=False):
    parser=Frames(serial_logger=logger)
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        available=getattr(serial_port,'in_waiting',0)
        count=min(1024,available) if type(available) is int and available>0 else 1
        data=serial_port.read(count)
        if not data: continue
        for frame in parser.feed(data):
            if frame==bytes(command) and not accept_identical:
                logger.warning('discard serial echo: %s',frame.hex(' '))
                continue
            if frame[3]!=command[3]:
                logger.warning('discard stale opcode 0x%02X while awaiting 0x%02X: %s',frame[3],command[3],frame.hex(' '))
                continue
            if parser.discarded_bytes>4:
                logger.warning('serial framing: skipped %d diagnostic/noise bytes in this reply',parser.discarded_bytes)
            return frame
    raise TimeoutError('No matching serial reply for 0x%02X; command not retried'%command[3])
