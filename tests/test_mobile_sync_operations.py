"""T15：真实 GET 操作状态、真实 POST save_draft 提交/回执/离线映射与 capture。

前半部分的 sync_operation_receipts INSERT 是明确的“已存回执读取夹具”，不经过
POST，只证明读取与清除接线。submit/capture 测试全部走真实
``POST /api/mobile-sync/operations`` 与真实业务行、变化日志、回执同事务。

只用临时合成 DB；应用只挂真实 mobile_sync/review 插件，不启动 writing worker、
模型或外部服务。withdraw/purge 则通过真实旧 HTTP 业务入口执行；capture 的
两套 kind 隔离用例真实挂载全量插件，直接调用旧 `/capture` 路由。判断作答/审核
（`judgment_answer`/`judgment_review`）的同批用例见
``tests/test_mobile_sync_judgment_operations.py``。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from server.db import Database
from server.judgments.repository import JudgmentRepository
from server.main import create_app
from server.plugins import mobile_sync_plugin, review_plugin
from server.sync import details as detail_store
from server.sync import retention, service
from server.sync.repository import SyncRepository


CONTRACT_VERSION = "pensieve-mobile-sync/1"
STATUS_PATH = "/api/mobile-sync/operations/{op_id}"
PASSWORD = "synthetic-operation-status-password"
ROOT = Path(__file__).resolve().parents[1]
CONTRACT = json.loads(
    (ROOT / "server/contracts/android-sync-v1.openapi.json").read_text(encoding="utf-8")
)
MARKER = "synthetic-secret-body-must-not-escape-operations-status"


def _schema(name: str, value) -> None:
    # 使用已冻结完整 schema；本地组件引用足够，不加载网络或自制校验子集。
    Draft202012Validator({
        "$ref": f"#/components/schemas/{name}",
        "components": CONTRACT["components"],
    }).validate(value)


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@pytest.fixture
def status_api(tmp_path, monkeypatch):
    monkeypatch.delenv("PENSIEVE_MAINTENANCE", raising=False)
    app = create_app(
        db_path=tmp_path / "operation-status.db",
        auth_password=PASSWORD,
        plugins=(mobile_sync_plugin, review_plugin),
    )
    assert not hasattr(app.state, "job_worker")
    try:
        with TestClient(app) as client:
            assert client.post("/api/login", json={"password": PASSWORD}).status_code == 200
            yield app, client, app.state.db
    finally:
        app.state.db.close()


def _metadata(db) -> dict:
    # 只用于夹具准备；被测 GET 不得调用这个惰性写入入口。
    return SyncRepository(db).metadata()


def _seed(db, *, candidate: bool = False) -> dict:
    body = "合成原文：今天选择安静的环境，便于专注。"
    diary = db.insert_diary("2026-10-17", body)
    revision = db.create_revision(
        diary["id"], body, template_version="freeform", template_date=diary["diary_date"]
    )
    result = {"diary": diary, "revision": revision, "meta": _metadata(db)}
    if candidate:
        quote = "安静的环境"
        start = body.index(quote)
        inserted = db.insert_candidates(revision["id"], [{
            "id": "candidate-operation-status",
            "kind": "fact",
            "statement_type": "explicit_statement",
            "payload": {"statement": quote},
            "evidence": [{"quote": quote, "span": [start, start + len(quote)]}],
            "display_text": quote,
            "status": "proposed",
        }])
        assert len(inserted) == 1
        result["candidate_id"] = inserted[0]["id"]
    return result


def _registry(db, entity_type: str, entity_id: str) -> dict:
    row = db._conn.execute(
        "SELECT * FROM sync_entity_registry WHERE owner_id=? AND entity_type=? AND entity_id=?",
        ("pensieve", entity_type, entity_id),
    ).fetchone()
    assert row is not None
    return dict(row)


def _proof(db, *, op_id: str, entity_type: str, entity_id: str,
           applied: bool = True, revision_id=None, run_id=None) -> dict:
    row = _registry(db, entity_type, entity_id)
    value = {
        "op_id": op_id,
        "request_hash": _sha(op_id),
        "applied": applied,
        "result_version": int(row["entity_version"]),
        "committed_seq": int(row["committed_seq"]),
        "revision_id": revision_id,
        "run_id": run_id,
        "entity_ref": {"entity_type": entity_type, "entity_id": entity_id},
        "entity_generation": int(row["diary_generation"] or 1),
        "client_entity_id": None,
        "deleted": False,
    }
    _schema("OperationReceipt", value)
    return value


def _applied(proof: dict) -> dict:
    value = {"op_id": proof["op_id"], "state": "applied", "receipt": proof, "error": None}
    _schema("OperationResult", value)
    return value


def _rejected(op_id: str, *, state: str = "conflict") -> dict:
    code = {
        "conflict": "version_conflict",
        "rejected": "invalid_request",
        "invalidated": "source_invalidated",
        "deleted": "entity_deleted",
    }[state]
    result = {
        "op_id": op_id,
        "state": state,
        "receipt": None,
        "error": {
            "code": code, "message": "合成的稳定领域拒绝", "retryable": False,
            "request_id": f"stored-rejection-{op_id}",
        },
    }
    _schema("OperationResult", result)
    return result


def _store(db, result, *, op_id: str | None = None, entity_type=None,
           entity_id=None, row_overrides: dict | None = None) -> dict:
    """存储读取夹具；故意绕过未来 POST，不能用作新操作验收成绩。"""
    meta = _metadata(db)
    receipt = result.get("receipt") if isinstance(result, dict) else None
    operation_id = op_id or result["op_id"]
    target = receipt.get("entity_ref", {}) if isinstance(receipt, dict) else {}
    row = {
        "op_id": operation_id,
        "owner_id": meta["owner_id"],
        "request_hash": receipt["request_hash"] if receipt else _sha(operation_id),
        "state": result.get("state", "applied") if isinstance(result, dict) else "applied",
        "result_json": json.dumps(result, ensure_ascii=False, sort_keys=True),
        "entity_type": target.get("entity_type", entity_type),
        "entity_id": target.get("entity_id", entity_id),
        "entity_version": receipt["result_version"] if receipt else None,
        "committed_seq": receipt["committed_seq"] if receipt else None,
        "epoch": meta["epoch"],
        "applied": int(receipt["applied"]) if receipt else 0,
        "created_at": _now(),
        "updated_at": _now(),
    }
    row.update(row_overrides or {})
    columns = tuple(row)
    with db.transaction():
        db._conn.execute(
            f"INSERT INTO sync_operation_receipts({','.join(columns)})"
            f" VALUES ({','.join('?' for _ in columns)})",
            tuple(row[name] for name in columns),
        )
    return row


def _stored_row(db, op_id: str) -> dict:
    row = db._conn.execute(
        "SELECT * FROM sync_operation_receipts WHERE op_id=?", (op_id,)
    ).fetchone()
    assert row is not None
    return dict(row)


def _db_image(db) -> dict:
    """明确的全表逻辑快照；登录会话在 GET 前已创建，无后台worker。"""
    image = {}
    with db._lock:
        names = [row[0] for row in db._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            " ORDER BY name"
        )]
        for name in names:
            quoted = name.replace('"', '""')
            rows = [dict(row) for row in db._conn.execute(f'SELECT * FROM "{quoted}"')]
            image[name] = sorted(
                rows,
                key=lambda row: json.dumps(
                    row,
                    sort_keys=True,
                    default=lambda v: f"bytes:{v.hex()}" if isinstance(v, (bytes, bytearray)) else str(v),
                ),
            )
    return image


@contextmanager
def _trace(db):
    statements = []
    db._conn.set_trace_callback(statements.append)
    try:
        yield statements
    finally:
        db._conn.set_trace_callback(None)


def _assert_read_only(statements) -> None:
    mutations = {"INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER", "VACUUM"}
    assert not [sql for sql in statements if sql.lstrip().split(None, 1)[0].upper() in mutations]


def _assert_no_receipt_read(statements) -> None:
    assert not [sql for sql in statements
                if sql.lstrip().upper().startswith("SELECT")
                and "sync_operation_receipts" in sql.lower()]


def _get(client, op_id: str, epoch: str, *, params=None):
    return client.get(
        STATUS_PATH.format(op_id=op_id),
        params=params if params is not None else {"contract_version": CONTRACT_VERSION, "epoch": epoch},
    )


def _assert_error(response, status: int, code: str) -> dict:
    assert response.status_code == status, response.text
    value = response.json()
    _schema("MobileSyncError", value)
    assert "detail" not in value
    assert value["code"] == code
    if status == 500:
        assert value["retryable"] is True
    assert MARKER not in response.text
    return value


def test_status_unknown_and_read_only_on_unready_database(status_api, monkeypatch):
    _app, client, db = status_api
    meta = _metadata(db)
    assert meta["read_model_version"] == 0

    def forbidden(*_args, **_kwargs):
        raise AssertionError("operation status must not bootstrap or maintain")

    monkeypatch.setattr(SyncRepository, "ensure_read_model", forbidden)
    monkeypatch.setattr(retention, "maintain", forbidden)
    monkeypatch.setattr(service, "_read_path_maintenance", forbidden)
    before = _db_image(db)
    with _trace(db) as statements:
        first = _get(client, "op-unknown-fixture", meta["epoch"])
        second = _get(client, "op-unknown-fixture", meta["epoch"])
    assert first.status_code == second.status_code == 200
    assert first.content == second.content
    assert first.json() == {
        "op_id": "op-unknown-fixture", "state": "unknown", "receipt": None, "error": None,
    }
    _schema("OperationStatusResponse", first.json())
    _assert_read_only(statements)
    assert _db_image(db) == before


@pytest.mark.parametrize("params,op_id,status,code", [
    ({}, "op-parameters", 400, "invalid_request"),
    ({"contract_version": CONTRACT_VERSION}, "op-parameters", 400, "invalid_request"),
    ({"epoch": "CURRENT"}, "op-parameters", 400, "invalid_request"),
    ({"contract_version": "", "epoch": "CURRENT"}, "op-parameters", 400, "invalid_request"),
    ({"contract_version": CONTRACT_VERSION, "epoch": ""}, "op-parameters", 400, "invalid_request"),
    ({"contract_version": "wrong-contract", "epoch": "CURRENT"}, "op-parameters", 400, "invalid_request"),
    ({"contract_version": CONTRACT_VERSION, "epoch": "old-request-epoch"}, "op-parameters", 409, "epoch_changed"),
    ({"contract_version": CONTRACT_VERSION, "epoch": "CURRENT"}, "short-7", 400, "invalid_request"),
    ({"contract_version": CONTRACT_VERSION, "epoch": "CURRENT"}, "x" * 65, 400, "invalid_request"),
])
def test_request_rejections_do_not_read_receipts(status_api, params, op_id, status, code):
    _app, client, db = status_api
    meta = _metadata(db)
    params = {key: meta["epoch"] if value == "CURRENT" else value for key, value in params.items()}
    before = _db_image(db)
    with _trace(db) as statements:
        response = _get(client, op_id, meta["epoch"], params=params)
    _assert_error(response, status, code)
    _assert_no_receipt_read(statements)
    _assert_read_only(statements)
    assert _db_image(db) == before


def test_missing_session_is_top_level_401_and_does_not_read_receipt(status_api):
    _app, client, db = status_api
    meta = _metadata(db)
    client.cookies.clear()
    before = _db_image(db)
    with _trace(db) as statements:
        response = _get(client, "op-no-session", meta["epoch"])
    _assert_error(response, 401, "auth_required")
    _assert_no_receipt_read(statements)
    _assert_read_only(statements)
    assert _db_image(db) == before


def test_absent_metadata_is_409_without_lazy_creation_or_receipt_read(status_api):
    _app, client, db = status_api
    # 明确的缺元数据存储夹具；不通过 metadata() 帮被测 GET 补行。
    with db._lock:
        db._conn.execute("DELETE FROM sync_metadata")
        db._conn.commit()
    before = _db_image(db)
    assert before["sync_metadata"] == []
    with _trace(db) as statements:
        response = _get(client, "op-no-metadata", "uninitialized-epoch")
    _assert_error(response, 409, "epoch_changed")
    _assert_no_receipt_read(statements)
    _assert_read_only(statements)
    assert _db_image(db) == before


@pytest.mark.parametrize("applied", [True, False])
def test_complete_applied_receipt_is_stable_and_uses_one_read_snapshot(status_api, monkeypatch, applied):
    _app, client, db = status_api
    seeded = _seed(db)
    op_id = "op-stored-write" if applied else "op-stored-ensure"
    result = _applied(_proof(db, op_id=op_id, entity_type="draft",
                             entity_id=seeded["diary"]["id"], applied=applied))
    _store(db, result)
    original = db.read_snapshot
    depth = 0
    snapshots = 0
    observed = []

    @contextmanager
    def tracked_snapshot():
        nonlocal depth, snapshots
        with original():
            depth += 1
            snapshots += 1
            try:
                yield
            finally:
                depth -= 1

    def trace(sql):
        if sql.lstrip().upper().startswith("SELECT") and any(
            table in sql.lower() for table in
            ("sync_metadata", "sync_operation_receipts", "sync_entity_registry")
        ):
            observed.append((sql, depth))

    before = _db_image(db)
    monkeypatch.setattr(db, "read_snapshot", tracked_snapshot)
    db._conn.set_trace_callback(trace)
    try:
        first = _get(client, op_id, seeded["meta"]["epoch"])
        second = _get(client, op_id, seeded["meta"]["epoch"])
    finally:
        db._conn.set_trace_callback(None)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() == result
    assert first.content == second.content
    _schema("OperationStatusResponse", first.json())
    assert snapshots == 2
    assert observed and all(active == 1 for _sql, active in observed)
    for table in ("sync_metadata", "sync_operation_receipts", "sync_entity_registry"):
        assert any(table in sql.lower() for sql, _active in observed)
    assert _db_image(db) == before


def test_old_row_epoch_is_unknown_but_owner_mismatch_takes_priority(status_api):
    _app, client, db = status_api
    meta = _metadata(db)
    old = _rejected("op-old-epoch-row")
    _store(db, old, row_overrides={"epoch": "old-row-epoch", "result_json": MARKER})
    foreign = _rejected("op-foreign-owner")
    _store(db, foreign, row_overrides={
        "owner_id": "another-owner", "epoch": "old-row-epoch", "result_json": MARKER,
    })
    before = _db_image(db)
    first = _get(client, old["op_id"], meta["epoch"])
    assert first.status_code == 200
    assert first.json() == {"op_id": old["op_id"], "state": "unknown", "receipt": None, "error": None}
    _schema("OperationStatusResponse", first.json())
    _assert_error(_get(client, foreign["op_id"], meta["epoch"]), 500, "internal_error")
    assert _db_image(db) == before


@pytest.mark.parametrize("applied", [True, False])
def test_applied_receipt_without_target_registry_fails_closed(status_api, applied):
    _app, client, db = status_api
    seeded = _seed(db)
    proof = _proof(db, op_id="op-missing-registry", entity_type="draft",
                   entity_id=seeded["diary"]["id"], applied=applied)
    proof["entity_ref"]["entity_id"] = "never-registered-synthetic-target"
    _store(db, _applied(proof))
    before = _db_image(db)
    _assert_error(_get(client, proof["op_id"], seeded["meta"]["epoch"]), 500, "internal_error")
    assert _db_image(db) == before


@pytest.mark.parametrize("corruption", [
    "legacy-three-fields", "not-object", "bad-json", "extra-result-body", "extra-receipt-body",
    "stored-unknown", "result-op-id", "receipt-op-id", "request-hash", "applied-column",
    "result-version", "committed-seq", "entity-ref", "row-state", "bool-version",
    "null-receipt-with-version", "wrong-deleted-code", "wrong-invalidated-code", "wrong-conflict-code",
])
def test_malformed_or_inconsistent_storage_is_sanitized_500(status_api, corruption):
    _app, client, db = status_api
    seeded = _seed(db)
    op_id = "op-malformed-storage"
    result = _applied(_proof(db, op_id=op_id, entity_type="draft", entity_id=seeded["diary"]["id"]))
    overrides = {}
    if corruption == "legacy-three-fields":
        receipt = result["receipt"]
        result = {key: receipt[key] for key in ("applied", "result_version", "committed_seq")}
    elif corruption == "not-object":
        result = [MARKER]
    elif corruption == "bad-json":
        overrides["result_json"] = MARKER
    elif corruption == "extra-result-body":
        result["body"] = MARKER
    elif corruption == "extra-receipt-body":
        result["receipt"]["body"] = MARKER
    elif corruption == "stored-unknown":
        result["state"] = "unknown"
        overrides["state"] = "applied"
    elif corruption == "result-op-id":
        result["op_id"] = "op-other-result"
    elif corruption == "receipt-op-id":
        result["receipt"]["op_id"] = "op-other-receipt"
    elif corruption == "request-hash":
        overrides["request_hash"] = _sha("different-stored-request")
    elif corruption == "applied-column":
        overrides["applied"] = 0
    elif corruption == "result-version":
        overrides["entity_version"] = result["receipt"]["result_version"] + 1
    elif corruption == "committed-seq":
        overrides["committed_seq"] = result["receipt"]["committed_seq"] + 1
    elif corruption == "entity-ref":
        overrides["entity_id"] = "other-synthetic-target"
    elif corruption == "row-state":
        overrides["state"] = "conflict"
    elif corruption == "bool-version":
        result["receipt"]["result_version"] = True
    elif corruption == "null-receipt-with-version":
        result = _rejected(op_id)
        overrides["entity_version"] = 1
    elif corruption in {"wrong-deleted-code", "wrong-invalidated-code"}:
        result = _rejected(op_id, state="deleted" if "deleted" in corruption else "invalidated")
        result["error"]["code"] = "version_conflict"
    elif corruption == "wrong-conflict-code":
        result = _rejected(op_id)
        result["error"]["code"] = "entity_deleted"
    _store(db, result, op_id=op_id, row_overrides=overrides)
    before = _db_image(db)
    with _trace(db) as statements:
        response = _get(client, op_id, seeded["meta"]["epoch"])
    _assert_error(response, 500, "internal_error")
    _assert_read_only(statements)
    assert _db_image(db) == before


@pytest.mark.parametrize("boundary", ["session", "route"])
def test_unexpected_errors_are_top_level_and_do_not_expose_exception(status_api, monkeypatch, boundary):
    _app, client, db = status_api
    meta = _metadata(db)

    def failure(*_args, **_kwargs):
        raise RuntimeError(f"{MARKER}: SQL SELECT private_body FROM hidden_table")

    if boundary == "session":
        monkeypatch.setattr(db, "get_session", failure)
    else:
        monkeypatch.setattr(service, "read_operation_status", failure)
    before = _db_image(db)
    response = _get(client, "op-sanitized-fault", meta["epoch"])
    _assert_error(response, 500, "internal_error")
    assert "hidden_table" not in response.text and "RuntimeError" not in response.text
    assert _db_image(db) == before


def test_real_withdraw_overlays_true_and_ensure_false_but_keeps_rejection(status_api):
    _app, client, db = status_api
    seeded = _seed(db, candidate=True)
    target = seeded["candidate_id"]
    originals = []
    for applied in (True, False):
        op_id = "op-withdraw-written" if applied else "op-withdraw-ensure"
        value = _applied(_proof(db, op_id=op_id, entity_type="candidate", entity_id=target, applied=applied))
        _store(db, value)
        originals.append(value)
    rejection = _rejected("op-withdraw-rejected")
    _store(db, rejection, entity_type="candidate", entity_id=target)
    rows_before = {value["op_id"]: _stored_row(db, value["op_id"]) for value in [*originals, rejection]}
    diary_id = seeded["diary"]["id"]
    response = client.post(f"/api/diaries/{diary_id}/withdraw", json={
        "expected_version": _registry(db, "diary", diary_id)["entity_version"],
        "reason": "合成撤回控制",
    })
    assert response.status_code == 200, response.text
    assert _registry(db, "candidate", target)["lifecycle"] == "invalidated"
    before = _db_image(db)
    for original in originals:
        response = _get(client, original["op_id"], seeded["meta"]["epoch"])
        assert response.status_code == 200, response.text
        value = response.json()
        _schema("OperationStatusResponse", value)
        assert value["state"] == "invalidated"
        assert value["error"]["code"] == "source_invalidated"
        assert value["receipt"] == original["receipt"]
        assert _get(client, original["op_id"], seeded["meta"]["epoch"]).content == response.content
        assert _stored_row(db, original["op_id"]) == rows_before[original["op_id"]]
    assert _get(client, rejection["op_id"], seeded["meta"]["epoch"]).json() == rejection
    assert _stored_row(db, rejection["op_id"]) == rows_before[rejection["op_id"]]
    assert _db_image(db) == before


@pytest.mark.parametrize("scope", ["all", "content_only"])
def test_real_purge_keeps_complete_proof_ensure_and_rejections_and_scrubs_legacy(status_api, scope):
    _app, client, db = status_api
    from server.judgments.repository import JudgmentRepository

    seeded = _seed(db)
    diary_id = seeded["diary"]["id"]
    run = JudgmentRepository(db).create_run(
        owner_id="pensieve", revision_id=seeded["revision"]["id"],
        capture_mode="freeform", recipe_version="synthetic-status-proof",
    )
    written = _applied(_proof(
        db, op_id="op-purge-written", entity_type="draft", entity_id=diary_id,
        revision_id=seeded["revision"]["id"], run_id=run["id"],
    ))
    ensure = _applied(_proof(
        db, op_id="op-purge-ensure", entity_type="draft", entity_id=diary_id, applied=False,
    ))
    for result in (written, ensure):
        _store(db, result)
    rejections = [_rejected(f"op-purge-{state}", state=state)
                  for state in ("conflict", "rejected", "invalidated", "deleted")]
    for result in rejections:
        _store(db, result, entity_type="draft", entity_id=diary_id)
    legacy_id = "op-purge-legacy"
    legacy_proof = _proof(db, op_id=legacy_id, entity_type="draft", entity_id=diary_id)
    _store(db, {"preview": MARKER}, op_id=legacy_id, row_overrides={
        "state": "applied", "applied": 1, "request_hash": legacy_proof["request_hash"],
        "entity_type": "draft", "entity_id": diary_id,
        "entity_version": legacy_proof["result_version"], "committed_seq": legacy_proof["committed_seq"],
    })
    stable_before = {result["op_id"]: _stored_row(db, result["op_id"])
                     for result in [ensure, *rejections]}
    response = client.post(f"/api/diaries/{diary_id}/purge", json={
        "scope": scope, "confirm": True,
        "expected_version": _registry(db, "diary", diary_id)["entity_version"],
    })
    assert response.status_code == 200, response.text
    assert _registry(db, "draft", diary_id)["lifecycle"] == "deleted"
    stored = _stored_row(db, written["op_id"])
    bodyless = json.loads(stored["result_json"])
    _schema("OperationResult", bodyless)
    assert stored["state"] == bodyless["state"] == "deleted"
    assert stored["applied"] == 1
    expected = {**written["receipt"], "deleted": True, "revision_id": None, "run_id": None}
    assert bodyless["receipt"] == expected
    assert bodyless["error"]["code"] == "entity_deleted"
    for key in ("request_hash", "entity_version", "committed_seq"):
        original_key = "result_version" if key == "entity_version" else key
        assert stored[key] == written["receipt"][original_key]
    if scope == "all":
        assert db._conn.execute("SELECT COUNT(*) FROM diary_revisions WHERE id=?",
                                (seeded["revision"]["id"],)).fetchone()[0] == 0
        assert db._conn.execute("SELECT COUNT(*) FROM processing_runs WHERE id=?",
                                (run["id"],)).fetchone()[0] == 0
    assert MARKER not in _stored_row(db, legacy_id)["result_json"]
    before = _db_image(db)
    first = _get(client, written["op_id"], seeded["meta"]["epoch"])
    assert first.status_code == 200 and first.json() == bodyless
    assert _get(client, written["op_id"], seeded["meta"]["epoch"]).content == first.content
    ensured = _get(client, ensure["op_id"], seeded["meta"]["epoch"])
    assert ensured.status_code == 200
    ensured_value = ensured.json()
    _schema("OperationStatusResponse", ensured_value)
    assert ensured_value["state"] == "deleted"
    assert ensured_value["receipt"] == {**ensure["receipt"], "deleted": True}
    assert ensured_value["error"]["code"] == "entity_deleted"
    for result in rejections:
        assert _get(client, result["op_id"], seeded["meta"]["epoch"]).json() == result
    for result in [ensure, *rejections]:
        row = _stored_row(db, result["op_id"])
        # purge允许canonical重编码；逻辑结果与最小证明列必须原样保持。
        assert json.loads(row["result_json"]) == json.loads(stable_before[result["op_id"]]["result_json"])
        assert {key: row[key] for key in ("state", "applied", "entity_version", "committed_seq", "request_hash")} == {
            key: stable_before[result["op_id"]][key]
            for key in ("state", "applied", "entity_version", "committed_seq", "request_hash")
        }
    _assert_error(_get(client, legacy_id, seeded["meta"]["epoch"]), 500, "internal_error")
    assert _db_image(db) == before


def test_live_openapi_declares_status_parameters_and_top_level_error_shapes(status_api):
    app, _client, _db = status_api
    document = app.openapi()
    route = document["paths"][STATUS_PATH]["get"]
    parameters = {(item["in"], item["name"]): item for item in route["parameters"]}
    op = parameters[("path", "op_id")]
    assert op["required"] is True
    assert op["schema"]["type"] == "string"
    assert (op["schema"]["minLength"], op["schema"]["maxLength"]) == (8, 64)
    for name in ("contract_version", "epoch"):
        parameter = parameters[("query", name)]
        assert parameter["required"] is True
        assert parameter["schema"]["type"] == "string"
        assert parameter["schema"]["minLength"] >= 1
    assert parameters[("query", "contract_version")]["schema"]["const"] == CONTRACT_VERSION
    assert route["responses"]["200"]["content"]["application/json"]["schema"]["$ref"].endswith(
        "/OperationStatusResponse"
    )
    for status in ("400", "401", "409", "500"):
        response = route["responses"][status]
        if "$ref" in response:
            response = document["components"]["responses"][response["$ref"].rsplit("/", 1)[1]]
        assert response["content"]["application/json"]["schema"]["$ref"].endswith("/MobileSyncError")
    assert "422" not in route["responses"]
    for name in ("OperationStatusResponse", "OperationResult", "OperationReceipt", "MobileSyncError"):
        assert document["components"]["schemas"][name] == CONTRACT["components"]["schemas"][name]


# —— 真实 POST 提交（本批）：草稿创建/更新/清空、离线映射、回执与故障回滚 ——
#
# 下面每个用例都走真实 `POST /api/mobile-sync/operations`：业务行、变化日志与
# 回执由同一次提交写入，拒绝/ensure/no-op 也由真实读取验证，不再手工插回执。

OPS_PATH = "/api/mobile-sync/operations"
REQUEST_VALIDATOR = Draft202012Validator({
    "$ref": "#/components/schemas/OperationsRequest",
    "components": CONTRACT["components"],
})


def _op(
    op_id, *, entity_id=None, expected_version=0, client_entity_id=None,
    diary_date=None, diary_generation=None, body="", accepted_spans=None,
    device_id="synthetic-android", depends_on=None, type_="save_draft",
):
    return {
        "op_id": op_id,
        "type": type_,
        "entity_id": entity_id,
        "expected_version": expected_version,
        "client_entity_id": client_entity_id,
        "diary_date": diary_date,
        "diary_generation": diary_generation,
        "payload": {
            "body": body,
            "accepted_spans": list(accepted_spans or []),
            "device_id": device_id,
        },
        "depends_on": list(depends_on or []),
    }


def _request(epoch, op):
    return {"contract_version": CONTRACT_VERSION, "epoch": epoch, "operations": [op]}


def _post(client, epoch, op):
    body = _request(epoch, op)
    # 先证明测试自己的信封是合法冻结请求，400 才说明是 feature/CAS 拒绝。
    assert REQUEST_VALIDATOR.is_valid(body), REQUEST_VALIDATOR.iter_errors(body)
    return client.post(OPS_PATH, json=body)


def _result(response, *, status=200):
    assert response.status_code == status, response.text
    return _result_value(response.json())


def _result_value(value):
    _schema("OperationsResponse", value)
    assert value["contract_version"] == CONTRACT_VERSION
    assert len(value["results"]) == 1
    return value["results"]


def _next_generation(db, diary_date):
    return detail_store.next_date_generation(db._conn, "pensieve", diary_date)


def test_submit_create_update_clear_noop_and_utf16_spans_are_real_writes(status_api):
    _app, client, db = status_api
    meta = _metadata(db)
    epoch = meta["epoch"]
    date = "2026-10-18"
    create = _op(
        "op-submit-create", client_entity_id="cli-submit-create", diary_date=date,
        diary_generation=_next_generation(db, date), body="第一版记录",
    )
    [created] = _result(_post(client, epoch, create))
    _schema("OperationResult", created)
    assert created["state"] == "applied" and created["error"] is None
    receipt = created["receipt"]
    assert receipt["applied"] is True and receipt["deleted"] is False
    assert receipt["result_version"] == 1 and receipt["entity_generation"] == 1
    assert receipt["entity_ref"]["entity_type"] == "draft"
    assert receipt["client_entity_id"] == "cli-submit-create"
    diary_id = receipt["entity_ref"]["entity_id"]
    # 真实业务行：日记正文、首稿、离线映射、回执同时可见。
    assert db.get_diary_by_date(date)["id"] == diary_id
    assert db.get_draft(diary_id)["body"] == "第一版记录"
    mapping = db._conn.execute(
        "SELECT entity_type, entity_id FROM sync_client_entity_ids"
        " WHERE owner_id='pensieve' AND client_entity_id='cli-submit-create'"
    ).fetchone()
    assert (mapping["entity_type"], mapping["entity_id"]) == ("draft", diary_id)
    stored = _stored_row(db, "op-submit-create")
    assert stored["applied"] == 1 and stored["entity_version"] == 1
    assert stored["committed_seq"] == receipt["committed_seq"] >= 1
    assert stored["entity_type"] == "draft" and stored["entity_id"] == diary_id
    assert db._conn.execute(
        "SELECT MAX(seq) FROM sync_changes WHERE entity_id=?", (diary_id,)
    ).fetchone()[0] == receipt["committed_seq"], "回执 seq 必须是本次事务组真实末 seq"

    body = "更新后的记录 😀"
    spans = [{"start": 7, "end": 9, "text": "😀", "suggestion_id": "sug-emoji"}]
    update = _op(
        "op-submit-update", entity_id=diary_id, expected_version=1,
        body=body, accepted_spans=spans, device_id=None,
    )
    [updated] = _result(_post(client, epoch, update))
    assert updated["state"] == "applied" and updated["receipt"]["applied"] is True
    assert updated["receipt"]["result_version"] == 2
    assert updated["receipt"]["committed_seq"] > receipt["committed_seq"]
    draft = db.get_draft(diary_id)
    assert draft["body"] == body and draft["device_id"] is None
    assert draft["accepted_spans"] == spans, "wire UTF-16 区间必须原样落业务列"

    # 只改 spans（正文相同）也是有效业务变更，不能当 no-op 早退。
    spans_only = _op(
        "op-submit-spans", entity_id=diary_id, expected_version=2, body=body,
        accepted_spans=[], device_id=None,
    )
    [spans_written] = _result(_post(client, epoch, spans_only))
    assert spans_written["state"] == "applied"
    assert spans_written["receipt"]["applied"] is True
    assert spans_written["receipt"]["result_version"] == 3
    assert db.get_draft(diary_id)["accepted_spans"] == []

    # 正文与 spans 都不变：无新 journal、不推进版本，applied=false 去重证明。
    before_changes = db._conn.execute("SELECT COUNT(*) FROM sync_changes").fetchone()[0]
    noop = _op(
        "op-submit-noop", entity_id=diary_id, expected_version=3,
        body=body, accepted_spans=[], device_id=None,
    )
    [unchanged] = _result(_post(client, epoch, noop))
    assert unchanged["state"] == "applied"
    assert unchanged["receipt"]["applied"] is False
    assert unchanged["receipt"]["result_version"] == 3
    assert db._conn.execute("SELECT COUNT(*) FROM sync_changes").fetchone()[0] == before_changes
    assert db.get_draft(diary_id)["draft_version"] == 3
    published = db._conn.execute("SELECT published_seq FROM sync_metadata WHERE id=1").fetchone()[0]
    assert unchanged["receipt"]["committed_seq"] == published
    status = _get(client, "op-submit-noop", epoch)
    assert status.status_code == 200 and status.json() == unchanged

    clear = _op("op-submit-clear", entity_id=diary_id, expected_version=3, body="")
    [cleared] = _result(_post(client, epoch, clear))
    assert cleared["state"] == "applied" and cleared["receipt"]["applied"] is True
    assert cleared["receipt"]["result_version"] == 4
    draft = db.get_draft(diary_id)
    assert draft["body"] == "" and draft["accepted_spans"] == []


def test_same_key_replay_survives_restart_and_reused_key_is_stable(status_api, tmp_path):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    date = "2026-10-18"
    create = _op(
        "op-restart-create", client_entity_id="cli-restart", diary_date=date,
        diary_generation=_next_generation(db, date), body="重启前提交的记录",
    )
    [first] = _result(_post(client, epoch, create))
    diary_id = first["receipt"]["entity_ref"]["entity_id"]

    # 另一条连接（等价进程重启后的同一 DB 文件）重放同一 op：不重新执行。
    restarted = Database(db.path)
    try:
        body = _request(epoch, create)
        replay = service.submit_operation(restarted, body=body)
        assert _result_value(replay)[0] == first
        assert restarted._conn.execute("SELECT COUNT(*) FROM diaries").fetchone()[0] == 1
        assert restarted._conn.execute(
            "SELECT draft_version FROM diary_drafts WHERE diary_id=?", (diary_id,)
        ).fetchone()[0] == 1
        reused = _op(
            "op-restart-create", client_entity_id="cli-restart", diary_date=date,
            diary_generation=_next_generation(restarted, date), body="不同正文",
        )
        [rejected] = _result_value(
            service.submit_operation(restarted, body=_request(epoch, reused))
        )
        assert rejected["state"] == "rejected"
        assert rejected["receipt"] is None
        assert rejected["error"]["code"] == "operation_key_reused"
        assert _stored_row(restarted, "op-restart-create") == _stored_row(db, "op-restart-create")
        assert db.get_draft(diary_id)["body"] == "重启前提交的记录"
        # 原行的 request_hash 与内容没有被覆盖，也没有第二行。
        assert restarted._conn.execute(
            "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id='op-restart-create'"
        ).fetchone()[0] == 1
    finally:
        restarted.close()


def test_two_connections_submit_same_key_write_once(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    date = "2026-10-19"
    op = _op(
        "op-two-connections", client_entity_id="cli-two-connections", diary_date=date,
        diary_generation=_next_generation(db, date), body="两连接竞争只写一次",
    )
    other = Database(db.path)
    barrier = threading.Barrier(2)
    results: list[dict] = []
    errors: list[BaseException] = []

    def worker(database):
        try:
            barrier.wait(timeout=10)
            results.append(service.submit_operation(database, body=_request(epoch, op)))
        except BaseException as exc:  # noqa: BLE001 - 失败必须原样回传断言
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(db,)),
               threading.Thread(target=worker, args=(other,))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    try:
        assert not errors, errors
        assert len(results) == 2
        for value in results:
            _schema("OperationsResponse", value)
            assert value["results"][0]["state"] == "applied"
            assert value["results"][0]["receipt"]["applied"] is True
        assert results[0] == results[1], "同 op 的竞争响应必须是同一存储回执"
        assert db._conn.execute("SELECT COUNT(*) FROM diaries WHERE diary_date=?", (date,)).fetchone()[0] == 1
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id='op-two-connections'"
        ).fetchone()[0] == 1
        diary_id = results[0]["results"][0]["receipt"]["entity_ref"]["entity_id"]
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE entity_type='draft' AND entity_id=?",
            (diary_id,),
        ).fetchone()[0] == 1
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_client_entity_ids WHERE client_entity_id='cli-two-connections'"
        ).fetchone()[0] == 1
    finally:
        other.close()


def test_ensure_keeps_confirmed_body_and_deleted_mapping_cannot_resurrect(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    date = "2026-10-20"
    client_id = "cli-ensure-map"
    create = _op(
        "op-ensure-create", client_entity_id=client_id, diary_date=date,
        diary_generation=_next_generation(db, date), body="离线第一版",
    )
    [created] = _result(_post(client, epoch, create))
    diary_id = created["receipt"]["entity_ref"]["entity_id"]
    update = _op(
        "op-ensure-confirm", entity_id=diary_id, expected_version=1, body="已被 200 确认的新草稿",
    )
    [confirmed] = _result(_post(client, epoch, update))
    assert confirmed["receipt"]["result_version"] == 2

    # 同 client_entity_id 的另一个 op：只返回同一实体，不覆盖已确认正文。
    before_changes = db._conn.execute("SELECT COUNT(*) FROM sync_changes").fetchone()[0]
    ensure = _op(
        "op-ensure-second", client_entity_id=client_id, diary_date=date,
        diary_generation=1, body="离线第一版", device_id="old-device",
    )
    [ensured] = _result(_post(client, epoch, ensure))
    assert ensured["state"] == "applied"
    assert ensured["receipt"]["applied"] is False
    assert ensured["receipt"]["entity_ref"]["entity_id"] == diary_id
    assert ensured["receipt"]["result_version"] == 2
    assert ensured["receipt"]["client_entity_id"] == client_id
    assert db.get_draft(diary_id)["body"] == "已被 200 确认的新草稿"
    assert db._conn.execute("SELECT COUNT(*) FROM sync_changes").fetchone()[0] == before_changes

    # 真实 purge 后旧映射不能复活；新 client_entity_id + 墓碑 generation+1 才可重建。
    diary_version = _registry(db, "diary", diary_id)["entity_version"]
    purged = client.post(f"/api/diaries/{diary_id}/purge", json={
        "scope": "all", "confirm": True, "expected_version": diary_version,
    })
    assert purged.status_code == 200, purged.text
    resurrection = _op(
        "op-ensure-resurrect", client_entity_id=client_id, diary_date=date,
        diary_generation=1, body="复活旧内容",
    )
    [deleted] = _result(_post(client, epoch, resurrection))
    assert deleted["state"] == "deleted" and deleted["receipt"] is None
    assert deleted["error"]["code"] == "entity_deleted"
    assert db.get_diary_by_date(date) is None
    assert db.get_draft(diary_id) is None
    # 拒绝结果可重放，且逐字段稳定。
    assert _get(client, "op-ensure-resurrect", epoch).json() == deleted

    recreate = _op(
        "op-ensure-recreate", client_entity_id="cli-ensure-map-b2", diary_date=date,
        diary_generation=_next_generation(db, date), body="明确重建的这一天",
    )
    [recreated] = _result(_post(client, epoch, recreate))
    assert recreated["state"] == "applied" and recreated["receipt"]["applied"] is True
    assert recreated["receipt"]["entity_ref"]["entity_id"] != diary_id
    assert recreated["receipt"]["entity_generation"] == 2


def test_stable_conflict_and_generation_stale_are_persisted_and_replayed(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    date = "2026-10-20"
    create = _op(
        "op-stable-create", client_entity_id="cli-stable", diary_date=date,
        diary_generation=_next_generation(db, date), body="稳定拒绝来源",
    )
    [created] = _result(_post(client, epoch, create))
    diary_id = created["receipt"]["entity_ref"]["entity_id"]
    before = db.get_draft(diary_id)["body"]

    conflict = _op(
        "op-stable-conflict", entity_id=diary_id, expected_version=99, body="不该落库的正文",
    )
    [rejected] = _result(_post(client, epoch, conflict))
    assert rejected["state"] == "conflict" and rejected["receipt"] is None
    assert rejected["error"]["code"] == "version_conflict"
    assert rejected["error"]["current_version"] == 1
    assert db.get_draft(diary_id)["body"] == before
    assert _get(client, "op-stable-conflict", epoch).json() == rejected
    assert _stored_row(db, "op-stable-conflict")["state"] == "conflict"
    assert _stored_row(db, "op-stable-conflict")["applied"] == 0

    diary_version = _registry(db, "diary", diary_id)["entity_version"]
    purged = client.post(f"/api/diaries/{diary_id}/purge", json={
        "scope": "all", "confirm": True, "expected_version": diary_version,
    })
    assert purged.status_code == 200, purged.text
    stale = _op(
        "op-stable-stale", client_entity_id="cli-stale-new", diary_date=date,
        diary_generation=1, body="旧 generation",
    )
    [stale_result] = _result(_post(client, epoch, stale))
    assert stale_result["state"] == "conflict"
    assert stale_result["error"]["code"] == "generation_stale"
    assert stale_result["error"]["current_generation"] == 2
    assert _get(client, "op-stable-stale", epoch).json() == stale_result

    # 契约 pattern 只约束形状；真实日期解析沿用旧路由 helper。
    bad_date = _op(
        "op-stable-date", client_entity_id="cli-bad-date",
        diary_date="2026-02-30", diary_generation=1, body="非法日期",
    )
    [bad] = _result(_post(client, epoch, bad_date))
    assert bad["state"] == "rejected" and bad["receipt"] is None
    assert bad["error"]["code"] == "invalid_request"
    assert db.get_diary_by_date("2026-02-30") is None


def test_dependencies_need_historical_success(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    date = "2026-10-21"
    create = _op(
        "op-dep-create", client_entity_id="cli-dep", diary_date=date,
        diary_generation=_next_generation(db, date), body="依赖来源",
    )
    [created] = _result(_post(client, epoch, create))
    diary_id = created["receipt"]["entity_ref"]["entity_id"]

    unknown = _op(
        "op-dep-unknown", entity_id=diary_id, expected_version=1,
        body="未知依赖", depends_on=["op-dep-missing"],
    )
    before = _db_image(db)
    unknown_response = _post(client, epoch, unknown)
    _assert_error(unknown_response, 400, "invalid_request")
    assert _db_image(db) == before, "未满足依赖不得写业务/回执"

    conflict = _op(
        "op-dep-conflict", entity_id=diary_id, expected_version=99, body="拒绝依赖",
    )
    [rejected] = _result(_post(client, epoch, conflict))
    assert rejected["state"] == "conflict"
    denied = _op(
        "op-dep-denied", entity_id=diary_id, expected_version=1,
        body="依赖原拒绝", depends_on=["op-dep-conflict"],
    )
    denied_response = _post(client, epoch, denied)
    _assert_error(denied_response, 400, "invalid_request")
    assert db._conn.execute(
        "SELECT 1 FROM sync_operation_receipts WHERE op_id='op-dep-denied'"
    ).fetchone() is None

    satisfied = _op(
        "op-dep-applied", entity_id=diary_id, expected_version=1,
        body="依赖已成功", depends_on=["op-dep-create"],
    )
    [applied] = _result(_post(client, epoch, satisfied))
    assert applied["state"] == "applied" and applied["receipt"]["applied"] is True
    # 已提交 op 的依赖后来失效也不阻止同键重放（不重新解析 depends_on）。
    assert _get(client, "op-dep-applied", epoch).json() == applied


# 目标枚举的 11 类已全部公告（第 9 批接入 dataset_export_create 两域）。
# 未公告类型的请求级拒绝仍要真实覆盖，因此这里显式撤下该类公告后再提交
# 合法信封：拒绝必须发生在写边界前，不产生任何业务行或回执。
_UNANNOUNCED = [
    ("dataset_export_create", {
        "export_domain": "personal",
        "format": "personal-jsonl",
        "membership_hash": None,
        "expected_eligibility_version": 0,
    }, None, 0, None),
]


@pytest.mark.parametrize("type_,payload,entity_id,expected_version,client_entity_id", _UNANNOUNCED)
def test_unannounced_operation_types_are_request_level_rejections(
    status_api, monkeypatch, type_, payload, entity_id, expected_version, client_entity_id
):
    from server.sync.schema import FEATURES

    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    monkeypatch.setattr(
        service, "FEATURES", tuple(name for name in FEATURES if name != type_)
    )
    op = _op(
        f"op-unannounced-{type_}", type_=type_, entity_id=entity_id,
        expected_version=expected_version, client_entity_id=client_entity_id,
    )
    op["payload"] = payload
    body = _request(epoch, op)
    assert REQUEST_VALIDATOR.is_valid(body), list(REQUEST_VALIDATOR.iter_errors(body))
    before = _db_image(db)
    response = client.post(OPS_PATH, json=body)
    _assert_error(response, 400, "invalid_request")
    assert _db_image(db) == before, "未公告类型不得执行或写回执"


def test_feature_withdrawal_keeps_known_replay_but_blocks_new_ops(status_api, monkeypatch):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    date = "2026-10-22"
    create = _op(
        "op-feature-create", client_entity_id="cli-feature", diary_date=date,
        diary_generation=_next_generation(db, date), body="撤下前的提交",
    )
    [created] = _result(_post(client, epoch, create))
    monkeypatch.setattr(service, "FEATURES", ())
    # 已知 op 重放与 GET 不受公告集合影响。
    [replayed] = _result(_post(client, epoch, create))
    assert replayed == created
    assert _get(client, "op-feature-create", epoch).json() == created
    blocked = _op("op-feature-new", entity_id=created["receipt"]["entity_ref"]["entity_id"],
                  expected_version=1, body="撤下后的新请求")
    response = _post(client, epoch, blocked)
    _assert_error(response, 400, "invalid_request")
    assert db._conn.execute(
        "SELECT 1 FROM sync_operation_receipts WHERE op_id='op-feature-new'"
    ).fetchone() is None


FLUSH_FAILURE_TRIGGER = (
    "CREATE TRIGGER probe_op_flush_failure BEFORE UPDATE OF group_size ON sync_changes"
    " BEGIN SELECT RAISE(FAIL, 'synthetic-operation-flush-failure'); END"
)
RECEIPT_FAILURE_TRIGGER = (
    "CREATE TRIGGER probe_op_receipt_failure BEFORE INSERT ON sync_operation_receipts"
    " BEGIN SELECT RAISE(FAIL, 'synthetic-operation-receipt-failure'); END"
)


def test_unknown_exception_flush_release_and_receipt_failures_roll_back(status_api, monkeypatch):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]

    # 1) 未预期异常：不持久化为领域拒绝，业务/回执全无。
    date = "2026-10-23"
    op = _op("op-failure-unknown", client_entity_id="cli-unknown-failure", diary_date=date,
             diary_generation=_next_generation(db, date), body="未预期异常正文")
    before = _db_image(db)

    def explode(*_args, **_kwargs):
        raise RuntimeError(MARKER)

    monkeypatch.setattr(Database, "insert_diary", explode)
    response = _post(client, epoch, op)
    _assert_error(response, 500, "internal_error")
    assert _db_image(db) == before
    monkeypatch.undo()
    [recovered] = _result(_post(client, epoch, op))
    assert recovered["state"] == "applied", "回滚后同一 op 必须能重新执行"

    # 2) 外层 flush 失败：业务/journal/回执一起回滚。
    date = "2026-10-24"
    op = _op("op-failure-flush", client_entity_id="cli-flush-failure", diary_date=date,
             diary_generation=_next_generation(db, date), body="flush 失败正文")
    db._conn.execute(FLUSH_FAILURE_TRIGGER)
    try:
        before = _db_image(db)
        response = _post(client, epoch, op)
        _assert_error(response, 500, "internal_error")
        assert _db_image(db) == before
    finally:
        db._conn.execute("DROP TRIGGER probe_op_flush_failure")
        db._commit()
    [after_flush] = _result(_post(client, epoch, op))
    assert after_flush["state"] == "applied"

    # 3) 外层 RELEASE 失败：同样不提交；连接清理后下一次写正常。
    date = "2026-10-25"
    op = _op("op-failure-release", client_entity_id="cli-release-failure", diary_date=date,
             diary_generation=_next_generation(db, date), body="RELEASE 失败正文")

    def deny_outer_release(action, first, second, database, source):
        if action == sqlite3.SQLITE_SAVEPOINT and first == "RELEASE" and second == "business_0":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    before = _db_image(db)
    db._conn.set_authorizer(deny_outer_release)
    try:
        response = _post(client, epoch, op)
    finally:
        db._conn.set_authorizer(None)
    _assert_error(response, 500, "internal_error")
    assert _db_image(db) == before
    assert not db._conn.in_transaction and db._transaction_depth == 0 and db._journal is None
    [after_release] = _result(_post(client, epoch, op))
    assert after_release["state"] == "applied"

    # 4) 回执写入失败：业务行与 client_entity_id 映射必须原子回滚。
    date = "2026-10-26"
    op = _op("op-failure-receipt", client_entity_id="cli-receipt-failure", diary_date=date,
             diary_generation=_next_generation(db, date), body="回执失败正文")
    db._conn.execute(RECEIPT_FAILURE_TRIGGER)
    try:
        before = _db_image(db)
        response = _post(client, epoch, op)
        _assert_error(response, 500, "internal_error")
        assert _db_image(db) == before, "业务行/映射/回执必须同生共死"
        assert db.get_diary_by_date(date) is None
        assert db._conn.execute(
            "SELECT 1 FROM sync_client_entity_ids WHERE client_entity_id='cli-receipt-failure'"
        ).fetchone() is None
    finally:
        db._conn.execute("DROP TRIGGER probe_op_receipt_failure")
        db._commit()
    [after_receipt] = _result(_post(client, epoch, op))
    assert after_receipt["state"] == "applied"
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_client_entity_ids WHERE client_entity_id='cli-receipt-failure'"
    ).fetchone()[0] == 1


def test_inner_cleanup_failure_does_not_persist_a_rejection(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    date = "2026-10-27"
    create = _op("op-cleanup-create", client_entity_id="cli-cleanup", diary_date=date,
                 diary_generation=_next_generation(db, date), body="清理失败来源")
    [created] = _result(_post(client, epoch, create))
    diary_id = created["receipt"]["entity_ref"]["entity_id"]
    conflict = _op("op-cleanup-conflict", entity_id=diary_id, expected_version=99,
                   body="内层清理失败")
    denied = []

    def deny_inner_rollback(action, first, second, database, source):
        # 外层是 business_0，内层 SAVEPOINT 是 business_1：只拒绝内层回滚。
        if (action == sqlite3.SQLITE_SAVEPOINT and first == "ROLLBACK"
                and second == "business_1" and not denied):
            denied.append(second)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    db._conn.set_authorizer(deny_inner_rollback)
    try:
        response = _post(client, epoch, conflict)
    finally:
        db._conn.set_authorizer(None)
    assert len(denied) == 1, "必须命中内层 SAVEPOINT 的真实 ROLLBACK"
    _assert_error(response, 500, "internal_error")
    assert db._conn.execute(
        "SELECT 1 FROM sync_operation_receipts WHERE op_id='op-cleanup-conflict'"
    ).fetchone() is None, "内层清理失败时不得补写拒绝回执"
    assert db.get_draft(diary_id)["body"] == "清理失败来源"
    assert not db._conn.in_transaction


def test_noop_receipt_committed_seq_zero_on_legacy_database(tmp_path, monkeypatch):
    from tests.test_mobile_sync_migration import make_v5_database

    path, _diary_id = make_v5_database(tmp_path, monkeypatch, name="legacy-noop.db")
    db = Database(path)
    try:
        meta = SyncRepository(db).metadata()  # capabilities 会先建主体，POST 不惰性创建
        draft = db.get_draft(db.get_diary_by_date("2026-10-16")["id"])
    finally:
        db.close()
    app = create_app(db_path=path, auth_password=PASSWORD, plugins=(mobile_sync_plugin,))
    try:
        with TestClient(app) as client:
            assert client.post("/api/login", json={"password": PASSWORD}).status_code == 200
            assert app.state.db._conn.execute(
                "SELECT published_seq FROM sync_metadata WHERE id=1"
            ).fetchone()[0] == 0
            op = _op("op-legacy-noop", entity_id=draft["diary_id"],
                     expected_version=draft["draft_version"], body=draft["body"])
            before = _db_image(app.state.db)
            _assert_error(_post(client, "old-request-epoch", op), 409, "epoch_changed")
            assert _db_image(app.state.db) == before, "旧 epoch 不得 bootstrap 或写回执"
            assert SyncRepository(app.state.db).read_state()["ready"] is False
            [result] = _result(_post(client, meta["epoch"], op))
            assert SyncRepository(app.state.db).read_state()["ready"] is False
            assert _registry(app.state.db, "draft", draft["diary_id"])["entity_version"] == 1
            assert app.state.db._conn.execute(
                "SELECT COUNT(*) FROM sync_entity_details WHERE entity_type='draft' AND entity_id=?",
                (draft["diary_id"],),
            ).fetchone()[0] == 0, "no-op must not freeze an unjournaled body"
            assert result["state"] == "applied"
            assert result["receipt"]["applied"] is False
            assert result["receipt"]["committed_seq"] == 0, "空库已确认水位为 0"
            assert result["receipt"]["result_version"] == draft["draft_version"]
            assert _stored_row(app.state.db, "op-legacy-noop")["committed_seq"] == 0
            status = _get(client, "op-legacy-noop", meta["epoch"])
            assert status.status_code == 200 and status.json() == result
            assert SyncRepository(app.state.db).ensure_read_model()["ready"] is True
            assert _get(client, "op-legacy-noop", meta["epoch"]).json() == result
    finally:
        app.state.db.close()


def test_operation_status_reads_one_snapshot_across_connections(status_api):
    _app, client, db = status_api
    seeded = _seed(db)
    meta = _metadata(db)
    proof = _proof(db, op_id="op-snapshot-isolation", entity_type="draft",
                   entity_id=seeded["diary"]["id"])
    _store(db, _applied(proof))
    writer = sqlite3.connect(db.path, timeout=0.0, isolation_level=None)
    update = (
        "UPDATE sync_entity_registry SET lifecycle='invalidated'"
        " WHERE owner_id='pensieve' AND entity_type='draft' AND entity_id=?"
    )
    try:
        with db.read_snapshot():
            during = service.read_operation_status(
                db, op_id=proof["op_id"], contract_version=CONTRACT_VERSION,
                epoch=meta["epoch"],
            )
            assert during["state"] == "applied"
            # WAL 下写者不被读快照阻塞：它可以立即提交，但同一读事务仍看旧状态，
            # 不会出现“读到一半换成新生命周期”的撕裂。
            writer.execute(update, (seeded["diary"]["id"],))
            still = service.read_operation_status(
                db, op_id=proof["op_id"], contract_version=CONTRACT_VERSION,
                epoch=meta["epoch"],
            )
            assert still == during
        # 快照结束后同一读取看到新生命周期。
        after = service.read_operation_status(
            db, op_id=proof["op_id"], contract_version=CONTRACT_VERSION,
            epoch=meta["epoch"],
        )
        assert after["state"] == "invalidated"
        assert after["receipt"]["applied"] is True
    finally:
        writer.close()


@pytest.mark.parametrize("different_body", [False, True])
@pytest.mark.parametrize("foreign_owner", [False, True])
def test_submit_row_identity_precedes_hash_and_result(status_api, different_body, foreign_owner):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    op = _op("op-row-identity", client_entity_id="cli-row-identity",
             diary_date="2026-10-28", diary_generation=1, body="original")
    _result(_post(client, epoch, op))
    with db.transaction():
        db._conn.execute(
            "UPDATE sync_operation_receipts SET epoch=?, owner_id=?, result_json=? WHERE op_id=?",
            ("old-row-epoch", "another-owner" if foreign_owner else "pensieve", MARKER, op["op_id"]),
        )
    before = _db_image(db)
    if different_body:
        op["payload"]["body"] = "changed"
    response = _post(client, epoch, op)
    _assert_error(response, 500 if foreign_owner else 409,
                  "internal_error" if foreign_owner else "epoch_changed")
    assert "current_version" not in response.text and MARKER not in response.text
    assert _db_image(db) == before


# —— 真实 capture 操作（本批）：共享领域入口、两套 kind、来源叠加与故障回滚 ——
#
# 全部用例走真实 `POST /api/mobile-sync/operations`；旧 `/capture` 只在“两套 kind
# 隔离”用例里作为真实旧入口出现。应用不启动 writing worker，capture 只排队。

CAPTURE_BODY = "合成 capture：今天在阳台读完一章，记下两句。"
TEMPLATE_BODY = (
    "【开头】\n日期：2026-10-21\n一句话：模板记录\n\n"
    "【状态】\n精力：好\n心情：平静\n\n"
    "【内容】\n模板正文，只有一句。\n"
)


def _capture_op(op_id, *, diary_id, expected_version, body=CAPTURE_BODY,
                capture_mode="freeform", accepted_spans=None, depends_on=None):
    return {
        "op_id": op_id,
        "type": "capture",
        "entity_id": diary_id,
        "expected_version": expected_version,
        "client_entity_id": None,
        "diary_date": None,
        "diary_generation": None,
        "payload": {
            "body": body,
            "capture_mode": capture_mode,
            "accepted_spans": list(accepted_spans or []),
        },
        "depends_on": list(depends_on or []),
    }


def _ops_business_key(op_id: str) -> str:
    """独立复算 ops capture 的合成业务键（与实现同一 canonical 口径）。"""
    return hashlib.sha256(json.dumps(
        ["pensieve-mobile-op-capture", op_id],
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def _domain_receipt_key(diary_id: str, idempotency_key: str) -> str:
    """独立复算领域回执键：旧口径 `sha256(json(['pensieve', diary_id, key]))`。"""
    return hashlib.sha256(
        json.dumps(["pensieve", diary_id, idempotency_key]).encode()
    ).hexdigest()


def _capture_state(db, diary_id) -> dict:
    """只取真实业务/回执计数与草稿快照，用于故障后“整体回滚”断言。"""
    return {
        "draft": db.get_draft(diary_id),
        "content": db._conn.execute(
            "SELECT content FROM diaries WHERE id=?", (diary_id,)
        ).fetchone()[0],
        "revisions": db._conn.execute(
            "SELECT COUNT(*) FROM diary_revisions WHERE diary_id=?", (diary_id,)
        ).fetchone()[0],
        "runs": db._conn.execute(
            "SELECT COUNT(*) FROM processing_runs WHERE revision_id IN"
            " (SELECT id FROM diary_revisions WHERE diary_id=?)", (diary_id,)
        ).fetchone()[0],
        "stages": db._conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE kind='judgment_stage'"
        ).fetchone()[0],
        "domain_receipts": db._conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE kind='op_capture_receipt'"
        ).fetchone()[0],
        "receipts": db._conn.execute(
            "SELECT COUNT(*) FROM sync_operation_receipts"
        ).fetchone()[0],
        "changes": db._conn.execute("SELECT COUNT(*) FROM sync_changes").fetchone()[0],
    }


def test_submit_capture_freeform_and_template_commit_revision_run_and_receipt(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]

    diary = db.insert_diary("2026-10-20", "草稿初稿")
    diary_id = diary["id"]
    [applied] = _result(_post(client, epoch, _capture_op(
        "op-capture-freeform", diary_id=diary_id,
        expected_version=db.get_draft(diary_id)["draft_version"],
    )))
    _schema("OperationResult", applied)
    assert applied["state"] == "applied" and applied["error"] is None
    receipt = applied["receipt"]
    assert receipt["applied"] is True and receipt["deleted"] is False
    assert receipt["entity_ref"] == {"entity_type": "draft", "entity_id": diary_id}
    assert receipt["client_entity_id"] is None
    assert receipt["result_version"] == db.get_draft(diary_id)["draft_version"] == 2
    assert receipt["entity_generation"] == detail_store.current_date_generation(
        db._conn, "pensieve", "2026-10-20"
    ), "capture 回执的 generation 必须是真实日期代数"
    assert receipt["revision_id"] and receipt["run_id"]

    revision = db.get_revision(receipt["revision_id"])
    assert revision["raw_text"] == CAPTURE_BODY and revision["diary_id"] == diary_id
    assert revision["template_version"] == "freeform/1"
    assert db._conn.execute(
        "SELECT content FROM diaries WHERE id=?", (diary_id,)
    ).fetchone()[0] == CAPTURE_BODY
    run = db._conn.execute(
        "SELECT * FROM processing_runs WHERE id=?", (receipt["run_id"],)
    ).fetchone()
    assert run["revision_id"] == receipt["revision_id"]
    assert run["capture_mode"] == "freeform"
    stages = db._conn.execute(
        "SELECT kind, step, status, input_ref FROM jobs WHERE run_id=?",
        (receipt["run_id"],),
    ).fetchall()
    assert [(row["kind"], row["step"], row["status"], row["input_ref"]) for row in stages] == [
        ("judgment_stage", "extract", "queued", receipt["revision_id"])
    ], "capture 只排队一个处理阶段，不调用模型"

    # 两套 kind：ops 只写 op_capture_receipt，旧 capture_receipt 不被复用。
    derived = _domain_receipt_key(diary_id, _ops_business_key("op-capture-freeform"))
    domain = db.find_job("op_capture_receipt", derived)
    assert domain is not None and domain["status"] == "succeeded"
    assert domain["input_ref"] == receipt["revision_id"]
    assert db.find_job("capture_receipt", derived) is None

    stored = _stored_row(db, "op-capture-freeform")
    assert (stored["state"], stored["applied"], stored["entity_type"], stored["entity_id"]) == (
        "applied", 1, "draft", diary_id,
    )
    assert stored["entity_version"] == receipt["result_version"]
    assert stored["committed_seq"] == receipt["committed_seq"]
    assert db._conn.execute("SELECT MAX(seq) FROM sync_changes").fetchone()[0] == receipt["committed_seq"], (
        "applied 回执必须用本组真实末 seq"
    )
    assert _get(client, "op-capture-freeform", epoch).json() == applied

    # template 模式完整支持：真实 template_version/template_date 与同一排队语义。
    templated = db.insert_diary("2026-10-21", "")
    templated_id = templated["id"]
    [template_result] = _result(_post(client, epoch, _capture_op(
        "op-capture-template", diary_id=templated_id,
        expected_version=db.get_draft(templated_id)["draft_version"],
        body=TEMPLATE_BODY, capture_mode="template",
    )))
    assert template_result["state"] == "applied"
    template_revision = db.get_revision(template_result["receipt"]["revision_id"])
    assert template_revision["template_version"] == "diary-template/1"
    assert template_revision["template_date"] == "2026-10-21"
    assert template_revision["raw_text"] == TEMPLATE_BODY


def test_capture_replay_restart_and_second_intent_reuse_revision_and_run(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    diary = db.insert_diary("2026-10-22", "初稿")
    diary_id = diary["id"]
    op = _capture_op("op-capture-replay", diary_id=diary_id, expected_version=1)
    [first] = _result(_post(client, epoch, op))

    # 同 op 重放：不重新执行，POST 与 GET 都是同一完整体提交回执。
    assert _result(_post(client, epoch, op))[0] == first
    assert _get(client, "op-capture-replay", epoch).json() == first
    draft_version = db.get_draft(diary_id)["draft_version"]
    assert draft_version == 2

    restarted = Database(db.path)
    try:
        assert _result_value(
            service.submit_operation(restarted, body=_request(epoch, op))
        )[0] == first
        different = _capture_op(
            "op-capture-replay", diary_id=diary_id,
            expected_version=draft_version, body="另一段正文",
        )
        [reused] = _result_value(
            service.submit_operation(restarted, body=_request(epoch, different))
        )
        assert reused["state"] == "rejected" and reused["receipt"] is None
        assert reused["error"]["code"] == "operation_key_reused"
        assert _stored_row(restarted, "op-capture-replay") == _stored_row(db, "op-capture-replay")
        assert restarted._conn.execute(
            "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id='op-capture-replay'"
        ).fetchone()[0] == 1
    finally:
        restarted.close()
    assert db.get_draft(diary_id)["body"] == CAPTURE_BODY
    assert db.get_diary(diary_id)["content"] == CAPTURE_BODY

    # 不同 op、同正文：新的用户意图，但复用最近 revision/run，不强造新行。
    second_intent = _capture_op(
        "op-capture-second-intent", diary_id=diary_id,
        expected_version=draft_version, body=CAPTURE_BODY,
    )
    [second] = _result(_post(client, epoch, second_intent))
    assert second["state"] == "applied"
    assert second["receipt"]["applied"] is True
    assert second["receipt"]["revision_id"] == first["receipt"]["revision_id"]
    assert second["receipt"]["run_id"] == first["receipt"]["run_id"]
    assert second["receipt"]["result_version"] == draft_version
    assert second["receipt"]["committed_seq"] > first["receipt"]["committed_seq"]
    assert db._conn.execute("SELECT COUNT(*) FROM diary_revisions").fetchone()[0] == 1
    assert db._conn.execute("SELECT COUNT(*) FROM processing_runs").fetchone()[0] == 1
    assert db._conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE kind='judgment_stage'"
    ).fetchone()[0] == 1


def test_two_connections_submit_same_capture_once(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    diary = db.insert_diary("2026-10-23", "并发初稿")
    diary_id = diary["id"]
    op = _capture_op("op-capture-two-connections", diary_id=diary_id, expected_version=1)
    other = Database(db.path)
    barrier = threading.Barrier(2)
    results: list[dict] = []
    errors: list[BaseException] = []

    def worker(database):
        try:
            barrier.wait(timeout=10)
            results.append(service.submit_operation(database, body=_request(epoch, op)))
        except BaseException as exc:  # noqa: BLE001 - 失败必须原样回传断言
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(db,)),
               threading.Thread(target=worker, args=(other,))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    try:
        assert not errors, errors
        assert len(results) == 2
        values = [_result_value(value)[0] for value in results]
        assert values[0] == values[1], "同 op 的竞争响应必须是同一存储回执"
        assert all(value["state"] == "applied" for value in values)
        assert db.get_draft(diary_id)["draft_version"] == 2
        assert db._conn.execute(
            "SELECT COUNT(*) FROM diary_revisions WHERE diary_id=?", (diary_id,)
        ).fetchone()[0] == 1
        assert db._conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE kind='judgment_stage'"
        ).fetchone()[0] == 1
        assert db._conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE kind='op_capture_receipt'"
        ).fetchone()[0] == 1
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id='op-capture-two-connections'"
        ).fetchone()[0] == 1
    finally:
        other.close()


def test_capture_receipt_kinds_isolate_key_namespaces(tmp_path):
    app = create_app(db_path=tmp_path / "capture-kinds.db", auth_password=PASSWORD)
    try:
        with TestClient(app) as client:
            app.state.job_worker.stop()
            assert client.post("/api/login", json={"password": PASSWORD}).status_code == 200
            db = app.state.db
            diary = db.insert_diary("2026-10-24", "键空间隔离初稿")
            diary_id = diary["id"]
            epoch = _metadata(db)["epoch"]
            [applied] = _result(_post(client, epoch, _capture_op(
                "op-capture-kinds", diary_id=diary_id, expected_version=1,
            )))
            # 人为用 ops 合成键当旧客户端的 64 hex 业务键：派生键字节相同。
            ops_key = _ops_business_key("op-capture-kinds")
            assert len(ops_key) == 64
            derived = _domain_receipt_key(diary_id, ops_key)
            ops_job = db.find_job("op_capture_receipt", derived)
            assert ops_job is not None
            assert db.find_job("capture_receipt", derived) is None
            # ops op 重放在仍是当前来源时返回同一回执。
            assert _get(client, "op-capture-kinds", epoch).json() == applied

            old_body = {
                "body": "旧入口正文", "capture_mode": "freeform",
                "expected_version": db.get_draft(diary_id)["draft_version"],
                "idempotency_key": ops_key, "accepted_spans": [],
            }
            old = client.post(f"/api/diaries/{diary_id}/capture", json=old_body)
            assert old.status_code == 200, old.text
            old_value = old.json()
            assert set(old_value) == {
                "revision_id", "revision_no", "draft_version", "save_state", "processing",
            }, "旧 capture 响应形状不变"
            old_job = db.find_job("capture_receipt", derived)
            assert old_job is not None and old_job["input_ref"] == old_value["revision_id"]
            # 同一个派生键在两套 kind 下是两行，互不命中。
            assert db.find_job("op_capture_receipt", derived)["id"] == ops_job["id"]
            assert ops_job["id"] != old_job["id"]

            # 旧键重放返回旧响应（不受草稿 CAS 干扰）；ops op 的旧修订已被新修订
            # 取代，读时叠加失效，但两套回执逐字段互不影响。
            assert client.post(f"/api/diaries/{diary_id}/capture", json=old_body).json() == old_value
            ops_status = _get(client, "op-capture-kinds", epoch).json()
            assert ops_status["state"] == "invalidated"
            assert ops_status["receipt"] == applied["receipt"]
            domain_after = db.find_job("op_capture_receipt", derived)
            assert domain_after["id"] == ops_job["id"]
            assert domain_after["status"] == "succeeded"
            assert json.loads(domain_after["result_json"])["response"]["revision_id"] == (
                applied["receipt"]["revision_id"]
            ), "同一派生键不得被旧 kind 覆盖"
            revisions = db._conn.execute(
                "SELECT COUNT(*) FROM diary_revisions WHERE diary_id=?", (diary_id,)
            ).fetchone()[0]
            conflict = client.post(
                f"/api/diaries/{diary_id}/capture", json=old_body | {"body": "不同正文"}
            )
            assert conflict.status_code == 409, "旧业务键异文仍拒绝"
            assert db._conn.execute(
                "SELECT COUNT(*) FROM diary_revisions WHERE diary_id=?", (diary_id,)
            ).fetchone()[0] == revisions
    finally:
        app.state.db.close()


def test_capture_freezes_emoji_spans_and_rejections_are_stable(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    body = "辅助🙂"
    span = {"start": 0, "end": 4, "text": "辅助🙂", "suggestion_id": "sug-capture-emoji"}
    diary = db.insert_diary("2026-10-25", "")
    diary_id = diary["id"]
    [applied] = _result(_post(client, epoch, _capture_op(
        "op-capture-emoji", diary_id=diary_id, expected_version=1, body=body,
        accepted_spans=[span],
    )))
    assert applied["state"] == "applied"
    rows = db._conn.execute(
        "SELECT range_start, range_end, text FROM revision_spans WHERE revision_id=?",
        (applied["receipt"]["revision_id"],),
    ).fetchall()
    assert [tuple(row) for row in rows] == [(0, 3, "辅助🙂")], (
        "wire UTF-16 区间必须冻结成 code point revision span"
    )
    assert db.get_draft(diary_id)["accepted_spans"] == [span]

    # 已冻结来源不可改写：同正文换 span 仍被拒绝，且草稿/修订/run 不变。
    before = _capture_state(db, diary_id)
    rewrite = _capture_op(
        "op-capture-rewrite-span", diary_id=diary_id, expected_version=2, body=body,
        accepted_spans=[{"start": 0, "end": 1, "text": "辅", "suggestion_id": "sug-other"}],
    )
    [frozen] = _result(_post(client, epoch, rewrite))
    assert frozen["state"] == "rejected" and frozen["receipt"] is None
    assert frozen["error"]["code"] == "invalid_request"
    after = _capture_state(db, diary_id)
    for key in ("draft", "content", "revisions", "runs", "stages", "domain_receipts", "changes"):
        assert after[key] == before[key], f"拒绝不得留下业务效果：{key}"
    assert _get(client, "op-capture-rewrite-span", epoch).json() == frozen

    # 空白/非法模板/非法 span/0 版本 → 稳定 invalid_request；陈旧版本 → version_conflict。
    cases = [
        ("op-capture-blank", 2, dict(body="   "), "invalid_request"),
        ("op-capture-bad-template", 2,
         dict(body="没有模板结构", capture_mode="template"), "invalid_request"),
        ("op-capture-bad-span", 2,
         dict(body="短正文", accepted_spans=[{
             "start": 0, "end": 99, "text": "短正文", "suggestion_id": "sug-bad",
         }]), "invalid_request"),
        ("op-capture-stale", 1, dict(), "version_conflict"),
    ]
    for op_id, expected_version, overrides, code in cases:
        before = _capture_state(db, diary_id)
        [rejected] = _result(_post(client, epoch, _capture_op(
            op_id, diary_id=diary_id, expected_version=expected_version, **overrides,
        )))
        assert rejected["state"] in {"rejected", "conflict"}, rejected
        assert rejected["receipt"] is None and rejected["error"]["code"] == code
        after = _capture_state(db, diary_id)
        for key in ("draft", "content", "revisions", "runs", "stages", "domain_receipts", "changes"):
            assert after[key] == before[key], f"{op_id} 拒绝不得留下业务效果：{key}"
        assert _get(client, op_id, epoch).json() == rejected, f"{op_id} 拒绝必须可逐字段重放"
    assert _get(client, "op-capture-stale", epoch).json()["error"]["current_version"] == 2

    # expected_version=0 不支持 capture 创建（信封要求 entity_id=null）。
    zero = _capture_op("op-capture-zero", diary_id=None, expected_version=0)
    [create_rejected] = _result(_post(client, epoch, zero))
    assert create_rejected["state"] == "rejected" and create_rejected["receipt"] is None
    assert create_rejected["error"]["code"] == "invalid_request"
    assert db._conn.execute("SELECT COUNT(*) FROM diaries").fetchone()[0] == 1


@pytest.mark.parametrize("fault", ["start_run", "domain_receipt", "ops_receipt", "flush", "release"])
def test_capture_failures_roll_back_every_effect(status_api, monkeypatch, fault):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    diary = db.insert_diary("2026-11-01", "故障前的草稿")
    diary_id = diary["id"]
    op_id = f"op-capture-failure-{fault}"
    op = _capture_op(op_id, diary_id=diary_id, expected_version=1)
    before = _capture_state(db, diary_id)
    authorizer = None
    trigger = None

    def explode(*_args, **_kwargs):
        raise RuntimeError(MARKER)

    if fault == "start_run":
        monkeypatch.setattr(JudgmentRepository, "start_run", explode)
    elif fault == "domain_receipt":
        monkeypatch.setattr(Database, "finish_job", explode)
    elif fault == "ops_receipt":
        trigger = RECEIPT_FAILURE_TRIGGER
        db._conn.execute(trigger)
    elif fault == "flush":
        trigger = FLUSH_FAILURE_TRIGGER
        db._conn.execute(trigger)

    def deny_outer_release(action, first, second, _database, _source):
        if action == sqlite3.SQLITE_SAVEPOINT and first == "RELEASE" and second == "business_0":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    if fault == "release":
        authorizer = deny_outer_release
        db._conn.set_authorizer(authorizer)
    try:
        response = _post(client, epoch, op)
        _assert_error(response, 500, "internal_error")
        assert _capture_state(db, diary_id) == before, "草稿/修订/run/job/日志/回执必须整体回滚"
        assert db._conn.execute(
            "SELECT 1 FROM sync_operation_receipts WHERE op_id=?", (op_id,)
        ).fetchone() is None
    finally:
        if authorizer is not None:
            db._conn.set_authorizer(None)
        if trigger == RECEIPT_FAILURE_TRIGGER:
            db._conn.execute("DROP TRIGGER probe_op_receipt_failure")
            db._commit()
        elif trigger == FLUSH_FAILURE_TRIGGER:
            db._conn.execute("DROP TRIGGER probe_op_flush_failure")
            db._commit()
        if fault in {"start_run", "domain_receipt"}:
            monkeypatch.undo()

    # 故障撤销后同一 op 可正常提交，证明回滚没有留下半套状态。
    [recovered] = _result(_post(client, epoch, op))
    assert recovered["state"] == "applied" and recovered["receipt"]["applied"] is True
    assert db.get_draft(diary_id)["draft_version"] == 2
    assert db.get_diary(diary_id)["content"] == CAPTURE_BODY
    assert db._conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE kind='op_capture_receipt'"
    ).fetchone()[0] == 1


def test_capture_lifecycle_overlay_after_withdraw_and_supersede(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]

    # (a) 后续修订：原 capture 的冻结来源不再是 latest → invalidated，原证明不变。
    superseded = db.insert_diary("2026-11-02", "初稿")
    superseded_id = superseded["id"]
    [first] = _result(_post(client, epoch, _capture_op(
        "op-capture-superseded", diary_id=superseded_id, expected_version=1,
    )))
    [second] = _result(_post(client, epoch, _capture_op(
        "op-capture-successor", diary_id=superseded_id, expected_version=2,
        body="后续修订正文",
    )))
    assert second["receipt"]["revision_id"] != first["receipt"]["revision_id"]
    status_response = _get(client, "op-capture-superseded", epoch)
    assert status_response.status_code == 200, status_response.text
    invalidated = status_response.json()
    _schema("OperationStatusResponse", invalidated)
    assert invalidated["state"] == "invalidated"
    assert invalidated["error"]["code"] == "source_invalidated"
    assert invalidated["receipt"]["applied"] is True
    assert invalidated["receipt"]["revision_id"] == first["receipt"]["revision_id"]
    assert invalidated["receipt"]["run_id"] == first["receipt"]["run_id"]
    assert invalidated["receipt"]["committed_seq"] == first["receipt"]["committed_seq"]
    # 同 op 重放与实际 GET 一致，且不重新执行（旧 run 行仍在）。
    replay = _post(client, epoch, _capture_op(
        "op-capture-superseded", diary_id=superseded_id, expected_version=1,
    ))
    assert replay.json()["results"] == [invalidated]
    assert db._conn.execute(
        "SELECT COUNT(*) FROM processing_runs WHERE id=?", (first["receipt"]["run_id"],)
    ).fetchone()[0] == 1

    # (b) 撤回：真实旧 HTTP 撤回后原 capture 失效；新 capture 被来源检查拒绝。
    withdrawn = db.insert_diary("2026-11-03", "撤回初稿")
    withdrawn_id = withdrawn["id"]
    [captured] = _result(_post(client, epoch, _capture_op(
        "op-capture-withdrawn", diary_id=withdrawn_id, expected_version=1,
    )))
    response = client.post(f"/api/diaries/{withdrawn_id}/withdraw", json={
        "expected_version": _registry(db, "diary", withdrawn_id)["entity_version"],
        "reason": "合成撤回",
    })
    assert response.status_code == 200, response.text
    value = _get(client, "op-capture-withdrawn", epoch).json()
    assert value["state"] == "invalidated" and value["error"]["code"] == "source_invalidated"
    assert value["receipt"] == captured["receipt"]
    blocked = _result(_post(client, epoch, _capture_op(
        "op-capture-after-withdraw", diary_id=withdrawn_id,
        expected_version=db.get_draft(withdrawn_id)["draft_version"],
    )))
    assert blocked[0]["state"] == "invalidated" and blocked[0]["receipt"] is None
    assert blocked[0]["error"]["code"] == "source_invalidated"
    assert db._conn.execute(
        "SELECT COUNT(*) FROM diary_revisions WHERE diary_id=?", (withdrawn_id,)
    ).fetchone()[0] == 1, "撤回后的拒绝不得再冻结修订"


@pytest.mark.parametrize("scope", ["all", "content_only"])
def test_capture_purge_keeps_bodyless_proof_and_never_requeues(status_api, scope):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    diary = db.insert_diary("2026-11-04", "清除初稿")
    diary_id = diary["id"]
    [live] = _result(_post(client, epoch, _capture_op(
        "op-capture-purged", diary_id=diary_id, expected_version=1,
    )))
    revision_id = live["receipt"]["revision_id"]
    run_id = live["receipt"]["run_id"]
    response = client.post(f"/api/diaries/{diary_id}/purge", json={
        "scope": scope, "confirm": True,
        "expected_version": _registry(db, "diary", diary_id)["entity_version"],
    })
    assert response.status_code == 200, response.text

    stored = _stored_row(db, "op-capture-purged")
    bodyless = json.loads(stored["result_json"])
    _schema("OperationResult", bodyless)
    assert bodyless["state"] == "deleted"
    assert bodyless["receipt"]["applied"] is True
    assert bodyless["receipt"]["deleted"] is True
    assert bodyless["receipt"]["revision_id"] is None
    assert bodyless["receipt"]["run_id"] is None
    assert bodyless["receipt"]["result_version"] == live["receipt"]["result_version"]
    assert bodyless["receipt"]["committed_seq"] == live["receipt"]["committed_seq"]
    assert bodyless["error"]["code"] == "entity_deleted"
    assert CAPTURE_BODY not in stored["result_json"] and MARKER not in stored["result_json"]

    # 领域 job/run/修订按 scope 清理；回执不重新排队。
    assert db._conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE input_ref=?", (revision_id,)
    ).fetchone()[0] == 0
    assert db._conn.execute(
        "SELECT COUNT(*) FROM processing_runs WHERE id=?", (run_id,)
    ).fetchone()[0] == 0
    revisions = db._conn.execute(
        "SELECT COUNT(*) FROM diary_revisions WHERE id=?", (revision_id,)
    ).fetchone()[0]
    assert revisions == (0 if scope == "all" else 1)
    if scope == "content_only":
        assert db._conn.execute(
            "SELECT raw_text FROM diary_revisions WHERE id=?", (revision_id,)
        ).fetchone()[0] == ""

    assert _get(client, "op-capture-purged", epoch).json() == bodyless
    assert _post(client, epoch, _capture_op(
        "op-capture-purged", diary_id=diary_id, expected_version=1,
    )).json()["results"] == [bodyless]
    assert db._conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE kind='op_capture_receipt'"
    ).fetchone()[0] == 0, "purge 后不得重新排队领域回执"

    # 已清除目标上的新 op：按真实来源事实拒绝（all=已删除，content_only=已撤回），
    # 不写业务、不排队。
    [gone] = _result(_post(client, epoch, _capture_op(
        "op-capture-after-purge", diary_id=diary_id, expected_version=2,
    )))
    assert gone["receipt"] is None
    if scope == "all":
        assert gone["state"] == "deleted" and gone["error"]["code"] == "entity_deleted"
    else:
        assert gone["state"] == "invalidated" and gone["error"]["code"] == "source_invalidated"
    assert db._conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE kind='judgment_stage'"
    ).fetchone()[0] == 0
    assert _get(client, "op-capture-after-purge", epoch).json() == gone


def test_capture_dependency_history_cannot_bypass_own_cas(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    diary = db.insert_diary("2026-11-05", "依赖初稿")
    diary_id = diary["id"]
    [dependency] = _result(_post(client, epoch, _capture_op(
        "op-capture-dependency", diary_id=diary_id, expected_version=1,
    )))
    [successor] = _result(_post(client, epoch, _capture_op(
        "op-capture-dependency-next", diary_id=diary_id, expected_version=2,
        body="第二版正文",
    )))
    assert successor["state"] == "applied"
    # 原 op 的读时状态已失效，但完整历史成功证明仍满足 depends_on。
    assert _get(client, "op-capture-dependency", epoch).json()["state"] == "invalidated"
    stale = _capture_op(
        "op-capture-dependency-stale", diary_id=diary_id, expected_version=1,
        body="第三版正文", depends_on=["op-capture-dependency"],
    )
    before = _capture_state(db, diary_id)
    [rejected] = _result(_post(client, epoch, stale))
    assert rejected["state"] == "conflict" and rejected["receipt"] is None
    assert rejected["error"]["code"] == "version_conflict"
    assert rejected["error"]["current_version"] == successor["receipt"]["result_version"] == 3
    after = _capture_state(db, diary_id)
    for key in ("draft", "content", "revisions", "runs", "stages", "domain_receipts", "changes"):
        assert after[key] == before[key]
    assert _get(client, "op-capture-dependency-stale", epoch).json() == rejected


@pytest.mark.parametrize("corruption", ["missing_revision", "foreign_owner", "run_owner"])
def test_capture_status_fails_closed_without_source_proof(status_api, corruption):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    diary = db.insert_diary("2026-11-06", "来源证明初稿")
    diary_id = diary["id"]
    [applied] = _result(_post(client, epoch, _capture_op(
        "op-capture-proof", diary_id=diary_id, expected_version=1,
    )))
    receipt = applied["receipt"]
    with db.transaction():
        if corruption == "missing_revision":
            # 存储层损坏夹具：回执引用的修订不存在（读取侧必须拒绝而非猜测成功）。
            corrupted = json.loads(json.dumps(applied))
            corrupted["receipt"]["revision_id"] = "revision-synthetic-missing"
            db._conn.execute(
                "UPDATE sync_operation_receipts SET result_json=? WHERE op_id=?",
                (json.dumps(corrupted, ensure_ascii=False, sort_keys=True), "op-capture-proof"),
            )
        elif corruption == "foreign_owner":
            db._conn.execute("UPDATE diaries SET owner_id='other' WHERE id=?", (diary_id,))
        else:
            db._conn.execute(
                "UPDATE processing_runs SET owner_id='other' WHERE id=?", (receipt["run_id"],)
            )
    status_response = _get(client, "op-capture-proof", epoch)
    _assert_error(status_response, 500, "internal_error")
    assert CAPTURE_BODY not in status_response.text
    # 实际 POST 重放与 GET 同一叠加：同样 fail-closed，不返回旧成功。
    replay = _post(client, epoch, _capture_op(
        "op-capture-proof", diary_id=diary_id, expected_version=1,
    ))
    _assert_error(replay, 500, "internal_error")


def test_capture_receipt_source_must_belong_to_target_diary(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    operations, applied = [], []
    for index, day in enumerate(("2026-11-07", "2026-11-08")):
        diary = db.insert_diary(day, "")
        op = _capture_op(
            f"op-capture-source-binding-{index}", diary_id=diary["id"],
            expected_version=1, body=f"合成来源绑定 {index}",
        )
        operations.append(op)
        [result] = _result(_post(client, epoch, op))
        assert result["state"] == "applied"
        applied.append(result)
    # 两个引用各自合法且同 owner，仍不能证明另一篇日记的 capture。
    corrupted = json.loads(json.dumps(applied[0]))
    for key in ("revision_id", "run_id"):
        corrupted["receipt"][key] = applied[1]["receipt"][key]
    with db.transaction():
        db._conn.execute(
            "UPDATE sync_operation_receipts SET result_json=? WHERE op_id=?",
            (json.dumps(corrupted), operations[0]["op_id"]),
        )
    before = _db_image(db)
    _assert_error(_get(client, operations[0]["op_id"], epoch), 500, "internal_error")
    _assert_error(_post(client, epoch, operations[0]), 500, "internal_error")
    assert _db_image(db) == before
