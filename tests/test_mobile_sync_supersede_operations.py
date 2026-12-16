"""T15 第 8 批：`item_supersede` 的真实更正、回执与生命周期。

旧 `POST /api/items/{id}/supersede` 与 ops `item_supersede` 共用
`server/dataset_service.py::supersede_item()`；新正式条目仍由
`Database.supersede_item()` 创建，旧行 superseded、新行 approved、lineage
指向旧行。每个用例走真实 `POST /api/mobile-sync/operations`（或真实旧 HTTP），
断言真实 `dataset_items` / `questions_v2` / `answers_v2` / `jobs` /
`review_events` / `memory_index` / `dataset_exports` / `sync_changes` /
`sync_operation_receipts` 与回执同事务。

回执口径：`entity_ref` 指向**新** personal_item，`result_version` 是新条目的
`item_version`（不是旧条目或 outer 版本），`entity_generation=1`，
`committed_seq` 是本事务组真实末 seq，`revision_id`/`run_id`/`client_entity_id`
为 null。旧 ID 只留在旧行与 lineage。

故障用既有触发器与 monkeypatch 落在真实更正副作用之后，用整库逻辑快照证明
回滚。只用临时合成库与合成日记/条目，不启动 writing worker、模型或外部服务。
"""

from __future__ import annotations

import json
import threading

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from server.db import Database
from server.main import create_app
from server.memory.adapter import SQLiteMemoryAdapter, memory_sync_handler
from server.personal import _default_display
from server.plugins.export import module as export_plugin
from server.plugins.mobile_sync import module as mobile_sync_plugin
from server.plugins.review import module as review_plugin
from server.sync import service
from server.sync.journal import current_entity_version
from server.sync.schema import FEATURES
from tests.test_mobile_sync_operations import (
    CONTRACT,
    CONTRACT_VERSION,
    FLUSH_FAILURE_TRIGGER,
    MARKER,
    PASSWORD,
    RECEIPT_FAILURE_TRIGGER,
    REQUEST_VALIDATOR,
    _assert_error,
    _db_image,
    _get,
    _metadata,
    _post,
    _registry,
    _result,
    _schema,
)
from tests.test_mobile_sync_withdrawal_operations import (
    QUOTE,
    RAW,
    _assert_group_last_seq,
    _create_export,
    _seed_diary,
    _sync_memory,
)


@pytest.fixture
def supersede_api(tmp_path, monkeypatch):
    """同步/审核/导出路由：真实 personal 导出，仍不创建 JobWorker 或模型。"""
    monkeypatch.delenv("PENSIEVE_MAINTENANCE", raising=False)
    app = create_app(
        db_path=tmp_path / "supersede-operations.db",
        auth_password=PASSWORD,
        plugins=(mobile_sync_plugin, review_plugin, export_plugin),
    )
    assert not hasattr(app.state, "job_worker")
    try:
        with TestClient(app) as client:
            assert client.post("/api/login", json={"password": PASSWORD}).status_code == 200
            yield app, client, app.state.db
    finally:
        app.state.db.close()


# —— 夹具：真实条目与操作信封 ————————————————————————————


def _seed_item_kind(
    db,
    *,
    item_id: str,
    kind: str,
    payload: dict,
    diary_id: str | None,
    revision_id: str | None,
    memory_eligible: bool = True,
    export_eligible: bool = True,
    owner_id: str = "pensieve",
    status: str = "approved",
    item_version: int = 1,
) -> dict:
    item = {
        "id": item_id,
        "logical_id": f"l-{item_id}",
        "item_version": item_version,
        "owner_id": owner_id,
        "kind": kind,
        "payload": payload,
        "display_text": _default_display(kind, payload),
        "statement_type": "explicit_statement",
        "evidence": [{"quote": QUOTE, "span": [RAW.index(QUOTE), RAW.index(QUOTE) + len(QUOTE)]}],
        "status": status,
        "source": (
            {"diary_id": diary_id, "revision_id": revision_id}
            if diary_id is not None else {}
        ),
        "content_hash": f"h-{item_id}",
        "memory_eligible": memory_eligible,
        "export_eligible": export_eligible,
    }
    db.upsert_dataset_item(item)
    stored = next(i for i in db.list_dataset_items() if i["id"] == item_id)
    assert stored["status"] == status
    return stored


def _supersede_op(
    op_id: str,
    *,
    item_id: str | None,
    expected: int,
    payload: dict,
    display_text: str | None = None,
    reason: str = "合成更正",
    supersedes: int | None = None,
    depends_on: list[str] | None = None,
) -> dict:
    return {
        "op_id": op_id,
        "type": "item_supersede",
        "entity_id": item_id,
        "expected_version": expected,
        "client_entity_id": None,
        "diary_date": None,
        "diary_generation": None,
        "payload": {
            "payload": payload,
            "display_text": display_text,
            "reason": reason,
            "supersedes_item_version": expected if supersedes is None else supersedes,
        },
        "depends_on": list(depends_on or []),
    }


def _assert_supersede_receipt(
    result: dict, *, new_item_id: str, item_version: int,
    committed_seq: int | None = None,
) -> dict:
    _schema("OperationResult", result)
    assert result["state"] == "applied" and result["error"] is None
    receipt = result["receipt"]
    _schema("OperationReceipt", receipt)
    assert receipt["applied"] is True and receipt["deleted"] is False
    assert receipt["entity_ref"] == {
        "entity_type": "personal_item", "entity_id": new_item_id,
    }, "更正回执必须指向新条目，不能混用旧 ID"
    assert receipt["result_version"] == item_version, "必须用新条目的 item_version"
    assert receipt["entity_generation"] == 1
    assert receipt["revision_id"] is None and receipt["run_id"] is None
    assert receipt["client_entity_id"] is None
    if committed_seq is not None:
        assert receipt["committed_seq"] == committed_seq
    return receipt


def _item_row(db, item_id: str) -> dict | None:
    return next((i for i in db.list_dataset_items() if i["id"] == item_id), None)


def _correction_rows(db, new_item_id: str) -> tuple[dict | None, dict | None]:
    question_id = f"correction-{new_item_id}"
    question = db._conn.execute(
        "SELECT * FROM questions_v2 WHERE id=?", (question_id,)
    ).fetchone()
    answer = db._conn.execute(
        "SELECT * FROM answers_v2 WHERE question_id=?", (question_id,)
    ).fetchone()
    return (
        dict(question) if question is not None else None,
        dict(answer) if answer is not None else None,
    )


def _memory_jobs(db, new_item_id: str) -> int:
    return int(db._conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE kind='memory_sync' AND idempotency_key=?",
        (new_item_id,),
    ).fetchone()[0])


def _review_events(db, old_item_id: str) -> int:
    return int(db._conn.execute(
        "SELECT COUNT(*) FROM review_events"
        " WHERE target_type='item' AND target_id=? AND action='superseded'",
        (old_item_id,),
    ).fetchone()[0])


# —— 正向：两种真实 kind 的完整 payload、新旧 lineage 与真实副作用 ——————


@pytest.mark.parametrize(
    "kind,new_payload,display",
    [
        ("fact", {"statement": "我更愿意在午后安静地整理工位"}, "事实 更新后的陈述"),
        ("preference", {"topic": "环境", "preferred": "午后更安静的工作环境"}, None),
    ],
)
def test_supersede_is_a_real_write_with_receipt_lineage_and_side_effects(
    supersede_api, kind, new_payload, display
):
    _app, client, db = supersede_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, f"2026-12-2{0 if kind == 'fact' else 1}")
    old_payload = (
        {"statement": QUOTE} if kind == "fact"
        else {"topic": "环境", "preferred": QUOTE}
    )
    item = _seed_item_kind(
        db, item_id=f"item-s-{kind}", kind=kind, payload=old_payload,
        diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
    )
    adapter = _sync_memory(db, item["id"])
    assert [record.item_id for record in adapter.recall(QUOTE)] == [item["id"]]
    export = _create_export(client)
    events_before = _review_events(db, item["id"])

    op = _supersede_op(
        f"op-s-{kind}", item_id=item["id"], expected=item["item_version"],
        payload=new_payload, display_text=display,
    )
    [applied] = _result(_post(client, epoch, op))

    new_id = db._conn.execute(
        "SELECT id FROM dataset_items WHERE logical_id=? AND item_version=2",
        (item["logical_id"],),
    ).fetchone()["id"]
    receipt = _assert_supersede_receipt(
        applied, new_item_id=new_id, item_version=2,
    )
    _assert_group_last_seq(
        db, entity_type="personal_item", entity_id=new_id,
        committed_seq=receipt["committed_seq"],
    )

    old_after = _item_row(db, item["id"])
    new_after = _item_row(db, new_id)
    assert old_after["status"] == "superseded" and old_after["item_version"] == 1
    assert new_after["status"] == "approved" and new_after["item_version"] == 2
    assert new_after["logical_id"] == item["logical_id"]
    assert new_after["lineage"]["supersedes_id"] == item["id"]
    assert new_after["payload"] == new_payload
    expected_display = display or _default_display(kind, new_payload)
    assert new_after["display_text"] == expected_display

    question, answer = _correction_rows(db, new_id)
    assert question is not None and question["type"] == "correction"
    assert answer is not None
    assert json.loads(answer["raw_response"]) == new_payload
    assert new_after["source"]["answer_id"] == answer["id"]

    assert _memory_jobs(db, new_id) == 1, "新条目必须有真实 memory_sync 任务"
    assert adapter.recall(QUOTE) == [], "旧条目 superseded 后必须退出召回"
    synced = SQLiteMemoryAdapter(db)
    memory_sync_handler(db, synced)({"input_ref": new_id})
    assert [record.item_id for record in synced.recall(new_after["display_text"])] == [new_id]
    assert client.get(export["url"]).status_code == 410, "旧个人导出必须失效"

    assert _review_events(db, item["id"]) == events_before + 1
    event = db._conn.execute(
        "SELECT * FROM review_events WHERE target_type='item' AND target_id=?"
        " AND action='superseded' ORDER BY created_at DESC LIMIT 1",
        (item["id"],),
    ).fetchone()
    assert event["after_ref"] == new_id
    assert _registry(db, "personal_item", new_id)["lifecycle"] == "active"

    # 同键同文重放：逐字段同一回执，不再产生新条目/问答/任务/审核事件。
    [replayed] = _result(_post(client, epoch, op))
    assert replayed == applied
    assert len([i for i in db.list_dataset_items() if i["logical_id"] == item["logical_id"]]) == 2
    assert len(db._conn.execute(
        "SELECT id FROM questions_v2 WHERE id=?", (f"correction-{new_id}",)
    ).fetchall()) == 1
    assert _memory_jobs(db, new_id) == 1
    assert _review_events(db, item["id"]) == events_before + 1


def test_supersede_imported_item_without_local_source_is_not_rejected(supersede_api):
    _app, client, db = supersede_api
    epoch = _metadata(db)["epoch"]
    item = _seed_item_kind(
        db, item_id="item-s-imported", kind="fact",
        payload={"statement": QUOTE}, diary_id=None, revision_id=None,
    )
    assert item["source"] == {}
    op = _supersede_op(
        "op-s-imported", item_id=item["id"], expected=1,
        payload={"statement": "导入条目更正后的陈述"},
    )
    [applied] = _result(_post(client, epoch, op))
    new_id = db._conn.execute(
        "SELECT id FROM dataset_items WHERE logical_id=? AND item_version=2",
        (item["logical_id"],),
    ).fetchone()["id"]
    _assert_supersede_receipt(applied, new_item_id=new_id, item_version=2)
    assert _item_row(db, item["id"])["status"] == "superseded"
    assert _item_row(db, new_id)["status"] == "approved"


# —— 拒绝：业务和日志不落库；拒绝本身持久化 ————————————————


def test_supersede_rejections_are_stable_and_write_no_business_rows(supersede_api):
    _app, client, db = supersede_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2026-12-22")
    item = _seed_item_kind(
        db, item_id="item-s-reject", kind="fact", payload={"statement": QUOTE},
        diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
    )
    before_items = len(db.list_dataset_items())
    before_questions = db._conn.execute("SELECT COUNT(*) FROM questions_v2").fetchone()[0]
    before_jobs = db._conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]

    # 缺目标（无墓碑）→ 稳定拒绝，不编造 entity_deleted 证明。
    missing = _supersede_op(
        "op-s-missing", item_id="item-s-absent", expected=1,
        payload={"statement": "不存在"},
    )
    [result] = _result(_post(client, epoch, missing))
    assert result["state"] == "rejected" and result["receipt"] is None
    assert result["error"]["code"] == "invalid_request"
    assert _get(client, "op-s-missing", epoch).json() == result

    # 0 不能创建目标。
    zero = _supersede_op(
        "op-s-zero", item_id=None, expected=0,
        payload={"statement": "零版本"}, supersedes=1,
    )
    [zero_result] = _result(_post(client, epoch, zero))
    assert zero_result["state"] == "rejected"
    assert zero_result["error"]["code"] == "invalid_request"

    # 信封与 payload 两个版本不等 → version_conflict（不写业务）。
    mismatch = _supersede_op(
        "op-s-mismatch", item_id=item["id"], expected=1,
        payload={"statement": "版本不一致"}, supersedes=2,
    )
    [mismatch_result] = _result(_post(client, epoch, mismatch))
    assert mismatch_result["state"] == "conflict"
    assert mismatch_result["error"]["code"] == "version_conflict"

    # 过期版本 → conflict 并带真实 current_version。
    stale = _supersede_op(
        "op-s-stale", item_id=item["id"], expected=2,
        payload={"statement": "过期"}, supersedes=2,
    )
    [stale_result] = _result(_post(client, epoch, stale))
    assert stale_result["state"] == "conflict"
    assert stale_result["error"]["code"] == "version_conflict"
    assert stale_result["error"]["current_version"] == 1

    # 真实 kind payload 校验：fact 缺 statement / 只给 preference 字段都拒绝。
    for index, bad_payload in enumerate([
        {"topic": "环境", "preferred": "安静"},
        {},
        {"statement": "   "},
    ]):
        bad = _supersede_op(
            f"op-s-bad-payload-{index}", item_id=item["id"], expected=1,
            payload=bad_payload,
        )
        [bad_result] = _result(_post(client, epoch, bad))
        assert bad_result["state"] == "rejected"
        assert bad_result["error"]["code"] == "invalid_request"

    # 归属：真实业务行属于另一 owner 时拒绝。
    other = _seed_item_kind(
        db, item_id="item-s-other-owner", kind="fact",
        payload={"statement": QUOTE}, diary_id=None, revision_id=None,
        owner_id="other-owner",
    )
    owner_op = _supersede_op(
        "op-s-owner", item_id=other["id"], expected=1,
        payload={"statement": "改别人的条目"},
    )
    [owner_result] = _result(_post(client, epoch, owner_op))
    assert owner_result["state"] == "rejected"
    assert owner_result["error"]["code"] == "invalid_request"

    # 已撤回/已取代的目标不可再更正。
    revoked = _seed_item_kind(
        db, item_id="item-s-revoked", kind="fact",
        payload={"statement": QUOTE}, diary_id=None, revision_id=None,
        status="revoked",
    )
    revoked_op = _supersede_op(
        "op-s-revoked", item_id=revoked["id"], expected=1,
        payload={"statement": "撤回后更正"},
    )
    [revoked_result] = _result(_post(client, epoch, revoked_op))
    assert revoked_result["state"] == "rejected"
    assert revoked_result["error"]["code"] == "invalid_request"

    # 实际替换修订且旧证据已不在当前正文，而非仅改来源状态字段。
    db.create_revision(seed["diary"]["id"], "合成替换正文：今天整理书架。", template_version="t")
    [stale_source] = _result(_post(client, epoch, _supersede_op(
        "op-s-source-stale", item_id=item["id"], expected=1,
        payload={"statement": "来源失效更正"},
    )))
    assert stale_source["state"] == "invalidated"
    assert stale_source["error"]["code"] == "source_invalidated"

    assert _item_row(db, item["id"])["status"] == "source_stale"
    assert len(db.list_dataset_items()) == before_items + 2, "只新增了两条拒绝夹具"
    assert db._conn.execute("SELECT COUNT(*) FROM questions_v2").fetchone()[0] == before_questions
    assert db._conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == before_jobs
    assert db._conn.execute(
        "SELECT COUNT(*) FROM dataset_items WHERE id LIKE '%@v%'"
    ).fetchone()[0] == 0, "拒绝不得创建新版本条目"


def test_superseded_target_cannot_be_corrected_again(supersede_api):
    _app, client, db = supersede_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2026-12-23")
    item = _seed_item_kind(
        db, item_id="item-s-again", kind="preference",
        payload={"topic": "环境", "preferred": QUOTE},
        diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
    )
    op = _supersede_op(
        "op-s-first", item_id=item["id"], expected=1,
        payload={"topic": "环境", "preferred": "第一次更正"},
    )
    [first] = _result(_post(client, epoch, op))
    assert first["state"] == "applied"
    new_id = first["receipt"]["entity_ref"]["entity_id"]
    # 旧 ID 已被 superseded，不能再用它创建第二个新条目。
    [again] = _result(_post(client, epoch, _supersede_op(
        "op-s-old-again", item_id=item["id"], expected=1,
        payload={"topic": "环境", "preferred": "再次更正旧条目"},
    )))
    assert again["state"] == "rejected"
    assert again["error"]["code"] == "invalid_request"
    lineage = [i for i in db.list_dataset_items() if i["logical_id"] == item["logical_id"]]
    assert len(lineage) == 2
    assert _item_row(db, new_id)["payload"]["preferred"] == "第一次更正"


def test_rejected_supersede_is_not_upgraded_after_target_purge(supersede_api):
    """原拒绝永久去重：目标后来删除也不升级成 deleted/成功证明。"""
    _app, client, db = supersede_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2026-12-21")
    item = _seed_item_kind(
        db, item_id="item-s-rejected-purge", kind="fact",
        payload={"statement": QUOTE},
        diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
    )
    op = _supersede_op(
        "op-s-rejected-purge", item_id=item["id"], expected=99,
        payload={"statement": "过期拒绝"}, supersedes=99,
    )
    [rejected] = _result(_post(client, epoch, op))
    assert rejected["state"] == "conflict" and rejected["receipt"] is None

    version = current_entity_version(db, "diary", seed["diary"]["id"])
    purged = client.post(f"/api/diaries/{seed['diary']['id']}/purge", json={
        "scope": "all", "confirm": True, "expected_version": version,
    })
    assert purged.status_code == 200, purged.text
    after = _get(client, op["op_id"], epoch).json()
    assert after == rejected, "拒绝不能被目标删除升级"

# —— 生命周期叠加：使用真实新目标，不重新执行 ————————————————


def test_receipt_uses_new_target_for_lifecycle_overlay(supersede_api):
    _app, client, db = supersede_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2026-12-24")
    item = _seed_item_kind(
        db, item_id="item-s-life", kind="fact", payload={"statement": QUOTE},
        diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
    )
    op = _supersede_op(
        "op-s-life", item_id=item["id"], expected=1,
        payload={"statement": "生命周期叠加后的陈述"},
    )
    [applied] = _result(_post(client, epoch, op))
    receipt = applied["receipt"]
    new_id = receipt["entity_ref"]["entity_id"]

    # 1) 新目标被真实撤回：原提交证明仍是 applied（撤回不删除），但不能再次更正。
    db.set_item_status(new_id, "revoked")
    assert _get(client, op["op_id"], epoch).json() == applied
    [revoked_again] = _result(_post(client, epoch, _supersede_op(
        "op-s-life-revoked", item_id=new_id, expected=receipt["result_version"],
        payload={"statement": "撤回的新目标不能再次更正"},
    )))
    assert revoked_again["state"] == "rejected"
    assert revoked_again["error"]["code"] == "invalid_request"

    # 2) 新目标来源真实失效：读时叠加 invalidated，保留原版本/seq，不重执行。
    db.set_item_status(new_id, "approved")
    db.mark_source_stale(diary_id=seed["diary"]["id"])
    overlaid = _get(client, op["op_id"], epoch).json()
    assert overlaid["state"] == "invalidated"
    assert overlaid["error"]["code"] == "source_invalidated"
    assert overlaid["receipt"]["result_version"] == receipt["result_version"]
    assert overlaid["receipt"]["committed_seq"] == receipt["committed_seq"]
    assert overlaid["receipt"]["entity_ref"] == receipt["entity_ref"]
    assert overlaid["receipt"]["deleted"] is False
    [replayed] = _result(_post(client, epoch, op))
    assert replayed == overlaid, "同键重放不重新执行，只叠加当前生命周期"
    assert len([i for i in db.list_dataset_items() if i["logical_id"] == item["logical_id"]]) == 2


def test_receipt_target_deleted_overlay_keeps_original_proof(supersede_api):
    _app, client, db = supersede_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2026-12-25")
    item = _seed_item_kind(
        db, item_id="item-s-purge", kind="preference",
        payload={"topic": "环境", "preferred": QUOTE},
        diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
    )
    op = _supersede_op(
        "op-s-purge", item_id=item["id"], expected=1,
        payload={"topic": "环境", "preferred": "清除前的更正"},
    )
    [applied] = _result(_post(client, epoch, op))
    receipt = applied["receipt"]
    new_id = receipt["entity_ref"]["entity_id"]

    version = current_entity_version(db, "diary", seed["diary"]["id"])
    purged = client.post(f"/api/diaries/{seed['diary']['id']}/purge", json={
        "scope": "all", "confirm": True, "expected_version": version,
    })
    assert purged.status_code == 200, purged.text

    overlaid = _get(client, op["op_id"], epoch).json()
    assert overlaid["state"] == "deleted"
    assert overlaid["error"]["code"] == "entity_deleted"
    assert overlaid["receipt"]["entity_ref"] == receipt["entity_ref"]
    assert overlaid["receipt"]["result_version"] == receipt["result_version"]
    assert overlaid["receipt"]["committed_seq"] == receipt["committed_seq"]
    assert overlaid["receipt"]["deleted"] is True
    assert _item_row(db, new_id) is None, "真实清除必须删掉新目标"


# —— 幂等：重启、同键异文、两连接并发 ————————————————————


def test_same_operation_survives_restart_without_duplicate_writes(tmp_path, monkeypatch):
    monkeypatch.delenv("PENSIEVE_MAINTENANCE", raising=False)
    path = tmp_path / "supersede-restart.db"
    app = create_app(db_path=path, auth_password=PASSWORD,
                     plugins=(mobile_sync_plugin, review_plugin, export_plugin))
    try:
        with TestClient(app) as client:
            assert client.post("/api/login", json={"password": PASSWORD}).status_code == 200
            db = app.state.db
            epoch = _metadata(db)["epoch"]
            seed = _seed_diary(db, "2026-12-26")
            item = _seed_item_kind(
                db, item_id="item-s-restart", kind="fact",
                payload={"statement": QUOTE},
                diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
            )
            op = _supersede_op(
                "op-s-restart", item_id=item["id"], expected=1,
                payload={"statement": "重启后仍幂等"},
            )
            [first] = _result(_post(client, epoch, op))
    finally:
        app.state.db.close()

    app2 = create_app(db_path=path, auth_password=PASSWORD,
                      plugins=(mobile_sync_plugin, review_plugin, export_plugin))
    try:
        with TestClient(app2) as client:
            assert client.post("/api/login", json={"password": PASSWORD}).status_code == 200
            db2 = app2.state.db
            epoch = _metadata(db2)["epoch"]
            [replayed] = _result(_post(client, epoch, op))
            assert replayed == first
            assert len([i for i in db2.list_dataset_items()
                        if i["logical_id"] == item["logical_id"]]) == 2
            assert _memory_jobs(db2, first["receipt"]["entity_ref"]["entity_id"]) == 1
    finally:
        app2.state.db.close()


def test_same_key_different_content_does_not_rewrite_original(supersede_api):
    _app, client, db = supersede_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2026-12-27")
    item = _seed_item_kind(
        db, item_id="item-s-reuse", kind="fact", payload={"statement": QUOTE},
        diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
    )
    op = _supersede_op(
        "op-s-reuse", item_id=item["id"], expected=1,
        payload={"statement": "第一次内容"},
    )
    [first] = _result(_post(client, epoch, op))
    changed = json.loads(json.dumps(op))
    changed["payload"]["payload"] = {"statement": "同一 op 不同内容"}
    [reused] = _result(_post(client, epoch, changed))
    assert reused["state"] == "rejected"
    assert reused["error"]["code"] == "operation_key_reused"
    assert _get(client, op["op_id"], epoch).json() == first
    assert len([i for i in db.list_dataset_items() if i["logical_id"] == item["logical_id"]]) == 2


def test_two_connections_submit_the_same_supersede_only_once(supersede_api):
    _app, client, db = supersede_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2026-12-28")
    item = _seed_item_kind(
        db, item_id="item-s-race", kind="preference",
        payload={"topic": "环境", "preferred": QUOTE},
        diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
    )
    op = _supersede_op(
        "op-s-race", item_id=item["id"], expected=1,
        payload={"topic": "环境", "preferred": "并发更正"},
    )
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
        assert not errors, errors
        assert len(results) == 2
        values = [value["results"][0] for value in results]
        assert values[0] == values[1], "同 op 竞争必须是同一存储回执"
        assert all(value["state"] == "applied" for value in values)
        new_id = values[0]["receipt"]["entity_ref"]["entity_id"]
        lineage = [i for i in db.list_dataset_items() if i["logical_id"] == item["logical_id"]]
        assert len(lineage) == 2, "并发同 op 只能创建一个新条目"
        question, answer = _correction_rows(db, new_id)
        assert question is not None and answer is not None
        assert _memory_jobs(db, new_id) == 1
        assert _review_events(db, item["id"]) == 1
    finally:
        other.close()


# —— 故障：真实更正副作用之后整库回滚，重试后只成功一次 ——————————


@pytest.mark.parametrize("fault", ["domain", "receipt", "flush"])
def test_supersede_failures_roll_back_every_effect(supersede_api, monkeypatch, fault):
    _app, client, db = supersede_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2026-12-29")
    item = _seed_item_kind(
        db, item_id="item-s-fault", kind="preference",
        payload={"topic": "环境", "preferred": QUOTE},
        diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
    )
    adapter = _sync_memory(db, item["id"])
    export = _create_export(client)
    op = _supersede_op(
        "op-s-fault", item_id=item["id"], expected=1,
        payload={"topic": "环境", "preferred": "故障回滚后的更正"},
    )
    before_image = _db_image(db)
    trigger = None

    def explode(*_args, **_kwargs):
        raise RuntimeError(MARKER)

    if fault == "domain":
        # 新条目、更正问答、任务与审核事件都已写入之后的真实领域末尾。
        monkeypatch.setattr("server.dataset_service.log_review", explode)
    elif fault == "receipt":
        trigger = RECEIPT_FAILURE_TRIGGER
        db._conn.execute(trigger)
    else:
        trigger = FLUSH_FAILURE_TRIGGER
        db._conn.execute(trigger)
    try:
        _assert_error(_post(client, epoch, op), 500, "internal_error")
        assert _db_image(db) == before_image, (
            "条目/问答/任务/审核/召回/导出/日志/回执必须整体回滚"
        )
        assert _item_row(db, item["id"])["status"] == "approved"
        assert [record.item_id for record in adapter.recall(QUOTE)] == [item["id"]]
        still = client.get(export["url"])
        assert still.status_code == 200 and still.content == export["content"]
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
    assert recovered["state"] == "applied"
    new_id = recovered["receipt"]["entity_ref"]["entity_id"]
    _assert_supersede_receipt(
        recovered, new_item_id=new_id, item_version=2,
    )
    assert len([i for i in db.list_dataset_items() if i["logical_id"] == item["logical_id"]]) == 2
    assert adapter.recall(QUOTE) == [], "重试成功后旧条目不得再被召回"
    assert client.get(export["url"]).status_code == 410


# —— 公告与旧 HTTP 行为等价 ————————————————————————————


def test_feature_removal_keeps_old_receipt_and_rejects_new_ops(supersede_api, monkeypatch):
    _app, client, db = supersede_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2026-12-30")
    item = _seed_item_kind(
        db, item_id="item-s-feature", kind="fact", payload={"statement": QUOTE},
        diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
    )
    op = _supersede_op(
        "op-s-feature", item_id=item["id"], expected=1,
        payload={"statement": "撤下公告前的更正"},
    )
    [applied] = _result(_post(client, epoch, op))
    assert _get(client, op["op_id"], epoch).json() == applied

    monkeypatch.setattr(
        service, "FEATURES",
        tuple(name for name in FEATURES if name != "item_supersede"),
    )
    [replayed] = _result(_post(client, epoch, op))
    assert replayed == applied, "撤下公告后同一 op 仍可重放"
    new_id = applied["receipt"]["entity_ref"]["entity_id"]
    blocked = _post(client, epoch, _supersede_op(
        "op-s-feature-off", item_id=new_id, expected=2,
        payload={"statement": "撤下公告后的新操作"},
    ))
    _assert_error(blocked, 400, "invalid_request")
    assert db._conn.execute(
        "SELECT 1 FROM sync_operation_receipts WHERE op_id='op-s-feature-off'"
    ).fetchone() is None
    assert _get(client, op["op_id"], epoch).json() == applied


def test_old_http_supersede_keeps_its_status_and_detail_priority(supersede_api):
    _app, client, db = supersede_api
    seed = _seed_diary(db, "2026-12-31")
    item = _seed_item_kind(
        db, item_id="item-s-http", kind="fact", payload={"statement": QUOTE},
        diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
    )
    path = f"/api/items/{item['id']}/supersede"

    missing = client.post("/api/items/item-s-absent/supersede", json={
        "payload": {"statement": "不存在"}, "expected_item_version": 1,
    })
    assert missing.status_code == 404 and missing.json()["detail"] == "条目不存在"

    # 缺版本优先于无效 payload：旧路由先过版本围栏。
    no_version = client.post(path, json={"payload": {}})
    assert no_version.status_code == 400
    assert no_version.json()["detail"]["code"] == "version_required"

    bad_payload = client.post(path, json={
        "payload": {"topic": "环境"}, "expected_item_version": 1,
    })
    assert bad_payload.status_code == 422
    assert "statement" in bad_payload.json()["detail"]

    ok = client.post(path, json={
        "payload": {"statement": "旧 HTTP 更正"},
        "display_text": "旧 HTTP 展示",
        "expected_item_version": 1,
    })
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["ok"] is True and body["old_id"] == item["id"]
    assert body["item_version"] == 2
    assert _item_row(db, item["id"])["status"] == "superseded"
    assert _item_row(db, body["new_id"])["display_text"] == "旧 HTTP 展示"
    assert _item_row(db, body["new_id"])["lineage"]["supersedes_id"] == item["id"]

    stale = client.post(f"/api/items/{body['new_id']}/supersede", json={
        "payload": {"statement": "再次"}, "expected_item_version": 99,
    })
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "version_conflict"

    revoked = _seed_item_kind(
        db, item_id="item-s-http-revoked", kind="fact",
        payload={"statement": QUOTE}, diary_id=None, revision_id=None,
        status="revoked",
    )
    revoked_res = client.post(f"/api/items/{revoked['id']}/supersede", json={
        "payload": {"statement": "撤回后"}, "expected_item_version": 1,
    })
    assert revoked_res.status_code == 409
    assert "不可更正" in revoked_res.json()["detail"]

    other = _seed_item_kind(
        db, item_id="item-s-http-owner", kind="fact",
        payload={"statement": QUOTE}, diary_id=None, revision_id=None,
        owner_id="other-owner",
    )
    owner_res = client.post(f"/api/items/{other['id']}/supersede", json={
        "payload": {"statement": "异 owner"}, "expected_item_version": 1,
    })
    assert owner_res.status_code == 409
    assert "归属" in owner_res.json()["detail"]

    # 导入条目没有 revision_id 时旧路由同样不误拒。
    imported = _seed_item_kind(
        db, item_id="item-s-http-imported", kind="fact",
        payload={"statement": QUOTE}, diary_id=None, revision_id=None,
    )
    imported_res = client.post(f"/api/items/{imported['id']}/supersede", json={
        "payload": {"statement": "导入条目更正"}, "expected_item_version": 1,
    })
    assert imported_res.status_code == 200, imported_res.text


def test_supersede_payload_and_announcement_are_static_contracts():
    schema = CONTRACT["components"]["schemas"]["ItemSupersedePayload"]
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {
        "payload", "display_text", "reason", "supersedes_item_version",
    }
    assert schema["properties"]["payload"] == {"type": "object"}
    validator = Draft202012Validator({
        "$ref": "#/components/schemas/ItemSupersedePayload",
        "components": CONTRACT["components"],
    })
    assert not list(validator.iter_errors({
        "payload": {"topic": "环境", "preferred": "安静"},
        "display_text": None,
        "reason": "更正",
        "supersedes_item_version": 1,
    }))
    assert list(validator.iter_errors({"statement": "旧 planned 的字符串"}))
    assert FEATURES == (
        "save_draft", "capture", "judgment_answer", "judgment_review",
        "question_answer", "candidate_review", "item_supersede", "item_revoke",
        "diary_withdraw", "diary_purge", "dataset_export_create",
    )
    assert len(FEATURES) == len(set(FEATURES)) == 11


@pytest.mark.parametrize("transport", ["ops", "legacy"])
@pytest.mark.parametrize("damage", ["foreign_owner", "mismatched_diary"])
def test_supersede_checks_actual_source_ownership_and_identity(supersede_api, transport, damage):
    _app, client, db = supersede_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2027-02-01")
    source_diary_id = seed["diary"]["id"]
    if damage == "mismatched_diary":
        source_diary_id = _seed_diary(db, "2027-02-02")["diary"]["id"]
    item = _seed_item_kind(
        db, item_id="item-s-root-source", kind="fact", payload={"statement": QUOTE},
        diary_id=source_diary_id, revision_id=seed["revision"]["id"],
    )
    if damage == "foreign_owner":
        with db.transaction():
            db._conn.execute("UPDATE diaries SET owner_id='other' WHERE id=?", (source_diary_id,))
    image = _db_image(db)
    if transport == "legacy":
        response = client.post(f"/api/items/{item['id']}/supersede", json={
            "payload": {"statement": "合成拒绝更正"}, "expected_item_version": 1,
        })
        assert response.status_code == 409, response.text
        assert _db_image(db) == image
    else:
        op = _supersede_op("op-s-root-source", item_id=item["id"], expected=1,
                           payload={"statement": "合成拒绝更正"})
        [result] = _result(_post(client, epoch, op))
        assert result["state"] == "rejected" and result["receipt"] is None
        assert result["error"]["code"] == "invalid_request"
        assert _get(client, op["op_id"], epoch).json() == result
        after = _db_image(db)
        image.pop("sync_operation_receipts"); after.pop("sync_operation_receipts")
        assert after == image


@pytest.mark.parametrize("damage", ["missing", "foreign_owner"])
def test_supersede_receipt_checks_actual_new_target(supersede_api, damage):
    _app, client, db = supersede_api
    epoch = _metadata(db)["epoch"]
    item = _seed_item_kind(db, item_id="item-s-root-target", kind="fact",
                          payload={"statement": QUOTE}, diary_id=None, revision_id=None)
    op = _supersede_op("op-s-root-target", item_id=item["id"], expected=1,
                       payload={"statement": "合成新目标"})
    [applied] = _result(_post(client, epoch, op))
    assert applied["state"] == "applied"
    new_id = applied["receipt"]["entity_ref"]["entity_id"]
    with db.transaction():
        if damage == "missing":
            db._conn.execute("DELETE FROM dataset_items WHERE id=?", (new_id,))
        else:
            db._conn.execute("UPDATE dataset_items SET owner_id='other' WHERE id=?", (new_id,))
    image = _db_image(db)
    _assert_error(_get(client, op["op_id"], epoch), 500, "internal_error")
    _assert_error(_post(client, epoch, op), 500, "internal_error")
    assert _db_image(db) == image


def test_supersede_internal_failure_keeps_same_key_retryable(supersede_api, monkeypatch):
    _app, client, db = supersede_api
    epoch = _metadata(db)["epoch"]
    item = _seed_item_kind(db, item_id="item-s-root-internal", kind="fact",
                          payload={"statement": QUOTE}, diary_id=None, revision_id=None)
    op = _supersede_op("op-s-root-internal", item_id=item["id"], expected=1,
                       payload={"statement": "合成重试更正"})
    original = db.supersede_item
    def missing_result(*args, **kwargs):
        assert original(*args, **kwargs) is not None
        return None
    image = _db_image(db)
    with monkeypatch.context() as fault:
        fault.setattr(db, "supersede_item", missing_result)
        _assert_error(_post(client, epoch, op), 500, "internal_error")
        assert _db_image(db) == image
    [recovered] = _result(_post(client, epoch, op))
    assert recovered["state"] == "applied"
    assert len([row for row in db.list_dataset_items()
                if row["logical_id"] == item["logical_id"]]) == 2


@pytest.mark.parametrize("entry", ["ops", "legacy"])
def test_supersede_preserves_valid_old_evidence_and_version_chain(supersede_api, entry):
    _app, client, db = supersede_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2027-01-07")
    item = _seed_item_kind(
        db, item_id="item-s-preserved", kind="fact", payload={"statement": QUOTE},
        diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
    )
    db.create_revision(seed["diary"]["id"], RAW + "\n合成追加正文。", template_version="t")
    assert not db.source_is_current(seed["revision"]["id"])
    assert db.evidence_is_current(seed["revision"]["id"], item["evidence"])
    previous = item["id"]
    for version in (2, 3):
        payload = {"statement": f"有效证据的第{version}版更正"}
        if entry == "ops":
            op = _supersede_op(
                f"op-s-preserved-{version}", item_id=previous,
                expected=version - 1, payload=payload,
            )
            [result] = _result(_post(client, epoch, op))
            current = result["receipt"]["entity_ref"]["entity_id"]
            _assert_supersede_receipt(result, new_item_id=current, item_version=version)
            assert _get(client, op["op_id"], epoch).json() == result
        else:
            response = client.post(f"/api/items/{previous}/supersede", json={
                "payload": payload, "expected_item_version": version - 1,
            })
            assert response.status_code == 200, response.text
            current = response.json()["new_id"]
            assert response.json()["item_version"] == version
        latest = _item_row(db, current)
        assert latest["lineage"]["supersedes_id"] == previous
        assert latest["logical_id"] == item["logical_id"]
        assert latest["status"] == "approved"
        assert _item_row(db, previous)["status"] == "superseded"
        question, answer = _correction_rows(db, current)
        assert question is not None and json.loads(answer["raw_response"]) == payload
        previous = current
