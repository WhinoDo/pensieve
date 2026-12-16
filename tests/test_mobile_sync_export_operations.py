"""T15 第 9 批：`dataset_export_create` 的个人/判断两个真实域。

两个域都走真实 `POST /api/mobile-sync/operations`：

- 个人域复用旧 `POST /api/datasets/exports` 的资格校验/快照、`build_export` 与
  发布（`server/datasets/export_service.py` 的最小共享函数）；
- 判断域复用 `server/judgments/exports.py` 的 preview 成员/`valid_members`/构建。

回执口径：`entity_ref` 指向真实 `export_file`（不是 `previewed` 预览行），
`result_version` 是首次登记的真实同步版本（通常 1），`entity_generation=1`，
`committed_seq` 是本事务组真实末 seq，`revision_id`/`run_id`/`client_entity_id`
为 null。两阶段编排要求：准备阶段只读预检，纯构建在写锁外，发布事务重查资格/
成员后再写导出行、日志与回执——因此测试同时证明另一连接能在构建期间真实写入，
而资格变化后发布被拒绝且不留半成品。

只用临时合成库与合成日记/条目/判断案例，不启动 writing worker、模型或外部服务。
"""

from __future__ import annotations

import hashlib
import io
import json
import threading
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from server.dataset_service import revoke_item
from server.db import Database
from server.main import create_app
from server.plugins.export import module as export_plugin
from server.plugins.judgments import module as judgments_plugin
from server.plugins.mobile_sync import module as mobile_sync_plugin
from server.plugins.review import module as review_plugin
from server.sync import service
from server.sync.schema import FEATURES
from tests.test_mobile_sync_judgment_operations import _answer_op, _review_op, _seed_case
from tests.test_mobile_sync_operations import (
    CONTRACT,
    CONTRACT_VERSION,
    FLUSH_FAILURE_TRIGGER,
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
    _seed_item,
)

# 在真实导出发布写入之后、回执插入之前失败：证明整批（导出行 + 变化日志）回滚。
EXPORT_PUBLISH_FAILURE_TRIGGER = (
    "CREATE TRIGGER probe_export_publish_failure BEFORE INSERT ON sync_changes"
    " WHEN NEW.entity_type='export_file'"
    " BEGIN SELECT RAISE(FAIL, 'synthetic-export-publish-failure'); END"
)


@pytest.fixture
def export_api(tmp_path, monkeypatch):
    """同步/审核/导出/判断路由；真实个人与判断导出，不创建 JobWorker 或模型。"""
    monkeypatch.delenv("PENSIEVE_MAINTENANCE", raising=False)
    app = create_app(
        db_path=tmp_path / "export-operations.db",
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


# —— 夹具：操作信封、preview 与断言 ———————————————————————


def _export_op(
    op_id: str,
    *,
    domain: str,
    fmt: str,
    expected: int,
    membership: str | None = None,
    entity_id: str | None = None,
    expected_version: int = 0,
    client_entity_id: str | None = None,
    payload_extra: dict | None = None,
) -> dict:
    payload = {
        "export_domain": domain,
        "format": fmt,
        "membership_hash": membership,
        "expected_eligibility_version": expected,
    }
    if payload_extra:
        payload.update(payload_extra)
    return {
        "op_id": op_id,
        "type": "dataset_export_create",
        "entity_id": entity_id,
        "expected_version": expected_version,
        "client_entity_id": client_entity_id,
        "diary_date": None,
        "diary_generation": None,
        "payload": payload,
        "depends_on": [],
    }


def _preview(client, case_id: str, fmt: str = "agentjev") -> dict:
    response = client.post("/api/dataset-exports/preview", json={
        "filters": {"case_ids": [case_id], "task": None},
        "target_format": fmt,
        "partition_protocol": "judgment-groups/1",
    })
    assert response.status_code == 200, response.text
    return response.json()


def _approve_case(client, epoch: str, case_id: str, *, training: bool = True) -> dict:
    [answered] = _result(_post(client, epoch, _answer_op(
        f"op-{case_id}-answer", case_id=case_id, expected=1,
        action="select", option_id="walk",
    )))
    assert answered["state"] == "applied"
    [reviewed] = _result(_post(client, epoch, _review_op(
        f"op-{case_id}-review", case_id=case_id,
        expected=answered["receipt"]["result_version"], training=training,
    )))
    return reviewed


def _assert_export_applied(result: dict, *, prefix: str) -> dict:
    _schema("OperationResult", result)
    assert result["state"] == "applied" and result["error"] is None
    receipt = result["receipt"]
    _schema("OperationReceipt", receipt)
    assert receipt["applied"] is True and receipt["deleted"] is False
    assert receipt["entity_ref"]["entity_type"] == "export_file"
    assert receipt["entity_ref"]["entity_id"].startswith(prefix), "回执必须指向真实导出行"
    assert receipt["result_version"] == 1, "首次登记的真实同步版本是 1"
    assert receipt["entity_generation"] == 1
    assert receipt["revision_id"] is None and receipt["run_id"] is None
    assert receipt["client_entity_id"] is None
    return receipt


def _export_rows(db, like: str) -> list[dict]:
    return [dict(row) for row in db._conn.execute(
        "SELECT * FROM dataset_exports WHERE id LIKE ?", (like,)
    )]


def _assert_no_export_effects(db) -> None:
    """拒绝/故障后不得留下真实导出行或 export_file 日志。

    稳定拒绝本身会写一条 ``receipt=null`` 的回执（T15 设计），所以不能用整库
    快照相等来证明“没有半成品”；这里只核真实业务副作用。
    """
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_changes WHERE entity_type='export_file'"
    ).fetchone()[0] == 0
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_entity_registry WHERE entity_type='export_file'"
    ).fetchone()[0] == 0


def _personal_files(client, export_id: str) -> dict[str, bytes]:
    listing = client.get(f"/api/datasets/exports/{export_id}")
    assert listing.status_code == 200, listing.text
    names = listing.json()["files"]
    assert names, "个人导出必须有真实文件"
    return {
        name: client.get(f"/api/datasets/exports/{export_id}?file={name}").content
        for name in names
    }


def _judgment_rows(client, export_id: str) -> tuple[bytes, list[dict]]:
    response = client.get(f"/api/dataset-exports/{export_id}/download")
    assert response.status_code == 200, response.text
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        rows = [json.loads(line) for name in manifest["file_hashes"]
                for line in archive.read(name).splitlines()]
    return response.content, rows


# —— 1. 两个域的真实非空创建与下载 ——————————————————————


def test_personal_export_create_publishes_real_bytes_and_receipt(export_api):
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2027-03-01")
    _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-x-personal",
    )
    version = client.get("/api/items").json()["dataset_version"]
    assert version > 0
    op = _export_op(
        "op-x-personal", domain="personal", fmt="personal-jsonl", expected=version
    )
    [applied] = _result(_post(client, epoch, op))
    receipt = _assert_export_applied(applied, prefix="exp-")
    export_id = receipt["entity_ref"]["entity_id"]

    row = db._conn.execute(
        "SELECT * FROM dataset_exports WHERE id=?", (export_id,)
    ).fetchone()
    assert row is not None and row["status"] == "succeeded"
    manifest = json.loads(row["manifest_json"])
    assert manifest["format"] == "personal-jsonl"
    assert manifest["item_count"] == 1, "必须是真的非空个人导出"
    assert row["recipe"] == "export-v2:personal-jsonl"
    assert _registry(db, "export_file", export_id)["lifecycle"] == "ready"
    _assert_group_last_seq(
        db, entity_type="export_file", entity_id=export_id,
        committed_seq=receipt["committed_seq"],
    )

    files = _personal_files(client, export_id)
    assert any(content for content in files.values()), "导出行必须真的有内容"
    assert QUOTE.encode() in b"".join(files.values())

    # 同键重放：同一存储回执、不重建、不产生第二个导出。
    [replayed] = _result(_post(client, epoch, op))
    assert replayed == applied
    assert _get(client, "op-x-personal", epoch).json() == applied
    assert len(_export_rows(db, "exp-%")) == 1


def test_judgment_export_create_uses_real_preview_membership(export_api):
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-x-export", diary_date="2027-03-02")
    reviewed = _approve_case(client, epoch, seed["case_id"])
    assert reviewed["state"] == "applied"

    preview = _preview(client, seed["case_id"], "agentjev")
    assert preview["membership_hash"] and not preview["exclusions"]
    op = _export_op(
        "op-x-judgment", domain="judgment", fmt="agentjev", expected=1,
        membership=preview["membership_hash"],
    )
    [applied] = _result(_post(client, epoch, op))
    receipt = _assert_export_applied(applied, prefix="judgment-export-")
    export_id = receipt["entity_ref"]["entity_id"]

    row = db._conn.execute(
        "SELECT * FROM dataset_exports WHERE id=?", (export_id,)
    ).fetchone()
    assert row is not None and row["status"] == "succeeded"
    assert row["recipe"] == "judgment-export/1"
    manifest = json.loads(row["manifest_json"])
    assert manifest["owner"] == "pensieve" and manifest["format"] == "agentjev"
    # 预览行不是 ready 导出：只有真实发布行被回执指向。
    previews = [r for r in _export_rows(db, "preview-%") if r["status"] == "previewed"]
    assert previews, "判断导出必须基于真实预览行"
    assert export_id not in {r["id"] for r in previews}

    content, rows = _judgment_rows(client, export_id)
    assert content and len(rows) == 1, "必须验证真实非空判断训练行"
    [replayed] = _result(_post(client, epoch, op))
    assert replayed == applied
    assert len(_export_rows(db, "judgment-export-%")) == 1


@pytest.mark.parametrize("fmt", ["personal-jsonl", "fact-qa-jsonl", "decision-v2"])
def test_personal_domain_accepts_each_real_format(export_api, fmt):
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, f"2027-03-1{len(fmt) % 8}")
    _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id=f"item-x-fmt-{fmt}",
    )
    version = client.get("/api/items").json()["dataset_version"]
    op = _export_op(
        f"op-x-personal-{fmt}", domain="personal", fmt=fmt, expected=version
    )
    [applied] = _result(_post(client, epoch, op))
    receipt = _assert_export_applied(applied, prefix="exp-")
    row = db._conn.execute(
        "SELECT format, files_json FROM dataset_exports WHERE id=?",
        (receipt["entity_ref"]["entity_id"],),
    ).fetchone()
    assert row["format"] == fmt
    assert json.loads(row["files_json"]), f"{fmt} 必须写出真实文件"


@pytest.mark.parametrize("fmt", ["agentjev", "pensieve-judgment/1"])
def test_judgment_domain_accepts_each_supported_format(export_api, fmt):
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    case_id = f"case-x-fmt-{fmt.replace('/', '-')}"
    seed = _seed_case(db, case_id=case_id, diary_date="2027-03-20")
    _approve_case(client, epoch, seed["case_id"])
    preview = _preview(client, seed["case_id"], fmt)
    assert not preview["exclusions"], preview["exclusions"]
    op = _export_op(
        f"op-x-judgment-{fmt.replace('/', '-')}", domain="judgment", fmt=fmt,
        expected=1, membership=preview["membership_hash"],
    )
    [applied] = _result(_post(client, epoch, op))
    receipt = _assert_export_applied(applied, prefix="judgment-export-")
    _, rows = _judgment_rows(client, receipt["entity_ref"]["entity_id"])
    assert len(rows) == 1, "每个合法判断格式都必须产出真实行"


def test_judgment_decision_v2_stays_blocked_by_real_business_rule(export_api):
    """decision-v2 在判断域沿现实现真实阻断，不为绿测绕过。"""
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-x-decision", diary_date="2027-03-21")
    _approve_case(client, epoch, seed["case_id"])
    preview = _preview(client, seed["case_id"], "decision-v2")
    assert preview["exclusions"], "决策旧格式在判断域必须仍被真实业务规则排除"
    response = _post(client, epoch, _export_op(
        "op-x-judgment-decision", domain="judgment", fmt="decision-v2",
        expected=1, membership=preview["membership_hash"],
    ))
    [rejected] = _result(response)
    assert rejected["state"] == "rejected" and rejected["receipt"] is None
    _assert_no_export_effects(db)
    assert not _export_rows(db, "judgment-export-%")


def test_personal_domain_accepts_version_zero_on_empty_database(export_api):
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    assert client.get("/api/items").json()["dataset_version"] == 0
    op = _export_op(
        "op-x-empty", domain="personal", fmt="personal-jsonl", expected=0
    )
    [applied] = _result(_post(client, epoch, op))
    receipt = _assert_export_applied(applied, prefix="exp-")
    row = db._conn.execute(
        "SELECT manifest_json FROM dataset_exports WHERE id=?",
        (receipt["entity_ref"]["entity_id"],),
    ).fetchone()
    assert json.loads(row["manifest_json"])["item_count"] == 0


# —— 2. 契约正负例：域/格式/成员键与创建信封 ————————————————


def _operation_valid(op: dict) -> bool:
    body = {"contract_version": CONTRACT_VERSION, "epoch": "ep-fixture", "operations": [op]}
    return REQUEST_VALIDATOR.is_valid(body)


def test_payload_rejects_cross_domain_formats_fields_and_nonzero_version():
    baseline = _export_op(
        "op-x-schema", domain="judgment", fmt="agentjev", expected=1,
        membership="a" * 64,
    )
    assert _operation_valid(baseline), list(REQUEST_VALIDATOR.iter_errors(
        {"contract_version": CONTRACT_VERSION, "epoch": "ep", "operations": [baseline]}
    ))

    def rejects(**changes) -> bool:
        op = json.loads(json.dumps(baseline))
        payload = op["payload"]
        for key, value in changes.pop("payload", {}).items():
            payload[key] = value
        op.update(changes)
        return not _operation_valid(op)

    # 跨域格式：个人域不能提交判断格式（含共同 decision-v2 也不能猜域）。
    assert rejects(payload={"export_domain": "personal", "membership_hash": None})
    assert rejects(payload={"format": "personal-jsonl"})
    # 判断域必须带真实 preview 键；个人域必须为 null。
    assert rejects(payload={"membership_hash": None})
    assert rejects(payload={"membership_hash": "not-a-preview-key"})
    assert rejects(payload={"export_domain": "personal",
                            "format": "personal-jsonl",
                            "membership_hash": "a" * 64})
    # 未知域、缺域、额外字段、缺资格版本。
    assert rejects(payload={"export_domain": "shared"})
    op = json.loads(json.dumps(baseline))
    del op["payload"]["export_domain"]
    assert not _operation_valid(op)
    assert rejects(payload={"unexpected": True})
    assert rejects(payload={"expected_eligibility_version": None})
    assert rejects(payload={"expected_eligibility_version": -1})
    # 创建信封固定 0 版本、无实体、无客户端身份、无日期槽位。
    assert rejects(expected_version=1, entity_id="exp-1")
    assert rejects(client_entity_id="cli-export-1")
    assert rejects(entity_id="exp-1")
    assert rejects(diary_date="2027-03-01", diary_generation=1)


@pytest.mark.parametrize("domain", ["personal", "judgment"])
def test_fixture_export_case_matches_the_frozen_domain_contract(domain):
    """T04 fixture 的导出样例同步为真实域载荷，并复算请求哈希。"""
    fixture = json.loads(
        (Path(__file__).resolve().parents[1]
         / "tests/fixtures/android/sync-contract.json").read_text(encoding="utf-8")
    )
    case = fixture["cases"]["dataset_export_create_personal" if domain == "personal" else "dataset_export_create"]
    operation = case["request"]["operations"][0]
    payload = operation["payload"]
    assert operation["type"] == "dataset_export_create"
    assert operation["expected_version"] == 0 and operation["entity_id"] is None
    assert operation["client_entity_id"] is None
    assert payload["export_domain"] == domain
    if domain == "personal":
        assert payload["format"] == "personal-jsonl" and payload["membership_hash"] is None
        assert payload["expected_eligibility_version"] == 0
    else:
        assert payload["format"] == "agentjev" and len(payload["membership_hash"]) == 64
        assert payload["expected_eligibility_version"] == 1
    entity_id = case["response"]["results"][0]["receipt"]["entity_ref"]["entity_id"]
    assert entity_id.startswith("exp-" if domain == "personal" else "judgment-export-")
    body = json.loads(json.dumps(case["request"]))
    assert REQUEST_VALIDATOR.is_valid(body), list(REQUEST_VALIDATOR.iter_errors(body))
    canonical = json.dumps(
        body["operations"][0], ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    assert case["response"]["results"][0]["receipt"]["request_hash"] == hashlib.sha256(
        canonical.encode("utf-8")
    ).hexdigest()
    _schema("OperationsResponse", case["response"])


# —— 3. 请求级与领域拒绝：陈旧、缺预览、owner、无授权 ——————————


def test_personal_export_rejects_stale_eligibility_without_row(export_api):
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2027-03-30")
    _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-x-stale",
    )
    version = client.get("/api/items").json()["dataset_version"]
    op = _export_op(
        "op-x-stale", domain="personal", fmt="personal-jsonl", expected=version - 1
    )
    [rejected] = _result(_post(client, epoch, op))
    assert rejected["state"] == "conflict" and rejected["receipt"] is None
    assert rejected["error"]["code"] == "version_conflict"
    _assert_no_export_effects(db)
    # 同一拒绝重放逐字段一致，不会重新执行成成功。
    [again] = _result(_post(client, epoch, op))
    assert again == rejected


def test_judgment_export_rejects_missing_preview_and_foreign_owner(export_api):
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    missing = _export_op(
        "op-x-no-preview", domain="judgment", fmt="agentjev", expected=1,
        membership="b" * 64,
    )
    [rejected] = _result(_post(client, epoch, missing))
    assert rejected["state"] == "conflict" and rejected["error"]["code"] == "version_conflict"
    _assert_no_export_effects(db)

    # 预览属于另一个 owner：即使 membership 指向真实行也必须失败关闭。
    other_hash = "c" * 64
    with db.transaction():
        db._conn.execute(
            "INSERT INTO dataset_exports(id, format, recipe, snapshot_ref,"
            " manifest_json, status, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            ("preview-" + other_hash, "agentjev", "judgment-export/1", other_hash,
             json.dumps({"owner": "someone-else", "members": []}), "previewed",
             "2027-03-31T00:00:00+00:00"),
        )
    foreign = _export_op(
        "op-x-foreign-preview", domain="judgment", fmt="agentjev", expected=1,
        membership=other_hash,
    )
    [blocked] = _result(_post(client, epoch, foreign))
    assert blocked["state"] == "conflict" and blocked["receipt"] is None
    _assert_no_export_effects(db)
    assert not _export_rows(db, "judgment-export-%")


def test_judgment_export_rejects_unlicensed_case_until_training_authorized(export_api):
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-x-unlicensed", diary_date="2027-04-01")
    # 未审核：预览必须排除，导出一行都不能有。
    preview = _preview(client, seed["case_id"])
    assert preview["exclusions"]
    [rejected] = _result(_post(client, epoch, _export_op(
        "op-x-unlicensed", domain="judgment", fmt="agentjev", expected=1,
        membership=preview["membership_hash"],
    )))
    assert rejected["state"] == "rejected" and rejected["receipt"] is None
    _assert_no_export_effects(db)
    # 审核通过但未授权训练：仍然不能导出。
    unlicensed = _approve_case(client, epoch, seed["case_id"], training=False)
    preview = _preview(client, seed["case_id"])
    assert preview["exclusions"], "未授权训练的案例不得进入判断导出"
    [still_rejected] = _result(_post(client, epoch, _export_op(
        "op-x-unlicensed-2", domain="judgment", fmt="agentjev", expected=1,
        membership=preview["membership_hash"],
    )))
    assert still_rejected["state"] == "rejected"
    assert not _export_rows(db, "judgment-export-%")
    # 本人显式授权训练后才真实产出。
    [replayed] = _result(_post(client, epoch, _review_op(
        "op-x-unlicensed-review", case_id=seed["case_id"],
        expected=unlicensed["receipt"]["result_version"],
        training=True,
    )))
    assert replayed["state"] == "applied"
    preview = _preview(client, seed["case_id"])
    assert not preview["exclusions"]
    [applied] = _result(_post(client, epoch, _export_op(
        "op-x-licensed", domain="judgment", fmt="agentjev", expected=1,
        membership=preview["membership_hash"],
    )))
    _assert_export_applied(applied, prefix="judgment-export-")


def test_export_lifecycle_invalidates_receipt_but_keeps_commit_proof(export_api):
    """导出后撤回来源：GET/重放保留原证明并按真实生命周期失效，不恢复文件。"""
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2027-04-02")
    item = _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-x-lifecycle",
    )
    version = client.get("/api/items").json()["dataset_version"]
    op = _export_op(
        "op-x-lifecycle", domain="personal", fmt="personal-jsonl", expected=version
    )
    [applied] = _result(_post(client, epoch, op))
    receipt = _assert_export_applied(applied, prefix="exp-")
    export_id = receipt["entity_ref"]["entity_id"]
    files = _personal_files(client, export_id)
    assert files

    # 真实撤回条目：导出失效（files_json 清空、日志 invalidated）。
    with db.transaction():
        revoke_item(db, item["id"], expected_item_version=1, reason=None, owner_id="pensieve")
    assert client.get(f"/api/datasets/exports/{export_id}").status_code == 410

    [current] = _result(_post(client, epoch, op))
    assert current["state"] == "invalidated"
    assert current["receipt"]["committed_seq"] == receipt["committed_seq"]
    assert current["receipt"]["result_version"] == receipt["result_version"]
    assert current["receipt"]["deleted"] is False
    assert _get(client, "op-x-lifecycle", epoch).json() == current
    # 新 op 用旧资格版本会被拒绝；不能用新 op 把已失效内容重新导出。
    blocked = _post(client, epoch, _export_op(
        "op-x-lifecycle-2", domain="personal", fmt="personal-jsonl", expected=version
    ))
    [rejected] = _result(blocked)
    assert rejected["state"] == "conflict" and rejected["receipt"] is None
    assert len(_export_rows(db, "exp-%")) == 1


# —— 4. 锁边界：构建期间另一连接真实写入；资格变化拒绝发布 ——————————


def test_build_runs_outside_the_write_lock_and_publish_rechecks(export_api, monkeypatch):
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2027-04-10")
    item = _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-x-lock",
    )
    version = client.get("/api/items").json()["dataset_version"]
    other = Database(db.path)
    real_build = service.build_personal_export
    observed: dict[str, object] = {}

    def build_with_concurrent_write(prepared):
        built = real_build(prepared)
        # 构建期间用另一个连接做真实业务写入：写锁若被构建占着，这里必然超时。
        with other.transaction():
            observed["revoked"] = revoke_item(
                other, item["id"], expected_item_version=1, reason=None, owner_id="pensieve"
            )
        return built

    monkeypatch.setattr(service, "build_personal_export", build_with_concurrent_write)
    try:
        response = _post(client, epoch, _export_op(
            "op-x-lock", domain="personal", fmt="personal-jsonl", expected=version
        ))
        [rejected] = _result(response)
        assert rejected["state"] == "conflict" and rejected["receipt"] is None
        assert rejected["error"]["code"] == "version_conflict", (
            "构建期间资格已变化，发布必须拒绝而不是留下半成品"
        )
    finally:
        other.close()
    assert observed.get("revoked") is not None, "另一连接的真实写入必须完成"
    # 拒绝发布只留下稳定回执；真实导出行/日志必须整批消失。
    assert not _export_rows(db, "exp-%")
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_changes WHERE entity_type='export_file'"
    ).fetchone()[0] == 0
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_entity_registry WHERE entity_type='export_file'"
    ).fetchone()[0] == 0
    # 拒绝是稳定的：同键重放不再构建、逐字段一致。
    [again] = _result(_post(client, epoch, _export_op(
        "op-x-lock", domain="personal", fmt="personal-jsonl", expected=version
    )))
    assert again == rejected


def test_two_connections_build_but_publish_only_once(export_api, monkeypatch):
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2027-04-11")
    _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-x-race-export",
    )
    version = client.get("/api/items").json()["dataset_version"]
    op = _export_op(
        "op-x-race", domain="personal", fmt="personal-jsonl", expected=version
    )
    body = {"contract_version": CONTRACT_VERSION, "epoch": epoch, "operations": [op]}
    other = Database(db.path)
    barrier = threading.Barrier(2)
    real_build = service.build_personal_export
    builds: list[int] = []
    results: list[dict] = []
    errors: list[BaseException] = []

    def build_once(prepared):
        builds.append(1)
        barrier.wait(timeout=10)
        return real_build(prepared)

    monkeypatch.setattr(service, "build_personal_export", build_once)

    def worker(database):
        try:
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
        thread.join(timeout=60)
    try:
        assert not errors, errors
        assert len(results) == 2
        values = [value["results"][0] for value in results]
        assert values[0] == values[1], "同 op 竞争必须是同一存储回执"
        assert all(value["state"] == "applied" for value in values)
        assert len(builds) == 2, "两个连接都必须完成真实纯构建"
        assert len(_export_rows(db, "exp-%")) == 1, "只允许发布一次"
        export_id = values[0]["receipt"]["entity_ref"]["entity_id"]
        _assert_group_last_seq(
            db, entity_type="export_file", entity_id=export_id,
            committed_seq=values[0]["receipt"]["committed_seq"],
        )
    finally:
        other.close()


# —— 5. 幂等：异文、重启、公告撤下 ——————————————————————


def test_same_op_id_with_different_payload_is_reused_not_executed(export_api):
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2027-04-12")
    _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-x-reuse",
    )
    version = client.get("/api/items").json()["dataset_version"]
    op = _export_op(
        "op-x-reuse", domain="personal", fmt="personal-jsonl", expected=version
    )
    [applied] = _result(_post(client, epoch, op))
    assert applied["state"] == "applied"
    different = json.loads(json.dumps(op))
    different["payload"]["format"] = "fact-qa-jsonl"
    stored = db._conn.execute(
        "SELECT request_hash, state FROM sync_operation_receipts WHERE op_id='op-x-reuse'"
    ).fetchone()
    [reused] = _result(_post(client, epoch, different))
    assert reused["state"] == "rejected" and reused["receipt"] is None
    assert reused["error"]["code"] == "operation_key_reused"
    assert db._conn.execute(
        "SELECT request_hash, state FROM sync_operation_receipts WHERE op_id='op-x-reuse'"
    ).fetchone()[:2] == stored[:2], "同键异文不得执行或覆盖原回执"
    assert len(_export_rows(db, "exp-%")) == 1


def test_export_replay_survives_restart_without_rebuilding(tmp_path, monkeypatch):
    monkeypatch.delenv("PENSIEVE_MAINTENANCE", raising=False)
    path = tmp_path / "export-restart.db"
    app = create_app(
        db_path=path, auth_password=PASSWORD,
        plugins=(mobile_sync_plugin, review_plugin, export_plugin, judgments_plugin),
    )
    try:
        with TestClient(app) as client:
            assert client.post("/api/login", json={"password": PASSWORD}).status_code == 200
            db = app.state.db
            epoch = _metadata(db)["epoch"]
            seed = _seed_diary(db, "2027-04-13")
            _seed_item(
                db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
                raw_text=RAW, quote=QUOTE, item_id="item-x-restart",
            )
            version = client.get("/api/items").json()["dataset_version"]
            op = _export_op(
                "op-x-restart", domain="personal", fmt="personal-jsonl",
                expected=version,
            )
            [applied] = _result(_post(client, epoch, op))
    finally:
        app.state.db.close()

    app2 = create_app(
        db_path=path, auth_password=PASSWORD,
        plugins=(mobile_sync_plugin, review_plugin, export_plugin, judgments_plugin),
    )
    try:
        with TestClient(app2) as client:
            assert client.post("/api/login", json={"password": PASSWORD}).status_code == 200
            db = app2.state.db
            epoch = _metadata(db)["epoch"]

            def forbidden(*_args, **_kwargs):
                raise AssertionError("已存导出回执不得再次构建")

            monkeypatch.setattr(service, "build_personal_export", forbidden)
            [replayed] = _result(_post(client, epoch, op))
            assert replayed == applied
            assert _get(client, op["op_id"], epoch).json() == applied
            assert len(_export_rows(db, "exp-%")) == 1
    finally:
        app2.state.db.close()


def test_feature_removal_keeps_receipts_but_blocks_new_export_ops(export_api, monkeypatch):
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2027-04-14")
    _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-x-feature-off",
    )
    version = client.get("/api/items").json()["dataset_version"]
    op = _export_op(
        "op-x-feature-off", domain="personal", fmt="personal-jsonl", expected=version
    )
    [applied] = _result(_post(client, epoch, op))
    monkeypatch.setattr(
        service, "FEATURES",
        tuple(name for name in FEATURES if name != "dataset_export_create"),
    )
    [replayed] = _result(_post(client, epoch, op))
    assert replayed == applied, "撤下公告后旧回执仍可重放"
    assert _get(client, "op-x-feature-off", epoch).json() == applied

    def forbidden(*_args, **_kwargs):
        raise AssertionError("请求级拒绝不得触发构建")

    monkeypatch.setattr(service, "build_personal_export", forbidden)
    blocked = _post(client, epoch, _export_op(
        "op-x-feature-off-2", domain="personal", fmt="personal-jsonl",
        expected=version,
    ))
    _assert_error(blocked, 400, "invalid_request")
    assert db._conn.execute(
        "SELECT 1 FROM sync_operation_receipts WHERE op_id='op-x-feature-off-2'"
    ).fetchone() is None
    assert len(_export_rows(db, "exp-%")) == 1


# —— 6. 故障：真实发布写入后整库回滚，去故障后只成功一次 ——————————


@pytest.mark.parametrize("fault", ["publish", "receipt", "flush"])
def test_export_failures_roll_back_every_effect(export_api, fault):
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2027-04-20")
    _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-x-fault",
    )
    version = client.get("/api/items").json()["dataset_version"]
    existing = _create_export(client)
    assert existing["content"]
    op = _export_op(
        "op-x-fault", domain="personal", fmt="personal-jsonl", expected=version
    )
    before = _db_image(db)
    trigger = {
        "publish": EXPORT_PUBLISH_FAILURE_TRIGGER,
        "receipt": RECEIPT_FAILURE_TRIGGER,
        "flush": FLUSH_FAILURE_TRIGGER,
    }[fault]
    with db._lock:
        db._conn.execute(trigger)
        db._commit()
    try:
        response = _post(client, epoch, op)
        _assert_error(response, 500, "internal_error")
    finally:
        with db._lock:
            name = trigger.split()[2]
            db._conn.execute(f"DROP TRIGGER {name}")
            db._commit()

    assert _db_image(db) == before, "故障必须整库逻辑回滚"
    assert db._conn.execute(
        "SELECT 1 FROM sync_operation_receipts WHERE op_id='op-x-fault'"
    ).fetchone() is None, "内部故障不能写永久业务拒绝"
    assert len(_export_rows(db, "exp-%")) == 1
    # 已有非空下载字节不变。
    again = client.get(existing["url"])
    assert again.status_code == 200 and again.content == existing["content"]

    [applied] = _result(_post(client, epoch, op))
    _assert_export_applied(applied, prefix="exp-")
    assert len(_export_rows(db, "exp-%")) == 2, "去故障后同 op 只成功一次"
    [replayed] = _result(_post(client, epoch, op))
    assert replayed == applied


def test_export_receipt_never_points_at_preview_rows(export_api):
    """目标必须是真实 ready 导出行；registry/回执不把预览行当结果。"""
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-x-ready", diary_date="2027-04-21")
    _approve_case(client, epoch, seed["case_id"])
    preview = _preview(client, seed["case_id"], "agentjev")
    [applied] = _result(_post(client, epoch, _export_op(
        "op-x-ready", domain="judgment", fmt="agentjev", expected=1,
        membership=preview["membership_hash"],
    )))
    receipt = _assert_export_applied(applied, prefix="judgment-export-")
    export_id = receipt["entity_ref"]["entity_id"]
    registry = _registry(db, "export_file", export_id)
    assert registry["lifecycle"] == "ready"
    preview_ids = {row["id"] for row in _export_rows(db, "preview-%")}
    assert export_id not in preview_ids
    # 预览行本身没有同步登记，不能被 GET 当成 ready 结果。
    assert db._conn.execute(
        "SELECT 1 FROM sync_entity_registry WHERE entity_type='export_file' AND entity_id LIKE 'preview-%'"
    ).fetchone() is None


def test_operation_result_and_receipt_are_schema_valid(export_api):
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_diary(db, "2027-04-22")
    _seed_item(
        db, diary_id=seed["diary"]["id"], revision_id=seed["revision"]["id"],
        raw_text=RAW, quote=QUOTE, item_id="item-x-schema",
    )
    version = client.get("/api/items").json()["dataset_version"]
    [applied] = _result(_post(client, epoch, _export_op(
        "op-x-schema-ok", domain="personal", fmt="personal-jsonl", expected=version,
    )))
    Draft202012Validator({
        "$ref": "#/components/schemas/OperationResult",
        "components": CONTRACT["components"],
    }).validate(applied)


def test_judgment_export_rejects_format_and_version_that_do_not_match_preview(export_api):
    """预览冻结的格式/资格版本就是真实构建输入；请求不能用别的合法值顶替。"""
    _app, client, db = export_api
    epoch = _metadata(db)["epoch"]
    seed = _seed_case(db, case_id="case-x-mismatch", diary_date="2027-04-23")
    _approve_case(client, epoch, seed["case_id"])
    preview = _preview(client, seed["case_id"], "agentjev")
    assert not preview["exclusions"]

    cases = [
        ("op-x-mismatch-format", {
            "membership": preview["membership_hash"], "fmt": "pensieve-judgment/1",
            "expected": 1,
        }),
        ("op-x-mismatch-version", {
            "membership": preview["membership_hash"], "fmt": "agentjev",
            "expected": 2,
        }),
        ("op-x-zero-version", {
            "membership": preview["membership_hash"], "fmt": "agentjev",
            "expected": 0,
        }),
    ]
    for op_id, values in cases:
        [rejected] = _result(_post(client, epoch, _export_op(
            op_id, domain="judgment", fmt=values["fmt"],
            expected=values["expected"], membership=values["membership"],
        )))
        assert rejected["receipt"] is None, op_id
        assert rejected["error"]["code"] in {"invalid_request", "version_conflict"}
        assert not _export_rows(db, "judgment-export-%"), op_id
    _assert_no_export_effects(db)
