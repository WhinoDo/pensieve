"""实时思考图谱与局部发散核心应用服务（与 HTTP/SSE 传输层解耦）。

职责：
1. 定义跨层复用的图谱请求模型、类型化事件（``ThinkingEvent``）与显式完成原因（``CompletionReason``）；
2. 按「准备快照 → 门控与剪枝 → 上下文与旁路构造 → 模型操作流迭代 → 终态与保存」分层编排主思考流与节点发散流，
   为 HTTP SSE（``server/plugins/thinking.py``）与外部 Agent 聚合（``server/agent_service.py``）提供唯一真实事件源；
3. 统一托管旁路 RAG 后台任务的取消、单调时钟预算排空与退出清理，避免任务泄漏与同轮重复对账。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
import inspect
import json
import logging
import re
import time
import uuid
from typing import Any, Literal, TypedDict

from pydantic import BaseModel, Field

from .memory.index import CascadeIndexer
from .memory.profile_kb import (
    compile_personal_profile_block,
    retrieve_knowledge_context,
)
from .memory.reference_store import (
    get_reference_document_detail,
    list_node_references,
    retrieve_reference_chunks,
)
from .memory.service import MemoryService
from .thinking_graph import (
    ClauseContinuationCoalescer,
    DisjointNodeCollisionGuard,
    GateDecision,
    MAX_AI_REVIEW_CHARS,
    MAX_EDGE_ID_CHARS,
    MAX_EDGE_RELATION_CHARS,
    MAX_EVIDENCE_ID_CHARS,
    MAX_ICON_CHARS,
    MAX_LABEL_CHARS,
    MAX_LATEX_CHARS,
    MAX_NODE_ID_CHARS,
    MAX_NOTE_CHARS,
    MAX_TAG_CHARS,
    MockThinkingEngine,
    ReconcileDecisionResult,
    ThinkingCheckpointError,
    ThinkingCheckpointNotFound,
    ThinkingEngineBundle,
    ThinkingTopology,
    _GENERIC_CON_RISK_TAG_RE,
    _is_trivial_symbol_latex,
    _normalize_topic_key,
    _resolve_topology_heuristic,
    analyze_body_deletion,
    _REVERSAL_CELL_RE,
    _find_cell_span_covering,
    _split_cell_spans,
    apply_graph_op,
    auto_title_thinking_board_if_untitled,
    build_answered_ghost_fallback_child_ops,
    build_answered_ghost_pre_ops,
    build_conclusion_reversal_ops,
    build_default_thinking_engine,
    build_dropped_alternative_option_ops,
    build_dropped_coordinated_measure_ops,
    build_heterogeneous_forest_split_ops,
    build_missing_conclusion_fallback_ops,
    build_missing_conclusion_review_ops,
    build_missing_daily_note_fallback_ops,
    build_missing_formula_fallback_ops,
    build_node_divergence_messages,
    build_overturned_option_con_reparent_ops,
    build_prefix_aligned_messages,
    build_rejected_option_conclusion_reparent_ops,
    build_sibling_option_evidence_trim_ops,
    collect_answered_ghost_spans,
    collect_inherited_ref_doc_ids,
    collect_reconcile_candidate_nodes,
    compute_edit_focus_range,
    compute_text_delta,
    create_checkpoint,
    derive_first_board_title,
    extract_active_sentence,
    extract_distinctive_option_tokens,
    extract_explicit_formula_candidates,
    extract_node_ancestor_path,
    find_verbatim_duplicate_source_cell,
    get_ancestor_chain,
    has_live_body_cards,
    has_tradeoff_decision_signal,
    heal_incomplete_node_evidence_ops,
    is_action_breakdown_under_split,
    is_body_label_grounded_in_text,
    is_hallucinated_prompt_example_node,
    is_incomplete_clause_text,
    is_incomplete_stream_node_evidence,
    is_incomplete_trailing_clause,
    collect_protected_ancestor_ids,
    is_non_body_origin_node,
    is_unanswered_skeleton_only_text,
    is_ungrounded_candidate_conclusion,
    locate_paragraph_index,
    needs_body_rebuild_from_live_text,
    node_has_distinctive_option_mention,
    normalize_graph_state,
    realign_graph_evidence_offsets,
    reconcile_deletion_lexical,
    recover_formula_fields_from_body,
    resolve_divergence_client,
    resolve_overturned_option_con_reparent,
    resolve_rejected_option_conclusion_reparent,
    route_stream_op_for_answered_ghosts,
    sanitize_hallucinated_prompt_example_label,
    sanitize_thinking_input,
    select_reasoning_profile,
    should_attempt_fact_formula_promotion,
    should_auto_checkpoint,
    strip_emoji_and_whitespace,
    topology_to_entry_mode,
    trim_sibling_option_evidence_against_existing,
)

logger = logging.getLogger(__name__)

SIDECAR_DRAIN_BUDGET_SECONDS = 0.35

_ARG_FILLER_RE = re.compile(
    r"(?:可能|或许|也许|引入|带来|造成|导致|产生|存在|出现|容易|易于|风险|隐患|问题|缺陷|短板|偏高|过高|较高|明显|一定|较为|比较|被)"
)

CompletionReason = Literal["completed", "skipped", "failed", "cancelled"]
_VALID_COMPLETION_REASONS = frozenset({"completed", "skipped", "failed", "cancelled"})
ThinkingEventName = Literal[
    "gate",
    "context",
    "graph_op",
    "rag_hint",
    "checkpoint",
    "diverge_meta",
    "error",
    "done",
]


class GateEventPayload(TypedDict, total=False):
    seq: int
    should_update: bool
    thinking_move: str
    complexity: int
    label_mass: float
    need_rag: bool
    effort: str
    gate_ms: float
    fallback: bool
    entry_mode: str
    topology: str
    topology_source: str
    sibling_order: str


class ContextEventPayload(TypedDict):
    seq: int
    profile_active: bool
    active_kb: list[dict[str, Any]]


class GraphOpEventPayload(TypedDict):
    seq: int
    op: dict[str, Any]
    tok_per_sec: float


class RagHintEventPayload(TypedDict):
    seq: int
    hint: dict[str, Any]


class CheckpointEventPayload(TypedDict):
    seq: int
    checkpoint: dict[str, Any]


class DivergeMetaEventPayload(TypedDict):
    seq: int
    target_node_id: str
    mode: str
    tier_used: str
    fallback: bool
    effort: str
    ref_count: int
    chunk_hits: int


class _ErrorEventRequired(TypedDict):
    seq: int
    message: str


class ErrorEventPayload(_ErrorEventRequired, total=False):
    error_ref: str
    error_code: str


class _DoneEventRequired(TypedDict):
    seq: int
    skipped: bool
    ops_count: int
    completion_reason: CompletionReason


class DoneEventPayload(_DoneEventRequired, total=False):
    ckpt_id: str | None
    tok_per_sec: float
    generator_model: str
    board_title: str


ThinkingEventPayload = (
    GateEventPayload
    | ContextEventPayload
    | GraphOpEventPayload
    | RagHintEventPayload
    | CheckpointEventPayload
    | DivergeMetaEventPayload
    | ErrorEventPayload
    | DoneEventPayload
)


class ThinkingTargetNodeNotFound(LookupError):
    """节点发散请求指向的目标节点不存在于当前画布。"""


@dataclass(frozen=True)
class ThinkingEvent:
    """内部类型化流式事件：HTTP 适配器负责 SSE 编码，Agent 适配器直接消费结构化载荷。"""

    event: ThinkingEventName
    data: ThinkingEventPayload

    def __post_init__(self) -> None:
        if not isinstance(self.data, dict):
            raise TypeError(f"ThinkingEvent({self.event}) 载荷必须是字典")
        if self.event == "done":
            reason = self.data.get("completion_reason")
            if reason not in _VALID_COMPLETION_REASONS:
                raise ValueError(f"done 事件缺少合法 completion_reason：{reason!r}")
            if not isinstance(self.data.get("skipped"), bool):
                raise ValueError("done 事件缺少布尔字段 skipped")
            if type(self.data.get("ops_count")) is not int:
                raise ValueError("done 事件缺少整数字段 ops_count")
        elif self.event == "error":
            msg = self.data.get("message")
            if not isinstance(msg, str) or not msg.strip():
                raise ValueError("error 事件缺少非空 message")
        elif self.event == "checkpoint":
            if not isinstance(self.data.get("checkpoint"), dict):
                raise ValueError("checkpoint 事件缺少字典字段 checkpoint")
        elif self.event == "graph_op":
            if not isinstance(self.data.get("op"), dict):
                raise ValueError("graph_op 事件缺少字典字段 op")


def make_gate_event(payload: GateEventPayload) -> ThinkingEvent:
    return ThinkingEvent("gate", payload)


def make_context_event(
    *,
    seq: int,
    profile_active: bool,
    active_kb: list[dict[str, Any]],
) -> ThinkingEvent:
    payload: ContextEventPayload = {
        "seq": seq,
        "profile_active": profile_active,
        "active_kb": active_kb,
    }
    return ThinkingEvent("context", payload)


def make_graph_op_event(*, seq: int, op: dict[str, Any], tok_per_sec: float = 0.0) -> ThinkingEvent:
    payload: GraphOpEventPayload = {"seq": seq, "op": op, "tok_per_sec": tok_per_sec}
    return ThinkingEvent("graph_op", payload)


def make_rag_hint_event(*, seq: int, hint: dict[str, Any]) -> ThinkingEvent:
    payload: RagHintEventPayload = {"seq": seq, "hint": hint}
    return ThinkingEvent("rag_hint", payload)


def make_checkpoint_event(*, seq: int, checkpoint: dict[str, Any]) -> ThinkingEvent:
    payload: CheckpointEventPayload = {"seq": seq, "checkpoint": checkpoint}
    return ThinkingEvent("checkpoint", payload)


def make_diverge_meta_event(
    *,
    seq: int,
    target_node_id: str,
    mode: str,
    tier_used: str,
    fallback: bool,
    effort: str,
    ref_count: int,
    chunk_hits: int,
) -> ThinkingEvent:
    payload: DivergeMetaEventPayload = {
        "seq": seq,
        "target_node_id": target_node_id,
        "mode": mode,
        "tier_used": tier_used,
        "fallback": fallback,
        "effort": effort,
        "ref_count": ref_count,
        "chunk_hits": chunk_hits,
    }
    return ThinkingEvent("diverge_meta", payload)


def make_error_event(
    *,
    seq: int,
    message: str,
    error_ref: str | None = None,
    error_code: str | None = None,
) -> ThinkingEvent:
    payload: ErrorEventPayload = {"seq": seq, "message": message}
    if error_ref:
        payload["error_ref"] = error_ref
    if error_code:
        payload["error_code"] = error_code
    return ThinkingEvent("error", payload)


def make_done_event(
    *,
    seq: int,
    skipped: bool,
    ops_count: int,
    completion_reason: CompletionReason,
    ckpt_id: str | None = None,
    include_ckpt_id: bool = False,
    tok_per_sec: float | None = None,
    generator_model: str | None = None,
    board_title: str | None = None,
) -> ThinkingEvent:
    payload: DoneEventPayload = {
        "seq": seq,
        "skipped": skipped,
        "ops_count": ops_count,
        "completion_reason": completion_reason,
    }
    if include_ckpt_id or ckpt_id is not None:
        payload["ckpt_id"] = ckpt_id
    if tok_per_sec is not None:
        payload["tok_per_sec"] = tok_per_sec
    if generator_model:
        payload["generator_model"] = generator_model
    if board_title:
        payload["board_title"] = board_title
    return ThinkingEvent("done", payload)


class EvidenceSpan(BaseModel):
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    quote: str = Field(min_length=1)
    source_type: Literal["diary_body", "node_note", "inbox_doc"] | None = None
    source_id: str | None = Field(default=None, max_length=MAX_EVIDENCE_ID_CHARS)
    chunk_id: str | None = Field(default=None, max_length=MAX_EVIDENCE_ID_CHARS)


class GraphNodeModel(BaseModel):
    id: str = Field(min_length=1, max_length=MAX_NODE_ID_CHARS)
    kind: Literal[
        "issue",
        "conclusion",
        "formula",
        "fact",
        "action",
        "option",
        "pro",
        "con",
        "ghost_question",
        "source",
    ]
    tag: str | None = Field(default=None, max_length=MAX_TAG_CHARS)
    icon: str | None = Field(default=None, max_length=MAX_ICON_CHARS)
    label: str = Field(min_length=1, max_length=MAX_LABEL_CHARS)
    parent_id: str | None = None
    evidence: EvidenceSpan | None = None
    insert_skeleton: str | None = None
    pinned: bool | None = None
    x: float | None = None
    y: float | None = None
    origin: Literal["body", "node_input", "reference", "ai_diverged"] | None = None
    stage: Literal["committed", "candidate"] | None = None
    dev_status: Literal["open", "investigating", "located", "verified", "pitfall"] | None = None
    collapsed: bool | None = None
    note: str | None = Field(default=None, max_length=MAX_NOTE_CHARS)
    ai_review: str | None = Field(default=None, max_length=MAX_AI_REVIEW_CHARS)
    latex: str | None = Field(default=None, max_length=MAX_LATEX_CHARS)
    ref_doc_ids: list[str] | None = None
    personal_eligible: bool | None = None


class GraphEdgeModel(BaseModel):
    id: str = Field(min_length=1, max_length=MAX_EDGE_ID_CHARS)
    source: str = Field(alias="from", min_length=1, max_length=MAX_NODE_ID_CHARS)
    target: str = Field(alias="to", min_length=1, max_length=MAX_NODE_ID_CHARS)
    relation: str = Field(default="", max_length=MAX_EDGE_RELATION_CHARS)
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


class DivergeNodeRequest(BaseModel):
    diary_id: str = Field(min_length=1, max_length=128)
    target_node_id: str = Field(min_length=1, max_length=64)
    parent_ckpt_id: str | None = Field(default=None, max_length=64)
    base_ckpt_id: str | None = Field(default=None, max_length=64)
    body: str = Field(default="", max_length=200_000)
    current_graph: GraphStateModel = Field(default_factory=GraphStateModel)
    mode: Literal["free_prompt", "drill_down", "challenge", "actionize", "broad_explore"] = "drill_down"
    user_prompt: str = Field(default="", max_length=4000)
    engine_tier: Literal["local", "deep_api", "auto"] = "local"
    auto_commit: bool = False
    extra_doc_ids: list[str] = Field(default_factory=list, max_length=8)
    seq: int = Field(default=1, ge=1)


def resolve_thinking_engine(request_or_state: Any) -> ThinkingEngineBundle:
    """从 FastAPI Request 或 app.state 解析当前思考图谱引擎，未注入时构建默认双模型引擎。"""
    app = getattr(request_or_state, "app", None)
    state = getattr(app, "state", request_or_state)
    custom = getattr(state, "thinking_engine", None)
    if isinstance(custom, ThinkingEngineBundle):
        return custom
    return build_default_thinking_engine()


def resolve_retriever_embedder(retriever: Any) -> Any:
    """优先读取公开 ``embedder`` 属性，兼容旧测试替身。"""
    public = getattr(retriever, "embedder", None)
    if public is not None:
        return public
    return getattr(retriever, "_embedder", None)


_resolve_retriever_embedder = resolve_retriever_embedder


def _call_retriever_retrieve(
    retriever: Any,
    query: str,
    *,
    exclude_diary_id: str | None,
    exclude_date: str | None,
    limit: int,
    sync_inbox: bool,
) -> Any:
    kwargs: dict[str, Any] = {
        "exclude_diary_id": exclude_diary_id,
        "exclude_date": exclude_date,
        "limit": limit,
    }
    try:
        params = inspect.signature(retriever.retrieve).parameters
        if "sync_inbox" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            kwargs["sync_inbox"] = sync_inbox
    except (TypeError, ValueError):
        pass
    return retriever.retrieve(query, **kwargs)


def safe_stream_error_details(prefix: str, exc: Exception) -> tuple[str, str, str]:
    """将思考流/发散/问答中的异常转为对外稳定文案、诊断关联 ID 与结构化错误码，绝不泄露堆栈或正文。"""
    cid = str(getattr(exc, "correlation_id", None) or f"ts-{uuid.uuid4().hex[:8]}")
    raw_code = getattr(exc, "code", None)
    name = type(exc).__name__
    logger.warning(
        "thinking_stream_error correlation_id=%s error_type=%s code=%s",
        cid,
        name,
        raw_code or "unknown",
    )
    if raw_code == "timeout" or "Timeout" in name:
        reason = "模型响应超时，请稍后重试"
        code = "timeout"
    elif raw_code == "provider_not_configured":
        reason = "未配置可用模型端点，请检查模型设置"
        code = "provider_not_configured"
    elif raw_code == "output_truncated":
        reason = "模型输出被长度截断，请重试"
        code = "output_truncated"
    elif raw_code == "invalid_json":
        reason = "模型返回格式异常，请重试"
        code = "invalid_json"
    elif "Connect" in name or raw_code == "network_error":
        reason = "无法连接模型服务，请检查服务状态"
        code = "network_error"
    elif isinstance(raw_code, str) and raw_code.startswith("http_"):
        reason = f"模型服务返回 {raw_code.upper().replace('_', ' ')}"
        code = raw_code
    else:
        reason = "请检查模型服务状态后重试"
        code = str(raw_code) if isinstance(raw_code, str) and raw_code.strip() else "model_error"
    return f"{prefix}：{reason}（ref={cid}）", cid, code


def safe_stream_error_message(prefix: str, exc: Exception) -> str:
    """兼容旧调用方：仅返回脱敏文案。"""
    message, _cid, _code = safe_stream_error_details(prefix, exc)
    return message


def _evidence_signature(raw_ev: Any) -> tuple[str, str, str, str, str, str]:
    if not isinstance(raw_ev, dict):
        return ("", "", "", "", "", "")
    start = raw_ev.get("start")
    end = raw_ev.get("end")
    return (
        str(start) if type(start) is int else "",
        str(end) if type(end) is int else "",
        str(raw_ev.get("quote") or ""),
        str(raw_ev.get("source_type") or ""),
        str(raw_ev.get("source_id") or ""),
        str(raw_ev.get("chunk_id") or ""),
    )


def graph_structure_signature(
    graph: dict[str, Any],
) -> tuple[tuple[tuple[str, ...], ...], tuple[tuple[str, str], ...]]:
    """提取图谱节点属性、证据偏移与边集合签名，用于检测本地剪枝、偏移平移、盲点转正或字段编辑产生的实质变更。"""
    state = normalize_graph_state(graph)
    node_sigs = tuple(
        sorted(
            (
                str(n.get("id") or ""),
                str(n.get("kind") or ""),
                str(n.get("tag") or ""),
                str(n.get("icon") or ""),
                str(n.get("stage") or "committed"),
                str(n.get("dev_status") or ""),
                str(n.get("label") or ""),
                str(n.get("ai_review") or ""),
                str(n.get("latex") or ""),
                *_evidence_signature(n.get("evidence")),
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


def maybe_auto_title_board(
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


async def _never_disconnected() -> bool:
    return False


# ── 阶段 1：本轮输入快照与剪枝准备 ──────────────────────────────────────────


@dataclass(frozen=True)
class _TurnSnapshot:
    initial_graph: dict[str, Any]
    ancestor_chain: list[dict[str, Any]]
    effective_parent_ckpt_id: str | None
    graph_summary: str
    effective_prev_body: str
    sanitized_body: str
    sanitized_prev_body: str
    ambient_meta: dict[str, str]
    deletion: Any
    has_initial_nodes: bool
    answered_ghost_map: dict[str, Any]
    is_unanswered_skeleton_delta: bool
    force_deletion_reconcile: bool
    pure_deletion: bool
    reconcile_candidates: list[dict[str, Any]]
    local_graph_changed: bool
    needs_body_rebuild: bool = False


def _prepare_turn_snapshot(db: Any, body: ThinkingStreamRequest) -> _TurnSnapshot:
    initial_graph = realign_graph_evidence_offsets(
        normalize_graph_state(body.current_graph.to_wire_dict()),
        body.body,
    )
    ancestor_chain = get_ancestor_chain(db, body.parent_ckpt_id, diary_id=body.diary_id)
    effective_parent_ckpt_id = ancestor_chain[-1]["ckpt_id"] if ancestor_chain else None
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
        collect_reconcile_candidate_nodes(
            initial_graph,
            body.body,
            deleted_text=deletion.deleted_text,
        )
        if (has_initial_nodes and (deletion.is_significant or body.pruned_locally))
        else []
    )
    local_graph_changed = body.pruned_locally or (
        bool(ancestor_chain)
        and graph_structure_signature(initial_graph)
        != graph_structure_signature(ancestor_chain[-1].get("graph") or {})
    )
    had_prior_body_context = (
        has_initial_nodes
        or body.pruned_locally
        or force_deletion_reconcile
        or any(has_live_body_cards(ckpt.get("graph")) for ckpt in ancestor_chain)
    )
    needs_body_rebuild = had_prior_body_context and needs_body_rebuild_from_live_text(
        sanitized_body, initial_graph
    )
    return _TurnSnapshot(
        initial_graph=initial_graph,
        ancestor_chain=ancestor_chain,
        effective_parent_ckpt_id=effective_parent_ckpt_id,
        graph_summary=graph_summary,
        effective_prev_body=effective_prev_body,
        sanitized_body=sanitized_body,
        sanitized_prev_body=sanitized_prev_body,
        ambient_meta=ambient_meta,
        deletion=deletion,
        has_initial_nodes=has_initial_nodes,
        answered_ghost_map=answered_ghost_map,
        is_unanswered_skeleton_delta=is_unanswered_skeleton_delta,
        force_deletion_reconcile=force_deletion_reconcile,
        pure_deletion=pure_deletion,
        reconcile_candidates=reconcile_candidates,
        local_graph_changed=local_graph_changed,
        needs_body_rebuild=needs_body_rebuild,
    )


async def _save_pruned_checkpoint(
    db: Any,
    body: ThinkingStreamRequest,
    snap: _TurnSnapshot,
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
    is_disconnected: Callable[[], Awaitable[bool]] = _never_disconnected,
) -> dict[str, Any] | None:
    if not body.auto_checkpoint or len(graph_to_save["nodes"]) == 0:
        return None
    if snap.ancestor_chain and not body.refresh_profile:
        profile_snap = str(snap.ancestor_chain[0].get("profile_snapshot") or "").strip()
    else:
        profile_snap = await asyncio.to_thread(compile_personal_profile_block, db)
    if await is_disconnected():
        return None
    try:
        return create_checkpoint(
            db,
            diary_id=body.diary_id,
            parent_ckpt_id=snap.effective_parent_ckpt_id,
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
                "cache_hit": bool(snap.ancestor_chain),
            },
            profile_snapshot=profile_snap or None,
        )
    except (ThinkingCheckpointError, ThinkingCheckpointNotFound):
        return None


# ── 阶段 2：门控决策与预剪枝 ────────────────────────────────────────────────


async def _evaluate_gate_and_pre_reconcile(
    engine: ThinkingEngineBundle,
    body: ThinkingStreamRequest,
    snap: _TurnSnapshot,
) -> tuple[GateDecision, ReconcileDecisionResult | None, bool]:
    gate_enabled = bool(getattr(engine.gate_client, "enabled", True))
    reconcile_fn = getattr(engine.gate_client, "reconcile_deletion_candidates", None)
    pre_reconcile_result: ReconcileDecisionResult | None = None

    if snap.force_deletion_reconcile and not snap.pure_deletion and snap.reconcile_candidates and callable(reconcile_fn):
        gate, pre_reconcile_result = await asyncio.gather(
            engine.gate_client.evaluate_turn(
                body=snap.sanitized_body,
                prev_body=snap.sanitized_prev_body,
                graph_summary=snap.graph_summary,
            ),
            reconcile_fn(
                body=snap.sanitized_body,
                deleted_text=snap.deletion.deleted_text,
                candidates=snap.reconcile_candidates,
            ),
        )
    else:
        gate = await engine.gate_client.evaluate_turn(
            body=snap.sanitized_body,
            prev_body=snap.sanitized_prev_body,
            graph_summary=snap.graph_summary,
        )

    if (
        pre_reconcile_result is None
        and snap.force_deletion_reconcile
        and not snap.pure_deletion
        and snap.reconcile_candidates
        and not gate_enabled
    ):
        lexical_ids = reconcile_deletion_lexical(
            snap.initial_graph,
            raw_text=snap.sanitized_body,
            deleted_text=snap.deletion.deleted_text,
            candidates=snap.reconcile_candidates,
        )
        if lexical_ids:
            pre_reconcile_result = ReconcileDecisionResult(
                remove_node_ids=lexical_ids,
                reconcile_ms=0.0,
                checked_count=len(snap.reconcile_candidates),
                source="mock_lexical",
            )

    trailing_incomplete = is_incomplete_trailing_clause(snap.sanitized_prev_body, snap.sanitized_body)
    if snap.force_deletion_reconcile and not gate.should_update:
        gate = GateDecision(
            should_update=True,
            thinking_move=gate.thinking_move,
            complexity=gate.complexity,
            label_mass=gate.label_mass,
            need_rag=False if snap.pure_deletion else gate.need_rag,
            profile=gate.profile,
            gate_ms=gate.gate_ms,
            fallback=gate.fallback,
            entry_mode=gate.entry_mode,
            topology=gate.resolved_topology,
            topology_source=gate.topology_source,
        )
    elif not snap.force_deletion_reconcile and (trailing_incomplete or snap.is_unanswered_skeleton_delta):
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
    elif (snap.answered_ghost_map or snap.needs_body_rebuild) and not gate.should_update:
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
    elif (
        gate.resolved_topology == "tradeoff_decision"
        and gate.topology_source == "sglang_gate"
        and not any(n.get("kind") == "option" for n in snap.initial_graph["nodes"])
        and not has_tradeoff_decision_signal(snap.sanitized_body)
    ):
        delta_for_topo = compute_text_delta(snap.sanitized_prev_body, snap.sanitized_body)
        fallback_topo = _resolve_topology_heuristic(
            snap.sanitized_body,
            delta_for_topo,
            prev_body=snap.sanitized_prev_body,
        )
        if fallback_topo == "tradeoff_decision":
            fallback_topo = "free_reflection"
        gate = GateDecision(
            should_update=gate.should_update,
            thinking_move=gate.thinking_move,
            complexity=gate.complexity,
            label_mass=gate.label_mass,
            need_rag=gate.need_rag,
            profile=gate.profile,
            gate_ms=gate.gate_ms,
            fallback=gate.fallback,
            entry_mode=topology_to_entry_mode(fallback_topo),
            topology=fallback_topo,
            topology_source="structural_heuristic",
        )
    return gate, pre_reconcile_result, trailing_incomplete


# ── 阶段 3 & 4：共用操作处理器与图谱状态跟踪 ────────────────────────────────


def _initial_fallback_node_id(initial_graph: dict[str, Any]) -> str | None:
    return (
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


def _has_verbatim_body_evidence(node: dict[str, Any], raw_body: str) -> bool:
    """判断正文节点是否仍持有与当前正文逐字精确匹配的 evidence 切片（防删改他格时误删未改动格卡片）。"""
    if not raw_body or node.get("kind") == "ghost_question":
        return False
    ev = node.get("evidence")
    if not isinstance(ev, dict) or ev.get("source_type") in ("inbox_doc", "node_note"):
        return False
    quote = ev.get("quote")
    start = ev.get("start")
    end = ev.get("end")
    return (
        isinstance(quote, str)
        and bool(quote.strip())
        and type(start) is int
        and type(end) is int
        and 0 <= start < end <= len(raw_body)
        and raw_body[start:end] == quote
    )


def _can_reconcile_remove_node(
    target_node: dict[str, Any] | None,
    raw_body: str,
    graph: dict[str, Any] | None = None,
) -> bool:
    """删减对账唯一删卡守卫：严禁移除非正文来源节点、仍承接非文献源受保护子节点的祖先或仍持有逐字匹配正文证据的节点。"""
    if target_node is None or is_non_body_origin_node(target_node) or _has_verbatim_body_evidence(target_node, raw_body):
        return False
    target_id = str(target_node.get("id") or "")
    if target_id and graph is not None and target_id in collect_protected_ancestor_ids(graph):
        return False
    return True


@dataclass
class _StreamTurnState:
    working_graph: dict[str, Any]
    coalescer: ClauseContinuationCoalescer
    answered_ghost_map: dict[str, Any]
    raw_body: str
    fallback_node_id: str | None
    collision_guard: DisjointNodeCollisionGuard | None = None
    dropped_ghost_ids: set[str] = field(default_factory=set)
    redirected_child_to_ghost: dict[str, str] = field(default_factory=dict)
    dropped_incomplete_ids: set[str] = field(default_factory=set)
    dropped_incomplete_parents: dict[str, str | None] = field(default_factory=dict)
    dropped_hallucinated_ids: set[str] = field(default_factory=set)
    dropped_hallucinated_parents: dict[str, str | None] = field(default_factory=dict)
    reparented_option_children: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    merged_conclusion_aliases: dict[str, str] = field(default_factory=dict)
    pending_ungrounded_ops: list[tuple[dict[str, Any], float]] = field(default_factory=list)
    pending_ungrounded_ids: set[str] = field(default_factory=set)
    flushed_pending_ops: list[tuple[dict[str, Any], float]] = field(default_factory=list)
    has_grounded_body_op: bool = False
    dropped_ungrounded_count: int = 0
    claimed_formula_spans: set[tuple[int, int]] = field(default_factory=set)
    ops_count: int = 0
    latest_tps: float = 0.0
    upserted_quotes: list[str] = field(default_factory=list)
    upserted_parent_ids: set[str] = field(default_factory=set)
    turn_issue_node_id: str | None = None
    turn_solid_node_id: str | None = None
    model_removed_any: bool = False
    stream_active_topic: str | None = None

    def resolve_rag_target_node_id(self) -> str | None:
        alive_ids = {str(n["id"]) for n in self.working_graph["nodes"] if n.get("id")}
        for candidate in (self.turn_issue_node_id, self.turn_solid_node_id, self.fallback_node_id):
            if candidate and (not alive_ids or candidate in alive_ids):
                return candidate
        for node in reversed(self.working_graph["nodes"]):
            if node.get("id") and node.get("kind") != "ghost_question":
                return str(node["id"])
        if self.working_graph["nodes"] and self.working_graph["nodes"][0].get("id"):
            return str(self.working_graph["nodes"][0]["id"])
        return None

    def record_direct_op(self, op: dict[str, Any], *, tok_per_sec: float = 0.0) -> None:
        self.working_graph = apply_graph_op(self.working_graph, op)
        self.ops_count += 1
        if tok_per_sec > 0.0:
            self.latest_tps = tok_per_sec
        if op.get("op") == "upsert_node" and op.get("id"):
            op_id = str(op["id"])
            if op.get("parent_id"):
                self.upserted_parent_ids.add(str(op["parent_id"]))
            ev_obj = op.get("evidence")
            if isinstance(ev_obj, dict) and isinstance(ev_obj.get("quote"), str) and ev_obj["quote"].strip():
                self.upserted_quotes.append(ev_obj["quote"].strip())
                if (
                    op.get("kind") == "formula"
                    and type(ev_obj.get("start")) is int
                    and type(ev_obj.get("end")) is int
                ):
                    ev_s, ev_e = ev_obj["start"], ev_obj["end"]
                    for cand in extract_explicit_formula_candidates(self.raw_body):
                        cs, ce = cand["span"]
                        if max(ev_s, cs) < min(ev_e, ce):
                            self.claimed_formula_spans.add(cand["span"])
            if op.get("kind") == "issue":
                self.turn_issue_node_id = op_id
                self.upserted_parent_ids.add(op_id)
            elif op.get("kind") != "ghost_question" and self.turn_solid_node_id is None:
                self.turn_solid_node_id = op_id
            if self.fallback_node_id is None:
                self.fallback_node_id = op_id

    def _completes_existing_incomplete_fragment(self, ev: Any) -> bool:
        if not isinstance(ev, dict):
            return False
        start = ev.get("start")
        end = ev.get("end")
        if type(start) is not int or type(end) is not int or start >= end:
            return False
        for node in self.working_graph.get("nodes") or []:
            if node.get("kind") == "ghost_question" or is_non_body_origin_node(node):
                continue
            p_ev = node.get("evidence")
            if not isinstance(p_ev, dict):
                continue
            p_start = p_ev.get("start")
            p_end = p_ev.get("end")
            p_quote = p_ev.get("quote")
            if (
                type(p_start) is int
                and type(p_end) is int
                and isinstance(p_quote, str)
                and p_end <= start <= p_end + 2
                and is_incomplete_stream_node_evidence(self.raw_body, p_ev)
            ):
                merged_ev = {
                    "start": p_start,
                    "end": max(p_end, end),
                    "quote": self.raw_body[p_start : max(p_end, end)],
                }
                if not is_incomplete_stream_node_evidence(self.raw_body, merged_ev):
                    return True
        return False

    def _should_drop_incomplete_node_op(self, op: dict[str, Any], target_node: dict[str, Any] | None) -> bool:
        if op.get("kind") == "ghost_question" or is_non_body_origin_node(op):
            return False
        if target_node is not None and is_non_body_origin_node(target_node):
            return False
        ev = op.get("evidence")
        if not is_incomplete_stream_node_evidence(self.raw_body, ev):
            return False
        if target_node is None and self._completes_existing_incomplete_fragment(ev):
            return False
        return True

    def _filter_incomplete_stream_op(self, op: dict[str, Any]) -> dict[str, Any] | None:
        op_kind = op.get("op")
        if op_kind == "upsert_edge":
            src_id = str(op.get("from") or "")
            dst_id = str(op.get("to") or "")
            if (
                src_id in self.dropped_incomplete_ids
                or dst_id in self.dropped_incomplete_ids
                or src_id in self.dropped_hallucinated_ids
                or dst_id in self.dropped_hallucinated_ids
            ):
                return None
            return op
        if op_kind != "upsert_node":
            return op
        node_id = str(op.get("id") or "")
        raw_parent = op.get("parent_id")
        if isinstance(raw_parent, str) and raw_parent in self.dropped_incomplete_ids:
            op = {**op, "parent_id": self.dropped_incomplete_parents.get(raw_parent)}
        elif isinstance(raw_parent, str) and raw_parent in self.dropped_hallucinated_ids:
            op = {**op, "parent_id": self.dropped_hallucinated_parents.get(raw_parent)}
        target_node = next(
            (n for n in self.working_graph["nodes"] if str(n.get("id") or "") == node_id),
            None,
        )
        if self._should_drop_incomplete_node_op(op, target_node):
            if target_node is None and node_id:
                self.dropped_incomplete_ids.add(node_id)
                raw_pid = op.get("parent_id")
                self.dropped_incomplete_parents[node_id] = (
                    str(raw_pid) if isinstance(raw_pid, str) and raw_pid.strip() else None
                )
            return None
        return op

    def _record_dropped_node(self, op: dict[str, Any]) -> None:
        node_id = str(op.get("id") or "")
        if not node_id:
            return
        self.dropped_hallucinated_ids.add(node_id)
        raw_pid = op.get("parent_id")
        self.dropped_hallucinated_parents[node_id] = (
            str(raw_pid) if isinstance(raw_pid, str) and raw_pid.strip() else None
        )

    def _valid_body_evidence_span(self, node: dict[str, Any]) -> tuple[int, int, str] | None:
        ev = node.get("evidence")
        if not isinstance(ev, dict) or ev.get("source_type") in ("inbox_doc", "node_note"):
            return None
        start = ev.get("start")
        end = ev.get("end")
        quote = ev.get("quote")
        if (
            type(start) is int
            and type(end) is int
            and isinstance(quote, str)
            and bool(quote.strip())
            and 0 <= start < end <= len(self.raw_body)
            and self.raw_body[start:end] == quote
        ):
            return (start, end, quote)
        return None

    def _guard_cross_paragraph_option_parent(self, op: dict[str, Any]) -> dict[str, Any]:
        """防止模型把前段落的风险/验证卡错挂到后段落才引入的另一竞争 option 上。"""
        op_kind = op.get("op")
        if op_kind == "upsert_edge":
            src_id = str(op.get("from") or "")
            dst_id = str(op.get("to") or "")
            remap = self.reparented_option_children.get(dst_id)
            if remap and src_id == remap[0] and op.get("edge_kind") != "reference_link":
                target_parent = remap[1]
                if target_parent is None:
                    return None
                edge_id = str(op.get("id") or "")
                next_edge_id = (
                    f"e_{target_parent}_{dst_id}"[:MAX_EDGE_ID_CHARS]
                    if not edge_id or edge_id == f"e_{src_id}_{dst_id}"
                    else edge_id
                )
                return {**op, "id": next_edge_id, "from": target_parent}
            return op
        if op_kind != "upsert_node":
            return op
        if op.get("kind") not in ("pro", "con", "fact") or is_non_body_origin_node(op):
            return op
        raw_parent = op.get("parent_id")
        if not isinstance(raw_parent, str) or not raw_parent.strip():
            return op
        parent_id = raw_parent.strip()
        node_id = str(op.get("id") or "")
        nodes = self.working_graph.get("nodes") or []
        parent_node = next((n for n in nodes if str(n.get("id") or "") == parent_id), None)
        if (
            parent_node is None
            or parent_node.get("kind") != "option"
            or is_non_body_origin_node(parent_node)
        ):
            return op
        child_span = self._valid_body_evidence_span(op)
        parent_span = self._valid_body_evidence_span(parent_node)
        if child_span is None or parent_span is None:
            return op
        child_para = locate_paragraph_index(self.raw_body, child_span[0], child_span[1])
        parent_para = locate_paragraph_index(self.raw_body, parent_span[0], parent_span[1])
        if child_para is None or parent_para is None or parent_para <= child_para:
            return op

        grandparent_id = parent_node.get("parent_id")
        same_para_options: list[dict[str, Any]] = []
        for cand in nodes:
            cid = str(cand.get("id") or "")
            if (
                not cid
                or cid == parent_id
                or cand.get("kind") != "option"
                or is_non_body_origin_node(cand)
                or cand.get("parent_id") != grandparent_id
            ):
                continue
            cand_span = self._valid_body_evidence_span(cand)
            if cand_span is None:
                continue
            if locate_paragraph_index(self.raw_body, cand_span[0], cand_span[1]) == child_para:
                same_para_options.append(cand)
        if len(same_para_options) != 1:
            return op

        target_opt = same_para_options[0]
        target_id = str(target_opt.get("id") or "")
        unique_ascii, unique_cjk = extract_distinctive_option_tokens(
            str(parent_node.get("label") or ""),
            str(target_opt.get("label") or ""),
        )
        if node_has_distinctive_option_mention(op, child_span[2], unique_ascii, unique_cjk):
            return op

        if node_id:
            self.reparented_option_children[node_id] = (parent_id, target_id)
        return {**op, "parent_id": target_id}

    def _guard_overturned_option_con_parent(self, op: dict[str, Any]) -> dict[str, Any]:
        """防止同段推翻改写时模型把已否决旧方案的缺陷 con 错挂在保留/采纳的新方案 option 下。"""
        if op.get("op") != "upsert_node":
            return op
        resolved = resolve_overturned_option_con_reparent(op, self.working_graph, self.raw_body)
        if resolved is None:
            return op
        target_id, moved_to_issue = resolved
        old_parent = str(op.get("parent_id") or "")
        node_id = str(op.get("id") or "")
        if node_id and old_parent:
            self.reparented_option_children[node_id] = (old_parent, target_id)
        next_op = {**op, "parent_id": target_id}
        if moved_to_issue:
            cur_tag = str(op.get("tag") or "").strip()
            if not cur_tag or _GENERIC_CON_RISK_TAG_RE.search(cur_tag):
                next_op["tag"] = "推翻原因"
                next_op["icon"] = "↩️"
        return next_op

    def _guard_rejected_option_conclusion_parent(self, op: dict[str, Any]) -> dict[str, Any]:
        """防止模型把未推翻的胜出/改判 conclusion 重挂到「已否决」option 名下。"""
        if op.get("op") != "upsert_node":
            return op
        needs_reparent, target_parent_id = resolve_rejected_option_conclusion_reparent(
            op, self.working_graph, self.raw_body
        )
        if not needs_reparent:
            return op
        old_parent = str(op.get("parent_id") or "")
        node_id = str(op.get("id") or "")
        if node_id and old_parent:
            self.reparented_option_children[node_id] = (old_parent, target_parent_id)
        return {**op, "parent_id": target_parent_id}

    @staticmethod
    def _strip_arg_filler(text: str) -> str:
        """剥离 pro/con 标题中的通用情态词与风险后缀，用于检测同父同极性近义重复。"""
        norm = _normalize_topic_key(text)
        if not norm:
            return ""
        return _ARG_FILLER_RE.sub("", norm)

    @classmethod
    def _is_synonymous_arg_label(cls, label_a: str, label_b: str) -> bool:
        norm_a = _normalize_topic_key(label_a)
        norm_b = _normalize_topic_key(label_b)
        if not norm_a or not norm_b:
            return False
        if norm_a == norm_b:
            return True
        stem_a = cls._strip_arg_filler(label_a)
        stem_b = cls._strip_arg_filler(label_b)
        if len(stem_a) >= 2 and len(stem_b) >= 2:
            if stem_a == stem_b:
                return True
            bigrams_a = {stem_a[i : i + 2] for i in range(len(stem_a) - 1)}
            bigrams_b = {stem_b[i : i + 2] for i in range(len(stem_b) - 1)}
            shared = bigrams_a & bigrams_b
            min_size = min(len(bigrams_a), len(bigrams_b))
            if len(shared) >= 2 and min_size > 0 and (len(shared) / min_size) >= 0.75:
                return True
        return False

    def _guard_duplicate_or_ungrounded_decision_op(
        self,
        op: dict[str, Any],
        *,
        is_deletion_reconcile: bool,
    ) -> dict[str, Any] | None:
        """拦截无严格正文 evidence 或与已有节点重复的新增正文 option/conclusion/pro/con 卡，并对跨格同名 conclusion 复用原 ID。"""
        op_type = op.get("op")
        if op_type == "upsert_edge" and self.merged_conclusion_aliases:
            src_id = str(op.get("from") or "")
            dst_id = str(op.get("to") or "")
            mapped_src = self.merged_conclusion_aliases.get(src_id, src_id)
            mapped_dst = self.merged_conclusion_aliases.get(dst_id, dst_id)
            if mapped_src != src_id or mapped_dst != dst_id:
                if mapped_src == mapped_dst:
                    return None
                edge_id = str(op.get("id") or "")
                next_edge_id = (
                    f"e_{mapped_src}_{mapped_dst}"[:MAX_EDGE_ID_CHARS]
                    if not edge_id or edge_id == f"e_{src_id}_{dst_id}"
                    else edge_id
                )
                return {**op, "id": next_edge_id, "from": mapped_src, "to": mapped_dst}
            return op
        if op_type != "upsert_node" or is_deletion_reconcile:
            return op
        raw_parent = op.get("parent_id")
        if isinstance(raw_parent, str) and raw_parent in self.merged_conclusion_aliases:
            op = {**op, "parent_id": self.merged_conclusion_aliases[raw_parent]}
        op_kind = op.get("kind")
        if op_kind not in ("option", "conclusion", "pro", "con") or is_non_body_origin_node(op):
            return op
        node_id = str(op.get("id") or "")
        if any(str(n.get("id") or "") == node_id for n in self.working_graph["nodes"]):
            return op

        ev = op.get("evidence")
        start = ev.get("start") if isinstance(ev, dict) else None
        end = ev.get("end") if isinstance(ev, dict) else None
        quote = ev.get("quote") if isinstance(ev, dict) else None
        has_valid_body_ev = (
            type(start) is int
            and type(end) is int
            and isinstance(quote, str)
            and bool(quote.strip())
            and 0 <= start < end <= len(self.raw_body)
            and self.raw_body[start:end] == quote
        )
        if not has_valid_body_ev:
            self._record_dropped_node(op)
            return None

        op_parent = op.get("parent_id")
        op_label = str(op.get("label") or "")
        norm_op_label = _normalize_topic_key(op_label)
        if op_kind in ("pro", "con"):
            for prev in self.working_graph["nodes"]:
                if prev.get("kind") != op_kind or is_non_body_origin_node(prev):
                    continue
                if prev.get("parent_id") != op_parent:
                    continue
                if self._is_synonymous_arg_label(str(prev.get("label") or ""), op_label):
                    self._record_dropped_node(op)
                    return None
            return op

        if op_kind == "conclusion" and is_ungrounded_candidate_conclusion(
            op,
            self.raw_body,
            self.working_graph["nodes"],
        ):
            self._record_dropped_node(op)
            return None

        cell_spans = _split_cell_spans(self.raw_body)
        covering_cell = _find_cell_span_covering(cell_spans, start, end)
        cell_text = (
            self.raw_body[covering_cell[0] : covering_cell[1]]
            if covering_cell is not None
            else self.raw_body
        )
        is_reversal_cell = bool(_REVERSAL_CELL_RE.search(cell_text))

        new_len = end - start
        for prev in self.working_graph["nodes"]:
            prev_kind = prev.get("kind")
            if prev_kind not in ("option", "conclusion") or is_non_body_origin_node(prev):
                continue
            if prev.get("parent_id") != op_parent:
                continue
            same_label = (
                bool(norm_op_label)
                and _normalize_topic_key(str(prev.get("label") or "")) == norm_op_label
            )
            p_ev = prev.get("evidence")
            ps = p_ev.get("start") if isinstance(p_ev, dict) else None
            pe = p_ev.get("end") if isinstance(p_ev, dict) else None
            p_quote = p_ev.get("quote") if isinstance(p_ev, dict) else None
            valid_prev_span = (
                type(ps) is int
                and type(pe) is int
                and isinstance(p_quote, str)
                and (0 <= ps < pe <= len(self.raw_body))
            )
            overlap = max(0, min(end, pe) - max(start, ps)) if valid_prev_span else 0
            if overlap > 0 and valid_prev_span:
                min_len = min(new_len, pe - ps)
                if same_label and (overlap / new_len) >= 0.8:
                    self._record_dropped_node(op)
                    return None
                if (
                    op_kind == "conclusion"
                    and prev_kind == "conclusion"
                    and not is_incomplete_clause_text(p_quote)
                    and min_len > 0
                    and (overlap / min_len) >= 0.5
                    and (overlap / new_len) >= 0.8
                ):
                    self._record_dropped_node(op)
                    return None
            # 跨格同父逐字同名 conclusion 推进：复用既有结论卡 ID 原位更新，避免并排生成双结论卡
            if (
                op_kind == "conclusion"
                and prev_kind == "conclusion"
                and same_label
                and len(norm_op_label) >= 3
                and str(prev.get("tag") or "") != "已被推翻"
                and not is_reversal_cell
            ):
                prev_id = str(prev.get("id") or "")
                if prev_id:
                    if node_id and node_id != prev_id:
                        self.merged_conclusion_aliases[node_id] = prev_id
                    prev_review = str(prev.get("ai_review") or "").strip()
                    merged_op = {**op, "id": prev_id}
                    if not str(op.get("ai_review") or "").strip() and prev_review:
                        merged_op["ai_review"] = prev_review
                    return merged_op
        return op

    def _flush_pending_nodes_to_buffer(self) -> None:
        if not self.pending_ungrounded_ops:
            return
        remaining_edges: list[tuple[dict[str, Any], float]] = []
        for p_op, p_tps in self.pending_ungrounded_ops:
            if p_op.get("op") == "upsert_node":
                self.record_direct_op(p_op, tok_per_sec=p_tps)
                self.flushed_pending_ops.append((p_op, p_tps))
            else:
                remaining_edges.append((p_op, p_tps))
        self.pending_ungrounded_ops = remaining_edges
        self.pending_ungrounded_ids = set()

    def drain_flushed_pending_ops(self) -> list[tuple[dict[str, Any], float]]:
        if not self.flushed_pending_ops:
            return []
        flushed = self.flushed_pending_ops
        self.flushed_pending_ops = []
        return flushed

    def _guard_hallucinated_op(
        self,
        op: dict[str, Any],
        *,
        tok_per_sec: float,
        is_deletion_reconcile: bool,
        example_rewritten: bool = False,
    ) -> tuple[dict[str, Any] | None, bool]:
        """拦截示例复读卡并暂存无依据新正文卡或范例改写卡；返回 (可立即发送的 op 或 None, 是否已暂存待收尾判定)。"""
        op_kind = op.get("op")
        if op_kind == "upsert_edge":
            src_id = str(op.get("from") or "")
            dst_id = str(op.get("to") or "")
            if src_id in self.dropped_hallucinated_ids or dst_id in self.dropped_hallucinated_ids:
                return None, False
            if (
                not self.has_grounded_body_op
                and (src_id in self.pending_ungrounded_ids or dst_id in self.pending_ungrounded_ids)
            ):
                self.pending_ungrounded_ops.append((op, tok_per_sec))
                return None, True
            alive_ids = {str(n.get("id") or "") for n in self.working_graph["nodes"] if n.get("id")}
            if src_id not in alive_ids or dst_id not in alive_ids:
                self.dropped_ungrounded_count += 1
                return None, False
            return op, False
        if op_kind != "upsert_node":
            return op, False

        node_id = str(op.get("id") or "")
        target_node = next(
            (n for n in self.working_graph["nodes"] if str(n.get("id") or "") == node_id),
            None,
        )
        raw_parent = op.get("parent_id")
        if isinstance(raw_parent, str) and raw_parent in self.dropped_hallucinated_ids:
            op = {**op, "parent_id": self.dropped_hallucinated_parents.get(raw_parent)}

        ev = op.get("evidence")
        has_valid_ev = isinstance(ev, dict) and bool(str(ev.get("quote") or "").strip())
        is_rewritten_example = example_rewritten
        if is_hallucinated_prompt_example_node(op, self.raw_body):
            if not has_valid_ev:
                if node_id:
                    self.dropped_hallucinated_ids.add(node_id)
                    raw_pid = op.get("parent_id")
                    self.dropped_hallucinated_parents[node_id] = (
                        str(raw_pid) if isinstance(raw_pid, str) and raw_pid.strip() else None
                    )
                return None, False
            op = {
                **op,
                "label": sanitize_hallucinated_prompt_example_label(
                    str(op.get("label") or ""),
                    self.raw_body,
                    str(ev.get("quote") or ""),  # type: ignore[union-attr]
                ),
            }
            is_rewritten_example = True

        is_body_solid = op.get("kind") != "ghost_question" and not is_non_body_origin_node(op)
        if is_body_solid:
            if not is_rewritten_example and (
                has_valid_ev or is_body_label_grounded_in_text(str(op.get("label") or ""), self.raw_body)
            ):
                if not self.has_grounded_body_op:
                    self.has_grounded_body_op = True
                    self._flush_pending_nodes_to_buffer()
            elif not is_deletion_reconcile and target_node is None and not self.has_grounded_body_op:
                self.pending_ungrounded_ops.append((op, tok_per_sec))
                if node_id:
                    self.pending_ungrounded_ids.add(node_id)
                return None, True
        return op, False

    def finalize_pending_ungrounded(self) -> list[tuple[dict[str, Any], float]]:
        """流结束后裁决暂存的无依据/范例改写新正文卡：整轮零依据且成批（>=2 张）时整组拦截，否则按顺序放行。"""
        if not self.pending_ungrounded_ops:
            return []
        pending = self.pending_ungrounded_ops
        self.pending_ungrounded_ops = []
        self.pending_ungrounded_ids = set()
        pending_node_count = sum(1 for op, _tps in pending if op.get("op") == "upsert_node")
        if not self.has_grounded_body_op and pending_node_count >= 2:
            self.dropped_ungrounded_count += pending_node_count
            return []
        flushed: list[tuple[dict[str, Any], float]] = []
        for op, tps in pending:
            if op.get("op") == "upsert_edge":
                alive_ids = {str(n.get("id") or "") for n in self.working_graph["nodes"] if n.get("id")}
                if str(op.get("from") or "") not in alive_ids or str(op.get("to") or "") not in alive_ids:
                    self.dropped_ungrounded_count += 1
                    continue
            self.record_direct_op(op, tok_per_sec=tps)
            flushed.append((op, tps))
        return flushed

    def process_model_op(
        self,
        raw_op: dict[str, Any],
        *,
        tok_per_sec: float,
        allow_remove: bool,
        allow_node_input_review: bool,
        stream_client: Any,
        is_deletion_reconcile: bool = False,
        example_rewritten: bool = False,
    ) -> dict[str, Any] | None:
        """首轮生成与修补重试流共用的操作校验、归并、保护与应用逻辑。"""
        if self.collision_guard is not None:
            guarded = self.collision_guard.process(raw_op, self.working_graph)
            if guarded is None:
                return None
            raw_op = guarded
        pre_filtered = self._filter_incomplete_stream_op(raw_op)
        if pre_filtered is None:
            return None
        reparent_guarded = self._guard_cross_paragraph_option_parent(pre_filtered)
        if reparent_guarded is None:
            return None
        reparent_guarded = self._guard_overturned_option_con_parent(reparent_guarded)
        reparent_guarded = self._guard_rejected_option_conclusion_parent(reparent_guarded)
        reparent_guarded = trim_sibling_option_evidence_against_existing(
            reparent_guarded,
            self.working_graph,
            self.raw_body,
        )
        decision_guarded = self._guard_duplicate_or_ungrounded_decision_op(
            reparent_guarded,
            is_deletion_reconcile=is_deletion_reconcile,
        )
        if decision_guarded is None:
            return None
        op = self.coalescer.process(decision_guarded, self.working_graph)
        if op is None:
            return None
        op = route_stream_op_for_answered_ghosts(
            op,
            raw_text=self.raw_body,
            working_graph=self.working_graph,
            answered_ghosts=self.answered_ghost_map,
            dropped_ghost_ids=self.dropped_ghost_ids,
            redirected_child_to_ghost=self.redirected_child_to_ghost,
        )
        if op is None:
            return None
        if op.get("op") == "upsert_node":
            op_kind = op.get("kind")
            op_tag = str(op.get("tag") or "")
            op_icon = str(op.get("icon") or "")
            op_ev = op.get("evidence") if isinstance(op.get("evidence"), dict) else None
            op_latex_str = str(op.get("latex") or "").strip()
            needs_symbol_upgrade = op_kind == "formula" and bool(op_latex_str) and _is_trivial_symbol_latex(op_latex_str)
            needs_formula_recovery = (
                (op_kind == "formula" and not op_latex_str)
                or needs_symbol_upgrade
                or should_attempt_fact_formula_promotion(
                    kind=op_kind,
                    origin=op.get("origin"),
                    tag=op_tag,
                    icon=op_icon,
                    label=op.get("label"),
                    latex=op.get("latex"),
                    evidence=op_ev,
                )
            )
            if needs_formula_recovery:
                allow_single = op_icon == "∑" or any(
                    tok in op_tag for tok in ("公式", "推导", "不等式", "方程", "表达式")
                )
                recovered_latex, recovered_ev, recovered_span = recover_formula_fields_from_body(
                    str(op.get("label") or ""),
                    self.raw_body,
                    evidence=op_ev,
                    claimed_spans=self.claimed_formula_spans,
                    allow_single_fallback=(False if needs_symbol_upgrade else allow_single),
                    symbol_hint=(op_latex_str if needs_symbol_upgrade else ""),
                )
                if recovered_latex:
                    ev_covers = (
                        isinstance(op_ev, dict)
                        and recovered_span is not None
                        and type(op_ev.get("start")) is int
                        and type(op_ev.get("end")) is int
                        and op_ev["start"] <= recovered_span[0]
                        and recovered_span[1] <= op_ev["end"]
                    )
                    op = {
                        **op,
                        "kind": "formula",
                        "latex": recovered_latex,
                        **(
                            {"evidence": recovered_ev}
                            if recovered_ev is not None and (op_ev is None or not ev_covers)
                            else {}
                        ),
                    }
        op = self._filter_incomplete_stream_op(op)
        if op is None:
            return None
        if op.get("op") == "remove_node":
            if not allow_remove:
                return None
            target_id = str(op.get("id") or "")
            target_node = next(
                (n for n in self.working_graph["nodes"] if str(n.get("id") or "") == target_id),
                None,
            )
            if not _can_reconcile_remove_node(target_node, self.raw_body, self.working_graph):
                return None
            self.model_removed_any = True
        elif op.get("op") == "upsert_node":
            target_id = str(op.get("id") or "")
            target_node = next(
                (n for n in self.working_graph["nodes"] if str(n.get("id") or "") == target_id),
                None,
            )
            if target_node is not None:
                if op.get("kind") == "ghost_question" and target_node.get("kind") != "ghost_question":
                    return None
                if allow_node_input_review and target_node.get("origin") == "node_input":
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
                        return None

        guarded_op, deferred = self._guard_hallucinated_op(
            op,
            tok_per_sec=tok_per_sec,
            is_deletion_reconcile=is_deletion_reconcile,
            example_rewritten=example_rewritten,
        )
        if deferred or guarded_op is None:
            return None
        op = guarded_op

        self.latest_tps = tok_per_sec
        if self.stream_active_topic is None:
            raw_topic = getattr(stream_client, "last_active_topic", None)
            if isinstance(raw_topic, str) and raw_topic.strip():
                self.stream_active_topic = raw_topic.strip()
        self.record_direct_op(op, tok_per_sec=tok_per_sec)
        return op


# ── 主思考流入口 ────────────────────────────────────────────────────────────


async def iter_thinking_stream_events(
    db: Any,
    engine: ThinkingEngineBundle,
    body: ThinkingStreamRequest,
    *,
    is_disconnected: Callable[[], Awaitable[bool]] = _never_disconnected,
) -> AsyncIterator[ThinkingEvent]:
    """实时双轨思考图谱核心事件流：先推 0.6B gate，再并发产出 graph_op 与旁路 rag_hint，最后落 Checkpoint。"""
    snap = _prepare_turn_snapshot(db, body)

    # 快路径 0：正文已清空且画布仍有 body 节点 → 确定性 0 模型开销清除全部正文节点并保护非正文节点
    if not snap.sanitized_body.strip() and snap.has_initial_nodes:
        clear_remove_ids = reconcile_deletion_lexical(
            snap.initial_graph,
            raw_text="",
            deleted_text=snap.effective_prev_body,
        )
        working_empty = normalize_graph_state(snap.initial_graph)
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
        protected_empty_ancestors = collect_protected_ancestor_ids(working_empty)
        empty_evidence_cleaned = False
        cleaned_empty_nodes: list[dict[str, Any]] = []
        cleared_note = "来源正文已清空（保留以承接下方子卡片）"
        for node in working_empty["nodes"]:
            updated_node = dict(node)
            ev = updated_node.get("evidence")
            if isinstance(ev, dict) and ev.get("source_type") not in ("inbox_doc", "node_note"):
                updated_node.pop("evidence", None)
                empty_evidence_cleaned = True
            if str(updated_node.get("id") or "") in protected_empty_ancestors:
                prev_note = str(updated_node.get("note") or "").strip()
                if "来源正文已清空" not in prev_note:
                    updated_node["note"] = (
                        f"{prev_note}\n{cleared_note}" if prev_note else cleared_note
                    )[:400]
                    empty_evidence_cleaned = True
            cleaned_empty_nodes.append(updated_node)
        if empty_evidence_cleaned:
            working_empty = {"nodes": cleaned_empty_nodes, "edges": working_empty["edges"]}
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
        yield make_gate_event(empty_gate.to_event_dict(seq=body.seq))
        for op in clear_ops:
            yield make_graph_op_event(seq=body.seq, op=op, tok_per_sec=0.0)
        saved_empty_ckpt: dict[str, Any] | None = None
        if (clear_ops or snap.local_graph_changed or empty_evidence_cleaned) and len(working_empty["nodes"]) > 0:
            saved_empty_ckpt = await _save_pruned_checkpoint(
                db,
                body,
                snap,
                working_empty,
                gate_ms=0.0,
                is_disconnected=is_disconnected,
            )
            if saved_empty_ckpt is not None:
                yield make_checkpoint_event(seq=body.seq, checkpoint=saved_empty_ckpt)
        yield make_done_event(
            seq=body.seq,
            skipped=False,
            ops_count=len(clear_ops),
            completion_reason="completed",
            ckpt_id=saved_empty_ckpt["ckpt_id"] if saved_empty_ckpt else None,
            include_ckpt_id=True,
            tok_per_sec=0.0,
        )
        return

    # 快路径 A0：仅发生空白/换行或纯 Emoji（含 ZWJ 复合序列、旗帜、肤色修饰、键帽 1️⃣）新增且无删减与无待答盲点回答
    # → 零网关与零模型推理，偏移重锚后仍落盘轻量检查点
    if (
        snap.has_initial_nodes
        and snap.effective_prev_body
        and snap.effective_prev_body != body.body
        and not snap.deletion.is_significant
        and not snap.deletion.deleted_text.strip()
        and not snap.answered_ghost_map
        and strip_emoji_and_whitespace(snap.sanitized_body)
        == strip_emoji_and_whitespace(snap.sanitized_prev_body)
    ):
        ws_gate = GateDecision(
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
        yield make_gate_event(ws_gate.to_event_dict(seq=body.seq))
        saved_ws_ckpt: dict[str, Any] | None = None
        if snap.local_graph_changed and len(snap.initial_graph["nodes"]) > 0:
            saved_ws_ckpt = await _save_pruned_checkpoint(
                db,
                body,
                snap,
                snap.initial_graph,
                gate_ms=0.0,
                is_disconnected=is_disconnected,
            )
            if saved_ws_ckpt is not None:
                yield make_checkpoint_event(seq=body.seq, checkpoint=saved_ws_ckpt)
        yield make_done_event(
            seq=body.seq,
            skipped=not snap.local_graph_changed,
            ops_count=0,
            completion_reason="skipped" if not snap.local_graph_changed else "completed",
            ckpt_id=saved_ws_ckpt["ckpt_id"] if saved_ws_ckpt else body.parent_ckpt_id,
            include_ckpt_id=True,
            tok_per_sec=0.0,
        )
        return

    # 快路径 A1：仅新增与既有已建卡思考格逐字完全相同的重复思考格 → 零模型推理与零增量，避免捏造重复 conclusion
    if (
        snap.has_initial_nodes
        and snap.effective_prev_body
        and not snap.deletion.is_significant
        and not snap.answered_ghost_map
        and not body.pruned_locally
        and find_verbatim_duplicate_source_cell(
            snap.sanitized_prev_body,
            snap.sanitized_body,
            snap.initial_graph,
        )
        is not None
    ):
        dup_gate = GateDecision(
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
        yield make_gate_event(dup_gate.to_event_dict(seq=body.seq))
        saved_dup_ckpt: dict[str, Any] | None = None
        if snap.local_graph_changed and len(snap.initial_graph["nodes"]) > 0:
            saved_dup_ckpt = await _save_pruned_checkpoint(
                db,
                body,
                snap,
                snap.initial_graph,
                gate_ms=0.0,
                is_disconnected=is_disconnected,
            )
            if saved_dup_ckpt is not None:
                yield make_checkpoint_event(seq=body.seq, checkpoint=saved_dup_ckpt)
        yield make_done_event(
            seq=body.seq,
            skipped=not snap.local_graph_changed,
            ops_count=0,
            completion_reason="skipped" if not snap.local_graph_changed else "completed",
            ckpt_id=saved_dup_ckpt["ckpt_id"] if saved_dup_ckpt else body.parent_ckpt_id,
            include_ckpt_id=True,
            tok_per_sec=0.0,
        )
        return

    # 快路径 A：纯删减且前端已剪净（剩余 body 卡片全部有有效原文证据，且画布仍有正文卡或正文已无实质内容）→ 0 模型推理，仅落轻量 Checkpoint 防刷新复活
    if (
        (snap.pure_deletion or (body.pruned_locally and not snap.deletion.added_text.strip()))
        and not snap.reconcile_candidates
        and not snap.answered_ghost_map
        and not snap.needs_body_rebuild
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
        yield make_gate_event(fast_gate.to_event_dict(seq=body.seq))
        saved_fast_ckpt: dict[str, Any] | None = None
        if snap.local_graph_changed and len(snap.initial_graph["nodes"]) > 0:
            saved_fast_ckpt = await _save_pruned_checkpoint(
                db,
                body,
                snap,
                snap.initial_graph,
                gate_ms=0.0,
                is_disconnected=is_disconnected,
            )
            if saved_fast_ckpt is not None:
                yield make_checkpoint_event(seq=body.seq, checkpoint=saved_fast_ckpt)
        yield make_done_event(
            seq=body.seq,
            skipped=False,
            ops_count=0,
            completion_reason="completed",
            ckpt_id=saved_fast_ckpt["ckpt_id"] if saved_fast_ckpt else body.parent_ckpt_id,
            include_ckpt_id=True,
            tok_per_sec=0.0,
        )
        return

    # 快路径 B：纯删减且存在无 quote 归纳卡 / 失配卡 → 优先走 :30001 0.6B /v1/decisions 零输出逐卡判别（<30ms）
    gate_enabled = bool(getattr(engine.gate_client, "enabled", True))
    reconcile_fn = getattr(engine.gate_client, "reconcile_deletion_candidates", None)
    if snap.pure_deletion and snap.reconcile_candidates and not snap.answered_ghost_map and not snap.needs_body_rebuild:
        reconcile_res: ReconcileDecisionResult | None = None
        if callable(reconcile_fn):
            reconcile_res = await reconcile_fn(
                body=snap.sanitized_body,
                deleted_text=snap.deletion.deleted_text,
                candidates=snap.reconcile_candidates,
            )
        if reconcile_res is None and not gate_enabled:
            lexical_remove_ids = reconcile_deletion_lexical(
                snap.initial_graph,
                raw_text=snap.sanitized_body,
                deleted_text=snap.deletion.deleted_text,
                candidates=snap.reconcile_candidates,
            )
            reconcile_res = ReconcileDecisionResult(
                remove_node_ids=lexical_remove_ids,
                reconcile_ms=0.0,
                checked_count=len(snap.reconcile_candidates),
                source="mock_lexical",
            )
        if reconcile_res is not None:
            working_fast = normalize_graph_state(snap.initial_graph)
            valid_remove_ops: list[dict[str, Any]] = []
            for rid in reconcile_res.remove_node_ids:
                target_node = next(
                    (n for n in working_fast["nodes"] if str(n.get("id") or "") == rid),
                    None,
                )
                if not _can_reconcile_remove_node(target_node, body.body, working_fast):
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
            yield make_gate_event(fast_gate.to_event_dict(seq=body.seq))
            for op in valid_remove_ops:
                yield make_graph_op_event(seq=body.seq, op=op, tok_per_sec=0.0)
            saved_reconcile_ckpt: dict[str, Any] | None = None
            if (valid_remove_ops or snap.local_graph_changed) and len(working_fast["nodes"]) > 0:
                saved_reconcile_ckpt = await _save_pruned_checkpoint(
                    db,
                    body,
                    snap,
                    working_fast,
                    gate_ms=reconcile_res.reconcile_ms,
                    is_disconnected=is_disconnected,
                )
                if saved_reconcile_ckpt is not None:
                    yield make_checkpoint_event(seq=body.seq, checkpoint=saved_reconcile_ckpt)
            yield make_done_event(
                seq=body.seq,
                skipped=False,
                ops_count=len(valid_remove_ops),
                completion_reason="completed",
                ckpt_id=saved_reconcile_ckpt["ckpt_id"]
                if saved_reconcile_ckpt
                else body.parent_ckpt_id,
                include_ckpt_id=True,
                tok_per_sec=0.0,
            )
            return

    # 路径 C / D：门控决策与预剪枝
    gate, pre_reconcile_result, trailing_incomplete = await _evaluate_gate_and_pre_reconcile(
        engine, body, snap
    )
    yield make_gate_event(gate.to_event_dict(seq=body.seq))

    if not gate.should_update:
        working_skip = normalize_graph_state(snap.initial_graph)
        local_ghost_ops: list[dict[str, Any]] = []
        if snap.answered_ghost_map:
            for pre_op in build_answered_ghost_pre_ops(body.body, working_skip, snap.answered_ghost_map):
                working_skip = apply_graph_op(working_skip, pre_op)
                local_ghost_ops.append(pre_op)
            for fb_op in build_answered_ghost_fallback_child_ops(working_skip, snap.answered_ghost_map):
                working_skip = apply_graph_op(working_skip, fb_op)
                local_ghost_ops.append(fb_op)
            for rev_op in build_missing_conclusion_review_ops(working_skip):
                working_skip = apply_graph_op(working_skip, rev_op)
                local_ghost_ops.append(rev_op)
            for g_op in local_ghost_ops:
                yield make_graph_op_event(seq=body.seq, op=g_op, tok_per_sec=0.0)
        saved_skip_ckpt: dict[str, Any] | None = None
        if (snap.local_graph_changed or (local_ghost_ops and not trailing_incomplete)) and len(working_skip["nodes"]) > 0:
            saved_skip_ckpt = await _save_pruned_checkpoint(
                db,
                body,
                snap,
                working_skip,
                gate_ms=gate.gate_ms,
                thinking_move=gate.thinking_move,
                entry_mode=gate.entry_mode,
                topology=gate.resolved_topology,
                topology_source=gate.topology_source,
                sibling_order=gate.sibling_order,
                effort=gate.profile.effort,
                is_disconnected=is_disconnected,
            )
            if saved_skip_ckpt is not None:
                yield make_checkpoint_event(seq=body.seq, checkpoint=saved_skip_ckpt)
        auto_skip_board_title: str | None = None
        if not snap.pure_deletion and len(working_skip["nodes"]) > 0:
            auto_skip_board_title = maybe_auto_title_board(
                db,
                body.diary_id,
                active_topic=None,
                graph=working_skip,
            )
        skipped_flag = not (snap.local_graph_changed or bool(local_ghost_ops))
        yield make_done_event(
            seq=body.seq,
            skipped=skipped_flag,
            ops_count=len(local_ghost_ops),
            completion_reason="skipped" if skipped_flag else "completed",
            ckpt_id=saved_skip_ckpt["ckpt_id"] if saved_skip_ckpt else None,
            board_title=auto_skip_board_title,
        )
        return

    # 旁路历史 RAG 与上下文检索共享本轮唯一一次收件箱索引同步，避免同轮重复对账
    inbox_synced_once = False
    if gate.need_rag or not snap.pure_deletion:
        try:
            await asyncio.to_thread(CascadeIndexer.sync_inbox_documents, db)
            inbox_synced_once = True
        except Exception as exc:
            logger.debug("thinking_turn_inbox_sync_degraded error=%s", type(exc).__name__)

    sidecar_queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    sidecar_task: asyncio.Task[None] | None = None
    shared_retriever = engine.rag_retriever_factory(db) if (gate.need_rag or not snap.pure_deletion) else None

    async def run_sidecar() -> None:
        try:
            retriever = shared_retriever if shared_retriever is not None else engine.rag_retriever_factory(db)
            candidates = await asyncio.to_thread(
                _call_retriever_retrieve,
                retriever,
                body.body,
                exclude_diary_id=body.diary_id,
                exclude_date=body.diary_date,
                limit=5,
                sync_inbox=not inbox_synced_once,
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
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # 零干扰保证：旁路失败记录匿名诊断并静默收敛，永不中断主思考轨
            logger.debug("sidecar_rag_degraded error=%s", type(exc).__name__)
            return
        finally:
            with suppress(Exception):
                sidecar_queue.put_nowait(None)

    try:
        if gate.need_rag:
            sidecar_task = asyncio.create_task(run_sidecar())

        if snap.ancestor_chain and not body.refresh_profile:
            session_profile_snapshot = str(snap.ancestor_chain[0].get("profile_snapshot") or "").strip()
        else:
            session_profile_snapshot = await asyncio.to_thread(compile_personal_profile_block, db)

        kb_context_blocks: list[dict[str, Any]] = []
        if not snap.pure_deletion:
            kb_query = extract_active_sentence(body.body) or body.body[-320:]
            try:
                embedder_for_kb = resolve_retriever_embedder(shared_retriever)
                memory_svc = MemoryService(db, embedder=embedder_for_kb)
                kb_context_blocks = await asyncio.to_thread(
                    memory_svc.retrieve_kb_context,
                    kb_query,
                    limit=2,
                    sync_inbox=not inbox_synced_once,
                )
            except Exception as exc:
                logger.debug("kb_context_retrieve_degraded error=%s", type(exc).__name__)
                kb_context_blocks = []

        if session_profile_snapshot or kb_context_blocks:
            yield make_context_event(
                seq=body.seq,
                profile_active=bool(session_profile_snapshot),
                active_kb=[
                    {
                        "doc_id": item["doc_id"],
                        "title": item["title"],
                        "heading": item["heading"],
                        "snippet": item["snippet"],
                    }
                    for item in kb_context_blocks
                ],
            )

        edit_focus_range = (
            None
            if snap.needs_body_rebuild
            else compute_edit_focus_range(snap.effective_prev_body, body.body)
        )
        initial_node_ids = {str(n["id"]) for n in snap.initial_graph["nodes"] if n.get("id")}
        turn = _StreamTurnState(
            working_graph=normalize_graph_state(snap.initial_graph),
            coalescer=ClauseContinuationCoalescer(
                body.body,
                protected_node_ids=set(snap.answered_ghost_map.keys()),
            ),
            answered_ghost_map=snap.answered_ghost_map,
            raw_body=body.body,
            fallback_node_id=_initial_fallback_node_id(snap.initial_graph),
            collision_guard=DisjointNodeCollisionGuard(
                body.body,
                edit_focus_range=edit_focus_range,
            ),
        )
        sidecar_finished = sidecar_task is None
        client_disconnected = False

        if snap.answered_ghost_map:
            for pre_ghost_op in build_answered_ghost_pre_ops(body.body, turn.working_graph, snap.answered_ghost_map):
                turn.record_direct_op(pre_ghost_op)
                yield make_graph_op_event(seq=body.seq, op=pre_ghost_op, tok_per_sec=0.0)

        if pre_reconcile_result is not None and pre_reconcile_result.remove_node_ids:
            for rid in pre_reconcile_result.remove_node_ids:
                target_node = next(
                    (n for n in turn.working_graph["nodes"] if str(n.get("id") or "") == rid),
                    None,
                )
                if not _can_reconcile_remove_node(target_node, body.body, turn.working_graph):
                    continue
                pre_op = {"op": "remove_node", "id": rid}
                turn.record_direct_op(pre_op)
                yield make_graph_op_event(seq=body.seq, op=pre_op, tok_per_sec=0.0)

        from .thinking_graph import resolve_default_prefix_segment_size

        effective_chain = [] if (body.refresh_profile or snap.needs_body_rebuild) else snap.ancestor_chain
        stream_allow_remove = snap.force_deletion_reconcile and not snap.needs_body_rebuild
        messages = build_prefix_aligned_messages(
            effective_chain,
            current_body=snap.sanitized_body,
            current_graph=turn.working_graph,
            prev_body="" if snap.needs_body_rebuild else snap.sanitized_prev_body,
            thinking_move=gate.thinking_move,
            entry_mode=gate.entry_mode,
            topology=gate.resolved_topology,
            deleted_text=snap.deletion.deleted_text if stream_allow_remove else "",
            profile_snapshot=session_profile_snapshot,
            kb_context_blocks=kb_context_blocks,
            ambient_meta=snap.ambient_meta or None,
            segment_size=resolve_default_prefix_segment_size(),
            rebuild_from_live_body=snap.needs_body_rebuild,
        )

        from .routing_dataset import retract_recent_noise_prune_cases, sanitize_generator_model

        raw_stream_model = getattr(engine.stream_client, "model", None)
        stream_generator_model = (
            sanitize_generator_model(raw_stream_model)
            if isinstance(raw_stream_model, str) and raw_stream_model.strip()
            else ("mock" if isinstance(engine.stream_client, MockThinkingEngine) else None)
        )

        # 阶段 4：主思考流操作消费
        try:
            async for raw_op, tok_per_sec in engine.stream_client.stream_graph_ops(
                messages=messages,
                profile=gate.profile,
                raw_text=body.body,
                current_graph=turn.working_graph,
                allow_remove=stream_allow_remove,
            ):
                if await is_disconnected():
                    client_disconnected = True
                    break
                op = turn.process_model_op(
                    raw_op,
                    tok_per_sec=tok_per_sec,
                    allow_remove=stream_allow_remove,
                    allow_node_input_review=True,
                    stream_client=engine.stream_client,
                    is_deletion_reconcile=stream_allow_remove,
                    example_rewritten=bool(getattr(engine.stream_client, "last_op_example_rewritten", False)),
                )
                if op is None:
                    continue
                for flushed_op, flushed_tps in turn.drain_flushed_pending_ops():
                    yield make_graph_op_event(
                        seq=body.seq,
                        op=flushed_op,
                        tok_per_sec=round(flushed_tps, 1),
                    )
                yield make_graph_op_event(
                    seq=body.seq,
                    op=op,
                    tok_per_sec=round(tok_per_sec, 1),
                )
                while not sidecar_finished and not sidecar_queue.empty():
                    hint_item = sidecar_queue.get_nowait()
                    if hint_item is None:
                        sidecar_finished = True
                    else:
                        if not hint_item.get("target_node_id"):
                            hint_item["target_node_id"] = turn.resolve_rag_target_node_id()
                        yield make_rag_hint_event(seq=body.seq, hint=hint_item)
            if not client_disconnected and await is_disconnected():
                client_disconnected = True
            if not client_disconnected:
                for flushed_op, flushed_tps in turn.finalize_pending_ungrounded():
                    yield make_graph_op_event(
                        seq=body.seq,
                        op=flushed_op,
                        tok_per_sec=round(flushed_tps, 1),
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            for flushed_op, flushed_tps in turn.finalize_pending_ungrounded():
                yield make_graph_op_event(
                    seq=body.seq,
                    op=flushed_op,
                    tok_per_sec=round(flushed_tps, 1),
                )
            err_msg, err_ref, err_code = safe_stream_error_details("思考图谱生成暂不可用", exc)
            yield make_error_event(seq=body.seq, message=err_msg, error_ref=err_ref, error_code=err_code)
            yield make_done_event(
                seq=body.seq,
                skipped=False,
                ops_count=turn.ops_count,
                completion_reason="failed",
            )
            return

        if client_disconnected:
            yield make_done_event(
                seq=body.seq,
                skipped=False,
                ops_count=turn.ops_count,
                completion_reason="cancelled",
            )
            return

        # 行动拆解欠拆、正文空图重建零产出或截断自愈重试（复用同一操作处理器）
        stream_finish_reason = getattr(engine.stream_client, "last_finish_reason", None)
        should_retry_empty_rebuild = (
            snap.needs_body_rebuild
            and not has_live_body_cards(turn.working_graph)
            and turn.ops_count == 0
            and not isinstance(engine.stream_client, MockThinkingEngine)
        )
        should_retry_action_split = (
            not snap.has_initial_nodes
            and not snap.force_deletion_reconcile
            and not isinstance(engine.stream_client, MockThinkingEngine)
            and (
                (
                    gate.resolved_topology == "action_breakdown"
                    and is_action_breakdown_under_split(snap.sanitized_body, turn.working_graph)
                )
                or (
                    stream_finish_reason == "length"
                    and len([n for n in turn.working_graph["nodes"] if n.get("kind") != "ghost_question"]) <= 1
                )
            )
        )
        if should_retry_action_split or should_retry_empty_rebuild:
            retry_messages = list(messages)
            retry_hint = (
                "\n\n补充校验提示：上一轮返回空 ops，但当前画布仍无任何正文卡片且正文保留有效内容。"
                "请直接基于当前完整正文提取核心议题（issue）与该格全部硬约束/要点（fact/option/conclusion），严禁返回空 ops=[]。"
                if should_retry_empty_rebuild
                else "\n\n补充校验提示：上一轮仅产出 1 张节点或输出被截断。"
                "请保留已有根节点 id，并完整拆出正文中每一个时间段/并行行动（上午、下午、晚上、明天等）为独立的 action 子节点（心情/状态作 fact）。"
            )
            retry_messages[-1] = {
                "role": retry_messages[-1]["role"],
                "content": retry_messages[-1]["content"] + retry_hint,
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
                    current_graph=turn.working_graph,
                    allow_remove=False,
                ):
                    if await is_disconnected():
                        client_disconnected = True
                        break
                    op = turn.process_model_op(
                        raw_op,
                        tok_per_sec=tok_per_sec,
                        allow_remove=False,
                        allow_node_input_review=False,
                        stream_client=engine.stream_client,
                        example_rewritten=bool(getattr(engine.stream_client, "last_op_example_rewritten", False)),
                    )
                    if op is None:
                        continue
                    for flushed_op, flushed_tps in turn.drain_flushed_pending_ops():
                        yield make_graph_op_event(
                            seq=body.seq,
                            op=flushed_op,
                            tok_per_sec=round(flushed_tps, 1),
                        )
                    yield make_graph_op_event(
                        seq=body.seq,
                        op=op,
                        tok_per_sec=round(tok_per_sec, 1),
                    )
                if not client_disconnected and await is_disconnected():
                    client_disconnected = True
                if not client_disconnected:
                    for flushed_op, flushed_tps in turn.finalize_pending_ungrounded():
                        yield make_graph_op_event(
                            seq=body.seq,
                            op=flushed_op,
                            tok_per_sec=round(flushed_tps, 1),
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("action_split_retry_degraded error=%s", type(exc).__name__)
            if client_disconnected:
                yield make_done_event(
                    seq=body.seq,
                    skipped=False,
                    ops_count=turn.ops_count,
                    completion_reason="cancelled",
                )
                return

        # 阶段 5：后置修补、Checkpoint 持久化与旁路残余排空
        if (
            snap.force_deletion_reconcile
            and pre_reconcile_result is None
            and not turn.model_removed_any
            and snap.reconcile_candidates
            and not snap.answered_ghost_map
        ):
            fallback_remove_ids = reconcile_deletion_lexical(
                turn.working_graph,
                raw_text=snap.sanitized_body,
                deleted_text=snap.deletion.deleted_text,
                candidates=[
                    n
                    for n in turn.working_graph["nodes"]
                    if any(str(c.get("id") or "") == str(n.get("id") or "") for c in snap.reconcile_candidates)
                ],
            )
            for rid in fallback_remove_ids:
                target_node = next(
                    (n for n in turn.working_graph["nodes"] if str(n.get("id") or "") == rid),
                    None,
                )
                if not _can_reconcile_remove_node(target_node, body.body, turn.working_graph):
                    continue
                fb_rm_op = {"op": "remove_node", "id": rid}
                turn.record_direct_op(fb_rm_op, tok_per_sec=turn.latest_tps)
                yield make_graph_op_event(
                    seq=body.seq,
                    op=fb_rm_op,
                    tok_per_sec=round(turn.latest_tps, 1),
                )

        if snap.answered_ghost_map:
            for fb_op in build_answered_ghost_fallback_child_ops(turn.working_graph, snap.answered_ghost_map):
                turn.record_direct_op(fb_op, tok_per_sec=turn.latest_tps)
                yield make_graph_op_event(
                    seq=body.seq,
                    op=fb_op,
                    tok_per_sec=round(turn.latest_tps, 1),
                )

        for rev_op in build_missing_conclusion_review_ops(turn.working_graph):
            turn.record_direct_op(rev_op, tok_per_sec=turn.latest_tps)
            yield make_graph_op_event(
                seq=body.seq,
                op=rev_op,
                tok_per_sec=round(turn.latest_tps, 1),
            )

        if (
            not snap.force_deletion_reconcile
            and not isinstance(engine.stream_client, MockThinkingEngine)
            and turn.ops_count > 0
        ):
            focus_delta_text = (
                compute_text_delta(snap.sanitized_prev_body, snap.sanitized_body)
                if snap.sanitized_prev_body
                else body.body
            )
            for conc_op in build_missing_conclusion_fallback_ops(
                body.body,
                turn.working_graph,
                focus_delta=focus_delta_text,
                answered_ghost_spans=snap.answered_ghost_map,
            ):
                turn.record_direct_op(conc_op, tok_per_sec=turn.latest_tps)
                yield make_graph_op_event(
                    seq=body.seq,
                    op=conc_op,
                    tok_per_sec=round(turn.latest_tps, 1),
                )

        if not snap.force_deletion_reconcile:
            for alt_op in build_dropped_alternative_option_ops(turn.working_graph):
                turn.record_direct_op(alt_op, tok_per_sec=turn.latest_tps)
                yield make_graph_op_event(
                    seq=body.seq,
                    op=alt_op,
                    tok_per_sec=round(turn.latest_tps, 1),
                )
            for coord_op in build_dropped_coordinated_measure_ops(turn.working_graph):
                turn.record_direct_op(coord_op, tok_per_sec=turn.latest_tps)
                yield make_graph_op_event(
                    seq=body.seq,
                    op=coord_op,
                    tok_per_sec=round(turn.latest_tps, 1),
                )
            for ov_op in build_conclusion_reversal_ops(
                body.body,
                turn.working_graph,
                prev_node_ids=initial_node_ids,
            ):
                turn.record_direct_op(ov_op, tok_per_sec=turn.latest_tps)
                yield make_graph_op_event(
                    seq=body.seq,
                    op=ov_op,
                    tok_per_sec=round(turn.latest_tps, 1),
                )

        if (
            not snap.force_deletion_reconcile
            and turn.ops_count > 0
        ):
            for heal_op in heal_incomplete_node_evidence_ops(body.body, turn.working_graph):
                turn.record_direct_op(heal_op, tok_per_sec=turn.latest_tps)
                yield make_graph_op_event(
                    seq=body.seq,
                    op=heal_op,
                    tok_per_sec=round(turn.latest_tps, 1),
                )

        if (
            not snap.force_deletion_reconcile
            and not isinstance(engine.stream_client, MockThinkingEngine)
            and turn.ops_count > 0
        ):
            focus_delta_text = (
                compute_text_delta(snap.sanitized_prev_body, snap.sanitized_body)
                if snap.sanitized_prev_body
                else body.body
            )
            for daily_op in build_missing_daily_note_fallback_ops(
                body.body,
                turn.working_graph,
                focus_delta=focus_delta_text,
            ):
                turn.record_direct_op(daily_op, tok_per_sec=turn.latest_tps)
                yield make_graph_op_event(
                    seq=body.seq,
                    op=daily_op,
                    tok_per_sec=round(turn.latest_tps, 1),
                )
            for formula_op in build_missing_formula_fallback_ops(
                body.body,
                turn.working_graph,
                focus_delta=focus_delta_text,
            ):
                turn.record_direct_op(formula_op, tok_per_sec=turn.latest_tps)
                yield make_graph_op_event(
                    seq=body.seq,
                    op=formula_op,
                    tok_per_sec=round(turn.latest_tps, 1),
                )
            for forest_op in build_heterogeneous_forest_split_ops(
                body.body,
                turn.working_graph,
                split_non_daily_domains=(not snap.has_initial_nodes),
            ):
                turn.record_direct_op(forest_op, tok_per_sec=turn.latest_tps)
                yield make_graph_op_event(
                    seq=body.seq,
                    op=forest_op,
                    tok_per_sec=round(turn.latest_tps, 1),
                )

        if (not snap.pure_deletion or snap.needs_body_rebuild) and len(turn.working_graph["nodes"]) > 0:
            for rep_op in build_overturned_option_con_reparent_ops(body.body, turn.working_graph):
                turn.record_direct_op(rep_op, tok_per_sec=turn.latest_tps)
                yield make_graph_op_event(
                    seq=body.seq,
                    op=rep_op,
                    tok_per_sec=round(turn.latest_tps, 1),
                )
            for rej_rep_op in build_rejected_option_conclusion_reparent_ops(body.body, turn.working_graph):
                turn.record_direct_op(rej_rep_op, tok_per_sec=turn.latest_tps)
                yield make_graph_op_event(
                    seq=body.seq,
                    op=rej_rep_op,
                    tok_per_sec=round(turn.latest_tps, 1),
                )
            for trim_op in build_sibling_option_evidence_trim_ops(body.body, turn.working_graph):
                turn.record_direct_op(trim_op, tok_per_sec=turn.latest_tps)
                yield make_graph_op_event(
                    seq=body.seq,
                    op=trim_op,
                    tok_per_sec=round(turn.latest_tps, 1),
                )

        saved_ckpt: dict[str, Any] | None = None
        last_ckpt_snapshot = str(snap.ancestor_chain[-1].get("diary_body_snapshot") or "") if snap.ancestor_chain else ""
        checkpoint_eligible = should_auto_checkpoint(
            last_ckpt_snapshot,
            body.body,
            force_deletion_reconcile=snap.force_deletion_reconcile,
            has_existing_checkpoints=bool(snap.ancestor_chain),
        )
        answered_ghost_milestone = bool(snap.answered_ghost_map) and not is_incomplete_trailing_clause(
            last_ckpt_snapshot, body.body
        )
        if await is_disconnected():
            yield make_done_event(
                seq=body.seq,
                skipped=False,
                ops_count=turn.ops_count,
                completion_reason="cancelled",
            )
            return

        if (
            body.auto_checkpoint
            and len(turn.working_graph["nodes"]) > 0
            and (
                ((checkpoint_eligible or answered_ghost_milestone) and turn.ops_count > 0)
                or snap.local_graph_changed
            )
        ):
            try:
                stream_cache_hit = getattr(engine.stream_client, "last_cache_hit", None)
                graph_for_checkpoint = realign_graph_evidence_offsets(turn.working_graph, body.body)
                saved_ckpt = create_checkpoint(
                    db,
                    diary_id=body.diary_id,
                    parent_ckpt_id=snap.effective_parent_ckpt_id,
                    diary_body_snapshot=body.body,
                    graph=graph_for_checkpoint,
                    metrics={
                        "gate_ms": round(gate.gate_ms, 1),
                        "effort": gate.profile.effort,
                        "thinking_move": gate.thinking_move,
                        "entry_mode": gate.entry_mode,
                        "topology": gate.resolved_topology,
                        "topology_source": gate.topology_source,
                        "sibling_order": gate.sibling_order,
                        "tok_per_sec": round(turn.latest_tps, 1),
                        "cache_hit": bool(snap.ancestor_chain) if stream_cache_hit is None else bool(stream_cache_hit),
                        **({"generator_model": stream_generator_model} if stream_generator_model else {}),
                    },
                    profile_snapshot=session_profile_snapshot or None,
                )
                yield make_checkpoint_event(seq=body.seq, checkpoint=saved_ckpt)
            except (ThinkingCheckpointError, ThinkingCheckpointNotFound) as exc:
                logger.warning("auto_checkpoint_skipped error=%s", type(exc).__name__)

        # 用单调时钟总预算上限排空即将就绪的旁路 RAG，避免逐项重置超时拖慢主轨
        if sidecar_task is not None and not sidecar_finished:
            deadline = time.monotonic() + SIDECAR_DRAIN_BUDGET_SECONDS
            try:
                while not sidecar_finished:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    hint_item = await asyncio.wait_for(sidecar_queue.get(), timeout=remaining)
                    if hint_item is None:
                        sidecar_finished = True
                    else:
                        if not hint_item.get("target_node_id"):
                            hint_item["target_node_id"] = turn.resolve_rag_target_node_id()
                        yield make_rag_hint_event(seq=body.seq, hint=hint_item)
            except asyncio.TimeoutError:
                pass

        if turn.ops_count > 0 and (turn.upserted_quotes or turn.upserted_parent_ids):
            try:
                for q_text in turn.upserted_quotes[:6]:
                    retract_recent_noise_prune_cases(
                        db,
                        diary_id=body.diary_id,
                        trigger_action="regenerate",
                        quote=q_text,
                    )
                for pid in list(turn.upserted_parent_ids)[:6]:
                    retract_recent_noise_prune_cases(
                        db,
                        diary_id=body.diary_id,
                        trigger_action="regenerate",
                        parent_node_id=pid,
                    )
            except Exception as exc:
                logger.debug("retract_noise_prune_cases_failed error=%s", type(exc).__name__)

        if turn.stream_active_topic is None:
            raw_topic = getattr(engine.stream_client, "last_active_topic", None)
            if isinstance(raw_topic, str) and raw_topic.strip():
                turn.stream_active_topic = raw_topic.strip()

        auto_board_title: str | None = None
        if (not snap.pure_deletion or snap.needs_body_rebuild) and len(turn.working_graph["nodes"]) > 0:
            auto_board_title = maybe_auto_title_board(
                db,
                body.diary_id,
                active_topic=turn.stream_active_topic,
                graph=turn.working_graph,
            )

        empty_incomplete_only = (
            turn.ops_count == 0
            and not snap.force_deletion_reconcile
            and not snap.local_graph_changed
            and not snap.answered_ghost_map
        )
        yield make_done_event(
            seq=body.seq,
            skipped=empty_incomplete_only,
            ops_count=turn.ops_count,
            completion_reason="skipped" if empty_incomplete_only else "completed",
            ckpt_id=saved_ckpt["ckpt_id"] if saved_ckpt else body.parent_ckpt_id,
            include_ckpt_id=True,
            tok_per_sec=round(turn.latest_tps, 1),
            generator_model=stream_generator_model,
            board_title=auto_board_title,
        )
    finally:
        if sidecar_task is not None:
            if not sidecar_task.done():
                sidecar_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await sidecar_task


def validate_diverge_target(body: DivergeNodeRequest, *, db: Any | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    wire_graph = body.current_graph.to_wire_dict()
    if not wire_graph["nodes"] and body.base_ckpt_id and db is not None:
        from .thinking_graph import get_checkpoint

        base_ckpt = get_checkpoint(db, body.base_ckpt_id)
        if base_ckpt is not None and str(base_ckpt.get("diary_id") or "") == body.diary_id:
            wire_graph = base_ckpt.get("graph") or {"nodes": [], "edges": []}
    initial_graph = normalize_graph_state(wire_graph)
    ancestor_path = extract_node_ancestor_path(initial_graph, body.target_node_id)
    if not ancestor_path:
        raise ThinkingTargetNodeNotFound(f"目标节点 {body.target_node_id} 不存在于当前画布")
    return initial_graph, ancestor_path


async def iter_diverge_node_events(
    db: Any,
    engine: ThinkingEngineBundle,
    body: DivergeNodeRequest,
    *,
    is_disconnected: Callable[[], Awaitable[bool]] = _never_disconnected,
    prevalidated: tuple[dict[str, Any], list[dict[str, Any]]] | None = None,
) -> AsyncIterator[ThinkingEvent]:
    """节点级定向发散核心事件流：基于局部祖先路径与继承文献池流式产出卡片操作与检查点。"""
    initial_graph, ancestor_path = prevalidated if prevalidated is not None else validate_diverge_target(body, db=db)
    target_node = ancestor_path[-1]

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
    embedder_obj = _resolve_retriever_embedder(retriever_obj)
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

    yield make_diverge_meta_event(
        seq=body.seq,
        target_node_id=body.target_node_id,
        mode=body.mode,
        tier_used=tier_used,
        fallback=tier_fallback,
        effort=profile.effort,
        ref_count=len(inherited_doc_ids),
        chunk_hits=len(chunk_dicts),
    )

    working_graph = normalize_graph_state(initial_graph)
    ops_count = 0
    latest_tps = 0.0
    client_disconnected = False

    async def _consume(active_client: Any, active_profile: Any) -> AsyncIterator[ThinkingEvent]:
        nonlocal working_graph, ops_count, latest_tps, client_disconnected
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
            if await is_disconnected():
                client_disconnected = True
                break
            ops_count += 1
            latest_tps = tok_per_sec
            working_graph = apply_graph_op(working_graph, op)
            yield make_graph_op_event(
                seq=body.seq,
                op=op,
                tok_per_sec=round(tok_per_sec, 1),
            )

    try:
        async for ev in _consume(client_to_use, profile):
            yield ev
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if tier_used == "deep_api" and ops_count == 0 and engine.stream_client is not client_to_use:
            tier_used = "local"
            tier_fallback = True
            fallback_profile = select_reasoning_profile(5, 0.72)
            yield make_diverge_meta_event(
                seq=body.seq,
                target_node_id=body.target_node_id,
                mode=body.mode,
                tier_used="local",
                fallback=True,
                effort=fallback_profile.effort,
                ref_count=len(inherited_doc_ids),
                chunk_hits=len(chunk_dicts),
            )
            try:
                async for ev in _consume(engine.stream_client, fallback_profile):
                    yield ev
            except Exception as fallback_exc:
                err_msg, err_ref, err_code = safe_stream_error_details("节点发散暂不可用", fallback_exc)
                yield make_error_event(seq=body.seq, message=err_msg, error_ref=err_ref, error_code=err_code)
                yield make_done_event(
                    seq=body.seq,
                    skipped=False,
                    ops_count=ops_count,
                    completion_reason="failed",
                )
                return
        else:
            err_msg, err_ref, err_code = safe_stream_error_details("节点发散暂不可用", exc)
            yield make_error_event(seq=body.seq, message=err_msg, error_ref=err_ref, error_code=err_code)
            yield make_done_event(
                seq=body.seq,
                skipped=False,
                ops_count=ops_count,
                completion_reason="failed",
            )
            return

    if not client_disconnected and await is_disconnected():
        client_disconnected = True

    if client_disconnected:
        yield make_done_event(
            seq=body.seq,
            skipped=False,
            ops_count=ops_count,
            completion_reason="cancelled",
        )
        return

    saved_ckpt: dict[str, Any] | None = None
    if body.auto_commit and ops_count > 0:
        if await is_disconnected():
            yield make_done_event(
                seq=body.seq,
                skipped=False,
                ops_count=ops_count,
                completion_reason="cancelled",
            )
            return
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
                    "mode": body.mode,
                    "ref_count": len(inherited_doc_ids),
                },
                trigger_kind="node_diverge",
                focus_node_id=body.target_node_id,
            )
            yield make_checkpoint_event(seq=body.seq, checkpoint=saved_ckpt)
        except (ThinkingCheckpointError, ThinkingCheckpointNotFound) as exc:
            logger.warning("diverge_auto_checkpoint_skipped error=%s", type(exc).__name__)

    if ops_count > 0:
        try:
            from .routing_dataset import retract_recent_noise_prune_cases

            target_ev = target_node.get("evidence")
            retract_recent_noise_prune_cases(
                db,
                diary_id=body.diary_id,
                trigger_action="diverge",
                node_id=body.target_node_id,
                parent_node_id=str(target_node.get("parent_id") or "") or None,
                quote=str(target_ev.get("quote")) if isinstance(target_ev, dict) and target_ev.get("quote") else None,
            )
        except Exception as exc:
            logger.debug("diverge_retract_noise_prune_failed error=%s", type(exc).__name__)

    if ops_count == 0 and not await is_disconnected():
        yield make_error_event(
            seq=body.seq,
            message="本轮未生成有效发散卡片，可重试或切换发散模式。",
            error_code="empty_divergence",
        )

    auto_diverge_board_title: str | None = None
    if ops_count > 0 and len(working_graph["nodes"]) > 0 and not await is_disconnected():
        auto_diverge_board_title = maybe_auto_title_board(
            db,
            body.diary_id,
            active_topic=None,
            graph=working_graph,
        )

    yield make_done_event(
        seq=body.seq,
        skipped=False,
        ops_count=ops_count,
        completion_reason="completed",
        ckpt_id=saved_ckpt["ckpt_id"] if saved_ckpt else body.parent_ckpt_id,
        include_ckpt_id=True,
        tok_per_sec=round(latest_tps, 1),
        board_title=auto_diverge_board_title,
    )
