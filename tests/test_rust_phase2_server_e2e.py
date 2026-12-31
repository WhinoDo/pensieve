"""Phase 2 End-to-End & Cross-Language Interop Suite for `pensieve-server`, `pensieve-cli`, and `pensieve-pybridge`.

Covers:
1. Live black-box HTTP/SSE conformance, auth rate-limit/trusted-proxy/maintenance, zero-gzip SSE,
   physical `--agent-only` isolation, `--desktop-loopback` lifecycle, and full Phase 0
   `test_rust_conformance_harness.py` execution against `PENSIEVE_BACKEND_BIN=<server_bin>`.
2. Bidirectional full backup/restore parity:
   - Python `Database.full_backup()` -> Rust `POST /api/backups/restore` -> `GET /api/backup` 46-table parity
   - Reverse Rust `GET /api/backup` -> Python `Database.restore_backup()` -> `Database.full_backup()` 46-table parity
   - Empty-date read-only restore eligibility & non-empty DB 400 `"空数据库"` guard.
3. Rust `pensieve-server` authoring (diary ensure, UTF-16 draft spans, submit code-point conversion,
   real `.csv`/`.tsv`/`.xlsx`/`.docx`/`.pdf` extraction, CJK/Emoji ASCII-escaped preview hash parity,
   `:60` leap-second rejection, inbox preview/apply/undo) -> direct SQLite reopen in Python `Database`
   (`migrations_applied == []`, `PRAGMA foreign_key_check == []`).
4. `pensieve_core_rs` (`pensieve-pybridge`) ingest bindings parity across `.csv`, `.tsv`, `.xlsx`,
   `.docx`, `.pdf`, `bytes`/`bytearray`/`memoryview`, oversized upload guards, and exact error messages.
5. Offline `pensieve-cli mcp` attaching real `.xlsx`, `.docx`, and `.pdf` files via
   `pensieve_attach_reference` into `plugin-boards.db` with zero Python runtime dependency.
"""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import queue
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import TextIO

from docx import Document
import httpx
import openpyxl
import pytest

import pensieve_core_rs as rs
from server import inbox, inbox_extract
from server.db import Database
from server.lite_sync import sync_lite_stores_to_db
from tests.conformance_harness import (
    _build_isolated_subprocess_env,
    _terminate_process_cleanly,
    _wait_for_health,
    allocate_ephemeral_port,
    open_conformance_backend,
    utf16_wire_span,
)
from tests.test_rust_conformance_harness import _assert_core_http_conformance

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "imports"

SAMPLE_TEMPLATE_BODY = """【开头】
日期：2026-10-28
一句话：Rust Phase 2 端到端对账 🙂 👨‍👩‍👧‍👦 🏳️‍🌈

【状态】
精力：充沛
心情：专注

【内容】
今天完成了 Axum 服务层、离线文档提取与跨语言 SQLite 零迁移直连验证。
"""


def _popen_group_kwargs() -> dict[str, object]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def _scrubbed_base_env() -> dict[str, str]:
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PENSIEVE_", "PLUGIN_"))
    }


def _latest_workspace_rust_mtime() -> float:
    latest = 0.0
    for root_file in (REPO_ROOT / "Cargo.toml", REPO_ROOT / "Cargo.lock"):
        if root_file.is_file():
            latest = max(latest, root_file.stat().st_mtime)
    crates_dir = REPO_ROOT / "crates"
    for dirpath, _, filenames in os.walk(crates_dir):
        for fname in filenames:
            if fname == "Cargo.toml" or fname.endswith(".rs"):
                fpath = Path(dirpath) / fname
                latest = max(latest, fpath.stat().st_mtime)
    return latest


def _resolve_cargo_target_dir() -> Path:
    raw_target = os.environ.get("CARGO_TARGET_DIR", "").strip()
    if raw_target:
        return Path(raw_target)
    raw_srv = os.environ.get("PENSIEVE_SERVER_BIN", "").strip()
    if raw_srv:
        srv_path = Path(raw_srv)
        if srv_path.parent.name in {"debug", "release"}:
            return srv_path.parent.parent
    return REPO_ROOT / "target"


def _cargo_env(target_dir: Path | None = None) -> dict[str, str]:
    resolved_target = target_dir if target_dir is not None else _resolve_cargo_target_dir()
    env = _scrubbed_base_env()
    home = env.get("HOME", str(Path.home()))
    env["PATH"] = f"{home}/.cargo/bin:/opt/homebrew/bin:{env.get('PATH', '')}"
    env["CARGO_TARGET_DIR"] = str(resolved_target)
    return env


@pytest.fixture(scope="module")
def rust_binaries() -> tuple[Path, Path]:
    server_exe = "pensieve-server.exe" if os.name == "nt" else "pensieve-server"
    cli_exe = "pensieve-cli.exe" if os.name == "nt" else "pensieve-cli"

    raw_srv_override = os.environ.get("PENSIEVE_SERVER_BIN", "").strip()
    explicit_srv = Path(raw_srv_override) if raw_srv_override else None
    target_dir = _resolve_cargo_target_dir()

    profile_dir = (
        explicit_srv.parent.name
        if explicit_srv is not None and explicit_srv.parent.name in {"debug", "release"}
        else (
            "release"
            if (target_dir / "release" / server_exe).is_file()
            and (target_dir / "release" / cli_exe).is_file()
            else "debug"
        )
    )
    server_bin = explicit_srv if explicit_srv is not None else (target_dir / profile_dir / server_exe)
    cli_bin = target_dir / profile_dir / cli_exe
    src_mtime = _latest_workspace_rust_mtime()

    packages_to_build: list[str] = []
    if not server_bin.is_file() or server_bin.stat().st_mtime < src_mtime:
        packages_to_build.extend(["-p", "pensieve-server"])
    if not cli_bin.is_file() or cli_bin.stat().st_mtime < src_mtime:
        packages_to_build.extend(["-p", "pensieve-cli"])

    if packages_to_build:
        cmd = ["cargo", "build", *packages_to_build]
        if profile_dir == "release":
            cmd.append("--release")
        subprocess.run(
            cmd,
            cwd=REPO_ROOT,
            env=_cargo_env(target_dir),
            check=True,
            timeout=240,
        )

    assert server_bin.is_file(), f"Missing pensieve-server binary at {server_bin}"
    assert cli_bin.is_file(), f"Missing pensieve-cli binary at {cli_bin}"
    return server_bin, cli_bin


def _build_real_xlsx_with_formula(path: Path) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "算力指标"
    ws["A1"] = 128
    ws["B1"] = 256
    ws["C1"] = "=SUM(A1:B1)"
    ws["A2"] = "吞吐基准🙂"
    ws["B2"] = "W7900D-48GB"
    wb.save(path)


def _build_real_docx_with_table(path: Path) -> None:
    doc = Document()
    doc.add_paragraph("Phase 2 架构验收摘要🙂")
    tbl = doc.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "模块名"
    tbl.cell(0, 1).text = "职责边界"
    tbl.cell(1, 0).text = "pensieve-server"
    tbl.cell(1, 1).text = "Axum 双路由与零缓冲 SSE"
    doc.save(path)


def test_rust_unit_and_oneshot_tests_pass() -> None:
    res = subprocess.run(
        ["cargo", "test", "-p", "pensieve-server"],
        cwd=REPO_ROOT,
        env=_cargo_env(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert res.returncode == 0, f"cargo test -p pensieve-server failed:\n{res.stdout}\n{res.stderr}"


def test_phase0_conformance_harness_suite_passes_against_rust_server_binary(
    rust_binaries: tuple[Path, Path],
) -> None:
    server_bin, _ = rust_binaries
    env = _scrubbed_base_env()
    env["PENSIEVE_BACKEND_BIN"] = str(server_bin)
    res = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_rust_conformance_harness.py", "-q"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert res.returncode == 0, (
        f"test_rust_conformance_harness.py failed against {server_bin}:\n"
        f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    )


def test_live_rust_server_core_conformance_sse_rate_limit_and_agent_isolation(
    rust_binaries: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    server_bin, _ = rust_binaries

    # 1. Core HTTP conformance + zero-gzip SSE + login rate-limit on default server
    with open_conformance_backend(
        tmp_path / "live-conformance",
        auth_password="p2-live-password",
        backend_bin=server_bin,
    ) as session:
        assert session.mode == "binary"
        _assert_core_http_conformance(session, diary_date="2026-10-28")

        # Authenticated zero-gzip SSE stream on `/api/events` even when client requests gzip
        with session.client.stream(
            "GET",
            "/api/events",
            headers={"Accept": "text/event-stream", "Accept-Encoding": "gzip"},
        ) as sse:
            assert sse.status_code == 200
            assert sse.headers.get("content-encoding") is None
            assert sse.headers["content-type"].startswith("text/event-stream")
            assert "no-cache" in sse.headers.get("cache-control", "")
            first_line = next(iter(sse.iter_lines()))
            assert first_line == ": connected"

        # Untrusted X-Real-IP header rotation MUST NOT bypass 10/60s sliding-window login rate limit
        attacker = session.unauthenticated_client()
        for idx in range(10):
            r = attacker.post(
                "/api/login",
                json={"password": "wrong"},
                headers={"X-Real-IP": f"203.0.113.{idx}"},
            )
            assert r.status_code == 401
        throttled = attacker.post(
            "/api/login",
            json={"password": "wrong"},
            headers={"X-Real-IP": "198.51.100.99"},
        )
        assert throttled.status_code == 429
        assert "频繁" in throttled.json()["detail"]

    # 1b. Trusted proxy (`PENSIEVE_TRUSTED_PROXIES=127.0.0.1`) + Maintenance 503 barrier
    maint_dir = tmp_path / "maint-and-proxy"
    maint_db = maint_dir / "data" / "maint.db"
    maint_db.parent.mkdir(parents=True, exist_ok=True)
    port_m = allocate_ephemeral_port("127.0.0.1")
    env_m = _build_isolated_subprocess_env(
        host="127.0.0.1",
        port=port_m,
        db_path=maint_db,
        data_dir=maint_db.parent,
        work_dir=maint_dir,
        auth_password="proxy-secret",
    )
    env_m["PENSIEVE_TRUSTED_PROXIES"] = "127.0.0.1"
    proxy_log = maint_dir / "proxy-server.log"
    with proxy_log.open("w", encoding="utf-8") as proxy_log_handle:
        proc_p = subprocess.Popen(
            [str(server_bin)],
            cwd=str(maint_dir),
            env=env_m,
            stdout=proxy_log_handle,
            stderr=subprocess.STDOUT,
            text=True,
            **_popen_group_kwargs(),
        )
        try:
            proxy_url = f"http://127.0.0.1:{port_m}"
            _wait_for_health(
                proxy_url,
                timeout_seconds=10.0,
                process=proc_p,
                log_path=proxy_log,
            )
            with httpx.Client(base_url=proxy_url, timeout=5.0, trust_env=False) as pc:
                https_login = pc.post(
                    "/api/login",
                    json={"password": "proxy-secret"},
                    headers={"X-Forwarded-Proto": "https", "X-Real-IP": "198.51.100.77"},
                )
                assert https_login.status_code == 200
                assert "Secure" in https_login.headers.get("set-cookie", "")
        finally:
            _terminate_process_cleanly(proc_p)

    port_maint = allocate_ephemeral_port("127.0.0.1")
    env_maint = dict(env_m)
    env_maint["PENSIEVE_PORT"] = str(port_maint)
    env_maint["PENSIEVE_MAINTENANCE"] = "1"
    maint_log = maint_dir / "maint-server.log"
    with maint_log.open("w", encoding="utf-8") as maint_log_handle:
        proc_maint = subprocess.Popen(
            [str(server_bin)],
            cwd=str(maint_dir),
            env=env_maint,
            stdout=maint_log_handle,
            stderr=subprocess.STDOUT,
            text=True,
            **_popen_group_kwargs(),
        )
        try:
            maint_url = f"http://127.0.0.1:{port_maint}"
            _wait_for_health(
                maint_url,
                timeout_seconds=10.0,
                process=proc_maint,
                log_path=maint_log,
            )
            with httpx.Client(base_url=maint_url, timeout=5.0, trust_env=False) as mc:
                assert mc.get("/api/health").status_code == 200
                std_503 = mc.get("/api/meta")
                assert std_503.status_code == 503
                assert std_503.headers.get("retry-after") == "30"
                assert "升级" in std_503.json()["detail"]

                sync_503 = mc.get("/api/mobile-sync/capabilities")
                assert sync_503.status_code == 503
                assert sync_503.headers.get("retry-after") == "30"
                assert sync_503.json()["code"] == "provider_unavailable"
                assert sync_503.json()["retryable"] is True
                assert "detail" not in sync_503.json()
        finally:
            _terminate_process_cleanly(proc_maint)

    # 2. Physical `--agent-only` router mode: `/api/backup`, `/api/login`, `/api/diaries/today` return 404
    agent_dir = tmp_path / "agent-only-run"
    agent_db_path = agent_dir / "data" / "conformance.db"
    agent_db_path.parent.mkdir(parents=True, exist_ok=True)
    seed_db = Database(agent_db_path)
    try:
        raw_agent_token = seed_db.create_agent_token("External Agent", ["read"])["raw_token"]
    finally:
        seed_db.close()

    with _open_agent_only_server(server_bin, agent_dir, agent_db_path) as base_url:
        with httpx.Client(base_url=base_url, timeout=5.0, trust_env=False) as client:
            h = client.get("/api/agent/v1/health")
            assert h.status_code == 200
            assert h.json()["ok"] is True

            # Internal admin endpoints physically do not exist (404)
            auth_hdr = {"Authorization": f"Bearer {raw_agent_token}"}
            for internal_path in ("/api/backup", "/api/backups/restore", "/api/login", "/api/diaries/today"):
                assert client.get(internal_path, headers=auth_hdr).status_code == 404

            assert client.get("/api/agent/v1/context").status_code == 401
            ctx = client.get("/api/agent/v1/context", headers=auth_hdr)
            assert ctx.status_code == 200, ctx.text
            assert ctx.json()["token_label"] == "External Agent"


class _open_agent_only_server:
    def __init__(self, server_bin: Path, work_dir: Path, db_path: Path) -> None:
        self.server_bin = server_bin
        self.work_dir = work_dir
        self.db_path = db_path
        self.proc: subprocess.Popen[str] | None = None
        self.log_handle: TextIO | None = None

    def __enter__(self) -> str:
        port = allocate_ephemeral_port("127.0.0.1")
        base_url = f"http://127.0.0.1:{port}"
        env = _build_isolated_subprocess_env(
            host="127.0.0.1",
            port=port,
            db_path=self.db_path,
            data_dir=self.db_path.parent,
            work_dir=self.work_dir,
            auth_password="pw",
        )
        log_path = self.work_dir / "agent-only-server.log"
        self.log_handle = log_path.open("w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [str(self.server_bin), "--agent-only"],
            cwd=str(self.work_dir),
            env=env,
            stdout=self.log_handle,
            stderr=subprocess.STDOUT,
            text=True,
            **_popen_group_kwargs(),
        )
        try:
            deadline = time.monotonic() + 10.0
            with httpx.Client(timeout=1.0, trust_env=False) as probe:
                while time.monotonic() < deadline:
                    if self.proc.poll() is not None:
                        logs = log_path.read_text(encoding="utf-8", errors="replace")
                        raise RuntimeError(
                            f"--agent-only exited prematurely ({self.proc.returncode}):\n{logs}"
                        )
                    try:
                        r = probe.get(f"{base_url}/api/agent/v1/health")
                        if r.status_code == 200:
                            return base_url
                    except httpx.HTTPError:
                        pass
                    time.sleep(0.05)
            logs = log_path.read_text(encoding="utf-8", errors="replace")
            raise TimeoutError(f"Timed out waiting for --agent-only server:\n{logs}")
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.proc is not None:
            _terminate_process_cleanly(self.proc)
            self.proc = None
        if self.log_handle is not None:
            self.log_handle.close()
            self.log_handle = None


def test_desktop_loopback_handshake_token_guard_and_session_cleanup(
    rust_binaries: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    server_bin, _ = rust_binaries
    frontend_dir = tmp_path / "frontend_dist"
    frontend_dir.mkdir()
    (frontend_dir / "index.html").write_text("<title>Rust Desktop Pensieve</title>", encoding="utf-8")

    db_path = tmp_path / "desktop.db"
    env = _build_isolated_subprocess_env(
        host="0.0.0.0",
        port=1,
        db_path=db_path,
        data_dir=tmp_path,
        work_dir=tmp_path,
        auth_password="inherited-password",
    )
    env["PENSIEVE_FRONTEND_DIST"] = str(frontend_dir)

    stderr_log_path = tmp_path / "desktop-loopback-stderr.log"
    with stderr_log_path.open("w", encoding="utf-8") as stderr_handle:
        proc = subprocess.Popen(
            [str(server_bin), "--desktop-loopback"],
            cwd=str(tmp_path),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_handle,
            text=True,
            encoding="utf-8",
            **_popen_group_kwargs(),
        )
        drainer_thread: threading.Thread | None = None
        try:
            q: queue.Queue[str] = queue.Queue()

            def _read_handshake_and_drain() -> None:
                if proc.stdout is None:
                    q.put("")
                    return
                q.put(proc.stdout.readline())
                for _ in proc.stdout:
                    pass

            drainer_thread = threading.Thread(target=_read_handshake_and_drain, daemon=True)
            drainer_thread.start()
            handshake_line = q.get(timeout=10.0)
            assert handshake_line, stderr_log_path.read_text(encoding="utf-8", errors="replace")
            ready = json.loads(handshake_line)
            port = ready["port"]
            token = ready["token"]
            assert isinstance(port, int) and 1 < port <= 65535
            assert isinstance(token, str) and len(token) == 43

            endpoint_file = tmp_path / "agent-endpoint.json"
            assert endpoint_file.is_file()
            assert json.loads(endpoint_file.read_text(encoding="utf-8"))["port"] == port

            base_url = f"http://127.0.0.1:{port}"
            _wait_for_health_with_desktop_token(base_url, token)

            with httpx.Client(
                base_url=base_url,
                timeout=5.0,
                trust_env=False,
                headers={"x-pensieve-desktop-token": token},
            ) as client:
                assert client.get("/").text == "<title>Rust Desktop Pensieve</title>"
                assert (
                    client.get("/api/me", headers={"cookie": "pensieve_session=invalid"}).status_code
                    == 200
                )
                assert (
                    client.post("/api/login", json={"password": "inherited-password"}).status_code
                    == 403
                )
                assert client.post("/api/logout").status_code == 403
                assert (
                    client.get("/api/health", headers={"x-pensieve-desktop-token": "wrong"}).status_code
                    == 403
                )

            assert proc.stdin is not None
            proc.stdin.write("stop\n")
            proc.stdin.flush()
            proc.stdin.close()
            assert proc.wait(timeout=10.0) == 0

            assert not endpoint_file.exists()
            with closing(sqlite3.connect(db_path)) as conn:
                assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
        finally:
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()
            _terminate_process_cleanly(proc)
            if drainer_thread is not None:
                drainer_thread.join(timeout=2.0)
            if proc.stdout is not None and not proc.stdout.closed:
                proc.stdout.close()


def _wait_for_health_with_desktop_token(base_url: str, token: str) -> None:
    deadline = time.monotonic() + 10.0
    with httpx.Client(
        base_url=base_url,
        timeout=1.0,
        trust_env=False,
        headers={"x-pensieve-desktop-token": token},
    ) as client:
        while time.monotonic() < deadline:
            try:
                r = client.get("/api/health")
                if r.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.05)
    raise TimeoutError("Desktop loopback server health did not respond")


def test_python_to_rust_full_backup_restore_interop(
    rust_binaries: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    server_bin, _ = rust_binaries

    # 1. Populate rich multi-domain state in Python `Database`
    py_db = Database(tmp_path / "py_src.db")
    try:
        diary = py_db.insert_diary("2026-10-28", SAMPLE_TEMPLATE_BODY)
        draft_text = SAMPLE_TEMPLATE_BODY + "草稿增量🙂👨‍👩‍👧‍👦补充"
        emoji_idx = draft_text.index("草稿增量🙂")
        wire_span = utf16_wire_span(draft_text, emoji_idx, emoji_idx + len("草稿增量🙂"), "sug-py-1")
        py_db.save_draft(
            diary["id"],
            draft_text,
            accepted_spans=[wire_span],
        )
        rev = py_db.create_revision(
            diary["id"],
            SAMPLE_TEMPLATE_BODY,
            template_version="diary-template/1",
            template_date="2026-10-28",
            accepted_spans=[
                {
                    "start": 0,
                    "end": 4,
                    "text": SAMPLE_TEMPLATE_BODY[:4],
                    "suggestion_id": "sug-rev-1",
                }
            ],
        )
        py_db.create_job("extract", f"{rev['id']}:personal-extract/1", input_ref=rev["id"])
        py_db.insert_candidates(
            rev["id"],
            [
                {
                    "id": "cand-p2-1",
                    "kind": "fact",
                    "payload": {"statement": "完成了跨语言备份恢复"},
                    "display_text": "完成了跨语言备份恢复",
                    "statement_type": "observed_action",
                    "evidence": [{"block": "内容", "quote": "跨语言 SQLite 零迁移直连验证"}],
                    "review_status": "proposed",
                }
            ],
        )
        py_db.upsert_dataset_item(
            {
                "id": "item-p2-1",
                "logical_id": "fact-p2-1",
                "item_version": 1,
                "kind": "fact",
                "payload": {"statement": "已确认跨语言兼容"},
                "display_text": "已确认跨语言兼容",
                "status": "approved",
                "source": {"diary_id": diary["id"], "revision_id": rev["id"]},
                "content_hash": "hash-p2-1",
            }
        )
        docs_to_import = [
            {
                "title": "SGLang 双模型说明",
                "content": "RadixAttention 前缀对齐与 12GB/48GB 双档位零退化。",
                "source_kind": "file",
                "source_path": "docs/sglang.md",
                "source_modified_at": "2026-10-28T08:30:00Z",
            }
        ]
        preview = inbox.preview_documents(py_db, docs_to_import)
        inbox.apply_documents(
            py_db,
            docs_to_import,
            preview["content_hash"],
            [0],
            kb_mode="sidecar",
        )

        py_backup = py_db.full_backup()
        backup_tables = list(py_db.BACKUP_TABLES)
    finally:
        py_db.close()

    assert py_backup["version"] == 19
    assert len(backup_tables) >= 30

    # 2. Restore into empty Rust `pensieve-server` after read-only `/api/diaries/today` probe
    with open_conformance_backend(
        tmp_path / "rust-restore-target",
        auth_password="restore-secret",
        backend_bin=server_bin,
    ) as rust_srv:
        rust_srv.login()

        # Reading empty dates MUST NOT write rows or block restore
        for probe_date in ("2026-10-28", "2026-10-29"):
            empty_today = rust_srv.get("/api/diaries/today", params={"diary_date": probe_date})
            assert empty_today.status_code == 200
            assert empty_today.json()["diary"] is None
            assert empty_today.json()["draft"] is None

        restore_resp = rust_srv.post(
            "/api/backups/restore",
            json={"backup": py_backup, "confirm": True},
        )
        assert restore_resp.status_code == 200, restore_resp.text
        counts = restore_resp.json()["counts"]
        for tbl in backup_tables:
            assert counts[tbl] == len(py_backup[tbl]), f"Count mismatch on table {tbl}"

        rust_export_resp = rust_srv.get("/api/backup")
        assert rust_export_resp.status_code == 200
        rust_backup = rust_export_resp.json()
        assert rust_backup["version"] == 19
        for tbl in backup_tables:
            assert rust_backup[tbl] == py_backup[tbl], f"Table content mismatch on {tbl}"

        # Verify restored draft & emoji spans via HTTP
        restored_today = rust_srv.get(
            "/api/diaries/today", params={"diary_date": "2026-10-28"}
        ).json()
        assert restored_today["draft"]["body"] == draft_text
        assert restored_today["draft"]["accepted_spans"] == [wire_span]

        # Second restore into non-empty DB MUST be rejected with 400 containing "空数据库"
        second_restore = rust_srv.post(
            "/api/backups/restore",
            json={"backup": py_backup, "confirm": True},
        )
        assert second_restore.status_code == 400
        assert "空数据库" in second_restore.json()["detail"]


def test_rust_to_python_direct_sqlite_and_reverse_backup_restore_interop(
    rust_binaries: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    server_bin, _ = rust_binaries

    csv_file = tmp_path / "metrics.csv"
    csv_file.write_text("指标,数值\n首字延迟,42ms\n", encoding="utf-8")
    xlsx_file = tmp_path / "budget_formula.xlsx"
    _build_real_xlsx_with_formula(xlsx_file)
    docx_file = tmp_path / "design_table.docx"
    _build_real_docx_with_table(docx_file)
    pdf_file = FIXTURES_DIR / "sample.pdf"

    rust_work_dir = tmp_path / "rust-authoring"
    with open_conformance_backend(
        rust_work_dir,
        auth_password="author-secret",
        backend_bin=server_bin,
    ) as rust_srv:
        rust_db_path = rust_srv.db_path
        rust_srv.login()

        # 1. Ensure diary, update diary state, save UTF-16 draft spans across surrogate/ZWJ emojis,
        #    submit revision, and save a follow-up draft update.
        ensured = rust_srv.post("/api/diaries/ensure", json={"diary_date": "2026-10-28"}).json()
        diary_id = ensured["id"]
        v1 = ensured["draft"]["draft_version"]

        state_resp = rust_srv.put(
            f"/api/diaries/{diary_id}/state",
            json={"mood": "专注", "energy": "充沛"},
        )
        assert state_resp.status_code == 200, state_resp.text

        cp_target = "端到端对账 🙂 👨‍👩‍👧‍👦"
        cp_start = SAMPLE_TEMPLATE_BODY.index(cp_target)
        cp_end = cp_start + len(cp_target)
        wire_span = utf16_wire_span(SAMPLE_TEMPLATE_BODY, cp_start, cp_end, "sug-e2e-emoji")
        assert wire_span["end"] - wire_span["start"] > cp_end - cp_start

        draft_saved = rust_srv.put(
            f"/api/diaries/{diary_id}/draft",
            json={
                "body": SAMPLE_TEMPLATE_BODY,
                "expected_version": v1,
                "accepted_spans": [wire_span],
            },
        )
        assert draft_saved.status_code == 200, draft_saved.text
        v2 = draft_saved.json()["draft_version"]

        submitted = rust_srv.post(
            f"/api/diaries/{diary_id}/submit",
            json={
                "body": SAMPLE_TEMPLATE_BODY,
                "expected_version": v2,
                "capture_mode": "template",
                "accepted_spans": [wire_span],
            },
        )
        assert submitted.status_code == 200, submitted.text
        rev_id = submitted.json()["revision_id"]
        v3 = submitted.json()["draft"]["draft_version"]

        post_submit_body = SAMPLE_TEMPLATE_BODY + "提交后补充草稿🙂"
        post_span_idx = post_submit_body.index("补充草稿🙂")
        post_wire_span = utf16_wire_span(
            post_submit_body, post_span_idx, post_span_idx + len("补充草稿🙂"), "sug-post-1"
        )
        draft_v4 = rust_srv.put(
            f"/api/diaries/{diary_id}/draft",
            json={
                "body": post_submit_body,
                "expected_version": v3,
                "accepted_spans": [post_wire_span],
            },
        )
        assert draft_v4.status_code == 200, draft_v4.text

        # 2. Extract real .csv, .xlsx (with =SUM(A1:B1)), .docx (with table), and .pdf
        wrong_ct = rust_srv.post(
            "/api/inbox/extract",
            params={"filename": "metrics.csv"},
            content=csv_file.read_bytes(),
            headers={"Content-Type": "text/plain"},
        )
        assert wrong_ct.status_code == 415

        extracted_docs: list[dict[str, object]] = []
        for fpath in (csv_file, xlsx_file, docx_file, pdf_file):
            ext_resp = rust_srv.post(
                "/api/inbox/extract",
                params={"filename": fpath.name},
                content=fpath.read_bytes(),
                headers={"Content-Type": "application/octet-stream"},
            )
            assert ext_resp.status_code == 200, f"{fpath.name}: {ext_resp.text}"
            ext_json = ext_resp.json()
            assert ext_json == inbox_extract.parse_document(fpath.read_bytes(), fpath.suffix.lower())
            extracted_docs.append(
                {
                    "title": f"{fpath.stem} 中文🙂",
                    "content": ext_json["content"],
                    "source_kind": "file",
                    "source_path": f"imports/{fpath.name}",
                    "source_modified_at": "2026-10-28T10:00:00Z",
                }
            )

        assert any("=SUM(A1:B1)" in str(d["content"]) for d in extracted_docs)
        assert any("Axum 双路由与零缓冲 SSE" in str(d["content"]) for d in extracted_docs)

        # Leap-second `:60` timestamp MUST be rejected matching `server/inbox.py::validate_timestamp`
        leap_prev = rust_srv.post(
            "/api/inbox/preview",
            json={
                "documents": [
                    {
                        "title": "闰秒测试",
                        "content": "测试 :60 时间戳拒绝",
                        "source_kind": "paste",
                        "source_modified_at": "2016-12-31T23:59:60Z",
                    }
                ]
            },
        )
        assert leap_prev.status_code == 200
        assert leap_prev.json()["counts"]["invalid"] == 1
        assert leap_prev.json()["items"][0]["error"] == "来源时间不是有效日期时间"

        # 3. Preview & apply batch 1 (verifying 100% CJK/Emoji `_request_hash` parity!), then apply + undo batch 2
        prev1 = rust_srv.post("/api/inbox/preview", json={"documents": extracted_docs})
        assert prev1.status_code == 200, prev1.text
        assert prev1.json()["counts"]["new"] == 4
        assert prev1.json()["content_hash"] == inbox._request_hash(extracted_docs)

        app1 = rust_srv.post(
            "/api/inbox/apply",
            json={
                "documents": extracted_docs,
                "content_hash": prev1.json()["content_hash"],
                "accept_indices": [0, 1, 2, 3],
                "kb_mode": "sidecar",
            },
        )
        assert app1.status_code == 200, app1.text
        assert app1.json()["added"] == 4

        ephemeral_docs = [
            {
                "title": "待撤销临时笔记",
                "content": "这段资料将在导入后立即通过 undo 批次撤销。",
                "source_kind": "paste",
            }
        ]
        prev2 = rust_srv.post("/api/inbox/preview", json={"documents": ephemeral_docs}).json()
        assert prev2["content_hash"] == inbox._request_hash(ephemeral_docs)
        app2 = rust_srv.post(
            "/api/inbox/apply",
            json={
                "documents": ephemeral_docs,
                "content_hash": prev2["content_hash"],
                "accept_indices": [0],
            },
        ).json()
        undone_batch_id = app2["batch_id"]
        undo_resp = rust_srv.post(
            f"/api/inbox/batches/{undone_batch_id}/undo",
            json={"confirm": True},
        )
        assert undo_resp.status_code == 200, undo_resp.text
        assert undo_resp.json()["removed"] == 1

        # 4. Export full `v19` backup from live Rust `GET /api/backup` for Reverse Rust -> Python restore!
        rust_backup_resp = rust_srv.get("/api/backup")
        assert rust_backup_resp.status_code == 200, rust_backup_resp.text
        rust_exported_backup = rust_backup_resp.json()

    # 5. Reverse Backup Parity: Rust `GET /api/backup` -> Python `Database.restore_backup()` table-by-table equality!
    py_restored_db = Database(tmp_path / "py_restored_from_rust.db")
    try:
        backup_tables = list(py_restored_db.BACKUP_TABLES)
        assert rust_exported_backup["version"] == 19
        assert len(backup_tables) == 46
        restored_counts = py_restored_db.restore_backup(rust_exported_backup)
        for tbl in backup_tables:
            assert restored_counts[tbl] == len(rust_exported_backup[tbl]), (
                f"Restored count mismatch on table {tbl}"
            )
        py_reexported = py_restored_db.full_backup()
        assert py_reexported["version"] == 19
        for tbl in backup_tables:
            assert py_reexported[tbl] == rust_exported_backup[tbl], (
                f"Reverse Rust->Python backup table content mismatch on {tbl}"
            )
    finally:
        py_restored_db.close()

    # 6. Direct SQLite File Interop: Open the EXACT SAME Rust SQLite file directly with Python `Database`!
    py_reopened = Database(rust_db_path)
    try:
        assert py_reopened.migrations_applied == []
        assert py_reopened._conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert py_reopened._conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

        py_diary = py_reopened.get_diary(diary_id)
        assert py_diary is not None
        assert py_diary["content"] == SAMPLE_TEMPLATE_BODY
        owned_row = py_reopened.get_owned_diary(diary_id, owner_id="pensieve")
        assert owned_row is not None
        assert owned_row["latest_revision_id"] == rev_id

        py_revs = py_reopened.list_revisions(diary_id)
        assert len(py_revs) == 1
        assert py_revs[0]["id"] == rev_id

        py_rev = py_reopened.get_revision(rev_id)
        assert py_rev is not None
        assert py_rev["raw_text"] == SAMPLE_TEMPLATE_BODY
        rev_spans = [
            dict(r)
            for r in py_reopened._conn.execute(
                "SELECT range_start, range_end, origin, suggestion_id, text "
                "FROM revision_spans WHERE revision_id = ? ORDER BY range_start ASC",
                (rev_id,),
            ).fetchall()
        ]
        assert len(rev_spans) == 1
        assert rev_spans[0]["range_start"] == cp_start
        assert rev_spans[0]["range_end"] == cp_end
        assert rev_spans[0]["origin"] == "ai_suggested_user_accepted"
        assert rev_spans[0]["suggestion_id"] == "sug-e2e-emoji"
        assert rev_spans[0]["text"] == cp_target
        assert SAMPLE_TEMPLATE_BODY[rev_spans[0]["range_start"] : rev_spans[0]["range_end"]] == cp_target

        inbox_listing = inbox.list_inbox(py_reopened)
        assert len(inbox_listing["documents"]) == 4
        titles = {d["title"] for d in inbox_listing["documents"]}
        assert titles == {
            "metrics 中文🙂",
            "budget_formula 中文🙂",
            "design_table 中文🙂",
            "sample 中文🙂",
        }
        batches_by_id = {b["id"]: b for b in inbox_listing["batches"]}
        assert batches_by_id[undone_batch_id]["undone_at"] is not None

        backup_from_py = py_reopened.full_backup()
        assert backup_from_py["version"] == 19
        assert len(backup_from_py["inbox_documents"]) == 4
        for tbl in py_reopened.BACKUP_TABLES:
            assert backup_from_py[tbl] == rust_exported_backup[tbl], (
                f"Direct SQLite reopen vs Rust HTTP backup mismatch on {tbl}"
            )
    finally:
        py_reopened.close()


def test_pybridge_ingest_functions_match_python_contracts(tmp_path: Path) -> None:
    csv_bytes = '指标,说明\n"吞吐🙂","第一行\n第二行"\n'.encode("utf-8-sig")
    tsv_bytes = "阶段\t状态\nPhase 2🙂\t通过\n".encode("utf-8")
    xlsx_file = tmp_path / "bridge.xlsx"
    _build_real_xlsx_with_formula(xlsx_file)
    docx_file = tmp_path / "bridge.docx"
    _build_real_docx_with_table(docx_file)
    pdf_bytes = (FIXTURES_DIR / "sample.pdf").read_bytes()

    format_samples: list[tuple[str, bytes]] = [
        (".csv", csv_bytes),
        (".tsv", tsv_bytes),
        (".xlsx", xlsx_file.read_bytes()),
        (".docx", docx_file.read_bytes()),
        (".pdf", pdf_bytes),
    ]

    for ext, raw in format_samples:
        fname_upper = f"sample{ext.upper()}"
        fname_lower = f"sample{ext}"
        assert rs.validate_inbox_filename(fname_upper) == ext == inbox_extract.validate_filename(fname_upper)

        expected = inbox_extract.parse_document(raw, ext)
        assert rs.parse_inbox_document(fname_lower, raw) == expected
        assert rs.parse_document_bytes(raw, ext) == expected
        assert rs.parse_document_bytes(raw, fname_lower) == expected
        assert rs.parse_document_bytes(bytearray(raw), ext) == expected
        assert rs.parse_document_bytes(memoryview(raw), ext) == expected

    # Filename validation error message parity
    for bad_fname in ("../escape.xlsx", "dir/file.pdf", "bad\x00.csv", "notes.txt", ""):
        with pytest.raises(ValueError) as rs_fn_err:
            rs.validate_inbox_filename(bad_fname)
        with pytest.raises(inbox_extract.ExtractionError) as py_fn_err:
            inbox_extract.validate_filename(bad_fname)
        assert str(rs_fn_err.value) == str(py_fn_err.value)

    # Content & quota error message parity across parse_document_bytes / parse_inbox_document
    error_cases: list[tuple[object, str]] = [
        (b"", ".csv"),
        (b"col1,col2\x00\n1,2\n", ".csv"),
        (b"col1,col2\x07\n1,2\n", ".tsv"),
        (b"hello", ".txt"),
        (bytearray(rs.MAX_UPLOAD_BYTES + 1), ".pdf"),
        (memoryview(bytearray(rs.MAX_UPLOAD_BYTES + 1)), ".xlsx"),
    ]
    for bad_data, ext in error_cases:
        with pytest.raises(ValueError) as rs_doc_err:
            rs.parse_document_bytes(bad_data, ext)
        py_input = bytes(bad_data) if not isinstance(bad_data, (bytes, bytearray)) else bad_data
        with pytest.raises(inbox_extract.ExtractionError) as py_doc_err:
            inbox_extract.parse_document(py_input, ext)  # type: ignore[arg-type]
        assert str(rs_doc_err.value) == str(py_doc_err.value)

    with pytest.raises(ValueError) as rs_over_err:
        rs.parse_inbox_document("huge.pdf", memoryview(bytearray(rs.MAX_UPLOAD_BYTES + 1)))
    assert str(rs_over_err.value) == "文件超过 20 MiB，请拆分文件"

    for sample_path in (
        None,
        "",
        "/Users/alice/Documents/papers/sglang.pdf",
        "https://example.org/docs/spec.docx?token=secret#sec1",
    ):
        assert rs.normalize_safe_source_path(sample_path) == inbox.normalize_safe_source_path(sample_path)

    assert rs.normalize_safe_source_path(r"C:\work\notes\..\budget.xlsx") == "work/budget.xlsx"
    assert rs.normalize_safe_source_path("Users/../Users/alice/notes.md") == "notes.md"
    assert rs.normalize_safe_source_path("/home/demo/../alice/secret.md") == "secret.md"
    assert rs.normalize_safe_source_path("Users/alice/..") is None


def test_offline_pensieve_cli_mcp_attaches_real_xlsx_docx_and_pdf_without_python(
    rust_binaries: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, cli_bin = rust_binaries
    xlsx_file = tmp_path / "offline_formula.xlsx"
    _build_real_xlsx_with_formula(xlsx_file)
    docx_file = tmp_path / "offline_table.docx"
    _build_real_docx_with_table(docx_file)
    pdf_file = tmp_path / "offline_sample.pdf"
    shutil.copy2(FIXTURES_DIR / "sample.pdf", pdf_file)
    expected_pdf_text = inbox_extract.parse_document(pdf_file.read_bytes(), ".pdf")["content"]

    lite_dir = tmp_path / "offline-plugin-data"
    registry_file = tmp_path / "offline-lite-stores.json"
    env = _scrubbed_base_env()
    env.update(
        {
            "PENSIEVE_ENDPOINT_FILE": str(tmp_path / "no-live-endpoint.json"),
            "PENSIEVE_PLUGIN_DATA": str(lite_dir),
            "PENSIEVE_LITE_REGISTRY_PATH": str(registry_file),
        }
    )

    rpc_requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-11-25"},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "pensieve_attach_reference",
                "arguments": {
                    "board_id": "board-offline-docs",
                    "board_title": "离线二进制文献解析画板",
                    "file_path": str(xlsx_file),
                    "anchor_quote": "=SUM(A1:B1)",
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "pensieve_attach_reference",
                "arguments": {
                    "board_id": "board-offline-docs",
                    "file_path": str(docx_file),
                    "anchor_quote": "Axum 双路由与零缓冲 SSE",
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "pensieve_attach_reference",
                "arguments": {
                    "board_id": "board-offline-docs",
                    "file_path": str(pdf_file),
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "pensieve_search_knowledge",
                "arguments": {"query": "W7900D-48GB", "scope": "inbox"},
            },
        },
    ]

    proc = subprocess.run(
        [str(cli_bin), "mcp", "--data-dir", str(lite_dir)],
        input="\n".join(json.dumps(m, ensure_ascii=False) for m in rpc_requests) + "\n",
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    replies = {
        msg["id"]: msg
        for msg in (json.loads(line) for line in proc.stdout.splitlines() if line.strip())
    }
    assert set(replies.keys()) == {1, 2, 3, 4, 5}

    xlsx_res = replies[2]["result"]
    assert xlsx_res["isError"] is False, xlsx_res
    xlsx_sc = xlsx_res["structuredContent"]
    assert xlsx_sc["mode"] == "lite"
    assert "=SUM(A1:B1)" in xlsx_sc["reference"]["summary_text"]

    docx_res = replies[3]["result"]
    assert docx_res["isError"] is False, docx_res
    docx_sc = docx_res["structuredContent"]
    assert docx_sc["mode"] == "lite"
    assert "Axum 双路由与零缓冲 SSE" in docx_sc["reference"]["summary_text"]

    pdf_res = replies[4]["result"]
    assert pdf_res["isError"] is False, pdf_res
    pdf_sc = pdf_res["structuredContent"]
    assert pdf_sc["mode"] == "lite"
    assert pdf_sc["reference"]["summary_text"].strip() != ""

    search_sc = replies[5]["result"]["structuredContent"]
    assert len(search_sc["hits"]) == 1

    # Inspect `plugin-boards.db` directly: extracted text is populated with content_base64 IS NULL
    lite_db_path = lite_dir / "plugin-boards.db"
    assert lite_db_path.is_file()
    with closing(sqlite3.connect(lite_db_path)) as conn:
        rows = conn.execute(
            "SELECT filename, content, content_base64 FROM references_staging ORDER BY created_at ASC, rowid ASC"
        ).fetchall()
    assert len(rows) == 3
    by_fname = {r[0]: (r[1], r[2]) for r in rows}
    assert "=SUM(A1:B1)" in by_fname["offline_formula.xlsx"][0]
    assert "W7900D-48GB" in by_fname["offline_formula.xlsx"][0]
    assert by_fname["offline_formula.xlsx"][1] is None
    assert "pensieve-server\tAxum 双路由与零缓冲 SSE" in by_fname["offline_table.docx"][0]
    assert by_fname["offline_table.docx"][1] is None
    assert by_fname["offline_sample.pdf"][0] == expected_pdf_text
    assert by_fname["offline_sample.pdf"][1] is None

    # Scrub ambient PENSIEVE_*/PLUGIN_* vars and verify seamless desktop `lite_sync` ingestion
    for key in list(os.environ):
        if key.startswith(("PENSIEVE_", "PLUGIN_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PENSIEVE_LITE_REGISTRY_PATH", str(registry_file))
    desktop_db = Database(tmp_path / "synced_main.db")
    try:
        sync_summary = sync_lite_stores_to_db(desktop_db)
        assert sync_summary["errors"] == []
        assert sync_summary["references_imported"] == 3
    finally:
        desktop_db.close()
