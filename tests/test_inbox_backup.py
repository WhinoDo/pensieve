"""Inbox migration and backup recovery preserve original text and batch history."""
import copy
import hashlib
import sqlite3

import pytest

from server import migrations
from server.backup import INBOX_TABLES, V5_TABLES, checksum
from server.db import Database
from server.schema import SchemaError
from tests.legacy_draft_fixture import save_pre_v11_seed_draft


def seed_inbox(db):
    with db.transaction():
        db._conn.executemany("INSERT INTO import_batches VALUES (?,?,?,?)", [
            ("batch-active", "2026-10-20T00:00:00Z", 2, None),
            ("batch-undone", "2026-10-19T00:00:00Z", 1, "2026-10-19T01:00:00Z"),
        ])
        for identifier, title, content, kind, source_path in [
            ("doc-file", "原始笔记", "原文🙂\r\n保留换行和末尾空格  ", "file", "笔记/原始记录.md"),
            ("doc-paste", "粘贴记录", "从剪贴板粘贴的原始内容。", "paste", "摘录/浏览器.txt"),
        ]:
            db._conn.execute("INSERT INTO inbox_documents VALUES (?,?,?,?,?,?,?,?,?)", (
                identifier, "batch-active", title, content, hashlib.sha256(content.encode()).hexdigest(),
                kind, source_path, "2026-10-18T09:30:00+08:00", "2026-10-20T00:00:00Z",
            ))


@pytest.fixture
def inbox_backup(tmp_path):
    db = Database(tmp_path / "source.db")
    try:
        db.insert_diary("2026-10-20", "独立日记，不与收件箱合并。")
        seed_inbox(db)
        return db.full_backup()
    finally:
        db.close()


def sign(backup):
    backup["checksum"] = checksum({key: value for key, value in backup.items() if key != "checksum"})
    return backup


def test_inbox_v9_roundtrip_preserves_original_bytes_metadata_and_undone_batches(tmp_path, inbox_backup):
    assert inbox_backup["version"] == inbox_backup["schema_version"] == 19
    restored = Database(tmp_path / "restored.db")
    try:
        counts = restored.restore_backup(inbox_backup)
        assert counts["import_batches"] == 2
        assert counts["inbox_documents"] == 2
        after = restored.full_backup()
        for table in restored.BACKUP_TABLES:
            assert after[table] == inbox_backup[table]
        assert after["inbox_documents"][0]["content"] == "原文🙂\r\n保留换行和末尾空格  "
        with pytest.raises(SchemaError, match="空数据库"):
            restored.restore_backup(inbox_backup)
    finally:
        restored.close()


@pytest.mark.parametrize("mutation", [
    lambda b: b.pop("inbox_documents"),
    lambda b: b["inbox_documents"][0].update(content_hash="0" * 64),
    lambda b: b["inbox_documents"][0].update(content="被改写的原文"),
    lambda b: b["inbox_documents"][0].update(batch_id="missing"),
    lambda b: b["inbox_documents"][0].update(id=None),
    lambda b: b["inbox_documents"][0].update(title=""),
    lambda b: b["inbox_documents"][0].update(source_kind="remote"),
    lambda b: b["inbox_documents"][0].update(source_path=None),
    lambda b: b["inbox_documents"][0].update(source_modified_at="2026-10-18T09:30:00"),
    lambda b: b["inbox_documents"][0].update(created_at="2026-02-30T00:00:00Z"),
    lambda b: b["import_batches"][0].update(document_count=3),
    lambda b: b["import_batches"][0].update(document_count=0),
    lambda b: b["import_batches"][0].update(undone_at="2026-10-20T01:00:00Z"),
    lambda b: b["import_batches"][1].update(undone_at=None),
    lambda b: b["import_batches"][1].update(undone_at="2026-10-18T23:00:00Z"),
    lambda b: b["import_batches"][1].update(created_at="not-a-date"),
    lambda b: b["import_batches"][1].update(id=""),
    lambda b: b["inbox_documents"][1].update(
        content=b["inbox_documents"][0]["content"], content_hash=b["inbox_documents"][0]["content_hash"]),
])
def test_damaged_inbox_backup_is_rejected_before_target_changes(tmp_path, inbox_backup, mutation):
    damaged = copy.deepcopy(inbox_backup)
    mutation(damaged)
    sign(damaged)
    target = Database(tmp_path / "target.db")
    try:
        before = target.path.read_bytes()
        with pytest.raises((SchemaError, sqlite3.IntegrityError)):
            target.restore_backup(damaged)
        assert target.path.read_bytes() == before
        assert all(target.full_backup()[table] == [] for table in target.BACKUP_TABLES)
    finally:
        target.close()


@pytest.mark.parametrize("unsafe_path", ["/private/secret.md", "../secret.md", "notes/../secret.md",
                                         "C:/secret.md", r"C:\secret.md", "notes//secret.md", r"notes\secret.md"])
def test_restore_rejects_unsafe_inbox_source_paths(tmp_path, inbox_backup, unsafe_path):
    inbox_backup["inbox_documents"][0]["source_path"] = unsafe_path
    sign(inbox_backup)
    target = Database(tmp_path / "target.db")
    try:
        with pytest.raises(SchemaError):
            target.restore_backup(inbox_backup)
        assert target.full_backup()["inbox_documents"] == []
    finally:
        target.close()


def make_v5(path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:5])
        # 迁移 6 尚未应用：同步登记不适用于这个升级前种子（对齐 t17 侧做法）。
        patch.setattr(Database, "save_draft", save_pre_v11_seed_draft)
        patch.setattr("server.db.record_change", lambda *args, **kwargs: 0)
        patch.setattr("server.db.entity_versions", lambda *args, **kwargs: {})
        patch.setattr("server.db.current_entity_version", lambda *args, **kwargs: 0)
        db = Database(path)
        try:
            diary = db.insert_diary("2026-10-19", "旧版日记🙂\r\n必须原样保留。")
            db.create_revision(diary["id"], diary["content"], template_version="legacy")
            return sign({
                "format": "pensieve-personal-backup", "version": 5, "schema_version": 5,
                "created_at": "2026-10-20T00:00:00Z", "editorDraft": None,
                **{table: [dict(row) for row in db._conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
                   for table in V5_TABLES},
            })
        finally:
            db.close()


def test_v5_migration_and_restore_preserve_existing_rows_with_empty_inbox(tmp_path, monkeypatch):
    path = tmp_path / "v5.db"
    old = make_v5(path, monkeypatch)
    upgraded = Database(path)
    restored = Database(tmp_path / "restored.db")
    try:
        assert upgraded.migrations_applied == [6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30]
        counts = restored.restore_backup(old)
        for database in (upgraded, restored):
            after = database.full_backup()
            for table in V5_TABLES:
                if table == 'diary_drafts':
                    # v8 起草稿行带来源列；旧包按 NULL 默认读为 []，不猜区间。
                    for old_row, new_row in zip(old[table], after[table], strict=True):
                        assert set(new_row) == set(old_row) | {'accepted_spans_json'}
                        assert old_row == {key: new_row[key] for key in old_row}
                else:
                    assert after[table] == old[table]
            assert all(after[table] == [] for table in INBOX_TABLES)
        assert all(counts[table] == 0 for table in INBOX_TABLES)
        assert upgraded._conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        upgraded.close()
        restored.close()
    reopened = Database(path)
    assert reopened.migrations_applied == []
    reopened.close()


def test_inbox_migration_rolls_back_ddl_on_failure_and_v5_cannot_write_v6(tmp_path, monkeypatch):
    path = tmp_path / "v5.db"
    old = make_v5(path, monkeypatch)
    with monkeypatch.context() as patch:
        version, name, statements = migrations.MIGRATIONS[16]
        patch.setattr(migrations, "MIGRATIONS", [*migrations.MIGRATIONS[:16],
                      (version, name, [*statements, "INSERT INTO nonexistent VALUES (1)"])])
        with pytest.raises(sqlite3.OperationalError):
            Database(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 16
        assert connection.execute("SELECT name FROM sqlite_master WHERE name IN ('import_batches','inbox_documents')").fetchall() == []
        assert connection.execute("SELECT content FROM diaries").fetchone()[0] == old["diaries"][0]["content"]
    upgraded = Database(path)
    assert upgraded.migrations_applied == [17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30]
    upgraded.close()
    before = path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:5])
        with pytest.raises(migrations.SchemaCompatibilityError):
            Database(path)
    assert path.read_bytes() == before


def test_inbox_history_alone_prevents_restoring_over_existing_data(tmp_path, inbox_backup):
    target = Database(tmp_path / "target.db")
    try:
        with target.transaction():
            target._conn.execute("INSERT INTO import_batches VALUES (?,?,?,?)",
                                 ("old-batch", "2026-10-19T00:00:00Z", 1, "2026-10-19T01:00:00Z"))
        with pytest.raises(SchemaError, match="空数据库"):
            target.restore_backup(inbox_backup)
        assert len(target.full_backup()["import_batches"]) == 1
        assert target.full_backup()["inbox_documents"] == []
    finally:
        target.close()
