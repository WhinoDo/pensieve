"""条目生命周期与来源联动（E05、§13.3）。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from server.main import create_app

SAMPLE = """【开头】
日期：2026-09-28
一句话：测试生命周期。

【状态】
精力：好
心情：平静

【内容】
做了一次条目撤回和取代的测试。
"""


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=tmp_path / "life.db", auth_password="pw")
    with TestClient(app) as c:
        c.post("/api/login", json={"password": "pw"})
        yield c


def _seed_item(db, item_id: str, diary_id: str, **kw):
    diary = db.get_diary(diary_id) or db.get_diary_by_date("2026-09-28") or db.insert_diary("2026-09-28", SAMPLE)
    diary_id = diary["id"]
    revisions = db.list_revisions(diary_id)
    rev_id = revisions[-1]["id"] if revisions else db.create_revision(diary_id, SAMPLE, template_version="t")["id"]
    db.upsert_dataset_item(
        {
            "id": item_id,
            "logical_id": f"l-{item_id}",
            "item_version": kw.get("item_version", 1),
            "kind": kw.get("kind", "fact"),
            "payload": kw.get("payload", {"statement": "x"}),
            "display_text": kw.get("display_text", item_id),
            "status": kw.get("status", "approved"),
            "source": {"diary_id": diary_id, "revision_id": rev_id},
            "content_hash": f"h-{item_id}",
            "memory_eligible": kw.get("memory_eligible", False),
        }
    )


# —— 条目取代 ————————————————————————————————————————————

def test_supersede_creates_new_version(client: TestClient):
    db = client.app.state.db
    _seed_item(db, "item-1", "d1")
    res = client.post(
        "/api/items/item-1/supersede",
        json={"payload": {"statement": "更正后"}, "display_text": "更正后文本", "expected_item_version": 1},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["old_id"] == "item-1"
    assert data["item_version"] == 2

    all_items = client.get("/api/items?status=").json()["items"]
    old = next(i for i in all_items if i["id"] == "item-1")
    assert old["status"] == "superseded"
    new = next(i for i in all_items if i["item_version"] == 2)
    assert new["status"] == "approved"
    assert new["lineage"].get("supersedes_id") == "item-1"


def test_supersede_rejected_on_revoked(client: TestClient):
    db = client.app.state.db
    _seed_item(db, "item-1", "d1", status="revoked")
    res = client.post("/api/items/item-1/supersede", json={"payload": {}, "expected_item_version": 1})
    assert res.status_code == 409


# —— 条目撤回 ————————————————————————————————————————————

def test_revoke_item(client: TestClient):
    db = client.app.state.db
    _seed_item(db, "item-1", "d1")
    res = client.post("/api/items/item-1/revoke", json={"reason": "不准确", "expected_item_version": 1})
    assert res.status_code == 200
    assert res.json()["status"] == "revoked"
    items = client.get("/api/items?status=revoked").json()["items"]
    assert any(i["id"] == "item-1" for i in items)


def test_revoke_idempotent(client: TestClient):
    db = client.app.state.db
    _seed_item(db, "item-1", "d1")
    client.post("/api/items/item-1/revoke", json={"expected_item_version": 1})
    res = client.post("/api/items/item-1/revoke", json={"expected_item_version": 1})
    assert res.status_code == 200


# —— 通用审核 ————————————————————————————————————————————

def test_review_item_actions(client: TestClient):
    db = client.app.state.db
    _seed_item(db, "item-1", "d1", status="ready_for_review")
    res = client.post("/api/items/item-1/review", json={"action": "approve", "expected_item_version": 1})
    assert res.status_code == 409  # 正式条目不能绕过候选审核直接启用
    res = client.post("/api/items/item-1/review", json={"action": "revoke", "expected_item_version": 1})
    assert res.json()["status"] == "revoked"


# —— 来源撤回 / 删除 ————————————————————————————————————

def test_withdraw_diary_marks_source_stale(client: TestClient):
    db = client.app.state.db
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    _seed_item(db, "item-1", diary["id"])
    _seed_item(db, "item-2", diary["id"])

    # 生成种子修订后日记版本已推进，ensure 时的版本必须被拒绝。
    stale = client.post(f"/api/diaries/{diary['id']}/withdraw", json={
        "reason": "用户要求", "expected_version": diary["version"],
    })
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "version_conflict"
    current = client.get(f"/api/diaries/{diary['id']}").json()["version"]
    assert current > diary["version"]
    res = client.post(f"/api/diaries/{diary['id']}/withdraw", json={
        "reason": "用户要求", "expected_version": current,
    })
    assert res.status_code == 200, res.text
    assert res.json()["affected_items"] == 2

    items = client.get("/api/items?status=source_stale").json()["items"]
    assert len(items) == 2


def test_purge_diary_content_only(client: TestClient):
    db = client.app.state.db
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    submit = client.post(f"/api/diaries/{diary['id']}/submit", json={"body": SAMPLE, "expected_version": diary["draft"]["draft_version"]}).json()
    _seed_item(db, "item-1", diary["id"])

    res = client.post(
        f"/api/diaries/{diary['id']}/purge",
        json={"scope": "content_only", "confirm": True,
              "expected_version": client.get(f"/api/diaries/{diary['id']}").json()["version"]},
    )
    assert res.status_code == 200
    assert res.json()["scope"] == "content_only"


def test_purge_diary_full(client: TestClient):
    db = client.app.state.db
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    client.post(f"/api/diaries/{diary['id']}/submit", json={"body": SAMPLE, "expected_version": diary["draft"]["draft_version"]})
    _seed_item(db, "item-1", diary["id"])

    res = client.post(
        f"/api/diaries/{diary['id']}/purge",
        json={"scope": "all", "confirm": True,
              "expected_version": client.get(f"/api/diaries/{diary['id']}").json()["version"]},
    )
    assert res.status_code == 200
    items = client.get("/api/items?status=revoked").json()["items"]
    assert not any(i["id"] == "item-1" for i in items)
    assert not db.list_dataset_items()
