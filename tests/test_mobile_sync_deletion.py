"""T14：墓碑、日期 generation、删除传播与 purge 的同步侧正文清理。

只用临时 SQLite 与合成日记；不读 data/pensieve.db、真实日记、备份或导出数据。
"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone

import pytest

from server.db import Database
from server.sync import details as detail_store
from server.sync import retention, service, snapshots
from server.sync.repository import SyncProtocolError, SyncRepository


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_detail_value(db: Database, ref: str) -> dict:
    """按 DetailChunk 契约重建 bytes 模式正文，再反序列化成详情值。

    详情读取返回的是分页外壳（data_b64/offset/page_hash/total_hash），不是
    详情本体；直接对 chunk 取 ``["answer"]`` 会把测试误判当成产品缺陷。
    """
    first = service.read_detail(db, ref=ref, chunk=0)
    data = base64.b64decode(first["data_b64"])
    for index in range(1, first["page_count"]):
        page = service.read_detail(db, ref=ref, chunk=index)
        assert page["offset"] == len(data)
        data += base64.b64decode(page["data_b64"])
    assert hashlib.sha256(data).hexdigest() == first["total_hash"]
    return json.loads(data.decode("utf-8"))


def seed(db: Database, date: str = "2026-10-17", body: str = "合成正文：删除与墓碑。"):
    diary = db.insert_diary(date, body)
    revision = db.create_revision(diary["id"], body, template_version="freeform", template_date=date)
    return diary, revision


def test_delete_keeps_a_bodyless_tombstone_and_drops_details(tmp_path):
    db = Database(tmp_path / "tombstone.db")
    try:
        diary, revision = seed(db)
        repo = SyncRepository(db)
        repo.ensure_read_model()
        diary_ref = detail_store.make_detail_ref(
            "diary",
            diary["id"],
            db._conn.execute(
                "SELECT entity_version FROM sync_entity_registry"
                " WHERE entity_type='diary' AND entity_id=?",
                (diary["id"],),
            ).fetchone()[0],
        )
        assert service.read_detail(db, ref=diary_ref)["entity_type"] == "diary"

        assert db.delete_diary(diary["id"]) is True
        row = db._conn.execute(
            "SELECT lifecycle, tombstone_json FROM sync_entity_registry"
            " WHERE entity_type='diary' AND entity_id=?",
            (diary["id"],),
        ).fetchone()
        assert row["lifecycle"] == "deleted"
        tombstone = json.loads(row["tombstone_json"])
        assert tombstone["entity_type"] == "diary"
        assert tombstone["entity_id"] == diary["id"]
        assert tombstone["generation"] == 1
        assert tombstone["committed_seq"] >= 1
        assert "body" not in tombstone and "projection" not in tombstone
        # 详情已在删除时清除：旧 ref 不可再读，且不是 200 空成功。
        with pytest.raises(detail_store.DetailUnavailable):
            service.read_detail(db, ref=diary_ref)

        subject = repo.subject()
        created = snapshots.create_snapshot(db, epoch=subject["epoch"], reason="initial")
        page = created["page"]
        deleted = [i for i in page["items"] if i["entity_type"] == "diary"]
        while not deleted and page["next_cursor"]:
            page = snapshots.read_page(
                db, snapshot_id=created["snapshot_id"], cursor=page["next_cursor"]
            )
            deleted = [i for i in page["items"] if i["entity_type"] == "diary"]
        item = deleted[0]
        assert item["lifecycle"] == "deleted"
        assert item["projection"] is None
        assert item["detail_ref"] is None
        assert item["tombstone"]["committed_seq"] <= created["high_water"]
        assert item["tombstone"]["epoch"] == subject["epoch"]
        # 已删除实体没有可读详情（墓碑不是正文）。
        assert item["projection_hash"] is None
    finally:
        db.close()


def test_same_date_recreate_advances_the_date_generation(tmp_path):
    db = Database(tmp_path / "generation.db")
    try:
        diary, _ = seed(db, date="2026-10-18")
        db.delete_diary(diary["id"])
        recreated = db.insert_diary("2026-10-18", "同日期明确重建的合成正文。")
        assert recreated["id"] != diary["id"]
        generation = db._conn.execute(
            "SELECT generation FROM sync_date_generations WHERE diary_date=?",
            ("2026-10-18",),
        ).fetchone()[0]
        assert generation == 2
        registry = db._conn.execute(
            "SELECT diary_generation FROM sync_entity_registry"
            " WHERE entity_type='diary' AND entity_id=?",
            (recreated["id"],),
        ).fetchone()
        assert registry["diary_generation"] == 2
        projection = db._conn.execute(
            "SELECT projection_json FROM sync_projection"
            " WHERE entity_type='diary' AND entity_id=?",
            (recreated["id"],),
        ).fetchone()
        assert json.loads(projection["projection_json"])["diary_generation"] == 2
        # 旧实体的墓碑 generation 仍保留，不被重建覆盖。
        old = db._conn.execute(
            "SELECT tombstone_json FROM sync_entity_registry"
            " WHERE entity_type='diary' AND entity_id=?",
            (diary["id"],),
        ).fetchone()
        assert json.loads(old["tombstone_json"])["generation"] == 1
    finally:
        db.close()


def test_full_purge_clears_sync_bodies_sources_and_snapshots(tmp_path):
    db = Database(tmp_path / "purge.db")
    try:
        diary, revision = seed(db, body="合成正文：purge 前的内容。")
        repo = SyncRepository(db)
        repo.ensure_read_model()
        subject = repo.subject()
        created = snapshots.create_snapshot(db, epoch=subject["epoch"], reason="initial")
        completed = snapshots.complete_snapshot(db, snapshot_id=created["snapshot_id"])
        old_cursor = completed["catch_up_cursor"]
        assert db.purge_source(diary["id"]) == 0

        # 所有同步侧正文副本被清：详情/来源边不再含该日记的版本。
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_entity_details WHERE entity_id=?"
            " OR entity_id=? OR entity_id IN (SELECT entity_id FROM sync_entity_sources WHERE source_id IN (?,?))",
            (diary["id"], revision["id"], diary["id"], revision["id"]),
        ).fetchone()[0] == 0
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_entity_details WHERE detail_json LIKE '%purge 前%'"
        ).fetchone()[0] == 0
        # 旧变化日志同样持久化过投影正文（draft 全文等），purge 必须按完整事务组
        # 清掉，不能只清详情/快照就把备份和磁盘里的旧正文留下。
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE projection_json LIKE '%purge 前%'"
        ).fetchone()[0] == 0
        # 提交后维护会物理回收失效快照及其正文副本；旧游标仍须明确失效。
        assert db._conn.execute(
            "SELECT 1 FROM sync_snapshots WHERE snapshot_id=?",
            (created["snapshot_id"],),
        ).fetchone() is None
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_items WHERE snapshot_id=?",
            (created["snapshot_id"],),
        ).fetchone()[0] == 0
        with pytest.raises(SyncProtocolError) as expired:
            service.read_changes(db, cursor=old_cursor)
        assert expired.value.code == "cursor_expired"
        # 墓碑与日期 generation 保留，新快照仍能看到删除证明。
        tomb = db._conn.execute(
            "SELECT lifecycle, tombstone_json FROM sync_entity_registry"
            " WHERE entity_type='diary' AND entity_id=?",
            (diary["id"],),
        ).fetchone()
        assert tomb["lifecycle"] == "deleted"
        assert json.loads(tomb["tombstone_json"])["committed_seq"] >= 1
        fresh = snapshots.create_snapshot(db, epoch=subject["epoch"], reason="rebuild_after_cursor_expired")
        assert any(i["entity_id"] == diary["id"] and i["lifecycle"] == "deleted"
                   for i in _all_items(db, fresh["snapshot_id"]))
    finally:
        db.close()


def test_content_only_purge_never_republishes_the_removed_body(tmp_path):
    db = Database(tmp_path / "content-only.db")
    try:
        marked = "合成正文：content_only 后不得再出现。"
        diary, revision = seed(db, body=marked)
        repo = SyncRepository(db)
        repo.ensure_read_model()
        db.purge_source(diary["id"], content_only=True)
        # 正文已清空；同步详情里不能留下旧正文（顺序修复后的关键回归）。
        assert db._conn.execute(
            "SELECT content FROM diaries WHERE id=?", (diary["id"],)
        ).fetchone()[0] == ""
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_entity_details WHERE detail_json LIKE ?",
            (f"%{marked}%",),
        ).fetchone()[0] == 0
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_entity_details WHERE entity_type='revision'"
            " AND entity_id=?",
            (revision["id"],),
        ).fetchone()[0] == 0
        diary_row = db._conn.execute(
            "SELECT lifecycle FROM sync_entity_registry"
            " WHERE entity_type='diary' AND entity_id=?",
            (diary["id"],),
        ).fetchone()
        assert diary_row["lifecycle"] == "withdrawn"
        projection = db._conn.execute(
            "SELECT projection_json FROM sync_projection WHERE entity_type='diary' AND entity_id=?",
            (diary["id"],),
        ).fetchone()
        assert json.loads(projection["projection_json"])["withdrawn"] is True
    finally:
        db.close()


def _all_items(db, snapshot_id: str) -> list[dict]:
    items: list[dict] = []
    cursor = None
    while True:
        page = snapshots.read_page(db, snapshot_id=snapshot_id, cursor=cursor)
        items.extend(page["items"])
        if not page["next_cursor"]:
            return items
        cursor = page["next_cursor"]


def test_source_stale_invalidates_bound_typed_answers_without_body(tmp_path):
    db = Database(tmp_path / "answer-stale.db")
    try:
        diary, revision = seed(db, body="合成正文：回答绑定来源。")
        segment = db._conn.execute(
            "SELECT segment_id FROM revision_segments WHERE revision_id=? LIMIT 1",
            (revision["id"],),
        ).fetchone()
        assert segment is not None
        now = now_iso()
        db._conn.execute(
            "INSERT INTO processing_runs(id, revision_id, owner_id, capture_mode,"
            " recipe_version, input_hash, status, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            ("run-synth-1", revision["id"], "pensieve", "freeform", "recipe-1",
             sha("合成正文：回答绑定来源。"), "preview_ready", now, now),
        )
        case_payload = {
            "case_id": "case-synth-1",
            "case_version": 1,
            "status": "needs_review",
            "field_evidence": {},
        }
        db._conn.execute(
            "INSERT INTO judgment_case_versions VALUES (?,?,?,?,?,?,?,?,?)",
            ("case-synth-1", 1, "pensieve", "lineage-1", "run-synth-1",
             json.dumps(case_payload, ensure_ascii=False, sort_keys=True),
             sha(json.dumps(case_payload, ensure_ascii=False, sort_keys=True)),
             "current", now),
        )
        db._conn.execute(
            "INSERT INTO judgment_dependencies(case_id, case_version, kind, revision_id, segment_id)"
            " VALUES (?,?,?,?,?)",
            ("case-synth-1", 1, "evidence", revision["id"], segment["segment_id"]),
        )
        answer_payload = {
            "answer": {
                "action": "select",
                "expected_case_version": 1,
                "question_id": "q-synth-1",
                "question_version": 1,
                "options_version": 1,
                "option_id": "o-synth-1",
            }
        }
        db._conn.execute(
            "INSERT INTO judgment_answers VALUES (?,?,?,?,?,?)",
            ("answer-synth-1", "case-synth-1", 1, "pensieve",
             json.dumps(answer_payload, ensure_ascii=False), now),
        )
        db._conn.commit()

        repo = SyncRepository(db)
        repo.ensure_read_model()
        answer_ref = None
        answer_row = db._conn.execute(
            "SELECT entity_version FROM sync_entity_registry"
            " WHERE entity_type='judgment_answer' AND entity_id='answer-synth-1'"
        ).fetchone()
        if answer_row is not None:
            answer_ref = detail_store.make_detail_ref(
                "judgment_answer", "answer-synth-1", answer_row["entity_version"]
            )
            # active answer 的详情按固定版本可读（先按 DetailChunk 重建正文）。
            assert read_detail_value(db, answer_ref)["answer"]["action"] == "select"

        db.mark_source_stale(diary_id=diary["id"])

        projection = db._conn.execute(
            "SELECT projection_json FROM sync_projection"
            " WHERE entity_type='judgment_answer' AND entity_id='answer-synth-1'"
        ).fetchone()
        assert projection is not None
        value = json.loads(projection["projection_json"])
        assert value["state"] == "invalidated"
        assert value["answer_ref"] is None
        # 失效 answer 的正文被清除：旧版本 ref 不可再读。
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_entity_details"
            " WHERE entity_type='judgment_answer' AND entity_id='answer-synth-1'"
        ).fetchone()[0] == 0
        if answer_ref is not None:
            with pytest.raises(detail_store.DetailUnavailable):
                service.read_detail(db, ref=answer_ref)
        # 变化日志里是 invalidate，不是普通 upsert，也没有投影省略。
        change = db._conn.execute(
            "SELECT operation, projection_json, projection_hash FROM sync_changes"
            " WHERE entity_type='judgment_answer' ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        assert change["operation"] == "invalidate"
        assert change["projection_json"] is not None
        assert change["projection_hash"]
        # 绑定案例同样失效（来源失效不重写历史本体，但外层版本推进）。
        case_projection = db._conn.execute(
            "SELECT projection_json FROM sync_projection"
            " WHERE entity_type='judgment_case' AND entity_id='case-synth-1'"
        ).fetchone()
        assert json.loads(case_projection["projection_json"])["source_state"] == "invalidated"
    finally:
        db.close()


def _seed_bound_case_and_answer(db: Database, diary: dict, revision: dict) -> None:
    """合成一个真实依赖链：revision → case → typed answer（不调用模型）。"""
    segment = db._conn.execute(
        "SELECT segment_id FROM revision_segments WHERE revision_id=? LIMIT 1",
        (revision["id"],),
    ).fetchone()
    assert segment is not None
    now = now_iso()
    body = db.get_diary(diary["id"])["content"]
    db._conn.execute(
        "INSERT INTO processing_runs(id, revision_id, owner_id, capture_mode,"
        " recipe_version, input_hash, status, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        ("run-bind-1", revision["id"], "pensieve", "freeform", "recipe-1",
         sha(body), "preview_ready", now, now),
    )
    case_payload = {
        "case_id": "case-bind-1",
        "case_version": 1,
        "status": "needs_review",
        "field_evidence": {},
    }
    db._conn.execute(
        "INSERT INTO judgment_case_versions VALUES (?,?,?,?,?,?,?,?,?)",
        ("case-bind-1", 1, "pensieve", "lineage-1", "run-bind-1",
         json.dumps(case_payload, ensure_ascii=False, sort_keys=True),
         sha(json.dumps(case_payload, ensure_ascii=False, sort_keys=True)),
         "current", now),
    )
    db._conn.execute(
        "INSERT INTO judgment_dependencies(case_id, case_version, kind, revision_id, segment_id)"
        " VALUES (?,?,?,?,?)",
        ("case-bind-1", 1, "evidence", revision["id"], segment["segment_id"]),
    )
    answer_payload = {
        "answer": {
            "action": "select",
            "expected_case_version": 1,
            "question_id": "q-bind-1",
            "question_version": 1,
            "options_version": 1,
            "option_id": "o-bind-1",
        }
    }
    db._conn.execute(
        "INSERT INTO judgment_answers VALUES (?,?,?,?,?,?)",
        ("answer-bind-1", "case-bind-1", 1, "pensieve",
         json.dumps(answer_payload, ensure_ascii=False), now),
    )
    db._conn.commit()


def test_bootstrap_never_revives_invalidated_answer_or_deleted_revision(tmp_path):
    """首次 ensure 必须沿用已冻结的失效/删除事实，不能把私密正文重新发布。"""
    marked = "合成正文：失效之后才首次建立读模型。"
    db = Database(tmp_path / "bootstrap-safety.db")
    try:
        diary, revision = seed(db, body=marked)
        _seed_bound_case_and_answer(db, diary, revision)
        # 先失效、后首次 ensure（关键顺序）：旧实现在这里把 answer 改回 active
        # 并重建旧私密详情。
        db.mark_source_stale(diary_id=diary["id"])
        state = SyncRepository(db).ensure_read_model()
        assert state["ready"] is True
        answer = db._conn.execute(
            "SELECT lifecycle, entity_version FROM sync_entity_registry"
            " WHERE entity_type='judgment_answer' AND entity_id='answer-bind-1'"
        ).fetchone()
        assert answer["lifecycle"] == "invalidated"
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_entity_details"
            " WHERE entity_type='judgment_answer' AND entity_id='answer-bind-1'"
        ).fetchone()[0] == 0
        projection = json.loads(db._conn.execute(
            "SELECT projection_json FROM sync_projection"
            " WHERE entity_type='judgment_answer' AND entity_id='answer-bind-1'"
        ).fetchone()["projection_json"])
        assert projection["state"] == "invalidated"
        assert projection["answer_ref"] is None
        # 失效回答的私密正文不得被基线重新写进判断域详情（日记/草稿/修订
        # 仍拥有自己的正文，属于其用户的正常可见内容，不在本断言范围）。
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_entity_details"
            " WHERE entity_type IN ('judgment_answer','judgment_case')"
            " AND detail_json LIKE ?",
            (f"%{marked}%",),
        ).fetchone()[0] == 0
    finally:
        db.close()


def test_direct_purge_clears_typed_answer_details_before_cascade(tmp_path):
    """不先撤回、直接 purge：case→answer 传递闭包仍要清掉旧回答正文与引用。"""
    marked = "合成正文：直接 purge 的回答。"
    db = Database(tmp_path / "purge-answer.db")
    try:
        diary, revision = seed(db, body=marked)
        _seed_bound_case_and_answer(db, diary, revision)
        repo = SyncRepository(db)
        repo.ensure_read_model()
        answer_row = db._conn.execute(
            "SELECT entity_version FROM sync_entity_registry"
            " WHERE entity_type='judgment_answer' AND entity_id='answer-bind-1'"
        ).fetchone()
        assert answer_row is not None
        old_ref = detail_store.make_detail_ref(
            "judgment_answer", "answer-bind-1", int(answer_row["entity_version"])
        )
        assert read_detail_value(db, old_ref)["answer"]["action"] == "select"

        db.purge_source(diary["id"])

        # 业务行已随 case 外键 cascade 删除，但同步侧不能留下可读旧详情。
        assert db._conn.execute(
            "SELECT COUNT(*) FROM judgment_answers WHERE id='answer-bind-1'"
        ).fetchone()[0] == 0
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_entity_details"
            " WHERE entity_type='judgment_answer' AND entity_id='answer-bind-1'"
        ).fetchone()[0] == 0
        with pytest.raises(detail_store.DetailUnavailable):
            service.read_detail(db, ref=old_ref)
        state = db._conn.execute(
            "SELECT lifecycle, tombstone_json FROM sync_entity_registry"
            " WHERE entity_type='judgment_answer' AND entity_id='answer-bind-1'"
        ).fetchone()
        # 业务行已随 case cascade 删除：安全投影是“失效 + 无正文永久墓碑”，
        # 不是继续可读的旧 active 详情。
        assert state["lifecycle"] == "invalidated"
        tombstone = json.loads(state["tombstone_json"])
        assert tombstone["entity_id"] == "answer-bind-1"
        assert tombstone["committed_seq"] >= 1
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_projection"
            " WHERE entity_type='judgment_answer' AND entity_id='answer-bind-1'"
        ).fetchone()[0] == 0
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE projection_json LIKE ?",
            (f"%{marked}%",),
        ).fetchone()[0] == 0
    finally:
        db.close()


def test_purge_keeps_content_free_receipt_proof(tmp_path):
    """purge 清正文时必须保留最小无正文提交/去重证明，不能整行删除回执。

    冻结契约要求目标后来被删除时，同键重试仍返回 applied=true 的原提交证明；
    回执的 result_json 可能含正文，所以只清正文（applied/result_version/
    committed_seq 保留）。本用例只覆盖 purge 对已存回执的保留，不证明 POST 提交；
    回执的这份证明不能随 purge 丢掉。
    """
    db = Database(tmp_path / "receipts.db")
    try:
        marked = "合成回执正文：purge 后不得保留。"
        diary, _ = seed(db, body=marked)
        repo = SyncRepository(db)
        meta = repo.metadata()
        repo.ensure_read_model()
        committed_seq = int(
            db._conn.execute("SELECT MAX(seq) FROM sync_changes").fetchone()[0]
        )
        with db.transaction():
            db._conn.execute(
                "INSERT INTO sync_operation_receipts("
                " op_id, owner_id, request_hash, state, result_json, entity_type,"
                " entity_id, entity_version, committed_seq, epoch, applied,"
                " created_at, updated_at"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "op-proof-1",
                    meta["owner_id"],
                    sha("request"),
                    "applied",
                    json.dumps({"preview": marked}, ensure_ascii=False),
                    "draft",
                    diary["id"],
                    1,
                    committed_seq,
                    meta["epoch"],
                    1,
                    now_iso(),
                    now_iso(),
                ),
            )

        db.purge_source(diary["id"])

        row = db._conn.execute(
            "SELECT * FROM sync_operation_receipts WHERE op_id='op-proof-1'"
        ).fetchone()
        assert row is not None, "已提交回执的最小去重证明被整行删除"
        assert marked not in row["result_json"]
        proof = json.loads(row["result_json"])
        assert proof["applied"] is True
        assert proof["result_version"] == 1
        assert proof["committed_seq"] == committed_seq
        assert row["request_hash"] == sha("request")
        assert row["committed_seq"] == committed_seq
    finally:
        db.close()


def _nested_candidate_item(db: Database, *, candidate_id: str, body: str,
                           date: str = "2026-10-18") -> tuple[dict, dict, dict]:
    """真实业务入口构造 accepted candidate → personal_item（不手写 wire/sync 行）。"""
    from server import dataset_service, personal

    diary = db.insert_diary(date, body)
    revision = db.create_revision(diary["id"], body, template_version="freeform")
    candidate_input = personal.validate_candidate(
        {
            "id": candidate_id,
            "kind": "preference",
            "statement_type": "explicit_statement",
            "payload": {"topic": "环境", "preferred": "安静"},
            "evidence": [{"quote": "安静", "span": [0, 2]}],
            "review_status": "proposed",
        }
    )
    assert len(db.insert_candidates(revision["id"], [candidate_input])) == 1
    candidate = next(c for c in db.list_candidates() if c["id"] == candidate_id)
    item = dataset_service.approve(db, candidate)
    return candidate, item, revision


def _accepted_candidate_projection(db: Database, candidate_id: str) -> tuple[int, dict]:
    row = db._conn.execute(
        "SELECT entity_version, projection_json FROM sync_projection"
        " WHERE owner_id='pensieve' AND entity_type='candidate' AND entity_id=?",
        (candidate_id,),
    ).fetchone()
    assert row is not None and row["projection_json"]
    project = json.loads(row["projection_json"])
    assert project["state"] == "accepted" and project["item_ref"]
    return int(row["entity_version"]), project


def _has_detail(db: Database, key: tuple[str, str, int]) -> int:
    return db._conn.execute(
        "SELECT COUNT(*) FROM sync_entity_details WHERE owner_id='pensieve'"
        " AND entity_type=? AND entity_id=? AND entity_version=?",
        key,
    ).fetchone()[0]


def _draft_versions(db: Database, diary_id: str, table: str) -> set[int]:
    """合成草稿各固定版本在指定同步表里的实体版本集合（表名只接受两个常量）。"""
    assert table in {"sync_entity_details", "sync_changes"}
    return {
        int(row[0])
        for row in db._conn.execute(
            f"SELECT entity_version FROM {table} WHERE owner_id='pensieve'"
            " AND entity_type='draft' AND entity_id=?",
            (diary_id,),
        )
    }


def test_projection_release_after_purged_log_reclaims_old_current_detail(
    tmp_path, monkeypatch
):
    """退出当前投影的前一固定版本必须被显式唤醒，即使它的日志早已按组删除。

    回归 T14 Root 真实失败：A 草稿写到 64 版（全部仍在保留窗口内），同一外层
    transaction 再写 A65 与无关的 B 更新；``purge_source(B)`` 按契约删掉整个混合
    事务组，把 A65 的日志也一起带走，但 A65 仍是当前投影、原 bytes 必须继续
    可读。随后真实 ``save_draft(A66)``：A65 退出当前投影，此时它既没有可淘汰的
    日志（已随 B 删除），也不在最旧 64 版的写区窗口内，于是永久漏回收。

    修复点必须在替换当前投影的**同一事务**登记前一固定版本；这里只推进维护
    时钟并调用真实读侧 hook，不手写队列、不改预算、不伪造同步行。
    """
    db = Database(tmp_path / "projection-release.db")
    try:
        SyncRepository(db).ensure_read_model()
        a = db.insert_diary("2026-10-17", "合成 A 日记初稿。")
        b = db.insert_diary("2026-10-18", "合成待清除 B 日记初稿。")
        draft = db.get_draft(a["id"])
        assert draft is not None and draft["draft_version"] == 1
        for version in range(2, 65):
            draft = db.save_draft(
                a["id"],
                f"合成 A 受保护历史草稿 {version}。",
                expected_version=draft["draft_version"],
            )
            assert draft["draft_version"] == version
        old_prefix = set(range(1, 65))
        assert _draft_versions(db, a["id"], "sync_entity_details") == old_prefix
        assert old_prefix <= _draft_versions(db, a["id"], "sync_changes")

        # 同一个外层事务组里既有 A65 也有无关 B 的真实业务更新。
        with db.transaction():
            draft = db.save_draft(
                a["id"],
                "合成 A 第 65 版：独立于 B 的旧当前正文。",
                expected_version=draft["draft_version"],
            )
            assert db.update_diary(b["id"], "合成 B 真实更新后待清除正文。") is not None
        assert draft["draft_version"] == 65
        group_row = db._conn.execute(
            "SELECT group_id FROM sync_changes WHERE owner_id='pensieve'"
            " AND entity_type='draft' AND entity_id=? AND entity_version=65",
            (a["id"],),
        ).fetchone()
        assert group_row is not None
        group_id = group_row["group_id"]
        members = db._conn.execute(
            "SELECT entity_type, entity_id, group_size FROM sync_changes"
            " WHERE owner_id='pensieve' AND group_id=?",
            (group_id,),
        ).fetchall()
        assert any(
            m["entity_type"] == "diary" and m["entity_id"] == b["id"] for m in members
        ), "A65 与 B 必须落在同一个真实事务组"
        assert all(m["group_size"] == len(members) for m in members)

        old_ref = detail_store.make_detail_ref("draft", a["id"], 65)
        old_value = read_detail_value(db, old_ref)
        assert old_value["body"] == draft["body"]

        # 真实 purge 删掉整个混合组（含 A65 日志），A65 仍是当前投影。
        db.purge_source(b["id"])
        assert db.get_diary(b["id"]) is None and db.get_draft(b["id"]) is None
        assert db.get_draft(a["id"])["body"] == draft["body"]
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE owner_id='pensieve' AND group_id=?",
            (group_id,),
        ).fetchone()[0] == 0
        assert 65 not in _draft_versions(db, a["id"], "sync_changes")
        assert read_detail_value(db, old_ref) == old_value

        # A65 退出当前投影：前 64 版仍在窗口内，固定 64 行写区看不到它。
        current = db.save_draft(
            a["id"], "合成 A 第 66 版：保留的真正当前正文。", expected_version=65
        )
        assert current["draft_version"] == 66
        assert old_prefix <= _draft_versions(db, a["id"], "sync_entity_details")
        assert old_prefix <= _draft_versions(db, a["id"], "sync_changes")
        current_ref = detail_store.make_detail_ref("draft", a["id"], 66)
        current_value = read_detail_value(db, current_ref)
        assert current_value["body"] == current["body"]
        before = SyncRepository(db).read_state()

        future = datetime.now(timezone.utc) + timedelta(days=91)
        monkeypatch.setattr(retention, "_now", lambda: future)
        for _ in range(8):
            service.state(db)

        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE owner_id='pensieve'"
        ).fetchone()[0] == 0
        assert not (old_prefix & _draft_versions(db, a["id"], "sync_entity_details"))
        assert read_detail_value(db, current_ref) == current_value
        assert (
            db.get_draft(a["id"])["body"] == current["body"]
            and db.get_diary(a["id"]) is not None
        )
        after = SyncRepository(db).read_state()
        assert after["published_seq"] == before["published_seq"]
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_gc_candidates WHERE owner_id='pensieve'"
        ).fetchone()[0] == 0
        assert retention.maintenance_due(db) is False
        assert _has_detail(db, ("draft", a["id"], 65)) == 0, (
            "旧当前版本退出投影后必须被回收，不能因日志已随无关 purge 删除而滞留"
        )
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_entity_sources WHERE owner_id='pensieve'"
            " AND entity_type='draft' AND entity_id=? AND entity_version=65",
            (a["id"],),
        ).fetchone()[0] == 0
    finally:
        db.close()


def test_last_nested_reference_release_finishes_detail_gc_on_read_hooks(
    tmp_path, monkeypatch
):
    """最后一条嵌套引用消失后，目标必须重新被唤醒并最终回收。

    回归 T14 真实失败：accepted candidate 的旧 outerV 指向旧 item 版本，日志整组
    淘汰把两个旧版本放进同一维护批；批内先删 candidate（连带删它的 ref 行）后，
    目标仍用批次开始时预计算的 ``unreferenced=False`` 被无条件出队，最终永久
    留下旧正文。这里只推进维护时钟并调用读侧 hook，不加新业务写、不放宽预算。
    """
    from server import personal

    db = Database(tmp_path / "nested-last-reference.db")
    try:
        SyncRepository(db).ensure_read_model()
        body = "安静的环境适合这份合成记录。"
        candidate_id = "cand-nested-last-ref"
        candidate, item, _ = _nested_candidate_item(db, candidate_id=candidate_id, body=body)

        old_candidate_v, old_projection = _accepted_candidate_projection(db, candidate_id)
        old_item_ref = old_projection["item_ref"]
        old_item_key = detail_store.parse_detail_ref(old_item_ref)
        assert old_item_key[:2] == ("personal_item", item["id"])
        old_item_value = read_detail_value(db, old_item_ref)
        old_candidate_ref = detail_store.make_detail_ref(
            "candidate", candidate_id, old_candidate_v
        )
        read_detail_value(db, old_candidate_ref)

        revised = personal.validate_dataset_item(
            {**item, "display_text": "合成当前显示：继续偏好安静"}
        )
        db.upsert_dataset_item(revised)
        item_row = db._conn.execute(
            "SELECT entity_version FROM sync_projection WHERE owner_id='pensieve'"
            " AND entity_type='personal_item' AND entity_id=?",
            (item["id"],),
        ).fetchone()
        new_item_ref = detail_store.make_detail_ref(
            "personal_item", item["id"], int(item_row["entity_version"])
        )
        new_item_value = read_detail_value(db, new_item_ref)
        assert new_item_ref != old_item_ref
        assert new_item_value["display_text"] == revised["display_text"]

        # 真实业务 API 重新发布当前确认状态（candidate 进入更高 outerV 并改指新 item）。
        assert db.set_candidate_status(candidate_id, "approved")
        current_v, current_projection = _accepted_candidate_projection(db, candidate_id)
        assert current_v > old_candidate_v
        assert current_projection["item_ref"] == new_item_ref
        current_candidate_ref = detail_store.make_detail_ref(
            "candidate", candidate_id, current_v
        )
        current_candidate_value = read_detail_value(db, current_candidate_ref)
        # 淘汰前旧 ref 必须仍是原 bytes，不能被重绑到 latest。
        assert read_detail_value(db, old_item_ref) == old_item_value

        historical = {
            tuple(row)
            for row in db._conn.execute(
                "SELECT entity_type, entity_id, entity_version FROM sync_entity_details"
                " WHERE owner_id='pensieve'"
            )
        }
        current = {
            tuple(row)
            for row in db._conn.execute(
                "SELECT entity_type, entity_id, entity_version FROM sync_projection"
                " WHERE owner_id='pensieve'"
            )
        }
        assert ("candidate", candidate_id, old_candidate_v) in historical - current
        assert old_item_key in historical - current

        future = datetime.now(timezone.utc) + timedelta(days=91)
        monkeypatch.setattr(retention, "_now", lambda: future)
        for _ in range(8):
            service.state(db)

        assert read_detail_value(db, current_candidate_ref) == current_candidate_value
        assert read_detail_value(db, new_item_ref) == new_item_value
        assert _has_detail(db, ("candidate", candidate_id, old_candidate_v)) == 0
        assert _has_detail(db, old_item_key) == 0
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_detail_refs WHERE owner_id='pensieve'"
            " AND source_type='candidate' AND source_id=? AND source_version=?",
            (candidate_id, old_candidate_v),
        ).fetchone()[0] == 0
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_entity_sources WHERE owner_id='pensieve'"
            " AND entity_type=? AND entity_id=? AND entity_version=?",
            old_item_key,
        ).fetchone()[0] == 0
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_gc_candidates WHERE owner_id='pensieve'"
        ).fetchone()[0] == 0
        with pytest.raises(detail_store.DetailUnavailable):
            service.read_detail(db, ref=old_item_ref, chunk=0)
        assert retention.maintenance_due(db) is False
    finally:
        db.close()


def test_interrupted_nested_ref_backfill_is_retried_without_full_rescan(tmp_path):
    """迁移 9 已提交但 Python 回填未完成时，下次启动必须重试并写完成标记。

    迁移版本号与“引用索引已重建”不是同一个原子完成点：进程在两步之间退出后，
    只看迁移版本就会永久跳过回填，而迁移 9 已把全部详情登记进 GC 队列。这里
    只清派生索引与完成标记（真实中断不会改动业务行与持久投影/日志），验证
    重启从**冻结投影与保留日志**重建边、写标记，并且之后的启动不再全库重扫。
    """
    from server import personal

    path = tmp_path / "interrupted-backfill.db"
    db = Database(path)
    SyncRepository(db).ensure_read_model()
    body = "安静的环境适合这份合成记录。"
    candidate_id = "cand-interrupted-backfill"
    candidate, item, _ = _nested_candidate_item(db, candidate_id=candidate_id, body=body)
    old_candidate_v, old_projection = _accepted_candidate_projection(db, candidate_id)
    old_item_ref = old_projection["item_ref"]
    old_item_key = detail_store.parse_detail_ref(old_item_ref)
    revised = personal.validate_dataset_item(
        {**item, "display_text": "合成当前显示：继续偏好安静"}
    )
    db.upsert_dataset_item(revised)
    assert db.set_candidate_status(candidate_id, "approved")
    current_v, current_projection = _accepted_candidate_projection(db, candidate_id)
    assert current_v > old_candidate_v
    # 模拟“迁移 9 已记录、Python 回填未执行”：只清派生索引与完成标记。
    with db.transaction():
        db._conn.execute("DELETE FROM sync_detail_refs")
        db._conn.execute("DELETE FROM sync_runtime_state")
    assert detail_store.nested_refs_ready(db._conn) is False
    db.close()

    db = Database(path)
    assert detail_store.nested_refs_ready(db._conn) is True, "重启必须重试回填并写完成标记"
    # 旧边只存在于该版本的固定日志投影里：重试必须真的重建它（不是空标记）。
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_detail_refs WHERE owner_id='pensieve'"
        " AND source_type='candidate' AND source_id=? AND source_version=?"
        " AND ref_type=? AND ref_id=? AND ref_version=?",
        (candidate_id, old_candidate_v, old_item_key[0], old_item_key[1], old_item_key[2]),
    ).fetchone()[0] == 1
    marker_at = db._conn.execute(
        "SELECT updated_at FROM sync_runtime_state WHERE key=?",
        (detail_store.NESTED_REFS_STATE_KEY,),
    ).fetchone()[0]
    # 回填后仍有效引用保持可读，并且标记存在时重复打开不再重扫。
    assert read_detail_value(db, old_item_ref)
    db.close()
    db = Database(path)
    try:
        assert db._conn.execute(
            "SELECT updated_at FROM sync_runtime_state WHERE key=?",
            (detail_store.NESTED_REFS_STATE_KEY,),
        ).fetchone()[0] == marker_at, "标记存在时构造器不应再次全库重扫引用"
    finally:
        db.close()


def test_destructive_detail_gc_waits_for_completed_nested_ref_backfill(tmp_path):
    """引用索引未完整时维护不得删除详情；回填完成后同一候选才被回收。

    真实候选/条目留在这里做正控：标记缺失时连**确实无引用**的详情也不能删
    （索引不完整就无法证明它真的无引用）；重启完成回填、写下标记后，同一份
    无引用详情由维护轮正常回收。不改预算、不手改引用表里的业务边。
    """
    path = tmp_path / "guard-before-gc.db"
    db = Database(path)
    SyncRepository(db).ensure_read_model()
    orphan_key = ("question", "q-orphan-guard", 1)
    with db.transaction():
        detail_store.store_capture(
            db._conn,
            owner_id="pensieve",
            entity_type=orphan_key[0],
            entity_id=orphan_key[1],
            entity_version=orphan_key[2],
            lifecycle="skipped",
            detail={"entity_type": "question", "question_version": 1},
            sources=[],
            captured_at=now_iso(),
        )
        detail_store.queue_all_details(db._conn)
        db._conn.execute("DELETE FROM sync_runtime_state")
    assert detail_store.nested_refs_ready(db._conn) is False
    blocked = retention.sweep(db)
    assert blocked["details"] == 0
    assert _has_detail(db, orphan_key) == 1, "引用索引不完整时禁止破坏性详情 GC"
    db.close()

    db = Database(path)
    try:
        assert detail_store.nested_refs_ready(db._conn) is True
        collected = retention.sweep(db)
        assert collected["details"] >= 1
        assert _has_detail(db, orphan_key) == 0
    finally:
        db.close()


def test_write_zone_reclaim_scans_a_bounded_candidate_window(tmp_path):
    """写区回收的候选集先有界，且不再按实体全部历史做无界队列入队。

    回归 T14 静态缺口：旧实现先按 ``NOT refs`` 过滤再 ``LIMIT``（实体有 N 个
    仍有引用的旧版本时，0 命中也要逐版检查 N 条），命中上限后又 ``INSERT …
    SELECT`` 该实体的**全部**版本。这里用 100 个无引用的固定版本详情（模块级
    真实捕获入口，不伪造投影/引用）验证单次调用的候选窗口恒为
    ``MAX_ENTITY_RECLAIM_ROWS``，且不会把整个实体灌进维护队列。
    """
    owner = "pensieve"
    limit = detail_store.MAX_ENTITY_RECLAIM_ROWS
    db = Database(tmp_path / "bounded-write-zone.db")
    try:
        SyncRepository(db).ensure_read_model()
        with db.transaction():
            for version in range(1, 101):
                detail_store.store_capture(
                    db._conn,
                    owner_id=owner,
                    entity_type="question",
                    entity_id="q-bounded-window",
                    entity_version=version,
                    lifecycle="skipped",
                    detail={"entity_type": "question", "question_version": version},
                    sources=[],
                    captured_at=now_iso(),
                )
        with db.transaction():
            removed = detail_store.reclaim_entity_detail_versions(
                db._conn,
                owner_id=owner,
                entity_type="question",
                entity_id="q-bounded-window",
            )
            queued = db._conn.execute(
                "SELECT COUNT(*) FROM sync_gc_candidates WHERE owner_id=?", (owner,)
            ).fetchone()[0]
        assert removed == limit, "单次写区回收的候选数必须等于有界窗口"
        assert queued == 0, "命中窗口上限时不得把该实体全部版本塞进 GC 队列"
        with db.transaction():
            removed_again = detail_store.reclaim_entity_detail_versions(
                db._conn,
                owner_id=owner,
                entity_type="question",
                entity_id="q-bounded-window",
            )
        assert removed_again == 100 - limit, "下一次写区调用必须能继续前进"
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_entity_details WHERE owner_id=? AND entity_type='question'"
            " AND entity_id='q-bounded-window'",
            (owner,),
        ).fetchone()[0] == 0
    finally:
        db.close()
