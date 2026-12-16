"""T15 第 4 批：`question_answer` 的真实写入口、回执与生命周期。

三类动作（answer/skip/dismiss）复用 `server/dataset_service.py` 的唯一真实领域
函数 `answer_question()`；旧 `POST /api/questions/{id}/answers` 与
`POST /api/questions/{id}/skip` 也调用它。这里不复制领域规则、不手造回执：
每个用例走真实 `POST /api/mobile-sync/operations`，断言真实 `answers_v2` /
`questions_v2` / `candidates` / `dataset_items` / `review_events` /
`sync_changes` 与完整回执同事务。

生命周期（撤回/purge）走真实旧 HTTP 业务入口；故障用已有触发器与 monkeypatch
落在本域真实副作用之后。只用临时合成库与合成日记，不启动 writing worker、
模型或外部服务。
"""

from __future__ import annotations

import json
import threading

import pytest
from fastapi.testclient import TestClient

from server.dataset_service import answer_question as answer_question_domain
from server.db import Database
from server.main import create_app
from server.plugins.export import module as export_plugin
from server.plugins.mobile_sync import module as mobile_sync_plugin
from server.plugins.review import module as review_plugin
from server.sync import service
from server.sync.journal import current_entity_version, dataset_eligibility_version
from tests.test_mobile_sync_operations import (
    FLUSH_FAILURE_TRIGGER,
    MARKER,
    PASSWORD,
    REQUEST_VALIDATOR,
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
    status_api,
)

CONTRACT_VERSION = "pensieve-mobile-sync/1"
RAW = "我平时喜欢安静的工作环境，今天也按这个偏好安排了工位。"
QUOTE = "安静"


def _op(
    op_id: str,
    *,
    question_id: str | None,
    expected: int,
    action: str = "answer",
    raw_response: str | None = "全部准确",
    question_version: int = 1,
) -> dict:
    return {
        "op_id": op_id,
        "type": "question_answer",
        "entity_id": question_id,
        "expected_version": expected,
        "client_entity_id": None,
        "diary_date": None,
        "diary_generation": None,
        "payload": {
            "action": action,
            "raw_response": raw_response,
            "question_version": question_version,
        },
        "depends_on": [],
    }


def _seed_question(
    client,
    db,
    *,
    candidate_id: str,
    diary_date: str,
    kind: str = "fact",
    payload: dict | None = None,
    statement_type: str = "explicit_statement",
) -> dict:
    """真实 repository 写入日记/修订/候选，再走真实 `/api/questions/generate`。"""
    diary = db.insert_diary(diary_date, RAW)
    revision = db.create_revision(diary["id"], RAW, template_version="t")
    start = RAW.index(QUOTE)
    db.insert_candidates(revision["id"], [{
        "id": candidate_id,
        "kind": kind,
        "statement_type": statement_type,
        "payload": payload or {"statement": "喜欢安静"},
        "evidence": [{"quote": QUOTE, "span": [start, start + len(QUOTE)]}],
        "review_status": "proposed",
    }])
    response = client.post("/api/questions/generate")
    assert response.status_code == 200, response.text
    question = next(
        q for q in db.list_questions(status=None)
        if candidate_id in (q["candidate_refs"] or [])
    )
    return {"diary": diary, "revision": revision, "question": question}


def _plain_question(db, *, question_id: str, options: list[str] | None = None) -> dict:
    """无候选引用的合成题目：真实 `insert_question` 写入并登记同步版本。"""
    db.insert_question({
        "id": question_id,
        "type": "missing_info",
        "prompt": "有什么需要补充的吗？",
        "candidate_refs": "[]",
        "source_refs": "[]",
        "options": options or [],
        "status": "open",
    })
    return next(q for q in db.list_questions(status=None) if q["id"] == question_id)


def _answers(db, question_id: str) -> list[dict]:
    return [
        dict(row) for row in db._conn.execute(
            "SELECT * FROM answers_v2 WHERE question_id=? ORDER BY answer_version",
            (question_id,),
        ).fetchall()
    ]


def _business_state(db, question_id: str, candidate_id: str | None = None) -> dict:
    """本域全部业务副作用落点（拒绝/故障后必须逐项不变）。"""
    return {
        "answers": len(_answers(db, question_id)),
        "question_status": db.get_question(question_id)["status"]
        if db.get_question(question_id) else None,
        "question_changes": db._conn.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE entity_type='question' AND entity_id=?",
            (question_id,),
        ).fetchone()[0],
        "candidate_status": (
            db._conn.execute(
                "SELECT status FROM candidates WHERE id=?", (candidate_id,)
            ).fetchone()["status"]
            if candidate_id else None
        ),
        "items": db._conn.execute("SELECT COUNT(*) FROM dataset_items").fetchone()[0],
        "events": db._conn.execute("SELECT COUNT(*) FROM review_events").fetchone()[0],
        "eligibility": dataset_eligibility_version(db),
    }


def _assert_group_last_seq(db, *, question_id: str, committed_seq: int) -> None:
    """回执 seq 必须是本事务组真实末 seq，且声明组大小等于实际行数。"""
    sample = db._conn.execute(
        "SELECT group_id FROM sync_changes WHERE entity_type='question' AND entity_id=?"
        " ORDER BY seq DESC LIMIT 1",
        (question_id,),
    ).fetchone()
    assert sample is not None
    group = sample["group_id"]
    last = db._conn.execute(
        "SELECT MAX(seq) AS seq, MIN(group_size) AS size, COUNT(*) AS rows"
        " FROM sync_changes WHERE group_id=?",
        (group,),
    ).fetchone()
    assert int(last["seq"]) == int(committed_seq)
    assert int(last["rows"]) == int(last["size"])


def _assert_applied(result: dict, *, question_id: str, version: int,
                    applied: bool = True) -> dict:
    _schema("OperationResult", result)
    assert result["state"] == "applied" and result["error"] is None
    receipt = result["receipt"]
    _schema("OperationReceipt", receipt)
    assert receipt["applied"] is applied and receipt["deleted"] is False
    assert receipt["entity_ref"] == {"entity_type": "question", "entity_id": question_id}
    assert receipt["result_version"] == version
    assert receipt["entity_generation"] == 1
    assert receipt["client_entity_id"] is None
    assert receipt["revision_id"] is None and receipt["run_id"] is None
    return receipt


def test_answer_is_a_real_write_with_receipt_events_and_group_seq(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_question(client, db, candidate_id="cand-q-answer", diary_date="2026-11-01")
    question = seed["question"]
    question_id = question["id"]
    before = _business_state(db, question_id, "cand-q-answer")
    op = _op(
        "op-q-answer", question_id=question_id,
        expected=question["entity_version"], raw_response="全部准确",
        question_version=question["question_version"],
    )

    [applied] = _result(_post(client, epoch, op))
    version = current_entity_version(db, "question", question_id)
    receipt = _assert_applied(applied, question_id=question_id, version=version)
    assert version > question["entity_version"], "作答必须推进题目同步版本"
    _assert_group_last_seq(db, question_id=question_id, committed_seq=receipt["committed_seq"])

    # 真实答案行、候选确认、个人条目、审核事件与题目状态。
    answers = _answers(db, question_id)
    assert len(answers) == 1 and answers[0]["raw_response"] == "全部准确"
    assert db._conn.execute(
        "SELECT status FROM candidates WHERE id='cand-q-answer'"
    ).fetchone()["status"] == "approved"
    items = db.list_dataset_items()
    assert [item["status"] for item in items] == ["approved"]
    assert items[0]["source"]["answer_id"] == answers[0]["id"]
    assert db._conn.execute(
        "SELECT COUNT(*) FROM review_events WHERE target_type='candidate'"
        " AND target_id='cand-q-answer' AND action='approved'"
        " AND after_ref=?", (answers[0]["id"],),
    ).fetchone()[0] == 1
    assert dataset_eligibility_version(db) > before["eligibility"], "确认条目必须改变导出资格版本"

    # 同 op 重放与 GET 逐字段一致，且不重复写入。
    assert _get(client, "op-q-answer", epoch).json() == applied
    assert _result(_post(client, epoch, op))[0] == applied
    assert len(_answers(db, question_id)) == 1
    assert db._conn.execute("SELECT COUNT(*) FROM dataset_items").fetchone()[0] == 1


def test_same_key_replay_restart_and_different_body(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_question(client, db, candidate_id="cand-q-replay", diary_date="2026-11-04")
    question = seed["question"]
    op = _op(
        "op-q-replay", question_id=question["id"], expected=question["entity_version"],
        raw_response="全部准确", question_version=question["question_version"],
    )
    [applied] = _result(_post(client, epoch, op))

    restarted = Database(db.path)
    try:
        [replayed] = _result_value(service.submit_operation(restarted, body={
            "contract_version": CONTRACT_VERSION, "epoch": epoch, "operations": [op],
        }))
        assert replayed == applied
        assert len(_answers(db, question["id"])) == 1

        # 同 op 异文：原地拒绝，不覆盖原行、不写第二行、不执行领域。
        reused = _op(
            "op-q-replay", question_id=question["id"], expected=question["entity_version"],
            action="skip", raw_response=None, question_version=question["question_version"],
        )
        [rejected] = _result_value(service.submit_operation(restarted, body={
            "contract_version": CONTRACT_VERSION, "epoch": epoch, "operations": [reused],
        }))
        _schema("OperationResult", rejected)
        assert rejected["state"] == "rejected" and rejected["receipt"] is None
        assert rejected["error"]["code"] == "operation_key_reused"
        assert restarted._conn.execute(
            "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id='op-q-replay'"
        ).fetchone()[0] == 1
        assert len(_answers(db, question["id"])) == 1
        assert _result(_post(client, epoch, op))[0] == applied
    finally:
        restarted.close()


def test_two_connections_submit_same_question_op_only_once(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    question = _plain_question(db, question_id="q-2026-11-05-free")
    op = _op(
        "op-q-race", question_id=question["id"], expected=question["entity_version"],
        raw_response="记录已确认", question_version=question["question_version"],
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
        values = [_result_value(value)[0] for value in results]
        assert values[0] == values[1], "同 op 竞争必须是同一存储回执"
        assert all(value["state"] == "applied" for value in values)
        assert len(_answers(db, question["id"])) == 1
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id='op-q-race'"
        ).fetchone()[0] == 1
    finally:
        other.close()


def test_two_connections_different_ops_on_same_version_conflict(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    question = _plain_question(db, question_id="q-2026-11-06-free")
    ops = {
        "answer": _op(
            "op-q-race-answer", question_id=question["id"],
            expected=question["entity_version"], raw_response="第一条",
            question_version=question["question_version"],
        ),
        "skip": _op(
            "op-q-race-skip", question_id=question["id"],
            expected=question["entity_version"], action="skip", raw_response=None,
            question_version=question["question_version"],
        ),
    }
    other = Database(db.path)
    barrier = threading.Barrier(2)
    results: dict[str, dict] = {}
    errors: list[BaseException] = []

    def worker(name, database):
        try:
            barrier.wait(timeout=10)
            results[name] = _result_value(service.submit_operation(database, body={
                "contract_version": CONTRACT_VERSION, "epoch": epoch,
                "operations": [ops[name]],
            }))[0]
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=("answer", db)),
        threading.Thread(target=worker, args=("skip", other)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    try:
        assert not errors, errors
        states = {name: value["state"] for name, value in results.items()}
        assert sorted(states.values()) == ["applied", "conflict"], states
        loser = "skip" if states["answer"] == "applied" else "answer"
        winner = "answer" if loser == "skip" else "skip"
        assert results[loser]["receipt"] is None
        assert results[loser]["error"]["code"] == "version_conflict"
        assert results[loser]["error"]["current_version"] == question["entity_version"] + 1
        version = current_entity_version(db, "question", question["id"])
        _assert_applied(results[winner], question_id=question["id"], version=version)
        assert version == question["entity_version"] + 1, "只有一方真正写题目状态"
        assert len(_answers(db, question["id"])) == (1 if winner == "answer" else 0)
    finally:
        other.close()


def test_missing_target_zero_version_and_question_version_are_stable(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    question = _plain_question(db, question_id="q-2026-11-07-free")
    before = _business_state(db, question["id"])

    # 不存在且无墓碑：稳定拒绝，不泄漏、不写业务。
    [missing] = _result(_post(client, epoch, _op(
        "op-q-missing", question_id="q-does-not-exist", expected=1,
        raw_response="随便", question_version=1,
    )))
    assert missing["state"] == "rejected" and missing["receipt"] is None
    assert missing["error"]["code"] == "invalid_request"
    assert _business_state(db, question["id"]) == before
    assert _get(client, "op-q-missing", epoch).json() == missing

    # ops 的 expected_version=0 是“目标不存在”，不能用来更新已有题目。
    [zero] = _result(_post(client, epoch, _op(
        "op-q-zero", question_id=None, expected=0,
        raw_response="随便", question_version=1,
    )))
    assert zero["state"] == "rejected" and zero["receipt"] is None
    assert zero["error"]["code"] == "invalid_request"
    assert _business_state(db, question["id"]) == before

    # 旧 outer 版本：稳定冲突并带真实当前版本。
    [stale] = _result(_post(client, epoch, _op(
        "op-q-stale", question_id=question["id"], expected=question["entity_version"] + 3,
        raw_response="随便", question_version=question["question_version"],
    )))
    assert stale["state"] == "conflict" and stale["receipt"] is None
    assert stale["error"]["code"] == "version_conflict"
    assert stale["error"]["current_version"] == question["entity_version"]
    assert _get(client, "op-q-stale", epoch).json() == stale

    # payload 题目业务版本不对：同一可见事实下的稳定拒绝，不写答案。
    [wrong_version] = _result(_post(client, epoch, _op(
        "op-q-question-version", question_id=question["id"],
        expected=question["entity_version"], raw_response="随便",
        question_version=question["question_version"] + 1,
    )))
    assert wrong_version["state"] == "conflict" and wrong_version["receipt"] is None
    assert wrong_version["error"]["code"] == "version_conflict"
    assert wrong_version["error"]["current_version"] == question["entity_version"]
    assert _business_state(db, question["id"]) == before
    assert db._conn.execute(
        "SELECT 1 FROM sync_operation_receipts WHERE op_id='op-q-question-version'"
    ).fetchone() is not None, "领域拒绝本身必须永久可重放"


def test_invalid_action_and_response_combinations_are_rejected(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    question = _plain_question(db, question_id="q-2026-11-08-free")
    before = _business_state(db, question["id"])

    # skip/dismiss 带非 null raw_response：领域拒绝，不静默丢弃。
    for op_id, action in (("op-q-skip-body", "skip"), ("op-q-dismiss-body", "dismiss")):
        [rejected] = _result(_post(client, epoch, _op(
            op_id, question_id=question["id"], expected=question["entity_version"],
            action=action, raw_response="不该存在",
            question_version=question["question_version"],
        )))
        assert rejected["state"] == "rejected" and rejected["receipt"] is None
        assert rejected["error"]["code"] == "invalid_request"
        assert _get(client, op_id, epoch).json() == rejected
    # answer 带 null raw_response：领域拒绝。
    [null_answer] = _result(_post(client, epoch, _op(
        "op-q-answer-null", question_id=question["id"],
        expected=question["entity_version"], raw_response=None,
        question_version=question["question_version"],
    )))
    assert null_answer["state"] == "rejected" and null_answer["receipt"] is None
    assert null_answer["error"]["code"] == "invalid_request"
    # 只有空白的答案同样拒绝。
    [blank] = _result(_post(client, epoch, _op(
        "op-q-answer-blank", question_id=question["id"],
        expected=question["entity_version"], raw_response="   ",
        question_version=question["question_version"],
    )))
    assert blank["state"] == "rejected" and blank["receipt"] is None
    assert _assert_error(
        client.post("/api/mobile-sync/operations", json={
            "contract_version": CONTRACT_VERSION, "epoch": epoch,
            "operations": [_op(
                "op-q-answer-empty", question_id=question["id"],
                expected=question["entity_version"], raw_response="",
                question_version=question["question_version"],
            )],
        }), 400, "invalid_request")
    assert db._conn.execute(
        "SELECT 1 FROM sync_operation_receipts WHERE op_id='op-q-answer-empty'"
    ).fetchone() is None, "冻结 schema 拒绝是请求级，不写回执"

    # 旧未公告 payload（缺 action）不再默认猜 answer：请求级拒绝且无回执。
    legacy = _op(
        "op-q-answer-legacy", question_id=question["id"],
        expected=question["entity_version"], raw_response="全部准确",
        question_version=question["question_version"],
    )
    legacy["payload"] = {
        "raw_response": "全部准确", "question_version": question["question_version"],
    }
    _assert_error(
        client.post("/api/mobile-sync/operations", json={
            "contract_version": CONTRACT_VERSION, "epoch": epoch,
            "operations": [legacy],
        }), 400, "invalid_request",
    )
    assert db._conn.execute(
        "SELECT 1 FROM sync_operation_receipts WHERE op_id='op-q-answer-legacy'"
    ).fetchone() is None, "缺 action 的旧 payload 不得被猜成 answer 或写回执"

    assert _business_state(db, question["id"]) == before
    assert _answers(db, question["id"]) == []


def test_unknown_or_empty_answer_option_is_rejected_without_side_effects(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_question(client, db, candidate_id="cand-q-option", diary_date="2026-11-09")
    question = seed["question"]
    assert question["options"], "生成的题目应带真实选项"
    before = _business_state(db, question["id"], "cand-q-option")
    [rejected] = _result(_post(client, epoch, _op(
        "op-q-unknown-option", question_id=question["id"],
        expected=question["entity_version"], raw_response="不存在的选项",
        question_version=question["question_version"],
    )))
    assert rejected["state"] == "rejected" and rejected["receipt"] is None
    assert rejected["error"]["code"] == "invalid_request"
    assert _business_state(db, question["id"], "cand-q-option") == before
    assert _get(client, "op-q-unknown-option", epoch).json() == rejected

    # 合法选项仍然可以作答（不是把整类作答关掉）。
    [applied] = _result(_post(client, epoch, _op(
        "op-q-known-option", question_id=question["id"],
        expected=question["entity_version"], raw_response="全部准确",
        question_version=question["question_version"],
    )))
    _assert_applied(
        applied, question_id=question["id"],
        version=current_entity_version(db, "question", question["id"]),
    )


def test_already_answered_same_response_is_applied_false_without_new_journal(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    question = _plain_question(db, question_id="q-2026-11-10-free")
    first = _op(
        "op-q-noop-first", question_id=question["id"],
        expected=question["entity_version"], raw_response="记录已确认",
        question_version=question["question_version"],
    )
    [applied] = _result(_post(client, epoch, first))
    _assert_applied(
        applied, question_id=question["id"],
        version=current_entity_version(db, "question", question["id"]),
    )
    assert db.get_question(question["id"])["status"] == "answered"

    version = current_entity_version(db, "question", question["id"])
    changes = db._conn.execute("SELECT COUNT(*) FROM sync_changes").fetchone()[0]
    published = db._conn.execute(
        "SELECT published_seq FROM sync_metadata WHERE id=1"
    ).fetchone()[0]

    # 不同 op、同业务答案：applied=false 的去重证明，不新增 journal/答案行。
    second = _op(
        "op-q-noop-second", question_id=question["id"], expected=version,
        raw_response="记录已确认", question_version=question["question_version"],
    )
    [noop] = _result(_post(client, epoch, second))
    receipt = _assert_applied(
        noop, question_id=question["id"], version=version, applied=False,
    )
    assert receipt["committed_seq"] == published
    assert len(_answers(db, question["id"])) == 1
    assert db._conn.execute("SELECT COUNT(*) FROM sync_changes").fetchone()[0] == changes
    assert _get(client, "op-q-noop-second", epoch).json() == noop


def test_old_success_replay_does_not_undo_later_dismiss(status_api):
    """旧成功重放只返回原提交证明，不改写后续 dismiss 的业务状态。"""
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    question = _plain_question(db, question_id="q-2026-11-15-free")
    skip_op = _op(
        "op-q-later-skip", question_id=question["id"],
        expected=question["entity_version"], action="skip", raw_response=None,
        question_version=question["question_version"],
    )
    [skipped] = _result(_post(client, epoch, skip_op))
    assert db.get_question(question["id"])["status"] == "deferred"

    version = current_entity_version(db, "question", question["id"])
    [dismissed] = _result(_post(client, epoch, _op(
        "op-q-later-dismiss", question_id=question["id"], expected=version,
        action="dismiss", raw_response=None,
        question_version=question["question_version"],
    )))
    assert dismissed["receipt"]["result_version"] == version + 1
    assert db.get_question(question["id"])["status"] == "dismissed"

    # 旧 skip 回执重放：仍是原提交证明，不重新执行、不把题目改回 deferred。
    assert _result(_post(client, epoch, skip_op))[0] == skipped
    assert _get(client, "op-q-later-skip", epoch).json() == skipped
    assert db.get_question(question["id"])["status"] == "dismissed"
    assert _answers(db, question["id"]) == []
    assert dismissed["receipt"]["committed_seq"] > skipped["receipt"]["committed_seq"]


def test_withdraw_invalidates_receipt_and_blocks_new_answers(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_question(client, db, candidate_id="cand-q-withdraw", diary_date="2026-11-11")
    question, diary = seed["question"], seed["diary"]
    answer_op = _op(
        "op-q-withdraw-answer", question_id=question["id"],
        expected=question["entity_version"], raw_response="全部准确",
        question_version=question["question_version"],
    )
    [answered] = _result(_post(client, epoch, answer_op))

    response = client.post(f"/api/diaries/{diary['id']}/withdraw", json={
        "reason": "合成撤回",
        "expected_version": _registry(db, "diary", diary["id"])["entity_version"],
    })
    assert response.status_code == 200, response.text
    assert db.get_question(question["id"])["status"] == "stale"

    # 已提交 op：保留原提交证明 + 当前来源失效，POST 重放与 GET 一致。
    status = _get(client, "op-q-withdraw-answer", epoch).json()
    _schema("OperationStatusResponse", status)
    assert status["state"] == "invalidated"
    assert status["error"]["code"] == "source_invalidated"
    assert status["receipt"]["applied"] is True
    assert status["receipt"]["result_version"] == answered["receipt"]["result_version"]
    assert status["receipt"]["committed_seq"] == answered["receipt"]["committed_seq"]
    assert status["receipt"]["request_hash"] == answered["receipt"]["request_hash"]
    assert _result(_post(client, epoch, answer_op))[0] == status

    # 新 op 仍按来源事实拒绝，不写业务、不复活旧答案。
    before = _business_state(db, question["id"], "cand-q-withdraw")
    [blocked] = _result(_post(client, epoch, _op(
        "op-q-after-withdraw", question_id=question["id"],
        expected=current_entity_version(db, "question", question["id"]),
        raw_response="都不准确", question_version=question["question_version"],
    )))
    assert blocked["state"] == "invalidated" and blocked["receipt"] is None
    assert blocked["error"]["code"] == "source_invalidated"
    assert _business_state(db, question["id"], "cand-q-withdraw") == before
    assert _get(client, "op-q-after-withdraw", epoch).json() == blocked
    assert len(_answers(db, question["id"])) == 1


@pytest.mark.parametrize("action,expected_status", [("skip", "deferred"), ("dismiss", "dismissed")])
def test_skip_and_dismiss_write_question_status_without_answers(
    status_api, action, expected_status,
):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_question(
        client, db, candidate_id=f"cand-q-{action}", diary_date="2026-11-02",
    )
    question = seed["question"]
    candidate_id = question["candidate_refs"][0]
    op_id = f"op-q-{action}"
    op = _op(
        op_id, question_id=question["id"], expected=question["entity_version"],
        action=action, raw_response=None,
        question_version=question["question_version"],
    )
    [applied] = _result(_post(client, epoch, op))
    version = current_entity_version(db, "question", question["id"])
    receipt = _assert_applied(applied, question_id=question["id"], version=version)
    _assert_group_last_seq(db, question_id=question["id"], committed_seq=receipt["committed_seq"])
    assert db.get_question(question["id"])["status"] == expected_status
    assert _answers(db, question["id"]) == [], f"{action} 不得造答案"
    assert db._conn.execute(
        "SELECT status FROM candidates WHERE id=?", (candidate_id,)
    ).fetchone()["status"] == "proposed", f"{action} 不改候选状态"
    assert db.list_dataset_items() == [], f"{action} 不产生个人条目"
    assert _get(client, op_id, epoch).json() == applied
    # 同 op 重放不重复写题目状态。
    assert _result(_post(client, epoch, op))[0] == applied
    assert current_entity_version(db, "question", question["id"]) == version


@pytest.mark.parametrize("scope", ["all", "content_only"])
def test_purge_keeps_bodyless_proof_and_blocks_new_ops(status_api, scope):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_question(client, db, candidate_id="cand-q-purge", diary_date="2026-11-12")
    question, diary = seed["question"], seed["diary"]
    answer_op = _op(
        "op-q-purge-answer", question_id=question["id"],
        expected=question["entity_version"], raw_response="全部准确",
        question_version=question["question_version"],
    )
    [answered] = _result(_post(client, epoch, answer_op))

    response = client.post(f"/api/diaries/{diary['id']}/purge", json={
        "scope": scope, "confirm": True,
        "expected_version": _registry(db, "diary", diary["id"])["entity_version"],
    })
    assert response.status_code == 200, response.text
    assert db._conn.execute(
        "SELECT COUNT(*) FROM questions_v2 WHERE id=?", (question["id"],)
    ).fetchone()[0] == 0, "purge 后题目/答案正文行必须清除"
    assert _answers(db, question["id"]) == []

    status = _get(client, "op-q-purge-answer", epoch).json()
    _schema("OperationStatusResponse", status)
    assert status["state"] == "deleted"
    assert status["error"]["code"] == "entity_deleted"
    receipt = status["receipt"]
    _schema("OperationReceipt", receipt)
    assert receipt["applied"] is True and receipt["deleted"] is True
    assert receipt["result_version"] == answered["receipt"]["result_version"]
    assert receipt["committed_seq"] == answered["receipt"]["committed_seq"]
    assert receipt["request_hash"] == answered["receipt"]["request_hash"]
    assert receipt["revision_id"] is None and receipt["run_id"] is None
    assert receipt["entity_ref"] == {"entity_type": "question", "entity_id": question["id"]}
    assert _result(_post(client, epoch, answer_op))[0] == status

    [blocked] = _result(_post(client, epoch, _op(
        "op-q-after-purge", question_id=question["id"],
        expected=answered["receipt"]["result_version"] + 1,
        raw_response="全部准确", question_version=question["question_version"],
    )))
    assert blocked["state"] == "deleted" and blocked["receipt"] is None
    assert blocked["error"]["code"] == "entity_deleted"
    assert _get(client, "op-q-after-purge", epoch).json() == blocked
    assert db._conn.execute(
        "SELECT COUNT(*) FROM answers_v2 WHERE question_id=?", (question["id"],)
    ).fetchone()[0] == 0


@pytest.mark.parametrize("fault", ["after_approve", "ops_receipt", "flush"])
def test_failures_roll_back_every_effect(status_api, monkeypatch, fault):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_question(client, db, candidate_id="cand-q-fault", diary_date="2026-11-13")
    question = seed["question"]
    op = _op(
        f"op-q-fault-{fault}", question_id=question["id"],
        expected=question["entity_version"], raw_response="全部准确",
        question_version=question["question_version"],
    )
    before = _business_state(db, question["id"], "cand-q-fault")
    image = _db_image(db)
    trigger = None

    def explode(*_args, **_kwargs):
        raise RuntimeError(MARKER)

    if fault == "after_approve":
        # 答案行、候选确认、个人条目与导出资格都已写入之后失败。
        monkeypatch.setattr("server.dataset_service.log_review", explode)
    elif fault == "ops_receipt":
        trigger = RECEIPT_FAILURE_TRIGGER
        db._conn.execute(trigger)
    else:
        trigger = FLUSH_FAILURE_TRIGGER
        db._conn.execute(trigger)
    try:
        response = _post(client, epoch, op)
        _assert_error(response, 500, "internal_error")
        assert _business_state(db, question["id"], "cand-q-fault") == before, (
            "答案/候选/条目/题目/审核事件/资格/日志必须整体回滚"
        )
        assert _db_image(db) == image
        assert db._conn.execute(
            "SELECT 1 FROM sync_operation_receipts WHERE op_id=?", (op["op_id"],)
        ).fetchone() is None
    finally:
        if fault == "after_approve":
            monkeypatch.undo()
        elif trigger == RECEIPT_FAILURE_TRIGGER:
            db._conn.execute("DROP TRIGGER probe_op_receipt_failure")
            db._commit()
        elif trigger == FLUSH_FAILURE_TRIGGER:
            db._conn.execute("DROP TRIGGER probe_op_flush_failure")
            db._commit()

    [recovered] = _result(_post(client, epoch, op))
    _assert_applied(
        recovered, question_id=question["id"],
        version=current_entity_version(db, "question", question["id"]),
    )
    after = _business_state(db, question["id"], "cand-q-fault")
    assert after["answers"] == before["answers"] + 1
    assert after["candidate_status"] == "approved"
    assert after["items"] == before["items"] + 1
    assert after["events"] == before["events"] + 1
    assert after["eligibility"] > before["eligibility"]


def test_old_http_answer_and_skip_use_the_same_domain_write(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_question(client, db, candidate_id="cand-q-legacy", diary_date="2026-11-14")
    question = seed["question"]
    version = question["entity_version"]

    missing = client.post(
        f"/api/questions/{question['id']}/answers",
        json={"response": "全部准确", "action": "answer"},
    )
    assert missing.status_code == 400, missing.text
    assert missing.json()["detail"]["code"] == "version_required"

    stale = client.post(
        f"/api/questions/{question['id']}/answers",
        json={"response": "全部准确", "action": "answer",
              "expected_entity_version": version + 2},
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "version_conflict"
    assert _answers(db, question["id"]) == []

    unknown = client.post(
        f"/api/questions/{question['id']}/answers",
        json={"response": "不存在的选项", "action": "answer",
              "expected_entity_version": version},
    )
    assert unknown.status_code == 422, unknown.text
    assert unknown.json()["detail"] == "请选择当前问题提供的答案"
    assert _answers(db, question["id"]) == []

    ok = client.post(
        f"/api/questions/{question['id']}/answers",
        json={"response": "全部准确", "action": "answer",
              "expected_entity_version": version},
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    answers = _answers(db, question["id"])
    assert body == {"ok": True, "status": "answered", "answer_id": answers[0]["id"]}
    assert db._conn.execute(
        "SELECT status FROM candidates WHERE id='cand-q-legacy'"
    ).fetchone()["status"] == "approved"
    assert db._conn.execute(
        "SELECT COUNT(*) FROM review_events WHERE target_type='candidate'"
        " AND target_id='cand-q-legacy' AND action='approved'"
    ).fetchone()[0] == 1

    # 旧路由把跳过也走同一领域函数：题目状态与版本围栏保持不变。
    other = _plain_question(db, question_id="q-2026-11-14-free")
    skipped = client.post(f"/api/questions/{other['id']}/skip", json={
        "expected_entity_version": other["entity_version"],
    })
    assert skipped.status_code == 200, skipped.text
    assert skipped.json()["status"] == "deferred"
    assert skipped.json()["entity_version"] == other["entity_version"] + 1
    assert db.get_question(other["id"])["status"] == "deferred"
    assert _answers(db, other["id"]) == []

    # 已答同文重放：旧路由返回同一答案且不新增答案行。
    replay = client.post(
        f"/api/questions/{question['id']}/answers",
        json={"response": "全部准确", "action": "answer",
              "expected_entity_version": current_entity_version(
                  db, "question", question["id"])},
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["answer_id"] == answers[0]["id"] == body["answer_id"]
    assert len(_answers(db, question["id"])) == 1


def test_domain_function_is_the_single_shared_entry():
    """旧路由与 ops 都通过 `dataset_service.answer_question`，不各自复制业务。"""
    import inspect

    from server.plugins import review as review_plugin_module

    assert review_plugin_module.answer_question_domain is answer_question_domain
    assert service.answer_question is answer_question_domain
    # 领域函数只构造业务事实，不返回 HTTP 响应、不依赖请求对象。
    signature = inspect.signature(answer_question_domain)
    assert list(signature.parameters) == [
        "database", "question_id", "action", "response", "expected_version",
        "expected_question_version", "operation", "owner_id",
    ]
    assert service._execute_question_answer.__code__.co_argcount == 5


def test_question_answer_payload_requires_action_and_nullable_response():
    """wire payload 的冻结形状（fixture 与机器契约同批更新）。"""
    from tests.test_mobile_sync_operations import CONTRACT
    from jsonschema import Draft202012Validator

    validator = Draft202012Validator({
        "$ref": "#/components/schemas/QuestionAnswerPayload",
        "components": CONTRACT["components"],
    })

    def valid(value) -> bool:
        return validator.is_valid(value)

    assert valid({"action": "answer", "raw_response": "全部准确", "question_version": 1})
    assert valid({"action": "skip", "raw_response": None, "question_version": 1})
    assert valid({"action": "dismiss", "raw_response": None, "question_version": 1})
    # 未公告的旧 payload 缺 action：不再默认猜 answer。
    assert not valid({"raw_response": "全部准确", "question_version": 1})
    assert not valid({"action": "guess", "raw_response": None, "question_version": 1})
    assert not valid({"action": "answer", "raw_response": "", "question_version": 1})
    assert not valid({"action": "answer", "raw_response": "x" * 2001, "question_version": 1})
    assert not valid({"action": "skip", "raw_response": None, "question_version": 0})
    assert not valid({"action": "skip", "raw_response": None, "question_version": 1, "extra": 1})
    # 请求信封仍然用冻结 schema 校验，payload 与 type 绑定。
    assert REQUEST_VALIDATOR.is_valid({
        "contract_version": CONTRACT_VERSION, "epoch": "ep",
        "operations": [_op("op-q-schema", question_id="q-1", expected=1)],
    })
    assert not REQUEST_VALIDATOR.is_valid({
        "contract_version": CONTRACT_VERSION, "epoch": "ep",
        "operations": [{
            "op_id": "op-q-schema", "type": "question_answer", "entity_id": "q-1",
            "expected_version": 1, "client_entity_id": None, "diary_date": None,
            "diary_generation": None,
            "payload": {"raw_response": "x", "question_version": 1}, "depends_on": [],
        }],
    })


def test_legacy_skip_returns_its_own_committed_version(status_api, monkeypatch):
    from server.plugins import review

    _app, client, db = status_api
    question = _plain_question(db, question_id="q-skip-response-race")
    other = Database(db.path)
    real_answer = review.answer_question_domain
    finished = threading.Event()
    errors = []
    writers = []

    def later_write():
        try:
            other.set_question_status(question["id"], "dismissed")
        except BaseException as exc:
            errors.append(exc)
        finally:
            finished.set()

    def boundary(*args, **kwargs):
        result = real_answer(*args, **kwargs)
        thread = threading.Thread(target=later_write)
        writers.append(thread)
        thread.start()
        finished.wait(.2)
        return result

    monkeypatch.setattr(review, "answer_question_domain", boundary)
    try:
        response = client.post(f"/api/questions/{question['id']}/skip", json={
            "expected_entity_version": question["entity_version"],
        })
        for thread in writers:
            thread.join(timeout=5)
        assert finished.is_set() and not errors, errors
        assert response.status_code == 200, response.text
        assert response.json() == {
            "ok": True, "status": "deferred",
            "entity_version": question["entity_version"] + 1,
        }
        assert db.get_question(question["id"])["status"] == "dismissed"
        assert current_entity_version(db, "question", question["id"]) == question["entity_version"] + 2
    finally:
        for thread in writers:
            thread.join(timeout=5)
        other.close()


@pytest.mark.parametrize("action", ["answer", "skip", "dismiss"])
def test_question_rejects_a_foreign_source_owner(status_api, action):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_question(client, db, candidate_id="cand-q-foreign", diary_date="2026-11-29")
    question = seed["question"]
    # 损坏合成来源的归属，验证当前操作不会把别人的来源变成授权。
    with db.transaction():
        db._conn.execute("UPDATE diaries SET owner_id='other' WHERE id=?", (seed["diary"]["id"],))
    before = _business_state(db, question["id"], "cand-q-foreign")
    [result] = _result(_post(client, epoch, _op(
        "op-q-foreign", question_id=question["id"], expected=question["entity_version"],
        action=action, raw_response="全部准确" if action == "answer" else None,
    )))
    assert result["state"] == "rejected" and result["receipt"] is None
    assert result["error"]["code"] == "invalid_request"
    assert _business_state(db, question["id"], "cand-q-foreign") == before
    assert _get(client, "op-q-foreign", epoch).json() == result


@pytest.mark.parametrize("action", ["answer", "skip", "dismiss"])
def test_question_with_only_revision_source_rejects_withdrawal(status_api, action):
    import json

    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    diary = db.insert_diary("2026-11-30", RAW)
    revision = db.create_revision(diary["id"], RAW, template_version="t")
    db.insert_question({
        "id": "q-source-only", "type": "missing_info", "prompt": "补充这条记录？",
        "source_refs": json.dumps([revision["id"]]), "candidate_refs": "[]",
        "options": [], "status": "open",
    })
    withdrawn = client.post(f"/api/diaries/{diary['id']}/withdraw", json={
        "reason": "合成撤回",
        "expected_version": _registry(db, "diary", diary["id"])["entity_version"],
    })
    assert withdrawn.status_code == 200, withdrawn.text
    question = db.get_question("q-source-only")
    before = _business_state(db, question["id"])
    [result] = _result(_post(client, epoch, _op(
        "op-q-source-only", question_id=question["id"], expected=question["entity_version"],
        action=action, raw_response="确认" if action == "answer" else None,
    )))
    assert result["state"] == "invalidated" and result["receipt"] is None
    assert result["error"]["code"] == "source_invalidated"
    assert _business_state(db, question["id"]) == before
    assert _get(client, "op-q-source-only", epoch).json() == result


@pytest.fixture
def export_api(tmp_path, monkeypatch):
    """同步/审核/导出路由：真实 personal 导出，仍不创建 JobWorker 或模型。"""
    monkeypatch.delenv("PENSIEVE_MAINTENANCE", raising=False)
    app = create_app(
        db_path=tmp_path / "question-export.db",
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


_OPTION_CASES = {
    # 否定：候选被否决，不产生个人条目。
    "negative": {
        "kind": "fact", "statement_type": "explicit_statement", "payload": None,
        "response": "都不准确", "candidate_status": "rejected", "items": 0,
    },
    # 中性：只把候选转为待审，不确认、不否决。
    "neutral": {
        "kind": "fact", "statement_type": "explicit_statement", "payload": None,
        "response": "部分不准确", "candidate_status": "ready_for_review", "items": 0,
    },
    # 偏好确认：平时也这样 = 认可偏好（记忆/导出资格按真实领域）。
    "preference_all": {
        "kind": "preference", "statement_type": "observed_action",
        "payload": {"topic": "工作环境", "preferred": "安静"},
        "response": "平时也这样", "candidate_status": "approved", "items": 1,
    },
    # 偏好确认：仅限当时 = 加情境范围，不改写陈述类型为认可偏好。
    "preference_now": {
        "kind": "preference", "statement_type": "observed_action",
        "payload": {"topic": "工作环境", "preferred": "安静"},
        "response": "仅限当时", "candidate_status": "approved", "items": 1,
    },
}


@pytest.mark.parametrize("case", sorted(_OPTION_CASES))
def test_answer_option_branches_write_real_domain_facts(status_api, case):
    """真实主要选项分支：否定/中性/偏好两种 scope 都走同一作答领域。"""
    spec = _OPTION_CASES[case]
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_question(
        client, db, candidate_id=f"cand-q-option-{case}", diary_date="2026-12-04",
        kind=spec["kind"], statement_type=spec["statement_type"],
        payload=spec["payload"],
    )
    question = seed["question"]
    assert spec["response"] in (question["options"] or []), "选项必须是题目真实提供的"
    before = _business_state(db, question["id"], f"cand-q-option-{case}")
    op = _op(
        f"op-q-option-{case}", question_id=question["id"],
        expected=question["entity_version"], raw_response=spec["response"],
        question_version=question["question_version"],
    )
    [applied] = _result(_post(client, epoch, op))
    _assert_applied(
        applied, question_id=question["id"],
        version=current_entity_version(db, "question", question["id"]),
    )
    assert _get(client, op["op_id"], epoch).json() == applied
    # 已无待确认候选的题目会被真实领域关闭为 resolved；这里只要求不再是待答。
    assert db.get_question(question["id"])["status"] in {"answered", "resolved"}
    answers = _answers(db, question["id"])
    assert [a["raw_response"] for a in answers] == [spec["response"]]
    assert db._conn.execute(
        "SELECT status FROM candidates WHERE id=?", (f"cand-q-option-{case}",)
    ).fetchone()["status"] == spec["candidate_status"]

    items = db.list_dataset_items()
    assert len(items) == spec["items"]
    assert _business_state(db, question["id"], f"cand-q-option-{case}")["items"] == (
        before["items"] + spec["items"]
    )
    if case == "preference_all":
        assert items[0]["statement_type"] == "endorsed_preference"
        assert "scope" not in items[0]["payload"]
        assert items[0]["memory_eligible"] is True
    if case == "preference_now":
        # 依据真实领域语义：仅限当时只补范围，陈述类型仍是实际行为。
        assert items[0]["statement_type"] == "observed_action"
        assert items[0]["payload"]["scope"] == "仅限 2026-12-04 的情境"
        assert items[0]["memory_eligible"] is False


def test_source_refs_only_question_follows_append_replace_and_dedupe(status_api):
    """合法仅 revision 来源的题目：追加保留有效证据，替换失效且不复发答案。"""
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    diary = db.insert_diary("2026-12-03", RAW)
    revision = db.create_revision(diary["id"], RAW, template_version="t")
    db.insert_question({
        "id": "q-refs-only", "type": "missing_info", "prompt": "补充这条记录？",
        "source_refs": json.dumps([revision["id"]]), "candidate_refs": "[]",
        "options": [], "status": "open",
    })
    question = db.get_question("q-refs-only")
    skip_op = _op(
        "op-q-refs-skip", question_id=question["id"],
        expected=question["entity_version"], action="skip", raw_response=None,
        question_version=question["question_version"],
    )
    [skipped] = _result(_post(client, epoch, skip_op))
    assert skipped["state"] == "applied"

    # 追加原文：旧修订是仍然有效的证据（新正文以旧正文为前缀）。
    db.create_revision(
        diary["id"], RAW + "\n晚饭后散步了一会儿。", template_version="t",
    )
    assert db.get_question(question["id"])["status"] == "deferred"
    assert _get(client, skip_op["op_id"], epoch).json() == skipped
    assert _result(_post(client, epoch, skip_op))[0] == skipped

    # deferred 仍可作答：追加不能让合法来源被拒。
    answer_op = _op(
        "op-q-refs-answer", question_id=question["id"],
        expected=current_entity_version(db, "question", question["id"]),
        raw_response="补充：今天换了新工位。",
        question_version=question["question_version"],
    )
    [answered] = _result(_post(client, epoch, answer_op))
    assert answered["state"] == "applied"
    assert db.get_question(question["id"])["status"] == "answered"
    # 同业务同答案的新 op 是已提交的无写去重证明（applied=false）。
    dedupe_op = _op(
        "op-q-refs-dedupe", question_id=question["id"],
        expected=current_entity_version(db, "question", question["id"]),
        raw_response="补充：今天换了新工位。",
        question_version=question["question_version"],
    )
    [deduped] = _result(_post(client, epoch, dedupe_op))
    assert deduped["state"] == "applied" and deduped["receipt"]["applied"] is False
    assert len(_answers(db, question["id"])) == 1

    # 替换原文：旧修订不再是有效证据，回执叠加失效但保留原证明。
    db.create_revision(diary["id"], "替换后的合成正文：今天先整理了书桌。", template_version="t")
    versions = current_entity_version(db, "question", question["id"])
    for op, original in ((answer_op, answered), (dedupe_op, deduped)):
        status = _get(client, op["op_id"], epoch).json()
        _schema("OperationStatusResponse", status)
        assert status["state"] == "invalidated"
        assert status["error"]["code"] == "source_invalidated"
        assert status["receipt"]["applied"] is original["receipt"]["applied"]
        assert status["receipt"]["result_version"] == original["receipt"]["result_version"]
        assert status["receipt"]["committed_seq"] == original["receipt"]["committed_seq"]
        assert status["receipt"]["deleted"] is False
        assert _result(_post(client, epoch, op))[0] == status

    # 新写按真实来源拒绝：不重复执行、不复活答案。
    before = _business_state(db, question["id"])
    [blocked] = _result(_post(client, epoch, _op(
        "op-q-refs-after-replace", question_id=question["id"], expected=versions,
        raw_response="另一份答案", question_version=question["question_version"],
    )))
    assert blocked["state"] == "invalidated" and blocked["receipt"] is None
    assert blocked["error"]["code"] == "source_invalidated"
    assert _business_state(db, question["id"]) == before
    assert len(_answers(db, question["id"])) == 1
    assert _get(client, "op-q-refs-after-replace", epoch).json() == blocked


@pytest.mark.parametrize("missing", ["source_refs", "candidate_refs"])
def test_question_with_unprovable_reference_is_rejected(status_api, missing):
    """缺引用（悬空修订/未知候选）必须 fail-closed，不按历史或状态放行。"""
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    refs = {"source_refs": "[]", "candidate_refs": "[]"}
    refs[missing] = json.dumps(["ref-does-not-exist"])
    db.insert_question({
        "id": f"q-unprovable-{missing}", "type": "missing_info", "prompt": "补充？",
        "source_refs": refs["source_refs"], "candidate_refs": refs["candidate_refs"],
        "options": [], "status": "open",
    })
    question = db.get_question(f"q-unprovable-{missing}")
    before = _business_state(db, question["id"])
    [result] = _result(_post(client, epoch, _op(
        f"op-q-unprovable-{missing}", question_id=question["id"],
        expected=question["entity_version"], raw_response="补充内容",
        question_version=question["question_version"],
    )))
    assert result["state"] == "rejected" and result["receipt"] is None
    assert result["error"]["code"] == "invalid_request"
    assert _business_state(db, question["id"]) == before
    assert _answers(db, question["id"]) == []
    assert _get(client, f"op-q-unprovable-{missing}", epoch).json() == result


@pytest.mark.parametrize("fault", ["receipt", "flush"])
def test_real_personal_export_survives_failed_receipts_and_withdrawal(export_api, fault):
    """非空 personal 导出的真实回滚证明，及来源撤回后重放不能恢复下载。"""
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_question(client, db, candidate_id="cand-q-export", diary_date="2026-12-06")
    question, diary = seed["question"], seed["diary"]
    answer_op = _op(
        "op-q-export-answer", question_id=question["id"],
        expected=question["entity_version"], raw_response="全部准确",
        question_version=question["question_version"],
    )
    [answered] = _result(_post(client, epoch, answer_op))
    items = db.list_dataset_items()
    assert len(items) == 1
    answer_id = _answers(db, question["id"])[0]["id"]

    created = client.post("/api/datasets/exports", json={
        "format": "personal-jsonl",
        "expected_version": client.get("/api/items").json()["dataset_version"],
    })
    assert created.status_code == 200, created.text
    export_id = created.json()["id"]
    files = created.json()["files"]
    name = next(name for name, size in files.items() if size)
    url = f"/api/datasets/exports/{export_id}?file={name}"
    original = client.get(url)
    assert original.status_code == 200
    row = json.loads(original.content.splitlines()[0])
    assert row["source"]["answer_id"] == answer_id, "导出必须真的带上本次确认条目"

    # 真实领域语义：新作答只新增条目并推进资格版本，不失效已发布的导出。
    second = _seed_question(
        client, db, candidate_id="cand-q-export-2", diary_date="2026-12-07",
    )
    eligibility = dataset_eligibility_version(db)
    [second_answer] = _result(_post(client, epoch, _op(
        "op-q-export-answer-2", question_id=second["question"]["id"],
        expected=second["question"]["entity_version"], raw_response="全部准确",
        question_version=second["question"]["question_version"],
    )))
    assert second_answer["state"] == "applied"
    assert len(db.list_dataset_items()) == 2
    assert dataset_eligibility_version(db) > eligibility
    assert db._conn.execute(
        "SELECT status FROM dataset_exports WHERE id=?", (export_id,)
    ).fetchone()["status"] == "succeeded"
    still = client.get(url)
    assert still.status_code == 200 and still.content == original.content

    # 故障 op 的目标先建好，保证对比快照之后只差这一笔业务写。
    fault_question = _seed_question(client, db, candidate_id="cand-q-export-fault", diary_date="2026-12-11")["question"]
    before = _db_image(db)
    trigger, trigger_name = (
        (RECEIPT_FAILURE_TRIGGER, "probe_op_receipt_failure")
        if fault == "receipt" else
        (FLUSH_FAILURE_TRIGGER, "probe_op_flush_failure")
    )
    fault_op = _op(
        "op-q-export-fault", question_id=fault_question["id"],
        expected=fault_question["entity_version"], raw_response="全部准确",
        question_version=fault_question["question_version"],
    )
    db._conn.execute(trigger)
    try:
        _assert_error(_post(client, epoch, fault_op), 500, "internal_error")
        assert _db_image(db) == before, "已发布导出、日志和回执必须一起回滚"
        restored = client.get(url)
        assert restored.status_code == 200 and restored.content == original.content
    finally:
        db._conn.execute(f"DROP TRIGGER {trigger_name}")
        db._commit()

    [recovered] = _result(_post(client, epoch, fault_op))
    assert recovered["state"] == "applied"
    assert len(_answers(db, fault_question["id"])) == 1
    assert len(db.list_dataset_items()) == 3
    restored = client.get(url)
    assert restored.status_code == 200 and restored.content == original.content

    # 来源撤回：真实条目 source_stale → 真实导出失效，下载不可恢复。
    response = client.post(f"/api/diaries/{diary['id']}/withdraw", json={
        "reason": "合成撤回",
        "expected_version": _registry(db, "diary", diary["id"])["entity_version"],
    })
    assert response.status_code == 200, response.text
    assert db._conn.execute(
        "SELECT status FROM dataset_exports WHERE id=?", (export_id,)
    ).fetchone()["status"] == "invalidated"
    assert client.get(url).status_code == 410

    # 旧成功回执（含去重证明）只叠加失效，不恢复下载、不重新执行。
    status = _get(client, answer_op["op_id"], epoch).json()
    _schema("OperationStatusResponse", status)
    assert status["state"] == "invalidated"
    assert status["error"]["code"] == "source_invalidated"
    assert status["receipt"] == answered["receipt"]
    assert _result(_post(client, epoch, answer_op))[0] == status
    assert client.get(url).status_code == 410
    assert len(_answers(db, question["id"])) == 1


@pytest.mark.parametrize("column", ["source_refs", "candidate_refs"])
@pytest.mark.parametrize("invalid_refs", ["not-a-list", [None], [""]])
def test_invalid_reference_shapes_never_become_source_free(status_api, column, invalid_refs):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    question = _plain_question(db, question_id="q-damaged-refs")
    first = _op("op-damaged-first", question_id=question["id"],
                expected=question["entity_version"], action="skip", raw_response=None)
    assert _result(_post(client, epoch, first))[0]["state"] == "applied"
    with db.transaction():
        db._conn.execute(f"UPDATE questions_v2 SET {column}=? WHERE id=?",
                         (json.dumps(invalid_refs), question["id"]))
    image = _db_image(db)
    _assert_error(_get(client, first["op_id"], epoch), 500, "internal_error")
    _assert_error(_post(client, epoch, first), 500, "internal_error")
    assert _db_image(db) == image
    before = _business_state(db, question["id"])
    [rejected] = _result(_post(client, epoch, _op(
        "op-damaged-new", question_id=question["id"],
        expected=current_entity_version(db, "question", question["id"]),
        action="dismiss", raw_response=None,
    )))
    assert rejected["state"] == "rejected" and rejected["receipt"] is None
    assert rejected["error"]["code"] == "invalid_request"
    assert _business_state(db, question["id"]) == before


def test_missing_question_without_tombstone_cannot_replay_success(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    question = _plain_question(db, question_id="q-missing-with-registry")
    op = _op("op-missing-row", question_id=question["id"],
             expected=question["entity_version"], action="skip", raw_response=None)
    assert _result(_post(client, epoch, op))[0]["state"] == "applied"
    # 模拟仅业务行损坏；没有合法删除的墓碑，不能沿用成功证明猜测当前授权。
    with db.transaction():
        db._conn.execute("DELETE FROM questions_v2 WHERE id=?", (question["id"],))
    image = _db_image(db)
    _assert_error(_get(client, op["op_id"], epoch), 500, "internal_error")
    _assert_error(_post(client, epoch, op), 500, "internal_error")
    assert _db_image(db) == image


def test_candidate_question_preserves_existing_segment_evidence(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_question(client, db, candidate_id="cand-q-segment", diary_date="2026-12-08")
    question = seed["question"]
    skip = _op("op-segment-skip", question_id=question["id"],
               expected=question["entity_version"], action="skip", raw_response=None)
    [skipped] = _result(_post(client, epoch, skip))
    db.create_revision(seed["diary"]["id"], "补记：早上喝了温水。\n" + RAW, template_version="t")
    candidate = next(c for c in db.list_candidates() if c["id"] == "cand-q-segment")
    assert db.evidence_is_current(candidate["revision_id"], candidate["evidence"])
    assert db.get_question(question["id"])["status"] == "deferred"
    assert _get(client, skip["op_id"], epoch).json() == skipped
    assert _result(_post(client, epoch, skip)) == [skipped]
    [answered] = _result(_post(client, epoch, _op(
        "op-segment-answer", question_id=question["id"],
        expected=current_entity_version(db, "question", question["id"]), raw_response="全部准确",
    )))
    assert answered["state"] == "applied"
    assert db.list_dataset_items()[0]["source"]["answer_id"] == _answers(db, question["id"])[0]["id"]


@pytest.mark.parametrize("damage", ["null", "foreign_diary"])
def test_question_requires_a_provable_latest_revision(status_api, damage):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_question(client, db, candidate_id="cand-q-latest", diary_date="2026-12-09")
    question = seed["question"]
    op = _op("op-latest-skip", question_id=question["id"],
             expected=question["entity_version"], action="skip", raw_response=None)
    assert _result(_post(client, epoch, op))[0]["state"] == "applied"
    target = None
    if damage == "foreign_diary":
        other = db.insert_diary("2026-12-10", RAW)
        target = db.create_revision(other["id"], RAW, template_version="t")["id"]
    with db.transaction():
        db._conn.execute("UPDATE diaries SET latest_revision_id=? WHERE id=?",
                         (target, seed["diary"]["id"]))
    image = _db_image(db)
    _assert_error(_get(client, op["op_id"], epoch), 500, "internal_error")
    _assert_error(_post(client, epoch, op), 500, "internal_error")
    assert _db_image(db) == image
    [rejected] = _result(_post(client, epoch, _op(
        "op-latest-new", question_id=question["id"],
        expected=current_entity_version(db, "question", question["id"]),
        action="dismiss", raw_response=None,
    )))
    assert rejected["state"] == "rejected" and rejected["receipt"] is None
    assert rejected["error"]["code"] == "invalid_request"
