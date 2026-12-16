"""Private loopback service owned by the desktop application's main process."""

from __future__ import annotations

import hmac
import json
import os
import secrets
import socket
import sys
import threading

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .auth import COOKIE_NAME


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
        tokens = [value for key, value in scope["headers"] if key == b"x-pensieve-desktop-token"]
        if len(tokens) != 1 or not hmac.compare_digest(tokens[0], self.token):
            await JSONResponse({"detail": "桌面请求未授权"}, status_code=403)(scope, receive, send)
            return
        if scope["path"].rstrip("/") in {"/api/login", "/api/logout"}:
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


def main() -> None:
    database = None
    session_token = None
    try:
        # Set credentials before importing the existing singleton application.
        os.environ["PENSIEVE_AUTH_PASSWORD"] = secrets.token_urlsafe(32)
        from .main import app
        import uvicorn

        database = app.state.db
        token = secrets.token_urlsafe(32)
        # The private session is process-owned and removed at shutdown.
        session_token = database.create_session(ttl_days=36500)["token"]
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            server = uvicorn.Server(uvicorn.Config(
                DesktopApp(app, token, session_token),
                host="127.0.0.1", port=0, loop="asyncio", http="h11", ws="none",
                lifespan="on", proxy_headers=False, access_log=False,
                log_level="warning", timeout_graceful_shutdown=5,
            ))
            print(json.dumps({"port": listener.getsockname()[1], "token": token}), flush=True)
            threading.Thread(target=_watch_parent, args=(server,), daemon=True).start()
            server.run(sockets=[listener])
    except Exception as error:
        print(f"Desktop service failed ({type(error).__name__})", file=sys.stderr, flush=True)
        raise SystemExit(1) from None
    finally:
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
