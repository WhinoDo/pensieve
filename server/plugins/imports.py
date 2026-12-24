"""导入：预览校验 + 原子应用（计划 §13.3）。

preview 只读不写；apply 按预览结果一次性导入，冲突整批中止。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..auth import require_session
from ..pensieve import PensieveModule
from ..personal import SCHEMA_VERSION, PersonalSchemaError, content_hash, validate_dataset_item
from ..schema import SchemaError

router = APIRouter()

MAX_IMPORT_ITEMS = 5000
SUPPORTED_FORMATS = {"personal-jsonl"}


class ImportPreviewBody(BaseModel):
    content: str = Field(max_length=20_000_000)
    format: str = Field(default="personal-jsonl")


def _parse_jsonl(content: str) -> list[dict[str, Any]]:
    rows = []
    for lineno, line in enumerate(content.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError) as exc:
            raise SchemaError(f"第 {lineno} 行 JSON 解析失败：{exc}") from exc
        if not isinstance(obj, dict):
            raise SchemaError(f"第 {lineno} 行不是对象")
        rows.append(obj)
    return rows


def _preview_hash(content: str) -> str:
    try:
        return hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
    except UnicodeEncodeError as exc:
        raise HTTPException(400, "导入文本含无效 Unicode 字符") from exc


def _validate_import_item(row: dict[str, Any]) -> dict[str, Any]:
    try:
        item = validate_dataset_item(row)
    except (TypeError, ValueError) as exc:
        raise PersonalSchemaError(str(exc)) from exc
    if not isinstance(item.get("source", {}), dict):
        raise PersonalSchemaError("source 必须是对象")
    revision_id = item.get("source", {}).get("revision_id")
    if revision_id is not None and not isinstance(revision_id, str):
        raise PersonalSchemaError("source.revision_id 必须是字符串")
    if isinstance(item["item_version"], bool) or item["item_version"] > 2**63 - 1:
        raise PersonalSchemaError("item_version 需是 1 至 9223372036854775807 的整数")
    if item.get("display_text") is not None and not isinstance(item["display_text"], str):
        raise PersonalSchemaError("display_text 必须是字符串")
    if not isinstance(item.get("lineage", {}), dict):
        raise PersonalSchemaError("lineage 必须是对象")
    if "statement_type" in item.get("lineage", {}) and item["lineage"]["statement_type"] != item.get("statement_type"):
        raise PersonalSchemaError("lineage.statement_type 与条目的 statement_type 不一致")
    try:
        json.dumps(item, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, UnicodeEncodeError, RecursionError) as exc:
        raise PersonalSchemaError("条目含无效字符或非有限数值") from exc
    # The file cannot choose the digest used to detect changed content.
    item["content_hash"] = content_hash(item["payload"])
    return item


def _same_item(left: dict[str, Any], right: dict[str, Any]) -> bool:
    left_source = {key: value for key, value in (left.get("source") or {}).items() if value is not None}
    right_source = {key: value for key, value in (right.get("source") or {}).items() if value is not None}
    return all(left.get(key) == right.get(key) for key in (
        "id", "logical_id", "item_version", "kind", "payload", "display_text",
        "evidence", "statement_type", "occurred_at", "time_precision",
    )) and left_source == right_source


@router.post("/api/imports/preview")
def preview_import(
    body: ImportPreviewBody,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """校验并生成冲突预览，不写正式数据。"""
    if body.format not in SUPPORTED_FORMATS:
        raise HTTPException(status_code=400, detail=f"不支持的导入格式：{body.format}")
    try:
        rows = _parse_jsonl(body.content)
    except SchemaError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if len(rows) > MAX_IMPORT_ITEMS:
        raise HTTPException(status_code=400, detail=f"超过最大条目数 {MAX_IMPORT_ITEMS}")

    database = request.app.state.db
    # 仅按本次导入涉及的 id / logical_id 分批查询，避免每次预览全表加载。
    existing_items = database.find_dataset_items_for_import(
        item_ids=(row.get("id") for row in rows if isinstance(row.get("id"), str)),
        logical_ids=(row.get("logical_id") for row in rows if isinstance(row.get("logical_id"), str)),
    )
    existing_by_id = {it["id"]: it for it in existing_items}
    existing_logical: dict[str, list[dict[str, Any]]] = {}
    for it in existing_items:
        existing_logical.setdefault(it["logical_id"], []).append(it)
    batch_by_id: dict[str, dict[str, Any]] = {}
    batch_versions: dict[tuple[str, int], str] = {}
    batch_logical: set[str] = set()
    conflicting_ids: set[str] = set()
    invalid_ids: set[str] = set()

    items_preview = []
    counts = {"new": 0, "new_version": 0, "duplicate": 0, "conflict": 0, "invalid": 0}
    for idx, row in enumerate(rows):
        try:
            validated = _validate_import_item(row)
        except PersonalSchemaError as exc:
            raw_id = row.get("id")
            if isinstance(raw_id, str):
                invalid_ids.add(raw_id)
            items_preview.append(
                {
                    "index": idx,
                    "id": raw_id.encode("utf-8", "backslashreplace").decode() if isinstance(raw_id, str) else f"row-{idx}",
                    "status": "invalid",
                    "error": str(exc).encode("utf-8", "backslashreplace").decode(),
                }
            )
            continue

        item_id = validated["id"]
        logical_id = validated["logical_id"]
        version = int(validated["item_version"])

        if item_id in existing_by_id:
            # 同 id → 完全相同则 duplicate，不同则 conflict
            current = existing_by_id[item_id]
            if _same_item(current, validated):
                status = "duplicate"
            else:
                status = "conflict"
        elif logical_id in existing_logical:
            same = next((it for it in existing_logical[logical_id] if it["item_version"] == version), None)
            status = "conflict" if same else "new_version"
        else:
            status = "new"
        key = (logical_id, version)
        previous = batch_by_id.get(item_id)
        if previous is not None:
            if _same_item(previous, validated):
                status = "duplicate" if status not in {"conflict"} else status
            else:
                conflicting_ids.add(item_id)
                status = "conflict"
        elif key in batch_versions:
            conflicting_ids.update((item_id, batch_versions[key]))
            status = "conflict"
        elif logical_id in batch_logical and status == "new":
            status = "new_version"
        batch_by_id.setdefault(item_id, validated)
        batch_versions.setdefault(key, item_id)
        batch_logical.add(logical_id)

        items_preview.append(
            {
                "index": idx,
                "id": item_id,
                "logical_id": logical_id,
                "item_version": version,
                "kind": validated["kind"],
                "display_text": validated.get("display_text"),
                "status": status,
            }
        )

    counts = dict.fromkeys(counts, 0)
    conflicting_ids.update(invalid_ids)
    for item in items_preview:
        if item["status"] != "invalid" and item["id"] in conflicting_ids:
            item["status"] = "conflict"
        counts[item["status"]] += 1
    preview_id = f"imp-{uuid.uuid4().hex[:12]}"
    # No preview state or original text is persisted; apply resubmits the content.
    return {
        "preview_id": preview_id,
        "content_hash": _preview_hash(body.content),
        "total": len(rows),
        "counts": counts,
        "items": items_preview,
        "schema_version": SCHEMA_VERSION,
    }


class ImportApplyFullBody(BaseModel):
    content: str = Field(max_length=20_000_000)
    content_hash: str = Field(max_length=64)
    accept_ids: list[str] | None = Field(default=None, max_length=MAX_IMPORT_ITEMS)


@router.post("/api/imports/apply")
def apply_import_full(
    body: ImportApplyFullBody,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """原子导入：hash 匹配 + 二次校验，有冲突则整批中止。"""
    actual_hash = _preview_hash(body.content)
    if actual_hash != body.content_hash:
        raise HTTPException(status_code=409, detail="content_hash 不匹配，预览已过期")

    try:
        rows = _parse_jsonl(body.content)
    except SchemaError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    database = request.app.state.db
    accept_set = set(body.accept_ids) if body.accept_ids is not None else None

    with database.transaction():
        selected_rows = (
            [row for row in rows if isinstance(row.get("id"), str) and row["id"] in accept_set]
            if accept_set is not None
            else rows
        )
        existing = database.find_dataset_items_for_import(
            item_ids=(row.get("id") for row in selected_rows if isinstance(row.get("id"), str)),
            logical_ids=(row.get("logical_id") for row in selected_rows if isinstance(row.get("logical_id"), str)),
        )
        ids = {it["id"]: it for it in existing}
        versions = {(it["logical_id"], it["item_version"]) for it in existing}
        validated_rows = []
        if len(rows) > MAX_IMPORT_ITEMS:
            raise HTTPException(400, "超过最大条目数")
        if accept_set is not None:
            available_ids = {row["id"] for row in rows if isinstance(row.get("id"), str)}
            if not accept_set <= available_ids:
                raise HTTPException(400, "选择包含文件中不存在的条目，请重新预览")
        for row in rows:
            if accept_set is not None and (not isinstance(row.get("id"), str) or row["id"] not in accept_set):
                continue
            try:
                validated = _validate_import_item(row)
            except PersonalSchemaError as exc:
                raise HTTPException(400, f"条目校验失败：{exc}") from exc
            key = (validated["logical_id"], validated["item_version"])
            current = ids.get(validated["id"])
            if current is not None and _same_item(current, validated):
                continue
            if current is not None or key in versions:
                raise HTTPException(409, "条目 ID 或逻辑版本已存在，请排除冲突后重试")
            ids[validated["id"]] = validated
            versions.add(key)
            validated_rows.append(validated)
        for row in validated_rows:
            source = row.get("source") or {}
            # A file's approval flags cannot grant local memory or training permission.
            current = bool(source.get("revision_id") and database.source_is_current(source["revision_id"]))
            status = row["review_status"] if row["review_status"] in {"rejected", "revoked", "superseded"} else "ready_for_review"
            database.upsert_dataset_item({**row, "status": status if current else "source_stale",
                                          "memory_eligible": False, "export_eligible": False})
        return {"ok": True, "added": len(validated_rows), "skipped": len(rows) - len(validated_rows), "total": len(rows)}


@router.post("/api/backups/restore")
def restore_backup(body: dict[str, Any], request: Request, _: str = Depends(require_session)) -> dict[str, Any]:
    if body.get("confirm") is not True or not isinstance(body.get("backup"), dict):
        raise HTTPException(400, "请选择完整备份并确认恢复到空数据库")
    import sqlite3
    try:
        counts = request.app.state.db.restore_backup(body["backup"])
    except SchemaError as exc:
        raise HTTPException(400, str(exc)) from exc
    except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        raise HTTPException(400, "备份数据或引用关系无效，未恢复任何记录") from exc
    return {"ok": True, "counts": counts}


module = PensieveModule(name="imports", routers=[router])
