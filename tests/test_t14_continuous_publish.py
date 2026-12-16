"""T14 §32：持续 5Hz 写入下的冷发布追平（真实 Database/真实事件/写事务计数）。

覆盖 ``docs/plans/2026-10-19-t14-cold-bootstrap-spec.md`` §32 的追平吞吐与不变量：

- **写事务预算**：小事件至多三张非空载荷表加登记事务；无行删除与空末页不再各自开
  事务。旧实现按源码至少 7 次/事件（3 次删除 + 3 次复制的末页 + 1 次登记），
  这里用真实 ``Database``、真实业务写、真实事件统计 ``_write_batch`` 次数；
  计数只用于证明冗余写被消除，**不作为性能通过结论**。
- **分页边界**：正好 200 行与 201 行尾批都要完整复制，不丢行、不越界。
- **并发与认领**：失去认领时不误推进水位；取消/失败保留上一个已提交水位。
- **隐私**：私密失效与删除必须清掉已发布基线里的旧正文。
- **恢复**：失败后重试与重复执行对账一致。

512 KiB 字节预算与超大固定详情由既有 ``tests/test_t14_b2_publish.py`` 的
``test_delta_rows_obey_byte_budget``、``test_omitted_projection_keeps_exact_large_fixed_detail``
覆盖；purge 后必须重建 stage 由既有
``tests/test_t14_b2_publish.py::test_purge_after_freeze_requires_rebuild_and_never_restores_body``
覆盖；本文件不复制这些套件。空表/空末页由上面的写事务预算用例顺带覆盖
（无行删除与空复制页都不再产生独立事务）。

只用临时 SQLite 与合成数据；不读真实 ``data/pensieve.db``、``.env`` 或备份。
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager

import pytest

from server.db import Database
from server.sync import bootstrap
from tests.test_t14_cold_bootstrap import _claim_value, _commit_image, _seed_diary


def _count_write_batches(monkeypatch):
    """统计真实写事务次数；只包装真实实现，不替换任何语义。"""
    counter = {"n": 0}
    original = bootstrap._Publish._write_batch

    @contextmanager
    def counted(self):
        counter["n"] += 1
        with original(self) as value:
            yield value

    monkeypatch.setattr(bootstrap._Publish, "_write_batch", counted)
    return counter


def _pending_events(db, receipt) -> int:
    """冻结之后仍要追平的真实事件数。"""
    return db._conn.execute(
        "SELECT COUNT(*) FROM sync_changes WHERE owner_id=? AND seq>?",
        (receipt["owner"], receipt["high_water"]),
    ).fetchone()[0]


def _first_pending_seq(db, receipt) -> int:
    return db._conn.execute(
        "SELECT MIN(seq) FROM sync_changes WHERE seq>?", (receipt["high_water"],)
    ).fetchone()[0]


def _draft_identity(db, diary_id) -> tuple:
    row = db._conn.execute(
        "SELECT owner_id,entity_type,entity_id,entity_version FROM sync_entity_registry"
        " WHERE entity_type='draft' AND entity_id=?",
        (diary_id,),
    ).fetchone()
    assert row is not None
    return tuple(row)


def _source_count(db, owner_id, entity_type, entity_id, version) -> int:
    return db._conn.execute(
        "SELECT COUNT(*) FROM sync_entity_sources"
        " WHERE owner_id=? AND entity_type=? AND entity_id=? AND entity_version=?",
        (owner_id, entity_type, entity_id, version),
    ).fetchone()[0]


def _add_sources(db, owner_id, entity_type, entity_id, version, count) -> None:
    """合成同一固定版本的来源行；只用来把分页顶到 200/201 行边界。"""
    rows = [
        (owner_id, entity_type, entity_id, version, "synthetic", f"src-{index:05d}")
        for index in range(count)
    ]
    with db.transaction():
        db._conn.executemany(
            "INSERT OR REPLACE INTO sync_entity_sources"
            "(owner_id,entity_type,entity_id,entity_version,source_type,source_id)"
            " VALUES (?,?,?,?,?,?)",
            rows,
        )


def _ready_at(db):
    return db._conn.execute("SELECT ready_at FROM sync_metadata WHERE id=1").fetchone()[0]


def _append_delete_event(db, owner_id, entity_type, entity_id, version) -> int:
    """合成一条删除事件；真实删除入口都会连带 purge 日志，无法单独走追平删除路径。"""
    with db.transaction():
        cursor = db._conn.execute(
            "INSERT INTO sync_changes(owner_id,group_id,group_size,entity_type,entity_id,"
            "entity_version,operation,lifecycle,projection_json,projection_hash,"
            "tombstone_json,committed_at) VALUES (?,?,1,?,?,?,'delete','deleted',NULL,NULL,NULL,?)",
            (owner_id, owner_id, entity_type, entity_id, int(version), bootstrap._now_iso()),
        )
        return int(cursor.lastrowid)


def test_small_events_do_not_commit_empty_payload_batches(tmp_path, monkeypatch):
    """小事件保留有界载荷批和登记提交，去掉空删除与空复制页。"""
    db = Database(tmp_path / "one-transaction.db")
    try:
        diary, _ = _seed_diary(db)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        for index in range(5):
            db.save_draft(diary["id"], f"after freeze {index}", device_id=None)
        events = _pending_events(db, receipt)
        assert events >= 5
        counter = _count_write_batches(monkeypatch)
        state = bootstrap.publish_stage(db, receipt)
        assert state["ready"] is True
        # 每事件至多三张非空载荷表和一次登记，另保留追平读取的两次提交。
        assert counter["n"] <= events * 4 + 2
    finally:
        db.close()


@pytest.mark.parametrize("total", [200, 201])
def test_source_page_boundary_copies_every_row(tmp_path, monkeypatch, total):
    """正好 200 行与 201 行尾批都要完整进已发布基线，且不多开写事务。"""
    db = Database(tmp_path / "page.db")
    try:
        diary, _ = _seed_diary(db)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        db.save_draft(diary["id"], "page boundary", device_id=None)
        owner_id, entity_type, entity_id, version = _draft_identity(db, diary["id"])
        existing = _source_count(db, owner_id, entity_type, entity_id, version)
        _add_sources(db, owner_id, entity_type, entity_id, version, total - existing)
        events = _pending_events(db, receipt)
        counter = _count_write_batches(monkeypatch)
        state = bootstrap.publish_stage(db, receipt)
        assert state["ready"] is True
        assert _source_count(db, owner_id, entity_type, entity_id, version) == total
        assert counter["n"] <= events * 4 + 2 + (total > 200)
    finally:
        db.close()


def test_lost_claim_does_not_advance_the_watermark(tmp_path, monkeypatch):
    """认领被接管后必须停手，且不得把水位推过最后一个已提交事件。"""
    path = tmp_path / "claim.db"
    db, other = Database(path), Database(path)
    stolen = {}
    original = bootstrap._Publish._write_batch

    @contextmanager
    def steal_once(self):
        if not stolen and self._watermark > receipt["high_water"]:
            stolen["watermark"] = self._watermark
            record = _claim_value(db)
            record["token"] = "other-builder"
            with other.transaction():
                other._conn.execute(
                    "UPDATE sync_runtime_state SET value=?, updated_at=? WHERE key=?",
                    (
                        bootstrap.canonical_json(record),
                        bootstrap._now_iso(),
                        bootstrap.CLAIM_KEY,
                    ),
                )
        with original(self) as value:
            yield value

    try:
        diary, _ = _seed_diary(db)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        db.save_draft(diary["id"], "after freeze", device_id=None)
        monkeypatch.setattr(bootstrap._Publish, "_write_batch", steal_once)
        with pytest.raises(bootstrap.ColdBuildError) as caught:
            bootstrap.publish_stage(db, receipt)
        assert caught.value.code == "cold_build_conflict"
        assert _claim_value(db)["applied_watermark"] == stolen["watermark"]
        assert _ready_at(db) is None
    finally:
        other.close()
        db.close()


def test_cancel_keeps_the_last_committed_watermark(tmp_path, monkeypatch):
    """取消必须停在最后一个已提交水位，且不发布基线。"""
    db = Database(tmp_path / "cancel.db")
    original = bootstrap._Publish._write_batch
    cancel = threading.Event()

    @contextmanager
    def cancel_after_progress(self):
        with original(self) as value:
            yield value
        if not cancel.is_set() and self._watermark > receipt["high_water"]:
            cancel.set()

    try:
        diary, _ = _seed_diary(db)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        db.save_draft(diary["id"], "after freeze", device_id=None)
        first_seq = _first_pending_seq(db, receipt)
        monkeypatch.setattr(bootstrap._Publish, "_write_batch", cancel_after_progress)
        with pytest.raises(bootstrap.ColdBuildError) as caught:
            bootstrap.publish_stage(db, receipt, cancel=cancel)
        assert caught.value.code == "cold_build_cancelled"
        assert _claim_value(db)["applied_watermark"] == first_seq
        assert _ready_at(db) is None
    finally:
        db.close()


def test_failed_publish_keeps_the_previous_watermark_and_retry_reconciles(
    tmp_path, monkeypatch
):
    """发布中途失败保留上一个已提交水位；重试后与重复执行都对账一致。"""
    db = Database(tmp_path / "retry.db")
    original = bootstrap._Publish._write_batch
    failed = {"done": False}

    @contextmanager
    def fail_first_batch(self):
        if not failed["done"]:
            failed["done"] = True
            raise sqlite3.OperationalError("injected write failure")
        with original(self) as value:
            yield value

    try:
        diary, _ = _seed_diary(db)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        versions_before = db._conn.execute(
            "SELECT COUNT(*) FROM sync_entity_details WHERE entity_type='draft' AND entity_id=?",
            (diary["id"],),
        ).fetchone()[0]
        db.save_draft(diary["id"], "after freeze", device_id=None)
        monkeypatch.setattr(bootstrap._Publish, "_write_batch", fail_first_batch)
        with pytest.raises(sqlite3.OperationalError):
            bootstrap.publish_stage(db, receipt)
        assert _claim_value(db)["applied_watermark"] == receipt["high_water"]
        assert _ready_at(db) is None
        monkeypatch.undo()
        state = bootstrap.publish_stage(db, receipt)
        assert state["ready"] is True
        high = db._conn.execute("SELECT MAX(seq) FROM sync_changes").fetchone()[0]
        assert state["published_seq"] == high
        details = db._conn.execute(
            "SELECT entity_version,detail_json FROM sync_entity_details"
            " WHERE entity_type='draft' AND entity_id=?",
            (diary["id"],),
        ).fetchall()
        assert len(details) == versions_before + 1
        assert any("after freeze" in str(row[1]) for row in details)
        image = _commit_image(db)
        assert bootstrap.publish_stage(db, receipt)["ready"] is True
        assert _commit_image(db) == image
    finally:
        db.close()


def test_private_invalidation_requires_rebuild_instead_of_restoring_old_body(tmp_path):
    db = Database(tmp_path / "private.db")
    try:
        _seed_diary(db, body="PRIVATE-DIARY-BODY")
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        candidate = db._conn.execute("SELECT id FROM candidates LIMIT 1").fetchone()[0]
        db.set_candidate_status(candidate, "source_stale")
        before = _commit_image(db)
        with pytest.raises(bootstrap.ColdBuildError) as caught:
            bootstrap.publish_stage(db, receipt)
        assert caught.value.code == "cold_build_superseded"
        assert _commit_image(db) == before
        assert db._conn.execute(
            "SELECT detail_json FROM sync_entity_details WHERE entity_type='candidate'"
        ).fetchall() == []
        assert _ready_at(db) is None
    finally:
        db.close()


@pytest.mark.parametrize("source_rows", [1, 200, 201])
def test_delete_event_clears_old_body(tmp_path, source_rows):
    db = Database(tmp_path / "delete.db")
    try:
        diary, _ = _seed_diary(db, body="PRIVATE-DIARY-BODY")
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        version = db._conn.execute(
            "SELECT entity_version FROM sync_entity_registry WHERE entity_type='diary' AND entity_id=?",
            (diary["id"],),
        ).fetchone()[0]
        # 合成 stage 载荷顶到删除批边界；真实私密入口另测 purge 后拒绝旧 stage。
        with db.transaction():
            db._conn.executemany(
                "INSERT INTO sync_stage_entity_sources VALUES (?,?,?,?,?,?)",
                [(receipt["owner"], "diary", diary["id"], version,
                  "synthetic", f"private-{i:03d}") for i in range(source_rows)],
            )
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_stage_entity_sources"
            " WHERE entity_type='diary' AND entity_id=? AND source_type='synthetic'",
            (diary["id"],),
        ).fetchone()[0] == source_rows
        unrelated = [tuple(row) for row in db._conn.execute(
            "SELECT * FROM sync_stage_entity_sources WHERE entity_id!=? ORDER BY rowid",
            (diary["id"],),
        )]
        _append_delete_event(db, receipt["owner"], "diary", diary["id"], version)
        assert bootstrap.publish_stage(db, receipt)["ready"]
        assert db._conn.execute(
            "SELECT detail_json FROM sync_entity_details WHERE entity_type='diary' AND entity_id=?",
            (diary["id"],),
        ).fetchall() == []
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_entity_sources WHERE entity_type='diary' AND entity_id=?",
            (diary["id"],),
        ).fetchone()[0] == 0
        assert [tuple(row) for row in db._conn.execute(
            "SELECT * FROM sync_entity_sources WHERE entity_id!=? ORDER BY rowid",
            (diary["id"],),
        )] == unrelated
    finally:
        db.close()


def test_large_detail_is_not_committed_with_a_second_payload_batch(tmp_path, monkeypatch):
    db = Database(tmp_path / 'bounded-payload.db')
    try:
        diary, _ = _seed_diary(db)
        receipt = bootstrap.build_stage(db, tmp_path / 'scratch')
        db.save_draft(diary['id'], 'X' * (600 * 1024))
        identity = tuple(db._conn.execute(
            "SELECT owner_id,entity_type,entity_id,entity_version FROM sync_entity_registry "
            "WHERE entity_type='draft' AND entity_id=?", (diary['id'],)
        ).fetchone())
        with db.transaction():
            db._conn.executemany(
                'INSERT OR REPLACE INTO sync_entity_sources VALUES (?,?,?,?,?,?)',
                [(*identity, 'synthetic', f'row-{i:03d}') for i in range(200)],
            )
        batches = []
        original = bootstrap._Publish._write_batch

        def image(conn):
            result = {}
            for suffix in ('entity_details', 'entity_sources', 'detail_refs'):
                columns, primary = bootstrap._STAGE_LAYOUT[suffix]
                for row in conn.execute(f'SELECT * FROM sync_stage_{suffix}'):
                    key = (suffix, *(row[k] for k in primary))
                    result[key] = bootstrap._row_bytes(tuple(row))
            return result

        @contextmanager
        def observed(self):
            with original(self) as (conn, pending):
                before = image(conn)
                yield conn, pending
                after = image(conn)
                added = after.keys() - before.keys()
                size = sum(after[key] for key in added)
                count = len(added)
            if count:
                batches.append((count, size))

        monkeypatch.setattr(bootstrap._Publish, '_write_batch', observed)
        assert bootstrap.publish_stage(db, receipt)['ready']
        assert any(size > bootstrap.BATCH_BYTES for _, size in batches)
        assert all(count <= bootstrap.BATCH_ROWS for count, _ in batches), batches
        assert all(size <= bootstrap.BATCH_BYTES or count == 1 for count, size in batches), batches
    finally:
        db.close()
