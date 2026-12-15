"""Opt-in, temporary single-joint manufacturer precision-setting experiment.

No GUI connection may be open. Default execution is read-only. This is not
part of app startup and never persists settings or enables torque.
Manufacturer: https://docs.elephantrobotics.com/docs/mycobot_280_jn_en/3-FunctionsAndApplications/5.BasicFunction/5.6-RobotPrecisionControl/
"""
import argparse
from datetime import datetime
import json
from pathlib import Path
import time

from joint_encoder import DEGREES_PER_COUNT, POLARITY, encoder_angle


class DirectSerialClient:
    """Diagnostic-only adapter: use a sole UART owner and no ATOM setter.

    The native SET_SERVO_DATA was observed unlocking EEPROM implicitly.
    This adapter permits only the selected J1, J2 or J4 register 23 values 0/4
    and deadbands 26/27 values 1/3, plus explicit J1 P21 values 15/20,
    with lock 55 == 1. Axis/parameter changes
    require explicit selection; this adapter is never part of GUI startup.
    Existing verified PJ1 v8 handles the one-axis goal and its STOP.
    """
    nonpersistent_precision_write = True

    def __init__(self, device, logger, joint=2):
        if joint not in (1, 2, 4):
            raise ValueError('Only J1, J2 or J4 single-axis diagnostics are implemented')
        self.joint = joint
        import serial
        from precise_jog import PreciseJog
        self.port = serial.Serial(device, 1000000, timeout=.01, exclusive=True)
        self.logger = logger
        self.jog = PreciseJog(self.port, logger)
        self.port.reset_input_buffer()

    @property
    def connected(self): return self.port.is_open

    def _command(self, number, data=b''):
        from precise_jog import frame
        result = self.jog.handle(frame(number, data))
        if result[8]:
            raise RuntimeError(result[9:-1].decode('utf-8', errors='replace'))
        return result[9:-1]

    def precise_version(self): return self._command(0)[0]

    def get_servo_data(self, joint, address):
        return self.jog.read(joint, address)[0]

    def set_servo_data(self, joint, address, value):
        allowed = {23: (0, 4), 26: (1, 3), 27: (1, 3)}
        if self.joint==1:allowed[21]=(15,20)  # Explicit diagnostic only; no GUI caller.
        if joint != self.joint or address not in allowed or value not in allowed[address]:
            raise ValueError('Only the selected joint precision setting is writable')
        if self.jog.read(joint, 55) != b'\x01':
            raise RuntimeError('EEPROM lock is not 1; no write/unlock attempted')
        self.jog.transaction(joint, 3, bytes([address, value]), 0)

    def precise_state(self, joint):
        data = self._command(3, bytes([joint]))
        if len(data) != 4 or data[2] not in (0, 1) or data[3] not in (0, 1):
            raise RuntimeError('Invalid direct state')
        return {'encoder': int.from_bytes(data[:2], 'big'), 'moving': data[2], 'enabled': data[3]}

    def get_servo_temps(self): return [self.get_servo_data(j, 63) for j in range(1, 7)]
    def get_servo_status(self): return [self.get_servo_data(j, 65) for j in range(1, 7)]

    def get_error_information(self):
        from bridge_framing import read_reply
        command = bytes.fromhex('fe fe 02 07 fa')
        self.logger.info('native read-only TX: %s', command.hex(' '))
        self.port.write(command)
        self.port.flush()
        data = read_reply(self.port, command, self.logger)
        if len(data) != 7: raise RuntimeError('Invalid controller error response')
        return int.from_bytes(data[4:6], 'big')

    def manual_step(self, angles, speed, *, joint_id, direction):
        if joint_id != self.joint or direction not in (-1, 1) or speed != 1:
            raise ValueError('Diagnostic motion is restricted to the selected joint at speed 1')
        index = joint_id - 1
        target = round(2048 + POLARITY[index] * angles[index] / DEGREES_PER_COUNT)
        sign = POLARITY[index] * direction
        data = self._command(1, bytes([joint_id]) + target.to_bytes(2, 'big')
                             + bytes([int(sign > 0)]))
        if len(data) != 8: raise RuntimeError('Invalid motion response')
        values = [int.from_bytes(data[i:i+2], 'big') for i in range(0, 8, 2)]
        if values[1] != target or values[3] - values[2] != values[1] - values[0]:
            raise RuntimeError('Motion endpoint mismatch')
        self.last_manual_goal = dict(zip(('start', 'requested', 'previous', 'sent'),
                                        [encoder_angle(index, count) for count in values]))

    def precise_finish(self): self._command(4)
    def precise_stop(self): self._command(2)

    def manual_fixed_goal(self, target_encoder, direction, step_degrees=5,speed_level=2):
        """J1 comparison only: one bounded target at verified speed level 1/2."""
        if type(speed_level) is not int or speed_level not in (1,2):
            raise ValueError('Only verified speed levels 1/2 are allowed')
        if type(step_degrees) is not int or step_degrees not in (5,10):
            raise ValueError('Only explicit 5/10-degree J1 diagnostics are allowed')
        if self.joint != 1 or type(direction) is not int or direction not in (-1,1):
            raise ValueError('Fixed-goal diagnostic is restricted to J1')
        if type(target_encoder) is not int or not 0<=target_encoder<=4095:
            raise ValueError('Invalid J1 target encoder')
        if self._command(17)!=b'\x04':raise RuntimeError('Fixed-goal v4 required')
        current=self.precise_state(1)['encoder']
        sign=POLARITY[0]*direction
        counts=56 if step_degrees==5 else 112
        if not counts-2<=(target_encoder-current)*sign<=min(counts+2,112):
            raise ValueError('Fixed-goal diagnostic target changed before send')
        result=self._command(16,b'\x01'+target_encoder.to_bytes(2,'big')+bytes([int(sign>0),speed_level]))
        if len(result)!=10:raise RuntimeError('Invalid fixed-goal reply')
        start,requested,previous,sent,speed=[int.from_bytes(result[i:i+2],'big') for i in range(0,10,2)]
        if requested!=target_encoder or sent-previous!=requested-start or speed not in (speed_level,50*speed_level):
            raise RuntimeError('Fixed-goal endpoint/speed mismatch')
        self.last_manual_goal={'start_encoder':start,'requested_encoder':requested,
                               'previous_encoder':previous,'sent_encoder':sent,'raw_speed_command':speed}

    def manual_j1_direction_matched_goal(self,target_encoder,direction):
        """Use the same bounded J1 implementation as the opt-in GUI profile."""
        if self.joint!=1 or type(direction) is not int or direction not in (-1,1):
            raise ValueError('Direction-matched comparison is J1 only')
        from j1_motion_profile import send_matched_goal
        self.last_manual_goal=send_matched_goal(self.jog,target_encoder,POLARITY[0]*direction)

    def reduce_profile_tail_speed(self,expected_goal):
        if type(expected_goal) is not int or not 0<=expected_goal<=4095:
            raise ValueError('Invalid tail comparison goal')
        if self.joint!=1:raise RuntimeError('Tail speed change is J1 only')
        from j1_motion_profile import reduce_tail_speed
        return reduce_tail_speed(self.jog,expected_goal)

    def close(self):
        try: self.jog.stop()
        finally: self.port.close()


def read_byte(client, joint, address):
    value = client.get_servo_data(joint, address)
    if type(value) is not int or not 0 <= value <= 255:
        raise RuntimeError('Invalid register byte')
    return value


def read_word(client, joint, address):
    # Native mode=1 returned only the low byte on this installed firmware.
    # Read stable high/low/high bytes; never silently accept a torn word.
    high = read_byte(client, joint, address + 1)
    low = read_byte(client, joint, address)
    if read_byte(client, joint, address + 1) != high:
        raise RuntimeError('Register changed during word read')
    return low + (high << 8)


class HealthSnapshotError(RuntimeError):
    def __init__(self,message,sample):
        super().__init__(message)
        self.sample=sample


def snapshot(client):
    started = time.monotonic()
    states = [client.precise_state(j) for j in range(1, 7)]
    temps = client.get_servo_temps()
    status = client.get_servo_status()
    error = client.get_error_information()
    elapsed = time.monotonic() - started
    sample={'at':datetime.now().astimezone().isoformat(),
            'encoders':[s['encoder'] for s in states],'moving':[s['moving'] for s in states],
            'temperatures':temps,'servo_status':status,'controller_error':error,
            'sample_seconds':elapsed}
    if not isinstance(temps,(list,tuple)) or len(temps)!=6:
        raise HealthSnapshotError('Temperature limit or invalid telemetry: expected six values, got '+repr(temps),sample)
    violations=[f'J{i+1}={t!r} C (limit {70 if i==3 else 60} C)' for i,t in enumerate(temps)
                if type(t) not in (int,float) or not 0<=t<(70 if i==3 else 60)]
    if violations:
        raise HealthSnapshotError('Temperature limit or invalid telemetry: '+'; '.join(violations),sample)
    if status != [0] * 6 or error != 0:
        raise HealthSnapshotError('Servo/controller fault',sample)
    if any(s['enabled'] != 1 or not 0 <= s['encoder'] <= 4095 for s in states):
        raise HealthSnapshotError('Torque OFF or invalid encoder',sample)
    if elapsed > .8:
        raise HealthSnapshotError('Diagnostic feedback too slow',sample)
    return sample


def check_envelope(row, origin, target=None, joint=2):
    index = joint - 1
    for i, (actual, before) in enumerate(zip(row['encoders'], origin)):
        if i != index and abs(actual - before) * DEGREES_PER_COUNT > .5:
            raise RuntimeError('Unselected J%d moved' % (i + 1))
    actual = row['encoders'][index]
    if target is None:
        if abs(actual - origin[index]) > 3:
            raise RuntimeError('Selected joint shifted while changing setting')
    elif not min(origin[index], target) - 4 <= actual <= max(origin[index], target) + 4:
        raise RuntimeError('Selected joint left the bounded diagnostic path')


def is_settled(history, timestamp, encoder):
    """Use elapsed stable feedback, independent of normal sample cadence."""
    history.append((timestamp, encoder))
    while max(v for _, v in history) - min(v for _, v in history) > 1:
        history.pop(0)
    return len(history) >= 3 and history[-1][0] - history[0][0] >= .6


def arrival_assessment(actual, requested, sent, stationary):
    """Judge physical arrival against the request, retain holding-goal error.

    The transmitted goal intentionally includes the preexisting holding error.
    Requiring actual to equal both goals mislabels correct physical arrival.
    The physical tolerance remains two counts and a settled, stopped sample.
    """
    nominal=actual-requested;residual=actual-sent
    return {'nominal_error_counts':nominal,'sent_error_counts':residual,
            'arrival_passed':bool(stationary and abs(nominal)<=2),
            'servo_goal_residual_within_two_counts':abs(residual)<=2,
            'legacy_combined_arrival_passed':bool(stationary and abs(nominal)<=2 and abs(residual)<=2),
            'arrival_criterion':'stationary physical encoder within two counts of requested encoder; holding-goal residual reported separately'}


def run_trial(client, report, *, apply=False, narrow_deadband=False, direction=1, joint=2,
              hold_only=False,
              clock=time.monotonic, sleep=time.sleep, reconnect=None):
    report.update({'apply_requested': apply, 'setting_write_attempts': [],
                   'samples': [], 'motion_attempted': False, 'arrival_passed': False,
                   'restored': None, 'narrow_deadband_requested': narrow_deadband,
                   'direction': direction, 'joint': joint, 'hold_only': hold_only})
    if joint not in (2, 4):
        raise ValueError('Only J2 or J4 single-axis diagnostics are implemented')
    index = joint - 1
    if hold_only and (joint != 4 or not apply):
        raise ValueError('Hold-only setting observation requires explicit J4 apply')
    if direction not in (-1, 1):
        raise ValueError('Only a single plus/minus one-degree trial is allowed')
    if narrow_deadband and not apply:
        raise ValueError('Narrow deadband also requires the explicit apply flag')
    if client.precise_version() != 8:
        raise RuntimeError('Expected manual protocol v8')
    old = [read_byte(client, j, 23) for j in range(1, 7)]
    original = {23: old[index]}
    if narrow_deadband:
        original.update({address: read_byte(client, joint, address) for address in (26, 27)})
        report['initial_deadbands'] = {str(j): [read_byte(client, j, a) for a in (26, 27)]
                                      for j in range(1, 7)}
        if (original[26], original[27]) != (3, 3):
            raise RuntimeError('Expected original deadbands 3/3')
    report['initial_precision_23'] = old
    report['lock_55'] = read_byte(client, joint, 55)
    report['holding_goal'] = read_word(client, joint, 67)
    baseline = snapshot(client)
    report['samples'].append(baseline)
    origin = baseline['encoders']
    for _ in range(2):
        sleep(.2)
        row = snapshot(client)
        report['samples'].append(row)
        if row['encoders'] != origin or any(row['moving']):
            raise RuntimeError('Baseline is not stationary')
    if not apply:
        return
    if not getattr(client, 'nonpersistent_precision_write', False):
        raise RuntimeError('Native setter implicitly unlocks EEPROM; direct temporary writer required')
    if old[index] != 0 or report['lock_55'] != 1:
        raise RuntimeError('Expected original precision=0 and nonpersistent lock=1')
    # A separate J4 hold-only trial can observe the existing <=16-count
    # holding error. It sends no new position target and cannot run a step.
    holding_limit = 16 if hold_only else 2
    if abs(report['holding_goal'] - origin[index]) > holding_limit:
        raise RuntimeError('Existing holding error is too large for this trial')
    if hold_only:
        report['setup_target'] = report['holding_goal']
    changed = []
    active = False
    cleanup = client
    try:
        # Mark before send: an ACK failure does not prove the write failed.
        changes = [(26, 1), (27, 1), (23, 4)] if narrow_deadband else [(23, 4)]
        for address, value in changes:
            changed.append(address)
            report['setting_write_attempts'].append([joint, address, value])
            client.set_servo_data(joint, address, value)
            if read_byte(client, joint, address) != value:
                raise RuntimeError('Setting %d readback mismatch' % address)
        if narrow_deadband:
            report['applied_deadbands'] = [read_byte(client, joint, a) for a in (26, 27)]
        report['applied_precision_23'] = read_byte(client, joint, 23)
        report['applied_lock_55'] = read_byte(client, joint, 55)
        if report['applied_precision_23'] != 4 or report['applied_lock_55'] != 1:
            raise RuntimeError('Precision setting/lock readback mismatch')
        deadline = clock() + (3. if hold_only else 2.)
        setting_stability = []
        while clock() < deadline:
            row = snapshot(client)
            report['samples'].append(row)
            check_envelope(row, origin, report.get('setup_target'), joint)
            is_settled(setting_stability, clock(), row['encoders'][index])
            sleep(.1)
        if hold_only:
            report['hold_error_before_counts'] = report['holding_goal'] - origin[index]
            report['hold_error_after_counts'] = report['holding_goal'] - row['encoders'][index]
            report['hold_converged'] = (abs(report['hold_error_after_counts']) <= 2
                                        and len(setting_stability) >= 3
                                        and setting_stability[-1][0]-setting_stability[0][0] >= .6)
            return
        current = report['samples'][-1]['encoders']
        q = [encoder_angle(i, count) for i, count in enumerate(current)]
        q[index] += direction
        target = round(2048 + POLARITY[index] * q[index] / DEGREES_PER_COUNT)
        report['motion_start_encoders'] = current
        report['requested_angles'] = q
        report['requested_encoder'] = target
        report['motion_attempted'] = True
        active = True
        client.manual_step(q, 1, joint_id=joint, direction=direction)
        report['goal_report'] = client.last_manual_goal
        # PJ1 preserves the prior load-holding error. Judge arrival against
        # the actual transmitted endpoint, and retain the nominal request
        # separately so that endpoint tolerance cannot hide physical error.
        target = round(2048 + POLARITY[index] * client.last_manual_goal['sent'] / DEGREES_PER_COUNT)
        report['sent_encoder'] = target
        deadline = clock() + 6.
        stable = []
        while clock() < deadline:
            row = snapshot(client)
            report['samples'].append(row)
            check_envelope(row, origin, target, joint)
            # A servo's moving=0 alone did not imply physically stopped in
            # the recorded reversal. Require measured stability for >=.6 s.
            settled = is_settled(stable, clock(), row['encoders'][index])
            if abs(row['encoders'][index] - target) <= 2 and settled:
                client.precise_finish()
                active = False
                report['arrival_passed'] = True
                break
            sleep(.1)
        if not report['arrival_passed']:
            raise RuntimeError('One-degree target was not reached and settled')
    finally:
        if changed:
            # Restoration has no motion retry. If transport died, reconnect
            # once solely for restoration/STOP; record an unverified restore.
            try:
                if not client.connected:
                    if reconnect is None:
                        raise RuntimeError('Disconnected; setting restoration unverified')
                    cleanup = reconnect()
                restore_failures = []
                # Restore I first, then both deadbands. A failure restoring
                # one byte must not skip the other bytes that were changed.
                for address in (23, 26, 27):
                    if address not in changed:
                        continue
                    try:
                        report['setting_write_attempts'].append([joint, address, original[address]])
                        cleanup.set_servo_data(joint, address, original[address])
                        if read_byte(cleanup, joint, address) != original[address]:
                            raise RuntimeError('Restore readback mismatch')
                    except Exception as exc:
                        restore_failures.append({'address': address, 'error': repr(exc)})
                report['restored'] = not restore_failures
                if restore_failures:
                    report['restore_failures'] = restore_failures
                    raise RuntimeError('Some original settings were not restored')
            except Exception as exc:
                report['restored'] = False
                report['restore_failure'] = repr(exc)
            finally:
                if active:
                    try:
                        cleanup.precise_stop()
                        report['stop_acknowledged'] = True
                    except Exception as exc:
                        report['stop_failure'] = repr(exc)
            try:
                report['final_precision_23'] = [read_byte(cleanup, j, 23) for j in range(1, 7)]
                report['final_lock_55'] = read_byte(cleanup, joint, 55)
                if narrow_deadband:
                    report['final_deadbands'] = {str(j): [read_byte(cleanup, j, a) for a in (26, 27)]
                                                for j in range(1, 7)}
                    if report['final_deadbands'] != report['initial_deadbands']:
                        raise RuntimeError('Deadband restore verification mismatch')
                final_rows = []
                for _ in range(4):
                    row = snapshot(cleanup)
                    final_rows.append(row)
                    check_envelope(row, origin, report.get('sent_encoder', report.get('requested_encoder', report.get('setup_target'))), joint)
                    sleep(.2)
                report['final_states'] = final_rows
                report['final_state'] = final_rows[-1]
                if report['final_precision_23'] != old or report['final_lock_55'] != 1:
                    raise RuntimeError('Final settings verification mismatch')
                if report['arrival_passed'] and (any(abs(row['encoders'][index] - target) > 2 for row in final_rows)
                                                 or max(row['encoders'][index] for row in final_rows)
                                                 - min(row['encoders'][index] for row in final_rows) > 1):
                    raise RuntimeError('Position did not remain settled after restoring setting')
            except Exception as exc:
                report['final_check_failure'] = repr(exc)
            finally:
                if cleanup is not client:
                    cleanup.close()


def run_j1_fixed_comparison(client, report, *, apply=False, direction=1, step_degrees=5,
                            clock=time.monotonic, sleep=time.sleep):
    """Read-only by default; explicit J1 I=4, settle, one 5/10-degree goal, restore.

    This experiment never changes deadbands, P/D, phase, torque or EEPROM
    lock. A precision change can move to the existing holding target; that
    separate setup movement is bounded/measured before the single test goal.
    It is not installed into the GUI or repeated on button presses.
    """
    if type(direction) is not int or direction not in (-1,1):raise ValueError('Invalid direction')
    if type(step_degrees) is not int or step_degrees not in (5,10):raise ValueError('Only 5/10-degree comparisons allowed')
    counts=56 if step_degrees==5 else 112
    report.update(joint=1,direction=direction,apply_requested=apply,experiment='j1-fixed-%s-degree-I-only' % ('five' if step_degrees==5 else 'ten'),
                  requested_step_degrees=step_degrees,commanded_step_degrees=counts*DEGREES_PER_COUNT,
                  samples=[],setting_write_attempts=[],motion_attempted=False,arrival_passed=False,restored=None)
    if client.precise_version()!=8:raise RuntimeError('Manual v8 required')
    original=[read_byte(client,j,23) for j in range(1,7)]
    deadbands={str(j):[read_byte(client,j,a) for a in (26,27)] for j in range(1,7)}
    lock=read_byte(client,1,55);goal=read_word(client,1,67)
    report.update(initial_precision_23=original,initial_deadbands=deadbands,lock_55=lock,holding_goal=goal)
    baseline=snapshot(client);report['samples'].append(baseline);origin=baseline['encoders']
    for _ in range(2):
        sleep(.2);row=snapshot(client);report['samples'].append(row)
        if row['encoders']!=origin or any(row['moving']):raise RuntimeError('Baseline is not stationary')
    report['setup_correction_deg']=(goal-origin[0])*POLARITY[0]*DEGREES_PER_COUNT
    if not apply:return
    if not getattr(client,'nonpersistent_precision_write',False):raise RuntimeError('Temporary direct writer required')
    if original[0]!=0 or lock!=1:raise RuntimeError('Expected original I=0 and lock=1')
    if not 0<=goal<=4095 or abs(goal-origin[0])>16:raise RuntimeError('Existing holding error exceeds setup limit')
    changed=False;active=False
    try:
        changed=True;report['setting_write_attempts'].append([1,23,4])
        client.set_servo_data(1,23,4)
        if read_byte(client,1,23)!=4 or read_byte(client,1,55)!=1:raise RuntimeError('Setting readback mismatch')
        deadline=clock()+3.;stable=[];settled=False
        while clock()<deadline:
            row=snapshot(client);report['samples'].append(row)
            check_envelope(row,origin,goal,joint=1)
            settled=is_settled(stable,clock(),row['encoders'][0])
            sleep(.1)
        report['setup_error_counts']=goal-row['encoders'][0]
        if abs(report['setup_error_counts'])>2 or not settled or row['moving'][0]:
            raise RuntimeError('Precision setting did not settle; no test goal sent')
        current=row['encoders'][:];target=current[0]+POLARITY[0]*direction*counts
        report.update(motion_start_encoders=current,requested_encoder=target)
        report['motion_attempted']=True;active=True
        client.manual_fixed_goal(target,direction,step_degrees=step_degrees)
        report['goal_report']=client.last_manual_goal.copy()
        sent=client.last_manual_goal['sent_encoder'];report['sent_encoder']=sent
        deadline=clock()+(6. if step_degrees==5 else 10.);stable=[]
        while clock()<deadline:
            row=snapshot(client);report['samples'].append(row)
            check_envelope(row,current,target,joint=1)
            settled=is_settled(stable,clock(),row['encoders'][0])
            if settled and not row['moving'][0]:
                report.update(arrival_assessment(row['encoders'][0],target,sent,True))
                if report['arrival_passed']:
                    client.precise_finish();active=False;report['arrival_passed']=True;break
            sleep(.1)
        if not report['arrival_passed']:raise RuntimeError('Fixed-goal target not reached; no retry')
    finally:
        if active:
            try:client.precise_stop();report['stop_acknowledged']=True
            except Exception as exc:report['stop_failure']=repr(exc)
        if changed:
            try:
                report['setting_write_attempts'].append([1,23,original[0]])
                client.set_servo_data(1,23,original[0])
                report['final_precision_23']=[read_byte(client,j,23) for j in range(1,7)]
                report['final_deadbands']={str(j):[read_byte(client,j,a) for a in (26,27)] for j in range(1,7)}
                report['final_lock_55']=read_byte(client,1,55)
                report['restored']=(report['final_precision_23']==original and report['final_deadbands']==deadbands and report['final_lock_55']==1)
                if not report['restored']:raise RuntimeError('Original settings not verified')
            except Exception as exc:
                report['restored']=False;report['restore_failure']=repr(exc)
            try:
                rows=[]
                for _ in range(4):
                    row=snapshot(client);rows.append(row)
                    check_envelope(row,origin,report.get('sent_encoder',goal),joint=1)
                    sleep(.2)
                report['final_states']=rows;report['final_state']=rows[-1]
                if report['arrival_passed']:
                    report['retained_after_restore']=all(abs(r['encoders'][0]-target)<=2 for r in rows)
                    if not report['retained_after_restore']:
                        raise RuntimeError('Position was not retained after restoring original J1 setting')
            except Exception as exc:report['final_check_failure']=repr(exc)


def profile_snapshot(client, clock=time.monotonic):
    """One checked feedback block per axis; retain each acquisition time."""
    started=clock();rows=[]
    for joint in range(1,7):
        stamp=clock();raw=client.jog.read(joint,56,15)
        if len(raw)!=15:raise RuntimeError('Invalid feedback block length')
        word=lambda offset:int.from_bytes(raw[offset:offset+2],'little')
        rows.append({'joint':joint,'stamp':stamp,'encoder':word(0),
                     'speed_raw':word(2),'load_raw':word(4),'voltage_raw':raw[6],
                     'temperature':raw[7],'status':raw[9],'moving':raw[10],
                     'internal_goal':word(11),'current_raw':word(13),'raw_hex':raw.hex(' ')})
    sample={'at':datetime.now().astimezone().isoformat(),'stamp':rows[0]['stamp'],
            'encoders':[r['encoder'] for r in rows],'moving':[r['moving'] for r in rows],
            'temperatures':[r['temperature'] for r in rows],
            'servo_status':[r['status'] for r in rows],
            'sample_seconds':clock()-started,'feedback':rows}
    bad=[f'J{i+1}={t} C' for i,t in enumerate(sample['temperatures']) if not 0<=t<(70 if i==3 else 60)]
    if bad:raise HealthSnapshotError('Temperature limit or invalid telemetry: '+', '.join(bad),sample)
    if (sample['servo_status']!=[0]*6 or any(v not in (0,1) for v in sample['moving'])
            or any(not 0<=r['encoder']<=4095 or not 0<=r['internal_goal']<=4095 for r in rows)):
        raise HealthSnapshotError('Invalid feedback block or servo fault',sample)
    if sample['sample_seconds']>.8:raise HealthSnapshotError('Diagnostic feedback too slow',sample)
    return sample


def run_j1_motion_profile(client, report, *, apply=False, direction=1,direction_matched=False,speed_level=2,slow_tail=False,
                          clock=time.monotonic, sleep=time.sleep):
    """One <=10-degree J1 goal; no PID/deadband/torque/EEPROM writes."""
    if type(direction) is not int or direction not in (-1,1):raise ValueError('Invalid direction')
    if type(speed_level) is not int or speed_level not in (1,2):raise ValueError('Invalid profile speed')
    if direction_matched and speed_level!=2:raise ValueError('Direction-matched candidate requires speed2; do not mix comparisons')
    if slow_tail and speed_level!=2:raise ValueError('Tail comparison must start at speed2')
    if client.joint!=1:raise ValueError('Profile trial is J1 only')
    report.update(experiment='j1-ten-degree-original-settings-profile',joint=1,direction=direction,
                  apply_requested=apply,motion_attempted=False,arrival_passed=False,
                  parameter_writes=0,samples=[],profile_samples=[],speed_level=speed_level,
                  slow_tail_requested=slow_tail,tail_speed_write_attempted=False)
    before={str(j):{str(a):read_byte(client,j,a) for a in (21,22,23,26,27,55)} for j in range(1,7)}
    report['settings_before']=before
    if before['1']['23']!=0:raise RuntimeError('Original J1 I=0 required for baseline')
    initial=snapshot(client);report['samples'].append(initial);origin=initial['encoders']
    for _ in range(2):
        sleep(.1);row=profile_snapshot(client,clock);report['profile_samples'].append(row)
        if row['encoders']!=origin or any(row['moving']):raise RuntimeError('Baseline is not stationary')
    if not apply:return
    target=origin[0]+POLARITY[0]*direction*112
    active=False
    try:
        report.update(motion_start_encoders=origin[:],requested_encoder=target,
                      commanded_step_degrees=112*DEGREES_PER_COUNT,motion_attempted=True)
        active=True;sent_at=clock()
        if direction_matched:client.manual_j1_direction_matched_goal(target,direction)
        else:client.manual_fixed_goal(target,direction,step_degrees=10,speed_level=speed_level)
        report['goal_report']=client.last_manual_goal.copy();sent=client.last_manual_goal['sent_encoder']
        deadline=clock()+6.;health_at=clock();stable=[];settled=False
        while clock()<deadline:
            row=profile_snapshot(client,clock);row['seconds']=row['stamp']-sent_at
            report['profile_samples'].append(row)
            check_envelope(row,origin,target,joint=1)
            settled=is_settled(stable,clock(),row['encoders'][0])
            remaining=(target-row['encoders'][0])*POLARITY[0]*direction
            if slow_tail and not report['tail_speed_write_attempted'] and row['moving'][0] and 0<remaining<=52:
                report['tail_speed_write_attempted']=True
                report['tail_speed_trigger']={'seconds':clock()-sent_at,'remaining_counts':remaining,
                                               'encoder':row['encoders'][0]}
                report['tail_speed_change']=client.reduce_profile_tail_speed(sent)
            if clock()>=health_at:
                torque=[read_byte(client,j,40) for j in range(1,7)]
                error=client.get_error_information()
                report.setdefault('health_samples',[]).append({'seconds':clock()-sent_at,'torque':torque,'controller_error':error})
                if torque!=[1]*6 or error!=0:raise RuntimeError('Torque/controller fault during profile')
                health_at=clock()+.5
            sleep(.005)
        report.update(arrival_assessment(row['encoders'][0],target,sent,settled and row['moving'][0]==0))
        if not settled or row['moving'][0]:raise RuntimeError('Profile did not become stationary; no retry')
        # Even a stationary shortfall is measured, not "fixed" with a second goal.
        client.precise_finish();active=False;report['profile_completed']=True
        report['final_state']=snapshot(client)
        check_envelope(report['final_state'],origin,target,joint=1)
        if report['arrival_passed'] and abs(report['final_state']['encoders'][0]-target)>2:
            raise RuntimeError('Physical arrival was not retained at final sample')
    finally:
        if active:
            try:client.precise_stop();report['stop_acknowledged']=True
            except Exception as exc:report['stop_failure']=repr(exc)
        after={str(j):{str(a):read_byte(client,j,a) for a in (21,22,23,26,27,55)} for j in range(1,7)}
        report['settings_after']=after;report['settings_unchanged']=before==after
        if before!=after:raise RuntimeError('Unexpected settings change during profile')


def run_j1_proportional_comparison(client, report, *, apply=False, direction=1,direction_matched=False,speed_level=2,slow_tail=False,
                                   clock=time.monotonic, sleep=time.sleep):
    """Separate opt-in J1 P15->20->15 comparison, I remains 0 throughout."""
    if client.joint!=1 or type(direction) is not int or direction not in (-1,1):
        raise ValueError('J1 direction must be +1 or -1')
    if type(speed_level) is not int or speed_level not in (1,2):raise ValueError('Invalid profile speed')
    if direction_matched and speed_level!=2:raise ValueError('Do not mix direction and speed comparisons')
    if slow_tail and speed_level!=2:raise ValueError('Tail comparison must start at speed2')
    read_settings=lambda:{str(j):{str(a):read_byte(client,j,a) for a in (21,22,23,26,27,55)} for j in range(1,7)}
    original=read_settings()
    report.update(experiment='j1-P20-temporary-ten-degree',apply_requested=apply,
                  original_settings=original,setting_write_attempts=[],setup_samples=[],motion_attempted=False,restored=None)
    report['direction_matched_requested']=direction_matched
    report['speed_level']=speed_level
    report['slow_tail_requested']=slow_tail
    if original['1']!={'21':15,'22':20,'23':0,'26':3,'27':3,'55':1}:
        raise RuntimeError('Expected original J1 P15 D20 I0 deadbands3/3 lock1')
    baseline=snapshot(client);origin=baseline['encoders'];report['baseline']=baseline
    holding=read_word(client,1,67);report['initial_holding_goal']=holding
    if any(baseline['moving']) or abs(holding-origin[0])>16:
        raise RuntimeError('Unstable or excessive initial holding error')
    if not apply:return
    changed=False
    try:
        changed=True;report['setting_write_attempts'].append([1,21,20])
        client.set_servo_data(1,21,20)
        if read_byte(client,1,21)!=20 or read_byte(client,1,55)!=1:
            raise RuntimeError('Temporary P readback mismatch')
        stable=[];settled=False;deadline=clock()+3.
        while clock()<deadline:
            row=profile_snapshot(client,clock);report['setup_samples'].append(row)
            check_envelope(row,origin,holding,joint=1)
            settled=is_settled(stable,clock(),row['encoders'][0]);sleep(.01)
        if not settled or any(row['moving']):raise RuntimeError('P comparison did not settle; no new goal sent')
        report['setup_change_deg']=(row['encoders'][0]-origin[0])*POLARITY[0]*DEGREES_PER_COUNT
        report['motion_profile']={}
        try:
            run_j1_motion_profile(client,report['motion_profile'],apply=True,direction=direction,
                                  direction_matched=direction_matched,speed_level=speed_level,slow_tail=slow_tail,clock=clock,sleep=sleep)
        finally:
            report['motion_attempted']=report['motion_profile'].get('motion_attempted',False)
            report['arrival_passed']=report['motion_profile'].get('arrival_passed',False)
    finally:
        if changed:
            try:
                report['setting_write_attempts'].append([1,21,15])
                client.set_servo_data(1,21,15)
                after=read_settings();report['final_settings']=after
                report['restored']=after==original
                if not report['restored']:raise RuntimeError('Original settings not restored')
            except Exception as exc:
                report['restored']=False;report['restore_failure']=repr(exc)
            try:
                target=report.get('motion_profile',{}).get('goal_report',{}).get('sent_encoder',holding)
                report['final_states']=[]
                for _ in range(4):
                    row=snapshot(client);report['final_states'].append(row)
                    check_envelope(row,origin,target,joint=1);sleep(.2)
                report['final_state']=row
                if report.get('arrival_passed'):
                    requested=report['motion_profile']['requested_encoder']
                    report['retained_after_restore']=all(abs(r['encoders'][0]-requested)<=2 for r in report['final_states'])
                    if not report['retained_after_restore']:
                        raise RuntimeError('Physical arrival was not retained after restoring P')
            except Exception as exc:report['final_check_failure']=repr(exc)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='192.0.2.25')
    parser.add_argument('--serial', help='Pi UART device; bridge must be stopped and disconnected')
    parser.add_argument('--wire-log')
    parser.add_argument('--joint', type=int, choices=(1, 2, 4), default=2)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--apply-one-degree', '--apply-j2-precision-and-one-degree',
                      dest='apply_one_degree', action='store_true')
    mode.add_argument('--observe-j4-hold-only', action='store_true',
                      help='J4 only: temporary settings for 3 seconds; no new position goal')
    mode.add_argument('--apply-j1-five-degree', action='store_true',
                      help='J1 only: I=4 temporarily, settle, one 5-degree goal at speed2, restore I=0')
    mode.add_argument('--apply-j1-ten-degree', action='store_true',
                      help='J1 only: same I-only comparison, one bounded 112-count (9.844 degree) goal')
    mode.add_argument('--profile-j1-ten-degree', action='store_true',
                      help='J1 only: original settings, one <=10-degree goal with denser feedback; no PID writes')
    mode.add_argument('--apply-j1-proportional-ten-degree',action='store_true',
                      help='Separate approval: temporary J1 P15 to20, one <=10-degree goal, restore15; no other setting change')
    mode.add_argument('--apply-j1-direction-matched-ten-degree',action='store_true',
                      help='Separate approval: upright J1 P20 comparison with direction-matched holding offset; one goal then restore P15; --slow-tail may retain the verified deceleration')
    parser.add_argument('--narrow-deadband', '--narrow-j2-deadband', dest='narrow_deadband', action='store_true',
                        help='Separately authorized temporary 26/27: 3 to 1 comparison')
    parser.add_argument('--direction', type=int, choices=(-1, 1), default=1,
                        help='Direction of the selected bounded trial; no automatic return')
    parser.add_argument('--profile-speed',type=int,choices=(1,2),default=2,
                        help='J1 motion-profile/P comparison initial speed; fixed throughout unless --slow-tail is explicitly selected')
    parser.add_argument('--slow-tail',action='store_true',
                        help='Separate comparison: one J1 speed2->1 speed-only write near the final4.57degrees; same position goal')
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    if (args.apply_j1_five_degree or args.apply_j1_ten_degree or args.profile_j1_ten_degree or args.apply_j1_proportional_ten_degree or args.apply_j1_direction_matched_ten_degree) and args.joint!=1:
        parser.error('J1 fixed-goal comparison requires --joint 1')
    if (args.profile_j1_ten_degree or args.apply_j1_proportional_ten_degree or args.apply_j1_direction_matched_ten_degree) and not args.serial:
        parser.error('Motion profile requires exclusive Pi serial access')
    if args.profile_speed!=2 and not (args.profile_j1_ten_degree or args.apply_j1_proportional_ten_degree):
        parser.error('Speed comparison is restricted to the original-target J1 profile/P comparison')
    if args.slow_tail and (not (args.apply_j1_proportional_ten_degree or args.apply_j1_direction_matched_ten_degree) or args.profile_speed!=2):
        parser.error('--slow-tail requires an explicit J1 P comparison starting at speed2')
    if args.joint==1 and (args.apply_one_degree or args.observe_j4_hold_only or args.narrow_deadband):
        parser.error('J1 comparison permits only the explicit five/ten-degree I-only experiment')
    destination = Path(args.output)
    if destination.exists():
        raise SystemExit('Output exists; preserve previous trial evidence')
    if args.serial:
        import logging
        logging.basicConfig(filename=args.wire_log, level=logging.DEBUG,
                            format='%(asctime)s %(levelname)s %(message)s')
        factory = lambda: DirectSerialClient(args.serial, logging.getLogger('precision-trial'), args.joint)
    else:
        from framed_socket import FramedMyCobotSocket
        factory = lambda: FramedMyCobotSocket(args.host, 9000)
    client = factory()
    report = {'started_at': datetime.now().astimezone().isoformat()}
    try:
        if args.apply_j1_proportional_ten_degree or args.apply_j1_direction_matched_ten_degree:
            run_j1_proportional_comparison(client,report,apply=True,direction=args.direction,
                                           direction_matched=args.apply_j1_direction_matched_ten_degree,speed_level=args.profile_speed,slow_tail=args.slow_tail)
        elif args.profile_j1_ten_degree:
            run_j1_motion_profile(client,report,apply=True,direction=args.direction,speed_level=args.profile_speed)
        elif args.joint==1:
            run_j1_fixed_comparison(client,report,apply=args.apply_j1_five_degree or args.apply_j1_ten_degree,
                                    direction=args.direction,step_degrees=10 if args.apply_j1_ten_degree else 5)
        else:
            run_trial(client, report, apply=args.apply_one_degree or args.observe_j4_hold_only,
                      joint=args.joint, hold_only=args.observe_j4_hold_only,
                      narrow_deadband=args.narrow_deadband, direction=args.direction,
                      reconnect=factory)
    except BaseException as exc:
        report['failure'] = repr(exc)
        if isinstance(exc,HealthSnapshotError):report['failed_sample']=exc.sample
    finally:
        try: client.close()
        except Exception as exc: report['close_failure'] = repr(exc)
        report['finished_at'] = datetime.now().astimezone().isoformat()
        destination.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({k: report.get(k) for k in ('failure', 'motion_attempted', 'arrival_passed', 'restored',
                                                'restore_failure', 'final_check_failure')}, ensure_ascii=False))
    return int(bool(report.get('failure') or report.get('restore_failure') or report.get('final_check_failure')))


if __name__ == '__main__':
    raise SystemExit(main())
