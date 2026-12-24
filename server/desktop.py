"""Private loopback service owned by the desktop application's main process."""

from __future__ import annotations

from datetime import datetime, timezone
import hmac
import json
import os
from pathlib import Path
import posixpath
import secrets
import socket
import sys
import threading
from typing import Any
from urllib.parse import unquote

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .auth import COOKIE_NAME

AGENT_API_PREFIX = "/api/agent/v1/"


def _is_agent_api_path(raw_path: str) -> bool:
    decoded = unquote(raw_path)
    if not decoded.startswith(AGENT_API_PREFIX):
        return False
    normalized = posixpath.normpath(decoded)
    return normalized == AGENT_API_PREFIX.rstrip("/") or normalized.startswith(AGENT_API_PREFIX)


def _agent_endpoint_file(database: object) -> Path | None:
    data_dir = os.environ.get("PENSIEVE_DATA_DIR")
    if data_dir:
        return Path(data_dir) / "agent-endpoint.json"
    db_path = getattr(database, "path", None)
    if db_path is None:
        return None
    return Path(db_path).resolve().parent / "agent-endpoint.json"


def _write_agent_endpoint(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
        except Exception:
            raise
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _remove_agent_endpoint(path: Path, expected_pid: int) -> None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if int(data.get("pid", -1)) != expected_pid:
            return
    except (OSError, ValueError, TypeError):
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


class DesktopApp:
    def __init__(self, app: ASGIApp, token: str, session_token: str):
        self.app = app
        self.token = token.encode("ascii")
        self.cookie = f"{COOKIE_NAME}={session_token}".encode("ascii")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        path = str(scope.get("path") or "")
        # 外部 Agent 接口仅允许走独立的 Bearer Token 鉴权：严禁注入桌面内部会话 Cookie，
        # 也物理阻断其访问内部管理接口（例如 /api/backup、/api/agent-tokens 等）。
        if _is_agent_api_path(path):
            sanitized_headers = [
                (key, value)
                for key, value in scope["headers"]
                if key not in {b"cookie", b"x-pensieve-desktop-token"}
            ]
            await self.app({**scope, "headers": sanitized_headers}, receive, send)
            return
        tokens = [value for key, value in scope["headers"] if key == b"x-pensieve-desktop-token"]
        if len(tokens) != 1 or not hmac.compare_digest(tokens[0], self.token):
            await JSONResponse({"detail": "桌面请求未授权"}, status_code=403)(scope, receive, send)
            return
        if path.rstrip("/") in {"/api/login", "/api/logout"}:
            await JSONResponse({"detail": "本地工作区无需登录或退出"}, status_code=403)(scope, receive, send)
            return
        headers = [(key, value) for key, value in scope["headers"]
                   if key not in {b"cookie", b"x-pensieve-desktop-token"}]
        await self.app({**scope, "headers": [*headers, (b"cookie", self.cookie)]}, receive, send)


def _watch_parent(server) -> None:
    # Unbuffered reads avoid holding Python's stdin lock during interpreter shutdown.
    pending = b""
    try:
        while chunk := os.read(sys.stdin.fileno(), 1024):
            pending += chunk
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                if line.strip() == b"stop":
                    return
    except OSError:
        pass
    finally:
        server.should_exit = True


def _run_startup_lite_sync(app: Any, database: Any) -> dict[str, Any]:
    """执行启动静默副库同步，将错误与未解决冲突均写入 stderr 提示并挂载至 app.state。"""
    from .lite_sync import count_open_lite_sync_conflicts, sync_lite_stores_to_db

    sync_summary = sync_lite_stores_to_db(database)
    sync_errors = sync_summary.get("errors") or []
    new_conflicts = sync_summary.get("conflicts") or []
    open_conflicts = count_open_lite_sync_conflicts(database)
    app.state.lite_sync_startup = {
        "summary": sync_summary,
        "new_conflicts": list(new_conflicts),
        "open_conflicts": open_conflicts,
    }
    if sync_errors:
        print(
            f"Lite store startup sync completed with {len(sync_errors)} error(s)",
            file=sys.stderr,
            flush=True,
        )
    if new_conflicts or open_conflicts:
        print(
            f"Lite store startup sync has {len(new_conflicts)} new conflict(s) and {open_conflicts} open conflict(s)",
            file=sys.stderr,
            flush=True,
        )
    return sync_summary


def main() -> None:
    database = None
    session_token = None
    endpoint_file: Path | None = None
    pid = os.getpid()
    try:
        # Set credentials before importing the existing singleton application.
        os.environ["PENSIEVE_AUTH_PASSWORD"] = secrets.token_urlsafe(32)
        from .main import app
        from .mcp_registry import get_mcp_manifest_version
        import uvicorn

        database = app.state.db
        if os.environ.get("PENSIEVE_AUTO_SYNC_LITE", "1").strip() != "0":
            try:
                _run_startup_lite_sync(app, database)
            except Exception as sync_err:
                print(f"Lite store startup sync skipped ({type(sync_err).__name__})", file=sys.stderr, flush=True)
        token = secrets.token_urlsafe(32)
        # The private session is process-owned and removed at shutdown.
        session_token = database.create_session(ttl_days=36500)["token"]
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            port = int(listener.getsockname()[1])
            endpoint_file = _agent_endpoint_file(database)
            if endpoint_file is not None:
                endpoint_payload = {
                    "host": "127.0.0.1",
                    "port": port,
                    "pid": pid,
                    "mode": "desktop",
                    "manifest_version": get_mcp_manifest_version(),
                    "started_at": datetime.now(timezone.utc).isoformat(),
                }
                _write_agent_endpoint(endpoint_file, endpoint_payload)
                app.state.agent_endpoint = {
                    "host": "127.0.0.1",
                    "port": port,
                    "mode": "desktop",
                    "endpoint_file": str(endpoint_file),
                }
            server = uvicorn.Server(uvicorn.Config(
                DesktopApp(app, token, session_token),
                host="127.0.0.1", port=0, loop="asyncio", http="h11", ws="none",
                lifespan="on", proxy_headers=False, access_log=False,
                log_level="warning", timeout_graceful_shutdown=5,
            ))
            print(json.dumps({"port": port, "token": token}), flush=True)
            threading.Thread(target=_watch_parent, args=(server,), daemon=True).start()
            server.run(sockets=[listener])
    except Exception as error:
        print(f"Desktop service failed ({type(error).__name__})", file=sys.stderr, flush=True)
        raise SystemExit(1) from None
    finally:
        if endpoint_file is not None:
            _remove_agent_endpoint(endpoint_file, pid)
        if database is not None:
            try:
                # Keep the parent alive until Pi exits, or Electron kills the whole process tree.
                app.state.job_worker.stop(timeout=None)
                if session_token is not None:
                    database.delete_session(session_token)
            finally:
                database.close()


if __name__ == "__main__":
    main()
