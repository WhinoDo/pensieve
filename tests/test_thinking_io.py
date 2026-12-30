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


def test_plain_bracket_prefixes_preserved_in_md_opml_and_canvas() -> None:
    """R3-1 回归：无图标的 [P0]/[P1]/[0, 1]/[2027]/[WIP]/[v2.0] 等前缀在 MD/OPML/Canvas 导回时不得被误剥离为 tag。"""
    from server.thinking_io import import_canvas

    plain_labels = [
        "[0, 1] 归一化区间根标题",
        "[P0] 阻塞性 Bug：导出导回不得被吞掉前缀",
        "[P1] 次高优先级：验证单字母加数字方括号",
        "[2027] 年份方括号前缀验证",
        "[P0-严重] 带连字符的优先级前缀",
        "[WIP] 进行中模块重构",
        "[v2.0] 接口兼容边界",
    ]

    md_text = f"# {plain_labels[0]}\n\n" + "\n".join(f"- {label}" for label in plain_labels[1:]) + "\n- [议题] 标准中文标签识别\n- [根因假设] 自定义中文标签识别\n"
    md_imp = import_markdown(md_text)
    md_by_label = {n["label"]: n for n in md_imp.graph["nodes"]}
    for label in plain_labels:
        assert label in md_by_label, f"MD 误吞前缀：{label!r} -> {list(md_by_label.keys())}"
        assert md_by_label[label].get("tag") is None, f"MD 误提取 tag：{md_by_label[label]}"
    assert md_by_label["标准中文标签识别"]["kind"] == "issue"
    assert md_by_label["自定义中文标签识别"]["tag"] == "根因假设"

    opml_items = "".join(f'<outline text="{label}"/>' for label in plain_labels[1:])
    opml_text = (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<opml version="2.0"><head><title>括号前缀测试</title></head><body><outline text="{plain_labels[0]}">{opml_items}</outline></body></opml>'
    )
    opml_imp = import_opml(opml_text)
    opml_by_label = {n["label"]: n for n in opml_imp.graph["nodes"]}
    for label in plain_labels:
        assert label in opml_by_label, f"OPML 误吞前缀：{label!r} -> {list(opml_by_label.keys())}"
        assert opml_by_label[label].get("tag") is None, f"OPML 误提取 tag：{opml_by_label[label]}"

    canvas_payload = {
        "nodes": [
            {"id": f"c{idx}", "type": "text", "x": idx * 300, "y": 0, "width": 260, "height": 84, "text": label}
            for idx, label in enumerate(plain_labels)
        ],
        "edges": [
            {"id": f"e{idx}", "fromNode": "c0", "toNode": f"c{idx}"}
            for idx in range(1, len(plain_labels))
        ],
    }
    canvas_imp = import_canvas(json.dumps(canvas_payload, ensure_ascii=False))
    canvas_by_label = {n["label"]: n for n in canvas_imp.graph["nodes"]}
    for label in plain_labels:
        assert label in canvas_by_label, f"Canvas 误吞前缀：{label!r} -> {list(canvas_by_label.keys())}"
        assert canvas_by_label[label].get("tag") is None, f"Canvas 误提取 tag：{canvas_by_label[label]}"


def test_full_7_card_roundtrip_preserves_formula_ai_review_kind_and_card_count() -> None:
    """R3-2 回归：7 卡复杂画板在 md/xmind/canvas/opml/json 往返中无损保留 latex/ai_review/kind/tag/icon/节点数且不重复 AI 评价前缀。"""
    latex = r"\mathcal{L}(\theta) = \sum_{i=1}^{N} \frac{\alpha_i \cdot \exp(-x_i^2)}{1 + \beta_i} \le 1"
    title = 'D7极限往返与顶栏满载测试 <xml & "quote">'
    body = (
        "[0, 1] 归一化区间与 [P0] 前缀标题的往返保真验证。\n"
        r"数学公式：$$\mathcal{L}(\theta) = \sum_{i=1}^{N} \frac{\alpha_i \cdot \exp(-x_i^2)}{1 + \beta_i} \le 1$$"
    )
    graph = {
        "nodes": [
            {
                "id": "n1",
                "kind": "issue",
                "tag": "十二字长标签极限排障验证",
                "icon": "👩🏻‍💻",
                "label": '[0, 1] 归一化区间前缀标题与 <script> & "XML" 转义验证',
                "note": "包含 Markdown **加粗**、`行内代码` 与 & < > \"' 特殊字符",
                "parent_id": None,
                "origin": "node_input",
                "stage": "committed",
            },
            {
                "id": "n2",
                "kind": "issue",
                "tag": "超长十二字主题标签排版测",
                "icon": "👥",
                "label": "[P0] 高优先级方括号前缀标题（导出再导回不可被吞掉）",
                "parent_id": "n1",
                "origin": "node_input",
                "stage": "committed",
            },
            {
                "id": "n3",
                "kind": "option",
                "tag": "方案一架构选型长标签十字",
                "icon": "👷",
                "label": "[P1] 备选方案 A：保留原始前缀与属性",
                "parent_id": "n2",
                "origin": "node_input",
                "stage": "committed",
            },
            {
                "id": "n4",
                "kind": "option",
                "label": "[2027] 备选方案 B：兼容外部大纲格式",
                "parent_id": "n2",
                "origin": "node_input",
                "stage": "committed",
            },
            {
                "id": "n5",
                "kind": "conclusion",
                "tag": "最终审视结论长标签十一字",
                "icon": "🏳️‍🌈",
                "label": "结论：双端格式导出的数学公式与 XML 实体必须保持无损",
                "ai_review": "AI 评价：需重点验证 [0, 1] 与 [P0] 前缀在 OPML/Canvas/MD 往返时不被吞掉",
                "parent_id": "n1",
                "origin": "node_input",
                "stage": "committed",
            },
            {
                "id": "n6",
                "kind": "formula",
                "tag": "关键热力学推导公式十字符",
                "label": "目标函数与收敛边界推导 <x < y & z>",
                "latex": latex,
                "parent_id": "n1",
                "origin": "node_input",
                "stage": "committed",
            },
            {
                "id": "n7",
                "kind": "source",
                "label": 'RFC & SVG 规范参考 <xml attr="test">',
                "note": "https://example.com/spec?a=1&b=2",
                "parent_id": "n1",
                "origin": "reference",
                "stage": "committed",
            },
        ],
        "edges": [
            {"id": "e12", "from": "n1", "to": "n2", "relation": "展开", "edge_kind": "tree"},
            {"id": "e23", "from": "n2", "to": "n3", "relation": "展开", "edge_kind": "tree"},
            {"id": "e24", "from": "n2", "to": "n4", "relation": "展开", "edge_kind": "tree"},
            {"id": "e15", "from": "n1", "to": "n5", "relation": "展开", "edge_kind": "tree"},
            {"id": "e16", "from": "n1", "to": "n6", "relation": "展开", "edge_kind": "tree"},
            {"id": "e17", "from": "n1", "to": "n7", "relation": "展开", "edge_kind": "tree"},
        ],
    }

    expected_review_core = "需重点验证 [0, 1] 与 [P0] 前缀在 OPML/Canvas/MD 往返时不被吞掉"
    expected_by_label = {n["label"]: n for n in graph["nodes"]}

    for fmt in ("json", "md", "xmind", "canvas", "opml"):
        raw_bytes, _, fname = export_board_payload(
            fmt=fmt,
            board_id="b-r3-2",
            title=title,
            body=body,
            graph=graph,
        )
        if fmt != "xmind":
            exported_text = raw_bytes.decode("utf-8")
            assert "AI 评价：AI 评价：" not in exported_text, f"{fmt} 导出包含重复 AI 评价前缀"
        else:
            with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
                assert "AI 评价：AI 评价：" not in zf.read("content.json").decode("utf-8")
        if fmt == "opml":
            opml_text = raw_bytes.decode("utf-8")
            assert "∑ [关键热力学推导公式十字符]" in opml_text

        imp = import_board_payload(
            filename=fname,
            fmt=fmt,
            content_base64=base64.b64encode(raw_bytes).decode("ascii"),
        )
        assert len(imp.graph["nodes"]) == 7, (
            f"{fmt} 往返节点数异常：{len(imp.graph['nodes'])} != 7 -> {[n['label'] for n in imp.graph['nodes']]}"
        )
        by_label = {n["label"]: n for n in imp.graph["nodes"]}
        for orig_label, orig_node in expected_by_label.items():
            assert orig_label in by_label, f"{fmt} 丢失或篡改了节点：{orig_label!r} -> {list(by_label.keys())}"
            got = by_label[orig_label]
            assert got["kind"] == orig_node["kind"], f"{fmt} 节点 {orig_node['id']} kind 退化：{got['kind']} != {orig_node['kind']}"
            if orig_node.get("tag"):
                assert got.get("tag") == orig_node["tag"], f"{fmt} 节点 {orig_node['id']} tag 异常：{got.get('tag')}"
            if orig_node.get("icon"):
                assert got.get("icon") == orig_node["icon"], f"{fmt} 节点 {orig_node['id']} icon 异常：{got.get('icon')}"

        f_node = by_label["目标函数与收敛边界推导 <x < y & z>"]
        assert f_node.get("latex") == latex, f"{fmt} formula latex 丢失：{f_node}"
        assert "公式：" not in (f_node.get("note") or ""), f"{fmt} 公式退化塞入 note：{f_node}"

        c_node = by_label["结论：双端格式导出的数学公式与 XML 实体必须保持无损"]
        assert c_node.get("ai_review"), f"{fmt} ai_review 丢失：{c_node}"
        assert expected_review_core in c_node["ai_review"]
        assert "AI 评价：AI 评价：" not in c_node["ai_review"]
        assert "AI 评价：" not in (c_node.get("note") or ""), f"{fmt} ai_review 退化塞入 note：{c_node}"

        if fmt == "md":
            assert imp.title == title
            assert imp.body == body


def test_native_json_roundtrip_preserves_dev_status_and_drops_invalid() -> None:
    """R3-3 回归：原生 .pensieve-board.json 往返完整保留合法 dev_status 并过滤非法值。"""
    statuses = ["open", "investigating", "located", "verified", "pitfall"]
    graph = {
        "nodes": [
            {
                "id": f"ds_{idx}",
                "kind": "fact" if idx > 0 else "issue",
                "label": f"状态节点 {st}",
                "parent_id": None if idx == 0 else "ds_0",
                "dev_status": st,
            }
            for idx, st in enumerate(statuses)
        ]
        + [
            {
                "id": "ds_bad",
                "kind": "fact",
                "label": "非法状态节点",
                "parent_id": "ds_0",
                "dev_status": "bogus_status",
            }
        ],
        "edges": [],
    }
    raw_bytes, _, fname = export_board_payload(
        fmt="json",
        board_id="b-ds",
        title="排障状态往返测试",
        body="",
        graph=graph,
    )
    imp = import_board_payload(filename=fname, content_text=raw_bytes.decode("utf-8"))
    by_id = {n["id"]: n for n in imp.graph["nodes"]}
    for idx, st in enumerate(statuses):
        assert by_id[f"ds_{idx}"].get("dev_status") == st
    assert "dev_status" not in by_id["ds_bad"]


def test_research_dossier_keeps_conclusion_latex_attached_skips_empty_formula_and_escapes_backticks() -> None:
    """R3-2 回归：带公式结论的 LaTeX 紧跟自身结论、空公式卡不虚增计数、备注反引号不击穿行内代码。"""
    graph = {
        "nodes": [
            {
                "id": "n1",
                "kind": "issue",
                "label": "网关稳定性排查",
                "parent_id": None,
                "dev_status": "investigating",
                "note": "包含 | table | 与 ```python\nprint('<x>&y')\n``` 的备注",
            },
            {
                "id": "n4",
                "kind": "conclusion",
                "tag": "核心架构拍板结论十二字满",
                "label": "结论 A（含公式）",
                "parent_id": "n1",
                "latex": "E=mc^2",
                "ai_review": "需验证边界条件",
            },
            {
                "id": "n13",
                "kind": "conclusion",
                "tag": "普通结论",
                "label": "结论 B（无公式）",
                "parent_id": "n1",
            },
            {
                "id": "n6",
                "kind": "formula",
                "tag": "空公式边界卡",
                "label": "待补充公式占位测试",
                "parent_id": "n1",
                "latex": "",
            },
            {
                "id": "n7",
                "kind": "formula",
                "tag": "纯空白公式卡",
                "label": "仅含美元壳占位",
                "parent_id": "n1",
                "latex": "$$   $$",
            },
            {
                "id": "n8",
                "kind": "formula",
                "tag": "有效公式卡",
                "label": "尾延迟边界公式",
                "parent_id": "n1",
                "latex": r"T_{p99} \le \tau",
            },
            {
                "id": "n9",
                "kind": "fact",
                "label": "含反引号起始的排查备注",
                "parent_id": "n1",
                "dev_status": "pitfall",
                "note": "```bash\necho hi",
            },
        ],
        "edges": [],
    }
    raw_bytes, _, fname = export_board_payload(
        fmt="dossier",
        board_id="b-dossier-r3",
        title="研究汇编回归",
        body="",
        graph=graph,
    )
    assert fname.endswith(".dossier.md")
    md = raw_bytes.decode("utf-8")

    # 1) 顶部公式计数仅统计含非空 latex 的节点：n4 + n8 = 2（不含 n6、n7 空公式）
    assert "公式推导 **2** 处" in md, f"公式计数异常：{md}"

    # 2) n4 的 E=mc^2 必须紧跟结论 A，且出现在结论 B 之前
    idx_a = md.index("结论 A（含公式）")
    idx_latex_a = md.index("E=mc^2")
    idx_b = md.index("结论 B（无公式）")
    assert idx_a < idx_latex_a < idx_b, f"结论 A 的公式被错挂到结论 B 下：{md}"

    # 3) 空公式卡不得出现在「一、核心结论与公式速览」中
    sec1 = md.split("## 一、核心结论与公式速览", 1)[1].split("## 二、", 1)[0]
    assert "空公式边界卡" not in sec1
    assert "纯空白公式卡" not in sec1
    assert "有效公式卡" in sec1
    assert r"T_{p99} \le \tau" in sec1

    # 4) 备注里的 ```python 与起始 ```bash 必须使用更长的反引号包裹，不得破坏行内代码
    assert "（`包含 | table | 与 ```python`）" not in md
    assert "（````包含 | table | 与 ```python````）" in md
    assert "（```` ```bash ````）" in md


def test_xmind_roundtrip_preserves_multi_root_forest_without_ghost_root() -> None:
    """R3-3 回归：多根节点画板经 XMind 导出再导回后不得注入伪总根节点，需保持原节点数与多根森林拓扑。"""
    graph = {
        "nodes": [
            {"id": "n1", "kind": "issue", "tag": "主根议题", "label": "网关稳定性主根", "parent_id": None},
            {"id": "n2", "kind": "fact", "label": "子事实节点", "parent_id": "n1"},
            {"id": "n3", "kind": "conclusion", "label": "子结论节点", "parent_id": "n1"},
            {"id": "n12", "kind": "issue", "tag": "独立根议题", "label": "是否需要跨地域双活？", "parent_id": None},
            {"id": "n13", "kind": "formula", "label": "双活同步延迟公式", "parent_id": "n12", "latex": r"L = rtt + t_w"},
        ],
        "edges": [
            {"id": "e1", "from": "n1", "to": "n2", "relation": "展开", "edge_kind": "tree"},
            {"id": "e2", "from": "n1", "to": "n3", "relation": "展开", "edge_kind": "tree"},
            {"id": "e3", "from": "n12", "to": "n13", "relation": "推导", "edge_kind": "tree"},
            {"id": "er1", "from": "n13", "to": "n3", "relation": "佐证", "edge_kind": "reference_link"},
        ],
    }

    xmind_bytes, _, fname = export_board_payload(
        fmt="xmind",
        board_id="b-multi-root",
        title="多根XMind往返测试",
        body="",
        graph=graph,
    )
    assert fname.endswith(".xmind")

    # 校验 XMind 内部将多根森林放在 detached 中并显式标记虚拟总根
    with zipfile.ZipFile(io.BytesIO(xmind_bytes), "r") as zf:
        sheets = json.loads(zf.read("content.json").decode("utf-8"))
        root_topic = sheets[0]["rootTopic"]
        assert root_topic.get("pensieve_virtual_root") is True
        assert len(root_topic.get("children", {}).get("detached", [])) == 2
        assert not root_topic.get("children", {}).get("attached")

    imported = import_xmind_bytes(xmind_bytes)
    assert imported.title == "多根XMind往返测试"
    assert len(imported.graph["nodes"]) == 5, (
        f"节点数异常（疑似注入伪根节点）：{[n['label'] for n in imported.graph['nodes']]}"
    )
    roots = [n for n in imported.graph["nodes"] if n.get("parent_id") is None]
    assert len(roots) == 2
    assert {r["label"] for r in roots} == {"网关稳定性主根", "是否需要跨地域双活？"}
    assert any(e.get("edge_kind") == "reference_link" for e in imported.graph["edges"])
    by_label = {n["label"]: n for n in imported.graph["nodes"]}
    assert by_label["双活同步延迟公式"].get("latex") == r"L = rtt + t_w"


def test_dev_status_and_opml_reference_links_roundtrip_across_4_formats() -> None:
    """R3-4 回归：MD/Canvas/OPML/XMind 往返保留全部 5 种 dev_status，且 OPML 保留跨分支 reference_link 边。"""
    graph = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "网关稳定性主议题", "parent_id": None, "dev_status": "investigating"},
            {"id": "n2", "kind": "fact", "label": "连接池泄漏踩坑", "parent_id": "n1", "dev_status": "pitfall"},
            {"id": "n3", "kind": "option", "label": "限流熔断待排查项", "parent_id": "n1", "dev_status": "open"},
            {"id": "n4", "kind": "conclusion", "label": "双层缓存已验证结论", "parent_id": "n1", "dev_status": "verified"},
            {"id": "n5", "kind": "action", "label": "超时配置已定位节点", "parent_id": "n4", "dev_status": "located"},
            {"id": "n6", "kind": "fact", "label": "无状态普通卡片", "parent_id": "n1"},
            {"id": "n7", "kind": "source", "label": "Raft 论文参考节点", "parent_id": "n2"},
        ],
        "edges": [
            {"id": "e12", "from": "n1", "to": "n2", "relation": "展开", "edge_kind": "tree"},
            {"id": "e13", "from": "n1", "to": "n3", "relation": "展开", "edge_kind": "tree"},
            {"id": "e14", "from": "n1", "to": "n4", "relation": "展开", "edge_kind": "tree"},
            {"id": "e45", "from": "n4", "to": "n5", "relation": "展开", "edge_kind": "tree"},
            {"id": "e16", "from": "n1", "to": "n6", "relation": "展开", "edge_kind": "tree"},
            {"id": "e27", "from": "n2", "to": "n7", "relation": "引用", "edge_kind": "tree"},
            {"id": "er1", "from": "n7", "to": "n4", "relation": "佐证", "edge_kind": "reference_link"},
        ],
    }
    expected_statuses = {
        "网关稳定性主议题": "investigating",
        "连接池泄漏踩坑": "pitfall",
        "限流熔断待排查项": "open",
        "双层缓存已验证结论": "verified",
        "超时配置已定位节点": "located",
        "无状态普通卡片": None,
        "Raft 论文参考节点": None,
    }

    for fmt in ("md", "canvas", "opml", "xmind"):
        raw_bytes, _, fname = export_board_payload(
            fmt=fmt,
            board_id="b-r3-4",
            title="dev_status 与引用边往返测试",
            body="",
            graph=graph,
        )
        imp = import_board_payload(
            filename=fname,
            fmt=fmt,
            content_base64=base64.b64encode(raw_bytes).decode("ascii"),
        )
        assert len(imp.graph["nodes"]) == 7, (
            f"{fmt} 节点数异常：{[n['label'] for n in imp.graph['nodes']]}"
        )
        by_label = {n["label"]: n for n in imp.graph["nodes"]}
        for label, exp_st in expected_statuses.items():
            assert label in by_label, f"{fmt} 丢失节点：{label}"
            assert by_label[label].get("dev_status") == exp_st, (
                f"{fmt} 节点 {label!r} dev_status 异常：{by_label[label].get('dev_status')} != {exp_st}"
            )
        ref_edges = [e for e in imp.graph["edges"] if e.get("edge_kind") == "reference_link"]
        assert len(ref_edges) == 1, f"{fmt} reference_link 数量异常：{ref_edges}"
        id_to_label = {n["id"]: n["label"] for n in imp.graph["nodes"]}
        assert id_to_label[ref_edges[0]["from"]] == "Raft 论文参考节点"
        assert id_to_label[ref_edges[0]["to"]] == "双层缓存已验证结论"
        assert ref_edges[0]["relation"] == "佐证"


def test_note_with_ai_review_prefix_and_latex_block_not_hijacked_across_4_formats() -> None:
    """R3-5 回归：用户 note 中的「AI 评价：」与独立「$$...$$」段落往返不得被劫持为 ai_review 或 latex，且保留空行。"""
    n11_note = "AI 评价：这不是 AI 评价，而是用户写在 note 里的正文！"
    n14_note = "第一段说明。\n\n| 指标 | 数值 |\n| --- | --- |\n\n$$E = mc^2$$\n\n最后一段说明。"
    mixed_note = "AI 评价：备注里的伪评价行\n\n$$a^2 + b^2 = c^2$$"
    mixed_latex = r"\frac{1}{n}\sum_{i=1}^{n} x_i"
    mixed_review = "真实 AI 审视建议\n第二行补充"

    graph = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "备注防劫持测试根", "parent_id": None},
            {"id": "n11", "kind": "fact", "label": "备注含 AI 评价前缀", "parent_id": "n1", "note": n11_note},
            {"id": "n14", "kind": "fact", "label": "备注含表格与公式段", "parent_id": "n1", "note": n14_note},
            {
                "id": "n15",
                "kind": "conclusion",
                "label": "三字段并存卡片",
                "parent_id": "n1",
                "note": mixed_note,
                "latex": mixed_latex,
                "ai_review": mixed_review,
            },
        ],
        "edges": [
            {"id": "e1", "from": "n1", "to": "n11", "relation": "展开", "edge_kind": "tree"},
            {"id": "e2", "from": "n1", "to": "n14", "relation": "展开", "edge_kind": "tree"},
            {"id": "e3", "from": "n1", "to": "n15", "relation": "展开", "edge_kind": "tree"},
        ],
    }

    for fmt in ("md", "canvas", "opml", "xmind"):
        raw_bytes, _, fname = export_board_payload(
            fmt=fmt,
            board_id="b-r3-5",
            title="备注防劫持往返测试",
            body="",
            graph=graph,
        )
        imp = import_board_payload(
            filename=fname,
            fmt=fmt,
            content_base64=base64.b64encode(raw_bytes).decode("ascii"),
        )
        by_label = {n["label"]: n for n in imp.graph["nodes"]}

        got_n11 = by_label["备注含 AI 评价前缀"]
        assert got_n11.get("note") == n11_note, f"{fmt} n11 note 异常：{got_n11!r}"
        assert got_n11.get("ai_review") is None, f"{fmt} n11 被劫持写入 ai_review：{got_n11!r}"
        assert got_n11.get("latex") is None, f"{fmt} n11 意外写入 latex：{got_n11!r}"

        got_n14 = by_label["备注含表格与公式段"]
        assert got_n14.get("note") == n14_note, f"{fmt} n14 note 异常（含空行或 $$）：{got_n14!r}"
        assert got_n14.get("latex") is None, f"{fmt} n14 被劫持写入 latex：{got_n14!r}"
        assert got_n14.get("ai_review") is None, f"{fmt} n14 意外写入 ai_review：{got_n14!r}"

        got_n15 = by_label["三字段并存卡片"]
        assert got_n15.get("note") == mixed_note, f"{fmt} n15 note 异常：{got_n15!r}"
        assert got_n15.get("latex") == mixed_latex, f"{fmt} n15 latex 异常：{got_n15!r}"
        assert got_n15.get("ai_review") == mixed_review, f"{fmt} n15 ai_review 异常：{got_n15!r}"


def test_emoji_prefixed_priority_brackets_preserved_on_import() -> None:
    """R3-6 回归：带前导 Emoji 的 [P0]/[P1]/[P0-严重]/[v2.0] 等标题仍受优先级守卫保护，不得被吞为 tag。"""
    md_text = (
        "# 🚀 [P0] 启动核心服务\n\n"
        "## 🔥 [0, 1] 阈值边界\n\n"
        "- ✅ [P1] 回滚验证\n"
        "- 🎯 [2027] 规划\n"
        "- 🛠 [P0-严重] 崩溃修复\n"
        "- 📦 [v2.0] 兼容边界\n"
        "- 🩺 [故障现象] [P0] 真实自定义标签仍保留\n"
    )
    imp = import_markdown(md_text)
    by_label = {n["label"]: n for n in imp.graph["nodes"]}

    assert "[P0] 启动核心服务" in by_label, f"P0 被吞：{by_label}"
    assert by_label["[P0] 启动核心服务"].get("tag") is None
    assert by_label["[P0] 启动核心服务"].get("icon") == "🚀"

    assert "[0, 1] 阈值边界" in by_label
    assert by_label["[0, 1] 阈值边界"].get("tag") is None
    assert by_label["[0, 1] 阈值边界"].get("icon") == "🔥"

    assert "[P1] 回滚验证" in by_label, f"P1 被吞：{by_label}"
    assert by_label["[P1] 回滚验证"].get("tag") is None
    assert by_label["[P1] 回滚验证"]["kind"] == "action"

    assert "[2027] 规划" in by_label
    assert by_label["[2027] 规划"].get("tag") is None

    assert "[P0-严重] 崩溃修复" in by_label, f"P0-严重 被吞：{by_label}"
    assert by_label["[P0-严重] 崩溃修复"].get("tag") is None

    assert "[v2.0] 兼容边界" in by_label, f"v2.0 被吞：{by_label}"
    assert by_label["[v2.0] 兼容边界"].get("tag") is None

    assert "[P0] 真实自定义标签仍保留" in by_label
    assert by_label["[P0] 真实自定义标签仍保留"].get("tag") == "故障现象"
    assert by_label["[P0] 真实自定义标签仍保留"].get("icon") == "🩺"


def test_svg_badge_padding_latex_ellipsis_and_mermaid_escaping() -> None:
    """BUG-20a4e0-R3-10 回归：SVG 徽标按字素留足内边距、单行公式/标题截断加省略号，Mermaid 安全转义实体。"""
    import re

    graph = {
        "nodes": [
            {
                "id": "n1",
                "kind": "issue",
                "tag": "分布式架构一致策略核验",
                "icon": "🤖",
                "label": "[P0] 网关稳定性与一致性选型 <script>&\"' 测试",
                "parent_id": None,
            },
            {
                "id": "n4",
                "kind": "conclusion",
                "tag": "核心架构拍板结论十二字满",
                "icon": "👩🏽‍🔬",
                "dev_status": "verified",
                "label": "[0, 1] 双层缓存收敛结论与跨区域一致性边界校验",
                "latex": r"\frac{\partial L}{\partial w} = 2(y - \hat{y}) < \epsilon",
                "parent_id": "n1",
            },
            {
                "id": "n5",
                "kind": "formula",
                "tag": "尾延迟分位数数学推导式",
                "label": "尾延迟分位数推导",
                "latex": r"T_{p99} = \frac{\sum_{i=1}^{n} x_i}{n}",
                "parent_id": "n1",
            },
            {
                "id": "n_long_tag",
                "kind": "fact",
                "tag": "超长脏标签一二三四五六七八九十甲乙丙丁戊己庚辛",
                "icon": "👩🏽‍🔬",
                "dev_status": "pitfall",
                "label": "超长徽标截断边界测试",
                "parent_id": "n1",
            },
        ],
        "edges": [
            {"id": "e1", "from": "n1", "to": "n4", "relation": '收敛 <a&"b>', "edge_kind": "tree"},
            {"id": "e2", "from": "n1", "to": "n5", "relation": "推导", "edge_kind": "tree"},
            {"id": "e3", "from": "n1", "to": "n_long_tag", "relation": "边界", "edge_kind": "tree"},
        ],
    }

    svg_bytes, _, _ = export_board_payload(
        fmt="svg",
        board_id="b-r3-10",
        title="SVG 与 Mermaid 回归",
        body="",
        graph=graph,
    )
    svg_text = svg_bytes.decode("utf-8")

    # 1) n4 复合 Emoji + 12 字标签：实测文本宽约 144.7px，方签宽应 >= 165px（左右留白 >= 8px）且不撞右侧 dev_status 徽标
    n4_match = re.search(
        r'<rect x="[\d.]+" y="[\d.]+" width="([\d.]+)" height="18" rx="4"[^>]*/>'
        r'<text[^>]*>👩🏽‍🔬 核心架构拍板结论十二字满</text>',
        svg_text,
    )
    assert n4_match is not None, f"未找到完整 n4 徽标方签：{svg_text}"
    n4_badge_w = float(n4_match.group(1))
    assert n4_badge_w >= 165.0, f"n4 徽标方签过窄：{n4_badge_w}px"
    assert 14.0 + n4_badge_w <= 260.0 - 12.0 - 48.0, f"n4 徽标可能与 dev_status 撞边：{n4_badge_w}px"

    # 2) 超长脏标签经 _format_svg_badge 应保留完整复合 Emoji 并以省略号截断，不溢出卡片宽度
    from server.thinking_io import _format_svg_badge

    trunc_badge, trunc_w = _format_svg_badge("👩🏽‍🔬 超长脏标签一二三四五六七八九十甲乙丙丁戊己庚辛", "🕳️ 踩坑点")
    assert trunc_badge.startswith("👩🏽‍🔬 ")
    assert trunc_badge.endswith("…"), f"超长徽标应加省略号：{trunc_badge}"
    assert trunc_w <= 260.0 - 14.0 - 12.0 - 48.0

    # 3) 完整多行正文保留 + 纯 SVG 矢量数学公式排版（无 foreignObject，含 data-latex 与数学符号）
    plain_svg_text = re.sub(r"<[^>]+>", " ", svg_text)
    assert "<foreignObject" not in svg_text
    assert 'class="ps-math"' in svg_text
    assert r'data-latex="\frac{\partial L}{\partial w} = 2(y - \hat{y}) &lt; \epsilon"' in svg_text
    assert r'data-latex="T_{p99} = \frac{\sum_{i=1}^{n} x_i}{n}"' in svg_text
    assert "∂" in plain_svg_text and "ε" in plain_svg_text and "∑" in plain_svg_text
    assert r"\frac" not in plain_svg_text, f"服务端 SVG 不应直接输出原始 \\frac 代码：{plain_svg_text}"
    assert "[0, 1] 双层缓存收敛结论" in plain_svg_text and "边界校验" in plain_svg_text

    # 4) Mermaid 转义：<、>、&、"、' 必须统一安全转义，绝不出现 <script> 或 &&quot;
    mmd_bytes, _, _ = export_board_payload(
        fmt="mermaid",
        board_id="b-r3-10",
        title="SVG 与 Mermaid 回归",
        body="",
        graph=graph,
    )
    mmd_text = mmd_bytes.decode("utf-8")
    assert "<script>" not in mmd_text, mmd_text
    assert "&&quot;" not in mmd_text, mmd_text
    assert "&lt;script&gt;&amp;&quot;&apos; 测试" in mmd_text, mmd_text
    assert "收敛 &lt;a&amp;&quot;b&gt;" in mmd_text, mmd_text


def test_server_svg_dynamic_cards_title_safety_and_horizontal_avoidance() -> None:
    """服务端 SVG 与前端同步：动态分舱完整保留备注/AI审视/摘录/文献/连线标签，窄画板居中且标题不撞右侧计数，横向避障不压字。"""
    import re
    from server.thinking_io import render_board_svg

    narrow_graph = {
        "nodes": [
            {
                "id": "r1",
                "kind": "issue",
                "label": "Electron 桌面端导出高清位图 PNG 是否正常落盘且像素完整？",
                "note": "核查 pensieve://app CSP、data:image/svg+xml 与离屏光栅化。",
                "dev_status": "investigating",
                "parent_id": None,
            },
            {
                "id": "c1",
                "kind": "conclusion",
                "label": "主进程代理与离屏光栅化均需通过真实像素校验",
                "ai_review": "检查深色/浅色主题与公式卡片矢量排版。",
                "evidence": {"start": 0, "end": 12, "quote": "真实像素级闭环校验"},
                "dev_status": "verified",
                "parent_id": "r1",
            },
            {
                "id": "f1",
                "kind": "formula",
                "label": "缩放公式校验",
                "latex": r"s = \min\left(2, \frac{8192}{W}, \sqrt{\frac{33554432}{W \cdot H}}\right)",
                "parent_id": "c1",
            },
        ],
        "edges": [
            {"id": "e1", "from": "r1", "to": "c1", "relation": "收敛", "edge_kind": "tree"},
            {"id": "e2", "from": "c1", "to": "f1", "relation": "推导", "edge_kind": "tree"},
        ],
    }
    svg, width, _ = render_board_svg(
        title="Electron桌面端位图实测画板",
        graph=narrow_graph,
        references=[{"node_id": "c1", "title": "W3C SVG 2 规范摘要"}],
    )
    plain = re.sub(r"<[^>]+>", "", svg)
    assert ">Electron桌面端位图实测画板</text>" in svg
    assert width >= 480
    assert "核查 pensieve://app" in plain
    assert "真实像素级闭环校验" in plain
    assert "检查深色/浅色主题与公式卡片矢量排版" in plain
    assert "W3C SVG 2 规范摘要" in plain
    assert "收敛" in svg and "推导" in svg
    assert 'class="ps-math"' in svg and r"\frac" not in plain

    m_card = re.search(r'<rect x="([\d.]+)" y="[\d.]+" width="260"', svg)
    assert m_card is not None
    left_gap = float(m_card.group(1))
    right_gap = width - (left_gap + 260.0)
    assert abs(left_gap - right_gap) <= 2.0, f"窄画板应居中：left={left_gap}, right={right_gap}"

    long_svg, long_w, _ = render_board_svg(
        title="超长标题测试一二三四五六七八九十甲乙丙丁戊己庚辛壬癸子丑寅卯",
        graph={"nodes": [narrow_graph["nodes"][0]], "edges": []},
    )
    assert re.search(r'font-size="18"[^>]*>超长标题测试[^<]*…</text>', long_svg), long_svg
    assert long_w <= 600

    horiz_graph = {
        "nodes": [
            {"id": "hr", "kind": "issue", "label": "根", "parent_id": None},
            {"id": "h1", "kind": "conclusion", "label": "上卡", "note": "备注", "parent_id": "hr"},
            {"id": "h2", "kind": "fact", "label": "中卡", "parent_id": "hr"},
            {"id": "h3", "kind": "con", "label": "下卡", "parent_id": "hr"},
        ],
        "edges": [
            {"id": "he1", "from": "hr", "to": "h1", "relation": "收敛", "edge_kind": "tree"},
            {"id": "he2", "from": "hr", "to": "h2", "relation": "约束", "edge_kind": "tree"},
            {"id": "he3", "from": "hr", "to": "h3", "relation": "风险", "edge_kind": "tree"},
            {"id": "her1", "from": "h2", "to": "h1", "relation": "跨列佐证", "edge_kind": "reference_link"},
            {"id": "her2", "from": "h3", "to": "h1", "relation": "风险闭环", "edge_kind": "reference_link"},
        ],
    }
    hsvg, _, _ = render_board_svg(title="横向避障", graph=horiz_graph, layout_mode="horizontal")
    boxes = [
        (float(m.group(1)), float(m.group(2)), 260.0, float(m.group(3)))
        for m in re.finditer(r'<rect x="([\d.]+)" y="([\d.]+)" width="260" height="([\d.]+)" rx="8" fill="var\(--ps-card', hsvg)
    ]
    assert len(boxes) == 4
    for pm in re.finditer(
        r'<rect x="([\d.]+)" y="([\d.]+)" width="([\d.]+)" height="18" rx="4" fill="var\(--ps-card[^>]*/>'
        r'<text[^>]*>([^<]+)</text>',
        hsvg,
    ):
        px, py, pw, lbl = float(pm.group(1)), float(pm.group(2)), float(pm.group(3)), pm.group(4)
        for bx, by, bw, bh in boxes:
            assert not (px < bx + bw and px + pw > bx and py < by + bh and py + 18 > by), (
                f"横向模式胶囊「{lbl}」压盖卡片"
            )








