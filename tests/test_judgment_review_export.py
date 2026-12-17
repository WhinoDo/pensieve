import copy
import hashlib
import io
import json
import zipfile

import pytest
from fastapi.testclient import TestClient
from server.main import create_app
from server.db import Database
from server.backup import checksum
from server.schema import SchemaError


def test_user_review_export_lifecycle(tmp_path, monkeypatch):
    app=create_app(db_path=tmp_path/'source.db',auth_password='pw')
    with TestClient(app) as client:
        app.state.job_worker.stop();db=app.state.db
        assert client.post('/api/dataset-exports/preview',json={}).status_code==401
        client.post('/api/login',json={'password':'pw'})
        diary=client.post('/api/diaries/ensure',json={'diary_date':'2026-09-28'}).json()
        raw='🙂改方案和散步之间，我选了散步。回来很高兴。'
        receipt=client.post(f"/api/diaries/{diary['id']}/capture",json=dict(body=raw,capture_mode='freeform',expected_version=diary['draft']['draft_version'],idempotency_key='review',accepted_spans=[])).json()
        monkeypatch.setenv('PENSIEVE_LLM_BASE_URL','https://example.invalid/v1');monkeypatch.setenv('PENSIEVE_LLM_API_KEY','test')
        monkeypatch.setattr('server.judgments.processing.complete',lambda *a,**kw:{'choices':[{'message':{'content':json.dumps({'episodes':[dict(quote='改方案和散步之间',options=['改方案','散步'],observed='散步',observed_quote='我选了散步。')]})}}]})
        assert app.state.job_worker.run_once();assert app.state.job_worker.run_once()
        case=client.get('/api/judgment-cases').json()['cases'][0]['case'];cid=case['case_id'];base='/api/judgment-cases/'+cid
        export_body=dict(filters=dict(case_ids=[cid],task=None),target_format='agentjev',partition_protocol='judgment-groups/1')
        def preview():
            r=client.post('/api/dataset-exports/preview',json=export_body);assert r.status_code==200,r.text;return r.json()
        def answer(action='select', version=None):
            return dict(answer=dict(expected_case_version=version or case['case_version'],question_id=case['question']['question_id'],question_version=1,options_version=1,action=action,**(dict(option_id=case['options'][0]['option_id']) if action=='select' else {})))
        def review(training=True,action='approve'):
            return client.post(base+'/review',json=dict(expected_version=case['case_version'],action=action,usage=dict(assistance=False,training=training)))
        assert preview()['exclusions'][0]['reasons']==['needs_user_label']
        assert review().status_code==409
        body=answer('uncertain');case=client.post(base+'/answers',json=body).json();assert case['label'] is None
        assert client.post(base+'/answers',json=body).status_code==409
        bad=answer();bad['answer']['option_id']='invented';assert client.post(base+'/answers',json=bad).status_code==409
        # A crash between answer insertion and case append rolls back both.
        from server.judgments import review as service
        before=db.full_backup()
        with monkeypatch.context() as m:
            m.setattr(service,'append',lambda *a,**kw:(_ for _ in ()).throw(RuntimeError('interrupted')))
            with pytest.raises(RuntimeError): client.post(base+'/answers',json=answer())
        assert db.full_backup()['judgment_answers']==before['judgment_answers']
        case=client.post(base+'/answers',json=answer()).json();assert case['status']=='needs_review'
        assert case['label']['option_id']!=case['observed_option_id']
        case=review(False).json();assert case['status']=='approved';assert preview()['exclusions']
        case=review(True).json();assert case['usage']['training']
        before_preview=preview();assert not before_preview['exclusions']
        model=client.get(base+f"/preview?case_version={case['case_version']}&target_format=agentjev").json()['model_input']
        assert not {'label','outcome','observed_option_id','field_evidence'} & json.loads(model['state']).keys()
        assert model['questions'][0]['target']==[1,0]
        request=dict(membership_hash=before_preview['membership_hash'],expected_eligibility_version=1)
        exported=client.post('/api/dataset-exports',json=request);assert exported.status_code==200,exported.text
        # T13 S3：判断训练包 create 必须在本路径登记 export_file 同步行/版本/投影，
        # 且该行属于同一提交组（个人 /api/datasets/exports 的日志不能替代这里）。
        eid=exported.json()['export_id']
        efile=db._conn.execute("SELECT * FROM sync_changes WHERE owner_id='pensieve' AND entity_type='export_file' AND entity_id=? ORDER BY seq",(eid,)).fetchall()
        assert len(efile)==1 and efile[0]['lifecycle']=='ready' and efile[0]['operation']=='upsert'
        registry=db._conn.execute("SELECT * FROM sync_entity_registry WHERE owner_id='pensieve' AND entity_type='export_file' AND entity_id=?",(eid,)).fetchone()
        assert registry is not None and registry['lifecycle']=='ready'
        assert int(registry['entity_version'])==int(efile[0]['entity_version'])
        assert int(registry['committed_seq'])==int(efile[0]['seq'])
        projection=db._conn.execute("SELECT * FROM sync_projection WHERE owner_id='pensieve' AND entity_type='export_file' AND entity_id=?",(eid,)).fetchone()
        # wire 投影的导出状态是冻结生命周期（ready），不是业务行状态；业务行
        # 仍必须是 succeeded，两者分开核对。
        assert projection is not None and json.loads(projection['projection_json'])['status']=='ready'
        business = db._conn.execute("SELECT status FROM dataset_exports WHERE id=?", (eid,)).fetchone()
        assert business is not None and business['status']=='succeeded'
        group=db._conn.execute("SELECT COUNT(*) FROM sync_changes WHERE group_id=?",(efile[0]['group_id'],)).fetchone()[0]
        assert int(efile[0]['group_size'])==group
        assert client.get('/api/datasets/exports/'+exported.json()['export_id']+'?file=train.jsonl').status_code==409
        url=exported.json()['manifest_ref'];blob=client.get(url).content
        assert blob==client.get(url).content
        archive=zipfile.ZipFile(io.BytesIO(blob));manifest=json.loads(archive.read('manifest.json'))
        for name,h in manifest['file_hashes'].items(): assert hashlib.sha256(archive.read(name)).hexdigest()==h
        lines=[json.loads(line) for name in manifest['file_hashes'] for line in archive.read(name).splitlines()]
        assert len(lines)==1 and lines[0]['state']==model['state']
        assert raw.encode() not in blob
        # Feed this real frozen output to the real trainer check outside pytest.
        (tmp_path/'native-training.zip').write_bytes(blob)
        backup=db.full_backup();target=Database(tmp_path/'restored.db')
        try:
            target.restore_backup(backup)
            assert all(target.full_backup()[t]==backup[t] for t in db.BACKUP_TABLES)
        finally: target.close()
        broken=copy.deepcopy(backup);broken['judgment_answers'][0]['owner_id']='other'
        broken['checksum']=checksum({k:v for k,v in broken.items() if k!='checksum'})
        target=Database(tmp_path/'bad.db')
        try:
            with pytest.raises(SchemaError): target.restore_backup(broken)
        finally: target.close()
        # Pure append preserves approval and the frozen download.
        db.create_revision(diary['id'],raw+'\n无关的追加。',template_version='test')
        assert client.get(url).status_code==200
        case=review(action='revoke').json();assert case['status']=='revoked'
        assert client.get(url).status_code==409
        assert client.post('/api/dataset-exports',json=request).status_code==409
        case=client.post(base+'/answers',json=answer()).json();case=review().json()
        fresh=preview();request=dict(membership_hash=fresh['membership_hash'],expected_eligibility_version=1)
        fresh_url=client.post('/api/dataset-exports',json=request).json()['manifest_ref']
        db.create_revision(diary['id'],'我今天没有做任何选择。',template_version='test')
        assert client.get(fresh_url).status_code==409
        assert review().status_code==409
        db.purge_source(diary['id'],content_only=True)
        after=db.full_backup()
        assert not after['judgment_answers'] and not after['judgment_case_versions']
        assert '我选了散步' not in json.dumps(after,ensure_ascii=False)


def test_v4_migration_restore(tmp_path, monkeypatch):
    import sqlite3
    from server import migrations
    # Build a genuine previous-version database/envelope.
    path=tmp_path/'v4.db'
    with monkeypatch.context() as patch:
        patch.setattr(migrations,'MIGRATIONS',migrations.MIGRATIONS[:4])
        db=Database(path)
        from server.backup import V4_TABLES
        backup=dict(format='pensieve-personal-backup',version=4,schema_version=4,created_at='2026-09-28T00:00:00Z',editorDraft=None,
                    **{t:[dict(r) for r in db._conn.execute(f'SELECT * FROM {t}')] for t in V4_TABLES})
        backup['checksum']=checksum(backup);db.close()
    with monkeypatch.context() as patch:
        v,n,sql=migrations.MIGRATIONS[4]
        patch.setattr(migrations,'MIGRATIONS',migrations.MIGRATIONS[:4]+[(v,n,sql+['INSERT INTO nonexistent VALUES (1)'])])
        with pytest.raises(sqlite3.OperationalError): Database(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0]==4
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='judgment_answers'").fetchone()
    db=Database(path)
    assert db.migrations_applied==list(range(5,23))
    db.restore_backup(backup)
    assert db.full_backup()['judgment_answers']==[]
    db.close()


def test_fixed_partitions_quarantine_late_duplicates(tmp_path):
    from pathlib import Path
    from server.judgments.exports import partitions, latest, PROTOCOL
    from server.judgments.repository import JudgmentRepository
    db=Database(tmp_path/'groups.db');repo=JudgmentRepository(db)
    raw=json.loads(Path('tests/fixtures/judgment/source.json').read_text())['raw_text']
    def add(n):
        diary=db.insert_diary(f'2026-10-{n:02d}',raw)
        revision=db.create_revision(diary['id'],raw,template_version='test')
        segment=repo.map_segment(owner_id='pensieve',revision_id=revision['id'],start=0,end=len(raw))
        run=repo.create_run(owner_id='pensieve',revision_id=revision['id'],capture_mode='freeform',recipe_version='test/1')
        case=json.loads(Path('tests/fixtures/judgment/native-choice.json').read_text())
        case.update(case_id=f'case-{n}',owner_id='pensieve',lineage_group_id=f'group-{n}',label=None,status='needs_review')
        for refs in case['field_evidence'].values():
            for ref in refs: ref.update(revision_id=revision['id'],segment_id=segment)
        repo.save_case(case,owner_id='pensieve',run_id=run['id'],expected_version=0)
    add(1)
    with db.transaction(): first=partitions(db,latest(db,'pensieve'),'pensieve')
    add(2)
    with db.transaction(): second=partitions(db,latest(db,'pensieve'),'pensieve')
    assert first['group-1']==second['group-1']==second['group-2']
    db._conn.execute("UPDATE dataset_split_assignments SET partition=? WHERE lineage_group_id='group-2'",('test' if first['group-1']!='test' else 'train',))
    with db.transaction(): conflict=partitions(db,latest(db,'pensieve'),'pensieve')
    assert conflict=={'group-1':None,'group-2':None}
    assert all(r['status']=='conflict' for r in db._conn.execute('SELECT * FROM dataset_split_assignments'))
    db.close()


# —— T13 S3：判断导出 preview 的分区冲突失效与写入失败回滚 ————————————

def _approved_case_and_export(client, app, monkeypatch, *, date='2026-09-28'):
    """复用真实 HTTP 旅程：确认案例 → preview → create，返回本次导出与请求。"""
    db = app.state.db
    diary = client.post('/api/diaries/ensure', json={'diary_date': date}).json()
    raw = '🙂改方案和散步之间，我选了散步。回来很高兴。'
    captured = client.post(f"/api/diaries/{diary['id']}/capture", json=dict(
        body=raw, capture_mode='freeform',
        expected_version=diary['draft']['draft_version'],
        idempotency_key='review-'+date, accepted_spans=[]))
    assert captured.status_code == 200, captured.text
    monkeypatch.setenv('PENSIEVE_LLM_BASE_URL', 'https://example.invalid/v1')
    monkeypatch.setenv('PENSIEVE_LLM_API_KEY', 'test')
    monkeypatch.setattr('server.judgments.processing.complete', lambda *a, **kw: {
        'choices': [{'message': {'content': json.dumps({'episodes': [dict(
            quote='改方案和散步之间', options=['改方案', '散步'],
            observed='散步', observed_quote='我选了散步。')]})}}]})
    assert app.state.job_worker.run_once()
    assert app.state.job_worker.run_once()
    case = client.get('/api/judgment-cases').json()['cases'][0]['case']
    base = '/api/judgment-cases/' + case['case_id']
    answered = client.post(base + '/answers', json=dict(answer=dict(
        expected_case_version=case['case_version'],
        question_id=case['question']['question_id'],
        question_version=1, options_version=1, action='select',
        option_id=case['options'][0]['option_id'])))
    assert answered.status_code == 200, answered.text
    reviewed = client.post(base + '/review', json=dict(
        expected_version=answered.json()['case_version'], action='approve',
        usage=dict(assistance=False, training=True)))
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()['status'] == 'approved'
    preview_body = dict(filters=dict(case_ids=[case['case_id']], task=None),
                        target_format='agentjev', partition_protocol='judgment-groups/1')
    preview = client.post('/api/dataset-exports/preview', json=preview_body)
    assert preview.status_code == 200, preview.text
    assert not preview.json()['exclusions']
    request = dict(membership_hash=preview.json()['membership_hash'],
                   expected_eligibility_version=1)
    exported = client.post('/api/dataset-exports', json=request)
    assert exported.status_code == 200, exported.text
    return dict(db=db, case=reviewed.json(), preview_body=preview_body,
                request=request, export=exported.json())


def _force_partition_conflict(db, lineage_group_id):
    """让该来源组的分区指派真实进入 conflict（控制表夹具，preview 仍走真实 HTTP）。"""
    from server.judgments.exports import PROTOCOL
    from server.judgments.repository import JudgmentRepository
    repo = JudgmentRepository(db)
    with db.transaction():
        repo.assign_partition(owner_id='pensieve', lineage_group_id=lineage_group_id,
                              protocol_version=PROTOCOL, partition='train')
        repo.assign_partition(owner_id='pensieve', lineage_group_id=lineage_group_id,
                              protocol_version=PROTOCOL, partition='test')
    row = db._conn.execute(
        "SELECT * FROM dataset_split_assignments WHERE owner_id='pensieve' AND protocol_version=?"
        " AND lineage_group_id=?", (PROTOCOL, lineage_group_id)).fetchone()
    assert row['status'] == 'conflict'
    return row


def test_export_preview_partition_conflict_invalidates_export_with_journal(tmp_path, monkeypatch):
    """preview 不是只读：分区冲突会让既有判断导出失效并同事务登记 export_file。"""
    app = create_app(db_path=tmp_path / 'preview-conflict.db', auth_password='pw')
    with TestClient(app) as client:
        app.state.job_worker.stop()
        db = app.state.db
        assert client.post('/api/login', json={'password': 'pw'}).status_code == 200
        prepared = _approved_case_and_export(client, app, monkeypatch)
        eid = prepared['export']['export_id']
        url = prepared['export']['manifest_ref']
        assert client.get(url).status_code == 200
        _force_partition_conflict(db, prepared['case']['lineage_group_id'])

        response = client.post('/api/dataset-exports/preview', json=prepared['preview_body'])
        assert response.status_code == 200, response.text
        assert any('partition_conflict' in exc['reasons'] for exc in response.json()['exclusions'])

        # 业务行、同步行/版本、投影、提交组必须一致地指向 invalidated。
        latest = db._conn.execute(
            "SELECT * FROM sync_changes WHERE owner_id='pensieve' AND entity_type='export_file'"
            " AND entity_id=? ORDER BY seq", (eid,)).fetchall()[-1]
        assert latest['lifecycle'] == 'invalidated' and latest['operation'] == 'invalidate'
        registry = db._conn.execute(
            "SELECT * FROM sync_entity_registry WHERE owner_id='pensieve' AND entity_type='export_file'"
            " AND entity_id=?", (eid,)).fetchone()
        assert registry['lifecycle'] == 'invalidated'
        assert int(registry['entity_version']) == int(latest['entity_version'])
        assert int(registry['committed_seq']) == int(latest['seq'])
        projection = db._conn.execute(
            "SELECT * FROM sync_projection WHERE owner_id='pensieve' AND entity_type='export_file'"
            " AND entity_id=?", (eid,)).fetchone()
        assert projection is not None
        assert json.loads(projection['projection_json'])['status'] == 'invalidated'
        group = db._conn.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE group_id=?", (latest['group_id'],)).fetchone()[0]
        assert int(latest['group_size']) == group

        other = Database(db.path)
        try:
            row = other._conn.execute("SELECT * FROM dataset_exports WHERE id=?", (eid,)).fetchone()
            assert row['status'] == 'invalidated' and row['files_json'] is None
        finally:
            other.close()
        assert client.get(url).status_code == 409


def test_export_preview_journal_fault_rolls_back_invalidation(tmp_path, monkeypatch):
    """preview 触发失效时若本模块日志登记失败，业务行、日志与分区指派一并回滚。"""
    app = create_app(db_path=tmp_path / 'preview-fault.db', auth_password='pw')
    with TestClient(app) as client:
        app.state.job_worker.stop()
        db = app.state.db
        assert client.post('/api/login', json={'password': 'pw'}).status_code == 200
        prepared = _approved_case_and_export(client, app, monkeypatch)
        eid = prepared['export']['export_id']
        url = prepared['export']['manifest_ref']
        with db._conn:
            before_journal = db._conn.execute(
                "SELECT COUNT(*) FROM sync_changes WHERE entity_type='export_file'").fetchone()[0]
        _force_partition_conflict(db, prepared['case']['lineage_group_id'])

        def boom(*args, **kwargs):
            raise RuntimeError('journal unavailable')

        monkeypatch.setattr('server.judgments.review.record_change', boom)
        with pytest.raises(RuntimeError):
            client.post('/api/dataset-exports/preview', json=prepared['preview_body'])

        other = Database(db.path)
        try:
            row = other._conn.execute("SELECT * FROM dataset_exports WHERE id=?", (eid,)).fetchone()
            assert row['status'] == 'succeeded', '日志失败后导出已被单独改成 invalidated'
            assert row['files_json'] is not None
            assert other._conn.execute(
                "SELECT COUNT(*) FROM sync_changes WHERE entity_type='export_file'"
            ).fetchone()[0] == before_journal
            registry = other._conn.execute(
                "SELECT lifecycle FROM sync_entity_registry WHERE entity_type='export_file'"
                " AND entity_id=?", (eid,)).fetchone()
            assert registry['lifecycle'] == 'ready'
        finally:
            other.close()


def test_export_build_journal_fault_rolls_back_success_row(tmp_path, monkeypatch):
    """训练包 create 的本模块日志登记失败时，不得留下 succeeded 行/日志/投影。"""
    app = create_app(db_path=tmp_path / 'build-fault.db', auth_password='pw')
    with TestClient(app) as client:
        app.state.job_worker.stop()
        db = app.state.db
        assert client.post('/api/login', json={'password': 'pw'}).status_code == 200
        prepared = _approved_case_and_export(client, app, monkeypatch)
        request = prepared['request']
        with db._conn:
            before = [dict(r) for r in db._conn.execute(
                "SELECT id,status FROM dataset_exports ORDER BY id")]
            before_journal = db._conn.execute(
                "SELECT COUNT(*) FROM sync_changes WHERE entity_type='export_file'").fetchone()[0]

        def boom(*args, **kwargs):
            raise RuntimeError('journal unavailable')

        monkeypatch.setattr('server.judgments.exports.record_change', boom)
        with pytest.raises(RuntimeError):
            client.post('/api/dataset-exports', json=request)

        other = Database(db.path)
        try:
            after = [dict(r) for r in other._conn.execute(
                "SELECT id,status FROM dataset_exports ORDER BY id")]
            assert after == before, '日志失败后训练导出留下了成功业务行'
            assert other._conn.execute(
                "SELECT COUNT(*) FROM sync_changes WHERE entity_type='export_file'"
            ).fetchone()[0] == before_journal
        finally:
            other.close()
        # 故障解除后同一请求仍可成功，说明失败没有消耗预览资格。
        monkeypatch.undo()
        retried = client.post('/api/dataset-exports', json=request)
        assert retried.status_code == 200, retried.text
