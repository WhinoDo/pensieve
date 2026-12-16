"""端到端：写作 → 提交 → 任务提取 → 候选确认 → 正式条目。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from server.main import create_app

SAMPLE = """【开头】
日期：2026-09-28
一句话：上午先写周报，更喜欢安静的工作环境。

【状态】
精力：偏低
心情：平静

【内容】
早上在回邮件和写周报之间犹豫，最后先写了周报。
下午同事约咖啡店，我更想在安静的地方工作。
我平时也更喜欢安静的工作环境。
"""


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=tmp_path / "e2e.db", auth_password="pw")
    with TestClient(app) as c:
        app.state.job_worker.stop()
        c.post("/api/login", json={"password": "pw"})
        yield c


def test_full_journey_without_llm(client: TestClient):
    """未配置模型应可见地失败；合法空结果单独测试。"""
    # 1. 建日记
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    assert diary["created"] is True

    # 2. 保存草稿
    draft = client.put(
        f"/api/diaries/{diary['id']}/draft",
        json={"body": SAMPLE, "expected_version": diary["draft"]["draft_version"]},
    ).json()
    assert draft["body"] == SAMPLE

    # 3. 提交
    submit = client.post(
        f"/api/diaries/{diary['id']}/submit",
        json={"body": SAMPLE, "expected_version": draft["draft_version"]},
    ).json()
    assert submit["ok"] is True
    job_id = submit["job_id"]

    # 4. 直接执行一次 worker（TestClient 环境下后台线程可能已跑，这里手动保证）
    worker = client.app.state.job_worker
    if worker:
        for _ in range(5):
            if not worker.run_once():
                break

    # 5. 任务终态
    job = client.get(f"/api/jobs/{job_id}").json()
    assert job["status"] == "failed"
    assert "未配置" in job["error_detail"]

    # 6. 版本列表
    revs = client.get(f"/api/diaries/{diary['id']}/revisions").json()["revisions"]
    assert len(revs) == 1
    assert revs[0]["body_hash"]


def test_full_journey_with_injected_candidates(client: TestClient):
    """注入候选（模拟 LLM 结果）→ 确认 → 正式条目。"""
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    submit = client.post(
        f"/api/diaries/{diary['id']}/submit", json={"body": SAMPLE, "expected_version": diary["draft"]["draft_version"]}
    ).json()
    revision_id = submit["revision_id"]

    # 模拟提取结果写入
    db = client.app.state.db
    candidates = [
        {
            "id": "cand-pref-quiet",
            "kind": "preference",
            "payload": {"topic": "工作环境", "preferred": "安静", "scope": "工作时"},
            "display_text": "偏好工作环境：安静",
            "statement_type": "explicit_statement",
            "evidence": [{"block": "内容", "quote": "我平时也更喜欢安静的工作环境。"}],
            "review_status": "proposed",
            "memory_eligible": False,
            "export_eligible": True,
        },
        {
            "id": "cand-event-report",
            "kind": "event",
            "payload": {"title": "先写周报再回邮件"},
            "display_text": "上午先写周报，午饭后回邮件",
            "statement_type": "observed_action",
            "evidence": [{"block": "内容", "quote": "最后先写了周报"}],
            "review_status": "proposed",
        },
    ]
    db.insert_candidates(revision_id, candidates)

    # 待确认列表
    pending = client.get("/api/candidates/pending").json()
    assert pending["total"] == 2
    assert pending["candidates"][0]["kind"] in {"preference", "event"}

    # 逐条确认（携带服务端同步版本：缺版本或过期都会被明确拒绝）
    versions = {c["id"]: c["entity_version"] for c in pending["candidates"]}
    res1 = client.post(
        "/api/candidates/cand-pref-quiet/review",
        json={"action": "approve",
              "expected_entity_version": versions["cand-pref-quiet"]},
    ).json()
    assert res1["status"] == "approved"
    assert res1["item_id"]

    res2 = client.post(
        "/api/candidates/cand-event-report/review",
        json={"action": "reject",
              "expected_entity_version": versions["cand-event-report"]},
    ).json()
    assert res2["status"] == "rejected"

    # 正式条目
    items = client.get("/api/items").json()["items"]
    assert len(items) == 1
    assert items[0]["kind"] == "preference"
    assert items[0]["logical_id"].startswith("preference-")

    # 候选队列清空
    pending2 = client.get("/api/candidates/pending").json()
    assert pending2["total"] == 0


def test_batch_approve(client: TestClient):
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    submit = client.post(f"/api/diaries/{diary['id']}/submit", json={"body": SAMPLE, "expected_version": diary["draft"]["draft_version"]}).json()
    db = client.app.state.db
    for i in range(3):
        db.insert_candidates(
            submit["revision_id"],
            [
                {
                    "id": f"cand-{i}",
                    "kind": "state",
                    "payload": {"dimension": "精力", "value": f"状态{i}"},
                    "display_text": f"状态{i}",
                    "statement_type": "explicit_statement",
                    "evidence": [{"block": "状态", "quote": "精力：偏低"}],
                    "review_status": "proposed",
                }
            ],
        )
    pending = client.get("/api/candidates/pending").json()
    versions = {c["id"]: c["entity_version"] for c in pending["candidates"]}
    res = client.post(
        "/api/candidates/batch-review",
        json={
            "action": "approve",
            "candidate_ids": ["cand-0", "cand-1", "cand-2"],
            "items": [
                {"id": cid, "expected_entity_version": versions[cid]}
                for cid in ("cand-0", "cand-1", "cand-2")
            ],
        },
    ).json()
    assert res["approved"] == 3, res
    items = client.get("/api/items").json()["items"]
    assert len(items) == 3


def test_sse_endpoint_registered(client: TestClient):
    """SSE 端点已注册且事件总线可用。"""
    # 事件总线可用
    bus = client.app.state.event_bus
    event = bus.publish(job_id="j-test", kind="extract", status="succeeded")
    assert event.job_id == "j-test"
    # 路由存在（openapi 里能看到）
    schema = client.get("/openapi.json").json()
    assert "/api/events" in schema.get("paths", {})
