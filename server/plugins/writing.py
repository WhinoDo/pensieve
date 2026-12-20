"""写作域插件：模板、草稿、不可变提交、提取任务。

对应计划 §4–§6、§13：/api/templates/diary、/api/diaries/{id}/draft、
/api/diaries/{id}/submit、/api/jobs/*。旧 /api/diaries* 兼容路由仍在 diary 插件。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import date as date_type
from typing import Any, Literal, AsyncIterator

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..auth import COOKIE_NAME
from ..capture import CaptureError, processing_response, save_capture
from ..memory.adapter import SQLiteMemoryAdapter, memory_sync_handler
from ..events import (
    EventBus,
    ResyncRequiredEvent,
    bind_sync_notifications,
)
from ..extract_personal import EXTRACT_RECIPE, extract_personal_handler
from ..jobs import JobWorker
from ..judgments.api_schema import CaptureRequest, CaptureResponse, ProcessingResponse, InsightsResponse
from ..judgments.schema import JudgmentCase
from ..judgments.repository import JudgmentRepository
from ..judgments.compiler import RECIPE
from ..pensieve import PensieveModule
from ..personal import SCHEMA_VERSION
from ..schema import SchemaError
from ..sync.schema import CONTRACT_VERSION, DEFAULT_OWNER
from ..spans import (
    SpanRangeError,
    validate_wire_spans,
    wire_to_codepoints,
)
from ..template import (
    TEMPLATE_VERSION,
    default_template,
    is_submittable,
    parse_result_to_dict,
    parse_template,
    repair_structure,
)

router = APIRouter()

logger = logging.getLogger(__name__)

CONTENT_MAX = 50000

# 旧 capture 路由的错误形状不变：领域 code → 原 HTTP 状态。
_CAPTURE_STATUS_BY_CODE = {
    'entity_deleted': 404,
    'source_invalidated': 410,
    'version_conflict': 409,
    'operation_key_reused': 409,
    'invalid_request': 422,
}


def _attach_worker(app: Any, _container: Any) -> None:
    """在 app 组装期创建 JobWorker 并绑定 extract 处理器。"""
    database = getattr(app.state, "db", None)
    if database is None:
        return
    # 每个应用持有**自己的**总线实例：worker 与 SSE 必须是同一个实例，否则
    # /api/events 收不到 worker 发布的任务事件；但不能挂到全局默认实例——
    # 那会让别的库（测试库、备份库、隔离副本）的变化串进本应用的 SSE。
    bus = EventBus()
    app.state.event_bus = bus
    worker = JobWorker(database, event_bus=bus)
    worker.register("extract", extract_personal_handler(database))
    # 旧 `/extract` 的键控任务：崩溃后过期租约可由已注册 worker 恢复；handler
    # 与路由共用同一执行函数与发布事务，不另造任务系统。
    from .diary import diary_extract_handler
    worker.register("diary_extract", diary_extract_handler(database), finalizes=True)
    from ..judgments.processing import register_processing
    register_processing(worker, database)
    app.state.memory_adapter = SQLiteMemoryAdapter(database)
    worker.register("memory_sync", memory_sync_handler(database, app.state.memory_adapter))
    app.state.job_worker = worker

    original_startup = app.router.lifespan_context

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lifespan(a: Any):
        # 绑定的是这个 Database 实例的提交后事实，随服务生命周期绑定/解绑：
        # 应用关闭或异常退出后，这个库的后续变化不再往已关闭的总线推提示。
        unbind_sync = bind_sync_notifications(database, bus)
        try:
            async with original_startup(a):
                if os.environ.get('PENSIEVE_MAINTENANCE') != '1':
                    worker.start()
                try:
                    yield
                finally:
                    worker.stop()
        finally:
            unbind_sync()

    app.router.lifespan_context = lifespan


def require_session(
    request: Request,
    pensieve_session: str | None = Cookie(default=None, alias=COOKIE_NAME),
) -> str:
    database = request.app.state.db
    if not pensieve_session or not database.get_session(pensieve_session):
        raise HTTPException(status_code=401, detail="未登录")
    return pensieve_session


class AcceptedSpan(BaseModel):
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    text: str = Field(max_length=1000)
    suggestion_id: str = Field(max_length=64)


class DraftBody(BaseModel):
    body: str = Field(max_length=CONTENT_MAX)
    # 旧接口曾允许 null 强制覆盖（T01 §2.1）；现在必须携带版本，
    # 0 表示服务端尚无草稿（与原生同步契约一致）。
    expected_version: int | None = Field(default=None, ge=0)
    device_id: str | None = Field(default=None, max_length=64)
    # 可选：旧客户端不传时按 None 语义保留/清空已有来源。
    accepted_spans: list[AcceptedSpan] | None = Field(default=None, max_length=100)


class CreateDiaryBody(BaseModel):
    diary_date: str | None = Field(default=None, min_length=10, max_length=10)


class SubmitBody(BaseModel):
    body: str | None = Field(default=None, max_length=CONTENT_MAX)
    expected_version: int | None = Field(default=None, ge=0)
    capture_mode: Literal["template", "freeform"] = "template"
    accepted_spans: list[AcceptedSpan] = Field(default_factory=list, max_length=100)


class DiaryStateBody(BaseModel):
    mood: str | None = Field(default=None, max_length=40)
    energy: str | None = Field(default=None, max_length=40)
    archived: bool | None = Field(default=None)


@router.get("/api/templates/diary")
def get_template(_: str = Depends(require_session)) -> dict[str, Any]:
    return {
        "template_version": TEMPLATE_VERSION,
        "schema_version": SCHEMA_VERSION,
        "blocks": ["开头", "状态", "内容"],
        "fields": {
            "开头": ["日期", "一句话"],
            "状态": ["精力", "心情"],
            "内容": [],
        },
        "sample": default_template(),
    }


@router.post("/api/templates/parse")
def parse_template_endpoint(body: dict[str, Any], _: str = Depends(require_session)) -> dict[str, Any]:
    text = body.get("text", "")
    if not isinstance(text, str):
        raise HTTPException(status_code=400, detail="text 需是字符串")
    parsed = parse_template(text)
    ok, problems = is_submittable(text)
    result = parse_result_to_dict(parsed)
    result["submittable"] = ok
    result["problems"] = problems
    return result


@router.post("/api/templates/repair")
def repair_template_endpoint(body: dict[str, Any], _: str = Depends(require_session)) -> dict[str, Any]:
    text = body.get("text", "")
    if not isinstance(text, str):
        raise HTTPException(status_code=400, detail="text 需是字符串")
    repaired = repair_structure(text)
    return {"repaired": repaired, "changed": repaired != text}


@router.get("/api/diaries/today")
def get_today_diary(request: Request, diary_date: str | None = None, _: str = Depends(require_session)) -> dict[str, Any]:
    """今天（本地日期）的日记身份 + 草稿；没有则 null。"""
    try:
        today = date_type.fromisoformat(diary_date).isoformat() if diary_date else date_type.today().isoformat()
    except ValueError as exc:
        raise HTTPException(400, "日期无效") from exc
    database = request.app.state.db
    diary = database.get_diary_by_date(today)
    if not diary:
        return {"diary_date": today, "diary": None, "draft": None, "state": {"mood": None, "energy": None, "archived_at": None}, "template": default_template(today)}
    draft = database.get_draft(diary["id"])
    if draft is None and diary.get("content"):
        # 补建必须走原子边界：另一请求已用 expected_version=0 确认的新草稿
        # 不能被这次无版本写入覆盖（T13 S1）。已有草稿时上面直接返回，
        # 不产生多余写/版本。
        draft = database.ensure_draft_from_diary(diary["id"], diary["content"])
    state = database.get_diary_state(diary["id"])
    return {
        "diary_date": today,
        "diary": diary,
        "draft": draft,
        "state": state,
        "template": default_template(today),
    }


@router.post("/api/diaries/ensure", status_code=201)
def ensure_diary(
    body: CreateDiaryBody, request: Request, _: str = Depends(require_session)
) -> dict[str, Any]:
    """幂等创建（或返回）指定日期的日记身份。"""
    diary_date = body.diary_date or date_type.today().isoformat()
    try:
        date_type.fromisoformat(diary_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"日期非法：{diary_date}") from exc
    database = request.app.state.db
    with database.transaction():
        existing = database.get_diary_by_date(diary_date)
        if existing:
            draft = database.get_draft(existing["id"])
            return {**existing, "draft": draft, "created": False}
        # The template is a client-side preview until explicitly accepted.
        initial = ""
        diary = database.insert_diary(diary_date, initial)
        draft = database.get_draft(diary["id"])
        return {**diary, "draft": draft, "created": True}


@router.put("/api/diaries/{diary_id}/draft")
def save_draft(
    diary_id: str,
    body: DraftBody,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    database = request.app.state.db
    if not database.get_diary(diary_id):
        raise HTTPException(status_code=404, detail="日记不存在")
    if body.expected_version is None:
        draft = database.get_draft(diary_id)
        raise HTTPException(
            status_code=400,
            detail={
                "code": "version_required",
                "message": "保存草稿需要 expected_version，请升级客户端或先 GET /api/diaries/today",
                "current_version": draft["draft_version"] if draft else 0,
            },
        )
    try:
        return database.save_draft(
            diary_id,
            body.body,
            expected_version=body.expected_version,
            device_id=body.device_id,
            accepted_spans=(
                None
                if body.accepted_spans is None
                else [span.model_dump() for span in body.accepted_spans]
            ),
        )
    except SpanRangeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SchemaError as exc:
        message = str(exc)
        if "版本冲突" in message:
            current = database.get_draft(diary_id)
            raise HTTPException(
                status_code=409,
                detail={"message": message, "server_draft": current},
            ) from exc
        raise HTTPException(status_code=400, detail=message) from exc


@router.put("/api/diaries/{diary_id}/state")
def update_diary_state(
    diary_id: str,
    body: DiaryStateBody,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """保存日记的轻量心情/精力与归档元信息（独立于正文，不触发正文版本冲突）。"""
    database = request.app.state.db
    if not database.get_diary(diary_id):
        raise HTTPException(status_code=404, detail="日记不存在")
    fields_set = body.model_fields_set
    return database.save_diary_state(
        diary_id,
        mood=body.mood,
        energy=body.energy,
        archived=body.archived,
        update_mood="mood" in fields_set,
        update_energy="energy" in fields_set,
        update_archived="archived" in fields_set,
    )


@router.get("/api/diaries/{diary_id}/revisions")
def list_revisions(diary_id: str, request: Request, _: str = Depends(require_session)) -> dict[str, Any]:
    database = request.app.state.db
    if not database.get_diary(diary_id):
        raise HTTPException(status_code=404, detail="日记不存在")
    return {"revisions": database.list_revisions(diary_id)}


@router.get("/api/diaries/{diary_id}/revisions/{revision_id}")
def get_revision_detail(
    diary_id: str,
    revision_id: str,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    database = request.app.state.db
    if not database.get_diary(diary_id):
        raise HTTPException(status_code=404, detail="日记不存在")
    rev = database.get_revision(revision_id)
    if not rev or rev.get("diary_id") != diary_id:
        raise HTTPException(status_code=404, detail="修订版本不存在")
    return {"revision": rev}


@router.post("/api/diaries/{diary_id}/submit")
def submit_diary(
    diary_id: str,
    body: SubmitBody,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """完成记录：冻结 revision + 创建/复用提取任务（202 语义，立即返回 job_id）。"""
    database = request.app.state.db
    with database.transaction():
        diary = database.get_diary(diary_id)
        if not diary:
            raise HTTPException(status_code=404, detail="日记不存在")

        if body.expected_version is None:
            current_draft = database.get_draft(diary_id)
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "version_required",
                    "message": "提交需要 expected_version（当前草稿版本），或改用 /capture",
                    "current_version": current_draft["draft_version"] if current_draft else 0,
                },
            )
        text = body.body
        if text is None:
            draft = database.get_draft(diary_id)
            # SQLite 行总带 content/body 键，NULL 列会取到 None：统一收敛为空串
            text = (draft["body"] if draft else diary.get("content")) or ""
        draft = database.get_draft(diary_id)
        current = draft["draft_version"] if draft else 0
        if current != body.expected_version:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "另一台设备更新了这篇日记",
                    "server_draft": draft,
                },
            )

        is_freeform = body.capture_mode == "freeform"
        if is_freeform:
            if not text.strip():
                raise HTTPException(
                    status_code=422,
                    detail={"message": "正文不能为空", "problems": ["请先写下一点想法或记录"]},
                )
        else:
            ok, problems = is_submittable(text)
            if not ok:
                raise HTTPException(
                    status_code=422,
                    detail={"message": "文档结构未就绪", "problems": problems},
                )

        try:
            wire_spans = validate_wire_spans(
                text, [span.model_dump() for span in body.accepted_spans]
            )
        except SpanRangeError as exc:
            raise HTTPException(422, str(exc)) from exc
        accepted = wire_to_codepoints(text, wire_spans)
        parsed = parse_template(text)
        template_ver = TEMPLATE_VERSION if (not is_freeform or parsed.has_required_blocks) else "freeform/1"
        template_dt = (parsed.date or diary.get("diary_date")) if (not is_freeform or parsed.has_required_blocks) else diary.get("diary_date")
        try:
            revision = database.create_revision(diary_id, text, template_version=template_ver,
                                                template_date=template_dt, accepted_spans=accepted)
        except SchemaError as exc:
            raise HTTPException(422, str(exc)) from exc
        draft = database.save_draft(
            diary_id, text, device_id=None, accepted_spans=wire_spans
        )
        database.update_diary(diary_id, text)

        # 幂等任务：同 revision + 同配方
        recipe = f"{EXTRACT_RECIPE}:{template_ver}"
        job = database.create_job(
            kind="extract",
            idempotency_key=f"{revision['id']}:{recipe}",
            input_ref=revision["id"],
        )
        return {
            "ok": True,
            "revision_id": revision["id"],
            "revision_no": revision["revision_no"],
            "body_hash": revision["body_hash"],
            "draft": draft,
            "job_id": job["id"],
            "job_status": job["status"],
        }


@router.get("/api/jobs/{job_id}")
def get_job(job_id: str, request: Request, _: str = Depends(require_session)) -> dict[str, Any]:
    job = request.app.state.db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在")
    return job


@router.post("/api/jobs/{job_id}/retry")
def retry_job(job_id: str, request: Request, _: str = Depends(require_session)) -> dict[str, Any]:
    database = request.app.state.db
    with database.transaction():
        database.acquire_write_gate()
        job = database.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="任务不存在")
        if job["status"] not in {"failed", "stale"}:
            raise HTTPException(status_code=409, detail=f"当前状态 {job['status']} 不可重试")
        if (job["kind"] == "extract" or job["run_id"]) and not database.source_is_current(job["input_ref"]):
            raise HTTPException(409, "原文已经更新，请整理最新版本")
        if job["kind"] == "diary_extract":
            from .diary import ensure_diary_extract_retryable

            ensure_diary_extract_retryable(database, job)
        database._conn.execute("UPDATE jobs SET attempts=0 WHERE id=?", (job_id,))
        retried = database.requeue_job(job_id, error_code=None, error_detail=None)
        if not retried:
            raise HTTPException(409, "处理已结束或来源不可用，无法重试")
        return retried


@router.get("/api/jobs")
def list_jobs(
    kind: str | None = None,
    request: Request = None,  # type: ignore[assignment]
    _: str = Depends(require_session),
) -> dict[str, Any]:
    return {"jobs": request.app.state.db.list_jobs(kind=kind)}


# —— SSE 任务事件流 ————————————————————————————————————

_HEARTBEAT_SECONDS = 15


def _read_committed_watermark(database: Any) -> tuple[str, int] | None:
    """只读绑定实例的 metadata 单行，取真实已提交的 epoch/水位。

    缺行、不兼容或读取失败都返回 None：调用方结束流，不输出伪水位，也不
    在这里初始化 metadata、触发冷 bootstrap 或调用 ``ensure_read_model``。

    兼容性按同步底座的实际合同核验（与 ``SyncRepository._assert_supported``
    同一口径）：协议版本必须是本程序支持的 ``pensieve-mobile-sync/1``，
    ``server_id``/``owner_id``/``epoch`` 必须齐备，owner 必须是本应用服务的
    单用户空间。任一项不满足就不能声称“这是本空间的真实水位”——结束流让
    客户端按既有重连/查询路径恢复，比输出一个错空间的水位更安全。

    读共享连接必须持业务锁：否则可能读到另一个线程尚未提交的事务状态，
    给出假水位。调用方在线程池里调用本函数，避免 SSE 的事件循环被别的事务
    阻塞。

    字段类型按 SQLite 的真实返回类型核，不做 ``str()``/``int()`` 强转：损坏
    或异构的恢复库里可能存着小数、字符串或空值，强转会把它们伪装成合法
    水位（``int(3.7)`` 截断成 3），让客户端拿着一个假水位去对账。
    """
    try:
        with database._lock:
            row = database._conn.execute(
                "SELECT contract_version, server_id, owner_id, epoch, published_seq"
                " FROM sync_metadata WHERE id=1"
            ).fetchone()
    except Exception as exc:  # noqa: BLE001 - 读不到真实水位就结束流
        logger.warning("读取提交水位失败：%s", type(exc).__name__)
        return None
    if row is None:
        return None
    contract_version = row["contract_version"]
    if not isinstance(contract_version, str) or contract_version != CONTRACT_VERSION:
        logger.warning("同步契约版本不兼容，结束事件流")
        return None
    server_id = row["server_id"]
    owner_id = row["owner_id"]
    if not isinstance(server_id, str) or not server_id:
        logger.warning("同步元信息身份不完整，结束事件流")
        return None
    if not isinstance(owner_id, str) or not owner_id:
        logger.warning("同步元信息身份不完整，结束事件流")
        return None
    if owner_id != DEFAULT_OWNER:
        logger.warning("同步元信息不属于本应用空间，结束事件流")
        return None
    epoch = row["epoch"]
    if not isinstance(epoch, str) or not epoch:
        return None
    # 水位必须按 SQLite 的真实返回类型核：``int()`` 强转会把非严格 INTEGER
    # 列里的小数截断成整数、把字符串与 None 一起伪装成合法水位，于是损坏或
    # 异构的恢复库会输出一个看起来正常、其实是伪造的水位。合法 0 与正常
    # 整数照常接受。
    head_seq = row["published_seq"]
    if isinstance(head_seq, bool) or not isinstance(head_seq, int):
        logger.warning("同步水位类型非法，结束事件流")
        return None
    if head_seq < 0:
        logger.warning("同步水位为负，结束事件流")
        return None
    return (epoch, head_seq)


def _resync_frame(reason: str, watermark: tuple[str, int]) -> str:
    """命名恢复帧：带真实 epoch/水位，不带 ``id``（不伪造未进入历史的游标）。"""
    return ResyncRequiredEvent(reason=reason).to_sse(
        epoch=watermark[0], head_seq=watermark[1]
    )


@router.get("/api/events")
async def job_events(
    request: Request,
    last_event_id: str | None = None,
    _: str = Depends(require_session),
) -> StreamingResponse:
    """SSE：当前用户任务事件流。

    断线重连可带 Last-Event-ID；服务端补发缓冲内遗漏事件。
    刷新页面也可用 /api/jobs/{id} 快照对账。

    除旧的 ``event: job`` 外还有两类命名帧：``sync_changed``（一次已提交的
    同步变化，客户端据此重新读取权威状态）与 ``resync_required``（历史缺口
    或队列溢出，客户端按既有快照、游标协议重新对账）。两者都只含水位，
    不含正文。

    事件按事件 ID 顺序送达，客户端据此按最后收到的 ID 重连不会漏掉更早的
    提示。命名恢复帧需要真实已提交水位：绑定实例的 metadata 缺失、不兼容
    或读不到时结束本流，不输出伪水位，也不初始化 metadata。
    """
    bus: EventBus = request.app.state.event_bus
    database = request.app.state.db

    async def event_stream() -> AsyncIterator[str]:
        since = request.headers.get("last-event-id") or last_event_id
        # 原子订阅：同一把锁内先取补发历史、再注册订阅者，二者不重叠，
        # 因此下面不需要按 event_id 再去重（曾用 _event_seq 去重，但它对
        # 无法解析的 id 返回 0，会把后续事件永久丢弃）。
        sub_id, queue, backlog, recognized = bus.subscribe_with_backlog(since)
        try:
            if since and not recognized:
                # 客户端带来的 id 已被环形缓冲淘汰或进程重启过：无法重放增量，
                # 显式告知，让前端用 /api/jobs/{id} 快照对账，而不是静默丢事件。
                yield ": resync-required\n\n"
                watermark = await asyncio.to_thread(_read_committed_watermark, database)
                if watermark is None:
                    # 没有真实水位就不输出这一帧：结束流，让客户端按既有
                    # 重连/查询路径恢复。
                    return
                yield _resync_frame("history_gap", watermark)
            for event in backlog:
                yield event.to_sse()
            yield f": connected\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=_HEARTBEAT_SECONDS)
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
                    continue
                if isinstance(event, ResyncRequiredEvent):
                    # 慢消费者或跨线程突发合并出的恢复标记：现读一次真实水位
                    # 再输出命名帧；读不到就结束流，不输出伪水位。
                    yield ": resync-required\n\n"
                    watermark = await asyncio.to_thread(_read_committed_watermark, database)
                    if watermark is None:
                        break
                    yield _resync_frame(event.reason, watermark)
                    continue
                yield event.to_sse()
        finally:
            bus.unsubscribe(sub_id)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # nginx 禁用缓冲
        },
    )


module = PensieveModule(
    name="writing",
    routers=[router],
    app_callbacks=[_attach_worker],
)


# Single-user sessions currently belong to pensieve; never accept an owner from the body.
def native_diary(database, diary_id):
    with database._lock:
        row = database._conn.execute("SELECT * FROM diaries WHERE id=? AND owner_id='pensieve'", (diary_id,)).fetchone()
    if not row:
        raise HTTPException(404, "日记不存在")
    if row['withdrawn']:
        raise HTTPException(410, "原文已撤回")
    return dict(row)


@router.post('/api/diaries/{diary_id}/capture', response_model=CaptureResponse)
def capture_diary(diary_id: str, body: CaptureRequest, request: Request,
                  _: str = Depends(require_session)):
    database = request.app.state.db
    try:
        return save_capture(database, diary_id, body)
    except CaptureError as exc:
        raise HTTPException(status_code=_CAPTURE_STATUS_BY_CODE[exc.code], detail=exc.detail) from exc


@router.get('/api/diaries/{diary_id}/insights', response_model=InsightsResponse)
def diary_insights(diary_id: str, revision_id: str, request: Request,
                   _: str = Depends(require_session)):
    database = request.app.state.db
    with database.transaction():
        native_diary(database, diary_id)
        revision = database.get_revision(revision_id)
        if not revision or revision['diary_id'] != diary_id:
            raise HTTPException(404, '修订不存在')
        row = database._conn.execute(
            "SELECT * FROM processing_runs WHERE revision_id=? AND owner_id='pensieve' AND recipe_version=? ORDER BY created_at DESC LIMIT 1",
            (revision_id, RECIPE)).fetchone()
        if not row:
            raise HTTPException(404, '此修订尚未开始原生处理')
        run = dict(row)
        cases, unknowns = [], []
        if run['status'] == 'preview_ready':
            output = database.find_job('judgment_stage', f"{run['id']}:validate")
            result = json.loads(output['result_json'])
            unknowns = result['unknowns']
            for case in result['cases']:
                stored = JudgmentRepository(database).get_case(case['case_id'], owner_id='pensieve')
                if stored and stored['source_state'] == 'current':
                    cases.append(stored['case'])
        return InsightsResponse(revision_id=revision_id, source_version=revision['revision_no'],
            processing=processing_response(run), summary=None,
            events=[dict(episode_id=c['episode_id'], summary=''.join(e['quote'] for e in c['field_evidence']['episode']),
                         evidence=c['field_evidence']['episode']) for c in cases],
            case_refs=[dict(case_id=c['case_id'], case_version=c['case_version']) for c in cases],
            question=None, question_case=None, unknowns=unknowns)


@router.get('/api/judgment-cases/{case_id}', response_model=JudgmentCase)
def read_judgment_case(case_id: str, request: Request, _: str = Depends(require_session)):
    database = request.app.state.db
    with database.transaction():
        stored = JudgmentRepository(database).get_case(case_id, owner_id='pensieve')
        if not stored:
            raise HTTPException(404, '案例不存在')
        if stored['source_state'] != 'current':
            raise HTTPException(409, '案例来源已改变，请重新整理')
        return JudgmentCase.model_validate(stored['case'])


@router.post('/api/processing/{run_id}/retry', response_model=ProcessingResponse)
def retry_processing(run_id: str, request: Request, _: str = Depends(require_session)):
    database = request.app.state.db
    with database.transaction():
        run = JudgmentRepository(database).get_run(run_id, owner_id='pensieve')
        if not run:
            raise HTTPException(404, '处理不存在')
        if run['status'] != 'terminal_failed' or not database.source_is_current(run['revision_id']):
            raise HTTPException(409, '当前处理不能重试，请检查原文状态')
        job = database._conn.execute("SELECT * FROM jobs WHERE run_id=? AND status='failed' ORDER BY created_at DESC LIMIT 1", (run_id,)).fetchone()
        if not job:
            raise HTTPException(409, '没有可重试的阶段')
        if job['step'] == 'extract' and database._conn.execute('SELECT count(*) FROM model_calls WHERE run_id=?', (run_id,)).fetchone()[0] >= 3:
            raise HTTPException(409, '本次记录已达到整理次数上限，请修改记录后再试')
        database._conn.execute('UPDATE jobs SET attempts=0 WHERE id=?', (job['id'],))
        if not database.requeue_job(job['id']):
            raise HTTPException(409, '来源已改变')
        return processing_response(JudgmentRepository(database).get_run(run_id, owner_id='pensieve'))
