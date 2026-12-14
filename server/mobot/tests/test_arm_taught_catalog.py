"""Synthetic catalog checks only: no real calibration, device, GUI or approval."""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from devices.mycobot_pi.teach_model import new_project, resolve_sequence
from devices.mycobot_pi.taught_catalog import compile_catalog, write_catalog
from devices.mycobot_pi.taught_profile import export_bundle, TaughtProfile
from factory_v1.common import Fault


FULL_A, FULL_B = 'FULL41_A', 'FULL41_B'
ROLE_IDS = dict(B='BODY', H1='HEAD1', H2='HEAD2', L1='ARM1_L', L2='ARM2_L',
                L3='ARM3_L', R1='ARM1_R', R2='ARM2_R', R3='ARM3_R')


def order(head='H2', left='L2', right='R3'):
    return dict(target_head_id=head, target_arm_l_id=left, target_arm_r_id=right)


def fake_catalog_program():
    """Nine part routes make 46 steps; two explicit full-route samples have 41."""
    program = new_project()
    for key, angles in [('standby', [0.]*6), ('approach', [5., -5., 5., -5., 5., -5.]),
                        ('mount', [6., -6., 6., -6., 6., -6.])]:
        program['poses'][key] = dict(name='FAKE '+key, angles=angles,
                                     coords=[50., -60., 400., -90., 0., -90.], gripper=98,
                                     recorded_at='2020-01-01T00:00:00+00:00')
    for index, (role, key) in enumerate(ROLE_IDS.items()):
        value = 48 if role == 'B' else 50 if role.startswith('H') else 25
        rows = [dict(kind='move', pose='standby', speed=50),
                dict(kind='move', pose='approach', speed=50-index),
                dict(kind='grip', label='FAKE '+role+' close', value=value, speed=75,
                     expect_min=value, expect_max=value+6),
                dict(kind='wait', label='FAKE '+role+' settle', seconds=.1),
                dict(kind='move', pose='approach', speed=50),
                dict(kind='move', pose='mount', speed=20),
                dict(kind='grip', label='FAKE '+role+' open', value=100, speed=75,
                     expect_min=90, expect_max=100),
                dict(kind='wait', label='FAKE '+role+' released', seconds=.1),
                dict(kind='move', pose='approach', speed=50),
                dict(kind='move', pose='standby', speed=50)]
        if role != 'B':
            rows[8:8] = [dict(kind='wait', label='FAKE pause', seconds=.1),
                         dict(kind='move', pose='approach', speed=40)]
        program['sequences'][key]['steps'] = rows
    for name, head, left, right in [(FULL_A, 'H1', 'L1', 'R1'), (FULL_B, 'H2', 'L2', 'R3')]:
        raw = [deepcopy(step) for role in ('B', head, left, right)
               for step in program['sequences'][ROLE_IDS[role]]['steps']]
        trimmed, removed = [], 0
        for row in raw:
            if row['kind'] == 'wait' and removed < 5:
                removed += 1
            else:
                trimmed.append(row)
        trimmed[0]['speed'] = 31 if name == FULL_A else 37
        program['sequences'][name] = dict(name='FAKE '+name, part=None, side=None, steps=trimmed)
    return program


def encoded(program):
    return json.dumps(program, ensure_ascii=False).encode('utf-8')


def full_overrides():
    return [dict(spec=order('H1', 'L1', 'R1'), sequence_id=FULL_A),
            dict(spec=order(), sequence_id=FULL_B)]


class CatalogTests(unittest.TestCase):
    def test_18_specs_copy_exact_raw_part_order_speeds_and_two_same_type_arm_picks(self):
        program = fake_catalog_program()
        result = compile_catalog(encoded(program))
        self.assertEqual(len(result['orders']), 18)
        self.assertEqual(len({json.dumps(row['spec'], sort_keys=True) for row in result['orders']}), 18)
        self.assertEqual(result['roles'], ROLE_IDS)
        self.assertFalse(result['approved'])
        self.assertFalse(result['robot_connected'])
        for mapping in result['orders']:
            spec = mapping['spec']
            parts = ['BODY', ROLE_IDS[spec['target_head_id']], ROLE_IDS[spec['target_arm_l_id']],
                     ROLE_IDS[spec['target_arm_r_id']]]
            expected = [step for key in parts for step in program['sequences'][key]['steps']]
            actual = result['program']['sequences'][mapping['sequence_id']]
            self.assertEqual(actual['steps'], expected)
            self.assertEqual(len(actual['steps']), 46)
            self.assertIsNone(actual['part'])
            self.assertIsNone(actual['side'])
            self.assertEqual([s['value'] for s in actual['steps'] if s['kind'] == 'grip'],
                             [48, 100, 50, 100, 25, 100, 25, 100])
        same = next(row for row in result['routes'] if row['spec'] == order('H1', 'L3', 'R3'))
        self.assertEqual(same['source_sequence_ids'][-2:], ['ARM3_L', 'ARM3_R'])

    def test_two_explicit_full41_overrides_preserve_every_step_and_other16_are46(self):
        program = fake_catalog_program()
        result = compile_catalog(encoded(program), overrides=full_overrides())
        for row in result['routes']:
            if row['origin'] == 'override':
                self.assertIn(row['sequence_id'], (FULL_A, FULL_B))
                self.assertEqual(row['step_count'], 41)
                self.assertEqual(row['source_sequence_ids'], [row['sequence_id']])
            else:
                self.assertEqual(row['step_count'], 46)
        self.assertEqual(sum(row['origin'] == 'override' for row in result['routes']), 2)
        for key in (FULL_A, FULL_B):
            self.assertEqual(result['program']['sequences'][key], program['sequences'][key])

    def test_full_route_names_and_gui_selection_are_never_inferred_as_overrides(self):
        program = fake_catalog_program()
        program['assembly'].update(head='HEAD2', left='ARM2_L', right='ARM3_R')
        program['sequences'][FULL_B]['name'] = 'H2 L2 R3 BODY approved full 41'
        result = compile_catalog(encoded(program))
        self.assertTrue(all(row['origin'] == 'generated' for row in result['routes']))
        self.assertNotIn(FULL_B, [row['sequence_id'] for row in result['orders']])

    def test_metadata_not_names_or_id_suffixes_defines_all_nine_roles(self):
        program = fake_catalog_program()
        for role, key in ROLE_IDS.items():
            if key == 'BODY':
                continue
            renamed = 'CUSTOM_'+key+'_WRONG_SUFFIX'
            program['sequences'][renamed] = program['sequences'].pop(key)
            program['sequences'][renamed]['name'] = 'same misleading name'
            for field in ('head', 'left', 'right'):
                if program['assembly'][field] == key:
                    program['assembly'][field] = renamed
        result = compile_catalog(encoded(program))
        self.assertEqual(result['roles']['H2'], 'CUSTOM_HEAD2_WRONG_SUFFIX')
        self.assertEqual(result['roles']['R3'], 'CUSTOM_ARM3_R_WRONG_SUFFIX')

    def test_duplicate_role_rejected_unless_explicitly_selected_and_custom_body_is_preserved(self):
        program = fake_catalog_program()
        for role in ('B', 'H2'):
            program['sequences']['CUSTOM_'+role] = deepcopy(program['sequences'][ROLE_IDS[role]])
        original_body = deepcopy(program['sequences']['BODY'])
        with self.assertRaisesRegex(ValueError, '중복'):
            compile_catalog(encoded(program))
        result = compile_catalog(encoded(program), roles={'B': 'CUSTOM_B', 'H2': 'CUSTOM_H2'})
        self.assertEqual(result['roles']['B'], 'CUSTOM_B')
        self.assertEqual(result['program']['sequences']['BODY'], original_body)
        self.assertEqual(result['routes'][-1]['source_sequence_ids'][:2], ['CUSTOM_B', 'CUSTOM_H2'])

    def test_missing_wrong_side_and_unknown_role_maps_are_rejected(self):
        program = fake_catalog_program()
        for roles in ([], {'unknown': 'BODY'}, {'H1': 'HEAD2'}, {'L1': 'ARM1_R'}, {'R1': 'missing'}, {'B': None}):
            with self.subTest(roles=roles), self.assertRaises(ValueError):
                compile_catalog(encoded(program), roles=roles)
        del program['sequences']['HEAD2']
        with self.assertRaisesRegex(ValueError, 'H2'):
            compile_catalog(encoded(program))

    def test_body_id_can_belong_to_head_when_body_uses_custom_id(self):
        program = fake_catalog_program()
        program['sequences']['SOURCE_B'] = program['sequences'].pop('BODY')
        program['sequences']['BODY'] = program['sequences'].pop('HEAD1')
        program['assembly'].update(head='BODY', include_body=False)
        original = deepcopy(program)
        result = compile_catalog(encoded(program))
        self.assertEqual(result['roles']['B'], 'SOURCE_B')
        self.assertEqual(result['roles']['H1'], 'BODY')
        self.assertEqual(result['program']['sequences']['BODY']['part'], 'H1')
        self.assertNotIn('HEAD1', result['program']['sequences'])
        for key, route in original['sequences'].items():
            self.assertEqual(result['program']['sequences'][key], route)
        first = result['orders'][0]
        expected = [deepcopy(step) for key in ('SOURCE_B', 'BODY', 'ARM1_L', 'ARM1_R')
                    for step in original['sequences'][key]['steps']]
        self.assertEqual(result['program']['sequences'][first['sequence_id']]['steps'], expected)
        self.assertEqual(program, original)

    def test_same_angles_with_different_standby_id_are_not_silently_connected(self):
        program = fake_catalog_program()
        program['poses']['alias'] = deepcopy(program['poses']['standby'])
        program['sequences']['HEAD2']['steps'][0]['pose'] = 'alias'
        with self.assertRaisesRegex(ValueError, 'pose ID'):
            compile_catalog(encoded(program))

    def test_empty_incomplete_nonstandby_end_and_closed_last_grip_are_rejected(self):
        for failure in ('empty', 'first_wait', 'last_wait', 'end_elsewhere', 'closed', 'low_reading', 'no_grip'):
            with self.subTest(failure=failure):
                program = fake_catalog_program()
                raw = program['sequences']['ARM3_R']['steps']
                if failure == 'empty': raw.clear()
                if failure == 'first_wait': raw[0] = dict(kind='wait', label='wait', seconds=.1)
                if failure == 'last_wait': raw[-1] = dict(kind='wait', label='wait', seconds=.1)
                if failure == 'end_elsewhere': raw[-1]['pose'] = 'mount'
                if failure in ('closed', 'low_reading'):
                    grip = next(row for row in reversed(raw) if row['kind'] == 'grip')
                    grip['value' if failure == 'closed' else 'expect_min'] = 25
                if failure == 'no_grip':
                    program['sequences']['ARM3_R']['steps'] = [row for row in raw if row['kind'] != 'grip']
                with self.assertRaises(ValueError): compile_catalog(encoded(program))

    def test_override_spec_shape_duplicates_partial_route_and_missing_route_rejected(self):
        program = fake_catalog_program()
        invalid = [{}, [dict(spec=order(), sequence_id='missing')],
                   [dict(spec=order(), sequence_id='HEAD2')], full_overrides()*2,
                   [dict(spec=order(left='L4'), sequence_id=FULL_B)],
                   [dict(spec=dict(order(), extra=True), sequence_id=FULL_B)],
                   [dict(spec=order(), sequence_id=FULL_B, approved=True)]]
        for overrides in invalid:
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                compile_catalog(encoded(program), overrides=overrides)

    def test_override_must_end_at_same_standby_with_empty_gripper(self):
        program = fake_catalog_program()
        program['sequences'][FULL_B]['steps'][-1]['pose'] = 'approach'
        with self.assertRaisesRegex(ValueError, 'pose ID'):
            compile_catalog(encoded(program), overrides=full_overrides())

    def test_generated_id_collision_never_replaces_existing_route_even_if_identical(self):
        program = fake_catalog_program()
        generated = compile_catalog(encoded(program))
        key = generated['orders'][0]['sequence_id']
        program['sequences'][key] = deepcopy(generated['program']['sequences'][key])
        before = deepcopy(program)
        with self.assertRaisesRegex(ValueError, '이미 있습니다'):
            compile_catalog(encoded(program))
        self.assertEqual(program, before)

    def test_repeat_is_deterministic_inputs_unchanged_and_outputs_do_not_alias_each_other(self):
        program, overrides, roles = fake_catalog_program(), full_overrides(), dict(H1='HEAD1')
        payload = encoded(program)
        saved = deepcopy((program, overrides, roles))
        first = compile_catalog(payload, overrides, roles)
        second = compile_catalog(payload, overrides, roles)
        self.assertEqual(first, second)
        self.assertEqual((program, overrides, roles), saved)
        first['program']['sequences']['BODY']['steps'][0]['speed'] = 7
        first['orders'][0]['spec']['target_head_id'] = 'H2'
        first['roles']['H1'] = 'other'
        first['routes'][0]['source_sequence_ids'].append('other')
        self.assertEqual(second, compile_catalog(payload, overrides, roles))
        self.assertEqual(first['routes'][0]['spec']['target_head_id'], 'H1')
        generated_key = first['orders'][1]['sequence_id']
        self.assertEqual(first['program']['sequences'][generated_key]['steps'][0]['speed'], 50)

    def test_file_hashes_match_written_bytes_and_source_hash_includes_bom(self):
        payload = b'\xef\xbb\xbf'+encoded(fake_catalog_program())
        result = compile_catalog(payload, overrides=full_overrides())
        self.assertEqual(result['source_sha256'], hashlib.sha256(payload).hexdigest())
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)/'catalog'
            write_catalog(result, output)
            for file, key in [('composed-program.json', 'program_sha256'), ('order-map.json', 'orders_sha256')]:
                self.assertEqual(hashlib.sha256((output/file).read_bytes()).hexdigest(), result[key])
            report = json.loads((output/'report.json').read_text(encoding='utf-8'))
            self.assertNotIn('program', report)
            self.assertNotIn('orders', report)
            self.assertFalse(report['approved'])

    def test_resolved_hash_covers_pose_changes_and_raw_hash_preserves_steps(self):
        program = fake_catalog_program()
        first = compile_catalog(encoded(program))
        program['poses']['mount']['angles'][0] += 1
        second = compile_catalog(encoded(program))
        self.assertEqual(first['routes'][0]['raw_steps_sha256'], second['routes'][0]['raw_steps_sha256'])
        self.assertNotEqual(first['routes'][0]['resolved_steps_sha256'], second['routes'][0]['resolved_steps_sha256'])
        self.assertNotEqual(first['program_sha256'], second['program_sha256'])

    def test_existing_boundary_validator_is_used_and_its_failure_is_not_ignored(self):
        with patch('devices.mycobot_pi.taught_catalog.build_assembly', side_effect=ValueError('boundary failure')):
            with self.assertRaisesRegex(ValueError, 'boundary failure'):
                compile_catalog(encoded(fake_catalog_program()), overrides=full_overrides())

    def test_oversized_composed_route_simulation_and_nonbytes_are_rejected(self):
        program = fake_catalog_program()
        program['sequences']['BODY']['steps'][1:1] = [dict(kind='wait', label='wait', seconds=0)]*220
        with self.assertRaisesRegex(ValueError, '256'):
            compile_catalog(encoded(program))
        program = fake_catalog_program(); program['simulation'] = True
        for payload in (encoded(program), None, '{}', b'{broken', b'\xff'):
            with self.subTest(payload=type(payload)), self.assertRaises(ValueError):
                compile_catalog(payload)

    def test_compiled_18_routes_export_as_unapproved_profile_without_auto_approval(self):
        result = compile_catalog(encoded(fake_catalog_program()), overrides=full_overrides())
        bundle = export_bundle(encoded(result['program']), result['orders'],
                               'fake-catalog', 'fake-layout', '/fake/teach.state.json')
        profile = TaughtProfile(bundle).validate(require_approved=False)
        self.assertEqual(len(profile.server_settings()['allowed_specs']), 18)
        self.assertFalse(bundle['approved'])
        with self.assertRaises(Fault): profile.resolve_order(order())
        for mapping in result['orders']:
            self.assertEqual(resolve_sequence(bundle['program'], mapping['sequence_id']),
                             resolve_sequence(result['program'], mapping['sequence_id']))


class CatalogCliTests(unittest.TestCase):
    def test_modified_output_or_approval_cannot_be_written_with_stale_report(self):
        original = compile_catalog(encoded(fake_catalog_program()))
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp)/'catalog'
            for field in ('program', 'orders', 'approved', 'robot_connected'):
                with self.subTest(field=field):
                    catalog = deepcopy(original)
                    if field == 'program':
                        catalog[field]['sequences']['BODY']['steps'][0]['speed'] = 7
                    elif field == 'orders':
                        catalog[field][0]['sequence_id'] = FULL_A
                    else:
                        catalog[field] = True
                    with self.assertRaises(ValueError): write_catalog(catalog, target)
                    self.assertFalse(target.exists())

    def test_new_directory_only_even_if_existing_directory_is_empty(self):
        catalog = compile_catalog(encoded(fake_catalog_program()))
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp)/'existing'
            target.mkdir()
            with self.assertRaises(FileExistsError): write_catalog(catalog, target)
            self.assertEqual(list(target.iterdir()), [])
            sentinel = target/'composed-program.json'; sentinel.write_bytes(b'KEEP')
            with self.assertRaises(FileExistsError): write_catalog(catalog, target)
            self.assertEqual(sentinel.read_bytes(), b'KEEP')

    def test_partial_write_failure_removes_only_files_created_by_this_export(self):
        catalog = compile_catalog(encoded(fake_catalog_program()))
        original_open = Path.open
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp)/'new'
            def failing_open(path, *args, **kwargs):
                if path.name == 'report.json':
                    (target/'foreign.txt').write_text('KEEP', encoding='utf-8')
                    raise OSError('disk full')
                return original_open(path, *args, **kwargs)
            with patch('pathlib.Path.open', new=failing_open), self.assertRaisesRegex(OSError, 'disk full'):
                write_catalog(catalog, target)
            self.assertEqual([p.name for p in target.iterdir()], ['foreign.txt'])

    def test_isolated_cli_help_export_and_refusal_never_import_sdk_or_connect(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder/'sitecustomize.py').write_text(
                "import sys\n"
                "class DenyHardware:\n"
                " def find_spec(self, fullname, *args):\n"
                "  if fullname.split('.')[0] in ('pymycobot','serial','cv2','tkinter'): raise RuntimeError(fullname)\n"
                "sys.meta_path.insert(0,DenyHardware())\n", encoding='utf-8')
            env = dict(os.environ, PYTHONPATH=str(folder), PYTHONDONTWRITEBYTECODE='1')
            script = REPO/'devices/mycobot_pi/taught_catalog.py'
            base = [sys.executable, '-X', 'utf8', '-B', str(script)]
            help_result = subprocess.run(base+['--help'], cwd=folder, env=env, text=True,
                                         encoding='utf-8', capture_output=True, timeout=20)
            self.assertEqual(help_result.returncode, 0, help_result.stderr)
            source, overrides, roles = folder/'source.json', folder/'overrides.json', folder/'roles.json'
            source.write_bytes(encoded(fake_catalog_program()))
            overrides.write_bytes(encoded(full_overrides()))
            roles.write_bytes(encoded({'H2': 'HEAD2'}))
            target = folder/'new-catalog'
            args = ['--program', str(source), '--overrides', str(overrides), '--roles', str(roles), '--output-dir', str(target)]
            completed = subprocess.run(base+args, cwd=folder, env=env, text=True,
                                       encoding='utf-8', capture_output=True, timeout=20)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            summary = json.loads(completed.stdout)
            self.assertEqual((summary['order_count'], summary['generated_count'], summary['preserved_count']), (18, 16, 2))
            self.assertFalse(summary['approved'])
            self.assertFalse(summary['robot_connected'])
            before = {path.name: path.read_bytes() for path in target.iterdir()}
            again = subprocess.run(base+args, cwd=folder, env=env, text=True,
                                   encoding='utf-8', capture_output=True, timeout=20)
            self.assertNotEqual(again.returncode, 0)
            self.assertIn('error:', again.stderr)
            self.assertEqual({path.name: path.read_bytes() for path in target.iterdir()}, before)
            self.assertEqual(source.read_bytes(), encoded(fake_catalog_program()))


if __name__ == '__main__':
    unittest.main()
