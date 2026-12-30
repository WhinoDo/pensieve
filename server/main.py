"""Pensieve API."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from collections.abc import Iterable
from typing import Any

from fastapi import Cookie, Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from .auth import (
    COOKIE_NAME,
    AuthConfig,
    LoginRateLimit,
    peer_is_trusted_proxy,
    clear_session_cookie,
    client_key,
    require_session,
    set_session_cookie,
    verify_password,
)
from .pensieve import PensieveModule, ServiceContainer, attach_modules
from .plugins import DEFAULT_PLUGINS
from .agentjev import to_agentjev_cases
from .db import Database
from .questions import coverage_report, describe_row, generate_cases
from .schema import SchemaError, parse_import

logger = logging.getLogger(__name__)

# 移动同步命名空间（冻结契约前缀）。main 不导入插件内部，只用它是为了在维护
# 模式下也返回同一种顶层错误外壳（见 create_app 的 maintenance 中间件）。
MOBILE_SYNC_PATH_PREFIX = "/api/mobile-sync"

from .paths import DATA_DIR, DB_PATH, FRONTEND_DIST, ROOT, SEED_DIR


class LoginBody(BaseModel):
    password: str


class GenerateBody(BaseModel):
    count: int = Field(default=5, ge=1, le=30)
    workflows: list[str] | None = None
    gaps: list[dict[str, str]] | None = None
    method: str = Field(default="auto")
    prompt: str = Field(default="", max_length=2000)


class SkipBody(BaseModel):
    skipped: bool = True
    # 旧标注入口的 CAS 令牌：行级 updated_at（GET /api/records 返回 version）。
    expected_version: str | None = None


def _require_record_version(record: dict[str, Any], expected: Any) -> None:
    """旧标注写入口的围栏：缺版本或版本过期都不落库。

    records 不是移动同步实体，没有独立版本列；行级 ``updated_at`` 是它
    已有的乐观并发令牌，由 GET /api/records 以 ``version`` 返回。"""
    current = record.get("version")
    if not isinstance(expected, str) or not expected:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "version_required",
                "message": "旧标注接口需要 expected_version（GET /api/records 的 version），请升级客户端",
                "current_version": current,
            },
        )
    if expected != current:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "version_conflict",
                "message": "记录已被其它设备更新，请刷新后再试",
                "current_version": current,
            },
        )


_SSE_GZIP_BYPASS_PATHS: frozenset[str] = frozenset({
    "/api/events",
    "/api/thinking/stream",
    "/api/thinking/diverge",
    "/api/thinking/tour",
    "/api/thinking/card-chat",
})


class _SSESafeGZipMiddleware:
    """对所有 SSE 流式路由与 .woff2 字体做请求级物理旁路，兼容任意版本 Starlette 零缓冲。"""

    def __init__(self, app: Any, *, minimum_size: int = 1024, compresslevel: int = 6) -> None:
        self.app = app
        self._gzip = GZipMiddleware(app, minimum_size=minimum_size, compresslevel=compresslevel)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if path in _SSE_GZIP_BYPASS_PATHS or path.endswith(".woff2"):
            await self.app(scope, receive, send)
            return
        for raw_k, raw_v in scope.get("headers") or ():
            if raw_k == b"accept" and b"text/event-stream" in raw_v.lower():
                await self.app(scope, receive, send)
                return
        await self._gzip(scope, receive, send)


def create_app(
    db_path: Path | None = None,
    auth_password: str | None = None,
    plugins: Iterable[PensieveModule] = DEFAULT_PLUGINS,
    frontend_dist: Path | None = None,
) -> FastAPI:
    database = Database(db_path or DB_PATH)
    auth = AuthConfig(password=auth_password)
    limiter = LoginRateLimit()
    app = FastAPI(title="Pensieve", version="0.2.14")
    # 显式旁路全部 SSE 流式端点与 .woff2 字体，确保新旧 Starlette 环境下实时首帧零缓冲，静态资源与 JSON 传输缩减约 70%。
    app.add_middleware(_SSESafeGZipMiddleware, minimum_size=1024, compresslevel=6)
    if os.environ.get('PENSIEVE_MAINTENANCE') == '1':
        @app.middleware('http')
        async def maintenance(request: Request, call_next):
            if request.url.path != '/api/health':
                # 同步命名空间有冻结的顶层错误外壳（MobileSyncError）与重试语义：
                # 维护中的 503 也必须走同一形状并保留 Retry-After，其它旧路由
                # 原有 {"detail": ...} 契约不变。
                if request.url.path.startswith(MOBILE_SYNC_PATH_PREFIX):
                    return JSONResponse(
                        {
                            'code': 'provider_unavailable',
                            'message': '正在升级，请稍后重试；本地草稿会保留。',
                            'retryable': True,
                        },
                        status_code=503,
                        headers={'Retry-After': '30'},
                    )
                return JSONResponse({'detail': '正在升级，请稍后重试；本地草稿会保留。'}, status_code=503, headers={'Retry-After': '30'})
            return await call_next(request)
    app.state.db = database
    app.state.auth = auth
    # 启动恢复路径：上一次进程可能在“已提交写但还没回收”时退出，或旧副本
    # 在停机期间过期。这里跑一次有界维护，不阻塞 HTTP 启动后的读请求，也不
    # 改变已提交业务数据；未 bootstrap 的旧库会自动跳过。
    from .sync import retention as _retention

    _retention.startup_recovery(database)

    @app.middleware("http")
    async def allow_health_cors(request: Request, call_next: Any) -> Any:
        # 客户端壳（手机选择器页）会跨源探测 /api/health；该接口无鉴权无副作用。
        response = await call_next(request)
        if request.url.path.endswith("/api/health"):
            response.headers["Access-Control-Allow-Origin"] = "*"
        return response

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "auth_ready": auth.ready}

    @app.post("/api/login")
    def login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
        if not auth.ready:
            raise HTTPException(status_code=503, detail="服务端未配置登录密码")
        key = client_key(request)
        limiter.check(key)
        if not verify_password(auth.password, body.password):
            raise HTTPException(status_code=401, detail="密码错误")
        # 成功登录清空该来源的尝试桶：正常用户多次登录不应被限流锁死
        limiter.success(key)
        session = database.create_session()
        # X-Forwarded-Proto 同样由客户端可控：只在直连 peer 是可信代理时采信；
        # 否则忽略该头，是否加 Secure 仅由 PENSIEVE_COOKIE_SECURE 决定——
        # 伪造者最多影响自己会话拿到的 cookie 属性，影响不到别人。
        forwarded_proto = (
            request.headers.get("x-forwarded-proto", "").lower() if peer_is_trusted_proxy(request) else ""
        )
        secure = forwarded_proto == "https" or bool(os.environ.get("PENSIEVE_COOKIE_SECURE"))
        set_session_cookie(response, session["token"], session["expires_at"], secure=secure)
        return {"ok": True, "expires_at": session["expires_at"]}

    @app.post("/api/logout")
    def logout(
        response: Response,
        pensieve_session: str | None = Cookie(default=None, alias=COOKIE_NAME),
    ) -> dict[str, Any]:
        if pensieve_session:
            database.delete_session(pensieve_session)
        clear_session_cookie(response)
        return {"ok": True}

    @app.get("/api/me")
    def me(_: str = Depends(require_session)) -> dict[str, Any]:
        return {"ok": True, "user": "pensieve"}

    @app.get("/api/stats")
    def stats(_: str = Depends(require_session)) -> dict[str, Any]:
        return database.stats()

    @app.get("/api/records")
    def list_records(filter: str = "all", _: str = Depends(require_session)) -> dict[str, Any]:
        if filter not in {"all", "pending", "done", "skipped"}:
            raise HTTPException(status_code=400, detail="未知过滤条件")
        return {"records": database.list_records(filter)}

    @app.get("/api/records/{record_id}")
    def get_record(record_id: str, _: str = Depends(require_session)) -> dict[str, Any]:
        record = database.get_record(record_id)
        if not record:
            raise HTTPException(status_code=404, detail="记录不存在")
        return record

    @app.post("/api/records")
    def create_record(payload: dict[str, Any], _: str = Depends(require_session)) -> dict[str, Any]:
        row = payload.get("row") if isinstance(payload.get("row"), dict) else payload
        try:
            return database.insert_if_absent(row, skipped=bool(payload.get("skipped")))
        except SchemaError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/records/{record_id}")
    def update_record(
        record_id: str, payload: dict[str, Any], _: str = Depends(require_session)
    ) -> dict[str, Any]:
        row = payload.get("row") if isinstance(payload.get("row"), dict) else payload
        row = dict(row)
        row["id"] = record_id
        # 与其他记录接口一致：不存在的 id 返回 404，而不是伪装成 400。
        # 版本比对与写入必须在同一事务内（T13 回修 F2）：分两次加锁时
        # 并发确认可以夹在检查与写入之间。
        with database.transaction():
            current = database.get_record(record_id)
            if not current:
                raise HTTPException(status_code=404, detail="记录不存在")
            _require_record_version(current, payload.get("expected_version"))
            try:
                return database.upsert_record(row, skipped=payload.get("skipped"))
            except SchemaError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/records/{record_id}/skip")
    def skip_record(
        record_id: str,
        body: SkipBody | None = None,
        _: str = Depends(require_session),
    ) -> dict[str, Any]:
        skipped = True if body is None else body.skipped
        with database.transaction():
            current = database.get_record(record_id)
            if not current:
                raise HTTPException(status_code=404, detail="记录不存在")
            _require_record_version(current, None if body is None else body.expected_version)
            record = database.set_skipped(record_id, skipped)
            if not record:
                raise HTTPException(status_code=404, detail="记录不存在")
            return record

    @app.post("/api/records/{record_id}/unskip")
    def unskip_record(
        record_id: str,
        expected_version: str | None = None,
        _: str = Depends(require_session),
    ) -> dict[str, Any]:
        with database.transaction():
            current = database.get_record(record_id)
            if not current:
                raise HTTPException(status_code=404, detail="记录不存在")
            _require_record_version(current, expected_version)
            record = database.set_skipped(record_id, False)
            if not record:
                raise HTTPException(status_code=404, detail="记录不存在")
            return record

    @app.delete("/api/records/{record_id}")
    def delete_record(
        record_id: str,
        expected_version: str | None = None,
        _: str = Depends(require_session),
    ) -> dict[str, Any]:
        with database.transaction():
            current = database.get_record(record_id)
            if not current:
                raise HTTPException(status_code=404, detail="记录不存在")
            _require_record_version(current, expected_version)
            try:
                if not database.delete_record(record_id):
                    raise HTTPException(status_code=404, detail="记录不存在")
            except SchemaError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True}

    @app.post("/api/generate")
    def generate(body: GenerateBody, _: str = Depends(require_session)) -> dict[str, Any]:
        try:
            result = generate_cases(
                count=body.count,
                workflows=body.workflows,
                gaps=body.gaps,
                method=body.method,
                prompt=body.prompt,
            )
        except SchemaError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - 归一化后上报，细节只进服务端日志
            logger.exception("生成出题失败")
            raise HTTPException(status_code=502, detail="出题失败，请稍后重试") from exc
        accepted = []
        rejected = result["rejected"]
        for row in result["rows"]:
            try:
                database.insert_if_absent(row)
                accepted.append(row)
            except SchemaError:
                rejected += 1
        database.record_generation(
            method=result["method"],
            workflow=",".join(body.workflows) if body.workflows else None,
            requested=body.count,
            accepted=len(accepted),
            rejected=rejected,
            detail={
                "gaps": body.gaps or [],
                "prompt_preview": (body.prompt or "")[:80],
            },
        )
        return {
            "method": result["method"],
            "accepted": len(accepted),
            "rejected": rejected,
            "rows": accepted,
            "prompt_used": result.get("prompt_used", False),
        }

    @app.get("/api/coverage")
    def coverage(_: str = Depends(require_session)) -> dict[str, Any]:
        rows = [item["row"] for item in database.list_records("all")]
        report = coverage_report(rows)
        report["tags"] = [describe_row(row) | {"id": row.get("id")} for row in rows]
        return report

    @app.get("/api/export")
    def export(
        label_version: str = "v1",
        format: str = "labeler",
        _: str = Depends(require_session),
    ) -> Response:
        rows = database.export_rows(label_version)
        if format == "agentjev":
            try:
                cases = to_agentjev_cases(rows)
            except SchemaError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            body = "\n".join(json.dumps(case, ensure_ascii=False) for case in cases)
            filename = "agentjev_cases.jsonl"
        elif format == "labeler":
            body = "\n".join(json.dumps(row, ensure_ascii=False) for row in rows)
            filename = "dataset.jsonl"
        else:
            raise HTTPException(status_code=400, detail="format 需是 labeler 或 agentjev")
        if body:
            body += "\n"
        return Response(
            content=body,
            media_type="application/jsonl; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"'
            },
        )

    @app.post("/api/import")
    def import_payload(payload: dict[str, Any], _: str = Depends(require_session)) -> dict[str, Any]:
        content = payload.get("content")
        if not isinstance(content, str):
            raise HTTPException(status_code=400, detail="缺少 content 文本")
        try:
            parsed = parse_import(content)
            result = database.merge_records(parsed["records"])
        except SchemaError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return result

    @app.get("/api/backup")
    def backup(_: str = Depends(require_session)) -> Response:
        payload = database.full_backup()
        return Response(
            content=json.dumps(payload, ensure_ascii=False, indent=2),
            media_type="application/json",
            headers={
                "Content-Disposition": 'attachment; filename="pensieve-backup.json"'
            },
        )

    def _seed(filename: str) -> dict[str, Any]:
        path = SEED_DIR / filename
        if not path.exists():
            raise HTTPException(status_code=404, detail=f"缺少种子文件 {filename}")
        items = json.loads(path.read_text(encoding="utf-8"))
        added = skipped = 0
        for row in items:
            if database.get_record(row["id"]):
                skipped += 1
                continue
            database.insert_if_absent(row)
            added += 1
        return {"added": added, "skipped": skipped}

    @app.post("/api/seed/life")
    def seed_life(_: str = Depends(require_session)) -> dict[str, Any]:
        return _seed("life_cases.json")

    @app.post("/api/seed/demo")
    def seed_demo(_: str = Depends(require_session)) -> dict[str, Any]:
        return _seed("demo_cases.json")

    @app.exception_handler(SchemaError)
    async def schema_error_handler(_request: Request, exc: SchemaError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    # —— 服务框架拓展点：插件模块挂载（路由/生命周期/回调），核心路由零改动 ——
    container = ServiceContainer()
    app.state.container = container
    attach_modules(app, container, plugins)

    # ---- 静态资源注册表 -------------------------------------------------
    # 前端唯一入口是 Vite 构建产物 frontend/dist（src/main.tsx React 应用）。
    # 产物走相对路径（vite base './'），根路径与 nginx /pensieve/ 子路径部署均成立；
    # SPA 路由（/label、/generate）由下方 catch-all 回退到 index.html。
    # 注册顺序在插件之后：兜底路由不得遮蔽任何 API / 插件路由。
    # 旧 js/pensieve 页面层已退役：js/core.js 与 js/pensieve/ 仅作为内核保留，不经 HTTP 服务。
    frontend_dist = Path(frontend_dist) if frontend_dist else FRONTEND_DIST
    dist_ready = frontend_dist.is_dir() and (frontend_dist / "index.html").is_file()

    if dist_ready:
        @app.get("/{spa_path:path}", include_in_schema=False)
        def spa(spa_path: str) -> Response:
            if spa_path.startswith("api/") or spa_path == "api":
                raise HTTPException(status_code=404, detail="接口不存在")
            candidate = (frontend_dist / spa_path).resolve()
            if (
                spa_path
                and candidate.is_relative_to(frontend_dist.resolve())
                and candidate.is_file()
            ):
                # 带哈希的 assets 长缓存；favicon 等短缓存
                cache = "max-age=31536000, immutable" if spa_path.startswith("assets/") else "max-age=3600"
                return FileResponse(candidate, headers={"Cache-Control": cache})
            return FileResponse(
                frontend_dist / "index.html",
                media_type="text/html; charset=utf-8",
                headers={"Cache-Control": "no-cache"},
            )
    else:
        @app.get("/", include_in_schema=False)
        def frontend_missing() -> PlainTextResponse:
            return PlainTextResponse(
                "前端构建产物缺失：cd frontend && npm install && npm run build",
                status_code=503,
            )

    return app


app = create_app()


def main() -> None:
    import uvicorn

    host = os.environ.get("PENSIEVE_HOST", "127.0.0.1")
    port = int(os.environ.get("PENSIEVE_PORT", "8095"))
    uvicorn.run("server.main:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
