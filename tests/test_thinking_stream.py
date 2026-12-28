"""Phase 2：SGLang 双引擎客户端、SSE 流式图谱协议、旁路 RAG 隔离与 RadixAttention 前缀对齐测试。"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from server.main import create_app
from server.thinking_graph import (
    DecisionGateClient,
    MockThinkingEngine,
    NdjsonGraphOpParser,
    ReasoningProfile,
    ThinkingEngineBundle,
    ThinkingStreamClient,
    analyze_body_deletion,
    apply_graph_op,
    build_prefix_aligned_messages,
    build_thinking_response_format,
    is_qwen3_model,
    select_reasoning_profile,
    serialize_prefix_bytes,
    validate_evidence,
)


def _parse_sse(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    current_event = "message"
    data_lines: list[str] = []
    for line in raw_text.splitlines():
        if line.startswith("event:"):
            current_event = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].strip())
        elif line == "":
            if data_lines:
                events.append((current_event, json.loads("\n".join(data_lines))))
                current_event = "message"
                data_lines = []
    if data_lines:
        events.append((current_event, json.loads("\n".join(data_lines))))
    return events


def _insert_approved_memory(db: Any, item_id: str, text: str) -> None:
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
                f"pref-{item_id}",
                1,
                "pensieve",
                "preference",
                json.dumps({"note": text}, ensure_ascii=False),
                text,
                "approved",
                json.dumps({"memory_eligible": True, "export_eligible": True}),
                "{}",
                hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "2026-12-01T10:00:00Z",
                "2026-12-01T10:00:00Z",
            ),
        )


def test_qwen4_reasoning_profile_routing_and_forbids_medium():
    fast = select_reasoning_profile(2, 0.85)
    assert fast.effort == "off"
    assert (fast.temperature, fast.top_p, fast.top_k, fast.presence_penalty) == (0.7, 0.80, 20, 1.5)

    balanced = select_reasoning_profile(3, 0.90)
    assert balanced.effort == "low"
    assert (balanced.temperature, balanced.top_p, balanced.top_k, balanced.presence_penalty) == (1.0, 0.95, 20, 0.0)

    deep_by_score = select_reasoning_profile(5, 0.92)
    assert deep_by_score.effort == "high"

    deep_by_low_mass = select_reasoning_profile(1, 0.72)
    assert deep_by_low_mass.effort == "high"

    xhigh = select_reasoning_profile(5, 0.45, allow_xhigh=True)
    assert xhigh.effort == "xhigh"

    with pytest.raises(ValueError, match="reasoning_effort"):
        ReasoningProfile(effort="medium", temperature=1.0, top_p=0.95, top_k=20, presence_penalty=0.0)  # type: ignore[arg-type]


def test_ndjson_streaming_parser_ghost_limit_and_unicode_evidence():
    raw_text = "方案💡：使用零输出门控。风险是并发堆积。"
    good_quote = "方案💡：使用零输出门控"
    start = raw_text.index(good_quote)
    end = start + len(good_quote)

    assert validate_evidence(raw_text, {"start": start, "end": end, "quote": good_quote}) == {
        "start": start,
        "end": end,
        "quote": good_quote,
    }
    # 切片失配优雅降级返回 None，不抛错
    assert validate_evidence(raw_text, {"start": 0, "end": 4, "quote": "不存在"}) is None

    lines = [
        "```json",
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n1",
                "kind": "option",
                "label": "零输出门控",
                "parent_id": None,
                "evidence": {"start": start, "end": end, "quote": good_quote},
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n2",
                "kind": "con",
                "label": "并发堆积风险",
                "parent_id": "n1",
                "evidence": {"start": 0, "end": 3, "quote": "坏切片"},
            },
            ensure_ascii=False,
        ),
        "{malformed json line",
        json.dumps({"op": "upsert_node", "id": "g1", "kind": "ghost_question", "label": "盲点1", "parent_id": "n1", "insert_skeleton": "我觉得：______"}, ensure_ascii=False),
        json.dumps({"op": "upsert_node", "id": "g2", "kind": "ghost_question", "label": "盲点2", "parent_id": "n1"}, ensure_ascii=False),
        json.dumps({"op": "upsert_node", "id": "g3", "kind": "ghost_question", "label": "盲点3应被拦截", "parent_id": "n1"}, ensure_ascii=False),
        "```",
    ]
    payload = "\n".join(lines) + "\n"
    parser = NdjsonGraphOpParser(raw_text)
    collected: list[dict[str, Any]] = []
    # 模拟逐碎片流式抵达（每 7 字符切片）
    for i in range(0, len(payload), 7):
        collected.extend(parser.feed(payload[i : i + 7]))
    collected.extend(parser.flush())

    ids = [op["id"] for op in collected]
    assert ids == ["n1", "n2", "g1", "g2"]
    assert collected[0]["evidence"]["quote"] == good_quote
    assert "evidence" not in collected[1]  # 坏切片已降级隐藏
    assert collected[2]["insert_skeleton"] == "我觉得："


def test_http_dual_port_clients_skip_on_gate_no_and_stream_on_yes(tmp_path):
    """使用 httpx.MockTransport 验证真实 :30001 /v1/decisions 与 :30000 SSE 协议栈。"""
    gate_calls: list[dict[str, Any]] = []
    llm_calls: list[dict[str, Any]] = []
    gate_should_update = {"flag": False}

    def decision_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/decisions"
        body = json.loads(request.content.decode("utf-8"))
        gate_calls.append(body)
        return httpx.Response(
            200,
            json={
                "decisions": [
                    {"name": "should_update", "value": "yes" if gate_should_update["flag"] else "no", "label_mass": 0.94},
                    {"name": "thinking_move", "value": "branching", "label_mass": 0.91},
                    {"name": "complexity", "value": 3, "label_mass": 0.88},
                    {"name": "need_rag", "value": "no", "label_mass": 0.90},
                ]
            },
        )

    def llm_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content.decode("utf-8"))
        llm_calls.append(body)
        assert body["reasoning_effort"] in {"off", "low", "high", "xhigh"}
        assert body["reasoning_effort"] != "medium"
        ndjson_lines = [
            '{"op":"upsert_node","id":"n1","kind":"issue","label":"核心架构选型","parent_id":null,"evidence":{"start":0,"end":12,"quote":"我们需要对比两种推理架构"}}\n',
            '{"op":"upsert_node","id":"n2","kind":"option","label":"双端口 SGLang","parent_id":"n1"}\n',
            '{"op":"upsert_edge","id":"e1_2","from":"n1","to":"n2","relation":"备选路径"}\n',
        ]
        sse_body = "".join(
            f"data: {json.dumps({'choices': [{'delta': {'content': line}}]}, ensure_ascii=False)}\n\n"
            for line in ndjson_lines
        ) + "data: [DONE]\n\n"
        return httpx.Response(200, content=sse_body.encode("utf-8"), headers={"content-type": "text/event-stream"})

    app = create_app(db_path=tmp_path / "dual.db", auth_password="pw")
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=DecisionGateClient(transport=httpx.MockTransport(decision_handler)),
        stream_client=ThinkingStreamClient(transport=httpx.MockTransport(llm_handler)),
    )

    with TestClient(app) as client:
        app.state.job_worker.stop()
        # 未登录拒绝
        assert client.get("/api/thinking/checkpoints", params={"diary_id": "d1"}).status_code == 401
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        # 1) 门控判定 should_update=no -> 静默跳过，绝不调用 :30000
        res_skip = client.post(
            "/api/thinking/stream",
            json={"diary_id": "d1", "body": "嗯", "prev_body": "", "seq": 1},
        )
        assert res_skip.status_code == 200
        ev_skip = _parse_sse(res_skip.text)
        assert [name for name, _ in ev_skip] == ["gate", "done"]
        assert ev_skip[0][1]["should_update"] is False
        assert ev_skip[1][1]["skipped"] is True
        assert len(gate_calls) == 1
        assert len(llm_calls) == 0

        # 2) 门控判定 should_update=yes -> 流式返回 graph_op 与 checkpoint
        gate_should_update["flag"] = True
        res_ok = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d1",
                "body": "我们需要对比两种推理架构，方案 B 是双端口 SGLang。",
                "prev_body": "",
                "seq": 2,
            },
        )
        assert res_ok.status_code == 200
        ev_ok = _parse_sse(res_ok.text)
        names = [name for name, _ in ev_ok]
        assert names[0] == "gate"
        assert names.count("graph_op") == 3
        assert "checkpoint" in names
        assert names[-1] == "done"
        assert ev_ok[0][1]["effort"] == "low"
        assert len(llm_calls) == 1
        assert llm_calls[0]["reasoning_effort"] == "low"


def test_sidecar_rag_never_pollutes_main_prompt_until_explicit_pin_and_fault_isolation(tmp_path):
    app = create_app(db_path=tmp_path / "rag-iso.db", auth_password="pw")
    secret_marker = "HIST_MARKER_W7900D_SECRET"
    _insert_approved_memory(
        app.state.db,
        "item-secret",
        f"历史复盘记录：部署 SGLang 在 W7900D 上曾踩过显存碎片坑（{secret_marker}）。",
    )

    mock_engine = MockThinkingEngine(step_delay_ms=0)
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=mock_engine,
        stream_client=mock_engine,
    )

    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        # 第一轮：触发旁路 RAG，验证 rag_hint 推送给前端，但主模型 Prompt 严禁包含未确认的历史文本
        res1 = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "diary-iso",
                "diary_date": "2026-12-14",
                "body": "今天规划 SGLang 在 W7900D 上的离线部署方案，优势是显存 48GB 充足。",
                "prev_body": "",
                "seq": 1,
            },
        )
        assert res1.status_code == 200
        ev1 = _parse_sse(res1.text)
        rag_events = [data for name, data in ev1 if name == "rag_hint"]
        ckpt_events = [data for name, data in ev1 if name == "checkpoint"]
        assert len(rag_events) >= 1
        assert any(secret_marker in item["hint"]["snippet"] for item in rag_events)
        assert len(ckpt_events) == 1

        prompt1_blob = json.dumps(mock_engine.recorded_prompts[-1]["messages"], ensure_ascii=False)
        assert secret_marker not in prompt1_blob, "未确认的旁路 RAG 文本绝不能污染主模型 Prompt"

        # 用户主动点击「引入当前思考」后，下一轮 Prompt 才显式带上该参考锚点
        ckpt1 = ckpt_events[0]["checkpoint"]
        hint_payload = rag_events[0]["hint"]
        pin_res = client.post(
            "/api/thinking/pin-reference",
            json={
                "ckpt_id": ckpt1["ckpt_id"],
                "reference": {
                    "ref_id": hint_payload["ref_id"],
                    "source_type": hint_payload["source_type"],
                    "title": hint_payload["title"],
                    "snippet": hint_payload["snippet"],
                    "relation": hint_payload["relation"],
                },
            },
        )
        assert pin_res.status_code == 200
        assert len(pin_res.json()["checkpoint"]["pinned_rag"]) == 1

        res2 = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "diary-iso",
                "diary_date": "2026-12-14",
                "parent_ckpt_id": ckpt1["ckpt_id"],
                "body": "今天规划 SGLang 在 W7900D 上的离线部署方案，优势是显存 48GB 充足。但是需要限制静态显存比例避免碎片。",
                "prev_body": ckpt1["diary_body_snapshot"],
                "current_graph": ckpt1["graph"],
                "seq": 2,
            },
        )
        assert res2.status_code == 200
        prompt2_blob = json.dumps(mock_engine.recorded_prompts[-1]["messages"], ensure_ascii=False)
        assert secret_marker in prompt2_blob

        # 旁路 RAG 故障隔离：即便检索器直接抛错或极慢，主思考轨依然正常落库
        class BrokenRetriever:
            def __init__(self, _db: Any) -> None:
                pass

            def retrieve(self, *_args: Any, **_kwargs: Any) -> list[Any]:
                time.sleep(0.02)
                raise RuntimeError("simulated sidecar rag failure")

        app.state.thinking_engine = ThinkingEngineBundle(
            gate_client=mock_engine,
            stream_client=mock_engine,
            rag_retriever_factory=BrokenRetriever,  # type: ignore[arg-type]
        )
        res3 = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "diary-iso",
                "body": "验证旁路检索报错时主图谱仍然完整输出。",
                "prev_body": "",
                "seq": 3,
            },
        )
        assert res3.status_code == 200
        ev3 = _parse_sse(res3.text)
        assert any(name == "graph_op" for name, _ in ev3)
        assert any(name == "checkpoint" for name, _ in ev3)
        assert not any(name == "error" for name, _ in ev3)


def test_rollback_archives_branch_and_preserves_radix_prefix_bytes(tmp_path):
    """验证回退至 ckpt-1 后：ckpt-2/3 标为 archived 不删除，新分叉前缀与原分支逐字节一致。"""
    app = create_app(db_path=tmp_path / "radix.db", auth_password="pw")
    mock_engine = MockThinkingEngine(step_delay_ms=0)
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=mock_engine,
        stream_client=mock_engine,
    )

    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        # Step 1: 生成 ckpt-1
        body1 = "核心问题：如何设计低延迟实时思考图谱？"
        r1 = client.post(
            "/api/thinking/stream",
            json={"diary_id": "d-branch", "body": body1, "prev_body": "", "seq": 1},
        )
        ckpt1 = next(d["checkpoint"] for n, d in _parse_sse(r1.text) if n == "checkpoint")

        # Step 2: 从 ckpt-1 生成 ckpt-2，并记录主模型接收到的前序消息（不含最后一个实时 user 轮）
        body2 = body1 + "方案 A：直接让大模型每轮重绘整张 Mermaid 图。"
        r2 = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-branch",
                "parent_ckpt_id": ckpt1["ckpt_id"],
                "body": body2,
                "prev_body": body1,
                "current_graph": ckpt1["graph"],
                "seq": 2,
            },
        )
        ckpt2 = next(d["checkpoint"] for n, d in _parse_sse(r2.text) if n == "checkpoint")
        prefix_before_rollback = json.dumps(
            mock_engine.recorded_prompts[-1]["messages"][:-1],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

        # Step 3: 从 ckpt-2 手动打里程碑 ckpt-3
        r3 = client.post(
            "/api/thinking/checkpoints",
            json={
                "diary_id": "d-branch",
                "parent_ckpt_id": ckpt2["ckpt_id"],
                "diary_body_snapshot": body2 + "缺点是全图闪烁。",
                "graph": ckpt2["graph"],
            },
        )
        assert r3.status_code == 200
        ckpt3 = r3.json()

        # Step 4: 回退至 ckpt-1
        rb = client.post(
            "/api/thinking/rollback",
            json={
                "diary_id": "d-branch",
                "target_ckpt_id": ckpt1["ckpt_id"],
                "archive_note": "Mermaid 重绘方案会闪烁，切换为流式增量卡片",
            },
        )
        assert rb.status_code == 200
        rb_data = rb.json()
        assert rb_data["active_checkpoint"]["ckpt_id"] == ckpt1["ckpt_id"]
        assert set(rb_data["archived_ckpt_ids"]) == {ckpt2["ckpt_id"], ckpt3["ckpt_id"]}
        status_map = {c["ckpt_id"]: c["status"] for c in rb_data["checkpoints"]}
        assert status_map[ckpt1["ckpt_id"]] == "active"
        assert status_map[ckpt2["ckpt_id"]] == "archived"
        assert status_map[ckpt3["ckpt_id"]] == "archived"

        # Step 5: 从 ckpt-1 分叉写出 ckpt-2b，验证新分支名及 RadixAttention 前缀逐字节一致
        body2b = body1 + "方案 B：用 0.6B 门控 + 35B 流式输出增量 IBIS 卡片。"
        r2b = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-branch",
                "parent_ckpt_id": ckpt1["ckpt_id"],
                "body": body2b,
                "prev_body": body1,
                "current_graph": ckpt1["graph"],
                "seq": 3,
            },
        )
        ckpt2b = next(d["checkpoint"] for n, d in _parse_sse(r2b.text) if n == "checkpoint")
        assert ckpt2b["branch_name"] != ckpt1["branch_name"]
        assert ckpt2b["status"] == "active"

        prefix_after_rollback = json.dumps(
            mock_engine.recorded_prompts[-1]["messages"][:-1],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        assert prefix_after_rollback == prefix_before_rollback
        assert prefix_after_rollback == serialize_prefix_bytes([ckpt1])

        # GET /api/thinking/checkpoints 完整保留历史归档分支与新活动分支
        listed = client.get("/api/thinking/checkpoints", params={"diary_id": "d-branch"}).json()
        assert listed["active_ckpt_id"] == ckpt2b["ckpt_id"]
        assert len(listed["checkpoints"]) == 4

        # Step 6: 从 branch-2 切回之前归档的 ckpt-2 时，原兄弟活动分支 ckpt-2b 必须归档，保持唯一线性活动链
        rb_restore = client.post(
            "/api/thinking/rollback",
            json={
                "diary_id": "d-branch",
                "target_ckpt_id": ckpt2["ckpt_id"],
                "archive_note": "重新评估原方案 A",
            },
        )
        assert rb_restore.status_code == 200
        restored_data = rb_restore.json()
        assert restored_data["active_checkpoint"]["ckpt_id"] == ckpt2["ckpt_id"]
        assert ckpt2b["ckpt_id"] in restored_data["archived_ckpt_ids"]
        restored_status = {c["ckpt_id"]: c["status"] for c in restored_data["checkpoints"]}
        assert restored_status[ckpt1["ckpt_id"]] == "active"
        assert restored_status[ckpt2["ckpt_id"]] == "active"
        assert restored_status[ckpt3["ckpt_id"]] == "archived"
        assert restored_status[ckpt2b["ckpt_id"]] == "archived"

        # Step 7: 滑动实时归档（首次无备注）后，在当前活跃末端补填 archive_note，应更新挂在该节点下的最新已归档子链
        rb_scrub = client.post(
            "/api/thinking/rollback",
            json={
                "diary_id": "d-branch",
                "target_ckpt_id": ckpt1["ckpt_id"],
            },
        )
        assert rb_scrub.status_code == 200
        rb_patch_note = client.post(
            "/api/thinking/rollback",
            json={
                "diary_id": "d-branch",
                "target_ckpt_id": ckpt1["ckpt_id"],
                "archive_note": "滑动回退后补充放弃原因",
            },
        )
        assert rb_patch_note.status_code == 200
        patched_data = rb_patch_note.json()
        assert patched_data["archived_ckpt_ids"] == [ckpt2b["ckpt_id"]]
        notes_map = {c["ckpt_id"]: c["archive_note"] for c in patched_data["checkpoints"]}
        assert notes_map[ckpt2b["ckpt_id"]] == "滑动回退后补充放弃原因"


def test_ndjson_parser_strips_inline_think_blocks_and_decision_url_normalizes_v1(tmp_path):
    """验证内联 <think> 推理草稿不会被误解析，且 :30001/v1 不会拼出 /v1/v1/decisions。"""
    raw_text = "测试内联推理剥离与决策地址归一化。"
    parser = NdjsonGraphOpParser(raw_text)
    stream_text = (
        '<think>先想一下：{"op":"upsert_node","id":"fake","kind":"issue","label":"草稿不应上屏","parent_id":null}\n'
        "继续思考中…</think>\n"
        '{"op":"upsert_node","id":"real1","kind":"issue","label":"真实节点","parent_id":null}\n'
    )
    ops: list[dict[str, Any]] = []
    for idx in range(0, len(stream_text), 5):
        ops.extend(parser.feed(stream_text[idx : idx + 5]))
    ops.extend(parser.flush())
    assert [op["id"] for op in ops] == ["real1"]

    seen_paths: list[str] = []

    def decision_handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        return httpx.Response(
            200,
            json={
                "decisions": [
                    {"name": "should_update", "value": "yes", "label_mass": 0.9},
                    {"name": "thinking_move", "value": "weighing", "label_mass": 0.9},
                    {"name": "complexity", "value": 4, "label_mass": 0.9},
                    {"name": "need_rag", "value": "no", "label_mass": 0.9},
                ]
            },
        )

    def llm_handler(_request: httpx.Request) -> httpx.Response:
        chunks = [
            {"choices": [{"delta": {"reasoning_content": "先分析上下文中的核心权衡。"}}]},
            {"choices": [{"delta": {"content": '{"op":"upsert_node","id":"n1","kind":"issue","label":"权衡节点","parent_id":null}\n'}}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens_details": {"cached_tokens": 128}}},
        ]
        sse = "".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks) + "data: [DONE]\n\n"
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    app = create_app(db_path=tmp_path / "think-block.db", auth_password="pw")
    stream_client = ThinkingStreamClient(transport=httpx.MockTransport(llm_handler))
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=DecisionGateClient(
            base_url="http://127.0.0.1:30001/v1/",
            transport=httpx.MockTransport(decision_handler),
        ),
        stream_client=stream_client,
    )

    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200
        res = client.post(
            "/api/thinking/stream",
            json={"diary_id": "d-think", "body": raw_text, "prev_body": "", "seq": 1},
        )
        assert res.status_code == 200
        assert seen_paths == ["/v1/decisions"]
        events = _parse_sse(res.text)
        ckpts = [d["checkpoint"] for n, d in events if n == "checkpoint"]
        assert len(ckpts) == 1
        assert ckpts[0]["metrics"]["cache_hit"] is True
        assert ckpts[0]["metrics"]["tok_per_sec"] > 0

        # 跨日记传入 parent_ckpt_id 时自动隔离，绝不泄漏其他日记的检查点内容
        res_other = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-other",
                "parent_ckpt_id": ckpts[0]["ckpt_id"],
                "body": "另一篇独立日记的思考。",
                "prev_body": "",
                "seq": 2,
            },
        )
        assert res_other.status_code == 200
        other_ckpts = [d["checkpoint"] for n, d in _parse_sse(res_other.text) if n == "checkpoint"]
        assert len(other_ckpts) == 1
        assert other_ckpts[0]["parent_ckpt_id"] is None


def test_qwen3_thinking_switch_payload_and_qwen4_zero_regression(tmp_path):
    """验证 Qwen3 平替模型改传 chat_template_kwargs.enable_thinking 且不传 reasoning_effort，同时保持 Qwen4 零退化。"""
    assert is_qwen3_model("Qwen/Qwen3-4B-FP8") is True
    assert is_qwen3_model("qwen/qwen3-8b-awq") is True
    assert is_qwen3_model("/home/user/models/QWEN3-4B-FP8") is True
    assert is_qwen3_model("Qwen4-35B-A3B") is False
    assert is_qwen3_model("RadixArk/Qwen4-35B-A3B-NVFP4") is False
    assert is_qwen3_model("") is False

    sample_messages = [{"role": "user", "content": "测试消息"}]

    # Qwen3（无短思考预算）：off/low -> enable_thinking=False（极速直出）；high/xhigh -> enable_thinking=True；全档位不传 reasoning_effort
    qwen3_client = ThinkingStreamClient(model="Qwen/Qwen3-4B-FP8")
    p_off = qwen3_client.build_request_payload(messages=sample_messages, profile=select_reasoning_profile(1, 0.95))
    assert p_off["chat_template_kwargs"] == {"enable_thinking": False}
    assert "reasoning_effort" not in p_off

    p_low = qwen3_client.build_request_payload(messages=sample_messages, profile=select_reasoning_profile(3, 0.90))
    assert p_low["chat_template_kwargs"] == {"enable_thinking": False}
    assert "reasoning_effort" not in p_low

    p_high = qwen3_client.build_request_payload(messages=sample_messages, profile=select_reasoning_profile(5, 0.90))
    assert p_high["chat_template_kwargs"] == {"enable_thinking": True}
    assert p_high["max_tokens"] == 2048
    assert "reasoning_effort" not in p_high

    p_xhigh = qwen3_client.build_request_payload(
        messages=sample_messages,
        profile=select_reasoning_profile(5, 0.40, allow_xhigh=True),
    )
    assert p_xhigh["chat_template_kwargs"] == {"enable_thinking": True}
    assert p_xhigh["max_tokens"] == 2048
    assert "reasoning_effort" not in p_xhigh

    # Qwen4（比赛 48GB 默认配置）：传 reasoning_effort，不附带 chat_template_kwargs，
    # 且按档位分配 thinking_budget 与充足 max_tokens（保证 max_tokens - thinking_budget >= 2048 专供 XGrammar JSON）
    qwen4_client = ThinkingStreamClient(model="Qwen4-35B-A3B")
    assert qwen4_client.timeout == 120.0
    assert qwen3_client.timeout == 45.0
    q4_off = qwen4_client.build_request_payload(messages=sample_messages, profile=select_reasoning_profile(2, 0.92))
    assert q4_off["reasoning_effort"] == "off"
    assert q4_off["max_tokens"] == 1536
    assert "custom_params" not in q4_off
    assert "chat_template_kwargs" not in q4_off

    q4_low = qwen4_client.build_request_payload(messages=sample_messages, profile=select_reasoning_profile(3, 0.92))
    assert q4_low["reasoning_effort"] == "low"
    assert q4_low["max_tokens"] == 2560
    assert q4_low["custom_params"] == {"thinking_budget": 512}
    assert q4_low["max_tokens"] - q4_low["custom_params"]["thinking_budget"] >= 2048

    q4_high = qwen4_client.build_request_payload(messages=sample_messages, profile=select_reasoning_profile(5, 0.70))
    assert q4_high["reasoning_effort"] == "high"
    assert q4_high["max_tokens"] == 3584
    assert q4_high["custom_params"] == {"thinking_budget": 1024}
    assert q4_high["max_tokens"] - q4_high["custom_params"]["thinking_budget"] >= 2560

    q4_xhigh = qwen4_client.build_request_payload(
        messages=sample_messages,
        profile=select_reasoning_profile(5, 0.40, allow_xhigh=True),
    )
    assert q4_xhigh["reasoning_effort"] == "xhigh"
    assert q4_xhigh["max_tokens"] == 4096
    assert q4_xhigh["custom_params"] == {"thinking_budget": 1536}
    assert q4_xhigh["max_tokens"] - q4_xhigh["custom_params"]["thinking_budget"] >= 2560
    assert "chat_template_kwargs" not in q4_xhigh

    # 端到端 SSE 校验：若服务端严格拒绝 Qwen3 请求中的 reasoning_effort（模拟 422），effort=off 与 effort=high 均可正常流式出图
    gate_complexity = {"score": 1, "mass": 0.95}
    captured_llm_payloads: list[dict[str, Any]] = []

    def decision_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "decisions": [
                    {"name": "should_update", "value": "yes", "label_mass": 0.95},
                    {"name": "thinking_move", "value": "branching", "label_mass": 0.92},
                    {"name": "complexity", "value": gate_complexity["score"], "label_mass": gate_complexity["mass"]},
                    {"name": "need_rag", "value": "no", "label_mass": 0.91},
                ]
            },
        )

    def strict_qwen3_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if "reasoning_effort" in body:
            return httpx.Response(422, json={"detail": "reasoning_effort not supported by Qwen3 template"})
        captured_llm_payloads.append(body)
        sse_line = '{"op":"upsert_node","id":"n_q3","kind":"issue","label":"4070S 平替联调","parent_id":null}\n'
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': sse_line}}]}, ensure_ascii=False)}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    app = create_app(db_path=tmp_path / "qwen3-compat.db", auth_password="pw")
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=DecisionGateClient(transport=httpx.MockTransport(decision_handler)),
        stream_client=ThinkingStreamClient(
            model="qwen/qwen3-4b-fp8",
            transport=httpx.MockTransport(strict_qwen3_handler),
        ),
    )

    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        # 1) complexity=1, mass=0.95 -> effort=off -> enable_thinking=False（零 <think> 极速直出）
        res_off = client.post(
            "/api/thinking/stream",
            json={"diary_id": "d-q3", "body": "本地 4070S 联调极速直出测试。", "prev_body": "", "seq": 1},
        )
        assert res_off.status_code == 200
        ev_off = _parse_sse(res_off.text)
        assert ev_off[0][0] == "gate" and ev_off[0][1]["effort"] == "off"
        assert any(name == "graph_op" and data["op"]["id"] == "n_q3" for name, data in ev_off)
        assert captured_llm_payloads[-1]["chat_template_kwargs"] == {"enable_thinking": False}
        assert "reasoning_effort" not in captured_llm_payloads[-1]

        # 2) complexity=5, mass=0.70 -> effort=high -> enable_thinking=True
        gate_complexity["score"] = 5
        gate_complexity["mass"] = 0.70
        res_high = client.post(
            "/api/thinking/stream",
            json={"diary_id": "d-q3", "body": "本地 4070S 联调极速直出测试。但需要权衡显存与吞吐。", "prev_body": "", "seq": 2},
        )
        assert res_high.status_code == 200
        ev_high = _parse_sse(res_high.text)
        assert ev_high[0][0] == "gate" and ev_high[0][1]["effort"] == "high"
        assert captured_llm_payloads[-1]["chat_template_kwargs"] == {"enable_thinking": True}
        assert "reasoning_effort" not in captured_llm_payloads[-1]


def test_decision_gate_client_sglang_v1_answers_protocol():
    """验证 DecisionGateClient 发送 SGLang 1.0 严格 schema（input/id/question/options/levels）并正确解析 answers。"""
    import asyncio
    from server.memory.sidecar_rag import SidecarCandidate

    seen_payloads: list[dict[str, Any]] = []

    def sglang_v1_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        assert "input" in body and "context" not in body
        q_ids = [q["id"] for q in body["questions"]]
        if q_ids == ["should_update", "thinking_move", "complexity", "need_rag", "topology"]:
            assert "options" in body["questions"][1]
            assert "levels" in body["questions"][2] and len(body["questions"][2]["levels"]) == 5
            assert "options" in body["questions"][4] and len(body["questions"][4]["options"]) == 5
            return httpx.Response(
                200,
                json={
                    "object": "decisions",
                    "model": body["model"],
                    "prompt_format_version": 1,
                    "answers": {
                        "should_update": {"type": "yes_no", "probabilities": {"yes": 0.92, "no": 0.08}, "label_mass": 0.97},
                        "thinking_move": {"type": "choice", "choice": "weighing", "probabilities": {"framing": 0.05, "branching": 0.10, "weighing": 0.80, "concluding": 0.05}, "label_mass": 0.95},
                        # 0-based score=2.2 -> 1-based complexity=3 (effort=low)
                        "complexity": {"type": "score", "score": 2.2, "probabilities": {"0": 0.02, "1": 0.18, "2": 0.45, "3": 0.28, "4": 0.07}, "label_mass": 0.93},
                        "need_rag": {"type": "yes_no", "probabilities": {"yes": 0.84, "no": 0.16}, "label_mass": 0.96},
                        "topology": {"type": "choice", "choice": "tradeoff_decision", "probabilities": {"concept_hierarchy": 0.03, "causal_derivation": 0.03, "tradeoff_decision": 0.86, "action_breakdown": 0.04, "free_reflection": 0.04}, "label_mass": 0.94},
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "object": "decisions",
                "model": body["model"],
                "prompt_format_version": 1,
                "answers": {
                    "rel_0": {"type": "yes_no", "probabilities": {"yes": 0.88, "no": 0.12}, "label_mass": 0.94},
                    "tag_0": {"type": "choice", "choice": "similar_case", "probabilities": {"similar_case": 0.85, "view_shift": 0.10, "archived_attempt": 0.05}, "label_mass": 0.91},
                },
            },
        )

    gate_client = DecisionGateClient(transport=httpx.MockTransport(sglang_v1_handler))
    decision = asyncio.run(
        gate_client.evaluate_turn(body="对比两个方案的利弊与显存代价。", prev_body="", graph_summary='{"nodes":[],"edges":[]}')
    )
    assert decision.fallback is False
    assert decision.should_update is True
    assert decision.thinking_move == "weighing"
    assert decision.complexity == 3
    assert decision.need_rag is True
    assert decision.profile.effort == "low"

    # 短随笔且无对比/权衡关键词时自动收口到 complexity <= 2 -> effort="off"（极速直出）
    short_decision = asyncio.run(
        gate_client.evaluate_turn(body="大家上课啦几点睡啊", prev_body="", graph_summary='{"nodes":[],"edges":[]}')
    )
    assert short_decision.fallback is False
    assert short_decision.complexity == 2
    assert short_decision.profile.effort == "off"

    hints = asyncio.run(
        gate_client.filter_sidecar_candidates(
            query="对比显存代价",
            candidates=[
                SidecarCandidate(
                    ref_id="item:1",
                    source_type="dataset_item",
                    source_id="1",
                    title="部署复盘",
                    snippet="4070S 显存配比 0.15 + 0.65",
                    full_text="4070S 显存配比 0.15 + 0.65",
                    created_at="2026-12-01T00:00:00Z",
                    score=0.7,
                )
            ],
            target_node_id="n1",
        )
    )
    assert len(hints) == 1
    assert hints[0].relation == "similar_case"
    assert hints[0].confidence == pytest.approx(0.88, abs=1e-4)


def test_body_deletion_analysis_thresholds_and_remove_node_dangling_cleanup():
    """验证正文删减检测阈值（不误伤改错字，精准捕获句段删减）以及 remove_node 悬空子节点清理。"""
    # 1) 仅修改 1-2 个错字或删掉 2 个语气词：不视为明显缩短
    minor_edit = analyze_body_deletion(
        "核心问题：如何在本地低延迟生成实时思考图谱呢？方案 A 是使用双端口 SGLang。",
        "核心问题：如何在本地低延迟生成实时思考图谱？方案 A 是用双端口 SGLang。",
    )
    assert minor_edit.is_significant is False

    # 2) 长文档中删除整句（>= 8 非空白字）：判定明显缩短并提取删减内容
    mid_del = analyze_body_deletion(
        "第一段：核心目标明确。\n第二段：备选方案 C 采用全量重绘但闪烁严重。\n第三段：继续推进方案 B。",
        "第一段：核心目标明确。\n第三段：继续推进方案 B。",
    )
    assert mid_del.is_significant is True
    assert "备选方案 C 采用全量重绘但闪烁严重" in mid_del.deleted_text
    assert mid_del.added_text == ""

    # 3) 短笔记删去 >= 4 字且占比 >= 15%：判定明显缩短
    short_del = analyze_body_deletion("方案A本地运行，担心显存爆掉", "方案A本地运行")
    assert short_del.is_significant is True
    assert "担心显存爆掉" in short_del.deleted_text

    # 4) apply_graph_op remove_node：级联清理挂在被删节点下的悬空 ghost_question，并重挂存活实线子节点
    graph = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "根议题", "parent_id": None},
            {"id": "n2", "kind": "option", "label": "待删方案", "parent_id": "n1"},
            {"id": "g1", "kind": "ghost_question", "label": "附着在待删方案上的盲点", "parent_id": "n2"},
            {"id": "n3", "kind": "fact", "label": "仍被正文支撑的事实", "parent_id": "n2"},
        ],
        "edges": [
            {"id": "e1", "from": "n1", "to": "n2", "relation": "备选路径"},
            {"id": "e2", "from": "n2", "to": "g1", "relation": "待追问"},
            {"id": "e3", "from": "n2", "to": "n3", "relation": "前提约束"},
        ],
    }
    after = apply_graph_op(graph, {"op": "remove_node", "id": "n2"})
    ids = {n["id"] for n in after["nodes"]}
    assert ids == {"n1", "n3"}
    n3 = next(n for n in after["nodes"] if n["id"] == "n3")
    assert n3["parent_id"] == "n1"
    assert any(e["from"] == "n1" and e["to"] == "n3" for e in after["edges"])
    assert not any(e["from"] == "n2" or e["to"] == "n2" or e["to"] == "g1" for e in after["edges"])

    # 5) apply_graph_op remove_node(cascade=True)：连同所有实线子孙节点整条分支级联删除
    after_cascade = apply_graph_op(graph, {"op": "remove_node", "id": "n2", "cascade": True})
    assert {n["id"] for n in after_cascade["nodes"]} == {"n1"}
    assert after_cascade["edges"] == []


def test_significant_deletion_auto_passes_gate_and_reconciles_inductive_cards(tmp_path):
    """验证正文明显缩短时自动放行 0.6B 门控（即使返回 no）、主 Prompt 附带删减内容并保留前缀缓存、模型 remove_node 生效。"""
    gate_requests: list[dict[str, Any]] = []
    llm_requests: list[dict[str, Any]] = []

    def gate_says_no_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        gate_requests.append(body)
        return httpx.Response(
            200,
            json={
                "decisions": [
                    {"name": "should_update", "value": "no", "label_mass": 0.92},
                    {"name": "thinking_move", "value": "weighing", "label_mass": 0.89},
                    {"name": "complexity", "value": 2, "label_mass": 0.90},
                    {"name": "need_rag", "value": "yes", "label_mass": 0.85},
                ]
            },
        )

    def llm_remove_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        llm_requests.append(body)
        ndjson_lines = [
            '{"op":"remove_node","id":"n_inductive"}\n',
        ]
        sse = "".join(
            f"data: {json.dumps({'choices': [{'delta': {'content': line}}]}, ensure_ascii=False)}\n\n"
            for line in ndjson_lines
        ) + "data: [DONE]\n\n"
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    app = create_app(db_path=tmp_path / "deletion-sync.db", auth_password="pw")
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=DecisionGateClient(transport=httpx.MockTransport(gate_says_no_handler)),
        stream_client=ThinkingStreamClient(transport=httpx.MockTransport(llm_remove_handler)),
    )

    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        full_body = "核心议题：优化桌面端思考图谱同步速度。另外我还担心云端 API 费用过高以及断网时无法使用。"
        short_body = "核心议题：优化桌面端思考图谱同步速度。"
        initial_graph = {
            "nodes": [
                {
                    "id": "n1",
                    "kind": "issue",
                    "label": "优化桌面端思考图谱同步速度",
                    "parent_id": None,
                    "evidence": {"start": 0, "end": 19, "quote": "核心议题：优化桌面端思考图谱同步速度"},
                },
                {
                    "id": "n_inductive",
                    "kind": "con",
                    "label": "依赖外部云端接口存在成本与离线风险",
                    "parent_id": "n1",
                },
                {
                    "id": "g_orphan",
                    "kind": "ghost_question",
                    "label": "待思考：云端预算上限是多少？",
                    "parent_id": "n_inductive",
                },
            ],
            "edges": [
                {"id": "e1", "from": "n1", "to": "n_inductive", "relation": "潜在顾虑"},
                {"id": "e2", "from": "n_inductive", "to": "g_orphan", "relation": "待追问"},
            ],
        }

        # 先落一个历史 Checkpoint 验证前缀字节不变性
        ckpt1_res = client.post(
            "/api/thinking/checkpoints",
            json={
                "diary_id": "d-del",
                "parent_ckpt_id": None,
                "diary_body_snapshot": full_body,
                "graph": initial_graph,
            },
        )
        assert ckpt1_res.status_code == 200
        ckpt1 = ckpt1_res.json()

        # 删掉后半句：尽管 0.6B 返回 should_update=no，后端仍自动放行并附带「本轮删减内容」
        res = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-del",
                "parent_ckpt_id": ckpt1["ckpt_id"],
                "body": short_body,
                "prev_body": full_body,
                "current_graph": initial_graph,
                "seq": 2,
            },
        )
        assert res.status_code == 200
        events = _parse_sse(res.text)
        gate_ev = next(d for n, d in events if n == "gate")
        assert gate_ev["should_update"] is True
        assert gate_ev["need_rag"] is False  # 纯删减不误唤醒旁路 RAG

        op_evs = [d["op"] for n, d in events if n == "graph_op"]
        assert op_evs == [{"op": "remove_node", "id": "n_inductive"}]

        # 验证主模型 Prompt：历史前缀逐字节对齐 RadixAttention，末轮显式包含删减片段与 remove_node 指令
        assert len(llm_requests) == 1
        sent_messages = llm_requests[0]["messages"]
        prefix_bytes = json.dumps(
            sent_messages[:-1], ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        assert prefix_bytes == serialize_prefix_bytes([ckpt1])
        live_user_msg = sent_messages[-1]["content"]
        assert "本轮删减内容：" in live_user_msg
        assert "云端 API 费用过高" in live_user_msg
        assert "remove_node" in live_user_msg

        # 验证新落库 Checkpoint 中归纳卡及悬空盲点均被清理，而历史 ckpt1 仍完整保留
        ckpt_evs = [d["checkpoint"] for n, d in events if n == "checkpoint"]
        assert len(ckpt_evs) == 1
        new_node_ids = [n["id"] for n in ckpt_evs[0]["graph"]["nodes"]]
        assert new_node_ids == ["n1"]

        # 验证 build_prefix_aligned_messages 未传 deleted_text 时保持原格式
        normal_msgs = build_prefix_aligned_messages([ckpt1], current_body=full_body + "补充说明。", current_graph=initial_graph)
        assert "本轮删减内容：" not in normal_msgs[-1]["content"]

    # 同步验证 MockThinkingEngine 在删减对账时也能自动移除不再受支撑的无 evidence 归纳卡
    mock_app = create_app(db_path=tmp_path / "deletion-mock.db", auth_password="pw")
    mock_engine = MockThinkingEngine(step_delay_ms=0)
    mock_app.state.thinking_engine = ThinkingEngineBundle(gate_client=mock_engine, stream_client=mock_engine)
    with TestClient(mock_app) as mock_client:
        mock_app.state.job_worker.stop()
        assert mock_client.post("/api/login", json={"password": "pw"}).status_code == 200
        res_mock = mock_client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-mock-del",
                "body": "核心议题：优化本地推理延迟。",
                "prev_body": "核心议题：优化本地推理延迟。另外云端费用高昂且离线不可用。",
                "current_graph": {
                    "nodes": [
                        {"id": "n_root", "kind": "issue", "label": "核心议题：优化本地推理延迟", "parent_id": None},
                        {"id": "n_cloud", "kind": "con", "label": "云端费用高昂且离线不可用", "parent_id": "n_root"},
                    ],
                    "edges": [{"id": "e1", "from": "n_root", "to": "n_cloud", "relation": "潜在顾虑"}],
                },
                "seq": 1,
            },
        )
        assert res_mock.status_code == 200
        mock_events = _parse_sse(res_mock.text)
        mock_ops = [d["op"] for n, d in mock_events if n == "graph_op"]
        assert {"op": "remove_node", "id": "n_cloud"} in mock_ops


def test_sglang_xgrammar_schema_streaming_ops_parser_and_auto_evidence(tmp_path):
    """验证 SGLang XGrammar 双套 json_schema、{"ops":[...]} 逐对象真流式拆包、自动 quote 定位及 400/422 降级。"""
    # 1) 双套 Schema：常规轮禁用 remove_node，删减对账轮开放 remove_node
    rf_normal = build_thinking_response_format(allow_remove=False)
    rf_reconcile = build_thinking_response_format(allow_remove=True)
    assert rf_normal["type"] == "json_schema"
    assert rf_normal["json_schema"]["strict"] is True
    assert rf_normal["json_schema"]["name"] == "thinking_graph_ops"
    normal_ops = {v["properties"]["op"]["const"] for v in rf_normal["json_schema"]["schema"]["properties"]["ops"]["items"]["oneOf"]}
    assert normal_ops == {"upsert_node", "upsert_edge"}
    assert rf_reconcile["json_schema"]["name"] == "thinking_graph_ops_reconcile"
    reconcile_ops = {v["properties"]["op"]["const"] for v in rf_reconcile["json_schema"]["schema"]["properties"]["ops"]["items"]["oneOf"]}
    assert reconcile_ops == {"upsert_node", "upsert_edge", "remove_node"}

    # 2) 自动定位原文 quote（含 emoji Unicode Code Point、算错下标修正、以及小模型 "end:32" 笔误修复）
    raw_text = "核心问题：如何加速💡本地推理？方案 A：开启 XGrammar 约束。方案 B：保持纯文本。"
    ev_from_str = validate_evidence(raw_text, "方案 A：开启 XGrammar 约束")
    assert ev_from_str is not None
    assert raw_text[ev_from_str["start"] : ev_from_str["end"]] == "方案 A：开启 XGrammar 约束"

    ev_miscounted = validate_evidence(raw_text, {"start": 0, "end": 5, "quote": "如何加速💡本地推理"})
    assert ev_miscounted is not None
    assert raw_text[ev_miscounted["start"] : ev_miscounted["end"]] == "如何加速💡本地推理"

    # 3) 逐对象真流式解析 {"ops":[...]}（含 <think> 块、字符串内花括号与跨行格式化）：首对象闭合即产出
    stream_payload = (
        '<think>先在思维链里草拟 {"ops":[{"op":"upsert_node","id":"draft"}]}</think>\n'
        '{\n  "ops": [\n'
        '    {"op":"upsert_node","id":"n1","kind":"issue","label":"加速推理 {核心}","parent_id":null,"quote":"如何加速💡本地推理"},\n'
        '    {"op":"upsert_node","id":"n2","kind":"option","label":"方案 A","parent_id":"n1","quote":"方案 A：开启 XGrammar 约束"},\n'
        '    {"op":"upsert_node","id":"n3","kind":"option","label":"方案 B","parent_id":"n1","quote":"方案 B：保持纯文本"},\n'
        '    {"op":"upsert_edge","id":"e12","from":"n1","to":"n2","relation":"备选路径"}\n'
        '  ]\n}\n'
    )
    parser = NdjsonGraphOpParser(raw_text)
    yielded_counts_at_chunk: list[int] = []
    parsed_ops: list[dict[str, Any]] = []
    for i in range(0, len(stream_payload), 9):
        batch = parser.feed(stream_payload[i : i + 9])
        if batch:
            parsed_ops.extend(batch)
            yielded_counts_at_chunk.append(len(parsed_ops))
    parsed_ops.extend(parser.flush())

    # 必须在整段 JSON 结束前分批多次产出（真流式，而非整包结束才吐出）
    assert len(yielded_counts_at_chunk) >= 3
    assert [op["id"] for op in parsed_ops] == ["n1", "n2", "n3", "e12"]
    assert parsed_ops[0]["evidence"]["quote"] == "如何加速💡本地推理"
    assert raw_text[parsed_ops[1]["evidence"]["start"] : parsed_ops[1]["evidence"]["end"]] == "方案 A：开启 XGrammar 约束"

    # 4) 兼容旧 NDJSON 中小模型漏引号笔误 "end:32"
    typo_parser = NdjsonGraphOpParser(raw_text)
    typo_line = '{"op":"upsert_node","id":"n_fix","kind":"option","label":"方案 B","parent_id":"n1","evidence":{"start":0,"end:32","quote":"方案 B：保持纯文本"}}\n'
    fixed_ops = typo_parser.feed(typo_line) + typo_parser.flush()
    assert len(fixed_ops) == 1 and fixed_ops[0]["id"] == "n_fix"
    assert raw_text[fixed_ops[0]["evidence"]["start"] : fixed_ops[0]["evidence"]["end"]] == "方案 B：保持纯文本"

    # 5) 端到端 HTTP：验证常规轮传 thinking_graph_ops、删减轮传 thinking_graph_ops_reconcile，且 400/422 自动无约束降级
    seen_rf_names: list[str | None] = []
    reject_schema_once = {"enabled": False}

    def gate_yes(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "decisions": [
                    {"name": "should_update", "value": "yes", "label_mass": 0.95},
                    {"name": "thinking_move", "value": "branching", "label_mass": 0.92},
                    {"name": "complexity", "value": 3, "label_mass": 0.90},
                    {"name": "need_rag", "value": "no", "label_mass": 0.90},
                ]
            },
        )

    def llm_xgrammar(request: httpx.Request) -> httpx.Response:
        req_json = json.loads(request.content.decode("utf-8"))
        rf = req_json.get("response_format")
        rf_name = rf["json_schema"]["name"] if isinstance(rf, dict) else None
        seen_rf_names.append(rf_name)
        if reject_schema_once["enabled"] and rf is not None:
            return httpx.Response(400, json={"detail": "json_schema not supported"})
        if rf_name == "thinking_graph_ops_reconcile":
            content = '{"ops":[{"op":"remove_node","id":"n2"}]}'
        else:
            content = '{"ops":[{"op":"upsert_node","id":"n1","kind":"issue","label":"核心问题","parent_id":null,"quote":"如何加速💡本地推理"},{"op":"upsert_node","id":"n2","kind":"option","label":"方案 A","parent_id":"n1","quote":"方案 A：开启 XGrammar 约束"}]}'
        chunks = [content[i : i + 25] for i in range(0, len(content), 25)]
        sse = "".join(
            f"data: {json.dumps({'choices': [{'delta': {'content': c}}]}, ensure_ascii=False)}\n\n"
            for c in chunks
        ) + "data: [DONE]\n\n"
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    app = create_app(db_path=tmp_path / "xgrammar.db", auth_password="pw")
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=DecisionGateClient(transport=httpx.MockTransport(gate_yes)),
        stream_client=ThinkingStreamClient(model="Qwen/Qwen3-4B-FP8", transport=httpx.MockTransport(llm_xgrammar)),
    )
    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        # 常规轮 -> thinking_graph_ops
        r1 = client.post("/api/thinking/stream", json={"diary_id": "d-xg", "body": raw_text, "prev_body": "", "seq": 1})
        assert r1.status_code == 200
        ev1 = _parse_sse(r1.text)
        ops1 = [d["op"] for n, d in ev1 if n == "graph_op"]
        assert [o["id"] for o in ops1] == ["n1", "n2"]
        assert seen_rf_names[-1] == "thinking_graph_ops"

        # 删减对账轮 -> thinking_graph_ops_reconcile
        ckpt1 = next(d["checkpoint"] for n, d in ev1 if n == "checkpoint")
        r2 = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-xg",
                "parent_ckpt_id": ckpt1["ckpt_id"],
                "body": "核心问题：如何加速💡本地推理？",
                "prev_body": raw_text,
                "current_graph": ckpt1["graph"],
                "seq": 2,
            },
        )
        assert r2.status_code == 200
        assert seen_rf_names[-1] == "thinking_graph_ops_reconcile"
        ops2 = [d["op"] for n, d in _parse_sse(r2.text) if n == "graph_op"]
        assert ops2 == [{"op": "remove_node", "id": "n2"}]

        # 不支持 json_schema 的第三方端点返回 400 -> 自动去掉 response_format 重试成功
        reject_schema_once["enabled"] = True
        r3 = client.post("/api/thinking/stream", json={"diary_id": "d-xg-fb", "body": raw_text, "prev_body": "", "seq": 3})
        assert r3.status_code == 200
        assert seen_rf_names[-2:] == ["thinking_graph_ops", None]
        ops3 = [d["op"] for n, d in _parse_sse(r3.text) if n == "graph_op"]
        assert [o["id"] for o in ops3] == ["n1", "n2"]


def test_incomplete_trailing_clause_guard_and_continuation_coalesce(tmp_path):
    """复现「包括如何借助」+「AI工具提高开发效率」：拦截悬空半句，并在续写时合并为单张卡片。"""
    from server.thinking_graph import is_incomplete_trailing_clause, should_auto_checkpoint

    base = "今天上午开会了，讲的是基本设计书 如何转换为概要设计书以及到最后的落地"
    half = base + "，包括如何借助"
    full = base + "，包括如何借助AI工具提高开发效率。"

    # 1) 纯尾部追字「，包括如何借助」被未完半句守卫拦截；句末闭合后放行
    assert is_incomplete_trailing_clause(base, half) is True
    assert is_incomplete_trailing_clause(base, full) is False
    assert should_auto_checkpoint(base, base + "，包括如何借助AI工具", force_deletion_reconcile=False, has_existing_checkpoints=True) is False
    assert should_auto_checkpoint(base, full, force_deletion_reconcile=False, has_existing_checkpoints=True) is True

    llm_calls: list[dict[str, Any]] = []

    def gate_always_yes(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "decisions": [
                    {"name": "should_update", "value": "yes", "label_mass": 0.94},
                    {"name": "thinking_move", "value": "framing", "label_mass": 0.90},
                    {"name": "complexity", "value": 2, "label_mass": 0.92},
                    {"name": "need_rag", "value": "no", "label_mass": 0.91},
                ]
            },
        )

    def llm_splits_on_continuation(request: httpx.Request) -> httpx.Response:
        llm_calls.append(json.loads(request.content.decode("utf-8")))
        # 故意模拟模型错误地为续写后缀新建另一张卡 n_split，验证后端合并守卫自动归并到原卡 n_frag
        content = json.dumps(
            {
                "ops": [
                    {
                        "op": "upsert_node",
                        "id": "n_split",
                        "kind": "option",
                        "label": "借助 AI 工具提高开发效率",
                        "parent_id": "n_root",
                        "quote": "AI工具提高开发效率",
                    },
                    {
                        "op": "upsert_edge",
                        "id": "e_root_split",
                        "from": "n_root",
                        "to": "n_split",
                        "relation": "备选路径",
                    },
                ]
            },
            ensure_ascii=False,
        )
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': content}}]}, ensure_ascii=False)}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    app = create_app(db_path=tmp_path / "half-clause.db", auth_password="pw")
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=DecisionGateClient(transport=httpx.MockTransport(gate_always_yes)),
        stream_client=ThinkingStreamClient(transport=httpx.MockTransport(llm_splits_on_continuation)),
    )

    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        # Step A: 停在「，包括如何借助」→ 即使 0.6B 误判 yes，仍被后端半句守卫拦截，绝不调用主模型
        r_half = client.post(
            "/api/thinking/stream",
            json={"diary_id": "d-clause", "body": half, "prev_body": base, "seq": 1},
        )
        assert r_half.status_code == 200
        ev_half = _parse_sse(r_half.text)
        assert ev_half[0][1]["should_update"] is False
        assert ev_half[-1][1]["skipped"] is True
        assert len(llm_calls) == 0

        # Step B: 假设旧会话已落过半句检查点（画布上有短残片卡 n_frag(quote="如何借助")），用户补全「AI工具提高开发效率。」
        q_start = full.index("如何借助")
        q_end = q_start + len("如何借助")
        existing_graph = {
            "nodes": [
                {
                    "id": "n_root",
                    "kind": "issue",
                    "label": "基本设计书到概要设计书转换与落地",
                    "parent_id": None,
                    "evidence": {"start": 10, "end": 35, "quote": "基本设计书 如何转换为概要设计书以及到最后的落地"},
                },
                {
                    "id": "n_frag",
                    "kind": "option",
                    "label": "如何借助",
                    "parent_id": "n_root",
                    "evidence": {"start": q_start, "end": q_end, "quote": "如何借助"},
                },
            ],
            "edges": [{"id": "e_root_frag", "from": "n_root", "to": "n_frag", "relation": "备选路径"}],
        }
        ckpt_half = client.post(
            "/api/thinking/checkpoints",
            json={
                "diary_id": "d-clause",
                "parent_ckpt_id": None,
                "diary_body_snapshot": half,
                "graph": existing_graph,
            },
        ).json()
        r_full = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-clause",
                "parent_ckpt_id": ckpt_half["ckpt_id"],
                "body": full,
                "prev_body": half,
                "current_graph": existing_graph,
                "seq": 2,
            },
        )
        assert r_full.status_code == 200
        ev_full = _parse_sse(r_full.text)
        op_evs = [d["op"] for n, d in ev_full if n == "graph_op"]
        node_ops = [o for o in op_evs if o["op"] == "upsert_node"]
        edge_ops = [o for o in op_evs if o["op"] == "upsert_edge"]

        # 合并守卫将 n_split 重写为原位更新 n_frag，并合并整段 quote，且连线同步重映射到 n_frag
        assert len(node_ops) == 1
        assert node_ops[0]["id"] == "n_frag"
        assert node_ops[0]["evidence"]["quote"] == "如何借助AI工具提高开发效率"
        assert edge_ops[0]["to"] == "n_frag"

        # 落库检查点中仅有 n_root 和升级后的 n_frag，绝不出现两张平行卡片
        ckpt = next(d["checkpoint"] for n, d in ev_full if n == "checkpoint")
        assert [n["id"] for n in ckpt["graph"]["nodes"]] == ["n_root", "n_frag"]

        # 同时验证传给主模型的画布摘要保留了原卡 quote，且附带当前完整句
        sent_user_msg = llm_calls[-1]["messages"][-1]["content"]
        assert '"quote":"如何借助"' in sent_user_msg
        assert "当前所在完整句" in sent_user_msg


def test_personal_profile_prefix_invariance_and_knowledge_tail_injection(tmp_path):
    """验证个人画像固化前缀（命中 RadixAttention）、段落级知识库尾部注入及 quote 防泄漏。"""
    captured_llm: list[dict[str, Any]] = []

    def gate_yes(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "decisions": [
                    {"name": "should_update", "value": "yes", "label_mass": 0.95},
                    {"name": "thinking_move", "value": "framing", "label_mass": 0.92},
                    {"name": "complexity", "value": 2, "label_mass": 0.93},
                    {"name": "need_rag", "value": "no", "label_mass": 0.90},
                ]
            },
        )

    def llm_echo(request: httpx.Request) -> httpx.Response:
        captured_llm.append(json.loads(request.content.decode("utf-8")))
        # 故意把一条只存在于知识库的文案放进 quote，验证后端严格仅校验用户正文（不泄漏知识库原文）
        content = json.dumps(
            {
                "ops": [
                    {
                        "op": "upsert_node",
                        "id": "n1",
                        "kind": "issue",
                        "label": "基本设计书转概要设计书并借助 AI 提效",
                        "parent_id": None,
                        "quote": "基本设计书如何转换为概要设计书",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n2",
                        "kind": "fact",
                        "label": "遵循三段式接口映射规范",
                        "parent_id": "n1",
                        "quote": "KB_ONLY_SECRET_PHRASE_NEVER_IN_DIARY",
                    },
                ]
            },
            ensure_ascii=False,
        )
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': content}}]}, ensure_ascii=False)}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    app = create_app(db_path=tmp_path / "profile-kb.db", auth_password="pw")
    _insert_approved_memory(app.state.db, "mem-arch", "长期偏好：优先用结构化模板拆解研发评审会议。")
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=DecisionGateClient(transport=httpx.MockTransport(gate_yes)),
        stream_client=ThinkingStreamClient(transport=httpx.MockTransport(llm_echo)),
    )

    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        # 1) 配置个人画像（含术语表与自动融合已确认记忆）
        prof_res = client.put(
            "/api/thinking/profile",
            json={
                "enabled": True,
                "role_context": "软件系统研发负责人，聚焦需求到代码落地的规范化与 AI 提效。",
                "glossary": [
                    {"term": "基本设计书", "definition": "面向外部规格与业务流转的顶层设计文档"},
                    {"term": "概要设计书", "definition": "面向模块拆分与接口契约的架构设计文档"},
                ],
                "splitting_prefs": "会议梳理优先拆成议题与关键转换路径，不编造优缺点。",
                "auto_merge_memories": True,
            },
        )
        assert prof_res.status_code == 200
        prof_data = prof_res.json()
        assert prof_data["enabled"] is True
        assert "基本设计书" in prof_data["compiled_preview"]
        assert "优先用结构化模板拆解研发评审会议" in prof_data["compiled_preview"]

        # 2) 录入一份超长知识库文档（核心段落位于 700 字之后）与一份停用文档
        padding = "无关的前置目录与历史变更记录说明。" * 45
        long_doc = (
            f"# 研发交付总览\n\n{padding}\n\n"
            "# 基本设计书到概要设计书转换规范\n\n"
            "转换时需要逐项核对画面规格、接口契约与数据表边界（KB_ONLY_SECRET_PHRASE_NEVER_IN_DIARY），"
            "并结合 AI 工具自动生成模块草图以缩短概要设计书编写周期。"
        )
        kb1 = client.post(
            "/api/thinking/knowledge/quick-add",
            json={"title": "研发设计书转换手册", "content": long_doc, "kb_mode": "context"},
        )
        assert kb1.status_code == 200
        assert kb1.json()["added"] == 1
        assert kb1.json()["document"]["chunk_count"] >= 2

        kb_off = client.post(
            "/api/thinking/knowledge/quick-add",
            json={"title": "废弃旧规范", "content": "基本设计书如何转换为概要设计书的旧版停用内容。", "kb_mode": "off"},
        )
        assert kb_off.status_code == 200
        kb_off_id = kb_off.json()["document"]["id"]
        listed_kb = client.get("/api/thinking/knowledge").json()
        assert listed_kb["counts"] == {"context": 1, "sidecar": 0, "off": 1}

        # 3) Turn 1：验证 SSE 推送 context 事件、System 注入画像、尾部注入远端知识库段落且停用文档不注入
        body1 = "今天上午开会讨论基本设计书如何转换为概要设计书以及如何借助AI工具提高开发效率。"
        r1 = client.post(
            "/api/thinking/stream",
            json={"diary_id": "d-prof", "body": body1, "prev_body": "", "seq": 1},
        )
        assert r1.status_code == 200
        ev1 = _parse_sse(r1.text)
        ctx_ev = next(d for n, d in ev1 if n == "context")
        assert ctx_ev["profile_active"] is True
        assert [item["title"] for item in ctx_ev["active_kb"]] == ["研发设计书转换手册"]
        assert all(item["doc_id"] != kb_off_id for item in ctx_ev["active_kb"])

        msgs1 = captured_llm[-1]["messages"]
        assert "[PERSONAL_PROFILE]" in msgs1[0]["content"]
        assert "基本设计书（面向外部规格与业务流转的顶层设计文档）" in msgs1[0]["content"]
        assert "KB_ONLY_SECRET_PHRASE_NEVER_IN_DIARY" not in msgs1[0]["content"]  # 知识库不进 System 前缀
        assert "KB_ONLY_SECRET_PHRASE_NEVER_IN_DIARY" in msgs1[-1]["content"]  # 知识库位于当轮尾部

        # 校验知识库文本不会通过 evidence 泄漏到前端高亮
        op_n2 = next(d["op"] for n, d in ev1 if n == "graph_op" and d["op"].get("id") == "n2")
        assert "evidence" not in op_n2

        ckpt1 = next(d["checkpoint"] for n, d in ev1 if n == "checkpoint")
        assert ckpt1["profile_snapshot"] == prof_data["compiled_preview"]

        # 4) 修改全局个人画像后继续同一篇日记 → 旧会话保持锁定前缀字节 100% 不变（保住 RadixAttention）
        client.put(
            "/api/thinking/profile",
            json={
                "enabled": True,
                "role_context": "已更新的新角色描述_UPDATED_ROLE",
                "glossary": [],
                "splitting_prefs": "",
                "auto_merge_memories": False,
            },
        )
        body2 = body1 + "下一步准备先试点自动生成接口草图。"
        r2 = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-prof",
                "parent_ckpt_id": ckpt1["ckpt_id"],
                "body": body2,
                "prev_body": body1,
                "current_graph": ckpt1["graph"],
                "seq": 2,
            },
        )
        assert r2.status_code == 200
        msgs2 = captured_llm[-1]["messages"]
        assert "UPDATED_ROLE" not in msgs2[0]["content"]
        prefix2 = json.dumps(msgs2[:-1], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        assert prefix2 == serialize_prefix_bytes([ckpt1])

        # 5) 显式传 refresh_profile=True → 切换为更新后的个人画像
        r3 = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-prof",
                "parent_ckpt_id": ckpt1["ckpt_id"],
                "body": body2,
                "prev_body": "",
                "current_graph": ckpt1["graph"],
                "seq": 3,
                "refresh_profile": True,
            },
        )
        assert r3.status_code == 200
        assert "UPDATED_ROLE" in captured_llm[-1]["messages"][0]["content"]


def test_legacy_template_sanitization_schema_cot_streaming_and_daily_plan_action_cards(tmp_path):
    """复现旧模板日记误拆案例：验证去模板噪声清洗、Schema-CoT 逐卡流式解包、场景路由与 action 卡片落库。"""
    from server.thinking_graph import sanitize_thinking_input

    raw_diary = (
        "【开头】\n"
        "日期：2026-12-15\n"
        "一句话：今天还蛮不错的\n\n"
        "【状态】\n"
        "精力：\n"
        "心情：\n\n"
        "【内容】今天也是在开发Pensieve的demo的第一天，今天打算把输入输出跑跑通，晚上再学习一下SGLang的具体用法"
    )

    # 1) 旧模板噪声清洗：日期与空白占位行剥离，一句话进 ambient_meta，主体只留【内容】正文
    clean_body, ambient_meta = sanitize_thinking_input(raw_diary)
    assert "日期：" not in clean_body
    assert "精力：" not in clean_body
    assert "【开头】" not in clean_body
    assert clean_body == "今天也是在开发Pensieve的demo的第一天，今天打算把输入输出跑跑通，晚上再学习一下SGLang的具体用法"
    assert ambient_meta == {"一句话": "今天还蛮不错的"}

    # 2) Schema-CoT 前置 intent/core_topic 的 JSON 对象支持逐条流式解包，且 evidence 严格对齐原始 raw_diary
    schema_cot_json = (
        '{\n'
        '  "intent": "daily_plan",\n'
        '  "core_topic": "开发 Pensieve Demo（第 1 天）",\n'
        '  "ops": [\n'
        '    {"op":"upsert_node","id":"n1","kind":"issue","label":"开发 Pensieve Demo（第 1 天）","parent_id":null,"quote":"开发Pensieve的demo的第一天"},\n'
        '    {"op":"upsert_node","id":"n2","kind":"action","label":"跑通输入输出链路","parent_id":"n1","quote":"今天打算把输入输出跑跑通"},\n'
        '    {"op":"upsert_node","id":"n3","kind":"action","label":"晚上学习 SGLang 用法","parent_id":"n1","quote":"晚上再学习一下SGLang的具体用法"},\n'
        '    {"op":"upsert_edge","id":"e12","from":"n1","to":"n2","relation":"今日目标"},\n'
        '    {"op":"upsert_edge","id":"e13","from":"n1","to":"n3","relation":"今日目标"}\n'
        '  ]\n'
        '}'
    )
    parser = NdjsonGraphOpParser(raw_diary)
    batches: list[int] = []
    parsed_ops: list[dict[str, Any]] = []
    for i in range(0, len(schema_cot_json), 9):
        chunk_ops = parser.feed(schema_cot_json[i : i + 9])
        if chunk_ops:
            parsed_ops.extend(chunk_ops)
            batches.append(len(parsed_ops))
    parsed_ops.extend(parser.flush())

    assert len(batches) >= 4
    assert [op["id"] for op in parsed_ops] == ["n1", "n2", "n3", "e12", "e13"]
    assert [op["kind"] for op in parsed_ops[:3]] == ["issue", "action", "action"]
    for node_op in parsed_ops[:3]:
        ev = node_op["evidence"]
        assert raw_diary[ev["start"] : ev["end"]] == ev["quote"]

    # 3) 端到端 /api/thinking/stream：验证 mood/energy 与 daily_plan 路由注入、SSE 与 Checkpoint 持久化
    captured_llm: list[dict[str, Any]] = []

    def gate_daily_plan(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "decisions": [
                    {"name": "should_update", "value": "yes", "label_mass": 0.95},
                    {"name": "thinking_move", "value": "framing", "label_mass": 0.91},
                    {"name": "complexity", "value": 2, "label_mass": 0.92},
                    {"name": "need_rag", "value": "no", "label_mass": 0.93},
                    {"name": "entry_mode", "value": "daily_plan", "label_mass": 0.96},
                ]
            },
        )

    def llm_daily_plan(request: httpx.Request) -> httpx.Response:
        captured_llm.append(json.loads(request.content.decode("utf-8")))
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': schema_cot_json}}]}, ensure_ascii=False)}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    app = create_app(db_path=tmp_path / "daily-plan.db", auth_password="pw")
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=DecisionGateClient(transport=httpx.MockTransport(gate_daily_plan)),
        stream_client=ThinkingStreamClient(transport=httpx.MockTransport(llm_daily_plan)),
    )
    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200
        res = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-plan",
                "body": raw_diary,
                "prev_body": "",
                "seq": 1,
                "mood": "不错",
                "energy": "高",
            },
        )
        assert res.status_code == 200
        events = _parse_sse(res.text)
        gate_ev = next(d for n, d in events if n == "gate")
        assert gate_ev["entry_mode"] == "daily_plan"
        op_evs = [d["op"] for n, d in events if n == "graph_op"]
        assert [o["kind"] for o in op_evs if o["op"] == "upsert_node"] == ["issue", "action", "action"]

        # 确认发给主模型的 [LIVE_TURN] 已去模板噪声，并带入场景路由与背景状态参考
        live_prompt = captured_llm[-1]["messages"][-1]["content"]
        assert "scene=daily_plan" in live_prompt
        assert "行动计划" in live_prompt
        assert "背景状态参考" in live_prompt
        assert "心情：不错" in live_prompt
        assert "精力：高" in live_prompt
        assert "一句话：今天还蛮不错的" in live_prompt
        assert "日期：2026-12-15" not in live_prompt

        # 确认 Checkpoint 完整持久化 action 卡片与 entry_mode 遥测
        ckpt = next(d["checkpoint"] for n, d in events if n == "checkpoint")
        assert ckpt["metrics"]["entry_mode"] == "daily_plan"
        assert [n["kind"] for n in ckpt["graph"]["nodes"]] == ["issue", "action", "action"]


def test_multi_root_forest_schema_scene_switch_and_sidecar_target_binding(tmp_path):
    """验证多主题森林：Schema-CoT is_new_topic 锚点、跨空行场景切换、并列双根落库与旁路 RAG 挂到新主题根。"""
    from server.thinking_graph import _resolve_entry_mode_heuristic

    # 1) XGrammar Schema 包含 topology / anchor_parent_id / active_topic / is_new_topic / ops
    rf = build_thinking_response_format(allow_remove=False)
    schema_props = rf["json_schema"]["schema"]["properties"]
    assert set(schema_props.keys()) == {"topology", "anchor_parent_id", "active_topic", "is_new_topic", "ops"}
    assert schema_props["is_new_topic"] == {"type": "boolean"}
    assert schema_props["anchor_parent_id"] == {"type": ["string", "null"]}

    # 2) 场景路由优先响应本轮新段落，不被第一段 daily_plan 锁死
    para1 = "今天开始开发 Pensieve Demo 第一天，打算把输入输出跑通，晚上再学习 SGLang 具体用法。"
    same_para_body = para1 + "顺便再和 ysy 交流一下。"
    assert _resolve_entry_mode_heuristic(para1, para1, prev_body="") == "daily_plan"
    assert _resolve_entry_mode_heuristic(same_para_body, "顺便再和 ysy 交流一下。", prev_body=para1) == "daily_plan"

    para2_decision = "Antigravity 的好用程度我还没完全和 Codex、Claude 对比清楚，要权衡各自优缺点。"
    two_topic_body = f"{para1}\n\n{para2_decision}"
    assert (
        _resolve_entry_mode_heuristic(two_topic_body, f"\n\n{para2_decision}", prev_body=para1)
        == "decision"
    )
    para2_reflection = "Antigravity 的整体交互节奏感觉比命令行更顺手。"
    assert (
        _resolve_entry_mode_heuristic(f"{para1}\n\n{para2_reflection}", f"\n\n{para2_reflection}", prev_body=para1)
        == "reflection"
    )

    # 3) 流式解析带 is_new_topic=true 的并列新根 JSON
    turn2_json = (
        '{"intent":"decision","active_topic":"对比 Antigravity 与 Codex/Claude","is_new_topic":true,"ops":['
        '{"op":"upsert_node","id":"n5","kind":"issue","label":"对比 Antigravity 与 Codex/Claude","parent_id":null,"quote":"Antigravity 的好用程度我还没完全和 Codex、Claude 对比清楚"},'
        '{"op":"upsert_node","id":"n6","kind":"fact","label":"需权衡各自优缺点","parent_id":"n5","quote":"要权衡各自优缺点"}'
        "]}"
    )
    parser = NdjsonGraphOpParser(two_topic_body)
    parsed_ops: list[dict[str, Any]] = []
    for i in range(0, len(turn2_json), 11):
        parsed_ops.extend(parser.feed(turn2_json[i : i + 11]))
    parsed_ops.extend(parser.flush())
    assert [op["id"] for op in parsed_ops] == ["n5", "n6"]
    assert parsed_ops[0]["parent_id"] is None
    assert parsed_ops[1]["parent_id"] == "n5"

    # 4) 端到端 SSE：已有第一棵树 n1 时，第二段创建并列根 n5，且旁路 RAG 角标就近挂在 n5 而非旧根 n1
    app = create_app(db_path=tmp_path / "multi-root.db", auth_password="pw")
    _insert_approved_memory(
        app.state.db,
        "item-agent-tools",
        "过往工具评估：Antigravity 与 Codex、Claude 在多文件改动与终端控制上各有优缺点。",
    )
    captured_llm: list[dict[str, Any]] = []

    def gate_handler(request: httpx.Request) -> httpx.Response:
        req_json = json.loads(request.content.decode("utf-8"))
        q_ids = [q["id"] for q in req_json["questions"]]
        if q_ids[0] == "should_update":
            return httpx.Response(
                200,
                json={
                    "decisions": [
                        {"name": "should_update", "value": "yes", "label_mass": 0.95},
                        {"name": "thinking_move", "value": "branching", "label_mass": 0.92},
                        {"name": "complexity", "value": 3, "label_mass": 0.90},
                        {"name": "need_rag", "value": "yes", "label_mass": 0.91},
                        {"name": "entry_mode", "value": "decision", "label_mass": 0.93},
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "decisions": [
                    {"name": "rel_0", "value": "yes", "confidence": 0.91},
                    {"name": "tag_0", "value": "similar_case"},
                ]
            },
        )

    def llm_handler(request: httpx.Request) -> httpx.Response:
        captured_llm.append(json.loads(request.content.decode("utf-8")))
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': turn2_json}}]}, ensure_ascii=False)}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=DecisionGateClient(transport=httpx.MockTransport(gate_handler)),
        stream_client=ThinkingStreamClient(transport=httpx.MockTransport(llm_handler)),
    )

    initial_tree1 = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "开发 Pensieve Demo（第 1 天）", "parent_id": None},
            {"id": "n2", "kind": "action", "label": "跑通输入输出链路", "parent_id": "n1"},
        ],
        "edges": [{"id": "e_n1_n2", "from": "n1", "to": "n2", "relation": "行动计划"}],
    }
    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200
        ckpt1 = client.post(
            "/api/thinking/checkpoints",
            json={
                "diary_id": "d-forest",
                "parent_ckpt_id": None,
                "diary_body_snapshot": para1,
                "graph": initial_tree1,
            },
        ).json()

        res = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-forest",
                "parent_ckpt_id": ckpt1["ckpt_id"],
                "body": two_topic_body,
                "prev_body": para1,
                "current_graph": initial_tree1,
                "seq": 2,
            },
        )
        assert res.status_code == 200
        events = _parse_sse(res.text)
        ckpt2 = next(d["checkpoint"] for n, d in events if n == "checkpoint")
        roots = [n for n in ckpt2["graph"]["nodes"] if n.get("parent_id") is None]
        assert [n["id"] for n in roots] == ["n1", "n5"]

        rag_hints = [d["hint"] for n, d in events if n == "rag_hint"]
        assert len(rag_hints) >= 1
        assert all(h["target_node_id"] == "n5" for h in rag_hints)

        sent_system = captured_llm[-1]["messages"][0]["content"]
        sent_live = captured_llm[-1]["messages"][-1]["content"]
        assert "is_new_topic" in sent_system
        assert "is_new_topic" in sent_live
        assert "scene=decision" in sent_live


def test_mock_thinking_engine_splits_blank_line_paragraphs_into_multi_root_forest(tmp_path):
    """验证 MockThinkingEngine 按空行分段输出并列多根节点，同时保持单段单换行单树零退化。"""
    app = create_app(db_path=tmp_path / "mock-forest.db", auth_password="pw")
    mock_engine = MockThinkingEngine(step_delay_ms=0)
    app.state.thinking_engine = ThinkingEngineBundle(gate_client=mock_engine, stream_client=mock_engine)

    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        # 1) 双空行分段 -> 两个独立 issue 根节点，各自挂载对应子节点
        body = (
            "开发 Pensieve Demo 第一天。今天打算跑通输入输出链路。\n\n"
            "对比 Antigravity 与 Codex 的适用场景。优势是可视化交互更直观。"
        )
        res = client.post(
            "/api/thinking/stream",
            json={"diary_id": "d-mock-forest", "body": body, "prev_body": "", "seq": 1},
        )
        assert res.status_code == 200
        events = _parse_sse(res.text)
        ckpt = next(d["checkpoint"] for n, d in events if n == "checkpoint")
        nodes = ckpt["graph"]["nodes"]
        issue_roots = [n for n in nodes if n["kind"] == "issue" and n["parent_id"] is None]
        assert len(issue_roots) == 2
        root1_id, root2_id = issue_roots[0]["id"], issue_roots[1]["id"]
        assert any(n["parent_id"] == root1_id and n["kind"] == "action" for n in nodes)
        assert any(n["parent_id"] == root2_id and n["kind"] == "pro" for n in nodes)

        # 2) 单换行不分段 -> 维持单一根节点零退化
        single_body = "核心问题：如何降低图谱延迟？\n方案 B：双端口流式增量出图。"
        res_single = client.post(
            "/api/thinking/stream",
            json={"diary_id": "d-mock-single", "body": single_body, "prev_body": "", "seq": 2},
        )
        assert res_single.status_code == 200
        ckpt_single = next(d["checkpoint"] for n, d in _parse_sse(res_single.text) if n == "checkpoint")
        single_roots = [n for n in ckpt_single["graph"]["nodes"] if n["parent_id"] is None]
        assert len(single_roots) == 1


def test_inplace_replacement_detection_and_zero_llm_fast_path_persists_checkpoint(tmp_path):
    """验证原地等长/变长替换（删 A 写 B）触发显著删改，且纯删减前端已剪净时 0 次模型调用并落剪枝 Checkpoint 防刷新复活。"""
    # 1) 原地替换（新句更长，net_removed_chars == 0）：仍判定显著删改并精准提取被替换旧句与新句
    rep = analyze_body_deletion(
        "核心问题：部署架构选型。\n方案 A：调用外部云端 API 省事但费用高昂。",
        "核心问题：部署架构选型。\n方案 B：完全使用本地 SGLang 双端口引擎离线零网络依赖且可控性更强。",
    )
    assert rep.is_significant is True
    assert rep.is_replacement is True
    assert rep.net_removed_chars == 0
    assert rep.removed_chars >= 8
    assert "云端" in rep.deleted_text
    assert "SGLang" in rep.added_text

    # 改 2 个错字依然不误触
    typo = analyze_body_deletion(
        "方案 B：前端按引用即时剪枝配合后端语义对账。",
        "方案 B：前端按饮用即时剪枝配合后端语意对账。",
    )
    assert typo.is_significant is False

    # 2) 快路径 A：纯删减 + 前端已把带 quote 的失效卡剪净 -> 0 次 :30001 / 0 次 :30000 调用，且自动落 Checkpoint
    gate_calls = 0
    llm_calls = 0

    def fail_if_gate_called(_req: httpx.Request) -> httpx.Response:
        nonlocal gate_calls
        gate_calls += 1
        raise AssertionError("纯删减已剪净场景不应调用 :30001")

    def fail_if_llm_called(_req: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        llm_calls += 1
        raise AssertionError("纯删减已剪净场景不应调用 :30000 主模型")

    app = create_app(db_path=tmp_path / "fast-prune-ckpt.db", auth_password="pw")
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=DecisionGateClient(transport=httpx.MockTransport(fail_if_gate_called)),
        stream_client=ThinkingStreamClient(transport=httpx.MockTransport(fail_if_llm_called)),
    )

    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        full_body = "核心问题：如何加速图谱同步？\n方案 B：本地双端口流式出图。\n风险是整图重绘会闪烁。"
        short_body = "核心问题：如何加速图谱同步？\n方案 B：本地双端口流式出图。"
        full_graph = {
            "nodes": [
                {"id": "n1", "kind": "issue", "label": "加速图谱同步", "parent_id": None, "evidence": {"start": 0, "end": 14, "quote": "核心问题：如何加速图谱同步？"}},
                {"id": "n2", "kind": "option", "label": "本地双端口流式出图", "parent_id": "n1", "evidence": {"start": 15, "end": 29, "quote": "方案 B：本地双端口流式出图。"}},
                {"id": "n3", "kind": "con", "label": "整图重绘会闪烁", "parent_id": "n2", "evidence": {"start": 30, "end": 41, "quote": "风险是整图重绘会闪烁。"}},
            ],
            "edges": [
                {"id": "e12", "from": "n1", "to": "n2", "relation": "方案"},
                {"id": "e23", "from": "n2", "to": "n3", "relation": "风险"},
            ],
        }
        pruned_graph = {
            "nodes": full_graph["nodes"][:2],
            "edges": full_graph["edges"][:1],
        }

        ckpt1 = client.post(
            "/api/thinking/checkpoints",
            json={"diary_id": "d-fast", "diary_body_snapshot": full_body, "graph": full_graph},
        ).json()

        res = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-fast",
                "parent_ckpt_id": ckpt1["ckpt_id"],
                "body": short_body,
                "prev_body": full_body,
                "current_graph": pruned_graph,
                "pruned_locally": True,
                "seq": 2,
            },
        )
        assert res.status_code == 200
        events = _parse_sse(res.text)
        assert gate_calls == 0
        assert llm_calls == 0

        ckpt_evs = [d["checkpoint"] for n, d in events if n == "checkpoint"]
        assert len(ckpt_evs) == 1
        assert [n["id"] for n in ckpt_evs[0]["graph"]["nodes"]] == ["n1", "n2"]
        done_ev = next(d for n, d in events if n == "done")
        assert done_ev["skipped"] is False
        assert done_ev["ckpt_id"] == ckpt_evs[0]["ckpt_id"]

        # 验证数据库最新活跃 Checkpoint 已更新为剪枝后状态，刷新页面不会“诈尸”复活 n3
        ckpts_resp = client.get("/api/thinking/checkpoints", params={"diary_id": "d-fast"}).json()
        assert ckpts_resp["active_ckpt_id"] == ckpt_evs[0]["ckpt_id"]
        assert len(ckpts_resp["checkpoints"]) == 2


def test_decision_gate_zero_output_reconcile_skips_main_llm_and_enforces_origin_guard(tmp_path):
    """验证快路径 B：纯删减用 :30001 0.6B /v1/decisions 单次 Prefill 逐卡判别（0 次 :30000 调用），
    低置信度保守不误删，且后端硬守卫严防误删非正文来源节点（node_input/reference/ai_diverged/source/candidate）。
    """
    gate_payloads: list[dict[str, Any]] = []
    llm_calls = 0

    def gate_reconcile_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        gate_payloads.append(payload)
        q_ids = [q["id"] for q in payload.get("questions", [])]
        assert q_ids == ["keep_0", "keep_1", "keep_2"]
        return httpx.Response(
            200,
            json={
                "answers": {
                    # keep_0 (n_inductive_stale): 明确高置信 no -> 移除
                    "keep_0": {"answer": "no", "probabilities": {"yes": 0.07, "no": 0.93}},
                    # keep_1 (n_inductive_keep): yes -> 保留
                    "keep_1": {"answer": "yes", "probabilities": {"yes": 0.89, "no": 0.11}},
                    # keep_2 (n_inductive_borderline): 低置信 boundary (no=0.52 < 0.55) -> 保守保留不误删
                    "keep_2": {"answer": "no", "probabilities": {"yes": 0.48, "no": 0.52}},
                }
            },
        )

    def fail_llm(_req: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        llm_calls += 1
        raise AssertionError("0.6B 零输出逐卡判别命中时不应唤醒 :30000 主模型")

    app = create_app(db_path=tmp_path / "gate-reconcile.db", auth_password="pw")
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=DecisionGateClient(transport=httpx.MockTransport(gate_reconcile_handler)),
        stream_client=ThinkingStreamClient(transport=httpx.MockTransport(fail_llm)),
    )

    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        full_body = "核心问题：如何让桌面端离线稳定运行？另外担心云端费用过高且断网不可用。"
        short_body = "核心问题：如何让桌面端离线稳定运行？"
        graph = {
            "nodes": [
                {
                    "id": "n1",
                    "kind": "issue",
                    "label": "桌面端离线稳定运行",
                    "parent_id": None,
                    "evidence": {"start": 0, "end": 18, "quote": "核心问题：如何让桌面端离线稳定运行？"},
                },
                {"id": "n_inductive_stale", "kind": "con", "label": "外部云端存在成本与断网风险", "parent_id": "n1"},
                {"id": "g_child", "kind": "ghost_question", "label": "预算上限是多少？", "parent_id": "n_inductive_stale"},
                {"id": "n_inductive_keep", "kind": "fact", "label": "目标是本地离线稳定", "parent_id": "n1"},
                {"id": "n_inductive_borderline", "kind": "fact", "label": "桌面架构复杂度边界", "parent_id": "n1"},
                # 受 Spec v2 不变量 #1 保护的非正文来源节点：绝不送入候选池，也绝不被删
                {"id": "n_manual", "kind": "fact", "label": "手写补充约束", "parent_id": "n1", "origin": "node_input"},
                {"id": "n_source", "kind": "source", "label": "架构设计白皮书", "parent_id": "n1", "origin": "reference"},
                {"id": "n_diverged", "kind": "option", "label": "发散出的备选方案", "parent_id": "n1", "origin": "ai_diverged"},
                {"id": "n_cand", "kind": "pro", "label": "未采纳候选卡", "parent_id": "n1", "origin": "body", "stage": "candidate"},
            ],
            "edges": [
                {"id": "e1", "from": "n1", "to": "n_inductive_stale", "relation": "顾虑"},
                {"id": "e2", "from": "n_inductive_stale", "to": "g_child", "relation": "追问"},
                {"id": "e3", "from": "n1", "to": "n_inductive_keep", "relation": "事实"},
                {"id": "e4", "from": "n1", "to": "n_inductive_borderline", "relation": "事实"},
                {"id": "e5", "from": "n1", "to": "n_manual", "relation": "补充"},
                {"id": "e6", "from": "n1", "to": "n_source", "relation": "文献"},
                {"id": "e7", "from": "n1", "to": "n_diverged", "relation": "发散"},
                {"id": "e8", "from": "n1", "to": "n_cand", "relation": "候选"},
            ],
        }

        res = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-gate-rec",
                "body": short_body,
                "prev_body": full_body,
                "current_graph": graph,
                "seq": 1,
            },
        )
        assert res.status_code == 200
        events = _parse_sse(res.text)
        assert len(gate_payloads) == 1
        assert llm_calls == 0

        ops = [d["op"] for n, d in events if n == "graph_op"]
        assert ops == [{"op": "remove_node", "id": "n_inductive_stale"}]
        ckpt = next(d["checkpoint"] for n, d in events if n == "checkpoint")
        surviving_ids = {n["id"] for n in ckpt["graph"]["nodes"]}
        assert surviving_ids == {
            "n1",
            "n_inductive_keep",
            "n_inductive_borderline",
            "n_manual",
            "n_source",
            "n_diverged",
            "n_cand",
        }


def test_backend_origin_hard_guard_blocks_llm_from_removing_non_body_nodes_on_replacement(tmp_path):
    """验证删改并存（删 A 写 B）时：0.6B 先秒清失效归纳卡、主模型增量生成新卡，
    且后端硬守卫拦截主模型试图对非正文来源节点发出的 remove_node。
    """
    llm_payloads: list[dict[str, Any]] = []

    def gate_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        q_ids = [q["id"] for q in payload.get("questions", [])]
        if q_ids and q_ids[0].startswith("keep_"):
            return httpx.Response(
                200,
                json={"answers": {"keep_0": {"answer": "no", "probabilities": {"yes": 0.05, "no": 0.95}}}},
            )
        return httpx.Response(
            200,
            json={
                "decisions": [
                    {"name": "should_update", "value": "yes", "label_mass": 0.94},
                    {"name": "thinking_move", "value": "branching", "label_mass": 0.91},
                    {"name": "complexity", "value": 2, "label_mass": 0.90},
                    {"name": "need_rag", "value": "no", "label_mass": 0.92},
                ]
            },
        )

    def llm_tries_to_delete_non_body(request: httpx.Request) -> httpx.Response:
        llm_payloads.append(json.loads(request.content.decode("utf-8")))
        content = json.dumps(
            {
                "intent": "decision",
                "active_topic": "改用本地 SGLang 引擎",
                "is_new_topic": False,
                "ops": [
                    # 模拟主模型误试图删除非正文节点与已被 0.6B 清理的节点
                    {"op": "remove_node", "id": "n_manual"},
                    {"op": "remove_node", "id": "n_source"},
                    {"op": "remove_node", "id": "n_stale_ind"},
                    {
                        "op": "upsert_node",
                        "id": "n_new_local",
                        "kind": "option",
                        "label": "改用本地 SGLang 双端口部署",
                        "parent_id": "n1",
                        "quote": "方案 B：改用本地 SGLang 双端口部署并支持断网离线。",
                    },
                ],
            },
            ensure_ascii=False,
        )
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': content}}]}, ensure_ascii=False)}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    app = create_app(db_path=tmp_path / "origin-guard.db", auth_password="pw")
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=DecisionGateClient(transport=httpx.MockTransport(gate_handler)),
        stream_client=ThinkingStreamClient(transport=httpx.MockTransport(llm_tries_to_delete_non_body)),
    )

    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        prev_body = "核心问题：部署架构选型。\n方案 A：调用外部云端接口省事但成本很高。"
        new_body = "核心问题：部署架构选型。\n方案 B：改用本地 SGLang 双端口部署并支持断网离线。"
        graph = {
            "nodes": [
                {
                    "id": "n1",
                    "kind": "issue",
                    "label": "部署架构选型",
                    "parent_id": None,
                    "evidence": {"start": 0, "end": 12, "quote": "核心问题：部署架构选型。"},
                },
                {"id": "n_stale_ind", "kind": "con", "label": "外部云端接口成本偏高", "parent_id": "n1"},
                {"id": "n_manual", "kind": "fact", "label": "显存预算 12GB", "parent_id": "n1", "origin": "node_input"},
                {"id": "n_source", "kind": "source", "label": "SGLang 部署手册", "parent_id": "n1", "origin": "reference"},
            ],
            "edges": [
                {"id": "e1", "from": "n1", "to": "n_stale_ind", "relation": "顾虑"},
                {"id": "e2", "from": "n1", "to": "n_manual", "relation": "约束"},
                {"id": "e3", "from": "n1", "to": "n_source", "relation": "文献"},
            ],
        }

        res = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-replace",
                "body": new_body,
                "prev_body": prev_body,
                "current_graph": graph,
                "seq": 1,
            },
        )
        assert res.status_code == 200
        events = _parse_sse(res.text)
        ops = [d["op"] for n, d in events if n == "graph_op"]
        # 1) 0.6B 先移除失效归纳卡，主模型重复 remove_node 被去重，非正文节点 remove_node 被硬拦截
        assert ops[0] == {"op": "remove_node", "id": "n_stale_ind"}
        assert all(not (o["op"] == "remove_node" and o["id"] in ("n_manual", "n_source")) for o in ops)
        assert any(o["op"] == "upsert_node" and o["id"] == "n_new_local" for o in ops)
        assert sum(1 for o in ops if o["op"] == "remove_node" and o["id"] == "n_stale_ind") == 1

        # 2) 主模型 Prompt 中清晰标注非正文节点 origin，防模型误删
        assert len(llm_payloads) == 1
        live_prompt = llm_payloads[0]["messages"][-1]["content"]
        assert '"origin":"node_input"' in live_prompt
        assert '"origin":"reference"' in live_prompt

        ckpt = next(d["checkpoint"] for n, d in events if n == "checkpoint")
        surviving_ids = {n["id"] for n in ckpt["graph"]["nodes"]}
        assert surviving_ids == {"n1", "n_manual", "n_source", "n_new_local"}


def test_cloud_openai_dialect_strips_sglang_fields_and_caches_unsupported_schema(tmp_path):
    """验证公网商业 API 自动剔除 SGLang 专属字段，且不支持 oneOf Schema 时首次降级后记忆直发（1 RTT）。"""
    import asyncio
    from server.thinking_graph import (
        classify_llm_dialect,
        clear_schema_capability_cache,
        is_schema_unsupported,
    )

    clear_schema_capability_cache()
    try:
        # 1) 方言分类：本地保留 Qwen4 / Qwen3 SGLang 协议，公网一律走标准 openai_cloud
        assert classify_llm_dialect("http://127.0.0.1:30000/v1", "Qwen4-35B-A3B") == "qwen4_sglang"
        assert classify_llm_dialect("http://127.0.0.1:30000/v1", "Qwen/Qwen3-4B-FP8") == "qwen3_sglang"
        assert classify_llm_dialect("https://api.openai.com/v1", "gpt-4o-mini") == "openai_cloud"
        assert classify_llm_dialect("https://api.deepseek.com/v1", "deepseek-chat") == "openai_cloud"
        assert classify_llm_dialect("https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen3-32b") == "openai_cloud"

        # 2) 公网请求体字段清洗：不带 top_k / presence_penalty / chat_template_kwargs / 非标 off 或 xhigh
        sample_msgs = [{"role": "user", "content": "梳理一下方案利弊。"}]
        cloud_client = ThinkingStreamClient(
            base_url="https://api.openai.com/v1",
            model="gpt-4o-mini",
            api_key="sk-test-cloud",
        )
        p_off = cloud_client.build_request_payload(messages=sample_msgs, profile=select_reasoning_profile(1, 0.95))
        assert "top_k" not in p_off
        assert "presence_penalty" not in p_off
        assert "chat_template_kwargs" not in p_off
        assert "reasoning_effort" not in p_off

        p_xhigh = cloud_client.build_request_payload(
            messages=sample_msgs,
            profile=select_reasoning_profile(5, 0.40, allow_xhigh=True),
        )
        assert "top_k" not in p_xhigh
        assert "reasoning_effort" not in p_xhigh

        # OpenAI 推理系列仅在 high/xhigh 档发标准 "high"，绝不发 "off"/"xhigh"
        o3_client = ThinkingStreamClient(
            base_url="https://api.openai.com/v1",
            model="o3-mini",
            api_key="sk-test-cloud",
        )
        assert "reasoning_effort" not in o3_client.build_request_payload(
            messages=sample_msgs, profile=select_reasoning_profile(1, 0.95)
        )
        o3_high = o3_client.build_request_payload(
            messages=sample_msgs, profile=select_reasoning_profile(5, 0.40, allow_xhigh=True)
        )
        assert o3_high["reasoning_effort"] == "high"
        assert "top_k" not in o3_high

        # GLM-5.3 云端兼容保留标准 low / high
        glm_client = ThinkingStreamClient(
            base_url="https://open.bigmodel.cn/api/paas/v4",
            model="glm-5.3-flash",
            api_key="sk-test-glm",
        )
        assert glm_client.build_request_payload(
            messages=sample_msgs, profile=select_reasoning_profile(1, 0.95)
        )["reasoning_effort"] == "low"
        assert glm_client.build_request_payload(
            messages=sample_msgs, profile=select_reasoning_profile(5, 0.90)
        )["reasoning_effort"] == "high"

        # 3) 模拟严格云端点：遇到 top_k / 非标 reasoning_effort 报 400，遇到复杂 json_schema 报 400
        seen_bodies: list[dict[str, Any]] = []

        def strict_cloud_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_bodies.append(body)
            if "top_k" in body or "chat_template_kwargs" in body:
                return httpx.Response(400, json={"error": "unrecognized parameter top_k"})
            if body.get("reasoning_effort") in ("off", "xhigh"):
                return httpx.Response(400, json={"error": "invalid reasoning_effort"})
            if "response_format" in body:
                return httpx.Response(400, json={"error": "oneOf json_schema not supported"})
            sse_line = '{"op":"upsert_node","id":"n_cloud","kind":"issue","label":"云端开箱即用验证","parent_id":null}\n'
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'content': sse_line}}]}, ensure_ascii=False)}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

        stream_client = ThinkingStreamClient(
            base_url="https://api.deepseek.com/v1",
            model="deepseek-chat",
            api_key="sk-test-ds",
            transport=httpx.MockTransport(strict_cloud_handler),
        )

        async def _collect_once() -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            async for op, _tps in stream_client.stream_graph_ops(
                messages=sample_msgs,
                profile=select_reasoning_profile(1, 0.95),
                raw_text="云端开箱即用验证。",
                current_graph={"nodes": [], "edges": []},
            ):
                out.append(op)
            return out

        # 第 1 次请求：先试带 json_schema（400）→ 自动降级无 schema 成功（共 2 次 POST），并写入端点能力记忆
        ops_turn1 = asyncio.run(_collect_once())
        assert len(ops_turn1) == 1 and ops_turn1[0]["id"] == "n_cloud"
        assert len(seen_bodies) == 2
        assert "response_format" in seen_bodies[0]
        assert "response_format" not in seen_bodies[1]
        assert is_schema_unsupported("https://api.deepseek.com/v1", "deepseek-chat") is True

        # 第 2 次请求：命中能力记忆，直接跳过 json_schema 单次往返（总请求数仅 +1）
        ops_turn2 = asyncio.run(_collect_once())
        assert len(ops_turn2) == 1
        assert len(seen_bodies) == 3
        assert "response_format" not in seen_bodies[2]

        # 节点发散同样命中能力记忆，不再白费 400 往返
        async def _collect_diverge() -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            async for op, _tps in stream_client.stream_diverge_ops(
                messages=sample_msgs,
                profile=select_reasoning_profile(4, 0.85),
                target_node_id="n_cloud",
            ):
                out.append(op)
            return out

        div_ops = asyncio.run(_collect_diverge())
        assert len(div_ops) == 1
        assert len(seen_bodies) == 4
        assert "response_format" not in seen_bodies[3]
    finally:
        clear_schema_capability_cache()


def test_cloud_api_mode_short_circuits_decision_gate_and_exposes_runtime_capabilities(tmp_path, monkeypatch):
    """验证纯云端模式 0ms 短路 :30001、能力接口准确下发三态运行模式、以及 PENSIEVE_OFFLINE=1 物理断网锁。"""
    import asyncio
    from server.thinking_graph import build_default_thinking_engine, describe_engine_runtime

    monkeypatch.delenv("PENSIEVE_THINKING_MOCK", raising=False)
    monkeypatch.delenv("PENSIEVE_OFFLINE", raising=False)
    monkeypatch.delenv("PENSIEVE_DECISION_BASE_URL", raising=False)
    monkeypatch.delenv("PENSIEVE_DEEP_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("PENSIEVE_DEEP_LLM_MODEL", raising=False)
    monkeypatch.delenv("PENSIEVE_DEEP_LLM_API_KEY", raising=False)

    # 1) 纯云端 API Key 模式（未填 :30001）：自动短路 gate，runtime_mode="cloud_api", debounce=1200ms
    monkeypatch.setenv("PENSIEVE_LLM_BASE_URL", "https://api.deepseek.com/v1")
    monkeypatch.setenv("PENSIEVE_LLM_MODEL", "deepseek-chat")
    monkeypatch.setenv("PENSIEVE_LLM_API_KEY", "sk-test-only")
    cloud_engine = build_default_thinking_engine()
    assert cloud_engine.gate_client.enabled is False

    gate_hits = 0

    def fail_if_gate_called(_request: httpx.Request) -> httpx.Response:
        nonlocal gate_hits
        gate_hits += 1
        raise AssertionError("纯云端模式下不应请求 127.0.0.1:30001")

    cloud_engine.gate_client._transport = httpx.MockTransport(fail_if_gate_called)
    gate_decision = asyncio.run(
        cloud_engine.gate_client.evaluate_turn(
            body="对比两个架构方案的长期维护代价。",
            prev_body="",
            graph_summary='{"nodes":[],"edges":[]}',
        )
    )
    assert gate_hits == 0
    assert gate_decision.fallback is True
    assert gate_decision.gate_ms == 0.0
    assert (
        asyncio.run(
            cloud_engine.gate_client.reconcile_deletion_candidates(
                body="剩余正文",
                deleted_text="删减内容",
                candidates=[{"id": "n1", "kind": "fact", "label": "旧约束"}],
            )
        )
        is None
    )
    assert gate_hits == 0

    app = create_app(db_path=tmp_path / "cloud-cap.db", auth_password="pw")
    app.state.thinking_engine = cloud_engine
    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200
        cap = client.get("/api/thinking/capabilities").json()
        assert cap["runtime_mode"] == "cloud_api"
        assert cap["gate_mode"] == "heuristic_only"
        assert cap["primary_is_local"] is False
        assert cap["recommended_debounce_ms"] == 1200

    # 2) 本地实时 + 云端深推混合模式：runtime_mode="hybrid", primary_is_local=True, debounce=420ms
    monkeypatch.setenv("PENSIEVE_LLM_BASE_URL", "http://127.0.0.1:30000/v1")
    monkeypatch.setenv("PENSIEVE_LLM_MODEL", "Qwen4-35B-A3B")
    monkeypatch.setenv("PENSIEVE_DEEP_LLM_BASE_URL", "https://api.deepseek.com/v1")
    monkeypatch.setenv("PENSIEVE_DEEP_LLM_MODEL", "deepseek-reasoner")
    monkeypatch.setenv("PENSIEVE_DEEP_LLM_API_KEY", "sk-deep-test")
    hybrid_engine = build_default_thinking_engine()
    assert hybrid_engine.gate_client.enabled is True
    assert hybrid_engine.deep_stream_client is not None
    hybrid_runtime = describe_engine_runtime(hybrid_engine)
    assert hybrid_runtime["runtime_mode"] == "hybrid"
    assert hybrid_runtime["gate_mode"] == "sglang_decisions"
    assert hybrid_runtime["primary_is_local"] is True
    assert hybrid_runtime["recommended_debounce_ms"] == 420

    # 3) 赛场断网锁 PENSIEVE_OFFLINE=1：即使残留公网 DEEP 配置，物理锁定 local_sglang 且 deep_api_configured=False
    monkeypatch.setenv("PENSIEVE_OFFLINE", "1")
    offline_engine = build_default_thinking_engine()
    assert offline_engine.deep_stream_client is None
    app_off = create_app(db_path=tmp_path / "offline-cap.db", auth_password="pw")
    app_off.state.thinking_engine = offline_engine
    with TestClient(app_off) as client:
        app_off.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200
        cap_off = client.get("/api/thinking/capabilities").json()
        assert cap_off["runtime_mode"] == "local_sglang"
        assert cap_off["deep_api_configured"] is False
        assert cap_off["primary_is_local"] is True
        assert cap_off["recommended_debounce_ms"] == 420

    # 4) 单端口本地模式下 :30001 连接拒绝后进入 30s 冷却期，避免每轮停笔重复撞死端口
    monkeypatch.delenv("PENSIEVE_OFFLINE", raising=False)
    connect_attempts = 0

    async def fake_post_connect_error(self, *args, **kwargs):
        nonlocal connect_attempts
        connect_attempts += 1
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post_connect_error)
    cooling_gate = DecisionGateClient(base_url="http://127.0.0.1:30001", cooldown_seconds=30.0)
    d1 = asyncio.run(cooling_gate.evaluate_turn(body="测试首轮断连。", prev_body="", graph_summary='{"nodes":[],"edges":[]}'))
    d2 = asyncio.run(cooling_gate.evaluate_turn(body="测试冷却期跳过。", prev_body="", graph_summary='{"nodes":[],"edges":[]}'))
    assert d1.fallback is True and d2.fallback is True
    assert connect_attempts == 1
    assert d2.gate_ms == 0.0


def test_local_proxy_gateway_cloud_models_use_cloud_dialect_and_short_circuit_gate(tmp_path, monkeypatch):
    """验证经本机代理网关（如 LiteLLM 127.0.0.1:4000 / One-API）转发的外部模型正确归类为 cloud_api：
    - 走 openai_cloud 方言、清洗 SGLang 专属字段、高思考档自动预留 2048 tokens；
    - 未显式配置 :30001 时 0ms 短路启发式门控，并下发 1200ms 云端省流防抖；
    - 不破坏本地 Qwen3 / Qwen4 SGLang 原生方言。
    """
    from server.thinking_graph import (
        NdjsonGraphOpParser,
        build_default_thinking_engine,
        classify_llm_dialect,
        describe_engine_runtime,
    )

    monkeypatch.delenv("PENSIEVE_THINKING_MOCK", raising=False)
    monkeypatch.delenv("PENSIEVE_OFFLINE", raising=False)
    monkeypatch.delenv("PENSIEVE_DECISION_BASE_URL", raising=False)
    monkeypatch.delenv("PENSIEVE_DEEP_LLM_BASE_URL", raising=False)

    # 1) 本机代理转发外部模型一律走 openai_cloud，即便模型名包含 qwen3 但带外部路由前缀（如 openrouter/qwen3-coder-next）
    assert classify_llm_dialect("http://127.0.0.1:4000/v1", "auto/deepseek-chat") == "openai_cloud"
    assert classify_llm_dialect("http://127.0.0.1:4000/v1", "openrouter/qwen3-coder-next") == "openai_cloud"
    assert classify_llm_dialect("http://127.0.0.1:4000/v1", "deepseek-chat") == "openai_cloud"
    assert classify_llm_dialect("http://127.0.0.1:30000/v1", "Qwen/Qwen3-4B-FP8") == "qwen3_sglang"
    assert classify_llm_dialect("http://127.0.0.1:30000/v1", "RadixArk/DaisyRose-27B") == "qwen3_sglang"
    assert classify_llm_dialect("http://127.0.0.1:30000/v1", "RadixArk/DaisyRose-27B-FP8") == "qwen3_sglang"
    assert classify_llm_dialect("https://openrouter.ai/api/v1", "RadixArk/DaisyRose-27B") == "openai_cloud"
    assert classify_llm_dialect("http://127.0.0.1:30000/v1", "Qwen4-35B-A3B") == "qwen4_sglang"
    assert classify_llm_dialect("http://100.64.10.20:30000/v1", "RadixArk/Qwen4-35B-A3B-NVFP4") == "qwen4_sglang"

    # 2) 本机代理 + auto/deepseek-chat：0ms 短路 :30001 + cloud_api + 1200ms 防抖 + high 档 2048 tokens
    monkeypatch.setenv("PENSIEVE_LLM_BASE_URL", "http://127.0.0.1:4000/v1")
    monkeypatch.setenv("PENSIEVE_LLM_MODEL", "auto/deepseek-chat")
    monkeypatch.setenv("PENSIEVE_LLM_API_KEY", "sk-proxy-test")
    proxy_engine = build_default_thinking_engine()
    assert proxy_engine.gate_client.enabled is False
    assert proxy_engine.stream_client.dialect == "openai_cloud"

    runtime = describe_engine_runtime(proxy_engine)
    assert runtime["runtime_mode"] == "cloud_api"
    assert runtime["gate_mode"] == "heuristic_only"
    assert runtime["primary_is_local"] is False
    assert runtime["recommended_debounce_ms"] == 1200

    sample_msgs = [{"role": "user", "content": "测试云端高档位预算。"}]
    payload_high = proxy_engine.stream_client.build_request_payload(
        messages=sample_msgs,
        profile=select_reasoning_profile(5, 0.70),
    )
    assert payload_high["max_tokens"] == 2048
    assert "top_k" not in payload_high
    assert "presence_penalty" not in payload_high
    assert "reasoning_effort" not in payload_high

    # 3) 带路由前缀的 glm-5.3 保留标准 low/high reasoning_effort
    glm_proxy = ThinkingStreamClient(
        base_url="http://127.0.0.1:4000/v1",
        model="zhipu/glm-5.3",
        api_key="sk-proxy-test",
    )
    assert glm_proxy.dialect == "openai_cloud"
    assert glm_proxy.build_request_payload(
        messages=sample_msgs, profile=select_reasoning_profile(1, 0.95)
    )["reasoning_effort"] == "low"
    glm_high = glm_proxy.build_request_payload(
        messages=sample_msgs, profile=select_reasoning_profile(5, 0.70)
    )
    assert glm_high["reasoning_effort"] == "high"
    assert glm_high["max_tokens"] == 2048

    # 4) 外部模型输出 Markdown ```json 围栏包裹多行 JSON 与 add_node 别名时仍能流式解析
    parser = NdjsonGraphOpParser("测试围栏与别名兼容。")
    fenced_chunks = [
        "```js",
        'on\n{\n  "focus_angle": "边界校验",\n  "ops": [\n',
        '    {"op": "add_node", "id": "d_1", "kind": "con", "label": "断网无本地兜底", "parent_id": "n1"}\n',
        "  ]\n}\n```",
    ]
    parsed_ops: list[dict[str, Any]] = []
    for chunk in fenced_chunks:
        parsed_ops.extend(parser.feed(chunk))
    parsed_ops.extend(parser.flush())
    assert len(parsed_ops) == 1
    assert parsed_ops[0]["op"] == "upsert_node"
    assert parsed_ops[0]["id"] == "d_1"
    assert parsed_ops[0]["kind"] == "con"

    # 5) 端点路径归一化：裸主机自动补 /v1，非 /v1 官方兼容路径（火山方舟 /api/v3、智谱 /api/paas/v4、Gemini /v1beta/openai）原样保留
    assert ThinkingStreamClient(base_url="http://127.0.0.1:30000").base_url == "http://127.0.0.1:30000/v1"
    assert ThinkingStreamClient(base_url="https://api.deepseek.com").base_url == "https://api.deepseek.com/v1"
    assert (
        ThinkingStreamClient(base_url="https://ark.cn-beijing.volces.com/api/v3", model="doubao-seed-1-6-flash-250615").base_url
        == "https://ark.cn-beijing.volces.com/api/v3"
    )
    assert (
        ThinkingStreamClient(base_url="https://open.bigmodel.cn/api/paas/v4/", model="glm-4.5-flash").base_url
        == "https://open.bigmodel.cn/api/paas/v4"
    )
    assert (
        ThinkingStreamClient(
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            model="gemini-2.5-flash",
        ).base_url
        == "https://generativelanguage.googleapis.com/v1beta/openai"
    )


def test_node_input_cards_are_protected_from_coalescing_and_body_stream_overwrite(tmp_path):
    """验证用户手写或手改升级为 origin='node_input' 的卡片：
    1) ClauseContinuationCoalescer 跳过非正文节点，不在同分句续写时合并覆写；
    2) stream_thinking_graph 主正文 SSE 流拦截模型对既有 node_input 节点的同 id upsert_node 覆写。
    """
    from server.thinking_graph import ClauseContinuationCoalescer

    raw_text = "方案选型：本地部署优先并兼顾离线容错能力。"
    coalescer = ClauseContinuationCoalescer(raw_text)
    working_graph = {
        "nodes": [
            {
                "id": "n_edited",
                "kind": "option",
                "label": "用户手改后的方案名称",
                "parent_id": None,
                "origin": "node_input",
                "evidence": {"start": 0, "end": 11, "quote": "方案选型：本地部署优先"},
            }
        ],
        "edges": [],
    }
    continuation_op = {
        "op": "upsert_node",
        "id": "n_next",
        "kind": "option",
        "label": "兼顾离线容错能力",
        "parent_id": None,
        "evidence": {"start": 11, "end": len(raw_text) - 1, "quote": "并兼顾离线容错能力"},
    }
    coalesced = coalescer.process(continuation_op, working_graph)
    assert coalesced is not None
    # 严禁复用 n_edited 的 id 把用户手改卡片覆盖掉
    assert coalesced["id"] == "n_next"

    def gate_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "decisions": [
                    {"name": "should_update", "value": "yes", "label_mass": 0.94},
                    {"name": "thinking_move", "value": "branching", "label_mass": 0.90},
                    {"name": "complexity", "value": 2, "label_mass": 0.90},
                    {"name": "need_rag", "value": "no", "label_mass": 0.92},
                ]
            },
        )

    def llm_tries_to_overwrite_node_input(request: httpx.Request) -> httpx.Response:
        content = json.dumps(
            {
                "intent": "decision",
                "active_topic": "方案选型",
                "is_new_topic": False,
                "ops": [
                    # 试图同 id 覆盖用户已手改的 node_input 节点
                    {
                        "op": "upsert_node",
                        "id": "n_edited",
                        "kind": "issue",
                        "label": "被模型覆盖的旧标题",
                        "parent_id": None,
                        "quote": "方案选型：本地部署优先",
                    },
                    # 正常新增的另一张正文卡仍应允许上屏
                    {
                        "op": "upsert_node",
                        "id": "n_fresh",
                        "kind": "fact",
                        "label": "兼顾离线容错能力",
                        "parent_id": "n_edited",
                        "quote": "并兼顾离线容错能力。",
                    },
                ],
            },
            ensure_ascii=False,
        )
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': content}}]}, ensure_ascii=False)}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    app = create_app(db_path=tmp_path / "node-input-guard.db", auth_password="pw")
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=DecisionGateClient(transport=httpx.MockTransport(gate_handler)),
        stream_client=ThinkingStreamClient(transport=httpx.MockTransport(llm_tries_to_overwrite_node_input)),
    )

    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        res = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-node-input-guard",
                "body": raw_text,
                "prev_body": "方案选型：本地部署优先",
                "current_graph": working_graph,
                "seq": 1,
            },
        )
        assert res.status_code == 200
        events = _parse_sse(res.text)
        ops = [d["op"] for n, d in events if n == "graph_op"]
        assert all(not (o["op"] == "upsert_node" and o["id"] == "n_edited") for o in ops)
        assert any(o["op"] == "upsert_node" and o["id"] == "n_fresh" for o in ops)

        ckpt = next(d["checkpoint"] for n, d in events if n == "checkpoint")
        edited = next(n for n in ckpt["graph"]["nodes"] if n["id"] == "n_edited")
        assert edited["label"] == "用户手改后的方案名称"
        assert edited["kind"] == "option"
        assert edited["origin"] == "node_input"


def test_answered_ghost_promotes_to_subissue_reparents_answer_and_blocks_resurrection(tmp_path):
    """形态 A 验收：
    1. 正文中已实质作答的虚线盲点（n4）原地转正为实线 issue 子议题；
    2. 画布中既有的平级散落回答卡（n2）自动重挂到 n4 下方，形成清晰「总议题 -> 子议题 -> 回答判断」层级；
    3. 仅插入引导冒号但尚未填写答案的盲点（n3）保持 ghost_question 待答状态，且拦截针对空冒号行抢跑生成的伪实线卡；
    4. 即使首行仍残留原问题或 ______ 空白，模型试图重复产出的同主题 ghost_question 也被确定性拦截不复活。
    """
    line1 = "我想先理清 Palantir 的 FDE 在客户现场承担哪些具体职责、与产品团队的边界如何划分：______帮我分析一下Palantir的FDE部署逻辑"
    line2_prefix = "关于「FDE 与产品团队的边界划分」，我的判断是："
    line2_ans = "FDE应该能够促进产品团队的产品数据回流和迭代优化。"
    line3_unanswered = "关于「FDE 在客户现场的具体职责」，我的判断是："
    raw_text = f"{line1}\n{line2_prefix}{line2_ans}\n{line3_unanswered}"

    ans_start = raw_text.index(line2_ans)
    ans_end = ans_start + len(line2_ans)
    root_quote = "帮我分析一下Palantir的FDE部署逻辑"
    root_start = raw_text.index(root_quote)

    initial_graph = {
        "nodes": [
            {
                "id": "n1",
                "kind": "issue",
                "label": "分析 Palantir 的 FDE 部署逻辑",
                "parent_id": None,
                "origin": "body",
                "stage": "committed",
                "evidence": {
                    "start": root_start,
                    "end": root_start + len(root_quote),
                    "quote": root_quote,
                    "source_type": "diary_body",
                },
            },
            {
                "id": "n2",
                "kind": "fact",
                "label": "FDE 促进产品数据回流与迭代",
                "parent_id": "n1",
                "origin": "body",
                "stage": "committed",
                "evidence": {
                    "start": ans_start,
                    "end": ans_end,
                    "quote": line2_ans,
                    "source_type": "diary_body",
                },
            },
            {
                "id": "n3",
                "kind": "ghost_question",
                "label": "FDE 在客户现场的具体职责",
                "parent_id": "n1",
                "insert_skeleton": "我认为 FDE 在客户现场的具体职责是：______",
            },
            {
                "id": "n4",
                "kind": "ghost_question",
                "label": "FDE 与产品团队的边界划分",
                "parent_id": "n1",
                "insert_skeleton": "我认为 FDE 与产品团队的边界应当这样划分：______",
            },
        ],
        "edges": [
            {"id": "e_n1_n2", "from": "n1", "to": "n2", "relation": "补充论据"},
            {"id": "e_n1_n3", "from": "n1", "to": "n3", "relation": "待追问"},
            {"id": "e_n1_n4", "from": "n1", "to": "n4", "relation": "待追问"},
        ],
    }

    def gate_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "decisions": [
                    {"name": "should_update", "value": "yes", "label_mass": 0.93},
                    {"name": "thinking_move", "value": "branching", "label_mass": 0.91},
                    {"name": "complexity", "value": 2, "label_mass": 0.90},
                    {"name": "need_rag", "value": "no", "label_mass": 0.95},
                ]
            },
        )

    def llm_tries_duplicate_ghost_and_empty_skeleton(request: httpx.Request) -> httpx.Response:
        content = json.dumps(
            {
                "intent": "reflection",
                "active_topic": "FDE 部署逻辑",
                "is_new_topic": False,
                "ops": [
                    # 1) 模型被第 1 行的 ______ 误导，试图重新生成已作答议题的 ghost_question -> 应被拦截
                    {
                        "op": "upsert_node",
                        "id": "g_resurrect",
                        "kind": "ghost_question",
                        "label": "待思考：FDE 与产品团队的边界如何划分？",
                        "parent_id": "n1",
                        "insert_skeleton": "关于「FDE 与产品团队的边界划分」，我的判断是：",
                    },
                    {"op": "upsert_edge", "id": "e_n1_g_resurrect", "from": "n1", "to": "g_resurrect", "relation": "待追问"},
                    # 2) 模型对第 3 行尚未作答的空冒号行抢跑生成实线卡 -> 应被拦截
                    {
                        "op": "upsert_node",
                        "id": "n_premature",
                        "kind": "issue",
                        "label": "FDE 现场具体职责待定",
                        "parent_id": "n1",
                        "quote": line3_unanswered,
                    },
                ],
            },
            ensure_ascii=False,
        )
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': content}}]}, ensure_ascii=False)}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    app = create_app(db_path=tmp_path / "ghost-form-a.db", auth_password="pw")
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=DecisionGateClient(transport=httpx.MockTransport(gate_handler)),
        stream_client=ThinkingStreamClient(transport=httpx.MockTransport(llm_tries_duplicate_ghost_and_empty_skeleton)),
    )

    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        res = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-fde-form-a",
                "body": raw_text,
                "prev_body": line1,
                "current_graph": initial_graph,
                "seq": 1,
            },
        )
        assert res.status_code == 200
        events = _parse_sse(res.text)
        ckpt = next(d["checkpoint"] for n, d in events if n == "checkpoint")
        nodes_by_id = {n["id"]: n for n in ckpt["graph"]["nodes"]}
        edges = ckpt["graph"]["edges"]

        # n4 原地转正为实线 issue 子议题，且剥离 insert_skeleton
        assert nodes_by_id["n4"]["kind"] == "issue"
        assert nodes_by_id["n4"]["label"] == "FDE 与产品团队的边界划分"
        assert nodes_by_id["n4"]["parent_id"] == "n1"
        assert "insert_skeleton" not in nodes_by_id["n4"]
        assert any(e["from"] == "n1" and e["to"] == "n4" and e["relation"] == "拆解子问题" for e in edges)

        # 既有回答卡 n2 自愈归拢到 n4 下方，自动升级为 conclusion（判断结论）并补齐 ai_review，旧平级边 e_n1_n2 被清理
        assert nodes_by_id["n2"]["parent_id"] == "n4"
        assert nodes_by_id["n2"]["kind"] == "conclusion"
        assert isinstance(nodes_by_id["n2"].get("ai_review"), str) and len(nodes_by_id["n2"]["ai_review"]) >= 12
        assert any(e["from"] == "n4" and e["to"] == "n2" and e["relation"] == "回答判断" for e in edges)
        assert not any(e["from"] == "n1" and e["to"] == "n2" for e in edges)

        # 导出个人笔记 Markdown 时输出【判断】标签，且不将 AI 评价混入用户个人正文
        synth = client.post("/api/thinking/synthesize", json={"graph": ckpt["graph"]})
        assert synth.status_code == 200
        md = synth.json()["markdown"]
        assert "【判断】FDE 促进产品数据回流与迭代" in md
        assert nodes_by_id["n2"]["ai_review"] not in md

        # 未作答的 n3 保持 ghost_question，且伪实线卡与复活盲点均被拦截
        assert nodes_by_id["n3"]["kind"] == "ghost_question"
        assert "g_resurrect" not in nodes_by_id
        assert "n_premature" not in nodes_by_id


def test_seeding_unanswered_skeleton_skips_llm_then_answering_grows_child_card(tmp_path):
    """验证仅点击盲点种入待答冒号行时 0 模型调用跳过，随后补写实质回答时原地转正并挂上回答子卡。"""
    base_body = "帮我分析一下 Palantir 的 FDE 部署逻辑。"
    seeded_body = f"{base_body}\n关于「FDE 在客户现场的具体职责」，我的判断是："
    answered_body = f"{seeded_body}承担驻场数据接入与业务工作流定制。"

    initial_graph = {
        "nodes": [
            {
                "id": "n1",
                "kind": "issue",
                "label": "分析 Palantir 的 FDE 部署逻辑",
                "parent_id": None,
                "origin": "body",
                "stage": "committed",
            },
            {
                "id": "n3",
                "kind": "ghost_question",
                "label": "待思考：FDE 在客户现场的具体职责",
                "parent_id": "n1",
                "insert_skeleton": "关于「FDE 在客户现场的具体职责」，我的判断是：",
            },
        ],
        "edges": [
            {"id": "e_n1_n3", "from": "n1", "to": "n3", "relation": "待追问"},
        ],
    }

    llm_calls = 0

    def gate_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "decisions": [
                    {"name": "should_update", "value": "yes", "label_mass": 0.92},
                    {"name": "thinking_move", "value": "branching", "label_mass": 0.90},
                    {"name": "complexity", "value": 2, "label_mass": 0.90},
                    {"name": "need_rag", "value": "no", "label_mass": 0.95},
                ]
            },
        )

    def llm_answer_handler(request: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        llm_calls += 1
        content = json.dumps(
            {
                "intent": "reflection",
                "active_topic": "FDE 现场职责",
                "is_new_topic": False,
                "ops": [
                    {
                        "op": "upsert_node",
                        "id": "n_duty_ans",
                        "kind": "conclusion",
                        "label": "驻场数据接入与业务工作流定制",
                        "parent_id": "n1",
                        "quote": "承担驻场数据接入与业务工作流定制。",
                        "ai_review": "明确了前线交付抓手，但需划清一次性客户驻场脚本与可沉淀产品模块的职责边界。",
                    },
                    {"op": "upsert_edge", "id": "e_n1_n_duty_ans", "from": "n1", "to": "n_duty_ans", "relation": "前提约束"},
                ],
            },
            ensure_ascii=False,
        )
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': content}}]}, ensure_ascii=False)}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    app = create_app(db_path=tmp_path / "ghost-seed-then-answer.db", auth_password="pw")
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=DecisionGateClient(transport=httpx.MockTransport(gate_handler)),
        stream_client=ThinkingStreamClient(transport=httpx.MockTransport(llm_answer_handler)),
    )

    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        # 第 1 步：仅种入未答骨架行 -> 门控短路跳过，0 次主模型请求
        r1 = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-seed-answer",
                "body": seeded_body,
                "prev_body": base_body,
                "current_graph": initial_graph,
                "seq": 1,
            },
        )
        assert r1.status_code == 200
        e1 = _parse_sse(r1.text)
        gate_evt = next(d for n, d in e1 if n == "gate")
        assert gate_evt["should_update"] is False
        assert llm_calls == 0

        # 第 2 步：用户在冒号后写出实质回答 -> n3 原地转正为 issue，且模型产出的回答卡自动收拢挂到 n3 下
        r2 = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-seed-answer",
                "body": answered_body,
                "prev_body": seeded_body,
                "current_graph": initial_graph,
                "seq": 2,
            },
        )
        assert r2.status_code == 200
        assert llm_calls == 1
        e2 = _parse_sse(r2.text)
        ckpt2 = next(d["checkpoint"] for n, d in e2 if n == "checkpoint")
        by_id = {n["id"]: n for n in ckpt2["graph"]["nodes"]}
        assert by_id["n3"]["kind"] == "issue"
        assert by_id["n_duty_ans"]["kind"] == "conclusion"
        assert by_id["n_duty_ans"]["parent_id"] == "n3"
        assert "职责边界" in by_id["n_duty_ans"]["ai_review"]
        assert any(e["from"] == "n3" and e["to"] == "n_duty_ans" for e in ckpt2["graph"]["edges"])


def test_no_decision_gate_lexical_reconcile_and_empty_body_fast_path(tmp_path):
    """验证无 :30001 网关（云端/代理模式）时的确定性词法预删、悬空盲点回收与空正文快路径 0。"""
    llm_calls: list[dict[str, Any]] = []

    def llm_append_only(request: httpx.Request) -> httpx.Response:
        llm_calls.append(json.loads(request.content.decode("utf-8")))
        content = json.dumps(
            {
                "intent": "decision",
                "active_topic": "本地思考引擎",
                "is_new_topic": False,
                "ops": [
                    {
                        "op": "upsert_node",
                        "id": "n_new_b",
                        "kind": "option",
                        "label": "方案 B：本地思考引擎",
                        "parent_id": "n1",
                        "quote": "方案 B：改用本地思考引擎并保持离线。",
                    }
                ],
            },
            ensure_ascii=False,
        )
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': content}}]}, ensure_ascii=False)}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    app = create_app(db_path=tmp_path / "no-gate-lexical.db", auth_password="pw")
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=DecisionGateClient(enabled=False),
        stream_client=ThinkingStreamClient(
            base_url="https://api.deepseek.com/v1",
            model="deepseek-chat",
            api_key="sk-test",
            transport=httpx.MockTransport(llm_append_only),
        ),
    )

    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        base_graph = {
            "nodes": [
                {
                    "id": "n1",
                    "kind": "issue",
                    "label": "架构选型",
                    "parent_id": None,
                    "origin": "body",
                    "evidence": {"start": 0, "end": 5, "quote": "架构选型。"},
                },
                {
                    "id": "n_stale_cloud",
                    "kind": "con",
                    "label": "外部云端接口成本偏高",
                    "parent_id": "n1",
                    "origin": "body",
                },
                {
                    "id": "g_stale",
                    "kind": "ghost_question",
                    "label": "待思考：云端预算多少？",
                    "parent_id": "n_stale_cloud",
                },
                {
                    "id": "n_manual_keep",
                    "kind": "fact",
                    "label": "本地显存 12GB",
                    "parent_id": "n1",
                    "origin": "node_input",
                },
            ],
            "edges": [
                {"id": "e1", "from": "n1", "to": "n_stale_cloud", "relation": "顾虑"},
                {"id": "e2", "from": "n_stale_cloud", "to": "g_stale", "relation": "盲点"},
                {"id": "e3", "from": "n1", "to": "n_manual_keep", "relation": "约束"},
            ],
        }

        # 1) 删改并存（删云端写本地）且无 :30001：主模型即使未输出 remove_node，流前词法预删仍精确清除旧归纳卡及悬空盲点
        r_replace = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-no-gate",
                "body": "架构选型。\n方案 B：改用本地思考引擎并保持离线。",
                "prev_body": "架构选型。\n方案 A：调用外部云端接口省事但成本偏高。",
                "current_graph": base_graph,
                "seq": 1,
            },
        )
        assert r_replace.status_code == 200
        ev_rep = _parse_sse(r_replace.text)
        ops_rep = [d["op"] for n, d in ev_rep if n == "graph_op"]
        assert ops_rep[0] == {"op": "remove_node", "id": "n_stale_cloud"}
        ckpt_rep = next(d["checkpoint"] for n, d in ev_rep if n == "checkpoint")
        rep_ids = {n["id"] for n in ckpt_rep["graph"]["nodes"]}
        assert rep_ids == {"n1", "n_manual_keep", "n_new_b"}

        # 2) 纯删减且无 :30001：走快路径 B 词法兜底，0 次主模型请求
        calls_before = len(llm_calls)
        r_pure_del = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-no-gate",
                "body": "架构选型。",
                "prev_body": "架构选型。\n方案 A：调用外部云端接口省事但成本偏高。",
                "current_graph": base_graph,
                "seq": 2,
            },
        )
        assert r_pure_del.status_code == 200
        assert len(llm_calls) == calls_before
        ev_del = _parse_sse(r_pure_del.text)
        del_ops = [d["op"] for n, d in ev_del if n == "graph_op"]
        assert del_ops[0] == {"op": "remove_node", "id": "n_stale_cloud"}

        # 3) 正文彻底清空：走快路径 0，0 次主模型请求，清除全部 body 节点并保护 node_input
        r_empty = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-no-gate",
                "body": "",
                "prev_body": "架构选型。",
                "current_graph": base_graph,
                "seq": 3,
            },
        )
        assert r_empty.status_code == 200
        assert len(llm_calls) == calls_before
        ev_empty = _parse_sse(r_empty.text)
        empty_ops = [d["op"] for n, d in ev_empty if n == "graph_op"]
        removed_ids = {o["id"] for o in empty_ops if o["op"] == "remove_node"}
        # g_stale 随父节点 n_stale_cloud 自动级联清理；n1 承接非文献源受保护子节点 n_manual_keep，
        # 按 BUG-176bba-R4-3 保留为降级结构祖先占位并剥离正文 evidence
        assert removed_ids == {"n_stale_cloud"}
        ckpt_empty = next(d["checkpoint"] for n, d in ev_empty if n == "checkpoint")
        by_id_empty = {n["id"]: n for n in ckpt_empty["graph"]["nodes"]}
        assert set(by_id_empty.keys()) == {"n1", "n_manual_keep"}
        assert by_id_empty["n1"].get("evidence") is None
        assert "来源正文已清空" in (by_id_empty["n1"].get("note") or "")
        assert by_id_empty["n_manual_keep"]["parent_id"] == "n1"


def test_topology_routing_prefix_invariance_fanout_guard_and_override(tmp_path):
    """验证思维拓扑路由防误判、RadixAttention 前缀字节守恒、扇出>=5过载护栏及手动覆盖与旧门控回退。"""
    import asyncio
    from server.thinking_graph import (
        _resolve_entry_mode_heuristic,
        _resolve_topology_heuristic,
        build_fanout_guard_hint,
        serialize_prefix_bytes,
    )

    # 1) Transformer 长文（含“先/再/准备/学习”及公式符号）绝不误判为 action_breakdown / daily_plan
    concept_text = (
        "【模块 0：核心问题与前代架构的局限】\n"
        "我们要解决的核心问题是：任意两个词如何以 O(1) 步直接交互？"
        "前代模型有三大结构性瓶颈：1. RNN 串行递推；2. LSTM 容量瓶颈；3. CNN 感受野受限。"
        "准备先理清前置知识，再学习后续注意力机制。"
    )
    derivation_text = (
        "假设 q_j 与 k_j 独立且 Var(q_j)=Var(k_j)=1，求和 s=∑ q_j k_j 的方差 Var(s)=d_k。"
        "除以 √d_k 后 Var(s/√d_k)=1，等价于 Softmax 温度 T=√d_k。"
        "对 Softmax 求导得 ∂p_i/∂z_j = p_i(δ_{ij}-p_j)，先算打分再缩放可防梯度饱和。"
    )
    assert _resolve_topology_heuristic(concept_text, concept_text) == "concept_hierarchy"
    assert _resolve_entry_mode_heuristic(concept_text, concept_text) == "reflection"
    assert _resolve_topology_heuristic(derivation_text, derivation_text) == "causal_derivation"
    assert _resolve_entry_mode_heuristic(derivation_text, derivation_text) == "reflection"

    # 日常计划仍准确归入 action_breakdown / daily_plan
    plan_text = "今天开始开发 Pensieve Demo 第一天，打算把输入输出跑通，晚上再学习 SGLang 用法。"
    assert _resolve_topology_heuristic(plan_text, plan_text) == "action_breakdown"
    assert _resolve_entry_mode_heuristic(plan_text, plan_text) == "daily_plan"

    # 2) 跨拓扑切换时 RadixAttention 固化前缀字节 100% 恒等
    chain = [
        {
            "diary_body_snapshot": concept_text,
            "graph": {"nodes": [{"id": "n1", "kind": "issue", "label": "注意力机制", "parent_id": None}], "edges": []},
            "pinned_rag": [],
        },
        {
            "diary_body_snapshot": f"{concept_text}\n\n{derivation_text}",
            "graph": {
                "nodes": [
                    {"id": "n1", "kind": "issue", "label": "注意力机制", "parent_id": None},
                    {"id": "n2", "kind": "fact", "label": "点积方差等于 d_k", "parent_id": "n1"},
                ],
                "edges": [{"id": "e1", "from": "n1", "to": "n2", "relation": ""}],
            },
            "pinned_rag": [],
        },
    ]
    base_prefix = serialize_prefix_bytes(chain)
    m_concept = build_prefix_aligned_messages(chain, current_body=f"{concept_text}\n\n{derivation_text}", current_graph=chain[-1]["graph"], topology="concept_hierarchy")
    m_deriv = build_prefix_aligned_messages(chain, current_body=f"{concept_text}\n\n{derivation_text}", current_graph=chain[-1]["graph"], topology="causal_derivation")
    m_tradeoff = build_prefix_aligned_messages(chain, current_body=f"{concept_text}\n\n{derivation_text}", current_graph=chain[-1]["graph"], topology="tradeoff_decision")
    assert m_concept[:-1] == m_deriv[:-1] == m_tradeoff[:-1]
    assert json.dumps(m_concept[:-1], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8") == base_prefix
    assert "topology=concept_hierarchy" in m_concept[-1]["content"]
    assert "topology=causal_derivation" in m_deriv[-1]["content"]
    assert "topology=tradeoff_decision" in m_tradeoff[-1]["content"]

    # 3) 扇出过载护栏：直挂实线子节点 >= 5 时仅在 LIVE_TURN 注入提示，不污染历史前缀
    flat_graph = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "理解注意力机制", "parent_id": None},
            *[{"id": f"n{i}", "kind": "fact", "label": f"分项{i}", "parent_id": "n1"} for i in range(2, 7)],
            {"id": "g1", "kind": "ghost_question", "label": "盲点", "parent_id": "n1"},
        ],
        "edges": [],
    }
    hint = build_fanout_guard_hint(flat_graph)
    assert "结构护栏提示" in hint and "已直挂 5 张同级实线卡片" in hint and "n2(分项2)" in hint
    m_flat = build_prefix_aligned_messages(chain, current_body=concept_text, current_graph=flat_graph, topology="concept_hierarchy")
    assert "结构护栏提示" in m_flat[-1]["content"]
    assert all("结构护栏提示" not in msg["content"] for msg in m_flat[:-1])
    assert build_fanout_guard_hint({"nodes": flat_graph["nodes"][:5], "edges": []}) == ""

    # 4) 旧式 :30001 仅返回 entry_mode 时向后兼容映射
    def legacy_gate(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "answers": {
                    "should_update": {"type": "yes_no", "probabilities": {"yes": 0.9, "no": 0.1}},
                    "thinking_move": {"type": "choice", "choice": "framing"},
                    "complexity": {"type": "score", "score": 2.0, "probabilities": {"0": 0.1, "1": 0.2, "2": 0.6, "3": 0.1, "4": 0.0}, "label_mass": 0.9},
                    "need_rag": {"type": "yes_no", "probabilities": {"yes": 0.1, "no": 0.9}},
                    "entry_mode": {"type": "choice", "choice": "decision"},
                }
            },
        )

    legacy_client = DecisionGateClient(transport=httpx.MockTransport(legacy_gate))
    legacy_decision = asyncio.run(legacy_client.evaluate_turn(body="方案 A 和 B 怎么选", prev_body="", graph_summary="{}"))
    assert legacy_decision.topology == "tradeoff_decision"
    assert legacy_decision.entry_mode == "decision"
    assert legacy_decision.sibling_order == "semantic_kind"

    # 5) /api/thinking/stream 支持 topology_override 并落盘至 checkpoint.metrics
    captured_override_llm: list[dict[str, Any]] = []
    override_json = (
        '{"topology":"causal_derivation","anchor_parent_id":null,"active_topic":"缩放因子推导","is_new_topic":true,"ops":['
        '{"op":"upsert_node","id":"n1","kind":"issue","label":"缩放因子推导","parent_id":null,"quote":"求和 s=∑ q_j k_j"},'
        '{"op":"upsert_node","id":"n2","kind":"fact","label":"方差等于 d_k","parent_id":"n1","quote":"Var(s)=d_k"}'
        "]}"
    )

    def override_llm(request: httpx.Request) -> httpx.Response:
        captured_override_llm.append(json.loads(request.content.decode("utf-8")))
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': override_json}}]}, ensure_ascii=False)}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    app = create_app(db_path=tmp_path / "topo-override.db", auth_password="pw")
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=DecisionGateClient(transport=httpx.MockTransport(legacy_gate)),
        stream_client=ThinkingStreamClient(transport=httpx.MockTransport(override_llm)),
    )
    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200
        res = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": "d-topo",
                "body": derivation_text,
                "prev_body": "",
                "seq": 1,
                "topology_override": "causal_derivation",
            },
        )
        assert res.status_code == 200
        events = _parse_sse(res.text)
        gate_ev = next(d for n, d in events if n == "gate")
        assert gate_ev["topology"] == "causal_derivation"
        assert gate_ev["topology_source"] == "manual_override"
        assert gate_ev["sibling_order"] == "document_order"
        assert gate_ev["entry_mode"] == "reflection"
        assert "topology=causal_derivation" in captured_override_llm[-1]["messages"][-1]["content"]
        ckpt = next(d["checkpoint"] for n, d in events if n == "checkpoint")
        assert ckpt["metrics"]["topology"] == "causal_derivation"
        assert ckpt["metrics"]["topology_source"] == "manual_override"
        assert ckpt["metrics"]["sibling_order"] == "document_order"


def test_action_breakdown_micro_example_budget_retry_and_disconnect_guard(tmp_path):
    """验证 action_breakdown 微范例、云端低档 1536 tokens 预算、欠拆一次性自愈重试与断连禁落半成品检查点。"""
    from server.thinking_graph import (
        TOPOLOGY_POLICIES,
        is_action_breakdown_under_split,
        select_reasoning_profile,
    )

    plan_text = (
        "今天状态不错，开始推进评测流水线重构第一天。\n"
        "打算上午先跑通基线数据集加载与缓存逻辑，下午补齐超时重试和断点续跑脚本，晚上再整理一份对比基准表给团队评审。\n"
        "明天安排把新指标接入 CI 自动化回归。"
    )

    # 1) action_breakdown 微范例注入 LIVE_TURN + openai_cloud 低档预算升至 1536
    assert "action_breakdown" in TOPOLOGY_POLICIES["action_breakdown"].micro_example
    msgs = build_prefix_aligned_messages(
        [],
        current_body=plan_text,
        current_graph={"nodes": [], "edges": []},
        topology="action_breakdown",
    )
    assert "【本轮 3 层拓扑微范例 · action_breakdown】" in msgs[-1]["content"]

    cloud_client = ThinkingStreamClient(
        base_url="https://api.example.com/v1",
        model="auto/deepseek-v4.1-flash",
    )
    low_payload = cloud_client.build_request_payload(
        messages=msgs,
        profile=select_reasoning_profile(3, 0.90),
    )
    high_payload = cloud_client.build_request_payload(
        messages=msgs,
        profile=select_reasoning_profile(5, 0.90),
    )
    assert low_payload["max_tokens"] == 1536
    assert high_payload["max_tokens"] == 2048

    # 2) is_action_breakdown_under_split 精确识别“仅 1 张根卡且无 action 子节点”的欠拆状态
    only_root = {
        "nodes": [{"id": "n1", "kind": "issue", "label": "评测流水线重构第 1 天", "parent_id": None}],
        "edges": [],
    }
    with_actions = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "评测流水线重构第 1 天", "parent_id": None},
            {"id": "n2", "kind": "action", "label": "上午跑通基线加载", "parent_id": "n1"},
        ],
        "edges": [],
    }
    assert is_action_breakdown_under_split(plan_text, only_root) is True
    assert is_action_breakdown_under_split(plan_text, with_actions) is False

    # 3) 端到端：首轮仅吐 1 张 issue 卡 → 自动触发一次性重试并补齐 action 子节点
    call_count = 0
    retry_prompts: list[str] = []
    first_json = (
        '{"topology":"action_breakdown","anchor_parent_id":null,"active_topic":"评测重构","is_new_topic":true,"ops":['
        '{"op":"upsert_node","id":"n1","kind":"issue","label":"评测流水线重构第 1 天","parent_id":null,"quote":"开始推进评测流水线重构第一天"}'
        "]}"
    )
    second_json = (
        '{"topology":"action_breakdown","anchor_parent_id":"n1","active_topic":"评测重构","is_new_topic":false,"ops":['
        '{"op":"upsert_node","id":"n2","kind":"fact","label":"今日状态不错","parent_id":"n1","quote":"今天状态不错"},'
        '{"op":"upsert_node","id":"n3","kind":"action","label":"上午跑通基线加载与缓存","parent_id":"n1","quote":"上午先跑通基线数据集加载与缓存逻辑"},'
        '{"op":"upsert_node","id":"n4","kind":"action","label":"下午补齐超时重试与续跑","parent_id":"n1","quote":"下午补齐超时重试和断点续跑脚本"}'
        "]}"
    )

    def flaky_action_llm(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        req_body = json.loads(request.content.decode("utf-8"))
        retry_prompts.append(req_body["messages"][-1]["content"])
        content = first_json if call_count == 1 else second_json
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': content}, 'finish_reason': 'stop'}]}, ensure_ascii=False)}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    app = create_app(db_path=tmp_path / "action-retry.db", auth_password="pw")
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=DecisionGateClient(enabled=False),
        stream_client=ThinkingStreamClient(
            base_url="https://api.example.com/v1",
            model="auto/deepseek-v4.1-flash",
            transport=httpx.MockTransport(flaky_action_llm),
        ),
    )
    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200
        res = client.post(
            "/api/thinking/stream",
            json={"diary_id": "d-act", "body": plan_text, "prev_body": "", "seq": 1},
        )
        assert res.status_code == 200
        assert call_count == 2
        assert "补充校验提示" in retry_prompts[1]
        events = _parse_sse(res.text)
        ckpt = next(d["checkpoint"] for n, d in events if n == "checkpoint")
        kinds = [n["kind"] for n in ckpt["graph"]["nodes"]]
        assert kinds == ["issue", "fact", "action", "action"]

    # 4) 客户端在首张卡后断连：严禁触发重试或持久化 1 节点半成品检查点
    import asyncio
    from server.plugins.thinking import ThinkingStreamRequest, stream_thinking_graph
    from server.thinking_graph import list_checkpoints

    class _FakeDisconnectRequest:
        def __init__(self, state_app: Any) -> None:
            self.app = state_app
            self._checks = 0

        async def is_disconnected(self) -> bool:
            self._checks += 1
            return self._checks >= 2

    disc_app = create_app(db_path=tmp_path / "action-disconnect.db", auth_password="pw")
    disc_calls = 0

    def two_op_llm(_request: httpx.Request) -> httpx.Response:
        nonlocal disc_calls
        disc_calls += 1
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': second_json}, 'finish_reason': 'stop'}]}, ensure_ascii=False)}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    disc_app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=DecisionGateClient(enabled=False),
        stream_client=ThinkingStreamClient(
            base_url="https://api.example.com/v1",
            model="auto/deepseek-v4.1-flash",
            transport=httpx.MockTransport(two_op_llm),
        ),
    )

    async def _run_disconnect() -> list[str]:
        resp = await stream_thinking_graph(
            ThinkingStreamRequest(diary_id="d-disc", body=plan_text, prev_body="", seq=1),
            _FakeDisconnectRequest(disc_app),
        )
        chunks: list[str] = []
        async for chunk in resp.body_iterator:
            chunks.append(chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk))
        return chunks

    disc_app.state.job_worker.stop()
    try:
        chunks = asyncio.run(_run_disconnect())
        assert disc_calls == 1
        assert all("event: checkpoint" not in c for c in chunks)
        assert list_checkpoints(disc_app.state.db, "d-disc") == []
    finally:
        disc_app.state.db.close()


def test_formula_card_schema_cleaning_and_mock_stream(tmp_path):
    from server.thinking_graph import (
        build_divergence_ops_json_schema,
        build_thinking_ops_json_schema,
        clean_latex_expression,
        parse_and_validate_graph_op,
    )

    # 1) 定界符剥离与换行保留
    assert clean_latex_expression(r"$$\frac{a}{b}$$") == r"\frac{a}{b}"
    assert clean_latex_expression(r"\[E = mc^2\]") == r"E = mc^2"
    assert clean_latex_expression(r"$x^2 + y^2 = r^2$") == r"x^2 + y^2 = r^2"
    aligned = "\\begin{aligned}\na &= 1 \\\\\nb &= 2\n\\end{aligned}"
    assert clean_latex_expression(f"$$\n{aligned}\n$$") == aligned

    # 2) Schema 强约束：formula 必带 latex，且与通用分支互斥
    schema = build_thinking_ops_json_schema()
    variants = schema["properties"]["ops"]["items"]["oneOf"]
    formula_branch = next(
        v for v in variants if v.get("properties", {}).get("kind", {}).get("const") == "formula"
    )
    assert "latex" in formula_branch["required"]
    div_schema = build_divergence_ops_json_schema()
    div_node = div_schema["properties"]["ops"]["items"]["oneOf"][0]
    assert "formula" in div_node["properties"]["kind"]["enum"]
    assert "latex" in div_node["properties"]

    # 3) 解析校验 + apply_graph_op 保留与类型切换清理
    raw_text = "缩放点积注意力要除以根号 d_k，否则点积方差等于 d_k 会导致 softmax 饱和。"
    quote = "缩放点积注意力要除以根号 d_k"
    op = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "f1",
                "kind": "formula",
                "label": "缩放点积注意力公式",
                "parent_id": "n1",
                "quote": quote,
                "latex": r"$$\frac{QK^T}{\sqrt{d_k}}$$",
            },
            ensure_ascii=False,
        ),
        raw_text,
        existing_ghost_ids=set(),
    )
    assert op is not None
    assert op["kind"] == "formula"
    assert op["latex"] == r"\frac{QK^T}{\sqrt{d_k}}"
    assert op["evidence"]["quote"] == quote
    assert raw_text[op["evidence"]["start"] : op["evidence"]["end"]] == quote

    graph = apply_graph_op({"nodes": [], "edges": []}, op)
    assert graph["nodes"][0]["latex"] == r"\frac{QK^T}{\sqrt{d_k}}"
    # 同 kind=formula 未传新 latex 时保留既有公式；切换为 fact 时清除 latex
    graph_keep = apply_graph_op(
        graph,
        {"op": "upsert_node", "id": "f1", "kind": "formula", "label": "更新标题", "parent_id": "n1"},
    )
    assert graph_keep["nodes"][0]["latex"] == r"\frac{QK^T}{\sqrt{d_k}}"
    graph_fact = apply_graph_op(
        graph_keep,
        {"op": "upsert_node", "id": "f1", "kind": "fact", "label": "改为事实卡", "parent_id": "n1"},
    )
    assert "latex" not in graph_fact["nodes"][0]

    # 4) MockThinkingEngine 对公式正文产出 formula 卡片，并支持经 FastAPI SSE 流式落库
    app = create_app(db_path=tmp_path / "formula.db", auth_password="pw")
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=DecisionGateClient(enabled=False),
        stream_client=MockThinkingEngine(step_delay_ms=0.0),
    )
    app.state.job_worker.stop()
    try:
        client = TestClient(app)
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200
        body = "理解能量与质量关系。质能等价方程满足 $E = mc^2$。"
        res = client.post(
            "/api/thinking/stream",
            json={"diary_id": "d-formula", "body": body, "prev_body": "", "seq": 1},
        )
        assert res.status_code == 200
        events = _parse_sse(res.text)
        ops = [d["op"] for n, d in events if n == "graph_op"]
        formula_ops = [o for o in ops if o.get("op") == "upsert_node" and o.get("kind") == "formula"]
        assert len(formula_ops) == 1
        assert formula_ops[0]["latex"] == "E = mc^2"
        ev = formula_ops[0]["evidence"]
        assert body[ev["start"] : ev["end"]] == ev["quote"]
    finally:
        app.state.db.close()


def test_adaptive_card_tag_icon_schema_cleaning_and_prefix_summary(tmp_path):
    from server.thinking_graph import (
        _canonical_graph_summary,
        build_divergence_ops_json_schema,
        build_thinking_ops_json_schema,
        clean_card_icon,
        clean_card_tag,
        parse_and_validate_graph_op,
    )

    # 1) 图标与动态角色标签清洗：剥离括号、前导重复 Emoji、拦截误填文字与泛化废词
    assert clean_card_icon("🩺") == "🩺"
    assert clean_card_icon("⚠️ 风险") == "⚠️"
    assert clean_card_icon("∑") == "∑"
    assert clean_card_icon("fact") == ""
    assert clean_card_icon("核心") == ""
    assert clean_card_tag(" [🩺 根因假设] ") == "根因假设"
    assert clean_card_tag("SLO 约束") == "SLO 约束"
    assert clean_card_tag("卡片") == ""
    assert clean_card_tag("node") == ""

    # 2) 主图谱 Schema 保持 4 路 upsert_node 分支（保护 H2 消融基线）且每路均要求模型输出 tag 与 icon
    schema = build_thinking_ops_json_schema()
    upsert_branches = [
        v
        for v in schema["properties"]["ops"]["items"]["oneOf"]
        if v.get("properties", {}).get("op", {}).get("const") == "upsert_node"
    ]
    assert len(upsert_branches) == 4
    for branch in upsert_branches:
        assert "tag" in branch["required"]
        assert "icon" in branch["required"]

    div_schema = build_divergence_ops_json_schema()
    div_upsert = div_schema["properties"]["ops"]["items"]["oneOf"][0]
    assert "tag" in div_upsert["required"]
    assert "icon" in div_upsert["required"]

    # 3) 非 formula 节点允许携带定量不等式 latex；空 latex 的 formula 自动安全降级为 fact 并保留动态 tag
    raw_text = "单卡 W7900D 显存 48GB，主模型占 21GB 后 KV 预算上限不超过 27GB。"
    op_fact_latex = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n_mem",
                "kind": "fact",
                "tag": "🧱 显存预算",
                "icon": "🧱",
                "label": "KV 缓存显存预算上限",
                "parent_id": None,
                "quote": "KV 预算上限不超过 27GB",
                "latex": r"$$M_{kv} \le 27\text{ GB}$$",
            },
            ensure_ascii=False,
        ),
        raw_text,
        existing_ghost_ids=set(),
    )
    assert op_fact_latex is not None
    assert op_fact_latex["kind"] == "fact"
    assert op_fact_latex["tag"] == "显存预算"
    assert op_fact_latex["icon"] == "🧱"
    assert op_fact_latex["latex"] == r"M_{kv} \le 27\text{ GB}"

    op_empty_formula = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n_deg",
                "kind": "formula",
                "tag": "核心方程",
                "icon": "∑",
                "label": "未给出表达式的方程描述",
                "parent_id": "n_mem",
                "quote": "单卡 W7900D 显存 48GB",
                "latex": "",
            },
            ensure_ascii=False,
        ),
        raw_text,
        existing_ghost_ids=set(),
    )
    assert op_empty_formula is not None
    assert op_empty_formula["kind"] == "fact"
    assert op_empty_formula["tag"] == "核心方程"

    # 4) RadixAttention 前缀摘要：旧无 tag 节点不输出多余键（字节零漂移），新有 tag/icon 节点稳定输出
    legacy_summary = _canonical_graph_summary(
        {"nodes": [{"id": "n0", "kind": "issue", "label": "旧议题", "parent_id": None}], "edges": []}
    )
    assert '"tag"' not in legacy_summary and '"icon"' not in legacy_summary

    tagged_graph = apply_graph_op({"nodes": [], "edges": []}, op_fact_latex)
    tagged_summary = _canonical_graph_summary(tagged_graph)
    assert '"tag":"显存预算"' in tagged_summary
    assert '"icon":"🧱"' in tagged_summary















