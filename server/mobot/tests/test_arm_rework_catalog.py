"""Offline candidate generation only; no physical acceptance or robot calls."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from tests.test_arm_taught_catalog import encoded, fake_catalog_program, ROLE_IDS
from devices.mycobot_pi.taught_catalog import compile_catalog
from devices.mycobot_pi.taught_profile import bundle_digest, export_bundle, TaughtProfile
from devices.mycobot_pi.taught_rework_catalog import compile_rework_catalog, write_rework_catalog
from factory_v1.common import Fault


def fixture():
    catalog = compile_catalog(encoded(fake_catalog_program()))
    return export_bundle(encoded(catalog['program']), catalog['orders'], 'fake-rework',
                         'fake-layout', '/fake/teach-state.json')


class ReworkCatalogTests(unittest.TestCase):
    def test_all54_use_exact_part_and_side_and_preserve_input_without_approval(self):
        source = fixture()
        first = source['orders'][0]['spec']
        source['rework_routes'] = [dict(spec=deepcopy(first), slot='LEFT', sequence_id='ARM1_L',
                                        evidence='FAKE original registration')]
        source['route_sha256'] = bundle_digest(source)
        before = deepcopy(source)
        result = compile_rework_catalog(source)
        self.assertEqual(source, before)
        self.assertEqual(len(result['candidates']), 54)
        self.assertEqual(result['registered'], source['rework_routes'])
        self.assertEqual(result['roles'], {k: v for k, v in ROLE_IDS.items() if k != 'B'})
        self.assertFalse(result['approved'])
        self.assertFalse(result['robot_connected'])
        self.assertEqual(sum(row['evidence'] is None for row in result['candidates']), 53)
        fields = dict(HEAD='target_head_id', LEFT='target_arm_l_id', RIGHT='target_arm_r_id')
        for row in result['candidates']:
            self.assertEqual(row['sequence_id'], ROLE_IDS[row['spec'][fields[row['slot']]]])
        candidate = deepcopy(source)
        candidate['rework_routes'] = result['candidates']
        candidate['route_sha256'] = bundle_digest(candidate)
        with self.assertRaises(Fault):
            TaughtProfile(candidate).validate(require_approved=False)

    def test_metadata_ambiguity_requires_explicit_id_and_does_not_transfer_evidence(self):
        source = fixture()
        source['rework_routes'] = [dict(spec=deepcopy(source['orders'][0]['spec']), slot='LEFT',
                                        sequence_id='ARM1_L', evidence='FAKE old route')]
        source['program']['sequences']['alternative'] = deepcopy(source['program']['sequences']['ARM1_L'])
        source['route_sha256'] = bundle_digest(source)
        with self.assertRaises(Fault):
            compile_rework_catalog(source)
        result = compile_rework_catalog(source, {'L1': 'alternative'})
        self.assertFalse(result['registered'])
        self.assertTrue(all(row['evidence'] is None for row in result['candidates']))
        with self.assertRaises(Fault):
            compile_rework_catalog(source, {'L1': 'ARM1_R'})

    def test_no_body_unknown_role_or_invalid_return_path(self):
        for roles in ({'B': 'BODY'}, {'L4': 'ARM1_L'}):
            with self.subTest(roles=roles), self.assertRaises(Fault):
                compile_rework_catalog(fixture(), roles)
        source = fixture()
        source['program']['sequences']['ARM2_R']['steps'][-1]['pose'] = 'approach'
        source['route_sha256'] = bundle_digest(source)
        with self.assertRaises(Fault):
            compile_rework_catalog(source)

    def test_partial_orders_need_only_their_roles_and_export_does_not_overwrite(self):
        source = fixture()
        source['orders'] = source['orders'][:1]
        del source['program']['sequences']['ARM3_R']
        source['route_sha256'] = bundle_digest(source)
        result = compile_rework_catalog(source)
        self.assertEqual(len(result['candidates']), 3)
        self.assertEqual(set(result['roles']), {'H1', 'L1', 'R1'})
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)/'candidate'
            write_rework_catalog(result, target)
            before = {p.name: p.read_bytes() for p in target.iterdir()}
            self.assertEqual(json.loads(before['report.json'])['candidate_count'], 3)
            self.assertEqual(json.loads(before['registered-rework-routes.json']), [])
            with self.assertRaises(FileExistsError):
                write_rework_catalog(result, target)
            self.assertEqual(before, {p.name: p.read_bytes() for p in target.iterdir()})


if __name__ == '__main__':
    unittest.main()
