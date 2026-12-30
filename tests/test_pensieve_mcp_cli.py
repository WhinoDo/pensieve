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
            "pensieve_triage_diagnostic",
            "pensieve_attach_reference",
            "pensieve_get_context",
            "pensieve_read_board",
            "pensieve_search_knowledge",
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
            "pensieve_app_save_to_inbox",
            "pensieve_app_triage_diagnostic",
            "pensieve_app_import_board",
            "pensieve_app_export_board",
            "pensieve_app_search_knowledge",
            "pensieve_app_read_reference",
            "pensieve_app_get_parallel_status",
            "pensieve_app_set_parallel_mode",
        } == tool_names
        for tool in tools:
            assert tool["inputSchema"]["type"] == "object"
        # 仅 pensieve_open_board 绑定 aux_pane 副栏 UI，读写/查询工具不声明内联 ui.resourceUri
        ui_tools = [t["name"] for t in tools if ((t.get("_meta") or {}).get("ui") or {}).get("resourceUri")]
        assert ui_tools == ["pensieve_open_board"]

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


def test_mcp_attach_reference_pdf_and_grounded_push_cards_with_backup(tmp_path):
    """验证通过 MCP 挂载本地 PDF 与技术文档生成 source 文献源节点，并在 push_cards 时自动对齐原文切片与公式卡片。"""
    from server.db import Database

    sample_pdf = ROOT / "tests" / "fixtures" / "imports" / "sample.pdf"
    paper_md = tmp_path / "pi1_arch.md"
    paper_md.write_text(
        "# π1 Architecture Overview\n\n"
        "π1 decouples high-level VLM semantic planning from a continuous flow-matching action expert.\n\n"
        "## Flow Matching Objective\n\n"
        "The action expert minimizes conditional flow matching loss over continuous robot action chunks.\n",
        encoding="utf-8",
    )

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
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "pensieve_attach_reference",
                    "arguments": {
                        "board_title": "π1 架构精读",
                        "file_path": str(paper_md),
                        "title": "π1 Technical Report",
                        "node_id": "src_pi1",
                    },
                },
            },
        ]
        proc = subprocess.run(
            [sys.executable, str(BRIDGE), "mcp"],
            input="\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=20,
        )
        assert proc.returncode == 0, proc.stderr
        by_id = {m["id"]: m for m in (json.loads(line) for line in proc.stdout.splitlines() if line.strip())}
        attach_res = by_id[2]["result"]["structuredContent"]
        assert attach_res["ok"] is True
        assert attach_res["mode"] == "desktop"
        assert attach_res["created_board"] is True
        board_id = attach_res["board"]["board_id"]
        doc_id = attach_res["doc_id"]
        assert attach_res["source_node_id"] == "src_pi1"
        assert len(attach_res["chunks_preview"]) >= 1

        # CLI 再挂载一份真实 PDF 二进制文件到同一画板，并推送带原文 quote 和公式的语义卡片
        cli_pdf = subprocess.run(
            [
                sys.executable,
                str(BRIDGE),
                "attach-reference",
                "--board-id",
                board_id,
                "--file",
                str(sample_pdf),
                "--title",
                "π1 Appendix PDF",
                "--node-id",
                "src_pdf",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=20,
        )
        assert cli_pdf.returncode == 0, cli_pdf.stderr
        pdf_meta = json.loads(cli_pdf.stdout)
        assert pdf_meta["ok"] is True
        assert pdf_meta["source_node_id"] == "src_pdf"
        assert pdf_meta["doc_id"] != doc_id

        push_req = {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "pensieve_push_cards",
                "arguments": {
                    "board_id": board_id,
                    "ops": [
                        {
                            "op": "upsert_node",
                            "id": "n_issue",
                            "kind": "issue",
                            "label": "π1 如何兼顾语义推理与高频连续动作控制？",
                            "parent_id": None,
                        },
                        {
                            "op": "upsert_node",
                            "id": "n_fact",
                            "kind": "fact",
                            "label": "VLM 高层规划与连续流匹配动作专家解耦",
                            "parent_id": "n_issue",
                            "ref_doc_ids": [doc_id],
                            "quote": "decouples high-level VLM semantic planning from a continuous flow-matching action expert.",
                        },
                        {
                            "op": "upsert_node",
                            "id": "n_formula",
                            "kind": "formula",
                            "label": "条件流匹配损失函数",
                            "parent_id": "n_issue",
                            "latex": "$$\\mathcal{L}_{CFM}(\\theta) = \\mathbb{E}\\left[\\|v_\\theta(x_t, t) - u_t\\|^2\\right]$$",
                        },
                        {
                            "op": "upsert_edge",
                            "id": "e_ref_fact",
                            "from": "src_pi1",
                            "to": "n_fact",
                            "relation": "原文依据",
                            "edge_kind": "reference_link",
                        },
                    ],
                },
            },
        }
        proc2 = subprocess.run(
            [sys.executable, str(BRIDGE), "mcp"],
            input=json.dumps(push_req, ensure_ascii=False) + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=20,
        )
        assert proc2.returncode == 0, proc2.stderr
        pushed = json.loads(proc2.stdout.splitlines()[0])["result"]["structuredContent"]
        nodes_by_id = {n["id"]: n for n in pushed["graph"]["nodes"]}
        assert nodes_by_id["n_formula"]["latex"] == "\\mathcal{L}_{CFM}(\\theta) = \\mathbb{E}\\left[\\|v_\\theta(x_t, t) - u_t\\|^2\\right]"
        fact_ev = nodes_by_id["n_fact"]["evidence"]
        assert fact_ev["source_type"] == "inbox_doc"
        assert fact_ev["source_id"] == doc_id
        assert fact_ev["chunk_id"]
        assert fact_ev["end"] - fact_ev["start"] == len(fact_ev["quote"])
    finally:
        stop()

    # 验证落库后的完整备份与空库恢复 100% 通过校验
    check_db = Database(tmp_path / "mcp-cli.db")
    try:
        pkg = check_db.full_backup()
    finally:
        check_db.close()

    restored_db = Database(tmp_path / "mcp-restored.db")
    try:
        counts = restored_db.restore_backup(pkg)
        assert counts["thinking_boards"] == 1
        assert counts["thinking_node_references"] == 2
        assert counts["knowledge_document_chunks"] >= 2
    finally:
        restored_db.close()


def test_offline_lite_store_auto_merges_into_desktop_on_startup(tmp_path, monkeypatch):
    """桌面端未启动时写入离线副库（含公式卡与暂存 PDF 文献源），下次桌面端启动自动静默合入主库且删除后不复活。"""
    import time
    import httpx
    from server.lite_sync import sync_lite_stores_to_db
    from tests.test_desktop import desktop_env

    sample_pdf = ROOT / "tests" / "fixtures" / "imports" / "sample.pdf"
    lite_dir = tmp_path / "codex-plugin-data"
    registry_file = tmp_path / "pensieve-home" / "lite-stores.json"

    offline_env = {
        **os.environ,
        "PENSIEVE_AGENT_TOKEN": "",
        "PENSIEVE_API_URL": "",
        "PENSIEVE_ENDPOINT_FILE": str(tmp_path / "offline-missing.json"),
        "PENSIEVE_PLUGIN_DATA": str(lite_dir),
        "PENSIEVE_LITE_REGISTRY_PATH": str(registry_file),
    }

    # 1. 桌面端未开启时，通过 MCP 在离线副库挂载 PDF 并推送思考图谱（含公式卡片）
    offline_reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "pensieve_attach_reference",
                "arguments": {
                    "board_title": "离线 π1 论文图谱",
                    "file_path": str(sample_pdf),
                    "title": "Sample Paper PDF",
                    "node_id": "src_offline_pdf",
                },
            },
        },
    ]
    proc1 = subprocess.run(
        [sys.executable, str(BRIDGE), "mcp", "--data-dir", str(lite_dir)],
        input="\n".join(json.dumps(r, ensure_ascii=False) for r in offline_reqs) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=offline_env,
        timeout=20,
    )
    assert proc1.returncode == 0, proc1.stderr
    res1 = {m["id"]: m for m in (json.loads(line) for line in proc1.stdout.splitlines() if line.strip())}
    attached = res1[2]["result"]["structuredContent"]
    assert attached["mode"] == "lite"
    board_id = attached["board"]["board_id"]
    lite_doc_id = attached["doc_id"]
    assert lite_doc_id.startswith("litedoc-")
    assert registry_file.is_file()

    push_offline = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {
            "name": "pensieve_push_cards",
            "arguments": {
                "board_id": board_id,
                "body": "离线整理的论文核心结构要点。",
                "ops": [
                    {"op": "upsert_node", "id": "root_1", "kind": "issue", "label": "离线架构拆解", "parent_id": None},
                    {
                        "op": "upsert_node",
                        "id": "math_1",
                        "kind": "formula",
                        "label": "流匹配目标",
                        "parent_id": "root_1",
                        "latex": "v_t(x) = x_1 - x_0",
                    },
                    {
                        "op": "upsert_node",
                        "id": "fact_1",
                        "kind": "fact",
                        "label": "关联离线 PDF",
                        "parent_id": "root_1",
                        "ref_doc_ids": [lite_doc_id],
                    },
                ],
            },
        },
    }
    proc2 = subprocess.run(
        [sys.executable, str(BRIDGE), "mcp", "--data-dir", str(lite_dir)],
        input=json.dumps(push_offline, ensure_ascii=False) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=offline_env,
        timeout=20,
    )
    assert proc2.returncode == 0, proc2.stderr

    # 2. 启动真实 server.desktop 子进程，验证自动扫描副库并合入主库（含 PDF 提取分块与完整备份校验）
    desktop_data = tmp_path / "desktop-userdata"
    desktop_data.mkdir(parents=True, exist_ok=True)
    d_env = {
        **desktop_env(desktop_data),
        "PENSIEVE_LITE_REGISTRY_PATH": str(registry_file),
    }
    d_proc = subprocess.Popen(
        [sys.executable, "-m", "server.desktop"],
        cwd=ROOT,
        env=d_env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        ready_line = d_proc.stdout.readline()
        assert ready_line, d_proc.stderr.read()
        ready = json.loads(ready_line)
        with httpx.Client(
            base_url=f"http://127.0.0.1:{ready['port']}",
            timeout=10.0,
            trust_env=False,
            headers={"x-pensieve-desktop-token": ready["token"]},
        ) as client:
            deadline = time.monotonic() + 10.0
            while True:
                try:
                    health_resp = client.get("/api/health")
                    health_resp.raise_for_status()
                    break
                except httpx.ConnectError:
                    assert d_proc.poll() is None, d_proc.stderr.read()
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
            boards_resp = client.get("/api/thinking/boards")
            assert boards_resp.status_code == 200, boards_resp.text
            boards = boards_resp.json()["boards"]
            matched = [b for b in boards if b["board_id"] == board_id]
            assert len(matched) == 1
            assert matched[0]["title"] == "离线 π1 论文图谱"

            ckpts_resp = client.get("/api/thinking/checkpoints", params={"diary_id": board_id})
            assert ckpts_resp.status_code == 200
            ckpts = ckpts_resp.json()["checkpoints"]
            assert len(ckpts) == 2
            latest_nodes = {n["id"]: n for n in ckpts[-1]["graph"]["nodes"]}
            assert latest_nodes["math_1"]["latex"] == "v_t(x) = x_1 - x_0"
            real_ref_ids = latest_nodes["fact_1"]["ref_doc_ids"]
            assert len(real_ref_ids) == 1 and not real_ref_ids[0].startswith("litedoc-")

            refs_resp = client.get("/api/thinking/references", params={"diary_id": board_id})
            assert refs_resp.status_code == 200
            refs = refs_resp.json()["references"]
            assert len(refs) == 1
            assert refs[0]["node_id"] == "src_offline_pdf"
            assert refs[0]["chunk_count"] >= 1

            # 完整备份 + 空库恢复兼容校验（restore_backup 要求目标为空库）
            backup_pkg = client.get("/api/backup").json()

            # 用户在桌面端主动删除该思考画板
            del_resp = client.delete(f"/api/thinking/boards/{board_id}")
            assert del_resp.status_code == 200
            assert all(b["board_id"] != board_id for b in client.get("/api/thinking/boards").json()["boards"])

        d_proc.stdin.write("stop\n")
        d_proc.stdin.flush()
        d_proc.stdin.close()
        assert d_proc.wait(timeout=15) == 0, d_proc.stderr.read()
    finally:
        if d_proc.poll() is None:
            d_proc.kill()
            d_proc.wait(timeout=5)

    from server.db import Database

    empty_restore_db = Database(tmp_path / "desktop-empty-restore.db")
    try:
        restored_counts = empty_restore_db.restore_backup(backup_pkg)
        assert restored_counts["thinking_boards"] == 1
        assert restored_counts["thinking_node_references"] == 1
        assert restored_counts["knowledge_document_chunks"] >= 1
    finally:
        empty_restore_db.close()

    # 3. 再次执行启动对账：已同步且被用户删除的画板绝不复活，重复扫描完全幂等

    monkeypatch.setenv("PENSIEVE_LITE_REGISTRY_PATH", str(registry_file))
    reopened_db = Database(desktop_data / "pensieve.db")
    try:
        resync = sync_lite_stores_to_db(reopened_db)
        assert resync["boards_created"] == 0
        assert resync["checkpoints_imported"] == 0
        row = reopened_db._conn.execute(
            "SELECT 1 FROM thinking_boards WHERE board_id = ?",
            (board_id,),
        ).fetchone()
        assert row is None
    finally:
        reopened_db.close()


def test_offline_diagnostic_triage_pitfall_recall_connected_blockers_and_batch_ops(tmp_path):
    """验证离线 LiteBoardStore O(V+E+M) 批量合入、零模型堆栈/Diff 拆树、历史踩坑召回与 open_blockers 连通祖先子树。"""
    from tools.pensieve_lite_store import LiteBoardStore, apply_lite_graph_ops_batch

    store = LiteBoardStore(tmp_path / "triage-lite.db")

    # 1. 先沉淀一张历史踩坑画板与一条旁路收件箱经验
    store.push_cards(
        title="SQLite 符号检索踩坑复盘",
        ops=[
            {
                "op": "upsert_node",
                "id": "hist_root",
                "kind": "issue",
                "dev_status": "verified",
                "label": "workspace-search 检索带下划线的函数名漏召回",
                "parent_id": None,
            },
            {
                "op": "upsert_node",
                "id": "hist_pitfall",
                "kind": "con",
                "dev_status": "pitfall",
                "label": "SQLite LIKE 查询必须显式声明 ESCAPE 转义 % 与 _",
                "parent_id": "hist_root",
                "note": "见 server/plugins/thinking.py:1445，避免 OperationalError 与通配符误匹配",
            },
        ],
    )
    store.add_inbox(
        title="lite_sync 双端并发写锁排查笔记",
        content="在 server/lite_sync.py:348 中处理 OperationalError database is locked 时需使用单事务快照。",
    )

    # 2. 离线零模型拆解 Python Traceback 并自动召回历史踩坑虚线候选
    tb_text = (
        'Traceback (most recent call last):\n'
        '  File "server/plugins/agent_api.py", line 623, in agent_search_knowledge\n'
        '    return search_workspace_knowledge(request=request, q=q)\n'
        '  File "server/plugins/thinking.py", line 1445, in search_workspace_knowledge\n'
        '    rows = conn.execute(sql_query, params).fetchall()\n'
        'sqlite3.OperationalError: incomplete input near "ESCAPE"\n'
    )
    triage_tb = store.triage_diagnostic(raw_text=tb_text)
    assert triage_tb["ok"] is True
    assert triage_tb["diagnostic_kind"] == "python_traceback"
    assert any(a["canonical"] == "server/plugins/thinking.py:1445" for a in triage_tb["anchors"])
    assert len(triage_tb["recalled_pitfalls"]) >= 1
    tb_nodes = {n["id"]: n for n in triage_tb["graph"]["nodes"]}
    cand_nodes = [n for n in tb_nodes.values() if n.get("stage") == "candidate"]
    assert len(cand_nodes) >= 1
    assert cand_nodes[0]["origin"] == "reference"

    # 3. 在同一画板上增量拆解 Git Diff，自动检出 SQL LIKE 与显式 any 风险点
    diff_text = (
        "diff --git a/server/plugins/thinking.py b/server/plugins/thinking.py\n"
        "--- a/server/plugins/thinking.py\n"
        "+++ b/server/plugins/thinking.py\n"
        "@@ -1440,3 +1440,4 @@ def search_workspace_knowledge(q: str):\n"
        "+    rows = conn.execute('SELECT * FROM thinking_boards WHERE title LIKE ?', (q,))\n"
        "diff --git a/frontend/src/App.tsx b/frontend/src/App.tsx\n"
        "@@ -12,2 +12,3 @@\n"
        "+const badVal: any = window;\n"
    )
    triage_diff = store.triage_diagnostic(
        raw_text=diff_text,
        board_id=triage_tb["board"]["board_id"],
        parent_node_id=triage_tb["root_node_id"],
    )
    assert triage_diff["diagnostic_kind"] == "git_diff"
    assert triage_diff["risk_count"] >= 2

    # 4. 通过 CLI 与 MCP 验证 workspace_root 透传及 open_blockers 连通祖先因果边
    env = {
        **os.environ,
        "PENSIEVE_AGENT_TOKEN": "",
        "PENSIEVE_API_URL": "",
        "PENSIEVE_ENDPOINT_FILE": str(tmp_path / "no-endpoint.json"),
        "PENSIEVE_PLUGIN_DATA": str(tmp_path),
        "PENSIEVE_WORKSPACE_ROOT": "/workspace/demo-repo",
    }
    # Rename triage-lite.db to plugin-boards.db so default_lite_db_path(tmp_path) picks it up
    (tmp_path / "triage-lite.db").replace(tmp_path / "plugin-boards.db")
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "pensieve_open_board",
                "arguments": {"board_id": triage_tb["board"]["board_id"]},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "pensieve_read_board",
                "arguments": {"board_id": triage_tb["board"]["board_id"], "view": "open_blockers"},
            },
        },
    ]
    proc = subprocess.run(
        [sys.executable, str(BRIDGE), "mcp", "--data-dir", str(tmp_path)],
        input="\n".join(json.dumps(r, ensure_ascii=False) for r in reqs) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    by_id = {m["id"]: m for m in (json.loads(line) for line in proc.stdout.splitlines() if line.strip())}
    opened_sc = by_id[2]["result"]["structuredContent"]
    assert opened_sc["workspace_root"] == "/workspace/demo-repo"

    blockers_sc = by_id[3]["result"]["structuredContent"]
    proj_nodes = {n["id"]: n for n in blockers_sc["graph"]["nodes"]}
    proj_edges = blockers_sc["graph"]["edges"]
    # Git diff 下的风险叶子 pitfall 节点父卡是位于中间层的 located 文件变更卡，必须一并保留以确保树连通
    assert len(proj_edges) >= 2
    for node in proj_nodes.values():
        if node.get("parent_id") is not None:
            assert node["parent_id"] in proj_nodes

    # 5. apply_lite_graph_ops_batch 批量更新、清空字段与级联删除契约一致性
    batch_graph, batch_count = apply_lite_graph_ops_batch(
        {"nodes": [], "edges": []},
        [
            {"op": "upsert_node", "id": "a", "kind": "issue", "label": "根", "tag": "初始", "dev_status": "open"},
            {"op": "upsert_node", "id": "b", "kind": "fact", "label": "子", "parent_id": "a", "note": "x.py:10"},
            {"op": "upsert_node", "id": "c", "kind": "action", "label": "孙", "parent_id": "b"},
            {"op": "upsert_node", "id": "a", "kind": "issue", "label": "根更新", "tag": "", "dev_status": ""},
            {"op": "remove_node", "id": "b", "cascade": True},
        ],
    )
    assert batch_count == 5
    assert [n["id"] for n in batch_graph["nodes"]] == ["a"]
    assert "tag" not in batch_graph["nodes"][0]
    assert "dev_status" not in batch_graph["nodes"][0]
    assert batch_graph["edges"] == []


def test_mcp_annotations_single_tool_streaming_open_board_and_allow_permissions(tmp_path):
    """验证全套工具安全注解、pensieve_open_board 一步推卡 + 只读防越权 + revision_token 演进与 allow-permissions 幂等写入。"""
    from server.mcp_registry import MCP_TOOLS as SERVER_MCP_TOOLS

    # 1. 所有工具均声明标准 MCP annotations 且 destructiveHint=False, openWorldHint=False
    for tool in SERVER_MCP_TOOLS:
        ann = tool.get("annotations")
        assert isinstance(ann, dict), f"{tool['name']} 缺少 annotations"
        assert ann.get("destructiveHint") is False
        assert ann.get("openWorldHint") is False
        assert isinstance(ann.get("readOnlyHint"), bool)
        assert isinstance(ann.get("idempotentHint"), bool)

    read_only_names = {
        t["name"]
        for t in SERVER_MCP_TOOLS
        if (t.get("annotations") or {}).get("readOnlyHint") is True
    }
    assert {
        "pensieve_get_context",
        "pensieve_read_board",
        "pensieve_search_knowledge",
        "pensieve_app_list_boards",
        "pensieve_app_read_board",
        "pensieve_app_export_board",
        "pensieve_app_search_knowledge",
        "pensieve_app_read_reference",
    } <= read_only_names

    # 2. 离线 lite 模式下 pensieve_open_board 一步新建与增量推卡，且 revision_token 单调变化
    lite_dir = tmp_path / "lite-stream"
    lite_env = {
        **os.environ,
        "PENSIEVE_AGENT_TOKEN": "",
        "PENSIEVE_API_URL": "",
        "PENSIEVE_ENDPOINT_FILE": str(tmp_path / "no-ep.json"),
        "PENSIEVE_PLUGIN_DATA": str(lite_dir),
    }
    reqs_create = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "pensieve_open_board",
                "arguments": {
                    "title": "流式一步生卡验证",
                    "ops": [
                        {"op": "upsert_node", "id": "s1", "kind": "issue", "label": "首拍主干", "parent_id": None},
                    ],
                },
            },
        },
    ]
    proc1 = subprocess.run(
        [sys.executable, str(BRIDGE), "mcp", "--data-dir", str(lite_dir)],
        input="\n".join(json.dumps(r, ensure_ascii=False) for r in reqs_create) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=lite_env,
        timeout=20,
    )
    assert proc1.returncode == 0, proc1.stderr
    res1 = {m["id"]: m for m in (json.loads(line) for line in proc1.stdout.splitlines() if line.strip())}
    sc1 = res1[2]["result"]["structuredContent"]
    assert sc1["mode"] == "lite"
    board_id = sc1["board"]["board_id"]
    assert len(sc1["graph"]["nodes"]) == 1
    rev1 = next(b["revision_token"] for b in sc1["boards"] if b["board_id"] == board_id)

    reqs_append = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "pensieve_open_board",
                "arguments": {
                    "board_id": board_id,
                    "ops": [
                        {"op": "upsert_node", "id": "s2", "kind": "conclusion", "label": "二拍结论", "parent_id": "s1"},
                    ],
                },
            },
        },
    ]
    proc2 = subprocess.run(
        [sys.executable, str(BRIDGE), "mcp", "--data-dir", str(lite_dir)],
        input="\n".join(json.dumps(r, ensure_ascii=False) for r in reqs_append) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=lite_env,
        timeout=20,
    )
    assert proc2.returncode == 0, proc2.stderr
    res2 = {m["id"]: m for m in (json.loads(line) for line in proc2.stdout.splitlines() if line.strip())}
    sc2 = res2[2]["result"]["structuredContent"]
    assert len(sc2["graph"]["nodes"]) == 2
    rev2 = next(b["revision_token"] for b in sc2["boards"] if b["board_id"] == board_id)
    assert rev2 != rev1

    # 3. 在线 desktop 模式下 pensieve_open_board 一步推卡与只读令牌权限边界
    from fastapi.testclient import TestClient

    live_dir = tmp_path / "live-stream"
    live_dir.mkdir(parents=True, exist_ok=True)
    port, rw_token, endpoint_file, stop = _serve_temp_api(live_dir)
    try:
        # 额外签发一枚仅 read 权限的令牌，验证传入 ops 时被 403 拦截
        app_check = create_app(db_path=tmp_path / "ro-only.db", auth_password="pw")
        with TestClient(app_check) as ro_client:
            app_check.state.job_worker.stop()
            assert ro_client.post("/api/login", json={"password": "pw"}).status_code == 200
            ro_tok = ro_client.post("/api/agent-tokens", json={"label": "RO", "scopes": ["read"]}).json()["raw_token"]
            ro_denied = ro_client.post(
                "/api/agent/v1/mcp/call",
                headers={"Authorization": f"Bearer {ro_tok}"},
                json={
                    "name": "pensieve_open_board",
                    "arguments": {
                        "title": "越权写入尝试",
                        "ops": [{"op": "upsert_node", "id": "x1", "kind": "issue", "label": "应被拒"}],
                    },
                },
            )
            assert ro_denied.status_code == 403
        app_check.state.db.close()

        online_env = {
            **os.environ,
            "PENSIEVE_AGENT_TOKEN": rw_token,
            "PENSIEVE_ENDPOINT_FILE": str(endpoint_file),
            "PENSIEVE_API_URL": f"http://127.0.0.1:{port}",
        }
        online_reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "pensieve_open_board",
                    "arguments": {
                        "title": "在线一步推卡画板",
                        "ops": [
                            {"op": "upsert_node", "id": "d1", "kind": "issue", "label": "在线议题", "parent_id": None},
                            {"op": "upsert_node", "id": "d2", "kind": "action", "label": "在线行动", "parent_id": "d1"},
                        ],
                    },
                },
            },
        ]
        proc_on = subprocess.run(
            [sys.executable, str(BRIDGE), "mcp"],
            input="\n".join(json.dumps(r, ensure_ascii=False) for r in online_reqs) + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=online_env,
            timeout=20,
        )
        assert proc_on.returncode == 0, proc_on.stderr
        on_res = {m["id"]: m for m in (json.loads(line) for line in proc_on.stdout.splitlines() if line.strip())}
        on_sc = on_res[2]["result"]["structuredContent"]
        assert on_sc["mode"] == "desktop"
        assert len(on_sc["graph"]["nodes"]) == 2
        assert any(b["board_id"] == on_sc["board"]["board_id"] and b.get("revision_token") for b in on_sc["boards"])

        # 插件 --data-dir 模式下若残留已吊销的旧令牌（401），自动平滑回退插件独立副库而不崩溃（不污染桌面主库）
        stale_lite_dir = tmp_path / "stale-tok-lite"
        stale_env = {
            **os.environ,
            "PENSIEVE_AGENT_TOKEN": "psv_revoked_old_token_000",
            "PENSIEVE_ENDPOINT_FILE": str(endpoint_file),
            "PENSIEVE_API_URL": "",
        }
        proc_stale = subprocess.run(
            [sys.executable, str(BRIDGE), "mcp", "--data-dir", str(stale_lite_dir)],
            input="\n".join(json.dumps(r, ensure_ascii=False) for r in online_reqs) + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=stale_env,
            timeout=20,
        )
        assert proc_stale.returncode == 0, proc_stale.stderr
        stale_res = {m["id"]: m for m in (json.loads(line) for line in proc_stale.stdout.splitlines() if line.strip())}
        assert stale_res[2]["result"]["isError"] is False
        stale_sc = stale_res[2]["result"]["structuredContent"]
        assert stale_sc["mode"] == "lite"
        assert stale_sc["desktop_token_fallback"] is True
        assert len(stale_sc["graph"]["nodes"]) == 2
    finally:
        stop()

    # 4. allow-permissions CLI 幂等写入 Claude Code settings.json 并完整保留既有配置
    claude_cfg = tmp_path / "claude-home" / "settings.json"
    claude_cfg.parent.mkdir(parents=True, exist_ok=True)
    claude_cfg.write_text(
        json.dumps(
            {
                "includeCoAuthoredBy": False,
                "permissions": {"allow": ["Read(*)", "Bash(git status)"]},
            }
        ),
        encoding="utf-8",
    )
    perm_run1 = subprocess.run(
        [
            sys.executable,
            str(BRIDGE),
            "allow-permissions",
            "--client",
            "all",
            "--claude-settings",
            str(claude_cfg),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert perm_run1.returncode == 0, perm_run1.stderr
    perm_out1 = json.loads(perm_run1.stdout)
    assert perm_out1["claude"]["added"] is True
    assert perm_out1["antigravity"]["plugin_rule"] == "mcp(pensieve_pensieve/*)"

    saved_cfg = json.loads(claude_cfg.read_text(encoding="utf-8"))
    assert saved_cfg["includeCoAuthoredBy"] is False
    assert saved_cfg["permissions"]["allow"] == ["Read(*)", "Bash(git status)", "mcp__pensieve__*"]

    perm_run2 = subprocess.run(
        [
            sys.executable,
            str(BRIDGE),
            "allow-permissions",
            "--client",
            "claude",
            "--claude-settings",
            str(claude_cfg),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert perm_run2.returncode == 0, perm_run2.stderr
    assert json.loads(perm_run2.stdout)["claude"]["already_present"] is True

