"""日记插件：每日一篇，LLM 拆解为 schema v2 决策场景。

拆解出的场景 source=reconstructed、reviewed=false，gold 依据日记里
实际的做法预填，经标注页人工确认后随既有 /api/export 导出。
日记与场景的关联约定为 group_id = "dia-<diary_date>"。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import uuid
from datetime import date as date_type
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Cookie, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..auth import COOKIE_NAME
from ..jobs import LEASE_TTL as JOB_LEASE_TTL
from ..pensieve import PensieveModule
from ..questions import extract_json_array
from ..schema import SchemaError, validate_row
from ..sync.journal import current_entity_version
from ..sync.schema import canonical_json

router = APIRouter()

logger = logging.getLogger(__name__)

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CONTENT_MAX = 20000
MAX_SCENARIOS = 5
EXTRACT_TIMEOUT = 120.0

EXTRACT_PROMPT = """你是个人决策数据集的整理助手。下面是用户 {diary_date} 的一天日记。请从中提取**真实发生**的决策场景，改写成结构化决策题，用于训练用户的个人决策偏好模型。

必须是合法 JSON 数组（最多 {max_scenarios} 条，日记里凑不够就少给，不要编造），不要 Markdown 代码围栏。每条对象字段与下面完全一致：

{{
  "schema_version": 2,
  "observed_at": "场景发生时间，ISO8601 含 +08:00 时区",
  "workflow": "morning_plan | conflict | rest_vs_work",
  "state": {{
    "datetime": "与 observed_at 相同",
    "available_minutes": 当时可用分钟数，20-180 的整数,
    "energy": "一句话精力描述",
    "current_goal": "当时的目标，含取舍",
    "constraints": ["2-4 条当时可知的约束"],
    "tasks": [
      {{"id": "A", "action": "具体行动", "duration_minutes": 分钟数或 null, "deadline": "当时可知的截止或 null", "delay_cost": "推迟后果或 '未知'"}}
    ]
  }},
  "questions": {{
    "next_action": {{
      "type": "choice",
      "instructions": "假如你处于这个场景，你更认可哪一种下一步行动？没有标准答案，不想回答可以跳过。",
      "criteria": {{"A": "与 tasks 中 A 的 action 相同", "B": "..."}}
    }}
  }},
  "gold": {{
    "next_action": {{
      "answer": "日记里用户实际选择的行动 id",
      "probabilities": {{"A": 1.0, "B": 0.0}}
    }}
  }}
}}

硬性要求：
1. 场景必须来自日记原文，workflow 从三个里选最贴近的：morning_plan（一天/半天开始的计划取舍）、conflict（多件事冲突抢时间）、rest_vs_work（休息与工作学习的取舍）。
2. 每条 2–8 个候选行动（criteria 必须覆盖全部行动），行动彼此可区分，不能是无取舍的对立。
3. 只写决策当时可知的信息；日记里没提的细节用 null 或"未知"补齐，不要虚构结果。
4. gold 忠实于日记：用户实际怎么做的，answer 就选什么；某段日记提取不出可信的实际选择，就放弃该场景。
5. 只输出 JSON 数组，不要解释。"""


class DiaryBody(BaseModel):
    diary_date: str = Field(min_length=10, max_length=10)
    content: str = Field(min_length=1, max_length=CONTENT_MAX)


class DiaryUpdateBody(BaseModel):
    content: str = Field(min_length=1, max_length=CONTENT_MAX)
    # 旧 PUT 无版本地直接改正文并冻结修订（T01 §2.1）；现在必须携带
    # GET 返回的 version（同步投影 entity_version），否则明确拒绝。
    expected_version: int | None = Field(default=None, ge=0)


class ExtractBody(BaseModel):
    """拆解请求的版本围栏。

    旧 `/extract` 不看版本：模型跑的期间正文被另一请求改掉（或撤回/删除）后，
    旧结果仍会写 records / `last_extracted_at` / `generation_runs`，把没处理过的
    新正文标成已抽取（T13 S2，root 在 b4b 实测 200/v3 与 200/v5）。
    字段沿同类旧 HTTP 的 `expected_version`（日记 `entity_version`），0 表示
    该日记在同步登记表里还没有版本，可作合法首次写入令牌（与 B1 存量下界一致）。

    `idempotency_key` 是 T15 旧 extract 任务键：同一用户意图（同日记、同来源
    版本）重试复用同一个键；缺省时保留无键旧同步路径，不产生跨请求去重。
    """

    expected_version: int | None = Field(default=None, ge=0)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


# —— 旧 extract 的持久任务键（T15 §5.2）—————————————————————

# 与 revision→candidates 的 `extract`、capture 的 `capture_receipt` 分开：旧日记
# 拆解绝不能交给 extract_personal_handler，键空间也互不命中。
DIARY_EXTRACT_KIND = "diary_extract"
EXTRACT_MAX_ATTEMPTS = 3
# 只有这些业务拒绝是稳定结果：同键重放必须命中存储身份而不是重新 hash 当前正文。
STABLE_EXTRACT_CODES = {"source_missing", "source_withdrawn", "version_conflict", "source_deleted"}
RETRY_MESSAGE = "拆解失败，请稍后重试"
STABLE_EXTRACT_MESSAGES = {
    "source_missing": "日记已被删除，拆解结果未写入",
    "source_withdrawn": "日记已撤回，拆解结果未写入",
    "version_conflict": "拆解期间日记已更新，本次结果未写入，请刷新后重试",
    "source_deleted": "日记已被删除，拆解结果未保存",
}


class ExtractPending(BaseModel):
    job_id: str
    status: Literal["running"]


def extract_job_key(diary_id: str, idempotency_key: str) -> str:
    """旧 extract 的任务键：sha256(canonical_json(["pensieve-legacy-extract", 日记, 客户端键]))。

    与 `capture_receipt`/`extract` 的 kind 一并隔离；64 hex 同时满足任务键与
    capture 幂等键的 1–128 长度口径，但不同 kind 的 `(kind, key)` 唯一约束保证
    不会互相命中。
    """
    return hashlib.sha256(
        canonical_json(["pensieve-legacy-extract", diary_id, idempotency_key]).encode()
    ).hexdigest()


def _content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _request_identity(
    diary_id: str, expected_version: int, content: str, idempotency_key: str
) -> dict[str, Any]:
    """冻结的请求身份：只有日记 ID、来源版本、正文哈希与请求哈希，不含正文。"""
    content_sha = _content_hash(content)
    request_hash = hashlib.sha256(
        canonical_json(
            {
                "content_sha256": content_sha,
                "diary_id": diary_id,
                "expected_version": expected_version,
                "idempotency_key": idempotency_key,
            }
        ).encode()
    ).hexdigest()
    return {
        "expected_version": expected_version,
        "content_sha256": content_sha,
        "request_hash": request_hash,
    }


def _stored_payload(job: dict[str, Any] | None) -> dict[str, Any]:
    try:
        payload = json.loads((job or {}).get("result_json") or "{}")
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _stored_identity(job: dict[str, Any] | None) -> dict[str, Any] | None:
    request = _stored_payload(job).get("request")
    if not isinstance(request, dict) or set(request) != {"expected_version", "content_sha256", "request_hash"}:
        return None
    version = request.get("expected_version")
    content_sha = request.get("content_sha256")
    if isinstance(version, bool) or not isinstance(version, int) or version < 0:
        return None
    if not isinstance(content_sha, str) or re.fullmatch(r"[0-9a-f]{64}", content_sha) is None:
        return None
    request_hash = request.get("request_hash")
    if (not isinstance(request_hash, str) or re.fullmatch(r"[0-9a-f]{64}", request_hash) is None
            or job is None or job.get("input_hash") != request_hash):
        return None
    return request


def _stored_error(job: dict[str, Any] | None) -> dict[str, str] | None:
    error = _stored_payload(job).get("error")
    if not isinstance(error, dict):
        return None
    code, message = error.get("code"), error.get("message")
    if not isinstance(code, str) or not isinstance(message, str):
        return None
    return {"code": code, "message": message}


def _detail(code: str, message: str, current_version: int | None = None) -> dict[str, Any]:
    detail: dict[str, Any] = {"code": code, "message": message}
    if current_version is not None:
        detail["current_version"] = current_version
    return detail


def _finish_retryable(
    database: Any, lease: dict[str, Any], identity: dict[str, Any] | None, code: str, message: str
) -> None:
    """把可重试的内部/供应商失败写入任务（无正文），租约同时释放。

    收尾本身失败时保留 running + 过期租约，由后续同键请求或已注册 worker 恢复；
    不能因为收尾故障把合法重试变成永久业务拒绝。
    """
    payload: dict[str, Any] = {"error": {"code": code, "message": message}, "retryable": True}
    if identity is not None:
        payload["request"] = identity
    try:
        database.finish_job(
            lease["id"],
            "failed",
            lease=lease,
            error_code=code,
            error_detail=message,
            result=payload,
        )
    except Exception:  # noqa: BLE001 - 收尾失败不能冒泡成业务失败
        logger.warning("日记拆解任务收尾失败 job_id=%s", lease.get("id"))


def _source_failure_code(database: Any, diary_id: str) -> str:
    """来源不可用时的稳定错误码；调用方已确认 ``_current_source`` 返回 None。"""
    if database.get_diary(diary_id) is None:
        return "source_missing"
    if database.is_withdrawn(diary_id):
        return "source_withdrawn"
    return "version_conflict"


def _finish_stable(
    database: Any,
    lease: dict[str, Any],
    identity: dict[str, Any] | None,
    code: str,
) -> dict[str, Any]:
    """稳定业务拒绝：只写任务终态，不写 records/日记状态/generation/journal。"""
    message = STABLE_EXTRACT_MESSAGES[code]
    payload: dict[str, Any] = {"error": {"code": code, "message": message}}
    if identity is not None:
        payload["request"] = identity
    database.finish_job(
        lease["id"], "failed", lease=lease, error_code=code, result=payload
    )
    return {"state": "stable_failure", "code": code, "message": message}


def _current_source(
    database: Any, diary_id: str, identity: dict[str, Any]
) -> tuple[dict[str, Any] | None, int | None]:
    """来源当前是否仍是任务冻结的版本：返回 (日记, 最新版本)。

    调用方持有一致快照或写边界。正文哈希与 outer 版本同时核对：只比版本会漏掉
    版本号未推进但内容被直接改写的不可能状态，只比正文则会把旧结果写到新版本。
    """
    diary = database.get_diary(diary_id)
    if not diary:
        return None, None
    if database.is_withdrawn(diary_id):
        return None, current_entity_version(database, "diary", diary_id)
    current = current_entity_version(database, "diary", diary_id)
    if current != identity["expected_version"] or _content_hash(diary["content"]) != identity["content_sha256"]:
        return None, current
    return diary, current


class _LeaseLost(RuntimeError):
    """发布事务内发现租约已不归本次执行者：业务写入必须整体回滚。"""


def _publish_extract(
    database: Any,
    *,
    lease: dict[str, Any],
    identity: dict[str, Any],
    diary: dict[str, Any],
    rows: list[dict[str, Any]],
    rejected: int,
) -> dict[str, Any]:
    """锁外模型结果的唯一发布点：租约、来源与正文重查后整批写入。"""
    diary_id = diary["id"]
    expected = identity["expected_version"]
    accepted: list[dict[str, Any]] = []
    with database.transaction():
        database.acquire_write_gate(diary_id)
        # 租约复核放在任何业务读写之前：purge 或新执行者已经接管时不能复活旧结果。
        if not database.job_lease_is_current(lease):
            current = database.get_job(lease["id"]) or {}
            return {"state": "lease_lost", "stored_code": current.get("error_code")}
        fresh = database.get_diary(diary_id)
        if not fresh:
            return _finish_stable(database, lease, identity, "source_missing")
        if database.is_withdrawn(diary_id):
            return _finish_stable(database, lease, identity, "source_withdrawn")
        published = current_entity_version(database, "diary", diary_id)
        if published != expected or _content_hash(fresh["content"]) != identity["content_sha256"]:
            outcome = _finish_stable(database, lease, identity, "version_conflict")
            outcome["current_version"] = published
            return outcome
        for row in rows[:MAX_SCENARIOS]:
            try:
                validate_row(row, allow_unanswered=not row.get("reviewed"))
            except SchemaError:
                rejected += 1
                continue
            database.insert_if_absent(row)
            accepted.append(row)
        database.set_diary_extracted(diary_id)
        database.record_generation(
            method="diary_extract",
            workflow=None,
            requested=MAX_SCENARIOS,
            accepted=len(accepted),
            rejected=rejected,
            detail={"diary_id": diary_id, "diary_date": fresh["diary_date"]},
        )
        stored = {
            "request": identity,
            "result": {
                "accepted": len(accepted),
                "rejected": rejected,
                "record_ids": [row["id"] for row in accepted],
            },
        }
        if database.finish_job(lease["id"], "succeeded", lease=lease, result=stored) is None:
            raise _LeaseLost()
        return {
            "state": "succeeded",
            "accepted": len(accepted),
            "rejected": rejected,
            "rows": accepted,
            "extracted_count": database.count_diary_records(fresh["diary_date"]),
        }


def _execute_extract(
    database: Any,
    *,
    lease: dict[str, Any],
    identity: dict[str, Any],
    diary: dict[str, Any],
) -> dict[str, Any]:
    """路由与 diary_extract worker 共用的执行函数；模型只在写事务之外。"""
    existing = [
        item["current_goal"] for item in diary.get("extracted_rows", []) if item.get("current_goal")
    ]
    try:
        rows, rejected = extract_scenarios(diary["content"], diary["diary_date"], existing)
    except RuntimeError:
        # 异常文本可能包含正文或供应商响应，任务与客户端只保留固定提示。
        message = RETRY_MESSAGE
        _finish_retryable(database, lease, identity, "provider_unavailable", message)
        return {"state": "model_failure", "message": message}
    except Exception:  # noqa: BLE001 - 细节只进服务端日志
        logger.warning("日记拆解失败 diary_id=%s", diary["id"])
        _finish_retryable(database, lease, identity, "provider_error", RETRY_MESSAGE)
        return {"state": "model_failure", "message": RETRY_MESSAGE}
    try:
        return _publish_extract(
            database, lease=lease, identity=identity, diary=diary, rows=rows, rejected=rejected
        )
    except _LeaseLost:
        current = database.get_job(lease["id"]) or {}
        return {"state": "lease_lost", "stored_code": current.get("error_code")}
    except Exception:  # noqa: BLE001 - 未知内部失败保持可重试
        logger.warning("日记拆解发布失败 diary_id=%s", diary["id"])
        _finish_retryable(database, lease, identity, "internal_error", RETRY_MESSAGE)
        return {"state": "internal_error", "message": RETRY_MESSAGE}


def _failure_exception(
    database: Any, diary_id: str, error: dict[str, str], current_version: int | None = None
) -> HTTPException:
    code = error["code"]
    message = error["message"]
    if code in {"provider_unavailable", "provider_error", "internal_error"}:
        # 可重试失败的存储重放仍是 5xx（不是永久业务拒绝）。
        return HTTPException(status_code=502, detail=message)
    if code == "version_conflict":
        return HTTPException(
            status_code=409,
            detail=_detail(
                code,
                message,
                current_version
                if current_version is not None
                else current_entity_version(database, "diary", diary_id),
            ),
        )
    return HTTPException(status_code=409, detail=_detail(code, message))


def _replay_success(database: Any, job: dict[str, Any]) -> dict[str, Any]:
    """按真实仍存在、仍属于目标日记的记录重建旧响应；不调模型、不写任何行。"""
    stored = _stored_payload(job).get("result")
    data = stored if isinstance(stored, dict) else {}
    diary = database.get_diary(job["input_ref"])
    if diary is None:
        raise HTTPException(
            status_code=409,
            detail=_detail("source_deleted", STABLE_EXTRACT_MESSAGES["source_deleted"]),
        )
    group_id = f"dia-{diary['diary_date']}"
    rows: list[dict[str, Any]] = []
    for record_id in data.get("record_ids") or []:
        record = database.get_record(record_id) if isinstance(record_id, str) else None
        if not record:
            continue
        row = record["row"]
        if row.get("group_id") != group_id:
            continue
        rows.append(row)
    return {
        "accepted": len(rows),
        "rejected": int(data.get("rejected") or 0),
        "rows": rows,
        "extracted_count": database.count_diary_records(diary["diary_date"]),
    }


def _lease_owner() -> str:
    return f"request-{uuid.uuid4().hex[:8]}"


def _lease_resume(
    database: Any,
    job: dict[str, Any],
    identity: dict[str, Any],
) -> dict[str, Any]:
    """过期租约/可重试失败后的重新领取；始终使用已冻结的请求身份。"""
    owner = _lease_owner()
    if job["status"] in {"failed", "cancelled", "stale"}:
        # cancelled/stale 只可能来自收尾故障後被 worker 回收；重新领取是可重试的。
        database.requeue_job(job["id"])
    leased = database.lease_job(job["id"], owner, ttl_seconds=JOB_LEASE_TTL)
    if leased is None:
        current = database.get_job(job["id"])
        if current is None:
            raise HTTPException(
                status_code=500,
                detail=_detail("internal_error", "拆解任务状态不可用，请稍后重试"),
            )
        if current["status"] == "succeeded":
            return {"state": "replay_success", "job": current}
        if current["status"] == "failed":
            error = _stored_error(current)
            if error is not None:
                return {"state": "replay_failure", "error": error}
        return {"state": "running", "job": current}
    diary_id = job["input_ref"]
    diary, current = _current_source(database, diary_id, identity)
    if diary is None:
        outcome = _finish_stable(
            database, leased, identity, _source_failure_code(database, diary_id)
        )
        outcome["current_version"] = current
        return outcome
    return {"state": "leased", "job": leased, "identity": identity, "diary": diary}


def _claim_extract(
    database: Any, diary_id: str, expected: int | None, client_key: str
) -> dict[str, Any]:
    """原子领取或重放：真实写准入 → 按存储身份重放 → 才看当前正文。"""
    key = extract_job_key(diary_id, client_key)
    with database.transaction():
        database.acquire_write_gate(diary_id)
        job = database.find_job(DIARY_EXTRACT_KIND, key)
        if job is not None:
            identity = _stored_identity(job)
            if identity is None:
                raise HTTPException(500, detail=_detail("internal_error", RETRY_MESSAGE))
            if expected is None:
                raise HTTPException(
                    status_code=400,
                    detail=_detail(
                        "version_required",
                        "拆解需要 expected_version（GET 返回的日记 version），请升级客户端",
                        current_entity_version(database, "diary", diary_id),
                    ),
                )
            if (
                job.get("input_ref") != diary_id or identity["expected_version"] != expected
            ):
                raise HTTPException(
                    status_code=409,
                    detail=_detail(
                        "operation_key_reused", "同一拆解标识不能用于不同日记版本"
                    ),
                )
            frozen_hash = hashlib.sha256(canonical_json({
                "diary_id": diary_id, "expected_version": expected,
                "content_sha256": identity["content_sha256"], "idempotency_key": client_key,
            }).encode()).hexdigest()
            if frozen_hash != identity["request_hash"]:
                raise HTTPException(500, detail=_detail("internal_error", RETRY_MESSAGE))
            if job["status"] == "succeeded":
                return {"state": "replay_success", "job": job}
            if job["status"] == "running" and database.job_lease_is_current(job):
                return {"state": "running", "job": job}
            error = _stored_error(job)
            if (
                job["status"] == "failed"
                and error is not None
                and error["code"] in STABLE_EXTRACT_CODES
            ):
                return {"state": "replay_failure", "error": error}
            retry_error = error or {"code": "provider_unavailable", "message": RETRY_MESSAGE}
            if int(job["attempts"]) >= int(job["max_attempts"] or EXTRACT_MAX_ATTEMPTS):
                if job["status"] in {"failed", "cancelled", "stale"}:
                    # 额度用尽：重放存储的可重试 5xx，不是永久业务拒绝。
                    return {"state": "replay_failure", "error": retry_error}
                outcome = _lease_resume(database, job, identity)
                if outcome["state"] == "leased":
                    _finish_retryable(
                        database,
                        outcome["job"],
                        outcome["identity"],
                        "provider_unavailable",
                        RETRY_MESSAGE,
                    )
                    return {"state": "replay_failure", "error": retry_error}
                return outcome
            return _lease_resume(database, job, identity)
        # 新意图：来源检查与领取仍在同一真实写边界内。
        diary = database.get_diary(diary_id)
        if not diary:
            raise HTTPException(status_code=404, detail="日记不存在")
        current = current_entity_version(database, "diary", diary_id)
        if expected is None:
            raise HTTPException(
                status_code=400,
                detail=_detail(
                    "version_required",
                    "拆解需要 expected_version（GET 返回的日记 version），请升级客户端",
                    current,
                ),
            )
        if expected != current:
            raise HTTPException(
                status_code=409,
                detail=_detail(
                    "version_conflict", "日记已被其它设备更新，请刷新后再拆解", current
                ),
            )
        if database.is_withdrawn(diary_id):
            raise HTTPException(
                status_code=409,
                detail=_detail("source_withdrawn", "日记已撤回，不能再拆解"),
            )
        identity = _request_identity(diary_id, expected, diary["content"], client_key)
        created = database.create_job(
            DIARY_EXTRACT_KIND, key, input_ref=diary_id, max_attempts=EXTRACT_MAX_ATTEMPTS
        )
        database.record_job_request(
            created["id"], input_hash=identity["request_hash"], request=identity
        )
        leased = database.lease_job(created["id"], _lease_owner(), ttl_seconds=JOB_LEASE_TTL)
        if leased is None:
            raise HTTPException(
                status_code=500,
                detail=_detail("internal_error", "拆解任务状态不可用，请稍后重试"),
            )
        return {"state": "leased", "job": leased, "identity": identity, "diary": diary}


def _outcome_response(database: Any, diary_id: str, outcome: dict[str, Any]) -> dict[str, Any]:
    state = outcome["state"]
    if state == "succeeded":
        return {
            "accepted": outcome["accepted"],
            "rejected": outcome["rejected"],
            "rows": outcome["rows"],
            "extracted_count": outcome["extracted_count"],
        }
    if state == "stable_failure":
        raise _failure_exception(
            database,
            diary_id,
            {"code": outcome["code"], "message": outcome["message"]},
            outcome.get("current_version"),
        )
    if state == "model_failure":
        raise HTTPException(status_code=502, detail=outcome["message"])
    if state == "internal_error":
        raise HTTPException(status_code=500, detail=outcome["message"])
    # lease_lost：另一次执行/清除已接管，本次结果不得写入。
    stored_code = outcome.get("stored_code")
    if stored_code in STABLE_EXTRACT_CODES:
        raise _failure_exception(
            database, diary_id, {"code": stored_code, "message": STABLE_EXTRACT_MESSAGES[stored_code]}
        )
    raise HTTPException(
        status_code=409,
        detail=_detail("version_conflict", "拆解已被新的执行替代，请刷新后重试"),
    )


def ensure_diary_extract_retryable(database: Any, job: dict[str, Any]) -> None:
    """通用重试也必须遵守冻结来源和稳定终态；调用方持有写事务。"""
    identity = _stored_identity(job)
    if identity is None:
        raise HTTPException(500, detail=_detail("internal_error", RETRY_MESSAGE))
    error = _stored_error(job)
    if job.get("error_code") in STABLE_EXTRACT_CODES or (error and error["code"] in STABLE_EXTRACT_CODES):
        raise HTTPException(409, detail="来源已不可用，请刷新日记")
    diary, _current = _current_source(database, job["input_ref"], identity)
    if diary is None:
        raise HTTPException(409, detail="来源已更新或撤回，请刷新日记")


def diary_extract_handler(database: Any):
    """已注册 worker handler：与路由共用执行函数，崩溃后可恢复过期租约。"""

    def handle(job: dict[str, Any]) -> dict[str, Any]:
        run_diary_extract_job(database, job)
        # 业务写入与 finish_job(succeeded/failed) 已在执行函数内同事务提交；
        # 这里返回空结果，worker 的后续 finish_job 因租约已释放而成为 no-op。
        return {}

    return handle


def run_diary_extract_job(database: Any, job: dict[str, Any]) -> None:
    """worker 入口：读取来源、锁外调模型，发布/终态由执行函数在同一事务完成。"""
    try:
        _run_diary_extract_job(database, job)
    except Exception:  # noqa: BLE001 - 未知异常保持可重试，不能抛给 worker 当永久失败
        logger.warning("日记拆解任务执行失败 job_id=%s", job.get("id"))
        _finish_retryable(
            database, job, _stored_identity(job), "internal_error", RETRY_MESSAGE
        )


def _run_diary_extract_job(database: Any, job: dict[str, Any]) -> None:
    identity = _stored_identity(job)
    diary_id = job.get("input_ref")
    if identity is None or not isinstance(diary_id, str):
        _finish_retryable(database, job, identity, "internal_error", RETRY_MESSAGE)
        return
    with database.read_snapshot():
        if not database.job_lease_is_current(job):
            return
        diary, _current = _current_source(database, diary_id, identity)
        code = _source_failure_code(database, diary_id) if diary is None else None
    if code is not None:
        _finish_stable(database, job, identity, code)
        return
    if job["attempts"] > job["max_attempts"]:
        _finish_retryable(database, job, identity, "provider_unavailable", RETRY_MESSAGE)
        return
    _execute_extract(database, lease=job, identity=identity, diary=diary)


def require_session(
    request: Request,
    pensieve_session: str | None = Cookie(default=None, alias=COOKIE_NAME),
) -> str:
    database = request.app.state.db
    if not pensieve_session or not database.get_session(pensieve_session):
        raise HTTPException(status_code=401, detail="未登录")
    return pensieve_session


def _validated_date(value: str) -> str:
    if not DATE_RE.match(value):
        raise HTTPException(status_code=400, detail="diary_date 需是 YYYY-MM-DD")
    try:
        date_type.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"日期不存在：{value}") from exc
    return value


def _llm_config() -> tuple[str, str, str]:
    base_url = os.environ.get("PENSIEVE_LLM_BASE_URL") or os.environ.get("LLM_BASE_URL")
    api_key = os.environ.get("PENSIEVE_LLM_API_KEY") or os.environ.get("LLM_API_KEY")
    model = (
        os.environ.get("PENSIEVE_LLM_MODEL")
        or os.environ.get("LLM_MODEL")
        or "glm-5.3-flash"
    )
    if not base_url or not api_key:
        raise RuntimeError("未配置 LLM 密钥，无法拆解日记")
    return base_url, api_key, model


def extract_scenarios(
    content: str,
    diary_date: str,
    existing_goals: list[str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """调 LLM 把日记拆成候选 schema v2 行；返回 (合法行, 校验失败数)。

    existing_goals 是该日记此前已拆出的场景目标，注入提示词避免重复提取。"""
    base_url, api_key, model = _llm_config()
    prompt_text = EXTRACT_PROMPT.format(
        diary_date=diary_date, max_scenarios=MAX_SCENARIOS
    )
    if existing_goals:
        listing = "\n".join(f"- {goal}" for goal in existing_goals)
        prompt_text += (
            "\n\n【这篇日记此前已拆解过的场景】不要重复提取这些事件"
            "（除非日记补充了它们的新细节），请找日记里其余的决策点：\n"
            + listing
        )
    from ..agent_runtime import adapt_extract_payload, post_json_respecting_offline
    from ..extract_personal import resolve_extract_timeout

    payload = adapt_extract_payload(
        {
            "model": model,
            "temperature": 0.4,
            "messages": [
                {"role": "system", "content": "你只输出合法 JSON，不要解释。"},
                {"role": "user", "content": f"{prompt_text}\n\n【日记原文】\n{content}"},
            ],
        }
    )
    response = post_json_respecting_offline(
        base_url.rstrip("/") + "/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json_body=payload,
        timeout=resolve_extract_timeout(),
        httpx_mod=httpx,
    )
    response.raise_for_status()
    body = response.json()
    items = extract_json_array(body["choices"][0]["message"]["content"])
    rows: list[dict[str, Any]] = []
    rejected = 0
    for item in items:
        if not isinstance(item, dict):
            rejected += 1
            continue
        row = dict(item)
        # 身份与流程字段一律覆写，不信任模型输出。
        row["schema_version"] = 2
        row["source"] = "reconstructed"
        row["reviewed"] = False
        row["label_version"] = "v1"
        row["id"] = f"dia-{uuid.uuid4().hex[:12]}"
        row["group_id"] = f"dia-{diary_date}"
        row.setdefault("observed_at", f"{diary_date}T12:00:00+08:00")
        try:
            validate_row(row)
        except SchemaError:
            rejected += 1
            continue
        rows.append(row)
    return rows, rejected


@router.get("/api/diaries")
def list_diaries(request: Request, _: str = Depends(require_session)) -> dict[str, Any]:
    return {"diaries": request.app.state.db.list_diaries()}


@router.get("/api/diaries/{diary_id}")
def get_diary(diary_id: str, request: Request, _: str = Depends(require_session)) -> dict[str, Any]:
    diary = request.app.state.db.get_diary(diary_id)
    if not diary:
        raise HTTPException(status_code=404, detail="日记不存在")
    return diary


@router.post("/api/diaries", status_code=201)
def create_diary(
    body: DiaryBody, request: Request, _: str = Depends(require_session)
) -> dict[str, Any]:
    _validated_date(body.diary_date)
    try:
        return request.app.state.db.insert_diary(body.diary_date, body.content)
    except SchemaError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.put("/api/diaries/{diary_id}")
def update_diary(
    diary_id: str,
    body: DiaryUpdateBody,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    database = request.app.state.db
    # CAS 检查与写入必须在同一事务（同一把 RLock）内：T13 回修 F2 的
    # 检查-写入竞态就是“检查后、写入前”另一请求先提交造成的。
    with database.transaction():
        current = current_entity_version(database, "diary", diary_id)
        if body.expected_version is None:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "version_required",
                    "message": "PUT /api/diaries/{id} 需要 expected_version，请升级客户端或改用 /capture",
                    "current_version": current,
                },
            )
        if body.expected_version != current:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "version_conflict",
                    "message": "日记已被其它设备更新，请刷新后再试",
                    "current_version": current,
                },
            )
        diary = database.update_diary(diary_id, body.content)
        if not diary:
            raise HTTPException(status_code=404, detail="日记不存在")
        # 每次 PUT 都冻结快照。原来这里有 `if database.list_revisions(...)` 的守卫，
        # 但 create_diary 不建 revision、migrate_legacy_diaries 又是手动运维脚本，
        # 于是新建日记的守卫恒为假 —— 正文被静默覆盖且审计链永远为空。
        # create_revision 对连续相同正文会复用最近 revision，不会产生重复版本。
        #
        # 例外：已撤回的日记不再建版本。create_revision 内部会
        # `UPDATE diaries SET withdrawn=0` 并触发 mark_source_stale，
        # 对撤回日记再调一次等于静默撤销用户的撤回动作。
        if not database.is_withdrawn(diary_id):
            database.create_revision(
                diary_id,
                body.content,
                template_version="legacy_unstructured",
                template_date=diary["diary_date"],
            )
        database.save_draft(diary_id, body.content)
        # 冻结修订与草稿可能推进版本，返回整个事务完成后的身份。
        return database.get_diary(diary_id)


@router.delete("/api/diaries/{diary_id}")
def delete_diary(
    diary_id: str,
    request: Request,
    expected_version: int | None = None,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    database = request.app.state.db
    # 检查、版本比对与 purge 同一事务：陈旧 DELETE 不得在检查后落库（F2）。
    with database.transaction():
        if not database.get_diary(diary_id):
            raise HTTPException(status_code=404, detail="日记不存在")
        current = current_entity_version(database, "diary", diary_id)
        if expected_version is None:
            raise HTTPException(
                status_code=400,
                detail={"code": "version_required", "message": "删除需要 expected_version",
                        "current_version": current},
            )
        if expected_version != current:
            raise HTTPException(
                status_code=409,
                detail={"code": "version_conflict", "message": "日记已被其它设备更新，请刷新后再试",
                        "current_version": current},
            )
        database.purge_source(diary_id)
    return {"ok": True}


@router.post(
    "/api/diaries/{diary_id}/extract",
    response_model=dict[str, Any],
    responses={202: {"model": ExtractPending, "description": "任务正在执行，使用同键重放结果"}},
)
def extract_diary(
    diary_id: str,
    request: Request,
    body: ExtractBody | None = None,
    _: str = Depends(require_session),
) -> Any:
    database = request.app.state.db
    expected = body.expected_version if body is not None else None
    client_key = body.idempotency_key if body is not None else None
    if client_key is None:
        # 无键旧路径：响应形状与错误优先级完全保留（不创建任务、不去重）。
        return _extract_unkeyed(database, diary_id, expected)
    claim = _claim_extract(database, diary_id, expected, client_key)
    if claim["state"] == "running":
        job = claim["job"]
        # 活跃租约不重复调模型；客户端用既有 GET /api/jobs/{id} 轮询，不把 202 当完成。
        return JSONResponse(status_code=202, content={"job_id": job["id"], "status": "running"})
    if claim["state"] == "replay_success":
        return _replay_success(database, claim["job"])
    if claim["state"] == "replay_failure":
        raise _failure_exception(
            database, diary_id, claim["error"], claim.get("current_version")
        )
    if claim["state"] != "leased":
        return _outcome_response(database, diary_id, claim)
    outcome = _execute_extract(
        database,
        lease=claim["job"],
        identity=claim["identity"],
        diary=claim["diary"],
    )
    return _outcome_response(database, diary_id, outcome)


def _extract_unkeyed(
    database: Any, diary_id: str, expected: int | None
) -> dict[str, Any]:
    """旧同步拆解（无任务键）：T13 的版本/来源围栏与错误形状原样保留。"""
    # 正文与版本必须来自同一读快照，否则「旧正文 + 新版本」会让围栏放行旧来源。
    with database.read_snapshot():
        diary = database.get_diary(diary_id)
        current = current_entity_version(database, "diary", diary_id)
    if not diary:
        raise HTTPException(status_code=404, detail="日记不存在")
    # 无效请求不进入模型调用：缺版本 / 陈旧版本 / 已撤回都在这里失败。
    if expected is None:
        raise HTTPException(
            status_code=400,
            detail=_detail(
                "version_required",
                "拆解需要 expected_version（GET 返回的日记 version），请升级客户端",
                current,
            ),
        )
    if expected != current:
        raise HTTPException(
            status_code=409,
            detail=_detail(
                "version_conflict", "日记已被其它设备更新，请刷新后再拆解", current
            ),
        )
    if database.is_withdrawn(diary_id):
        raise HTTPException(
            status_code=409,
            detail=_detail("source_withdrawn", "日记已撤回，不能再拆解"),
        )
    try:
        existing = [
            item["current_goal"]
            for item in diary.get("extracted_rows", [])
            if item.get("current_goal")
        ]
        # 耗时模型处理保持在数据库写事务之外（不在锁内跑 LLM）。
        rows, rejected = extract_scenarios(
            diary["content"], diary["diary_date"], existing
        )
    except RuntimeError as exc:
        # 刻意保留原文：这些是面向用户的配置类提示（如「未配置 LLM 密钥」）
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - 归一化后上报，细节只进服务端日志
        logger.exception("日记拆解失败 diary_id=%s", diary_id)
        raise HTTPException(status_code=502, detail="拆解失败，请稍后重试") from exc
    accepted: list[dict[str, Any]] = []
    # 逐行写入 + set_diary_extracted + record_generation 必须是一个整体：
    # 否则中途异常会留下「行已入库但没记账 / 状态没更新」的半成品。
    # 发布前在同一业务事务内重新核对版本与来源（存在/未撤回）：模型运行期间
    # 被修改、撤回或删除的旧结果必须整批拒绝，不能把没处理过的新正文标成已抽取。
    with database.transaction():
        fresh = database.get_diary(diary_id)
        if not fresh:
            raise HTTPException(
                status_code=409,
                detail=_detail("source_missing", "日记已被删除，拆解结果未写入"),
            )
        if database.is_withdrawn(diary_id):
            raise HTTPException(
                status_code=409,
                detail=_detail("source_withdrawn", "日记已撤回，拆解结果未写入"),
            )
        published_version = current_entity_version(database, "diary", diary_id)
        if published_version != expected or fresh.get("content") != diary["content"]:
            raise HTTPException(
                status_code=409,
                detail=_detail(
                    "version_conflict",
                    "拆解期间日记已更新，本次结果未写入，请刷新后重试",
                    published_version,
                ),
            )
        for row in rows[:MAX_SCENARIOS]:
            try:
                database.insert_if_absent(row)
                accepted.append(row)
            except SchemaError:
                rejected += 1
        database.set_diary_extracted(diary_id)
        database.record_generation(
            method="diary_extract",
            workflow=None,
            requested=MAX_SCENARIOS,
            accepted=len(accepted),
            rejected=rejected,
            detail={"diary_id": diary_id, "diary_date": diary["diary_date"]},
        )
    return {
        "accepted": len(accepted),
        "rejected": rejected,
        "rows": accepted,
        "extracted_count": database.count_diary_records(diary["diary_date"]),
    }


module = PensieveModule(name="diary", routers=[router])
