"""Iteration 19: 双库画板摘要零 JSON 解析快路径与开发者调用链/单测回归诊断解析验证。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from server.main import create_app
from server.thinking_graph import (
    create_checkpoint,
    create_thinking_board,
    list_thinking_boards,
    update_checkpoint_graph_in_place,
)
from tools.pensieve_lite_store import LiteBoardStore, parse_diagnostic_to_graph_ops


def test_lite_board_store_scalar_node_count_fastpath_and_null_backfill(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    reg_file = tmp_path / "lite-reg.json"
    monkeypatch.setenv("PENSIEVE_LITE_REGISTRY_PATH", str(reg_file))  # type: ignore[attr-defined]
    db_file = tmp_path / "plugin-boards.db"

    # 1. 模拟旧版无 node_count 列的 SQLite 副库升级迁移
    raw_conn = sqlite3.connect(str(db_file))
    raw_conn.execute(
        """
        CREATE TABLE boards (
            board_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            body TEXT NOT NULL DEFAULT '',
            mood TEXT,
            energy TEXT,
            graph_json TEXT NOT NULL,
            content_version INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    legacy_graph = {
        "nodes": [
            {"id": f"n_{i}", "kind": "fact", "label": f"旧版节点 {i}", "parent_id": None}
            for i in range(7)
        ],
        "edges": [],
    }
    raw_conn.execute(
        "INSERT INTO boards VALUES (?,?,?,?,?,?,?,?,?)",
        (
            "board-legacy-01",
            "旧版排障画板",
            "历史排障正文" * 40,
            None,
            None,
            json.dumps(legacy_graph, ensure_ascii=False),
            1,
            "2026-12-01T00:00:00Z",
            "2026-12-01T00:00:00Z",
        ),
    )
    raw_conn.commit()
    raw_conn.close()

    store = LiteBoardStore(db_file)
    try:
        listed = store.list_boards()
        assert len(listed) == 1
        assert listed[0]["board_id"] == "board-legacy-01"
        assert listed[0]["node_count"] == 7
        assert len(listed[0]["preview"]) == 120

        # 2. 模拟裸 SQL 插入 node_count=NULL 的兼容回退
        with store._lock, store._connect() as conn:
            conn.execute(
                "INSERT INTO boards(board_id, title, body, graph_json, node_count, content_version, created_at, updated_at) VALUES (?,?,?,?,NULL,1,?,?)",
                (
                    "board-raw-null",
                    "裸插兼容画板",
                    "简短说明",
                    json.dumps({"nodes": [{"id": "a", "kind": "issue", "label": "A", "parent_id": None}], "edges": []}),
                    "2026-12-02T00:00:00Z",
                    "2026-12-02T00:00:00Z",
                ),
            )
        listed2 = {b["board_id"]: b for b in store.list_boards()}
        assert listed2["board-raw-null"]["node_count"] == 1

        # 3. push_cards 增量更新自动同步维护标量 node_count
        pushed = store.push_cards(
            board_id="board-legacy-01",
            ops=[
                {"op": "upsert_node", "id": "n_new_8", "kind": "action", "label": "新增修复卡", "parent_id": "n_0"},
            ],
        )
        assert pushed["board"]["node_count"] == 8
        listed3 = {b["board_id"]: b for b in store.list_boards()}
        assert listed3["board-legacy-01"]["node_count"] == 8
    finally:
        store.close()


def test_desktop_list_thinking_boards_tip_cache_single_scalar_sql_and_coherence(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "boards.db", auth_password="pw")
    app.state.job_worker.stop()
    try:
        db = app.state.db
        b = create_thinking_board(db, title="开发逻辑攻关板", body="核心上下文")
        bid = b["board_id"]
        c1 = create_checkpoint(
            db,
            diary_id=bid,
            parent_ckpt_id=None,
            diary_body_snapshot="核心上下文",
            graph={
                "nodes": [
                    {"id": "n1", "kind": "issue", "label": "议题 1", "parent_id": None},
                    {"id": "n2", "kind": "fact", "label": "事实 2", "parent_id": "n1"},
                ],
                "edges": [],
            },
        )
        # First read populates _BOARD_TIP_COUNT_CACHE
        first = list_thinking_boards(db)
        assert first[0]["node_count"] == 2

        # Warm read executes only 1 scalar SELECT (0 json_array_length overflow reads)
        with db.read_snapshot():
            pass
        traced: list[str] = []
        for c in getattr(db, "_read_pool", []):
            c.set_trace_callback(traced.append)
        db._conn.set_trace_callback(traced.append)
        warm = list_thinking_boards(db)
        for c in getattr(db, "_read_pool", []):
            c.set_trace_callback(None)
        db._conn.set_trace_callback(None)

        selects = [s for s in traced if s.lstrip().upper().startswith("SELECT")]
        assert len(selects) == 1
        assert "json_array_length" not in selects[0]
        assert warm[0]["node_count"] == 2

        # In-place update invalidates cache immediately
        update_checkpoint_graph_in_place(
            db,
            c1["ckpt_id"],
            {
                "nodes": [
                    {"id": "n1", "kind": "issue", "label": "议题 1", "parent_id": None},
                    {"id": "n2", "kind": "fact", "label": "事实 2", "parent_id": "n1"},
                    {"id": "n3", "kind": "action", "label": "行动 3", "parent_id": "n2"},
                ],
                "edges": [],
            },
        )
        updated = list_thinking_boards(db)
        assert updated[0]["node_count"] == 3
    finally:
        app.state.db.close()


def test_call_flow_and_pytest_report_zero_llm_triage_parsers(tmp_path: Path) -> None:
    flow_text = (
        "frontend/src/features/writing/WritePage.tsx:666\n"
        "-> fetchPersonalProfile (frontend/src/features/thinking/api.ts:306)\n"
        "-> server/memory/profile_kb.py:180 [卡点: 同请求双扫 80 行 JSON]\n"
        "-> [踩坑: server/memory/tracks/guard.py:42 撤回记忆必须 0ms 失效]\n"
        "-> [已验证: 标量水位缓存提速 6.67x]"
    )
    flow_plan = parse_diagnostic_to_graph_ops(flow_text)
    assert flow_plan["diagnostic_kind"] == "call_flow"
    assert flow_plan["risk_count"] == 1
    statuses = [op.get("dev_status") for op in flow_plan["ops"]]
    assert "open" in statuses
    assert "pitfall" in statuses
    assert "verified" in statuses
    canonicals = {a["canonical"] for a in flow_plan["anchors"]}
    assert "server/memory/profile_kb.py:180" in canonicals

    pytest_text = (
        "FAILED tests/test_lite_sync.py::test_null_count - AssertionError: assert 0 == 7\n"
        "E   AssertionError: expected 7 nodes on legacy row\n"
        "tests/test_lite_sync.py:142: AssertionError"
    )
    test_plan = parse_diagnostic_to_graph_ops(pytest_text)
    assert test_plan["diagnostic_kind"] == "test_report"
    assert test_plan["risk_count"] == 1
    assert any(a["canonical"] == "tests/test_lite_sync.py:142" for a in test_plan["anchors"])

    # Also verify Agent HTTP endpoint `/api/agent/v1/thinking/triage-diagnostic`
    app = create_app(db_path=tmp_path / "agent_triage.db", auth_password="pw")
    app.state.job_worker.stop()
    try:
        client = TestClient(app)
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200
        tok = client.post(
            "/api/agent-tokens",
            json={"label": "iter19", "scopes": ["read", "write"]},
        ).json()["raw_token"]
        res = client.post(
            "/api/agent/v1/thinking/triage-diagnostic",
            headers={"Authorization": f"Bearer {tok}"},
            json={"raw_text": flow_text, "title": "画像调用脉络攻关", "recall_pitfalls": False},
        )
        assert res.status_code == 200
        data = res.json()
        assert data["diagnostic_kind"] == "call_flow"
        assert len(data["graph"]["nodes"]) == 5
    finally:
        app.state.db.close()
