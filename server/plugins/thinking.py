"""实时辅助思考图谱插件（SSE 双轨增量出图 + Checkpoint 分支回滚 + 显式 Pin 参考）。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import uuid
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

from ..inbox import PreviewChanged, find_or_ingest_document
from ..lite_sync import (
    LiteConflictError,
    LiteConflictNotFound,
    build_lite_conflict_preview,
    count_open_lite_sync_conflicts,
    find_duplicate_lite_board_candidates,
    list_lite_sync_conflicts,
    resolve_lite_sync_conflict,
    sync_lite_stores_to_db,
)
from ..memory.index.embedder import probe_onnx_embedding_availability
from ..memory.profile_kb import (
    batch_set_knowledge_document_mode,
    compile_personal_profile_block,
    count_knowledge_documents_by_mode,
    get_personal_profile,
    list_knowledge_documents,
    preview_memory_recall,
    retrieve_knowledge_context,
    save_personal_profile,
    set_knowledge_document_mode,
)
from ..memory.reference_store import (
    attach_reference_to_node,
    get_reference_document_detail,
    list_export_reference_citations,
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
    ThinkingCheckpointConflict,
    ThinkingCheckpointError,
    ThinkingCheckpointNotFound,
    ThinkingEngineBundle,
    ThinkingTopology,
    analyze_body_deletion,
    apply_graph_op,
    apply_graph_ops_batch,
    auto_title_thinking_board_if_untitled,
    build_answered_ghost_fallback_child_ops,
    build_answered_ghost_pre_ops,
    build_default_thinking_engine,
    build_missing_conclusion_review_ops,
    build_card_chat_messages,
    build_node_divergence_messages,
    build_prefix_aligned_messages,
    build_thinking_tour_messages,
    build_workspace_knowledge_atlas,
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
    split_subtree_to_board,
    get_ancestor_chain,
    get_checkpoint,
    get_latest_active_checkpoint_summary,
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
    query_workspace_cards_and_boards,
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
from ..thinking_service import (
    DivergeNodeRequest,
    EvidenceSpan,
    GraphEdgeModel,
    GraphNodeModel,
    GraphStateModel,
    ThinkingEvent,
    ThinkingStreamRequest,
    ThinkingTargetNodeNotFound,
    graph_structure_signature as _graph_structure_signature,
    iter_diverge_node_events,
    iter_thinking_stream_events,
    maybe_auto_title_board as _maybe_auto_title_board,
    resolve_retriever_embedder as _resolve_retriever_embedder,
    resolve_thinking_engine as _resolve_engine,
    safe_stream_error_message as _safe_stream_error_message,
    validate_diverge_target,
)
from ..auth import require_session

router = APIRouter()
logger = logging.getLogger(__name__)


class PinnedReferenceItem(BaseModel):
    ref_id: str = Field(min_length=1, max_length=128)
    source_type: str = Field(default="dataset_item", max_length=32)
    title: str = Field(default="", max_length=160)
    snippet: str = Field(default="", max_length=400)
    relation: Literal["similar_case", "view_shift", "archived_attempt"] = "similar_case"
    pinned_at: str | None = None


class CheckpointDeltaNodeDigestModel(BaseModel):
    id: str
    kind: str
    label: str
    tag: str | None = None
    icon: str | None = None
    stage: str | None = None


class CheckpointDeltaSummaryModel(BaseModel):
    added_count: int = 0
    updated_count: int = 0
    removed_count: int = 0
    reparented_count: int = 0
    added_nodes: list[CheckpointDeltaNodeDigestModel] = Field(default_factory=list)
    updated_nodes: list[CheckpointDeltaNodeDigestModel] = Field(default_factory=list)
    text_diff_kind: Literal["unchanged", "added", "modified", "deleted"] = "unchanged"
    text_snippet: str = ""


class CheckpointItem(BaseModel):
    ckpt_id: str
    diary_id: str
    parent_ckpt_id: str | None = None
    branch_name: str
    status: Literal["active", "archived"]
    diary_body_snapshot: str
    body_preview: str | None = None
    graph: dict[str, Any]
    summary_only: bool = False
    node_count: int | None = None
    edge_count: int | None = None
    delta_summary: CheckpointDeltaSummaryModel | None = None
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


class BatchUpdateKnowledgeModeRequest(BaseModel):
    doc_ids: list[str] = Field(default_factory=list, max_length=300)
    kb_mode: Literal["context", "sidecar", "off"]


class BatchUpdateKnowledgeModeResponse(BaseModel):
    ok: bool = True
    updated: int
    kb_mode: Literal["context", "sidecar", "off"]
    documents: list[KnowledgeDocumentItem]
    counts: dict[str, int]


class QuickAddKnowledgeRequest(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    content: str = Field(min_length=1, max_length=200_000)
    kb_mode: Literal["context", "sidecar", "off"] = "context"


class QuickAddKnowledgeResponse(BaseModel):
    ok: bool
    added: int
    skipped: int
    document: KnowledgeDocumentItem | None = None


class MemoryContextChunkHit(BaseModel):
    doc_id: str
    title: str
    heading: str
    snippet: str
    score: float


class MemorySidecarPreviewItem(BaseModel):
    ref_id: str
    source_type: Literal["dataset_item", "diary_revision", "inbox_document"]
    source_id: str
    title: str
    snippet: str
    full_excerpt: str
    score: float
    created_at: str
    diary_date: str | None = None
    doc_id: str | None = None
    kb_mode: str | None = None
    item_kind: str | None = None
    heading: str | None = None


class MemoryRecallPreviewResponse(BaseModel):
    query: str
    profile_enabled: bool
    profile_chars: int
    profile_budget_max: int
    compiled_profile: str
    kb_counts: dict[str, int]
    context_chunks: list[MemoryContextChunkHit]
    sidecar_items: list[MemorySidecarPreviewItem]


def _format_sse(event: str | ThinkingEvent, payload: dict[str, Any] | None = None) -> str:
    if isinstance(event, ThinkingEvent):
        return f"event: {event.event}\ndata: {json.dumps(event.data, ensure_ascii=False)}\n\n"
    return f"event: {event}\ndata: {json.dumps(payload or {}, ensure_ascii=False)}\n\n"


@router.post("/api/thinking/stream")
async def stream_thinking_graph(
    body: ThinkingStreamRequest,
    request: Request,
    _: str = Depends(require_session),
) -> StreamingResponse:
    """实时双轨 SSE：先推 0.6B gate，再并发流式推送 graph_op 与旁路 rag_hint，最后落 Checkpoint。"""
    db = request.app.state.db
    engine = _resolve_engine(request)

    async def event_stream() -> AsyncIterator[str]:
        async for ev in iter_thinking_stream_events(
            db,
            engine,
            body,
            is_disconnected=request.is_disconnected,
        ):
            yield _format_sse(ev)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

@router.get("/api/thinking/checkpoints", response_model=CheckpointsResponse)
def get_thinking_checkpoints(
    request: Request,
    diary_id: str = Query(..., min_length=1, max_length=128),
    summary_only: bool = Query(default=False),
    _: str = Depends(require_session),
) -> dict[str, Any]:
    db = request.app.state.db
    items = list_checkpoints(db, diary_id, summary_only=summary_only)
    latest_active, _ = get_latest_active_checkpoint_summary(db, diary_id)
    active_id = latest_active["ckpt_id"] if latest_active is not None else None
    return {
        "diary_id": diary_id,
        "active_ckpt_id": active_id,
        "checkpoints": items,
    }


@router.get("/api/thinking/checkpoints/{ckpt_id}", response_model=CheckpointItem)
def get_single_thinking_checkpoint(
    ckpt_id: str,
    request: Request,
    diary_id: str | None = Query(default=None, max_length=128),
    _: str = Depends(require_session),
) -> dict[str, Any]:
    db = request.app.state.db
    item = get_checkpoint(db, ckpt_id)
    if item is None or (diary_id and str(item.get("diary_id") or "") != diary_id):
        raise HTTPException(404, f"检查点 {ckpt_id} 不存在")
    item["summary_only"] = False
    item["node_count"] = len((item.get("graph") or {}).get("nodes") or [])
    item["edge_count"] = len((item.get("graph") or {}).get("edges") or [])
    return item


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
    except ThinkingCheckpointConflict as exc:
        raise HTTPException(409, str(exc)) from exc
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
            except Exception as exc:
                logger.debug("rollback_companion_capture_skipped error=%s", type(exc).__name__)
        return result
    except ThinkingCheckpointNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ThinkingCheckpointConflict as exc:
        raise HTTPException(409, str(exc)) from exc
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
        except Exception as exc:
            logger.debug("sidecar_pin_companion_capture_skipped error=%s", type(exc).__name__)
        return {"checkpoint": updated}
    except ThinkingCheckpointNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ThinkingCheckpointConflict as exc:
        raise HTTPException(409, str(exc)) from exc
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
    counts_only: bool = Query(default=False),
    _: str = Depends(require_session),
) -> dict[str, Any]:
    if counts_only:
        return {
            "documents": [],
            "counts": count_knowledge_documents_by_mode(request.app.state.db),
        }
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


@router.post("/api/thinking/knowledge/batch-mode", response_model=BatchUpdateKnowledgeModeResponse)
def batch_update_thinking_knowledge_mode(
    body: BatchUpdateKnowledgeModeRequest,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    try:
        res = batch_set_knowledge_document_mode(request.app.state.db, body.doc_ids, body.kb_mode)
        return {"ok": True, **res}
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
    try:
        ingested = find_or_ingest_document(
            db,
            title=body.title,
            content=body.content,
            source_kind="paste",
        )
        doc_id = ingested.get("doc_id")
        doc = set_knowledge_document_mode(db, str(doc_id), body.kb_mode) if doc_id else None
        return {
            "ok": True,
            "added": int(ingested.get("added", 0)),
            "skipped": int(ingested.get("skipped", 0)),
            "document": doc,
        }
    except (PreviewChanged, SchemaError) as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/api/thinking/memory/preview", response_model=MemoryRecallPreviewResponse)
def preview_thinking_memory_recall(
    request: Request,
    q: str = Query(default="", max_length=600),
    exclude_diary_id: str | None = Query(default=None),
    exclude_date: str | None = Query(default=None),
    limit: int = Query(default=6, ge=1, le=12),
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """零副作用预演指定话题下的双轨记忆召回（LIVE_TURN 背景注入块与 📎 旁路长期记忆候选）。"""
    return preview_memory_recall(
        request.app.state.db,
        q,
        exclude_diary_id=exclude_diary_id,
        exclude_date=exclude_date,
        limit=limit,
    )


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
    spawn_card_kind: Literal["source", "fact", "formula", "conclusion", "con"] = "source"
    spawn_label: str | None = Field(default=None, max_length=240)
    spawn_latex: str | None = Field(default=None, max_length=1200)
    spawn_tag: str | None = Field(default=None, max_length=32)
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
    if not (title or "").strip() or not (content or "").strip():
        raise SchemaError("参考文献标题与正文不能为空")
    ingested = find_or_ingest_document(
        db,
        title=title,
        content=content,
        source_kind=source_kind,
        source_path=source_path,
    )
    doc_id = str(ingested.get("doc_id") or "")
    if not doc_id:
        raise SchemaError("参考文献保存失败")
    return doc_id


@router.get("/api/thinking/capabilities", response_model=ThinkingCapabilitiesResponse)
def get_thinking_capabilities(
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    engine = _resolve_engine(request)
    deep_client = getattr(engine, "deep_stream_client", None)
    embedding_available, embedding_model_id = probe_onnx_embedding_availability()
    runtime = describe_engine_runtime(engine)
    deep_active = bool(runtime["deep_api_active"])
    return {
        "deep_api_configured": deep_active,
        "deep_model": getattr(deep_client, "model", None) if (deep_active and deep_client is not None) else None,
        "embedding_available": embedding_available,
        "embedding_model_id": embedding_model_id,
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


def _resolve_attach_create_source_node(body: AttachReferenceRequest) -> bool:
    """解析是否新建文献源节点；指定 node_id 与 attached_ref 时禁止静默改绑到 src_*。"""
    clean_node_id = (body.node_id or "").strip()
    spawn_kind = body.spawn_card_kind or "source"
    explicit_create_source = "create_source_node" in body.model_fields_set
    explicit_spawn_kind = "spawn_card_kind" in body.model_fields_set

    if clean_node_id and body.role == "attached_ref" and spawn_kind == "source":
        if explicit_create_source and body.create_source_node:
            raise HTTPException(
                422,
                "同时指定 node_id、role=attached_ref 与 create_source_node=true 存在参数冲突；"
                "若需挂载到已有节点请将 create_source_node 设为 false，若需新建文献源节点请改用 parent_node_id",
            )
        if not explicit_create_source:
            if explicit_spawn_kind:
                raise HTTPException(
                    422,
                    "同时指定 node_id、role=attached_ref 与 spawn_card_kind=source 存在参数冲突；"
                    "若需挂载到已有节点请省略 spawn_card_kind 或传 create_source_node=false",
                )
            return False

    return body.create_source_node


@router.post("/api/thinking/references/attach", response_model=AttachReferenceResponse)
def attach_thinking_reference(
    body: AttachReferenceRequest,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """为指定节点或空画布挂载参考文献，可选生成独立 ``source`` 文献源节点。"""
    db = request.app.state.db
    effective_create_source_node = _resolve_attach_create_source_node(body)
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
        if effective_create_source_node:
            parent_id = body.parent_node_id or body.node_id
            spawn_kind = body.spawn_card_kind or "source"
            seed = f"{doc_id}:{parent_id or 'root'}:{spawn_kind}:{body.anchor_start or ''}:{body.anchor_quote or ''}"
            prefix = "src_" if spawn_kind == "source" else "study_"
            source_node_id = f"{prefix}{hashlib.sha1(seed.encode('utf-8')).hexdigest()[:8]}"
            effective_role: Literal["source_node", "attached_ref"] = (
                "source_node" if spawn_kind == "source" else "attached_ref"
            )
            bound = attach_reference_to_node(
                db,
                diary_id=body.diary_id,
                node_id=source_node_id,
                doc_id=doc_id,
                role=effective_role,
                anchor_quote=body.anchor_quote,
                anchor_start=body.anchor_start,
                anchor_end=body.anchor_end,
            )
            custom_label = (body.spawn_label or "").strip()
            if custom_label:
                label = custom_label[:220]
            elif spawn_kind == "source":
                label = (
                    f"摘录：{bound['anchor_quote'][:22]}"
                    if bound.get("anchor_quote")
                    else bound["title"][:42]
                )
            else:
                raw_q = re.sub(r"\$\$[\s\S]*?\$\$", " ", str(bound.get("anchor_quote") or "")).strip()
                raw_q = re.sub(r"\s+", " ", raw_q)
                label = (raw_q[:76] if raw_q else f"{bound['title'][:36]} 核心摘录")[:220]

            study_meta: dict[str, tuple[str, str, str | None, str]] = {
                "source": ("文献源", "📚", None, "参考文献"),
                "fact": ("文献要点", "📖", None, "文献依据"),
                "formula": ("核心公式", "∑", None, "公式摘录"),
                "conclusion": ("精读结论", "💡", "verified", "文献结论"),
                "con": ("边界风险", "🕳️", "pitfall", "边界警示"),
            }
            def_tag, def_icon, def_dev, edge_rel = study_meta[spawn_kind]
            resolved_latex = (body.spawn_latex or "").strip()
            if spawn_kind == "formula" and not resolved_latex and bound.get("anchor_quote"):
                aq = str(bound["anchor_quote"])
                m_disp = re.search(r"\$\$([\s\S]+?)\$\$|\\\[([\s\S]+?)\\\]", aq)
                m_inl = re.search(r"\$([^$\n]{2,240})\$|\\\(([^\n]{2,240})\\\)", aq)
                if m_disp:
                    resolved_latex = (m_disp.group(1) or m_disp.group(2) or "").strip()
                elif m_inl:
                    resolved_latex = (m_inl.group(1) or m_inl.group(2) or "").strip()
                elif re.search(r"\\[a-zA-Z]+|[=<>_^]", aq):
                    resolved_latex = aq.splitlines()[0].strip()[:240]

            note_text = (
                (bound.get("summary_text") or "")[:220]
                if spawn_kind == "source"
                else f"摘自《{bound['title'][:48]}》"
                + (
                    f"（第 {int(bound['anchor_start']) + 1}–{int(bound['anchor_end'])} 字）"
                    if bound.get("anchor_start") is not None and bound.get("anchor_end") is not None
                    else ""
                )
            )
            node_op: dict[str, Any] = {
                "op": "upsert_node",
                "id": source_node_id,
                "kind": spawn_kind,
                "label": label,
                "parent_id": parent_id,
                "origin": "reference",
                "stage": "committed",
                "personal_eligible": False,
                "ref_doc_ids": [doc_id],
                "note": note_text,
            }
            if spawn_kind != "source":
                node_op["tag"] = (body.spawn_tag or "").strip()[:24] or def_tag
                node_op["icon"] = def_icon
            if def_dev:
                node_op["dev_status"] = def_dev
            if resolved_latex:
                node_op["latex"] = resolved_latex[:1200]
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
                        "relation": edge_rel,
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
            working = apply_graph_ops_batch(body.current_graph.to_wire_dict(), ops)
            if not effective_create_source_node:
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
    try:
        prevalidated = validate_diverge_target(body, db=db)
    except ThinkingTargetNodeNotFound as exc:
        raise HTTPException(404, str(exc)) from exc

    async def event_stream() -> AsyncIterator[str]:
        async for ev in iter_diverge_node_events(
            db,
            engine,
            body,
            is_disconnected=request.is_disconnected,
            prevalidated=prevalidated,
        ):
            yield _format_sse(ev)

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

    existing_ids = {str(n.get("id") or "") for n in working["nodes"]}
    removed_ids = [rem_id for rem_id in sorted(dismiss_set) if rem_id in existing_ids]
    if removed_ids:
        working = apply_graph_ops_batch(
            working,
            [{"op": "remove_node", "id": rem_id} for rem_id in removed_ids],
        )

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
        except Exception as exc:
            logger.debug("adopt_retract_noise_prune_skipped error=%s", type(exc).__name__)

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
    graph: GraphStateModel = Field(default_factory=GraphStateModel)
    base_ckpt_id: str | None = Field(default=None, max_length=64)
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
    graph: GraphStateModel = Field(default_factory=GraphStateModel)
    base_ckpt_id: str | None = Field(default=None, max_length=64)
    history: list[CardChatTurn] = Field(default_factory=list, max_length=20)
    engine_tier: Literal["local", "deep_api", "auto"] = "local"
    seq: int = Field(default=1, ge=1)


def _resolve_request_graph(db: Any, diary_id: str, graph_model: GraphStateModel, base_ckpt_id: str | None) -> dict[str, Any]:
    wire = graph_model.to_wire_dict()
    if not wire["nodes"] and base_ckpt_id:
        ckpt = get_checkpoint(db, base_ckpt_id)
        if ckpt is not None and str(ckpt.get("diary_id") or "") == diary_id:
            wire = ckpt.get("graph") or {"nodes": [], "edges": []}
    return normalize_graph_state(wire)


@router.post("/api/thinking/tour")
async def stream_thinking_tour(
    body: ThinkingTourRequest,
    request: Request,
    _: str = Depends(require_session),
) -> StreamingResponse:
    """AI 全局镜头导读流（纯只读 SSE）：分析整棵树结构，逐站推送镜头焦点与实时讲解文本，不修改任何数据。"""
    db = request.app.state.db
    engine = _resolve_engine(request)
    initial_graph = _resolve_request_graph(db, body.diary_id, body.graph, body.base_ckpt_id)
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
    initial_graph = _resolve_request_graph(db, body.diary_id, body.graph, body.base_ckpt_id)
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
        embedder_obj = _resolve_retriever_embedder(retriever_obj)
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

        citation_items = [
            {
                "chunk_id": str(c.get("chunk_id") or ""),
                "doc_id": str(c.get("doc_id") or ""),
                "doc_title": str(c.get("doc_title") or "未命名文献"),
                "heading": str(c.get("heading") or ""),
                "char_start": int(c.get("char_start") or 0),
                "char_end": int(c.get("char_end") or 0),
                "snippet": str(c.get("chunk_text") or "")[:180],
                "score": float(c.get("score") or 0.0),
            }
            for c in chunk_dicts
            if c.get("doc_id") and int(c.get("char_end") or 0) > int(c.get("char_start") or 0)
        ]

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
                "citations": citation_items,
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
                        "citations": citation_items,
                        "read_only": True,
                    },
                )
                try:
                    async for frame in _consume(engine.stream_client, fallback_profile):
                        yield frame
                except Exception as fallback_exc:
                    yield _format_sse("error", {"seq": body.seq, "message": _safe_stream_error_message("卡片问答暂不可用", fallback_exc)})
                    yield _format_sse("done", {"seq": body.seq, "chars": emitted_chars, "read_only": True})
                    return
            else:
                yield _format_sse("error", {"seq": body.seq, "message": _safe_stream_error_message("卡片问答暂不可用", exc)})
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


class AtlasCardHighlightItem(BaseModel):
    node_id: str
    kind: str
    label: str
    tag: str | None = None
    latex: str | None = None
    is_open_issue: bool = False
    route: str


class AtlasHubDocRefItem(BaseModel):
    doc_id: str
    title: str
    kb_mode: str
    node_id: str | None = None
    route: str


class AtlasGraphHubItem(BaseModel):
    hub_id: str
    hub_kind: Literal["board", "diary"]
    board_id: str | None = None
    diary_date: str | None = None
    title: str
    preview: str
    route: str
    archived: bool = False
    updated_at: str
    latest_ckpt_id: str | None = None
    node_count: int
    edge_count: int
    conclusion_count: int
    formula_count: int
    issue_count: int
    open_issue_count: int
    cited_doc_count: int
    shared_bridge_count: int
    concepts: list[str] = Field(default_factory=list)
    highlights: list[AtlasCardHighlightItem] = Field(default_factory=list)
    cited_docs: list[AtlasHubDocRefItem] = Field(default_factory=list)


class AtlasDocCitationItem(BaseModel):
    hub_id: str
    hub_title: str
    hub_kind: Literal["board", "diary"]
    node_id: str | None = None
    node_label: str | None = None
    anchor_quote: str | None = None
    route: str


class AtlasReferenceDocItem(BaseModel):
    doc_id: str
    title: str
    source_kind: str
    kb_mode: str
    cited_hub_count: int
    is_co_cited: bool = False
    citations: list[AtlasDocCitationItem] = Field(default_factory=list)


class AtlasBridgeEdgeItem(BaseModel):
    edge_id: str
    source_hub_id: str
    target_hub_id: str
    bridge_kind: Literal["co_citation", "concept", "hybrid", "subboard"]
    weight: float
    shared_doc_ids: list[str] = Field(default_factory=list)
    shared_doc_titles: list[str] = Field(default_factory=list)
    shared_concepts: list[str] = Field(default_factory=list)


class AtlasWorkspaceSummaryItem(BaseModel):
    total_hubs: int
    board_hubs: int
    diary_hubs: int
    total_cards: int
    total_conclusions: int
    total_formulas: int
    total_open_issues: int
    cited_doc_count: int
    co_cited_doc_count: int
    bridge_edge_count: int
    isolated_hub_count: int


class WorkspaceKnowledgeAtlasResponse(BaseModel):
    summary: AtlasWorkspaceSummaryItem
    hubs: list[AtlasGraphHubItem]
    documents: list[AtlasReferenceDocItem]
    bridges: list[AtlasBridgeEdgeItem]


@router.get("/api/thinking/atlas", response_model=WorkspaceKnowledgeAtlasResponse)
def get_workspace_knowledge_atlas(
    request: Request,
    include_archived: bool = Query(default=False),
    include_diaries: bool = Query(default=True),
    limit: int = Query(default=120, ge=1, le=240),
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """跨思考画板与日记图谱的宏观知识谱系：单次读快照聚合共引文献网络、共享概念桥接与未闭环议题分布。"""
    return build_workspace_knowledge_atlas(
        request.app.state.db,
        include_archived=include_archived,
        include_diaries=include_diaries,
        limit=limit,
    )


class WorkspaceSearchHitItem(BaseModel):
    kind: Literal["card", "board", "diary", "inbox", "personal_item"]
    id: str
    title: str
    snippet: str
    badge: str
    route: str
    board_id: str | None = None
    diary_date: str | None = None
    node_id: str | None = None
    doc_id: str | None = None
    card_kind: str | None = None
    dev_status: str | None = None
    latex: str | None = None
    note: str | None = None
    ref_doc_ids: list[str] = Field(default_factory=list)


class WorkspaceSearchResponse(BaseModel):
    query: str
    hits: list[WorkspaceSearchHitItem]


@router.get("/api/thinking/workspace-search", response_model=WorkspaceSearchResponse)
def search_workspace_knowledge(
    request: Request,
    q: str = Query(..., min_length=1, max_length=200),
    scope: Literal["all", "cards", "boards", "diaries", "inbox", "items"] = Query(default="all"),
    limit: int = Query(default=24, ge=1, le=60),
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """跨思考画板、全库语义卡片（SQLite C 层 json_each 扫描活跃末端）、历史日记、收件箱文献与个人数据条目的秒级全局直达检索。"""
    from ..memory.index.cascade import CascadeIndexer, hybrid_search

    clean_q = q.replace("\0", "").strip()
    if not clean_q:
        return {"query": "", "hits": []}
    db = request.app.state.db
    needle_lower = clean_q.lower()
    def _escape_like(raw_s: str) -> str:
        return (
            raw_s.replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )

    like_pat = f"%{_escape_like(clean_q)}%"
    json_escaped_q = json.dumps(clean_q, ensure_ascii=False)[1:-1]
    raw_json_like_pat = f"%{_escape_like(json_escaped_q)}%"
    hits: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    def _add_hit(item: dict[str, Any]) -> None:
        dedup = f"{item['kind']}:{item['id']}"
        if dedup not in seen_keys and len(hits) < limit:
            seen_keys.add(dedup)
            hits.append(item)

    # 1. 检索全部活跃末端检查点内的语义卡片与思考画板标题/正文（标量窗口函数 + 不可变检查点 LRU 缓存，零历史溢出页扫描）
    card_rows, board_rows = query_workspace_cards_and_boards(
        db,
        like_pat=like_pat,
        raw_json_like_pat=raw_json_like_pat,
        include_cards=scope in ("all", "cards"),
        include_boards=scope in ("all", "boards"),
        card_limit=min(limit, 24),
        board_limit=min(12, limit),
        needle_lower=needle_lower,
    )

    if scope in ("all", "cards"):
        for row in card_rows:
            nid = str(row["node_id"] or "").strip()
            label = str(row["node_label"] or "").strip()
            if not nid or not label:
                continue
            bid = row["matched_board_id"]
            ddate = row["matched_diary_date"]
            if bid:
                route = f"/write?board={quote(str(bid), safe='')}&focus_node={quote(nid, safe='')}"
                host_label = f"画板《{row['board_title'] or '思考画板'}》"
            elif ddate:
                route = f"/write?date={quote(str(ddate), safe='')}&focus_node={quote(nid, safe='')}"
                host_label = f"{ddate} 日记图谱"
            else:
                continue
            icon = str(row["node_icon"] or "").strip()
            tag = str(row["node_tag"] or row["node_kind"] or "卡片").strip()
            badge = f"{icon} {tag}".strip()
            extra = str(row["node_latex"] or row["node_note"] or "").strip()
            snippet = f"{host_label}" + (f" · {extra[:90]}" if extra else "")
            _add_hit(
                {
                    "kind": "card",
                    "id": f"{bid or ddate}:{nid}",
                    "title": label[:140],
                    "snippet": snippet[:180],
                    "badge": badge[:24] or "语义卡片",
                    "route": route,
                    "board_id": str(bid) if bid else None,
                    "diary_date": str(ddate) if ddate else None,
                    "node_id": nid,
                    "doc_id": None,
                    "card_kind": str(row.get("node_kind") or "fact"),
                    "dev_status": row.get("node_dev_status"),
                    "latex": row.get("node_latex"),
                    "note": row.get("node_note"),
                    "ref_doc_ids": list(row.get("node_ref_doc_ids") or []),
                }
            )

    # 2. 检索思考画板标题与正文
    if scope in ("all", "boards") and len(hits) < limit:
        for row in board_rows:
            bid = str(row["board_id"])
            _add_hit(
                {
                    "kind": "board",
                    "id": bid,
                    "title": str(row["title"] or "思考画板"),
                    "snippet": " ".join(str(row["body_head"] or "").split())[:140] or "独立思考画板",
                    "badge": "思考画板",
                    "route": f"/write?board={quote(bid, safe='')}",
                    "board_id": bid,
                    "diary_date": None,
                    "node_id": None,
                    "doc_id": None,
                }
            )

    # 3. 复用 Cascade FTS5 检索收件箱文献、历史日记全文与已确认数据条目（含水位门控与状态守卫）
    cascade_kinds: list[Any] = []
    if scope in ("all", "inbox"):
        CascadeIndexer.sync_inbox_documents(db)
        cascade_kinds.append("inbox_chunk")
    if scope in ("all", "diaries"):
        CascadeIndexer.sync_diary_revisions(db)
        cascade_kinds.append("diary_chunk")
    if scope in ("all", "items"):
        CascadeIndexer.sync_dataset_items(db)
        cascade_kinds.append("dataset_item")

    if cascade_kinds and len(hits) < limit:
        query_terms = [tok for tok in needle_lower.split() if tok]
        fts_hits = hybrid_search(
            db,
            clean_q,
            unit_kinds=tuple(cascade_kinds),
            lex_top_k=min(24, limit * 2),
            include_heading_boost=True,
        )
        for h in fts_hits:
            if len(hits) >= limit:
                break
            meta = h.metadata or {}
            text_compact = " ".join((h.body_text or "").split())
            haystack_lower = (
                f"{h.title or ''}\n{h.heading or ''}\n{text_compact}\n{meta.get('diary_date') or ''}".lower()
            )
            if query_terms and not all(term in haystack_lower for term in query_terms):
                continue
            pos = text_compact.lower().find(query_terms[0] if query_terms else needle_lower)
            if pos >= 40:
                excerpt = "…" + text_compact[pos - 28 : pos + 100]
            else:
                excerpt = text_compact[:130]
            if h.unit_kind == "inbox_chunk":
                doc_id = str(meta.get("doc_id") or h.source_id)
                _add_hit(
                    {
                        "kind": "inbox",
                        "id": doc_id,
                        "title": h.title or "资料收件箱文档",
                        "snippet": (f"{h.heading} · {excerpt}" if h.heading and h.heading != h.title else excerpt)[:180],
                        "badge": "📚 资料库",
                        "route": "/inbox",
                        "board_id": None,
                        "diary_date": None,
                        "node_id": None,
                        "doc_id": doc_id,
                    }
                )
            elif h.unit_kind == "diary_chunk":
                ddate = str(meta.get("diary_date") or "")
                if not ddate:
                    continue
                _add_hit(
                    {
                        "kind": "diary",
                        "id": ddate,
                        "title": f"{ddate} 日记",
                        "snippet": excerpt[:180],
                        "badge": "📝 日记原文",
                        "route": f"/write?date={quote(ddate, safe='')}",
                        "board_id": None,
                        "diary_date": ddate,
                        "node_id": None,
                        "doc_id": None,
                    }
                )
            elif h.unit_kind == "dataset_item":
                _add_hit(
                    {
                        "kind": "personal_item",
                        "id": str(h.source_id),
                        "title": (h.title or excerpt[:60] or "个人数据条目")[:120],
                        "snippet": excerpt[:180],
                        "badge": "💎 数据条目",
                        "route": "/more",
                        "board_id": None,
                        "diary_date": None,
                        "node_id": None,
                        "doc_id": None,
                    }
                )

    return {"query": clean_q, "hits": hits[:limit]}


class SplitSubtreeToBoardRequest(BaseModel):
    source_diary_id: str = Field(..., min_length=1, max_length=128)
    root_node_id: str = Field(..., min_length=1, max_length=64)
    ckpt_id: str | None = Field(default=None, max_length=128)
    title: str | None = Field(default=None, max_length=120)
    replace_with_portal: bool = True


class SplitSubtreeToBoardResponse(BaseModel):
    child_board: ThinkingBoardDetail
    child_checkpoint: dict[str, Any]
    source_checkpoint: dict[str, Any] | None = None
    extracted_node_count: int
    compacted_descendant_count: int
    copied_reference_count: int
    replace_with_portal: bool
    portal_node_id: str


@router.post("/api/thinking/boards/split-subtree", response_model=SplitSubtreeToBoardResponse, status_code=201)
def split_subtree_to_board_route(
    body: SplitSubtreeToBoardRequest,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """将庞大知识图谱中的指定节点子树原子拆分为独立专题子画板，并可选将原画板对应分支折叠为单张双向穿梭传送门卡。"""
    db = request.app.state.db
    try:
        return split_subtree_to_board(
            db,
            source_diary_id=body.source_diary_id,
            root_node_id=body.root_node_id,
            ckpt_id=body.ckpt_id,
            title=body.title,
            replace_with_portal=body.replace_with_portal,
        )
    except ThinkingCheckpointNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ThinkingBoardError as exc:
        raise HTTPException(422, str(exc)) from exc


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


class LiveThinkingExportRequest(BaseModel):
    format: Literal["dossier", "json", "md", "xmind", "canvas", "opml", "mermaid", "svg"] = "dossier"
    diary_id: str | None = Field(default=None, max_length=128)
    title: str = Field(default="思考画板", max_length=160)
    body: str = Field(default="", max_length=200_000)
    graph: GraphStateModel = Field(default_factory=GraphStateModel)
    mood: str | None = Field(default=None, max_length=40)
    energy: str | None = Field(default=None, max_length=40)
    include_candidates: bool = False
    direction: Literal["TD", "LR"] = "TD"
    svg_theme: Literal["adaptive", "light", "dark"] = "adaptive"


@router.post("/api/thinking/export")
def export_live_thinking_graph_route(
    body: LiveThinkingExportRequest,
    request: Request,
    _: str = Depends(require_session),
) -> Response:
    """无写副作用的实时思考图谱与日记图谱全格式导出（支持出版级研究汇编 .dossier.md 与自适应矢量 SVG）。"""
    db = request.app.state.db
    refs = (
        list_export_reference_citations(db, body.diary_id)
        if body.diary_id and body.format in ("dossier", "svg")
        else None
    )
    try:
        data, mime, filename = export_board_payload(
            fmt=body.format,
            board_id=body.diary_id,
            title=body.title,
            body=body.body,
            graph=normalize_graph_state(body.graph.to_wire_dict()),
            mood=body.mood,
            energy=body.energy,
            include_candidates=body.include_candidates or (body.format == "json"),
            direction=body.direction,
            references=refs,
            svg_theme=body.svg_theme,
        )
    except ThinkingIOError as exc:
        raise HTTPException(400, str(exc)) from exc

    encoded_name = quote(filename, safe="")
    headers = {
        "Content-Disposition": f"attachment; filename=\"board.{filename.rsplit('.', 1)[-1]}\"; filename*=UTF-8''{encoded_name}",
    }
    return Response(content=data, media_type=mime, headers=headers)


@router.get("/api/thinking/boards/{board_id}/export")
def export_thinking_board_route(
    board_id: str,
    request: Request,
    format: Literal["dossier", "json", "md", "xmind", "canvas", "opml", "mermaid", "svg"] = Query(default="md"),
    include_candidates: bool = Query(default=False),
    direction: Literal["TD", "LR"] = Query(default="TD"),
    svg_theme: Literal["adaptive", "light", "dark"] = Query(default="adaptive"),
    _: str = Depends(require_session),
) -> Response:
    db = request.app.state.db
    try:
        board = get_thinking_board(db, board_id)
    except ThinkingBoardNotFound as exc:
        raise HTTPException(404, str(exc)) from exc

    latest_ckpt, _ = get_latest_active_checkpoint_summary(db, board_id)
    graph = (
        normalize_graph_state(latest_ckpt.get("graph") or {})
        if latest_ckpt is not None
        else {"nodes": [], "edges": []}
    )
    refs = list_export_reference_citations(db, board_id) if format in ("dossier", "svg") else None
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
            references=refs,
            svg_theme=svg_theme,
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


class LiteSyncConflictItem(BaseModel):
    conflict_id: str
    conflict_revision: str = ""
    store_key: str
    source_board_id: str
    target_board_id: str
    reason: Literal["both_modified", "identity_ambiguous", "legacy_ownership_conflict"]
    status: Literal["open", "resolved"]
    resolution: str | None = None
    allowed_resolutions: list[str] = Field(default_factory=list)
    source_title: str = ""
    source_body: str = ""
    source_mood: str | None = None
    source_energy: str | None = None
    source_version: int = 0
    source_digest: str = ""
    source_graph_digest: str = ""
    source_ckpt_id: str | None = None
    desktop_ckpt_id: str | None = None
    desktop_digest: str = ""
    desktop_graph_digest: str = ""
    current_desktop_ckpt_id: str | None = None
    current_desktop_digest: str = ""
    current_desktop_graph_digest: str = ""
    desktop_state_token: str = ""
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: str
    updated_at: str
    resolved_at: str | None = None


class LiteSyncDuplicateCandidateItem(BaseModel):
    source_board_id: str
    legacy_store_key: str
    legacy_target_board_id: str
    legacy_target_exists: bool
    legacy_deleted_at: str | None = None
    new_store_key: str
    new_target_board_id: str
    new_target_exists: bool
    shared_ckpt_ids: list[str] = Field(default_factory=list)
    has_independent_desktop_edits: bool = False


class LiteSyncConflictListResponse(BaseModel):
    conflicts: list[LiteSyncConflictItem]
    open_count: int
    duplicate_candidates: list[LiteSyncDuplicateCandidateItem] = Field(default_factory=list)


class ResolveLiteConflictRequest(BaseModel):
    resolution: Literal["keep_desktop", "accept_lite", "merged", "bind_existing", "keep_separate"]
    expected_conflict_revision: str | None = Field(default=None, max_length=128)
    expected_desktop_state_token: str | None = Field(default=None, max_length=128)
    expected_desktop_digest: str | None = Field(default=None, max_length=128)
    expected_desktop_ckpt_id: str | None = Field(default=None, max_length=128)
    expected_desktop_graph_digest: str | None = Field(default=None, max_length=128)
    title: str | None = Field(default=None, max_length=120)
    body: str | None = Field(default=None, max_length=50_000)
    mood: str | None = Field(default=None, max_length=40)
    energy: str | None = Field(default=None, max_length=40)
    graph: GraphStateModel | None = None


class ResolveLiteConflictResponse(BaseModel):
    conflict: LiteSyncConflictItem
    target_board_id: str
    active_ckpt_id: str | None = None


class LiteConflictDesktopSnapshotModel(BaseModel):
    board_exists: bool = True
    title: str = ""
    body: str = ""
    mood: str | None = None
    energy: str | None = None
    ckpt_id: str | None = None
    graph: GraphStateModel = Field(default_factory=GraphStateModel)


class LiteConflictLiteSnapshotModel(BaseModel):
    title: str = ""
    body: str = ""
    mood: str | None = None
    energy: str | None = None
    ckpt_id: str | None = None
    graph: GraphStateModel = Field(default_factory=GraphStateModel)
    source_graph_changed: bool = True
    unresolved_lite_doc_ids: list[str] = Field(default_factory=list)


class LiteConflictModifiedCardModel(BaseModel):
    node_id: str
    changed_fields: list[str] = Field(default_factory=list)
    desktop_node: GraphNodeModel
    lite_node: GraphNodeModel


class LiteConflictDiffModel(BaseModel):
    title_changed: bool = False
    body_changed: bool = False
    mood_changed: bool = False
    energy_changed: bool = False
    shared_unchanged_count: int = 0
    desktop_only_cards: list[GraphNodeModel] = Field(default_factory=list)
    lite_only_cards: list[GraphNodeModel] = Field(default_factory=list)
    modified_cards: list[LiteConflictModifiedCardModel] = Field(default_factory=list)
    desktop_only_paragraphs: list[str] = Field(default_factory=list)
    lite_only_paragraphs: list[str] = Field(default_factory=list)


class LiteConflictSuggestedMergeModel(BaseModel):
    title: str = ""
    body: str = ""
    mood: str | None = None
    energy: str | None = None
    graph: GraphStateModel = Field(default_factory=GraphStateModel)


class LiteConflictPreviewResponse(BaseModel):
    conflict: LiteSyncConflictItem
    desktop: LiteConflictDesktopSnapshotModel
    lite: LiteConflictLiteSnapshotModel
    diff: LiteConflictDiffModel
    suggested_merge: LiteConflictSuggestedMergeModel


class TriggerLiteSyncResponse(BaseModel):
    ok: bool = True
    scanned_stores: int = 0
    boards_created: int = 0
    boards_updated: int = 0
    checkpoints_imported: int = 0
    checkpoints_repaired: int = 0
    references_imported: int = 0
    inbox_imported: int = 0
    open_conflict_count: int = 0
    conflicts: list[dict[str, Any]] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


@router.post("/api/thinking/lite-sync", response_model=TriggerLiteSyncResponse)
def trigger_thinking_lite_sync(
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """桌面端按需增量拉取已登记的插件离线副库（画板、检查点、挂载文献与收件箱沉淀条目）。"""
    db = request.app.state.db
    summary = sync_lite_stores_to_db(db)
    return {
        "ok": True,
        "scanned_stores": int(summary.get("scanned_stores", 0)),
        "boards_created": int(summary.get("boards_created", 0)),
        "boards_updated": int(summary.get("boards_updated", 0)),
        "checkpoints_imported": int(summary.get("checkpoints_imported", 0)),
        "checkpoints_repaired": int(summary.get("checkpoints_repaired", 0)),
        "references_imported": int(summary.get("references_imported", 0)),
        "inbox_imported": int(summary.get("inbox_imported", 0)),
        "open_conflict_count": count_open_lite_sync_conflicts(db),
        "conflicts": list(summary.get("conflicts") or []),
        "errors": list(summary.get("errors") or []),
    }


@router.get("/api/thinking/lite-conflicts", response_model=LiteSyncConflictListResponse)
def get_thinking_lite_conflicts(
    request: Request,
    status: Literal["open", "resolved", "all"] = Query(default="open"),
    board_id: str | None = Query(default=None, max_length=128),
    limit: int | None = Query(default=None, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    include_body: bool = Query(default=True),
    counts_only: bool = Query(default=False),
    _: str = Depends(require_session),
) -> dict[str, Any]:
    db = request.app.state.db
    if counts_only:
        return {
            "conflicts": [],
            "open_count": count_open_lite_sync_conflicts(db),
            "duplicate_candidates": [],
        }
    conflicts = list_lite_sync_conflicts(
        db,
        status=status,
        board_id=board_id,
        limit=limit,
        offset=offset,
        include_body=include_body,
    )
    open_count = (
        len(conflicts)
        if status == "open" and not board_id and limit is None and offset == 0
        else count_open_lite_sync_conflicts(db)
    )
    return {
        "conflicts": conflicts,
        "open_count": open_count,
        "duplicate_candidates": find_duplicate_lite_board_candidates(db),
    }


@router.get(
    "/api/thinking/lite-conflicts/{conflict_id}/preview",
    response_model=LiteConflictPreviewResponse,
)
def get_thinking_lite_conflict_preview(
    conflict_id: str,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    try:
        return build_lite_conflict_preview(request.app.state.db, conflict_id)
    except LiteConflictNotFound as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post(
    "/api/thinking/lite-conflicts/{conflict_id}/resolve",
    response_model=ResolveLiteConflictResponse,
)
def resolve_thinking_lite_conflict(
    conflict_id: str,
    body: ResolveLiteConflictRequest,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    fields_set = body.model_fields_set
    try:
        return resolve_lite_sync_conflict(
            request.app.state.db,
            conflict_id,
            resolution=body.resolution,
            expected_conflict_revision=body.expected_conflict_revision,
            expected_desktop_state_token=body.expected_desktop_state_token,
            expected_desktop_digest=body.expected_desktop_digest,
            expected_desktop_ckpt_id=body.expected_desktop_ckpt_id,
            check_desktop_ckpt_id="expected_desktop_ckpt_id" in fields_set,
            expected_desktop_graph_digest=body.expected_desktop_graph_digest,
            title=body.title,
            body=body.body,
            mood=body.mood,
            energy=body.energy,
            graph=body.graph.to_wire_dict() if body.graph is not None else None,
        )
    except LiteConflictNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except LiteConflictError as exc:
        raise HTTPException(409, str(exc)) from exc


module = PensieveModule(name="thinking", routers=[router])
