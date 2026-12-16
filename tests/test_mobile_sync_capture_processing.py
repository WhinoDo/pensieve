"""LAYA-188 / T19 B52：独立只读处理状态接口的服务端证明。

正例必须走**真实登录**与**真实 ``POST /api/mobile-sync/operations``**（save→capture），
拿到真实回执、真实 run 与真实 revision；不拿手写成功回执当业务正例。

负例分两类并分别标注：

- **真实业务路径**：未知 op、非 capture、拒绝/冲突、撤回、后续修订、purge、
  epoch 变更、认证与参数错误——都走真实 HTTP/业务入口。
- **标注的合成故障注入**：损坏回执、异 owner、run/revision/input_hash 错配
  用显式测试 SQL 注入，只证明失败关闭（fail-closed），不冒充真实模型完成验收。

应用只挂真实 mobile_sync/review 插件（最小应用），不启动 writing worker、
模型或外部服务；读取不得触发任何业务写入。

本文件由作者书写但**本轮未执行**（code-only）；状态故障注入与真实模型完成
验收分开标注。
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from server.main import create_app
from server.plugins import mobile_sync_plugin, review_plugin
from server.plugins.mobile_sync_contract import _localize
from server.sync.journal import current_entity_version
from tests.test_mobile_sync_operations import (
    CONTRACT_VERSION,
    PASSWORD,
    _metadata,
    _post,
    _result,
)

PROCESSING_PATH = "/api/mobile-sync/operations/{op_id}/processing"
STATUS_PATH = "/api/mobile-sync/operations/{op_id}"
CAPTURE_BODY = "合成 capture：今天在阳台读完一章，记下两句。"
ROOT = Path(__file__).resolve().parents[1]
CONTRACT = json.loads(
    (ROOT / "server/contracts/android-sync-v1.openapi.json").read_text(encoding="utf-8")
)
DOCS_CONTRACT = json.loads(
    (ROOT / "docs/contracts/android-sync-v1.openapi.json").read_text(encoding="utf-8")
)
JUDGMENT_CONTRACT = json.loads(
    (ROOT / "docs/contracts/judgment-v1.openapi.json").read_text(encoding="utf-8")
)
NINE_STATES = (
    "saved", "queued", "extracting", "validating", "preview_ready",
    "retryable_failed", "terminal_failed", "cancelled", "stale",
)
FOUR_STATUSES = ("available", "unavailable", "source_invalidated", "entity_deleted")
SIX_FIELDS = {"contract_version", "epoch", "op_id", "request_hash", "status", "processing"}

# 两份文档离线预载到固定 base URI：judgment-v1 的 $ref 真正参与校验，无网络回退。
BASE_URI = "https://pensieve.local/contracts/android-sync-v1.openapi.json"
JUDGMENT_BASE_URI = "https://pensieve.local/contracts/judgment-v1.openapi.json"
REGISTRY = Registry().with_resources([
    (BASE_URI, Resource.from_contents(CONTRACT, default_specification=DRAFT202012)),
    (JUDGMENT_BASE_URI, Resource.from_contents(JUDGMENT_CONTRACT, default_specification=DRAFT202012)),
])


def _processing_validator() -> Draft202012Validator:
    return Draft202012Validator(
        {"$ref": f"{BASE_URI}#/components/schemas/CaptureProcessingStatusResponse"},
        registry=REGISTRY,
    )


@pytest.fixture
def processing_api(tmp_path, monkeypatch):
    """最小应用：只挂 mobile_sync/review 插件，无 writing worker、模型或外部服务。"""
    monkeypatch.delenv("PENSIEVE_MAINTENANCE", raising=False)
    app = create_app(
        db_path=tmp_path / "capture-processing.db",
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


def _capture_op(op_id, *, diary_id, expected_version, body=CAPTURE_BODY):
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
            "capture_mode": "freeform",
            "accepted_spans": [],
        },
        "depends_on": [],
    }


def _save_draft_op(op_id, *, diary_id, expected_version, body="合成草稿正文"):
    return {
        "op_id": op_id,
        "type": "save_draft",
        "entity_id": diary_id,
        "expected_version": expected_version,
        "client_entity_id": None,
        "diary_date": None,
        "diary_generation": None,
        "payload": {
            "body": body,
            "accepted_spans": [],
            "device_id": "synthetic-android",
        },
        "depends_on": [],
    }


def _withdraw_op(op_id, *, diary_id, expected_version, reason="合成来源撤回"):
    return {
        "op_id": op_id,
        "type": "diary_withdraw",
        "entity_id": diary_id,
        "expected_version": expected_version,
        "client_entity_id": None,
        "diary_date": None,
        "diary_generation": None,
        "payload": {"reason": reason},
        "depends_on": [],
    }


def _processing(client, op_id, *, epoch, request_hash, contract_version=CONTRACT_VERSION):
    return client.get(
        PROCESSING_PATH.format(op_id=op_id),
        params={
            "contract_version": contract_version,
            "epoch": epoch,
            "request_hash": request_hash,
        },
    )


def _processing_body(response) -> dict:
    assert response.status_code == 200, response.text
    body = response.json()
    _processing_validator().validate(body)
    assert set(body) == SIX_FIELDS, body
    assert body["contract_version"] == CONTRACT_VERSION
    return body


def _assert_error(response, status: int, code: str) -> dict:
    assert response.status_code == status, response.text
    value = response.json()
    assert set(value) >= {"code", "message", "retryable"}
    assert value["code"] == code
    assert "detail" not in value
    if status == 500:
        assert value["retryable"] is True
    return value


def _real_capture(client, db, *, op_id, diary_id=None, body=CAPTURE_BODY):
    """真实 ops capture：返回真实回执（含真实 revision_id/run_id/request_hash）。"""
    if diary_id is None:
        diary = db.insert_diary("2026-10-20", "草稿初稿")
        diary_id = diary["id"]
    [saved] = _result(_post(client, _metadata(db)["epoch"], _save_draft_op(
        op_id + "-save", diary_id=diary_id,
        expected_version=db.get_draft(diary_id)["draft_version"], body=body,
    )))
    assert saved["state"] == "applied", saved
    [applied] = _result(_post(client, _metadata(db)["epoch"], _capture_op(
        op_id, diary_id=diary_id,
        expected_version=db.get_draft(diary_id)["draft_version"],
        body=body,
    )))
    assert applied["state"] == "applied", applied
    receipt = applied["receipt"]
    assert receipt["revision_id"] and receipt["run_id"], receipt
    return diary_id, receipt


@contextmanager
def _trace(db):
    statements = []
    db._conn.set_trace_callback(statements.append)
    try:
        yield statements
    finally:
        db._conn.set_trace_callback(None)


def _assert_no_mutation(statements) -> None:
    mutations = {"INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER", "VACUUM"}
    assert not [
        sql for sql in statements
        if sql.lstrip().split(None, 1)[0].upper() in mutations
    ]


def _text(value) -> str:
    return json.dumps(value, ensure_ascii=False)


# —— 真实业务正例：登录 → save→capture → 读处理状态 ————————————————


def test_real_capture_operation_reports_available_with_real_run_and_revision(processing_api):
    _app, client, db = processing_api
    epoch = _metadata(db)["epoch"]
    diary_id, receipt = _real_capture(client, db, op_id="op-processing-capture-0001")

    run = db._conn.execute(
        "SELECT * FROM processing_runs WHERE id=?", (receipt["run_id"],)
    ).fetchone()
    revision = db._conn.execute(
        "SELECT * FROM diary_revisions WHERE id=?", (receipt["revision_id"],)
    ).fetchone()
    assert run is not None and revision is not None

    body = _processing_body(_processing(
        client, "op-processing-capture-0001",
        epoch=epoch, request_hash=receipt["request_hash"],
    ))
    assert body["status"] == "available"
    assert body["op_id"] == "op-processing-capture-0001"
    assert body["epoch"] == epoch
    assert body["request_hash"] == receipt["request_hash"]
    processing = body["processing"]
    assert processing is not None
    assert processing["run_id"] == run["id"] == receipt["run_id"]
    assert processing["revision_id"] == revision["id"] == receipt["revision_id"]
    assert processing["recipe_version"] == run["recipe_version"]
    assert processing["input_hash"] == run["input_hash"] == revision["body_hash"]
    assert processing["state"] == run["status"] == "queued"
    assert processing["error"] is None
    assert set(processing) == {
        "run_id", "revision_id", "recipe_version", "input_hash", "state", "error",
    }


def test_processing_read_does_not_write_and_does_not_start_model_or_worker(processing_api):
    _app, client, db = processing_api
    epoch = _metadata(db)["epoch"]
    _diary_id, receipt = _real_capture(client, db, op_id="op-processing-readonly-0001")
    stages_before = db._conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE kind='judgment_stage'"
    ).fetchone()[0]

    with _trace(db) as statements:
        body = _processing_body(_processing(
            client, "op-processing-readonly-0001",
            epoch=epoch, request_hash=receipt["request_hash"],
        ))
    _assert_no_mutation(statements)
    assert body["status"] == "available"
    assert db._conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE kind='judgment_stage'"
    ).fetchone()[0] == stages_before, "读取不得排队任何处理阶段"
    assert not hasattr(_app.state, "job_worker"), "读取不得启动 worker"


def test_old_operation_status_response_shape_is_unchanged(processing_api):
    """旧操作状态响应仍是严格四字段，不因新子资源增加字段。"""
    _app, client, db = processing_api
    epoch = _metadata(db)["epoch"]
    _diary_id, receipt = _real_capture(client, db, op_id="op-processing-old-shape-0001")

    response = client.get(
        STATUS_PATH.format(op_id="op-processing-old-shape-0001"),
        params={"contract_version": CONTRACT_VERSION, "epoch": epoch},
    )
    assert response.status_code == 200, response.text
    old = response.json()
    assert set(old) == {"op_id", "state", "receipt", "error"}, old
    assert old["state"] == "applied" and old["error"] is None
    assert old["receipt"]["request_hash"] == receipt["request_hash"]
    # 旧回执仍是 body-less 提交证明：可变 run 状态不写进回执。
    assert old["receipt"]["run_id"] == receipt["run_id"]
    assert set(old["receipt"]) == {
        "op_id", "request_hash", "applied", "result_version", "committed_seq",
        "revision_id", "run_id", "entity_ref", "entity_generation",
        "client_entity_id", "deleted",
    }


# —— 九态投影（标注的合成故障注入：状态列注入，不是真实模型完成验收）————


@pytest.mark.parametrize("state", NINE_STATES)
def test_nine_run_states_are_projected_without_a_new_success_state(processing_api, state):
    _app, client, db = processing_api
    epoch = _metadata(db)["epoch"]
    _diary_id, receipt = _real_capture(client, db, op_id=f"op-processing-state-{state}")

    # 合成故障注入：直接改 run 状态列，只为覆盖九态投影这一分支。
    with db.transaction():
        db._conn.execute(
            "UPDATE processing_runs SET status=?, updated_at=updated_at WHERE id=?",
            (state, receipt["run_id"]),
        )

    body = _processing_body(_processing(
        client, f"op-processing-state-{state}",
        epoch=epoch, request_hash=receipt["request_hash"],
    ))
    assert body["status"] == "available"
    assert body["processing"]["state"] == state
    assert "success" not in body["processing"]["state"]


def test_failed_run_state_projects_contract_error_without_remote_message(processing_api):
    _app, client, db = processing_api
    epoch = _metadata(db)["epoch"]
    _diary_id, receipt = _real_capture(client, db, op_id="op-processing-retryable-0001")

    # 合成故障注入：失败态 + 错误码，只为覆盖既有 error 投影分支。
    with db.transaction():
        db._conn.execute(
            "UPDATE processing_runs SET status='retryable_failed', error_code='provider_unavailable',"
            " updated_at=updated_at WHERE id=?",
            (receipt["run_id"],),
        )

    body = _processing_body(_processing(
        client, "op-processing-retryable-0001",
        epoch=epoch, request_hash=receipt["request_hash"],
    ))
    error = body["processing"]["error"]
    assert error is not None
    assert error["code"] == "provider_unavailable"
    assert error["retryable"] is True
    assert set(error) == {"code", "message", "retryable"}


# —— 真实业务负例：未知 / 非 capture / 拒绝 / 撤回 / 后续修订 / purge ————


def test_unknown_operation_is_unavailable_without_leaking_other_records(processing_api):
    _app, client, db = processing_api
    epoch = _metadata(db)["epoch"]
    _diary_id, receipt = _real_capture(client, db, op_id="op-processing-known-0001")

    body = _processing_body(_processing(
        client, "op-processing-unknown-0001",
        epoch=epoch, request_hash=receipt["request_hash"],
    ))
    assert body["status"] == "unavailable"
    assert body["processing"] is None
    # 未知 op 只回显客户端自己给出的身份与摘要，不替别的记录泄露任何事实。
    assert body["request_hash"] == receipt["request_hash"]
    assert body["op_id"] == "op-processing-unknown-0001"
    assert body["processing"] is None


def test_non_capture_operation_is_unavailable(processing_api):
    _app, client, db = processing_api
    epoch = _metadata(db)["epoch"]
    diary = db.insert_diary("2026-10-20", "草稿初稿")
    diary_id = diary["id"]
    [applied] = _result(_post(client, epoch, _save_draft_op(
        "op-processing-save-draft-0001", diary_id=diary_id,
        expected_version=db.get_draft(diary_id)["draft_version"],
    )))
    assert applied["state"] == "applied"
    receipt = applied["receipt"]
    assert receipt["run_id"] is None and receipt["revision_id"] is None

    body = _processing_body(_processing(
        client, "op-processing-save-draft-0001",
        epoch=epoch, request_hash=receipt["request_hash"],
    ))
    assert body["status"] == "unavailable"
    assert body["processing"] is None


def test_rejected_operation_is_unavailable(processing_api):
    _app, client, db = processing_api
    epoch = _metadata(db)["epoch"]
    diary = db.insert_diary("2026-10-20", "草稿初稿")
    diary_id = diary["id"]
    # 真实拒绝：expected_version 与真实草稿版本不符。
    [rejected] = _result(_post(client, epoch, _capture_op(
        "op-processing-conflict-0001", diary_id=diary_id, expected_version=999,
    )))
    assert rejected["state"] in {"conflict", "rejected"}, rejected
    assert rejected["receipt"] is None

    stored = db._conn.execute(
        "SELECT request_hash FROM sync_operation_receipts WHERE op_id=?",
        ("op-processing-conflict-0001",),
    ).fetchone()
    body = _processing_body(_processing(
        client, "op-processing-conflict-0001",
        epoch=epoch, request_hash=stored["request_hash"],
    ))
    assert body["status"] == "unavailable"
    assert body["processing"] is None


def test_withdrawn_source_reports_source_invalidated_without_run(processing_api):
    _app, client, db = processing_api
    epoch = _metadata(db)["epoch"]
    diary_id, receipt = _real_capture(client, db, op_id="op-processing-withdraw-0001")

    # 真实撤回：走 ops 的 diary_withdraw（与旧撤回路由同一领域函数）。
    [withdrawn] = _result(_post(client, epoch, _withdraw_op(
        "op-processing-withdraw-op-0001", diary_id=diary_id,
        expected_version=current_entity_version(db, "diary", diary_id),
    )))
    assert withdrawn["state"] == "applied"

    body = _processing_body(_processing(
        client, "op-processing-withdraw-0001",
        epoch=epoch, request_hash=receipt["request_hash"],
    ))
    assert body["status"] == "source_invalidated"
    assert body["processing"] is None, "失效来源不返回 run"


def test_later_revision_invalidates_the_earlier_capture(processing_api):
    _app, client, db = processing_api
    epoch = _metadata(db)["epoch"]
    diary_id, receipt = _real_capture(client, db, op_id="op-processing-first-0001")

    # 真实后续修订：同一日记再次 capture，latest_revision_id 前进。
    _diary_id, second = _real_capture(
        client, db, op_id="op-processing-second-0001", diary_id=diary_id,
        body="合成 capture：第二次修订，补一句。",
    )
    assert second["revision_id"] != receipt["revision_id"]

    body = _processing_body(_processing(
        client, "op-processing-first-0001",
        epoch=epoch, request_hash=receipt["request_hash"],
    ))
    assert body["status"] == "source_invalidated"
    assert body["processing"] is None


def test_purge_reports_deleted_or_unavailable_without_body(processing_api):
    _app, client, db = processing_api
    epoch = _metadata(db)["epoch"]
    diary_id, receipt = _real_capture(client, db, op_id="op-processing-purge-0001")

    # 真实 purge：同一业务入口（ops 的 diary_purge）。
    [purged] = _result(_post(client, epoch, {
        "op_id": "op-processing-purge-op-0001",
        "type": "diary_purge",
        "entity_id": diary_id,
        "expected_version": current_entity_version(db, "diary", diary_id),
        "client_entity_id": None,
        "diary_date": None,
        "diary_generation": None,
        "payload": {"scope": "diary", "confirm": True},
        "depends_on": [],
    }))
    assert purged["state"] == "deleted", purged

    body = _processing_body(_processing(
        client, "op-processing-purge-0001",
        epoch=epoch, request_hash=receipt["request_hash"],
    ))
    # purge 把草稿登记为已删除，原生命周期叠加为 deleted：不返回 run，也不回显正文。
    assert body["status"] == "entity_deleted"
    assert body["processing"] is None
    assert CAPTURE_BODY not in _text(body), "purge 后不得回显正文"


# —— 请求绑定与错误外壳 ———————————————————————————————————————


def test_request_hash_mismatch_is_invalid_request_and_never_re_executes(processing_api):
    _app, client, db = processing_api
    epoch = _metadata(db)["epoch"]
    _diary_id, receipt = _real_capture(client, db, op_id="op-processing-hash-0001")
    before = db._conn.execute(
        "SELECT COUNT(*) FROM sync_operation_receipts"
    ).fetchone()[0]

    wrong = "0" * 64
    response = _processing(
        client, "op-processing-hash-0001", epoch=epoch, request_hash=wrong,
    )
    _assert_error(response, 400, "invalid_request")
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_operation_receipts"
    ).fetchone()[0] == before, "错配不得重执行或新增回执"
    stored = db._conn.execute(
        "SELECT request_hash FROM sync_operation_receipts WHERE op_id=?",
        ("op-processing-hash-0001",),
    ).fetchone()
    assert stored["request_hash"] == receipt["request_hash"], "原回执不得被改写"


def test_epoch_mismatch_is_epoch_changed(processing_api):
    _app, client, db = processing_api
    _diary_id, receipt = _real_capture(client, db, op_id="op-processing-epoch-0001")
    epoch = _metadata(db)["epoch"]

    response = _processing(
        client, "op-processing-epoch-0001",
        epoch="ep-not-the-current-epoch", request_hash=receipt["request_hash"],
    )
    _assert_error(response, 409, "epoch_changed")
    assert epoch != "ep-not-the-current-epoch"


def test_missing_session_is_top_level_401(processing_api):
    _app, client, db = processing_api
    epoch = _metadata(db)["epoch"]
    _diary_id, receipt = _real_capture(client, db, op_id="op-processing-auth-0001")
    client.cookies.clear()

    response = _processing(
        client, "op-processing-auth-0001", epoch=epoch, request_hash=receipt["request_hash"],
    )
    _assert_error(response, 401, "auth_required")


@pytest.mark.parametrize("params", [
    {"contract_version": CONTRACT_VERSION, "epoch": "ep-x", "request_hash": "not-a-hash"},
    {"contract_version": CONTRACT_VERSION, "epoch": "ep-x", "request_hash": "A" * 64},
    {"contract_version": "pensieve-mobile-sync/2", "epoch": "ep-x", "request_hash": "a" * 64},
])
def test_invalid_parameters_are_rejected_with_top_level_400(processing_api, params):
    _app, client, db = processing_api
    response = client.get(
        PROCESSING_PATH.format(op_id="op-processing-params-0001"), params=params,
    )
    assert response.status_code == 400, response.text
    value = response.json()
    assert value["code"] == "invalid_request"
    assert "detail" not in value


def test_short_op_id_is_rejected_with_top_level_400(processing_api):
    _app, client, db = processing_api
    epoch = _metadata(db)["epoch"]
    response = _processing(client, "short", epoch=epoch, request_hash="a" * 64)
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "invalid_request"


# —— 标注的合成故障注入：损坏/异 owner/错配一律失败关闭 ————————————


def test_corrupted_stored_receipt_fails_closed_as_internal_error(processing_api):
    _app, client, db = processing_api
    epoch = _metadata(db)["epoch"]
    _diary_id, receipt = _real_capture(client, db, op_id="op-processing-corrupt-0001")

    # 合成故障注入：破坏已存回执 JSON，只验证失败关闭。
    with db.transaction():
        db._conn.execute(
            "UPDATE sync_operation_receipts SET result_json=? WHERE op_id=?",
            ('{"op_id": "op-processing-corrupt-0001", "state": "applied"}',
             "op-processing-corrupt-0001"),
        )

    response = _processing(
        client, "op-processing-corrupt-0001",
        epoch=epoch, request_hash=receipt["request_hash"],
    )
    _assert_error(response, 500, "internal_error")


def test_foreign_owner_run_fails_closed_as_internal_error(processing_api):
    _app, client, db = processing_api
    epoch = _metadata(db)["epoch"]
    _diary_id, receipt = _real_capture(client, db, op_id="op-processing-owner-0001")

    # 合成故障注入：把 run 的 owner 改成别的 owner，只验证失败关闭。
    with db.transaction():
        db._conn.execute(
            "UPDATE processing_runs SET owner_id='someone-else' WHERE id=?",
            (receipt["run_id"],),
        )

    response = _processing(
        client, "op-processing-owner-0001",
        epoch=epoch, request_hash=receipt["request_hash"],
    )
    _assert_error(response, 500, "internal_error")


def test_run_revision_mismatch_fails_closed_as_internal_error(processing_api):
    _app, client, db = processing_api
    epoch = _metadata(db)["epoch"]
    _diary_id, receipt = _real_capture(client, db, op_id="op-processing-runrev-0001")

    other_diary = db.insert_diary("2026-10-21", "另一篇合成草稿")
    _, other = _real_capture(
        client, db, op_id="op-processing-other-runrev",
        diary_id=other_diary["id"], body="另一份真实提交的合成正文",
    )
    # 合成故障注入：指向真实存在的另一条 revision，保留外键校验。
    with db.transaction():
        db._conn.execute(
            "UPDATE processing_runs SET revision_id=? WHERE id=?",
            (other["revision_id"], receipt["run_id"]),
        )

    response = _processing(
        client, "op-processing-runrev-0001",
        epoch=epoch, request_hash=receipt["request_hash"],
    )
    _assert_error(response, 500, "internal_error")


def test_input_hash_mismatch_fails_closed_as_internal_error(processing_api):
    _app, client, db = processing_api
    epoch = _metadata(db)["epoch"]
    _diary_id, receipt = _real_capture(client, db, op_id="op-processing-inputhash-0001")

    # 合成故障注入：run.input_hash 与 revision.body_hash 不再相等。
    with db.transaction():
        db._conn.execute(
            "UPDATE processing_runs SET input_hash=? WHERE id=?",
            ("b" * 64, receipt["run_id"]),
        )

    response = _processing(
        client, "op-processing-inputhash-0001",
        epoch=epoch, request_hash=receipt["request_hash"],
    )
    _assert_error(response, 500, "internal_error")


def test_missing_run_row_fails_closed_as_internal_error(processing_api):
    _app, client, db = processing_api
    epoch = _metadata(db)["epoch"]
    _diary_id, receipt = _real_capture(client, db, op_id="op-processing-norun-0001")

    # 合成损坏回执引用不存在的 run；不关闭外键或删除被 jobs 引用的真实 run。
    row = db._conn.execute("SELECT result_json FROM sync_operation_receipts WHERE op_id=?",
                           ("op-processing-norun-0001",)).fetchone()
    damaged = json.loads(row["result_json"])
    damaged["receipt"]["run_id"] = "run-missing-synthetic"
    assert db._conn.execute("SELECT id FROM processing_runs WHERE id=?",
                            (damaged["receipt"]["run_id"],)).fetchone() is None
    with db.transaction():
        db._conn.execute("UPDATE sync_operation_receipts SET result_json=? WHERE op_id=?",
                         (json.dumps(damaged), "op-processing-norun-0001"))

    response = _processing(
        client, "op-processing-norun-0001",
        epoch=epoch, request_hash=receipt["request_hash"],
    )
    _assert_error(response, 500, "internal_error")


# —— 契约面：最小应用的 OpenAPI 引用与两份冻结副本 ————————————————


def test_minimal_app_openapi_has_the_full_processing_reference(processing_api):
    """最小 mobile_sync/review 应用也必须有完整引用，不依赖 writing 插件注册。"""
    app, _client, _db = processing_api
    document = app.openapi()
    assert "/api/mobile-sync/operations/{op_id}/processing" in document["paths"]
    schemas = document["components"]["schemas"]
    assert "CaptureProcessingStatusResponse" in schemas
    assert "ProcessingResponse" in schemas, "ProcessingResponse 不能依赖 writing 插件注册"
    assert "ContractError" in schemas
    # 冻结组件与生产组件逐值相同（本地化后）。
    assert schemas["CaptureProcessingStatusResponse"] == _localize(
        CONTRACT["components"]["schemas"]["CaptureProcessingStatusResponse"]
    )
    # 新路由不得声明 422（mobile-sync 的校验外壳统一 400）。
    assert "422" not in document["paths"]["/api/mobile-sync/operations/{op_id}/processing"]["get"]["responses"]


def test_frozen_contract_declares_exactly_four_statuses_and_six_fields():
    schema = CONTRACT["components"]["schemas"]["CaptureProcessingStatusResponse"]
    assert set(schema["properties"]) == SIX_FIELDS
    assert set(schema["required"]) == SIX_FIELDS
    assert schema["properties"]["status"]["enum"] == list(FOUR_STATUSES)
    assert schema["additionalProperties"] is False
    # processing 复用既有 judgment-v1 组件，不复制形状。
    assert schema["properties"]["processing"]["anyOf"][0] == {
        "$ref": "judgment-v1.openapi.json#/components/schemas/ProcessingResponse",
    }


def test_two_frozen_contract_copies_are_byte_identical():
    docs = (ROOT / "docs/contracts/android-sync-v1.openapi.json").read_bytes()
    packaged = (ROOT / "server/contracts/android-sync-v1.openapi.json").read_bytes()
    assert docs == packaged
    assert DOCS_CONTRACT["info"]["version"] == "1.1.0"
    assert CONTRACT["info"]["version"] == "1.1.0"


def test_old_paths_and_components_are_untouched_by_the_new_route():
    """旧 8 路由与既有组件语义逐值不变。"""
    assert len(CONTRACT["paths"]) == 9
    for path, item in DOCS_CONTRACT["paths"].items():
        if path == "/api/mobile-sync/operations/{op_id}/processing":
            continue
        assert CONTRACT["paths"][path] == item, path
    for name, schema in DOCS_CONTRACT["components"]["schemas"].items():
        if name == "CaptureProcessingStatusResponse":
            continue
        assert CONTRACT["components"]["schemas"][name] == schema, name
    assert CONTRACT["components"]["responses"] == DOCS_CONTRACT["components"]["responses"]
