"""移动同步插件：能力发现、T14 读路由与 T15 操作提交/查询。

已注册的路由只包含真实实现：能力发现、创建快照、快照分页、首次 complete
（固定 H2 + 追赶游标）、固定窗口变化、版本详情分块、操作提交与只读回执查询。
未实施的 T15 操作类型不公告（``FEATURES``），提交时明确拒绝。

生产 OpenAPI 由仓库脚本从运行中的 FastAPI 生成（T04 契约 §12），本插件不手写
schema 文件，也不手改 ``frontend/openapi.json``。

本插件的所有请求级失败响应体是冻结的顶层 ``MobileSyncError``
（code/message/retryable），不是 FastAPI 默认的 ``{"detail": ...}`` 外壳；
会话缺失、输入校验与显式同步错误都走同一形状，其它旧业务路由的错误契约不变。
"""

from __future__ import annotations

import functools
import logging
from typing import Literal

from fastapi import APIRouter, Cookie, Depends, FastAPI, Path, Query, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from ..auth import COOKIE_NAME
from ..pensieve import PensieveModule
from ..sync import capture_processing
from ..sync import details as detail_store
from ..sync import service, snapshots
from ..sync.repository import SyncProtocolError, SyncRepository
from . import mobile_sync_contract as sync_contract

router = APIRouter()
logger = logging.getLogger(__name__)

MOBILE_SYNC_PREFIX = "/api/mobile-sync"

_STATUS_BY_CODE = {
    "auth_required": 401,
    "epoch_changed": 409,
    "version_conflict": 409,
    "generation_stale": 409,
    "entity_deleted": 410,
    "source_invalidated": 409,
    "operation_key_reused": 409,
    "snapshot_expired": 410,
    "cursor_expired": 410,
    "change_group_too_large": 422,
    "entity_detail_too_large": 422,
    "body_too_large": 422,
    "invalid_request": 400,
    "rate_limited": 429,
    "provider_unavailable": 503,
    "internal_error": 500,
}


class MobileSyncHTTPError(Exception):
    """请求级同步失败：响应体就是冻结的 ``MobileSyncError``。"""

    def __init__(self, status_code: int, payload: dict) -> None:
        super().__init__(payload.get("message", ""))
        self.status_code = status_code
        self.payload = payload


def _error_payload(code: str, message: str, *, retryable: bool = False,
                   current_state: str | None = None) -> dict:
    payload: dict = {"code": code, "message": message, "retryable": retryable}
    if current_state is not None:
        payload["current_state"] = current_state
    return payload


def _raise_sync_error(exc: SyncProtocolError) -> None:
    raise MobileSyncHTTPError(
        _STATUS_BY_CODE.get(exc.code, 500), exc.as_error()
    )


def require_sync_session(
    request: Request,
    pensieve_session: str | None = Cookie(default=None, alias=COOKIE_NAME),
) -> str:
    """会话校验：失败也返回同步协议的顶层错误体（auth_required）。"""
    database = request.app.state.db
    try:
        if not pensieve_session or not database.get_session(pensieve_session):
            raise MobileSyncHTTPError(
                401,
                _error_payload("auth_required", "未登录，请先登录后再同步"),
            )
    except MobileSyncHTTPError:
        raise
    except Exception:
        # 依赖在路由函数之外解析：这里的意外 sqlite 失败同样要脱敏成顶层
        # internal_error（retryable），不能落到默认 500 外壳。
        logger.exception("mobile-sync 会话校验内部错误")
        raise MobileSyncHTTPError(
            500,
            _error_payload(
                "internal_error", "同步服务暂时不可用，请稍后重试", retryable=True
            ),
        ) from None
    return pensieve_session


def _sync_route(fn):
    """同步读路由的服务器错误边界。

    sqlite 写锁超时等意外异常只在 mobile-sync 命名空间内收敛为脱敏的顶层
    ``internal_error``（retryable=true），不把底层异常文本/SQL 回给客户端；旧
    业务路由的默认错误外壳完全不变。显式协议错误仍按冻结映射转换。
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except MobileSyncHTTPError:
            raise
        except SyncProtocolError as exc:
            _raise_sync_error(exc)
        except Exception:
            logger.exception("mobile-sync 路由内部错误")
            raise MobileSyncHTTPError(
                500,
                _error_payload(
                    "internal_error", "同步服务暂时不可用，请稍后重试", retryable=True
                ),
            ) from None

    return wrapper


@router.get(
    f"{MOBILE_SYNC_PREFIX}/capabilities",
    responses=sync_contract.responses("get", f"{MOBILE_SYNC_PREFIX}/capabilities"),
)
@_sync_route
def capabilities(request: Request, _: str = Depends(require_sync_session)) -> dict:
    return SyncRepository(request.app.state.db).capabilities()


@router.post(
    f"{MOBILE_SYNC_PREFIX}/operations",
    responses=sync_contract.responses("post", f"{MOBILE_SYNC_PREFIX}/operations"),
    openapi_extra=sync_contract.request_body("post", f"{MOBILE_SYNC_PREFIX}/operations"),
)
@_sync_route
def submit_operations(body: dict, request: Request,
                      _: str = Depends(require_sync_session)) -> dict:
    """提交操作信封（首版 operations 上限 1），返回每项的原子回执。"""
    return service.submit_operation(request.app.state.db, body=body)


@router.get(
    f"{MOBILE_SYNC_PREFIX}/operations/{{op_id}}",
    responses=sync_contract.responses("get", f"{MOBILE_SYNC_PREFIX}/operations/{{op_id}}"),
)
@_sync_route
def operation_status(
    request: Request,
    op_id: str = Path(..., min_length=8, max_length=64),
    contract_version: Literal["pensieve-mobile-sync/1"] = Query(..., min_length=1),
    epoch: str = Query(..., min_length=1),
    _: str = Depends(require_sync_session),
) -> dict:
    return service.read_operation_status(
        request.app.state.db, op_id=op_id, contract_version=contract_version, epoch=epoch,
    )


@router.get(
    f"{MOBILE_SYNC_PREFIX}/operations/{{op_id}}/processing",
    response_model=capture_processing.CaptureProcessingStatusResponse,
    responses=sync_contract.responses(
        "get", f"{MOBILE_SYNC_PREFIX}/operations/{{op_id}}/processing"
    ),
)
@_sync_route
def capture_processing_status(
    request: Request,
    op_id: str = Path(..., min_length=8, max_length=64),
    contract_version: Literal["pensieve-mobile-sync/1"] = Query(..., min_length=1),
    epoch: str = Query(..., min_length=1),
    request_hash: str = Query(
        ..., min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$"
    ),
    _: str = Depends(require_sync_session),
) -> dict:
    """只读处理状态：同 epoch 的真实 capture 证明 → run/revision 投影。

    独立子资源，不改旧操作状态响应；run/revision 只来自原回执，客户端不能指定。
    """
    return capture_processing.read_capture_processing(
        request.app.state.db, op_id=op_id, contract_version=contract_version,
        epoch=epoch, request_hash=request_hash,
    )


@router.post(
    f"{MOBILE_SYNC_PREFIX}/snapshots",
    status_code=201,
    responses=sync_contract.responses("post", f"{MOBILE_SYNC_PREFIX}/snapshots"),
    openapi_extra=sync_contract.request_body("post", f"{MOBILE_SYNC_PREFIX}/snapshots"),
)
@_sync_route
def create_snapshot(body: dict, request: Request,
                    _: str = Depends(require_sync_session)) -> dict:
    """固定 H 并登记快照：默认稀疏登记，事务内只选择/失效旧父并登记新父。"""
    database = request.app.state.db
    if not isinstance(body, dict):
        raise MobileSyncHTTPError(400, _error_payload("invalid_request", "请求体必须是对象"))
    repo = SyncRepository(database)
    try:
        repo.assert_contract_version(body.get("contract_version"))
        epoch = body.get("epoch")
        if not isinstance(epoch, str) or not epoch:
            raise SyncProtocolError("invalid_request", "缺少 epoch")
        reason = body.get("reason")
        if reason not in ("initial", "rebuild_after_epoch_change", "rebuild_after_cursor_expired"):
            raise SyncProtocolError("invalid_request", "未知的快照原因")
        return snapshots.create_snapshot(database, epoch=epoch, reason=reason)
    except SyncProtocolError as exc:
        _raise_sync_error(exc)


@router.get(
    f"{MOBILE_SYNC_PREFIX}/snapshots/{{snapshot_id}}",
    responses=sync_contract.responses(
        "get", f"{MOBILE_SYNC_PREFIX}/snapshots/{{snapshot_id}}"
    ),
)
@_sync_route
def read_snapshot_page(
    snapshot_id: str,
    request: Request,
    cursor: str | None = Query(default=None),
    _: str = Depends(require_sync_session),
) -> dict:
    database = request.app.state.db
    try:
        return snapshots.read_page(database, snapshot_id=snapshot_id, cursor=cursor)
    except SyncProtocolError as exc:
        _raise_sync_error(exc)


@router.post(
    f"{MOBILE_SYNC_PREFIX}/snapshots/{{snapshot_id}}/complete",
    responses=sync_contract.responses(
        "post", f"{MOBILE_SYNC_PREFIX}/snapshots/{{snapshot_id}}/complete"
    ),
)
@_sync_route
def complete_snapshot(snapshot_id: str, request: Request,
                      _: str = Depends(require_sync_session)) -> dict:
    database = request.app.state.db
    try:
        return snapshots.complete_snapshot(database, snapshot_id=snapshot_id)
    except SyncProtocolError as exc:
        _raise_sync_error(exc)


@router.get(
    f"{MOBILE_SYNC_PREFIX}/changes",
    responses=sync_contract.responses("get", f"{MOBILE_SYNC_PREFIX}/changes"),
)
@_sync_route
def changes(
    request: Request,
    cursor: str = Query(...),
    limit: int | None = Query(default=None, ge=1, le=200),
    _: str = Depends(require_sync_session),
) -> dict:
    database = request.app.state.db
    try:
        return service.read_changes(database, cursor=cursor, limit=limit)
    except SyncProtocolError as exc:
        _raise_sync_error(exc)


@router.get(
    f"{MOBILE_SYNC_PREFIX}/details/{{ref}}",
    responses=sync_contract.responses("get", f"{MOBILE_SYNC_PREFIX}/details/{{ref}}"),
)
@_sync_route
def detail_chunk(
    ref: str,
    request: Request,
    chunk: int | None = Query(default=None, ge=0),
    _: str = Depends(require_sync_session),
) -> dict:
    database = request.app.state.db
    try:
        return service.read_detail(database, ref=ref, chunk=chunk)
    except detail_store.DetailUnavailable as exc:
        if exc.kind == "too_large":
            raise MobileSyncHTTPError(
                422, _error_payload("entity_detail_too_large", exc.message)
            )
        if exc.kind == "bad_chunk":
            raise MobileSyncHTTPError(400, _error_payload("invalid_request", exc.message))
        state = service.detail_unavailable(
            database, entity_type=exc.entity_type, entity_id=exc.entity_id
        ) if exc.entity_type else None
        if exc.kind == "deleted" or state == "deleted":
            # 已删除实体的旧 ref：明确 410，不是“从未存在”的 404。
            raise MobileSyncHTTPError(410, _error_payload("entity_deleted", exc.message))
        if exc.kind == "invalidated" or state == "invalidated":
            # 已知来源失效（例如绑定 case 失效的 typed answer）旧 ref：410。
            raise MobileSyncHTTPError(410, _error_payload("source_invalidated", exc.message))
        raise MobileSyncHTTPError(404, _error_payload("invalid_request", exc.message))


async def _sync_exception_handler(_request: Request, exc: MobileSyncHTTPError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=exc.payload)


def _install_openapi_contract(app: FastAPI) -> None:
    """把冻结同步 schema 图并入生产 OpenAPI 组件表。

    路由的 requestBody/responses 已直接引用 ``#/components/schemas/...``；这里只
    补充组件定义，并拒绝与生产已有同名组件值不同的冲突，避免静默覆盖不相同的
    judgment DTO。两条外部 ref 已在加载时本地化。
    """
    original = app.openapi
    schemas, error_responses = sync_contract.components()

    def typed_openapi():
        if app.openapi_schema:
            return app.openapi_schema
        document = original()
        components = document.setdefault("components", {})
        target_schemas = components.setdefault("schemas", {})
        for name, value in schemas.items():
            existing = target_schemas.get(name)
            if existing is not None and existing != value:
                raise RuntimeError(f"同步契约组件与生产组件冲突：{name}")
            target_schemas[name] = value
        target_responses = components.setdefault("responses", {})
        for name, value in error_responses.items():
            existing = target_responses.get(name)
            if existing is not None and existing != value:
                raise RuntimeError(f"同步错误响应组件与生产组件冲突：{name}")
            target_responses[name] = value
        status_route = document["paths"][f"{MOBILE_SYNC_PREFIX}/operations/{{op_id}}"]["get"]
        status_route["responses"].pop("422", None)
        # 新增的处理状态读路由同样是 mobile-sync 的 400 校验外壳，不声明 422。
        processing_route = document["paths"][
            f"{MOBILE_SYNC_PREFIX}/operations/{{op_id}}/processing"
        ]["get"]
        processing_route["responses"].pop("422", None)
        app.openapi_schema = document
        return document

    app.openapi = typed_openapi


def _install_error_shape(app: FastAPI, _container) -> None:
    """装配应用级错误外壳，只在 mobile-sync 命名空间内生效。

    返回顶层 ``MobileSyncError`` 而不是 ``{"detail": ...}``；其它旧业务路由的
    错误契约完全不变（包括默认的请求校验 422 响应）。
    """
    _install_openapi_contract(app)
    app.add_exception_handler(MobileSyncHTTPError, _sync_exception_handler)

    async def validation_handler(request: Request, exc):
        if request.url.path.startswith(MOBILE_SYNC_PREFIX):
            return JSONResponse(
                status_code=400,
                content=_error_payload("invalid_request", "请求参数不合法"),
            )
        return await request_validation_exception_handler(request, exc)

    app.add_exception_handler(RequestValidationError, validation_handler)


module = PensieveModule(
    name="mobile_sync",
    routers=[router],
    app_callbacks=[_install_error_shape],
)
