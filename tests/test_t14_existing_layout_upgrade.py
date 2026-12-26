"""Stopped-file upgrade: real SQLite locks, verified backup and cancellation recovery."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest

from server.db import Database, SCHEMA_SQL
from server.migrations import MIGRATIONS, SchemaCompatibilityError
from server.sync import bootstrap, retention, snapshots
from server.sync.repository import SyncRepository
from tests.test_t14_cold_bootstrap import _seed_diary
from tools import compact_database as compact


def _existing(path, mode=0):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(f'PRAGMA auto_vacuum={mode}')
        conn.executescript(SCHEMA_SQL)
    with closing(Database(path)) as db:
        _seed_diary(db)
    return path


@pytest.fixture
def source(tmp_path):
    return _existing(tmp_path / 'old.db')


def _image(path):
    # Independent, small-fixture oracle includes runtime and SQLite internal tables.
    with closing(sqlite3.connect(path)) as conn:
        schema = conn.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name').fetchall()
        tables = {name: sorted(conn.execute('SELECT * FROM "' + name.replace('"','""') + '"').fetchall(), key=repr)
                  for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert conn.execute('PRAGMA integrity_check').fetchone() == ('ok',)
        return schema, tables


def _mode(path):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute('PRAGMA auto_vacuum').fetchone()[0]


def _backups(path):
    return list(path.parent.glob(path.name + '.pre-layout-*.db'))


def test_preview_preserves_source_without_backup_and_absent_path_is_not_created(source, tmp_path):
    before = source.read_bytes()
    result = compact.upgrade_layout(source)
    assert result['status'] == 'preview' and result['before']['auto_vacuum'] == 0
    assert not result['applied'] and not _backups(source)
    assert source.read_bytes() == before
    absent = tmp_path / 'absent.db'
    with pytest.raises(FileNotFoundError):
        compact.upgrade_layout(absent, apply=True)
    assert not absent.exists()


def test_upgrade_preserves_business_tombstones_frozen_snapshot_and_statistics(source):
    with closing(Database(source)) as db:
        assert SyncRepository(db).ensure_read_model()['ready']
        doomed, _ = _seed_diary(db, '2026-10-18', '待删除')
        db.delete_diary(doomed['id'])
        sid = snapshots.create_snapshot(db, epoch=SyncRepository(db).subject()['epoch'], reason='initial')['snapshot_id']
        frozen = snapshots.read_page(db, snapshot_id=sid, cursor=None)['items']
        diary_id = db._conn.execute('SELECT id FROM diaries').fetchone()[0]
        db.save_draft(diary_id, '快照之后的新草稿', device_id=None)
        assert snapshots.read_page(db, snapshot_id=sid, cursor=None)['items'] == frozen
        with db.transaction():
            db._conn.execute('CREATE TABLE layout_padding (body BLOB)')
            db._conn.execute('INSERT INTO layout_padding VALUES (zeroblob(2097152))')
            db._conn.execute('DROP TABLE layout_padding')
        db._conn.execute('ANALYZE')
        assert db._conn.execute('SELECT COUNT(*) FROM sync_entity_registry WHERE tombstone_json IS NOT NULL').fetchone()[0] > 0
        assert db._conn.execute('PRAGMA freelist_count').fetchone()[0] > 128
    before, inode, size = _image(source), source.stat().st_ino, source.stat().st_size
    result = compact.upgrade_layout(source, apply=True)
    assert result['status'] == 'upgraded' and result['backup_verified'] and result['applied']
    backup = Path(result['backup'])
    if os.name != 'nt':
        assert backup.stat().st_mode & 0o777 == 0o600
    assert _mode(source) == 2 and _mode(backup) == 0
    assert _image(source) == before == _image(backup)
    restored = source.parent / 'restored-backup.db'
    shutil.copyfile(backup, restored)
    with closing(Database(restored)) as recovered:
        assert snapshots.read_page(recovered, snapshot_id=sid, cursor=None)['items'] == frozen
    assert source.stat().st_ino == inode and source.stat().st_size < size
    assert result['closed_bytes'] == source.stat().st_size
    with closing(Database(source)) as reopened:
        assert snapshots.read_page(reopened, snapshot_id=sid, cursor=None)['items'] == frozen
        with reopened.transaction():
            reopened._conn.execute('CREATE TABLE layout_padding (body BLOB)')
            reopened._conn.execute('INSERT INTO layout_padding VALUES (zeroblob(2097152))')
            reopened._conn.execute('DROP TABLE layout_padding')
        assert retention.maintain(reopened)['reclaimed_pages'] == 128
    again = compact.upgrade_layout(source, apply=True)
    assert again['status'] == 'already_incremental' and not again['applied']
    assert _backups(source) == [backup]


def test_cold_read_model_is_preserved_and_can_bootstrap_after_upgrade(source):
    with closing(sqlite3.connect(source)) as conn:
        conn.execute('UPDATE sync_metadata SET read_model_version=0 WHERE id=1')
        conn.commit()
    before = _image(source)
    assert compact.upgrade_layout(source, apply=True)['applied']
    assert _image(source) == before
    with closing(Database(source)) as db:
        assert SyncRepository(db).ensure_read_model()['ready']


def test_upgrade_preserves_non_empty_cascade_fts_and_vectors(source):
    from server.memory.index import CascadeIndexer, OptionalOnnxEmbedder

    with closing(Database(source)) as db:
        diary = db.insert_diary('2026-12-22', '用于验证非空 FTS5 影子表在布局升级后内容与指纹完全一致。')
        db.create_revision(diary['id'], '用于验证非空 FTS5 影子表在布局升级后内容与指纹完全一致。', template_version='freeform/1')
        CascadeIndexer.sync_diary_revisions(db)
        emb = OptionalOnnxEmbedder(
            embedder=lambda texts: [[0.8, -0.2, 0.4, 0.1] for _ in texts],
            model_id='layout-upgrade-test',
        )
        assert CascadeIndexer.ensure_vectors(db, embedder=emb, unit_kinds=('diary_chunk',)) >= 1
        assert db._conn.execute('SELECT count(*) FROM memory_cascade_fts').fetchone()[0] >= 1

    before = _image(source)
    result = compact.upgrade_layout(source, apply=True)
    assert result['status'] == 'upgraded' and result['applied'] and result['backup_verified']
    assert _image(source) == before == _image(Path(result['backup']))
    with closing(Database(source)) as reopened:
        from server.memory.index import hybrid_search

        hits = hybrid_search(reopened, '影子表 布局升级', unit_kinds=('diary_chunk',))
        assert len(hits) >= 1


@pytest.mark.parametrize('guard', ['full', 'future_schema', 'old_schema', 'unknown_table', 'missing_table',
                                  'future_read_model', 'live', 'expired', 'malformed'])
def test_unsupported_or_claimed_sources_are_unchanged(tmp_path, guard):
    path = _existing(tmp_path / 'guard.db', 1 if guard == 'full' else 0)
    with closing(sqlite3.connect(path)) as conn:
        if guard == 'future_schema':
            conn.execute("INSERT INTO schema_migrations VALUES (999,'future','synthetic')")
        elif guard == 'old_schema':
            conn.execute('DELETE FROM schema_migrations WHERE version=?', (MIGRATIONS[-1][0],))
        elif guard == 'unknown_table':
            conn.execute('CREATE TABLE future_data (id INTEGER)')
        elif guard == 'missing_table':
            conn.execute('DROP TABLE sessions')
        elif guard == 'future_read_model':
            conn.execute('UPDATE sync_metadata SET read_model_version=999 WHERE id=1')
        elif guard in ('live', 'expired', 'malformed'):
            value = {'live':'{"lease_until":999999999999}', 'expired':'{"lease_until":0}', 'malformed':'bad-json'}[guard]
            conn.execute('INSERT INTO sync_runtime_state VALUES (?,?,?)', (bootstrap.CLAIM_KEY, value, 'synthetic'))
        conn.commit()
    before = _image(path)
    with pytest.raises(RuntimeError):
        compact.upgrade_layout(path, apply=True)
    assert _mode(path) == (1 if guard == 'full' else 0)
    assert _image(path) == before and not _backups(path)


def test_future_schema_delete_journal_is_byte_identical_on_rejection(source):
    with closing(sqlite3.connect(source)) as conn:
        conn.execute('PRAGMA journal_mode=DELETE')
        conn.execute("INSERT INTO schema_migrations VALUES (999,'future','synthetic')")
        conn.commit()
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    with pytest.raises(SchemaCompatibilityError):
        compact.upgrade_layout(source, apply=True)
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    assert not _backups(source)


@pytest.mark.parametrize('kind', ['reader', 'writer', 'idle'])
def test_existing_connection_prevents_upgrade_without_backup(source, kind):
    before = _image(source)
    with closing(sqlite3.connect(source)) as other:
        if kind != 'idle':
            other.execute('BEGIN IMMEDIATE' if kind == 'writer' else 'BEGIN')
        other.execute('SELECT COUNT(*) FROM diaries').fetchone()
        with pytest.raises(sqlite3.OperationalError, match='locked'):
            compact.upgrade_layout(source, apply=True)
        assert not _backups(source)
        other.rollback()
    assert _mode(source) == 0 and _image(source) == before
    assert compact.upgrade_layout(source, apply=True)['applied']


def test_insufficient_space_stops_before_creating_backup(source, monkeypatch):
    before = _image(source)
    monkeypatch.setattr(compact.shutil, 'disk_usage', lambda _: shutil._ntuple_diskusage(100, 100, 0))
    with pytest.raises(RuntimeError, match='空间不足'):
        compact.upgrade_layout(source, apply=True)
    assert not _backups(source) and _mode(source) == 0 and _image(source) == before


@pytest.mark.parametrize('failure', ['backup', 'vacuum'])
def test_real_vacuum_interrupt_or_backup_failure_keeps_source_and_releases_lock(source, monkeypatch, failure):
    before, connect, saw_exclusive = _image(source), sqlite3.connect, []

    class FaultConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if sql == ('VACUUM INTO ?' if failure == 'backup' else 'VACUUM'):
                with closing(connect(source, timeout=0)) as outsider:
                    with pytest.raises(sqlite3.OperationalError, match='locked'):
                        outsider.execute('SELECT * FROM diaries').fetchall()
                saw_exclusive.append(True)
                steps = 0
                def interrupt():
                    nonlocal steps
                    steps += 1
                    return int(steps >= 25)
                self.set_progress_handler(interrupt, 1)
            return super().execute(sql, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(compact.sqlite3, 'connect', lambda *a, **kw: connect(*a, **kw, factory=FaultConnection))
        with pytest.raises(sqlite3.OperationalError, match='interrupted') as error:
            compact.upgrade_layout(source, apply=True)
    backups = _backups(source)
    assert len(backups) == 1
    assert any(str(backups[0]) in note and ('True' if failure == 'vacuum' else 'False') in note
               for note in error.value.__notes__)
    assert _mode(source) == 0 and _image(source) == before
    assert saw_exclusive == [True]
    if failure == 'vacuum':
        assert _image(backups[0]) == before
    assert compact.upgrade_layout(source, apply=True)['applied']
    assert len(_backups(source)) == 2


def test_deadline_exits_without_backup_or_layout_change(source, monkeypatch):
    before = _image(source)
    monkeypatch.setattr(compact, '_TIMEOUT_SECONDS', 0)
    with pytest.raises((TimeoutError, sqlite3.OperationalError)):
        compact.upgrade_layout(source, apply=True)
    assert not _backups(source) and _mode(source) == 0 and _image(source) == before


def test_sqlite_temp_directory_uses_sqlite_env_before_python_default(tmp_path, monkeypatch):
    sqlite_tmp = tmp_path / 'sqlite-tmp'
    python_tmp = tmp_path / 'python-tmp'
    sqlite_tmp.mkdir(); python_tmp.mkdir()
    monkeypatch.setenv('SQLITE_TMPDIR', str(sqlite_tmp))
    monkeypatch.setenv('TMPDIR', str(python_tmp))
    if os.name == 'nt':
        # Windows VFS 走 GetTempPathW（TMP/TEMP）而非 Unix SQLITE_TMPDIR
        monkeypatch.setattr(compact.tempfile, 'tempdir', None)
        monkeypatch.setenv('TMP', str(python_tmp))
        monkeypatch.setenv('TEMP', str(python_tmp))
        assert compact._temporary_directory() == python_tmp.resolve()
    else:
        assert compact._temporary_directory() == sqlite_tmp.resolve()


@pytest.mark.parametrize('apply', [False, True])
def test_cli_requires_explicit_path_and_defaults_to_preview(source, apply):
    command = [sys.executable, '-E', '-B', str(Path(compact.__file__))]
    missing = subprocess.run(command, capture_output=True, text=True, timeout=20)
    assert missing.returncode == 2 and '--db' in missing.stderr
    run = subprocess.run([*command, '--db', str(source), *(['--apply'] if apply else [])], capture_output=True, text=True, timeout=20)
    assert run.returncode == 0, run.stderr
    if apply:
        first, final = run.stdout.split('\n', 1)
        assert json.loads(first)['phase'] == 'backup_verified'
        assert json.loads(final)['status'] == 'upgraded'
        assert _mode(source) == 2 and len(_backups(source)) == 1
    else:
        assert json.loads(run.stdout)['status'] == 'preview'
        assert _mode(source) == 0 and not _backups(source)


def test_claim_committed_after_preview_is_rechecked_under_exclusive_lock(source, monkeypatch):
    connect = sqlite3.connect
    inserted = []

    class RaceConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if sql == 'BEGIN EXCLUSIVE':
                with closing(connect(source)) as contender:
                    contender.execute('INSERT INTO sync_runtime_state VALUES (?,?,?)',
                                      (bootstrap.CLAIM_KEY, '{"lease_until":0}', 'synthetic'))
                    contender.commit()
                inserted.append(True)
            return super().execute(sql, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(compact.sqlite3, 'connect', lambda *a, **kw: connect(*a, **kw, factory=RaceConnection))
        with pytest.raises(RuntimeError, match='认领'):
            compact.upgrade_layout(source, apply=True)
    assert inserted == [True] and not _backups(source) and _mode(source) == 0
    with closing(connect(source)) as conn:
        assert conn.execute('SELECT value FROM sync_runtime_state WHERE key=?', (bootstrap.CLAIM_KEY,)).fetchone() == ('{"lease_until":0}',)


def test_changed_backup_is_retained_but_not_trusted_and_source_is_not_upgraded(source, monkeypatch):
    before, connect = _image(source), sqlite3.connect

    class MismatchedBackup(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            result = super().execute(sql, *args, **kwargs)
            if sql == 'VACUUM INTO ?':
                with closing(connect(args[0][0])) as target:
                    target.execute("UPDATE diaries SET content='injected-backup-corruption'")
                    target.commit()
            return result

    with monkeypatch.context() as patch:
        patch.setattr(compact.sqlite3, 'connect', lambda *a, **kw: connect(*a, **kw, factory=MismatchedBackup))
        with pytest.raises(RuntimeError, match='备份与源库不一致') as error:
            compact.upgrade_layout(source, apply=True)
    assert _mode(source) == 0 and _image(source) == before
    assert len(_backups(source)) == 1 and any('False' in note for note in error.value.__notes__)


def test_failure_after_vacuum_commit_retains_verified_backup_and_reports_failure(source, monkeypatch):
    before, original, calls = _image(source), compact._fingerprint, []

    def fail_last_check(conn, deadline):
        calls.append(True)
        if len(calls) == 3:
            raise TimeoutError('injected-post-commit-deadline')
        return original(conn, deadline)

    monkeypatch.setattr(compact, '_fingerprint', fail_last_check)
    with pytest.raises(TimeoutError, match='post-commit-deadline') as error:
        compact.upgrade_layout(source, apply=True)
    assert _mode(source) == 2 and _image(source) == before
    backups = _backups(source)
    assert len(backups) == 1 and _mode(backups[0]) == 0 and _image(backups[0]) == before
    assert any('True' in note for note in error.value.__notes__)


def test_verified_backup_omits_free_pages_without_losing_any_table(source):
    with closing(sqlite3.connect(source)) as conn:
        conn.execute('CREATE TABLE backup_padding (body BLOB)')
        conn.execute('INSERT INTO backup_padding VALUES (zeroblob(3145728))')
        conn.commit()
        conn.execute('DROP TABLE backup_padding')
        conn.commit()
        assert conn.execute('PRAGMA freelist_count').fetchone()[0] > 128
    before, size = _image(source), source.stat().st_size
    result = compact.upgrade_layout(source, apply=True)
    backup = Path(result['backup'])
    assert result['backup_verified'] and _image(backup) == before
    assert backup.stat().st_size < size // 2, 'verified backup must omit the synthetic free pages'
    with closing(sqlite3.connect(backup)) as conn:
        assert conn.execute('PRAGMA freelist_count').fetchone()[0] == 0
    assert _mode(backup) == 0


def test_old_sqlite_can_preview_but_cannot_apply_without_durable_vacuum_into(source, monkeypatch):
    before = source.read_bytes()
    monkeypatch.setattr(compact.sqlite3, 'sqlite_version_info', (3, 39, 4))
    assert compact.upgrade_layout(source)['status'] == 'preview'
    with pytest.raises(RuntimeError, match='3.40'):
        compact.upgrade_layout(source, apply=True)
    assert source.read_bytes() == before and not _backups(source) and _mode(source) == 0
