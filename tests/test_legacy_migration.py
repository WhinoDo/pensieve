"""旧日记迁移：revision 1 + 草稿 + legacy 标记（§18.2）。"""

from __future__ import annotations

from server.db import Database


def test_migrate_creates_revision_and_draft(tmp_path):
    db = Database(tmp_path / "legacy.db")
    # 直接插旧日记（无 revision）
    with db._lock:
        db._conn.execute(
            "INSERT INTO diaries(id, diary_date, content, created_at, updated_at) VALUES (?,?,?,?,?)",
            ("d1", "2026-09-20", "老日记内容，没有模板。", "2026-09-20T00:00:00Z", "2026-09-20T00:00:00Z"),
        )
        db._conn.execute(
            "INSERT INTO diaries(id, diary_date, content, created_at, updated_at) VALUES (?,?,?,?,?)",
            ("d2", "2026-09-21", "另一篇老日记。", "2026-09-21T00:00:00Z", "2026-09-21T00:00:00Z"),
        )
        db._conn.commit()

    result = db.migrate_legacy_diaries()
    assert result["migrated"] == 2
    assert result["skipped"] == 0

    revs1 = db.list_revisions("d1")
    assert len(revs1) == 1
    assert revs1[0]["template_version"] == "legacy_unstructured"
    assert revs1[0]["template_date"] == "2026-09-20"

    draft = db.get_draft("d1")
    assert draft is not None
    assert "老日记" in draft["body"]
    db.close()


def test_migrate_idempotent(tmp_path):
    db = Database(tmp_path / "legacy2.db")
    with db._lock:
        db._conn.execute(
            "INSERT INTO diaries(id, diary_date, content, created_at, updated_at) VALUES (?,?,?,?,?)",
            ("d1", "2026-09-20", "内容", "2026-09-20T00:00:00Z", "2026-09-20T00:00:00Z"),
        )
        db._conn.commit()
    first = db.migrate_legacy_diaries()
    assert first["migrated"] == 1
    second = db.migrate_legacy_diaries()
    assert second["migrated"] == 0
    assert second["skipped"] == 1
    # 仍只有一个 revision
    assert len(db.list_revisions("d1")) == 1
    db.close()


def test_migrate_skips_empty_content(tmp_path):
    db = Database(tmp_path / "legacy3.db")
    with db._lock:
        db._conn.execute(
            "INSERT INTO diaries(id, diary_date, content, created_at, updated_at) VALUES (?,?,?,?,?)",
            ("d1", "2026-09-20", "", "2026-09-20T00:00:00Z", "2026-09-20T00:00:00Z"),
        )
        db._conn.commit()
    result = db.migrate_legacy_diaries()
    assert result["migrated"] == 0
    assert result["skipped"] == 1
    db.close()


def test_migrate_preserves_original_content(tmp_path):
    db = Database(tmp_path / "legacy4.db")
    original = "今天开会，有点累。决定先休息。"
    with db._lock:
        db._conn.execute(
            "INSERT INTO diaries(id, diary_date, content, created_at, updated_at) VALUES (?,?,?,?,?)",
            ("d1", "2026-09-20", original, "2026-09-20T00:00:00Z", "2026-09-20T00:00:00Z"),
        )
        db._conn.commit()
    db.migrate_legacy_diaries()
    revs = db.list_revisions("d1")
    # 内容哈希与原文一致
    rev = db.get_revision(revs[0]["id"])
    assert rev["raw_text"] == original
    db.close()
