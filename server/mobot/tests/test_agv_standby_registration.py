"""Conditional standby re-registration at adapter start; fake device only."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'AGV'))
import run_live_agv
from configure_live_agv import configure
from run_live_agv import main as run_adapter, read_standby_record, standby_record_path, write_standby_record

BOOT = '5b0ca740-7150-40d3-96bf-d0d9c9100c5c'
OTHER_BOOT = '0f6c1c43-2a8e-4b5f-9d63-3c6b2f0d7a11'
MOVEMENT = ('move', 'set_fork', 'pause', 'resume')


class FakeDevice:
    """ESP32 stand-in: set_position publishes ready unless told to ignore it."""

    def __init__(self, **raw):
        self.raw = {'state': 'stopped', 'position': 2, 'servo_angle': 85, 'fork_moving': False,
                    'control_connected': False, 'mode': 'auto', 'operation_id': '', 'boot_id': BOOT} | raw
        self.calls, self.offline, self.ignore_position = [], False, False

    def status(self):
        if self.offline:
            raise OSError('unreachable')
        return dict(self.raw)

    def connect(self):
        self.calls.append('connect')
        self.raw['control_connected'] = True

    def set_position(self, point):
        self.calls.append(('set_position', point))
        if not self.ignore_position:
            self.raw.update(position=point, state='ready')

    def __getattr__(self, name):
        if name in MOVEMENT:
            raise AssertionError(f'movement {name} must never be sent at start')
        raise AttributeError(name)


class StandbyRegistrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.settings = Path(temp.name) / 'factory-v1.json'
        key = self.settings.with_name('private.h')
        key.write_text('#define AGV_DEVICE_KEY "' + 'a' * 64 + '"\n')
        self.settings.write_text(json.dumps({
            'mode': 'HARDWARE',
            'devices': {'AGV': {'base_url': 'http://127.0.0.1:8765', 'controller_token': 'c' * 40,
                                'request_timeout_seconds': 2}},
            'device_tokens': {'AGV': 'e' * 40}}))
        configure(self.settings, 'http://192.0.2.61', key, command_timeout=30, device_timeout=1)
        profile_path = self.settings.with_name('agv-adapter.json')
        profile = json.loads(profile_path.read_text())
        self.journal = self.settings.with_name('journal.sqlite3').resolve()
        profile['journal_path'] = str(self.journal)
        profile_path.write_text(json.dumps(profile))
        self.write_journal()

    def write_journal(self, lane=None, states=()):
        with closing(sqlite3.connect(self.journal)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS agv_meta (key TEXT PRIMARY KEY, value TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS agv_commands (result TEXT)')
            db.execute("INSERT OR REPLACE INTO agv_meta VALUES ('lane',?)",
                       (json.dumps(lane or {'phase': 'CLOSED', 'recovery': False, 'cycle_id': None}),))
            for state in states:
                db.execute('INSERT INTO agv_commands VALUES (?)', (json.dumps({'state': state}),))

    def baseline(self, boot=BOOT):
        write_standby_record(self.journal, boot, 'operator')

    def start(self, device, *extra):
        output = []
        with patch('sys.argv', ['run_live_agv', '--settings', str(self.settings), *extra]), \
                patch('agv_client.AGVClient', return_value=device), \
                patch('device_adapter.serve', return_value=MagicMock()), \
                patch('device_adapter.Adapter') as adapter, \
                patch('builtins.print', side_effect=lambda *a, **k: output.append(' '.join(map(str, a)))):
            run_adapter()
        return adapter, '\n'.join(output)

    def test_same_boot_clean_standby_is_registered_once_without_movement(self):
        self.baseline()
        device = FakeDevice()
        adapter, output = self.start(device)
        self.assertEqual(device.calls, ['connect', ('set_position', 2)])
        self.assertEqual(device.raw['state'], 'ready')
        adapter.return_value.start.assert_called_once()
        self.assertIn('re-registered at point 2', output)

    def test_unsafe_conditions_block_registration_and_name_the_reason(self):
        cases = {
            'rebooted': (dict(boot_id=OTHER_BOOT), 'rebooted'),
            'moved off standby': (dict(position=0), 'position is 0'),
            'fork not at 85': (dict(servo_angle=70), 'fork output'),
            'fork moving': (dict(fork_moving=True), 'fork output'),
            'rc mode': (dict(mode='rc'), 'auto mode'),
            'other controller': (dict(control_connected=True), 'another controller'),
        }
        for name, (raw, reason) in cases.items():
            with self.subTest(name):
                self.baseline()
                device = FakeDevice(**raw)
                adapter, output = self.start(device)
                self.assertEqual(device.calls, [])
                self.assertIn(reason, output)
                adapter.return_value.start.assert_called_once()  # Starts as before, AGV stays FAULT.

    def test_without_operator_baseline_nothing_is_sent(self):
        device = FakeDevice()
        _, output = self.start(device)
        self.assertEqual(device.calls, [])
        self.assertIn('no operator-confirmed standby baseline', output)

    def test_journal_conditions_block_registration(self):
        for name, lane, states in (
                ('open cycle', {'phase': 'CLOSED', 'recovery': False, 'cycle_id': 'c-1'}, ()),
                ('unknown after baseline', None, ('UNKNOWN',))):
            with self.subTest(name):
                self.journal.unlink()
                self.write_journal()
                self.baseline()
                self.write_journal(lane, states)
                device = FakeDevice()
                _, output = self.start(device)
                self.assertEqual(device.calls, [])
                self.assertIn('not re-registered', output)

    def test_reconciled_unknown_before_baseline_does_not_block(self):
        self.write_journal(states=('UNKNOWN',))
        self.baseline()
        device = FakeDevice()
        self.start(device)
        self.assertEqual(device.calls, ['connect', ('set_position', 2)])

    def test_unobserved_registration_is_never_resent(self):
        self.baseline()
        device = FakeDevice()
        device.ignore_position = True
        with patch.object(run_live_agv, 'REGISTRATION_WAIT_SECONDS', 0.2), self.assertRaises(SystemExit) as result:
            self.start(device)
        self.assertEqual(result.exception.code, 1)
        self.assertEqual(device.calls.count(('set_position', 2)), 1)

    def test_offline_or_ready_device_starts_without_registration(self):
        self.baseline()
        offline = FakeDevice()
        offline.offline = True
        adapter, output = self.start(offline)
        adapter.return_value.start.assert_called_once()
        self.assertIn('status unavailable', output)
        ready = FakeDevice(state='ready')
        self.start(ready)
        self.assertEqual((offline.calls, ready.calls), ([], []))

    def test_operator_registration_records_the_baseline_boot(self):
        self.assertIsNone(read_standby_record(self.journal))
        device = FakeDevice()
        self.start(device, '--confirmed-position', '2')
        self.assertEqual(read_standby_record(self.journal)['boot_id'], BOOT)
        self.assertNotIn('a' * 64, standby_record_path(self.journal).read_text())


if __name__ == '__main__':
    unittest.main()
