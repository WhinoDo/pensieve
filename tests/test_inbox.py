"""Source inbox integration tests use disposable SQLite, without model calls."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from threading import Barrier

from fastapi.testclient import TestClient
import pytest

from server import inbox
from server.main import create_app
from server.plugins.inbox import module


def source(content="测试资料正文。", **changes):
    return {"title": "测试资料", "content": content, "source_kind": "file",
            "source_path": "资料/测试.md", "source_modified_at": "2026-10-20T12:34:56.789+08:00", **changes}


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=tmp_path / "inbox.db", auth_password="pw", plugins=[module])
    with TestClient(app) as current:
        assert current.post("/api/login", json={"password": "pw"}).status_code == 200
        yield current


def preview(client, documents):
    response = client.post("/api/inbox/preview", json={"documents": documents})
    assert response.status_code == 200, response.text
    return response.json()


def apply(client, documents, selected=None, content_hash=None):
    if selected is None:
        selected = list(range(len(documents)))
    digest = content_hash or preview(client, documents)["content_hash"]
    return client.post("/api/inbox/apply", json={
        "documents": documents, "content_hash": digest, "accept_indices": selected,
    })


def listed(client):
    response = client.get("/api/inbox")
    assert response.status_code == 200
    return response.json()


def test_preview_is_read_only_and_import_preserves_original_text_and_time(client):
    original = " \r\n# 原始标题\r\n正文含 emoji🙂、制表符\t和末尾空格  \r\n"
    documents = [
        source(original, title=" 原标题 "),
        source("粘贴的原文", title="粘贴的资料", source_kind="paste", source_path=None, source_modified_at=None),
        source("带出处的粘贴", source_kind="paste", source_path="摘录/记录.txt"),
    ]
    before = client.app.state.db._conn.total_changes
    result = preview(client, documents)
    assert client.app.state.db._conn.total_changes == before
    assert listed(client) == {"documents": [], "batches": []}
    assert result["counts"] == {"new": 3, "duplicate": 0, "invalid": 0}
    canonical = json.dumps(documents, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    assert result["content_hash"] == hashlib.sha256(canonical.encode("ascii")).hexdigest()
    assert result["items"][0] == {
        "index": 0, "title": " 原标题 ", "source_path": "资料/测试.md",
        "source_modified_at": documents[0]["source_modified_at"], "source_kind": "file",
        "chars": len(original), "status": "new",
    }
    response = apply(client, documents, content_hash=result["content_hash"])
    assert response.status_code == 200
    imported = response.json()
    assert imported == {"ok": True, "batch_id": imported["batch_id"], "added": 3, "skipped": 0, "total": 3}
    assert imported["batch_id"]
    data = listed(client)
    assert len(data["documents"]) == 3
    assert len(data["batches"]) == 1
    assert data["batches"][0]["document_count"] == 3
    assert data["batches"][0]["undone_at"] is None
    for entry in data["documents"]:
        assert "content" not in entry and "content_hash" not in entry
        saved = client.get(f"/api/inbox/{entry['id']}").json()["document"]
        expected = next(document for document in documents if document["title"] == saved["title"] and document["source_kind"] == saved["source_kind"])
        assert {key: saved[key] for key in inbox.DOCUMENT_FIELDS} == expected
        assert saved["chars"] == len(expected["content"])
        assert saved["preview"] == expected["content"][:160]
    database = client.app.state.db
    assert database._conn.execute("SELECT COUNT(*) FROM diaries").fetchone()[0] == 0
    assert database._conn.execute("SELECT COUNT(*) FROM dataset_items").fetchone()[0] == 0
    assert database._conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_exact_content_deduplication_in_batch_and_database(client):
    documents = [source("相同正文"), source("相同正文", title="另一个标题", source_path="另一位置.txt"),
                 source("相同正文\n")]
    first = preview(client, documents)
    assert [item["status"] for item in first["items"]] == ["new", "duplicate", "new"]
    result = apply(client, documents).json()
    assert (result["added"], result["skipped"], result["total"]) == (2, 1, 3)
    assert len(listed(client)["documents"]) == 2
    duplicate = preview(client, documents)
    assert duplicate["counts"] == {"new": 0, "duplicate": 3, "invalid": 0}
    again = apply(client, documents).json()
    assert again == {"ok": True, "batch_id": None, "added": 0, "skipped": 3, "total": 3}
    assert len(listed(client)["batches"]) == 1


def test_partial_selection_can_import_a_later_duplicate_and_ignore_invalid_items(client):
    documents = [source("同一正文", title="未选择"), None, source("同一正文", title="选择这份")]
    result = preview(client, documents)
    assert result["counts"] == {"new": 1, "duplicate": 1, "invalid": 1}
    response = apply(client, documents, [2])
    assert response.status_code == 200
    assert response.json()["added"] == 1
    assert response.json()["skipped"] == 2
    assert listed(client)["documents"][0]["title"] == "选择这份"


@pytest.mark.parametrize("invalid", [
    None, [], "不是对象", {},
    source(content=10), source(content=" \r\n\t"), source(content="正文\0后半"),
    source(title=" "), source(title="a" * 301), source(title="标题\0"),
    source(source_kind="chat"), source(source_kind={"file": True}),
    source(source_path=None), source(source_path=""), source(source_path="../x.txt"),
    source(source_path="目录/../x.txt"), source(source_path="/tmp/x.txt"),
    source(source_path="C:/x.txt"), source(source_path="C:x.txt"),
    source(source_path="目录\\x.txt"), source(source_path="//server/x.txt"),
    source(source_path="目录//x.txt"), source(source_path="./x.txt"),
    source(source_path="a" * 2049), source(source_path="x\0.txt"),
    source(source_modified_at="2026-10-20"), source(source_modified_at="2026-10-20T12:00:00"),
    source(source_modified_at="2026-02-30T12:00:00Z"),
    source(source_modified_at="2026-10-20T12:00:00+08:99"),
    source(source_modified_at=True),
])
def test_invalid_documents_are_previewed_and_selected_invalid_aborts_entire_batch(client, invalid):
    documents = [source("这条有效但不应被部分写入"), invalid]
    result = preview(client, documents)
    assert result["counts"] == {"new": 1, "duplicate": 0, "invalid": 1}
    assert result["items"][1]["status"] == "invalid"
    assert result["items"][1]["error"]
    response = apply(client, documents, [0, 1], result["content_hash"])
    assert response.status_code == 400
    assert listed(client) == {"documents": [], "batches": []}


def test_non_unicode_text_is_per_item_invalid(client):
    document = source("\ud800")
    response = client.post("/api/inbox/preview", content=json.dumps({"documents": [document]}),
                           headers={"content-type": "application/json"})
    assert response.status_code == 200
    assert response.json()["counts"]["invalid"] == 1
    assert "Unicode" in response.json()["items"][0]["error"]


@pytest.mark.parametrize("field", ["title", "source_path", "source_modified_at"])
def test_invalid_unicode_metadata_remains_serializable_in_preview(client, field):
    document = source(**{field: "invalid\ud800"})
    response = client.post("/api/inbox/preview", content=json.dumps({"documents": [document]}),
                           headers={"content-type": "application/json"})
    assert response.status_code == 200
    assert response.json()["counts"] == {"new": 0, "duplicate": 0, "invalid": 1}
    assert response.json()["items"][0][field] == "invalid?"


@pytest.mark.parametrize("field,value", [
    ("content", "改过的正文"), ("title", "改过的标题"), ("source_path", "另一个路径.txt"),
    ("source_modified_at", "2026-10-21T00:00:00Z"),
])
def test_apply_rejects_changed_preview_payload(client, field, value):
    documents = [source()]
    digest = preview(client, documents)["content_hash"]
    changed = [{**documents[0], field: value}]
    response = apply(client, changed, content_hash=digest)
    assert response.status_code == 409
    assert listed(client) == {"documents": [], "batches": []}


@pytest.mark.parametrize("selection,status", [([], 422), ([True], 422), (["0"], 422), ([0.0], 422),
                                               ([-1], 400), ([1], 400), ([0, 0], 400), ([0] * 501, 422)])
def test_selection_must_be_explicit_strict_and_in_range(client, selection, status):
    assert apply(client, [source()], selection).status_code == status
    assert listed(client) == {"documents": [], "batches": []}


def test_missing_selection_is_rejected(client):
    documents = [source()]
    result = client.post("/api/inbox/apply", json={"documents": documents, "content_hash": preview(client, documents)["content_hash"]})
    assert result.status_code == 422


def test_limit_boundaries_and_empty_preview(client):
    assert preview(client, [])["counts"] == {"new": 0, "duplicate": 0, "invalid": 0}
    assert preview(client, [source(str(index)) for index in range(500)])["total"] == 500
    too_many = client.post("/api/inbox/preview", json={"documents": [source()] * 501})
    assert too_many.status_code == 422
    assert preview(client, [source("a" * inbox.MAX_CONTENT)])["counts"]["new"] == 1
    assert preview(client, [source("a" * (inbox.MAX_CONTENT + 1))])["counts"]["invalid"] == 1
    boundary = [source("a" * inbox.MAX_CONTENT)] * 10
    assert preview(client, boundary)["counts"] == {"new": 1, "duplicate": 9, "invalid": 0}
    oversized = boundary + [source("b")]
    assert client.post("/api/inbox/preview", json={"documents": oversized}).status_code == 400
    # Even an unselected document counts towards the request's total-content limit.
    response = client.post("/api/inbox/apply", json={"documents": oversized, "content_hash": "0" * 64, "accept_indices": [0]})
    assert response.status_code == 400


def test_two_previewed_imports_recheck_duplicates_inside_transaction(client):
    documents = [source("并发导入的同一正文")]
    first, second = preview(client, documents), preview(client, documents)
    assert first["counts"]["new"] == second["counts"]["new"] == 1
    barrier = Barrier(2)

    def save(digest):
        barrier.wait(timeout=5)
        return inbox.apply_documents(client.app.state.db, documents, digest, [0])

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, [first["content_hash"], second["content_hash"]]))
    assert sorted(result["added"] for result in results) == [0, 1]
    assert len(listed(client)["documents"]) == len(listed(client)["batches"]) == 1


def test_database_error_rolls_back_batch_and_all_documents(client):
    database = client.app.state.db
    with database.transaction():
        database._conn.execute("""CREATE TRIGGER fail_second_document BEFORE INSERT ON inbox_documents
                                  WHEN NEW.title='故障资料' BEGIN SELECT RAISE(ABORT,'test rollback'); END""")
    documents = [source("正常正文"), source("第二份正文", title="故障资料")]
    digest = preview(client, documents)["content_hash"]
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError):
        inbox.apply_documents(database, documents, digest, [0, 1])
    assert listed(client) == {"documents": [], "batches": []}


def test_undo_is_scoped_idempotent_and_allows_reimport_without_touching_diary_or_dataset(client):
    database = client.app.state.db
    diary = database.insert_diary("2026-10-20", "本机日记不得被收件箱撤销影响")
    database.upsert_dataset_item({"id": "existing-item", "logical_id": "existing-item", "item_version": 1,
                                 "kind": "fact", "payload": {"statement": "既有数据"}, "status": "approved",
                                 "content_hash": "test-dataset-hash", "source": {}})
    before_diary = database.get_diary(diary["id"])
    before_items = database.list_dataset_items()
    documents = [source("第一批原文")]
    batch = apply(client, documents).json()["batch_id"]
    first_document = listed(client)["documents"][0]["id"]
    other_batch = apply(client, [source("第二批原文")]).json()["batch_id"]
    response = client.post(f"/api/inbox/batches/{batch}/undo", json={"confirm": True})
    assert response.status_code == 200
    undone = response.json()
    assert undone["removed"] == 1
    assert undone["undone_at"]
    assert client.get(f"/api/inbox/{first_document}").status_code == 404
    repeated = client.post(f"/api/inbox/batches/{batch}/undo", json={"confirm": True}).json()
    assert repeated == {**undone, "removed": 0}
    remaining = listed(client)
    assert len(remaining["documents"]) == 1
    assert remaining["documents"][0]["batch_id"] == other_batch
    history = next(entry for entry in remaining["batches"] if entry["id"] == batch)
    assert history["document_count"] == 1 and history["undone_at"] == undone["undone_at"]
    again = apply(client, documents).json()
    assert again["added"] == 1 and again["batch_id"] != batch
    assert database.get_diary(diary["id"]) == before_diary
    assert database.list_dataset_items() == before_items


@pytest.mark.parametrize("confirm,status", [(False, 400), (1, 422), ("true", 422), (None, 422)])
def test_undo_requires_literal_confirmation(client, confirm, status):
    batch = apply(client, [source()]).json()["batch_id"]
    assert client.post(f"/api/inbox/batches/{batch}/undo", json={"confirm": confirm}).status_code == status
    assert len(listed(client)["documents"]) == 1


def test_unknown_document_or_batch_returns_not_found(client):
    assert client.get("/api/inbox/missing").status_code == 404
    assert client.post("/api/inbox/batches/missing/undo", json={"confirm": True}).status_code == 404


@pytest.mark.parametrize("method,url,body", [
    ("get", "/api/inbox", None), ("get", "/api/inbox/missing", None),
    ("post", "/api/inbox/preview", {"documents": []}),
    ("post", "/api/inbox/apply", {"documents": [source()], "content_hash": "0" * 64, "accept_indices": [0]}),
    ("post", "/api/inbox/batches/missing/undo", {"confirm": True}),
])
def test_all_inbox_routes_require_authentication(client, method, url, body):
    client.cookies.clear()
    response = client.request(method, url, **({"json": body} if body is not None else {}))
    assert response.status_code == 401
