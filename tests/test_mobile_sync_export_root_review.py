"""Root 独立边界验收：真实两域数据、跨连接写入及整库回滚。"""

import json
import threading

import pytest

from server.db import Database
from server.schema import SchemaError
from server.sync import service
from tests.test_mobile_sync_export_operations import (
    CONTRACT_VERSION, FLUSH_FAILURE_TRIGGER, RECEIPT_FAILURE_TRIGGER,
    QUOTE, RAW, _approve_case, _assert_error, _assert_export_applied,
    _db_image, _export_op, _export_rows, _get, _judgment_rows, _metadata,
    _personal_files, _post, _preview, _registry, _result, _review_op,
    _seed_case, _seed_diary, _seed_item, export_api,
)


def _ready(client, db, domain):
    epoch = _metadata(db)["epoch"]
    if domain == "personal":
        seed = _seed_diary(db, "2027-05-01")
        item = _seed_item(db, diary_id=seed["diary"]["id"],
                          revision_id=seed["revision"]["id"], raw_text=RAW,
                          quote=QUOTE, item_id="item-root-export")
        op = _export_op("op-root-export", domain=domain, fmt="personal-jsonl",
                        expected=client.get("/api/items").json()["dataset_version"])
        return epoch, op, item["id"]
    case = _seed_case(db, case_id="case-root-export", diary_date="2027-05-02")
    reviewed = _approve_case(client, epoch, case["case_id"])
    assert reviewed["state"] == "applied"
    preview = _preview(client, case["case_id"])
    assert not preview["exclusions"]
    op = _export_op("op-root-export", domain=domain, fmt="agentjev", expected=1,
                    membership=preview["membership_hash"])
    return epoch, op, case["case_id"]


def _body(epoch, op):
    return {"contract_version": CONTRACT_VERSION, "epoch": epoch, "operations": [op]}


def _download(client, domain, export_id):
    if domain == "personal":
        return _personal_files(client, export_id)
    content, rows = _judgment_rows(client, export_id)
    assert rows
    return content


@pytest.mark.parametrize("domain", ["personal", "judgment"])
@pytest.mark.parametrize("damage", ["missing", "foreign", "preview"])
def test_replay_requires_actual_owned_ready_export(export_api, domain, damage):
    _app, client, db = export_api
    epoch, op, member_id = _ready(client, db, domain)
    [applied] = _result(_post(client, epoch, op))
    export_id = applied["receipt"]["entity_ref"]["entity_id"]
    assert _download(client, domain, export_id)
    # 破坏真实行而保留 registry，证明 GET/重放不只信同步索引。
    with db.transaction():
        if damage == "missing":
            db._conn.execute("DELETE FROM dataset_exports WHERE id=?", (export_id,))
        elif damage == "preview":
            db._conn.execute("UPDATE dataset_exports SET status='previewed' WHERE id=?", (export_id,))
        elif domain == "personal":
            db._conn.execute("UPDATE dataset_items SET owner_id='foreign-owner' WHERE id=?", (member_id,))
        else:
            row = db._conn.execute("SELECT manifest_json FROM dataset_exports WHERE id=?", (export_id,)).fetchone()
            manifest = json.loads(row[0]); manifest["owner"] = "foreign-owner"
            db._conn.execute("UPDATE dataset_exports SET manifest_json=? WHERE id=?", (json.dumps(manifest), export_id))
    assert _registry(db, "export_file", export_id)["lifecycle"] == "ready"
    before = _db_image(db)
    _assert_error(_get(client, op["op_id"], epoch), 500, "internal_error")
    _assert_error(_post(client, epoch, op), 500, "internal_error")
    assert _db_image(db) == before


@pytest.mark.parametrize("stage", ["prepare_build", "publish_build"])
@pytest.mark.parametrize("kind", ["schema", "stored_validation"])
def test_unknown_judgment_schema_error_is_retryable(export_api, monkeypatch, stage, kind):
    _app, client, db = export_api
    epoch, op, _ = _ready(client, db, "judgment")
    before = _db_image(db)
    original = getattr(service.judgment_exports, stage)

    def fail(*args, **kwargs):
        original(*args, **kwargs)
        if kind == "schema":
            raise SchemaError("private-internal-schema-error")
        service.ExportRequest.model_validate({"membership_hash": None})

    with monkeypatch.context() as patch:
        patch.setattr(service.judgment_exports, stage, fail)
        response = _post(client, epoch, op)
        _assert_error(response, 500, "internal_error")
        assert "private-internal-schema-error" not in response.text
    assert _db_image(db) == before, "内部错误不能变成永久拒绝或留下 preview/分区写入"
    [applied] = _result(_post(client, epoch, op))
    assert applied["state"] == "applied"


def test_empty_export_cannot_cross_owner_change_during_build(export_api, monkeypatch):
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    op = _export_op("op-root-owner", domain="personal", fmt="personal-jsonl", expected=0)
    other = Database(db.path)
    original = service._build_export_domain
    changed = {}

    def change_owner(prepared):
        built = original(prepared)
        with other.transaction():
            other._conn.execute("UPDATE sync_metadata SET owner_id='foreign-owner' WHERE id=1")
        changed["image"] = _db_image(other)
        return built

    monkeypatch.setattr(service, "_build_export_domain", change_owner)
    try:
        _assert_error(_post(client, epoch, op), 500, "internal_error")
        assert _db_image(db) == changed["image"]
    finally:
        other.close()


def test_judgment_build_allows_real_review_then_rejects_stale_publish(export_api, monkeypatch):
    _app, client, db = export_api
    epoch, op, case_id = _ready(client, db, "judgment")
    version = _registry(db, "judgment_case", case_id)["entity_version"]
    other = Database(db.path)
    original = service.judgment_exports.compose_build
    writes = []

    def revoke_training(prepared, fmt):
        built = original(prepared, fmt)
        review = _review_op("op-root-unlicense", case_id=case_id, expected=version, training=False)
        writes.append(service.submit_operation(other, body=_body(epoch, review))["results"][0])
        return built

    with monkeypatch.context() as patch:
        patch.setattr(service.judgment_exports, "compose_build", revoke_training)
        try:
            [rejected] = _result(_post(client, epoch, op))
        finally:
            other.close()
    assert writes[0]["state"] == "applied", "锁外构建期间第二连接真实审核必须完成"
    assert rejected["state"] == "conflict" and rejected["error"]["code"] == "version_conflict"
    assert not _export_rows(db, "judgment-export-%")
    [again] = _result(_post(client, epoch, op))
    assert again == rejected


def test_judgment_two_connections_publish_once_and_reopen_replays(export_api, monkeypatch):
    _app, client, db = export_api
    epoch, op, _ = _ready(client, db, "judgment")
    other = Database(db.path)
    original = service.judgment_exports.compose_build
    barrier = threading.Barrier(2)
    results, errors, builds = [], [], []

    def simultaneous(prepared, fmt):
        builds.append(1)
        barrier.wait(timeout=10)
        return original(prepared, fmt)

    def worker(connection):
        try:
            results.append(service.submit_operation(connection, body=_body(epoch, op)))
        except BaseException as error:
            errors.append(error)

    with monkeypatch.context() as patch:
        patch.setattr(service.judgment_exports, "compose_build", simultaneous)
        threads = [threading.Thread(target=worker, args=(connection,)) for connection in (db, other)]
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=15)
            assert not any(thread.is_alive() for thread in threads)
            assert not errors, errors
            assert len(builds) == len(results) == 2 and results[0] == results[1]
            assert results[0]["results"][0]["state"] == "applied"
            assert len(_export_rows(db, "judgment-export-%")) == 1
        finally:
            barrier.abort()
            for thread in threads:
                thread.join(timeout=15)
            other.close()
    reopened = Database(db.path)
    try:
        def forbidden(*args, **kwargs):
            raise AssertionError("已存回执不得重新冻结或构建")
        monkeypatch.setattr(service.judgment_exports, "prepare_build", forbidden)
        assert service.submit_operation(reopened, body=_body(epoch, op)) == results[0]
        assert service.read_operation_status(reopened, op_id=op["op_id"],
            contract_version=CONTRACT_VERSION, epoch=epoch) == results[0]["results"][0]
    finally:
        reopened.close()


@pytest.mark.parametrize("domain", ["personal", "judgment"])
@pytest.mark.parametrize("fault", ["after_publish", "receipt", "flush"])
def test_full_publish_failure_rolls_back_and_preserves_download(export_api, monkeypatch, domain, fault):
    _app, client, db = export_api
    epoch, op, _ = _ready(client, db, domain)
    [existing] = _result(_post(client, epoch, op))
    existing_id = existing["receipt"]["entity_ref"]["entity_id"]
    content = _download(client, domain, existing_id)
    op = dict(op, op_id="op-root-fault-export")
    before = _db_image(db)
    target, name = (service, "publish_personal_export") if domain == "personal" else (service.judgment_exports, "publish_build")
    original = getattr(target, name)
    published = []

    def fail_after_real_publish(*args, **kwargs):
        value = original(*args, **kwargs)
        published.append(value)
        assert len(_export_rows(db, "exp-%" if domain == "personal" else "judgment-export-%")) == 2
        assert db._journal.mark()[0], "必须在实际发布及日志写完后注入"
        raise RuntimeError("private-after-real-publish")

    trigger = {"receipt": RECEIPT_FAILURE_TRIGGER, "flush": FLUSH_FAILURE_TRIGGER}.get(fault)
    with monkeypatch.context() as patch:
        if fault == "after_publish":
            patch.setattr(target, name, fail_after_real_publish)
        else:
            with db.transaction():
                db._conn.execute(trigger)
        try:
            response = _post(client, epoch, op)
            _assert_error(response, 500, "internal_error")
            assert "private-after-real-publish" not in response.text
        finally:
            if trigger:
                with db.transaction():
                    db._conn.execute("DROP TRIGGER " + trigger.split()[2])
    assert fault != "after_publish" or len(published) == 1
    assert _db_image(db) == before
    assert _download(client, domain, existing_id) == content
    [applied] = _result(_post(client, epoch, op))
    assert applied["state"] == "applied"
    [again] = _result(_post(client, epoch, op))
    assert again == applied
    assert len(_export_rows(db, "exp-%" if domain == "personal" else "judgment-export-%")) == 2


@pytest.mark.parametrize("domain", ["personal", "judgment"])
@pytest.mark.parametrize("refusal", ["epoch", "feature", "dependency"])
def test_request_refusal_precedes_any_domain_work(export_api, monkeypatch, domain, refusal):
    _app, client, db = export_api
    epoch, op, _ = _ready(client, db, domain)
    before = _db_image(db)

    def forbidden(*args, **kwargs):
        raise AssertionError("准入拒绝不得冻结、构建或写 preview")

    monkeypatch.setattr(service, "_prepare_export_domain", forbidden)
    if refusal == "epoch":
        epoch = "wrong-epoch"
    elif refusal == "feature":
        monkeypatch.setattr(service, "FEATURES", tuple(x for x in service.FEATURES if x != "dataset_export_create"))
    else:
        op["depends_on"] = ["op-nonexistent-dependency"]
    response = _post(client, epoch, op)
    assert response.status_code in (400, 409), response.text
    assert response.json()["code"] == {"epoch": "epoch_changed", "feature": "invalid_request",
                                      "dependency": "invalid_request"}[refusal]
    assert _db_image(db) == before


def test_judgment_review_invalidates_export_proof_without_republishing(export_api):
    _app, client, db = export_api
    epoch, op, case_id = _ready(client, db, "judgment")
    [applied] = _result(_post(client, epoch, op))
    export_id = applied["receipt"]["entity_ref"]["entity_id"]
    assert _download(client, "judgment", export_id)
    version = _registry(db, "judgment_case", case_id)["entity_version"]
    [reviewed] = _result(_post(client, epoch, _review_op(
        "op-root-revoke-training", case_id=case_id, expected=version, training=False)))
    assert reviewed["state"] == "applied"
    [replayed] = _result(_post(client, epoch, op))
    assert replayed["state"] == "invalidated"
    assert replayed["receipt"] == applied["receipt"]
    assert _get(client, op["op_id"], epoch).json() == replayed
    assert client.get(f"/api/dataset-exports/{export_id}/download").status_code != 200
    assert len(_export_rows(db, "judgment-export-%")) == 1
