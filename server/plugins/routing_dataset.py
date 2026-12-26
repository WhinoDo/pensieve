"""思考图谱路由与方案偏好数据集插件（Spec S1：捕获 / 查询 / 微调审核 / 批量授权 / 合流导出）。"""

from __future__ import annotations

import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from ..gateway_tuning import (
    get_gateway_tuning_status,
    sanitize_error_text,
    trigger_gateway_tuning_rollback,
    trigger_gateway_tuning_run,
)
from ..pensieve import PensieveModule
from ..routing_dataset import (
    DEFAULT_OWNER_ID,
    DEFAULT_PRUNE_RETRACT_WINDOW_SECONDS,
    GRAPH_CHOICE_QUESTION_ID,
    RoutingCaseConflict,
    RoutingCaseError,
    RoutingCaseNotFound,
    batch_review_routing_cases,
    build_ibis_option_weighing_record,
    build_merged_export_zip,
    build_sidecar_dismiss_record,
    build_sidecar_pin_records,
    build_wheel_diverge_escalation_record,
    build_wheel_noise_prune_record,
    compute_disagreement_score,
    export_merged_agentjev_cases,
    list_routing_cases,
    retract_recent_noise_prune_cases,
    sanitize_generator_model,
    update_routing_case,
    upsert_routing_case,
)
from ..schema import SchemaError
from ..thinking_graph import get_checkpoint
from ..auth import require_session
from .thinking import GraphNodeModel, GraphStateModel, _resolve_engine

router = APIRouter()


class IbisOptionInput(BaseModel):
    option_id: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=160)
    node_id: str | None = Field(default=None, max_length=64)
    pros_summary: list[str] = Field(default_factory=list, max_length=4)
    cons_summary: list[str] = Field(default_factory=list, max_length=4)
    pro_count: int | None = Field(default=None, ge=0)
    con_count: int | None = Field(default=None, ge=0)
    archived: bool = False
    kind: str | None = None
    origin: str | None = None
    stage: str | None = None
    personal_eligible: bool | None = None


class IbisOptionWeighingCapture(BaseModel):
    signal_kind: Literal["ibis_option_weighing"]
    diary_id: str = Field(min_length=1, max_length=128)
    issue_node_id: str = Field(min_length=1, max_length=64)
    selected_option_id: str = Field(min_length=1, max_length=64)
    graph: GraphStateModel | None = None
    options: list[IbisOptionInput] | None = None
    goal: str | None = Field(default=None, max_length=240)
    constraints: list[str] | None = None
    energy: str | None = Field(default=None, max_length=40)
    confidence_tier: Literal["close_call", "slight", "clear", "decisive"] = "clear"
    primary_prob: float | None = Field(default=None, ge=0.36, le=0.99)
    archived_option_ids: list[str] = Field(default_factory=list)
    raw_body: str | None = Field(default=None, max_length=200_000)
    revision_id: str | None = Field(default=None, max_length=128)
    ckpt_id: str | None = Field(default=None, max_length=64)
    gate_prediction: dict[str, Any] | None = None
    evidence: list[dict[str, Any]] | None = None
    generator_model: str | None = Field(default=None, max_length=256)
    initial_status: Literal["draft", "needs_review"] = "needs_review"


class WheelNoisePruneCapture(BaseModel):
    signal_kind: Literal["wheel_noise_prune"]
    diary_id: str = Field(min_length=1, max_length=128)
    node: GraphNodeModel
    raw_body: str = Field(min_length=1, max_length=200_000)
    body_retained: bool = True
    graph: GraphStateModel | None = None
    graph_summary: str | None = Field(default=None, max_length=2000)
    issue_node_id: str | None = Field(default=None, max_length=64)
    generator_model: str | None = Field(default=None, max_length=256)
    revision_id: str | None = Field(default=None, max_length=128)
    ckpt_id: str | None = Field(default=None, max_length=64)
    gate_prediction: dict[str, Any] | None = None
    evidence: list[dict[str, Any]] | None = None
    initial_status: Literal["draft", "needs_review"] = "needs_review"


class WheelDivergeEscalationCapture(BaseModel):
    signal_kind: Literal["wheel_diverge_escalation"]
    diary_id: str = Field(min_length=1, max_length=128)
    node: GraphNodeModel
    diverge_mode: Literal[
        "challenge",
        "diverge_challenge",
        "broad_explore",
        "drill_down",
        "diverge_drill",
        "actionize",
        "diverge_action",
    ]
    raw_body: str = Field(default="", max_length=200_000)
    graph: GraphStateModel | None = None
    graph_summary: str | None = Field(default=None, max_length=2000)
    gate_complexity: int | None = Field(default=None, ge=1, le=5)
    generator_model: str | None = Field(default=None, max_length=256)
    revision_id: str | None = Field(default=None, max_length=128)
    ckpt_id: str | None = Field(default=None, max_length=64)
    gate_prediction: dict[str, Any] | None = None
    evidence: list[dict[str, Any]] | None = None
    initial_status: Literal["draft", "needs_review"] = "needs_review"


class SidecarPinCapture(BaseModel):
    signal_kind: Literal["sidecar_pin"]
    diary_id: str = Field(min_length=1, max_length=128)
    node_id: str = Field(default="canvas", max_length=64)
    ref_id: str = Field(min_length=1, max_length=128)
    ref_title: str = Field(default="", max_length=160)
    ref_snippet: str = Field(default="", max_length=400)
    relation: Literal["similar_case", "view_shift", "archived_attempt"] = "similar_case"
    predicted_relation: Literal["similar_case", "view_shift", "archived_attempt"] | None = None
    relation_overridden: bool = False
    query: str = Field(default="", max_length=4000)
    raw_body: str = Field(default="", max_length=200_000)
    target_node: GraphNodeModel | None = None
    graph: GraphStateModel | None = None
    graph_summary: str | None = Field(default=None, max_length=2000)
    revision_id: str | None = Field(default=None, max_length=128)
    ckpt_id: str | None = Field(default=None, max_length=64)
    gate_prediction: dict[str, Any] | None = None
    evidence: list[dict[str, Any]] | None = None
    initial_status: Literal["draft", "needs_review"] = "needs_review"


class SidecarDismissCapture(BaseModel):
    signal_kind: Literal["sidecar_dismiss"]
    diary_id: str = Field(min_length=1, max_length=128)
    node_id: str = Field(default="canvas", max_length=64)
    ref_id: str = Field(min_length=1, max_length=128)
    ref_title: str = Field(default="", max_length=160)
    ref_snippet: str = Field(default="", max_length=400)
    query: str = Field(default="", max_length=4000)
    raw_body: str = Field(default="", max_length=200_000)
    target_node: GraphNodeModel | None = None
    revision_id: str | None = Field(default=None, max_length=128)
    ckpt_id: str | None = Field(default=None, max_length=64)
    gate_prediction: dict[str, Any] | None = None
    evidence: list[dict[str, Any]] | None = None
    initial_status: Literal["draft", "needs_review"] = "needs_review"


CaptureRoutingCaseRequest = Annotated[
    IbisOptionWeighingCapture
    | WheelNoisePruneCapture
    | WheelDivergeEscalationCapture
    | SidecarPinCapture
    | SidecarDismissCapture,
    Field(discriminator="signal_kind"),
]


class RoutingCaseItem(BaseModel):
    case_id: str
    owner_id: str
    diary_id: str
    revision_id: str | None = None
    ckpt_id: str | None = None
    group_id: str
    dedup_key: str
    workflow: Literal["graph_choice", "thinking_gate", "sidecar_rag"]
    signal_kind: Literal[
        "ibis_option_weighing",
        "wheel_diverge_escalation",
        "wheel_noise_prune",
        "sidecar_pin",
        "sidecar_dismiss",
    ]
    title: str
    source_title: str | None = None
    source_route: str | None = None
    source_node_ids: list[str]
    evidence: list[dict[str, Any]]
    state: dict[str, Any]
    questions: dict[str, Any]
    gold: dict[str, Any]
    gate_prediction: dict[str, Any] | None = None
    generator_model: str | None = None
    generator_tier: Literal["weak", "strong", "unknown"] = "unknown"
    review_mode: Literal["standard", "prune_disambiguate"] = "standard"
    default_batch_selected: bool = True
    retract_reason: str | None = None
    prune_resolution: Literal["confirm_no_card", "bad_model_output"] | None = None
    context_meta: dict[str, Any] = Field(default_factory=dict)
    disagreement_score: float
    status: Literal["draft", "needs_review", "approved", "rejected", "revoked", "source_stale"]
    training_authorized: bool
    case_version: int
    created_at: str
    updated_at: str


class RoutingCaseSummary(BaseModel):
    total: int
    group_count: int
    authorized_count: int
    authorized_group_count: int
    high_disagreement_count: int
    aligned_count: int
    noise_prune_pending_count: int = 0
    weak_generator_count: int = 0
    by_status: dict[str, int]
    by_workflow: dict[str, int]
    question_types: dict[str, int]
    authorized_question_types: dict[str, int]


class MirrorPredictionModel(BaseModel):
    available: bool = False
    source: Literal["sglang_decisions", "mock", "client_provided", "unavailable"] = "unavailable"
    question_id: str = GRAPH_CHOICE_QUESTION_ID
    predicted_option_id: str | None = None
    predicted_prob: float | None = None
    selected_option_id: str | None = None
    selected_prob: float | None = None
    probabilities: dict[str, float] = Field(default_factory=dict)
    aligned: bool | None = None
    disagreement_score: float | None = None
    gate_ms: float | None = None


class CaptureRoutingCaseResponse(BaseModel):
    captured: bool
    captured_count: int
    skipped_reason: str | None = None
    retracted_prune_ids: list[str] = Field(default_factory=list)
    cases: list[RoutingCaseItem]
    mirror_prediction: MirrorPredictionModel | None = None


class RetractNoisePruneRequest(BaseModel):
    diary_id: str = Field(min_length=1, max_length=128)
    trigger_action: Literal["manual_create", "sibling_edit", "regenerate", "diverge", "ibis_weighing"] = "regenerate"
    quote: str | None = Field(default=None, max_length=400)
    quote_hash: str | None = Field(default=None, max_length=64)
    node_id: str | None = Field(default=None, max_length=64)
    parent_node_id: str | None = Field(default=None, max_length=64)
    issue_node_id: str | None = Field(default=None, max_length=64)
    window_seconds: int = Field(default=DEFAULT_PRUNE_RETRACT_WINDOW_SECONDS, ge=1, le=300)
    match_diary_window: bool = False


class RetractNoisePruneResponse(BaseModel):
    retracted: bool
    retracted_count: int
    retracted_case_ids: list[str]
    cases: list[RoutingCaseItem]


class RoutingCaseListResponse(BaseModel):
    cases: list[RoutingCaseItem]
    summary: RoutingCaseSummary


class PatchRoutingCaseRequest(BaseModel):
    expected_case_version: int = Field(ge=1)
    selected_option_id: str | None = Field(default=None, max_length=64)
    confidence_tier: Literal["close_call", "slight", "clear", "decisive"] | None = None
    primary_prob: float | None = Field(default=None, ge=0.36, le=0.99)
    archived_option_ids: list[str] | None = None
    selected_relation: Literal["similar_case", "view_shift", "archived_attempt"] | None = None
    gold: dict[str, Any] | None = None
    action: Literal["approve", "reject", "revoke"] | None = None
    training_authorized: bool | None = None
    prune_resolution: Literal["confirm_no_card", "bad_model_output"] | None = None


class BatchReviewRoutingCasesRequest(BaseModel):
    case_ids: list[str] = Field(min_length=1, max_length=200)
    action: Literal["approve", "reject", "revoke", "authorize_training", "revoke_training"]
    training_authorized: bool = False
    expected_versions: dict[str, int] | None = None
    include_noise_prune: bool = False


class BatchReviewRoutingCasesResponse(BaseModel):
    updated_count: int
    action: Literal["approve", "reject", "revoke", "authorize_training", "revoke_training"]
    training_authorized: bool
    cases: list[RoutingCaseItem]
    summary: RoutingCaseSummary


class ExportRoutingCasesRequest(BaseModel):
    include_judgments: bool = True
    include_routing: bool = True
    diary_ids: list[str] | None = None
    workflows: list[Literal["personal_choice", "graph_choice", "thinking_gate", "sidecar_rag"]] | None = None
    response_format: Literal["json", "zip", "jsonl"] = "json"


class ExportRoutingCasesResponse(BaseModel):
    cases_jsonl: str
    cases: list[dict[str, str]]
    manifest: dict[str, Any]
    case_count: int
    question_count: int
    group_count: int


def _translate_routing_error(exc: Exception) -> HTTPException:
    if isinstance(exc, RoutingCaseNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, RoutingCaseConflict):
        return HTTPException(status_code=409, detail={"code": exc.code, "message": exc.message})
    if isinstance(exc, (RoutingCaseError, SchemaError)):
        return HTTPException(status_code=422, detail=str(exc))
    raise exc


def _resolve_generator_model(
    request: Request,
    explicit_model: str | None,
    ckpt_id: str | None,
) -> str | None:
    """按 显式入参 → 检查点指标 → 当前思考引擎主模型 顺序解析并脱敏生成模型名。"""
    cleaned = sanitize_generator_model(explicit_model)
    if cleaned:
        return cleaned
    if ckpt_id:
        ckpt = get_checkpoint(request.app.state.db, ckpt_id)
        if ckpt and isinstance(ckpt.get("metrics"), dict):
            from_ckpt = sanitize_generator_model(ckpt["metrics"].get("generator_model"))
            if from_ckpt:
                return from_ckpt
    try:
        engine = _resolve_engine(request)
        stream_client = getattr(engine, "stream_client", None)
        model_attr = getattr(stream_client, "model", None)
        if isinstance(model_attr, str) and model_attr.strip():
            return sanitize_generator_model(model_attr)
        if stream_client is not None and type(stream_client).__name__ == "MockThinkingEngine":
            return "mock"
    except Exception as exc:
        logging.getLogger(__name__).debug(
            "resolve_generator_model_fallback error=%s", type(exc).__name__
        )
    return None


async def _resolve_ibis_mirror_prediction(
    request: Request,
    rec: dict[str, Any],
    client_gate_prediction: dict[str, Any] | None,
) -> dict[str, Any]:
    """在本人拍板锁定后解析或向 :30001 探测 0.6B 方案预判分布，并同步刷新纠偏分。"""
    gold_entry = rec["gold"].get(GRAPH_CHOICE_QUESTION_ID) or {}
    selected_ans = str(gold_entry.get("answer") or "")
    gold_probs = gold_entry.get("probabilities") if isinstance(gold_entry.get("probabilities"), dict) else {}
    selected_prob = round(float(gold_probs.get(selected_ans, 0.0)), 4) if selected_ans in gold_probs else None

    question_spec = rec["questions"].get(GRAPH_CHOICE_QUESTION_ID) or {}
    criteria = question_spec.get("criteria") if isinstance(question_spec.get("criteria"), dict) else {}
    option_keys = [str(k) for k in criteria.keys()]

    # 1) 若调用方显式传入了非 fallback 的 endorsed_action 概率分布，直接复用
    if (
        isinstance(client_gate_prediction, dict)
        and client_gate_prediction.get("fallback") is not True
        and GRAPH_CHOICE_QUESTION_ID in client_gate_prediction
    ):
        raw_entry = client_gate_prediction.get(GRAPH_CHOICE_QUESTION_ID)
        raw_probs = (
            raw_entry.get("probabilities")
            if isinstance(raw_entry, dict) and isinstance(raw_entry.get("probabilities"), dict)
            else raw_entry if isinstance(raw_entry, dict) else None
        )
        if isinstance(raw_probs, dict) and option_keys:
            valid = {
                k: float(raw_probs[k])
                for k in option_keys
                if k in raw_probs
                and not isinstance(raw_probs[k], bool)
                and isinstance(raw_probs[k], (int, float))
                and float(raw_probs[k]) >= 0.0
            }
            tot = sum(valid.values())
            if len(valid) == len(option_keys) and tot > 0.0:
                norm = {k: valid[k] / tot for k in option_keys}
                pred_oid = max(option_keys, key=lambda k: norm[k])
                return {
                    "available": True,
                    "source": "client_provided",
                    "question_id": GRAPH_CHOICE_QUESTION_ID,
                    "predicted_option_id": pred_oid,
                    "predicted_prob": round(norm[pred_oid], 4),
                    "selected_option_id": selected_ans or None,
                    "selected_prob": selected_prob,
                    "probabilities": {k: round(norm[k], 4) for k in option_keys},
                    "aligned": pred_oid == selected_ans,
                    "disagreement_score": rec["disagreement_score"],
                    "gate_ms": None,
                }

    # 2) 在线探测本地 :30001 /v1/decisions（或 Mock 引擎）
    probed: dict[str, Any] | None = None
    try:
        engine = _resolve_engine(request)
        gate_client = getattr(engine, "gate_client", None)
        predict_fn = getattr(gate_client, "predict_graph_choice", None)
        if callable(predict_fn):
            probed = await predict_fn(state_obj=rec["state"], questions=rec["questions"])
    except Exception as exc:
        logging.getLogger(__name__).debug("predict_graph_choice_probe_error=%s", type(exc).__name__)

    if isinstance(probed, dict) and isinstance(probed.get("probabilities"), dict) and option_keys:
        probs_map: dict[str, float] = probed["probabilities"]
        merged_gp = dict(client_gate_prediction or {})
        merged_gp[GRAPH_CHOICE_QUESTION_ID] = {"probabilities": probs_map}
        merged_gp["choice_source"] = str(probed.get("source") or "sglang_decisions")
        if probed.get("gate_ms") is not None:
            merged_gp["choice_gate_ms"] = probed["gate_ms"]
        merged_gp["fallback"] = False
        rec["gate_prediction"] = merged_gp
        rec["disagreement_score"] = compute_disagreement_score(
            rec["questions"],
            rec["gold"],
            merged_gp,
        )
        pred_oid = str(probed.get("predicted_option_id") or max(option_keys, key=lambda k: float(probs_map.get(k, 0.0))))
        pred_prob = round(float(probs_map.get(pred_oid, probed.get("predicted_prob") or 0.0)), 4)
        src_raw = str(probed.get("source") or "sglang_decisions")
        src: Literal["sglang_decisions", "mock", "client_provided", "unavailable"] = (
            "mock" if src_raw == "mock" else "sglang_decisions"
        )
        return {
            "available": True,
            "source": src,
            "question_id": GRAPH_CHOICE_QUESTION_ID,
            "predicted_option_id": pred_oid,
            "predicted_prob": pred_prob,
            "selected_option_id": selected_ans or None,
            "selected_prob": selected_prob,
            "probabilities": {k: round(float(probs_map.get(k, 0.0)), 4) for k in option_keys},
            "aligned": pred_oid == selected_ans,
            "disagreement_score": rec["disagreement_score"],
            "gate_ms": float(probed["gate_ms"]) if probed.get("gate_ms") is not None else None,
        }

    return {
        "available": False,
        "source": "unavailable",
        "question_id": GRAPH_CHOICE_QUESTION_ID,
        "predicted_option_id": None,
        "predicted_prob": None,
        "selected_option_id": selected_ans or None,
        "selected_prob": selected_prob,
        "probabilities": {},
        "aligned": None,
        "disagreement_score": rec["disagreement_score"],
        "gate_ms": None,
    }


@router.post("/api/thinking/routing-cases/capture", response_model=CaptureRoutingCaseResponse)
async def capture_thinking_routing_case(
    body: CaptureRoutingCaseRequest,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """接收画布微交互信号并按 ``dedup_key`` 幂等暂存待审样本（恒为 ``training_authorized = False``）。"""
    db = request.app.state.db
    try:
        records: list[dict[str, Any]] = []
        skipped_reason: str | None = None
        retracted_prune_ids: list[str] = []
        mirror_prediction: dict[str, Any] | None = None

        if isinstance(body, IbisOptionWeighingCapture):
            opts_dicts: list[dict[str, Any]] | None = None
            if body.options is not None:
                opts_dicts = [o.model_dump(exclude_none=True) for o in body.options]
            rec = build_ibis_option_weighing_record(
                diary_id=body.diary_id,
                issue_node_id=body.issue_node_id,
                selected_option_id=body.selected_option_id,
                graph=body.graph.to_wire_dict() if body.graph is not None else None,
                options=opts_dicts,
                goal=body.goal,
                constraints=body.constraints,
                energy=body.energy,
                confidence_tier=body.confidence_tier,
                primary_prob=body.primary_prob,
                archived_option_ids=body.archived_option_ids,
                raw_body=body.raw_body,
                revision_id=body.revision_id,
                ckpt_id=body.ckpt_id,
                gate_prediction=body.gate_prediction,
                evidence=body.evidence,
                generator_model=_resolve_generator_model(request, body.generator_model, body.ckpt_id),
            )
            mirror_prediction = await _resolve_ibis_mirror_prediction(
                request,
                rec,
                body.gate_prediction,
            )
            records = [rec]
            retracted = retract_recent_noise_prune_cases(
                db,
                diary_id=body.diary_id,
                owner_id=DEFAULT_OWNER_ID,
                trigger_action="ibis_weighing",
                issue_node_id=body.issue_node_id,
            )
            retracted_prune_ids = retracted["retracted_case_ids"]
        elif isinstance(body, WheelNoisePruneCapture):
            rec = build_wheel_noise_prune_record(
                diary_id=body.diary_id,
                node=body.node.model_dump(exclude_none=True),
                raw_body=body.raw_body,
                body_retained=body.body_retained,
                graph=body.graph.to_wire_dict() if body.graph is not None else None,
                graph_summary=body.graph_summary,
                issue_node_id=body.issue_node_id,
                generator_model=_resolve_generator_model(request, body.generator_model, body.ckpt_id),
                revision_id=body.revision_id,
                ckpt_id=body.ckpt_id,
                gate_prediction=body.gate_prediction,
                evidence=body.evidence,
            )
            if rec is None:
                skipped_reason = "body_not_retained"
            else:
                records = [rec]
        elif isinstance(body, WheelDivergeEscalationCapture):
            rec = build_wheel_diverge_escalation_record(
                diary_id=body.diary_id,
                node=body.node.model_dump(exclude_none=True),
                diverge_mode=body.diverge_mode,
                raw_body=body.raw_body,
                graph=body.graph.to_wire_dict() if body.graph is not None else None,
                graph_summary=body.graph_summary,
                gate_complexity=body.gate_complexity,
                generator_model=_resolve_generator_model(request, body.generator_model, body.ckpt_id),
                revision_id=body.revision_id,
                ckpt_id=body.ckpt_id,
                gate_prediction=body.gate_prediction,
                evidence=body.evidence,
            )
            if rec is None:
                skipped_reason = "already_high_complexity"
            else:
                records = [rec]
            # 对同节点/同议题触发发散也自动抵消 30s 内刚暂存的删废卡草稿
            retracted = retract_recent_noise_prune_cases(
                db,
                diary_id=body.diary_id,
                owner_id=DEFAULT_OWNER_ID,
                trigger_action="diverge",
                node_id=body.node.id,
                parent_node_id=body.node.parent_id,
                quote=body.node.evidence.quote if body.node.evidence else None,
            )
            retracted_prune_ids = retracted["retracted_case_ids"]
        elif isinstance(body, SidecarPinCapture):
            records = build_sidecar_pin_records(
                diary_id=body.diary_id,
                node_id=body.node_id,
                ref_id=body.ref_id,
                ref_title=body.ref_title,
                ref_snippet=body.ref_snippet,
                relation=body.relation,
                predicted_relation=body.predicted_relation,
                relation_overridden=body.relation_overridden,
                query=body.query,
                raw_body=body.raw_body,
                target_node=body.target_node.model_dump(exclude_none=True) if body.target_node is not None else None,
                graph=body.graph.to_wire_dict() if body.graph is not None else None,
                graph_summary=body.graph_summary,
                revision_id=body.revision_id,
                ckpt_id=body.ckpt_id,
                gate_prediction=body.gate_prediction,
                evidence=body.evidence,
            )
        else:
            rec = build_sidecar_dismiss_record(
                diary_id=body.diary_id,
                node_id=body.node_id,
                ref_id=body.ref_id,
                ref_title=body.ref_title,
                ref_snippet=body.ref_snippet,
                query=body.query,
                raw_body=body.raw_body,
                target_node=body.target_node.model_dump(exclude_none=True) if body.target_node is not None else None,
                revision_id=body.revision_id,
                ckpt_id=body.ckpt_id,
                gate_prediction=body.gate_prediction,
                evidence=body.evidence,
            )
            records = [rec]

        saved = [
            upsert_routing_case(
                db,
                rec,
                owner_id=DEFAULT_OWNER_ID,
                initial_status=body.initial_status,
            )
            for rec in records
        ]
        return {
            "captured": len(saved) > 0,
            "captured_count": len(saved),
            "skipped_reason": skipped_reason,
            "retracted_prune_ids": retracted_prune_ids,
            "cases": saved,
            "mirror_prediction": mirror_prediction,
        }
    except (RoutingCaseNotFound, RoutingCaseConflict, RoutingCaseError, SchemaError) as exc:
        raise _translate_routing_error(exc) from exc


@router.post("/api/thinking/routing-cases/retract-prune", response_model=RetractNoisePruneResponse)
def retract_thinking_noise_prune(
    body: RetractNoisePruneRequest,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """30s 交互自抵消：删卡后短时间内手动建卡、改同级卡或重生成时自动撤销刚暂存的删废卡草稿。"""
    try:
        return retract_recent_noise_prune_cases(
            request.app.state.db,
            diary_id=body.diary_id,
            owner_id=DEFAULT_OWNER_ID,
            trigger_action=body.trigger_action,
            quote=body.quote,
            quote_hash=body.quote_hash,
            node_id=body.node_id,
            parent_node_id=body.parent_node_id,
            issue_node_id=body.issue_node_id,
            window_seconds=body.window_seconds,
            match_diary_window=body.match_diary_window,
        )
    except (RoutingCaseError, SchemaError) as exc:
        raise _translate_routing_error(exc) from exc


@router.get("/api/thinking/routing-cases", response_model=RoutingCaseListResponse)
def get_thinking_routing_cases(
    request: Request,
    diary_id: str | None = Query(default=None, max_length=128),
    status: str | None = Query(default=None, max_length=32),
    workflow: str | None = Query(default=None, max_length=32),
    limit: int = Query(default=200, ge=1, le=1000),
    summary_only: bool = Query(default=False),
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """按纠偏价值分降序查询待审/已审路由与图谱方案样本，附带三题型覆盖度统计（支持 summary_only 折叠态轻载快路径）。"""
    try:
        return list_routing_cases(
            request.app.state.db,
            owner_id=DEFAULT_OWNER_ID,
            diary_id=diary_id,
            status=status,
            workflow=workflow,
            limit=limit,
            summary_only=summary_only,
        )
    except (RoutingCaseError, SchemaError) as exc:
        raise _translate_routing_error(exc) from exc


@router.patch("/api/thinking/routing-cases/{case_id}", response_model=RoutingCaseItem)
def patch_thinking_routing_case(
    case_id: str,
    body: PatchRoutingCaseRequest,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """调整软倾向滑块、修正旁路关系标签或单条审核/训练授权（乐观锁校验）。"""
    try:
        return update_routing_case(
            request.app.state.db,
            case_id,
            owner_id=DEFAULT_OWNER_ID,
            expected_case_version=body.expected_case_version,
            selected_option_id=body.selected_option_id,
            confidence_tier=body.confidence_tier,
            primary_prob=body.primary_prob,
            archived_option_ids=body.archived_option_ids,
            selected_relation=body.selected_relation,
            gold=body.gold,
            action=body.action,
            training_authorized=body.training_authorized,
            prune_resolution=body.prune_resolution,
        )
    except (RoutingCaseNotFound, RoutingCaseConflict, RoutingCaseError, SchemaError) as exc:
        raise _translate_routing_error(exc) from exc


@router.post("/api/thinking/routing-cases/batch-review", response_model=BatchReviewRoutingCasesResponse)
def batch_review_thinking_routing_cases(
    body: BatchReviewRoutingCasesRequest,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """一键批量批准/驳回/撤销，并显式记录独立的训练授权开关（默认拦截删废卡防止一键误批）。"""
    try:
        return batch_review_routing_cases(
            request.app.state.db,
            owner_id=DEFAULT_OWNER_ID,
            case_ids=body.case_ids,
            action=body.action,
            training_authorized=body.training_authorized,
            expected_versions=body.expected_versions,
            include_noise_prune=body.include_noise_prune,
        )
    except (RoutingCaseNotFound, RoutingCaseConflict, RoutingCaseError, SchemaError) as exc:
        raise _translate_routing_error(exc) from exc


@router.post(
    "/api/thinking/routing-cases/export",
    response_model=ExportRoutingCasesResponse,
    responses={
        200: {
            "content": {
                "application/zip": {"schema": {"type": "string", "format": "binary"}},
                "application/jsonl": {"schema": {"type": "string"}},
            }
        }
    },
)
def export_thinking_routing_cases(
    body: ExportRoutingCasesRequest,
    request: Request,
    _: str = Depends(require_session),
) -> Any:
    """双通道防泄漏合流导出：合并已授权原生 JudgmentCase 与 thinking_routing_cases。"""
    try:
        result = export_merged_agentjev_cases(
            request.app.state.db,
            owner_id=DEFAULT_OWNER_ID,
            include_judgments=body.include_judgments,
            include_routing=body.include_routing,
            diary_ids=body.diary_ids,
            workflows=list(body.workflows) if body.workflows is not None else None,
        )
        if body.response_format == "zip":
            content = build_merged_export_zip(result)
            return Response(
                content=content,
                media_type="application/zip",
                headers={"Content-Disposition": 'attachment; filename="agentjev_merged_export.zip"'},
            )
        if body.response_format == "jsonl":
            return Response(
                content=result["cases_jsonl"],
                media_type="application/jsonl; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="agentjev_cases.jsonl"'},
            )
        return result
    except (RoutingCaseError, SchemaError) as exc:
        raise _translate_routing_error(exc) from exc


class GatewayReplayDiffItem(BaseModel):
    item_id: str
    workflow: str | None = None
    question_id: str | None = None
    question_type: str | None = None
    gold_answer: str | None = None
    before_predicted: str | None = None
    before_prob: float | None = None
    after_predicted: str | None = None
    after_prob: float | None = None
    flipped: bool = False
    aligned_after: bool = False


class GatewayTuningRunSummary(BaseModel):
    run_id: str
    created_at: str
    status: str
    active_version: str
    duration_seconds: float
    backend: str
    device: str
    num_steps: int
    anchor_mix_ratio: float
    temperature_before: float
    temperature_after: float
    personal_dev_ce_before: float | None = None
    personal_dev_ce_after: float | None = None
    personal_dev_gain: float | None = None
    anchor_dev_ce_before: float | None = None
    anchor_dev_ce_after: float | None = None
    anchor_dev_drift: float | None = None
    quality_passed: bool
    quality_reasons: list[str] = Field(default_factory=list)
    probe_passed: bool | None = None
    probe_latency_ms: float | None = None
    probe_reason: str | None = None
    overall_passed: bool
    reloaded: bool
    rollback_performed: bool
    before_after_replay: list[GatewayReplayDiffItem] = Field(default_factory=list)


class GatewayTuningStatusResponse(BaseModel):
    active_version: str
    decision_model: str
    decision_endpoint_configured: bool
    anchor_seed_ready: bool
    running: bool
    can_train: bool
    min_groups_required: int
    recommended_cases: int
    recommended_groups: int
    authorized_summary: dict[str, Any]
    hardware: dict[str, Any]
    latest_run: GatewayTuningRunSummary | None = None
    recent_runs: list[GatewayTuningRunSummary] = Field(default_factory=list)


class RunGatewayTuningRequest(BaseModel):
    backend: Literal["auto", "toy", "torch"] = "auto"
    num_steps: int = Field(default=60, ge=5, le=400)
    anchor_mix_ratio: float = Field(default=3.0, ge=0.0, le=10.0)
    max_anchor_drift: float = Field(default=0.03, ge=0.0, le=0.5)
    hot_reload: bool = True


class RunGatewayTuningResponse(BaseModel):
    ok: bool
    run: GatewayTuningRunSummary | None = None
    status: GatewayTuningStatusResponse


class RollbackGatewayTuningResponse(BaseModel):
    ok: bool
    active_version: str
    reloaded_remote: bool
    probe_passed: bool | None = None
    probe_latency_ms: float | None = None
    reason: str
    status: GatewayTuningStatusResponse


@router.get("/api/thinking/gateway-tuning/status", response_model=GatewayTuningStatusResponse)
def read_gateway_tuning_status(
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """查询 0.6B 认知网关挂载版本、已授权三题型样本进度与最近微调门禁指标。"""
    try:
        return get_gateway_tuning_status(request.app.state.db, owner_id=DEFAULT_OWNER_ID)
    except (RoutingCaseError, SchemaError) as exc:
        raise _translate_routing_error(exc) from exc
    except (ValueError, FileNotFoundError, ModuleNotFoundError) as exc:
        raise HTTPException(status_code=422, detail=sanitize_error_text(str(exc))) from exc


@router.post("/api/thinking/gateway-tuning/run", response_model=RunGatewayTuningResponse)
def run_gateway_tuning(
    body: RunGatewayTuningRequest,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """执行 0.6B 认知网关 3:1 锚定混训、温度校准、双门禁验证与热重载。"""
    try:
        transport = getattr(request.app.state, "gateway_tuning_transport", None)
        return trigger_gateway_tuning_run(
            request.app.state.db,
            owner_id=DEFAULT_OWNER_ID,
            backend=body.backend,
            num_steps=body.num_steps,
            anchor_mix_ratio=body.anchor_mix_ratio,
            max_anchor_drift=body.max_anchor_drift,
            hot_reload=body.hot_reload,
            transport=transport,
        )
    except (RoutingCaseNotFound, RoutingCaseConflict, RoutingCaseError, SchemaError) as exc:
        raise _translate_routing_error(exc) from exc
    except (ValueError, FileNotFoundError, ModuleNotFoundError) as exc:
        raise HTTPException(status_code=422, detail=sanitize_error_text(str(exc))) from exc


@router.post("/api/thinking/gateway-tuning/rollback", response_model=RollbackGatewayTuningResponse)
def rollback_gateway_tuning(
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """一键原子回退 :30001 决策网关至初始通用基线模型并自检。"""
    try:
        transport = getattr(request.app.state, "gateway_tuning_transport", None)
        return trigger_gateway_tuning_rollback(
            request.app.state.db,
            owner_id=DEFAULT_OWNER_ID,
            transport=transport,
        )
    except (RoutingCaseNotFound, RoutingCaseConflict, RoutingCaseError, SchemaError) as exc:
        raise _translate_routing_error(exc) from exc
    except (ValueError, FileNotFoundError, ModuleNotFoundError) as exc:
        raise HTTPException(status_code=422, detail=sanitize_error_text(str(exc))) from exc


module = PensieveModule(name="routing_dataset", routers=[router])
