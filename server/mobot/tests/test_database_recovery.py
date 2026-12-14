"""Real crash journals in temporary DBs only; no production DB or device I/O."""
from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from app import create_app
import database_recovery as recovery
from factory_v1.common import Fault
from scripts.recover_database import main as recovery_main


CRASH_WRITER = '''
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1], timeout=0)
db.execute('PRAGMA journal_mode=DELETE')
db.execute('PRAGMA synchronous=FULL')
db.execute('PRAGMA cache_size=10')
db.execute('BEGIN IMMEDIATE')
db.execute('UPDATE probe SET payload=?', ('B' * 4096,))
os._exit(23)
'''


class DatabaseRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='mobot-recovery-test-')
        self.addCleanup(self.temp.cleanup)
        # Windows runners may expose TEMP through an 8.3 alias (RUNNER~1).
        # Match the canonical paths used by startup and recovery, including mocks.
        self.path = Path(self.temp.name).resolve() / 'test.sqlite3'

    def make_db(self, scope='SIMULATION'):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE probe(id INTEGER PRIMARY KEY, payload TEXT NOT NULL)')
            db.executemany('INSERT INTO probe(payload) VALUES (?)', [('A' * 4096,)] * 256)
            if scope is not None:
                db.execute('CREATE TABLE V1_META(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
                db.execute("INSERT INTO V1_META VALUES('database_scope',?)", (scope,))

    def crash(self):
        result = subprocess.run([sys.executable, '-B', '-c', CRASH_WRITER, str(self.path)],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 23, result.stderr)
        journal = Path(str(self.path) + '-journal')
        self.assertGreater(journal.stat().st_size, 512)
        self.assertEqual(journal.read_bytes()[:8], recovery.JOURNAL_MAGIC)

    def raw_state(self):
        return {suffix: Path(str(self.path) + suffix).read_bytes()
                for suffix in ('', '-journal', '-wal', '-shm')
                if Path(str(self.path) + suffix).exists()}

    def create(self, mode='SIMULATION'):
        with patch.dict(os.environ, {'MOBOT_DB': str(self.path), 'MOBOT_V1_MODE': mode,
                                     'MOBOT_V1_BACKGROUND': '0'}):
            app = create_app()
        self.addCleanup(app.extensions['factory_v1'].close)
        return app

    def recover(self, scope='SIMULATION'):
        return recovery.recover_hot_journal(self.path, scope, confirmed_offline=True)

    def assert_committed_data(self):
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM probe').fetchone()[0], 256)
            self.assertEqual(db.execute("SELECT count(*) FROM probe WHERE substr(payload,1,1)='A'").fetchone()[0], 256)
            self.assertEqual(db.execute("SELECT count(*) FROM probe WHERE substr(payload,1,1)='B'").fetchone()[0], 0)
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchall(), [('ok',)])

    def test_normal_database_starts_and_scope_rejection_does_not_mutate(self):
        self.make_db()
        self.create()
        before = self.raw_state()
        with self.assertRaises(Fault) as caught:
            self.create('HARDWARE')
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.raw_state(), before)
        self.assert_committed_data()

    def test_startup_reports_776_without_changing_db_or_journal(self):
        self.make_db()
        self.crash()
        before = self.raw_state()
        with self.assertRaises(recovery.DatabaseRecoveryRequired) as caught:
            self.create()
        self.assertEqual(caught.exception.__cause__.sqlite_errorcode, 776)
        self.assertIn('--expected-scope SIMULATION --confirm-offline', str(caught.exception))
        self.assertIn(str(self.path), str(caught.exception))
        self.assertEqual(self.raw_state(), before)
        self.assertFalse((self.path.parent / 'sqlite-recovery-backups').exists())

    def test_explicit_recovery_preserves_raw_evidence_and_committed_rows(self):
        self.make_db()
        self.crash()
        before = self.raw_state()
        # Opening and closing a writable connection alone does not recover it.
        with closing(sqlite3.connect(self.path)):
            pass
        self.assertEqual(self.raw_state(), before)
        result = self.recover()
        backup = Path(result['backup'])
        self.assertEqual((backup / self.path.name).read_bytes(), before[''])
        self.assertEqual((backup / (self.path.name + '-journal')).read_bytes(), before['-journal'])
        self.assertEqual(json.loads((backup / 'manifest.json').read_text())['state'], 'RECOVERED')
        self.assert_committed_data()
        self.create()
        self.assert_committed_data()

    def test_wrong_scope_is_rejected_on_copy_and_original_evidence_is_unchanged(self):
        self.make_db('PRODUCTION')
        self.crash()
        before = self.raw_state()
        with self.assertRaisesRegex(recovery.DatabaseRecoveryError, 'DB 범위 불일치'):
            self.recover('SIMULATION')
        self.assertEqual(self.raw_state(), before)
        backups = list((self.path.parent / 'sqlite-recovery-backups').iterdir())
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0] / self.path.name).read_bytes(), before[''])
        self.assertEqual((backups[0] / (self.path.name + '-journal')).read_bytes(), before['-journal'])

    def test_damaged_synced_records_never_reach_original_recovery(self):
        self.make_db()
        self.crash()
        journal = Path(str(self.path) + '-journal')
        data = journal.read_bytes()
        count, _, _, sector, page = struct.unpack_from('>5I', data, 8)
        self.assertGreater(count, 1)
        first_end = sector + page + 8
        second = ((sector + count * (page + 8) + sector - 1) // sector) * sector
        self.assertEqual(data[second:second + 8], recovery.JOURNAL_MAGIC)
        for failure, damaged in (
            ('truncated', data[:first_end]),
            ('first checksum', self.flip_byte(data, first_end - 1)),
            ('later checksum', self.flip_byte(data, second + first_end - 1)),
            ('later header', self.flip_byte(data, second)),
            ('hidden segment', data[:second] + bytes(12) + data[second + 12:]),
            ('duplicate page', data[:first_end] + data[sector:sector + 4] + data[first_end + 4:]),
        ):
            with self.subTest(failure=failure):
                journal.write_bytes(damaged)
                before = self.raw_state()
                with patch.object(recovery, '_verify_recovery', wraps=recovery._verify_recovery) as verify:
                    with self.assertRaisesRegex(recovery.DatabaseRecoveryError, 'journal'):
                        self.recover()
                    verify.assert_not_called()
                self.assertEqual(self.raw_state(), before)
        backups = list((self.path.parent / 'sqlite-recovery-backups').iterdir())
        self.assertEqual(len(backups), 6)
        for backup in backups:
            self.assertEqual(json.loads((backup / 'manifest.json').read_text())['state'], 'BACKED_UP')

    @staticmethod
    def flip_byte(data, index):
        damaged = bytearray(data)
        damaged[index] ^= 1
        return damaged

    def test_unfinished_final_segment_is_not_a_synced_record(self):
        self.make_db()
        self.crash()
        journal = Path(str(self.path) + '-journal')
        data = journal.read_bytes()
        sector, page = struct.unpack_from('>II', data, 20)
        offset = 0
        while data[offset:offset + 8] == recovery.JOURNAL_MAGIC:
            count = int.from_bytes(data[offset + 8:offset + 12], 'big')
            offset += sector + count * (page + 8)
            offset = ((offset + sector - 1) // sector) * sector
        self.assertGreater(offset, 0)
        # Simulate a crash while writing the last, not-yet-synced record.
        journal.write_bytes(data[:offset] + bytes(12) + data[12:sector] + b'partial page')
        self.recover()
        self.assert_committed_data()

    def test_erased_synced_header_cannot_hide_pages_already_written_to_db(self):
        self.make_db()
        self.crash()
        journal = Path(str(self.path) + '-journal')
        data = journal.read_bytes()
        count, _, _, sector, page = struct.unpack_from('>5I', data, 8)
        second = ((sector + count * (page + 8) + sector - 1) // sector) * sector
        count = int.from_bytes(data[second + 8:second + 12], 'big')
        self.assertGreater(count, 0)
        end = second + sector + count * (page + 8)
        erased = data[:second] + bytes(12) + data[second + 12:end]
        pending = bytes(12) + data[12:sector]
        for tail in (b'', bytes(-end % sector) + pending):
            with self.subTest(extra_header=bool(tail)):
                journal.write_bytes(erased + tail)
                before = self.raw_state()
                with self.assertRaisesRegex(recovery.DatabaseRecoveryError, '미완료 journal'):
                    self.recover()
                self.assertEqual(self.raw_state(), before)

    def test_legacy_scope_is_production_not_an_implicit_simulation(self):
        self.make_db(None)
        self.crash()
        before = self.raw_state()
        with self.assertRaisesRegex(recovery.DatabaseRecoveryError, '실제 PRODUCTION'):
            self.recover('SIMULATION')
        self.assertEqual(self.raw_state(), before)
        self.recover('PRODUCTION')
        self.assert_committed_data()

    def test_offline_absolute_path_and_existing_file_are_required(self):
        self.make_db()
        before = self.raw_state()
        with self.assertRaisesRegex(recovery.DatabaseRecoveryError, 'confirm-offline'):
            recovery.recover_hot_journal(self.path, 'SIMULATION')
        with self.assertRaisesRegex(recovery.DatabaseRecoveryError, '절대 경로'):
            recovery.recover_hot_journal('relative.sqlite3', 'SIMULATION', confirmed_offline=True)
        with self.assertRaisesRegex(recovery.DatabaseRecoveryError, '기존 일반 DB'):
            recovery.recover_hot_journal(self.path.with_name('absent.sqlite3'), 'SIMULATION', confirmed_offline=True)
        with self.assertRaisesRegex(recovery.DatabaseRecoveryError, 'expected-scope'):
            self.recover('INVALID')
        self.assertEqual(self.raw_state(), before)

    def test_wal_and_shared_memory_sidecars_are_refused_unchanged(self):
        self.make_db()
        self.crash()
        for suffix in ('-wal', '-shm'):
            with self.subTest(suffix=suffix):
                sidecar = Path(str(self.path) + suffix)
                sidecar.write_bytes(b'test-only')
                before = self.raw_state()
                with self.assertRaisesRegex(recovery.DatabaseRecoveryError, 'WAL/SHM'):
                    self.recover()
                self.assertEqual(self.raw_state(), before)
                sidecar.unlink()

    def test_wal_header_without_sidecars_is_refused(self):
        self.make_db()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
        before = self.raw_state()
        with self.assertRaisesRegex(recovery.DatabaseRecoveryError, 'WAL'):
            self.recover()
        self.assertEqual(self.raw_state(), before)

    def test_corrupt_header_and_super_journal_are_refused_unchanged(self):
        self.make_db()
        self.crash()
        journal = Path(str(self.path) + '-journal')
        with journal.open('ab') as stream:
            stream.write(recovery.JOURNAL_MAGIC)
        before = self.raw_state()
        with self.assertRaisesRegex(recovery.DatabaseRecoveryError, 'super-journal'):
            self.recover()
        self.assertEqual(self.raw_state(), before)
        with self.path.open('r+b') as stream:
            stream.write(b'not a database!')
        before = self.raw_state()
        with self.assertRaisesRegex(recovery.DatabaseRecoveryError, '헤더'):
            self.recover()
        self.assertEqual(self.raw_state(), before)

    def test_copy_failure_never_writes_original(self):
        self.make_db()
        self.crash()
        before = self.raw_state()
        with patch.object(recovery, '_copy_private', side_effect=PermissionError('permission denied')):
            with self.assertRaisesRegex(recovery.DatabaseRecoveryError, 'permission denied'):
                self.recover()
        self.assertEqual(self.raw_state(), before)

    def test_source_changed_during_copy_validation_is_not_recovered(self):
        self.make_db()
        self.crash()
        verify = recovery._verify_recovery
        changed = {}

        def verify_then_change(candidate, scope):
            verify(candidate, scope)
            # Simulate an external user modifying the journal after the snapshot.
            with Path(str(self.path) + '-journal').open('ab') as stream:
                stream.write(b'external-change')
            changed.update(self.raw_state())

        with patch.object(recovery, '_verify_recovery', side_effect=verify_then_change) as called:
            with self.assertRaisesRegex(recovery.DatabaseRecoveryError, '원본이 바뀌었습니다'):
                self.recover()
        self.assertEqual(called.call_count, 1)
        self.assertEqual(self.raw_state(), changed)

    def test_active_reader_prevents_original_recovery_without_deleting_journal(self):
        self.make_db()
        self.crash()
        crash_snapshot = self.raw_state()
        recovery._verify_recovery(self.path, 'SIMULATION')
        reader_code = '''
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], timeout=0)
db.execute('BEGIN')
db.execute('SELECT count(*) FROM probe').fetchone()
print('READY', flush=True)
sys.stdin.readline()
db.close()
'''
        # Use another process: closing a raw file descriptor in this process
        # would release this process's POSIX SQLite locks on the same file.
        reader = subprocess.Popen([sys.executable, '-B', '-c', reader_code, str(self.path)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(reader.stdout.readline().strip(), 'READY')
            # Restore the temporary crash fixture while retaining a real SQLite
            # reader lock. An actual writer cannot spill pages through that lock.
            for suffix, content in crash_snapshot.items():
                Path(str(self.path) + suffix).write_bytes(content)
            before = self.raw_state()
            with self.assertRaisesRegex(recovery.DatabaseRecoveryError, 'SQLITE_BUSY'):
                self.recover()
            self.assertEqual(self.raw_state(), before)
        finally:
            try:
                reader.communicate('finish\n', timeout=10)
            except subprocess.TimeoutExpired:
                reader.kill()
                reader.communicate()
        self.assertEqual(reader.returncode, 0)
        self.recover()
        self.assert_committed_data()

    def test_nonrollback_sqlite_error_is_not_reclassified(self):
        self.path.write_bytes(b'not a SQLite file')
        with self.assertRaises(sqlite3.DatabaseError) as caught:
            recovery.readonly_scope(self.path, 'SIMULATION')
        self.assertEqual(caught.exception.sqlite_errorcode, sqlite3.SQLITE_NOTADB)

    def test_cli_requires_offline_acknowledgement_and_reports_success(self):
        self.make_db()
        self.crash()
        before = self.raw_state()
        args = ['--db', str(self.path), '--expected-scope', 'SIMULATION']
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            recovery_main(args)
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(self.raw_state(), before)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(recovery_main(args + ['--confirm-offline']), 0)
        self.assertIn('SQLite 복구 완료', output.getvalue())
        self.assert_committed_data()

    def test_original_write_permission_error_is_not_bypassed(self):
        self.make_db()
        self.crash()
        before = self.raw_state()
        connect = recovery.sqlite3.connect

        def deny_original_write(database, *args, **kwargs):
            if database == self.path.as_uri() + '?mode=rw':
                error = sqlite3.OperationalError('attempt to write a readonly database')
                error.sqlite_errorcode = sqlite3.SQLITE_READONLY
                error.sqlite_errorname = 'SQLITE_READONLY'
                raise error
            return connect(database, *args, **kwargs)

        with patch.object(recovery.sqlite3, 'connect', side_effect=deny_original_write):
            with self.assertRaisesRegex(recovery.DatabaseRecoveryError, 'SQLITE_READONLY'):
                self.recover()
        self.assertEqual(self.raw_state(), before)

    def test_scope_rejection_in_opposite_direction_preserves_original(self):
        self.make_db('SIMULATION')
        self.crash()
        before = self.raw_state()
        with self.assertRaisesRegex(recovery.DatabaseRecoveryError, 'DB 범위 불일치'):
            self.recover('PRODUCTION')
        self.assertEqual(self.raw_state(), before)


if __name__ == '__main__':
    unittest.main()
