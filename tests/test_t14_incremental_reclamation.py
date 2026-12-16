"""File reclamation preserves domain data, reader snapshots and transaction rollback."""
from contextlib import closing
import sqlite3

import pytest

from server.db import Database, SCHEMA_SQL
from server.sync import bootstrap, retention, service
from server.sync.repository import SyncRepository
from tests.test_t14_cold_bootstrap import _commit_image, _seed_diary


def _mode(db):
    return db._conn.execute('PRAGMA auto_vacuum').fetchone()[0]


def _free(db):
    return db._conn.execute('PRAGMA freelist_count').fetchone()[0]


def _existing(path, mode):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(f'PRAGMA auto_vacuum={mode}')
        conn.executescript(SCHEMA_SQL)


@pytest.fixture
def db(tmp_path):
    path = tmp_path / 'incremental.db'
    # Preconfigured layout isolates maintenance behavior from the new-file policy.
    _existing(path, 2)
    with closing(Database(path)) as database:
        _seed_diary(database)
        assert SyncRepository(database).ensure_read_model()['ready']
        while retention.maintenance_due(database):
            retention.maintain(database)
        yield database


def _free_storage(db):
    # Pager-only fixture, removed before checking the real business image.
    with db.transaction():
        db._conn.execute('CREATE TABLE reclaim_fixture (body BLOB)')
        db._conn.execute('INSERT INTO reclaim_fixture VALUES (zeroblob(2097152))')
    db._conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchall()
    size = db.path.stat().st_size
    with db.transaction():
        db._conn.execute('DROP TABLE reclaim_fixture')
    assert _free(db) > 128
    return size


def test_new_file_uses_incremental_layout_and_reopen_preserves_it(tmp_path):
    path = tmp_path / 'new.db'
    with closing(Database(path)) as db:
        assert _mode(db) == 2
        db.insert_diary('2026-10-19', '新库正文')
        assert db._conn.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        assert db._conn.execute('PRAGMA synchronous').fetchone()[0] == 2
    with closing(Database(path)) as reopened:
        assert _mode(reopened) == 2
        assert reopened._conn.execute('SELECT content FROM diaries').fetchone()[0] == '新库正文'


@pytest.mark.parametrize('mode', [0, 1, 2])
def test_existing_file_layout_is_not_rebuilt_on_open(tmp_path, mode):
    path = tmp_path / 'existing.db'
    _existing(path, mode)
    with closing(Database(path)) as db:
        assert _mode(db) == mode


def test_restore_and_disposable_validation_use_new_file_policy(tmp_path, monkeypatch):
    original = Database.__init__
    created = []

    def observe(self, path):
        original(self, path)
        created.append((self.path.name, _mode(self)))

    monkeypatch.setattr(Database, '__init__', observe)
    with closing(Database(tmp_path / 'source.db')) as source:
        source.insert_diary('2026-10-19', '备份正文')
        backup = source.full_backup()
    with closing(Database(tmp_path / 'restore.db')) as target:
        target.restore_backup(backup)
        assert target._conn.execute('SELECT content FROM diaries').fetchone()[0] == '备份正文'
        assert _mode(target) == 2
    assert ('validate.db', 2) in created
    assert all(mode == 2 for _, mode in created)


def test_file_maintenance_is_bounded_resumes_after_restart_and_becomes_idle(db):
    size = _free_storage(db)
    before, logical = _free(db), _commit_image(db)
    first = retention.maintain(db)
    assert first is not None, 'free pages must wake the real maintenance entry'
    assert first['reclaimed_pages'] == 128 and first['more_work'] == 1
    assert before - _free(db) == 128
    assert _commit_image(db) == logical
    path = db.path
    db.close()
    with closing(Database(path)) as reopened:
        remaining = _free(reopened)
        result = retention.startup_recovery(reopened)
        assert result is not None and result['reclaimed_pages'] == min(128, remaining)
        for _ in range(before // 128 + 5):
            if not retention.maintenance_due(reopened):
                break
            service.state(reopened)
        assert _free(reopened) == 0
        assert _commit_image(reopened) == logical
        changes = reopened._conn.total_changes
        assert retention.maintain(reopened) is None
        assert reopened._conn.total_changes == changes
        assert reopened._conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    assert path.stat().st_size < size


def test_outer_rollback_restores_free_pages_and_business_image(db):
    _free_storage(db)
    before, logical = _free(db), _commit_image(db)
    with pytest.raises(RuntimeError, match='late-storage-fault'):
        with db.transaction():
            swept = retention.sweep(db)
            assert swept.get('reclaimed_pages') == 128
            assert _free(db) == before - 128
            raise RuntimeError('late-storage-fault')
    assert _free(db) == before and _commit_image(db) == logical
    assert retention.maintain(db)['reclaimed_pages'] == 128


def test_reader_snapshot_stays_valid_while_wal_holds_pending_truncation(db):
    size = _free_storage(db)
    with closing(sqlite3.connect(db.path)) as reader:
        reader.execute('BEGIN')
        frozen = reader.execute('SELECT * FROM diaries ORDER BY id').fetchall()
        first = retention.maintain(db)
        assert first is not None and first['reclaimed_pages'] == 128
        assert reader.execute('SELECT * FROM diaries ORDER BY id').fetchall() == frozen
        checkpoint = db._conn.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
        assert checkpoint[2] < checkpoint[1], 'held reader must retain uncheckpointed frames'
        assert db.path.stat().st_size == size
        reader.rollback()
    assert db._conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0
    assert db.path.stat().st_size < size
    assert [tuple(row) for row in db._conn.execute('SELECT * FROM diaries ORDER BY id')] == frozen


@pytest.mark.parametrize('guard', ['cold', 'future', 'live', 'expired', 'malformed'])
def test_unready_or_claimed_database_does_not_relocate_pages(db, guard):
    _free_storage(db)
    with db.transaction():
        if guard in ['cold', 'future']:
            db._conn.execute('UPDATE sync_metadata SET read_model_version=?', (0 if guard == 'cold' else 999,))
        else:
            value = {'live': '{"phase":"stage","lease_until":999999999999}',
                     'expired': '{"phase":"stage_ready","lease_until":0}',
                     'malformed': 'not-json'}[guard]
            db._conn.execute('INSERT INTO sync_runtime_state VALUES (?,?,?)',
                             (bootstrap.CLAIM_KEY, value, 'synthetic'))
    before, logical = _free(db), _commit_image(db)
    result = retention.sweep(db)
    assert result.get('reclaimed_pages', 0) == 0
    assert _free(db) == before and _commit_image(db) == logical


def test_existing_none_mode_does_not_spin_or_run_full_vacuum(tmp_path):
    path = tmp_path / 'old-none.db'
    _existing(path, 0)
    with closing(Database(path)) as db:
        assert SyncRepository(db).ensure_read_model()['ready']
        while retention.maintenance_due(db):
            retention.maintain(db)
        _free_storage(db)
        free, changes = _free(db), db._conn.total_changes
        assert retention.maintain(db) is None
        assert _mode(db) == 0 and _free(db) == free and db._conn.total_changes == changes
