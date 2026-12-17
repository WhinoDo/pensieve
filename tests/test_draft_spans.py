"""草稿接受来源（wire UTF-16）持久化、迁移 11、备份 v8 与固定详情。

这些用例只使用临时 SQLite 与合成正文；不读取真实 data/pensieve.db、.env 或备份。
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from server.backup import TABLES, V7_TABLES, VERSION, checksum
from server.db import Database
from server.main import create_app
from server.schema import SchemaError

TEMPLATE = """【开头】
日期：2026-10-18
一句话：带表情的合成原文。

【状态】
精力：好
心情：平静

【内容】
辅助🙂手写。
"""

FREEFORM = "辅助🙂\n手写"


def _wire_span(text: str, start: int, end: int, suggestion_id: str = "sug-1") -> dict:
    """按 UTF-16 code unit 计算区间（emoji 占两个单位）。"""
    return {
        "start": len(text[:start].encode("utf-16-le")) // 2,
        "end": len(text[:end].encode("utf-16-le")) // 2,
        "text": text[start:end],
        "suggestion_id": suggestion_id,
    }


def _max_seq(db: Database) -> int:
    return int(db._conn.execute("SELECT COALESCE(MAX(seq), 0) FROM sync_changes").fetchone()[0])


def _draft_entity_version(db: Database, diary_id: str) -> int:
    row = db._conn.execute(
        "SELECT entity_version FROM sync_entity_registry"
        " WHERE owner_id='pensieve' AND entity_type='draft' AND entity_id=?",
        (diary_id,),
    ).fetchone()
    assert row is not None
    return int(row["entity_version"])


def _draft_detail(db: Database, diary_id: str, entity_version: int) -> dict:
    row = db._conn.execute(
        "SELECT detail_json FROM sync_entity_details"
        " WHERE owner_id='pensieve' AND entity_type='draft' AND entity_id=? AND entity_version=?",
        (diary_id, entity_version),
    ).fetchone()
    assert row is not None
    return json.loads(row["detail_json"])


@pytest.fixture()
def app_db(tmp_path):
    path = tmp_path / "draft-spans.db"
    app = create_app(db_path=path, auth_password="pw")
    with TestClient(app) as client:
        client.post("/api/login", json={"password": "pw"})
        client.app.state.job_worker.stop()
        yield client, path


def test_wire_spans_survive_reopen_and_submit_converts_once(app_db):
    client, path = app_db
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-10-18"}).json()
    assert diary["draft"]["accepted_spans"] == []
    start = TEMPLATE.index("辅助🙂")
    span = _wire_span(TEMPLATE, start, start + 3)

    saved = client.put(
        f"/api/diaries/{diary['id']}/draft",
        json={
            "body": TEMPLATE,
            "expected_version": diary["draft"]["draft_version"],
            "accepted_spans": [span],
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["accepted_spans"] == [span]

    # 同一数据库文件重新打开：来源是业务列，不依赖进程内缓存。
    reopened = Database(path)
    try:
        stored = reopened.get_draft(diary["id"])
        assert stored is not None
        assert stored["body"] == TEMPLATE
        assert stored["accepted_spans"] == [span]
    finally:
        reopened.close()

    submitted = client.post(
        f"/api/diaries/{diary['id']}/submit",
        json={
            "body": TEMPLATE,
            "expected_version": saved.json()["draft_version"],
            "accepted_spans": [span],
        },
    )
    assert submitted.status_code == 200, submitted.text
    revision_id = submitted.json()["revision_id"]

    db = client.app.state.db
    rows = db._conn.execute(
        "SELECT range_start, range_end, text, suggestion_id FROM revision_spans"
        " WHERE revision_id=? ORDER BY range_start",
        (revision_id,),
    ).fetchall()
    assert [(row["range_start"], row["range_end"], row["text"]) for row in rows] == [
        (start, start + 3, "辅助🙂")
    ], "revision_spans 必须是 code point 区间，而不是再次按 UTF-16 解释"
    # 草稿层保留原 wire 标记（emoji 区间仍是两个单位），submit 的 save_draft
    # 是相同正文 + 相同来源的 no-op，不额外推进版本。
    draft = db.get_draft(diary["id"])
    assert draft["draft_version"] == saved.json()["draft_version"]
    assert draft["accepted_spans"] == [span]
    detail = _draft_detail(db, diary["id"], _draft_entity_version(db, diary["id"]))
    assert detail["accepted_spans"] == [span]

    # capture 走同一条换算：草稿留 wire，revision_spans 只写 code point。
    second = client.post("/api/diaries/ensure", json={"diary_date": "2026-10-19"}).json()
    capture_span = _wire_span(FREEFORM, 0, 3)
    captured = client.post(
        f"/api/diaries/{second['id']}/capture",
        json={
            "body": FREEFORM,
            "capture_mode": "freeform",
            "expected_version": second["draft"]["draft_version"],
            "idempotency_key": "spans-capture",
            "accepted_spans": [capture_span],
        },
    )
    assert captured.status_code == 200, captured.text
    capture_rows = db._conn.execute(
        "SELECT range_start, range_end, text FROM revision_spans"
        " WHERE revision_id=? ORDER BY range_start",
        (captured.json()["revision_id"],),
    ).fetchall()
    assert [(row["range_start"], row["range_end"], row["text"]) for row in capture_rows] == [
        (0, 3, "辅助🙂")
    ]
    assert db.get_draft(second["id"])["accepted_spans"] == [capture_span]


def test_spans_only_change_versions_but_identical_save_is_noop(tmp_path):
    db = Database(tmp_path / "draft.db")
    try:
        diary = db.insert_diary("2026-10-18", FREEFORM)
        diary_id = diary["id"]
        span = _wire_span(FREEFORM, 0, 3)
        assert db.get_draft(diary_id)["draft_version"] == 1

        changed = db.save_draft(
            diary_id, FREEFORM, expected_version=1, accepted_spans=[span]
        )
        assert changed["draft_version"] == 2
        assert changed["accepted_spans"] == [span]
        seq_after_change = _max_seq(db)

        noop = db.save_draft(
            diary_id, FREEFORM, expected_version=2, accepted_spans=[span]
        )
        assert noop["draft_version"] == 2
        assert _max_seq(db) == seq_after_change, "相同正文 + 相同来源不产生新变化日志"

        cleared = db.save_draft(diary_id, FREEFORM, expected_version=2, accepted_spans=[])
        assert cleared["draft_version"] == 3
        assert cleared["accepted_spans"] == []
        assert _max_seq(db) > seq_after_change, "仅来源变化也要推进草稿版本/日记围栏"

        before = db.get_draft(diary_id)
        with pytest.raises(SchemaError, match="版本冲突"):
            db.save_draft(diary_id, "另一版正文", expected_version=1)
        assert db.get_draft(diary_id) == before, "冲突必须整体回滚，不能留下半写正文"
    finally:
        db.close()


def test_legacy_none_keeps_same_body_spans_and_clears_on_change(tmp_path):
    db = Database(tmp_path / "draft.db")
    try:
        diary = db.insert_diary("2026-10-18", FREEFORM)
        diary_id = diary["id"]
        span = _wire_span(FREEFORM, 0, 3)

        # 旧调用路径：正文不变 → 保留已有来源，且不产生新版本。
        db.save_draft(diary_id, FREEFORM, accepted_spans=[span])
        kept = db.save_draft(diary_id, FREEFORM)
        assert kept["draft_version"] == 2
        assert kept["accepted_spans"] == [span]

        cleared = db.save_draft(diary_id, FREEFORM + "\n追加")
        assert cleared["draft_version"] == 3
        assert cleared["accepted_spans"] == [], "正文变化必须清空旧区间"

        empty = db.save_draft(diary_id, "", expected_version=3)
        assert empty["draft_version"] == 4
        assert empty["body"] == "" and empty["accepted_spans"] == []
        same_empty = db.save_draft(diary_id, "", expected_version=4, accepted_spans=[])
        assert same_empty["draft_version"] == 4
        with pytest.raises(SchemaError):
            db.save_draft(diary_id, "", expected_version=4, accepted_spans=[span])
    finally:
        db.close()


def test_invalid_wire_spans_rejected_without_writing(tmp_path):
    db = Database(tmp_path / "draft.db")
    text = "甲🙂乙"
    try:
        diary = db.insert_diary("2026-10-18", text)
        diary_id = diary["id"]
        before = db.get_draft(diary_id)
        seq = _max_seq(db)
        cases = [
            # 结束位置落在代理对中间。
            [{"start": 2, "end": 3, "text": "🙂", "suggestion_id": "s"}],
            # 越界。
            [{"start": 0, "end": 5, "text": text, "suggestion_id": "s"}],
            # 选中原文不一致。
            [{"start": 0, "end": 1, "text": "乙", "suggestion_id": "s"}],
            # bool 不是偏移量。
            [{"start": True, "end": 1, "text": "甲", "suggestion_id": "s"}],
            # 超过 100 条上限。
            [{"start": 0, "end": 1, "text": "甲", "suggestion_id": "s"}] * 101,
        ]
        for spans in cases:
            with pytest.raises(SchemaError):
                db.save_draft(diary_id, text, accepted_spans=spans)
            assert db.get_draft(diary_id) == before
            assert _max_seq(db) == seq

        overlap = [
            {"start": 0, "end": 2, "text": "ab", "suggestion_id": "s"},
            {"start": 1, "end": 3, "text": "bc", "suggestion_id": "s"},
        ]
        with pytest.raises(SchemaError):
            db.save_draft(diary_id, "abcd", accepted_spans=overlap)
    finally:
        db.close()


def test_http_span_rejection_keeps_confirmed_draft(app_db):
    client, _ = app_db
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-10-18"}).json()
    saved = client.put(
        f"/api/diaries/{diary['id']}/draft",
        json={"body": "甲🙂乙", "expected_version": diary["draft"]["draft_version"]},
    )
    assert saved.status_code == 200, saved.text
    response = client.put(
        f"/api/diaries/{diary['id']}/draft",
        json={
            "body": "甲🙂乙",
            "expected_version": saved.json()["draft_version"],
            "accepted_spans": [
                {"start": 0, "end": 1, "text": "乙", "suggestion_id": "s"}
            ],
        },
    )
    assert response.status_code == 422, response.text
    current = client.get("/api/diaries/today", params={"diary_date": "2026-10-18"}).json()
    assert current["draft"]["body"] == "甲🙂乙"
    assert current["draft"]["draft_version"] == saved.json()["draft_version"]
    assert current["draft"]["accepted_spans"] == []


def test_registered_draft_detail_freezes_business_spans_per_version(tmp_path):
    db = Database(tmp_path / "draft.db")
    try:
        diary = db.insert_diary("2026-10-18", FREEFORM)
        diary_id = diary["id"]
        first_version = _draft_entity_version(db, diary_id)
        assert _draft_detail(db, diary_id, first_version)["accepted_spans"] == []

        span_a = _wire_span(FREEFORM, 0, 3, "sug-a")
        db.save_draft(diary_id, FREEFORM, accepted_spans=[span_a])
        second_version = _draft_entity_version(db, diary_id)
        assert second_version > first_version
        assert _draft_detail(db, diary_id, second_version)["accepted_spans"] == [span_a]
        # 旧固定版本保留其登记时的空来源，不回溯猜测。
        assert _draft_detail(db, diary_id, first_version)["accepted_spans"] == []

        body_b = "辅助🙂手写\n第二段。"
        span_b = _wire_span(body_b, 0, 3, "sug-b")
        db.save_draft(diary_id, body_b, accepted_spans=[span_b])
        third_version = _draft_entity_version(db, diary_id)
        assert _draft_detail(db, diary_id, third_version)["accepted_spans"] == [span_b]
        assert _draft_detail(db, diary_id, second_version)["accepted_spans"] == [span_a]
    finally:
        db.close()


def test_backup_v8_roundtrip_v7_default_and_invalid_spans(tmp_path):
    source = Database(tmp_path / "source.db")
    try:
        diary = source.insert_diary("2026-10-18", FREEFORM)
        diary_id = diary["id"]
        span = _wire_span(FREEFORM, 0, 3)
        source.save_draft(diary_id, FREEFORM, accepted_spans=[span])
        backup = source.full_backup()
    finally:
        source.close()
    assert backup["version"] == VERSION == 14
    assert json.loads(backup["diary_drafts"][0]["accepted_spans_json"]) == [span]

    roundtrip = Database(tmp_path / "restored.db")
    try:
        roundtrip.restore_backup(backup)
        assert roundtrip.get_draft(diary_id)["accepted_spans"] == [span]
        assert roundtrip.full_backup()["diary_drafts"] == backup["diary_drafts"]
    finally:
        roundtrip.close()

    # 冻结 v7 形状：没有来源列；恢复按 NULL 默认读为 []，不猜区间。
    v7 = json.loads(json.dumps(backup))
    v7["version"] = 7
    v7["schema_version"] = 7
    for extra_table in set(TABLES) - set(V7_TABLES):
        v7.pop(extra_table, None)
    for row in v7["diary_drafts"]:
        row.pop("accepted_spans_json")
    v7["checksum"] = checksum({key: value for key, value in v7.items() if key != "checksum"})
    old = Database(tmp_path / "restored-v7.db")
    try:
        old.restore_backup(v7)
        assert old.get_draft(diary_id)["accepted_spans"] == []
        restored_draft = old.full_backup()["diary_drafts"][0]
        assert restored_draft["accepted_spans_json"] is None
    finally:
        old.close()

    # 恶意来源（合法 JSON、与正文不匹配）必须在 staging 被拒，目标库不半写。
    broken = json.loads(json.dumps(backup))
    broken["diary_drafts"][0]["accepted_spans_json"] = json.dumps(
        [{"start": 0, "end": 1, "text": "另", "suggestion_id": "s"}]
    )
    broken["checksum"] = checksum(
        {key: value for key, value in broken.items() if key != "checksum"}
    )
    target = Database(tmp_path / "target.db")
    try:
        with pytest.raises(SchemaError):
            target.restore_backup(broken)
        assert target._conn.execute("SELECT count(*) FROM diaries").fetchone()[0] == 0
        assert target._conn.execute("SELECT count(*) FROM diary_drafts").fetchone()[0] == 0
    finally:
        target.close()


def test_purge_clears_draft_span_source(tmp_path):
    db = Database(tmp_path / "purge.db")
    try:
        content_only = db.insert_diary("2026-10-18", FREEFORM)
        db.save_draft(
            content_only["id"], FREEFORM, accepted_spans=[_wire_span(FREEFORM, 0, 3)]
        )
        db.purge_source(content_only["id"], content_only=True)
        kept = db.get_draft(content_only["id"])
        assert kept is not None
        assert kept["body"] == "" and kept["accepted_spans"] == []

        removed = db.insert_diary("2026-10-19", FREEFORM)
        db.save_draft(
            removed["id"], FREEFORM, accepted_spans=[_wire_span(FREEFORM, 0, 3)]
        )
        db.purge_source(removed["id"])
        assert db.get_draft(removed["id"]) is None
    finally:
        db.close()
