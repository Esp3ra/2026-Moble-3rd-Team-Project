"""Readiness checks stay live while unchanged route structures are cached.

Synthetic profiles and a local journal only; no UART or physical acceptance.
"""
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.test_arm_taught_profile import fixture, FULL
from tests.test_arm_rework_catalog import fixture as catalog_fixture
from devices.mycobot_pi.adapter import ArmAdapter
from devices.mycobot_pi.taught_profile import TaughtProfile, bundle_digest
from devices.mycobot_pi.taught_rework_catalog import compile_rework_catalog
from factory_v1.common import Fault


class ProfileValidationCacheTests(unittest.TestCase):
    def adapter(self, profile):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        driver = SimpleNamespace(bind=lambda *_: None)
        arm = ArmAdapter(dict(execution_mode='taught_joint_v1',
                              journal_path=str(Path(directory.name)/'journal.sqlite3')),
                         driver, profile)
        arm.online = True
        self.addCleanup(arm.close)
        return arm

    def test_repeated_54_route_status_reads_do_not_revalidate_route_structures(self):
        data = catalog_fixture()
        rows = compile_rework_catalog(data)['candidates']
        for row in rows:
            row['evidence'] = 'Synthetic test only; no physical acceptance'
        data['rework_routes'] = rows
        approved = fixture()
        data['approved'], data['approval'] = True, approved['approval']
        data['route_sha256'] = bundle_digest(data)
        profile = TaughtProfile(data)
        arm = self.adapter(profile)
        with patch.object(profile, '_checked_steps', wraps=profile._checked_steps) as checked:
            self.assertEqual(arm.status()['state'], 'IDLE')
            first_count = checked.call_count
            self.assertEqual(first_count, 18+54)
            for _ in range(12):
                self.assertEqual(arm.status()['state'], 'IDLE')
            self.assertEqual(checked.call_count, first_count)

    def test_cached_status_rechecks_expiry_and_clock_before_approval(self):
        profile = TaughtProfile(fixture())
        arm = self.adapter(profile)
        self.assertEqual(arm.status()['state'], 'IDLE')
        approval = profile.data['approval']
        approved_at = datetime.fromisoformat(approval['approved_at'])
        expiry = datetime.fromisoformat(approval['valid_until'])
        with patch('devices.mycobot_pi.taught_profile.datetime', wraps=datetime) as clock:
            for invalid_time in (expiry, approved_at-timedelta(seconds=1)):
                clock.now.return_value = invalid_time
                self.assertEqual(arm.status()['state'], 'UNKNOWN')
                with self.assertRaises(Fault):
                    profile.validate(require_approved=False)
            clock.now.return_value = approved_at+timedelta(seconds=1)
            self.assertEqual(arm.status()['state'], 'IDLE')

    def test_cached_candidate_is_never_accepted_for_production(self):
        profile = TaughtProfile(fixture(approved=False))
        profile.validate(require_approved=False)
        arm = self.adapter(profile)
        self.assertEqual(arm.status()['state'], 'UNKNOWN')
        with self.assertRaises(Fault):
            profile.validate()
        profile.validate(require_approved=False)

    def test_in_memory_route_mutation_rejects_then_recovers_when_restored(self):
        profile = TaughtProfile(fixture())
        arm = self.adapter(profile)
        self.assertEqual(arm.status()['state'], 'IDLE')
        angles = profile._data['program']['poses']['approach']['angles']
        original = angles[0]
        angles[0] += 1
        self.assertEqual(arm.status()['state'], 'UNKNOWN')
        angles[0] = original
        self.assertEqual(arm.status()['state'], 'IDLE')

    def test_equal_json_with_wrong_container_type_cannot_reuse_cache(self):
        profile = TaughtProfile(fixture())
        arm = self.adapter(profile)
        self.assertEqual(arm.status()['state'], 'IDLE')
        pose = profile._data['program']['poses']['approach']
        pose['angles'] = tuple(pose['angles'])
        self.assertEqual(bundle_digest(profile._data), profile.route_sha256)
        self.assertEqual(arm.status()['state'], 'UNKNOWN')
        pose['angles'] = list(pose['angles'])
        self.assertEqual(arm.status()['state'], 'IDLE')

    def test_public_route_hash_and_approval_changes_cannot_reuse_cache(self):
        profile = TaughtProfile(fixture())
        arm = self.adapter(profile)
        self.assertEqual(arm.status()['state'], 'IDLE')
        original_hash = profile.route_sha256
        profile.route_sha256 = '0'*64
        self.assertEqual(arm.status()['state'], 'UNKNOWN')
        profile.route_sha256 = original_hash
        original_approval = deepcopy(profile._data['approval'])
        profile._data['approval']['evidence'] = None
        self.assertEqual(arm.status()['state'], 'UNKNOWN')
        profile._data['approval'] = original_approval
        self.assertEqual(arm.status()['state'], 'IDLE')

    def test_failed_structure_is_not_cached_and_repaired_snapshot_is_revalidated(self):
        data = fixture()
        data['program']['sequences'][FULL]['steps'][1]['speed'] = 0
        data['route_sha256'] = bundle_digest(data)
        profile = TaughtProfile(data)
        arm = self.adapter(profile)
        self.assertEqual(arm.status()['state'], 'UNKNOWN')
        # Explicitly repin the repaired private test snapshot. Production loads
        # a new TaughtProfile for a new approved bundle instead.
        profile._data['program']['sequences'][FULL]['steps'][1]['speed'] = 50
        profile._data['route_sha256'] = bundle_digest(profile._data)
        profile.route_sha256 = profile._data['route_sha256']
        with patch.object(profile, '_checked_steps', wraps=profile._checked_steps) as checked:
            self.assertEqual(arm.status()['state'], 'IDLE')
            self.assertGreater(checked.call_count, 0)


if __name__ == '__main__':
    unittest.main()
