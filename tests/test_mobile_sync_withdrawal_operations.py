"""T15 第 6 批：`item_revoke` 与 `diary_withdraw` 的真实写入口、回执与生命周期。

两类操作复用 `server/dataset_service.py` 的唯一领域函数 `revoke_item()` /
`withdraw_diary()`；专用旧路由 `/api/items/{id}/revoke`、通用
`/api/items/{id}/review` 的 revoke 分支与 `/api/diaries/{id}/withdraw` 也调用
同一实现。每个用例都走真实 `POST /api/mobile-sync/operations`，断言真实
`dataset_items` / `memory_index` / `memory_links` / `dataset_exports` /
`judgment_case_versions` / `judgment_answers` / `review_events` / `sync_changes`
与完整回执同事务。

生命周期与故障：撤回本身是真实业务写入；故障用已有触发器与 monkeypatch 落在
真实撤回副作用之后，用整库逻辑快照证明回滚。只用临时合成库与合成日记/案例，
不启动 writing worker、模型或外部服务。
"""

from __future__ import annotations

import io
import json
import zipfile
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from server.db import Database
from server.main import create_app
from server.memory.adapter import SQLiteMemoryAdapter, memory_sync_handler
from server.plugins.judgments import module as judgments_plugin
from server.plugins.export import module as export_plugin
from server.plugins.mobile_sync import module as mobile_sync_plugin
from server.plugins.review import module as review_plugin
from server.sync import service
from server.sync.journal import current_entity_version, dataset_eligibility_version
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
    _post,
    _registry,
    _result,
    _result_value,
    _schema,
)

ROOT = Path(__file__).resolve().parents[1]
RAW = "合成原文：我平时喜欢安静的工作环境，今天也按这个偏好安排了工位。"
QUOTE = "安静的工作环境"


@pytest.fixture
def withdraw_api(tmp_path, monkeypatch):
    """同步/审核/导出路由：真实 personal 导出，仍不创建 JobWorker 或模型。"""
    monkeypatch.delenv("PENSIEVE_MAINTENANCE", raising=False)
    app = create_app(
        db_path=tmp_path / "withdrawal-operations.db",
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


# —— 夹具：真实业务行（日记/修订/条目/候选/判断案例/记忆/导出）——————————


def _seed_diary(db, diary_date: str) -> dict:
    diary = db.insert_diary(diary_date, RAW)
    revision = db.create_revision(diary["id"], RAW, template_version="t")
    return {"diary": diary, "revision": revision}


def _seed_item(
    db,
    *,
    diary_id: str,
    revision_id: str,
    raw_text: str,
    quote: str,
    item_id: str,
    version: int = 1,
    status: str = "approved",
    owner_id: str = "pensieve",
    memory_eligible: bool = True,
    export_eligible: bool = True,
) -> dict:
    start = raw_text.index(quote)
    item = {
        "id": item_id,
        "logical_id": f"l-{item_id}",
        "item_version": version,
        "owner_id": owner_id,
        "kind": "preference",
        "payload": {"topic": "环境", "preferred": quote},
        "display_text": quote,
        "statement_type": "explicit_statement",
        "evidence": [{"quote": quote, "span": [start, start + len(quote)]}],
        "status": status,
        "source": {"diary_id": diary_id, "revision_id": revision_id},
        "content_hash": f"h-{item_id}",
        "memory_eligible": memory_eligible,
        "export_eligible": export_eligible,
    }
    db.upsert_dataset_item(item)
    stored = next(i for i in db.list_dataset_items() if i["id"] == item_id)
    assert stored["status"] == status
    return stored


def _sync_memory(db, item_id: str) -> SQLiteMemoryAdapter:
    """真实 memory_sync handler（生产 JobWorker 的同一函数），不启动 worker。"""
    adapter = SQLiteMemoryAdapter(db)
    memory_sync_handler(db, adapter)({"input_ref": item_id})
    assert adapter.reconcile(item_id, 1) is not None
    return adapter


def _create_export(client) -> dict:
    """真实非空 personal 导出（候选批次同一配方），返回下载地址与原始字节。"""
    created = client.post("/api/datasets/exports", json={
        "format": "personal-jsonl",
        "expected_version": client.get("/api/items").json()["dataset_version"],
    })
    assert created.status_code == 200, created.text
    export_id = created.json()["id"]
    files = created.json()["files"]
    name = next(name for name, content in files.items() if content)
    url = f"/api/datasets/exports/{export_id}?file={name}"
    original = client.get(url)
    assert original.status_code == 200
    assert original.content, "导出必须是真实非空文件，不能用空目录证明未变"
    return {"id": export_id, "url": url, "content": original.content}


def _create_judgment_export(client, case_id: str) -> dict:
    preview = client.post("/api/dataset-exports/preview", json={
        "filters": {"case_ids": [case_id], "task": None},
        "target_format": "agentjev", "partition_protocol": "judgment-groups/1",
    })
    assert preview.status_code == 200 and not preview.json()["exclusions"], preview.text
    created = client.post("/api/dataset-exports", json={
        "membership_hash": preview.json()["membership_hash"], "expected_eligibility_version": 1,
    })
    assert created.status_code == 200, created.text
    url = created.json()["manifest_ref"]
    response = client.get(url)
    assert response.status_code == 200, response.text
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        rows = [json.loads(line) for name in manifest["file_hashes"]
                for line in archive.read(name).splitlines()]
    assert len(rows) == 1, "必须验证真实非空判断训练行，不能只检查 zip 头"
    return {"id": created.json()["export_id"], "url": url, "content": response.content}


def _item_op(op_id: str, *, item_id: str, expected: int, reason: str | None = None,
             depends_on: list[str] | None = None) -> dict:
    return {
        "op_id": op_id,
        "type": "item_revoke",
        "entity_id": item_id,
        "expected_version": expected,
        "client_entity_id": None,
        "diary_date": None,
        "diary_generation": None,
        "payload": {"reason": reason},
        "depends_on": list(depends_on or []),
    }


def _diary_op(op_id: str, *, diary_id: str, expected: int, reason: str | None = None,
              depends_on: list[str] | None = None) -> dict:
    return {
        "op_id": op_id,
        "type": "diary_withdraw",
        "entity_id": diary_id,
        "expected_version": expected,
        "client_entity_id": None,
        "diary_date": None,
        "diary_generation": None,
        "payload": {"reason": reason},
        "depends_on": list(depends_on or []),
    }


def _max_seq(db) -> int:
    row = db._conn.execute("SELECT COALESCE(MAX(seq), 0) FROM sync_changes").fetchone()
    return int(row[0])


def _published_seq(db) -> int:
    row = db._conn.execute("SELECT published_seq FROM sync_metadata WHERE id=1").fetchone()
    return int(row[0]) if row else 0


def _assert_group_last_seq(db, *, entity_type: str, entity_id: str, committed_seq: int) -> None:
    """回执 seq 必须是本事务组真实末 seq，且声明组大小等于实际行数。"""
    sample = db._conn.execute(
        "SELECT group_id FROM sync_changes WHERE entity_type=? AND entity_id=?"
        " ORDER BY seq DESC LIMIT 1",
        (entity_type, entity_id),
    ).fetchone()
    assert sample is not None
    rows = db._conn.execute(
        "SELECT MAX(seq) AS seq, MIN(group_size) AS size, COUNT(*) AS rows"
        " FROM sync_changes WHERE group_id=?",
        (sample["group_id"],),
    ).fetchone()
    assert int(rows["seq"]) == int(committed_seq)
    assert int(rows["rows"]) == int(rows["size"])


def _assert_item_applied(result: dict, *, item_id: str, item_version: int,
                         applied: bool = True, committed_seq: int | None = None) -> dict:
    _schema("OperationResult", result)
    assert result["state"] == "applied" and result["error"] is None
    receipt = result["receipt"]
    _schema("OperationReceipt", receipt)
    assert receipt["applied"] is applied and receipt["deleted"] is False
    assert receipt["entity_ref"] == {"entity_type": "personal_item", "entity_id": item_id}
    assert receipt["result_version"] == item_version, "条目回执版本必须是真实 item_version"
    assert receipt["entity_generation"] == 1
    assert receipt["client_entity_id"] is None
    assert receipt["revision_id"] is None and receipt["run_id"] is None
    if committed_seq is not None:
        assert receipt["committed_seq"] == committed_seq
    return receipt


def _assert_diary_applied(result: dict, *, diary_id: str, entity_version: int,
                          entity_generation: int) -> dict:
    _schema("OperationResult", result)
    assert result["state"] == "applied" and result["error"] is None
    receipt = result["receipt"]
    _schema("OperationReceipt", receipt)
    assert receipt["applied"] is True and receipt["deleted"] is False
    assert receipt["entity_ref"] == {"entity_type": "diary", "entity_id": diary_id}
    assert receipt["result_version"] == entity_version, "日记回执版本必须是 outer entity_version"
    assert receipt["entity_generation"] == entity_generation
    assert receipt["client_entity_id"] is None
    assert receipt["revision_id"] is None and receipt["run_id"] is None
    return receipt


def _item_state(db, item_id: str) -> dict:
    item = next((i for i in db.list_dataset_items() if i["id"] == item_id), None)
    return {
        "status": item["status"] if item else None,
        "item_version": item["item_version"] if item else None,
        "memory_rows": db._conn.execute(
            "SELECT COUNT(*) FROM memory_index WHERE item_id=?", (item_id,)
        ).fetchone()[0],
        "links": db._conn.execute(
            "SELECT COUNT(*) FROM memory_links WHERE item_id=?", (item_id,)
        ).fetchone()[0],
        "events": db._conn.execute(
            "SELECT COUNT(*) FROM review_events WHERE target_type='item' AND target_id=?",
            (item_id,),
        ).fetchone()[0],
        "changes": db._conn.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE entity_type='personal_item' AND entity_id=?",
            (item_id,),
        ).fetchone()[0],
        "eligible": dataset_eligibility_version(db),
    }


def _diary_state(db, diary_id: str) -> dict:
    return {
        "withdrawn": db.is_withdrawn(diary_id),
        "version": current_entity_version(db, "diary", diary_id),
        "events": db._conn.execute(
            "SELECT COUNT(*) FROM review_events WHERE target_type='diary' AND target_id=?",
            (diary_id,),
        ).fetchone()[0],
        "changes": db._conn.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE entity_type='diary' AND entity_id=?",
            (diary_id,),
        ).fetchone()[0],
    }


# —— 正向：条目撤回的真实副作用 ————————————————————————————


def test_item_revoke_is_a_real_write_with_recall_export_and_journal(withdraw_api):
    _app, client, db = withdraw_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2026-12-01")
    item = _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-w-revoke",
    )
    adapter = _sync_memory(db, "item-w-revoke")
    assert [record.item_id for record in adapter.recall(QUOTE)] == ["item-w-revoke"]
    export = _create_export(client)
    before = _item_state(db, "item-w-revoke")

    op = _item_op("op-w-revoke", item_id="item-w-revoke",
                  expected=item["item_version"], reason="合成撤回")
    [applied] = _result(_post(client, epoch, op))

    seq = _max_seq(db)
    receipt = _assert_item_applied(
        applied, item_id="item-w-revoke", item_version=item["item_version"],
        committed_seq=seq,
    )
    _assert_group_last_seq(
        db, entity_type="personal_item", entity_id="item-w-revoke",
        committed_seq=receipt["committed_seq"],
    )

    after = _item_state(db, "item-w-revoke")
    assert after["status"] == "revoked"
    assert after["item_version"] == before["item_version"], "撤回不改 item_version"
    assert after["memory_rows"] == 0 and after["links"] == 0, "撤回必须同时清记忆索引/映射"
    assert adapter.recall(QUOTE) == [], "撤回后不得再被召回"
    assert after["events"] == before["events"] + 1
    assert after["changes"] == before["changes"] + 1
    assert after["eligible"] > before["eligible"], "撤回必须推进导出资格版本"
    assert _registry(db, "personal_item", "item-w-revoke")["lifecycle"] == "revoked"
    event = db._conn.execute(
        "SELECT action FROM review_events WHERE target_type='item' AND target_id=?"
        " ORDER BY rowid DESC LIMIT 1",
        ("item-w-revoke",),
    ).fetchone()
    assert event["action"] == "revoked"
    assert db._conn.execute(
        "SELECT status FROM dataset_exports WHERE id=?", (export["id"],)
    ).fetchone()["status"] == "invalidated"
    assert client.get(export["url"]).status_code == 410, "撤回后旧导出不得继续下载"

    # GET 与同键重放保留原提交证明；目标 revoked 是本操作目的，不叠加来源失效。
    status = _get(client, "op-w-revoke", epoch).json()
    _schema("OperationStatusResponse", status)
    assert status["state"] == "applied" and status["error"] is None
    assert status["receipt"] == receipt
    assert _result(_post(client, epoch, op))[0] == applied

    # 收紧资格：来源已失效（source_stale）的条目仍可撤回，不被“来源必须当前”挡住。
    stale = _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-w-stale", status="source_stale",
    )
    [stale_revoked] = _result(_post(client, epoch, _item_op(
        "op-w-revoke-stale", item_id="item-w-stale",
        expected=stale["item_version"],
    )))
    assert stale_revoked["state"] == "applied"
    assert next(i for i in db.list_dataset_items()
                if i["id"] == "item-w-stale")["status"] == "revoked"


# —— 正向：日记撤回的真实级联（个人 + 判断 + 导出）—————————————


def test_diary_withdraw_cascades_personal_and_judgment_sources(withdraw_api):
    _app, client, db = withdraw_api
    epoch = _metadata(db)["epoch"]
    case_seed = _seed_case(db, case_id="case-w-withdraw", diary_date="2026-12-02")
    diary_id = case_seed["diary_id"]
    revision = db.get_revision(db.list_revisions(diary_id)[-1]["id"])
    _seed_item(
        db, diary_id=diary_id, revision_id=revision["id"],
        raw_text=revision["raw_text"], quote="散步", item_id="item-w-diary",
    )
    adapter = _sync_memory(db, "item-w-diary")
    assert [record.item_id for record in adapter.recall("散步")] == ["item-w-diary"]
    db.insert_candidates(revision["id"], [{
        "id": "cand-w-diary",
        "kind": "preference",
        "statement_type": "explicit_statement",
        "payload": {"topic": "休息", "preferred": "散步"},
        "evidence": [{"quote": "散步", "span": [revision["raw_text"].index("散步"),
                                                 revision["raw_text"].index("散步") + 2]}],
        "review_status": "proposed",
    }])
    # 真实判断作答：写入 typed answer，撤回后必须被级联失效。
    [answered] = _result(_post(client, epoch, _answer_op(
        "op-w-diary-answer", case_id="case-w-withdraw", expected=1,
        action="select", option_id="walk",
    )))
    assert answered["state"] == "applied"
    # 原拒绝回执：撤回后必须仍是原拒绝，不升级成失效/成功。
    [rejected] = _result(_post(client, epoch, _answer_op(
        "op-w-diary-rejected", case_id="case-w-withdraw", expected=99,
        action="select", option_id="walk",
    )))
    assert rejected["state"] == "conflict" and rejected["receipt"] is None
    export = _create_export(client)
    before = _diary_state(db, diary_id)
    item_before = _item_state(db, "item-w-diary")

    op = _diary_op("op-w-withdraw", diary_id=diary_id,
                   expected=before["version"], reason="合成来源撤回")
    [applied] = _result(_post(client, epoch, op))
    seq = _max_seq(db)

    generation = int(_registry(db, "diary", diary_id)["diary_generation"])
    receipt = _assert_diary_applied(
        applied, diary_id=diary_id, entity_version=before["version"] + 1,
        entity_generation=generation,
    )
    assert receipt["committed_seq"] == seq, "撤回组的真实末 seq 必须等于回执证明"
    assert generation == 1, "合成日记位于首个日期代数"

    after = _diary_state(db, diary_id)
    assert after["withdrawn"] is True
    assert after["version"] == before["version"] + 1
    assert after["events"] == before["events"] + 1
    assert after["changes"] == before["changes"] + 1
    assert db._conn.execute(
        "SELECT lifecycle FROM sync_changes WHERE entity_type='diary' AND entity_id=?"
        " ORDER BY seq DESC LIMIT 1", (diary_id,)
    ).fetchone()["lifecycle"] == "withdrawn"

    # 个人来源：条目 source_stale、记忆退出召回、导出失效。
    item_after = _item_state(db, "item-w-diary")
    assert item_after["status"] == "source_stale"
    assert item_after["item_version"] == item_before["item_version"]
    assert item_after["memory_rows"] == 0
    assert adapter.recall("散步") == [], "来源撤回后个人条目不得再被召回"
    assert db._conn.execute(
        "SELECT status FROM dataset_exports WHERE id=?", (export["id"],)
    ).fetchone()["status"] == "invalidated"
    assert client.get(export["url"]).status_code == 410

    # 判断来源：案例 source_state=stale、registry invalidated，typed answer 也失效。
    stored = db._conn.execute(
        "SELECT source_state FROM judgment_case_versions WHERE case_id=?"
        " ORDER BY case_version DESC LIMIT 1", ("case-w-withdraw",)
    ).fetchone()
    assert stored["source_state"] == "stale"
    assert _registry(db, "judgment_case", "case-w-withdraw")["lifecycle"] == "invalidated"
    answer = db._conn.execute(
        "SELECT id FROM judgment_answers WHERE case_id=?", ("case-w-withdraw",)
    ).fetchone()
    assert answer is not None, "真实 judgment_answer 必须产生 typed answer 行"
    assert _registry(db, "judgment_answer", answer["id"])["lifecycle"] == "invalidated"
    candidate = next(c for c in db.list_candidates() if c["id"] == "cand-w-diary")
    assert candidate["status"] == "source_stale"

    # 撤回日记后：本 op 成功；旧成功回执被叠加失效但不复活任何内容；
    # 已写入的判断作答同样拒绝新写（来源失效），不重新授权。
    status = _get(client, "op-w-withdraw", epoch).json()
    _schema("OperationStatusResponse", status)
    assert status["state"] == "applied" and status["receipt"] == receipt
    answer_status = _get(client, "op-w-diary-answer", epoch).json()
    assert answer_status["state"] == "invalidated"
    assert answer_status["error"]["code"] == "source_invalidated"
    assert answer_status["receipt"] == answered["receipt"]
    rejected_status = _get(client, "op-w-diary-rejected", epoch).json()
    assert rejected_status == rejected, "原拒绝不因目标后来失效而升级"
    assert _result(_post(client, epoch, _diary_op(
        "op-w-after-withdraw", diary_id=diary_id,
        expected=after["version"],
    )))[0]["state"] == "applied", "日记重复撤回沿用旧领域真实写入"
    [blocked] = _result(_post(client, epoch, _answer_op(
        "op-w-diary-answer-2", case_id="case-w-withdraw", expected=2,
        action="select", option_id="walk",
    )))
    assert blocked["state"] in {"invalidated", "conflict", "rejected"}
    assert blocked["receipt"] is None


# —— 重放、重启、同键异文 ——————————————————————————————


@pytest.mark.parametrize("kind", ["item", "diary"])
def test_same_key_replay_restart_and_different_body(withdraw_api, kind):
    _app, client, db = withdraw_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2026-12-03" if kind == "item" else "2026-12-04")
    item = _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id=f"item-w-replay-{kind}",
    )
    if kind == "item":
        op = _item_op("op-w-replay-item", item_id="item-w-replay-item",
                      expected=item["item_version"], reason="重放")
    else:
        op = _diary_op("op-w-replay-diary", diary_id=seed["diary"]["id"],
                       expected=current_entity_version(db, "diary", seed["diary"]["id"]),
                       reason="重放")
    [applied] = _result(_post(client, epoch, op))

    restarted = Database(db.path)
    try:
        body = {"contract_version": CONTRACT_VERSION, "epoch": epoch, "operations": [op]}
        [replayed] = _result_value(service.submit_operation(restarted, body=body))
        assert replayed == applied, "重启后同一 op 必须返回同一存储回执"
        assert restarted._conn.execute(
            "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id=?", (op["op_id"],)
        ).fetchone()[0] == 1
        if kind == "item":
            assert next(i for i in db.list_dataset_items()
                        if i["id"] == "item-w-replay-item")["status"] == "revoked"
        else:
            assert db.is_withdrawn(seed["diary"]["id"]) is True

        # 同键异文：operation_key_reused，原行不变、业务不变、不写第二行。
        reused = {**op, "payload": {"reason": "不同内容"}}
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
        assert _result(_post(client, epoch, op))[0] == applied
    finally:
        restarted.close()


# —— 不同键：条目 applied=false 真实证明；日记沿用旧写入 —————————————


def test_new_key_on_already_revoked_item_is_a_real_noop_proof(withdraw_api):
    _app, client, db = withdraw_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2026-12-05")
    item = _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-w-noop",
    )
    [first] = _result(_post(client, epoch, _item_op(
        "op-w-noop-1", item_id="item-w-noop", expected=item["item_version"],
    )))
    assert first["receipt"]["applied"] is True
    before_image = _db_image(db)
    published = _published_seq(db)

    # 目标已是 revoked：先核正版本，再稳定返回 applied=false（没有新 journal）。
    [second] = _result(_post(client, epoch, _item_op(
        "op-w-noop-2", item_id="item-w-noop", expected=item["item_version"],
        reason="另一台设备重试",
    )))
    receipt = _assert_item_applied(
        second, item_id="item-w-noop", item_version=item["item_version"],
        applied=False, committed_seq=published,
    )
    assert receipt["committed_seq"] == published
    after_image = _db_image(db)
    assert after_image["dataset_items"] == before_image["dataset_items"]
    assert after_image["sync_changes"] == before_image["sync_changes"]
    assert after_image["review_events"] == before_image["review_events"]
    assert after_image["sync_operation_receipts"] != before_image["sync_operation_receipts"]
    assert _get(client, "op-w-noop-2", epoch).json()["receipt"] == receipt

    # 版本不对的新 op 必须被拒，而不是顺手返回 applied=false。
    [stale] = _result(_post(client, epoch, _item_op(
        "op-w-noop-3", item_id="item-w-noop", expected=item["item_version"] + 5,
    )))
    assert stale["state"] == "conflict" and stale["receipt"] is None
    assert stale["error"]["code"] == "version_conflict"
    assert stale["error"]["current_version"] == item["item_version"]


def test_new_key_repeats_diary_withdraw_with_the_legacy_write(withdraw_api):
    _app, client, db = withdraw_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2026-12-06")
    diary_id = seed["diary"]["id"]
    expected = current_entity_version(db, "diary", diary_id)
    [first] = _result(_post(client, epoch, _diary_op(
        "op-w-diary-repeat-1", diary_id=diary_id, expected=expected,
    )))
    version = first["receipt"]["result_version"]
    seq_before = _max_seq(db)
    changes_before = _diary_state(db, diary_id)["changes"]

    [second] = _result(_post(client, epoch, _diary_op(
        "op-w-diary-repeat-2", diary_id=diary_id, expected=version,
        reason="重复撤回",
    )))
    receipt = _assert_diary_applied(
        second, diary_id=diary_id, entity_version=version + 1,
        entity_generation=1,
    )
    assert receipt["applied"] is True, "日记重复撤回沿用旧领域真实写入，不伪装 no-op"
    assert receipt["committed_seq"] > seq_before
    assert _diary_state(db, diary_id)["changes"] == changes_before + 1


# —— 稳定拒绝：缺目标 / 0 / 版本冲突 ——————————————————————


def test_missing_zero_and_version_conflicts_are_stable(withdraw_api):
    _app, client, db = withdraw_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2026-12-07")
    item = _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-w-fence",
    )
    diary_id = seed["diary"]["id"]
    before = _db_image(db)

    # ops 的 0 是“目标尚不存在”：不能拿来撤回已有目标（请求本身合法）。
    [zero_item] = _result(_post(client, epoch, _item_op(
        "op-w-zero-item", item_id=None, expected=0,
    )))
    assert zero_item["state"] == "rejected" and zero_item["receipt"] is None
    assert zero_item["error"]["code"] == "invalid_request"
    [zero_diary] = _result(_post(client, epoch, _diary_op(
        "op-w-zero-diary", diary_id=None, expected=0,
    )))
    assert zero_diary["error"]["code"] == "invalid_request"

    # 缺目标：条目与日记都稳定拒绝且不写业务。
    [missing_item] = _result(_post(client, epoch, _item_op(
        "op-w-missing-item", item_id="item-does-not-exist", expected=1,
    )))
    assert missing_item["error"]["code"] == "invalid_request"
    [missing_diary] = _result(_post(client, epoch, _diary_op(
        "op-w-missing-diary", diary_id="diary-does-not-exist", expected=1,
    )))
    assert missing_diary["error"]["code"] == "invalid_request"

    # 陈旧版本：报真实当前版本；条目用 item_version，日记用 outer entity_version。
    [stale_item] = _result(_post(client, epoch, _item_op(
        "op-w-stale-item", item_id="item-w-fence", expected=item["item_version"] + 3,
    )))
    assert stale_item["state"] == "conflict"
    assert stale_item["error"]["current_version"] == item["item_version"]
    diary_version = current_entity_version(db, "diary", diary_id)
    [stale_diary] = _result(_post(client, epoch, _diary_op(
        "op-w-stale-diary", diary_id=diary_id, expected=diary_version + 3,
    )))
    assert stale_diary["state"] == "conflict"
    assert stale_diary["error"]["current_version"] == diary_version

    # 拒绝结果可以被同键重放，且四个拒绝都没有触碰业务行。
    assert _get(client, "op-w-stale-diary", epoch).json() == stale_diary
    image = _db_image(db)
    for table in ("dataset_items", "diaries", "memory_index", "review_events", "sync_changes"):
        assert image[table] == before[table], f"拒绝不得写 {table}"
    assert next(i for i in db.list_dataset_items()
                if i["id"] == "item-w-fence")["status"] == "approved"
    assert db.is_withdrawn(diary_id) is False


# —— owner 与墓碑 ————————————————————————————————————


def test_owner_and_tombstone_are_fail_closed(withdraw_api):
    _app, client, db = withdraw_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2026-12-08")
    item = _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-w-owner",
    )
    diary_id = seed["diary"]["id"]
    # 真实业务行归属改成他人：不能撤回，也不更新 registry。
    with db.transaction():
        db._conn.execute("UPDATE dataset_items SET owner_id='other' WHERE id=?",
                         ("item-w-owner",))
        db._conn.execute("UPDATE diaries SET owner_id='other' WHERE id=?", (diary_id,))
    [foreign_item] = _result(_post(client, epoch, _item_op(
        "op-w-foreign-item", item_id="item-w-owner", expected=item["item_version"],
    )))
    assert foreign_item["state"] == "rejected" and foreign_item["receipt"] is None
    assert foreign_item["error"]["code"] == "invalid_request"
    [foreign_diary] = _result(_post(client, epoch, _diary_op(
        "op-w-foreign-diary", diary_id=diary_id,
        expected=current_entity_version(db, "diary", diary_id),
    )))
    assert foreign_diary["error"]["code"] == "invalid_request"
    assert next(i for i in db.list_dataset_items()
                if i["id"] == "item-w-owner")["status"] == "approved"
    assert db.is_withdrawn(diary_id) is False
    with db.transaction():
        db._conn.execute("UPDATE dataset_items SET owner_id='pensieve' WHERE id=?",
                         ("item-w-owner",))
        db._conn.execute("UPDATE diaries SET owner_id='pensieve' WHERE id=?", (diary_id,))

    # 真实撤回后 purge：回执保留无正文删除证明，新 op 是 entity_deleted。
    [revoked] = _result(_post(client, epoch, _item_op(
        "op-w-tombstone", item_id="item-w-owner", expected=item["item_version"],
    )))
    purge = client.post(f"/api/diaries/{diary_id}/purge", json={
        "scope": "all", "confirm": True,
        "expected_version": current_entity_version(db, "diary", diary_id),
    })
    assert purge.status_code == 200, purge.text
    status = _get(client, "op-w-tombstone", epoch).json()
    _schema("OperationStatusResponse", status)
    assert status["state"] == "deleted"
    assert status["error"]["code"] == "entity_deleted"
    receipt = status["receipt"]
    _schema("OperationReceipt", receipt)
    assert receipt["applied"] is True and receipt["deleted"] is True
    assert receipt["result_version"] == revoked["receipt"]["result_version"]
    assert receipt["committed_seq"] == revoked["receipt"]["committed_seq"]
    assert receipt["request_hash"] == revoked["receipt"]["request_hash"]
    assert _result(_post(client, epoch, _item_op(
        "op-w-after-purge", item_id="item-w-owner", expected=item["item_version"],
    )))[0]["error"]["code"] == "entity_deleted"
    assert db._conn.execute("SELECT COUNT(*) FROM dataset_items").fetchone()[0] == 0


# —— 依赖与撤下 feature ——————————————————————————————


def test_dependencies_and_feature_withdrawal(withdraw_api, monkeypatch):
    _app, client, db = withdraw_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2026-12-09")
    first = _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-w-dep-1",
    )
    second = _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-w-dep-2", version=2,
    )
    [applied] = _result(_post(client, epoch, _item_op(
        "op-w-dep-1", item_id="item-w-dep-1", expected=first["item_version"],
    )))
    assert applied["state"] == "applied"

    # 未知依赖：请求级拒绝，不执行、不写本 op 回执。
    response = _post(client, epoch, _item_op(
        "op-w-dep-unknown", item_id="item-w-dep-2", expected=second["item_version"],
        depends_on=["op-w-dep-unknown-parent"],
    ))
    _assert_error(response, 400, "invalid_request")
    assert db._conn.execute(
        "SELECT 1 FROM sync_operation_receipts WHERE op_id='op-w-dep-unknown'"
    ).fetchone() is None

    # 已成功撤回作为依赖：满足。
    [dep_applied] = _result(_post(client, epoch, _item_op(
        "op-w-dep-2", item_id="item-w-dep-2", expected=second["item_version"],
        depends_on=["op-w-dep-1"],
    )))
    assert dep_applied["state"] == "applied"

    # 撤下 feature：已知回执重放与 GET 仍可用，新 op 请求级拒绝。
    monkeypatch.setattr(service, "FEATURES", ("save_draft",))
    assert _get(client, "op-w-dep-2", epoch).json()["receipt"] == dep_applied["receipt"]
    assert _result(_post(client, epoch, _item_op(
        "op-w-dep-2", item_id="item-w-dep-2", expected=second["item_version"],
        depends_on=["op-w-dep-1"],
    )))[0] == dep_applied
    blocked = _post(client, epoch, _item_op(
        "op-w-feature-off", item_id="item-w-dep-1", expected=first["item_version"],
    ))
    _assert_error(blocked, 400, "invalid_request")
    assert db._conn.execute(
        "SELECT 1 FROM sync_operation_receipts WHERE op_id='op-w-feature-off'"
    ).fetchone() is None


# —— 两连接并发 ————————————————————————————————————


def test_two_connections_submit_the_same_revoke_only_once(withdraw_api):
    _app, client, db = withdraw_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2026-12-10")
    item = _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-w-race",
    )
    item_changes = _item_state(db, "item-w-race")["changes"]
    op = _item_op("op-w-race", item_id="item-w-race",
                  expected=item["item_version"], reason="并发撤回")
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
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id='op-w-race'"
        ).fetchone()[0] == 1
        assert _item_state(db, "item-w-race")["changes"] == item_changes + 1, (
            "同 op 竞争只能登记一次撤回变化"
        )
        assert next(i for i in db.list_dataset_items()
                    if i["id"] == "item-w-race")["status"] == "revoked"
    finally:
        other.close()


# —— 故障：真实撤回副作用之后整库回滚，重试后确实失效 ————————————————


@pytest.mark.parametrize("fault", ["domain", "receipt", "flush"])
def test_item_revoke_failures_roll_back_every_effect(withdraw_api, monkeypatch, fault):
    _app, client, db = withdraw_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2026-12-11")
    item = _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-w-fault",
    )
    adapter = _sync_memory(db, "item-w-fault")
    export = _create_export(client)
    op = _item_op("op-w-fault", item_id="item-w-fault",
                  expected=item["item_version"], reason="故障回滚")
    before = _item_state(db, "item-w-fault")
    image = _db_image(db)
    trigger = None

    def explode(*_args, **_kwargs):
        raise RuntimeError(MARKER)

    if fault == "domain":
        # 状态/记忆/导出/日志都已写入之后失败（log_review 在领域末尾）。
        monkeypatch.setattr("server.dataset_service.log_review", explode)
    elif fault == "receipt":
        trigger = RECEIPT_FAILURE_TRIGGER
        db._conn.execute(trigger)
    else:
        trigger = FLUSH_FAILURE_TRIGGER
        db._conn.execute(trigger)
    try:
        _assert_error(_post(client, epoch, op), 500, "internal_error")
        assert _item_state(db, "item-w-fault") == before, (
            "条目状态/记忆/导出/审核事件/资格/日志/回执必须整体回滚"
        )
        assert _db_image(db) == image
        # 回滚后原召回与资格、非空导出下载仍然有效。
        assert [record.item_id for record in adapter.recall(QUOTE)] == ["item-w-fault"]
        assert dataset_eligibility_version(db) == before["eligible"]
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
    _assert_item_applied(recovered, item_id="item-w-fault",
                         item_version=item["item_version"])
    after = _item_state(db, "item-w-fault")
    assert after["status"] == "revoked"
    assert after["memory_rows"] == 0
    assert adapter.recall(QUOTE) == [], "重试成功后旧条目不得再被召回"
    assert client.get(export["url"]).status_code == 410, "重试成功后旧导出必须失效"


@pytest.mark.parametrize("fault", ["domain", "receipt", "flush"])
def test_diary_withdraw_failures_roll_back_the_cascade(withdraw_api, monkeypatch, fault):
    _app, client, db = withdraw_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-root-cascade-fault", diary_date="2026-12-12")
    diary_id = seed["diary_id"]
    revision = db.get_revision(db.list_revisions(diary_id)[-1]["id"])
    [answered] = _result(_post(client, epoch, _answer_op(
        "op-root-cascade-answer", case_id=seed["case_id"], expected=1,
        action="select", option_id="walk",
    )))
    assert answered["state"] == "applied"
    [reviewed] = _result(_post(client, epoch, _review_op(
        "op-root-cascade-review", case_id=seed["case_id"],
        expected=answered["receipt"]["result_version"], training=True,
    )))
    assert reviewed["state"] == "applied"
    judgment_export = _create_judgment_export(client, seed["case_id"])
    item = _seed_item(
        db, diary_id=diary_id, revision_id=revision["id"],
        raw_text=revision["raw_text"], quote="散步", item_id="item-w-diary-fault",
    )
    adapter = _sync_memory(db, "item-w-diary-fault")
    export = _create_export(client)
    before = _diary_state(db, diary_id)
    item_before = _item_state(db, "item-w-diary-fault")
    image = _db_image(db)
    op = _diary_op("op-w-diary-fault", diary_id=diary_id,
                   expected=before["version"], reason="故障回滚")
    trigger = None

    def explode(*_args, **_kwargs):
        raise RuntimeError(MARKER)

    if fault == "domain":
        monkeypatch.setattr("server.dataset_service.log_review", explode)
    elif fault == "receipt":
        trigger = RECEIPT_FAILURE_TRIGGER
        db._conn.execute(trigger)
    else:
        trigger = FLUSH_FAILURE_TRIGGER
        db._conn.execute(trigger)
    try:
        _assert_error(_post(client, epoch, op), 500, "internal_error")
        assert _diary_state(db, diary_id) == before
        assert _item_state(db, "item-w-diary-fault") == item_before
        assert _db_image(db) == image, "条目/候选/导出/记忆/日志/回执必须一起回滚"
        still = client.get(export["url"])
        assert still.status_code == 200 and still.content == export["content"]
        assert dataset_eligibility_version(db) == item_before["eligible"]
        assert [record.item_id for record in adapter.recall("散步")] == ["item-w-diary-fault"]
        still_judgment = client.get(judgment_export["url"])
        assert still_judgment.status_code == 200 and still_judgment.content == judgment_export["content"]
        assert _get(client, "op-root-cascade-answer", epoch).json() == answered
        assert _get(client, "op-root-cascade-review", epoch).json() == reviewed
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
    _assert_diary_applied(
        recovered, diary_id=diary_id, entity_version=before["version"] + 1,
        entity_generation=1,
    )
    assert db.is_withdrawn(diary_id) is True
    assert next(i for i in db.list_dataset_items()
                if i["id"] == "item-w-diary-fault")["status"] == "source_stale"
    assert adapter.recall(QUOTE) == [], "来源撤回成功后条目不得再被召回"
    assert client.get(export["url"]).status_code == 410
    assert item["item_version"] == item_before["item_version"]
    assert client.get(judgment_export["url"]).status_code == 409
    assert _get(client, "op-root-cascade-answer", epoch).json()["state"] == "invalidated"
    assert _get(client, "op-root-cascade-review", epoch).json()["state"] == "invalidated"


# —— 旧 HTTP 入口与共享领域等价 ————————————————————————————


def test_old_item_revoke_entries_share_the_domain(withdraw_api):
    app, client, db = withdraw_api
    seed = _seed_diary(db, "2026-12-13")
    first = _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-w-old-1",
    )
    second = _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-w-old-2", version=2,
    )
    # 生产 wiring：writing 插件会把同库 SQLite adapter 挂到 app.state。
    app.state.memory_adapter = SQLiteMemoryAdapter(db)

    missing = client.post("/api/items/item-w-old-1/revoke", json={})
    assert missing.status_code == 400, missing.text
    assert missing.json()["detail"]["code"] == "version_required"
    stale = client.post("/api/items/item-w-old-1/revoke",
                        json={"expected_item_version": 99})
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "version_conflict"

    ok = client.post("/api/items/item-w-old-1/revoke",
                     json={"reason": "旧路由", "expected_item_version": first["item_version"]})
    assert ok.status_code == 200, ok.text
    assert ok.json() == {"ok": True, "status": "revoked"}
    assert next(i for i in db.list_dataset_items()
                if i["id"] == "item-w-old-1")["status"] == "revoked"
    # 专用旧路由的既有幂等：已撤回时重复撤回不带版本也成功。
    again = client.post("/api/items/item-w-old-1/revoke", json={})
    assert again.status_code == 200, again.text

    # 通用 review 的 revoke 分支共用领域，但版本围栏对已撤回条目同样生效。
    no_version = client.post("/api/items/item-w-old-1/review", json={"action": "revoke"})
    assert no_version.status_code == 400, no_version.text
    reviewed = client.post("/api/items/item-w-old-2/review", json={
        "action": "revoke", "expected_item_version": second["item_version"],
    })
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["status"] == "revoked"
    assert next(i for i in db.list_dataset_items()
                if i["id"] == "item-w-old-2")["status"] == "revoked"
    unknown = client.post("/api/items/item-w-old-2/review",
                          json={"action": "explode",
                                "expected_item_version": second["item_version"]})
    assert unknown.status_code == 400
    assert client.post("/api/items/item-missing/revoke", json={}).status_code == 404


def test_old_diary_withdraw_entry_shares_the_domain(withdraw_api):
    _app, client, db = withdraw_api
    seed = _seed_diary(db, "2026-12-14")
    diary_id = seed["diary"]["id"]
    version = current_entity_version(db, "diary", diary_id)
    missing = client.post(f"/api/diaries/{diary_id}/withdraw", json={})
    assert missing.status_code == 400, missing.text
    assert missing.json()["detail"]["code"] == "version_required"
    stale = client.post(f"/api/diaries/{diary_id}/withdraw",
                        json={"expected_version": version + 5})
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "version_conflict"
    assert db.is_withdrawn(diary_id) is False

    ok = client.post(f"/api/diaries/{diary_id}/withdraw",
                     json={"reason": "旧路由撤回", "expected_version": version})
    assert ok.status_code == 200, ok.text
    assert ok.json()["ok"] is True and ok.json()["diary_id"] == diary_id
    assert db.is_withdrawn(diary_id) is True
    assert ok.json()["affected_items"] == 0
    assert client.post("/api/diaries/diary-missing/withdraw",
                       json={"expected_version": 1}).status_code == 404


# —— 契约：payload 未新增形状，公告集合同步 ————————————————


def test_withdraw_payload_and_feature_announcement():
    validator = Draft202012Validator({
        "$ref": "#/components/schemas/WithdrawPayload",
        "components": CONTRACT["components"],
    })
    validator.validate({"reason": None})
    validator.validate({"reason": "原因"})
    assert not validator.is_valid({}), "reason 是既有必填可空字段，不能凭空放宽"
    assert not validator.is_valid({"reason": "x" * 501})
    assert not validator.is_valid({"reason": "x", "extra": 1})
    # 两类型复用同一 payload：机器契约没有新增 wire 形状。
    binding = {}
    for clause in CONTRACT["components"]["schemas"]["Operation"]["allOf"]:
        payload_ref = (
            clause.get("then", {}).get("properties", {})
            .get("payload", {}).get("$ref")
        )
        if not payload_ref:
            continue
        binding[clause["if"]["properties"]["type"]["const"]] = payload_ref
    assert binding["item_revoke"] == "#/components/schemas/WithdrawPayload"
    assert binding["diary_withdraw"] == "#/components/schemas/WithdrawPayload"
    assert len(CONTRACT["components"]["schemas"]["Operation"]["properties"]["type"]["enum"]) == 11
    frozen = (ROOT / "docs/contracts/android-sync-v1.openapi.json").read_bytes()
    shipped = (ROOT / "server/contracts/android-sync-v1.openapi.json").read_bytes()
    assert frozen == shipped
    assert json.loads(frozen)["info"]["version"] == "1.1.0"

    assert FEATURES == (
        "save_draft", "capture", "judgment_answer", "judgment_review",
        "question_answer", "candidate_review", "item_supersede", "item_revoke",
        "diary_withdraw", "diary_purge", "dataset_export_create",
    )
    assert len(FEATURES) == len(set(FEATURES)) == 11


def test_request_envelope_rejects_empty_and_trailing_payload_fields(withdraw_api):
    _app, client, db = withdraw_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2026-12-15")
    item = _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-w-envelope",
    )
    op = _item_op("op-w-envelope", item_id="item-w-envelope",
                  expected=item["item_version"])
    op["payload"] = {"reason": None, "note": "不接受额外字段"}
    body = {"contract_version": CONTRACT_VERSION, "epoch": epoch, "operations": [op]}
    assert not REQUEST_VALIDATOR.is_valid(body), "冻结信封必须拒绝额外字段"
    before = _db_image(db)
    _assert_error(client.post(OPS_PATH, json=body), 400, "invalid_request")
    assert _db_image(db) == before


@pytest.mark.parametrize("kind", ["item", "diary"])
@pytest.mark.parametrize("damage", ["missing", "foreign_owner"])
def test_withdrawal_receipt_requires_actual_target_owner(withdraw_api, kind, damage):
    _app, client, db = withdraw_api
    epoch = _metadata(db)["epoch"]
    seed = (_seed_diary(db, "2026-12-22") if kind == "item"
            else {"diary": db.insert_diary("2026-12-22", RAW)})
    diary_id = seed["diary"]["id"]
    if kind == "item":
        item = _seed_item(db, diary_id=diary_id, revision_id=seed["revision"]["id"],
                          raw_text=RAW, quote=QUOTE, item_id="item-root-owner")
        op = _item_op("op-root-owner-item", item_id=item["id"], expected=item["item_version"])
        table, target_id = "dataset_items", item["id"]
    else:
        op = _diary_op("op-root-owner-diary", diary_id=diary_id,
                       expected=current_entity_version(db, "diary", diary_id))
        table, target_id = "diaries", diary_id
    [applied] = _result(_post(client, epoch, op))
    assert applied["state"] == "applied"
    # 合成损坏不登记墓碑，区分完整删除证明与无法证明的业务归属。
    with db.transaction():
        if damage == "missing":
            if kind == "diary":
                db._conn.execute("DELETE FROM diary_drafts WHERE diary_id=?", (target_id,))
            db._conn.execute(f"DELETE FROM {table} WHERE id=?", (target_id,))
        else:
            db._conn.execute(f"UPDATE {table} SET owner_id='other' WHERE id=?", (target_id,))
    image = _db_image(db)
    _assert_error(_get(client, op["op_id"], epoch), 500, "internal_error")
    _assert_error(_post(client, epoch, op), 500, "internal_error")
    assert _db_image(db) == image


def test_legacy_review_repeated_revoke_still_records_a_review(withdraw_api):
    app, client, db = withdraw_api
    seed = _seed_diary(db, "2026-12-23")
    item = _seed_item(db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
                      raw_text=RAW, quote=QUOTE, item_id="item-root-old-review", status="revoked")

    class UnexpectedAdapter:
        def forget(self, *_args):
            raise AssertionError("旧通用 review 不调用可选 memory_adapter")

    app.state.memory_adapter = UnexpectedAdapter()
    before = _item_state(db, item["id"])
    version = current_entity_version(db, "personal_item", item["id"])
    response = client.post(f"/api/items/{item['id']}/review", json={
        "action": "revoke", "expected_item_version": item["item_version"],
    })
    assert response.status_code == 200, response.text
    after = _item_state(db, item["id"])
    assert after["events"] == before["events"] + 1
    assert after["changes"] == before["changes"] + 1
    assert current_entity_version(db, "personal_item", item["id"]) == version + 1
    # 专用旧路由保留无版本 no-op，不能把两种旧入口的行为混成一种。
    assert client.post(f"/api/items/{item['id']}/revoke", json={}).status_code == 200
    assert _item_state(db, item["id"]) == after


def test_diary_withdraw_receipt_keeps_real_generation_after_recreate(withdraw_api):
    _app, client, db = withdraw_api
    epoch = _metadata(db)["epoch"]
    diary = db.insert_diary("2026-12-24", RAW)
    first = _diary_op("op-root-generation-first", diary_id=diary["id"],
                      expected=current_entity_version(db, "diary", diary["id"]))
    [applied] = _result(_post(client, epoch, first))
    assert applied["receipt"]["entity_generation"] == 1
    response = client.post(f"/api/diaries/{diary['id']}/purge", json={
        "scope": "all", "confirm": True,
        "expected_version": current_entity_version(db, "diary", diary["id"]),
    })
    assert response.status_code == 200, response.text
    deleted = _get(client, first["op_id"], epoch).json()
    assert deleted["state"] == "deleted" and deleted["receipt"]["deleted"] is True
    for field in ("applied", "request_hash", "result_version", "committed_seq", "entity_generation"):
        assert deleted["receipt"][field] == applied["receipt"][field]
    assert _result(_post(client, epoch, first)) == [deleted]
    recreated = db.insert_diary("2026-12-24", RAW)
    assert recreated["id"] != diary["id"]
    second = _diary_op("op-root-generation-second", diary_id=recreated["id"],
                       expected=current_entity_version(db, "diary", recreated["id"]))
    [withdrawn] = _result(_post(client, epoch, second))
    assert withdrawn["receipt"]["entity_generation"] == 2
    assert _get(client, second["op_id"], epoch).json() == withdrawn


def test_imported_item_can_be_revoked_without_a_current_source(withdraw_api):
    _app, client, db = withdraw_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2026-12-25")
    item = _seed_item(db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
                      raw_text=RAW, quote=QUOTE, item_id="item-root-import")
    item["source"] = {}
    db.upsert_dataset_item(item)
    op = _item_op("op-root-imported", item_id=item["id"], expected=item["item_version"])
    [applied] = _result(_post(client, epoch, op))
    assert applied["state"] == "applied"
    assert _get(client, op["op_id"], epoch).json() == applied
    assert _result(_post(client, epoch, op)) == [applied]
    assert _item_state(db, item["id"])["status"] == "revoked"
