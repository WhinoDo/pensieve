"""Iteration 18: 个人认知画像标量水位缓存、三源旁路记忆溢出页快路径与召回预演沙盒验证。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from fastapi.testclient import TestClient

from server.inbox import find_or_ingest_document
from server.main import create_app
from server.memory import profile_kb as pkb
from server.memory.sidecar_rag import SidecarHistoryRetriever
from server.personal import now_iso


def _auth_client(tmp_path: Path) -> tuple[TestClient, object]:
    app = create_app(db_path=tmp_path / "iter18.db", auth_password="pw")
    app.state.job_worker.stop()
    client = TestClient(app)
    res = client.post("/api/login", json={"password": "pw"})
    assert res.status_code == 200
    return client, app


def _insert_approved_memory(
    db: object,
    *,
    item_id: str,
    kind: str,
    text: str,
    memory_eligible: bool = True,
) -> None:
    db.upsert_dataset_item(  # type: ignore[attr-defined]
        {
            "id": item_id,
            "logical_id": f"logic-{item_id}",
            "item_version": 1,
            "owner_id": "pensieve",
            "kind": kind,
            "payload": {"statement": text},
            "display_text": text,
            "status": "approved",
            "memory_eligible": memory_eligible,
            "source": {"diary_date": "2026-11-12"},
            "content_hash": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16],
        }
    )


def test_profile_watermark_cache_single_scalar_sql_and_instant_invalidation(tmp_path: Path) -> None:
    _client, app = _auth_client(tmp_path)
    try:
        db = app.state.db  # type: ignore[attr-defined]
        _insert_approved_memory(db, item_id="mem_fact_1", kind="fact", text="主力推理节点配备 48GB 显存")
        _insert_approved_memory(db, item_id="mem_pref_1", kind="preference", text="坚持思考工具克制零膨胀")

        saved = pkb.save_personal_profile(
            db,
            enabled=True,
            role_context="负责 SGLang 双模型实时思考图谱研发",
            glossary=[{"term": "RadixAttention", "definition": "树状前缀键值缓存"}],
            splitting_prefs="优先按 现象→根因→验证 拆解",
            auto_merge_memories=True,
        )
        assert "主力推理节点配备 48GB 显存" in saved["compiled_preview"]

        # Warm call: should only execute 1 scalar watermark SELECT query across snapshot pool
        with db.read_snapshot():
            pass
        traced_sql: list[str] = []
        for c in getattr(db, "_read_pool", []):
            c.set_trace_callback(traced_sql.append)
        db._conn.set_trace_callback(traced_sql.append)
        compiled_warm = pkb.compile_personal_profile_block(db)
        profile_warm = pkb.get_personal_profile(db)
        for c in getattr(db, "_read_pool", []):
            c.set_trace_callback(None)
        db._conn.set_trace_callback(None)

        select_count = sum(1 for s in traced_sql if s.lstrip().upper().startswith("SELECT"))
        # compile_personal_profile_block (1 scalar SELECT) + get_personal_profile (1 scalar SELECT) = 2 total
        assert select_count == 2
        assert compiled_warm == saved["compiled_preview"]
        assert profile_warm["compiled_preview"] == saved["compiled_preview"]

        # Revoking mem_fact_1 must immediately invalidate watermark on the very next read (0 stale reads)
        with db.transaction():
            db._conn.execute(
                "UPDATE dataset_items SET status = 'revoked', item_version = 2, updated_at = ? WHERE id = ?",
                (now_iso(), "mem_fact_1"),
            )

        after_revoke = pkb.compile_personal_profile_block(db)
        assert "主力推理节点配备 48GB 显存" not in after_revoke
        assert "坚持思考工具克制零膨胀" in after_revoke
    finally:
        app.state.db.close()  # type: ignore[attr-defined]


def test_memory_recall_preview_separates_context_and_sidecar_tracks_without_side_effects(
    tmp_path: Path,
) -> None:
    client, app = _auth_client(tmp_path)
    try:
        db = app.state.db  # type: ignore[attr-defined]
        _insert_approved_memory(
            db,
            item_id="mem_radix_01",
            kind="fact",
            text="前缀对齐红线：旁路历史 RAG 未获主动引入前绝不拼入主模型提示词",
        )

        # Historical diary (50 KB long diary to exercise substr(r.raw_text, 1, 1000) overflow guard)
        long_tail = "\n\n" + ("附加上下文压力填充段落：验证多页溢出链不会被全量读出。" * 600)
        diary_body = "2026-11-20 架构复盘：把前缀对齐与旁路历史 RAG 物理隔离后，KV 缓存命中率稳定在 96%。" + long_tail
        diary = db.insert_diary(  # type: ignore[attr-defined]
            "2026-11-20",
            diary_body,
        )
        assert diary["id"]
        db.create_revision(diary["id"], diary_body, template_version="v1")  # type: ignore[attr-defined]

        # Doc A: kb_mode='context'
        doc_ctx = find_or_ingest_document(
            db,
            title="SGLang 前缀缓存规范",
            content="## 1. 会话前缀约定\n\n会话固定前缀锁定个人认知画像，保证前缀对齐零重算。",
            source_kind="paste",
        )
        pkb.set_knowledge_document_mode(db, str(doc_ctx["doc_id"]), "context")

        # Doc B: kb_mode='sidecar'
        doc_side = find_or_ingest_document(
            db,
            title="旁路记忆实验踩坑录",
            content="## 2. 负样本教训\n\n若把旁路历史 RAG 自动塞进根提示词，会导致整条分支前缀缓存全部失效。",
            source_kind="paste",
        )
        pkb.set_knowledge_document_mode(db, str(doc_side["doc_id"]), "sidecar")

        # Doc C: kb_mode='off'
        doc_off = find_or_ingest_document(
            db,
            title="已归档旧版草稿",
            content="前缀对齐与旁路历史 RAG 的早期废弃笔记。",
            source_kind="paste",
        )
        pkb.set_knowledge_document_mode(db, str(doc_off["doc_id"]), "off")

        res = client.get(
            "/api/thinking/memory/preview",
            params={"q": "前缀对齐与旁路历史 RAG 缓存", "exclude_date": "2026-12-25", "limit": 6},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["kb_counts"] == {"context": 1, "sidecar": 1, "off": 1}

        # Context track must ONLY include kb_mode='context'
        ctx_ids = {c["doc_id"] for c in body["context_chunks"]}
        assert str(doc_ctx["doc_id"]) in ctx_ids
        assert str(doc_side["doc_id"]) not in ctx_ids
        assert str(doc_off["doc_id"]) not in ctx_ids

        # Sidecar track must include dataset_item, historical diary_revision, and inbox docs (not 'off')
        side_types = {item["source_type"] for item in body["sidecar_items"]}
        assert "dataset_item" in side_types
        assert "diary_revision" in side_types
        assert "inbox_document" in side_types
        side_ref_ids = {item["ref_id"] for item in body["sidecar_items"]}
        assert f"inbox:{doc_off['doc_id']}" not in side_ref_ids

        diary_hit = next(i for i in body["sidecar_items"] if i["source_type"] == "diary_revision")
        assert diary_hit["diary_date"] == "2026-11-20"
        assert "KV 缓存命中率稳定在 96%" in diary_hit["full_excerpt"]

        # Verify SidecarHistoryRetriever also caps full_text to 1000 chars and enriches metadata
        cands = SidecarHistoryRetriever(db).retrieve("前缀对齐与旁路历史 RAG", limit=6)
        d_cand = next(c for c in cands if c.source_type == "diary_revision")
        assert len(d_cand.full_text) <= 1000
        assert "full_excerpt" in d_cand.metadata
    finally:
        app.state.db.close()  # type: ignore[attr-defined]
