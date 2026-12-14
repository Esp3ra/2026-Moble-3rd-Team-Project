"""The server-launched AGV adapter follows its owner server. No device, no movement."""
import json
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'AGV'))
import run_live_agv
from configure_live_agv import configure
from process_owner import (KillOnCloseJob, OwnerWatch, clear_owner_record, owner_record_path,
                           pid_alive, read_owner_record, write_owner_record)

MOVEMENT = ('move', 'set_fork', 'set_position', 'pause', 'resume')


class FakeWatch:
    """alive() answers from a script; the last answer repeats."""
    def __init__(self, answers):
        self.pid, self.answers, self.closed = 4242, list(answers), False

    def alive(self):
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    def close(self):
        self.closed = True


class AdapterOwnerWatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'factory-v1.json'
        key = self.path.with_name('private.h')
        key.write_text('#define AGV_DEVICE_KEY "' + 'a' * 64 + '"\n')
        self.path.write_text(json.dumps({
            'mode': 'HARDWARE',
            'devices': {'AGV': {'base_url': 'http://127.0.0.1:8765', 'controller_token': 'c' * 40,
                                'request_timeout_seconds': 2}},
            'device_tokens': {'AGV': 'e' * 40}}))
        configure(self.path, 'http://192.0.2.61', key, command_timeout=45, device_timeout=1)
        profile_path = self.path.with_name('agv-adapter.json')
        profile = json.loads(profile_path.read_text())
        self.journal = self.path.with_name('journal.sqlite3').resolve()
        profile['journal_path'] = str(self.journal)
        profile_path.write_text(json.dumps(profile))
        patcher = patch.multiple(run_live_agv, OWNER_CHECK_SECONDS=0.01, OWNER_MISSING_CHECKS=3)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_adapter(self, watch, interrupt_after=None):
        order = []
        server = MagicMock()
        stopped = threading.Event()
        server.serve_forever.side_effect = lambda: stopped.wait(5)
        server.shutdown.side_effect = lambda: (order.append('shutdown'), stopped.set())
        server.server_close.side_effect = lambda: order.append('server_close')
        adapter = MagicMock()
        adapter.close.side_effect = lambda: order.append('adapter_close')
        seen = {}

        def record_check(*_):
            seen.setdefault('record', read_owner_record(self.journal))

        sleeps = {'n': 0}
        real_sleep = time.sleep

        def sleep(seconds):
            record_check()
            sleeps['n'] += 1
            if interrupt_after is not None and sleeps['n'] >= interrupt_after:
                raise KeyboardInterrupt
            real_sleep(min(seconds, 0.01))

        with patch('sys.argv', ['run_live_agv', '--settings', str(self.path), '--owner-pid', '4242']), \
                patch.object(run_live_agv, 'OwnerWatch', return_value=watch), \
                patch('agv_client.AGVClient') as client, patch('device_adapter.serve', return_value=server), \
                patch('device_adapter.Adapter', return_value=adapter), \
                patch.object(run_live_agv.time, 'sleep', side_effect=sleep):
            run_live_agv.main()
        return order, client.return_value, adapter, seen

    def test_owner_gone_closes_adapter_normally_without_movement(self):
        order, client, adapter, seen = self.run_adapter(FakeWatch([True, False]))
        self.assertEqual(order, ['shutdown', 'adapter_close', 'server_close'],
                         'device and journal are released before the port is freed')
        for name in MOVEMENT:
            getattr(client, name).assert_not_called()
        adapter.start.assert_called_once()
        self.assertEqual(seen['record']['owner_pid'], 4242)
        self.assertFalse(owner_record_path(self.journal).exists(), 'owner record removed on exit')

    def test_short_owner_gaps_do_not_close_the_adapter(self):
        # Two misses, then the owner answers again: a busy or briefly unreadable
        # server must not take the AGV adapter down.
        answers = [False, False, True] * 4 + [True]
        order, _, adapter, _ = self.run_adapter(FakeWatch(answers), interrupt_after=14)
        self.assertEqual(order, ['shutdown', 'adapter_close', 'server_close'])  # ended by Ctrl+Break only
        adapter.close.assert_called_once()

    def test_dead_owner_at_start_claims_no_control(self):
        with closing(sqlite3.connect(self.journal)) as db, db:
            db.execute('CREATE TABLE agv_meta (key TEXT PRIMARY KEY, value TEXT)')
            db.execute("INSERT INTO agv_meta VALUES ('lane',?)", (json.dumps({'phase': 'CLOSED', 'recovery': False}),))
        before = self.journal.read_bytes()
        with patch('sys.argv', ['run_live_agv', '--settings', str(self.path), '--owner-pid', '4242']), \
                patch.object(run_live_agv, 'OwnerWatch', side_effect=ProcessLookupError), \
                patch('agv_client.AGVClient') as client, patch('device_adapter.serve') as listener, \
                self.assertRaises(SystemExit) as result:
            run_live_agv.main()
        self.assertEqual(result.exception.code, 1)
        client.assert_not_called(); listener.assert_not_called()
        self.assertEqual(self.journal.read_bytes(), before)

    def test_recovery_journal_still_blocks_with_an_owner(self):
        with closing(sqlite3.connect(self.journal)) as db, db:
            db.execute('CREATE TABLE agv_meta (key TEXT PRIMARY KEY, value TEXT)')
            db.execute('CREATE TABLE agv_commands (result TEXT)')
            db.execute("INSERT INTO agv_meta VALUES ('lane',?)", (json.dumps({'phase': 'CLOSED', 'recovery': True}),))
        with patch('sys.argv', ['run_live_agv', '--settings', str(self.path), '--owner-pid', '4242']), \
                patch.object(run_live_agv, 'OwnerWatch', return_value=FakeWatch([True])), \
                patch('agv_client.AGVClient') as client, self.assertRaises(SystemExit):
            run_live_agv.main()
        client.assert_not_called()

    def test_manual_start_without_owner_keeps_previous_behaviour(self):
        server = MagicMock()
        with patch('sys.argv', ['run_live_agv', '--settings', str(self.path)]), \
                patch.object(run_live_agv, 'OwnerWatch') as watch, patch('agv_client.AGVClient'), \
                patch('device_adapter.serve', return_value=server), patch('device_adapter.Adapter'):
            run_live_agv.main()
        watch.assert_not_called()
        server.serve_forever.assert_called_once()
        server.shutdown.assert_not_called()
        self.assertFalse(owner_record_path(self.journal).exists())


class ProcessOwnerTests(unittest.TestCase):
    def test_real_process_liveness(self):
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
        try:
            watch = OwnerWatch(child.pid)
            self.assertTrue(watch.alive() and pid_alive(child.pid))
            child.kill(); child.wait(timeout=10)
            self.assertFalse(watch.alive())
            self.assertFalse(pid_alive(child.pid))
            watch.close()
        finally:
            if child.poll() is None:
                child.kill()
        with self.assertRaises(ProcessLookupError):
            OwnerWatch(child.pid)
        for value in (0, -1, '12'):
            self.assertFalse(pid_alive(value))

    def test_owner_record_is_only_cleared_by_its_adapter(self):
        with tempfile.TemporaryDirectory() as temp:
            journal = Path(temp) / 'j.sqlite3'
            write_owner_record(journal, 99)
            self.assertEqual(read_owner_record(journal)['adapter_pid'], os.getpid())
            owner_record_path(journal).write_text(json.dumps({'adapter_pid': os.getpid() + 1, 'owner_pid': 99}))
            clear_owner_record(journal)
            self.assertTrue(owner_record_path(journal).exists(), 'another adapter keeps its record')
            owner_record_path(journal).write_text('not json')
            self.assertIsNone(read_owner_record(journal))

    @unittest.skipUnless(os.name == 'nt', 'Windows job objects')
    def test_job_ends_child_when_parent_is_killed(self):
        script = ("import subprocess,sys,time\n"
                  "sys.path.insert(0, sys.argv[1])\n"
                  "from process_owner import KillOnCloseJob\n"
                  "job=KillOnCloseJob()\n"
                  "c=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])\n"
                  "print(c.pid, job.assign(c), flush=True)\n"
                  "time.sleep(60)\n")
        parent = subprocess.Popen([sys.executable, '-c', script, str(Path(__file__).resolve().parents[1])],
                                  stdout=subprocess.PIPE, text=True)
        pid, assigned = parent.stdout.readline().split()
        self.assertEqual(assigned, 'True')
        self.assertTrue(pid_alive(int(pid)))
        parent.kill(); parent.wait(timeout=10); parent.stdout.close()
        deadline = time.monotonic() + 10
        while pid_alive(int(pid)) and time.monotonic() < deadline:
            time.sleep(.1)
        self.assertFalse(pid_alive(int(pid)), 'tunnel-like child ends with a force-killed server')


if __name__ == '__main__':
    unittest.main()
