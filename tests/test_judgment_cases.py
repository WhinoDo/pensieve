"""A storage journey: versions -> split conflict -> restore -> withdrawal/purge."""
import copy
import json
import sqlite3
from pathlib import Path

import pytest

from server.backup import CASE_TABLES, checksum
from server.db import Database
from server.judgments.repository import JudgmentRepository
from server.schema import SchemaError
from tests.legacy_draft_fixture import save_pre_v11_seed_draft


def test_case_storage_journey(tmp_path):
    db = Database(tmp_path / 'source.db')
    target = Database(tmp_path / 'target.db')
    try:
        raw = json.loads(Path('tests/fixtures/judgment/source.json').read_text())['raw_text']
        diary = db.insert_diary('2026-09-28', raw)
        revision = db.create_revision(diary['id'], raw, template_version='test')
        repo = JudgmentRepository(db)
        segment = repo.map_segment(owner_id='pensieve', revision_id=revision['id'], start=0, end=len(raw))
        run = repo.create_run(owner_id='pensieve', revision_id=revision['id'], capture_mode='freeform', recipe_version='test/1')
        case = json.loads(Path('tests/fixtures/judgment/native-choice.json').read_text())
        case.update(owner_id='pensieve', label=None, status='needs_review')
        for refs in case['field_evidence'].values():
            for ref in refs:
                ref.update(revision_id=revision['id'], segment_id=segment)
        first = repo.save_case(case, owner_id='pensieve', run_id=run['id'], expected_version=0)
        assert first['case']['label'] is None
        assert repo.get_case(case['case_id'], owner_id='other') is None
        bad = copy.deepcopy(case)
        bad['field_evidence']['context.energy'][0]['quote'] = '错误引用'
        bad['case_version'] = 2
        with pytest.raises(SchemaError):
            repo.save_case(bad, owner_id='pensieve', run_id=run['id'], expected_version=1)
        assert repo.get_case(case['case_id'], owner_id='pensieve') == first
        case['case_version'] = 2
        repo.save_case(case, owner_id='pensieve', run_id=run['id'], expected_version=1)
        assert repo.get_case(case['case_id'], owner_id='pensieve', version=1) == first
        labeled = json.loads(Path('tests/fixtures/judgment/native-choice.json').read_text())
        labeled.update(owner_id='pensieve', case_version=3)
        with pytest.raises(SchemaError, match='本人审核'):
            repo.save_case(labeled, owner_id='pensieve', run_id=run['id'], expected_version=2)
        with pytest.raises(SchemaError, match='case_version_conflict'):
            repo.save_case(case, owner_id='pensieve', run_id=run['id'], expected_version=1)
        args = dict(owner_id='pensieve', lineage_group_id=case['lineage_group_id'], protocol_version='groups/1')
        assert repo.assign_partition(**args, partition='train')['status'] == 'assigned'
        conflict = repo.assign_partition(**args, partition='test')
        assert (conflict['partition'], conflict['status']) == ('train', 'conflict')
        assert repo.assign_partition(**args, partition='train')['status'] == 'conflict'
        db.create_revision(diary['id'], raw + '\n无关的追加。', template_version='test')
        assert repo.get_case(case['case_id'], owner_id='pensieve')['source_state'] == 'current'
        assert not db.source_is_current(revision['id'])
        backup = db.full_backup()
        assert backup['version'] == 16
        for mutate in [
            lambda b: b['judgment_dependencies'].pop(),
            lambda b: b['judgment_case_versions'][0].update(content_hash='0' * 64),
            lambda b: b['judgment_case_versions'][0].update(owner_id='other'),
            lambda b: b['judgment_dependencies'][0].update(run_id='missing'),
        ]:
            broken = copy.deepcopy(backup)
            mutate(broken)
            broken['checksum'] = checksum({k: v for k, v in broken.items() if k != 'checksum'})
            before = target.path.read_bytes()
            with pytest.raises((SchemaError, sqlite3.IntegrityError)):
                target.restore_backup(broken)
            assert target.path.read_bytes() == before
        target.restore_backup(backup)
        for table in db.BACKUP_TABLES:
            assert target.full_backup()[table] == backup[table]
        # Existing source lifecycle must not leave new case payloads eligible/readable after deletion.
        db.mark_source_stale(diary_id=diary['id'])
        assert repo.get_case(case['case_id'], owner_id='pensieve')['source_state'] == 'stale'
        assert repo.get_case(case['case_id'], owner_id='pensieve', version=1)['case'] == first['case']
        db.purge_source(diary['id'], content_only=True)
        after = db.full_backup()
        assert after['judgment_case_versions'] == after['judgment_dependencies'] == []
        assert after['dataset_split_assignments'][0]['status'] == 'conflict'
        assert raw not in json.dumps(after, ensure_ascii=False)
        assert db._conn.execute('PRAGMA foreign_key_check').fetchall() == []
    finally:
        db.close()
        target.close()


def test_v3_upgrade_and_restore(tmp_path, monkeypatch):
    from server import migrations
    import server.db as db_module
    from tests.test_judgment_storage import seed
    from tools.migration_dryrun import dry_run

    class _NoopJournal:
        """旧 schema 种子数据：同步表在迁移 6 才存在，不参与本测试。"""

        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return None

        def record(self, **kwargs):
            return 0

    path = tmp_path / 'v3.db'
    with monkeypatch.context() as patch:
        patch.setattr(migrations, 'MIGRATIONS', migrations.MIGRATIONS[:3])
        patch.setattr(Database, 'save_draft', save_pre_v11_seed_draft)
        patch.setattr(db_module, 'record_change', lambda *args, **kwargs: 0)
        # 变更组唯一构造入口是 shared_journal（db.py 不再直接 new SyncJournal）
        patch.setattr(db_module, 'shared_journal', lambda *args, **kwargs: _NoopJournal())
        patch.setattr(db_module, 'entity_versions', lambda *args, **kwargs: {})
        patch.setattr(db_module, 'current_entity_version', lambda *args, **kwargs: 0)
        db = Database(path)
        seed(db)
        # Actual schema-v3 raw rows; the old envelope has no case collections.
        from server.backup import V3_TABLES
        backup = {'format': 'pensieve-personal-backup', 'version': 3, 'schema_version': 3,
                  'created_at': '2026-09-28T00:00:00Z', 'editorDraft': None,
                  **{t: [dict(r) for r in db._conn.execute(f'SELECT * FROM {t}')] for t in V3_TABLES}}
        backup['checksum'] = checksum(backup)
        db.close()
    # Failure after new tables exist must roll back both DDL and the version marker.
    with monkeypatch.context() as patch:
        version, name, sql = migrations.MIGRATIONS[3]
        patch.setattr(migrations, 'MIGRATIONS', [*migrations.MIGRATIONS[:3], (version, name, [*sql, 'INSERT INTO missing VALUES (1)'])])
        with pytest.raises(sqlite3.OperationalError):
            Database(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 3
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='judgment_case_versions'").fetchone()
    report = dry_run(path)
    assert report['applied'] == list(range(4, 26)) and report['before'] == report['after']
    assert report['restore']['content_verified']
    target = Database(tmp_path / 'restored.db')
    try:
        target.restore_backup(backup)
        after = target.full_backup()
        for table in V3_TABLES:
            for old, restored in zip(backup[table], after[table], strict=True):
                added = {'accepted_spans_json'} if table == 'diary_drafts' else set()
                assert set(restored) == set(old) | added, table
                assert old == {key: restored[key] for key in old}, table
        assert all(row['accepted_spans_json'] is None for row in after['diary_drafts'])
        assert all(after[t] == [] for t in CASE_TABLES)
    finally:
        target.close()
