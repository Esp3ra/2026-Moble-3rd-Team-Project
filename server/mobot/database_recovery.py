"""Explicit, offline recovery of a single SQLite rollback journal.

Startup never calls the write-capable recovery path. The operator must stop all
DB users; fingerprints detect observed changes but are not a process lock.
"""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import tempfile
from uuid import uuid4


READONLY_ROLLBACK = 776
JOURNAL_MAGIC = bytes.fromhex('d9d505f920a163d7')
JOURNAL_HEADER = struct.Struct('>8s5I')
SCOPES = ('PRODUCTION', 'SIMULATION')


class DatabaseRecoveryError(RuntimeError):
    pass


class DatabaseRecoveryRequired(DatabaseRecoveryError):
    pass


def database_scope(db):
    """Legacy databases without a scope marker remain production databases."""
    has_meta = db.execute("SELECT 1 FROM sqlite_master WHERE name='V1_META' AND type='table'").fetchone()
    row = db.execute("SELECT value FROM V1_META WHERE key='database_scope'").fetchone() if has_meta else None
    return row[0] if row else 'PRODUCTION'


def readonly_scope(path, expected_scope):
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            return database_scope(db)
    except sqlite3.OperationalError as error:
        if getattr(error, 'sqlite_errorcode', None) != READONLY_ROLLBACK:
            raise
        raise DatabaseRecoveryRequired(
            f'SQLite 미완료 트랜잭션 복구가 필요합니다 (SQLITE_READONLY_ROLLBACK/776). DB: {path}\n'
            '서버와 이 DB를 사용하는 모든 프로그램을 종료한 뒤, server/mobot 폴더에서 '
            '운영 DB 경로와 범위를 확인하고 다음 명시적 복구 도구를 실행하세요:\n'
            f'python -B -m scripts.recover_database --db "{path}" '
            f'--expected-scope {expected_scope} --confirm-offline\n'
            'DB나 journal을 삭제하지 마세요. 자동 복구·공정 재개는 하지 않았습니다.'
        ) from error


def _fingerprint(path):
    if path.is_symlink() or not path.is_file():
        raise DatabaseRecoveryError(f'일반 파일만 복구할 수 있습니다: {path}')
    before = path.stat()
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    after = path.stat()
    fields = ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns')
    if any(getattr(before, key) != getattr(after, key) for key in fields):
        raise DatabaseRecoveryError('파일이 읽는 동안 바뀌었습니다. 모든 DB 사용 프로그램을 종료하세요.')
    return dict(size=after.st_size, sha256=digest.hexdigest(),
                identity=[getattr(after, key) for key in fields])


def _single_rollback_database(path):
    for suffix in ('-wal', '-shm'):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise DatabaseRecoveryError('WAL/SHM 파일이 있어 복구하지 않습니다. 별도 SQLite 점검이 필요합니다.')
    with path.open('rb') as stream:
        header = stream.read(100)
    if len(header) < 100 or header[:16] != b'SQLite format 3\x00':
        raise DatabaseRecoveryError('SQLite DB 헤더가 올바르지 않습니다. 원본을 복구하지 않았습니다.')
    if header[18:20] != b'\x01\x01':
        raise DatabaseRecoveryError('단일 rollback journal DB만 지원합니다. WAL이나 다른 형식은 복구하지 않습니다.')
    journal = Path(str(path) + '-journal')
    if not journal.is_file() or journal.is_symlink():
        raise DatabaseRecoveryError('보존할 일반 rollback journal 파일이 없습니다.')
    with journal.open('rb') as stream:
        if stream.read(8) != JOURNAL_MAGIC:
            raise DatabaseRecoveryError('유효한 hot journal 헤더가 아닙니다. 원본을 복구하지 않았습니다.')
        stream.seek(-8, os.SEEK_END)
        if stream.read(8) == JOURNAL_MAGIC:
            # SQLite appends this magic to a super-journal reference. Never let
            # recovery of a copy access a multi-DB transaction's original files.
            raise DatabaseRecoveryError('여러 DB의 super-journal일 수 있어 복구하지 않습니다.')
    return journal


def _source_state(path):
    journal = _single_rollback_database(path)
    state = {path.name: _fingerprint(path), journal.name: _fingerprint(journal)}
    _single_rollback_database(path)
    return state


def _require_hot(path):
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
            database_scope(db)
    except sqlite3.OperationalError as error:
        if getattr(error, 'sqlite_errorcode', None) == READONLY_ROLLBACK:
            return
        raise
    raise DatabaseRecoveryError('복구가 필요한 hot journal 상태가 아닙니다. 원본을 변경하지 않았습니다.')


def _copy_private(source, destination):
    # Preserve raw evidence, rather than using SQLite backup (which first needs
    # a readable/recovered source). The directory inherits the local DB's ACL.
    with source.open('rb') as src, destination.open('xb') as dst:
        if os.name != 'nt':
            os.chmod(destination, 0o600)
        shutil.copyfileobj(src, dst)
        dst.flush()
        os.fsync(dst.fileno())


def _validate_pending_segment(stream, database, size, sector, page_size, pages):
    """A pending segment must be last and its pages cannot have spilled to disk."""
    start = stream.tell()
    for boundary in range(start, size, sector):
        stream.seek(boundary)
        header = stream.read(JOURNAL_HEADER.size)
        if header.startswith(JOURNAL_MAGIC):
            raise DatabaseRecoveryError('미완료 journal 구간 뒤에 추가 헤더가 있습니다.')
        if len(header) == JOURNAL_HEADER.size and header[:12] == bytes(12):
            if JOURNAL_HEADER.unpack(header)[3:] == (pages, sector, page_size):
                raise DatabaseRecoveryError('미완료 journal 구간이 여러 개 있습니다.')
    stream.seek(start)
    # A crash can leave the last record only partly written. Compare complete
    # page images to catch a synced header whose first 12 bytes were erased.
    while stream.tell() + page_size + 8 <= size:
        number = int.from_bytes(stream.read(4), 'big')
        if not 1 <= number <= pages:
            raise DatabaseRecoveryError('미완료 journal 구간의 페이지 번호가 올바르지 않습니다.')
        database.seek((number - 1) * page_size)
        if stream.read(page_size) != database.read(page_size):
            raise DatabaseRecoveryError('미완료 journal 구간의 페이지가 이미 DB에 반영됐습니다.')
        stream.seek(4, os.SEEK_CUR)


def _validate_journal_records(path):
    """Check synced segments before SQLite can silently stop a partial playback.

    Format: https://www.sqlite.org/fileformat2.html#the_rollback_journal
    """
    journal = Path(str(path) + '-journal')
    with path.open('rb') as database:
        database.seek(16)
        page_size = int.from_bytes(database.read(2), 'big')
    if page_size == 1:
        page_size = 65536
    if not 512 <= page_size <= 65536 or page_size & (page_size - 1):
        raise DatabaseRecoveryError('SQLite 페이지 크기가 올바르지 않습니다.')

    seen = set()
    geometry = None
    offset = 0
    record_size = page_size + 8
    with journal.open('rb') as stream, path.open('rb') as database:
        size = os.fstat(stream.fileno()).st_size
        while offset < size:
            stream.seek(offset)
            header = stream.read(JOURNAL_HEADER.size)
            if len(header) != JOURNAL_HEADER.size:
                raise DatabaseRecoveryError('journal 구간 헤더가 잘렸습니다.')
            magic, count, seed, pages, sector, declared_size = JOURNAL_HEADER.unpack(header)
            pending = offset > 0 and header[:12] == bytes(12)
            if (not pending and magic != JOURNAL_MAGIC) or declared_size not in (0, page_size):
                raise DatabaseRecoveryError('journal 구간의 헤더 또는 페이지 크기가 올바르지 않습니다.')
            if not 32 <= sector <= 65536 or sector & (sector - 1) or offset + sector > size:
                raise DatabaseRecoveryError('journal 구간의 섹터 크기가 올바르지 않습니다.')
            if geometry is None:
                geometry = (pages, sector)
            elif geometry != (pages, sector):
                raise DatabaseRecoveryError('journal 구간 사이에 DB 크기 또는 섹터 크기가 다릅니다.')
            stream.seek(offset + sector)
            if pending:
                _validate_pending_segment(stream, database, size, sector, page_size, pages)
                return
            remaining = size - offset - sector
            if count == 0xffffffff:
                if offset or remaining % record_size:
                    raise DatabaseRecoveryError('journal 끝까지의 레코드 수를 확인할 수 없습니다.')
                count = remaining // record_size
            if count * record_size > remaining:
                raise DatabaseRecoveryError('journal에 선언된 페이지 레코드가 잘렸습니다.')
            for _ in range(count):
                record = stream.read(record_size)
                if len(record) != record_size:
                    raise DatabaseRecoveryError('journal 페이지 레코드를 끝까지 읽지 못했습니다.')
                number = int.from_bytes(record[:4], 'big')
                if not 1 <= number <= pages or number == 0x40000000 // page_size + 1 or number in seen:
                    raise DatabaseRecoveryError('journal 페이지 번호가 잘못되었거나 중복됩니다.')
                seen.add(number)
                # SQLite pager_cksum samples every 200th byte from the page end.
                page = memoryview(record)[4:-4]
                checksum = (seed + sum(page[-200::-200])) & 0xffffffff
                if checksum != int.from_bytes(record[-4:], 'big'):
                    raise DatabaseRecoveryError('journal 페이지 레코드 체크섬이 일치하지 않습니다.')
            offset = ((stream.tell() + sector - 1) // sector) * sector


def _verify_recovery(path, expected_scope):
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=0)) as db:
        db.execute('PRAGMA locking_mode=EXCLUSIVE')
        # This read, not merely opening the connection, invokes SQLite rollback.
        actual = database_scope(db)
        if actual != expected_scope:
            raise DatabaseRecoveryError(f'DB 범위 불일치: 예상 {expected_scope}, 실제 {actual}.')
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise DatabaseRecoveryError('SQLite 무결성 검사를 통과하지 못했습니다.')


def recover_hot_journal(database, expected_scope, *, confirmed_offline=False):
    """Back up, validate a disposable copy, then recover the unchanged original.

No schema migration, device initialization, replay, or recovery-state clearing
is performed. SQLite owns journal rollback/removal; this tool never unlinks it.
"""
    path = Path(database)
    if not confirmed_offline:
        raise DatabaseRecoveryError('서버와 모든 DB 사용 프로그램을 종료한 뒤 --confirm-offline이 필요합니다.')
    if not path.is_absolute():
        raise DatabaseRecoveryError('--db에는 확인한 DB의 절대 경로를 지정하세요.')
    if expected_scope not in SCOPES:
        raise DatabaseRecoveryError('--expected-scope는 PRODUCTION 또는 SIMULATION이어야 합니다.')
    if path.is_symlink() or not path.is_file():
        raise DatabaseRecoveryError('기존 일반 DB 파일만 복구할 수 있습니다.')
    path = path.resolve(strict=True)
    backup = None
    try:
        before = _source_state(path)
        _require_hot(path)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        backup = path.parent / 'sqlite-recovery-backups' / f'{stamp}-{uuid4().hex}'
        backup.mkdir(mode=0o700, parents=True)
        for name in before:
            _copy_private(path.parent / name, backup / name)
            copied = _fingerprint(backup / name)
            if (copied['size'], copied['sha256']) != (before[name]['size'], before[name]['sha256']):
                raise DatabaseRecoveryError('보존한 파일이 원본과 다릅니다. 원본을 복구하지 않았습니다.')
        if _source_state(path) != before:
            raise DatabaseRecoveryError('백업 중 원본이 바뀌었습니다. 원본을 복구하지 않았습니다.')
        manifest = dict(database=str(path), expected_scope=expected_scope, source=before,
                        created_at=stamp, state='BACKED_UP')
        manifest_path = backup / 'manifest.json'
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
        with tempfile.TemporaryDirectory(prefix='verify-', dir=backup) as directory:
            candidate = Path(directory) / path.name
            for name in before:
                _copy_private(backup / name, Path(directory) / name)
            _validate_journal_records(candidate)
            _verify_recovery(candidate, expected_scope)
        # Offline confirmation is a prerequisite. These comparisons only detect
        # changes observed here; they cannot exclude a process starting later.
        if _source_state(path) != before:
            raise DatabaseRecoveryError('검증 중 원본이 바뀌었습니다. 원본을 복구하지 않았습니다.')
        _require_hot(path)
        manifest['state'] = 'ORIGINAL_RECOVERY_STARTED'
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
        _verify_recovery(path, expected_scope)
        manifest.update(state='RECOVERED', recovered=_fingerprint(path))
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
        return dict(database=str(path), scope=expected_scope, backup=str(backup), integrity='ok')
    except (OSError, sqlite3.Error, DatabaseRecoveryError) as error:
        evidence = f' 보존 위치: {backup}' if backup else ''
        detail = getattr(error, 'sqlite_errorname', None) or str(error)
        raise DatabaseRecoveryError(
            f'복구를 완료하지 못했습니다: {detail}.{evidence} '
            '서버를 시작하지 말고 원본과 보존본을 확인하세요. journal을 수동 삭제하지 마세요.'
        ) from error
