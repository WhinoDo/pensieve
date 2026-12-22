"""实时辅助思考图谱插件（SSE 双轨增量出图 + Checkpoint 分支回滚 + 显式 Pin 参考）。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections.abc import AsyncIterator
from typing import Any, Literal

from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from ..thinking_io import (
    ThinkingIOError,
    export_board_payload,
    import_board_payload,
)

from ..inbox import PreviewChanged, apply_documents, document_hash, preview_documents
from ..memory.profile_kb import (
    compile_personal_profile_block,
    get_personal_profile,
    list_knowledge_documents,
    retrieve_knowledge_context,
    save_personal_profile,
    set_knowledge_document_mode,
)
from ..memory.reference_store import (
    attach_reference_to_node,
    get_reference_document_detail,
    list_node_references,
    retrieve_reference_chunks,
)
from ..memory.sidecar_rag import OptionalOnnxEmbedder
from ..pensieve import PensieveModule
from ..schema import SchemaError
from ..thinking_graph import (
    ClauseContinuationCoalescer,
    GateDecision,
    MockThinkingEngine,
    ReconcileDecisionResult,
    ThinkingBoardError,
    ThinkingBoardNotFound,
    ThinkingCheckpointError,
    ThinkingCheckpointNotFound,
    ThinkingEngineBundle,
    ThinkingTopology,
    analyze_body_deletion,
    apply_graph_op,
    auto_title_thinking_board_if_untitled,
    build_answered_ghost_fallback_child_ops,
    build_answered_ghost_pre_ops,
    build_default_thinking_engine,
    build_missing_conclusion_review_ops,
    build_card_chat_messages,
    build_node_divergence_messages,
    build_prefix_aligned_messages,
    build_thinking_tour_messages,
    collect_answered_ghost_spans,
    collect_inherited_ref_doc_ids,
    collect_reconcile_candidate_nodes,
    compute_text_delta,
    create_checkpoint,
    create_thinking_board,
    delete_thinking_board,
    derive_first_board_title,
    describe_engine_runtime,
    extract_active_sentence,
    extract_node_ancestor_path,
    get_ancestor_chain,
    get_thinking_board,
    is_action_breakdown_under_split,
    is_incomplete_trailing_clause,
    is_non_body_origin_node,
    is_unanswered_skeleton_only_text,
    list_checkpoints,
    list_thinking_boards,
    normalize_graph_state,
    pin_reference_to_checkpoint,
    plan_structural_tour_stops,
    reconcile_deletion_lexical,
    resolve_divergence_client,
    rollback_to_checkpoint,
    route_stream_op_for_answered_ghosts,
    sanitize_thinking_input,
    select_reasoning_profile,
    should_auto_checkpoint,
    synthesize_graph_to_markdown,
    topology_to_entry_mode,
    update_thinking_board,
)
from .imports import require_session

router = APIRouter()


class EvidenceSpan(BaseModel):
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    quote: str = Field(min_length=1)
    source_type: Literal["diary_body", "node_note", "inbox_doc"] | None = None
    source_id: str | None = Field(default=None, max_length=128)
    chunk_id: str | None = Field(default=None, max_length=128)


class GraphNodeModel(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    kind: Literal["issue", "conclusion", "formula", "fact", "action", "option", "pro", "con", "ghost_question", "source"]
    label: str = Field(min_length=1, max_length=240)
    parent_id: str | None = None
    evidence: EvidenceSpan | None = None
    insert_skeleton: str | None = None
    pinned: bool | None = None
    x: float | None = None
    y: float | None = None
    origin: Literal["body", "node_input", "reference", "ai_diverged"] | None = None
    stage: Literal["committed", "candidate"] | None = None
    collapsed: bool | None = None
    note: str | None = Field(default=None, max_length=400)
    ai_review: str | None = Field(default=None, max_length=280)
    latex: str | None = Field(default=None, max_length=600)
    ref_doc_ids: list[str] | None = None
    personal_eligible: bool | None = None


class GraphEdgeModel(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    source: str = Field(alias="from", min_length=1, max_length=64)
    target: str = Field(alias="to", min_length=1, max_length=64)
    relation: str = Field(default="", max_length=40)
    edge_kind: Literal["tree", "reference_link"] | None = None

    model_config = {"populate_by_name": True}


class GraphStateModel(BaseModel):
    nodes: list[GraphNodeModel] = Field(default_factory=list)
    edges: list[GraphEdgeModel] = Field(default_factory=list)

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "nodes": [n.model_dump(exclude_none=True) for n in self.nodes],
            "edges": [e.model_dump(by_alias=True, exclude_none=True) for e in self.edges],
        }


class ThinkingStreamRequest(BaseModel):
    diary_id: str = Field(min_length=1, max_length=128)
    diary_date: str | None = Field(default=None, max_length=32)
    parent_ckpt_id: str | None = Field(default=None, max_length=64)
    body: str = Field(default="", max_length=200_000)
    prev_body: str = Field(default="", max_length=200_000)
    current_graph: GraphStateModel = Field(default_factory=GraphStateModel)
    seq: int = Field(default=1, ge=1)
    auto_checkpoint: bool = True
    refresh_profile: bool = False
    pruned_locally: bool = False
    mood: str | None = Field(default=None, max_length=40)
    energy: str | None = Field(default=None, max_length=40)
    topology_override: ThinkingTopology | None = None


class PinnedReferenceItem(BaseModel):
    ref_id: str = Field(min_length=1, max_length=128)
    source_type: str = Field(default="dataset_item", max_length=32)
    title: str = Field(default="", max_length=160)
    snippet: str = Field(default="", max_length=400)
    relation: Literal["similar_case", "view_shift", "archived_attempt"] = "similar_case"
    pinned_at: str | None = None


class CheckpointItem(BaseModel):
    ckpt_id: str
    diary_id: str
    parent_ckpt_id: str | None = None
    branch_name: str
    status: Literal["active", "archived"]
    diary_body_snapshot: str
    graph: dict[str, Any]
    pinned_rag: list[dict[str, Any]]
    archive_note: str | None = None
    metrics: dict[str, Any]
    profile_snapshot: str | None = None
    trigger_kind: Literal["text_milestone", "node_diverge", "ref_attach", "manual"] = "text_milestone"
    focus_node_id: str | None = None
    created_at: str


class CheckpointsResponse(BaseModel):
    diary_id: str
    active_ckpt_id: str | None = None
    checkpoints: list[CheckpointItem]


class CreateCheckpointRequest(BaseModel):
    diary_id: str = Field(min_length=1, max_length=128)
    parent_ckpt_id: str | None = Field(default=None, max_length=64)
    diary_body_snapshot: str = Field(default="", max_length=200_000)
    graph: GraphStateModel = Field(default_factory=GraphStateModel)
    branch_name: str | None = Field(default=None, max_length=64)
    metrics: dict[str, Any] = Field(default_factory=dict)
    trigger_kind: Literal["text_milestone", "node_diverge", "ref_attach", "manual"] = "manual"
    focus_node_id: str | None = Field(default=None, max_length=64)


class RollbackRequest(BaseModel):
    diary_id: str = Field(min_length=1, max_length=128)
    target_ckpt_id: str = Field(min_length=1, max_length=64)
    archive_note: str | None = Field(default=None, max_length=400)


class RollbackResponse(BaseModel):
    active_checkpoint: CheckpointItem
    archived_ckpt_ids: list[str]
    checkpoints: list[CheckpointItem]


class PinReferenceRequest(BaseModel):
    ckpt_id: str = Field(min_length=1, max_length=64)
    reference: PinnedReferenceItem
    node_id: str | None = Field(default=None, max_length=64)
    predicted_relation: Literal["similar_case", "view_shift", "archived_attempt"] | None = None
    gate_prediction: dict[str, Any] | None = None


class PinReferenceResponse(BaseModel):
    checkpoint: CheckpointItem


class GlossaryItemModel(BaseModel):
    term: str = Field(min_length=1, max_length=60)
    definition: str = Field(default="", max_length=200)


class ConfirmedMemoryItemModel(BaseModel):
    id: str
    kind: str
    text: str


class PersonalProfileResponse(BaseModel):
    owner_id: str
    configured: bool
    enabled: bool
    role_context: str
    glossary: list[GlossaryItemModel]
    splitting_prefs: str
    auto_merge_memories: bool
    updated_at: str | None = None
    confirmed_memories: list[ConfirmedMemoryItemModel]
    compiled_preview: str


class UpdatePersonalProfileRequest(BaseModel):
    enabled: bool = True
    role_context: str = Field(default="", max_length=600)
    glossary: list[GlossaryItemModel] = Field(default_factory=list, max_length=80)
    splitting_prefs: str = Field(default="", max_length=600)
    auto_merge_memories: bool = False


class KnowledgeDocumentItem(BaseModel):
    id: str
    batch_id: str
    title: str
    source_kind: str
    source_path: str | None = None
    chars: int
    chunk_count: int
    preview: str
    kb_mode: Literal["context", "sidecar", "off"]
    created_at: str
    updated_at: str


class KnowledgeListResponse(BaseModel):
    documents: list[KnowledgeDocumentItem]
    counts: dict[str, int]


class UpdateKnowledgeModeRequest(BaseModel):
    kb_mode: Literal["context", "sidecar", "off"]


class QuickAddKnowledgeRequest(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    content: str = Field(min_length=1, max_length=200_000)
    kb_mode: Literal["context", "sidecar", "off"] = "context"


class QuickAddKnowledgeResponse(BaseModel):
    ok: bool
    added: int
    skipped: int
    document: KnowledgeDocumentItem | None = None


def _resolve_engine(request: Request) -> ThinkingEngineBundle:
    custom = getattr(request.app.state, "thinking_engine", None)
    if isinstance(custom, ThinkingEngineBundle):
        return custom
    return build_default_thinking_engine()


def _format_sse(event: str, payload: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _graph_structure_signature(
    graph: dict[str, Any],
) -> tuple[tuple[tuple[str, str, str, str, str, str], ...], tuple[tuple[str, str], ...]]:
    """提取图谱节点属性与边集合签名，用于检测前端本地剪枝、盲点卡原地转正或字段编辑产生的实质变更。"""
    state = normalize_graph_state(graph)
    node_sigs = tuple(
        sorted(
            (
                str(n.get("id") or ""),
                str(n.get("kind") or ""),
                str(n.get("stage") or "committed"),
                str(n.get("label") or ""),
                str(n.get("ai_review") or ""),
                str(n.get("latex") or ""),
            )
            for n in state["nodes"]
            if n.get("id")
        )
    )
    edge_pairs = tuple(
        sorted(
            (str(e.get("from") or ""), str(e.get("to") or ""))
            for e in state["edges"]
            if e.get("from") and e.get("to")
        )
    )
    return node_sigs, edge_pairs


def _maybe_auto_title_board(
    db: Any,
    diary_id: str,
    *,
    active_topic: str | None,
    graph: dict[str, Any],
) -> str | None:
    """当独立思考画板在 DB 中仍为默认未命名且画布已有有效节点时，原子写入推导标题（绝不覆盖手改名）。"""
    if not diary_id.startswith("board-"):
        return None
    nodes = graph.get("nodes") if isinstance(graph, dict) else None
    if not isinstance(nodes, list) or len(nodes) == 0:
        return None
    candidate_title = derive_first_board_title(
        active_topic=active_topic,
        graph=graph,
    )
    if not candidate_title:
        return None
    return auto_title_thinking_board_if_untitled(db, diary_id, candidate_title)


@router.post("/api/thinking/stream")
async def stream_thinking_graph(
    body: ThinkingStreamRequest,
    request: Request,
    _: str = Depends(require_session),
) -> StreamingResponse:
    """实时双轨 SSE：先推 0.6B gate，再并发流式推送 graph_op 与旁路 rag_hint，最后落 Checkpoint。"""
    db = request.app.state.db
    engine = _resolve_engine(request)
    initial_graph = normalize_graph_state(body.current_graph.to_wire_dict())
    ancestor_chain = get_ancestor_chain(db, body.parent_ckpt_id, diary_id=body.diary_id)
    effective_parent_ckpt_id = ancestor_chain[-1]["ckpt_id"] if ancestor_chain else None

    async def event_stream() -> AsyncIterator[str]:
        graph_summary = json.dumps(initial_graph, ensure_ascii=False, separators=(",", ":"))
        effective_prev_body = (
            body.prev_body
            if body.prev_body
            else (str(ancestor_chain[-1].get("diary_body_snapshot") or "") if ancestor_chain else "")
        )
        sanitized_body, template_meta = sanitize_thinking_input(body.body)
        sanitized_prev_body, _ = sanitize_thinking_input(effective_prev_body)
        ambient_meta: dict[str, str] = dict(template_meta)
        if body.mood and body.mood.strip():
            ambient_meta["心情"] = body.mood.strip()
        if body.energy and body.energy.strip():
            ambient_meta["精力"] = body.energy.strip()

        deletion = analyze_body_deletion(effective_prev_body, body.body)
        has_initial_nodes = len(initial_graph["nodes"]) > 0
        answered_ghost_map = collect_answered_ghost_spans(body.body, initial_graph)
        delta_since_prev = compute_text_delta(sanitized_prev_body, sanitized_body).strip()
        is_unanswered_skeleton_delta = bool(delta_since_prev) and is_unanswered_skeleton_only_text(
            delta_since_prev, initial_graph
        )
        force_deletion_reconcile = has_initial_nodes and deletion.is_significant
        pure_deletion = force_deletion_reconcile and not deletion.added_text.strip()
        reconcile_candidates = (
            collect_reconcile_candidate_nodes(initial_graph, body.body)
            if (has_initial_nodes and (deletion.is_significant or body.pruned_locally))
            else []
        )
        local_graph_changed = body.pruned_locally or (
            bool(ancestor_chain)
            and _graph_structure_signature(initial_graph)
            != _graph_structure_signature(ancestor_chain[-1].get("graph") or {})
        )

        async def _save_pruned_checkpoint(
            graph_to_save: dict[str, Any],
            *,
            gate_ms: float,
            thinking_move: str = "weighing",
            entry_mode: str = "reflection",
            topology: str = "free_reflection",
            topology_source: str = "structural_heuristic",
            sibling_order: str = "semantic_kind",
            effort: str = "off",
            tok_per_sec: float = 0.0,
        ) -> dict[str, Any] | None:
            if not body.auto_checkpoint or len(graph_to_save["nodes"]) == 0:
                return None
            if ancestor_chain and not body.refresh_profile:
                profile_snap = str(ancestor_chain[0].get("profile_snapshot") or "").strip()
            else:
                profile_snap = await asyncio.to_thread(compile_personal_profile_block, db)
            try:
                return create_checkpoint(
                    db,
                    diary_id=body.diary_id,
                    parent_ckpt_id=effective_parent_ckpt_id,
                    diary_body_snapshot=body.body,
                    graph=graph_to_save,
                    metrics={
                        "gate_ms": round(gate_ms, 1),
                        "effort": effort,
                        "thinking_move": thinking_move,
                        "entry_mode": entry_mode,
                        "topology": topology,
                        "topology_source": topology_source,
                        "sibling_order": sibling_order,
                        "tok_per_sec": round(tok_per_sec, 1),
                        "cache_hit": bool(ancestor_chain),
                    },
                    profile_snapshot=profile_snap or None,
                )
            except (ThinkingCheckpointError, ThinkingCheckpointNotFound):
                return None

        # 快路径 0：正文已清空且画布仍有 body 节点 → 确定性 0 模型开销清除全部正文节点并保护非正文节点
        if not sanitized_body.strip() and has_initial_nodes:
            clear_remove_ids = reconcile_deletion_lexical(
                initial_graph,
                raw_text="",
                deleted_text=effective_prev_body,
            )
            working_empty = normalize_graph_state(initial_graph)
            clear_ops: list[dict[str, Any]] = []
            for rid in clear_remove_ids:
                target_node = next(
                    (n for n in working_empty["nodes"] if str(n.get("id") or "") == rid),
                    None,
                )
                if target_node is None or is_non_body_origin_node(target_node):
                    continue
                op = {"op": "remove_node", "id": rid}
                working_empty = apply_graph_op(working_empty, op)
                clear_ops.append(op)
            empty_gate = GateDecision(
                should_update=bool(clear_ops),
                thinking_move="weighing",
                complexity=1,
                label_mass=1.0,
                need_rag=False,
                profile=select_reasoning_profile(1, 1.0),
                gate_ms=0.0,
                fallback=False,
                entry_mode="reflection",
            )
            yield _format_sse("gate", empty_gate.to_event_dict(seq=body.seq))
            for op in clear_ops:
                yield _format_sse("graph_op", {"seq": body.seq, "op": op, "tok_per_sec": 0.0})
            saved_empty_ckpt: dict[str, Any] | None = None
            if (clear_ops or local_graph_changed) and len(working_empty["nodes"]) > 0:
                saved_empty_ckpt = await _save_pruned_checkpoint(working_empty, gate_ms=0.0)
                if saved_empty_ckpt is not None:
                    yield _format_sse("checkpoint", {"seq": body.seq, "checkpoint": saved_empty_ckpt})
            yield _format_sse(
                "done",
                {
                    "seq": body.seq,
                    "skipped": False,
                    "ops_count": len(clear_ops),
                    "ckpt_id": saved_empty_ckpt["ckpt_id"] if saved_empty_ckpt else None,
                    "tok_per_sec": 0.0,
                },
            )
            return

        # 快路径 A：纯删减且前端已剪净（剩余 body 卡片全部有有效原文证据）→ 0 模型推理，仅落轻量 Checkpoint 防刷新复活
        if (
            (pure_deletion or (body.pruned_locally and not deletion.added_text.strip()))
            and not reconcile_candidates
            and not answered_ghost_map
        ):
            fast_gate = GateDecision(
                should_update=False,
                thinking_move="weighing",
                complexity=1,
                label_mass=1.0,
                need_rag=False,
                profile=select_reasoning_profile(1, 1.0),
                gate_ms=0.0,
                fallback=False,
                entry_mode="reflection",
            )
            yield _format_sse("gate", fast_gate.to_event_dict(seq=body.seq))
            saved_fast_ckpt: dict[str, Any] | None = None
            if local_graph_changed and len(initial_graph["nodes"]) > 0:
                saved_fast_ckpt = await _save_pruned_checkpoint(initial_graph, gate_ms=0.0)
                if saved_fast_ckpt is not None:
                    yield _format_sse("checkpoint", {"seq": body.seq, "checkpoint": saved_fast_ckpt})
            yield _format_sse(
                "done",
                {
                    "seq": body.seq,
                    "skipped": False,
                    "ops_count": 0,
                    "ckpt_id": saved_fast_ckpt["ckpt_id"] if saved_fast_ckpt else body.parent_ckpt_id,
                    "tok_per_sec": 0.0,
                },
            )
            return

        # 快路径 B：纯删减且存在无 quote 归纳卡 / 失配卡 → 优先走 :30001 0.6B /v1/decisions 零输出逐卡判别（<30ms），
        # 未启用 :30001（纯云端/代理模式）时直接回退确定性词法预删，不依赖主模型自觉发 remove_node
        gate_enabled = bool(getattr(engine.gate_client, "enabled", True))
        reconcile_fn = getattr(engine.gate_client, "reconcile_deletion_candidates", None)
        if pure_deletion and reconcile_candidates and not answered_ghost_map:
            reconcile_res: ReconcileDecisionResult | None = None
            if callable(reconcile_fn):
                reconcile_res = await reconcile_fn(
                    body=sanitized_body,
                    deleted_text=deletion.deleted_text,
                    candidates=reconcile_candidates,
                )
            if reconcile_res is None and not gate_enabled:
                lexical_remove_ids = reconcile_deletion_lexical(
                    initial_graph,
                    raw_text=sanitized_body,
                    deleted_text=deletion.deleted_text,
                    candidates=reconcile_candidates,
                )
                reconcile_res = ReconcileDecisionResult(
                    remove_node_ids=lexical_remove_ids,
                    reconcile_ms=0.0,
                    checked_count=len(reconcile_candidates),
                    source="mock_lexical",
                )
            if reconcile_res is not None:
                working_fast = normalize_graph_state(initial_graph)
                valid_remove_ops: list[dict[str, Any]] = []
                for rid in reconcile_res.remove_node_ids:
                    target_node = next(
                        (n for n in working_fast["nodes"] if str(n.get("id") or "") == rid),
                        None,
                    )
                    if target_node is None or is_non_body_origin_node(target_node):
                        continue
                    op = {"op": "remove_node", "id": rid}
                    working_fast = apply_graph_op(working_fast, op)
                    valid_remove_ops.append(op)
                fast_gate = GateDecision(
                    should_update=bool(valid_remove_ops),
                    thinking_move="weighing",
                    complexity=1,
                    label_mass=0.95,
                    need_rag=False,
                    profile=select_reasoning_profile(1, 0.95),
                    gate_ms=reconcile_res.reconcile_ms,
                    fallback=False,
                    entry_mode="reflection",
                )
                yield _format_sse("gate", fast_gate.to_event_dict(seq=body.seq))
                for op in valid_remove_ops:
                    yield _format_sse(
                        "graph_op",
                        {"seq": body.seq, "op": op, "tok_per_sec": 0.0},
                    )
                saved_reconcile_ckpt: dict[str, Any] | None = None
                if (valid_remove_ops or local_graph_changed) and len(working_fast["nodes"]) > 0:
                    saved_reconcile_ckpt = await _save_pruned_checkpoint(
                        working_fast,
                        gate_ms=reconcile_res.reconcile_ms,
                    )
                    if saved_reconcile_ckpt is not None:
                        yield _format_sse(
                            "checkpoint",
                            {"seq": body.seq, "checkpoint": saved_reconcile_ckpt},
                        )
                yield _format_sse(
                    "done",
                    {
                        "seq": body.seq,
                        "skipped": False,
                        "ops_count": len(valid_remove_ops),
                        "ckpt_id": saved_reconcile_ckpt["ckpt_id"]
                        if saved_reconcile_ckpt
                        else body.parent_ckpt_id,
                        "tok_per_sec": 0.0,
                    },
                )
                return

        # 路径 C / D（删改并存、0.6B 逐卡判别降级回退、或常规增量）：并发执行门控（及可选的 0.6B 预清理）
        pre_reconcile_result: ReconcileDecisionResult | None = None
        if force_deletion_reconcile and not pure_deletion and reconcile_candidates and callable(reconcile_fn):
            gate, pre_reconcile_result = await asyncio.gather(
                engine.gate_client.evaluate_turn(
                    body=sanitized_body,
                    prev_body=sanitized_prev_body,
                    graph_summary=graph_summary,
                ),
                reconcile_fn(
                    body=sanitized_body,
                    deleted_text=deletion.deleted_text,
                    candidates=reconcile_candidates,
                ),
            )
        else:
            gate = await engine.gate_client.evaluate_turn(
                body=sanitized_body,
                prev_body=sanitized_prev_body,
                graph_summary=graph_summary,
            )
        if (
            pre_reconcile_result is None
            and force_deletion_reconcile
            and not pure_deletion
            and reconcile_candidates
            and not gate_enabled
        ):
            lexical_ids = reconcile_deletion_lexical(
                initial_graph,
                raw_text=sanitized_body,
                deleted_text=deletion.deleted_text,
                candidates=reconcile_candidates,
            )
            if lexical_ids:
                pre_reconcile_result = ReconcileDecisionResult(
                    remove_node_ids=lexical_ids,
                    reconcile_ms=0.0,
                    checked_count=len(reconcile_candidates),
                    source="mock_lexical",
                )
        trailing_incomplete = is_incomplete_trailing_clause(sanitized_prev_body, sanitized_body)
        if force_deletion_reconcile and not gate.should_update:
            gate = GateDecision(
                should_update=True,
                thinking_move=gate.thinking_move,
                complexity=gate.complexity,
                label_mass=gate.label_mass,
                need_rag=False if pure_deletion else gate.need_rag,
                profile=gate.profile,
                gate_ms=gate.gate_ms,
                fallback=gate.fallback,
                entry_mode=gate.entry_mode,
                topology=gate.resolved_topology,
                topology_source=gate.topology_source,
            )
        elif not force_deletion_reconcile and (trailing_incomplete or is_unanswered_skeleton_delta):
            # 确定性未完半句/空引导骨架守卫：防止半句残片或仅插入待答冒号行时抢跑调模型出卡
            gate = GateDecision(
                should_update=False,
                thinking_move=gate.thinking_move,
                complexity=gate.complexity,
                label_mass=gate.label_mass,
                need_rag=False,
                profile=gate.profile,
                gate_ms=gate.gate_ms,
                fallback=gate.fallback,
                entry_mode=gate.entry_mode,
                topology=gate.resolved_topology,
                topology_source=gate.topology_source,
            )
        elif answered_ghost_map and not gate.should_update:
            # 用户已完成待思考盲点的实质回答（即使总增量较短），放行进入转正与子卡生长流
            gate = GateDecision(
                should_update=True,
                thinking_move=gate.thinking_move,
                complexity=gate.complexity,
                label_mass=gate.label_mass,
                need_rag=gate.need_rag,
                profile=gate.profile,
                gate_ms=gate.gate_ms,
                fallback=gate.fallback,
                entry_mode=gate.entry_mode,
                topology=gate.resolved_topology,
                topology_source=gate.topology_source,
            )
        if body.topology_override is not None:
            gate = GateDecision(
                should_update=gate.should_update,
                thinking_move=gate.thinking_move,
                complexity=gate.complexity,
                label_mass=gate.label_mass,
                need_rag=gate.need_rag,
                profile=gate.profile,
                gate_ms=gate.gate_ms,
                fallback=gate.fallback,
                entry_mode=topology_to_entry_mode(body.topology_override),
                topology=body.topology_override,
                topology_source="manual_override",
            )
        yield _format_sse("gate", gate.to_event_dict(seq=body.seq))
        if not gate.should_update:
            working_skip = normalize_graph_state(initial_graph)
            local_ghost_ops: list[dict[str, Any]] = []
            if answered_ghost_map:
                for pre_op in build_answered_ghost_pre_ops(body.body, working_skip, answered_ghost_map):
                    working_skip = apply_graph_op(working_skip, pre_op)
                    local_ghost_ops.append(pre_op)
                for fb_op in build_answered_ghost_fallback_child_ops(working_skip, answered_ghost_map):
                    working_skip = apply_graph_op(working_skip, fb_op)
                    local_ghost_ops.append(fb_op)
                for rev_op in build_missing_conclusion_review_ops(working_skip):
                    working_skip = apply_graph_op(working_skip, rev_op)
                    local_ghost_ops.append(rev_op)
                for g_op in local_ghost_ops:
                    yield _format_sse("graph_op", {"seq": body.seq, "op": g_op, "tok_per_sec": 0.0})
            saved_skip_ckpt: dict[str, Any] | None = None
            if (local_graph_changed or (local_ghost_ops and not trailing_incomplete)) and len(working_skip["nodes"]) > 0:
                saved_skip_ckpt = await _save_pruned_checkpoint(
                    working_skip,
                    gate_ms=gate.gate_ms,
                    thinking_move=gate.thinking_move,
                    entry_mode=gate.entry_mode,
                    topology=gate.resolved_topology,
                    topology_source=gate.topology_source,
                    sibling_order=gate.sibling_order,
                    effort=gate.profile.effort,
                )
                if saved_skip_ckpt is not None:
                    yield _format_sse("checkpoint", {"seq": body.seq, "checkpoint": saved_skip_ckpt})
            auto_skip_board_title: str | None = None
            if not pure_deletion and len(working_skip["nodes"]) > 0:
                auto_skip_board_title = _maybe_auto_title_board(
                    db,
                    body.diary_id,
                    active_topic=None,
                    graph=working_skip,
                )
            yield _format_sse(
                "done",
                {
                    "seq": body.seq,
                    "skipped": not (local_graph_changed or bool(local_ghost_ops)),
                    "ops_count": len(local_ghost_ops),
                    **({"ckpt_id": saved_skip_ckpt["ckpt_id"]} if saved_skip_ckpt else {}),
                    **({"board_title": auto_skip_board_title} if auto_skip_board_title else {}),
                },
            )
            return

        # 旁路历史 RAG 与主思考轨严格并发解耦：绝不写入主模型 Prompt，且异常绝不中断主轨
        sidecar_queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        sidecar_task: asyncio.Task[None] | None = None
        fallback_node_id: str | None = (
            next(
                (
                    str(n["id"])
                    for n in reversed(initial_graph["nodes"])
                    if n.get("id") and n.get("kind") == "issue" and n.get("parent_id") is None
                ),
                None,
            )
            or next(
                (
                    str(n["id"])
                    for n in initial_graph["nodes"]
                    if n.get("id") and n.get("kind") != "ghost_question"
                ),
                None,
            )
            or (
                str(initial_graph["nodes"][0]["id"])
                if initial_graph["nodes"] and initial_graph["nodes"][0].get("id")
                else None
            )
        )
        turn_issue_node_id: str | None = None
        turn_solid_node_id: str | None = None

        async def run_sidecar() -> None:
            try:
                retriever = engine.rag_retriever_factory(db)
                candidates = await asyncio.to_thread(
                    retriever.retrieve,
                    body.body,
                    exclude_diary_id=body.diary_id,
                    exclude_date=body.diary_date,
                    limit=5,
                )
                if not candidates:
                    return
                hints = await engine.gate_client.filter_sidecar_candidates(
                    query=body.body,
                    candidates=candidates,
                    target_node_id=None,
                )
                for hint in hints:
                    await sidecar_queue.put(hint.to_dict())
            except Exception:
                # 零干扰保证：旁路失败静默收敛，永不污染或中断主思考轨
                return
            finally:
                await sidecar_queue.put(None)

        if gate.need_rag:
            sidecar_task = asyncio.create_task(run_sidecar())

        # 锁定本篇会话的个人认知画像前缀：首轮汇编一次并随祖先链复用，确保 RadixAttention 100% 命中；
        # 仅当用户主动点击「刷新画像应用到当前日记」（refresh_profile=True）时切用最新画像。
        if ancestor_chain and not body.refresh_profile:
            session_profile_snapshot = str(ancestor_chain[0].get("profile_snapshot") or "").strip()
        else:
            session_profile_snapshot = await asyncio.to_thread(compile_personal_profile_block, db)

        # 检索 kb_mode='context' 的段落级背景知识库（仅附在当轮 [LIVE_TURN] 尾部，不污染历史检查点前缀）
        kb_context_blocks: list[dict[str, Any]] = []
        if not pure_deletion:
            kb_query = extract_active_sentence(body.body) or body.body[-320:]
            try:
                retriever_for_kb = engine.rag_retriever_factory(db)
                embedder_for_kb = getattr(retriever_for_kb, "_embedder", None)
                kb_context_blocks = await asyncio.to_thread(
                    retrieve_knowledge_context,
                    db,
                    kb_query,
                    limit=2,
                    embedder=embedder_for_kb,
                )
            except Exception:
                kb_context_blocks = []

        if session_profile_snapshot or kb_context_blocks:
            yield _format_sse(
                "context",
                {
                    "seq": body.seq,
                    "profile_active": bool(session_profile_snapshot),
                    "active_kb": [
                        {
                            "doc_id": item["doc_id"],
                            "title": item["title"],
                            "heading": item["heading"],
                            "snippet": item["snippet"],
                        }
                        for item in kb_context_blocks
                    ],
                },
            )

        working_graph = normalize_graph_state(initial_graph)
        coalescer = ClauseContinuationCoalescer(
            body.body,
            protected_node_ids=set(answered_ghost_map.keys()),
        )
        dropped_ghost_ids: set[str] = set()
        redirected_child_to_ghost: dict[str, str] = {}
        ops_count = 0
        latest_tps = 0.0
        sidecar_finished = sidecar_task is None
        upserted_quotes: list[str] = []
        upserted_parent_ids: set[str] = set()
        client_disconnected = False
        model_removed_any = False
        stream_active_topic: str | None = None

        # 形态 A（问答父子生长）流前收编：将已实质回答的虚线盲点原地转正为实线子议题，并自动重挂画布中已有的平级回答卡
        if answered_ghost_map:
            for pre_ghost_op in build_answered_ghost_pre_ops(body.body, working_graph, answered_ghost_map):
                working_graph = apply_graph_op(working_graph, pre_ghost_op)
                ops_count += 1
                if pre_ghost_op.get("op") == "upsert_node" and pre_ghost_op.get("id"):
                    pg_id = str(pre_ghost_op["id"])
                    if pre_ghost_op.get("parent_id"):
                        upserted_parent_ids.add(str(pre_ghost_op["parent_id"]))
                    pg_ev = pre_ghost_op.get("evidence")
                    if isinstance(pg_ev, dict) and isinstance(pg_ev.get("quote"), str) and pg_ev["quote"].strip():
                        upserted_quotes.append(pg_ev["quote"].strip())
                    if pre_ghost_op.get("kind") == "issue":
                        turn_issue_node_id = pg_id
                        upserted_parent_ids.add(pg_id)
                yield _format_sse(
                    "graph_op",
                    {
                        "seq": body.seq,
                        "op": pre_ghost_op,
                        "tok_per_sec": 0.0,
                    },
                )

        # 删改并存（删 A 写 B）时，先毫秒级推 0.6B 判出的失效归纳卡 remove_node，再送入 :30000 增量生成新卡
        if pre_reconcile_result is not None and pre_reconcile_result.remove_node_ids:
            for rid in pre_reconcile_result.remove_node_ids:
                target_node = next(
                    (n for n in working_graph["nodes"] if str(n.get("id") or "") == rid),
                    None,
                )
                if target_node is None or is_non_body_origin_node(target_node):
                    continue
                pre_op = {"op": "remove_node", "id": rid}
                working_graph = apply_graph_op(working_graph, pre_op)
                ops_count += 1
                yield _format_sse(
                    "graph_op",
                    {
                        "seq": body.seq,
                        "op": pre_op,
                        "tok_per_sec": 0.0,
                    },
                )

        # 构造 RadixAttention 前缀对齐的主模型 Prompt（前缀含会话固定个人画像，尾部含当轮客观知识库背景）
        effective_chain = [] if body.refresh_profile else ancestor_chain
        messages = build_prefix_aligned_messages(
            effective_chain,
            current_body=sanitized_body,
            current_graph=working_graph,
            thinking_move=gate.thinking_move,
            entry_mode=gate.entry_mode,
            topology=gate.resolved_topology,
            deleted_text=deletion.deleted_text if force_deletion_reconcile else "",
            profile_snapshot=session_profile_snapshot,
            kb_context_blocks=kb_context_blocks,
            ambient_meta=ambient_meta or None,
        )

        from ..routing_dataset import retract_recent_noise_prune_cases, sanitize_generator_model

        raw_stream_model = getattr(engine.stream_client, "model", None)
        stream_generator_model = (
            sanitize_generator_model(raw_stream_model)
            if isinstance(raw_stream_model, str) and raw_stream_model.strip()
            else ("mock" if isinstance(engine.stream_client, MockThinkingEngine) else None)
        )

        def resolve_rag_target_node_id() -> str | None:
            """优先将旁路参考挂在本轮新增/更新的主题或实线节点上，避免多主题时错挂到旧树根。"""
            alive_ids = {str(n["id"]) for n in working_graph["nodes"] if n.get("id")}
            for candidate in (turn_issue_node_id, turn_solid_node_id, fallback_node_id):
                if candidate and (not alive_ids or candidate in alive_ids):
                    return candidate
            for node in reversed(working_graph["nodes"]):
                if node.get("id") and node.get("kind") != "ghost_question":
                    return str(node["id"])
            if working_graph["nodes"] and working_graph["nodes"][0].get("id"):
                return str(working_graph["nodes"][0]["id"])
            return None

        try:
            async for raw_op, tok_per_sec in engine.stream_client.stream_graph_ops(
                messages=messages,
                profile=gate.profile,
                raw_text=body.body,
                current_graph=working_graph,
                allow_remove=force_deletion_reconcile,
            ):
                if await request.is_disconnected():
                    client_disconnected = True
                    break
                op = coalescer.process(raw_op, working_graph)
                if op is None:
                    continue
                op = route_stream_op_for_answered_ghosts(
                    op,
                    raw_text=body.body,
                    working_graph=working_graph,
                    answered_ghosts=answered_ghost_map,
                    dropped_ghost_ids=dropped_ghost_ids,
                    redirected_child_to_ghost=redirected_child_to_ghost,
                )
                if op is None:
                    continue
                if op.get("op") == "remove_node":
                    # 后端硬守卫（Spec v2 不变量 #1）：正文删减对账绝不误删非正文来源卡片，且跳过重复/不存在节点
                    target_id = str(op.get("id") or "")
                    target_node = next(
                        (n for n in working_graph["nodes"] if str(n.get("id") or "") == target_id),
                        None,
                    )
                    if target_node is None or is_non_body_origin_node(target_node):
                        continue
                    model_removed_any = True
                elif op.get("op") == "upsert_node":
                    # 保护用户手动创建/手改升级的 node_input 卡片，且严禁将已转正的实线卡片同 id 降级回 ghost_question
                    target_id = str(op.get("id") or "")
                    target_node = next(
                        (n for n in working_graph["nodes"] if str(n.get("id") or "") == target_id),
                        None,
                    )
                    if target_node is not None:
                        if op.get("kind") == "ghost_question" and target_node.get("kind") != "ghost_question":
                            continue
                        if target_node.get("origin") == "node_input":
                            if (
                                target_node.get("kind") == "conclusion"
                                and not target_node.get("ai_review")
                                and op.get("ai_review")
                            ):
                                op = {
                                    "op": "upsert_node",
                                    "id": target_id,
                                    "kind": "conclusion",
                                    "label": target_node["label"],
                                    "parent_id": target_node.get("parent_id"),
                                    "ai_review": op["ai_review"],
                                }
                            else:
                                continue
                ops_count += 1
                latest_tps = tok_per_sec
                if stream_active_topic is None:
                    raw_topic = getattr(engine.stream_client, "last_active_topic", None)
                    if isinstance(raw_topic, str) and raw_topic.strip():
                        stream_active_topic = raw_topic.strip()
                working_graph = apply_graph_op(working_graph, op)
                if op.get("op") == "upsert_node" and op.get("id"):
                    op_id = str(op["id"])
                    op_kind = op.get("kind")
                    if op.get("parent_id"):
                        upserted_parent_ids.add(str(op["parent_id"]))
                    ev_obj = op.get("evidence")
                    if isinstance(ev_obj, dict) and isinstance(ev_obj.get("quote"), str) and ev_obj["quote"].strip():
                        upserted_quotes.append(ev_obj["quote"].strip())
                    if op_kind == "issue":
                        turn_issue_node_id = op_id
                        upserted_parent_ids.add(op_id)
                    elif op_kind != "ghost_question" and turn_solid_node_id is None:
                        turn_solid_node_id = op_id
                    if fallback_node_id is None:
                        fallback_node_id = op_id
                yield _format_sse(
                    "graph_op",
                    {
                        "seq": body.seq,
                        "op": op,
                        "tok_per_sec": round(tok_per_sec, 1),
                    },
                )
                # 顺手排空已就绪的旁路 RAG 帧（非阻塞）
                while not sidecar_finished and not sidecar_queue.empty():
                    hint_item = sidecar_queue.get_nowait()
                    if hint_item is None:
                        sidecar_finished = True
                    else:
                        if not hint_item.get("target_node_id"):
                            hint_item["target_node_id"] = resolve_rag_target_node_id()
                        yield _format_sse("rag_hint", {"seq": body.seq, "hint": hint_item})
        except asyncio.CancelledError:
            if sidecar_task is not None and not sidecar_task.done():
                sidecar_task.cancel()
            raise
        except Exception as exc:
            yield _format_sse(
                "error",
                {"seq": body.seq, "message": f"思考图谱生成暂不可用：{exc}"},
            )
            if sidecar_task is not None and not sidecar_task.done():
                sidecar_task.cancel()
            yield _format_sse("done", {"seq": body.seq, "skipped": False, "ops_count": ops_count})
            return

        if client_disconnected:
            if sidecar_task is not None and not sidecar_task.done():
                sidecar_task.cancel()
            return

        # 行动拆解欠拆 / 输出长度截断一次性自愈重试（仅首轮空画布且未断开时触发）
        stream_finish_reason = getattr(engine.stream_client, "last_finish_reason", None)
        should_retry_action_split = (
            not has_initial_nodes
            and not force_deletion_reconcile
            and not isinstance(engine.stream_client, MockThinkingEngine)
            and (
                (
                    gate.resolved_topology == "action_breakdown"
                    and is_action_breakdown_under_split(sanitized_body, working_graph)
                )
                or (
                    stream_finish_reason == "length"
                    and len([n for n in working_graph["nodes"] if n.get("kind") != "ghost_question"]) <= 1
                )
            )
        )
        if should_retry_action_split:
            retry_messages = list(messages)
            retry_messages[-1] = {
                "role": retry_messages[-1]["role"],
                "content": (
                    retry_messages[-1]["content"]
                    + "\n\n补充校验提示：上一轮仅产出 1 张节点或输出被截断。"
                    "请保留已有根节点 id，并完整拆出正文中每一个时间段/并行行动（上午、下午、晚上、明天等）为独立的 action 子节点（心情/状态作 fact）。"
                ),
            }
            retry_profile = (
                select_reasoning_profile(4, gate.label_mass)
                if stream_finish_reason == "length"
                else gate.profile
            )
            try:
                async for raw_op, tok_per_sec in engine.stream_client.stream_graph_ops(
                    messages=retry_messages,
                    profile=retry_profile,
                    raw_text=body.body,
                    current_graph=working_graph,
                    allow_remove=False,
                ):
                    if await request.is_disconnected():
                        client_disconnected = True
                        break
                    op = coalescer.process(raw_op, working_graph)
                    if op is None:
                        continue
                    op = route_stream_op_for_answered_ghosts(
                        op,
                        raw_text=body.body,
                        working_graph=working_graph,
                        answered_ghosts=answered_ghost_map,
                        dropped_ghost_ids=dropped_ghost_ids,
                        redirected_child_to_ghost=redirected_child_to_ghost,
                    )
                    if op is None or op.get("op") == "remove_node":
                        continue
                    if op.get("op") == "upsert_node":
                        target_id = str(op.get("id") or "")
                        target_node = next(
                            (n for n in working_graph["nodes"] if str(n.get("id") or "") == target_id),
                            None,
                        )
                        if target_node is not None and op.get("kind") == "ghost_question" and target_node.get("kind") != "ghost_question":
                            continue
                    ops_count += 1
                    latest_tps = tok_per_sec
                    working_graph = apply_graph_op(working_graph, op)
                    if op.get("op") == "upsert_node" and op.get("id"):
                        op_id = str(op["id"])
                        if op.get("parent_id"):
                            upserted_parent_ids.add(str(op["parent_id"]))
                        ev_obj = op.get("evidence")
                        if isinstance(ev_obj, dict) and isinstance(ev_obj.get("quote"), str) and ev_obj["quote"].strip():
                            upserted_quotes.append(ev_obj["quote"].strip())
                        if op.get("kind") == "issue":
                            turn_issue_node_id = op_id
                            upserted_parent_ids.add(op_id)
                        elif op.get("kind") != "ghost_question" and turn_solid_node_id is None:
                            turn_solid_node_id = op_id
                    yield _format_sse(
                        "graph_op",
                        {
                            "seq": body.seq,
                            "op": op,
                            "tok_per_sec": round(tok_per_sec, 1),
                        },
                    )
            except asyncio.CancelledError:
                if sidecar_task is not None and not sidecar_task.done():
                    sidecar_task.cancel()
                raise
            except Exception:
                pass
            if client_disconnected:
                if sidecar_task is not None and not sidecar_task.done():
                    sidecar_task.cancel()
                return

        # 流末保底：若 :30001 网关超时/返回 None 且主模型在大幅删改轮次未发出任何 remove_node，
        # 使用确定性词法支撑度兜底清理失效 body 卡片与悬空盲点
        if (
            force_deletion_reconcile
            and pre_reconcile_result is None
            and not model_removed_any
            and reconcile_candidates
            and not answered_ghost_map
        ):
            fallback_remove_ids = reconcile_deletion_lexical(
                working_graph,
                raw_text=sanitized_body,
                deleted_text=deletion.deleted_text,
                candidates=[
                    n
                    for n in working_graph["nodes"]
                    if any(str(c.get("id") or "") == str(n.get("id") or "") for c in reconcile_candidates)
                ],
            )
            for rid in fallback_remove_ids:
                target_node = next(
                    (n for n in working_graph["nodes"] if str(n.get("id") or "") == rid),
                    None,
                )
                if target_node is None or is_non_body_origin_node(target_node):
                    continue
                fb_rm_op = {"op": "remove_node", "id": rid}
                working_graph = apply_graph_op(working_graph, fb_rm_op)
                ops_count += 1
                yield _format_sse(
                    "graph_op",
                    {
                        "seq": body.seq,
                        "op": fb_rm_op,
                        "tok_per_sec": round(latest_tps, 1),
                    },
                )

        # 流末保底：若某张已转正子议题下尚未长出任何实线回答子卡（如模型漏提），确定性补齐回答子卡
        if answered_ghost_map:
            for fb_op in build_answered_ghost_fallback_child_ops(working_graph, answered_ghost_map):
                working_graph = apply_graph_op(working_graph, fb_op)
                ops_count += 1
                if fb_op.get("op") == "upsert_node" and fb_op.get("id"):
                    if fb_op.get("parent_id"):
                        upserted_parent_ids.add(str(fb_op["parent_id"]))
                    fb_ev = fb_op.get("evidence")
                    if isinstance(fb_ev, dict) and isinstance(fb_ev.get("quote"), str) and fb_ev["quote"].strip():
                        upserted_quotes.append(fb_ev["quote"].strip())
                yield _format_sse(
                    "graph_op",
                    {
                        "seq": body.seq,
                        "op": fb_op,
                        "tok_per_sec": round(latest_tps, 1),
                    },
                )

        # 流末保底：若画布中存在尚无 ai_review 的 conclusion 判断结论卡片，确定性补齐评价提示
        for rev_op in build_missing_conclusion_review_ops(working_graph):
            working_graph = apply_graph_op(working_graph, rev_op)
            ops_count += 1
            yield _format_sse(
                "graph_op",
                {
                    "seq": body.seq,
                    "op": rev_op,
                    "tok_per_sec": round(latest_tps, 1),
                },
            )

        # 仅在句末闭合或达到实质里程碑时自动落 Checkpoint，避免半句检查点切碎后续增量
        saved_ckpt: dict[str, Any] | None = None
        last_ckpt_snapshot = str(ancestor_chain[-1].get("diary_body_snapshot") or "") if ancestor_chain else ""
        checkpoint_eligible = should_auto_checkpoint(
            last_ckpt_snapshot,
            body.body,
            force_deletion_reconcile=force_deletion_reconcile,
            has_existing_checkpoints=bool(ancestor_chain),
        )
        answered_ghost_milestone = bool(answered_ghost_map) and not is_incomplete_trailing_clause(
            last_ckpt_snapshot, body.body
        )
        if (
            body.auto_checkpoint
            and len(working_graph["nodes"]) > 0
            and (
                ((checkpoint_eligible or answered_ghost_milestone) and ops_count > 0)
                or ((force_deletion_reconcile or body.pruned_locally) and local_graph_changed)
            )
        ):
            try:
                stream_cache_hit = getattr(engine.stream_client, "last_cache_hit", None)
                saved_ckpt = create_checkpoint(
                    db,
                    diary_id=body.diary_id,
                    parent_ckpt_id=effective_parent_ckpt_id,
                    diary_body_snapshot=body.body,
                    graph=working_graph,
                    metrics={
                        "gate_ms": round(gate.gate_ms, 1),
                        "effort": gate.profile.effort,
                        "thinking_move": gate.thinking_move,
                        "entry_mode": gate.entry_mode,
                        "topology": gate.resolved_topology,
                        "topology_source": gate.topology_source,
                        "sibling_order": gate.sibling_order,
                        "tok_per_sec": round(latest_tps, 1),
                        "cache_hit": bool(ancestor_chain) if stream_cache_hit is None else bool(stream_cache_hit),
                        **({"generator_model": stream_generator_model} if stream_generator_model else {}),
                    },
                    profile_snapshot=session_profile_snapshot or None,
                )
                yield _format_sse("checkpoint", {"seq": body.seq, "checkpoint": saved_ckpt})
            except (ThinkingCheckpointError, ThinkingCheckpointNotFound):
                pass

        # 短暂等待即将就绪的旁路 RAG（上限 0.35s），超时直接收尾绝不拖慢主轨
        if sidecar_task is not None and not sidecar_finished:
            try:
                while not sidecar_finished:
                    hint_item = await asyncio.wait_for(sidecar_queue.get(), timeout=0.35)
                    if hint_item is None:
                        sidecar_finished = True
                    else:
                        if not hint_item.get("target_node_id"):
                            hint_item["target_node_id"] = resolve_rag_target_node_id()
                        yield _format_sse("rag_hint", {"seq": body.seq, "hint": hint_item})
            except asyncio.TimeoutError:
                sidecar_task.cancel()

        # 删废卡 30s 自抵消：若本轮重生成了对同原句/同议题的新卡片，自动撤销刚暂存的删废卡草稿
        if ops_count > 0 and (upserted_quotes or upserted_parent_ids):
            try:
                for q_text in upserted_quotes[:6]:
                    retract_recent_noise_prune_cases(
                        db,
                        diary_id=body.diary_id,
                        trigger_action="regenerate",
                        quote=q_text,
                    )
                for pid in list(upserted_parent_ids)[:6]:
                    retract_recent_noise_prune_cases(
                        db,
                        diary_id=body.diary_id,
                        trigger_action="regenerate",
                        parent_node_id=pid,
                    )
            except Exception:
                pass

        if stream_active_topic is None:
            raw_topic = getattr(engine.stream_client, "last_active_topic", None)
            if isinstance(raw_topic, str) and raw_topic.strip():
                stream_active_topic = raw_topic.strip()

        # 未命名思考画板出图时，由模型输出或当前有效节点原子定名（DB WHERE 守卫保证仅更新默认标题，绝不覆盖手改名；
        # 不再以 not has_initial_nodes 限制，避免首轮流被抢占/中断或已有手动卡后永久失去自动命名机会）
        auto_board_title: str | None = None
        if not pure_deletion and len(working_graph["nodes"]) > 0:
            auto_board_title = _maybe_auto_title_board(
                db,
                body.diary_id,
                active_topic=stream_active_topic,
                graph=working_graph,
            )

        yield _format_sse(
            "done",
            {
                "seq": body.seq,
                "skipped": False,
                "ops_count": ops_count,
                "ckpt_id": saved_ckpt["ckpt_id"] if saved_ckpt else body.parent_ckpt_id,
                "tok_per_sec": round(latest_tps, 1),
                **({"generator_model": stream_generator_model} if stream_generator_model else {}),
                **({"board_title": auto_board_title} if auto_board_title else {}),
            },
        )

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/api/thinking/checkpoints", response_model=CheckpointsResponse)
def get_thinking_checkpoints(
    request: Request,
    diary_id: str = Query(..., min_length=1, max_length=128),
    _: str = Depends(require_session),
) -> dict[str, Any]:
    items = list_checkpoints(request.app.state.db, diary_id)
    active_items = [item for item in items if item["status"] == "active"]
    active_id = active_items[-1]["ckpt_id"] if active_items else None
    return {
        "diary_id": diary_id,
        "active_ckpt_id": active_id,
        "checkpoints": items,
    }


@router.post("/api/thinking/checkpoints", response_model=CheckpointItem)
def create_thinking_checkpoint(
    body: CreateCheckpointRequest,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    try:
        db = request.app.state.db
        profile_snapshot = None if body.parent_ckpt_id else (compile_personal_profile_block(db) or None)
        return create_checkpoint(
            db,
            diary_id=body.diary_id,
            parent_ckpt_id=body.parent_ckpt_id,
            diary_body_snapshot=body.diary_body_snapshot,
            graph=body.graph.to_wire_dict(),
            branch_name=body.branch_name,
            metrics=body.metrics,
            profile_snapshot=profile_snapshot,
            trigger_kind=body.trigger_kind,
            focus_node_id=body.focus_node_id,
        )
    except ThinkingCheckpointNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ThinkingCheckpointError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/api/thinking/rollback", response_model=RollbackResponse)
def rollback_thinking_checkpoint(
    body: RollbackRequest,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    try:
        result = rollback_to_checkpoint(
            request.app.state.db,
            diary_id=body.diary_id,
            target_ckpt_id=body.target_ckpt_id,
            archive_note=body.archive_note,
        )
        # 伴随采样：若填写了 archive_note 且归档/活跃分支在同议题下含不同已确认个人方案，暂存待审草案（零阻塞）
        if body.archive_note and result.get("archived_ckpt_ids"):
            try:
                from ..routing_dataset import capture_rollback_option_weighing

                capture_rollback_option_weighing(
                    request.app.state.db,
                    diary_id=body.diary_id,
                    active_checkpoint=result["active_checkpoint"],
                    archived_ckpt_ids=result["archived_ckpt_ids"],
                    checkpoints=result["checkpoints"],
                    archive_note=body.archive_note,
                )
            except Exception:
                pass
        return result
    except ThinkingCheckpointNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ThinkingCheckpointError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/api/thinking/pin-reference", response_model=PinReferenceResponse)
def pin_thinking_reference(
    body: PinReferenceRequest,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    try:
        ref_payload = body.reference.model_dump(exclude_none=True)
        updated = pin_reference_to_checkpoint(
            request.app.state.db,
            ckpt_id=body.ckpt_id,
            reference=ref_payload,
        )
        # 伴随采样：引入旁路参考时自动暂存 sidecar_rag (rel+tag) 与 thinking_gate (need_rag) 待审样本
        try:
            from ..routing_dataset import capture_sidecar_pin_from_checkpoint

            capture_sidecar_pin_from_checkpoint(
                request.app.state.db,
                checkpoint=updated,
                reference=ref_payload,
                node_id=body.node_id,
                predicted_relation=body.predicted_relation,
                gate_prediction=body.gate_prediction,
            )
        except Exception:
            pass
        return {"checkpoint": updated}
    except ThinkingCheckpointNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ThinkingCheckpointError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/api/thinking/profile", response_model=PersonalProfileResponse)
def get_thinking_profile(
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    return get_personal_profile(request.app.state.db)


@router.put("/api/thinking/profile", response_model=PersonalProfileResponse)
def update_thinking_profile(
    body: UpdatePersonalProfileRequest,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    return save_personal_profile(
        request.app.state.db,
        enabled=body.enabled,
        role_context=body.role_context,
        glossary=[item.model_dump() for item in body.glossary],
        splitting_prefs=body.splitting_prefs,
        auto_merge_memories=body.auto_merge_memories,
    )


@router.get("/api/thinking/knowledge", response_model=KnowledgeListResponse)
def get_thinking_knowledge(
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    docs = list_knowledge_documents(request.app.state.db)
    counts = {"context": 0, "sidecar": 0, "off": 0}
    for doc in docs:
        mode = doc["kb_mode"]
        if mode in counts:
            counts[mode] += 1
    return {"documents": docs, "counts": counts}


@router.put("/api/thinking/knowledge/{doc_id}", response_model=KnowledgeDocumentItem)
def update_thinking_knowledge_mode(
    doc_id: str,
    body: UpdateKnowledgeModeRequest,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    try:
        return set_knowledge_document_mode(request.app.state.db, doc_id, body.kb_mode)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/api/thinking/knowledge/quick-add", response_model=QuickAddKnowledgeResponse)
def quick_add_thinking_knowledge(
    body: QuickAddKnowledgeRequest,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """快捷录入一条文本知识卡片：复用资料收件箱不可变存储与去重，并立即应用知识库模式。"""
    db = request.app.state.db
    doc_payload = [
        {
            "title": body.title.strip(),
            "content": body.content.strip(),
            "source_kind": "paste",
            "source_path": None,
            "source_modified_at": None,
        }
    ]
    try:
        preview = preview_documents(db, doc_payload)
        first = preview["items"][0] if preview["items"] else {}
        if first.get("status") == "invalid":
            raise HTTPException(422, str(first.get("error") or "知识内容不合法"))
        if first.get("status") == "duplicate":
            # 重复内容仍查找已存在的文档并更新其 kb_mode，方便用户将既有资料切为知识库
            from ..inbox import document_hash

            digest = document_hash(doc_payload[0]["content"])
            with db._lock:
                existing = db._conn.execute(
                    """
                    SELECT doc.id FROM inbox_documents doc
                    JOIN import_batches b ON b.id = doc.batch_id
                    WHERE doc.content_hash = ? AND b.undone_at IS NULL
                    LIMIT 1
                    """,
                    (digest,),
                ).fetchone()
            updated_doc = (
                set_knowledge_document_mode(db, str(existing["id"]), body.kb_mode)
                if existing is not None
                else None
            )
            return {"ok": True, "added": 0, "skipped": 1, "document": updated_doc}
        result = apply_documents(db, doc_payload, preview["content_hash"], [0])
        batch_id = result.get("batch_id")
        created_doc: dict[str, Any] | None = None
        if batch_id:
            with db._lock:
                row = db._conn.execute(
                    "SELECT id FROM inbox_documents WHERE batch_id = ? LIMIT 1",
                    (batch_id,),
                ).fetchone()
            if row is not None:
                created_doc = set_knowledge_document_mode(db, str(row["id"]), body.kb_mode)
        return {
            "ok": True,
            "added": int(result.get("added", 0)),
            "skipped": int(result.get("skipped", 0)),
            "document": created_doc,
        }
    except (PreviewChanged, SchemaError) as exc:
        raise HTTPException(422, str(exc)) from exc


# ———————————————————— 节点级自由发散、文献源挂载与笔记汇编 API ————————————————————


class ThinkingCapabilitiesResponse(BaseModel):
    deep_api_configured: bool
    deep_model: str | None = None
    embedding_available: bool
    embedding_model_id: str
    mock_mode: bool
    runtime_mode: Literal["local_sglang", "hybrid", "cloud_api", "mock"] = "local_sglang"
    gate_mode: Literal["sglang_decisions", "heuristic_only", "mock"] = "sglang_decisions"
    primary_is_local: bool = True
    recommended_debounce_ms: int = 420


class ReferenceOutlineItem(BaseModel):
    level: int
    heading: str
    char_start: int


class ReferenceChunkItem(BaseModel):
    chunk_id: str
    chunk_index: int
    heading: str
    char_start: int
    char_end: int
    chunk_text: str


class NodeReferenceItem(BaseModel):
    bind_id: str
    diary_id: str
    node_id: str
    doc_id: str
    role: Literal["source_node", "attached_ref"]
    anchor_quote: str | None = None
    anchor_start: int | None = None
    anchor_end: int | None = None
    created_at: str
    title: str
    chars: int
    summary_text: str
    outline: list[ReferenceOutlineItem] = Field(default_factory=list)
    chunk_count: int


class NodeReferencesListResponse(BaseModel):
    diary_id: str
    references: list[NodeReferenceItem]


class ReferenceDetailResponse(BaseModel):
    doc_id: str
    title: str
    content: str
    source_kind: str
    source_path: str | None = None
    created_at: str
    chars: int
    summary_text: str
    outline: list[ReferenceOutlineItem] = Field(default_factory=list)
    chunks: list[ReferenceChunkItem] = Field(default_factory=list)


class AttachReferenceRequest(BaseModel):
    diary_id: str = Field(min_length=1, max_length=128)
    node_id: str | None = Field(default=None, max_length=64)
    parent_node_id: str | None = Field(default=None, max_length=64)
    doc_id: str | None = Field(default=None, max_length=128)
    title: str | None = Field(default=None, max_length=300)
    content: str | None = Field(default=None, max_length=1_000_000)
    source_kind: Literal["file", "paste"] = "paste"
    source_path: str | None = Field(default=None, max_length=2048)
    role: Literal["source_node", "attached_ref"] = "source_node"
    create_source_node: bool = True
    anchor_quote: str | None = Field(default=None, max_length=600)
    anchor_start: int | None = Field(default=None, ge=0)
    anchor_end: int | None = Field(default=None, gt=0)
    parent_ckpt_id: str | None = Field(default=None, max_length=64)
    diary_body_snapshot: str = Field(default="", max_length=200_000)
    current_graph: GraphStateModel | None = None
    auto_checkpoint: bool = False


class AttachReferenceResponse(BaseModel):
    reference: NodeReferenceItem
    ops: list[dict[str, Any]] = Field(default_factory=list)
    checkpoint: CheckpointItem | None = None


class DivergeNodeRequest(BaseModel):
    diary_id: str = Field(min_length=1, max_length=128)
    target_node_id: str = Field(min_length=1, max_length=64)
    parent_ckpt_id: str | None = Field(default=None, max_length=64)
    body: str = Field(default="", max_length=200_000)
    current_graph: GraphStateModel
    mode: Literal["free_prompt", "drill_down", "challenge", "actionize", "broad_explore"] = "drill_down"
    user_prompt: str = Field(default="", max_length=4000)
    engine_tier: Literal["local", "deep_api", "auto"] = "local"
    auto_commit: bool = False
    extra_doc_ids: list[str] = Field(default_factory=list, max_length=8)
    seq: int = Field(default=1, ge=1)


class AdoptNodesRequest(BaseModel):
    diary_id: str = Field(min_length=1, max_length=128)
    parent_ckpt_id: str | None = Field(default=None, max_length=64)
    focus_node_id: str | None = Field(default=None, max_length=64)
    diary_body_snapshot: str = Field(default="", max_length=200_000)
    graph: GraphStateModel
    adopt_node_ids: list[str] = Field(default_factory=list, max_length=32)
    dismiss_node_ids: list[str] = Field(default_factory=list, max_length=64)
    promote_personal: bool = False
    dismiss_sibling_candidates: bool = True


class AdoptNodesResponse(BaseModel):
    graph: dict[str, Any]
    adopted_ids: list[str]
    removed_ids: list[str]
    checkpoint: CheckpointItem | None = None


class SynthesizeGraphRequest(BaseModel):
    graph: GraphStateModel
    include_reference_footnotes: bool = True


class SynthesizeGraphResponse(BaseModel):
    markdown: str
    included_node_ids: list[str]
    excluded_reference_count: int
    excluded_candidate_count: int


def _ingest_or_find_doc_id(
    db: Any,
    *,
    title: str,
    content: str,
    source_kind: Literal["file", "paste"],
    source_path: str | None,
) -> str:
    clean_title = title.strip()[:300]
    clean_content = content.strip()
    if not clean_title or not clean_content:
        raise SchemaError("参考文献标题与正文不能为空")
    resolved_path = source_path.strip() if isinstance(source_path, str) and source_path.strip() else None
    if source_kind == "file" and not resolved_path:
        resolved_path = clean_title
    doc_payload = [
        {
            "title": clean_title,
            "content": clean_content,
            "source_kind": source_kind,
            "source_path": resolved_path if source_kind == "file" else None,
            "source_modified_at": None,
        }
    ]
    preview = preview_documents(db, doc_payload)
    first = preview["items"][0] if preview["items"] else {}
    if first.get("status") == "invalid":
        raise SchemaError(str(first.get("error") or "参考文献内容不合法"))
    if first.get("status") == "duplicate":
        digest = document_hash(clean_content)
        with db._lock:
            existing = db._conn.execute(
                """
                SELECT doc.id FROM inbox_documents doc
                JOIN import_batches b ON b.id = doc.batch_id
                WHERE doc.content_hash = ? AND b.undone_at IS NULL
                LIMIT 1
                """,
                (digest,),
            ).fetchone()
        if existing is not None:
            return str(existing["id"])
    result = apply_documents(db, doc_payload, preview["content_hash"], [0])
    batch_id = result.get("batch_id")
    if not batch_id:
        raise SchemaError("参考文献保存失败")
    with db._lock:
        row = db._conn.execute(
            "SELECT id FROM inbox_documents WHERE batch_id = ? LIMIT 1",
            (batch_id,),
        ).fetchone()
    if row is None:
        raise SchemaError("无法定位刚导入的参考文献")
    return str(row["id"])


@router.get("/api/thinking/capabilities", response_model=ThinkingCapabilitiesResponse)
def get_thinking_capabilities(
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    engine = _resolve_engine(request)
    deep_client = getattr(engine, "deep_stream_client", None)
    embedder = OptionalOnnxEmbedder()
    runtime = describe_engine_runtime(engine)
    deep_active = bool(runtime["deep_api_active"])
    return {
        "deep_api_configured": deep_active,
        "deep_model": getattr(deep_client, "model", None) if (deep_active and deep_client is not None) else None,
        "embedding_available": embedder.available,
        "embedding_model_id": embedder.model_id,
        "mock_mode": runtime["runtime_mode"] == "mock",
        "runtime_mode": runtime["runtime_mode"],
        "gate_mode": runtime["gate_mode"],
        "primary_is_local": runtime["primary_is_local"],
        "recommended_debounce_ms": runtime["recommended_debounce_ms"],
    }


@router.get("/api/thinking/references", response_model=NodeReferencesListResponse)
def get_thinking_references(
    request: Request,
    diary_id: str = Query(..., min_length=1, max_length=128),
    node_id: str | None = Query(default=None, max_length=64),
    _: str = Depends(require_session),
) -> dict[str, Any]:
    refs = list_node_references(
        request.app.state.db,
        diary_id,
        node_ids=[node_id] if node_id else None,
    )
    return {"diary_id": diary_id, "references": refs}


@router.get("/api/thinking/references/{doc_id}", response_model=ReferenceDetailResponse)
def get_thinking_reference_detail(
    doc_id: str,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    try:
        return get_reference_document_detail(request.app.state.db, doc_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/api/thinking/references/attach", response_model=AttachReferenceResponse)
def attach_thinking_reference(
    body: AttachReferenceRequest,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """为指定节点或空画布挂载参考文献，可选生成独立 ``source`` 文献源节点。"""
    db = request.app.state.db
    try:
        if body.doc_id and body.doc_id.strip():
            doc_id = body.doc_id.strip()
        elif body.title and body.content:
            doc_id = _ingest_or_find_doc_id(
                db,
                title=body.title,
                content=body.content,
                source_kind=body.source_kind,
                source_path=body.source_path,
            )
        else:
            raise HTTPException(422, "请提供已有 doc_id，或提供文献标题与正文内容")

        ops: list[dict[str, Any]] = []
        if body.create_source_node:
            parent_id = body.parent_node_id or body.node_id
            seed = f"{doc_id}:{parent_id or 'root'}:{body.anchor_start or ''}:{body.anchor_quote or ''}"
            source_node_id = f"src_{hashlib.sha1(seed.encode('utf-8')).hexdigest()[:8]}"
            bound = attach_reference_to_node(
                db,
                diary_id=body.diary_id,
                node_id=source_node_id,
                doc_id=doc_id,
                role="source_node",
                anchor_quote=body.anchor_quote,
                anchor_start=body.anchor_start,
                anchor_end=body.anchor_end,
            )
            label = (
                f"摘录：{bound['anchor_quote'][:22]}"
                if bound.get("anchor_quote")
                else bound["title"][:42]
            )
            node_op: dict[str, Any] = {
                "op": "upsert_node",
                "id": source_node_id,
                "kind": "source",
                "label": label,
                "parent_id": parent_id,
                "origin": "reference",
                "stage": "committed",
                "ref_doc_ids": [doc_id],
                "note": (bound.get("summary_text") or "")[:220],
            }
            if bound.get("anchor_quote") and bound.get("anchor_start") is not None and bound.get("anchor_end") is not None:
                node_op["evidence"] = {
                    "start": int(bound["anchor_start"]),
                    "end": int(bound["anchor_end"]),
                    "quote": str(bound["anchor_quote"]),
                    "source_type": "inbox_doc",
                    "source_id": doc_id,
                }
            ops.append(node_op)
            if parent_id:
                ops.append(
                    {
                        "op": "upsert_edge",
                        "id": f"e_{parent_id}_{source_node_id}",
                        "from": parent_id,
                        "to": source_node_id,
                        "relation": "参考文献",
                        "edge_kind": "tree",
                    }
                )
        else:
            target_node_id = (body.node_id or body.parent_node_id or "").strip()
            if not target_node_id:
                raise HTTPException(422, "挂载到现有节点时必须提供 node_id")
            bound = attach_reference_to_node(
                db,
                diary_id=body.diary_id,
                node_id=target_node_id,
                doc_id=doc_id,
                role=body.role,
                anchor_quote=body.anchor_quote,
                anchor_start=body.anchor_start,
                anchor_end=body.anchor_end,
            )

        saved_ckpt: dict[str, Any] | None = None
        if body.auto_checkpoint and body.current_graph is not None:
            working = normalize_graph_state(body.current_graph.to_wire_dict())
            for op in ops:
                working = apply_graph_op(working, op)
            if not body.create_source_node:
                for node in working["nodes"]:
                    if node.get("id") == bound["node_id"]:
                        existing_refs = list(node.get("ref_doc_ids") or [])
                        if doc_id not in existing_refs:
                            existing_refs.append(doc_id)
                        node["ref_doc_ids"] = existing_refs
                        break
            ancestor_chain = get_ancestor_chain(db, body.parent_ckpt_id, diary_id=body.diary_id)
            effective_parent = ancestor_chain[-1]["ckpt_id"] if ancestor_chain else None
            try:
                saved_ckpt = create_checkpoint(
                    db,
                    diary_id=body.diary_id,
                    parent_ckpt_id=effective_parent,
                    diary_body_snapshot=body.diary_body_snapshot,
                    graph=working,
                    trigger_kind="ref_attach",
                    focus_node_id=str(bound["node_id"]),
                )
            except (ThinkingCheckpointError, ThinkingCheckpointNotFound):
                saved_ckpt = None

        return {"reference": bound, "ops": ops, "checkpoint": saved_ckpt}
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (PreviewChanged, SchemaError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/api/thinking/diverge")
async def diverge_thinking_node(
    body: DivergeNodeRequest,
    request: Request,
    _: str = Depends(require_session),
) -> StreamingResponse:
    """节点级定向发散流（SSE）：基于局部祖先路径与继承文献池，按 Tier 1 本地 / Tier 2 外部 API 流式展开。"""
    db = request.app.state.db
    engine = _resolve_engine(request)
    initial_graph = normalize_graph_state(body.current_graph.to_wire_dict())
    ancestor_path = extract_node_ancestor_path(initial_graph, body.target_node_id)
    if not ancestor_path:
        raise HTTPException(404, f"目标节点 {body.target_node_id} 不存在于当前画布")
    target_node = ancestor_path[-1]

    async def event_stream() -> AsyncIterator[str]:
        path_node_ids = [str(n["id"]) for n in ancestor_path if n.get("id")]
        bound_refs = await asyncio.to_thread(
            list_node_references,
            db,
            body.diary_id,
            node_ids=path_node_ids,
        )
        inherited_doc_ids = collect_inherited_ref_doc_ids(ancestor_path, bound_refs)
        for extra_id in body.extra_doc_ids:
            clean = extra_id.strip()
            if clean and clean not in inherited_doc_ids:
                inherited_doc_ids.append(clean)

        # 构造语义检索查询：用户局部追问 + 当前目标节点标题与补充说明
        search_query = " ".join(
            part
            for part in (
                body.user_prompt.strip(),
                str(target_node.get("label") or "").strip(),
                str(target_node.get("note") or "").strip(),
            )
            if part
        ).strip()

        retriever_obj = engine.rag_retriever_factory(db)
        embedder_obj = getattr(retriever_obj, "_embedder", None)
        chunk_matches = (
            await asyncio.to_thread(
                retrieve_reference_chunks,
                db,
                inherited_doc_ids,
                search_query,
                limit=5,
                embedder=embedder_obj,
            )
            if inherited_doc_ids
            else []
        )
        chunk_dicts = [m.to_dict() for m in chunk_matches]

        # 读取涉及文献的全文，供多源 validate_evidence 精确核对原文切片
        reference_docs: dict[str, str] = {}
        ref_summaries: list[dict[str, Any]] = []
        seen_summary_docs: set[str] = set()
        for ref in bound_refs:
            did = str(ref["doc_id"])
            if did not in seen_summary_docs:
                seen_summary_docs.add(did)
                ref_summaries.append(ref)
        for did in inherited_doc_ids:
            try:
                detail = await asyncio.to_thread(get_reference_document_detail, db, did)
                reference_docs[did] = detail["content"]
                if did not in seen_summary_docs:
                    seen_summary_docs.add(did)
                    ref_summaries.append(
                        {
                            "doc_id": did,
                            "title": detail["title"],
                            "summary_text": detail["summary_text"],
                        }
                    )
            except LookupError:
                continue

        profile_snapshot = await asyncio.to_thread(compile_personal_profile_block, db)
        messages = build_node_divergence_messages(
            graph=initial_graph,
            target_node_id=body.target_node_id,
            mode=body.mode,
            user_prompt=body.user_prompt,
            profile_snapshot=profile_snapshot,
            reference_summaries=ref_summaries,
            reference_chunks=chunk_dicts,
        )

        client_to_use, tier_used, tier_fallback = resolve_divergence_client(
            engine,
            engine_tier=body.engine_tier,
            mode=body.mode,
        )
        # 复杂度与思考档位映射：外部 API 回退或挑战/广域探索走 high 档，常规拆解走 low，直接记入子笔记走 off
        if body.mode == "free_prompt" and body.auto_commit:
            profile = select_reasoning_profile(2, 0.90)
        elif body.mode in ("challenge", "broad_explore") or tier_fallback:
            profile = select_reasoning_profile(5, 0.72)
        else:
            profile = select_reasoning_profile(3, 0.88)

        default_origin: Literal["body", "node_input", "reference", "ai_diverged"] = (
            "node_input"
            if (body.mode == "free_prompt" and body.auto_commit)
            else ("reference" if chunk_dicts else "ai_diverged")
        )
        default_stage: Literal["committed", "candidate"] = "committed" if body.auto_commit else "candidate"

        yield _format_sse(
            "diverge_meta",
            {
                "seq": body.seq,
                "target_node_id": body.target_node_id,
                "mode": body.mode,
                "tier_used": tier_used,
                "fallback": tier_fallback,
                "effort": profile.effort,
                "ref_count": len(inherited_doc_ids),
                "chunk_hits": len(chunk_dicts),
            },
        )

        working_graph = normalize_graph_state(initial_graph)
        ops_count = 0
        latest_tps = 0.0

        async def _consume(active_client: Any, active_profile: Any) -> AsyncIterator[str]:
            nonlocal working_graph, ops_count, latest_tps
            kwargs: dict[str, Any] = {
                "messages": messages,
                "profile": active_profile,
                "target_node_id": body.target_node_id,
                "raw_text": body.body,
                "reference_docs": reference_docs or None,
                "default_origin": default_origin,
                "default_stage": default_stage,
            }
            if isinstance(active_client, MockThinkingEngine):
                kwargs["mode"] = body.mode
                kwargs["user_prompt"] = body.user_prompt
                kwargs["reference_chunks"] = chunk_dicts
                kwargs["target_label"] = str(target_node.get("label") or "")
                kwargs["target_kind"] = str(target_node.get("kind") or "fact")
            async for op, tok_per_sec in active_client.stream_diverge_ops(**kwargs):
                if await request.is_disconnected():
                    break
                ops_count += 1
                latest_tps = tok_per_sec
                working_graph = apply_graph_op(working_graph, op)
                yield _format_sse(
                    "graph_op",
                    {
                        "seq": body.seq,
                        "op": op,
                        "tok_per_sec": round(tok_per_sec, 1),
                    },
                )

        try:
            async for frame in _consume(client_to_use, profile):
                yield frame
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # 外部广域 API 断网/失败且尚未产出任何卡片时，自动平滑回退本地 Tier 1 high 档
            if tier_used == "deep_api" and ops_count == 0 and engine.stream_client is not client_to_use:
                tier_used = "local"
                tier_fallback = True
                fallback_profile = select_reasoning_profile(5, 0.72)
                yield _format_sse(
                    "diverge_meta",
                    {
                        "seq": body.seq,
                        "target_node_id": body.target_node_id,
                        "mode": body.mode,
                        "tier_used": "local",
                        "fallback": True,
                        "effort": fallback_profile.effort,
                        "ref_count": len(inherited_doc_ids),
                        "chunk_hits": len(chunk_dicts),
                    },
                )
                try:
                    async for frame in _consume(engine.stream_client, fallback_profile):
                        yield frame
                except Exception as fallback_exc:
                    yield _format_sse("error", {"seq": body.seq, "message": f"节点发散暂不可用：{fallback_exc}"})
                    yield _format_sse("done", {"seq": body.seq, "skipped": False, "ops_count": ops_count})
                    return
            else:
                yield _format_sse("error", {"seq": body.seq, "message": f"节点发散暂不可用：{exc}"})
                yield _format_sse("done", {"seq": body.seq, "skipped": False, "ops_count": ops_count})
                return

        saved_ckpt: dict[str, Any] | None = None
        if body.auto_commit and ops_count > 0:
            ancestor_chain = get_ancestor_chain(db, body.parent_ckpt_id, diary_id=body.diary_id)
            effective_parent = ancestor_chain[-1]["ckpt_id"] if ancestor_chain else None
            try:
                saved_ckpt = create_checkpoint(
                    db,
                    diary_id=body.diary_id,
                    parent_ckpt_id=effective_parent,
                    diary_body_snapshot=body.body,
                    graph=working_graph,
                    metrics={
                        "effort": profile.effort,
                        "tok_per_sec": round(latest_tps, 1),
                        "tier_used": tier_used,
                    },
                    profile_snapshot=profile_snapshot or None,
                    trigger_kind="node_diverge",
                    focus_node_id=body.target_node_id,
                )
                yield _format_sse("checkpoint", {"seq": body.seq, "checkpoint": saved_ckpt})
            except (ThinkingCheckpointError, ThinkingCheckpointNotFound):
                pass

        if ops_count > 0:
            try:
                from ..routing_dataset import retract_recent_noise_prune_cases

                target_ev = target_node.get("evidence")
                retract_recent_noise_prune_cases(
                    db,
                    diary_id=body.diary_id,
                    trigger_action="diverge",
                    node_id=body.target_node_id,
                    parent_node_id=str(target_node.get("parent_id") or "") or None,
                    quote=str(target_ev.get("quote")) if isinstance(target_ev, dict) and target_ev.get("quote") else None,
                )
            except Exception:
                pass

        if ops_count == 0 and not await request.is_disconnected():
            yield _format_sse(
                "error",
                {
                    "seq": body.seq,
                    "message": "本轮未生成有效发散卡片，可重试或切换发散模式。",
                },
            )

        auto_diverge_board_title: str | None = None
        if ops_count > 0 and len(working_graph["nodes"]) > 0 and not await request.is_disconnected():
            auto_diverge_board_title = _maybe_auto_title_board(
                db,
                body.diary_id,
                active_topic=None,
                graph=working_graph,
            )

        yield _format_sse(
            "done",
            {
                "seq": body.seq,
                "skipped": False,
                "ops_count": ops_count,
                "ckpt_id": saved_ckpt["ckpt_id"] if saved_ckpt else body.parent_ckpt_id,
                "tok_per_sec": round(latest_tps, 1),
                **({"board_title": auto_diverge_board_title} if auto_diverge_board_title else {}),
            },
        )

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/api/thinking/nodes/adopt", response_model=AdoptNodesResponse)
def adopt_thinking_nodes(
    body: AdoptNodesRequest,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """采纳选定候选发散节点转实线、清理同批未采纳候选并落节点发散检查点。"""
    db = request.app.state.db
    working = normalize_graph_state(body.graph.to_wire_dict())
    adopt_set = {nid.strip() for nid in body.adopt_node_ids if nid.strip()}
    dismiss_set = {nid.strip() for nid in body.dismiss_node_ids if nid.strip()} - adopt_set

    adopted_ids: list[str] = []
    for node in working["nodes"]:
        nid = str(node.get("id") or "")
        if nid in adopt_set:
            node["stage"] = "committed"
            if body.promote_personal:
                node["personal_eligible"] = True
            adopted_ids.append(nid)
        elif (
            body.dismiss_sibling_candidates
            and body.focus_node_id
            and node.get("parent_id") == body.focus_node_id
            and node.get("stage") == "candidate"
            and nid not in adopt_set
        ):
            dismiss_set.add(nid)

    removed_ids: list[str] = []
    for rem_id in sorted(dismiss_set):
        if any(n.get("id") == rem_id for n in working["nodes"]):
            working = apply_graph_op(working, {"op": "remove_node", "id": rem_id})
            removed_ids.append(rem_id)

    saved_ckpt: dict[str, Any] | None = None
    if adopted_ids and len(working["nodes"]) > 0:
        ancestor_chain = get_ancestor_chain(db, body.parent_ckpt_id, diary_id=body.diary_id)
        effective_parent = ancestor_chain[-1]["ckpt_id"] if ancestor_chain else None
        try:
            saved_ckpt = create_checkpoint(
                db,
                diary_id=body.diary_id,
                parent_ckpt_id=effective_parent,
                diary_body_snapshot=body.diary_body_snapshot,
                graph=working,
                trigger_kind="node_diverge",
                focus_node_id=body.focus_node_id,
            )
        except (ThinkingCheckpointError, ThinkingCheckpointNotFound):
            saved_ckpt = None

    if adopted_ids:
        try:
            from ..routing_dataset import retract_recent_noise_prune_cases

            retract_recent_noise_prune_cases(
                db,
                diary_id=body.diary_id,
                trigger_action="manual_create",
                parent_node_id=body.focus_node_id,
                issue_node_id=body.focus_node_id,
            )
        except Exception:
            pass

    return {
        "graph": working,
        "adopted_ids": adopted_ids,
        "removed_ids": removed_ids,
        "checkpoint": saved_ckpt,
    }


@router.post("/api/thinking/synthesize", response_model=SynthesizeGraphResponse)
def synthesize_thinking_graph(
    body: SynthesizeGraphRequest,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    return synthesize_graph_to_markdown(
        body.graph.to_wire_dict(),
        include_reference_footnotes=body.include_reference_footnotes,
    )


class ThinkingTourRequest(BaseModel):
    diary_id: str = Field(min_length=1, max_length=128)
    body: str = Field(default="", max_length=200_000)
    graph: GraphStateModel
    root_node_id: str | None = Field(default=None, max_length=64)
    engine_tier: Literal["local", "deep_api", "auto"] = "local"
    seq: int = Field(default=1, ge=1)


class CardChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=8000)


class CardChatRequest(BaseModel):
    diary_id: str = Field(min_length=1, max_length=128)
    target_node_id: str = Field(min_length=1, max_length=64)
    question: str = Field(min_length=1, max_length=4000)
    body: str = Field(default="", max_length=200_000)
    graph: GraphStateModel
    history: list[CardChatTurn] = Field(default_factory=list, max_length=20)
    engine_tier: Literal["local", "deep_api", "auto"] = "local"
    seq: int = Field(default=1, ge=1)


@router.post("/api/thinking/tour")
async def stream_thinking_tour(
    body: ThinkingTourRequest,
    request: Request,
    _: str = Depends(require_session),
) -> StreamingResponse:
    """AI 全局镜头导读流（纯只读 SSE）：分析整棵树结构，逐站推送镜头焦点与实时讲解文本，不修改任何数据。"""
    db = request.app.state.db
    engine = _resolve_engine(request)
    initial_graph = normalize_graph_state(body.graph.to_wire_dict())
    solid_nodes = [n for n in initial_graph["nodes"] if n.get("kind") != "ghost_question" and n.get("id")]
    if not solid_nodes:
        raise HTTPException(422, "当前画布暂无可导读的思考卡片")

    async def event_stream() -> AsyncIterator[str]:
        node_ids = [str(n["id"]) for n in solid_nodes]
        bound_refs = await asyncio.to_thread(
            list_node_references,
            db,
            body.diary_id,
            node_ids=node_ids[:64],
        )
        seen_docs: set[str] = set()
        ref_summaries: list[dict[str, Any]] = []
        for ref in bound_refs:
            did = str(ref.get("doc_id") or "")
            if did and did not in seen_docs:
                seen_docs.add(did)
                ref_summaries.append(ref)

        profile_snapshot = await asyncio.to_thread(compile_personal_profile_block, db)
        messages, planned_stops = build_thinking_tour_messages(
            graph=initial_graph,
            body=body.body,
            root_node_id=body.root_node_id,
            profile_snapshot=profile_snapshot,
            reference_summaries=ref_summaries,
        )
        valid_ids = [
            str(n["id"])
            for n in initial_graph["nodes"]
            if n.get("id") and n.get("kind") != "ghost_question"
        ]
        if not planned_stops:
            planned_stops = plan_structural_tour_stops(
                initial_graph,
                body=body.body,
                root_node_id=body.root_node_id,
            )

        client_to_use, tier_used, tier_fallback = resolve_divergence_client(
            engine,
            engine_tier=body.engine_tier,
            mode="broad_explore" if body.engine_tier == "auto" else "drill_down",
        )
        profile = select_reasoning_profile(3, 0.88)

        yield _format_sse(
            "tour_meta",
            {
                "seq": body.seq,
                "total_cards": len(solid_nodes),
                "planned_steps": len(planned_stops),
                "tier_used": tier_used,
                "fallback": tier_fallback,
                "effort": profile.effort,
            },
        )

        emitted_steps = 0
        latest_tps = 0.0

        async def _consume(active_client: Any, active_profile: Any) -> AsyncIterator[str]:
            nonlocal emitted_steps, latest_tps
            kwargs: dict[str, Any] = {
                "messages": messages,
                "profile": active_profile,
                "planned_stops": planned_stops,
                "valid_node_ids": valid_ids,
            }
            async for ev_type, ev_payload, tok_per_sec in active_client.stream_tour(**kwargs):
                if await request.is_disconnected():
                    break
                latest_tps = tok_per_sec
                if ev_type == "step":
                    emitted_steps += 1
                    yield _format_sse(
                        "tour_step",
                        {
                            "seq": body.seq,
                            **ev_payload,
                        },
                    )
                elif ev_type == "delta":
                    yield _format_sse(
                        "tour_delta",
                        {
                            "seq": body.seq,
                            **ev_payload,
                            "tok_per_sec": round(tok_per_sec, 1),
                        },
                    )

        used_structural_fallback = False
        try:
            async for frame in _consume(client_to_use, profile):
                yield frame
        except asyncio.CancelledError:
            raise
        except Exception:
            # 外部 API 或本地主模型暂时不可达时，平滑回退确定性拓扑导读站点（保持大树导读 100% 离线可用）
            if emitted_steps == 0:
                if tier_used == "deep_api" and engine.stream_client is not client_to_use:
                    try:
                        tier_used = "local"
                        tier_fallback = True
                        async for frame in _consume(engine.stream_client, profile):
                            yield frame
                    except Exception:
                        used_structural_fallback = True
                else:
                    used_structural_fallback = True
            if used_structural_fallback and emitted_steps == 0:
                for idx, stop in enumerate(planned_stops):
                    if await request.is_disconnected():
                        break
                    emitted_steps += 1
                    yield _format_sse(
                        "tour_step",
                        {
                            "seq": body.seq,
                            "step_index": idx,
                            "kind": stop["kind"],
                            "title": stop["title"],
                            "primary_node_id": stop["primary_node_id"],
                            "focus_node_ids": list(stop["focus_node_ids"]),
                            "fallback": True,
                        },
                    )
                    yield _format_sse(
                        "tour_delta",
                        {
                            "seq": body.seq,
                            "step_index": idx,
                            "delta": str(stop.get("narration") or ""),
                            "tok_per_sec": 0.0,
                        },
                    )

        yield _format_sse(
            "done",
            {
                "seq": body.seq,
                "steps_count": emitted_steps,
                "tier_used": tier_used,
                "fallback": tier_fallback or used_structural_fallback,
                "tok_per_sec": round(latest_tps, 1),
            },
        )

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/api/thinking/card-chat")
async def stream_thinking_card_chat(
    body: CardChatRequest,
    request: Request,
    _: str = Depends(require_session),
) -> StreamingResponse:
    """选卡提问流（纯对话只读 SSE）：围绕选中卡片总结全文并作答，绝不修改卡片、图谱或正文。"""
    db = request.app.state.db
    engine = _resolve_engine(request)
    initial_graph = normalize_graph_state(body.graph.to_wire_dict())
    ancestor_path = extract_node_ancestor_path(initial_graph, body.target_node_id, max_hops=12)
    if not ancestor_path:
        raise HTTPException(404, f"目标节点 {body.target_node_id} 不存在于当前画布")
    target_node = ancestor_path[-1]

    clean_question = body.question.strip()
    if not clean_question:
        raise HTTPException(422, "提问内容不能为空")

    async def event_stream() -> AsyncIterator[str]:
        path_node_ids = [str(n["id"]) for n in ancestor_path if n.get("id")]
        bound_refs = await asyncio.to_thread(
            list_node_references,
            db,
            body.diary_id,
            node_ids=path_node_ids,
        )
        inherited_doc_ids = collect_inherited_ref_doc_ids(ancestor_path, bound_refs)
        search_query = " ".join(
            part
            for part in (
                clean_question,
                str(target_node.get("label") or "").strip(),
                str(target_node.get("note") or "").strip(),
            )
            if part
        ).strip()

        retriever_obj = engine.rag_retriever_factory(db)
        embedder_obj = getattr(retriever_obj, "_embedder", None)
        chunk_matches = (
            await asyncio.to_thread(
                retrieve_reference_chunks,
                db,
                inherited_doc_ids,
                search_query,
                limit=4,
                embedder=embedder_obj,
            )
            if inherited_doc_ids
            else []
        )
        chunk_dicts = [m.to_dict() for m in chunk_matches]

        ref_summaries: list[dict[str, Any]] = []
        seen_docs: set[str] = set()
        for ref in bound_refs:
            did = str(ref.get("doc_id") or "")
            if did and did not in seen_docs:
                seen_docs.add(did)
                ref_summaries.append(ref)

        profile_snapshot = await asyncio.to_thread(compile_personal_profile_block, db)
        history_dicts = [{"role": t.role, "content": t.content} for t in body.history]
        messages = build_card_chat_messages(
            graph=initial_graph,
            target_node_id=body.target_node_id,
            question=clean_question,
            body=body.body,
            history=history_dicts,
            profile_snapshot=profile_snapshot,
            reference_summaries=ref_summaries,
            reference_chunks=chunk_dicts,
        )

        client_to_use, tier_used, tier_fallback = resolve_divergence_client(
            engine,
            engine_tier=body.engine_tier,
            mode="broad_explore" if body.engine_tier == "auto" else "drill_down",
        )
        profile = select_reasoning_profile(3, 0.88)

        yield _format_sse(
            "chat_meta",
            {
                "seq": body.seq,
                "target_node_id": body.target_node_id,
                "tier_used": tier_used,
                "fallback": tier_fallback,
                "effort": profile.effort,
                "ref_count": len(inherited_doc_ids),
                "chunk_hits": len(chunk_dicts),
                "read_only": True,
            },
        )

        emitted_chars = 0
        latest_tps = 0.0

        async def _consume(active_client: Any, active_profile: Any) -> AsyncIterator[str]:
            nonlocal emitted_chars, latest_tps
            kwargs: dict[str, Any] = {
                "messages": messages,
                "profile": active_profile,
            }
            if isinstance(active_client, MockThinkingEngine):
                kwargs["graph"] = initial_graph
                kwargs["target_node_id"] = body.target_node_id
                kwargs["question"] = clean_question
                kwargs["body"] = body.body
                kwargs["reference_chunks"] = chunk_dicts
            async for piece, tok_per_sec in active_client.stream_card_chat(**kwargs):
                if await request.is_disconnected():
                    break
                if piece:
                    emitted_chars += len(piece)
                    latest_tps = tok_per_sec
                    yield _format_sse(
                        "chat_delta",
                        {
                            "seq": body.seq,
                            "delta": piece,
                            "tok_per_sec": round(tok_per_sec, 1),
                        },
                    )

        try:
            async for frame in _consume(client_to_use, profile):
                yield frame
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if tier_used == "deep_api" and emitted_chars == 0 and engine.stream_client is not client_to_use:
                tier_used = "local"
                tier_fallback = True
                fallback_profile = select_reasoning_profile(5, 0.72)
                yield _format_sse(
                    "chat_meta",
                    {
                        "seq": body.seq,
                        "target_node_id": body.target_node_id,
                        "tier_used": "local",
                        "fallback": True,
                        "effort": fallback_profile.effort,
                        "ref_count": len(inherited_doc_ids),
                        "chunk_hits": len(chunk_dicts),
                        "read_only": True,
                    },
                )
                try:
                    async for frame in _consume(engine.stream_client, fallback_profile):
                        yield frame
                except Exception as fallback_exc:
                    yield _format_sse("error", {"seq": body.seq, "message": f"卡片问答暂不可用：{fallback_exc}"})
                    yield _format_sse("done", {"seq": body.seq, "chars": emitted_chars, "read_only": True})
                    return
            else:
                yield _format_sse("error", {"seq": body.seq, "message": f"卡片问答暂不可用：{exc}"})
                yield _format_sse("done", {"seq": body.seq, "chars": emitted_chars, "read_only": True})
                return

        if emitted_chars == 0 and not await request.is_disconnected():
            yield _format_sse(
                "error",
                {"seq": body.seq, "message": "本轮未返回有效回答，请重试。"},
            )

        yield _format_sse(
            "done",
            {
                "seq": body.seq,
                "chars": emitted_chars,
                "tier_used": tier_used,
                "fallback": tier_fallback,
                "tok_per_sec": round(latest_tps, 1),
                "read_only": True,
            },
        )

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class ThinkingBoardSummary(BaseModel):
    board_id: str
    title: str
    preview: str = ""
    node_count: int = 0
    archived_at: str | None = None
    created_at: str
    updated_at: str


class ThinkingBoardDetail(ThinkingBoardSummary):
    body: str = ""
    mood: str | None = None
    energy: str | None = None


class ThinkingBoardListResponse(BaseModel):
    boards: list[ThinkingBoardSummary]


class CreateThinkingBoardRequest(BaseModel):
    title: str | None = Field(default=None, max_length=120)
    body: str | None = Field(default=None, max_length=50_000)


class UpdateThinkingBoardRequest(BaseModel):
    title: str | None = Field(default=None, max_length=120)
    body: str | None = Field(default=None, max_length=50_000)
    mood: str | None = Field(default=None, max_length=40)
    energy: str | None = Field(default=None, max_length=40)
    archived: bool | None = Field(default=None)


class DeleteThinkingBoardResponse(BaseModel):
    board_id: str
    deleted: bool = True


class ImportThinkingBoardRequest(BaseModel):
    filename: str | None = Field(default=None, max_length=255)
    format: Literal["auto", "json", "md", "xmind", "canvas", "opml"] = "auto"
    content_text: str | None = Field(default=None, max_length=2_000_000)
    content_base64: str | None = Field(default=None, max_length=24_000_000)
    title_override: str | None = Field(default=None, max_length=120)
    import_mode: Literal["deterministic", "ai_extract"] = "deterministic"


class ImportThinkingBoardResponse(BaseModel):
    board: ThinkingBoardDetail
    checkpoint_id: str
    source_format: str
    node_count: int
    edge_count: int
    suggest_ai_extract: bool = False
    warnings: list[str] = Field(default_factory=list)


@router.get("/api/thinking/boards", response_model=ThinkingBoardListResponse)
def get_thinking_boards(
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    return {"boards": list_thinking_boards(request.app.state.db)}


@router.post("/api/thinking/boards/import", response_model=ImportThinkingBoardResponse, status_code=201)
def import_thinking_board_route(
    body: ImportThinkingBoardRequest,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    try:
        imported = import_board_payload(
            filename=body.filename,
            fmt=body.format,
            content_text=body.content_text,
            content_base64=body.content_base64,
        )
    except ThinkingIOError as exc:
        raise HTTPException(422, str(exc)) from exc

    db = request.app.state.db
    final_title = (body.title_override or "").strip() or imported.title
    # ai_extract 模式下仅落正文，由前端立即接管流式建图；确定性模式下直接写入首枚检查点。
    final_body = imported.body
    if body.import_mode == "ai_extract" and not final_body.strip():
        final_body = "\n".join(str(n.get("label") or "") for n in imported.graph.get("nodes") or [])

    initial_graph = (
        {"nodes": [], "edges": []} if body.import_mode == "ai_extract" else imported.graph
    )
    board = create_thinking_board(db, title=final_title, body=final_body)
    if imported.mood or imported.energy:
        board = update_thinking_board(
            db,
            board["board_id"],
            mood=imported.mood,
            energy=imported.energy,
            update_mood=imported.mood is not None,
            update_energy=imported.energy is not None,
        )
    ckpt = create_checkpoint(
        db,
        diary_id=board["board_id"],
        parent_ckpt_id=None,
        diary_body_snapshot=final_body,
        graph=initial_graph,
        metrics={"import_format": imported.source_format, "import_mode": body.import_mode},
        trigger_kind="manual",
    )
    board = get_thinking_board(db, board["board_id"])
    return {
        "board": board,
        "checkpoint_id": ckpt["ckpt_id"],
        "source_format": imported.source_format,
        "node_count": len(initial_graph.get("nodes") or []),
        "edge_count": len(initial_graph.get("edges") or []),
        "suggest_ai_extract": imported.suggest_ai_extract,
        "warnings": list(imported.warnings or []),
    }


@router.get("/api/thinking/boards/{board_id}/export")
def export_thinking_board_route(
    board_id: str,
    request: Request,
    format: Literal["json", "md", "xmind", "canvas", "opml", "mermaid", "svg"] = Query(default="md"),
    include_candidates: bool = Query(default=False),
    direction: Literal["TD", "LR"] = Query(default="TD"),
    _: str = Depends(require_session),
) -> Response:
    db = request.app.state.db
    try:
        board = get_thinking_board(db, board_id)
    except ThinkingBoardNotFound as exc:
        raise HTTPException(404, str(exc)) from exc

    checkpoints = list_checkpoints(db, board_id)
    active_ckpts = [item for item in checkpoints if item.get("status") == "active"]
    latest_ckpt = active_ckpts[-1] if active_ckpts else None
    graph = (
        normalize_graph_state(latest_ckpt.get("graph") or {})
        if latest_ckpt is not None
        else {"nodes": [], "edges": []}
    )
    try:
        data, mime, filename = export_board_payload(
            fmt=format,
            board_id=board_id,
            title=str(board.get("title") or "思考画板"),
            body=str(board.get("body") or ""),
            graph=graph,
            mood=board.get("mood"),
            energy=board.get("energy"),
            include_candidates=include_candidates or (format == "json"),
            direction=direction,
        )
    except ThinkingIOError as exc:
        raise HTTPException(400, str(exc)) from exc

    encoded_name = quote(filename, safe="")
    headers = {
        "Content-Disposition": f"attachment; filename=\"board.{filename.rsplit('.', 1)[-1]}\"; filename*=UTF-8''{encoded_name}",
    }
    return Response(content=data, media_type=mime, headers=headers)


@router.post("/api/thinking/boards", response_model=ThinkingBoardDetail, status_code=201)
def post_thinking_board(
    request: Request,
    body: CreateThinkingBoardRequest | None = None,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    payload = body or CreateThinkingBoardRequest()
    try:
        return create_thinking_board(
            request.app.state.db,
            title=payload.title,
            body=payload.body,
        )
    except ThinkingBoardError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/api/thinking/boards/{board_id}", response_model=ThinkingBoardDetail)
def get_thinking_board_detail(
    board_id: str,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    try:
        return get_thinking_board(request.app.state.db, board_id)
    except ThinkingBoardNotFound as exc:
        raise HTTPException(404, str(exc)) from exc


@router.put("/api/thinking/boards/{board_id}", response_model=ThinkingBoardDetail)
def put_thinking_board(
    board_id: str,
    body: UpdateThinkingBoardRequest,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    fields_set = body.model_fields_set
    try:
        return update_thinking_board(
            request.app.state.db,
            board_id,
            title=body.title if "title" in fields_set else None,
            body=body.body if "body" in fields_set else None,
            mood=body.mood if "mood" in fields_set else None,
            energy=body.energy if "energy" in fields_set else None,
            archived=body.archived if "archived" in fields_set else None,
            update_mood="mood" in fields_set,
            update_energy="energy" in fields_set,
            update_archived="archived" in fields_set,
        )
    except ThinkingBoardNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ThinkingBoardError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete("/api/thinking/boards/{board_id}", response_model=DeleteThinkingBoardResponse)
def remove_thinking_board(
    board_id: str,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    try:
        delete_thinking_board(request.app.state.db, board_id)
        return {"board_id": board_id, "deleted": True}
    except ThinkingBoardNotFound as exc:
        raise HTTPException(404, str(exc)) from exc


module = PensieveModule(name="thinking", routers=[router])
