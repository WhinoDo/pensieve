"""数据集导出 API：创建导出、下载、manifest。

对应计划 §13.3 的 /api/datasets/exports。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from ..auth import COOKIE_NAME
from ..datasets.export import (
    EXPORT_FORMAT_DECISION_V2,
    EXPORT_FORMAT_PERSONAL,
    EXPORT_FORMAT_QA,
)
from ..datasets.export_service import (
    PERSONAL_EXPORT_SEED,
    ExportError,
    build_personal_export,
    prepare_personal_export,
    publish_personal_export,
)
from ..pensieve import PensieveModule

router = APIRouter()

ALLOWED_FORMATS = {EXPORT_FORMAT_PERSONAL, EXPORT_FORMAT_QA, EXPORT_FORMAT_DECISION_V2}


def require_session(
    request: Request,
    pensieve_session: str | None = Cookie(default=None, alias=COOKIE_NAME),
) -> str:
    database = request.app.state.db
    if not pensieve_session or not database.get_session(pensieve_session):
        raise HTTPException(status_code=401, detail="未登录")
    return pensieve_session


class ExportBody(BaseModel):
    format: str = Field(default=EXPORT_FORMAT_PERSONAL)
    seed: str = Field(default=PERSONAL_EXPORT_SEED, max_length=64)
    # 资格版本：客户端从 GET /api/items 的 dataset_version 取得。缺失或过期
    # 一律拒绝，不能用请求时的全量快照静默导出已撤回/已更正的条目。
    expected_version: int | None = Field(default=None, ge=0)


def _export_http_error(exc: ExportError) -> HTTPException:
    """共享领域失败 → 旧路由原有状态码与 detail 形状（ops 另有稳定映射）。"""
    if exc.code == "format":
        return HTTPException(status_code=400, detail=exc.message)
    if exc.code == "version_required":
        return HTTPException(
            status_code=400,
            detail={"code": "version_required", "message": exc.message,
                    "current_version": exc.current_version},
        )
    return HTTPException(
        status_code=409,
        detail={
            "code": "version_conflict",
            "message": exc.message,
            "current_version": exc.current_version,
        },
    )


@router.post("/api/datasets/exports")
def create_export(
    body: ExportBody,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    database = request.app.state.db
    # 资格校验与快照必须在同一事务内（T13 回根因检查）：分两步时另一个事务
    # 可以在“校验通过”与“取快照”之间失效条目，导出仍拿到已失效内容。
    # build_export 是 CPU 密集的，仍留在锁外（共享函数见 export_service）。
    with database.transaction():
        try:
            prepared = prepare_personal_export(
                database,
                fmt=body.format,
                seed=body.seed,
                expected_version=body.expected_version,
            )
        except ExportError as exc:
            raise _export_http_error(exc) from exc
    try:
        result = build_personal_export(prepared)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # 发布：在同一事务内复查资格版本。构建期间如果有人撤回/更正/来源失效，
    # 失效扫描早于本导出存在、不会覆盖它；这里必须拒绝发布，不能留下
    # 含已失效内容的 ready 导出（也不留文件/投影/日志）。
    with database.transaction():
        try:
            publish_personal_export(database, prepared=prepared, built=result)
        except ExportError as exc:
            raise _export_http_error(exc) from exc
        return {
            "id": result["id"],
            "format": result["format"],
            "status": result["status"],
            "manifest": result["manifest"],
            "files": {name: len(content) for name, content in result["files"].items()},
        }


@router.get("/api/datasets/exports/{export_id}")
def get_export(
    export_id: str,
    request: Request,
    file: str | None = None,
    _: str = Depends(require_session),
) -> Response:
    database = request.app.state.db
    with database._lock:
        row = database._conn.execute(
            "SELECT * FROM dataset_exports WHERE id=?", (export_id,)
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="导出不存在")
    if row['recipe'].startswith('judgment-export/'):
        raise HTTPException(409, '请使用判断数据的固定训练包下载入口')
    manifest = json.loads(row["manifest_json"] or "{}")

    if row["status"] != "succeeded" or not row["files_json"]:
        raise HTTPException(410, "导出已因来源更正或撤回失效，请重新创建")
    result = {"files": json.loads(row["files_json"])}

    if file:
        content = result["files"].get(file)
        if content is None:
            raise HTTPException(status_code=404, detail=f"文件不存在：{file}")
        return Response(
            content=content,
            media_type="application/jsonl; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{file}"'},
        )

    return Response(
        content=json.dumps(
            {
                "id": row["id"],
                "format": row["format"],
                "status": row["status"],
                "manifest": manifest,
                "files": list(result["files"].keys()),
            },
            ensure_ascii=False,
            indent=2,
        ),
        media_type="application/json",
    )


@router.get("/api/datasets/exports")
def list_exports(request: Request, _: str = Depends(require_session)) -> dict[str, Any]:
    database = request.app.state.db
    with database._lock:
        rows = database._conn.execute(
            "SELECT id, format, status, created_at, manifest_json FROM dataset_exports ORDER BY created_at DESC LIMIT 50"
        ).fetchall()
    # 列表只给摘要：manifest 的 items/split_item_refs/source_groups 是逐条明细，
    # 50 条导出会放大整个数据集几十倍；完整 manifest 走单条导出端点。
    bulky = ("items", "split_item_refs", "source_groups")
    return {
        "exports": [
            {
                "id": r["id"],
                "format": r["format"],
                "status": r["status"],
                "created_at": r["created_at"],
                "manifest": {
                    k: v
                    for k, v in json.loads(r["manifest_json"] or "{}").items()
                    if k not in bulky
                },
            }
            for r in rows
        ]
    }


module = PensieveModule(name="export", routers=[router])
