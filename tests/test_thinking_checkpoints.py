"""Phase 1：迁移 18（thought_checkpoints）、备份 v10 与旁路离线 RAG 检索器测试。"""

from __future__ import annotations

import copy
import hashlib
import json
import sqlite3

import pytest

from server import migrations
from server.backup import DIARY_STATE_TABLES, PROFILE_KB_TABLES, THINKING_TABLES, V9_TABLES, V10_TABLES, V11_TABLES, VERSION, checksum
from server.db import Database
from server.memory.sidecar_rag import SidecarHistoryRetriever
from server.schema import SchemaError
from server.thinking_graph import create_checkpoint, pin_reference_to_checkpoint


def _sign(backup: dict) -> dict:
    backup["checksum"] = checksum({k: v for k, v in backup.items() if k != "checksum"})
    return backup


def _seed_checkpoints(db: Database, diary_id: str) -> None:
    graph_root = json.dumps(
        {
            "nodes": [
                {"id": "n1", "kind": "issue", "label": "如何降低思考图谱延迟", "parent_id": None}
            ],
            "edges": [],
        },
        ensure_ascii=False,
    )
    graph_branch = json.dumps(
        {
            "nodes": [
                {"id": "n1", "kind": "issue", "label": "如何降低思考图谱延迟", "parent_id": None},
                {"id": "n2", "kind": "option", "label": "0.6B 零输出门控", "parent_id": "n1", "pinned": True, "x": 120, "y": 180},
            ],
            "edges": [{"id": "e1_2", "from": "n1", "to": "n2", "relation": "备选路径"}],
        },
        ensure_ascii=False,
    )
    with db.transaction():
        db._conn.execute(
            """
            INSERT INTO thought_checkpoints(
                ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                diary_body_snapshot, graph_json, pinned_rag_json,
                archive_note, metrics_json, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "ckpt-1",
                diary_id,
                None,
                "main",
                "active",
                "第一段思考正文。",
                graph_root,
                "[]",
                None,
                json.dumps({"gate_ms": 18, "effort": "off", "tok_per_sec": 142.5, "cache_hit": False}),
                "2026-12-14T10:00:00Z",
            ),
        )
        db._conn.execute(
            """
            INSERT INTO thought_checkpoints(
                ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                diary_body_snapshot, graph_json, pinned_rag_json,
                archive_note, metrics_json, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "ckpt-2",
                diary_id,
                "ckpt-1",
                "main",
                "archived",
                "第一段思考正文。\n尝试旧方案。",
                graph_branch,
                json.dumps([{"ref_id": "item:i1", "snippet": "过去类似偏好"}], ensure_ascii=False),
                "旧方案会触发重排，改走分支二",
                json.dumps({"gate_ms": 22, "effort": "low", "tok_per_sec": 128.0, "cache_hit": True}),
                "2026-12-14T10:05:00Z",
            ),
        )


def test_migration_18_creates_thought_checkpoints_and_rolls_back_on_error(tmp_path, monkeypatch):
    path = tmp_path / "mig18.db"
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:17])
        db = Database(path)
        assert db.migrations_applied == list(range(1, 18))
        diary = db.insert_diary("2026-12-14", "迁移 18 前的既有日记。")
        db.close()

    # 故意让迁移 18 失败，验证整体回滚不残留半套表结构
    with monkeypatch.context() as patch:
        v18, name18, stmts18 = migrations.MIGRATIONS[17]
        patch.setattr(
            migrations,
            "MIGRATIONS",
            [*migrations.MIGRATIONS[:17], (v18, name18, [*stmts18, "INSERT INTO missing_table VALUES (1)"])],
        )
        with pytest.raises(sqlite3.OperationalError):
            Database(path)

    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 17
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='thought_checkpoints'").fetchall() == []
        assert conn.execute("SELECT content FROM diaries WHERE id=?", (diary["id"],)).fetchone()[0] == "迁移 18 前的既有日记。"

    # 正常升级应用迁移 18、19、20，再次打开幂等跳过
    upgraded = Database(path)
    try:
        assert upgraded.migrations_applied == [18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30]
        idx = upgraded._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_thought_ckpts_diary'"
        ).fetchone()
        assert idx is not None
    finally:
        upgraded.close()

    reopened = Database(path)
    try:
        assert reopened.migrations_applied == []
    finally:
        reopened.close()


def test_backup_v10_roundtrip_and_v9_compat_restore(tmp_path, monkeypatch):
    source = Database(tmp_path / "v10-source.db")
    try:
        diary = source.insert_diary("2026-12-14", "测试 Checkpoint 备份往返。")
        _seed_checkpoints(source, diary["id"])
        backup = source.full_backup()
        assert backup["version"] == VERSION == 19
        assert backup["schema_version"] == 19
        assert len(backup["thought_checkpoints"]) == 2
    finally:
        source.close()

    restored = Database(tmp_path / "v10-restored.db")
    try:
        counts = restored.restore_backup(backup)
        assert counts["thought_checkpoints"] == 2
        after = restored.full_backup()
        assert after["thought_checkpoints"] == backup["thought_checkpoints"]
    finally:
        restored.close()

    # 子节点排在父节点之前的合法 v10 备份包也应按拓扑顺序安全恢复
    reordered = copy.deepcopy(backup)
    reordered["thought_checkpoints"].reverse()
    _sign(reordered)
    restored_reordered = Database(tmp_path / "v10-reordered.db")
    try:
        counts = restored_reordered.restore_backup(reordered)
        assert counts["thought_checkpoints"] == 2
    finally:
        restored_reordered.close()

    # 构造真实 v9 备份包（不含 thought_checkpoints 表），验证恢复到 v10 时自动置空且无报错
    v9_path = tmp_path / "v9-legacy.db"
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:17])
        v9_db = Database(v9_path)
        try:
            d_old = v9_db.insert_diary("2026-12-13", "v9 遗留日记。")
            v9_pkg = _sign(
                {
                    "format": "pensieve-personal-backup",
                    "version": 9,
                    "schema_version": 9,
                    "created_at": "2026-12-13T12:00:00Z",
                    "editorDraft": None,
                    **{
                        table: [dict(r) for r in v9_db._conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
                        for table in V9_TABLES
                    },
                }
            )
        finally:
            v9_db.close()

    target_v10 = Database(tmp_path / "v9-to-v10.db")
    try:
        counts = target_v10.restore_backup(v9_pkg)
        assert all(counts[t] == 0 for t in THINKING_TABLES)
        assert target_v10.get_diary(d_old["id"]) is not None
        assert target_v10.full_backup()["version"] == 19
        assert target_v10.full_backup()["thought_checkpoints"] == []
        assert all(target_v10.full_backup()[t] == [] for t in PROFILE_KB_TABLES)
        assert all(target_v10.full_backup()[t] == [] for t in DIARY_STATE_TABLES)
    finally:
        target_v10.close()


@pytest.mark.parametrize(
    "mutation",
    [
        lambda b: b.pop("thought_checkpoints"),
        lambda b: b["thought_checkpoints"][0].update(ckpt_id=""),
        lambda b: b["thought_checkpoints"][0].update(diary_id=" "),
        lambda b: b["thought_checkpoints"][0].update(branch_name=""),
        lambda b: b["thought_checkpoints"][0].update(status="deleted"),
        lambda b: b["thought_checkpoints"][0].update(graph_json="not-json"),
        lambda b: b["thought_checkpoints"][0].update(graph_json="[]"),
        lambda b: b["thought_checkpoints"][0].update(pinned_rag_json="{}"),
        lambda b: b["thought_checkpoints"][0].update(metrics_json="[]"),
        lambda b: b["thought_checkpoints"][0].update(created_at="2026-12-14 10:00:00"),
        lambda b: b["thought_checkpoints"][0].update(parent_ckpt_id="ckpt-1"),
        lambda b: b["thought_checkpoints"][1].update(diary_id="other-diary"),
        lambda b: b["thought_checkpoints"][1].update(parent_ckpt_id="missing-parent"),
    ],
)
def test_backup_v10_rejects_corrupted_checkpoints(tmp_path, mutation):
    source = Database(tmp_path / "good.db")
    try:
        diary = source.insert_diary("2026-12-14", "坏包测试源。")
        _seed_checkpoints(source, diary["id"])
        backup = source.full_backup()
    finally:
        source.close()

    damaged = copy.deepcopy(backup)
    mutation(damaged)
    _sign(damaged)

    target = Database(tmp_path / "target.db")
    try:
        with pytest.raises((SchemaError, sqlite3.IntegrityError)):
            target.restore_backup(damaged)
        assert target.full_backup()["thought_checkpoints"] == []
    finally:
        target.close()


def _insert_dataset_item(
    db: Database,
    *,
    item_id: str,
    logical_id: str,
    display_text: str,
    status: str = "approved",
    memory_eligible: bool = True,
    source: dict | None = None,
    kind: str = "preference",
) -> None:
    payload = {"note": display_text}
    lineage = {"memory_eligible": memory_eligible, "export_eligible": True}
    with db.transaction():
        db._conn.execute(
            """
            INSERT INTO dataset_items(
                id, logical_id, item_version, owner_id, kind, payload_json,
                display_text, status, lineage_json, source_json, content_hash,
                created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                item_id,
                logical_id,
                1,
                "pensieve",
                kind,
                json.dumps(payload, ensure_ascii=False),
                display_text,
                status,
                json.dumps(lineage, ensure_ascii=False),
                json.dumps(source or {}, ensure_ascii=False),
                hashlib.sha256(display_text.encode("utf-8")).hexdigest(),
                "2026-12-10T09:00:00Z",
                "2026-12-10T09:00:00Z",
            ),
        )


def test_sidecar_rag_retrieves_three_sources_and_enforces_safety_filters(tmp_path):
    db = Database(tmp_path / "rag.db")
    try:
        # 1. dataset_items：仅 approved + memory_eligible 可见
        _insert_dataset_item(
            db,
            item_id="item-ok",
            logical_id="pref-1",
            display_text="我习惯使用 SGLang RadixAttention 优化本地多轮推理延迟。",
            status="approved",
            memory_eligible=True,
        )
        _insert_dataset_item(
            db,
            item_id="item-revoked",
            logical_id="pref-2",
            display_text="已撤回：SGLang RadixAttention 的旧记录。",
            status="revoked",
            memory_eligible=True,
        )
        _insert_dataset_item(
            db,
            item_id="item-today",
            logical_id="pref-4",
            display_text="当日条目：SGLang RadixAttention 当天刚记录的偏好。",
            status="approved",
            memory_eligible=True,
            source={"diary_date": "2026-12-14"},
        )
        _insert_dataset_item(
            db,
            item_id="item-not-eligible",
            logical_id="pref-3",
            display_text="不可入记忆：SGLang RadixAttention 的敏感草稿。",
            status="approved",
            memory_eligible=False,
        )

        # 2. diary_revisions：仅非当日、非当前篇、未撤回的历史定稿可见
        today_diary = db.insert_diary("2026-12-14", "今天的日记提到 SGLang RadixAttention 延迟。")
        db.create_revision(today_diary["id"], today_diary["content"], template_version="freeform")

        past_diary = db.insert_diary("2026-12-01", "十二月初复盘：本地模型推理用 SGLang 缓存前缀速度提升明显。")
        db.create_revision(past_diary["id"], past_diary["content"], template_version="freeform")

        withdrawn_diary = db.insert_diary("2026-11-28", "已撤回日记：SGLang 缓存前缀复盘。")
        db.create_revision(withdrawn_diary["id"], withdrawn_diary["content"], template_version="freeform")
        with db.transaction():
            db._conn.execute("UPDATE diaries SET withdrawn=1 WHERE id=?", (withdrawn_diary["id"],))

        # 3. inbox_documents：仅未撤销批次可见
        active_content = "AMD W7900D 部署 SGLang 的离线显存配置与 EAGLE 投机解码参数备忘。"
        undone_content = "已撤销批次：SGLang 投机解码无效参考。"
        with db.transaction():
            db._conn.executemany(
                "INSERT INTO import_batches VALUES (?,?,?,?)",
                [
                    ("b-active", "2026-12-05T08:00:00Z", 1, None),
                    ("b-undone", "2026-12-04T08:00:00Z", 1, "2026-12-04T09:00:00Z"),
                ],
            )
            db._conn.execute(
                "INSERT INTO inbox_documents VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    "doc-active",
                    "b-active",
                    "SGLang W7900D 调优笔记",
                    active_content,
                    hashlib.sha256(active_content.encode("utf-8")).hexdigest(),
                    "file",
                    "notes/sglang.md",
                    "2026-12-05T08:00:00Z",
                    "2026-12-05T08:00:00Z",
                ),
            )
            db._conn.execute(
                "INSERT INTO inbox_documents VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    "doc-undone",
                    "b-undone",
                    "撤销资料",
                    undone_content,
                    hashlib.sha256(undone_content.encode("utf-8")).hexdigest(),
                    "paste",
                    None,
                    None,
                    "2026-12-04T08:00:00Z",
                ),
            )

        before_snapshot = db.full_backup()
        retriever = SidecarHistoryRetriever(db)
        assert retriever.vector_enabled is False

        results = retriever.retrieve(
            "如何用 SGLang 前缀缓存和 W7900D 降低本地推理延迟",
            exclude_diary_id=today_diary["id"],
            exclude_date="2026-12-14",
            limit=5,
        )
        ref_ids = {item.ref_id for item in results}
        assert "item:item-ok" in ref_ids
        assert "inbox:doc-active" in ref_ids
        assert any(item.source_type == "diary_revision" and item.metadata["diary_id"] == past_diary["id"] for item in results)

        # 严格校验：已撤回、非 memory_eligible、当日、已撤回日记、撤销批次均不得召回
        assert "item:item-revoked" not in ref_ids
        assert "item:item-not-eligible" not in ref_ids
        assert "item:item-today" not in ref_ids
        assert "inbox:doc-undone" not in ref_ids
        assert not any(item.metadata.get("diary_id") in (today_diary["id"], withdrawn_diary["id"]) for item in results)

        # 严格只读：检索过程不修改任何业务表
        after_snapshot = db.full_backup()
        for table in db.BACKUP_TABLES:
            assert after_snapshot[table] == before_snapshot[table]
    finally:
        db.close()


def test_sidecar_rag_supports_custom_cpu_embedder(tmp_path):
    db = Database(tmp_path / "rag-vec.db")
    try:
        _insert_dataset_item(
            db,
            item_id="item-semantic",
            logical_id="pref-sem",
            display_text="早睡早起能明显改善白天的深度写作状态。",
            status="approved",
            memory_eligible=True,
        )

        # 模拟语义向量：查询词与文档无字面重叠，但向量高度一致
        def fake_embedder(texts: list[str]) -> list[list[float]]:
            vecs: list[list[float]] = []
            for text in texts:
                if "作息" in text or "早睡" in text:
                    vecs.append([0.98, 0.19, 0.0])
                else:
                    vecs.append([0.0, 0.0, 1.0])
            return vecs

        retriever = SidecarHistoryRetriever(db, embedder=fake_embedder)
        assert retriever.vector_enabled is True
        results = retriever.retrieve("调整作息对效率的影响", limit=3)
        assert len(results) == 1
        assert results[0].ref_id == "item:item-semantic"
        assert results[0].score > 0.5
    finally:
        db.close()


def test_migration_19_backup_v11_roundtrip_v10_compat_and_batch_undo_cascade(tmp_path, monkeypatch):
    """验证迁移 19、完整备份 v11 往返、旧 v10 兼容恢复、坏包拒绝与批次撤销级联清理知识库元数据。"""
    from server.inbox import apply_documents, preview_documents, undo_batch
    from server.memory.profile_kb import (
        list_knowledge_documents,
        save_personal_profile,
        set_knowledge_document_mode,
    )

    # 1) 构造真实迁移 18（v10）库，验证升级迁移 19 原子回滚与幂等升级，并保留 v10 备份包供兼容性验证
    v10_path = tmp_path / "v10-legacy.db"
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:18])
        v10_db = Database(v10_path)
        try:
            d10 = v10_db.insert_diary("2026-12-14", "v10 遗留日记。")
            _seed_checkpoints(v10_db, d10["id"])
            v10_pkg = _sign(
                {
                    "format": "pensieve-personal-backup",
                    "version": 10,
                    "schema_version": 10,
                    "created_at": "2026-12-14T12:00:00Z",
                    "editorDraft": None,
                    **{
                        table: [dict(r) for r in v10_db._conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
                        for table in V10_TABLES
                    },
                }
            )
        finally:
            v10_db.close()

    with monkeypatch.context() as patch:
        v19, name19, stmts19 = migrations.MIGRATIONS[18]
        patch.setattr(
            migrations,
            "MIGRATIONS",
            [*migrations.MIGRATIONS[:18], (v19, name19, [*stmts19, "INSERT INTO nonexistent_probe VALUES (1)"])],
        )
        with pytest.raises(sqlite3.OperationalError):
            Database(v10_path)

    upgraded = Database(v10_path)
    try:
        assert upgraded.migrations_applied == [19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30]
        # 2) 写入个人画像、知识库文档模式与检查点 profile_snapshot，校验 v11 完整备份往返
        save_personal_profile(
            upgraded,
            enabled=True,
            role_context="系统架构师",
            glossary=[{"term": "基本设计书", "definition": "顶层业务与画面规格"}],
            splitting_prefs="按议题与子路径拆解",
            auto_merge_memories=True,
        )
        docs = [
            {
                "title": "设计书规范",
                "content": "# 转换流程\n\n基本设计书到概要设计书的字段映射要求。",
                "source_kind": "paste",
                "source_path": None,
                "source_modified_at": None,
            }
        ]
        prev = preview_documents(upgraded, docs)
        applied = apply_documents(upgraded, docs, prev["content_hash"], [0])
        batch_id = applied["batch_id"]
        kb_docs = list_knowledge_documents(upgraded)
        assert len(kb_docs) == 1
        set_knowledge_document_mode(upgraded, kb_docs[0]["id"], "sidecar")
        with upgraded.transaction():
            upgraded._conn.execute(
                "UPDATE thought_checkpoints SET profile_snapshot = ? WHERE ckpt_id = 'ckpt-1'",
                ("角色与工作背景：系统架构师",),
            )
        backup_v11 = upgraded.full_backup()
        assert backup_v11["version"] == VERSION == 19
        assert len(backup_v11["personal_profiles"]) == 1
        assert len(backup_v11["knowledge_document_meta"]) == 1

        # 3) 撤销导入批次应自动清理关联的 knowledge_document_meta，且全量备份保持健康
        undo_batch(upgraded, batch_id)
        assert upgraded.full_backup()["knowledge_document_meta"] == []
    finally:
        upgraded.close()

    # 4) 恢复 v11 备份包：画像、知识库元数据与 profile_snapshot 逐字段一致
    restored_v11 = Database(tmp_path / "v11-restored.db")
    try:
        counts = restored_v11.restore_backup(backup_v11)
        assert counts["personal_profiles"] == 1
        assert counts["knowledge_document_meta"] == 1
        after_v11 = restored_v11.full_backup()
        assert after_v11["personal_profiles"] == backup_v11["personal_profiles"]
        assert after_v11["knowledge_document_meta"] == backup_v11["knowledge_document_meta"]
        assert after_v11["thought_checkpoints"] == backup_v11["thought_checkpoints"]
    finally:
        restored_v11.close()

    # 5) 恢复旧 v10 备份包到 v11 数据库：兼容补齐空画像/知识库表与 profile_snapshot=None
    restored_v10 = Database(tmp_path / "v10-to-v11.db")
    try:
        counts_v10 = restored_v10.restore_backup(v10_pkg)
        assert counts_v10["thought_checkpoints"] == 2
        assert all(counts_v10[t] == 0 for t in PROFILE_KB_TABLES)
        after_v10 = restored_v10.full_backup()
        assert after_v10["version"] == 19
        assert all(c["profile_snapshot"] is None for c in after_v10["thought_checkpoints"])
    finally:
        restored_v10.close()

    # 6) 损坏的 knowledge_document_meta 引用与非法 kb_mode 均被恢复校验拒绝
    for mutate in (
        lambda b: b["knowledge_document_meta"][0].update(kb_mode="invalid"),
        lambda b: b["knowledge_document_meta"][0].update(doc_id="missing-doc"),
        lambda b: b["personal_profiles"][0].update(glossary_json="not-json"),
    ):
        bad = copy.deepcopy(backup_v11)
        mutate(bad)
        _sign(bad)
        bad_db = Database(tmp_path / f"bad-{id(mutate)}.db")
        try:
            with pytest.raises((SchemaError, sqlite3.IntegrityError)):
                bad_db.restore_backup(bad)
        finally:
            bad_db.close()


def test_migration_20_diary_states_backup_v12_roundtrip_and_v11_compat(tmp_path, monkeypatch):
    """验证迁移 20（diary_states）、v12 完整备份往返、旧 v11 兼容恢复与损坏引用拒绝。"""
    from server.backup import DIARY_STATE_TABLES, V11_TABLES

    # 1) 构造真实迁移 19（v11）库并生成 v11 备份包
    v11_path = tmp_path / "v11-legacy.db"
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:19])
        v11_db = Database(v11_path)
        try:
            d11 = v11_db.insert_diary("2026-12-15", "v11 遗留日记。")
            v11_pkg = _sign(
                {
                    "format": "pensieve-personal-backup",
                    "version": 11,
                    "schema_version": 11,
                    "created_at": "2026-12-15T08:00:00Z",
                    "editorDraft": None,
                    **{
                        table: [dict(r) for r in v11_db._conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
                        for table in V11_TABLES
                    },
                }
            )
        finally:
            v11_db.close()

    # 2) 模拟迁移 20 失败原子回滚，再正常升级
    with monkeypatch.context() as patch:
        v20, name20, stmts20 = migrations.MIGRATIONS[19]
        patch.setattr(
            migrations,
            "MIGRATIONS",
            [*migrations.MIGRATIONS[:19], (v20, name20, [*stmts20, "INSERT INTO nonexistent_probe VALUES (1)"])],
        )
        with pytest.raises(sqlite3.OperationalError):
            Database(v11_path)

    upgraded = Database(v11_path)
    try:
        assert upgraded.migrations_applied == [20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30]
        saved = upgraded.save_diary_state(d11["id"], mood="不错", energy="高")
        assert saved["diary_id"] == d11["id"]
        assert saved["mood"] == "不错"
        assert saved["energy"] == "高"
        assert saved["updated_at"]
        backup_v12 = upgraded.full_backup()
        assert backup_v12["version"] == VERSION == 19
        assert len(backup_v12["diary_states"]) == 1
    finally:
        upgraded.close()

    # 3) v12 往返恢复
    restored_v12 = Database(tmp_path / "v12-restored.db")
    try:
        counts = restored_v12.restore_backup(backup_v12)
        assert counts["diary_states"] == 1
        assert restored_v12.get_diary_state(d11["id"])["mood"] == "不错"
        assert restored_v12.get_diary_state(d11["id"])["energy"] == "高"
    finally:
        restored_v12.close()

    # 4) v11 旧备份恢复到 v12 库：diary_states 自动置空
    restored_v11 = Database(tmp_path / "v11-to-v12.db")
    try:
        counts_v11 = restored_v11.restore_backup(v11_pkg)
        assert all(counts_v11[t] == 0 for t in DIARY_STATE_TABLES)
        assert restored_v11.full_backup()["version"] == 19
    finally:
        restored_v11.close()

    # 5) 损坏的 diary_states 外键与空 updated_at 被拒绝
    for mutate in (
        lambda b: b["diary_states"][0].update(diary_id="missing-diary"),
        lambda b: b["diary_states"][0].update(updated_at=""),
    ):
        bad = copy.deepcopy(backup_v12)
        mutate(bad)
        _sign(bad)
        bad_db = Database(tmp_path / f"bad-v12-{id(mutate)}.db")
        try:
            with pytest.raises((SchemaError, sqlite3.IntegrityError)):
                bad_db.restore_backup(bad)
        finally:
            bad_db.close()


def test_pin_reference_updates_relation_idempotently(tmp_path):
    """已引入的旁路参考切换关系胶囊时，应原地更新 pinned_rag.relation 且不产生重复项。"""
    db = Database(tmp_path / "pin-rel.db")
    try:
        ckpt = create_checkpoint(
            db,
            diary_id="diary-pin-rel",
            parent_ckpt_id=None,
            diary_body_snapshot="测试旁路参考关系切换。",
            graph={"nodes": [{"id": "n1", "kind": "issue", "label": "议题", "parent_id": None}], "edges": []},
        )
        first = pin_reference_to_checkpoint(
            db,
            ckpt_id=ckpt["ckpt_id"],
            reference={
                "ref_id": "doc-1",
                "source_type": "inbox_document",
                "title": "旧笔记",
                "snippet": "之前认为显存不足",
                "relation": "similar_case",
            },
        )
        assert len(first["pinned_rag"]) == 1
        assert first["pinned_rag"][0]["relation"] == "similar_case"

        updated = pin_reference_to_checkpoint(
            db,
            ckpt_id=ckpt["ckpt_id"],
            reference={
                "ref_id": "doc-1",
                "source_type": "inbox_document",
                "title": "旧笔记",
                "snippet": "之前认为显存不足",
                "relation": "view_shift",
            },
        )
        assert len(updated["pinned_rag"]) == 1
        assert updated["pinned_rag"][0]["relation"] == "view_shift"
    finally:
        db.close()


def test_iter9_summary_only_projects_delta_summary_and_invalidates_on_in_place_update(tmp_path):
    """验证 summary_only=True 精确投射卡片计数、步骤增量摘要（增/改/删/重挂/正文差异）并在原地更新时同步失效缓存。"""
    from server.thinking_graph import (
        list_checkpoints,
        rollback_to_checkpoint,
        update_checkpoint_graph_in_place,
    )

    db = Database(tmp_path / "iter9-summary-delta.db")
    try:
        c1 = create_checkpoint(
            db,
            diary_id="board-iter9",
            parent_ckpt_id=None,
            diary_body_snapshot="第一段：确立多分支离线思考图谱架构。",
            graph={
                "nodes": [
                    {"id": "n_root", "kind": "issue", "label": "多分支思考图谱对比", "parent_id": None},
                    {"id": "n_f1", "kind": "fact", "label": "检查点块不可变", "parent_id": "n_root"},
                ],
                "edges": [{"id": "e1", "from": "n_root", "to": "n_f1", "relation": "约束"}],
            },
        )
        c2_branch = create_checkpoint(
            db,
            diary_id="board-iter9",
            parent_ckpt_id=c1["ckpt_id"],
            diary_body_snapshot="第一段：确立多分支离线思考图谱架构。\n分支 B：尝试全量快照复制。",
            graph={
                "nodes": [
                    {"id": "n_root", "kind": "issue", "label": "多分支思考图谱对比", "parent_id": None},
                    {"id": "n_opt_b", "kind": "option", "label": "方案 B：全量快照复制", "parent_id": "n_root"},
                    {"id": "n_f1", "kind": "fact", "label": "检查点块不可变（已重挂至方案 B）", "parent_id": "n_opt_b"},
                ],
                "edges": [
                    {"id": "e_b", "from": "n_root", "to": "n_opt_b", "relation": "探索"},
                    {"id": "e_b_f1", "from": "n_opt_b", "to": "n_f1", "relation": "挂载"},
                ],
            },
        )
        rollback_to_checkpoint(db, diary_id="board-iter9", target_ckpt_id=c1["ckpt_id"], archive_note="全量复制体积过大")
        c3_main = create_checkpoint(
            db,
            diary_id="board-iter9",
            parent_ckpt_id=c1["ckpt_id"],
            diary_body_snapshot="第一段：确立多分支离线思考图谱架构。\n主线 A：采用不可变增量摘要与只读并集画布对比。",
            graph={
                "nodes": [
                    {"id": "n_root", "kind": "issue", "label": "多分支思考图谱对比", "parent_id": None},
                    {"id": "n_f1", "kind": "fact", "label": "检查点块不可变", "parent_id": "n_root"},
                    {"id": "n_opt_a", "kind": "option", "label": "方案 A：不可变增量摘要 + 只读画布 Diff", "parent_id": "n_root"},
                ],
                "edges": [
                    {"id": "e1", "from": "n_root", "to": "n_f1", "relation": "约束"},
                    {"id": "e_a", "from": "n_root", "to": "n_opt_a", "relation": "主选"},
                ],
            },
        )

        # 冷读 + 热读两次校验一致性
        first_pass = list_checkpoints(db, "board-iter9", summary_only=True)
        second_pass = list_checkpoints(db, "board-iter9", summary_only=True)
        assert first_pass == second_pass

        by_id = {item["ckpt_id"]: item for item in second_pass}
        archived = by_id[c2_branch["ckpt_id"]]
        assert archived["summary_only"] is True
        assert archived["graph"] == {"nodes": [], "edges": []}
        assert archived["node_count"] == 3
        assert archived["edge_count"] == 2
        ds = archived["delta_summary"]
        assert ds is not None
        assert ds["added_count"] == 1
        assert ds["updated_count"] == 1
        assert ds["reparented_count"] == 1
        assert ds["removed_count"] == 0
        assert ds["added_nodes"][0]["id"] == "n_opt_b"
        assert ds["updated_nodes"][0]["id"] == "n_f1"
        assert ds["text_diff_kind"] == "added"
        assert "分支 B" in ds["text_snippet"]

        # 原地更新活跃末端检查点后，缓存自动失效并重新投射最新计数与摘要
        update_checkpoint_graph_in_place(
            db,
            c3_main["ckpt_id"],
            {
                "nodes": [
                    *c3_main["graph"]["nodes"],
                    {"id": "n_act", "kind": "action", "label": "压测 60 检查点热读耗时", "parent_id": "n_opt_a"},
                ],
                "edges": [
                    *c3_main["graph"]["edges"],
                    {"id": "e_act", "from": "n_opt_a", "to": "n_act", "relation": "执行"},
                ],
            },
        )
        refreshed = {item["ckpt_id"]: item for item in list_checkpoints(db, "board-iter9", summary_only=True)}
        assert refreshed[c3_main["ckpt_id"]]["node_count"] == 4
        assert refreshed[c3_main["ckpt_id"]]["delta_summary"]["added_count"] == 2
    finally:
        db.close()




