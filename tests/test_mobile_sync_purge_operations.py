"""T15 第 7 批：`diary_purge` 的真实清除闭包、无正文删除证明与生命周期。

旧 `POST /api/diaries/{id}/purge` 与 ops `diary_purge` 共用
`server/dataset_service.py::purge_diary()`；真正的删除闭包仍只有
`Database.purge_source()` 一份实现。每个用例都走真实
`POST /api/mobile-sync/operations`（或真实旧 HTTP），断言真实
`diaries` / `diary_revisions` / `diary_drafts` / `dataset_items` /
`memory_index` / `dataset_exports` / `judgment_case_versions` /
`review_events` / `sync_changes` / `sync_operation_receipts` 与回执同事务。

两个 scope 按真实生命周期给出回执：

- `scope=diary`：日记行与派生内容在本事务内删除，提交证明本身就是无正文
  删除证明（`state=deleted` + `entity_deleted`）；
- `scope=content_only`：正文清空、日记行保留为 `withdrawn` 日记，目标没有被
  删除，所以本 op 的回执仍是真实 `applied`；被清正文的旧回执由既有 purge
  重写路径变成无正文删除证明。

故障用已有触发器与 monkeypatch 落在真实清除之后，用整库逻辑快照证明回滚。
只用临时合成库与合成日记/案例，不启动 writing worker、模型或外部服务。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from server.db import Database
from server.main import create_app
from server.plugins.export import module as export_plugin
from server.plugins.judgments import module as judgments_plugin
from server.plugins.mobile_sync import module as mobile_sync_plugin
from server.plugins.review import module as review_plugin
from server.sync import details as detail_store
from server.sync import service
from server.sync import snapshots
from server.sync.journal import current_entity_version
from server.sync.schema import FEATURES
from tests.test_mobile_sync_judgment_operations import _answer_op, _review_op, _seed_case
from tests.test_mobile_sync_operations import (
    CONTRACT,
    CONTRACT_VERSION,
    FLUSH_FAILURE_TRIGGER,
    MARKER,
    OPS_PATH,
    PASSWORD,
    RECEIPT_FAILURE_TRIGGER,
    REQUEST_VALIDATOR,
    _assert_error,
    _db_image,
    _get,
    _metadata,
    _next_generation,
    _op,
    _post,
    _registry,
    _result,
    _result_value,
    _schema,
)
from tests.test_mobile_sync_withdrawal_operations import (
    QUOTE,
    _assert_group_last_seq,
    _create_export,
    _create_judgment_export,
    _diary_state,
    _item_state,
    _max_seq,
    _seed_diary,
    _seed_item,
    _sync_memory,
)

ROOT = Path(__file__).resolve().parents[1]
# 正文标记：清除回执/状态不得回传被清正文。
SECRET = "合成清除正文-不得外泄-4f2c"
BODY = f"{SECRET}：今天在安静的环境里整理工位。"


@pytest.fixture
def purge_api(tmp_path, monkeypatch):
    """同步/审核/导出路由：真实 personal+judgment 导出，不创建 JobWorker 或模型。"""
    monkeypatch.delenv("PENSIEVE_MAINTENANCE", raising=False)
    app = create_app(
        db_path=tmp_path / "purge-operations.db",
        auth_password=PASSWORD,
        plugins=(mobile_sync_plugin, review_plugin, export_plugin, judgments_plugin),
    )
    assert not hasattr(app.state, "job_worker")
    try:
        with TestClient(app) as client:
            assert client.post("/api/login", json={"password": PASSWORD}).status_code == 200
            yield app, client, app.state.db
    finally:
        app.state.db.close()


# —— 夹具 ——————————————————————————————————————


def _purge_op(op_id: str, *, diary_id: str, expected: int, scope: str = "diary",
              depends_on: list[str] | None = None) -> dict:
    return {
        "op_id": op_id,
        "type": "diary_purge",
        "entity_id": diary_id,
        "expected_version": expected,
        "client_entity_id": None,
        "diary_date": None,
        "diary_generation": None,
        "payload": {"scope": scope, "confirm": True},
        "depends_on": list(depends_on or []),
    }


def _assert_purge_deleted(result: dict, *, diary_id: str, entity_version: int,
                          entity_generation: int,
                          committed_seq: int | None = None) -> dict:
    _schema("OperationResult", result)
    assert result["state"] == "deleted"
    assert result["error"]["code"] == "entity_deleted"
    assert result["error"]["retryable"] is False
    receipt = result["receipt"]
    _schema("OperationReceipt", receipt)
    assert receipt["applied"] is True and receipt["deleted"] is True
    assert receipt["entity_ref"] == {"entity_type": "diary", "entity_id": diary_id}
    assert receipt["result_version"] == entity_version, "必须是删除登记后的真实 outer 版本"
    assert receipt["entity_generation"] == entity_generation
    assert receipt["client_entity_id"] is None
    assert receipt["revision_id"] is None and receipt["run_id"] is None
    if committed_seq is not None:
        assert receipt["committed_seq"] == committed_seq
    return receipt


def _assert_purge_applied(result: dict, *, diary_id: str, entity_version: int,
                          entity_generation: int,
                          committed_seq: int | None = None) -> dict:
    _schema("OperationResult", result)
    assert result["state"] == "applied" and result["error"] is None
    receipt = result["receipt"]
    _schema("OperationReceipt", receipt)
    assert receipt["applied"] is True and receipt["deleted"] is False, (
        "content_only 保留 withdrawn 墓碑，目标没有被删除，不能谎报 deleted"
    )
    assert receipt["entity_ref"] == {"entity_type": "diary", "entity_id": diary_id}
    assert receipt["result_version"] == entity_version
    assert receipt["entity_generation"] == entity_generation
    assert receipt["client_entity_id"] is None
    assert receipt["revision_id"] is None and receipt["run_id"] is None
    if committed_seq is not None:
        assert receipt["committed_seq"] == committed_seq
    return receipt


def _stored_row(db, op_id: str) -> dict:
    row = db._conn.execute(
        "SELECT * FROM sync_operation_receipts WHERE op_id=?", (op_id,)
    ).fetchone()
    assert row is not None
    return dict(row)


def _detail_status(client, entity_type: str, entity_id: str, version: int) -> int:
    ref = detail_store.make_detail_ref(entity_type, entity_id, version)
    return client.get(f"/api/mobile-sync/details/{ref}").status_code


# —— 正向：diary scope 的提交证明就是无正文删除证明 —————————————


def test_diary_scope_purge_writes_a_bodyless_deletion_proof(purge_api):
    _app, client, db = purge_api
    epoch = _metadata(db)["epoch"]
    date = "2027-01-06"
    generation = _next_generation(db, date)
    [created] = _result(_post(client, epoch, _op(
        "op-purge-draft", client_entity_id="cli-purge-draft", diary_date=date,
        diary_generation=generation, body=BODY,
    )))
    assert created["state"] == "applied"
    diary_id = created["receipt"]["entity_ref"]["entity_id"]
    draft_version = created["receipt"]["result_version"]
    [updated] = _result(_post(client, epoch, _op(
        "op-purge-draft-update", entity_id=diary_id, expected_version=draft_version,
        body=BODY + "\n追加。",
    )))
    assert updated["state"] == "applied"
    # 同一 client_entity_id 的另一 op：真实 applied=false 去重证明（ensure）。
    [ensured] = _result(_post(client, epoch, _op(
        "op-purge-ensure", client_entity_id="cli-purge-draft", diary_date=date,
        diary_generation=generation, body="另一份内容",
    )))
    assert ensured["receipt"]["applied"] is False
    # 原拒绝：清除后必须仍是原拒绝，不能升级成删除证明。
    [conflict] = _result(_post(client, epoch, _op(
        "op-purge-conflict", entity_id=diary_id,
        expected_version=updated["receipt"]["result_version"] + 99, body="冲突内容",
    )))
    assert conflict["state"] == "conflict" and conflict["receipt"] is None

    diary_version = current_entity_version(db, "diary", diary_id)
    op = _purge_op("op-purge-diary", diary_id=diary_id, expected=diary_version)
    [applied] = _result(_post(client, epoch, op))
    seq = _max_seq(db)
    receipt = _assert_purge_deleted(
        applied, diary_id=diary_id, entity_version=diary_version + 1,
        entity_generation=generation, committed_seq=seq,
    )
    _assert_group_last_seq(
        db, entity_type="diary", entity_id=diary_id, committed_seq=receipt["committed_seq"],
    )

    # 同一次提交：日记/草稿行消失；回执本身不含被清正文。
    assert db.get_diary(diary_id) is None
    assert db.get_draft(diary_id) is None
    assert db._conn.execute(
        "SELECT COUNT(*) FROM diary_revisions WHERE diary_id=?", (diary_id,)
    ).fetchone()[0] == 0
    stored = _stored_row(db, "op-purge-diary")
    assert stored["state"] == "deleted" and stored["applied"] == 1
    assert SECRET not in stored["result_json"]
    assert _registry(db, "diary", diary_id)["lifecycle"] == "deleted"
    assert json.loads(_registry(db, "diary", diary_id)["tombstone_json"])["generation"] == generation

    # 第一响应与 GET/同键重放逐字段一致（不靠再执行补证明）。
    status = _get(client, "op-purge-diary", epoch).json()
    _schema("OperationStatusResponse", status)
    assert status == applied
    assert _result(_post(client, epoch, op))[0] == applied
    assert SECRET not in json.dumps(status, ensure_ascii=False)

    # 既有回执规则：原 applied 变无正文删除证明；false ensure 原样保留
    # applied/applied=false，GET 叠加 deleted；原拒绝保持原拒绝。
    rewritten = json.loads(_stored_row(db, "op-purge-draft-update")["result_json"])
    assert rewritten["state"] == "deleted"
    assert rewritten["receipt"]["applied"] is True
    assert rewritten["receipt"]["deleted"] is True
    assert rewritten["error"]["code"] == "entity_deleted"
    for field in ("result_version", "committed_seq", "request_hash"):
        assert rewritten["receipt"][field] == updated["receipt"][field]
    assert _get(client, "op-purge-draft-update", epoch).json() == rewritten

    ensure_row = _stored_row(db, "op-purge-ensure")
    ensure_stored = json.loads(ensure_row["result_json"])
    assert ensure_stored["state"] == "applied" and ensure_row["applied"] == 0
    ensure_status = _get(client, "op-purge-ensure", epoch).json()
    assert ensure_status["state"] == "deleted"
    assert ensure_status["receipt"]["applied"] is False
    assert ensure_status["receipt"]["deleted"] is True
    for field in ("result_version", "committed_seq", "request_hash"):
        assert ensure_status["receipt"][field] == ensured["receipt"][field]
    assert _get(client, "op-purge-conflict", epoch).json() == conflict


# —— 正向：清除个人 + 判断两个来源域与内存召回 —————————————


def test_diary_scope_purge_removes_personal_and_judgment_content(purge_api):
    _app, client, db = purge_api
    epoch = _metadata(db)["epoch"]
    case = _seed_case(db, case_id="case-purge-cascade", diary_date="2027-01-07")
    diary_id = case["diary_id"]
    revision = db.get_revision(db.list_revisions(diary_id)[-1]["id"])
    [answered] = _result(_post(client, epoch, _answer_op(
        "op-purge-answer", case_id=case["case_id"], expected=1,
        action="select", option_id="walk",
    )))
    [reviewed] = _result(_post(client, epoch, _review_op(
        "op-purge-review", case_id=case["case_id"],
        expected=answered["receipt"]["result_version"], training=True,
    )))
    assert reviewed["state"] == "applied"
    judgment_export = _create_judgment_export(client, case["case_id"])
    item = _seed_item(
        db, diary_id=diary_id, revision_id=revision["id"],
        raw_text=revision["raw_text"], quote="散步", item_id="item-purge-cascade",
    )
    adapter = _sync_memory(db, "item-purge-cascade")
    assert [record.item_id for record in adapter.recall("散步")] == ["item-purge-cascade"]
    export = _create_export(client)
    before = _item_state(db, "item-purge-cascade")
    # 其他来源：另一篇合成日记的条目/详情/召回在清除后必须保持原样。
    other = _seed_diary(db, "2027-01-08")
    other_item = _seed_item(
        db, diary_id=other["diary"]["id"], revision_id=other["revision"]["id"],
        raw_text=other["revision"]["raw_text"], quote=QUOTE,
        item_id="item-purge-other",
    )
    other_registry = _registry(db, "diary", other["diary"]["id"])
    assert _detail_status(client, "diary", diary_id, 1) == 200

    op = _purge_op("op-purge-cascade", diary_id=diary_id,
                   expected=current_entity_version(db, "diary", diary_id))
    generation = int(_registry(db, "diary", diary_id)["diary_generation"])
    [applied] = _result(_post(client, epoch, op))
    receipt = _assert_purge_deleted(
        applied, diary_id=diary_id, entity_version=current_entity_version(db, "diary", diary_id),
        entity_generation=generation,
    )
    assert _get(client, "op-purge-cascade", epoch).json() == applied

    # 业务删除与私密详情/来源清理在同一次提交里完成。
    assert db.get_diary(diary_id) is None
    assert db.get_draft(diary_id) is None
    assert db._conn.execute(
        "SELECT COUNT(*) FROM candidates WHERE revision_id=?", (revision["id"],)
    ).fetchone()[0] == 0
    assert db._conn.execute(
        "SELECT COUNT(*) FROM dataset_items WHERE id='item-purge-cascade'"
    ).fetchone()[0] == 0
    assert db._conn.execute(
        "SELECT COUNT(*) FROM judgment_case_versions WHERE case_id=?", (case["case_id"],)
    ).fetchone()[0] == 0
    assert db._conn.execute(
        "SELECT COUNT(*) FROM memory_index WHERE item_id='item-purge-cascade'"
    ).fetchone()[0] == 0
    assert adapter.recall("散步") == []
    assert _detail_status(client, "diary", diary_id, 1) in (404, 410), (
        "清除后的旧详情不得继续可读"
    )
    assert client.get(export["url"]).status_code == 410, "两个真实非空导出域都必须失效"
    assert client.get(judgment_export["url"]).status_code == 409
    assert _get(client, "op-purge-answer", epoch).json()["state"] == "deleted"
    assert _get(client, "op-purge-review", epoch).json()["state"] == "deleted"
    after = _item_state(db, "item-purge-cascade")
    assert after["status"] is None
    assert after["memory_rows"] == 0 and after["links"] == 0
    assert after["eligible"] > before["eligible"], "删除条目必须推进导出资格版本"
    assert receipt["entity_generation"] == generation

    # 其他来源不受影响：日记条目、registry 与召回仍有效。
    assert db.get_diary(other["diary"]["id"]) is not None
    assert next(i for i in db.list_dataset_items()
                if i["id"] == "item-purge-other")["status"] == "approved"
    assert other_item["status"] == "approved"
    assert _registry(db, "diary", other["diary"]["id"]) == other_registry
    other_adapter = _sync_memory(db, "item-purge-other")
    assert [record.item_id for record in other_adapter.recall(QUOTE)] == ["item-purge-other"]


# —— 正向：content_only 保留已清正文的 withdrawn 日记 ——————————————————


def test_content_only_purge_keeps_cleared_withdrawn_diary(purge_api):
    _app, client, db = purge_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2027-01-09")
    diary_id = seed["diary"]["id"]
    [updated] = _result(_post(client, epoch, _op(
        "op-purge-content-draft", entity_id=diary_id,
        expected_version=db.get_draft(diary_id)["draft_version"], body=BODY,
    )))
    assert updated["state"] == "applied"
    version = current_entity_version(db, "diary", diary_id)
    op = _purge_op("op-purge-content", diary_id=diary_id, expected=version,
                   scope="content_only")
    [applied] = _result(_post(client, epoch, op))
    receipt = _assert_purge_applied(
        applied, diary_id=diary_id, entity_version=version + 1, entity_generation=1,
        committed_seq=_max_seq(db),
    )
    _assert_group_last_seq(
        db, entity_type="diary", entity_id=diary_id, committed_seq=receipt["committed_seq"],
    )
    assert _get(client, "op-purge-content", epoch).json() == applied
    assert _result(_post(client, epoch, op))[0] == applied

    # 实际行为：日记行仍在但已撤回，正文/草稿/修订原文清空。
    diary = db.get_diary(diary_id)
    assert diary is not None and diary["content"] == ""
    assert db.is_withdrawn(diary_id) is True
    assert db.get_draft(diary_id)["body"] == ""
    assert db.get_draft(diary_id)["accepted_spans"] == []
    for row in db.list_revisions(diary_id):
        assert db.get_revision(row["id"])["raw_text"] == ""
    registry = _registry(db, "diary", diary_id)
    assert registry["lifecycle"] == "withdrawn"
    assert int(registry["entity_version"]) == version + 1
    latest = db._conn.execute(
        "SELECT lifecycle, operation, projection_json FROM sync_changes"
        " WHERE entity_type='diary' AND entity_id=? ORDER BY seq DESC LIMIT 1",
        (diary_id,),
    ).fetchone()
    assert latest["lifecycle"] == "withdrawn" and latest["operation"] == "upsert"
    projection = json.loads(latest["projection_json"])
    assert projection["entity_type"] == "diary" and projection["withdrawn"] is True
    assert SECRET not in (db.get_diary(diary_id)["content"] or "")

    # 被清正文的旧 applied 回执变无正文删除证明（既有 rewrite 规则不变）。
    rewritten = json.loads(_stored_row(db, "op-purge-content-draft")["result_json"])
    assert rewritten["state"] == "deleted"
    assert rewritten["receipt"]["applied"] is True and rewritten["receipt"]["deleted"] is True

    # 仍然存在的 withdrawn 日记可以再按真实版本做一次完整清除（不是“已删”拒绝）。
    full = _purge_op("op-purge-content-full", diary_id=diary_id,
                     expected=version + 1)
    [deleted] = _result(_post(client, epoch, full))
    _assert_purge_deleted(
        deleted, diary_id=diary_id, entity_version=version + 2, entity_generation=1,
    )
    assert db.get_diary(diary_id) is None
    old_proof = _get(client, op["op_id"], epoch).json()
    assert old_proof["state"] == "deleted"
    assert old_proof["receipt"]["result_version"] == receipt["result_version"]
    assert old_proof["receipt"]["committed_seq"] == receipt["committed_seq"]
    assert _result(_post(client, epoch, op))[0] == old_proof


# —— 重放/重启/同键异文 —————————————————————————————


@pytest.mark.parametrize("scope", ["diary", "content_only"])
def test_same_key_replay_restart_and_different_payload(purge_api, scope):
    _app, client, db = purge_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2027-01-10")
    diary_id = seed["diary"]["id"]
    op = _purge_op("op-purge-replay", diary_id=diary_id,
                   expected=current_entity_version(db, "diary", diary_id), scope=scope)
    [applied] = _result(_post(client, epoch, op))

    restarted = Database(db.path)
    try:
        body = {"contract_version": CONTRACT_VERSION, "epoch": epoch, "operations": [op]}
        [replayed] = _result_value(service.submit_operation(restarted, body=body))
        assert replayed == applied, "重启后同一 op 必须返回同一存储清除回执"
        assert restarted._conn.execute(
            "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id=?", (op["op_id"],)
        ).fetchone()[0] == 1

        # 同键异文：operation_key_reused，原行不变、业务不变、不写第二行。
        other_scope = "content_only" if scope == "diary" else "diary"
        reused = {**op, "payload": {"scope": other_scope, "confirm": True}}
        [reused_result] = _result_value(service.submit_operation(
            restarted,
            body={"contract_version": CONTRACT_VERSION, "epoch": epoch,
                  "operations": [reused]},
        ))
        _schema("OperationResult", reused_result)
        assert reused_result["state"] == "rejected"
        assert reused_result["receipt"] is None
        assert reused_result["error"]["code"] == "operation_key_reused"
        assert restarted._conn.execute(
            "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id=?", (op["op_id"],)
        ).fetchone()[0] == 1
        assert (db.get_diary(diary_id) is None) == (scope == "diary")
        assert _result(_post(client, epoch, op))[0] == applied
    finally:
        restarted.close()


# —— 两连接同一 op 竞态 ————————————————————————————————


@pytest.mark.parametrize("scope", ["diary", "content_only"])
def test_two_connections_submit_the_same_purge_only_once(purge_api, scope):
    _app, client, db = purge_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2027-01-11")
    diary_id = seed["diary"]["id"]
    _seed_item(db, diary_id=diary_id, revision_id=seed["revision"]["id"],
               raw_text=seed["revision"]["raw_text"], quote=QUOTE,
               item_id="item-purge-race")
    op = _purge_op("op-purge-race", diary_id=diary_id,
                   expected=current_entity_version(db, "diary", diary_id), scope=scope)
    before_seq = _max_seq(db)
    body = {"contract_version": CONTRACT_VERSION, "epoch": epoch, "operations": [op]}
    other = Database(db.path)
    barrier = threading.Barrier(2)
    results: list[dict] = []
    errors: list[BaseException] = []

    def worker(database):
        try:
            barrier.wait(timeout=10)
            results.append(service.submit_operation(database, body=body))
        except BaseException as exc:  # noqa: BLE001 - 失败原样回传断言
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(db,)),
        threading.Thread(target=worker, args=(other,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    try:
        assert all(not thread.is_alive() for thread in threads)
        assert not errors, errors
        values = [_result_value(value)[0] for value in results]
        assert len(values) == 2
        assert values[0] == values[1], "同 op 竞争必须是同一存储清除回执"
        expected_state = "deleted" if scope == "diary" else "applied"
        assert all(value["state"] == expected_state for value in values)
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id='op-purge-race'"
        ).fetchone()[0] == 1
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE entity_type='diary'"
            " AND entity_id=? AND seq>?", (diary_id, before_seq)
        ).fetchone()[0] == 1, "同 op 竞争只能登记一次日记变化"
        assert (db.get_diary(diary_id) is None) == (scope == "diary")
    finally:
        other.close()


# —— 稳定拒绝：缺目标/0/陈旧版本/owner/confirm —————————————


def test_missing_zero_stale_owner_and_confirm_are_stable(purge_api):
    _app, client, db = purge_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2027-01-12")
    diary_id = seed["diary"]["id"]
    before = _db_image(db)

    [zero] = _result(_post(client, epoch, _purge_op(
        "op-purge-zero", diary_id=None, expected=0,
    )))
    assert zero["state"] == "rejected" and zero["receipt"] is None
    assert zero["error"]["code"] == "invalid_request"
    [missing] = _result(_post(client, epoch, _purge_op(
        "op-purge-missing", diary_id="diary-does-not-exist", expected=1,
    )))
    assert missing["state"] == "rejected" and missing["receipt"] is None
    assert missing["error"]["code"] == "invalid_request"
    version = current_entity_version(db, "diary", diary_id)
    [stale] = _result(_post(client, epoch, _purge_op(
        "op-purge-stale", diary_id=diary_id, expected=version + 3,
    )))
    assert stale["state"] == "conflict" and stale["receipt"] is None
    assert stale["error"]["code"] == "version_conflict"
    assert stale["error"]["current_version"] == version
    assert _get(client, "op-purge-stale", epoch).json() == stale
    after_rejections = _db_image(db)
    for table in ("diaries", "diary_revisions", "diary_drafts", "dataset_items",
                  "memory_index", "review_events", "sync_changes"):
        assert after_rejections[table] == before[table], f"拒绝不得写 {table}"

    # 异 owner：owner 按真实 diaries 行核对，归属无法证明时稳定拒绝。
    with db.transaction():
        db._conn.execute("UPDATE diaries SET owner_id='other' WHERE id=?", (diary_id,))
    [foreign] = _result(_post(client, epoch, _purge_op(
        "op-purge-foreign", diary_id=diary_id, expected=version,
    )))
    assert foreign["state"] == "rejected" and foreign["receipt"] is None
    assert foreign["error"]["code"] == "invalid_request"
    assert db.get_diary(diary_id) is not None
    with db.transaction():
        db._conn.execute("UPDATE diaries SET owner_id='pensieve' WHERE id=?", (diary_id,))

    # confirm=false / 旧 all scope 不是合法 wire：请求级拒绝，不写业务/回执。
    before = _db_image(db)
    for bad in (
        {**_purge_op("op-purge-noconfirm", diary_id=diary_id, expected=version),
         "payload": {"scope": "diary", "confirm": False}},
        {**_purge_op("op-purge-oldall", diary_id=diary_id, expected=version),
         "payload": {"scope": "all", "confirm": True}},
    ):
        body = {"contract_version": CONTRACT_VERSION, "epoch": epoch, "operations": [bad]}
        assert not REQUEST_VALIDATOR.is_valid(body), "冻结信封必须拒绝非法 confirm/scope"
        _assert_error(client.post(OPS_PATH, json=body), 400, "invalid_request")
        assert db._conn.execute(
            "SELECT 1 FROM sync_operation_receipts WHERE op_id=?", (bad["op_id"],)
        ).fetchone() is None
    assert _db_image(db) == before, "请求级非法信封不得写业务/回执/日志"
    assert db.is_withdrawn(diary_id) is False


# —— 依赖与撤下 feature ——————————————————————————————


def test_purge_receipt_supports_dependency_and_feature_withdrawal(purge_api, monkeypatch):
    _app, client, db = purge_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2027-01-13")
    diary_id = seed["diary"]["id"]
    op = _purge_op("op-purge-dep", diary_id=diary_id,
                   expected=current_entity_version(db, "diary", diary_id))
    [applied] = _result(_post(client, epoch, op))
    assert applied["state"] == "deleted"

    # 删除证明仍是完整历史成功证明：可以作为后续创建 op 的依赖。
    date = "2027-01-14"
    [successor] = _result(_post(client, epoch, _op(
        "op-purge-dep-next", client_entity_id="cli-purge-dep-next", diary_date=date,
        diary_generation=_next_generation(db, date), body="依赖删除证明",
        depends_on=["op-purge-dep"],
    )))
    assert successor["state"] == "applied"

    # 撤下 feature：已知回执 GET/重放仍可用；新 op 请求级拒绝。
    monkeypatch.setattr(service, "FEATURES", ("save_draft",))
    assert _get(client, "op-purge-dep", epoch).json() == applied
    assert _result(_post(client, epoch, op))[0] == applied
    other = _seed_diary(db, "2027-01-15")
    blocked = _post(client, epoch, _purge_op(
        "op-purge-feature-off", diary_id=other["diary"]["id"],
        expected=current_entity_version(db, "diary", other["diary"]["id"]),
    ))
    _assert_error(blocked, 400, "invalid_request")
    assert db.get_diary(other["diary"]["id"]) is not None
    assert db._conn.execute(
        "SELECT 1 FROM sync_operation_receipts WHERE op_id='op-purge-feature-off'"
    ).fetchone() is None


# —— 清除后：新 op 稳定拒绝、旧映射不复活、日期 generation+1 重建 ————————


def test_after_purge_new_ops_and_old_mapping_cannot_resurrect(purge_api):
    _app, client, db = purge_api
    epoch = _metadata(db)["epoch"]
    date = "2027-01-16"
    generation = _next_generation(db, date)
    [created] = _result(_post(client, epoch, _op(
        "op-purge-recreate", client_entity_id="cli-purge-recreate", diary_date=date,
        diary_generation=generation, body=BODY,
    )))
    diary_id = created["receipt"]["entity_ref"]["entity_id"]
    version = current_entity_version(db, "diary", diary_id)
    op = _purge_op("op-purge-recreate-purge", diary_id=diary_id, expected=version)
    [deleted] = _result(_post(client, epoch, op))
    _assert_purge_deleted(deleted, diary_id=diary_id, entity_version=version + 1,
                          entity_generation=generation)

    # 已删目标：不同 op 稳定拒绝，无伪造 applied/seq。
    image = _db_image(db)
    [again] = _result(_post(client, epoch, _purge_op(
        "op-purge-recreate-again", diary_id=diary_id, expected=version + 1,
    )))
    assert again["state"] == "deleted" and again["receipt"] is None
    assert again["error"]["code"] == "entity_deleted"
    after_reject = _db_image(db)
    for table in ("diaries", "diary_revisions", "diary_drafts", "dataset_items",
                  "memory_index", "review_events", "sync_changes",
                  "sync_entity_registry", "sync_date_generations"):
        assert after_reject[table] == image[table], f"已删目标的新 op 不得写 {table}"
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id='op-purge-recreate-again'"
    ).fetchone()[0] == 1

    # 旧 client_entity_id 不能复活；必须新 id + 墓碑 generation+1。
    [resurrect] = _result(_post(client, epoch, _op(
        "op-purge-resurrect", client_entity_id="cli-purge-recreate", diary_date=date,
        diary_generation=generation, body="试图复活",
    )))
    assert resurrect["state"] == "deleted" and resurrect["receipt"] is None
    assert resurrect["error"]["code"] == "entity_deleted"
    assert db.get_diary_by_date(date) is None
    assert _next_generation(db, date) == generation + 1

    [rebuilt] = _result(_post(client, epoch, _op(
        "op-purge-rebuild", client_entity_id="cli-purge-rebuild", diary_date=date,
        diary_generation=generation + 1, body="同日重建",
    )))
    assert rebuilt["state"] == "applied"
    assert rebuilt["receipt"]["entity_generation"] == generation + 1
    assert rebuilt["receipt"]["entity_ref"]["entity_id"] != diary_id
    # 原清 op 的重放/GET 仍是原删除证明，不被重建影响。
    assert _result(_post(client, epoch, op))[0] == deleted
    assert _get(client, "op-purge-recreate-purge", epoch).json() == deleted


# —— 故障：真实清除之后整库回滚，重试后旧正文/导出不可读 ———————————


@pytest.mark.parametrize("fault", ["domain", "receipt", "flush"])
@pytest.mark.parametrize("scope", ["diary", "content_only"])
def test_purge_failures_roll_back_the_whole_closure(purge_api, monkeypatch, fault, scope):
    _app, client, db = purge_api
    epoch = _metadata(db)["epoch"]
    case = _seed_case(db, case_id="case-purge-fault", diary_date="2027-01-17")
    diary_id = case["diary_id"]
    revision = db.get_revision(db.list_revisions(diary_id)[-1]["id"])
    [answered] = _result(_post(client, epoch, _answer_op(
        "op-purge-fault-answer", case_id=case["case_id"], expected=1,
        action="select", option_id="walk",
    )))
    [reviewed] = _result(_post(client, epoch, _review_op(
        "op-purge-fault-review", case_id=case["case_id"],
        expected=answered["receipt"]["result_version"], training=True,
    )))
    assert reviewed["state"] == "applied"
    judgment_export = _create_judgment_export(client, case["case_id"])
    _seed_item(db, diary_id=diary_id, revision_id=revision["id"],
               raw_text=revision["raw_text"], quote="散步", item_id="item-purge-fault")
    adapter = _sync_memory(db, "item-purge-fault")
    export = _create_export(client)
    before = _diary_state(db, diary_id)
    item_before = _item_state(db, "item-purge-fault")
    op = _purge_op("op-purge-fault", diary_id=diary_id,
                   expected=before["version"], scope=scope)
    status_image = _db_image(db)
    answer_before = _get(client, "op-purge-fault-answer", epoch).json()
    assert _db_image(db) == status_image, "operation status must remain read-only"
    review_before = _get(client, "op-purge-fault-review", epoch).json()
    assert _db_image(db) == status_image, "operation status must remain read-only"
    # 首次详情读可合法初始化；冻结它之后、故障请求之前的精确全表图像。
    assert _detail_status(client, "diary", diary_id, 1) == 200
    image = _db_image(db)
    trigger = None

    def explode(*_args, **_kwargs):
        raise RuntimeError(MARKER)

    if fault == "domain":
        # 业务删除/详情清理/journal 已写入之后失败（log_review 在领域末尾）。
        monkeypatch.setattr("server.dataset_service.log_review", explode)
    elif fault == "receipt":
        trigger = RECEIPT_FAILURE_TRIGGER
        db._conn.execute(trigger)
    else:
        trigger = FLUSH_FAILURE_TRIGGER
        db._conn.execute(trigger)
    try:
        _assert_error(_post(client, epoch, op), 500, "internal_error")
        assert _db_image(db) == image, (
            "业务删除/私密详情/旧回执/导出/记忆/日志/回执必须整体回滚"
        )
        assert _diary_state(db, diary_id) == before
        assert _item_state(db, "item-purge-fault") == item_before
        assert db.get_diary(diary_id) is not None
        assert db._conn.execute(
            "SELECT COUNT(*) FROM dataset_items WHERE id='item-purge-fault'"
        ).fetchone()[0] == 1
        assert [record.item_id for record in adapter.recall("散步")] == ["item-purge-fault"]
        still = client.get(export["url"])
        assert still.status_code == 200 and still.content == export["content"]
        still_judgment = client.get(judgment_export["url"])
        assert still_judgment.status_code == 200
        assert still_judgment.content == judgment_export["content"]
        assert _detail_status(client, "diary", diary_id, 1) == 200
        assert _get(client, "op-purge-fault-answer", epoch).json() == answer_before
        assert _get(client, "op-purge-fault-review", epoch).json() == review_before
        assert db._conn.execute(
            "SELECT 1 FROM sync_operation_receipts WHERE op_id=?", (op["op_id"],)
        ).fetchone() is None
    finally:
        if fault == "domain":
            monkeypatch.undo()
        else:
            db._conn.execute(
                "DROP TRIGGER "
                + ("probe_op_receipt_failure" if fault == "receipt"
                   else "probe_op_flush_failure")
            )
            db._commit()

    [recovered] = _result(_post(client, epoch, op))
    if scope == "diary":
        _assert_purge_deleted(
            recovered, diary_id=diary_id, entity_version=before["version"] + 1,
            entity_generation=1,
        )
    else:
        _assert_purge_applied(
            recovered, diary_id=diary_id, entity_version=before["version"] + 1,
            entity_generation=1, committed_seq=_max_seq(db),
        )
        assert db.get_diary(diary_id)["content"] == ""
        assert db.is_withdrawn(diary_id)
        assert all(db.get_revision(row["id"])["raw_text"] == ""
                   for row in db.list_revisions(diary_id))
    assert _get(client, op["op_id"], epoch).json() == recovered
    assert (db.get_diary(diary_id) is None) == (scope == "diary")
    assert db._conn.execute(
        "SELECT COUNT(*) FROM memory_index WHERE item_id='item-purge-fault'"
    ).fetchone()[0] == 0
    assert adapter.recall("散步") == [], "清除成功后旧条目不得再被召回"
    assert client.get(export["url"]).status_code == 410
    assert client.get(judgment_export["url"]).status_code == 409
    assert _detail_status(client, "diary", diary_id, 1) in (404, 410)
    assert _get(client, "op-purge-fault-answer", epoch).json()["state"] == "deleted"
    assert _get(client, "op-purge-fault-review", epoch).json()["state"] == "deleted"


# —— 旧 HTTP 入口与共享领域等价 ————————————————————————


def test_old_http_purge_entry_shares_the_domain(purge_api):
    _app, client, db = purge_api
    seed = _seed_diary(db, "2027-01-18")
    diary_id = seed["diary"]["id"]
    _seed_item(db, diary_id=diary_id, revision_id=seed["revision"]["id"],
               raw_text=seed["revision"]["raw_text"], quote=QUOTE,
               item_id="item-purge-old")
    version = current_entity_version(db, "diary", diary_id)

    missing = client.post("/api/diaries/diary-does-not-exist/purge",
                          json={"scope": "all", "confirm": True, "expected_version": 0})
    assert missing.status_code == 404, missing.text
    assert missing.json()["detail"] == "日记不存在"
    no_confirm = client.post(f"/api/diaries/{diary_id}/purge",
                             json={"scope": "all", "expected_version": version})
    assert no_confirm.status_code == 400, no_confirm.text
    assert no_confirm.json()["detail"] == "永久清除需要明确确认"
    no_version = client.post(f"/api/diaries/{diary_id}/purge",
                             json={"scope": "all", "confirm": True})
    assert no_version.status_code == 400, no_version.text
    assert no_version.json()["detail"]["code"] == "version_required"
    stale = client.post(f"/api/diaries/{diary_id}/purge",
                        json={"scope": "all", "confirm": True,
                              "expected_version": version + 5})
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "version_conflict"
    assert db.get_diary(diary_id) is not None

    ok = client.post(f"/api/diaries/{diary_id}/purge",
                     json={"scope": "all", "confirm": True, "expected_version": version})
    assert ok.status_code == 200, ok.text
    assert ok.json() == {"ok": True, "scope": "all", "affected_items": 1}
    assert db.get_diary(diary_id) is None

    # 旧 wire 的 with_derived 仍等同完整清除（wire 不接受它，也不改旧语义）。
    derived = _seed_diary(db, "2027-01-19")
    _seed_item(db, diary_id=derived["diary"]["id"],
               revision_id=derived["revision"]["id"],
               raw_text=derived["revision"]["raw_text"], quote=QUOTE,
               item_id="item-purge-derived")
    with_derived = client.post(
        f"/api/diaries/{derived['diary']['id']}/purge",
        json={"scope": "with_derived", "confirm": True,
              "expected_version": current_entity_version(
                  db, "diary", derived["diary"]["id"])},
    )
    assert with_derived.status_code == 200, with_derived.text
    assert with_derived.json()["scope"] == "with_derived"
    assert db.get_diary(derived["diary"]["id"]) is None

    # 存量未登记日记：旧 HTTP 的 expected_version=0 是合法 CAS 令牌，行为保留。
    legacy_id = "diary-legacy-purge"
    with db.transaction():
        db._conn.execute(
            "INSERT INTO diaries(id, diary_date, content, created_at, updated_at)"
            " VALUES (?,?,?,?,?)",
            (legacy_id, "2027-01-20", BODY, "2027-01-20T00:00:00+00:00",
             "2027-01-20T00:00:00+00:00"),
        )
    assert current_entity_version(db, "diary", legacy_id) == 0
    legacy = client.post(f"/api/diaries/{legacy_id}/purge",
                         json={"scope": "content_only", "confirm": True,
                               "expected_version": 0})
    assert legacy.status_code == 200, legacy.text
    assert legacy.json() == {"ok": True, "scope": "content_only", "affected_items": 0}
    assert db.get_diary(legacy_id)["content"] == ""
    assert db.is_withdrawn(legacy_id) is True


# —— 契约：payload 未新增形状，公告集合同步 ————————————————


def test_purge_payload_and_feature_announcement():
    validator = Draft202012Validator({
        "$ref": "#/components/schemas/DiaryPurgePayload",
        "components": CONTRACT["components"],
    })
    validator.validate({"scope": "diary", "confirm": True})
    validator.validate({"scope": "content_only", "confirm": True})
    assert not validator.is_valid({"scope": "all", "confirm": True}), (
        "旧 HTTP 的 all/with_derived 不是合法 wire 值"
    )
    assert not validator.is_valid({"scope": "diary", "confirm": False})
    assert not validator.is_valid({"scope": "diary"})
    assert not validator.is_valid({"scope": "diary", "confirm": True, "extra": 1})
    frozen = (ROOT / "docs/contracts/android-sync-v1.openapi.json").read_bytes()
    shipped = (ROOT / "server/contracts/android-sync-v1.openapi.json").read_bytes()
    assert frozen == shipped, "机器契约未改，两份不得漂移"
    assert json.loads(frozen)["info"]["version"] == "1.1.0"

    assert FEATURES == (
        "save_draft", "capture", "judgment_answer", "judgment_review",
        "question_answer", "candidate_review", "item_supersede", "item_revoke",
        "diary_withdraw", "diary_purge", "dataset_export_create",
    )
    assert len(FEATURES) == len(set(FEATURES)) == 11


@pytest.mark.parametrize("damage", ["missing", "foreign_owner"])
def test_content_only_receipt_requires_actual_target_owner(purge_api, damage):
    _app, client, db = purge_api
    epoch = _metadata(db)["epoch"]
    diary_id = db.insert_diary("2027-01-20", BODY)["id"]
    op = _purge_op("op-purge-owner", diary_id=diary_id,
                   expected=current_entity_version(db, "diary", diary_id),
                   scope="content_only")
    [applied] = _result(_post(client, epoch, op))
    assert applied["state"] == "applied"
    # 合成损坏不登记墓碑，不能把缺失业务行冒充合法删除证明。
    with db.transaction():
        if damage == "missing":
            db._conn.execute("DELETE FROM diary_drafts WHERE diary_id=?", (diary_id,))
            db._conn.execute("DELETE FROM diaries WHERE id=?", (diary_id,))
        else:
            db._conn.execute("UPDATE diaries SET owner_id='other' WHERE id=?", (diary_id,))
    image = _db_image(db)
    _assert_error(_get(client, op["op_id"], epoch), 500, "internal_error")
    _assert_error(_post(client, epoch, op), 500, "internal_error")
    assert _db_image(db) == image


# —— B1：主动清除必须连同稀疏写前副本一起清掉 ————————————————


def _sparse_parent(db, *, epoch: str) -> str:
    """真实的稀疏父登记（B2 起公共 create 默认就是稀疏）。"""
    created = snapshots.create_snapshot(
        db, epoch=epoch, reason="initial", storage_kind="sparse"
    )
    return created["snapshot_id"]


@pytest.mark.parametrize("scope", ["diary", "content_only"])
def test_purge_clears_preimages_and_earlier_invalidated_exports(purge_api, scope):
    """主动 purge 同事务清掉来源闭包的写前副本，含两个真实导出域。

    §17 负控：只按 `_purge_sync_history` 最终来源边算闭包会漏掉较早被
    `invalidate_exports`/判断导出失效器命中的 export_file（它们清详情时已失去
    来源边）。这里用真实 HTTP 导出与真实 purge 入口，断言提交后目标身份与两个
    导出都没有任何写前副本，且旧快照不再被后续 journal 重新捕获。

    两个 scope 都跑：清除闭包与写前副本范围一致，但回执按各自原契约核
    （整源删除 `deleted`+applied、content_only 保留 withdrawn 日记所以仍是
    `applied`）。不能拿一个 scope 的回执结论外推到另一个。
    """
    _app, client, db = purge_api
    epoch = _metadata(db)["epoch"]
    case = _seed_case(db, case_id="case-purge-preimage", diary_date="2027-02-01")
    diary_id = case["diary_id"]
    revision = db.get_revision(db.list_revisions(diary_id)[-1]["id"])
    [_answered] = _result(_post(client, epoch, _answer_op(
        "op-purge-preimage-answer", case_id=case["case_id"], expected=1,
        action="select", option_id="walk",
    )))
    [_reviewed] = _result(_post(client, epoch, _review_op(
        "op-purge-preimage-review", case_id=case["case_id"],
        expected=_answered["receipt"]["result_version"], training=True,
    )))
    judgment_export = _create_judgment_export(client, case["case_id"])
    _seed_item(
        db, diary_id=diary_id, revision_id=revision["id"],
        raw_text=revision["raw_text"], quote="散步", item_id="item-purge-preimage",
    )
    export = _create_export(client)

    parent = _sparse_parent(db, epoch=epoch)
    # H 之后的真实业务写：写前副本冻结旧日记/草稿正文（清除后不得残留）。
    db.save_draft(diary_id, f"{SECRET}：H 之后的草稿正文。")
    before = db._conn.execute(
        "SELECT COUNT(*) FROM sync_snapshot_preimages WHERE snapshot_id=?", (parent,)
    ).fetchone()[0]
    assert before > 0

    op = _purge_op("op-purge-preimage", diary_id=diary_id,
                   expected=current_entity_version(db, "diary", diary_id), scope=scope)
    committed_copies = []
    def observe_commit(sql):
        if sql.strip().upper() != "RELEASE BUSINESS_0":
            return
        row = db._conn.execute(
            "SELECT status FROM sync_snapshots WHERE snapshot_id=?", (parent,),
        ).fetchone()
        if row is not None and row["status"] == "invalidated":
            committed_copies.append([tuple(copy) for copy in db._conn.execute(
                "SELECT entity_type,entity_id FROM sync_snapshot_preimages WHERE snapshot_id=?", (parent,),
            )])
    db._conn.set_trace_callback(observe_commit)
    try:
        [applied] = _result(_post(client, epoch, op))
    finally:
        db._conn.set_trace_callback(None)
    assert committed_copies and all(not copies for copies in committed_copies), (
        "purge must remove its preimages before the actual commit, before post-commit cleanup"
    )
    expected_state = "deleted" if scope == "diary" else "applied"
    assert applied["state"] == expected_state, (
        "整源删除的既有契约是 deleted 且 applied=1；content_only 保留 withdrawn 日记，"
        "回执仍是 applied。修测试预期，不改生产删除契约"
    )

    # 同一业务事务里清掉了闭包内全部身份（含两个真实导出）的写前副本。
    remaining = db._conn.execute(
        "SELECT entity_type, entity_id FROM sync_snapshot_preimages"
        " WHERE snapshot_id=?", (parent,)
    ).fetchall()
    assert remaining == [], f"清除后仍有写前副本：{remaining}"
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_snapshot_preimages WHERE entity_id=?", (export["id"],)
    ).fetchone()[0] == 0
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_snapshot_preimages WHERE entity_id=?",
        (judgment_export["id"],),
    ).fetchone()[0] == 0
    # 覆盖原始业务正文/详情的旧引用不可读，回执仍保留最小证明。
    assert _detail_status(client, "diary", diary_id, 1) in (404, 410)
    assert client.get(export["url"]).status_code == 410
    assert client.get(judgment_export["url"]).status_code == 409
    stored = _stored_row(db, "op-purge-preimage")
    assert stored["state"] == expected_state and stored["applied"] == 1
    assert SECRET not in stored["result_json"]
    assert _registry(db, "diary", diary_id)["lifecycle"] == (
        "deleted" if scope == "diary" else "withdrawn"
    )

    # 父登记同事务失效：purge 之后的新业务写不再被它捕获（不能把已清正文的
    # 旧态重新写回）。
    assert db._conn.execute(
        "SELECT 1 FROM sync_snapshots WHERE snapshot_id=? AND status IN ('open','complete')", (parent,)
    ).fetchone() is None
    other = _seed_diary(db, "2027-02-02")
    db.save_draft(other["diary"]["id"], "purge 之后的其它来源草稿。")
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_snapshot_preimages WHERE snapshot_id=?", (parent,)
    ).fetchone()[0] == 0

    # 主动清除删的是**按规则不该再发布**的正文：同一事务里预期详情事实也要一起
    # 更新，否则新稀疏快照会把合法清除误报成“固定版本详情丢失”。这里用真实
    # 公共 create/complete 验证：每个 current 投影都有同版本事实，且两个真实
    # 导出域（个人/判断）失效后不再预期任何正文。
    mismatch = db._conn.execute(
        "SELECT COUNT(*) FROM sync_projection p"
        " LEFT JOIN sync_detail_expectations e"
        "  ON e.owner_id=p.owner_id AND e.entity_type=p.entity_type"
        "  AND e.entity_id=p.entity_id"
        " WHERE e.entity_version IS NULL OR e.entity_version<>p.entity_version"
    ).fetchone()[0]
    assert mismatch == 0, "purge 之后仍有 current 投影缺少同版本预期详情事实"
    for export_id in (export["id"], judgment_export["id"]):
        row = db._conn.execute(
            "SELECT e.detail_bytes FROM sync_detail_expectations e"
            " JOIN sync_projection p ON p.owner_id=e.owner_id"
            "  AND p.entity_type=e.entity_type AND p.entity_id=e.entity_id"
            " WHERE e.entity_id=? AND e.entity_type='export_file'",
            (export_id,),
        ).fetchone()
        if row is not None:
            assert int(row["detail_bytes"]) == 0
    fresh = snapshots.create_snapshot(
        db, epoch=epoch, reason="initial"
    )
    completed = snapshots.complete_snapshot(db, snapshot_id=fresh["snapshot_id"])
    assert completed["catch_up_high_water"] >= fresh["high_water"]


@pytest.mark.parametrize("scope", ["diary", "content_only"])
def test_mobile_sync_purge_immediately_clears_cascade_derived_tables(purge_api, scope):
    """R01 回归：经移动同步 diary_purge 清除后，Cascade 派生正文、FTS 与向量表必须同事务清空。"""
    from server.memory.index import CascadeIndexer, OptionalOnnxEmbedder

    _app, client, db = purge_api
    epoch = _metadata(db)["epoch"]
    marker = "MOBILE_SYNC_PURGE_CASCADE_MARKER_5512"
    diary = db.insert_diary("2027-02-15", marker)
    db.create_revision(diary["id"], marker, template_version="freeform/1")
    ctrl = db.insert_diary("2027-02-16", "MOBILE_SYNC_CONTROL_DIARY_8899")
    db.create_revision(ctrl["id"], "MOBILE_SYNC_CONTROL_DIARY_8899", template_version="freeform/1")

    CascadeIndexer.sync_diary_revisions(db)
    emb = OptionalOnnxEmbedder(
        embedder=lambda texts: [[0.6, 0.3, -0.4, 0.2] for _ in texts],
        model_id="mobile-sync-purge-test",
    )
    assert CascadeIndexer.ensure_vectors(db, embedder=emb, unit_kinds=("diary_chunk",)) >= 2
    assert db._conn.execute(
        "SELECT COUNT(*) FROM memory_cascade_units WHERE body_text LIKE ?",
        (f"%{marker}%",),
    ).fetchone()[0] == 1

    op = _purge_op(
        f"op-purge-cascade-{scope}",
        diary_id=diary["id"],
        expected=current_entity_version(db, "diary", diary["id"]),
        scope=scope,
    )
    [applied] = _result(_post(client, epoch, op))
    assert applied["state"] == ("deleted" if scope == "diary" else "applied")
    assert db._conn.execute(
        "SELECT COUNT(*) FROM memory_cascade_units WHERE body_text LIKE ?",
        (f"%{marker}%",),
    ).fetchone()[0] == 0
    assert db._conn.execute(
        "SELECT COUNT(*) FROM memory_cascade_fts WHERE body_tokens LIKE ?",
        (f"%{marker.lower()}%",),
    ).fetchone()[0] == 0
    assert db._conn.execute(
        "SELECT COUNT(*) FROM memory_cascade_vectors WHERE unit_id NOT IN (SELECT unit_id FROM memory_cascade_units)"
    ).fetchone()[0] == 0
    assert db._conn.execute(
        "SELECT COUNT(*) FROM memory_cascade_units WHERE body_text LIKE ?",
        ("%MOBILE_SYNC_CONTROL_DIARY_8899%",),
    ).fetchone()[0] == 1
