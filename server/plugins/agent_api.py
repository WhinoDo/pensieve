"""面向 Claude Code 等外部 AI Agent 的受控 HTTP 接口插件。"""

from __future__ import annotations

import asyncio
import base64
import binascii
from datetime import date as date_type, datetime, timezone
import functools
import hashlib
import importlib.util
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import threading
from typing import Any, Literal
from urllib.parse import urlparse
import uuid

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request
import httpx
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from .. import inbox_extract
from ..mcp_registry import (
    APP_RESOURCE_MIME,
    APP_RESOURCE_URI,
    build_mcp_manifest,
    read_mcp_app_html,
)
from ..memory.reference_store import (
    attach_reference_to_node,
    get_reference_document_detail,
    list_export_reference_citations,
    load_board_reference_lookup,
)
from ..thinking_io import (
    ThinkingIOError,
    export_board_payload,
    import_board_payload,
    render_board_svg,
)

from ..agent_service import (
    AgentModelUnavailableError,
    _SUMMARIZE_CANCEL_EVENT,
    build_claude_mcp_command,
    collect_diverged_cards,
    collect_thinking_cards,
    get_agent_endpoint_info,
    get_latest_board_snapshot,
    ingest_inbox_knowledge,
    resolve_bridge_assets_dir,
    summarize_with_runtime,
)
from ..capture import CaptureError, save_capture
from ..inbox import list_inbox
from ..judgments.api_schema import AcceptedSpan, CaptureRequest
from ..pensieve import PensieveModule
from ..schema import SchemaError
from ..spans import SpanRangeError
from ..thinking_graph import (
    MAX_AI_REVIEW_CHARS,
    MAX_EDGE_ID_CHARS,
    MAX_EDGE_RELATION_CHARS,
    MAX_ICON_CHARS,
    MAX_LABEL_CHARS,
    MAX_LATEX_CHARS,
    MAX_NODE_ID_CHARS,
    MAX_NOTE_CHARS,
    recall_desktop_pitfalls as _recall_desktop_pitfalls,
    MAX_TAG_CHARS,
    ThinkingBoardError,
    ThinkingBoardNotFound,
    ThinkingTopology,
    VALID_CARD_KINDS,
    VALID_DEV_STATUSES,
    VALID_NODE_ORIGINS,
    VALID_NODE_STAGES,
    apply_graph_op,
    apply_graph_ops_batch,
    clean_card_icon,
    clean_card_tag,
    clean_latex_expression,
    create_checkpoint,
    create_thinking_board,
    describe_engine_runtime,
    get_thinking_board,
    list_checkpoints,
    list_thinking_boards,
    normalize_graph_state,
    update_checkpoint_graph_in_place,
    update_thinking_board,
    validate_evidence,
)
from ..auth import require_session
from .thinking import GraphStateModel, WorkspaceSearchResponse, _resolve_engine, search_workspace_knowledge
from tools.pensieve_lite_store import (
    build_pitfall_recall_ops,
    parse_diagnostic_to_graph_ops,
    project_agent_board_view_connected,
)

router = APIRouter()

AgentScope = Literal["read", "write", "ai", "screen"]

_CAPTURE_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_SCREENSHOT_BYTES = 4 * 1024 * 1024


def _resolve_desktop_capture_bridge() -> tuple[str, str] | None:
    """读取桌面端主进程通过环境变量注入的内部环回截图桥接地址与单次令牌。"""
    raw_url = os.environ.get("PENSIEVE_DESKTOP_CAPTURE_URL", "").strip().rstrip("/")
    token = os.environ.get("PENSIEVE_DESKTOP_CAPTURE_TOKEN", "").strip()
    if not raw_url or not token:
        return None
    try:
        parsed = urlparse(raw_url)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    if (parsed.hostname or "").strip().lower() not in _CAPTURE_LOOPBACK_HOSTS:
        return None
    return raw_url, token

_CAPTURE_STATUS_BY_CODE = {
    "entity_deleted": 404,
    "source_invalidated": 410,
    "version_conflict": 409,
    "operation_key_reused": 409,
    "invalid_request": 422,
}


# —— 令牌鉴权（仅接受 Authorization: Bearer psv_...，严禁回退 Cookie） ————


def _extract_bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization")
    if not header:
        return None
    parts = header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def _authenticate_agent(request: Request) -> dict[str, Any]:
    raw_token = _extract_bearer_token(request)
    if not raw_token:
        raise HTTPException(
            status_code=401,
            detail={"code": "agent_token_missing", "message": "缺少 Authorization: Bearer <token> 凭据"},
        )
    token_record = request.app.state.db.verify_agent_token(raw_token)
    if token_record is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "agent_token_invalid", "message": "Agent 令牌无效或已吊销"},
        )
    return token_record


def _assert_token_scopes(token_record: dict[str, Any], *required_scopes: AgentScope) -> None:
    granted = set(token_record.get("scopes") or [])
    missing = [scope for scope in required_scopes if scope not in granted]
    if missing:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "agent_scope_denied",
                "message": f"当前令牌缺少所需权限：{', '.join(missing)}",
                "missing_scopes": missing,
            },
        )


def require_agent_scope(*required_scopes: AgentScope):
    def _dep(request: Request) -> dict[str, Any]:
        record = _authenticate_agent(request)
        _assert_token_scopes(record, *required_scopes)
        return record

    return _dep


# —— 应用内令牌管理模型与路由（仅限桌面内部会话 / Web 登录会话） ————


class AgentEndpointInfo(BaseModel):
    host: str
    port: int
    base_url: str
    mode: str
    endpoint_file: str
    bridge_script_path: str
    skill_path: str
    python_command: str
    mcp_command_template: str


class AgentTokenItem(BaseModel):
    id: str
    label: str
    token_prefix: str
    scopes: list[AgentScope]
    created_at: str
    last_used_at: str | None = None
    revoked_at: str | None = None


class AgentTokensListResponse(BaseModel):
    endpoint: AgentEndpointInfo
    tokens: list[AgentTokenItem]


class CreateAgentTokenRequest(BaseModel):
    label: str = Field(min_length=1, max_length=80)
    scopes: list[AgentScope] = Field(default_factory=lambda: ["read", "write", "ai"], min_length=1, max_length=4)


class CreateAgentTokenResponse(BaseModel):
    token: AgentTokenItem
    raw_token: str
    claude_mcp_command: str
    endpoint: AgentEndpointInfo


class RevokeAgentTokenResponse(BaseModel):
    ok: bool = True
    token: AgentTokenItem


@router.get("/api/agent-tokens", response_model=AgentTokensListResponse)
def list_agent_tokens_route(
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    endpoint = get_agent_endpoint_info(request)
    tokens = request.app.state.db.list_agent_tokens()
    return {"endpoint": endpoint, "tokens": tokens}


@router.post("/api/agent-tokens", response_model=CreateAgentTokenResponse, status_code=201)
def create_agent_token_route(
    body: CreateAgentTokenRequest,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    try:
        created = request.app.state.db.create_agent_token(body.label, body.scopes)
    except SchemaError as exc:
        raise HTTPException(422, str(exc)) from exc
    raw_token = str(created.pop("raw_token"))
    endpoint = get_agent_endpoint_info(request)
    claude_cmd = build_claude_mcp_command(
        python_command=endpoint["python_command"],
        script_path=endpoint["bridge_script_path"],
        raw_token=raw_token,
    )
    return {
        "token": created,
        "raw_token": raw_token,
        "claude_mcp_command": claude_cmd,
        "endpoint": endpoint,
    }


@router.delete("/api/agent-tokens/{token_id}", response_model=RevokeAgentTokenResponse)
def revoke_agent_token_route(
    token_id: str,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    revoked = request.app.state.db.revoke_agent_token(token_id)
    if revoked is None:
        raise HTTPException(404, "Agent 令牌不存在")
    return {"ok": True, "token": revoked}


# —— 外部 Agent 业务模型与路由（/api/agent/v1/*） ——————————


class AgentContextResponse(BaseModel):
    ok: bool = True
    token_label: str
    scopes: list[AgentScope]
    capabilities: dict[str, Any]
    today: dict[str, Any]
    boards: list[dict[str, Any]]
    inbox_recent: list[dict[str, Any]]


class AgentBoardDetailResponse(BaseModel):
    ok: bool = True
    board: dict[str, Any]
    active_ckpt_id: str | None = None
    checkpoint_count: int
    view: Literal["full", "outline", "open_blockers"] = "full"
    outline_markdown: str | None = None
    open_blockers: list[dict[str, Any]] | None = None
    graph: dict[str, Any]
    references: list[dict[str, Any]]


class UpsertBoardRequest(BaseModel):
    board_id: str | None = Field(default=None, max_length=128)
    title: str | None = Field(default=None, max_length=120)
    body: str = Field(default="", max_length=50_000)
    mode: Literal["append", "replace"] = "append"
    mood: str | None = Field(default=None, max_length=40)
    energy: str | None = Field(default=None, max_length=40)


class UpsertBoardResponse(BaseModel):
    ok: bool = True
    created: bool
    mode: Literal["append", "replace"]
    board: dict[str, Any]
    checkpoint_id: str | None = None
    graph: dict[str, Any] = Field(default_factory=lambda: {"nodes": [], "edges": []})


class AddInboxRequest(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    content: str = Field(min_length=1, max_length=200_000)
    kb_mode: Literal["context", "sidecar", "off"] = "sidecar"
    source_path: str | None = Field(default=None, max_length=2048)


class AddInboxResponse(BaseModel):
    ok: bool = True
    added: int
    skipped: int
    doc_id: str | None = None
    batch_id: str | None = None
    document: dict[str, Any] | None = None


class AppendDiaryRequest(BaseModel):
    content: str = Field(min_length=1, max_length=20_000)
    diary_date: str | None = Field(default=None, max_length=10)
    trigger_capture: bool = False
    idempotency_key: str | None = Field(default=None, max_length=128)


class AppendDiaryResponse(BaseModel):
    ok: bool = True
    diary_id: str
    diary_date: str
    created: bool
    draft_version: int
    body_chars: int
    capture: dict[str, Any] | None = None


class GenerateCardsRequest(BaseModel):
    text: str | None = Field(default=None, max_length=200_000)
    board_id: str | None = Field(default=None, max_length=128)
    persist_board_id: str | None = Field(default=None, max_length=128)
    current_graph: GraphStateModel | None = None
    topology_override: ThinkingTopology | None = None
    mood: str | None = Field(default=None, max_length=40)
    energy: str | None = Field(default=None, max_length=40)


class GenerateCardsResponse(BaseModel):
    ok: bool = True
    partial: bool = False
    completion_reason: Literal["completed", "skipped", "failed", "cancelled"] = "completed"
    board_id: str | None = None
    board: dict[str, Any] | None = None
    persisted: bool
    ckpt_id: str | None = None
    checkpoint_id: str | None = None
    nodes: list[dict[str, Any]]
    edges: list[dict[str, Any]]
    graph: dict[str, Any] = Field(default_factory=lambda: {"nodes": [], "edges": []})
    ops_count: int
    gate: dict[str, Any] | None = None
    rag_hints: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    diagnostic_ids: list[str] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)


class DivergeCardRequest(BaseModel):
    board_id: str | None = Field(default=None, max_length=128)
    target_node_id: str = Field(min_length=1, max_length=64)
    prompt: str = Field(default="", max_length=4000)
    body: str = Field(default="", max_length=200_000)
    current_graph: GraphStateModel | None = None
    mode: Literal["free_prompt", "drill_down", "challenge", "actionize", "broad_explore"] = "drill_down"
    engine_tier: Literal["local", "deep_api", "auto"] = "local"
    persist: bool = False
    extra_doc_ids: list[str] = Field(default_factory=list, max_length=8)


class DivergeCardResponse(BaseModel):
    ok: bool = True
    partial: bool = False
    completion_reason: Literal["completed", "skipped", "failed", "cancelled"] = "completed"
    board_id: str | None = None
    board: dict[str, Any] | None = None
    target_node_id: str
    persisted: bool
    ckpt_id: str | None = None
    checkpoint_id: str | None = None
    added_nodes: list[dict[str, Any]]
    added_edges: list[dict[str, Any]]
    nodes: list[dict[str, Any]]
    edges: list[dict[str, Any]]
    graph: dict[str, Any] = Field(default_factory=lambda: {"nodes": [], "edges": []})
    ops_count: int
    diverge_meta: dict[str, Any] | None = None
    warnings: list[str] = Field(default_factory=list)
    diagnostic_ids: list[str] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)


class SummarizeRequest(BaseModel):
    text: str | None = Field(default=None, max_length=200_000)
    board_id: str | None = Field(default=None, max_length=128)
    style: Literal["concise", "detailed", "action_oriented"] = "concise"
    include_reference_footnotes: bool = True
    save_to_board_title: str | None = Field(default=None, max_length=120)


class SummarizeResponse(BaseModel):
    ok: bool = True
    board_id: str | None = None
    style: Literal["concise", "detailed", "action_oriented"]
    title: str
    executive_summary: str
    key_points: list[str]
    action_items: list[str]
    markdown: str
    synthesized_markdown: str | None = None
    excluded_reference_count: int = 0
    excluded_candidate_count: int = 0
    saved_board: dict[str, Any] | None = None
    meta: dict[str, Any] = Field(default_factory=dict)


@router.get("/api/agent/v1/context", response_model=AgentContextResponse)
def agent_get_context(
    request: Request,
    token_record: dict[str, Any] = Depends(require_agent_scope("read")),
) -> dict[str, Any]:
    db = request.app.state.db
    engine = _resolve_engine(request)
    runtime = describe_engine_runtime(engine)
    today_iso = date_type.today().isoformat()
    today_diary = db.get_diary_by_date(today_iso)
    today_info: dict[str, Any]
    if today_diary:
        draft = db.get_draft(today_diary["id"])
        draft_body = str((draft or {}).get("body") or "")
        today_info = {
            "exists": True,
            "diary_id": today_diary["id"],
            "diary_date": today_iso,
            "withdrawn": bool(today_diary.get("withdrawn")),
            "draft_version": int((draft or {}).get("draft_version") or 0),
            "body_chars": len(draft_body),
            "preview": draft_body[:200],
        }
    else:
        today_info = {
            "exists": False,
            "diary_id": None,
            "diary_date": today_iso,
            "withdrawn": False,
            "draft_version": 0,
            "body_chars": 0,
            "preview": "",
        }
    boards = list_thinking_boards(db, limit=20)
    inbox_data = list_inbox(db)
    recent_docs = (inbox_data.get("documents") or [])[:15]
    return {
        "ok": True,
        "token_label": token_record["label"],
        "scopes": token_record["scopes"],
        "capabilities": {
            "runtime_mode": runtime["runtime_mode"],
            "gate_mode": runtime["gate_mode"],
            "primary_is_local": runtime["primary_is_local"],
            "deep_api_configured": bool(runtime["deep_api_active"]),
            "mock_mode": runtime["runtime_mode"] == "mock",
            "screenshot_supported": _resolve_desktop_capture_bridge() is not None,
            "board_svg_supported": True,
            "dynamic_mcp_supported": True,
        },
        "today": today_info,
        "boards": boards,
        "inbox_recent": recent_docs,
    }


def _project_agent_board_view(
    graph: dict[str, Any],
    view: Literal["full", "outline", "open_blockers"],
) -> tuple[dict[str, Any], str | None, list[dict[str, Any]] | None]:
    return project_agent_board_view_connected(graph, view)


@router.get("/api/agent/v1/boards/{board_id}", response_model=AgentBoardDetailResponse)
def agent_read_board(
    board_id: str,
    request: Request,
    view: Literal["full", "outline", "open_blockers"] = Query(default="full"),
    _: dict[str, Any] = Depends(require_agent_scope("read")),
) -> dict[str, Any]:
    try:
        snapshot = get_latest_board_snapshot(request.app.state.db, board_id)
    except (ThinkingBoardNotFound, LookupError) as exc:
        raise HTTPException(404, str(exc)) from exc
    projected_graph, outline_md, blockers = _project_agent_board_view(snapshot["graph"], view)
    return {
        "ok": True,
        "board": snapshot["board"],
        "active_ckpt_id": snapshot["active_ckpt_id"],
        "checkpoint_count": snapshot["checkpoint_count"],
        "view": view,
        "outline_markdown": outline_md,
        "open_blockers": blockers,
        "graph": projected_graph,
        "references": snapshot["references"] if view == "full" else [],
    }


@router.get("/api/agent/v1/search", response_model=WorkspaceSearchResponse)
def agent_search_knowledge(
    request: Request,
    q: str = Query(..., min_length=1, max_length=200),
    scope: Literal["all", "cards", "boards", "diaries", "inbox", "items"] = Query(default="all"),
    limit: int = Query(default=20, ge=1, le=50),
    _: dict[str, Any] = Depends(require_agent_scope("read")),
) -> dict[str, Any]:
    """供外部 Coding Agent 按关键词秒级检索全工作区语义卡片、思考画板、资料收件箱与历史记录。"""
    return search_workspace_knowledge(request=request, q=q, scope=scope, limit=limit, _="agent")


@router.get("/api/agent/v1/references/{doc_id}")
def agent_read_reference_detail(
    doc_id: str,
    request: Request,
    _: dict[str, Any] = Depends(require_agent_scope("read")),
) -> dict[str, Any]:
    """供外部 Agent 或插件侧栏精读已挂载文献/收件箱资料的目录大纲与精确字符偏移分块。"""
    clean_doc = (doc_id or "").strip()
    if not clean_doc:
        raise HTTPException(422, "缺少必填参数 doc_id")
    try:
        detail = get_reference_document_detail(request.app.state.db, clean_doc)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"ok": True, "mode": "desktop", **detail}


@router.post("/api/agent/v1/boards/upsert", response_model=UpsertBoardResponse)
def agent_upsert_board(
    body: UpsertBoardRequest,
    request: Request,
    _: dict[str, Any] = Depends(require_agent_scope("write")),
) -> dict[str, Any]:
    db = request.app.state.db
    clean_board_id = (body.board_id or "").strip() or None
    fields_set = body.model_fields_set
    try:
        if clean_board_id is None:
            if not body.body.strip() and not (body.title or "").strip():
                raise HTTPException(422, "新建思考画板时至少需要提供 title 或 body")
            board = create_thinking_board(
                db,
                title=body.title,
                body=body.body,
            )
            if "mood" in fields_set or "energy" in fields_set:
                board = update_thinking_board(
                    db,
                    board["board_id"],
                    mood=body.mood if "mood" in fields_set else None,
                    energy=body.energy if "energy" in fields_set else None,
                    update_mood="mood" in fields_set,
                    update_energy="energy" in fields_set,
                )
            return {
                "ok": True,
                "created": True,
                "mode": body.mode,
                "board": board,
                "checkpoint_id": None,
                "graph": {"nodes": [], "edges": []},
            }

        existing = get_thinking_board(db, clean_board_id)
        existing_body = str(existing.get("body") or "")
        next_body: str | None = None
        if "body" in fields_set:
            if body.mode == "replace":
                next_body = body.body
            else:
                incoming = body.body
                if not existing_body:
                    next_body = incoming
                elif not incoming:
                    next_body = existing_body
                elif existing_body.endswith("\n\n"):
                    next_body = existing_body + incoming
                elif existing_body.endswith("\n"):
                    next_body = existing_body + "\n" + incoming
                else:
                    next_body = existing_body + "\n\n" + incoming
                if len(next_body) > 50_000:
                    raise HTTPException(422, "追加后画板正文超过 50,000 字符上限，请新建画板")
        board = update_thinking_board(
            db,
            clean_board_id,
            title=body.title if "title" in fields_set else None,
            body=next_body,
            mood=body.mood if "mood" in fields_set else None,
            energy=body.energy if "energy" in fields_set else None,
            update_mood="mood" in fields_set,
            update_energy="energy" in fields_set,
        )
        snapshot = get_latest_board_snapshot(db, board["board_id"])
        return {
            "ok": True,
            "created": False,
            "mode": body.mode,
            "board": snapshot["board"],
            "checkpoint_id": snapshot["active_ckpt_id"],
            "graph": snapshot["graph"],
        }
    except (ThinkingBoardNotFound, LookupError) as exc:
        raise HTTPException(404, str(exc)) from exc
    except ThinkingBoardError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/api/agent/v1/inbox/add", response_model=AddInboxResponse)
def agent_add_inbox(
    body: AddInboxRequest,
    request: Request,
    _: dict[str, Any] = Depends(require_agent_scope("write")),
) -> dict[str, Any]:
    try:
        return ingest_inbox_knowledge(
            request.app.state.db,
            title=body.title,
            content=body.content,
            kb_mode=body.kb_mode,
            source_path=body.source_path,
        )
    except (ValueError, SchemaError) as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/api/agent/v1/diaries/append", response_model=AppendDiaryResponse)
def agent_append_diary(
    body: AppendDiaryRequest,
    request: Request,
    _: dict[str, Any] = Depends(require_agent_scope("write")),
) -> dict[str, Any]:
    diary_date = body.diary_date or date_type.today().isoformat()
    try:
        date_type.fromisoformat(diary_date)
    except ValueError as exc:
        raise HTTPException(400, f"日期非法：{diary_date}") from exc

    append_text = body.content.strip()
    if not append_text:
        raise HTTPException(422, "追加内容不能为空")

    database = request.app.state.db
    created = False
    try:
        with database.transaction():
            existing = database.get_diary_by_date(diary_date)
            if existing:
                diary_id = str(existing["id"])
                if existing.get("withdrawn"):
                    raise HTTPException(410, "目标日期日记已撤回来源，拒绝写入")
            else:
                diary = database.insert_diary(diary_date, "")
                diary_id = str(diary["id"])
                created = True

            draft = database.get_draft(diary_id)
            existing_body = str((draft or {}).get("body") or "")
            expected_version = int((draft or {}).get("draft_version") or 0)
            existing_spans = (draft or {}).get("accepted_spans") or []

            # 末尾追加绝不修改已有正文前缀，保持已有 accepted_spans 的 UTF-16 偏移完全不变
            if not existing_body:
                updated_body = append_text
            elif existing_body.endswith("\n\n"):
                updated_body = existing_body + append_text
            elif existing_body.endswith("\n"):
                updated_body = existing_body + "\n" + append_text
            else:
                updated_body = existing_body + "\n\n" + append_text

            if len(updated_body) > 50_000:
                raise HTTPException(422, "追加后日记正文超过 50,000 字符上限")

            saved_draft = database.save_draft(
                diary_id,
                updated_body,
                expected_version=expected_version,
                device_id="agent-api",
                accepted_spans=existing_spans,
            )
            draft_version = int(saved_draft["draft_version"])
            capture_payload: dict[str, Any] | None = None
            if body.trigger_capture:
                capture_req = CaptureRequest(
                    body=updated_body,
                    capture_mode="freeform",
                    expected_version=draft_version,
                    idempotency_key=(body.idempotency_key or "").strip() or f"agent-append-{uuid.uuid4().hex[:16]}",
                    accepted_spans=[AcceptedSpan.model_validate(span) for span in existing_spans],
                )
                capture_res = save_capture(database, diary_id, capture_req)
                draft_version = int(capture_res.draft_version)
                capture_payload = capture_res.model_dump()
    except CaptureError as exc:
        raise HTTPException(status_code=_CAPTURE_STATUS_BY_CODE[exc.code], detail=exc.detail) from exc
    except SpanRangeError as exc:
        raise HTTPException(422, str(exc)) from exc
    except SchemaError as exc:
        message = str(exc)
        status = 409 if "版本冲突" in message else 400
        raise HTTPException(status, message) from exc

    return {
        "ok": True,
        "diary_id": diary_id,
        "diary_date": diary_date,
        "created": created,
        "draft_version": draft_version,
        "body_chars": len(updated_body),
        "capture": capture_payload,
    }


def _attach_mcp_ui_board_fields(db: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """为 generate-cards / diverge-card 补齐 MCP UI 快照字段（保留全部既有顶层字段向后兼容）。"""
    enriched = dict(payload)
    enriched["graph"] = {
        "nodes": list(enriched.get("nodes") or []),
        "edges": list(enriched.get("edges") or []),
    }
    enriched["checkpoint_id"] = enriched.get("ckpt_id")
    board_id = enriched.get("board_id")
    if isinstance(board_id, str) and board_id.strip():
        try:
            enriched["board"] = get_thinking_board(db, board_id.strip())
        except (ThinkingBoardNotFound, LookupError):
            enriched["board"] = None
    else:
        enriched["board"] = None
    return enriched


@router.post("/api/agent/v1/thinking/generate-cards", response_model=GenerateCardsResponse)
async def agent_generate_cards(
    body: GenerateCardsRequest,
    request: Request,
    token_record: dict[str, Any] = Depends(require_agent_scope("ai")),
) -> dict[str, Any]:
    if body.persist_board_id and body.persist_board_id.strip():
        _assert_token_scopes(token_record, "write")
    try:
        result = await collect_thinking_cards(
            request,
            text=body.text,
            board_id=body.board_id,
            persist_board_id=body.persist_board_id,
            current_graph=body.current_graph.to_wire_dict() if body.current_graph else None,
            topology_override=body.topology_override,
            mood=body.mood,
            energy=body.energy,
        )
        return _attach_mcp_ui_board_fields(request.app.state.db, result)
    except (ThinkingBoardNotFound, LookupError) as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except AgentModelUnavailableError as exc:
        detail: dict[str, Any] = {"code": exc.code, "message": str(exc)}
        if exc.correlation_id:
            detail["correlation_id"] = exc.correlation_id
        raise HTTPException(503, detail) from exc


@router.post("/api/agent/v1/thinking/diverge-card", response_model=DivergeCardResponse)
async def agent_diverge_card(
    body: DivergeCardRequest,
    request: Request,
    token_record: dict[str, Any] = Depends(require_agent_scope("ai")),
) -> dict[str, Any]:
    if body.persist:
        _assert_token_scopes(token_record, "write")
    try:
        result = await collect_diverged_cards(
            request,
            target_node_id=body.target_node_id,
            prompt=body.prompt,
            board_id=body.board_id,
            current_graph=body.current_graph.to_wire_dict() if body.current_graph else None,
            body_text=body.body,
            mode=body.mode,
            engine_tier=body.engine_tier,
            persist=body.persist,
            extra_doc_ids=body.extra_doc_ids,
        )
        return _attach_mcp_ui_board_fields(request.app.state.db, result)
    except (ThinkingBoardNotFound, LookupError) as exc:
        raise HTTPException(404, str(exc)) from exc
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except AgentModelUnavailableError as exc:
        detail: dict[str, Any] = {"code": exc.code, "message": str(exc)}
        if exc.correlation_id:
            detail["correlation_id"] = exc.correlation_id
        raise HTTPException(503, detail) from exc


@router.post("/api/agent/v1/thinking/summarize", response_model=SummarizeResponse)
def agent_summarize(
    body: SummarizeRequest,
    request: Request,
    token_record: dict[str, Any] = Depends(require_agent_scope("ai")),
) -> dict[str, Any]:
    if body.save_to_board_title and body.save_to_board_title.strip():
        _assert_token_scopes(token_record, "write")
    try:
        return summarize_with_runtime(
            request,
            text=body.text,
            board_id=body.board_id,
            style=body.style,
            include_reference_footnotes=body.include_reference_footnotes,
            save_to_board_title=body.save_to_board_title,
        )
    except (ThinkingBoardNotFound, LookupError) as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except AgentModelUnavailableError as exc:
        detail: dict[str, Any] = {"code": exc.code, "message": str(exc)}
        if exc.correlation_id:
            detail["correlation_id"] = exc.correlation_id
        raise HTTPException(503, detail) from exc


_MAX_PUSH_CARD_OPS = 4000
_MAX_APP_SAVE_NODES = 2000
_MAX_APP_SAVE_EDGES = 4000
_AGENT_MAX_REFERENCE_TEXT_CHARS = 1_000_000


class AgentPushCardsRequest(BaseModel):
    board_id: str | None = Field(default=None, max_length=128)
    title: str | None = Field(default=None, max_length=120)
    body: str | None = Field(default=None, max_length=50_000)
    ops: list[dict[str, Any]] = Field(default_factory=list, max_length=_MAX_PUSH_CARD_OPS)
    replace_graph: bool = False


class PensieveAppSaveGraphRequest(BaseModel):
    board_id: str | None = Field(default=None, max_length=128)
    title: str | None = Field(default=None, max_length=120)
    body: str | None = Field(default=None, max_length=50_000)
    graph: dict[str, Any] = Field(default_factory=lambda: {"nodes": [], "edges": []})
    layout_only: bool = False


class AgentPushCardsResponse(BaseModel):
    ok: bool = True
    created: bool = False
    board: dict[str, Any]
    checkpoint_id: str
    graph: dict[str, Any]
    applied_ops: int


class AgentImportBoardRequest(BaseModel):
    filename: str | None = Field(default=None, max_length=255)
    format: Literal["auto", "json", "md", "xmind", "canvas", "opml"] = "auto"
    content_text: str | None = Field(default=None, max_length=2_000_000)
    content_base64: str | None = Field(default=None, max_length=24_000_000)
    title_override: str | None = Field(default=None, max_length=120)


class AgentExportBoardResponse(BaseModel):
    ok: bool = True
    board_id: str
    format: str
    filename: str
    mime_type: str
    content_base64: str
    content_text: str | None = None


class AgentAttachReferenceRequest(BaseModel):
    board_id: str | None = Field(default=None, max_length=128)
    board_title: str | None = Field(default=None, max_length=120)
    doc_id: str | None = Field(default=None, max_length=128)
    title: str | None = Field(default=None, max_length=300)
    content: str | None = Field(default=None, max_length=_AGENT_MAX_REFERENCE_TEXT_CHARS)
    filename: str | None = Field(default=None, max_length=255)
    content_base64: str | None = Field(default=None, max_length=28_000_000)
    kb_mode: Literal["sidecar", "context", "off"] = "sidecar"
    source_path: str | None = Field(default=None, max_length=2048)
    node_id: str | None = Field(default=None, max_length=64)
    parent_node_id: str | None = Field(default=None, max_length=64)
    create_source_node: bool = True
    anchor_quote: str | None = Field(default=None, max_length=600)
    anchor_start: int | None = Field(default=None, ge=0)
    anchor_end: int | None = Field(default=None, ge=1)


class AgentAttachReferenceResponse(BaseModel):
    ok: bool = True
    mode: str = "desktop"
    created_board: bool = False
    board: dict[str, Any]
    checkpoint_id: str | None = None
    doc_id: str
    source_node_id: str
    graph: dict[str, Any]
    ops: list[dict[str, Any]]
    reference: dict[str, Any]
    chunks_preview: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


_AGENT_TEXT_EXTENSIONS = frozenset({".md", ".markdown", ".txt", ".tex", ".rst", ".json"})

_load_board_reference_lookup = load_board_reference_lookup


def _validate_push_card_op_enums(ops: list[dict[str, Any]]) -> None:
    """在触碰数据库前预检所有 upsert_node 操作的显式枚举字段，非法值一律 422 拒绝。"""
    for raw_op in ops:
        if not isinstance(raw_op, dict):
            continue
        op_name = str(raw_op.get("op") or "").strip()
        is_node_op = op_name in ("upsert_node", "add_node", "create_node", "update_node") or (
            not op_name
            and bool(raw_op.get("id"))
            and not (raw_op.get("from") and raw_op.get("to"))
            and any(k in raw_op for k in ("label", "kind", "latex", "note", "dev_status", "tag"))
        )
        if not is_node_op:
            continue
        if "kind" in raw_op and raw_op["kind"] is not None:
            raw_kind = raw_op["kind"]
            if not isinstance(raw_kind, str) or raw_kind not in VALID_CARD_KINDS:
                raise HTTPException(
                    422,
                    detail=f"非法卡片类型 kind: {raw_kind!r}，允许值: {', '.join(sorted(VALID_CARD_KINDS))}",
                )
        if "origin" in raw_op and raw_op["origin"] is not None:
            raw_origin = raw_op["origin"]
            if not isinstance(raw_origin, str) or raw_origin not in VALID_NODE_ORIGINS:
                raise HTTPException(
                    422,
                    detail=f"非法节点来源 origin: {raw_origin!r}，允许值: {', '.join(sorted(VALID_NODE_ORIGINS))}",
                )
        if "stage" in raw_op and raw_op["stage"] is not None:
            raw_stage = raw_op["stage"]
            if not isinstance(raw_stage, str) or raw_stage not in VALID_NODE_STAGES:
                raise HTTPException(
                    422,
                    detail=f"非法节点阶段 stage: {raw_stage!r}，允许值: {', '.join(sorted(VALID_NODE_STAGES))}",
                )
        if "dev_status" in raw_op and raw_op["dev_status"] not in (None, ""):
            raw_ds = raw_op["dev_status"]
            if not isinstance(raw_ds, str) or raw_ds not in VALID_DEV_STATUSES:
                raise HTTPException(
                    422,
                    detail=f"非法排障状态 dev_status: {raw_ds!r}，允许值: {', '.join(sorted(VALID_DEV_STATUSES))}",
                )


def _save_app_full_graph(
    body: PensieveAppSaveGraphRequest,
    request: Request,
) -> dict[str, Any]:
    """供 MCP App pensieve_app_save_graph 直接整图规范化保存（无 200 ops 截断，完整保留 pinned/x/y）。"""
    raw_graph = body.graph if isinstance(body.graph, dict) else {"nodes": [], "edges": []}
    raw_nodes = raw_graph.get("nodes") if isinstance(raw_graph.get("nodes"), list) else []
    raw_edges = raw_graph.get("edges") if isinstance(raw_graph.get("edges"), list) else []
    if len(raw_nodes) > _MAX_APP_SAVE_NODES:
        raise HTTPException(422, f"画板节点数超过上限（最多 {_MAX_APP_SAVE_NODES} 个）")
    if len(raw_edges) > _MAX_APP_SAVE_EDGES:
        raise HTTPException(422, f"画板连线数超过上限（最多 {_MAX_APP_SAVE_EDGES} 条）")

    db = request.app.state.db
    created = False
    try:
        if body.board_id and body.board_id.strip():
            snapshot = get_latest_board_snapshot(db, body.board_id.strip())
            board = snapshot["board"]
            parent_ckpt_id = snapshot["active_ckpt_id"]
            next_body = body.body if body.body is not None else str(board.get("body") or "")
            if body.title is not None or body.body is not None:
                board = update_thinking_board(
                    db,
                    board["board_id"],
                    title=body.title,
                    body=body.body,
                )
        else:
            board = create_thinking_board(db, title=body.title or "Agent 思考画板", body=body.body or "")
            created = True
            parent_ckpt_id = None
            next_body = body.body or ""
    except (ThinkingBoardNotFound, LookupError) as exc:
        raise HTTPException(404, str(exc)) from exc
    except ThinkingBoardError as exc:
        raise HTTPException(400, str(exc)) from exc

    prepared_nodes: list[dict[str, Any]] = []
    for raw_n in raw_nodes:
        if not isinstance(raw_n, dict):
            continue
        nd = dict(raw_n)
        nd.setdefault("origin", "reference" if nd.get("kind") == "source" else "node_input")
        nd.setdefault("stage", "committed")
        if isinstance(nd.get("latex"), str):
            cleaned_latex = clean_latex_expression(nd["latex"])
            if cleaned_latex:
                nd["latex"] = cleaned_latex
            else:
                nd.pop("latex", None)
        prepared_nodes.append(nd)
    normalized = normalize_graph_state({"nodes": prepared_nodes, "edges": raw_edges})

    applied_count = len(normalized["nodes"]) + len(normalized["edges"])
    if body.layout_only and parent_ckpt_id and not created:
        update_checkpoint_graph_in_place(db, parent_ckpt_id, normalized)
        ckpt_id = parent_ckpt_id
    else:
        ckpt = create_checkpoint(
            db,
            diary_id=board["board_id"],
            parent_ckpt_id=parent_ckpt_id,
            diary_body_snapshot=next_body,
            graph=normalized,
            metrics={
                "source": "pensieve_app_save_graph",
                "applied_ops": applied_count,
                "topology": "concept_hierarchy",
                "sibling_order": "document_order",
            },
            trigger_kind="manual",
        )
        ckpt_id = ckpt["ckpt_id"]
    board = get_thinking_board(db, board["board_id"])
    return {
        "ok": True,
        "created": created,
        "mode": "desktop",
        "board": board,
        "checkpoint_id": ckpt_id,
        "graph": normalized,
        "applied_ops": applied_count,
    }


class AgentTriageDiagnosticRequest(BaseModel):
    raw_text: str = Field(min_length=1, max_length=200_000)
    board_id: str | None = Field(default=None, max_length=128)
    title: str | None = Field(default=None, max_length=120)
    parent_node_id: str | None = Field(default=None, max_length=64)
    recall_pitfalls: bool = True
    persist: bool = True


class AgentTriageDiagnosticResponse(BaseModel):
    ok: bool = True
    mode: str = "desktop"
    persisted: bool
    created: bool
    diagnostic_kind: Literal[
        "python_traceback",
        "js_stack",
        "compiler_diag",
        "test_report",
        "call_flow",
        "git_diff",
        "generic_log",
    ]
    summary_title: str
    root_node_id: str
    anchors: list[dict[str, Any]] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    risk_count: int = 0
    recalled_pitfalls: list[dict[str, Any]] = Field(default_factory=list)
    applied_ops: int
    ops: list[dict[str, Any]] = Field(default_factory=list)
    board: dict[str, Any] | None = None
    boards: list[dict[str, Any]] | None = None
    checkpoint_id: str | None = None
    graph: dict[str, Any] = Field(default_factory=lambda: {"nodes": [], "edges": []})


@router.post("/api/agent/v1/thinking/triage-diagnostic", response_model=AgentTriageDiagnosticResponse)
def agent_triage_diagnostic(
    body: AgentTriageDiagnosticRequest,
    request: Request,
    token_record: dict[str, Any] = Depends(_authenticate_agent),
) -> dict[str, Any]:
    """零模型确定性解析报错堆栈 / 编译器输出 / git diff 为金字塔排障卡片树，并自动召回历史踩坑候选。"""
    _assert_token_scopes(token_record, "write" if body.persist else "read")
    try:
        plan = parse_diagnostic_to_graph_ops(body.raw_text, parent_node_id=body.parent_node_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    db = request.app.state.db
    clean_bid = (body.board_id or "").strip() or None
    existing_board: dict[str, Any] | None = None
    parent_ckpt_id: str | None = None
    base_graph: dict[str, Any] = {"nodes": [], "edges": []}
    board_body = ""
    if clean_bid:
        try:
            snapshot = get_latest_board_snapshot(db, clean_bid)
        except (ThinkingBoardNotFound, LookupError) as exc:
            raise HTTPException(404, str(exc)) from exc
        existing_board = snapshot["board"]
        parent_ckpt_id = snapshot["active_ckpt_id"]
        base_graph = snapshot["graph"]
        board_body = str(existing_board.get("body") or "")

    existing_ids = {str(n.get("id")) for n in base_graph.get("nodes") or [] if isinstance(n, dict)}
    recalled_hits: list[dict[str, Any]] = []
    recall_ops: list[dict[str, Any]] = []
    if body.recall_pitfalls and plan["keywords"]:
        recalled_hits = _recall_desktop_pitfalls(
            db,
            plan["keywords"],
            exclude_board_id=clean_bid,
            limit=3,
        )
        recall_ops, recalled_hits = build_pitfall_recall_ops(
            root_node_id=plan["root_node_id"],
            hits=recalled_hits,
            existing_node_ids=existing_ids | {str(op.get("id")) for op in plan["ops"] if op.get("id")},
        )

    all_ops = [*plan["ops"], *recall_ops]
    working = apply_graph_ops_batch(base_graph, all_ops) if all_ops else normalize_graph_state(base_graph)

    if not body.persist:
        return {
            "ok": True,
            "mode": "desktop",
            "persisted": False,
            "created": False,
            "diagnostic_kind": plan["diagnostic_kind"],
            "summary_title": plan["summary_title"],
            "root_node_id": plan["root_node_id"],
            "anchors": plan["anchors"],
            "keywords": plan["keywords"],
            "risk_count": plan["risk_count"],
            "recalled_pitfalls": recalled_hits,
            "applied_ops": len(all_ops),
            "ops": all_ops,
            "board": existing_board,
            "boards": None,
            "checkpoint_id": parent_ckpt_id,
            "graph": working,
        }

    created = existing_board is None
    try:
        if existing_board is None:
            resolved_title = (body.title or "").strip() or plan["summary_title"]
            board = create_thinking_board(db, title=resolved_title, body="")
            board_body = ""
        else:
            board = (
                update_thinking_board(db, existing_board["board_id"], title=body.title.strip())
                if (body.title and body.title.strip())
                else existing_board
            )
    except ThinkingBoardError as exc:
        raise HTTPException(400, str(exc)) from exc

    ckpt = create_checkpoint(
        db,
        diary_id=board["board_id"],
        parent_ckpt_id=parent_ckpt_id,
        diary_body_snapshot=board_body,
        graph=working,
        metrics={
            "source": "diagnostic_triage",
            "diagnostic_kind": plan["diagnostic_kind"],
            "applied_ops": len(all_ops),
            "recalled_count": len(recalled_hits),
        },
        trigger_kind="manual",
    )
    refreshed_board = get_thinking_board(db, board["board_id"])
    return {
        "ok": True,
        "mode": "desktop",
        "persisted": True,
        "created": created,
        "diagnostic_kind": plan["diagnostic_kind"],
        "summary_title": plan["summary_title"],
        "root_node_id": plan["root_node_id"],
        "anchors": plan["anchors"],
        "keywords": plan["keywords"],
        "risk_count": plan["risk_count"],
        "recalled_pitfalls": recalled_hits,
        "applied_ops": len(all_ops),
        "ops": all_ops,
        "board": refreshed_board,
        "boards": list_thinking_boards(db, limit=20),
        "checkpoint_id": ckpt["ckpt_id"],
        "graph": working,
    }


@router.post("/api/agent/v1/boards/push-cards", response_model=AgentPushCardsResponse)
def agent_push_cards(
    body: AgentPushCardsRequest,
    request: Request,
    _: dict[str, Any] = Depends(require_agent_scope("write")),
) -> dict[str, Any]:
    """允许外部 Agent 直接提交结构化 IBIS ops 新建或增量更新思考画板（无需本地 SGLang）。"""
    _validate_push_card_op_enums(body.ops)
    db = request.app.state.db
    created = False
    try:
        if body.board_id and body.board_id.strip():
            snapshot = get_latest_board_snapshot(db, body.board_id.strip())
            board = snapshot["board"]
            parent_ckpt_id = snapshot["active_ckpt_id"]
            base_graph = {"nodes": [], "edges": []} if body.replace_graph else snapshot["graph"]
            next_body = body.body if body.body is not None else str(board.get("body") or "")
            if body.title is not None or body.body is not None:
                board = update_thinking_board(
                    db,
                    board["board_id"],
                    title=body.title,
                    body=body.body,
                )
        else:
            board = create_thinking_board(db, title=body.title or "Agent 思考画板", body=body.body or "")
            created = True
            parent_ckpt_id = None
            base_graph = {"nodes": [], "edges": []}
            next_body = body.body or ""
    except (ThinkingBoardNotFound, LookupError) as exc:
        raise HTTPException(404, str(exc)) from exc
    except ThinkingBoardError as exc:
        raise HTTPException(400, str(exc)) from exc

    hinted_doc_ids: set[str] = set()
    for raw_op in body.ops:
        if not isinstance(raw_op, dict):
            continue
        for ref_id in (raw_op.get("ref_doc_ids") or []) if isinstance(raw_op.get("ref_doc_ids"), list) else []:
            if isinstance(ref_id, str) and ref_id.strip():
                hinted_doc_ids.add(ref_id.strip())
        ev = raw_op.get("evidence")
        if isinstance(ev, dict) and isinstance(ev.get("source_id"), str) and ev["source_id"].strip():
            hinted_doc_ids.add(ev["source_id"].strip())
    ref_docs_map, chunks_by_doc = _load_board_reference_lookup(db, board["board_id"], hinted_doc_ids)

    working = base_graph
    prepared_ops: list[dict[str, Any]] = []
    applied = 0
    for raw_op in body.ops:
        if not isinstance(raw_op, dict):
            continue
        op = dict(raw_op)
        op_type = op.get("op")
        if op_type not in ("upsert_node", "upsert_edge", "remove_node"):
            continue
        if op_type == "upsert_node":
            if not op.get("id") or not op.get("label"):
                continue
            op["id"] = str(op["id"]).strip()[:MAX_NODE_ID_CHARS]
            op["label"] = str(op["label"]).strip()[:MAX_LABEL_CHARS]
            if not op["id"] or not op["label"]:
                continue
            if op.get("kind") is None:
                op["kind"] = "fact"
            if op.get("parent_id") is not None:
                clean_parent = str(op["parent_id"]).strip()[:MAX_NODE_ID_CHARS]
                op["parent_id"] = clean_parent or None
            else:
                op["parent_id"] = None
            if op.get("origin") is None:
                op["origin"] = "node_input"
            if op.get("stage") is None:
                op["stage"] = "committed"
            if op.get("kind") == "source":
                op["origin"] = "reference"
            if "tag" in op:
                cleaned_tag = clean_card_tag(op.get("tag"), max_len=MAX_TAG_CHARS)
                op["tag"] = cleaned_tag or None
            if "icon" in op:
                cleaned_icon = clean_card_icon(op.get("icon"), max_len=MAX_ICON_CHARS)
                op["icon"] = cleaned_icon or None
            if op.get("note") is not None:
                op["note"] = str(op["note"])[:MAX_NOTE_CHARS]
            if op.get("ai_review") is not None:
                op["ai_review"] = str(op["ai_review"])[:MAX_AI_REVIEW_CHARS]
            if isinstance(op.get("latex"), str):
                cleaned_latex = clean_latex_expression(op["latex"])
                if cleaned_latex:
                    op["latex"] = cleaned_latex
                else:
                    op.pop("latex", None)
            elif op.get("latex") is not None:
                op["latex"] = str(op["latex"])[:MAX_LATEX_CHARS]
            raw_ev = op.get("evidence")
            if raw_ev is None and isinstance(op.get("quote"), str) and op["quote"].strip():
                node_refs = op.get("ref_doc_ids")
                if isinstance(node_refs, list) and len(node_refs) == 1 and isinstance(node_refs[0], str):
                    raw_ev = {"quote": op["quote"].strip(), "source_type": "inbox_doc", "source_id": node_refs[0].strip()}
                else:
                    raw_ev = op["quote"].strip()
            if raw_ev is not None:
                validated_ev = validate_evidence(next_body, raw_ev, reference_docs=ref_docs_map)
                if validated_ev is not None:
                    if (
                        validated_ev.get("source_type") == "inbox_doc"
                        and not validated_ev.get("chunk_id")
                        and isinstance(validated_ev.get("source_id"), str)
                    ):
                        sid = validated_ev["source_id"]
                        ev_start = int(validated_ev["start"])
                        for c_start, c_end, cid in chunks_by_doc.get(sid, ()):
                            if c_start <= ev_start < c_end:
                                validated_ev["chunk_id"] = cid
                                break
                    op["evidence"] = validated_ev
                else:
                    op.pop("evidence", None)
        elif op_type == "upsert_edge":
            if not op.get("from") or not op.get("to"):
                continue
            op["from"] = str(op["from"]).strip()[:MAX_NODE_ID_CHARS]
            op["to"] = str(op["to"]).strip()[:MAX_NODE_ID_CHARS]
            op["id"] = str(op.get("id") or f"e_{op['from']}_{op['to']}_{uuid.uuid4().hex[:4]}").strip()[:MAX_EDGE_ID_CHARS]
            op["relation"] = str(op.get("relation") if op.get("relation") is not None else "展开")[:MAX_EDGE_RELATION_CHARS]
        elif op_type == "remove_node" and not op.get("id"):
            continue
        prepared_ops.append(op)
        applied += 1

    if prepared_ops:
        working = apply_graph_ops_batch(working, prepared_ops)
    else:
        working = normalize_graph_state(working)
    ckpt = create_checkpoint(
        db,
        diary_id=board["board_id"],
        parent_ckpt_id=parent_ckpt_id,
        diary_body_snapshot=next_body,
        graph=working,
        metrics={
            "source": "agent_push_cards",
            "applied_ops": applied,
            "topology": "concept_hierarchy",
            "sibling_order": "document_order",
        },
        trigger_kind="manual",
    )
    board = get_thinking_board(db, board["board_id"])
    return {
        "ok": True,
        "created": created,
        "board": board,
        "checkpoint_id": ckpt["ckpt_id"],
        "graph": working,
        "applied_ops": applied,
    }


async def _prepare_attach_reference_content(
    body: AgentAttachReferenceRequest,
    *,
    clean_doc_id: str | None,
    clean_filename: str | None,
) -> tuple[str, str, list[str]]:
    """事务外提取文本或二进制附件正文（绝不在 SQLite 写锁内运行子进程）。"""
    warnings: list[str] = []
    if clean_doc_id is not None:
        return "", "参考文献", warnings

    extracted_text = (body.content or "").strip()
    if not extracted_text and body.content_base64:
        try:
            raw_bytes = base64.b64decode(body.content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(422, "content_base64 不是合法的 Base64 数据") from exc
        if not raw_bytes:
            raise HTTPException(422, "上传的文献文件为空")
        if len(raw_bytes) > inbox_extract.MAX_UPLOAD:
            raise HTTPException(413, "文献文件超过 20 MiB 上限，请拆分后上传")
        if not clean_filename:
            raise HTTPException(422, "上传 content_base64 时必须提供带扩展名的 filename（如 paper.pdf）")
        suffix = Path(clean_filename).suffix.lower()
        if suffix in _AGENT_TEXT_EXTENSIONS:
            try:
                decoded = raw_bytes.decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                raise HTTPException(422, "文本文件不是有效的 UTF-8 编码") from exc
            if "\0" in decoded or not decoded.strip():
                raise HTTPException(422, "文本文件为空或包含 NUL 控制字符")
            if len(decoded) > _AGENT_MAX_REFERENCE_TEXT_CHARS:
                raise HTTPException(
                    422,
                    f"文本文件超过 {_AGENT_MAX_REFERENCE_TEXT_CHARS:,} 字符上限，请拆分后上传",
                )
            extracted_text = decoded.strip()
        else:
            try:
                extension = inbox_extract.validate_filename(clean_filename)
            except SchemaError as exc:
                raise HTTPException(422, str(exc)) from exc
            with tempfile.TemporaryDirectory(prefix="pensieve-agent-ref-") as tmp_dir:
                tmp_path = f"{tmp_dir}/input"
                with os.fdopen(os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as target:
                    target.write(raw_bytes)
                try:
                    extracted = await run_in_threadpool(inbox_extract.extract_file, tmp_path, extension)
                except inbox_extract.ExtractionBusy as exc:
                    raise HTTPException(429, str(exc)) from exc
                except SchemaError as exc:
                    raise HTTPException(422, str(exc)) from exc
            extracted_text = str(extracted.get("content") or "").strip()
            warnings.extend(str(w) for w in (extracted.get("warnings") or []) if w)

    if not extracted_text:
        raise HTTPException(422, "请提供已有 doc_id、文献正文 content，或二进制文件（filename + content_base64）")

    derived_title = (
        (body.title or "").strip()
        or (Path(clean_filename).stem.strip() if clean_filename else "")
        or "参考文献"
    )[:300]
    return extracted_text, derived_title, warnings


def _commit_attach_reference_in_tx(
    db: Any,
    body: AgentAttachReferenceRequest,
    *,
    clean_doc_id: str | None,
    clean_board_id: str | None,
    clean_parent: str | None,
    clean_node: str | None,
    clean_filename: str | None,
    extracted_text: str,
    derived_title: str,
) -> dict[str, Any]:
    """在单事务内复核目标画板/节点、入库文献、挂载绑定并落检查点；任一步骤失败整笔回滚。"""
    created_board = False
    added_new_doc = False
    ops: list[dict[str, Any]] = []
    with db.transaction():
        try:
            if clean_board_id is not None:
                snapshot = get_latest_board_snapshot(db, clean_board_id)
                board = snapshot["board"]
                parent_ckpt_id = snapshot["active_ckpt_id"]
                working = normalize_graph_state(snapshot["graph"])
                board_body = str(board.get("body") or "")
            else:
                board = None
                parent_ckpt_id = None
                working = {"nodes": [], "edges": []}
                board_body = ""
        except (ThinkingBoardNotFound, LookupError) as exc:
            raise HTTPException(404, str(exc)) from exc
        except ThinkingBoardError as exc:
            raise HTTPException(400, str(exc)) from exc

        existing_node_ids = {str(n.get("id") or "") for n in working["nodes"]}
        if body.create_source_node:
            if clean_parent and clean_parent not in existing_node_ids:
                raise HTTPException(404, f"父节点 {clean_parent} 不存在于当前思考画板")
        else:
            target_node_id = (clean_node or clean_parent or "").strip()
            if target_node_id not in existing_node_ids:
                raise HTTPException(404, f"目标节点 {target_node_id} 不存在于当前思考画板")

        if clean_doc_id is not None:
            try:
                existing_detail = get_reference_document_detail(db, clean_doc_id)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc
            resolved_doc_id = clean_doc_id
            derived_title = (body.title or existing_detail.get("title") or "参考文献").strip()[:300]
        else:
            try:
                ingested = ingest_inbox_knowledge(
                    db,
                    title=derived_title,
                    content=extracted_text,
                    kb_mode=body.kb_mode,
                    source_path=(body.source_path or clean_filename),
                    preserve_existing_mode=True,
                    sync_index=False,
                )
            except (ValueError, SchemaError) as exc:
                raise HTTPException(422, str(exc)) from exc
            resolved_doc_id = str(ingested.get("doc_id") or "")
            if not resolved_doc_id:
                raise HTTPException(500, "参考文献入库失败")
            added_new_doc = int(ingested.get("added", 0)) > 0

        if board is None:
            try:
                board = create_thinking_board(
                    db,
                    title=(body.board_title or derived_title)[:120],
                    body="",
                )
                created_board = True
            except ThinkingBoardError as exc:
                raise HTTPException(400, str(exc)) from exc

        try:
            if body.create_source_node:
                seed = f"{resolved_doc_id}:{clean_parent or 'root'}:{body.anchor_start or ''}:{body.anchor_quote or ''}"
                source_node_id = clean_node or f"src_{hashlib.sha1(seed.encode('utf-8')).hexdigest()[:8]}"
                bound = attach_reference_to_node(
                    db,
                    diary_id=board["board_id"],
                    node_id=source_node_id,
                    doc_id=resolved_doc_id,
                    role="source_node",
                    anchor_quote=body.anchor_quote,
                    anchor_start=body.anchor_start,
                    anchor_end=body.anchor_end,
                )
                label = (
                    f"摘录：{bound['anchor_quote'][:22]}"
                    if bound.get("anchor_quote")
                    else str(bound["title"])[:42]
                )
                node_op: dict[str, Any] = {
                    "op": "upsert_node",
                    "id": source_node_id,
                    "kind": "source",
                    "label": label,
                    "parent_id": clean_parent,
                    "origin": "reference",
                    "stage": "committed",
                    "ref_doc_ids": [resolved_doc_id],
                    "note": str(bound.get("summary_text") or "")[:220],
                }
                if (
                    bound.get("anchor_quote")
                    and bound.get("anchor_start") is not None
                    and bound.get("anchor_end") is not None
                ):
                    node_op["evidence"] = {
                        "start": int(bound["anchor_start"]),
                        "end": int(bound["anchor_end"]),
                        "quote": str(bound["anchor_quote"]),
                        "source_type": "inbox_doc",
                        "source_id": resolved_doc_id,
                    }
                ops.append(node_op)
                if clean_parent:
                    ops.append(
                        {
                            "op": "upsert_edge",
                            "id": f"e_{clean_parent}_{source_node_id}",
                            "from": clean_parent,
                            "to": source_node_id,
                            "relation": "参考文献",
                            "edge_kind": "tree",
                        }
                    )
                for op in ops:
                    working = apply_graph_op(working, op)
            else:
                target_node_id = (clean_node or clean_parent or "").strip()
                bound = attach_reference_to_node(
                    db,
                    diary_id=board["board_id"],
                    node_id=target_node_id,
                    doc_id=resolved_doc_id,
                    role="attached_ref",
                    anchor_quote=body.anchor_quote,
                    anchor_start=body.anchor_start,
                    anchor_end=body.anchor_end,
                )
                source_node_id = target_node_id
                for node in working["nodes"]:
                    if node.get("id") == target_node_id:
                        existing_refs = list(node.get("ref_doc_ids") or [])
                        if resolved_doc_id not in existing_refs:
                            existing_refs.append(resolved_doc_id)
                        node["ref_doc_ids"] = existing_refs
                        break
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (ValueError, SchemaError) as exc:
            raise HTTPException(422, str(exc)) from exc

        working = normalize_graph_state(working)
        ckpt = create_checkpoint(
            db,
            diary_id=board["board_id"],
            parent_ckpt_id=parent_ckpt_id,
            diary_body_snapshot=board_body,
            graph=working,
            metrics={"source": "agent_attach_reference", "doc_id": resolved_doc_id},
            trigger_kind="ref_attach",
            focus_node_id=source_node_id,
        )
    return {
        "created_board": created_board,
        "added_new_doc": added_new_doc,
        "board_id": board["board_id"],
        "checkpoint_id": ckpt["ckpt_id"],
        "doc_id": resolved_doc_id,
        "source_node_id": source_node_id,
        "graph": working,
        "ops": ops,
        "reference": bound,
    }


@router.post("/api/agent/v1/references/attach", response_model=AgentAttachReferenceResponse)
async def agent_attach_reference(
    body: AgentAttachReferenceRequest,
    request: Request,
    _: dict[str, Any] = Depends(require_agent_scope("write")),
) -> dict[str, Any]:
    """将外部 PDF/Office/文本资料通过沙箱提取并去重入库，生成精确偏移分块并挂载为思考画板文献源节点。"""
    db = request.app.state.db
    clean_doc_id = (body.doc_id or "").strip() or None
    clean_board_id = (body.board_id or "").strip() or None
    clean_parent = (body.parent_node_id or "").strip() or None
    clean_node = (body.node_id or "").strip() or None
    clean_filename = Path(body.filename).name.strip() if isinstance(body.filename, str) and body.filename.strip() else None

    if not body.create_source_node:
        target_node_id_pre = (clean_node or clean_parent or "").strip()
        if not target_node_id_pre:
            raise HTTPException(422, "create_source_node=false 时必须指定已存在的 node_id")
        if clean_board_id is None:
            raise HTTPException(404, f"目标节点 {target_node_id_pre} 不存在于新建空白思考画板")
    elif clean_board_id is None and clean_parent is not None:
        raise HTTPException(404, f"父节点 {clean_parent} 不存在于新建空白思考画板")

    extracted_text, derived_title, warnings = await _prepare_attach_reference_content(
        body,
        clean_doc_id=clean_doc_id,
        clean_filename=clean_filename,
    )
    committed = _commit_attach_reference_in_tx(
        db,
        body,
        clean_doc_id=clean_doc_id,
        clean_board_id=clean_board_id,
        clean_parent=clean_parent,
        clean_node=clean_node,
        clean_filename=clean_filename,
        extracted_text=extracted_text,
        derived_title=derived_title,
    )

    if committed["added_new_doc"] and body.kb_mode != "off":
        try:
            from ..memory.index import CascadeIndexer

            CascadeIndexer.sync_inbox_documents(db)
        except Exception as exc:
            logging.getLogger(__name__).debug(
                "attach_ref_cascade_sync_degraded error=%s", type(exc).__name__
            )

    board = get_thinking_board(db, committed["board_id"])
    detail = get_reference_document_detail(db, committed["doc_id"])
    chunks_preview = [
        {
            "chunk_id": c["chunk_id"],
            "chunk_index": c["chunk_index"],
            "heading": c["heading"],
            "char_start": c["char_start"],
            "char_end": c["char_end"],
            "preview": str(c.get("chunk_text") or "")[:200],
        }
        for c in (detail.get("chunks") or [])[:24]
    ]
    return {
        "ok": True,
        "mode": "desktop",
        "created_board": committed["created_board"],
        "board": board,
        "checkpoint_id": committed["checkpoint_id"],
        "doc_id": committed["doc_id"],
        "source_node_id": committed["source_node_id"],
        "graph": committed["graph"],
        "ops": committed["ops"],
        "reference": committed["reference"],
        "chunks_preview": chunks_preview,
        "warnings": warnings,
    }


@router.post("/api/agent/v1/boards/import")
def agent_import_board(
    body: AgentImportBoardRequest,
    request: Request,
    _: dict[str, Any] = Depends(require_agent_scope("write")),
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
    board = create_thinking_board(db, title=final_title, body=imported.body)
    ckpt = create_checkpoint(
        db,
        diary_id=board["board_id"],
        parent_ckpt_id=None,
        diary_body_snapshot=imported.body,
        graph=imported.graph,
        metrics={"import_format": imported.source_format, "source": "agent_import"},
        trigger_kind="manual",
    )
    board = get_thinking_board(db, board["board_id"])
    return {
        "ok": True,
        "board": board,
        "checkpoint_id": ckpt["ckpt_id"],
        "source_format": imported.source_format,
        "graph": imported.graph,
        "suggest_ai_extract": imported.suggest_ai_extract,
    }


@router.get("/api/agent/v1/boards/{board_id}/export", response_model=AgentExportBoardResponse)
def agent_export_board(
    board_id: str,
    request: Request,
    format: Literal["dossier", "json", "md", "xmind", "canvas", "opml", "mermaid", "svg"] = Query(default="md"),
    include_candidates: bool = Query(default=False),
    direction: Literal["TD", "LR"] = Query(default="TD"),
    svg_theme: Literal["adaptive", "light", "dark"] = Query(default="adaptive"),
    _: dict[str, Any] = Depends(require_agent_scope("read")),
) -> dict[str, Any]:
    try:
        snapshot = get_latest_board_snapshot(request.app.state.db, board_id)
    except (ThinkingBoardNotFound, LookupError) as exc:
        raise HTTPException(404, str(exc)) from exc
    board = snapshot["board"]
    refs = (
        list_export_reference_citations(request.app.state.db, board_id)
        if format == "dossier"
        else None
    )
    try:
        data, mime, filename = export_board_payload(
            fmt=format,
            board_id=board_id,
            title=str(board.get("title") or "思考画板"),
            body=str(board.get("body") or ""),
            graph=snapshot["graph"],
            mood=board.get("mood"),
            energy=board.get("energy"),
            include_candidates=include_candidates or (format == "json"),
            direction=direction,
            references=refs,
            svg_theme=svg_theme,
        )
    except ThinkingIOError as exc:
        raise HTTPException(400, str(exc)) from exc
    text_value: str | None = None
    if format != "xmind":
        text_value = data.decode("utf-8")
    return {
        "ok": True,
        "board_id": board_id,
        "format": format,
        "filename": filename,
        "mime_type": mime,
        "content_base64": base64.b64encode(data).decode("ascii"),
        "content_text": text_value,
    }


class AgentScreenshotRequest(BaseModel):
    target: Literal["window", "board"] = "window"
    board_id: str | None = Field(default=None, max_length=128)
    format: Literal["png", "jpeg", "svg"] = "png"
    quality: int = Field(default=85, ge=50, le=95)
    max_width: int = Field(default=1600, ge=400, le=2560)
    scale: int = Field(default=2, ge=1, le=2)
    theme: Literal["light", "dark"] = "light"
    layout_mode: Literal["vertical", "horizontal"] = "vertical"
    include_candidates: bool = False


class AgentScreenshotResponse(BaseModel):
    ok: bool = True
    target: Literal["window", "board"]
    board_id: str | None = None
    format: Literal["png", "jpeg", "svg"]
    mime_type: str
    width: int
    height: int
    bytes: int
    route: str | None = None
    theme: str | None = None
    window_state: str | None = None
    captured_at: str
    image_base64: str | None = None
    svg: str | None = None


async def _call_desktop_capture_bridge(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    bridge = _resolve_desktop_capture_bridge()
    if bridge is None:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "screenshot_unavailable",
                "message": "当前非桌面端运行模式或桌面截屏桥接未就绪；如需画板矢量图，可传 target='board' 与 format='svg'。",
            },
        )
    base_url, capture_token = bridge
    url = f"{base_url}{path}"
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=10.0) as client:
            resp = await client.post(
                url,
                json=payload,
                headers={"X-Pensieve-Capture-Token": capture_token},
            )
    except httpx.TimeoutException as exc:
        raise HTTPException(
            status_code=504,
            detail={"code": "capture_timeout", "message": "桌面端截图响应超时，请稍后重试"},
        ) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": "screenshot_unavailable", "message": f"无法连接桌面端截图桥接：{exc}"},
        ) from exc

    try:
        data = resp.json()
    except ValueError:
        data = {"code": "capture_bad_response", "message": "桌面端截图桥接返回了非 JSON 响应"}

    if resp.status_code != 200:
        code = str(data.get("code") or "capture_failed") if isinstance(data, dict) else "capture_failed"
        message = str(data.get("message") or f"截图失败（HTTP {resp.status_code}）") if isinstance(data, dict) else f"截图失败（HTTP {resp.status_code}）"
        status_code = resp.status_code if resp.status_code in (400, 403, 404, 409, 413, 422, 429, 503, 504) else 502
        raise HTTPException(status_code=status_code, detail={"code": code, "message": message})

    if not isinstance(data, dict) or not data.get("image_base64"):
        raise HTTPException(
            status_code=502,
            detail={"code": "capture_empty", "message": "桌面端截图桥接未返回图像数据"},
        )
    if int(data.get("bytes") or 0) > _MAX_SCREENSHOT_BYTES:
        raise HTTPException(
            status_code=413,
            detail={"code": "screenshot_too_large", "message": "截图体积超过 4MB 上限"},
        )
    return data


@router.post("/api/agent/v1/screenshot", response_model=AgentScreenshotResponse)
async def agent_capture_screenshot(
    body: AgentScreenshotRequest,
    request: Request,
    token_record: dict[str, Any] = Depends(_authenticate_agent),
) -> dict[str, Any]:
    """获取 Pensieve 桌面端实时窗口截屏（需 screen 权限）或指定思考画板矢量/位图快照（需 read 权限）。"""
    if body.target == "window":
        _assert_token_scopes(token_record, "screen")
        if body.format == "svg":
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "invalid_format",
                    "message": "实时窗口截屏仅支持 png 或 jpeg；如需矢量图，请将 target 设为 'board' 并传入 board_id。",
                },
            )
        captured = await _call_desktop_capture_bridge(
            "/internal/capture/window",
            {
                "format": body.format,
                "quality": body.quality,
                "max_width": body.max_width,
            },
        )
        return {
            "ok": True,
            "target": "window",
            "board_id": None,
            "format": body.format,
            "mime_type": str(captured.get("mime_type") or f"image/{body.format}"),
            "width": int(captured.get("width") or 0),
            "height": int(captured.get("height") or 0),
            "bytes": int(captured.get("bytes") or 0),
            "route": str(captured.get("route") or "/"),
            "theme": str(captured.get("theme") or "light"),
            "window_state": str(captured.get("window_state") or "normal"),
            "captured_at": str(captured.get("captured_at") or datetime.now(timezone.utc).isoformat()),
            "image_base64": str(captured["image_base64"]),
            "svg": None,
        }

    # target == "board"
    _assert_token_scopes(token_record, "read")
    clean_board_id = (body.board_id or "").strip()
    if not clean_board_id:
        raise HTTPException(
            status_code=422,
            detail={"code": "missing_board_id", "message": "target='board' 时必须提供 board_id"},
        )
    try:
        snapshot = get_latest_board_snapshot(request.app.state.db, clean_board_id)
    except (ThinkingBoardNotFound, LookupError) as exc:
        raise HTTPException(404, str(exc)) from exc

    board = snapshot["board"]
    refs = list_export_reference_citations(request.app.state.db, clean_board_id)
    svg_markup, width, height = render_board_svg(
        title=str(board.get("title") or "思考画板"),
        graph=snapshot["graph"],
        include_candidates=body.include_candidates,
        layout_mode=body.layout_mode,
        dark=(body.theme == "dark"),
        references=refs,
    )
    svg_bytes = svg_markup.encode("utf-8")
    if len(svg_bytes) > _MAX_SCREENSHOT_BYTES:
        raise HTTPException(
            status_code=413,
            detail={"code": "screenshot_too_large", "message": "画板矢量图体积超过 4MB 上限"},
        )

    if body.format == "svg":
        return {
            "ok": True,
            "target": "board",
            "board_id": clean_board_id,
            "format": "svg",
            "mime_type": "image/svg+xml",
            "width": width,
            "height": height,
            "bytes": len(svg_bytes),
            "route": f"/write?board={clean_board_id}",
            "theme": body.theme,
            "window_state": None,
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "image_base64": None,
            "svg": svg_markup,
        }

    rasterized = await _call_desktop_capture_bridge(
        "/internal/capture/svg",
        {
            "svg": svg_markup,
            "width": width,
            "height": height,
            "format": body.format,
            "quality": body.quality,
            "max_width": body.max_width,
            "scale": body.scale,
        },
    )
    return {
        "ok": True,
        "target": "board",
        "board_id": clean_board_id,
        "format": body.format,
        "mime_type": str(rasterized.get("mime_type") or f"image/{body.format}"),
        "width": int(rasterized.get("width") or width),
        "height": int(rasterized.get("height") or height),
        "bytes": int(rasterized.get("bytes") or 0),
        "route": f"/write?board={clean_board_id}",
        "theme": body.theme,
        "window_state": None,
        "captured_at": str(rasterized.get("captured_at") or datetime.now(timezone.utc).isoformat()),
        "image_base64": str(rasterized["image_base64"]),
        "svg": None,
    }


# —— 动态 MCP 清单、资源与统一分发接口（实现安装端无感更新） ————————


class AgentMcpManifestResponse(BaseModel):
    ok: bool = True
    manifest_version: str
    server_version: str
    tools: list[dict[str, Any]]
    resources: list[dict[str, Any]]
    app_html_available: bool


class AgentMcpBoardHtmlResponse(BaseModel):
    ok: bool = True
    uri: str
    mime_type: str
    html: str
    sha256: str


class AgentMcpCallRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    arguments: dict[str, Any] = Field(default_factory=dict)


class AgentMcpCallResponse(BaseModel):
    ok: bool = True
    content: list[dict[str, Any]]
    structured_content: dict[str, Any] | None = None
    is_error: bool = False


def _resolve_mcp_tool_error(result: dict[str, Any]) -> bool:
    """仅依据结构化终态字段判定 MCP 工具是否失败，绝不扫描自然语言错误文案。

    映射契约：
    - completion_reason == 'completed' / 'skipped' -> 正常完成（除非显式 ok is False）
    - completion_reason == 'failed' / 'cancelled' -> 工具失败（is_error=True）
    - 无 completion_reason 时，显式 ok is False -> 工具失败
    """
    reason = result.get("completion_reason")
    if isinstance(reason, str) and reason:
        if reason in ("failed", "cancelled"):
            return True
        if reason in ("completed", "skipped"):
            return result.get("ok") is False
        return True
    if isinstance(result.get("ok"), bool):
        return not result["ok"]
    return False


def _format_mcp_call_envelope(tool_name: str, result: dict[str, Any]) -> dict[str, Any]:
    is_error = _resolve_mcp_tool_error(result)
    envelope_ok = not is_error
    if (
        tool_name == "pensieve_capture_screenshot"
        and isinstance(result.get("image_base64"), str)
        and result["image_base64"]
    ):
        mime_type = str(result.get("mime_type") or "image/png")
        image_b64 = result["image_base64"]
        meta = {key: value for key, value in result.items() if key != "image_base64"}
        return {
            "ok": envelope_ok,
            "content": [
                {"type": "image", "data": image_b64, "mimeType": mime_type},
                {"type": "text", "text": json.dumps(meta, ensure_ascii=False, indent=2)},
            ],
            "structured_content": meta,
            "is_error": is_error,
        }
    return {
        "ok": envelope_ok,
        "content": [
            {"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)},
        ],
        "structured_content": result,
        "is_error": is_error,
    }


@router.get("/api/agent/v1/mcp/manifest", response_model=AgentMcpManifestResponse)
def agent_mcp_manifest(
    _: dict[str, Any] = Depends(_authenticate_agent),
) -> dict[str, Any]:
    """下发后端权威 MCP 工具清单、资源描述与内容哈希，供安装端动态发现与热通知。"""
    return build_mcp_manifest()


@router.get("/api/agent/v1/mcp/resources/board-html", response_model=AgentMcpBoardHtmlResponse)
def agent_mcp_board_html(
    _: dict[str, Any] = Depends(_authenticate_agent),
) -> dict[str, Any]:
    """下发最新版 MCP App 单文件思考画板 HTML，供安装端无感刷新右侧栏 UI。"""
    loaded = read_mcp_app_html()
    if loaded is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "mcp_app_html_missing", "message": "后端尚未打包 pensieve-app.html"},
        )
    html_text, sha256 = loaded
    return {
        "ok": True,
        "uri": APP_RESOURCE_URI,
        "mime_type": APP_RESOURCE_MIME,
        "html": html_text,
        "sha256": sha256,
    }


def _validate_model(model_cls: type[BaseModel], raw: dict[str, Any]) -> Any:
    try:
        return model_cls.model_validate(raw)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc


def _load_parallel_worker_module() -> Any:
    """加载伴随并行思考画板 Worker 配置模块（兼容源码运行与 PyInstaller 打包桌面端）。"""
    try:
        from tools import pensieve_parallel_worker as worker_mod

        return worker_mod
    except Exception:
        pass
    cached = sys.modules.get("pensieve_parallel_worker")
    if cached is not None:
        return cached
    candidate = resolve_bridge_assets_dir() / "pensieve_parallel_worker.py"
    if not candidate.is_file():
        raise HTTPException(503, "伴随并行画板配置模块不可用")
    spec = importlib.util.spec_from_file_location("pensieve_parallel_worker", str(candidate))
    if spec is None or spec.loader is None:
        raise HTTPException(503, "伴随并行画板配置模块加载失败")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["pensieve_parallel_worker"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception as exc:
        sys.modules.pop("pensieve_parallel_worker", None)
        raise HTTPException(503, f"伴随并行画板配置模块初始化失败：{exc}") from exc
    return mod


@router.post("/api/agent/v1/mcp/call", response_model=AgentMcpCallResponse)
async def agent_mcp_call(
    body: AgentMcpCallRequest,
    request: Request,
    token_record: dict[str, Any] = Depends(_authenticate_agent),
) -> dict[str, Any]:
    """统一 MCP 工具执行入口：由后端权威路由并复用既有权限域与参数校验，新增工具无需升级安装端脚本。"""
    name = body.name.strip()
    args = body.arguments or {}

    if name == "pensieve_get_context":
        _assert_token_scopes(token_record, "read")
        res = await run_in_threadpool(agent_get_context, request=request, token_record=token_record)
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_read_board":
        _assert_token_scopes(token_record, "read")
        bid = str(args.get("board_id") or "").strip()
        if not bid:
            raise HTTPException(422, "缺少必填参数 board_id")
        raw_view = str(args.get("view") or "full").strip()
        if raw_view not in ("full", "outline", "open_blockers"):
            raise HTTPException(422, f"非法 view 参数：{raw_view}")
        res = await run_in_threadpool(
            agent_read_board,
            board_id=bid,
            request=request,
            view=raw_view,  # type: ignore[arg-type]
            _=token_record,
        )
        return _format_mcp_call_envelope(name, res)

    if name in ("pensieve_search_knowledge", "pensieve_app_search_knowledge"):
        _assert_token_scopes(token_record, "read")
        q = str(args.get("query") or "").strip()
        if not q:
            raise HTTPException(422, "缺少必填参数 query")
        raw_scope = str(args.get("scope") or "all").strip()
        if raw_scope not in ("all", "cards", "boards", "diaries", "inbox", "items"):
            raise HTTPException(422, f"非法 scope 参数：{raw_scope}")
        raw_limit = int(args.get("limit") or 20)
        raw_limit = max(1, min(50, raw_limit))
        res = await run_in_threadpool(
            agent_search_knowledge,
            request=request,
            q=q,
            scope=raw_scope,  # type: ignore[arg-type]
            limit=raw_limit,
            _=token_record,
        )
        res["ok"] = True
        res["mode"] = "desktop"
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_app_read_reference":
        _assert_token_scopes(token_record, "read")
        clean_doc = str(args.get("doc_id") or "").strip()
        if not clean_doc:
            raise HTTPException(422, "缺少必填参数 doc_id")
        res = await run_in_threadpool(
            agent_read_reference_detail,
            doc_id=clean_doc,
            request=request,
            _=token_record,
        )
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_open_board":
        bid = str(args.get("board_id") or "").strip() or None
        raw_ops = args.get("ops")
        if raw_ops is not None and not isinstance(raw_ops, list):
            raise HTTPException(422, "ops 必须是数组")
        raw_title = args.get("title")
        has_title = raw_title is not None and bool(str(raw_title).strip())
        has_body = args.get("body") is not None
        replace_graph = bool(args.get("replace_graph"))
        has_mutation = bool(raw_ops) or replace_graph or has_title or has_body
        if has_mutation:
            _assert_token_scopes(token_record, "write")
            push_payload: dict[str, Any] = {"ops": list(raw_ops or [])}
            if bid:
                push_payload["board_id"] = bid
            if has_title:
                push_payload["title"] = str(raw_title).strip()
            if has_body:
                push_payload["body"] = str(args["body"])
            if replace_graph:
                push_payload["replace_graph"] = True
            req_model = _validate_model(AgentPushCardsRequest, push_payload)
            res = await run_in_threadpool(agent_push_cards, body=req_model, request=request, _=token_record)
            res["mode"] = "desktop"
            res["boards"] = await run_in_threadpool(list_thinking_boards, request.app.state.db, limit=20)
            return _format_mcp_call_envelope(name, res)

        _assert_token_scopes(token_record, "read")
        if bid:
            res = await run_in_threadpool(agent_read_board, board_id=bid, request=request, _=token_record)
            res["mode"] = "desktop"
            return _format_mcp_call_envelope(name, res)
        boards = await run_in_threadpool(list_thinking_boards, request.app.state.db, limit=20)
        if boards:
            first_id = str(boards[0]["board_id"])
            res = await run_in_threadpool(agent_read_board, board_id=first_id, request=request, _=token_record)
            res["mode"] = "desktop"
            res["boards"] = boards
            return _format_mcp_call_envelope(name, res)
        _assert_token_scopes(token_record, "write")
        created = await run_in_threadpool(
            agent_upsert_board,
            body=UpsertBoardRequest(title="思考画板", body=""),
            request=request,
            _=token_record,
        )
        created["mode"] = "desktop"
        created["graph"] = {"nodes": [], "edges": []}
        created["boards"] = [created["board"]]
        return _format_mcp_call_envelope(name, created)

    if name == "pensieve_upsert_board":
        _assert_token_scopes(token_record, "write")
        req_model = _validate_model(UpsertBoardRequest, args)
        res = await run_in_threadpool(agent_upsert_board, body=req_model, request=request, _=token_record)
        return _format_mcp_call_envelope(name, res)

    if name in ("pensieve_triage_diagnostic", "pensieve_app_triage_diagnostic"):
        payload = dict(args)
        if name == "pensieve_app_triage_diagnostic":
            payload["persist"] = True
        req_model = _validate_model(AgentTriageDiagnosticRequest, payload)
        res = await run_in_threadpool(
            agent_triage_diagnostic,
            body=req_model,
            request=request,
            token_record=token_record,
        )
        res["mode"] = "desktop"
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_push_cards":
        _assert_token_scopes(token_record, "write")
        req_model = _validate_model(AgentPushCardsRequest, args)
        res = await run_in_threadpool(agent_push_cards, body=req_model, request=request, _=token_record)
        res["mode"] = "desktop"
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_attach_reference":
        _assert_token_scopes(token_record, "write")
        req_model = _validate_model(AgentAttachReferenceRequest, args)
        res = await agent_attach_reference(body=req_model, request=request, _=token_record)
        res["mode"] = "desktop"
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_add_inbox":
        _assert_token_scopes(token_record, "write")
        req_model = _validate_model(AddInboxRequest, args)
        res = await run_in_threadpool(agent_add_inbox, body=req_model, request=request, _=token_record)
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_append_diary":
        _assert_token_scopes(token_record, "write")
        req_model = _validate_model(AppendDiaryRequest, args)
        res = await run_in_threadpool(agent_append_diary, body=req_model, request=request, _=token_record)
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_generate_cards":
        _assert_token_scopes(token_record, "ai")
        req_model = _validate_model(GenerateCardsRequest, args)
        res = await agent_generate_cards(body=req_model, request=request, token_record=token_record)
        res["mode"] = "desktop"
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_diverge_card":
        _assert_token_scopes(token_record, "ai")
        req_model = _validate_model(DivergeCardRequest, args)
        res = await agent_diverge_card(body=req_model, request=request, token_record=token_record)
        res["mode"] = "desktop"
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_summarize":
        _assert_token_scopes(token_record, "ai")
        req_model = _validate_model(SummarizeRequest, args)
        cancel_event = threading.Event()
        ctx_token = _SUMMARIZE_CANCEL_EVENT.set(cancel_event)
        try:
            # 显式 abandon_on_cancel=True，确保 AnyIO >= 4.17 下取消请求立即触发 CancelledError
            # 并置位 cancel_event，阻止后台线程唤醒后写入孤儿画板。
            res = await anyio.to_thread.run_sync(
                functools.partial(
                    agent_summarize,
                    body=req_model,
                    request=request,
                    token_record=token_record,
                ),
                abandon_on_cancel=True,
            )
        except asyncio.CancelledError:
            cancel_event.set()
            raise
        finally:
            _SUMMARIZE_CANCEL_EVENT.reset(ctx_token)
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_capture_screenshot":
        req_model = _validate_model(AgentScreenshotRequest, args)
        res = await agent_capture_screenshot(body=req_model, request=request, token_record=token_record)
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_app_list_boards":
        _assert_token_scopes(token_record, "read")
        boards = await run_in_threadpool(list_thinking_boards, request.app.state.db, limit=20)
        return _format_mcp_call_envelope(name, {"mode": "desktop", "boards": boards})

    if name == "pensieve_app_read_board":
        _assert_token_scopes(token_record, "read")
        bid = str(args.get("board_id") or "").strip()
        if not bid:
            raise HTTPException(422, "缺少必填参数 board_id")
        res = await run_in_threadpool(agent_read_board, board_id=bid, request=request, _=token_record)
        res["mode"] = "desktop"
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_app_save_graph":
        _assert_token_scopes(token_record, "write")
        graph = args.get("graph") if isinstance(args.get("graph"), dict) else {"nodes": [], "edges": []}
        req_model = _validate_model(
            PensieveAppSaveGraphRequest,
            {
                "board_id": str(args.get("board_id") or "").strip() or None,
                "title": str(args.get("title") or "").strip() or None,
                "body": str(args["body"]) if args.get("body") is not None else None,
                "graph": graph,
                "layout_only": bool(args.get("layout_only", False)),
            },
        )
        res = await run_in_threadpool(_save_app_full_graph, req_model, request)
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_app_save_to_inbox":
        _assert_token_scopes(token_record, "write")
        payload = {
            "title": str(args.get("title") or "").strip(),
            "content": str(args.get("content") or "").strip(),
            "kb_mode": str(args.get("kb_mode") or "sidecar").strip(),
            "source_path": str(args.get("source_path") or "").strip() or None,
        }
        req_model = _validate_model(AddInboxRequest, payload)
        res = await run_in_threadpool(agent_add_inbox, body=req_model, request=request, _=token_record)
        res["mode"] = "desktop"
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_app_import_board":
        _assert_token_scopes(token_record, "write")
        req_model = _validate_model(AgentImportBoardRequest, args)
        res = await run_in_threadpool(agent_import_board, body=req_model, request=request, _=token_record)
        res["mode"] = "desktop"
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_app_export_board":
        _assert_token_scopes(token_record, "read")
        bid = str(args.get("board_id") or "").strip()
        if not bid:
            raise HTTPException(422, "缺少必填参数 board_id")
        fmt = str(args.get("format") or "md").strip().lower()
        if fmt not in ("dossier", "json", "md", "xmind", "canvas", "opml", "mermaid", "svg"):
            raise HTTPException(422, f"不支持的导出格式：{fmt}")
        direction = str(args.get("direction") or "TD").strip().upper()
        if direction not in ("TD", "LR"):
            direction = "TD"
        svg_theme_raw = str(args.get("svg_theme") or "adaptive").strip().lower()
        svg_theme = svg_theme_raw if svg_theme_raw in ("adaptive", "light", "dark") else "adaptive"
        res = await run_in_threadpool(
            agent_export_board,
            board_id=bid,
            request=request,
            format=fmt,  # type: ignore[arg-type]
            include_candidates=bool(args.get("include_candidates")),
            direction=direction,  # type: ignore[arg-type]
            svg_theme=svg_theme,  # type: ignore[arg-type]
            _=token_record,
        )
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_app_get_parallel_status":
        _assert_token_scopes(token_record, "read")
        worker_mod = _load_parallel_worker_module()
        data_dir = worker_mod.resolve_plugin_data_dir()
        env_raw = os.environ.get("PENSIEVE_PARALLEL_MODE", "").strip().lower()
        return _format_mcp_call_envelope(
            name,
            {
                "ok": True,
                "mode": "desktop",
                "parallel_mode": worker_mod.resolve_parallel_mode(data_dir),
                "env_override": env_raw in worker_mod.VALID_PARALLEL_MODES,
            },
        )

    if name == "pensieve_app_set_parallel_mode":
        _assert_token_scopes(token_record, "write")
        worker_mod = _load_parallel_worker_module()
        data_dir = worker_mod.resolve_plugin_data_dir()
        raw_mode = str(args.get("mode") or "").strip().lower()
        try:
            saved_mode = worker_mod.set_parallel_mode(data_dir, raw_mode)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        env_raw = os.environ.get("PENSIEVE_PARALLEL_MODE", "").strip().lower()
        return _format_mcp_call_envelope(
            name,
            {
                "ok": True,
                "mode": "desktop",
                "parallel_mode": saved_mode,
                "env_override": env_raw in worker_mod.VALID_PARALLEL_MODES,
            },
        )

    raise HTTPException(
        status_code=404,
        detail={"code": "unknown_mcp_tool", "message": f"未知 MCP 工具：{name}"},
    )


module = PensieveModule(name="agent_api", routers=[router])
