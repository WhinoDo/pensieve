"""迭代十二：跨画板宏观知识谱系、文献共引网络、未闭环议题拓扑识别与日记图谱检索对齐测试。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from server.main import create_app


def _auth_client(tmp_path: Path) -> tuple[TestClient, Any]:
    app = create_app(db_path=tmp_path / "iter12_atlas.db", auth_password="test-password-123")
    client = TestClient(app)
    res = client.post("/api/login", json={"password": "test-password-123"})
    assert res.status_code == 200
    return client, app


def _make_graph(nodes: list[dict[str, Any]], edges: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "version": 1,
        "nodes": nodes,
        "edges": edges or [],
    }


def test_knowledge_atlas_co_citation_concepts_open_issues_and_cache(tmp_path: Path) -> None:
    client, app = _auth_client(tmp_path)
    with client:
        # 1. 添加两篇参考文献：doc_shared 被多张画板共引，doc_single 仅被单画板引用
        r_doc1 = client.post(
            "/api/thinking/knowledge/quick-add",
            json={
                "title": "SGLang RadixAttention Technical Paper",
                "content": "RadixAttention maintains a radix tree of KV cache prefixes across LLM calls and branches.",
                "kb_mode": "context",
            },
        )
        assert r_doc1.status_code == 200
        doc_shared = r_doc1.json()["document"]["id"]

        r_doc2 = client.post(
            "/api/thinking/knowledge/quick-add",
            json={
                "title": "SQLite WAL Snapshot Isolation Guide",
                "content": "WAL mode allows concurrent readers with deterministic read snapshots.",
                "kb_mode": "sidecar",
            },
        )
        assert r_doc2.status_code == 200
        doc_single = r_doc2.json()["document"]["id"]

        # 2. 创建画板 A（含 1 个未闭环 issue + 1 个已闭环 issue + 1 个公式）
        b_a = client.post(
            "/api/thinking/boards",
            json={"title": "SGLang 前缀缓存与分布式状态机推导", "body": "探索 RadixAttention 与状态机复制"},
        ).json()
        board_a = b_a["board_id"]

        graph_a = _make_graph(
            nodes=[
                {
                    "id": "n-issue-open",
                    "kind": "issue",
                    "label": "多分支回滚后如何防止 RadixAttention 缓存碎片化？",
                    "tag": "前缀树缓存",
                    "stage": "committed",
                    "origin": "body",
                },
                {
                    "id": "n-opt-only",
                    "kind": "option",
                    "label": "按 LRU 水位惰性裁剪冷分支叶节点",
                    "parent_id": "n-issue-open",
                    "stage": "committed",
                    "origin": "body",
                },
                {
                    "id": "n-issue-closed",
                    "kind": "issue",
                    "label": "前缀块字节是否允许原地改写？",
                    "tag": "状态机复制",
                    "stage": "committed",
                    "origin": "body",
                },
                {
                    "id": "n-conc-closed",
                    "kind": "conclusion",
                    "label": "已固化检查点字节严格只读追加，绝不原地改写",
                    "parent_id": "n-issue-closed",
                    "tag": "状态机复制",
                    "stage": "committed",
                    "origin": "body",
                },
                {
                    "id": "n-formula-hit",
                    "kind": "formula",
                    "label": "前缀复用加速比",
                    "latex": r"S = \frac{T_{prefill}}{T_{delta}}",
                    "parent_id": "n-conc-closed",
                    "stage": "committed",
                    "origin": "body",
                },
            ],
            edges=[
                {"id": "e1", "from": "n-issue-open", "to": "n-opt-only", "kind": "explores"},
                {"id": "e2", "from": "n-issue-closed", "to": "n-conc-closed", "kind": "resolves"},
            ],
        )
        r_ca = client.post(
            "/api/thinking/checkpoints",
            json={
                "diary_id": board_a,
                "diary_body_snapshot": "探索 RadixAttention 与状态机复制",
                "graph": graph_a,
                "branch_name": "main",
            },
        )
        assert r_ca.status_code == 200

        # 3. 创建画板 B（共引 doc_shared 并共享概念 RadixAttention / 状态机复制，同时引用 doc_single）
        b_b = client.post(
            "/api/thinking/boards",
            json={"title": "W7900D 双模型吞吐与状态机复制实验", "body": "压测 RadixAttention 命中率"},
        ).json()
        board_b = b_b["board_id"]

        graph_b = _make_graph(
            nodes=[
                {
                    "id": "n-b-issue",
                    "kind": "issue",
                    "label": "48GB 显存下如何兼顾 35B 主模型与 0.6B 门控及 RadixAttention？",
                    "tag": "前缀树缓存",
                    "stage": "committed",
                    "origin": "body",
                },
                {
                    "id": "n-b-action",
                    "kind": "action",
                    "label": "锁定主模型 mem-fraction 为 0.72 并验证离线回退",
                    "parent_id": "n-b-issue",
                    "tag": "状态机复制",
                    "stage": "committed",
                    "origin": "body",
                },
            ],
            edges=[{"id": "eb1", "from": "n-b-issue", "to": "n-b-action", "kind": "resolves"}],
        )
        assert (
            client.post(
                "/api/thinking/checkpoints",
                json={
                    "diary_id": board_b,
                    "diary_body_snapshot": "压测 RadixAttention 命中率",
                    "graph": graph_b,
                    "branch_name": "main",
                },
            ).status_code
            == 200
        )

        # 4. 为画板 A 与画板 B 同时挂载 doc_shared（形成跨画板共引！）
        assert (
            client.post(
                "/api/thinking/references/attach",
                json={
                    "diary_id": board_a,
                    "node_id": "n-issue-open",
                    "doc_id": doc_shared,
                    "role": "attached_ref",
                    "create_source_node": False,
                    "anchor_quote": "radix tree of KV cache prefixes",
                },
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/thinking/references/attach",
                json={
                    "diary_id": board_b,
                    "node_id": "n-b-action",
                    "doc_id": doc_shared,
                    "role": "attached_ref",
                    "create_source_node": False,
                    "anchor_quote": "prefixes across LLM calls",
                },
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/thinking/references/attach",
                json={
                    "diary_id": board_b,
                    "node_id": "n-b-action",
                    "doc_id": doc_single,
                    "role": "attached_ref",
                    "create_source_node": False,
                },
            ).status_code
            == 200
        )

        # 5. 创建一张当日草稿日记图谱 diary-2026-12-25（尚未落 diaries 正式表，验证跨画板谱系与全局检索均可识别）
        graph_diary = _make_graph(
            nodes=[
                {
                    "id": "n-diary-card",
                    "kind": "conclusion",
                    "label": "日记草稿图谱中的 RadixAttention 灵感沉淀卡片",
                    "tag": "前缀树缓存",
                    "stage": "committed",
                    "origin": "body",
                }
            ]
        )
        assert (
            client.post(
                "/api/thinking/checkpoints",
                json={
                    "diary_id": "diary-2026-12-25",
                    "diary_body_snapshot": "今日思考草稿",
                    "graph": graph_diary,
                    "branch_name": "main",
                },
            ).status_code
            == 200
        )

        # 6. 验证 /api/thinking/workspace-search 能命中 diary-2026-12-25 中的语义卡片
        ws_res = client.get(
            "/api/thinking/workspace-search",
            params={"q": "灵感沉淀卡片", "scope": "cards"},
        )
        assert ws_res.status_code == 200
        ws_hits = ws_res.json()["hits"]
        assert any(
            h["kind"] == "card"
            and h["diary_date"] == "2026-12-25"
            and h["node_id"] == "n-diary-card"
            and "date=2026-12-25" in h["route"]
            for h in ws_hits
        )

        # 7. 请求宏观知识谱系 /api/thinking/atlas（冷启动 + 热缓存一致性）
        atlas_cold = client.get("/api/thinking/atlas")
        assert atlas_cold.status_code == 200
        data = atlas_cold.json()
        atlas_warm = client.get("/api/thinking/atlas").json()
        assert data == atlas_warm

        summary = data["summary"]
        assert summary["total_hubs"] == 3
        assert summary["board_hubs"] == 2
        assert summary["diary_hubs"] == 1
        assert summary["cited_doc_count"] == 2
        assert summary["co_cited_doc_count"] == 1
        assert summary["total_open_issues"] == 1  # 仅画板 A 的 n-issue-open 未闭环，n-issue-closed 与 n-b-issue 均已闭环
        assert summary["total_formulas"] == 1
        assert summary["bridge_edge_count"] >= 2

        hub_map = {h["hub_id"]: h for h in data["hubs"]}
        assert hub_map[board_a]["open_issue_count"] == 1
        assert hub_map[board_a]["issue_count"] == 2
        assert hub_map[board_a]["formula_count"] == 1
        assert hub_map[board_b]["open_issue_count"] == 0
        assert "diary:2026-12-25" in hub_map

        # 校验精选高亮卡片包含一键下钻 focus_node 路由
        hl_open = next(h for h in hub_map[board_a]["highlights"] if h["node_id"] == "n-issue-open")
        assert hl_open["is_open_issue"] is True
        assert f"board={board_a}" in hl_open["route"]
        assert "focus_node=n-issue-open" in hl_open["route"]

        # 校验共引文献节点与跨画板混合桥接边
        co_doc = next(d for d in data["documents"] if d["doc_id"] == doc_shared)
        assert co_doc["is_co_cited"] is True
        assert co_doc["cited_hub_count"] == 2
        assert {c["hub_id"] for c in co_doc["citations"]} == {board_a, board_b}

        ab_bridge = next(
            b
            for b in data["bridges"]
            if {b["source_hub_id"], b["target_hub_id"]} == {board_a, board_b}
        )
        assert ab_bridge["bridge_kind"] == "hybrid"
        assert doc_shared in ab_bridge["shared_doc_ids"]
        assert "RadixAttention" in ab_bridge["shared_concepts"]
        assert "状态机复制" in ab_bridge["shared_concepts"]

        # 8. 验证撤回（withdrawn=1）日记图谱严格不泄漏至谱系与全局卡片检索
        db = app.state.db
        w_diary = db.insert_diary("2026-12-20", "待撤回历史日记")
        assert (
            client.post(
                "/api/thinking/checkpoints",
                json={
                    "diary_id": "diary-2026-12-20",
                    "diary_body_snapshot": "涉撤回测试",
                    "graph": _make_graph(
                        [
                            {
                                "id": "n-withdrawn-secret",
                                "kind": "conclusion",
                                "label": "撤回后绝不应暴露的私密结论卡片",
                                "stage": "committed",
                            }
                        ]
                    ),
                    "branch_name": "main",
                },
            ).status_code
            == 200
        )
        w_res = client.post(
            f"/api/diaries/{w_diary['id']}/withdraw",
            json={"expected_version": w_diary.get("version", 1)},
        )
        assert w_res.status_code == 200

        after_withdraw = client.get("/api/thinking/atlas").json()
        assert all(h["diary_date"] != "2026-12-20" for h in after_withdraw["hubs"])
        ws_secret = client.get(
            "/api/thinking/workspace-search",
            params={"q": "绝不应暴露的私密结论卡片", "scope": "cards"},
        ).json()["hits"]
        assert ws_secret == []

        # 9. 删除画板 B 后，共引文献计数即时降为 1，缓存失效一致
        assert client.delete(f"/api/thinking/boards/{board_b}").status_code == 200
        after_del = client.get("/api/thinking/atlas").json()
        assert after_del["summary"]["board_hubs"] == 1
        assert after_del["summary"]["co_cited_doc_count"] == 0
