"""已存操作结果的严格读取与无正文生命周期叠加；不执行业务写入。"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from jsonschema import Draft202012Validator

from .schema import canonical_json

_CONTRACT = json.loads(
    (Path(__file__).resolve().parents[1] / "contracts/android-sync-v1.openapi.json")
    .read_text(encoding="utf-8")
)
_RESULT = Draft202012Validator({
    "$ref": "#/components/schemas/OperationResult",
    "components": _CONTRACT["components"],
})
_REQUEST = Draft202012Validator({
    "$ref": "#/components/schemas/OperationsRequest",
    "components": _CONTRACT["components"],
})


def validate_request(value) -> None:
    """用随服务端发布的冻结信封校验 POST 请求（含 type↔payload 绑定）。"""
    error = next(iter(_REQUEST.iter_errors(value)), None)
    if error is not None:
        raise ValueError(error.message)


def request_hash(operation: dict) -> str:
    """``sha256(canonical_json(operation))``：与契约 fixture 同一口径。"""
    return hashlib.sha256(canonical_json(operation).encode("utf-8")).hexdigest()


def validate_result(value) -> None:
    """自检：本服务端构造的读写结果必须是完整的冻结结果形状。"""
    if not _RESULT.is_valid(value):
        raise ValueError("Invalid operation result")


def dependency_satisfied(row) -> bool:
    """依赖是否已有**完整的历史成功证明**。

    - ``state=applied``：包括 ``applied=false`` 的 client_entity_id ensure
      去重证明；它们证明历史写入已提交（或已由既有实体满足）；
    - purge 后的完整删除证明（``state=deleted`` + ``applied=1``）与读时失效
      叠加后的历史提交同样是“已提交过”；
    - 原拒绝（``receipt=null``）与旧三字段 proof 不是依赖成功，不得执行本 op。
    """
    if row["state"] not in {"applied", "deleted", "invalidated"}:
        return False
    if row["state"] != "applied" and not row["applied"]:
        return False
    try:
        result = stored_result(row)
    except (ValueError, TypeError, RecursionError):
        return False
    return result["receipt"] is not None


def stored_result(row) -> dict:
    """只接纳完整契约结果及一致的索引列；旧三字段证明不足以公开回执。"""
    result = json.loads(row["result_json"])
    if not _RESULT.is_valid(result):
        raise ValueError("Invalid stored operation result")
    if (result["op_id"] != row["op_id"] or result["state"] != row["state"]
            or not re.fullmatch(r"[0-9a-f]{64}", row["request_hash"])):
        raise ValueError("Inconsistent stored operation identity")
    receipt, error = result["receipt"], result["error"]
    if (result["state"] == "applied") != (error is None):
        raise ValueError("Inconsistent stored operation error")
    if result["state"] == "conflict" and error["code"] not in {"version_conflict", "generation_stale"}:
        raise ValueError("Inconsistent stored conflict error")
    if result["state"] in {"deleted", "invalidated"}:
        code = "entity_deleted" if result["state"] == "deleted" else "source_invalidated"
        if error["code"] != code:
            raise ValueError("Inconsistent stored lifecycle error")
    if receipt is None:
        if (row["applied"] or result["state"] == "applied"
                or row["entity_version"] is not None or row["committed_seq"] is not None):
            raise ValueError("Missing stored commit proof")
        return result
    expected = {
        "op_id": row["op_id"], "request_hash": row["request_hash"],
        "applied": bool(row["applied"]), "result_version": row["entity_version"],
        "committed_seq": row["committed_seq"],
        "entity_ref": {"entity_type": row["entity_type"], "entity_id": row["entity_id"]},
    }
    if any(receipt[key] != value for key, value in expected.items()):
        raise ValueError("Inconsistent stored commit proof")
    if receipt["deleted"] != (result["state"] == "deleted"):
        raise ValueError("Inconsistent stored deletion proof")
    if result["state"] in {"conflict", "rejected"}:
        raise ValueError("Rejection cannot contain a commit proof")
    return result


def with_lifecycle(result: dict, lifecycle: str) -> dict:
    """保留原提交证明；错误标识只由 op 与持久生命周期决定。"""
    deleted = lifecycle == "deleted"
    return {
        **result,
        "state": lifecycle,
        "receipt": {**result["receipt"], "deleted": deleted},
        "error": {
            "code": "entity_deleted" if deleted else "source_invalidated",
            "message": "操作目标已删除" if deleted else "操作来源已失效",
            "retryable": False,
            "request_id": hashlib.sha256(
                f"{result['op_id']}:{lifecycle}".encode()
            ).hexdigest(),
        },
    }


def purged_result(row) -> dict:
    """清除遗留正文而不破坏合法成功、ensure 或拒绝证明。"""
    try:
        result = stored_result(row)
    except (ValueError, TypeError, RecursionError):
        # shortcut: 遗留结果只保留列证明、GET 拒绝；可恢复完整来源后再迁移升级。
        proof = {"applied": bool(row["applied"])}
        if row["entity_version"] is not None:
            proof["result_version"] = row["entity_version"]
        if row["committed_seq"] is not None:
            proof["committed_seq"] = row["committed_seq"]
        return proof
    if result["receipt"] is not None and result["receipt"]["applied"]:
        result = with_lifecycle(result, "deleted")
        result["receipt"].update(revision_id=None, run_id=None)
    return result
