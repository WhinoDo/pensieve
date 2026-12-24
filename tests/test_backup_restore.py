"""完整备份与恢复演练：备份 → 重建库 → 数量与内容对账。"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from server.db import Database
from server.main import create_app

SAMPLE = """【开头】
日期：2026-09-28
一句话：测试备份。

【状态】
精力：好
心情：平静

【内容】
今天做了一次备份恢复演练。
"""


def test_full_backup_and_restore(tmp_path):
    # 1. 写入数据
    db = Database(tmp_path / "source.db")
    diary = db.insert_diary("2026-09-28", SAMPLE)
    revision = db.create_revision(
        diary["id"], SAMPLE, template_version="diary-template/1", template_date="2026-09-28"
    )
    db.save_draft(diary["id"], SAMPLE + "\n补充")
    db.create_job("extract", f"{revision['id']}:extract-v1", input_ref=revision["id"])
    db.insert_candidates(
        revision["id"],
        [
            {
                "id": "cand-1",
                "kind": "fact",
                "payload": {"statement": "今天做了备份演练"},
                "display_text": "今天做了备份演练",
                "statement_type": "observed_action",
                "evidence": [{"block": "内容", "quote": "备份恢复演练"}],
                "review_status": "proposed",
            }
        ],
    )
    db.upsert_dataset_item(
        {
            "id": "item-1",
            "logical_id": "fact-1",
            "item_version": 1,
            "kind": "fact",
            "payload": {"statement": "已确认事实"},
            "display_text": "已确认事实",
            "status": "approved",
            "source": {"diary_id": diary["id"], "revision_id": revision["id"]},
            "content_hash": "h1",
        }
    )

    # 2. 备份
    backup = db.full_backup()
    assert backup["version"] == 19
    assert len(backup["diaries"]) == 1
    assert len(backup["diary_revisions"]) == 1
    assert len(backup["diary_drafts"]) == 1
    assert len(backup["jobs"]) == 1
    assert len(backup["candidates"]) == 1
    assert len(backup["dataset_items"]) == 1
    source_hash = revision["body_hash"]
    db.close()

    # 3. 恢复到新库
    db2 = Database(tmp_path / "restored.db")
    counts = db2.restore_backup(backup)
    for table in db2.BACKUP_TABLES:
        assert counts[table] == len(backup[table])
        assert db2.full_backup()[table] == backup[table]

    # 4. 对账
    restored_diary = db2.get_diary(diary["id"])
    assert restored_diary is not None
    assert restored_diary["diary_date"] == "2026-09-28"
    restored_revs = db2.list_revisions(diary["id"])
    assert len(restored_revs) == 1
    assert restored_revs[0]["body_hash"] == source_hash
    restored_draft = db2.get_draft(diary["id"])
    assert restored_draft is not None
    assert "补充" in restored_draft["body"]
    restored_items = db2.list_dataset_items()
    assert len(restored_items) == 1
    assert restored_items[0]["logical_id"] == "fact-1"
    db2.close()


def test_backup_api_includes_all_collections(tmp_path):
    app = create_app(db_path=tmp_path / "b.db", auth_password="pw")
    with TestClient(app) as c:
        c.post("/api/login", json={"password": "pw"})
        diary = c.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
        c.post(f"/api/diaries/{diary['id']}/submit", json={"body": SAMPLE, "expected_version": diary["draft"]["draft_version"]})
        res = c.get("/api/backup")
        payload = json.loads(res.content)
        assert payload["version"] == 19
        for key in ("diaries", "diary_revisions", "diary_drafts", "jobs", "records", "dataset_items", "import_batches", "inbox_documents"):
            assert key in payload, f"备份缺少 {key}"
        assert len(payload["diaries"]) == 1
        assert len(payload["diary_revisions"]) == 1


def test_reading_empty_dates_keeps_new_database_restorable(tmp_path):
    source = Database(tmp_path / "source.db")
    diary = source.insert_diary("2026-09-28", SAMPLE)
    backup = source.full_backup()
    source.close()

    app = create_app(db_path=tmp_path / "empty.db", auth_password="pw")
    with TestClient(app) as client:
        client.post("/api/login", json={"password": "pw"})
        for date in ("2026-09-28", "2026-09-29"):
            result = client.get("/api/diaries/today", params={"diary_date": date})
            assert result.status_code == 200
            assert result.json()["diary"] is None
        assert client.get("/api/diaries").json()["diaries"] == []
        restored = client.post("/api/backups/restore", json={"backup": backup, "confirm": True})
        assert restored.status_code == 200
        assert restored.json()["counts"]["diaries"] == 1
        assert client.get("/api/diaries/today", params={"diary_date": "2026-09-28"}).json()["draft"]["body"] == SAMPLE
        rejected = client.post("/api/backups/restore", json={"backup": backup, "confirm": True})
        assert rejected.status_code == 400
        assert "空数据库" in rejected.json()["detail"]
        assert client.get(f"/api/diaries/{diary['id']}").json()["content"] == SAMPLE
