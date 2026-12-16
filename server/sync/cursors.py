"""不透明读游标的签发与校验（T14）。

- 只用标准库：HMAC-SHA256 + 随机私钥 + canonical JSON + base64url。
- 私钥存在 **runtime** 表 ``sync_read_keys``：正常重启（同一数据库文件）稳定，
  不进入完整备份；恢复时清理运行时表，因此旧 cursor 在 restore 后明确失效。
- 游标绑定 ``server_id + owner_id + epoch``，变化窗口游标另绑定固定 upper。
  客户端不能拼 ``c-<H>``、解析或跨 owner/snapshot 借用：校验失败就是
  ``cursor_expired``/``epoch_changed``，绝不静默换基。
- 不新增“每 cursor 一行会话表”：游标是自包含的限长串。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
from datetime import datetime, timezone
from typing import Any

from .repository import SyncProtocolError
from .schema import canonical_json

KEY_ID = "read-v1"
CURSOR_PREFIX = "c1"
MAX_CURSOR_LENGTH = 4096
_SIGNATURE_BYTES = 18
# base64url 段只允许 ASCII 子集：不可信游标里的非 ASCII 字符必须在
# 签名比较之前被拒绝，不能让它以 UnicodeEncodeError/TypeError 逃成 500。
_B64URL_SEGMENT = re.compile(r"^[A-Za-z0-9_-]+$")


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_key(db: Any) -> bytes:
    """读取（首次生成）本地签名私钥；正常重启不轮换。"""
    with db._lock:
        row = db._conn.execute(
            "SELECT secret FROM sync_read_keys WHERE key_id=?", (KEY_ID,)
        ).fetchone()
        if row is not None and row["secret"]:
            return bytes.fromhex(row["secret"])
        secret = secrets.token_hex(32)
        now = _now_iso()
        with db.transaction():
            db._conn.execute(
                "INSERT OR IGNORE INTO sync_read_keys(key_id, secret, created_at, updated_at)"
                " VALUES (?,?,?,?)",
                (KEY_ID, secret, now, now),
            )
        row = db._conn.execute(
            "SELECT secret FROM sync_read_keys WHERE key_id=?", (KEY_ID,)
        ).fetchone()
        if row is None:  # pragma: no cover - 表存在且刚插入，防御性分支
            raise SyncProtocolError("internal_error", "无法初始化读游标签名密钥", retryable=True)
        return bytes.fromhex(row["secret"])


def _sign(secret: bytes, body: str) -> str:
    digest = hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest()
    return _b64url(digest[:_SIGNATURE_BYTES])


def _is_positive_int(value: Any) -> bool:
    return type(value) is int and value >= 0


def _assert_payload(kind: str, payload: dict[str, Any]) -> None:
    """校验解码后的字段类型：签名有效也不能让错类型进编排层。

    changes 游标有两种：固定窗口游标（带 ``upper``）与终页检查点
    （``cp=true``，请求时才固定新 upper）。snap 游标绑定快照位置。
    """
    if kind == "changes":
        if not _is_positive_int(payload.get("after")):
            raise SyncProtocolError("cursor_expired", "同步游标缺少有效位置，请重建快照", retryable=True)
        if not _is_positive_int(payload.get("floor") or 0):
            raise SyncProtocolError("cursor_expired", "同步游标下限无效，请重建快照", retryable=True)
        if payload.get("cp"):
            if payload.get("upper") is not None:
                raise SyncProtocolError("cursor_expired", "检查点不能预先固定上界，请重建快照", retryable=True)
        elif not _is_positive_int(payload.get("upper")):
            raise SyncProtocolError("cursor_expired", "同步游标窗口上界无效，请重建快照", retryable=True)
        return
    if kind == "snap":
        if "phase" in payload:
            # 稀疏固定逻辑视图的键集游标：phase 必须严格是两相位之一，身份按
            # 真实 type/id 长度校验；不能同时携带旧 position（两种格式互斥，
            # 不能把旧物化游标静默解释成新格式）。
            if payload.get("phase") not in ("active", "deleted"):
                raise SyncProtocolError(
                    "cursor_expired", "快照游标相位无效，请重建快照", retryable=True
                )
            if "position" in payload:
                raise SyncProtocolError(
                    "cursor_expired", "快照游标混用了两种格式，请重建快照", retryable=True
                )
            entity_type = payload.get("type")
            entity_id = payload.get("id")
            if (
                not isinstance(entity_type, str)
                or not entity_type
                or len(entity_type) > 64
            ):
                raise SyncProtocolError(
                    "cursor_expired", "快照游标实体类型无效，请重建快照", retryable=True
                )
            if (
                not isinstance(entity_id, str)
                or not entity_id
                or len(entity_id) > 256
            ):
                raise SyncProtocolError(
                    "cursor_expired", "快照游标实体 ID 无效，请重建快照", retryable=True
                )
            if not _is_positive_int(payload.get("h")):
                raise SyncProtocolError(
                    "cursor_expired", "快照游标缺少有效水位，请重建快照", retryable=True
                )
            return
        if not _is_positive_int(payload.get("position")):
            raise SyncProtocolError("cursor_expired", "快照游标缺少有效位置，请重建快照", retryable=True)
        if "type" in payload or "id" in payload:
            raise SyncProtocolError(
                "cursor_expired", "物化快照游标携带了不支持的字段，请重建快照", retryable=True
            )
        return


def mint(db: Any, kind: str, **payload: Any) -> str:
    """签发绑定 server/owner/epoch 的不透明游标。"""
    secret = read_key(db)
    from .repository import SyncRepository

    subject = SyncRepository(db).subject()
    body = _b64url(
        canonical_json(
            {"k": kind, "s": subject["server_id"], "o": subject["owner_id"],
             "e": subject["epoch"], **payload}
        ).encode("utf-8")
    )
    return f"{CURSOR_PREFIX}.{body}.{_sign(secret, body)}"


def verify(db: Any, token: str, *, kind: str) -> dict[str, Any]:
    """校验游标：签名、长度、server/owner/epoch 与类型。"""
    if not isinstance(token, str) or not token:
        raise SyncProtocolError("invalid_request", "缺少同步游标")
    if len(token) > MAX_CURSOR_LENGTH:
        raise SyncProtocolError("invalid_request", "同步游标过长")
    parts = token.split(".")
    if (
        len(parts) != 3
        or parts[0] != CURSOR_PREFIX
        or not _B64URL_SEGMENT.match(parts[1])
        or not _B64URL_SEGMENT.match(parts[2])
    ):
        # 非 ASCII/非法字符段同样落在这里：结构化 cursor_expired，
        # 不允许 UnicodeEncodeError/TypeError 穿透成 500。
        raise SyncProtocolError("cursor_expired", "无法识别的同步游标，请重建快照", retryable=True)
    try:
        secret = read_key(db)
    except SyncProtocolError:
        raise
    except Exception:  # 表缺失（尚未迁移）也不能把旧游标当有效
        raise SyncProtocolError("cursor_expired", "读游标签名密钥不可用，请重建快照", retryable=True)
    if not hmac.compare_digest(_sign(secret, parts[1]), parts[2]):
        # 恢复清空 runtime key 后旧游标就落在这里：明确失效，不静默换基。
        raise SyncProtocolError("cursor_expired", "同步游标已失效，请重建快照", retryable=True)
    try:
        payload = json.loads(_unb64url(parts[1]).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise SyncProtocolError("cursor_expired", "无法解析的同步游标，请重建快照", retryable=True)
    if not isinstance(payload, dict) or payload.get("k") != kind:
        raise SyncProtocolError("cursor_expired", "同步游标类型不匹配，请重建快照", retryable=True)
    _assert_payload(kind, payload)
    from .repository import SyncRepository

    subject = SyncRepository(db).subject()
    if payload.get("e") != subject["epoch"]:
        raise SyncProtocolError(
            "epoch_changed", "数据库世代已变化，请隔离未发送草稿并重建快照",
            current_state=subject["epoch"],
        )
    if payload.get("s") != subject["server_id"] or payload.get("o") != subject["owner_id"]:
        raise SyncProtocolError("cursor_expired", "同步游标不属于当前服务端/主体，请重建快照", retryable=True)
    return payload
