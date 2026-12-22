"""验证 tools/pensieve_agent.py 的 MCP stdio JSON-RPC 2.0 协议与 CLI 子命令。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading

import uvicorn

from server.main import create_app
from server.thinking_graph import MockThinkingEngine, ThinkingEngineBundle

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "tools" / "pensieve_agent.py"


def _serve_temp_api(tmp_path):
    app = create_app(db_path=tmp_path / "mcp-cli.db", auth_password="pw")
    mock = MockThinkingEngine(step_delay_ms=0.0)
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=mock,
        stream_client=mock,
        deep_stream_client=None,
    )
    raw_token = app.state.db.create_agent_token("MCP Test", ["read", "write", "ai", "screen"])["raw_token"]

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]

    endpoint_file = tmp_path / "agent-endpoint.json"
    endpoint_file.write_text(
        json.dumps({"host": "127.0.0.1", "port": port, "pid": os.getpid(), "mode": "desktop"}),
        encoding="utf-8",
    )

    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False)
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()

    # 等待服务就绪
    import time
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            with opener.open(f"http://127.0.0.1:{port}/api/health", timeout=1) as resp:
                if resp.status == 200:
                    break
        except Exception:
            time.sleep(0.05)

    def stop():
        server.should_exit = True
        thread.join(timeout=5)
        sock.close()
        app.state.db.close()

    return port, raw_token, endpoint_file, stop


def test_mcp_stdio_protocol_and_cli_end_to_end(tmp_path):
    _port, raw_token, endpoint_file, stop = _serve_temp_api(tmp_path)
    try:
        env = {
            **os.environ,
            "PENSIEVE_AGENT_TOKEN": raw_token,
            "PENSIEVE_ENDPOINT_FILE": str(endpoint_file),
            "PENSIEVE_API_URL": "",
        }
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "pensieve_get_context", "arguments": {}}},
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "pensieve_upsert_board",
                    "arguments": {"title": "MCP 画板", "body": "应该优先支持本地 MCP 还是云端网关？方案 A 是本地 MCP。"},
                },
            },
            {"jsonrpc": "2.0", "id": 6, "method": "unknown/method"},
        ]
        stdin_payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n"
        proc = subprocess.run(
            [sys.executable, str(BRIDGE), "mcp"],
            input=stdin_payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=20,
        )
        assert proc.returncode == 0, proc.stderr
        responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        by_id = {msg["id"]: msg for msg in responses}

        # notification 绝不回包
        assert set(by_id.keys()) == {1, 2, 3, 4, 5, 6}
        assert by_id[1]["result"]["protocolVersion"] == "2025-03-26"
        assert by_id[2]["result"] == {}

        tools = by_id[3]["result"]["tools"]
        tool_names = {t["name"] for t in tools}
        assert {
            "pensieve_open_board",
            "pensieve_push_cards",
            "pensieve_get_context",
            "pensieve_read_board",
            "pensieve_upsert_board",
            "pensieve_add_inbox",
            "pensieve_append_diary",
            "pensieve_generate_cards",
            "pensieve_diverge_card",
            "pensieve_summarize",
            "pensieve_capture_screenshot",
            "pensieve_app_list_boards",
            "pensieve_app_read_board",
            "pensieve_app_save_graph",
            "pensieve_app_import_board",
            "pensieve_app_export_board",
        } == tool_names
        for tool in tools:
            assert tool["inputSchema"]["type"] == "object"

        assert by_id[4]["result"]["isError"] is False
        assert by_id[4]["result"]["structuredContent"]["token_label"] == "MCP Test"

        board_res = by_id[5]["result"]["structuredContent"]
        board_id = board_res["board"]["board_id"]
        assert board_res["created"] is True

        assert by_id[6]["error"]["code"] == -32601

        # CLI doctor + generate-cards + install-skill
        doc_res = subprocess.run(
            [sys.executable, str(BRIDGE), "doctor"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
        )
        assert doc_res.returncode == 0, doc_res.stderr
        doc_json = json.loads(doc_res.stdout)
        assert doc_json["ok"] is True
        assert raw_token not in doc_res.stdout

        gen_res = subprocess.run(
            [sys.executable, str(BRIDGE), "generate-cards", "--board-id", board_id, "--persist-board-id", board_id],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=20,
        )
        assert gen_res.returncode == 0, gen_res.stderr
        gen_json = json.loads(gen_res.stdout)
        assert gen_json["persisted"] is True
        assert len(gen_json["nodes"]) >= 1

        skill_dir = tmp_path / "claude-skills" / "pensieve"
        skill_res = subprocess.run(
            [sys.executable, str(BRIDGE), "install-skill", "--target", str(skill_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
        )
        assert skill_res.returncode == 0, skill_res.stderr
        assert (skill_dir / "SKILL.md").is_file()
    finally:
        stop()


def test_mcp_app_resources_and_lite_mode_without_desktop(tmp_path):
    """无桌面端/无 Token 时自动回退到独立轻量 SQLite 库，并支持 MCP App 资源与导入导出。"""
    data_dir = tmp_path / "plugin-data"
    env = {
        **os.environ,
        "PENSIEVE_AGENT_TOKEN": "",
        "PENSIEVE_API_URL": "",
        "PENSIEVE_ENDPOINT_FILE": str(tmp_path / "missing-endpoint.json"),
        "PENSIEVE_PLUGIN_DATA": str(data_dir),
    }
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        {"jsonrpc": "2.0", "id": 2, "method": "resources/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "ui://pensieve/board.html"}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "pensieve_open_board", "arguments": {}}},
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "pensieve_push_cards",
                "arguments": {
                    "title": "独立库推演画板",
                    "ops": [
                        {"op": "upsert_node", "id": "r1", "kind": "issue", "label": "插件离线可用", "parent_id": None},
                        {"op": "upsert_node", "id": "r2", "kind": "conclusion", "label": "自动回退 sqlite3", "parent_id": "r1"},
                    ],
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "pensieve_app_import_board",
                "arguments": {
                    "filename": "outline.md",
                    "content_text": "# [议题] 导出验证\n\n- [方案] MCP Apps\n- [行动] 打包插件\n",
                },
            },
        },
    ]
    proc = subprocess.run(
        [sys.executable, str(BRIDGE), "mcp", "--data-dir", str(data_dir)],
        input="\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    by_id = {m["id"]: m for m in (json.loads(line) for line in proc.stdout.splitlines() if line.strip())}

    assert by_id[1]["result"]["capabilities"]["tools"] == {"listChanged": True}
    assert by_id[1]["result"]["capabilities"]["resources"] == {"listChanged": True}
    resources = by_id[2]["result"]["resources"]
    assert resources[0]["uri"] == "ui://pensieve/board.html"
    assert resources[0]["mimeType"] == "text/html;profile=mcp-app"

    html_item = by_id[3]["result"]["contents"][0]
    assert html_item["mimeType"] == "text/html;profile=mcp-app"
    assert len(html_item["text"]) > 100_000

    opened = by_id[4]["result"]["structuredContent"]
    assert opened["mode"] == "lite"
    assert opened["board"]["board_id"].startswith("board-")

    pushed = by_id[5]["result"]["structuredContent"]
    assert pushed["mode"] == "lite"
    assert pushed["applied_ops"] == 2
    assert len(pushed["graph"]["nodes"]) == 2

    imported = by_id[6]["result"]["structuredContent"]
    assert imported["mode"] == "lite"
    assert imported["source_format"] == "md"
    imp_board_id = imported["board"]["board_id"]

    # 第二次会话验证持久化并导出 XMind / Mermaid
    export_req = [
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "pensieve_app_export_board", "arguments": {"board_id": imp_board_id, "format": "xmind"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "pensieve_app_export_board", "arguments": {"board_id": imp_board_id, "format": "mermaid"}},
        },
    ]
    proc2 = subprocess.run(
        [sys.executable, str(BRIDGE), "mcp", "--data-dir", str(data_dir)],
        input="\n".join(json.dumps(r, ensure_ascii=False) for r in export_req) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )
    assert proc2.returncode == 0, proc2.stderr
    by_id2 = {m["id"]: m for m in (json.loads(line) for line in proc2.stdout.splitlines() if line.strip())}
    xmind_out = by_id2[10]["result"]["structuredContent"]
    assert xmind_out["filename"].endswith(".xmind")
    assert xmind_out["content_base64"]
    mmd_out = by_id2[11]["result"]["structuredContent"]
    assert "flowchart TD" in mmd_out["content_text"]

    # 离线 lite 模式同样支持 pensieve_capture_screenshot(target="board", format="svg")
    svg_req = [
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "pensieve_capture_screenshot",
                "arguments": {"target": "board", "board_id": imp_board_id, "format": "svg", "theme": "dark"},
            },
        }
    ]
    proc3 = subprocess.run(
        [sys.executable, str(BRIDGE), "mcp", "--data-dir", str(data_dir)],
        input="\n".join(json.dumps(r, ensure_ascii=False) for r in svg_req) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )
    assert proc3.returncode == 0, proc3.stderr
    svg_res = json.loads(proc3.stdout.splitlines()[0])["result"]
    assert svg_res["isError"] is False
    assert svg_res["structuredContent"]["mode"] == "lite"
    assert svg_res["structuredContent"]["mime_type"] == "image/svg+xml"
    assert "<svg " in svg_res["structuredContent"]["svg"]


def test_mcp_screenshot_returns_native_image_block_and_cli_saves_file(tmp_path, monkeypatch):
    """验证 MCP 截图返回标准 image + text 混合内容块（不重复塞 base64 到 text），以及 CLI --out 落盘。"""
    import base64
    from http.server import BaseHTTPRequestHandler, HTTPServer

    fake_png_bytes = b"\x89PNG\r\n\x1a\nmcp-image-test"
    fake_png_b64 = base64.b64encode(fake_png_bytes).decode("ascii")
    cap_token = "cap_mcp_test_secret_0123456789"

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("content-length") or 0)
            _ = self.rfile.read(length) if length > 0 else b"{}"
            assert self.headers.get("x-pensieve-capture-token") == cap_token
            out = json.dumps({
                "ok": True,
                "target": "window",
                "format": "png",
                "mime_type": "image/png",
                "width": 1024,
                "height": 768,
                "bytes": len(fake_png_bytes),
                "route": "/write?board=board-1",
                "theme": "light",
                "window_state": "normal",
                "captured_at": "2026-12-22T00:00:00Z",
                "image_base64": fake_png_b64,
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(out)

    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    bridge_port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    monkeypatch.setenv("PENSIEVE_DESKTOP_CAPTURE_URL", f"http://127.0.0.1:{bridge_port}")
    monkeypatch.setenv("PENSIEVE_DESKTOP_CAPTURE_TOKEN", cap_token)
    _port, raw_token, endpoint_file, stop = _serve_temp_api(tmp_path)
    try:
        env = {
            **os.environ,
            "PENSIEVE_AGENT_TOKEN": raw_token,
            "PENSIEVE_ENDPOINT_FILE": str(endpoint_file),
            "PENSIEVE_API_URL": "",
        }
        req = {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {"name": "pensieve_capture_screenshot", "arguments": {"target": "window", "format": "png"}},
        }
        proc = subprocess.run(
            [sys.executable, str(BRIDGE), "mcp"],
            input=json.dumps(req, ensure_ascii=False) + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=20,
        )
        assert proc.returncode == 0, proc.stderr
        msg = json.loads(proc.stdout.splitlines()[0])["result"]
        assert msg["isError"] is False
        assert len(msg["content"]) == 2
        assert msg["content"][0] == {"type": "image", "data": fake_png_b64, "mimeType": "image/png"}
        assert msg["content"][1]["type"] == "text"
        assert "image_base64" not in msg["content"][1]["text"]
        assert "image_base64" not in msg["structuredContent"]
        assert msg["structuredContent"]["width"] == 1024

        out_png = tmp_path / "shot.png"
        cli = subprocess.run(
            [sys.executable, str(BRIDGE), "screenshot", "--target", "window", "--out", str(out_png)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=20,
        )
        assert cli.returncode == 0, cli.stderr
        cli_meta = json.loads(cli.stdout)
        assert cli_meta["saved_to"] == str(out_png)
        assert "image_base64" not in cli_meta
        assert out_png.read_bytes() == fake_png_bytes
    finally:
        stop()
        httpd.shutdown()
        httpd.server_close()


def test_mcp_hot_reload_list_changed_and_zero_update_new_tool(tmp_path):
    """验证后端热更新后，持久运行中的安装端无需重启即可推送 list_changed 并透传调用全新工具与新版 UI。"""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import queue
    import time

    state = {
        "version": "v1_hash_00000001",
        "html": "<html><body>board-v1</body></html>",
        "tools": [
            {
                "name": "pensieve_v1_only",
                "description": "v1 tool",
                "inputSchema": {"type": "object", "properties": {}},
            }
        ],
    }

    class _HotReloadHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            if self.path == "/api/agent/v1/mcp/manifest":
                payload = {
                    "ok": True,
                    "manifest_version": state["version"],
                    "server_version": "0.3.0",
                    "tools": state["tools"],
                    "resources": [
                        {
                            "uri": "ui://pensieve/board.html",
                            "name": "Pensieve 思考画板",
                            "description": "hot reload board",
                            "mimeType": "text/html;profile=mcp-app",
                        }
                    ],
                    "app_html_available": True,
                }
            elif self.path == "/api/agent/v1/mcp/resources/board-html":
                payload = {
                    "ok": True,
                    "uri": "ui://pensieve/board.html",
                    "mime_type": "text/html;profile=mcp-app",
                    "html": state["html"],
                    "sha256": "0" * 64,
                }
            else:
                self.send_response(404)
                self.end_headers()
                return
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("content-length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if self.path == "/api/agent/v1/mcp/call" and body.get("name") == "pensieve_future_tool":
                out = {
                    "ok": True,
                    "content": [{"type": "text", "text": f"future:{body.get('arguments', {}).get('topic', '')}"}],
                    "structured_content": {"echo": body.get("arguments", {}).get("topic", ""), "from_backend": "v2"},
                    "is_error": False,
                }
                raw = json.dumps(out, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

    httpd = HTTPServer(("127.0.0.1", 0), _HotReloadHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    env = {
        **os.environ,
        "PENSIEVE_AGENT_TOKEN": "psv_hot_reload_test_token",
        "PENSIEVE_API_URL": f"http://127.0.0.1:{port}",
        "PENSIEVE_MCP_WATCH_INTERVAL": "0.1",
    }
    proc = subprocess.Popen(
        [sys.executable, str(BRIDGE), "mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
        env=env,
    )

    msg_queue: queue.Queue[dict | None] = queue.Queue()

    def _stdout_reader() -> None:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if line:
                msg_queue.put(json.loads(line))
        msg_queue.put(None)

    reader_thread = threading.Thread(target=_stdout_reader, daemon=True)
    reader_thread.start()

    def _send(obj: dict) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    def _read_msg(timeout: float = 5.0) -> dict:
        try:
            item = msg_queue.get(timeout=timeout)
        except queue.Empty:
            raise AssertionError(
                f"等待 MCP stdout 超时（stderr={proc.stderr.read() if proc.poll() is not None else ''}）"
            ) from None
        assert item is not None, "MCP 进程提前退出"
        return item

    try:
        # 1. 初始化 + 拉取 v1 清单与资源
        _send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        init_res = _read_msg()
        assert init_res["result"]["capabilities"]["tools"] == {"listChanged": True}
        assert init_res["result"]["capabilities"]["resources"] == {"listChanged": True}

        _send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        v1_tools = _read_msg()
        assert [t["name"] for t in v1_tools["result"]["tools"]] == ["pensieve_v1_only"]

        _send({"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "ui://pensieve/board.html"}})
        v1_html = _read_msg()
        assert v1_html["result"]["contents"][0]["text"] == "<html><body>board-v1</body></html>"

        # 2. 后端热更新至 v2：新增本地桥接脚本从未硬编码过的新工具 + 新版 HTML
        state["tools"] = [
            *state["tools"],
            {
                "name": "pensieve_future_tool",
                "description": "hot-added backend tool",
                "inputSchema": {"type": "object", "properties": {"topic": {"type": "string"}}},
            },
        ]
        state["html"] = "<html><body>board-v2-hot-updated</body></html>"
        state["version"] = "v2_hash_00000002"

        # 3. 无需重启子进程，自动收到两条 MCP 变更通知
        noticed_methods: set[str] = set()
        deadline = time.monotonic() + 5.0
        while len(noticed_methods) < 2 and time.monotonic() < deadline:
            note = _read_msg(timeout=max(0.2, deadline - time.monotonic()))
            if "id" not in note and "method" in note:
                noticed_methods.add(note["method"])
        assert noticed_methods == {
            "notifications/tools/list_changed",
            "notifications/resources/list_changed",
        }

        # 4. 刷新工具列表与 UI 资源，并直接透传调用全新后端工具
        _send({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
        v2_tools = _read_msg()
        assert {t["name"] for t in v2_tools["result"]["tools"]} == {"pensieve_v1_only", "pensieve_future_tool"}

        _send({"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": "ui://pensieve/board.html"}})
        v2_html = _read_msg()
        assert v2_html["result"]["contents"][0]["text"] == "<html><body>board-v2-hot-updated</body></html>"

        _send({
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "pensieve_future_tool", "arguments": {"topic": "zero-restart"}},
        })
        future_res = _read_msg()
        assert future_res["result"]["isError"] is False
        assert future_res["result"]["structuredContent"] == {"echo": "zero-restart", "from_backend": "v2"}
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=5)
        httpd.shutdown()
        httpd.server_close()
