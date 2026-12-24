import json
import sqlite3

import pytest

from server.backup import NEW_TABLES, checksum
from server.db import Database
from server.judgments.repository import JudgmentRepository
from server.schema import SchemaError

TEXT = '累了🙂\r\n累了🙂'


def seed(db):
    diary = db.insert_diary('2026-09-28', TEXT)
    revision = db.create_revision(diary['id'], TEXT, template_version='fixture')
    repo = JudgmentRepository(db)
    first = repo.map_segment(owner_id='pensieve', revision_id=revision['id'], start=0, end=3)
    second = repo.map_segment(owner_id='pensieve', revision_id=revision['id'], start=5, end=8)
    run = repo.create_run(owner_id='pensieve', revision_id=revision['id'], capture_mode='freeform', recipe_version='decompose/1')
    job = db.create_job('decompose', run['id'], input_ref=revision['id'])
    with db.transaction():
        db._conn.execute('UPDATE jobs SET run_id=?, step=?, input_hash=?, recipe_version=?, result_json=? WHERE id=?',
                         (run['id'], 'decompose', revision['body_hash'], 'decompose/1', '{"summary":"累了🙂"}', job['id']))
        db._conn.execute('INSERT INTO model_calls VALUES (?,?,?,?,?,?,?,?,?,?)',
                         ('call-1', run['id'], job['id'], 'decompose', 1, 'succeeded', 10, 5, run['created_at'], run['created_at']))
    return diary, revision, first, second, run, job


def sign(backup):
    backup['checksum'] = checksum({k: v for k, v in backup.items() if k != 'checksum'})
    return backup


@pytest.fixture
def database(tmp_path):
    db = Database(tmp_path / 'source.db')
    yield db
    db.close()


def test_mapping_uses_code_points_and_distinct_identity(database):
    _, revision, first, second, _, _ = seed(database)
    assert first != second
    repo = JudgmentRepository(database)
    assert repo.map_segment(owner_id='pensieve', revision_id=revision['id'], start=0, end=3) == first
    assert database._conn.execute('SELECT count(DISTINCT content_hash) FROM source_segments').fetchone()[0] == 1
    for bounds in [(0, 4), (2, 8), (-1, 3), (0, 99), (True, 3)]:
        with pytest.raises(SchemaError):
            repo.map_segment(owner_id='pensieve', revision_id=revision['id'], start=bounds[0], end=bounds[1])


def test_mapping_can_reuse_unchanged_span_without_merging_diaries(database):
    diary, _, segment, _, _, _ = seed(database)
    repo = JudgmentRepository(database)
    revision = database.create_revision(diary['id'], TEXT + '追加', template_version='fixture')
    assert repo.map_segment(owner_id='pensieve', revision_id=revision['id'], start=0, end=3, segment_id=segment) == segment
    other = database.insert_diary('2026-09-29', TEXT)
    other_rev = database.create_revision(other['id'], TEXT, template_version='fixture')
    with pytest.raises(SchemaError):
        repo.map_segment(owner_id='pensieve', revision_id=other_rev['id'], start=0, end=3, segment_id=segment)


def test_run_identity_and_owner_scope(database):
    _, rev, _, _, run, _ = seed(database)
    repo = JudgmentRepository(database)
    args = dict(owner_id='pensieve', revision_id=rev['id'], capture_mode='freeform', recipe_version='decompose/1')
    assert repo.create_run(**args) == run
    assert repo.create_run(**(args | {'capture_mode': 'template'}))['id'] != run['id']
    assert repo.create_run(**(args | {'recipe_version': 'decompose/2'}))['id'] != run['id']
    assert repo.get_run(run['id'], owner_id='someone-else') is None
    with pytest.raises(SchemaError):
        repo.create_run(**(args | {'owner_id': 'someone-else'}))


def test_v3_restores_every_table_byte_for_byte(database, tmp_path):
    seed(database)
    source = database.full_backup()
    target = Database(tmp_path / 'restored.db')
    try:
        counts = target.restore_backup(source)
        after = target.full_backup()
        for table in database.BACKUP_TABLES:
            assert after[table] == source[table], table
            assert counts[table] == len(source[table])
        assert target._conn.execute('PRAGMA foreign_key_check').fetchall() == []
        with pytest.raises(SchemaError, match='空数据库'):
            target.restore_backup(source)
    finally:
        target.close()


def test_restore_resets_leases_but_preserves_completed_output(database, tmp_path):
    _, _, _, _, run, job = seed(database)
    with database.transaction():
        database._conn.execute("UPDATE jobs SET status='running', lease_owner='dead-process', lease_expires_at='2099-01-01', lease_generation=8 WHERE id=?", (job['id'],))
        database._conn.execute("UPDATE processing_runs SET status='extracting' WHERE id=?", (run['id'],))
        database._conn.execute("UPDATE model_calls SET status='started', input_tokens=NULL, output_tokens=NULL, finished_at=NULL")
    backup = database.full_backup()
    target = Database(tmp_path / 'restored.db')
    try:
        target.restore_backup(backup)
        after = target.get_job(job['id'])
        assert after['status'] == 'queued' and after['lease_generation'] == 9
        assert after['lease_owner'] is None and after['lease_expires_at'] is None
        assert after['result_json'] == backup['jobs'][0]['result_json']
        assert JudgmentRepository(target).get_run(run['id'], owner_id='pensieve')['status'] == 'queued'
        call = target.full_backup()['model_calls'][0]
        assert call['status'] == 'unknown' and call['input_tokens'] is None and call['output_tokens'] is None
        assert target.runnable_jobs() == []  # Legacy worker cannot run unfinished v2 protocol.
        assert target.lease_job(job['id'], 'legacy-worker') is None
    finally:
        target.close()


@pytest.mark.parametrize('mutate', [
    lambda b: b.pop('source_segments'),
    lambda b: b.update(unknown_collection=[]),
    lambda b: b['revision_segments'][0].update(segment_id='missing'),
    lambda b: b['revision_segments'][0].update(range_end=999),
    lambda b: b['source_segments'][0].update(content_hash='0' * 64),
    lambda b: b['source_segments'][0].pop('origin'),
    lambda b: b['processing_runs'][0].update(owner_id='other'),
    lambda b: b['jobs'][0].update(input_hash='0' * 64),
    lambda b: b['model_calls'][0].update(job_id='missing'),
    lambda b: b['diary_drafts'][0].update(diary_id='missing'),
    lambda b: b['diaries'][0].update(latest_revision_id='missing'),
])
def test_invalid_package_rejected_before_target_writes(database, tmp_path, mutate):
    seed(database)
    backup = database.full_backup()
    mutate(backup)
    sign(backup)  # Even a checksum-valid package must satisfy relationships.
    target = Database(tmp_path / 'target.db')
    try:
        before = target.path.read_bytes()
        with pytest.raises((SchemaError, sqlite3.IntegrityError)):
            target.restore_backup(backup)
        assert target.path.read_bytes() == before
        assert all(target.full_backup()[table] == [] for table in target.BACKUP_TABLES)
    finally:
        target.close()


def test_checksum_tamper_rejected(database, tmp_path):
    seed(database)
    backup = database.full_backup()
    backup['diaries'][0]['content'] = 'tampered'
    target = Database(tmp_path / 'target.db')
    try:
        with pytest.raises(SchemaError, match='校验'):
            target.restore_backup(backup)
    finally:
        target.close()


@pytest.mark.parametrize('content_only', [False, True])
def test_purge_clears_new_sources_runs_and_model_data(database, content_only):
    diary, _, _, _, _, _ = seed(database)
    database.purge_source(diary['id'], content_only=content_only)
    backup = database.full_backup()
    for table in (*NEW_TABLES, 'jobs'):
        assert backup[table] == []
    assert '累了' not in json.dumps(backup, ensure_ascii=False)
    assert database._conn.execute('PRAGMA foreign_key_check').fetchall() == []


def test_source_change_stales_processing(database):
    diary, _, _, _, run, job = seed(database)
    database.create_revision(diary['id'], TEXT + '更正', template_version='fixture')
    assert JudgmentRepository(database).get_run(run['id'], owner_id='pensieve')['status'] == 'stale'
    assert database.get_job(job['id'])['status'] == 'stale'


def test_backup_rejects_an_uncovered_table(database):
    with database.transaction():
        database._conn.execute('CREATE TABLE forgotten_entity (id TEXT)')
    with pytest.raises(SchemaError, match='未纳入'):
        database.full_backup()


def test_new_tables_are_restored_via_authenticated_api(tmp_path):
    from fastapi.testclient import TestClient
    from server.main import create_app
    source = Database(tmp_path / 'source.db')
    try:
        seed(source)
        backup = source.full_backup()
    finally:
        source.close()
    app = create_app(db_path=tmp_path / 'api.db', auth_password='pw')
    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post('/api/backups/restore', json={'confirm': True, 'backup': backup}).status_code == 401
        client.post('/api/login', json={'password': 'pw'})
        result = client.post('/api/backups/restore', json={'confirm': True, 'backup': backup})
        assert result.status_code == 200, result.text
        after = client.get('/api/backup').json()
        assert after['version'] == 19
        for table in source.BACKUP_TABLES:
            assert after[table] == backup[table]
