"""Root independent review: cleanup budgets, failure atomicity, privacy and refs.

Reviewed against delivered610e83a. Initial failures are preserved in the stage ledger.
Uses actual business rows and protocol snapshot creation. Only clock and a SQLite
failure trigger are synthetic. It is not full D3 or proof of public sparse paging.
"""
from contextlib import closing
from datetime import date, timedelta
import sqlite3

import pytest

from server.db import Database
from server.sync import retention, service, snapshots
from server.sync.repository import SyncRepository
from tests.test_mobile_sync_operations import _db_image
from tests.test_mobile_sync_retention_boundaries import BASE, clock  # noqa: F401


def _copy_rows(db, snapshot_id):
    # Read numeric costs only; don't duplicate all frozen body strings in the test.
    return {int(row['position']): int(row['size']) for row in db._conn.execute(
        "SELECT position, length(CAST(COALESCE(projection_json,'') AS BLOB)) + "
        "length(CAST(COALESCE(tombstone_json,'') AS BLOB)) AS size "
        "FROM sync_snapshot_items WHERE snapshot_id=?", (snapshot_id,))}


def _seed(db, count, body):
    repo = SyncRepository(db)
    assert repo.ensure_read_model()['ready']
    ids = []
    for i in range(count):
        diary = db.insert_diary((date(2025, 1, 1) + timedelta(days=i)).isoformat(), body)
        ids.append(diary['id'])
    # B1 清理/故障反例针对旧物化副本：公共 create 默认已改为稀疏登记，这里用
    # 显式夹具保留旧存储，避免把默认稀疏路径误当物化行断言。
    created = snapshots.create_snapshot(
        db, epoch=repo.subject()['epoch'], reason='initial', storage_kind='materialized'
    )
    sid = created['snapshot_id']
    assert db._conn.execute('SELECT storage_kind FROM sync_snapshots WHERE snapshot_id=?', (sid,)).fetchone()[0] == 'materialized'
    # Make the retained versions genuinely old, using the real writer.
    for diary_id in ids:
        db.save_draft(diary_id, body + ' next', expected_version=db.get_draft(diary_id)['draft_version'])
    return sid, repo.metadata()['published_seq']


def _assert_batch(before, after):
    assert set(after) <= set(before), 'cleanup must not create or replace a snapshot member'
    removed = set(before) - set(after)
    assert removed, 'a requested cleanup batch must make actual physical progress'
    assert len(removed) <= 200
    assert sum(before[key] for key in removed) <= 512 * 1024


@pytest.mark.parametrize('budget,count,body', [
    ('bytes', 24, '合成' * 6000),
    ('rows', 120, 'synthetic body'),
], ids=['bytes', 'rows'])
def test_old_materialized_cleanup_obeys_real_byte_and_row_budgets(tmp_path, clock, budget, count, body):
    with closing(Database(tmp_path / 'budget.db')) as db:
        sid, published = _seed(db, count, body)
        before = _copy_rows(db, sid)
        if budget == 'bytes':
            assert sum(before.values()) > 512 * 1024
        else:
            assert len(before) > 200
        clock[0] = BASE + timedelta(seconds=1801)
        first = retention.sweep(db)
        after = _copy_rows(db, sid)
        _assert_batch(before, after)
        assert after and first['more_work'] == 1
        assert db._conn.execute('SELECT 1 FROM sync_snapshots WHERE snapshot_id=?', (sid,)).fetchone()
        assert SyncRepository(db).metadata()['published_seq'] == published
        # Another connection can obtain the write boundary between maintenance batches.
        with closing(sqlite3.connect(db.path, timeout=0.1)) as other:
            other.execute('BEGIN IMMEDIATE'); other.rollback()
        for _ in range(len(before)):
            if not after: break
            previous = after
            service.state(db)
            after = _copy_rows(db, sid)
            _assert_batch(previous, after)
        assert not after
        assert db._conn.execute('SELECT 1 FROM sync_snapshots WHERE snapshot_id=?', (sid,)).fetchone() is None
        assert SyncRepository(db).metadata()['published_seq'] == published


def test_cleanup_failed_batch_rolls_back_then_startup_and_state_continue(tmp_path, clock):
    path = tmp_path / 'restart.db'
    with closing(Database(path)) as db:
        sid, published = _seed(db, 24, '恢复' * 6000)
        clock[0] = BASE + timedelta(seconds=1801)
        original = _copy_rows(db, sid)
        retention.sweep(db)
        remaining = _copy_rows(db, sid)
        _assert_batch(original, remaining)
        assert remaining
        # A real SQL failure between candidate queuing and physical deletion.
        db._conn.execute("CREATE TEMP TRIGGER root_fail_cleanup BEFORE DELETE ON sync_snapshot_items "
                         "BEGIN SELECT RAISE(ABORT, 'synthetic_cleanup_fault'); END")
        committed = _db_image(db)
        with pytest.raises(sqlite3.IntegrityError, match='synthetic_cleanup_fault'):
            retention.sweep(db)
        assert _db_image(db) == committed, 'failed batch must not commit queued refs or partial deletes'
        db._conn.execute('DROP TRIGGER root_fail_cleanup')
    # New Database connection, then the same recovery hook registered by the app.
    with closing(Database(path)) as reopened:
        assert _copy_rows(reopened, sid) == remaining
        retention.startup_recovery(reopened)
        after = _copy_rows(reopened, sid)
        _assert_batch(remaining, after)
        for _ in range(len(original)):
            if not after: break
            previous = after
            service.state(reopened)
            after = _copy_rows(reopened, sid)
            _assert_batch(previous, after)
        assert not after
        assert SyncRepository(reopened).metadata()['published_seq'] == published
        assert not reopened._conn.execute('PRAGMA foreign_key_check').fetchall()


@pytest.mark.parametrize('count,body', [(120, 'small'), (24, '多父' * 6000)], ids=['rows', 'bytes'])
def test_one_sweep_shares_copy_budget_across_parents(tmp_path, clock, count, body):
    with closing(Database(tmp_path / 'two-parents.db')) as db:
        first, _ = _seed(db, count, body)
        second = snapshots.create_snapshot(db, epoch=SyncRepository(db).subject()['epoch'], reason='initial')['snapshot_id']
        before = {(sid, pos): size for sid in (first, second) for pos, size in _copy_rows(db, sid).items()}
        clock[0] = BASE + timedelta(seconds=1801)
        swept = retention.sweep(db)
        after = {(sid, pos): size for sid in (first, second) for pos, size in _copy_rows(db, sid).items()}
        _assert_batch(before, after)
        assert swept['more_work'] == 1


def test_mixed_child_tables_share_remaining_byte_budget(tmp_path, clock):
    from tests.test_mobile_sync_preimages import _big_projection
    with closing(Database(tmp_path / 'mixed.db')) as db:
        sid, _ = _seed(db, 24, '混合' * 6000)
        # Explicit storage-boundary fixture, not a public sparse snapshot claim.
        body = _big_projection(60 * 1024)
        db._conn.execute("INSERT INTO sync_snapshot_preimages(snapshot_id, entity_type, entity_id, image_kind, entity_version, projection_json, projection_hash, detail_bytes, captured_at) VALUES (?,'draft','synthetic-mixed','active',1,?,?,0,?)", (sid, body, 'a' * 64, BASE.isoformat()))
        db._conn.commit()
        before = _copy_rows(db, sid)
        clock[0] = BASE + timedelta(seconds=1801)
        swept = retention.sweep(db)
        after = _copy_rows(db, sid)
        preimage_left = db._conn.execute('SELECT 1 FROM sync_snapshot_preimages WHERE snapshot_id=?', (sid,)).fetchone()
        removed_bytes = sum(before[k] for k in before.keys() - after.keys()) + (0 if preimage_left else len(body.encode()))
        assert removed_bytes == swept['snapshot_bytes']
        assert removed_bytes <= 512 * 1024


def test_public_third_create_drains_old_copy_in_bounded_transactions(tmp_path, clock):
    with closing(Database(tmp_path / 'third.db')) as db:
        first, _ = _seed(db, 24, '创建' * 6000)
        epoch = SyncRepository(db).subject()['epoch']
        clock[0] = BASE + timedelta(seconds=1)
        snapshots.create_snapshot(db, epoch=epoch, reason='initial')
        old_rows = _copy_rows(db, first)
        assert sum(old_rows.values()) > 512 * 1024
        db._conn.execute('CREATE TEMP TABLE root_copy_audit (size INTEGER NOT NULL)')
        for table in ('sync_snapshot_items', 'sync_snapshot_preimages'):
            db._conn.execute(f"CREATE TEMP TRIGGER audit_{table} AFTER DELETE ON {table} BEGIN INSERT INTO root_copy_audit(size) VALUES (length(CAST(COALESCE(OLD.projection_json,'') AS BLOB))+length(CAST(COALESCE(OLD.tombstone_json,'') AS BLOB))); END")
        batches = []
        last = [0]
        def trace(sql):
            if sql.strip().upper() in {'COMMIT', 'RELEASE BUSINESS_0'}:
                rows = db._conn.execute('SELECT rowid,size FROM root_copy_audit WHERE rowid>?', (last[0],)).fetchall()
                if rows:
                    batches.append((len(rows), sum(row['size'] for row in rows)))
                    last[0] = rows[-1]['rowid']
        db._conn.set_trace_callback(trace)
        try:
            clock[0] = BASE + timedelta(seconds=2)
            third = snapshots.create_snapshot(db, epoch=epoch, reason='initial')
        finally:
            db._conn.set_trace_callback(None)
        assert third['snapshot_id'] != first and not _copy_rows(db, first)
        assert db._conn.execute('SELECT 1 FROM sync_snapshots WHERE snapshot_id=?', (first,)).fetchone() is None
        assert sum(n for n, _ in batches) >= len(old_rows), 'observe actual SQL deletion commits'
        assert batches and all(n <= 200 and size <= 512 * 1024 for n, size in batches), batches


def test_schema_probe_interruption_rolls_back_business_write(tmp_path, clock):
    from tests.test_mobile_sync_preimages import _sparse_parent
    with closing(Database(tmp_path / 'interrupt.db')) as db:
        repo = SyncRepository(db)
        assert repo.ensure_read_model()['ready']
        diary = db.insert_diary('2026-10-18', 'before')
        _sparse_parent(db, epoch=repo.subject()['epoch'])
        before = _db_image(db)
        fired = []
        def interrupt_once():
            db._conn.set_progress_handler(None, 0)
            fired.append(True)
            return 1
        def trace(sql):
            if not fired and 'sqlite_master' in sql and "name='sync_snapshot_preimages'" in sql:
                db._conn.set_progress_handler(interrupt_once, 1)
        db._conn.set_trace_callback(trace)
        error = None
        try:
            db.save_draft(diary['id'], 'must not commit without old image')
        except sqlite3.OperationalError as caught:
            error = caught
        finally:
            db._conn.set_trace_callback(None)
            db._conn.set_progress_handler(None, 0)
        assert fired == [True], 'the real schema query must have been interrupted'
        assert error is not None and 'interrupted' in str(error)
        assert _db_image(db) == before


@pytest.mark.parametrize('content_only', [False, True])
def test_purge_does_not_wipe_unrelated_earlier_write_in_outer_group(tmp_path, clock, content_only):
    from tests.test_mobile_sync_preimages import _sparse_parent
    with closing(Database(tmp_path / 'scope.db')) as db:
        repo = SyncRepository(db)
        assert repo.ensure_read_model()['ready']
        target = db.insert_diary('2026-10-18', 'purge source')
        other = db.insert_diary('2026-10-19', 'unrelated source')
        sid = _sparse_parent(db, epoch=repo.subject()['epoch'])
        with db.transaction():
            db.save_draft(other['id'], 'changed unrelated source')
            before = [tuple(r) for r in db._conn.execute('SELECT * FROM sync_snapshot_preimages WHERE snapshot_id=? AND entity_id=? ORDER BY entity_type', (sid, other['id']))]
            assert before
            db.purge_source(target['id'], content_only=content_only)
            after = [tuple(r) for r in db._conn.execute('SELECT * FROM sync_snapshot_preimages WHERE snapshot_id=? AND entity_id=? ORDER BY entity_type', (sid, other['id']))]
            assert after == before, 'privacy purge must only erase its own source closure'


@pytest.mark.parametrize('kind', ['materialized', 'sparse'])
@pytest.mark.parametrize('marker', ['missing', 'legacy_complete'])
def test_expired_physical_copy_rebuild_preserves_nested_old_item(tmp_path, clock, kind, marker):
    from server.sync import details
    from tests.test_mobile_sync_preimages import _item, _sparse_parent
    path = tmp_path / 'nested-old.db'
    with closing(Database(path)) as db:
        repo = SyncRepository(db)
        assert repo.ensure_read_model()['ready']
        raw = '今天喜欢安静的环境。'
        diary = db.insert_diary('2026-10-18', raw)
        revision = db.create_revision(diary['id'], raw, template_version='t')
        cid = 'root-nested-candidate'
        db.insert_candidates(revision['id'], [{'id':cid, 'kind':'fact', 'statement_type':'explicit_statement', 'payload':{'statement':'喜欢安静'}, 'evidence':[{'quote':'安静','span':[raw.index('安静'),raw.index('安静')+2]}], 'review_status':'proposed'}])
        kwargs = dict(item_id=cid, version=1, diary_id=diary['id'], revision_id=revision['id'], raw_text=raw, quote='安静')
        _item(db, **kwargs)
        assert db.set_candidate_status(cid, 'approved')
        _item(db, **kwargs, status='superseded')
        epoch = repo.subject()['epoch']
        sid = _sparse_parent(db, epoch=epoch) if kind == 'sparse' else snapshots.create_snapshot(db, epoch=epoch, reason='initial', storage_kind='materialized')['snapshot_id']
        accepted = db._conn.execute("SELECT entity_version FROM sync_projection WHERE entity_type='candidate' AND entity_id=?", (cid,)).fetchone()[0]
        db.set_candidate_status(cid, 'needs_clarification')
        retention.sweep(db, max_bytes=1)
        assert db._conn.execute("SELECT 1 FROM sync_entity_details WHERE entity_type='personal_item' AND entity_id=? AND entity_version=1", (cid,)).fetchone()
        # Simulate loss of derived indexes before actual restart; retained child stays.
        db._conn.execute("UPDATE sync_snapshots SET status='expired' WHERE snapshot_id=?", (sid,))
        db._conn.execute('DELETE FROM sync_detail_refs')
        db._conn.execute('DELETE FROM sync_runtime_state')
        if marker == 'legacy_complete':
            # Old rebuilds omitted expired materialized children but persisted v1.
            db._conn.execute(
                "INSERT INTO sync_runtime_state(key,value,updated_at) VALUES (?,?,?)",
                ('nested_detail_refs_v1', '1', BASE.isoformat()))
        db._conn.commit()
    with closing(Database(path)) as db:
        ref = db._conn.execute("SELECT 1 FROM sync_detail_refs WHERE source_type='candidate' AND source_id=? AND source_version=? AND ref_type='personal_item' AND ref_id=? AND ref_version=1", (cid, accepted, cid)).fetchone()
        assert ref, 'physical child still protects its frozen nested reference after restart'
        details.queue_all_details(db._conn)
        details.reclaim_unreferenced_details(db._conn, owner_id='pensieve', limit=512)
        assert db._conn.execute("SELECT 1 FROM sync_entity_details WHERE entity_type='personal_item' AND entity_id=? AND entity_version=1", (cid,)).fetchone()
        db._conn.rollback()
