"""后端架构评审（R01–R15）定向修复与不变量回归测试套件。"""

from __future__ import annotations

import ast
import asyncio
import copy
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from server import agent_runtime, backup as backup_module
from server.db import Database
from server.dataset_service import purge_diary
from server.events import EventBus
from server.extract_personal import extract_personal_handler
from server.jobs import JobWorker
from server.lite_sync import sync_lite_stores_to_db
from server.main import create_app
from server.mcp_registry import build_mcp_manifest
from server.memory.adapter import SQLiteMemoryAdapter, memory_sync_handler
from server.memory.index import CascadeIndexer, CascadeUnit, OptionalOnnxEmbedder
from server.memory.profile_kb import list_knowledge_documents, set_knowledge_document_mode
from server.pensieve import PensieveModule, ServiceContainer, attach_modules, build_app
from server.sync.journal import current_entity_version
from server.thinking_graph import (
    MockThinkingEngine,
    ThinkingEngineBundle,
    build_prefix_aligned_messages,
    create_checkpoint,
    create_thinking_board,
    delete_thinking_board,
    get_ancestor_chain,
    get_thinking_board,
    list_checkpoints,
    list_thinking_boards,
    pin_reference_to_checkpoint,
)

ROOT = Path(__file__).resolve().parent.parent


def _login_client(app: FastAPI, password: str = "pw") -> TestClient:
    client = TestClient(app)
    assert client.post("/api/login", json={"password": password}).status_code == 200
    return client


def _create_agent_token(client: TestClient, scopes: list[str] | None = None) -> str:
    res = client.post(
        "/api/agent-tokens",
        json={"label": "arch-test", "scopes": scopes or ["read", "write", "ai"]},
    )
    assert res.status_code == 201, res.text
    return str(res.json()["raw_token"])


# ── R01: 永久清除派生索引同事务清理、并发对账防护与失败回滚 ─────────────────


@pytest.mark.parametrize("content_only", [False, True])
@pytest.mark.parametrize("with_vectors", [False, True])
def test_r01_purge_diary_immediately_clears_cascade_tables_and_preserves_control(
    tmp_path: Path,
    content_only: bool,
    with_vectors: bool,
) -> None:
    db_path = tmp_path / f"r01-{content_only}-{with_vectors}.db"
    db = Database(db_path)
    try:
        secret = "R01_SECRET_PURGE_TOKEN_9911"
        control_marker = "R01_CONTROL_DIARY_SAFE_2200"

        d_target = db.insert_diary("2026-12-20", secret)
        r_target = db.create_revision(d_target["id"], secret, template_version="freeform/1")
        d_ctrl = db.insert_diary("2026-12-21", control_marker)
        db.create_revision(d_ctrl["id"], control_marker, template_version="freeform/1")

        # 附带一个关联条目与 memory_index，确保三类派生单元一并清理
        db.upsert_dataset_item(
            {
                "id": "item-r01-target",
                "logical_id": "logic-r01-target",
                "item_version": 1,
                "owner_id": "pensieve",
                "kind": "fact",
                "payload": {"statement": secret},
                "display_text": secret,
                "status": "approved",
                "memory_eligible": True,
                "source": {"diary_id": d_target["id"], "revision_id": r_target["id"]},
                "content_hash": hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16],
            }
        )
        adapter = SQLiteMemoryAdapter(db)
        adapter.write(
            item_id="item-r01-target",
            item_version=1,
            text=secret,
            metadata={"kind": "fact", "owner_id": "pensieve"},
        )

        CascadeIndexer.sync_diary_revisions(db)
        CascadeIndexer.sync_dataset_items(db)
        CascadeIndexer.sync_memory_index(db)

        if with_vectors:
            emb = OptionalOnnxEmbedder(
                embedder=lambda texts: [[1.0, 0.2, -0.3, 0.5] for _ in texts],
                model_id="r01-test-vec",
            )
            encoded = CascadeIndexer.ensure_vectors(
                db,
                embedder=emb,
                unit_kinds=("diary_chunk", "dataset_item", "memory_index"),
            )
            assert encoded >= 3

        assert db._conn.execute(
            "SELECT count(*) FROM memory_cascade_units WHERE body_text LIKE ?",
            (f"%{secret}%",),
        ).fetchone()[0] >= 3

        cur_ver = current_entity_version(db, "diary", d_target["id"])
        purge_diary(
            db,
            d_target["id"],
            expected_version=cur_ver,
            confirm=True,
            content_only=content_only,
        )

        # 提交后立即查三张派生表（不依赖任何新搜索触发对账）
        assert db._conn.execute(
            "SELECT count(*) FROM memory_cascade_units WHERE body_text LIKE ?",
            (f"%{secret}%",),
        ).fetchone()[0] == 0
        assert db._conn.execute(
            "SELECT count(*) FROM memory_cascade_fts WHERE body_tokens LIKE ?",
            (f"%{secret.lower()}%",),
        ).fetchone()[0] == 0
        assert db._conn.execute(
            "SELECT count(*) FROM memory_cascade_vectors WHERE unit_id NOT IN (SELECT unit_id FROM memory_cascade_units)"
        ).fetchone()[0] == 0
        # 对照日记保留完整
        assert db._conn.execute(
            "SELECT count(*) FROM memory_cascade_units WHERE body_text LIKE ?",
            (f"%{control_marker}%",),
        ).fetchone()[0] == 1
    finally:
        db.close()

    # 重启再查
    reopened = Database(db_path)
    try:
        assert reopened._conn.execute(
            "SELECT count(*) FROM memory_cascade_units WHERE body_text LIKE ?",
            (f"%{secret}%",),
        ).fetchone()[0] == 0
        assert reopened._conn.execute(
            "SELECT count(*) FROM memory_cascade_units WHERE body_text LIKE ?",
            (f"%{control_marker}%",),
        ).fetchone()[0] == 1
    finally:
        reopened.close()


def test_r01_concurrent_reconcile_cannot_resurrect_purged_diary_and_error_rolls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "r01-race.db")
    try:
        secret = "R01_RACE_SENSITIVE_TEXT_7744"
        diary = db.insert_diary("2026-12-20", secret)
        db.create_revision(diary["id"], secret, template_version="freeform/1")
        CascadeIndexer.sync_diary_revisions(db)

        # 1. 注入清理失败：主表、同步日志与派生表共同回滚
        def boom(*_a: Any, **_kw: Any) -> int:
            raise RuntimeError("injected cascade purge failure")

        monkeypatch.setattr(CascadeIndexer, "purge_diary_in_tx", staticmethod(boom))
        ver = current_entity_version(db, "diary", diary["id"])
        with pytest.raises(RuntimeError, match="injected cascade purge failure"):
            purge_diary(db, diary["id"], expected_version=ver, confirm=True, content_only=False)
        assert db.get_diary(diary["id"]) is not None
        assert db._conn.execute(
            "SELECT count(*) FROM memory_cascade_units WHERE body_text LIKE ?",
            (f"%{secret}%",),
        ).fetchone()[0] == 1
        monkeypatch.undo()

        # 2. 并发对账在读源之后暂停，清除提交后恢复，不得写回旧正文
        orig_reconcile = CascadeIndexer.reconcile_kind
        paused_before_write = threading.Event()
        resume_write = threading.Event()
        reconcile_errors: list[BaseException] = []

        def paused_reconcile(*args: Any, **kwargs: Any) -> dict[str, int]:
            paused_before_write.set()
            assert resume_write.wait(timeout=5.0)
            return orig_reconcile(*args, **kwargs)

        monkeypatch.setattr(CascadeIndexer, "reconcile_kind", staticmethod(paused_reconcile))

        def worker() -> None:
            try:
                CascadeIndexer.sync_diary_revisions(db)
            except BaseException as exc:  # noqa: BLE001
                reconcile_errors.append(exc)

        t = threading.Thread(target=worker)
        t.start()
        assert paused_before_write.wait(timeout=5.0)

        # 此时对账线程已读完旧正文，尚未进入 reconcile_kind；立即执行永久清除
        purge_diary(
            db,
            diary["id"],
            expected_version=current_entity_version(db, "diary", diary["id"]),
            confirm=True,
            content_only=True,
        )
        resume_write.set()
        t.join(timeout=5.0)
        assert not reconcile_errors

        # 恢复对账结束后，派生表仍不得出现已清除正文
        assert db._conn.execute(
            "SELECT count(*) FROM memory_cascade_units WHERE body_text LIKE ?",
            (f"%{secret}%",),
        ).fetchone()[0] == 0
        assert db._conn.execute(
            "SELECT count(*) FROM memory_cascade_fts WHERE body_tokens LIKE ?",
            (f"%{secret.lower()}%",),
        ).fetchone()[0] == 0
    finally:
        db.close()


# ── R02: extract 提取任务单次收尾、一次终态事件与租约保护 ──────────────────


def test_r02_default_app_extract_emits_single_terminal_event_and_covers_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.extract_personal as ep

    app = create_app(db_path=tmp_path / "r02.db", auth_password="pw")
    db = app.state.db
    worker: JobWorker = app.state.job_worker
    bus: EventBus = app.state.event_bus
    try:
        assert "extract" in worker.finalizing_handlers
        assert "extract" not in worker.preserve_identity_kinds
        assert "diary_extract" in worker.finalizing_handlers
        assert "diary_extract" in worker.preserve_identity_kinds

        finish_calls: list[tuple[str, str]] = []
        orig_finish = db.finish_job

        def tracked_finish(job_id: str, status: str, *args: Any, **kwargs: Any) -> Any:
            finish_calls.append((job_id, status))
            return orig_finish(job_id, status, *args, **kwargs)

        monkeypatch.setattr(db, "finish_job", tracked_finish)

        # 1. 零候选成功：一次 finish_job、一次 succeeded 事件
        d1 = db.insert_diary("2026-12-20", "今天散步。")
        r1 = db.create_revision(d1["id"], "今天散步。", template_version="freeform/1")
        j1 = db.create_job("extract", f"{r1['id']}:r02-zero", input_ref=r1["id"])
        monkeypatch.setattr(ep, "extract_personal_candidates", lambda *_a, **_kw: ([], 0))
        assert worker.run_once() is True
        assert db.get_job(j1["id"])["status"] == "succeeded"
        assert [c for c in finish_calls if c[0] == j1["id"]] == [(j1["id"], "succeeded")]
        ev1 = [e for e in bus.history_since(None) if e.job_id == j1["id"]]
        assert [e.status for e in ev1] == ["running", "succeeded"]

        # 2a. 来源被新修订替换（mark_source_stale 已将任务标为 stale）：旧 worker 不得写候选，只发一次 stale 终态事件
        d2 = db.insert_diary("2026-12-21", "旧正文。")
        r2_old = db.create_revision(d2["id"], "旧正文。", template_version="freeform/1")
        j2 = db.create_job("extract", f"{r2_old['id']}:r02-stale", input_ref=r2_old["id"])

        def extract_and_supersede(*_a: Any, **_kw: Any) -> tuple[list[dict[str, Any]], int]:
            db.create_revision(d2["id"], "新正文替代旧正文。", template_version="freeform/1")
            return [], 0

        monkeypatch.setattr(ep, "extract_personal_candidates", extract_and_supersede)
        assert worker.run_once() is True
        j2_after = db.get_job(j2["id"])
        assert j2_after["status"] == "stale"
        assert [c for c in finish_calls if c[0] == j2["id"]] == [(j2["id"], "stale")]
        ev2 = [e for e in bus.history_since(None) if e.job_id == j2["id"]]
        assert [e.status for e in ev2] == ["running", "stale"]

        # 2b. 租约仍有效但来源被直接撤回（source_is_current=False）：按原语义在有效租约下完成为 succeeded(result_ref='stale')
        d2b = db.insert_diary("2026-12-24", "将被直接标记撤回的正文。")
        r2b = db.create_revision(d2b["id"], "将被直接标记撤回的正文。", template_version="freeform/1")
        j2b = db.create_job("extract", f"{r2b['id']}:r02-stale-lease", input_ref=r2b["id"])

        def extract_and_withdraw_row(*_a: Any, **_kw: Any) -> tuple[list[dict[str, Any]], int]:
            with db.transaction():
                db._conn.execute("UPDATE diaries SET withdrawn=1 WHERE id=?", (d2b["id"],))
            return [], 0

        monkeypatch.setattr(ep, "extract_personal_candidates", extract_and_withdraw_row)
        assert worker.run_once() is True
        j2b_after = db.get_job(j2b["id"])
        assert j2b_after["status"] == "succeeded"
        assert j2b_after["result_ref"] == "stale"
        assert [c for c in finish_calls if c[0] == j2b["id"]] == [(j2b["id"], "succeeded")]
        ev2b = [e for e in bus.history_since(None) if e.job_id == j2b["id"]]
        assert [e.status for e in ev2b] == ["running", "succeeded"]

        # 3. 租约被替换：旧 worker 不得写候选、不得写终态、不得发成功事件
        d3 = db.insert_diary("2026-12-22", "并发租约测试。")
        r3 = db.create_revision(d3["id"], "并发租约测试。", template_version="freeform/1")
        j3 = db.create_job("extract", f"{r3['id']}:r02-lease", input_ref=r3["id"])

        def steal_lease(*_a: Any, **_kw: Any) -> tuple[list[dict[str, Any]], int]:
            with db.transaction():
                db._conn.execute(
                    "UPDATE jobs SET lease_owner='other-worker', lease_generation=lease_generation+1 WHERE id=?",
                    (j3["id"],),
                )
            return [], 0

        monkeypatch.setattr(ep, "extract_personal_candidates", steal_lease)
        assert worker.run_once() is True
        assert db.get_job(j3["id"])["status"] == "running"
        ev3 = [e for e in bus.history_since(None) if e.job_id == j3["id"]]
        assert [e.status for e in ev3] == ["running"]

        # 4. 可重试异常与超过重试上限
        d4 = db.insert_diary("2026-12-23", "重试上限测试。")
        r4 = db.create_revision(d4["id"], "重试上限测试。", template_version="freeform/1")
        j4 = db.create_job("extract", f"{r4['id']}:r02-retry", input_ref=r4["id"], max_attempts=2)

        def flaky(*_a: Any, **_kw: Any) -> tuple[list[dict[str, Any]], int]:
            raise agent_runtime.ModelCallError("timeout", retryable=True, code="timeout")

        monkeypatch.setattr(ep, "extract_personal_candidates", flaky)
        assert worker.run_once() is True
        assert db.get_job(j4["id"])["status"] == "queued"
        with db.transaction():
            db._conn.execute("UPDATE jobs SET next_attempt_at=NULL WHERE id=?", (j4["id"],))
        assert worker.run_once() is True
        j4_final = db.get_job(j4["id"])
        assert j4_final["status"] == "failed"
        assert j4_final["error_code"] == "max_attempts"
        ev4 = [e for e in bus.history_since(None) if e.job_id == j4["id"]]
        assert ev4[-1].status == "failed"
        assert ev4[-1].error_code == "max_attempts"
    finally:
        db.close()


# ── R03: 冻结检查点前缀引用，更新祖先 Pin 不改写旧链前缀 ─────────────────


def test_r03_pin_update_preserves_existing_branch_prefix_and_applies_to_new_branch(tmp_path: Path) -> None:
    db = Database(tmp_path / "r03.db")
    try:
        graph_a = {"nodes": [{"id": "n1", "kind": "issue", "label": "主题A", "parent_id": None}], "edges": []}
        graph_b = {
            "nodes": [
                {"id": "n1", "kind": "issue", "label": "主题A", "parent_id": None},
                {"id": "n2", "kind": "option", "label": "方案B", "parent_id": "n1"},
            ],
            "edges": [{"id": "e1", "from": "n1", "to": "n2", "relation": "备选"}],
        }
        ckpt_a = create_checkpoint(
            db,
            diary_id="d-r03",
            parent_ckpt_id=None,
            diary_body_snapshot="第一段思考。",
            graph=graph_a,
        )
        pin_reference_to_checkpoint(
            db,
            ckpt_id=ckpt_a["ckpt_id"],
            reference={
                "ref_id": "ref-1",
                "source_type": "inbox_document",
                "title": "旧方案笔记",
                "snippet": "过去曾遇到显存碎片",
                "relation": "similar_case",
            },
        )
        # B 从 A 继承 similar_case 并冻结为 B 的前缀快照
        ckpt_b = create_checkpoint(
            db,
            diary_id="d-r03",
            parent_ckpt_id=ckpt_a["ckpt_id"],
            diary_body_snapshot="第一段思考。\n补充方案 B。",
            graph=graph_b,
        )

        msgs_ab_before = build_prefix_aligned_messages(
            get_ancestor_chain(db, ckpt_b["ckpt_id"]),
            current_body="第一段思考。\n补充方案 B。\n继续推演。",
            current_graph=graph_b,
        )
        bytes_ab_before = [json.dumps(m, ensure_ascii=False, sort_keys=True).encode("utf-8") for m in msgs_ab_before]

        # 更新 A 的 Pin 关系并重复提交同一关系（幂等无重复）
        updated_a = pin_reference_to_checkpoint(
            db,
            ckpt_id=ckpt_a["ckpt_id"],
            reference={
                "ref_id": "ref-1",
                "source_type": "inbox_document",
                "title": "旧方案笔记",
                "snippet": "过去曾遇到显存碎片",
                "relation": "view_shift",
            },
        )
        assert len(updated_a["pinned_rag"]) == 1
        assert updated_a["pinned_rag"][0]["relation"] == "view_shift"
        repeated_a = pin_reference_to_checkpoint(
            db,
            ckpt_id=ckpt_a["ckpt_id"],
            reference={
                "ref_id": "ref-1",
                "source_type": "inbox_document",
                "title": "旧方案笔记",
                "snippet": "过去曾遇到显存碎片",
                "relation": "view_shift",
            },
        )
        assert len(repeated_a["pinned_rag"]) == 1

        # 旧链 A -> B 的逐条消息字节必须 100% 相同
        msgs_ab_after = build_prefix_aligned_messages(
            get_ancestor_chain(db, ckpt_b["ckpt_id"]),
            current_body="第一段思考。\n补充方案 B。\n继续推演。",
            current_graph=graph_b,
        )
        bytes_ab_after = [json.dumps(m, ensure_ascii=False, sort_keys=True).encode("utf-8") for m in msgs_ab_after]
        assert bytes_ab_after == bytes_ab_before

        # 从 A 分叉到实时轮与新检查点 C：A 的历史消息仍字节相同，view_shift 仅进 LIVE_TURN 与 C
        live_from_a = build_prefix_aligned_messages(
            get_ancestor_chain(db, ckpt_a["ckpt_id"]),
            current_body="第一段思考。\n新分叉 C。",
            current_graph=graph_a,
        )
        assert json.dumps(live_from_a[1], ensure_ascii=False, sort_keys=True).encode("utf-8") == bytes_ab_before[1]
        assert "view_shift" not in live_from_a[1]["content"]
        assert "view_shift" in live_from_a[-1]["content"]

        ckpt_c = create_checkpoint(
            db,
            diary_id="d-r03",
            parent_ckpt_id=ckpt_a["ckpt_id"],
            diary_body_snapshot="第一段思考。\n新分叉 C。",
            graph=graph_a,
        )
        assert len(ckpt_c["pinned_rag"]) == 1
        assert ckpt_c["pinned_rag"][0]["relation"] == "view_shift"
        msgs_ac = build_prefix_aligned_messages(
            get_ancestor_chain(db, ckpt_c["ckpt_id"]),
            current_body="第一段思考。\n新分叉 C。",
            current_graph=graph_a,
        )
        assert json.dumps(msgs_ac[1], ensure_ascii=False, sort_keys=True).encode("utf-8") == bytes_ab_before[1]
        assert "view_shift" in msgs_ac[3]["content"]
        assert "similar_case" not in msgs_ac[3]["content"]

        # 覆盖 v16 旧备份恢复到 v19 后（prefix_pinned_rag_json=NULL）首次修改历史 Pin 不改写旧链前缀
        v19_pkg = db.full_backup()
        v16_pkg = copy.deepcopy(v19_pkg)
        v16_pkg["version"] = 16
        v16_pkg["schema_version"] = 16
        for tbl in (
            *backup_module.LITE_SYNC_TABLES,
            *backup_module.LITE_SYNC_V18_TABLES,
            *backup_module.LITE_SYNC_V19_TABLES,
        ):
            v16_pkg.pop(tbl, None)
        for row in v16_pkg["thought_checkpoints"]:
            row.pop("prefix_pinned_rag_json", None)
            row.pop("logical_seq", None)
        v16_pkg["checksum"] = backup_module.checksum({k: v for k, v in v16_pkg.items() if k != "checksum"})

        restored = Database(tmp_path / "r03-v16-restore.db")
        try:
            restored.restore_backup(v16_pkg)
            legacy_chain_before = build_prefix_aligned_messages(
                get_ancestor_chain(restored, ckpt_b["ckpt_id"]),
                current_body="续写",
                current_graph=graph_b,
            )
            legacy_bytes_before = [
                json.dumps(m, ensure_ascii=False, sort_keys=True).encode("utf-8")
                for m in legacy_chain_before[:-1]
            ]
            pin_reference_to_checkpoint(
                restored,
                ckpt_id=ckpt_a["ckpt_id"],
                reference={
                    "ref_id": "ref-1",
                    "source_type": "inbox_document",
                    "title": "旧方案笔记",
                    "snippet": "过去曾遇到显存碎片",
                    "relation": "archived_attempt",
                },
            )
            legacy_chain_after = build_prefix_aligned_messages(
                get_ancestor_chain(restored, ckpt_b["ckpt_id"]),
                current_body="续写",
                current_graph=graph_b,
            )
            legacy_bytes_after = [
                json.dumps(m, ensure_ascii=False, sort_keys=True).encode("utf-8")
                for m in legacy_chain_after[:-1]
            ]
            assert legacy_bytes_after == legacy_bytes_before
        finally:
            restored.close()
    finally:
        db.close()


# ── R04: Lite 同步持久化账本、状态丢失/破损防复活、跨库同 ID 隔离 ─────────


def test_r04_lite_sync_survives_state_loss_corrupt_json_and_cross_store_id_collision(tmp_path: Path) -> None:
    from tools.pensieve_lite_store import LiteBoardStore

    db = Database(tmp_path / "main.db")
    state_file = tmp_path / "lite-sync-state.json"
    store_a_path = tmp_path / "host-a" / "plugin-boards.db"
    store_b_path = tmp_path / "host-b" / "plugin-boards.db"
    store_a = LiteBoardStore(store_a_path)
    store_b = LiteBoardStore(store_b_path)

    try:
        # 两个不同副库故意使用完全相同的 board_id
        shared_id = "board-shared-001"
        store_a.save_board(
            board_id=shared_id,
            title="宿主A画板",
            body="A 正文",
            graph={"nodes": [{"id": "a1", "kind": "issue", "label": "A问题", "parent_id": None}], "edges": []},
        )
        store_b.save_board(
            board_id=shared_id,
            title="宿主B画板",
            body="B 正文",
            graph={"nodes": [{"id": "b1", "kind": "issue", "label": "B问题", "parent_id": None}], "edges": []},
        )

        # 1. 首次同步两库：冲突 ID 自动隔离，两块画板均保留且互不覆盖
        s1 = sync_lite_stores_to_db(db, store_paths=[store_a_path, store_b_path], state_path=state_file)
        assert s1["errors"] == []
        assert s1["boards_created"] == 2
        boards = list_thinking_boards(db)
        assert len(boards) == 2
        assert {b["title"] for b in boards} == {"宿主A画板", "宿主B画板"}

        # 2. 删除宿主 A 的画板，同时删除 JSON 进度文件 → 再次同步绝不复活
        delete_thinking_board(db, shared_id)
        state_file.unlink(missing_ok=True)
        s2 = sync_lite_stores_to_db(db, store_paths=[store_a_path, store_b_path], state_path=state_file)
        assert s2["boards_created"] == 0
        assert s2["checkpoints_imported"] == 0
        assert len(list_thinking_boards(db)) == 1

        # 3. 写入破损 JSON 且副库 A 仅修改元数据时间戳（无新检查点）→ 仍不复活且报告读状态错误
        state_file.write_text("{corrupt-json", encoding="utf-8")
        with sqlite3.connect(store_a_path) as conn:
            conn.execute("UPDATE boards SET updated_at = '2099-01-01T00:00:00Z' WHERE board_id = ?", (shared_id,))
            conn.commit()
        s3 = sync_lite_stores_to_db(db, store_paths=[store_a_path, store_b_path], state_path=state_file)
        assert any("state_file_read" in e for e in s3["errors"])
        assert s3["boards_created"] == 0
        assert len(list_thinking_boards(db)) == 1

        # 4. 副库 A 确有新增检查点 → 仅导入新增检查点，不重复导入旧历史
        store_a.push_cards(
            board_id=shared_id,
            ops=[{"op": "upsert_node", "id": "a2", "kind": "fact", "label": "全新进展", "parent_id": None}],
        )
        state_file.unlink(missing_ok=True)
        s4 = sync_lite_stores_to_db(db, store_paths=[store_a_path], state_path=state_file)
        assert s4["boards_created"] == 1
        assert s4["checkpoints_imported"] == 1
        restored_ckpts = list_checkpoints(db, shared_id)
        assert len(restored_ckpts) == 1

        # 5. JSON 状态路径不可写（指向目录）时报错可诊断，但主库同步已安全提交
        bad_state_path = tmp_path / "state-dir"
        bad_state_path.mkdir()
        store_a.push_cards(
            board_id=shared_id,
            ops=[{"op": "upsert_node", "id": "a3", "kind": "action", "label": "下一步", "parent_id": "a2"}],
        )
        s5 = sync_lite_stores_to_db(db, store_paths=[store_a_path], state_path=bad_state_path)
        assert s5["checkpoints_imported"] == 1
        assert any("state_file_write" in e for e in s5["errors"])
    finally:
        db.close()


# ── R05 & R15: 独立进程无环导入、依赖方向 AST 守卫与 HTTP/Agent 同结果 ─────


def test_r05_independent_import_orders_and_dependency_direction_guard() -> None:
    for code in (
        "import server.agent_service",
        "import server.plugins.agent_api; import server.agent_service",
        "import server.thinking_service",
    ):
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"{code} failed:\n{proc.stderr}"

    # AST 依赖方向守卫：核心应用服务不得反向导入任何 server.plugins.* 模块
    for rel in ("server/agent_service.py", "server/thinking_service.py"):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert "plugins" not in mod.split("."), f"{rel} 不得导入 plugins：{mod}"
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    assert "plugins" not in alias.name.split("."), f"{rel} 不得导入 plugins：{alias.name}"


def test_r05_http_sse_and_agent_api_produce_identical_cards_from_same_engine(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "r05-parity.db", auth_password="pw")
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=MockThinkingEngine(step_delay_ms=0),
        stream_client=MockThinkingEngine(step_delay_ms=0),
    )
    try:
        with _login_client(app) as client:
            token = _create_agent_token(client)
            body_text = "今天需要权衡部署方案：方案 A 是单卡量化，方案 B 是双模型分流，优势是延迟更低。"

            # 1. HTTP SSE 入口
            sse_res = client.post(
                "/api/thinking/stream",
                json={
                    "diary_id": "parity-http",
                    "body": body_text,
                    "prev_body": "",
                    "seq": 1,
                    "auto_checkpoint": False,
                },
            )
            assert sse_res.status_code == 200
            http_ops: list[dict[str, Any]] = []
            for frame in sse_res.text.split("\n\n"):
                if "event: graph_op" in frame:
                    for line in frame.splitlines():
                        if line.startswith("data:"):
                            http_ops.append(json.loads(line[5:].strip())["op"])

            # 2. Agent API 入口（直接消费事件流，无 SSE 往返）
            agent_res = client.post(
                "/api/agent/v1/thinking/generate-cards",
                headers={"Authorization": f"Bearer {token}"},
                json={"text": body_text},
            )
            assert agent_res.status_code == 200, agent_res.text
            agent_data = agent_res.json()
            assert agent_data["ops_count"] == len(http_ops)
            assert len(agent_data["nodes"]) >= 1
    finally:
        app.state.db.close()


# ── R06: MCP 同步总结移入线程池不阻塞事件循环 + 取消不留孤儿画板 ──────────


def test_r06_mcp_summarize_does_not_block_event_loop_and_cancel_prevents_board_creation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.plugins import agent_api

    app = create_app(db_path=tmp_path / "r06.db", auth_password="pw")
    try:
        started = threading.Event()
        release = threading.Event()

        def slow_complete(*_a: Any, **_kw: Any) -> dict[str, Any]:
            started.set()
            release.wait(timeout=5.0)
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "title": "慢模型总结",
                                    "executive_summary": "测试结论",
                                    "key_points": ["要点1"],
                                    "action_items": ["行动1"],
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            }

        class FakeStreamClient:
            base_url = "http://127.0.0.1:30000/v1"
            api_key = "EMPTY"
            model = "fake-local-model"

        app.state.thinking_engine = ThinkingEngineBundle(
            gate_client=MockThinkingEngine(step_delay_ms=0),
            stream_client=FakeStreamClient(),  # type: ignore[arg-type]
        )
        monkeypatch.setattr(agent_runtime, "complete", slow_complete)

        class DummyRequest:
            def __init__(self, target_app: FastAPI) -> None:
                self.app = target_app

        async def _scenario() -> None:
            req = DummyRequest(app)
            token_record = {"id": "tok-r06", "scopes": ["read", "write", "ai"]}

            # 1. 慢总结被闩锁阻塞期间，独立协程计时器必须快速推进（不被事件循环阻塞）
            call_body = agent_api.AgentMcpCallRequest(
                name="pensieve_summarize",
                arguments={"text": "验证事件循环非阻塞。", "save_to_board_title": "取消后不得落库"},
            )
            task = asyncio.create_task(
                agent_api.agent_mcp_call(call_body, req, token_record=token_record)  # type: ignore[arg-type]
            )
            await asyncio.to_thread(started.wait, 5.0)
            t0 = time.monotonic()
            await asyncio.sleep(0.01)
            elapsed = time.monotonic() - t0
            assert elapsed < 0.15, f"事件循环被同步总结阻塞了 {elapsed:.3f}s"

            # 2. 取消等待后再释放底层线程闩锁：后台线程唤醒后不得创建重复/孤儿画板
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            release.set()
            await asyncio.sleep(0.05)

        asyncio.run(_scenario())
        assert list_thinking_boards(app.state.db) == []
    finally:
        app.state.db.close()


# ── R07: Direct 与 Pi 重试分类一致 + 禁止内部堆栈/路径/合成标记外泄 ─────────


def test_r07_direct_and_pi_retry_classification_and_zero_marker_leakage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_marker = "SYNTHETIC_INTERNAL_LEAK_MARKER_88421"
    caplog.set_level(logging.DEBUG)

    # 1. Direct 模式（通过显式 MockTransport 走真实 Client 路径）
    monkeypatch.setenv("PENSIEVE_AGENT_RUNTIME", "direct")
    direct_cases: list[tuple[Any, bool, str]] = [
        (lambda _req: (_ for _ in ()).throw(httpx.ReadTimeout(f"timeout {secret_marker}")), True, "timeout"),
        (lambda req: httpx.Response(429, text=secret_marker, request=req), True, "http_429"),
        (lambda req: httpx.Response(401, text=secret_marker, request=req), False, "http_401"),
        (lambda req: httpx.Response(200, text=f"not-json {secret_marker}", request=req), False, "invalid_json"),
        (
            lambda req: httpx.Response(
                200,
                json={"choices": [{"message": {"content": "cut"}, "finish_reason": "length"}]},
                request=req,
            ),
            False,
            "output_truncated",
        ),
    ]
    for handler, expected_retryable, expected_code in direct_cases:
        with pytest.raises(agent_runtime.ModelCallError) as exc_info:
            agent_runtime.complete(
                {"model": "test-model", "messages": [{"role": "user", "content": "hi"}]},
                "https://example.invalid/v1",
                "secret-key",
                kind="extract",
                timeout=2.0,
                transport=httpx.MockTransport(handler),
            )
        err = exc_info.value
        assert err.retryable is expected_retryable
        assert err.code == expected_code
        assert secret_marker not in str(err)

    # 2. Pi 模式：结构化 stderr 重试分类与原始异常路径/堆栈剥离
    monkeypatch.setenv("PENSIEVE_AGENT_RUNTIME", "pi")
    pi_cases: list[tuple[str, bool, str]] = [
        (json.dumps({"code": "timeout", "stage": "provider", "retryable": True}), True, "timeout"),
        (json.dumps({"code": "http_429", "stage": "provider", "retryable": True, "http_status": 429}), True, "http_429"),
        (json.dumps({"code": "provider_not_configured", "stage": "config", "retryable": False}), False, "provider_not_configured"),
        (json.dumps({"code": "output_truncated", "stage": "provider", "retryable": False}), False, "output_truncated"),
        (f"TypeError: boom {secret_marker}\n    at /Users/private/{secret_marker}/runtime.mjs:42:9", False, "pi_runtime_error"),
    ]
    for stderr_text, expected_retryable, expected_code in pi_cases:
        monkeypatch.setattr(
            agent_runtime.subprocess,
            "run",
            lambda *a, _err=stderr_text, **kw: subprocess.CompletedProcess(a[0], 1, stdout="", stderr=_err),
        )
        with pytest.raises(agent_runtime.ModelCallError) as exc_info:
            agent_runtime.complete(
                {"model": "test-model", "messages": []},
                "https://example.invalid/v1",
                "secret-key",
                kind="extract",
                timeout=2.0,
            )
        err = exc_info.value
        assert err.retryable is expected_retryable
        assert err.code == expected_code
        assert secret_marker not in str(err)

    # 3. HTTP 503 与 SSE error 帧均不泄露异常内部标记
    app = create_app(db_path=tmp_path / "r07-leak.db", auth_password="pw")

    class ExplodingStreamClient:
        base_url = "http://127.0.0.1:30000/v1"
        api_key = "EMPTY"
        model = "test-model"

        async def stream_graph_ops(self, **_kw: Any):
            raise RuntimeError(f"internal path /secret/{secret_marker}/file.py")
            yield  # pragma: no cover

    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=MockThinkingEngine(step_delay_ms=0),
        stream_client=ExplodingStreamClient(),  # type: ignore[arg-type]
    )
    try:
        with _login_client(app) as client:
            token = _create_agent_token(client)
            sse_res = client.post(
                "/api/thinking/stream",
                json={"diary_id": "d-r07", "body": "触发主模型流式失败，验证不泄露内部路径。", "seq": 1},
            )
            assert sse_res.status_code == 200
            assert "event: error" in sse_res.text
            assert secret_marker not in sse_res.text

            monkeypatch.setattr(
                agent_runtime,
                "complete",
                lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError(f"boom {secret_marker}")),
            )
            sum_res = client.post(
                "/api/agent/v1/thinking/summarize",
                headers={"Authorization": f"Bearer {token}"},
                json={"text": "测试总结异常不泄露内部细节。"},
            )
            assert sum_res.status_code == 503
            assert secret_marker not in sum_res.text
    finally:
        app.state.db.close()

    assert secret_marker not in caplog.text


# ── R08-B & R09: 文献挂载原子回滚、保留既有 kb_mode 与写表核验 ──────────────


def test_r09_attach_reference_is_atomic_preserves_kb_mode_and_touches_no_sync_tables(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(db_path=tmp_path / "r09.db", auth_password="pw")
    db = app.state.db
    try:
        with _login_client(app) as client:
            token = _create_agent_token(client)
            headers = {"Authorization": f"Bearer {token}"}

            def counts() -> tuple[int, int, int, int, int]:
                return (
                    db._conn.execute("SELECT count(*) FROM inbox_documents").fetchone()[0],
                    db._conn.execute("SELECT count(*) FROM thinking_boards").fetchone()[0],
                    db._conn.execute("SELECT count(*) FROM thinking_node_references").fetchone()[0],
                    db._conn.execute("SELECT count(*) FROM thought_checkpoints").fetchone()[0],
                    db._conn.execute("SELECT count(*) FROM sync_changes").fetchone()[0],
                )

            assert counts() == (0, 0, 0, 0, 0)

            # 1. 目标画板不存在（404）：零文档、零画板、零绑定、零检查点
            r1 = client.post(
                "/api/agent/v1/references/attach",
                headers=headers,
                json={"board_id": "board-missing", "title": "Paper A", "content": "论文 A 正文内容。"},
            )
            assert r1.status_code == 404
            assert counts() == (0, 0, 0, 0, 0)

            # 2. 新建画板但指定不存在的父节点（404）：零文档、零画板
            r2 = client.post(
                "/api/agent/v1/references/attach",
                headers=headers,
                json={"parent_node_id": "missing-parent", "title": "Paper B", "content": "论文 B 正文内容。"},
            )
            assert r2.status_code == 404
            assert counts() == (0, 0, 0, 0, 0)

            # 3. 划词锚点越界（422）：零文档、零画板
            r3 = client.post(
                "/api/agent/v1/references/attach",
                headers=headers,
                json={
                    "title": "Paper C",
                    "content": "短正文",
                    "anchor_start": 0,
                    "anchor_end": 999,
                },
            )
            assert r3.status_code == 422
            assert counts() == (0, 0, 0, 0, 0)

            # 4. 检查点写入失败：整事务回滚，不残留孤儿文档或空画板
            from server.plugins import agent_api

            orig_create_ckpt = agent_api.create_checkpoint
            monkeypatch.setattr(
                agent_api,
                "create_checkpoint",
                lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("injected ckpt failure")),
            )
            with pytest.raises(RuntimeError, match="injected ckpt failure"):
                client.post(
                    "/api/agent/v1/references/attach",
                    headers=headers,
                    json={"title": "Paper D", "content": "论文 D 正文内容。"},
                )
            monkeypatch.setattr(agent_api, "create_checkpoint", orig_create_ckpt)
            assert counts() == (0, 0, 0, 0, 0)

            # 5. 正常挂载成功，且绝不触碰移动同步表 sync_changes
            ok_res = client.post(
                "/api/agent/v1/references/attach",
                headers=headers,
                json={"title": "Paper Context", "content": "既有上下文论文正文。", "kb_mode": "context"},
            )
            assert ok_res.status_code == 200, ok_res.text
            doc_id = ok_res.json()["doc_id"]
            assert counts() == (1, 1, 1, 1, 0)

            # 6. 复用同一份文档正文（以默认 sidecar 模式挂载）不得静默覆盖其既有 kb_mode='context'
            ok_res2 = client.post(
                "/api/agent/v1/references/attach",
                headers=headers,
                json={
                    "board_id": ok_res.json()["board"]["board_id"],
                    "title": "Paper Context",
                    "content": "既有上下文论文正文。",
                    "kb_mode": "sidecar",
                },
            )
            assert ok_res2.status_code == 200, ok_res2.text
            assert ok_res2.json()["doc_id"] == doc_id
            docs = list_knowledge_documents(db)
            matched = next(d for d in docs if d["id"] == doc_id)
            assert matched["kb_mode"] == "context"

            # 7. MCP 入口失败同样原子回滚
            before_mcp = counts()
            mcp_404 = client.post(
                "/api/agent/v1/mcp/call",
                headers=headers,
                json={
                    "name": "pensieve_attach_reference",
                    "arguments": {
                        "board_id": "board-not-exists",
                        "title": "MCP Paper",
                        "content": "MCP 失败不得留孤儿文档。",
                    },
                },
            )
            assert mcp_404.status_code == 404
            assert counts() == before_mcp
    finally:
        db.close()


# ── R12: 画板列表 O(1) SQL、祖先链单快照、带 @ 条目查找与 Cascade 元数据更新 ──


def test_r12_board_list_constant_sql_count_and_cascade_metadata_update(tmp_path: Path) -> None:
    db = Database(tmp_path / "r12.db")
    try:
        # 1. 验证画板列表查询次数不随画板数量线性增长（1、10、30 块画板均为单条 SELECT）
        for count in (1, 10, 30):
            while len(list_thinking_boards(db)) < count:
                b = create_thinking_board(db, title=f"画板-{len(list_thinking_boards(db))}")
                create_checkpoint(
                    db,
                    diary_id=b["board_id"],
                    parent_ckpt_id=None,
                    diary_body_snapshot="正文",
                    graph={"nodes": [{"id": "n1", "kind": "issue", "label": "主题", "parent_id": None}], "edges": []},
                )
            sqls: list[str] = []
            db._conn.set_trace_callback(sqls.append)
            try:
                listed = list_thinking_boards(db)
            finally:
                db._conn.set_trace_callback(None)
            select_count = sum(1 for s in sqls if s.lstrip().upper().startswith("SELECT"))
            assert len(listed) == count
            assert all(item["node_count"] == 1 for item in listed)
            assert select_count == 1, f"{count} 块画板执行了 {select_count} 条 SELECT"

        # 2. memory_sync_handler 精确查找含 '@' 的 item_id，不误拆
        db.upsert_dataset_item(
            {
                "id": "item@2026",
                "logical_id": "logic-at",
                "item_version": 1,
                "owner_id": "pensieve",
                "kind": "fact",
                "payload": {"statement": "含特殊字符的标识"},
                "display_text": "含特殊字符的标识",
                "status": "approved",
                "memory_eligible": True,
                "source": {},
                "content_hash": "at-hash",
            }
        )
        adapter = SQLiteMemoryAdapter(db)
        handler = memory_sync_handler(db, adapter)
        job = db.create_job("memory_sync", "item@2026:1", input_ref="item@2026")
        out = handler(job)
        assert out["result_ref"] == "mem-item@2026-v1"

        # 3. CascadeUnit 仅 metadata 变更时原位更新 metadata_json，不重算/不删除向量缓存
        emb = OptionalOnnxEmbedder(
            embedder=lambda texts: [[0.5, 0.5, 0.5, 0.5] for _ in texts],
            model_id="r12-meta-vec",
        )
        u1 = CascadeUnit(
            unit_id="u-meta-1",
            owner_id="pensieve",
            unit_kind="inbox_chunk",
            source_id="doc-meta",
            source_version=1,
            chunk_index=0,
            title="标题",
            heading="",
            body_text="正文不变",
            metadata={"seq": 1},
            source_created_at="2026-12-20T00:00:00Z",
        )
        assert CascadeIndexer.upsert_units(db, [u1])["upserted"] == 1
        assert CascadeIndexer.ensure_vectors(db, embedder=emb, unit_kinds=("inbox_chunk",)) == 1

        u2 = CascadeUnit(
            unit_id="u-meta-1",
            owner_id="pensieve",
            unit_kind="inbox_chunk",
            source_id="doc-meta",
            source_version=1,
            chunk_index=0,
            title="标题",
            heading="",
            body_text="正文不变",
            metadata={"seq": 2},
            source_created_at="2026-12-20T00:00:00Z",
        )
        stats = CascadeIndexer.upsert_units(db, [u2])
        assert stats["upserted"] == 0
        assert stats["metadata_updated"] == 1
        stored_meta = json.loads(
            db._conn.execute("SELECT metadata_json FROM memory_cascade_units WHERE unit_id='u-meta-1'").fetchone()[0]
        )
        assert stored_meta["seq"] == 2
        assert db._conn.execute(
            "SELECT count(*) FROM memory_cascade_vectors WHERE unit_id='u-meta-1'"
        ).fetchone()[0] == 1
    finally:
        db.close()


# ── R14: 框架生命周期异常清理与增量挂载重名预检 ─────────────────────────────


def test_r14_module_lifespan_unwinds_on_exception_and_rejects_duplicate_attach() -> None:
    events: list[str] = []

    m1 = PensieveModule(
        name="mod-a",
        on_startup=[lambda _c: events.append("start:a")],
        on_shutdown=[lambda _c: events.append("stop:a")],
    )
    m2 = PensieveModule(
        name="mod-b",
        on_startup=[lambda _c: (_ for _ in ()).throw(RuntimeError("startup boom"))],
        on_shutdown=[lambda _c: events.append("stop:b")],
    )

    # 1. 第 2 个模块 startup 抛错时，已启动的第 1 个模块仍逆序执行 shutdown
    app_fail_start, _ = build_app([m1, m2], title="t", version="1")
    async def _run_fail_start() -> None:
        with pytest.raises(RuntimeError, match="startup boom"):
            async with app_fail_start.router.lifespan_context(app_fail_start):
                pass

    asyncio.run(_run_fail_start())
    assert events == ["start:a", "stop:a"]

    # 2. lifespan 运行期异常 + 某个 shutdown 抛错时，其余模块仍全部逆序清理
    events.clear()
    m_ok1 = PensieveModule(
        name="m1",
        on_startup=[lambda _c: events.append("start:1")],
        on_shutdown=[lambda _c: events.append("stop:1")],
    )
    m_bad_stop = PensieveModule(
        name="m2",
        on_startup=[lambda _c: events.append("start:2")],
        on_shutdown=[lambda _c: (events.append("stop:2"), (_ for _ in ()).throw(RuntimeError("stop boom")))],
    )
    app_rt, _ = build_app([m_ok1, m_bad_stop], title="t", version="1")

    async def _run_runtime_exc() -> None:
        with pytest.raises(ValueError, match="runtime boom"):
            async with app_rt.router.lifespan_context(app_rt):
                raise ValueError("runtime boom")

    asyncio.run(_run_runtime_exc())
    assert events == ["start:1", "start:2", "stop:2", "stop:1"]

    # 3. 增量 attach_modules 重复插件名整批拒绝且不挂载新路由
    base_app = FastAPI()
    container = ServiceContainer()
    r_one = APIRouter()

    @r_one.get("/api/r14-one")
    def _one() -> dict[str, bool]:
        return {"ok": True}

    r_dup = APIRouter()

    @r_dup.get("/api/r14-dup")
    def _dup() -> dict[str, bool]:
        return {"ok": True}

    attach_modules(base_app, container, [PensieveModule(name="dup-mod", routers=[r_one])])
    before_paths = {getattr(r, "path", None) for r in base_app.routes}
    with pytest.raises(ValueError, match="重复"):
        attach_modules(
            base_app,
            container,
            [PensieveModule(name="dup-mod", routers=[r_dup], services={"s1": lambda _c: 1})],
        )
    after_paths = {getattr(r, "path", None) for r in base_app.routes}
    assert after_paths == before_paths
    assert not container.has("s1")


# ── R15: MCP 工具清单与分发分支集合完全一致 ─────────────────────────────────


def test_r15_mcp_manifest_tools_match_dispatch_handler_exactly() -> None:
    manifest_names = {tool["name"] for tool in build_mcp_manifest()["tools"]}
    tree = ast.parse((ROOT / "server/plugins/agent_api.py").read_text(encoding="utf-8"))
    call_fn = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "agent_mcp_call"
    )
    dispatched_names: set[str] = set()
    for node in ast.walk(call_fn):
        if (
            isinstance(node, ast.Compare)
            and isinstance(node.left, ast.Name)
            and node.left.id == "name"
            and len(node.ops) == 1
            and len(node.comparators) == 1
        ):
            op = node.ops[0]
            comp = node.comparators[0]
            if isinstance(op, ast.Eq) and isinstance(comp, ast.Constant) and isinstance(comp.value, str):
                dispatched_names.add(comp.value)
            elif isinstance(op, ast.In) and isinstance(comp, (ast.Tuple, ast.List, ast.Set)):
                for elt in comp.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        dispatched_names.add(elt.value)
    assert manifest_names == dispatched_names


def test_r08_migration_dryrun_handles_v26_fts_blob_tables_and_upgrades_to_v27(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from server import migrations
    from tools.migration_dryrun import dry_run

    db_path = tmp_path / "v26-dryrun.db"
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:26])
        db = Database(db_path)
        try:
            d = db.insert_diary("2026-12-22", "迁移预演 FTS BLOB 兼容性测试。")
            db.create_revision(d["id"], "迁移预演 FTS BLOB 兼容性测试。", template_version="freeform/1")
            CascadeIndexer.sync_diary_revisions(db)
        finally:
            db.close()

    report = dry_run(db_path)
    assert report["applied"] == [27, 28, 29, 30]
    assert report["backup_version"] == 19
    assert report["restore"]["content_verified"] is True


# ═════════════════════════════════════════════════════════════════════════════
# 第二轮后端架构复评回归（A1–A4、B1–B5、D2/D3）
# ═════════════════════════════════════════════════════════════════════════════


def test_a1_lite_sync_failed_ref_retry_never_revives_deleted_board_or_reimports_deleted_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A1：旧文献解析失败后删除画板，后续原样失败/恢复成功均保持 0 块画板；新检查点仅建一次且旧文献不回流。"""
    from server import lite_sync
    from tools.pensieve_lite_store import LiteBoardStore

    db = Database(tmp_path / "a1-main.db")
    state_file = tmp_path / "lite-sync-state.json"
    store_path = tmp_path / "lite" / "plugin-boards.db"
    store = LiteBoardStore(store_path)
    orig_extract = lite_sync._extract_staged_reference_content
    fail_flag = {"fail": True}

    def flaky_extract(row: sqlite3.Row) -> str:
        if fail_flag["fail"]:
            raise RuntimeError("transient extract failure")
        return orig_extract(row)

    monkeypatch.setattr(lite_sync, "_extract_staged_reference_content", flaky_extract)
    try:
        attached = store.attach_reference(
            board_title="A1 测试画板",
            title="旧文献",
            content="这是删除前挂载的旧文献正文，包含精确引用片段。",
            anchor_quote="精确引用片段",
            node_id="src_a1",
        )
        board_id = attached["board"]["board_id"]

        # 首次同步：画板与检查点写入，文献解析失败
        s1 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s1["boards_created"] == 1
        assert s1["checkpoints_imported"] == 1
        assert s1["references_imported"] == 0
        assert len(s1["errors"]) == 1
        assert len(list_thinking_boards(db)) == 1

        # 桌面端删除画板：主库为 0，账本记入 deleted_at 并冻结 suppressed_ref_ids
        delete_thinking_board(db, board_id)
        assert len(list_thinking_boards(db)) == 0
        ledger_after_del = db._conn.execute(
            "SELECT deleted_at, suppressed_ref_ids_json FROM lite_sync_ledger WHERE target_board_id = ?",
            (board_id,),
        ).fetchone()
        assert ledger_after_del is not None and ledger_after_del["deleted_at"] is not None
        assert len(json.loads(ledger_after_del["suppressed_ref_ids_json"])) == 1

        # 情况 1：同一旧文献继续失败，原样重试 -> 保持 0 块画板且 deleted_at 仍在
        s2 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s2["boards_created"] == 0
        assert s2["checkpoints_imported"] == 0
        assert s2["references_imported"] == 0
        assert s2["errors"] == []
        assert len(list_thinking_boards(db)) == 0
        assert db._conn.execute(
            "SELECT deleted_at FROM lite_sync_ledger WHERE target_board_id = ?",
            (board_id,),
        ).fetchone()["deleted_at"] is not None

        # 情况 2：同一旧文献解析恢复正常，但副库无新内容 -> 仍保持 0 块画板，不导入旧文献
        fail_flag["fail"] = False
        s3 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s3["boards_created"] == 0
        assert s3["checkpoints_imported"] == 0
        assert s3["references_imported"] == 0
        assert len(list_thinking_boards(db)) == 0
        assert db._conn.execute("SELECT COUNT(*) FROM inbox_documents").fetchone()[0] == 0

        # 情况 3：删除后副库确有新检查点 -> 仅创建一次，旧删除文献不得随重试一起回流
        store.push_cards(
            board_id=board_id,
            ops=[{"op": "upsert_node", "id": "new_n1", "kind": "issue", "label": "删除后全新主题", "parent_id": None}],
            replace_graph=True,
        )
        s4 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s4["boards_created"] == 1
        assert s4["checkpoints_imported"] == 1
        assert s4["references_imported"] == 0
        assert len(list_thinking_boards(db)) == 1
        assert len(list_checkpoints(db, board_id)) == 1
        assert db._conn.execute("SELECT COUNT(*) FROM inbox_documents").fetchone()[0] == 0
        assert db._conn.execute("SELECT COUNT(*) FROM thinking_node_references").fetchone()[0] == 0

        # 重放：完全幂等，旧文献持续抑制绝不回流
        s5 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s5["boards_created"] == 0
        assert s5["checkpoints_imported"] == 0
        assert s5["references_imported"] == 0
        assert db._conn.execute("SELECT COUNT(*) FROM inbox_documents").fetchone()[0] == 0
    finally:
        db.close()


def test_a2_lite_sync_recovers_failed_ref_repairs_latest_graph_preserves_prefix_and_survives_backup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A2：首次文献解析失败后再次成功补入，追加去重修复检查点替换全部离线 ID，保留历史冻结前缀并兼容备份恢复。"""
    from server import lite_sync
    from server.memory.reference_store import list_node_references
    from tools.pensieve_lite_store import LiteBoardStore

    db = Database(tmp_path / "a2-main.db")
    state_file = tmp_path / "lite-sync-state.json"
    store_path = tmp_path / "lite" / "plugin-boards.db"
    store = LiteBoardStore(store_path)
    orig_extract = lite_sync._extract_staged_reference_content
    fail_once = {"fail": True}

    def flaky_extract(row: sqlite3.Row) -> str:
        if fail_once["fail"]:
            raise RuntimeError("temporary parser failure")
        return orig_extract(row)

    monkeypatch.setattr(lite_sync, "_extract_staged_reference_content", flaky_extract)
    try:
        doc_text = "论文核心发现：RadixAttention 要求已固化前缀字节零变更。"
        quote = "RadixAttention 要求已固化前缀字节零变更"
        attached = store.attach_reference(
            board_title="A2 修复画板",
            title="A2 论文",
            content=doc_text,
            anchor_quote=quote,
            node_id="src_a2",
        )
        board_id = attached["board"]["board_id"]
        lite_doc_id = attached["doc_id"]
        assert lite_doc_id.startswith("litedoc-")

        store.push_cards(
            board_id=board_id,
            ops=[
                {
                    "op": "upsert_node",
                    "id": "fact_a2",
                    "kind": "fact",
                    "label": "前缀不可变约束",
                    "parent_id": "src_a2",
                    "ref_doc_ids": [lite_doc_id],
                    "evidence": {
                        "start": doc_text.index(quote),
                        "end": doc_text.index(quote) + len(quote),
                        "quote": quote,
                        "source_type": "inbox_doc",
                        "source_id": lite_doc_id,
                    },
                }
            ],
        )

        # 第 1 轮：解析失败，两个检查点均带 litedoc-* 并记入未解析依赖表
        s1 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s1["checkpoints_imported"] == 2
        assert s1["references_imported"] == 0
        assert len(s1["errors"]) == 1
        ckpts_r1 = list_checkpoints(db, board_id)
        assert len(ckpts_r1) == 2
        orig_ckpt_rows_before = [
            (c["ckpt_id"], json.dumps(c["graph"], sort_keys=True, ensure_ascii=False))
            for c in ckpts_r1
        ]
        assert db._conn.execute(
            "SELECT COUNT(*) FROM lite_sync_unresolved_refs WHERE repaired_ckpt_id IS NULL"
        ).fetchone()[0] >= 1

        # 第 2 轮：恢复解析 -> 补入正式文献、建立绑定并追加去重修复检查点
        fail_once["fail"] = False
        s2 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s2["errors"] == []
        assert s2["references_imported"] == 1
        assert s2["checkpoints_repaired"] == 1
        assert s2["checkpoints_imported"] == 0

        ckpts_r2 = list_checkpoints(db, board_id)
        assert len(ckpts_r2) == 3
        # 历史检查点行逐字节保持未改写（保留旧分支与冻结前缀）
        orig_ckpt_rows_after = [
            (c["ckpt_id"], json.dumps(c["graph"], sort_keys=True, ensure_ascii=False))
            for c in ckpts_r2[:2]
        ]
        assert orig_ckpt_rows_after == orig_ckpt_rows_before

        latest_nodes = {n["id"]: n for n in ckpts_r2[-1]["graph"]["nodes"]}
        src_doc_id = latest_nodes["src_a2"]["ref_doc_ids"][0]
        fact_doc_id = latest_nodes["fact_a2"]["ref_doc_ids"][0]
        assert src_doc_id.startswith("src-")
        assert fact_doc_id == src_doc_id
        assert latest_nodes["src_a2"]["evidence"]["source_id"] == src_doc_id
        assert latest_nodes["fact_a2"]["evidence"]["source_id"] == src_doc_id
        assert latest_nodes["fact_a2"]["evidence"]["quote"] == quote

        refs = list_node_references(db, board_id)
        assert len(refs) == 1 and refs[0]["doc_id"] == src_doc_id

        # 第 3 轮重放：零新增文档、零新增检查点、零重复修复
        s3 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s3["boards_created"] == 0
        assert s3["checkpoints_imported"] == 0
        assert s3["checkpoints_repaired"] == 0
        assert s3["references_imported"] == 0
        assert s3["errors"] == []
        assert len(list_checkpoints(db, board_id)) == 3
        assert db._conn.execute("SELECT COUNT(*) FROM inbox_documents").fetchone()[0] == 1

        # 完整备份（v18）恢复后读取结果完全一致
        pkg = db.full_backup()
        assert pkg["version"] == 19
        restored = Database(tmp_path / "a2-restored.db")
        try:
            restored.restore_backup(pkg)
            r_ckpts = list_checkpoints(restored, board_id)
            assert len(r_ckpts) == 3
            r_nodes = {n["id"]: n for n in r_ckpts[-1]["graph"]["nodes"]}
            assert r_nodes["src_a2"]["ref_doc_ids"] == [src_doc_id]
            assert r_nodes["fact_a2"]["ref_doc_ids"] == [src_doc_id]
            assert len(list_node_references(restored, board_id)) == 1
        finally:
            restored.close()
    finally:
        db.close()


def test_a3_lite_sync_same_second_clock_rollback_title_only_and_desktop_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A3：覆盖同秒两次保存、时钟回拨、仅改标题、桌面并发编辑冲突保护、幂等重放与旧副库回退。"""
    from server.thinking_graph import get_thinking_board, update_thinking_board
    import tools.pensieve_lite_store as lite_mod
    from tools.pensieve_lite_store import LiteBoardStore

    db = Database(tmp_path / "a3-main.db")
    state_file = tmp_path / "lite-sync-state.json"
    store_path = tmp_path / "lite" / "plugin-boards.db"
    store = LiteBoardStore(store_path)

    clock = {"ts": "2026-12-24T10:00:00Z"}
    monkeypatch.setattr(lite_mod, "_now_iso", lambda: clock["ts"])
    try:
        # 1. 同秒连续保存两版：first -> sync -> second -> sync
        saved1 = store.save_board(title="同秒测试", body="first")
        bid = saved1["board"]["board_id"]
        s1 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s1["boards_created"] == 1 and s1["checkpoints_imported"] == 1
        assert get_thinking_board(db, bid)["body"] == "first"

        store.save_board(board_id=bid, body="second")
        s2 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s2["boards_updated"] == 1
        assert s2["checkpoints_imported"] == 1
        assert s2["errors"] == []
        assert s2["conflicts"] == []
        assert get_thinking_board(db, bid)["body"] == "second"
        assert list_checkpoints(db, bid)[-1]["diary_body_snapshot"] == "second"

        # 2. 时钟回拨（早于上一版时间戳）且正文变化 -> 仍正常更新且主库 updated_at 不倒退
        before_ts = get_thinking_board(db, bid)["updated_at"]
        clock["ts"] = "2026-12-23T09:00:00Z"
        store.save_board(board_id=bid, body="third-rollback")
        s3 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s3["boards_updated"] == 1
        after_board = get_thinking_board(db, bid)
        assert after_board["body"] == "third-rollback"
        assert after_board["updated_at"] >= before_ts

        # 3. 仅修改标题（无新检查点、同秒）-> 正常同步标题
        store.save_board(board_id=bid, title="仅改后的标题", create_ckpt=False)
        s4 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s4["boards_updated"] == 1
        assert s4["checkpoints_imported"] == 0
        assert get_thinking_board(db, bid)["title"] == "仅改后的标题"

        # 4. 双端并发编辑 -> 保留桌面编辑并显式报告冲突，绝不静默覆盖
        update_thinking_board(db, bid, body="desktop-edited-body")
        store.save_board(board_id=bid, body="lite-concurrent-edit")
        s5 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s5["boards_updated"] == 0
        assert any(c["reason"] == "both_modified" and c["target_board_id"] == bid for c in s5["conflicts"])
        assert get_thinking_board(db, bid)["body"] == "desktop-edited-body"

        # 5. 无变化重放：零计数、零冲突
        s6 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s6["boards_created"] == 0
        assert s6["boards_updated"] == 0
        assert s6["checkpoints_imported"] == 0
        assert s6["conflicts"] == []

        # 6. 旧版副库（不含 content_version 列）同秒两次保存仍能通过摘要与新检查点更新正文
        from contextlib import closing

        legacy_store_path = tmp_path / "legacy-lite.db"
        with closing(sqlite3.connect(legacy_store_path)) as lconn:
            lconn.executescript(
                """
                CREATE TABLE boards (
                    board_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL DEFAULT '',
                    mood TEXT,
                    energy TEXT,
                    graph_json TEXT NOT NULL DEFAULT '{"nodes":[],"edges":[]}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE checkpoints (
                    ckpt_id TEXT PRIMARY KEY,
                    board_id TEXT NOT NULL,
                    body_snapshot TEXT NOT NULL DEFAULT '',
                    graph_json TEXT NOT NULL,
                    metrics_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                INSERT INTO boards VALUES ('board-old-lite', '旧副库', 'v1', NULL, NULL, '{"nodes":[],"edges":[]}', '2026-12-24T11:00:00Z', '2026-12-24T11:00:00Z');
                INSERT INTO checkpoints VALUES ('ckpt-old-1', 'board-old-lite', 'v1', '{"nodes":[],"edges":[]}', '{}', '2026-12-24T11:00:00Z');
                """
            )
            lconn.commit()
        ls1 = sync_lite_stores_to_db(db, store_paths=[legacy_store_path], state_path=state_file)
        assert ls1["boards_created"] == 1
        assert get_thinking_board(db, "board-old-lite")["body"] == "v1"
        with closing(sqlite3.connect(legacy_store_path)) as lconn:
            lconn.execute("UPDATE boards SET body = 'v2' WHERE board_id = 'board-old-lite'")
            lconn.execute(
                "INSERT INTO checkpoints VALUES ('ckpt-old-2', 'board-old-lite', 'v2', '{\"nodes\":[],\"edges\":[]}', '{}', '2026-12-24T11:00:00Z')"
            )
            lconn.commit()
        ls2 = sync_lite_stores_to_db(db, store_paths=[legacy_store_path], state_path=state_file)
        assert ls2["boards_updated"] == 1
        assert get_thinking_board(db, "board-old-lite")["body"] == "v2"
    finally:
        db.close()


def test_a4_lite_sync_backfills_legacy_json_on_unchanged_sync_handles_conflicts_and_store_rename(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A4：v26 旧库升级后无增量同步即补录账本、防丢 JSON 复活、副库改名保身份且双库争抢旧 ID 显式报冲突。"""
    from server import migrations
    from tools.pensieve_lite_store import LiteBoardStore

    store_path = tmp_path / "lite-a" / "plugin-boards.db"
    store = LiteBoardStore(store_path)
    try:
        saved = store.save_board(
            board_id="board-legacy-01",
            title="升级前画板",
            body="升级前正文",
            graph={"nodes": [{"id": "n1", "kind": "issue", "label": "主题", "parent_id": None}], "edges": []},
        )
    finally:
        store.close()
    orig_ckpt_id = saved["checkpoint_id"]
    orig_ts = saved["board"]["updated_at"]

    # 1. 用前 26 项迁移构造旧主库，并写入已同步画板、活动检查点与旧版按 board_id 索引的 JSON
    main_db_path = tmp_path / "legacy-v26.db"
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:26])
        old_db = Database(main_db_path)
        try:
            with old_db.transaction():
                old_db._conn.execute(
                    "INSERT INTO thinking_boards(board_id, title, body, mood, energy, archived_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                    ("board-legacy-01", "升级前画板", "升级前正文", None, None, None, orig_ts, orig_ts),
                )
                old_db._conn.execute(
                    """INSERT INTO thought_checkpoints(
                        ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                        diary_body_snapshot, graph_json, pinned_rag_json,
                        archive_note, metrics_json, profile_snapshot,
                        trigger_kind, focus_node_id, created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        orig_ckpt_id,
                        "board-legacy-01",
                        None,
                        "main",
                        "active",
                        "升级前正文",
                        json.dumps(saved["graph"], ensure_ascii=False),
                        "[]",
                        None,
                        "{}",
                        None,
                        "manual",
                        None,
                        orig_ts,
                    ),
                )
        finally:
            old_db.close()

    state_file = tmp_path / "lite-sync-state.json"
    state_file.write_text(
        json.dumps(
            {
                "version": 2,
                "boards": {
                    "board-legacy-01": {
                        "target_board_id": "board-legacy-01",
                        "last_updated_at": orig_ts,
                        "imported_ckpt_ids": [orig_ckpt_id],
                        "imported_ref_ids": [],
                    }
                },
                "doc_map": {},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 2. 升级主库到 v28，执行无增量同步 -> 立即补齐 lite_sync_ledger 且业务表零改动
    db = Database(main_db_path)
    try:
        assert db.migrations_applied == [27, 28, 29, 30]
        assert db._conn.execute("SELECT COUNT(*) FROM lite_sync_ledger").fetchone()[0] == 0

        s1 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s1["boards_created"] == 0
        assert s1["boards_updated"] == 0
        assert s1["checkpoints_imported"] == 0
        assert s1["errors"] == []
        assert db._conn.execute("SELECT COUNT(*) FROM lite_sync_ledger").fetchone()[0] == 1
        assert db._conn.execute("SELECT COUNT(*) FROM thinking_boards").fetchone()[0] == 1
        assert db._conn.execute("SELECT COUNT(*) FROM thought_checkpoints").fetchone()[0] == 1

        # 再次无变化重放：账本稳定为 1 行
        s2 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s2["boards_created"] == 0 and s2["checkpoints_imported"] == 0
        assert db._conn.execute("SELECT COUNT(*) FROM lite_sync_ledger").fetchone()[0] == 1

        # 升级后立即完整备份与恢复：账本随备份保留
        pkg = db.full_backup()
        restored = Database(tmp_path / "a4-restored.db")
        try:
            restored.restore_backup(pkg)
            assert restored._conn.execute("SELECT COUNT(*) FROM lite_sync_ledger").fetchone()[0] == 1
        finally:
            restored.close()

        # 删除画板、删除 JSON 进度，再同步未变化副库 -> 绝不复活
        delete_thinking_board(db, "board-legacy-01")
        state_file.unlink(missing_ok=True)
        s3 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s3["boards_created"] == 0
        assert s3["checkpoints_imported"] == 0
        assert len(list_thinking_boards(db)) == 0

        # 副库文件改名/移动路径（依赖 store_meta.store_id 稳定身份）-> 仍沿用同一账本，绝不复活
        moved_path = tmp_path / "moved-dir" / "renamed-boards.db"
        moved_path.parent.mkdir(parents=True, exist_ok=True)
        store_path.rename(moved_path)
        s4 = sync_lite_stores_to_db(db, store_paths=[moved_path], state_path=state_file)
        assert s4["boards_created"] == 0
        assert s4["checkpoints_imported"] == 0
        assert len(list_thinking_boards(db)) == 0

        # 两个副库共同声称同一旧无作用域 board_id 且无唯一主库归属时 -> 显式报冲突而非猜测
        conflict_db = Database(tmp_path / "a4-conflict.db")
        try:
            c_store_1 = LiteBoardStore(tmp_path / "c1" / "plugin-boards.db")
            c_store_2 = LiteBoardStore(tmp_path / "c2" / "plugin-boards.db")
            try:
                c1_saved = c_store_1.save_board(board_id="board-ambiguous", title="甲", body="甲")
                c_store_2.save_board(board_id="board-ambiguous", title="乙", body="乙")
            finally:
                c_store_1.close()
                c_store_2.close()
            c_state = tmp_path / "c-state.json"
            c_state.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "boards": {
                            "board-ambiguous": {
                                "target_board_id": "board-ambiguous",
                                "last_updated_at": c1_saved["board"]["updated_at"],
                                "imported_ckpt_ids": [c1_saved["checkpoint_id"]],
                                "imported_ref_ids": [],
                            }
                        },
                        "doc_map": {},
                    }
                ),
                encoding="utf-8",
            )
            cs = sync_lite_stores_to_db(
                conflict_db,
                store_paths=[tmp_path / "c1" / "plugin-boards.db", tmp_path / "c2" / "plugin-boards.db"],
                state_path=c_state,
            )
            assert any(c["reason"] == "legacy_ownership_conflict" for c in cs["conflicts"])
        finally:
            conflict_db.close()
    finally:
        db.close()


def test_b1_migration_28_and_prune_orphans_clean_legacy_cascade_residue_without_touching_valid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1：构造 v26 历史派生残留与有效记录对照，升级到 v28 在任何检索前即清除孤儿并保留有效来源。"""
    from server import migrations

    db_path = tmp_path / "b1-legacy.db"
    emb = OptionalOnnxEmbedder(
        embedder=lambda texts: [[0.5, 0.5, 0.5, 0.5] for _ in texts],
        model_id="b1-vec",
    )
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:26])
        old_db = Database(db_path)
        try:
            d_orphan = old_db.insert_diary("2026-12-10", "历史孤儿日记正文 TOKEN_B1_ORPHAN")
            rev_orphan = old_db.create_revision(
                d_orphan["id"], "历史孤儿日记正文 TOKEN_B1_ORPHAN", template_version="freeform/1"
            )
            d_valid = old_db.insert_diary("2026-12-11", "有效保留日记正文 TOKEN_B1_VALID")
            old_db.create_revision(
                d_valid["id"], "有效保留日记正文 TOKEN_B1_VALID", template_version="freeform/1"
            )
            CascadeIndexer.sync_diary_revisions(old_db)
            CascadeIndexer.ensure_vectors(old_db, embedder=emb, unit_kinds=("diary_chunk",))

            # 模拟旧版未接 Cascade 清理的清除路径：执行真实清除但跳过新增 purge_diary_in_tx，留下派生残留
            cur_ver = current_entity_version(old_db, "diary", d_orphan["id"])
            with monkeypatch.context() as inner_patch:
                inner_patch.setattr(CascadeIndexer, "purge_diary_in_tx", staticmethod(lambda *a, **kw: 0))
                purge_diary(
                    old_db,
                    d_orphan["id"],
                    expected_version=cur_ver,
                    confirm=True,
                    content_only=False,
                )
            assert old_db._conn.execute("SELECT COUNT(*) FROM diary_revisions").fetchone()[0] == 1
            assert old_db._conn.execute("SELECT COUNT(*) FROM memory_cascade_units").fetchone()[0] == 2
            assert old_db._conn.execute("SELECT COUNT(*) FROM memory_cascade_vectors").fetchone()[0] == 2
        finally:
            old_db.close()

    # 升级打开（尚未开启或执行任何检索）：迁移 28 自动清除孤儿并保留有效记录
    upgraded = Database(db_path)
    try:
        assert upgraded.migrations_applied == [27, 28, 29, 30]
        remaining_units = upgraded._conn.execute(
            "SELECT body_text FROM memory_cascade_units"
        ).fetchall()
        assert len(remaining_units) == 1
        assert "TOKEN_B1_VALID" in remaining_units[0]["body_text"]
        assert upgraded._conn.execute(
            "SELECT COUNT(*) FROM memory_cascade_fts WHERE body_tokens LIKE '%ORPHAN%'"
        ).fetchone()[0] == 0
        assert upgraded._conn.execute("SELECT COUNT(*) FROM memory_cascade_fts").fetchone()[0] == 1
        assert upgraded._conn.execute("SELECT COUNT(*) FROM memory_cascade_vectors").fetchone()[0] == 1
        assert upgraded._conn.execute("SELECT COUNT(*) FROM diary_revisions").fetchone()[0] == 1

        # 可重入清理再次执行：零删除、有效数据完整
        rerun = CascadeIndexer.prune_orphans(upgraded)
        assert rerun["deleted"] == 0
        assert upgraded._conn.execute("SELECT COUNT(*) FROM memory_cascade_units").fetchone()[0] == 1
    finally:
        upgraded.close()


def test_b2_concurrent_cascade_reconcile_preserves_new_live_units_and_handles_replace_withdraw_purge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B2：慢对账线程在读完旧快照后被并发新增/替换/撤回打断，提交后既不删新来源也不复活旧来源。"""
    db = Database(tmp_path / "b2-race.db")
    try:
        d_a = db.insert_diary("2026-12-12", "日记 A 正文内容")
        db.create_revision(d_a["id"], "日记 A 正文内容", template_version="freeform/1")
        CascadeIndexer.sync_diary_revisions(db)

        orig_reconcile = CascadeIndexer.reconcile_kind
        t1_paused = threading.Event()
        release_t1 = threading.Event()
        pause_once = {"active": True}

        def gated_reconcile(*args: Any, **kwargs: Any) -> dict[str, int]:
            if pause_once["active"] and args[1] == "diary_chunk":
                pause_once["active"] = False
                t1_paused.set()
                release_t1.wait(timeout=5.0)
            return orig_reconcile(*args, **kwargs)

        monkeypatch.setattr(CascadeIndexer, "reconcile_kind", staticmethod(gated_reconcile))

        t1_out: dict[str, Any] = {}
        t1 = threading.Thread(target=lambda: t1_out.setdefault("stats", CascadeIndexer.sync_diary_revisions(db)))
        t1.start()
        assert t1_paused.wait(timeout=5.0)

        # 线程 2 在线程 1 进入写事务前新增日记 B 并完成同步
        d_b = db.insert_diary("2026-12-13", "并发新增日记 B 正文")
        db.create_revision(d_b["id"], "并发新增日记 B 正文", template_version="freeform/1")
        orig_reconcile_restore = orig_reconcile
        s2 = CascadeIndexer.sync_diary_revisions(db)
        assert s2["upserted"] == 1
        assert db._conn.execute("SELECT COUNT(*) FROM memory_cascade_units WHERE unit_kind='diary_chunk'").fetchone()[0] == 2

        # 放行慢线程 1：不得删除并发新增的日记 B
        release_t1.set()
        t1.join(timeout=5.0)
        assert t1_out["stats"]["deleted"] == 0
        assert db._conn.execute("SELECT COUNT(*) FROM memory_cascade_units WHERE unit_kind='diary_chunk'").fetchone()[0] == 2
        assert db._conn.execute("SELECT COUNT(*) FROM memory_cascade_fts WHERE unit_kind='diary_chunk'").fetchone()[0] == 2

        # 覆盖替换（新修订）与撤回：旧慢线程若持旧修订快照进入，不复活旧修订且不误删新修订
        pause_once["active"] = True
        t1_paused.clear()
        release_t1.clear()
        t_replace_out: dict[str, Any] = {}
        t_replace = threading.Thread(
            target=lambda: t_replace_out.setdefault("stats", CascadeIndexer.sync_diary_revisions(db))
        )
        t_replace.start()
        assert t1_paused.wait(timeout=5.0)

        # 更新日记 A 为新修订，并撤回日记 B
        db.create_revision(d_a["id"], "日记 A 更新后的第二版正文", template_version="freeform/1")
        with db.transaction():
            db._conn.execute("UPDATE diaries SET withdrawn = 1 WHERE id = ?", (d_b["id"],))
        CascadeIndexer.sync_diary_revisions(db)

        release_t1.set()
        t_replace.join(timeout=5.0)
        monkeypatch.setattr(CascadeIndexer, "reconcile_kind", staticmethod(orig_reconcile_restore))

        units_after = db._conn.execute(
            "SELECT body_text FROM memory_cascade_units WHERE unit_kind='diary_chunk'"
        ).fetchall()
        assert len(units_after) == 1
        assert "第二版正文" in units_after[0]["body_text"]
    finally:
        db.close()


def test_b3_stream_terminal_reason_prevents_partial_failed_or_cancelled_checkpoint_persistence(
    tmp_path: Path,
) -> None:
    """B3：生成中途报错或断连时，HTTP 与 Agent 均报告明确终止原因，且默认绝不把半成品补存为活动检查点。"""
    from server.agent_service import AgentModelUnavailableError, collect_thinking_cards

    class _PartialFailStreamClient:
        base_url = "http://127.0.0.1:30000/v1"
        api_key = "EMPTY"
        model = "mock-partial"

        def __init__(self, *, ops_before_fail: int) -> None:
            self._ops_before_fail = ops_before_fail
            self._delegate = MockThinkingEngine(step_delay_ms=0)

        async def stream_graph_ops(self, **kwargs: Any):
            sent = 0
            async for op, tps in self._delegate.stream_graph_ops(**kwargs):
                if sent >= self._ops_before_fail:
                    break
                sent += 1
                yield op, tps
            raise RuntimeError("injected mid-stream failure")

    app = create_app(db_path=tmp_path / "b3.db", auth_password="pw")
    db = app.state.db
    try:
        # 1. 1 个操作后失败（精确复现 B3）
        app.state.thinking_engine = ThinkingEngineBundle(
            gate_client=MockThinkingEngine(step_delay_ms=0),
            stream_client=_PartialFailStreamClient(ops_before_fail=1),  # type: ignore[arg-type]
        )
        board = create_thinking_board(db, title="B3 空画板", body="")

        class _FakeRequest:
            def __init__(self, target_app: FastAPI, *, disconnected_after: int | None = None) -> None:
                self.app = target_app
                self._calls = 0
                self._disconnected_after = disconnected_after

            async def is_disconnected(self) -> bool:
                self._calls += 1
                return self._disconnected_after is not None and self._calls > self._disconnected_after

        # Agent 入口：返回 ok=False, partial=True, completion_reason="failed", persisted=False，库中 0 检查点
        res_partial = asyncio.run(
            collect_thinking_cards(
                _FakeRequest(app),  # type: ignore[arg-type]
                text="今天需要权衡部署方案：方案 A 是单卡量化，方案 B 是双模型分流。",
                persist_board_id=board["board_id"],
            )
        )
        assert res_partial["ok"] is False
        assert res_partial["partial"] is True
        assert res_partial["completion_reason"] == "failed"
        assert res_partial["persisted"] is False
        assert res_partial["ops_count"] == 1
        assert len(res_partial["warnings"]) >= 1
        assert list_checkpoints(db, board["board_id"]) == []

        # HTTP SSE 入口：同样发出 error + done(completion_reason="failed") 且 0 检查点
        with _login_client(app) as client:
            sse_partial = client.post(
                "/api/thinking/stream",
                json={
                    "diary_id": board["board_id"],
                    "body": "今天需要权衡部署方案：方案 A 是单卡量化，方案 B 是双模型分流。",
                    "seq": 1,
                    "auto_checkpoint": True,
                },
            )
            assert sse_partial.status_code == 200
            done_frames = [
                json.loads(line[5:].strip())
                for frame in sse_partial.text.split("\n\n")
                if "event: done" in frame
                for line in frame.splitlines()
                if line.startswith("data:")
            ]
            assert done_frames and done_frames[-1]["completion_reason"] == "failed"
            assert list_checkpoints(db, board["board_id"]) == []

        # 2. 0 操作失败：Agent 抛 AgentModelUnavailableError，0 检查点
        app.state.thinking_engine = ThinkingEngineBundle(
            gate_client=MockThinkingEngine(step_delay_ms=0),
            stream_client=_PartialFailStreamClient(ops_before_fail=0),  # type: ignore[arg-type]
        )
        with pytest.raises(AgentModelUnavailableError):
            asyncio.run(
                collect_thinking_cards(
                    _FakeRequest(app),  # type: ignore[arg-type]
                    text="今天需要权衡部署方案：方案 A 是单卡量化，方案 B 是双模型分流。",
                    persist_board_id=board["board_id"],
                )
            )
        assert list_checkpoints(db, board["board_id"]) == []

        # 3. 消费者断连：completion_reason="cancelled"，不补存检查点
        app.state.thinking_engine = ThinkingEngineBundle(
            gate_client=MockThinkingEngine(step_delay_ms=0),
            stream_client=MockThinkingEngine(step_delay_ms=0),
        )
        res_cancel = asyncio.run(
            collect_thinking_cards(
                _FakeRequest(app, disconnected_after=1),  # type: ignore[arg-type]
                text="今天需要权衡部署方案：方案 A 是单卡量化，方案 B 是双模型分流。",
                persist_board_id=board["board_id"],
            )
        )
        assert res_cancel["ok"] is False
        assert res_cancel["completion_reason"] == "cancelled"
        assert res_cancel["persisted"] is False
        assert list_checkpoints(db, board["board_id"]) == []

        # 4. 正常完成但句末未带标点（未触发流内自动保存）：Agent 正常补存 1 条活动检查点
        res_ok = asyncio.run(
            collect_thinking_cards(
                _FakeRequest(app),  # type: ignore[arg-type]
                text="今天需要权衡部署方案：方案 A 是单卡量化，方案 B 是双模型分流",
                persist_board_id=board["board_id"],
            )
        )
        assert res_ok["ok"] is True
        assert res_ok["partial"] is False
        assert res_ok["completion_reason"] == "completed"
        assert res_ok["persisted"] is True
        assert len(list_checkpoints(db, board["board_id"])) == 1
    finally:
        db.close()


def test_b4_board_list_ignores_unrelated_diary_checkpoints_and_ancestor_chain_is_single_query(
    tmp_path: Path,
) -> None:
    """B4：画板列表不受大量无关日记检查点拖累，支持 limit 下推，祖先链与画板快照均为常数查询。"""
    from server.agent_service import get_latest_board_snapshot
    from server.thinking_graph import update_thinking_board

    db = Database(tmp_path / "b4.db")
    try:
        empty_b = create_thinking_board(db, title="唯一空画板")
        rich_b = create_thinking_board(db, title="多分支画板")
        # 同秒两条 active 检查点（验证 rowid DESC 平局顺序）+ 一条 archived
        with db.transaction():
            db._conn.execute(
                """INSERT INTO thought_checkpoints(
                    ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                    diary_body_snapshot, graph_json, pinned_rag_json, archive_note,
                    metrics_json, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    "ckpt-tie-1",
                    rich_b["board_id"],
                    None,
                    "main",
                    "active",
                    "v1",
                    json.dumps({"nodes": [{"id": "n1", "kind": "issue", "label": "一", "parent_id": None}], "edges": []}),
                    "[]",
                    None,
                    "{}",
                    "2026-12-20T00:00:00Z",
                ),
            )
            db._conn.execute(
                """INSERT INTO thought_checkpoints(
                    ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                    diary_body_snapshot, graph_json, pinned_rag_json, archive_note,
                    metrics_json, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    "ckpt-tie-2",
                    rich_b["board_id"],
                    "ckpt-tie-1",
                    "main",
                    "active",
                    "v2",
                    json.dumps(
                        {
                            "nodes": [
                                {"id": "n1", "kind": "issue", "label": "一", "parent_id": None},
                                {"id": "n2", "kind": "fact", "label": "二", "parent_id": "n1"},
                            ],
                            "edges": [],
                        }
                    ),
                    "[]",
                    None,
                    "{}",
                    "2026-12-20T00:00:00Z",
                ),
            )
            db._conn.execute(
                """INSERT INTO thought_checkpoints(
                    ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                    diary_body_snapshot, graph_json, pinned_rag_json, archive_note,
                    metrics_json, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    "ckpt-archived",
                    rich_b["board_id"],
                    "ckpt-tie-1",
                    "alt",
                    "archived",
                    "old",
                    "{bad-json",
                    "[]",
                    "归档",
                    "{}",
                    "2026-12-21T00:00:00Z",
                ),
            )
        archived_b = create_thinking_board(db, title="归档画板")
        update_thinking_board(db, archived_b["board_id"], archived=True, update_archived=True)

        # 写入 2,000 条无关非画板日记的活动检查点
        with db.transaction():
            db._conn.executemany(
                """INSERT INTO thought_checkpoints(
                    ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                    diary_body_snapshot, graph_json, pinned_rag_json, archive_note,
                    metrics_json, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                [
                    (f"ckpt-unrel-{i}", f"diary-unrel-{i}", None, "main", "active", "x", "{}", "[]", None, "{}", "2026-12-19T00:00:00Z")
                    for i in range(2000)
                ],
            )

        ticks = [0]
        sqls: list[str] = []

        def progress_cb() -> int:
            ticks[0] += 1
            return 0

        db._conn.set_progress_handler(progress_cb, 100)
        db._conn.set_trace_callback(sqls.append)
        try:
            listed = list_thinking_boards(db)
        finally:
            db._conn.set_progress_handler(None, 0)
            db._conn.set_trace_callback(None)

        select_sqls = [s for s in sqls if s.lstrip().upper().startswith("SELECT")]
        assert len(select_sqls) == 2
        assert "json_array_length" not in select_sqls[0]
        assert "WHERE ckpt_id IN" in select_sqls[1]
        assert ticks[0] <= 10, f"画板列表仍扫描了无关检查点（progress callbacks={ticks[0]}）"
        by_id = {b["board_id"]: b for b in listed}
        assert by_id[empty_b["board_id"]]["node_count"] == 0
        assert by_id[rich_b["board_id"]]["node_count"] == 2
        assert by_id[archived_b["board_id"]]["archived_at"] is not None

        # 二次热缓存命中时仅执行 1 条标量 SELECT（零 graph_json 溢出页读取）
        warm_ticks = [0]
        warm_sqls: list[str] = []

        def warm_progress_cb() -> int:
            warm_ticks[0] += 1
            return 0

        db._conn.set_progress_handler(warm_progress_cb, 100)
        db._conn.set_trace_callback(warm_sqls.append)
        try:
            warm_listed = list_thinking_boards(db)
        finally:
            db._conn.set_progress_handler(None, 0)
            db._conn.set_trace_callback(None)

        warm_selects = [s for s in warm_sqls if s.lstrip().upper().startswith("SELECT")]
        assert len(warm_selects) == 1
        assert "json_array_length" not in warm_selects[0]
        assert warm_ticks[0] <= 10
        assert warm_listed == listed

        # limit 下推生效
        assert len(list_thinking_boards(db, limit=1)) == 1

        # get_latest_board_snapshot 仅解码最新活动行并返回准确总数
        snap = get_latest_board_snapshot(db, rich_b["board_id"])
        assert snap["active_ckpt_id"] == "ckpt-tie-2"
        assert snap["checkpoint_count"] == 3
        assert len(snap["graph"]["nodes"]) == 2

        # get_ancestor_chain 深度为 8 时仍仅执行 1 条递归 SELECT
        chain_parent: str | None = None
        for idx in range(8):
            ck = create_checkpoint(
                db,
                diary_id="deep-chain-diary",
                parent_ckpt_id=chain_parent,
                diary_body_snapshot=f"step {idx}",
                graph={"nodes": [{"id": f"n{idx}", "kind": "fact", "label": f"步{idx}", "parent_id": None}], "edges": []},
            )
            chain_parent = ck["ckpt_id"]
        chain_sqls: list[str] = []
        db._conn.set_trace_callback(chain_sqls.append)
        try:
            chain = get_ancestor_chain(db, chain_parent, diary_id="deep-chain-diary")
        finally:
            db._conn.set_trace_callback(None)
        assert len(chain) == 8
        assert chain[0]["diary_body_snapshot"] == "step 0"
        assert chain[-1]["diary_body_snapshot"] == "step 7"
        assert sum(1 for s in chain_sqls if "SELECT" in s.upper()) == 1
    finally:
        db.close()


def test_b5_same_module_partial_startup_releases_acquired_resources_in_both_entrypoints() -> None:
    """B5：同一模块第二个启动钩子失败时，build_app 与 attach_modules 均按逆序释放首个已取得资源且不关闭未初始化资源。"""
    for mode in ("build_app", "attach_modules"):
        # 1. 两个 startup 钩子 + 一个 shutdown 钩子
        events: list[str] = []
        mod = PensieveModule(
            name="partial-single",
            on_startup=[
                lambda _c: events.append("start"),
                lambda _c: (_ for _ in ()).throw(RuntimeError("second hook boom")),
            ],
            on_shutdown=[lambda _c: events.append("release")],
        )
        if mode == "build_app":
            app, _ = build_app([mod], title="t", version="1")
        else:
            app = FastAPI()
            attach_modules(app, ServiceContainer(), [mod])

        async def _run(target: FastAPI) -> None:
            with pytest.raises(RuntimeError, match="second hook boom"):
                async with target.router.lifespan_context(target):
                    pass

        asyncio.run(_run(app))
        assert events == ["start", "release"], f"{mode} failed: {events}"

        # 2. 两个配对资源（第一个成功、第二个失败）-> 仅释放资源 1，绝不调用未初始化的资源 2 关闭钩子
        paired_events: list[str] = []
        mod_paired = PensieveModule(
            name="partial-paired",
            on_startup=[
                lambda _c: paired_events.append("acquire:1"),
                lambda _c: (_ for _ in ()).throw(RuntimeError("acquire:2 boom")),
            ],
            on_shutdown=[
                lambda _c: paired_events.append("release:1"),
                lambda _c: paired_events.append("release:2-should-not-run"),
            ],
        )
        if mode == "build_app":
            app2, _ = build_app([mod_paired], title="t", version="1")
        else:
            app2 = FastAPI()
            attach_modules(app2, ServiceContainer(), [mod_paired])

        async def _run2(target: FastAPI) -> None:
            with pytest.raises(RuntimeError, match="acquire:2 boom"):
                async with target.router.lifespan_context(target):
                    pass

        asyncio.run(_run2(app2))
        assert paired_events == ["acquire:1", "release:1"], f"{mode} paired failed: {paired_events}"

        # 3. startup 钩子直接返回释放闭包：立即登记并按逆序清理
        ret_events: list[str] = []
        mod_ret = PensieveModule(
            name="partial-return-cleanup",
            on_startup=[
                lambda _c: (ret_events.append("open:1"), lambda: ret_events.append("close:1"))[1],
                lambda _c: (_ for _ in ()).throw(RuntimeError("open:2 boom")),
            ],
        )
        if mode == "build_app":
            app3, _ = build_app([mod_ret], title="t", version="1")
        else:
            app3 = FastAPI()
            attach_modules(app3, ServiceContainer(), [mod_ret])

        async def _run3(target: FastAPI) -> None:
            with pytest.raises(RuntimeError, match="open:2 boom"):
                async with target.router.lifespan_context(target):
                    pass

        asyncio.run(_run3(app3))
        assert ret_events == ["open:1", "close:1"], f"{mode} returned-cleanup failed: {ret_events}"


def test_d3_pi_stderr_rejects_unregistered_error_code_and_single_turn_inbox_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """D3/D2：未知结构化 Pi 错误码不得透传到对外提示或日志；同轮思考流仅执行一次收件箱索引同步。"""
    from server.thinking_service import ThinkingStreamRequest, iter_thinking_stream_events

    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("PENSIEVE_AGENT_RUNTIME", "pi")
    unknown_code = "synthetic_marker_unknown_code"
    monkeypatch.setattr(
        agent_runtime.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0],
            1,
            stdout="",
            stderr=json.dumps({"code": unknown_code, "stage": "provider", "retryable": True}),
        ),
    )
    with pytest.raises(agent_runtime.ModelCallError) as exc_info:
        agent_runtime.complete(
            {"model": "test-model", "messages": []},
            "https://example.invalid/v1",
            "secret-key",
            kind="extract",
            timeout=2.0,
        )
    assert exc_info.value.code == "pi_runtime_error"
    assert exc_info.value.retryable is False
    assert unknown_code not in str(exc_info.value)
    assert unknown_code not in caplog.text

    # 同轮思考流即使同时启用旁路 RAG 与上下文知识库检索，也仅调用一次 sync_inbox_documents
    db = Database(tmp_path / "d2-single-sync.db")
    try:
        orig_sync = CascadeIndexer.sync_inbox_documents
        sync_calls = [0]

        def counted_sync(target_db: Any) -> dict[str, int]:
            sync_calls[0] += 1
            return orig_sync(target_db)

        monkeypatch.setattr(CascadeIndexer, "sync_inbox_documents", staticmethod(counted_sync))

        from server.memory.sidecar_rag import SidecarHistoryRetriever

        engine = ThinkingEngineBundle(
            gate_client=MockThinkingEngine(step_delay_ms=0),
            stream_client=MockThinkingEngine(step_delay_ms=0),
            rag_retriever_factory=lambda target_db: SidecarHistoryRetriever(target_db),
        )
        req = ThinkingStreamRequest(
            diary_id="d2-turn",
            body="今天要回顾之前的部署经验，权衡单卡量化和双模型分流两种方案。",
            prev_body="",
            seq=1,
            auto_checkpoint=False,
        )

        async def _consume() -> None:
            async for _ in iter_thinking_stream_events(db, engine, req):
                pass

        asyncio.run(_consume())
        assert sync_calls[0] <= 1, f"同轮思考流重复调用了 {sync_calls[0]} 次 sync_inbox_documents"
    finally:
        db.close()
