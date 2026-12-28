"""针对极端输入场景实测发现问题的回归单测（S2 跨格 ID 冲突覆写、S3 跨格逐字重复句错挂、S2 公式规范化）。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from server.db import Database
from server.thinking_graph import (
    GateDecision,
    NdjsonGraphOpParser,
    ThinkingEngineBundle,
    clean_latex_expression,
    compute_edit_focus_range,
    select_reasoning_profile,
)
from server.thinking_service import ThinkingStreamRequest, iter_thinking_stream_events


class _StubGateClient:
    enabled = True

    async def evaluate_turn(self, **_kwargs: Any) -> GateDecision:
        return GateDecision(
            should_update=True,
            thinking_move="branching",
            complexity=2,
            label_mass=0.95,
            need_rag=False,
            profile=select_reasoning_profile(2, 0.95),
            gate_ms=8.0,
            fallback=False,
            entry_mode="decision",
            topology="tradeoff_decision",
            topology_source="sglang_gate",
        )


class _ScriptedStreamClient:
    model = "Qwen/Qwen3-4B-FP8"
    last_finish_reason = "stop"
    last_cache_hit = True
    last_active_topic = "测试主题"

    def __init__(self, raw_ndjson_lines: list[dict[str, Any]]) -> None:
        self._lines = raw_ndjson_lines
        self.last_op_example_rewritten = False

    async def stream_graph_ops(
        self,
        *,
        raw_text: str,
        current_graph: dict[str, Any],
        **_kwargs: Any,
    ):
        initial_ghosts = {
            str(n["id"])
            for n in (current_graph.get("nodes") or [])
            if n.get("kind") == "ghost_question" and n.get("id")
        }
        # 故意不给 parser 传 hint_start（模拟任何第三方/旧版 stream_client 先落回全文首次匹配），
        # 验证 _StreamTurnState 内的 DisjointNodeCollisionGuard 依然将其精准重锚至新编辑格区间。
        parser = NdjsonGraphOpParser(
            raw_text,
            initial_ghost_ids=initial_ghosts,
        )
        self.last_op_example_rewritten = False
        for obj in self._lines:
            for idx, op in enumerate(parser.feed(json.dumps(obj, ensure_ascii=False) + "\n")):
                self.last_op_example_rewritten = (
                    parser.last_op_rewritten_flags[idx]
                    if idx < len(parser.last_op_rewritten_flags)
                    else False
                )
                yield op, 82.0
        for idx, op in enumerate(parser.flush()):
            self.last_op_example_rewritten = (
                parser.last_op_rewritten_flags[idx]
                if idx < len(parser.last_op_rewritten_flags)
                else False
            )
            yield op, 82.0
        self.last_op_example_rewritten = False


def test_duplicate_sentence_across_cells_anchors_to_edited_cell(tmp_path):
    """场景 S3-3：第 3 格（或中间插入格）输入与第 1 格逐字相同的句子时，新卡 evidence 必须锚定到新编辑格区间。"""

    async def _run() -> None:
        db = Database(tmp_path / "s3_dup.db")
        try:
            dup_quote = "私人笔记绝对不能上传到任何第三方云端服务器"
            cell1 = f"核心议题：本地知识库离线架构。\n硬性前提是用户的{dup_quote}。"
            cell2 = "换句话说，所有个人隐私文档都必须留在本地设备处理。"
            prev_body = f"{cell1}\n\n{cell2}"
            cell3 = f"硬性前提是用户的{dup_quote}。"
            curr_body = f"{prev_body}\n\n{cell3}"

            focus = compute_edit_focus_range(prev_body, curr_body)
            assert focus is not None
            assert curr_body[focus[0] : focus[1]] == cell3

            first_idx = curr_body.find(dup_quote)
            third_idx = curr_body.rfind(dup_quote)
            assert 0 < first_idx < third_idx

            initial_graph = {
                "nodes": [
                    {
                        "id": "n1",
                        "kind": "issue",
                        "label": "本地知识库离线架构",
                        "parent_id": None,
                        "evidence": {"start": 5, "end": 14, "quote": "本地知识库离线架构"},
                    },
                    {
                        "id": "n4",
                        "kind": "con",
                        "label": "数据泄露风险高",
                        "parent_id": "n1",
                        "evidence": {
                            "start": first_idx,
                            "end": first_idx + len(dup_quote),
                            "quote": dup_quote,
                        },
                    },
                ],
                "edges": [{"id": "e_n1_n4", "from": "n1", "to": "n4", "relation": ""}],
            }

            stream_client = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n7",
                        "kind": "pro",
                        "tag": "安全优势",
                        "icon": "🔒",
                        "label": "零云端风险",
                        "parent_id": "n1",
                        "quote": dup_quote,
                    },
                    {"op": "upsert_edge", "id": "e_n1_n7", "from": "n1", "to": "n7", "relation": ""},
                ]
            )
            bundle = ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=stream_client)  # type: ignore[arg-type]
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-12-04",
                    "seq": 3,
                    "body": curr_body,
                    "prev_body": prev_body,
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )

            emitted_ops: list[dict[str, Any]] = []
            async for ev in iter_thinking_stream_events(db, bundle, req):
                if ev.event == "graph_op":
                    emitted_ops.append(ev.data["op"])

            n7_op = next(op for op in emitted_ops if op.get("op") == "upsert_node" and op.get("id") == "n7")
            assert n7_op["evidence"]["start"] == third_idx
            assert n7_op["evidence"]["end"] == third_idx + len(dup_quote)
            assert curr_body[n7_op["evidence"]["start"] : n7_op["evidence"]["end"]] == dup_quote
        finally:
            db.close()

    asyncio.run(_run())


def test_disjoint_new_topic_id_collision_preserves_intact_first_cell_card(tmp_path):
    """场景 S2-C：第 1 格散步随笔已建 n1(fact)，第 2 格输入无关技术故障时模型误复用 id='n1'，必须自动重编号保护原 n1，同时正常续写/原位改写仍复用原 id。"""

    async def _run() -> None:
        db = Database(tmp_path / "s2_collision.db")
        try:
            cell1 = "今天傍晚沿着河边散步了四十分钟，感觉紧绷了一整周的神经终于彻底松弛下来。"
            quote1 = "今天傍晚沿着河边散步了四十分钟，感觉紧绷了一整周的神经终于彻底松弛下来"
            cell2 = "另外记录一个线上数据库事故：订单库分片扩容后跨分片事务尾延迟暴涨了三倍，必须在异步补偿与两阶段提交之间做取舍。"
            quote2 = "订单库分片扩容后跨分片事务尾延迟暴涨了三倍，必须在异步补偿与两阶段提交之间做取舍"
            curr_body = f"{cell1}\n\n{cell2}"
            q2_start = curr_body.index(quote2)

            initial_graph = {
                "nodes": [
                    {
                        "id": "n1",
                        "kind": "fact",
                        "tag": "当下状态",
                        "icon": "🌿",
                        "label": "傍晚散步与神经松弛",
                        "parent_id": None,
                        "evidence": {"start": 0, "end": len(quote1), "quote": quote1},
                    }
                ],
                "edges": [],
            }

            stream_client = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n1",
                        "kind": "issue",
                        "tag": "系统选型",
                        "icon": "⚙️",
                        "label": "数据库一致性方案抉择",
                        "parent_id": None,
                        "quote": quote2,
                    },
                    {
                        "op": "upsert_node",
                        "id": "n2",
                        "kind": "option",
                        "tag": "候选方案",
                        "icon": "⚡",
                        "label": "两阶段提交",
                        "parent_id": "n1",
                        "quote": "两阶段提交",
                    },
                    {"op": "upsert_edge", "id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""},
                ]
            )
            bundle = ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=stream_client)  # type: ignore[arg-type]
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-12-03",
                    "seq": 2,
                    "body": curr_body,
                    "prev_body": cell1,
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )

            final_ckpt: dict[str, Any] | None = None
            async for ev in iter_thinking_stream_events(db, bundle, req):
                if ev.event == "checkpoint":
                    final_ckpt = ev.data["checkpoint"]

            assert final_ckpt is not None
            nodes = final_ckpt["graph"]["nodes"]
            edges = final_ckpt["graph"]["edges"]
            nodes_by_id = {n["id"]: n for n in nodes}

            # 第 1 格原有的散步 fact 卡 n1 必须完好保留，绝不被覆盖
            assert "n1" in nodes_by_id
            assert nodes_by_id["n1"]["kind"] == "fact"
            assert nodes_by_id["n1"]["label"] == "傍晚散步与神经松弛"
            assert nodes_by_id["n1"]["evidence"]["start"] == 0

            # 第 2 格冲突的 issue 卡应被透明重编号为全新根节点，且其子节点 n2 的 parent_id 与连线同步指向新根 ID
            new_issue = next(n for n in nodes if n["label"] == "数据库一致性方案抉择")
            assert new_issue["id"] != "n1"
            assert new_issue["parent_id"] is None
            assert new_issue["evidence"]["start"] == q2_start
            assert nodes_by_id["n2"]["parent_id"] == new_issue["id"]
            assert any(e["from"] == new_issue["id"] and e["to"] == "n2" for e in edges)

            # 对照验证：当第 1 格自身原句被用户改写（旧 quote 已不在正文中）时，复用 id='n1' 应正常原位覆盖，绝不重编号
            replaced_cell1 = "今天傍晚改在室内做了三十分钟拉伸训练，状态恢复得很快。"
            replaced_quote = "今天傍晚改在室内做了三十分钟拉伸训练，状态恢复得很快"
            replace_client = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n1",
                        "kind": "fact",
                        "tag": "当下状态",
                        "icon": "🌿",
                        "label": "室内拉伸恢复状态",
                        "parent_id": None,
                        "quote": replaced_quote,
                    }
                ]
            )
            replace_bundle = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=replace_client,
            )
            replace_req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-12-03b",
                    "seq": 2,
                    "body": replaced_cell1,
                    "prev_body": cell1,
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )
            replace_ckpt: dict[str, Any] | None = None
            async for ev in iter_thinking_stream_events(db, replace_bundle, replace_req):
                if ev.event == "checkpoint":
                    replace_ckpt = ev.data["checkpoint"]
            assert replace_ckpt is not None
            assert len(replace_ckpt["graph"]["nodes"]) == 1
            assert replace_ckpt["graph"]["nodes"][0]["id"] == "n1"
            assert replace_ckpt["graph"]["nodes"][0]["label"] == "室内拉伸恢复状态"
        finally:
            db.close()

    asyncio.run(_run())


def test_clean_latex_expression_normalizes_ascii_sqrt_and_operators():
    """场景 S2-B：4B 模型直出的 ASCII sqrt(...) 与 softmax(...) 应规范化为标准 LaTeX 宏，跳过 \\text{} 且避免截断半截宏。"""
    from server.thinking_graph import DisjointNodeCollisionGuard, _locate_quote_slice

    raw_ascii = "Attention(Q,K,V)=softmax( QK^T / sqrt(d_k) )V"
    cleaned = clean_latex_expression(raw_ascii)
    assert r"\sqrt{d_k}" in cleaned
    assert r"\operatorname{softmax}(" in cleaned
    # 已规范化的 LaTeX 与 \text{} 文本块绝不误改
    already_tex = r"\operatorname{softmax}\left(\frac{QK^T}{\sqrt{d_k}}\right)V"
    assert clean_latex_expression(already_tex) == already_tex
    assert clean_latex_expression(r"y = \text{softmax(x) and sqrt(z)}") == r"y = \text{softmax(x) and sqrt(z)}"
    # 截断边界不会留下半截反斜杠宏（如 \operatorn）
    clipped = clean_latex_expression("a + softmax(x)", max_len=12)
    assert not clipped.endswith("\\operatorn")

    # 重叠子串在 prefer_range 下也能精准步进命中
    assert _locate_quote_slice("ababab", "abab", prefer_range=(2, 6)) == {
        "start": 2,
        "end": 6,
        "quote": "abab",
    }

    # 同一轮三段式连续碰撞同一 id='n1' 且原 n1 带有既定子卡 n_orig_child 时，不误挪旧子卡、不互相覆盖
    text3 = "第一格散步放松神经。\n\n第二格数据库延迟暴涨。\n\n第三格编译构建内存溢出。"
    g = {
        "nodes": [
            {
                "id": "n1",
                "kind": "issue",
                "label": "散步放松",
                "parent_id": None,
                "evidence": {"start": 0, "end": 9, "quote": "第一格散步放松神经"},
            },
            {
                "id": "n_orig_child",
                "kind": "fact",
                "label": "原树子卡",
                "parent_id": "n1",
                "evidence": {"start": 0, "end": 9, "quote": "第一格散步放松神经"},
            },
        ],
        "edges": [{"id": "e_n1_n_orig_child", "from": "n1", "to": "n_orig_child", "relation": ""}],
    }
    guard = DisjointNodeCollisionGuard(text3)
    from server.thinking_graph import apply_graph_op

    op_p2 = guard.process(
        {
            "op": "upsert_node",
            "id": "n1",
            "kind": "issue",
            "label": "数据库延迟",
            "parent_id": None,
            "evidence": {"start": 12, "end": 22, "quote": "第二格数据库延迟暴涨"},
        },
        g,
    )
    assert op_p2 is not None and op_p2["id"] == "n1_t1"
    g = apply_graph_op(g, op_p2)

    op_p3 = guard.process(
        {
            "op": "upsert_node",
            "id": "n1",
            "kind": "issue",
            "label": "构建内存溢出",
            "parent_id": None,
            "evidence": {"start": 25, "end": 36, "quote": "第三格编译构建内存溢出"},
        },
        g,
    )
    assert op_p3 is not None and op_p3["id"] == "n1_t2"
    g = apply_graph_op(g, op_p3)

    # 更新原树已存在的子卡及原树边时，parent_id 与 edge.from 仍保留为原 'n1'
    op_orig_child = guard.process(
        {
            "op": "upsert_node",
            "id": "n_orig_child",
            "kind": "fact",
            "label": "原树子卡更新",
            "parent_id": "n1",
            "evidence": {"start": 0, "end": 9, "quote": "第一格散步放松神经"},
        },
        g,
    )
    assert op_orig_child is not None and op_orig_child["parent_id"] == "n1"
    op_orig_edge = guard.process(
        {"op": "upsert_edge", "id": "e_n1_n_orig_child", "from": "n1", "to": "n_orig_child", "relation": ""},
        g,
    )
    assert op_orig_edge is not None and op_orig_edge["from"] == "n1"


def test_comma_intro_phrase_before_incomplete_trailing_clause_is_blocked(tmp_path):
    """BUG-4048cb-R1-1: 逗号前置短语后接悬空半句必须拦截，且流式 upsert_node 发射前须过滤残片 quote。"""
    from server.thinking_graph import (
        is_incomplete_clause_text,
        is_incomplete_stream_node_evidence,
        is_incomplete_trailing_clause,
    )

    base = "我们打算把本地缓存和服务端状态做双向同步，包括如何借助增量版本向量来避免离线冲突。"
    half = base + "此外在弱网环境下，包括如何借助"
    full = half + "本地持久化队列保证断网操作不丢失。"

    # 1) 逗号前置短语 + 悬空半句必须拦截；补全后放行；含已闭合完整首句时不阻断首句
    assert is_incomplete_trailing_clause(base, half) is True
    assert is_incomplete_trailing_clause(base, base + "在弱网环境下，包括如何借助") is True
    assert is_incomplete_trailing_clause(base, base + "如果遇到高并发写入冲突，我们需要借助") is True
    assert is_incomplete_trailing_clause(base, base + "针对这个同步问题，如何借助") is True
    assert is_incomplete_trailing_clause(base, full) is False
    assert is_incomplete_trailing_clause("", half) is False

    # 正常完结词「落地」等不得被 _OPEN_TRAIL_SINGLE_CHARS 误杀
    long_valid = "基本设计书 如何转换为概要设计书以及到最后的落地"
    assert is_incomplete_clause_text(long_valid) is False
    assert is_incomplete_stream_node_evidence(long_valid + "。", {"start": 0, "end": len(long_valid), "quote": long_valid}) is False

    async def _run() -> None:
        db = Database(tmp_path / "r1_half_clause.db")
        try:
            # 2) 停顿期仅追加「此外在弱网环境下，包括如何借助」：门控直接拦截为 skipped=True，不触发主模型
            n1_quote = "我们打算把本地缓存和服务端状态做双向同步"
            n2_quote = "包括如何借助增量版本向量来避免离线冲突"
            initial_graph = {
                "nodes": [
                    {
                        "id": "n1",
                        "kind": "issue",
                        "tag": "同步计划",
                        "label": "本地缓存与服务端状态同步",
                        "parent_id": None,
                        "evidence": {"start": 0, "end": len(n1_quote), "quote": n1_quote},
                    },
                    {
                        "id": "n2",
                        "kind": "action",
                        "tag": "同步方案",
                        "label": "利用增量版本向量避免冲突",
                        "parent_id": "n1",
                        "evidence": {
                            "start": base.index(n2_quote),
                            "end": base.index(n2_quote) + len(n2_quote),
                            "quote": n2_quote,
                        },
                    },
                ],
                "edges": [{"id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""}],
            }

            class _FailIfCalledStreamClient(_ScriptedStreamClient):
                async def stream_graph_ops(self, **_kwargs: Any):
                    raise AssertionError("悬空半句轮次不应调用主模型")
                    yield  # pragma: no cover

            bundle_skip = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=_FailIfCalledStreamClient([]),  # type: ignore[arg-type]
            )
            req_skip = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r1-half",
                    "seq": 2,
                    "body": half,
                    "prev_body": base,
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )
            evs_skip = [ev async for ev in iter_thinking_stream_events(db, bundle_skip, req_skip)]
            assert evs_skip[0].event == "gate"
            assert evs_skip[0].data["should_update"] is False
            assert not any(ev.event == "graph_op" for ev in evs_skip)
            assert evs_skip[-1].event == "done"
            assert evs_skip[-1].data["skipped"] is True

            # 3) 若首句与悬空半句在同一轮提交（放行处理首句），流式发射前仍须拦截残片卡及其连线
            stream_client_mixed = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n1",
                        "kind": "issue",
                        "tag": "同步计划",
                        "label": "本地缓存与服务端状态同步",
                        "parent_id": None,
                        "quote": n1_quote,
                    },
                    {
                        "op": "upsert_node",
                        "id": "n2",
                        "kind": "action",
                        "tag": "同步方案",
                        "label": "利用增量版本向量避免冲突",
                        "parent_id": "n1",
                        "quote": n2_quote,
                    },
                    {"op": "upsert_edge", "id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""},
                    {
                        "op": "upsert_node",
                        "id": "n3",
                        "kind": "action",
                        "tag": "弱网方案",
                        "label": "弱网环境下的同步策略",
                        "parent_id": "n1",
                        "quote": "包括如何借助",
                    },
                    {"op": "upsert_edge", "id": "e_n1_n3", "from": "n1", "to": "n3", "relation": ""},
                    {
                        "op": "upsert_node",
                        "id": "n4",
                        "kind": "action",
                        "tag": "弱网方案",
                        "label": "弱网环境下的引导残片",
                        "parent_id": "n1",
                        "quote": "此外在弱网环境下，包括如何借助",
                    },
                    {"op": "upsert_edge", "id": "e_n1_n4", "from": "n1", "to": "n4", "relation": ""},
                    {
                        "op": "upsert_node",
                        "id": "n5",
                        "kind": "fact",
                        "tag": "弱网前提",
                        "label": "仅引导短语卡片",
                        "parent_id": "n1",
                        "quote": "此外在弱网环境下",
                    },
                    {"op": "upsert_edge", "id": "e_n1_n5", "from": "n1", "to": "n5", "relation": ""},
                ]
            )
            bundle_mixed = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=stream_client_mixed,  # type: ignore[arg-type]
            )
            req_mixed = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r1-mixed",
                    "seq": 1,
                    "body": half,
                    "prev_body": "",
                    "auto_checkpoint": True,
                }
            )
            evs_mixed = [ev async for ev in iter_thinking_stream_events(db, bundle_mixed, req_mixed)]
            emitted_ops = [ev.data["op"] for ev in evs_mixed if ev.event == "graph_op"]
            emitted_node_ids = [op["id"] for op in emitted_ops if op.get("op") == "upsert_node"]
            emitted_edge_targets = [op["to"] for op in emitted_ops if op.get("op") == "upsert_edge"]
            assert emitted_node_ids == ["n1", "n2"]
            assert emitted_edge_targets == ["n2"]

            # 3b) 若模型仅产出残片卡并全部被过滤，done 必须标记 skipped=True（不推进前端 syncedBody）
            stream_client_only_frag = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n3",
                        "kind": "action",
                        "tag": "弱网方案",
                        "label": "弱网环境下的同步策略",
                        "parent_id": "n1",
                        "quote": "包括如何借助",
                    },
                    {"op": "upsert_edge", "id": "e_n1_n3", "from": "n1", "to": "n3", "relation": ""},
                ]
            )
            bundle_only_frag = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=stream_client_only_frag,  # type: ignore[arg-type]
            )
            req_only_frag = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r1-only-frag",
                    "seq": 1,
                    "body": half,
                    "prev_body": "",
                    "auto_checkpoint": True,
                }
            )
            evs_only_frag = [ev async for ev in iter_thinking_stream_events(db, bundle_only_frag, req_only_frag)]
            assert not any(ev.event == "graph_op" for ev in evs_only_frag)
            assert not any(ev.event == "checkpoint" for ev in evs_only_frag)
            assert evs_only_frag[-1].event == "done"
            assert evs_only_frag[-1].data["skipped"] is True

            # 4) 补全整句后一次性稳定落卡 n3
            stream_client_full = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n3",
                        "kind": "fact",
                        "tag": "断网保障",
                        "label": "本地持久化队列防数据丢失",
                        "parent_id": "n1",
                        "quote": "包括如何借助本地持久化队列保证断网操作不丢失",
                    },
                    {"op": "upsert_edge", "id": "e_n1_n3", "from": "n1", "to": "n3", "relation": ""},
                ]
            )
            bundle_full = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=stream_client_full,  # type: ignore[arg-type]
            )
            req_full = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r1-half",
                    "seq": 3,
                    "body": full,
                    "prev_body": base,
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )
            evs_full = [ev async for ev in iter_thinking_stream_events(db, bundle_full, req_full)]
            full_ops = [ev.data["op"] for ev in evs_full if ev.event == "graph_op"]
            assert [op["id"] for op in full_ops if op.get("op") == "upsert_node"] == ["n3"]
            assert full_ops[0]["tag"] == "断网保障"
            assert full_ops[0]["kind"] == "fact"
        finally:
            db.close()

    asyncio.run(_run())


def test_r3_1_mixed_dollar_and_missing_backslash_latex_cleaning():
    """BUG-4048cb-R3-1：多段 $...$ 与中文混排及缺失反斜杠命令应清洗为不含 $ 与中文夹杂的纯 LaTeX。"""
    raw = (
        "$L <= sqrt(2 M_{kv}/(d_h cdot n_{layers}))$ 且 "
        "$alpha = 1/\\sqrt{d_k}$ 时，"
        "$M_{total} = (2 b s h l)/(1024^3) + \\sqrt{d_k cdot epsilon} leq 48 text{ GB}$"
    )
    cleaned = clean_latex_expression(raw)
    assert "$" not in cleaned
    assert not any("\u4e00" <= ch <= "\u9fff" for ch in cleaned)
    assert r"\le" in cleaned
    assert r"\leq" in cleaned
    assert r"\sqrt{2 M_{kv}/(d_h \cdot n_{layers})}" in cleaned
    assert r"\alpha = 1/\sqrt{d_k}" in cleaned
    assert r"\sqrt{d_k \cdot \epsilon}" in cleaned
    assert r"\text{ GB}" in cleaned
    assert r"\quad" in cleaned

    # 单段公式被中文句子包裹时应仅提取纯公式
    wrapped = "当平均响应时间满足 $W = \\frac{1}{\\mu - \\lambda}$ 时。"
    assert clean_latex_expression(wrapped) == r"W = \frac{1}{\mu - \lambda}"

    # JSON 单反斜杠被解析为控制字符（\x0c, \t, \r, \x08, \n）时也应恢复
    ctrl_corrupted = "W = \x0crac{1}{\\mu - \\lambda}, M \x08eta = \rho \times 48 \text{ GB}, a \neq b"
    recovered = clean_latex_expression(ctrl_corrupted)
    assert r"\frac{1}" in recovered
    assert r"\beta" in recovered
    assert r"\rho" in recovered
    assert r"\times" in recovered
    assert r"\text{ GB}" in recovered
    assert r"\neq" in recovered
    assert "\x0c" not in recovered and "\x08" not in recovered and "\t" not in recovered and "\r" not in recovered


def test_r3_1_json_single_backslash_and_formula_recovery_prevent_empty_fact_shell():
    """BUG-4048cb-R3-1 & R3-2：非法 JSON 单反斜杠可容错解析，缺 latex/evidence 的 formula 节点能从正文认领对应公式，不退化为空壳 fact。"""
    from server.thinking_graph import parse_and_validate_graph_op

    # 1) 非法 JSON 转义 \sqrt / \lambda / \mu / \cdot
    raw_bad_json = (
        '{"op":"upsert_node","id":"f_bad","kind":"formula","tag":"响应公式","icon":"∑",'
        '"label":"响应时间公式","parent_id":null,"quote":"平均响应时间满足",'
        '"latex":"W = \\frac{1}{\\mu - \\lambda} + \\sqrt{d_k}"}'
    ).replace("\\\\", "\\")
    parsed_bad = parse_and_validate_graph_op(
        raw_bad_json,
        "平均响应时间满足 $W = \\frac{1}{\\mu - \\lambda} + \\sqrt{d_k}$。",
        existing_ghost_ids=set(),
    )
    assert parsed_bad is not None
    assert parsed_bad["kind"] == "formula"
    assert r"\frac{1}{\mu - \lambda}" in parsed_bad["latex"]
    assert r"\sqrt{d_k}" in parsed_bad["latex"]

    # 2) R3-2 真实正文：n5（「响应时间公式」）与 n6（「稳态条件」）均缺 latex 与 quote，按标签认领不同公式且绝不重复抢占
    body_r3_2 = (
        "早上买了一杯冰美式，窗外刚下过一场小雨，路面还有些湿漉漉的，整个人慢慢缓过来了。\n\n"
        "关于边缘计算网关缓存淘汰策略选型：若业务请求呈长尾 Zipf 分布，建议采用 W-TinyLFU 替代传统 LRU，"
        "既能防止一次性突发扫描污染热数据缓存池，又可将元数据内存开销控制在每条 16 字节以内。\n\n"
        "当吞吐率提到排队论时，平均响应时间满足 $W = \\frac{1}{\\mu - \\lambda} + \\sqrt{\\frac{\\sigma^2 + \\Delta}{2}}$，"
        "且系统稳态必须保证 $\\rho = \\frac{\\lambda}{\\mu} < 1$。"
    )
    claimed: set[tuple[int, int]] = set()
    n5 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n5",
                "kind": "formula",
                "tag": "排队公式",
                "icon": "∑",
                "label": "响应时间公式",
                "parent_id": None,
                "quote": None,
                "latex": "",
            },
            ensure_ascii=False,
        ),
        body_r3_2,
        existing_ghost_ids=set(),
        claimed_formula_spans=claimed,
    )
    n6 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n6",
                "kind": "formula",
                "tag": "稳态约束",
                "icon": "∑",
                "label": "稳态条件",
                "parent_id": None,
                "quote": None,
                "latex": "",
            },
            ensure_ascii=False,
        ),
        body_r3_2,
        existing_ghost_ids=set(),
        claimed_formula_spans=claimed,
    )
    assert n5 is not None and n5["kind"] == "formula"
    assert n5["latex"] == r"W = \frac{1}{\mu - \lambda} + \sqrt{\frac{\sigma^2 + \Delta}{2}}"
    assert body_r3_2[n5["evidence"]["start"] : n5["evidence"]["end"]] == n5["evidence"]["quote"]
    assert "响应时间" in n5["evidence"]["quote"]

    assert n6 is not None and n6["kind"] == "formula"
    assert n6["latex"] == r"\rho = \frac{\lambda}{\mu} < 1"
    assert body_r3_2[n6["evidence"]["start"] : n6["evidence"]["end"]] == n6["evidence"]["quote"]
    assert "稳态" in n6["evidence"]["quote"]

    # 3) R3-1 同格 n7（「显存占用公式」）缺 latex 与 quote 时可认领未占用的显存公式
    body_r3_1 = (
        "推导 KV Cache 显存上界与注意力缩放因子：\n"
        "当序列长度满足 $L \\le \\sqrt{\\frac{2 M_{kv}}{d_h \\cdot n_{layers}}}$ 且 "
        "$\\alpha = \\frac{1}{\\sqrt{d_k}}$ 时，显存占用满足 $M_{total} \\le 48\\text{ GB}$。"
    )
    n7 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n7",
                "kind": "formula",
                "tag": "显存约束",
                "icon": "∑",
                "label": "显存占用公式",
                "parent_id": "n5",
                "quote": None,
                "latex": "",
            },
            ensure_ascii=False,
        ),
        body_r3_1,
        existing_ghost_ids=set(),
        claimed_formula_spans=set(),
    )
    assert n7 is not None and n7["kind"] == "formula"
    assert r"M_{total} \le 48\text{ GB}" in n7["latex"] or r"M_{kv}" in n7["latex"]
    assert "evidence" in n7


def test_r3_2_mixed_paste_keeps_daily_note_and_recovers_formulas(tmp_path):
    """BUG-4048cb-R3-2：单格混合粘贴『日常随笔 + 架构选型 + 公式』时应同时保留柔和日常随笔 fact 根与完整 formula 卡。"""

    async def _run() -> None:
        db = Database(tmp_path / "r3_2_mixed.db")
        try:
            body = (
                "早上买了一杯冰美式，窗外刚下过一场小雨，路面还有些湿漉漉的，整个人慢慢缓过来了。\n\n"
                "关于边缘计算网关缓存淘汰策略选型：若业务请求呈长尾 Zipf 分布，建议采用 W-TinyLFU 替代传统 LRU，"
                "既能防止一次性突发扫描污染热数据缓存池，又可将元数据内存开销控制在每条 16 字节以内。\n\n"
                "当吞吐率提到排队论时，平均响应时间满足 $W = \\frac{1}{\\mu - \\lambda} + \\sqrt{\\frac{\\sigma^2 + \\Delta}{2}}$，"
                "且系统稳态必须保证 $\\rho = \\frac{\\lambda}{\\mu} < 1$。"
            )
            stream_client = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n1",
                        "kind": "issue",
                        "tag": "架构选型",
                        "icon": "🧭",
                        "label": "边缘网关缓存淘汰策略选型",
                        "parent_id": None,
                        "quote": "关于边缘计算网关缓存淘汰策略选型",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n2",
                        "kind": "option",
                        "tag": "候选方案",
                        "icon": "⚡",
                        "label": "采用 W-TinyLFU 替代传统 LRU",
                        "parent_id": "n1",
                        "quote": "采用 W-TinyLFU 替代传统 LRU",
                    },
                    {"op": "upsert_edge", "id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""},
                    {
                        "op": "upsert_node",
                        "id": "n5",
                        "kind": "formula",
                        "tag": "数学约束",
                        "icon": "∑",
                        "label": "响应时间公式",
                        "parent_id": None,
                        "quote": None,
                        "latex": "",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n6",
                        "kind": "formula",
                        "tag": "系统约束",
                        "icon": "∑",
                        "label": "稳态条件",
                        "parent_id": None,
                        "quote": None,
                        "latex": "",
                    },
                ]
            )
            bundle = ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=stream_client)  # type: ignore[arg-type]
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-10-04",
                    "seq": 1,
                    "body": body,
                    "prev_body": "",
                    "auto_checkpoint": True,
                }
            )
            final_ckpt: dict[str, Any] | None = None
            async for ev in iter_thinking_stream_events(db, bundle, req):
                if ev.event == "checkpoint":
                    final_ckpt = ev.data["checkpoint"]

            assert final_ckpt is not None
            nodes = final_ckpt["graph"]["nodes"]
            by_id = {n["id"]: n for n in nodes}

            # 1) 两个公式节点均应完整恢复为 formula + latex + evidence，而非空壳 fact
            assert by_id["n5"]["kind"] == "formula"
            assert by_id["n5"]["latex"] == r"W = \frac{1}{\mu - \lambda} + \sqrt{\frac{\sigma^2 + \Delta}{2}}"
            assert by_id["n6"]["kind"] == "formula"
            assert by_id["n6"]["latex"] == r"\rho = \frac{\lambda}{\mu} < 1"

            # 2) 首段日常随笔应以柔和独立 fact 节点保留，且不触发 ai_review 或 ghost_question
            daily_nodes = [
                n
                for n in nodes
                if n.get("kind") == "fact"
                and n.get("parent_id") is None
                and isinstance(n.get("evidence"), dict)
                and "冰美式" in n["evidence"].get("quote", "")
            ]
            assert len(daily_nodes) == 1
            daily = daily_nodes[0]
            assert body[daily["evidence"]["start"] : daily["evidence"]["end"]] == daily["evidence"]["quote"]
            assert not daily.get("ai_review")
            assert not any(n.get("kind") == "ghost_question" for n in nodes)
        finally:
            db.close()

    asyncio.run(_run())


def test_r4_1_action_breakdown_micro_example_delexicalized_and_hallucination_blocked(tmp_path):
    """BUG-4048cb-R4-1：清除 action_breakdown 微范例具体诱导词、收紧常规 Schema 非空 quote，并在运行期拦截示例复读与整组无依据幻觉。"""
    from server.thinking_graph import (
        TOPOLOGY_POLICIES,
        build_prefix_aligned_messages,
        build_thinking_ops_json_schema,
        parse_and_validate_graph_op,
    )

    # 1) 微范例保留标题标识但不得包含具体易抄袭业务文本
    micro = TOPOLOGY_POLICIES["action_breakdown"].micro_example
    assert "【本轮 3 层拓扑微范例 · action_breakdown】" in micro
    for leaked_phrase in (
        "推进新模块重构",
        "今日状态不错",
        "上午跑通加载与缓存",
        "下午补齐超时重试",
        "晚上整理基准表评审",
        "新指标接入 CI 回归",
    ):
        assert leaked_phrase not in micro

    # 2) 常规 Schema 强制 quote 为非空字符串；删减对账 Schema 维持可空
    normal_schema = build_thinking_ops_json_schema(allow_remove=False)
    for branch in normal_schema["properties"]["ops"]["items"]["oneOf"]:
        props = branch.get("properties", {})
        if "quote" in props:
            assert props["quote"] == {"type": "string", "minLength": 1}
    reconcile_schema = build_thinking_ops_json_schema(allow_remove=True)
    for branch in reconcile_schema["properties"]["ops"]["items"]["oneOf"]:
        props = branch.get("properties", {})
        if "quote" in props:
            assert props["quote"] == {"type": ["string", "null"]}

    msgs = build_prefix_aligned_messages(
        [],
        current_body="今天计划整理模块清单。",
        current_graph={"nodes": [], "edges": []},
        topology="action_breakdown",
    )
    assert "严禁照抄" in msgs[-1]["content"]

    cell1 = "🚀👨‍💻🛠️✨👨‍👩‍👧‍👦 第一格包含代理对与ZWJ复合表情。"
    cell2 = ""
    cell3 = "   "
    cell4 = "[P0] 优先核验括号前缀是否完整保留。[0, 1] 半开区间必须零偏移对齐。[2027] 年度演进规划同步落库。"
    r4_1_body = f"{cell1}\n\n{cell2}\n\n{cell3}\n\n{cell4}"

    # 3) parse_and_validate_graph_op 直接拦截无依据的微范例复读节点
    assert (
        parse_and_validate_graph_op(
            json.dumps(
                {
                    "op": "upsert_node",
                    "id": "n1",
                    "kind": "issue",
                    "tag": "模块重构",
                    "icon": "🔧",
                    "label": "推进新模块重构",
                    "parent_id": None,
                    "quote": None,
                },
                ensure_ascii=False,
            ),
            r4_1_body,
            existing_ghost_ids=set(),
        )
        is None
    )

    class _ActionGateClient(_StubGateClient):
        async def evaluate_turn(self, **_kwargs: Any) -> GateDecision:
            return GateDecision(
                should_update=True,
                thinking_move="framing",
                complexity=3,
                label_mass=0.92,
                need_rag=False,
                profile=select_reasoning_profile(3, 0.92),
                gate_ms=6.0,
                fallback=False,
                entry_mode="daily_plan",
                topology="action_breakdown",
                topology_source="sglang_gate",
            )

    async def _run() -> None:
        db = Database(tmp_path / "r4_1.db")
        try:
            # A) 整图 8 张复读微范例节点（全部 quote=null）→ 全部拦截，不发 graph_op、不落 checkpoint、done.skipped=True
            halluc_ops = [
                {"op": "upsert_node", "id": "n1", "kind": "issue", "tag": "模块重构", "icon": "🔧", "label": "推进新模块重构", "parent_id": None, "quote": None},
                {"op": "upsert_node", "id": "n2", "kind": "fact", "tag": "状态评估", "icon": "🌿", "label": "今日状态不错", "parent_id": "n1", "quote": None},
                {"op": "upsert_node", "id": "n3", "kind": "issue", "tag": "任务阶段", "icon": "📋", "label": "今日任务", "parent_id": "n1", "quote": None},
                {"op": "upsert_node", "id": "n4", "kind": "action", "tag": "任务拆解", "icon": "⏳", "label": "上午跑通加载与缓存", "parent_id": "n3", "quote": None},
                {"op": "upsert_node", "id": "n5", "kind": "action", "tag": "任务拆解", "icon": "⏳", "label": "下午补齐超时重试", "parent_id": "n3", "quote": None},
                {"op": "upsert_node", "id": "n6", "kind": "action", "tag": "任务拆解", "icon": "⏳", "label": "晚上整理基准表评审", "parent_id": "n3", "quote": None},
                {"op": "upsert_node", "id": "n7", "kind": "issue", "tag": "任务阶段", "icon": "📅", "label": "明日任务", "parent_id": "n1", "quote": None},
                {"op": "upsert_node", "id": "n8", "kind": "action", "tag": "任务拆解", "icon": "🔁", "label": "新指标接入 CI 回归", "parent_id": "n7", "quote": None},
                {"op": "upsert_edge", "id": "e1", "from": "n1", "to": "n2", "relation": ""},
                {"op": "upsert_edge", "id": "e2", "from": "n1", "to": "n3", "relation": ""},
                {"op": "upsert_edge", "id": "e3", "from": "n3", "to": "n4", "relation": ""},
            ]
            bundle_a = ThinkingEngineBundle(
                gate_client=_ActionGateClient(),  # type: ignore[arg-type]
                stream_client=_ScriptedStreamClient(halluc_ops),  # type: ignore[arg-type]
            )
            req_a = ThinkingStreamRequest.model_validate(
                {"diary_id": "d-r4-1a", "seq": 1, "body": r4_1_body, "prev_body": "", "auto_checkpoint": True}
            )
            evs_a = [ev async for ev in iter_thinking_stream_events(db, bundle_a, req_a)]
            assert not any(ev.event == "graph_op" for ev in evs_a)
            assert not any(ev.event == "checkpoint" for ev in evs_a)
            assert evs_a[-1].event == "done"
            assert evs_a[-1].data["skipped"] is True
            assert evs_a[-1].data["ops_count"] == 0

            # B) 非范例词的整组无依据幻觉卡（>=2 张新正文卡均无原文依据）→ 整组拦截，不落盘
            novel_halluc = [
                {"op": "upsert_node", "id": "x1", "kind": "issue", "tag": "航天任务", "icon": "🛰️", "label": "星际殖民舱温控校准", "parent_id": None, "quote": None},
                {"op": "upsert_node", "id": "x2", "kind": "action", "tag": "推进检查", "icon": "🔩", "label": "液氧燃料泵密封检修", "parent_id": "x1", "quote": None},
                {"op": "upsert_edge", "id": "ex", "from": "x1", "to": "x2", "relation": ""},
            ]
            bundle_b = ThinkingEngineBundle(
                gate_client=_ActionGateClient(),  # type: ignore[arg-type]
                stream_client=_ScriptedStreamClient(novel_halluc),  # type: ignore[arg-type]
            )
            req_b = ThinkingStreamRequest.model_validate(
                {"diary_id": "d-r4-1b", "seq": 1, "body": r4_1_body, "prev_body": "", "auto_checkpoint": True}
            )
            evs_b = [ev async for ev in iter_thinking_stream_events(db, bundle_b, req_b)]
            assert not any(ev.event == "graph_op" for ev in evs_b)
            assert not any(ev.event == "checkpoint" for ev in evs_b)
            assert evs_b[-1].event == "done"
            assert evs_b[-1].data["skipped"] is True

            # C) 根节点残留抄袭 label="推进新模块重构" 但附带真实 quote 时，标题替换为正文依据，子节点完整保留
            body_c = (
                "🚀👨‍💻🛠️✨👨‍👩‍👧‍👦\n\n\n\n"
                "今天遇到三个核心工程问题需要逐项落实：\n"
                "[P0] 修复跨思考格高亮在复合表情后的字符偏移错误。\n"
                "[0, 1] 半开区间切片必须与后端码点边界完全一致。\n"
                "[2027] 完成全链路自动化回归测试并发布稳定版本。"
            )
            partial_ops = [
                {"op": "upsert_node", "id": "n1", "kind": "issue", "tag": "工程重构", "icon": "🔧", "label": "推进新模块重构", "parent_id": None, "quote": "今天遇到三个核心工程问题需要逐项落实"},
                {"op": "upsert_node", "id": "n2", "kind": "action", "tag": "问题修复", "icon": "🐛", "label": "修复跨思考格高亮偏移", "parent_id": "n1", "quote": "[P0] 修复跨思考格高亮在复合表情后的字符偏移错误"},
                {"op": "upsert_edge", "id": "e12", "from": "n1", "to": "n2", "relation": ""},
            ]
            bundle_c = ThinkingEngineBundle(
                gate_client=_ActionGateClient(),  # type: ignore[arg-type]
                stream_client=_ScriptedStreamClient(partial_ops),  # type: ignore[arg-type]
            )
            req_c = ThinkingStreamRequest.model_validate(
                {"diary_id": "d-r4-1c", "seq": 1, "body": body_c, "prev_body": "", "auto_checkpoint": True}
            )
            evs_c = [ev async for ev in iter_thinking_stream_events(db, bundle_c, req_c)]
            ckpt_c = next(ev.data["checkpoint"] for ev in evs_c if ev.event == "checkpoint")
            by_id_c = {n["id"]: n for n in ckpt_c["graph"]["nodes"]}
            assert by_id_c["n1"]["label"] != "推进新模块重构"
            assert "核心工程问题" in by_id_c["n1"]["label"]
            assert by_id_c["n2"]["parent_id"] == "n1"
            assert body_c[by_id_c["n2"]["evidence"]["start"] : by_id_c["n2"]["evidence"]["end"]] == by_id_c["n2"]["evidence"]["quote"]

            # D) 用户真实写了「推进新模块重构」和「今日状态不错」时不得误杀
            real_body = "今日状态不错，开始推进新模块重构，计划先跑通加载与缓存。"
            real_op = parse_and_validate_graph_op(
                json.dumps(
                    {
                        "op": "upsert_node",
                        "id": "n1",
                        "kind": "issue",
                        "tag": "今日主线",
                        "icon": "🚀",
                        "label": "推进新模块重构",
                        "parent_id": None,
                        "quote": None,
                    },
                    ensure_ascii=False,
                ),
                real_body,
                existing_ghost_ids=set(),
            )
            assert real_op is not None
            assert real_op["label"] == "推进新模块重构"
            assert "evidence" in real_op
        finally:
            db.close()

    asyncio.run(_run())


def test_r4_2_emoji_empty_cells_and_brackets_preserve_or_recover_verbatim_evidence(tmp_path):
    """BUG-4048cb-R4-2：多格含复合 Emoji / 空白夹心格 / [P0]/[0, 1]/[2027] 且模型漏填或空白漂移 quote 时，必须恢复精确原文切片并归属正确思考格。"""
    from server.thinking_graph import validate_evidence

    cell1 = "🚀👨‍💻🛠️✨👨‍👩‍👧‍👦 今天先排查渲染引擎的代理对与复合 Emoji 索引问题，确认多字节字符长度计算是否准确。"
    cell2 = ""
    cell3 = "   "
    cell4 = (
        "[P0] 修复跨思考格映射在复合 Emoji 下的偏移漏洞，避免高亮错位。\n"
        "[0, 1] 区间边界必须与 Python Code Point 切片保持一致，不能吞掉左括号。\n"
        "[2027] 完成全链路回归校验，并把测试结论归档到年度技术报告。"
    )
    body = f"{cell1}\n\n{cell2}\n\n{cell3}\n\n{cell4}"
    cell1_end = len(cell1)
    cell4_start = body.index("[P0]")

    # 1) 空白折行/外层引号包裹可映射回逐字原文切片；跨空行拼合或无关 KB 词绝不误命中
    ws_ev = validate_evidence(
        body,
        "「[0, 1] 区间边界必须与 Python  Code Point 切片保持一致」",
    )
    assert ws_ev is not None
    assert body[ws_ev["start"] : ws_ev["end"]] == ws_ev["quote"]
    assert ws_ev["quote"] == "[0, 1] 区间边界必须与 Python Code Point 切片保持一致"

    assert validate_evidence(body, "KB_ONLY_SECRET_TOKEN") is None
    assert validate_evidence(body, "计算是否准确。 [P0] 修复跨思考格") is None

    async def _run() -> None:
        db = Database(tmp_path / "r4_2.db")
        try:
            ops = [
                {"op": "upsert_node", "id": "n1", "kind": "issue", "tag": "问题排查", "icon": "🔍", "label": "渲染引擎代理与复合 Emoji 索引问题排查", "parent_id": None, "quote": None},
                {"op": "upsert_node", "id": "n2", "kind": "action", "tag": "模块拆解", "icon": "🧱", "label": "代理对映射漏洞修复", "parent_id": "n1", "quote": None},
                {"op": "upsert_node", "id": "n3", "kind": "fact", "tag": "切片一致", "icon": "📏", "label": "区间边界与 Python 切片一致", "parent_id": "n1", "quote": None},
                {"op": "upsert_node", "id": "n4", "kind": "action", "tag": "全链路验证", "icon": "✅", "label": "完成全链路回归校验", "parent_id": "n1", "quote": None},
                {"op": "upsert_edge", "id": "e12", "from": "n1", "to": "n2", "relation": ""},
                {"op": "upsert_edge", "id": "e13", "from": "n1", "to": "n3", "relation": ""},
                {"op": "upsert_edge", "id": "e14", "from": "n1", "to": "n4", "relation": ""},
            ]
            bundle = ThinkingEngineBundle(
                gate_client=_StubGateClient(),  # type: ignore[arg-type]
                stream_client=_ScriptedStreamClient(ops),  # type: ignore[arg-type]
            )
            req = ThinkingStreamRequest.model_validate(
                {"diary_id": "d-r4-2", "seq": 1, "body": body, "prev_body": "", "auto_checkpoint": True}
            )
            evs = [ev async for ev in iter_thinking_stream_events(db, bundle, req)]
            ckpt = next(ev.data["checkpoint"] for ev in evs if ev.event == "checkpoint")
            by_id = {n["id"]: n for n in ckpt["graph"]["nodes"]}

            for nid in ("n1", "n2", "n3", "n4"):
                ev_obj = by_id[nid].get("evidence")
                assert isinstance(ev_obj, dict), f"{nid} missing evidence"
                assert body[ev_obj["start"] : ev_obj["end"]] == ev_obj["quote"]

            # n1 归属第 1 格；n2/n3/n4 归属第 4 格且保留 [P0]/[0, 1]/[2027]
            assert 0 <= by_id["n1"]["evidence"]["start"] < by_id["n1"]["evidence"]["end"] <= cell1_end
            assert by_id["n2"]["evidence"]["start"] >= cell4_start
            assert "[P0]" in by_id["n2"]["evidence"]["quote"]
            assert by_id["n3"]["evidence"]["start"] >= cell4_start
            assert "[0, 1]" in by_id["n3"]["evidence"]["quote"]
            assert by_id["n4"]["evidence"]["start"] >= cell4_start
            assert "[2027]" in by_id["n4"]["evidence"]["quote"]
        finally:
            db.close()

    asyncio.run(_run())


def test_cross_cell_synonym_new_cards_strip_borrowed_cell1_evidence(tmp_path):
    """BUG-4048cb-R2-2: 后方同义思考格新建卡片借用前序已同步格原句时，须剥离跨格 evidence 防止错挂与删格残留。"""

    async def _run() -> None:
        db = Database(tmp_path / "r2_synonym.db")
        try:
            cell1 = "核心议题：本地知识库是否应该默认开启全量向量索引？核心约束：内存占用必须严格控制在 512MB 以内，且冷启动延迟不能超过 300 毫秒。"
            cell2 = "从资源上限来看，离线检索系统应当将常驻内存压到半个 G 以下，同时保证程序刚打开时在 0.3 秒内响应完毕。"
            prev_body = f"{cell1}\n\n"
            curr_body = f"{cell1}\n\n{cell2}"

            q_mem = "内存占用必须严格控制在 512MB 以内"
            q_lat = "冷启动延迟不能超过 300 毫秒"
            initial_graph = {
                "nodes": [
                    {
                        "id": "n1",
                        "kind": "issue",
                        "label": "本地知识库向量索引策略",
                        "parent_id": None,
                        "evidence": {"start": 5, "end": 25, "quote": "本地知识库是否应该默认开启全量向量索引？"},
                    },
                    {
                        "id": "n4",
                        "kind": "con",
                        "label": "内存占用过高",
                        "parent_id": "n1",
                        "evidence": {
                            "start": cell1.index(q_mem),
                            "end": cell1.index(q_mem) + len(q_mem),
                            "quote": q_mem,
                        },
                    },
                    {
                        "id": "n5",
                        "kind": "pro",
                        "label": "冷启动延迟低",
                        "parent_id": "n1",
                        "evidence": {
                            "start": cell1.index(q_lat),
                            "end": cell1.index(q_lat) + len(q_lat),
                            "quote": q_lat,
                        },
                    },
                ],
                "edges": [
                    {"id": "e_n1_n4", "from": "n1", "to": "n4", "relation": ""},
                    {"id": "e_n1_n5", "from": "n1", "to": "n5", "relation": ""},
                ],
            }

            stream_client = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n6",
                        "kind": "fact",
                        "tag": "资源约束",
                        "icon": "🧱",
                        "label": "内存限制 512MB",
                        "parent_id": "n1",
                        "quote": q_mem,
                    },
                    {
                        "op": "upsert_node",
                        "id": "n7",
                        "kind": "fact",
                        "tag": "性能约束",
                        "icon": "⏱️",
                        "label": "冷启动延迟 300ms",
                        "parent_id": "n1",
                        "quote": q_lat,
                    },
                    {
                        "op": "upsert_node",
                        "id": "n8",
                        "kind": "fact",
                        "tag": "内存要求",
                        "icon": "🧱",
                        "label": "常驻内存压到半个 G 以下",
                        "parent_id": "n1",
                        "quote": "离线检索系统应当将常驻内存压到半个 G 以下",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n4",
                        "kind": "con",
                        "tag": "风险短板",
                        "icon": "⚠️",
                        "label": "内存占用过高（更新）",
                        "parent_id": "n1",
                        "quote": q_mem,
                    },
                ]
            )
            bundle = ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=stream_client)  # type: ignore[arg-type]
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r2-synonym",
                    "seq": 2,
                    "body": curr_body,
                    "prev_body": prev_body,
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )
            ops = [ev.data["op"] for ev in [e async for e in iter_thinking_stream_events(db, bundle, req)] if ev.event == "graph_op"]
            by_id = {op["id"]: op for op in ops if op.get("op") == "upsert_node"}

            assert "evidence" not in by_id["n6"]
            assert "evidence" not in by_id["n7"]
            assert by_id["n8"]["evidence"]["start"] >= len(prev_body)
            assert curr_body[by_id["n8"]["evidence"]["start"] : by_id["n8"]["evidence"]["end"]] == "离线检索系统应当将常驻内存压到半个 G 以下"
            assert by_id["n4"]["evidence"]["start"] == cell1.index(q_mem)
        finally:
            db.close()

    asyncio.run(_run())


def test_whitespace_only_cell_delete_skips_gate_and_llm(tmp_path):
    """BUG-4048cb-R2-3: 删除已清空的空白思考格（仅移除分隔换行）不得调用网关或主模型，但同文强制重试仍放行。"""

    async def _run() -> None:
        db = Database(tmp_path / "r2_ws_delete.db")
        try:
            cell1 = "核心议题：本地知识库是否应该默认开启全量向量索引？核心约束：内存占用必须严格控制在 512MB 以内。"
            initial_graph = {
                "nodes": [
                    {
                        "id": "n1",
                        "kind": "issue",
                        "label": "本地知识库向量索引策略",
                        "parent_id": None,
                        "evidence": {"start": 5, "end": 25, "quote": "本地知识库是否应该默认开启全量向量索引？"},
                    }
                ],
                "edges": [],
            }

            class _FailGate:
                enabled = True

                async def evaluate_turn(self, **_kwargs: Any) -> GateDecision:
                    raise AssertionError("纯空白/换行变动不应调用决策网关")

            class _FailStream:
                model = "Qwen/Qwen3-4B-FP8"

                async def stream_graph_ops(self, **_kwargs: Any):
                    raise AssertionError("纯空白/换行变动不应调用主模型")
                    yield  # pragma: no cover

            bundle_ws = ThinkingEngineBundle(gate_client=_FailGate(), stream_client=_FailStream())  # type: ignore[arg-type]
            req_del_blank = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r2-ws",
                    "seq": 3,
                    "body": cell1,
                    "prev_body": f"{cell1}\n\n",
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )
            evs = [ev async for ev in iter_thinking_stream_events(db, bundle_ws, req_del_blank)]
            assert evs[0].event == "gate"
            assert evs[0].data["should_update"] is False
            assert not any(ev.event == "graph_op" for ev in evs)
            assert not any(ev.event == "checkpoint" for ev in evs)
            assert evs[-1].event == "done"
            assert evs[-1].data["skipped"] is True

            req_add_blank = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r2-ws",
                    "seq": 4,
                    "body": f"{cell1}\n\n",
                    "prev_body": cell1,
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )
            evs_add = [ev async for ev in iter_thinking_stream_events(db, bundle_ws, req_add_blank)]
            assert evs_add[0].data["should_update"] is False
            assert evs_add[-1].data["skipped"] is True

            retry_stream = _ScriptedStreamClient([])
            bundle_retry = ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=retry_stream)  # type: ignore[arg-type]
            req_retry = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r2-ws",
                    "seq": 5,
                    "body": cell1,
                    "prev_body": cell1,
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )
            evs_retry = [ev async for ev in iter_thinking_stream_events(db, bundle_retry, req_retry)]
            assert evs_retry[0].data["should_update"] is True
        finally:
            db.close()

    asyncio.run(_run())


def test_open_verb_complement_trailing_clause_blocked_and_healed_on_completion(tmp_path):
    """BUG-16039f-R1-1: 悬空动补/介词结尾半句（迁移到/切换至/改为）必须被拦截且不落检查点或残片卡。"""
    from server.thinking_graph import (
        is_incomplete_clause_text,
        is_incomplete_stream_node_evidence,
        is_incomplete_trailing_clause,
        should_auto_checkpoint,
    )

    half_migrate = "为了解决高并发下的状态同步延迟，我打算把核心缓存从 Redis 迁移到"
    full_migrate = half_migrate + "本地内存映射 SQLite 以降低跨进程通信开销。"
    half_non_framing = "高并发下状态同步延迟太高，我打算把核心缓存从 Redis 迁移到"

    # 1) 动补/介词悬空结尾识别 + 常见完结词零误杀
    assert is_incomplete_clause_text("我打算把核心缓存从 Redis 迁移到") is True
    assert is_incomplete_clause_text("我打算将主库切换至") is True
    assert is_incomplete_clause_text("把存储引擎改为") is True
    assert is_incomplete_clause_text("把缓存策略换成") is True
    assert is_incomplete_clause_text("把计算任务设为") is True
    assert is_incomplete_clause_text("这部分能力刚刚已经提到") is False
    assert is_incomplete_clause_text("本地内存映射方案已经落地") is False
    assert is_incomplete_clause_text("这个改动大有作为") is False

    # 2) 半句停顿拦截（含首轮无 prev_body 与非引导前置逗号分句）
    assert is_incomplete_trailing_clause("", half_migrate) is True
    assert is_incomplete_trailing_clause("", half_non_framing) is True
    assert is_incomplete_trailing_clause("", "我打算将主库切换至") is True
    assert is_incomplete_trailing_clause("", "把存储引擎改为") is True
    assert is_incomplete_trailing_clause("", full_migrate) is False
    assert should_auto_checkpoint("", half_migrate, force_deletion_reconcile=False, has_existing_checkpoints=False) is False
    assert should_auto_checkpoint("", full_migrate, force_deletion_reconcile=False, has_existing_checkpoints=False) is True
    assert (
        is_incomplete_stream_node_evidence(
            "已有前文。核心缓存从 Redis 迁移到",
            {"start": 5, "end": 18, "quote": "核心缓存从 Redis 迁移到"},
        )
        is True
    )

    async def _run() -> None:
        db = Database(tmp_path / "r1_verb_comp.db")
        try:
            class _FailIfCalledStream:
                model = "Qwen/Qwen3-4B-FP8"

                async def stream_graph_ops(self, **_kwargs: Any):
                    raise AssertionError("悬空动补半句不应调用主模型")
                    yield  # pragma: no cover

            # 3) 首轮停顿 2s：直接 skipped=True，绝不调用主模型、绝不落检查点
            bundle_half = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=_FailIfCalledStream(),  # type: ignore[arg-type]
            )
            req_half = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-verb-comp",
                    "seq": 1,
                    "body": half_migrate,
                    "prev_body": "",
                    "auto_checkpoint": True,
                }
            )
            evs_half = [ev async for ev in iter_thinking_stream_events(db, bundle_half, req_half)]
            assert evs_half[0].event == "gate"
            assert evs_half[0].data["should_update"] is False
            assert not any(ev.event == "graph_op" for ev in evs_half)
            assert not any(ev.event == "checkpoint" for ev in evs_half)
            assert evs_half[-1].event == "done"
            assert evs_half[-1].data["skipped"] is True

            # 4) 补全整句后一次性生成稳定卡片，quote 完整覆盖整句且仅落 1 个检查点
            stream_full = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n1",
                        "kind": "issue",
                        "tag": "系统选型",
                        "label": "缓存系统选型对比",
                        "parent_id": None,
                        "quote": full_migrate[:-1],
                    },
                    {
                        "op": "upsert_node",
                        "id": "n2",
                        "kind": "option",
                        "tag": "候选方案",
                        "label": "迁移到本地内存映射 SQLite",
                        "parent_id": "n1",
                        "quote": "核心缓存从 Redis 迁移到本地内存映射 SQLite 以降低跨进程通信开销",
                    },
                    {"op": "upsert_edge", "id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""},
                ]
            )
            bundle_full = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=stream_full,  # type: ignore[arg-type]
            )
            req_full = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-verb-comp",
                    "seq": 2,
                    "body": full_migrate,
                    "prev_body": "",
                    "auto_checkpoint": True,
                }
            )
            evs_full = [ev async for ev in iter_thinking_stream_events(db, bundle_full, req_full)]
            ckpts = [ev.data["checkpoint"] for ev in evs_full if ev.event == "checkpoint"]
            assert len(ckpts) == 1
            nodes_by_id = {n["id"]: n for n in ckpts[0]["graph"]["nodes"]}
            assert nodes_by_id["n1"]["evidence"]["quote"] == full_migrate[:-1]
            assert nodes_by_id["n2"]["evidence"]["quote"] == "核心缓存从 Redis 迁移到本地内存映射 SQLite 以降低跨进程通信开销"

            # 5) 兜底自愈：若已有旧检查点残留了截断半句根节点 n1，补全整句且模型仅改写 n2 时仍原位闭合 n1.evidence
            stale_n1_quote = half_migrate
            stale_n2_quote = "核心缓存从 Redis 迁移到"
            stale_graph = {
                "nodes": [
                    {
                        "id": "n1",
                        "kind": "issue",
                        "tag": "系统选型",
                        "label": "缓存系统选型对比",
                        "parent_id": None,
                        "evidence": {"start": 0, "end": len(stale_n1_quote), "quote": stale_n1_quote},
                    },
                    {
                        "id": "n2",
                        "kind": "option",
                        "tag": "候选方案",
                        "label": "迁移到其他系统",
                        "parent_id": "n1",
                        "evidence": {
                            "start": half_migrate.index(stale_n2_quote),
                            "end": half_migrate.index(stale_n2_quote) + len(stale_n2_quote),
                            "quote": stale_n2_quote,
                        },
                    },
                ],
                "edges": [{"id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""}],
            }
            stream_only_n2 = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n2",
                        "kind": "option",
                        "tag": "候选方案",
                        "label": "迁移到本地内存映射 SQLite",
                        "parent_id": "n1",
                        "quote": "核心缓存从 Redis 迁移到本地内存映射 SQLite 以降低跨进程通信开销",
                    }
                ]
            )
            bundle_heal = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=stream_only_n2,  # type: ignore[arg-type]
            )
            req_heal = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-verb-comp-heal",
                    "seq": 2,
                    "body": full_migrate,
                    "prev_body": half_migrate,
                    "current_graph": stale_graph,
                    "auto_checkpoint": True,
                }
            )
            evs_heal = [ev async for ev in iter_thinking_stream_events(db, bundle_heal, req_heal)]
            heal_ckpt = next(ev.data["checkpoint"] for ev in evs_heal if ev.event == "checkpoint")
            healed_nodes = {n["id"]: n for n in heal_ckpt["graph"]["nodes"]}
            assert healed_nodes["n1"]["evidence"]["quote"] == full_migrate[:-1]
            assert healed_nodes["n1"]["tag"] == "系统选型"
            assert healed_nodes["n2"]["evidence"]["quote"] == "核心缓存从 Redis 迁移到本地内存映射 SQLite 以降低跨进程通信开销"
        finally:
            db.close()

    asyncio.run(_run())


def test_aborted_stream_after_last_op_skips_checkpoint_and_prevents_branch_fork(tmp_path):
    """BUG-336ee7-R1-1: 客户端在最后一条 graph_op 发出后、event: checkpoint 落盘前断开时，不得写入孤儿检查点或静默分叉。"""
    from server.thinking_graph import list_checkpoints
    from server.thinking_service import DivergeNodeRequest, iter_diverge_node_events

    first_sentence = "为了避免并发冲突我们需要研究如何借助版本向量实现离线编辑合并。"
    second_sentence = first_sentence + "因为离线重连时直接覆盖本地草稿会造成严重的数据丢失风险。"
    full_body = second_sentence + "方案A采用状态同步协议。"

    async def _run() -> None:
        db = Database(tmp_path / "r1_disconnect_fork.db")
        try:
            # 1) 首轮正常落盘主干检查点 ckpt_1（branch_name=main）
            bundle_1 = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=_ScriptedStreamClient(
                    [
                        {
                            "op": "upsert_node",
                            "id": "n1",
                            "kind": "issue",
                            "tag": "机制理解",
                            "icon": "🧠",
                            "label": "版本向量与离线编辑合并机制",
                            "parent_id": None,
                            "quote": first_sentence[:-1],
                        }
                    ]
                ),  # type: ignore[arg-type]
            )
            req_1 = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r1-fork",
                    "seq": 1,
                    "body": first_sentence,
                    "prev_body": "",
                    "auto_checkpoint": True,
                }
            )
            evs_1 = [ev async for ev in iter_thinking_stream_events(db, bundle_1, req_1)]
            ckpt_1 = next(ev.data["checkpoint"] for ev in evs_1 if ev.event == "checkpoint")
            assert ckpt_1["branch_name"] == "main"

            # 2) 第 2 轮仅发出 1 条 graph_op（n2），循环内检测时仍在线，发出 n2 后客户端 Abort（下一次检测返回 True）
            checks = {"count": 0}

            async def _disconnect_after_first_op() -> bool:
                checks["count"] += 1
                return checks["count"] >= 2

            bundle_2 = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=_ScriptedStreamClient(
                    [
                        {
                            "op": "upsert_node",
                            "id": "n2",
                            "kind": "fact",
                            "tag": "风险约束",
                            "icon": "⚠️",
                            "label": "离线覆盖导致数据丢失风险",
                            "parent_id": "n1",
                            "quote": "因为离线重连时直接覆盖本地草稿会造成严重的数据丢失风险",
                        }
                    ]
                ),  # type: ignore[arg-type]
            )
            req_2 = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r1-fork",
                    "parent_ckpt_id": ckpt_1["ckpt_id"],
                    "seq": 2,
                    "body": second_sentence,
                    "prev_body": first_sentence,
                    "current_graph": ckpt_1["graph"],
                    "auto_checkpoint": True,
                }
            )
            evs_2 = [
                ev
                async for ev in iter_thinking_stream_events(
                    db,
                    bundle_2,
                    req_2,
                    is_disconnected=_disconnect_after_first_op,
                )
            ]
            assert any(ev.event == "graph_op" and ev.data["op"].get("id") == "n2" for ev in evs_2)
            assert not any(ev.event == "checkpoint" for ev in evs_2)
            assert evs_2[-1].event == "done"
            assert evs_2[-1].data["completion_reason"] == "cancelled"
            assert [c["ckpt_id"] for c in list_checkpoints(db, "d-r1-fork")] == [ckpt_1["ckpt_id"]]

            # 3) 续写请求仍携带 ckpt_1 作为 parent_ckpt_id，必须延续 main 分支而非静默分叉到 branch-2
            bundle_3 = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=_ScriptedStreamClient(
                    [
                        {
                            "op": "upsert_node",
                            "id": "n2",
                            "kind": "fact",
                            "tag": "风险约束",
                            "icon": "⚠️",
                            "label": "离线覆盖导致数据丢失风险",
                            "parent_id": "n1",
                            "quote": "因为离线重连时直接覆盖本地草稿会造成严重的数据丢失风险",
                        },
                        {
                            "op": "upsert_node",
                            "id": "n3",
                            "kind": "option",
                            "tag": "候选方案",
                            "icon": "🧩",
                            "label": "方案A：状态同步协议",
                            "parent_id": "n1",
                            "quote": "方案A采用状态同步协议",
                        },
                    ]
                ),  # type: ignore[arg-type]
            )
            req_3 = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r1-fork",
                    "parent_ckpt_id": ckpt_1["ckpt_id"],
                    "seq": 3,
                    "body": full_body,
                    "prev_body": first_sentence,
                    "current_graph": ckpt_1["graph"],
                    "auto_checkpoint": True,
                }
            )
            evs_3 = [ev async for ev in iter_thinking_stream_events(db, bundle_3, req_3)]
            ckpt_3 = next(ev.data["checkpoint"] for ev in evs_3 if ev.event == "checkpoint")
            assert ckpt_3["branch_name"] == "main"
            assert all(c["branch_name"] == "main" for c in list_checkpoints(db, "d-r1-fork"))

            # 4) 节点发散流在最后一条 op 发出后断开时，同样不得写入检查点
            div_checks = {"count": 0}

            async def _disconnect_after_diverge_op() -> bool:
                div_checks["count"] += 1
                return div_checks["count"] >= 2

            class _OneOpDivergeClient:
                async def stream_diverge_ops(self, **_kwargs: Any):
                    yield (
                        {
                            "op": "upsert_node",
                            "id": "d1",
                            "kind": "fact",
                            "label": "发散子卡",
                            "parent_id": "n1",
                            "origin": "node_input",
                            "stage": "committed",
                        },
                        50.0,
                    )

            div_bundle = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=_OneOpDivergeClient(),  # type: ignore[arg-type]
            )
            div_req = DivergeNodeRequest.model_validate(
                {
                    "diary_id": "d-r1-fork",
                    "parent_ckpt_id": ckpt_3["ckpt_id"],
                    "target_node_id": "n1",
                    "mode": "free_prompt",
                    "user_prompt": "补充一个约束",
                    "body": full_body,
                    "current_graph": ckpt_3["graph"],
                    "auto_commit": True,
                    "seq": 4,
                }
            )
            div_evs = [
                ev
                async for ev in iter_diverge_node_events(
                    db,
                    div_bundle,
                    div_req,
                    is_disconnected=_disconnect_after_diverge_op,
                )
            ]
            assert not any(ev.event == "checkpoint" for ev in div_evs)
            assert div_evs[-1].event == "done"
            assert div_evs[-1].data["completion_reason"] == "cancelled"
            assert len(list_checkpoints(db, "d-r1-fork")) == 2
        finally:
            db.close()

    asyncio.run(_run())


def test_two_cell_tradeoff_blocks_ungrounded_and_duplicate_decision_cards(tmp_path):
    """BUG-336ee7-R1-2: 双格 tradeoff_decision 禁止持久化无 evidence/重复 conclusion/option 空壳卡，并避免 WAL pro 错挂 Redis 选项。"""
    cell1 = (
        "为了解决高并发下的状态同步延迟，我打算把核心缓存从 Redis 迁移到本地内存映射 SQLite 以降低跨进程通信开销。"
        "同时需要评估多进程并发写入下的锁竞争与持久化抖动问题。尤其是高峰期突发写入翻倍时的尾延迟表现。"
        "此外还需要验证异常断电后 WAL 日志的自动恢复能力，避免重启恢复阶段出现长达数秒的冷启动卡顿。"
    )
    cell2 = "我的判断是：优先采用集中式 Redis 集群加本地只读二级缓存的折中架构，放弃激进替换核心缓存的做法。"
    body = f"{cell1}\n\n{cell2}"
    wal_quote = "避免重启恢复阶段出现长达数秒的冷启动卡顿"
    n6_quote = "优先采用集中式 Redis 集群加本地只读二级缓存的折中架构"
    n6_start = body.index(n6_quote)
    n6_end = n6_start + len(n6_quote)
    initial_graph = {
        "nodes": [
            {
                "id": "n1",
                "kind": "issue",
                "tag": "方案选型",
                "label": "高并发下状态同步方案选型",
                "parent_id": None,
                "evidence": {"start": 0, "end": 16, "quote": body[:16]},
            },
            {
                "id": "n2",
                "kind": "option",
                "tag": "候选路线",
                "label": "核心缓存迁移 SQLite",
                "parent_id": "n1",
                "evidence": {"start": body.index("核心缓存"), "end": body.index("以降低"), "quote": "核心缓存从 Redis 迁移到本地内存映射 SQLite "},
            },
            {
                "id": "n6",
                "kind": "conclusion",
                "tag": "架构主张",
                "label": "集中式 Redis 加本地只读缓存",
                "parent_id": "n1",
                "evidence": {"start": n6_start, "end": n6_end, "quote": n6_quote},
                "ai_review": "抓住了系统稳定性与扩展性的平衡点，但尚未明确本地缓存失效策略。",
            },
        ],
        "edges": [
            {"id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""},
            {"id": "e_n1_n6", "from": "n1", "to": "n6", "relation": ""},
        ],
    }

    async def _run() -> None:
        db = Database(tmp_path / "r1_tradeoff_dup.db")
        try:
            # 场景 A：模型在编辑第 1 格 WAL 句时，越格借用第 2 格原句生成重复 n8(option)/n13(conclusion)，并把 WAL pro n12 挂到 n8
            prev_body_a = (
                "为了解决高并发下的状态同步延迟，我打算把核心缓存从 Redis 迁移到本地内存映射 SQLite 以降低跨进程通信开销。"
                "同时需要评估多进程并发写入下的锁竞争与持久化抖动问题。尤其是高峰期突发写入翻倍时的尾延迟表现。\n\n"
                f"{cell2}"
            )
            ops_a = [
                {
                    "op": "upsert_node",
                    "id": "n8",
                    "kind": "option",
                    "tag": "候选路线",
                    "icon": "🧱",
                    "label": "集中式 Redis 加本地只读缓存",
                    "parent_id": "n1",
                    "quote": n6_quote,
                },
                {
                    "op": "upsert_node",
                    "id": "n12",
                    "kind": "pro",
                    "tag": "恢复优势",
                    "icon": "🛡️",
                    "label": "WAL 自动恢复",
                    "parent_id": "n8",
                    "quote": wal_quote,
                },
                {
                    "op": "upsert_node",
                    "id": "n13",
                    "kind": "conclusion",
                    "tag": "架构主张",
                    "icon": "💡",
                    "label": "折中架构优先",
                    "parent_id": "n1",
                    "quote": n6_quote,
                    "ai_review": "重复结论评价。",
                },
                {"op": "upsert_edge", "id": "e_n8_n12", "from": "n8", "to": "n12", "relation": ""},
            ]
            bundle_a = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=_ScriptedStreamClient(ops_a),  # type: ignore[arg-type]
            )
            req_a = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r1-tradeoff-a",
                    "seq": 2,
                    "body": body,
                    "prev_body": prev_body_a,
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )
            evs_a = [ev async for ev in iter_thinking_stream_events(db, bundle_a, req_a)]
            ckpt_a = next(ev.data["checkpoint"] for ev in evs_a if ev.event == "checkpoint")
            by_id_a = {n["id"]: n for n in ckpt_a["graph"]["nodes"]}
            assert "n8" not in by_id_a
            assert "n13" not in by_id_a
            assert by_id_a["n6"]["kind"] == "conclusion"
            assert by_id_a["n6"]["evidence"] == {"start": n6_start, "end": n6_end, "quote": n6_quote}
            assert "尚未明确本地缓存失效策略" in by_id_a["n6"]["ai_review"]
            assert by_id_a["n12"]["evidence"]["quote"] == wal_quote
            assert by_id_a["n12"]["parent_id"] == "n1"
            assert all(e["from"] != "n8" and e["to"] != "n8" for e in ckpt_a["graph"]["edges"])

            # 场景 B：模型返回改写后的非逐字 quote（导致 validate_evidence 失配）以及完全无依据的空壳 option/conclusion
            ops_b = [
                {
                    "op": "upsert_node",
                    "id": "n8",
                    "kind": "option",
                    "tag": "候选路线",
                    "icon": "🧱",
                    "label": "集中式 Redis 加本地只读缓存",
                    "parent_id": "n1",
                    "quote": "集中式 Redis 加本地只读缓存",
                },
                {
                    "op": "upsert_node",
                    "id": "n12",
                    "kind": "pro",
                    "tag": "恢复优势",
                    "icon": "🛡️",
                    "label": "WAL 自动恢复",
                    "parent_id": "n8",
                    "quote": wal_quote,
                },
                {
                    "op": "upsert_node",
                    "id": "n13",
                    "kind": "conclusion",
                    "tag": "架构主张",
                    "icon": "💡",
                    "label": "折中架构优先",
                    "parent_id": "n1",
                    "quote": "折中架构优先",
                    "ai_review": "重复结论评价。",
                },
                {
                    "op": "upsert_node",
                    "id": "n14",
                    "kind": "option",
                    "tag": "候选路线",
                    "icon": "🧪",
                    "label": "不存在的量子缓存方案",
                    "parent_id": "n1",
                    "quote": "不存在的量子缓存方案",
                },
                {
                    "op": "upsert_node",
                    "id": "n15",
                    "kind": "conclusion",
                    "tag": "架构主张",
                    "icon": "🧭",
                    "label": "改用图数据库最优",
                    "parent_id": "n1",
                    "quote": "改用图数据库最优",
                    "ai_review": "无正文支撑的结论。",
                },
            ]
            bundle_b = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=_ScriptedStreamClient(ops_b),  # type: ignore[arg-type]
            )
            req_b = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r1-tradeoff-b",
                    "seq": 2,
                    "body": body,
                    "prev_body": "",
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )
            evs_b = [ev async for ev in iter_thinking_stream_events(db, bundle_b, req_b)]
            ckpt_b = next(ev.data["checkpoint"] for ev in evs_b if ev.event == "checkpoint")
            by_id_b = {n["id"]: n for n in ckpt_b["graph"]["nodes"]}
            for bad_id in ("n8", "n13", "n14", "n15"):
                assert bad_id not in by_id_b
            assert by_id_b["n6"]["kind"] == "conclusion"
            assert "尚未明确本地缓存失效策略" in by_id_b["n6"]["ai_review"]
            assert by_id_b["n12"]["parent_id"] == "n1"
            for node in ckpt_b["graph"]["nodes"]:
                if node.get("kind") in ("option", "conclusion"):
                    ev_obj = node.get("evidence")
                    assert isinstance(ev_obj, dict)
                    assert body[ev_obj["start"] : ev_obj["end"]] == ev_obj["quote"]

            # 场景 C：无重复时，合法的同句双 option 必须同时保留，且改写 quote 的单张 conclusion 可恢复严格原文切片
            solo_body = "我的判断是：优先采用集中式 Redis 集群，或者本地只读二级缓存的折中架构。"
            ops_c = [
                {
                    "op": "upsert_node",
                    "id": "c1",
                    "kind": "conclusion",
                    "tag": "架构主张",
                    "icon": "💡",
                    "label": "集中式 Redis 加本地只读缓存",
                    "parent_id": None,
                    "quote": "集中式 Redis 加本地只读缓存",
                    "ai_review": "抓住了平衡点，但缺少失效一致性方案。",
                },
                {
                    "op": "upsert_node",
                    "id": "o1",
                    "kind": "option",
                    "tag": "候选路线",
                    "icon": "⚡",
                    "label": "方案 A：集中式 Redis",
                    "parent_id": "c1",
                    "quote": "集中式 Redis 集群",
                },
                {
                    "op": "upsert_node",
                    "id": "o2",
                    "kind": "option",
                    "tag": "候选路线",
                    "icon": "🧩",
                    "label": "方案 B：本地只读二级缓存",
                    "parent_id": "c1",
                    "quote": "本地只读二级缓存",
                },
            ]
            bundle_c = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=_ScriptedStreamClient(ops_c),  # type: ignore[arg-type]
            )
            req_c = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r1-tradeoff-c",
                    "seq": 1,
                    "body": solo_body,
                    "prev_body": "",
                    "auto_checkpoint": True,
                }
            )
            evs_c = [ev async for ev in iter_thinking_stream_events(db, bundle_c, req_c)]
            ckpt_c = next(ev.data["checkpoint"] for ev in evs_c if ev.event == "checkpoint")
            by_id_c = {n["id"]: n for n in ckpt_c["graph"]["nodes"]}
            assert {"c1", "o1", "o2"}.issubset(by_id_c.keys())
            assert solo_body[by_id_c["c1"]["evidence"]["start"] : by_id_c["c1"]["evidence"]["end"]] == by_id_c["c1"]["evidence"]["quote"]
        finally:
            db.close()

    asyncio.run(_run())


def test_trailing_comma_unclosed_single_sentence_is_blocked_until_completed(tmp_path):
    """BUG-336ee7-R1-3: 停顿于未闭合句尾逗号「，」的单句必须拦截跳过且不落检查点，补全句末后一次性放行。"""
    from server.thinking_graph import is_incomplete_trailing_clause, should_auto_checkpoint

    s1 = "为了避免并发冲突我们需要研究如何借助版本向量实现离线编辑合并。"
    s2_dangling = s1 + "因为离线重连时直接覆盖本地草稿会造成严重的数据丢失风险所以我们打算"
    s2_comma = s2_dangling + "先引入增量操作日志，"
    s2_full = s2_comma + "同时为每条编辑操作记录逻辑时钟以便无损合并。"

    assert is_incomplete_trailing_clause(s1, s2_dangling) is True
    assert is_incomplete_trailing_clause(s1, s2_comma) is True
    assert is_incomplete_trailing_clause("", s2_comma[len(s1) :]) is True
    assert is_incomplete_trailing_clause(s1, s2_comma + "  ") is True
    assert is_incomplete_trailing_clause(s1, s2_dangling + "先引入增量操作日志,") is True
    assert should_auto_checkpoint(s1, s2_comma, force_deletion_reconcile=False, has_existing_checkpoints=True) is False
    assert is_incomplete_trailing_clause(s1, s2_full) is False
    assert should_auto_checkpoint(s1, s2_full, force_deletion_reconcile=False, has_existing_checkpoints=True) is True
    # 前置已闭合完整句（>=6 字）仍放行处理首句
    assert is_incomplete_trailing_clause("", "先完成模块重构。然后继续补齐日志，") is False

    async def _run() -> None:
        db = Database(tmp_path / "r1_trailing_comma.db")
        try:
            class _FailIfCalledStream:
                model = "Qwen/Qwen3-4B-FP8"

                async def stream_graph_ops(self, **_kwargs: Any):
                    raise AssertionError("未闭合句尾逗号不应调用主模型")
                    yield  # pragma: no cover

            initial_graph = {
                "nodes": [
                    {
                        "id": "n1",
                        "kind": "issue",
                        "tag": "机制理解",
                        "label": "版本向量与离线编辑合并机制",
                        "parent_id": None,
                        "evidence": {"start": 0, "end": len(s1) - 1, "quote": s1[:-1]},
                    }
                ],
                "edges": [],
            }
            bundle_comma = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=_FailIfCalledStream(),  # type: ignore[arg-type]
            )
            req_comma = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r1-comma",
                    "seq": 2,
                    "body": s2_comma,
                    "prev_body": s1,
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )
            evs_comma = [ev async for ev in iter_thinking_stream_events(db, bundle_comma, req_comma)]
            assert evs_comma[0].event == "gate"
            assert evs_comma[0].data["should_update"] is False
            assert not any(ev.event == "graph_op" for ev in evs_comma)
            assert not any(ev.event == "checkpoint" for ev in evs_comma)
            assert evs_comma[-1].event == "done"
            assert evs_comma[-1].data["skipped"] is True

            # 补全整句后放行并落盘 1 张完整卡片 + 1 个主干检查点
            bundle_full = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=_ScriptedStreamClient(
                    [
                        {
                            "op": "upsert_node",
                            "id": "n2",
                            "kind": "action",
                            "tag": "保护机制",
                            "icon": "🛡️",
                            "label": "增量操作日志与逻辑时钟无损合并",
                            "parent_id": "n1",
                            "quote": s2_full[len(s1) : -1],
                        }
                    ]
                ),  # type: ignore[arg-type]
            )
            req_full = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r1-comma",
                    "seq": 3,
                    "body": s2_full,
                    "prev_body": s1,
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )
            evs_full = [ev async for ev in iter_thinking_stream_events(db, bundle_full, req_full)]
            ckpts = [ev.data["checkpoint"] for ev in evs_full if ev.event == "checkpoint"]
            assert len(ckpts) == 1
            nodes_by_id = {n["id"]: n for n in ckpts[0]["graph"]["nodes"]}
            assert "n2" in nodes_by_id
            assert "n3" not in nodes_by_id
            assert nodes_by_id["n2"]["evidence"]["quote"] == s2_full[len(s1) : -1]
        finally:
            db.close()

    asyncio.run(_run())


def test_pending_tail_latency_risk_clause_is_not_inverted_to_positive_pro():
    """BUG-336ee7-R1-5: 紧接风险评估句的尾延迟待评估句不得被反转归类为正向 pro「尾延迟可控」。"""
    from server.thinking_graph import THINKING_SYSTEM_PROMPT, parse_and_validate_graph_op

    assert "需要评估" in THINKING_SYSTEM_PROMPT
    assert "尾延迟" in THINKING_SYSTEM_PROMPT

    body = (
        "为了解决高并发下的状态同步延迟，我打算把核心缓存从 Redis 迁移到本地内存映射 SQLite 以降低跨进程通信开销。"
        "同时需要评估多进程并发写入下的锁竞争与持久化抖动问题。"
        "尤其是高峰期突发写入翻倍时的尾延迟表现。"
    )

    # 1) 真实模型复现的反转输出：n5 把风险评估续句标成了 pro + 稳定性优势 + 高峰期尾延迟可控
    n5_op = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n5",
                "kind": "pro",
                "tag": "稳定性优势",
                "icon": "🛡️",
                "label": "高峰期尾延迟可控",
                "parent_id": "n2",
                "quote": "尤其是高峰期突发写入翻倍时的尾延迟表现",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
    )
    assert n5_op is not None
    assert n5_op["kind"] == "con"
    assert "可控" not in n5_op["label"]
    assert "优势" not in n5_op.get("tag", "")
    assert body[n5_op["evidence"]["start"] : n5_op["evidence"]["end"]] == "尤其是高峰期突发写入翻倍时的尾延迟表现"

    # 2) 直接含「需要评估」+ 风险指标的句子误标为 pro 时同样纠偏
    eval_risk_op = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n6",
                "kind": "pro",
                "tag": "稳定性优势",
                "icon": "🛡️",
                "label": "锁竞争可控",
                "parent_id": "n2",
                "quote": "同时需要评估多进程并发写入下的锁竞争与持久化抖动问题",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
    )
    assert eval_risk_op is not None
    assert eval_risk_op["kind"] == "con"
    assert "可控" not in eval_risk_op["label"]

    # 3) 正向对照组：原文明确写出「降低」「稳定」等收益时保持 pro 不误杀
    n4_op = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n4",
                "kind": "pro",
                "tag": "性能优势",
                "icon": "⚡",
                "label": "降低跨进程通信开销",
                "parent_id": "n2",
                "quote": "以降低跨进程通信开销",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
    )
    assert n4_op is not None
    assert n4_op["kind"] == "pro"
    assert n4_op["tag"] == "性能优势"
    assert n4_op["label"] == "降低跨进程通信开销"

    pos_latency_body = "新方案压测后大幅降低了高峰期尾延迟并保持稳定。"
    pos_latency_op = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n8",
                "kind": "pro",
                "tag": "性能优势",
                "icon": "⚡",
                "label": "高峰期尾延迟可控",
                "parent_id": "n2",
                "quote": "大幅降低了高峰期尾延迟并保持稳定",
            },
            ensure_ascii=False,
        ),
        pos_latency_body,
        existing_ghost_ids=set(),
    )
    assert pos_latency_op is not None
    assert pos_latency_op["kind"] == "pro"
    assert pos_latency_op["label"] == "高峰期尾延迟可控"

    # 4) 纯待验证能力句（如「需要验证…自动恢复能力」）不应误判为已兑现正向优势
    verify_body = body + "此外还需要验证异常断电后 WAL 日志的自动恢复能力。"
    verify_op = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n7",
                "kind": "pro",
                "tag": "故障恢复",
                "icon": "🛠️",
                "label": "WAL 自动恢复",
                "parent_id": "n2",
                "quote": "此外还需要验证异常断电后 WAL 日志的自动恢复能力",
            },
            ensure_ascii=False,
        ),
        verify_body,
        existing_ghost_ids=set(),
    )
    assert verify_op is not None
    assert verify_op["kind"] in ("con", "fact")


def test_r3_1_disjoint_child_collision_remaps_parent_and_edge(tmp_path):
    """BUG-16039f-R3-1: 跨格碰撞的 n2 重命名为 n2_t2 后，其 parent_id 与连线必须同步从 n1 重映射为 n1_t1。"""

    async def _run() -> None:
        db = Database(tmp_path / "r3_1_child_remap.db")
        try:
            cell1 = "傍晚沿河边慢跑了二十分钟，风吹过柳梢很凉爽，天边有淡淡的橘粉色晚霞，心里觉得很安静、很放松。"
            q1_root = "傍晚沿河边慢跑了二十分钟"
            q1_child = "风吹过柳梢很凉爽，天边有淡淡的橘粉色晚霞"
            cell2 = "分布式事务在跨可用区网络抖动下频繁超时，二阶段提交阻塞了本地行锁，导致上游连接池耗尽并触发雪崩。"
            q2_root = "分布式事务在跨可用区网络抖动下频繁超时"
            q2_child = "二阶段提交阻塞了本地行锁"
            q2_cascade = "导致上游连接池耗尽并触发雪崩"
            curr_body = f"{cell1}\n\n{cell2}"

            initial_graph = {
                "nodes": [
                    {
                        "id": "n1",
                        "kind": "issue",
                        "tag": "日常随笔",
                        "icon": "🌿",
                        "label": "傍晚河边慢跑体验",
                        "parent_id": None,
                        "evidence": {"start": cell1.index(q1_root), "end": cell1.index(q1_root) + len(q1_root), "quote": q1_root},
                    },
                    {
                        "id": "n2",
                        "kind": "fact",
                        "tag": "环境感知",
                        "icon": "🌤️",
                        "label": "晚霞与微风",
                        "parent_id": "n1",
                        "evidence": {"start": cell1.index(q1_child), "end": cell1.index(q1_child) + len(q1_child), "quote": q1_child},
                    },
                ],
                "edges": [{"id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""}],
            }

            stream_client = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n1",
                        "kind": "issue",
                        "tag": "系统复盘",
                        "icon": "🔍",
                        "label": "分布式事务网络抖动问题复盘",
                        "parent_id": None,
                        "quote": q2_root,
                    },
                    {
                        "op": "upsert_node",
                        "id": "n2",
                        "kind": "fact",
                        "tag": "阻塞现象",
                        "icon": "🧱",
                        "label": "二阶段提交阻塞本地行锁",
                        "parent_id": "n1",
                        "quote": q2_child,
                    },
                    {"op": "upsert_edge", "id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""},
                    {
                        "op": "upsert_node",
                        "id": "n3",
                        "kind": "fact",
                        "tag": "雪崩效应",
                        "icon": "🔥",
                        "label": "连接池耗尽触发雪崩",
                        "parent_id": "n1",
                        "quote": q2_cascade,
                    },
                    {"op": "upsert_edge", "id": "e_n1_n3", "from": "n1", "to": "n3", "relation": ""},
                ]
            )
            bundle = ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=stream_client)  # type: ignore[arg-type]
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-10-03",
                    "seq": 3,
                    "body": curr_body,
                    "prev_body": cell1,
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )
            evs = [ev async for ev in iter_thinking_stream_events(db, bundle, req)]
            ckpt = next(ev.data["checkpoint"] for ev in evs if ev.event == "checkpoint")
            by_id = {n["id"]: n for n in ckpt["graph"]["nodes"]}
            edges = ckpt["graph"]["edges"]

            # 首格生活随笔子树必须完好
            assert by_id["n1"]["label"] == "傍晚河边慢跑体验"
            assert by_id["n2"]["label"] == "晚霞与微风"
            assert by_id["n2"]["parent_id"] == "n1"
            assert any(e["from"] == "n1" and e["to"] == "n2" for e in edges)

            # 格 2 子树必须隔离挂载到 n1_t1 下，严禁生成跨树错配边 e_n1_n2_t2
            assert by_id["n1_t1"]["label"] == "分布式事务网络抖动问题复盘"
            assert by_id["n1_t1"]["parent_id"] is None
            assert by_id["n2_t2"]["label"] == "二阶段提交阻塞本地行锁"
            assert by_id["n2_t2"]["parent_id"] == "n1_t1"
            assert by_id["n3"]["parent_id"] == "n1_t1"
            assert any(e["from"] == "n1_t1" and e["to"] == "n2_t2" for e in edges)
            assert not any(e["from"] == "n1" and e["to"] == "n2_t2" for e in edges)

            # 同轮三层冲突链 n1 -> n2 -> n3 与后续原格 n2 更新均应保持各自归属
            from server.thinking_graph import DisjointNodeCollisionGuard, apply_graph_op

            g3 = {
                "nodes": [
                    *initial_graph["nodes"],
                    {
                        "id": "n3",
                        "kind": "fact",
                        "label": "心里安静",
                        "parent_id": "n2",
                        "evidence": {"start": cell1.index("心里觉得很安静"), "end": cell1.index("心里觉得很安静") + 7, "quote": "心里觉得很安静"},
                    },
                ],
                "edges": [
                    *initial_graph["edges"],
                    {"id": "e_n2_n3", "from": "n2", "to": "n3", "relation": ""},
                ],
            }
            guard = DisjointNodeCollisionGuard(curr_body)
            op1 = guard.process(
                {"op": "upsert_node", "id": "n1", "kind": "issue", "label": "格2根", "parent_id": None, "evidence": {"start": curr_body.index(q2_root), "end": curr_body.index(q2_root) + len(q2_root), "quote": q2_root}},
                g3,
            )
            assert op1 is not None and op1["id"] == "n1_t1"
            g3 = apply_graph_op(g3, op1)
            op2 = guard.process(
                {"op": "upsert_node", "id": "n2", "kind": "fact", "label": "格2中层", "parent_id": "n1", "evidence": {"start": curr_body.index(q2_child), "end": curr_body.index(q2_child) + len(q2_child), "quote": q2_child}},
                g3,
            )
            assert op2 is not None and op2["id"] == "n2_t2" and op2["parent_id"] == "n1_t1"
            g3 = apply_graph_op(g3, op2)
            op3 = guard.process(
                {"op": "upsert_node", "id": "n3", "kind": "fact", "label": "格2叶", "parent_id": "n2", "evidence": {"start": curr_body.index(q2_cascade), "end": curr_body.index(q2_cascade) + len(q2_cascade), "quote": q2_cascade}},
                g3,
            )
            assert op3 is not None and op3["id"] == "n3_t3" and op3["parent_id"] == "n2_t2"
            g3 = apply_graph_op(g3, op3)
            e23 = guard.process({"op": "upsert_edge", "id": "e_n2_n3", "from": "n2", "to": "n3", "relation": ""}, g3)
            assert e23 is not None and e23["from"] == "n2_t2" and e23["to"] == "n3_t3"

            # 后续对首格原 n2 的同位更新仍保留原 id='n2'、原 parent_id='n1' 与原边 e_n1_n2
            orig_n2 = guard.process(
                {"op": "upsert_node", "id": "n2", "kind": "fact", "label": "晚霞与微风补充", "parent_id": "n1", "evidence": {"start": cell1.index(q1_child), "end": cell1.index(q1_child) + len(q1_child), "quote": q1_child}},
                g3,
            )
            assert orig_n2 is not None and orig_n2["id"] == "n2" and orig_n2["parent_id"] == "n1"
            orig_e12 = guard.process({"op": "upsert_edge", "id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""}, g3)
            assert orig_e12 is not None and orig_e12["from"] == "n1" and orig_e12["to"] == "n2"
        finally:
            db.close()

    asyncio.run(_run())


def test_r3_2_no_evidence_id_collision_preserves_first_cell_and_recovers_formula(tmp_path):
    """BUG-16039f-R3-2: 无 evidence 复用首格 n1 必须触发碰撞隔离，且降格的长公式 fact 卡需恢复为 formula + latex + evidence。"""

    async def _run() -> None:
        db = Database(tmp_path / "r3_2_no_ev_collision.db")
        try:
            cell1 = "傍晚沿河边慢跑了二十分钟，风吹过柳梢很凉爽，天边有淡淡的橘粉色晚霞，心里觉得很安静、很放松。"
            q1_root = "傍晚沿河边慢跑了二十分钟"
            q1_child = "风吹过柳梢很凉爽，天边有淡淡的橘粉色晚霞"
            cell2 = "分布式事务在跨可用区网络抖动下频繁超时，二阶段提交阻塞了本地行锁，导致上游连接池耗尽并触发雪崩。"
            q2_root = "分布式事务在跨可用区网络抖动下频繁超时"
            q2_cascade = "导致上游连接池耗尽并触发雪崩"
            long_latex = (
                r"\mathcal{L}(\theta_{t+1}) \le \mathcal{L}(\theta_t) - \eta \|\nabla \mathcal{L}(\theta_t)\|_2^2"
                r" + \frac{L \eta^2}{2} \left(\sum_{i=1}^{N} \frac{\|g_i\|_2^2}{d_i + \epsilon}\right)"
                r" + \frac{\mu \eta^2}{2} \left(\sum_{j=1}^{M} \frac{\|h_j\|_2^2}{\sigma_j^2 + \delta}\right)"
                r" + \frac{\gamma \eta^3}{6} \left(\sum_{k=1}^{K} \frac{\|w_k\|_2^2}{\tau_k + \lambda}\right)"
                r" + \frac{\beta \eta^4}{24} \|A\|_F^2 \|\nabla \mathcal{L}(\theta_t)\|_2^2"
            )
            assert len(long_latex) > 300
            cell3 = f"根据柯西不等式与矩阵范数展开，全局损失上界满足 ${long_latex}$，因此可保证单调下降。"
            prev_body = f"{cell1}\n\n{cell2}"
            curr_body = f"{prev_body}\n\n{cell3}"

            initial_graph = {
                "nodes": [
                    {
                        "id": "n1",
                        "kind": "issue",
                        "tag": "日常随笔",
                        "icon": "🌿",
                        "label": "傍晚河边慢跑体验",
                        "parent_id": None,
                        "evidence": {"start": cell1.index(q1_root), "end": cell1.index(q1_root) + len(q1_root), "quote": q1_root},
                    },
                    {
                        "id": "n2",
                        "kind": "fact",
                        "tag": "环境感知",
                        "icon": "🌤️",
                        "label": "晚霞与微风",
                        "parent_id": "n1",
                        "evidence": {"start": cell1.index(q1_child), "end": cell1.index(q1_child) + len(q1_child), "quote": q1_child},
                    },
                    {
                        "id": "n1_t1",
                        "kind": "issue",
                        "tag": "系统复盘",
                        "icon": "🔍",
                        "label": "分布式事务网络抖动问题复盘",
                        "parent_id": None,
                        "evidence": {"start": curr_body.index(q2_root), "end": curr_body.index(q2_root) + len(q2_root), "quote": q2_root},
                    },
                ],
                "edges": [{"id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""}],
            }

            ops = [
                {
                    "op": "upsert_node",
                    "id": "n1",
                    "kind": "issue",
                    "tag": "系统复盘",
                    "icon": "🔍",
                    "label": "系统稳定性与个人放松体验复盘",
                    "parent_id": None,
                    "quote": None,
                },
                {
                    "op": "upsert_node",
                    "id": "n4",
                    "kind": "fact",
                    "tag": "系统问题",
                    "icon": "⚠️",
                    "label": "分布式事务网络抖动",
                    "parent_id": "n1",
                    "quote": q2_root,
                },
                {
                    "op": "upsert_node",
                    "id": "n6",
                    "kind": "fact",
                    "tag": "雪崩效应",
                    "icon": "🔥",
                    "label": "连接池耗尽触发雪崩",
                    "parent_id": "n1",
                    "quote": q2_cascade,
                },
                {
                    "op": "upsert_node",
                    "id": "n7",
                    "kind": "fact",
                    "tag": "数学推导",
                    "icon": "∑",
                    "label": "梯度上界与步长约束",
                    "parent_id": "n1",
                    "quote": None,
                },
                {
                    "op": "upsert_node",
                    "id": "n8",
                    "kind": "fact",
                    "tag": "阻塞现象",
                    "icon": "🧱",
                    "label": "二阶段提交阻塞本地行锁",
                    "parent_id": "n4",
                    "quote": "二阶段提交阻塞了本地行锁",
                },
            ]

            for suffix, p_body in (("edited", prev_body), ("rerun", curr_body)):
                bundle = ThinkingEngineBundle(
                    gate_client=_StubGateClient(),
                    stream_client=_ScriptedStreamClient(ops),  # type: ignore[arg-type]
                )
                req = ThinkingStreamRequest.model_validate(
                    {
                        "diary_id": f"diary-2026-10-03-{suffix}",
                        "seq": 10,
                        "body": curr_body,
                        "prev_body": p_body,
                        "current_graph": initial_graph,
                        "auto_checkpoint": True,
                    }
                )
                evs = [ev async for ev in iter_thinking_stream_events(db, bundle, req)]
                ckpt = next(ev.data["checkpoint"] for ev in evs if ev.event == "checkpoint")
                by_id = {n["id"]: n for n in ckpt["graph"]["nodes"]}

                # 首格生活随笔 n1 必须完好保留，evidence 不被清空
                assert by_id["n1"]["tag"] == "日常随笔"
                assert by_id["n1"]["label"] == "傍晚河边慢跑体验"
                assert by_id["n1"]["evidence"]["quote"] == q1_root

                # 无 evidence 复用 n1 的新根必须重编号为新根节点，n4/n6/n7 挂在新根下
                synth_root = next(n for n in ckpt["graph"]["nodes"] if n["label"] == "系统稳定性与个人放松体验复盘")
                assert synth_root["id"] != "n1"
                assert synth_root["parent_id"] is None
                assert by_id["n4"]["parent_id"] == synth_root["id"]
                assert by_id["n6"]["parent_id"] == synth_root["id"]
                assert by_id["n7"]["parent_id"] == synth_root["id"]

                # 长公式推导卡 n7 应恢复为有效 formula + latex + evidence；普通 prose fact n8 绝不误升格
                assert by_id["n7"]["kind"] == "formula"
                assert r"\mathcal{L}(\theta_{t+1})" in by_id["n7"]["latex"]
                assert by_id["n7"].get("evidence") is not None
                assert curr_body[by_id["n7"]["evidence"]["start"] : by_id["n7"]["evidence"]["end"]] == by_id["n7"]["evidence"]["quote"]
                assert by_id["n8"]["kind"] == "fact"

            # 对照 1：同文无 evidence 标题微调保留原 id='n1' 与原 evidence
            refine_bundle = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=_ScriptedStreamClient(
                    [
                        {
                            "op": "upsert_node",
                            "id": "n1",
                            "kind": "issue",
                            "tag": "日常随笔",
                            "icon": "🌿",
                            "label": "傍晚河边慢跑体验小结",
                            "parent_id": None,
                            "quote": None,
                        }
                    ]
                ),  # type: ignore[arg-type]
            )
            refine_req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-10-03-refine",
                    "seq": 2,
                    "body": cell1,
                    "prev_body": cell1,
                    "current_graph": {"nodes": [initial_graph["nodes"][0]], "edges": []},
                    "auto_checkpoint": True,
                }
            )
            refine_evs = [ev async for ev in iter_thinking_stream_events(db, refine_bundle, refine_req)]
            refine_ckpt = next(ev.data["checkpoint"] for ev in refine_evs if ev.event == "checkpoint")
            assert len(refine_ckpt["graph"]["nodes"]) == 1
            assert refine_ckpt["graph"]["nodes"][0]["id"] == "n1"
            assert refine_ckpt["graph"]["nodes"][0]["label"] == "傍晚河边慢跑体验小结"
            assert refine_ckpt["graph"]["nodes"][0]["evidence"]["quote"] == q1_root

            # 对照 2：无 evidence 缝合标签（含「慢跑」「体验」但覆盖度低）仍应触发碰撞隔离
            umbrella_bundle = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=_ScriptedStreamClient(
                    [
                        {
                            "op": "upsert_node",
                            "id": "n1",
                            "kind": "issue",
                            "tag": "系统复盘",
                            "icon": "🔍",
                            "label": "系统稳定性与慢跑放松体验",
                            "parent_id": None,
                            "quote": None,
                        }
                    ]
                ),  # type: ignore[arg-type]
            )
            umbrella_req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-10-03-umbrella",
                    "seq": 3,
                    "body": curr_body,
                    "prev_body": curr_body,
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )
            umbrella_evs = [ev async for ev in iter_thinking_stream_events(db, umbrella_bundle, umbrella_req)]
            umbrella_ckpt = next(ev.data["checkpoint"] for ev in umbrella_evs if ev.event == "checkpoint")
            umb_by_id = {n["id"]: n for n in umbrella_ckpt["graph"]["nodes"]}
            assert umb_by_id["n1"]["label"] == "傍晚河边慢跑体验"
            assert umb_by_id["n1"]["evidence"]["quote"] == q1_root
            assert any(n["label"] == "系统稳定性与慢跑放松体验" and n["id"] != "n1" for n in umbrella_ckpt["graph"]["nodes"])
        finally:
            db.close()

    asyncio.run(_run())


def test_r4_1_tradeoff_decision_micro_example_delexicalized_and_quoted_hallucination_blocked(tmp_path):
    """BUG-16039f-R4-1：tradeoff_decision 微范例去词汇化，并拦截附带真实 quote 的整图范例复读绕过。"""
    import httpx

    from server.thinking_graph import (
        TOPOLOGY_POLICIES,
        ThinkingStreamClient,
        build_prefix_aligned_messages,
        parse_and_validate_graph_op,
    )

    leaked_phrases = (
        "注意力头数路线",
        "注意力头数路线选型",
        "单头注意力",
        "多头注意力",
        "易信息稀释",
        "多子空间并行",
    )

    micro = TOPOLOGY_POLICIES["tradeoff_decision"].micro_example
    assert "【本轮 3 层拓扑微范例 · tradeoff_decision】" in micro
    assert "严禁照抄" in micro
    for phrase in leaked_phrases:
        assert phrase not in micro

    cell1 = "🚀👨‍💻🛠️✨👨‍👩‍👧‍👦\n\n🏳️‍🌈👩‍🚀🧑‍🔬"
    cell2 = "   "
    cell3 = ""
    q1 = "🚀👨‍💻 [P0] 核心约束：必须把首屏延迟压到 40ms 以下。"
    q2 = "👨‍👩‍👧‍👦 [0, 1] 状态机只允许从 0 单调递增到 1。"
    q3 = "✨ [2027] 路线图保留多端离线同步接口。"
    cell4 = f"{q1}\n{q2}\n{q3}"
    body = f"{cell1}\n\n{cell2}\n\n{cell3}\n\n{cell4}"

    msgs = build_prefix_aligned_messages(
        [],
        current_body=body,
        current_graph={"nodes": [], "edges": []},
        topology="tradeoff_decision",
    )
    assert "严禁照抄" in msgs[-1]["content"]
    for phrase in leaked_phrases:
        assert phrase not in msgs[-1]["content"]

    # 1) 无 quote 的全部 5 个遗漏范例词直接被 parse_and_validate_graph_op 拦截
    for phrase in (
        "注意力头数路线选型",
        "单头注意力",
        "多头注意力",
        "易信息稀释",
        "多子空间并行",
    ):
        assert (
            parse_and_validate_graph_op(
                json.dumps(
                    {
                        "op": "upsert_node",
                        "id": "n1",
                        "kind": "option",
                        "label": phrase,
                        "parent_id": None,
                        "quote": None,
                    },
                    ensure_ascii=False,
                ),
                body,
                existing_ghost_ids=set(),
            )
            is None
        )

    # 2) 单卡附带真实 quote 时替换标题并登记 rewritten_example_ids
    rewritten_ids: set[str] = set()
    rewritten = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n2",
                "kind": "option",
                "tag": "候选方案",
                "label": "单头注意力",
                "parent_id": "n1",
                "quote": q1,
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
        rewritten_example_ids=rewritten_ids,
    )
    assert rewritten is not None
    assert "单头注意力" not in rewritten["label"]
    assert "n2" in rewritten_ids

    class _TradeoffGateClient(_StubGateClient):
        async def evaluate_turn(self, **_kwargs: Any) -> GateDecision:
            return GateDecision(
                should_update=True,
                thinking_move="weighing",
                complexity=3,
                label_mass=0.92,
                need_rag=False,
                profile=select_reasoning_profile(3, 0.92),
                gate_ms=6.0,
                fallback=False,
                entry_mode="decision",
                topology="tradeoff_decision",
                topology_source="sglang_gate",
            )

    halluc_quoted_ops = [
        {"op": "upsert_node", "id": "n1", "kind": "issue", "tag": "路线选型", "label": "注意力头数路线选型", "parent_id": None, "quote": None},
        {"op": "upsert_node", "id": "n2", "kind": "option", "tag": "候选方案", "label": "单头注意力", "parent_id": "n1", "quote": q1},
        {"op": "upsert_node", "id": "n3", "kind": "option", "tag": "候选方案", "label": "多头注意力", "parent_id": "n1", "quote": q2},
        {"op": "upsert_node", "id": "n4", "kind": "con", "tag": "信息稀释", "label": "易信息稀释", "parent_id": "n2", "quote": q1},
        {"op": "upsert_node", "id": "n5", "kind": "pro", "tag": "并行计算", "label": "多子空间并行", "parent_id": "n3", "quote": q2},
        {"op": "upsert_edge", "id": "e12", "from": "n1", "to": "n2", "relation": ""},
        {"op": "upsert_edge", "id": "e13", "from": "n1", "to": "n3", "relation": ""},
        {"op": "upsert_edge", "id": "e24", "from": "n2", "to": "n4", "relation": ""},
        {"op": "upsert_edge", "id": "e35", "from": "n3", "to": "n5", "relation": ""},
    ]

    async def _run() -> None:
        db = Database(tmp_path / "r4_1_tradeoff.db")
        try:
            # A) 经由 _ScriptedStreamClient 的整图范例复读（附带真实 quote）必须被整批拦截
            scripted_ops = []
            for item in halluc_quoted_ops:
                copy_item = dict(item)
                if copy_item.get("op") == "upsert_node" and copy_item.get("quote"):
                    qt = str(copy_item.pop("quote"))
                    s_idx = body.index(qt)
                    copy_item["evidence"] = {"start": s_idx, "end": s_idx + len(qt), "quote": qt}
                scripted_ops.append(copy_item)
            bundle_a = ThinkingEngineBundle(
                gate_client=_TradeoffGateClient(),  # type: ignore[arg-type]
                stream_client=_ScriptedStreamClient(scripted_ops),  # type: ignore[arg-type]
            )
            req_a = ThinkingStreamRequest.model_validate(
                {"diary_id": "d-r4-1-td-a", "seq": 1, "body": body, "prev_body": "", "auto_checkpoint": True}
            )
            evs_a = [ev async for ev in iter_thinking_stream_events(db, bundle_a, req_a)]
            assert not any(ev.event == "graph_op" for ev in evs_a)
            assert not any(ev.event == "checkpoint" for ev in evs_a)
            assert evs_a[-1].event == "done"
            assert evs_a[-1].data["skipped"] is True

            # B) 经由真实 ThinkingStreamClient 解析（模拟 SGLang SSE 输出）同样整批拦截
            sse_payload = json.dumps({"topology": "tradeoff_decision", "ops": halluc_quoted_ops}, ensure_ascii=False)
            sse_body = (
                f'data: {json.dumps({"choices": [{"delta": {"content": sse_payload}}]}, ensure_ascii=False)}\n\n'
                "data: [DONE]\n\n"
            ).encode("utf-8")

            def _handler(_request: httpx.Request) -> httpx.Response:
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body)

            stream_client = ThinkingStreamClient(
                base_url="http://mock-sglang.local/v1",
                model="Qwen/Qwen3-4B-FP8",
                transport=httpx.MockTransport(_handler),
            )
            bundle_b = ThinkingEngineBundle(
                gate_client=_TradeoffGateClient(),  # type: ignore[arg-type]
                stream_client=stream_client,
            )
            req_b = ThinkingStreamRequest.model_validate(
                {"diary_id": "d-r4-1-td-b", "seq": 1, "body": body, "prev_body": "", "auto_checkpoint": True}
            )
            evs_b = [ev async for ev in iter_thinking_stream_events(db, bundle_b, req_b)]
            assert not any(ev.event == "graph_op" for ev in evs_b)
            assert not any(ev.event == "checkpoint" for ev in evs_b)
            assert evs_b[-1].event == "done"
            assert evs_b[-1].data["skipped"] is True

            # C) 混合场景（n1 为范例词但带真实 quote，n2 为真实正文卡）保留 n1（替换标题）且顺序先于 n2，边 e12 完整
            mixed_ops = [
                {"op": "upsert_node", "id": "n1", "kind": "issue", "tag": "议题", "label": "注意力头数路线选型", "parent_id": None, "quote": q1},
                {"op": "upsert_node", "id": "n2", "kind": "fact", "tag": "状态机", "label": "状态机仅允许单调递增", "parent_id": "n1", "quote": q2},
                {"op": "upsert_edge", "id": "e12", "from": "n1", "to": "n2", "relation": ""},
            ]
            mixed_sse = json.dumps({"topology": "tradeoff_decision", "ops": mixed_ops}, ensure_ascii=False)
            mixed_sse_bytes = (
                f'data: {json.dumps({"choices": [{"delta": {"content": mixed_sse}}]}, ensure_ascii=False)}\n\n'
                "data: [DONE]\n\n"
            ).encode("utf-8")

            def _mixed_handler(_request: httpx.Request) -> httpx.Response:
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=mixed_sse_bytes)

            mixed_client = ThinkingStreamClient(
                base_url="http://mock-sglang.local/v1",
                model="Qwen/Qwen3-4B-FP8",
                transport=httpx.MockTransport(_mixed_handler),
            )
            bundle_c = ThinkingEngineBundle(
                gate_client=_TradeoffGateClient(),  # type: ignore[arg-type]
                stream_client=mixed_client,
            )
            req_c = ThinkingStreamRequest.model_validate(
                {"diary_id": "d-r4-1-td-c", "seq": 1, "body": body, "prev_body": "", "auto_checkpoint": True}
            )
            evs_c = [ev async for ev in iter_thinking_stream_events(db, bundle_c, req_c)]
            graph_ops_c = [ev.data["op"] for ev in evs_c if ev.event == "graph_op"]
            emitted_node_order = [op["id"] for op in graph_ops_c if op.get("op") == "upsert_node"]
            assert emitted_node_order == ["n1", "n2"]
            assert any(op.get("op") == "upsert_edge" and op.get("from") == "n1" and op.get("to") == "n2" for op in graph_ops_c)
            ckpt_c = next(ev.data["checkpoint"] for ev in evs_c if ev.event == "checkpoint")
            by_id_c = {n["id"]: n for n in ckpt_c["graph"]["nodes"]}
            assert "注意力头数" not in by_id_c["n1"]["label"]
            assert "核心约束" in by_id_c["n1"]["label"]

            # D) 用户真实正文讨论单头注意力/多头注意力时不得误杀
            real_body = "对比单头注意力与多头注意力：多子空间并行更能捕捉语义，单头注意力易信息稀释。"
            real_op = parse_and_validate_graph_op(
                json.dumps(
                    {
                        "op": "upsert_node",
                        "id": "r1",
                        "kind": "option",
                        "label": "多头注意力",
                        "parent_id": None,
                        "quote": "多头注意力",
                    },
                    ensure_ascii=False,
                ),
                real_body,
                existing_ghost_ids=set(),
            )
            assert real_op is not None
            assert real_op["label"] == "多头注意力"
        finally:
            db.close()

    asyncio.run(_run())


def test_r4_2_evidence_offset_shift_persists_checkpoint_on_emoji_delete_and_blank_newlines(tmp_path):
    """BUG-16039f-R4-2：仅删减第 1 格 Emoji/换行或增删空白第 2 格换行导致 evidence 码点偏移变化时，必须更新落盘检查点并保证 raw[start:end]==quote。"""
    from server.thinking_graph import create_checkpoint
    from server.thinking_service import graph_structure_signature

    q1 = "今天先验证跨格 Emoji 偏移与前缀稳定性，决定采用双层索引缓存。"
    q2 = "决定采用双层索引缓存"
    q3 = "[P0] 必须把首屏检索延迟压到 40ms 以下，优先启用本地内存缓存。"
    q4 = "[0, 1] 状态标志位仅允许从 0 迁移到 1，严禁静默回退。"

    cell1_orig = f"🏳️‍🌈👩‍🚀🧑‍🔬👨‍👨‍👧‍👦\n\n🚀👨‍💻🛠️✨👨‍👩‍👧‍👦 {q1}\n\n✨"
    cell2_orig = "   "
    cell3_orig = ""
    cell4_orig = f"{q3}\n{q4}\n[2027] 路线图规划在下一年度支持多设备增量同步。"
    orig_body = f"{cell1_orig}\n\n{cell2_orig}\n\n{cell3_orig}\n\n{cell4_orig}"

    def _make_graph_for_body(text: str) -> dict[str, Any]:
        def _ev(quote: str) -> dict[str, Any]:
            s = text.index(quote)
            return {"start": s, "end": s + len(quote), "quote": quote}

        return {
            "nodes": [
                {"id": "n1", "kind": "issue", "label": "跨格 Emoji 偏移验证", "parent_id": None, "evidence": _ev(q1)},
                {"id": "n2", "kind": "conclusion", "label": "双层索引缓存", "parent_id": "n1", "evidence": _ev(q2)},
                {"id": "n3", "kind": "fact", "label": "首屏延迟约束", "parent_id": "n1", "evidence": _ev(q3)},
                {"id": "n4", "kind": "fact", "label": "状态迁移限制", "parent_id": "n1", "evidence": _ev(q4)},
            ],
            "edges": [
                {"id": "e12", "from": "n1", "to": "n2", "relation": ""},
                {"id": "e13", "from": "n1", "to": "n3", "relation": ""},
                {"id": "e14", "from": "n1", "to": "n4", "relation": ""},
            ],
        }

    orig_graph = _make_graph_for_body(orig_body)
    body_after_emoji_del = f"{q1}\n\n{cell2_orig}\n\n{cell3_orig}\n\n{cell4_orig}"
    shifted_graph_del = _make_graph_for_body(body_after_emoji_del)
    assert graph_structure_signature(orig_graph) != graph_structure_signature(shifted_graph_del)

    body_after_blank_nl = f"{cell1_orig}\n\n   \n\n\n\n\n\n{cell3_orig}\n\n{cell4_orig}"
    shifted_graph_nl = _make_graph_for_body(body_after_blank_nl)
    assert graph_structure_signature(orig_graph) != graph_structure_signature(shifted_graph_nl)

    class _FailGate:
        enabled = True

        async def evaluate_turn(self, **_kwargs: Any) -> GateDecision:
            raise AssertionError("纯空白换行变动不应调用决策网关")

    class _FailStream:
        model = "Qwen/Qwen3-4B-FP8"

        async def stream_graph_ops(self, **_kwargs: Any):
            raise AssertionError("纯空白换行变动不应调用主模型")
            yield  # pragma: no cover

    class _NoOpGate(_StubGateClient):
        async def evaluate_turn(self, **_kwargs: Any) -> GateDecision:
            return GateDecision(
                should_update=True,
                thinking_move="weighing",
                complexity=1,
                label_mass=0.5,
                need_rag=False,
                profile=select_reasoning_profile(1, 0.5),
                gate_ms=4.0,
                fallback=False,
                entry_mode="reflection",
            )

    async def _run() -> None:
        db = Database(tmp_path / "r4_2_offset.db")
        try:
            # C1a) 删除第 1 格 Emoji 与换行（前端传入已平移偏移）→ 落盘新检查点
            ckpt_a = create_checkpoint(
                db,
                diary_id="d-r4-2-c1a",
                parent_ckpt_id=None,
                diary_body_snapshot=orig_body,
                graph=orig_graph,
            )
            bundle_skip = ThinkingEngineBundle(gate_client=_FailGate(), stream_client=_FailStream())  # type: ignore[arg-type]
            req_c1a = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r4-2-c1a",
                    "seq": 2,
                    "parent_ckpt_id": ckpt_a["ckpt_id"],
                    "body": body_after_emoji_del,
                    "prev_body": orig_body,
                    "current_graph": shifted_graph_del,
                    "auto_checkpoint": True,
                }
            )
            evs_c1a = [ev async for ev in iter_thinking_stream_events(db, bundle_skip, req_c1a)]
            saved_c1a = next(ev.data["checkpoint"] for ev in evs_c1a if ev.event == "checkpoint")
            assert saved_c1a["ckpt_id"] != ckpt_a["ckpt_id"]
            assert saved_c1a["diary_body_snapshot"] == body_after_emoji_del
            for node in saved_c1a["graph"]["nodes"]:
                ev_obj = node["evidence"]
                assert body_after_emoji_del[ev_obj["start"] : ev_obj["end"]] == ev_obj["quote"]
            assert evs_c1a[-1].data["ckpt_id"] == saved_c1a["ckpt_id"]

            # C1b) 删除第 1 格 Emoji 与换行（调用方误传旧未平移偏移）→ 后端重锚并落盘新检查点
            ckpt_b = create_checkpoint(
                db,
                diary_id="d-r4-2-c1b",
                parent_ckpt_id=None,
                diary_body_snapshot=orig_body,
                graph=orig_graph,
            )
            req_c1b = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r4-2-c1b",
                    "seq": 2,
                    "parent_ckpt_id": ckpt_b["ckpt_id"],
                    "body": body_after_emoji_del,
                    "prev_body": orig_body,
                    "current_graph": orig_graph,
                    "auto_checkpoint": True,
                }
            )
            evs_c1b = [ev async for ev in iter_thinking_stream_events(db, bundle_skip, req_c1b)]
            saved_c1b = next(ev.data["checkpoint"] for ev in evs_c1b if ev.event == "checkpoint")
            assert saved_c1b["ckpt_id"] != ckpt_b["ckpt_id"]
            assert saved_c1b["diary_body_snapshot"] == body_after_emoji_del
            for node in saved_c1b["graph"]["nodes"]:
                ev_obj = node["evidence"]
                assert body_after_emoji_del[ev_obj["start"] : ev_obj["end"]] == ev_obj["quote"]

            # C2) 空白第 2 格新增 4 个换行（快路径 A0）→ 零网关/模型开销且落盘新检查点（+4 code points）
            ckpt_c = create_checkpoint(
                db,
                diary_id="d-r4-2-c2",
                parent_ckpt_id=None,
                diary_body_snapshot=orig_body,
                graph=orig_graph,
            )
            req_c2 = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r4-2-c2",
                    "seq": 2,
                    "parent_ckpt_id": ckpt_c["ckpt_id"],
                    "body": body_after_blank_nl,
                    "prev_body": orig_body,
                    "current_graph": shifted_graph_nl,
                    "auto_checkpoint": True,
                }
            )
            evs_c2 = [ev async for ev in iter_thinking_stream_events(db, bundle_skip, req_c2)]
            saved_c2 = next(ev.data["checkpoint"] for ev in evs_c2 if ev.event == "checkpoint")
            assert saved_c2["ckpt_id"] != ckpt_c["ckpt_id"]
            assert saved_c2["diary_body_snapshot"] == body_after_blank_nl
            orig_by_id = {n["id"]: n for n in orig_graph["nodes"]}
            for node in saved_c2["graph"]["nodes"]:
                ev_obj = node["evidence"]
                assert body_after_blank_nl[ev_obj["start"] : ev_obj["end"]] == ev_obj["quote"]
                if node["id"] in ("n3", "n4"):
                    assert ev_obj["start"] == orig_by_id[node["id"]]["evidence"]["start"] + 4
            assert evs_c2[-1].data["skipped"] is False
            assert evs_c2[-1].data["ckpt_id"] == saved_c2["ckpt_id"]

            # C3) 文末追加/删除空行（任何节点偏移未变化）→ 仍跳过检查点落盘
            req_c3 = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r4-2-c2",
                    "seq": 3,
                    "parent_ckpt_id": ckpt_c["ckpt_id"],
                    "body": f"{orig_body}\n\n",
                    "prev_body": orig_body,
                    "current_graph": orig_graph,
                    "auto_checkpoint": True,
                }
            )
            evs_c3 = [ev async for ev in iter_thinking_stream_events(db, bundle_skip, req_c3)]
            assert not any(ev.event == "checkpoint" for ev in evs_c3)
            assert evs_c3[-1].data["skipped"] is True
            assert evs_c3[-1].data["ckpt_id"] == ckpt_c["ckpt_id"]

            # C4) 仅删少量前缀 Emoji（不触发 force_deletion_reconcile）且门控放行但模型返回 0 ops → 仍落盘新检查点
            small_prefix_orig = f"✨ {q1}\n\n{cell4_orig}"
            small_prefix_after = f"{q1}\n\n{cell4_orig}"
            small_graph_orig = _make_graph_for_body(small_prefix_orig)
            small_graph_after = _make_graph_for_body(small_prefix_after)
            ckpt_d = create_checkpoint(
                db,
                diary_id="d-r4-2-c4",
                parent_ckpt_id=None,
                diary_body_snapshot=small_prefix_orig,
                graph=small_graph_orig,
            )
            bundle_noop = ThinkingEngineBundle(
                gate_client=_NoOpGate(),  # type: ignore[arg-type]
                stream_client=_ScriptedStreamClient([]),  # type: ignore[arg-type]
            )
            req_c4 = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r4-2-c4",
                    "seq": 2,
                    "parent_ckpt_id": ckpt_d["ckpt_id"],
                    "body": small_prefix_after,
                    "prev_body": small_prefix_orig,
                    "current_graph": small_graph_after,
                    "auto_checkpoint": True,
                }
            )
            evs_c4 = [ev async for ev in iter_thinking_stream_events(db, bundle_noop, req_c4)]
            saved_c4 = next(ev.data["checkpoint"] for ev in evs_c4 if ev.event == "checkpoint")
            assert saved_c4["ckpt_id"] != ckpt_d["ckpt_id"]
            assert saved_c4["diary_body_snapshot"] == small_prefix_after
            for node in saved_c4["graph"]["nodes"]:
                ev_obj = node["evidence"]
                assert small_prefix_after[ev_obj["start"] : ev_obj["end"]] == ev_obj["quote"]
        finally:
            db.close()

    asyncio.run(_run())


def test_r1_1_mid_sentence_insertion_realigns_or_clears_stale_evidence(tmp_path):
    """BUG-299cb0-R1-1：句中插入改写后存量节点 n1/n2 不得保留过期 evidence.quote 与错位偏移并跨检查点持久化。"""
    from server.thinking_graph import create_checkpoint, realign_graph_evidence_offsets

    initial_body = "为了解决高峰期的写入阻塞问题，我打算评估是否因为多进程并发导致数据库锁竞争加剧，进而考虑引入 Kafka 批量削峰。"
    step2_body = "为了解决高峰期的写入阻塞问题，我打算评估是否因为多进程并发导致数据库锁竞争加剧，进而如果不加限流直接考虑引入 Kafka 批量削峰。"
    step3_body = (
        "为了解决高峰期的写入阻塞问题，我打算评估是否因为多进程并发导致数据库锁竞争加剧，"
        "进而放开异步消费并发，下游数据库会被瞬时写穿。如果不加限流直接考虑引入 Kafka 批量削峰。"
    )
    n1_quote = "为了解决高峰期的写入阻塞问题，我打算评估是否因为多进程并发导致数据库锁竞争加剧，进而考虑引入 Kafka 批量削峰"
    n2_quote = "进而如果不加限流直接考虑引入 Kafka 批量削峰"
    stale_graph = {
        "nodes": [
            {
                "id": "n1",
                "kind": "issue",
                "label": "数据库锁竞争与 Kafka 削峰方案",
                "parent_id": None,
                "evidence": {"start": 0, "end": len(n1_quote), "quote": n1_quote},
            },
            {
                "id": "n2",
                "kind": "option",
                "label": "直接引入 Kafka 削峰",
                "parent_id": "n1",
                "evidence": {
                    "start": step2_body.index(n2_quote),
                    "end": step2_body.index(n2_quote) + len(n2_quote),
                    "quote": n2_quote,
                },
            },
        ],
        "edges": [{"id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""}],
    }

    # 1) 纯函数级别：任何存留 body 节点的 evidence 必须严格满足 raw[start:end] == quote，失配则清除
    cleaned = realign_graph_evidence_offsets(stale_graph, step3_body)
    by_id = {n["id"]: n for n in cleaned["nodes"]}
    assert "n1" in by_id and "n2" in by_id
    for nid in ("n1", "n2"):
        ev = by_id[nid].get("evidence")
        if ev is not None:
            assert step3_body[ev["start"] : ev["end"]] == ev["quote"], f"{nid} 保留了错位 evidence: {ev}"
        assert "evidence" not in by_id[nid]

    # 2) 全链路流式检查点验证：经 iter_thinking_stream_events 落盘后的检查点不得残留错位 evidence
    async def _run() -> None:
        db = Database(tmp_path / "r1_1_evidence.db")
        try:
            ckpt_prev = create_checkpoint(
                db,
                diary_id="diary-2026-10-01",
                parent_ckpt_id=None,
                diary_body_snapshot=step2_body,
                graph=stale_graph,
            )
            q_new = "放开异步消费并发，下游数据库会被瞬时写穿"
            stream_client = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n5",
                        "kind": "option",
                        "tag": "备选方案",
                        "icon": "⚡",
                        "label": "放开异步消费并发",
                        "parent_id": "n1",
                        "quote": q_new,
                    }
                ]
            )
            bundle = ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=stream_client)  # type: ignore[arg-type]
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-10-01",
                    "seq": 3,
                    "parent_ckpt_id": ckpt_prev["ckpt_id"],
                    "body": step3_body,
                    "prev_body": step2_body,
                    "current_graph": stale_graph,
                    "auto_checkpoint": True,
                }
            )
            evs = [ev async for ev in iter_thinking_stream_events(db, bundle, req)]
            saved = next(ev.data["checkpoint"] for ev in evs if ev.event == "checkpoint")
            for node in saved["graph"]["nodes"]:
                ev = node.get("evidence")
                if ev is not None:
                    assert step3_body[ev["start"] : ev["end"]] == ev["quote"]
            saved_by_id = {n["id"]: n for n in saved["graph"]["nodes"]}
            assert "evidence" not in saved_by_id["n1"]
            assert "evidence" not in saved_by_id["n2"]
            assert saved_by_id["n5"]["evidence"]["quote"] == q_new
        finally:
            db.close()

    asyncio.run(_run())


def test_r1_2_blocks_ungrounded_and_duplicate_pro_con_hallucinations(tmp_path):
    """BUG-299cb0-R1-2：增量推演拦截无合法原文 evidence 的 pro/con 幻觉卡及同父节点同名/近义重复卡。"""

    async def _run() -> None:
        db = Database(tmp_path / "r1_2_hallucination.db")
        try:
            body = (
                "为了解决高峰期的写入阻塞问题，我打算评估是否因为多进程并发导致数据库锁竞争加剧，"
                "进而放开异步消费并发，下游数据库会被瞬时写穿。如果不加限流直接考虑引入 Kafka 批量削峰。"
            )
            initial_graph = {
                "nodes": [
                    {
                        "id": "n1",
                        "kind": "issue",
                        "label": "数据库锁竞争与 Kafka 削峰方案",
                        "parent_id": None,
                    },
                    {
                        "id": "n2",
                        "kind": "option",
                        "label": "直接引入 Kafka 削峰",
                        "parent_id": "n1",
                        "evidence": {
                            "start": body.index("如果不加限流直接考虑引入 Kafka 批量削峰"),
                            "end": body.index("如果不加限流直接考虑引入 Kafka 批量削峰") + len("如果不加限流直接考虑引入 Kafka 批量削峰"),
                            "quote": "如果不加限流直接考虑引入 Kafka 批量削峰",
                        },
                    },
                ],
                "edges": [{"id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""}],
            }
            # 模拟 real_sglang 在 n2 下成对吐出无 evidence 幻觉卡 n3/n7 同名、n4/n8 近义，
            # 以及即便携带合法 evidence 的同父同名/近义重复卡 n9/n10，和一张合法非重复 con 卡 n11
            valid_con_quote = "下游数据库会被瞬时写穿"
            stream_client = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n3",
                        "kind": "pro",
                        "tag": "性能优势",
                        "icon": "⚡",
                        "label": "削峰效果明显",
                        "parent_id": "n2",
                        "quote": "削峰效果明显",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n4",
                        "kind": "con",
                        "tag": "风险评估",
                        "icon": "⚠️",
                        "label": "可能引入延迟瓶颈",
                        "parent_id": "n2",
                        "quote": "可能引入延迟瓶颈",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n7",
                        "kind": "pro",
                        "tag": "性能优势",
                        "icon": "⚡",
                        "label": "削峰效果明显",
                        "parent_id": "n2",
                        "quote": "削峰效果明显",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n8",
                        "kind": "con",
                        "tag": "风险评估",
                        "icon": "⚠️",
                        "label": "延迟瓶颈风险",
                        "parent_id": "n2",
                        "quote": "延迟瓶颈风险",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n11",
                        "kind": "con",
                        "tag": "风险评估",
                        "icon": "⚠️",
                        "label": "下游数据库可能被瞬时写穿",
                        "parent_id": "n2",
                        "quote": valid_con_quote,
                    },
                    {
                        "op": "upsert_node",
                        "id": "n12",
                        "kind": "con",
                        "tag": "风险评估",
                        "icon": "⚠️",
                        "label": "下游数据库瞬时写穿风险",
                        "parent_id": "n2",
                        "quote": valid_con_quote,
                    },
                    {
                        "op": "upsert_edge",
                        "id": "e_n2_n3",
                        "from": "n2",
                        "to": "n3",
                        "relation": "",
                    },
                    {
                        "op": "upsert_edge",
                        "id": "e_n2_n11",
                        "from": "n2",
                        "to": "n11",
                        "relation": "",
                    },
                ]
            )
            bundle = ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=stream_client)  # type: ignore[arg-type]
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r1-2",
                    "seq": 2,
                    "body": body,
                    "prev_body": "为了解决高峰期的写入阻塞问题，我打算评估是否因为多进程并发导致数据库锁竞争加剧，进而如果不加限流直接考虑引入 Kafka 批量削峰。",
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )
            evs = [ev async for ev in iter_thinking_stream_events(db, bundle, req)]
            ops = [ev.data["op"] for ev in evs if ev.event == "graph_op"]
            emitted_ids = [op["id"] for op in ops if op.get("op") == "upsert_node"]
            assert emitted_ids == ["n11"]
            assert all(op.get("to") != "n3" for op in ops if op.get("op") == "upsert_edge")
        finally:
            db.close()

    asyncio.run(_run())


def test_r1_3_new_root_checkpoint_archives_previous_active_chain_with_distinct_branch(tmp_path):
    """BUG-299cb0-R1-3：清空重置或全删重写创建 parent_ckpt_id=None 新根链时，归档旧活动链并分配独立 branch_name。"""
    from server.thinking_graph import create_checkpoint, list_checkpoints
    db = Database(tmp_path / "r1_3_orphan_roots.db")
    try:
        c1 = create_checkpoint(
            db,
            diary_id="diary-2026-10-01",
            parent_ckpt_id=None,
            diary_body_snapshot="第一版方案",
            graph={"nodes": [{"id": "n1", "kind": "issue", "label": "第一版方案", "parent_id": None}], "edges": []},
        )
        c2 = create_checkpoint(
            db,
            diary_id="diary-2026-10-01",
            parent_ckpt_id=c1["ckpt_id"],
            diary_body_snapshot="第一版方案迭代",
            graph={"nodes": [{"id": "n1", "kind": "issue", "label": "第一版方案迭代", "parent_id": None}], "edges": []},
        )
        assert c1["branch_name"] == "main"
        assert c2["branch_name"] == "main"

        # 清空重置或全删重写后再次从 parent_ckpt_id=None 开始新根链
        c3 = create_checkpoint(
            db,
            diary_id="diary-2026-10-01",
            parent_ckpt_id=None,
            diary_body_snapshot="第二版相反 PostgreSQL 方案",
            graph={"nodes": [{"id": "m1", "kind": "issue", "label": "PostgreSQL 方案", "parent_id": None}], "edges": []},
        )
        all_ckpts = list_checkpoints(db, "diary-2026-10-01")
        by_id = {c["ckpt_id"]: c for c in all_ckpts}
        assert by_id[c1["ckpt_id"]]["status"] == "archived"
        assert by_id[c2["ckpt_id"]]["status"] == "archived"
        assert by_id[c3["ckpt_id"]]["status"] == "active"
        assert c3["branch_name"] != "main"
        # 全库仅保留唯一活跃根节点
        active_roots = [c for c in all_ckpts if c["status"] == "active" and c["parent_ckpt_id"] is None]
        assert len(active_roots) == 1
        assert active_roots[0]["ckpt_id"] == c3["ckpt_id"]
    finally:
        db.close()


def test_r1_5_cold_start_pending_risk_polarity_and_same_paragraph_option_parent(tmp_path):
    """BUG-299cb0-R1-5：预设 2026-10-01 中「避免重启恢复阶段出现长达数秒的冷启动卡顿」不得反转为 pro，且 n6/n7/n8 应挂至 n2（SQLite）而非 n3（Redis）。"""
    cell1 = (
        "为了解决高并发下的状态同步延迟，我打算把核心缓存从 Redis 迁移到本地内存映射 SQLite 以降低跨进程通信开销。"
        "同时需要评估多进程并发写入下的锁竞争与持久化抖动问题。尤其是高峰期突发写入翻倍时的尾延迟表现。"
        "此外还需要验证异常断电后 WAL 日志的自动恢复能力，避免重启恢复阶段出现长达数秒的冷启动卡顿。"
    )
    cell2 = "我的判断是：优先采用集中式 Redis 集群加本地只读二级缓存的折中架构，放弃激进替换核心缓存的做法。"
    body = f"{cell1}\n\n{cell2}"

    async def _run() -> None:
        db = Database(tmp_path / "r1_5_polarity_parent.db")
        try:
            ops = [
                {
                    "op": "upsert_node",
                    "id": "n1",
                    "kind": "issue",
                    "tag": "架构选型",
                    "icon": "🧭",
                    "label": "缓存架构选型与风险评估",
                    "parent_id": None,
                    "quote": "为了解决高并发下的状态同步延迟",
                },
                {
                    "op": "upsert_node",
                    "id": "n2",
                    "kind": "option",
                    "tag": "备选方案",
                    "icon": "⚡",
                    "label": "迁移到 SQLite",
                    "parent_id": "n1",
                    "quote": "我打算把核心缓存从 Redis 迁移到本地内存映射 SQLite 以降低跨进程通信开销",
                },
                {
                    "op": "upsert_node",
                    "id": "n3",
                    "kind": "option",
                    "tag": "备选方案",
                    "icon": "🧱",
                    "label": "保留 Redis 集群",
                    "parent_id": "n1",
                    "quote": "优先采用集中式 Redis 集群加本地只读二级缓存的折中架构",
                },
                {
                    "op": "upsert_node",
                    "id": "n4",
                    "kind": "pro",
                    "tag": "性能优势",
                    "icon": "⚡",
                    "label": "跨进程开销低",
                    "parent_id": "n2",
                    "quote": "降低跨进程通信开销",
                },
                {
                    "op": "upsert_node",
                    "id": "n5",
                    "kind": "con",
                    "tag": "风险短板",
                    "icon": "⚠️",
                    "label": "锁竞争风险",
                    "parent_id": "n2",
                    "quote": "多进程并发写入下的锁竞争与持久化抖动问题",
                },
                {
                    "op": "upsert_node",
                    "id": "n6",
                    "kind": "pro",
                    "tag": "稳定性高",
                    "icon": "🛡️",
                    "label": "冷启动可控",
                    "parent_id": "n3",
                    "quote": "避免重启恢复阶段出现长达数秒的冷启动卡顿",
                },
                {
                    "op": "upsert_node",
                    "id": "n7",
                    "kind": "con",
                    "tag": "延迟瓶颈",
                    "icon": "⚠️",
                    "label": "尾延迟风险",
                    "parent_id": "n3",
                    "quote": "高峰期突发写入翻倍时的尾延迟表现",
                },
                {
                    "op": "upsert_node",
                    "id": "n8",
                    "kind": "fact",
                    "tag": "恢复能力",
                    "icon": "🔧",
                    "label": "WAL 恢复验证",
                    "parent_id": "n3",
                    "quote": "验证异常断电后 WAL 日志的自动恢复能力",
                },
                {"op": "upsert_edge", "id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""},
                {"op": "upsert_edge", "id": "e_n1_n3", "from": "n1", "to": "n3", "relation": ""},
                {"op": "upsert_edge", "id": "e_n2_n4", "from": "n2", "to": "n4", "relation": ""},
                {"op": "upsert_edge", "id": "e_n2_n5", "from": "n2", "to": "n5", "relation": ""},
                {"op": "upsert_edge", "id": "e_n3_n6", "from": "n3", "to": "n6", "relation": ""},
                {"op": "upsert_edge", "id": "e_n3_n7", "from": "n3", "to": "n7", "relation": ""},
                {"op": "upsert_edge", "id": "e_n3_n8", "from": "n3", "to": "n8", "relation": ""},
                # 对照：明确提及 Redis 专有名词的跨段卡片不得误改挂到 n2
                {
                    "op": "upsert_node",
                    "id": "n10",
                    "kind": "fact",
                    "tag": "集群约束",
                    "icon": "🧱",
                    "label": "Redis 集群运维成本高",
                    "parent_id": "n3",
                    "quote": "为了解决高并发下的状态同步延迟",
                },
                {"op": "upsert_edge", "id": "e_n3_n10", "from": "n3", "to": "n10", "relation": ""},
            ]
            bundle = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=_ScriptedStreamClient(ops),  # type: ignore[arg-type]
            )
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-10-01",
                    "seq": 1,
                    "body": body,
                    "prev_body": "",
                    "auto_checkpoint": True,
                }
            )
            evs = [ev async for ev in iter_thinking_stream_events(db, bundle, req)]
            ckpt = next(ev.data["checkpoint"] for ev in evs if ev.event == "checkpoint")
            by_id = {n["id"]: n for n in ckpt["graph"]["nodes"]}
            edges = ckpt["graph"]["edges"]

            # 1) n6 极性、标签与短标题不得被反转为「稳定性高 · 冷启动可控」pro
            assert by_id["n6"]["kind"] == "con"
            assert "可控" not in by_id["n6"]["label"]
            assert by_id["n6"]["tag"] != "稳定性高"

            # 2) n6/n7/n8 全部归属至同段落唯一 option n2（迁移到 SQLite），且边同步重写
            for nid in ("n6", "n7", "n8"):
                assert by_id[nid]["parent_id"] == "n2", f"{nid} expected parent n2, got {by_id[nid]['parent_id']}"
                assert any(e["from"] == "n2" and e["to"] == nid for e in edges)
                assert all(not (e["from"] == "n3" and e["to"] == nid) for e in edges)

            # 3) 明确提及 Redis 的对照卡保持挂在 n3
            assert by_id["n10"]["parent_id"] == "n3"
        finally:
            db.close()

    asyncio.run(_run())

    # 4) 负向对照：已证实的正向收益「既能防止一次性突发扫描污染热数据缓存池」不得误翻为 con
    from server.thinking_graph import parse_and_validate_graph_op

    pos_body = "采用 W-TinyLFU 替代传统 LRU，既能防止一次性突发扫描污染热数据缓存池。"
    pos_op = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "p1",
                "kind": "pro",
                "tag": "抗污染优势",
                "icon": "🛡️",
                "label": "防止突发扫描污染缓存",
                "parent_id": "n1",
                "quote": "既能防止一次性突发扫描污染热数据缓存池",
            },
            ensure_ascii=False,
        ),
        pos_body,
        existing_ghost_ids=set(),
    )
    assert pos_op is not None and pos_op["kind"] == "pro"


def test_r2_1_verbatim_duplicate_cell_skips_and_blocks_fabricated_conclusion(tmp_path):
    """BUG-299cb0-R2-1：跨格逐字重复无决策正文时，尾部与中间插入均零增量跳过；即便模型直吐捏造 conclusion 也被拦截。"""
    from server.thinking_graph import find_verbatim_duplicate_source_cell

    cell1 = (
        "核心议题：桌面端本地检索索引架构怎么选型？"
        "硬约束：常驻内存必须严格控制在 150MB 以内，且冷启动耗时不能超过 300 毫秒。"
        "候选方案：SQLite FTS5 部署简单零依赖，但复杂前缀检索偏慢。"
    )
    cell2 = (
        "补充约束：内存红线不能突破一百五十兆，冷启动时间必须压在零点三秒以下；"
        "并且优先选择零外部服务依赖方案。备选方案：Tantivy 独立引擎，吞吐高但常驻内存开销偏大。"
    )
    prev_body = f"{cell1}\n\n{cell2}"
    tail_dup_body = f"{cell1}\n\n{cell2}\n\n{cell1}"
    mid_dup_body = f"{cell1}\n\n{cell1}\n\n{cell2}"

    q1 = "SQLite FTS5 部署简单零依赖"
    initial_graph = {
        "nodes": [
            {
                "id": "n1",
                "kind": "issue",
                "tag": "架构选型",
                "label": "桌面端本地检索索引架构选型",
                "parent_id": None,
                "evidence": {"start": 5, "end": 20, "quote": "桌面端本地检索索引架构怎么选型"},
            },
            {
                "id": "n2",
                "kind": "option",
                "tag": "候选方案",
                "label": "SQLite FTS5 部署简单",
                "parent_id": "n1",
                "evidence": {
                    "start": cell1.index(q1),
                    "end": cell1.index(q1) + len(q1),
                    "quote": q1,
                },
            },
        ],
        "edges": [{"id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""}],
    }

    assert find_verbatim_duplicate_source_cell(prev_body, tail_dup_body, initial_graph) == (0, len(cell1))
    assert find_verbatim_duplicate_source_cell(prev_body, mid_dup_body, initial_graph) == (0, len(cell1))

    # 共享前缀（如均为「核心议题：」开头）的中间插入仍准确识别完整重复格
    sp_prev = "核心议题：方案一对比。\n\n核心议题：方案二补充。"
    sp_curr = "核心议题：方案一对比。\n\n核心议题：方案一对比。\n\n核心议题：方案二补充。"
    sp_graph = {
        "nodes": [
            {
                "id": "s1",
                "kind": "issue",
                "label": "方案一对比",
                "parent_id": None,
                "evidence": {"start": 5, "end": 10, "quote": "方案一对比"},
            }
        ],
        "edges": [],
    }
    assert find_verbatim_duplicate_source_cell(sp_prev, sp_curr, sp_graph) == (0, len("核心议题：方案一对比。"))

    # 单句重复（非整格逐字重复）不得触发整格跳过
    sub_body = f"{prev_body}\n\n{q1}。"
    assert find_verbatim_duplicate_source_cell(prev_body, sub_body, initial_graph) is None

    async def _run() -> None:
        db = Database(tmp_path / "r2_1_verbatim_dup.db")
        try:
            hallucinating_client = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n6",
                        "kind": "conclusion",
                        "tag": "选型决策",
                        "icon": "💡",
                        "label": "选 SQLite FTS5 框架",
                        "parent_id": "n1",
                        "quote": q1,
                        "ai_review": "零依赖但前缀慢。",
                    },
                    {"op": "upsert_edge", "id": "e_n1_n6", "from": "n1", "to": "n6", "relation": ""},
                ]
            )
            bundle = ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=hallucinating_client)  # type: ignore[arg-type]

            # 1) 尾部与中间插入逐字重复格 → 快路径直接跳过，零 graph_op
            for seq, curr in ((3, tail_dup_body), (4, mid_dup_body)):
                req = ThinkingStreamRequest.model_validate(
                    {
                        "diary_id": f"d-r2-1-{seq}",
                        "seq": seq,
                        "body": curr,
                        "prev_body": prev_body,
                        "current_graph": initial_graph,
                        "auto_checkpoint": True,
                    }
                )
                evs = [ev async for ev in iter_thinking_stream_events(db, bundle, req)]
                assert [ev for ev in evs if ev.event == "graph_op"] == []
                done_ev = next(ev for ev in evs if ev.event == "done")
                assert done_ev.data["ops_count"] == 0

            # 2) 绕过整格快路径（例如 prev_body 为空或模型直吐 Redis Redlock 捏造 conclusion）仍须拦截
            redis_cell = (
                "核心议题：分布式锁选型？硬约束：不能出现脑裂导致重复扣款。"
                "候选方案：Redis Redlock 延迟低但依赖时钟同步；etcd 租约基于 Raft 强一致但吞吐偏低。"
            )
            redis_quote = "候选方案：Redis Redlock 延迟低但依赖时钟同步"
            redis_client = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n7",
                        "kind": "conclusion",
                        "tag": "选型决策",
                        "icon": "💡",
                        "label": "选择 Redis Redlock",
                        "parent_id": None,
                        "quote": redis_quote,
                        "ai_review": "延迟低但时钟敏感。",
                    }
                ]
            )
            redis_bundle = ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=redis_client)  # type: ignore[arg-type]
            redis_req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r2-1-redis",
                    "seq": 1,
                    "body": f"{redis_cell}\n\n{redis_cell}",
                    "prev_body": "",
                    "current_graph": {"nodes": [], "edges": []},
                    "auto_checkpoint": False,
                }
            )
            redis_evs = [ev async for ev in iter_thinking_stream_events(db, redis_bundle, redis_req)]
            assert all(
                not (ev.data["op"].get("op") == "upsert_node" and ev.data["op"].get("kind") == "conclusion")
                for ev in redis_evs
                if ev.event == "graph_op"
            )

            # 3) 负向对照：含有明确拍板措辞的选型结论不得被误拦截
            decided_body = "核心议题：本地检索引擎怎么选型？最终拍板：选择 SQLite FTS5 作为默认方案。"
            decided_client = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "c1",
                        "kind": "conclusion",
                        "tag": "选型决策",
                        "icon": "💡",
                        "label": "拍板 SQLite FTS5",
                        "parent_id": None,
                        "quote": "最终拍板：选择 SQLite FTS5 作为默认方案",
                        "ai_review": "零依赖但前缀检索偏慢。",
                    }
                ]
            )
            decided_bundle = ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=decided_client)  # type: ignore[arg-type]
            decided_req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r2-1-decided",
                    "seq": 1,
                    "body": decided_body,
                    "prev_body": "",
                    "current_graph": {"nodes": [], "edges": []},
                    "auto_checkpoint": False,
                }
            )
            decided_evs = [ev async for ev in iter_thinking_stream_events(db, decided_bundle, decided_req)]
            assert any(
                ev.data["op"].get("op") == "upsert_node" and ev.data["op"].get("kind") == "conclusion"
                for ev in decided_evs
                if ev.event == "graph_op"
            )
        finally:
            db.close()

    asyncio.run(_run())


def test_r2_3_reversal_conclusion_promotion_concession_polarity_and_refutation_edge(tmp_path):
    """BUG-299cb0-R2-3：180 度反转改判时，反驳论据挂到结论 A 并标推翻边，结论 B 升格为 conclusion，让步代价转为 con。"""
    cell1 = (
        "核心议题：订单写入存储架构怎么拍板？硬约束：不能丢失任何已支付订单。"
        "最终拍板结论 A：采用同步双写 Redis 加 MySQL 事务作为默认主方案，确保强一致性和零数据丢失。"
    )
    cell2 = (
        "推翻之前的结论 A！实测同步双写导致 P99 延迟飙升至 850ms，彻底否定并放弃同步双写 Redis 方案。"
        "最终改判相反结论 B：全面改用本地 WAL 异步落盘加定时批写队列，接受秒级最终一致性。"
    )
    body = f"{cell1}\n\n{cell2}"

    q_a = "采用同步双写 Redis 加 MySQL 事务作为默认主方案"
    initial_graph = {
        "nodes": [
            {
                "id": "n1",
                "kind": "issue",
                "tag": "架构选型",
                "label": "订单写入存储架构选型",
                "parent_id": None,
                "evidence": {"start": 5, "end": 18, "quote": "订单写入存储架构怎么拍板？"},
            },
            {
                "id": "n2",
                "kind": "conclusion",
                "tag": "最终决策",
                "label": "同步双写架构定稿",
                "parent_id": "n1",
                "evidence": {
                    "start": cell1.index(q_a),
                    "end": cell1.index(q_a) + len(q_a),
                    "quote": q_a,
                },
                "ai_review": "强一致性好但双写耗时高。",
            },
        ],
        "edges": [{"id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""}],
    }

    async def _run() -> None:
        db = Database(tmp_path / "r2_3_reversal.db")
        try:
            stream_client = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n4",
                        "kind": "con",
                        "tag": "性能风险",
                        "icon": "⚠️",
                        "label": "P99 延迟飙升",
                        "parent_id": "n1",
                        "quote": "推翻之前的结论 A！实测同步双写导致 P99 延迟飙升至 850ms",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n5",
                        "kind": "option",
                        "tag": "候选路线",
                        "icon": "🧭",
                        "label": "本地 WAL 异步落盘",
                        "parent_id": "n1",
                        "quote": "全面改用本地 WAL 异步落盘加定时批写队列",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n6",
                        "kind": "pro",
                        "tag": "一致性接受",
                        "icon": "✅",
                        "label": "秒级最终一致性",
                        "parent_id": "n5",
                        "quote": "接受秒级最终一致性",
                    },
                    {"op": "upsert_edge", "id": "e_n1_n4", "from": "n1", "to": "n4", "relation": ""},
                    {"op": "upsert_edge", "id": "e_n1_n5", "from": "n1", "to": "n5", "relation": ""},
                    {"op": "upsert_edge", "id": "e_n5_n6", "from": "n5", "to": "n6", "relation": ""},
                ]
            )
            bundle = ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=stream_client)  # type: ignore[arg-type]
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r2-3",
                    "seq": 2,
                    "body": body,
                    "prev_body": cell1,
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )
            evs = [ev async for ev in iter_thinking_stream_events(db, bundle, req)]
            ckpt = next(ev.data["checkpoint"] for ev in evs if ev.event == "checkpoint")
            by_id = {n["id"]: n for n in ckpt["graph"]["nodes"]}
            edges = ckpt["graph"]["edges"]

            # 1) 结论 B 升格为 conclusion 并附带 ai_review
            assert by_id["n5"]["kind"] == "conclusion"
            assert by_id["n5"]["tag"] == "改判决策"
            assert str(by_id["n5"].get("ai_review") or "").strip()

            # 2) 让步代价「接受秒级最终一致性」转为 con，不得为绿色 pro，且保留在 n5 下
            assert by_id["n6"]["kind"] == "con"
            assert by_id["n6"]["tag"] == "代价让步"
            assert by_id["n6"]["parent_id"] == "n5"

            # 3) 反驳论据 n4 挂到被推翻结论 n2 下，边 relation 非空体现推翻
            assert by_id["n4"]["parent_id"] == "n2"
            assert any(e["from"] == "n2" and e["to"] == "n4" and "推翻" in str(e.get("relation") or "") for e in edges)

            # 4) 原结论 n2 标记为「已被推翻」，且存在 n5 -> n2 的 reference_link 替代边
            assert by_id["n2"]["tag"] == "已被推翻"
            assert any(
                e["from"] == "n5"
                and e["to"] == "n2"
                and e.get("edge_kind") == "reference_link"
                and "替代" in str(e.get("relation") or "")
                for e in edges
            )

            # 5) 幂等校验：再次调用 build_conclusion_reversal_ops 产出空列表
            from server.thinking_graph import build_conclusion_reversal_ops

            assert build_conclusion_reversal_ops(body, ckpt["graph"], prev_node_ids={"n1", "n2"}) == []
        finally:
            db.close()

    asyncio.run(_run())

    # 6) 负向对照：对比场景中的普通方案 A 与强一致性/低延迟正向论据不得被误改
    from server.thinking_graph import parse_and_validate_graph_op

    cmp_body = "对比方案 A：同步双写 Redis 和方案 B：异步 WAL。新架构接受强一致性并显著降低延迟。"
    opt_a = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "oa",
                "kind": "option",
                "tag": "候选方案",
                "icon": "🧭",
                "label": "方案 A：同步双写 Redis",
                "parent_id": "n1",
                "quote": "方案 A：同步双写 Redis",
            },
            ensure_ascii=False,
        ),
        cmp_body,
        existing_ghost_ids=set(),
    )
    assert opt_a is not None and opt_a["kind"] == "option"

    pos_pro = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "pb",
                "kind": "pro",
                "tag": "性能优势",
                "icon": "⚡",
                "label": "显著降低延迟",
                "parent_id": "oa",
                "quote": "新架构接受强一致性并显著降低延迟",
            },
            ensure_ascii=False,
        ),
        cmp_body,
        existing_ghost_ids=set(),
    )
    assert pos_pro is not None and pos_pro["kind"] == "pro"


def test_r2_4_explicit_negative_drawback_pro_flipped_to_con():
    """BUG-299cb0-R2-4: 显式负面短板（「复杂前缀检索偏慢」等）不得归类为绿色正向 pro 或标注「性能优势」。"""
    from server.thinking_graph import parse_and_validate_graph_op

    body = (
        "核心议题：桌面端本地检索索引架构怎么选型？"
        "硬约束：常驻内存必须严格控制在 150MB 以内，且冷启动耗时不能超过 300 毫秒。"
        "候选方案：SQLite FTS5 部署简单零依赖，但复杂前缀检索偏慢。"
    )

    # 1) 真实模型复现：原样输出负面短板却顶着 pro + 性能优势
    n3_op = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n3",
                "kind": "pro",
                "tag": "性能优势",
                "icon": "⏱️",
                "label": "复杂前缀检索偏慢",
                "parent_id": "n2",
                "quote": "复杂前缀检索偏慢",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
    )
    assert n3_op is not None
    assert n3_op["kind"] == "con"
    assert n3_op["label"] == "复杂前缀检索偏慢"
    assert "优势" not in n3_op.get("tag", "")
    assert body[n3_op["evidence"]["start"] : n3_op["evidence"]["end"]] == "复杂前缀检索偏慢"

    # 2) 模型同时带转折词并反向改写 label 为正向词
    rewritten_op = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n3_rw",
                "kind": "pro",
                "tag": "性能优势",
                "icon": "⚡",
                "label": "前缀检索性能优异",
                "parent_id": "n2",
                "quote": "但复杂前缀检索偏慢",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
    )
    assert rewritten_op is not None
    assert rewritten_op["kind"] == "con"
    assert "优异" not in rewritten_op["label"]
    assert "优势" not in rewritten_op.get("tag", "")

    # 3) 复合转折句但标题直指负面短板（含前半分句带显式正向词的场景）
    mixed_body = "新方案加速了常规查询，但复杂前缀检索偏慢。"
    for cid, q, lbl in (
        ("m1", "SQLite FTS5 部署简单零依赖，但复杂前缀检索偏慢", "复杂前缀检索偏慢"),
        ("m2", "常驻内存开销偏大", "常驻内存开销偏大"),
        ("m3", "不支持通配符查询", "不支持通配符查询"),
        ("m4", "部署复杂且维护繁琐", "部署复杂且维护繁琐"),
    ):
        src = body if cid == "m1" else q
        op = parse_and_validate_graph_op(
            json.dumps(
                {
                    "op": "upsert_node",
                    "id": cid,
                    "kind": "pro",
                    "tag": "性能优势",
                    "icon": "⚡",
                    "label": lbl,
                    "parent_id": "n2",
                    "quote": q,
                },
                ensure_ascii=False,
            ),
            src,
            existing_ghost_ids=set(),
        )
        assert op is not None
        assert op["kind"] == "con", f"{cid} should flip to con, got {op}"
        assert "优势" not in op.get("tag", "")

    mixed_neg_op = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "m5",
                "kind": "pro",
                "tag": "性能优势",
                "icon": "⚡",
                "label": "复杂前缀检索偏慢",
                "parent_id": "n2",
                "quote": "加速了常规查询，但复杂前缀检索偏慢",
            },
            ensure_ascii=False,
        ),
        mixed_body,
        existing_ghost_ids=set(),
    )
    assert mixed_neg_op is not None
    assert mixed_neg_op["kind"] == "con"

    # 4) 负向对照：正面优势、转折前正面标题、否定/修复后的短板词不得误翻为 con
    positive_cases = [
        (body, "SQLite FTS5 部署简单零依赖", "部署简单零依赖", "部署优势"),
        (body, "SQLite FTS5 部署简单零依赖，但复杂前缀检索偏慢", "部署简单零依赖", "部署优势"),
        ("虽然冷启动偏慢，但大幅降低了高峰期尾延迟。", "虽然冷启动偏慢，但大幅降低了高峰期尾延迟", "降低高峰期尾延迟", "性能优势"),
        ("新索引让复杂前缀检索不再偏慢。", "复杂前缀检索不再偏慢", "复杂前缀检索不再偏慢", "性能优势"),
        ("本次优化解决复杂前缀检索偏慢问题。", "解决复杂前缀检索偏慢问题", "解决复杂前缀检索偏慢问题", "性能优势"),
        ("备选方案：Tantivy 独立引擎，吞吐高但常驻内存开销偏大。", "吞吐高但常驻内存开销偏大", "吞吐高", "性能优势"),
        ("优先选择零外部服务依赖方案。", "优先选择零外部服务依赖方案", "零外部服务依赖", "零依赖"),
    ]
    for idx, (src, q, lbl, tg) in enumerate(positive_cases):
        op = parse_and_validate_graph_op(
            json.dumps(
                {
                    "op": "upsert_node",
                    "id": f"pos_{idx}",
                    "kind": "pro",
                    "tag": tg,
                    "icon": "⚡",
                    "label": lbl,
                    "parent_id": "n2",
                    "quote": q,
                },
                ensure_ascii=False,
            ),
            src,
            existing_ghost_ids=set(),
        )
        assert op is not None
        assert op["kind"] == "pro", f"pos_{idx} must stay pro, got {op}"


def test_r3_1_malformed_empty_dollar_mismatch_and_long_inequality(tmp_path):
    """BUG-299cb0-R3-1: 空公式 $ $ 与残缺公式不得错配出纯中文 formula 卡，空壳降级卡应过滤，合法超长不等式应完整提取。"""
    from server.thinking_graph import (
        extract_explicit_formula_candidates,
        parse_and_validate_graph_op,
    )

    body = (
        "晚饭后沿着小区外围走了二十分钟，路灯亮起来的时候感觉整个人慢下来了。\n\n"
        r"验证边界与异常公式：空公式 $ $、缺失分母的分式 $\frac{a}{}$、以及未闭合的根号与宏 $\sqrt{\frac{x + 1}{2}$，"
        r"另外检验超长连乘不等式 $\prod_{i=1}^{n} \left(1 + \frac{x_i^2}{\sqrt{\alpha_i^2 + \beta_i^2}}\right) "
        r"\ge \sum_{k=1}^{m} \frac{\ln(1 + k \cdot \gamma_k)}{\sqrt{k^2 + \epsilon_k}} + \frac{a_1 + a_2 + a_3 + a_4}{b_1 + b_2 + b_3 + b_4} \le \infty$。"
    )
    expected_long_latex = (
        r"\prod_{i=1}^{n} \left(1 + \frac{x_i^2}{\sqrt{\alpha_i^2 + \beta_i^2}}\right) "
        r"\ge \sum_{k=1}^{m} \frac{\ln(1 + k \cdot \gamma_k)}{\sqrt{k^2 + \epsilon_k}} + \frac{a_1 + a_2 + a_3 + a_4}{b_1 + b_2 + b_3 + b_4} \le \infty"
    )

    # 1) 纯中文 / 错配空定界符 / 空分母 / 未闭合花括号均不得通过 formula 清洗
    assert clean_latex_expression("、缺失分母的分式") == ""
    assert clean_latex_expression("$、缺失分母的分式$") == ""
    assert clean_latex_expression(r"$ $、缺失分母的分式 $\frac{a}{}$") == ""
    assert clean_latex_expression(r"\frac{a}{}") == ""
    assert clean_latex_expression(r"\frac{}{b}") == ""
    assert clean_latex_expression(r"\sqrt{}") == ""
    assert clean_latex_expression(r"\sqrt{\frac{x + 1}{2}") == ""

    # 2) 正文显式公式提取：跳过 $ $、残缺 \frac{a}{} 和未闭合 \sqrt{\frac{x+1}{2}，且不吞掉后面的合法长连乘不等式
    cands = extract_explicit_formula_candidates(body)
    assert len(cands) == 1
    assert cands[0]["latex"] == expected_long_latex
    assert body[cands[0]["clause_start"] : cands[0]["clause_end"]].find(r"\prod_{i=1}^{n}") >= 0

    # 3) 模型误吐纯中文 latex 的 n3（带「公式问题」tag）必须降级为 fact，且绝不能借 allow_single_fallback 抢占后文长不等式
    claimed: set[tuple[int, int]] = set()
    n3 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n3",
                "kind": "formula",
                "tag": "公式问题",
                "icon": "⚠️",
                "label": "空公式与分式缺失",
                "parent_id": "n2",
                "quote": r"空公式 $ $、缺失分母的分式 $\frac{a}{}$",
                "latex": "、缺失分母的分式",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
        claimed_formula_spans=claimed,
    )
    assert n3 is not None
    assert n3["kind"] == "fact"
    assert not n3.get("latex")
    assert not claimed

    # 4) n4 未闭合根号且无原始 quote：禁止保持 formula，若恢复证据则降级为有据 fact（绝不产出无 evidence/note/latex 空壳卡）
    n4 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n4",
                "kind": "formula",
                "tag": "根号闭合",
                "icon": "⚠️",
                "label": "未闭合的根号与宏",
                "parent_id": "n2",
                "quote": None,
                "latex": r"\sqrt{\frac{x + 1}{2}",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
        claimed_formula_spans=claimed,
    )
    if n4 is not None:
        assert n4["kind"] == "fact"
        assert not n4.get("latex")
        ev4 = n4.get("evidence")
        assert isinstance(ev4, dict) and body[ev4["start"] : ev4["end"]] == ev4["quote"]

    # 无 evidence/note 且标签在正文无词法依据的空公式卡必须直接过滤
    n4_shell = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n4_shell",
                "kind": "formula",
                "tag": "异常式",
                "icon": "⚠️",
                "label": "完全无关的空壳式",
                "parent_id": "n2",
                "quote": None,
                "latex": r"\sqrt{\frac{x + 1}{2}",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
        claimed_formula_spans=claimed,
    )
    assert n4_shell is None

    # 5) 整轮流中模型漏掉合法超长连乘不等式时，后置兜底应补出可渲染的 formula 节点
    async def _run() -> None:
        db = Database(tmp_path / "r3_1_long_formula.db")
        try:
            bundle = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=_ScriptedStreamClient(
                    [
                        {
                            "op": "upsert_node",
                            "id": "n2",
                            "kind": "issue",
                            "tag": "数学验证",
                            "icon": "🧮",
                            "label": "数学表达式边界验证",
                            "parent_id": None,
                            "quote": "验证边界与异常公式",
                        },
                        {
                            "op": "upsert_node",
                            "id": "n3",
                            "kind": "formula",
                            "tag": "公式问题",
                            "icon": "⚠️",
                            "label": "空公式与分式缺失",
                            "parent_id": "n2",
                            "quote": r"空公式 $ $、缺失分母的分式 $\frac{a}{}$",
                            "latex": "、缺失分母的分式",
                        },
                        {
                            "op": "upsert_node",
                            "id": "n4",
                            "kind": "formula",
                            "tag": "根号闭合",
                            "icon": "⚠️",
                            "label": "未闭合的根号与宏",
                            "parent_id": "n2",
                            "quote": None,
                            "latex": r"\sqrt{\frac{x + 1}{2}",
                        },
                    ]
                ),  # type: ignore[arg-type]
            )
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-10-06",
                    "seq": 2,
                    "body": body,
                    "prev_body": "晚饭后沿着小区外围走了二十分钟，路灯亮起来的时候感觉整个人慢下来了。",
                    "auto_checkpoint": True,
                }
            )
            evs = [ev async for ev in iter_thinking_stream_events(db, bundle, req)]
            ckpt = next(ev.data["checkpoint"] for ev in evs if ev.event == "checkpoint")
            nodes = ckpt["graph"]["nodes"]
            by_id = {n["id"]: n for n in nodes}

            assert by_id["n3"]["kind"] == "fact"
            assert not by_id["n3"].get("latex")
            if "n4" in by_id:
                assert by_id["n4"]["kind"] == "fact"
                assert not by_id["n4"].get("latex")
                assert by_id["n4"].get("evidence") is not None
            formula_nodes = [n for n in nodes if n.get("kind") == "formula"]
            assert len(formula_nodes) == 1
            assert formula_nodes[0]["latex"] == expected_long_latex
            ev = formula_nodes[0]["evidence"]
            assert body[ev["start"] : ev["end"]] == ev["quote"]
        finally:
            db.close()

    asyncio.run(_run())


def test_r3_2_truncated_symbol_formula_backfill_empty_shell_and_ai_review():
    """BUG-299cb0-R3-2: 孤立单符号 latex（T_{p99}/d_k）须回填完整公式，空壳降级卡应过滤，ai_review 不得泄漏 $ $。"""
    from server.thinking_graph import (
        _normalize_node_dict,
        apply_graph_op,
        parse_and_validate_graph_op,
    )

    body = (
        r"推导 Transformer 注意力方差与延迟上界：当单头维度满足 $d_k \ge \frac{64 \cdot \ln(n)}{\epsilon^2}$ "
        r"且缩放因子 $\gamma = \sqrt{\frac{1}{d_k}}$ 时，总尾延迟满足 "
        r"$T_{p99} \le \frac{L^2 \cdot d_h}{\sqrt{B \cdot \eta}} + \sqrt{\frac{2 \sigma^2}{k}} \le 12.5\text{ ms}$。"
    )
    claimed: set[tuple[int, int]] = set()
    n7 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n7",
                "kind": "formula",
                "tag": "延迟上界",
                "icon": "⏱️",
                "label": "总尾延迟上界",
                "parent_id": "n6",
                "quote": "总尾延迟满足",
                "latex": "T_{p99}",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
        claimed_formula_spans=claimed,
    )
    n8 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n8",
                "kind": "formula",
                "tag": "方差条件",
                "icon": "∑",
                "label": "方差与延迟条件",
                "parent_id": "n6",
                "quote": "当单头维度满足",
                "latex": "d_k",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
        claimed_formula_spans=claimed,
    )
    n9 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n9",
                "kind": "formula",
                "tag": "延迟限制",
                "icon": "📊",
                "label": "延迟上界限制",
                "parent_id": "n6",
                "quote": None,
                "latex": "",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
        claimed_formula_spans=claimed,
    )
    n10 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n10",
                "kind": "conclusion",
                "tag": "推导结论",
                "icon": "💡",
                "label": "注意力方差与延迟关系",
                "parent_id": "n6",
                "quote": "推导 Transformer 注意力方差与延迟上界",
                "ai_review": "抓住了延迟与维度的数学关联，但未明确验证 $d_k $ 与 $ $ 的实际应用边界，可能导致模型设计时的维度选择失当。",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
    )

    assert n7 is not None and n7["kind"] == "formula"
    assert n7["latex"] == r"T_{p99} \le \frac{L^2 \cdot d_h}{\sqrt{B \cdot \eta}} + \sqrt{\frac{2 \sigma^2}{k}} \le 12.5\text{ ms}"
    assert n8 is not None and n8["kind"] == "formula"
    assert n8["latex"] == r"d_k \ge \frac{64 \cdot \ln(n)}{\epsilon^2}"
    if n9 is not None:
        assert n9["kind"] == "fact"
        assert not n9.get("latex")
        ev9 = n9.get("evidence")
        assert isinstance(ev9, dict) and body[ev9["start"] : ev9["end"]] == ev9["quote"]
    n9_shell = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n9_shell",
                "kind": "formula",
                "tag": "占位限制",
                "icon": "📊",
                "label": "完全无关占位描述",
                "parent_id": "n6",
                "quote": None,
                "latex": "",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
        claimed_formula_spans=claimed,
    )
    assert n9_shell is None
    assert n10 is not None
    assert "$ $" not in n10["ai_review"]
    assert "$" not in n10["ai_review"]
    assert "d_k" in n10["ai_review"]
    assert "与 的" not in n10["ai_review"]

    # 读库规范化与 apply_graph_op 也应清洗历史遗留 ai_review 中的破损 $ $；合法货币金额 $100 原样保留
    norm_node = _normalize_node_dict(
        {
            "id": "old_c",
            "kind": "conclusion",
            "label": "旧结论",
            "parent_id": None,
            "ai_review": "成本约 $100，但未验证 $ $ 与 $d_k $ 的边界。",
        }
    )
    assert norm_node is not None
    assert "$100" in norm_node["ai_review"]
    assert "$ $" not in norm_node["ai_review"]
    assert "d_k" in norm_node["ai_review"]

    applied = apply_graph_op(
        {"nodes": [], "edges": []},
        {
            "op": "upsert_node",
            "id": "c_money",
            "kind": "conclusion",
            "label": "预算判断",
            "parent_id": None,
            "ai_review": "预算约 $100，但缺乏 $ $ 对照。",
        },
    )
    assert "$100" in applied["nodes"][0]["ai_review"]
    assert "$ $" not in applied["nodes"][0]["ai_review"]

    # 负向对照：正文中无更完整公式时，单符号 latex 保持原样不误删
    bare = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "sym_only",
                "kind": "formula",
                "tag": "维度记号",
                "icon": "∑",
                "label": "单头维度符号",
                "parent_id": None,
                "quote": "单头维度记作 d_k",
                "latex": "d_k",
            },
            ensure_ascii=False,
        ),
        "单头维度记作 d_k。",
        existing_ghost_ids=set(),
    )
    assert bare is not None and bare["kind"] == "formula" and bare["latex"] == "d_k"


def test_r3_3_heterogeneous_first_turn_splits_daily_raft_and_kv_cache_into_forest(tmp_path):
    """BUG-299cb0-R3-3: 首轮全量推演把日常随笔、Raft 故障与 KV Cache 显存公式强并单根时，须拆为并列多根森林。"""
    from server.thinking_graph import build_prefix_aligned_messages

    cell1 = "傍晚沿着河边慢慢散步，风里有一点秋天的凉意，天边云层泛着淡橘色。什么都不想，只是听着脚步声和远处水声放空一会儿，整个人轻松了很多。"
    cell2 = (
        "生产环境 Raft 共识组在跨机房链路抖动后出现双主短暂并存：Follower 因心跳超时发起新一轮选举，"
        "但旧 Leader 的租约检查依赖本地单调时钟未扣除 GC STW 停顿，导致 Split-Brain 窗口期产生脏读。"
        "建议将 ReadIndex 强一致校验改为强制走多数派心跳确认，或引入物理时钟漂移上界绑定租约撤销。"
    )
    cell3 = (
        r"推导大模型推理时的 KV Cache 显存占用上限：当序列长度满足 "
        r"$L \le \sqrt{\frac{2 M_{kv}}{d_h \cdot n_{layers}}}$ 且缩放因子 $\alpha = \frac{1}{\sqrt{d_k}}$ 时，显存预算可控。"
    )
    body = f"{cell1}\n\n{cell2}\n\n{cell3}"

    msgs = build_prefix_aligned_messages([], current_body=body, current_graph={"nodes": [], "edges": []})
    assert "合成总根" in msgs[-1]["content"] or "严禁将日常随笔挂到技术" in msgs[-1]["content"]

    async def _run() -> None:
        db = Database(tmp_path / "r3_3_forest.db")
        try:
            bundle = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=_ScriptedStreamClient(
                    [
                        {
                            "op": "upsert_node",
                            "id": "n1",
                            "kind": "issue",
                            "tag": "复盘梳理",
                            "icon": "🔎",
                            "label": "复盘与梳理跨机房 Raft 与 KV Cache 显存计算",
                            "parent_id": None,
                            "quote": "生产环境 Raft 共识组在跨机房链路抖动后出现双主短暂并存",
                        },
                        {
                            "op": "upsert_node",
                            "id": "n2",
                            "kind": "fact",
                            "tag": "日常随笔",
                            "icon": "🌿",
                            "label": "傍晚散步感受",
                            "parent_id": "n1",
                            "quote": "傍晚沿着河边慢慢散步，风里有一点秋天的凉意",
                        },
                        {
                            "op": "upsert_node",
                            "id": "n3",
                            "kind": "fact",
                            "tag": "问题现象",
                            "icon": "⚠️",
                            "label": "Raft 双主短暂并存",
                            "parent_id": "n1",
                            "quote": "出现双主短暂并存",
                        },
                        {
                            "op": "upsert_node",
                            "id": "n4",
                            "kind": "fact",
                            "tag": "机制分析",
                            "icon": "🧩",
                            "label": "Split-Brain 原因分析",
                            "parent_id": "n1",
                            "quote": "但旧 Leader 的租约检查依赖本地单调时钟未扣除 GC STW 停顿",
                        },
                        {
                            "op": "upsert_node",
                            "id": "n5",
                            "kind": "formula",
                            "tag": "显存推导",
                            "icon": "∑",
                            "label": "KV Cache 显存计算公式",
                            "parent_id": "n1",
                            "quote": "当序列长度满足",
                            "latex": r"L \le \sqrt{\frac{2 M_{kv}}{d_h \cdot n_{layers}}}",
                        },
                        {
                            "op": "upsert_node",
                            "id": "n6",
                            "kind": "conclusion",
                            "tag": "解决方案",
                            "icon": "💡",
                            "label": "建议改进措施",
                            "parent_id": "n1",
                            "quote": "建议将 ReadIndex 强一致校验改为强制走多数派心跳确认",
                            "ai_review": "强一致心跳降低了脏读风险，但可能增加跨机房读延迟。",
                        },
                        {"op": "upsert_edge", "id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""},
                        {"op": "upsert_edge", "id": "e_n1_n3", "from": "n1", "to": "n3", "relation": ""},
                        {"op": "upsert_edge", "id": "e_n1_n4", "from": "n1", "to": "n4", "relation": ""},
                        {"op": "upsert_edge", "id": "e_n1_n5", "from": "n1", "to": "n5", "relation": ""},
                        {"op": "upsert_edge", "id": "e_n1_n6", "from": "n1", "to": "n6", "relation": ""},
                    ]
                ),  # type: ignore[arg-type]
            )
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-10-03",
                    "seq": 1,
                    "body": body,
                    "prev_body": "",
                    "auto_checkpoint": True,
                }
            )
            evs = [ev async for ev in iter_thinking_stream_events(db, bundle, req)]
            ckpt = next(ev.data["checkpoint"] for ev in evs if ev.event == "checkpoint")
            by_id = {n["id"]: n for n in ckpt["graph"]["nodes"]}
            edges = ckpt["graph"]["edges"]

            # 三个无关领域各自独立成根：日常随笔 n2、Raft 故障 n1、KV Cache 公式 n5
            assert by_id["n2"]["parent_id"] is None
            assert by_id["n5"]["parent_id"] is None
            assert by_id["n1"]["parent_id"] is None
            assert by_id["n3"]["parent_id"] == "n1"
            assert by_id["n4"]["parent_id"] == "n1"
            assert by_id["n6"]["parent_id"] == "n1"
            assert not any(e["from"] == "n1" and e["to"] == "n2" for e in edges)
            assert not any(e["from"] == "n1" and e["to"] == "n5" for e in edges)

            # 负向对照：同一主题跨多段（均讨论注意力机制与 d_k）不得强拆
            same_p1 = "Transformer 注意力机制需要解决长序列权重缩放问题。"
            same_p2 = r"当注意力头维度为 $d_k$ 时，缩放因子设为 $\gamma = \sqrt{\frac{1}{d_k}}$ 可稳定注意力梯度。"
            same_body = f"{same_p1}\n\n{same_p2}"
            same_bundle = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=_ScriptedStreamClient(
                    [
                        {
                            "op": "upsert_node",
                            "id": "a1",
                            "kind": "issue",
                            "tag": "注意力机制",
                            "icon": "🧠",
                            "label": "Transformer 注意力缩放推导",
                            "parent_id": None,
                            "quote": "Transformer 注意力机制需要解决长序列权重缩放问题",
                        },
                        {
                            "op": "upsert_node",
                            "id": "a2",
                            "kind": "formula",
                            "tag": "缩放因子",
                            "icon": "∑",
                            "label": "注意力缩放因子公式",
                            "parent_id": "a1",
                            "quote": r"缩放因子设为 $\gamma = \sqrt{\frac{1}{d_k}}$ 可稳定注意力梯度",
                            "latex": r"\gamma = \sqrt{\frac{1}{d_k}}",
                        },
                    ]
                ),  # type: ignore[arg-type]
            )
            same_req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-same-topic",
                    "seq": 1,
                    "body": same_body,
                    "prev_body": "",
                    "auto_checkpoint": True,
                }
            )
            same_evs = [ev async for ev in iter_thinking_stream_events(db, same_bundle, same_req)]
            same_ckpt = next(ev.data["checkpoint"] for ev in same_evs if ev.event == "checkpoint")
            same_by_id = {n["id"]: n for n in same_ckpt["graph"]["nodes"]}
            assert same_by_id["a2"]["parent_id"] == "a1"
        finally:
            db.close()

    asyncio.run(_run())


def test_r3_4_formula_restores_frac_units_and_strips_bare_when():
    """BUG-299cb0-R3-4: 恢复退化的 \\frac 与 \\text{ GB}，将裸英文 when 替换为数学分隔符 ; \\quad。"""
    import re
    from server.thinking_graph import parse_and_validate_graph_op

    # 1) clean_latex_expression 直接处理裸单位与裸英文连接词
    legacy_n6 = (
        r"L \le \sqrt{2 M_{kv}/(d_h \cdot n_{layers})} , "
        r"\alpha = 1/\sqrt{d_k} , "
        r"M_{total} = (2 b s h l)/1024^3 + \sqrt{d_k \cdot \epsilon} \le 48 GB"
    )
    cleaned_n6 = clean_latex_expression(legacy_n6)
    assert r"48\text{ GB}" in cleaned_n6
    assert re.search(r"48\s+GB\b", cleaned_n6) is None

    legacy_n7 = r"L = \lambda W, when \lambda < \mu (1 - \rho_0), W_q = \rho/(\mu - \lambda) + \sqrt{\sigma_s^2/(2n)}"
    cleaned_n7 = clean_latex_expression(legacy_n7)
    assert re.search(r"\bwhen\b", cleaned_n7) is None
    assert r"\quad" in cleaned_n7

    # 不误伤 \text{...} 内部、下标与变量序列
    assert clean_latex_expression(r"y = \text{when a and b is 48 GB}") == r"y = \text{when a and b is 48 GB}"
    assert clean_latex_expression(r"M_{when} = 2 b s h l") == r"M_{when} = 2 b s h l"
    assert r"12.5\text{ ms}" in clean_latex_expression(r"T_{p99} \le 12.5 ms")

    # 2) 2026-10-03 原文还原 \frac 与 \text{ GB}
    body_1003 = (
        r"推导 KV Cache 显存上界与注意力缩放因子："
        r"当序列长度满足 $L \le \sqrt{\frac{2 M_{kv}}{d_h \cdot n_{layers}}}$ 且缩放系数 "
        r"$\alpha = \frac{1}{\sqrt{d_k}}$ 时，总显存占用 "
        r"$M_{total} = \frac{2 b s h l}{1024^3} + \sqrt{d_k \cdot \epsilon} \le 48\text{ GB}$。"
    )
    op_n6 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n6",
                "kind": "formula",
                "tag": "显存推导",
                "icon": "∑",
                "label": "KV Cache 显存计算公式",
                "parent_id": "n1",
                "quote": r"当序列长度满足 $L \le \sqrt{\frac{2 M_{kv}}{d_h \cdot n_{layers}}}$",
                "latex": legacy_n6,
            },
            ensure_ascii=False,
        ),
        body_1003,
        existing_ghost_ids=set(),
    )
    assert op_n6 is not None and op_n6["kind"] == "formula"
    assert r"\frac{2 M_{kv}}{d_h \cdot n_{layers}}" in op_n6["latex"]
    assert r"\frac{1}{\sqrt{d_k}}" in op_n6["latex"]
    assert r"\frac{2 b s h l}{1024^3}" in op_n6["latex"]
    assert r"48\text{ GB}" in op_n6["latex"]
    assert r"; \quad" in op_n6["latex"]

    # 3) 2026-10-05 原文还原 \frac 并清除裸英文 when
    body_1005 = (
        r"吞吐与排队延迟推导：依据利特尔法则 $L = \lambda W$，"
        r"当到达率满足 $\lambda < \mu (1 - \rho_0)$ 时，"
        r"平均等待时间 $W_q = \frac{\rho}{\mu - \lambda} + \sqrt{\frac{\sigma_s^2}{2 n}}$。"
    )
    op_n7 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n7",
                "kind": "formula",
                "tag": "排队公式",
                "icon": "∑",
                "label": "吞吐与排队延迟推导",
                "parent_id": None,
                "quote": r"依据利特尔法则 $L = \lambda W$",
                "latex": legacy_n7,
            },
            ensure_ascii=False,
        ),
        body_1005,
        existing_ghost_ids=set(),
    )
    assert op_n7 is not None and op_n7["kind"] == "formula"
    assert r"\frac{\rho}{\mu - \lambda}" in op_n7["latex"]
    assert r"\frac{\sigma_s^2}{2 n}" in op_n7["latex"]
    assert re.search(r"\bwhen\b", op_n7["latex"]) is None
    assert r"; \quad" in op_n7["latex"]

    # 4) 负向对照：歧义斜杠、非等价公式、反向分式、手工编辑均不误改
    ambiguous = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "amb",
                "kind": "formula",
                "tag": "测试",
                "icon": "∑",
                "label": "歧义斜杠",
                "parent_id": None,
                "quote": r"公式 $\frac{a+b}{c}$",
                "latex": "a + b/c",
            },
            ensure_ascii=False,
        ),
        r"公式 $\frac{a+b}{c}$。",
        existing_ghost_ids=set(),
    )
    assert ambiguous is not None and ambiguous["latex"] == "a + b/c"

    diff_formula = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "diff",
                "kind": "formula",
                "tag": "测试",
                "icon": "∑",
                "label": "不同公式",
                "parent_id": None,
                "quote": r"公式 $\frac{a}{b}$",
                "latex": "x = y + 1",
            },
            ensure_ascii=False,
        ),
        r"公式 $\frac{a}{b}$。",
        existing_ghost_ids=set(),
    )
    assert diff_formula is not None and diff_formula["latex"] == "x = y + 1"

    swapped = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "swap",
                "kind": "formula",
                "tag": "测试",
                "icon": "∑",
                "label": "分子分母倒置",
                "parent_id": None,
                "quote": r"公式 $\frac{a}{b}$",
                "latex": "b/a",
            },
            ensure_ascii=False,
        ),
        r"公式 $\frac{a}{b}$。",
        existing_ghost_ids=set(),
    )
    assert swapped is not None and swapped["latex"] == "b/a"

    manual_edit = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "manual",
                "kind": "formula",
                "tag": "测试",
                "icon": "∑",
                "label": "手工编辑",
                "parent_id": None,
                "origin": "node_input",
                "quote": r"公式 $\frac{a}{b}$",
                "latex": "a/b",
            },
            ensure_ascii=False,
        ),
        r"公式 $\frac{a}{b}$。",
        existing_ghost_ids=set(),
    )
    assert manual_edit is not None and manual_edit["latex"] == "a/b"


def test_r3_6_daily_note_with_mild_reflection_stays_fact_not_issue():
    """BUG-299cb0-R3-6: 带轻微放松自省语气的纯生活随笔不得标为 issue，应降级为柔和独立 fact 卡片。"""
    from server.thinking_graph import parse_and_validate_graph_op

    daily_body = "晚饭后沿着小区外围走了二十分钟，路灯刚亮起，风有点凉。今天不想强迫自己做任何计划，觉得有时候慢下来放空反而更踏实，早点休息就好。"
    op_tagged = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n1",
                "kind": "issue",
                "tag": "日常随笔",
                "icon": "🌿",
                "label": "今晚的放松与复盘",
                "parent_id": None,
                "quote": daily_body,
            },
            ensure_ascii=False,
        ),
        daily_body,
        existing_ghost_ids=set(),
    )
    assert op_tagged is not None
    assert op_tagged["kind"] == "fact"
    assert op_tagged["tag"] == "日常随笔"
    assert op_tagged["icon"] == "🌿"
    assert op_tagged["parent_id"] is None

    # 即使模型没标 tag="日常随笔"，纯生活随笔段也不应成为 issue
    op_untagged = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n1b",
                "kind": "issue",
                "tag": "晚间散步",
                "icon": "🌙",
                "label": "夜晚放松散步",
                "parent_id": None,
                "quote": "晚饭后沿着小区外围走了二十分钟",
            },
            ensure_ascii=False,
        ),
        daily_body,
        existing_ghost_ids=set(),
    )
    assert op_untagged is not None
    assert op_untagged["kind"] == "fact"
    assert op_untagged["tag"] == "日常随笔"
    assert op_untagged["icon"] == "🌿"

    # 负向对照：包含真实计划、技术工作或人生抉择的段落保留 issue
    for text, quote in [
        ("晚饭后散步时我想制定明天的学习计划。", "晚饭后散步时我想制定明天的学习计划"),
        ("早上喝了杯咖啡，决定开始重构认证模块。", "决定开始重构认证模块"),
        ("我晚饭后散步，在想明天是不是该换一份工作，或者去读研？", "是不是该换一份工作，或者去读研"),
        (
            "今天状态挺好。开始做 Pensieve Demo 第一天，打算先把输入输出跑通，晚上再学习 SGLang 具体用法。",
            "开始做 Pensieve Demo 第一天",
        ),
    ]:
        kept = parse_and_validate_graph_op(
            json.dumps(
                {
                    "op": "upsert_node",
                    "id": "keep_issue",
                    "kind": "issue",
                    "tag": "今日主线",
                    "icon": "🎯",
                    "label": "主线议题",
                    "parent_id": None,
                    "quote": quote,
                },
                ensure_ascii=False,
            ),
            text,
            existing_ghost_ids=set(),
        )
        assert kept is not None and kept["kind"] == "issue", f"Should stay issue: {text}"


def test_r4_2_pure_emoji_quote_deleted_not_supported_and_reconciled():
    """BUG-299cb0-R4-2：纯 Emoji / 复合 ZWJ Emoji 引文被删去任一表情后，后端支撑度校验与词法对账均须判为失效。"""
    from server.thinking_graph import _is_body_quote_supported, reconcile_deletion_lexical

    emoji_line = "🚀👨‍💻🛠️✨👨‍👩‍👧‍👦"
    after_body = "🚀👨‍💻🛠️✨\n\n🏳️‍🌈👩‍🚀\n\n[P0] 核心约束：必须把首屏延迟压到 40ms 以下。"
    assert _is_body_quote_supported(after_body, emoji_line) is False
    assert _is_body_quote_supported(f"{emoji_line}\n\n{after_body}", emoji_line) is True
    assert _is_body_quote_supported("🚀 👨‍💻 🛠️ ✨ 👨‍👩‍👧‍👦", emoji_line) is True

    graph = {
        "nodes": [
            {
                "id": "n1",
                "kind": "issue",
                "label": "首屏延迟优化方案选型",
                "parent_id": None,
                "evidence": {"start": 0, "end": len(emoji_line), "quote": emoji_line},
            },
            {
                "id": "n2",
                "kind": "fact",
                "label": "首屏延迟约束",
                "parent_id": "n1",
                "evidence": {
                    "start": after_body.index("[P0]"),
                    "end": len(after_body),
                    "quote": "[P0] 核心约束：必须把首屏延迟压到 40ms 以下。",
                },
            },
        ],
        "edges": [{"id": "e12", "from": "n1", "to": "n2", "relation": ""}],
    }
    removed = reconcile_deletion_lexical(graph, raw_text=after_body, deleted_text="👨‍👩‍👧‍👦")
    assert "n1" in removed
    assert "n2" not in removed


def test_r4_3_emoji_and_bracket_constraints_suppress_tradeoff_hallucinations(tmp_path):
    """BUG-299cb0-R4-3：纯 ZWJ Emoji + 空白夹心格 + [P0]/[0, 1]/[2027] 约束句不得误判为 tradeoff_decision 或编造方案 A/B 与实时性牺牲。"""
    from server.thinking_graph import DecisionGateClient, parse_and_validate_graph_op

    emoji_line = "🚀👨‍💻🛠️✨👨‍👩‍👧‍👦"
    q_p0 = "[P0] 核心约束：必须把首屏延迟压到 40ms 以下。"
    q_state = "[0, 1] 状态机只允许从 0 单调递增到 1。"
    q_road = "[2027] 路线图保留多端离线同步接口。"
    body = f"{emoji_line}\n\n🏳️‍🌈👩‍🚀\n\n   \n\n\n\n{q_p0}\n{q_state}\n{q_road}"

    # 1) 0.6B 门控即使返回 tradeoff_decision (label_mass=0.9997)，因正文零方案对比信号，须纠偏为 free_reflection
    gate_client = DecisionGateClient()
    corrected = gate_client._parse_turn_response(
        {
            "answers": {
                "should_update": {"type": "yes_no", "probabilities": {"yes": 0.99, "no": 0.01}, "label_mass": 0.99},
                "thinking_move": {"type": "choice", "choice": "framing", "label_mass": 0.95},
                "complexity": {"type": "score", "score": 2.0, "probabilities": {"0": 0.0, "1": 0.1, "2": 0.8, "3": 0.1, "4": 0.0}, "label_mass": 0.9997},
                "need_rag": {"type": "yes_no", "probabilities": {"yes": 0.1, "no": 0.9}, "label_mass": 0.95},
                "topology": {"type": "choice", "choice": "tradeoff_decision", "label_mass": 0.9997},
            }
        },
        gate_ms=5.0,
        delta=body,
        full_body=body,
        prev_body="",
    )
    assert corrected.resolved_topology == "free_reflection"
    assert corrected.topology_source == "structural_heuristic"

    # 2) 服务层 _evaluate_gate_and_pre_reconcile 同样保护：自定义门控返回 tradeoff_decision 且无 option 节点时降级
    async def _run_service() -> None:
        from server.thinking_service import _evaluate_gate_and_pre_reconcile, _prepare_turn_snapshot

        db = Database(tmp_path / "r4_3.db")
        try:
            req = ThinkingStreamRequest.model_validate(
                {"diary_id": "d-r4-3", "seq": 1, "body": body, "prev_body": "", "auto_checkpoint": True}
            )
            snap = _prepare_turn_snapshot(db, req)
            bundle = ThinkingEngineBundle(
                gate_client=_StubGateClient(),  # type: ignore[arg-type]
                stream_client=_ScriptedStreamClient([]),  # type: ignore[arg-type]
            )
            gate, _pre, _trail = await _evaluate_gate_and_pre_reconcile(bundle, req, snap)
            assert gate.resolved_topology == "free_reflection"
            assert gate.topology_source == "structural_heuristic"

            # 已有 option 节点时保留 tradeoff_decision
            req_with_opt = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r4-3-opt",
                    "seq": 2,
                    "body": body,
                    "prev_body": "",
                    "current_graph": {
                        "nodes": [
                            {"id": "opt1", "kind": "option", "label": "已有备选方案", "parent_id": None}
                        ],
                        "edges": [],
                    },
                }
            )
            snap_opt = _prepare_turn_snapshot(db, req_with_opt)
            gate_opt, _pre2, _trail2 = await _evaluate_gate_and_pre_reconcile(bundle, req_with_opt, snap_opt)
            assert gate_opt.resolved_topology == "tradeoff_decision"
        finally:
            db.close()

    asyncio.run(_run_service())

    # 3) parse_and_validate_graph_op：拦截纯 Emoji 引文、无对比依据的「方案 A/B」编造以及无负面语义的「实时性牺牲」con 幻觉
    n1 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n1",
                "kind": "issue",
                "tag": "选型议题",
                "icon": "🧭",
                "label": "首屏延迟优化方案选型",
                "parent_id": None,
                "quote": emoji_line,
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
    )
    assert n1 is not None
    if "evidence" in n1:
        assert n1["evidence"]["quote"] != emoji_line
        assert "首屏延迟" in n1["evidence"]["quote"]
    assert "方案选型" not in n1["label"]

    n2 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n2",
                "kind": "option",
                "tag": "候选路线",
                "icon": "⚡",
                "label": "方案 A：直出推理",
                "parent_id": "n1",
                "quote": q_p0,
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
    )
    assert n2 is not None
    assert n2["kind"] == "fact"
    assert "方案 A" not in n2["label"]
    assert "直出推理" not in n2["label"]
    assert "候选" not in n2.get("tag", "")

    n3 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n3",
                "kind": "option",
                "tag": "候选路线",
                "icon": "🧠",
                "label": "方案 B：离线同步",
                "parent_id": "n1",
                "quote": q_road,
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
    )
    assert n3 is not None
    assert n3["kind"] == "fact"
    assert "方案 B" not in n3["label"]
    assert "候选" not in n3.get("tag", "")

    n4 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n4",
                "kind": "con",
                "tag": "质量短板",
                "icon": "⚠️",
                "label": "实时性牺牲",
                "parent_id": "n3",
                "quote": "状态机只允许从 0 单调递增到 1。",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
    )
    assert n4 is not None
    assert n4["kind"] == "fact"
    assert "实时性牺牲" not in n4["label"]
    assert "短板" not in n4.get("tag", "")

    # 4) 负向对照：真正包含方案对比与负面代价的正文不得误改
    real_body = "对比方案 A：直出推理 与 方案 B：离线同步，方案 B 存在实时性牺牲且延迟偏高。"
    real_opt = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "ro1",
                "kind": "option",
                "tag": "候选路线",
                "label": "方案 A：直出推理",
                "parent_id": None,
                "quote": "方案 A：直出推理",
            },
            ensure_ascii=False,
        ),
        real_body,
        existing_ghost_ids=set(),
    )
    real_con = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "rc1",
                "kind": "con",
                "tag": "质量短板",
                "label": "实时性牺牲",
                "parent_id": "ro1",
                "quote": "实时性牺牲且延迟偏高",
            },
            ensure_ascii=False,
        ),
        real_body,
        existing_ghost_ids=set(),
    )
    assert real_opt is not None and real_opt["kind"] == "option" and real_opt["label"] == "方案 A：直出推理"
    assert real_con is not None and real_con["kind"] == "con" and real_con["label"] == "实时性牺牲"


def test_r4_4_trimming_cell1_emoji_preserves_untouched_cell4_node_with_verbatim_evidence(tmp_path):
    """BUG-299cb0-R4-4：仅删改格 1 的 Emoji 与换行时，模型即使误发 remove_node(n4) 或在非删减轮误发 remove_node，均须保护仍被原文精确支撑的格 4 卡片 n4。"""

    async def _run() -> None:
        db = Database(tmp_path / "r4_4_protect_n4.db")
        try:
            b_prev = (
                "🚀👨‍👩‍👧‍👦🎉\n\n🏳️‍🌈\n🚀👨‍💻🛠️✨👨‍👩‍👧‍👦\n\n"
                "🏳️‍🌈👩‍🚀🧑‍🔬\n\n   \n\n\n\n   \n\n\n\n"
                "🚀👨‍💻 [P0] 核心约束：必须把首屏延迟压到 40ms 以下。\n"
                "👨‍👩‍👧‍👦 [0, 1] 状态机只允许从 0 单调递增到 1。\n"
                "✨ [2027] 路线图保留多端离线同步接口。"
            )
            b_curr = (
                "🧑‍🚀\n\n\n\n🚀✨\n\n"
                "   \n\n\n\n   \n\n\n\n"
                "🚀👨‍💻 [P0] 核心约束：必须把首屏延迟压到 40ms 以下。\n"
                "👨‍👩‍👧‍👦 [0, 1] 状态机只允许从 0 单调递增到 1。\n"
                "✨ [2027] 路线图保留多端离线同步接口。"
            )
            n4_quote = "状态机只允许从 0 单调递增到 1。"
            initial_graph = {
                "nodes": [
                    {
                        "id": "n1",
                        "kind": "issue",
                        "label": "首屏延迟优化方案选型",
                        "parent_id": None,
                        "evidence": {"start": 16, "end": 30, "quote": "🚀👨‍💻🛠️✨👨‍👩‍👧‍👦"},
                    },
                    {
                        "id": "n2",
                        "kind": "option",
                        "label": "方案 A：直出推理",
                        "parent_id": "n1",
                        "evidence": {"start": 63, "end": 91, "quote": "[P0] 核心约束：必须把首屏延迟压到 40ms 以下。"},
                    },
                    {
                        "id": "n3",
                        "kind": "option",
                        "label": "方案 B：离线同步",
                        "parent_id": "n1",
                        "evidence": {"start": 126, "end": 149, "quote": "✨ [2027] 路线图保留多端离线同步接口。"},
                    },
                    {
                        "id": "n4",
                        "kind": "con",
                        "label": "实时性牺牲",
                        "parent_id": "n3",
                        "evidence": {"start": 107, "end": 125, "quote": n4_quote},
                    },
                ],
                "edges": [
                    {"id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""},
                    {"id": "e_n1_n3", "from": "n1", "to": "n3", "relation": ""},
                    {"id": "e_n3_n4", "from": "n3", "to": "n4", "relation": ""},
                ],
            }
            stream_client = _ScriptedStreamClient(
                [
                    {"op": "remove_node", "id": "n1"},
                    {"op": "remove_node", "id": "n4"},
                ]
            )
            bundle = ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=stream_client)  # type: ignore[arg-type]
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-r4-4",
                    "seq": 2,
                    "body": b_curr,
                    "prev_body": b_prev,
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )
            evs = [ev async for ev in iter_thinking_stream_events(db, bundle, req)]
            removed_ids = [
                ev.data["op"]["id"]
                for ev in evs
                if ev.event == "graph_op" and ev.data["op"].get("op") == "remove_node"
            ]
            assert "n1" in removed_ids
            assert "n4" not in removed_ids
            ckpt = next(ev.data["checkpoint"] for ev in evs if ev.event == "checkpoint")
            nodes_by_id = {n["id"]: n for n in ckpt["graph"]["nodes"]}
            assert "n4" in nodes_by_id
            assert nodes_by_id["n4"]["evidence"] == {
                "start": b_curr.index(n4_quote),
                "end": b_curr.index(n4_quote) + len(n4_quote),
                "quote": n4_quote,
            }
            assert b_curr[nodes_by_id["n4"]["evidence"]["start"] : nodes_by_id["n4"]["evidence"]["end"]] == n4_quote

            # 非删减轮（仅尾部追加文字）模型也严禁发射 remove_node 删除任何存量卡片
            non_del_body = b_curr + "\n补充一条说明。"
            non_del_client = _ScriptedStreamClient([{"op": "remove_node", "id": "n2"}])
            non_del_bundle = ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=non_del_client)  # type: ignore[arg-type]
            non_del_req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-r4-4-nodel",
                    "seq": 3,
                    "body": non_del_body,
                    "prev_body": b_curr,
                    "current_graph": ckpt["graph"],
                    "auto_checkpoint": True,
                }
            )
            non_del_evs = [ev async for ev in iter_thinking_stream_events(db, non_del_bundle, non_del_req)]
            assert not any(
                ev.event == "graph_op" and ev.data["op"].get("op") == "remove_node"
                for ev in non_del_evs
            )
        finally:
            db.close()

    asyncio.run(_run())


def test_r4_5_stripping_leading_emoji_reanchors_quote_instead_of_clearing_evidence(tmp_path):
    """BUG-299cb0-R4-5：删去 [2027] 前导 Emoji 后须重锚 n3.evidence 至 [97, 118)，而非抹空 evidence 并跨刷新残留幽灵卡。"""
    from server.thinking_graph import create_checkpoint, realign_graph_evidence_offsets

    b_prev = (
        "🚀👨‍💻🛠️✨👨‍👩‍👧‍👦\n\n🏳️‍🌈👩‍🚀🧑‍🔬\n\n   \n\n\n\n   \n\n\n\n"
        "🚀👨‍💻 [P0] 核心约束：必须把首屏延迟压到 40ms 以下。\n"
        "👨‍👩‍👧‍👦 [0, 1] 状态机只允许从 0 单调递增到 1。\n"
        "✨ [2027] 路线图保留多端离线同步接口。"
    )
    b_curr = (
        "🚀👨‍💻🛠️✨👨‍👩‍👧‍👦\n\n🏳️‍🌈👩‍🚀🧑‍🔬\n\n   \n\n\n\n   \n\n\n\n"
        "[P0] 核心约束：必须把首屏延迟压到 40ms 以下。\n"
        "[0, 1] 状态机只允许从 0 单调递增到 1。\n"
        "[2027] 路线图保留多端离线同步接口。"
    )
    expected_q = "[2027] 路线图保留多端离线同步接口。"
    expected_s = b_curr.index(expected_q)
    expected_e = expected_s + len(expected_q)

    graph = {
        "nodes": [
            {
                "id": "n1",
                "kind": "issue",
                "label": "首屏延迟优化方案选型",
                "parent_id": None,
                "evidence": {"start": 0, "end": 14, "quote": "🚀👨‍💻🛠️✨👨‍👩‍👧‍👦"},
            },
            {
                "id": "n3",
                "kind": "option",
                "label": "方案 B：离线同步",
                "parent_id": "n1",
                "evidence": {"start": 110, "end": 133, "quote": "✨ [2027] 路线图保留多端离线同步接口。"},
            },
        ],
        "edges": [{"id": "e_n1_n3", "from": "n1", "to": "n3", "relation": ""}],
    }
    realigned = realign_graph_evidence_offsets(graph, b_curr)
    n3 = next(n for n in realigned["nodes"] if n["id"] == "n3")
    assert n3.get("evidence") == {"start": expected_s, "end": expected_e, "quote": expected_q}
    assert b_curr[expected_s:expected_e] == expected_q

    # 负向对照：纯 Emoji 引文在删去对应表情后仍须清除 evidence，严禁空匹配或误锚
    pure_emoji_graph = {
        "nodes": [
            {
                "id": "n_emoji",
                "kind": "fact",
                "label": "表情标记",
                "parent_id": None,
                "evidence": {"start": 0, "end": 14, "quote": "🚀👨‍💻🛠️✨👨‍👩‍👧‍👦"},
            }
        ],
        "edges": [],
    }
    realigned_pure = realign_graph_evidence_offsets(pure_emoji_graph, "[2027] 路线图保留多端离线同步接口。")
    assert "evidence" not in realigned_pure["nodes"][0]

    # 端到端流验证：Fast Path A 直接落盘重锚后的 n3.evidence，绝不保存 evidence=None 的幽灵卡
    async def _run() -> None:
        db = Database(tmp_path / "r4_5_reanchor.db")
        try:
            class _FailIfStreamed(_ScriptedStreamClient):
                async def stream_graph_ops(self, **_kwargs: Any):
                    raise AssertionError("纯删前导 Emoji 且重锚成功后不应唤醒主模型")
                    yield  # pragma: no cover

            bundle = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=_FailIfStreamed([]),  # type: ignore[arg-type]
            )
            ckpt_prev = create_checkpoint(
                db,
                diary_id="diary-r4-5",
                parent_ckpt_id=None,
                diary_body_snapshot=b_prev,
                graph=graph,
            )
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-r4-5",
                    "parent_ckpt_id": ckpt_prev["ckpt_id"],
                    "seq": 16,
                    "body": b_curr,
                    "prev_body": b_prev,
                    "current_graph": graph,
                    "auto_checkpoint": True,
                }
            )
            evs = [ev async for ev in iter_thinking_stream_events(db, bundle, req)]
            ckpt = next(ev.data["checkpoint"] for ev in evs if ev.event == "checkpoint")
            n3_saved = next(n for n in ckpt["graph"]["nodes"] if n["id"] == "n3")
            assert n3_saved["evidence"] == {"start": expected_s, "end": expected_e, "quote": expected_q}
        finally:
            db.close()

    asyncio.run(_run())


def test_bug_20a4e0_r1_1_modify_cell1_protects_untouched_cell2_cell3_cards(tmp_path):
    """BUG-20a4e0-R1-1：仅修改第 1 格正文时，未改动的第 2/3 格正文卡（含无 quote 但原文支撑强且与 deleted_text 无关的卡）必须完整保留。"""
    from server.thinking_graph import (
        ReconcileDecisionResult,
        collect_reconcile_candidate_nodes,
        create_checkpoint,
    )

    c1_old = "我们计划把核心订单服务从单体数据库迁移到多活分布式架构，但目前还没决定具体选型方案（TiDB 还是 CockroachDB）、跨机房延迟预算以及灰度回滚方案。"
    c1_new = "今天下午和运维同事喝咖啡聊了聊周末爬山的天气。"
    c2 = "我打算今年把团队的前端工程全面迁移到微前端架构，但是还没想清楚子应用通信隔离、构建产物共享依赖版本冲突，以及最重要的——怎么证明迁移后研发效率真的提升了？有哪些我忽略的盲点问题？"
    c3 = "如何量化评估迁移后的研发效率提升？我的评估方案是追踪构建耗时中位数下降 40%、PR 合并周期从 3 天降至 1 天，以及子应用独立发布频次翻倍。"
    prev_body = f"{c1_old}\n\n{c2}\n\n{c3}"
    new_body = f"{c1_new}\n\n{c2}\n\n{c3}"

    def _ev(body: str, quote: str) -> dict[str, Any]:
        s = body.index(quote)
        return {"start": s, "end": s + len(quote), "quote": quote, "source_type": "diary_body"}

    graph_prev = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "核心订单服务架构选型", "parent_id": None, "evidence": _ev(prev_body, "我们计划把核心订单服务从单体数据库迁移到多活分布式架构")},
            {"id": "n2", "kind": "option", "label": "CockroachDB 分布式数据库", "parent_id": "n1", "evidence": _ev(prev_body, "TiDB 还是 CockroachDB")},
            {"id": "n4", "kind": "pro", "label": "强一致性支持", "parent_id": "n2", "evidence": _ev(prev_body, "跨机房延迟预算以及灰度回滚方案")},
            {"id": "d_c763b2_1", "kind": "option", "label": "AWS Aurora全局数据库集群", "parent_id": "n1", "origin": "ai_diverged", "stage": "committed"},
            {"id": "d_c763b2_3", "kind": "option", "label": "自建 MySQL 分库分表过渡方案", "parent_id": "n1", "origin": "ai_diverged", "stage": "committed"},
            {"id": "n_manual_my4ph20r_886z", "kind": "fact", "label": "云厂商锁态风险提示", "parent_id": "n1", "origin": "node_input", "stage": "committed"},
            {"id": "n1_t1", "kind": "issue", "label": "前端工程微前端架构选型", "parent_id": None, "evidence": _ev(prev_body, "我打算今年把团队的前端工程全面迁移到微前端架构")},
            {"id": "n2_t2", "kind": "option", "label": "微前端架构迁移", "parent_id": "n1_t1", "evidence": _ev(prev_body, "但是还没想清楚子应用通信隔离、构建产物共享依赖版本冲突")},
            {"id": "n3", "kind": "ghost_question", "label": "迁移后效率提升证明", "parent_id": "n2_t2", "insert_skeleton": "关于「迁移后效率提升证明」，我的判断是："},
            {"id": "n6", "kind": "fact", "label": "构建耗时中位数下降 40%", "parent_id": "n2_t2"},
            {"id": "n7", "kind": "fact", "label": "PR 合并周期缩短至 1 天", "parent_id": "n2_t2", "evidence": _ev(prev_body, "PR 合并周期从 3 天降至 1 天")},
            {"id": "n8", "kind": "fact", "label": "子应用独立发布频次翻倍", "parent_id": "n2_t2"},
        ],
        "edges": [
            {"id": "e1", "from": "n1", "to": "n2", "relation": ""},
            {"id": "e2", "from": "n2", "to": "n4", "relation": ""},
            {"id": "e3", "from": "n1", "to": "d_c763b2_1", "relation": ""},
            {"id": "e4", "from": "n1", "to": "d_c763b2_3", "relation": ""},
            {"id": "e5", "from": "n1", "to": "n_manual_my4ph20r_886z", "relation": ""},
            {"id": "e6", "from": "n1_t1", "to": "n2_t2", "relation": ""},
            {"id": "e7", "from": "n2_t2", "to": "n3", "relation": ""},
            {"id": "e8", "from": "n2_t2", "to": "n6", "relation": ""},
            {"id": "e9", "from": "n2_t2", "to": "n7", "relation": ""},
            {"id": "e10", "from": "n2_t2", "to": "n8", "relation": ""},
        ],
    }

    # 第 1 格剪枝后传入后端的 9 卡快照（3 张非正文提升为 root，第 2/3 格 6 卡完好）
    graph_after_cell1_prune = {
        "nodes": [
            {"id": "d_c763b2_1", "kind": "option", "label": "AWS Aurora全局数据库集群", "parent_id": None, "origin": "ai_diverged", "stage": "committed"},
            {"id": "d_c763b2_3", "kind": "option", "label": "自建 MySQL 分库分表过渡方案", "parent_id": None, "origin": "ai_diverged", "stage": "committed"},
            {"id": "n_manual_my4ph20r_886z", "kind": "fact", "label": "云厂商锁态风险提示", "parent_id": None, "origin": "node_input", "stage": "committed"},
            {"id": "n1_t1", "kind": "issue", "label": "前端工程微前端架构选型", "parent_id": None, "evidence": _ev(new_body, "我打算今年把团队的前端工程全面迁移到微前端架构")},
            {"id": "n2_t2", "kind": "option", "label": "微前端架构迁移", "parent_id": "n1_t1", "evidence": _ev(new_body, "但是还没想清楚子应用通信隔离、构建产物共享依赖版本冲突")},
            {"id": "n3", "kind": "ghost_question", "label": "迁移后效率提升证明", "parent_id": "n2_t2", "insert_skeleton": "关于「迁移后效率提升证明」，我的判断是："},
            {"id": "n6", "kind": "fact", "label": "构建耗时中位数下降 40%", "parent_id": "n2_t2"},
            {"id": "n7", "kind": "fact", "label": "PR 合并周期缩短至 1 天", "parent_id": "n2_t2", "evidence": _ev(new_body, "PR 合并周期从 3 天降至 1 天")},
            {"id": "n8", "kind": "fact", "label": "子应用独立发布频次翻倍", "parent_id": "n2_t2"},
        ],
        "edges": [
            {"id": "e6", "from": "n1_t1", "to": "n2_t2", "relation": ""},
            {"id": "e7", "from": "n2_t2", "to": "n3", "relation": ""},
            {"id": "e8", "from": "n2_t2", "to": "n6", "relation": ""},
            {"id": "e9", "from": "n2_t2", "to": "n7", "relation": ""},
            {"id": "e10", "from": "n2_t2", "to": "n8", "relation": ""},
        ],
    }

    # 1) collect_reconcile_candidate_nodes 传入 deleted_text 后，无 quote 但原文完整支撑且与第 1 格删除段无关的 n6/n8 不得送入待删候选
    cands = collect_reconcile_candidate_nodes(
        graph_after_cell1_prune,
        new_body,
        deleted_text=c1_old,
    )
    assert [n["id"] for n in cands] == []

    # 2) 即使敌对门控硬返回第 2/3 格节点（含 verbatim 的 n1_t1/n2_t2/n7 与无 quote 的 n6/n8），服务端 pre_reconcile_result 也绝不删除它们
    class _HostileGateClient(_StubGateClient):
        async def reconcile_deletion_candidates(self, **_kwargs: Any) -> ReconcileDecisionResult:
            return ReconcileDecisionResult(
                remove_node_ids=["n1_t1", "n2_t2", "n6", "n7", "n8"],
                reconcile_ms=5.0,
                checked_count=5,
                source="decision_gate",
            )

    async def _run() -> None:
        db = Database(tmp_path / "r1_1_modify_cell1.db")
        try:
            ckpt_prev = create_checkpoint(
                db,
                diary_id="diary-r1-1",
                parent_ckpt_id=None,
                diary_body_snapshot=prev_body,
                graph=graph_prev,
            )
            bundle = ThinkingEngineBundle(
                gate_client=_HostileGateClient(),
                stream_client=_ScriptedStreamClient([]),  # type: ignore[arg-type]
            )
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-r1-1",
                    "parent_ckpt_id": ckpt_prev["ckpt_id"],
                    "seq": 9,
                    "body": new_body,
                    "prev_body": prev_body,
                    "current_graph": graph_after_cell1_prune,
                    "auto_checkpoint": True,
                }
            )
            evs = [ev async for ev in iter_thinking_stream_events(db, bundle, req)]
            ckpt = next(ev.data["checkpoint"] for ev in evs if ev.event == "checkpoint")
            saved_ids = {n["id"] for n in ckpt["graph"]["nodes"]}
            expected_ids = {
                "d_c763b2_1",
                "d_c763b2_3",
                "n_manual_my4ph20r_886z",
                "n1_t1",
                "n2_t2",
                "n3",
                "n6",
                "n7",
                "n8",
            }
            assert expected_ids.issubset(saved_ids), f"missing untouched cards: {expected_ids - saved_ids}"
            assert len(ckpt["graph"]["edges"]) >= 5
        finally:
            db.close()

    asyncio.run(_run())


def test_bug_20a4e0_r1_2_ghost_skeleton_bare_question_normalized_blocked_and_promoted(tmp_path):
    """BUG-20a4e0-R1-2：裸疑问句 insert_skeleton 须归一化为冒号结尾第一人称引导前缀，存量无冒号骨架未答不得抢跑，补答后须原地转正。"""
    from server.thinking_graph import (
        collect_answered_ghost_spans,
        create_checkpoint,
        extract_ghost_skeleton_prefix,
        is_unanswered_skeleton_only_text,
        parse_and_validate_graph_op,
    )

    bare_question = "如何量化评估迁移后的研发效率提升？"
    ghost_raw = {
        "id": "n3",
        "kind": "ghost_question",
        "label": "迁移后效率提升证明",
        "parent_id": "n2_t2",
        "insert_skeleton": bare_question,
    }

    # 1) 归一化契约：extract_ghost_skeleton_prefix 与 parse_and_validate_graph_op 必须输出以冒号结尾的第一人称引导前缀
    normalized = extract_ghost_skeleton_prefix(ghost_raw)
    assert normalized.endswith(("：", ":"))
    assert "如何量化评估迁移后的研发效率提升" in normalized
    assert normalized.startswith(("关于", "针对", "对于", "围绕", "我认为", "我的", "我打算", "我准备", "我觉得"))

    parsed = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n3",
                "kind": "ghost_question",
                "label": "迁移后效率提升证明",
                "parent_id": "n2_t2",
                "insert_skeleton": bare_question,
            },
            ensure_ascii=False,
        ),
        raw_text="我打算把前端迁移到微前端架构。",
        existing_ghost_ids=set(),
    )
    assert parsed is not None
    assert parsed["insert_skeleton"] == normalized

    # 2) 存量无冒号骨架兼容：仅种入 bare_question 且无答案时必须拦截，0 模型调用且不落伪 pro 卡
    c2 = "我打算今年把团队的前端工程全面迁移到微前端架构，但是还没想清楚子应用通信隔离。"
    legacy_graph = {
        "nodes": [
            {"id": "n2_t2", "kind": "option", "label": "微前端架构迁移", "parent_id": None, "evidence": {"start": 0, "end": len(c2), "quote": c2}},
            ghost_raw,
        ],
        "edges": [{"id": "e_n2_n3", "from": "n2_t2", "to": "n3", "relation": "待追问"}],
    }
    assert is_unanswered_skeleton_only_text(bare_question, legacy_graph) is True

    seeded_body = f"{c2}\n\n{bare_question}"
    answer_text = "我的评估方案是追踪构建耗时中位数下降 40%、PR 合并周期从 3 天降至 1 天，以及子应用独立发布频次翻倍。"
    answered_body = f"{seeded_body}{answer_text}"

    # 3) 仅种入未答时：主模型不得被调用
    async def _run() -> None:
        db = Database(tmp_path / "r1_2_ghost.db")
        try:
            ckpt_base = create_checkpoint(
                db,
                diary_id="diary-r1-2",
                parent_ckpt_id=None,
                diary_body_snapshot=c2,
                graph=legacy_graph,
            )

            class _FailIfCalled(_ScriptedStreamClient):
                async def stream_graph_ops(self, **_kwargs: Any):
                    raise AssertionError("仅种入未答盲点骨架时不应调用主模型")
                    yield  # pragma: no cover

            req_seed = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-r1-2",
                    "parent_ckpt_id": ckpt_base["ckpt_id"],
                    "seq": 1,
                    "body": seeded_body,
                    "prev_body": c2,
                    "current_graph": legacy_graph,
                    "auto_checkpoint": True,
                }
            )
            seed_evs = [
                ev
                async for ev in iter_thinking_stream_events(
                    db,
                    ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=_FailIfCalled([])),  # type: ignore[arg-type]
                    req_seed,
                )
            ]
            assert not [ev for ev in seed_evs if ev.event == "graph_op"]
            done_seed = next(ev for ev in seed_evs if ev.event == "done")
            assert done_seed.data["skipped"] is True

            # 4) 在存量裸疑问句后填入实质回答后，n3 须原地转正为实线 issue 子议题并承接 n6/n7/n8
            answered_spans = collect_answered_ghost_spans(answered_body, legacy_graph)
            assert "n3" in answered_spans

            q6 = "构建耗时中位数下降 40%"
            q7 = "PR 合并周期从 3 天降至 1 天"
            q8 = "子应用独立发布频次翻倍"
            stream_ans = _ScriptedStreamClient(
                [
                    {"op": "upsert_node", "id": "n6", "kind": "fact", "tag": "效率验证", "icon": "📊", "label": "构建耗时中位数下降 40%", "parent_id": "n2_t2", "quote": q6},
                    {"op": "upsert_node", "id": "n7", "kind": "fact", "tag": "效率验证", "icon": "📊", "label": "PR 合并周期缩短至 1 天", "parent_id": "n2_t2", "quote": q7},
                    {"op": "upsert_node", "id": "n8", "kind": "fact", "tag": "效率验证", "icon": "📊", "label": "子应用独立发布频次翻倍", "parent_id": "n2_t2", "quote": q8},
                ]
            )
            req_ans = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-r1-2",
                    "parent_ckpt_id": ckpt_base["ckpt_id"],
                    "seq": 2,
                    "body": answered_body,
                    "prev_body": seeded_body,
                    "current_graph": legacy_graph,
                    "auto_checkpoint": True,
                }
            )
            ans_evs = [
                ev
                async for ev in iter_thinking_stream_events(
                    db,
                    ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=stream_ans),  # type: ignore[arg-type]
                    req_ans,
                )
            ]
            ckpt_ans = next(ev.data["checkpoint"] for ev in ans_evs if ev.event == "checkpoint")
            by_id = {n["id"]: n for n in ckpt_ans["graph"]["nodes"]}
            assert by_id["n3"]["kind"] == "issue"
            assert "insert_skeleton" not in by_id["n3"]
            assert by_id["n6"]["parent_id"] == "n3"
            assert by_id["n7"]["parent_id"] == "n3"
            assert by_id["n8"]["parent_id"] == "n3"
        finally:
            db.close()

    asyncio.run(_run())


def test_r1_4_unresolved_requirements_not_inverted_to_pro_and_binary_option_preserved(tmp_path):
    """BUG-20a4e0-R1-4: 未决要求不得反转为绿色 pro「强一致性支持」，且二元对比 quote「TiDB 还是 CockroachDB」不得丢弃 TiDB。"""
    from server.thinking_graph import (
        THINKING_SYSTEM_PROMPT,
        build_dropped_alternative_option_ops,
        build_prefix_aligned_messages,
        parse_and_validate_graph_op,
    )

    body = "我们计划把核心订单服务从单体数据库迁移到多活分布式架构，但目前还没决定具体选型方案（TiDB 还是 CockroachDB）、跨机房延迟预算以及灰度回滚方案。"

    # 1) 系统提示词与前缀对齐消息应明确约束未决事项不作 pro 及并列备选不丢项
    assert "还没决定" in THINKING_SYSTEM_PROMPT or "尚未决定" in THINKING_SYSTEM_PROMPT
    assert "并列" in THINKING_SYSTEM_PROMPT or "A 还是 B" in THINKING_SYSTEM_PROMPT
    msgs = build_prefix_aligned_messages(
        [],
        current_body=body,
        current_graph={"nodes": [], "edges": []},
        topology="tradeoff_decision",
    )
    assert msgs[0]["role"] == "system"
    assert "TiDB" not in msgs[0]["content"]  # 确保系统提示词零业务样本硬编码
    assert "A 还是 B" in msgs[-1]["content"] or "还没决定" in msgs[-1]["content"] or "并列备选" in msgs[-1]["content"]

    # 2) n4 未决要求被误标为绿色 pro「强一致性支持」时，parse_and_validate_graph_op 必须纠正为 fact + 扎根原文标题
    n4_op = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n4",
                "kind": "pro",
                "tag": "性能优势",
                "icon": "⚡",
                "label": "强一致性支持",
                "parent_id": "n2",
                "quote": "跨机房延迟预算以及灰度回滚方案",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
    )
    assert n4_op is not None
    assert n4_op["kind"] == "fact", f"expected unresolved item downgraded to fact, got {n4_op}"
    assert "强一致性" not in n4_op["label"]
    assert "延迟预算" in n4_op["label"]
    assert n4_op["tag"] != "性能优势"

    # 3) 负向对照：明确转折后的真实正向论据（或已拍板句中的正向优势）必须保留为 pro
    contrast_body = "目前还没决定具体选型方案，但 TiDB 强一致性好且显著降低延迟。"
    contrast_pro = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "p_ok",
                "kind": "pro",
                "tag": "性能优势",
                "icon": "⚡",
                "label": "显著降低延迟",
                "parent_id": "n2",
                "quote": "但 TiDB 强一致性好且显著降低延迟",
            },
            ensure_ascii=False,
        ),
        contrast_body,
        existing_ghost_ids=set(),
    )
    assert contrast_pro is not None and contrast_pro["kind"] == "pro"

    decided_body = "已经决定采用 TiDB，具备强一致性优势。"
    decided_pro = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "p_decided",
                "kind": "pro",
                "tag": "一致性优势",
                "icon": "⚡",
                "label": "强一致性优势",
                "parent_id": "n2",
                "quote": "具备强一致性优势",
            },
            ensure_ascii=False,
        ),
        decided_body,
        existing_ghost_ids=set(),
    )
    assert decided_pro is not None and decided_pro["kind"] == "pro"

    # 4) n2 quote 为「TiDB 还是 CockroachDB」但 label 仅含 CockroachDB 且无其他 TiDB option 时，流后对账应补全双方案中性对比
    q_cmp = "TiDB 还是 CockroachDB"
    q_s = body.index(q_cmp)
    graph_missing_tidb = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "核心订单服务架构选型", "parent_id": None},
            {
                "id": "n2",
                "kind": "option",
                "tag": "候选方案",
                "icon": "📦",
                "label": "CockroachDB 分布式数据库",
                "parent_id": "n1",
                "evidence": {"start": q_s, "end": q_s + len(q_cmp), "quote": q_cmp, "source_type": "diary_body"},
            },
        ],
        "edges": [{"id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""}],
    }
    alt_ops = build_dropped_alternative_option_ops(graph_missing_tidb)
    assert len(alt_ops) == 1
    assert alt_ops[0]["id"] == "n2"
    assert "TiDB" in alt_ops[0]["label"] and "CockroachDB" in alt_ops[0]["label"]

    # 负向对照：若同父节点下已有另一张 option 卡片覆盖 TiDB，则绝不改写 n2
    graph_both_present = {
        "nodes": [
            *graph_missing_tidb["nodes"],
            {
                "id": "n3",
                "kind": "option",
                "tag": "候选方案",
                "icon": "📦",
                "label": "TiDB 分布式数据库",
                "parent_id": "n1",
                "evidence": {"start": q_s, "end": q_s + len(q_cmp), "quote": q_cmp, "source_type": "diary_body"},
            },
        ],
        "edges": [
            *graph_missing_tidb["edges"],
            {"id": "e_n1_n3", "from": "n1", "to": "n3", "relation": ""},
        ],
    }
    assert build_dropped_alternative_option_ops(graph_both_present) == []

    # 5) 端到端通过 iter_thinking_stream_events 验证 checkpoint 落盘结果同时修复 n2 与 n4
    async def _run() -> None:
        db = Database(tmp_path / "r1_4_orders.db")
        try:
            stream_client = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n1",
                        "kind": "issue",
                        "tag": "架构选型",
                        "icon": "⚙️",
                        "label": "核心订单服务架构选型",
                        "parent_id": None,
                        "quote": "我们计划把核心订单服务从单体数据库迁移到多活分布式架构",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n2",
                        "kind": "option",
                        "tag": "候选方案",
                        "icon": "📦",
                        "label": "CockroachDB 分布式数据库",
                        "parent_id": "n1",
                        "quote": "TiDB 还是 CockroachDB",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n4",
                        "kind": "pro",
                        "tag": "性能优势",
                        "icon": "⚡",
                        "label": "强一致性支持",
                        "parent_id": "n2",
                        "quote": "跨机房延迟预算以及灰度回滚方案",
                    },
                    {"op": "upsert_edge", "id": "e1", "from": "n1", "to": "n2", "relation": ""},
                    {"op": "upsert_edge", "id": "e2", "from": "n2", "to": "n4", "relation": ""},
                ]
            )
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-10-05",
                    "seq": 1,
                    "body": body,
                    "prev_body": "",
                    "current_graph": {"nodes": [], "edges": []},
                    "auto_checkpoint": True,
                }
            )
            evs = [
                ev
                async for ev in iter_thinking_stream_events(
                    db,
                    ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=stream_client),  # type: ignore[arg-type]
                    req,
                )
            ]
            ckpt = next(ev.data["checkpoint"] for ev in evs if ev.event == "checkpoint")
            by_id = {n["id"]: n for n in ckpt["graph"]["nodes"]}
            assert "TiDB" in by_id["n2"]["label"] and "CockroachDB" in by_id["n2"]["label"]
            assert by_id["n4"]["kind"] == "fact"
            assert "强一致性" not in by_id["n4"]["label"]
            assert "延迟预算" in by_id["n4"]["label"]
        finally:
            db.close()

    asyncio.run(_run())


def test_r2_5_constraint_cell_downgrades_premature_conclusion_to_grounded_fact():
    """BUG-20a4e0-R2-5：纯约束格无拍板/建议措辞时抢跑推断的 conclusion 须降级为 fact 且重提取忠实标题，而「结论建议：…」正常保留。"""
    from server.thinking_graph import THINKING_SYSTEM_PROMPT, parse_and_validate_graph_op

    assert "收敛约束" in THINKING_SYSTEM_PROMPT or "纯约束" in THINKING_SYSTEM_PROMPT
    assert "逐字同名" in THINKING_SYSTEM_PROMPT or "复用原结论卡" in THINKING_SYSTEM_PROMPT
    assert "偷换概念" in THINKING_SYSTEM_PROMPT or "会增加部署体积" in THINKING_SYSTEM_PROMPT

    cell5 = (
        "收敛约束：离线桌面端必须保证 12GB 显存档位冷启动不超过 3 秒。"
        "优先保障中文精确匹配命中率不低于 95%，且内存峰值控制在 600MB 内。"
    )
    cell7 = (
        "结论建议：先上线 FTS5 倒排索引满足首版 3 秒冷启动与 95% 精确召回，"
        "二期按需提供可下载 ONNX 向量包作为增强插件。"
    )
    body = (
        "核心议题：本地知识库检索应该采用混合向量检索，还是倒排关键词索引？\n\n"
        "方案 A：采用 SQLite FTS5 倒排索引配合 BM25 排序，零额外模型内存占用且冷启动稳定。\n\n"
        "方案 B：引入本地 ONNX 向量嵌入与混合 RRF 融合，语义召回更强但会增加部署体积。\n\n"
        f"{cell5}\n\n"
        "未打点草稿：还需验证 12GB 显存下的索引构建耗时与内存峰值\n\n"
        f"{cell7}"
    )

    quote5 = "优先保障中文精确匹配命中率不低于 95%，且内存峰值控制在 600MB 内。"
    parsed_n6 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n6",
                "kind": "conclusion",
                "tag": "选型决策",
                "icon": "💡",
                "label": "优先方案 A：SQLite FTS5 + BM25",
                "parent_id": "n1",
                "quote": quote5,
                "ai_review": "约束明确但未验证语义召回表现。",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
    )
    assert parsed_n6 is not None
    assert parsed_n6["kind"] == "fact"
    assert parsed_n6["tag"] == "约束事实"
    assert parsed_n6["icon"] == "📌"
    assert "ai_review" not in parsed_n6
    assert "方案 A" not in parsed_n6["label"]
    assert "FTS5" not in parsed_n6["label"]
    assert "95%" in parsed_n6["label"] or "精确匹配" in parsed_n6["label"]

    # 负向对照：无「收敛约束：」前缀、但为纯约束指标句且标题偷取前文方案 A 时同样降级
    plain_constraint_body = f"方案 A：SQLite FTS5。\n\n{quote5}"
    parsed_plain = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n6b",
                "kind": "conclusion",
                "tag": "选型决策",
                "icon": "💡",
                "label": "优先方案 A：SQLite FTS5 + BM25",
                "parent_id": "n1",
                "quote": quote5,
                "ai_review": "过度抢跑。",
            },
            ensure_ascii=False,
        ),
        plain_constraint_body,
        existing_ghost_ids=set(),
    )
    assert parsed_plain is not None
    assert parsed_plain["kind"] == "fact"
    assert "方案 A" not in parsed_plain["label"]

    # 负向对照：第 7 格明确包含「结论建议：」时必须保留为 conclusion 卡片
    quote7 = "先上线 FTS5 倒排索引满足首版 3 秒冷启动与 95% 精确召回，二期按需提供可下载 ONNX 向量包作为增强插件。"
    parsed_n7 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n7",
                "kind": "conclusion",
                "tag": "选型决策",
                "icon": "💡",
                "label": "优先方案 A：SQLite FTS5 + BM25",
                "parent_id": "n1",
                "quote": quote7,
                "ai_review": "分期上线控制了冷启动风险，但首版语义召回偏弱。",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
    )
    assert parsed_n7 is not None
    assert parsed_n7["kind"] == "conclusion"
    assert parsed_n7["ai_review"] == "分期上线控制了冷启动风险，但首版语义召回偏弱。"


def test_r2_5_cross_cell_identical_conclusion_reuses_existing_node_and_redirects_edge(tmp_path):
    """BUG-20a4e0-R2-5：跨格同父逐字同名 conclusion 推进须复用既有节点 id 原位更新并重定向关联边与子节点，且不误并不同方案或已推翻旧结论。"""

    async def _run() -> None:
        db = Database(tmp_path / "r2_5_dup_conclusion.db")
        try:
            q_prev = "初步结论：倾向先用倒排索引验证核心召回。"
            q_new = "结论建议：先上线 FTS5 倒排索引满足首版 3 秒冷启动与 95% 精确召回，二期按需提供可下载 ONNX 向量包作为增强插件。"
            q_alt = "备选建议：若后续语义检索权重高于精确匹配，则优先方案 B：ONNX 向量 + RRF。"
            prev_body = f"核心议题：本地知识库检索选型？\n\n{q_prev}"
            curr_body = f"{prev_body}\n\n{q_new}\n\n{q_alt}"
            new_start = curr_body.index(q_new)

            initial_graph = {
                "nodes": [
                    {
                        "id": "n1",
                        "kind": "issue",
                        "tag": "选型决策",
                        "label": "本地知识库检索选型",
                        "parent_id": None,
                        "evidence": {"start": 5, "end": 14, "quote": "本地知识库检索选型"},
                    },
                    {
                        "id": "n6",
                        "kind": "conclusion",
                        "tag": "选型决策",
                        "icon": "💡",
                        "label": "优先方案 A：SQLite FTS5 + BM25",
                        "parent_id": "n1",
                        "evidence": {
                            "start": curr_body.index(q_prev),
                            "end": curr_body.index(q_prev) + len(q_prev),
                            "quote": q_prev,
                        },
                        "ai_review": "旧评价。",
                    },
                ],
                "edges": [{"id": "e_n1_n6", "from": "n1", "to": "n6", "relation": ""}],
            }

            stream_client = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n7",
                        "kind": "conclusion",
                        "tag": "选型决策",
                        "icon": "💡",
                        "label": "优先方案 A：SQLite FTS5 + BM25",
                        "parent_id": "n1",
                        "quote": q_new,
                        "ai_review": "分期上线兼顾冷启动与后续语义扩展。",
                    },
                    {"op": "upsert_edge", "id": "e_n1_n7", "from": "n1", "to": "n7", "relation": ""},
                    {
                        "op": "upsert_node",
                        "id": "n8",
                        "kind": "action",
                        "tag": "后续待办",
                        "icon": "🔧",
                        "label": "二期提供 ONNX 向量包",
                        "parent_id": "n7",
                        "quote": "二期按需提供可下载 ONNX 向量包作为增强插件",
                    },
                    {"op": "upsert_edge", "id": "e_n7_n8", "from": "n7", "to": "n8", "relation": ""},
                    # 负向对照：独立格中的不同方案标题绝不误并
                    {
                        "op": "upsert_node",
                        "id": "n9",
                        "kind": "conclusion",
                        "tag": "选型决策",
                        "icon": "💡",
                        "label": "优先方案 B：ONNX 向量 + RRF",
                        "parent_id": "n1",
                        "quote": q_alt,
                        "ai_review": "二期增强路线。",
                    },
                    {"op": "upsert_edge", "id": "e_n1_n9", "from": "n1", "to": "n9", "relation": ""},
                ]
            )
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r2-5-merge",
                    "seq": 2,
                    "body": curr_body,
                    "prev_body": prev_body,
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )
            evs = [
                ev
                async for ev in iter_thinking_stream_events(
                    db,
                    ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=stream_client),  # type: ignore[arg-type]
                    req,
                )
            ]
            ckpt = next(ev.data["checkpoint"] for ev in evs if ev.event == "checkpoint")
            nodes = ckpt["graph"]["nodes"]
            edges = ckpt["graph"]["edges"]
            by_id = {n["id"]: n for n in nodes}

            same_title_conclusions = [
                n for n in nodes
                if n.get("kind") == "conclusion" and n.get("label") == "优先方案 A：SQLite FTS5 + BM25"
            ]
            assert len(same_title_conclusions) == 1
            assert same_title_conclusions[0]["id"] == "n6"
            assert same_title_conclusions[0]["evidence"]["start"] == new_start
            assert same_title_conclusions[0]["ai_review"] == "分期上线兼顾冷启动与后续语义扩展。"
            assert "n7" not in by_id
            assert by_id["n8"]["parent_id"] == "n6"
            assert any(e["from"] == "n6" and e["to"] == "n8" for e in edges)
            assert all(e["from"] != "n7" and e["to"] != "n7" for e in edges)
            assert "n9" in by_id

            # 负向对照：已标记「已被推翻」的旧结论不会被新格同名结论吞并覆盖
            overturned_graph = {
                "nodes": [
                    initial_graph["nodes"][0],
                    {**initial_graph["nodes"][1], "tag": "已被推翻"},
                ],
                "edges": initial_graph["edges"],
            }
            ov_client = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n7_ov",
                        "kind": "conclusion",
                        "tag": "选型决策",
                        "icon": "💡",
                        "label": "优先方案 A：SQLite FTS5 + BM25",
                        "parent_id": "n1",
                        "quote": q_new,
                        "ai_review": "重新采纳。",
                    },
                    {"op": "upsert_edge", "id": "e_n1_n7_ov", "from": "n1", "to": "n7_ov", "relation": ""},
                ]
            )
            ov_req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r2-5-overturned",
                    "seq": 2,
                    "body": curr_body,
                    "prev_body": prev_body,
                    "current_graph": overturned_graph,
                    "auto_checkpoint": True,
                }
            )
            ov_evs = [
                ev
                async for ev in iter_thinking_stream_events(
                    db,
                    ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=ov_client),  # type: ignore[arg-type]
                    ov_req,
                )
            ]
            ov_ckpt = next(ev.data["checkpoint"] for ev in ov_evs if ev.event == "checkpoint")
            ov_ids = {n["id"] for n in ov_ckpt["graph"]["nodes"]}
            assert "n6" in ov_ids and "n7_ov" in ov_ids
        finally:
            db.close()

    asyncio.run(_run())


def test_r2_6_distorted_con_label_rewritten_to_grounded_quote():
    """BUG-20a4e0-R2-6：con 风险短板卡将「会增加部署体积」偷换为「显存占用高」时，须保留 con 极性并修正标题为忠实原文。"""
    from server.thinking_graph import parse_and_validate_graph_op

    body = (
        "方案 A：采用 SQLite FTS5 倒排索引配合 BM25 排序，零额外模型内存占用且冷启动稳定。\n\n"
        "方案 B：引入本地 ONNX 向量嵌入与混合 RRF 融合，语义召回更强但会增加部署体积。\n\n"
        "收敛约束：离线桌面端必须保证 12GB 显存档位冷启动不超过 3 秒。"
    )

    # 1) 零词素重叠 + 引入原文 quote 中不存在的「显存」资源维度
    op_n4 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n4",
                "kind": "con",
                "tag": "风险短板",
                "icon": "⚠️",
                "label": "显存占用高",
                "parent_id": "n3",
                "quote": "会增加部署体积",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
    )
    assert op_n4 is not None
    assert op_n4["kind"] == "con"
    assert op_n4["tag"] == "风险短板"
    assert op_n4["icon"] == "⚠️"
    assert op_n4["label"] == "增加部署体积"
    assert "显存" not in op_n4["label"]

    # 2) 转折整句且含共享动词「增加」但互斥替换维度词（「部署体积」->「显存」）
    op_contrast = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n4b",
                "kind": "con",
                "tag": "风险短板",
                "icon": "⚠️",
                "label": "增加显存占用",
                "parent_id": "n3",
                "quote": "语义召回更强但会增加部署体积",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
    )
    assert op_contrast is not None
    assert op_contrast["kind"] == "con"
    assert op_contrast["label"] == "增加部署体积"

    # 3) 负向对照：合法精炼与同义词（VRAM/显存）及抽象概括绝不误改
    valid_cases = [
        ("pro", "性能优势", "⚡", "冷启动稳定", "零额外模型内存占用且冷启动稳定", body),
        ("pro", "性能优势", "⚡", "低延迟", "A 延迟低", "A 延迟低。"),
        ("pro", "安全优势", "🔒", "隐私更安全", "离线运行不上传云端", "离线运行不上传云端。"),
        ("con", "风险短板", "⚠️", "VRAM 占用高", "显存占用偏大", "显存占用偏大。"),
        ("con", "风险短板", "⚠️", "安装包体积变大", "语义召回更强但会增加部署体积", body),
    ]
    for kind, tag, icon, label, quote, text in valid_cases:
        parsed = parse_and_validate_graph_op(
            json.dumps(
                {
                    "op": "upsert_node",
                    "id": "ok_node",
                    "kind": kind,
                    "tag": tag,
                    "icon": icon,
                    "label": label,
                    "parent_id": "n1",
                    "quote": quote,
                },
                ensure_ascii=False,
            ),
            text,
            existing_ghost_ids=set(),
        )
        assert parsed is not None
        assert parsed["kind"] == kind
        assert parsed["label"] == label


def test_r3_7_clean_ai_review_preserves_display_math_and_conjunction():
    """BUG-20a4e0-R3-7: _EMPTY_MATH_DELIM_RE 不得误伤 $$x^2$$ 开定界符，clean_ai_review_text 应保留前导中文连词与公式内容。"""
    from server.thinking_graph import (
        _EMPTY_MATH_DELIM_RE,
        _normalize_node_dict,
        apply_graph_op,
        clean_ai_review_text,
    )

    sample = (
        "第一行评价：存在 <xml>&\"' 特殊字符 与 $$x^2$$。\n"
        "第二行评价：建议核查 [P0] 边界条件与冷启动耗时。"
    )
    assert _EMPTY_MATH_DELIM_RE.search("与 $$x^2$$。") is None
    assert _EMPTY_MATH_DELIM_RE.search("$$x^2$$") is None

    cleaned = clean_ai_review_text(sample, max_len=280)
    assert "特殊字符 与 x^2。" in cleaned, cleaned
    assert "特殊字符x^2" not in cleaned, cleaned
    assert "$$" not in cleaned, cleaned
    assert "第二行评价：建议核查 [P0] 边界条件与冷启动耗时。" in cleaned, cleaned

    # 相邻两个非空公式不得把前一个闭合定界符与后一个开定界符错配为空公式
    adj_display = clean_ai_review_text("对比 $$x^2$$ $$y^2$$ 与 $a$ $b$。", max_len=280)
    assert "x^2" in adj_display and "y^2" in adj_display, adj_display
    assert "a" in adj_display and "b" in adj_display, adj_display
    assert "与" in adj_display, adj_display
    assert "$" not in adj_display, adj_display

    # 真正的空块级/空内联定界符仍须移除并清理多余连词
    assert clean_ai_review_text("缺乏 $$ $$ 对照", max_len=280) == "缺乏 对照" or (
        "$$" not in clean_ai_review_text("缺乏 $$ $$ 对照", max_len=280)
        and "缺乏" in clean_ai_review_text("缺乏 $$ $$ 对照", max_len=280)
        and "对照" in clean_ai_review_text("缺乏 $$ $$ 对照", max_len=280)
    )
    empty_conj = clean_ai_review_text("未验证 $d_k$ 与 $$ $$ 的边界。", max_len=280)
    assert "d_k" in empty_conj and "与 的" not in empty_conj and "$$" not in empty_conj
    empty_quad = clean_ai_review_text("未验证 $$$$ 与 $ $ 的边界。", max_len=280)
    assert "$" not in empty_quad and "与 的" not in empty_quad

    # 金额与块级公式共存时，金额 $100 与块级公式内容及连词均应保留
    mixed = clean_ai_review_text("预算 $100 与 $$x^2$$，以及 $ $。", max_len=280)
    assert "$100" in mixed and "与 x^2" in mixed and "$ $" not in mixed, mixed

    # 含 _normalize_node_dict 与 apply_graph_op 两条落库路径
    norm_node = _normalize_node_dict(
        {
            "id": "n4",
            "kind": "conclusion",
            "label": "测试结论",
            "parent_id": None,
            "ai_review": sample,
        }
    )
    assert norm_node is not None
    assert "特殊字符 与 x^2。" in norm_node["ai_review"]

    applied = apply_graph_op(
        {"nodes": [], "edges": []},
        {
            "op": "upsert_node",
            "id": "n4",
            "kind": "conclusion",
            "label": "测试结论",
            "parent_id": None,
            "ai_review": sample,
        },
    )
    assert "特殊字符 与 x^2。" in applied["nodes"][0]["ai_review"]


def test_bug_20a4e0_r4_8_promotes_downgraded_options_pros_cons_and_plain_formula() -> None:
    """BUG-20a4e0-R4-8: 显式方案A/B、优点是/缺点是与「公式记为 Score = ...」被小模型降级为 issue/fact 时应确定性纠偏。"""
    from server.thinking_graph import parse_and_validate_graph_op

    raw_text = (
        "议题：构建本地知识图谱检索系统时，应该优先采用纯向量检索还是混合图谱索引？\n"
        "背景：单机内存有限，需要兼顾低延迟与多跳推理准确率。\n\n"
        "方案A：使用轻量级 SQLite FTS5 加本地向量库，部署简单且冷启动只要 200ms。"
        "优点是零额外进程开销；缺点是跨文档多跳关联较弱（已验证单机延迟）。\n\n"
        "方案B：引入局部图遍历与倒排混合索引，公式记为 Score = alpha * BM25 + (1 - alpha) * CosSim。"
    )

    op_a = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n2",
                "kind": "issue",
                "tag": "技术方案",
                "icon": "🧭",
                "label": "方案A：轻量级 SQLite FTS5 + 向量库",
                "parent_id": "n1",
                "quote": "方案A：使用轻量级 SQLite FTS5 加本地向量库，部署简单且冷启动只要 200ms。",
            },
            ensure_ascii=False,
        ),
        raw_text,
        existing_ghost_ids=set(),
    )
    assert op_a is not None
    assert op_a["kind"] == "option"

    op_b = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n3",
                "kind": "issue",
                "tag": "技术方案",
                "icon": "🧭",
                "label": "方案B：局部图遍历 + 倒排混合索引",
                "parent_id": "n1",
                "quote": "方案B：引入局部图遍历与倒排混合索引，公式记为 Score = alpha * BM25 + (1 - alpha) * CosSim。",
            },
            ensure_ascii=False,
        ),
        raw_text,
        existing_ghost_ids=set(),
    )
    assert op_b is not None
    assert op_b["kind"] == "option"

    op_pro = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n4",
                "kind": "fact",
                "tag": "方案A优点",
                "icon": "📌",
                "label": "零额外进程开销",
                "parent_id": "n2",
                "quote": "优点是零额外进程开销",
            },
            ensure_ascii=False,
        ),
        raw_text,
        existing_ghost_ids=set(),
    )
    assert op_pro is not None
    assert op_pro["kind"] == "pro"
    assert op_pro["tag"] == "方案A优点"

    op_con = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n5",
                "kind": "fact",
                "tag": "方案A缺点",
                "icon": "📌",
                "label": "跨文档多跳关联较弱",
                "parent_id": "n2",
                "quote": "缺点是跨文档多跳关联较弱（已验证单机延迟）",
            },
            ensure_ascii=False,
        ),
        raw_text,
        existing_ghost_ids=set(),
    )
    assert op_con is not None
    assert op_con["kind"] == "con"
    assert op_con["tag"] == "方案A缺点"

    op_formula = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n6",
                "kind": "fact",
                "tag": "方案B公式",
                "icon": "📌",
                "label": "混合索引公式",
                "parent_id": "n3",
                "quote": "公式记为 Score = alpha * BM25 + (1 - alpha) * CosSim",
            },
            ensure_ascii=False,
        ),
        raw_text,
        existing_ghost_ids=set(),
    )
    assert op_formula is not None
    assert op_formula["kind"] == "formula"
    assert "Score" in op_formula.get("latex", "")
    assert r"\alpha" in op_formula.get("latex", "")

    # 边界保护：根节点不转为 option、正负混合句不翻转 pro、简单赋值 fact 不误升 formula、否定缺点不误升 con
    op_root = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n1",
                "kind": "issue",
                "tag": "方案选型",
                "icon": "🧭",
                "label": "方案A与方案B选型",
                "parent_id": None,
                "quote": "议题：构建本地知识图谱检索系统时，应该优先采用纯向量检索还是混合图谱索引？",
            },
            ensure_ascii=False,
        ),
        raw_text,
        existing_ghost_ids=set(),
    )
    assert op_root is not None and op_root["kind"] == "issue"

    mixed_text = "方案A对比方案B，优点是零开销；缺点是多跳弱。版本号 = 2，延迟 <= 50ms。缺点是不存在明显卡顿。"
    op_mixed = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "m1",
                "kind": "fact",
                "tag": "方案说明",
                "icon": "📌",
                "label": "方案A优缺点",
                "parent_id": "n1",
                "quote": "优点是零开销；缺点是多跳弱",
            },
            ensure_ascii=False,
        ),
        mixed_text,
        existing_ghost_ids=set(),
    )
    assert op_mixed is not None and op_mixed["kind"] == "fact"

    op_assign = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "m2",
                "kind": "fact",
                "tag": "版本约束",
                "icon": "📌",
                "label": "版本号与延迟阈值",
                "parent_id": "n1",
                "quote": "版本号 = 2，延迟 <= 50ms",
            },
            ensure_ascii=False,
        ),
        mixed_text,
        existing_ghost_ids=set(),
    )
    assert op_assign is not None and op_assign["kind"] == "fact"

    op_neg_con = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "m3",
                "kind": "fact",
                "tag": "客观事实",
                "icon": "📌",
                "label": "无明显卡顿",
                "parent_id": "n1",
                "quote": "缺点是不存在明显卡顿",
            },
            ensure_ascii=False,
        ),
        mixed_text,
        existing_ghost_ids=set(),
    )
    assert op_neg_con is not None and op_neg_con["kind"] == "fact"


def test_loop4_io_priority_brackets_and_emoji_prefixes_preserved_on_import() -> None:
    """BUG-02d01b-R3-1 & BUG-20a4e0-R3-6: [P0]/[P1]、🚀 [P0]、[0, 1]、[2027] 导回时完整保留在 label，不误剥离为 tag。"""
    from server.thinking_io import import_canvas, import_markdown, import_opml

    md_text = (
        "- [P0] 阻塞性 Bug：离线合并必须原子事务\n"
        "  - 🚀 [P1] 次高优先级：补齐双主题对比度回归\n"
        "  - [0, 1] 概率归一化区间校验\n"
        "  - [2027] 黑客松路演封版检查\n"
    )
    md_res = import_markdown(md_text)
    md_labels = [n["label"] for n in md_res.graph["nodes"]]
    assert any("[P0] 阻塞性 Bug" in lb for lb in md_labels), md_labels
    assert any("[P1] 次高优先级" in lb for lb in md_labels), md_labels
    assert any("[0, 1] 概率归一化区间校验" in lb for lb in md_labels), md_labels
    assert any("[2027] 黑客松路演封版检查" in lb for lb in md_labels), md_labels

    opml_text = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<opml version="2.0"><body>'
        '<outline text="[P0] 阻塞性 Bug：离线合并必须原子事务">'
        '<outline text="🚀 [P1] 次高优先级：补齐双主题对比度回归"/>'
        '</outline></body></opml>'
    )
    opml_res = import_opml(opml_text)
    opml_labels = [n["label"] for n in opml_res.graph["nodes"]]
    assert any("[P0] 阻塞性 Bug" in lb for lb in opml_labels), opml_labels
    assert any("[P1] 次高优先级" in lb for lb in opml_labels), opml_labels

    canvas_json = json.dumps(
        {
            "nodes": [
                {"id": "c1", "type": "text", "x": 0, "y": 0, "width": 260, "height": 90, "text": "[P0] 阻塞性 Bug：离线合并必须原子事务"},
                {"id": "c2", "type": "text", "x": 0, "y": 140, "width": 260, "height": 90, "text": "🚀 [P1] 次高优先级：补齐双主题对比度回归"},
            ],
            "edges": [{"id": "e1", "fromNode": "c1", "toNode": "c2"}],
        },
        ensure_ascii=False,
    )
    canvas_res = import_canvas(canvas_json)
    canvas_labels = [n["label"] for n in canvas_res.graph["nodes"]]
    assert any("[P0] 阻塞性 Bug" in lb for lb in canvas_labels), canvas_labels
    assert any("[P1] 次高优先级" in lb for lb in canvas_labels), canvas_labels


def test_loop4_multi_root_7format_roundtrip_preserves_latex_ai_review_dev_status_and_note() -> None:
    """BUG-02d01b-R3-2/R3-3 & BUG-20a4e0-R3-3/R3-4/R3-5: 多根森林跨 MD/XMind/Canvas/OPML/JSON 往返零伪根、保真 latex/ai_review/dev_status 且不劫持用户备注。"""
    from server.thinking_io import (
        export_canvas,
        export_markdown,
        export_native_json,
        export_opml,
        export_xmind_bytes,
        import_canvas,
        import_markdown,
        import_native_json,
        import_opml,
        import_xmind_bytes,
    )

    source_graph = {
        "nodes": [
            {
                "id": "r1",
                "kind": "issue",
                "tag": "前缀缓存选型",
                "icon": "🧭",
                "label": "多分支回退如何保障前缀缓存零重算？",
                "parent_id": None,
                "dev_status": "investigating",
                "note": "用户手写备注含 $$E = mc^2$$ 与 AI 评价：此处为普通笔记不应被劫持为字段",
            },
            {
                "id": "c1",
                "kind": "conclusion",
                "tag": "架构拍板",
                "icon": "💡",
                "label": "固化祖先检查点字节且仅在 LIVE_TURN 附加动态提示",
                "parent_id": "r1",
                "dev_status": "verified",
                "ai_review": "兼顾高命中率与隔离性，但须严防旁路未确认 RAG 混入系统前缀。",
            },
            {
                "id": "f1",
                "kind": "formula",
                "tag": "命中率上界",
                "icon": "∑",
                "label": "共享前缀命中率公式",
                "latex": r"H_{\text{hit}} = \frac{T_{\text{shared}}}{T_{\text{total}}}",
                "parent_id": "r1",
            },
            {
                "id": "r2",
                "kind": "issue",
                "tag": "第二独立根",
                "icon": "🔬",
                "label": "12GB 消费级显卡双模型显存余量边界",
                "parent_id": None,
                "dev_status": "pitfall",
            },
        ],
        "edges": [
            {"id": "e1", "from": "r1", "to": "c1", "edge_kind": "tree"},
            {"id": "e2", "from": "r1", "to": "f1", "edge_kind": "tree"},
            {"id": "e_ref", "from": "c1", "to": "r2", "edge_kind": "reference_link", "label": "跨根约束"},
        ],
    }

    # 1. XMind 多根森林往返不注入第 5 个伪总根，且保留 formula.latex / conclusion.ai_review / dev_status
    xm_bytes = export_xmind_bytes(title="多根往返测试", graph=source_graph)
    xm_back = import_xmind_bytes(xm_bytes)
    assert len(xm_back.graph["nodes"]) == 4, xm_back.graph["nodes"]
    xm_roots = [n for n in xm_back.graph["nodes"] if not n.get("parent_id")]
    assert len(xm_roots) == 2
    xm_formula = next(n for n in xm_back.graph["nodes"] if n["kind"] == "formula")
    assert "T_{\\text{shared}}" in (xm_formula.get("latex") or "")
    xm_conc = next(n for n in xm_back.graph["nodes"] if n["kind"] == "conclusion")
    assert "旁路未确认 RAG" in (xm_conc.get("ai_review") or "")
    assert xm_conc.get("dev_status") == "verified"
    xm_r1 = next(n for n in xm_back.graph["nodes"] if "多分支回退" in n["label"])
    assert not xm_r1.get("latex")
    assert not xm_r1.get("ai_review")

    # 2. Markdown / Canvas / OPML / Native JSON 往返均保持 4 节点与核心字段
    md_back = import_markdown(export_markdown(title="多根往返测试", body="正文快照", graph=source_graph).decode("utf-8"))
    assert len(md_back.graph["nodes"]) == 4
    assert any(n["kind"] == "formula" and n.get("latex") for n in md_back.graph["nodes"])

    cv_back = import_canvas(export_canvas(graph=source_graph).decode("utf-8"))
    assert len(cv_back.graph["nodes"]) == 4
    assert any(n["kind"] == "formula" and n.get("latex") for n in cv_back.graph["nodes"])

    op_back = import_opml(export_opml(title="多根往返测试", graph=source_graph).decode("utf-8"))
    assert len(op_back.graph["nodes"]) == 4
    assert any(n["kind"] == "formula" and n.get("latex") for n in op_back.graph["nodes"])
    assert any(e.get("edge_kind") == "reference_link" for e in op_back.graph["edges"])

    js_back = import_native_json(
        export_native_json(board_id="b-rt", title="多根往返测试", body="正文", graph=source_graph).decode("utf-8")
    )
    assert [n.get("dev_status") for n in js_back.graph["nodes"] if n.get("dev_status")] == [
        "investigating",
        "verified",
        "pitfall",
    ]


def test_loop4_clean_ai_review_preserves_display_math_and_surrounding_cjk() -> None:
    """BUG-20a4e0-R3-7: clean_ai_review_text 不得将合法 $$x^2$$ 误作空公式剔除或吞掉相邻汉字「与」。"""
    from server.thinking_graph import clean_ai_review_text

    raw = "需同时验证 $$x^2 + y^2 \\le R^2$$ 与 $$\\alpha > 0$$ 两个边界约束。"
    cleaned = clean_ai_review_text(raw)
    assert "与" in cleaned
    assert "x^2 + y^2" in cleaned
    assert "\\alpha > 0" in cleaned


def test_bug_36f765_r1_1_coalescer_preserves_pro_and_con_across_unpunctuated_contrast() -> None:
    """BUG-36f765-R1-1: 无标点转折复句「吞吐更高但排障复杂度大幅上升」中，pro 与 con 不得相互覆盖吞并。"""
    from server.thinking_graph import ClauseContinuationCoalescer, apply_graph_op

    prefix = "方案四则直接上应用层分片中间件，"
    pro_q = "吞吐更高"
    con_tail = "但排障复杂度大幅上升"
    full_q = pro_q + con_tail
    raw_text = f"此外还需要权衡读写分离代理层的部署方案：{prefix}{full_q}。"
    p_s = raw_text.index(pro_q)
    p_e = p_s + len(pro_q)
    c_s = raw_text.index(con_tail)
    c_e = c_s + len(con_tail)

    # 1) overlapping_extension: pro 先入图，con 引用整段「吞吐更高但排障复杂度大幅上升」
    g1: dict[str, Any] = {
        "nodes": [
            {
                "id": "n5",
                "kind": "option",
                "tag": "部署方案",
                "label": "方案四：应用层分片中间件",
                "parent_id": "n1",
                "evidence": {"start": 0, "end": len(raw_text) - 1, "quote": raw_text[:-1]},
            },
            {
                "id": "n8",
                "kind": "pro",
                "tag": "性能优势",
                "label": "高吞吐能力",
                "parent_id": "n5",
                "evidence": {"start": p_s, "end": p_e, "quote": pro_q},
            },
        ],
        "edges": [{"id": "e_n5_n8", "from": "n5", "to": "n8", "relation": ""}],
    }
    coal1 = ClauseContinuationCoalescer(raw_text)
    op_n9 = coal1.process(
        {
            "op": "upsert_node",
            "id": "n9",
            "kind": "con",
            "tag": "复杂度短板",
            "label": "排障复杂度高",
            "parent_id": "n5",
            "evidence": {"start": p_s, "end": c_e, "quote": full_q},
        },
        g1,
    )
    assert op_n9 is not None
    assert op_n9["id"] == "n9"
    assert op_n9["kind"] == "con"
    assert op_n9["evidence"] == {"start": c_s, "end": c_e, "quote": con_tail}
    assert raw_text[op_n9["evidence"]["start"] : op_n9["evidence"]["end"]] == con_tail
    g1 = apply_graph_op(g1, op_n9)
    nodes_by_id = {n["id"]: n for n in g1["nodes"]}
    assert nodes_by_id["n8"]["kind"] == "pro"
    assert nodes_by_id["n8"]["label"] == "高吞吐能力"
    assert nodes_by_id["n8"]["evidence"]["quote"] == pro_q
    assert nodes_by_id["n9"]["kind"] == "con"
    assert nodes_by_id["n9"]["label"] == "排障复杂度高"
    edge_n9 = coal1.process({"op": "upsert_edge", "id": "e_n5_n9", "from": "n5", "to": "n9", "relation": ""}, g1)
    assert edge_n9 is not None and edge_n9["to"] == "n9"

    # 2) adjacent_continuation: pro「吞吐更高」后紧接 con「但排障复杂度大幅上升」也必须独立保留
    g2: dict[str, Any] = {
        "nodes": [
            {
                "id": "n8",
                "kind": "pro",
                "label": "高吞吐能力",
                "parent_id": "n5",
                "evidence": {"start": p_s, "end": p_e, "quote": pro_q},
            }
        ],
        "edges": [],
    }
    coal2 = ClauseContinuationCoalescer(raw_text)
    op_adj = coal2.process(
        {
            "op": "upsert_node",
            "id": "n9",
            "kind": "con",
            "label": "排障复杂度高",
            "parent_id": "n5",
            "evidence": {"start": c_s, "end": c_e, "quote": con_tail},
        },
        g2,
    )
    assert op_adj is not None and op_adj["id"] == "n9"

    # 3) 对称逆序：con 先入图，pro 引用整段时也必须保留双方并裁剪 pro 的后缀
    g3: dict[str, Any] = {
        "nodes": [
            {
                "id": "n9",
                "kind": "con",
                "label": "排障复杂度高",
                "parent_id": "n5",
                "evidence": {"start": c_s, "end": c_e, "quote": con_tail},
            }
        ],
        "edges": [],
    }
    coal3 = ClauseContinuationCoalescer(raw_text)
    op_rev = coal3.process(
        {
            "op": "upsert_node",
            "id": "n8",
            "kind": "pro",
            "label": "高吞吐能力",
            "parent_id": "n5",
            "evidence": {"start": p_s, "end": c_e, "quote": full_q},
        },
        g3,
    )
    assert op_rev is not None and op_rev["id"] == "n8"
    assert op_rev["evidence"] == {"start": p_s, "end": p_e, "quote": pro_q}

    # 4) exact-span polarity conflict 与跨转折词非极性合并同样不得吞并
    g4: dict[str, Any] = {
        "nodes": [
            {
                "id": "n8",
                "kind": "pro",
                "label": "高吞吐能力",
                "parent_id": "n5",
                "evidence": {"start": p_s, "end": c_e, "quote": full_q},
            }
        ],
        "edges": [],
    }
    coal4 = ClauseContinuationCoalescer(raw_text)
    op_exact = coal4.process(
        {
            "op": "upsert_node",
            "id": "n9",
            "kind": "con",
            "label": "排障复杂度高",
            "parent_id": "n5",
            "evidence": {"start": p_s, "end": c_e, "quote": full_q},
        },
        g4,
    )
    assert op_exact is not None and op_exact["id"] == "n9"

    # 5) 对照：前卡停在悬空「但」处时，后续补全「排障复杂度大幅上升」仍应正常续写合并
    dangling_q = "吞吐更高但"
    d_s = raw_text.index(dangling_q)
    d_e = d_s + len(dangling_q)
    g5: dict[str, Any] = {
        "nodes": [
            {
                "id": "n9",
                "kind": "con",
                "label": "排障复杂度",
                "parent_id": "n5",
                "evidence": {"start": d_s, "end": d_e, "quote": dangling_q},
            }
        ],
        "edges": [],
    }
    coal5 = ClauseContinuationCoalescer(raw_text)
    op_dangling = coal5.process(
        {
            "op": "upsert_node",
            "id": "n10",
            "kind": "con",
            "label": "排障复杂度大幅上升",
            "parent_id": "n5",
            "evidence": {"start": d_e, "end": c_e, "quote": "排障复杂度大幅上升"},
        },
        g5,
    )
    assert op_dangling is not None and op_dangling["id"] == "n9"


def test_bug_36f765_r1_3_initial_multi_cell_emits_conclusion_and_marks_abandoned_option(tmp_path) -> None:
    """BUG-36f765-R1-3: 首轮全量多格推演须保留「彻底放弃」已否决语义，且不得遗漏「我的判断是：…」conclusion 卡及 ai_review。"""
    from server.thinking_graph import build_prefix_aligned_messages, parse_and_validate_graph_op

    cell1 = (
        "彻底放弃引入 Kafka 异步队列和本地磁盘缓冲方案。"
        "我们改为采用纯同步 PostgreSQL 事务直写架构，利用连接池复用和主从读写分离来保持强一致性。"
        "优点是运维链路极简且无消息丢失风险，代价是写入峰值受限于单主库 IOPS。"
    )
    cell2 = "我的判断是：本期直接落地纯同步 PostgreSQL 主从直写方案，严禁再叠加任何异步队列组件。"
    body = f"{cell1}\n\n{cell2}"

    # 1) 首轮无 prev_body 的多格 prompt 仍须明确提示保留结论格与已放弃语义
    msgs = build_prefix_aligned_messages(
        [],
        current_body=body,
        current_graph={"nodes": [], "edges": []},
        prev_body="",
        thinking_move="concluding",
        entry_mode="decision",
        topology="tradeoff_decision",
    )
    live_prompt = msgs[-1]["content"]
    assert "conclusion" in live_prompt and "ai_review" in live_prompt
    assert "已否决" in live_prompt or "放弃" in live_prompt

    # 2) 非否决场景不得误标「已否决」（假设/否定/未决/转折后采纳）
    for safe_text, safe_quote in [
        ("方案选型：如果放弃引入 Kafka 异步队列，写入峰值会直接打满主库。", "引入 Kafka 异步队列"),
        ("方案选型：不要放弃引入 Kafka 异步队列和缓冲方案。", "引入 Kafka 异步队列和缓冲方案"),
        ("方案选型：尚未决定是否放弃引入 Kafka 异步队列。", "引入 Kafka 异步队列"),
        ("方案选型：彻底放弃 Kafka 异步队列，改为采用 PostgreSQL 主从直写方案。", "PostgreSQL 主从直写方案"),
    ]:
        parsed_safe = parse_and_validate_graph_op(
            json.dumps(
                {
                    "op": "upsert_node",
                    "id": "opt_safe",
                    "kind": "option",
                    "tag": "候选路线",
                    "icon": "🧠",
                    "label": "候选方案",
                    "parent_id": "n1",
                    "quote": safe_quote,
                },
                ensure_ascii=False,
            ),
            safe_text,
            existing_ghost_ids=set(),
        )
        assert parsed_safe is not None
        assert parsed_safe["tag"] == "候选路线", safe_text
        assert parsed_safe["evidence"]["quote"] == safe_quote, safe_text

    # 3) 端到端模拟 2026-10-01 首轮推演：模型仅输出格 1 的 n1..n5 且剥离「彻底放弃」
    class _ConcludingGateClient:
        enabled = True

        async def evaluate_turn(self, **_kwargs: Any) -> GateDecision:
            return GateDecision(
                should_update=True,
                thinking_move="concluding",
                complexity=3,
                label_mass=0.92,
                need_rag=False,
                profile=select_reasoning_profile(3, 0.92),
                gate_ms=6.0,
                fallback=False,
                entry_mode="decision",
                topology="tradeoff_decision",
                topology_source="sglang_gate",
            )

    async def _run() -> None:
        db = Database(tmp_path / "r1_3_preset.db")
        try:
            stream_client = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n1",
                        "kind": "issue",
                        "tag": "架构选型",
                        "icon": "🧭",
                        "label": "数据库写入架构选型",
                        "parent_id": None,
                        "quote": "彻底放弃引入 Kafka 异步队列和本地磁盘缓冲方案",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n2",
                        "kind": "option",
                        "tag": "候选路线",
                        "icon": "⚡",
                        "label": "方案 A：同步 PostgreSQL 直写",
                        "parent_id": "n1",
                        "quote": "采用纯同步 PostgreSQL 事务直写架构",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n3",
                        "kind": "option",
                        "tag": "候选路线",
                        "icon": "🧠",
                        "label": "方案 B：异步 Kafka + 缓冲",
                        "parent_id": "n1",
                        "quote": "引入 Kafka 异步队列和本地磁盘缓冲方案",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n4",
                        "kind": "pro",
                        "tag": "运维优势",
                        "icon": "✅",
                        "label": "运维链路极简",
                        "parent_id": "n2",
                        "quote": "运维链路极简且无消息丢失风险",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n5",
                        "kind": "con",
                        "tag": "质量短板",
                        "icon": "⚠️",
                        "label": "写入峰值受限",
                        "parent_id": "n2",
                        "quote": "写入峰值受限于单主库 IOPS",
                    },
                    {"op": "upsert_edge", "id": "e12", "from": "n1", "to": "n2", "relation": ""},
                    {"op": "upsert_edge", "id": "e13", "from": "n1", "to": "n3", "relation": ""},
                    {"op": "upsert_edge", "id": "e24", "from": "n2", "to": "n4", "relation": ""},
                    {"op": "upsert_edge", "id": "e25", "from": "n2", "to": "n5", "relation": ""},
                ]
            )
            bundle = ThinkingEngineBundle(
                gate_client=_ConcludingGateClient(),  # type: ignore[arg-type]
                stream_client=stream_client,  # type: ignore[arg-type]
            )
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-10-01",
                    "seq": 1,
                    "body": body,
                    "prev_body": "",
                    "auto_checkpoint": True,
                }
            )
            final_ckpt: dict[str, Any] | None = None
            async for ev in iter_thinking_stream_events(db, bundle, req):
                if ev.event == "checkpoint":
                    final_ckpt = ev.data["checkpoint"]

            assert final_ckpt is not None
            nodes = final_ckpt["graph"]["nodes"]
            nodes_by_id = {n["id"]: n for n in nodes}

            # n3 必须保留「彻底放弃」否定语境并标注为已否决而非中性候选路线
            n3 = nodes_by_id["n3"]
            assert n3["tag"] == "已否决"
            assert "彻底放弃" in n3["evidence"]["quote"]
            assert body[n3["evidence"]["start"] : n3["evidence"]["end"]] == n3["evidence"]["quote"]

            # 必须补出第 2 格「我的判断是：…」的 conclusion 卡与非空 ai_review，并挂到 n1 下
            conclusions = [n for n in nodes if n["kind"] == "conclusion"]
            assert len(conclusions) == 1
            conc = conclusions[0]
            assert conc["parent_id"] == "n1"
            assert str(conc.get("ai_review") or "").strip()
            assert "本期直接落地纯同步 PostgreSQL 主从直写方案" in conc["evidence"]["quote"]
            assert body[conc["evidence"]["start"] : conc["evidence"]["end"]] == conc["evidence"]["quote"]
            assert any(
                e["from"] == "n1" and e["to"] == conc["id"] for e in final_ckpt["graph"]["edges"]
            )
        finally:
            db.close()

    asyncio.run(_run())


def test_bug_36f765_r1_4_overturn_rewrite_reparents_rejected_plan_con_and_prompts(tmp_path) -> None:
    """BUG-36f765-R1-4: 推翻旧方案改用新方案时，解释旧方案缺陷的 con 卡严禁错挂在保留方案 option 下。"""
    from server.thinking_graph import (
        THINKING_SYSTEM_PROMPT,
        build_overturned_option_con_reparent_ops,
        build_prefix_aligned_messages,
    )

    cell1 = (
        "彻底推翻此前引入 TiDB 分布式数据库和 PgBouncer 连接池的错误方案。"
        "我们改为保留单机 PostgreSQL 并配合本地只读副本与异步消息削峰，"
        "因为当前 QPS 远低于单机上限，跨机房延迟反而拖垮核心交易。"
    )
    cell2 = (
        "我的判断是：本期坚决留在单机 PostgreSQL 加只读副本架构，"
        "彻底放弃 TiDB 迁移和 PgBouncer 中间件。"
    )

    # 1) LIVE_TURN 提示（常规与 deletion_reconcile 替换模式）须含推翻归属约束且零业务词硬编码
    msgs_reconcile = build_prefix_aligned_messages(
        [],
        current_body=cell1,
        current_graph={"nodes": [], "edges": []},
        prev_body="原方案准备迁移到分布式数据库并引入连接池。",
        deleted_text="原方案准备迁移到分布式数据库并引入连接池。",
        thinking_move="weighing",
        entry_mode="decision",
        topology="tradeoff_decision",
    )
    assert "TiDB" not in THINKING_SYSTEM_PROMPT
    assert "PostgreSQL" not in THINKING_SYSTEM_PROMPT
    reconcile_hint = msgs_reconcile[-1]["content"].split("推翻归属提示：", 1)[-1]
    assert "推翻归属提示：" in msgs_reconcile[-1]["content"]
    assert "TiDB" not in reconcile_hint
    assert "PostgreSQL" not in reconcile_hint
    assert "推翻原因" in reconcile_hint

    msgs_normal = build_prefix_aligned_messages(
        [],
        current_body=f"{cell1}\n\n{cell2}",
        current_graph={"nodes": [], "edges": []},
        thinking_move="concluding",
        entry_mode="decision",
        topology="tradeoff_decision",
    )
    assert "推翻原因" in msgs_normal[-1]["content"]

    # 2) 负例：保留方案自身的真实缺点（如「但单机写入峰值受限」「不过本地只读副本会有复制延迟」）不得被误移
    legit_text = (
        "彻底推翻此前引入 TiDB 分布式数据库的错误方案。"
        "我们改为保留单机 PostgreSQL 并配合本地只读副本。不过本地只读副本存在复制延迟。"
    )
    q_opt = "我们改为保留单机 PostgreSQL 并配合本地只读副本"
    q_legit_con = "不过本地只读副本存在复制延迟"
    legit_graph = {
        "nodes": [
            {"id": "n1", "kind": "issue", "tag": "架构选型", "label": "数据库选型", "parent_id": None},
            {
                "id": "n2",
                "kind": "option",
                "tag": "候选路线",
                "label": "单机 PostgreSQL + 本地只读副本",
                "parent_id": "n1",
                "evidence": {"start": legit_text.index(q_opt), "end": legit_text.index(q_opt) + len(q_opt), "quote": q_opt},
            },
            {
                "id": "n3",
                "kind": "con",
                "tag": "风险短板",
                "label": "只读副本复制延迟",
                "parent_id": "n2",
                "evidence": {
                    "start": legit_text.index(q_legit_con),
                    "end": legit_text.index(q_legit_con) + len(q_legit_con),
                    "quote": q_legit_con,
                },
            },
        ],
        "edges": [
            {"id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""},
            {"id": "e_n2_n3", "from": "n2", "to": "n3", "relation": ""},
        ],
    }
    assert build_overturned_option_con_reparent_ops(legit_text, legit_graph) == []

    # 3) 负例：无推翻语境时，即使出现「因为…反而…」也不得移动 con
    no_overturn = "我们采用单机 PostgreSQL 并配合异步削峰，因为并发较高时锁竞争反而拖垮性能。"
    q_no_opt = "我们采用单机 PostgreSQL 并配合异步削峰"
    q_no_con = "并发较高时锁竞争反而拖垮性能"
    no_overturn_graph = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "数据库选型", "parent_id": None},
            {
                "id": "n2",
                "kind": "option",
                "label": "单机 PostgreSQL",
                "parent_id": "n1",
                "evidence": {"start": no_overturn.index(q_no_opt), "end": no_overturn.index(q_no_opt) + len(q_no_opt), "quote": q_no_opt},
            },
            {
                "id": "n3",
                "kind": "con",
                "label": "锁竞争拖垮性能",
                "parent_id": "n2",
                "evidence": {"start": no_overturn.index(q_no_con), "end": no_overturn.index(q_no_con) + len(q_no_con), "quote": q_no_con},
            },
        ],
        "edges": [
            {"id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""},
            {"id": "e_n2_n3", "from": "n2", "to": "n3", "relation": ""},
        ],
    }
    assert build_overturned_option_con_reparent_ops(no_overturn, no_overturn_graph) == []

    # 4) 端到端：模拟替换思考格 1（deletion_reconcile=True），n3 错挂在保留方案 n2 下 → 必须改挂至 n1（或已否决旧方案）并持久化
    async def _run() -> None:
        db = Database(tmp_path / "r1_4_overturn.db")
        try:
            old_body = "如果本次架构重构选择将核心订单流水迁移至 TiDB 分布式数据库，虽然能够突破单机写入瓶颈，但是会显著增加跨机房事务延迟。\n\n因此方案一采用纯内存映射索引。"
            old_graph = {
                "nodes": [
                    {"id": "old_n1", "kind": "issue", "label": "旧议题", "parent_id": None},
                ],
                "edges": [],
            }
            stream_client = _ScriptedStreamClient(
                [
                    {"op": "remove_node", "id": "old_n1"},
                    {
                        "op": "upsert_node",
                        "id": "n1",
                        "kind": "issue",
                        "tag": "架构选型",
                        "icon": "🔧",
                        "label": "数据库选型与架构优化",
                        "parent_id": None,
                        "quote": "彻底推翻此前引入 TiDB 分布式数据库和 PgBouncer 连接池的错误方案",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n2",
                        "kind": "option",
                        "tag": "候选路线",
                        "icon": "📦",
                        "label": "单机 PostgreSQL + 本地只读副本",
                        "parent_id": "n1",
                        "quote": "我们改为保留单机 PostgreSQL 并配合本地只读副本与异步消息削峰",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n3",
                        "kind": "con",
                        "tag": "风险短板",
                        "icon": "⚠️",
                        "label": "跨机房延迟拖垮交易",
                        "parent_id": "n2",
                        "quote": "跨机房延迟反而拖垮核心交易",
                    },
                    {"op": "upsert_edge", "id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""},
                    {"op": "upsert_edge", "id": "e_n2_n3", "from": "n2", "to": "n3", "relation": ""},
                ]
            )
            bundle = ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=stream_client)  # type: ignore[arg-type]
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r1-4",
                    "seq": 1,
                    "body": cell1,
                    "prev_body": old_body,
                    "current_graph": old_graph,
                    "auto_checkpoint": True,
                }
            )
            evs = [ev async for ev in iter_thinking_stream_events(db, bundle, req)]
            ckpt = next(ev.data["checkpoint"] for ev in evs if ev.event == "checkpoint")
            by_id = {n["id"]: n for n in ckpt["graph"]["nodes"]}
            edges = ckpt["graph"]["edges"]
            assert by_id["n3"]["parent_id"] == "n1", f"n3 misattached: {by_id['n3']}"
            assert by_id["n3"]["tag"] == "推翻原因"
            assert not any(e["from"] == "n2" and e["to"] == "n3" for e in edges)
            assert any(e["from"] == "n1" and e["to"] == "n3" for e in edges)
            assert build_overturned_option_con_reparent_ops(cell1, ckpt["graph"]) == []
        finally:
            db.close()

    asyncio.run(_run())

    # 5) 存在唯一已否决兄弟 option 时，应优先改挂到该已否决方案而非父 issue
    rejected_sibling_graph = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "数据库选型", "parent_id": None},
            {
                "id": "n_tidb",
                "kind": "option",
                "tag": "已否决",
                "label": "TiDB + PgBouncer",
                "parent_id": "n1",
                "evidence": {
                    "start": 0,
                    "end": len("彻底推翻此前引入 TiDB 分布式数据库和 PgBouncer 连接池的错误方案"),
                    "quote": "彻底推翻此前引入 TiDB 分布式数据库和 PgBouncer 连接池的错误方案",
                },
            },
            {
                "id": "n2",
                "kind": "option",
                "tag": "候选路线",
                "label": "单机 PostgreSQL + 本地只读副本",
                "parent_id": "n1",
                "evidence": {
                    "start": cell1.index("我们改为保留单机 PostgreSQL 并配合本地只读副本与异步消息削峰"),
                    "end": cell1.index("我们改为保留单机 PostgreSQL 并配合本地只读副本与异步消息削峰")
                    + len("我们改为保留单机 PostgreSQL 并配合本地只读副本与异步消息削峰"),
                    "quote": "我们改为保留单机 PostgreSQL 并配合本地只读副本与异步消息削峰",
                },
            },
            {
                "id": "n3",
                "kind": "con",
                "tag": "风险短板",
                "label": "跨机房延迟拖垮交易",
                "parent_id": "n2",
                "evidence": {
                    "start": cell1.index("跨机房延迟反而拖垮核心交易"),
                    "end": cell1.index("跨机房延迟反而拖垮核心交易") + len("跨机房延迟反而拖垮核心交易"),
                    "quote": "跨机房延迟反而拖垮核心交易",
                },
            },
        ],
        "edges": [],
    }
    rep_ops = build_overturned_option_con_reparent_ops(cell1, rejected_sibling_graph)
    n3_op = next(op for op in rep_ops if op.get("op") == "upsert_node" and op.get("id") == "n3")
    assert n3_op["parent_id"] == "n_tidb"
    assert n3_op["tag"] == "风险短板"


def test_bug_36f765_r1_5_parallel_sibling_options_trim_swallowed_prefix_and_keep_cut_isolation(tmp_path) -> None:
    """BUG-36f765-R1-5: 同格并行方案卡 n3/n5 不得吞并兄弟卡 n2/n4 前缀或共享导语，保证引文独立与剪切隔离。"""
    from server.thinking_graph import (
        build_prefix_aligned_messages,
        build_sibling_option_evidence_trim_ops,
    )

    cell1 = "如果本次架构重构选择将核心订单流水迁移至 TiDB 分布式数据库，虽然能够突破单机写入瓶颈，但是会显著增加跨机房事务延迟。"
    cell2 = "因此方案一采用纯内存映射索引，缺点是重启恢复极慢，而方案二引入分层磁盘快照机制，好处是崩溃恢复只需两秒并且冷启动内存减半，代价是多出约百分之二十的存储写放大。"
    cell3 = "此外还需要权衡读写分离代理层的部署方案：方案三使用 PgBouncer 事务级连接池，能够将千级并发连接收敛到几十个后端连接，但无法支持会话级临时表。方案四则直接上应用层分片中间件，吞吐更高但排障复杂度大幅上升。如果只看首期稳定性，我更关注连接池雪崩保护阈值。"
    body = f"{cell1}\n\n{cell2}\n\n{cell3}"

    msgs = build_prefix_aligned_messages(
        [],
        current_body=body,
        current_graph={"nodes": [], "edges": []},
        thinking_move="weighing",
        entry_mode="decision",
        topology="tradeoff_decision",
    )
    assert "并行" in msgs[-1]["content"] and "吞并" in msgs[-1]["content"]

    n2_q = "因此方案一采用纯内存映射索引，缺点是重启恢复极慢"
    n3_swallowed_q = cell2.rstrip("。")
    n4_intro_q = "此外还需要权衡读写分离代理层的部署方案：方案三使用 PgBouncer 事务级连接池，能够将千级并发连接收敛到几十个后端连接，但无法支持会话级临时表。"
    n5_swallowed_q = "此外还需要权衡读写分离代理层的部署方案：方案三使用 PgBouncer 事务级连接池，能够将千级并发连接收敛到几十个后端连接，但无法支持会话级临时表。方案四则直接上应用层分片中间件，吞吐更高但排障复杂度大幅上升"

    async def _run() -> None:
        db = Database(tmp_path / "r1_5_sibling_trim.db")
        try:
            stream_client = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n1",
                        "kind": "issue",
                        "tag": "架构选型",
                        "icon": "📦",
                        "label": "架构重构与TiDB迁移决策",
                        "parent_id": None,
                        "quote": "如果本次架构重构选择将核心订单流水迁移至 TiDB 分布式数据库",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n2",
                        "kind": "option",
                        "tag": "方案对比",
                        "icon": "⚡",
                        "label": "方案一：纯内存映射索引",
                        "parent_id": "n1",
                        "quote": n2_q,
                    },
                    {
                        "op": "upsert_node",
                        "id": "n3",
                        "kind": "option",
                        "tag": "方案对比",
                        "icon": "⚡",
                        "label": "方案二：分层磁盘快照",
                        "parent_id": "n1",
                        "quote": n3_swallowed_q,
                    },
                    {
                        "op": "upsert_node",
                        "id": "n4",
                        "kind": "option",
                        "tag": "部署方案",
                        "icon": "⚙️",
                        "label": "方案三：PgBouncer 事务级连接池",
                        "parent_id": "n1",
                        "quote": n4_intro_q,
                    },
                    {
                        "op": "upsert_node",
                        "id": "n5",
                        "kind": "option",
                        "tag": "部署方案",
                        "icon": "⚙️",
                        "label": "方案四：应用层分片中间件",
                        "parent_id": "n1",
                        "quote": n5_swallowed_q,
                    },
                    {"op": "upsert_edge", "id": "e12", "from": "n1", "to": "n2", "relation": ""},
                    {"op": "upsert_edge", "id": "e13", "from": "n1", "to": "n3", "relation": ""},
                    {"op": "upsert_edge", "id": "e14", "from": "n1", "to": "n4", "relation": ""},
                    {"op": "upsert_edge", "id": "e15", "from": "n1", "to": "n5", "relation": ""},
                ]
            )
            bundle = ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=stream_client)  # type: ignore[arg-type]
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r1-5",
                    "seq": 1,
                    "body": body,
                    "prev_body": "",
                    "auto_checkpoint": True,
                }
            )
            evs = [ev async for ev in iter_thinking_stream_events(db, bundle, req)]
            ckpt = next(ev.data["checkpoint"] for ev in evs if ev.event == "checkpoint")
            by_id = {n["id"]: n for n in ckpt["graph"]["nodes"]}

            for nid in ("n2", "n3", "n4", "n5"):
                ev = by_id[nid]["evidence"]
                assert body[ev["start"] : ev["end"]] == ev["quote"], f"{nid} slice mismatch"

            # n2/n3 无前缀重叠，n3 从「而方案二」起始
            assert by_id["n2"]["evidence"]["quote"].startswith("因此方案一")
            assert by_id["n3"]["evidence"]["quote"].startswith("而方案二")
            assert by_id["n3"]["evidence"]["start"] >= by_id["n2"]["evidence"]["end"]

            # n4 从「方案三」起始，n5 从「方案四则」起始，无前缀重叠
            assert by_id["n4"]["evidence"]["quote"].startswith("方案三使用")
            assert by_id["n5"]["evidence"]["quote"].startswith("方案四则")
            assert by_id["n5"]["evidence"]["start"] >= by_id["n4"]["evidence"]["end"]

            # 剪切方案三整句后，n4 引文消失而 n5 引文仍逐字完整存留
            cut_sentence = "方案三使用 PgBouncer 事务级连接池，能够将千级并发连接收敛到几十个后端连接，但无法支持会话级临时表。"
            body_after_cut = body.replace(cut_sentence, "")
            assert by_id["n4"]["evidence"]["quote"] not in body_after_cut
            assert by_id["n5"]["evidence"]["quote"] in body_after_cut

            # 幂等校验
            assert build_sibling_option_evidence_trim_ops(body, ckpt["graph"]) == []
        finally:
            db.close()

    asyncio.run(_run())

    # 逆序到达（n3 先于 n2 落图）及二元对比「TiDB 还是 CockroachDB」不误切
    rev_graph = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "选型", "parent_id": None},
            {
                "id": "n3",
                "kind": "option",
                "label": "方案二：分层磁盘快照",
                "parent_id": "n1",
                "evidence": {"start": body.index(n3_swallowed_q), "end": body.index(n3_swallowed_q) + len(n3_swallowed_q), "quote": n3_swallowed_q},
            },
            {
                "id": "n2",
                "kind": "option",
                "label": "方案一：纯内存映射索引",
                "parent_id": "n1",
                "evidence": {"start": body.index(n2_q), "end": body.index(n2_q) + len(n2_q), "quote": n2_q},
            },
        ],
        "edges": [],
    }
    rev_ops = build_sibling_option_evidence_trim_ops(body, rev_graph)
    n3_rev = next(op for op in rev_ops if op["id"] == "n3")
    assert n3_rev["evidence"]["quote"].startswith("而方案二")

    bin_text = "TiDB 还是 CockroachDB"
    bin_graph = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "数据库", "parent_id": None},
            {
                "id": "n2",
                "kind": "option",
                "label": "TiDB",
                "parent_id": "n1",
                "evidence": {"start": 0, "end": len(bin_text), "quote": bin_text},
            },
            {
                "id": "n3",
                "kind": "option",
                "label": "CockroachDB",
                "parent_id": "n1",
                "evidence": {"start": 0, "end": len(bin_text), "quote": bin_text},
            },
        ],
        "edges": [],
    }
    assert build_sibling_option_evidence_trim_ops(bin_text, bin_graph) == []


def test_bug_36f765_r2_2_fallback_ai_review_and_overturned_conclusion() -> None:
    """BUG-36f765-R2-2: 禁止宽泛子串「数据」误命中「数据库」，并在推翻结论 A 后替换正向肯定评价。"""
    from server.thinking_graph import (
        build_conclusion_reversal_ops,
        build_fallback_conclusion_ai_review,
        build_missing_conclusion_review_ops,
    )

    topic = "支付核心数据库分布式锁选型"
    review_a = build_fallback_conclusion_ai_review(
        "采用 Redis Redlock 方案",
        answer_quote="最终拍板结论 A：采用 Redis Redlock 方案，优先保证低延迟。",
        topic_label=topic,
    )
    review_b = build_fallback_conclusion_ai_review(
        "改用 etcd 租约方案",
        answer_quote="改判相反结论 B：正式改用 etcd 租约方案，宁可牺牲部分吞吐也必须保证 Raft 强一致性。",
        topic_label=topic,
    )
    for rev in (review_a, review_b):
        assert "前线经验反哺" not in rev
        assert "定制需求与标准产品" not in rev
        assert "技术主路径" in rev

    # 回归保护：FDE 与产品团队数据回流场景仍命中定制/标准产品边界提示
    fde_review = build_fallback_conclusion_ai_review(
        "FDE 促进产品数据回流与迭代",
        answer_quote="FDE应该能够促进产品团队的产品数据回流和迭代优化。",
        topic_label="FDE 与产品团队的边界划分",
    )
    assert "前线经验反哺" in fde_review

    # 被推翻的结论 A 必须更新 ai_review，不得继续保留正向肯定评价；且二次调用保持幂等
    cell1 = "核心议题：支付核心数据库分布式锁选型？最终拍板结论 A：采用 Redis Redlock 方案，优先保证低延迟。"
    cell2 = "彻底推翻结论 A：Redis Redlock 存在时钟漂移脑裂风险，绝对不能用于资金扣款。改判相反结论 B：正式改用 etcd 租约方案，宁可牺牲部分吞吐也必须保证 Raft 强一致性。"
    body = f"{cell1}\n\n{cell2}"
    c1_q = "采用 Redis Redlock 方案"
    c2_q = "正式改用 etcd 租约方案"
    graph = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": topic, "parent_id": None, "evidence": {"start": 5, "end": 5 + len(topic), "quote": topic}},
            {
                "id": "n2",
                "kind": "conclusion",
                "tag": "最终决策",
                "label": "Redis Redlock 方案",
                "parent_id": "n1",
                "evidence": {"start": body.index(c1_q), "end": body.index(c1_q) + len(c1_q), "quote": c1_q},
                "ai_review": "点出了前线经验反哺迭代的正向价值，但建议进一步界定定制需求与标准产品的准入边界，防止在交付压力下模糊职责。",
            },
            {
                "id": "n4",
                "kind": "conclusion",
                "tag": "改判决策",
                "label": "etcd 租约方案",
                "parent_id": "n1",
                "evidence": {"start": body.index(c2_q), "end": body.index(c2_q) + len(c2_q), "quote": c2_q},
                "ai_review": review_b,
            },
        ],
        "edges": [
            {"id": "e_n1_n2", "from": "n1", "to": "n2", "relation": "结论"},
            {"id": "e_n1_n4", "from": "n1", "to": "n4", "relation": "改判"},
        ],
    }
    ov_ops = build_conclusion_reversal_ops(body, graph, prev_node_ids={"n1", "n2"})
    n2_ov = next(op for op in ov_ops if op.get("op") == "upsert_node" and op.get("id") == "n2")
    assert n2_ov["tag"] == "已被推翻"
    assert "已被" in n2_ov["ai_review"] and "推翻" in n2_ov["ai_review"]
    assert "正向价值" not in n2_ov["ai_review"]

    # 幂等校验
    from server.thinking_graph import apply_graph_op

    after_graph = graph
    for op in ov_ops:
        after_graph = apply_graph_op(after_graph, op)
    assert build_conclusion_reversal_ops(body, after_graph, prev_node_ids={"n1", "n2"}) == []

    # 缺 ai_review 且已标为「已被推翻」的结论卡不得补齐正向肯定评价
    overturned_missing_review = {
        "nodes": [
            {
                "id": "n2",
                "kind": "conclusion",
                "tag": "已被推翻",
                "label": "Redis Redlock 方案",
                "parent_id": "n1",
                "evidence": {"start": body.index(c1_q), "end": body.index(c1_q) + len(c1_q), "quote": c1_q},
            }
        ],
        "edges": [],
    }
    fill_ops = build_missing_conclusion_review_ops(overturned_missing_review)
    assert len(fill_ops) == 1
    assert "已被" in fill_ops[0]["ai_review"] and "推翻" in fill_ops[0]["ai_review"]
    assert "正向价值" not in fill_ops[0]["ai_review"]


def test_bug_36f765_r2_3_hard_constraint_sla_not_inverted_to_pro() -> None:
    """BUG-36f765-R2-3: 强制前提/硬约束中的 SLA 上限不得被反转为绿色 pro「性能优势」。"""
    from server.thinking_graph import (
        build_prefix_aligned_messages,
        parse_and_validate_graph_op,
    )

    cell1 = "核心议题：分布式锁选型？硬约束：绝对不能发生脑裂导致重复扣款，故障切换必须在3秒内完成。"
    cell2 = "关键问题：如何挑选跨节点互斥锁方案？强制前提：严禁双主写冲突引发二次扣费，容灾倒换耗时不得超过3000毫秒。"
    body = f"{cell1}\n\n{cell2}"

    n5_op = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n5",
                "kind": "pro",
                "tag": "性能优势",
                "icon": "⏱️",
                "label": "故障切换快",
                "parent_id": "n1",
                "quote": "容灾倒换耗时不得超过3000毫秒",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
    )
    assert n5_op is not None
    assert n5_op["kind"] == "fact"
    assert n5_op["tag"] == "约束事实"
    assert n5_op["label"] != "故障切换快"
    assert "3000毫秒" in n5_op["label"]

    # 同样拦截格 1 的「故障切换必须在3秒内完成」
    c1_op = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n_c1",
                "kind": "pro",
                "tag": "性能优势",
                "icon": "⚡",
                "label": "秒级切换",
                "parent_id": "n1",
                "quote": "故障切换必须在3秒内完成",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
    )
    assert c1_op is not None
    assert c1_op["kind"] == "fact"
    assert c1_op["tag"] == "约束事实"

    # 负向对照：明确已达成的正向性能表述仍保留为 pro
    pos_body = "对比方案 A 和方案 B：方案 A 故障切换快，实测仅需 200ms。"
    pos_op = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n_pos",
                "kind": "pro",
                "tag": "性能优势",
                "icon": "⚡",
                "label": "故障切换快",
                "parent_id": "n2",
                "quote": "方案 A 故障切换快，实测仅需 200ms",
            },
            ensure_ascii=False,
        ),
        pos_body,
        existing_ghost_ids=set(),
    )
    assert pos_op is not None
    assert pos_op["kind"] == "pro"

    # Live turn 提示覆盖硬约束语义保真，且不污染未含约束的段落
    msgs = build_prefix_aligned_messages(
        [],
        current_body=body,
        prev_body=cell1,
        current_graph={"nodes": [{"id": "n1", "kind": "issue", "label": "分布式锁选型", "parent_id": None}], "edges": []},
    )
    assert "不得超过" in msgs[-1]["content"] and "约束事实" in msgs[-1]["content"]


def test_bug_36f765_r2_4_elided_con_quotes_preserved_and_contrast_prompt(tmp_path) -> None:
    """BUG-36f765-R2-4: 候选方案正反权衡句中跳过中间文字的 pro/con 连续性引文须恢复为精确短板切片，严禁静默丢弃或放行幻觉。"""
    from server.thinking_graph import (
        THINKING_SYSTEM_PROMPT,
        build_prefix_aligned_messages,
        parse_and_validate_graph_op,
    )

    cell2 = (
        "核心议题：分布式锁选型？硬约束：不能出现脑裂导致重复扣款。"
        "候选方案：Redis Redlock 延迟低但依赖时钟同步；etcd 租约基于 Raft 强一致但吞吐偏低。"
    )
    body = f"\n\n{cell2}"

    async def _run() -> None:
        db = Database(tmp_path / "r2_4_elided_con.db")
        try:
            scripted = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n1",
                        "kind": "issue",
                        "tag": "选型决策",
                        "icon": "🧭",
                        "label": "分布式锁选型",
                        "parent_id": None,
                        "quote": "分布式锁选型？硬约束：不能出现脑裂导致重复扣款",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n2",
                        "kind": "option",
                        "tag": "候选方案",
                        "icon": "⚡",
                        "label": "Redis Redlock",
                        "parent_id": "n1",
                        "quote": "Redis Redlock 延迟低但依赖时钟同步",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n3",
                        "kind": "option",
                        "tag": "候选方案",
                        "icon": "🧠",
                        "label": "etcd 租约",
                        "parent_id": "n1",
                        "quote": "etcd 租约基于 Raft 强一致但吞吐偏低",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n4",
                        "kind": "con",
                        "tag": "风险短板",
                        "icon": "⚠️",
                        "label": "依赖时钟同步",
                        "parent_id": "n2",
                        "quote": "Redis Redlock 依赖时钟同步",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n5",
                        "kind": "pro",
                        "tag": "性能优势",
                        "icon": "⏱️",
                        "label": "延迟低",
                        "parent_id": "n2",
                        "quote": "Redis Redlock 延迟低",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n6",
                        "kind": "pro",
                        "tag": "一致性保障",
                        "icon": "🛡️",
                        "label": "强一致性",
                        "parent_id": "n3",
                        "quote": "etcd 租约基于 Raft 强一致",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n7",
                        "kind": "con",
                        "tag": "风险短板",
                        "icon": "⚠️",
                        "label": "吞吐偏低",
                        "parent_id": "n3",
                        "quote": "etcd 租约吞吐偏低",
                    },
                ]
            )
            bundle = ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=scripted)  # type: ignore[arg-type]
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-10-02",
                    "seq": 1,
                    "body": body,
                    "prev_body": "",
                    "current_graph": {"nodes": [], "edges": []},
                    "auto_checkpoint": True,
                }
            )
            evs = [ev async for ev in iter_thinking_stream_events(db, bundle, req)]
            nodes_by_id = {
                ev.data["op"]["id"]: ev.data["op"]
                for ev in evs
                if ev.event == "graph_op" and ev.data["op"].get("op") == "upsert_node"
            }
            assert set(nodes_by_id.keys()) == {"n1", "n2", "n3", "n4", "n5", "n6", "n7"}
            assert nodes_by_id["n4"]["kind"] == "con"
            assert nodes_by_id["n4"]["parent_id"] == "n2"
            assert nodes_by_id["n4"]["evidence"]["quote"] == "依赖时钟同步"
            assert body[nodes_by_id["n4"]["evidence"]["start"] : nodes_by_id["n4"]["evidence"]["end"]] == "依赖时钟同步"
            assert nodes_by_id["n7"]["kind"] == "con"
            assert nodes_by_id["n7"]["parent_id"] == "n3"
            assert nodes_by_id["n7"]["evidence"]["quote"] == "吞吐偏低"
            assert body[nodes_by_id["n7"]["evidence"]["start"] : nodes_by_id["n7"]["evidence"]["end"]] == "吞吐偏低"
        finally:
            db.close()

    asyncio.run(_run())

    # 3 段跳字、省略号/冒号分隔及改写短标题均应精准恢复到短板子句切片
    for raw_id, label, quote, expected_quote in (
        ("c_3seg", "吞吐偏低", "etcd 租约 Raft 吞吐偏低", "吞吐偏低"),
        ("c_ellipsis", "依赖时钟同步", "Redis Redlock ... 依赖时钟同步", "依赖时钟同步"),
        ("c_colon", "时钟同步风险", "Redis Redlock：依赖时钟同步", "依赖时钟同步"),
        ("c_mid", "吞吐偏低", "etcd 租约基于 Raft 吞吐偏低", "吞吐偏低"),
    ):
        op = parse_and_validate_graph_op(
            json.dumps(
                {
                    "op": "upsert_node",
                    "id": raw_id,
                    "kind": "con",
                    "tag": "风险短板",
                    "icon": "⚠️",
                    "label": label,
                    "parent_id": "n2",
                    "quote": quote,
                },
                ensure_ascii=False,
            ),
            body,
            existing_ghost_ids=set(),
        )
        assert op is not None and isinstance(op.get("evidence"), dict)
        assert op["evidence"]["quote"] == expected_quote
        assert body[op["evidence"]["start"] : op["evidence"]["end"]] == expected_quote

    # 3 字短尾前紧邻转折词「但」时回扩为 4 字「但吞吐低」，避免被未闭合短碎片守卫误删
    short_body = "候选方案：方案 A 延迟低但吞吐低。"
    short_op = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "c_short",
                "kind": "con",
                "tag": "风险短板",
                "icon": "⚠️",
                "label": "吞吐低",
                "parent_id": "n2",
                "quote": "方案 A 吞吐低",
            },
            ensure_ascii=False,
        ),
        short_body,
        existing_ghost_ids=set(),
    )
    assert short_op is not None and isinstance(short_op.get("evidence"), dict)
    assert short_op["evidence"]["quote"] == "但吞吐低"
    assert short_body[short_op["evidence"]["start"] : short_op["evidence"]["end"]] == "但吞吐低"

    # 负向防幻觉对照：虚构短板、跨方案拼合、标题与恢复切片零重合均不得恢复 evidence
    for label, quote in (
        ("不支持集群", "Redis Redlock 不支持集群"),
        ("运维成本高", "etcd 租约运维成本高"),
        ("吞吐偏低", "Redis Redlock 吞吐偏低"),
        ("不支持集群", "Redis Redlock 依赖时钟同步"),
    ):
        neg_op = parse_and_validate_graph_op(
            json.dumps(
                {
                    "op": "upsert_node",
                    "id": "c_neg",
                    "kind": "con",
                    "tag": "风险短板",
                    "icon": "⚠️",
                    "label": label,
                    "parent_id": "n2",
                    "quote": quote,
                },
                ensure_ascii=False,
            ),
            body,
            existing_ghost_ids=set(),
        )
        assert neg_op is not None
        assert "evidence" not in neg_op

    # 提示词保持领域无关，同时覆盖正反权衡连续引文要求；非权衡轮不注入额外提示
    assert "Redis" not in THINKING_SYSTEM_PROMPT and "etcd" not in THINKING_SYSTEM_PROMPT
    assert "跳过中间文字" in THINKING_SYSTEM_PROMPT
    tradeoff_msgs = build_prefix_aligned_messages(
        [],
        current_body=body,
        current_graph={"nodes": [], "edges": []},
    )
    assert "跳过中间文字" in tradeoff_msgs[-1]["content"]
    plain_msgs = build_prefix_aligned_messages(
        [],
        current_body="今天早上散步二十分钟，天气不错。",
        current_graph={"nodes": [], "edges": []},
    )
    assert "正反权衡完整性与连续引文提示" not in plain_msgs[-1]["content"]


def test_r3_1_formula_unicode_restore_semantic_dedup_and_parent_mounting():
    """BUG-36f765-R3-1: Unicode/斜杠降级公式还原并恢复 evidence，语义去重抑制重复 f_formula_*，并将无 evidence 数学议题下的公式正确挂载。"""
    from server.thinking_graph import (
        build_missing_formula_fallback_ops,
        clean_latex_expression,
        parse_and_validate_graph_op,
    )

    body_1003 = (
        "推导 KV Cache 显存上界与注意力缩放因子："
        r"当序列长度满足 $L \le \sqrt{\frac{2 M_{kv}}{d_h \cdot n_{layers}}}$ 且缩放系数 "
        r"$\alpha = \frac{1}{\sqrt{d_k}}$ 时，总显存占用 "
        r"$M_{total} = \frac{2 b s h l}{1024^3} + \sqrt{d_k \cdot \epsilon} \le 48\text{ GB}$。"
    )
    degraded_n5 = r"L \le √(2 M_{kv}/(d_h \cdot n_{layers})); α = 1/√d_k; M_{total} = (2 b s h l)/1024³ + √(d_k \cdot ε) \le 48\text{ GB}"
    cleaned_n5 = clean_latex_expression(degraded_n5)
    assert "√" not in cleaned_n5
    assert "α" not in cleaned_n5
    assert "ε" not in cleaned_n5
    assert "³" not in cleaned_n5
    assert r"\alpha" in cleaned_n5 and r"\epsilon" in cleaned_n5 and r"1024^3" in cleaned_n5

    op_n5 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n5",
                "kind": "formula",
                "tag": "显存推导",
                "icon": "∑",
                "label": "KV Cache 显存上界推导",
                "parent_id": None,
                "quote": None,
                "latex": degraded_n5,
            },
            ensure_ascii=False,
        ),
        body_1003,
        existing_ghost_ids=set(),
    )
    assert op_n5 is not None and op_n5["kind"] == "formula"
    assert r"\frac{2 M_{kv}}{d_h \cdot n_{layers}}" in op_n5["latex"]
    assert r"\frac{1}{\sqrt{d_k}}" in op_n5["latex"]
    assert r"\frac{2 b s h l}{1024^3}" in op_n5["latex"]
    assert isinstance(op_n5.get("evidence"), dict)
    ev = op_n5["evidence"]
    assert body_1003[ev["start"] : ev["end"]] == ev["quote"]

    # 已含语义等价（哪怕仍是未恢复 Unicode/斜杠旧形态）的公式卡时，fallback 不得重复建卡
    legacy_graph = {
        "nodes": [
            {
                "id": "n5",
                "kind": "formula",
                "tag": "显存推导",
                "label": "KV Cache 显存上界推导",
                "parent_id": None,
                "latex": degraded_n5,
            }
        ],
        "edges": [],
    }
    assert build_missing_formula_fallback_ops(body_1003, legacy_graph, focus_delta=body_1003) == []

    # 2026-10-10：n4 为缺 evidence 的数学推导 issue 节点，fallback 抽取的 f_formula_* 须挂载到 n4 下
    body_1010 = (
        "周六江边散步吹着微风很放松，整个人轻松了不少。\n\n"
        "核心网关 Redis Cluster 在主节点 OOM 触发 Failover 时出现写入黑洞，建议调整拓扑刷新周期。\n\n"
        "推导注意力矩阵误差与显存上界："
        r"若温度系数满足 $\tau = \frac{1}{\sqrt{d_k}}$ 且残差缩放 "
        r"$\gamma \le \sqrt{\frac{2}{L \cdot d_m}}$，则总误差满足 "
        r"$E = \sum_{i=1}^{N} \frac{a_i^2}{\sqrt{b_i^2 + c_i^2}}$。"
    )
    graph_1010 = {
        "nodes": [
            {"id": "n1", "kind": "fact", "tag": "日常随笔", "label": "周六江边散步", "parent_id": None},
            {
                "id": "n2",
                "kind": "issue",
                "tag": "系统排查",
                "label": "Redis Cluster 故障复盘",
                "parent_id": None,
                "evidence": {
                    "start": body_1010.index("核心网关"),
                    "end": body_1010.index("核心网关") + len("核心网关 Redis Cluster 在主节点 OOM 触发 Failover 时出现写入黑洞"),
                    "quote": "核心网关 Redis Cluster 在主节点 OOM 触发 Failover 时出现写入黑洞",
                },
            },
            {
                "id": "n4",
                "kind": "issue",
                "tag": "数学推导",
                "label": "注意力矩阵误差与显存上界推导",
                "parent_id": None,
            },
        ],
        "edges": [],
    }
    fb_1010 = build_missing_formula_fallback_ops(body_1010, graph_1010, focus_delta=body_1010)
    assert len(fb_1010) == 3
    assert all(op["parent_id"] == "n4" for op in fb_1010)


def test_r3_2_rejects_truncated_latex_macro_and_backslash_stripped_ai_card():
    """BUG-36f765-R3-2: 拦截截断/未知 LaTeX 宏（如 \\fr），防止渲染亮红报错宏及静默吞反斜杠为 E = fr。"""
    from server.thinking_graph import (
        clean_latex_expression,
        extract_explicit_formula_candidates,
        parse_and_validate_graph_op,
    )

    body = r"边界公式检查：截断宏 $E = \fr$，合法长公式 $\prod_{i=1}^{n} \left(1 + \frac{x_i^2}{\sqrt{\alpha_i^2 + \beta_i^2}}\right) \ge \sum_{k=1}^{m} \frac{\ln(1 + k \cdot \gamma_k)}{\sqrt{k^2 + \epsilon_k}}$。"

    assert clean_latex_expression(r"E = \fr") == ""
    assert clean_latex_expression("E = \x0cr") == ""
    assert clean_latex_expression(r"E = \sq") == ""
    assert clean_latex_expression(r"E = \al") == ""
    assert clean_latex_expression(r"E = \lef(x\righ)") == ""
    assert clean_latex_expression("E = \\") == ""
    assert clean_latex_expression(r"L \le \sqrt{\frac{2 M_{kv}}{d_h \cdot n_{layers}}}") != ""
    assert clean_latex_expression(r"\operatorname{softmax}(x) + \mathbb{R}") != ""
    assert clean_latex_expression("\\begin{aligned}\na &= 1 \\\\\nb &= 2\n\\end{aligned}") != ""

    import re

    cands = extract_explicit_formula_candidates(body)
    assert len(cands) == 1
    assert r"\prod_{i=1}^{n}" in cands[0]["latex"]
    assert all(re.search(r"\\fr(?![A-Za-z])", c["latex"]) is None for c in cands)

    n4 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n4",
                "kind": "formula",
                "tag": "公式缺陷",
                "icon": "⚠️",
                "label": "截断宏错误",
                "parent_id": "n1",
                "quote": r"截断宏 $E = \fr$",
                "latex": "E = fr",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
    )
    assert n4 is not None
    assert n4["kind"] == "fact"
    assert not n4.get("latex")

    # 即使 AI 未附 quote，正文含截断宏 $E = \fr$ 时也不得放行静默吞反斜杠后的 E = fr
    n4_no_quote = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n4_nq",
                "kind": "formula",
                "tag": "公式缺陷",
                "icon": "⚠️",
                "label": "截断宏错误",
                "parent_id": "n1",
                "quote": None,
                "latex": "E = fr",
            },
            ensure_ascii=False,
        ),
        body,
        existing_ghost_ids=set(),
    )
    assert n4_no_quote is not None
    assert n4_no_quote["kind"] == "fact"
    assert not n4_no_quote.get("latex")


def test_r3_3_mixed_paste_never_uses_daily_note_as_parent_of_options_or_formulas(tmp_path):
    """BUG-36f765-R3-3: 单格混排粘贴时，纯生活随笔 n1 必须保持独立 fact 根节点，不得挂载 CRDT/OT 选型与数学公式。"""
    from server.thinking_graph import build_prefix_aligned_messages

    para_daily = "阳台桂花开了，午后阳光照进来，橘猫蜷在椅子上打盹，心情很轻盈。"
    para_tech = (
        "实时协作文档引擎选型：方案 A 是基于 Yjs 的 CRDT，离线合并丝滑且无需中心仲裁，"
        "但长历史状态文档的内存膨胀明显；方案 B 是基于 ShareDB 的 OT，服务端存储紧凑且权限审计简单，"
        "但弱网断线重连时冲突合并复杂度较高。"
    )
    para_math = (
        r"收敛速率上界推导：设步长为 $\eta = \frac{1}{\sqrt{T}}$，"
        r"Lipschitz 常数满足 $L \le \frac{\beta}{\sqrt{1 - \rho^2}}$，"
        r"则平均遗憾满足 $R_T / T \le \sqrt{\frac{2 L D^2}{T}} + \frac{\sigma^2}{2 \sqrt{T}}$。"
    )
    body = f"{para_daily}\n\n{para_tech}\n\n{para_math}"

    msgs = build_prefix_aligned_messages([], current_body=body, current_graph={"nodes": [], "edges": []})
    assert "日常随笔" in msgs[-1]["content"]
    assert "作为父节点" in msgs[-1]["content"]

    async def _run() -> None:
        db = Database(tmp_path / "r3_3_daily_parent.db")
        try:
            bundle = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=_ScriptedStreamClient(
                    [
                        {
                            "op": "upsert_node",
                            "id": "n1",
                            "kind": "issue",
                            "tag": "日常随笔",
                            "icon": "🌿",
                            "label": "复盘与梳理今日事务",
                            "parent_id": None,
                            "quote": para_daily,
                        },
                        {
                            "op": "upsert_node",
                            "id": "n2",
                            "kind": "option",
                            "tag": "方案对比",
                            "icon": "⚡",
                            "label": "方案 A：Yjs CRDT",
                            "parent_id": "n1",
                            "quote": "方案 A 是基于 Yjs 的 CRDT，离线合并丝滑且无需中心仲裁，但长历史状态文档的内存膨胀明显",
                        },
                        {
                            "op": "upsert_node",
                            "id": "n3",
                            "kind": "option",
                            "tag": "方案对比",
                            "icon": "🧱",
                            "label": "方案 B：ShareDB OT",
                            "parent_id": "n1",
                            "quote": "方案 B 是基于 ShareDB 的 OT，服务端存储紧凑且权限审计简单，但弱网断线重连时冲突合并复杂度较高",
                        },
                        {
                            "op": "upsert_node",
                            "id": "n4",
                            "kind": "formula",
                            "tag": "收敛速率推导",
                            "icon": "∑",
                            "label": "收敛速率上界推导",
                            "parent_id": "n1",
                            "quote": None,
                            "latex": r"η = 1/√T; L \le β/√(1 - ρ^2); R_T / T \le √(2 L D^2/T) + σ^2/(2 √T)",
                        },
                        {"op": "upsert_edge", "id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""},
                        {"op": "upsert_edge", "id": "e_n1_n3", "from": "n1", "to": "n3", "relation": ""},
                        {"op": "upsert_edge", "id": "e_n1_n4", "from": "n1", "to": "n4", "relation": ""},
                    ]
                ),  # type: ignore[arg-type]
            )
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-10-11",
                    "seq": 1,
                    "body": body,
                    "prev_body": "",
                    "auto_checkpoint": True,
                }
            )
            evs = [ev async for ev in iter_thinking_stream_events(db, bundle, req)]
            ckpt = next(ev.data["checkpoint"] for ev in evs if ev.event == "checkpoint")
            by_id = {n["id"]: n for n in ckpt["graph"]["nodes"]}
            edges = ckpt["graph"]["edges"]

            assert by_id["n1"]["kind"] == "fact"
            assert by_id["n1"]["tag"] == "日常随笔"
            assert by_id["n1"]["parent_id"] is None
            assert by_id["n2"]["parent_id"] is None
            assert by_id["n3"]["parent_id"] is None
            assert by_id["n4"]["parent_id"] is None
            assert not any(e["from"] == "n1" for e in edges)
            assert not any(nid.startswith("f_formula_") for nid in by_id)
            assert r"\frac{1}{\sqrt{T}}" in by_id["n4"]["latex"]
            assert r"\frac{\beta}{\sqrt{1 - \rho^2}}" in by_id["n4"]["latex"]
            assert isinstance(by_id["n4"].get("evidence"), dict)
        finally:
            db.close()

    asyncio.run(_run())


def test_bug_36f765_r3_7_incident_fact_downgrade_and_attention_hallucination_guard(tmp_path) -> None:
    """BUG-36f765-R3-7: 客观故障根因事实不得误标 conclusion 触发 ai_review，且微范例去词汇化并拦截「注意力机制」混合幻觉标题。"""
    from server.thinking_graph import (
        THINKING_SYSTEM_PROMPT,
        TOPOLOGY_POLICIES,
        build_prefix_aligned_messages,
        is_hallucinated_prompt_example_node,
        parse_and_validate_graph_op,
    )

    # 1) concept_hierarchy 与 causal_derivation 微范例不得残留「注意力机制 / 缩放因子推导」等具体术语
    concept_micro = TOPOLOGY_POLICIES["concept_hierarchy"].micro_example
    causal_micro = TOPOLOGY_POLICIES["causal_derivation"].micro_example
    assert "【本轮 3 层拓扑微范例 · concept_hierarchy】" in concept_micro
    assert "【本轮 3 层拓扑微范例 · causal_derivation】" in causal_micro
    for leaked in ("理解注意力机制", "注意力机制", "前代模型三大瓶颈", "RNN 串行难并行", "LSTM 仍有容量瓶颈", "CNN 感受野受限"):
        assert leaked not in concept_micro
    for leaked in ("缩放因子推导", "点积方差等于 d_k", "除以√d_k稳定梯度", "d_k=64未缩放梯度归零"):
        assert leaked not in causal_micro
    assert "缩放点积注意力公式" not in THINKING_SYSTEM_PROMPT.split("【对照范例 1")[0]

    # 2) 2026-10-10 Redis Cluster 故障复盘：客观根因句 n2 降级为 fact 且无 ai_review；明确「建议…」的 n3 保留为 conclusion
    cell1_1010 = (
        "周六傍晚一个人沿着江边慢走，风很轻，空气里带着雨后青草的味道。"
        "天边晚霞慢慢变成淡紫和橘粉，我在长椅上发了二十分钟呆，什么计划也不想，只觉得心里安静又松弛。"
    )
    cell2_1010 = (
        "核心网关 Redis Cluster 在主节点 OOM 触发 Failover 时出现 4.2 秒写入黑洞："
        "从节点提升后未及时同步分片槽位表，且客户端连接池仍在向旧主重试导致雪崩。"
        "建议开启 cluster-require-full-coverage no，并将客户端拓扑刷新周期收紧到 200ms。"
    )
    body_1010 = f"{cell1_1010}\n\n{cell2_1010}"

    msgs_incident = build_prefix_aligned_messages(
        [],
        current_body=body_1010,
        current_graph={"nodes": [], "edges": []},
        topology="free_reflection",
    )
    assert "客观故障现象" in msgs_incident[-1]["content"]
    assert 'kind="fact"' in msgs_incident[-1]["content"]

    n2_parsed = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n2",
                "kind": "conclusion",
                "tag": "故障根因",
                "icon": "💡",
                "label": "主从切换同步延迟",
                "parent_id": "n1",
                "quote": "从节点提升后未及时同步分片槽位表",
                "ai_review": "指出了同步延迟，但未量化槽位刷新耗时。",
            },
            ensure_ascii=False,
        ),
        body_1010,
        existing_ghost_ids=set(),
    )
    assert n2_parsed is not None
    assert n2_parsed["kind"] == "fact"
    assert n2_parsed["tag"] == "故障根因"
    assert "ai_review" not in n2_parsed

    # 量化故障现象即使被标为 conclusion 也应降级为 fact 且剥离 ai_review
    n_phenom = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n2b",
                "kind": "conclusion",
                "tag": "核心结论",
                "icon": "💡",
                "label": "主节点 OOM 触发 4.2 秒写入黑洞",
                "parent_id": "n1",
                "quote": "主节点 OOM 触发 Failover 时出现 4.2 秒写入黑洞",
                "ai_review": "现象明确但缺少监控证据。",
            },
            ensure_ascii=False,
        ),
        body_1010,
        existing_ghost_ids=set(),
    )
    assert n_phenom is not None
    assert n_phenom["kind"] == "fact"
    assert "ai_review" not in n_phenom

    # 明确带「建议…」的优化建议 n3 必须保留为 conclusion 且保留 ai_review
    n3_parsed = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n3",
                "kind": "conclusion",
                "tag": "优化方案",
                "icon": "💡",
                "label": "客户端拓扑刷新优化",
                "parent_id": "n1",
                "quote": "将客户端拓扑刷新周期收紧到 200ms",
                "ai_review": "缩短了故障感知窗口，但高频刷新可能增加集群元数据负载。",
            },
            ensure_ascii=False,
        ),
        body_1010,
        existing_ghost_ids=set(),
    )
    assert n3_parsed is not None
    assert n3_parsed["kind"] == "conclusion"
    assert "ai_review" in n3_parsed

    # 负向对照：明确包含个人判断措辞（「我认为故障根因是…」）的句子仍保留 conclusion
    subjective_body = "我认为这次故障根因是从节点提升后未及时同步分片槽位表。"
    n_subj = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n_subj",
                "kind": "conclusion",
                "tag": "故障根因",
                "icon": "💡",
                "label": "根因在于同步延迟",
                "parent_id": "n1",
                "quote": "从节点提升后未及时同步分片槽位表",
                "ai_review": "抓住了同步滞后线索，但仍需排查网络分区或 GC 停顿反例。",
            },
            ensure_ascii=False,
        ),
        subjective_body,
        existing_ghost_ids=set(),
    )
    assert n_subj is not None
    assert n_subj["kind"] == "conclusion"
    assert "ai_review" in n_subj

    # 3) 2026-10-12 边界公式文本不含「注意力」时，拦截/清洗混合幻觉标题「注意力机制公式规范性检查」
    body_1012 = (
        r"边界公式检查：空公式 $ $ 与 $$$$，缺失分母分式 $\frac{a}{}$，"
        r"未闭合根号 $\sqrt{\frac{x + 1}{2}$，截断宏 $E = \fr$，"
        r"合法长公式 $\prod_{i=1}^{n} \left(1 + \frac{x_i^2}{\sqrt{\alpha_i^2 + \beta_i^2}}\right) "
        r"\ge \sum_{k=1}^{m} \frac{\ln(1 + k \cdot \gamma_k)}{\sqrt{k^2 + \epsilon_k}}$。"
    )
    assert is_hallucinated_prompt_example_node(
        {"kind": "issue", "origin": "body", "label": "注意力机制公式规范性检查"},
        body_1012,
    )
    # 正向对照：原文确实讨论注意力机制时不得误判为幻觉
    assert not is_hallucinated_prompt_example_node(
        {"kind": "issue", "origin": "body", "label": "注意力机制公式规范性检查"},
        "Transformer 注意力机制公式规范性检查。",
    )

    n1_1012 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n1",
                "kind": "issue",
                "tag": "公式审查",
                "icon": "🔍",
                "label": "注意力机制公式规范性检查",
                "parent_id": None,
                "quote": "边界公式检查",
            },
            ensure_ascii=False,
        ),
        body_1012,
        existing_ghost_ids=set(),
    )
    assert n1_1012 is not None
    assert "注意力" not in n1_1012["label"]
    assert n1_1012["label"] == "边界公式检查"

    # 若剥离范例词后仍与正文有 >=2 个非泛型词元重叠，则保留剥离后的简洁标题
    n1_1012_blended = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n1_b",
                "kind": "issue",
                "tag": "注意力定义",
                "icon": "🔍",
                "label": "注意力机制边界公式检查",
                "parent_id": None,
                "quote": "边界公式检查：空公式 $ $ 与 $$$$",
            },
            ensure_ascii=False,
        ),
        body_1012,
        existing_ghost_ids=set(),
    )
    assert n1_1012_blended is not None
    assert n1_1012_blended["label"] == "边界公式检查"
    assert n1_1012_blended["tag"] == "核心要点"

    # 无 quote 且纯范例复读的「理解注意力机制」直接拦截
    assert (
        parse_and_validate_graph_op(
            json.dumps(
                {
                    "op": "upsert_node",
                    "id": "n_halluc",
                    "kind": "issue",
                    "tag": "注意力定义",
                    "icon": "📐",
                    "label": "理解注意力机制",
                    "parent_id": None,
                    "quote": None,
                },
                ensure_ascii=False,
            ),
            body_1012,
            existing_ghost_ids=set(),
        )
        is None
    )

    # 端到端流式管线校验：n2 降级为 fact 且 build_missing_conclusion_review_ops 不会为其补回 ai_review
    async def _run_stream() -> None:
        db = Database(tmp_path / "r3_7_incident.db")
        try:
            bundle = ThinkingEngineBundle(
                gate_client=_StubGateClient(),
                stream_client=_ScriptedStreamClient(
                    [
                        {
                            "op": "upsert_node",
                            "id": "n1",
                            "kind": "issue",
                            "tag": "系统复盘",
                            "icon": "🔍",
                            "label": "Redis Cluster 故障复盘与优化建议",
                            "parent_id": None,
                            "quote": "核心网关 Redis Cluster 在主节点 OOM 触发 Failover 时出现 4.2 秒写入黑洞",
                        },
                        {
                            "op": "upsert_node",
                            "id": "n2",
                            "kind": "conclusion",
                            "tag": "故障根因",
                            "icon": "💡",
                            "label": "主从切换同步延迟",
                            "parent_id": "n1",
                            "quote": "从节点提升后未及时同步分片槽位表",
                            "ai_review": "过度挑刺的评价。",
                        },
                        {
                            "op": "upsert_node",
                            "id": "n3",
                            "kind": "conclusion",
                            "tag": "优化方案",
                            "icon": "💡",
                            "label": "客户端拓扑刷新优化",
                            "parent_id": "n1",
                            "quote": "将客户端拓扑刷新周期收紧到 200ms",
                            "ai_review": "缩短了感知延迟，但需关注元数据刷新流量开销。",
                        },
                        {"op": "upsert_edge", "id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""},
                        {"op": "upsert_edge", "id": "e_n1_n3", "from": "n1", "to": "n3", "relation": ""},
                    ]
                ),  # type: ignore[arg-type]
            )
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-10-10-r37",
                    "seq": 1,
                    "body": body_1010,
                    "prev_body": cell1_1010,
                    "auto_checkpoint": True,
                }
            )
            evs = [ev async for ev in iter_thinking_stream_events(db, bundle, req)]
            ckpt = next(ev.data["checkpoint"] for ev in evs if ev.event == "checkpoint")
            by_id = {n["id"]: n for n in ckpt["graph"]["nodes"]}
            assert by_id["n2"]["kind"] == "fact"
            assert not by_id["n2"].get("ai_review")
            assert by_id["n3"]["kind"] == "conclusion"
            assert by_id["n3"].get("ai_review")
        finally:
            db.close()

    asyncio.run(_run_stream())


def test_r4_final_drain_5_prepending_zwj_emoji_and_keycap_newlines_skips_gate_and_reanchors(tmp_path):
    """BUG-36f765-R4-2：第 1 格仅前置纯 ZWJ Emoji（含旗帜、肤色修饰、键帽 1️⃣、❤️）与换行时，须跳过门控与模型推理并重锚下游偏移，严禁生成无 evidence 的重复幽灵卡。"""
    from server.thinking_graph import create_checkpoint, strip_emoji_and_whitespace

    assert strip_emoji_and_whitespace("👨‍👩‍👧‍👦👨‍👩‍👧‍👦🇨🇳🇺🇸👩🏽‍💻1️⃣❤️\n\n\n") == ""
    assert strip_emoji_and_whitespace("👨‍👩‍👧‍👦🇨🇳🇺🇸\n\n") == ""
    assert strip_emoji_and_whitespace("[P0] 核心约束：40ms") == "[P0]核心约束：40ms"
    assert strip_emoji_and_whitespace("1️⃣ 第 1 步") == "第1步"

    cell4 = (
        "[P0] 核心约束：必须把首屏延迟压到 40ms 以下。\n"
        "[0, 1] 状态机只允许从 0 单调递增到 1。\n"
        "[2027] 路线图保留多端离线同步接口。"
    )
    cell5 = "[P1] 待办：下周压测验证 40ms 边界。"
    base_body = f"🚀\n\n\n\n{cell4}\n\n{cell5}"

    def _ev(text: str, quote: str) -> dict[str, Any]:
        s = text.index(quote)
        return {"start": s, "end": s + len(quote), "quote": quote}

    q_issue = "[P0] 核心约束：必须把首屏延迟压到 40ms 以下。"
    q_state = "[0, 1] 状态机只允许从 0 单调递增到 1。"
    q_road = "[2027] 路线图保留多端离线同步接口。"
    q_todo = "[P1] 待办：下周压测验证 40ms 边界。"
    base_graph = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "首屏延迟优化与状态机设计", "parent_id": None, "evidence": _ev(base_body, q_issue)},
            {"id": "n3", "kind": "fact", "label": "状态机单调递增规则", "parent_id": "n1", "evidence": _ev(base_body, q_state)},
            {"id": "n4", "kind": "fact", "label": "多端离线同步接口保留", "parent_id": "n1", "evidence": _ev(base_body, q_road)},
            {"id": "n8", "kind": "action", "label": "下周压测验证 40ms 边界", "parent_id": "n1", "evidence": _ev(base_body, q_todo)},
        ],
        "edges": [
            {"id": "e13", "from": "n1", "to": "n3", "relation": ""},
            {"id": "e14", "from": "n1", "to": "n4", "relation": ""},
            {"id": "e18", "from": "n1", "to": "n8", "relation": ""},
        ],
    }

    class _FailIfCalledGate:
        enabled = True

        async def evaluate_turn(self, **_kwargs: Any) -> GateDecision:
            raise AssertionError("纯 ZWJ/键帽 Emoji 与换行前置不应触发决策网关")

    class _FailIfCalledStream:
        model = "Qwen4-35B-A3B"

        async def stream_graph_ops(self, **_kwargs: Any):
            raise AssertionError("纯 ZWJ/键帽 Emoji 与换行前置不应唤醒主模型")
            yield  # pragma: no cover

    async def _run() -> None:
        db = Database(tmp_path / "r4_2_zwj_prepend.db")
        try:
            bundle = ThinkingEngineBundle(
                gate_client=_FailIfCalledGate(),  # type: ignore[arg-type]
                stream_client=_FailIfCalledStream(),  # type: ignore[arg-type]
            )
            ckpt0 = create_checkpoint(
                db,
                diary_id="diary-2026-10-04-zwj",
                parent_ckpt_id=None,
                diary_body_snapshot=base_body,
                graph=base_graph,
            )

            # 第 1 次：前置包含 ZWJ 家庭、双国旗、肤色职业、键帽 1️⃣、红心 ❤️ 与多换行
            curr_1 = f"👨‍👩‍👧‍👦👨‍👩‍👧‍👦🇨🇳🇺🇸👩🏽‍💻1️⃣❤️\n\n\n{base_body}"
            req_1 = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-10-04-zwj",
                    "seq": 2,
                    "parent_ckpt_id": ckpt0["ckpt_id"],
                    "body": curr_1,
                    "prev_body": base_body,
                    "current_graph": base_graph,
                    "auto_checkpoint": True,
                }
            )
            evs_1 = [ev async for ev in iter_thinking_stream_events(db, bundle, req_1)]
            gate_1 = next(ev.data for ev in evs_1 if ev.event == "gate")
            done_1 = evs_1[-1].data
            assert gate_1["should_update"] is False
            assert done_1["ops_count"] == 0
            ckpt_1 = next(ev.data["checkpoint"] for ev in evs_1 if ev.event == "checkpoint")
            assert len(ckpt_1["graph"]["nodes"]) == 4
            for node in ckpt_1["graph"]["nodes"]:
                ev_obj = node["evidence"]
                assert curr_1[ev_obj["start"] : ev_obj["end"]] == ev_obj["quote"]

            # 第 2 次：继续前置纯 ZWJ 与国旗 Emoji 及换行（即使前端传旧未平移偏移也须重锚落盘）
            curr_2 = f"👨‍👩‍👧‍👦🇨🇳🇺🇸\n\n{curr_1}"
            req_2 = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-10-04-zwj",
                    "seq": 3,
                    "parent_ckpt_id": ckpt_1["ckpt_id"],
                    "body": curr_2,
                    "prev_body": curr_1,
                    "current_graph": ckpt_1["graph"],
                    "auto_checkpoint": True,
                }
            )
            evs_2 = [ev async for ev in iter_thinking_stream_events(db, bundle, req_2)]
            gate_2 = next(ev.data for ev in evs_2 if ev.event == "gate")
            done_2 = evs_2[-1].data
            assert gate_2["should_update"] is False
            assert done_2["ops_count"] == 0
            ckpt_2 = next(ev.data["checkpoint"] for ev in evs_2 if ev.event == "checkpoint")
            assert len(ckpt_2["graph"]["nodes"]) == 4
            for node in ckpt_2["graph"]["nodes"]:
                ev_obj = node["evidence"]
                assert curr_2[ev_obj["start"] : ev_obj["end"]] == ev_obj["quote"]

            # 负向对照：夹带真实语义文字时仍须正常走门控
            curr_semantic = f"👨‍👩‍👧‍👦 新增风险：冷启动抖动\n\n{curr_2}"
            called_gate = {"count": 0}

            class _CountingSkipGate:
                enabled = True

                async def evaluate_turn(self, **_kwargs: Any) -> GateDecision:
                    called_gate["count"] += 1
                    return GateDecision(
                        should_update=False,
                        thinking_move="weighing",
                        complexity=1,
                        label_mass=0.95,
                        need_rag=False,
                        profile=select_reasoning_profile(1, 0.95),
                        gate_ms=2.0,
                        fallback=False,
                        entry_mode="reflection",
                    )

            req_3 = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-10-04-zwj",
                    "seq": 4,
                    "parent_ckpt_id": ckpt_2["ckpt_id"],
                    "body": curr_semantic,
                    "prev_body": curr_2,
                    "current_graph": ckpt_2["graph"],
                    "auto_checkpoint": True,
                }
            )
            bundle_3 = ThinkingEngineBundle(
                gate_client=_CountingSkipGate(),  # type: ignore[arg-type]
                stream_client=_FailIfCalledStream(),  # type: ignore[arg-type]
            )
            _ = [ev async for ev in iter_thinking_stream_events(db, bundle_3, req_3)]
            assert called_gate["count"] == 1
        finally:
            db.close()

    asyncio.run(_run())


def test_bug_176bba_r1_2_coalescer_preserves_independent_facts_joined_by_unpunctuated_conjunction() -> None:
    """BUG-176bba-R1-2: 无标点「且/并且/而且/同时」连接的独立 fact 子句不得原位覆写吞掉量化指标卡。"""
    from server.thinking_graph import ClauseContinuationCoalescer, apply_graph_op

    raw_text = (
        "彻底推翻此前评估 CockroachDB 和 Vitess 分片的错误方案。"
        "我们改为采用单机 PostgreSQL 配合本地 NVMe 与连接池优化，"
        "因为当前订单写入 P99 延迟低于 4ms 且无需跨机房分布式事务。"
    )
    q11 = "订单写入 P99 延迟低于 4ms"
    q12_tail = "且无需跨机房分布式事务"
    q12_full = "订单写入 P99 延迟低于 4ms 且无需跨机房分布式事务"
    s11 = raw_text.index(q11)
    e11 = s11 + len(q11)
    s12_tail = raw_text.index(q12_tail)
    e12 = s12_tail + len(q12_tail)

    # 1) overlapping_extension: n11 先入图，后发 n12 覆盖整句
    g1: dict[str, Any] = {
        "nodes": [
            {
                "id": "n1",
                "kind": "conclusion",
                "tag": "路线拍板",
                "label": "留在单机 PostgreSQL 加本地 NVMe",
                "parent_id": None,
                "evidence": {"start": 0, "end": 28, "quote": raw_text[:28]},
            },
            {
                "id": "n11",
                "kind": "fact",
                "tag": "性能实测",
                "label": "订单写入 P99 低于 4ms",
                "parent_id": "n1",
                "evidence": {"start": s11, "end": e11, "quote": q11},
            },
        ],
        "edges": [{"id": "e_n1_n11", "from": "n1", "to": "n11", "relation": ""}],
    }
    coal1 = ClauseContinuationCoalescer(raw_text)
    op_n12 = coal1.process(
        {
            "op": "upsert_node",
            "id": "n12",
            "kind": "fact",
            "tag": "需求前提",
            "label": "无需跨机房分布式事务",
            "parent_id": "n1",
            "evidence": {"start": s11, "end": e12, "quote": q12_full},
        },
        g1,
    )
    assert op_n12 is not None
    assert op_n12["id"] == "n12"
    assert op_n12["evidence"] == {"start": s12_tail, "end": e12, "quote": q12_tail}
    assert raw_text[op_n12["evidence"]["start"] : op_n12["evidence"]["end"]] == q12_tail
    g1 = apply_graph_op(g1, op_n12)
    nodes_by_id = {n["id"]: n for n in g1["nodes"]}
    assert nodes_by_id["n11"]["tag"] == "性能实测"
    assert nodes_by_id["n11"]["label"] == "订单写入 P99 低于 4ms"
    assert nodes_by_id["n11"]["evidence"] == {"start": s11, "end": e11, "quote": q11}
    assert nodes_by_id["n12"]["tag"] == "需求前提"
    assert nodes_by_id["n12"]["label"] == "无需跨机房分布式事务"
    edge_n12 = coal1.process({"op": "upsert_edge", "id": "e_n1_n12", "from": "n1", "to": "n12", "relation": ""}, g1)
    assert edge_n12 is not None and edge_n12["to"] == "n12"

    # 2) adjacent_continuation: 后发 n12 仅指向「且无需跨机房分布式事务」同样独立保留
    coal2 = ClauseContinuationCoalescer(raw_text)
    op_adj = coal2.process(
        {
            "op": "upsert_node",
            "id": "n12",
            "kind": "fact",
            "tag": "需求前提",
            "label": "无需跨机房分布式事务",
            "parent_id": "n1",
            "evidence": {"start": s12_tail, "end": e12, "quote": q12_tail},
        },
        {
            "nodes": [
                {
                    "id": "n11",
                    "kind": "fact",
                    "tag": "性能实测",
                    "label": "订单写入 P99 低于 4ms",
                    "parent_id": "n1",
                    "evidence": {"start": s11, "end": e11, "quote": q11},
                }
            ],
            "edges": [],
        },
    )
    assert op_adj is not None and op_adj["id"] == "n12"

    # 3) 对称逆序: n12 先入图，后发 n11 覆盖整句
    coal3 = ClauseContinuationCoalescer(raw_text)
    op_rev = coal3.process(
        {
            "op": "upsert_node",
            "id": "n11",
            "kind": "fact",
            "tag": "性能实测",
            "label": "订单写入 P99 低于 4ms",
            "parent_id": "n1",
            "evidence": {"start": s11, "end": e12, "quote": q12_full},
        },
        {
            "nodes": [
                {
                    "id": "n12",
                    "kind": "fact",
                    "tag": "需求前提",
                    "label": "无需跨机房分布式事务",
                    "parent_id": "n1",
                    "evidence": {"start": s12_tail, "end": e12, "quote": q12_tail},
                }
            ],
            "edges": [],
        },
    )
    assert op_rev is not None and op_rev["id"] == "n11"
    assert op_rev["evidence"] == {"start": s11, "end": e11, "quote": q11}

    # 4) 其他并列连词（并且/而且/同时）同样拦截独立 fact 覆盖
    for conj in ("并且", "而且", "同时"):
        t_alt = f"因为当前订单写入 P99 延迟低于 4ms {conj}无需跨机房分布式事务。"
        a_s = t_alt.index("订单写入 P99 延迟低于 4ms")
        a_e = a_s + len("订单写入 P99 延迟低于 4ms")
        b_s = t_alt.index(conj)
        b_e = b_s + len(f"{conj}无需跨机房分布式事务")
        coal_alt = ClauseContinuationCoalescer(t_alt)
        op_alt = coal_alt.process(
            {
                "op": "upsert_node",
                "id": "n2",
                "kind": "fact",
                "tag": "需求前提",
                "label": "无需跨机房分布式事务",
                "parent_id": "n1",
                "evidence": {"start": a_s, "end": b_e, "quote": t_alt[a_s:b_e]},
            },
            {
                "nodes": [
                    {
                        "id": "n1_f",
                        "kind": "fact",
                        "tag": "性能实测",
                        "label": "订单写入 P99 低于 4ms",
                        "parent_id": "n1",
                        "evidence": {"start": a_s, "end": a_e, "quote": t_alt[a_s:a_e]},
                    }
                ],
                "edges": [],
            },
        )
        assert op_alt is not None and op_alt["id"] == "n2", f"conj={conj} should not coalesce"
        assert op_alt["evidence"] == {"start": b_s, "end": b_e, "quote": t_alt[b_s:b_e]}

    # 5) 负向对照 A: 悬空「且」结尾的前卡续写仍正常合并
    dangling_q = "订单写入 P99 延迟低于 4ms 且"
    d_s = raw_text.index(dangling_q)
    d_e = d_s + len(dangling_q)
    coal_dangling = ClauseContinuationCoalescer(raw_text)
    op_d = coal_dangling.process(
        {
            "op": "upsert_node",
            "id": "n12",
            "kind": "fact",
            "label": "订单写入 P99 低于 4ms 且无需跨机房事务",
            "parent_id": "n1",
            "evidence": {"start": d_e, "end": e12, "quote": raw_text[d_e:e12]},
        },
        {
            "nodes": [
                {
                    "id": "n11",
                    "kind": "fact",
                    "label": "订单写入 P99 低于 4ms",
                    "parent_id": "n1",
                    "evidence": {"start": d_s, "end": d_e, "quote": dangling_q},
                }
            ],
            "edges": [],
        },
    )
    assert op_d is not None and op_d["id"] == "n11"

    # 6) 负向对照 B: 同一卡的流式标题扩展（新标题包含旧标题）仍正常合并
    coal_refine = ClauseContinuationCoalescer(raw_text)
    op_r = coal_refine.process(
        {
            "op": "upsert_node",
            "id": "n12",
            "kind": "fact",
            "tag": "性能实测",
            "label": "订单写入 P99 低于 4ms 且无需跨机房事务",
            "parent_id": "n1",
            "evidence": {"start": s11, "end": e12, "quote": q12_full},
        },
        {
            "nodes": [
                {
                    "id": "n11",
                    "kind": "fact",
                    "tag": "性能实测",
                    "label": "订单写入 P99 低于 4ms",
                    "parent_id": "n1",
                    "evidence": {"start": s11, "end": e11, "quote": q11},
                }
            ],
            "edges": [],
        },
    )
    assert op_r is not None and op_r["id"] == "n11"

    # 7) 负向对照 C: 含「暂且/并发/合并」等非并列连词词汇不得误拦截
    t_false_pos = "先暂且保留单机 PostgreSQL 连接池方案以支撑高并发写入。"
    fp_s1 = t_false_pos.index("先暂且保留")
    fp_e1 = fp_s1 + len("先暂且保留")
    fp_e2 = t_false_pos.index("。")
    coal_fp = ClauseContinuationCoalescer(t_false_pos)
    op_fp = coal_fp.process(
        {
            "op": "upsert_node",
            "id": "n2",
            "kind": "option",
            "label": "保留单机 PG 连接池",
            "parent_id": "n1",
            "evidence": {"start": fp_s1, "end": fp_e2, "quote": t_false_pos[fp_s1:fp_e2]},
        },
        {
            "nodes": [
                {
                    "id": "n1_opt",
                    "kind": "option",
                    "label": "保留单机 PG",
                    "parent_id": "n1",
                    "evidence": {"start": fp_s1, "end": fp_e1, "quote": t_false_pos[fp_s1:fp_e1]},
                }
            ],
            "edges": [],
        },
    )
    assert op_fp is not None and op_fp["id"] == "n1_opt"


class _CapturingScriptedStreamClient(_ScriptedStreamClient):
    def __init__(self, raw_ndjson_lines: list[dict[str, Any]]) -> None:
        super().__init__(raw_ndjson_lines)
        self.captured_messages: list[list[dict[str, str]]] = []
        self.captured_allow_remove: list[bool] = []

    async def stream_graph_ops(
        self,
        *,
        messages: list[dict[str, str]],
        raw_text: str,
        current_graph: dict[str, Any],
        allow_remove: bool = False,
        **kwargs: Any,
    ):
        self.captured_messages.append(messages)
        self.captured_allow_remove.append(allow_remove)
        async for op, tps in super().stream_graph_ops(
            messages=messages,
            raw_text=raw_text,
            current_graph=current_graph,
            allow_remove=allow_remove,
            **kwargs,
        ):
            yield op, tps


class _SkipGateClient:
    enabled = True

    async def evaluate_turn(self, **_kwargs: Any) -> GateDecision:
        return GateDecision(
            should_update=False,
            thinking_move="weighing",
            complexity=1,
            label_mass=0.9,
            need_rag=False,
            profile=select_reasoning_profile(1, 0.9),
            gate_ms=5.0,
            fallback=False,
            entry_mode="decision",
            topology="tradeoff_decision",
            topology_source="sglang_gate",
        )


def test_r2_1_clear_first_cell_with_remaining_live_body_rebuilds_cards(tmp_path):
    """BUG-176bba-R2-1：清空首格后仅剩非正文卡但仍有 173 字活正文时，自动流与手动 ▶ 均须以完整活正文重建而非返回 ops_count=0。"""
    from server.thinking_graph import build_prefix_aligned_messages, create_checkpoint

    c1 = "核心议题：订单服务高并发写入选哪种消息队列？约束条件：端到端延迟上限严格控制在 50 毫秒以内，绝不允许消息静默丢失。"
    c2 = "关键讨论：下单链路峰值流量落库采用哪款异步队列组件？硬性要求：从投递到消费的耗时必须低于 50ms，且须保障零丢包投递。"
    full_body = f"{c1}\n\n{c1}\n\n{c2}\n\n{c1}"
    remaining_body = f"\n\n{c1}\n\n{c2}\n\n{c1}"

    non_body_nodes = [
        {
            "id": "n_manual_1",
            "kind": "option",
            "origin": "node_input",
            "label": "人工补录：非正文来源测试卡",
            "parent_id": None,
        },
        {
            "id": "d_b42b54_1",
            "kind": "fact",
            "origin": "ai_diverged",
            "tag": "延迟分段",
            "label": "50 毫秒需拆解为生产、broker、消费三段预算",
            "parent_id": None,
        },
    ]
    ckpt_graph_before = {
        "nodes": [
            {
                "id": "n1",
                "kind": "issue",
                "tag": "核心议题",
                "label": "订单高并发写入 MQ 选型",
                "parent_id": None,
                "evidence": {"start": 0, "end": 22, "quote": "核心议题：订单服务高并发写入选哪种消息队列？"},
            },
            *non_body_nodes,
        ],
        "edges": [],
    }
    pruned_graph = {"nodes": non_body_nodes, "edges": []}

    # 1) build_prefix_aligned_messages：当图谱无正文卡且 delta 为空（如手动 ▶ 再次触发）时，不得发送空正文增量或重复跳过提示
    msgs = build_prefix_aligned_messages(
        [{"ckpt_id": "ckpt-e90a", "diary_body_snapshot": remaining_body, "graph": pruned_graph}],
        current_body=remaining_body,
        current_graph=pruned_graph,
        prev_body=remaining_body,
        thinking_move="concluding",
        entry_mode="decision",
        topology="tradeoff_decision",
    )
    live_prompt = msgs[-1]["content"]
    assert "核心议题：订单服务高并发写入选哪种消息队列？" in live_prompt
    assert "端到端延迟上限严格控制在 50 毫秒以内" in live_prompt
    assert "无新增信息时直接输出空 ops=[]" not in live_prompt
    assert "正文重建模式" in live_prompt
    assert "首个有效思考格" in live_prompt

    async def _run() -> None:
        db = Database(tmp_path / "r2_1_rebuild.db")
        try:
            ckpt_prev = create_checkpoint(
                db,
                diary_id="diary-r2-1",
                parent_ckpt_id=None,
                diary_body_snapshot=full_body,
                graph=ckpt_graph_before,
            )

            # 2) 子场景 A：清空首格（prev_body=243 -> body=184），前端已剪净正文卡仅剩非正文卡 → 不得走快路径 A 返回 ops_count=0
            stream_a = _CapturingScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "r1",
                        "kind": "issue",
                        "tag": "核心议题",
                        "icon": "🎯",
                        "label": "订单高并发写入 MQ 选型",
                        "parent_id": None,
                        "quote": "核心议题：订单服务高并发写入选哪种消息队列？",
                    },
                    {
                        "op": "upsert_node",
                        "id": "r2",
                        "kind": "fact",
                        "tag": "约束事实",
                        "icon": "📌",
                        "label": "端到端延迟上限 50ms",
                        "parent_id": "r1",
                        "quote": "端到端延迟上限严格控制在 50 毫秒以内",
                    },
                ]
            )
            bundle_a = ThinkingEngineBundle(gate_client=_SkipGateClient(), stream_client=stream_a)  # type: ignore[arg-type]
            req_a = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-r2-1",
                    "seq": 16,
                    "parent_ckpt_id": ckpt_prev["ckpt_id"],
                    "body": remaining_body,
                    "prev_body": full_body,
                    "current_graph": pruned_graph,
                    "pruned_locally": True,
                    "auto_checkpoint": True,
                }
            )
            events_a = [ev async for ev in iter_thinking_stream_events(db, bundle_a, req_a)]
            done_a = next(ev.data for ev in events_a if ev.event == "done")
            assert done_a["skipped"] is False
            assert done_a["ops_count"] >= 2
            assert len(stream_a.captured_messages) == 1
            assert stream_a.captured_allow_remove[0] is False
            # 祖先链中已剪枝的 n1 不得出现在重建消息前缀里
            assert all(m["role"] != "assistant" for m in stream_a.captured_messages[0])
            sent_live_a = stream_a.captured_messages[0][-1]["content"]
            assert "mode=deletion_reconcile" not in sent_live_a
            assert "核心议题：订单服务高并发写入选哪种消息队列？" in sent_live_a

            # 3) 子场景 B：模拟前序已落盘空正文检查点 ckpt-e90a，手动点击格 2 ▶（prev_body == body == 184）且门控返回 should_update=False
            ckpt_empty = create_checkpoint(
                db,
                diary_id="diary-r2-1",
                parent_ckpt_id=ckpt_prev["ckpt_id"],
                diary_body_snapshot=remaining_body,
                graph=pruned_graph,
            )
            stream_b = _CapturingScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "r1",
                        "kind": "issue",
                        "tag": "核心议题",
                        "icon": "🎯",
                        "label": "订单高并发写入 MQ 选型",
                        "parent_id": None,
                        "quote": "核心议题：订单服务高并发写入选哪种消息队列？",
                    },
                ]
            )
            bundle_b = ThinkingEngineBundle(gate_client=_SkipGateClient(), stream_client=stream_b)  # type: ignore[arg-type]
            req_b = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-r2-1",
                    "seq": 17,
                    "parent_ckpt_id": ckpt_empty["ckpt_id"],
                    "body": remaining_body,
                    "prev_body": remaining_body,
                    "current_graph": pruned_graph,
                    "auto_checkpoint": True,
                }
            )
            events_b = [ev async for ev in iter_thinking_stream_events(db, bundle_b, req_b)]
            done_b = next(ev.data for ev in events_b if ev.event == "done")
            assert done_b["skipped"] is False
            assert done_b["ops_count"] >= 1
            assert len(stream_b.captured_messages) == 1
            sent_live_b = stream_b.captured_messages[0][-1]["content"]
            assert "核心议题：订单服务高并发写入选哪种消息队列？" in sent_live_b
            assert "端到端延迟上限严格控制在 50 毫秒以内" in sent_live_b
        finally:
            db.close()

    asyncio.run(_run())


def test_r2_2_rejected_option_cannot_parent_winning_conclusion(tmp_path):
    """BUG-176bba-R2-2：已否决 option（n5）绝不可成为未推翻胜出结论（n3_t1）的 parent_id，且需保护子约束 n7 随 n3_t1 归属。"""
    from server.thinking_graph import (
        build_prefix_aligned_messages,
        build_rejected_option_conclusion_reparent_ops,
    )

    cell1 = "推翻刚才决定：Consul 跨机房集群维护成本过高且缺乏原生灰度发布，现正式否决 Consul，改为拍板使用 Nacos 作为唯一配置中心方案。"
    cell2 = "补充核验：改为拍板使用 Nacos 作为唯一配置中心方案，同时新增双活容灾要求：主备切换耗时不得超过 5 秒。"
    curr_body = f"{cell1}\n\n{cell2}"

    q_n3 = "改为拍板使用 Nacos 作为唯一配置中心方案"
    q_n5 = "现正式否决 Consul"
    q_n6 = "Consul 跨机房集群维护成本过高且缺乏原生灰度发布"
    q_n7 = "主备切换耗时不得超过 5 秒"

    initial_graph = {
        "nodes": [
            {
                "id": "n3_t1",
                "kind": "conclusion",
                "tag": "改判决策",
                "label": "改拍板 Nacos 为唯一方案",
                "parent_id": None,
                "evidence": {"start": cell1.index(q_n3), "end": cell1.index(q_n3) + len(q_n3), "quote": q_n3},
            },
            {
                "id": "n5",
                "kind": "option",
                "tag": "已否决",
                "label": "Consul（已正式否决）",
                "parent_id": None,
                "evidence": {"start": cell1.index(q_n5), "end": cell1.index(q_n5) + len(q_n5), "quote": q_n5},
            },
            {
                "id": "n6",
                "kind": "con",
                "tag": "推翻原因",
                "label": "缺乏原生灰度发布",
                "parent_id": "n5",
                "evidence": {"start": cell1.index(q_n6), "end": cell1.index(q_n6) + len(q_n6), "quote": q_n6},
            },
        ],
        "edges": [{"id": "e_n5_n6", "from": "n5", "to": "n6", "relation": ""}],
    }

    msgs = build_prefix_aligned_messages(
        [],
        current_body=curr_body,
        current_graph=initial_graph,
        prev_body=cell1,
        thinking_move="concluding",
        entry_mode="decision",
        topology="tradeoff_decision",
    )
    assert "已否决方案" in msgs[-1]["content"]
    assert "严禁把改判采纳的胜出 conclusion" in msgs[-1]["content"]

    async def _run() -> None:
        db = Database(tmp_path / "r2_2_rejected_parent.db")
        try:
            stream_client = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n3_t1",
                        "kind": "conclusion",
                        "tag": "改判决策",
                        "icon": "💡",
                        "label": "改拍板 Nacos 为唯一方案",
                        "parent_id": "n5",
                        "quote": q_n3,
                        "ai_review": "切换配置中心可以补齐原生灰度能力，但需提前验证双活同步链路与存量服务迁移动态回滚。",
                    },
                    {"op": "upsert_edge", "id": "e_n5_n3_t1", "from": "n5", "to": "n3_t1", "relation": ""},
                    {
                        "op": "upsert_node",
                        "id": "n7",
                        "kind": "fact",
                        "tag": "约束事实",
                        "icon": "📌",
                        "label": "主备切换耗时不超 5 秒",
                        "parent_id": "n3_t1",
                        "quote": q_n7,
                    },
                    {"op": "upsert_edge", "id": "e_n3_t1_n7", "from": "n3_t1", "to": "n7", "relation": ""},
                    # 允许合法的跨边 reference_link（推翻并替代），不得被误删
                    {
                        "op": "upsert_edge",
                        "id": "e_ref_n3_t1_n5",
                        "from": "n3_t1",
                        "to": "n5",
                        "relation": "推翻并替代",
                        "edge_kind": "reference_link",
                    },
                ]
            )
            bundle = ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=stream_client)  # type: ignore[arg-type]
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-r2-2",
                    "seq": 4,
                    "body": curr_body,
                    "prev_body": cell1,
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )
            final_ckpt: dict[str, Any] | None = None
            async for ev in iter_thinking_stream_events(db, bundle, req):
                if ev.event == "checkpoint":
                    final_ckpt = ev.data["checkpoint"]

            assert final_ckpt is not None
            by_id = {n["id"]: n for n in final_ckpt["graph"]["nodes"]}
            edges = final_ckpt["graph"]["edges"]
            assert by_id["n3_t1"]["parent_id"] is None
            assert by_id["n7"]["parent_id"] == "n3_t1"
            assert by_id["n6"]["parent_id"] == "n5"
            assert not any(
                e.get("from") == "n5" and e.get("to") == "n3_t1" and e.get("edge_kind") != "reference_link"
                for e in edges
            )
            assert any(
                e.get("from") == "n3_t1" and e.get("to") == "n5" and e.get("edge_kind") == "reference_link"
                for e in edges
            )
        finally:
            db.close()

    asyncio.run(_run())

    # 反向顺序后置修补：若模型先挂 n3_t1 后将 n5 标为「已否决」，且 n5 挂在父 issue n1 下 → 回挂至 n1；
    # 负例：n5 下的 con/fact 与手动 node_input 结论保持不动。
    nested_graph = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "配置中心选型", "parent_id": None},
            {
                "id": "n5",
                "kind": "option",
                "tag": "已否决",
                "label": "Consul（已正式否决）",
                "parent_id": "n1",
                "evidence": {"start": cell1.index(q_n5), "end": cell1.index(q_n5) + len(q_n5), "quote": q_n5},
            },
            {
                "id": "n3_new",
                "kind": "conclusion",
                "tag": "改判决策",
                "label": "改拍板 Nacos 为唯一方案",
                "parent_id": "n5",
                "evidence": {"start": cell1.index(q_n3), "end": cell1.index(q_n3) + len(q_n3), "quote": q_n3},
            },
            {
                "id": "n6",
                "kind": "con",
                "tag": "推翻原因",
                "label": "缺乏原生灰度发布",
                "parent_id": "n5",
            },
            {
                "id": "n_user_conc",
                "kind": "conclusion",
                "origin": "node_input",
                "label": "用户手动挂在 Consul 下的备注结论",
                "parent_id": "n5",
            },
        ],
        "edges": [
            {"id": "e_n1_n5", "from": "n1", "to": "n5", "relation": ""},
            {"id": "e_n5_n3_new", "from": "n5", "to": "n3_new", "relation": ""},
            {"id": "e_n5_n6", "from": "n5", "to": "n6", "relation": ""},
            {"id": "e_n5_n_user_conc", "from": "n5", "to": "n_user_conc", "relation": ""},
        ],
    }
    rep_ops = build_rejected_option_conclusion_reparent_ops(curr_body, nested_graph)
    assert any(op["op"] == "upsert_node" and op["id"] == "n3_new" and op["parent_id"] == "n1" for op in rep_ops)
    assert not any(op["op"] == "upsert_node" and op["id"] in ("n6", "n_user_conc") for op in rep_ops)


def test_r2_3_open_selection_question_not_downgraded_to_background_fact():
    """BUG-176bba-R2-3：疑问选型句不得被降级标为 fact（场景背景），且普通约束事实保持 fact。"""
    from server.thinking_graph import parse_and_validate_graph_op

    c1 = "核心议题：订单服务高并发写入选哪种消息队列？约束条件：端到端延迟上限严格控制在 50 毫秒以内，绝不允许消息静默丢失。"
    c2 = "关键讨论：下单链路峰值流量落库采用哪款异步队列组件？硬性要求：从投递到消费的耗时必须低于 50ms，且须保障零丢包投递。"
    raw_text = f"\n\n{c1}\n\n{c2}\n\n{c1}"

    op_q_child = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "r4",
                "kind": "fact",
                "tag": "场景背景",
                "icon": "📌",
                "label": "下单链路峰值流量落库场景",
                "parent_id": "r1",
                "quote": "下单链路峰值流量落库采用哪款异步队列组件？",
            },
            ensure_ascii=False,
        ),
        raw_text,
        existing_ghost_ids=set(),
    )
    assert op_q_child is not None
    assert op_q_child["kind"] == "issue"
    assert op_q_child["tag"] == "关联议题"

    op_q_root = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "r0",
                "kind": "fact",
                "tag": "场景背景",
                "label": "异步队列组件选型",
                "parent_id": None,
                "quote": "下单链路峰值流量落库采用哪款异步队列组件？",
            },
            ensure_ascii=False,
        ),
        raw_text,
        existing_ghost_ids=set(),
    )
    assert op_q_root is not None
    assert op_q_root["kind"] == "issue"
    assert op_q_root["tag"] == "核心议题"

    # 负例：约束条件与普通背景事实不得被误升为 issue
    op_constraint = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "r2",
                "kind": "fact",
                "tag": "约束事实",
                "label": "投递到消费耗时须低于 50ms",
                "parent_id": "r1",
                "quote": "从投递到消费的耗时必须低于 50ms",
            },
            ensure_ascii=False,
        ),
        raw_text,
        existing_ghost_ids=set(),
    )
    assert op_constraint is not None
    assert op_constraint["kind"] == "fact"
    assert op_constraint["tag"] == "约束事实"


def test_bug_176bba_r2_4_consul_nacos_reversal_marks_old_conclusion(tmp_path: Path) -> None:
    """BUG-176bba-R2-4: 推翻刚才决定/正式否决旧方案并改判新方案时，旧结论须标记「已被推翻」并移除 ✅ 与建立替代边。"""
    from server.thinking_graph import apply_graph_op, build_conclusion_reversal_ops

    cell1 = "分布式配置中心选型讨论：当前团队运维人力紧张，最终拍板采用 Consul 作为唯一配置中心方案。"
    cell2 = "推翻刚才决定：Consul 跨机房集群维护成本过高且缺乏原生灰度发布，现正式否决 Consul，改为拍板使用 Nacos 作为唯一配置中心方案。"
    body = f"{cell1}\n\n{cell2}"

    q_issue = "分布式配置中心选型讨论"
    q_fact = "当前团队运维人力紧张"
    q_old = "最终拍板采用 Consul 作为唯一配置中心方案"
    q_veto = "现正式否决 Consul"
    q_reason = "Consul 跨机房集群维护成本过高且缺乏原生灰度发布"
    q_new = "改为拍板使用 Nacos 作为唯一配置中心方案"

    initial_graph = {
        "nodes": [
            {
                "id": "n1",
                "kind": "issue",
                "tag": "选型议题",
                "icon": "🧭",
                "label": "分布式配置中心选型",
                "parent_id": None,
                "evidence": {"start": body.index(q_issue), "end": body.index(q_issue) + len(q_issue), "quote": q_issue},
            },
            {
                "id": "n2",
                "kind": "fact",
                "tag": "约束背景",
                "icon": "🧱",
                "label": "团队运维人力紧张",
                "parent_id": "n1",
                "evidence": {"start": body.index(q_fact), "end": body.index(q_fact) + len(q_fact), "quote": q_fact},
            },
            {
                "id": "n3",
                "kind": "conclusion",
                "tag": "拍板决策",
                "icon": "✅",
                "label": "确定 Consul 为唯一方案",
                "parent_id": "n1",
                "evidence": {"start": body.index(q_old), "end": body.index(q_old) + len(q_old), "quote": q_old},
                "ai_review": "运维成本低，但需评估跨机房稳定性。",
            },
        ],
        "edges": [
            {"id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""},
            {"id": "e_n1_n3", "from": "n1", "to": "n3", "relation": ""},
        ],
    }

    async def _run() -> None:
        db = Database(tmp_path / "r2_4_consul_nacos.db")
        try:
            stream_client = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n3",
                        "kind": "conclusion",
                        "tag": "改判决策",
                        "icon": "✅",
                        "label": "改拍板 Nacos 为唯一方案",
                        "parent_id": "n1",
                        "quote": q_new,
                        "ai_review": "灰度能力更好，但需关注注册表内存与集群治理。",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n5",
                        "kind": "con",
                        "tag": "已否决",
                        "icon": "🚫",
                        "label": "Consul（已正式否决）",
                        "parent_id": "n1",
                        "quote": q_veto,
                    },
                    {
                        "op": "upsert_node",
                        "id": "n6",
                        "kind": "con",
                        "tag": "推翻原因",
                        "icon": "⚡",
                        "label": "缺乏原生灰度发布",
                        "parent_id": "n5",
                        "quote": q_reason,
                    },
                    {"op": "upsert_edge", "id": "e_n1_n5", "from": "n1", "to": "n5", "relation": ""},
                    {"op": "upsert_edge", "id": "e_n5_n6", "from": "n5", "to": "n6", "relation": ""},
                ]
            )
            bundle = ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=stream_client)  # type: ignore[arg-type]
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "d-r2-4-consul-nacos",
                    "seq": 7,
                    "body": body,
                    "prev_body": cell1,
                    "current_graph": initial_graph,
                    "auto_checkpoint": True,
                }
            )
            evs = [ev async for ev in iter_thinking_stream_events(db, bundle, req)]
            ckpt = next(ev.data["checkpoint"] for ev in evs if ev.event == "checkpoint")
            by_id = {n["id"]: n for n in ckpt["graph"]["nodes"]}
            edges = ckpt["graph"]["edges"]

            new_c = next(
                n for n in ckpt["graph"]["nodes"] if n["id"] != "n3" and n["kind"] == "conclusion"
            )
            assert new_c["tag"] == "改判决策"

            # 旧结论 n3 不得保留绿色 ✅ 与「拍板决策」，必须标记「已被推翻」并替换评价
            assert by_id["n3"]["tag"] == "已被推翻"
            assert by_id["n3"]["icon"] == "↩️"
            assert "已被" in str(by_id["n3"].get("ai_review") or "")
            assert "推翻" in str(by_id["n3"].get("ai_review") or "")

            # 新结论 -> 旧结论 建立 reference_link 替代边
            assert any(
                e["from"] == new_c["id"]
                and e["to"] == "n3"
                and e.get("edge_kind") == "reference_link"
                and "替代" in str(e.get("relation") or "")
                for e in edges
            )

            # 否决卡 n5 归挂到被推翻旧结论 n3 下且关系为「推翻」；其子原因 n6 仍挂在 n5 下
            assert by_id["n5"]["parent_id"] == "n3"
            assert by_id["n6"]["parent_id"] == "n5"
            assert any(
                e["from"] == "n3" and e["to"] == "n5" and e.get("edge_kind") != "reference_link" and "推翻" in str(e.get("relation") or "")
                for e in edges
            )

            # 幂等校验
            assert build_conclusion_reversal_ops(body, ckpt["graph"], prev_node_ids={"n1", "n2", "n3"}) == []
        finally:
            db.close()

    asyncio.run(_run())

    # 无「推翻」字样、仅「现正式否决 A，改为拍板 B」也能识别改判并更新旧结论
    veto_cell2 = "Consul 跨机房集群维护成本过高，现正式否决 Consul，改为拍板使用 Nacos 作为唯一配置中心方案。"
    veto_body = f"{cell1}\n\n{veto_cell2}"
    veto_new_q = "改为拍板使用 Nacos 作为唯一配置中心方案"
    veto_graph = {
        "nodes": [
            *initial_graph["nodes"],
            {
                "id": "n4",
                "kind": "conclusion",
                "tag": "改判决策",
                "icon": "✅",
                "label": "改拍板 Nacos 为唯一方案",
                "parent_id": "n1",
                "evidence": {
                    "start": veto_body.index(veto_new_q),
                    "end": veto_body.index(veto_new_q) + len(veto_new_q),
                    "quote": veto_new_q,
                },
                "ai_review": "灰度能力更强。",
            },
        ],
        "edges": [*initial_graph["edges"], {"id": "e_n1_n4", "from": "n1", "to": "n4", "relation": ""}],
    }
    veto_ops = build_conclusion_reversal_ops(veto_body, veto_graph, prev_node_ids={"n1", "n2", "n3"})
    veto_old = next(op for op in veto_ops if op.get("op") == "upsert_node" and op.get("id") == "n3")
    assert veto_old["tag"] == "已被推翻"
    assert veto_old["icon"] == "↩️"

    # 链式改判（A -> B -> C）：B（tag="改判决策"）在第三格被推翻时同样转为「已被推翻」
    chain_cell2 = "推翻刚才决定：现正式否决 Consul，改为拍板使用 Nacos。"
    chain_cell3 = "推翻刚才决定：现正式否决 Nacos，改为拍板使用 Apollo。"
    chain_body = f"{cell1}\n\n{chain_cell2}\n\n{chain_cell3}"
    q_b = "改为拍板使用 Nacos"
    q_c = "改为拍板使用 Apollo"
    chain_graph = {
        "nodes": [
            initial_graph["nodes"][0],
            {**initial_graph["nodes"][2], "tag": "已被推翻", "icon": "↩️"},
            {
                "id": "n_b",
                "kind": "conclusion",
                "tag": "改判决策",
                "icon": "✅",
                "label": "改拍板 Nacos",
                "parent_id": "n1",
                "evidence": {"start": chain_body.index(q_b), "end": chain_body.index(q_b) + len(q_b), "quote": q_b},
                "ai_review": "临时改判方案。",
            },
            {
                "id": "n_c",
                "kind": "conclusion",
                "tag": "改判决策",
                "icon": "✅",
                "label": "改拍板 Apollo",
                "parent_id": "n1",
                "evidence": {"start": chain_body.index(q_c), "end": chain_body.index(q_c) + len(q_c), "quote": q_c},
                "ai_review": "最终改判方案。",
            },
        ],
        "edges": [],
    }
    chain_ops = build_conclusion_reversal_ops(chain_body, chain_graph, prev_node_ids={"n1", "n3", "n_b"})
    chain_after = chain_graph
    for op in chain_ops:
        chain_after = apply_graph_op(chain_after, op)
    chain_by_id = {n["id"]: n for n in chain_after["nodes"]}
    assert chain_by_id["n_b"]["tag"] == "已被推翻"
    assert chain_by_id["n_b"]["icon"] == "↩️"
    assert chain_by_id["n_c"]["tag"] == "改判决策"
    assert chain_by_id["n_c"]["icon"] == "✅"

    # 负向对照：无推翻语义的普通第二格不得误改首格「拍板决策」
    normal_body = f"{cell1}\n\n补充约束：上线前需完成多活容灾演练。"
    assert build_conclusion_reversal_ops(normal_body, initial_graph, prev_node_ids={"n1", "n2", "n3"}) == []


def test_r3_bug2_bare_le_ge_ne_restored_and_dedup_prevents_duplicates():
    """BUG-176bba-R3-2: _BARE_LATEX_COMMANDS 补回独立数学边界的 le/ge/ne，渲染 <=/>=/!= 且防止重复生成 f_formula_*。"""
    from server.thinking_graph import (
        build_missing_formula_fallback_ops,
        clean_latex_expression,
        parse_and_validate_graph_op,
    )

    body_1003 = (
        "推导 KV Cache 显存上界与注意力缩放因子："
        r"当序列长度满足 $L \le \sqrt{\frac{2 M_{kv}}{d_h \cdot n_{layers}}}$ 且缩放系数 "
        r"$\alpha = \frac{1}{\sqrt{d_k}}$ 时，总显存占用 "
        r"$M_{total} = \frac{2 b s h l}{1024^3} + \sqrt{d_k \cdot \epsilon} \le 48\text{ GB}$。"
    )
    bare_le_n10 = (
        r"L le \sqrt{\frac{2 M_{kv}}{d_h \cdot n_{layers}}} ; \quad "
        r"\alpha = \frac{1}{\sqrt{d_k}} ; \quad "
        r"M_{total} = \frac{2 b s h l}{1024^3} + \sqrt{d_k \cdot \epsilon} le 48\text{ GB}"
    )

    cleaned = clean_latex_expression(bare_le_n10)
    assert r"L \le \sqrt{" in cleaned
    assert r"\epsilon} \le 48\text{ GB}" in cleaned
    assert " le " not in cleaned

    # ge / ne 同样在独立数学边界内还原，而不误改变量下标、单词或 \text{} 内文本
    assert clean_latex_expression(r"W_q ge 0, a ne b, x_{i} le 10") == r"W_q \ge 0, a \ne b, x_{i} \le 10"
    assert clean_latex_expression(r"M_{le} = 1, x_ge = 2, y_{ne} = 3") == r"M_{le} = 1, x_ge = 2, y_{ne} = 3"
    assert clean_latex_expression(r"y = \text{a le b ge c ne d}") == r"y = \text{a le b ge c ne d}"
    assert clean_latex_expression(r"file = age + one") == r"file = age + one"
    assert clean_latex_expression(r"x = le + 1") == r"x = le + 1"
    assert clean_latex_expression(r"le_1 = 2, ge2 = 3") == r"le_1 = 2, ge2 = 3"

    # 解析 n10 后不仅修复 \le，还恢复覆盖公式本体的 evidence，且不产生重复 f_formula_*
    op_n10 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n10",
                "kind": "formula",
                "tag": "显存约束",
                "icon": "∑",
                "label": "显存上界与缩放因子",
                "parent_id": "n8",
                "quote": None,
                "latex": bare_le_n10,
            },
            ensure_ascii=False,
        ),
        body_1003,
        existing_ghost_ids=set(),
    )
    assert op_n10 is not None and op_n10["kind"] == "formula"
    assert r"L \le \sqrt{" in op_n10["latex"]
    assert r"\le 48\text{ GB}" in op_n10["latex"]
    assert isinstance(op_n10.get("evidence"), dict)

    # 即使工作图中存留裸 le 的旧 n10，build_missing_formula_fallback_ops 也应精确去重而不重复生成 f_formula_*
    legacy_graph = {
        "nodes": [
            {"id": "n8", "kind": "issue", "tag": "机制推导", "label": "KV Cache 显存上界推导", "parent_id": None},
            {
                "id": "n10",
                "kind": "formula",
                "tag": "显存约束",
                "label": "显存上界与缩放因子",
                "parent_id": "n8",
                "latex": bare_le_n10,
            },
        ],
        "edges": [],
    }
    assert build_missing_formula_fallback_ops(body_1003, legacy_graph, focus_delta=body_1003) == []


def test_r3_bug1_rejects_hallucinated_degenerate_formulas_and_fixes_truncated_evidence():
    """BUG-176bba-R3-1: 拒收幻觉变量/归零/599字符退化循环 formula 卡，修复截断 quote 压制兜底公式与悬停不含公式本体。"""
    from server.thinking_graph import (
        build_missing_formula_fallback_ops,
        clean_latex_expression,
        heal_incomplete_node_evidence_ops,
        parse_and_validate_graph_op,
    )

    # 1) 2026-10-04 n21：T_{p99} = 0 ; T_{p99} = 0 + 截断在未闭合 $ 内的 evidence
    body_1004 = (
        "推导 Transformer 注意力方差与延迟上界："
        r"总尾延迟满足 $T_{p99} \le \frac{L^2 \cdot d_h}{\sqrt{B \cdot \eta}} + \sqrt{\frac{2 \sigma^2}{k}} \le 12.5\text{ ms}$。"
    )
    bad_n21_latex = "T_{p99} = 0 ; T_{p99} = 0"
    assert clean_latex_expression(bad_n21_latex) == ""
    assert (
        parse_and_validate_graph_op(
            json.dumps(
                {
                    "op": "upsert_node",
                    "id": "n21",
                    "kind": "formula",
                    "tag": "核心公式",
                    "icon": "∑",
                    "label": "尾延迟上界推导式",
                    "parent_id": "n19",
                    "quote": "总尾延迟满足 $T_{p99}",
                    "latex": bad_n21_latex,
                },
                ensure_ascii=False,
            ),
            body_1004,
            existing_ghost_ids=set(),
        )
        is None
    )
    # 非重复的单一归零幻觉同样因无法对齐正文显式公式而被拒收
    assert (
        parse_and_validate_graph_op(
            json.dumps(
                {
                    "op": "upsert_node",
                    "id": "n21b",
                    "kind": "formula",
                    "tag": "核心公式",
                    "icon": "∑",
                    "label": "尾延迟上界推导式",
                    "parent_id": "n19",
                    "quote": "总尾延迟满足 $T_{p99}",
                    "latex": "T_{p99} = 0",
                },
                ensure_ascii=False,
            ),
            body_1004,
            existing_ghost_ids=set(),
        )
        is None
    )
    # 若旧图中已存留截断于未闭合 $ 的 n21（[start, end) 仅部分重叠），build_missing_formula_fallback_ops 不得吞掉真实公式
    truncated_q = "总尾延迟满足 $T_{p99}"
    t_start = body_1004.index(truncated_q)
    stale_1004 = {
        "nodes": [
            {"id": "n19", "kind": "issue", "tag": "机制推导", "label": "注意力方差与尾延迟上界", "parent_id": None},
            {
                "id": "n21",
                "kind": "formula",
                "tag": "核心公式",
                "label": "尾延迟上界推导式",
                "parent_id": "n19",
                "latex": bad_n21_latex,
                "evidence": {"start": t_start, "end": t_start + len(truncated_q), "quote": truncated_q},
            },
        ],
        "edges": [],
    }
    fb_1004 = build_missing_formula_fallback_ops(body_1004, stale_1004, focus_delta=body_1004)
    assert len(fb_1004) == 1
    assert r"\frac{L^2 \cdot d_h}{\sqrt{B \cdot \eta}}" in fb_1004[0]["latex"]
    assert "$T_{p99}" in fb_1004[0]["evidence"]["quote"]
    assert r"12.5\text{ ms}$" in fb_1004[0]["evidence"]["quote"]

    # 2) 2026-11-15 n8/n9：捏造正文不存在的 \phi 变量
    body_1115 = (
        "推导队列尾延迟与并发上限："
        r"若到达率满足 $\lambda \le \frac{\mu \cdot c}{1+\sqrt{\rho}}$ 且安全余量 "
        r"$\delta = 1/\sqrt{n} \ge 0.05$，则系统平均排队时延上界 "
        r"$W_q = \frac{\rho}{\mu(1-\rho)} \cdot \sqrt{\frac{c_a^2 + c_s^2}{2}} \le 15\text{ ms}$。"
    )
    for nid, bad_latex in (
        ("n8", r"\lambda \le \phi \cdot \sqrt{\rho} \cdot c ; \delta = 1/\sqrt{n} \ge 0.05"),
        ("n9", r"W_q = \phi \cdot \sqrt{\rho}/(\mu(1-\rho)) \cdot \sqrt{(c_a^2+c_s^2)/2} \le 15\text{ ms}"),
    ):
        assert (
            parse_and_validate_graph_op(
                json.dumps(
                    {
                        "op": "upsert_node",
                        "id": nid,
                        "kind": "formula",
                        "tag": "准入条件",
                        "icon": "∑",
                        "label": "到达率与排队时延约束",
                        "parent_id": "n7",
                        "quote": None,
                        "latex": bad_latex,
                    },
                    ensure_ascii=False,
                ),
                body_1115,
                existing_ghost_ids=set(),
            )
            is None
        )

    # 3) 2026-11-16 n10：599 字符退化循环 B; =; B_{max} = ; B; =; B ; B = B ; ...
    body_1116 = (
        "另外校验批处理显存与缩放约束："
        r"当 batch_size 满足 $B \le \frac{M_{avail}}{2 \cdot L \cdot d_h}$ 时，"
        r"注意力缩放系数 $\alpha = \frac{1}{\sqrt{d_k}}$。"
    )
    loop_latex = ("B; =; B_{max} = ; B; =; B ; B = B ; " * 20)[:596] + "B ="
    assert len(loop_latex) == 599
    assert clean_latex_expression(loop_latex) == ""
    assert (
        parse_and_validate_graph_op(
            json.dumps(
                {
                    "op": "upsert_node",
                    "id": "n10",
                    "kind": "formula",
                    "tag": "核心公式",
                    "icon": "∑",
                    "label": "批大小与缩放开销约束",
                    "parent_id": "n8",
                    "quote": "当 batch_size 满足",
                    "latex": loop_latex,
                },
                ensure_ascii=False,
            ),
            body_1116,
            existing_ghost_ids=set(),
        )
        is None
    )
    assert clean_latex_expression("B = B = B = B = B") == ""

    # 4) 2026-10-10 n21：合法 latex 但 evidence.quote 仅截导语「则总误差满足」，必须自动扩展包含公式本体
    body_1010 = (
        "推导注意力矩阵误差与显存上界："
        r"若温度系数满足 $\tau = \frac{1}{\sqrt{d_k}}$ 且残差缩放 "
        r"$\gamma \le \sqrt{\frac{2}{L \cdot d_m}}$，则总误差满足 "
        r"$E = \sum_{i=1}^{N} \frac{\alpha_i \cdot \beta_i \cdot \sqrt{x_i^2 + y_i^2 + z_i^2}}{\sqrt{1 + \gamma_i^2 \cdot \sigma_i^2}} + \frac{a_1 + a_2 + a_3 + a_4 + a_5 + a_6}{b_1 + b_2 + b_3 + b_4 + b_5 + b_6} \le \sqrt{M_{total} \cdot \delta_{max}}$。"
    )
    n21_latex_1010 = r"E = \sum_{i=1}^{N} \frac{\alpha_i \cdot \beta_i \cdot \sqrt{x_i^2 + y_i^2 + z_i^2}}{\sqrt{1 + \gamma_i^2 \cdot \sigma_i^2}} + \frac{a_1 + a_2 + a_3 + a_4 + a_5 + a_6}{b_1 + b_2 + b_3 + b_4 + b_5 + b_6} \le \sqrt{M_{total} \cdot \delta_{max}}"
    op_1010 = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n21",
                "kind": "formula",
                "tag": "核心定义",
                "icon": "∑",
                "label": "总误差上界公式",
                "parent_id": "n18",
                "quote": "则总误差满足",
                "latex": n21_latex_1010,
            },
            ensure_ascii=False,
        ),
        body_1010,
        existing_ghost_ids=set(),
    )
    assert op_1010 is not None and op_1010["kind"] == "formula"
    ev_1010 = op_1010["evidence"]
    assert body_1010[ev_1010["start"] : ev_1010["end"]] == ev_1010["quote"]
    assert "$E = " in ev_1010["quote"]
    assert r"\delta_{max}}$" in ev_1010["quote"]

    # heal_incomplete_node_evidence_ops 亦能将已存留的导语-only 公式引文原位扩展至包含公式本体
    lead_q = "则总误差满足"
    lead_s = body_1010.index(lead_q)
    healed = heal_incomplete_node_evidence_ops(
        body_1010,
        {
            "nodes": [
                {
                    "id": "n21",
                    "kind": "formula",
                    "label": "总误差上界公式",
                    "parent_id": "n18",
                    "latex": n21_latex_1010,
                    "evidence": {"start": lead_s, "end": lead_s + len(lead_q), "quote": lead_q},
                }
            ],
            "edges": [],
        },
    )
    assert len(healed) == 1
    assert "$E = " in healed[0]["evidence"]["quote"]
    assert r"\delta_{max}}$" in healed[0]["evidence"]["quote"]
    assert healed[0]["latex"] == n21_latex_1010


def test_r3_4_coordinated_measures_not_silently_dropped_from_label_or_review(tmp_path):
    """BUG-176bba-R3-4: 单句含多项并列治理/止损措施时，Prompt 与流后对账须避免压缩为单卡并静默丢弃前序操作项。"""
    from server.thinking_graph import (
        THINKING_SYSTEM_PROMPT,
        build_dropped_coordinated_measure_ops,
        build_prefix_aligned_messages,
        serialize_prefix_bytes,
    )

    body_1004 = (
        "Raft 节点磁盘抖动复盘："
        "需要把 WAL 目录迁移到独立 NVMe 分区并收紧 election-timeout 与 compaction 限速。"
    )
    quote_1004 = "需要把 WAL 目录迁移到独立 NVMe 分区并收紧 election-timeout 与 compaction 限速"
    q1004_s = body_1004.index(quote_1004)

    body_1115 = (
        "线上 Kafka 分区 ISR 频繁抖动导致消费端 Rebalance 风暴："
        "Broker 因 PageCache 刷盘停顿 3.8 秒被踢出 ISR，随后消费者组连续触发 14 轮全量重平衡，延迟 P99 飙升至 9.2 秒。"
        "建议调大 replica.lag.time.max.ms 并为消费端启用 CooperativeStickyAssignor 渐进式重平衡。"
    )
    quote_1115 = "建议调大 replica.lag.time.max.ms 并为消费端启用 CooperativeStickyAssignor 渐进式重平衡"
    q1115_s = body_1115.index(quote_1115)

    # 1) 系统提示词保持领域无关且明确要求并列治理/参数调整措施不可静默丢弃前序操作项
    for forbidden in ("WAL", "election-timeout", "replica.lag.time.max.ms", "CooperativeStickyAssignor", "Kafka"):
        assert forbidden not in THINKING_SYSTEM_PROMPT
    assert "并列" in THINKING_SYSTEM_PROMPT and "前序" in THINKING_SYSTEM_PROMPT

    # 2) 前缀对齐消息：两处场景均在末尾 [LIVE_TURN] 注入并列措施完整性提示，单措施句不注入
    msgs_1004 = build_prefix_aligned_messages(
        [],
        current_body=body_1004,
        current_graph={"nodes": [], "edges": []},
        topology="free_reflection",
    )
    assert "并列措施完整性提示" in msgs_1004[-1]["content"]

    msgs_1115 = build_prefix_aligned_messages(
        [],
        current_body=body_1115,
        current_graph={"nodes": [], "edges": []},
        topology="free_reflection",
    )
    assert "并列措施完整性提示" in msgs_1115[-1]["content"]

    msgs_single = build_prefix_aligned_messages(
        [],
        current_body="建议将客户端拓扑刷新周期收紧到 200ms。",
        current_graph={"nodes": [], "edges": []},
        topology="free_reflection",
    )
    assert "并列措施完整性提示" not in msgs_single[-1]["content"]

    # RadixAttention 固化前缀不受影响
    assert serialize_prefix_bytes([]) == serialize_prefix_bytes([])

    # 3) 2026-10-04 n14 (action): 丢弃 WAL 迁移与 election-timeout 时须补全
    graph_1004 = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "Raft 磁盘抖动复盘", "parent_id": None},
            {
                "id": "n14",
                "kind": "action",
                "tag": "治理措施",
                "icon": "🛠️",
                "label": "收紧 compaction 限速",
                "parent_id": "n1",
                "evidence": {
                    "start": q1004_s,
                    "end": q1004_s + len(quote_1004),
                    "quote": quote_1004,
                    "source_type": "diary_body",
                },
            },
        ],
        "edges": [{"id": "e_n1_n14", "from": "n1", "to": "n14", "relation": ""}],
    }
    ops_1004 = build_dropped_coordinated_measure_ops(graph_1004)
    assert len(ops_1004) == 1
    assert ops_1004[0]["id"] == "n14"
    assert ops_1004[0]["kind"] == "action"
    for term in ("WAL", "NVMe", "迁移", "election-timeout", "compaction", "限速"):
        assert term in ops_1004[0]["label"], f"missing {term} in {ops_1004[0]['label']}"
    assert ops_1004[0]["evidence"] == graph_1004["nodes"][1]["evidence"]

    # 幂等性校验
    repaired_1004 = {
        "nodes": [graph_1004["nodes"][0], {**graph_1004["nodes"][1], "label": ops_1004[0]["label"]}],
        "edges": graph_1004["edges"],
    }
    assert build_dropped_coordinated_measure_ops(repaired_1004) == []

    # 3b) 仅丢弃 seg2 内「与」连接的 election-timeout 亦须捕获
    graph_1004_partial = {
        "nodes": [
            graph_1004["nodes"][0],
            {**graph_1004["nodes"][1], "label": "把 WAL 目录迁移到独立 NVMe 分区并收紧 compaction 限速"},
        ],
        "edges": graph_1004["edges"],
    }
    ops_1004_partial = build_dropped_coordinated_measure_ops(graph_1004_partial)
    assert len(ops_1004_partial) == 1
    assert "election-timeout" in ops_1004_partial[0]["label"]

    # 3c) 若同父节点下已有 sibling action 覆盖 WAL 迁移，n14 仅需补齐自身 seg2 漏掉的 election-timeout，不重复吞并 WAL
    graph_1004_sibling_partial = {
        "nodes": [
            graph_1004["nodes"][0],
            {
                "id": "n13",
                "kind": "action",
                "tag": "治理措施",
                "icon": "🛠️",
                "label": "把 WAL 目录迁移到独立 NVMe 分区",
                "parent_id": "n1",
                "evidence": graph_1004["nodes"][1]["evidence"],
            },
            graph_1004["nodes"][1],
        ],
        "edges": [
            {"id": "e_n1_n13", "from": "n1", "to": "n13", "relation": ""},
            *graph_1004["edges"],
        ],
    }
    ops_sib_partial = build_dropped_coordinated_measure_ops(graph_1004_sibling_partial)
    assert len(ops_sib_partial) == 1
    assert ops_sib_partial[0]["id"] == "n14"
    assert "election-timeout" in ops_sib_partial[0]["label"]
    assert "WAL" not in ops_sib_partial[0]["label"]

    # 3d) 若 sibling action 已完整覆盖 WAL + election-timeout，则彻底 no-op
    graph_1004_split_ok = {
        "nodes": [
            graph_1004["nodes"][0],
            {
                "id": "n13",
                "kind": "action",
                "tag": "治理措施",
                "icon": "🛠️",
                "label": "把 WAL 目录迁移到独立 NVMe 分区",
                "parent_id": "n1",
                "evidence": graph_1004["nodes"][1]["evidence"],
            },
            {
                "id": "n14",
                "kind": "action",
                "tag": "治理措施",
                "icon": "🛠️",
                "label": "收紧 election-timeout 与 compaction 限速",
                "parent_id": "n1",
                "evidence": graph_1004["nodes"][1]["evidence"],
            },
        ],
        "edges": [
            {"id": "e_n1_n13", "from": "n1", "to": "n13", "relation": ""},
            *graph_1004["edges"],
        ],
    }
    assert build_dropped_coordinated_measure_ops(graph_1004_split_ok) == []

    # 3e) sibling fact 仅提及 WAL 背景不得误抑制被丢弃的 action 迁移操作
    graph_fact_not_suppress = {
        "nodes": [
            graph_1004["nodes"][0],
            {
                "id": "f_wal",
                "kind": "fact",
                "tag": "故障现象",
                "icon": "🩺",
                "label": "WAL 写入延迟飙升",
                "parent_id": "n1",
                "evidence": {"start": 0, "end": 10, "quote": "Raft 节点磁盘抖", "source_type": "diary_body"},
            },
            graph_1004["nodes"][1],
        ],
        "edges": graph_1004["edges"],
    }
    assert len(build_dropped_coordinated_measure_ops(graph_fact_not_suppress)) == 1

    # 4) 2026-11-15 n6 (conclusion): 同步补齐 label 与 ai_review 中的 replica.lag.time.max.ms
    graph_1115 = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "ISR 抖动引发 Rebalance 风暴", "parent_id": None},
            {
                "id": "n6",
                "kind": "conclusion",
                "tag": "止损建议",
                "icon": "💡",
                "label": "启用协作式渐进重平衡",
                "parent_id": "n1",
                "ai_review": "渐进式重平衡可减轻消费端全量抖动，但需核验旧版客户端兼容性与收敛耗时。",
                "evidence": {
                    "start": q1115_s,
                    "end": q1115_s + len(quote_1115),
                    "quote": quote_1115,
                    "source_type": "diary_body",
                },
            },
        ],
        "edges": [{"id": "e_n1_n6", "from": "n1", "to": "n6", "relation": ""}],
    }
    ops_1115 = build_dropped_coordinated_measure_ops(graph_1115)
    assert len(ops_1115) == 1
    assert ops_1115[0]["id"] == "n6"
    assert "replica.lag.time.max.ms" in ops_1115[0]["label"]
    assert "CooperativeStickyAssignor" in ops_1115[0]["label"]
    assert "replica.lag.time.max.ms" in ops_1115[0]["ai_review"]
    assert "渐进式重平衡可减轻消费端全量抖动" in ops_1115[0]["ai_review"]

    # 幂等性校验
    repaired_1115 = {
        "nodes": [
            graph_1115["nodes"][0],
            {
                **graph_1115["nodes"][1],
                "label": ops_1115[0]["label"],
                "ai_review": ops_1115[0]["ai_review"],
            },
        ],
        "edges": graph_1115["edges"],
    }
    assert build_dropped_coordinated_measure_ops(repaired_1115) == []

    # 4b) label 已包含两项措施但 ai_review 遗漏 replica.lag.time.max.ms 时仅补齐 ai_review
    graph_1115_review_only = {
        "nodes": [
            graph_1115["nodes"][0],
            {
                **graph_1115["nodes"][1],
                "label": "调大 replica.lag.time.max.ms 并启用 CooperativeStickyAssignor 渐进式重平衡",
            },
        ],
        "edges": graph_1115["edges"],
    }
    ops_rev_only = build_dropped_coordinated_measure_ops(graph_1115_review_only)
    assert len(ops_rev_only) == 1
    assert ops_rev_only[0]["label"] == graph_1115_review_only["nodes"][1]["label"]
    assert "replica.lag.time.max.ms" in ops_rev_only[0]["ai_review"]

    # 4c) ai_review 为空时亦应生成含缺失参数的评价
    graph_1115_no_review = {
        "nodes": [
            graph_1115["nodes"][0],
            {k: v for k, v in graph_1115["nodes"][1].items() if k != "ai_review"},
        ],
        "edges": graph_1115["edges"],
    }
    ops_no_rev = build_dropped_coordinated_measure_ops(graph_1115_no_review)
    assert len(ops_no_rev) == 1
    assert "replica.lag.time.max.ms" in ops_no_rev[0]["ai_review"]

    # 5) 负向对照与边界校验
    neg_cases = [
        # 单措施句
        ("action", "客户端拓扑刷新优化", "建议将客户端拓扑刷新周期收紧到 200ms"),
        # 含「合并/并发」复合词，不可误切
        ("action", "合并分片", "建议合并分片"),
        ("action", "开启并发限制", "建议开启并发限制"),
        # 非 action / conclusion 类型不可修改
        ("fact", "槽位表未同步", "从节点提升后未及时同步分片槽位表并触发连接池重试"),
        # 抽象改写（零命中）不强行替换
        ("action", "提升系统性能", "建议优化吞吐与延迟"),
    ]
    for kind, lbl, qt in neg_cases:
        g = {
            "nodes": [
                {
                    "id": "x1",
                    "kind": kind,
                    "label": lbl,
                    "parent_id": None,
                    "evidence": {"start": 0, "end": len(qt), "quote": qt, "source_type": "diary_body"},
                }
            ],
            "edges": [],
        }
        assert build_dropped_coordinated_measure_ops(g) == [], f"unexpected op for {(kind, lbl, qt)}"

    # 非正文来源节点不可改写
    g_non_body = {
        "nodes": [
            {
                **graph_1004["nodes"][1],
                "origin": "node_input",
            }
        ],
        "edges": [],
    }
    assert build_dropped_coordinated_measure_ops(g_non_body) == []

    # 共享通用动词/名词但参数标识符不同，以及词边界 Config vs ConfigV2 必须捕获
    g_shared_prefix = {
        "nodes": [
            {
                "id": "p1",
                "kind": "conclusion",
                "label": "调整参数 session.timeout.ms",
                "parent_id": None,
                "ai_review": "调大 session.timeout.ms 可降低误踢概率，但延长故障感知窗口。",
                "evidence": {
                    "start": 0,
                    "end": len("建议调整参数 replica.lag.time.max.ms 并调整参数 session.timeout.ms"),
                    "quote": "建议调整参数 replica.lag.time.max.ms 并调整参数 session.timeout.ms",
                    "source_type": "diary_body",
                },
            }
        ],
        "edges": [],
    }
    ops_shared = build_dropped_coordinated_measure_ops(g_shared_prefix)
    assert len(ops_shared) == 1
    assert "replica.lag.time.max.ms" in ops_shared[0]["label"]
    assert "replica.lag.time.max.ms" in ops_shared[0]["ai_review"]

    g_word_boundary = {
        "nodes": [
            {
                "id": "p2",
                "kind": "action",
                "label": "优化 ConfigV2",
                "parent_id": None,
                "evidence": {
                    "start": 0,
                    "end": len("建议优化 Config 与 ConfigV2"),
                    "quote": "建议优化 Config 与 ConfigV2",
                    "source_type": "diary_body",
                },
            }
        ],
        "edges": [],
    }
    ops_wb = build_dropped_coordinated_measure_ops(g_word_boundary)
    assert len(ops_wb) == 1
    assert "Config" in ops_wb[0]["label"] and "ConfigV2" in ops_wb[0]["label"]

    # 多句 quote 包含并列建议句同样应被识别
    multi_sent_q = "broker 停顿 3.8 秒。建议调大 replica.lag.time.max.ms 并为消费端启用 CooperativeStickyAssignor 渐进式重平衡"
    g_multi_sent = {
        "nodes": [
            {
                "id": "p3",
                "kind": "conclusion",
                "label": "启用协作式渐进重平衡",
                "parent_id": None,
                "ai_review": "渐进式重平衡能减少停顿抖动。",
                "evidence": {
                    "start": 0,
                    "end": len(multi_sent_q),
                    "quote": multi_sent_q,
                    "source_type": "diary_body",
                },
            }
        ],
        "edges": [],
    }
    ops_multi = build_dropped_coordinated_measure_ops(g_multi_sent)
    assert len(ops_multi) == 1
    assert "replica.lag.time.max.ms" in ops_multi[0]["label"]
    assert "replica.lag.time.max.ms" in ops_multi[0]["ai_review"]

    # 6) 端到端通过 iter_thinking_stream_events 验证落盘 checkpoint 修复 n14 与 n6
    async def _run() -> None:
        db = Database(tmp_path / "r3_4_coordinated.db")
        try:
            stream_client = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n1",
                        "kind": "issue",
                        "tag": "故障复盘",
                        "icon": "🩺",
                        "label": "ISR 抖动引发 Rebalance 风暴",
                        "parent_id": None,
                        "quote": "线上 Kafka 分区 ISR 频繁抖动导致消费端 Rebalance 风暴",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n6",
                        "kind": "conclusion",
                        "tag": "止损建议",
                        "icon": "💡",
                        "label": "启用协作式渐进重平衡",
                        "parent_id": "n1",
                        "quote": quote_1115,
                        "ai_review": "渐进式重平衡可减轻消费端全量抖动，但需核验旧版客户端兼容性与收敛耗时。",
                    },
                    {"op": "upsert_edge", "id": "e1", "from": "n1", "to": "n6", "relation": ""},
                ]
            )
            req = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-11-15",
                    "seq": 1,
                    "body": body_1115,
                    "prev_body": "",
                    "current_graph": {"nodes": [], "edges": []},
                    "auto_checkpoint": True,
                }
            )
            evs = [
                ev
                async for ev in iter_thinking_stream_events(
                    db,
                    ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=stream_client),  # type: ignore[arg-type]
                    req,
                )
            ]
            ckpt = next(ev.data["checkpoint"] for ev in evs if ev.event == "checkpoint")
            by_id = {n["id"]: n for n in ckpt["graph"]["nodes"]}
            n6 = by_id["n6"]
            assert "replica.lag.time.max.ms" in n6["label"]
            assert "CooperativeStickyAssignor" in n6["label"]
            assert "replica.lag.time.max.ms" in n6["ai_review"]
            ev6 = n6["evidence"]
            assert body_1115[ev6["start"] : ev6["end"]] == ev6["quote"]

            stream_client_1004 = _ScriptedStreamClient(
                [
                    {
                        "op": "upsert_node",
                        "id": "n1",
                        "kind": "issue",
                        "tag": "故障复盘",
                        "icon": "🩺",
                        "label": "Raft 磁盘抖动复盘",
                        "parent_id": None,
                        "quote": "Raft 节点磁盘抖动复盘",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n14",
                        "kind": "action",
                        "tag": "治理措施",
                        "icon": "🛠️",
                        "label": "收紧 compaction 限速",
                        "parent_id": "n1",
                        "quote": quote_1004,
                    },
                    {"op": "upsert_edge", "id": "e14", "from": "n1", "to": "n14", "relation": ""},
                ]
            )
            req_1004 = ThinkingStreamRequest.model_validate(
                {
                    "diary_id": "diary-2026-10-04",
                    "seq": 1,
                    "body": body_1004,
                    "prev_body": "",
                    "current_graph": {"nodes": [], "edges": []},
                    "auto_checkpoint": True,
                }
            )
            evs_1004 = [
                ev
                async for ev in iter_thinking_stream_events(
                    db,
                    ThinkingEngineBundle(gate_client=_StubGateClient(), stream_client=stream_client_1004),  # type: ignore[arg-type]
                    req_1004,
                )
            ]
            ckpt_1004 = next(ev.data["checkpoint"] for ev in evs_1004 if ev.event == "checkpoint")
            by_id_1004 = {n["id"]: n for n in ckpt_1004["graph"]["nodes"]}
            n14 = by_id_1004["n14"]
            for term in ("WAL", "NVMe", "迁移", "election-timeout", "compaction", "限速"):
                assert term in n14["label"], f"missing {term} in {n14['label']}"
            ev14 = n14["evidence"]
            assert body_1004[ev14["start"] : ev14["end"]] == ev14["quote"]
        finally:
            db.close()

    asyncio.run(_run())


def test_bug_176bba_r4_3_backend_protects_ancestors_of_non_source_protected_nodes() -> None:
    from server.thinking_graph import collect_protected_ancestor_ids, reconcile_deletion_lexical
    from server.thinking_service import _can_reconcile_remove_node

    graph = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "单库扩展", "parent_id": None, "origin": "body"},
            {"id": "n2", "kind": "option", "label": "垂直升级", "parent_id": "n1", "origin": "body"},
            {"id": "n3", "kind": "option", "label": "双微服务", "parent_id": "n1", "origin": "body"},
            {"id": "d1", "kind": "pro", "label": "独立扩容", "parent_id": "n3", "origin": "ai_diverged", "stage": "committed"},
            {"id": "m1", "kind": "fact", "label": "Lua 预扣", "parent_id": "n3", "origin": "node_input", "stage": "committed"},
            {"id": "r1", "kind": "issue", "label": "独立文献议题", "parent_id": None, "origin": "body"},
            {"id": "s1", "kind": "source", "label": "外部论文", "parent_id": "r1", "origin": "reference"},
            {"id": "sf1", "kind": "fact", "label": "文献摘录", "parent_id": "s1", "origin": "reference"},
        ],
        "edges": [],
    }
    ancestors = collect_protected_ancestor_ids(graph)
    assert ancestors == {"n1", "n3"}

    remove_ids = reconcile_deletion_lexical(graph, raw_text="", deleted_text="单库扩展")
    assert set(remove_ids) == {"n2", "r1"}

    by_id = {n["id"]: n for n in graph["nodes"]}
    assert _can_reconcile_remove_node(by_id["n1"], "无关正文", graph) is False
    assert _can_reconcile_remove_node(by_id["n3"], "无关正文", graph) is False
    assert _can_reconcile_remove_node(by_id["n2"], "无关正文", graph) is True
    assert _can_reconcile_remove_node(by_id["r1"], "无关正文", graph) is True


def test_bug_176bba_r4_4_preserves_explicit_options_and_pending_items_in_coalescer_and_prompts(
    tmp_path,
) -> None:
    """BUG-176bba-R4-4: 显式「备选方案是 A 和 B」与并列待决项「X 和 Y 还没摸清」不得被静默归并丢卡或跳号。"""
    from server.thinking_graph import (
        THINKING_SYSTEM_PROMPT,
        ClauseContinuationCoalescer,
        apply_graph_op,
        build_dropped_alternative_option_ops,
        build_prefix_aligned_messages,
        parse_and_validate_graph_op,
    )

    body = (
        "我们准备给搜索服务做缓存架构升级，备选方案是本地 Caffeine 缓存和 Redis 集群。"
        "目前 P99 延迟 180ms，目标降到 30ms 以内，但热点 Key 分布和内存预算上限还没摸清。"
        "如果单机故障导致缓存雪崩该怎么降级？"
    )
    opt_full = "备选方案是本地 Caffeine 缓存和 Redis 集群"
    opt_a = "备选方案是本地 Caffeine 缓存"
    opt_a_short = "本地 Caffeine 缓存"
    opt_b = "Redis 集群"
    pend_full = "热点 Key 分布和内存预算上限还没摸清"
    pend_a = "热点 Key 分布"
    pend_b = "内存预算上限还没摸清"

    # 1) 系统提示词保持领域无关，且末尾 [LIVE_TURN] 对并行备选与并列待决项给出提示
    for forbidden in ("Caffeine", "热点 Key", "内存预算上限"):
        assert forbidden not in THINKING_SYSTEM_PROMPT
    msgs = build_prefix_aligned_messages(
        [],
        current_body=body,
        current_graph={"nodes": [], "edges": []},
        topology="tradeoff_decision",
    )
    assert "备选" in msgs[-1]["content"] and ("和" in msgs[-1]["content"] or "并列" in msgs[-1]["content"])
    assert "待决" in msgs[-1]["content"]

    def _run_sequence(raw_ops: list[dict[str, Any]]) -> list[dict[str, Any]]:
        coal = ClauseContinuationCoalescer(body)
        wg: dict[str, Any] = {"nodes": [], "edges": []}
        for raw in raw_ops:
            parsed = parse_and_validate_graph_op(
                json.dumps(raw, ensure_ascii=False),
                body,
                existing_ghost_ids=set(),
            )
            assert parsed is not None, f"unexpected parse drop: {raw}"
            out = coal.process(parsed, wg)
            if out is not None:
                wg = apply_graph_op(wg, out)
        return wg["nodes"]

    base_head = [
        {"op": "upsert_node", "id": "n1", "kind": "issue", "tag": "架构选型", "icon": "🧭", "label": "搜索服务缓存架构升级", "parent_id": None, "quote": "我们准备给搜索服务做缓存架构升级"},
    ]
    base_mid = [
        {"op": "upsert_node", "id": "n4", "kind": "fact", "tag": "性能基线", "icon": "📊", "label": "P99 延迟 180ms", "parent_id": "n1", "quote": "目前 P99 延迟 180ms"},
        {"op": "upsert_node", "id": "n5", "kind": "fact", "tag": "目标红线", "icon": "🎯", "label": "目标降到 30ms 以内", "parent_id": "n1", "quote": "目标降到 30ms 以内"},
    ]
    base_tail = [
        {"op": "upsert_node", "id": "n8", "kind": "ghost_question", "tag": "盲点追问", "icon": "❓", "label": "缓存雪崩的降级策略", "parent_id": "n1", "insert_skeleton": "关于缓存雪崩降级，我的判断是："},
    ]

    # Case A: 紧邻切分（复现 real_sglang 跳号缺 n3/n7）
    nodes_adj = _run_sequence([
        *base_head,
        {"op": "upsert_node", "id": "n2", "kind": "option", "tag": "候选路线", "icon": "⚡", "label": "本地 Caffeine 缓存", "parent_id": "n1", "quote": opt_a},
        {"op": "upsert_node", "id": "n3", "kind": "option", "tag": "候选路线", "icon": "⚡", "label": "Redis 集群", "parent_id": "n1", "quote": opt_b},
        *base_mid,
        {"op": "upsert_node", "id": "n6", "kind": "fact", "tag": "待决事项", "icon": "⏳", "label": "热点 Key 分布待摸清", "parent_id": "n1", "quote": pend_a},
        {"op": "upsert_node", "id": "n7", "kind": "fact", "tag": "待决事项", "icon": "⏳", "label": "内存预算上限待定", "parent_id": "n1", "quote": pend_b},
        *base_tail,
    ])
    assert [n["id"] for n in nodes_adj] == ["n1", "n2", "n3", "n4", "n5", "n6", "n7", "n8"]
    by_id_adj = {n["id"]: n for n in nodes_adj}
    assert by_id_adj["n2"]["label"] == "本地 Caffeine 缓存"
    assert by_id_adj["n3"]["label"] == "Redis 集群"
    assert by_id_adj["n6"]["label"] == "热点 Key 分布待摸清"
    assert by_id_adj["n7"]["label"] == "内存预算上限待定"

    # Case B: 重叠扩展（先短后全句）
    nodes_ext = _run_sequence([
        *base_head,
        {"op": "upsert_node", "id": "n2", "kind": "option", "tag": "候选路线", "icon": "⚡", "label": "本地 Caffeine 缓存", "parent_id": "n1", "quote": opt_a},
        {"op": "upsert_node", "id": "n3", "kind": "option", "tag": "候选路线", "icon": "⚡", "label": "Redis 集群", "parent_id": "n1", "quote": opt_full},
        *base_mid,
        {"op": "upsert_node", "id": "n6", "kind": "fact", "tag": "待决事项", "icon": "⏳", "label": "热点 Key 分布待摸清", "parent_id": "n1", "quote": pend_a},
        {"op": "upsert_node", "id": "n7", "kind": "fact", "tag": "待决事项", "icon": "⏳", "label": "内存预算上限待定", "parent_id": "n1", "quote": pend_full},
        *base_tail,
    ])
    assert [n["id"] for n in nodes_ext] == ["n1", "n2", "n3", "n4", "n5", "n6", "n7", "n8"]
    for nid in ("n2", "n3", "n6", "n7"):
        ev = next(n["evidence"] for n in nodes_ext if n["id"] == nid)
        assert body[ev["start"] : ev["end"]] == ev["quote"]

    # Case C: 反向包含（先全句后子切片）
    nodes_rev = _run_sequence([
        *base_head,
        {"op": "upsert_node", "id": "n2", "kind": "option", "tag": "候选路线", "icon": "⚡", "label": "Redis 集群", "parent_id": "n1", "quote": opt_full},
        {"op": "upsert_node", "id": "n3", "kind": "option", "tag": "候选路线", "icon": "⚡", "label": "本地 Caffeine 缓存", "parent_id": "n1", "quote": opt_a_short},
        *base_mid,
        {"op": "upsert_node", "id": "n6", "kind": "fact", "tag": "待决事项", "icon": "⏳", "label": "内存预算上限待定", "parent_id": "n1", "quote": pend_full},
        {"op": "upsert_node", "id": "n7", "kind": "fact", "tag": "待决事项", "icon": "⏳", "label": "热点 Key 分布待摸清", "parent_id": "n1", "quote": pend_a},
        *base_tail,
    ])
    assert [n["id"] for n in nodes_rev] == ["n1", "n2", "n3", "n4", "n5", "n6", "n7", "n8"]

    # Case D: 共享整句引文（同 span 不同并列项）
    nodes_same = _run_sequence([
        *base_head,
        {"op": "upsert_node", "id": "n2", "kind": "option", "tag": "候选路线", "icon": "⚡", "label": "Redis 集群", "parent_id": "n1", "quote": opt_full},
        {"op": "upsert_node", "id": "n3", "kind": "option", "tag": "候选路线", "icon": "⚡", "label": "本地 Caffeine 缓存", "parent_id": "n1", "quote": opt_full},
        *base_mid,
        {"op": "upsert_node", "id": "n6", "kind": "fact", "tag": "待决事项", "icon": "⏳", "label": "内存预算上限待定", "parent_id": "n1", "quote": pend_full},
        {"op": "upsert_node", "id": "n7", "kind": "fact", "tag": "待决事项", "icon": "⏳", "label": "热点 Key 分布待摸清", "parent_id": "n1", "quote": pend_full},
        *base_tail,
    ])
    assert [n["id"] for n in nodes_same] == ["n1", "n2", "n3", "n4", "n5", "n6", "n7", "n8"]

    # Case E: 兜底——若模型仍仅产出单个 option 且 quote 为「备选方案是 A 和 B」，应幂等补全双方名称
    q_s = body.index(opt_full)
    single_opt_graph = {
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "搜索服务缓存架构升级", "parent_id": None},
            {
                "id": "n2",
                "kind": "option",
                "tag": "候选路线",
                "icon": "⚡",
                "label": "Redis 集群",
                "parent_id": "n1",
                "evidence": {"start": q_s, "end": q_s + len(opt_full), "quote": opt_full},
            },
        ],
        "edges": [{"id": "e_n1_n2", "from": "n1", "to": "n2", "relation": ""}],
    }
    alt_ops = build_dropped_alternative_option_ops(single_opt_graph)
    assert len(alt_ops) == 1
    assert alt_ops[0]["id"] == "n2"
    assert "本地 Caffeine 缓存" in alt_ops[0]["label"] and "Redis 集群" in alt_ops[0]["label"]
    both_opt_graph = {
        "nodes": [
            *single_opt_graph["nodes"],
            {
                "id": "n3",
                "kind": "option",
                "tag": "候选路线",
                "icon": "⚡",
                "label": "本地 Caffeine 缓存",
                "parent_id": "n1",
                "evidence": {"start": body.index(opt_a_short), "end": body.index(opt_a_short) + len(opt_a_short), "quote": opt_a_short},
            },
        ],
        "edges": single_opt_graph["edges"],
    }
    assert build_dropped_alternative_option_ops(both_opt_graph) == []

    # Case F: 负向对照——悬空「和」结尾续写与同义扩展仍正常归并；含「饱和/参与/及时」词内单字不得误拆
    dangling_p = "热点 Key 分布和"
    ds = body.index(dangling_p)
    de = ds + len(dangling_p)
    coal_d = ClauseContinuationCoalescer(body)
    op_d = coal_d.process(
        {
            "op": "upsert_node",
            "id": "n7",
            "kind": "fact",
            "label": "热点 Key 与内存预算上限待定",
            "parent_id": "n1",
            "evidence": {"start": de, "end": body.index(pend_b) + len(pend_b), "quote": pend_b},
        },
        {
            "nodes": [
                {
                    "id": "n6",
                    "kind": "fact",
                    "label": "热点 Key 分布待摸清",
                    "parent_id": "n1",
                    "evidence": {"start": ds, "end": de, "quote": dangling_p},
                }
            ],
            "edges": [],
        },
    )
    assert op_d is not None and op_d["id"] == "n6"

    # 词内「饱和」不得误判为并列连接词「和」
    lex_body = "系统处于高饱和状态需要持续观察。"
    ls1 = lex_body.index("系统处于高")
    le1 = ls1 + len("系统处于高")
    le2 = lex_body.index("。")
    coal_lex = ClauseContinuationCoalescer(lex_body)
    op_lex = coal_lex.process(
        {
            "op": "upsert_node",
            "id": "n2",
            "kind": "fact",
            "label": "饱和状态持续观察",
            "parent_id": "n1",
            "evidence": {"start": le1, "end": le2, "quote": lex_body[le1:le2]},
        },
        {
            "nodes": [
                {
                    "id": "n1_f",
                    "kind": "fact",
                    "label": "系统处于高负载",
                    "parent_id": "n1",
                    "evidence": {"start": ls1, "end": le1, "quote": lex_body[ls1:le1]},
                }
            ],
            "edges": [],
        },
    )
    assert op_lex is not None and op_lex["id"] == "n1_f"


def test_bug_176bba_r4_5_clean_latex_wraps_underscore_identifiers_and_divergence_prompt() -> None:
    """BUG-176bba-R4-5: 多词下划线英文标识符须规范包裹 \\text{...} 并保持常规数学下标零退化。"""
    from server.thinking_graph import (
        DIVERGENCE_SYSTEM_PROMPT,
        _has_unknown_latex_command,
        _is_valid_formula_latex,
        clean_latex_expression,
    )

    # 1) 发散 Prompt 需引导多词下划线标识符使用 \text{...}，但禁止硬编码缺陷样本词
    assert r"\text{" in DIVERGENCE_SYSTEM_PROMPT
    assert "下划线" in DIVERGENCE_SYSTEM_PROMPT
    for sample_tok in ("final_order_success", "deduct_ok", "event_delivery"):
        assert sample_tok not in DIVERGENCE_SYSTEM_PROMPT

    # 2) 多词下划线标识符规范化包裹并转义 \_
    raw = r"final_order_success = P(deduct_ok) \times P(event_delivery)"
    cleaned = clean_latex_expression(raw)
    assert cleaned == r"\text{final\_order\_success} = P(\text{deduct\_ok}) \times P(\text{event\_delivery})"
    assert _has_unknown_latex_command(cleaned) is False
    assert _is_valid_formula_latex(cleaned) is True

    # 3) 幂等性与常规下标/已包裹 span 零误伤
    assert clean_latex_expression(cleaned) == cleaned
    preserved_cases = [
        r"d_k = 64, \quad M_{kv} = 2 b s h l",
        r"L \le \sqrt{\frac{2 M_{kv}}{d_h \cdot n_{layers}}}",
        r"T_p99 \le 30\text{ ms}, \quad \sigma_s^2 + x_1 + a_i",
        r"\text{final\_order\_success} = \mathrm{deduct\_ok}",
        r"M_{foo_bar} = \operatorname{my_op}(x_i)",
        r"step_2 = step_1 + 1",
    ]
    for expr in preserved_cases:
        assert clean_latex_expression(expr) == expr, f"unexpected rewrite: {expr} -> {clean_latex_expression(expr)}"


def test_ghost_question_label_strips_copied_insert_skeleton_colon() -> None:
    """BUG-176bba-R2-5: 模型把 insert_skeleton 原样写进 label 时自动还原干净标题，保留完整续写骨架。"""
    import json
    from server.thinking_graph import parse_and_validate_graph_op

    raw_body = "核心议题：订单服务高并发写入选哪种消息队列？约束条件：端到端延迟上限严格控制在 50 毫秒以内。"
    op = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n4",
                "kind": "ghost_question",
                "tag": "待决选型",
                "icon": "❓",
                "label": "关于「候选消息队列如何取舍」，我的判断是：",
                "parent_id": "n1",
                "insert_skeleton": "关于「候选消息队列如何取舍」，我的判断是：",
            },
            ensure_ascii=False,
        ),
        raw_body,
        existing_ghost_ids=set(),
    )
    assert op is not None
    assert op["label"] == "候选消息队列如何取舍"
    assert not op["label"].endswith(("：", ":"))
    assert op["insert_skeleton"] == "关于「候选消息队列如何取舍」，我的判断是："

    # 正常问题标题保持原样，不误裁切
    normal_op = parse_and_validate_graph_op(
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n5",
                "kind": "ghost_question",
                "label": "灰度切换失败时如何快速回滚？",
                "parent_id": "n1",
                "insert_skeleton": "关于「灰度切换失败时如何快速回滚」，我的判断是：",
            },
            ensure_ascii=False,
        ),
        raw_body,
        existing_ghost_ids=set(),
    )
    assert normal_op is not None
    assert normal_op["label"] == "灰度切换失败时如何快速回滚？"
    assert normal_op["insert_skeleton"] == "关于「灰度切换失败时如何快速回滚」，我的判断是："











