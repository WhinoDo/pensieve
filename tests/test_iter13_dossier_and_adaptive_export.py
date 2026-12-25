"""迭代十三：出版级研究汇编报告（.dossier.md）、明暗自适应矢量 SVG、日记图谱全格式只读导出与线性复杂度汇编测试。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from server.main import create_app
from server.thinking_graph import synthesize_graph_to_markdown
from server.thinking_io import export_board_payload, render_board_svg


def _login_client(tmp_path: Path) -> tuple[TestClient, Any]:
    app = create_app(db_path=tmp_path / "iter13_export.db", auth_password="pw")
    client = TestClient(app)
    assert client.post("/api/login", json={"password": "pw"}).status_code == 200
    return client, app


def test_dossier_export_with_literature_footnotes_formulas_and_open_issues(tmp_path: Path) -> None:
    client, _app = _login_client(tmp_path)
    with client:
        doc_res = client.post(
            "/api/thinking/knowledge/quick-add",
            json={
                "title": "SGLang RadixAttention Paper",
                "content": "RadixAttention retains KV cache prefixes in an LRU radix tree.",
                "kb_mode": "sidecar",
            },
        )
        assert doc_res.status_code == 200
        doc_id = doc_res.json()["document"]["id"]

        board = client.post(
            "/api/thinking/boards",
            json={
                "title": "RadixAttention 缓存驱逐研究",
                "body": "核心议题：多分支并发下如何定量约束前缀缓存抖动？",
            },
        ).json()
        board_id = board["board_id"]

        graph = {
            "nodes": [
                {
                    "id": "n-root",
                    "kind": "issue",
                    "label": "多分支并发下如何定量约束前缀缓存抖动？",
                    "tag": "前缀缓存",
                    "stage": "committed",
                    "origin": "body",
                    "evidence": {
                        "start": 0,
                        "end": 24,
                        "quote": "核心议题：多分支并发下如何定量约束前缀缓存抖动？",
                    },
                },
                {
                    "id": "n-open-sub",
                    "kind": "issue",
                    "label": "跨 NUMA 节点迁移 KV 块时的带宽损耗阈值尚未标定",
                    "tag": "待解边界",
                    "parent_id": "n-root",
                    "stage": "committed",
                    "origin": "body",
                },
                {
                    "id": "n-pitfall",
                    "kind": "con",
                    "label": "高频改写历史系统提示词会导致整棵前缀树缓存瞬时失效",
                    "tag": "核心踩坑",
                    "dev_status": "pitfall",
                    "note": "server/thinking_graph.py:1240",
                    "parent_id": "n-root",
                    "stage": "committed",
                    "origin": "node_input",
                },
                {
                    "id": "n-conc",
                    "kind": "conclusion",
                    "label": "固定已固化检查点字节只读追加可将前缀命中率稳定在 92% 以上",
                    "tag": "架构结论",
                    "ai_review": "需确保旁路检索未获 Pin 确认前不拼入主上下文",
                    "parent_id": "n-root",
                    "stage": "committed",
                    "origin": "body",
                },
                {
                    "id": "n-form",
                    "kind": "formula",
                    "label": "有效首字延迟加速比",
                    "latex": r"S_{ttft} = \frac{L_{prefix} + L_{delta}}{L_{delta}}",
                    "parent_id": "n-conc",
                    "stage": "committed",
                    "origin": "body",
                },
                {
                    "id": "n-act",
                    "kind": "action",
                    "label": "补充前缀字节不变性回归断言",
                    "dev_status": "verified",
                    "parent_id": "n-conc",
                    "stage": "committed",
                    "origin": "node_input",
                },
                {
                    "id": "n-cand",
                    "kind": "option",
                    "label": "未确认候选：动态压缩历史块",
                    "parent_id": "n-root",
                    "stage": "candidate",
                    "origin": "ai_diverged",
                },
            ],
            "edges": [
                {"id": "e1", "from": "n-root", "to": "n-open-sub"},
                {"id": "e2", "from": "n-root", "to": "n-pitfall"},
                {"id": "e3", "from": "n-root", "to": "n-conc"},
                {"id": "e4", "from": "n-conc", "to": "n-form"},
                {"id": "e5", "from": "n-conc", "to": "n-act"},
            ],
        }
        assert (
            client.post(
                "/api/thinking/checkpoints",
                json={
                    "diary_id": board_id,
                    "diary_body_snapshot": board["body"],
                    "graph": graph,
                    "branch_name": "main",
                },
            ).status_code
            == 200
        )

        assert (
            client.post(
                "/api/thinking/references/attach",
                json={
                    "diary_id": board_id,
                    "node_id": "n-conc",
                    "doc_id": doc_id,
                    "role": "attached_ref",
                    "create_source_node": False,
                    "anchor_quote": "retains KV cache prefixes in an LRU radix tree",
                },
            ).status_code
            == 200
        )

        # 1. GET /api/thinking/boards/{board_id}/export?format=dossier
        res = client.get(
            f"/api/thinking/boards/{board_id}/export",
            params={"format": "dossier"},
        )
        assert res.status_code == 200
        assert ".dossier.md" in res.headers.get("content-disposition", "")
        dossier_md = res.text
        assert "## 一、核心结论与公式速览" in dossier_md
        assert "## 二、待闭环议题与行动清单" in dossier_md
        assert "## 三、完整论证与推导脉络" in dossier_md
        assert "参考文献 **1** 篇" in dossier_md
        assert "待闭环议题 **1** 项" in dossier_md
        assert "跨 NUMA 节点迁移 KV 块时的带宽损耗阈值尚未标定" in dossier_md
        assert r"S_{ttft} = \frac{L_{prefix} + L_{delta}}{L_{delta}}" in dossier_md
        assert "[^ref-1]: **《SGLang RadixAttention Paper》**（按需旁路）" in dossier_md
        assert "retains KV cache prefixes in an LRU radix tree" in dossier_md
        assert "[^ev-1]: 思考原文锚点 `[0..24)`" in dossier_md
        assert "未确认候选：动态压缩历史块" not in dossier_md

        # 2. 自适应明暗 SVG 导出（含 CSS 变量与 prefers-color-scheme:dark）
        svg_res = client.get(
            f"/api/thinking/boards/{board_id}/export",
            params={"format": "svg", "svg_theme": "adaptive"},
        )
        assert svg_res.status_code == 200
        assert 'data-ps-theme="adaptive"' in svg_res.text
        assert "@media(prefers-color-scheme:dark)" in svg_res.text
        assert "踩坑点" in svg_res.text

        # 3. POST /api/thinking/export 支持日记思考图谱（diary-YYYY-MM-DD）全格式无副作用导出
        diary_id = "diary-2026-12-25"
        assert (
            client.post(
                "/api/thinking/references/attach",
                json={
                    "diary_id": diary_id,
                    "node_id": "n-conc",
                    "doc_id": doc_id,
                    "role": "attached_ref",
                    "create_source_node": False,
                    "anchor_quote": "LRU radix tree",
                },
            ).status_code
            == 200
        )
        live_dossier = client.post(
            "/api/thinking/export",
            json={
                "format": "dossier",
                "diary_id": diary_id,
                "title": "2026-12-25 思考图谱",
                "body": "今日日记实时草稿",
                "graph": graph,
            },
        )
        assert live_dossier.status_code == 200
        assert "SGLang RadixAttention Paper" in live_dossier.text
        assert "LRU radix tree" in live_dossier.text

        live_mmd = client.post(
            "/api/thinking/export",
            json={
                "format": "mermaid",
                "diary_id": diary_id,
                "title": "2026-12-25 思考图谱",
                "body": "",
                "graph": graph,
                "direction": "LR",
            },
        )
        assert live_mmd.status_code == 200
        assert live_mmd.text.startswith("flowchart LR")


def test_svg_spatial_bucket_obstacle_routing_and_linear_synthesize() -> None:
    # 构造同行 3 节点：n1(x=0,y=0), n2(x=300,y=0 遮挡物), n3(x=600,y=0)，加 n1->n3 reference_link
    graph = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "起点议题", "x": 0, "y": 0, "stage": "committed"},
            {"id": "n2", "kind": "fact", "label": "中间遮挡卡片", "x": 300, "y": 0, "stage": "committed"},
            {"id": "n3", "kind": "conclusion", "label": "终点结论", "x": 600, "y": 0, "stage": "committed"},
        ],
        "edges": [
            {"id": "er", "from": "n1", "to": "n3", "relation": "佐证", "edge_kind": "reference_link"}
        ],
    }
    svg_str, width, height = render_board_svg(
        title="分带避障测试",
        graph=graph,
        svg_theme="adaptive",
    )
    assert width >= 860 and height >= 240
    assert 'stroke="#0284c7"' in svg_str
    assert 'data-ps-theme="adaptive"' in svg_str

    # 验证 synthesize_graph_to_markdown 在多层 source 隔离节点穿插下正确回溯最近个人祖先
    deep_graph = {
        "nodes": [
            {"id": "p-root", "kind": "issue", "label": "顶层个人核心议题", "parent_id": None, "origin": "body", "stage": "committed"},
            {"id": "s-1", "kind": "source", "label": "外部文献一", "parent_id": "p-root", "origin": "reference", "stage": "committed"},
            {"id": "s-2", "kind": "fact", "label": "未授权纯外部摘录", "parent_id": "s-1", "origin": "reference", "stage": "committed"},
            {"id": "p-leaf", "kind": "conclusion", "label": "本人消化后的最终判断", "parent_id": "s-2", "origin": "node_input", "stage": "committed"},
        ],
        "edges": [],
    }
    syn = synthesize_graph_to_markdown(deep_graph, include_reference_footnotes=True)
    assert syn["included_node_ids"] == ["p-root", "p-leaf"]
    assert syn["excluded_reference_count"] == 2
    assert "## 顶层个人核心议题" in syn["markdown"]
    assert "【判断】本人消化后的最终判断" in syn["markdown"]
    assert "外部文献一" in syn["markdown"]  # 仅作为末尾参考来源脚注出现，不混入正文主体

    # 验证 export_board_payload 支持 dossier 格式
    raw_bytes, mime, fname = export_board_payload(
        fmt="dossier",
        board_id="b-1",
        title="离线汇编测试",
        body="",
        graph=deep_graph,
    )
    assert mime.startswith("text/markdown")
    assert fname.endswith(".dossier.md")
    assert "本人消化后的最终判断" in raw_bytes.decode("utf-8")
