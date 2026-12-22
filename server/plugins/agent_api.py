"""面向 Claude Code 等外部 AI Agent 的受控 HTTP 接口插件。"""

from __future__ import annotations

import base64
from datetime import date as date_type, datetime, timezone
import json
import os
from typing import Any, Literal
from urllib.parse import urlparse
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request
import httpx
from pydantic import BaseModel, Field, ValidationError

from ..mcp_registry import (
    APP_RESOURCE_MIME,
    APP_RESOURCE_URI,
    build_mcp_manifest,
    read_mcp_app_html,
)
from ..thinking_io import (
    ThinkingIOError,
    export_board_payload,
    import_board_payload,
    render_board_svg,
)

from ..agent_service import (
    AgentModelUnavailableError,
    build_claude_mcp_command,
    collect_diverged_cards,
    collect_thinking_cards,
    get_agent_endpoint_info,
    get_latest_board_snapshot,
    ingest_inbox_knowledge,
    summarize_with_runtime,
)
from ..capture import CaptureError, save_capture
from ..inbox import list_inbox
from ..judgments.api_schema import AcceptedSpan, CaptureRequest
from ..pensieve import PensieveModule
from ..schema import SchemaError
from ..spans import SpanRangeError
from ..thinking_graph import (
    ThinkingBoardError,
    ThinkingBoardNotFound,
    ThinkingTopology,
    apply_graph_op,
    create_checkpoint,
    create_thinking_board,
    describe_engine_runtime,
    get_thinking_board,
    list_checkpoints,
    list_thinking_boards,
    normalize_graph_state,
    update_thinking_board,
)
from .imports import require_session
from .thinking import GraphStateModel, _resolve_engine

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


class AddInboxRequest(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    content: str = Field(min_length=1, max_length=200_000)
    kb_mode: Literal["context", "sidecar", "off"] = "context"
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
    board_id: str | None = None
    persisted: bool
    ckpt_id: str | None = None
    nodes: list[dict[str, Any]]
    edges: list[dict[str, Any]]
    ops_count: int
    gate: dict[str, Any] | None = None
    rag_hints: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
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
    board_id: str | None = None
    target_node_id: str
    persisted: bool
    ckpt_id: str | None = None
    added_nodes: list[dict[str, Any]]
    added_edges: list[dict[str, Any]]
    nodes: list[dict[str, Any]]
    edges: list[dict[str, Any]]
    ops_count: int
    diverge_meta: dict[str, Any] | None = None
    warnings: list[str] = Field(default_factory=list)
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
    boards = list_thinking_boards(db)[:20]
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


@router.get("/api/agent/v1/boards/{board_id}", response_model=AgentBoardDetailResponse)
def agent_read_board(
    board_id: str,
    request: Request,
    _: dict[str, Any] = Depends(require_agent_scope("read")),
) -> dict[str, Any]:
    try:
        snapshot = get_latest_board_snapshot(request.app.state.db, board_id)
    except ThinkingBoardNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    return {
        "ok": True,
        "board": snapshot["board"],
        "active_ckpt_id": snapshot["active_ckpt_id"],
        "checkpoint_count": snapshot["checkpoint_count"],
        "graph": snapshot["graph"],
        "references": snapshot["references"],
    }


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
            return {"ok": True, "created": True, "mode": body.mode, "board": board}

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
        return {"ok": True, "created": False, "mode": body.mode, "board": board}
    except ThinkingBoardNotFound as exc:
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


@router.post("/api/agent/v1/thinking/generate-cards", response_model=GenerateCardsResponse)
async def agent_generate_cards(
    body: GenerateCardsRequest,
    request: Request,
    token_record: dict[str, Any] = Depends(require_agent_scope("ai")),
) -> dict[str, Any]:
    if body.persist_board_id and body.persist_board_id.strip():
        _assert_token_scopes(token_record, "write")
    try:
        return await collect_thinking_cards(
            request,
            text=body.text,
            board_id=body.board_id,
            persist_board_id=body.persist_board_id,
            current_graph=body.current_graph.to_wire_dict() if body.current_graph else None,
            topology_override=body.topology_override,
            mood=body.mood,
            energy=body.energy,
        )
    except ThinkingBoardNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except AgentModelUnavailableError as exc:
        raise HTTPException(503, {"code": exc.code, "message": str(exc)}) from exc


@router.post("/api/agent/v1/thinking/diverge-card", response_model=DivergeCardResponse)
async def agent_diverge_card(
    body: DivergeCardRequest,
    request: Request,
    token_record: dict[str, Any] = Depends(require_agent_scope("ai")),
) -> dict[str, Any]:
    if body.persist:
        _assert_token_scopes(token_record, "write")
    try:
        return await collect_diverged_cards(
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
    except ThinkingBoardNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except AgentModelUnavailableError as exc:
        raise HTTPException(503, {"code": exc.code, "message": str(exc)}) from exc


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
    except ThinkingBoardNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except AgentModelUnavailableError as exc:
        raise HTTPException(503, {"code": exc.code, "message": str(exc)}) from exc


class AgentPushCardsRequest(BaseModel):
    board_id: str | None = Field(default=None, max_length=128)
    title: str | None = Field(default=None, max_length=120)
    body: str | None = Field(default=None, max_length=50_000)
    ops: list[dict[str, Any]] = Field(default_factory=list, max_length=200)
    replace_graph: bool = False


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


@router.post("/api/agent/v1/boards/push-cards", response_model=AgentPushCardsResponse)
def agent_push_cards(
    body: AgentPushCardsRequest,
    request: Request,
    _: dict[str, Any] = Depends(require_agent_scope("write")),
) -> dict[str, Any]:
    """允许外部 Agent 直接提交结构化 IBIS ops 新建或增量更新思考画板（无需本地 SGLang）。"""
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
    except ThinkingBoardNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ThinkingBoardError as exc:
        raise HTTPException(400, str(exc)) from exc

    working = normalize_graph_state(base_graph)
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
            op.setdefault("kind", "fact")
            op.setdefault("parent_id", None)
            op.setdefault("origin", "node_input")
            op.setdefault("stage", "committed")
            if op.get("kind") == "source":
                op["origin"] = "reference"
        elif op_type == "upsert_edge":
            if not op.get("from") or not op.get("to"):
                continue
            op.setdefault("id", f"e_{op['from']}_{op['to']}_{uuid.uuid4().hex[:4]}")
            op.setdefault("relation", "展开")
        elif op_type == "remove_node" and not op.get("id"):
            continue
        working = apply_graph_op(working, op)
        applied += 1

    working = normalize_graph_state(working)
    ckpt = create_checkpoint(
        db,
        diary_id=board["board_id"],
        parent_ckpt_id=parent_ckpt_id,
        diary_body_snapshot=next_body,
        graph=working,
        metrics={"source": "agent_push_cards", "applied_ops": applied},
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
    format: Literal["json", "md", "xmind", "canvas", "opml", "mermaid", "svg"] = Query(default="md"),
    include_candidates: bool = Query(default=False),
    direction: Literal["TD", "LR"] = Query(default="TD"),
    _: dict[str, Any] = Depends(require_agent_scope("read")),
) -> dict[str, Any]:
    try:
        snapshot = get_latest_board_snapshot(request.app.state.db, board_id)
    except ThinkingBoardNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    board = snapshot["board"]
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
    except ThinkingBoardNotFound as exc:
        raise HTTPException(404, str(exc)) from exc

    board = snapshot["board"]
    svg_markup, width, height = render_board_svg(
        title=str(board.get("title") or "思考画板"),
        graph=snapshot["graph"],
        include_candidates=body.include_candidates,
        layout_mode=body.layout_mode,
        dark=(body.theme == "dark"),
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


def _format_mcp_call_envelope(tool_name: str, result: dict[str, Any]) -> dict[str, Any]:
    if (
        tool_name == "pensieve_capture_screenshot"
        and isinstance(result.get("image_base64"), str)
        and result["image_base64"]
    ):
        mime_type = str(result.get("mime_type") or "image/png")
        image_b64 = result["image_base64"]
        meta = {key: value for key, value in result.items() if key != "image_base64"}
        return {
            "ok": True,
            "content": [
                {"type": "image", "data": image_b64, "mimeType": mime_type},
                {"type": "text", "text": json.dumps(meta, ensure_ascii=False, indent=2)},
            ],
            "structured_content": meta,
            "is_error": False,
        }
    return {
        "ok": True,
        "content": [
            {"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)},
        ],
        "structured_content": result,
        "is_error": False,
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
        res = agent_get_context(request=request, token_record=token_record)
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_read_board":
        _assert_token_scopes(token_record, "read")
        bid = str(args.get("board_id") or "").strip()
        if not bid:
            raise HTTPException(422, "缺少必填参数 board_id")
        res = agent_read_board(board_id=bid, request=request, _=token_record)
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_open_board":
        _assert_token_scopes(token_record, "read")
        bid = str(args.get("board_id") or "").strip() or None
        if bid:
            res = agent_read_board(board_id=bid, request=request, _=token_record)
            res["mode"] = "desktop"
            return _format_mcp_call_envelope(name, res)
        boards = list_thinking_boards(request.app.state.db)[:20]
        if boards:
            first_id = str(boards[0]["board_id"])
            res = agent_read_board(board_id=first_id, request=request, _=token_record)
            res["mode"] = "desktop"
            res["boards"] = boards
            return _format_mcp_call_envelope(name, res)
        _assert_token_scopes(token_record, "write")
        created = agent_upsert_board(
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
        res = agent_upsert_board(body=req_model, request=request, _=token_record)
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_push_cards":
        _assert_token_scopes(token_record, "write")
        req_model = _validate_model(AgentPushCardsRequest, args)
        res = agent_push_cards(body=req_model, request=request, _=token_record)
        res["mode"] = "desktop"
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_add_inbox":
        _assert_token_scopes(token_record, "write")
        req_model = _validate_model(AddInboxRequest, args)
        res = agent_add_inbox(body=req_model, request=request, _=token_record)
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_append_diary":
        _assert_token_scopes(token_record, "write")
        req_model = _validate_model(AppendDiaryRequest, args)
        res = agent_append_diary(body=req_model, request=request, _=token_record)
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_generate_cards":
        _assert_token_scopes(token_record, "ai")
        req_model = _validate_model(GenerateCardsRequest, args)
        res = await agent_generate_cards(body=req_model, request=request, token_record=token_record)
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_diverge_card":
        _assert_token_scopes(token_record, "ai")
        req_model = _validate_model(DivergeCardRequest, args)
        res = await agent_diverge_card(body=req_model, request=request, token_record=token_record)
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_summarize":
        _assert_token_scopes(token_record, "ai")
        req_model = _validate_model(SummarizeRequest, args)
        res = agent_summarize(body=req_model, request=request, token_record=token_record)
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_capture_screenshot":
        req_model = _validate_model(AgentScreenshotRequest, args)
        res = await agent_capture_screenshot(body=req_model, request=request, token_record=token_record)
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_app_list_boards":
        _assert_token_scopes(token_record, "read")
        boards = list_thinking_boards(request.app.state.db)[:20]
        return _format_mcp_call_envelope(name, {"mode": "desktop", "boards": boards})

    if name == "pensieve_app_read_board":
        _assert_token_scopes(token_record, "read")
        bid = str(args.get("board_id") or "").strip()
        if not bid:
            raise HTTPException(422, "缺少必填参数 board_id")
        res = agent_read_board(board_id=bid, request=request, _=token_record)
        res["mode"] = "desktop"
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_app_save_graph":
        _assert_token_scopes(token_record, "write")
        graph = args.get("graph") if isinstance(args.get("graph"), dict) else {"nodes": [], "edges": []}
        ops: list[dict[str, Any]] = []
        for node in graph.get("nodes") or []:
            if isinstance(node, dict) and node.get("id"):
                ops.append({"op": "upsert_node", **node})
        for edge in graph.get("edges") or []:
            if isinstance(edge, dict) and edge.get("from") and edge.get("to"):
                ops.append({"op": "upsert_edge", **edge})
        req_model = _validate_model(
            AgentPushCardsRequest,
            {
                "board_id": str(args.get("board_id") or "").strip() or None,
                "title": str(args.get("title") or "").strip() or None,
                "body": str(args["body"]) if args.get("body") is not None else None,
                "ops": ops,
                "replace_graph": True,
            },
        )
        res = agent_push_cards(body=req_model, request=request, _=token_record)
        res["mode"] = "desktop"
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_app_import_board":
        _assert_token_scopes(token_record, "write")
        req_model = _validate_model(AgentImportBoardRequest, args)
        res = agent_import_board(body=req_model, request=request, _=token_record)
        res["mode"] = "desktop"
        return _format_mcp_call_envelope(name, res)

    if name == "pensieve_app_export_board":
        _assert_token_scopes(token_record, "read")
        bid = str(args.get("board_id") or "").strip()
        if not bid:
            raise HTTPException(422, "缺少必填参数 board_id")
        fmt = str(args.get("format") or "md").strip().lower()
        if fmt not in ("json", "md", "xmind", "canvas", "opml", "mermaid", "svg"):
            raise HTTPException(422, f"不支持的导出格式：{fmt}")
        direction = str(args.get("direction") or "TD").strip().upper()
        if direction not in ("TD", "LR"):
            direction = "TD"
        res = agent_export_board(
            board_id=bid,
            request=request,
            format=fmt,  # type: ignore[arg-type]
            include_candidates=bool(args.get("include_candidates")),
            direction=direction,  # type: ignore[arg-type]
            _=token_record,
        )
        return _format_mcp_call_envelope(name, res)

    raise HTTPException(
        status_code=404,
        detail={"code": "unknown_mcp_tool", "message": f"未知 MCP 工具：{name}"},
    )


module = PensieveModule(name="agent_api", routers=[router])
