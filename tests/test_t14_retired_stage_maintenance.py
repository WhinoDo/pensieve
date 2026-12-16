"""Retired stage cleanup uses real publication, maintenance and SQLite races."""
from contextlib import closing
import json
import sqlite3
import threading

import pytest

from server.db import Database
from server.sync import bootstrap, retention, service, snapshots
from server.sync.repository import SyncRepository
from tests.test_t14_cold_bootstrap import _commit_image, _seed_diary


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / 'retired-stage.db')
    try:
        _seed_diary(database)
        assert SyncRepository(database).ensure_read_model()['ready']
        assert sum(map(len, _stage_image(database).values())) > 0
        yield database
    finally:
        database.close()


def _stage_image(db):
    existing = {r[0] for r in db._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return {table: sorted((tuple(r) for r in db._conn.execute(f'SELECT * FROM "{table}"')), key=repr)
            for table in bootstrap.STAGE_TABLES if table in existing}


def _restage(db):
    # Explicit retired-storage fixture; the first test exercises real publication.
    with db.transaction():
        for suffix in bootstrap.STAGE_SUFFIXES:
            db._conn.execute(f'DELETE FROM "sync_stage_{suffix}"')
            db._conn.execute(f'INSERT INTO "sync_stage_{suffix}" SELECT * FROM "sync_{suffix}"')


def _snapshot(db, *, kind='materialized'):
    return snapshots.create_snapshot(db, epoch=SyncRepository(db).subject()['epoch'],
                                     reason='initial', storage_kind=kind)['snapshot_id']


def _expire(db, sid):
    with db.transaction():
        db._conn.execute("UPDATE sync_snapshots SET status='expired' WHERE snapshot_id=?", (sid,))


def _snapshot_cost(db, sid):
    return db._conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(length(CAST(COALESCE(projection_json,'') AS BLOB))"
        "+length(CAST(COALESCE(tombstone_json,'') AS BLOB))),0)"
        " FROM sync_snapshot_items WHERE snapshot_id=?", (sid,)).fetchone()


def test_real_publication_is_retired_without_changing_active_or_live_snapshot(db, monkeypatch):
    monkeypatch.setattr(retention, '_MAX_COPY_ROWS', 1)
    sid = _snapshot(db, kind='sparse')
    frozen = snapshots.read_page(db, snapshot_id=sid, cursor=None)['items']
    before = _commit_image(db)
    retired = sum(map(len, _stage_image(db).values()))
    assert retired > 1
    result = retention.maintain(db)
    assert result is not None, 'retired stage must make the real maintenance entry due'
    assert result['stage_rows'] == 1 and result['more_work'] == 1
    assert sum(map(len, _stage_image(db).values())) == retired - 1
    assert _commit_image(db) == before
    assert snapshots.read_page(db, snapshot_id=sid, cursor=None)['items'] == frozen


def test_snapshot_and_retired_rows_share_one_transaction_budget(db, monkeypatch):
    sid = _snapshot(db)
    _restage(db)
    count, _ = _snapshot_cost(db, sid)
    assert 0 < count < 199
    _expire(db, sid)
    before = sum(map(len, _stage_image(db).values()))
    monkeypatch.setattr(retention, '_MAX_COPY_ROWS', count + 1)
    result = retention.sweep(db)
    assert result['snapshot_items'] == count
    assert result.get('stage_rows') == 1
    assert sum(map(len, _stage_image(db).values())) == before - 1
    assert result['snapshot_bytes'] + result['stage_bytes'] <= retention._MAX_COPY_BYTES


def test_snapshot_bytes_cannot_force_an_extra_retired_row(db, monkeypatch):
    sid = _snapshot(db)
    _restage(db)
    with db.transaction():
        for table in bootstrap.STAGE_TABLES:
            if table != 'sync_stage_projection':
                db._conn.execute(f'DELETE FROM "{table}"')
        db._conn.execute('UPDATE sync_stage_projection SET projection_json=?',
                         (json.dumps({'body': '中文🙂' * 200}, ensure_ascii=False),))
    before = _stage_image(db)
    first = db._conn.execute('SELECT * FROM sync_stage_projection ORDER BY rowid LIMIT 1').fetchone()
    row_bytes = sum(len(str(v).encode('utf-8')) for v in first if v is not None)
    _, snapshot_bytes = _snapshot_cost(db, sid)
    monkeypatch.setattr(retention, '_MAX_COPY_BYTES', snapshot_bytes + row_bytes - 1)
    _expire(db, sid)
    result = retention.sweep(db)
    assert result['snapshot_bytes'] == snapshot_bytes
    assert result.get('stage_rows') == 0 and result.get('stage_bytes') == 0
    assert _stage_image(db) == before
    assert result['more_work'] == 1
    assert retention.maintain(db)['stage_rows'] > 0


def test_oversized_retired_row_is_alone_in_its_batch(db, monkeypatch):
    with db.transaction():
        for table in bootstrap.STAGE_TABLES:
            if table != 'sync_stage_projection':
                db._conn.execute(f'DELETE FROM "{table}"')
        db._conn.execute('UPDATE sync_stage_projection SET projection_json=?',
                         (json.dumps({'body': '多字节' * 500}, ensure_ascii=False),))
    before = sum(map(len, _stage_image(db).values()))
    assert before > 1
    monkeypatch.setattr(retention, '_MAX_COPY_BYTES', 1024)
    result = retention.maintain(db)
    assert result is not None and result['stage_rows'] == 1 and result['stage_bytes'] > 1024
    assert sum(map(len, _stage_image(db).values())) == before - 1


def test_late_stage_failure_rolls_back_then_can_continue(db):
    db._conn.execute("CREATE TEMP TRIGGER retired_fault BEFORE DELETE ON sync_stage_projection "
                     "BEGIN SELECT RAISE(ABORT,'retired-stage-late-fault'); END")
    before, active = _stage_image(db), _commit_image(db)
    with pytest.raises(sqlite3.IntegrityError, match='retired-stage-late-fault'):
        retention.sweep(db)
    assert _stage_image(db) == before and _commit_image(db) == active
    assert not db._conn.in_transaction
    db._conn.execute('DROP TRIGGER retired_fault')
    assert retention.maintain(db)['stage_rows'] > 0


@pytest.mark.parametrize('guard', ['cold', 'live', 'expired', 'malformed', 'missing_table'])
def test_ineligible_or_claimed_stage_is_never_deleted(db, guard):
    with db.transaction():
        if guard == 'cold':
            db._conn.execute('UPDATE sync_metadata SET read_model_version=0 WHERE id=1')
        elif guard == 'missing_table':
            db._conn.execute('DROP TABLE sync_stage_projection')
        else:
            value = {'live': '{"phase":"stage","lease_until":999999999999}',
                     'expired': '{"phase":"stage_ready","lease_until":0}',
                     'malformed': 'invalid-json'}[guard]
            db._conn.execute('INSERT INTO sync_runtime_state VALUES (?,?,?)',
                             (bootstrap.CLAIM_KEY, value, 'synthetic'))
    before, active = _stage_image(db), _commit_image(db)
    retention.sweep(db)
    assert _stage_image(db) == before and _commit_image(db) == active
    if guard in ['live', 'expired', 'malformed']:
        assert db._conn.execute('SELECT value FROM sync_runtime_state WHERE key=?',
                                (bootstrap.CLAIM_KEY,)).fetchone()[0] == value


@pytest.mark.parametrize('column', ['owner_id', 'epoch'])
def test_identity_change_before_write_boundary_preserves_stage(db, monkeypatch, column):
    before = _stage_image(db)
    original = SyncRepository.metadata
    injected = []

    def read_then_replace(repo):
        metadata = original(repo)
        if not injected:
            with closing(sqlite3.connect(db.path)) as other:
                other.execute(f'UPDATE sync_metadata SET {column}=? WHERE id=1', ('replacement',))
                other.commit()
            injected.append(True)
        return metadata

    monkeypatch.setattr(SyncRepository, 'metadata', read_then_replace)
    retention.sweep(db)
    assert injected and _stage_image(db) == before


def test_other_connection_claim_is_seen_after_waiting_for_write_boundary(db):
    before = _stage_image(db)
    ready, attempting_write, committed = threading.Event(), threading.Event(), threading.Event()
    errors = []
    connection = db._conn

    class ObservedConnection:
        def __getattr__(self, name):
            return getattr(connection, name)

        def execute(self, sql, *args):
            if sql.lstrip().upper().startswith('UPDATE SYNC_METADATA'):
                attempting_write.set()
            return connection.execute(sql, *args)

    def claimant():
        with closing(sqlite3.connect(db.path, timeout=5)) as other:
            try:
                other.execute('BEGIN IMMEDIATE')
                other.execute('INSERT INTO sync_runtime_state VALUES (?,?,?)',
                              (bootstrap.CLAIM_KEY, 'other-connection-claim', 'synthetic'))
                ready.set()
                assert attempting_write.wait(5)
                other.commit()
                committed.set()
            except BaseException as exc:
                errors.append(repr(exc))
                ready.set()

    thread = threading.Thread(target=claimant)
    thread.start()
    try:
        assert ready.wait(5) and not errors
        db._conn = ObservedConnection()
        retention.maintain(db)
        assert committed.is_set(), 'maintenance must actually obtain the write boundary'
        assert _stage_image(db) == before
        assert connection.execute('SELECT value FROM sync_runtime_state WHERE key=?',
                                  (bootstrap.CLAIM_KEY,)).fetchone()[0] == 'other-connection-claim'
    finally:
        attempting_write.set()
        thread.join(5)
        db._conn = connection
    assert not thread.is_alive() and not errors


def test_restart_and_read_entry_continue_until_idle_without_idle_writes(db, monkeypatch):
    monkeypatch.setattr(retention, '_MAX_COPY_ROWS', 2)
    initial = sum(map(len, _stage_image(db).values()))
    assert initial > 4
    first = retention.maintain(db)
    assert first is not None and first['stage_rows'] == 2
    remaining = sum(map(len, _stage_image(db).values()))
    path = db.path
    db.close()
    with closing(Database(path)) as reopened:
        retention.startup_recovery(reopened)
        assert sum(map(len, _stage_image(reopened).values())) == remaining - 2
        for _ in range(initial + 5):
            if not retention.maintenance_due(reopened):
                break
            service.state(reopened)
        assert not any(_stage_image(reopened).values())
        before = reopened._conn.total_changes
        assert retention.maintain(reopened) is None
        assert reopened._conn.total_changes == before
