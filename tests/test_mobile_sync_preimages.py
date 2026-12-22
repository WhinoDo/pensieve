"""T14 B1：稀疏快照写前副本的生产捕获、引用、清理闭包（真实业务入口）。

覆盖 `docs/plans/2026-10-18-t14-sparse-snapshot-spec.md` §4–§9/§21：

- 迁移 13→14 只追加表/列，中断整体回滚，旧物化快照行保持可读；
- 真实业务写入（`insert_diary`/`save_draft`/`insert_candidates`/
  `set_candidate_status`/`upsert_dataset_item`/`purge_source`）在 H 之后第一次
  触达某身份时，为每个仍可读的稀疏父冻结**同一份**旧状态，同组重复不覆盖；
- 资格只看 owner/epoch/open+complete/未过期：status/TTL/epoch/owner 各自负控，
  H 低于 cursor_floor 时仍必须捕获（不能加 H>=floor 过滤）；
- 写前副本保护旧固定详情（`_snapshot_ref`），重启重建的嵌套引用也包含它，
  最后一次引用消失后由有界 GC 回收；
- 清理按两种子表合计 ≤200 键/≤512 KiB 真实投影/墓碑字节分批，父行在两表都空
  后才删，批次间释放锁，失败保留已提交进度并可重试。

B1 还没有公共稀疏登记入口（B2 才有）：这里用真实
`snapshots.create_snapshot` 固定 H/epoch 后，把该登记改成 `storage_kind='sparse'`
并删掉物化副本行，作为**明确的合成边界夹具**——它不是端到端默认快照证据，
也不能用来宣称 B2 的 wire/分页/complete 已完成。资格负控里额外插入的父登记/
容量投影同样只是边界夹具，不是业务或 wire 样例。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from server import migrations
from server.db import Database
from server.sync import details as detail_store
from server.sync import journal, retention, snapshots
from server.sync.repository import SyncRepository

BASE = datetime(2026, 10, 18, 12, 0, 0, tzinfo=timezone.utc)


def _iso(offset: float) -> str:
    return (BASE + timedelta(seconds=offset)).isoformat()


def _moment(offset: float) -> datetime:
    return BASE + timedelta(seconds=offset)


@pytest.fixture
def clock(monkeypatch):
    """只注入既有 clock seam（journal/snapshots/retention），不改系统时间。"""
    value = [0]
    monkeypatch.setattr(journal, "_now_iso", lambda: _iso(value[0]))
    monkeypatch.setattr(snapshots, "_now", lambda: _moment(value[0]))
    monkeypatch.setattr(retention, "_now", lambda: _moment(value[0]))
    return value


def _ready(db: Database) -> SyncRepository:
    repo = SyncRepository(db)
    assert repo.ensure_read_model()["ready"]
    return repo


def _sparse_parent(db: Database, *, epoch: str) -> str:
    """建立真实的稀疏父登记（B2 起公共 create 默认就是稀疏）。"""
    created = snapshots.create_snapshot(
        db, epoch=epoch, reason="initial", storage_kind="sparse"
    )
    return created["snapshot_id"]


def _insert_parent(db: Database, snapshot_id: str, *, epoch: str, owner: str = "pensieve",
                   status: str = "open", expires_at: str | None = None,
                   high_water: int = 0) -> None:
    """资格负控用的合成父登记：只复制真实列形状，不代表任何业务快照。"""
    db._conn.execute(
        "INSERT INTO sync_snapshots(snapshot_id, owner_id, high_water,"
        " catch_up_high_water, status, page_count, created_at, expires_at,"
        " completed_at, epoch, storage_kind) VALUES (?,?,?,NULL,?,0,?,?,NULL,?, 'sparse')",
        (snapshot_id, owner, high_water, status, _iso(0), expires_at or _iso(3600), epoch),
    )


def _preimages(db: Database, *, entity_type: str, entity_id: str) -> list:
    return db._conn.execute(
        "SELECT snapshot_id, image_kind, entity_version, projection_json,"
        " projection_hash, tombstone_json, detail_bytes, captured_at"
        " FROM sync_snapshot_preimages WHERE entity_type=? AND entity_id=?"
        " ORDER BY snapshot_id",
        (entity_type, entity_id),
    ).fetchall()


def _detail_versions(db: Database, *, entity_type: str, entity_id: str) -> set[int]:
    return {
        int(row["entity_version"])
        for row in db._conn.execute(
            "SELECT entity_version FROM sync_entity_details"
            " WHERE entity_type=? AND entity_id=?",
            (entity_type, entity_id),
        )
    }


def _item(db: Database, *, item_id: str, version: int, diary_id: str, revision_id: str,
          raw_text: str, quote: str, status: str = "approved") -> dict:
    """真实个人条目写入（与 `_seed_item` 同形状，base 表主键 id 唯一）。"""
    start = raw_text.index(quote)
    item = {
        "id": item_id,
        "logical_id": f"l-{item_id}",
        "item_version": version,
        "owner_id": "pensieve",
        "kind": "preference",
        "payload": {"topic": "环境", "preferred": quote},
        "display_text": quote,
        "statement_type": "explicit_statement",
        "evidence": [{"quote": quote, "span": [start, start + len(quote)]}],
        "status": status,
        "source": {"diary_id": diary_id, "revision_id": revision_id},
        "content_hash": f"h-{item_id}-{version}-{status}",
        "export_eligible": True,
        "memory_eligible": True,
    }
    db.upsert_dataset_item(item)
    return item


# —— 迁移 13 → 14 ————————————————————————————————————————


def test_migration_14_keeps_legacy_materialized_rows_and_rolls_back_on_failure(
    tmp_path, monkeypatch
):
    path = tmp_path / "migrate14.db"
    full = list(migrations.MIGRATIONS)
    monkeypatch.setattr(migrations, "MIGRATIONS", full[:13])
    db = Database(path)
    try:
        assert db.migrations_applied[-1] == 13
        assert db._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_snapshot_preimages'"
        ).fetchone() is None
        # 迁移 13 形状的旧物化副本行（还没有 storage_kind 列）。
        db._conn.execute(
            "INSERT INTO sync_snapshots(snapshot_id, owner_id, high_water,"
            " catch_up_high_water, status, page_count, created_at, expires_at,"
            " completed_at, epoch) VALUES"
            " ('snap-legacy','pensieve',1,NULL,'open',1,"
            " '2026-10-18T00:00:00+00:00','2099-01-01T00:00:00+00:00',NULL,'')"
        )
        db._conn.execute(
            "INSERT INTO sync_snapshot_items(snapshot_id, position, entity_type,"
            " entity_id, entity_version, lifecycle, projection_json,"
            " projection_hash, tombstone_json, detail_ref, detail_bytes) VALUES"
            " ('snap-legacy',0,'diary','d-legacy',1,'active',"
            " '{\"entity_type\":\"diary\"}','"
            + "0" * 64
            + "',NULL,NULL,0)"
        )
        db._conn.commit()
    finally:
        db.close()

    # 迁移 14 中途失败：DDL、新表与版本号一起回滚，不残留半套结构。
    version, name, sql = full[13]
    monkeypatch.setattr(
        migrations,
        "MIGRATIONS",
        [*full[:13], (version, name, [*sql, "INSERT INTO missing_preimage_table VALUES (1)"])],
    )
    with pytest.raises(sqlite3.OperationalError):
        Database(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == 13
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE name='sync_snapshot_preimages'"
        ).fetchall() == []
        assert "storage_kind" not in {
            row[1] for row in conn.execute("PRAGMA table_info(sync_snapshots)")
        }

    monkeypatch.setattr(migrations, "MIGRATIONS", full)
    db = Database(path)
    try:
        assert db.migrations_applied == list(range(14, 26))
        legacy = db._conn.execute(
            "SELECT storage_kind, status FROM sync_snapshots WHERE snapshot_id='snap-legacy'"
        ).fetchone()
        assert (legacy["storage_kind"], legacy["status"]) == ("materialized", "open")
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_items WHERE snapshot_id='snap-legacy'"
        ).fetchone()[0] == 1
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_preimages"
        ).fetchone()[0] == 0
        # 旧物化快照仍按真实读页入口可读（新增存储类型不改变原语义）。
        page = snapshots.read_page(db, snapshot_id="snap-legacy", cursor=None)
        assert page["items"] and page["items"][0]["entity_id"] == "d-legacy"
        # 运行时副本不进完整备份，持久格式仍是 v8。
        backup = db.full_backup()
        assert backup["version"] == 16 and "sync_snapshot_preimages" not in backup
        restored = Database(tmp_path / "restored.db")
        try:
            restored.restore_backup(backup)
            assert restored._conn.execute(
                "SELECT COUNT(*) FROM sync_snapshot_preimages"
            ).fetchone()[0] == 0
        finally:
            restored.close()
    finally:
        db.close()


# —— 捕获：两个父、冻结 H 旧态、新增 absent、同组重复 ————————————————


def test_capture_freezes_h_state_once_per_parent(tmp_path, clock):
    db = Database(tmp_path / "capture.db")
    try:
        repo = _ready(db)
        epoch = repo.subject()["epoch"]
        diary = db.insert_diary("2026-10-18", "H 之前的第一代日记正文。")
        db.save_draft(diary["id"], "H 之前的第一代草稿正文。")
        first = _sparse_parent(db, epoch=epoch)
        second = _sparse_parent(db, epoch=epoch)
        assert first != second

        # H 之后：真实业务写两次（第二次再和下一次同组重复触达）+ 新建实体。
        db.save_draft(diary["id"], "H 之后的第二代草稿正文。")
        with db.transaction():
            db.save_draft(diary["id"], "H 之后的第三代草稿正文。")
            db.save_draft(diary["id"], "H 之后的第四代草稿正文。")
        created_after = db.insert_diary("2026-10-19", "H 之后新建的日记正文。")

        rows = _preimages(db, entity_type="draft", entity_id=diary["id"])
        assert {row["snapshot_id"] for row in rows} == {first, second}
        for row in rows:
            assert row["image_kind"] == "active"
            # 冻结的是 H 时的旧 outerV（insert_diary 已写第一代草稿），
            # 不是后来的最新草稿。
            assert int(row["entity_version"]) == 2
            projection = json.loads(row["projection_json"])
            assert projection["draft_version"] == 2
            assert int(row["detail_bytes"]) > 0
            assert row["tombstone_json"] is None
        assert 2 in _detail_versions(db, entity_type="draft", entity_id=diary["id"])
        current = db._conn.execute(
            "SELECT draft_version FROM diary_drafts WHERE diary_id=?", (diary["id"],)
        ).fetchone()
        assert int(current["draft_version"]) == 5

        absent = _preimages(db, entity_type="diary", entity_id=created_after["id"])
        assert {row["snapshot_id"] for row in absent} == {first, second}
        for row in absent:
            assert row["image_kind"] == "absent"
            assert row["entity_version"] is None and row["projection_json"] is None
            assert int(row["detail_bytes"]) == 0
    finally:
        db.close()


# —— 删除：H 时只剩无正文墓碑的身份冻结 deleted 副本 ————————————————


def test_capture_records_bodyless_tombstone_for_already_deleted_identity(tmp_path, clock):
    """§10 B 的“墓碑后重新登记”：H 时只剩永久墓碑，后续删除登记不能再带正文。

    `purge_source` 先整体失效 owner 快照再登记删除，所以这里用同一真实 journal
    入口（`record_change(operation="delete")`，purge 的删除登记就是它）在真实
    墓碑状态上验证 `deleted` 分支；不是第二套删除实现。
    """
    db = Database(tmp_path / "deleted-image.db")
    try:
        repo = _ready(db)
        epoch = repo.subject()["epoch"]
        diary = db.insert_diary("2026-10-18", "将被清除的合成正文。")
        assert db.delete_diary(diary["id"]) is True
        tombstone = db._conn.execute(
            "SELECT entity_version, tombstone_json FROM sync_entity_registry"
            " WHERE entity_type='diary' AND entity_id=?", (diary["id"],)
        ).fetchone()
        assert tombstone["tombstone_json"]
        parent = _sparse_parent(db, epoch=epoch)

        with db.transaction():
            journal.record_change(
                db,
                entity_type="diary",
                entity_id=diary["id"],
                lifecycle="deleted",
                operation="delete",
                diary_date="2026-10-18",
            )
            # 同事务重复触达不得覆盖首次冻结。
            journal.record_change(
                db,
                entity_type="diary",
                entity_id=diary["id"],
                lifecycle="deleted",
                operation="delete",
                diary_date="2026-10-18",
            )

        rows = _preimages(db, entity_type="diary", entity_id=diary["id"])
        assert [row["snapshot_id"] for row in rows] == [parent]
        row = rows[0]
        assert row["image_kind"] == "deleted"
        assert int(row["entity_version"]) == int(tombstone["entity_version"])
        assert row["projection_json"] is None and row["projection_hash"] is None
        assert json.loads(row["tombstone_json"])["entity_id"] == diary["id"]
        assert int(row["detail_bytes"]) == 0
        assert _detail_versions(db, entity_type="diary", entity_id=diary["id"]) == set()
    finally:
        db.close()


# —— 资格：status/TTL/epoch/owner 负控与 H<floor 正例 ——————————————————


def test_capture_follows_status_ttl_epoch_and_owner(tmp_path, clock):
    db = Database(tmp_path / "guards.db")
    try:
        repo = _ready(db)
        epoch = repo.subject()["epoch"]
        diary = db.insert_diary("2026-10-18", "资格负控合成正文。")
        good = _sparse_parent(db, epoch=epoch)
        completed = "snap-completed"
        _insert_parent(db, completed, epoch=epoch, status="complete",
                       high_water=int(repo.metadata()["published_seq"]))
        _insert_parent(db, "snap-invalidated", epoch=epoch, status="invalidated")
        _insert_parent(db, "snap-expired", epoch=epoch, expires_at=_iso(0))
        _insert_parent(db, "snap-foreign-epoch", epoch="foreign-epoch")
        _insert_parent(db, "snap-foreign-owner", epoch=epoch, owner="other")
        db._conn.commit()

        with db.transaction():
            db.save_draft(diary["id"], "资格负控之后的草稿。")
            # 在提交后维护之前检查，否则过期/失效父被清掉会掩盖错误捕获。
            rows = _preimages(db, entity_type="draft", entity_id=diary["id"])
            assert {row["snapshot_id"] for row in rows} == {good, completed}
    finally:
        db.close()


def test_capture_still_happens_when_high_water_is_below_cursor_floor(tmp_path, clock):
    db = Database(tmp_path / "floor.db")
    try:
        repo = _ready(db)
        epoch = repo.subject()["epoch"]
        diary = db.insert_diary("2026-10-18", "H 低于下限的合成正文。")
        parent = _sparse_parent(db, epoch=epoch)
        high_water = int(
            db._conn.execute(
                "SELECT high_water FROM sync_snapshots WHERE snapshot_id=?", (parent,)
            ).fetchone()["high_water"]
        )
        # 快照之后先有一笔真实写，再真实整组淘汰日志把下限推到 H 以上。
        db.insert_diary("2026-10-19", "推进已发布水位的合成正文。")
        retention.sweep(db, max_bytes=1)
        floor = int(repo.metadata()["cursor_floor"])
        assert floor > high_water

        db.save_draft(diary["id"], "H 低于下限之后的草稿。")

        rows = _preimages(db, entity_type="draft", entity_id=diary["id"])
        assert [row["snapshot_id"] for row in rows] == [parent]
        assert rows[0]["image_kind"] == "active"
    finally:
        db.close()


# —— 同事务 / 嵌套 savepoint 回滚 ————————————————————————————


def test_nested_savepoint_rollback_drops_preimages(tmp_path, clock):
    db = Database(tmp_path / "savepoint.db")
    try:
        repo = _ready(db)
        epoch = repo.subject()["epoch"]
        diary = db.insert_diary("2026-10-18", "保存点回滚合成正文。")
        parent = _sparse_parent(db, epoch=epoch)

        with pytest.raises(RuntimeError):
            with db.transaction():
                db.save_draft(diary["id"], "会被回滚的草稿正文。")
                shared = db._journal
                assert shared is not None
                mark = shared.mark()
                assert len(mark) == 2, "保存点标记冻结 seq 集合与下限标志"
                db.save_draft(diary["id"], "回滚前第二次草稿正文。")
                raise RuntimeError("injected business failure")

        assert _preimages(db, entity_type="draft", entity_id=diary["id"]) == []
        assert db._conn.execute(
            "SELECT COUNT(*) FROM diary_drafts WHERE diary_id=?", (diary["id"],)
        ).fetchone()[0] == 1, "业务写与写前副本一起回滚"

        # 回滚后的第一次真实写仍然冻结 H 时的旧态（一次且只有一次）。
        db.save_draft(diary["id"], "回滚后的草稿正文。")
        rows = _preimages(db, entity_type="draft", entity_id=diary["id"])
        assert [row["snapshot_id"] for row in rows] == [parent]
        assert int(rows[0]["entity_version"]) == 1
    finally:
        db.close()


def test_inner_savepoint_failure_keeps_outer_preimages_and_commit(tmp_path, clock):
    """真实内层保存点失败后外层继续提交：内层登记/写前副本全回滚。

    只注入一次运行时异常（真实 ``ROLLBACK TO business_1``），不是夹具错误：
    内层新建日记/草稿的写前副本与变更组登记必须一起撤销，外层先前那条旧态
    既不能被内层回滚带走，也不能被内层提交覆盖；外层随后仍可正常提交，且
    同一父里同一身份只冻结一次。
    """
    db = Database(tmp_path / "inner-savepoint.db")
    try:
        repo = _ready(db)
        epoch = repo.subject()["epoch"]
        diary = db.insert_diary("2026-10-18", "内层回滚合成正文。")
        parent = _sparse_parent(db, epoch=epoch)

        with db.transaction():
            db.save_draft(diary["id"], "外层第一次草稿正文。")
            outer_rows = [tuple(row) for row in _preimages(
                db, entity_type="draft", entity_id=diary["id"]
            )]
            assert len(outer_rows) == 1 and outer_rows[0][0] == parent
            with pytest.raises(RuntimeError):
                with db.transaction():
                    inner = db.insert_diary("2026-10-19", "内层合成正文。")
                    db.save_draft(inner["id"], "内层草稿正文。")
                    assert _preimages(db, entity_type="draft", entity_id=inner["id"])
                    raise RuntimeError("injected inner savepoint failure")
            # 内层写前副本与登记随保存点一起撤销，业务行也不存在。
            assert _preimages(db, entity_type="draft", entity_id=inner["id"]) == []
            assert db._conn.execute(
                "SELECT COUNT(*) FROM diaries WHERE id=?", (inner["id"],)
            ).fetchone()[0] == 0
            # 外层先前旧态原样保留，内层回滚不能把它删掉或改写成内层状态。
            assert [tuple(row) for row in _preimages(
                db, entity_type="draft", entity_id=diary["id"]
            )] == outer_rows
            db.save_draft(diary["id"], "外层提交前第二次草稿正文。")

        rows = _preimages(db, entity_type="draft", entity_id=diary["id"])
        assert [row["snapshot_id"] for row in rows] == [parent]
        assert [tuple(row) for row in rows] == outer_rows
    finally:
        db.close()


# —— 详情保护、过期父仍保护、最后释放 ————————————————————————


def test_preimage_protects_old_detail_until_copy_is_physically_removed(tmp_path, clock):
    db = Database(tmp_path / "protect.db")
    try:
        repo = _ready(db)
        epoch = repo.subject()["epoch"]
        diary = db.insert_diary("2026-10-18", "详情保护合成正文。")
        db.save_draft(diary["id"], "第一代草稿正文。")
        parent = _sparse_parent(db, epoch=epoch)
        db.save_draft(diary["id"], "第二代草稿正文。")
        # insert_diary 已写第一代草稿；H 时当前草稿是第二代（outerV=2）。
        assert 2 in _detail_versions(db, entity_type="draft", entity_id=diary["id"])

        # 日志整组淘汰后，旧详情只剩写前副本在保护。
        retention.sweep(db, max_bytes=1)
        assert 2 in _detail_versions(db, entity_type="draft", entity_id=diary["id"])

        # 父已过期但子行尚未物理删除：普通 GC 复核仍不能删它的引用。
        db._conn.execute(
            "UPDATE sync_snapshots SET expires_at='2000-01-01T00:00:00+00:00'"
            " WHERE snapshot_id=?",
            (parent,),
        )
        db._conn.commit()
        with db.transaction():
            detail_store.queue_all_details(db._conn)
            detail_store.reclaim_unreferenced_details(
                db._conn, owner_id="pensieve", limit=512
            )
        assert 2 in _detail_versions(db, entity_type="draft", entity_id=diary["id"])

        # 真实维护轮物理删掉副本（同一批入队+删除），父行清掉后才回收旧详情。
        swept = retention.sweep(db, keep_days=9_999)
        assert swept["snapshots"] == 1
        assert swept["more_work"] == 0
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshots WHERE snapshot_id=?", (parent,)
        ).fetchone()[0] == 0
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_preimages WHERE snapshot_id=?", (parent,)
        ).fetchone()[0] == 0
        assert _detail_versions(db, entity_type="draft", entity_id=diary["id"]) == {3}
    finally:
        db.close()


# —— 嵌套引用：重启重建包含写前副本，最后释放收敛 ————————————————


def test_restart_rebuild_reads_preimages_and_last_release_converges(tmp_path, clock):
    path = tmp_path / "nested.db"
    db = Database(path)
    try:
        repo = _ready(db)
        epoch = repo.subject()["epoch"]
        raw = "今天在安静的环境里整理工位，然后出去散步。"
        diary = db.insert_diary("2026-10-18", raw)
        revision = db.create_revision(diary["id"], raw, template_version="t")
        candidate_id = "cand-preimage-nested"
        db.insert_candidates(revision["id"], [
            {
                "id": candidate_id,
                "kind": "fact",
                "statement_type": "explicit_statement",
                "payload": {"statement": "喜欢安静"},
                "evidence": [
                    {"quote": "安静", "span": [raw.index("安静"), raw.index("安静") + 2]}
                ],
                "review_status": "proposed",
            }
        ])
        # 旧 item 版本先于快照产生：它没有自己的写前副本，只能靠旧 candidate
        # 的嵌套 item_ref 保护（§13 反例的同一顺序）。
        _item(db, item_id=candidate_id, version=1, diary_id=diary["id"],
              revision_id=revision["id"], raw_text=raw, quote="安静")
        assert db.set_candidate_status(candidate_id, "approved") is True
        # 同主键只能原地更新（base 表 id 是主键）：supersede 产生新的同步 outerV。
        _item(db, item_id=candidate_id, version=1, diary_id=diary["id"],
              revision_id=revision["id"], raw_text=raw, quote="安静", status="superseded")
        retention.sweep(db, max_bytes=1)

        accepted_version = int(
            db._conn.execute(
                "SELECT entity_version FROM sync_entity_registry"
                " WHERE entity_type='candidate' AND entity_id=?", (candidate_id,)
            ).fetchone()["entity_version"]
        )
        parent = _sparse_parent(db, epoch=epoch)
        # 快照之后第一次改 candidate：冻结 accepted 版本及其 item_ref。
        db.set_candidate_status(candidate_id, "needs_clarification")
        frozen = [
            row for row in _preimages(db, entity_type="candidate", entity_id=candidate_id)
            if row["snapshot_id"] == parent
        ]
        assert len(frozen) == 1
        assert int(frozen[0]["entity_version"]) == accepted_version
        assert json.loads(frozen[0]["projection_json"])["item_ref"] is not None

        # 真实重启前清派生状态，重启后由真实重建把写前副本也算进去。
        with db.transaction():
            db._conn.execute("DELETE FROM sync_detail_refs")
            db._conn.execute("DELETE FROM sync_runtime_state")
            detail_store.queue_all_details(db._conn)
    finally:
        db.close()

    db = Database(path)
    try:
        rebuilt = db._conn.execute(
            "SELECT COUNT(*) FROM sync_detail_refs WHERE source_type='candidate'"
            " AND source_id=? AND source_version=? AND ref_type='personal_item'"
            " AND ref_id=? AND ref_version=1",
            (candidate_id, accepted_version, candidate_id),
        ).fetchone()[0]
        assert rebuilt == 1, "重启重建必须从写前副本恢复 item_ref"

        # 旧 item v1 只靠这条重建的嵌套引用存在：GC 不能删。
        retention.sweep(db, keep_days=9_999)
        assert 1 in _detail_versions(db, entity_type="personal_item", entity_id=candidate_id)

        # 物理删除副本后最后引用消失：旧 candidate 详情与旧 item 版本被回收。
        db._conn.execute(
            "UPDATE sync_snapshots SET expires_at='2000-01-01T00:00:00+00:00'"
            " WHERE snapshot_id=?",
            (parent,),
        )
        db._conn.commit()
        first = retention.sweep(db, keep_days=9_999)
        assert first["snapshots"] == 1
        if _detail_versions(db, entity_type="personal_item", entity_id=candidate_id):
            second = retention.sweep(db, keep_days=9_999)
            assert second["snapshots"] == 0
        assert _detail_versions(db, entity_type="personal_item", entity_id=candidate_id) == {2}
        assert accepted_version not in _detail_versions(
            db, entity_type="candidate", entity_id=candidate_id
        )
        assert db._conn.execute("SELECT COUNT(*) FROM sync_gc_candidates").fetchone()[0] == 0
    finally:
        db.close()


# —— 有界物理清理：200 键 / 512 KiB、父行最后删、失败留进度 ————————————


def _big_projection(size: int) -> str:
    """容量夹具：合法 JSON、UTF-8 字节精确 size；不是业务/wire 样例。"""
    head = '{"entity_type":"draft","payload":"'
    tail = '"}'
    filler = "容" * ((size - len(head.encode()) - len(tail.encode())) // 3)
    text = head + filler + tail
    while len(text.encode("utf-8")) < size:
        text = head + filler + "x" + tail
        filler += "x"
    assert len(text.encode("utf-8")) == size
    return text


def test_bounded_copy_cleanup_respects_budget_and_keeps_progress(tmp_path, clock):
    path = tmp_path / "bounded-copy.db"
    db = Database(path)
    try:
        repo = _ready(db)
        epoch = repo.subject()["epoch"]
        db.insert_diary("2026-10-18", "有界清理合成正文。")
        parent = _sparse_parent(db, epoch=epoch)
        foreign = "snap-foreign-copy"
        _insert_parent(db, foreign, epoch=epoch, owner="other", status="expired",
                       expires_at=_iso(-10))
        db._conn.execute(
            "INSERT INTO sync_snapshot_preimages(snapshot_id, entity_type,"
            " entity_id, image_kind, entity_version, projection_json,"
            " projection_hash, tombstone_json, detail_bytes, captured_at)"
            " VALUES (?, 'draft', 'foreign-row', 'absent', NULL, NULL, NULL, NULL, 0, ?)",
            (foreign, _iso(0)),
        )
        # 容量夹具：260 个 absent（0 字节）+ 12 个 60 KiB 活动副本。
        for index in range(260):
            db._conn.execute(
                "INSERT INTO sync_snapshot_preimages(snapshot_id, entity_type,"
                " entity_id, image_kind, entity_version, projection_json,"
                " projection_hash, tombstone_json, detail_bytes, captured_at)"
                " VALUES (?, 'draft', ?, 'absent', NULL, NULL, NULL, NULL, 0, ?)",
                (parent, f"synth-absent-{index:03d}", _iso(0)),
            )
        for index in range(12):
            db._conn.execute(
                "INSERT INTO sync_snapshot_preimages(snapshot_id, entity_type,"
                " entity_id, image_kind, entity_version, projection_json,"
                " projection_hash, tombstone_json, detail_bytes, captured_at)"
                " VALUES (?, 'draft', ?, 'active', 1, ?, ?, NULL, 0, ?)",
                (parent, f"synth-big-{index:02d}", _big_projection(60 * 1024), "b" * 64,
                 _iso(0)),
            )
        db._conn.execute(
            "UPDATE sync_snapshots SET expires_at='2000-01-01T00:00:00+00:00'"
            " WHERE snapshot_id=?",
            (parent,),
        )
        db._conn.commit()

        first = retention.sweep(db, keep_days=9_999)
        assert first["snapshots"] == 0, "未清完的父登记不能删"
        assert first["snapshot_items"] == 200, "单批最多 200 个候选键"
        assert first["snapshot_bytes"] <= 512 * 1024, "单批投影/墓碑字节有上限"
        assert first["more_work"] == 1
        assert retention.maintenance_due(db) is True

        # 批次之间事务/RLock 已释放：另一连接能立即取得写边界。
        other = sqlite3.connect(path)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
        finally:
            other.close()

        # 注入一个真实删除失败：该批整体回滚，已提交进度保留、父登记保留。
        db._conn.execute(
            "CREATE TRIGGER block_copy_delete BEFORE DELETE ON sync_snapshot_preimages"
            " WHEN OLD.entity_id='synth-big-00'"
            " BEGIN SELECT RAISE(ABORT, 'injected copy delete failure'); END"
        )
        db._conn.commit()
        before_failed = db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_preimages WHERE snapshot_id=?", (parent,)
        ).fetchone()[0]
        assert before_failed < 272, "前置控制：第一轮必须已经提交了部分进度"
        with pytest.raises(sqlite3.DatabaseError):
            retention.sweep(db, keep_days=9_999)
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_preimages WHERE snapshot_id=?", (parent,)
        ).fetchone()[0] == before_failed, "失败批整体回滚，不留半批"
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshots WHERE snapshot_id=?", (parent,)
        ).fetchone()[0] == 1
        db._conn.execute("DROP TRIGGER block_copy_delete")
        db._conn.commit()

        for _round in range(20):
            last = retention.sweep(db, keep_days=9_999)
            if not last["more_work"]:
                break
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshots WHERE snapshot_id=?", (parent,)
        ).fetchone()[0] == 0
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_preimages WHERE snapshot_id=?", (parent,)
        ).fetchone()[0] == 0
        # 异 owner 对照行完全不变。
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_preimages WHERE snapshot_id=?", (foreign,)
        ).fetchone()[0] == 1
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshots WHERE snapshot_id=?", (foreign,)
        ).fetchone()[0] == 1
    finally:
        db.close()



def test_two_distinct_high_waters_keep_their_own_first_old_state(tmp_path, clock):
    path = tmp_path / "two-high-waters.db"
    db = Database(path)
    expected = {}
    try:
        repo = _ready(db)
        epoch = repo.subject()["epoch"]
        diary = db.insert_diary("2026-10-18", "第一代合成正文。")
        for next_body in ("第二代合成正文。", "第三代合成正文。"):
            parent = _sparse_parent(db, epoch=epoch)
            row = db._conn.execute(
                "SELECT entity_version,projection_json,projection_hash FROM sync_projection"
                " WHERE entity_type='draft' AND entity_id=?", (diary["id"],),
            ).fetchone()
            expected[parent] = tuple(row)
            db.save_draft(diary["id"], next_body)
        waters = [row[0] for row in db._conn.execute(
            "SELECT high_water FROM sync_snapshots WHERE snapshot_id IN (?,?) ORDER BY high_water",
            tuple(expected),
        )]
        assert len(waters) == 2 and waters[0] < waters[1]
        # Old values remain frozen even after their change-log history is evicted.
        retention.sweep(db, max_bytes=1)
        assert _detail_versions(db, entity_type="draft", entity_id=diary["id"]) == {1, 2, 3}
    finally:
        db.close()
    db = Database(path)
    try:
        rows = _preimages(db, entity_type="draft", entity_id=diary["id"])
        actual = {row["snapshot_id"]: (row["entity_version"], row["projection_json"], row["projection_hash"]) for row in rows}
        assert actual == expected
    finally:
        db.close()


def test_zero_high_water_captures_new_identities_as_absent(tmp_path, clock):
    db = Database(tmp_path / "zero-high-water.db")
    try:
        repo = _ready(db)
        assert repo.metadata()["published_seq"] == 0
        parent = _sparse_parent(db, epoch=repo.subject()["epoch"])
        assert db._conn.execute(
            "SELECT high_water FROM sync_snapshots WHERE snapshot_id=?", (parent,),
        ).fetchone()[0] == 0
        diary = db.insert_diary("2026-10-18", "H=0之后新增的合成正文。")
        rows = db._conn.execute(
            "SELECT entity_type,entity_id,image_kind,entity_version,projection_json,"
            "projection_hash,tombstone_json,detail_bytes FROM sync_snapshot_preimages WHERE snapshot_id=?",
            (parent,),
        ).fetchall()
        assert {(row["entity_type"], row["entity_id"]) for row in rows} == {
            ("diary", diary["id"]), ("draft", diary["id"]),
        }
        assert all(tuple(row)[2:] == ("absent", None, None, None, None, 0) for row in rows)
    finally:
        db.close()
