"""personal-dataset/1：个人数据集规范化条目契约。

与旧 decision schema v2 并行，不混用。候选（candidates）经确认后成为
正式条目（dataset_items）。每条结论必须能回溯到 diary revision / answer。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any, Literal

SCHEMA_VERSION = "personal-dataset/1"

ItemKind = Literal["fact", "preference", "event", "state", "decision"]
StatementType = Literal[
    "explicit_statement",  # 用户明确自述
    "observed_action",  # 当天实际行为
    "endorsed_preference",  # 用户认可的选择/原则
    "reported_reason",  # 用户自述的原因
    "inferred_reason",  # 模型推测原因（仅假设）
    "outcome",  # 事后结果
]
ReviewStatus = Literal[
    "proposed",
    "needs_clarification",
    "ready_for_review",
    "approved",
    "rejected",
    "superseded",
    "revoked",
    "source_stale",
]
TimePrecision = Literal["minute", "hour", "half_day", "day", "month", "unknown"]

ITEM_KINDS = {"fact", "preference", "event", "state", "decision"}
# 允许被提升为正式条目的候选状态。rejected / revoked / superseded / source_stale /
# needs_clarification 表示该候选已被否决或来源失效，绝不可静默转正。
PROMOTABLE_REVIEW_STATUSES = frozenset({"approved", "ready_for_review", "proposed"})
STATEMENT_TYPES = {
    "explicit_statement",
    "observed_action",
    "endorsed_preference",
    "reported_reason",
    "inferred_reason",
    "outcome",
}
REVIEW_STATUSES = {
    "proposed",
    "needs_clarification",
    "ready_for_review",
    "approved",
    "rejected",
    "superseded",
    "revoked",
    "source_stale",
}
TIME_PRECISIONS = {"minute", "hour", "half_day", "day", "month", "unknown"}


class PersonalSchemaError(ValueError):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def content_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


# —— 各类型 payload 最小结构（区分联合；缺失字段保持 null，不编造） ——


def _require_str(data: dict[str, Any], key: str, ctx: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise PersonalSchemaError(f"{ctx}.{key} 不能为空")
    return value.strip()


def validate_payload(kind: str, payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise PersonalSchemaError("payload 必须是对象")
    if kind == "fact":
        _require_str(payload, "statement", "fact")
    elif kind == "preference":
        _require_str(payload, "topic", "preference")
        _require_str(payload, "preferred", "preference")
    elif kind == "event":
        _require_str(payload, "title", "event")
    elif kind == "state":
        _require_str(payload, "dimension", "state")
    elif kind == "decision":
        _require_str(payload, "situation", "decision")
    else:
        raise PersonalSchemaError(f"未知条目类型：{kind}")
    return payload


def validate_evidence(evidence: Any) -> list[dict[str, Any]]:
    if evidence is None:
        return []
    if not isinstance(evidence, list):
        raise PersonalSchemaError("evidence 必须是列表")
    items: list[dict[str, Any]] = []
    for entry in evidence:
        if not isinstance(entry, dict):
            raise PersonalSchemaError("evidence 项必须是对象")
        quote = entry.get("quote")
        if quote is not None and not isinstance(quote, str):
            raise PersonalSchemaError("evidence.quote 必须是字符串")
        block = entry.get("block")
        if block is not None and not isinstance(block, str):
            raise PersonalSchemaError("evidence.block 必须是字符串")
        span = entry.get("span")
        if span is not None:
            if (
                not isinstance(span, (list, tuple))
                or len(span) != 2
                # bool 是 int 子类，True/False 会混过非负整数检查
                or not all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in span)
                or span[0] > span[1]
            ):
                raise PersonalSchemaError("evidence.span 需是 [start, end) 非负整数区间")
        items.append(
            {
                "block": block,
                "quote": quote,
                "span": list(span) if span is not None else None,
            }
        )
    return items


def validate_candidate(data: dict[str, Any]) -> dict[str, Any]:
    """校验提取候选（尚未 approved）。"""
    if not isinstance(data, dict):
        raise PersonalSchemaError("候选必须是对象")
    kind = data.get("kind")
    if kind not in ITEM_KINDS:
        raise PersonalSchemaError(f"kind 需是 {sorted(ITEM_KINDS)} 之一")
    payload = validate_payload(kind, data.get("payload"))
    statement_type = data.get("statement_type")
    if statement_type not in STATEMENT_TYPES:
        raise PersonalSchemaError(f"statement_type 需是 {sorted(STATEMENT_TYPES)} 之一")
    evidence = validate_evidence(data.get("evidence"))
    if not evidence:
        raise PersonalSchemaError("候选必须至少有一条证据引用")
    time_precision = data.get("time_precision") or "unknown"
    if time_precision not in TIME_PRECISIONS:
        raise PersonalSchemaError(f"time_precision 需是 {sorted(TIME_PRECISIONS)} 之一")
    status = data.get("review_status", "proposed")
    if status not in REVIEW_STATUSES:
        raise PersonalSchemaError(f"review_status 非法：{status}")
    display = data.get("display_text")
    if display is not None and not isinstance(display, str):
        raise PersonalSchemaError("display_text 必须是字符串")
    return {
        "schema_version": SCHEMA_VERSION,
        "id": data.get("id") or new_id("cand"),
        "kind": kind,
        "payload": payload,
        "display_text": display if isinstance(display, str) else _default_display(kind, payload),
        "statement_type": statement_type,
        "review_status": status,
        "evidence": evidence,
        "source": data.get("source") or {},
        "occurred_at": data.get("occurred_at"),
        "time_precision": time_precision,
        "uncertainty_reasons": list(data.get("uncertainty_reasons") or []),
        "memory_eligible": bool(data.get("memory_eligible", False)),
        "export_eligible": bool(data.get("export_eligible", False)),
        "extraction_run_id": data.get("extraction_run_id"),
        "model_id": data.get("model_id"),
        "prompt_version": data.get("prompt_version"),
    }


def _default_display(kind: str, payload: dict[str, Any]) -> str:
    if kind == "preference":
        scope = payload.get("scope")
        base = f"偏好 {payload.get('topic')}：{payload.get('preferred')}"
        return f"{base}（{scope}）" if scope else base
    if kind == "fact":
        return str(payload.get("statement", ""))
    if kind == "event":
        return str(payload.get("title", ""))
    if kind == "state":
        value = payload.get("value", "")
        return f"{payload.get('dimension')}：{value}"
    if kind == "decision":
        chosen = payload.get("chosen", "")
        return f"决策：{payload.get('situation')} → {chosen}"
    return ""


def to_dataset_item(
    candidate: dict[str, Any],
    *,
    owner_id: str = "pensieve",
    logical_id: str | None = None,
    item_version: int = 1,
    supersedes_id: str | None = None,
) -> dict[str, Any]:
    """候选 → 正式条目（调用方保证来源有效；状态守卫在此强制）。"""
    validated = validate_candidate(candidate)
    status = validated["review_status"]
    if status not in PROMOTABLE_REVIEW_STATUSES:
        # 已否决/已撤销/来源失效的候选不得被静默提升为 approved。
        raise PersonalSchemaError(
            f"候选状态 {status!r} 不可提升为正式条目，"
            f"仅允许 {sorted(PROMOTABLE_REVIEW_STATUSES)}"
        )
    payload = validated["payload"]
    return {
        "schema_version": SCHEMA_VERSION,
        "id": validated["id"],
        "logical_id": logical_id or validated["id"],
        "item_version": item_version,
        "supersedes_id": supersedes_id,
        "owner_id": owner_id,
        "kind": validated["kind"],
        "payload": payload,
        "display_text": validated["display_text"],
        "statement_type": validated["statement_type"],
        "review_status": "approved",
        "evidence": validated["evidence"],
        "source": validated["source"],
        "occurred_at": validated["occurred_at"],
        "time_precision": validated["time_precision"],
        "recorded_at": now_iso(),
        "valid_from": None,
        "valid_to": None,
        "uncertainty_reasons": validated["uncertainty_reasons"],
        "memory_eligible": validated["memory_eligible"],
        "export_eligible": validated["export_eligible"],
        "extraction_run_id": validated["extraction_run_id"],
        "model_id": validated["model_id"],
        "prompt_version": validated["prompt_version"],
        "content_hash": content_hash(payload),
    }


def validate_dataset_item(data: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise PersonalSchemaError("条目必须是对象")
    if data.get("schema_version") != SCHEMA_VERSION:
        raise PersonalSchemaError(f"schema_version 需是 {SCHEMA_VERSION}")
    for key in ("id", "logical_id", "owner_id"):
        _require_str(data, key, "item")
    kind = data.get("kind")
    if kind not in ITEM_KINDS:
        raise PersonalSchemaError(f"kind 需是 {sorted(ITEM_KINDS)} 之一")
    validate_payload(kind, data.get("payload"))
    # statement_type / time_precision 存在时必须是合法枚举（导出行可省略）
    statement_type = data.get("statement_type")
    if statement_type is not None and statement_type not in STATEMENT_TYPES:
        raise PersonalSchemaError(f"statement_type 需是 {sorted(STATEMENT_TYPES)} 之一")
    time_precision = data.get("time_precision")
    if time_precision is not None and time_precision not in TIME_PRECISIONS:
        raise PersonalSchemaError(f"time_precision 需是 {sorted(TIME_PRECISIONS)} 之一")
    evidence = validate_evidence(data.get("evidence"))
    # 无证据的条目不可回溯，不能通过校验
    if not evidence:
        raise PersonalSchemaError("条目必须至少有一条证据引用")
    if not data.get("logical_id"):
        raise PersonalSchemaError("logical_id 不能为空")
    if not isinstance(data.get("item_version"), int) or data["item_version"] < 1:
        raise PersonalSchemaError("item_version 需是 >=1 的整数")
    status = data.get("review_status")
    if status not in REVIEW_STATUSES:
        raise PersonalSchemaError(f"review_status 非法：{status}")
    if not data.get("owner_id"):
        raise PersonalSchemaError("owner_id 不能为空")
    # content_hash 缺失时由 payload 复算补齐（导出行常不带 hash）。
    # 已带的 hash 不做一致性拒绝：导入预览要靠与既有条目 hash 对比给出
    # duplicate/conflict，直接拒绝会让冲突流程变成 invalid。
    result = dict(data)
    if not result.get("content_hash"):
        result["content_hash"] = content_hash(result.get("payload") or {})
    return result
