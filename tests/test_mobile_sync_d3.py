"""T14 剩余资源/D3 入口的合成回归（作者 code-only 轮，未执行）。

覆盖本轮实现的可独立验证接缝：

- 变化日志真实 UTF-8 字节账本由同事务触发器维护，插入/墓碑回填/删除/恢复
  后都与 ``SUM`` 精确一致；
- 单轮维护有明确扫描/淘汰上限，超限时仍保持“未收敛”，下一次继续；
- changes 窗口按 seq 流式整组分页，不 fetchall 整个窗口；
- 详情分块用捕获时写入的总长度/总 hash，按字节切片，不整篇编码/哈希；
- 最多 2 个**仍可读取**的快照（open+complete 都算），淘汰副本物理清理；
- 无引用的旧版本同步详情在日志淘汰后回收，仍被快照引用的版本保留；
- ``tools/benchmark_mobile_sync.py`` 的小档种子/快照/增量/详情/独立对账与
  三类自检反例（漏一条变化、半组、改正文后重签 hash）都能工作。

所有数据库都是 ``tmp_path`` 合成库；不读真实 data/pensieve.db、.env 或备份。
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

from server.db import Database
from server.sync import details, retention, service, snapshots
from server.sync.repository import SyncRepository


def _logical_bytes(db) -> int:
    return int(
        db._conn.execute(
            "SELECT COALESCE(SUM(LENGTH(CAST(COALESCE(projection_json,'') AS BLOB))"
            " + LENGTH(CAST(COALESCE(tombstone_json,'') AS BLOB))),0)"
            " FROM sync_changes"
        ).fetchone()[0]
    )


def _accounted_bytes(db) -> int:
    return int(
        db._conn.execute(
            "SELECT COALESCE(SUM(bytes),0) FROM sync_log_accounting"
        ).fetchone()[0]
    )


def test_log_accounting_matches_real_bytes_after_insert_update_delete(tmp_path):
    db = Database(tmp_path / "accounting.db")
    try:
        diary = db.insert_diary("2026-10-17", "账本合成正文。")
        assert _accounted_bytes(db) == _logical_bytes(db) > 0
        db.save_draft(diary["id"], "第一代草稿。")
        assert _accounted_bytes(db) == _logical_bytes(db)
        # 墓碑是插入后回填的：列级 UPDATE 触发器必须把差额记上。
        with db.transaction():
            from server.sync.journal import record_change

            record_change(
                db,
                entity_type="diary",
                entity_id=diary["id"],
                lifecycle="deleted",
                operation="delete",
            )
        assert _accounted_bytes(db) == _logical_bytes(db)
        # 整组淘汰后账本仍精确（含触发器删除路径）。
        retention.sweep(db, max_bytes=1)
        assert _accounted_bytes(db) == _logical_bytes(db) == 0
    finally:
        db.close()


def test_log_accounting_rebuilds_from_restore(tmp_path):
    source = Database(tmp_path / "accounting-source.db")
    try:
        diary = source.insert_diary("2026-10-17", "恢复账本合成正文。")
        source.save_draft(diary["id"], "恢复前草稿。")
        backup = source.full_backup()
        expected = _logical_bytes(source)
    finally:
        source.close()
    target = Database(tmp_path / "accounting-target.db")
    try:
        target.restore_backup(backup)
        # runtime 派生表在恢复前清空，由 sync_changes 插入触发器重建。
        assert _accounted_bytes(target) == expected == _logical_bytes(target)
    finally:
        target.close()


def test_maintenance_round_is_bounded_and_stays_due(tmp_path, monkeypatch):
    db = Database(tmp_path / "bounded.db")
    try:
        diary = db.insert_diary("2026-10-17", "有界维护合成正文。")
        repo = SyncRepository(db)
        repo.ensure_read_model()
        for index in range(8):
            db.save_draft(diary["id"], f"第 {index + 1} 代草稿。")
        before = _logical_bytes(db)
        assert before > 0

        # 单轮只允许扫描 2 行：必须仍有未淘汰日志，且准入门槛保持为真。
        monkeypatch.setattr(retention, "CHANGES_RETENTION_BYTES", 1)
        monkeypatch.setattr(retention, "_MAX_SCAN_ROWS", 2)
        first = retention.sweep(db, max_bytes=1)
        assert first["changes"] > 0
        assert first["more_work"] == 1
        assert _logical_bytes(db) > 0
        assert retention.maintenance_due(db) is True

        # 放开预算后收敛到上限内；``published_seq`` 不下降。
        monkeypatch.setattr(retention, "_MAX_SCAN_ROWS", 20_000)
        published = int(
            db._conn.execute(
                "SELECT published_seq FROM sync_metadata WHERE id=1"
            ).fetchone()[0]
        )
        second = retention.sweep(db, max_bytes=1)
        assert first["groups"] + second["groups"] >= 1
        assert retention.changes_bytes(db._conn, "pensieve") == 0
        assert int(
            db._conn.execute(
                "SELECT published_seq FROM sync_metadata WHERE id=1"
            ).fetchone()[0]
        ) >= published
    finally:
        db.close()


class _CountingRows:
    """迭代器包装：记录实际被消费的行数，并让 fetchall 直接失败。"""

    def __init__(self, rows):
        self._rows = rows
        self.consumed = 0

    def __iter__(self):
        for row in self._rows:
            self.consumed += 1
            yield row

    def fetchall(self):  # pragma: no cover - 只用于断言不会被调用
        raise AssertionError("changes 窗口不允许 fetchall 整个窗口")


def test_changes_window_streams_groups_and_stops_at_page(tmp_path, monkeypatch):
    db = Database(tmp_path / "stream.db")
    try:
        diary = db.insert_diary("2026-10-17", "流式窗口合成正文。")
        repo = SyncRepository(db)
        repo.ensure_read_model()
        created = snapshots.create_snapshot(
            db, epoch=repo.subject()["epoch"], reason="initial"
        )
        # 30 个独立事务组（每组一条变化）。
        for index in range(30):
            db.save_draft(diary["id"], f"流式第 {index + 1} 代草稿。")
        completed = snapshots.complete_snapshot(
            db, snapshot_id=created["snapshot_id"]
        )
        real_window = service._window_rows
        counters = []

        def counting(conn, *, after, upper):
            rows = list(real_window(conn, after=after, upper=upper))
            wrapper = _CountingRows(rows)
            counters.append(wrapper)
            return wrapper

        monkeypatch.setattr(service, "_window_rows", counting)
        page = service.read_changes(db, cursor=completed["catch_up_cursor"], limit=3)
        assert counters and counters[-1].consumed <= len(page["changes"]) + 4
        assert page["has_more"] is True
        # 页里的组必须完整（group_size == 实际行数）。
        groups: dict[str, list[dict]] = {}
        for change in page["changes"]:
            groups.setdefault(change["group_id"], []).append(change)
        for changes in groups.values():
            assert len(changes) == changes[0]["group_size"]
    finally:
        db.close()


def test_detail_chunk_uses_recorded_totals_and_byte_slices(tmp_path):
    db = Database(tmp_path / "detail.db")
    try:
        body = ("长正文片段。" * 40_000)[:300_000]
        diary = db.insert_diary("2026-10-17", body)
        db.save_draft(diary["id"], body)
        registry = db._conn.execute(
            "SELECT entity_version FROM sync_entity_registry"
            " WHERE entity_type='draft' AND entity_id=?",
            (diary["id"],),
        ).fetchone()
        ref = details.make_detail_ref("draft", diary["id"], int(registry["entity_version"]))
        first = service.read_detail(db, ref=ref, chunk=0)
        assert first["page_count"] >= 2 and first["total_bytes"] > 256 * 1024
        collected = bytearray()
        for index in range(first["page_count"]):
            page = service.read_detail(db, ref=ref, chunk=index)
            assert page["total_hash"] == first["total_hash"]
            assert page["offset"] == len(collected)
            collected.extend(base64.b64decode(page["data_b64"], validate=True))
        assert len(collected) == first["total_bytes"]
        assert hashlib.sha256(collected).hexdigest() == first["total_hash"]
        # 记录的字节数与真实内容不一致时必须失败，不能发一段无法校验的正文。
        db._conn.execute(
            "UPDATE sync_entity_details SET detail_bytes=detail_bytes+1"
            " WHERE entity_type='draft' AND entity_id=? AND entity_version=?",
            (diary["id"], int(registry["entity_version"])),
        )
        db._commit()
        with pytest.raises(details.DetailUnavailable):
            service.read_detail(db, ref=ref, chunk=0)
    finally:
        db.close()


def test_snapshot_cap_counts_completed_copies_and_physically_expires(tmp_path):
    db = Database(tmp_path / "cap.db")
    try:
        diary = db.insert_diary("2026-10-17", "快照上限合成正文。")
        repo = SyncRepository(db)
        repo.ensure_read_model()
        epoch = repo.subject()["epoch"]
        first = snapshots.create_snapshot(db, epoch=epoch, reason="initial")
        snapshots.complete_snapshot(db, snapshot_id=first["snapshot_id"])
        second = snapshots.create_snapshot(db, epoch=epoch, reason="initial")
        snapshots.complete_snapshot(db, snapshot_id=second["snapshot_id"])
        third = snapshots.create_snapshot(db, epoch=epoch, reason="initial")
        readable = db._conn.execute(
            "SELECT snapshot_id FROM sync_snapshots WHERE status IN ('open','complete')"
        ).fetchall()
        assert len(readable) == 2
        assert third["snapshot_id"] in {row["snapshot_id"] for row in readable}
        # 被淘汰副本的父登记必须物理删除（稀疏快照不复制物化子行，其写前
        # 副本也必须在成功返回前清零）；其余一个 complete + 新快照继续保留。
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshots WHERE snapshot_id=?",
            (first["snapshot_id"],),
        ).fetchone()[0] == 0
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_preimages WHERE snapshot_id=?",
            (first["snapshot_id"],),
        ).fetchone()[0] == 0
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshots WHERE snapshot_id=?",
            (second["snapshot_id"],),
        ).fetchone()[0] == 1
        assert db._conn.execute(
            "SELECT page_count FROM sync_snapshots WHERE snapshot_id=?",
            (second["snapshot_id"],),
        ).fetchone()[0] > 0
        assert snapshots.read_page(db, snapshot_id=second["snapshot_id"], cursor=None)["items"]
        _ = diary
    finally:
        db.close()


def test_unreferenced_detail_versions_are_reclaimed_only_after_references_go(tmp_path):
    db = Database(tmp_path / "reclaim.db")
    try:
        diary = db.insert_diary("2026-10-17", "回收合成正文。")
        repo = SyncRepository(db)
        repo.ensure_read_model()
        epoch = repo.subject()["epoch"]
        db.save_draft(diary["id"], "第一代草稿。")
        created = snapshots.create_snapshot(db, epoch=epoch, reason="initial")
        db.save_draft(diary["id"], "第二代草稿。")

        def draft_versions():
            return {
                int(row["entity_version"])
                for row in db._conn.execute(
                    "SELECT entity_version FROM sync_entity_details"
                    " WHERE entity_type='draft' AND entity_id=?",
                    (diary["id"],),
                )
            }

        # 第二代草稿时：第一代仍被窗口内变化与快照引用。
        assert len(draft_versions()) >= 2
        # 快照与新变化都存在时不能被删。
        retention.sweep(db, keep_days=90)
        assert len(draft_versions()) >= 2
        # 失效快照 + 淘汰整段变化日志后，旧版本不再有有效引用 → 回收。
        db._conn.execute(
            "UPDATE sync_snapshots SET expires_at='2000-01-01T00:00:00+00:00'"
            " WHERE snapshot_id=?",
            (created["snapshot_id"],),
        )
        db._conn.commit()
        retention.sweep(db, max_bytes=1)
        current = db._conn.execute(
            "SELECT entity_version FROM sync_projection"
            " WHERE entity_type='draft' AND entity_id=?",
            (diary["id"],),
        ).fetchone()
        assert draft_versions() == {int(current["entity_version"])}
    finally:
        db.close()


@pytest.fixture()
def small_fixtures(tmp_path):
    """最小合成 D3 形状输入：2 篇日记、3 个案例（其中一个跨行/跨段）。"""
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    diaries = [
        {
            "id": "D3-diary-00000",
            "date": "1996-01-01",
            "body": "第一行正文。\n第二行正文，含 emoji 😀 与合并字符 e\u0301。",
            "code_points": 0,
            "utf16_units": 0,
            "sha256": "",
            "synthetic": True,
        },
        {
            "id": "D3-diary-00001",
            "date": "1996-01-02",
            "body": "仅有的一行较长正文，用于同一片段内的证据。",
            "code_points": 0,
            "utf16_units": 0,
            "sha256": "",
            "synthetic": True,
        },
    ]
    cases = []
    for index, (diary_index, start, end) in enumerate(
        [(0, 0, 5), (0, 2, 20), (1, 0, 8)]
    ):
        body = diaries[diary_index]["body"]
        quote = body[start:end]
        cases.append(
            {
                "id": f"D3-case-{index:06d}",
                "diary_id": diaries[diary_index]["id"],
                "kind": "fact",
                "start_cp": start,
                "end_cp": end,
                "utf16_start": 0,
                "utf16_end": 0,
                "quote_code_points": end - start,
                "quote_utf16_units": 0,
                "quote_sha256": hashlib.sha256(quote.encode("utf-8")).hexdigest(),
                "edges": [],
                "synthetic": True,
            }
        )
    for diary in diaries:
        diary["code_points"] = len(diary["body"])
        diary["utf16_units"] = len(diary["body"].encode("utf-16-le")) // 2
        diary["sha256"] = hashlib.sha256(diary["body"].encode("utf-8")).hexdigest()
    (fixtures / "diaries.jsonl").write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in diaries) + "\n",
        encoding="utf-8",
    )
    (fixtures / "cases.jsonl").write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in cases) + "\n",
        encoding="utf-8",
    )
    return fixtures


def test_d3_tool_seeds_real_rows_and_reconciles_with_self_check(tmp_path, small_fixtures):
    # 直接在仓库内导入真实工具模块。
    tool_path = Path(__file__).resolve().parents[1] / "tools" / "benchmark_mobile_sync.py"
    spec = importlib.util.spec_from_file_location("benchmark_mobile_sync", tool_path)
    tool = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(tool)

    db_path = tmp_path / "d3.db"
    manifest = tmp_path / "manifest.json"
    summary = tool.seed_d3(
        fixtures=small_fixtures,
        db_path=db_path,
        manifest_path=manifest,
        quiet=True,
    )
    assert summary["diaries"] == 2
    assert summary["cases"] == 3
    assert summary["split_evidence_cases"] >= 1
    assert manifest.exists()
    assert (tmp_path / "manifest.mappings.jsonl").exists()

    report = tool.run_d3(
        db_path=db_path,
        run_dir=tmp_path / "run",
        writer_ops=0,
        ready_rounds=1,
        self_check=True,
    )
    assert report["rounds"]
    reconcile = report["rounds"][0]["reconcile"]
    assert reconcile["entities"] >= summary["diaries"] + summary["cases"]
    assert reconcile["total_sha256"]
    assert report["self_check"]["ok"] is True
    assert report["self_check"]["missing_change_detected"] is True
    assert report["self_check"]["resigned_body_detected"] is True
