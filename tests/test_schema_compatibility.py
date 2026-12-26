from contextlib import closing
import sqlite3

import pytest

from server import migrations
from server.db import Database
from server.migrations import SchemaCompatibilityError, run_migrations
from server.sync.schema import MIGRATION_13_STATEMENTS


FUTURE_VERSION = migrations.MIGRATIONS[-1][0] + 1


@pytest.mark.parametrize('versions', [[FUTURE_VERSION], list(range(1, FUTURE_VERSION + 1)), [2], [1, 3]])
@pytest.mark.parametrize('entry', ['database', 'migrations'])
def test_unsupported_schema_is_rejected_without_writes(tmp_path, versions, entry):
    path = tmp_path / 'future.db'
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY)')
        conn.executemany('INSERT INTO schema_migrations VALUES (?)', [(v,) for v in versions])
    before = path.read_bytes()
    with pytest.raises(SchemaCompatibilityError):
        if entry == 'database':
            Database(path)
        else:
            with sqlite3.connect(path) as conn:
                run_migrations(conn)
    assert path.read_bytes() == before


def test_supported_database_reopens_without_migration(tmp_path):
    path = tmp_path / 'current.db'
    db = Database(path)
    assert db.migrations_applied == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30]
    db.close()
    db = Database(path)
    assert db.migrations_applied == []
    db.close()


def test_case_dependency_index_upgrade_preserves_rows_and_rolls_back_failure(tmp_path, monkeypatch):
    from collections import Counter
    from server import migrations
    from tests.test_mobile_sync_write_coverage import make_case

    path = tmp_path / 'v11.db'
    queries = [
        'SELECT * FROM judgment_dependencies WHERE case_id=? AND case_version=?',
        'SELECT revision_id, run_id FROM judgment_dependencies WHERE case_id=? AND case_version=?',
    ]
    from server import backup as backup_module
    with monkeypatch.context() as patch:
        patch.setattr(migrations, 'MIGRATIONS', migrations.MIGRATIONS[:11])
        # 冻结在迁移 11 的库没有收件箱表（迁移 17 才引入）；这里模拟
        # 11 时代程序的备份形状：v8，表集不含收件箱两张表。
        patch.setattr(backup_module, 'TABLES', backup_module.V7_TABLES)
        patch.setattr(backup_module, 'VERSION', 8)
        old = Database(path)
        try:
            diary = old.insert_diary('2026-10-18', '合成升级记录')
            case = make_case(old, diary['id'])['case']
            params = (case['case_id'], case['case_version'])
            before = old.full_backup()
            assert before['version'] == 8
            expected = [Counter(tuple(row) for row in old._conn.execute(sql, params)) for sql in queries]
            for sql in queries:
                plan = [row[3] for row in old._conn.execute('EXPLAIN QUERY PLAN ' + sql, params)]
                assert 'SCAN judgment_dependencies' in plan
        finally:
            old.close()
    with monkeypatch.context() as patch:
        version, name, statements = migrations.MIGRATIONS[11]
        assert version == 12
        patch.setattr(migrations, 'MIGRATIONS', [*migrations.MIGRATIONS[:11],
                      (version, name, [*statements, 'INSERT INTO missing_index_probe VALUES (1)'])])
        with closing(sqlite3.connect(path)) as conn:
            with pytest.raises(sqlite3.OperationalError, match='missing_index_probe'):
                migrations.run_migrations(conn)
            assert conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 11
            assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='idx_dependency_case_version'").fetchone()
    upgraded = Database(path)
    try:
        assert upgraded.migrations_applied == [12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30]
        after = upgraded.full_backup()
        assert after['version'] == 19
        for table in backup_module.V7_TABLES:
            assert after[table] == before[table], table
        assert all(after[table] == [] for table in backup_module.INBOX_TABLES)
        index = next(row for row in upgraded._conn.execute("PRAGMA index_list('judgment_dependencies')")
                     if row['name'] == 'idx_dependency_case_version')
        assert index['partial'] == 0 and index['unique'] == 0
        assert [row['name'] for row in upgraded._conn.execute("PRAGMA index_info('idx_dependency_case_version')")] == ['case_id', 'case_version']
        for sql, rows in zip(queries, expected, strict=True):
            assert Counter(tuple(row) for row in upgraded._conn.execute(sql, params)) == rows
            plan = [row[3] for row in upgraded._conn.execute('EXPLAIN QUERY PLAN ' + sql, params)]
            assert any('SEARCH judgment_dependencies USING INDEX idx_dependency_case_version' in step for step in plan)
        assert migrations.run_migrations(upgraded._conn) == []
        assert upgraded._conn.execute('PRAGMA foreign_key_check').fetchall() == []
    finally:
        upgraded.close()


def _make_v12_receipt_database(tmp_path, monkeypatch, name="receipts-v12.db"):
    """真实迁移 1–12 的库 + 旧回执行（committed_seq 为 NULL 或 ≥1）。"""
    from server.sync.repository import SyncRepository

    path = tmp_path / name
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:12])
        db = Database(path)
        try:
            db.insert_diary("2026-10-19", "合成回执迁移记录")
            meta = SyncRepository(db).metadata()
            for op_id, seq in (("op-m13-null", None), ("op-m13-five", 5)):
                db._conn.execute(
                    "INSERT INTO sync_operation_receipts("
                    " op_id, owner_id, request_hash, state, result_json, entity_type,"
                    " entity_id, entity_version, committed_seq, epoch, applied,"
                    " created_at, updated_at"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (op_id, meta["owner_id"], "a" * 64, "rejected", "{}", None, None,
                     None, seq, meta["epoch"], 0, meta["created_at"], meta["created_at"]),
                )
            db._commit()
        finally:
            db.close()
    return path


def test_receipt_seq_floor_migration_preserves_rows_index_and_backup(tmp_path, monkeypatch):
    path = _make_v12_receipt_database(tmp_path, monkeypatch)
    with sqlite3.connect(path) as conn:
        before = conn.execute(
            "SELECT op_id, committed_seq FROM sync_operation_receipts ORDER BY op_id"
        ).fetchall()
        assert before == [("op-m13-five", 5), ("op-m13-null", None)]

    db = Database(path)
    try:
        assert db.migrations_applied == [13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30]
        rows = db._conn.execute(
            "SELECT op_id, committed_seq FROM sync_operation_receipts ORDER BY op_id"
        ).fetchall()
        assert [tuple(row) for row in rows] == before, "迁移不得丢行或改值"
        ddl = db._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='sync_operation_receipts'"
        ).fetchone()[0]
        assert "committed_seq >= 0" in ddl
        indexes = {row["name"] for row in db._conn.execute("PRAGMA index_list('sync_operation_receipts')")}
        assert "idx_sync_receipts_entity" in indexes
        assert not db._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='sync_operation_receipts_v13'"
        ).fetchone()
        # 无写去重证明可以落 0；负值仍被拒绝。
        db._conn.execute(
            "UPDATE sync_operation_receipts SET committed_seq=0 WHERE op_id='op-m13-null'"
        )
        db._commit()
        assert db._conn.execute(
            "SELECT committed_seq FROM sync_operation_receipts WHERE op_id='op-m13-null'"
        ).fetchone()[0] == 0
        with pytest.raises(sqlite3.IntegrityError):
            db._conn.execute(
                "UPDATE sync_operation_receipts SET committed_seq=-1 WHERE op_id='op-m13-five'"
            )
        db._conn.rollback()
        assert db._conn.execute(
            "SELECT committed_seq FROM sync_operation_receipts WHERE op_id='op-m13-five'"
        ).fetchone()[0] == 5
        backup = db.full_backup()
        assert backup["version"] == 19
    finally:
        db.close()

    restored = Database(tmp_path / "receipts-restored.db")
    try:
        restored.restore_backup(backup)
        assert [tuple(row) for row in restored._conn.execute(
            "SELECT op_id, committed_seq FROM sync_operation_receipts ORDER BY op_id"
        )] == [("op-m13-five", 5), ("op-m13-null", 0)]
    finally:
        restored.close()
    # 已应用 13 的库重开不再迁移。
    reopened = Database(path)
    try:
        assert reopened.migrations_applied == []
    finally:
        reopened.close()


def test_receipt_seq_floor_migration_interruption_rolls_back(tmp_path, monkeypatch):
    path = _make_v12_receipt_database(tmp_path, monkeypatch, name="receipts-interrupted.db")
    with sqlite3.connect(path) as conn:
        before = conn.execute(
            "SELECT op_id, committed_seq FROM sync_operation_receipts ORDER BY op_id"
        ).fetchall()
        conn.execute("BEGIN")
        try:
            for sql in MIGRATION_13_STATEMENTS:
                conn.execute(sql)
        finally:
            conn.rollback()
        ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='sync_operation_receipts'"
        ).fetchone()[0]
        assert "committed_seq >= 0" not in ddl, "中断的迁移必须整体回滚到旧约束"
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='sync_operation_receipts_v13'"
        ).fetchone()
        assert conn.execute(
            "SELECT op_id, committed_seq FROM sync_operation_receipts ORDER BY op_id"
        ).fetchall() == before
    db = Database(path)
    try:
        assert 13 in db.migrations_applied
        assert "committed_seq >= 0" in db._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='sync_operation_receipts'"
        ).fetchone()[0]
    finally:
        db.close()


def test_schema_12_program_rejects_schema_13_without_writes(tmp_path, monkeypatch):
    path = tmp_path / "new-receipts.db"
    db = Database(path)
    db.close()
    before = path.read_bytes()
    monkeypatch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:12])
    with pytest.raises(SchemaCompatibilityError):
        Database(path)
    assert path.read_bytes() == before
