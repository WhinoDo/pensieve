"""JobWorker：租约、幂等、重试策略。"""

from __future__ import annotations

from server.db import Database
from server.jobs import JobWorker


def _db(tmp_path) -> Database:
    return Database(tmp_path / "jobs.db")


def test_worker_processes_queued_job(tmp_path):
    db = _db(tmp_path)
    job = db.create_job("demo", "key-1", input_ref="x")
    handled = []

    def handler(j):
        handled.append(j["id"])
        return {"result_ref": "ok"}

    worker = JobWorker(db, {"demo": handler})
    assert worker.run_once() is True
    assert handled == [job["id"]]
    assert db.get_job(job["id"])["status"] == "succeeded"


def test_job_idempotent_create(tmp_path):
    db = _db(tmp_path)
    a = db.create_job("extract", "rev1:recipe", input_ref="rev1")
    b = db.create_job("extract", "rev1:recipe", input_ref="rev1")
    assert a["id"] == b["id"]


def test_worker_retries_then_fails(tmp_path):
    db = _db(tmp_path)
    job = db.create_job("flaky", "k", max_attempts=2)

    def handler(_j):
        raise TimeoutError("network down")

    worker = JobWorker(db, {"flaky": handler})
    worker.run_once()
    assert db.get_job(job["id"])["status"] == "queued"  # retryable → requeue
    assert worker.run_once() is False  # backoff is persisted and honored
    with db.transaction():
        db._conn.execute("UPDATE jobs SET next_attempt_at=NULL WHERE id=?", (job['id'],))
    worker.run_once()
    final = db.get_job(job["id"])
    assert final["status"] == "failed"
    assert final["error_code"] == "max_attempts"


def test_worker_marks_unknown_kind_failed(tmp_path):
    db = _db(tmp_path)
    job = db.create_job("unknown", "k")
    worker = JobWorker(db, {})
    worker.run_once()
    assert db.get_job(job["id"])["status"] == "failed"
    assert db.get_job(job["id"])["error_code"] == "no_handler"


def test_lease_prevents_double_take(tmp_path):
    db = _db(tmp_path)
    job = db.create_job("demo", "k")
    first = db.lease_job(job["id"], "w1", ttl_seconds=60)
    assert first is not None
    second = db.lease_job(job["id"], "w2", ttl_seconds=60)
    assert second is None  # 租约未过期


def test_extract_handler_without_llm(tmp_path):
    db = _db(tmp_path)
    diary = db.insert_diary("2026-09-28", "【开头】\n日期：2026-09-28\n\n【状态】\n精力：好\n\n【内容】\n测试内容。\n")
    revision = db.create_revision(
        diary["id"],
        "【开头】\n日期：2026-09-28\n\n【状态】\n精力：好\n\n【内容】\n测试内容。\n",
        template_version="diary-template/1",
        template_date="2026-09-28",
    )
    job = db.create_job("extract", f"{revision['id']}:extract-v1", input_ref=revision["id"])
    from server.extract_personal import extract_personal_handler

    handler = extract_personal_handler(db)
    import pytest
    with pytest.raises(ValueError, match="未配置"):
        handler(db.lease_job(job["id"], "test"))
    assert db.list_candidates(revision_id=revision["id"]) == []


def test_native_stages_atomic_handoff_restore_and_review_wait(tmp_path, monkeypatch):
    import json
    import pytest
    from server.judgments.repository import JudgmentRepository

    db = _db(tmp_path)
    diary = db.insert_diary('2026-09-28', '今天散步。')
    revision = db.create_revision(diary['id'], '今天散步。', template_version='test')
    repo = JudgmentRepository(db)
    args = dict(owner_id='pensieve', revision_id=revision['id'], capture_mode='freeform', recipe_version='fixture/1')
    run = repo.start_run(**args)
    assert repo.start_run(**args) == run
    job = db.find_job('judgment_stage', f"{run['id']}:extract")
    assert JobWorker(db).run_once() is False
    calls = []

    def extract(job, prior):
        assert db._transaction_depth == 0 and prior is None
        calls.append(job['id'])
        return {'count': 1}

    def checked(result):
        if set(result) != {'count'} or type(result['count']) is not int:
            raise ValueError('invalid result')
        return result

    worker = JobWorker(db)
    worker.register_stage('extract', extract, checked, recipe_version='fixture/2')
    assert worker.run_once() is False  # wrong recipe cannot claim this run
    worker.register_stage('extract', extract, checked, recipe_version='fixture/1')
    lease = db.lease_job(job['id'], 'crashed', ttl_seconds=0, stage_keys=(('fixture/1', 'extract'),))
    assert lease
    lease = db.lease_job(job['id'], 'recovered', stage_keys=(('fixture/1', 'extract'),))
    assert lease['lease_generation'] == 2
    original = repo._queue_stage

    def crash(*args):
        original(*args)
        raise RuntimeError('failure after successor insert')

    monkeypatch.setattr(repo, '_queue_stage', crash)
    with pytest.raises(RuntimeError):
        repo.complete_stage(lease, {'count': 1})
    assert db.get_job(job['id'])['result_json'] is None
    assert db.get_job(job['id'])['status'] == 'running'
    assert db.find_job('judgment_stage', f"{run['id']}:validate") is None
    monkeypatch.setattr(repo, '_queue_stage', original)
    assert repo.complete_stage(lease, {'count': 1})['status'] == 'succeeded'
    assert repo.complete_stage(lease, {'count': 99}) is None
    assert db.requeue_job(job['id']) is None
    backup = db.full_backup()
    db.close()

    restored = Database(tmp_path / 'restore.db')
    try:
        restored.restore_backup(backup)
        worker = JobWorker(restored)
        worker.register_stage('extract', extract, checked, recipe_version='fixture/1')
        def validate(job, prior):
            assert restored._transaction_depth == 0 and prior == {'count': 1}
            return prior
        worker.register_stage('validate', validate, checked, recipe_version='fixture/1')
        assert worker.run_once()
        assert calls == []  # restored run consumes committed result, no second extraction
        assert JudgmentRepository(restored).get_run(run['id'], owner_id='pensieve')['status'] == 'preview_ready'
        assert worker.run_once() is False
        jobs = restored.list_jobs()
        assert len(jobs) == 2 and all(j['status'] == 'succeeded' and j['lease_owner'] is None for j in jobs)
        assert all(json.loads(j['result_json']) == {'count': 1} for j in jobs)
    finally:
        restored.close()


def test_native_stage_retry_invalid_result_and_stale_return(tmp_path):
    from server.judgments.repository import JudgmentRepository
    db = _db(tmp_path)
    diary = db.insert_diary('2026-09-28', '散步。')
    revision = db.create_revision(diary['id'], '散步。', template_version='test')
    repo = JudgmentRepository(db)
    run = repo.start_run(owner_id='pensieve', revision_id=revision['id'], capture_mode='freeform', recipe_version='fixture/1')
    worker = JobWorker(db)
    def timeout(job, prior):
        raise TimeoutError('429')
    def checked(value):
        if value != {'valid': True}:
            raise ValueError('invalid output')
        return value
    worker.register_stage('extract', timeout, checked, recipe_version='fixture/1')
    assert worker.run_once()
    assert repo.get_run(run['id'], owner_id='pensieve')['status'] == 'retryable_failed'
    assert worker.run_once() is False
    job = db.find_job('judgment_stage', f"{run['id']}:extract")
    with db.transaction():
        db._conn.execute('UPDATE jobs SET next_attempt_at=NULL WHERE id=?', (job['id'],))
    worker.register_stage('extract', lambda job, prior: {'invalid': True}, checked, recipe_version='fixture/1')
    assert worker.run_once()
    assert repo.get_run(run['id'], owner_id='pensieve')['status'] == 'terminal_failed'
    assert db.get_job(job['id'])['result_json'] is None
    assert db.find_job('judgment_stage', f"{run['id']}:validate") is None
    assert db.requeue_job(job['id'])
    def late(job, prior):
        db.create_revision(diary['id'], '改成跑步。', template_version='test')
        return {'valid': True}
    worker.register_stage('extract', late, checked, recipe_version='fixture/1')
    assert worker.run_once()
    assert repo.get_run(run['id'], owner_id='pensieve')['status'] == 'stale'
    assert db.get_job(job['id'])['result_json'] is None
    assert db.requeue_job(job['id']) is None
    db.close()
