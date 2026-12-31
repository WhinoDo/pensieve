"""Reusable black-box backend conformance harness for Pensieve (Python & Rust parity).

Supports three execution modes selected via environment variables (or explicit arguments):
1. ``inprocess`` (default): Wraps FastAPI ``create_app(...)`` in ``TestClient`` using an
   isolated temporary SQLite database and stops ``app.state.job_worker`` cleanly.
2. ``binary`` (``PENSIEVE_BACKEND_BIN=/path/to/bin``): Spawns an external server binary on
   an ephemeral ``127.0.0.1`` TCP port with isolated ``PENSIEVE_DB`` / ``PENSIEVE_DATA_DIR``,
   polls ``/api/health``, exposes an ``httpx.Client``-compatible wrapper, and terminates the
   subprocess process group cleanly on teardown.
3. ``live_url`` (``PENSIEVE_BACKEND_URL=http://127.0.0.1:PORT``): Attaches an ``httpx.Client``
   to an already-running server URL without managing process lifecycle.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
import os
from pathlib import Path
import shlex
import signal
import socket
import subprocess
import time
from typing import Any, Literal

from fastapi.testclient import TestClient
import httpx

ConformanceMode = Literal["inprocess", "binary", "live_url"]

DEFAULT_CONFORMANCE_PASSWORD = "conformance-test-pw"
DEFAULT_STARTUP_TIMEOUT_SECONDS = 15.0
DEFAULT_REQUEST_TIMEOUT_SECONDS = 10.0


def allocate_ephemeral_port(host: str = "127.0.0.1") -> int:
    """Binds port 0 on ``host`` momentarily to reserve a free ephemeral TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def utf16_wire_span(
    full_text: str,
    cp_start: int,
    cp_end: int,
    suggestion_id: str = "sug-1",
) -> dict[str, Any]:
    """Builds a wire ``accepted_spans`` entry in UTF-16 code-unit coordinates."""
    if (
        isinstance(cp_start, bool)
        or isinstance(cp_end, bool)
        or not isinstance(cp_start, int)
        or not isinstance(cp_end, int)
    ):
        raise TypeError("cp_start and cp_end must be non-boolean integers")
    if not (0 <= cp_start <= cp_end <= len(full_text)):
        raise ValueError(
            f"code-point range [{cp_start}, {cp_end}) out of bounds for text of length {len(full_text)}"
        )
    utf16_start = len(full_text[:cp_start].encode("utf-16-le")) // 2
    utf16_end = len(full_text[:cp_end].encode("utf-16-le")) // 2
    return {
        "start": utf16_start,
        "end": utf16_end,
        "text": full_text[cp_start:cp_end],
        "suggestion_id": suggestion_id,
    }


@dataclass
class ConformanceBackend:
    """Uniform black-box HTTP client wrapper across in-process, binary, and live-URL backends."""

    mode: ConformanceMode
    client: httpx.Client | TestClient
    base_url: str
    auth_password: str
    work_dir: Path
    data_dir: Path
    db_path: Path
    process: subprocess.Popen[str] | None = None
    _app: Any = None
    _extra_clients: list[httpx.Client | TestClient] = field(default_factory=list)

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.client.get(url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.client.post(url, **kwargs)

    def put(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.client.put(url, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.client.delete(url, **kwargs)

    def patch(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.client.patch(url, **kwargs)

    def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        return self.client.request(method, url, **kwargs)

    @property
    def cookies(self) -> httpx.Cookies:
        return self.client.cookies

    @property
    def headers(self) -> httpx.Headers:
        return self.client.headers

    def login(self, password: str | None = None) -> httpx.Response:
        """Logs into ``/api/login`` and asserts HTTP 200."""
        secret = self.auth_password if password is None else password
        response = self.post("/api/login", json={"password": secret})
        assert response.status_code == 200, f"login failed ({response.status_code}): {response.text}"
        return response

    def unauthenticated_client(self) -> httpx.Client | TestClient:
        """Creates a sibling HTTP client with an empty cookie jar against the same backend."""
        if self.mode == "inprocess":
            # Instantiating TestClient without entering `with` reuses the running app state
            # without re-running lifespan hooks, while keeping an isolated cookie jar.
            sibling: httpx.Client | TestClient = TestClient(self._app)
        else:
            sibling = httpx.Client(
                base_url=self.base_url,
                timeout=DEFAULT_REQUEST_TIMEOUT_SECONDS,
                trust_env=False,
            )
        self._extra_clients.append(sibling)
        return sibling

    def close_extra_clients(self) -> None:
        while self._extra_clients:
            extra = self._extra_clients.pop()
            if isinstance(extra, httpx.Client) and not isinstance(extra, TestClient):
                extra.close()


def _resolve_mode(
    backend_bin: str | Path | None,
    backend_url: str | None,
) -> tuple[ConformanceMode, Path | None, str | None]:
    raw_bin = (
        str(backend_bin).strip()
        if backend_bin is not None
        else os.environ.get("PENSIEVE_BACKEND_BIN", "").strip()
    )
    if raw_bin:
        return "binary", Path(raw_bin), None
    raw_url = (
        backend_url.strip()
        if backend_url is not None
        else os.environ.get("PENSIEVE_BACKEND_URL", "").strip()
    )
    if raw_url:
        return "live_url", None, raw_url.rstrip("/")
    return "inprocess", None, None


def _build_isolated_subprocess_env(
    *,
    host: str,
    port: int,
    db_path: Path,
    data_dir: Path,
    work_dir: Path,
    auth_password: str,
) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PENSIEVE_", "PLUGIN_"))
    }

    plugin_data_dir = work_dir / "plugin-data"
    plugin_data_dir.mkdir(parents=True, exist_ok=True)

    env.update(
        {
            "PENSIEVE_HOST": host,
            "PENSIEVE_PORT": str(port),
            "PENSIEVE_DB": str(db_path),
            "PENSIEVE_DATA_DIR": str(data_dir),
            "PENSIEVE_AUTH_PASSWORD": auth_password,
            "PENSIEVE_LITE_REGISTRY_PATH": str(work_dir / "lite-stores.json"),
            "PENSIEVE_PLUGIN_DATA": str(plugin_data_dir),
            "PENSIEVE_SMOKE_TEST": "1",
        }
    )
    return env


def _wait_for_health(
    base_url: str,
    *,
    timeout_seconds: float,
    process: subprocess.Popen[str] | None = None,
    log_path: Path | None = None,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    last_error = "no response yet"
    health_url = f"{base_url}/api/health"

    with httpx.Client(timeout=1.0, trust_env=False) as probe:
        while time.monotonic() < deadline:
            if process is not None and process.poll() is not None:
                logs = (
                    log_path.read_text(encoding="utf-8", errors="replace")
                    if log_path and log_path.exists()
                    else ""
                )
                raise RuntimeError(
                    f"Backend binary exited prematurely with code {process.returncode}.\nLogs:\n{logs}"
                )
            try:
                resp = probe.get(health_url)
                if resp.status_code == 200:
                    payload = resp.json()
                    if isinstance(payload, dict) and payload.get("ok") is True:
                        return
                last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
            except (httpx.HTTPError, ValueError) as exc:
                last_error = repr(exc)
            time.sleep(0.05)

    logs = (
        log_path.read_text(encoding="utf-8", errors="replace")
        if log_path and log_path.exists()
        else ""
    )
    raise TimeoutError(
        f"Timed out after {timeout_seconds:.1f}s waiting for {health_url} ({last_error}).\nLogs:\n{logs}"
    )


def _kill_verified_pgrp(pid: int, sig: int, *, allow_reaped_leader: bool = False) -> bool:
    """Sends ``sig`` to process group ``pid`` only after verifying ``pgid == pid != os.getpgrp()``."""
    if pid <= 1 or pid == os.getpgrp():
        return False
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        if not allow_reaped_leader:
            return False
        pgid = pid
    except PermissionError:
        return False
    if pgid == pid and pgid != os.getpgrp():
        try:
            os.killpg(pgid, sig)
            return True
        except (ProcessLookupError, PermissionError):
            return False
    return False


def _terminate_process_cleanly(process: subprocess.Popen[str]) -> None:
    if os.name != "nt":
        pid = process.pid
        if process.poll() is None:
            if not _kill_verified_pgrp(pid, signal.SIGTERM, allow_reaped_leader=False):
                try:
                    process.terminate()
                except (ProcessLookupError, OSError):
                    pass

            try:
                process.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                if not _kill_verified_pgrp(pid, signal.SIGKILL, allow_reaped_leader=False):
                    try:
                        process.kill()
                    except (ProcessLookupError, OSError):
                        pass
                try:
                    process.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass

        # Attempt process-group cleanup even if the leader already exited (`process.poll() is not None`)
        if _kill_verified_pgrp(pid, signal.SIGTERM, allow_reaped_leader=True):
            time.sleep(0.05)
            _kill_verified_pgrp(pid, signal.SIGKILL, allow_reaped_leader=True)
        return

    if process.poll() is not None:
        return
    killer = subprocess.run(
        ["taskkill", "/PID", str(process.pid), "/T", "/F"],
        capture_output=True,
        check=False,
    )
    if killer.returncode != 0:
        process.terminate()
    try:
        process.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


@contextmanager
def open_conformance_backend(
    work_dir: Path,
    *,
    auth_password: str = DEFAULT_CONFORMANCE_PASSWORD,
    backend_bin: str | Path | None = None,
    backend_url: str | None = None,
    backend_args: list[str] | None = None,
    startup_timeout_seconds: float = DEFAULT_STARTUP_TIMEOUT_SECONDS,
) -> Iterator[ConformanceBackend]:
    """Opens a black-box Pensieve backend session in ``inprocess``, ``binary``, or ``live_url`` mode."""
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    data_dir = work_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "conformance.db"

    resolved_mode, resolved_bin, resolved_url = _resolve_mode(backend_bin, backend_url)

    if resolved_mode == "inprocess":
        inproc_db = work_dir / "conformance.db"
        ambient_scrub_keys = {
            k
            for k in os.environ
            if k.startswith(("PENSIEVE_", "PLUGIN_"))
        }
        env_overrides: dict[str, str | None] = {k: None for k in ambient_scrub_keys}
        env_overrides.update(
            {
                "PENSIEVE_DATA_DIR": str(data_dir),
                "PENSIEVE_DB": str(work_dir / "module-default.db"),
                "PENSIEVE_LITE_REGISTRY_PATH": str(work_dir / "lite-stores.json"),
                "PENSIEVE_PLUGIN_DATA": str(work_dir / "plugin-data"),
                "PENSIEVE_SMOKE_TEST": "1",
            }
        )
        saved_env = {k: os.environ.get(k) for k in env_overrides}
        for k, v in env_overrides.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

        app: Any = None
        try:
            from server.main import create_app

            app = create_app(db_path=inproc_db, auth_password=auth_password)
            with TestClient(app) as client:
                if hasattr(app.state, "job_worker"):
                    app.state.job_worker.stop()
                backend = ConformanceBackend(
                    mode="inprocess",
                    client=client,
                    base_url="http://testserver",
                    auth_password=auth_password,
                    work_dir=work_dir,
                    data_dir=data_dir,
                    db_path=inproc_db,
                    _app=app,
                )
                try:
                    yield backend
                finally:
                    backend.close_extra_clients()
        finally:
            if app is not None and hasattr(app.state, "db"):
                app.state.db.close()
            for k, old_v in saved_env.items():
                if old_v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old_v
        return

    if resolved_mode == "live_url":
        assert resolved_url is not None
        _wait_for_health(resolved_url, timeout_seconds=startup_timeout_seconds)
        with httpx.Client(
            base_url=resolved_url,
            timeout=DEFAULT_REQUEST_TIMEOUT_SECONDS,
            trust_env=False,
        ) as http_client:
            backend = ConformanceBackend(
                mode="live_url",
                client=http_client,
                base_url=resolved_url,
                auth_password=auth_password,
                work_dir=work_dir,
                data_dir=data_dir,
                db_path=db_path,
            )
            try:
                yield backend
            finally:
                backend.close_extra_clients()
        return

    # resolved_mode == "binary"
    assert resolved_bin is not None
    if not resolved_bin.exists():
        raise FileNotFoundError(f"PENSIEVE_BACKEND_BIN does not exist: {resolved_bin}")

    extra_args = (
        list(backend_args)
        if backend_args is not None
        else shlex.split(os.environ.get("PENSIEVE_BACKEND_ARGS", ""))
    )
    host = "127.0.0.1"
    port = allocate_ephemeral_port(host)
    base_url = f"http://{host}:{port}"
    env = _build_isolated_subprocess_env(
        host=host,
        port=port,
        db_path=db_path,
        data_dir=data_dir,
        work_dir=work_dir,
        auth_password=auth_password,
    )
    popen_kwargs: dict[str, Any] = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    log_path = work_dir / "backend-subprocess.log"
    with log_path.open("w", encoding="utf-8") as log_handle:
        process = subprocess.Popen(
            [str(resolved_bin), *extra_args],
            cwd=str(work_dir),
            env=env,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            text=True,
            **popen_kwargs,
        )
        try:
            _wait_for_health(
                base_url,
                timeout_seconds=startup_timeout_seconds,
                process=process,
                log_path=log_path,
            )
            with httpx.Client(
                base_url=base_url,
                timeout=DEFAULT_REQUEST_TIMEOUT_SECONDS,
                trust_env=False,
            ) as http_client:
                backend = ConformanceBackend(
                    mode="binary",
                    client=http_client,
                    base_url=base_url,
                    auth_password=auth_password,
                    work_dir=work_dir,
                    data_dir=data_dir,
                    db_path=db_path,
                    process=process,
                )
                try:
                    yield backend
                finally:
                    backend.close_extra_clients()
        finally:
            _terminate_process_cleanly(process)
