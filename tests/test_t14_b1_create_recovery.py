"""Root checks public create across real commit, storage faults and two connections."""
from contextlib import closing
from datetime import timedelta
import sqlite3
import threading

import pytest

from server.db import Database
from server.sync import retention, service, snapshots
from server.sync.repository import SyncRepository
from tests.test_t14_b1_root_cleanup import _seed, _copy_rows
from tests.test_mobile_sync_retention_boundaries import BASE, clock  # noqa: F401


def _two_copies(db, clock, count=120):
    first, published = _seed(db, count, 'Synthetic create recovery body.')
    epoch = SyncRepository(db).subject()['epoch']
    clock[0] = BASE + timedelta(seconds=1)
    second = snapshots.create_snapshot(db, epoch=epoch, reason='initial')['snapshot_id']
    clock[0] = BASE + timedelta(seconds=2)
    return first, second, epoch, published


def test_public_create_failed_second_batch_keeps_commit_and_recovers_after_restart(tmp_path, clock):
    path = tmp_path / 'create-recovery.db'
    with closing(Database(path)) as db:
        first, second, epoch, published = _two_copies(db, clock)
        before = _copy_rows(db, first)
        assert len(before) > 200
        db._conn.execute('CREATE TEMP TABLE root_target (id TEXT)')
        db._conn.execute('INSERT INTO root_target VALUES (?)', (first,))
        db._conn.execute('CREATE TEMP TABLE root_deleted (position INTEGER)')
        db._conn.execute("CREATE TEMP TRIGGER root_fail_second_batch BEFORE DELETE ON sync_snapshot_items WHEN OLD.snapshot_id=(SELECT id FROM root_target) AND (SELECT COUNT(*) FROM root_deleted)>=200 BEGIN SELECT RAISE(ABORT, 'synthetic_second_batch_failure'); END")
        db._conn.execute("CREATE TEMP TRIGGER root_audit_deleted AFTER DELETE ON sync_snapshot_items WHEN OLD.snapshot_id=(SELECT id FROM root_target) BEGIN INSERT INTO root_deleted VALUES (OLD.position); END")
        db._conn.commit()
        with pytest.raises(sqlite3.IntegrityError, match='synthetic_second_batch_failure'):
            snapshots.create_snapshot(db, epoch=epoch, reason='initial')
        remaining = _copy_rows(db, first)
        assert len(before) - len(remaining) == 200
        assert db._conn.execute('SELECT COUNT(*) FROM root_deleted').fetchone()[0] == 200
        rows = {r['snapshot_id']:r['status'] for r in db._conn.execute('SELECT snapshot_id,status FROM sync_snapshots')}
        new_ids = set(rows) - {first, second}
        assert len(new_ids) == 1 and rows[first] == 'invalidated'
        assert sum(status in ('open','complete') for status in rows.values()) == 2
        assert SyncRepository(db).metadata()['published_seq'] == published
    # Connection-local failure trigger disappears; actual application startup hook resumes.
    with closing(Database(path)) as db:
        assert _copy_rows(db, first) == remaining
        retention.startup_recovery(db)
        assert not _copy_rows(db, first)
        assert db._conn.execute('SELECT 1 FROM sync_snapshots WHERE snapshot_id=?', (first,)).fetchone() is None
        assert snapshots.read_page(db, snapshot_id=new_ids.pop(), cursor=None)['items']
        service.state(db)
        retried = snapshots.create_snapshot(db, epoch=epoch, reason='initial')
        assert retried['page']['items'] and SyncRepository(db).metadata()['published_seq'] == published
        assert not db._conn.execute('PRAGMA foreign_key_check').fetchall()


@pytest.mark.parametrize("table", ["sync_snapshot_items", "sync_snapshot_preimages"], ids=["materialized", "preimages"])
def test_public_create_never_succeeds_if_physical_delete_makes_no_progress(tmp_path, clock, table):
    with closing(Database(tmp_path / 'no-progress.db')) as db:
        first, _second, epoch, _published = _two_copies(db, clock, count=2)
        if table == 'sync_snapshot_preimages':
            # Explicit B1 storage-boundary fixture; public create now defaults to sparse.
            db._conn.execute(
                "INSERT INTO sync_snapshot_preimages(snapshot_id,entity_type,entity_id,image_kind,entity_version,projection_json,projection_hash,tombstone_json,detail_bytes,captured_at) "
                "SELECT snapshot_id,entity_type,entity_id,CASE WHEN tombstone_json IS NULL THEN 'active' ELSE 'deleted' END,entity_version,projection_json,projection_hash,tombstone_json,detail_bytes,? FROM sync_snapshot_items WHERE snapshot_id=?",
                (BASE.isoformat(), first),
            )
            db._conn.execute('DELETE FROM sync_snapshot_items WHERE snapshot_id=?', (first,))
            db._conn.execute("UPDATE sync_snapshots SET storage_kind='sparse' WHERE snapshot_id=?", (first,))
        before = [tuple(row) for row in db._conn.execute(f'SELECT * FROM {table} WHERE snapshot_id=?', (first,))]
        assert before
        db._conn.execute('CREATE TEMP TABLE root_no_progress (id TEXT)')
        db._conn.execute('INSERT INTO root_no_progress VALUES (?)', (first,))
        db._conn.execute(f"CREATE TEMP TRIGGER root_ignore_delete BEFORE DELETE ON {table} WHEN OLD.snapshot_id=(SELECT id FROM root_no_progress) BEGIN SELECT RAISE(IGNORE); END")
        db._conn.commit()
        assert not db._conn.execute('SELECT 1 FROM sync_gc_candidates').fetchone()
        attempted = []
        db._conn.set_trace_callback(lambda sql: attempted.append(True) if sql.strip().upper().startswith('DELETE FROM ' + table.upper()) else None)
        error = None
        try:
            snapshots.create_snapshot(db, epoch=epoch, reason='initial')
        except (sqlite3.DatabaseError, RuntimeError) as caught:
            error = caught
        finally:
            db._conn.set_trace_callback(None)
        assert attempted, 'the real DELETE must have encountered the ignore trigger'
        assert error is not None, 'create must not report success while selected physical copies remain'
        assert not db._conn.execute('SELECT 1 FROM sync_gc_candidates').fetchone(), 'failed batch must roll back candidate queuing'
        assert [tuple(row) for row in db._conn.execute(f'SELECT * FROM {table} WHERE snapshot_id=?', (first,))] == before
        assert db._conn.execute('SELECT status FROM sync_snapshots WHERE snapshot_id=?', (first,)).fetchone()[0] == 'invalidated'


def test_concurrent_create_and_writer_between_drain_batches_keep_two_readable_copies(tmp_path, clock):
    path = tmp_path / 'create-concurrent.db'
    with closing(Database(path)) as first_db:
        old, second, epoch, published = _two_copies(first_db, clock)
        diary_id = first_db._conn.execute('SELECT id FROM diaries ORDER BY diary_date LIMIT 1').fetchone()[0]
        with closing(Database(path)) as second_db:
            paused = threading.Event()
            second_done = threading.Event()
            registration_seen = [False]
            lock_states = []
            timeouts = []
            results, errors = {}, []
            def trace(sql):
                statement = sql.strip().upper()
                if statement.startswith('INSERT INTO SYNC_SNAPSHOTS('):
                    registration_seen[0] = True
                if statement == 'SAVEPOINT BUSINESS_0' and registration_seen[0] and not paused.is_set():
                    lock_states.append(first_db._conn.in_transaction)
                    paused.set()
                    if not second_done.wait(8):
                        timeouts.append('other connection did not finish between commits')
            def create(db, name):
                try:
                    if name == 'second':
                        db.save_draft(diary_id, 'Actual writer between snapshot cleanup batches.')
                    results[name] = snapshots.create_snapshot(db, epoch=epoch, reason='initial')
                except BaseException as error:
                    errors.append((name, type(error).__name__, str(error)))
                finally:
                    if name == 'second':
                        second_done.set()
            first_db._conn.set_trace_callback(trace)
            threads = [threading.Thread(target=create, args=(first_db,'first')), threading.Thread(target=create, args=(second_db,'second'))]
            started = []
            try:
                threads[0].start(); started.append(threads[0])
                assert paused.wait(8), 'first create must reach its post-commit cleanup boundary'
                threads[1].start(); started.append(threads[1])
                threads[1].join(10)
                assert not threads[1].is_alive(), 'separate connection must write while first drain is paused'
            finally:
                second_done.set()
                for thread in started:
                    thread.join(10)
                first_db._conn.set_trace_callback(None)
            assert all(not thread.is_alive() for thread in started)
            assert not errors and not timeouts, (errors, timeouts)
            assert lock_states == [False], 'no SQLite transaction spans the pause'
            assert set(results) == {'first','second'}
            assert results['first']['high_water'] == published < results['second']['high_water']
            live = {r['snapshot_id'] for r in first_db._conn.execute("SELECT snapshot_id FROM sync_snapshots WHERE status IN ('open','complete')")}
            assert live == {r['snapshot_id'] for r in results.values()}
            for sid in (old, second):
                assert not _copy_rows(first_db, sid)
                assert first_db._conn.execute('SELECT 1 FROM sync_snapshots WHERE snapshot_id=?', (sid,)).fetchone() is None
