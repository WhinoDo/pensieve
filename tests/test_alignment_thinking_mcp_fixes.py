"""思考图谱、MCP 与后端工具链对齐修复回归测试（V01–V05, V07, V09, V10, V19, V20, V22, V23）。

所有用例仅使用隔离临时目录与合成夹具，绝不触碰真实 data/ 或 local/pensieve.db。
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from server.backup import full_backup, restore_backup
from server.db import Database
from server.main import create_app
from server.mcp_registry import MCP_TOOLS as REGISTRY_MCP_TOOLS
from server.plugins.writing import DiaryStateBody
from server.thinking_graph import (
    MAX_AI_REVIEW_CHARS,
    MAX_EDGE_RELATION_CHARS,
    MAX_LABEL_CHARS,
    MAX_LATEX_CHARS,
    MAX_NOTE_CHARS,
    MockThinkingEngine,
    ThinkingCheckpointError,
    ThinkingEngineBundle,
    VALID_THINKING_TOPOLOGIES,
    apply_graph_op,
    build_card_chat_messages,
    create_checkpoint,
    normalize_graph_state,
)
from server.thinking_io import export_board_payload, import_markdown
from server.thinking_service import GraphStateModel
from tools.pensieve_lite_store import LiteBoardStore, apply_lite_graph_op

ROOT = Path(__file__).resolve().parent.parent


def _load_bridge_module():
    spec = importlib.util.spec_from_file_location("pensieve_agent_test_mod", ROOT / "tools" / "pensieve_agent.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_app_client(tmp_path: Path):
    app = create_app(db_path=tmp_path / "alignment.db", auth_password="pw")
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=MockThinkingEngine(),
        stream_client=MockThinkingEngine(),
        rag_retriever_factory=lambda _db: SimpleNamespace(retrieve=lambda *_a, **_k: [], embedder=None),
    )
    client = TestClient(app)
    client.__enter__()
    app.state.job_worker.stop()
    assert client.post("/api/login", json={"password": "pw"}).status_code == 200
    tok = client.post("/api/agent-tokens", json={"label": "AlignTest", "scopes": ["read", "write", "ai"]})
    assert tok.status_code == 201, tok.text
    headers = {"Authorization": f"Bearer {tok.json()['raw_token']}"}
    return app, client, headers


# ── V01：单一权威字段长度上限契约与防 graph_json 中毒 ─────────────────────────


def test_v01_import_long_note_and_ai_review_roundtrip_without_422(tmp_path: Path):
    """导入含 >400 字 note 与 >280 字 ai_review 的画板后，所有强校验接口均不报 422。"""
    app, client, headers = _make_app_client(tmp_path)
    try:
        long_note = "背景补充：" + ("A" * 1200)
        long_review = "深度审视：" + ("B" * 900)
        md_text = (
            "# [议题] 超长备注防中毒验证\n\n"
            "## [结论] 统一长度上限契约\n"
            f"> AI 评价：{long_review}\n"
            "```\n"
            f"{long_note}\n"
            "```\n"
        )
        imp = client.post(
            "/api/thinking/boards/import",
            json={"filename": "long-notes.md", "content_text": md_text},
        )
        assert imp.status_code == 201, imp.text
        board_id = imp.json()["board"]["board_id"]

        ckpts_resp = client.get("/api/thinking/checkpoints", params={"diary_id": board_id})
        assert ckpts_resp.status_code == 200, ckpts_resp.text
        graph = ckpts_resp.json()["checkpoints"][-1]["graph"]

        # 完整保留导入的 1200 字备注与 900 字 AI 评价，且 100% 通过 GraphStateModel
        validated = GraphStateModel.model_validate(graph)
        concl = next(n for n in validated.nodes if n.kind == "conclusion")
        assert concl.note is not None and len(concl.note) > 1000
        assert concl.ai_review is not None and len(concl.ai_review) > 800

        # 回传到强校验接口（synthesize / checkpoints）均成功，不触发 422
        synth = client.post("/api/thinking/synthesize", json={"graph": graph})
        assert synth.status_code == 200, synth.text
        saved_ckpt = client.post(
            "/api/thinking/checkpoints",
            json={"diary_id": board_id, "graph": graph, "diary_body_snapshot": ""},
        )
        assert saved_ckpt.status_code == 200, saved_ckpt.text

        # push-cards 超出权威上限（note > 8000 / ai_review > 2000 / label > 240 / latex > 600 / relation > 40）自动安全截断
        pushed = client.post(
            "/api/agent/v1/boards/push-cards",
            headers=headers,
            json={
                "board_id": board_id,
                "ops": [
                    {
                        "op": "upsert_node",
                        "id": "over_root",
                        "kind": "conclusion",
                        "label": "L" * 500,
                        "parent_id": None,
                        "note": "N" * 10_000,
                        "ai_review": "R" * 3_000,
                    },
                    {
                        "op": "upsert_node",
                        "id": "over_formula",
                        "kind": "formula",
                        "label": "F" * 300,
                        "parent_id": "over_root",
                        "latex": "x+" * 500,
                    },
                    {
                        "op": "upsert_edge",
                        "id": "e_over",
                        "from": "over_root",
                        "to": "over_formula",
                        "relation": "关系" * 40,
                    },
                ],
            },
        )
        assert pushed.status_code == 200, pushed.text
        pushed_graph = pushed.json()["graph"]
        validated_pushed = GraphStateModel.model_validate(pushed_graph)
        by_id = {n.id: n for n in validated_pushed.nodes}
        assert len(by_id["over_root"].label) == MAX_LABEL_CHARS
        assert len(by_id["over_root"].note or "") == MAX_NOTE_CHARS
        assert len(by_id["over_root"].ai_review or "") == MAX_AI_REVIEW_CHARS
        assert len(by_id["over_formula"].latex or "") <= MAX_LATEX_CHARS
        edge_over = next(e for e in validated_pushed.edges if e.id == "e_over")
        assert len(edge_over.relation) == MAX_EDGE_RELATION_CHARS
        assert client.post("/api/thinking/synthesize", json={"graph": pushed_graph}).status_code == 200
    finally:
        client.__exit__(None, None, None)


def test_v01_v02_lite_store_and_legacy_dirty_db_self_heal(tmp_path: Path):
    """Lite 副库与历史脏库读出图谱均自动裁剪长度与规范非法枚举，保证通过 GraphStateModel。"""
    store = LiteBoardStore(tmp_path / "lite.db")
    saved = store.push_cards(
        title="离线脏输入兜底",
        ops=[
            {
                "op": "upsert_node",
                "id": "l1",
                "kind": "summary",
                "origin": "external_plugin",
                "stage": "idea",
                "label": "标" * 300,
                "note": "注" * 9000,
                "ai_review": "评" * 2500,
                "latex": "a+" * 400,
            }
        ],
    )
    lite_graph = saved["graph"]
    validated_lite = GraphStateModel.model_validate(lite_graph)
    node = validated_lite.nodes[0]
    assert node.kind == "fact"
    assert node.origin == "node_input"
    assert node.stage == "committed"
    assert len(node.label) == MAX_LABEL_CHARS
    assert len(node.note or "") == MAX_NOTE_CHARS
    assert len(node.ai_review or "") == MAX_AI_REVIEW_CHARS
    assert len(node.latex or "") == MAX_LATEX_CHARS

    # 历史脏库直接写库场景：GET /api/thinking/checkpoints 读出即自动自愈
    app, client, _headers = _make_app_client(tmp_path / "dirty")
    try:
        board_id = client.post("/api/thinking/boards", json={"title": "历史脏库", "body": ""}).json()["board_id"]
        dirty_graph = {
            "nodes": [
                {
                    "id": "dirty1",
                    "kind": "question",
                    "origin": "legacy_bad",
                    "stage": "idea",
                    "label": "旧" * 400,
                    "parent_id": None,
                    "note": "长" * 9500,
                    "ai_review": "评" * 3500,
                    "x": float("nan"),
                }
            ],
            "edges": [{"id": "e1", "from": "dirty1", "to": "dirty1", "relation": "关" * 80, "edge_kind": "unknown"}],
        }
        app.state.db._conn.execute(
            """
            INSERT INTO thought_checkpoints(
                ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                diary_body_snapshot, graph_json, pinned_rag_json, prefix_pinned_rag_json,
                archive_note, metrics_json, profile_snapshot, trigger_kind, focus_node_id, logical_seq, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "ckpt-dirty-1",
                board_id,
                None,
                "main",
                "active",
                "",
                json.dumps(dirty_graph, ensure_ascii=False, allow_nan=True),
                "[]",
                "[]",
                None,
                "{}",
                None,
                "manual",
                None,
                1,
                "2026-12-24T00:00:00Z",
            ),
        )
        app.state.db._conn.commit()

        resp = client.get("/api/thinking/checkpoints", params={"diary_id": board_id})
        assert resp.status_code == 200, resp.text
        healed = resp.json()["checkpoints"][0]["graph"]
        validated_healed = GraphStateModel.model_validate(healed)
        n0 = validated_healed.nodes[0]
        assert n0.kind == "fact"
        assert n0.origin == "body"
        assert n0.stage == "committed"
        assert n0.x is None
        assert len(n0.note or "") == MAX_NOTE_CHARS
        assert len(n0.ai_review or "") == MAX_AI_REVIEW_CHARS
        assert client.post("/api/thinking/synthesize", json={"graph": healed}).status_code == 200
    finally:
        client.__exit__(None, None, None)


# ── V02：agent_push_cards 显式非法枚举拒绝 422 ─────────────────────────────────


@pytest.mark.parametrize(
    ("bad_field", "bad_value"),
    [
        ("kind", "summary"),
        ("kind", "question"),
        ("kind", ""),
        ("origin", "external"),
        ("stage", "idea"),
    ],
)
def test_v02_agent_push_cards_rejects_invalid_enums_atomically(tmp_path: Path, bad_field: str, bad_value: str):
    app, client, headers = _make_app_client(tmp_path)
    try:
        before_boards = client.get("/api/thinking/boards").json()["boards"]
        resp = client.post(
            "/api/agent/v1/boards/push-cards",
            headers=headers,
            json={
                "title": "不应落库",
                "ops": [
                    {
                        "op": "upsert_node",
                        "id": "n1",
                        "label": "非法枚举测试",
                        bad_field: bad_value,
                    }
                ],
            },
        )
        assert resp.status_code == 422, resp.text
        # 校验在建板前执行，不产生孤儿画板
        after_boards = client.get("/api/thinking/boards").json()["boards"]
        assert len(after_boards) == len(before_boards)
    finally:
        client.__exit__(None, None, None)


def test_v02_normalize_and_apply_op_fallback_enums():
    normalized = normalize_graph_state(
        {
            "nodes": [
                {"id": "n1", "kind": "note", "label": "坏枚举", "parent_id": None, "origin": "web", "stage": "idea"},
                {"id": "s1", "kind": "source", "label": "文献", "parent_id": "n1", "origin": "bad_src", "stage": "draft"},
            ],
            "edges": [],
        }
    )
    by_id = {n["id"]: n for n in normalized["nodes"]}
    assert by_id["n1"]["kind"] == "fact"
    assert by_id["n1"]["origin"] == "body"
    assert by_id["n1"]["stage"] == "committed"
    assert by_id["s1"]["origin"] == "reference"
    assert by_id["s1"]["stage"] == "committed"

    applied = apply_graph_op(
        {"nodes": [], "edges": []},
        {"op": "upsert_node", "id": "a1", "kind": "unknown_kind", "label": "测试", "origin": "bad", "stage": "idea"},
    )
    assert applied["nodes"][0]["kind"] == "fact"
    assert applied["nodes"][0]["origin"] == "body"
    assert applied["nodes"][0]["stage"] == "committed"

    lite_applied = apply_lite_graph_op(
        {"nodes": [], "edges": []},
        {"op": "upsert_node", "id": "a2", "kind": "unknown_kind", "label": "测试", "origin": "bad", "stage": "idea"},
    )
    assert lite_applied["nodes"][0]["kind"] == "fact"
    assert lite_applied["nodes"][0]["origin"] == "node_input"
    assert lite_applied["nodes"][0]["stage"] == "committed"


# ── V03：pensieve_app_save_graph 保留 pinned/x/y 且支持 >200 ops ───────────────


def test_v03_apply_graph_op_and_app_save_graph_preserve_pins_and_large_graph(tmp_path: Path):
    # 1. apply_graph_op 显式写入 pinned/x/y，未传时继承，显式 pinned=False 解锁清除旧坐标
    g1 = apply_graph_op(
        {"nodes": [], "edges": []},
        {"op": "upsert_node", "id": "n1", "kind": "issue", "label": "根节点", "pinned": True, "x": 120.5, "y": 240},
    )
    assert g1["nodes"][0]["pinned"] is True
    assert g1["nodes"][0]["x"] == 120.5
    assert g1["nodes"][0]["y"] == 240.0

    g2 = apply_graph_op(
        g1,
        {"op": "upsert_node", "id": "n1", "kind": "issue", "label": "根节点更新"},
    )
    assert g2["nodes"][0]["pinned"] is True
    assert g2["nodes"][0]["x"] == 120.5
    assert g2["nodes"][0]["y"] == 240.0

    g3 = apply_graph_op(
        g2,
        {"op": "upsert_node", "id": "n1", "kind": "issue", "label": "根节点解锁", "pinned": False},
    )
    assert g3["nodes"][0]["pinned"] is False
    assert "x" not in g3["nodes"][0] and "y" not in g3["nodes"][0]

    # 2. MCP pensieve_app_save_graph 超过 200 ops（150 节点 + 149 边 = 299 项）且保留坐标
    app, client, headers = _make_app_client(tmp_path)
    try:
        nodes = [
            {
                "id": f"n{i}",
                "kind": "issue" if i == 0 else "fact",
                "label": f"节点 {i}",
                "parent_id": None if i == 0 else "n0",
                "pinned": i < 3,
                **({"x": float(i * 100), "y": float(i * 50)} if i < 3 else {}),
            }
            for i in range(150)
        ]
        edges = [
            {"id": f"e_0_{i}", "from": "n0", "to": f"n{i}", "relation": "展开", "edge_kind": "tree"}
            for i in range(1, 150)
        ]
        mcp_resp = client.post(
            "/api/agent/v1/mcp/call",
            headers=headers,
            json={
                "name": "pensieve_app_save_graph",
                "arguments": {"title": "大图画板", "body": "", "graph": {"nodes": nodes, "edges": edges}},
            },
        )
        assert mcp_resp.status_code == 200, mcp_resp.text
        body = mcp_resp.json()
        assert body["ok"] is True and body["is_error"] is False
        sc = body["structured_content"]
        assert len(sc["graph"]["nodes"]) == 150
        assert len(sc["graph"]["edges"]) == 149
        board_id = sc["board"]["board_id"]

        # 读回验证拖拽坐标完整留存
        readback = client.get(f"/api/agent/v1/boards/{board_id}", headers=headers)
        assert readback.status_code == 200, readback.text
        rb_nodes = {n["id"]: n for n in readback.json()["graph"]["nodes"]}
        assert rb_nodes["n1"]["pinned"] is True
        assert rb_nodes["n1"]["x"] == 100.0
        assert rb_nodes["n1"]["y"] == 50.0

        # push-cards 本身也支持 >200 ops 并保留坐标
        ops = [{"op": "upsert_node", **n} for n in nodes[:110]] + [
            {"op": "upsert_edge", **e} for e in edges[:109]
        ]
        assert len(ops) == 219
        push_resp = client.post(
            "/api/agent/v1/boards/push-cards",
            headers=headers,
            json={"board_id": board_id, "replace_graph": True, "ops": ops},
        )
        assert push_resp.status_code == 200, push_resp.text
        pushed_by_id = {n["id"]: n for n in push_resp.json()["graph"]["nodes"]}
        assert pushed_by_id["n2"]["pinned"] is True
        assert pushed_by_id["n2"]["x"] == 200.0
        assert pushed_by_id["n2"]["y"] == 100.0
    finally:
        client.__exit__(None, None, None)


# ── V04：_UI_BOARD_META 3 个工具返回结构与 MCP UI 对齐 ─────────────────────────


def test_v04_ui_board_meta_tools_return_graph_board_and_checkpoint_id(tmp_path: Path, monkeypatch):
    app, client, headers = _make_app_client(tmp_path)
    try:
        # 1) upsert_board 新建 + 推卡 + 再次 upsert_board（追加正文必须携带最新 graph & checkpoint_id）
        c_res = client.post(
            "/api/agent/v1/mcp/call",
            headers=headers,
            json={"name": "pensieve_upsert_board", "arguments": {"title": "对齐画板", "body": "讨论是否需要迁移数据库？"}},
        )
        assert c_res.status_code == 200, c_res.text
        c_sc = c_res.json()["structured_content"]
        assert c_sc["created"] is True
        assert c_sc["graph"] == {"nodes": [], "edges": []}
        assert c_sc["checkpoint_id"] is None
        board_id = c_sc["board"]["board_id"]

        p_res = client.post(
            "/api/agent/v1/boards/push-cards",
            headers=headers,
            json={
                "board_id": board_id,
                "ops": [{"op": "upsert_node", "id": "root_1", "kind": "issue", "label": "是否迁移数据库", "parent_id": None}],
            },
        )
        assert p_res.status_code == 200, p_res.text
        ckpt_id = p_res.json()["checkpoint_id"]

        u_res = client.post(
            "/api/agent/v1/mcp/call",
            headers=headers,
            json={"name": "pensieve_upsert_board", "arguments": {"board_id": board_id, "body": "补充成本评估。"}},
        )
        assert u_res.status_code == 200, u_res.text
        u_sc = u_res.json()["structured_content"]
        assert u_sc["created"] is False
        assert u_sc["board"]["board_id"] == board_id
        assert u_sc["checkpoint_id"] == ckpt_id
        assert len(u_sc["graph"]["nodes"]) == 1
        assert u_sc["graph"]["nodes"][0]["id"] == "root_1"

        # 2) generate_cards 附带 graph / board / checkpoint_id / mode 且保留 nodes/edges/ckpt_id
        g_res = client.post(
            "/api/agent/v1/mcp/call",
            headers=headers,
            json={
                "name": "pensieve_generate_cards",
                "arguments": {
                    "board_id": board_id,
                    "persist_board_id": board_id,
                    "text": "我们应该选方案 A 还是方案 B？方案 A 延迟低但成本高，方案 B 易维护。",
                },
            },
        )
        assert g_res.status_code == 200, g_res.text
        g_sc = g_res.json()["structured_content"]
        assert g_sc["mode"] == "desktop"
        assert g_sc["board"]["board_id"] == board_id
        assert g_sc["checkpoint_id"] == g_sc["ckpt_id"]
        assert g_sc["graph"]["nodes"] == g_sc["nodes"]
        assert g_sc["graph"]["edges"] == g_sc["edges"]
        assert len(g_sc["graph"]["nodes"]) >= 1

        # 3) diverge_card 附带 graph / board / checkpoint_id / mode 且保留 added_nodes/nodes/edges/ckpt_id
        target_id = g_sc["graph"]["nodes"][0]["id"]
        d_res = client.post(
            "/api/agent/v1/mcp/call",
            headers=headers,
            json={
                "name": "pensieve_diverge_card",
                "arguments": {
                    "board_id": board_id,
                    "target_node_id": target_id,
                    "prompt": "分析主要风险",
                    "persist": True,
                },
            },
        )
        assert d_res.status_code == 200, d_res.text
        d_sc = d_res.json()["structured_content"]
        assert d_sc["mode"] == "desktop"
        assert d_sc["board"]["board_id"] == board_id
        assert d_sc["checkpoint_id"] == d_sc["ckpt_id"]
        assert d_sc["graph"]["nodes"] == d_sc["nodes"]
        assert d_sc["graph"]["edges"] == d_sc["edges"]
        assert len(d_sc["added_nodes"]) >= 1

        # 4) 桥接回退路径 _dispatch_tool 对旧后端缺 graph 的响应自动补齐
        bridge = _load_bridge_module()
        monkeypatch.setattr(bridge, "_can_reach_desktop_api", lambda: True)

        def _fake_api(method: str, path: str, body=None, **_kwargs):
            if path == "/api/agent/v1/boards/upsert":
                return {"ok": True, "created": False, "mode": "append", "board": {"board_id": "board-legacy", "title": "旧版"}}
            if path == "/api/agent/v1/boards/board-legacy":
                return {"ok": True, "active_ckpt_id": "ckpt-old", "graph": {"nodes": [{"id": "x1"}], "edges": []}}
            if path == "/api/agent/v1/thinking/generate-cards":
                return {"ok": True, "ckpt_id": "ckpt-gen", "nodes": [{"id": "g1"}], "edges": []}
            if path == "/api/agent/v1/thinking/diverge-card":
                return {"ok": True, "ckpt_id": "ckpt-div", "nodes": [{"id": "d1"}], "edges": []}
            raise AssertionError(f"unexpected call: {method} {path}")

        monkeypatch.setattr(bridge, "call_agent_api", _fake_api)
        up = bridge._dispatch_tool("pensieve_upsert_board", {"board_id": "board-legacy", "body": "hi"})
        assert up["graph"]["nodes"][0]["id"] == "x1"
        assert up["checkpoint_id"] == "ckpt-old"
        gen = bridge._dispatch_tool("pensieve_generate_cards", {"text": "hi"})
        assert gen["graph"] == {"nodes": [{"id": "g1"}], "edges": []}
        assert gen["checkpoint_id"] == "ckpt-gen"
        div = bridge._dispatch_tool("pensieve_diverge_card", {"target_node_id": "d1"})
        assert div["graph"] == {"nodes": [{"id": "d1"}], "edges": []}
        assert div["checkpoint_id"] == "ckpt-div"
    finally:
        client.__exit__(None, None, None)


# ── V05：topology_override Schema 与后端 ThinkingTopology 严格对齐 ──────────────


def test_v05_topology_override_schema_matches_backend(tmp_path: Path):
    expected_enum = [
        "concept_hierarchy",
        "causal_derivation",
        "tradeoff_decision",
        "action_breakdown",
        "free_reflection",
    ]
    assert set(expected_enum) == set(VALID_THINKING_TOPOLOGIES)

    bridge = _load_bridge_module()
    for tool_list in (REGISTRY_MCP_TOOLS, bridge.MCP_TOOLS):
        gen_tool = next(t for t in tool_list if t["name"] == "pensieve_generate_cards")
        topo_prop = gen_tool["inputSchema"]["properties"]["topology_override"]
        assert topo_prop["enum"] == expected_enum
        for legacy_bad in ("decision_matrix", "action_plan", "problem_diagnosis"):
            assert legacy_bad not in topo_prop["description"]

    app, client, headers = _make_app_client(tmp_path)
    try:
        ok_resp = client.post(
            "/api/agent/v1/mcp/call",
            headers=headers,
            json={
                "name": "pensieve_generate_cards",
                "arguments": {"text": "分析因果链路：因为缓存失效，所以延迟升高。", "topology_override": "causal_derivation"},
            },
        )
        assert ok_resp.status_code == 200, ok_resp.text
        bad_resp = client.post(
            "/api/agent/v1/mcp/call",
            headers=headers,
            json={
                "name": "pensieve_generate_cards",
                "arguments": {"text": "测试", "topology_override": "decision_matrix"},
            },
        )
        assert bad_resp.status_code == 422
    finally:
        client.__exit__(None, None, None)


# ── V07：build_card_chat_messages 包含 formula.latex ────────────────────────────


def test_v07_build_card_chat_messages_includes_formula_latex():
    latex = r"\operatorname{softmax}\left(\frac{QK^T}{\sqrt{d_k}}\right)V"
    child_latex = r"\operatorname{Var}(q \cdot k) = d_k"
    graph = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "注意力机制", "parent_id": None},
            {"id": "n2", "kind": "formula", "label": "缩放点积注意力", "parent_id": "n1", "latex": f"$${latex}$$"},
            {"id": "n3", "kind": "formula", "label": "方差推导", "parent_id": "n2", "latex": child_latex},
        ],
        "edges": [
            {"id": "e1", "from": "n1", "to": "n2", "relation": "公式"},
            {"id": "e2", "from": "n2", "to": "n3", "relation": "推导"},
        ],
    }
    messages = build_card_chat_messages(
        graph=graph,
        target_node_id="n2",
        question="为什么这里要除以根号 d_k？",
    )
    user_msg = messages[-1]["content"]
    assert f"公式 LaTeX：$${latex}$$" in user_msg
    assert child_latex in user_msg


# ── V09：review.py 批量审核解包对象型 detail ───────────────────────────────────


def test_v09_batch_review_unpacks_dict_http_exception_detail(tmp_path: Path):
    app, client, _headers = _make_app_client(tmp_path)
    try:
        db = app.state.db
        diary = db.insert_diary("2026-12-20", "我平时喜欢早起写代码。")
        rev = db.create_revision(diary["id"], "我平时喜欢早起写代码。", template_version="freeform/1")
        db.insert_candidates(
            rev["id"],
            [
                {
                    "id": "cand-v09-1",
                    "kind": "fact",
                    "statement_type": "explicit_statement",
                    "payload": {"statement": "平时喜欢早起写代码"},
                    "evidence": [{"quote": "我平时喜欢早起写代码。", "span": [0, 11]}],
                    "review_status": "proposed",
                }
            ],
        )
        # 传入错误版本号，触发 HTTPException(409, detail={"code": ..., "message": ..., "current_version": ...})
        resp = client.post(
            "/api/candidates/batch-review",
            json={
                "action": "approve",
                "candidate_ids": ["cand-v09-1"],
                "items": [{"id": "cand-v09-1", "expected_entity_version": 99}],
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["errors"] == 1
        reason = data["failed"][0]["reason"]
        assert "{" not in reason and "current_version" not in reason
        assert len(reason.strip()) > 0
    finally:
        client.__exit__(None, None, None)


# ── V10：create_checkpoint 与 DiaryStateBody 清洗/拦截 \0 并通过备份恢复 ─────────


def test_v10_create_checkpoint_and_diary_state_nul_protection_with_backup(tmp_path: Path):
    db = Database(tmp_path / "v10.db")
    try:
        diary = db.insert_diary("2026-12-21", "备份恢复验证")
        # diary_id 含 \0 明确拒绝
        with pytest.raises(ThinkingCheckpointError):
            create_checkpoint(
                db,
                diary_id="diary\0bad",
                parent_ckpt_id=None,
                diary_body_snapshot="正文",
                graph={"nodes": [], "edges": []},
            )
        # parent_ckpt_id 含 \0 明确拒绝
        with pytest.raises(ThinkingCheckpointError):
            create_checkpoint(
                db,
                diary_id=diary["id"],
                parent_ckpt_id="ckpt\0bad",
                diary_body_snapshot="正文",
                graph={"nodes": [], "edges": []},
            )
        # branch_name 与 focus_node_id 中的 \0 被清洗
        ckpt = create_checkpoint(
            db,
            diary_id=diary["id"],
            parent_ckpt_id=None,
            diary_body_snapshot="正文",
            graph={"nodes": [{"id": "n1", "kind": "issue", "label": "主题", "parent_id": None}], "edges": []},
            branch_name="main\0x",
            focus_node_id="n1\0",
        )
        assert "\0" not in ckpt["branch_name"]
        assert ckpt["branch_name"] == "mainx"
        assert ckpt["focus_node_id"] == "n1"

        # DiaryStateBody 清洗 mood/energy 中的 \0
        state_body = DiaryStateBody(mood="平静\0", energy="充\0沛")
        assert state_body.mood == "平静"
        assert state_body.energy == "充沛"
        db.save_diary_state(diary["id"], mood=state_body.mood, energy=state_body.energy)

        # 完整备份 + 恢复至新空库必须无 SchemaError
        backup_payload = full_backup(db)
        restored_db = Database(tmp_path / "v10-restored.db")
        try:
            restore_backup(restored_db, backup_payload)
        finally:
            restored_db.close()
    finally:
        db.close()


# ── V19：Agent 挂载文本文件大小上限统一为 1_000_000 字符 ─────────────────────────


def test_v19_attach_reference_text_limit_aligned_across_api_bridge_and_lite(tmp_path: Path):
    app, client, headers = _make_app_client(tmp_path)
    try:
        # 250_000 字符（超过旧 200_000 上限但 <= 1_000_000）应成功挂载
        medium_text = "这是一段用于测试挂载上限的文献正文。" * 15_000
        assert 200_000 < len(medium_text) < 1_000_000
        ok_resp = client.post(
            "/api/agent/v1/references/attach",
            headers=headers,
            json={"title": "长文献", "content": medium_text},
        )
        assert ok_resp.status_code == 200, ok_resp.text

        # > 1_000_000 字符应拒绝 422
        too_big = "X" * 1_000_005
        bad_resp = client.post(
            "/api/agent/v1/references/attach",
            headers=headers,
            json={"title": "超限文献", "content": too_big},
        )
        assert bad_resp.status_code == 422
    finally:
        client.__exit__(None, None, None)

    # 本地桥接器提前校验 >1_000_000 字符，不发请求
    bridge = _load_bridge_module()
    big_file = tmp_path / "huge.md"
    big_file.write_text("M" * 1_000_010, encoding="utf-8")
    with pytest.raises(bridge.BridgeError, match="1,000,000"):
        bridge._hydrate_attach_reference_args({"file_path": str(big_file)})

    ok_file = tmp_path / "medium.md"
    ok_file.write_text("M" * 250_000, encoding="utf-8")
    hydrated = bridge._hydrate_attach_reference_args({"file_path": str(ok_file)})
    assert len(hydrated["content"]) == 250_000

    # Lite 模式也统一执行 1_000_000 字符上限
    store = LiteBoardStore(tmp_path / "lite-ref.db")
    with pytest.raises(ValueError, match="1,000,000"):
        store.attach_reference(title="超限", content="Z" * 1_000_001)


# ── V20：Mermaid 导出包含 classDef formula ─────────────────────────────────────


def test_v20_mermaid_export_declares_classdef_formula():
    graph = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "注意力", "parent_id": None},
            {"id": "n2", "kind": "formula", "label": "点积缩放", "parent_id": "n1", "latex": r"\frac{QK^T}{\sqrt{d_k}}"},
        ],
        "edges": [{"id": "e1", "from": "n1", "to": "n2", "relation": "公式", "edge_kind": "tree"}],
    }
    raw, _, _ = export_board_payload(fmt="mermaid", board_id="b1", title="公式图谱", body="", graph=graph)
    text = raw.decode("utf-8")
    assert "classDef formula " in text
    assert ":::formula" in text


# ── V22 & V23：OpenAPI 生成无冻结契约冲突且声明 zip/jsonl 媒体类型 ──────────────


def test_v22_v23_openapi_builds_cleanly_and_declares_export_media_types(tmp_path: Path):
    app = create_app(db_path=tmp_path / "openapi.db", auth_password="pw")
    try:
        spec = app.openapi()
        # V22：冻结契约 AcceptedSpan 未被冲突覆盖，OpenAPI 正常构建
        assert "AcceptedSpan" in spec["components"]["schemas"]
        # V23：routing-cases/export 200 响应声明 json/zip/jsonl 三种媒体类型
        content = spec["paths"]["/api/thinking/routing-cases/export"]["post"]["responses"]["200"]["content"]
        assert "application/json" in content
        assert content["application/json"]["schema"] == {"$ref": "#/components/schemas/ExportRoutingCasesResponse"}
        assert content["application/zip"]["schema"] == {"type": "string", "format": "binary"}
        assert content["application/jsonl"]["schema"] == {"type": "string"}
    finally:
        app.state.db.close()


# ── 分发副本逐字节一致校验 ──────────────────────────────────────────────────────


def test_plugin_python_bundles_are_byte_for_byte_synced():
    from server.mcp_registry import MCP_TOOLS as SERVER_MCP_TOOLS
    from tools.build_plugins import PLUGIN_SKILL_MD
    from tools.pensieve_agent import MCP_TOOLS as BRIDGE_MCP_TOOLS

    pairs = [
        (ROOT / "tools" / "pensieve_agent.py", ROOT / "plugins" / "antigravity" / "bin" / "pensieve_agent.py"),
        (ROOT / "tools" / "pensieve_agent.py", ROOT / "plugins" / "codex" / "bin" / "pensieve_agent.py"),
        (ROOT / "tools" / "pensieve_lite_store.py", ROOT / "plugins" / "antigravity" / "bin" / "pensieve_lite_store.py"),
        (ROOT / "tools" / "pensieve_lite_store.py", ROOT / "plugins" / "codex" / "bin" / "pensieve_lite_store.py"),
        (ROOT / "server" / "thinking_io.py", ROOT / "plugins" / "antigravity" / "bin" / "thinking_io.py"),
        (ROOT / "server" / "thinking_io.py", ROOT / "plugins" / "codex" / "bin" / "thinking_io.py"),
        (ROOT / "tools" / "mcp-app" / "pensieve-app.html", ROOT / "plugins" / "antigravity" / "bin" / "pensieve-app.html"),
        (ROOT / "tools" / "mcp-app" / "pensieve-app.html", ROOT / "plugins" / "codex" / "bin" / "pensieve-app.html"),
    ]
    for src, dst in pairs:
        src_bytes = src.read_bytes()
        dst_bytes = dst.read_bytes()
        if dst_bytes != src_bytes:
            pytest.fail(
                f"{dst} ({len(dst_bytes)} B) 与 {src} ({len(src_bytes)} B) 不一致；"
                "请运行 .venv/bin/python tools/build_plugins.py 同步插件包"
            )

    for plugin_skill in (
        ROOT / "plugins" / "antigravity" / "skills" / "pensieve" / "SKILL.md",
        ROOT / "plugins" / "codex" / "skills" / "pensieve" / "SKILL.md",
    ):
        assert plugin_skill.read_text(encoding="utf-8") == PLUGIN_SKILL_MD

    assert [t["name"] for t in SERVER_MCP_TOOLS] == [t["name"] for t in BRIDGE_MCP_TOOLS]


def test_cross_layer_latex_retention_lite_clear_and_safe_source_path(tmp_path: Path):
    from server.agent_service import ingest_inbox_knowledge
    from server.db import Database
    from server.inbox import normalize_safe_source_path
    from server.thinking_graph import apply_graph_op
    from tools.pensieve_lite_store import apply_lite_graph_op

    # 1. 非 formula 卡片在续写更新（未重传 latex）时保留既有公式，显式传空字符串时可清除
    g = apply_graph_op(
        {"nodes": [], "edges": []},
        {
            "op": "upsert_node",
            "id": "n1",
            "kind": "fact",
            "label": "显存约束",
            "parent_id": None,
            "latex": "$$M_{kv} \\le 27$$",
            "note": "初始备注",
        },
    )
    assert g["nodes"][0]["latex"] == "M_{kv} \\le 27"
    g2 = apply_graph_op(
        g,
        {
            "op": "upsert_node",
            "id": "n1",
            "kind": "fact",
            "label": "显存约束（修订）",
            "parent_id": None,
        },
    )
    assert g2["nodes"][0]["latex"] == "M_{kv} \\le 27"
    assert g2["nodes"][0]["note"] == "初始备注"
    g3 = apply_graph_op(
        g2,
        {
            "op": "upsert_node",
            "id": "n1",
            "kind": "fact",
            "label": "显存约束（清空公式与备注）",
            "parent_id": None,
            "latex": "",
            "note": "",
        },
    )
    assert "latex" not in g3["nodes"][0]
    assert "note" not in g3["nodes"][0]

    # 2. 离线副库 apply_lite_graph_op 同样剥离 $$ 定界符并支持清空 latex / note
    lg = apply_lite_graph_op(
        {"nodes": [], "edges": []},
        {"op": "upsert_node", "id": "ln1", "kind": "con", "label": "误差界", "latex": "$$\\epsilon < 10^{-3}$$", "note": "n"},
    )
    assert lg["nodes"][0]["latex"] == "\\epsilon < 10^{-3}"
    lg2 = apply_lite_graph_op(
        lg,
        {"op": "upsert_node", "id": "ln1", "kind": "con", "label": "误差界", "latex": "", "note": None},
    )
    assert "latex" not in lg2["nodes"][0]
    assert "note" not in lg2["nodes"][0]

    # 3. Agent 传入本机绝对路径、Windows 路径或论文 URL 时安全清洗且可通过 backup 校验
    assert normalize_safe_source_path("/Users/alice/workspace/repo/server/main.py") == "workspace/repo/server/main.py"
    assert normalize_safe_source_path("C:\\repo\\src\\..\\app.ts") == "repo/src/app.ts"
    assert normalize_safe_source_path("https://arxiv.org/abs/2501.01234?v=1") == "arxiv.org/abs/2501.01234"
    assert normalize_safe_source_path("///../..") is None

    db = Database(tmp_path / "safe_path.db")
    try:
        res = ingest_inbox_knowledge(
            db,
            title="ArXiv 论文摘录",
            content="RadixAttention prefix tree sharing.",
            kb_mode="sidecar",
            source_path="https://arxiv.org/abs/2312.07104",
        )
        assert res["created"] is True
        assert res["doc_id"]
    finally:
        db.close()


def test_iter2_batch_graph_ops_checkpoint_summary_and_cascade_watermark(tmp_path: Path):
    from fastapi.testclient import TestClient

    from server.agent_service import ingest_inbox_knowledge
    from server.main import create_app
    from server.memory.index.cascade import CascadeIndexer, hybrid_search
    from server.memory.profile_kb import set_knowledge_document_mode
    from server.thinking_graph import (
        apply_graph_op,
        apply_graph_ops_batch,
        create_checkpoint,
        create_thinking_board,
    )

    # 1. apply_graph_ops_batch 与逐条 apply_graph_op 结果完全一致
    ops = [
        {"op": "upsert_node", "id": "r", "kind": "issue", "label": "根问题", "parent_id": None},
        {"op": "upsert_node", "id": "a", "kind": "option", "label": "方案 A", "parent_id": "r"},
        {"op": "upsert_node", "id": "b", "kind": "fact", "label": "依据 B", "parent_id": "a", "latex": "$$x+1$$"},
        {"op": "upsert_edge", "id": "e_rev", "from": "b", "to": "a", "relation": "反推翻转"},
        {"op": "upsert_node", "id": "g", "kind": "ghost_question", "label": "待答盲点", "parent_id": "a"},
        {"op": "remove_node", "id": "a", "cascade": False},
    ]
    seq_graph: dict = {"nodes": [], "edges": []}
    for item in ops:
        seq_graph = apply_graph_op(seq_graph, item)
    batch_graph = apply_graph_ops_batch({"nodes": [], "edges": []}, ops)
    assert batch_graph == seq_graph

    # 2. summary_only 检查点懒加载与单条详情接口、长文献尾部召回与水位失效更新
    app = create_app(db_path=tmp_path / "iter2.db", auth_password="pw")
    try:
        db = app.state.db
        board = create_thinking_board(db, title="懒加载画板", body="正文")
        ck1 = create_checkpoint(
            db,
            diary_id=board["board_id"],
            parent_ckpt_id=None,
            diary_body_snapshot="第一版正文",
            graph={"nodes": [{"id": "n1", "kind": "issue", "label": "议题 1", "parent_id": None}], "edges": []},
        )
        ck2 = create_checkpoint(
            db,
            diary_id=board["board_id"],
            parent_ckpt_id=ck1["ckpt_id"],
            diary_body_snapshot="第二版正文",
            graph={
                "nodes": [
                    {"id": "n1", "kind": "issue", "label": "议题 1", "parent_id": None},
                    {"id": "n2", "kind": "conclusion", "label": "结论 2", "parent_id": "n1"},
                ],
                "edges": [{"id": "e_n1_n2", "from": "n1", "to": "n2", "relation": "结论"}],
            },
        )
        with TestClient(app) as client:
            assert client.post("/api/login", json={"password": "pw"}).status_code == 200
            r_sum = client.get(f"/api/thinking/checkpoints?diary_id={board['board_id']}&summary_only=true")
            assert r_sum.status_code == 200
            ck_items = r_sum.json()["checkpoints"]
            assert len(ck_items) == 2
            # 历史检查点返回轻量摘要（nodes 为空且标记 summary_only=True），活跃末端保留完整图谱
            assert ck_items[0]["ckpt_id"] == ck1["ckpt_id"]
            assert ck_items[0]["summary_only"] is True
            assert ck_items[0]["node_count"] == 1
            assert ck_items[0]["graph"]["nodes"] == []
            assert ck_items[1]["ckpt_id"] == ck2["ckpt_id"]
            assert ck_items[1]["summary_only"] is False
            assert len(ck_items[1]["graph"]["nodes"]) == 2

            # 按需拉取历史单点快照
            r_single = client.get(f"/api/thinking/checkpoints/{ck1['ckpt_id']}?diary_id={board['board_id']}")
            assert r_single.status_code == 200
            assert r_single.json()["summary_only"] is False
            assert len(r_single.json()["graph"]["nodes"]) == 1
            assert r_single.json()["diary_body_snapshot"] == "第一版正文"

        # 3. Cascade 水位快速短路与模式变更即时感知 + 长文献 >25k 字符尾部可检索
        long_content = ("# 章节\n\n前序技术内容段落。\n\n" * 900) + "\n## 末尾定理\nOMEGA_TAIL_PROOF_7788 成立。"
        ing = ingest_inbox_knowledge(db, title="长论文", content=long_content, kb_mode="sidecar", sync_index=True)
        doc_id = str(ing["doc_id"])
        assert len(hybrid_search(db, "OMEGA_TAIL_PROOF_7788", unit_kinds=("inbox_chunk",), lex_top_k=5)) == 1
        steady = CascadeIndexer.sync_inbox_documents(db)
        assert steady["upserted"] == 0 and steady["deleted"] == 0
        set_knowledge_document_mode(db, doc_id, "off", sync_index=True)
        assert len(hybrid_search(db, "OMEGA_TAIL_PROOF_7788", unit_kinds=("inbox_chunk",), lex_top_k=5)) == 0
    finally:
        app.state.db.close()


def test_iter4_workspace_search_cards_and_isolation(tmp_path: Path):
    from fastapi.testclient import TestClient

    from server.agent_service import ingest_inbox_knowledge
    from server.main import create_app
    from server.thinking_graph import create_checkpoint, create_thinking_board

    app = create_app(db_path=tmp_path / "iter4_search.db", auth_password="pw")
    try:
        db = app.state.db
        board = create_thinking_board(db, title="分布式存储选型", body="评估共识延迟与吞吐。")
        ck1 = create_checkpoint(
            db,
            diary_id=board["board_id"],
            parent_ckpt_id=None,
            diary_body_snapshot="第一版",
            graph={
                "nodes": [
                    {
                        "id": "n_root",
                        "kind": "issue",
                        "label": "跨区共识延迟瓶颈",
                        "parent_id": None,
                    },
                    {
                        "id": "n_formula",
                        "kind": "formula",
                        "label": "吞吐上限推演",
                        "parent_id": "n_root",
                        "latex": r"T_{max} = \frac{W}{RTT_{p99}}",
                        "note": "RAFT_QUORUM_BOUND_991",
                    },
                ],
                "edges": [{"id": "e1", "from": "n_root", "to": "n_formula", "relation": "推导"}],
            },
        )
        ck2 = create_checkpoint(
            db,
            diary_id=board["board_id"],
            parent_ckpt_id=ck1["ckpt_id"],
            diary_body_snapshot="第二版（随后回退）",
            graph={
                "nodes": [
                    {
                        "id": "n_obsolete",
                        "kind": "conclusion",
                        "label": "OBSOLETE_ROLLED_BACK_TOKEN_442",
                        "parent_id": None,
                    }
                ],
                "edges": [],
            },
        )
        assert ck2["ckpt_id"]
        ingest_inbox_knowledge(
            db,
            title="Paxos Made Live 读书摘录",
            content="# Snapshot\nPAXOS_DISK_CORRUPTION_GUARD 校验机制。",
            kb_mode="sidecar",
            sync_index=True,
        )

        with TestClient(app) as client:
            assert client.post("/api/login", json={"password": "pw"}).status_code == 200
            rb = client.post(
                "/api/thinking/rollback",
                json={"diary_id": board["board_id"], "target_ckpt_id": ck1["ckpt_id"]},
            )
            assert rb.status_code == 200
            # 1. 检索活跃检查点中的公式/备注语义卡片，返回精确带 ?focus_node= 的跨画板直达路由
            r_card = client.get("/api/thinking/workspace-search?q=RAFT_QUORUM_BOUND_991")
            assert r_card.status_code == 200
            hits = r_card.json()["hits"]
            assert any(
                h["kind"] == "card"
                and h["node_id"] == "n_formula"
                and f"board={board['board_id']}" in h["route"]
                and "focus_node=n_formula" in h["route"]
                for h in hits
            )

            # 1b. LaTeX 反斜杠公式片段（JSON 转义为 \\frac）同样能命中公式卡片
            r_latex = client.get(r"/api/thinking/workspace-search?q=\frac{W}{RTT")
            assert r_latex.status_code == 200
            assert any(h["kind"] == "card" and h["node_id"] == "n_formula" for h in r_latex.json()["hits"])

            # 2. 已回退归档（archived=1）的历史检查点废卡绝不泄漏到全局检索结果中
            r_obs = client.get("/api/thinking/workspace-search?q=OBSOLETE_ROLLED_BACK_TOKEN_442")
            assert r_obs.status_code == 200
            assert r_obs.json()["hits"] == []

            # 3. 检索资料库文献
            r_doc = client.get("/api/thinking/workspace-search?q=PAXOS_DISK_CORRUPTION_GUARD")
            assert r_doc.status_code == 200
            assert any(h["kind"] == "inbox" for h in r_doc.json()["hits"])
    finally:
        app.state.db.close()


def test_iter5_plugin_coding_companion_offline_sync_and_layout_only(tmp_path: Path):
    import json

    from fastapi.testclient import TestClient

    from server.lite_sync import sync_lite_stores_to_db
    from server.main import create_app
    from server.thinking_graph import list_checkpoints
    from tools.pensieve_lite_store import LiteBoardStore

    # 1. 离线副库：dev_status 流转、10 次 layout_only 拖拽零检查点膨胀、收件箱暂存与离线检索
    lite_db = tmp_path / "lite" / "plugin-boards.db"
    store = LiteBoardStore(lite_db)
    pushed = store.push_cards(
        title="并发排障因果树",
        ops=[
            {
                "op": "upsert_node",
                "id": "root",
                "kind": "issue",
                "dev_status": "investigating",
                "label": "SQLite 写锁竞争",
                "parent_id": None,
            },
            {
                "op": "upsert_node",
                "id": "pit1",
                "kind": "con",
                "dev_status": "pitfall",
                "label": "LIKE 未转义下划线",
                "parent_id": "root",
                "note": "定位 server/plugins/thinking.py:1445",
            },
        ],
    )
    bid = pushed["board"]["board_id"]
    for step in range(10):
        g = store.get_board(bid)["graph"]
        g["nodes"][0]["pinned"] = True
        g["nodes"][0]["x"] = float(100 + step * 12)
        g["nodes"][0]["y"] = 220.0
        store.save_board(board_id=bid, graph=g, create_ckpt=False)

    with store._connect() as conn:
        ckpt_rows = conn.execute("SELECT ckpt_id, graph_json FROM checkpoints WHERE board_id = ?", (bid,)).fetchall()
    assert len(ckpt_rows) == 1
    assert json.loads(ckpt_rows[0]["graph_json"])["nodes"][0]["x"] == 208.0

    inbox_res = store.add_inbox(
        title="【排障沉淀】SQLite LIKE 下划线转义",
        content="# 踩坑复盘\n必须显式声明 ESCAPE 反斜杠。",
        kb_mode="sidecar",
        source_path="/Users/alice/code/server/plugins/thinking.py",
    )
    assert inbox_res["added"] == 1
    assert len(store.search_knowledge("thinking.py:1445")["hits"]) >= 1
    assert len(store.search_knowledge("ESCAPE 反斜杠")["hits"]) >= 1

    # 2. 在线桌面端：/api/thinking/lite-sync 一键合入离线画板与 inbox_staging（零日记污染 + 路径脱敏）
    app, client, headers = _make_app_client(tmp_path)
    try:
        db = app.state.db
        direct_sync = sync_lite_stores_to_db(
            db,
            store_paths=[lite_db],
            state_path=tmp_path / "lite-sync-state.json",
        )
        assert direct_sync["boards_created"] == 1
        assert direct_sync["inbox_imported"] == 1
        # 验证个人日记与个人数据条目零静默污染
        assert db._conn.execute("SELECT COUNT(*) FROM diaries").fetchone()[0] == 0
        assert db._conn.execute("SELECT COUNT(*) FROM dataset_items").fetchone()[0] == 0
        ingested_doc = db._conn.execute("SELECT title, source_path FROM inbox_documents LIMIT 1").fetchone()
        assert ingested_doc is not None
        assert "alice" not in str(ingested_doc["source_path"] or "")

        # 3. Agent 省流视图 view=outline / open_blockers 与在线 layout_only 零检查点膨胀
        r_full = client.post(
            "/api/agent/v1/mcp/call",
            headers=headers,
            json={"name": "pensieve_read_board", "arguments": {"board_id": bid, "view": "full"}},
        )
        r_blockers = client.post(
            "/api/agent/v1/mcp/call",
            headers=headers,
            json={"name": "pensieve_read_board", "arguments": {"board_id": bid, "view": "open_blockers"}},
        )
        r_outline = client.post(
            "/api/agent/v1/mcp/call",
            headers=headers,
            json={"name": "pensieve_read_board", "arguments": {"board_id": bid, "view": "outline"}},
        )
        assert r_full.status_code == 200 and r_blockers.status_code == 200 and r_outline.status_code == 200
        blockers = r_blockers.json()["structured_content"]["open_blockers"]
        assert any(b["id"] == "pit1" and b["dev_status"] == "pitfall" and b["ancestor_path"] == ["SQLite 写锁竞争"] for b in blockers)
        assert "pit1" in (r_outline.json()["structured_content"]["outline_markdown"] or "")

        # 非法 dev_status 显式 422 拒绝
        r_bad_ds = client.post(
            "/api/agent/v1/boards/push-cards",
            headers=headers,
            json={
                "board_id": bid,
                "ops": [{"op": "upsert_node", "id": "bad", "kind": "fact", "label": "x", "dev_status": "invalid_st"}],
            },
        )
        assert r_bad_ds.status_code == 422

        # 在线 layout_only 连续保存 5 次不增加检查点数量
        before_ckpts = len(list_checkpoints(db, bid)[0])
        cur_graph = r_full.json()["structured_content"]["graph"]
        for i in range(5):
            cur_graph["nodes"][0]["pinned"] = True
            cur_graph["nodes"][0]["x"] = float(300 + i * 10)
            cur_graph["nodes"][0]["y"] = 180.0
            rs = client.post(
                "/api/agent/v1/mcp/call",
                headers=headers,
                json={
                    "name": "pensieve_app_save_graph",
                    "arguments": {"board_id": bid, "graph": cur_graph, "layout_only": True},
                },
            )
            assert rs.status_code == 200 and rs.json()["ok"] is True
        after_ckpts = len(list_checkpoints(db, bid)[0])
        assert after_ckpts == before_ckpts

        # 在线 pensieve_search_knowledge 与 pensieve_app_save_to_inbox
        r_save_inbox = client.post(
            "/api/agent/v1/mcp/call",
            headers=headers,
            json={
                "name": "pensieve_app_save_to_inbox",
                "arguments": {
                    "title": "RadixAttention 学习沉淀",
                    "content": "分段前缀锚点 RADIX_SEG_ANCHOR_551 保障 KV Cache 命中率。",
                    "kb_mode": "sidecar",
                },
            },
        )
        assert r_save_inbox.status_code == 200 and r_save_inbox.json()["ok"] is True
        r_search = client.post(
            "/api/agent/v1/mcp/call",
            headers=headers,
            json={"name": "pensieve_search_knowledge", "arguments": {"query": "RADIX_SEG_ANCHOR_551"}},
        )
        assert r_search.status_code == 200
        assert any(h["kind"] == "inbox" for h in r_search.json()["structured_content"]["hits"])
    finally:
        client.__exit__(None, None, None)


def test_iter7_lean_bundle_budget_counts_only_and_gzip(tmp_path: Path):
    from fastapi.testclient import TestClient

    from server.inbox import find_or_ingest_document
    from server.main import create_app
    from server.memory.index.embedder import probe_onnx_embedding_availability
    from server.memory.profile_kb import set_knowledge_document_mode

    # 1. MCP App 单文件体积预算门禁：剥离 5.4MB ComputeEngine 与 .woff/.ttf 后必须 < 2.5 MiB 且不含旧字体 Base64
    mcp_html_path = Path(__file__).resolve().parents[1] / "tools" / "mcp-app" / "pensieve-app.html"
    assert mcp_html_path.is_file()
    mcp_size = mcp_html_path.stat().st_size
    assert mcp_size < 2_600_000, f"MCP App 单文件包回归膨胀：{mcp_size} bytes"
    mcp_text = mcp_html_path.read_text(encoding="utf-8")
    assert 'format("truetype")' not in mcp_text
    assert 'format("woff")' not in mcp_text
    assert 'format("woff2")' in mcp_text

    # 2. probe_onnx_embedding_availability 不抛错且与不存在路径优雅回退一致
    avail, mid = probe_onnx_embedding_availability(model_path=tmp_path / "nonexistent-onnx")
    assert avail is False and mid == "none"

    # 3. counts_only=true 与全量查询 counts 100% 一致且返回空 documents，GZip 压缩生效且不压缩 SSE
    app = create_app(db_path=tmp_path / "iter7.db", auth_password="pw")
    try:
        db = app.state.db
        d1 = find_or_ingest_document(db, title="Doc1", content="A" * 1600, source_kind="paste")
        d2 = find_or_ingest_document(db, title="Doc2", content="B" * 1600, source_kind="paste")
        d3 = find_or_ingest_document(db, title="Doc3", content="C" * 1600, source_kind="paste")
        set_knowledge_document_mode(db, str(d2["doc_id"]), "sidecar")
        set_knowledge_document_mode(db, str(d3["doc_id"]), "off")
        assert d1["doc_id"]

        with TestClient(app) as client:
            assert client.post("/api/login", json={"password": "pw"}).status_code == 200
            r_full = client.get("/api/thinking/knowledge", headers={"Accept-Encoding": "gzip"})
            r_cnt = client.get("/api/thinking/knowledge?counts_only=true")
            assert r_full.status_code == 200 and r_cnt.status_code == 200
            assert r_full.headers.get("content-encoding") == "gzip"
            assert r_cnt.json()["documents"] == []
            assert r_cnt.json()["counts"] == {"context": 1, "sidecar": 1, "off": 1}
            assert r_full.json()["counts"] == r_cnt.json()["counts"]
    finally:
        app.state.db.close()


def test_plugin_workspace_root_filters_plugin_dir_and_verifies_anchors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge = _load_bridge_module()

    fake_plugin_dir = tmp_path / ".gemini" / "config" / "plugins" / "pensieve"
    (fake_plugin_dir / "bin").mkdir(parents=True)
    (fake_plugin_dir / "plugin.json").write_text('{"name":"pensieve"}', encoding="utf-8")
    (fake_plugin_dir / "bin" / "pensieve_agent.py").write_text("# stub", encoding="utf-8")

    real_repo = tmp_path / "my-repo"
    (real_repo / ".git").mkdir(parents=True)
    (real_repo / "src").mkdir(parents=True)
    target_file = real_repo / "src" / "app.tsx"
    target_file.write_text("export const x = 1;\n", encoding="utf-8")

    lite_data = tmp_path / "plugin-data"
    monkeypatch.setenv("PENSIEVE_PLUGIN_DATA", str(lite_data))
    monkeypatch.delenv("PENSIEVE_WORKSPACE_ROOT", raising=False)
    monkeypatch.delenv("PENSIEVE_AGENT_TOKEN", raising=False)
    monkeypatch.chdir(fake_plugin_dir)
    monkeypatch.setattr(bridge, "_LITE_STORE_INSTANCE", None)
    monkeypatch.setattr(bridge, "_LITE_DATA_DIR", None)

    # 即使插件子进程 cwd 位于 ~/.gemini/config/plugins/pensieve，显式传入或画板持久化的 workspace_root 也能精准命中真实文件并标注缺失文件
    pushed = bridge._dispatch_tool(
        "pensieve_push_cards",
        {
            "title": "文件跳转核验画板",
            "workspace_root": str(real_repo),
            "ops": [
                {
                    "op": "upsert_node",
                    "id": "n1",
                    "kind": "fact",
                    "label": "真实源码与缺失源码混合校验",
                    "parent_id": None,
                    "note": "存在 src/app.tsx:12-18，不存在 ExternalMissing.cs:552",
                }
            ],
        },
    )
    assert pushed["workspace_root"] == str(real_repo.resolve())
    assert pushed["resolved_anchors"] == {"src/app.tsx": str(target_file.resolve())}
    assert pushed["missing_anchors"] == ["ExternalMissing.cs"]

    # 后续不传 workspace_root 再次打开该画板，仍能从 LiteBoardStore 恢复画板级 workspace_root
    reopened = bridge._dispatch_tool("pensieve_open_board", {"board_id": pushed["board"]["board_id"]})
    assert reopened["workspace_root"] == str(real_repo.resolve())
    assert reopened["resolved_anchors"] == {"src/app.tsx": str(target_file.resolve())}

