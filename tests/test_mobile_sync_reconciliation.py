"""T18：双客户端冲突的服务端回归（草稿实体，``save_draft``）。

三个场景只用临时合成库、合成日记与合成 op，不启动 writing worker、模型或外部
服务；入口按场景如实标注：

1. **同基准两端改写**（直调服务入口 ``service.submit_operation``）：两个客户端在
   同一 ``expected_version`` 上改写同一草稿。先到者写成功并推进版本，后到者得到
   **稳定**的 ``version_conflict``（不是 500、不是静默覆盖、也不是把两份正文混在
   一起）。这一条要两条独立写连接真正并发，因此不走 HTTP 测试客户端，而是用
   两个 ``Database`` 连接调同一个服务入口；
2. **读取新基准再以新 op_id 写**（真实 ``POST /api/mobile-sync/operations``）：
   冲突方重读基准后用**新** op_id 提交成功，旧的冲突回执行逐字段不变，旧 op_id
   重放仍返回同一个冲突；
3. **跨 owner 隔离**（真实 ``POST /api/mobile-sync/operations``）：归属无法证明属于
   当前 owner 的草稿不得被写入，也不得泄漏正文或版本。

已覆盖的部分在此不重复（先查已有用例再补缺口）：

- 同 op_id 竞争只写一次、两者得到同一存储回执：
  ``tests/test_mobile_sync_operations.py::test_two_connections_submit_same_key_write_once``；
- 单客户端错版本的稳定冲突与 generation 过期、冲突可重放：
  同文件 ``test_stable_conflict_and_generation_stale_are_persisted_and_replayed``；
- 同 op_id 异文的 ``operation_key_reused``、重启后重放：
  同文件 ``test_same_key_replay_survives_restart_and_reused_key_is_stable``；
- 删除后旧映射不可复活、同日期重建：
  同文件 ``test_ensure_keeps_confirmed_body_and_deleted_mapping_cannot_resurrect``；
- **其它实体**的双连接同版本冲突（题目、判断案例）已有对应用例，但草稿实体
  此前没有：``tests/test_mobile_sync_question_operations.py::test_two_connections_different_ops_on_same_version_conflict``、
  ``tests/test_mobile_sync_judgment_operations.py::test_two_connections_different_ops_on_same_case_version_conflict``；
- 异 owner 的既有口径是“归属无法证明时稳定拒绝、不写业务行”，见
  ``tests/test_mobile_sync_purge_operations.py``（``diaries.owner_id`` 核对）与
  ``tests/test_mobile_sync_question_operations.py::test_question_rejects_a_foreign_source_owner``。
"""

from __future__ import annotations

import json
import threading

import pytest

from server.db import Database
from server.sync import service
from tests.test_mobile_sync_operations import (
    _get,
    _metadata,
    _next_generation,
    _op,
    _post,
    _registry,
    _result,
    _result_value,
    _stored_row,
    status_api,
)

CONTRACT_VERSION = "pensieve-mobile-sync/1"


def test_two_clients_same_baseline_rewrite_first_wins_second_is_stable_conflict(status_api):
    """同基准两端改写：先到者成功并推进版本，后到者稳定拒绝且不落库。"""
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    date = "2026-11-02"
    create = _op(
        "op-recon-create", client_entity_id="cli-recon", diary_date=date,
        diary_generation=_next_generation(db, date), body="两端共同改写前的基线正文",
    )
    [created] = _result(_post(client, epoch, create))
    diary_id = created["receipt"]["entity_ref"]["entity_id"]
    baseline = created["receipt"]["result_version"]
    assert baseline == 1, "合成基线必须是第 1 版，两端才真正同基准"

    # 两端持有同一基线，用不同 op_id 与不同正文同时改写。
    ops = {
        "left": _op(
            "op-recon-left", entity_id=diary_id, expected_version=baseline,
            body="左端改写后的正文", device_id="device-left",
        ),
        "right": _op(
            "op-recon-right", entity_id=diary_id, expected_version=baseline,
            body="右端改写后的正文", device_id="device-right",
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
        except BaseException as exc:  # noqa: BLE001 - 失败必须原样回传断言
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=("left", db)),
               threading.Thread(target=worker, args=("right", other))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    try:
        assert not errors, errors
        states = {name: value["state"] for name, value in results.items()}
        assert sorted(states.values()) == ["applied", "conflict"], states
        winner = "left" if states["left"] == "applied" else "right"
        loser = "right" if winner == "left" else "left"
        won, lost = results[winner], results[loser]

        # 获胜端：真实写入、版本推进一次。
        assert won["receipt"]["applied"] is True
        assert won["receipt"]["result_version"] == baseline + 1
        assert won["receipt"]["entity_ref"]["entity_id"] == diary_id
        assert won["receipt"]["entity_ref"]["entity_type"] == "draft"

        # 失败端：稳定冲突，不含任何提交证明，并带真实当前版本。
        assert lost["receipt"] is None
        assert lost["error"]["code"] == "version_conflict"
        assert lost["error"]["current_version"] == baseline + 1
        assert lost["error"]["retryable"] is False

        # 落库正文只能来自获胜端，失败端正文不得混入。
        draft = db.get_draft(diary_id)
        assert draft["body"] == ops[winner]["payload"]["body"]
        assert draft["draft_version"] == baseline + 1
        assert draft["device_id"] == ops[winner]["payload"]["device_id"]
        assert ops[loser]["payload"]["body"] != draft["body"]

        # 只有获胜端产生业务变化：一次创建 + 一次改写。
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE entity_type='draft' AND entity_id=?",
            (diary_id,),
        ).fetchone()[0] == 2
        assert int(_registry(db, "draft", diary_id)["entity_version"]) == baseline + 1

        # 两个 op_id 各自独立成行，互不覆盖。
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id IN (?,?)",
            (ops["left"]["op_id"], ops["right"]["op_id"]),
        ).fetchone()[0] == 2
        won_row = _stored_row(db, ops[winner]["op_id"])
        assert won_row["state"] == "applied" and won_row["applied"] == 1
        assert won_row["entity_version"] == baseline + 1
        lost_row = _stored_row(db, ops[loser]["op_id"])
        assert lost_row["state"] == "conflict" and lost_row["applied"] == 0
        assert lost_row["entity_version"] is None
        assert lost_row["committed_seq"] is None

        # 稳定拒绝可按 op_id 重放，且逐字段相同。
        assert _get(client, ops[loser]["op_id"], epoch).json() == lost
    finally:
        other.close()


def test_reconciled_new_op_id_write_keeps_old_conflict_receipt_unchanged(status_api):
    """读取新基准再以新 op_id 写：成功，旧拒绝回执行逐字段不变。"""
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    date = "2026-11-03"
    create = _op(
        "op-recon2-create", client_entity_id="cli-recon2", diary_date=date,
        diary_generation=_next_generation(db, date), body="第一版正文",
    )
    [created] = _result(_post(client, epoch, create))
    diary_id = created["receipt"]["entity_ref"]["entity_id"]
    baseline = created["receipt"]["result_version"]

    # 另一端先提交成功并推进版本。
    [advanced] = _result(_post(client, epoch, _op(
        "op-recon2-advance", entity_id=diary_id, expected_version=baseline,
        body="另一端先写成功的正文", device_id="device-a",
    )))
    assert advanced["receipt"]["result_version"] == baseline + 1

    # 仍持旧基准的一端提交：稳定冲突。
    stale = _op(
        "op-recon2-stale", entity_id=diary_id, expected_version=baseline,
        body="旧基准上的改写正文", device_id="device-b",
    )
    [conflicted] = _result(_post(client, epoch, stale))
    assert conflicted["state"] == "conflict" and conflicted["receipt"] is None
    assert conflicted["error"]["code"] == "version_conflict"
    assert conflicted["error"]["current_version"] == baseline + 1
    conflict_row_before = _stored_row(db, stale["op_id"])
    assert conflict_row_before["state"] == "conflict"
    assert conflict_row_before["applied"] == 0

    # 重读基准后用新 op_id 提交：应当成功。
    current = db.get_draft(diary_id)["draft_version"]
    assert current == baseline + 1
    retry = _op(
        "op-recon2-retry", entity_id=diary_id, expected_version=current,
        body="对账后合并的正文", device_id="device-b",
    )
    [reconciled] = _result(_post(client, epoch, retry))
    assert reconciled["state"] == "applied" and reconciled["receipt"]["applied"] is True
    assert reconciled["receipt"]["result_version"] == current + 1

    # 旧冲突回执行逐字段不变（整行快照比较）。
    assert _stored_row(db, stale["op_id"]) == conflict_row_before
    # 旧 op_id 重放仍是同一个冲突，不因后续成功而升级或失效。
    assert _get(client, stale["op_id"], epoch).json() == conflicted
    # 新 op_id 独立成行，与旧拒绝行并存。
    retry_row = _stored_row(db, retry["op_id"])
    assert retry_row["state"] == "applied" and retry_row["applied"] == 1
    assert retry_row["entity_version"] == current + 1
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id IN (?,?)",
        (stale["op_id"], retry["op_id"]),
    ).fetchone()[0] == 2

    # 业务落库只认对账后那一次改写。
    draft = db.get_draft(diary_id)
    assert draft["body"] == retry["payload"]["body"]
    assert draft["draft_version"] == current + 1
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_changes WHERE entity_type='draft' AND entity_id=?",
        (diary_id,),
    ).fetchone()[0] == 3


def test_foreign_owner_draft_is_rejected_and_never_written(status_api):
    """跨 owner 隔离：归属不属于当前 owner 的草稿不得被写入、也不得泄漏。

    期望口径取自既有实现：``server/sync/service.py`` 的 diary purge 路径按真实
    ``diaries.owner_id`` 核对归属（"归属按真实 diaries.owner_id 核对，不只信
    registry"），question / candidate 路径同样在 ops 边界拒绝异 owner 来源。

    回归说明：本用例曾经是**已知失败**——``_execute_save_draft`` 的更新分支只按
    owner 过滤 ``sync_entity_registry``，随后按 ``diary_id`` 读写 ``diary_drafts``
    （该表无 owner 列），既不核对 ``diaries.owner_id`` 也不核对日记归属；归属
    不可证明时它会直接写进异 owner 草稿（实测 ``state=applied``、``error=None``）。
    现在更新分支必须先按真实 ``diaries.owner_id`` 证明归属，才能读版本与写入。
    """
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    date = "2026-11-04"
    create = _op(
        "op-recon3-create", client_entity_id="cli-recon3", diary_date=date,
        diary_generation=_next_generation(db, date), body="异 owner 探针的原始正文",
    )
    [created] = _result(_post(client, epoch, create))
    diary_id = created["receipt"]["entity_ref"]["entity_id"]
    baseline = created["receipt"]["result_version"]
    foreign_body = "不应写入异 owner 草稿的正文"

    # 合成隔离探针：单 owner 产品不会真的产生第二个 owner，这里把草稿登记与
    # 日记归属一起挂到别的 owner，证明 ops 不会读写不属于当前主体的草稿。
    with db.transaction():
        db._conn.execute("UPDATE diaries SET owner_id='other' WHERE id=?", (diary_id,))
        db._conn.execute(
            "UPDATE sync_entity_registry SET owner_id='other'"
            " WHERE owner_id='pensieve' AND entity_type='draft' AND entity_id=?",
            (diary_id,),
        )
    before_draft = db.get_draft(diary_id)
    before_changes = db._conn.execute(
        "SELECT COUNT(*) FROM sync_changes WHERE entity_id=?", (diary_id,)
    ).fetchone()[0]

    [foreign] = _result(_post(client, epoch, _op(
        "op-recon3-foreign", entity_id=diary_id, expected_version=baseline,
        body=foreign_body, device_id="device-foreign",
    )))

    # 归属无法证明时必须稳定拒绝（与 purge / question 既有口径一致）。
    assert foreign["state"] == "rejected", (
        "异 owner 草稿不得被接受：实际 state=%r error=%r"
        % (foreign["state"], foreign.get("error"))
    )
    assert foreign["receipt"] is None
    assert foreign["error"]["code"] == "invalid_request"
    assert foreign["error"]["retryable"] is False
    # 不得泄漏异 owner 的正文、版本、代数或生命周期状态。
    assert foreign_body not in json.dumps(foreign, ensure_ascii=False)
    assert foreign["error"].get("current_version") is None
    assert foreign["error"].get("current_generation") is None
    assert foreign["error"].get("current_state") is None

    # 异 owner 草稿正文、版本与业务变化都必须原样不动。
    after_draft = db.get_draft(diary_id)
    assert after_draft["body"] == before_draft["body"]
    assert after_draft["draft_version"] == before_draft["draft_version"]
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_changes WHERE entity_id=?", (diary_id,)
    ).fetchone()[0] == before_changes
    # 拒绝不得留下任何“已提交”证明。
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_operation_receipts"
        " WHERE op_id='op-recon3-foreign' AND applied=1"
    ).fetchone()[0] == 0
    # 拒绝本身是稳定结果，可按 op_id 重放。
    assert _get(client, "op-recon3-foreign", epoch).json() == foreign


@pytest.mark.parametrize("registry_owner", ["pensieve", "other", None])
@pytest.mark.parametrize("expected_delta", [0, 1])
def test_foreign_diary_is_rejected_for_any_registry_and_expected_version(
    status_api, registry_owner, expected_delta
):
    """真实日记为异 owner 时：registry 归属与 expected_version 都救不回写入。

    最小边界覆盖（真实 ``diaries.owner_id`` 恒为 foreign）：

    - registry 仍登记在当前 owner 名下（只有业务行被换属）；
    - registry 也登记到 foreign owner；
    - registry 行缺失；

    每条再分 ``expected_version`` 正确 / 错误两种：错误版本同样不得泄漏异 owner
    的 ``current_version``（否则就是用版本差当归属侧信道）。两种都必须稳定拒绝，
    且业务草稿、变化日志与提交证明原样不动。
    """
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    date = "2026-11-05"
    create = _op(
        "op-recon4-create", client_entity_id="cli-recon4", diary_date=date,
        diary_generation=_next_generation(db, date), body="异 owner 边界的原始正文",
    )
    [created] = _result(_post(client, epoch, create))
    diary_id = created["receipt"]["entity_ref"]["entity_id"]
    baseline = created["receipt"]["result_version"]
    foreign_body = "不应写入异 owner 草稿的正文"

    with db.transaction():
        db._conn.execute("UPDATE diaries SET owner_id='other' WHERE id=?", (diary_id,))
        if registry_owner == "other":
            db._conn.execute(
                "UPDATE sync_entity_registry SET owner_id='other'"
                " WHERE owner_id='pensieve' AND entity_type='draft' AND entity_id=?",
                (diary_id,),
            )
        elif registry_owner is None:
            db._conn.execute(
                "DELETE FROM sync_entity_registry"
                " WHERE owner_id='pensieve' AND entity_type='draft' AND entity_id=?",
                (diary_id,),
            )
    before_draft = db.get_draft(diary_id)
    before_changes = db._conn.execute(
        "SELECT COUNT(*) FROM sync_changes WHERE entity_id=?", (diary_id,)
    ).fetchone()[0]

    op_id = f"op-recon4-foreign-{registry_owner}-{expected_delta}"
    expected_version = baseline + expected_delta
    op = _op(
        op_id, entity_id=diary_id, expected_version=expected_version,
        body=foreign_body, device_id="device-foreign",
    )
    [foreign] = _result(_post(client, epoch, op))

    assert foreign["state"] == "rejected", (
        "异 owner 草稿不得被接受：实际 state=%r error=%r"
        % (foreign["state"], foreign.get("error"))
    )
    assert foreign["receipt"] is None
    assert foreign["error"]["code"] == "invalid_request"
    assert foreign["error"]["retryable"] is False
    # 归属不可证明时不得泄漏异 owner 的正文、版本、代数或生命周期状态。
    assert foreign_body not in json.dumps(foreign, ensure_ascii=False)
    assert foreign["error"].get("current_version") is None
    assert foreign["error"].get("current_generation") is None
    assert foreign["error"].get("current_state") is None

    # 业务草稿、版本与变化日志原样不动。
    after_draft = db.get_draft(diary_id)
    assert after_draft["body"] == before_draft["body"]
    assert after_draft["draft_version"] == before_draft["draft_version"]
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_changes WHERE entity_id=?", (diary_id,)
    ).fetchone()[0] == before_changes
    # 拒绝不得留下任何“已提交”证明。
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id=? AND applied=1",
        (op_id,),
    ).fetchone()[0] == 0
    # 拒绝是稳定结果：同 op_id 的 POST 重放与 GET 都返回同一个拒绝。
    assert _result(_post(client, epoch, op))[0] == foreign
    assert _get(client, op_id, epoch).json() == foreign


@pytest.mark.parametrize("reuse_mapping", [False, True])
@pytest.mark.parametrize("stale_generation", [False, True])
def test_foreign_diary_create_and_ensure_refuse_before_exposing_metadata(
    status_api, reuse_mapping, stale_generation
):
    """Both fresh date lookup and saved offline mappings must prove real ownership."""
    _app, client, db = status_api
    epoch = _metadata(db)["epoch"]
    date = "2026-11-06"
    generation = _next_generation(db, date)
    [created] = _result(_post(client, epoch, _op(
        "op-recon5-create", client_entity_id="cli-recon5-original",
        diary_date=date, diary_generation=generation, body="foreign-private-body",
    )))
    entity = created["receipt"]["entity_ref"]["entity_id"]
    with db.transaction():
        db._conn.execute("UPDATE diaries SET owner_id='other' WHERE id=?", (entity,))
    before_draft = db.get_draft(entity)
    before_changes = db._conn.execute("SELECT COUNT(*) FROM sync_changes").fetchone()[0]
    before_mappings = db._conn.execute("SELECT COUNT(*) FROM sync_client_entity_ids").fetchone()[0]
    op = _op(
        "op-recon5-ensure", client_entity_id=("cli-recon5-original" if reuse_mapping else "cli-recon5-new"),
        diary_date=date, diary_generation=generation + int(stale_generation), body="attacker-body",
    )
    [refused] = _result(_post(client, epoch, op))
    assert refused["state"] == "rejected", refused
    assert refused["receipt"] is None
    assert refused["error"]["code"] == "invalid_request"
    assert refused["error"]["retryable"] is False
    assert all(refused["error"].get(k) is None for k in ("current_version", "current_generation", "current_state"))
    assert "foreign-private-body" not in json.dumps(refused)
    assert db.get_draft(entity) == before_draft
    assert db._conn.execute("SELECT COUNT(*) FROM sync_changes").fetchone()[0] == before_changes
    assert db._conn.execute("SELECT COUNT(*) FROM sync_client_entity_ids").fetchone()[0] == before_mappings
    assert _result(_post(client, epoch, op))[0] == refused
    assert _get(client, op["op_id"], epoch).json() == refused
