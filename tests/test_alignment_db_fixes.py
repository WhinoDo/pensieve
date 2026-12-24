"""数据库与同步层对齐修复回归测试（V10 / V11 / V12 / V13 / V14 / V16 / V25 / V26 / V27 / V29）。

全部测试使用隔离的 tmp_path 临时 SQLite 库，不触碰 data/ 或 local/pensieve.db。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from server import capture, inbox
from server.db import Database
from server.lite_sync import _load_store_doc_map, sync_lite_stores_to_db
from server.lite_sync_conflicts import (
    LiteConflictError,
    list_lite_sync_conflicts,
    resolve_lite_sync_conflict,
    upsert_open_conflict_in_tx,
)
from server.memory.adapter import SQLiteMemoryAdapter
from server.personal import content_hash as personal_content_hash
from server.personal import now_iso
from server.sync import details as sync_details
from server.sync.repository import SyncRepository
from server.sync.schema import ENTITY_LIFECYCLES, LIFECYCLES
from server.thinking_graph import (
    create_checkpoint,
    create_thinking_board,
    get_thinking_board,
)


def _create_lite_store_with_board(
    path: Path,
    *,
    board_id: str,
    title: str,
    body: str,
    store_id: str = "ls-v12-store",
    doc_id: str | None = None,
    doc_title: str = "离线参考文献",
    doc_content: str = "这是一份用于离线同步映射测试的参考文献正文。",
) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE store_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE boards (
                board_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                body TEXT NOT NULL DEFAULT '',
                mood TEXT,
                energy TEXT,
                graph_json TEXT NOT NULL DEFAULT '{"nodes":[],"edges":[]}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                content_version INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE checkpoints (
                ckpt_id TEXT PRIMARY KEY,
                board_id TEXT NOT NULL,
                body_snapshot TEXT NOT NULL DEFAULT '',
                graph_json TEXT NOT NULL,
                metrics_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                save_seq INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE references_staging (
                ref_id TEXT PRIMARY KEY,
                doc_id TEXT NOT NULL,
                board_id TEXT NOT NULL,
                node_id TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'source_node',
                title TEXT NOT NULL,
                content TEXT NOT NULL DEFAULT '',
                filename TEXT,
                content_base64 TEXT,
                kb_mode TEXT NOT NULL DEFAULT 'sidecar',
                source_path TEXT,
                anchor_quote TEXT,
                anchor_start INTEGER,
                anchor_end INTEGER,
                created_at TEXT NOT NULL
            );
            """
        )
        ts = now_iso()
        nodes: list[dict[str, Any]] = [
            {
                "id": "n1",
                "kind": "fact",
                "label": "离线节点",
                "origin": "body",
                "stage": "committed",
                **({"ref_doc_ids": [doc_id]} if doc_id else {}),
            }
        ]
        graph_str = json.dumps({"nodes": nodes, "edges": []}, ensure_ascii=False)
        conn.execute("INSERT INTO store_meta(key, value) VALUES ('store_id', ?)", (store_id,))
        conn.execute(
            "INSERT INTO boards(board_id, title, body, mood, energy, graph_json, created_at, updated_at, content_version)"
            " VALUES (?,?,?,?,?,?,?,?,1)",
            (board_id, title, body, None, None, graph_str, ts, ts),
        )
        conn.execute(
            "INSERT INTO checkpoints(ckpt_id, board_id, body_snapshot, graph_json, metrics_json, created_at, save_seq)"
            " VALUES (?,?,?,?,?,?,1)",
            (
                f"ckpt-lite-{board_id}",
                board_id,
                body,
                graph_str,
                "{}",
                ts,
            ),
        )
        if doc_id:
            conn.execute(
                "INSERT INTO references_staging(ref_id, doc_id, board_id, node_id, role, title, content, kb_mode, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (f"ref-{doc_id}", doc_id, board_id, "n1", "source_node", doc_title, doc_content, "sidecar", ts),
            )
        conn.commit()
    finally:
        conn.close()


# ── V10: \0 清洗与 mood/energy 长度校验（保障 full_backup -> restore_backup） ──────


def test_v10_resolve_conflict_merged_strips_null_bytes_and_validates_tags(tmp_path: Path) -> None:
    db = Database(tmp_path / "main.db")
    restored = Database(tmp_path / "restored.db")
    try:
        board = create_thinking_board(db, title="初始标题", body="初始正文")
        bid = board["board_id"]
        ckpt = create_checkpoint(
            db,
            diary_id=bid,
            parent_ckpt_id=None,
            diary_body_snapshot="初始正文",
            graph={"nodes": [{"id": "n1", "kind": "fact", "label": "桌面节点"}], "edges": []},
        )
        ts = now_iso()
        with db.transaction():
            cid, _ = upsert_open_conflict_in_tx(
                db._conn,
                store_key="meta:ls-test",
                source_board_id=bid,
                target_board_id=bid,
                reason="both_modified",
                source_title="副库标题",
                source_body="副库正文",
                source_mood=None,
                source_energy=None,
                source_version=2,
                source_digest="src-d",
                source_graph_digest="v2:src-g",
                source_ckpt_id=ckpt["ckpt_id"],
                desktop_ckpt_id=ckpt["ckpt_id"],
                desktop_digest="desk-d",
                desktop_graph_digest="v2:desk-g",
                details={},
                ts=ts,
            )

        conflict = list_lite_sync_conflicts(db, status="open", board_id=bid)[0]

        # 超长 mood / energy / title 必须被拦截，不得落库破坏备份恢复
        with pytest.raises(LiteConflictError, match="40"):
            resolve_lite_sync_conflict(
                db,
                cid,
                resolution="merged",
                expected_conflict_revision=conflict["conflict_revision"],
                expected_desktop_state_token=conflict["desktop_state_token"],
                title="正常标题",
                body="正常正文",
                mood="心" * 41,
            )

        with pytest.raises(LiteConflictError, match="40"):
            resolve_lite_sync_conflict(
                db,
                cid,
                resolution="merged",
                expected_conflict_revision=conflict["conflict_revision"],
                expected_desktop_state_token=conflict["desktop_state_token"],
                title="正常标题",
                body="正常正文",
                energy="精" * 41,
            )

        with pytest.raises(LiteConflictError, match="120"):
            resolve_lite_sync_conflict(
                db,
                cid,
                resolution="merged",
                expected_conflict_revision=conflict["conflict_revision"],
                expected_desktop_state_token=conflict["desktop_state_token"],
                title="标" * 121,
                body="正常正文",
            )

        # 含 \0 字节的字段必须清洗后落库，且 full_backup -> restore_backup 全量通过
        result = resolve_lite_sync_conflict(
            db,
            cid,
            resolution="merged",
            expected_conflict_revision=conflict["conflict_revision"],
            expected_desktop_state_token=conflict["desktop_state_token"],
            title="合并\0标题",
            body="合并\0正文\n第二行",
            mood="平静\0专注",
            energy="充沛\0",
        )
        assert result["conflict"]["status"] == "resolved"

        updated = get_thinking_board(db, bid)
        assert updated is not None
        assert updated["title"] == "合并标题"
        assert updated["body"] == "合并正文\n第二行"
        assert updated["mood"] == "平静专注"
        assert updated["energy"] == "充沛"
        assert "\0" not in updated["title"]
        assert "\0" not in updated["body"]

        backup = db.full_backup()
        restored.restore_backup(backup)
        restored_board = get_thinking_board(restored, bid)
        assert restored_board is not None
        assert restored_board["title"] == "合并标题"
        assert restored_board["mood"] == "平静专注"
        assert restored_board["energy"] == "充沛"
    finally:
        db.close()
        restored.close()


def test_v10_save_diary_state_strips_null_bytes_and_survives_backup_restore(tmp_path: Path) -> None:
    db = Database(tmp_path / "diary_state.db")
    restored = Database(tmp_path / "diary_state_restored.db")
    try:
        diary = db.insert_diary("2026-10-01", "今天继续推进工程整理。")
        saved = db.save_diary_state(
            diary["id"],
            mood="平静\0笃定",
            energy="高\0能" + "x" * 60,
        )
        assert saved["mood"] == "平静笃定"
        assert "\0" not in saved["mood"]
        assert saved["energy"] is not None
        assert "\0" not in saved["energy"]
        assert len(saved["energy"]) == 40

        backup = db.full_backup()
        restored.restore_backup(backup)
        restored_state = restored.get_diary_state(diary["id"])
        assert restored_state["mood"] == "平静笃定"
        assert restored_state["energy"] == saved["energy"]

        # 纯 \0 输入应归一化为 None 并清理空状态行
        cleared = db.save_diary_state(diary["id"], mood="\0\0", energy="  \0 ")
        assert cleared["mood"] is None and cleared["energy"] is None
        row = db._conn.execute(
            "SELECT 1 FROM diary_states WHERE diary_id=?", (diary["id"],)
        ).fetchone()
        assert row is None
    finally:
        db.close()
        restored.close()


# ── V11: personal_item.export_eligible 双路径漂移修复 ────────────────────────────


def test_v11_export_eligible_stays_consistent_across_status_transition_and_bootstrap(tmp_path: Path) -> None:
    db = Database(tmp_path / "export_eligible.db")
    try:
        diary = db.insert_diary("2026-10-02", "今天做了架构取舍，原因是减少耦合。")
        rev = db.create_revision(diary["id"], diary["content"], template_version="freeform")

        # 1) inferred_reason 场景：status=approved 但 export_eligible=False
        inferred_id = "item-inferred@v1"
        db.upsert_dataset_item(
            {
                "id": inferred_id,
                "logical_id": "item-inferred",
                "item_version": 1,
                "kind": "fact",
                "statement_type": "inferred_reason",
                "payload": {"statement": "可能是为了减少耦合"},
                "display_text": "可能是为了减少耦合",
                "status": "approved",
                "source": {"diary_id": diary["id"], "revision_id": rev["id"]},
                "export_eligible": False,
                "memory_eligible": False,
            }
        )

        # 2) 无本地来源且未声明 export_eligible 的历史条目
        nosrc_id = "item-nosrc@v1"
        db.upsert_dataset_item(
            {
                "id": nosrc_id,
                "logical_id": "item-nosrc",
                "item_version": 1,
                "kind": "fact",
                "payload": {"statement": "无来源导入条目"},
                "display_text": "无来源导入条目",
                "status": "approved",
                "source": {},
            }
        )

        # 3) 正常可导出条目
        ok_id = "item-ok@v1"
        db.upsert_dataset_item(
            {
                "id": ok_id,
                "logical_id": "item-ok",
                "item_version": 1,
                "kind": "fact",
                "statement_type": "explicit_statement",
                "payload": {"statement": "完成了架构取舍"},
                "display_text": "完成了架构取舍",
                "status": "approved",
                "source": {"diary_id": diary["id"], "revision_id": rev["id"]},
                "export_eligible": True,
                "memory_eligible": True,
            }
        )

        # 路径 A：revoked -> approved 状态流转，不得把 inferred_reason 翻转为 True
        assert db.set_item_status(inferred_id, "revoked") is True
        assert db.set_item_status(inferred_id, "approved") is True

        # 直接以 hint={} 调用 capture_current 也必须尊重 lineage.export_eligible=False
        captured_detail, _ = sync_details.capture_current(
            db._conn,
            owner_id="pensieve",
            entity_type="personal_item",
            entity_id=inferred_id,
            entity_version=3,
            lifecycle="active",
            hint={},
        )
        assert captured_detail is not None
        assert captured_detail["export_eligible"] is False

        # 校验最新 sync_projection 与 sync_entity_details
        def _latest_sync_flags(eid: str) -> tuple[bool, bool]:
            proj_row = db._conn.execute(
                "SELECT projection_json FROM sync_projection"
                " WHERE owner_id='pensieve' AND entity_type='personal_item' AND entity_id=?",
                (eid,),
            ).fetchone()
            assert proj_row is not None
            proj = json.loads(proj_row["projection_json"])
            det_row = db._conn.execute(
                "SELECT detail_json FROM sync_entity_details"
                " WHERE owner_id='pensieve' AND entity_type='personal_item' AND entity_id=?"
                " ORDER BY entity_version DESC LIMIT 1",
                (eid,),
            ).fetchone()
            assert det_row is not None
            det = json.loads(det_row["detail_json"])
            return bool(proj["export_eligible"]), bool(det["export_eligible"])

        assert _latest_sync_flags(inferred_id) == (False, False)
        assert _latest_sync_flags(nosrc_id) == (False, False)
        assert _latest_sync_flags(ok_id) == (True, True)

        # 路径 B：重置读模型并冷启动 bootstrap，校验三类条目都不发生漂移
        with db.transaction():
            db._conn.execute("DELETE FROM sync_projection WHERE entity_type='personal_item'")
            db._conn.execute("DELETE FROM sync_entity_details WHERE entity_type='personal_item'")
            db._conn.execute("DELETE FROM sync_entity_registry WHERE entity_type='personal_item'")
            db._conn.execute("UPDATE sync_metadata SET read_model_version=0 WHERE id=1")

        SyncRepository(db)._ensure_private_read_model()

        assert _latest_sync_flags(inferred_id) == (False, False)
        assert _latest_sync_flags(nosrc_id) == (False, False)
        assert _latest_sync_flags(ok_id) == (True, True)
    finally:
        db.close()


# ── V12: inbox.undo_batch 清理 lite_sync_doc_map + _load_store_doc_map 过滤存活 ──


def test_v12_undo_batch_cleans_doc_map_and_load_store_doc_map_filters_inactive_docs(tmp_path: Path) -> None:
    db = Database(tmp_path / "v12_main.db")
    lite_path = tmp_path / "plugin-boards.db"
    state_path = tmp_path / "lite-state.json"
    try:
        _create_lite_store_with_board(
            lite_path,
            board_id="board-v12-1",
            title="离线引用画板",
            body="正文内容",
            doc_id="lite-doc-1",
        )
        summary = sync_lite_stores_to_db(db, store_paths=[lite_path], state_path=state_path)
        assert summary["errors"] == []

        row = db._conn.execute(
            "SELECT store_key, lite_doc_id, target_doc_id FROM lite_sync_doc_map WHERE lite_doc_id='lite-doc-1'"
        ).fetchone()
        assert row is not None
        store_key = str(row["store_key"])
        target_doc_id = str(row["target_doc_id"])

        doc_row = db._conn.execute(
            "SELECT batch_id FROM inbox_documents WHERE id=?", (target_doc_id,)
        ).fetchone()
        assert doc_row is not None
        batch_id = str(doc_row["batch_id"])

        # 撤销前 _load_store_doc_map 能正常解析活跃文档
        active_map, _ = _load_store_doc_map(
            db,
            store_key=store_key,
            use_sql_ledger=True,
            store_scoped_json_map={},
            legacy_global_json_map={},
            owned_lite_doc_ids={"lite-doc-1"},
        )
        assert active_map == {"lite-doc-1": target_doc_id}

        # 撤销批次后：inbox_documents 删除且 lite_sync_doc_map 对应映射同步清理
        undo_res = inbox.undo_batch(db, batch_id)
        assert undo_res["removed"] == 1
        assert (
            db._conn.execute(
                "SELECT 1 FROM lite_sync_doc_map WHERE target_doc_id=?", (target_doc_id,)
            ).fetchone()
            is None
        )

        # 即使手工遗留悬空 lite_sync_doc_map 或 JSON 进度映射，_load_store_doc_map 也必须过滤掉
        with db.transaction():
            db._conn.execute(
                "INSERT INTO lite_sync_doc_map(store_key, lite_doc_id, target_doc_id, updated_at)"
                " VALUES (?,?,?,?)",
                (store_key, "lite-doc-stale", target_doc_id, now_iso()),
            )
        filtered_map, backfill = _load_store_doc_map(
            db,
            store_key=store_key,
            use_sql_ledger=True,
            store_scoped_json_map={"lite-doc-json-stale": target_doc_id},
            legacy_global_json_map={"lite-doc-legacy-stale": target_doc_id},
            owned_lite_doc_ids={"lite-doc-legacy-stale"},
        )
        assert filtered_map == {}
        assert backfill == {}

        # 若 import_batches.undone_at 非空但 inbox_documents 残留，同样过滤掉
        ingested = inbox.find_or_ingest_document(
            db,
            title="残留批次文档",
            content="测试 undone_at 非空时过滤的文档正文内容。",
            source_kind="paste",
        )
        residual_doc = ingested["doc_id"]
        residual_batch = ingested["batch_id"]
        with db.transaction():
            db._conn.execute(
                "INSERT INTO lite_sync_doc_map(store_key, lite_doc_id, target_doc_id, updated_at)"
                " VALUES (?,?,?,?)",
                (store_key, "lite-doc-undone", residual_doc, now_iso()),
            )
            db._conn.execute(
                "UPDATE import_batches SET undone_at=? WHERE id=?",
                (now_iso(), residual_batch),
            )
        undone_filtered, _ = _load_store_doc_map(
            db,
            store_key=store_key,
            use_sql_ledger=True,
            store_scoped_json_map={"lite-doc-undone-json": residual_doc},
            legacy_global_json_map={},
            owned_lite_doc_ids=set(),
        )
        assert undone_filtered == {}
    finally:
        db.close()


# ── V13: capture.reconcile 递归补冻非相邻前驱版本号 ──────────────────────────────


def test_v13_reconcile_non_adjacent_previous_revision_preserves_lineage(tmp_path: Path) -> None:
    db = Database(tmp_path / "v13_reconcile.db")
    try:
        diary = db.insert_diary("2026-10-03", "首行原句")
        r1 = db.create_revision(diary["id"], "首行原句", template_version="freeform")
        r2 = db.create_revision(diary["id"], "首行原句\n二版追加", template_version="freeform")
        r3 = db.create_revision(diary["id"], "完全改写三版", template_version="freeform")
        r4 = db.create_revision(diary["id"], "首行原句\n二版追加\n四版延续", template_version="freeform")

        # 模拟历史未冻结 revision_segments 的四版修订
        with db.transaction():
            db._conn.execute("DELETE FROM revision_segments")
            db._conn.execute("DELETE FROM source_segments")

        # 非相邻调用：reconcile(r4, previous_id=r2) 应向 r2 的前驱 r1 递归（而非 r3）
        capture.reconcile(db, r4["id"], previous_id=r2["id"])

        def _seg_ids(rev_id: str) -> dict[int, str]:
            rows = db._conn.execute(
                "SELECT range_start, segment_id FROM revision_segments WHERE revision_id=?",
                (rev_id,),
            ).fetchall()
            return {int(r["range_start"]): str(r["segment_id"]) for r in rows}

        s1 = _seg_ids(r1["id"])
        s2 = _seg_ids(r2["id"])
        s3 = _seg_ids(r3["id"])
        s4 = _seg_ids(r4["id"])

        assert s1, "r1 应作为 r2 的真正前驱被补冻"
        assert s3 == {}, "r3 不是 r2 的前驱，绝不应被误拉入递归链"
        # "首行原句" 从 r1 -> r2 -> r4 保持稳定 segment_id
        assert s1[0] == s2[0] == s4[0]
        # "二版追加" 从 r2 -> r4 保持稳定 segment_id
        assert s2[5] == s4[5]

        # 再验证边界：reconcile(r3, previous_id=r1) 时 r1.revision_no=1 的前驱为 None，绝不误查 r2
        with db.transaction():
            db._conn.execute("DELETE FROM revision_segments")
            db._conn.execute("DELETE FROM source_segments")
        capture.reconcile(db, r3["id"], previous_id=r1["id"])
        assert _seg_ids(r1["id"])
        assert _seg_ids(r2["id"]) == {}
        assert _seg_ids(r3["id"])
    finally:
        db.close()


# ── V14: content_hash 算法对齐 personal.content_hash + supersede_item 单事务 ─────


def test_v14_content_hash_alignment_and_atomic_supersede(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = Database(tmp_path / "v14_hash.db")
    try:
        diary = db.insert_diary("2026-10-04", "我更喜欢安静的书房。")
        rev = db.create_revision(diary["id"], diary["content"], template_version="freeform")

        payload_v1 = {"topic": "工作环境", "preferred": "安静的书房"}
        # upsert_dataset_item 缺 content_hash 时走 personal.content_hash（16 hex、UTF-8 紧凑 JSON）
        db.upsert_dataset_item(
            {
                "id": "pref-env@v1",
                "logical_id": "pref-env",
                "item_version": 1,
                "kind": "preference",
                "payload": payload_v1,
                "display_text": "偏好安静书房",
                "status": "approved",
                "source": {"diary_id": diary["id"], "revision_id": rev["id"]},
                "export_eligible": True,
            }
        )
        stored_v1 = db.get_dataset_item("pref-env@v1")
        assert stored_v1 is not None
        assert stored_v1["content_hash"] == personal_content_hash(payload_v1)
        assert len(stored_v1["content_hash"]) == 16

        # 原子性：若 supersede_item 第二步 upsert_dataset_item 失败，旧条目不得残留为 superseded
        original_upsert = db.upsert_dataset_item

        def _failing_upsert(item: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("simulated disk error")

        monkeypatch.setattr(db, "upsert_dataset_item", _failing_upsert)
        with pytest.raises(RuntimeError, match="simulated disk error"):
            db.supersede_item("pref-env@v1", {"topic": "工作环境", "preferred": "图书馆"})
        monkeypatch.setattr(db, "upsert_dataset_item", original_upsert)

        still_v1 = db.get_dataset_item("pref-env@v1")
        assert still_v1 is not None and still_v1["status"] == "approved"
        assert db.get_dataset_item("pref-env@v2") is None

        # 正常独立调用 supersede_item：content_hash 与 personal.content_hash 一致
        payload_v2 = {"topic": "工作环境", "preferred": "安静且采光好的书房"}
        created_v2 = db.supersede_item("pref-env@v1", payload_v2)
        assert created_v2 is not None
        expected_hash_v2 = personal_content_hash(payload_v2)
        assert created_v2["content_hash"] == expected_hash_v2
        assert len(expected_hash_v2) == 16

        fetched_v2 = db.get_dataset_item(created_v2["id"])
        assert fetched_v2 is not None
        assert fetched_v2["content_hash"] == expected_hash_v2
        assert db.get_dataset_item("pref-env@v1")["status"] == "superseded"

        # 嵌套外层事务回滚时，内部 supersede_item 同步整体回滚
        payload_v3 = {"topic": "工作环境", "preferred": "独立工作室"}
        with pytest.raises(RuntimeError, match="outer rollback"):
            with db.transaction():
                db.supersede_item(created_v2["id"], payload_v3)
                raise RuntimeError("outer rollback")
        assert db.get_dataset_item(created_v2["id"])["status"] == "approved"
        assert db.get_dataset_item("pref-env@v3") is None
    finally:
        db.close()


# ── V16: Database.get_revision 补齐 chars ───────────────────────────────────────


def test_v16_get_revision_includes_chars_matching_list_revisions(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from server.main import create_app

    db_path = tmp_path / "v16_rev.db"
    db = Database(db_path)
    try:
        raw = "中文测试🙂\n第二行ABC"
        diary = db.insert_diary("2026-10-05", raw)
        rev = db.create_revision(diary["id"], raw, template_version="freeform")
        listed = db.list_revisions(diary["id"])
        detail = db.get_revision(rev["id"])
        assert detail is not None
        assert detail["chars"] == len(raw)
        assert detail["chars"] == listed[0]["chars"]
    finally:
        db.close()

    app = create_app(db_path=db_path, auth_password="pw")
    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200
        resp = client.get(f"/api/diaries/{diary['id']}/revisions/{rev['id']}")
        assert resp.status_code == 200, resp.text
        assert resp.json()["revision"]["chars"] == len(raw)


# ── V25 / V26 / V27 / V29: 维护与边界对齐 ───────────────────────────────────────


def test_v25_get_dataset_item_filters_registry_by_owner_id(tmp_path: Path) -> None:
    db = Database(tmp_path / "v25_owner.db")
    try:
        item_id = "multi-owner-item@v1"
        db.upsert_dataset_item(
            {
                "id": item_id,
                "logical_id": "multi-owner-item",
                "item_version": 1,
                "owner_id": "alice",
                "kind": "fact",
                "payload": {"statement": "alice 的条目"},
                "status": "approved",
                "source": {},
                "export_eligible": False,
            }
        )
        ts = now_iso()
        with db.transaction():
            # 删除默认注册行，插入不同 owner 的高版本行，验证不得串读
            db._conn.execute(
                "DELETE FROM sync_entity_registry WHERE entity_type='personal_item' AND entity_id=?",
                (item_id,),
            )
            db._conn.execute(
                "INSERT INTO sync_entity_registry("
                " owner_id, entity_type, entity_id, entity_version, lifecycle,"
                " created_at, updated_at"
                ") VALUES ('bob', 'personal_item', ?, 99, 'active', ?, ?)",
                (item_id, ts, ts),
            )
        without_alice = db.get_dataset_item(item_id)
        assert without_alice is not None
        assert without_alice["entity_version"] == 0

        with db.transaction():
            db._conn.execute(
                "INSERT INTO sync_entity_registry("
                " owner_id, entity_type, entity_id, entity_version, lifecycle,"
                " created_at, updated_at"
                ") VALUES ('alice', 'personal_item', ?, 7, 'active', ?, ?)",
                (item_id, ts, ts),
            )
        with_alice = db.get_dataset_item(item_id)
        assert with_alice is not None
        assert with_alice["entity_version"] == 7
    finally:
        db.close()


def test_v26_lifecycles_equals_union_of_entity_lifecycles() -> None:
    assert "ready" in LIFECYCLES
    union_all = frozenset().union(*ENTITY_LIFECYCLES.values())
    assert LIFECYCLES == union_all


def test_v27_migrations_comment_reflects_database_base_tables_prerequisite(tmp_path: Path) -> None:
    migrations_src = (Path(__file__).resolve().parents[1] / "server" / "migrations.py").read_text(
        encoding="utf-8"
    )
    assert "db.SCHEMA_SQL" in migrations_src
    assert "支持在裸连接上独立执行" not in migrations_src
    db = Database(tmp_path / "v27_base.db")
    try:
        tables = {
            r[0]
            for r in db._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {"sessions", "records", "generation_runs", "diaries"} <= tables
    finally:
        db.close()


def test_v29_memory_adapter_recall_fallback_qualifies_m_created_at(tmp_path: Path) -> None:
    db = Database(tmp_path / "v29_memory.db")
    try:
        adapter = SQLiteMemoryAdapter(db)
        for idx, (created_m, created_d) in enumerate(
            [
                ("2026-10-01T10:00:00+00:00", "2026-10-05T10:00:00+00:00"),
                ("2026-10-04T10:00:00+00:00", "2026-10-02T10:00:00+00:00"),
            ],
            start=1,
        ):
            item_id = f"mem-item-{idx}"
            db.upsert_dataset_item(
                {
                    "id": item_id,
                    "logical_id": item_id,
                    "item_version": 1,
                    "kind": "fact",
                    "payload": {"statement": f"记录 {idx}"},
                    "display_text": f"记录 {idx}",
                    "status": "approved",
                    "valid_from": "2026-09-01T00:00:00+00:00",
                    "valid_to": "2026-12-31T00:00:00+00:00",
                    "source": {},
                    "memory_eligible": True,
                    "export_eligible": False,
                }
            )
            adapter.write(
                item_id=item_id,
                item_version=1,
                text=f"记录 {idx}",
                metadata={"owner_id": "pensieve", "kind": "fact"},
            )
            with db.transaction():
                db._conn.execute(
                    "UPDATE memory_index SET created_at=? WHERE item_id=?",
                    (created_m, item_id),
                )
                db._conn.execute(
                    "UPDATE dataset_items SET created_at=? WHERE id=?",
                    (created_d, item_id),
                )

        # 空查询 + valid_from/valid_to 触发 JOIN dataset_items d 且按 m.created_at DESC 排序
        recalled = adapter.recall(
            "",
            limit=10,
            filters={
                "owner_id": "pensieve",
                "kind": "fact",
                "valid_from": "2026-10-01T00:00:00+00:00",
                "valid_to": "2026-10-31T00:00:00+00:00",
            },
        )
        assert [r.item_id for r in recalled] == ["mem-item-2", "mem-item-1"]
    finally:
        db.close()
