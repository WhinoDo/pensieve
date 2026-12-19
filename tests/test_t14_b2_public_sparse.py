"""T14 B2：公共稀疏登记、有界分页、签名键集游标与 complete CAS。

覆盖 `docs/plans/2026-10-18-t14-sparse-snapshot-spec.md` §5–§6 与 §21.4 之后的
B2 范围：

- 公共 ``create_snapshot`` 默认登记稀疏父（不复制正文、不生成物化子行），
  H/epoch 与 ``page_count`` 的“条数”语义保持；
- 固定逻辑视图 = current 投影/永久墓碑 + 写前副本，H 之后的新建/修改/删除
  都只影响增量，不改已固定页；
- 每窗最多 200 候选/来源，页最多 200 项/512 KiB（真实 canonical UTF-8 字节），
  密集 absent 可以零输出但必须前进，截断后续页不丢行；
- 游标严格绑定 snapshot/H/server/owner/epoch，phase/type/id 做类型/长度/相位
  校验，旧物化 position 游标与新格式互不误解；
- complete 逐窗校验身份/hash/bytes/ref/墓碑 H/预期条数，最后短写事务重验
  状态/TTL/epoch/floor 并首次 CAS 固定 H2；purge/TTL/淘汰/篡改失败都不提交
  半完成；H<floor 仍可分页但 complete 拒绝。

只用临时 SQLite 与合成数据。批量分页样例用真实 journal 登记（无业务行时
保留调用方冻结投影），行为用例走真实 ``insert_diary``/``save_draft``/
``delete_diary``/``purge_source``。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest

from server import migrations
from server.db import Database
from server.schema import SchemaError
from server.sync import cursors, journal, snapshots
from server.sync import service
from server.sync.repository import SyncProtocolError, SyncRepository
from server.sync.schema import canonical_json


def _ready(db: Database) -> SyncRepository:
    repo = SyncRepository(db)
    assert repo.ensure_read_model()["ready"]
    return repo


def _seed_diary(db: Database, date: str = "2026-10-18",
                body: str = "T14 B2 合成正文。"):
    diary = db.insert_diary(date, body)
    db.create_revision(diary["id"], body, template_version="freeform", template_date=date)
    return diary


def _synthetic_diaries(db: Database, ids: list[str], *, version: int = 1) -> None:
    """用真实 journal 入口批量登记合成 diary 投影（无业务行）。

    `build_wire_projection` 对没有业务行的 diary 会使用调用方传入的冻结 hint，
    因此这些行仍是正常的同步投影/日志，只是没有外置详情；用于分页边界而不是
    业务语义断言。
    """
    with db.transaction():
        for entity_id in ids:
            journal.record_change(
                db,
                entity_type="diary",
                entity_id=entity_id,
                lifecycle="active",
                entity_version=version,
                diary_date="2025-01-01",
                diary_generation=1,
                projection={
                    "entity_type": "diary",
                    "diary_date": "2025-01-01",
                    "diary_version": version,
                    "diary_generation": 1,
                    "withdrawn": False,
                },
            )


def _all_items(db: Database, snapshot_id: str) -> list[dict]:
    items: list[dict] = []
    cursor = None
    while True:
        page = snapshots.read_page(db, snapshot_id=snapshot_id, cursor=cursor)
        assert page["page_bytes"] == len(canonical_json(page["items"]).encode("utf-8"))
        items.extend(page["items"])
        if page["complete"]:
            assert page["next_cursor"] is None
            return items
        assert page["next_cursor"]
        cursor = page["next_cursor"]


def _by_identity(items: list[dict]) -> dict[tuple[str, str], dict]:
    view: dict[tuple[str, str], dict] = {}
    for item in items:
        key = (item["entity_type"], item["entity_id"])
        assert key not in view, "固定逻辑视图不得重复下发同一身份"
        view[key] = item
    return view


def test_public_sparse_create_registers_without_materializing(tmp_path):
    db = Database(tmp_path / "sparse-create.db")
    try:
        diary = _seed_diary(db)
        repo = _ready(db)
        created = snapshots.create_snapshot(
            db, epoch=repo.subject()["epoch"], reason="initial"
        )
        snapshot_id = created["snapshot_id"]
        parent = db._conn.execute(
            "SELECT storage_kind, page_count, status FROM sync_snapshots"
            " WHERE snapshot_id=?", (snapshot_id,)
        ).fetchone()
        assert (parent["storage_kind"], parent["status"]) == ("sparse", "open")
        # 公共路径真的不复制正文/不生成物化子行。
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_items WHERE snapshot_id=?",
            (snapshot_id,),
        ).fetchone()[0] == 0
        items = _by_identity(_all_items(db, snapshot_id))
        assert int(parent["page_count"]) == len(items)
        assert ("diary", diary["id"]) in items
        first = items[("diary", diary["id"])]
        assert first["lifecycle"] == "active" and first["detail_ref"]
        completed = snapshots.complete_snapshot(db, snapshot_id=snapshot_id)
        assert completed["catch_up_high_water"] >= created["high_water"]
        again = snapshots.complete_snapshot(db, snapshot_id=snapshot_id)
        assert again["catch_up_cursor"] == completed["catch_up_cursor"]
        assert again["catch_up_high_water"] == completed["catch_up_high_water"]
    finally:
        db.close()


def test_empty_snapshot_h_zero_page_and_catch_up_checkpoint(tmp_path):
    db = Database(tmp_path / "sparse-empty.db")
    try:
        repo = _ready(db)
        created = snapshots.create_snapshot(
            db, epoch=repo.subject()["epoch"], reason="initial"
        )
        assert created["high_water"] == 0
        page = created["page"]
        assert page["items"] == []
        assert page["complete"] is True and page["next_cursor"] is None
        assert page["page_bytes"] == 2
        completed = snapshots.complete_snapshot(db, snapshot_id=created["snapshot_id"])
        assert completed["high_water"] == 0
        assert completed["catch_up_high_water"] == 0
        changes = service.read_changes(db, cursor=completed["catch_up_cursor"])
        assert changes["changes"] == []
        assert changes["has_more"] is False
        # 契约：终页（含 H=H2 空追赶）仍返回非空检查点。
        assert changes["next_cursor"]
    finally:
        db.close()


def test_two_high_waters_and_preimages_freeze_each_snapshot(tmp_path):
    db = Database(tmp_path / "sparse-two-h.db")
    try:
        diary = _seed_diary(db)
        db.save_draft(diary["id"], "第一代草稿。")
        repo = _ready(db)
        epoch = repo.subject()["epoch"]
        first = snapshots.create_snapshot(db, epoch=epoch, reason="initial")
        db.save_draft(diary["id"], "第二代草稿。")
        second = snapshots.create_snapshot(db, epoch=epoch, reason="initial")
        assert second["high_water"] > first["high_water"]
        db.save_draft(diary["id"], "第三代草稿。")

        def draft_body(snapshot_id: str) -> str:
            items = _by_identity(_all_items(db, snapshot_id))
            return items[("draft", diary["id"])]["projection"]["body"]

        assert draft_body(first["snapshot_id"]) == "第一代草稿。"
        assert draft_body(second["snapshot_id"]) == "第二代草稿。"
        # H 之后新建的身份以 absent 冻结，不能出现在任一已登记视图里。
        later = _seed_diary(db, date="2026-10-19", body="H 之后新建的日记。")
        assert ("diary", later["id"]) not in _by_identity(_all_items(db, first["snapshot_id"]))
        assert ("diary", later["id"]) not in _by_identity(_all_items(db, second["snapshot_id"]))
        done_first = snapshots.complete_snapshot(db, snapshot_id=first["snapshot_id"])
        done_second = snapshots.complete_snapshot(db, snapshot_id=second["snapshot_id"])
        assert done_first["catch_up_high_water"] <= done_second["catch_up_high_water"]
        assert done_first["catch_up_cursor"] != done_second["catch_up_cursor"]
    finally:
        db.close()


def test_delete_and_recreate_freeze_tombstone_and_absent(tmp_path):
    db = Database(tmp_path / "sparse-delete.db")
    try:
        diary = _seed_diary(db, date="2026-10-20")
        repo = _ready(db)
        epoch = repo.subject()["epoch"]
        before = snapshots.create_snapshot(db, epoch=epoch, reason="initial")
        assert ("diary", diary["id"]) in _by_identity(_all_items(db, before["snapshot_id"]))
        # 日记删除 = purge 同一来源闭包：旧快照按既有隐私规则整体失效，不能继续读。
        assert db.delete_diary(diary["id"]) is True
        with pytest.raises(SyncProtocolError) as expired:
            snapshots.read_page(db, snapshot_id=before["snapshot_id"], cursor=None)
        assert expired.value.code == "snapshot_expired"

        after = snapshots.create_snapshot(db, epoch=epoch, reason="initial")
        recreated = _seed_diary(db, date="2026-10-20", body="同日期重建的合成正文。")
        assert recreated["id"] != diary["id"]

        after_view = _by_identity(_all_items(db, after["snapshot_id"]))
        deleted = after_view[("diary", diary["id"])]
        assert deleted["lifecycle"] == "deleted"
        assert deleted["projection"] is None and deleted["projection_hash"] is None
        assert deleted["tombstone"]["entity_id"] == diary["id"]
        assert int(deleted["tombstone"]["committed_seq"]) <= after["high_water"]
        # H 之后同日期重建的新身份不得进入已固定视图。
        assert ("diary", recreated["id"]) not in after_view
        assert snapshots.complete_snapshot(
            db, snapshot_id=after["snapshot_id"]
        )["catch_up_high_water"] >= 0
    finally:
        db.close()


def test_pagination_200_items_and_byte_exact(tmp_path):
    db = Database(tmp_path / "sparse-pages.db")
    try:
        repo = _ready(db)
        ids = [f"synth-diary-{index:04d}" for index in range(205)]
        _synthetic_diaries(db, ids)
        created = snapshots.create_snapshot(
            db, epoch=repo.subject()["epoch"], reason="initial"
        )
        first = created["page"]
        assert len(first["items"]) == 200
        assert first["next_cursor"]
        assert first["page_bytes"] == len(canonical_json(first["items"]).encode("utf-8"))
        second = snapshots.read_page(
            db, snapshot_id=created["snapshot_id"], cursor=first["next_cursor"]
        )
        assert len(second["items"]) == 5
        assert second["next_cursor"] is None and second["complete"] is True
        assert second["page_bytes"] == len(canonical_json(second["items"]).encode("utf-8"))
        seen = [item["entity_id"] for item in first["items"] + second["items"]]
        assert sorted(seen) == ids
        assert int(db._conn.execute(
            "SELECT page_count FROM sync_snapshots WHERE snapshot_id=?",
            (created["snapshot_id"],),
        ).fetchone()[0]) == 205
        snapshots.complete_snapshot(db, snapshot_id=created["snapshot_id"])
    finally:
        db.close()


def test_byte_budget_truncates_page_without_dropping_rows(tmp_path):
    db = Database(tmp_path / "sparse-bytes.db")
    try:
        repo = _ready(db)
        body = "x" * 50_000  # ASCII：canonical 内联约 50 KiB，低于 64 KiB 内联上限。
        with db.transaction():
            for index in range(12):
                journal.record_change(
                    db,
                    entity_type="draft",
                    entity_id=f"synth-draft-{index:02d}",
                    lifecycle="active",
                    projection={
                        "entity_type": "draft",
                        "draft_version": 1,
                        "body": body,
                        "accepted_spans": [],
                    },
                )
        created = snapshots.create_snapshot(
            db, epoch=repo.subject()["epoch"], reason="initial"
        )
        pages = [created["page"]]
        while pages[-1]["next_cursor"]:
            pages.append(snapshots.read_page(
                db, snapshot_id=created["snapshot_id"],
                cursor=pages[-1]["next_cursor"],
            ))
        assert len(pages) == 2, [len(page["items"]) for page in pages]
        for page in pages:
            assert len(page["items"]) <= 200
            assert page["page_bytes"] == len(canonical_json(page["items"]).encode("utf-8"))
            # 除单条超预算的进展例外，普通页都必须守住 512 KiB 预算。
            assert page["page_bytes"] <= 512 * 1024
        seen = [item["entity_id"] for page in pages for item in page["items"]]
        assert len(seen) == len(set(seen)) == 12
        snapshots.complete_snapshot(db, snapshot_id=created["snapshot_id"])
    finally:
        db.close()


def test_dense_absent_windows_progress_and_complete(tmp_path):
    db = Database(tmp_path / "sparse-absent.db")
    try:
        repo = _ready(db)
        # H 时只有 5 个身份，且键排序在 H 后新增的 absent 之后。
        present = [f"z-present-{index:02d}" for index in range(5)]
        _synthetic_diaries(db, present)
        created = snapshots.create_snapshot(
            db, epoch=repo.subject()["epoch"], reason="initial"
        )
        _synthetic_diaries(db, [f"a-absent-{index:04d}" for index in range(250)])
        items = _all_items(db, created["snapshot_id"])
        assert sorted(item["entity_id"] for item in items) == present
        assert int(db._conn.execute(
            "SELECT page_count FROM sync_snapshots WHERE snapshot_id=?",
            (created["snapshot_id"],),
        ).fetchone()[0]) == len(present)
        completed = snapshots.complete_snapshot(db, snapshot_id=created["snapshot_id"])
        assert completed["high_water"] == created["high_water"]
    finally:
        db.close()


def test_writes_between_windows_do_not_change_fixed_view(tmp_path):
    db = Database(tmp_path / "sparse-interleave.db")
    try:
        repo = _ready(db)
        ids = [f"synth-diary-{index:04d}" for index in range(205)]
        _synthetic_diaries(db, ids)
        created = snapshots.create_snapshot(
            db, epoch=repo.subject()["epoch"], reason="initial"
        )
        H = created["high_water"]
        first = created["page"]
        assert len(first["items"]) == 200

        # 分页之间：修改已下发身份、删除尚未下发身份、新增 H 后身份。
        with db.transaction():
            journal.record_change(
                db,
                entity_type="diary",
                entity_id=ids[0],
                lifecycle="active",
                entity_version=2,
                diary_date="2025-01-01",
                diary_generation=1,
                projection={
                    "entity_type": "diary",
                    "diary_date": "2025-01-01",
                    "diary_version": 2,
                    "diary_generation": 1,
                    "withdrawn": False,
                },
            )
            journal.record_change(
                db,
                entity_type="diary",
                entity_id=ids[-1],
                lifecycle="deleted",
                operation="delete",
                diary_date="2025-01-01",
                diary_generation=1,
            )
        _synthetic_diaries(db, ["a-new-after-h"])

        second = snapshots.read_page(
            db, snapshot_id=created["snapshot_id"], cursor=first["next_cursor"]
        )
        assert len(second["items"]) == 5
        assert second["next_cursor"] is None
        view = _by_identity(first["items"] + second["items"])
        assert set(view) == {("diary", entity_id) for entity_id in ids}
        assert int(view[("diary", ids[0])]["entity_version"]) == 1
        assert view[("diary", ids[0])]["lifecycle"] == "active"
        assert view[("diary", ids[-1])]["lifecycle"] == "active"
        assert view[("diary", ids[-1])]["tombstone"] is None
        completed = snapshots.complete_snapshot(db, snapshot_id=created["snapshot_id"])
        assert completed["high_water"] == H
        assert completed["catch_up_high_water"] > H
    finally:
        db.close()


def test_cursor_is_strict_and_bound_to_snapshot_and_format(tmp_path):
    db = Database(tmp_path / "sparse-cursor.db")
    try:
        diary = _seed_diary(db)
        repo = _ready(db)
        created = snapshots.create_snapshot(
            db, epoch=repo.subject()["epoch"], reason="initial"
        )
        snapshot_id = created["snapshot_id"]
        H = created["high_water"]
        other = snapshots.create_snapshot(
            db, epoch=repo.subject()["epoch"], reason="initial"
        )

        def rejected(cursor: str, expected: str = "cursor_expired") -> None:
            with pytest.raises(SyncProtocolError) as failure:
                snapshots.read_page(db, snapshot_id=snapshot_id, cursor=cursor)
            assert failure.value.code == expected

        # 合法稀疏游标的正控：真实身份键 + 本快照/水位可被接受。
        valid = cursors.mint(
            db, "snap", snapshot=snapshot_id, phase="active",
            type="diary", id=diary["id"], h=H,
        )
        page = snapshots.read_page(db, snapshot_id=snapshot_id, cursor=valid)
        assert all(
            (item["entity_type"], item["entity_id"]) > ("diary", diary["id"])
            for item in page["items"]
        )
        # 另一快照的游标不能借用。
        foreign = cursors.mint(
            db, "snap", snapshot=other["snapshot_id"], phase="active",
            type="diary", id=diary["id"], h=other["high_water"],
        )
        rejected(foreign)
        # 旧物化 position 游标不能被当作新格式。
        rejected(cursors.mint(db, "snap", snapshot=snapshot_id, position=0, h=H))
        # 水位不一致。
        rejected(cursors.mint(
            db, "snap", snapshot=snapshot_id, phase="active",
            type="diary", id=diary["id"], h=H + 1,
        ))
        # 相位/类型/长度/伪 int 都在签名校验后严格拒绝。
        rejected(cursors.mint(
            db, "snap", snapshot=snapshot_id, phase="absent", type="draft", id="x", h=H
        ))
        rejected(cursors.mint(
            db, "snap", snapshot=snapshot_id, phase="active", type="", id="x", h=H
        ))
        rejected(cursors.mint(
            db, "snap", snapshot=snapshot_id, phase="active", type="draft", id="x" * 257, h=H
        ))
        rejected(cursors.mint(
            db, "snap", snapshot=snapshot_id, phase="active", type="draft", id=7, h=H
        ))
        rejected(cursors.mint(
            db, "snap", snapshot=snapshot_id, phase="active", type="draft", id="x", h=True
        ))
        rejected(cursors.mint(
            db, "snap", snapshot=snapshot_id, phase="active", type="draft", id="x",
            position=0, h=H,
        ))
    finally:
        db.close()


@pytest.mark.parametrize("mutation", [
    "current_hash", "preimage_hash", "preimage_detail_bytes", "missing_detail",
    "tombstone_sequence", "page_count",
])
def test_complete_rejects_tampered_fixed_view(tmp_path, mutation):
    """篡改实际 current/写前副本/父登记条数必须失败，而不是 200 空成功。"""
    db = Database(tmp_path / f"sparse-tamper-{mutation}.db")
    try:
        diary = _seed_diary(db)
        repo = _ready(db)
        if mutation == "tombstone_sequence":
            db.delete_diary(diary["id"])
        else:
            db.save_draft(diary["id"], "H 前第一代草稿。")
        created = snapshots.create_snapshot(
            db, epoch=repo.subject()["epoch"], reason="initial"
        )
        snapshot_id = created["snapshot_id"]
        if mutation != "tombstone_sequence":
            db.save_draft(diary["id"], "H 后第二代草稿。")
        # 正控：未篡改的同一固定视图可以完成。
        snapshots.complete_snapshot(db, snapshot_id=snapshot_id)

        if mutation == "current_hash":
            # Draft writes already froze diary; use an unchanged revision as current.
            current = db._conn.execute(
                "SELECT entity_id FROM sync_projection WHERE entity_type='revision'"
            ).fetchone()
            assert current is not None
            assert not db._conn.execute(
                "SELECT 1 FROM sync_snapshot_preimages WHERE snapshot_id=? "
                "AND entity_type='revision' AND entity_id=?", (snapshot_id, current[0])
            ).fetchone()
            assert db._conn.execute(
                "UPDATE sync_projection SET projection_hash=? "
                "WHERE entity_type='revision' AND entity_id=?",
                ("0" * 64, current[0]),
            ).rowcount == 1
        elif mutation == "preimage_hash":
            db._conn.execute(
                "UPDATE sync_snapshot_preimages SET projection_hash=? "
                "WHERE snapshot_id=? AND entity_type='draft'",
                ("0" * 64, snapshot_id),
            )
        elif mutation == "preimage_detail_bytes":
            db._conn.execute(
                "UPDATE sync_snapshot_preimages SET detail_bytes=detail_bytes+1 "
                "WHERE snapshot_id=? AND entity_type='draft'",
                (snapshot_id,),
            )
        elif mutation == "missing_detail":
            row = db._conn.execute(
                "SELECT entity_version FROM sync_snapshot_preimages"
                " WHERE snapshot_id=? AND entity_type='draft'",
                (snapshot_id,),
            ).fetchone()
            assert row is not None
            db._conn.execute(
                "DELETE FROM sync_entity_details WHERE entity_type='draft'"
                " AND entity_id=? AND entity_version=?",
                (diary["id"], int(row["entity_version"])),
            )
        elif mutation == "tombstone_sequence":
            row = db._conn.execute(
                "SELECT tombstone_json FROM sync_entity_registry"
                " WHERE entity_type='diary' AND entity_id=?",
                (diary["id"],),
            ).fetchone()
            tombstone = json.loads(row["tombstone_json"])
            tombstone["committed_seq"] = int(created["high_water"]) + 1
            db._conn.execute(
                "UPDATE sync_entity_registry SET tombstone_json=?"
                " WHERE entity_type='diary' AND entity_id=?",
                (canonical_json(tombstone), diary["id"]),
            )
        else:
            db._conn.execute(
                "UPDATE sync_snapshots SET page_count=page_count+1 WHERE snapshot_id=?",
                (snapshot_id,),
            )
        db._conn.commit()

        with pytest.raises(SyncProtocolError) as failure:
            snapshots.complete_snapshot(db, snapshot_id=snapshot_id)
        assert failure.value.code == "internal_error"
        assert failure.value.retryable is True
    finally:
        db.close()


@pytest.mark.parametrize("reason", ["ttl", "purge", "evicted"])
def test_complete_fails_when_snapshot_is_no_longer_readable(tmp_path, monkeypatch, reason):
    db = Database(tmp_path / f"sparse-gone-{reason}.db")
    try:
        diary = _seed_diary(db)
        repo = _ready(db)
        clock = {"now": datetime.now(timezone.utc)}
        monkeypatch.setattr(snapshots, "_now", lambda: clock["now"])
        created = snapshots.create_snapshot(
            db, epoch=repo.subject()["epoch"], reason="initial"
        )
        snapshot_id = created["snapshot_id"]
        if reason == "ttl":
            clock["now"] += timedelta(seconds=1801)
        elif reason == "purge":
            db.purge_source(diary["id"])
        else:
            snapshots.complete_snapshot(db, snapshot_id=snapshot_id)
            clock["now"] += timedelta(seconds=1)
            snapshots.create_snapshot(db, epoch=repo.subject()["epoch"], reason="initial")
            clock["now"] += timedelta(seconds=1)
            snapshots.create_snapshot(db, epoch=repo.subject()["epoch"], reason="initial")
        with pytest.raises(SyncProtocolError) as failure:
            snapshots.complete_snapshot(db, snapshot_id=snapshot_id)
        assert failure.value.code == "snapshot_expired"
        assert failure.value.retryable is True
    finally:
        db.close()


def test_high_water_below_floor_pages_still_read_but_complete_rejects(tmp_path):
    db = Database(tmp_path / "sparse-floor.db")
    try:
        diary = _seed_diary(db)
        repo = _ready(db)
        created = snapshots.create_snapshot(
            db, epoch=repo.subject()["epoch"], reason="initial"
        )
        snapshot_id = created["snapshot_id"]
        db.save_draft(diary["id"], "H 之后推进 floor 的合成草稿。")
        db._conn.execute(
            "UPDATE sync_metadata SET cursor_floor=? WHERE id=1",
            (int(created["high_water"]) + 1,),
        )
        db._conn.commit()
        # 旧页仍可读（不按 floor 过滤固定视图）。
        assert _all_items(db, snapshot_id)
        with pytest.raises(SyncProtocolError) as failure:
            snapshots.complete_snapshot(db, snapshot_id=snapshot_id)
        assert failure.value.code == "snapshot_expired"
        # 失败的 complete 不能在事务里留下已固定的 H2。
        assert db._conn.execute(
            "SELECT catch_up_high_water FROM sync_snapshots WHERE snapshot_id=?",
            (snapshot_id,),
        ).fetchone()[0] is None
    finally:
        db.close()


def test_concurrent_first_complete_fixes_one_h2(tmp_path):
    """两个真实连接首次 complete：CAS 只固定一个 H2，双方读回同一游标。"""
    path = tmp_path / "sparse-complete-cas.db"
    holder = Database(path)
    contender = None
    try:
        _seed_diary(holder)
        repo = _ready(holder)
        created = snapshots.create_snapshot(
            holder, epoch=repo.subject()["epoch"], reason="initial"
        )
        contender = Database(path)
        barrier = threading.Barrier(2)
        results: dict[str, dict] = {}
        errors: list[tuple[str, BaseException]] = []

        def run(name: str, db: Database) -> None:
            try:
                barrier.wait(10)
                results[name] = snapshots.complete_snapshot(
                    db, snapshot_id=created["snapshot_id"]
                )
            except BaseException as exc:  # noqa: BLE001 - 测试要报告真实异常
                errors.append((name, exc))

        threads = [
            threading.Thread(target=run, args=("a", holder), daemon=True),
            threading.Thread(target=run, args=("b", contender), daemon=True),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(15)
        assert not any(thread.is_alive() for thread in threads)
        assert errors == []
        assert results["a"]["catch_up_high_water"] == results["b"]["catch_up_high_water"]
        assert results["a"]["catch_up_cursor"] == results["b"]["catch_up_cursor"]
    finally:
        if contender is not None:
            contender.close()
        holder.close()


def test_restored_database_drops_old_sparse_snapshots(tmp_path):
    """restore 清 runtime 快照/写前副本：旧 snapshot_id 明确 snapshot_expired。"""
    source = Database(tmp_path / "sparse-restore-source.db")
    try:
        _seed_diary(source)
        repo = _ready(source)
        created = snapshots.create_snapshot(
            source, epoch=repo.subject()["epoch"], reason="initial"
        )
        backup = source.full_backup()
    finally:
        source.close()
    restored = Database(tmp_path / "sparse-restore-target.db")
    try:
        restored.restore_backup(backup)
        assert restored._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshots"
        ).fetchone()[0] == 0
        assert restored._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_preimages"
        ).fetchone()[0] == 0
        with pytest.raises(SyncProtocolError) as failure:
            snapshots.complete_snapshot(restored, snapshot_id=created["snapshot_id"])
        assert failure.value.code == "snapshot_expired"
    finally:
        restored.close()


def test_materialized_and_sparse_parents_are_readable_side_by_side(tmp_path):
    db = Database(tmp_path / "sparse-mixed.db")
    try:
        diary = _seed_diary(db)
        repo = _ready(db)
        epoch = repo.subject()["epoch"]
        materialized = snapshots.create_snapshot(
            db, epoch=epoch, reason="initial", storage_kind="materialized"
        )
        sparse = snapshots.create_snapshot(db, epoch=epoch, reason="initial")
        kinds = {
            row["snapshot_id"]: row["storage_kind"]
            for row in db._conn.execute("SELECT snapshot_id, storage_kind FROM sync_snapshots")
        }
        assert kinds[materialized["snapshot_id"]] == "materialized"
        assert kinds[sparse["snapshot_id"]] == "sparse"
        assert ("diary", diary["id"]) in _by_identity(
            _all_items(db, materialized["snapshot_id"])
        )
        assert ("diary", diary["id"]) in _by_identity(_all_items(db, sparse["snapshot_id"]))
        assert snapshots.complete_snapshot(
            db, snapshot_id=materialized["snapshot_id"]
        )["catch_up_high_water"] >= 0
        assert snapshots.complete_snapshot(
            db, snapshot_id=sparse["snapshot_id"]
        )["catch_up_high_water"] >= 0
    finally:
        db.close()


# —— 迁移 15 / 恢复 / 预期详情事实（§21.6–§21.7） ————————————————


def _migration_14_database(path, monkeypatch):
    """造一个真实迁移 14 形状的库（还没有预期详情表）。"""
    full = list(migrations.MIGRATIONS)
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", full[:14])
        db = Database(path)
        assert db.migrations_applied[-1] == 14
        assert db._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table'"
            " AND name='sync_detail_expectations'"
        ).fetchone() is None
    return db, full


def _expectation_rows(db):
    return db._conn.execute(
        "SELECT p.entity_type, p.entity_id, p.entity_version,"
        " e.entity_version AS expected_version, e.detail_bytes"
        " FROM sync_projection p LEFT JOIN sync_detail_expectations e"
        "  ON e.owner_id=p.owner_id AND e.entity_type=p.entity_type"
        "  AND e.entity_id=p.entity_id"
    ).fetchall()


def test_migration_15_backfills_facts_and_restart_keeps_them(tmp_path, monkeypatch):
    path = tmp_path / "migrate15.db"
    db, full = _migration_14_database(path, monkeypatch)
    try:
        _seed_diary(db)
        repo = SyncRepository(db)
        repo._ensure_private_read_model()
        # 迁移 15 还缺席时稀疏不能“半可用”：公共入口退回物化登记。
        fallback = snapshots.create_snapshot(
            db, epoch=repo.subject()["epoch"], reason="initial"
        )
        assert db._conn.execute(
            "SELECT storage_kind FROM sync_snapshots WHERE snapshot_id=?",
            (fallback["snapshot_id"],),
        ).fetchone()[0] == "materialized"
        assert db._conn.execute("SELECT COUNT(*) FROM sync_projection").fetchone()[0] > 0
    finally:
        db.close()

    monkeypatch.setattr(migrations, "MIGRATIONS", full)
    db = Database(path)
    try:
        assert db.migrations_applied == list(range(15, 25))
        rows = _expectation_rows(db)
        assert rows
        assert all(int(row["expected_version"]) == int(row["entity_version"]) for row in rows)
        # 一次性回填必须来自真实 current 投影/详情，而不是把全部写成 0。
        assert any(int(row["detail_bytes"]) > 0 for row in rows)
        repo = _ready(db)
        created = snapshots.create_snapshot(
            db, epoch=repo.subject()["epoch"], reason="initial"
        )
        assert db._conn.execute(
            "SELECT storage_kind FROM sync_snapshots WHERE snapshot_id=?",
            (created["snapshot_id"],),
        ).fetchone()[0] == "sparse"
        snapshots.complete_snapshot(db, snapshot_id=created["snapshot_id"])
        before = [(row["entity_type"], row["entity_id"], int(row["detail_bytes"]))
                  for row in _expectation_rows(db)]
    finally:
        db.close()

    # 普通重启不重扫/不重置：事实与 current 版本保持一致。
    db = Database(path)
    try:
        assert db.migrations_applied == []
        after = [(row["entity_type"], row["entity_id"], int(row["detail_bytes"]))
                 for row in _expectation_rows(db)]
        assert after == before
    finally:
        db.close()


def test_migration_15_interrupted_backfill_rolls_back_and_retries(tmp_path, monkeypatch):
    path = tmp_path / "migrate15-red.db"
    db, full = _migration_14_database(path, monkeypatch)
    try:
        _seed_diary(db)
        SyncRepository(db)._ensure_private_read_model()
    finally:
        db.close()

    version, name, statements = full[14]
    assert version == 15
    with monkeypatch.context() as patch:
        patch.setattr(
            migrations,
            "MIGRATIONS",
            [*full[:14], (version, name, [*statements,
                                         "INSERT INTO missing_detail_expectations VALUES (1)"])],
        )
        with pytest.raises(sqlite3.OperationalError):
            Database(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == 14
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE name='sync_detail_expectations'"
        ).fetchall() == []

    # 失败整体回滚后重试：表与一次性回填一起成功，事实不缺任何 current 投影。
    monkeypatch.setattr(migrations, "MIGRATIONS", full)
    db = Database(path)
    try:
        assert db.migrations_applied == list(range(15, 25))
        rows = _expectation_rows(db)
        assert rows and all(int(row["expected_version"]) == int(row["entity_version"])
                            for row in rows)
    finally:
        db.close()


def test_restore_rebuilds_detail_expectations_atomically(tmp_path, monkeypatch):
    from server import backup as backup_module

    source = Database(tmp_path / "expect-restore-source.db")
    try:
        diary = _seed_diary(source)
        repo = _ready(source)
        created = snapshots.create_snapshot(
            source, epoch=repo.subject()["epoch"], reason="initial"
        )
        source.save_draft(diary["id"], "H 之后第二代草稿正文。")
        assert source._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_preimages WHERE snapshot_id=?",
            (created["snapshot_id"],),
        ).fetchone()[0] > 0
        expected = [(row["entity_type"], row["entity_id"])
                    for row in _expectation_rows(source)]
        package = source.full_backup()
        assert package["version"] == 16
        # 运行时派生事实不进完整备份：v8 形状不变。
        assert "sync_detail_expectations" not in package
    finally:
        source.close()

    target = Database(tmp_path / "expect-restore-target.db")
    try:
        real_rebuild = backup_module.rebuild_detail_expectations

        def interrupted(conn):
            raise RuntimeError("restore interrupted before expectations rebuild")

        # 回填中断：整个恢复事务回滚，不留“runtime 已清、事实没建”的半套状态。
        monkeypatch.setattr(backup_module, "rebuild_detail_expectations", interrupted)
        with pytest.raises(RuntimeError):
            target.restore_backup(package)
        for table in ("diaries", "sync_projection", "sync_entity_details",
                      "sync_detail_expectations", "sync_snapshots"):
            assert target._conn.execute(
                f'SELECT COUNT(*) FROM "{table}"'
            ).fetchone()[0] == 0, table

        monkeypatch.setattr(backup_module, "rebuild_detail_expectations", real_rebuild)
        target.restore_backup(package)
        assert target._conn.execute("SELECT COUNT(*) FROM sync_snapshots").fetchone()[0] == 0
        assert target._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_preimages"
        ).fetchone()[0] == 0
        rows = _expectation_rows(target)
        assert sorted(
            (row["entity_type"], row["entity_id"]) for row in rows
        ) == sorted(expected)
        assert all(int(row["expected_version"]) == int(row["entity_version"])
                   for row in rows)
        assert any(int(row["detail_bytes"]) > 0 for row in rows)
        repo = _ready(target)
        created = snapshots.create_snapshot(
            target, epoch=repo.subject()["epoch"], reason="initial"
        )
        completed = snapshots.complete_snapshot(target, snapshot_id=created["snapshot_id"])
        assert completed["catch_up_high_water"] >= created["high_water"]
    finally:
        target.close()


def test_zero_detail_projection_is_legal_and_missing_expectation_fails(tmp_path):
    db = Database(tmp_path / "expect-zero.db")
    try:
        repo = _ready(db)
        # 合成登记没有业务行 → 合法“零详情”投影（不能一律拒绝）。
        _synthetic_diaries(db, ["synth-zero-detail"])
        row = db._conn.execute(
            "SELECT entity_version FROM sync_projection WHERE entity_id='synth-zero-detail'"
        ).fetchone()
        expectation = db._conn.execute(
            "SELECT entity_version, detail_bytes FROM sync_detail_expectations"
            " WHERE entity_id='synth-zero-detail'"
        ).fetchone()
        assert (int(expectation["entity_version"]),
                int(expectation["detail_bytes"])) == (int(row["entity_version"]), 0)
        created = snapshots.create_snapshot(
            db, epoch=repo.subject()["epoch"], reason="initial"
        )
        item = _by_identity(_all_items(db, created["snapshot_id"]))[
            ("diary", "synth-zero-detail")
        ]
        assert item["detail_bytes"] == 0 and item["detail_ref"] is None
        snapshots.complete_snapshot(db, snapshot_id=created["snapshot_id"])
        # 第二份仍可读的快照用于负控（事实缺失后连 create 都会失败关闭）。
        second = snapshots.create_snapshot(
            db, epoch=repo.subject()["epoch"], reason="initial"
        )

        # 事实缺失不是“本来没有详情”：读页与 complete 都必须失败关闭。
        db._conn.execute(
            "DELETE FROM sync_detail_expectations WHERE entity_id='synth-zero-detail'"
        )
        db._conn.commit()
        with pytest.raises(SyncProtocolError) as page_failure:
            _all_items(db, second["snapshot_id"])
        assert page_failure.value.code == "internal_error"
        with pytest.raises(SyncProtocolError) as failure:
            snapshots.complete_snapshot(db, snapshot_id=second["snapshot_id"])
        assert failure.value.code == "internal_error" and failure.value.retryable
        assert db._conn.execute(
            "SELECT catch_up_high_water FROM sync_snapshots WHERE snapshot_id=?",
            (second["snapshot_id"],),
        ).fetchone()[0] is None
    finally:
        db.close()


def test_out_of_line_chinese_escaped_detail_pages_and_completes(tmp_path):
    db = Database(tmp_path / "expect-out-of-line.db")
    try:
        diaries = []
        for index in range(3):
            diary = _seed_diary(db, date=f"2026-10-2{index}")
            # 中文多字节 + 引号/反斜杠/换行转义：canonical UTF-8 超过 64 KiB 内联上限。
            body = (f"中文正文{index}，\"引号\"与\\反斜杠\\\n" * 4000)[:49_000]
            db.save_draft(diary["id"], body)
            diaries.append(diary)
        repo = _ready(db)
        out_of_line = db._conn.execute(
            "SELECT p.entity_id, p.entity_version, p.projection_json,"
            " e.entity_version AS expected_version, e.detail_bytes"
            " FROM sync_projection p JOIN sync_detail_expectations e"
            "  ON e.owner_id=p.owner_id AND e.entity_type=p.entity_type"
            "  AND e.entity_id=p.entity_id"
            " WHERE p.entity_type='draft'"
        ).fetchall()
        assert len(out_of_line) == 3
        for row in out_of_line:
            assert row["projection_json"] is None  # 省略投影，正文在固定版本详情
            assert int(row["expected_version"]) == int(row["entity_version"])
            assert int(row["detail_bytes"]) > 64 * 1024
        created = snapshots.create_snapshot(
            db, epoch=repo.subject()["epoch"], reason="initial"
        )
        items = _all_items(db, created["snapshot_id"])
        drafts = [item for item in items if item["entity_type"] == "draft"]
        assert len(drafts) == 3
        for item in drafts:
            assert item["projection"] is None
            assert item["detail_ref"] and item["detail_bytes"] > 64 * 1024
        snapshots.complete_snapshot(db, snapshot_id=created["snapshot_id"])

        # 当前版本详情丢失：complete 必须明确失败，不能把预期字节静默变 0。
        second = snapshots.create_snapshot(
            db, epoch=repo.subject()["epoch"], reason="initial"
        )
        current = db._conn.execute(
            "SELECT entity_id, entity_version FROM sync_projection"
            " WHERE entity_type='draft' ORDER BY entity_id LIMIT 1"
        ).fetchone()
        assert db._conn.execute(
            "DELETE FROM sync_entity_details WHERE entity_type='draft'"
            " AND entity_id=? AND entity_version=?",
            (current["entity_id"], int(current["entity_version"])),
        ).rowcount == 1
        db._conn.commit()
        # 旧页仍按固定事实可读（detail_ref 仍在），complete 失败并保留 H2 空。
        page = snapshots.read_page(db, snapshot_id=second["snapshot_id"], cursor=None)
        assert any(item["entity_type"] == "draft" and item["detail_ref"]
                   for item in page["items"])
        with pytest.raises(SyncProtocolError) as failure:
            snapshots.complete_snapshot(db, snapshot_id=second["snapshot_id"])
        assert failure.value.code == "internal_error" and failure.value.retryable
        assert db._conn.execute(
            "SELECT catch_up_high_water FROM sync_snapshots WHERE snapshot_id=?",
            (second["snapshot_id"],),
        ).fetchone()[0] is None
    finally:
        db.close()


# —— 真实两连接竞争：窗口之间与最终 CAS 之前（§21.6） ————————————


def _make_oldest(db, snapshot_id):
    # 秒级 created_at 相同会按随机 ID 排序；显式固定被淘汰目标的前提。
    db._conn.execute(
        "UPDATE sync_snapshots SET created_at=? WHERE snapshot_id=?",
        ((datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat(), snapshot_id),
    )
    db._conn.commit()


def _compete_with_snapshot(db, snapshot_id, mutation, diary_id, package):
    if mutation == "purge":
        db.purge_source(diary_id)
    elif mutation == "ttl":
        assert db._conn.execute(
            "UPDATE sync_snapshots SET expires_at=? WHERE snapshot_id=?",
            ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), snapshot_id),
        ).rowcount == 1
        db._conn.commit()
    elif mutation == "restore":
        before = db.full_backup()
        with pytest.raises(SchemaError, match="恢复仅支持空数据库"):
            db.restore_backup(package)
        after = db.full_backup()
        for key in before.keys() - {"created_at", "checksum"}:
            assert after[key] == before[key], key
        return
    else:
        assert mutation == "third_snapshot"
        for _ in range(2):
            snapshots.create_snapshot(
                db, epoch=SyncRepository(db).subject()["epoch"], reason="initial"
            )
    row = db._conn.execute(
        "SELECT status, expires_at FROM sync_snapshots WHERE snapshot_id=?", (snapshot_id,)
    ).fetchone()
    assert row is None or row["status"] in ("expired", "invalidated") or (
        row["expires_at"] < datetime.now(timezone.utc).isoformat()
    ), "竞争操作必须实际使目标快照不可用"


def _assert_not_completed(db, snapshot_id):
    row = db._conn.execute(
        "SELECT catch_up_high_water FROM sync_snapshots WHERE snapshot_id=?", (snapshot_id,)
    ).fetchone()
    # purge/淘汰/restore 可物理删除父记录；父不存在同样不能签发 H2。
    assert row is None or row["catch_up_high_water"] is None


def _complete_after_competitor(db, snapshot_id, mutation):
    if mutation == "restore":
        # 活跃读模型属于非空数据库：恢复必须被拒绝，既有快照仍可完成。
        completed = snapshots.complete_snapshot(db, snapshot_id=snapshot_id)
        row = db._conn.execute(
            "SELECT high_water, catch_up_high_water FROM sync_snapshots WHERE snapshot_id=?",
            (snapshot_id,),
        ).fetchone()
        assert completed["high_water"] == row["high_water"]
        assert completed["catch_up_high_water"] == row["catch_up_high_water"]
        return
    with pytest.raises(SyncProtocolError) as failure:
        snapshots.complete_snapshot(db, snapshot_id=snapshot_id)
    assert failure.value.code == "snapshot_expired" and failure.value.retryable
    _assert_not_completed(db, snapshot_id)


def _trace_until(db, statement, action):
    """在真实语句边界触发一次另一连接上的动作；返回已触发标记。

    只旁观本连接的 SQLite trace，不 mock 领域操作，也不提前执行动作：动作在
    该语句**即将执行**的那一刻发生，因此它落在两个真实事务边界之间。
    """
    fired = []

    def trace(sql):
        if fired:
            return
        if sql.strip().upper().startswith(statement):
            fired.append({"sql": sql, "error": None, "done": False})
            try:
                action()
                fired[0]["done"] = True
            except Exception as exc:
                fired[0]["error"] = repr(exc)

    db._conn.set_trace_callback(trace)
    return fired


@pytest.mark.parametrize("mutation", ["purge", "ttl", "third_snapshot", "restore"])
def test_complete_fails_when_state_changes_between_real_windows(tmp_path, monkeypatch, mutation):
    """两窗之间实际 purge/到期/淘汰需失败；非空库 restore 需拒绝覆盖。"""
    path = tmp_path / f"window-race-{mutation}.db"
    holder = Database(path)
    contender = None
    try:
        diary = _seed_diary(holder)
        repo = _ready(holder)
        # 251 个身份 → 视图至少两个真实窗口（每窗口每来源最多 200 原始候选）。
        _synthetic_diaries(holder, [f"synth-diary-{index:04d}" for index in range(250)])
        created = snapshots.create_snapshot(
            holder, epoch=repo.subject()["epoch"], reason="initial"
        )
        package = holder.full_backup()
        snapshot_id = created["snapshot_id"]
        _make_oldest(holder, snapshot_id)
        contender = Database(path)
        checked = []
        original = snapshots._assert_sparse_item_integrity

        def check_item(*args, **kwargs):
            original(*args, **kwargs)
            checked.append(args[1]["entity_id"])
            if len(checked) == 200:
                assert not holder._conn.in_transaction
                _compete_with_snapshot(contender, snapshot_id, mutation, diary["id"], package)

        # 真正完成第一窗 200 项后才让第二连接提交，异常直接传播，不交给 SQLite 吞掉。
        monkeypatch.setattr(snapshots, "_assert_sparse_item_integrity", check_item)
        _complete_after_competitor(holder, snapshot_id, mutation)
        assert len(checked) >= 200

    finally:
        if contender is not None:
            contender.close()
        holder.close()


@pytest.mark.parametrize("mutation", ["purge", "ttl", "third_snapshot", "restore"])
def test_complete_cas_rechecks_state_changed_after_integrity_pass(tmp_path, mutation):
    """CAS 前真实失效不得固定 H2；非空库 restore 被拒绝后旧快照可完成。"""
    path = tmp_path / f"cas-race-{mutation}.db"
    holder = Database(path)
    contender = None
    try:
        diary = _seed_diary(holder)
        repo = _ready(holder)
        created = snapshots.create_snapshot(
            holder, epoch=repo.subject()["epoch"], reason="initial"
        )
        snapshot_id = created["snapshot_id"]
        package = holder.full_backup()
        _make_oldest(holder, snapshot_id)
        contender = Database(path)

        def action():
            _compete_with_snapshot(contender, snapshot_id, mutation, diary["id"], package)

        fired = _trace_until(holder, "SAVEPOINT BUSINESS_0", action)
        try:
            _complete_after_competitor(holder, snapshot_id, mutation)
        finally:
            holder._conn.set_trace_callback(None)
            assert fired and fired[0]["done"] and fired[0]["error"] is None, fired

    finally:
        if contender is not None:
            contender.close()
        holder.close()


def test_chinese_and_escaped_bytes_truncate_pages_without_loss(tmp_path):
    """页预算按真实 canonical UTF-8 字节：中文多字节 + 转义序列都不许少算。"""
    db = Database(tmp_path / "expect-cjk-bytes.db")
    try:
        repo = _ready(db)
        body = ('中文"引号"\\反斜杠\\\n' * 1500)
        ids = [f"synth-cjk-{index:02d}" for index in range(20)]
        with db.transaction():
            for entity_id in ids:
                journal.record_change(
                    db,
                    entity_type="draft",
                    entity_id=entity_id,
                    lifecycle="active",
                    projection={
                        "entity_type": "draft",
                        "draft_version": 1,
                        "body": body,
                        "accepted_spans": [],
                    },
                )
        created = snapshots.create_snapshot(
            db, epoch=repo.subject()["epoch"], reason="initial"
        )
        pages = [created["page"]]
        while pages[-1]["next_cursor"]:
            pages.append(snapshots.read_page(
                db, snapshot_id=created["snapshot_id"],
                cursor=pages[-1]["next_cursor"],
            ))
        assert len(pages) >= 2, "20 份约 30 KiB 的转义中文投影必须触发字节截断"
        seen: list[str] = []
        for page in pages:
            assert len(page["items"]) <= 200
            assert page["page_bytes"] == len(
                canonical_json(page["items"]).encode("utf-8")
            )
            assert page["page_bytes"] <= 512 * 1024
            seen.extend(item["entity_id"] for item in page["items"])
        assert sorted(seen) == ids and len(seen) == len(set(seen))
        completed = snapshots.complete_snapshot(db, snapshot_id=created["snapshot_id"])
        assert completed["high_water"] == created["high_water"]
    finally:
        db.close()
