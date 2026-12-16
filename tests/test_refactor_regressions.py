"""Regression journeys use the real persistence and HTTP routes, not pre-approved rows."""
import hashlib
import json
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from server.db import Database
from server.extract_personal import extract_personal_handler
from server.jobs import JobWorker
from server.main import create_app
from server.personal import validate_dataset_item

TEXT = '【开头】\n日期：2026-09-28\n一句话：工作环境。\n【状态】\n精力：好\n心情：平静\n【内容】\n我平时喜欢安静的工作环境。'
RAW = {'kind': 'preference', 'payload': {'topic': '工作环境', 'preferred': '安静'}, 'statement_type': 'explicit_statement', 'evidence': [{'block': '内容', 'quote': '我平时喜欢安静的工作环境。'}], 'occurred_at': '2026-09-28', 'time_precision': 'day'}


@pytest.fixture
def client(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path/'journey.db', auth_password='pw')
    with TestClient(app) as c:
        app.state.job_worker.stop()
        c.post('/api/login', json={'password': 'pw'})
        monkeypatch.setenv('PENSIEVE_LLM_BASE_URL', 'https://example.invalid/v1')
        monkeypatch.setenv('PENSIEVE_LLM_API_KEY', 'test')
        monkeypatch.setattr('server.extract_personal.complete', lambda *args, **kwargs: {'choices': [{'message': {'content': json.dumps([RAW])}}]})
        yield c


def submit(client, text=TEXT):
    d = client.post('/api/diaries/ensure', json={'diary_date': '2026-09-28'}).json()
    r = client.post(f"/api/diaries/{d['id']}/submit", json={'body': text, 'expected_version': d['draft']['draft_version']})
    assert r.status_code == 200, r.text
    return d, r.json()


def create_export(client, body=None):
    version = client.get('/api/items').json()['dataset_version']
    return client.post('/api/datasets/exports', json={**(body or {}), 'expected_version': version})


def extract(client):
    d, r = submit(client)
    assert client.app.state.job_worker.run_once()
    assert client.get(f"/api/jobs/{r['job_id']}").json()['status'] == 'succeeded'
    return d, r


def confirm(client):
    d, r = extract(client)
    question = client.get('/api/questions/next').json()['question']
    assert question['options'] == ['全部准确', '部分不准确', '都不准确']
    response = client.post(f"/api/questions/{question['id']}/answers",
                           json={'response': '全部准确',
                                 'expected_entity_version': question['entity_version']})
    assert response.status_code == 200, response.text
    return d, r, question


def test_today_static_route_and_local_date(client):
    assert client.get('/api/diaries/today').status_code == 200
    d, _ = submit(client)
    assert client.get('/api/diaries/today?diary_date=2026-09-28').json()['diary']['id'] == d['id']


def test_idle_save_and_submit_keep_draft_version(client):
    d = client.post('/api/diaries/ensure', json={}).json()
    draft = d['draft']
    same = client.put(f"/api/diaries/{d['id']}/draft", json={'body': draft['body'], 'expected_version': draft['draft_version']}).json()
    assert same['draft_version'] == draft['draft_version']
    r = client.post(f"/api/diaries/{d['id']}/submit", json={'body': TEXT, 'expected_version': same['draft_version']}).json()
    assert r['draft']['body'] == TEXT
    saved = client.put(f"/api/diaries/{d['id']}/draft", json={'body': TEXT+'\n补充', 'expected_version': r['draft']['draft_version']})
    assert saved.status_code == 200


def test_answer_promotes_with_complete_lineage_and_memory(client):
    d, r, q = confirm(client)
    item = client.get('/api/items').json()['items'][0]
    assert item['source']['diary_id'] == d['id']
    assert item['source']['revision_id'] == r['revision_id']
    assert item['source']['answer_id']
    assert item['evidence'][0]['quote'] == RAW['evidence'][0]['quote']
    assert item['occurred_at'] == RAW['occurred_at']
    assert item['export_eligible'] and item['memory_eligible']
    assert item['model_id'] and item['prompt_version']
    assert client.post('/api/questions/generate').json()['created'] == 0
    assert client.get('/api/questions/next').json()['question'] is None
    # Replayed answer is idempotent: 作答本身推进了题目的同步版本，重放必须带上
    # 刷新后的版本，陈旧重放（旧版本）会被 409 挡住，不会覆盖刚确认的结果。
    assert client.post(f"/api/questions/{q['id']}/answers",
                       json={'response': '全部准确',
                             'expected_entity_version': q['entity_version']}).status_code == 409
    current = client.app.state.db.get_question(q['id'])
    assert client.post(f"/api/questions/{q['id']}/answers",
                       json={'response': '全部准确',
                             'expected_entity_version': current['entity_version']}).status_code == 200
    assert len(client.app.state.db.list_dataset_items()) == 1
    assert client.app.state.job_worker.run_once()
    assert client.app.state.memory_adapter.recall('我希望有安静的环境')
    export = create_export(client).json()
    row = json.loads(client.get(f"/api/datasets/exports/{export['id']}?file=train.jsonl").text)
    validate_dataset_item(row)
    assert row['evidence'] == item['evidence']


def test_answer_failure_rolls_back_answer_and_status(client, monkeypatch):
    extract(client)
    q = client.get('/api/questions/next').json()['question']
    monkeypatch.setattr(client.app.state.db, 'upsert_dataset_item', Mock(side_effect=RuntimeError('disk error')))
    with pytest.raises(RuntimeError, match='disk error'):
        client.post(f"/api/questions/{q['id']}/answers",
                    json={'response': '全部准确', 'expected_entity_version': q['entity_version']})
    assert client.app.state.db.get_question(q['id'])['status'] == 'open'
    assert client.app.state.db._conn.execute('SELECT count(*) FROM answers_v2').fetchone()[0] == 0


def test_partial_answer_does_not_loop_and_manual_correction(client):
    extract(client)
    q = client.get('/api/questions/next').json()['question']
    client.post(f"/api/questions/{q['id']}/answers",
                json={'response': '部分不准确', 'expected_entity_version': q['entity_version']})
    assert client.post('/api/questions/generate').json()['created'] == 0
    cand = client.get('/api/candidates/pending').json()['candidates'][0]
    corrected = client.post(f"/api/candidates/{cand['id']}/review",
                            json={'action': 'approve', 'expected_entity_version': cand['entity_version'],
                                  'payload': {'topic': '工作环境', 'preferred': '适度背景声'}})
    assert corrected.status_code == 200, corrected.text
    item = client.get('/api/items').json()['items'][0]
    assert item['payload']['preferred'] == '适度背景声'
    assert item['source']['answer_id']


def test_same_job_replay_creates_no_duplicate_candidate(client):
    _, r = extract(client)
    db = client.app.state.db
    extract_personal_handler(db)(db.lease_job(r['job_id'], 'test') or db.get_job(r['job_id']))
    assert len(db.list_candidates()) == 1
    assert len(db.list_questions(status=None)) == 1


def test_new_revision_invalidates_items_memory_and_export(client):
    d, r, _ = confirm(client)
    client.app.state.job_worker.run_once()
    export = create_export(client).json()
    _, second = submit(client, TEXT.replace('安静', '热闹'))
    assert second['revision_id'] != r['revision_id']
    assert client.app.state.db.list_dataset_items()[0]['status'] == 'source_stale'
    assert not client.app.state.memory_adapter.recall('安静')
    assert client.get(f"/api/datasets/exports/{export['id']}?file=train.jsonl").status_code == 410


def test_late_model_response_after_revision_change_is_discarded(client, monkeypatch):
    _, r = submit(client)
    db = client.app.state.db
    def later(*args, **kwargs):
        submit(client, TEXT.replace('安静', '热闹'))
        return {'choices': [{'message': {'content': json.dumps([RAW])}}]}
    monkeypatch.setattr('server.extract_personal.complete', later)
    extract_personal_handler(db)(db.lease_job(r['job_id'], 'test') or db.get_job(r['job_id']))
    assert db.list_candidates() == []


def test_export_download_is_immutable(client):
    confirm(client)
    e = create_export(client).json()
    url = f"/api/datasets/exports/{e['id']}?file=train.jsonl"
    before = client.get(url).content
    old = client.app.state.db.list_dataset_items()[0]
    client.app.state.db.upsert_dataset_item({**old, 'id': 'another', 'logical_id': 'another', 'payload': {'topic': '环境', 'preferred': '其它'}})
    after = client.get(url).content
    assert before == after
    assert hashlib.sha256(after).hexdigest() == e['manifest']['file_hashes']['train.jsonl']


def test_complete_backup_restores_through_public_api(client, tmp_path):
    d, r, _ = confirm(client)
    client.app.state.job_worker.run_once()
    client.app.state.db.add_revision_span(r['revision_id'], 0, 4, TEXT[:4], suggestion_id='accepted')
    create_export(client)
    backup = client.get('/api/backup').json()
    target = create_app(db_path=tmp_path/'restored.db', auth_password='pw')
    with TestClient(target) as restored:
        target.state.job_worker.stop()
        restored.post('/api/login', json={'password': 'pw'})
        response = restored.post('/api/backups/restore', json={'confirm': True, 'backup': backup})
        assert response.status_code == 200, response.text
        after = restored.get('/api/backup').json()
        for table in client.app.state.db.BACKUP_TABLES:
            assert after[table] == backup[table], table
        assert target.state.memory_adapter.recall('安静')
        assert restored.post('/api/backups/restore', json={'confirm': True, 'backup': backup}).status_code == 400


def test_purge_removes_content_and_all_derivatives(client):
    d, _, _ = confirm(client)
    client.app.state.job_worker.run_once()
    create_export(client)
    result = client.post(f"/api/diaries/{d['id']}/purge", json={'scope': 'all', 'confirm': True, 'expected_version': client.get(f"/api/diaries/{d['id']}").json()['version']})
    assert result.status_code == 200
    backup = client.get('/api/backup').json()
    for table in ('diaries', 'dataset_items', 'candidates', 'questions_v2', 'answers_v2', 'memory_index', 'memory_links'):
        assert backup[table] == [], table
    assert '安静' not in json.dumps(backup, ensure_ascii=False)


def test_import_same_logical_version_is_conflict(client):
    confirm(client)
    item = client.app.state.db.list_dataset_items()[0]
    content = json.dumps({**item, 'id': 'other-id', 'payload': {'topic': '环境', 'preferred': '覆盖'}})
    preview = client.post('/api/imports/preview', json={'content': content}).json()
    assert preview['items'][0]['status'] == 'conflict'
    response = client.post('/api/imports/apply', json={'content': content, 'content_hash': preview['content_hash']})
    assert response.status_code == 409
    assert client.app.state.db.list_dataset_items()[0]['payload'] == item['payload']


def test_old_queued_task_not_hidden_by_recent_terminal_tasks(tmp_path):
    db = Database(tmp_path/'queue.db')
    old = db.create_job('test', 'old')
    for i in range(35):
        job = db.create_job('test', str(i)); db.finish_job(job['id'], 'succeeded')
    assert JobWorker(db, handlers={'test': lambda _: {}}).run_once()
    assert db.get_job(old['id'])['status'] == 'succeeded'


def test_missing_provider_is_failure_and_can_retry(client, monkeypatch):
    monkeypatch.delenv('PENSIEVE_LLM_API_KEY')
    _, r = submit(client)
    client.app.state.job_worker.run_once()
    job = client.get(f"/api/jobs/{r['job_id']}").json()
    assert job['status'] == 'failed' and '未配置' in job['error_detail']
    monkeypatch.setenv('PENSIEVE_LLM_API_KEY', 'test')
    assert client.post(f"/api/jobs/{r['job_id']}/retry").status_code == 200
    client.app.state.job_worker.run_once()
    assert client.get(f"/api/jobs/{r['job_id']}").json()['status'] == 'succeeded'


def test_model_failure_cannot_revive_superseded_job(client):
    _, submitted = submit(client)
    def obsolete_failure(job):
        submit(client, TEXT.replace('安静', '热闹'))
        raise TimeoutError('temporary timeout')
    worker = JobWorker(client.app.state.db, {client.app.state.db.get_job(submitted['job_id'])['kind']: obsolete_failure})
    assert worker.run_once()
    assert client.app.state.db.get_job(submitted['job_id'])['status'] == 'stale'


def test_migration_failure_rolls_back_schema(tmp_path, monkeypatch):
    import sqlite3
    from server import migrations
    conn = sqlite3.connect(tmp_path/'atomic.db')
    monkeypatch.setattr(migrations, 'MIGRATIONS', [(99, 'test', ['CREATE TABLE first_step(id TEXT)', 'invalid SQL'])])
    with pytest.raises(sqlite3.OperationalError):
        migrations.run_migrations(conn)
    assert conn.execute("SELECT name FROM sqlite_master WHERE name='first_step'").fetchone() is None
    assert 99 not in migrations.applied_versions(conn)
    conn.close()


def test_migration_repairs_retained_evidence_without_inventing_source(client):
    _, _, _ = confirm(client)
    db = client.app.state.db
    item = db.list_dataset_items()[0]
    with db.transaction():
        db._conn.execute("UPDATE dataset_items SET source_json='{}', lineage_json='{}' WHERE id=?", (item['id'],))
        db.upsert_dataset_item({'id': 'orphan', 'logical_id': 'orphan', 'item_version': 1, 'kind': 'fact', 'payload': {'statement': 'unknown'}, 'status': 'approved'})
    db._repair_personal_lineage()
    repaired = next(row for row in db.list_dataset_items() if row['id'] == item['id'])
    assert repaired['source']['revision_id']
    assert repaired['evidence'][0]['quote'] == RAW['evidence'][0]['quote']
    assert repaired['export_eligible']
    assert next(row for row in db.list_dataset_items() if row['id'] == 'orphan')['status'] == 'source_stale'


@pytest.mark.parametrize('reason,quote,expected', [
    ('想不起来', '为什么这么选，我现在想不起来。', None),
    ('时间紧迫', None, None),
    ('时间紧迫', '因为时间紧迫。', None),
    ('截止时间较早', '因为邮件截止时间更早。', '截止时间较早'),
])
def test_extracted_reason_requires_explicit_quote(monkeypatch, reason, quote, expected):
    from server.extract_personal import extract_personal_candidates
    text = '我选择先回邮件。为什么这么选，我现在想不起来。后来查了记录，因为邮件截止时间更早。'
    raw = {'kind': 'decision', 'payload': {'situation': '工作安排', 'chosen': '回邮件', 'reported_reason': reason, 'reported_reason_quote': quote},
           'statement_type': 'observed_action', 'evidence': [{'block': '内容', 'quote': '我选择先回邮件。'}]}
    monkeypatch.setenv('PENSIEVE_LLM_BASE_URL', 'https://example.invalid')
    monkeypatch.setenv('PENSIEVE_LLM_API_KEY', 'test')
    monkeypatch.setattr('server.extract_personal.complete', lambda *a, **kw: {'choices': [{'message': {'content': json.dumps([raw])}}]})
    candidates, rejected = extract_personal_candidates(text, '2026-09-28', 'reason-boundary')
    assert rejected == 0
    assert candidates[0]['payload']['reported_reason'] == expected


def test_append_keeps_confirmation_memory_and_snapshot_then_local_edit_invalidates(client):
    diary, original, _ = confirm(client)
    db = client.app.state.db
    client.app.state.job_worker.run_once()  # memory sync
    item = db.list_dataset_items()[0]
    snapshot = create_export(client).json()
    download = f"/api/datasets/exports/{snapshot['id']}?file=train.jsonl"
    frozen = client.get(download).content
    text = TEXT
    for suffix in ['今天又记了一件事。', '\n晚餐吃了面。', '\n明天有会议。']:
        text += suffix
        _, revision = submit(client, text)
        extract_personal_handler(db)(db.lease_job(revision['job_id'], 'test'))
        assert db.list_dataset_items()[0]['status'] == 'approved'
        assert client.app.state.memory_adapter.recall('安静')
        assert len(db.list_candidates()) == 1  # old confirmed fact is not asked again
        assert client.get('/api/questions/next').json()['question'] is None
        assert client.get(download).content == frozen
    # Moving the originally extended line is ambiguous and can require recheck;
    # editing a different line must not invalidate the anchored first fragment.
    _, revision = submit(client, text.replace('晚餐吃了面。', '晚餐吃了饭。'))
    # A same-line append must retain sub-line anchors across later unrelated edits.
    assert db.list_dataset_items()[0]['status'] == 'approved'
    assert not db.source_is_current(original['revision_id'])  # old worker still cannot commit
    assert db.evidence_is_current(original['revision_id'], item['evidence'])
    _, revision = submit(client, text.replace('安静', '热闹'))
    assert db.list_dataset_items()[0]['status'] == 'source_stale'
    assert not client.app.state.memory_adapter.recall('安静')
    assert client.get(download).status_code == 410
    # Putting deleted words back creates new identities; old confirmations stay stale.
    submit(client, TEXT)
    assert db.list_dataset_items()[0]['status'] == 'source_stale'


def test_extraction_lease_race_atomic_commit_and_restart(client, monkeypatch):
    _, submitted = submit(client)
    db = client.app.state.db
    job_id = submitted['job_id']
    old = db.lease_job(job_id, 'old')
    replacement = []

    def late(*args, **kwargs):
        with db.transaction():
            db._conn.execute("UPDATE jobs SET lease_expires_at='2000-01-01' WHERE id=?", (job_id,))
        replacement.append(db.lease_job(job_id, 'new'))
        return {'choices': [{'message': {'content': json.dumps([RAW])}}]}

    monkeypatch.setattr('server.extract_personal.complete', late)
    extract_personal_handler(db)(old)
    assert db.list_candidates() == []
    assert db.list_questions(status=None) == []
    assert replacement[0]['lease_generation'] == old['lease_generation'] + 1
    assert db.finish_job(job_id, 'failed', lease=old) is None
    assert db.requeue_job(job_id, lease=old) is None
    assert db.get_job(job_id)['lease_owner'] == 'new'

    model = Mock(return_value={'choices': [{'message': {'content': json.dumps([RAW])}}]})
    monkeypatch.setattr('server.extract_personal.complete', model)
    original_finish = db.finish_job

    def crash(*args, **kwargs):
        original_finish(*args, **kwargs)
        raise RuntimeError('crash before transaction commit')

    monkeypatch.setattr(db, 'finish_job', crash)
    with pytest.raises(RuntimeError):
        extract_personal_handler(db)(replacement[0])
    assert db.list_candidates() == []
    assert db.list_questions(status=None) == []
    assert db.get_job(job_id)['status'] == 'running'
    assert db.get_job(job_id)['result_json'] is None

    monkeypatch.setattr(db, 'finish_job', original_finish)
    result = extract_personal_handler(db)(replacement[0])
    assert json.loads(db.get_job(job_id)['result_json']) == result
    assert len(db.list_candidates()) == len(db.list_questions(status=None)) == 1
    restarted = Database(db.path)
    try:
        assert JobWorker(restarted, {'extract': extract_personal_handler(restarted)}).run_once() is False
        assert extract_personal_handler(restarted)(restarted.get_job(job_id)) == result
        assert model.call_count == 2  # rolled-back external calls can be billed again
    finally:
        restarted.close()
