"""Iteration 20: 大型知识图谱多检查点零溢出页标量定位快路径与子树模块化拆分独立专题子画板测试。"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from server.inbox import find_or_ingest_document
from server.main import create_app
from server.memory.reference_store import attach_reference_to_node, list_node_references
from server.thinking_graph import (
    create_checkpoint,
    create_thinking_board,
    get_ancestor_chain,
    list_checkpoints,
    update_checkpoint_graph_in_place,
)


def test_zero_overflow_list_checkpoints_and_ancestor_chain_cache_coherence(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "ckpt_fast.db", auth_password="pw")
    app.state.job_worker.stop()
    try:
        db = app.state.db
        board = create_thinking_board(db, title="大型图谱检查点压测板", body="初始正文")
        bid = board["board_id"]
        c1 = create_checkpoint(
            db,
            diary_id=bid,
            parent_ckpt_id=None,
            diary_body_snapshot="第一版正文",
            graph={
                "nodes": [{"id": "n1", "kind": "issue", "label": "根议题", "parent_id": None}],
                "edges": [],
            },
        )
        c2 = create_checkpoint(
            db,
            diary_id=bid,
            parent_ckpt_id=c1["ckpt_id"],
            diary_body_snapshot="第二版正文",
            graph={
                "nodes": [
                    {"id": "n1", "kind": "issue", "label": "根议题", "parent_id": None},
                    {"id": "n2", "kind": "conclusion", "label": "阶段结论", "parent_id": "n1"},
                ],
                "edges": [{"id": "e1", "from": "n1", "to": "n2", "relation": "结论"}],
            },
        )

        # Warm both summary list and ancestor chain
        warm_list = list_checkpoints(db, bid, summary_only=True)
        assert len(warm_list) == 2
        assert warm_list[-1]["summary_only"] is False
        assert warm_list[-1]["node_count"] == 2

        warm_chain = get_ancestor_chain(db, c2["ckpt_id"])
        assert [c["ckpt_id"] for c in warm_chain] == [c1["ckpt_id"], c2["ckpt_id"]]

        # Trace SQL on warm reads: list_checkpoints does zero graph_json queries, and get_ancestor_chain executes 1 single CASE-guarded CTE!
        traced_list: list[str] = []
        db._conn.set_trace_callback(traced_list.append)
        _ = list_checkpoints(db, bid, summary_only=True)
        db._conn.set_trace_callback(None)
        list_selects = [s for s in traced_list if s.lstrip().upper().startswith(("SELECT", "WITH"))]
        assert all("graph_json" not in s for s in list_selects)

        traced_anc: list[str] = []
        db._conn.set_trace_callback(traced_anc.append)
        _ = get_ancestor_chain(db, c2["ckpt_id"])
        db._conn.set_trace_callback(None)
        anc_selects = [s for s in traced_anc if s.lstrip().upper().startswith(("SELECT", "WITH"))]
        assert len(anc_selects) == 1
        assert "CASE WHEN base.is_cached THEN NULL" in anc_selects[0]

        # Verify in-place checkpoint graph mutation immediately invalidates _CKPT_PAYLOAD_CACHE
        update_checkpoint_graph_in_place(
            db,
            c2["ckpt_id"],
            {
                "nodes": [
                    {"id": "n1", "kind": "issue", "label": "根议题", "parent_id": None},
                    {"id": "n2", "kind": "conclusion", "label": "阶段结论（已修订）", "parent_id": "n1"},
                    {"id": "n3", "kind": "action", "label": "新增验证步骤", "parent_id": "n2"},
                ],
                "edges": [
                    {"id": "e1", "from": "n1", "to": "n2", "relation": "结论"},
                    {"id": "e2", "from": "n2", "to": "n3", "relation": "行动"},
                ],
            },
        )
        after_mut_list = list_checkpoints(db, bid, summary_only=True)
        assert after_mut_list[-1]["node_count"] == 3
        after_mut_chain = get_ancestor_chain(db, c2["ckpt_id"])
        assert len(after_mut_chain[-1]["graph"]["nodes"]) == 3
    finally:
        app.state.db.close()


def test_split_subtree_to_board_preserves_emoji_evidence_references_fences_and_atlas_bridge(
    tmp_path: Path,
) -> None:
    app = create_app(db_path=tmp_path / "split_subtree.db", auth_password="pw")
    app.state.job_worker.stop()
    try:
        db = app.state.db
        client = TestClient(app)
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        doc = find_or_ingest_document(
            db,
            title="RadixAttention 前缀缓存形式化证明",
            content="第一章\n\n定理 1：树状前缀命中率 H = |prefix(Q) ∩ T| / |Q|，旁路未确认数据不得拼入根前缀。",
        )
        doc_id = doc["doc_id"]

        quote_emoji = "🧭 核心推导：树状前缀复用必须保持已固化检查点字节不变。"
        src_body = f"系统总纲说明。\n\n{quote_emoji}\n\n其余模块设计。"
        q_start = src_body.index(quote_emoji)
        q_end = q_start + len(quote_emoji)

        parent_board = create_thinking_board(db, title="全系统知识总图谱", body=src_body)
        p_bid = parent_board["board_id"]
        create_checkpoint(
            db,
            diary_id=p_bid,
            parent_ckpt_id=None,
            diary_body_snapshot=src_body,
            graph={
                "nodes": [
                    {"id": "root", "kind": "issue", "label": "全系统知识总图谱核心架构", "parent_id": None},
                    {
                        "id": "sub_topic",
                        "kind": "issue",
                        "label": "RadixAttention 前缀缓存专题",
                        "parent_id": "root",
                        "evidence": {"start": q_start, "end": q_end, "quote": quote_emoji},
                    },
                    {
                        "id": "sub_formula",
                        "kind": "formula",
                        "label": "树状前缀命中率公式",
                        "latex": "H = \\frac{|\\text{prefix}(Q) \\cap T|}{|Q|}",
                        "parent_id": "sub_topic",
                        "ref_doc_ids": [doc_id],
                    },
                    {
                        "id": "sub_cand",
                        "kind": "con",
                        "label": "旁路候选：未确认 RAG 不拼入主提示词",
                        "parent_id": "sub_topic",
                        "origin": "reference",
                        "stage": "candidate",
                        "personal_eligible": False,
                    },
                    {"id": "keep_branch", "kind": "fact", "label": "保留在父画板的独立模块", "parent_id": "root"},
                ],
                "edges": [
                    {"id": "e1", "from": "root", "to": "sub_topic", "relation": "子专题"},
                    {"id": "e2", "from": "sub_topic", "to": "sub_formula", "relation": "公式"},
                    {"id": "e3", "from": "sub_topic", "to": "sub_cand", "relation": "护栏"},
                    {"id": "e4", "from": "root", "to": "keep_branch", "relation": "模块"},
                ],
            },
        )
        attach_reference_to_node(
            db,
            diary_id=p_bid,
            node_id="sub_formula",
            doc_id=doc_id,
            role="attached_ref",
            anchor_quote="定理 1：树状前缀命中率",
            anchor_start=5,
            anchor_end=16,
        )

        # Snapshot personal tables before split to verify zero silent pollution
        diaries_before = db._conn.execute("SELECT COUNT(*) FROM diaries").fetchone()[0]
        items_before = db._conn.execute("SELECT COUNT(*) FROM dataset_items").fetchone()[0]
        routing_before = db._conn.execute("SELECT COUNT(*) FROM thinking_routing_cases").fetchone()[0]

        res = client.post(
            "/api/thinking/boards/split-subtree",
            json={
                "source_diary_id": p_bid,
                "root_node_id": "sub_topic",
                "title": "子画板：RadixAttention 前缀缓存深挖",
                "replace_with_portal": True,
            },
        )
        assert res.status_code == 201, res.text
        payload = res.json()
        assert payload["extracted_node_count"] == 3
        assert payload["compacted_descendant_count"] == 2
        assert payload["copied_reference_count"] == 1

        child_board = payload["child_board"]
        c_bid = child_board["board_id"]
        child_body = child_board["body"]
        child_nodes = {n["id"]: n for n in payload["child_checkpoint"]["graph"]["nodes"]}
        assert set(child_nodes.keys()) == {"sub_topic", "sub_formula", "sub_cand"}

        # 1) Root node on child board becomes top-level with back-portal link & re-anchored emoji evidence
        c_root = child_nodes["sub_topic"]
        assert c_root["parent_id"] is None
        assert f"[portal:source={p_bid}&focus=sub_topic]" in (c_root.get("note") or "")
        ev = c_root["evidence"]
        assert child_body[ev["start"] : ev["end"]] == quote_emoji

        # 2) Candidate fence & literature bindings preserved on child board
        assert child_nodes["sub_cand"]["stage"] == "candidate"
        assert child_nodes["sub_cand"]["personal_eligible"] is False
        cloned_refs = list_node_references(db, c_bid)
        assert len(cloned_refs) == 1
        assert cloned_refs[0]["doc_id"] == doc_id
        assert cloned_refs[0]["node_id"] == "sub_formula"

        # 3) Parent board compacted strict descendants into a committed portal card while keeping keep_branch
        src_nodes = {n["id"]: n for n in payload["source_checkpoint"]["graph"]["nodes"]}
        assert set(src_nodes.keys()) == {"root", "sub_topic", "keep_branch"}
        assert src_nodes["sub_topic"]["tag"] == "专题子板"
        assert f"[↗ 子画板 board:{c_bid}]" in (src_nodes["sub_topic"].get("note") or "")

        # 4) Zero pollution of personal diaries / dataset_items / thinking_routing_cases
        assert db._conn.execute("SELECT COUNT(*) FROM diaries").fetchone()[0] == diaries_before
        assert db._conn.execute("SELECT COUNT(*) FROM dataset_items").fetchone()[0] == items_before
        assert db._conn.execute("SELECT COUNT(*) FROM thinking_routing_cases").fetchone()[0] == routing_before

        # 5) Workspace Knowledge Atlas exposes a direct 'subboard' lineage bridge between parent and child boards
        atlas_res = client.get("/api/thinking/atlas")
        assert atlas_res.status_code == 200
        bridges = atlas_res.json()["bridges"]
        sub_bridges = [
            b
            for b in bridges
            if {b["source_hub_id"], b["target_hub_id"]} == {p_bid, c_bid}
        ]
        assert len(sub_bridges) == 1
        assert sub_bridges[0]["bridge_kind"] == "subboard"
    finally:
        app.state.db.close()
