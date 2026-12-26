"""思考画板导入导出纯内核（thinking_io.py）与 FastAPI/Agent API 端到端测试。"""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
import zipfile

from fastapi.testclient import TestClient
import pytest

from server.main import create_app
from server.thinking_io import (
    MAX_ARCHIVE_ENTRIES,
    ThinkingIOError,
    detect_import_format,
    export_board_payload,
    import_board_payload,
    import_markdown,
    import_opml,
    import_xmind_bytes,
)


def _sample_graph() -> dict:
    return {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "Y 轴 [0,0] 回归排查", "parent_id": None, "x": 0, "y": 0, "pinned": True},
            {"id": "n2", "kind": "fact", "label": "TryParse 失败置 0", "parent_id": "n1", "note": "TrendChartViewModel.cs:552"},
            {"id": "n3", "kind": "conclusion", "label": "回归引入于 e6f969e", "parent_id": "n1", "ai_review": "因果链完整，需补边界测试"},
            {"id": "n4", "kind": "action", "label": "还原失败保 -1 判断", "parent_id": "n3"},
            {"id": "n5", "kind": "source", "label": "LiveCharts2 轴范围文档", "parent_id": "n2", "origin": "reference"},
            {"id": "c1", "kind": "option", "label": "未采纳候选方案", "parent_id": "n1", "stage": "candidate"},
            {"id": "g1", "kind": "ghost_question", "label": "待思考盲点", "parent_id": "n1"},
        ],
        "edges": [
            {"id": "e1", "from": "n1", "to": "n2", "relation": "原因", "edge_kind": "tree"},
            {"id": "e2", "from": "n1", "to": "n3", "relation": "推导", "edge_kind": "tree"},
            {"id": "e3", "from": "n3", "to": "n4", "relation": "落地", "edge_kind": "tree"},
            {"id": "e4", "from": "n2", "to": "n5", "relation": "参考", "edge_kind": "tree"},
            {"id": "er1", "from": "n5", "to": "n3", "relation": "佐证", "edge_kind": "reference_link"},
        ],
    }


def test_roundtrip_native_json_and_format_detection():
    graph = _sample_graph()
    data, mime, filename = export_board_payload(
        fmt="json",
        board_id="board-123",
        title="回归排查/记录",
        body="完整排查正文",
        graph=graph,
        mood="专注",
        energy="高",
        include_candidates=True,
    )
    assert mime.startswith("application/json")
    assert filename.endswith(".pensieve-board.json")
    assert "/" not in filename

    text = data.decode("utf-8")
    assert detect_import_format(filename, text) == "json"
    imported = import_board_payload(filename=filename, content_text=text)
    assert imported.title == "回归排查/记录"
    assert imported.body == "完整排查正文"
    assert imported.mood == "专注"
    assert len(imported.graph["nodes"]) == 7
    assert any(e.get("edge_kind") == "reference_link" for e in imported.graph["edges"])


def test_roundtrip_markdown_xmind_canvas_opml_mermaid():
    graph = _sample_graph()

    # Markdown：默认排除 candidate 与 ghost_question
    md_bytes, _, md_name = export_board_payload(fmt="md", board_id="b1", title="诊断图谱", body="", graph=graph)
    assert md_name == "诊断图谱.md"
    md_text = md_bytes.decode("utf-8")
    assert "未采纳候选方案" not in md_text
    assert "待思考盲点" not in md_text
    assert "AI 评价：因果链完整" in md_text
    md_imported = import_markdown(md_text)
    assert all(n["origin"] == "node_input" and n["stage"] == "committed" for n in md_imported.graph["nodes"])
    assert any(n["kind"] == "conclusion" and n.get("ai_review") for n in md_imported.graph["nodes"])
    assert any(n["kind"] == "action" for n in md_imported.graph["nodes"])

    # XMind：ZIP 内含 content.json，往返保留关系边与备注
    xmind_bytes, _, xmind_name = export_board_payload(fmt="xmind", board_id="b1", title="诊断图谱", body="", graph=graph)
    assert xmind_name == "诊断图谱.xmind"
    xmind_imported = import_xmind_bytes(xmind_bytes)
    assert len(xmind_imported.graph["nodes"]) == 5
    assert all(n["origin"] == "node_input" for n in xmind_imported.graph["nodes"])
    assert any(e.get("edge_kind") == "reference_link" for e in xmind_imported.graph["edges"])

    # Obsidian Canvas：保留坐标并置 pinned=True
    canvas_bytes, _, canvas_name = export_board_payload(fmt="canvas", board_id="b1", title="诊断图谱", body="", graph=graph)
    assert canvas_name == "诊断图谱.canvas"
    canvas_text = canvas_bytes.decode("utf-8")
    assert detect_import_format(canvas_name, canvas_text) == "canvas"
    canvas_imported = import_board_payload(filename=canvas_name, content_text=canvas_text)
    assert len(canvas_imported.graph["nodes"]) == 5
    assert all(n.get("pinned") is True for n in canvas_imported.graph["nodes"])

    # OPML：往返树结构
    opml_bytes, _, opml_name = export_board_payload(fmt="opml", board_id="b1", title="诊断图谱", body="", graph=graph)
    assert opml_name == "诊断图谱.opml"
    opml_imported = import_opml(opml_bytes.decode("utf-8"))
    assert len(opml_imported.graph["nodes"]) == 5

    # Mermaid：输出 flowchart 与虚线引用边
    mmd_bytes, _, mmd_name = export_board_payload(
        fmt="mermaid", board_id="b1", title="诊断图谱", body="", graph=graph, direction="LR"
    )
    mmd_text = mmd_bytes.decode("utf-8")
    assert mmd_name == "诊断图谱.mmd"
    assert mmd_text.startswith("flowchart LR")
    assert "-.->" in mmd_text
    assert "classDef conclusion" in mmd_text


def test_security_guards_zip_bomb_and_xxe():
    # 条目数超过上限的 ZIP 炸弹
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("content.json", "[]")
        for i in range(MAX_ARCHIVE_ENTRIES + 5):
            zf.writestr(f"junk_{i}.txt", "x")
    with pytest.raises(ThinkingIOError, match="条目数"):
        import_xmind_bytes(buf.getvalue())

    # XXE / DOCTYPE 拒绝
    with pytest.raises(ThinkingIOError, match="DOCTYPE"):
        import_opml('<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY x "1">]><opml><body></body></opml>')


def test_non_tree_report_heuristic():
    report = "\n".join(
        [
            "## 根因报告",
            "| 步骤 | 位置 | 发生了什么 |",
            "| --- | --- | --- |",
            "| 1 | DB | 默认 -1 |",
            "| 2 | VM | TryParse 失败 |",
            "| 3 | UI | Y 轴 [0,0] |",
            "| 4 | Helper | 全 0 刻度 |",
            "```csharp",
            "int max = -1;",
            "```",
            "结论：需要还原判定。",
            "补充：其余参数不受影响。",
        ]
    )
    imported = import_markdown(report)
    assert imported.suggest_ai_extract is True


def test_api_import_export_and_agent_push_cards(tmp_path: Path):
    app = create_app(db_path=tmp_path / "io.db", auth_password="pw")
    with TestClient(app) as client:
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        # 1. 桌面会话导入 Markdown 并导出 XMind / Mermaid
        md_src = "# [议题] 架构方案\n\n## [方案] MCP Apps\n- [支撑] 双端原生右侧栏\n- [行动] 封装单文件 HTML\n"
        imp = client.post(
            "/api/thinking/boards/import",
            json={"filename": "arch.md", "content_text": md_src},
        )
        assert imp.status_code == 201
        imp_data = imp.json()
        board_id = imp_data["board"]["board_id"]
        assert imp_data["source_format"] == "md"
        assert imp_data["node_count"] == 4

        exp_xmind = client.get(f"/api/thinking/boards/{board_id}/export", params={"format": "xmind"})
        assert exp_xmind.status_code == 200
        assert exp_xmind.headers["content-type"].startswith("application/vnd.xmind.workbook")
        assert len(import_xmind_bytes(exp_xmind.content).graph["nodes"]) == 4

        exp_mmd = client.get(f"/api/thinking/boards/{board_id}/export", params={"format": "mermaid"})
        assert exp_mmd.status_code == 200
        assert "flowchart TD" in exp_mmd.text

        # 2. Agent Token 调用 push-cards 与 import / export
        tok_res = client.post("/api/agent-tokens", json={"label": "Test", "scopes": ["read", "write"]})
        assert tok_res.status_code == 201
        raw_token = tok_res.json()["raw_token"]
        headers = {"Authorization": f"Bearer {raw_token}"}

        pushed = client.post(
            "/api/agent/v1/boards/push-cards",
            headers=headers,
            json={
                "title": "Antigravity 推演",
                "ops": [
                    {"op": "upsert_node", "id": "r1", "kind": "issue", "label": "修复趋势图", "parent_id": None},
                    {"op": "upsert_node", "id": "r2", "kind": "action", "label": "还原 TryParse 逻辑", "parent_id": "r1"},
                ],
            },
        )
        assert pushed.status_code == 200
        push_data = pushed.json()
        assert push_data["created"] is True
        assert push_data["applied_ops"] == 2
        agent_board_id = push_data["board"]["board_id"]
        assert all(n["origin"] == "node_input" for n in push_data["graph"]["nodes"])

        agent_exp = client.get(
            f"/api/agent/v1/boards/{agent_board_id}/export",
            headers=headers,
            params={"format": "canvas"},
        )
        assert agent_exp.status_code == 200
        assert agent_exp.json()["filename"].endswith(".canvas")
        assert json.loads(agent_exp.json()["content_text"])["nodes"]

        b64_xmind = base64.b64encode(exp_xmind.content).decode("ascii")
        agent_imp = client.post(
            "/api/agent/v1/boards/import",
            headers=headers,
            json={"filename": "roundtrip.xmind", "content_base64": b64_xmind},
        )
        assert agent_imp.status_code == 200
        assert agent_imp.json()["source_format"] == "xmind"
        assert len(agent_imp.json()["graph"]["nodes"]) == 4


def test_formula_card_roundtrip_across_json_markdown_canvas_and_svg():
    latex = r"\operatorname{softmax}\left(\frac{QK^T}{\sqrt{d_k}}\right)V"
    graph = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "注意力机制公式梳理", "parent_id": None},
            {
                "id": "n2",
                "kind": "formula",
                "label": "缩放点积注意力公式",
                "parent_id": "n1",
                "latex": f"$${latex}$$",
                "note": "d_k 为键向量维度",
            },
        ],
        "edges": [
            {"id": "e1", "from": "n1", "to": "n2", "relation": "公式推导", "edge_kind": "tree"},
        ],
    }

    # JSON 往返剥离外层 $$ 并保留 latex
    json_bytes, _, json_name = export_board_payload(
        fmt="json", board_id="b-formula", title="公式画板", body="", graph=graph
    )
    json_imp = import_board_payload(filename=json_name, content_text=json_bytes.decode("utf-8"))
    f_json = next(n for n in json_imp.graph["nodes"] if n["kind"] == "formula")
    assert f_json["latex"] == latex

    # Markdown 导出 $$...$$ 并支持多行块公式往返导入
    md_bytes, _, _ = export_board_payload(
        fmt="md", board_id="b-formula", title="公式画板", body="", graph=graph
    )
    md_text = md_bytes.decode("utf-8")
    assert f"$$\n{latex}\n$$" in md_text
    md_imp = import_markdown(md_text)
    f_md = next(n for n in md_imp.graph["nodes"] if n["kind"] == "formula")
    assert f_md["latex"] == latex

    # Canvas 含公式块
    canvas_bytes, _, _ = export_board_payload(
        fmt="canvas", board_id="b-formula", title="公式画板", body="", graph=graph
    )
    canvas_data = json.loads(canvas_bytes.decode("utf-8"))
    assert any(latex in node.get("text", "") for node in canvas_data["nodes"])

    # SVG 零外链且包含公式预览行
    svg_bytes, _, _ = export_board_payload(
        fmt="svg", board_id="b-formula", title="公式画板", body="", graph=graph
    )
    svg_text = svg_bytes.decode("utf-8")
    assert "公式" in svg_text
    assert "softmax" in svg_text


def test_adaptive_card_tag_and_icon_roundtrip_across_all_formats():
    graph = {
        "nodes": [
            {
                "id": "n1",
                "kind": "issue",
                "tag": "故障现象",
                "icon": "🩺",
                "label": "连接池超时导致请求雪崩",
                "parent_id": None,
            },
            {
                "id": "n2",
                "kind": "option",
                "tag": "根因假设",
                "icon": "🔬",
                "label": "异常流未释放连接句柄",
                "parent_id": "n1",
            },
            {
                "id": "n3",
                "kind": "fact",
                "tag": "显存预算",
                "icon": "🧱",
                "label": "单卡 KV 预算上限",
                "parent_id": "n1",
                "latex": r"M_{kv} \le 27\text{ GB}",
            },
        ],
        "edges": [
            {"id": "e1", "from": "n1", "to": "n2", "relation": "排查", "edge_kind": "tree"},
            {"id": "e2", "from": "n1", "to": "n3", "relation": "约束", "edge_kind": "tree"},
        ],
    }

    # 1) Markdown 往返保留 tag、icon 与非 formula 节点的 latex
    md_bytes, _, _ = export_board_payload(fmt="md", board_id="b-tag", title="故障复盘", body="", graph=graph)
    md_text = md_bytes.decode("utf-8")
    assert "🩺 [故障现象] 连接池超时导致请求雪崩" in md_text
    assert "🔬 [根因假设] 异常流未释放连接句柄" in md_text
    md_imp = import_markdown(md_text)
    by_label_md = {n["label"]: n for n in md_imp.graph["nodes"]}
    assert by_label_md["连接池超时导致请求雪崩"]["tag"] == "故障现象"
    assert by_label_md["连接池超时导致请求雪崩"]["icon"] == "🩺"
    assert by_label_md["单卡 KV 预算上限"]["tag"] == "显存预算"
    assert by_label_md["单卡 KV 预算上限"]["latex"] == r"M_{kv} \le 27\text{ GB}"

    # 2) XMind 往返保留底层 kind 与自定义 tag/icon
    xm_bytes, _, _ = export_board_payload(fmt="xmind", board_id="b-tag", title="故障复盘", body="", graph=graph)
    xm_imp = import_xmind_bytes(xm_bytes)
    by_label_xm = {n["label"]: n for n in xm_imp.graph["nodes"]}
    assert by_label_xm["异常流未释放连接句柄"]["kind"] == "option"
    assert by_label_xm["异常流未释放连接句柄"]["tag"] == "根因假设"
    assert by_label_xm["异常流未释放连接句柄"]["icon"] == "🔬"

    # 3) Canvas & OPML 往返保留动态 tag
    cv_bytes, _, cv_name = export_board_payload(fmt="canvas", board_id="b-tag", title="故障复盘", body="", graph=graph)
    cv_imp = import_board_payload(filename=cv_name, content_text=cv_bytes.decode("utf-8"))
    by_label_cv = {n["label"]: n for n in cv_imp.graph["nodes"]}
    assert by_label_cv["连接池超时导致请求雪崩"]["tag"] == "故障现象"
    assert by_label_cv["连接池超时导致请求雪崩"]["icon"] == "🩺"

    op_bytes, _, _ = export_board_payload(fmt="opml", board_id="b-tag", title="故障复盘", body="", graph=graph)
    op_imp = import_opml(op_bytes.decode("utf-8"))
    by_label_op = {n["label"]: n for n in op_imp.graph["nodes"]}
    assert by_label_op["异常流未释放连接句柄"]["tag"] == "根因假设"

    # 4) SVG 渲染包含动态图标、标签及非 formula 卡片的 latex 预览
    svg_bytes, _, _ = export_board_payload(fmt="svg", board_id="b-tag", title="故障复盘", body="", graph=graph)
    svg_text = svg_bytes.decode("utf-8")
    assert "🩺 故障现象" in svg_text
    assert "🧱 显存预算" in svg_text
    assert "M_{kv}" in svg_text


def test_bracketed_card_titles_roundtrip_across_all_formats_without_swallowing() -> None:
    """B6.1 回归：以 [0, 1]、[P0]、[2027-01-11]、[x]、[SVG/PNG] 开头的卡片标题在 5 种可导回格式中零吞字且不篡改 tag。"""
    import base64

    title = "[TEST-2] [0, 1] 方括号标题防吞字压测"
    graph = {
        "nodes": [
            {
                "id": "t2_root",
                "kind": "issue",
                "tag": "括号往返总控",
                "icon": "📐",
                "label": "[0, 1] 概率区间与方括号开头标题在多格式导入导出往返中的防吞字压测",
                "parent_id": None,
                "origin": "node_input",
                "stage": "committed",
            },
            {
                "id": "t2_p0",
                "kind": "fact",
                "tag": "严重级别前缀",
                "icon": "🛡️",
                "label": "[P0] 阻断缺陷回归：显式 PENSIEVE_WORKSPACE_ROOT 不得被本地 cwd 抢占",
                "parent_id": "t2_root",
                "origin": "node_input",
                "stage": "committed",
            },
            {
                "id": "t2_date",
                "kind": "option",
                "tag": "日期括号前缀",
                "icon": "📅",
                "label": "[2027-01-11] 赛期首日切出 hackathon/sglang-2027 分支锁死 W7900D 基线",
                "parent_id": "t2_root",
                "origin": "node_input",
                "stage": "committed",
            },
            {
                "id": "t2_chk",
                "kind": "action",
                "tag": "复选框防误吞",
                "icon": "☑️",
                "label": "[x] 伪任务框前缀与 [SEP-1865] 嵌套协议号在往返中需原样保留",
                "parent_id": "t2_date",
                "origin": "node_input",
                "stage": "committed",
            },
            {
                "id": "t2_svg",
                "kind": "conclusion",
                "tag": "矢量胶囊宽度压测",
                "icon": "🖼️",
                "label": "[SVG/PNG] 检验超长角色胶囊与数学区间 [a, b] 在矢量图中的排版边界",
                "parent_id": "t2_root",
                "origin": "node_input",
                "stage": "committed",
            },
        ],
        "edges": [
            {"id": "e1", "from": "t2_root", "to": "t2_p0", "relation": "展开", "edge_kind": "tree"},
            {"id": "e2", "from": "t2_root", "to": "t2_date", "relation": "展开", "edge_kind": "tree"},
            {"id": "e3", "from": "t2_date", "to": "t2_chk", "relation": "展开", "edge_kind": "tree"},
            {"id": "e4", "from": "t2_root", "to": "t2_svg", "relation": "展开", "edge_kind": "tree"},
        ],
    }

    expected_by_label = {n["label"]: (n["kind"], n["tag"], n["icon"]) for n in graph["nodes"]}
    for fmt in ("json", "md", "opml", "canvas", "xmind"):
        raw_bytes, _, fname = export_board_payload(
            fmt=fmt,
            board_id="b-bracket",
            title=title,
            body="",
            graph=graph,
        )
        imp = import_board_payload(
            filename=fname,
            fmt=fmt,
            content_base64=base64.b64encode(raw_bytes).decode("ascii"),
        )
        by_label = {n["label"]: n for n in imp.graph["nodes"]}
        for orig_label, (exp_kind, exp_tag, exp_icon) in expected_by_label.items():
            assert orig_label in by_label, f"{fmt} 往返吞掉了标题方括号：{orig_label!r} -> {list(by_label.keys())}"
            assert by_label[orig_label].get("tag") == exp_tag, f"{fmt} 往返篡改了 tag：{by_label[orig_label]}"
            assert by_label[orig_label].get("icon") == exp_icon, f"{fmt} 往返丢失了 icon：{by_label[orig_label]}"
            if fmt in ("json", "xmind"):
                assert by_label[orig_label].get("kind") == exp_kind



