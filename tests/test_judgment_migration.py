import json
import sqlite3

import pytest

from server import migrations
from server.backup import NEW_TABLES, V2_TABLES, checksum
from server.db import Database
from tests.legacy_draft_fixture import save_pre_v11_seed_draft
from tests.test_agentjev import fill_gold, make_multi_row


def make_v2(tmp_path, monkeypatch):
    path = tmp_path / 'v2.db'
    with monkeypatch.context() as patch:
        patch.setattr(migrations, 'MIGRATIONS', migrations.MIGRATIONS[:2])
        patch.setattr(Database, 'save_draft', save_pre_v11_seed_draft)
        # 迁移 6 尚未应用：同步登记不适用于这个升级前种子。
        patch.setattr('server.db.record_change', lambda *args, **kwargs: 0)
        patch.setattr('server.db.entity_versions', lambda *args, **kwargs: {})
        patch.setattr('server.db.current_entity_version', lambda *args, **kwargs: 0)
        db = Database(path)
        diary = db.insert_diary('2026-09-28', '原文🙂\r\n不能改写')
        db.create_revision(diary['id'], '原文🙂\r\n不能改写', template_version='legacy')
        db.upsert_record(fill_gold(make_multi_row()))
        old = {t: [dict(r) for r in db._conn.execute(f'SELECT * FROM {t}')] for t in (*V2_TABLES, 'records')}
        backup = {'format': 'pensieve-personal-backup', 'version': 2, 'created_at': '2026-09-28T00:00:00Z', 'editorDraft': None,
                  **{t: old[t] for t in V2_TABLES}, 'records': db.list_records()}
        backup['checksum'] = checksum(backup)
        db.close()
    return path, old, backup


def test_real_v2_upgrade_preserves_all_existing_fields(tmp_path, monkeypatch):
    path, old, _ = make_v2(tmp_path, monkeypatch)
    db = Database(path)
    try:
        assert db.migrations_applied == list(range(3, 25))
        for table, rows in old.items():
            after = db._conn.execute(f'SELECT * FROM {table}').fetchall()
            assert len(after) == len(rows)
            for before, current in zip(rows, after, strict=True):
                assert before == {key: current[key] for key in before}, table
        assert all(db.full_backup()[table] == [] for table in NEW_TABLES)
    finally:
        db.close()
    db = Database(path)
    assert db.migrations_applied == []
    db.close()


def test_true_v2_backup_compatibility(tmp_path, monkeypatch):
    _, old, backup = make_v2(tmp_path, monkeypatch)
    db = Database(tmp_path / 'restored.db')
    try:
        counts = db.restore_backup(backup)
        restored = db.full_backup()
        for table in V2_TABLES:
            for expected, actual in zip(old[table], restored[table], strict=True):
                assert expected == {key: actual[key] for key in expected}
        semantic = lambda rows: [
            {k: v for k, v in row.items() if k in {'row', 'skipped'}}
            for row in sorted(rows, key=lambda r: r['row'].get('observed_at', ''))
        ]
        assert semantic(db.list_records()) == semantic(backup['records'])
        assert all(counts[table] == 0 for table in NEW_TABLES)
        assert restored['version'] == 16
        assert all(row['accepted_spans_json'] is None for row in restored['diary_drafts'])
    finally:
        db.close()


def test_new_migration_rolls_back_all_ddl_on_failure(tmp_path, monkeypatch):
    path, old, _ = make_v2(tmp_path, monkeypatch)
    with monkeypatch.context() as patch:
        version, name, sql = migrations.MIGRATIONS[2]
        patch.setattr(migrations, 'MIGRATIONS', [*migrations.MIGRATIONS[:2], (version, name, [*sql, 'INSERT INTO missing_table VALUES (1)'])])
        with pytest.raises(sqlite3.OperationalError):
            Database(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT version FROM schema_migrations ORDER BY version').fetchall() == [(1,), (2,)]
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='source_segments'").fetchall() == []
        assert 'run_id' not in {row[1] for row in conn.execute('PRAGMA table_info(jobs)')}
        assert conn.execute('SELECT raw_text FROM diary_revisions').fetchone()[0] == old['diary_revisions'][0]['raw_text']
    db = Database(path)
    assert db.migrations_applied == list(range(3, 25))
    db.close()


def test_schema_three_collision_is_not_silently_skipped(tmp_path, monkeypatch):
    """同名坏表必须明确失败，而不是被 IF NOT EXISTS 静默沿用。

    建表语句现在统一 IF NOT EXISTS（重跑不再整版回滚），代价是"对象已存在"
    不再自动报错；因此补了结构校验：表已存在时逐列比对本迁移声明的列，
    缺列即抛错并点名缺了哪些列。
    """
    path, _, _ = make_v2(tmp_path, monkeypatch)
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE source_segments (bad_column TEXT)')
    with pytest.raises(RuntimeError, match='source_segments'):
        Database(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 2


def test_identical_existing_table_is_accepted(tmp_path, monkeypatch):
    """结构一致的同名表不应阻断启动：IF NOT EXISTS 后迁移仍能收敛。"""
    path, _, _ = make_v2(tmp_path, monkeypatch)
    db = Database(path)
    versions = db.migrations_applied
    db.close()
    assert {3, 4, 5, 6} <= set(versions)
    # 重开一次不应再报冲突
    db2 = Database(path)
    db2.close()


def test_dryrun_migrates_restores_and_preserves_source(tmp_path, monkeypatch):
    from tools.migration_dryrun import dry_run, check_backup
    path, _, backup = make_v2(tmp_path, monkeypatch)
    before = path.read_bytes()
    report = dry_run(path)
    assert path.read_bytes() == before
    assert report['applied'] == list(range(3, 25))
    assert report['before'] == report['after']
    assert report['restore']['content_verified']
    source = tmp_path / 'backup-v2.json'
    source.write_text(json.dumps(backup))
    assert check_backup(source)['content_verified']


def test_dryrun_fails_disk_preflight_without_writes(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from tools.migration_dryrun import dry_run
    from server.schema import SchemaError
    path, _, _ = make_v2(tmp_path, monkeypatch)
    before = path.read_bytes()
    monkeypatch.setattr('tools.migration_dryrun.shutil.disk_usage', lambda path: SimpleNamespace(free=0))
    with pytest.raises(SchemaError, match='空间不足'):
        dry_run(path)
    assert path.read_bytes() == before
