"""Phase 1：Cascade 统一派生索引、1-Bit 量化精排、FTS5 倒排与 LiveStatusGuard 专项测试。"""

from __future__ import annotations

import hashlib
import math
import sqlite3

import pytest

from server import migrations
from server.backup import DERIVED_CACHE_SHADOW_TABLES, DERIVED_CACHE_TABLES, VERSION
from server.db import Database
from server.inbox import apply_documents, preview_documents, undo_batch
from server.memory.adapter import SQLiteMemoryAdapter
from server.memory.index import (
    CascadeIndexer,
    OptionalOnnxEmbedder,
    approx_cosine_from_hamming,
    bits_bytes_to_int,
    build_fts_match_query,
    hamming_distance,
    l2_normalize,
    quantize_1bit,
    rank_1bit_candidates,
)
from server.memory.profile_kb import retrieve_knowledge_context, set_knowledge_document_mode
from server.memory.service import MemoryService
from server.memory.sidecar_rag import SidecarHistoryRetriever


def _seed_doc(db: Database, title: str, content: str) -> tuple[str, str]:
    docs = [
        {
            "title": title,
            "content": content,
            "source_kind": "paste",
            "source_path": None,
            "source_modified_at": None,
        }
    ]
    preview = preview_documents(db, docs)
    applied = apply_documents(db, docs, preview["content_hash"], [0])
    batch_id = applied["batch_id"]
    row = db._conn.execute(
        "SELECT id FROM inbox_documents WHERE batch_id = ? LIMIT 1",
        (batch_id,),
    ).fetchone()
    assert row is not None
    return str(row["id"]), str(batch_id)


def _seed_approved_item(
    db: Database,
    item_id: str,
    text: str,
    *,
    kind: str = "fact",
    owner_id: str = "pensieve",
    memory_eligible: bool = True,
) -> None:
    db.upsert_dataset_item(
        {
            "id": item_id,
            "logical_id": f"logic-{item_id}",
            "item_version": 1,
            "owner_id": owner_id,
            "kind": kind,
            "payload": {"statement": text},
            "display_text": text,
            "status": "approved",
            "memory_eligible": memory_eligible,
            "source": {},
            "content_hash": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16],
        }
    )


def test_quant1bit_roundtrip_and_hamming_ordering():
    q = l2_normalize([1.0, 0.8, -0.6, -0.4, 0.5, -0.9, 0.3, 0.7, -0.2, 0.4])
    near = l2_normalize([0.9, 0.7, -0.5, -0.3, 0.6, -0.8, 0.2, 0.6, -0.1, 0.5])
    opposite = l2_normalize([-v for v in q])

    q_bytes = quantize_1bit(q)
    assert len(q_bytes) == math.ceil(len(q) / 8)
    q_int = bits_bytes_to_int(q_bytes)
    near_int = bits_bytes_to_int(quantize_1bit(near))
    opp_int = bits_bytes_to_int(quantize_1bit(opposite))

    d_near = hamming_distance(q_int, near_int)
    d_opp = hamming_distance(q_int, opp_int)
    assert d_near == 0
    assert d_opp == len(q)
    assert approx_cosine_from_hamming(d_near, len(q)) == pytest.approx(1.0)
    assert approx_cosine_from_hamming(d_opp, len(q)) == pytest.approx(0.0)

    ranked = rank_1bit_candidates(
        q_int,
        [("opp", len(q), opp_int), ("near", len(q), near_int)],
        top_k=1,
    )
    assert ranked == [("near", 0)]


def test_migration_26_backup_excludes_cascade_and_rebuilds_after_restore(tmp_path, monkeypatch):
    legacy_path = tmp_path / "v25-legacy.db"
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:25])
        legacy_db = Database(legacy_path)
        try:
            legacy_db.insert_diary("2026-12-10", "SGLang RadixAttention 前缀树缓存调优记录。")
            _seed_approved_item(legacy_db, "item-legacy", "偏好在清晨进行深度架构写作。")
        finally:
            legacy_db.close()

    # 模拟迁移 26 中途失败自动回滚
    with monkeypatch.context() as patch:
        v26, name26, stmts26 = migrations.MIGRATIONS[25]
        assert v26 == 26
        patch.setattr(
            migrations,
            "MIGRATIONS",
            [*migrations.MIGRATIONS[:25], (v26, name26, [*stmts26, "INSERT INTO nonexistent_m26 VALUES (1)"])],
        )
        with pytest.raises(sqlite3.OperationalError):
            Database(legacy_path)

    upgraded = Database(legacy_path)
    try:
        assert upgraded.migrations_applied == [26, 27, 28, 29, 30]
        for table in ("memory_cascade_units", "memory_cascade_fts", "memory_cascade_vectors"):
            assert table in DERIVED_CACHE_TABLES
        assert "memory_cascade_fts_data" in DERIVED_CACHE_SHADOW_TABLES

        embedder = OptionalOnnxEmbedder(
            embedder=lambda texts: [[1.0, 0.2, -0.3] if "前缀" in t else [0.1, -0.9, 0.4] for t in texts],
            model_id="test-cascade-m26",
        )
        svc = MemoryService(upgraded, embedder=embedder)
        rebuilt = svc.rebuild_cascade()
        assert rebuilt["rebuilt"] is True
        assert rebuilt["vectors_encoded"] >= 1
        assert svc.cascade_stats()["vectors"] >= 1

        # 完整备份版本维持 16，不包含任何 Cascade 派生表或 FTS5 影子表
        pkg = upgraded.full_backup()
        assert pkg["version"] == VERSION == 19
        for table in (*DERIVED_CACHE_TABLES, *DERIVED_CACHE_SHADOW_TABLES):
            assert table not in pkg
    finally:
        upgraded.close()

    # 空库恢复：派生缓存被清空，首次检索或 rebuild 自动自愈重建
    restored = Database(tmp_path / "restored-m26.db")
    try:
        restored.restore_backup(pkg)
        assert restored._conn.execute("SELECT count(*) FROM memory_cascade_units").fetchone()[0] == 0
        assert restored._conn.execute("SELECT count(*) FROM memory_cascade_vectors").fetchone()[0] == 0
        retriever = SidecarHistoryRetriever(restored)
        hits = retriever.retrieve("清晨 架构写作", limit=3)
        assert [h.ref_id for h in hits] == ["item:item-legacy"]
    finally:
        restored.close()


def test_1bit_full_scan_rescues_semantic_only_item_beyond_lexical_top48_and_caches_vectors(tmp_path):
    """验证 1-Bit 全库粗排彻底消除旧版“先词法截断 Top-48 再算向量”导致的纯语义漏召回，且二次查询零重编码。"""
    db = Database(tmp_path / "semantic-rescue.db")
    try:
        # 1 条最早写入、与查询词字面零重合的语义目标条目
        _seed_approved_item(db, "item-target-old", "坚持每天傍晚慢跑五公里能显著缓解长期颈椎僵硬。")
        # 65 条更晚写入、且故意包含查询关键词的噪声条目（超过旧版 48 条截断上限）
        for idx in range(65):
            _seed_approved_item(
                db,
                f"item-noise-{idx:02d}",
                f"工作复盘记录第 {idx} 号：整理本周排期、会议纪要与测试清单。",
            )

        encode_batch_sizes: list[int] = []

        def fake_embed(texts: list[str]) -> list[list[float]]:
            encode_batch_sizes.append(len(texts))
            vecs: list[list[float]] = []
            for text in texts:
                if "有氧运动" in text or "肩颈放松" in text or "慢跑" in text or "颈椎" in text:
                    vecs.append([0.95, 0.25, -0.15, 0.10, 0.80, -0.40, 0.60, 0.30])
                else:
                    vecs.append([-0.85, -0.30, 0.70, -0.50, -0.60, 0.80, -0.40, -0.20])
            return vecs

        retriever = SidecarHistoryRetriever(db, embedder=fake_embed, model_id="fake-1bit-v1")
        assert retriever.vector_enabled is True

        # 第一次查询：纯语义相关（字面完全不重合），仍被 1-Bit 粗排捞出并排到第 1
        first_hits = retriever.retrieve("有氧运动对肩颈放松的帮助", limit=3)
        assert len(first_hits) >= 1
        assert first_hits[0].ref_id == "item:item-target-old"
        assert encode_batch_sizes == [66, 1]  # 66 条批量建缓存 + 1 条 query

        # 第二次查询：全部文档 100% 命中 memory_cascade_vectors 缓存，仅编码 1 条 query
        second_hits = retriever.retrieve("有氧运动对肩颈放松的帮助", limit=3)
        assert second_hits[0].ref_id == "item:item-target-old"
        assert encode_batch_sizes == [66, 1, 1]
    finally:
        db.close()


def test_live_status_guard_blocks_stale_cached_entries_immediately(tmp_path):
    """即使绕过写入口直接改 SQLite 主表状态，LiveStatusGuard 仍保证撤回/撤销 0ms 立即不可见。"""
    db = Database(tmp_path / "live-guard.db")
    try:
        _seed_approved_item(db, "item-live", "使用量子退火优化路径规划的实验心得。")
        doc_id, batch_id = _seed_doc(db, "量子计算手册", "# 退火算法\n\n量子退火在组合优化问题上具备天然并行优势。")

        retriever = SidecarHistoryRetriever(db)
        before = retriever.retrieve("量子退火 组合优化", limit=5)
        assert {h.ref_id for h in before} >= {"item:item-live", f"inbox:{doc_id}"}

        # 模拟不清理 Cascade 表、直接把主表状态置为失效
        with db.transaction():
            db._conn.execute("UPDATE dataset_items SET status = 'revoked' WHERE id = 'item-live'")
            db._conn.execute("UPDATE import_batches SET undone_at = '2026-12-23T00:00:00Z' WHERE id = ?", (batch_id,))

        after = retriever.retrieve("量子退火 组合优化", limit=5)
        after_refs = {h.ref_id for h in after}
        assert "item:item-live" not in after_refs
        assert f"inbox:{doc_id}" not in after_refs
    finally:
        db.close()


def test_adapter_breaks_200_row_limit_and_handles_fts_special_chars(tmp_path):
    db = Database(tmp_path / "adapter-scale.db")
    try:
        adapter = SQLiteMemoryAdapter(db)
        _seed_approved_item(db, "item-ancient", "使用双模型门控架构显著压低首字延迟。")
        adapter.write(
            item_id="item-ancient",
            item_version=1,
            text="使用双模型门控架构显著压低首字延迟。",
            metadata={"kind": "fact", "owner_id": "pensieve"},
        )
        # 写入 230 条更新记录（远超旧版 LIMIT 200）
        for idx in range(230):
            iid = f"item-pad-{idx:03d}"
            _seed_approved_item(db, iid, f"日常流水账记录编号 {idx}。")
            adapter.write(
                item_id=iid,
                item_version=1,
                text=f"日常流水账记录编号 {idx}。",
                metadata={"kind": "fact", "owner_id": "pensieve"},
            )

        found = adapter.recall("双模型门控 首字延迟", limit=5)
        assert [r.item_id for r in found] == ["item-ancient"]

        # FTS5 特殊字符查询不应抛错：非法符号被剔除，保留字被双引号安全包裹为字面量
        assert build_fts_match_query(["a-b", 'x"y', "OR", "门控"]) == '"or" OR "门控"'
        tricky = adapter.recall('("双模型" OR NOT) -首字:延迟*', limit=5)
        assert [r.item_id for r in tricky] == ["item-ancient"]
    finally:
        db.close()


def test_profile_kb_context_reuses_cascade_vectors_and_respects_kb_mode(tmp_path):
    db = Database(tmp_path / "kb-cascade.db")
    try:
        doc_ctx, batch_ctx = _seed_doc(
            db,
            "架构评审清单",
            "# 数据库备份\n\n运行时派生缓存表必须显式登记为 DERIVED_CACHE_TABLES，不得混入完整备份包。",
        )
        doc_sidecar, _ = _seed_doc(
            db,
            "旁路资料",
            "# 数据库备份\n\n这是仅旁路可见的备份说明，不应进入 context 注入。",
        )
        set_knowledge_document_mode(db, doc_sidecar, "sidecar")

        encode_calls: list[int] = []

        def fake_embed(texts: list[str]) -> list[list[float]]:
            encode_calls.append(len(texts))
            return [[1.0, 0.0, 0.0] for _ in texts]

        emb = OptionalOnnxEmbedder(embedder=fake_embed, model_id="fake-kb-v1")
        hits_1 = retrieve_knowledge_context(db, "完整备份包怎么处理派生缓存", limit=3, embedder=emb)
        assert [h["doc_id"] for h in hits_1] == [doc_ctx]
        first_call_count = len(encode_calls)

        # 二次查询文档块全部命中向量缓存，仅编码 1 次 query
        hits_2 = retrieve_knowledge_context(db, "完整备份包怎么处理派生缓存", limit=3, embedder=emb)
        assert [h["doc_id"] for h in hits_2] == [doc_ctx]
        assert len(encode_calls) == first_call_count + 1
        assert encode_calls[-1] == 1

        # 切为 off 或撤销批次后立刻退出召回并清理 Cascade 索引
        set_knowledge_document_mode(db, doc_ctx, "off")
        assert retrieve_knowledge_context(db, "完整备份包", limit=3, embedder=emb) == []
        set_knowledge_document_mode(db, doc_ctx, "context")
        undo_batch(db, batch_ctx)
        assert retrieve_knowledge_context(db, "完整备份包", limit=3, embedder=emb) == []
        assert CascadeIndexer.ensure_ready(db) is True
    finally:
        db.close()
