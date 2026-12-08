"""Hardware is replaced only in these tests. No physical acceptance is implied."""
import copy
import itertools
import json
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from factory_v1.common import Fault, SPEC, now, uid
from devices.mycobot_pi.assembly import AXES, IDS, SLOTS, PICK_FIELDS, Assembly, Profile, errors
from devices.mycobot_pi.adapter import ArmAdapter
from devices.mycobot_pi.__main__ import create_app
from devices.mycobot_pi.driver import MyCobotDriver
from devices.mycobot_pi.geometry import coordinates, transform


def fixture():
    p = dict(approved=True, full_route_verified=True, calibration_id='UNIT_TEST_ONLY',
             valid_until=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat().replace('+00:00', 'Z'),
             part_order=['RIGHT', 'LEFT', 'HEAD'], standby=[0., 0., 10., 0., 0., 0.], tool_reference=[0.]*6,
             bounds={axis: [-500, 500] for axis in AXES}, pose_max_age_ms=30000,
             move_timeout_s=1, grip_timeout_s=1, placement_timeout_s=2, position_tolerance_mm=.5,
             angle_tolerance_deg=.5, max_segment_mm=100, max_segment_deg=30,
             placement_shift_mm=5, placement_angle_deg=5, speed=5, gripper_speed=5, parts={})
    for i, code in enumerate(IDS):
        pick = [float(i+1), 10., 5., 0., 0., 0.]
        place = [10., float(i+1), 5., 0., 0., 0.]
        p['parts'][code] = dict(approved=True, supply_slot='TEST_SLOT_'+code, pick=pick, place_reference=place,
            to_pick=[[pick[0], 10., 10., 0., 0., 0.]], pick_exit=[[pick[0], 10., 10., 0., 0., 0.]],
            to_place=[[10., place[1], 10., 0., 0., 0.]], place_exit=[[10., place[1], 10., 0., 0., 0.]],
            to_standby=[p['standby'][:]], open_value=80, close_value=40, held_range=[49, 53])
    p['parts']['L1']['supply_slot'] = 'TEST_SHARED_ARM1'
    for key in ('supply_slot', *PICK_FIELDS):
        p['parts']['R1'][key] = copy.deepcopy(p['parts']['L1'][key])
    return p


def pose(point, p):
    return dict(frame='ROBOT_BASE', tool_frame='GRIP_CENTER', calibration_id=p['calibration_id'], captured_at=now(), **dict(zip(AXES, point)))


def command(p, spec=None):
    spec = spec or dict(target_head_id='H1', target_arm_l_id='L1', target_arm_r_id='R3')
    points = {}
    for part, key in SLOTS.items():
        recipe = p['parts'][spec[key]]
        for suffix, field in (('pick', 'pick'), ('place', 'place_reference')):
            points[part.lower()+'_'+suffix] = pose(recipe[field], p)
    return dict(command_id=uid(), device_id='ARM', cycle_id=uid(), action='ASSEMBLE',
                params=dict(pose_policy='REFRESH_BETWEEN_PARTS', part_order=p['part_order'][:], initial_poses=dict(spec=spec, points=points)))


class FakeDriver:
    def __init__(self): self.records, self.halts, self.fail = [], 0, None
    def connect(self): pass
    def begin(self, command): self.records.append(('BEGIN', command['command_id']))
    def health(self): pass
    def at(self, point): self.records.append(('AT', point[:]))
    def move(self, point, gate): gate(); self.records.append(('MOVE', point[:]))
    def grip(self, value, accepted, gate): gate(); self.records.append(('GRIP', value))
    def verify(self, phase, code, spec, gate):
        gate()
        if self.fail == (phase, code): raise RuntimeError('missing physical observation')
        self.records.append((phase, code))
    def halt(self): self.halts += 1
    def resume_check(self): pass
    def close(self): pass


class RecipeTests(unittest.TestCase):
    def test_partial_profile_runs_only_prepared_order_and_keeps_full_validation(self):
        p = fixture()
        p['enabled_parts'] = ['H1', 'L1', 'R1']
        for code in IDS:
            if code not in p['enabled_parts']: p['parts'][code] = {'approved': False}
        profile = Profile(p).validate()
        specification = dict(target_head_id='H1', target_arm_l_id='L1', target_arm_r_id='R1')
        self.assertEqual(profile.validate_command(command(p, specification)), specification)
        driver = FakeDriver()
        runner = Assembly(profile, driver, lambda *args: None)
        for part in p['part_order']:
            code = specification[SLOTS[part]]
            runner.part(specification, part, pose(p['parts'][code]['place_reference'], p), lambda: False)
        self.assertEqual([r[1] for r in driver.records if r[0] == 'PLACED'], ['R1', 'L1', 'H1'])
        with self.assertRaises(Fault): profile.paths('H2', [0.]*6)
        p['parts']['H1']['approved'] = False
        with self.assertRaises(Fault): Profile(p).validate()

    def test_prepared_scope_rejects_missing_side_unknown_duplicate_and_invalid_entries(self):
        for values in ([], ['H1', 'L1'], ['H1', 'L1', 'R1', 'R1'],
                       ['H3', 'L1', 'R1'], 'H1,L1,R1', ['H1', 'L1', {}]):
            with self.subTest(values=values):
                p = fixture(); p['enabled_parts'] = values
                with self.assertRaises(Fault): Profile(p).validate()
        p = fixture(); p['enabled_parts'] = ['H1', 'L1', 'R1']
        p['parts'] = {code: recipe for code, recipe in p['parts'].items() if code in p['enabled_parts']}
        Profile(p).validate()
        del p['parts']['R1']
        with self.assertRaises(Fault): Profile(p).validate()

    def test_shared_arm_source_is_picked_twice_and_placed_on_separate_sides(self):
        p = fixture(); profile = Profile(p).validate()
        spec = dict(target_head_id='H1', target_arm_l_id='L1', target_arm_r_id='R1')
        cmd = command(p, spec)
        profile.validate_command(cmd)
        driver, audit = FakeDriver(), []
        runner = Assembly(profile, driver, lambda kind, row: audit.append((kind, row)))
        for part in ('RIGHT', 'LEFT'):
            runner.part(spec, part, cmd['params']['initial_poses']['points'][part.lower()+'_place'], lambda: False)
        self.assertEqual(driver.records.count(('MOVE', p['parts']['L1']['pick'])), 2)
        self.assertNotEqual(p['parts']['L1']['place_reference'], p['parts']['R1']['place_reference'])
        for code in ('R1', 'L1'):
            self.assertIn(('MOVE', p['parts'][code]['place_reference']), driver.records)
        self.assertEqual([r[1] for r in driver.records if r[0] == 'PLACED'], ['R1', 'L1'])
        started = [row for kind, row in audit if kind == 'PART_STARTED']
        self.assertEqual([row['physical_part_id'] for row in started], ['ARM1', 'ARM1'])
        self.assertEqual([row['part'] for row in started], ['RIGHT', 'LEFT'])

    def test_shared_source_rejects_conflicting_pick_calibration_and_unconfirmed_types(self):
        for key in PICK_FIELDS:
            with self.subTest(field=key):
                p = fixture(); row = p['parts']['R1']
                if key in ('open_value', 'close_value'): row[key] += 1
                elif key == 'held_range': row[key][1] += 1
                elif key == 'pick': row[key][0] += 1
                else: row[key][0][0] += 1
                with self.assertRaises(Fault): Profile(p).validate()
        for a, b in (('H1', 'H2'), ('L2', 'R2'), ('L1', 'R3')):
            with self.subTest(parts=(a, b)):
                p = fixture()
                for key in ('supply_slot', *PICK_FIELDS):
                    p['parts'][b][key] = copy.deepcopy(p['parts'][a][key])
                with self.assertRaises(Fault): Profile(p).validate()

    def test_all_18_orders_pick_only_the_requested_three_parts(self):
        p = fixture()
        profile = Profile(p).validate()
        seen = 0
        for choices in itertools.product(*SPEC.values()):
            spec = dict(zip(SPEC, choices))
            cmd = command(p, spec)
            self.assertEqual(profile.validate_command(cmd), spec)
            driver = FakeDriver()
            runner = Assembly(profile, driver, lambda *args: None)
            for part in p['part_order']:
                runner.part(spec, part, cmd['params']['initial_poses']['points'][part.lower()+'_place'], lambda: False)
            self.assertEqual([r[1] for r in driver.records if r[0] == 'PLACED'], [spec[SLOTS[part]] for part in p['part_order']])
            picks = [p['parts'][spec[SLOTS[part]]]['pick'] for part in p['part_order']]
            for pick in picks: self.assertIn(('MOVE', pick), driver.records)
            seen += 1
        self.assertEqual(seen, 18)

    def test_rejects_missing_wrong_stale_nan_and_duplicate_slot_before_motion(self):
        p = fixture()
        for mutation in (
            lambda c: c['params']['initial_poses']['spec'].update(target_head_id='H3'),
            lambda c: c['params']['initial_poses']['points']['head_pick'].update(x_mm=99),
            lambda c: c['params']['initial_poses']['points']['head_place'].update(captured_at='2000-01-01T00:00:00Z'),
            lambda c: c['params']['initial_poses']['points']['head_place'].update(x_mm=float('nan')),
            lambda c: c['params'].update(part_order=['HEAD', 'HEAD', 'LEFT']),
            lambda c: c['params']['initial_poses']['points']['head_place'].update(calibration_id='old'),
        ):
            with self.subTest(mutation=mutation):
                cmd = command(p); mutation(cmd)
                with self.assertRaises(Fault): Profile(p).validate_command(cmd)
        p['parts']['H2']['supply_slot'] = p['parts']['H1']['supply_slot']
        with self.assertRaises(Fault): Profile(p).validate()
        with self.assertRaises(Fault): Profile(json.loads((ROOT/'devices/mycobot_pi/profile.example.json').read_text())).validate()

    def test_full_rigid_placement_correction_rotates_approach_without_changing_pick(self):
        p = fixture(); profile = Profile(p)
        original = p['parts']['H1']['place_reference']
        changed = original[:]; changed[0] += 2; changed[3] += 2
        paths = profile.paths('H1', changed)
        np.testing.assert_allclose(paths['to_place'][-1], changed)
        np.testing.assert_allclose(paths['to_pick'][-1], p['parts']['H1']['pick'])
        self.assertNotEqual(paths['to_place'][0][1], p['parts']['H1']['to_place'][0][1])
        for point in ([1, 2, 3, 179, 89, -179], [1, 2, 3, 10, 90, 20]):
            self.assertLess(max(errors(point, coordinates(transform(point)))), 1e-5)


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.p, self.driver = fixture(), FakeDriver()
        self.config = dict(journal_path=str(Path(self.temp.name)/'arm.sqlite3'), controller_timeout_seconds=5,
                           controller_token='t'*40, internal_networks=['127.0.0.0/8'])
        self.arm = ArmAdapter(self.config, self.driver, self.p)
        self.arm.online = True
        self.addCleanup(self.arm.close)

    def finish(self, cmd, reject_first=False):
        thread = threading.Thread(target=self.arm.execute, args=(cmd,))
        thread.start()
        seen = set()
        deadline = time.monotonic()+4
        while thread.is_alive() and time.monotonic() < deadline:
            self.arm.touch()
            events = self.arm.events(self.arm.boot, 0)
            for event in events:
                if event['kind'] != 'ARM_PLACEMENT_REQUESTED' or event['event_id'] in seen: continue
                part = event['data']['next_part']
                body = dict(cycle_id=cmd['cycle_id'], part=part, camera_id='cam2', frame_id=uid(),
                            place=pose(self.p['parts'][cmd['params']['initial_poses']['spec'][SLOTS[part]]]['place_reference'], self.p))
                if reject_first:
                    bad = copy.deepcopy(body); bad['cycle_id'] = uid()
                    with self.assertRaises(Fault): self.arm.placement(cmd['command_id'], event['event_id'], bad, self.arm.boot)
                    reject_first = False
                self.arm.placement(cmd['command_id'], event['event_id'], body, self.arm.boot)
                self.arm.placement(cmd['command_id'], event['event_id'], body, self.arm.boot)
                seen.add(event['event_id'])
            time.sleep(.01)
        thread.join(timeout=1)
        self.assertFalse(thread.is_alive())
        return self.arm.events(self.arm.boot, 0)

    def test_live_protocol_checkpoints_dedup_and_one_completion(self):
        cmd = command(self.p)
        client = create_app(self.arm, self.config).test_client()
        headers = {'Authorization': 'Bearer '+self.config['controller_token'], 'X-Expected-Boot-Id': self.arm.boot}
        self.assertEqual(client.post('/device/v1/commands', json=cmd).status_code, 401)
        self.assertEqual(client.post('/device/v1/commands', json=cmd, headers=headers).status_code, 202)
        self.assertEqual(client.post('/device/v1/commands', json=cmd, headers=headers).status_code, 202)
        events = self.finish(cmd, True)
        self.assertEqual([e['data']['completed_parts'] for e in events if e['kind'] == 'ARM_PLACEMENT_REQUESTED'], [[], ['RIGHT'], ['RIGHT', 'LEFT']])
        self.assertEqual(sum(e['kind'] == 'ARM_STANDBY_AFTER_ASSEMBLY' for e in events), 1)
        self.assertEqual(client.post('/device/v1/commands', json=cmd, headers=headers).json['state'], 'COMPLETED')
        self.assertEqual(len([r for r in self.driver.records if r[0] == 'BEGIN']), 1)
        changed = copy.deepcopy(cmd); changed['command_id'] = uid()
        with self.assertRaises(Fault): self.arm.submit(changed, self.arm.boot)
        changed = copy.deepcopy(cmd); changed['params']['initial_poses']['spec']['target_head_id'] = 'H2'
        with self.assertRaises(Fault): self.arm.submit(changed, self.arm.boot)

    def test_unprepared_order_rejected_before_acceptance_or_hardware_access(self):
        self.p['enabled_parts'] = ['H1', 'L1', 'R1']
        self.arm.profile = Profile(self.p)
        unsupported = command(self.p)
        with self.assertRaises(Fault) as caught:
            self.arm.submit(unsupported, self.arm.boot)
        self.assertEqual(caught.exception.body['code'], 'STALE_CALIBRATION')
        with self.arm.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM commands').fetchone()[0], 0)
        self.assertEqual(self.driver.records, [])
        prepared = command(self.p, dict(target_head_id='H1', target_arm_l_id='L1', target_arm_r_id='R1'))
        self.arm.submit(prepared, self.arm.boot)
        events = self.finish(prepared)
        self.assertEqual([e['kind'] for e in events].count('ARM_STANDBY_AFTER_ASSEMBLY'), 1)

    def test_failed_placement_never_emits_assembly_success_and_survives_restart(self):
        self.driver.fail = ('PLACED', 'R3')
        cmd = command(self.p); self.arm.submit(cmd, self.arm.boot)
        events = self.finish(cmd)
        self.assertNotIn('ARM_STANDBY_AFTER_ASSEMBLY', [e['kind'] for e in events])
        self.assertEqual(self.arm.command(cmd['command_id'])['state'], 'UNKNOWN')
        self.assertGreater(self.driver.halts, 0)
        another = ArmAdapter(self.config, FakeDriver(), self.p)
        try:
            self.assertTrue(another.fault)
            self.assertEqual(another.command(cmd['command_id'])['state'], 'UNKNOWN')
        finally: another.close()

    def test_shared_bin_second_pick_requires_a_new_part_and_separate_checkpoint(self):
        cmd = command(self.p, dict(target_head_id='H1', target_arm_l_id='L1', target_arm_r_id='R1'))
        self.driver.fail = ('HELD', 'L1')  # Shared feeder did not present a second piece.
        self.arm.submit(cmd, self.arm.boot)
        events = self.finish(cmd)
        self.assertEqual([e['data']['completed_parts'] for e in events if e['kind'] == 'ARM_PLACEMENT_REQUESTED'], [[], ['RIGHT']])
        self.assertEqual([r[1] for r in self.driver.records if r[0] == 'PLACED'], ['R1'])
        self.assertEqual(self.arm.command(cmd['command_id'])['state'], 'UNKNOWN')
        self.assertNotIn('ARM_STANDBY_AFTER_ASSEMBLY', [e['kind'] for e in events])

    def test_crash_after_accept_never_replays_and_rejects_stale_boot(self):
        cmd = command(self.p); old_boot = self.arm.boot
        self.arm.submit(cmd, old_boot)
        another = ArmAdapter(self.config, FakeDriver(), self.p)
        try:
            self.assertTrue(another.fault)
            self.assertEqual(another.command(cmd['command_id'])['state'], 'UNKNOWN')
            with self.assertRaises(Fault): another.submit(cmd, old_boot)
            self.assertEqual(another.driver.records, [])
        finally: another.close()

    def test_controller_loss_stops_and_records_unknown(self):
        cmd = command(self.p); self.arm.submit(cmd, self.arm.boot)
        self.arm.last_controller = time.monotonic()-60
        self.arm.execute(cmd)
        self.assertTrue(self.arm.fault)
        self.assertGreater(self.driver.halts, 0)
        self.assertEqual(self.arm.command(cmd['command_id'])['state'], 'UNKNOWN')
        self.assertFalse(any(r[0] == 'MOVE' for r in self.driver.records))

    def test_actor_start_checks_real_start_before_consuming_command(self):
        def wrong_start(_): raise RuntimeError('not at taught standby')
        self.driver.at = wrong_start
        self.arm.online = False
        self.arm.start(); self.arm.worker.join(timeout=1)
        self.assertEqual(self.arm.status()['state'], 'FAULT')
        self.assertFalse(any(r[0] == 'MOVE' for r in self.driver.records))

    def test_fresh_checkpoint_rejects_wrong_pose_and_conflicting_retransmission(self):
        cmd = command(self.p); self.arm.submit(cmd, self.arm.boot)
        self.arm.active = cmd; self.arm.checkpoint = uid(); self.arm.next_part = 'RIGHT'
        with self.arm.transaction() as db:
            db.execute('INSERT INTO placements VALUES(?,?,NULL)', (self.arm.checkpoint, cmd['command_id']))
        body = dict(cycle_id=cmd['cycle_id'], part='RIGHT', camera_id='cam2', frame_id=uid(),
                    place=pose(self.p['parts']['R3']['place_reference'], self.p))
        stale = copy.deepcopy(body); stale['place']['captured_at'] = '2000-01-01T00:00:00Z'
        with self.assertRaises(Fault): self.arm.placement(cmd['command_id'], self.arm.checkpoint, stale, self.arm.boot)
        self.arm.placement(cmd['command_id'], self.arm.checkpoint, body, self.arm.boot)
        different = copy.deepcopy(body); different['frame_id'] = uid()
        with self.assertRaises(Fault): self.arm.placement(cmd['command_id'], self.arm.checkpoint, different, self.arm.boot)

    def test_pause_ack_requires_hardware_stop_and_matching_resume(self):
        pause = dict(command_id=uid(), device_id='ARM', cycle_id=None, action='PAUSE', params={})
        self.arm.submit(pause, self.arm.boot)
        worker = threading.Thread(target=self.arm.gate)
        worker.start()
        deadline = time.monotonic()+1
        while not self.arm.paused and time.monotonic() < deadline: time.sleep(.01)
        self.assertEqual(self.arm.command(pause['command_id'])['state'], 'COMPLETED')
        self.assertEqual(self.driver.halts, 1)
        resume = dict(command_id=uid(), device_id='ARM', cycle_id=None, action='RESUME', params={'pause_command_id': uid()})
        with self.assertRaises(Fault): self.arm.submit(resume, self.arm.boot)
        resume['params']['pause_command_id'] = pause['command_id']
        self.arm.submit(resume, self.arm.boot)
        worker.join(timeout=1)
        self.assertFalse(worker.is_alive())
        self.assertFalse(self.arm.paused)


class FakeSdk:
    def __init__(self): self.pose, self.target, self.moving, self.jaw = [0., 0., 10., 0., 0., 0.], None, 0, 80
    def get_reference_frame(self): return 0
    def get_end_type(self): return 1
    def get_fresh_mode(self): return 0
    def get_tool_reference(self): return [0.]*6
    def get_coords(self): return self.pose[:]
    def get_error_information(self): return 0
    def is_moving(self): return self.moving
    def send_coords(self, pose, speed, mode): self.target = pose[:]; self.pose = pose[:]; return 1
    def is_in_position(self, target, mode): return int(max(errors(self.pose, target)) <= .5)
    def get_gripper_value(self): return self.jaw
    def set_gripper_value(self, value, speed): self.jaw = 51 if value < 60 else value; return 1
    def is_gripper_moving(self): return 0
    def stop(self): self.moving = 0; return 1
    def clear_queue(self): return 1
    def gripper_stop(self): return 1


class DriverTests(unittest.TestCase):
    def setUp(self):
        self.sdk, self.t = FakeSdk(), 0.
        class Evidence:
            def check(self, *args, **kwargs): return True
        def advance(seconds): self.t += seconds
        self.driver = MyCobotDriver({}, fixture(), Evidence(), self.sdk, clock=lambda: self.t, sleep=advance)

    def test_reached_position_and_orientation_not_ack_are_required(self):
        self.driver.move([0., 0., 12., 0., 0., 0.], lambda: False)
        self.sdk.send_coords = lambda *args: 1  # Firmware ACK, no actual movement.
        with self.assertRaises(RuntimeError): self.driver.move([0., 0., 14., 0., 0., 0.], lambda: False)

    def test_refresh_mode_cannot_send_a_claimed_linear_target(self):
        self.sdk.get_fresh_mode = lambda: 1
        with self.assertRaises(Fault) as caught:
            self.driver.move([0., 0., 12., 0., 0., 0.], lambda: False)
        self.assertEqual(caught.exception.body['code'], 'STALE_CALIBRATION')
        self.assertIsNone(self.sdk.target)

    def test_mode_change_during_pause_cannot_reissue_target(self):
        sends, gates = [], []
        def send(*args): sends.append(args); return 1
        self.sdk.send_coords = send
        def gate():
            gates.append(True)
            if len(sends) == 1:
                self.sdk.get_fresh_mode = lambda: 1
                return True
            return False
        with self.assertRaises(Fault): self.driver.move([0., 0., 12., 0., 0., 0.], gate)
        self.assertEqual(len(sends), 1)

    def test_halt_stops_before_clearing_queue_and_requires_ack(self):
        calls = []
        self.sdk.stop = lambda: calls.append('stop') or 1
        self.sdk.clear_queue = lambda: calls.append('clear') or 1
        self.driver.halt()
        self.assertEqual(calls, ['stop', 'clear'])
        self.sdk.clear_queue = lambda: None
        with self.assertRaises(Fault): self.driver.halt()

    def test_wrong_angle_or_lateral_drift_is_rejected(self):
        def drift(*args): self.sdk.pose[0] += 2; return 1
        self.sdk.send_coords = drift
        with self.assertRaises(Fault): self.driver.move([0., 0., 12., 0., 0., 0.], lambda: False)
        self.sdk.pose = [0., 0., 12., 0., 0., 4.]
        with self.assertRaises(Fault): self.driver.at([0., 0., 12., 0., 0., 0.])

    def test_euler_wrap_cannot_silently_request_large_controller_rotation(self):
        self.sdk.pose = [0., 0., 10., 0., 0., 179.]
        with self.assertRaises(Fault): self.driver.move([0., 0., 10., 0., 0., -179.], lambda: False)
        self.assertIsNone(self.sdk.target)

    def test_paused_segment_cannot_resume_after_manual_off_path_move(self):
        calls = 0
        def gate():
            nonlocal calls
            calls += 1
            if self.sdk.target is not None:
                self.sdk.pose[0] = 20.
                return True
            return False
        with self.assertRaises(Fault): self.driver.move([0., 0., 12., 0., 0., 0.], gate)

    def test_null_camera_evidence_or_fault_never_sends_a_target(self):
        self.sdk.get_error_information = lambda: None
        with self.assertRaises(Fault): self.driver.move([0., 0., 12., 0., 0., 0.], lambda: False)
        self.assertIsNone(self.sdk.target)

    def test_halt_does_not_change_a_stationary_loaded_grip(self):
        self.sdk.jaw = 51
        self.sdk.gripper_stop = lambda: self.fail('stationary gripper must retain its position')
        self.driver.halt()
        self.assertEqual(self.sdk.jaw, 51)

    def test_grip_requires_measured_range_and_rejects_none(self):
        self.driver.grip(40, [49, 53], lambda: False)
        self.sdk.get_gripper_value = lambda: None
        with self.assertRaises(Fault): self.driver.grip(40, [49, 53], lambda: False)


if __name__ == '__main__': unittest.main()
