"""p4 分区审查修复的回归测试：judgments / memory / pensieve。"""
import inspect
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from server.db import Database
from server.judgments.compiler import RECIPE, compile_cases
from server.judgments.processing import register_processing
from server.judgments.repository import JudgmentRepository, validate_stored_cases
from server.judgments.schema import JudgmentCase
from server.jobs import JobWorker
from server.pensieve import PensieveModule, ServiceContainer, attach_modules, build_app, service_dep
from server.memory.adapter import MemoryAdapter, SQLiteMemoryAdapter, memory_sync_handler
from server.schema import SchemaError

FIXTURES = Path(__file__).parent / 'fixtures/judgment'


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / 'p4.db')
    yield database
    database.close()


@pytest.fixture
def example():
    return json.loads((FIXTURES / 'native-choice.json').read_text())


def _seed_revision(db, raw, date='2026-09-28'):
    diary = db.insert_diary(date, raw)
    return db.create_revision(diary['id'], raw, template_version='test')


def _remap(db, revision, ranges):
    """清掉 create_revision 自动映射，改为精确指定映射范围。"""
    with db._lock:
        db._conn.execute('DELETE FROM revision_segments WHERE revision_id=?', (revision['id'],))
        db._commit()
    repo = JudgmentRepository(db)
    for start, end in ranges:
        repo.map_segment(owner_id='pensieve', revision_id=revision['id'], start=start, end=end)


# ———————— judgments/processing.py：provider 响应形状校验 ————————


def _extract_stage(db, monkeypatch):
    monkeypatch.setenv('PENSIEVE_LLM_BASE_URL', 'https://example.invalid/v1')
    monkeypatch.setenv('PENSIEVE_LLM_API_KEY', 'test')
    revision = _seed_revision(db, '改方案和散步之间，我选了散步。')
    run = JudgmentRepository(db).start_run(owner_id='pensieve', revision_id=revision['id'],
                                           capture_mode='freeform', recipe_version=RECIPE)
    worker = JobWorker(db)
    register_processing(worker, db)
    job_id = db.find_job('judgment_stage', f"{run['id']}:extract")['id']
    lease = db.lease_job(job_id, 'tester', stage_keys=((RECIPE, 'extract'),))
    stage, _validate = worker.stage_handlers[(RECIPE, 'extract')]
    return stage, lease


def test_extract_rejects_malformed_provider_shapes(db, monkeypatch):
    stage, lease = _extract_stage(db, monkeypatch)

    def fake(payload):
        return lambda *a, **kw: payload

    # 空 choices / 缺 message 内容 / content 非字符串：修复前分别是 IndexError/KeyError/TypeError
    for bad in ({'choices': []}, {'choices': [{'finish_reason': 'stop', 'message': {}}]},
                {'choices': [{'finish_reason': 'stop', 'message': {'content': 5}}]}):
        monkeypatch.setattr('server.judgments.processing.complete', fake(bad))
        with pytest.raises(ValueError):
            stage(lease, None)


def test_extract_still_accepts_valid_response(db, monkeypatch):
    stage, lease = _extract_stage(db, monkeypatch)
    value = {'episodes': [{'quote': '改方案和散步之间', 'options': ['散步', '改方案'], 'observed': None, 'observed_quote': None}]}
    monkeypatch.setattr('server.judgments.processing.complete',
                        lambda *a, **kw: {'choices': [{'message': {'content': json.dumps(value)}}]})
    result = stage(lease, None)
    assert result['episodes'][0]['quote'] == '改方案和散步之间'


# ———————— judgments/compiler.py ————————


def _seed_compile(db, raw):
    revision = _seed_revision(db, raw)
    run = JudgmentRepository(db).start_run(owner_id='pensieve', revision_id=revision['id'],
                                           capture_mode='freeform', recipe_version=RECIPE)
    return revision, db.find_job('judgment_stage', f"{run['id']}:extract")


def test_compile_skips_only_episode_with_unmapped_evidence(db):
    raw = '今天散步还是改方案？晚上跑步还是游泳？'
    revision, job = _seed_compile(db, raw)
    _remap(db, revision, [(0, 9)])  # 只映射第一个事件
    value = {'episodes': [
        {'quote': '今天散步还是改方案', 'options': ['散步', '改方案'], 'observed': None, 'observed_quote': None},
        {'quote': '晚上跑步还是游泳', 'options': ['跑步', '游泳'], 'observed': None, 'observed_quote': None},
    ]}
    result = compile_cases(db, job, value)
    # 修复前：第二个事件的 evidence ValueError 中断整个编译
    assert len(result['cases']) == 1
    assert result['cases'][0]['field_evidence']['episode'][0]['quote'] == '今天散步还是改方案'
    assert '事件证据跨越未映射原文区域，需本人核对' in result['unknowns']


def test_compile_identity_distinguishes_observed_choices(db):
    raw = '今天散步还是改方案？'
    revision, job = _seed_compile(db, raw)
    _remap(db, revision, [(0, 9)])
    episode = {'quote': '今天散步还是改方案', 'options': ['散步', '改方案'], 'observed_quote': None}
    value = {'episodes': [dict(episode, observed='散步'), dict(episode, observed='改方案')]}
    result = compile_cases(db, job, value)
    # 修复前：observed 不参与去重，第二个事件被静默丢弃
    assert len(result['cases']) == 2
    assert len({c['case_id'] for c in result['cases']}) == 2


def test_compile_rejects_options_containing_each_other(db):
    raw = '今晚只散步。'
    revision, job = _seed_compile(db, raw)
    _remap(db, revision, [(0, 5)])
    value = {'episodes': [{'quote': '今晚只散步', 'options': ['散步', '步'], 'observed': None, 'observed_quote': None}]}
    result = compile_cases(db, job, value)
    # 修复前：子串选项通过校验，产生互相重叠的证据区间
    assert result['cases'] == []
    assert '选项互相包含导致边界歧义，暂不生成选择题' in result['unknowns']


def test_compile_missing_revision_or_run_raises_clear_error(db):
    with pytest.raises(ValueError, match='来源修订不存在'):
        compile_cases(db, {'input_ref': 'missing-rev', 'run_id': 'missing-run', 'owner_id': 'pensieve'}, {'episodes': []})
    revision = _seed_revision(db, '今天很累。')
    with pytest.raises(ValueError, match='处理运行不存在'):
        compile_cases(db, {'input_ref': revision['id'], 'run_id': 'missing-run', 'owner_id': 'pensieve'}, {'episodes': []})


# ———————— judgments/schema.py ————————


def test_case_rejects_cutoff_before_observed_event(example):
    example['occurred_at'] = '2026-09-28T21:00:00+08:00'
    example['information_cutoff'] = '2026-09-28T20:00:00+08:00'
    with pytest.raises(ValidationError):
        JudgmentCase.model_validate(example)
    example['information_cutoff'] = '2026-09-28T22:00:00+08:00'
    JudgmentCase.model_validate(example)


def test_case_rejects_unknown_or_empty_evidence_fields(example):
    example['field_evidence']['mystery'] = [dict(example['field_evidence']['outcome'][0])]
    with pytest.raises(ValidationError):
        JudgmentCase.model_validate(example)
    del example['field_evidence']['mystery']
    valid_ref = dict(example['field_evidence']['outcome'][0])
    example['field_evidence']['outcome'] = []
    with pytest.raises(ValidationError):
        JudgmentCase.model_validate(example)
    example['field_evidence']['outcome'] = [valid_ref]
    example['field_evidence']['context.goal'] = [valid_ref]
    JudgmentCase.model_validate(example)  # 已知前缀键仍合法


# ———————— judgments/repository.py ————————


def test_map_segment_rejects_reused_id_within_same_revision(db):
    revision = _seed_revision(db, 'abcXabc')
    repo = JudgmentRepository(db)
    _remap(db, revision, [(0, 3)])
    seg = repo.map_segment(owner_id='pensieve', revision_id=revision['id'], start=0, end=3)
    # 同一修订、不重叠范围复用同一段落 ID：修复前泄漏 sqlite3.IntegrityError
    with pytest.raises(SchemaError):
        repo.map_segment(owner_id='pensieve', revision_id=revision['id'], start=4, end=7, segment_id=seg)


def test_restore_validation_requires_matching_diary(db):
    raw = json.loads((FIXTURES / 'source.json').read_text())['raw_text']
    revision = _seed_revision(db, raw)
    other_diary = db.insert_diary('2026-09-29', '另一篇日记')
    repo = JudgmentRepository(db)
    _remap(db, revision, [(0, len(raw))])
    segment = repo.map_segment(owner_id='pensieve', revision_id=revision['id'], start=0, end=len(raw))
    run = repo.create_run(owner_id='pensieve', revision_id=revision['id'], capture_mode='freeform', recipe_version='test/1')
    case = json.loads((FIXTURES / 'native-choice.json').read_text())
    case.update(owner_id='pensieve', label=None, status='needs_review')
    for refs in case['field_evidence'].values():
        for ref in refs:
            ref.update(revision_id=revision['id'], segment_id=segment)
    repo.save_case(case, owner_id='pensieve', run_id=run['id'], expected_version=0)
    validate_stored_cases(db)  # 正常数据可校验
    # 段落被篡改归属到另一日记后，恢复校验必须失败（修复前 join 不校验日记一致性）
    with db._lock:
        db._conn.execute('UPDATE source_segments SET diary_id=? WHERE id=?', (other_diary['id'], segment))
        db._commit()
    with pytest.raises(SchemaError):
        validate_stored_cases(db)


# ———————— memory/adapter.py ————————


def _approved_item(db, item_id, text):
    db.upsert_dataset_item({"id": item_id, "logical_id": item_id, "item_version": 1, "kind": "fact",
        "payload": {"statement": text}, "display_text": text, "status": "approved", "memory_eligible": True})


def test_recall_owner_filter_applies_before_limit(db):
    _approved_item(db, 'mine', '安静角落')
    adapter = SQLiteMemoryAdapter(db)
    memory_id = adapter.write(item_id='mine', item_version=1, text='安静角落', metadata={'kind': 'fact', 'owner_id': 'me'})
    # 200+ 条更晚创建的他人噪声行：修复前 LIMIT 200 先截断，目标行被挤掉
    with db._lock:
        for i in range(205):
            db._conn.execute(
                'INSERT INTO memory_index(memory_id,item_id,item_version,text,metadata_json,created_at) VALUES (?,?,?,?,?,?)',
                (f'noise-{i}', f'noise-{i}', 1, '无关内容', json.dumps({'kind': 'fact', 'owner_id': 'other'}), '2099-01-01T00:00:00+00:00'))
        db._commit()
    results = adapter.recall('安静', filters={'owner_id': 'me'})
    assert [r.memory_id for r in results] == [memory_id]


def test_recall_skips_malformed_rows(db):
    _approved_item(db, 'good', '安静角落')
    adapter = SQLiteMemoryAdapter(db)
    adapter.write(item_id='good', item_version=1, text='安静角落', metadata={'kind': 'fact'})
    with db._lock:
        db._conn.execute(
            "INSERT INTO memory_index(memory_id,item_id,item_version,text,metadata_json,created_at)"
            " VALUES ('bad','x',1,'安静角落','not-json','2026-01-01T00:00:00+00:00')")
        db._commit()
    # 修复前：坏行 json.loads 抛 JSONDecodeError，整个召回失败
    assert [r.item_id for r in adapter.recall('安静')] == ['good']


class _StubAdapter(MemoryAdapter):
    def __init__(self):
        self.calls = []

    def write(self, *, item_id, item_version, text, metadata):
        self.calls.append(dict(item_id=item_id, item_version=item_version, text=text, metadata=metadata))
        return f'mem-{item_id}-v{item_version}'

    def reconcile(self, item_id, item_version):
        return None

    def recall(self, query, *, limit=5, filters=None):
        return []

    def forget(self, item_id, item_version):
        return True


def test_sync_handler_fallback_keeps_owner_metadata_and_payload_text(db):
    db.upsert_dataset_item({"id": 'item-fb', "logical_id": 'l-fb', "item_version": 3, "kind": 'preference',
        "payload": {"topic": "环境"}, "display_text": None, "status": "approved", "memory_eligible": True,
        "statement_type": "explicit_statement", "source": {"diary_id": "d1"}})
    adapter = _StubAdapter()
    result = memory_sync_handler(db, adapter)({'input_ref': 'item-fb'})
    assert result['result_ref'] == 'mem-item-fb-v3'
    call = adapter.calls[0]
    assert call['text'] == json.dumps({'topic': '环境'}, ensure_ascii=False)  # display_text 为空回退 payload
    assert call['metadata'] == {'kind': 'preference', 'owner_id': 'pensieve', 'logical_id': 'l-fb',
                                'statement_type': 'explicit_statement', 'source': {'diary_id': 'd1'}}


# ———————— pensieve/container.py 与 modules.py ————————


def test_container_detects_resolution_cycles():
    container = ServiceContainer()
    container.register('a', lambda c: c.resolve('b'))
    container.register('b', lambda c: c.resolve('a'))
    with pytest.raises(ValueError, match='循环依赖'):
        container.resolve('a')
    container.register('self', lambda c: c.resolve('self'))
    with pytest.raises(ValueError, match='循环依赖'):
        container.resolve('self')


def test_attach_modules_validates_services_before_mutating():
    app, _ = build_app([PensieveModule(name='base')], title='t', version='0')
    container = ServiceContainer()
    container.register('db', lambda _c: 1)
    with pytest.raises(ValueError, match='冲突'):
        attach_modules(app, container, [PensieveModule(name='p', services={'db': lambda _c: 2})])
    fresh = ServiceContainer()
    with pytest.raises(ValueError, match='多个模块提供'):
        attach_modules(app, fresh, [PensieveModule(name='m1', services={'svc': lambda _c: 1}),
                                    PensieveModule(name='m2', services={'svc': lambda _c: 2})])
    assert not fresh.has('svc')  # 校验失败时不留下半挂载状态


def test_attach_modules_merges_plugin_names():
    app, container = build_app([PensieveModule(name='base')], title='t', version='0')
    assert attach_modules(app, container, [PensieveModule(name='p1')]) == ['p1']
    assert attach_modules(app, container, [PensieveModule(name='p2')]) == ['p2']
    assert app.state.plugin_names == ['p1', 'p2']  # 修复前第二次挂载覆盖第一次


def test_service_dep_runs_on_event_loop():
    # 容器约定单进程事件循环内使用，依赖必须是 async，避免线程池并发创建单例
    assert inspect.iscoroutinefunction(service_dep('db'))


def test_build_app_rejects_reserved_service_name():
    module = PensieveModule(name='evil', services={'config': lambda _c: {}})
    with pytest.raises(ValueError, match='保留名称'):
        build_app([module], title='t', version='0')
