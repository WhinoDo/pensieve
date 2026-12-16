import json

import pytest

from server.db import Database
from server.jobs import JobWorker
from server.judgments.compiler import RECIPE, compile_cases
from server.judgments.processing import register_processing
from server.judgments.repository import JudgmentRepository


def test_native_model_to_unconfirmed_cases_is_grounded_atomic_and_bounded(tmp_path, monkeypatch):
    db = Database(tmp_path / 'native.db')
    raw = '今天很累。\n改方案和散步之间，我选了散步。回来轻松了一点。'
    diary = db.insert_diary('2026-09-28', raw)
    rev = db.create_revision(diary['id'], raw, template_version='test')
    repo = JudgmentRepository(db)
    run = repo.start_run(owner_id='pensieve', revision_id=rev['id'], capture_mode='freeform', recipe_version=RECIPE)
    worker = JobWorker(db)
    register_processing(worker, db)
    monkeypatch.setenv('PENSIEVE_LLM_BASE_URL', 'https://example.invalid/v1')
    monkeypatch.setenv('PENSIEVE_LLM_API_KEY', 'test')
    # Each alternative must be unambiguous inside the chosen episode quote.
    episode = {'quote': '改方案和散步之间', 'options': ['散步', '改方案'], 'observed': '散步', 'observed_quote': '我选了散步。'}
    value = {'episodes': [episode, episode, {'quote': '今天很累。', 'options': [], 'observed': None}]}
    calls = []
    def model(*args, **kwargs):
        assert db._transaction_depth == 0
        calls.append(kwargs['kind'])
        return {'choices': [{'message': {'content': json.dumps(value)}}]}
    monkeypatch.setattr('server.judgments.processing.complete', model)
    assert worker.run_once()
    assert db.full_backup()['model_calls'][0]['input_tokens'] is None
    validate = db.find_job('judgment_stage', f"{run['id']}:validate")
    first = compile_cases(db, validate, value)
    assert first == compile_cases(db, validate, value)
    assert len(first['cases']) == 1 and first['unknowns']
    case = first['cases'][0]
    assert case['label'] is None and not case['usage']['training']
    assert case['context']['available_minutes'] is None and case['context']['goal'] is None
    assert case['observed_option_id'] is not None
    assert not any(o['confirmed'] for o in case['options'])
    assert case['question']['task'] == 'predict_endorsed_action'
    original = db.finish_job
    def crash(job_id, status, **kwargs):
        if job_id == validate['id']:
            raise RuntimeError('interrupt commit')
        return original(job_id, status, **kwargs)
    lease = db.lease_job(validate['id'], 'test', stage_keys=((RECIPE, 'validate'),))
    monkeypatch.setattr(db, 'finish_job', crash)
    with pytest.raises(RuntimeError):
        repo.complete_stage(lease, first)
    assert repo.get_case(case['case_id'], owner_id='pensieve') is None
    monkeypatch.setattr(db, 'finish_job', original)
    repo.complete_stage(lease, first)
    assert repo.get_case(case['case_id'], owner_id='pensieve')['case'] == case
    assert repo.get_run(run['id'], owner_id='pensieve')['status'] == 'preview_ready'
    assert not worker.run_once() and calls == ['extract']
    restored = Database(tmp_path / 'restored.db')
    restored.restore_backup(db.full_backup())
    assert restored.full_backup()['judgment_case_versions'] == db.full_backup()['judgment_case_versions']
    restored.close()
    # Manual retries cannot reset the run-wide model budget.
    newer = db.create_revision(diary['id'], raw + '\n再记录。', template_version='test')
    run2 = repo.start_run(owner_id='pensieve', revision_id=newer['id'], capture_mode='freeform', recipe_version=RECIPE)
    job2 = db.find_job('judgment_stage', f"{run2['id']}:extract")
    def invalid(*args, **kwargs):
        calls.append('invalid')
        return {'choices': [{'message': {'content': 'bad json'}}], 'usage': {'prompt_tokens': 7, 'completion_tokens': 2}}
    monkeypatch.setattr('server.judgments.processing.complete', invalid)
    for _ in range(4):
        with db.transaction():
            db._conn.execute('UPDATE jobs SET attempts=0 WHERE id=?', (job2['id'],))
        assert worker.run_once()
        assert db.get_job(job2['id'])['status'] == 'failed'
        assert db.requeue_job(job2['id'])
    assert calls.count('invalid') == 3
    audit = [row for row in db.full_backup()['model_calls'] if row['run_id'] == run2['id']]
    assert len(audit) == 3 and all(row['input_tokens'] == 7 for row in audit)
    db.close()


def test_capture_api_idempotency_insights_and_source_boundaries(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from server.main import create_app
    app = create_app(db_path=tmp_path / 'api.db', auth_password='pw')
    with TestClient(app) as client:
        app.state.job_worker.stop()
        db = app.state.db
        assert client.post('/api/diaries/missing/capture', json={}).status_code == 401
        client.post('/api/login', json={'password': 'pw'})
        diary = client.post('/api/diaries/ensure', json={'diary_date': '2026-09-28'}).json()
        path = f"/api/diaries/{diary['id']}/capture"
        body = dict(body='改方案和散步之间，我选了散步。', capture_mode='freeform',
                    expected_version=diary['draft']['draft_version'], idempotency_key='first', accepted_spans=[])
        first = client.post(path, json=body)
        assert first.status_code == 200, first.text
        saved = first.json()
        assert saved['processing']['state'] == 'queued'
        assert client.post(path, json=body).json() == saved
        assert len(db.list_revisions(diary['id'])) == 1
        assert client.post(path, json=body | {'body': '别的内容'}).status_code == 409
        before = db.full_backup()
        assert client.post(path, json=body | {'idempotency_key': 'conflict'}).status_code == 409
        after = db.full_backup()
        assert all(after[table] == before[table] for table in db.BACKUP_TABLES)
        query = f"/api/diaries/{diary['id']}/insights?revision_id={saved['revision_id']}"
        assert client.get(query).json()['case_refs'] == []
        monkeypatch.setenv('PENSIEVE_LLM_BASE_URL', 'https://example.invalid/v1')
        monkeypatch.setenv('PENSIEVE_LLM_API_KEY', 'test')
        monkeypatch.setattr('server.judgments.processing.complete', lambda *a, **kw: {
            'choices': [{'message': {'content': json.dumps({'episodes': [dict(
                quote='改方案和散步之间', options=['改方案', '散步'], observed='散步', observed_quote='我选了散步。')]})}}]})
        assert app.state.job_worker.run_once()
        assert app.state.job_worker.run_once()
        insights = client.get(query).json()
        assert insights['processing']['state'] == 'preview_ready'
        assert insights['question'] is None and len(insights['case_refs']) == 1
        case_path = '/api/judgment-cases/' + insights['case_refs'][0]['case_id']
        assert client.get(case_path).json()['label'] is None
        other = db.insert_diary('2026-09-29', '他人记录')
        with db.transaction():
            db._conn.execute("UPDATE diaries SET owner_id='other' WHERE id=?", (other['id'],))
        assert client.get(f"/api/diaries/{other['id']}/insights?revision_id={saved['revision_id']}").status_code == 404
        assert client.post(f"/api/diaries/{other['id']}/capture", json=body).status_code == 404
        changed = body | dict(body='只想休息。', expected_version=saved['draft_version'], idempotency_key='second')
        assert client.post(path, json=changed).status_code == 200
        assert client.get(query).json()['processing']['state'] == 'stale'
        assert client.get(case_path).status_code == 409
        db.purge_source(diary['id'], content_only=True)
        assert client.get(query).status_code == 410
        assert not any(j['kind'] == 'capture_receipt' for j in db.list_jobs())


def test_maintenance_blocks_writes_and_worker(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from server.main import create_app
    monkeypatch.setenv('PENSIEVE_MAINTENANCE', '1')
    app = create_app(db_path=tmp_path / 'maintenance.db', auth_password='pw')
    with TestClient(app) as client:
        assert client.get('/api/health').status_code == 200
        assert client.post('/api/login', json={'password': 'pw'}).status_code == 503
        assert app.state.job_worker._thread is None
