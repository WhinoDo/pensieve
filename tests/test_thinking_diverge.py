"""Phase 2：节点级自由发散、局部路径上下文裁剪、文献源深挖与三层模型路由测试。"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi.testclient import TestClient

from server.main import create_app
from server.thinking_graph import (
    MAX_DIVERGE_CONTEXT_CHARS,
    MockThinkingEngine,
    ThinkingEngineBundle,
    ThinkingStreamClient,
    apply_graph_op,
    build_node_divergence_messages,
    resolve_diverge_target_hint,
    synthesize_graph_to_markdown,
)


def _make_client(tmp_path, *, engine: ThinkingEngineBundle | None = None) -> TestClient:
    tmp_path.mkdir(parents=True, exist_ok=True)
    app = create_app(db_path=tmp_path / "diverge.db", auth_password="pw")
    if engine is not None:
        app.state.thinking_engine = engine
    else:
        mock = MockThinkingEngine(step_delay_ms=0.0)
        app.state.thinking_engine = ThinkingEngineBundle(gate_client=mock, stream_client=mock)
    client = TestClient(app)
    res = client.post("/api/login", json={"password": "pw"})
    assert res.status_code == 200
    return client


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


def test_subgraph_context_prunes_unrelated_branches_and_respects_budget():
    graph = {
        "nodes": [
            {"id": "r1", "kind": "issue", "label": "主题 A：本地小模型推理优化", "parent_id": None},
            {"id": "a1", "kind": "option", "label": "使用 SGLang RadixAttention", "parent_id": "r1"},
            {"id": "r2", "kind": "issue", "label": "完全无关的主题 B：周末露营装备清单", "parent_id": None},
            {"id": "b1", "kind": "action", "label": "买防潮垫和瓦斯炉", "parent_id": "r2"},
        ],
        "edges": [],
    }
    huge_chunks = [
        {
            "doc_id": "doc-1",
            "doc_title": "超长文献",
            "heading": f"第 {i} 章",
            "chunk_text": ("前缀树 KV Cache 复用机制与分页显存管理。" * 120),
        }
        for i in range(6)
    ]
    messages = build_node_divergence_messages(
        graph=graph,
        target_node_id="a1",
        mode="drill_down",
        user_prompt="详细拆解显存驱逐策略",
        reference_chunks=huge_chunks,
    )
    user_msg = messages[1]["content"]
    assert "主题 A：本地小模型推理优化" in user_msg
    assert "使用 SGLang RadixAttention" in user_msg
    assert "周末露营装备清单" not in user_msg
    assert "防潮垫" not in user_msg
    assert len(user_msg) <= MAX_DIVERGE_CONTEXT_CHARS


def test_attach_reference_diverge_with_exact_doc_evidence_and_adopt(tmp_path):
    mock = MockThinkingEngine(step_delay_ms=0.0)
    bundle = ThinkingEngineBundle(gate_client=mock, stream_client=mock)
    client = _make_client(tmp_path, engine=bundle)

    seed_graph = {
        "nodes": [
            {
                "id": "n_root",
                "kind": "issue",
                "label": "设计节点级文献深挖架构",
                "parent_id": None,
                "origin": "body",
                "stage": "committed",
            }
        ],
        "edges": [],
    }
    ref_content = (
        "# 分块索引\n\n"
        "将长参考文献按标题与自然段切分为带精确字符偏移的段落块，避免把数万字全文直接塞进小模型窗口。\n\n"
        "# 混合检索\n\n"
        "CPU 上的轻量 INT8 向量模型可在零显存开销下召回同义术语段落。"
    )

    # 1) 挂载参考文献并生成 source 源节点 + 自动落 ref_attach 检查点
    attach_res = client.post(
        "/api/thinking/references/attach",
        json={
            "diary_id": "diary-2026-12-15",
            "parent_node_id": "n_root",
            "title": "本地轻量 RAG 设计笔记",
            "content": ref_content,
            "source_kind": "paste",
            "create_source_node": True,
            "current_graph": seed_graph,
            "auto_checkpoint": True,
        },
    )
    assert attach_res.status_code == 200
    attach_data = attach_res.json()
    doc_id = attach_data["reference"]["doc_id"]
    source_node_op = next(op for op in attach_data["ops"] if op["op"] == "upsert_node")
    source_node_id = source_node_op["id"]
    assert source_node_op["kind"] == "source"
    assert source_node_op["origin"] == "reference"
    assert attach_data["checkpoint"]["trigger_kind"] == "ref_attach"

    # 验证文献全文与分块可读
    detail_res = client.get(f"/api/thinking/references/{doc_id}")
    assert detail_res.status_code == 200
    assert detail_res.json()["content"] == ref_content
    assert len(detail_res.json()["chunks"]) == 2

    # 将新源节点合入画布并发起「基于文献源节点向深处发散」
    graph_with_ref = {
        "nodes": [*seed_graph["nodes"], {k: v for k, v in source_node_op.items() if k != "op"}],
        "edges": [
            {"id": f"e_n_root_{source_node_id}", "from": "n_root", "to": source_node_id, "relation": "参考文献"}
        ],
    }
    diverge_res = client.post(
        "/api/thinking/diverge",
        json={
            "diary_id": "diary-2026-12-15",
            "target_node_id": source_node_id,
            "parent_ckpt_id": attach_data["checkpoint"]["ckpt_id"],
            "current_graph": graph_with_ref,
            "mode": "drill_down",
            "user_prompt": "如何实现零显存语义召回？",
            "engine_tier": "local",
            "auto_commit": False,
            "seq": 2,
        },
    )
    assert diverge_res.status_code == 200
    events = _parse_sse(diverge_res.text)
    meta = next(payload for name, payload in events if name == "diverge_meta")
    assert meta["tier_used"] == "local"
    assert meta["ref_count"] == 1
    assert meta["chunk_hits"] >= 1

    node_ops = [payload["op"] for name, payload in events if name == "graph_op" and payload["op"]["op"] == "upsert_node"]
    assert len(node_ops) >= 2
    for op in node_ops:
        assert op["stage"] == "candidate"
        assert op["origin"] == "reference"
        ev = op.get("evidence")
        assert ev is not None
        assert ev["source_type"] == "inbox_doc"
        assert ev["source_id"] == doc_id
        assert ref_content[ev["start"] : ev["end"]] == ev["quote"]

    # 2) 采纳第 1 张候选节点并自动清理其余未采纳同级候选
    expanded_graph = {
        "nodes": [*graph_with_ref["nodes"], *[{k: v for k, v in op.items() if k != "op"} for op in node_ops]],
        "edges": [
            *graph_with_ref["edges"],
            *[
                {"id": f"e_{source_node_id}_{op['id']}", "from": source_node_id, "to": op["id"], "relation": "文献细化"}
                for op in node_ops
            ],
        ],
    }
    adopted_target = node_ops[0]["id"]
    adopt_res = client.post(
        "/api/thinking/nodes/adopt",
        json={
            "diary_id": "diary-2026-12-15",
            "parent_ckpt_id": attach_data["checkpoint"]["ckpt_id"],
            "focus_node_id": source_node_id,
            "diary_body_snapshot": "初始思考",
            "graph": expanded_graph,
            "adopt_node_ids": [adopted_target],
            "dismiss_sibling_candidates": True,
        },
    )
    assert adopt_res.status_code == 200
    adopt_data = adopt_res.json()
    assert adopt_data["adopted_ids"] == [adopted_target]
    assert set(adopt_data["removed_ids"]) == {op["id"] for op in node_ops[1:]}
    assert adopt_data["checkpoint"]["trigger_kind"] == "node_diverge"
    adopted_node = next(n for n in adopt_data["graph"]["nodes"] if n["id"] == adopted_target)
    assert adopted_node["stage"] == "committed"


def test_deep_api_routing_and_offline_fallback(tmp_path):
    mock_local = MockThinkingEngine(step_delay_ms=0.0)

    class FailingDeepClient:
        model = "cloud-frontier-model"

        async def stream_diverge_ops(self, **kwargs) -> AsyncIterator[tuple[dict[str, Any], float]]:
            raise RuntimeError("simulated offline network error")
            yield {}, 0.0  # pragma: no cover

    # 场景 A：未配置 deep_stream_client 时，请求 deep_api 自动回退本地 high 档
    client_no_deep = _make_client(
        tmp_path / "no-deep",
        engine=ThinkingEngineBundle(gate_client=mock_local, stream_client=mock_local, deep_stream_client=None),
    )
    cap_res = client_no_deep.get("/api/thinking/capabilities")
    assert cap_res.status_code == 200
    assert cap_res.json()["deep_api_configured"] is False

    base_graph = {"nodes": [{"id": "n1", "kind": "issue", "label": "探索多模态架构", "parent_id": None}], "edges": []}
    res_unconfigured = client_no_deep.post(
        "/api/thinking/diverge",
        json={
            "diary_id": "diary-2026-12-15",
            "target_node_id": "n1",
            "current_graph": base_graph,
            "mode": "broad_explore",
            "engine_tier": "deep_api",
        },
    )
    assert res_unconfigured.status_code == 200
    ev_unconf = _parse_sse(res_unconfigured.text)
    meta_unconf = next(p for n, p in ev_unconf if n == "diverge_meta")
    assert meta_unconf["tier_used"] == "local"
    assert meta_unconf["fallback"] is True
    assert meta_unconf["effort"] == "high"
    assert any(n == "graph_op" for n, _ in ev_unconf)

    # 场景 B：已配置 deep_stream_client 但运行时断网，自动回退本地不报错中断
    client_failing_deep = _make_client(
        tmp_path / "fail-deep",
        engine=ThinkingEngineBundle(
            gate_client=mock_local,
            stream_client=mock_local,
            deep_stream_client=FailingDeepClient(),
        ),
    )
    assert client_failing_deep.get("/api/thinking/capabilities").json()["deep_api_configured"] is True
    res_fallback = client_failing_deep.post(
        "/api/thinking/diverge",
        json={
            "diary_id": "diary-2026-12-15",
            "target_node_id": "n1",
            "current_graph": base_graph,
            "mode": "broad_explore",
            "engine_tier": "deep_api",
        },
    )
    assert res_fallback.status_code == 200
    ev_fb = _parse_sse(res_fallback.text)
    metas = [p for n, p in ev_fb if n == "diverge_meta"]
    assert len(metas) == 2
    assert metas[0]["tier_used"] == "deep_api"
    assert metas[1]["tier_used"] == "local" and metas[1]["fallback"] is True
    assert any(n == "graph_op" for n, _ in ev_fb)


def test_synthesize_excludes_external_references_and_candidates(tmp_path):
    client = _make_client(tmp_path)
    graph = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "选定知识检索方案", "parent_id": None, "origin": "body", "stage": "committed"},
            {"id": "s1", "kind": "source", "label": "BGE-M3 论文", "parent_id": "n1", "origin": "reference", "stage": "committed"},
            {"id": "r1", "kind": "fact", "label": "文献结论：支持 8192 长度", "parent_id": "s1", "origin": "reference", "stage": "committed"},
            {"id": "u1", "kind": "action", "label": "我决定先在本地跑 INT8 小模型", "parent_id": "s1", "origin": "node_input", "stage": "committed"},
            {"id": "c1", "kind": "con", "label": "未采纳的候选顾虑", "parent_id": "n1", "origin": "ai_diverged", "stage": "candidate"},
        ],
        "edges": [],
    }
    res = client.post("/api/thinking/synthesize", json={"graph": graph, "include_reference_footnotes": True})
    assert res.status_code == 200
    data = res.json()
    assert data["included_node_ids"] == ["n1", "u1"]
    assert data["excluded_reference_count"] == 2
    assert data["excluded_candidate_count"] == 1
    assert "选定知识检索方案" in data["markdown"]
    assert "我决定先在本地跑 INT8 小模型" in data["markdown"]
    assert "文献结论：支持 8192 长度" not in data["markdown"]
    assert "未采纳的候选顾虑" not in data["markdown"]
    assert "参考出处（不作为个人亲历事实）：BGE-M3 论文" in data["markdown"]

    # 直接调用纯函数核验不带脚注分支
    no_foot = synthesize_graph_to_markdown(graph, include_reference_footnotes=False)
    assert "参考出处" not in no_foot["markdown"]


def test_diverge_stream_namespaces_colliding_ids_and_blocks_cross_branch_sequential_edges(tmp_path):
    """回归验证：多分支连续发散模型重用 d_1/d_2 或跨分支输出顺序边时，服务端隔离 ID 并拦截非法顺序边。"""

    def rogue_diverge_llm(request: httpx.Request) -> httpx.Response:
        payload = {
            "focus_angle": "全量测试细化",
            "ops": [
                {
                    "op": "upsert_node",
                    "id": "d_1",
                    "kind": "fact",
                    "label": "全量测试覆盖范围",
                    "parent_id": "n_thu",
                    "note": "需覆盖所有功能模块和用户场景。",
                },
                {
                    "op": "upsert_node",
                    "id": "d_2",
                    "kind": "fact",
                    "label": "用户操作手册同步",
                    # 模型误把父节点写成另一分支 n_fri 或串联到 d_1
                    "parent_id": "n_fri",
                    "note": "测试完成后同步手册。",
                },
                {
                    "op": "upsert_node",
                    "id": "d_3",
                    "kind": "fact",
                    "label": "测试用例优先级",
                    "parent_id": "d_1",
                    "note": "优先验证核心流程。",
                },
                # 模型额外输出的跨分支顺序边与同批兄弟串联边，必须被全部拦截
                {
                    "op": "upsert_edge",
                    "id": "e_fri_d1",
                    "from": "n_fri",
                    "to": "d_1",
                    "relation": "封版前置",
                },
                {
                    "op": "upsert_edge",
                    "id": "e_d1_d3",
                    "from": "d_1",
                    "to": "d_3",
                    "relation": "先后顺序",
                },
                # 合法的目标父节点 -> 新子节点关系标签边应被重映射保留
                {
                    "op": "upsert_edge",
                    "id": "e_thu_d1",
                    "from": "n_thu",
                    "to": "d_1",
                    "relation": "测试拆解",
                },
            ],
        }
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': json.dumps(payload, ensure_ascii=False)}}]}, ensure_ascii=False)}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    mock_gate = MockThinkingEngine(step_delay_ms=0.0)
    real_stream = ThinkingStreamClient(transport=httpx.MockTransport(rogue_diverge_llm))
    client = _make_client(
        tmp_path,
        engine=ThinkingEngineBundle(gate_client=mock_gate, stream_client=real_stream),
    )

    # 画布上「周五五点前必须封版」分支下已经存在旧的 d_1 节点
    existing_graph = {
        "nodes": [
            {"id": "n_root", "kind": "issue", "label": "客户端发布收尾计划", "parent_id": None},
            {"id": "n_fri", "kind": "action", "label": "周五五点前必须封版", "parent_id": "n_root"},
            {"id": "n_thu", "kind": "action", "label": "周四安排全量测试", "parent_id": "n_root"},
            {"id": "d_1", "kind": "fact", "label": "封版前冻结非关键改动", "parent_id": "n_fri", "pinned": True, "x": 40, "y": 280},
        ],
        "edges": [
            {"id": "e_root_fri", "from": "n_root", "to": "n_fri", "relation": ""},
            {"id": "e_root_thu", "from": "n_root", "to": "n_thu", "relation": ""},
            {"id": "e_fri_old_d1", "from": "n_fri", "to": "d_1", "relation": ""},
        ],
    }

    res = client.post(
        "/api/thinking/diverge",
        json={
            "diary_id": "diary-2026-12-15",
            "target_node_id": "n_thu",
            "current_graph": existing_graph,
            "mode": "drill_down",
            "auto_commit": True,
            "seq": 1,
        },
    )
    assert res.status_code == 200
    events = _parse_sse(res.text)
    ops = [p["op"] for name, p in events if name == "graph_op"]
    node_ops = [o for o in ops if o["op"] == "upsert_node"]
    edge_ops = [o for o in ops if o["op"] == "upsert_edge"]

    assert len(node_ops) == 3
    new_ids = {o["id"] for o in node_ops}
    assert "d_1" not in new_ids
    assert all(o["parent_id"] == "n_thu" for o in node_ops)
    # 跨分支顺序边 n_fri -> d_1 与同批串联边 d_1 -> d_3 均被拦截，仅保留合法父子边 n_thu -> 新 d_1
    assert len(edge_ops) == 1
    assert edge_ops[0]["from"] == "n_thu"
    assert edge_ops[0]["to"] in new_ids

    ckpt = next(p["checkpoint"] for name, p in events if name == "checkpoint")
    final_graph = ckpt["graph"]
    # 原有 n_fri 下的 d_1 未被覆盖污染，且没有任何从 n_fri 连向新测试子卡的幽灵连线
    old_d1 = next(n for n in final_graph["nodes"] if n["id"] == "d_1")
    assert old_d1["label"] == "封版前冻结非关键改动"
    assert old_d1["parent_id"] == "n_fri"
    for nid in new_ids:
        incoming = [e for e in final_graph["edges"] if e["to"] == nid]
        assert len(incoming) == 1
        assert incoming[0]["from"] == "n_thu"

    # 同时验证 apply_graph_op 在节点更换 parent_id 时清理旧父边，并拒绝冲突的跨分支实线边
    reparented = apply_graph_op(
        final_graph,
        {"op": "upsert_node", "id": "d_1", "kind": "fact", "label": "改挂到周四测试", "parent_id": "n_thu"},
    )
    assert [e["from"] for e in reparented["edges"] if e["to"] == "d_1"] == ["n_thu"]
    rejected = apply_graph_op(
        reparented,
        {"op": "upsert_edge", "id": "e_rogue", "from": "n_fri", "to": "d_1", "relation": "顺序"},
    )
    assert [e["from"] for e in rejected["edges"] if e["to"] == "d_1"] == ["n_thu"]

    # 模型将父子边方向写反（子节点 -> 根节点）时，自动翻转为正向父子边并保留 relation，绝不生成指向根节点的回环
    flipped = apply_graph_op(
        rejected,
        {"op": "upsert_edge", "id": "e_rev_root", "from": "n_thu", "to": "n_root", "relation": "串行递推"},
    )
    assert [e for e in flipped["edges"] if e["to"] == "n_root" and e.get("edge_kind") != "reference_link"] == []
    fwd_edges = [e for e in flipped["edges"] if e["from"] == "n_root" and e["to"] == "n_thu"]
    assert len(fwd_edges) == 1
    assert fwd_edges[0]["relation"] == "串行递推"

    # 非父子关系的孙节点 -> 根节点实线边直接拒绝；但 reference_link 允许指向根节点
    no_loop = apply_graph_op(
        flipped,
        {"op": "upsert_edge", "id": "e_grand_to_root", "from": "d_1", "to": "n_root", "relation": "跨级回指"},
    )
    assert [e for e in no_loop["edges"] if e["to"] == "n_root" and e.get("edge_kind") != "reference_link"] == []
    ref_to_root = apply_graph_op(
        no_loop,
        {
            "op": "upsert_edge",
            "id": "e_ref_root",
            "from": "d_1",
            "to": "n_root",
            "relation": "文献引用",
            "edge_kind": "reference_link",
        },
    )
    assert [e["id"] for e in ref_to_root["edges"] if e["to"] == "n_root" and e.get("edge_kind") == "reference_link"] == [
        "e_ref_root"
    ]


def test_diverge_normalizes_add_node_alias_enforces_token_budget_and_reports_zero_ops(tmp_path):
    """回归验证：外部模型忽略 oneOf schema 输出 add_node / 围栏 JSON 时可正常出卡，确保 max_tokens>=2048，且 0 卡时推送明确错误。"""
    import httpx
    from server.thinking_graph import ThinkingStreamClient

    captured_payloads: list[dict[str, Any]] = []

    def cloud_add_node_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(body)
        content = (
            "```json\n"
            + json.dumps(
                {
                    "focus_angle": "验证反例边界",
                    "ops": [
                        {
                            "op": "add_node",
                            "id": "d_a1",
                            "parent_id": "n_opt",
                            "kind": "con",
                            "label": "弱网断连无本地回退",
                            "note": "高铁弱网环境下纯云端接口将直接中断。",
                        },
                        {
                            "op": "create_node",
                            "id": "d_a2",
                            "parent_id": "n_opt",
                            "kind": "fact",
                            "label": "隐私正文需明确脱敏边界",
                        },
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n```"
        )
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': content}}]}, ensure_ascii=False)}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    stream_client = ThinkingStreamClient(
        base_url="http://127.0.0.1:4000/v1",
        model="auto/deepseek-chat",
        api_key="sk-test",
        transport=httpx.MockTransport(cloud_add_node_handler),
    )
    client = _make_client(
        tmp_path,
        engine=ThinkingEngineBundle(gate_client=MockThinkingEngine(step_delay_ms=0.0), stream_client=stream_client),
    )
    base_graph = {
        "nodes": [
            {"id": "n_root", "kind": "issue", "label": "主力推理模式选型", "parent_id": None},
            {"id": "n_opt", "kind": "option", "label": "纯云端 DeepSeek Chat", "parent_id": "n_root"},
        ],
        "edges": [{"id": "e_root_opt", "from": "n_root", "to": "n_opt", "relation": ""}],
    }
    res = client.post(
        "/api/thinking/diverge",
        json={
            "diary_id": "diary-cloud-diverge",
            "target_node_id": "n_opt",
            "current_graph": base_graph,
            "mode": "challenge",
            "seq": 1,
        },
    )
    assert res.status_code == 200
    events = _parse_sse(res.text)
    ops = [p["op"] for name, p in events if name == "graph_op"]
    assert len(ops) == 2
    assert all(o["op"] == "upsert_node" and o["parent_id"] == "n_opt" for o in ops)
    assert not any(name == "error" for name, _ in events)
    assert captured_payloads[-1]["max_tokens"] >= 2048
    assert "top_k" not in captured_payloads[-1]

    # 2) 当模型返回无效/空 ops 导致 0 张有效卡片时，必须下发明确 error 事件而非静默结束
    def empty_ops_handler(_request: httpx.Request) -> httpx.Response:
        sse = (
            f"data: {json.dumps({'choices': [{'delta': {'content': '{\"focus_angle\":\"空\",\"ops\":[]}'}}]}, ensure_ascii=False)}\n\n"
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})

    empty_client = _make_client(
        tmp_path / "empty",
        engine=ThinkingEngineBundle(
            gate_client=MockThinkingEngine(step_delay_ms=0.0),
            stream_client=ThinkingStreamClient(
                base_url="http://127.0.0.1:4000/v1",
                model="auto/deepseek-chat",
                api_key="sk-test",
                transport=httpx.MockTransport(empty_ops_handler),
            ),
        ),
    )
    res_empty = empty_client.post(
        "/api/thinking/diverge",
        json={
            "diary_id": "diary-cloud-diverge-empty",
            "target_node_id": "n_opt",
            "current_graph": base_graph,
            "mode": "drill_down",
            "seq": 2,
        },
    )
    assert res_empty.status_code == 200
    empty_events = _parse_sse(res_empty.text)
    err_msgs = [p["message"] for name, p in empty_events if name == "error"]
    assert len(err_msgs) == 1 and "未生成有效发散卡片" in err_msgs[0]
    done_ev = next(p for name, p in empty_events if name == "done")
    assert done_ev["ops_count"] == 0


def test_diverge_tailors_prompt_and_mock_cards_by_target_node_kind(tmp_path):
    graph = {
        "nodes": [
            {"id": "iss_1", "kind": "issue", "label": "如何降低双模型端侧延迟", "parent_id": None},
            {"id": "opt_1", "kind": "option", "label": "使用 0.6B 门控拦截低价值停笔", "parent_id": "iss_1"},
            {"id": "con_1", "kind": "con", "label": "阈值过高可能漏掉关键转折句", "parent_id": "opt_1"},
        ],
        "edges": [],
    }
    assert "备选方案" in resolve_diverge_target_hint("issue", "broad_explore")
    assert "规避措施" in resolve_diverge_target_hint("con", "actionize")
    assert "反向挑刺" in resolve_diverge_target_hint("option", "challenge")

    con_msgs = build_node_divergence_messages(
        graph=graph,
        target_node_id="con_1",
        mode="actionize",
    )
    assert "target_kind=con" in con_msgs[1]["content"]
    assert "卡片策略：目标节点为【潜在顾虑】" in con_msgs[1]["content"]

    client = _make_client(tmp_path / "kind_tailored")
    res_con = client.post(
        "/api/thinking/diverge",
        json={
            "diary_id": "diary-kind-tailored",
            "target_node_id": "con_1",
            "current_graph": graph,
            "mode": "actionize",
            "seq": 1,
        },
    )
    assert res_con.status_code == 200
    con_ops = [
        p["op"]
        for name, p in _parse_sse(res_con.text)
        if name == "graph_op" and p["op"]["op"] == "upsert_node"
    ]
    assert len(con_ops) >= 2
    assert any(op["kind"] == "action" and "预案" in op["label"] for op in con_ops)

    res_issue = client.post(
        "/api/thinking/diverge",
        json={
            "diary_id": "diary-kind-tailored",
            "target_node_id": "iss_1",
            "current_graph": graph,
            "mode": "broad_explore",
            "seq": 2,
        },
    )
    assert res_issue.status_code == 200
    issue_ops = [
        p["op"]
        for name, p in _parse_sse(res_issue.text)
        if name == "graph_op" and p["op"]["op"] == "upsert_node"
    ]
    assert sum(1 for op in issue_ops if op["kind"] == "option") >= 2


