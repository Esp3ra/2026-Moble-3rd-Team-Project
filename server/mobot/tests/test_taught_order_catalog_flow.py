"""Synthetic orders -> server -> ARM HTTP -> joint controller -> inspection.

All journals/databases are temporary and every SDK call uses FakeSdk. Distinct
role targets detect swapped head/left/right selection without field coordinates.
"""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import itertools
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from devices.mycobot_pi.__main__ import create_app as arm_app
from devices.mycobot_pi.adapter import ArmAdapter
from devices.mycobot_pi.taught_catalog import compile_catalog
from devices.mycobot_pi.taught_driver import TaughtDriver
from devices.mycobot_pi.taught_profile import TaughtProfile, export_bundle
from factory_v1 import contracts
from factory_v1.arm_execution import ArmExecution
from orders import connect
from tests import test_factory_v1 as factory
from tests.test_arm_taught_catalog import encoded, fake_catalog_program, full_overrides
from tests.test_arm_teach_worker import FakeSdk


SPECS = [dict(target_head_id=h, target_arm_l_id=l, target_arm_r_id=r)
         for h, l, r in itertools.product(('H1', 'H2'), ('L1', 'L2', 'L3'), ('R1', 'R2', 'R3'))]
ROLES = ('B', 'H1', 'H2', 'L1', 'L2', 'L3', 'R1', 'R2', 'R3')


def sentinel_catalog():
    program = fake_catalog_program()
    for index, role in enumerate(ROLES, 1):
        point = deepcopy(program['poses']['approach'])
        point.update(name='FAKE role '+role, angles=[float(index), -5., 6., -7., 8., -9.],
                     coords=[60.+index, -55., 400., -90., 5., -90.])
        program['poses'][role] = point
    for route in program['sequences'].values():
        rows = route['steps']
        boundaries = [i for i, row in enumerate(rows) if row['kind'] == 'move' and row['pose'] == 'standby']
        for start, end in zip(boundaries, boundaries[1:]):
            segment = rows[start+1:end]
            close = next((row for row in segment if row['kind'] == 'grip' and row['label'].endswith(' close')), None)
            if close:
                role = close['label'].split()[1]
                for row in segment:
                    if row['kind'] == 'move':
                        row['pose'] = role
    return program, compile_catalog(encoded(program), overrides=full_overrides())


class ExactSdk(FakeSdk):
    def set_gripper_value(self, value, speed):
        self.jaw = value
        return self.reply('set_gripper_value', (value, speed), 1)


class InProcessArmHttp:
    """No socket: production Flask contract plus explicit main-thread UART pump."""
    def __init__(self, adapter, config):
        self.adapter = adapter
        self.client = arm_app(adapter, config).test_client()
        self.headers = {'Authorization': 'Bearer '+config['controller_token']}
        self.pending = []

    def request(self, method, path, body=None, boot=None):
        headers = dict(self.headers)
        if boot is not None:
            headers['X-Expected-Boot-Id'] = boot
        response = self.client.open(path, method=method, json=body, headers=headers)
        if response.status_code not in (200, 202):
            raise AssertionError((response.status_code, response.json))
        return response.json

    def status(self):
        return self.request('GET', '/device/v1/status')

    def submit(self, command, boot):
        result = self.request('POST', '/device/v1/commands', command, boot)
        if result['state'] == 'ACCEPTED' and not any(c['command_id'] == command['command_id'] for c in self.pending):
            self.pending.append(deepcopy(command))
        return result

    def command(self, command_id):
        return self.request('GET', '/device/v1/commands/'+command_id)

    def events(self, boot, after):
        result = self.request('GET', '/device/v1/events?boot_id='+boot+'&after_seq='+str(after)+'&limit=100')
        assert result['next_cursor'] is None
        return result['events']


class TaughtOrderCatalogFlowTests(unittest.TestCase):
    tick = factory.FactoryTests.tick
    order = factory.FactoryTests.order
    accept = factory.FactoryTests.accept
    start = factory.FactoryTests.start

    def setUp(self):
        factory.FactoryTests.setUp(self)
        self.source, self.catalog = sentinel_catalog()
        self.program = self.catalog['program']
        self.state_path = self.path.with_name('fake-handoff.json')
        self.state_path.write_text(json.dumps(dict(needs_hold=False, active=False)), encoding='utf-8')
        bundle = export_bundle(encoded(self.program), self.catalog['orders'], 'fake-18-route', 'fake-layout',
                               str(self.state_path), approved_by='TEST ONLY',
                               valid_until=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat(),
                               evidence='Synthetic SDK integration; no physical approval')
        self.profile = TaughtProfile(bundle)
        self.engine.arm_execution = ArmExecution({'arm': self.profile.server_settings()})
        self.app.config['V1_SETTINGS']['arm'] = self.profile.server_settings()
        self.sdk = ExactSdk()
        self.sdk.destinations = {tuple(p['angles']): list(p['coords']) for p in self.program['poses'].values()}
        self.sdk.angles = list(self.profile.data['standby']['angles'])
        self.sdk.coords = list(self.profile.data['standby']['coords'])
        self.sdk.jaw = 98
        self.motion_clock = 0.
        config = dict(execution_mode=contracts.TAUGHT_MODE, serial_port='FAKE',
                      journal_path=str(self.path.with_name('fake-arm.sqlite3')),
                      controller_timeout_seconds=30, controller_token='test-only-token-'*3,
                      internal_networks=['127.0.0.0/8'])
        self.driver = TaughtDriver(config, self.profile, sdk=self.sdk,
                                  clock=lambda: self.motion_clock, sleep=self.sleep)
        self.arm = ArmAdapter(config, self.driver, self.profile)
        self.addCleanup(self.arm.close)
        self.driver.connect()
        self.arm.online = True
        self.transport = InProcessArmHttp(self.arm, config)
        self.engine.clients['ARM'] = self.transport
        with closing(connect(self.path)) as db, db:
            db.execute('UPDATE V1_STOCK SET available_units=100')
        self.tick()

    def sleep(self, seconds):
        self.motion_clock += seconds

    def test_all_18_orders_execute_the_selected_joint_targets_and_require_inspection(self):
        self.assertEqual(len(self.profile.data['orders']), 18)
        self.assertFalse(self.catalog['approved'])
        self.assertFalse(any(name == 'send_angles' for name, _ in self.sdk.calls))
        for override in full_overrides():
            key = override['sequence_id']
            self.assertEqual(self.profile.data['program']['sequences'][key], self.source['sequences'][key])
        for spec in SPECS:
            with self.subTest(spec=spec):
                order, _ = self.order(head=spec['target_head_id'], left=spec['target_arm_l_id'], right=spec['target_arm_r_id'])
                self.assertEqual(set(order), {'order_id', 'spec', 'target_station', 'progress', 'outcome', 'updated_at'})
                self.accept(order)
                self.start()
                for _ in range(25):
                    self.tick()
                    if self.transport.pending:
                        break
                self.assertEqual(len(self.transport.pending), 1)
                command = self.transport.pending.pop()
                self.assertEqual(command['params'], self.engine.arm_execution.params(spec))
                self.assertEqual(self.profile.validate_command(command), spec)
                steps = self.profile.resolve_order(spec)
                self.assertEqual(len(steps), 41 if any(o['spec'] == spec for o in full_overrides()) else 46)
                selected = [s['label'] for s in steps if s['kind'] == 'move' and s['label'].startswith('FAKE role')]
                expected_roles = ['B', spec['target_head_id'], spec['target_arm_l_id'], spec['target_arm_r_id']]
                self.assertEqual([label for label, _ in itertools.groupby(selected)],
                                 ['FAKE role '+role for role in expected_roles])
                before = len(self.sdk.calls)
                self.arm.execute(command)
                result = self.transport.command(command['command_id'])
                self.assertEqual(result['state'], 'COMPLETED', result)
                writes = self.sdk.calls[before:]
                self.assertEqual([args for name, args in writes if name == 'send_angles'],
                                 [(s['angles'], s['speed']) for s in steps if s['kind'] == 'move'])
                self.assertEqual([args for name, args in writes if name == 'set_gripper_value'],
                                 [(s['value'], s['speed']) for s in steps if s['kind'] == 'grip'])
                self.assertFalse(any(name in ('send_coords', 'release_servo', 'focus_servo') for name, _ in writes))
                events = [e for e in self.arm.events(self.arm.boot, 0) if e['command_id'] == command['command_id']]
                self.assertEqual([e['kind'] for e in events], [contracts.TAUGHT_COMPLETED])
                self.assertFalse(events[0]['data']['physical_assembly_verified'])
                # Deliver real adapter evidence while deferring simulated vision.
                with patch.object(self.engine, 'run_vision_jobs', return_value=None):
                    self.tick()
                with closing(connect(self.path)) as db:
                    self.assertEqual(db.execute('SELECT stage FROM V1_CYCLES WHERE cycle_id=?',
                                                (command['cycle_id'],)).fetchone()[0], 'INSPECTING')
                    self.assertEqual(db.execute("SELECT count(*) FROM V1_COMMANDS WHERE cycle_id=? AND action='MOVE_TO_PICKUP'",
                                                (command['cycle_id'],)).fetchone()[0], 0)
                self.tick(30)
                result = self.client.get('/api/v1/orders/'+order['order_id'], headers=self.auth).json
                self.assertEqual(result['factory_status'], 'COMPLETED', result)
                with closing(connect(self.path)) as db, db:
                    self.assertEqual(db.execute('SELECT count(*) FROM V1_INSPECTIONS WHERE cycle_id=?',
                                                (command['cycle_id'],)).fetchone()[0], 1)
                    # Fixture simulates an operator returning the now-empty pallet.
                    db.execute("UPDATE V1_PALLETS SET stage='READY' WHERE stage='AWAIT_MANUAL_RETURN'")
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM V1_COMMANDS WHERE action='ASSEMBLE' AND state='COMPLETED'").fetchone()[0], 18)
            self.assertEqual(db.execute('SELECT count(*) FROM V1_ARM_CHECKPOINTS').fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM V1_VISION_JOBS WHERE action='LOCATE'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM V1_HISTORY WHERE kind='RECOVERY_REQUIRED'").fetchone()[0], 0)
            self.assertFalse(db.execute('PRAGMA foreign_key_check').fetchall())
