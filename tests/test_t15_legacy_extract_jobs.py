"""T15 旧 `/extract` 持久任务键（§5.2 / §11 第 7 项）：合成真业务回归。

覆盖：无键兼容、成功丢响应重放、同键异文拒绝、完成后版本变化仍先命中存储身份、
两连接并发只一次模型调用与一次业务提交、崩溃后同键/worker 恢复过期租约、旧租约
迟到不写回、模型运行期间真实改版/撤回/删除、三处写故障整库回滚且去故障可重试、
finish 故障不丢请求身份、purge 清空任务结果后重放只得到删除状态、job kind 隔离。

只用临时 SQLite 与合成日记；不读真实 `data/pensieve.db`、真实日记、备份或导出，
模型边界是假函数（不连供应商）。本文件只编写，本轮不执行 pytest。
"""

from __future__ import annotations

import copy
import json
import threading
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from server.db import Database
from server.main import create_app
from server.sync.journal import current_entity_version
from tests.test_diary import GOOD_ROW

GATE_SECONDS = 15.0
JOIN_SECONDS = 30.0
CONTENT = "早上纠结先写周报还是先回邮件，最后选了先写周报。"
EDITED_CONTENT = "模型运行期间另一请求写入的新正文：改成先写周报。"


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=tmp_path / "t15-extract-jobs.db", auth_password="pw")
    with TestClient(app) as c:
        app.state.job_worker.stop()
        assert c.post("/api/login", json={"password": "pw"}).status_code == 200
        yield c


def make_row(diary_date: str) -> dict[str, Any]:
    """一条合法的 schema v2 候选行（沿用 test_diary 的合成样例，ID 每次唯一）。"""
    row = copy.deepcopy(GOOD_ROW)
    row.update(schema_version=2, source="reconstructed", reviewed=False, label_version="v1")
    row["id"] = f"dia-{uuid.uuid4().hex[:12]}"
    row["group_id"] = f"dia-{diary_date}"
    return row


@pytest.fixture()
def stub_model(monkeypatch: pytest.MonkeyPatch):
    calls: list[dict[str, Any]] = []

    def fake(content: str, diary_date: str, existing_goals=None):
        calls.append({"content": content, "diary_date": diary_date})
        return [make_row(diary_date)], 0

    monkeypatch.setattr("server.plugins.diary.extract_scenarios", fake)
    return calls


def create_diary(client: TestClient, diary_date: str = "2026-10-20") -> dict[str, Any]:
    response = client.post(
        "/api/diaries", json={"diary_date": diary_date, "content": CONTENT}
    )
    assert response.status_code == 201, response.text
    return response.json()


def diary_snapshot(db: Database, diary_id: str, diary_date: str) -> dict[str, Any]:
    diary = db.get_diary(diary_id) or {}
    with db._lock:
        runs = db._conn.execute("SELECT COUNT(*) FROM generation_runs").fetchone()[0]
        journal = db._conn.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE owner_id='pensieve'"
        ).fetchone()[0]
    return {
        "content": diary.get("content"),
        "last_extracted_at": diary.get("last_extracted_at"),
        "version": current_entity_version(db, "diary", diary_id),
        "records": db.count_diary_records(diary_date),
        "runs": int(runs),
        "journal_rows": int(journal),
    }


def extract_jobs(db: Database) -> list[dict[str, Any]]:
    with db._lock:
        return [
            dict(row)
            for row in db._conn.execute(
                "SELECT * FROM jobs WHERE kind='diary_extract' ORDER BY created_at"
            ).fetchall()
        ]


def only_extract_job(db: Database) -> dict[str, Any]:
    jobs = extract_jobs(db)
    assert len(jobs) == 1, f"期望恰好一个 diary_extract 任务，实际 {len(jobs)}"
    return jobs[0]


def expire_lease(db: Database, job_id: str) -> None:
    """模拟进程崩溃：租约仍在 running 但已过期（不删除身份/结果）。"""
    with db._lock:
        db._conn.execute(
            "UPDATE jobs SET lease_expires_at=? WHERE id=?",
            ("2000-01-01T00:00:00+00:00", job_id),
        )
        db._commit()


class BlockingModel:
    """第一次调用阻塞、之后立即返回；用于真实交错两连接/worker。"""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self, content: str, diary_date: str, existing_goals=None):
        self.calls.append(content)
        if len(self.calls) == 1:
            self.entered.set()
            assert self.release.wait(GATE_SECONDS), "模型桩没有被放行"
        return [make_row(diary_date)], 0


def post_extract(client: TestClient, diary_id: str, version: int, key: str):
    return client.post(
        f"/api/diaries/{diary_id}/extract",
        json={"expected_version": version, "idempotency_key": key},
    )


# —— 无键兼容与键空间隔离 ———————————————————————————————


def test_unkeyed_path_keeps_sync_shape_and_creates_no_job(client: TestClient, stub_model):
    diary = create_diary(client)
    response = client.post(
        f"/api/diaries/{diary['id']}/extract", json={"expected_version": diary["version"]}
    )
    assert response.status_code == 200, response.text
    assert response.json()["accepted"] == 1
    db = client.app.state.db
    assert extract_jobs(db) == []
    # 旧路径同样没有 202/任务键语义
    assert db.get_diary(diary["id"])["last_extracted_at"] is not None


def test_keyed_job_kind_and_key_are_isolated(client: TestClient, stub_model):
    diary = create_diary(client)
    response = post_extract(client, diary["id"], diary["version"], "client-key-1")
    assert response.status_code == 200, response.text
    db = client.app.state.db
    job = only_extract_job(db)
    assert job["kind"] == "diary_extract"
    assert len(job["idempotency_key"]) == 64
    int(job["idempotency_key"], 16)  # 64 hex
    assert job["input_ref"] == diary["id"]
    assert job["status"] == "succeeded"
    # 与 revision→candidates 的 extract、capture 回执的键空间互不命中
    assert db.find_job("extract", job["idempotency_key"]) is None
    assert db.find_job("capture_receipt", job["idempotency_key"]) is None
    # 任务结果不存正文/quote/候选：只有计数与 record_ids
    stored = job["result_json"]
    assert CONTENT not in stored
    assert '"rows"' not in stored
    assert '"record_ids"' in stored


def test_keyed_request_rejects_missing_or_stale_version_without_job(client: TestClient, stub_model):
    diary = create_diary(client)
    db = client.app.state.db
    before = diary_snapshot(db, diary["id"], diary["diary_date"])

    missing = client.post(
        f"/api/diaries/{diary['id']}/extract", json={"idempotency_key": "k-no-version"}
    )
    assert missing.status_code == 400
    assert missing.json()["detail"]["code"] == "version_required"

    stale = post_extract(client, diary["id"], before["version"] + 1, "k-stale")
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "version_conflict"

    assert client.post(
        "/api/diaries/no-such-diary/extract",
        json={"expected_version": 0, "idempotency_key": "k-missing"},
    ).status_code == 404

    assert stub_model == []
    assert extract_jobs(db) == []
    assert diary_snapshot(db, diary["id"], diary["diary_date"]) == before


# —— 重放与同键异文 ——————————————————————————————————


def test_success_replay_does_not_call_model_again(client: TestClient, stub_model):
    diary = create_diary(client)
    first = post_extract(client, diary["id"], diary["version"], "key-replay")
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["accepted"] == 1

    again = post_extract(client, diary["id"], diary["version"], "key-replay")
    assert again.status_code == 200, again.text
    assert again.json() == first_body
    assert len(stub_model) == 1
    assert only_extract_job(client.app.state.db)["status"] == "succeeded"


def test_replay_after_version_bump_still_hits_stored_identity(client: TestClient, stub_model):
    """发布后日记版本已推进：同键重放必须先命中存储身份，不能重新 hash 当前正文。"""
    diary = create_diary(client)
    original = post_extract(client, diary["id"], diary["version"], "key-bump")
    assert original.status_code == 200, original.text

    refreshed = client.get(f"/api/diaries/{diary['id']}").json()
    edited = client.put(
        f"/api/diaries/{diary['id']}",
        json={"content": EDITED_CONTENT, "expected_version": refreshed["version"]},
    )
    assert edited.status_code == 200, edited.text

    replay = post_extract(client, diary["id"], diary["version"], "key-bump")
    assert replay.status_code == 200, replay.text
    assert replay.json() == original.json()
    assert len(stub_model) == 1, "重放不得再次调用模型"
    # 不因当前正文变化而写入新记录/新记账
    assert client.app.state.db.count_diary_records(diary["diary_date"]) == 1


def test_same_key_for_new_version_is_rejected_without_overwrite(client: TestClient, stub_model):
    diary = create_diary(client)
    assert post_extract(client, diary["id"], diary["version"], "key-reuse").status_code == 200
    db = client.app.state.db
    job_before = only_extract_job(db)

    refreshed = client.get(f"/api/diaries/{diary['id']}").json()
    assert client.put(
        f"/api/diaries/{diary['id']}",
        json={"content": EDITED_CONTENT, "expected_version": refreshed["version"]},
    ).status_code == 200

    rejected = post_extract(client, diary["id"], refreshed["version"] + 1, "key-reuse")
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["detail"]["code"] == "operation_key_reused"
    assert len(stub_model) == 1
    job_after = only_extract_job(db)
    assert job_after["status"] == "succeeded"
    assert job_after["result_json"] == job_before["result_json"]
    assert db.count_diary_records(diary["diary_date"]) == 1


# —— 并发：只一次模型、一次业务提交 ————————————————————————


def test_concurrent_same_key_leases_once_and_calls_model_once(client: TestClient, monkeypatch):
    diary = create_diary(client)
    model = BlockingModel()
    monkeypatch.setattr("server.plugins.diary.extract_scenarios", model)
    outcome: dict[str, Any] = {}

    def reader() -> None:
        outcome["first"] = post_extract(client, diary["id"], diary["version"], "key-concurrent")

    thread = threading.Thread(target=reader, name="t15-keyed-extract", daemon=True)
    thread.start()
    try:
        assert model.entered.wait(GATE_SECONDS), "拆解没有进入模型边界"
        second = post_extract(client, diary["id"], diary["version"], "key-concurrent")
    finally:
        model.release.set()
        thread.join(JOIN_SECONDS)

    assert not thread.is_alive()
    first = outcome["first"]
    assert first.status_code == 200, first.text
    assert second is not None and second.status_code == 202, second.text
    assert second.json()["status"] == "running"
    assert len(model.calls) == 1
    db = client.app.state.db
    assert db.count_diary_records(diary["diary_date"]) == 1
    job = only_extract_job(db)
    assert job["status"] == "succeeded"
    assert int(job["attempts"]) == 1


# —— 过期租约恢复与旧租约迟到 ———————————————————————————


def test_expired_lease_is_recovered_by_next_request(client: TestClient, monkeypatch):
    diary = create_diary(client)
    model = BlockingModel()
    monkeypatch.setattr("server.plugins.diary.extract_scenarios", model)
    outcome: dict[str, Any] = {}

    def reader() -> None:
        outcome["stale"] = post_extract(client, diary["id"], diary["version"], "key-recover")

    thread = threading.Thread(target=reader, name="t15-keyed-expire", daemon=True)
    thread.start()
    try:
        assert model.entered.wait(GATE_SECONDS)
        db = client.app.state.db
        expire_lease(db, only_extract_job(db)["id"])
        recovered = post_extract(client, diary["id"], diary["version"], "key-recover")
        assert recovered.status_code == 200, recovered.text
    finally:
        model.release.set()
        thread.join(JOIN_SECONDS)

    assert not thread.is_alive()
    # 旧执行者的租约已被新执行取代：迟到结果不得写入或覆盖。
    assert outcome["stale"].status_code == 409, outcome["stale"].text
    assert len(model.calls) == 2, "恢复必须重新执行一次模型（业务只提交一次）"
    db = client.app.state.db
    assert db.count_diary_records(diary["diary_date"]) == 1
    job = only_extract_job(db)
    assert job["status"] == "succeeded"
    assert int(job["attempts"]) == 2
    assert len(json.loads(job["result_json"])["result"]["record_ids"]) == 1


def test_worker_recovers_expired_lease(client: TestClient, monkeypatch):
    diary = create_diary(client)
    model = BlockingModel()
    monkeypatch.setattr("server.plugins.diary.extract_scenarios", model)
    outcome: dict[str, Any] = {}

    def reader() -> None:
        outcome["stale"] = post_extract(client, diary["id"], diary["version"], "key-worker")

    thread = threading.Thread(target=reader, name="t15-keyed-worker", daemon=True)
    thread.start()
    try:
        assert model.entered.wait(GATE_SECONDS)
        db = client.app.state.db
        expire_lease(db, only_extract_job(db)["id"])
        # 已注册 worker 无需等用户请求就能恢复过期租约；handler 与路由共用执行函数。
        assert client.app.state.job_worker.run_once() is True
    finally:
        model.release.set()
        thread.join(JOIN_SECONDS)

    assert not thread.is_alive()
    assert outcome["stale"].status_code == 409
    assert len(model.calls) == 2
    db = client.app.state.db
    assert db.count_diary_records(diary["diary_date"]) == 1
    assert only_extract_job(db)["status"] == "succeeded"


# —— 模型运行期间来源真实变化 ————————————————————————————


@pytest.mark.parametrize("action", ["edit", "withdraw", "delete"])
def test_late_result_after_source_change_writes_nothing(client: TestClient, monkeypatch, action: str):
    diary_date = {"edit": "2026-10-21", "withdraw": "2026-10-22", "delete": "2026-10-23"}[action]
    diary = create_diary(client, diary_date)
    db = client.app.state.db
    before = diary_snapshot(db, diary["id"], diary_date)
    model = BlockingModel()
    monkeypatch.setattr("server.plugins.diary.extract_scenarios", model)
    outcome: dict[str, Any] = {}

    def reader() -> None:
        outcome["response"] = post_extract(client, diary["id"], diary["version"], f"key-{action}")

    thread = threading.Thread(target=reader, name=f"t15-keyed-{action}", daemon=True)
    thread.start()
    try:
        assert model.entered.wait(GATE_SECONDS), "拆解没有进入模型边界"
        if action == "edit":
            changed = client.put(
                f"/api/diaries/{diary['id']}",
                json={"content": EDITED_CONTENT, "expected_version": before["version"]},
            )
        elif action == "withdraw":
            changed = client.post(
                f"/api/diaries/{diary['id']}/withdraw",
                json={"reason": "测试撤回", "expected_version": before["version"]},
            )
        else:
            changed = client.delete(
                f"/api/diaries/{diary['id']}", params={"expected_version": before["version"]}
            )
        assert changed.status_code == 200, changed.text
    finally:
        model.release.set()
        thread.join(JOIN_SECONDS)

    assert not thread.is_alive()
    response = outcome["response"]
    assert response.status_code == 409, response.text
    expected_code = {
        "edit": "version_conflict",
        "withdraw": "source_withdrawn",
        "delete": "source_deleted",
    }[action]
    assert response.json()["detail"]["code"] == expected_code
    assert len(model.calls) == 1

    # 迟到拒绝不写 records/抽取状态/记账/journal；任务只落稳定失败。
    if action == "edit":
        after = diary_snapshot(db, diary["id"], diary_date)
        assert after["content"] == EDITED_CONTENT
        assert after["records"] == before["records"]
        assert after["runs"] == before["runs"]
        assert after["last_extracted_at"] is None
    elif action == "withdraw":
        after = diary_snapshot(db, diary["id"], diary_date)
        assert after["records"] == before["records"]
        assert after["runs"] == before["runs"]
        assert after["last_extracted_at"] is None
        assert db.is_withdrawn(diary["id"]) is True
    else:
        assert db.get_diary(diary["id"]) is None
        assert db.count_diary_records(diary_date) == before["records"]
    job = only_extract_job(db)
    assert job["status"] == "failed"
    assert job["error_code"] == expected_code

    # 同键重放返回同一稳定拒绝，不重新调用模型、不重新执行。
    replay = post_extract(client, diary["id"], before["version"], f"key-{action}")
    assert replay.status_code == 409, replay.text
    assert replay.json()["detail"]["code"] == expected_code
    assert len(model.calls) == 1


# —— 可重试失败：模型错误、发布写故障、finish 故障 ————————————


def test_model_failure_is_retryable_not_permanent(client: TestClient, monkeypatch):
    diary = create_diary(client, "2026-10-24")
    db = client.app.state.db
    before = diary_snapshot(db, diary["id"], "2026-10-24")
    calls: list[int] = []

    def flaky(content: str, diary_date: str, existing_goals=None):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("mock model down")
        return [make_row(diary_date)], 0

    monkeypatch.setattr("server.plugins.diary.extract_scenarios", flaky)
    first = post_extract(client, diary["id"], diary["version"], "key-model-fail")
    assert first.status_code == 502, first.text
    assert diary_snapshot(db, diary["id"], "2026-10-24") == before
    job = only_extract_job(db)
    assert job["status"] == "failed"
    assert job["error_code"] == "provider_unavailable"

    second = post_extract(client, diary["id"], diary["version"], "key-model-fail")
    assert second.status_code == 200, second.text
    assert second.json()["accepted"] == 1
    assert len(calls) == 2
    assert only_extract_job(db)["status"] == "succeeded"


@pytest.mark.parametrize("method", ["insert_if_absent", "set_diary_extracted", "record_generation"])
def test_publish_fault_rolls_back_and_retry_succeeds(client: TestClient, monkeypatch, stub_model, method: str):
    diary_date = {
        "insert_if_absent": "2026-10-25",
        "set_diary_extracted": "2026-10-26",
        "record_generation": "2026-10-27",
    }[method]
    diary = create_diary(client, diary_date)
    db = client.app.state.db
    before = diary_snapshot(db, diary["id"], diary_date)
    original = getattr(db, method)
    state = {"raised": False}

    def faulty(*args: Any, **kwargs: Any):
        if not state["raised"]:
            state["raised"] = True
            raise RuntimeError(f"{method} injected failure")
        return original(*args, **kwargs)

    setattr(db, method, faulty)
    try:
        failed = post_extract(client, diary["id"], diary["version"], f"key-fault-{method}")
    finally:
        setattr(db, method, original)

    assert failed.status_code == 500, failed.text
    assert diary_snapshot(db, diary["id"], diary_date) == before, "写故障必须整库逻辑回滚"
    job = only_extract_job(db)
    assert job["status"] == "failed"
    assert job["error_code"] == "internal_error"
    assert CONTENT not in (job["result_json"] or "")

    # 去故障后同键重试：仍是可重试失败，而不是永久业务拒绝。
    retried = post_extract(client, diary["id"], diary["version"], f"key-fault-{method}")
    assert retried.status_code == 200, retried.text
    assert retried.json()["accepted"] == 1
    assert len(stub_model) == 2
    assert only_extract_job(db)["status"] == "succeeded"
    assert db.count_diary_records(diary_date) == 1


def test_finish_fault_keeps_identity_and_recovers(client: TestClient, monkeypatch, stub_model):
    diary = create_diary(client, "2026-10-28")
    db = client.app.state.db
    before = diary_snapshot(db, diary["id"], "2026-10-28")
    original = db.finish_job
    state = {"remaining": 2}

    def flaky_finish(*args: Any, **kwargs: Any):
        if state["remaining"] > 0:
            state["remaining"] -= 1
            raise RuntimeError("finish injected failure")
        return original(*args, **kwargs)

    db.finish_job = flaky_finish
    try:
        failed = post_extract(client, diary["id"], diary["version"], "key-finish-fault")
    finally:
        db.finish_job = original

    assert failed.status_code == 500, failed.text
    assert diary_snapshot(db, diary["id"], "2026-10-28") == before
    job = only_extract_job(db)
    # 收尾失败不能丢请求身份：任务仍在 running，租约过期后可被同键请求恢复。
    assert job["status"] == "running"
    assert json.loads(job["result_json"])["request"]["expected_version"] == diary["version"]

    expire_lease(db, job["id"])
    recovered = post_extract(client, diary["id"], diary["version"], "key-finish-fault")
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["accepted"] == 1
    assert only_extract_job(db)["status"] == "succeeded"


# —— purge：清空结果、不复活、不泄漏正文 ——————————————————


def test_purge_after_success_clears_result_and_replay_is_deleted(client: TestClient, stub_model):
    diary = create_diary(client, "2026-10-29")
    db = client.app.state.db
    assert post_extract(client, diary["id"], diary["version"], "key-purge").status_code == 200
    job = only_extract_job(db)
    assert "record_ids" in job["result_json"]
    version = client.get(f"/api/diaries/{diary['id']}").json()["version"]

    assert client.delete(
        f"/api/diaries/{diary['id']}", params={"expected_version": version}
    ).status_code == 200

    purged = only_extract_job(db)
    assert purged["status"] == "failed"
    assert purged["error_code"] == "source_deleted"
    assert "record_ids" not in (purged["result_json"] or "")
    assert CONTENT not in (purged["result_json"] or "")
    assert db.count_diary_records("2026-10-29") == 0

    # GET /api/jobs/{id} 也不能泄漏已清除的记录/正文。
    fetched = client.get(f"/api/jobs/{purged['id']}")
    assert fetched.status_code == 200
    assert "record_ids" not in fetched.text
    assert CONTENT not in fetched.text

    replay = post_extract(client, diary["id"], diary["version"], "key-purge")
    assert replay.status_code == 409, replay.text
    assert replay.json()["detail"]["code"] == "source_deleted"
    assert len(stub_model) == 1, "purge 后同键重放不得重新调用模型"


def test_purge_during_run_does_not_resurrect_result(client: TestClient, monkeypatch):
    diary = create_diary(client, "2026-10-30")
    db = client.app.state.db
    before = diary_snapshot(db, diary["id"], "2026-10-30")
    model = BlockingModel()
    monkeypatch.setattr("server.plugins.diary.extract_scenarios", model)
    outcome: dict[str, Any] = {}

    def reader() -> None:
        outcome["response"] = post_extract(client, diary["id"], diary["version"], "key-purge-run")

    thread = threading.Thread(target=reader, name="t15-keyed-purge-run", daemon=True)
    thread.start()
    try:
        assert model.entered.wait(GATE_SECONDS)
        purged = client.delete(
            f"/api/diaries/{diary['id']}", params={"expected_version": before["version"]}
        )
        assert purged.status_code == 200, purged.text
    finally:
        model.release.set()
        thread.join(JOIN_SECONDS)

    assert not thread.is_alive()
    assert outcome["response"].status_code == 409, outcome["response"].text
    assert len(model.calls) == 1
    job = only_extract_job(db)
    assert job["status"] == "failed"
    assert job["error_code"] == "source_deleted"
    assert "record_ids" not in (job["result_json"] or "")
    assert db.count_diary_records("2026-10-30") == before["records"]
    assert db.get_diary(diary["id"]) is None
    with db._lock:
        runs = db._conn.execute("SELECT COUNT(*) FROM generation_runs").fetchone()[0]
    assert int(runs) == before["runs"], "purge 后的迟到结果不能写入记账"


def test_replay_rebuilds_rows_only_from_target_diary(client: TestClient, stub_model):
    """重放只按 target 日记的记录重建：不得带回其它日记的行，也不重建已删除的行。"""
    first = create_diary(client, "2026-10-31")
    second = create_diary(client, "2026-11-01")
    assert post_extract(client, first["id"], first["version"], "key-first").status_code == 200
    assert post_extract(client, second["id"], second["version"], "key-second").status_code == 200
    db = client.app.state.db
    jobs = extract_jobs(db)
    assert len(jobs) == 2
    target = next(job for job in jobs if job["input_ref"] == first["id"])
    other = next(job for job in jobs if job["input_ref"] == second["id"])
    other_ids = json.loads(other["result_json"])["result"]["record_ids"]
    assert len(other_ids) == 1

    # 合成存储层篡改：把另一日记的记录 ID 混进本任务的结果，重放仍必须按来源拒绝。
    stored = json.loads(target["result_json"])
    stored["result"]["record_ids"].append(other_ids[0])
    # 再删除本日记的唯一记录：重放只能返回仍真实存在的记录。
    target_ids = json.loads(target["result_json"])["result"]["record_ids"]
    with db._lock:
        db._conn.execute("UPDATE jobs SET result_json=? WHERE id=?", (json.dumps(stored), target["id"]))
        db._conn.execute("DELETE FROM records WHERE id=?", (target_ids[0],))
        db._commit()

    replay = post_extract(client, first["id"], first["version"], "key-first")
    assert replay.status_code == 200, replay.text
    body = replay.json()
    assert body["rows"] == []
    assert body["accepted"] == 0
    assert body["extracted_count"] == 0
    assert other_ids[0] not in {row["id"] for row in body["rows"]}
    assert len(stub_model) == 2
