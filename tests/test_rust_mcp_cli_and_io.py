"""Cross-language E2E tests for Phase 1 Rust `pensieve-io` & `pensieve-cli` (MCP stdio + CLI + LiteStore -> lite_sync)."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

import pytest
import uvicorn

from server.db import Database
from server.lite_sync import sync_lite_stores_to_db
from server.main import create_app
from server.thinking_graph import (
    MockThinkingEngine,
    ThinkingEngineBundle,
    get_thinking_board,
)
from server.thinking_io import MAX_ARCHIVE_ENTRIES, export_board_payload, import_board_payload

ROOT = Path(__file__).resolve().parents[1]


def _scrubbed_base_env() -> dict[str, str]:
    """Return a copy of ``os.environ`` stripped of ambient ``PENSIEVE_*`` and ``PLUGIN_*`` keys."""
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PENSIEVE_", "PLUGIN_"))
    }


def _apply_scrubbed_process_env(overrides: dict[str, str | None]) -> dict[str, str | None]:
    """Scrub ambient ``PENSIEVE_*`` / ``PLUGIN_*`` keys from ``os.environ``, returning saved state."""
    keys_to_manage = {
        k for k in os.environ if k.startswith(("PENSIEVE_", "PLUGIN_"))
    } | set(overrides.keys())
    saved = {k: os.environ.get(k) for k in keys_to_manage}
    for k in keys_to_manage:
        new_val = overrides.get(k)
        if new_val is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = new_val
    return saved


def _restore_process_env(saved: dict[str, str | None]) -> None:
    for k, old_val in saved.items():
        if old_val is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = old_val


@contextmanager
def _isolated_process_env(**overrides: str | None) -> Iterator[None]:
    saved = _apply_scrubbed_process_env(overrides)
    try:
        yield
    finally:
        _restore_process_env(saved)


def _resolve_cargo_target_dir() -> Path:
    raw = os.environ.get("CARGO_TARGET_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return ROOT / "target"


ISOLATED_TARGET_DIR = _resolve_cargo_target_dir()


def _is_valid_pensieve_cli(path: Path) -> bool:
    if not path.is_file() or not os.access(path, os.X_OK):
        return False
    try:
        proc = subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=_scrubbed_base_env(),
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return (
        proc.returncode == 0
        and proc.stdout.strip().startswith("pensieve-cli ")
        and "stub" not in proc.stdout
    )


def _latest_workspace_rust_mtime() -> float:
    latest = 0.0
    for root_file in (ROOT / "Cargo.toml", ROOT / "Cargo.lock"):
        if root_file.is_file():
            latest = max(latest, root_file.stat().st_mtime)
    crates_dir = ROOT / "crates"
    for dirpath, _, filenames in os.walk(crates_dir):
        for fname in filenames:
            if fname in {"Cargo.toml", "tauri.conf.json"} or fname.endswith(".rs"):
                fpath = Path(dirpath) / fname
                latest = max(latest, fpath.stat().st_mtime)
    return latest


def locate_pensieve_cli_bin() -> Path:
    """Locate a fresh `pensieve-cli` binary or rebuild it into the resolved Cargo target dir."""
    exe_name = "pensieve-cli.exe" if os.name == "nt" else "pensieve-cli"
    explicit = os.environ.get("PENSIEVE_CLI_BIN", "").strip()
    if explicit:
        explicit_path = Path(explicit).expanduser()
        if not _is_valid_pensieve_cli(explicit_path):
            raise FileNotFoundError(f"PENSIEVE_CLI_BIN is invalid or not executable: {explicit_path}")
        return explicit_path

    target_dir = _resolve_cargo_target_dir()
    latest_src_mtime = _latest_workspace_rust_mtime()
    candidates: list[Path] = []
    for cand in (
        target_dir / "debug" / exe_name,
        target_dir / "release" / exe_name,
        ISOLATED_TARGET_DIR / "debug" / exe_name,
        ISOLATED_TARGET_DIR / "release" / exe_name,
        ROOT / "target" / "debug" / exe_name,
        ROOT / "target" / "release" / exe_name,
    ):
        if cand not in candidates:
            candidates.append(cand)

    for cand in candidates:
        if (
            cand.is_file()
            and cand.stat().st_mtime >= latest_src_mtime
            and _is_valid_pensieve_cli(cand)
        ):
            return cand

    base_env = _scrubbed_base_env()
    path_entries = [
        str(Path.home() / ".cargo" / "bin"),
        "/opt/homebrew/bin",
        base_env.get("PATH", ""),
    ]
    cargo_env = {
        **base_env,
        "PATH": os.pathsep.join(entry for entry in path_entries if entry),
        "CARGO_TARGET_DIR": str(target_dir),
    }
    venv_py = ROOT / ".venv" / "bin" / "python"
    if venv_py.is_file() and "PYO3_PYTHON" not in cargo_env:
        cargo_env["PYO3_PYTHON"] = str(venv_py)

    build_proc = subprocess.run(
        ["cargo", "build", "-p", "pensieve-cli"],
        cwd=str(ROOT),
        env=cargo_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
    )
    assert build_proc.returncode == 0, f"cargo build -p pensieve-cli failed:\n{build_proc.stderr}"
    built = target_dir / "debug" / exe_name
    assert _is_valid_pensieve_cli(built), f"Built binary invalid at {built}"
    return built


def _offline_env(tmp_path: Path, *, registry_path: Path | None = None) -> dict[str, str]:
    data_dir = tmp_path / "lite-data"
    server_data_dir = tmp_path / "offline-server-data"
    server_data_dir.mkdir(parents=True, exist_ok=True)
    env = {
        **_scrubbed_base_env(),
        "PENSIEVE_AGENT_TOKEN": "",
        "PENSIEVE_API_URL": "",
        "PENSIEVE_ENDPOINT_FILE": str(tmp_path / "nonexistent-endpoint.json"),
        "PENSIEVE_PLUGIN_DATA": str(data_dir),
        "PENSIEVE_DATA_DIR": str(server_data_dir),
    }
    if registry_path is not None:
        env["PENSIEVE_LITE_REGISTRY_PATH"] = str(registry_path)
    return env


def _serve_temp_api(tmp_path: Path):
    api_data_dir = tmp_path / "temp-api-data"
    api_data_dir.mkdir(parents=True, exist_ok=True)
    saved_env = _apply_scrubbed_process_env(
        {
            "PENSIEVE_DATA_DIR": str(api_data_dir),
            "PENSIEVE_DB": str(tmp_path / "rust-mcp-live.db"),
            "PENSIEVE_LITE_REGISTRY_PATH": str(tmp_path / "temp-api-lite-stores.json"),
            "PENSIEVE_PLUGIN_DATA": str(tmp_path / "mcp-plugin-dir"),
            "PENSIEVE_SMOKE_TEST": "1",
        }
    )
    try:
        app = create_app(db_path=tmp_path / "rust-mcp-live.db", auth_password="pw")
    except BaseException:
        _restore_process_env(saved_env)
        raise
    sock: socket.socket | None = None
    server: uvicorn.Server | None = None
    thread: threading.Thread | None = None
    try:
        if hasattr(app.state, "job_worker"):
            app.state.job_worker.stop()
        mock = MockThinkingEngine(step_delay_ms=0.0)
        app.state.thinking_engine = ThinkingEngineBundle(
            gate_client=mock,
            stream_client=mock,
            deep_stream_client=None,
        )
        raw_token = app.state.db.create_agent_token(
            "Rust MCP Test", ["read", "write", "ai", "screen"]
        )["raw_token"]

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

        endpoint_file = tmp_path / "agent-endpoint.json"
        endpoint_file.write_text(
            json.dumps(
                {"host": "127.0.0.1", "port": port, "pid": os.getpid(), "mode": "desktop"}
            ),
            encoding="utf-8",
        )

        server = uvicorn.Server(
            uvicorn.Config(
                app, host="127.0.0.1", port=port, log_level="error", access_log=False
            )
        )
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        thread.start()

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        deadline = time.monotonic() + 10.0
        ready = False
        last_error: Exception | str = "no response yet"
        while time.monotonic() < deadline:
            if not thread.is_alive():
                raise RuntimeError("Temporary Uvicorn server thread exited prematurely")
            try:
                with opener.open(f"http://127.0.0.1:{port}/api/health", timeout=1) as resp:
                    if resp.status == 200:
                        ready = True
                        break
                    last_error = f"HTTP {resp.status}"
            except (urllib.error.URLError, OSError, ValueError) as exc:
                last_error = exc
                time.sleep(0.05)

        if not ready:
            raise TimeoutError(
                f"Timed out waiting for http://127.0.0.1:{port}/api/health ({last_error!r})"
            )
    except BaseException:
        if server is not None:
            server.should_exit = True
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
            if thread.is_alive() and server is not None:
                server.force_exit = True
                thread.join(timeout=2)
        try:
            if sock is not None:
                sock.close()
        finally:
            try:
                if hasattr(app.state, "db"):
                    app.state.db.close()
            finally:
                _restore_process_env(saved_env)
        raise

    def stop() -> None:
        server.should_exit = True
        try:
            thread.join(timeout=5)
            if thread.is_alive():
                server.force_exit = True
                thread.join(timeout=2)
        finally:
            try:
                sock.close()
            finally:
                try:
                    app.state.db.close()
                finally:
                    _restore_process_env(saved_env)

    return app, port, raw_token, endpoint_file, stop


def test_cross_language_board_io_interop_and_security(tmp_path: Path) -> None:
    """Test 1: Rust <-> Python multi-format board I/O roundtrip + XXE & ZIP bomb rejection."""
    cli_bin = locate_pensieve_cli_bin()
    reg_path = tmp_path / "io-lite-stores.json"
    env = _offline_env(tmp_path, registry_path=reg_path)
    data_dir = tmp_path / "io-lite"

    ops = [
        {
            "op": "upsert_node",
            "id": "n1",
            "kind": "issue",
            "tag": "架构总控",
            "dev_status": "investigating",
            "label": "[0, 1] Rust/Python 双引擎 I/O 互操作验证",
            "parent_id": None,
            "pinned": True,
            "x": 20,
            "y": 40,
        },
        {
            "op": "upsert_node",
            "id": "n2",
            "kind": "fact",
            "tag": "边界事实",
            "dev_status": "pitfall",
            "label": "[P0] ZIP 解压需用 Read::take 限制真实字节数",
            "parent_id": "n1",
            "note": "crates/pensieve-io/src/import.rs:380",
        },
        {
            "op": "upsert_node",
            "id": "n3",
            "kind": "conclusion",
            "tag": "核验结论",
            "dev_status": "verified",
            "label": "外部格式导入强制 node_input 与 committed",
            "parent_id": "n1",
            "ai_review": "因果闭环完整，防止前端 prune.ts 误删子树",
        },
        {
            "op": "upsert_node",
            "id": "n4",
            "kind": "formula",
            "tag": "内存上界",
            "label": "流式解压内存消耗恒定上界",
            "parent_id": "n2",
            "latex": r"M_{\text{peak}} \le 32\text{ MiB}",
        },
        {
            "op": "upsert_node",
            "id": "n5",
            "kind": "source",
            "label": "OWASP XML Security Cheat Sheet",
            "parent_id": "n2",
        },
        {
            "op": "upsert_node",
            "id": "c_cand",
            "kind": "option",
            "label": "未确认候选卡片不应默认导出",
            "parent_id": "n1",
            "stage": "candidate",
        },
        {
            "op": "upsert_node",
            "id": "g_ghost",
            "kind": "ghost_question",
            "label": "待思考盲点不应默认导出",
            "parent_id": "n1",
        },
        {
            "op": "upsert_edge",
            "id": "er_5_3",
            "from": "n5",
            "to": "n3",
            "relation": "安全依据",
            "edge_kind": "reference_link",
        },
    ]

    create_proc = subprocess.run(
        [
            str(cli_bin),
            "--data-dir",
            str(data_dir),
            "open-board",
            "--title",
            "跨语言/互操作:测试",
            "--body",
            "正文快照内容",
            "--ops",
            json.dumps(ops, ensure_ascii=False),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=15,
    )
    assert create_proc.returncode == 0, create_proc.stderr
    created = json.loads(create_proc.stdout)
    board_id = created["board"]["board_id"]
    assert len(created["graph"]["nodes"]) == 7

    # 1A) Export all formats from Rust `pensieve-cli` -> validate & import via Python `server.thinking_io`
    export_dir = tmp_path / "rust_exports"
    export_dir.mkdir()

    for fmt, ext in [
        ("json", ".pensieve-board.json"),
        ("md", ".md"),
        ("xmind", ".xmind"),
        ("canvas", ".canvas"),
        ("opml", ".opml"),
        ("mermaid", ".mmd"),
        ("svg", ".svg"),
        ("dossier", ".dossier.md"),
    ]:
        out_file = export_dir / f"board_out{ext}"
        exp_proc = subprocess.run(
            [
                str(cli_bin),
                "--data-dir",
                str(data_dir),
                "export-board",
                board_id,
                "--format",
                fmt,
                "--out",
                str(out_file),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
        )
        assert exp_proc.returncode == 0, f"Rust export {fmt} failed: {exp_proc.stderr}"
        meta = json.loads(exp_proc.stdout)
        assert "/" not in meta["filename"] and "\\" not in meta["filename"]
        assert meta["filename"].endswith(ext)
        raw_bytes = out_file.read_bytes()
        assert len(raw_bytes) > 0

        if fmt in ("json", "md", "xmind", "canvas", "opml"):
            py_imported = import_board_payload(
                filename=meta["filename"],
                fmt=fmt,
                content_base64=base64.b64encode(raw_bytes).decode("ascii"),
            )
            # Invariant 3: default export excludes candidate & ghost_question (7 - 2 = 5 nodes)
            assert len(py_imported.graph["nodes"]) == 5, (
                f"Python import of Rust {fmt} had wrong node count"
            )
            labels = {n["label"] for n in py_imported.graph["nodes"]}
            assert "[0, 1] Rust/Python 双引擎 I/O 互操作验证" in labels
            assert "[P0] ZIP 解压需用 Read::take 限制真实字节数" in labels
            assert "未确认候选卡片不应默认导出" not in labels
            assert "待思考盲点不应默认导出" not in labels
            assert any(e.get("edge_kind") == "reference_link" for e in py_imported.graph["edges"])
            if fmt != "json":
                assert all(
                    n["origin"] == "node_input" and n["stage"] == "committed"
                    for n in py_imported.graph["nodes"]
                )
        elif fmt == "mermaid":
            mmd_text = raw_bytes.decode("utf-8")
            assert mmd_text.startswith("flowchart TD")
            assert "-.->" in mmd_text
            assert "未确认候选卡片不应默认导出" not in mmd_text
        elif fmt == "svg":
            svg_text = raw_bytes.decode("utf-8")
            svg_root = ET.fromstring(svg_text)
            assert svg_root.tag.endswith("svg")
            assert "未确认候选卡片不应默认导出" not in svg_text
        elif fmt == "dossier":
            dossier_text = raw_bytes.decode("utf-8")
            assert "Pensieve 研究与排障汇编" in dossier_text
            assert r"M_{\text{peak}} \le 32\text{ MiB}" in dossier_text

    # Verify `--include-candidates` includes all 7 nodes for JSON
    json_all_file = export_dir / "board_all.pensieve-board.json"
    exp_all = subprocess.run(
        [
            str(cli_bin),
            "--data-dir",
            str(data_dir),
            "export-board",
            board_id,
            "--format",
            "json",
            "--include-candidates",
            "--out",
            str(json_all_file),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=15,
    )
    assert exp_all.returncode == 0, exp_all.stderr
    py_all = import_board_payload(
        filename="board_all.pensieve-board.json", content_text=json_all_file.read_text("utf-8")
    )
    assert len(py_all.graph["nodes"]) == 7

    # 1B) Reverse direction: Export from Python `server.thinking_io.export_board_payload` -> import via `pensieve-cli import-board`
    py_graph = py_all.graph
    py_export_dir = tmp_path / "py_exports"
    py_export_dir.mkdir()
    for fmt in ("json", "md", "xmind", "canvas", "opml"):
        py_bytes, _, py_fname = export_board_payload(
            fmt=fmt,
            board_id="py-b1",
            title="Python导出供Rust导入",
            body="Python正文",
            graph=py_graph,
            include_candidates=(fmt == "json"),
        )
        fpath = py_export_dir / py_fname
        fpath.write_bytes(py_bytes)

        imp_proc = subprocess.run(
            [
                str(cli_bin),
                "--data-dir",
                str(data_dir),
                "import-board",
                str(fpath),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
        )
        assert imp_proc.returncode == 0, f"Rust import of Python {fmt} failed: {imp_proc.stderr}"
        imp_res = json.loads(imp_proc.stdout)
        assert imp_res["ok"] is True
        assert imp_res["source_format"] == fmt
        expected_cnt = 7 if fmt == "json" else 5
        assert len(imp_res["graph"]["nodes"]) == expected_cnt
        if fmt != "json":
            assert all(
                n["origin"] == "node_input" and n["stage"] == "committed"
                for n in imp_res["graph"]["nodes"]
            )

    # 1C) Security checks: Malicious OPML (XXE DOCTYPE / ENTITY) & Oversized XMind ZIP bomb rejection
    xxe_opml = tmp_path / "malicious.opml"
    xxe_opml.write_text(
        '<?xml version="1.0"?>\n<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>\n'
        '<opml version="2.0"><body><outline text="&xxe;" /></body></opml>',
        encoding="utf-8",
    )
    xxe_proc = subprocess.run(
        [str(cli_bin), "--data-dir", str(data_dir), "import-board", str(xxe_opml)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=15,
    )
    assert xxe_proc.returncode != 0
    assert "DOCTYPE" in xxe_proc.stderr or "安全" in xxe_proc.stderr

    # Entry-count ZIP bomb (> 64 entries)
    many_entries_xmind = tmp_path / "many_entries.xmind"
    buf_entries = io.BytesIO()
    with zipfile.ZipFile(buf_entries, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("content.json", "[]")
        for idx in range(MAX_ARCHIVE_ENTRIES + 5):
            zf.writestr(f"junk_{idx}.txt", "x")
    many_entries_xmind.write_bytes(buf_entries.getvalue())

    entries_proc = subprocess.run(
        [str(cli_bin), "--data-dir", str(data_dir), "import-board", str(many_entries_xmind)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=15,
    )
    assert entries_proc.returncode != 0

    # Deflate expansion ZIP bomb (> 32 MiB uncompressed inside tiny < 200 KiB archive)
    deflate_bomb_xmind = tmp_path / "deflate_bomb.xmind"
    buf_bomb = io.BytesIO()
    with zipfile.ZipFile(buf_bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("content.json", b" " * (33 * 1024 * 1024))
    assert len(buf_bomb.getvalue()) < 256 * 1024
    deflate_bomb_xmind.write_bytes(buf_bomb.getvalue())

    bomb_proc = subprocess.run(
        [str(cli_bin), "--data-dir", str(data_dir), "import-board", str(deflate_bomb_xmind)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=15,
    )
    assert bomb_proc.returncode != 0
    assert "32 MiB" in bomb_proc.stderr or "安全" in bomb_proc.stderr


def test_live_mcp_stdio_end_to_end_and_ssrf_guard(tmp_path: Path) -> None:
    """Test 2: Real Uvicorn FastAPI server + `pensieve-cli mcp` JSON-RPC 2.0 E2E + SSRF guard."""
    cli_bin = locate_pensieve_cli_bin()
    app, _port, raw_token, endpoint_file, stop = _serve_temp_api(tmp_path)
    try:
        mcp_data_dir = tmp_path / "mcp-plugin-dir"
        isolated_data_dir = tmp_path / "mcp-server-data"
        isolated_data_dir.mkdir(parents=True, exist_ok=True)
        env = {
            **_scrubbed_base_env(),
            "PENSIEVE_AGENT_TOKEN": raw_token,
            "PENSIEVE_ENDPOINT_FILE": str(endpoint_file),
            "PENSIEVE_API_URL": "",
            "PENSIEVE_LITE_REGISTRY_PATH": str(tmp_path / "mcp-lite-stores.json"),
            "PENSIEVE_DATA_DIR": str(isolated_data_dir),
            "PENSIEVE_PLUGIN_DATA": str(mcp_data_dir),
        }

        # Step A: initialize, notification (must produce zero stdout reply), ping, tools/list,
        # pensieve_get_context, pensieve_upsert_board, unknown/method
        batch_1 = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "pensieve_get_context", "arguments": {}},
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "pensieve_upsert_board",
                    "arguments": {
                        "title": "Rust Live MCP 画板",
                        "body": "验证 Rust 二进制与 FastAPI 实时联调。",
                    },
                },
            },
            {"jsonrpc": "2.0", "id": 6, "method": "unknown/method"},
        ]
        stdin_1 = "\n".join(json.dumps(msg, ensure_ascii=False) for msg in batch_1) + "\n"
        proc_1 = subprocess.run(
            [str(cli_bin), "mcp", "--data-dir", str(mcp_data_dir)],
            input=stdin_1,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=20,
        )
        assert proc_1.returncode == 0, proc_1.stderr
        lines_1 = [json.loads(line) for line in proc_1.stdout.splitlines() if line.strip()]
        # Exact 6 responses: notifications/initialized emitted ZERO stdout lines!
        assert len(lines_1) == 6
        by_id_1 = {msg["id"]: msg for msg in lines_1}
        assert set(by_id_1.keys()) == {1, 2, 3, 4, 5, 6}

        assert by_id_1[1]["result"]["protocolVersion"] == "2025-06-18"
        assert by_id_1[2]["result"] == {}

        tools = by_id_1[3]["result"]["tools"]
        tool_names = {t["name"] for t in tools}
        assert {
            "pensieve_get_context",
            "pensieve_upsert_board",
            "pensieve_read_board",
            "pensieve_open_board",
        } <= tool_names

        assert by_id_1[4]["result"]["isError"] is False
        assert by_id_1[4]["result"]["structuredContent"]["token_label"] == "Rust MCP Test"

        upsert_res = by_id_1[5]["result"]["structuredContent"]
        assert upsert_res["created"] is True
        live_board_id = upsert_res["board"]["board_id"]

        assert by_id_1[6]["error"]["code"] == -32601

        # Step B: Call pensieve_attach_reference (local file_path hydrated client-side before /mcp/call),
        # pensieve_read_board + resources/list + resources/read over MCP stdio
        local_ref_md = tmp_path / "live-mcp-attached.md"
        local_ref_md.write_text(
            "# RadixAttention 设计摘要\n\n客户端先读取本地 file_path 并填充文本后再调用远端 MCP。\n",
            encoding="utf-8",
        )
        batch_2 = [
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {
                    "name": "pensieve_attach_reference",
                    "arguments": {
                        "board_id": live_board_id,
                        "file_path": str(local_ref_md),
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "pensieve_read_board",
                    "arguments": {"board_id": live_board_id},
                },
            },
            {"jsonrpc": "2.0", "id": 11, "method": "resources/list"},
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "resources/read",
                "params": {"uri": "ui://pensieve/board.html"},
            },
        ]
        proc_2 = subprocess.run(
            [str(cli_bin), "mcp", "--data-dir", str(mcp_data_dir)],
            input="\n".join(json.dumps(m, ensure_ascii=False) for m in batch_2) + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=20,
        )
        assert proc_2.returncode == 0, proc_2.stderr
        by_id_2 = {
            m["id"]: m
            for m in (json.loads(ln) for ln in proc_2.stdout.splitlines() if ln.strip())
        }
        assert by_id_2[9]["result"]["isError"] is False, by_id_2[9]
        attach_sc = by_id_2[9]["result"]["structuredContent"]
        assert attach_sc["ok"] is True

        read_sc = by_id_2[10]["result"]["structuredContent"]
        assert read_sc["board"]["board_id"] == live_board_id
        assert read_sc["board"]["title"] == "Rust Live MCP 画板"
        assert "实时联调" in read_sc["board"]["body"]
        assert len(read_sc["references"]) == 1
        assert read_sc["references"][0]["title"] == "live-mcp-attached"
        assert by_id_2[11]["result"]["resources"][0]["uri"] == "ui://pensieve/board.html"
        assert by_id_2[12]["result"]["contents"][0]["mimeType"] == "text/html;profile=mcp-app"

        # Confirm board truly persisted in live FastAPI main DB
        live_stored = get_thinking_board(app.state.db, live_board_id)
        assert live_stored["board_id"] == live_board_id
        assert live_stored["title"] == "Rust Live MCP 画板"

        # Step C: SSRF guard strictly blocks sending Bearer token to non-loopback PENSIEVE_API_URL
        ssrf_env = {
            **env,
            "PENSIEVE_API_URL": "http://198.51.100.42:8095",
        }
        ssrf_proc = subprocess.run(
            [str(cli_bin), "context"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=ssrf_env,
            timeout=10,
        )
        assert ssrf_proc.returncode != 0
        assert "回环" in ssrf_proc.stderr or "安全拦截" in ssrf_proc.stderr
    finally:
        stop()


def test_offline_lite_store_merges_cleanly_into_desktop_lite_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test 3: Offline Rust `LiteStore` (`plugin-boards.db`) -> Python `sync_lite_stores_to_db` E2E merge."""
    cli_bin = locate_pensieve_cli_bin()
    lite_dir = tmp_path / "lite"
    registry_file = tmp_path / "lite-stores.json"
    env = _offline_env(tmp_path, registry_path=registry_file)

    # 1. Create a board with structured IBIS cards in offline mode
    ops = [
        {
            "op": "upsert_node",
            "id": "root_issue",
            "kind": "issue",
            "tag": "离线建板",
            "dev_status": "located",
            "label": "无桌面端时通过 Rust LiteStore 写入 SQLite",
            "parent_id": None,
        },
        {
            "op": "upsert_node",
            "id": "sub_conc",
            "kind": "conclusion",
            "tag": "同步契约",
            "dev_status": "verified",
            "label": "桌面端启动时由 lite_sync 幂等合入主库",
            "parent_id": "root_issue",
            "note": "server/lite_sync.py:sync_lite_stores_to_db",
        },
        {
            "op": "upsert_node",
            "id": "sub_formula",
            "kind": "formula",
            "tag": "复杂度",
            "label": "增量同步扫描复杂度",
            "parent_id": "root_issue",
            "latex": r"O(\Delta C + \Delta R)",
        },
    ]
    open_proc = subprocess.run(
        [
            str(cli_bin),
            "--data-dir",
            str(lite_dir),
            "open-board",
            "--title",
            "Rust 离线副库合入主库验证",
            "--body",
            "第一段离线思考记录。",
            "--ops",
            json.dumps(ops, ensure_ascii=False),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=15,
    )
    assert open_proc.returncode == 0, open_proc.stderr
    opened = json.loads(open_proc.stdout)
    assert opened["mode"] == "lite"
    board_id = opened["board"]["board_id"]

    # Append body text via upsert-board (creates save_seq=2 checkpoint!)
    upsert_proc = subprocess.run(
        [
            str(cli_bin),
            "--data-dir",
            str(lite_dir),
            "upsert-board",
            "--board-id",
            board_id,
            "--body",
            "第二段追加正文。",
            "--mode",
            "append",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=15,
    )
    assert upsert_proc.returncode == 0, upsert_proc.stderr

    # 2. Add an inbox document in offline mode
    inbox_proc = subprocess.run(
        [
            str(cli_bin),
            "--data-dir",
            str(lite_dir),
            "add-inbox",
            "--title",
            "Rust MCP 架构设计备忘",
            "--content",
            "离线副库使用 journal_mode=DELETE 单文件事务，主库以 mode=ro 只读扫描合入。",
            "--kb-mode",
            "sidecar",
            "--source-path",
            "docs/architecture/rust-mcp.md",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=15,
    )
    assert inbox_proc.returncode == 0, inbox_proc.stderr
    inbox_res = json.loads(inbox_proc.stdout)
    assert inbox_res["added"] == 1
    assert inbox_res["doc_id"].startswith("liteinbox-")

    # Verify offline search-knowledge & read-board outline view
    search_proc = subprocess.run(
        [str(cli_bin), "--data-dir", str(lite_dir), "search-knowledge", "幂等合入"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=15,
    )
    assert search_proc.returncode == 0, search_proc.stderr
    assert len(json.loads(search_proc.stdout)["hits"]) >= 1

    assert registry_file.is_file()
    reg_payload = json.loads(registry_file.read_text(encoding="utf-8"))
    assert len(reg_payload["stores"]) == 1
    assert Path(reg_payload["stores"][0]["path"]).name == "plugin-boards.db"

    # 3. Merge into fresh desktop Database via Python `sync_lite_stores_to_db`
    #    with all ambient PENSIEVE_* / PLUGIN_* variables scrubbed and restored cleanly.
    with _isolated_process_env(
        PENSIEVE_LITE_REGISTRY_PATH=str(registry_file),
        PENSIEVE_PLUGIN_DATA="",
    ):
        db = Database(tmp_path / "main.db")
        try:
            summary = sync_lite_stores_to_db(db)
            assert summary["errors"] == [], f"Unexpected lite_sync errors: {summary['errors']}"
            assert summary["conflicts"] == [], (
                f"Unexpected lite_sync conflicts: {summary['conflicts']}"
            )
            assert summary["scanned_stores"] == 1
            assert summary["boards_created"] == 1
            assert summary["checkpoints_imported"] == 2
            assert summary["inbox_imported"] == 1

            merged_board = get_thinking_board(db, board_id)
            assert merged_board is not None
            assert merged_board["title"] == "Rust 离线副库合入主库验证"
            assert "第一段离线思考记录。" in merged_board["body"]
            assert "第二段追加正文。" in merged_board["body"]

            ckpt_row = db._conn.execute(
                "SELECT graph_json FROM thought_checkpoints WHERE diary_id = ? AND status = 'active' ORDER BY logical_seq DESC LIMIT 1",
                (board_id,),
            ).fetchone()
            assert ckpt_row is not None
            merged_graph = json.loads(ckpt_row["graph_json"])
            assert len(merged_graph["nodes"]) == 3
            assert {n["id"] for n in merged_graph["nodes"]} == {
                "root_issue",
                "sub_conc",
                "sub_formula",
            }

            doc_row = db._conn.execute(
                "SELECT title, content FROM inbox_documents WHERE title = ? LIMIT 1",
                ("Rust MCP 架构设计备忘",),
            ).fetchone()
            assert doc_row is not None
            assert "journal_mode=DELETE" in doc_row["content"]

            # Second sync must be a clean no-op
            summary_2 = sync_lite_stores_to_db(db)
            assert summary_2["errors"] == []
            assert summary_2["boards_created"] == 0
            assert summary_2["boards_updated"] == 0
            assert summary_2["checkpoints_imported"] == 0
            assert summary_2["inbox_imported"] == 0
        finally:
            db.close()

    # 4A. Temp-path guard verification WITHOUT PENSIEVE_SMOKE_TEST:
    # `is_temp_test_store_path` alone MUST block temp stores from touching ~/.pensieve/lite-stores.json
    real_user_reg = Path.home() / ".pensieve" / "lite-stores.json"
    before_bytes = real_user_reg.read_bytes() if real_user_reg.is_file() else None

    unreg_env = _offline_env(tmp_path, registry_path=None)
    unreg_env.pop("PENSIEVE_SMOKE_TEST", None)
    guard_temp_proc = subprocess.run(
        [
            str(cli_bin),
            "--data-dir",
            str(tmp_path / "ephemeral-temp-guard"),
            "upsert-board",
            "--title",
            "临时路径守卫独立拦截验证",
            "--body",
            "is_temp_test_store_path check without PENSIEVE_SMOKE_TEST",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=unreg_env,
        timeout=15,
    )
    assert guard_temp_proc.returncode == 0, guard_temp_proc.stderr
    after_temp_bytes = real_user_reg.read_bytes() if real_user_reg.is_file() else None
    assert after_temp_bytes == before_bytes

    # 4B. Separate PENSIEVE_SMOKE_TEST=1 guard verification
    smoke_env = _offline_env(tmp_path, registry_path=None)
    smoke_env["PENSIEVE_SMOKE_TEST"] = "1"
    guard_smoke_proc = subprocess.run(
        [
            str(cli_bin),
            "--data-dir",
            str(tmp_path / "ephemeral-smoke"),
            "upsert-board",
            "--title",
            "临时冒烟画板不入全局注册表",
            "--body",
            "PENSIEVE_SMOKE_TEST=1 guard check",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=smoke_env,
        timeout=15,
    )
    assert guard_smoke_proc.returncode == 0, guard_smoke_proc.stderr
    after_smoke_bytes = real_user_reg.read_bytes() if real_user_reg.is_file() else None
    assert after_smoke_bytes == before_bytes


def test_ambient_pensieve_and_plugin_env_scrubbing_and_workspace_mtime_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test: poison ambient PENSIEVE_* / PLUGIN_* variables never leak into test helpers."""
    cli_bin = locate_pensieve_cli_bin()

    poison_plugin_data = tmp_path / "poison-plugin-data"
    poison_plugin_data.mkdir()
    monkeypatch.setenv("PENSIEVE_MAINTENANCE", "1")
    monkeypatch.setenv("PENSIEVE_AUTH_PASSWORD_FILE", str(tmp_path / "missing-pw-file.txt"))
    monkeypatch.setenv("PLUGIN_ROOT", str(tmp_path / "poison-plugin-root"))
    monkeypatch.setenv("PLUGIN_DATA", str(poison_plugin_data))

    scrubbed = _scrubbed_base_env()
    assert not any(k.startswith(("PENSIEVE_", "PLUGIN_")) for k in scrubbed)

    off_env = _offline_env(tmp_path)
    assert "PENSIEVE_MAINTENANCE" not in off_env
    assert "PLUGIN_ROOT" not in off_env
    assert "PLUGIN_DATA" not in off_env

    # _serve_temp_api must scrub PENSIEVE_MAINTENANCE=1 during startup/requests and restore afterward
    app, port, _tok, _ep, stop = _serve_temp_api(tmp_path / "ambient-api")
    try:
        assert os.environ.get("PENSIEVE_MAINTENANCE") is None
        assert os.environ.get("PLUGIN_DATA") is None
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/api/meta", timeout=3) as resp:
            assert resp.status == 200
            meta = json.loads(resp.read().decode("utf-8"))
            assert meta.get("maintenance") is not True
    finally:
        stop()

    # Ambient poison vars restored identically after stop()
    assert os.environ.get("PENSIEVE_MAINTENANCE") == "1"
    assert os.environ.get("PLUGIN_DATA") == str(poison_plugin_data)

    # CARGO_TARGET_DIR resolution & workspace-wide mtime check across sibling crates
    custom_target = tmp_path / "custom-cargo-target"
    monkeypatch.setenv("CARGO_TARGET_DIR", str(custom_target))
    assert _resolve_cargo_target_dir() == custom_target

    ws_mtime = _latest_workspace_rust_mtime()
    io_src = ROOT / "crates" / "pensieve-io" / "src" / "lib.rs"
    domain_src = ROOT / "crates" / "pensieve-domain" / "src" / "lib.rs"
    assert ws_mtime >= io_src.stat().st_mtime
    assert ws_mtime >= domain_src.stat().st_mtime
    assert cli_bin.is_file()
