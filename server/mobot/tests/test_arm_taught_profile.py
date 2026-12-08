"""Offline production-bundle tests with synthetic routes; no physical acceptance.

The fixtures deliberately do not copy field calibration or real joint poses.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[3]
SERVER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from factory_v1.common import Fault, uid
from devices.mycobot_pi.teach_model import new_project, resolve_sequence
from devices.mycobot_pi.taught_profile import (
    MODE, ORDER, TaughtProfile, bundle_digest, export_bundle, sequence_ids,
)


SPEC = dict(target_head_id='H2', target_arm_l_id='L2', target_arm_r_id='R3')
FULL = 'FAKE_FULL_41'


def fake_program():
    program = new_project()
    for name, angles, coords in (
        ('standby', [0., 0., 0., 0., 0., 0.], [50., -60., 420., -90., 0., -90.]),
        ('approach', [5., -5., 5., -5., 5., -5.], [60., -55., 400., -90., 5., -90.]),
        ('mount', [6., -6., 6., -6., 6., -6.], [62., -54., 398., -90., 6., -90.]),
    ):
        program['poses'][name] = dict(name='FAKE '+name, angles=angles, coords=coords,
                                     gripper=98, recorded_at='2020-01-01T00:00:00+00:00')
    steps = [dict(kind='move', pose='standby', speed=50)]
    for index, value in enumerate((48, 50, 25, 25)):
        steps.extend([
            dict(kind='move', pose='approach', speed=50),
            dict(kind='grip', label='FAKE close '+str(index), value=value,
                 expect_min=value, expect_max=value+6, speed=75),
            dict(kind='wait', label='FAKE grip settle', seconds=.1),
            dict(kind='move', pose='approach', speed=50),
            dict(kind='move', pose='approach', speed=50),
            dict(kind='move', pose='mount', speed=20),
            dict(kind='grip', label='FAKE open '+str(index), value=100,
                 expect_min=90, expect_max=100, speed=75),
            dict(kind='wait', label='FAKE release settle', seconds=.1),
            dict(kind='wait', label='FAKE clear', seconds=.1),
            dict(kind='move', pose='standby', speed=50),
        ])
    program['sequences'][FULL] = dict(name='Synthetic 41-step full route', part=None, side=None, steps=steps)
    # The default GUI practice selection is deliberately different from SPEC.
    return program


def fixture(approved=True, program=None, orders=None):
    """Return an isolated synthetic production bundle for adapter tests too."""
    program = fake_program() if program is None else program
    orders = [dict(spec=deepcopy(SPEC), sequence_id=FULL)] if orders is None else orders
    approval = {}
    if approved:
        approval = dict(approved_by='TEST ONLY', evidence='synthetic fixture, no hardware',
                        valid_until=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat())
    return export_bundle(json.dumps(program).encode('utf-8'), orders,
                         'test-route-v1', 'fake-layout', '/fake/teach.state.json', **approval)


def command(profile):
    return dict(command_id=uid(), device_id='ARM', cycle_id=uid(), action='ASSEMBLE',
                params=dict(execution_mode=MODE, route_id=profile.data['route_id'],
                            route_sha256=profile.route_sha256, spec=deepcopy(SPEC),
                            part_order=ORDER[:]))


def repin(data):
    data['route_sha256'] = bundle_digest(data)
    return data


class TaughtProfileTests(unittest.TestCase):
    def assert_invalid(self, data):
        with self.assertRaises((Fault, ValueError)):
            TaughtProfile(data).validate()

    def test_exact_41_step_route_is_preserved_with_speeds_and_grips(self):
        program = fake_program()
        profile = TaughtProfile(fixture(program=program))
        actual = profile.resolve_order(SPEC)
        self.assertEqual(len(actual), 41)
        self.assertEqual(actual, resolve_sequence(program, FULL))
        self.assertEqual([s['speed'] for s in actual if s['kind'] == 'move' and s['label'] == 'FAKE mount'], [20]*4)
        self.assertEqual([s['value'] for s in actual if s['kind'] == 'grip'], [48, 100, 50, 100, 25, 100, 25, 100])
        self.assertEqual(profile.validate_command(command(profile)), SPEC)

    def test_gui_selection_is_not_used_as_an_order_default(self):
        profile = TaughtProfile(fixture())
        self.assertEqual(profile.data['program']['assembly']['head'], 'HEAD1')
        self.assertEqual(profile.data['orders'][0]['spec'], SPEC)
        with self.assertRaises(Fault):
            profile.resolve_order(dict(SPEC, target_head_id='H1'))

    def test_mapping_covers_18_exact_roles_and_keeps_two_same_type_arm_picks(self):
        mappings = set()
        for head, left, right in itertools.product(('H1', 'H2'), ('L1', 'L2', 'L3'), ('R1', 'R2', 'R3')):
            specification = dict(target_head_id=head, target_arm_l_id=left, target_arm_r_id=right)
            keys = sequence_ids(specification)
            self.assertEqual(keys, ['BODY', 'HEAD'+head[-1], 'ARM'+left[-1]+'_L', 'ARM'+right[-1]+'_R'])
            mappings.add(tuple(keys))
        self.assertEqual(len(mappings), 18)
        self.assertEqual(sequence_ids(dict(target_head_id='H1', target_arm_l_id='L3', target_arm_r_id='R3'))[-2:],
                         ['ARM3_L', 'ARM3_R'])

    def test_distinct_approved_order_routes_are_selected_without_substitution(self):
        program = fake_program()
        orders = []
        for number, (head, left, right) in enumerate(itertools.product(('H1', 'H2'), ('L1', 'L2', 'L3'), ('R1', 'R2', 'R3'))):
            key = 'FAKE_COMBINATION_'+str(number)
            program['sequences'][key] = deepcopy(program['sequences'][FULL])
            program['sequences'][key]['steps'][1]['speed'] = number+1
            orders.append(dict(spec=dict(target_head_id=head, target_arm_l_id=left, target_arm_r_id=right), sequence_id=key))
        profile = TaughtProfile(fixture(program=program, orders=orders))
        for number, order in enumerate(orders):
            self.assertEqual(profile.resolve_order(order['spec'])[1]['speed'], number+1)

    def test_candidate_is_reviewable_but_not_executable(self):
        profile = TaughtProfile(fixture(approved=False))
        profile.validate(require_approved=False)
        self.assert_invalid(profile.data)
        with self.assertRaises(Fault):
            profile.resolve_order(SPEC)
        self.assertEqual(profile.server_settings()['allowed_specs'], [SPEC])

    def test_expired_future_naive_and_incomplete_approval_are_rejected(self):
        changes = [
            ('valid_until', (datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()),
            ('approved_at', (datetime.now(timezone.utc)+timedelta(days=2)).isoformat()),
            ('valid_until', '2099-01-01T00:00:00'),
            ('approved_at', 'invalid'),
            ('approved_by', ''), ('evidence', None),
        ]
        for key, value in changes:
            with self.subTest(field=key, value=value):
                data = fixture(); data['approval'][key] = value
                self.assert_invalid(repin(data))

    def test_modified_program_is_rejected_until_bundle_is_explicitly_reexported(self):
        data = fixture()
        data['program']['sequences'][FULL]['steps'][1]['speed'] += 1
        self.assert_invalid(data)

    def test_source_hash_is_over_exact_bytes_not_reserialized_json(self):
        program_bytes = ('\ufeff'+json.dumps(fake_program(), indent=4)).encode('utf-8')
        data = export_bundle(program_bytes, [dict(spec=SPEC, sequence_id=FULL)],
                             'test-route-v1', 'fake-layout', '/fake/teach.state.json')
        self.assertEqual(data['source_sha256'], hashlib.sha256(program_bytes).hexdigest())
        self.assertNotEqual(data['source_sha256'], hashlib.sha256(json.dumps(fake_program()).encode()).hexdigest())

    def test_approved_bundle_and_returned_steps_do_not_share_mutable_state(self):
        original = fixture()
        profile = TaughtProfile(original)
        wanted = profile.resolve_order(SPEC)
        original['program']['poses']['approach']['angles'][0] = 99
        returned = profile.data
        returned['orders'][0]['spec']['target_head_id'] = 'H1'
        returned['program']['poses']['approach']['coords'][0] = 999
        steps = profile.resolve_order(SPEC)
        steps[1]['angles'][0] = 125
        steps[2]['value'] = 0
        self.assertEqual(profile.resolve_order(SPEC), wanted)
        profile.validate()

    def test_server_settings_and_command_spec_are_independent_copies(self):
        profile = TaughtProfile(fixture())
        settings = profile.server_settings()
        self.assertEqual(settings['enabled_parts'], ['H2', 'L2', 'R3'])
        self.assertEqual(settings['taught_route_sha256'], profile.route_sha256)
        settings['allowed_specs'][0]['target_head_id'] = 'H1'
        result = profile.validate_command(command(profile))
        result['target_head_id'] = 'H1'
        self.assertEqual(profile.server_settings()['allowed_specs'], [SPEC])

    def test_command_must_match_route_id_hash_mode_order_and_exact_spec(self):
        profile = TaughtProfile(fixture())
        cases = [('route_id', 'another-route'), ('route_sha256', '0'*64),
                 ('execution_mode', 'cam2_cartesian_v1'),
                 ('part_order', ['HEAD', 'BODY', 'LEFT', 'RIGHT']),
                 ('spec', dict(SPEC, target_arm_r_id='R2'))]
        for field, value in cases:
            with self.subTest(field=field):
                cmd = command(profile); cmd['params'][field] = value
                with self.assertRaises(Fault):
                    profile.validate_command(cmd)

    def test_bad_execution_metadata_or_simulation_is_rejected_even_with_valid_hash(self):
        changes = [('version', True), ('execution_mode', 'other'), ('approved', 1),
                   ('route_id', ''), ('layout_id', ''), ('source_sha256', 'A'*64),
                   ('cycle_timeout_seconds', 0), ('cycle_timeout_seconds', 1801),
                   ('cycle_timeout_seconds', True), ('frame', dict(reference_frame=0, end_type=1, fresh_mode=0)),
                   ('frame', dict(reference_frame=False, end_type=0, fresh_mode=0)),
                   ('part_order', ['HEAD', 'LEFT', 'RIGHT'])]
        for field, value in changes:
            with self.subTest(field=field, value=value):
                data = fixture(); data[field] = value
                self.assert_invalid(repin(data))
        for field in ('simulation',):
            data = fixture(); data['program'][field] = True
            self.assert_invalid(repin(data))

    def test_missing_duplicate_unregistered_and_partial_routes_are_rejected(self):
        for mutation in ('none', 'duplicate', 'unknown', 'individual', 'empty'):
            with self.subTest(mutation=mutation):
                data = fixture()
                if mutation == 'none': data['orders'] = []
                elif mutation == 'duplicate': data['orders'].append(deepcopy(data['orders'][0]))
                elif mutation == 'unknown': data['orders'][0]['sequence_id'] = 'MISSING'
                elif mutation == 'individual':
                    data['program']['sequences']['HEAD2']['steps'] = deepcopy(data['program']['sequences'][FULL]['steps'])
                    data['orders'][0]['sequence_id'] = 'HEAD2'
                else: data['program']['sequences'][FULL]['steps'] = []
                self.assert_invalid(repin(data))

    def test_standby_reference_and_both_endpoints_must_match(self):
        for mutation in ('missing', 'coords', 'start', 'end', 'wait_end'):
            with self.subTest(mutation=mutation):
                data = fixture()
                steps = data['program']['sequences'][FULL]['steps']
                if mutation == 'missing': data['standby_pose_id'] = 'MISSING'
                elif mutation == 'coords': data['standby']['coords'][0] += 10
                elif mutation == 'start': steps[0]['pose'] = 'approach'
                elif mutation == 'end': steps[-1]['pose'] = 'approach'
                else: steps.append(dict(kind='wait', label='bad ending', seconds=1))
                self.assert_invalid(repin(data))

    def test_handoff_requires_state_path_and_valid_empty_range(self):
        for change in ({'teach_state_path': ''}, {'empty_gripper_range': [100, 90]},
                       {'empty_gripper_range': [0, 101]}, {'empty_gripper_range': [False, 100]},
                       {'empty_gripper_range': [90]}):
            with self.subTest(change=change):
                data = fixture(); data['handoff'].update(change)
                self.assert_invalid(repin(data))

    def test_last_grip_must_request_open_and_expect_empty_readback(self):
        for field, value in (('expect_min', 25), ('expect_max', 89), ('value', 25)):
            with self.subTest(field=field):
                data = fixture()
                last = [row for row in data['program']['sequences'][FULL]['steps'] if row['kind'] == 'grip'][-1]
                last[field] = value
                self.assert_invalid(repin(data))

    def test_too_long_route_and_no_gripper_release_are_rejected(self):
        data = fixture()
        steps = data['program']['sequences'][FULL]['steps']
        steps[1:1] = [dict(kind='wait', label='excess', seconds=0)]*256
        self.assert_invalid(repin(data))
        data = fixture()
        route = data['program']['sequences'][FULL]
        route['steps'] = [row for row in route['steps'] if row['kind'] != 'grip']
        self.assert_invalid(repin(data))

    def test_cli_candidate_export_has_no_robot_import_and_will_not_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source, output = folder/'fake-program.json', folder/'route.json'
            source.write_text(json.dumps(fake_program()), encoding='utf-8')
            environment = dict(os.environ)
            environment.pop('PYTHONPATH', None)
            # Isolated interpreter imports only the two explicit source roots.
            bootstrap = ("import sys,runpy; sys.path[:0]=sys.argv[1:3]; "
                         "sys.argv=['taught_profile']+sys.argv[3:]; "
                         "runpy.run_module('devices.mycobot_pi.taught_profile',run_name='__main__'); "
                         "assert not any(k.startswith('pymycobot') for k in sys.modules)")
            base = [sys.executable, '-I', '-X', 'utf8', '-B', '-c', bootstrap, str(REPO), str(SERVER)]
            help_result = subprocess.run(base+['--help'], env=environment, cwd=folder,
                                         capture_output=True, text=True, encoding='utf-8', timeout=15)
            self.assertEqual(help_result.returncode, 0, help_result.stderr)
            args = ['--program', str(source), '--sequence', FULL, '--head', 'H2', '--left', 'L2', '--right', 'R3',
                    '--route-id', 'test-route-v1', '--layout-id', 'fake-layout',
                    '--teach-state', '/fake/teach.state.json', '--output', str(output)]
            exported = subprocess.run(base+args, env=environment, cwd=folder,
                                      capture_output=True, text=True, encoding='utf-8', timeout=15)
            self.assertEqual(exported.returncode, 0, exported.stderr)
            report = json.loads(exported.stdout)
            self.assertIs(report['approved'], False)
            self.assertIs(report['robot_connected'], False)
            before = output.read_bytes()
            self.assert_invalid(json.loads(before))
            repeated = subprocess.run(base+args, env=environment, cwd=folder,
                                      capture_output=True, text=True, encoding='utf-8', timeout=15)
            self.assertNotEqual(repeated.returncode, 0)
            self.assertEqual(output.read_bytes(), before)

    def test_cli_order_manifest_exports_distinct_routes_and_rejects_ambiguous_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source, manifest, output = folder/'program.json', folder/'orders.json', folder/'route.json'
            program = fake_program()
            program['sequences']['SECOND'] = deepcopy(program['sequences'][FULL])
            program['sequences']['SECOND']['steps'][1]['speed'] = 37
            mappings = [dict(spec=SPEC, sequence_id=FULL),
                        dict(spec=dict(SPEC, target_head_id='H1'), sequence_id='SECOND')]
            source.write_text(json.dumps(program), encoding='utf-8')
            manifest.write_text(json.dumps(mappings), encoding='utf-8-sig')
            bootstrap = ("import sys,runpy; sys.path[:0]=sys.argv[1:3]; "
                         "sys.argv=['taught_profile']+sys.argv[3:]; "
                         "runpy.run_module('devices.mycobot_pi.taught_profile',run_name='__main__'); "
                         "assert not any(k.startswith('pymycobot') for k in sys.modules)")
            base = [sys.executable, '-I', '-X', 'utf8', '-B', '-c', bootstrap, str(REPO), str(SERVER),
                    '--program', str(source), '--route-id', 'multiple-orders', '--layout-id', 'fake-layout',
                    '--teach-state', '/fake/state.json', '--output', str(output)]
            def run(*args):
                return subprocess.run(base+list(args), cwd=folder, capture_output=True,
                                      text=True, encoding='utf-8', timeout=15)
            for arguments in (['--orders', str(manifest), '--head', 'H1'],
                              ['--orders', str(manifest), '--sequence', FULL],
                              ['--sequence', FULL, '--head', 'H2']):
                rejected = run(*arguments)
                self.assertNotEqual(rejected.returncode, 0)
                self.assertFalse(output.exists())
            for bad in ({'orders': mappings}, [], mappings*10,
                        [dict(mappings[0], extra=True)],
                        [dict(spec=dict(SPEC, target_arm_r_id='L1'), sequence_id=FULL)]):
                manifest.write_text(json.dumps(bad), encoding='utf-8')
                rejected = run('--orders', str(manifest))
                self.assertNotEqual(rejected.returncode, 0)
                self.assertFalse(output.exists())
            manifest.write_text(json.dumps(mappings), encoding='utf-8-sig')
            exported = run('--orders', str(manifest))
            self.assertEqual(exported.returncode, 0, exported.stderr)
            data = json.loads(output.read_text(encoding='utf-8'))
            self.assertEqual(data['orders'], mappings)
            self.assertEqual(data['program']['sequences']['SECOND'], program['sequences']['SECOND'])
            self.assertIs(data['approved'], False)
            self.assertEqual(json.loads(exported.stdout)['arm']['allowed_specs'], [m['spec'] for m in mappings])
            self.assert_invalid(data)


if __name__ == '__main__':
    unittest.main()
