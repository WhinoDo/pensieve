"""AI 全局镜头导读与选卡全文问答单元测试（含纯只读零副作用验证）。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi.testclient import TestClient

from server.main import create_app
from server.thinking_graph import (
    MAX_CARD_CHAT_CONTEXT_CHARS,
    MockThinkingEngine,
    StripThinkTagFilter,
    ThinkingEngineBundle,
    ThinkingStreamClient,
    TourStreamParser,
    build_card_chat_messages,
    build_thinking_tour_messages,
    plan_structural_tour_stops,
    select_reasoning_profile,
)


def _make_client(tmp_path, *, engine: ThinkingEngineBundle | None = None) -> tuple[TestClient, Any]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    app = create_app(db_path=tmp_path / "tour-qa.db", auth_password="pw")
    if engine is not None:
        app.state.thinking_engine = engine
    else:
        mock = MockThinkingEngine(step_delay_ms=0.0)
        app.state.thinking_engine = ThinkingEngineBundle(gate_client=mock, stream_client=mock)
    client = TestClient(app)
    res = client.post("/api/login", json={"password": "pw"})
    assert res.status_code == 200
    return client, app.state.db


def _parse_sse(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    current_event = "message"
    for line in raw_text.splitlines():
        if line.startswith("event:"):
            current_event = line[6:].strip()
        elif line.startswith("data:"):
            payload = json.loads(line[5:].strip())
            events.append((current_event, payload))
    return events


def _sample_large_graph() -> dict[str, Any]:
    return {
        "nodes": [
            {"id": "n_root", "kind": "issue", "label": "如何重构本地推理架构以支持百卡大图浏览", "parent_id": None},
            {"id": "n_fact", "kind": "fact", "label": "现有视口最小缩放锁死 0.25", "parent_id": "n_root", "note": "节点超过 50 张无法看全貌"},
            {"id": "n_opt_a", "kind": "option", "label": "方案 A：纯前端缩略图导航", "parent_id": "n_root"},
            {"id": "n_opt_b", "kind": "option", "label": "方案 B：AI 全局导读自动运镜", "parent_id": "n_root"},
            {"id": "n_pro_b", "kind": "pro", "label": "按逻辑重点串讲而非机械平移", "parent_id": "n_opt_b"},
            {"id": "n_con_b", "kind": "con", "label": "模型若按 Token 速度切镜头会晃眼", "parent_id": "n_opt_b", "note": "需前端缓冲站点并按阅读节奏推进"},
            {"id": "n_concl", "kind": "conclusion", "label": "采用拓扑重点提取叠加流式讲解", "parent_id": "n_opt_b", "ai_review": "兼顾全局洞察与离线可用性，需防止用户手拖时镜头回抢。"},
            {"id": "n_act", "kind": "action", "label": "放宽 minZoom 到 0.12 并接入暂停按钮", "parent_id": "n_concl"},
            {"id": "n_ghost", "kind": "ghost_question", "label": "待思考：多主题森林是否要支持单树导读？", "parent_id": "n_root", "insert_skeleton": "关于单树导读："},
        ],
        "edges": [
            {"id": "e1", "from": "n_root", "to": "n_fact", "relation": "约束"},
            {"id": "e2", "from": "n_root", "to": "n_opt_a", "relation": "备选"},
            {"id": "e3", "from": "n_root", "to": "n_opt_b", "relation": "备选"},
            {"id": "e4", "from": "n_opt_b", "to": "n_pro_b", "relation": "支撑"},
            {"id": "e5", "from": "n_opt_b", "to": "n_con_b", "relation": "风险"},
            {"id": "e6", "from": "n_opt_b", "to": "n_concl", "relation": "结论"},
            {"id": "e7", "from": "n_concl", "to": "n_act", "relation": "行动"},
        ],
    }


def _db_table_counts(db: Any) -> dict[str, int]:
    rows = db._conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    counts: dict[str, int] = {}
    for row in rows:
        name = str(row["name"])
        cnt = db._conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
        counts[name] = int(cnt)
    return counts


def test_strip_think_tag_filter_across_chunks():
    flt = StripThinkTagFilter()
    chunks = ["<thi", "nk>先思考", "拓扑结构</th", "ink>\n\n", "全局", "总览正文。"]
    output = "".join(flt.feed(c) for c in chunks) + flt.flush()
    assert "<think>" not in output
    assert "先思考拓扑结构" not in output
    assert output == "全局总览正文。"


def test_plan_structural_tour_stops_and_parser():
    graph = _sample_large_graph()
    stops = plan_structural_tour_stops(graph)
    assert len(stops) >= 4
    assert stops[0]["kind"] == "overview"
    assert "n_root" in stops[0]["focus_node_ids"]
    assert "n_ghost" not in stops[0]["focus_node_ids"]

    titles = [s["title"] for s in stops]
    assert any("分叉" in t for t in titles)
    assert any("判断" in t or "行动" in t for t in titles)

    # 验证分段解析器在任意分块边界下能过滤无效 ID 并实时输出
    valid_ids = [n["id"] for n in graph["nodes"] if n["kind"] != "ghost_question"]
    parser = TourStreamParser(valid_node_ids=valid_ids, planned_stops=stops)
    raw = (
        "@@STEP|overview|ALL|全局总览\n"
        "整棵树围绕推理架构重构展开。\n"
        "@@STEP|milestone|n_opt_b,invalid_id,n_con_b|方案 B 与风险\n"
        "重点关注“方案 B”的晃眼风险与缓冲设计。\n"
    )
    events = []
    for i in range(0, len(raw), 7):
        events.extend(parser.feed(raw[i : i + 7]))
    events.extend(parser.flush())

    step_events = [p for kind, p in events if kind == "step"]
    delta_by_step: dict[int, str] = {}
    for kind, p in events:
        if kind == "delta":
            idx = p["step_index"]
            delta_by_step[idx] = delta_by_step.get(idx, "") + p["delta"]

    assert len(step_events) == 2
    assert step_events[0]["kind"] == "overview"
    assert step_events[1]["focus_node_ids"] == ["n_opt_b", "n_con_b"]
    assert "无效" not in delta_by_step[1]
    assert "晃眼风险" in delta_by_step[1]


def test_build_card_chat_messages_synthesizes_when_body_empty():
    graph = _sample_large_graph()
    messages = build_card_chat_messages(
        graph=graph,
        target_node_id="n_opt_b",
        question="它和其他方案比有什么核心风险？",
        body="",
        history=[
            {"role": "user", "content": "先总结这张卡"},
            {"role": "assistant", "content": "它是主干方案之一"},
        ],
    )
    assert len(messages) == 4
    user_context = messages[1]["content"]
    assert "方案 B：AI 全局导读自动运镜" in user_context
    assert "方案 A：纯前端缩略图导航" in user_context
    assert "模型若按 Token 速度切镜头会晃眼" in user_context
    assert "采用拓扑重点提取叠加流式讲解" in user_context
    assert len(user_context) <= MAX_CARD_CHAT_CONTEXT_CHARS
    assert "它和其他方案比有什么核心风险" in messages[-1]["content"]


def test_tour_and_card_chat_endpoints_are_strictly_read_only(tmp_path):
    mock = MockThinkingEngine(step_delay_ms=0.0)
    bundle = ThinkingEngineBundle(gate_client=mock, stream_client=mock)
    client, db = _make_client(tmp_path, engine=bundle)
    graph = _sample_large_graph()

    before_counts = _db_table_counts(db)

    # 1) 调用 AI 全局导读 SSE
    tour_res = client.post(
        "/api/thinking/tour",
        json={
            "diary_id": "board-tour-test",
            "body": "我们在评估如何让百卡大树更容易俯瞰和浏览。",
            "graph": graph,
            "seq": 1,
        },
    )
    assert tour_res.status_code == 200
    tour_events = _parse_sse(tour_res.text)
    tour_steps = [p for name, p in tour_events if name == "tour_step"]
    tour_deltas = [p for name, p in tour_events if name == "tour_delta"]
    assert len(tour_steps) >= 3
    assert tour_steps[0]["kind"] == "overview"
    assert len(tour_deltas) > 0
    assert any(name == "done" and p["steps_count"] == len(tour_steps) for name, p in tour_events)

    # 2) 调用选卡全文问答 SSE
    chat_res = client.post(
        "/api/thinking/card-chat",
        json={
            "diary_id": "board-tour-test",
            "target_node_id": "n_concl",
            "question": "请结合全文说明这条判断结论为什么成立？",
            "body": "我们在评估如何让百卡大树更容易俯瞰和浏览。",
            "graph": graph,
            "history": [],
            "seq": 2,
        },
    )
    assert chat_res.status_code == 200
    chat_events = _parse_sse(chat_res.text)
    chat_metas = [p for name, p in chat_events if name == "chat_meta"]
    chat_reply = "".join(p["delta"] for name, p in chat_events if name == "chat_delta")
    assert chat_metas and chat_metas[0]["read_only"] is True
    assert "全文脉络定位" in chat_reply
    assert "采用拓扑重点提取叠加流式讲解" in chat_reply
    assert any(name == "done" and p["read_only"] is True for name, p in chat_events)

    # 3) 断言所有数据库表行数严格不变（零副作用）
    after_counts = _db_table_counts(db)
    assert after_counts == before_counts


def test_tour_falls_back_to_structural_plan_when_model_offline(tmp_path):
    class _BrokenClient:
        base_url = "http://127.0.0.1:39999/v1"
        model = "offline"

        async def stream_tour(self, **_kwargs) -> AsyncIterator[tuple[str, dict[str, Any], float]]:
            raise RuntimeError("connection refused")
            yield  # pragma: no cover

    broken = _BrokenClient()
    bundle = ThinkingEngineBundle(gate_client=broken, stream_client=broken)
    client, _db = _make_client(tmp_path, engine=bundle)

    res = client.post(
        "/api/thinking/tour",
        json={
            "diary_id": "board-offline",
            "body": "",
            "graph": _sample_large_graph(),
            "seq": 1,
        },
    )
    assert res.status_code == 200
    events = _parse_sse(res.text)
    steps = [p for name, p in events if name == "tour_step"]
    done = next(p for name, p in events if name == "done")
    assert len(steps) >= 3
    assert steps[0]["fallback"] is True
    assert done["fallback"] is True


def test_stream_client_strips_think_block_for_tour():
    async def _handler(_request: httpx.Request) -> httpx.Response:
        sse_lines = [
            'data: {"choices":[{"delta":{"content":"<think>内部推理</think>@@STEP|overview|ALL|全景总览\\n"}}]}',
            'data: {"choices":[{"delta":{"content":"整树主线清晰。\\n@@STEP|milestone|n_root|起点"}}]}',
            'data: {"choices":[{"delta":{"content":"\\n这里是核心起点。"}}]}',
            "data: [DONE]",
        ]
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=("\n\n".join(sse_lines) + "\n\n").encode("utf-8"),
        )

    transport = httpx.MockTransport(_handler)
    client = ThinkingStreamClient(
        base_url="http://127.0.0.1:30000/v1",
        model="Qwen4-35B-A3B",
        transport=transport,
    )
    graph = _sample_large_graph()
    messages, planned = build_thinking_tour_messages(graph=graph)
    profile = select_reasoning_profile(3, 0.88)

    async def _collect():
        out = []
        async for ev_type, ev_payload, _tps in client.stream_tour(
            messages=messages,
            profile=profile,
            planned_stops=planned,
            valid_node_ids=[n["id"] for n in graph["nodes"] if n["kind"] != "ghost_question"],
        ):
            out.append((ev_type, ev_payload))
        return out

    items = asyncio.run(_collect())
    steps = [p for t, p in items if t == "step"]
    text = "".join(p["delta"] for t, p in items if t == "delta")
    assert len(steps) == 2
    assert "内部推理" not in text
    assert "<think>" not in text
    assert "整树主线清晰" in text
    assert "这里是核心起点" in text
