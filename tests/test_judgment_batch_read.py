"""T21-B: real storage/API boundaries; no alternate batch protocol or mocked SQL results."""
import copy
import hashlib
import json
import re
import threading

import pytest
from fastapi.testclient import TestClient

from server.db import Database
from server.judgments.api_schema import JudgmentBatchRequest
from server.judgments.batch import read_batch
from server.judgments.repository import JudgmentRepository
from server.judgments.review import answer_case
from server.judgments.schema import AnswerRequest
from server.main import create_app
from server.sync.journal import current_entity_version


@pytest.fixture
def batch_env(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / 'batch.db', auth_password='pw')
    try:
        with TestClient(app) as client:
            app.state.job_worker.stop()
            assert client.post('/api/login', json={'password': 'pw'}).status_code == 200
            yield app, client, monkeypatch
    finally:
        app.state.db.close()


def seed(env, count):
    """The existing capture/fake-worker journey, extended by real save_case writes."""
    app, client, monkeypatch = env
    diary = client.post('/api/diaries/ensure', json={'diary_date': '2026-10-21'}).json()
    raw = '🙂改方案和散步之间，我选了散步。回来很高兴。'
    receipt = client.post(f"/api/diaries/{diary['id']}/capture", json=dict(
        body=raw, capture_mode='freeform', expected_version=diary['draft']['draft_version'],
        idempotency_key='batch-fixture', accepted_spans=[]))
    assert receipt.status_code == 200, receipt.text
    processing = receipt.json()['processing']
    cases = []
    if count:
        monkeypatch.setenv('PENSIEVE_LLM_BASE_URL', 'https://example.invalid/v1')
        monkeypatch.setenv('PENSIEVE_LLM_API_KEY', 'test')
        monkeypatch.setattr('server.judgments.processing.complete', lambda *a, **kw: {
            'choices': [{'message': {'content': json.dumps({'episodes': [dict(
                quote='改方案和散步之间', options=['改方案', '散步'],
                observed='散步', observed_quote='我选了散步。')]})}}]})
        assert app.state.job_worker.run_once()
        assert app.state.job_worker.run_once()
        listed = client.get('/api/judgment-cases').json()['cases']
        assert len(listed) == 1
        cases.append(listed[0]['case'])
        repo = JudgmentRepository(app.state.db)
        for index in range(1, count):
            case = copy.deepcopy(cases[0])
            case.update(case_id=f'batch-案例-{index:03d}', episode_id=f'batch-episode-{index:03d}',
                        lineage_group_id=f'batch-group-{index:03d}')
            cases.append(repo.save_case(case, owner_id='pensieve', run_id=processing['run_id'],
                                        expected_version=0)['case'])
    # Non-SQL order proves the service follows the full supplied manifest.
    cases.reverse()
    return dict(run_id=processing['run_id'], diary=diary, raw=raw, cases=cases, body=dict(
        revision_id=processing['revision_id'], recipe_version=processing['recipe_version'],
        input_hash=processing['input_hash'], case_refs=[dict(case_id=c['case_id'],
        case_version=c['case_version']) for c in cases], offset=0, read_instance=None))


def request_page(client, data, offset=0, instance=None, *, body=None, run_id=None):
    request = copy.deepcopy(data['body']) if body is None else copy.deepcopy(body)
    request.update(offset=offset, read_instance=instance)
    return client.post(f"/api/processing/{run_id or data['run_id']}/cases/batch", json=request)


def assert_error(response, status, code):
    assert response.status_code == status, response.text
    detail = response.json()['detail']
    assert set(detail) == {'code', 'message', 'retryable'}
    assert detail['code'] == code and detail['retryable'] is False
    assert isinstance(detail['message'], str) and detail['message']
    assert 'cases' not in response.json()


def table_snapshot(db):
    """All persisted business, job, review and synchronization facts (including watermarks)."""
    tables = [row[0] for row in db._conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    return {name: sorted((tuple(row) for row in db._conn.execute(
        'SELECT * FROM "' + name.replace('"', '""') + '"')), key=repr) for name in tables}


@pytest.mark.parametrize('count', [0, 1, 20, 21, 41])
def test_full_manifest_pages_are_ordered_complete_and_read_only(batch_env, count):
    app, client, _ = batch_env
    data = seed(batch_env, count)
    before = table_snapshot(app.state.db)
    expected_hash = hashlib.sha256(json.dumps([
        data['run_id'], data['body']['revision_id'], data['body']['recipe_version'],
        data['body']['input_hash'], [[c['case_id'], c['case_version']] for c in data['cases']],
    ], ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()
    if not count:
        # The web collector makes zero requests for N=0; the service still accepts an empty list.
        result = read_batch(app.state.db, data['run_id'], JudgmentBatchRequest(**data['body']),
                            read_instance=app.state.judgment_batch_instance).model_dump(mode='json')
        assert result['cases'] == [] and result['complete'] is True and result['next_offset'] is None
        assert result['total_count'] == 0 and result['manifest_hash'] == expected_hash
    else:
        gathered, instance, requests = [], None, 0
        for offset in range(0, count, 20):
            response = request_page(client, data, offset, instance)
            assert response.status_code == 200, response.text
            result = response.json()
            requests += 1
            instance = instance or result['read_instance']
            assert result['read_instance'] == instance and instance
            assert result['manifest_hash'] == expected_hash
            assert result['offset'] == offset and result['total_count'] == count
            assert result['processing']['run_id'] == data['run_id']
            assert result['processing']['revision_id'] == data['body']['revision_id']
            assert result['processing']['recipe_version'] == data['body']['recipe_version']
            assert result['processing']['input_hash'] == data['body']['input_hash']
            assert result['cases'] == data['cases'][offset:offset + 20]
            end = min(count, offset + 20)
            assert result['complete'] is (end == count)
            assert result['next_offset'] == (None if end == count else end)
            gathered.extend(result['cases'])
        assert requests == (count + 19) // 20
        assert gathered == data['cases']
    assert table_snapshot(app.state.db) == before


def test_large_unicode_case_and_original_serialization_hash(batch_env):
    app, client, _ = batch_env
    data = seed(batch_env, 1)
    case = copy.deepcopy(data['cases'][0])
    case['case_version'] += 1
    case['context']['constraints'] = ['中文🙂e\u0301原样保存' * 30000]
    saved = JudgmentRepository(app.state.db).save_case(
        case, owner_id='pensieve', run_id=data['run_id'], expected_version=1)['case']
    # A legal noncanonical stored string: hashing a parsed/reserialized value is incorrect.
    text = json.dumps(saved, ensure_ascii=False, indent=2)
    assert len(text.encode('utf-8')) > 512 * 1024
    with app.state.db.transaction():
        app.state.db._conn.execute(
            'UPDATE judgment_case_versions SET payload_json=?,content_hash=? WHERE case_id=? AND case_version=2',
            (text, hashlib.sha256(text.encode('utf-8')).hexdigest(), case['case_id']))
    data['body']['case_refs'][0]['case_version'] = 2
    response = request_page(client, data)
    assert response.status_code == 200, response.text[:200]
    assert response.json()['cases'] == [saved]
    assert response.json()['cases'][0]['context']['constraints'] == case['context']['constraints']


@pytest.mark.parametrize('fault', ['hash', 'json', 'shape', 'case_id', 'case_version', 'owner_id'])
def test_corrupt_stored_result_is_sanitized(batch_env, fault):
    app, client, _ = batch_env
    data = seed(batch_env, 1)
    value = copy.deepcopy(data['cases'][0])
    value['context']['goal'] = 'PRIVATE-CORRUPT-CONTENT'
    if fault == 'shape':
        value.pop('options')
    elif fault in {'case_id', 'owner_id'}:
        value[fault] = 'PRIVATE-FOREIGN-IDENTITY'
    elif fault == 'case_version':
        value['case_version'] = 99
    text = '{"PRIVATE-CORRUPT-CONTENT":' if fault == 'json' else json.dumps(value, ensure_ascii=False)
    digest = '0' * 64 if fault == 'hash' else hashlib.sha256(text.encode('utf-8')).hexdigest()
    with app.state.db.transaction():
        app.state.db._conn.execute(
            'UPDATE judgment_case_versions SET payload_json=?,content_hash=? WHERE case_id=?',
            (text, digest, data['cases'][0]['case_id']))
    response = request_page(client, data)
    assert_error(response, 500, 'stored_result_invalid')
    assert 'PRIVATE' not in response.text and data['cases'][0]['case_id'] not in response.text
    assert 'SELECT' not in response.text and 'ValidationError' not in response.text


@pytest.mark.parametrize('action', ['answer', 'review'])
def test_final_page_rechecks_an_earlier_case_changed_through_real_api(batch_env, action):
    app, client, _ = batch_env
    data = seed(batch_env, 21)
    first = request_page(client, data)
    assert first.status_code == 200
    case = data['cases'][0]
    base = '/api/judgment-cases/' + case['case_id']
    if action == 'answer':
        changed = client.post(base + '/answers', json=dict(answer=dict(
            expected_case_version=case['case_version'], question_id=case['question']['question_id'],
            question_version=case['question']['question_version'],
            options_version=case['question']['options_version'], action='uncertain')))
    else:
        changed = client.post(base + '/review', json=dict(
            expected_version=case['case_version'], action='reject', usage=dict(assistance=False, training=False)))
    assert changed.status_code == 200, changed.text
    assert changed.json()['case_version'] == case['case_version'] + 1
    assert JudgmentRepository(app.state.db).get_case(data['cases'][-1]['case_id'], owner_id='pensieve')['case'] == data['cases'][-1]
    assert_error(request_page(client, data, 20, first.json()['read_instance']), 409, 'case_version_conflict')


def test_last_page_alone_still_validates_the_complete_manifest(batch_env):
    app, client, _ = batch_env
    data = seed(batch_env, 41)
    data['body']['case_refs'][0]['case_version'] += 1
    assert_error(request_page(client, data, 40, app.state.judgment_batch_instance),
                 409, 'case_version_conflict')


@pytest.mark.parametrize('action', ['withdraw', 'purge'])
def test_source_lifecycle_between_pages_uses_real_domain_entry(batch_env, action):
    app, client, _ = batch_env
    data = seed(batch_env, 21)
    first = request_page(client, data)
    assert first.status_code == 200
    version = current_entity_version(app.state.db, 'diary', data['diary']['id'])
    body = dict(expected_version=version)
    if action == 'purge':
        body.update(confirm=True, scope='all')
    changed = client.post(f"/api/diaries/{data['diary']['id']}/{action}", json=body)
    assert changed.status_code == 200, changed.text
    assert_error(request_page(client, data, 20, first.json()['read_instance']),
                 409 if action == 'withdraw' else 404,
                 'source_changed' if action == 'withdraw' else 'not_found')


def test_two_connections_write_between_final_metadata_and_payload_share_one_snapshot(batch_env):
    app, client, monkeypatch = batch_env
    data = seed(batch_env, 21)
    first = request_page(client, data)
    assert first.status_code == 200
    other = Database(app.state.db.path)
    at_payload, written, release = threading.Event(), threading.Event(), threading.Event()
    failures, observed = [], []
    gate = {'entered': False, 'write_finished_before_select': False}

    def writer():
        try:
            if not at_payload.wait(10):
                raise AssertionError('reader never reached its real payload SELECT')
            # Change both a previously cached item and the final page item via the real domain.
            for case in (data['cases'][0], data['cases'][-1]):
                changed = answer_case(other, case['case_id'], 'pensieve', AnswerRequest.model_validate(dict(
                    answer=dict(expected_case_version=case['case_version'],
                                question_id=case['question']['question_id'],
                                question_version=case['question']['question_version'],
                                options_version=case['question']['options_version'], action='uncertain'))))
                observed.append(changed.case_version)
            written.set()
        except BaseException as exc:
            failures.append(exc)
        finally:
            release.set()

    def trace(sql):
        if 'c.payload_json' in sql and 'FROM judgment_case_versions c' in sql:
            gate['entered'] = True
            at_payload.set()
            # sqlite trace callbacks swallow exceptions: assert the gate result outside it.
            release.wait(10)
            gate['write_finished_before_select'] = written.is_set()

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    app.state.db._conn.set_trace_callback(trace)
    try:
        response = request_page(client, data, 20, first.json()['read_instance'])
    finally:
        app.state.db._conn.set_trace_callback(None)
        at_payload.set()
        release.set()
        thread.join(15)
        if not thread.is_alive():
            other.close()
    assert gate == {'entered': True, 'write_finished_before_select': True}, gate
    assert not thread.is_alive(), 'writer did not finish'
    assert not failures, failures
    assert written.is_set() and observed == [2, 2], 'no committed concurrent write occurred'
    assert response.status_code == 200, response.text
    assert response.json()['cases'] == data['cases'][20:]
    assert_error(request_page(client, data, 20, first.json()['read_instance']), 409, 'case_version_conflict')


@pytest.mark.parametrize('target', ['run', 'diary', 'case', 'case_run', 'revision', 'missing_case', 'missing_run'])
def test_ownership_and_missing_rows_do_not_leak_conflicts(batch_env, target):
    app, client, _ = batch_env
    data = seed(batch_env, 1)
    db = app.state.db
    run_id = data['run_id']
    with db.transaction():
        if target == 'run':
            db._conn.execute("UPDATE processing_runs SET owner_id='PRIVATE-OWNER',status='stale' WHERE id=?", (run_id,))
        elif target == 'diary':
            db._conn.execute("UPDATE diaries SET owner_id='PRIVATE-OWNER',withdrawn=1 WHERE id=?", (data['diary']['id'],))
        elif target == 'case':
            db._conn.execute("UPDATE judgment_case_versions SET owner_id='PRIVATE-OWNER',source_state='stale' WHERE case_id=?", (data['cases'][0]['case_id'],))
        elif target == 'case_run':
            other_run = JudgmentRepository(db).create_run(owner_id='pensieve', revision_id=data['body']['revision_id'],
                capture_mode='freeform', recipe_version='different-recipe/1')
            db._conn.execute('UPDATE judgment_case_versions SET run_id=? WHERE case_id=?',
                             (other_run['id'], data['cases'][0]['case_id']))
        elif target == 'revision':
            data['body']['revision_id'] = 'PRIVATE-MISSING-REVISION'
        elif target == 'missing_case':
            data['body']['case_refs'][0]['case_id'] = 'PRIVATE-MISSING-CASE'
        else:
            run_id = 'PRIVATE-MISSING-RUN'
    # Simultaneous wrong version must not take precedence over ownership/not-found.
    data['body']['case_refs'][0]['case_version'] = 99
    response = request_page(client, data, run_id=run_id)
    assert_error(response, 404, 'not_found')
    assert 'PRIVATE' not in response.text and data['raw'] not in response.text


def test_old_revision_current_case_and_non_preview_run_remain_readable(batch_env):
    app, client, _ = batch_env
    data = seed(batch_env, 1)
    db = app.state.db
    db.create_revision(data['diary']['id'], data['raw'] + '\n无关的追加。', template_version='test')
    assert not db.source_is_current(data['body']['revision_id'])
    assert JudgmentRepository(db).get_case(data['cases'][0]['case_id'], owner_id='pensieve')['source_state'] == 'current'
    with db.transaction():
        db._conn.execute("UPDATE processing_runs SET status='saved',error_code=NULL WHERE id=?", (data['run_id'],))
    response = request_page(client, data)
    assert response.status_code == 200, response.text
    assert response.json()['cases'] == data['cases']
    assert response.json()['processing']['state'] == 'saved'


@pytest.mark.parametrize('field', ['recipe_version', 'input_hash'])
def test_processing_identity_mismatch(batch_env, field):
    _, client, _ = batch_env
    data = seed(batch_env, 1)
    data['body'][field] = 'changed/1' if field == 'recipe_version' else '0' * 64
    assert_error(request_page(client, data), 409, 'read_identity_changed')


def test_new_app_same_database_and_epoch_rejects_old_instance(batch_env):
    app, client, _ = batch_env
    data = seed(batch_env, 21)
    first = request_page(client, data)
    assert first.status_code == 200
    before = dict(app.state.db._conn.execute('SELECT * FROM sync_metadata WHERE id=1').fetchone())
    restarted = create_app(db_path=app.state.db.path, auth_password='pw')
    try:
        with TestClient(restarted) as other_client:
            restarted.state.job_worker.stop()
            assert other_client.post('/api/login', json={'password': 'pw'}).status_code == 200
            assert restarted.state.judgment_batch_instance != first.json()['read_instance']
            assert dict(restarted.state.db._conn.execute('SELECT * FROM sync_metadata WHERE id=1').fetchone())['epoch'] == before['epoch']
            assert_error(request_page(other_client, data, 20, first.json()['read_instance']), 409, 'read_identity_changed')
            fresh = request_page(other_client, data)
            assert fresh.status_code == 200
            assert fresh.json()['read_instance'] == restarted.state.judgment_batch_instance
    finally:
        restarted.state.db.close()


def test_same_app_database_replacement_rejects_even_initial_page(batch_env):
    app, client, _ = batch_env
    data = seed(batch_env, 21)
    first = request_page(client, data)
    assert first.status_code == 200
    original = app.state.db
    replacement = Database(original.path)  # Same persisted sessions and epoch; distinct object.
    app.state.db = replacement
    try:
        assert_error(request_page(client, data), 409, 'read_identity_changed')
        assert_error(request_page(client, data, 20, first.json()['read_instance']), 409, 'read_identity_changed')
    finally:
        app.state.db = original
        replacement.close()


def test_missing_sync_metadata_is_neither_read_nor_created(batch_env):
    app, client, _ = batch_env
    data = seed(batch_env, 1)
    with app.state.db.transaction():
        app.state.db._conn.execute('DELETE FROM sync_metadata')
    before = table_snapshot(app.state.db)
    sql = []
    app.state.db._conn.set_trace_callback(sql.append)
    try:
        response = request_page(client, data)
    finally:
        app.state.db._conn.set_trace_callback(None)
    assert response.status_code == 200, response.text
    assert not any('sync_metadata' in statement.lower() for statement in sql)
    assert table_snapshot(app.state.db) == before
    assert app.state.db._conn.execute('SELECT COUNT(*) FROM sync_metadata').fetchone()[0] == 0


@pytest.mark.parametrize('patch', [
    {'offset': -1}, {'offset': 1}, {'offset': 40}, {'offset': True}, {'offset': 0.0}, {'offset': '0'},
    {'read_instance': ''}, {'read_instance': ' '}, {'read_instance': 'not-null-on-first-page'},
    {'offset': 20, 'read_instance': None}, {'owner_id': 'other'}, {'limit': 20},
    {'revision_id': 7}, {'recipe_version': ''}, {'input_hash': 'bad'},
    {'case_refs': [], 'offset': 20, 'read_instance': 'instance'}, {'case_refs': None},
])
def test_strict_request_boundary_retains_standard_422(batch_env, patch):
    _, client, _ = batch_env
    data = seed(batch_env, 21)
    body = {**data['body'], **patch}
    response = client.post(f"/api/processing/{data['run_id']}/cases/batch", json=body)
    assert response.status_code == 422, response.text
    assert isinstance(response.json()['detail'], list)


@pytest.mark.parametrize('fault', ['duplicate', 'bool_version', 'str_version', 'float_version', 'zero_version', 'extra_ref', 'missing_instance'])
def test_case_refs_are_strict_and_read_instance_is_required(batch_env, fault):
    _, client, _ = batch_env
    data = seed(batch_env, 1)
    body = data['body']
    if fault == 'duplicate':
        body['case_refs'] *= 2
    elif fault == 'extra_ref':
        body['case_refs'][0]['owner_id'] = 'other'
    elif fault == 'missing_instance':
        body.pop('read_instance')
    else:
        body['case_refs'][0]['case_version'] = {
            'bool_version': True, 'str_version': '1', 'float_version': 1.0, 'zero_version': 0,
        }[fault]
    response = client.post(f"/api/processing/{data['run_id']}/cases/batch", json=body)
    assert response.status_code == 422, response.text
    assert isinstance(response.json()['detail'], list)


def test_wrong_instance_and_unauthenticated_request(batch_env):
    _, client, _ = batch_env
    data = seed(batch_env, 21)
    assert_error(request_page(client, data, 20, 'another-app'), 409, 'read_identity_changed')
    client.cookies.clear()
    assert request_page(client, data).status_code == 401


def test_real_sql_bounds_and_no_per_case_repository_reads(batch_env):
    app, client, monkeypatch = batch_env
    data = seed(batch_env, 41)
    # Actual history makes a payload-history scan detectable in traced SQL.
    case = copy.deepcopy(data['cases'][0])
    case['case_version'] = 2
    JudgmentRepository(app.state.db).save_case(case, owner_id='pensieve', run_id=data['run_id'], expected_version=1)
    data['body']['case_refs'][0]['case_version'] = 2
    monkeypatch.setattr(JudgmentRepository, 'get_case', lambda *a, **kw: pytest.fail('batch used per-case get_case'))
    for offset, expected_groups in [(0, [20]), (40, [20, 20, 1, 1])]:
        sql = []
        app.state.db._conn.set_trace_callback(sql.append)
        try:
            response = request_page(client, data, offset,
                                    None if offset == 0 else app.state.judgment_batch_instance)
        finally:
            app.state.db._conn.set_trace_callback(None)
        assert response.status_code == 200, response.text
        queries = [s for s in sql if 'FROM judgment_case_versions c' in s]
        assert len(queries) == len(expected_groups)
        groups = []
        for statement in queries:
            match = re.search(r'WHERE c\.case_id IN \(([^)]*)\)', statement)
            assert match is not None, statement
            ids = re.findall(r"'([^']*)'", match.group(1))
            groups.append(ids)
            assert 'max(v.case_version)' in statement and 'c.*' not in statement
        assert [len(ids) for ids in groups] == expected_groups
        page_ids = [r['case_id'] for r in data['body']['case_refs'][offset:offset + 20]]
        assert groups[-1] == page_ids
        if offset:
            assert [cid for ids in groups[:-1] for cid in ids] == [r['case_id'] for r in data['body']['case_refs']]
            assert all('payload_json' not in s and 'content_hash' not in s for s in queries[:-1])
        assert sum('c.payload_json' in s for s in queries) == 1
        assert sum(s.startswith('SAVEPOINT ') for s in sql) == 1
        assert sum(s.startswith('RELEASE ') for s in sql) == 1
        assert not any(s.lstrip().upper().startswith(('INSERT ', 'UPDATE ', 'DELETE ', 'CREATE ')) for s in sql)


def test_live_openapi_uses_frozen_models_and_actual_error_envelope(batch_env):
    app, _, _ = batch_env
    schema = app.openapi()
    operation = schema['paths']['/api/processing/{run_id}/cases/batch']['post']
    assert operation['requestBody']['content']['application/json']['schema']['$ref'].endswith('/JudgmentBatchRequest')
    assert operation['responses']['200']['content']['application/json']['schema']['$ref'].endswith('/JudgmentBatchResponse')
    for status in ('404', '409', '500'):
        assert operation['responses'][status]['content']['application/json']['schema']['$ref'].endswith('/JudgmentBatchErrorEnvelope')
    models = schema['components']['schemas']
    assert models['JudgmentBatchErrorEnvelope']['properties']['detail']['$ref'].endswith('/JudgmentBatchError')
    assert 'read_instance' in models['JudgmentBatchRequest']['required']
    assert models['JudgmentBatchRequest']['additionalProperties'] is False
    assert operation['responses']['422']['content']['application/json']['schema']['$ref'].endswith('/HTTPValidationError')
