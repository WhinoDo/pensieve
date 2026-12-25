"""T12：同步数据库、主体与能力底座的迁移/备份/协议测试。

覆盖验收 1–5：
1. 迁移 6 一次建齐 metadata/投影/变化/回执/registry/日期 generation/快照表与索引；
2. 每张新增表都在备份代码登记策略：持久表进入 v6 白名单，临时快照表运行时排除并清理；
3. 主体 owner 由服务器生成，server_id/epoch 在同一数据库正常重启后稳定；
4. capabilities 冻结 limits，features 只公告真实注册的移动写操作（T12 为空），
   与 T04 目标清单区分；客户端不能指定 owner；
5. v5 升级、新库、迁移失败整批回滚、未来 schema/契约版本拒写。

只用合成数据与临时数据库，不读 data/pensieve.db、真实日记、备份或导出数据。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker

from server import migrations
from server.backup import RUNTIME_TABLES, TABLES, V5_TABLES, V6_TABLES, VERSION, checksum
from server.db import Database
from server.main import create_app
from server.schema import SchemaError
from server.sync.repository import SyncProtocolError, SyncRepository
from server.sync.schema import (
    BACKUP_STRATEGIES,
    CONTRACT_OPERATION_TYPES,
    CONTRACT_VERSION,
    DEFAULT_OWNER,
    FEATURES,
    LIMITS,
    PERSISTENT_SYNC_TABLES,
    RUNTIME_SYNC_TABLES,
    SYNC_TABLES,
    SyncSchemaCompatibilityError,
)

from tests.legacy_draft_fixture import save_pre_v11_seed_draft

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = json.loads((ROOT / 'docs/contracts/android-sync-v1.openapi.json').read_text(encoding='utf-8'))
FIXTURES = json.loads((ROOT / 'tests/fixtures/android/sync-contract.json').read_text(encoding='utf-8'))
VALIDATOR = Draft202012Validator(CONTRACT, format_checker=FormatChecker())


def make_v5_database(tmp_path, monkeypatch, name='v5.db'):
    """用真实迁移 1–5 建库（不含迁移 6），模拟升级前数据库。"""
    path = tmp_path / name
    with monkeypatch.context() as patch:
        patch.setattr(migrations, 'MIGRATIONS', migrations.MIGRATIONS[:5])
        patch.setattr(Database, 'save_draft', save_pre_v11_seed_draft)
        # 迁移 6 尚未应用：同步登记不适用于这个升级前种子。
        patch.setattr('server.db.record_change', lambda *args, **kwargs: 0)
        patch.setattr('server.db.entity_versions', lambda *args, **kwargs: {})
        patch.setattr('server.db.current_entity_version', lambda *args, **kwargs: 0)
        db = Database(path)
        diary = db.insert_diary('2026-10-16', '合成原文：迁移前数据。')
        db.close()
    return path, diary['id']


def sync_tables(db):
    return {
        row[0]
        for row in db._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'sync_%'"
        )
    }


def test_new_database_creates_sync_foundation(tmp_path):
    db = Database(tmp_path / 'new.db')
    try:
        assert db.migrations_applied == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30]
        assert sync_tables(db) == set(SYNC_TABLES)
        indexes = {
            row[0]
            for row in db._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_sync_%'"
            )
        }
        assert len(indexes) >= 6
        # metadata 惰性生成：新库保持空，恢复才不会被服务端身份挡在空库检查外。
        assert db._conn.execute('SELECT count(*) FROM sync_metadata').fetchone()[0] == 0
    finally:
        db.close()


def test_v5_upgrade_applies_sync_migration_and_preserves_data(tmp_path, monkeypatch):
    path, diary_id = make_v5_database(tmp_path, monkeypatch)
    db = Database(path)
    try:
        assert db.migrations_applied == [6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30]
        assert db.get_diary(diary_id) is not None
        backup = db.full_backup()
        assert backup['version'] == VERSION == 19
        assert backup['schema_version'] == 19
        # 底座只建表，不背填历史业务数据。
        assert all(backup[table] == [] for table in PERSISTENT_SYNC_TABLES)
        assert all(table not in backup for table in RUNTIME_SYNC_TABLES)
    finally:
        db.close()


def test_migration_six_rolls_back_all_ddl_on_failure(tmp_path, monkeypatch):
    path, _ = make_v5_database(tmp_path, monkeypatch)
    with monkeypatch.context() as patch:
        version, name, sql = migrations.MIGRATIONS[5]
        patch.setattr(
            migrations,
            'MIGRATIONS',
            [*migrations.MIGRATIONS[:5], (version, name, [*sql, 'INSERT INTO missing_sync_table VALUES (1)'])],
        )
        with pytest.raises(sqlite3.OperationalError):
            Database(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT version FROM schema_migrations ORDER BY version').fetchall() == [
            (1,), (2,), (3,), (4,), (5,),
        ]
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='sync_metadata'").fetchall() == []
        assert conn.execute('SELECT count(*) FROM diaries').fetchone()[0] == 1
    db = Database(path)
    assert db.migrations_applied == [6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30]
    db.close()


def test_migration_gap_is_rejected_and_real_v6_history_only_adds_seven(tmp_path, monkeypatch):
    """缺洞历史保持硬护栏；真实 v6 历史重跑只补迁移 7。

    {1..5,7} 是“迁移 6 版本标记丢失”的缺洞历史：不能为了让它重跑而放宽
    连续性校验，必须显式拒绝并交给人工核对迁移/恢复状态。
    """
    gap = tmp_path / 'gap.db'
    db = Database(gap)
    db._conn.execute('DELETE FROM schema_migrations WHERE version = 6')
    db._conn.commit()
    db.close()
    with pytest.raises(migrations.SchemaCompatibilityError):
        Database(gap)

    # 真实 v6 历史（迁移 6 已应用）：重跑只追加 7、8，同步表结构收敛。
    path = tmp_path / 'v6-to-v7.db'
    with monkeypatch.context() as patch:
        patch.setattr(migrations, 'MIGRATIONS', migrations.MIGRATIONS[:6])
        patch.setattr('server.db.record_change', lambda *args, **kwargs: 0)
        patch.setattr('server.db.entity_versions', lambda *args, **kwargs: {})
        patch.setattr('server.db.current_entity_version', lambda *args, **kwargs: 0)
        db = Database(path)
        assert db.migrations_applied == [1, 2, 3, 4, 5, 6]
        db.close()
    db = Database(path)
    try:
        assert db.migrations_applied == [7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30]
        assert sync_tables(db) == set(SYNC_TABLES)
    finally:
        db.close()


def test_every_sync_table_has_a_backup_strategy():
    assert set(BACKUP_STRATEGIES) == set(SYNC_TABLES)
    assert set(PERSISTENT_SYNC_TABLES) | set(RUNTIME_SYNC_TABLES) == set(SYNC_TABLES)
    assert not set(PERSISTENT_SYNC_TABLES) & set(RUNTIME_SYNC_TABLES)
    assert {BACKUP_STRATEGIES[table] for table in SYNC_TABLES} == {'persistent', 'runtime'}
    # 持久表在 v6 白名单内；临时表只允许被运行时排除，不能进入备份。
    assert set(PERSISTENT_SYNC_TABLES) <= set(TABLES)
    assert set(RUNTIME_SYNC_TABLES) == set(RUNTIME_TABLES)
    assert not set(RUNTIME_SYNC_TABLES) & set(TABLES)


# v7 新增在旧 v6 表上的列：真实 v6 包按冻结形状校验，不能带这些列。
_V6_ABSENT_COLUMNS = {
    'sync_metadata': {'read_model_version', 'published_seq', 'cursor_floor', 'ready_at'},
    'sync_entity_registry': {'tombstone_json'},
    # 迁移 11 的草稿来源列不属于 v6 形状。
    'diary_drafts': {'accepted_spans_json'},
}


def _frozen_v6_rows(db):
    """把当前库投影成冻结迁移 6 的列形状（真实旧包兼容证据，不是 v7 自证）。"""
    rows = {}
    for table in V6_TABLES:
        columns = {row[1] for row in db._conn.execute(f'PRAGMA table_info("{table}")')}
        columns -= _V6_ABSENT_COLUMNS.get(table, set())
        ordered = [name for name in (row[1] for row in db._conn.execute(f'PRAGMA table_info("{table}")')) if name in columns]
        rows[table] = [
            {name: row[name] for name in ordered}
            for row in db._conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')
        ]
    return rows


def test_backup_v6_keeps_persistent_sync_state_and_excludes_runtime(tmp_path):
    source = Database(tmp_path / 'source.db')
    repo = SyncRepository(source)
    meta = repo.metadata()
    with source.transaction():
        source._conn.execute(
            "INSERT INTO sync_snapshots(snapshot_id, owner_id, high_water, status, created_at, expires_at)"
            " VALUES ('snap-1', ?, 0, 'open', '2026-10-16T00:00:00Z', '2026-10-16T00:30:00Z')",
            (meta['owner_id'],),
        )
        source._conn.execute(
            "INSERT INTO sync_snapshot_items(snapshot_id, position, entity_type, entity_id, entity_version, lifecycle)"
            " VALUES ('snap-1', 0, 'diary', 'd-1', 1, 'active')"
        )
    # 冻结 v6 包：只有 V6_TABLES、原列形状、schema_version=6；运行时快照/key 不进包。
    v6 = {
        'format': 'pensieve-personal-backup',
        'version': 6,
        'schema_version': 6,
        'created_at': '2026-10-16T00:00:00Z',
        'editorDraft': None,
        **_frozen_v6_rows(source),
    }
    v6['checksum'] = checksum(v6)
    current = source.full_backup()
    source.close()

    assert current['version'] == 19 and current['schema_version'] == 19
    assert current['sync_metadata'][0]['server_id'] == meta['server_id']
    assert set(current) - {'format', 'version', 'schema_version', 'created_at', 'editorDraft', 'checksum'} == set(TABLES)
    # v7 必须包含固定版本详情/来源索引；运行时快照与签名 key 不进备份。
    assert set(PERSISTENT_SYNC_TABLES) <= set(TABLES)
    assert set(V6_TABLES) < set(TABLES)
    assert all(table not in current for table in RUNTIME_SYNC_TABLES)
    assert all(table not in v6 for table in RUNTIME_SYNC_TABLES)

    target = Database(tmp_path / 'restored.db')
    try:
        # 目标上的陈旧运行时快照既不阻断空库检查，也不进入恢复结果。
        with target.transaction():
            target._conn.execute(
                "INSERT INTO sync_snapshots(snapshot_id, owner_id, high_water, status, created_at, expires_at)"
                " VALUES ('stale-snap', ?, 0, 'open', '2026-10-16T00:00:00Z', '2026-10-16T00:30:00Z')",
                (meta['owner_id'],),
            )
        counts = target.restore_backup(v6)
        assert counts['sync_metadata'] == 1
        stored = target._conn.execute(
            'SELECT server_id, read_model_version, published_seq, cursor_floor FROM sync_metadata WHERE id=1'
        ).fetchone()
        assert stored['server_id'] == meta['server_id']
        # 旧包没有 v7 读模型标记：显式补“需 bootstrap”默认值，不给旧版本伪造历史。
        assert (stored['read_model_version'], stored['published_seq'], stored['cursor_floor']) == (0, 0, 0)
        assert target._conn.execute('SELECT count(*) FROM sync_snapshots').fetchone()[0] == 0
        assert target._conn.execute('SELECT count(*) FROM sync_snapshot_items').fetchone()[0] == 0
        assert target._conn.execute('SELECT count(*) FROM sync_entity_details').fetchone()[0] == 0
        # 首次读请求建立基线；正常重启后 v7 包可往返。
        state = SyncRepository(target).ensure_read_model()
        assert state['ready'] is True
        assert target.full_backup()['sync_metadata'][0]['read_model_version'] == 1
    finally:
        target.close()


def _seed_real_case_and_answer(db: Database) -> dict:
    """真实业务入口构造 case + typed answer（不调用模型、不手写案例本体）。"""
    from server.judgments.repository import JudgmentRepository

    raw = json.loads((ROOT / 'tests/fixtures/judgment/source.json').read_text(encoding='utf-8'))['raw_text']
    diary = db.insert_diary('2026-09-28', raw)
    revision = db.create_revision(diary['id'], raw, template_version='test')
    repo = JudgmentRepository(db)
    segment = repo.map_segment(owner_id='pensieve', revision_id=revision['id'], start=0, end=len(raw))
    run = repo.create_run(
        owner_id='pensieve', revision_id=revision['id'], capture_mode='freeform',
        recipe_version='test/1',
    )
    case = json.loads((ROOT / 'tests/fixtures/judgment/native-choice.json').read_text(encoding='utf-8'))
    case.update(owner_id='pensieve', label=None, status='needs_review')
    for refs in case['field_evidence'].values():
        for ref in refs:
            ref.update(revision_id=revision['id'], segment_id=segment)
    repo.save_case(case, owner_id='pensieve', run_id=run['id'], expected_version=0)
    answer_payload = {
        'answer': {
            'action': 'select',
            'expected_case_version': case['case_version'],
            'question_id': case['question']['question_id'],
            'question_version': case['question']['question_version'],
            'options_version': case['question']['options_version'],
            'option_id': case['options'][0]['option_id'],
        }
    }
    now = db._conn.execute(
        'SELECT created_at FROM judgment_case_versions WHERE case_id=?', (case['case_id'],)
    ).fetchone()[0]
    db._conn.execute(
        'INSERT INTO judgment_answers VALUES (?,?,?,?,?,?)',
        ('ans-legal-1', case['case_id'], case['case_version'], 'pensieve',
         json.dumps(answer_payload, ensure_ascii=False), now),
    )
    db._conn.commit()
    return {'case': case, 'diary': diary, 'revision': revision}


def test_v7_backup_round_trips_real_case_and_typed_answer(tmp_path):
    """合法 case 的原生 payload 没有 entity_type：恢复/校验不能因此误拒。

    这是 d454 的阻断回归：统一 inner/outer type guard 让真实 JudgmentCase 详情
    在 ``full_backup``/``restore_backup`` 的 stage 校验就被拒绝。
    """
    db = Database(tmp_path / 'case-source.db')
    try:
        seeded = _seed_real_case_and_answer(db)
        SyncRepository(db).ensure_read_model()
        backup = db.full_backup()
        case_rows = [row for row in backup['sync_entity_details']
                     if row['entity_type'] == 'judgment_case']
        answer_rows = [row for row in backup['sync_entity_details']
                       if row['entity_type'] == 'judgment_answer']
        assert case_rows and 'entity_type' not in json.loads(case_rows[0]['detail_json'])
        assert answer_rows
    finally:
        db.close()

    target = Database(tmp_path / 'case-restored.db')
    try:
        target.restore_backup(backup)
        restored = [row for row in target.full_backup()['sync_entity_details']
                    if row['entity_type'] == 'judgment_case']
        assert restored
        value = json.loads(restored[0]['detail_json'])
        assert value['case_id'] == seeded['case']['case_id']
        assert value['case_version'] == seeded['case']['case_version']
    finally:
        target.close()


def test_backup_rejects_future_outer_version_and_non_integer_versions(tmp_path):
    """未来 outerV 与伪造的内部版本都必须以 SchemaError 拒绝，而不是放行/裸 TypeError。"""
    from server.sync.schema import canonical_json

    db = Database(tmp_path / 'tamper-source.db')
    try:
        diary = db.insert_diary('2026-10-17', '合成正文：版本反例。')
        db.save_draft(diary['id'], '合成草稿。')
        SyncRepository(db).ensure_read_model()
        backup = db.full_backup()
    finally:
        db.close()

    def with_detail(mutate):
        bundle = json.loads(json.dumps(backup))
        for row in bundle['sync_entity_details']:
            if row['entity_type'] == 'draft':
                mutate(row)
                data = row['detail_json'].encode('utf-8')
                row['detail_bytes'] = len(data)
                row['detail_hash'] = hashlib.sha256(data).hexdigest()
                break
        else:  # pragma: no cover - 夹具必须有 draft 详情
            raise AssertionError('缺少 draft 详情')
        # 重签总 checksum 必须排除 checksum 自身，否则在总校验值就先失败，
        # 根本到不了要验证的版本 guard。
        bundle['checksum'] = checksum(
            {key: value for key, value in bundle.items() if key != 'checksum'}
        )
        return bundle

    target = Database(tmp_path / 'tamper-target.db')
    try:
        draft_registry = next(
            row for row in backup['sync_entity_registry']
            if row['entity_type'] == 'draft'
        )
        future_version = int(draft_registry['entity_version']) + 1
        future = with_detail(lambda row: row.update(entity_version=future_version))
        with pytest.raises(SchemaError):
            target.restore_backup(future)

        def set_version(value):
            def mutate(row):
                detail = json.loads(row['detail_json'])
                detail['draft_version'] = value
                row['detail_json'] = canonical_json(detail)
            return mutate

        for bad in (None, True, '1', 1.5, [1]):
            with pytest.raises(SchemaError):
                target.restore_backup(with_detail(set_version(bad)))
    finally:
        target.close()


def test_backup_still_rejects_unregistered_tables(tmp_path):
    db = Database(tmp_path / 'unknown.db')
    try:
        with db.transaction():
            db._conn.execute('CREATE TABLE sync_unregistered (id TEXT)')
        with pytest.raises(SchemaError, match='未纳入'):
            db.full_backup()
    finally:
        db.close()


def test_v5_backup_restores_into_v6_with_empty_sync_state(tmp_path, monkeypatch):
    path, diary_id = make_v5_database(tmp_path, monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(migrations, 'MIGRATIONS', migrations.MIGRATIONS[:5])
        db = Database(path)
        rows = {
            table: [dict(row) for row in db._conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
            for table in V5_TABLES
        }
        backup = {
            'format': 'pensieve-personal-backup',
            'version': 5,
            'schema_version': 5,
            'created_at': '2026-10-16T00:00:00Z',
            'editorDraft': None,
            **rows,
        }
        backup['checksum'] = checksum(backup)
        db.close()

    target = Database(tmp_path / 'restored.db')
    try:
        counts = target.restore_backup(backup)
        assert target.get_diary(diary_id) is not None
        assert target.full_backup()['version'] == 19
        assert target.get_draft(diary_id)['accepted_spans'] == []
        assert target._conn.execute(
            'SELECT accepted_spans_json FROM diary_drafts WHERE diary_id=?', (diary_id,)
        ).fetchone()[0] is None
        for table in PERSISTENT_SYNC_TABLES:
            assert counts[table] == 0
            assert target._conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0] == 0
    finally:
        target.close()


def test_subject_is_server_generated_and_stable_across_restart(tmp_path):
    path = tmp_path / 'subject.db'
    db = Database(path)
    first = SyncRepository(db).capabilities()
    assert first['owner_id'] == DEFAULT_OWNER == 'pensieve'
    assert first['contract_version'] == CONTRACT_VERSION
    assert first['server_id'] and first['epoch']
    db.close()

    db = Database(path)
    try:
        second = SyncRepository(db).capabilities()
        assert second == first, '同一数据库正常重启后 server_id/epoch/owner 必须稳定'
        stored = db._conn.execute('SELECT * FROM sync_metadata WHERE id = 1').fetchone()
        assert (stored['server_id'], stored['epoch'], stored['owner_id']) == (
            first['server_id'], first['epoch'], first['owner_id'],
        )
    finally:
        db.close()


def test_protocol_version_and_epoch_mismatch_are_rejected(tmp_path):
    db = Database(tmp_path / 'protocol.db')
    try:
        repo = SyncRepository(db)
        meta = repo.metadata()
        repo.assert_contract_version(CONTRACT_VERSION)
        repo.assert_epoch(meta['epoch'])
        with pytest.raises(SyncProtocolError) as wrong_version:
            repo.assert_contract_version('pensieve-mobile-sync/2')
        assert wrong_version.value.code == 'invalid_request'
        assert wrong_version.value.retryable is False
        with pytest.raises(SyncProtocolError) as wrong_epoch:
            repo.assert_epoch('ep-not-this-database')
        assert wrong_epoch.value.code == 'epoch_changed'
        assert wrong_epoch.value.current_state == meta['epoch']
        assert wrong_epoch.value.as_error()['current_state'] == meta['epoch']
    finally:
        db.close()


def test_unsupported_stored_contract_version_is_rejected(tmp_path):
    db = Database(tmp_path / 'future-sync.db')
    try:
        with db.transaction():
            db._conn.execute(
                "INSERT INTO sync_metadata(id, contract_version, server_id, owner_id, epoch, created_at, updated_at)"
                " VALUES (1, 'pensieve-mobile-sync/9', 'srv-x', 'pensieve', 'ep-x',"
                " '2026-10-16T00:00:00Z', '2026-10-16T00:00:00Z')"
            )
        with pytest.raises(SyncSchemaCompatibilityError):
            SyncRepository(db).capabilities()
    finally:
        db.close()


def test_live_capabilities_match_frozen_contract(tmp_path):
    db = Database(tmp_path / 'contract.db')
    try:
        live = SyncRepository(db).capabilities()
    finally:
        db.close()
    errors = list(VALIDATOR.evolve(schema={'$ref': '#/components/schemas/CapabilitiesResponse'}).iter_errors(live))
    assert not errors, '\n'.join(error.message for error in errors)
    example = FIXTURES['cases']['capabilities']['response']
    assert live['contract_version'] == FIXTURES['contract_version'] == CONTRACT_VERSION
    assert live['limits'] == example['limits'] == LIMITS
    # 本批公告真实接入的 save_draft、capture、judgment_answer、judgment_review、
    # question_answer、candidate_review、item_supersede、item_revoke、
    # diary_withdraw、diary_purge 与 dataset_export_create（两域）。
    assert live['features'] == list(FEATURES) == [
        'save_draft', 'capture', 'judgment_answer', 'judgment_review',
        'question_answer', 'candidate_review', 'item_supersede', 'item_revoke',
        'diary_withdraw', 'diary_purge', 'dataset_export_create']
    # T04 fixture 保留完整目标集合（与 Operation.type 枚举一致），不受本阶段影响。
    assert set(example['features']) == set(CONTRACT_OPERATION_TYPES)


def test_capabilities_endpoint_requires_session_and_never_accepts_client_owner(tmp_path):
    app = create_app(db_path=tmp_path / 'api.db', auth_password='pw')
    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.get('/api/mobile-sync/capabilities').status_code == 401
        assert client.post('/api/login', json={'password': 'pw'}).status_code == 200
        # 客户端传入 owner 不生效：owner 一律来自服务端主体。
        res = client.get('/api/mobile-sync/capabilities', params={'owner_id': 'someone-else'})
        assert res.status_code == 200
        body = res.json()
        assert body['owner_id'] == 'pensieve'
        assert body['contract_version'] == CONTRACT_VERSION
        assert body['limits'] == LIMITS
        # 只公告真实接入的十一个写入口（11 类目标全部接入），不把 T04 目标清单照抄。
        assert body['features'] == list(FEATURES) == [
            'save_draft', 'capture', 'judgment_answer', 'judgment_review',
            'question_answer', 'candidate_review', 'item_supersede', 'item_revoke',
            'diary_withdraw', 'diary_purge', 'dataset_export_create']


def test_capabilities_advertise_only_registered_operation_entry(tmp_path):
    """F2 回归：公告 features 必须与真实注册的操作写入口一致，不照抄目标清单。"""
    app = create_app(db_path=tmp_path / 'routes.db', auth_password='pw')
    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post('/api/login', json={'password': 'pw'}).status_code == 200
        body = client.get('/api/mobile-sync/capabilities').json()
    registered = set(app.openapi()['paths'])
    # features 公告的是操作类型；以生成 spec 的实际注册面为准（FastAPI 0.141 的
    # app.routes 只暴露 _IncludedRouter 包装，不能用来判定路由是否存在）。
    # T13/T14 的快照/变化路由不属于 features；T15 的 POST operations 已真实注册，
    # 公告集合必须与 FEATURES 一致，且只包含有真实执行分支的类型。
    assert '/api/mobile-sync/capabilities' in registered, '生成 spec 必须包含真实注册的 capabilities 路由'
    assert '/api/mobile-sync/operations' in registered, 'POST operations 已接入，生产 spec 必须包含它'
    assert body['features'] == list(FEATURES) == [
        'save_draft', 'capture', 'judgment_answer', 'judgment_review',
        'question_answer', 'candidate_review', 'item_supersede', 'item_revoke',
        'diary_withdraw', 'diary_purge', 'dataset_export_create']
    assert set(body['features']) <= set(CONTRACT_OPERATION_TYPES)


def test_capabilities_concurrent_reads_are_stable(tmp_path):
    """F1 回归：并发首访/读取 metadata 不得在共享连接上间歇失败。"""
    db = Database(tmp_path / 'concurrent.db')
    try:
        repo = SyncRepository(db)
        barrier = threading.Barrier(8)
        results: list[dict] = []
        errors: list[str] = []

        def worker():
            try:
                barrier.wait(timeout=10)
                for _ in range(80):
                    results.append(repo.capabilities())
            except BaseException as exc:  # 收集线程内任何失败用于断言
                errors.append(repr(exc))

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert not errors, errors[:5]
        assert len(results) == 640
        assert len({(item['server_id'], item['epoch']) for item in results}) == 1
    finally:
        db.close()


def test_capabilities_endpoint_concurrent_requests(tmp_path):
    """F1 回归（HTTP 层）：8 路并发 capabilities 不应再出现 500。"""
    app = create_app(db_path=tmp_path / 'api-concurrent.db', auth_password='pw')
    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post('/api/login', json={'password': 'pw'}).status_code == 200
        statuses: list[int] = []
        errors: list[str] = []

        def worker():
            try:
                for _ in range(20):
                    statuses.append(client.get('/api/mobile-sync/capabilities').status_code)
            except BaseException as exc:  # 收集线程内任何失败用于断言
                errors.append(repr(exc))

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert not errors, errors[:5]
    assert len(statuses) == 160
    assert set(statuses) == {200}, sorted(set(statuses))


def test_server_contract_resource_is_the_frozen_document():
    """生产声明资源必须与冻结文档逐字节一致，不能手维护第二套语义。"""
    frozen = (ROOT / 'docs/contracts/android-sync-v1.openapi.json').read_bytes()
    shipped = (ROOT / 'server/contracts/android-sync-v1.openapi.json').read_bytes()
    assert shipped == frozen


def test_live_openapi_declares_typed_sync_contract(tmp_path):
    """实际 FastAPI 声明必须引用冻结 schema，而不是宽字典/默认 HTTPValidationError。

    这是生产声明检查（不启动监听/worker/模型），与冻结文档的 fixture 校验互补：
    后者证明契约严格，前者证明 live 生成源确实消费同一 schema 图。
    """
    app = create_app(db_path=tmp_path / 'typed-openapi.db', auth_password='pw')
    try:
        document = app.openapi()
    finally:
        app.state.db.close()

    schemas = document['components']['schemas']
    for name in (
        'CapabilitiesResponse', 'SnapshotCreateRequest', 'SnapshotCreateResponse',
        'SnapshotPage', 'SnapshotCompleteResponse', 'ChangesPage', 'DetailChunk',
        'MobileSyncError',
    ):
        assert name in schemas, f'live OpenAPI 缺少冻结组件 {name}'

    base = '/api/mobile-sync'
    # 创建请求必须是严格三字段，而不是 body: dict 的宽字典。
    create = document['paths'][f'{base}/snapshots']['post']
    body_schema = create['requestBody']['content']['application/json']['schema']
    assert body_schema['$ref'].endswith('/SnapshotCreateRequest')
    request = schemas['SnapshotCreateRequest']
    assert set(request['required']) == {'contract_version', 'epoch', 'reason'}
    assert request['additionalProperties'] is False

    create_response = create['responses']['201']['content']['application/json']['schema']
    assert create_response['$ref'].endswith('/SnapshotCreateResponse')
    page_response = document['paths'][f'{base}/snapshots/{{snapshot_id}}']['get'][
        'responses'
    ]['200']['content']['application/json']['schema']
    assert page_response['$ref'].endswith('/SnapshotPage')
    complete_response = document['paths'][
        f'{base}/snapshots/{{snapshot_id}}/complete'
    ]['post']['responses']['200']['content']['application/json']['schema']
    assert complete_response['$ref'].endswith('/SnapshotCompleteResponse')
    changes_response = document['paths'][f'{base}/changes']['get']['responses']['200'][
        'content'
    ]['application/json']['schema']
    assert changes_response['$ref'].endswith('/ChangesPage')
    detail_response = document['paths'][f'{base}/details/{{ref}}']['get']['responses'][
        '200'
    ]['content']['application/json']['schema']
    assert detail_response['$ref'].endswith('/DetailChunk')

    chunk = schemas['DetailChunk']['properties']
    assert chunk['total_hash']['type'] == 'string'
    assert chunk['page_index']['type'] == 'integer'
    assert chunk['entity_type']['$ref'].endswith('/EntityType')

    # 所有真实请求级错误都走顶层 MobileSyncError，不是 {"detail": ...} 或默认
    # HTTPValidationError。
    error_ref = {'$ref': '#/components/responses/MobileSyncError'}
    for path in (
        f'{base}/capabilities', f'{base}/snapshots',
        f'{base}/snapshots/{{snapshot_id}}',
        f'{base}/snapshots/{{snapshot_id}}/complete',
        f'{base}/changes', f'{base}/details/{{ref}}',
    ):
        item = document['paths'][path]
        for method, operation in item.items():
            if not isinstance(operation, dict):
                continue
            for code, response in operation['responses'].items():
                if code.startswith('2'):
                    continue
                # FastAPI 会给冻结的 response ref 旁附框架自带 description；
                # 允许这一个元数据键，但不能出现 content/HTTPValidationError 等
                # 第二套错误 schema。
                assert response.get('$ref') == error_ref['$ref'], (path, code, response)
                assert set(response) <= {'$ref', 'description'}, (path, code, response)

    # T15 操作提交已真实注册：生产声明必须包含 POST，并复用同一冻结 schema 图。
    operations = document['paths'][f'{base}/operations']
    assert set(operations) == {'post'}
    post = operations['post']
    body_schema = post['requestBody']['content']['application/json']['schema']
    assert body_schema['$ref'].endswith('/OperationsRequest')
    response_schema = post['responses']['200']['content']['application/json']['schema']
    assert response_schema['$ref'].endswith('/OperationsResponse')
    assert 'OperationsRequest' in schemas and 'OperationsResponse' in schemas


def _detail_value(db, ref):
    """按 DetailChunk 契约重建固定版本详情（bytes 模式），返回详情本体。"""
    import base64

    from server.sync import service

    page = service.read_detail(db, ref=ref, chunk=0)
    data = base64.b64decode(page["data_b64"])
    for index in range(1, page["page_count"]):
        more = service.read_detail(db, ref=ref, chunk=index)
        assert more["offset"] == len(data)
        data += base64.b64decode(more["data_b64"])
    assert hashlib.sha256(data).hexdigest() == page["total_hash"]
    return json.loads(data.decode("utf-8"))


def _real_v6_legacy_package(tmp_path, monkeypatch):
    """真实迁移 1–6 源库 + 真实业务写 + 冻结 v6 列形状的完整备份包。"""
    from server import dataset_service, personal

    path = tmp_path / "legacy-v6-source.db"
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:6])
        patch.setattr(Database, 'save_draft', save_pre_v11_seed_draft)
        # 只在这份历史源的构造期关闭当时尚不存在的同步登记/版本 seam；
        # 业务写入、validator、approve 都是真的。
        patch.setattr("server.db.record_change", lambda *args, **kwargs: 0)
        patch.setattr("server.db.entity_versions", lambda *args, **kwargs: {})
        patch.setattr("server.db.current_entity_version", lambda *args, **kwargs: 0)
        source = Database(path)
        try:
            assert source.migrations_applied == [1, 2, 3, 4, 5, 6]
            body = "安静的环境适合这份合成旧库记录。"
            diary = source.insert_diary("2026-10-17", body)
            revision = source.create_revision(diary["id"], body, template_version="freeform")
            candidate_id = "cand-legacy-bootstrap-ref"
            candidate_input = personal.validate_candidate(
                {
                    "id": candidate_id,
                    "kind": "preference",
                    "statement_type": "explicit_statement",
                    "payload": {"topic": "环境", "preferred": "安静"},
                    "evidence": [{"quote": "安静", "span": [0, 2]}],
                    "review_status": "proposed",
                }
            )
            assert len(source.insert_candidates(revision["id"], [candidate_input])) == 1
            candidate = next(c for c in source.list_candidates() if c["id"] == candidate_id)
            item = dataset_service.approve(source, candidate)
            personal.validate_dataset_item(item)
            SyncRepository(source).metadata()
            package = {
                "format": "pensieve-personal-backup",
                "version": 6,
                "schema_version": 6,
                "created_at": "2026-10-17T00:00:00Z",
                "editorDraft": None,
                **_frozen_v6_rows(source),
            }
            package["checksum"] = checksum(package)
            assert len(package["sync_metadata"]) == 1
            return package, {
                "diary": diary["id"],
                "revision": revision["id"],
                "candidate": candidate_id,
                "item": item["id"],
                "body": body,
            }
        finally:
            source.close()


def test_legacy_v6_bootstrap_registers_current_candidate_nested_item_ref(
    tmp_path, monkeypatch
):
    """首次 bootstrap 发布的 accepted candidate.item_ref 必须在同一事务登记边。

    回归 T14 真实失败：旧 v6 包真实恢复后首次 ``ensure_read_model`` 生成 accepted
    候选并发布 ``item_ref``，但 baseline 只 ``store_capture``、不走 journal 的
    ``store_nested_detail_refs``；同 item 合法显示更新 + 真实日志淘汰后，当前
    候选仍在发布的旧 ref 变成不可读（``DetailUnavailable``）。
    """
    from server import personal
    from server.backup import validate_references
    from server.sync import details as detail_store, retention

    package, ids = _real_v6_legacy_package(tmp_path, monkeypatch)
    target = Database(tmp_path / "legacy-v6-restored.db")
    try:
        counts = target.restore_backup(package)
        # 恢复 guard / 领域校验失败属于夹具错误，不能当成产品反例成功。
        assert counts["candidates"] == 1 and counts["dataset_items"] == 1
        validate_references(target)
        assert target.get_revision(ids["revision"])["raw_text"] == ids["body"]
        assert target.get_diary(ids["diary"])["content"] == ids["body"]
        assert detail_store.nested_refs_ready(target._conn) is True, (
            "恢复事务必须重建引用索引并写下初始化完成标记"
        )

        model = SyncRepository(target).ensure_read_model()
        assert model["ready"] is True
        projection_row = target._conn.execute(
            "SELECT entity_version, projection_json FROM sync_projection"
            " WHERE owner_id='pensieve' AND entity_type='candidate' AND entity_id=?",
            (ids["candidate"],),
        ).fetchone()
        assert projection_row is not None
        old_candidate_v = int(projection_row["entity_version"])
        old_projection = json.loads(projection_row["projection_json"])
        assert old_projection["state"] == "accepted"
        old_ref = old_projection["item_ref"]
        assert detail_store.parse_detail_ref(old_ref)[:2] == ("personal_item", ids["item"])
        old_value = _detail_value(target, old_ref)
        # 关键断言：bootstrap 生成的 release 边必须真实存在（不是读时兜底）。
        assert target._conn.execute(
            "SELECT COUNT(*) FROM sync_detail_refs WHERE owner_id='pensieve'"
            " AND source_type='candidate' AND source_id=? AND source_version=?",
            (ids["candidate"], old_candidate_v),
        ).fetchone()[0] == 1

        item = next(x for x in target.list_dataset_items() if x["id"] == ids["item"])
        updated = personal.validate_dataset_item(
            {**item, "display_text": "合成旧库条目显示修订：仍偏好安静"}
        )
        target.upsert_dataset_item(updated)
        item_row = target._conn.execute(
            "SELECT entity_version FROM sync_projection WHERE owner_id='pensieve'"
            " AND entity_type='personal_item' AND entity_id=?",
            (ids["item"],),
        ).fetchone()
        new_ref = detail_store.make_detail_ref(
            "personal_item", ids["item"], int(item_row["entity_version"])
        )
        new_value = _detail_value(target, new_ref)
        assert new_ref != old_ref and new_value["display_text"] == updated["display_text"]

        result = retention.sweep(
            target, now=datetime.now(timezone.utc) + timedelta(days=91)
        )
        assert result["changes"] > 0
        assert target._conn.execute("SELECT COUNT(*) FROM sync_changes").fetchone()[0] == 0

        # 当前候选仍发布的旧 ref 必须读出准确旧内容（不重绑 latest）。
        assert _detail_value(target, old_ref) == old_value
        assert _detail_value(target, new_ref) == new_value
        assert _detail_value(
            target,
            detail_store.make_detail_ref("candidate", ids["candidate"], old_candidate_v),
        )
    finally:
        target.close()
