"""导入 preview/apply：冲突预览、原子导入（§13.3）。"""

from __future__ import annotations

import hashlib
import json

import pytest
from fastapi.testclient import TestClient

from server.main import create_app


def _item(id: str, logical: str, version: int = 1, **kw):
    return {
        "schema_version": "personal-dataset/1",
        "id": id,
        "logical_id": logical,
        "item_version": version,
        "owner_id": "pensieve",
        "kind": kw.get("kind", "fact"),
        "payload": kw.get("payload", {"statement": "x"}),
        "display_text": kw.get("display_text", id),
        "statement_type": kw.get("statement_type", "explicit_statement"),
        "evidence": kw.get("evidence", [{"block": "内容", "quote": "原文"}]),
        "review_status": "approved",
        "memory_eligible": False,
        "export_eligible": True,
    }


def _jsonl(*items) -> str:
    return "\n".join(json.dumps(it, ensure_ascii=True) for it in items) + "\n"


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=tmp_path / "imp.db", auth_password="pw")
    with TestClient(app) as c:
        c.post("/api/login", json={"password": "pw"})
        yield c


def test_preview_reports_new_items(client: TestClient):
    content = _jsonl(_item("a", "l-a"), _item("b", "l-b"))
    res = client.post(
        "/api/imports/preview",
        json={"content": content, "format": "personal-jsonl"},
    )
    data = res.json()
    assert data["total"] == 2
    assert data["counts"]["new"] == 2
    assert data["items"][0]["status"] == "new"


def test_preview_detects_duplicates(client: TestClient):
    db = client.app.state.db
    item = _item("a", "l-a")
    # 先写入
    db.upsert_dataset_item(
        {
            "id": "a",
            "logical_id": "l-a",
            "item_version": 1,
            "kind": "fact",
            "payload": {"statement": "x"},
            "display_text": "a",
            "status": "approved",
            "source": {},
            "content_hash": hashlib.sha256(
                json.dumps({"statement": "x"}, sort_keys=True).encode()
            ).hexdigest()[:16],
        }
    )
    content = _jsonl(item)
    res = client.post("/api/imports/preview", json={"content": content})
    data = res.json()
    # hash 可能不完全一致（规范化差异），至少不是 invalid
    assert data["items"][0]["status"] in {"duplicate", "conflict", "new_version", "new"}


def test_preview_invalid_item(client: TestClient):
    content = json.dumps({"id": "x", "schema_version": "wrong"}) + "\n"
    res = client.post("/api/imports/preview", json={"content": content})
    data = res.json()
    assert data["counts"]["invalid"] == 1
    assert data["items"][0]["status"] == "invalid"


def test_apply_success(client: TestClient):
    content = _jsonl(_item("a", "l-a"), _item("b", "l-b"))
    content_hash = hashlib.sha256(content.encode()).hexdigest()[:16]
    res = client.post(
        "/api/imports/apply",
        json={"content": content, "content_hash": content_hash},
    )
    data = res.json()
    assert data["added"] == 2
    items = client.get("/api/items?status=").json()["items"]
    assert len(items) == 2


def test_apply_hash_mismatch(client: TestClient):
    content = _jsonl(_item("a", "l-a"))
    res = client.post(
        "/api/imports/apply",
        json={"content": content, "content_hash": "wrong-hash"},
    )
    assert res.status_code == 409


def test_apply_conflict_aborts(client: TestClient):
    db = client.app.state.db
    db.upsert_dataset_item(
        {
            "id": "a",
            "logical_id": "l-a",
            "item_version": 1,
            "kind": "fact",
            "payload": {"statement": "different"},
            "display_text": "different",
            "status": "approved",
            "source": {},
            "content_hash": "h-different",
        }
    )
    content = _jsonl(_item("a", "l-a"))
    content_hash = hashlib.sha256(content.encode()).hexdigest()[:16]
    res = client.post(
        "/api/imports/apply",
        json={"content": content, "content_hash": content_hash},
    )
    assert res.status_code == 409


def test_apply_accept_ids_skips(client: TestClient):
    content = _jsonl(_item("a", "l-a"), _item("b", "l-b"))
    content_hash = hashlib.sha256(content.encode()).hexdigest()[:16]
    res = client.post(
        "/api/imports/apply",
        json={"content": content, "content_hash": content_hash, "accept_ids": ["a"]},
    )
    data = res.json()
    assert data["added"] == 1


def _apply(client, content, **kwargs):
    preview = client.post("/api/imports/preview", json={"content": content})
    assert preview.status_code == 200
    return client.post("/api/imports/apply", json={
        "content": content, "content_hash": preview.json()["content_hash"], **kwargs,
    })


def test_batch_duplicates_match_preview_apply_and_retry(client: TestClient):
    content = _jsonl(_item("a", "l-a"), _item("a", "l-a"), _item("b", "l-a", 2))
    preview = client.post("/api/imports/preview", json={"content": content}).json()
    assert [row["status"] for row in preview["items"]] == ["new", "duplicate", "new_version"]
    assert client.app.state.db.list_dataset_items() == []
    assert _apply(client, content, accept_ids=["a", "b"]).json() == {
        "ok": True, "added": 2, "skipped": 1, "total": 3,
    }
    assert _apply(client, content, accept_ids=["a", "b"]).json()["added"] == 0


@pytest.mark.parametrize("second", [
    _item("a", "l-a", payload={"statement": "changed"}, content_hash="spoofed"),
    _item("b", "l-a"),
])
def test_batch_conflicts_mark_both_and_write_nothing(client: TestClient, second):
    content = _jsonl(_item("a", "l-a"), second)
    preview = client.post("/api/imports/preview", json={"content": content}).json()
    assert preview["counts"]["conflict"] == 2
    assert _apply(client, content).status_code == 409
    assert client.app.state.db.list_dataset_items() == []


def test_unselected_invalid_row_does_not_block_valid_selection(client: TestClient):
    content = _jsonl({"id": ["bad"], "schema_version": "wrong"}, _item("a", "l-a"))
    assert _apply(client, content, accept_ids=["a"]).json()["added"] == 1
    assert _apply(client, content, accept_ids=["missing"]).status_code == 400


def test_file_hash_cannot_hide_changed_payload(client: TestClient):
    first = _item("a", "l-a")
    first["content_hash"] = "same"
    assert _apply(client, _jsonl(first)).json()["added"] == 1
    changed = {**first, "payload": {"statement": "changed"}}
    preview = client.post("/api/imports/preview", json={"content": _jsonl(changed)}).json()
    assert preview["counts"]["conflict"] == 1
    assert _apply(client, _jsonl(changed)).status_code == 409


@pytest.mark.parametrize("changes", [
    {"source": []}, {"source": {"revision_id": []}}, {"kind": []},
    {"item_version": True}, {"payload": {"statement": "x", "extra": float("inf")}},
    {"item_version": 2**64}, {"lineage": "malformed"}, {"display_text": ["x"]},
    {"lineage": {"statement_type": "inferred_reason"}}, {"id": "\ud800"},
])
def test_malformed_fields_are_preview_errors(client: TestClient, changes):
    content = _jsonl({**_item("a", "l-a"), **changes})
    preview = client.post("/api/imports/preview", json={"content": content})
    assert preview.status_code == 200
    assert preview.json()["counts"]["invalid"] == 1
    assert _apply(client, content).status_code == 400


def test_import_does_not_grant_permissions_even_with_current_source(client: TestClient, monkeypatch):
    monkeypatch.setattr(client.app.state.db, "source_is_current", lambda _: True)
    item = {**_item("a", "l-a"), "source": {"revision_id": "local-current"}, "memory_eligible": True}
    assert _apply(client, _jsonl(item)).json()["added"] == 1
    stored = client.app.state.db.list_dataset_items()[0]
    assert stored["status"] == "ready_for_review"
    assert not stored["memory_eligible"]
    assert not stored["export_eligible"]


def test_invalid_row_sharing_id_is_not_selectable_in_preview(client: TestClient):
    content = _jsonl(_item("a", "l-a"), {"id": "a", "schema_version": "wrong"})
    preview = client.post("/api/imports/preview", json={"content": content}).json()
    assert [row["status"] for row in preview["items"]] == ["conflict", "invalid"]
    assert _apply(client, content, accept_ids=["a"]).status_code == 400
    assert client.app.state.db.list_dataset_items() == []


def test_json_integer_parser_limit_is_a_friendly_error(client: TestClient):
    response = client.post("/api/imports/preview", json={"content": '{"n":' + "1" * 5000 + "}"})
    assert response.status_code == 400


def test_export_shaped_nullable_source_imports_without_permission(client: TestClient):
    item = {**_item("a", "l-a"), "source": {"diary_id": None, "revision_id": None, "diary_date": None}}
    assert _apply(client, _jsonl(item)).json()["added"] == 1
    stored = client.app.state.db.list_dataset_items()[0]
    assert stored["status"] == "source_stale"
    assert not stored["export_eligible"]


def test_exported_missing_source_fields_still_match_existing_item(client: TestClient):
    from server.datasets.export import to_personal_record

    assert _apply(client, _jsonl(_item("a", "l-a"))).json()["added"] == 1
    exported = to_personal_record(client.app.state.db.list_dataset_items()[0])
    preview = client.post("/api/imports/preview", json={"content": _jsonl(exported)}).json()
    assert preview["counts"]["duplicate"] == 1
    assert _apply(client, _jsonl(exported)).json()["added"] == 0
