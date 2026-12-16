"""Real mobile operations and worker stages with only the external model call replaced.

Transparent observation gates pause the real leased stages without changing their results.
This proves server processing/read integration, not Android UI or OS process recovery.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event

from fastapi.testclient import TestClient

from server.main import create_app
from tests.test_mobile_sync_capture_processing import (
    _capture_op,
    _processing,
    _processing_body,
    _save_draft_op,
)
from tests.test_mobile_sync_operations import PASSWORD, _metadata, _post, _result


def test_real_capture_worker_states_and_processing_read_keep_one_frozen_receipt(tmp_path, monkeypatch):
    entered = Event()
    release = Event()
    validating = Event()
    finish_validation = Event()
    calls = []
    body = "改方案和散步之间，我选了散步。"
    decomposition = {"episodes": [{
        "quote": "改方案和散步之间", "options": ["改方案", "散步"],
        "observed": "散步", "observed_quote": "我选了散步。",
    }]}
    monkeypatch.setattr("server.judgments.processing._llm_config", lambda: (
        "https://example.invalid/v1", "synthetic-key", "synthetic-model",
    ))

    def model(request, *_args, **kwargs):
        assert request["messages"][-1]["content"] == body
        assert kwargs["kind"] == "extract"
        assert app.state.db._transaction_depth == 0
        calls.append(kwargs["kind"])
        entered.set()
        assert release.wait(10), "test must release the real extract stage"
        return {"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps(decomposition),
        }}], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}

    monkeypatch.setattr("server.judgments.processing.complete", model)
    app = create_app(db_path=tmp_path / "real-processing.db", auth_password=PASSWORD)
    try:
        with TestClient(app) as client:
            # Stop background scheduling only; run the unchanged production worker deterministically.
            worker = app.state.job_worker
            worker.stop()
            original_emit = worker._emit

            def observe_stage(job, status, **extra):
                original_emit(job, status, **extra)
                if job["step"] == "validate" and status == "running":
                    validating.set()
                    assert finish_validation.wait(10), "test must release the real validate stage"

            monkeypatch.setattr(worker, "_emit", observe_stage)
            db = app.state.db
            assert client.post("/api/login", json={"password": PASSWORD}).status_code == 200
            ensured = client.post("/api/diaries/ensure", json={"diary_date": "2026-10-23"})
            assert ensured.status_code == 201, ensured.text
            assert ensured.json()["created"] is True
            diary_id = ensured.json()["id"]
            epoch = _metadata(db)["epoch"]
            [saved] = _result(_post(client, epoch, _save_draft_op(
                "op-real-worker-save-0001", diary_id=diary_id,
                expected_version=db.get_draft(diary_id)["draft_version"], body=body,
            )))
            assert saved["state"] == "applied"
            operation = _capture_op("op-real-worker-capture-0001", diary_id=diary_id,
                expected_version=db.get_draft(diary_id)["draft_version"], body=body)
            [accepted] = _result(_post(client, epoch, operation))
            assert accepted["state"] == "applied"
            proof = accepted["receipt"]

            def read():
                value = _processing_body(_processing(client, operation["op_id"],
                    epoch=epoch, request_hash=proof["request_hash"]))
                if value["processing"] is not None:
                    assert value["processing"]["run_id"] == proof["run_id"]
                    assert value["processing"]["revision_id"] == proof["revision_id"]
                return value

            assert read()["processing"]["state"] == "queued"
            assert calls == []
            with ThreadPoolExecutor(max_workers=1) as executor:
                extraction = executor.submit(worker.run_once)
                try:
                    assert entered.wait(10), "real worker must reach the model boundary"
                    assert read()["processing"]["state"] == "extracting"
                finally:
                    release.set()
                assert extraction.result(timeout=10)
                assert read()["processing"]["state"] == "queued"
                validation = executor.submit(worker.run_once)
                try:
                    assert validating.wait(10), "real worker must lease the validate stage"
                    assert read()["processing"]["state"] == "validating"
                finally:
                    finish_validation.set()
                assert validation.result(timeout=10)
            completed = read()
            assert completed["status"] == "available"
            assert completed["processing"]["state"] == "preview_ready"
            assert completed["processing"]["error"] is None
            assert calls == ["extract"]
            assert not worker.run_once()

            # Model progress and repeated reads never change the durable operation receipt.
            for _ in range(2):
                assert read() == completed
                assert _result(_post(client, epoch, operation)) == [accepted]
            assert not worker.run_once()
            assert len(db.list_revisions(diary_id)) == 1
            backup = db.full_backup()
            assert [run["id"] for run in backup["processing_runs"]] == [proof["run_id"]]
            audit = [row for row in backup["model_calls"] if row["run_id"] == proof["run_id"]]
            assert len(audit) == 1 and audit[0]["status"] == "succeeded"
            insights = client.get(f"/api/diaries/{diary_id}/insights", params={"revision_id": proof["revision_id"]})
            assert insights.status_code == 200
            assert len(insights.json()["case_refs"]) == 1
            assert calls == ["extract"]

            newer = _capture_op("op-real-worker-capture-0002", diary_id=diary_id,
                expected_version=db.get_draft(diary_id)["draft_version"], body="后来决定先休息。")
            [next_result] = _result(_post(client, epoch, newer))
            assert next_result["state"] == "applied"
            invalidated = read()
            assert invalidated["status"] == "source_invalidated"
            assert invalidated["processing"] is None
            assert calls == ["extract"]
    finally:
        release.set()
        finish_validation.set()
        app.state.db.close()
