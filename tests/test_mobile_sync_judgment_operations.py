"""T15 第 3 批：`judgment_answer` / `judgment_review` 的真实写入口、回执与生命周期。

两类操作复用 `server/judgments/review.py` 已存在的 `answer_case` / `review_case`；
这里不复制领域规则，也不手造回执行。每个用例都走真实
`POST /api/mobile-sync/operations`，断言真实 `judgment_answers` /
`judgment_case_versions` / `review_events` / `sync_changes` 与完整回执同事务。

生命周期的（撤回/purge）走真实旧 HTTP 业务入口；故障用已有触发器与
monkeypatch 落在本域真实副作用之后。只用临时合成库与合成案例 fixture，
不启动 writing worker、模型或外部服务。
"""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from server.db import Database
from server.judgments.repository import JudgmentRepository
from server.main import create_app
from server.plugins import judgments_plugin, mobile_sync_plugin, review_plugin
from server.sync import service
from tests.test_mobile_sync_operations import (
    FLUSH_FAILURE_TRIGGER,
    MARKER,
    PASSWORD,
    RECEIPT_FAILURE_TRIGGER,
    _assert_error,
    _db_image,
    _get,
    _metadata,
    _post,
    _registry,
    _result,
    _result_value,
    _schema,
)

ROOT = Path(__file__).resolve().parents[1]
NATIVE_CASE = json.loads(
    (ROOT / "tests/fixtures/judgment/native-choice.json").read_text(encoding="utf-8")
)
SOURCE = json.loads(
    (ROOT / "tests/fixtures/judgment/source.json").read_text(encoding="utf-8")
)


@pytest.fixture
def judgment_api(tmp_path, monkeypatch):
    """只挂同步/审核/判断路由：不创建 JobWorker，也不绑定模型。"""
    monkeypatch.delenv("PENSIEVE_MAINTENANCE", raising=False)
    app = create_app(
        db_path=tmp_path / "judgment-operations.db",
        auth_password=PASSWORD,
        plugins=(mobile_sync_plugin, review_plugin, judgments_plugin),
    )
    assert not hasattr(app.state, "job_worker")
    try:
        with TestClient(app) as client:
            assert client.post("/api/login", json={"password": PASSWORD}).status_code == 200
            yield app, client, app.state.db
    finally:
        app.state.db.close()


def _seed_case(db, *, case_id: str, diary_date: str,
               task: str = "predict_endorsed_action",
               observed_option_id: str = "walk") -> dict:
    """用真实 repository 写入未确认案例（冻结 fixture + 真实修订/片段/run）。"""
    raw = SOURCE["raw_text"]
    diary = db.insert_diary(diary_date, raw)
    revision = db.create_revision(diary["id"], raw, template_version="test")
    repo = JudgmentRepository(db)
    segment = repo.map_segment(
        owner_id="pensieve", revision_id=revision["id"], start=0, end=len(raw)
    )
    run = repo.create_run(
        owner_id="pensieve", revision_id=revision["id"],
        capture_mode="freeform", recipe_version="test/1",
    )
    case = json.loads(json.dumps(NATIVE_CASE))
    case.update(case_id=case_id, case_version=1, owner_id="pensieve", label=None,
                status="needs_review", usage={"assistance": False, "training": False})
    case["question"].update(task=task)
    case["observed_option_id"] = observed_option_id
    for refs in case["field_evidence"].values():
        for ref in refs:
            ref.update(revision_id=revision["id"], segment_id=segment)
    repo.save_case(case, owner_id="pensieve", run_id=run["id"], expected_version=0)
    return {
        "case_id": case_id,
        "diary_id": diary["id"],
        "diary_date": diary_date,
        "question_id": case["question"]["question_id"],
        "question_version": case["question"]["question_version"],
        "options_version": case["question"]["options_version"],
        "option_ids": [option["option_id"] for option in case["options"]],
    }


def _answer_op(op_id, *, case_id, expected, action, question_id="endorsed",
               question_version=1, options_version=1, option_id=None,
               free_text=None, depends_on=None) -> dict:
    return {
        "op_id": op_id,
        "type": "judgment_answer",
        "entity_id": case_id,
        "expected_version": expected,
        "client_entity_id": None,
        "diary_date": None,
        "diary_generation": None,
        "payload": {
            "action": action,
            "question_id": question_id,
            "question_version": question_version,
            "options_version": options_version,
            "option_id": option_id,
            "free_text": free_text,
        },
        "depends_on": list(depends_on or []),
    }


def _review_op(op_id, *, case_id, expected, action="approve",
               assistance=False, training=False) -> dict:
    return {
        "op_id": op_id,
        "type": "judgment_review",
        "entity_id": case_id,
        "expected_version": expected,
        "client_entity_id": None,
        "diary_date": None,
        "diary_generation": None,
        "payload": {
            "action": action,
            "usage": {"assistance": assistance, "training": training},
        },
        "depends_on": [],
    }


def _case_state(db, case_id: str) -> dict:
    """本域全部业务副作用落点的计数（拒绝/故障后必须逐项不变）。"""
    return {
        "answers": db._conn.execute(
            "SELECT COUNT(*) FROM judgment_answers WHERE case_id=?", (case_id,)
        ).fetchone()[0],
        "versions": db._conn.execute(
            "SELECT COUNT(*) FROM judgment_case_versions WHERE case_id=?", (case_id,)
        ).fetchone()[0],
        "events": db._conn.execute(
            "SELECT COUNT(*) FROM review_events WHERE target_type='judgment' AND target_id=?",
            (case_id,),
        ).fetchone()[0],
        "case_changes": db._conn.execute(
            "SELECT COUNT(*) FROM sync_changes"
            " WHERE entity_type='judgment_case' AND entity_id=?",
            (case_id,),
        ).fetchone()[0],
        "answer_changes": db._conn.execute(
            "SELECT COUNT(*) FROM sync_changes c"
            " JOIN judgment_answers a ON a.id=c.entity_id"
            " WHERE c.entity_type='judgment_answer' AND a.case_id=?",
            (case_id,),
        ).fetchone()[0],
        "invalid_exports": db._conn.execute(
            "SELECT COUNT(*) FROM dataset_exports WHERE status='invalidated'"
        ).fetchone()[0],
    }


def _current_case(db, case_id: str) -> dict:
    stored = JudgmentRepository(db).get_case(case_id, owner_id="pensieve")
    assert stored is not None
    return stored["case"]


def _usage(db, case_id: str) -> dict:
    return _current_case(db, case_id)["usage"]


def _assert_case_applied(result: dict, *, case_id: str, version: int) -> dict:
    _schema("OperationResult", result)
    assert result["state"] == "applied" and result["error"] is None
    receipt = result["receipt"]
    _schema("OperationReceipt", receipt)
    assert receipt["applied"] is True and receipt["deleted"] is False
    assert receipt["entity_ref"] == {"entity_type": "judgment_case", "entity_id": case_id}
    assert receipt["result_version"] == version
    assert receipt["entity_generation"] == 1
    assert receipt["client_entity_id"] is None
    assert receipt["revision_id"] is None and receipt["run_id"] is None
    return receipt


def _assert_group_last_seq(db, *, case_id: str, committed_seq: int) -> None:
    """回执 seq 必须是本事务组真实末 seq，且组的声明大小等于实际行数。"""
    last = db._conn.execute(
        "SELECT seq, group_id, group_size FROM sync_changes"
        " WHERE entity_type='judgment_case' AND entity_id=? ORDER BY seq DESC LIMIT 1",
        (case_id,),
    ).fetchone()
    assert last is not None
    assert int(last["seq"]) == int(committed_seq)
    rows = db._conn.execute(
        "SELECT COUNT(*) AS n FROM sync_changes WHERE group_id=?", (last["group_id"],)
    ).fetchone()
    assert int(rows["n"]) == int(last["group_size"])


_ANSWER_ACTIONS = [
    ("select", {"option_id": "walk"}, "needs_review", "walk"),
    ("skip", {}, "deferred", None),
    ("uncertain", {}, "deferred", None),
    ("need_more_information", {}, "deferred", None),
    ("clarify", {"free_text": "那次其实是临时改主意"}, "needs_clarification", None),
]


@pytest.mark.parametrize("action,extra,status,label_option", _ANSWER_ACTIONS)
def test_answer_actions_are_real_writes_with_receipt_and_events(
    judgment_api, action, extra, status, label_option
):
    _app, client, db = judgment_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-answer-1", diary_date="2026-11-10")
    case_id = seed["case_id"]
    op_id = f"op-answer-{action}"
    op = _answer_op(op_id, case_id=case_id, expected=1, action=action, **extra)
    before = _case_state(db, case_id)

    [applied] = _result(_post(client, epoch, op))
    receipt = _assert_case_applied(applied, case_id=case_id, version=2)
    _assert_group_last_seq(db, case_id=case_id, committed_seq=receipt["committed_seq"])

    # 真实回答行：payload 就是该动作的严格领域请求，来源/版本可核。
    rows = db._conn.execute(
        "SELECT * FROM judgment_answers WHERE case_id=?", (case_id,)
    ).fetchall()
    assert len(rows) == 1
    answer_row = rows[0]
    assert answer_row["owner_id"] == "pensieve"
    assert int(answer_row["expected_case_version"]) == 1
    payload = json.loads(answer_row["payload_json"])["answer"]
    assert payload["action"] == action
    assert int(payload["expected_case_version"]) == 1
    assert payload["question_id"] == seed["question_id"]
    if action == "select":
        assert payload["option_id"] == "walk" and "free_text" not in payload
    elif action == "clarify":
        assert payload["free_text"] == extra["free_text"] and "option_id" not in payload
    else:
        # 领域严格 union：非空动作不携带任何选项/自由文本字段。
        assert "option_id" not in payload and "free_text" not in payload

    stored = JudgmentRepository(db).get_case(case_id, owner_id="pensieve")
    case = stored["case"]
    assert stored["source_state"] == "current"
    assert case["case_version"] == 2 and case["status"] == status
    if label_option is None:
        assert case["label"] is None
        assert case["usage"] == {"assistance": False, "training": False}
    else:
        label = case["label"]
        assert label["option_id"] == label_option and label["source"] == "user"
        assert label["answer_id"] == answer_row["id"]
        assert label["label_version"] == 2
        # 标签证据必须回指本次本人回答，而不是模型或客户端字段。
        [evidence] = case["field_evidence"]["label"]
        assert evidence["source_type"] == "answer"
        assert evidence["answer_id"] == answer_row["id"]
        assert evidence["content_hash"] == hashlib.sha256(
            label_option.encode()
        ).hexdigest()

    event = db._conn.execute(
        "SELECT * FROM review_events WHERE target_type='judgment' AND target_id=?"
        " ORDER BY rowid DESC LIMIT 1",
        (case_id,),
    ).fetchone()
    assert event["action"] == action
    assert (event["before_ref"], event["after_ref"]) == ("1", "2")

    after = _case_state(db, case_id)
    assert after["answers"] == before["answers"] + 1
    assert after["versions"] == before["versions"] + 1
    assert after["events"] == before["events"] + 1
    assert after["case_changes"] == before["case_changes"] + 1
    assert after["answer_changes"] == before["answer_changes"] + 1

    # 同 op 同 body 重放与实际 GET 逐字段相同，且不产生任何新写入。
    image = _db_image(db)
    [replayed] = _result(_post(client, epoch, op))
    assert replayed == applied
    assert _get(client, op_id, epoch).json() == applied
    assert _db_image(db) == image


_REVIEW_ACTIONS = [("approve", "approved"), ("reject", "rejected"), ("revoke", "revoked")]


@pytest.mark.parametrize("action,status", _REVIEW_ACTIONS)
def test_review_actions_keep_explicit_usage_and_answer_source(
    judgment_api, action, status
):
    _app, client, db = judgment_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-review-1", diary_date="2026-11-11")
    case_id = seed["case_id"]
    [answered] = _result(_post(client, epoch, _answer_op(
        "op-review-answer", case_id=case_id, expected=1,
        action="select", option_id="walk",
    )))
    _assert_case_applied(answered, case_id=case_id, version=2)

    training = action == "approve"
    op = _review_op(
        f"op-review-{action}", case_id=case_id, expected=2, action=action,
        assistance=training, training=training,
    )
    before = _case_state(db, case_id)
    [applied] = _result(_post(client, epoch, op))
    receipt = _assert_case_applied(applied, case_id=case_id, version=3)
    _assert_group_last_seq(db, case_id=case_id, committed_seq=receipt["committed_seq"])

    case = _current_case(db, case_id)
    assert case["case_version"] == 3 and case["status"] == status
    if action == "approve":
        # 本次显式 usage 原样落库；批准必须有本人标签并确认全部选项。
        assert case["usage"] == {"assistance": True, "training": True}
        assert case["label"] is not None
        assert all(option["confirmed"] for option in case["options"])
        assert case["blocking_reasons"] == []
    else:
        assert case["usage"] == {"assistance": False, "training": False}
        assert case["blocking_reasons"] == ["needs_user_label"]

    event = db._conn.execute(
        "SELECT * FROM review_events WHERE target_type='judgment' AND target_id=?"
        " ORDER BY rowid DESC LIMIT 1",
        (case_id,),
    ).fetchone()
    assert event["action"] == action
    assert (event["before_ref"], event["after_ref"]) == ("2", "3")

    after = _case_state(db, case_id)
    assert after["versions"] == before["versions"] + 1
    assert after["events"] == before["events"] + 1
    assert after["answers"] == before["answers"]

    image = _db_image(db)
    [replayed] = _result(_post(client, epoch, op))
    assert replayed == applied
    assert _get(client, op["op_id"], epoch).json() == applied
    assert _db_image(db) == image


def test_old_approve_replay_after_revoke_cannot_regrant_training(judgment_api):
    _app, client, db = judgment_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-train-1", diary_date="2026-11-12")
    case_id = seed["case_id"]
    [answered] = _result(_post(client, epoch, _answer_op(
        "op-train-answer", case_id=case_id, expected=1,
        action="select", option_id="walk",
    )))
    _assert_case_applied(answered, case_id=case_id, version=2)
    approve = _review_op(
        "op-train-approve", case_id=case_id, expected=2, action="approve",
        assistance=True, training=True,
    )
    [approved] = _result(_post(client, epoch, approve))
    _assert_case_applied(approved, case_id=case_id, version=3)
    assert _usage(db, case_id) == {"assistance": True, "training": True}

    [revoked] = _result(_post(client, epoch, _review_op(
        "op-train-revoke", case_id=case_id, expected=3, action="revoke",
    )))
    _assert_case_applied(revoked, case_id=case_id, version=4)
    assert _usage(db, case_id) == {"assistance": False, "training": False}

    # 旧 approve 的 op 重放只返回原提交证明：不重执行、不恢复 training。
    image = _db_image(db)
    [replayed] = _result(_post(client, epoch, approve))
    assert replayed == approved
    assert _get(client, "op-train-approve", epoch).json() == approved
    assert _db_image(db) == image
    assert _usage(db, case_id) == {"assistance": False, "training": False}
    case = _current_case(db, case_id)
    assert case["case_version"] == 4 and case["status"] == "revoked"
    assert db._conn.execute(
        "SELECT COUNT(*) FROM judgment_case_versions WHERE case_id=?", (case_id,)
    ).fetchone()[0] == 4
    assert db._conn.execute(
        "SELECT COUNT(*) FROM judgment_answers WHERE case_id=?", (case_id,)
    ).fetchone()[0] == 1


def test_same_key_different_body_is_rejected_and_restart_replays(judgment_api):
    _app, client, db = judgment_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-replay-1", diary_date="2026-11-13")
    case_id = seed["case_id"]
    op = _answer_op("op-judgment-replay", case_id=case_id, expected=1,
                    action="select", option_id="walk")
    [applied] = _result(_post(client, epoch, op))

    restarted = Database(db.path)
    try:
        [replayed] = _result_value(service.submit_operation(restarted, body={
            "contract_version": "pensieve-mobile-sync/1", "epoch": epoch,
            "operations": [op],
        }))
        assert replayed == applied
        assert restarted._conn.execute(
            "SELECT COUNT(*) FROM judgment_answers WHERE case_id=?", (case_id,)
        ).fetchone()[0] == 1

        # 同 op 异文：原地拒绝，不覆盖原行、不写第二行、不执行领域。
        reused = _answer_op("op-judgment-replay", case_id=case_id, expected=1,
                            action="skip")
        [rejected] = _result_value(service.submit_operation(restarted, body={
            "contract_version": "pensieve-mobile-sync/1", "epoch": epoch,
            "operations": [reused],
        }))
        _schema("OperationResult", rejected)
        assert rejected["state"] == "rejected" and rejected["receipt"] is None
        assert rejected["error"]["code"] == "operation_key_reused"
        assert restarted._conn.execute(
            "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id='op-judgment-replay'"
        ).fetchone()[0] == 1
        assert restarted._conn.execute(
            "SELECT COUNT(*) FROM judgment_answers WHERE case_id=?", (case_id,)
        ).fetchone()[0] == 1
        # 原回执内容没被改写。
        assert _result(_post(client, epoch, op))[0] == applied
    finally:
        restarted.close()

    # 新 op 用陈旧版本：稳定冲突并给出真实当前 case_version。
    [stale] = _result(_post(client, epoch, _answer_op(
        "op-judgment-stale", case_id=case_id, expected=1, action="skip",
    )))
    assert stale["state"] == "conflict" and stale["receipt"] is None
    assert stale["error"]["code"] == "version_conflict"
    assert stale["error"]["current_version"] == 2
    assert _get(client, "op-judgment-stale", epoch).json() == stale
    assert db._conn.execute(
        "SELECT COUNT(*) FROM judgment_answers WHERE case_id=?", (case_id,)
    ).fetchone()[0] == 1


def test_two_connections_submit_same_judgment_op_only_once(judgment_api):
    _app, client, db = judgment_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-concurrent-1", diary_date="2026-11-14")
    case_id = seed["case_id"]
    op = _answer_op("op-judgment-race", case_id=case_id, expected=1,
                    action="select", option_id="walk")
    body = {"contract_version": "pensieve-mobile-sync/1", "epoch": epoch,
            "operations": [op]}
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
        assert values[0] == values[1], "同 op 竞争必须是同一存储回执"
        assert all(value["state"] == "applied" for value in values)
        assert db._conn.execute(
            "SELECT COUNT(*) FROM judgment_answers WHERE case_id=?", (case_id,)
        ).fetchone()[0] == 1
        assert db._conn.execute(
            "SELECT COUNT(*) FROM judgment_case_versions WHERE case_id=?", (case_id,)
        ).fetchone()[0] == 2
        assert db._conn.execute(
            "SELECT COUNT(*) FROM review_events WHERE target_type='judgment' AND target_id=?",
            (case_id,),
        ).fetchone()[0] == 1
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id='op-judgment-race'"
        ).fetchone()[0] == 1
    finally:
        other.close()


def test_two_connections_different_ops_on_same_case_version_conflict(judgment_api):
    _app, client, db = judgment_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-concurrent-2", diary_date="2026-11-15")
    case_id = seed["case_id"]
    ops = {
        "select": _answer_op("op-judgment-race-select", case_id=case_id,
                             expected=1, action="select", option_id="walk"),
        "skip": _answer_op("op-judgment-race-skip", case_id=case_id,
                           expected=1, action="skip"),
    }
    other = Database(db.path)
    barrier = threading.Barrier(2)
    results: dict[str, dict] = {}
    errors: list[BaseException] = []

    def worker(name, database):
        try:
            barrier.wait(timeout=10)
            results[name] = _result_value(service.submit_operation(database, body={
                "contract_version": "pensieve-mobile-sync/1", "epoch": epoch,
                "operations": [ops[name]],
            }))[0]
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=("select", db)),
               threading.Thread(target=worker, args=("skip", other))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    try:
        assert not errors, errors
        states = {name: value["state"] for name, value in results.items()}
        assert sorted(states.values()) == ["applied", "conflict"], states
        loser = "skip" if states["select"] == "applied" else "select"
        winner = "select" if loser == "skip" else "skip"
        loser_result = results[loser]
        assert loser_result["receipt"] is None
        assert loser_result["error"]["code"] == "version_conflict"
        assert loser_result["error"]["current_version"] == 2
        assert results[winner]["receipt"]["result_version"] == 2
        # 只有一方真正写了业务与回答行。
        assert db._conn.execute(
            "SELECT COUNT(*) FROM judgment_answers WHERE case_id=?", (case_id,)
        ).fetchone()[0] == 1
        assert db._conn.execute(
            "SELECT COUNT(*) FROM judgment_case_versions WHERE case_id=?", (case_id,)
        ).fetchone()[0] == 2
        assert db._conn.execute(
            "SELECT COUNT(*) FROM review_events WHERE target_type='judgment' AND target_id=?",
            (case_id,),
        ).fetchone()[0] == 1
    finally:
        other.close()


def test_missing_or_foreign_owner_case_is_not_disclosed(judgment_api):
    _app, client, db = judgment_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-hidden-1", diary_date="2026-11-16")
    case_id = seed["case_id"]

    [missing] = _result(_post(client, epoch, _answer_op(
        "op-answer-missing", case_id="case-does-not-exist", expected=1,
        action="select", option_id="walk",
    )))
    assert missing["state"] == "conflict" and missing["receipt"] is None
    assert missing["error"]["code"] == "version_conflict"
    assert missing["error"].get("current_version") is None
    assert "case-does-not-exist" not in json.dumps(missing, ensure_ascii=False)
    assert _get(client, "op-answer-missing", epoch).json() == missing

    # 合成隔离探针：单 owner 产品没有把案例写到别的 owner 的真实路径，这里
    # 只把行挂到另一 owner，证明 ops 不会读到不属于当前主体的案例。
    before = _case_state(db, case_id)
    with db.transaction():
        db._conn.execute(
            "UPDATE judgment_case_versions SET owner_id='other' WHERE case_id=?",
            (case_id,),
        )
    [hidden] = _result(_post(client, epoch, _answer_op(
        "op-answer-foreign", case_id=case_id, expected=1,
        action="select", option_id="walk",
    )))
    assert hidden["state"] == "conflict" and hidden["receipt"] is None
    assert hidden["error"]["code"] == "version_conflict"
    assert hidden["error"].get("current_version") is None
    assert _case_state(db, case_id) == before, "异 owner 不得写入任何业务行"
    assert db._conn.execute(
        "SELECT COUNT(*) FROM judgment_case_versions WHERE case_id=? AND owner_id='other'",
        (case_id,),
    ).fetchone()[0] == 1
    assert _get(client, "op-answer-foreign", epoch).json() == hidden


def test_stale_case_question_and_options_versions_are_conflicts(judgment_api):
    _app, client, db = judgment_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-version-1", diary_date="2026-11-17")
    case_id = seed["case_id"]
    [applied] = _result(_post(client, epoch, _answer_op(
        "op-version-first", case_id=case_id, expected=1,
        action="select", option_id="walk",
    )))
    _assert_case_applied(applied, case_id=case_id, version=2)
    before = _case_state(db, case_id)

    stale_ops = {
        # 案例版本陈旧。
        "op-version-case": _answer_op("op-version-case", case_id=case_id,
                                      expected=1, action="skip"),
        # 案例版本当前，但题目版本已不是该案例冻结的版本。
        "op-version-question": _answer_op(
            "op-version-question", case_id=case_id, expected=2,
            action="select", option_id="walk", question_version=99,
        ),
        "op-version-options": _answer_op(
            "op-version-options", case_id=case_id, expected=2,
            action="select", option_id="walk", options_version=99,
        ),
        "op-version-question-id": _answer_op(
            "op-version-question-id", case_id=case_id, expected=2,
            action="select", option_id="walk", question_id="endorsed-other",
        ),
    }
    for op_id, op in stale_ops.items():
        [rejected] = _result(_post(client, epoch, op))
        _schema("OperationResult", rejected)
        assert rejected["state"] == "conflict", (op_id, rejected)
        assert rejected["receipt"] is None
        assert rejected["error"]["code"] == "version_conflict"
        assert rejected["error"]["current_version"] == 2
        assert _case_state(db, case_id) == before, f"{op_id} 拒绝留下了业务效果"
        assert _get(client, op_id, epoch).json() == rejected
    assert _current_case(db, case_id)["case_version"] == 2


@pytest.mark.parametrize("action,option_id,free_text", [
    ("select", None, None),
    ("select", "walk", "多余的自由文本"),
    ("skip", "walk", None),
    ("skip", None, "跳过却给了文本"),
    ("uncertain", "walk", None),
    ("need_more_information", None, "补充信息"),
    ("clarify", None, None),
    ("clarify", "walk", "澄清文本"),
    ("clarify", None, "   "),
])
def test_invalid_answer_action_fields_are_rejected_not_dropped(
    judgment_api, action, option_id, free_text
):
    _app, client, db = judgment_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-action-1", diary_date="2026-11-18")
    case_id = seed["case_id"]
    before = _case_state(db, case_id)
    op_id = f"op-action-{action}-{option_id}-{free_text}".replace(" ", "_")
    op = _answer_op(op_id, case_id=case_id, expected=1, action=action,
                    option_id=option_id, free_text=free_text)
    [rejected] = _result(_post(client, epoch, op))
    _schema("OperationResult", rejected)
    assert rejected["state"] == "rejected" and rejected["receipt"] is None
    assert rejected["error"]["code"] == "invalid_request"
    # 不合法字段不能被静默丢弃后“当作合法动作”提交。
    assert _case_state(db, case_id) == before
    assert _current_case(db, case_id)["case_version"] == 1
    assert _get(client, op_id, epoch).json() == rejected


def test_unknown_option_and_observed_action_mismatch_are_rejected(judgment_api):
    _app, client, db = judgment_api
    epoch = _metadata(db)["epoch"]

    unknown = _seed_case(db, case_id="case-option-1", diary_date="2026-11-19")
    before = _case_state(db, unknown["case_id"])
    [rejected] = _result(_post(client, epoch, _answer_op(
        "op-answer-unknown-option", case_id=unknown["case_id"], expected=1,
        action="select", option_id="option-does-not-exist",
    )))
    assert rejected["state"] == "rejected" and rejected["receipt"] is None
    assert rejected["error"]["code"] == "invalid_request"
    assert _case_state(db, unknown["case_id"]) == before

    # 行为标签必须与独立记录的实际行为一致（原领域校验不可省略）。
    behaviour = _seed_case(
        db, case_id="case-observed-1", diary_date="2026-11-20",
        task="predict_observed_action", observed_option_id="walk",
    )
    before = _case_state(db, behaviour["case_id"])
    [mismatch] = _result(_post(client, epoch, _answer_op(
        "op-answer-observed-mismatch", case_id=behaviour["case_id"], expected=1,
        action="select", option_id="revise",
    )))
    assert mismatch["state"] == "rejected" and mismatch["receipt"] is None
    assert mismatch["error"]["code"] == "invalid_request"
    assert _case_state(db, behaviour["case_id"]) == before
    # 同一案例选实际发生的行为仍然合法（不是把整类作答关掉）。
    [matched] = _result(_post(client, epoch, _answer_op(
        "op-answer-observed-match", case_id=behaviour["case_id"], expected=1,
        action="select", option_id="walk",
    )))
    _assert_case_applied(matched, case_id=behaviour["case_id"], version=2)
    assert _current_case(db, behaviour["case_id"])["label"]["label_mode"] == "reported_behavior"


def test_approve_without_label_is_rejected_and_zero_version_never_creates(
    judgment_api,
):
    _app, client, db = judgment_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-label-1", diary_date="2026-11-21")
    case_id = seed["case_id"]
    before = _case_state(db, case_id)
    [unlabelled] = _result(_post(client, epoch, _review_op(
        "op-review-unlabelled", case_id=case_id, expected=1, action="approve",
        training=True,
    )))
    assert unlabelled["state"] == "rejected" and unlabelled["receipt"] is None
    assert unlabelled["error"]["code"] == "invalid_request"
    assert _case_state(db, case_id) == before
    assert _usage(db, case_id) == {"assistance": False, "training": False}

    # expected_version=0 不能创建判断案例：拒绝且不写业务/案例/回执成功证明。
    zero = _answer_op("op-answer-zero", case_id=None, expected=0,
                      action="select", option_id="walk")
    [no_create] = _result(_post(client, epoch, zero))
    assert no_create["state"] == "rejected" and no_create["receipt"] is None
    assert no_create["error"]["code"] == "invalid_request"
    assert _case_state(db, case_id) == before
    assert db._conn.execute(
        "SELECT COUNT(*) FROM judgment_case_versions"
    ).fetchone()[0] == 1
    zero_review = _review_op("op-review-zero", case_id=None, expected=0)
    [no_review] = _result(_post(client, epoch, zero_review))
    assert no_review["state"] == "rejected" and no_review["receipt"] is None
    assert no_review["error"]["code"] == "invalid_request"
    assert _case_state(db, case_id) == before


def test_withdraw_invalidates_receipts_and_blocks_new_judgment_ops(judgment_api):
    _app, client, db = judgment_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-withdraw-1", diary_date="2026-11-22")
    case_id, diary_id = seed["case_id"], seed["diary_id"]
    answer_op = _answer_op("op-withdraw-answer", case_id=case_id, expected=1,
                           action="select", option_id="walk")
    [answered] = _result(_post(client, epoch, answer_op))
    review_op = _review_op("op-withdraw-approve", case_id=case_id, expected=2,
                           action="approve", training=True)
    [approved] = _result(_post(client, epoch, review_op))
    assert _usage(db, case_id) == {"assistance": False, "training": True}

    response = client.post(f"/api/diaries/{diary_id}/withdraw", json={
        "reason": "合成撤回", "expected_version": _registry(db, "diary", diary_id)["entity_version"],
    })
    assert response.status_code == 200, response.text
    assert JudgmentRepository(db).get_case(case_id, owner_id="pensieve")["source_state"] == "stale"

    # 已提交 op：保留原提交证明 + 当前失效状态，POST 重放与 GET 一致。
    for op, applied in ((answer_op, answered), (review_op, approved)):
        status = _get(client, op["op_id"], epoch).json()
        _schema("OperationStatusResponse", status)
        assert status["state"] == "invalidated"
        assert status["error"]["code"] == "source_invalidated"
        assert status["receipt"]["applied"] is True
        assert status["receipt"]["result_version"] == applied["receipt"]["result_version"]
        assert status["receipt"]["committed_seq"] == applied["receipt"]["committed_seq"]
        assert status["receipt"]["request_hash"] == applied["receipt"]["request_hash"]
        assert _result(_post(client, epoch, op))[0] == status

    # 新 op 仍按来源事实拒绝，不写业务、不复活旧标签/授权。
    before = _case_state(db, case_id)
    [blocked] = _result(_post(client, epoch, _answer_op(
        "op-after-withdraw", case_id=case_id, expected=3,
        action="select", option_id="walk",
    )))
    assert blocked["state"] == "invalidated" and blocked["receipt"] is None
    assert blocked["error"]["code"] == "source_invalidated"
    assert _case_state(db, case_id) == before
    assert _get(client, "op-after-withdraw", epoch).json() == blocked
    assert _usage(db, case_id) == {"assistance": False, "training": True}
    assert _current_case(db, case_id)["status"] == "approved", "撤回不得改写历史业务状态"


@pytest.mark.parametrize("scope", ["all", "content_only"])
def test_purge_keeps_bodyless_judgment_proof_and_blocks_new_ops(judgment_api, scope):
    _app, client, db = judgment_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-purge-1", diary_date="2026-11-23")
    case_id, diary_id = seed["case_id"], seed["diary_id"]
    answer_op = _answer_op("op-purge-answer", case_id=case_id, expected=1,
                           action="select", option_id="walk")
    [answered] = _result(_post(client, epoch, answer_op))
    _assert_case_applied(answered, case_id=case_id, version=2)

    response = client.post(f"/api/diaries/{diary_id}/purge", json={
        "scope": scope, "confirm": True,
        "expected_version": _registry(db, "diary", diary_id)["entity_version"],
    })
    assert response.status_code == 200, response.text
    assert db._conn.execute(
        "SELECT COUNT(*) FROM judgment_case_versions WHERE case_id=?", (case_id,)
    ).fetchone()[0] == 0, "purge 后案例正文行必须清除"

    status = _get(client, "op-purge-answer", epoch).json()
    _schema("OperationStatusResponse", status)
    assert status["state"] == "deleted"
    assert status["error"]["code"] == "entity_deleted"
    receipt = status["receipt"]
    assert receipt is not None
    _schema("OperationReceipt", receipt)
    assert receipt["applied"] is True and receipt["deleted"] is True
    assert receipt["result_version"] == answered["receipt"]["result_version"]
    assert receipt["committed_seq"] == answered["receipt"]["committed_seq"]
    assert receipt["request_hash"] == answered["receipt"]["request_hash"]
    assert receipt["revision_id"] is None and receipt["run_id"] is None
    assert receipt["entity_ref"] == {"entity_type": "judgment_case", "entity_id": case_id}
    # 同 op POST 重放返回存储证明，不重新执行。
    assert _result(_post(client, epoch, answer_op))[0] == status

    # 对已清除目标的新 op：墓碑证明，无正文、无业务写入。
    before = _case_state(db, case_id)
    [blocked] = _result(_post(client, epoch, _answer_op(
        "op-after-purge", case_id=case_id, expected=2,
        action="select", option_id="walk",
    )))
    assert blocked["state"] == "deleted" and blocked["receipt"] is None
    assert blocked["error"]["code"] == "entity_deleted"
    assert _case_state(db, case_id) == before
    assert _get(client, "op-after-purge", epoch).json() == blocked
    assert db._conn.execute(
        "SELECT COUNT(*) FROM judgment_answers WHERE case_id=?", (case_id,)
    ).fetchone()[0] == 0


@pytest.mark.parametrize("fault", ["case_append", "ops_receipt", "flush"])
def test_judgment_failures_roll_back_every_effect(judgment_api, monkeypatch, fault):
    _app, client, db = judgment_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-fault-1", diary_date="2026-11-24")
    case_id = seed["case_id"]
    op = _answer_op(f"op-fault-{fault}", case_id=case_id, expected=1,
                    action="select", option_id="walk")
    before = _case_state(db, case_id)
    image = _db_image(db)
    trigger = None

    def explode(*_args, **_kwargs):
        raise RuntimeError(MARKER)

    if fault == "case_append":
        # 回答行已写入之后、案例新版本/事件/导出失效之前失败。
        monkeypatch.setattr("server.judgments.review.append", explode)
    elif fault == "ops_receipt":
        trigger = RECEIPT_FAILURE_TRIGGER
        db._conn.execute(trigger)
    else:
        trigger = FLUSH_FAILURE_TRIGGER
        db._conn.execute(trigger)
    try:
        response = _post(client, epoch, op)
        _assert_error(response, 500, "internal_error")
        assert _case_state(db, case_id) == before, "回答/案例版本/事件/日志必须整体回滚"
        assert _db_image(db) == image
        assert db._conn.execute(
            "SELECT 1 FROM sync_operation_receipts WHERE op_id=?", (op["op_id"],)
        ).fetchone() is None
    finally:
        if fault == "case_append":
            monkeypatch.undo()
        elif trigger == RECEIPT_FAILURE_TRIGGER:
            db._conn.execute("DROP TRIGGER probe_op_receipt_failure")
            db._commit()
        elif trigger == FLUSH_FAILURE_TRIGGER:
            db._conn.execute("DROP TRIGGER probe_op_flush_failure")
            db._commit()

    # 故障撤销后同一 op 正常提交，证明回滚没有留下半套状态。
    [recovered] = _result(_post(client, epoch, op))
    _assert_case_applied(recovered, case_id=case_id, version=2)
    after = _case_state(db, case_id)
    assert after["answers"] == before["answers"] + 1
    assert after["versions"] == before["versions"] + 1
    assert after["events"] == before["events"] + 1


def test_old_http_answer_and_review_share_the_same_domain_write(judgment_api):
    _app, client, db = judgment_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-legacy-1", diary_date="2026-11-25")
    case_id = seed["case_id"]

    legacy = client.post(f"/api/judgment-cases/{case_id}/answers", json={"answer": {
        "expected_case_version": 1,
        "question_id": seed["question_id"],
        "question_version": 1,
        "options_version": 1,
        "action": "select",
        "option_id": "walk",
    }})
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["case_version"] == 2
    assert db._conn.execute(
        "SELECT COUNT(*) FROM judgment_answers WHERE case_id=?", (case_id,)
    ).fetchone()[0] == 1

    # 旧路由与 ops 共用同一领域函数/同一张表：ops 用同一版本必须冲突。
    [conflict] = _result(_post(client, epoch, _answer_op(
        "op-after-legacy-answer", case_id=case_id, expected=1,
        action="select", option_id="walk",
    )))
    assert conflict["state"] == "conflict"
    assert conflict["error"]["current_version"] == 2
    assert db._conn.execute(
        "SELECT COUNT(*) FROM judgment_answers WHERE case_id=?", (case_id,)
    ).fetchone()[0] == 1

    reviewed = client.post(f"/api/judgment-cases/{case_id}/review", json={
        "expected_version": 2, "action": "approve",
        "usage": {"assistance": False, "training": True},
    })
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["case_version"] == 3
    assert reviewed.json()["status"] == "approved"
    assert _usage(db, case_id) == {"assistance": False, "training": True}
    # 旧路由的审核没有 ops 回执，不能冒充已提交 op。
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_operation_receipts"
    ).fetchone()[0] == 1


@pytest.mark.parametrize("operation", ["answer", "review"])
@pytest.mark.parametrize("fault", ["receipt", "flush"])
def test_real_export_invalidation_rolls_back_and_replay_cannot_restore_access(
    judgment_api, operation, fault
):
    _app, client, db = judgment_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-export-atomic", diary_date="2026-11-26")
    case_id = seed["case_id"]
    [answered] = _result(_post(client, epoch, _answer_op(
        "op-export-answer", case_id=case_id, expected=1,
        action="select", option_id="walk",
    )))
    _assert_case_applied(answered, case_id=case_id, version=2)
    approve = _review_op("op-export-approve", case_id=case_id, expected=2,
                         training=True)
    [approved] = _result(_post(client, epoch, approve))
    _assert_case_applied(approved, case_id=case_id, version=3)
    preview = client.post("/api/dataset-exports/preview", json={
        "filters": {"case_ids": [case_id], "task": None},
        "target_format": "agentjev", "partition_protocol": "judgment-groups/1",
    })
    assert preview.status_code == 200, preview.text
    assert not preview.json()["exclusions"]
    exported = client.post("/api/dataset-exports", json={
        "membership_hash": preview.json()["membership_hash"],
        "expected_eligibility_version": 1,
    })
    assert exported.status_code == 200, exported.text
    export_id, url = exported.json()["export_id"], exported.json()["manifest_ref"]
    original = client.get(url)
    assert original.status_code == 200 and original.content.startswith(b"PK")
    before = _db_image(db)
    op = (_answer_op("op-export-mutation", case_id=case_id, expected=3,
                     action="skip") if operation == "answer" else
          _review_op("op-export-mutation", case_id=case_id, expected=3,
                     action="revoke"))
    trigger, name = ((RECEIPT_FAILURE_TRIGGER, "probe_op_receipt_failure")
                     if fault == "receipt" else
                     (FLUSH_FAILURE_TRIGGER, "probe_op_flush_failure"))
    db._conn.execute(trigger)
    try:
        _assert_error(_post(client, epoch, op), 500, "internal_error")
        assert _db_image(db) == before, "已发布导出、日志和回执必须一起回滚"
        restored = client.get(url)
        assert restored.status_code == 200 and restored.content == original.content
    finally:
        db._conn.execute(f"DROP TRIGGER {name}")
        db._commit()
    [applied] = _result(_post(client, epoch, op))
    receipt = _assert_case_applied(applied, case_id=case_id, version=4)
    _assert_group_last_seq(db, case_id=case_id, committed_seq=receipt["committed_seq"])
    export = db._conn.execute("SELECT * FROM dataset_exports WHERE id=?", (export_id,)).fetchone()
    assert export["status"] == "invalidated" and export["files_json"] is None
    assert _registry(db, "export_file", export_id)["lifecycle"] == "invalidated"
    group = db._conn.execute("SELECT group_id FROM sync_changes WHERE seq=?",
                             (receipt["committed_seq"],)).fetchone()[0]
    assert db._conn.execute(
        "SELECT 1 FROM sync_changes WHERE group_id=? AND entity_type='export_file'"
        " AND entity_id=? AND lifecycle='invalidated'", (group, export_id),
    ).fetchone() is not None
    assert client.get(url).status_code == 409
    image = _db_image(db)
    assert _result(_post(client, epoch, approve)) == [approved]
    assert _get(client, approve["op_id"], epoch).json() == approved
    assert _db_image(db) == image
    assert _usage(db, case_id) == {"assistance": False, "training": False}
    assert client.get(url).status_code == 409


def test_judgment_receipts_follow_real_source_replacement(judgment_api):
    _app, client, db = judgment_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-replaced", diary_date="2026-11-27")
    case_id = seed["case_id"]
    answer = _answer_op("op-replaced-answer", case_id=case_id, expected=1,
                        action="select", option_id="walk")
    [answered] = _result(_post(client, epoch, answer))
    approve = _review_op("op-replaced-approve", case_id=case_id, expected=2,
                         training=True)
    [approved] = _result(_post(client, epoch, approve))
    db.create_revision(seed["diary_id"], SOURCE["raw_text"] + "\n补充记录。",
                       template_version="test")
    assert _get(client, approve["op_id"], epoch).json() == approved
    db.create_revision(seed["diary_id"], "这一天没有做选择。", template_version="test")
    image = _db_image(db)
    for op, original in ((answer, answered), (approve, approved)):
        result = _get(client, op["op_id"], epoch).json()
        assert result["state"] == "invalidated"
        assert result["error"]["code"] == "source_invalidated"
        assert result["receipt"]["committed_seq"] == original["receipt"]["committed_seq"]
        assert _result(_post(client, epoch, op)) == [result]
    assert _db_image(db) == image
    [blocked] = _result(_post(client, epoch, _review_op(
        "op-replaced-new-approve", case_id=case_id, expected=3, training=True,
    )))
    assert blocked["state"] == "invalidated" and blocked["receipt"] is None
    assert _current_case(db, case_id)["case_version"] == 3


def test_approval_rejects_foreign_answer_proof(judgment_api):
    _app, client, db = judgment_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-proof", diary_date="2026-11-28")
    case_id = seed["case_id"]
    _result(_post(client, epoch, _answer_op(
        "op-proof-answer", case_id=case_id, expected=1,
        action="select", option_id="walk",
    )))
    # 只损坏合成库的标签来源，检查 ops 仍执行共享领域的归属校验。
    with db.transaction():
        db._conn.execute("UPDATE judgment_answers SET owner_id='other' WHERE case_id=?",
                         (case_id,))
    before = _case_state(db, case_id)
    [rejected] = _result(_post(client, epoch, _review_op(
        "op-proof-approve", case_id=case_id, expected=2, training=True,
    )))
    assert rejected["state"] == "rejected" and rejected["receipt"] is None
    assert rejected["error"]["code"] == "invalid_request"
    assert _case_state(db, case_id) == before
    assert _usage(db, case_id) == {"assistance": False, "training": False}
