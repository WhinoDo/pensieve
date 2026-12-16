"""B2 publication: real SQLite images, late rollback and snapshot callers."""
import json
import sqlite3
import threading

import pytest

from server.db import Database
from server.sync import bootstrap, snapshots
from server.sync.repository import SyncProtocolError, SyncRepository
from tests.test_t14_cold_bootstrap import _commit_image, _seed_diary


def _publish(db, receipt, **kwargs):
    entry = getattr(bootstrap, "publish_stage", None)
    assert callable(entry), "B2 publication is not implemented"
    return entry(db, receipt, **kwargs)


def _schema(db):
    return [tuple(r) for r in db._conn.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master"
        " WHERE tbl_name LIKE 'sync_%' ORDER BY type,name"
    )]


def _claim(db):
    return json.loads(db._conn.execute(
        "SELECT value FROM sync_runtime_state WHERE key=?", (bootstrap.CLAIM_KEY,)
    ).fetchone()[0])


def _read_snapshot(db):
    epoch = SyncRepository(db).read_state()["epoch"]
    first = snapshots.create_snapshot(db, epoch=epoch, reason="initial")
    cursor = None
    items = []
    for _ in range(100):
        page = snapshots.read_page(db, snapshot_id=first["snapshot_id"], cursor=cursor)
        items.extend(page["items"])
        cursor = page["next_cursor"]
        if not cursor:
            break
    else:
        pytest.fail("snapshot did not finish")
    snapshots.complete_snapshot(db, snapshot_id=first["snapshot_id"])
    assert items
    return items


def test_complete_existing_versions_survive_bootstrap_byte_for_byte(tmp_path):
    db = Database(tmp_path / "frozen.db")
    try:
        _seed_diary(db)
        before = {
            suffix: sorted((tuple(r) for r in db._conn.execute(f'SELECT * FROM "sync_{suffix}"')),
                           key=repr)
            for suffix in bootstrap.STAGE_SUFFIXES
        }
        assert SyncRepository(db).ensure_read_model()["ready"]
        for suffix, rows in before.items():
            assert sorted((tuple(r) for r in db._conn.execute(f'SELECT * FROM "sync_{suffix}"')),
                          key=repr) == rows, suffix
    finally:
        db.close()


def test_snapshot_reads_after_both_index_families_swap(tmp_path):
    db = Database(tmp_path / "indexes.db")
    try:
        _seed_diary(db)
        SyncRepository(db).ensure_read_model()
        for _ in range(2):
            with db.transaction():
                for suffix in bootstrap.STAGE_SUFFIXES:
                    db._conn.execute(f'DELETE FROM "sync_stage_{suffix}"')
                    db._conn.execute(
                        f'INSERT INTO "sync_stage_{suffix}" SELECT * FROM "sync_{suffix}"'
                    )
                    db._conn.execute(f'ALTER TABLE "sync_{suffix}" RENAME TO "b2_fixture_swap"')
                    db._conn.execute(f'ALTER TABLE "sync_stage_{suffix}" RENAME TO "sync_{suffix}"')
                    db._conn.execute(f'ALTER TABLE "b2_fixture_swap" RENAME TO "sync_stage_{suffix}"')
            _read_snapshot(db)
            path = db.path
            db.close()
            db = Database(path)
            _read_snapshot(db)
    finally:
        db.close()


def test_publish_catches_multiple_batches_without_advancing_versions(tmp_path, monkeypatch):
    db = Database(tmp_path / "publish.db")
    try:
        diary, _ = _seed_diary(db)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        for i in range(5):
            db.save_draft(diary["id"], "after freeze " + str(i), device_id=None)
        expected = [tuple(r) for r in db._conn.execute(
            "SELECT * FROM sync_entity_registry ORDER BY owner_id,entity_type,entity_id"
        )]
        high = db._conn.execute("SELECT MAX(seq) FROM sync_changes").fetchone()[0]
        monkeypatch.setattr(bootstrap, "BATCH_ROWS", 1)
        state = _publish(db, receipt)
        assert state["ready"] is True
        assert state["published_seq"] == high and state["cursor_floor"] == high
        assert state["publish_batches"] >= 5
        assert [tuple(r) for r in db._conn.execute(
            "SELECT * FROM sync_entity_registry ORDER BY owner_id,entity_type,entity_id"
        )] == expected
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_runtime_state WHERE key=?", (bootstrap.CLAIM_KEY,)
        ).fetchone()[0] == 0
        before = _commit_image(db)
        assert _publish(db, receipt)["ready"] is True
        assert _commit_image(db) == before
        _read_snapshot(db)
    finally:
        db.close()


@pytest.mark.parametrize("failure", [1, 7, 21, "finalize"])
def test_late_failure_rolls_back_schema_and_active_and_can_retry(tmp_path, monkeypatch, failure):
    db = Database(tmp_path / "rollback.db")
    try:
        _seed_diary(db)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        before, schema = _commit_image(db), _schema(db)
        if failure == "finalize":
            original = bootstrap._Publish._finalize

            def broken(self, high):
                original(self, high)
                raise sqlite3.OperationalError("injected finalize failure")

            monkeypatch.setattr(bootstrap._Publish, "_finalize", broken)
        else:
            original = bootstrap._rename_table
            calls = []

            def broken(conn, source, target):
                original(conn, source, target)
                calls.append(source)
                if len(calls) == failure:
                    raise sqlite3.OperationalError("injected rename failure")

            monkeypatch.setattr(bootstrap, "_rename_table", broken)
        with pytest.raises(sqlite3.OperationalError, match="injected"):
            _publish(db, receipt)
        assert _commit_image(db) == before
        assert _schema(db) == schema
        assert _claim(db)["phase"] == "stage_ready"
        monkeypatch.undo()
        assert _publish(db, receipt)["ready"] is True
    finally:
        db.close()


@pytest.mark.parametrize("change", ["owner", "epoch", "token", "floor"])
def test_publish_refuses_stale_identity_or_pruned_log(tmp_path, change):
    db = Database(tmp_path / "stale.db")
    try:
        _seed_diary(db)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        with db.transaction():
            if change in {"owner", "epoch"}:
                column = "owner_id" if change == "owner" else "epoch"
                db._conn.execute(f"UPDATE sync_metadata SET {column}='changed' WHERE id=1")
            elif change == "floor":
                db._conn.execute(
                    "UPDATE sync_metadata SET cursor_floor=? WHERE id=1", (receipt["high_water"] + 1,)
                )
            else:
                claim = _claim(db)
                claim["token"] = "another-build"
                db._conn.execute("UPDATE sync_runtime_state SET value=? WHERE key=?",
                                 (json.dumps(claim), bootstrap.CLAIM_KEY))
        before, schema = _commit_image(db), _schema(db)
        with pytest.raises(bootstrap.ColdBuildError):
            _publish(db, receipt)
        assert _commit_image(db) == before and _schema(db) == schema
    finally:
        db.close()


def test_publish_rejects_nested_transaction_and_cancel(tmp_path):
    db = Database(tmp_path / "cancel.db")
    try:
        _seed_diary(db)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        before = _commit_image(db)
        with db.transaction():
            with pytest.raises(bootstrap.ColdBuildError, match="事务"):
                _publish(db, receipt)
        cancel = threading.Event()
        cancel.set()
        with pytest.raises(bootstrap.ColdBuildError) as result:
            _publish(db, receipt, cancel=cancel)
        assert result.value.code == "cold_build_cancelled"
        assert _commit_image(db) == before
    finally:
        db.close()


@pytest.mark.parametrize("content_only", [False, True])
def test_purge_after_freeze_requires_rebuild_and_never_restores_body(tmp_path, content_only):
    db = Database(tmp_path / "purge.db")
    try:
        diary, _ = _seed_diary(db, body="SECRET-before-purge")
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        db.purge_source(diary["id"], content_only=content_only)
        before = _commit_image(db)
        with pytest.raises(bootstrap.ColdBuildError):
            _publish(db, receipt)
        assert _commit_image(db) == before
        fresh = bootstrap.build_stage(db, tmp_path / "scratch")
        assert _publish(db, fresh)["ready"] is True
        for table in ("sync_entity_details", "sync_projection", "sync_changes"):
            rows = db._conn.execute(f'SELECT * FROM "{table}"').fetchall()
            assert "SECRET-before-purge" not in str([tuple(r) for r in rows])
    finally:
        db.close()


def test_new_tail_returns_to_batches_and_publishes_new_entities(tmp_path, monkeypatch):
    db = Database(tmp_path / "tail.db")
    try:
        _seed_diary(db)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        original = bootstrap._Publish._finish
        added = []

        def finish(self):
            if not added:
                diary, _ = _seed_diary(db, "2026-10-21", "created after freeze")
                added.append(diary["id"])
            return original(self)

        monkeypatch.setattr(bootstrap._Publish, "_finish", finish)
        state = _publish(db, receipt)
        assert state["publish_tail_retries"] == 1
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_entity_registry WHERE entity_type='diary' AND entity_id=?",
            (added[0],),
        ).fetchone()[0] == 1
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_date_generations WHERE diary_date='2026-10-21'"
        ).fetchone()[0] == 1
        _read_snapshot(db)
    finally:
        db.close()


def test_existing_writer_can_finish_before_publish_on_shared_database(tmp_path):
    db = Database(tmp_path / "writer.db")
    held, release, entered = threading.Event(), threading.Event(), threading.Event()
    errors, states = [], []
    threads = []
    try:
        diary, _ = _seed_diary(db)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")

        def writer():
            try:
                with db.transaction():
                    db.save_draft(diary["id"], "writer before publish", device_id=None)
                    held.set()
                    assert release.wait(5)
            except BaseException as exc:
                errors.append(exc)

        def publisher():
            entered.set()
            try:
                states.append(_publish(db, receipt))
            except BaseException as exc:
                errors.append(exc)

        threads.append(threading.Thread(target=writer))
        threads[0].start()
        assert held.wait(5)
        threads.append(threading.Thread(target=publisher))
        threads[1].start()
        assert entered.wait(5)
        threads[1].join(.1)
        assert threads[1].is_alive(), "another thread's transaction is not a nested caller"
        release.set()
        for thread in threads:
            thread.join(10)
        assert not errors and len(states) == 1 and states[0]["ready"]
        assert all(not t.is_alive() for t in threads)
    finally:
        release.set()
        for thread in threads:
            thread.join(10)
        db.close()


def test_missing_expected_detail_is_not_published_as_detail_free(tmp_path):
    db = Database(tmp_path / "missing.db")
    try:
        diary, _ = _seed_diary(db)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        db.save_draft(diary["id"], "expected detail", device_id=None)
        with db.transaction():
            db._conn.execute("DELETE FROM sync_entity_details WHERE entity_type='draft'")
        before = _commit_image(db)
        with pytest.raises(bootstrap.ColdBuildError):
            _publish(db, receipt)
        assert _commit_image(db) == before
    finally:
        db.close()


@pytest.mark.parametrize("size", [70 * 1024, 600 * 1024])
def test_omitted_projection_keeps_exact_large_fixed_detail(tmp_path, size):
    db = Database(tmp_path / "large.db")
    try:
        diary, _ = _seed_diary(db)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        db.save_draft(diary["id"], "X" * size, device_id=None)
        expected = tuple(db._conn.execute(
            "SELECT detail_json,detail_bytes,detail_hash FROM sync_entity_details"
            " WHERE entity_type='draft' AND entity_id=? ORDER BY entity_version DESC LIMIT 1",
            (diary["id"],),
        ).fetchone())
        assert db._conn.execute(
            "SELECT projection_json FROM sync_projection WHERE entity_type='draft' AND entity_id=?",
            (diary["id"],),
        ).fetchone()[0] is None
        assert _publish(db, receipt)["ready"]
        assert tuple(db._conn.execute(
            "SELECT detail_json,detail_bytes,detail_hash FROM sync_entity_details"
            " WHERE entity_type='draft' AND entity_id=? ORDER BY entity_version DESC LIMIT 1",
            (diary["id"],),
        ).fetchone()) == expected
        _read_snapshot(db)
    finally:
        db.close()


def test_delta_rows_obey_byte_budget(tmp_path, monkeypatch):
    db = Database(tmp_path / "bytes.db")
    try:
        diary, _ = _seed_diary(db)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        for i in range(18):
            db.save_draft(diary["id"], str(i) + "Z" * (50 * 1024), device_id=None)
        original = bootstrap._Publish._rows
        batches = []

        def observed(cursor):
            rows = original(cursor)
            weight = sum(bootstrap._row_bytes(r) for r in rows)
            assert len(rows) <= bootstrap.BATCH_ROWS
            assert weight <= bootstrap.BATCH_BYTES or len(rows) == 1
            batches.append((len(rows), weight))
            return rows

        monkeypatch.setattr(bootstrap._Publish, "_rows", staticmethod(observed))
        assert _publish(db, receipt)["ready"]
        assert any(1 < count < 18 and weight > 400 * 1024 for count, weight in batches)
        _read_snapshot(db)
    finally:
        db.close()


def test_nested_ref_keeps_version_created_after_freeze(tmp_path):
    from tests.test_mobile_sync_preimages import _item

    db = Database(tmp_path / "refs.db")
    try:
        raw = "固定引用的合成正文。"
        diary, revision = _seed_diary(db, body=raw)
        candidate = db._conn.execute("SELECT id FROM candidates LIMIT 1").fetchone()[0]
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        args = dict(item_id=candidate, version=1, diary_id=diary["id"],
                    revision_id=revision["id"], raw_text=raw, quote="合成")
        _item(db, **args)
        assert db.set_candidate_status(candidate, "approved")
        ref = json.loads(db._conn.execute(
            "SELECT projection_json FROM sync_projection WHERE entity_type='candidate' AND entity_id=?",
            (candidate,),
        ).fetchone()[0])["item_ref"]
        assert ref is not None
        _item(db, **args, status="superseded")
        expected = [tuple(r) for r in db._conn.execute(
            "SELECT * FROM sync_entity_details WHERE entity_type='personal_item' AND entity_id=?"
            " ORDER BY entity_version", (candidate,),
        )]
        assert len(expected) >= 2
        assert _publish(db, receipt)["ready"]
        assert [tuple(r) for r in db._conn.execute(
            "SELECT * FROM sync_entity_details WHERE entity_type='personal_item' AND entity_id=?"
            " ORDER BY entity_version", (candidate,),
        )] == expected
        assert json.loads(db._conn.execute(
            "SELECT projection_json FROM sync_projection WHERE entity_type='candidate' AND entity_id=?",
            (candidate,),
        ).fetchone()[0])["item_ref"] == ref
        _read_snapshot(db)
    finally:
        db.close()


def test_second_publisher_cannot_take_an_active_lease(tmp_path, monkeypatch):
    path = tmp_path / "lease.db"
    first, second = Database(path), Database(path)
    paused, release = threading.Event(), threading.Event()
    results, errors = [], []
    worker = None
    try:
        _seed_diary(first)
        receipt = bootstrap.build_stage(first, tmp_path / "scratch")
        original = bootstrap._Publish._finish

        def finish(self):
            if self._db is first:
                paused.set()
                assert release.wait(5)
            return original(self)

        monkeypatch.setattr(bootstrap._Publish, "_finish", finish)

        def publish():
            try:
                results.append(_publish(first, receipt))
            except BaseException as exc:
                errors.append(exc)

        worker = threading.Thread(target=publish)
        worker.start()
        assert paused.wait(5)
        with pytest.raises(bootstrap.ColdBuildError) as conflict:
            _publish(second, receipt)
        assert conflict.value.code == "cold_build_busy"
        release.set()
        worker.join(10)
        assert not worker.is_alive() and not errors and results[0]["ready"]
    finally:
        release.set()
        if worker is not None:
            worker.join(10)
        second.close()
        first.close()


@pytest.mark.parametrize("bad", ["columns", "predicate"])
def test_snapshot_rejects_wrong_known_index_signature(tmp_path, bad):
    db = Database(tmp_path / "bad-index.db")
    try:
        _seed_diary(db)
        SyncRepository(db).ensure_read_model()
        with db.transaction():
            table = "sync_projection" if bad == "columns" else "sync_entity_registry"
            name = db._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=?"
                " AND name IN ('idx_sync_projection_owner','idx_sync_stage_projection_owner',"
                " 'idx_sync_registry_tombstone','idx_sync_stage_registry_tombstone')",
                (table,),
            ).fetchone()[0]
            db._conn.execute(f'DROP INDEX "{name}"')
            if bad == "columns":
                db._conn.execute(f'CREATE INDEX "{name}" ON sync_projection(owner_id)')
            else:
                db._conn.execute(f'CREATE INDEX "{name}"'
                                 " ON sync_entity_registry(owner_id,entity_type,entity_id)"
                                 " WHERE tombstone_json IS NULL")
        with pytest.raises(SyncProtocolError, match="索引形状"):
            _read_snapshot(db)
    finally:
        db.close()
