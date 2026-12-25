"""迭代十七（Iteration 17）：多文献偏移分块内存索引（消除 2D 溢出页读取风暴）、
卡片提问 SSE 精确引用段落溯源载荷与结构化四类文献知识卡提炼测试。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from server.db import Database
from server.inbox import find_or_ingest_document, undo_batch
from server.main import create_app
from server.memory.index import heading_exact_boost, lexical_score, tokenize_query
from server.memory.reference_store import (
    attach_reference_to_node,
    index_reference_document,
    retrieve_reference_chunks,
)
from server.routing_dataset import is_personal_eligible_node
from server.thinking_graph import create_thinking_board


@pytest.fixture()
def auth_client(tmp_path):
    app = create_app(db_path=tmp_path / "iter17.db", auth_password="pw")
    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200
        yield client


def _parse_sse_events(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw_text.strip().split("\n\n"):
        ev_name = "message"
        data_str = ""
        for line in block.splitlines():
            if line.startswith("event:"):
                ev_name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_str = line[len("data:") :].strip()
        if data_str:
            events.append((ev_name, json.loads(data_str)))
    return events


def test_retrieve_reference_chunks_warm_cache_uses_single_scalar_query_and_respects_batch_undo(
    auth_client: TestClient,
):
    db: Database = auth_client.app.state.db
    doc_ids: list[str] = []
    batch_ids: list[str] = []
    contents: dict[str, str] = {}

    for i in range(8):
        text = (
            f"# 1. 论文 #{i} 系统架构\n\n"
            + ("在大规模键值缓存管理中，采用分页与树状前缀共享减少冗余拷贝。" * 18)
            + f"\n\n# 2. 实验与定理 #{i}\n\n"
            + (
                "核心定理：RadixAttention 树状前缀命中率 $$H_{\\text{prefix}} = \\frac{|Q \\cap T|}{|Q|}$$ 在多轮发散中显著降低首字延迟。"
                if i in (2, 5)
                else "常规基线吞吐量测试与显存水位监控记录。" * 12
            )
        )
        ing = find_or_ingest_document(
            db,
            title=f"SGLang 架构专题文献 #{i}",
            content=text,
            source_kind="paste",
        )
        did = str(ing["doc_id"])
        doc_ids.append(did)
        batch_ids.append(str(ing["batch_id"]))
        contents[did] = text
        index_reference_document(db, did)

    query = "RadixAttention 树状前缀命中率定理与首字延迟"
    cold_hits = retrieve_reference_chunks(db, doc_ids, query, limit=5)
    assert len(cold_hits) == 5
    for hit in cold_hits:
        assert contents[hit.doc_id][hit.char_start : hit.char_end] == hit.chunk_text

    # 热态检索：8 篇文献仅触发 1 条标量元数据 SELECT，零 inbox_documents.content 与零 knowledge_document_chunks 表扫描
    warm_sql: list[str] = []
    db._conn.set_trace_callback(warm_sql.append)
    try:
        warm_hits = retrieve_reference_chunks(db, doc_ids, query, limit=5)
    finally:
        db._conn.set_trace_callback(None)

    select_stmts = [s for s in warm_sql if s.lstrip().upper().startswith("SELECT")]
    assert len(select_stmts) == 1, f"Expected 1 scalar SELECT on warm cache, got {len(select_stmts)}: {select_stmts}"
    assert "doc.content " not in select_stmts[0]
    assert [h.to_dict() for h in warm_hits] == [h.to_dict() for h in cold_hits]

    # 验证与 tokenizer.lexical_score + heading_exact_boost 逐分块数学得分 100% 一致
    q_tokens = tokenize_query(query)
    q_lower = query.lower()
    top = warm_hits[0]
    lex, _ = lexical_score(q_tokens, f"{top.doc_title}\n{top.heading}\n{top.chunk_text}")
    expected_total = min(1.5, lex + heading_exact_boost(q_lower, top.doc_title, top.heading))
    assert top.score == pytest.approx(expected_total, abs=1e-6)

    # 撤销第 2 篇文献所属导入批次后，热态检索必须立即剔除该文献（零陈旧缓存泄漏）
    undo_batch(db, batch_ids[2])
    after_undo = retrieve_reference_chunks(db, doc_ids, query, limit=5)
    assert all(h.doc_id != doc_ids[2] for h in after_undo)


def test_card_chat_emits_verifiable_citations_and_structured_study_attach_preserves_isolation(
    auth_client: TestClient,
):
    db: Database = auth_client.app.state.db
    board = create_thinking_board(
        db,
        title="多文献精读与可溯源问答画板",
        body="研究 RadixAttention 前缀树缓存与 0.6B 网关门控协同。",
    )
    paper_content = (
        "# 1. 前缀树结构\n\n"
        "将已固化的历史对话检查点保存在基数树节点中，字节序列严禁改写。\n\n"
        "# 2. 命中率与复杂度公式\n\n"
        "树状前缀命中率满足 $$H_{\\text{prefix}} = \\frac{|\\text{prefix}(Q) \\cap T|}{|Q|}$$，当旁路未确认 RAG 混入系统提示词时命中率骤降。"
    )
    ing = find_or_ingest_document(
        db,
        title="RadixAttention 前缀缓存机制精读",
        content=paper_content,
        source_kind="paste",
    )
    doc_id = str(ing["doc_id"])

    attach_reference_to_node(
        db,
        diary_id=board["board_id"],
        node_id="n-root",
        doc_id=doc_id,
        role="attached_ref",
    )

    graph = {
        "nodes": [
            {
                "id": "n-root",
                "kind": "issue",
                "label": "前缀树缓存命中率受哪些因素影响？",
                "parent_id": None,
                "origin": "body",
                "stage": "committed",
                "ref_doc_ids": [doc_id],
            }
        ],
        "edges": [],
    }

    # 1) POST /api/thinking/card-chat 的 chat_meta 携带精确 citations 列表，偏移切片与原文逐字相等
    chat_res = auth_client.post(
        "/api/thinking/card-chat",
        json={
            "diary_id": board["board_id"],
            "target_node_id": "n-root",
            "question": "树状前缀命中率公式是什么？混入旁路 RAG 有什么隐患？",
            "body": board["body"],
            "graph": graph,
            "history": [],
            "seq": 1,
        },
    )
    assert chat_res.status_code == 200
    sse_events = _parse_sse_events(chat_res.text)
    meta_ev = next(payload for name, payload in sse_events if name == "chat_meta")
    assert meta_ev["chunk_hits"] >= 1
    assert len(meta_ev["citations"]) == meta_ev["chunk_hits"]
    first_cit = meta_ev["citations"][0]
    assert first_cit["doc_id"] == doc_id
    assert first_cit["doc_title"] == "RadixAttention 前缀缓存机制精读"
    assert paper_content[first_cit["char_start"] : first_cit["char_end"]].startswith(first_cit["snippet"][:30])

    # 2) POST /api/thinking/references/attach 支持直接提炼 formula / con 等四类知识卡，自动抽取 LaTeX 并严守防污染围栏
    quote = "树状前缀命中率满足 $$H_{\\text{prefix}} = \\frac{|\\text{prefix}(Q) \\cap T|}{|Q|}$$，当旁路未确认 RAG 混入系统提示词时命中率骤降。"
    q_start = paper_content.index(quote)
    q_end = q_start + len(quote)

    attach_res = auth_client.post(
        "/api/thinking/references/attach",
        json={
            "diary_id": board["board_id"],
            "parent_node_id": "n-root",
            "doc_id": doc_id,
            "create_source_node": True,
            "spawn_card_kind": "formula",
            "spawn_tag": "命中率公式",
            "anchor_quote": quote,
            "anchor_start": q_start,
            "anchor_end": q_end,
            "current_graph": graph,
            "diary_body_snapshot": board["body"],
            "auto_checkpoint": True,
        },
    )
    assert attach_res.status_code == 200, attach_res.text
    payload = attach_res.json()
    node_op = next(op for op in payload["ops"] if op["op"] == "upsert_node")
    assert node_op["kind"] == "formula"
    assert node_op["origin"] == "reference"
    assert node_op["personal_eligible"] is False
    assert "H_{\\text{prefix}}" in node_op["latex"]
    assert node_op["evidence"] == {
        "start": q_start,
        "end": q_end,
        "quote": quote,
        "source_type": "inbox_doc",
        "source_id": doc_id,
    }
    # 文献提炼卡绝不可通过个人数据集防污染围栏
    assert is_personal_eligible_node(node_op) is False
