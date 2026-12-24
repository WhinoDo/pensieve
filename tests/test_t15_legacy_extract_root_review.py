"""Root 独立接缝：真实 worker 领取、旧租约迟到、通用重试与结果归属。

HTTP/SQLite/任务调度均真实；唯一外部模型边界由现有 FakeResponse 替换。
"""

import json
import threading

import httpx
import pytest
from fastapi.testclient import TestClient

from server import agent_runtime
from server.db import Database
from server.main import create_app
from tests.test_diary import FakeResponse, GOOD_ROW, create_diary
from tests.test_mobile_sync_operations import _db_image


@pytest.fixture
def keyed_api(tmp_path, monkeypatch):
    monkeypatch.delenv("PENSIEVE_MAINTENANCE", raising=False)
    monkeypatch.setenv("PENSIEVE_LLM_BASE_URL", "https://mock.local/v1")
    monkeypatch.setenv("PENSIEVE_LLM_API_KEY", "synthetic-key")
    calls = []

    def model(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps([GOOD_ROW])}}]},
            request=request,
        )

    monkeypatch.setattr(agent_runtime, "DEFAULT_HTTP_TRANSPORT", httpx.MockTransport(model))
    app = create_app(db_path=tmp_path / "legacy-root.db", auth_password="test-password")
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            app.state.job_worker.stop()
            assert client.post("/api/login", json={"password": "test-password"}).status_code == 200
            yield app, client, app.state.db, calls, model
    finally:
        app.state.job_worker.stop()
        app.state.db.close()


def _request(client, diary, key="root-key"):
    return client.post(f"/api/diaries/{diary['id']}/extract", json={
        "expected_version": diary["version"], "idempotency_key": key,
    })


def _only_job(db):
    [job] = db.list_jobs(kind="diary_extract")
    return job


def _due(db, job_id):
    # 合成时钟控制：不睡租约 TTL，不篡改租约代次或业务结果。
    with db.transaction():
        db._conn.execute("UPDATE jobs SET lease_expires_at='2000-01-01T00:00:00+00:00',"
                         " next_attempt_at=NULL WHERE id=?", (job_id,))


def _business(db):
    image = _db_image(db)
    image.pop("jobs")  # claim/租约/重试元数据允许变化，所有业务表仍须原子回滚。
    return image


def test_real_worker_reclaims_expired_lease_and_old_request_cannot_overwrite(keyed_api, monkeypatch):
    app, client, db, calls, model = keyed_api
    diary = create_diary(client)
    started, release = threading.Event(), threading.Event()
    result = {}
    gate_lock = threading.Lock()
    entered = 0

    def gated(request: httpx.Request) -> httpx.Response:
        nonlocal entered
        with gate_lock:
            entered += 1
            first = entered == 1
        if first:
            started.set()
            assert release.wait(15), "测试必须释放旧租约的模型调用"
        return model(request)

    monkeypatch.setattr(agent_runtime, "DEFAULT_HTTP_TRANSPORT", httpx.MockTransport(gated))
    thread = threading.Thread(target=lambda: result.setdefault("response", _request(client, diary)))
    other = Database(db.path)
    try:
        thread.start()
        assert started.wait(15)
        job = _only_job(other)
        active = _request(client, diary)
        assert active.status_code == 202, active.text
        assert active.json()["job_id"] == job["id"] and entered == 1
        _due(other, job["id"])
        assert app.state.job_worker.run_once(), "必须走实际已注册 worker，而非直接调 handler"
        finished = other.get_job(job["id"])
        assert finished["status"] == "succeeded" and finished["lease_generation"] > job["lease_generation"]
        assert db.count_diary_records(diary["diary_date"]) == 1
        committed = _db_image(db)
        release.set(); thread.join(15)
        assert not thread.is_alive()
        assert result["response"].status_code in (200, 202, 409), result["response"].text
        assert _db_image(db) == committed, "旧租约迟到不得覆盖新租约结果或新增业务写入"
        assert len(calls) == 2, "租约到期可能重复模型，但只能提交一次业务"
        replay = _request(client, diary)
        assert replay.status_code == 200 and replay.json()["accepted"] == 1
        assert len(calls) == 2
    finally:
        release.set(); thread.join(15)
        other.close()


@pytest.mark.parametrize("content_only", [False, True])
def test_purge_cannot_be_undone_through_generic_job_retry(keyed_api, content_only):
    _app, client, db, calls, _model = keyed_api
    diary = create_diary(client)
    success = _request(client, diary)
    assert success.status_code == 200 and success.json()["rows"]
    marker = success.json()["rows"][0]["state"]["current_goal"]
    job = _only_job(db)
    db.purge_source(diary["id"], content_only=content_only)
    before = _db_image(db)
    denied = client.post(f"/api/jobs/{job['id']}/retry")
    assert denied.status_code == 409, denied.text
    assert _db_image(db) == before
    fetched = client.get(f"/api/jobs/{job['id']}")
    assert fetched.status_code == 200 and fetched.json()["error_code"] == "source_deleted"
    replay = _request(client, diary)
    assert replay.status_code in (404, 409), replay.text
    assert "source_deleted" in replay.text
    assert marker not in fetched.text + replay.text
    assert len(calls) == 1 and _db_image(db) == before


def test_worker_internal_finish_failure_remains_retryable_and_atomic(keyed_api, monkeypatch):
    app, client, db, calls, model = keyed_api
    diary = create_diary(client)

    def unavailable(_request: httpx.Request) -> httpx.Response:
        raise TimeoutError("synthetic model timeout")

    with monkeypatch.context() as patch:
        patch.setattr(agent_runtime, "DEFAULT_HTTP_TRANSPORT", httpx.MockTransport(unavailable))
        failed = _request(client, diary)
        assert failed.status_code == 502, failed.text
    job = _only_job(db)
    assert job["status"] == "failed" and json.loads(job["result_json"])["retryable"] is True
    assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    original = db.finish_job
    before = _business(db)
    reached = []

    def fail_finish(job_id, status, **kwargs):
        if job_id == job["id"] and status == "succeeded":
            reached.append(1)
            original(job_id, status, **kwargs)
            raise RuntimeError("private-finish-fault")
        return original(job_id, status, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(db, "finish_job", fail_finish)
        assert app.state.job_worker.run_once()
    assert reached, "必须在真实finish写入后注入故障"
    assert _business(db) == before
    failed_job = db.get_job(job["id"])
    assert failed_job["status"] == "failed" and json.loads(failed_job["result_json"])["retryable"] is True
    assert "private-finish-fault" not in client.get(f"/api/jobs/{job['id']}").text
    assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    assert app.state.job_worker.run_once()
    assert db.get_job(job["id"])["status"] == "succeeded"
    assert db.count_diary_records(diary["diary_date"]) == 1
    assert len(calls) == 2
    replay = _request(client, diary)
    assert replay.status_code == 200 and len(calls) == 2


def test_replay_never_reads_records_from_another_diary(keyed_api):
    _app, client, db, calls, _model = keyed_api
    diary = create_diary(client)
    own = _request(client, diary)
    assert own.status_code == 200
    job = _only_job(db)
    other = create_diary(client, "2026-09-27")
    foreign = _request(client, other, "foreign-key")
    assert foreign.status_code == 200
    foreign_id = foreign.json()["rows"][0]["id"]
    stored = json.loads(job["result_json"])
    assert stored["result"]["record_ids"]
    stored["result"]["record_ids"] = [foreign_id]
    with db.transaction():
        db._conn.execute("UPDATE jobs SET result_json=? WHERE id=?", (json.dumps(stored), job["id"]))
    before = _db_image(db)
    replay = _request(client, diary)
    assert foreign_id not in replay.text, "存储结果也必须重新核目标记录的真实日记归属"
    assert len(calls) == 2 and _db_image(db) == before


@pytest.mark.parametrize("mutation", ["edit", "withdraw"])
def test_first_retry_after_source_change_is_stable_conflict(keyed_api, monkeypatch, mutation):
    _app, client, db, calls, _model = keyed_api
    diary = create_diary(client)
    with monkeypatch.context() as patch:
        patch.setattr(
            agent_runtime,
            "DEFAULT_HTTP_TRANSPORT",
            httpx.MockTransport(lambda _req: (_ for _ in ()).throw(TimeoutError("transient"))),
        )
        assert _request(client, diary).status_code == 502
    if mutation == "edit":
        edited = client.put(f"/api/diaries/{diary['id']}", json={
            "content": "synthetic changed body", "expected_version": diary["version"],
        })
        assert edited.status_code == 200, edited.text
        code = "version_conflict"
    else:
        withdrawn = client.post(f"/api/diaries/{diary['id']}/withdraw", json={"reason": "synthetic", "expected_version": diary["version"]})
        assert withdrawn.status_code == 200, withdrawn.text
        code = "source_withdrawn"
    before = _business(db)
    first = _request(client, diary)
    assert first.status_code == 409 and first.json()["detail"]["code"] == code, first.text
    assert _business(db) == before and len(calls) == 0
    replay = _request(client, diary)
    assert replay.status_code == 409 and replay.json()["detail"]["code"] == code
    image = _db_image(db)
    assert client.post(f"/api/jobs/{_only_job(db)['id']}/retry").status_code == 409
    assert _db_image(db) == image


@pytest.mark.parametrize("failure", ["runtime", "unknown_schema"])
def test_private_faults_are_retryable_and_never_expose_body(keyed_api, monkeypatch, caplog, failure):
    from server.schema import SchemaError
    _app, client, db, calls, _model = keyed_api
    diary = create_diary(client)
    marker = "private-diary-marker-do-not-persist"
    before = _business(db)
    def fail(*args, **kwargs):
        raise (RuntimeError if failure == "runtime" else SchemaError)(marker)
    with monkeypatch.context() as patch:
        if failure == "runtime":
            patch.setattr("server.plugins.diary.extract_scenarios", fail)
        else:
            patch.setattr(db, "insert_if_absent", fail)
        result = _request(client, diary)
    assert result.status_code == (502 if failure == "runtime" else 500), result.text
    job = _only_job(db)
    assert job["status"] == "failed" and json.loads(job["result_json"])["retryable"] is True
    assert marker not in result.text + client.get(f"/api/jobs/{job['id']}").text + caplog.text
    assert _business(db) == before
    assert _request(client, diary).status_code == 200


@pytest.mark.parametrize("damage", ["missing", "hash", "hex"])
def test_corrupted_request_identity_never_replays_or_reconstructs(keyed_api, damage):
    _app, client, db, calls, _model = keyed_api
    diary = create_diary(client)
    assert _request(client, diary).status_code == 200
    job = _only_job(db)
    payload = json.loads(job["result_json"])
    if damage == "missing":
        payload.pop("request")
    elif damage == "hash":
        payload["request"]["request_hash"] = "f" * 64
    else:
        payload["request"]["content_sha256"] = "z" * 64
    with db.transaction():
        db._conn.execute("UPDATE jobs SET result_json=? WHERE id=?", (json.dumps(payload), job["id"]))
    before = _db_image(db)
    replay = _request(client, diary)
    assert replay.status_code == 500, replay.text
    assert _db_image(db) == before and len(calls) == 1


def test_two_application_connections_share_one_live_lease(keyed_api, monkeypatch):
    app, client, db, calls, model = keyed_api
    diary = create_diary(client)
    second_app = create_app(db_path=db.path, auth_password="test-password")
    entered, release = threading.Event(), threading.Event()
    result = {}
    def blocked(request: httpx.Request) -> httpx.Response:
        entered.set(); assert release.wait(15)
        return model(request)
    monkeypatch.setattr(agent_runtime, "DEFAULT_HTTP_TRANSPORT", httpx.MockTransport(blocked))
    thread = threading.Thread(target=lambda: result.setdefault("response", _request(client, diary)))
    try:
        with TestClient(second_app) as second:
            second_app.state.job_worker.stop()
            assert second.post("/api/login", json={"password": "test-password"}).status_code == 200
            thread.start(); assert entered.wait(15)
            pending = _request(second, diary)
            assert pending.status_code == 202, pending.text
            assert len(second_app.state.db.list_jobs(kind="diary_extract")) == 1
            release.set(); thread.join(15)
            assert not thread.is_alive()
            assert result["response"].status_code == 200
            assert _request(second, diary).status_code == 200
            assert len(calls) == 1 and db.count_diary_records(diary["diary_date"]) == 1
    finally:
        release.set()
        if thread.ident is not None: thread.join(15)
        second_app.state.job_worker.stop(); second_app.state.db.close()


def test_worker_attempt_limit_preserves_identity_for_explicit_retry(keyed_api, monkeypatch):
    app, client, db, calls, _model = keyed_api
    diary = create_diary(client)
    with monkeypatch.context() as patch:
        patch.setattr(
            agent_runtime,
            "DEFAULT_HTTP_TRANSPORT",
            httpx.MockTransport(lambda _req: (_ for _ in ()).throw(TimeoutError("temporary"))),
        )
        assert _request(client, diary).status_code == 502
    job = _only_job(db)
    identity = json.loads(job["result_json"])["request"]
    assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    with db.transaction():
        db._conn.execute("UPDATE jobs SET attempts=max_attempts WHERE id=?", (job["id"],))
    before = _business(db)
    assert app.state.job_worker.run_once()
    exhausted = db.get_job(job["id"])
    assert exhausted["status"] == "failed"
    assert json.loads(exhausted["result_json"])["request"] == identity
    assert _business(db) == before and calls == []
    assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    assert app.state.job_worker.run_once()
    assert db.get_job(job["id"])["status"] == "succeeded" and len(calls) == 1


def test_worker_finish_failure_leaves_recoverable_lease(keyed_api, monkeypatch):
    app, client, db, calls, _model = keyed_api
    diary = create_diary(client)
    with monkeypatch.context() as patch:
        patch.setattr(
            agent_runtime,
            "DEFAULT_HTTP_TRANSPORT",
            httpx.MockTransport(lambda _req: (_ for _ in ()).throw(TimeoutError("temporary"))),
        )
        assert _request(client, diary).status_code == 502
    job = _only_job(db)
    identity = json.loads(job["result_json"])["request"]
    assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    original = db.finish_job
    remaining = 2
    def fault(*args, **kwargs):
        nonlocal remaining
        if remaining:
            remaining -= 1
            raise RuntimeError("private finish failure")
        return original(*args, **kwargs)
    before = _business(db)
    with monkeypatch.context() as patch:
        patch.setattr(db, "finish_job", fault)
        assert app.state.job_worker.run_once()
    current = db.get_job(job["id"])
    assert current["status"] == "running"
    assert json.loads(current["result_json"])["request"] == identity
    assert _business(db) == before
    _due(db, job["id"])
    assert app.state.job_worker.run_once()
    assert db.get_job(job["id"])["status"] == "succeeded" and len(calls) == 2


def test_keyed_extract_openapi_keeps_success_shape_and_documents_pending(keyed_api):
    app, _client, _db, _calls, _model = keyed_api
    doc = app.openapi()
    responses = doc["paths"]["/api/diaries/{diary_id}/extract"]["post"]["responses"]
    assert responses["200"]["content"]["application/json"]["schema"]["type"] == "object"
    ref = responses["202"]["content"]["application/json"]["schema"]["$ref"]
    schema = doc["components"]["schemas"][ref.rsplit("/", 1)[-1]]
    assert set(schema["required"]) == {"job_id", "status"}
    assert schema["properties"]["status"]["const"] == "running"
