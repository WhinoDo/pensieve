"""Phase 1：迁移 21、备份 v13、偏移分块文献索引、节点文献绑定与向量懒缓存测试。"""

from __future__ import annotations

import copy
import sqlite3

import pytest
from fastapi.testclient import TestClient

from server import migrations
from server.main import create_app
from server.backup import (
    DERIVED_CACHE_TABLES,
    NODE_REFERENCE_TABLES,
    V12_TABLES,
    VERSION,
    checksum,
)
from server.db import Database
from server.inbox import apply_documents, preview_documents, undo_batch
from server.memory.reference_store import (
    attach_reference_to_node,
    get_reference_document_detail,
    index_reference_document,
    list_node_references,
    retrieve_reference_chunks,
    split_document_chunks_with_offsets,
)
from server.memory.sidecar_rag import OptionalOnnxEmbedder
from server.schema import SchemaError


def _sign(pkg: dict) -> dict:
    body = {k: v for k, v in pkg.items() if k != "checksum"}
    pkg["checksum"] = checksum(body)
    return pkg


def _ingest_doc(db: Database, title: str, content: str) -> tuple[str, str]:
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


def test_split_document_chunks_preserves_exact_unicode_offsets():
    content = (
        "# 引言\n\n"
        "Pensieve 的思考画布支持在任意节点挂载参考文献，并以文献为源节点继续向深处拆解。\n\n"
        "## RadixAttention 前缀复用\n\n"
        + ("前缀树缓存能够让回退分叉的推理跳过重复 Prefill，降低首字延迟并保持吞吐稳定。" * 14)
        + "\n\n## 边界与失效\n\n"
        "当全文直接塞进 16K 上下文窗口时，容易导致显存紧张与关键细节被稀释。"
    )
    chunks, outline, summary = split_document_chunks_with_offsets("测试文献", content)
    assert len(chunks) >= 3
    assert [item["heading"] for item in outline] == ["引言", "RadixAttention 前缀复用", "边界与失效"]
    assert "引言" in summary
    for chunk in chunks:
        s, e = chunk["char_start"], chunk["char_end"]
        assert 0 <= s < e <= len(content)
        assert content[s:e] == chunk["chunk_text"]


def test_migration_21_backup_v13_roundtrip_and_v12_compat(tmp_path, monkeypatch):
    # 1) 构造真实迁移 20（v12）库并生成 v12 备份包
    v12_path = tmp_path / "v12-legacy.db"
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:20])
        v12_db = Database(v12_path)
        try:
            d12 = v12_db.insert_diary("2026-12-15", "v12 遗留日记正文。")
            doc_id_legacy, _ = _ingest_doc(v12_db, "旧文献", "# 背景\n\n这是 v12 之前导入的文献正文。")
            with v12_db.transaction():
                v12_db._conn.execute(
                    "INSERT INTO knowledge_document_meta(doc_id, kb_mode, updated_at) VALUES (?,?,?)",
                    (doc_id_legacy, "context", "2026-12-15T08:00:00Z"),
                )
            v12_pkg = _sign(
                {
                    "format": "pensieve-personal-backup",
                    "version": 12,
                    "schema_version": 12,
                    "created_at": "2026-12-15T08:05:00Z",
                    "editorDraft": None,
                    **{
                        table: [dict(r) for r in v12_db._conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
                        for table in V12_TABLES
                    },
                }
            )
        finally:
            v12_db.close()

    # 2) 模拟迁移 21 失败原子回滚，再正常升级
    with monkeypatch.context() as patch:
        v21, name21, stmts21 = migrations.MIGRATIONS[20]
        patch.setattr(
            migrations,
            "MIGRATIONS",
            [*migrations.MIGRATIONS[:20], (v21, name21, [*stmts21, "INSERT INTO nonexistent_v21 VALUES (1)"])],
        )
        with pytest.raises(sqlite3.OperationalError):
            Database(v12_path)

    upgraded = Database(v12_path)
    try:
        assert upgraded.migrations_applied == [21, 22, 23, 24, 25, 26, 27, 28, 29, 30]
        assert "knowledge_chunk_embeddings" in DERIVED_CACHE_TABLES
        indexed = index_reference_document(upgraded, doc_id_legacy)
        assert indexed["chunk_count"] >= 1
        assert "背景" in indexed["summary_text"]

        bound = attach_reference_to_node(
            upgraded,
            diary_id=d12["id"],
            node_id="n_src_1",
            doc_id=doc_id_legacy,
            role="source_node",
            anchor_quote="这是 v12 之前导入的文献正文",
        )
        assert bound["anchor_start"] is not None
        assert bound["anchor_end"] is not None

        # 触发向量缓存写入，并确认运行时向量表不进入完整备份包
        embedder = OptionalOnnxEmbedder(
            embedder=lambda texts: [[1.0, 0.0] if "文献" in t else [0.0, 1.0] for t in texts],
            model_id="test-vec-v1",
        )
        matches = retrieve_reference_chunks(upgraded, [doc_id_legacy], "导入的文献", limit=3, embedder=embedder)
        assert len(matches) >= 1
        cached_count = upgraded._conn.execute("SELECT count(*) FROM knowledge_chunk_embeddings").fetchone()[0]
        assert cached_count >= 1

        backup_v13 = upgraded.full_backup()
        assert backup_v13["version"] == VERSION == 19
        assert "knowledge_chunk_embeddings" not in backup_v13
        assert len(backup_v13["knowledge_document_chunks"]) == indexed["chunk_count"]
        assert len(backup_v13["thinking_node_references"]) == 1
    finally:
        upgraded.close()

    # 3) v13 往返恢复
    restored_v13 = Database(tmp_path / "v13-restored.db")
    try:
        counts = restored_v13.restore_backup(backup_v13)
        assert counts["thinking_node_references"] == 1
        assert counts["knowledge_document_chunks"] >= 1
        refs = list_node_references(restored_v13, d12["id"])
        assert len(refs) == 1 and refs[0]["node_id"] == "n_src_1"
        assert restored_v13._conn.execute("SELECT count(*) FROM knowledge_chunk_embeddings").fetchone()[0] == 0
    finally:
        restored_v13.close()

    # 4) v12 旧备份兼容恢复到 v13 库
    restored_v12 = Database(tmp_path / "v12-to-v13.db")
    try:
        counts_v12 = restored_v12.restore_backup(v12_pkg)
        assert all(counts_v12[t] == 0 for t in NODE_REFERENCE_TABLES)
        after_v12 = restored_v12.full_backup()
        assert after_v12["version"] == 19
        assert after_v12["knowledge_document_meta"][0]["summary_text"] == ""
        assert after_v12["knowledge_document_meta"][0]["outline_json"] == "[]"
    finally:
        restored_v12.close()

    # 5) 篡改分块切片原文或越界偏移必须被恢复校验拒绝
    for mutate in (
        lambda b: b["knowledge_document_chunks"][0].update(chunk_text="被篡改的分块内容"),
        lambda b: b["knowledge_document_chunks"][0].update(char_end=999999),
        lambda b: b["thinking_node_references"][0].update(role="invalid_role"),
        lambda b: b["thinking_node_references"][0].update(anchor_start=0, anchor_end=None),
        lambda b: b["thinking_node_references"][0].update(doc_id="missing-doc"),
    ):
        bad = copy.deepcopy(backup_v13)
        mutate(bad)
        _sign(bad)
        bad_db = Database(tmp_path / f"bad-v13-{id(mutate)}.db")
        try:
            with pytest.raises((SchemaError, sqlite3.IntegrityError)):
                bad_db.restore_backup(bad)
        finally:
            bad_db.close()


def test_reference_retrieval_vector_cache_and_batch_undo_cascade(tmp_path):
    db = Database(tmp_path / "ref-store.db")
    try:
        doc_a, batch_a = _ingest_doc(
            db,
            "SGLang RadixAttention 论文笔记",
            "# 前缀复用机制\n\nRadix Tree 将多轮对话的 KV Cache 组织为基数树，实现零重复 Prefill。\n\n# 显存淘汰\n\n采用 LRU 策略按叶子节点逐块驱逐显存页。",
        )
        doc_b, _ = _ingest_doc(
            db,
            "量化与 12GB 显存调优",
            "# FP8 与 INT4 对比\n\n在 12GB 显存下 Qwen3-4B-FP8 可保持 16K 上下文并兼顾较低首字延迟。",
        )
        attach_reference_to_node(db, diary_id="diary-2026-12-15", node_id="n1", doc_id=doc_a, role="source_node")
        attach_reference_to_node(db, diary_id="diary-2026-12-15", node_id="n2", doc_id=doc_b, role="attached_ref")

        # 词法检索验证多文献均衡覆盖
        lex_hits = retrieve_reference_chunks(
            db,
            [doc_a, doc_b],
            "如何利用基数树复用 KV Cache 并控制 12GB 显存？",
            limit=3,
            embedder=OptionalOnnxEmbedder(model_path=tmp_path / "missing-onnx"),
        )
        assert {m.doc_id for m in lex_hits} == {doc_a, doc_b}

        # 语义向量缓存验证：第二次查询不再重复编码同一分块
        encode_calls = []

        def fake_embed(texts: list[str]) -> list[list[float]]:
            encode_calls.append(len(texts))
            return [
                [1.0, 0.0] if ("淘汰" in t or "驱逐" in t or "内存回收" in t) else [0.1, 0.9]
                for t in texts
            ]

        vec_embedder = OptionalOnnxEmbedder(embedder=fake_embed, model_id="fake-bge-zh")
        first = retrieve_reference_chunks(db, [doc_a], "内存回收机制", limit=2, embedder=vec_embedder)
        assert first[0].heading == "显存淘汰"
        assert len(encode_calls) == 2  # query 1 次 + 缺失分块 1 次

        second = retrieve_reference_chunks(db, [doc_a], "内存回收机制", limit=2, embedder=vec_embedder)
        assert second[0].heading == "显存淘汰"
        assert len(encode_calls) == 3  # 仅 query 编码 1 次，分块全部命中缓存

        detail = get_reference_document_detail(db, doc_a)
        assert detail["doc_id"] == doc_a
        assert len(detail["chunks"]) == 2

        # 撤销导入批次后级联移除分块与节点文献挂载
        undo_batch(db, batch_a)
        assert list_node_references(db, "diary-2026-12-15", node_ids=["n1"]) == []
        with pytest.raises(LookupError):
            get_reference_document_detail(db, doc_a)
    finally:
        db.close()


def _make_auth_client(tmp_path) -> TestClient:
    app = create_app(db_path=tmp_path / "attach-ref-api.db", auth_password="pw")
    client = TestClient(app)
    assert client.post("/api/login", json={"password": "pw"}).status_code == 200
    return client


def _seed_doc_via_api(client: TestClient, title: str, content: str) -> str:
    doc_id, _ = _ingest_doc(client.app.state.db, title, content)
    return doc_id


def test_attach_reference_with_node_id_and_attached_ref_preserves_target_binding(tmp_path):
    """回归 BUG-oop3wb-R1-10-7e0882：传 node_id 与 role=attached_ref 且省略 create_source_node 时不得静默改绑到 src_*。"""
    client = _make_auth_client(tmp_path)
    diary_id = "diary-2026-12-27"
    content = "# 缓存命中率\n\n树状前缀命中率满足 $$H_{prefix} = 1 - e^{-c}$$。"
    doc_id = _seed_doc_via_api(client, "前缀缓存白皮书", content)
    base_graph = {
        "nodes": [
            {
                "id": "b1_issue",
                "kind": "issue",
                "label": "核心议题：控制 TTFT 抖动",
                "parent_id": None,
                "origin": "body",
                "stage": "committed",
            }
        ],
        "edges": [],
    }

    # 1) 复现场景：传 node_id + role=attached_ref，未显式传 create_source_node，auto_checkpoint=False
    res = client.post(
        "/api/thinking/references/attach",
        json={
            "diary_id": diary_id,
            "node_id": "b1_issue",
            "doc_id": doc_id,
            "role": "attached_ref",
            "auto_checkpoint": False,
        },
    )
    assert res.status_code == 200, res.text
    payload = res.json()
    assert payload["ops"] == []
    assert payload["reference"]["node_id"] == "b1_issue"
    assert payload["reference"]["role"] == "attached_ref"

    listed = client.get("/api/thinking/references", params={"diary_id": diary_id})
    assert listed.status_code == 200, listed.text
    refs = listed.json()["references"]
    assert len(refs) == 1
    assert refs[0]["node_id"] == "b1_issue"
    assert refs[0]["role"] == "attached_ref"

    # 2) 同等省略 create_source_node 但开启 auto_checkpoint 时，检查点图谱必须同步写入 b1_issue.ref_doc_ids 且不新增 src_* 节点
    ckpt_res = client.post(
        "/api/thinking/references/attach",
        json={
            "diary_id": diary_id,
            "node_id": "b1_issue",
            "parent_node_id": "b1_issue",
            "doc_id": doc_id,
            "role": "attached_ref",
            "current_graph": base_graph,
            "auto_checkpoint": True,
        },
    )
    assert ckpt_res.status_code == 200, ckpt_res.text
    ckpt_payload = ckpt_res.json()
    assert ckpt_payload["ops"] == []
    assert ckpt_payload["reference"]["node_id"] == "b1_issue"
    assert ckpt_payload["checkpoint"] is not None
    ckpt_nodes = ckpt_payload["checkpoint"]["graph"]["nodes"]
    assert [n["id"] for n in ckpt_nodes] == ["b1_issue"]
    assert doc_id in ckpt_nodes[0]["ref_doc_ids"]


def test_attach_reference_rejects_conflicting_node_id_and_create_source_params(tmp_path):
    """显式传入冲突参数组合时应返回 422，拒绝静默改写绑定归属。"""
    client = _make_auth_client(tmp_path)
    diary_id = "diary-2026-12-27"
    doc_id = _seed_doc_via_api(client, "冲突校验文献", "# 小节\n\n测试正文。")

    for extra in (
        {"create_source_node": True},
        {"spawn_card_kind": "source"},
    ):
        res = client.post(
            "/api/thinking/references/attach",
            json={
                "diary_id": diary_id,
                "node_id": "b1_issue",
                "doc_id": doc_id,
                "role": "attached_ref",
                "auto_checkpoint": False,
                **extra,
            },
        )
        assert res.status_code == 422, f"{extra} -> {res.status_code}: {res.text}"

    listed = client.get("/api/thinking/references", params={"diary_id": diary_id})
    assert listed.status_code == 200, listed.text
    assert listed.json()["references"] == []


def test_attach_reference_preserves_source_spawn_and_study_card_flows(tmp_path):
    """既有新建 source 节点与从文献选区提炼 formula 卡流程必须保持兼容。"""
    client = _make_auth_client(tmp_path)
    diary_id = "diary-2026-12-27"
    quote = "H_{prefix} = 1 - e^{-c}"
    doc_id = _seed_doc_via_api(client, "兼容回归文献", f"# 公式\n\n满足 $${quote}$$。")

    # 1) WritePage 选区提炼 formula 卡：parent_node_id + role=attached_ref + create_source_node=True + spawn_card_kind=formula
    formula_res = client.post(
        "/api/thinking/references/attach",
        json={
            "diary_id": diary_id,
            "parent_node_id": "b1_issue",
            "doc_id": doc_id,
            "role": "attached_ref",
            "create_source_node": True,
            "spawn_card_kind": "formula",
            "anchor_quote": quote,
        },
    )
    assert formula_res.status_code == 200, formula_res.text
    formula_payload = formula_res.json()
    assert formula_payload["reference"]["node_id"].startswith("study_")
    assert formula_payload["reference"]["role"] == "attached_ref"
    assert any(op["op"] == "upsert_node" and op["kind"] == "formula" for op in formula_payload["ops"])

    # 2) 默认新建文献源节点：parent_node_id + 默认 role / create_source_node
    src_res = client.post(
        "/api/thinking/references/attach",
        json={
            "diary_id": diary_id,
            "parent_node_id": "b1_issue",
            "doc_id": doc_id,
        },
    )
    assert src_res.status_code == 200, src_res.text
    src_payload = src_res.json()
    assert src_payload["reference"]["node_id"].startswith("src_")
    assert src_payload["reference"]["role"] == "source_node"
    assert any(op["op"] == "upsert_node" and op["kind"] == "source" for op in src_payload["ops"])

    # 3) 显式 create_source_node=False 绑定已有节点
    direct_res = client.post(
        "/api/thinking/references/attach",
        json={
            "diary_id": diary_id,
            "node_id": "b1_issue",
            "doc_id": doc_id,
            "role": "attached_ref",
            "create_source_node": False,
        },
    )
    assert direct_res.status_code == 200, direct_res.text
    assert direct_res.json()["ops"] == []
    assert direct_res.json()["reference"]["node_id"] == "b1_issue"
    assert direct_res.json()["reference"]["role"] == "attached_ref"
