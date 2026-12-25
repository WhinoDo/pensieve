"""外部 AI Agent 接口插件与桌面网关隔离测试（合成数据 + 隔离临时库 + Mock 引擎）。"""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient
import httpx
import pytest

from server.main import create_app
from server.thinking_graph import MockThinkingEngine, ThinkingEngineBundle
from tests.test_desktop import running_desktop


@pytest.fixture()
def app_and_client(tmp_path):
    app = create_app(db_path=tmp_path / "agent-api.db", auth_password="pw")
    mock = MockThinkingEngine(step_delay_ms=0.0)
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=mock,
        stream_client=mock,
        deep_stream_client=None,
    )
    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200
        yield app, client


def _issue_token(client: TestClient, label: str, scopes: list[str]) -> dict:
    resp = client.post("/api/agent-tokens", json={"label": label, "scopes": scopes})
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_agent_token_lifecycle_hash_only_and_backup_exclusion(app_and_client, tmp_path):
    app, client = app_and_client
    issued = _issue_token(client, "Claude Code Test", ["read", "write", "ai"])
    raw_token = issued["raw_token"]
    token_id = issued["token"]["id"]

    assert raw_token.startswith("psv_")
    assert len(raw_token) >= 43
    assert "claude mcp add pensieve" in issued["claude_mcp_command"]
    assert raw_token in issued["claude_mcp_command"]

    # 列表接口绝不回传明文或哈希
    listing = client.get("/api/agent-tokens")
    assert listing.status_code == 200
    body_text = listing.text
    assert raw_token not in body_text
    assert "token_hash" not in body_text

    # 数据库仅存哈希，不存明文
    with sqlite3.connect(tmp_path / "agent-api.db") as conn:
        row = conn.execute(
            "SELECT token_prefix, token_hash, revoked_at FROM agent_tokens WHERE id=?",
            (token_id,),
        ).fetchone()
    assert row is not None
    assert row[0] == raw_token[:12]
    assert row[1] != raw_token
    assert len(row[1]) == 64
    assert row[2] is None

    # 完整备份不包含 agent_tokens 表或令牌明文/哈希，且能正常空库恢复
    backup_resp = client.get("/api/backup")
    assert backup_resp.status_code == 200
    backup_json = backup_resp.json()
    assert "agent_tokens" not in backup_json
    assert row[1] not in backup_resp.text

    restore_app = create_app(db_path=tmp_path / "restore-target.db", auth_password="pw")
    try:
        restored = restore_app.state.db.restore_backup(backup_json)
        assert isinstance(restored, dict)
    finally:
        restore_app.state.db.close()

    # 吊销后令牌立即失效（且幂等）
    revoke_resp = client.delete(f"/api/agent-tokens/{token_id}")
    assert revoke_resp.status_code == 200
    assert revoke_resp.json()["token"]["revoked_at"] is not None
    assert client.delete(f"/api/agent-tokens/{token_id}").status_code == 200

    with TestClient(app) as anon:
        denied = anon.get("/api/agent/v1/context", headers={"Authorization": f"Bearer {raw_token}"})
        assert denied.status_code == 401


def test_agent_scope_enforcement_and_cookie_non_fallback(app_and_client):
    app, client = app_and_client
    read_only = _issue_token(client, "ReadOnly", ["read"])
    ai_only = _issue_token(client, "AiOnly", ["ai"])

    with TestClient(app) as anon:
        # 即使登录会话 cookie 存在，/api/agent/v1/* 也绝不回退 cookie
        anon.cookies.update(client.cookies)
        no_bearer = anon.get("/api/agent/v1/context")
        assert no_bearer.status_code == 401
        anon.cookies.clear()

        ro_headers = {"Authorization": f"Bearer {read_only['raw_token']}"}
        assert anon.get("/api/agent/v1/context", headers=ro_headers).status_code == 200
        assert anon.post("/api/agent/v1/boards/upsert", headers=ro_headers, json={"title": "t", "body": "b"}).status_code == 403
        assert anon.post("/api/agent/v1/thinking/generate-cards", headers=ro_headers, json={"text": "测试。"}).status_code == 403

        ai_headers = {"Authorization": f"Bearer {ai_only['raw_token']}"}
        # ai-only 可无状态生成卡片与总结，但不能持久化落库
        stateless = anon.post(
            "/api/agent/v1/thinking/generate-cards",
            headers=ai_headers,
            json={"text": "我想权衡换工作与留在原团队的利弊。"},
        )
        assert stateless.status_code == 200, stateless.text
        assert stateless.json()["persisted"] is False
        assert len(stateless.json()["nodes"]) > 0

        persist_denied = anon.post(
            "/api/agent/v1/thinking/generate-cards",
            headers=ai_headers,
            json={"text": "测试。", "persist_board_id": "board-fake"},
        )
        assert persist_denied.status_code == 403

        save_denied = anon.post(
            "/api/agent/v1/thinking/summarize",
            headers=ai_headers,
            json={"text": "测试总结。", "save_to_board_title": "禁止落库"},
        )
        assert save_denied.status_code == 403


def test_agent_board_inbox_cards_diverge_and_summarize_flow(app_and_client):
    app, client = app_and_client
    issued = _issue_token(client, "FullAgent", ["read", "write", "ai"])
    headers = {"Authorization": f"Bearer {issued['raw_token']}"}

    with TestClient(app) as anon:
        # 1. 新建思考画板 + 追加正文
        created = anon.post(
            "/api/agent/v1/boards/upsert",
            headers=headers,
            json={"title": "MCP 架构调研", "body": "核心目标：让 Claude Code 安全接入 Pensieve。"},
        )
        assert created.status_code == 200, created.text
        board_id = created.json()["board"]["board_id"]
        assert created.json()["created"] is True

        appended = anon.post(
            "/api/agent/v1/boards/upsert",
            headers=headers,
            json={"board_id": board_id, "body": "约束：不能污染个人数据集。", "mode": "append"},
        )
        assert appended.status_code == 200
        assert "核心目标" in appended.json()["board"]["body"]
        assert "约束：" in appended.json()["board"]["body"]

        # 2. 资料收件箱去重入库
        doc1 = anon.post(
            "/api/agent/v1/inbox/add",
            headers=headers,
            json={"title": "MCP 规范摘要", "content": "MCP stdio transport uses newline-delimited JSON-RPC.", "kb_mode": "sidecar"},
        )
        assert doc1.status_code == 200, doc1.text
        assert doc1.json()["added"] == 1
        assert doc1.json()["batch_id"]
        doc2 = anon.post(
            "/api/agent/v1/inbox/add",
            headers=headers,
            json={"title": "MCP 规范摘要", "content": "MCP stdio transport uses newline-delimited JSON-RPC.", "kb_mode": "context"},
        )
        assert doc2.status_code == 200
        assert doc2.json()["added"] == 0
        assert doc2.json()["skipped"] == 1
        assert doc2.json()["document"]["kb_mode"] == "context"

        # 3. AI 卡片生成并落库检查点
        cards = anon.post(
            "/api/agent/v1/thinking/generate-cards",
            headers=headers,
            json={
                "board_id": board_id,
                "persist_board_id": board_id,
                "text": "我们应该优先做本地 MCP 还是云端 API？方案 A 是本地 MCP，优点是零数据外泄；缺点是需要保持桌面端运行。",
            },
        )
        assert cards.status_code == 200, cards.text
        cards_data = cards.json()
        assert cards_data["persisted"] is True
        assert cards_data["ckpt_id"]
        assert len(cards_data["nodes"]) >= 1
        target_node_id = cards_data["nodes"][0]["id"]

        # 4. 读取画板详情（含最新图谱）
        detail = anon.get(f"/api/agent/v1/boards/{board_id}", headers=headers)
        assert detail.status_code == 200
        assert detail.json()["active_ckpt_id"] == cards_data["ckpt_id"]
        assert len(detail.json()["graph"]["nodes"]) == len(cards_data["nodes"])

        # 5. 围绕指定卡片发散并落库
        diverged = anon.post(
            "/api/agent/v1/thinking/diverge-card",
            headers=headers,
            json={
                "board_id": board_id,
                "target_node_id": target_node_id,
                "prompt": "拆解第一周可落地的验证步骤",
                "mode": "actionize",
                "persist": True,
            },
        )
        assert diverged.status_code == 200, diverged.text
        assert diverged.json()["ops_count"] >= 1
        assert diverged.json()["persisted"] is True

        # 6. 画板合流总结并另存为新画板
        summary = anon.post(
            "/api/agent/v1/thinking/summarize",
            headers=headers,
            json={
                "board_id": board_id,
                "style": "action_oriented",
                "save_to_board_title": "MCP 架构总结稿",
            },
        )
        assert summary.status_code == 200, summary.text
        assert summary.json()["executive_summary"]
        assert summary.json()["saved_board"] is not None
        assert summary.json()["saved_board"]["title"] == "MCP 架构总结稿"


def test_agent_append_diary_journals_sync_changes(app_and_client):
    app, client = app_and_client
    issued = _issue_token(client, "DiaryWriter", ["read", "write"])
    headers = {"Authorization": f"Bearer {issued['raw_token']}"}

    with TestClient(app) as anon:
        first = anon.post(
            "/api/agent/v1/diaries/append",
            headers=headers,
            json={"diary_date": "2026-12-20", "content": "第一段由 Agent 安全追加。"},
        )
        assert first.status_code == 200, first.text
        data1 = first.json()
        assert data1["created"] is True
        diary_id = data1["diary_id"]

        # 第二段开启 trigger_capture：冻结修订并排队整理，但绝不直接写 personal item（dataset_items 为空）
        second = anon.post(
            "/api/agent/v1/diaries/append",
            headers=headers,
            json={
                "diary_date": "2026-12-20",
                "content": "第二段补充并排队整理候选。",
                "trigger_capture": True,
                "idempotency_key": "agent-test-cap-1",
            },
        )
        assert second.status_code == 200, second.text
        data2 = second.json()
        assert data2["capture"] is not None
        assert data2["capture"]["save_state"] == "saved"

    db = app.state.db
    draft = db.get_draft(diary_id)
    assert draft is not None
    assert "第一段由 Agent 安全追加。" in draft["body"]
    assert "第二段补充并排队整理候选。" in draft["body"]

    changes = db._conn.execute(
        "SELECT entity_type FROM sync_changes WHERE owner_id='pensieve' AND entity_id=?",
        (diary_id,),
    ).fetchall()
    assert len(changes) >= 1
    assert db._conn.execute("SELECT count(*) FROM dataset_items").fetchone()[0] == 0


def test_desktop_gateway_endpoint_file_and_agent_isolation(tmp_path):
    endpoint_file = tmp_path / "agent-endpoint.json"
    with running_desktop(tmp_path) as (desktop_client, _ready):
        assert endpoint_file.is_file()
        endpoint_data = json.loads(endpoint_file.read_text(encoding="utf-8"))
        assert endpoint_data["host"] == "127.0.0.1"
        assert endpoint_data["mode"] == "desktop"
        assert endpoint_data.get("manifest_version")
        assert "token" not in endpoint_data

        # 桌面端主进程签发外部 Agent 令牌
        issued = desktop_client.post(
            "/api/agent-tokens",
            json={"label": "Desktop Claude", "scopes": ["read", "write"]},
        )
        assert issued.status_code == 201, issued.text
        raw_token = issued.json()["raw_token"]

        with httpx.Client(base_url=str(desktop_client.base_url), trust_env=False) as external:
            agent_headers = {"Authorization": f"Bearer {raw_token}"}
            # 合法 Bearer token 可访问 /api/agent/v1/*
            assert external.get("/api/agent/v1/context", headers=agent_headers).status_code == 200
            # 严禁访问内部管理、备份与令牌签发路由
            assert external.get("/api/backup", headers=agent_headers).status_code == 403
            assert external.get("/api/me", headers=agent_headers).status_code == 403
            assert external.get("/api/agent-tokens", headers=agent_headers).status_code == 403
            assert external.get("/api/agent/v1/../../api/backup", headers=agent_headers).status_code == 403
            # 未携带 Bearer token 也被拒绝
            assert external.get("/api/agent/v1/context").status_code == 401

    # 桌面服务优雅退出后必须自动清理端口发现文件
    assert not endpoint_file.exists()


def test_agent_screenshot_permissions_svg_and_desktop_bridge(app_and_client, monkeypatch):
    """验证 screen 默认不勾选、窗口截屏权限隔离、画板离线 SVG 与桌面回环桥接光栅化。"""
    import base64
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    app, client = app_and_client

    # 默认创建令牌不包含 screen
    default_resp = client.post("/api/agent-tokens", json={"label": "DefaultToken"})
    assert default_resp.status_code == 201, default_resp.text
    default_scopes = default_resp.json()["token"]["scopes"]
    assert "screen" not in default_scopes
    assert set(default_scopes) == {"read", "write", "ai"}

    read_only = _issue_token(client, "ReadOnlyScreenCheck", ["read"])
    screen_only = _issue_token(client, "ScreenCap", ["read", "write", "screen"])
    ro_headers = {"Authorization": f"Bearer {read_only['raw_token']}"}
    sc_headers = {"Authorization": f"Bearer {screen_only['raw_token']}"}

    fake_png = base64.b64encode(b"\x89PNG\r\n\x1a\nfake-png").decode("ascii")
    capture_token = "cap_secret_test_token_1234567890"
    bridge_mode = {"status": 200, "code": None}
    received_paths: list[str] = []

    class _FakeBridgeHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            payload = json.loads(raw.decode("utf-8"))
            if self.headers.get("x-pensieve-capture-token") != capture_token:
                out = json.dumps({"ok": False, "code": "capture_forbidden", "message": "未授权"}).encode("utf-8")
                self.send_response(403)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(out)
                return
            received_paths.append(self.path)
            if bridge_mode["status"] != 200:
                out = json.dumps({"ok": False, "code": bridge_mode["code"], "message": "窗口不可截取"}).encode("utf-8")
                self.send_response(bridge_mode["status"])
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(out)
                return
            if self.path == "/internal/capture/window":
                out = json.dumps({
                    "ok": True,
                    "target": "window",
                    "format": payload.get("format", "png"),
                    "mime_type": "image/jpeg" if payload.get("format") == "jpeg" else "image/png",
                    "width": 1280,
                    "height": 800,
                    "bytes": 16,
                    "route": "/write?board=board-demo",
                    "theme": "light",
                    "window_state": "normal",
                    "captured_at": "2026-12-22T00:00:00Z",
                    "image_base64": fake_png,
                }).encode("utf-8")
            else:
                assert payload["svg"].startswith("<?xml")
                out = json.dumps({
                    "ok": True,
                    "target": "board",
                    "format": payload.get("format", "png"),
                    "mime_type": "image/png",
                    "width": int(payload["width"]) * 2,
                    "height": int(payload["height"]) * 2,
                    "bytes": 16,
                    "captured_at": "2026-12-22T00:00:00Z",
                    "image_base64": fake_png,
                }).encode("utf-8")
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(out)

    httpd = HTTPServer(("127.0.0.1", 0), _FakeBridgeHandler)
    bridge_port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    try:
        with TestClient(app) as anon:
            pushed = anon.post(
                "/api/agent/v1/boards/push-cards",
                headers=sc_headers,
                json={
                    "title": "截图能力测试画板",
                    "ops": [
                        {"op": "upsert_node", "id": "n1", "kind": "issue", "label": "如何安全返回截图", "parent_id": None},
                        {"op": "upsert_node", "id": "n2", "kind": "conclusion", "label": "独立 screen 权限 + 离线 SVG", "parent_id": "n1"},
                    ],
                },
            )
            assert pushed.status_code == 200, pushed.text
            board_id = pushed.json()["board"]["board_id"]

            # 1. 未配置桌面桥接时：capabilities.screenshot_supported == False，但画板 SVG 仍离线可用
            monkeypatch.delenv("PENSIEVE_DESKTOP_CAPTURE_URL", raising=False)
            monkeypatch.delenv("PENSIEVE_DESKTOP_CAPTURE_TOKEN", raising=False)

            ctx_offline = anon.get("/api/agent/v1/context", headers=ro_headers)
            assert ctx_offline.status_code == 200
            assert ctx_offline.json()["capabilities"]["screenshot_supported"] is False
            assert ctx_offline.json()["capabilities"]["board_svg_supported"] is True

            # read-only 令牌被拒绝截取实时窗口（403）
            denied_win = anon.post("/api/agent/v1/screenshot", headers=ro_headers, json={"target": "window"})
            assert denied_win.status_code == 403

            # 含 screen 权限但桥接未就绪 -> 503
            unavail = anon.post("/api/agent/v1/screenshot", headers=sc_headers, json={"target": "window"})
            assert unavail.status_code == 503
            assert unavail.json()["detail"]["code"] == "screenshot_unavailable"

            # 仅需 read 权限即可离线获取画板矢量图 SVG
            svg_shot = anon.post(
                "/api/agent/v1/screenshot",
                headers=ro_headers,
                json={"target": "board", "board_id": board_id, "format": "svg", "theme": "dark", "layout_mode": "horizontal"},
            )
            assert svg_shot.status_code == 200, svg_shot.text
            svg_data = svg_shot.json()
            assert svg_data["format"] == "svg"
            assert svg_data["mime_type"] == "image/svg+xml"
            assert svg_data["image_base64"] is None
            assert "<svg " in svg_data["svg"]
            assert "如何安全返回截图" in svg_data["svg"]

            # export 接口也支持 format=svg
            exp_svg = anon.get(f"/api/agent/v1/boards/{board_id}/export?format=svg", headers=ro_headers)
            assert exp_svg.status_code == 200, exp_svg.text
            assert exp_svg.json()["filename"].endswith(".svg")
            assert "<svg " in exp_svg.json()["content_text"]

            # 2. 启用桌面回环桥接
            monkeypatch.setenv("PENSIEVE_DESKTOP_CAPTURE_URL", f"http://127.0.0.1:{bridge_port}")
            monkeypatch.setenv("PENSIEVE_DESKTOP_CAPTURE_TOKEN", capture_token)

            ctx_online = anon.get("/api/agent/v1/context", headers=sc_headers)
            assert ctx_online.json()["capabilities"]["screenshot_supported"] is True

            # 窗口截屏拒绝 svg（422）
            win_svg = anon.post("/api/agent/v1/screenshot", headers=sc_headers, json={"target": "window", "format": "svg"})
            assert win_svg.status_code == 422

            # 窗口截屏成功（png）
            win_ok = anon.post(
                "/api/agent/v1/screenshot",
                headers=sc_headers,
                json={"target": "window", "format": "png", "max_width": 1280},
            )
            assert win_ok.status_code == 200, win_ok.text
            win_json = win_ok.json()
            assert win_json["image_base64"] == fake_png
            assert win_json["route"] == "/write?board=board-demo"
            assert win_json["width"] == 1280

            # 指定画板离屏光栅化为 PNG（仅需 read 权限）
            board_png = anon.post(
                "/api/agent/v1/screenshot",
                headers=ro_headers,
                json={"target": "board", "board_id": board_id, "format": "png", "scale": 2},
            )
            assert board_png.status_code == 200, board_png.text
            assert board_png.json()["image_base64"] == fake_png
            assert "/internal/capture/window" in received_paths
            assert "/internal/capture/svg" in received_paths

            # 透传桥接 409 window_minimized
            bridge_mode["status"] = 409
            bridge_mode["code"] = "window_minimized"
            minimized = anon.post("/api/agent/v1/screenshot", headers=sc_headers, json={"target": "window"})
            assert minimized.status_code == 409
            assert minimized.json()["detail"]["code"] == "window_minimized"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_agent_dynamic_mcp_manifest_resources_and_call(app_and_client):
    """验证后端动态 MCP 清单、资源拉取与统一调用入口（严格保留权限域校验）。"""
    app, client = app_and_client
    read_only = _issue_token(client, "McpReadOnly", ["read"])
    full = _issue_token(client, "McpFull", ["read", "write", "ai"])
    ro_headers = {"Authorization": f"Bearer {read_only['raw_token']}"}
    full_headers = {"Authorization": f"Bearer {full['raw_token']}"}

    with TestClient(app) as anon:
        manifest_resp = anon.get("/api/agent/v1/mcp/manifest", headers=ro_headers)
        assert manifest_resp.status_code == 200, manifest_resp.text
        manifest = manifest_resp.json()
        assert manifest["ok"] is True
        assert len(manifest["manifest_version"]) == 16
        tool_names = {t["name"] for t in manifest["tools"]}
        assert "pensieve_capture_screenshot" in tool_names
        assert "pensieve_open_board" in tool_names
        # 仅 pensieve_open_board 绑定 aux_pane 副栏 UI，读写/查询工具不得在对话流中重复渲染内联 iframe
        ui_tools = [t["name"] for t in manifest["tools"] if ((t.get("_meta") or {}).get("ui") or {}).get("resourceUri")]
        assert ui_tools == ["pensieve_open_board"]
        open_tool = next(t for t in manifest["tools"] if t["name"] == "pensieve_open_board")
        entrypoints = ((open_tool.get("_meta") or {}).get("com.google.antigravity/ui") or {}).get("entrypoints") or []
        assert any(ep.get("type") == "aux_pane" for ep in entrypoints)
        assert manifest["resources"][0]["uri"] == "ui://pensieve/board.html"

        html_resp = anon.get("/api/agent/v1/mcp/resources/board-html", headers=ro_headers)
        assert html_resp.status_code == 200, html_resp.text
        html_data = html_resp.json()
        assert html_data["uri"] == "ui://pensieve/board.html"
        assert len(html_data["html"]) > 1000
        assert len(html_data["sha256"]) == 64

        # 统一分发严格保留权限边界
        ctx_call = anon.post(
            "/api/agent/v1/mcp/call",
            headers=ro_headers,
            json={"name": "pensieve_get_context", "arguments": {}},
        )
        assert ctx_call.status_code == 200, ctx_call.text
        assert ctx_call.json()["structured_content"]["capabilities"]["dynamic_mcp_supported"] is True

        write_denied = anon.post(
            "/api/agent/v1/mcp/call",
            headers=ro_headers,
            json={"name": "pensieve_upsert_board", "arguments": {"title": "禁止写入", "body": "x"}},
        )
        assert write_denied.status_code == 403

        screen_denied = anon.post(
            "/api/agent/v1/mcp/call",
            headers=full_headers,
            json={"name": "pensieve_capture_screenshot", "arguments": {"target": "window"}},
        )
        assert screen_denied.status_code == 403

        unknown_tool = anon.post(
            "/api/agent/v1/mcp/call",
            headers=full_headers,
            json={"name": "pensieve_nonexistent_tool", "arguments": {}},
        )
        assert unknown_tool.status_code == 404
        assert unknown_tool.json()["detail"]["code"] == "unknown_mcp_tool"


def test_agent_attach_reference_pdf_and_grounded_push_cards(app_and_client, tmp_path):
    """验证 /api/agent/v1/references/attach 沙箱提取 PDF/Markdown 挂载文献源节点，及 push-cards 自动反查原文切片。"""
    import base64

    app, client = app_and_client
    read_only = _issue_token(client, "RefReadOnly", ["read"])
    writer = _issue_token(client, "RefWriter", ["read", "write"])
    ro_headers = {"Authorization": f"Bearer {read_only['raw_token']}"}
    wr_headers = {"Authorization": f"Bearer {writer['raw_token']}"}

    sample_pdf_bytes = (Path(__file__).parent / "fixtures" / "imports" / "sample.pdf").read_bytes()
    pdf_b64 = base64.b64encode(sample_pdf_bytes).decode("ascii")

    with TestClient(app) as anon:
        # 1. read-only 令牌被 403 拦截
        denied = anon.post(
            "/api/agent/v1/references/attach",
            headers=ro_headers,
            json={"title": "禁止写入", "content": "测试"},
        )
        assert denied.status_code == 403

        # 2. 经 /api/agent/v1/mcp/call 挂载二进制 PDF 并自动创建思考画板与 source 文献源节点
        pdf_call = anon.post(
            "/api/agent/v1/mcp/call",
            headers=wr_headers,
            json={
                "name": "pensieve_attach_reference",
                "arguments": {
                    "board_title": "π1 论文精读",
                    "filename": "pi1_report.pdf",
                    "content_base64": pdf_b64,
                    "title": "π1 Architecture PDF",
                    "node_id": "src_pdf_1",
                },
            },
        )
        assert pdf_call.status_code == 200, pdf_call.text
        pdf_res = pdf_call.json()["structured_content"]
        assert pdf_res["ok"] is True
        assert pdf_res["created_board"] is True
        board_id = pdf_res["board"]["board_id"]
        pdf_doc_id = pdf_res["doc_id"]
        assert pdf_res["source_node_id"] == "src_pdf_1"
        assert len(pdf_res["chunks_preview"]) >= 1

        # 3. 同一画板再挂一份结构化技术报告文本，并推入带逐字 quote 与公式卡片的图谱
        md_attach = anon.post(
            "/api/agent/v1/references/attach",
            headers=wr_headers,
            json={
                "board_id": board_id,
                "title": "π1 Method Notes",
                "content": (
                    "# Architecture\n\n"
                    "The model couples a pretrained VLM backbone with a dedicated flow-matching action expert.\n"
                ),
                "node_id": "src_notes_1",
            },
        )
        assert md_attach.status_code == 200, md_attach.text
        md_doc_id = md_attach.json()["doc_id"]

        pushed = anon.post(
            "/api/agent/v1/boards/push-cards",
            headers=wr_headers,
            json={
                "board_id": board_id,
                "ops": [
                    {"op": "upsert_node", "id": "iss_1", "kind": "issue", "label": "π1 核心架构设计", "parent_id": None},
                    {
                        "op": "upsert_node",
                        "id": "fact_1",
                        "kind": "fact",
                        "label": "预训练 VLM 主干与流匹配动作专家耦合",
                        "parent_id": "iss_1",
                        "ref_doc_ids": [md_doc_id],
                        "quote": "couples a pretrained VLM backbone with a dedicated flow-matching action expert.",
                    },
                    {
                        "op": "upsert_node",
                        "id": "form_1",
                        "kind": "formula",
                        "label": "流匹配速度场损失",
                        "parent_id": "iss_1",
                        "latex": "$$L(\\theta) = \\|v_\\theta(x_t, t) - (x_1 - x_0)\\|_2^2$$",
                    },
                ],
            },
        )
        assert pushed.status_code == 200, pushed.text
        nodes_map = {n["id"]: n for n in pushed.json()["graph"]["nodes"]}
        assert nodes_map["form_1"]["latex"] == "L(\\theta) = \\|v_\\theta(x_t, t) - (x_1 - x_0)\\|_2^2"
        ev = nodes_map["fact_1"]["evidence"]
        assert ev["source_type"] == "inbox_doc"
        assert ev["source_id"] == md_doc_id
        assert ev["chunk_id"]

        # 4. 将已有 doc_id 作为附加参考（create_source_node=False）绑定到已有卡片
        bind_existing = anon.post(
            "/api/agent/v1/references/attach",
            headers=wr_headers,
            json={
                "board_id": board_id,
                "doc_id": pdf_doc_id,
                "node_id": "fact_1",
                "create_source_node": False,
            },
        )
        assert bind_existing.status_code == 200, bind_existing.text
        updated_fact = next(n for n in bind_existing.json()["graph"]["nodes"] if n["id"] == "fact_1")
        assert set(updated_fact["ref_doc_ids"]) == {md_doc_id, pdf_doc_id}

        # 5. 读取画板详情确认三处文献绑定与完整备份恢复均通过
        board_detail = anon.get(f"/api/agent/v1/boards/{board_id}", headers=ro_headers)
        assert board_detail.status_code == 200
        assert len(board_detail.json()["references"]) == 3

    backup_json = client.get("/api/backup").json()
    restore_target = create_app(db_path=tmp_path / "agent-ref-restore.db", auth_password="pw")
    try:
        counts = restore_target.state.db.restore_backup(backup_json)
        assert counts["thinking_boards"] == 1
        assert counts["thinking_node_references"] == 3
    finally:
        restore_target.state.db.close()


def test_lite_store_auto_registration_incremental_sync_and_no_resurrection(app_and_client, tmp_path, monkeypatch):
    """验证离线副库自动登记、二进制 PDF 暂存迁移、增量检查点追加、以及用户删除画板后重启不复活。"""
    import base64
    from server.lite_sync import sync_lite_stores_to_db
    from server.thinking_graph import delete_thinking_board, get_thinking_board, list_checkpoints
    from tools.pensieve_lite_store import LiteBoardStore

    app, client = app_and_client
    db = app.state.db
    reg_path = tmp_path / "isolated-home" / "lite-stores.json"
    monkeypatch.setenv("PENSIEVE_LITE_REGISTRY_PATH", str(reg_path))

    store_a = LiteBoardStore(tmp_path / "codex-data" / "plugin-boards.db")
    store_b = LiteBoardStore(tmp_path / "agy-data" / "plugin-boards.db")

    sample_pdf_b64 = base64.b64encode(
        (Path(__file__).parent / "fixtures" / "imports" / "sample.pdf").read_bytes()
    ).decode("ascii")

    # 副库 A：挂载离线二进制 PDF + 推送带公式的卡片
    ref_out = store_a.attach_reference(
        board_title="Codex 离线论文画板",
        title="Offline Sample PDF",
        filename="sample.pdf",
        content_base64=sample_pdf_b64,
        node_id="src_lite_1",
    )
    board_a_id = ref_out["board"]["board_id"]
    lite_doc_id = ref_out["doc_id"]
    store_a.push_cards(
        board_id=board_a_id,
        body="离线阅读摘要。",
        ops=[
            {"op": "upsert_node", "id": "n1", "kind": "issue", "label": "核心问题", "parent_id": None},
            {"op": "upsert_node", "id": "n2", "kind": "formula", "label": "能量方程", "parent_id": "n1", "latex": "E=mc^2"},
            {"op": "upsert_node", "id": "n3", "kind": "fact", "label": "引用 PDF", "parent_id": "n1", "ref_doc_ids": [lite_doc_id]},
        ],
    )

    # 副库 B：另一宿主离线新建画板
    saved_b = store_b.push_cards(
        title="Antigravity 离线画板",
        ops=[{"op": "upsert_node", "id": "b1", "kind": "issue", "label": "多宿主同步", "parent_id": None}],
    )
    board_b_id = saved_b["board"]["board_id"]

    # 确认两个不同目录的副库均已自动写入注册表
    reg_data = json.loads(reg_path.read_text(encoding="utf-8"))
    assert len(reg_data["stores"]) == 2

    # 第一次合入：两张画板、3 个检查点与 1 份离线 PDF 全部合入主库
    sync1 = sync_lite_stores_to_db(db)
    assert sync1["errors"] == []
    assert sync1["scanned_stores"] == 2
    assert sync1["boards_created"] == 2
    assert sync1["checkpoints_imported"] == 3
    assert sync1["references_imported"] == 1

    board_a = get_thinking_board(db, board_a_id)
    assert board_a["title"] == "Codex 离线论文画板"
    ckpts_a = list_checkpoints(db, board_a_id)
    assert len(ckpts_a) == 2
    nodes_a = {n["id"]: n for n in ckpts_a[-1]["graph"]["nodes"]}
    assert nodes_a["n2"]["latex"] == "E=mc^2"
    assert not nodes_a["n3"]["ref_doc_ids"][0].startswith("litedoc-")

    # 第二次无变化合入：完全幂等
    sync2 = sync_lite_stores_to_db(db)
    assert sync2["boards_created"] == 0
    assert sync2["checkpoints_imported"] == 0
    assert sync2["references_imported"] == 0

    # 用户在主库删除 board_b，同时离线副库给 board_a 追加一个新检查点
    delete_thinking_board(db, board_b_id)
    store_a.push_cards(
        board_id=board_a_id,
        ops=[{"op": "upsert_node", "id": "n4", "kind": "conclusion", "label": "后续离线补充结论", "parent_id": "n1", "ai_review": "需验证泛化边界"}],
    )

    sync3 = sync_lite_stores_to_db(db)
    assert sync3["boards_created"] == 0
    assert sync3["checkpoints_imported"] == 1
    assert len(list_checkpoints(db, board_a_id)) == 3
    with pytest.raises(Exception):
        get_thinking_board(db, board_b_id)

    # 备份恢复校验通过
    backup_pkg = client.get("/api/backup").json()
    restore_check = create_app(db_path=tmp_path / "lite-sync-restore.db", auth_password="pw")
    try:
        restored_counts = restore_check.state.db.restore_backup(backup_pkg)
        assert restored_counts["thinking_boards"] >= 1
    finally:
        restore_check.state.db.close()


def test_agent_triage_diagnostic_online_pitfall_recall_and_zero_diary_pollution(app_and_client):
    """验证在线 /api/agent/v1/thinking/triage-diagnostic 零模型拆解、历史踩坑召回、open_blockers 连通子树与零日记污染。"""
    app, client = app_and_client
    read_only = _issue_token(client, "DiagRead", ["read"])
    writer = _issue_token(client, "DiagWrite", ["read", "write"])
    ro_headers = {"Authorization": f"Bearer {read_only['raw_token']}"}
    rw_headers = {"Authorization": f"Bearer {writer['raw_token']}"}

    with TestClient(app) as anon:
        # 1. 默认 add_inbox 不传 kb_mode 时自动按 sidecar 旁路隔离入库
        inbox_res = anon.post(
            "/api/agent/v1/inbox/add",
            headers=rw_headers,
            json={
                "title": "OperationalError ESCAPE 转义排障手册",
                "content": "在 server/plugins/thinking.py:1445 执行 SQLite LIKE 时必须加 ESCAPE 子句。",
                "source_path": "server/plugins/thinking.py",
            },
        )
        assert inbox_res.status_code == 200, inbox_res.text
        assert inbox_res.json()["document"]["kb_mode"] == "sidecar"

        # 2. 预先创建一张带 pitfall 与 located 中间层卡片的历史画板
        hist = anon.post(
            "/api/agent/v1/boards/push-cards",
            headers=rw_headers,
            json={
                "title": "历史排障：SQLite LIKE 转义与阻塞",
                "ops": [
                    {"op": "upsert_node", "id": "h_root", "kind": "issue", "dev_status": "verified", "label": "检索接口异常", "parent_id": None},
                    {"op": "upsert_node", "id": "h_mid", "kind": "fact", "dev_status": "located", "label": "定位 thinking.py", "parent_id": "h_root"},
                    {
                        "op": "upsert_node",
                        "id": "h_leaf_open",
                        "kind": "con",
                        "dev_status": "pitfall",
                        "label": "SQLite LIKE 未加 ESCAPE 引发 OperationalError 或下划线误匹配",
                        "parent_id": "h_mid",
                        "note": "server/plugins/thinking.py:1445",
                    },
                ],
            },
        )
        assert hist.status_code == 200, hist.text
        hist_board_id = hist.json()["board"]["board_id"]

        # 验证 view=open_blockers 保留祖先节点 h_root -> h_mid -> h_leaf_open 与完整连通边
        ob = anon.get(f"/api/agent/v1/boards/{hist_board_id}?view=open_blockers", headers=ro_headers)
        assert ob.status_code == 200, ob.text
        ob_data = ob.json()
        ob_node_ids = {n["id"] for n in ob_data["graph"]["nodes"]}
        assert {"h_root", "h_mid", "h_leaf_open"} <= ob_node_ids
        assert len(ob_data["graph"]["edges"]) == 2

        # 3. read-only 令牌可 persist=False 干跑拆树，但 persist=True 被 403 拦截
        sample_tb = (
            'Traceback (most recent call last):\n'
            '  File "server/plugins/thinking.py", line 1445, in search_workspace_knowledge\n'
            '    rows = conn.execute(sql).fetchall()\n'
            'sqlite3.OperationalError: near "ESCAPE": syntax error\n'
        )
        dry = anon.post(
            "/api/agent/v1/thinking/triage-diagnostic",
            headers=ro_headers,
            json={"raw_text": sample_tb, "persist": False},
        )
        assert dry.status_code == 200, dry.text
        assert dry.json()["persisted"] is False
        assert dry.json()["diagnostic_kind"] == "python_traceback"
        assert len(dry.json()["recalled_pitfalls"]) >= 1

        denied = anon.post(
            "/api/agent/v1/thinking/triage-diagnostic",
            headers=ro_headers,
            json={"raw_text": sample_tb, "persist": True},
        )
        assert denied.status_code == 403

        # 4. 通过统一 MCP 分发入口调用 pensieve_app_triage_diagnostic 持久化建图
        mcp_res = anon.post(
            "/api/agent/v1/mcp/call",
            headers=rw_headers,
            json={
                "name": "pensieve_app_triage_diagnostic",
                "arguments": {"raw_text": sample_tb},
            },
        )
        assert mcp_res.status_code == 200, mcp_res.text
        sc = mcp_res.json()["structured_content"]
        assert sc["persisted"] is True
        assert sc["created"] is True
        assert any(n.get("stage") == "candidate" for n in sc["graph"]["nodes"])

    # 5. 严格验证零个人日记、零候选池与零个人数据集污染
    db = app.state.db
    assert db._conn.execute("SELECT count(*) FROM diaries").fetchone()[0] == 0
    assert db._conn.execute("SELECT count(*) FROM candidates").fetchone()[0] == 0
    assert db._conn.execute("SELECT count(*) FROM dataset_items").fetchone()[0] == 0
