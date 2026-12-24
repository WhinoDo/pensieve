"""Single-user password auth with cookie sessions and login rate limit."""

from __future__ import annotations

import hmac
import os
import threading
import time
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path

from fastapi import Cookie, HTTPException, Request, Response

COOKIE_NAME = "pensieve_session"


def require_session(
    request: Request,
    pensieve_session: str | None = Cookie(default=None, alias=COOKIE_NAME),
) -> str:
    """应用级 Cookie 会话校验依赖，供全部受保护插件路由复用。"""
    database = request.app.state.db
    if not pensieve_session or not database.get_session(pensieve_session):
        raise HTTPException(status_code=401, detail="未登录")
    return pensieve_session


class AuthConfig:
    def __init__(self, password: str | None = None, password_file: str | None = None):
        secret = password
        if not secret and password_file:
            path = Path(password_file)
            if path.exists():
                secret = path.read_text(encoding="utf-8").strip()
        if not secret:
            secret = os.environ.get("PENSIEVE_AUTH_PASSWORD")
        if not secret and os.environ.get("PENSIEVE_AUTH_PASSWORD_FILE"):
            path = Path(os.environ["PENSIEVE_AUTH_PASSWORD_FILE"])
            if path.exists():
                secret = path.read_text(encoding="utf-8").strip()
        self.password = secret or ""

    @property
    def ready(self) -> bool:
        return bool(self.password)


class LoginRateLimit:
    """进程内滑动窗口限流。

    计数只存于本进程内存：多 worker / 多实例部署时实际限额会按实例数
    放大。如需严格限制，请单进程部署，或把计数挪到共享存储（DB/Redis）。
    """

    def __init__(self, max_attempts: int = 10, window_seconds: int = 60):
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            # 先清理本 key 的过期项（复用原有行为）
            bucket = self._hits[key]
            while bucket and now - bucket[0] > self.window_seconds:
                bucket.popleft()
            if len(bucket) >= self.max_attempts:
                raise HTTPException(status_code=429, detail="登录尝试过于频繁，请稍后再试")
            bucket.append(now)
            # 顺带回收全局已过期的空桶，避免攻击者用海量来源 IP 撑爆内存
            stale = [k for k, q in self._hits.items() if not q or now - q[-1] > self.window_seconds]
            for k in stale:
                if k != key:
                    self._hits.pop(k, None)

    def success(self, key: str) -> None:
        """登录成功后清空该来源的桶：成功登录不应消耗尝试预算。"""
        with self._lock:
            self._hits.pop(key, None)


def verify_password(expected: str, provided: str) -> bool:
    return hmac.compare_digest(expected.encode("utf-8"), provided.encode("utf-8"))


def _trusted_proxies() -> set[str]:
    """可信反向代理的直连 peer 白名单。

    默认空——即完全不信任 X-Real-IP / X-Forwarded-For。只有当直连来源
    （request.client.host，即真正建立 TCP 连接的对端）在此列表中时，
    才认为这些头由可信代理写入。部署在 nginx 后请显式设置，例如
    PENSIEVE_TRUSTED_PROXIES=127.0.0.1,10.0.0.1（注意：nginx 必须覆写
    X-Real-IP，而不是透传客户端自带的同名头）。
    """
    raw = os.environ.get("PENSIEVE_TRUSTED_PROXIES", "")
    return {part.strip() for part in raw.split(",") if part.strip()}


def peer_is_trusted_proxy(request: Request) -> bool:
    allowed = _trusted_proxies()
    if not allowed:
        return False
    peer = request.client.host if request.client else None
    return bool(peer) and peer in allowed


def client_key(request: Request) -> str:
    """限流用的客户端标识。

    X-Real-IP / X-Forwarded-For 完全由客户端可控：若服务可被直连（或代理
    透传同名头），攻击者每次轮换该头即可让每次尝试落入不同限流桶，
    彻底绕过暴力破解防护。因此仅在直连 peer 属于可信代理时才采信这些头，
    否则回退到不可伪造的 request.client.host。
    """
    if peer_is_trusted_proxy(request):
        real_ip = request.headers.get("x-real-ip")
        if real_ip:
            return real_ip.strip()
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[-1].strip()
    if request.client:
        return request.client.host
    return "unknown"


def set_session_cookie(response: Response, token: str, expires_at: str, secure: bool = True) -> None:
    # cookie 生命周期跟随服务端会话的真实过期时间，避免两者悄然分叉
    try:
        max_age = max(0, int(datetime.fromisoformat(expires_at).timestamp() - time.time()))
    except (TypeError, ValueError):
        max_age = 30 * 24 * 3600
    response.set_cookie(
        COOKIE_NAME,
        token,
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
        max_age=max_age,
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")
