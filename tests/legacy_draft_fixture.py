"""Only construct the first draft in genuine pre-migration-11 test databases."""


def save_pre_v11_seed_draft(db, diary_id, body, *, device_id=None, accepted_spans=None):
    # The current writer requires migration 11; historical fixtures must retain old columns.
    assert accepted_spans is None
    columns = {row[1] for row in db._conn.execute("PRAGMA table_info(diary_drafts)")}
    assert "accepted_spans_json" not in columns
    assert db._conn.execute(
        "SELECT 1 FROM diary_drafts WHERE diary_id=?", (diary_id,)
    ).fetchone() is None
    updated_at = db._conn.execute(
        "SELECT updated_at FROM diaries WHERE id=?", (diary_id,)
    ).fetchone()[0]
    db._conn.execute(
        "INSERT INTO diary_drafts(diary_id, body, draft_version, device_id, updated_at)"
        " VALUES (?,?,1,?,?)",
        (diary_id, body, device_id, updated_at),
    )
    return dict(diary_id=diary_id, body=body, draft_version=1,
                device_id=device_id, updated_at=updated_at)
