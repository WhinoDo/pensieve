"""T13：全部写入口的同步日志与版本围栏。

覆盖 `docs/reviews/android-native/write-path-inventory.md`（T01）的写入口清单：

1. 每种路径验证业务变化与 `sync_changes` 同事务（参数化 `test_inventory_path_is_journaled`）；
2. 独立 `entity_version`：来源失效即使业务版本不变也递增；
3. 无版本/过期版本写入被拒绝且不落库，当前版本正向操作成功；
4. 后台完成、导入、更正、撤回、删除与失败回滚；
5. 运行中 FastAPI 的 `app.openapi()` 与提交的 `frontend/openapi.json` 漂移断言
   （T12 独审 N1：不能只读静态旧 spec 自证一致）。

只用合成数据与临时数据库，不读 data/pensieve.db、真实日记、备份或导出数据。
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from server.judgments.repository import JudgmentRepository
from server.main import create_app
from tests.test_agentjev import fill_gold
from tests.test_api import make_row

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = """【开头】
日期：2026-09-28
一句话：同步写入口覆盖。

【状态】
精力：好
心情：平静

【内容】
我平时喜欢安静的工作环境，今天也按这个偏好安排了工位。
"""


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=tmp_path / "sync-writes.db", auth_password="pw")
    with TestClient(app) as c:
        app.state.job_worker.stop()
        c.post("/api/login", json={"password": "pw"})
        yield c


# —— 同步日志断言工具 ————————————————————————————————


def journal_rows(db, entity_type: str, entity_id: str):
    return db._conn.execute(
        "SELECT * FROM sync_changes WHERE owner_id='pensieve' AND entity_type=? AND entity_id=?"
        " ORDER BY seq",
        (entity_type, entity_id),
    ).fetchall()


def assert_journaled(db, entity_type: str, entity_id: str, *, lifecycle: str | None = None):
    rows = journal_rows(db, entity_type, entity_id)
    assert rows, f"{entity_type}:{entity_id} 没有同步日志"
    latest = rows[-1]
    registry = db._conn.execute(
        "SELECT * FROM sync_entity_registry WHERE owner_id='pensieve' AND entity_type=? AND entity_id=?",
        (entity_type, entity_id),
    ).fetchone()
    assert registry is not None
    assert int(registry["entity_version"]) == int(latest["entity_version"])
    assert int(registry["committed_seq"]) == int(latest["seq"])
    assert int(latest["group_size"]) >= 1
    if lifecycle is not None:
        assert latest["lifecycle"] == lifecycle
    return latest


def ensure(client: TestClient, diary_date: str = "2026-09-28") -> dict:
    response = client.post("/api/diaries/ensure", json={"diary_date": diary_date})
    assert response.status_code == 201, response.text
    return response.json()


def seed_item(db, diary_id: str, item_id: str = "item-1", *, version: int = 1,
              status: str = "approved") -> dict:
    diary = db.get_diary(diary_id)
    revisions = db.list_revisions(diary_id)
    revision_id = revisions[-1]["id"] if revisions else db.create_revision(
        diary_id, SAMPLE, template_version="t"
    )["id"]
    item = {
        "id": item_id,
        "logical_id": f"l-{item_id}",
        "item_version": version,
        "kind": "fact",
        "payload": {"statement": "x"},
        "display_text": item_id,
        "status": status,
        "source": {"diary_id": diary["id"], "revision_id": revision_id},
        "content_hash": f"h-{item_id}",
        "memory_eligible": False,
        "export_eligible": True,
    }
    db.upsert_dataset_item(item)
    return item


def make_case(db, diary_id: str) -> dict:
    """构造一个合法的未确认判断案例（与 test_judgment_cases 同 fixture）。"""
    raw = json.loads((ROOT / "tests/fixtures/judgment/source.json").read_text(encoding="utf-8"))["raw_text"]
    revision = db.create_revision(diary_id, raw, template_version="test")
    repo = JudgmentRepository(db)
    segment = repo.map_segment(owner_id="pensieve", revision_id=revision["id"], start=0, end=len(raw))
    run = repo.create_run(owner_id="pensieve", revision_id=revision["id"],
                          capture_mode="freeform", recipe_version="test/1")
    case = json.loads((ROOT / "tests/fixtures/judgment/native-choice.json").read_text(encoding="utf-8"))
    case.update(owner_id="pensieve", label=None, status="needs_review")
    for refs in case["field_evidence"].values():
        for ref in refs:
            ref.update(revision_id=revision["id"], segment_id=segment)
    stored = repo.save_case(case, owner_id="pensieve", run_id=run["id"], expected_version=0)
    return {"case": case, "stored": stored, "revision": revision, "run": run, "repo": repo}


# —— 1. 参数化覆盖 T01 写入口清单 ——————————————————————

INVENTORY = (
    "diary_create",
    "diary_update",
    "diary_submit",
    "diary_today_backfill",
    "draft_save",
    "capture",
    "operations_capture",
    "candidate_insert",
    "candidate_review",
    "question_answer",
    "item_supersede",
    "item_revoke",
    "diary_withdraw",
    "diary_purge",
    "diary_delete",
    "records_legacy_put",
    "import_apply",
    "judgment_case_save",
    "judgment_answer",
    "judgment_review",
    "dataset_export_create",
    "legacy_cli_migration",
    "extract",
    "item_review",
    "questions_generate",
    "processing_retry",
)


def _path_diary_create(client):
    db = client.app.state.db
    diary = client.post("/api/diaries", json={"diary_date": "2026-09-28", "content": SAMPLE}).json()
    assert_journaled(db, "diary", diary["id"], lifecycle="active")
    assert_journaled(db, "draft", diary["id"], lifecycle="active")


def _path_diary_update(client):
    db = client.app.state.db
    diary = ensure(client)
    response = client.put(
        f"/api/diaries/{diary['id']}",
        json={"content": SAMPLE + "\n补充。", "expected_version": diary["version"]},
    )
    assert response.status_code == 200, response.text
    assert_journaled(db, "diary", diary["id"], lifecycle="active")
    assert_journaled(db, "draft", diary["id"], lifecycle="active")
    revisions = db.list_revisions(diary["id"])
    assert revisions and db.get_revision(revisions[-1]["id"])["raw_text"].endswith("补充。")
    assert_journaled(db, "revision", revisions[-1]["id"], lifecycle="active")


def _path_diary_submit(client):
    db = client.app.state.db
    diary = ensure(client)
    response = client.post(
        f"/api/diaries/{diary['id']}/submit",
        json={"body": SAMPLE, "expected_version": diary["draft"]["draft_version"]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert_journaled(db, "revision", body["revision_id"], lifecycle="active")
    assert_journaled(db, "draft", diary["id"], lifecycle="active")
    assert_journaled(db, "diary", diary["id"], lifecycle="active")


def seed_legacy_diary(db, diary_date: str = "2026-09-28", content: str = SAMPLE) -> str:
    """pre-T13 `b99` 在 save_draft 入口中断后的持久形状：只有日记正文行。

    旧 `insert_diary` 先提交日记行、再调用 `save_draft`；中途中断就留下
    「正文存在/无草稿/无同步登记/无活动事务」。这里按同一列集合直接写业务行，
    不通过删除新库的草稿或登记行伪造该状态。
    """
    diary_id = f"diary-{uuid.uuid4().hex[:12]}"
    now = "2026-09-28T08:00:00+00:00"
    with db._lock:
        db._conn.execute(
            "INSERT INTO diaries(id, diary_date, content, created_at, updated_at)"
            " VALUES (?,?,?,?,?)",
            (diary_id, diary_date, content, now, now),
        )
        db._commit()
    return diary_id


def _path_diary_today_backfill(client):
    """GET /api/diaries/today 的草稿补建是写入口：同事务登记且不跳版本。"""
    db = client.app.state.db
    diary_id = seed_legacy_diary(db, "2026-09-28")
    before = len(journal_rows(db, "draft", diary_id))
    assert before == 0
    assert db.get_draft(diary_id) is None
    response = client.get("/api/diaries/today?diary_date=2026-09-28")
    assert response.status_code == 200, response.text
    assert response.json()["draft"]["body"] == SAMPLE
    rows = journal_rows(db, "draft", diary_id)
    assert len(rows) == before + 1  # 补建登记一次
    assert_journaled(db, "draft", diary_id, lifecycle="active")


def _path_draft_save(client):
    db = client.app.state.db
    diary = ensure(client)
    response = client.put(
        f"/api/diaries/{diary['id']}/draft",
        json={"body": SAMPLE, "expected_version": diary["draft"]["draft_version"]},
    )
    assert response.status_code == 200, response.text
    assert_journaled(db, "draft", diary["id"], lifecycle="active")


def _path_capture(client):
    db = client.app.state.db
    diary = ensure(client)
    response = client.post(
        f"/api/diaries/{diary['id']}/capture",
        json={
            "body": SAMPLE,
            "capture_mode": "freeform",
            "expected_version": diary["draft"]["draft_version"],
            "idempotency_key": uuid.uuid4().hex,
            "accepted_spans": [],
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert_journaled(db, "revision", body["revision_id"], lifecycle="active")
    assert_journaled(db, "draft", diary["id"], lifecycle="active")
    assert_journaled(db, "diary", diary["id"], lifecycle="active")


def _path_operations_capture(client):
    """T15 ops capture：真实操作信封提交，复用旧 /capture 的领域函数。"""
    db = client.app.state.db
    diary = ensure(client)
    epoch = client.get("/api/mobile-sync/capabilities").json()["epoch"]
    response = client.post("/api/mobile-sync/operations", json={
        "contract_version": "pensieve-mobile-sync/1",
        "epoch": epoch,
        "operations": [{
            "op_id": "op-inventory-capture",
            "type": "capture",
            "entity_id": diary["id"],
            "expected_version": diary["draft"]["draft_version"],
            "client_entity_id": None,
            "diary_date": None,
            "diary_generation": None,
            "payload": {
                "body": SAMPLE + "\n整理提交。",
                "capture_mode": "freeform",
                "accepted_spans": [],
            },
            "depends_on": [],
        }],
    })
    assert response.status_code == 200, response.text
    result = response.json()["results"][0]
    assert result["state"] == "applied", result
    receipt = result["receipt"]
    assert receipt["entity_ref"] == {"entity_type": "draft", "entity_id": diary["id"]}
    assert receipt["revision_id"] and receipt["run_id"]
    assert receipt["client_entity_id"] is None
    assert_journaled(db, "revision", receipt["revision_id"], lifecycle="active")
    assert_journaled(db, "draft", diary["id"], lifecycle="active")
    assert_journaled(db, "diary", diary["id"], lifecycle="active")


def _path_candidate_insert(client):
    """后台 extract 完成的落点：insert_candidates 必须登记候选。"""
    db = client.app.state.db
    diary = ensure(client)
    revision = db.create_revision(diary["id"], SAMPLE, template_version="t")
    inserted = db.insert_candidates(
        revision["id"],
        [{"id": "cand-sync-1", "kind": "preference", "statement_type": "explicit_statement",
          "payload": {"topic": "环境"}, "evidence": [{"quote": "安静", "span": [0, 2]}],
          "review_status": "proposed"}],
    )
    assert inserted
    assert_journaled(db, "candidate", "cand-sync-1", lifecycle="proposed")


def _path_candidate_review(client):
    db = client.app.state.db
    diary = ensure(client)
    revision = db.create_revision(diary["id"], SAMPLE, template_version="t")
    db.insert_candidates(
        revision["id"],
        [{"id": "cand-sync-2", "kind": "preference", "statement_type": "explicit_statement",
          "payload": {"topic": "环境", "preferred": "安静"},
          "evidence": [{"quote": "安静", "span": [0, 2]}],
          "review_status": "proposed"}],
    )
    version = next(c["entity_version"] for c in db.list_candidates() if c["id"] == "cand-sync-2")
    response = client.post(
        "/api/candidates/cand-sync-2/review",
        json={"action": "approve", "expected_entity_version": version},
    )
    assert response.status_code == 200, response.text
    assert_journaled(db, "candidate", "cand-sync-2", lifecycle="accepted")
    items = db.list_dataset_items()
    assert items and items[0]["status"] == "approved"
    assert_journaled(db, "personal_item", items[0]["id"], lifecycle="active")


def _path_question_answer(client):
    db = client.app.state.db
    diary = ensure(client)
    revision = db.create_revision(diary["id"], SAMPLE, template_version="t")
    db.insert_candidates(
        revision["id"],
        [{"id": "cand-sync-3", "kind": "fact", "statement_type": "explicit_statement",
          "payload": {"statement": "喜欢安静"},
          "evidence": [{"quote": "安静", "span": [0, 2]}],
          "review_status": "proposed"}],
    )
    assert client.post("/api/questions/generate").status_code == 200
    question = client.get("/api/questions/next").json()["question"]
    assert question is not None
    response = client.post(
        f"/api/questions/{question['id']}/answers",
        json={
            "response": "全部准确",
            "action": "answer",
            "expected_entity_version": question["entity_version"],
        },
    )
    assert response.status_code == 200, response.text
    assert_journaled(db, "question", question["id"], lifecycle="answered")


def _path_item_supersede(client):
    db = client.app.state.db
    diary = ensure(client)
    seed_item(db, diary["id"])
    response = client.post(
        "/api/items/item-1/supersede",
        json={"payload": {"statement": "更正"}, "expected_item_version": 1},
    )
    assert response.status_code == 200, response.text
    assert_journaled(db, "personal_item", "item-1", lifecycle="superseded")
    assert_journaled(db, "personal_item", response.json()["new_id"], lifecycle="active")


def _path_item_revoke(client):
    db = client.app.state.db
    diary = ensure(client)
    seed_item(db, diary["id"])
    response = client.post("/api/items/item-1/revoke", json={"expected_item_version": 1})
    assert response.status_code == 200, response.text
    assert_journaled(db, "personal_item", "item-1", lifecycle="revoked")


def _path_diary_withdraw(client):
    db = client.app.state.db
    diary = ensure(client)
    seed_item(db, diary["id"])
    # seed_item 会创建首个修订，聚合日记版本已经前进；围栏必须用真实最终版本，
    # 不能用 ensure 返回的旧版本（旧版本另有独立的 stale-CAS 409 负控）。
    current_version = client.get(f"/api/diaries/{diary['id']}").json()["version"]
    response = client.post(
        f"/api/diaries/{diary['id']}/withdraw",
        json={"reason": "测试", "expected_version": current_version},
    )
    assert response.status_code == 200, response.text
    assert_journaled(db, "diary", diary["id"], lifecycle="withdrawn")
    assert_journaled(db, "personal_item", "item-1", lifecycle="invalidated")


def _path_diary_purge(client):
    db = client.app.state.db
    diary = ensure(client)
    submit = client.post(
        f"/api/diaries/{diary['id']}/submit",
        json={"body": SAMPLE, "expected_version": diary["draft"]["draft_version"]},
    ).json()
    seed_item(db, diary["id"])
    version = client.get(f"/api/diaries/{diary['id']}").json()["version"]
    response = client.post(
        f"/api/diaries/{diary['id']}/purge",
        json={"scope": "all", "confirm": True, "expected_version": version},
    )
    assert response.status_code == 200, response.text
    assert_journaled(db, "diary", diary["id"], lifecycle="deleted")
    assert journal_rows(db, "draft", diary["id"])[-1]["operation"] == "delete"
    assert journal_rows(db, "revision", submit["revision_id"])[-1]["operation"] == "delete"
    assert journal_rows(db, "personal_item", "item-1")[-1]["operation"] == "delete"


def _path_diary_delete(client):
    db = client.app.state.db
    diary = ensure(client)
    response = client.delete(
        f"/api/diaries/{diary['id']}", params={"expected_version": diary["version"]}
    )
    assert response.status_code == 200, response.text
    latest = assert_journaled(db, "diary", diary["id"], lifecycle="deleted")
    assert latest["operation"] == "delete"
    tombstone = json.loads(latest["tombstone_json"])
    assert tombstone["entity_id"] == diary["id"]
    assert tombstone["committed_seq"] == latest["seq"]


def _path_records_legacy_put(client):
    """旧标注记录不是同步实体（T01 §1.2）：只做版本围栏，不进投影。"""
    db = client.app.state.db
    row = make_row()
    row["id"] = "rec-sync-1"
    assert client.post("/api/records", json={"row": row}).status_code == 200
    version = client.get("/api/records/rec-sync-1").json()["version"]
    updated = fill_gold(dict(row))
    updated["reviewed"] = True
    response = client.put(
        "/api/records/rec-sync-1",
        json={"row": updated, "expected_version": version},
    )
    assert response.status_code == 200, response.text
    assert db.get_record("rec-sync-1")["row"]["reviewed"] is True
    # records 不在冻结 EntityType 枚举内：不产生同步实体/日志。
    assert not journal_rows(db, "records", "rec-sync-1")
    assert db._conn.execute(
        "SELECT 1 FROM sync_entity_registry WHERE entity_type='records'"
    ).fetchone() is None


def _path_import_apply(client):
    db = client.app.state.db
    item = {
        "schema_version": "personal-dataset/1", "id": "imp-sync-1", "logical_id": "l-imp-1",
        "item_version": 1, "owner_id": "pensieve", "kind": "fact",
        "payload": {"statement": "导入"}, "display_text": "导入",
        "statement_type": "explicit_statement", "evidence": [{"block": "内容", "quote": "原文"}],
        "review_status": "approved", "memory_eligible": False, "export_eligible": True,
    }
    content = json.dumps(item, ensure_ascii=False) + "\n"
    preview = client.post("/api/imports/preview", json={"content": content}).json()
    response = client.post(
        "/api/imports/apply",
        json={"content": content, "content_hash": preview["content_hash"]},
    )
    assert response.status_code == 200, response.text
    assert_journaled(db, "personal_item", "imp-sync-1")


def _path_judgment_case_save(client):
    """后台 judgment 完成的落点：save_case 与依赖/运行同事务登记。"""
    db = client.app.state.db
    diary = ensure(client)
    fixture = make_case(db, diary["id"])
    assert_journaled(db, "judgment_case", fixture["case"]["case_id"], lifecycle="current")


def _path_judgment_answer(client):
    db = client.app.state.db
    diary = ensure(client)
    fixture = make_case(db, diary["id"])
    case = fixture["case"]
    response = client.post(
        f"/api/judgment-cases/{case['case_id']}/answers",
        json={"answer": {
            "expected_case_version": case["case_version"],
            "question_id": case["question"]["question_id"],
            "question_version": case["question"]["question_version"],
            "options_version": case["question"]["options_version"],
            "action": "select",
            "option_id": case["options"][0]["option_id"],
        }},
    )
    assert response.status_code == 200, response.text
    answer_rows = db._conn.execute("SELECT id FROM judgment_answers").fetchall()
    assert len(answer_rows) == 1
    assert_journaled(db, "judgment_answer", answer_rows[0]["id"], lifecycle="active")
    assert_journaled(db, "judgment_case", case["case_id"], lifecycle="current")


def _path_judgment_review(client):
    db = client.app.state.db
    diary = ensure(client)
    fixture = make_case(db, diary["id"])
    case = fixture["case"]
    selected = client.post(
        f"/api/judgment-cases/{case['case_id']}/answers",
        json={"answer": {
            "expected_case_version": case["case_version"],
            "question_id": case["question"]["question_id"],
            "question_version": case["question"]["question_version"],
            "options_version": case["question"]["options_version"],
            "action": "select",
            "option_id": case["options"][0]["option_id"],
        }},
    )
    assert selected.status_code == 200, selected.text
    version = selected.json()["case_version"]
    response = client.post(
        f"/api/judgment-cases/{case['case_id']}/review",
        json={"expected_version": version, "action": "approve",
              "usage": {"assistance": False, "training": False}},
    )
    assert response.status_code == 200, response.text
    # 审核会再追加一个真实 case_version：wire 投影必须绑定审核后的业务版本，
    # 不能用作答前/作答时的旧版本自证（产品围栏不变，只是期望值取真实响应）。
    reviewed = response.json()["case_version"]
    assert reviewed == version + 1, "真实审核必须递增 case_version"
    latest = assert_journaled(db, "judgment_case", case["case_id"])
    # T14 wire 投影只携带 case_version/source_state/record_ref（契约 §13.1）；
    # 业务审核状态以真实案例行核对，不用内部 metadata 冒充 wire payload。
    assert json.loads(latest["projection_json"])["case_version"] == reviewed
    assert fixture["repo"].get_case(case["case_id"], owner_id="pensieve")["case"]["status"] == "approved"
    # 旧版本 CAS 仍被拒绝（真实的 stale-CAS 负控不能因适配实际版本而丢失）。
    stale = client.post(
        f"/api/judgment-cases/{case['case_id']}/review",
        json={"expected_version": version, "action": "reject",
              "usage": {"assistance": False, "training": False}},
    )
    assert stale.status_code == 409, stale.text


def _path_dataset_export_create(client):
    db = client.app.state.db
    seed_item(db, ensure(client)["id"])
    version = client.get("/api/items").json()["dataset_version"]
    response = client.post(
        "/api/datasets/exports",
        json={"format": "personal-jsonl", "expected_version": version},
    )
    assert response.status_code == 200, response.text
    assert_journaled(db, "export_file", response.json()["id"], lifecycle="ready")


def _path_legacy_cli_migration(client):
    """CLI 运维写入口（migrate_legacy_diaries）也必须登记，不能绕过审计。"""
    db = client.app.state.db
    diary = client.post("/api/diaries", json={"diary_date": "2026-09-27", "content": SAMPLE}).json()
    with db._lock:
        db._conn.execute("DELETE FROM diary_revisions WHERE diary_id=?", (diary["id"],))
        db._conn.execute("DELETE FROM diary_drafts WHERE diary_id=?", (diary["id"],))
        db._commit()
    result = db.migrate_legacy_diaries()
    assert result["migrated"] == 1
    revisions = db.list_revisions(diary["id"])
    assert revisions
    assert_journaled(db, "revision", revisions[-1]["id"], lifecycle="active")
    assert_journaled(db, "draft", diary["id"], lifecycle="active")


def _path_extract(client):
    """旧 LLM 拆解入口：版本围栏 + 抽取状态与记账同事务登记（T13 S2）。"""
    from pytest import MonkeyPatch

    db = client.app.state.db
    diary = ensure(client)
    version = client.get(f"/api/diaries/{diary['id']}").json()["version"]

    stale = client.post(
        f"/api/diaries/{diary['id']}/extract", json={"expected_version": version + 1}
    )
    assert stale.status_code == 409, stale.text
    assert client.post(f"/api/diaries/{diary['id']}/extract").status_code == 400

    with MonkeyPatch.context() as patch:
        patch.setattr("server.plugins.diary.extract_scenarios", lambda *a, **k: ([], 0))
        response = client.post(
            f"/api/diaries/{diary['id']}/extract", json={"expected_version": version}
        )
    assert response.status_code == 200, response.text
    assert_journaled(db, "diary", diary["id"], lifecycle="active")


def _path_item_review(client):
    """通用条目审核（approve/reject/revoke）：状态写入与同步登记同事务。"""
    db = client.app.state.db
    diary = ensure(client)
    seed_item(db, diary["id"])
    response = client.post(
        "/api/items/item-1/review",
        json={"action": "reject", "expected_item_version": 1},
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "rejected"
    assert_journaled(db, "personal_item", "item-1", lifecycle="invalidated")


def _path_questions_generate(client):
    """从待确认候选生成题目：已有 open 题幂等，新建题登记同步变更。"""
    db = client.app.state.db
    diary = ensure(client)
    revision = db.create_revision(diary["id"], SAMPLE, template_version="t")
    db.insert_candidates(
        revision["id"],
        [{"id": "cand-gen-1", "kind": "fact", "statement_type": "explicit_statement",
          "payload": {"statement": "喜欢安静"},
          "evidence": [{"quote": "安静", "span": [0, 2]}],
          "review_status": "proposed"}],
    )
    response = client.post("/api/questions/generate")
    assert response.status_code == 200, response.text
    assert response.json()["created"] >= 1
    question = client.get("/api/questions/next").json()["question"]
    assert question is not None
    assert_journaled(db, "question", question["id"], lifecycle="open")
    # 幂等：已有 open 题时不重复建。
    again = client.post("/api/questions/generate")
    assert again.status_code == 200, again.text
    assert again.json()["created"] == 0


def _path_processing_retry(client):
    """旧 judgment 处理重试：真实 requeue job/run（jobs 不在冻结同步枚举内）。"""
    from server.jobs import JobWorker
    from server.judgments.repository import JudgmentRepository

    db = client.app.state.db
    diary = ensure(client)
    revision = db.create_revision(diary["id"], SAMPLE, template_version="t")
    repo = JudgmentRepository(db)
    run = repo.start_run(
        owner_id="pensieve",
        revision_id=revision["id"],
        capture_mode="freeform",
        recipe_version="fixture/t13-retry",
    )
    worker = JobWorker(db)

    def checked(value):
        if value != {"valid": True}:
            raise ValueError("invalid output")
        return value

    worker.register_stage(
        "extract", lambda job, prior: {"invalid": True}, checked,
        recipe_version="fixture/t13-retry",
    )
    assert worker.run_once()
    assert repo.get_run(run["id"], owner_id="pensieve")["status"] == "terminal_failed"
    job = db.find_job("judgment_stage", f"{run['id']}:extract")
    assert job is not None and job["status"] == "failed"

    response = client.post(f"/api/processing/{run['id']}/retry")
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "queued"
    assert db.get_job(job["id"])["status"] == "queued"
    # jobs/processing_runs 不是冻结 EntityType：不写同步投影。
    assert db._conn.execute(
        "SELECT 1 FROM sync_entity_registry WHERE entity_type IN ('job','processing_run')"
    ).fetchone() is None


@pytest.mark.parametrize("path_name", INVENTORY)
def test_inventory_path_is_journaled(client: TestClient, path_name: str):
    globals()[f"_path_{path_name}"](client)


# —— 2. 独立 entity_version ——————————————————————————————


def test_source_invalidation_bumps_entity_version_without_case_version_change(client):
    db = client.app.state.db
    diary = ensure(client)
    fixture = make_case(db, diary["id"])
    case = fixture["case"]
    before = assert_journaled(db, "judgment_case", case["case_id"])
    assert json.loads(before["projection_json"])["case_version"] == case["case_version"]

    db.mark_source_stale(diary_id=diary["id"])
    after = assert_journaled(db, "judgment_case", case["case_id"], lifecycle="invalidated")
    assert int(after["entity_version"]) > int(before["entity_version"])
    stored = fixture["repo"].get_case(case["case_id"], owner_id="pensieve")
    assert stored["source_state"] == "stale"
    assert stored["case"]["case_version"] == case["case_version"]  # 业务版本不变


def test_entity_version_is_monotone_across_writes(client):
    db = client.app.state.db
    diary = ensure(client)
    first = assert_journaled(db, "diary", diary["id"])
    response = client.put(
        f"/api/diaries/{diary['id']}",
        json={"content": SAMPLE + "\n第二版。", "expected_version": diary["version"]},
    )
    assert response.status_code == 200
    second = assert_journaled(db, "diary", diary["id"])
    assert int(second["entity_version"]) > int(first["entity_version"])


# —— 3. 失败回滚：业务与日志同生共死 ————————————————————


def test_journal_failure_rolls_back_business_write(client, monkeypatch):
    db = client.app.state.db
    diary = ensure(client)
    before_rows = len(journal_rows(db, "draft", diary["id"]))
    before_body = db.get_draft(diary["id"])["body"]

    import server.db as db_module

    def explode(*args, **kwargs):
        raise RuntimeError("journal down")

    monkeypatch.setattr(db_module, "record_change", explode)
    with pytest.raises(RuntimeError, match="journal down"):
        with db.transaction():
            db.save_draft(diary["id"], "不应落库的正文")
    assert db.get_draft(diary["id"])["body"] == before_body
    assert len(journal_rows(db, "draft", diary["id"])) == before_rows


def test_sync_lifecycle_rejects_unknown_string(client):
    from server.sync.journal import SyncJournalError, record_change

    db = client.app.state.db
    diary = ensure(client)
    with pytest.raises(SyncJournalError):
        with db.transaction():
            record_change(db, entity_type="diary", entity_id=diary["id"],
                          lifecycle="客户端自造状态")
    with pytest.raises(SyncJournalError):
        with db.transaction():
            record_change(db, entity_type="not_an_entity", entity_id="x", lifecycle="active")


# —— 4. 版本围栏：缺版本/过期版本拒绝且不落库 ——————————————


def _diary_fence_setup(client):
    db = client.app.state.db
    diary = ensure(client)
    return db, diary


def test_put_diary_fence(client):
    db, diary = _diary_fence_setup(client)
    before = db.get_diary(diary["id"])["content"]

    missing = client.put(f"/api/diaries/{diary['id']}", json={"content": "无版本"})
    assert missing.status_code == 400 and missing.json()["detail"]["code"] == "version_required"
    stale = client.put(
        f"/api/diaries/{diary['id']}",
        json={"content": "过期版本", "expected_version": 99},
    )
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "version_conflict"
    assert db.get_diary(diary["id"])["content"] == before
    assert len(db.list_revisions(diary["id"])) == 0

    current = client.get(f"/api/diaries/{diary['id']}").json()["version"]
    ok = client.put(
        f"/api/diaries/{diary['id']}",
        json={"content": "当前版本", "expected_version": current},
    )
    assert ok.status_code == 200 and ok.json()["content"] == "当前版本"


def test_submit_fence(client):
    db, diary = _diary_fence_setup(client)
    missing = client.post(f"/api/diaries/{diary['id']}/submit", json={"body": SAMPLE})
    assert missing.status_code == 400 and missing.json()["detail"]["code"] == "version_required"
    stale = client.post(
        f"/api/diaries/{diary['id']}/submit",
        json={"body": SAMPLE, "expected_version": 99},
    )
    assert stale.status_code == 409
    assert db.list_revisions(diary["id"]) == []
    ok = client.post(
        f"/api/diaries/{diary['id']}/submit",
        json={"body": SAMPLE, "expected_version": diary["draft"]["draft_version"]},
    )
    assert ok.status_code == 200


def test_draft_save_requires_version(client):
    db, diary = _diary_fence_setup(client)
    missing = client.put(f"/api/diaries/{diary['id']}/draft", json={"body": "无版本"})
    assert missing.status_code == 400 and missing.json()["detail"]["code"] == "version_required"
    assert db.get_draft(diary["id"])["body"] != "无版本"


def test_item_write_fences(client):
    db, diary = _diary_fence_setup(client)
    seed_item(db, diary["id"])
    for path, body in [
        ("supersede", {"payload": {}}),
        ("revoke", {}),
        ("review", {"action": "revoke"}),
    ]:
        missing = client.post(f"/api/items/item-1/{path}", json=body)
        assert missing.status_code == 400, (path, missing.text)
        stale = client.post(
            f"/api/items/item-1/{path}", json={**body, "expected_item_version": 99}
        )
        assert stale.status_code == 409, (path, stale.text)
    assert next(i for i in db.list_dataset_items() if i["id"] == "item-1")["status"] == "approved"

    ok = client.post(
        "/api/items/item-1/revoke", json={"expected_item_version": 1}
    )
    assert ok.status_code == 200
    # 已撤回后的重复撤回是幂等成功（T01 口径），不要求再次版本匹配。
    again = client.post("/api/items/item-1/revoke", json={})
    assert again.status_code == 200


def test_diary_withdraw_and_purge_fences(client):
    db, diary = _diary_fence_setup(client)
    missing = client.post(f"/api/diaries/{diary['id']}/withdraw", json={})
    assert missing.status_code == 400
    stale = client.post(
        f"/api/diaries/{diary['id']}/withdraw", json={"expected_version": 99}
    )
    assert stale.status_code == 409
    assert db.is_withdrawn(diary["id"]) is False

    missing_purge = client.post(
        f"/api/diaries/{diary['id']}/purge", json={"scope": "all", "confirm": True}
    )
    assert missing_purge.status_code == 400
    assert db.get_diary(diary["id"]) is not None


def test_delete_diary_requires_version(client):
    db, diary = _diary_fence_setup(client)
    missing = client.delete(f"/api/diaries/{diary['id']}")
    assert missing.status_code == 400
    assert db.get_diary(diary["id"]) is not None
    stale = client.delete(f"/api/diaries/{diary['id']}", params={"expected_version": 99})
    assert stale.status_code == 409
    assert db.get_diary(diary["id"]) is not None


def test_dataset_export_fence(client):
    db, diary = _diary_fence_setup(client)
    seed_item(db, diary["id"])
    missing = client.post("/api/datasets/exports", json={"format": "personal-jsonl"})
    assert missing.status_code == 400 and missing.json()["detail"]["code"] == "version_required"
    stale = client.post(
        "/api/datasets/exports", json={"format": "personal-jsonl", "expected_version": 99}
    )
    assert stale.status_code == 409
    assert db._conn.execute("SELECT COUNT(*) FROM dataset_exports").fetchone()[0] == 0
    current = client.get("/api/items").json()["dataset_version"]
    ok = client.post(
        "/api/datasets/exports",
        json={"format": "personal-jsonl", "expected_version": current},
    )
    assert ok.status_code == 200


def test_records_legacy_fence(client):
    db = client.app.state.db
    row = make_row()
    row["id"] = "rec-fence-1"
    assert client.post("/api/records", json={"row": row}).status_code == 200
    before = db.get_record("rec-fence-1")["row"]
    reviewed = fill_gold(dict(row))
    reviewed["reviewed"] = True
    missing = client.put("/api/records/rec-fence-1", json={"row": reviewed})
    assert missing.status_code == 400 and missing.json()["detail"]["code"] == "version_required"
    stale = client.put(
        "/api/records/rec-fence-1",
        json={"row": reviewed, "expected_version": "2020-01-01T00:00:00+00:00"},
    )
    assert stale.status_code == 409
    assert db.get_record("rec-fence-1")["row"] == before
    version = client.get("/api/records/rec-fence-1").json()["version"]
    ok = client.put(
        "/api/records/rec-fence-1",
        json={"row": reviewed, "expected_version": version},
    )
    assert ok.status_code == 200
    assert db.get_record("rec-fence-1")["row"]["reviewed"] is True


# —— 5. 生成契约漂移（T12 独审 N1） ————————————————————


def test_live_openapi_matches_committed_spec(tmp_path, monkeypatch):
    """运行中的 FastAPI 与提交的 frontend/openapi.json 必须逐字节一致（含跨 Python 3.12/3.14 标准库状态码措辞）。"""
    import http.client

    committed = (ROOT / "frontend/openapi.json").read_text(encoding="utf-8").strip()
    for idx, phrase in enumerate(("Unprocessable Entity", "Unprocessable Content")):
        monkeypatch.setitem(http.client.responses, 422, phrase)
        app = create_app(db_path=tmp_path / f"openapi-drift-{idx}.db", auth_password="pw")
        try:
            live = json.dumps(app.openapi(), ensure_ascii=False, separators=(",", ":"))
        finally:
            app.state.db.close()
        assert live == committed, "前端生成契约与运行中路由漂移，请用仓库脚本重新生成"
    # 新围栏字段必须出现在生产契约里，而不是只改代码。
    for needle in ("expected_item_version", "expected_version"):
        assert needle in committed


# —— 6. T13 回修（LAYA-53 F1–F4 / root 同类根因检查） ————————————

import server.db as db_module  # noqa: E402 - 本段测试专用
from server.sync.journal import SyncJournal  # noqa: E402


def _explode(*args, **kwargs):
    raise RuntimeError("journal down")


def test_stale_diary_put_cannot_overwrite_newer_draft(client):
    """root 同类检查：旧 Diary 读取 → 另一端保存新草稿 → 旧 Diary PUT。

    日记 PUT 只带日记 entity_version；草稿写入必须推进日记版本，否则
    跨实体版本绕过会让旧 PUT 静默覆盖新草稿（仅把 CAS 移进事务解决不了）。
    """
    db = client.app.state.db
    diary = client.post(
        "/api/diaries", json={"diary_date": "2026-09-28", "content": SAMPLE}
    ).json()
    stale_version = client.get(f"/api/diaries/{diary['id']}").json()["version"]

    newer = client.put(
        f"/api/diaries/{diary['id']}/draft",
        json={"body": "B 的新草稿", "expected_version": db.get_draft(diary["id"])["draft_version"]},
    )
    assert newer.status_code == 200, newer.text

    response = client.put(
        f"/api/diaries/{diary['id']}",
        json={"content": "A 的旧正文", "expected_version": stale_version},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "version_conflict"
    # 新草稿与日记正文都不被旧客户端覆盖
    assert db.get_draft(diary["id"])["body"] == "B 的新草稿"
    assert db.get_diary(diary["id"])["content"] == SAMPLE


def test_put_diary_cas_and_write_share_one_critical_section(client, monkeypatch):
    """F2：检查与写入必须同一临界区。在检查点注入竞争者，竞争者必须等
    PUT 事务提交后才能写入；若检查在事务外，旧正文会覆盖竞争者。"""
    db, diary = _diary_fence_setup(client)
    import server.plugins.diary as diary_plugin

    real_current = diary_plugin.current_entity_version
    competitor: dict = {}

    def racing_check(database, entity_type, entity_id):
        value = real_current(database, entity_type, entity_id)
        thread = threading.Thread(target=lambda: db.update_diary(entity_id, "竞争者的正文"))
        competitor["thread"] = thread
        thread.start()
        thread.join(0.3)
        competitor["finished_before_check_returned"] = not thread.is_alive()
        return value

    monkeypatch.setattr(diary_plugin, "current_entity_version", racing_check)
    response = client.put(
        f"/api/diaries/{diary['id']}",
        json={"content": "旧客户端正文", "expected_version": diary["version"]},
    )
    assert response.status_code == 200, response.text
    competitor["thread"].join(5)
    # 竞争者被 PUT 的事务锁挡住；PUT 先提交，后到的竞争写成为最终内容
    assert competitor["finished_before_check_returned"] is False
    assert db.get_diary(diary["id"])["content"] == "竞争者的正文"


def test_records_version_checks_run_inside_transaction(client, monkeypatch):
    """F2：旧标注写入口的版本比对必须在路由事务内，不能先查后写。"""
    db = client.app.state.db
    import server.main as main_module

    depths: list[int] = []
    real_require = main_module._require_record_version

    def recording_require(record, expected):
        depths.append(db._transaction_depth)
        return real_require(record, expected)

    monkeypatch.setattr(main_module, "_require_record_version", recording_require)

    row = make_row()
    row["id"] = "rec-tx-1"
    assert client.post("/api/records", json={"row": row}).status_code == 200
    version = client.get("/api/records/rec-tx-1").json()["version"]
    assert client.post(
        "/api/records/rec-tx-1/skip", json={"skipped": True, "expected_version": version}
    ).status_code == 200
    version = client.get("/api/records/rec-tx-1").json()["version"]
    assert client.post(
        "/api/records/rec-tx-1/unskip", params={"expected_version": version}
    ).status_code == 200
    version = client.get("/api/records/rec-tx-1").json()["version"]
    updated = fill_gold(dict(row))
    updated["reviewed"] = True
    assert client.put(
        "/api/records/rec-tx-1", json={"row": updated, "expected_version": version}
    ).status_code == 200

    # 缺版本/旧版本的 skip/unskip/delete 都不落库；当前版本才成功。
    checks_before_delete = len(depths)  # 3 次成功写
    current = client.get("/api/records/rec-tx-1").json()
    stale = current["version"] + "-stale"
    for path, body in (
        ("/api/records/rec-tx-1/skip", {"skipped": True}),
        ("/api/records/rec-tx-1/unskip", None),
        ("/api/records/rec-tx-1", None),
    ):
        method = client.delete if path == "/api/records/rec-tx-1" else client.post
        missing = method(path, json=body) if body is not None else method(path)
        assert missing.status_code == 400, missing.text
        assert missing.json()["detail"]["code"] == "version_required"
        wrong = (
            method(path, json={**body, "expected_version": stale})
            if body is not None
            else method(path, params={"expected_version": stale})
        )
        assert wrong.status_code == 409, wrong.text
        assert wrong.json()["detail"]["code"] == "version_conflict"
    unchanged = client.get("/api/records/rec-tx-1").json()
    assert unchanged["version"] == current["version"]
    assert unchanged["skipped"] is False
    assert unchanged["row"]["reviewed"] is True
    # 不存在的行：缺版本/旧版本都不能伪装成过版本检查（先 404，不落库）。
    for params in ({}, {"expected_version": "whatever"}):
        assert client.delete("/api/records/rec-missing", params=params).status_code == 404

    removable = make_row()
    removable["id"] = "rec-tx-2"
    assert client.post("/api/records", json={"row": removable}).status_code == 200
    version = client.get("/api/records/rec-tx-2").json()["version"]
    assert client.delete(
        "/api/records/rec-tx-2", params={"expected_version": version}
    ).status_code == 200
    # 真实 delete 200 之后的最终读取必须 404。
    assert client.get("/api/records/rec-tx-2").status_code == 404

    assert checks_before_delete == 3
    # delete 200 一次 + 6 次被拒绝的写入也必须走同一事务内的版本检查。
    assert len(depths) == checks_before_delete + 1 + 6
    assert min(depths) >= 1


def test_export_invalidation_is_journaled(client):
    """F1：撤回/更正/purge 使导出失效时，export_file 必须同事务写日志。"""
    db = client.app.state.db
    diary = ensure(client)
    seed_item(db, diary["id"])
    version = client.get("/api/items").json()["dataset_version"]
    export = client.post(
        "/api/datasets/exports",
        json={"format": "personal-jsonl", "expected_version": version},
    ).json()
    ready = assert_journaled(db, "export_file", export["id"], lifecycle="ready")

    revoked = client.post("/api/items/item-1/revoke", json={"expected_item_version": 1})
    assert revoked.status_code == 200, revoked.text

    latest = assert_journaled(db, "export_file", export["id"], lifecycle="invalidated")
    assert latest["operation"] == "invalidate"
    assert int(latest["entity_version"]) > int(ready["entity_version"])
    row = db._conn.execute(
        "SELECT status, files_json FROM dataset_exports WHERE id=?", (export["id"],)
    ).fetchone()
    assert row["status"] == "invalidated" and row["files_json"] is None
    projection = db._conn.execute(
        "SELECT lifecycle FROM sync_projection WHERE owner_id='pensieve' AND entity_type='export_file'"
        " AND entity_id=?",
        (export["id"],),
    ).fetchone()
    assert projection["lifecycle"] == "invalidated"


def test_export_invalidation_rolls_back_when_journal_fails(client, monkeypatch):
    """F1：失效日志失败时导出状态不能单独提交。"""
    db = client.app.state.db
    diary = ensure(client)
    seed_item(db, diary["id"])
    version = client.get("/api/items").json()["dataset_version"]
    export = client.post(
        "/api/datasets/exports",
        json={"format": "personal-jsonl", "expected_version": version},
    ).json()
    before = len(journal_rows(db, "export_file", export["id"]))

    monkeypatch.setattr(db_module, "record_change", _explode)
    with pytest.raises(RuntimeError, match="journal down"):
        db.invalidate_exports({"item-1"})

    assert db._conn.execute(
        "SELECT status FROM dataset_exports WHERE id=?", (export["id"],)
    ).fetchone()["status"] == "succeeded"
    assert len(journal_rows(db, "export_file", export["id"])) == before


def test_source_invalidation_uses_frozen_invalidate_operation(client):
    """F4：失效路径的 operation 冻结为 invalidate（契约 ChangeRecord.lifecycle）。"""
    db, diary = _diary_fence_setup(client)
    seed_item(db, diary["id"])
    fixture = make_case(db, diary["id"])

    db.mark_source_stale(diary_id=diary["id"])

    case_latest = assert_journaled(
        db, "judgment_case", fixture["case"]["case_id"], lifecycle="invalidated"
    )
    assert case_latest["operation"] == "invalidate"
    item_latest = assert_journaled(db, "personal_item", "item-1", lifecycle="invalidated")
    assert item_latest["operation"] == "invalidate"


def test_diary_create_rolls_back_when_journal_fails(client, monkeypatch):
    """F3：POST /api/diaries 不是路由事务时日志失败不回滚业务行。"""
    db = client.app.state.db
    monkeypatch.setattr(db_module, "record_change", _explode)
    with pytest.raises(RuntimeError, match="journal down"):
        client.post(
            "/api/diaries", json={"diary_date": "2026-09-26", "content": SAMPLE}
        )
    assert db.get_diary_by_date("2026-09-26") is None
    assert db._conn.execute("SELECT COUNT(*) FROM diary_drafts").fetchone()[0] == 0


def test_first_write_on_fresh_db_does_not_commit_early(client, monkeypatch):
    """F3 机制二：sync_metadata 惰性创建不能把首个业务行提前提交。"""
    db = client.app.state.db
    assert db._conn.execute("SELECT COUNT(*) FROM sync_metadata").fetchone()[0] == 0

    def exploding_record(self, *args, **kwargs):
        raise RuntimeError("journal down")

    monkeypatch.setattr(SyncJournal, "record", exploding_record)
    with pytest.raises(RuntimeError, match="journal down"):
        client.post(
            "/api/diaries", json={"diary_date": "2026-09-26", "content": SAMPLE}
        )

    assert db._conn.execute("SELECT COUNT(*) FROM sync_metadata").fetchone()[0] == 0
    assert db.get_diary_by_date("2026-09-26") is None


def test_draft_save_rolls_back_when_journal_fails(client, monkeypatch):
    """F3：PUT /draft 真实路由形态下日志失败不留下草稿。"""
    db, diary = _diary_fence_setup(client)
    before = db.get_draft(diary["id"])["body"]
    monkeypatch.setattr(db_module, "record_change", _explode)
    with pytest.raises(RuntimeError, match="journal down"):
        client.put(
            f"/api/diaries/{diary['id']}/draft",
            json={"body": "不应落库的草稿", "expected_version": diary["draft"]["draft_version"]},
        )
    assert db.get_draft(diary["id"])["body"] == before


def test_today_backfill_rolls_back_when_journal_fails(client, monkeypatch):
    """F3：GET /api/diaries/today 的草稿补建失败时不能留下草稿行。"""
    db = client.app.state.db
    diary = client.post(
        "/api/diaries", json={"diary_date": "2026-09-28", "content": SAMPLE}
    ).json()
    with db._lock:
        db._conn.execute("DELETE FROM diary_drafts WHERE diary_id=?", (diary["id"],))
        db._commit()

    monkeypatch.setattr(db_module, "record_change", _explode)
    with pytest.raises(RuntimeError, match="journal down"):
        client.get("/api/diaries/today?diary_date=2026-09-28")
    assert db.get_draft(diary["id"]) is None


def test_cli_migration_rolls_back_when_journal_fails(client, monkeypatch):
    """F3：CLI 迁移（migrate_legacy_diaries）日志失败时不留半成品。"""
    db = client.app.state.db
    diary = client.post(
        "/api/diaries", json={"diary_date": "2026-09-27", "content": SAMPLE}
    ).json()
    with db._lock:
        db._conn.execute("DELETE FROM diary_revisions WHERE diary_id=?", (diary["id"],))
        db._conn.execute("DELETE FROM diary_drafts WHERE diary_id=?", (diary["id"],))
        db._commit()

    monkeypatch.setattr(db_module, "record_change", _explode)
    with pytest.raises(RuntimeError, match="journal down"):
        db.migrate_legacy_diaries()
    assert db.list_revisions(diary["id"]) == []
    assert db.get_draft(diary["id"]) is None


def test_export_publish_rechecks_eligibility_version(client, monkeypatch):
    """root 同类检查：构建期间撤回条目时，不能发布含已失效内容的 ready 导出。

    失效扫描只覆盖已存在的导出；快照后、登记前发生的失效不会被扫到，
    因此发布必须在同一事务内复查资格版本，失败不留行/日志/投影。"""
    db = client.app.state.db
    diary = ensure(client)
    seed_item(db, diary["id"])
    version = client.get("/api/items").json()["dataset_version"]

    from server.datasets import export_service

    real_build = export_service.build_export

    def racing_build(items, *, fmt, seed):
        result = real_build(items, fmt=fmt, seed=seed)
        # 模拟构建期间另一端撤回：此时新导出尚未登记，失效扫描看不到它
        db.set_item_status("item-1", "revoked")
        return result

    monkeypatch.setattr(export_service, "build_export", racing_build)
    response = client.post(
        "/api/datasets/exports",
        json={"format": "personal-jsonl", "expected_version": version},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "version_conflict"
    assert db._conn.execute("SELECT COUNT(*) FROM dataset_exports").fetchone()[0] == 0
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_changes WHERE entity_type='export_file'"
    ).fetchone()[0] == 0
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_projection WHERE entity_type='export_file'"
    ).fetchone()[0] == 0


def test_record_change_outside_transaction_is_rejected(client):
    """F3 防复发：登记没有外层事务时直接拒绝，避免业务行半提交。"""
    from server.sync.journal import SyncJournalError, record_change

    db = client.app.state.db
    diary = ensure(client)
    with pytest.raises(SyncJournalError):
        record_change(db, entity_type="diary", entity_id=diary["id"], lifecycle="active")
    assert db._transaction_depth == 0


def test_invalidate_operation_mapping_is_frozen(client):
    """F4：变化操作由生命周期显式映射；delete 只来自显式墓碑路径。"""
    from server.sync.journal import operation_for_lifecycle, record_change

    assert operation_for_lifecycle("invalidated") == "invalidate"
    assert operation_for_lifecycle("active") == "upsert"
    assert operation_for_lifecycle("withdrawn") == "upsert"
    assert operation_for_lifecycle("deleted") == "upsert"

    db = client.app.state.db
    with db.transaction():
        seq = record_change(
            db, entity_type="revision", entity_id="rev-op-frozen", lifecycle="invalidated"
        )
    row = db._conn.execute(
        "SELECT operation, lifecycle FROM sync_changes WHERE seq=?", (seq,)
    ).fetchone()
    assert row["operation"] == "invalidate"
    assert row["lifecycle"] == "invalidated"


def test_export_invalidation_on_withdraw_and_purge_is_journaled(client):
    """F1：set_item_status / mark_source_stale / purge_source 三个调用者都登记。"""
    db = client.app.state.db

    # mark_source_stale（撤回）
    diary = ensure(client, "2026-09-28")
    seed_item(db, diary["id"])
    version = client.get("/api/items").json()["dataset_version"]
    export = client.post(
        "/api/datasets/exports",
        json={"format": "personal-jsonl", "expected_version": version},
    ).json()
    diary_version = client.get(f"/api/diaries/{diary['id']}").json()["version"]
    response = client.post(
        f"/api/diaries/{diary['id']}/withdraw",
        json={"reason": "测试", "expected_version": diary_version},
    )
    assert response.status_code == 200, response.text
    latest = assert_journaled(db, "export_file", export["id"], lifecycle="invalidated")
    assert latest["operation"] == "invalidate"

    # purge_source
    diary2 = ensure(client, "2026-09-27")
    seed_item(db, diary2["id"], item_id="item-2")
    version = client.get("/api/items").json()["dataset_version"]
    export2 = client.post(
        "/api/datasets/exports",
        json={"format": "personal-jsonl", "expected_version": version},
    ).json()
    purge_version = client.get(f"/api/diaries/{diary2['id']}").json()["version"]
    response = client.post(
        f"/api/diaries/{diary2['id']}/purge",
        json={"scope": "all", "confirm": True, "expected_version": purge_version},
    )
    assert response.status_code == 200, response.text
    latest2 = assert_journaled(db, "export_file", export2["id"], lifecycle="invalidated")
    assert latest2["operation"] == "invalidate"


# —— 7. 同一业务事务共享完整同步组（T13 事务组） ——————————————

def _group_rows(db, group_id: str):
    return db._conn.execute(
        "SELECT seq, group_id, group_size, entity_type, entity_id, operation"
        " FROM sync_changes WHERE owner_id='pensieve' AND group_id=? ORDER BY seq",
        (group_id,),
    ).fetchall()


def assert_single_business_group(db, since_seq: int) -> tuple[str, list]:
    """``since_seq`` 之后的所有变化必须属于同一个连续变化组。

    契约 §10.4：同一事务的记录连续且始终整组下发。若一次业务事务被拆成
    多个 group_id，客户端无法整组应用，只能看到半组。
    """
    rows = db._conn.execute(
        "SELECT seq, group_id, group_size, entity_type, entity_id, operation"
        " FROM sync_changes WHERE owner_id='pensieve' AND seq>? ORDER BY seq",
        (since_seq,),
    ).fetchall()
    assert rows, f"{since_seq} 之后没有登记任何变化"
    group_ids = {row["group_id"] for row in rows}
    assert len(group_ids) == 1, f"一次业务事务被拆成多个变化组：{sorted(group_ids)}"
    group_id = rows[0]["group_id"]
    seqs = [int(row["seq"]) for row in rows]
    # 连续：整组在日志里紧邻，中间没有其它事务的变化插入。
    assert seqs == list(range(seqs[0], seqs[0] + len(seqs))), f"变化组不连续：{seqs}"
    # group_size 等于组内实际记录数，而不是占位值 1。
    assert all(int(row["group_size"]) == len(rows) for row in rows), (
        f"group_size 与组大小不一致：{[(row['seq'], row['group_size']) for row in rows]}"
    )
    # 整组在库里的记录数就是 group_size（没有同组残留的已回滚行）。
    total = db._conn.execute(
        "SELECT count(*) FROM sync_changes WHERE owner_id='pensieve' AND group_id=?",
        (group_id,),
    ).fetchone()[0]
    assert total == len(rows) == int(rows[0]["group_size"])
    return group_id, rows


def _max_seq(db) -> int:
    row = db._conn.execute(
        "SELECT COALESCE(MAX(seq), 0) FROM sync_changes WHERE owner_id='pensieve'"
    ).fetchone()
    return int(row[0])


@pytest.mark.parametrize(
    "name", ["diary_update", "capture", "submit", "withdraw", "purge"]
)
def test_business_transaction_shares_one_complete_group(client, name):
    """真实 HTTP 路径：一次成功业务事务的所有变化共用一个 group_id。"""
    db = client.app.state.db
    diary = ensure(client)
    draft_version = db.get_draft(diary["id"])["draft_version"]
    seed_item(db, diary["id"])
    # 种子条目可能创建首个修订（聚合日记版本前进），CAS 必须用真实最终版本。
    version = client.get(f"/api/diaries/{diary['id']}").json()["version"]
    since = _max_seq(db)

    if name == "diary_update":
        response = client.put(
            f"/api/diaries/{diary['id']}",
            json={"content": SAMPLE + "\n事务组。", "expected_version": version},
        )
    elif name == "capture":
        response = client.post(
            f"/api/diaries/{diary['id']}/capture",
            json={"body": SAMPLE, "capture_mode": "freeform",
                  "expected_version": draft_version,
                  "idempotency_key": uuid.uuid4().hex, "accepted_spans": []},
        )
    elif name == "submit":
        response = client.post(
            f"/api/diaries/{diary['id']}/submit",
            json={"body": SAMPLE, "expected_version": draft_version},
        )
    elif name == "withdraw":
        response = client.post(
            f"/api/diaries/{diary['id']}/withdraw",
            json={"reason": "事务组", "expected_version": version},
        )
    else:  # purge
        response = client.post(
            f"/api/diaries/{diary['id']}/purge",
            json={"scope": "all", "confirm": True, "expected_version": version},
        )
    assert response.status_code == 200, response.text

    assert_single_business_group(db, since)
    rows = db._conn.execute(
        "SELECT entity_type FROM sync_changes WHERE owner_id='pensieve' AND seq>?", (since,)
    ).fetchall()
    entities = {row["entity_type"] for row in rows}
    # 撤回/清除动到的是条目与日记（不重写草稿），其余路径必须带上 draft。
    expected = {"diary", "draft"} if name not in {"withdraw", "purge"} else {"diary"}
    assert entities >= expected, f"{name} 的变化组缺少预期实体：{sorted(entities)}"


def test_nested_savepoint_rollback_drops_group_members(client):
    """嵌套 SAVEPOINT 回滚：被撤销的变化不计入 group_size，外层仍整组提交。"""
    db = client.app.state.db
    diary = ensure(client)
    since = _max_seq(db)

    with db.transaction():
        db.save_draft(diary["id"], "外层草稿")
        try:
            with db.transaction():
                db.save_draft(diary["id"], "内层会被回滚的草稿")
                db.create_revision(diary["id"], "内层会被回滚的正文", template_version="t")
                raise RuntimeError("内层失败")
        except RuntimeError:
            pass
        db.save_draft(diary["id"], "外层第二版草稿")

    body = db.get_draft(diary["id"])["body"]
    assert body == "外层第二版草稿"
    assert not any("内层会被回滚" in (r["raw_text"] or "")
                   for r in db.list_revisions(diary["id"]))

    assert_single_business_group(db, since)
    rows = _group_rows(db, db._conn.execute(
        "SELECT group_id FROM sync_changes WHERE owner_id='pensieve' AND seq>?"
        " ORDER BY seq LIMIT 1", (since,)
    ).fetchone()["group_id"])
    # 回滚行不留：正文/草稿/版本都不含内层写入
    assert not [row for row in rows if row["entity_type"] == "revision"], (
        "被回滚的 revision 仍留在变化组里"
    )
    drafts = [row for row in rows if row["entity_type"] == "draft"]
    assert len(drafts) == 2, f"回滚后组内应只剩两次外层登记：{[row['seq'] for row in rows]}"


def test_nested_purge_rollback_restores_group_and_watermark(client):
    """内层真实 purge 失败回滚：保存点恢复完整 seq 集合与 floor 意图后外层正常提交。

    直接 purge 会按整组删除旧日志并 prune 本组计数；如果保存点只记“长度”，
    ROLLBACK TO 恢复业务行后列表已被裁短，group_size 会小于真实行数、发布水位
    也可能越过 MAX(seq)，旧游标还会因残留的 floor 意图无必要过期。

    这里先建立真实非空草稿（content_only purge 会清正文，回滚必须恢复），并在
    外层捕获内层失败后继续提交，真正覆盖“内层回滚、外层提交”的共享组语义。
    """
    db = client.app.state.db
    diary = ensure(client)
    db.create_revision(diary["id"], SAMPLE, template_version="t")
    seed_item(db, diary["id"])
    db.save_draft(diary["id"], SAMPLE)
    floor_before = db._conn.execute(
        "SELECT cursor_floor FROM sync_metadata WHERE id=1"
    ).fetchone()[0]

    outer_body = SAMPLE + "\n外层提交前的正文。"
    outer_draft = "外层提交前的草稿正文。"
    caught: list[str] = []
    with db.transaction():
        db.update_diary(diary["id"], outer_body)
        db.save_draft(diary["id"], outer_draft)
        try:
            with db.transaction():
                db.purge_source(diary["id"], content_only=True)
                raise RuntimeError("内层 purge 后失败")
        except RuntimeError as exc:
            caught.append(str(exc))
    assert caught == ["内层 purge 后失败"]

    # 内层业务行随保存点恢复；外层真实写入正常提交。
    assert db.get_diary(diary["id"]) is not None
    assert db.get_draft(diary["id"])["body"] == outer_draft
    rows = db._conn.execute(
        "SELECT seq, group_id, group_size FROM sync_changes ORDER BY seq"
    ).fetchall()
    assert rows
    latest_group = rows[-1]["group_id"]
    group_rows = [row for row in rows if row["group_id"] == latest_group]
    assert all(int(row["group_size"]) == len(group_rows) for row in group_rows), (
        f"本组声明大小与真实行数不一致："
        f"{[(row['seq'], row['group_size']) for row in group_rows]}"
    )
    state = db._conn.execute(
        "SELECT published_seq, cursor_floor FROM sync_metadata WHERE id=1"
    ).fetchone()
    assert int(state["published_seq"]) == max(int(row["seq"]) for row in rows)
    assert int(state["cursor_floor"]) == int(floor_before), (
        "内层 purge 的 floor 意图必须随保存点回滚，外层提交不能推进旧游标下限"
    )


def test_nested_private_invalidation_rollback_keeps_cursor_floor(client):
    """内层来源失效回滚：``_floor_after_purge`` 意图也必须随保存点恢复。

    私密历史正文随 ROLLBACK TO 回到库里，外层正常提交不能再把游标下限推进到
    组尾，否则有效旧游标会无必要地 cursor_expired。
    """
    db = client.app.state.db
    diary = ensure(client)
    make_case(db, diary["id"])
    floor_before = db._conn.execute(
        "SELECT cursor_floor FROM sync_metadata WHERE id=1"
    ).fetchone()[0]

    with pytest.raises(RuntimeError, match="失效后失败"):
        with db.transaction():
            db.save_draft(diary["id"], "外层提交前的草稿。")
            with db.transaction():
                db.mark_source_stale(diary_id=diary["id"])
                raise RuntimeError("失效后失败")

    state = db._conn.execute(
        "SELECT published_seq, cursor_floor FROM sync_metadata WHERE id=1"
    ).fetchone()
    assert int(state["cursor_floor"]) == int(floor_before)
    assert int(state["published_seq"]) <= int(
        db._conn.execute("SELECT MAX(seq) FROM sync_changes").fetchone()[0]
    )


def test_outer_failure_leaves_nothing_behind(client):
    """外层事务失败：业务行、投影、日志与版本都不留下。"""
    db = client.app.state.db
    diary = ensure(client)
    before_draft = db.get_draft(diary["id"])["body"]
    since = _max_seq(db)
    before_version = assert_journaled(db, "draft", diary["id"])["entity_version"]

    with pytest.raises(RuntimeError, match="外层失败"):
        with db.transaction():
            db.save_draft(diary["id"], "不应落库")
            db.create_revision(diary["id"], "不应落库", template_version="t")
            raise RuntimeError("外层失败")

    assert db.get_draft(diary["id"])["body"] == before_draft
    assert db.get_diary(diary["id"])["content"] == ""
    rows = db._conn.execute(
        "SELECT * FROM sync_changes WHERE owner_id='pensieve' AND seq>?", (since,)
    ).fetchall()
    assert rows == [], "外层失败仍留下了同步日志"
    assert assert_journaled(db, "draft", diary["id"])["entity_version"] == before_version
    assert db._journal is None, "外层结束后变更组必须丢弃"


# —— 8. 读取正文与 CAS 版本同一快照（真实两线程负控） ——————————

def _probe_read_snapshot(client, diary_id: str, other_body: str, stale_version: int,
                         stale_body: str) -> tuple[dict[str, Any], bool]:
    """在真实两线程下读一次 GET，并报告另一端能否插进正文读与版本读之间。

    返回 ``(响应, 另一端是否在版本读之前提交)``。判定时序：

    - 主线程在 GET 的读快照里取出正文（``Database._diary_item`` 置位事件）；
    - 另一端线程随后被放行，必须自己拿到 ``Database._lock`` 才能提交；
    - 主线程读版本前先让出 50 ms 并等另一端（有界）：若版本读与正文读同属
      一个临界区，另一端根本进不来（返回 False）；若版本读在锁外（缺陷），
      另一端会在这个窗口里提交（返回 True）。

    只有主线程参与探测，另一端内部嵌套的 ``get_diary`` 调用不参与，避免把
    它自己的等待当成主线程的观测。
    """
    db = client.app.state.db
    import server.db as database_module

    body_read = threading.Event()
    committed: dict[str, Any] = {}
    probe: dict[str, Any] = {}
    real_item = database_module.Database._diary_item
    real_current = database_module.current_entity_version

    def signalling_item(row):
        # 记录真正执行本次读快照的线程：TestClient 把路由跑在 portal 线程里，
        # 不能用测试主线程比对，否则探测永远不生效。
        probe.setdefault("reader_thread", threading.current_thread())
        item = real_item(row)
        body_read.set()  # 正文已在本次读快照里取出
        return item

    def concurrent_write() -> None:
        """另一端：真实线程，必须自己拿到 Database._lock 才能提交。"""
        assert body_read.wait(10), "没有等到正文取出"
        with db.transaction():
            db.update_diary(diary_id, other_body)
        committed["done"] = True

    writer = threading.Thread(target=concurrent_write, name="concurrent-writer")
    writer.start()

    def probing_version(database, entity_type, entity_id):
        if (entity_type == "diary" and entity_id == diary_id
                and threading.current_thread() is probe.get("reader_thread")):
            time.sleep(0.05)  # 让出：另一端此刻才可能抢到锁
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not committed.get("done"):
                time.sleep(0.01)
            probe["committed_before_version"] = bool(committed.get("done"))
        return real_current(database, entity_type, entity_id)

    monkeypatched = pytest.MonkeyPatch()
    try:
        monkeypatched.setattr(
            database_module.Database, "_diary_item", staticmethod(signalling_item)
        )
        monkeypatched.setattr(database_module, "current_entity_version", probing_version)
        response = client.get(f"/api/diaries/{diary_id}")
    finally:
        monkeypatched.undo()
    writer.join(15)
    assert not writer.is_alive(), "并发写线程没有结束"
    assert response.status_code == 200, response.text
    return response.json(), bool(probe.get("committed_before_version"))


def test_get_diary_returns_body_and_version_from_one_snapshot(client):
    """真实两线程负控：正文已取出 → 另一端写新版本 → 旧正文 PUT 必须 409。

    若 GET 的正文与版本来自不同读快照，客户端会拿到「旧正文 + 新版本」，随后
    携带这个新版本提交旧正文仍能 200 覆盖刚写入的内容（CAS 令牌漂移）。
    """
    db = client.app.state.db
    diary = ensure(client)
    client.put(
        f"/api/diaries/{diary['id']}",
        json={"content": SAMPLE, "expected_version": diary["version"]},
    )
    stale_version = client.get(f"/api/diaries/{diary['id']}").json()["version"]
    stale_body = db.get_diary(diary["id"])["content"]
    other_body = SAMPLE + "\n另一端的正文。"

    payload, committed_before_version = _probe_read_snapshot(
        client, diary["id"], other_body, stale_version, stale_body
    )
    assert db.get_diary(diary["id"])["content"] == other_body

    if payload["version"] == stale_version:
        # 一致快照：正文仍是旧正文，陈旧 PUT 必须被拒绝
        assert payload["content"] == stale_body
        stale_put = client.put(
            f"/api/diaries/{diary['id']}",
            json={"content": "旧客户端正文", "expected_version": payload["version"]},
        )
        assert stale_put.status_code == 409, stale_put.text
        assert stale_put.json()["detail"]["code"] == "version_conflict"
    else:
        # 版本已更新：GET 必须同时给出对应新版本的正文，不能旧正文配新版本
        assert committed_before_version, "版本读晚于正文读却拿到了新版本"
        assert payload["content"] == other_body, "正文与版本来自不同快照（CAS 令牌漂移）"
    assert db.get_diary(diary["id"])["content"] == other_body


def test_diary_read_snapshot_keeps_writer_out(client):
    """正文读与版本读必须在同一临界区：另一端无法插进两次读取之间。

    这是上一条负控的确定性一半：另一端线程被挡在快照之外，证明版本读没有
    发生在正文读的锁释放之后（否则另一端就能提交，见上一条的错配分支）。
    """
    db = client.app.state.db
    diary = ensure(client)
    client.put(
        f"/api/diaries/{diary['id']}",
        json={"content": SAMPLE, "expected_version": diary["version"]},
    )
    stale_version = client.get(f"/api/diaries/{diary['id']}").json()["version"]
    stale_body = db.get_diary(diary["id"])["content"]
    other_body = SAMPLE + "\n另一端。"

    payload, committed_before_version = _probe_read_snapshot(
        client, diary["id"], other_body, stale_version, stale_body
    )
    assert committed_before_version is False, (
        "另一端在正文读与版本读之间提交了：版本读不在同一临界区"
    )
    assert payload["version"] == stale_version
    assert payload["content"] == stale_body
    # 陈旧客户端随后提交旧正文必须被拒绝，不能覆盖另一端的新内容
    stale_put = client.put(
        f"/api/diaries/{diary['id']}",
        json={"content": "旧客户端正文", "expected_version": payload["version"]},
    )
    assert stale_put.status_code == 409, stale_put.text
    assert db.get_diary(diary["id"])["content"] == other_body


def test_list_diaries_versions_match_snapshot(client):
    """列表接口的删除/撤回版本等同核对：版本与正文来自同一快照。"""
    db = client.app.state.db
    first = ensure(client, "2026-09-28")
    second = ensure(client, "2026-09-27")
    listed = {d["id"]: d["version"] for d in client.get("/api/diaries").json()["diaries"]}
    assert listed[first["id"]] == client.get(f"/api/diaries/{first['id']}").json()["version"]
    assert listed[second["id"]] == client.get(f"/api/diaries/{second['id']}").json()["version"]

    # 撤回后列表必须给出撤回后的版本，且该版本可用于 withdraw/purge 围栏
    response = client.post(
        f"/api/diaries/{second['id']}/withdraw",
        json={"reason": "列表版本", "expected_version": listed[second["id"]]},
    )
    assert response.status_code == 200, response.text
    after = {d["id"]: d["version"] for d in client.get("/api/diaries").json()["diaries"]}
    assert after[second["id"]] != listed[second["id"]]
    assert after[second["id"]] == client.get(f"/api/diaries/{second['id']}").json()["version"]


# —— 9. answers / candidates review 版本围栏 ————————————————————

def _candidate_status(db, candidate_id: str) -> str | None:
    with db._lock:
        row = db._conn.execute(
            "SELECT status FROM candidates WHERE id=?", (candidate_id,)
        ).fetchone()
    return row["status"] if row else None

def _seed_candidate(db, diary_id: str, candidate_id: str, *, kind: str = "preference",
                    payload: dict[str, Any] | None = None) -> dict:
    revision = db.create_revision(diary_id, SAMPLE, template_version="t")
    db.insert_candidates(
        revision["id"],
        [{"id": candidate_id, "kind": kind, "statement_type": "explicit_statement",
          "payload": payload or {"topic": "环境", "preferred": "安静"},
          "evidence": [{"quote": "安静", "span": [0, 2]}],
          "review_status": "proposed"}],
    )
    return next(c for c in db.list_candidates() if c["id"] == candidate_id)


def test_candidate_review_fence(client):
    db = client.app.state.db
    diary = ensure(client)
    candidate = _seed_candidate(db, diary["id"], "cand-fence-1")
    version = candidate["entity_version"]

    missing = client.post("/api/candidates/cand-fence-1/review", json={"action": "approve"})
    assert missing.status_code == 400, missing.text
    assert missing.json()["detail"]["code"] == "version_required"

    stale = client.post(
        "/api/candidates/cand-fence-1/review",
        json={"action": "approve", "expected_entity_version": version + 5},
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "version_conflict"
    # 拒绝时不落库：候选状态与同步版本都没变
    assert _candidate_status(db, "cand-fence-1") == "proposed"
    assert next(c for c in db.list_candidates() if c["id"] == "cand-fence-1")["entity_version"] == version

    ok = client.post(
        "/api/candidates/cand-fence-1/review",
        json={"action": "approve", "expected_entity_version": version},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "approved"


def test_candidate_review_stale_version_after_other_device_writes(client):
    """另一端已改候选状态后，旧版本审核不能写回。"""
    db = client.app.state.db
    diary = ensure(client)
    candidate = _seed_candidate(db, diary["id"], "cand-fence-2")
    stale = candidate["entity_version"]

    db.set_candidate_status("cand-fence-2", "needs_clarification")
    fresh = next(c for c in db.list_candidates() if c["id"] == "cand-fence-2")["entity_version"]
    assert fresh != stale

    response = client.post(
        "/api/candidates/cand-fence-2/review",
        json={"action": "approve", "expected_entity_version": stale},
    )
    assert response.status_code == 409, response.text
    assert _candidate_status(db, "cand-fence-2") == "needs_clarification"


def test_batch_review_shares_one_group_and_reports_per_item_conflict(client):
    """批量审核：整批一个变化组；过期项单独报冲突，不影响其余项。"""
    db = client.app.state.db
    diary = ensure(client)
    good = _seed_candidate(db, diary["id"], "cand-batch-1")
    bad = _seed_candidate(db, diary["id"], "cand-batch-2",
                          payload={"topic": "音乐", "preferred": "无背景声"})
    since = _max_seq(db)

    response = client.post(
        "/api/candidates/batch-review",
        json={
            "action": "approve",
            "candidate_ids": ["cand-batch-1", "cand-batch-2"],
            "items": [
                {"id": "cand-batch-1", "expected_entity_version": good["entity_version"]},
                # 过期版本：这一项必须被拒绝，另一项仍成功
                {"id": "cand-batch-2", "expected_entity_version": bad["entity_version"] + 7},
            ],
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["approved"] == 1
    assert body["errors"] == 1
    assert {f["id"] for f in body["failed"]} == {"cand-batch-2"}
    assert _candidate_status(db, "cand-batch-2") == "proposed"

    assert_single_business_group(db, since)
    rows = db._conn.execute(
        "SELECT entity_id, entity_type FROM sync_changes WHERE owner_id='pensieve' AND seq>?",
        (since,),
    ).fetchall()
    assert {"cand-batch-1"} == {
        row["entity_id"] for row in rows if row["entity_type"] == "candidate"
    }, [row["entity_id"] for row in rows]


def test_question_answer_fence(client):
    db = client.app.state.db
    diary = ensure(client)
    _seed_candidate(db, diary["id"], "cand-ans-1", kind="fact",
                    payload={"statement": "喜欢安静"})
    assert client.post("/api/questions/generate").status_code == 200
    question = client.get("/api/questions/next").json()["question"]
    assert question is not None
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
              "expected_entity_version": version + 3},
    )
    assert stale.status_code == 409, stale.text
    assert db.get_question(question["id"])["status"] == "open"
    assert db._conn.execute("SELECT count(*) FROM answers_v2").fetchone()[0] == 0

    ok = client.post(
        f"/api/questions/{question['id']}/answers",
        json={"response": "全部准确", "action": "answer",
              "expected_entity_version": version},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "answered"


def test_question_answer_stale_after_other_device_answers(client):
    """另一端已作答后，旧版本作答请求不能基于失效题目状态写回。"""
    db = client.app.state.db
    diary = ensure(client)
    _seed_candidate(db, diary["id"], "cand-ans-2", kind="fact",
                    payload={"statement": "喜欢安静"})
    assert client.post("/api/questions/generate").status_code == 200
    question = client.get("/api/questions/next").json()["question"]
    stale = question["entity_version"]

    first = client.post(
        f"/api/questions/{question['id']}/answers",
        json={"response": "全部准确", "action": "answer",
              "expected_entity_version": stale},
    )
    assert first.status_code == 200, first.text

    replay = client.post(
        f"/api/questions/{question['id']}/answers",
        json={"response": "都不准确", "action": "answer",
              "expected_entity_version": stale},
    )
    assert replay.status_code == 409, replay.text
    # 另一端的新结果没有被旧请求覆盖
    assert db._conn.execute(
        "SELECT raw_response FROM answers_v2 WHERE question_id=? ORDER BY answer_version DESC LIMIT 1",
        (question["id"],),
    ).fetchone()["raw_response"] == "全部准确"


def _live_body_schema(spec, path: str) -> str:
    """取运行中契约里该写入口的请求体 schema（含嵌套 $ref 全量展开后序列化）。"""

    def resolve(node):
        ref = node.get("$ref") if isinstance(node, dict) else None
        if ref:
            return resolve(spec["components"]["schemas"][ref.rsplit("/", 1)[-1]])
        if isinstance(node, dict):
            return {key: resolve(value) for key, value in node.items()}
        if isinstance(node, list):
            return [resolve(item) for item in node]
        return node

    body = spec["paths"][path]["post"]["requestBody"]["content"]["application/json"]["schema"]
    return json.dumps(resolve(body))


def test_answer_and_review_fences_are_in_live_contract(tmp_path):
    """新围栏字段必须出现在生产契约里（与 N1 同一口径）。"""
    app = create_app(db_path=tmp_path / "openapi-fence.db", auth_password="pw")
    spec = app.openapi()
    for path in (
        "/api/questions/{question_id}/answers",
        "/api/candidates/{candidate_id}/review",
        "/api/candidates/batch-review",
    ):
        assert "expected_entity_version" in _live_body_schema(spec, path), path
    # 提交的前端契约同样带这些字段，前端类型才可能真实携带版本。
    committed = (ROOT / "frontend/openapi.json").read_text(encoding="utf-8")
    assert "expected_entity_version" in committed


# —— 10. 事务收尾闭环（T13 三个收尾反例的正式回归） ——————————————
#
# 根上的两段 probe 以「确认缺陷存在」为断言，exit 0 只表示成功复现缺陷。
# 下面是修复后的正式回归：断言全部回滚 / declared == actual / 一 outer 一 group。
# RELEASE 故障使用真实 SQLite authorizer；断言前不手工回滚被测状态。

FLUSH_FAILURE_TRIGGER = (
    "CREATE TRIGGER probe_flush_failure BEFORE UPDATE OF group_size ON sync_changes"
    " BEGIN SELECT RAISE(FAIL, 'synthetic-final-flush-failure'); END"
)

COUNTED_TABLES = ("diaries", "sync_changes", "sync_projection", "sync_entity_registry")


def _table_counts(db):
    return {
        table: db._conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in COUNTED_TABLES
    }


def test_final_flush_failure_rolls_back_every_business_row(client):
    """反例 1：收尾（回填 group_size）失败必须整事务回滚，不能提交半状态。

    ``Database.transaction`` 曾把外层 ``_flush_journal`` 放在 try/except 的
    ``else`` 里，``finally`` 又无条件 RELEASE：回填抛错时跳过 ROLLBACK TO，
    RELEASE 反而把已登记的业务行与日志一起提交（diaries+1 / sync_changes+3 /
    projection+2 / registry+2）。
    """
    db = client.app.state.db
    before = _table_counts(db)
    db._conn.execute(FLUSH_FAILURE_TRIGGER)
    try:
        caught = None
        try:
            db.insert_diary("2026-10-01", "回填失败不应落库的正文")
        except sqlite3.IntegrityError as exc:
            caught = str(exc)
        assert caught == "synthetic-final-flush-failure", f"没有触发回填故障：{caught}"

        deltas = {t: _table_counts(db)[t] - before[t] for t in COUNTED_TABLES}
        assert deltas == {t: 0 for t in COUNTED_TABLES}, f"回填失败仍提交了半状态：{deltas}"
        # 事务结束状态正确：没有半开事务、没有残留变更组
        assert db._transaction_depth == 0
        assert db._journal is None, "失败后不能留下缓存的变更组"
        assert not db._conn.in_transaction, "故障后连接仍处于事务中"

        # 下一次写入必须照常工作（触发器仍在，说明它走的是新的完整事务）
        with pytest.raises(sqlite3.IntegrityError, match="synthetic-final-flush-failure"):
            db.insert_diary("2026-10-02", "第二次写入")
        assert _table_counts(db) == before, "回滚后的下一次写留下了残留"
    finally:
        db._conn.execute("DROP TRIGGER probe_flush_failure")
        db._commit()
    # 故障移除后同一条路径必须能正常提交
    diary = db.insert_diary("2026-10-03", "故障移除后正常提交")
    assert db.get_diary_by_date("2026-10-03")["id"] == diary["id"]
    assert_single_business_group(db, max(before[t] for t in COUNTED_TABLES) - 1)


def test_persistent_release_failure_cleans_connection_and_next_receipt_is_durable(tmp_path):
    db = db_module.Database(tmp_path / "release.db")
    before = _table_counts(db)

    def deny_release(action, first, second, database, source):
        if action == sqlite3.SQLITE_SAVEPOINT and first == "RELEASE":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    try:
        db._conn.set_authorizer(deny_release)
        try:
            with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
                db.insert_diary("2026-10-04", "提交故障必须回滚")
        finally:
            db._conn.set_authorizer(None)
        assert not db._conn.in_transaction, "产品必须清掉失败的最外层事务"
        assert db._transaction_depth == 0
        assert db._journal is None
        assert _table_counts(db) == before
        receipt = db.insert_diary("2026-10-05", "故障后收到回执的正文")
        with sqlite3.connect(db.path) as reader:
            stored = reader.execute("SELECT id FROM diaries WHERE diary_date='2026-10-05'").fetchone()
        assert stored == (receipt["id"],), "返回回执前必须已提交，另一个连接应可读"
        assert not db._conn.in_transaction
    finally:
        db._conn.set_authorizer(None)
        db.close()
    with sqlite3.connect(db.path) as reader:
        assert reader.execute("SELECT id FROM diaries WHERE diary_date='2026-10-05'").fetchone() == (receipt["id"],)


@pytest.mark.parametrize("prior_journal", [False, True])
def test_nested_release_failure_rolls_back_only_failed_work(tmp_path, prior_journal):
    db = db_module.Database(tmp_path / "nested-release.db")
    target, denied = [], []

    def deny_target_release(action, first, second, database, source):
        if action == sqlite3.SQLITE_SAVEPOINT and first == "BEGIN" and not target:
            target.append(second)
        if action == sqlite3.SQLITE_SAVEPOINT and first == "RELEASE" and target and second == target[0] and not denied:
            denied.append(second)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    try:
        since = _max_seq(db)
        with db.transaction():
            if prior_journal:
                db.insert_diary("2026-10-06", "外层先前的合法业务")
            db._conn.set_authorizer(deny_target_release)
            try:
                with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
                    with db.transaction():
                        db.insert_diary("2026-10-07", "被拒绝提交的嵌套业务")
            finally:
                db._conn.set_authorizer(None)
            kept = db.insert_diary("2026-10-08", "外层后续合法业务")
        assert len(target) == len(denied) == 1, "必须命中指定保存点的真实 RELEASE"
        assert db.get_diary_by_date("2026-10-07") is None, "失败的嵌套事务不能被外层带着提交"
        assert db.get_diary_by_date("2026-10-08")["id"] == kept["id"]
        assert bool(db.get_diary_by_date("2026-10-06")) == prior_journal
        assert_single_business_group(db, since)
        assert not db._conn.in_transaction
        with sqlite3.connect(db.path) as reader:
            assert reader.execute("SELECT id FROM diaries WHERE diary_date='2026-10-08'").fetchone() == (kept["id"],)
    finally:
        db._conn.set_authorizer(None)
        db.close()


def test_failed_nested_rollback_aborts_outer_and_rejects_legacy_commit(tmp_path):
    db = db_module.Database(tmp_path / "rollback-failure.db")
    before = _table_counts(db)
    target, denied = [], []

    def deny_nested_rollback(action, first, second, database, source):
        if action == sqlite3.SQLITE_SAVEPOINT and first == "BEGIN" and not target:
            target.append(second)
        if action == sqlite3.SQLITE_SAVEPOINT and first == "ROLLBACK" and target and second == target[0] and not denied:
            denied.append(second)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    try:
        with pytest.raises(sqlite3.DatabaseError):
            with db.transaction():
                db._conn.set_authorizer(deny_nested_rollback)
                try:
                    with db.transaction():
                        db.insert_diary("2026-10-09", "回滚失败时也不能提交的正文")
                        raise ValueError("synthetic business failure")
                except (ValueError, sqlite3.DatabaseError):
                    pass
                finally:
                    db._conn.set_authorizer(None)
                with pytest.raises(sqlite3.DatabaseError):
                    db.create_session()
        assert len(target) == len(denied) == 1
        assert _table_counts(db) == before
        assert db._conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0
        assert not db._conn.in_transaction
        assert db._transaction_depth == 0 and db._journal is None
        receipt = db.insert_diary("2026-10-10", "整体回滚后仍可正常写入")
        with sqlite3.connect(db.path) as reader:
            assert reader.execute("SELECT id FROM diaries WHERE diary_date='2026-10-10'").fetchone() == (receipt["id"],)
    finally:
        db._conn.set_authorizer(None)
        db.close()


def test_journal_first_created_inside_rolled_back_savepoint_is_trimmed(client):
    """反例 2：首次 journal 在被回滚的 nested SAVEPOINT 里创建时也要裁掉。

    进入 nested 时 ``_journal`` 还是 None，内部首次 ``record_change`` 才创建；
    原实现只操作进入时捕获到的 None，保留了已回滚的 ``_seq`` 与缓存上下文，
    于是同组声明 6、实际 3。
    """
    db = client.app.state.db
    since = _max_seq(db)
    assert getattr(db, "_journal", None) is None, "前置条件：外层开始前没有缓存变更组"

    with db.transaction():
        try:
            with db.transaction():
                db.insert_diary("2026-10-06", "内层会被回滚")
                raise ValueError("synthetic inner rollback")
        except ValueError:
            pass
        assert db._journal is None, "首次创建又被回滚的组必须丢弃，不能留下已关闭对象"
        db.insert_diary("2026-10-07", "外层保留的业务")

    dates = sorted(r[0] for r in db._conn.execute("SELECT diary_date FROM diaries"))
    assert "2026-10-06" not in dates, "被回滚的日记仍留在库里"
    assert "2026-10-07" in dates
    # declared == actual：整组只有一个 group_id，且 group_size 等于实际记录数
    assert_single_business_group(db, since)


def test_nested_rollback_trims_existing_journal_group(client):
    """反例 2 的既有 journal 分支：原 mark/trim 语义必须保留。"""
    db = client.app.state.db
    diary = ensure(client, "2026-10-08")
    since = _max_seq(db)

    with db.transaction():
        db.save_draft(diary["id"], "外层第一版")
        assert db._journal is not None, "外层登记后共享组应已存在"
        first_mark = db._journal.mark()
        try:
            with db.transaction():
                db.save_draft(diary["id"], "内层会被回滚")
                db.create_revision(diary["id"], "内层会被回滚的正文", template_version="t")
                raise RuntimeError("内层失败")
        except RuntimeError:
            pass
        assert db._journal.mark() == first_mark, "被回滚保存点内的登记没有裁掉"
        db.save_draft(diary["id"], "外层第二版")

    assert db.get_draft(diary["id"])["body"] == "外层第二版"
    group_id, rows = assert_single_business_group(db, since)
    assert not [r for r in rows if r["entity_type"] == "revision"], (
        "被回滚的 revision 仍留在变化组里"
    )
    assert len([r for r in rows if r["entity_type"] == "draft"]) == 2, [
        r["seq"] for r in rows
    ]


def test_direct_journal_callers_share_the_outer_group(client):
    """反例 3：显式 SyncJournal 调用者不能另开组（DB 级 compound）。

    ``mark_source_stale`` / ``purge_source`` 曾各自 ``new SyncJournal(self)``，
    一个外层事务里的 insert_diary + purge_source 会变成两个 group。
    """
    db = client.app.state.db
    diary = ensure(client, "2026-10-09")
    db.create_revision(diary["id"], SAMPLE, template_version="t")
    since = _max_seq(db)

    with db.transaction():
        inserted = db.insert_diary("2026-10-10", "合成 compound 业务")
        db.purge_source(inserted["id"], content_only=True)

    group_id, rows = assert_single_business_group(db, since)
    assert len(rows) >= 2, f"compound 事务只登记了 {len(rows)} 条变化"


def test_mark_source_stale_shares_the_outer_group(client):
    """反例 3：撤回链路的 mark_source_stale 也走共享组。"""
    db = client.app.state.db
    diary = ensure(client, "2026-10-11")
    seed_item(db, diary["id"])
    db.create_revision(diary["id"], SAMPLE, template_version="t")
    since = _max_seq(db)

    with db.transaction():
        db.mark_source_stale(diary_id=diary["id"])

    group_id, rows = assert_single_business_group(db, since)
    assert rows, "撤回没有登记任何变化"


@pytest.mark.parametrize(
    "name", ["diary_update", "capture", "submit", "withdraw", "purge", "import_apply",
             "candidate_review", "dataset_export_create", "background_extract"]
)
def test_every_write_family_shares_one_group(client, name, monkeypatch):
    """真实 HTTP / 后台路径：一次业务事务 = 一个连续完整组。

    覆盖面是 T01 写入口清单的代表路径，不是把旧 50 项改入参后重跑：
    ``background_extract`` 走的是 ``JobWorker.run_once`` 的真实后台完成路径。
    """
    if name == "background_extract":
        monkeypatch.setenv("PENSIEVE_LLM_BASE_URL", "https://example.invalid/v1")
        monkeypatch.setenv("PENSIEVE_LLM_API_KEY", "test")
        monkeypatch.setattr(
            "server.extract_personal.complete",
            lambda *args, **kwargs: {
                "choices": [{"message": {"content": json.dumps([{
                    "kind": "preference",
                    "payload": {"topic": "环境", "preferred": "安静"},
                    "statement_type": "explicit_statement",
                    "evidence": [{"block": "内容", "quote": "安静", "span": [0, 2]}],
                }])}}],
            },
        )
    db = client.app.state.db
    diary = ensure(client, "2026-10-12")
    db.create_revision(diary["id"], SAMPLE, template_version="t")
    seed_item(db, diary["id"])
    version = client.get(f"/api/diaries/{diary['id']}").json()["version"]
    draft_version = db.get_draft(diary["id"])["draft_version"]
    since = _max_seq(db)

    if name == "diary_update":
        response = client.put(
            f"/api/diaries/{diary['id']}",
            json={"content": SAMPLE + "\n收尾。", "expected_version": version},
        )
    elif name == "capture":
        response = client.post(
            f"/api/diaries/{diary['id']}/capture",
            json={"body": SAMPLE, "capture_mode": "freeform",
                  "expected_version": draft_version,
                  "idempotency_key": uuid.uuid4().hex, "accepted_spans": []},
        )
    elif name == "submit":
        response = client.post(
            f"/api/diaries/{diary['id']}/submit",
            json={"body": SAMPLE, "expected_version": draft_version},
        )
    elif name == "withdraw":
        response = client.post(
            f"/api/diaries/{diary['id']}/withdraw",
            json={"reason": "收尾回归", "expected_version": version},
        )
    elif name == "purge":
        response = client.post(
            f"/api/diaries/{diary['id']}/purge",
            json={"scope": "all", "confirm": True, "expected_version": version},
        )
    elif name == "import_apply":
        item = {
            "schema_version": "personal-dataset/1", "id": f"imp-{name}",
            "logical_id": f"l-imp-{name}", "item_version": 1, "owner_id": "pensieve",
            "kind": "fact", "payload": {"statement": "导入"}, "display_text": "导入",
            "statement_type": "explicit_statement",
            "evidence": [{"block": "内容", "quote": "原文"}],
            "review_status": "approved", "memory_eligible": False, "export_eligible": True,
        }
        content = json.dumps(item, ensure_ascii=False) + "\n"
        preview = client.post("/api/imports/preview", json={"content": content}).json()
        response = client.post(
            "/api/imports/apply",
            json={"content": content, "content_hash": preview["content_hash"]},
        )
    elif name == "candidate_review":
        revision = db.create_revision(diary["id"], SAMPLE, template_version="t")
        db.insert_candidates(
            revision["id"],
            [{"id": f"cand-{name}", "kind": "preference",
              "statement_type": "explicit_statement",
              "payload": {"topic": "环境", "preferred": "安静"},
              "evidence": [{"quote": "安静", "span": [0, 2]}],
              "review_status": "proposed"}],
        )
        cand_version = next(
            c["entity_version"] for c in db.list_candidates() if c["id"] == f"cand-{name}"
        )
        since = _max_seq(db)
        response = client.post(
            f"/api/candidates/cand-{name}/review",
            json={"action": "approve", "expected_entity_version": cand_version},
        )
    elif name == "dataset_export_create":
        item_version = client.get("/api/items").json()["dataset_version"]
        response = client.post(
            "/api/datasets/exports",
            json={"format": "personal-jsonl", "expected_version": item_version},
        )
    else:  # background_extract
        submitted = client.post(
            f"/api/diaries/{diary['id']}/submit",
            json={"body": SAMPLE + "\n我平时喜欢安静的工作环境。",
                  "expected_version": draft_version},
        )
        assert submitted.status_code == 200, submitted.text
        since = _max_seq(db)
        assert client.app.state.job_worker.run_once() is True, "后台任务没有执行"
        response = client.get(f"/api/jobs/{submitted.json()['job_id']}")
        assert response.json()["status"] == "succeeded", response.text

    assert response.status_code == 200, response.text
    assert_single_business_group(db, since)


def test_flush_failure_never_commits_via_release(client):
    """反例 1 的端到端口径：HTTP 路径下收尾失败也不留业务/投影/日志/版本。"""
    db = client.app.state.db
    before = _table_counts(db)
    before_version = client.get("/api/items").json()["dataset_version"]
    db._conn.execute(FLUSH_FAILURE_TRIGGER)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="synthetic-final-flush-failure"):
            client.post(
                "/api/diaries", json={"diary_date": "2026-10-13", "content": SAMPLE}
            )
        assert _table_counts(db) == before, "HTTP 路径下收尾失败仍提交了半状态"
        assert client.get("/api/items").json()["dataset_version"] == before_version
        assert db._journal is None
        assert not db._conn.in_transaction
    finally:
        db._conn.execute("DROP TRIGGER probe_flush_failure")
        db._commit()
    assert client.post(
        "/api/diaries", json={"diary_date": "2026-10-13", "content": SAMPLE}
    ).status_code == 201


def test_unrecoverable_rollback_closes_connection_without_committing(tmp_path):
    path = tmp_path / "unrecoverable-rollback.db"
    db = db_module.Database(path)

    def deny_release_and_full_rollback(action, first, second, database, source):
        if ((action == sqlite3.SQLITE_SAVEPOINT and first == "RELEASE")
                or (action == sqlite3.SQLITE_TRANSACTION and first == "ROLLBACK")):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    try:
        db._conn.set_authorizer(deny_release_and_full_rollback)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            db.insert_diary("2026-10-27", "无法回滚时也不能提交的正文")
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            db._conn.execute("SELECT count(*) FROM diaries")
    finally:
        db.close()
    recovered = db_module.Database(path)
    try:
        assert recovered.get_diary_by_date("2026-10-27") is None
        assert recovered._conn.execute("SELECT count(*) FROM sync_changes").fetchone()[0] == 0
        receipt = recovered.insert_diary("2026-10-28", "新连接正常写入")
        with sqlite3.connect(path) as reader:
            assert reader.execute("SELECT id FROM diaries WHERE diary_date='2026-10-28'").fetchone() == (receipt["id"],)
    finally:
        recovered.close()


# —— 11. T13 B1/B2/B3：存量 entity_version=0、skip 围栏、验收脚本 —————
#
# 三个缺陷都由真实 HTTP + 真实临时 SQLite 复现过（旧源均失败）：
#   B1 GET 返回 entity_version=0 的存量候选/题目，原样回传时被 ge=1 挡成 422；
#   B2 /questions/{id}/skip 无版本写可把已 answered 的题目改回 deferred；
#   B3 tools/evaluate_personal.py 未随围栏升级，README 验收命令断在 submit。


def _downgrade_entity_version(db, entity_type: str, entity_id: str) -> None:
    """把实体降到“尚未登记”的存量形态：registry 无行、sync_changes 无行。

    这是旧版本库经迁移后真实可达的状态（登记表是同步功能后才有的），
    比「删掉当前 registry 伪造历史」更接近现场；只是模拟存量，不是删数据。
    """
    with db.transaction():
        db._conn.execute(
            "DELETE FROM sync_entity_registry WHERE entity_type=? AND entity_id=?",
            (entity_type, entity_id),
        )
        db._conn.execute(
            "DELETE FROM sync_changes WHERE entity_type=? AND entity_id=?",
            (entity_type, entity_id),
        )


def test_legacy_zero_version_candidate_is_not_rejected(client):
    """B1：存量候选 entity_version=0 时，GET 令牌可原样用于单项审核。"""
    db = client.app.state.db
    diary = ensure(client)
    candidate = _seed_candidate(db, diary["id"], "cand-legacy-0")
    _downgrade_entity_version(db, "candidate", "cand-legacy-0")

    listed = client.get("/api/candidates/pending").json()["candidates"]
    stale_again = next(c for c in listed if c["id"] == "cand-legacy-0")
    assert stale_again["entity_version"] == 0, "存量实体的 GET 必须返回 0 令牌"
    assert candidate["entity_version"] >= 1, "夹具本身应先产生过变化"

    zero = client.post(
        "/api/candidates/cand-legacy-0/review",
        json={"action": "approve", "expected_entity_version": 0},
    )
    assert zero.status_code == 200, zero.text
    assert zero.json()["status"] == "approved"
    # 首次写从 0 递增（审核会登记状态变化与审核日志，故 ≥1 而非恰好 1）
    after = next(c for c in db.list_candidates() if c["id"] == "cand-legacy-0")["entity_version"]
    assert after >= 1, after
    # 旧的 0 令牌在首次写之后即失效
    assert client.post(
        "/api/candidates/cand-legacy-0/review",
        json={"action": "reject", "expected_entity_version": 0},
    ).status_code == 409
    assert_journaled(db, "candidate", "cand-legacy-0", lifecycle="accepted")


def test_legacy_zero_version_answer_and_batch_review(client):
    """B1：作答与批量审核同样接受 0 令牌；旧 0 在首次写后 409。"""
    db = client.app.state.db
    diary = ensure(client)
    _seed_candidate(db, diary["id"], "cand-legacy-q", kind="fact",
                    payload={"statement": "喜欢安静"})
    assert client.post("/api/questions/generate").status_code == 200
    question = client.get("/api/questions/next").json()["question"]
    assert question is not None
    _downgrade_entity_version(db, "question", question["id"])
    assert client.get("/api/questions/next").json()["question"]["entity_version"] == 0

    # 批量审核用的候选必须在作答之后新建：上面的作答会把已存在的同批候选一并 approve。
    _seed_candidate(db, diary["id"], "cand-legacy-b1", kind="preference",
                    payload={"topic": "灯光", "preferred": "暖色"})
    _downgrade_entity_version(db, "candidate", "cand-legacy-b1")
    assert next(c for c in client.get("/api/candidates/pending").json()["candidates"]
                if c["id"] == "cand-legacy-b1")["entity_version"] == 0

    answered = client.post(
        f"/api/questions/{question['id']}/answers",
        json={"response": "全部准确", "action": "answer", "expected_entity_version": 0},
    )
    assert answered.status_code == 200, answered.text
    assert answered.json()["status"] == "answered"
    assert next(q for q in db.list_questions(status=None)
                if q["id"] == question["id"])["entity_version"] == 1

    replay = client.post(
        f"/api/questions/{question['id']}/answers",
        json={"response": "都不准确", "action": "answer", "expected_entity_version": 0},
    )
    assert replay.status_code == 409, replay.text

    _downgrade_entity_version(db, "candidate", "cand-legacy-b1")
    batch = client.post(
        "/api/candidates/batch-review",
        json={"action": "reject", "candidate_ids": ["cand-legacy-b1"],
              "items": [{"id": "cand-legacy-b1", "expected_entity_version": 0}]},
    )
    assert batch.status_code == 200, batch.text
    assert batch.json()["rejected"] == 1, batch.text


def test_positive_version_paths_keep_working(client):
    """放宽下界不放松 CAS：正数新实体的原有流程不变。"""
    db = client.app.state.db
    diary = ensure(client)
    candidate = _seed_candidate(db, diary["id"], "cand-positive")
    version = candidate["entity_version"]
    assert version >= 1
    assert client.post(
        "/api/candidates/cand-positive/review",
        json={"action": "approve", "expected_entity_version": version},
    ).status_code == 200
    assert client.post(
        "/api/candidates/cand-positive/review",
        json={"action": "reject", "expected_entity_version": version},
    ).status_code == 409


def test_skip_question_fence_rejects_versionless_and_stale(client):
    """B2：缺版本 400、陈旧/超前 409，且都不落库。"""
    db = client.app.state.db
    diary = ensure(client)
    _seed_candidate(db, diary["id"], "cand-skip-1", kind="fact",
                    payload={"statement": "喜欢安静"})
    assert client.post("/api/questions/generate").status_code == 200
    question = client.get("/api/questions/next").json()["question"]
    assert question is not None
    version = question["entity_version"]

    missing = client.post(f"/api/questions/{question['id']}/skip")
    assert missing.status_code == 400, missing.text
    assert missing.json()["detail"]["code"] == "version_required"
    assert missing.json()["detail"]["current_version"] == version

    for bad in (version - 1 if version else 0, version + 99, 99999):
        stale = client.post(f"/api/questions/{question['id']}/skip",
                            json={"expected_entity_version": bad})
        expected_code = 409 if version else 400
        assert stale.status_code == expected_code, (bad, stale.text)
    assert db.get_question(question["id"])["status"] == "open"
    assert next(q for q in db.list_questions(status=None)
                if q["id"] == question["id"])["entity_version"] == version

    ok = client.post(f"/api/questions/{question['id']}/skip",
                     json={"expected_entity_version": version})
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "deferred"
    assert_journaled(db, "question", question["id"], lifecycle="skipped")


def test_skip_cannot_overwrite_answer_from_other_device(client):
    """B2 核心：另一端已作答后，旧快照 skip 不得把状态改回 deferred。"""
    db = client.app.state.db
    diary = ensure(client)
    _seed_candidate(db, diary["id"], "cand-skip-2", kind="fact",
                    payload={"statement": "喜欢安静"})
    assert client.post("/api/questions/generate").status_code == 200
    question = client.get("/api/questions/next").json()["question"]
    stale = question["entity_version"]

    first = client.post(
        f"/api/questions/{question['id']}/answers",
        json={"response": "全部准确", "action": "answer",
              "expected_entity_version": stale},
    )
    assert first.status_code == 200, first.text

    for bad in (stale, stale + 1, 99999):
        blocked = client.post(f"/api/questions/{question['id']}/skip",
                              json={"expected_entity_version": bad})
        assert blocked.status_code == 409, (bad, blocked.text)

    after = db.get_question(question["id"])
    assert after["status"] == "answered"
    assert after["entity_version"] > stale
    # 业务/registry/投影/日志四处都保持已答状态
    assert db._conn.execute(
        "SELECT lifecycle FROM sync_entity_registry WHERE entity_type='question' AND entity_id=?",
        (question["id"],),
    ).fetchone()["lifecycle"] == "answered"
    projection = json.loads(db._conn.execute(
        "SELECT projection_json FROM sync_projection WHERE entity_type='question' AND entity_id=?",
        (question["id"],),
    ).fetchone()["projection_json"])
    assert projection["state"] == "answered"
    assert journal_rows(db, "question", question["id"])[-1]["lifecycle"] == "answered"
    assert db._conn.execute(
        "SELECT raw_response FROM answers_v2 WHERE question_id=? ORDER BY answer_version DESC LIMIT 1",
        (question["id"],),
    ).fetchone()["raw_response"] == "全部准确"

    # 拿当前版本 skip 也不合法：已答题目只能走更正流程重新打开
    current = client.get("/api/questions/next")
    assert current.json()["question"] is None
    forbidden = client.post(f"/api/questions/{question['id']}/skip",
                            json={"expected_entity_version": after["entity_version"]})
    assert forbidden.status_code == 409, forbidden.text


def test_skip_fence_is_in_live_and_committed_contract():
    """B2 契约同步：live app.openapi() 与提交的 openapi.json 都带围栏字段。"""
    from server.main import create_app as _create_app  # 局部导入避免遮蔽夹具

    with tempfile.TemporaryDirectory() as directory:
        app = _create_app(db_path=Path(directory) / "skip-contract.db", auth_password="pw")
        try:
            spec = app.openapi()
        finally:
            app.state.db.close()
    live = _live_body_schema(spec, "/api/questions/{question_id}/skip")
    assert "expected_entity_version" in live, live
    # SkipBody 是「有请求体或 None」的联合：字段落在 anyOf → $ref → components，
    # minimum 在字段自身（nullable anyOf）上。直接读 body.properties 会得到 {}。
    assert '"minimum": 0' in live.replace('": 0.0', '": 0'), live
    committed = json.loads((ROOT / "frontend/openapi.json").read_text(encoding="utf-8"))
    committed_body = _live_body_schema(committed, "/api/questions/{question_id}/skip")
    assert "expected_entity_version" in committed_body, committed_body
    assert '"minimum": 0' in committed_body.replace('": 0.0', '": 0'), committed_body


def test_evaluate_personal_journey_passes_real_version_fences(tmp_path):
    """B3：README 验收脚本在回环假模型下真正跑完整旅程。

    围栏修好后脚本必须从实际响应取版本，而不是删命令/放宽断言通过。
    假模型只用 tests/eval_model_fixture.py 的回环 handler：只听 127.0.0.1，
    按四个原输入确定地产出合规引用/decision，不碰真实模型与密钥；既有
    e2e_server.ModelHandler 不会产 unknown_reason 所需的 decision，无法触发
    该数据质量断言。--env-file 显式指向一个空文件，绝不读工作目录的 .env。
    """
    import subprocess
    import threading
    from http.server import ThreadingHTTPServer

    from tests.eval_model_fixture import EvaluationModelHandler

    model = ThreadingHTTPServer(("127.0.0.1", 0), EvaluationModelHandler)
    threading.Thread(target=model.serve_forever, daemon=True).start()
    env_file = tmp_path / "empty.env"
    env_file.write_text("# 显式空环境文件：不加载任何真实密钥\n", encoding="utf-8")
    output = tmp_path / "evaluation.json"
    env = {
        **os.environ,
        "PENSIEVE_LLM_BASE_URL": f"http://127.0.0.1:{model.server_port}/v1",
        "PENSIEVE_LLM_API_KEY": "test-only",
        "PENSIEVE_LLM_MODEL": "fixture",
        "PENSIEVE_AGENT_RUNTIME": "pi",
    }
    env.pop("PENSIEVE_DB", None)
    try:
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools/evaluate_personal.py"),
             "--env-file", str(env_file), "--output", str(output)],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=300,
        )
    finally:
        model.shutdown()
        model.server_close()
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-4000:]
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["synthetic_inputs_only"] is True
    assert report["journey"]["confirmed_items"] > 0
    assert report["journey"]["memory_recall"] is True
    assert report["journey"]["export_rows"] > 0
    assert [c["name"] for c in report["cases"]] == [
        "explicit_preference", "action_not_preference", "unknown_reason", "quoted_third_party",
    ]
    assert all(c["exact_quotes"] == c["evidence_total"] for c in report["cases"])


# —— 8. S3：以真实注册路由为参照的写入口覆盖与漏项检测 ————————————

# 这里的“写路由集合”不是手写的：从真实 `create_app`（显式新临时库 + 自造口令）
# 的路由表里推导；每个写路由必须映射到一个**真实执行它**的冻结用例，或有显式
# 排除理由。`inventory:` 引用会在隔离 app 里重跑该用例并记录真实命中的
# (method, path)，再与路由模板逐一对照；`test:` 引用是该模块里已存在、在整套
# 测试中真实执行且自身含业务/日志断言的用例，这里只额外静态核对函数存在与
# 路由字面片段（文本出现不等于成功写，因此 `test:` 只用于已有真实旅程的引用，
# 不能据此宣称每个路由都动态证实了业务+journal 原子）。GET today 的草稿补建是
# 业务写，单独列入并在同一套动态命中检查下验证；download/capabilities 的辅助
# 持久写与其余只读 GET 分别具名归类。

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

WRITE_ROUTE_CASES = {
    # 日记与草稿
    ("POST", "/api/diaries"): "inventory:diary_create",
    ("POST", "/api/diaries/ensure"): "test:test_writing::test_ensure_diary_idempotent",
    ("PUT", "/api/diaries/{diary_id}"): "inventory:diary_update",
    ("PUT", "/api/diaries/{diary_id}/draft"): "inventory:draft_save",
    ("POST", "/api/diaries/{diary_id}/submit"): "inventory:diary_submit",
    ("POST", "/api/diaries/{diary_id}/capture"): "inventory:capture",
    ("POST", "/api/diaries/{diary_id}/extract"): "inventory:extract",
    ("POST", "/api/diaries/{diary_id}/withdraw"): "inventory:diary_withdraw",
    ("POST", "/api/diaries/{diary_id}/purge"): "inventory:diary_purge",
    ("DELETE", "/api/diaries/{diary_id}"): "inventory:diary_delete",
    # 候选 / 条目 / 题目
    ("POST", "/api/candidates/{candidate_id}/review"): "inventory:candidate_review",
    ("POST", "/api/candidates/batch-review"):
        "test:test_mobile_sync_write_coverage::test_batch_review_shares_one_group_and_reports_per_item_conflict",
    ("POST", "/api/items/{item_id}/supersede"): "inventory:item_supersede",
    ("POST", "/api/items/{item_id}/revoke"): "inventory:item_revoke",
    ("POST", "/api/items/{item_id}/review"): "inventory:item_review",
    ("POST", "/api/questions/generate"): "inventory:questions_generate",
    ("POST", "/api/questions/{question_id}/answers"): "inventory:question_answer",
    ("POST", "/api/questions/{question_id}/skip"):
        "test:test_mobile_sync_write_coverage::test_skip_question_fence_rejects_versionless_and_stale",
    # 判断案例 / 处理重试
    ("POST", "/api/judgment-cases/{case_id}/answers"): "inventory:judgment_answer",
    ("POST", "/api/judgment-cases/{case_id}/review"): "inventory:judgment_review",
    ("POST", "/api/processing/{run_id}/retry"): "inventory:processing_retry",
    ("POST", "/api/jobs/{job_id}/retry"): "test:test_writing::test_job_idempotent_and_retry",
    # 导出 / 导入 / 恢复
    ("POST", "/api/datasets/exports"): "inventory:dataset_export_create",
    ("POST", "/api/dataset-exports/preview"):
        "test:test_judgment_review_export::test_export_preview_partition_conflict_invalidates_export_with_journal",
    ("POST", "/api/dataset-exports"):
        "test:test_judgment_review_export::test_user_review_export_lifecycle",
    ("POST", "/api/imports/apply"): "inventory:import_apply",
    ("POST", "/api/import"): "test:test_api::test_import_accepts_new_row",
    ("POST", "/api/backups/restore"):
        "test:test_refactor_regressions::test_complete_backup_restores_through_public_api",
    # 旧标注 records（不在冻结 EntityType，只做行级版本围栏）
    ("POST", "/api/records"): "inventory:records_legacy_put",
    ("PUT", "/api/records/{record_id}"): "inventory:records_legacy_put",
    ("POST", "/api/records/{record_id}/skip"):
        "test:test_mobile_sync_write_coverage::test_records_version_checks_run_inside_transaction",
    ("POST", "/api/records/{record_id}/unskip"):
        "test:test_mobile_sync_write_coverage::test_records_version_checks_run_inside_transaction",
    ("DELETE", "/api/records/{record_id}"):
        "test:test_mobile_sync_write_coverage::test_records_version_checks_run_inside_transaction",
    # T15 操作写入口：真实 POST 信封（本批起含 capture）
    ("POST", "/api/mobile-sync/operations"): "inventory:operations_capture",
    # T14 读模型：运行时快照与首次 complete 是真实写入口（不写业务实体）
    ("POST", "/api/mobile-sync/snapshots"):
        "test:test_mobile_sync_snapshots::test_http_snapshot_fixed_h_and_h2_window_over_http",
    ("POST", "/api/mobile-sync/snapshots/{snapshot_id}/complete"):
        "test:test_mobile_sync_snapshots::test_http_snapshot_fixed_h_and_h2_window_over_http",
    # 旧生成 / 种子
    ("POST", "/api/generate"): "test:test_api::test_generate_accepts_scene_prompt",
    ("POST", "/api/seed/life"): "test:test_api::test_seed_life_and_demo",
    ("POST", "/api/seed/demo"): "test:test_api::test_seed_life_and_demo",
    # 外部 AI Agent 接入（安全追加日记草稿复用 save_draft / save_capture，同事务落同步日志）
    ("POST", "/api/agent/v1/diaries/append"): "test:test_agent_api::test_agent_append_diary_journals_sync_changes",
}

# 只写认证/内存/纯计算/只读的入口：显式排除并给出理由，不静默当已覆盖。
WRITE_ROUTE_EXCLUSIONS = {
    ("POST", "/api/login"): "认证入口：只写 sessions 会话表，不是业务数据；登录/限流各有测试",
    ("POST", "/api/logout"): "认证入口：只删会话行与 cookie，不写业务数据",
    ("POST", "/api/templates/parse"): "纯解析计算，不写任何持久数据",
    ("POST", "/api/templates/repair"): "纯结构修复计算，不写任何持久数据",
    ("POST", "/api/imports/preview"): "只读预览：解析/冲突报告，preview_id 不持久化",
    ("POST", "/api/processing/{run_id}/cases/batch"): "只读批量查询；test_judgment_batch_read 验证所有数据库表不变",
    ("POST", "/api/inbox/preview"): "只读预览：解析上传资料，不持久化任何数据",
    ("POST", "/api/inbox/extract"): "纯解析计算：上传文件进临时目录解析，不落库",
    ("POST", "/api/inbox/apply"): "只写收件箱本地表 import_batches/inbox_documents；原文不并入日记，不是同步实体",
    ("POST", "/api/inbox/batches/{batch_id}/undo"): "只删收件箱本地表的文档行，批次历史保留，不涉及同步实体",
    ("PUT", "/api/diaries/{diary_id}/state"): "只写轻量日记状态表 diary_states（情绪/精力等标签），不改日记正文或同步实体",
    ("POST", "/api/thinking/stream"): "实时思考图谱 SSE 流式生成与检查点写入（本地 thought_checkpoints 表，非移动同步实体）",
    ("POST", "/api/thinking/checkpoints"): "实时思考图谱手动里程碑检查点写入（thought_checkpoints 表，非移动同步实体）",
    ("POST", "/api/thinking/rollback"): "实时思考图谱分支回退与归档（thought_checkpoints 表，非移动同步实体）",
    ("POST", "/api/thinking/pin-reference"): "将用户确认的历史参考锚定至当前思考检查点（thought_checkpoints 表，非移动同步实体）",
    ("POST", "/api/thinking/diverge"): "基于选中节点执行局部发散推演 SSE（非移动同步实体）",
    ("POST", "/api/thinking/nodes/adopt"): "采纳思考图谱候选节点并落库检查点（thought_checkpoints 表，非移动同步实体）",
    ("POST", "/api/thinking/synthesize"): "纯拓扑汇编思考图谱节点为草稿建议文本（不直接改写同步实体）",
    ("POST", "/api/thinking/export"): "纯只读思考图谱与日记图谱全格式序列化导出（可选按 diary_id 只读查询已挂载文献引用元数据，不写入任何数据库表或同步实体）",
    ("POST", "/api/thinking/tour"): "纯只读 AI 全局镜头导读流式 SSE（不写入任何数据库表、检查点或同步实体）",
    ("POST", "/api/thinking/card-chat"): "纯只读选卡锚定全文问答 SSE（不修改卡片、图谱、正文或任何持久表）",
    ("POST", "/api/thinking/references/attach"): "为思考节点挂载本地文献并分块（knowledge_document_chunks / thinking_node_references 本地思考表）",
    ("POST", "/api/thinking/knowledge/quick-add"): "快速添加思考知识库参考资料（inbox_documents / knowledge_document_meta 本地表）",
    ("PUT", "/api/thinking/knowledge/{doc_id}"): "更新思考知识库文档元数据（knowledge_document_meta 本地表）",
    ("POST", "/api/thinking/knowledge/batch-mode"): "单事务批量切换多份资料知识库参与模式（knowledge_document_meta 本地表，非移动同步实体）",
    ("PUT", "/api/thinking/profile"): "更新个人认知画像配置（personal_profiles 本地表，非移动同步实体）",
    ("POST", "/api/thinking/routing-cases/capture"): "思考图谱微交互伴随采样幂等暂存（thinking_routing_cases 本地思考表，非移动同步实体）",
    ("POST", "/api/thinking/routing-cases/retract-prune"): "删废卡 30s 交互自抵消撤销刚暂存的未审草稿（thinking_routing_cases 本地思考表，非移动同步实体）",
    ("PATCH", "/api/thinking/routing-cases/{case_id}"): "思考图谱路由与方案偏好单条校准审核与训练授权（thinking_routing_cases 本地表，乐观锁）",
    ("POST", "/api/thinking/routing-cases/batch-review"): "思考图谱路由与方案偏好一键批量审核与独立训练授权（thinking_routing_cases 本地表）",
    ("POST", "/api/thinking/routing-cases/export"): "无持久写副作用的双通道防泄漏 AgentJev 合流导出（只读事务快照）",
    ("POST", "/api/thinking/gateway-tuning/run"): "0.6B 认知网关本地微调、门禁校验与 :30001 热重载（仅写 Git 忽略的 runs.json，不写 SQLite 同步实体）",
    ("POST", "/api/thinking/gateway-tuning/rollback"): "0.6B 认知网关原子回退至通用基线权重（仅更新 runs.json，不写 SQLite 同步实体）",
    ("POST", "/api/thinking/boards"): "新建独立思维导图画布（thinking_boards 本地思考表，非移动同步实体）",
    ("POST", "/api/thinking/boards/split-subtree"): "将思考图谱子树原子拆分为独立专题子画板并建立双向传送门（仅写 thinking_boards/thought_checkpoints/thinking_node_references 本地表，非移动同步实体）",
    ("POST", "/api/thinking/boards/import"): "导入外部文件为独立思考画板（thinking_boards 本地表，非移动同步实体）",
    ("PUT", "/api/thinking/boards/{board_id}"): "更新独立思维导图画布标题、正文与状态（thinking_boards 本地思考表，非移动同步实体）",
    ("DELETE", "/api/thinking/boards/{board_id}"): "删除独立思维导图画布及其检查点与文献挂载（thinking_boards 本地表，非移动同步实体）",
    ("POST", "/api/thinking/lite-conflicts/{conflict_id}/resolve"): "在单事务内解决离线副库同步双端冲突并更新活动分支与账本基线（本地思考表，非移动同步实体）",
    ("POST", "/api/thinking/lite-sync"): "桌面端按需增量同步离线插件副库（仅写 thinking_boards/thought_checkpoints/inbox_documents/lite_sync_* 本地表，非移动同步实体）",
    ("POST", "/api/agent-tokens"): "认证控制入口：仅写非备份 agent_tokens 令牌哈希表，不是业务同步数据",
    ("DELETE", "/api/agent-tokens/{token_id}"): "认证控制入口：仅更新 agent_tokens.revoked_at 吊销状态，不是业务同步数据",
    ("POST", "/api/agent/v1/boards/upsert"): "外部 Agent 新建或追加本地思考画板（thinking_boards 本地表，非移动同步实体）",
    ("POST", "/api/agent/v1/boards/import"): "外部 Agent 导入文件新建本地思考画板（thinking_boards 本地表，非移动同步实体）",
    ("POST", "/api/agent/v1/boards/push-cards"): "外部 Agent 直接推送 IBIS 语义卡片至本地思考画板（thinking_boards 本地表，非移动同步实体）",
    ("POST", "/api/agent/v1/references/attach"): "外部 Agent 挂载参考文献到思考画板（仅写 import_batches/inbox_documents/knowledge_document_meta/knowledge_document_chunks/thinking_boards/thinking_node_references/thought_checkpoints 本地表及 agent_tokens.last_used_at，不触碰移动同步实体）",
    ("POST", "/api/agent/v1/inbox/add"): "外部 Agent 投递资料收件箱（import_batches/inbox_documents/knowledge_document_meta 本地表）",
    ("POST", "/api/agent/v1/thinking/generate-cards"): "外部 Agent 同步聚合思考图谱卡片生成（可选写 thought_checkpoints 本地表，非移动同步实体）",
    ("POST", "/api/agent/v1/thinking/diverge-card"): "外部 Agent 同步聚合节点发散（可选写 thought_checkpoints 本地表，非移动同步实体）",
    ("POST", "/api/agent/v1/thinking/triage-diagnostic"): "外部 Agent 零模型确定性拆解报错堆栈或 git diff 并召回历史踩坑候选（可选写 thinking_boards/thought_checkpoints 本地表，零日记与个人数据集触碰，非移动同步实体）",
    ("POST", "/api/agent/v1/thinking/summarize"): "外部 Agent 图谱合流与模型总结（可选新建 thinking_boards 本地表，非移动同步实体）",
    ("POST", "/api/agent/v1/screenshot"): "外部 Agent 只读截屏与画板矢量/位图快照（不写业务同步表，仅在校验令牌时更新 agent_tokens.last_used_at）",
    ("POST", "/api/agent/v1/mcp/call"): "外部 Agent 动态 MCP 统一分发入口（全部写操作委托给既有受测路由函数，保留原有权限与同步日志不变量）",
}

# 读接口里的业务写（T01 §2 第 9 条）：GET today 会补建草稿。
SIDE_EFFECT_READ_CASES = {
    ("GET", "/api/diaries/today"): "inventory:diary_today_backfill",
}

# 读接口里的辅助控制表持久写：不是新的同步业务实体，但必须具名归类，
# 不能笼统说“GET 都只读”。
READ_AUXILIARY_WRITE_CASES = {
    ("GET", "/api/dataset-exports/{export_id}/download"):
        "辅助控制写：成功的判断导出下载写 dataset_split_assignments.training_exposed_at"
        "（训练暴露时间），不新增同步实体；已有判断导出下载旅程覆盖",
    ("GET", "/api/mobile-sync/capabilities"):
        "T12 控制元数据：首访惰性创建 sync_metadata，不新增同步实体；"
        "test_mobile_sync_migration 已有 HTTP 与并发证据",
    ("GET", "/api/agent/v1/context"):
        "认证控制写：校验 Agent 令牌时节流更新 agent_tokens.last_used_at，不新增同步实体；"
        "test_agent_api 覆盖读取与吊销",
    ("GET", "/api/agent/v1/boards/{board_id}"):
        "认证控制写：校验 Agent 令牌时节流更新 agent_tokens.last_used_at，不新增同步实体；"
        "test_agent_api 覆盖画板读取",
    ("GET", "/api/agent/v1/search"):
        "认证控制写：校验 Agent 令牌时节流更新 agent_tokens.last_used_at，只读检索工作区卡片与文献；"
        "test_alignment_thinking_mcp_fixes 覆盖全局检索",
    ("GET", "/api/agent/v1/references/{doc_id}"):
        "认证控制写：校验 Agent 令牌时节流更新 agent_tokens.last_used_at，并按需补建只读文献偏移分块派生缓存，不触碰移动同步实体",
    ("GET", "/api/agent/v1/boards/{board_id}/export"):
        "认证控制写：校验 Agent 令牌时节流更新 agent_tokens.last_used_at，不新增同步实体；"
        "test_thinking_io 覆盖画板导出",
    ("GET", "/api/agent/v1/mcp/manifest"):
        "认证控制写：校验 Agent 令牌时节流更新 agent_tokens.last_used_at，只读返回动态 MCP 清单；"
        "test_agent_api 与 test_pensieve_mcp_cli 覆盖动态发现",
    ("GET", "/api/agent/v1/mcp/resources/board-html"):
        "认证控制写：校验 Agent 令牌时节流更新 agent_tokens.last_used_at，只读返回最新 MCP App HTML；"
        "test_agent_api 与 test_pensieve_mcp_cli 覆盖动态资源拉取",
}

# 其余 GET 按当前读取链具名归类为只读（业务读 / 纯计算 / 会话 / 控制表读取）。
# 集合必须与真实 app.routes 的 GET 完全相等：新增 GET 必须显式归类。
READ_ONLY_ROUTE_CASES = {
    ("GET", "/api/backup"): "只读导出全量备份 JSON；恢复写入口另列",
    ("GET", "/api/candidates/pending"): "只读待审候选",
    ("GET", "/api/coverage"): "只读覆盖率聚合",
    ("GET", "/api/datasets/exports"): "只读个人导出列表",
    ("GET", "/api/datasets/exports/{export_id}"): "只读个人导出文件",
    ("GET", "/api/diaries"): "只读日记列表（读快照）",
    ("GET", "/api/diaries/{diary_id}"): "只读日记详情（读快照）",
    ("GET", "/api/inbox"): "只读收件箱文档与批次列表（本地导入状态）",
    ("GET", "/api/inbox/{document_id}"): "只读收件箱单篇文档（本地导入状态）",
    ("GET", "/api/diaries/{diary_id}/insights"): "只读日记洞察",
    ("GET", "/api/diaries/{diary_id}/revisions"): "只读不可变修订列表",
    ("GET", "/api/diaries/{diary_id}/revisions/{revision_id}"): "只读单条不可变修订原文详情",
    ("GET", "/api/events"): "只读审核事件",
    ("GET", "/api/export"): "只读旧标注导出",
    ("GET", "/api/health"): "只读存活探针",
    ("GET", "/api/items"): "只读条目列表",
    ("GET", "/api/jobs"): "只读作业列表",
    ("GET", "/api/jobs/{job_id}"): "只读作业详情",
    ("GET", "/api/judgment-cases"): "只读判断案例列表",
    ("GET", "/api/judgment-cases/{case_id}"): "只读判断案例详情",
    ("GET", "/api/judgment-cases/{case_id}/preview"): "只读模型输入预览，不写持久数据",
    ("GET", "/api/me"): "会话/身份读取",
    ("GET", "/api/meta"): "只读元数据",
    ("GET", "/api/mobile-sync/snapshots/{snapshot_id}"):
        "只读固定快照副本分页（不写业务/同步持久状态）",
    ("GET", "/api/mobile-sync/operations/{op_id}"):
        "只读操作回执与当前生命周期（不 bootstrap、不维护、不重执行）",
    ("GET", "/api/mobile-sync/operations/{op_id}/processing"):
        "只读处理状态；test_mobile_sync_capture_processing 验证不写入、不启动任务",
    ("GET", "/api/mobile-sync/changes"):
        "只读固定窗口整组增量（游标由服务端签发）",
    ("GET", "/api/mobile-sync/details/{ref}"):
        "只读固定版本详情分块（不写持久状态）",
    ("GET", "/api/questions/next"): "只读下一题；assist 建议只在进程内存",
    ("GET", "/api/records"): "只读旧标注记录（非同步实体）",
    ("GET", "/api/records/{record_id}"): "只读旧标注详情（非同步实体）",
    ("GET", "/api/stats"): "只读统计",
    ("GET", "/api/templates/diary"): "只读模板",
    ("GET", "/api/thinking/capabilities"): "只读思考图谱引擎与推理能力探测",
    ("GET", "/api/thinking/checkpoints"): "只读思考图谱检查点分支树",
    ("GET", "/api/thinking/checkpoints/{ckpt_id}"): "只读单条思考图谱检查点完整快照详情（供分支时间轴按需懒加载）",
    ("GET", "/api/thinking/knowledge"): "只读思考知识库文档列表",
    ("GET", "/api/thinking/profile"): "只读个人认知画像配置",
    ("GET", "/api/thinking/references"): "只读思考节点已挂载参考文献列表",
    ("GET", "/api/thinking/references/{doc_id}"): "只读思考参考文献全文与分块索引",
    ("GET", "/api/thinking/routing-cases"): "只读思考图谱路由与方案偏好待审/已审样本及题型覆盖统计",
    ("GET", "/api/thinking/gateway-tuning/status"): "只读 0.6B 认知网关进化舱状态、三题型样本覆盖度与最近微调指标",
    ("GET", "/api/thinking/boards"): "只读独立思维导图画布列表与活跃节点计数",
    ("GET", "/api/thinking/atlas"): "只读跨画板宏观知识谱系、共引文献网络与未闭环议题分布（单次读快照与不可变检查点 LRU 摘要缓存）",
    ("GET", "/api/thinking/workspace-search"): "只读跨画板语义卡片、历史日记、资料库与数据条目的全局 FTS5 直达检索",
    ("GET", "/api/thinking/memory/preview"): "只读预演指定话题下的双轨记忆召回（当轮背景注入块与三源旁路长期记忆候选，不触碰任何同步实体）",
    ("GET", "/api/thinking/boards/{board_id}"): "只读单张独立思维导图画布详情",
    ("GET", "/api/thinking/boards/{board_id}/export"): "只读导出思考画板为多格式文件流",
    ("GET", "/api/thinking/lite-conflicts"): "只读查询离线副库同步冲突记录与历史重复画板候选",
    ("GET", "/api/thinking/lite-conflicts/{conflict_id}/preview"): "只读加载单条离线副库同步冲突的三路卡片语义差异与无损并集合流草案（单次读快照，不写业务或同步持久表）",
    ("GET", "/api/agent-tokens"): "只读外部 Agent 接入地址与令牌元数据（不含明文与哈希）",
}

# 有真实执行用例、但本身不是 HTTP 路由的写入口（后台任务落点 / CLI 运维）。
INVENTORY_WITHOUT_ROUTE = {
    "candidate_insert": "后台 extract 任务落点（insert_candidates），由 JobWorker 调用",
    "judgment_case_save": "后台 judgment complete_stage 落点（save_case），由 JobWorker 调用",
    "legacy_cli_migration": "CLI 运维写入口 tools/migrate_legacy_diaries.py --apply",
}


def _registered_routes(app) -> dict[str, set[str]]:
    """从真实 FastAPI app 展开全部路由（穿透 FastAPI 的惰性 include 包装）。"""
    routes: dict[str, set[str]] = {}

    def walk(items, prefix: str = "") -> None:
        for item in items:
            kind = type(item).__name__
            if kind == "APIRoute":
                routes.setdefault(prefix + (item.path or ""), set()).update(item.methods or ())
                continue
            inner = getattr(item, "original_router", None)
            if inner is not None:  # FastAPI>=0.128 的 _IncludedRouter
                context = getattr(item, "include_context", None)
                walk(inner.routes, prefix + (getattr(context, "prefix", "") or ""))
                continue
            inner_routes = getattr(item, "routes", None)
            if inner_routes:
                walk(inner_routes, prefix + (getattr(item, "path", "") or ""))

    walk(app.routes)
    return routes


def _route_matcher(template: str, *, anchored: bool = True):
    parts = re.split(r"(\{[^}]*\})", template)
    body = "".join(
        "[^/]+" if part.startswith("{") and part.endswith("}") else re.escape(part)
        for part in parts
    )
    return re.compile("^" + body + "$" if anchored else body)


def _run_inventory_case_recording(db_path: Path, path_name: str) -> list[tuple[str, str]]:
    """在同一套真实应用/HTTP 栈里重跑该用例，记录真实命中的 (method, path)。"""
    app = create_app(db_path=db_path, auth_password="pw")
    hits: list[tuple[str, str]] = []

    @app.middleware("http")
    async def record_hits(request, call_next):
        try:
            return await call_next(request)
        finally:
            hits.append((request.method, request.url.path))

    try:
        with TestClient(app) as c:
            app.state.job_worker.stop()
            assert c.post("/api/login", json={"password": "pw"}).status_code == 200
            globals()[f"_path_{path_name}"](c)
    finally:
        app.state.db.close()
    return hits


def _test_source(module: str, test_name: str) -> str:
    """已有用例的函数源码（用于核对它确实调用了该路由）。"""
    path = ROOT / "tests" / f"{module}.py"
    assert path.is_file(), f"覆盖用例模块不存在：{module}"
    source = path.read_text(encoding="utf-8")
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == test_name:
            return ast.get_source_segment(source, node) or ""
    raise AssertionError(f"覆盖用例不存在：{module}::{test_name}")


def _resolve_reference(reference: str) -> tuple[str, str]:
    kind, name = reference.split(":", 1)
    assert kind in {"inventory", "test"}, f"未知覆盖引用：{reference}"
    return kind, name


def _write_route_diff(routes, mapped, excluded):
    """真实路由 vs 映射/排除的双向差集（漏项/过期）。"""
    registered_writes = {
        (method, path)
        for path, methods in routes.items()
        for method in methods
        if method in WRITE_METHODS and path.startswith("/api/")
    }
    return {
        "missing": sorted(registered_writes - (mapped | excluded)),
        "stale": sorted((mapped | excluded) - registered_writes),
    }


def test_route_guard_detects_unmapped_stale_and_wrong_route_text():
    """检测器自身负控：新增写路由、过期映射、错方法/错路径引用都必须被发现。"""
    fake = {
        "/api/diaries": {"GET", "POST"},
        "/api/only-read": {"GET"},
        "/api/only-write": {"POST"},
    }
    mapped = {("POST", "/api/diaries"), ("POST", "/api/only-write")}
    assert _write_route_diff(fake, mapped, set()) == {"missing": [], "stale": []}
    # 只有 GET 的路由不能被当成写路由。
    assert ("GET", "/api/only-read") not in set(mapped)
    diff = _write_route_diff({**fake, "/api/new-write": {"DELETE"}}, mapped, set())
    assert diff["missing"] == [("DELETE", "/api/new-write")]
    diff = _write_route_diff(fake, mapped | {("POST", "/api/gone")}, set())
    assert diff["stale"] == [("POST", "/api/gone")]
    # 错误方法的映射同样被视为过期 + 漏项。
    diff = _write_route_diff(
        fake, {("POST", "/api/diaries"), ("PUT", "/api/only-write")}, set()
    )
    assert diff["missing"] == [("POST", "/api/only-write")]
    assert diff["stale"] == [("PUT", "/api/only-write")]
    # 引用检查：不存在用例必须失败；更长路径的文本不能冒充更短路由的调用。
    with pytest.raises(AssertionError):
        _test_source("test_api", "test_does_not_exist")
    assert not _route_matcher("/api/datasets/exports/{export_id}", anchored=False).search(
        'client.get("/api/datasets/exports")'
    )


def test_every_registered_write_route_has_a_real_case(tmp_path):
    """以真实 create_app 路由为参照，逐项要求真实用例或显式排除理由。"""
    app = create_app(db_path=tmp_path / "write-route-map.db", auth_password="pw")
    try:
        routes = _registered_routes(app)
    finally:
        app.state.db.close()

    mapped = set(WRITE_ROUTE_CASES)
    excluded = set(WRITE_ROUTE_EXCLUSIONS)
    # 双向对照：没有漏项，也没有过期/重复映射。
    assert _write_route_diff(routes, mapped, excluded) == {"missing": [], "stale": []}
    assert not mapped & excluded, sorted(mapped & excluded)
    registered_writes = {
        (method, path)
        for path, methods in routes.items()
        for method in methods
        if method in WRITE_METHODS and path.startswith("/api/")
    }

    # 读接口分类必须来自真实注册的 methods：不再给每个 path 凭空加 GET/HEAD。
    # today 业务写、download/capabilities 辅助持久写、其余只读三类必须覆盖全部
    # 实际 GET，新增读路由必须显式归类。
    registered_reads = {
        (method, path)
        for path, methods in routes.items()
        for method in methods
        if method in {"GET", "HEAD"} and path.startswith("/api/")
    }
    classified_reads = (
        set(SIDE_EFFECT_READ_CASES)
        | set(READ_AUXILIARY_WRITE_CASES)
        | set(READ_ONLY_ROUTE_CASES)
    )
    assert registered_reads == classified_reads, {
        "missing": sorted(registered_reads - classified_reads),
        "stale": sorted(classified_reads - registered_reads),
    }
    assert not (set(SIDE_EFFECT_READ_CASES) & set(READ_ONLY_ROUTE_CASES))
    assert not (set(READ_AUXILIARY_WRITE_CASES) & set(READ_ONLY_ROUTE_CASES))
    assert not (set(SIDE_EFFECT_READ_CASES) & set(READ_AUXILIARY_WRITE_CASES))
    # 只读分类不能与写路由重叠（同一 path 的不同 method 是允许的）。
    assert not {
        route for route in READ_ONLY_ROUTE_CASES
        if route[1] in {p for m, p in registered_writes if m == route[0]}
    }

    # 引用自检：inventory 用例必须存在且被参数化执行；test 用例必须存在。
    referenced_inventory: set[str] = set()
    for reference in list(WRITE_ROUTE_CASES.values()) + list(SIDE_EFFECT_READ_CASES.values()):
        kind, name = _resolve_reference(reference)
        if kind == "inventory":
            assert name in INVENTORY, f"{name} 不在参数化清单 INVENTORY 里"
            assert callable(globals().get(f"_path_{name}")), f"缺少执行函数 _path_{name}"
            referenced_inventory.add(name)
    # 清单与执行函数不是两套手写集合：未映射到路由的只能是有理由的后台/CLI 入口。
    assert referenced_inventory | set(INVENTORY_WITHOUT_ROUTE) == set(INVENTORY), {
        "not_referenced": sorted(set(INVENTORY) - referenced_inventory - set(INVENTORY_WITHOUT_ROUTE)),
        "unknown": sorted(set(INVENTORY_WITHOUT_ROUTE) - set(INVENTORY)),
    }
    assert {name for name in globals() if name.startswith("_path_")} == {
        f"_path_{name}" for name in INVENTORY
    }

    # 静态核对 test: 引用确实调用该路由。
    for route, reference in WRITE_ROUTE_CASES.items():
        kind, name = _resolve_reference(reference)
        if kind != "test":
            continue
        module, _, test_name = name.partition("::")
        source = _test_source(module, test_name)
        assert _route_matcher(route[1], anchored=False).search(source), (
            f"{module}::{test_name} 没有真实调用 {route[0]} {route[1]}"
        )

    # 动态核对 inventory: 引用在隔离 app 里真实命中对应路由。
    recorded: dict[str, list[tuple[str, str]]] = {}
    for route, reference in list(WRITE_ROUTE_CASES.items()) + list(SIDE_EFFECT_READ_CASES.items()):
        kind, name = _resolve_reference(reference)
        if kind != "inventory":
            continue
        if name not in recorded:
            recorded[name] = _run_inventory_case_recording(
                tmp_path / f"hit-{name}.db", name
            )
        matcher = _route_matcher(route[1])
        assert any(
            method == route[0] and matcher.match(path) for method, path in recorded[name]
        ), f"用例 {name} 没有真实命中 {route[0]} {route[1]}"
