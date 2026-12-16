"""Real HTTP withdrawal/purge snapshots preserve schema and revoked-content privacy.

Kotlin InvalidatedSnapshotProtocolTest consumes the captured synthetic pages and
tests the actual Android parser; this server suite does not duplicate client rules.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from server.main import create_app
from server.plugins.export import module as export_plugin
from server.plugins.judgments import module as judgments_plugin
from server.plugins.mobile_sync import module as mobile_sync_plugin
from server.plugins.review import module as review_plugin
from server.sync.journal import current_entity_version
from tests.test_mobile_sync_judgment_operations import _answer_op, _seed_case
from tests.test_mobile_sync_operations import (
    CONTRACT_VERSION,
    PASSWORD,
    _metadata,
    _post,
    _result,
    _schema,
)
from tests.test_mobile_sync_purge_operations import _purge_op
from tests.test_mobile_sync_withdrawal_operations import (
    _create_export,
    _diary_op,
    _seed_item,
)

# —— 夹具与真实 HTTP 辅助 ————————————————————————————————————————————


@pytest.fixture
def sync_api(tmp_path, monkeypatch):
    """同步/审核/导出/判断路由：真实 personal 导出，不创建 JobWorker 或模型。"""
    monkeypatch.delenv("PENSIEVE_MAINTENANCE", raising=False)
    app = create_app(
        db_path=tmp_path / "invalidated-detail-ref.db",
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


def _open_snapshot(client, *, epoch: str, reason: str = "initial") -> str:
    """真实快照 HTTP：登记快照，返回 snapshot_id。"""
    created = client.post("/api/mobile-sync/snapshots", json={
        "contract_version": CONTRACT_VERSION,
        "epoch": epoch,
        "reason": reason,
    })
    assert created.status_code == 201, created.text
    return created.json()["snapshot_id"]


def _read_page(client, snapshot_id: str) -> dict:
    """真实快照页 HTTP：整页按冻结 schema 校验后返回。"""
    page = client.get(f"/api/mobile-sync/snapshots/{snapshot_id}")
    assert page.status_code == 200, page.text
    body = page.json()
    _schema("SnapshotPage", body)
    return body


def _item(page: dict, entity_type: str, entity_id: str) -> dict:
    matches = [
        i for i in page["items"]
        if i["entity_type"] == entity_type and i["entity_id"] == entity_id
    ]
    assert len(matches) == 1, (entity_type, entity_id, len(matches))
    return matches[0]


def _withdraw(client, db, *, diary_id: str, op_id: str) -> None:
    """真实旧 HTTP 撤回动作（ops 的 diary_withdraw，与旧撤回路由同一领域函数）。"""
    expected = current_entity_version(db, "diary", diary_id)
    [withdrawn] = _result(_post(client, _metadata(db)["epoch"], _diary_op(
        op_id, diary_id=diary_id, expected=expected, reason="合成来源撤回",
    )))
    assert withdrawn["state"] == "applied"


# —— 形态一：judgment_case（来源失效）—————————————————————————————


class TestInvalidatedJudgmentCase:
    """撤回日记 → 案例来源失效：快照条目 detail_ref 为空，投影仍带非空 record_ref。"""

    def test_withdrawn_case_snapshot_is_contract_legal_and_leak_free(self, sync_api):
        _app, client, db = sync_api
        seed = _seed_case(db, case_id="case-invalid-detail", diary_date="2026-12-20")
        diary_id = seed["diary_id"]
        # 真实作答：产生 typed answer，撤回后与案例一起被级联失效。
        [answered] = _result(_post(client, _metadata(db)["epoch"], _answer_op(
            "op-invalid-detail-answer", case_id="case-invalid-detail", expected=1,
            action="select", option_id="walk",
        )))
        assert answered["state"] == "applied"

        # 客户端真实流程：先建快照并完成（拿到可用的增量游标），再撤回。
        epoch = _metadata(db)["epoch"]
        first_snapshot = _open_snapshot(client, epoch=epoch)
        first_page = _read_page(client, first_snapshot)
        assert _item(first_page, "judgment_case", "case-invalid-detail")["detail_ref"]
        completed = client.post(f"/api/mobile-sync/snapshots/{first_snapshot}/complete")
        assert completed.status_code == 200, completed.text
        catch_up = completed.json()["catch_up_cursor"]

        # 真实旧 HTTP 动作：撤回日记。
        _withdraw(client, db, diary_id=diary_id, op_id="op-invalid-detail-withdraw")

        # 增量窗口被明确作废：来源失效清了私密正文，游标下限推进到整组末尾。
        expired = client.get("/api/mobile-sync/changes", params={"cursor": catch_up})
        assert expired.status_code == 410, expired.text
        assert expired.json()["code"] == "cursor_expired"

        # 真正暴露分歧的是重建后的快照页。
        page = _read_page(client, _open_snapshot(client, epoch=_metadata(db)["epoch"]))
        case = _item(page, "judgment_case", "case-invalid-detail")

        # 1) 冻结 schema：整页与该投影都合法（服务端输出不违反契约）。
        _schema("JudgmentCaseProjection", case["projection"])

        # 2) 撤销正文不再发布：没有外置详情，也没有详情字节。
        assert case["detail_ref"] is None
        assert case["detail_bytes"] == 0

        # 3) 投影仍带非空自引用（冻结 JudgmentCaseProjection 要求 record_ref 非空）。
        assert case["projection"]["source_state"] == "invalidated"
        assert case["projection"]["record_ref"]

        # 4) 投影点名的 ref 读不到正文：撤销内容没有泄漏。
        blocked = client.get(
            f"/api/mobile-sync/details/{case['projection']['record_ref']}"
        )
        assert blocked.status_code == 410, blocked.text

        # 对照：同一批里被级联失效的答案，投影自引用同步置空。
        #    作答回执的 entity_ref 指向案例（契约口径），答案身份取真实业务行。
        answer_row = db._conn.execute(
            "SELECT id FROM judgment_answers WHERE case_id=?",
            ("case-invalid-detail",),
        ).fetchone()
        assert answer_row is not None, "真实作答必须产生 judgment_answers 行"
        answer = _item(page, "judgment_answer", answer_row["id"])
        assert answer["projection"]["state"] == "invalidated"
        assert answer["projection"]["answer_ref"] is None
        assert answer["detail_ref"] is None


# —— 形态二：export_file（来源失效）———————————————————————————————


class TestInvalidatedExportFile:
    """撤回日记 → 个人导出失效：快照条目 detail_ref 为空。"""

    def test_withdrawn_export_snapshot_is_contract_legal_and_leak_free(self, sync_api):
        _app, client, db = sync_api
        seed = _seed_case(db, case_id="case-invalid-export", diary_date="2026-12-21")
        diary_id = seed["diary_id"]
        revision = db.get_revision(db.list_revisions(diary_id)[-1]["id"])
        _seed_item(
            db, diary_id=diary_id, revision_id=revision["id"],
            raw_text=revision["raw_text"], quote="散步", item_id="item-invalid-export",
        )
        # 真实非空导出（候选批次同一配方）。
        export = _create_export(client)

        _withdraw(client, db, diary_id=diary_id, op_id="op-invalid-export-withdraw")

        # 真实业务事实：导出被级联失效，导出文件本身不再可下载。
        assert client.get(export["url"]).status_code == 410

        page = _read_page(client, _open_snapshot(client, epoch=_metadata(db)["epoch"]))
        file_item = _item(page, "export_file", export["id"])

        # 1) 冻结 schema：投影与条目都合法。
        _schema("ExportFileProjection", file_item["projection"])

        # 2) 失效导出的正文不再发布。
        assert file_item["projection"]["status"] == "invalidated"
        assert file_item["detail_ref"] is None
        assert file_item["detail_bytes"] == 0


# —— 形态三：revision（不可达形态，给证据不伪造失败）—————————————————


class TestInvalidatedRevision:
    """永久清除日记 → 修订登记为 delete 墓碑；快照保留删除墓碑。"""

    def test_purged_revision_snapshot_preserves_tombstone(self, sync_api):
        _app, client, db = sync_api
        body = "合成原文：今天写下一条待清除的记录。"
        diary = db.insert_diary("2026-12-22", body)
        revision = db.create_revision(
            diary["id"], body, template_version="freeform", template_date=diary["diary_date"],
        )
        expected = current_entity_version(db, "diary", diary["id"])
        [purged] = _result(_post(client, _metadata(db)["epoch"], _purge_op(
            "op-invalid-revision-purge", diary_id=diary["id"], expected=expected,
        )))
        assert purged["state"] == "deleted"

        # 真实日志事实：修订只以 delete 墓碑登记；仓库里没有 "invalidate + 空详情"
        # 的修订登记路径（invalidate 形态对修订不可达）。
        row = db._conn.execute(
            "SELECT operation, lifecycle FROM sync_changes"
            " WHERE entity_type='revision' AND entity_id=? ORDER BY seq DESC LIMIT 1",
            (revision["id"],),
        ).fetchone()
        assert row is not None
        assert row["operation"] == "delete"
        assert row["lifecycle"] == "invalidated"

        page = _read_page(client, _open_snapshot(client, epoch=_metadata(db)["epoch"]))
        item = _item(page, "revision", revision["id"])

        # 墓碑形态：无投影、无 detail_ref、detail_bytes=0。
        assert item["lifecycle"] == "deleted"
        assert item["tombstone"] is not None
        assert item["projection"] is None
        assert item["detail_ref"] is None
        assert item["detail_bytes"] == 0
