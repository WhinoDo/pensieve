"""p3-server-plugins 分区审查修复的回归测试。

覆盖：writing（默认事件总线 / assist 在飞槽位 / null 正文收敛 / SSE 去重）、
imports（格式校验 / new_version 计数 / 收窄异常 / 死路由移除）、
judgments（分页下推 / 下载头注入防护）、review（批量审核失败明细）、
export（列表 manifest 摘要化）、meta（单调时钟运行时长）。
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from server.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=tmp_path / "fix-p3.db", auth_password="pw")
    with TestClient(app) as c:
        c.post("/api/login", json={"password": "pw"})
        yield c


# —— writing.py ————————————————————————————————————————


def test_event_bus_is_per_app_and_shared_with_worker(client: TestClient):
    """worker 与 SSE 必须是同一个总线实例，但不能是全局默认实例。

    同一应用内：worker 与 /api/events 共用一个总线，否则 SSE 收不到任务事件。
    跨应用：每个应用各持自己的总线——挂到全局默认实例会让别的库（测试库、
    备份库）绑上去后，其变化串进本应用的 SSE。
    """
    from server.events import get_default_bus

    app = client.app
    assert app.state.event_bus is app.state.job_worker.event_bus
    assert app.state.event_bus is not get_default_bus()


def test_two_apps_do_not_share_event_bus(tmp_path):
    """负控：两个应用互不共享总线，也各自绑定自己的数据库。"""
    app_a = create_app(db_path=tmp_path / "p3-app-a.db", auth_password="pw")
    app_b = create_app(db_path=tmp_path / "p3-app-b.db", auth_password="pw")
    with TestClient(app_a) as client_a, TestClient(app_b) as client_b:
        client_a.app.state.job_worker.stop()
        client_b.app.state.job_worker.stop()
        assert client_a.app.state.event_bus is not client_b.app.state.event_bus
        assert client_a.app.state.job_worker.event_bus is client_a.app.state.event_bus
        assert client_b.app.state.job_worker.event_bus is client_b.app.state.event_bus


def test_submit_coalesces_null_content_and_draft_body(client: TestClient, monkeypatch):
    """SQLite 行总带 content/body 键，NULL 值会绕过 dict.get 的默认值：
    提交时必须把 None 收敛为空串（422），而不是带着 None 去解析（500）。"""
    database = client.app.state.db
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-30"}).json()
    diary_id = diary["id"]

    # 草稿存在但 body 为 NULL
    monkeypatch.setattr(
        database,
        "get_draft",
        lambda _id: {"diary_id": _id, "body": None, "draft_version": 1, "device_id": None, "updated_at": ""},
    )
    res = client.post(f"/api/diaries/{diary_id}/submit", json={"expected_version": 1})
    assert res.status_code == 422

    # 无草稿、diary.content 为 NULL
    monkeypatch.setattr(database, "get_draft", lambda _id: None)
    real_get_diary = database.get_diary
    monkeypatch.setattr(
        database, "get_diary", lambda _id: {**real_get_diary(_id), "content": None}
    )
    res = client.post(f"/api/diaries/{diary_id}/submit", json={"expected_version": 0})
    assert res.status_code == 422


def test_sse_delivers_each_event_exactly_once(client: TestClient, monkeypatch):
    """SSE 不得重复推送：订阅后的事件走队列，注册前的事件走补发，二者不重叠。

    端点现在用 EventBus.subscribe_with_backlog()：在同一把锁内"先取补发历史、
    再注册订阅者"，因此不存在"订阅与补发之间"那个窗口，重复推送从结构上被消除，
    不再依赖按 event_id 去重。"""
    import asyncio

    monkeypatch.setattr("server.plugins.writing._HEARTBEAT_SECONDS", 0.2)
    app = client.app
    bus = app.state.event_bus
    token = app.state.db.create_session()["token"]
    first = bus.publish(job_id="j1", kind="extract", status="succeeded")

    async def runner() -> list[str]:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/events",
            "raw_path": b"/api/events",
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"host", b"test"),
                (b"cookie", f"pensieve_session={token}".encode()),
                (b"last-event-id", first.event_id.encode()),
            ],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
        }
        chunks: list[str] = []
        disconnect = asyncio.Event()

        async def receive():
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.body":
                chunks.append(message.get("body", b"").decode())

        task = asyncio.create_task(app(scope, receive, send))
        # 流已建立后再发布：此时订阅已注册，事件只能来自队列
        deadline = time.time() + 5
        while time.time() < deadline and not any(": connected" in c for c in chunks):
            await asyncio.sleep(0.02)
        bus.publish(job_id="j2", kind="extract", status="succeeded")
        deadline = time.time() + 5
        while time.time() < deadline and not any("j2" in c for c in chunks):
            await asyncio.sleep(0.02)
        disconnect.set()
        await task
        return chunks

    chunks = asyncio.run(runner())
    events = []
    for chunk in chunks:
        for line in chunk.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[len("data:"):]))
    ids = [e["event_id"] for e in events]
    assert [e["job_id"] for e in events] == ["j2"], chunks
    assert len(ids) == len(set(ids)), f"事件重复推送：{ids}"


def test_subscribe_with_backlog_has_no_subscribe_replay_window():
    """原子原语：补发与注册在同一把锁内，订阅前后的事件各只出现一次。"""
    import asyncio

    async def scenario():
        from server.events import EventBus
        bus = EventBus()
        bus.publish(job_id="before", kind="x", status="queued")
        sub_id, queue, backlog, recognized = bus.subscribe_with_backlog(None)
        # 订阅完成后发布：只应进队列
        bus.publish(job_id="after", kind="x", status="queued")
        await asyncio.sleep(0)  # 让 call_soon_threadsafe/直接入队完成
        return bus, sub_id, queue, backlog, recognized

    bus, sub_id, queue, backlog, recognized = asyncio.run(scenario())
    try:
        assert recognized is True
        assert [e.job_id for e in backlog] == ["before"], "订阅前的历史应作为补发"
        assert queue.qsize() == 1, "订阅后的事件只进队列"
        assert queue.get_nowait().job_id == "after"
        # 补发与队列无重叠：合起来每个事件恰好一次
        assert {e.job_id for e in backlog}.isdisjoint({"after"})
    finally:
        bus.unsubscribe(sub_id)


# —— imports.py ———————————————————————————————————————


def _item(id: str, logical: str, version: int = 1) -> dict[str, Any]:
    return {
        "schema_version": "personal-dataset/1",
        "id": id,
        "logical_id": logical,
        "item_version": version,
        "owner_id": "pensieve",
        "kind": "fact",
        "payload": {"statement": "x"},
        "display_text": id,
        "statement_type": "explicit_statement",
        "evidence": [{"block": "内容", "quote": "原文"}],
        "review_status": "approved",
        "memory_eligible": False,
        "export_eligible": True,
    }


def _jsonl(*items: dict[str, Any]) -> str:
    return "\n".join(json.dumps(it, ensure_ascii=False) for it in items) + "\n"


def _preview(client: TestClient, content: str, **kw: Any) -> dict[str, Any]:
    res = client.post(
        "/api/imports/preview", json={"content": content, **kw}
    )
    assert res.status_code == 200
    return res.json()


def test_import_preview_rejects_unknown_format(client: TestClient):
    res = client.post(
        "/api/imports/preview", json={"content": "", "format": "csv"}
    )
    assert res.status_code == 400
    assert "csv" in res.json()["detail"]


def test_import_preview_counts_new_version_bucket(client: TestClient):
    """同 logical_id 更高版本应计入独立的 new_version 桶，与逐条状态一致。"""
    database = client.app.state.db
    database.upsert_dataset_item(
        {
            "id": "a",
            "logical_id": "l-a",
            "item_version": 1,
            "kind": "fact",
            "payload": {"statement": "old"},
            "display_text": "old",
            "status": "approved",
            "source": {},
            "content_hash": "h-old",
        }
    )
    data = _preview(client, _jsonl(_item("a2", "l-a", version=2)))
    assert data["items"][0]["status"] == "new_version"
    assert data["counts"]["new_version"] == 1
    assert data["counts"]["new"] == 0


def test_import_preview_invalid_row_reports_validation_error(client: TestClient):
    """收窄异常后 PersonalSchemaError 仍应命中 invalid 分支并给出原因。"""
    data = _preview(client, json.dumps({"id": "x", "schema_version": "wrong"}) + "\n")
    assert data["counts"]["invalid"] == 1
    assert data["items"][0]["status"] == "invalid"
    assert "schema_version" in data["items"][0]["error"]


def test_import_stub_apply_route_removed(client: TestClient):
    """恒 400 的 /api/imports/{preview_id}/apply 桩路由已移除。

    未匹配的 POST 会落到 SPA catch-all（GET）上返回 405，无 catch-all 时为 404。"""
    res = client.post("/api/imports/some-preview/apply", json={})
    assert res.status_code in (404, 405)
    assert "请使用 POST /api/imports/apply" not in res.text


# —— judgments.py ——————————————————————————————————————


def _seed_two_cases(database: Any) -> None:
    now = "2026-09-30T00:00:00+00:00"
    diary = database.insert_diary("2026-09-30", "拆解来源正文。")
    rev = database.create_revision(
        diary["id"], "拆解来源正文。", template_version="legacy_unstructured"
    )
    with database.transaction():
        database._conn.execute(
            "INSERT INTO processing_runs(id, revision_id, owner_id, capture_mode,"
            " recipe_version, input_hash, status, created_at, updated_at)"
            " VALUES ('run-fix-1', ?, 'pensieve', 'template', 'test/1', ?, 'preview_ready', ?, ?)",
            (rev["id"], "0" * 64, now, now),
        )
        for case_id, version in (("case-a", 1), ("case-a", 2), ("case-b", 1)):
            database._conn.execute(
                "INSERT INTO judgment_case_versions(case_id, case_version, owner_id,"
                " lineage_group_id, run_id, payload_json, content_hash, source_state, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    case_id,
                    version,
                    "pensieve",
                    f"lg-{case_id}",
                    "run-fix-1",
                    json.dumps({"case_id": case_id, "case_version": version}),
                    "a" * 64,
                    "current",
                    now,
                ),
            )


def test_judgment_case_list_pagination(client: TestClient):
    """分页下推 SQL：total 用 COUNT 计算，每页只物化请求的行。"""
    _seed_two_cases(client.app.state.db)

    first = client.get("/api/judgment-cases", params={"limit": 1}).json()
    assert first["total"] == 2
    assert [c["case"]["case_id"] for c in first["cases"]] == ["case-a"]
    assert first["cases"][0]["case"]["case_version"] == 2  # 只取每案例最新版本

    second = client.get(
        "/api/judgment-cases", params={"limit": 1, "offset": 1}
    ).json()
    assert second["total"] == 2
    assert [c["case"]["case_id"] for c in second["cases"]] == ["case-b"]


def test_dataset_export_download_rejects_malformed_id(client: TestClient):
    """export_id 直接拼进 Content-Disposition，畸形 id 必须提前 404。"""
    for bad in ("x%0Ay", "x%22y", "x%20y"):
        res = client.get(f"/api/dataset-exports/{bad}/download")
        assert res.status_code == 404
    # 合法格式的未知 id 仍走原查询路径（409 导出不存在）
    res = client.get("/api/dataset-exports/deadbeef/download")
    assert res.status_code == 409
    assert "导出不存在" in res.json()["detail"]


# —— review.py ————————————————————————————————————————


def test_batch_review_reports_failed_ids(client: TestClient):
    res = client.post(
        "/api/candidates/batch-review",
        json={"action": "approve", "candidate_ids": ["ghost-1", "ghost-2"]},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["approved"] == 0
    assert data["errors"] == 2
    assert [f["id"] for f in data["failed"]] == ["ghost-1", "ghost-2"]
    assert all(f["reason"] for f in data["failed"])


# —— export.py ————————————————————————————————————————


def test_list_exports_manifest_is_compact(client: TestClient):
    """列表只返回 manifest 摘要；逐条明细走单条导出端点。"""
    database = client.app.state.db
    database.upsert_dataset_item(
        {
            "id": "item-0",
            "logical_id": "l-0",
            "item_version": 1,
            "kind": "fact",
            "payload": {"statement": "事实"},
            "display_text": "事实",
            "status": "approved",
            "source": {"diary_id": "d0", "revision_id": "rev-0"},
            "content_hash": "h0",
        }
    )
    created = client.post(
        "/api/datasets/exports", json={"format": "personal-jsonl", "seed": "s1", "expected_version": client.get('/api/items').json()["dataset_version"]}
    ).json()
    export_id = created["id"]

    listed = client.get("/api/datasets/exports").json()["exports"]
    entry = next(e for e in listed if e["id"] == export_id)
    assert "item_count" in entry["manifest"]
    for bulky in ("items", "split_item_refs", "source_groups"):
        assert bulky not in entry["manifest"]

    detail = client.get(f"/api/datasets/exports/{export_id}").json()
    assert "items" in detail["manifest"]


# —— meta.py ——————————————————————————————————————————


def test_meta_uptime_uses_monotonic(client: TestClient):
    from server.plugins import meta as meta_module

    data = client.get("/api/meta").json()
    assert data["uptime_seconds"] >= 0
    # _STARTED 必须来自单调时钟：用 epoch 的 time.time() 相减会是巨大负数
    assert 0 <= time.monotonic() - meta_module._STARTED < 3600
