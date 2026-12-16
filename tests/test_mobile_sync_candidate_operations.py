"""T15 第 5 批：`candidate_review` 的真实写入口、回执与生命周期。

三个 decision（accept/reject/needs_clarification）复用
`server/dataset_service.py` 的唯一真实领域函数 `review_candidate()`；旧
`POST /api/candidates/{id}/review` 与旧 `batch-review` 也调用它。这里不复制
领域规则、不手造回执：每个用例走真实 `POST /api/mobile-sync/operations`，
断言真实 `candidates` / `dataset_items` / `jobs` / `questions_v2` /
`answers_v2` / `review_events` / `sync_changes` 与完整回执同事务。

生命周期（追加/替换原文、撤回、purge）走真实业务写入；故障用已有触发器与
monkeypatch 落在本域真实副作用之后。只用临时合成库与合成日记，不启动
writing worker、模型或外部服务。
"""

from __future__ import annotations

import inspect
import json
import threading

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from server.dataset_service import review_candidate as review_candidate_domain
from server.db import Database
from server.main import create_app
from server.plugins.export import module as export_plugin
from server.plugins.mobile_sync import module as mobile_sync_plugin
from server.plugins.review import module as review_plugin
from server.sync import service
from server.sync.journal import current_entity_version, dataset_eligibility_version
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
    _post,
    _registry,
    _result,
    _result_value,
    _schema,
    status_api,
)

RAW = "我平时喜欢安静的工作环境，今天也按这个偏好安排了工位。"
QUOTE = "安静"


# —— 夹具：合成候选 → 真实 payload / 题目 —————————————————————


def _op(
    op_id: str,
    *,
    candidate_id: str | None,
    expected: int,
    decision: str = "accept",
    reason: str | None = None,
    correction: dict | None = None,
) -> dict:
    payload: dict = {"decision": decision, "reason": reason}
    if correction is not None:
        payload["correction"] = correction
    return {
        "op_id": op_id,
        "type": "candidate_review",
        "entity_id": candidate_id,
        "expected_version": expected,
        "client_entity_id": None,
        "diary_date": None,
        "diary_generation": None,
        "payload": payload,
        "depends_on": [],
    }


def _candidate(db, candidate_id: str) -> dict | None:
    return next(
        (c for c in db.list_candidates() if c["id"] == candidate_id), None
    )


def _seed_candidate(
    client,
    db,
    *,
    candidate_id: str,
    diary_date: str,
    kind: str = "fact",
    payload: dict | None = None,
    statement_type: str = "explicit_statement",
    with_question: bool = False,
) -> dict:
    """真实 repository 写入日记/修订/候选；可再走真实 `/api/questions/generate`。"""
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
    candidate = _candidate(db, candidate_id)
    assert candidate is not None
    result = {"diary": diary, "revision": revision, "candidate": candidate}
    if with_question:
        response = client.post("/api/questions/generate")
        assert response.status_code == 200, response.text
        result["question"] = next(
            q for q in db.list_questions(status=None)
            if candidate_id in (q["candidate_refs"] or [])
        )
    return result


def _max_seq(db) -> int:
    row = db._conn.execute("SELECT COALESCE(MAX(seq), 0) FROM sync_changes").fetchone()
    return int(row[0])


def _groups_since(db, since: int) -> set[str]:
    return {
        row["group_id"]
        for row in db._conn.execute(
            "SELECT DISTINCT group_id FROM sync_changes WHERE seq>?", (since,)
        ).fetchall()
    }


def _business_state(db, candidate_id: str) -> dict:
    """本域全部业务副作用落点（拒绝/故障后必须逐项不变）。"""
    candidate = _candidate(db, candidate_id)
    return {
        "candidate_status": candidate["status"] if candidate else None,
        "items": db._conn.execute("SELECT COUNT(*) FROM dataset_items").fetchone()[0],
        "memory_jobs": db._conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE kind='memory_sync'"
        ).fetchone()[0],
        "events": db._conn.execute("SELECT COUNT(*) FROM review_events").fetchone()[0],
        "questions": db._conn.execute("SELECT COUNT(*) FROM questions_v2").fetchone()[0],
        "answers": db._conn.execute("SELECT COUNT(*) FROM answers_v2").fetchone()[0],
        "eligibility": dataset_eligibility_version(db),
        "candidate_changes": db._conn.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE entity_type='candidate' AND entity_id=?",
            (candidate_id,),
        ).fetchone()[0],
    }


def _assert_group_last_seq(db, *, candidate_id: str, committed_seq: int) -> None:
    """回执 seq 必须是本事务组真实末 seq，且声明组大小等于实际行数。"""
    sample = db._conn.execute(
        "SELECT group_id FROM sync_changes WHERE entity_type='candidate' AND entity_id=?"
        " ORDER BY seq DESC LIMIT 1",
        (candidate_id,),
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


def _assert_applied(result: dict, *, candidate_id: str, version: int) -> dict:
    _schema("OperationResult", result)
    assert result["state"] == "applied" and result["error"] is None
    receipt = result["receipt"]
    _schema("OperationReceipt", receipt)
    assert receipt["applied"] is True and receipt["deleted"] is False
    assert receipt["entity_ref"] == {"entity_type": "candidate", "entity_id": candidate_id}
    assert receipt["result_version"] == version
    assert receipt["entity_generation"] == 1
    assert receipt["client_entity_id"] is None
    assert receipt["revision_id"] is None and receipt["run_id"] is None
    return receipt


# —— 正向：三个 decision 的真实业务事实 —————————————————————


def test_accept_is_a_real_write_with_item_job_events_and_closed_question(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_candidate(
        client, db, candidate_id="cand-c-accept", diary_date="2026-12-01",
        with_question=True,
    )
    candidate_id = "cand-c-accept"
    question = seed["question"]
    before = _business_state(db, candidate_id)
    op = _op(
        "op-c-accept", candidate_id=candidate_id,
        expected=seed["candidate"]["entity_version"],
    )

    [applied] = _result(_post(client, epoch, op))
    version = current_entity_version(db, "candidate", candidate_id)
    receipt = _assert_applied(applied, candidate_id=candidate_id, version=version)
    assert version > seed["candidate"]["entity_version"], "审核必须推进候选同步版本"
    _assert_group_last_seq(db, candidate_id=candidate_id, committed_seq=receipt["committed_seq"])

    assert _candidate(db, candidate_id)["status"] == "approved"
    items = db.list_dataset_items()
    assert [item["status"] for item in items] == ["approved"]
    assert items[0]["payload"]["statement"] == "喜欢安静"
    assert items[0]["source"]["revision_id"] == seed["revision"]["id"]
    assert db._conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE kind='memory_sync' AND input_ref=?",
        (items[0]["id"],),
    ).fetchone()[0] == 1
    event = db._conn.execute(
        "SELECT action, after_ref FROM review_events"
        " WHERE target_type='candidate' AND target_id=?", (candidate_id,),
    ).fetchall()
    assert [(row["action"], row["after_ref"]) for row in event] == [
        ("approved", items[0]["id"])
    ]
    assert db.get_question(question["id"])["status"] == "resolved"
    assert dataset_eligibility_version(db) > before["eligibility"]
    assert _business_state(db, candidate_id)["candidate_changes"] > before["candidate_changes"]

    # 同 op 重放与 GET 逐字段一致，且不重复写入。
    assert _get(client, "op-c-accept", epoch).json() == applied
    assert _result(_post(client, epoch, op))[0] == applied
    assert len(db.list_dataset_items()) == 1
    assert db._conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE kind='memory_sync'"
    ).fetchone()[0] == 1


def test_accept_with_correction_writes_kind_payload_and_correction_answer(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_candidate(
        client, db, candidate_id="cand-c-correction", diary_date="2026-12-02",
        payload={"statement": "旧的候选陈述"},
    )
    candidate_id = "cand-c-correction"
    correction = {"statement": "用户更正后的陈述"}
    op = _op(
        "op-c-correction", candidate_id=candidate_id,
        expected=seed["candidate"]["entity_version"], reason="采用更正",
        correction=correction,
    )

    [applied] = _result(_post(client, epoch, op))
    version = current_entity_version(db, "candidate", candidate_id)
    _assert_applied(applied, candidate_id=candidate_id, version=version)
    assert _candidate(db, candidate_id)["status"] == "approved"

    items = db.list_dataset_items()
    assert len(items) == 1
    assert items[0]["payload"] == correction
    assert items[0]["display_text"] == correction["statement"]
    # 真实更正题目 + 答案（不是把更正塞进 reason）。
    question = db.get_question(f"correction-{candidate_id}")
    assert question is not None and question["type"] == "correction"
    assert question["status"] == "answered"
    answers = db._conn.execute(
        "SELECT raw_response FROM answers_v2 WHERE question_id=?",
        (question["id"],),
    ).fetchall()
    assert [json.loads(row["raw_response"]) for row in answers] == [correction]
    assert items[0]["source"]["answer_id"] is not None
    assert db._conn.execute(
        "SELECT COUNT(*) FROM review_events WHERE target_type='candidate'"
        " AND target_id=? AND action='approved' AND after_ref=?",
        (candidate_id, items[0]["id"]),
    ).fetchone()[0] == 1

    # 非法 kind 的 correction：稳定拒绝、无半套写入、可重放。
    seed2 = _seed_candidate(
        client, db, candidate_id="cand-c-bad-correction", diary_date="2026-12-03",
    )
    before = _business_state(db, "cand-c-bad-correction")
    bad = _op(
        "op-c-bad-correction", candidate_id="cand-c-bad-correction",
        expected=seed2["candidate"]["entity_version"],
        correction={"topic": "环境"},  # fact 缺 statement
    )
    [rejected] = _result(_post(client, epoch, bad))
    _schema("OperationResult", rejected)
    assert rejected["state"] == "rejected" and rejected["receipt"] is None
    assert rejected["error"]["code"] == "invalid_request"
    assert _business_state(db, "cand-c-bad-correction") == before
    assert db.get_question("correction-cand-c-bad-correction") is None
    assert _get(client, "op-c-bad-correction", epoch).json() == rejected

    # 只有 accept 消费 correction：其它 decision 带非 null correction 被拒绝。
    for decision in ("reject", "needs_clarification"):
        op_id = f"op-c-correction-{decision}"
        before = _business_state(db, "cand-c-bad-correction")
        [blocked] = _result(_post(client, epoch, _op(
            op_id, candidate_id="cand-c-bad-correction",
            expected=_candidate(db, "cand-c-bad-correction")["entity_version"],
            decision=decision, correction={"statement": "不应被消费"},
        )))
        assert blocked["state"] == "rejected" and blocked["receipt"] is None
        assert blocked["error"]["code"] == "invalid_request"
        assert _business_state(db, "cand-c-bad-correction") == before


def test_reject_and_clarification_only_change_state_with_documented_notes(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    reject_seed = _seed_candidate(
        client, db, candidate_id="cand-c-reject", diary_date="2026-12-04",
        with_question=True,
    )
    [rejected_result] = _result(_post(client, epoch, _op(
        "op-c-reject", candidate_id="cand-c-reject",
        expected=reject_seed["candidate"]["entity_version"],
        decision="reject", reason="与原文不符",
    )))
    version = current_entity_version(db, "candidate", "cand-c-reject")
    _assert_applied(rejected_result, candidate_id="cand-c-reject", version=version)
    assert _candidate(db, "cand-c-reject")["status"] == "rejected"
    assert db.list_dataset_items() == []
    assert db._conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE kind='memory_sync'"
    ).fetchone()[0] == 0
    assert db._conn.execute(
        "SELECT COUNT(*) FROM review_events WHERE target_type='candidate'"
        " AND target_id='cand-c-reject' AND action='rejected'",
    ).fetchone()[0] == 1
    note_row = db._conn.execute(
        "SELECT raw_response FROM answers_v2"
    ).fetchall()
    assert note_row == [], "reason 是审核备注，不能变成答案正文"
    assert db.get_question(reject_seed["question"]["id"])["status"] == "resolved"

    clarify_seed = _seed_candidate(
        client, db, candidate_id="cand-c-clarify", diary_date="2026-12-05",
    )
    before_events = db._conn.execute("SELECT COUNT(*) FROM review_events").fetchone()[0]
    [clarified] = _result(_post(client, epoch, _op(
        "op-c-clarify", candidate_id="cand-c-clarify",
        expected=clarify_seed["candidate"]["entity_version"],
        decision="needs_clarification", reason="需要补充说明",
    )))
    version = current_entity_version(db, "candidate", "cand-c-clarify")
    _assert_applied(clarified, candidate_id="cand-c-clarify", version=version)
    assert _candidate(db, "cand-c-clarify")["status"] == "needs_clarification"
    # 与旧 skip 一致：不写审核事件，note 不持久化（Spec 已明确记录）。
    assert db._conn.execute(
        "SELECT COUNT(*) FROM review_events"
    ).fetchone()[0] == before_events
    assert db.list_dataset_items() == []

    # reason 超过 500 字符：请求级拒绝，冻结 schema 不落回执。
    too_long = _op(
        "op-c-long-reason", candidate_id="cand-c-clarify",
        expected=_candidate(db, "cand-c-clarify")["entity_version"],
        decision="accept", reason="x" * 501,
    )
    body = {
        "contract_version": CONTRACT_VERSION, "epoch": epoch,
        "operations": [too_long],
    }
    assert not REQUEST_VALIDATOR.is_valid(body)
    response = client.post(OPS_PATH, json=body)
    _assert_error(response, 400, "invalid_request")
    assert db._conn.execute(
        "SELECT 1 FROM sync_operation_receipts WHERE op_id='op-c-long-reason'"
    ).fetchone() is None


# —— 重放、重启、并发与冲突 ————————————————————————————


def test_same_key_replay_restart_and_different_body(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_candidate(
        client, db, candidate_id="cand-c-replay", diary_date="2026-12-06",
    )
    op = _op(
        "op-c-replay", candidate_id="cand-c-replay",
        expected=seed["candidate"]["entity_version"],
    )
    [applied] = _result(_post(client, epoch, op))

    restarted = Database(db.path)
    try:
        [replayed] = _result_value(service.submit_operation(restarted, body={
            "contract_version": CONTRACT_VERSION, "epoch": epoch, "operations": [op],
        }))
        assert replayed == applied
        assert _candidate(db, "cand-c-replay")["status"] == "approved"

        reused = _op(
            "op-c-replay", candidate_id="cand-c-replay",
            expected=seed["candidate"]["entity_version"],
            decision="reject", reason="不同内容",
        )
        [reused_result] = _result_value(service.submit_operation(restarted, body={
            "contract_version": CONTRACT_VERSION, "epoch": epoch, "operations": [reused],
        }))
        _schema("OperationResult", reused_result)
        assert reused_result["state"] == "rejected" and reused_result["receipt"] is None
        assert reused_result["error"]["code"] == "operation_key_reused"
        assert restarted._conn.execute(
            "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id='op-c-replay'"
        ).fetchone()[0] == 1
        assert _candidate(db, "cand-c-replay")["status"] == "approved"
        assert len(db.list_dataset_items()) == 1
        assert _result(_post(client, epoch, op))[0] == applied
    finally:
        restarted.close()


def test_two_connections_submit_same_candidate_op_only_once(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_candidate(
        client, db, candidate_id="cand-c-race", diary_date="2026-12-07",
    )
    op = _op(
        "op-c-race", candidate_id="cand-c-race",
        expected=seed["candidate"]["entity_version"],
        decision="reject", reason="并发否决",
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
        assert _candidate(db, "cand-c-race")["status"] == "rejected"
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id='op-c-race'"
        ).fetchone()[0] == 1
    finally:
        other.close()


def test_two_connections_different_decisions_conflict(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_candidate(
        client, db, candidate_id="cand-c-race-2", diary_date="2026-12-08",
    )
    expected = seed["candidate"]["entity_version"]
    ops = {
        "accept": _op("op-c-race-accept", candidate_id="cand-c-race-2",
                      expected=expected),
        "reject": _op("op-c-race-reject", candidate_id="cand-c-race-2",
                      expected=expected, decision="reject"),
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
        threading.Thread(target=worker, args=("accept", db)),
        threading.Thread(target=worker, args=("reject", other)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    try:
        assert not errors, errors
        states = {name: value["state"] for name, value in results.items()}
        assert sorted(states.values()) == ["applied", "conflict"], states
        loser = "reject" if states["accept"] == "applied" else "accept"
        assert results[loser]["receipt"] is None
        assert results[loser]["error"]["code"] == "version_conflict"
        assert results[loser]["error"]["current_version"] == \
            current_entity_version(db, "candidate", "cand-c-race-2")
        assert results[loser]["error"]["current_version"] > expected
    finally:
        other.close()


# —— 稳定拒绝 ————————————————————————————————————


def test_missing_zero_stale_and_ended_states_are_stable(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]

    [missing] = _result(_post(client, epoch, _op(
        "op-c-missing", candidate_id="cand-does-not-exist", expected=1,
    )))
    assert missing["state"] == "rejected" and missing["receipt"] is None
    assert missing["error"]["code"] == "invalid_request"
    assert _get(client, "op-c-missing", epoch).json() == missing

    seed = _seed_candidate(
        client, db, candidate_id="cand-c-states", diary_date="2026-12-09",
    )
    version = seed["candidate"]["entity_version"]
    before = _business_state(db, "cand-c-states")

    [zero] = _result(_post(client, epoch, _op(
        "op-c-zero", candidate_id=None, expected=0,
    )))
    assert zero["state"] == "rejected" and zero["receipt"] is None
    assert zero["error"]["code"] == "invalid_request"
    assert _business_state(db, "cand-c-states") == before

    # 矛盾信封是请求级400，不借辅助函数的合法请求断言绕过服务器。
    contradictory = _op("op-c-zero-existing", candidate_id="cand-c-states", expected=0)
    image = _db_image(db)
    _assert_error(client.post(OPS_PATH, json={
        "contract_version": CONTRACT_VERSION, "epoch": epoch,
        "operations": [contradictory],
    }), 400, "invalid_request")
    assert _db_image(db) == image

    [stale] = _result(_post(client, epoch, _op(
        "op-c-stale", candidate_id="cand-c-states", expected=version + 5,
    )))
    assert stale["state"] == "conflict" and stale["receipt"] is None
    assert stale["error"]["code"] == "version_conflict"
    assert stale["error"]["current_version"] == version
    assert _business_state(db, "cand-c-states") == before

    # 依赖尚未成功：请求级拒绝，不执行也不写回执。
    dep_op = _op("op-c-dep", candidate_id="cand-c-states", expected=version)
    dep_op["depends_on"] = ["op-does-not-exist"]
    _assert_error(_post(client, epoch, dep_op), 400, "invalid_request")
    assert db._conn.execute(
        "SELECT 1 FROM sync_operation_receipts WHERE op_id='op-c-dep'"
    ).fetchone() is None

    assert _result(_post(client, epoch, _op(
        "op-c-states-accept", candidate_id="cand-c-states",
        expected=version,
    )))[0]["state"] == "applied"
    fresh = current_entity_version(db, "candidate", "cand-c-states")

    [ended] = _result(_post(client, epoch, _op(
        "op-c-ended", candidate_id="cand-c-states", expected=fresh,
        decision="reject",
    )))
    assert ended["state"] == "conflict" and ended["receipt"] is None
    assert ended["error"]["code"] == "version_conflict"
    assert ended["error"]["current_state"] == "accepted"
    assert _candidate(db, "cand-c-states")["status"] == "approved"
    assert _get(client, "op-c-ended", epoch).json() == ended


@pytest.mark.parametrize("decision", ["accept", "reject", "needs_clarification"])
def test_candidate_rejects_a_foreign_source_owner(status_api, decision):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    candidate_id = f"cand-c-foreign-{decision}"
    seed = _seed_candidate(
        client, db, candidate_id=candidate_id,
        diary_date={"accept": "2026-12-22", "reject": "2026-12-23",
                    "needs_clarification": "2026-12-24"}[decision],
    )
    with db.transaction():
        db._conn.execute(
            "UPDATE diaries SET owner_id='other' WHERE id=?", (seed["diary"]["id"],)
        )
    before = _business_state(db, candidate_id)
    [blocked] = _result(_post(client, epoch, _op(
        f"op-c-foreign-{decision}", candidate_id=candidate_id,
        expected=seed["candidate"]["entity_version"], decision=decision,
    )))
    assert blocked["state"] == "rejected" and blocked["receipt"] is None
    assert blocked["error"]["code"] == "invalid_request"
    assert _business_state(db, candidate_id) == before
    assert _get(client, f"op-c-foreign-{decision}", epoch).json() == blocked


@pytest.mark.parametrize("damage", ["missing_revision", "broken_evidence"])
def test_candidate_with_unprovable_source_is_rejected(status_api, damage):
    """悬空修订/损坏证据必须 fail-closed：三个动作都不按“无来源”放行。"""
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    candidate_id = f"cand-c-unprovable-{damage}"
    seed = _seed_candidate(
        client, db, candidate_id=candidate_id, diary_date="2026-12-25",
    )
    # 只在本测试连接制造悬空来源，业务验证期间恢复外键约束。
    assert not db._conn.in_transaction
    if damage == "missing_revision":
        db._conn.execute("PRAGMA foreign_keys=OFF")
    try:
        with db.transaction():
            if damage == "missing_revision":
                db._conn.execute(
                    "UPDATE candidates SET revision_id='rev-does-not-exist' WHERE id=?",
                    (candidate_id,),
                )
            else:
                db._conn.execute(
                    "UPDATE candidates SET evidence_json=? WHERE id=?",
                    ('{"not": "a list"}', candidate_id),
                )
    finally:
        db._conn.execute("PRAGMA foreign_keys=ON")
    assert db._conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    before = _business_state(db, candidate_id)
    for decision in ("accept", "reject", "needs_clarification"):
        [blocked] = _result(_post(client, epoch, _op(
            f"op-c-unprovable-{damage}-{decision}", candidate_id=candidate_id,
            expected=seed["candidate"]["entity_version"], decision=decision,
        )))
        assert blocked["state"] == "rejected" and blocked["receipt"] is None
        assert blocked["error"]["code"] == "invalid_request"
        assert _get(client, f"op-c-unprovable-{damage}-{decision}", epoch).json() == blocked
    assert _business_state(db, candidate_id) == before


@pytest.mark.parametrize("scope", ["all", "content_only"])
def test_purge_keeps_bodyless_proof_and_blocks_new_ops(status_api, scope):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_candidate(
        client, db, candidate_id="cand-c-purge", diary_date="2026-12-13",
        with_question=True,
    )
    candidate_id = "cand-c-purge"
    accept_op = _op(
        "op-c-purge-accept", candidate_id=candidate_id,
        expected=seed["candidate"]["entity_version"],
    )
    [accepted] = _result(_post(client, epoch, accept_op))

    response = client.post(f"/api/diaries/{seed['diary']['id']}/purge", json={
        "scope": scope, "confirm": True,
        "expected_version": _registry(db, "diary", seed["diary"]["id"])["entity_version"],
    })
    assert response.status_code == 200, response.text
    assert _candidate(db, candidate_id) is None, "purge 后候选正文行必须清除"

    status = _get(client, "op-c-purge-accept", epoch).json()
    _schema("OperationStatusResponse", status)
    assert status["state"] == "deleted"
    assert status["error"]["code"] == "entity_deleted"
    receipt = status["receipt"]
    _schema("OperationReceipt", receipt)
    assert receipt["applied"] is True and receipt["deleted"] is True
    assert receipt["result_version"] == accepted["receipt"]["result_version"]
    assert receipt["committed_seq"] == accepted["receipt"]["committed_seq"]
    assert receipt["request_hash"] == accepted["receipt"]["request_hash"]
    assert receipt["revision_id"] is None and receipt["run_id"] is None
    assert receipt["entity_ref"] == {"entity_type": "candidate", "entity_id": candidate_id}
    assert _result(_post(client, epoch, accept_op))[0] == status

    [blocked] = _result(_post(client, epoch, _op(
        "op-c-after-purge", candidate_id=candidate_id,
        expected=accepted["receipt"]["result_version"] + 1,
    )))
    assert blocked["state"] == "deleted" and blocked["receipt"] is None
    assert blocked["error"]["code"] == "entity_deleted"
    assert _get(client, "op-c-after-purge", epoch).json() == blocked
    assert db._conn.execute(
        "SELECT COUNT(*) FROM dataset_items"
    ).fetchone()[0] == 0


# —— 旧 HTTP 单条/批量等价与 0 存量 CAS —————————————————————


def test_old_single_batch_and_zero_version_keep_existing_contract(status_api):
    _app, client, db = status_api
    seed = _seed_candidate(
        client, db, candidate_id="cand-c-old-zero", diary_date="2026-12-14",
    )
    # 存量为 0：候选行存在但尚未登记同步版本（旧库升级形态）。
    with db.transaction():
        db._conn.execute(
            "DELETE FROM sync_entity_registry WHERE entity_type='candidate' AND entity_id=?",
            ("cand-c-old-zero",),
        )
    assert _candidate(db, "cand-c-old-zero")["entity_version"] == 0

    missing = client.post("/api/candidates/cand-c-old-zero/review", json={"action": "approve"})
    assert missing.status_code == 400, missing.text
    assert missing.json()["detail"]["code"] == "version_required"

    stale = client.post("/api/candidates/cand-c-old-zero/review", json={
        "action": "approve", "expected_entity_version": 9,
    })
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "version_conflict"

    ok = client.post("/api/candidates/cand-c-old-zero/review", json={
        "action": "approve", "expected_entity_version": 0,
    })
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "approved"
    assert _candidate(db, "cand-c-old-zero")["status"] == "approved"
    assert current_entity_version(db, "candidate", "cand-c-old-zero") >= 1

    # 非法 kind 的旧 HTTP correction：仍是 422 + 字符串 detail，不落半套写入。
    seed2 = _seed_candidate(
        client, db, candidate_id="cand-c-old-invalid", diary_date="2026-12-15",
    )
    bad = client.post("/api/candidates/cand-c-old-invalid/review", json={
        "action": "approve",
        "expected_entity_version": seed2["candidate"]["entity_version"],
        "payload": {"topic": "环境"},
    })
    assert bad.status_code == 422, bad.text
    assert isinstance(bad.json()["detail"], str)
    assert _candidate(db, "cand-c-old-invalid")["status"] == "proposed"
    assert db.get_question("correction-cand-c-old-invalid") is None

    # 批量审核：整批一个变化组，逐项版本与逐项 SAVEPOINT 保持。
    good = _seed_candidate(
        client, db, candidate_id="cand-c-batch-1", diary_date="2026-12-16",
    )
    bad_version = _seed_candidate(
        client, db, candidate_id="cand-c-batch-2", diary_date="2026-12-17",
    )
    since = _max_seq(db)
    response = client.post("/api/candidates/batch-review", json={
        "action": "approve",
        "candidate_ids": ["cand-c-batch-1", "cand-c-batch-2"],
        "items": [
            {"id": "cand-c-batch-1", "expected_entity_version": good["candidate"]["entity_version"]},
            {"id": "cand-c-batch-2", "expected_entity_version": bad_version["candidate"]["entity_version"] + 7},
        ],
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["approved"] == 1 and body["errors"] == 1
    assert {f["id"] for f in body["failed"]} == {"cand-c-batch-2"}
    assert _candidate(db, "cand-c-batch-1")["status"] == "approved"
    assert _candidate(db, "cand-c-batch-2")["status"] == "proposed"
    groups = _groups_since(db, since)
    assert len(groups) == 1, "整批必须落在同一个变化组"
    assert db._conn.execute(
        "SELECT COUNT(*) FROM review_events WHERE target_type='candidate'"
        " AND target_id='cand-c-batch-1' AND action='approved'"
    ).fetchone()[0] == 1
    assert db._conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE kind='memory_sync'"
    ).fetchone()[0] >= 1


# —— 追加保留证据、替换失效、旧回执叠加 ———————————————


def test_append_keeps_evidence_and_replace_invalidates_all_decisions(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    diary = db.insert_diary("2026-12-18", RAW)
    revision = db.create_revision(diary["id"], RAW, template_version="t")

    def seed(candidate_id: str) -> dict:
        start = RAW.index(QUOTE)
        db.insert_candidates(revision["id"], [{
            "id": candidate_id, "kind": "fact",
            "statement_type": "explicit_statement",
            "payload": {"statement": f"喜欢安静：{candidate_id}"},
            "evidence": [{"quote": QUOTE, "span": [start, start + len(QUOTE)]}],
            "review_status": "proposed",
        }])
        candidate = _candidate(db, candidate_id)
        assert candidate is not None
        return candidate

    # 先建立不同内容的候选，避免指纹去重，并让后续修订真实更新其来源。
    for decision in ("accept", "reject", "needs_clarification"):
        seed(f"cand-c-append-{decision}")
    seed("cand-c-replaced-new")

    accepted_id = "cand-c-append-initial"
    accepted = seed(accepted_id)
    accept_op = _op(
        "op-c-append-first", candidate_id=accepted_id,
        expected=accepted["entity_version"],
    )
    [accepted_result] = _result(_post(client, epoch, accept_op))
    assert accepted_result["state"] == "applied"

    # 追加原文：证据段仍是当前正文的一部分，旧回执不失效，新审核也可继续。
    db.create_revision(
        diary["id"], RAW + "\n晚饭后散步了一会儿。", template_version="t",
    )
    assert _get(client, "op-c-append-first", epoch).json() == accepted_result
    assert _result(_post(client, epoch, accept_op))[0] == accepted_result

    append_decisions = {}
    for decision in ("accept", "reject", "needs_clarification"):
        candidate_id = f"cand-c-append-{decision}"
        record = _candidate(db, candidate_id)
        assert record is not None
        op = _op(
            f"op-c-append-{decision}", candidate_id=candidate_id,
            expected=record["entity_version"], decision=decision,
        )
        [value] = _result(_post(client, epoch, op))
        assert value["state"] == "applied", (decision, value)
        append_decisions[decision] = (op, value)

    # 替换原文：旧证据不再当前 → 旧回执叠加 invalidated（保留原证明），
    # 三个动作的新写稳定拒绝且不复活条目/状态。
    db.create_revision(
        diary["id"], "替换后的合成正文：今天先整理了书桌。", template_version="t",
    )
    replaced_receipts = {
        "first_accept": (accept_op, accepted_result),
        **append_decisions,
    }
    for label, (op, original) in replaced_receipts.items():
        status = _get(client, op["op_id"], epoch).json()
        _schema("OperationStatusResponse", status)
        assert status["state"] == "invalidated", label
        assert status["error"]["code"] == "source_invalidated"
        assert status["receipt"]["applied"] is original["receipt"]["applied"]
        assert status["receipt"]["result_version"] == original["receipt"]["result_version"]
        assert status["receipt"]["committed_seq"] == original["receipt"]["committed_seq"]
        assert status["receipt"]["deleted"] is False
        assert _result(_post(client, epoch, op))[0] == status

    new_candidate = _candidate(db, "cand-c-replaced-new")
    assert new_candidate is not None
    before = _business_state(db, "cand-c-replaced-new")
    for decision in ("accept", "reject", "needs_clarification"):
        [blocked] = _result(_post(client, epoch, _op(
            f"op-c-replaced-{decision}", candidate_id="cand-c-replaced-new",
            expected=new_candidate["entity_version"], decision=decision,
        )))
        assert blocked["state"] == "invalidated" and blocked["receipt"] is None
        assert blocked["error"]["code"] == "source_invalidated"
    assert _business_state(db, "cand-c-replaced-new") == before
    assert db._conn.execute(
        "SELECT COUNT(*) FROM review_events WHERE target_id='cand-c-replaced-new'"
    ).fetchone()[0] == 0


# —— 故障回滚 ————————————————————————————————————


@pytest.mark.parametrize("fault", ["after_approve", "ops_receipt", "flush"])
def test_failures_roll_back_every_effect(status_api, monkeypatch, fault):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_candidate(
        client, db, candidate_id="cand-c-fault", diary_date="2026-12-19",
        with_question=True,
    )
    op = _op(
        f"op-c-fault-{fault}", candidate_id="cand-c-fault",
        expected=seed["candidate"]["entity_version"],
        reason="故障回滚", correction={"statement": "更正正文"},
    )
    before = _business_state(db, "cand-c-fault")
    image = _db_image(db)
    trigger = None

    def explode(*_args, **_kwargs):
        raise RuntimeError(MARKER)

    if fault == "after_approve":
        # 更正题目/答案、候选确认、条目、memory job 与导出资格都已写入之后失败。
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
        assert _business_state(db, "cand-c-fault") == before, (
            "候选/更正题目/答案/条目/job/审核事件/资格/日志必须整体回滚"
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
        recovered, candidate_id="cand-c-fault",
        version=current_entity_version(db, "candidate", "cand-c-fault"),
    )
    after = _business_state(db, "cand-c-fault")
    assert after["candidate_status"] == "approved"
    assert after["items"] == before["items"] + 1
    assert after["memory_jobs"] == before["memory_jobs"] + 1
    assert after["events"] == before["events"] + 1
    assert after["questions"] == before["questions"] + 1
    assert after["answers"] == before["answers"] + 1
    assert after["eligibility"] > before["eligibility"]


# —— 非空 personal 导出与撤回 —————————————————————


@pytest.fixture
def export_api(tmp_path, monkeypatch):
    """同步/审核/导出路由：真实 personal 导出，仍不创建 JobWorker 或模型。"""
    monkeypatch.delenv("PENSIEVE_MAINTENANCE", raising=False)
    app = create_app(
        db_path=tmp_path / "candidate-export.db",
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


@pytest.mark.parametrize("fault", ["receipt", "flush"])
def test_real_personal_export_survives_failed_accept_and_withdrawal(export_api, fault):
    """非空 personal 导出的真实回滚证明，及来源撤回后重放不能恢复下载。"""
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_candidate(
        client, db, candidate_id="cand-c-export", diary_date="2026-12-20",
    )
    accept_op = _op(
        "op-c-export-accept", candidate_id="cand-c-export",
        expected=seed["candidate"]["entity_version"],
    )
    [accepted] = _result(_post(client, epoch, accept_op))
    assert accepted["state"] == "applied"
    items = db.list_dataset_items()
    assert len(items) == 1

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
    assert row["payload"] == items[0]["payload"], "导出必须真的带上本次确认条目"

    # 故障 op 的目标先建好，保证对比快照之后只差这一笔业务写。
    fault_seed = _seed_candidate(
        client, db, candidate_id="cand-c-export-fault", diary_date="2026-12-21",
    )
    before = _db_image(db)
    trigger, trigger_name = (
        (RECEIPT_FAILURE_TRIGGER, "probe_op_receipt_failure")
        if fault == "receipt" else
        (FLUSH_FAILURE_TRIGGER, "probe_op_flush_failure")
    )
    fault_op = _op(
        "op-c-export-fault", candidate_id="cand-c-export-fault",
        expected=fault_seed["candidate"]["entity_version"],
    )
    db._conn.execute(trigger)
    try:
        _assert_error(_post(client, epoch, fault_op), 500, "internal_error")
        assert _db_image(db) == before, "已发布导出、日志和回执必须一起回滚"
        assert _candidate(db, "cand-c-export-fault")["status"] == "proposed"
        restored = client.get(url)
        assert restored.status_code == 200 and restored.content == original.content
    finally:
        db._conn.execute(f"DROP TRIGGER {trigger_name}")
        db._commit()

    [recovered] = _result(_post(client, epoch, fault_op))
    assert recovered["state"] == "applied"
    assert len(db.list_dataset_items()) == 2
    still = client.get(url)
    assert still.status_code == 200 and still.content == original.content

    # 来源撤回：真实条目 source_stale → 真实导出失效，下载不可恢复。
    response = client.post(f"/api/diaries/{seed['diary']['id']}/withdraw", json={
        "reason": "合成撤回",
        "expected_version": _registry(db, "diary", seed["diary"]["id"])["entity_version"],
    })
    assert response.status_code == 200, response.text
    assert db._conn.execute(
        "SELECT status FROM dataset_exports WHERE id=?", (export_id,)
    ).fetchone()["status"] == "invalidated"
    assert client.get(url).status_code == 410

    # 旧成功回执只叠加失效，不恢复下载、不重新执行。
    status = _get(client, accept_op["op_id"], epoch).json()
    _schema("OperationStatusResponse", status)
    assert status["state"] == "invalidated"
    assert status["error"]["code"] == "source_invalidated"
    assert status["receipt"] == accepted["receipt"]
    assert _result(_post(client, epoch, accept_op))[0] == status
    assert client.get(url).status_code == 410
    assert db._conn.execute("SELECT COUNT(*) FROM dataset_items").fetchone()[0] == 2


# —— 契约形状与唯一入口 —————————————————————————


def test_candidate_review_payload_shape_and_correction_binding():
    validator = Draft202012Validator({
        "$ref": "#/components/schemas/CandidateReviewPayload",
        "components": CONTRACT["components"],
    })

    def valid(value) -> bool:
        return validator.is_valid(value)

    assert valid({"decision": "accept", "reason": None})
    assert valid({"decision": "accept", "reason": "说明", "correction": None})
    assert valid({"decision": "accept", "reason": "说明",
                  "correction": {"statement": "更正"}})
    assert valid({"decision": "needs_clarification", "reason": None})
    assert valid({"decision": "reject", "reason": "x" * 500})
    # 冻结边界：reason 500 上限、correction 必须是 object|null、decision 枚举固定。
    assert not valid({"decision": "reject", "reason": "x" * 501})
    assert not valid({"decision": "approve", "reason": None})
    assert not valid({"decision": "accept", "reason": None, "correction": "更正"})
    assert not valid({"decision": "accept", "reason": ""})
    assert not valid({"decision": "accept", "reason": None, "extra": 1})

    base = {
        "contract_version": CONTRACT_VERSION, "epoch": "ep",
        "operations": [_op("op-c-schema", candidate_id="cand-1", expected=1)],
    }
    assert REQUEST_VALIDATOR.is_valid(base)
    assert not REQUEST_VALIDATOR.is_valid({
        "contract_version": CONTRACT_VERSION, "epoch": "ep",
        "operations": [{
            "op_id": "op-c-schema", "type": "candidate_review",
            "entity_id": "cand-1", "expected_version": 1,
            "client_entity_id": None, "diary_date": None,
            "diary_generation": None,
            "payload": {"decision": "accept"}, "depends_on": [],
        }],
    })


def test_domain_function_is_the_single_shared_entry():
    """旧路由与 ops 都通过 `dataset_service.review_candidate`，不各自复制业务。"""
    from server.plugins import review as review_plugin_module

    assert review_plugin_module.review_candidate_domain is review_candidate_domain
    assert service.review_candidate is review_candidate_domain
    # 领域函数只构造业务事实，不返回 HTTP 响应、不依赖请求对象。
    signature = inspect.signature(review_candidate_domain)
    assert list(signature.parameters) == [
        "database", "candidate_id", "decision", "expected_version",
        "note", "correction", "owner_id", "operation",
    ]
    assert service._execute_candidate_review.__code__.co_argcount == 5


@pytest.mark.parametrize("damage", ["missing_candidate", "foreign_owner", "missing_latest", "foreign_latest"])
def test_successful_candidate_receipt_requires_provable_current_source(status_api, damage):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    candidate_id = "cand-root-source"
    seed = _seed_candidate(client, db, candidate_id=candidate_id, diary_date="2026-12-26")
    op = _op("op-root-source-first", candidate_id=candidate_id,
             expected=seed["candidate"]["entity_version"], decision="needs_clarification")
    assert _result(_post(client, epoch, op))[0]["state"] == "applied"
    latest = None
    if damage == "foreign_latest":
        other = db.insert_diary("2026-12-27", RAW)
        latest = db.create_revision(other["id"], RAW, template_version="t")["id"]
    # 合成损坏不登记墓碑/失效，验证重放确实回查当前业务来源。
    with db.transaction():
        if damage == "missing_candidate":
            db._conn.execute("DELETE FROM candidates WHERE id=?", (candidate_id,))
        elif damage == "foreign_owner":
            db._conn.execute("UPDATE diaries SET owner_id='other' WHERE id=?", (seed["diary"]["id"],))
        else:
            db._conn.execute("UPDATE diaries SET latest_revision_id=? WHERE id=?", (latest, seed["diary"]["id"]))
    image = _db_image(db)
    _assert_error(_get(client, op["op_id"], epoch), 500, "internal_error")
    _assert_error(_post(client, epoch, op), 500, "internal_error")
    assert _db_image(db) == image
    before = _business_state(db, candidate_id)
    for decision in ("accept", "reject", "needs_clarification"):
        fresh = _op("op-root-source-"+decision, candidate_id=candidate_id,
                    expected=current_entity_version(db, "candidate", candidate_id), decision=decision)
        [blocked] = _result(_post(client, epoch, fresh))
        assert blocked["state"] == "rejected" and blocked["receipt"] is None
        assert blocked["error"]["code"] == "invalid_request"
        assert _get(client, fresh["op_id"], epoch).json() == blocked
    assert _business_state(db, candidate_id) == before


def test_candidate_review_preserves_moved_evidence_segment(status_api):
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    candidate_id = "cand-root-moved"
    seed = _seed_candidate(client, db, candidate_id=candidate_id, diary_date="2026-12-28")
    op = _op("op-root-moved-first", candidate_id=candidate_id,
             expected=seed["candidate"]["entity_version"], decision="needs_clarification")
    [applied] = _result(_post(client, epoch, op))
    db.create_revision(seed["diary"]["id"], "补记：早上喝了温水。\n"+RAW, template_version="t")
    candidate = _candidate(db, candidate_id)
    assert db.evidence_is_current(candidate["revision_id"], candidate["evidence"])
    assert _get(client, op["op_id"], epoch).json() == applied
    assert _result(_post(client, epoch, op)) == [applied]
    [accepted] = _result(_post(client, epoch, _op(
        "op-root-moved-accept", candidate_id=candidate_id,
        expected=current_entity_version(db, "candidate", candidate_id),
    )))
    assert accepted["state"] == "applied"
    assert _candidate(db, candidate_id)["status"] == "approved"
    assert len(db.list_dataset_items()) == 1
