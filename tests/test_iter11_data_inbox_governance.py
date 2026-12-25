"""Iteration 11: 个人数据候选跨修订去重抑制、判断列表只读状态计数、资料库分块缓存/批量模式与全文检索验证。"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient
import pytest

from server.main import create_app


@pytest.fixture()
def app_and_client(tmp_path):
    app = create_app(db_path=tmp_path / "iter11.db", auth_password="pw")
    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200
        yield app, client


def test_same_diary_revision_suppresses_duplicate_proposed_and_rejected_and_flags_cross_day_settled(
    app_and_client,
):
    app, client = app_and_client
    db = app.state.db

    # 1. 第 1 天日记修订 R1：提取 2 条候选（1 条保持待审 proposed，1 条被用户显式判为不准确 rejected）
    d1 = client.post("/api/diaries/ensure", json={"diary_date": "2026-10-10"}).json()
    body_r1 = "我平时更喜欢安静的独立工位。同事觉得我午饭后效率低（其实不是）。"
    rev1 = db.create_revision(d1["id"], body_r1, template_version="t")

    q_quiet = "我平时更喜欢安静的独立工位。"
    q_wrong = "同事觉得我午饭后效率低"
    cands_r1 = [
        {
            "id": "c-r1-quiet",
            "kind": "preference",
            "statement_type": "explicit_statement",
            "payload": {"topic": "工位", "preferred": "安静独立工位"},
            "display_text": "偏好工作环境：安静的独立工位",
            "evidence": [{"quote": q_quiet, "span": [body_r1.index(q_quiet), body_r1.index(q_quiet) + len(q_quiet)]}],
            "review_status": "proposed",
        },
        {
            "id": "c-r1-wrong",
            "kind": "state",
            "statement_type": "inferred_reason",
            "payload": {"dimension": "效率", "value": "午饭后偏低"},
            "display_text": "午饭后效率偏低",
            "evidence": [{"quote": q_wrong, "span": [body_r1.index(q_wrong), body_r1.index(q_wrong) + len(q_wrong)]}],
            "review_status": "proposed",
        },
    ]
    assert len(db.insert_candidates(rev1["id"], cands_r1)) == 2

    # 用户将 c-r1-wrong 标记为不准确（rejected）
    pending_r1 = client.get("/api/candidates/pending").json()["candidates"]
    wrong_ver = next(c["entity_version"] for c in pending_r1 if c["id"] == "c-r1-wrong")
    rej = client.post(
        "/api/candidates/c-r1-wrong/review",
        json={"action": "reject", "expected_entity_version": wrong_ver},
    )
    assert rej.status_code == 200

    # 2. 同一篇日记补充第 2 段并再次提交（修订 R2）：前两句未变，新增第 3 句
    q_new = "晚上八点后会停止喝咖啡。"
    body_r2 = f"{body_r1}\n{q_new}"
    rev2 = db.create_revision(d1["id"], body_r2, template_version="t")

    # 模型重新提取全篇 3 条（且批内还夹带一条重复项）
    cands_r2 = [
        {
            "id": "c-r2-quiet-dup",
            "kind": "preference",
            "statement_type": "explicit_statement",
            "payload": {"topic": "工位", "preferred": "安静独立工位"},
            "display_text": "偏好工作环境：安静的独立工位",
            "evidence": [{"quote": q_quiet, "span": [body_r2.index(q_quiet), body_r2.index(q_quiet) + len(q_quiet)]}],
            "review_status": "proposed",
        },
        {
            "id": "c-r2-wrong-resurrect",
            "kind": "state",
            "statement_type": "inferred_reason",
            "payload": {"dimension": "效率", "value": "午饭后偏低"},
            "display_text": "午饭后效率偏低",
            "evidence": [{"quote": q_wrong, "span": [body_r2.index(q_wrong), body_r2.index(q_wrong) + len(q_wrong)]}],
            "review_status": "proposed",
        },
        {
            "id": "c-r2-coffee",
            "kind": "preference",
            "statement_type": "explicit_statement",
            "payload": {"topic": "饮食", "preferred": "20:00 后不喝咖啡"},
            "display_text": "晚上八点后停止喝咖啡",
            "evidence": [{"quote": q_new, "span": [body_r2.index(q_new), body_r2.index(q_new) + len(q_new)]}],
            "review_status": "proposed",
        },
        {
            "id": "c-r2-coffee-batch-dup",
            "kind": "preference",
            "statement_type": "explicit_statement",
            "payload": {"topic": "饮食", "preferred": "20:00 后不喝咖啡"},
            "display_text": "晚上八点后停止喝咖啡",
            "evidence": [{"quote": q_new, "span": [body_r2.index(q_new), body_r2.index(q_new) + len(q_new)]}],
            "review_status": "proposed",
        },
    ]
    inserted_r2 = db.insert_candidates(rev2["id"], cands_r2)
    assert [c["id"] for c in inserted_r2] == ["c-r2-coffee"]

    pending_r2 = client.get("/api/candidates/pending").json()["candidates"]
    assert {c["id"] for c in pending_r2} == {"c-r1-quiet", "c-r2-coffee"}

    # 批准 c-r1-quiet 进入 dataset_items
    quiet_ver = next(c["entity_version"] for c in pending_r2 if c["id"] == "c-r1-quiet")
    app_res = client.post(
        "/api/candidates/c-r1-quiet/review",
        json={"action": "approve", "expected_entity_version": quiet_ver},
    )
    assert app_res.status_code == 200

    # 3. 另一天新日记提取出相同偏好：不静默丢弃，但在 pending 响应中携带 similar_settled_count 提醒用户
    d2 = client.post("/api/diaries/ensure", json={"diary_date": "2026-10-11"}).json()
    body_d2 = "今天换到了安静的独立工位，专注度很高。"
    rev_d2 = db.create_revision(d2["id"], body_d2, template_version="t")
    db.insert_candidates(
        rev_d2["id"],
        [
            {
                "id": "c-d2-same-pref",
                "kind": "preference",
                "statement_type": "explicit_statement",
                "payload": {"topic": "工位", "preferred": "安静独立工位"},
                "display_text": "偏好工作环境：安静的独立工位",
                "evidence": [{"quote": "安静的独立工位", "span": [5, 12]}],
                "review_status": "proposed",
            }
        ],
    )
    pending_d2 = client.get("/api/candidates/pending").json()["candidates"]
    dup_cand = next(c for c in pending_d2 if c["id"] == "c-d2-same-pref")
    assert dup_cand["similar_settled_count"] == 1
    assert "安静的独立工位" in (dup_cand["similar_settled_text"] or "")


def test_judgment_cases_read_snapshot_window_counts_and_filter(app_and_client):
    app, client = app_and_client
    db = app.state.db
    now = "2026-10-12T10:00:00+00:00"
    diary = db.insert_diary("2026-10-12", "判断来源正文。")
    rev = db.create_revision(diary["id"], "判断来源正文。", template_version="legacy_unstructured")
    statuses = ["needs_review", "approved", "rejected", "deferred"]
    with db.transaction():
        db._conn.execute(
            "INSERT INTO processing_runs(id, revision_id, owner_id, capture_mode,"
            " recipe_version, input_hash, status, created_at, updated_at)"
            " VALUES ('run-1', ?, 'pensieve', 'template', 'test/1', ?, 'preview_ready', ?, ?)",
            (rev["id"], "0" * 64, now, now),
        )
        for idx, st in enumerate(statuses):
            cid = f"case-j-{idx}"
            # 先写 v1 为 draft，再写 v2 为最终状态，验证窗口函数只统计每个 case_id 最新版本
            for ver, ver_status in ((1, "draft"), (2, st)):
                payload = json.dumps({"case_id": cid, "case_version": ver, "status": ver_status})
                db._conn.execute(
                    "INSERT INTO judgment_case_versions VALUES (?,?,?,?,?,?,?,?,?)",
                    (cid, ver, "pensieve", f"lg-{cid}", "run-1", payload, "b" * 64, "current", now),
                )

    all_res = client.get("/api/judgment-cases", params={"limit": 10}).json()
    assert all_res["total"] == 4
    assert all_res["status_counts"] == {"total": 4, "todo": 2, "approved": 1, "rejected": 1}

    todo_res = client.get("/api/judgment-cases", params={"limit": 10, "status_filter": "todo"}).json()
    assert todo_res["filtered_total"] == 2
    assert {r["case"]["case_id"] for r in todo_res["cases"]} == {"case-j-0", "case-j-3"}

    approved_res = client.get("/api/judgment-cases", params={"limit": 10, "status_filter": "approved"}).json()
    assert approved_res["filtered_total"] == 1
    assert [r["case"]["case_id"] for r in approved_res["cases"]] == ["case-j-1"]


def test_inbox_apply_kb_mode_batch_switch_and_deep_fulltext_search(app_and_client):
    _app, client = app_and_client
    deep_body = ("前导段落说明文字。" * 50) + "\n深层关键锚点：radix_kv_watermark_v2 命中率达到 94%。"
    assert len(deep_body) > 400
    docs = [
        {"title": "SGLang 前缀缓存白皮书", "content": deep_body, "source_kind": "paste", "source_path": None, "source_modified_at": None},
        {"title": "离线副库设计备忘", "content": "介绍单事务同步账本与冲突分支保留策略。", "source_kind": "paste", "source_path": None, "source_modified_at": None},
    ]
    prev = client.post("/api/inbox/preview", json={"documents": docs}).json()
    applied = client.post(
        "/api/inbox/apply",
        json={
            "documents": docs,
            "content_hash": prev["content_hash"],
            "accept_indices": [0, 1],
            "kb_mode": "sidecar",
        },
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["added"] == 2

    kb_list = client.get("/api/thinking/knowledge").json()
    assert kb_list["counts"]["sidecar"] == 2
    doc_ids = [d["id"] for d in kb_list["documents"]]

    # 全文检索位于 360 字之后且含下划线的标识符 radix_kv_watermark_v2
    hit_res = client.get("/api/inbox", params={"q": "radix_kv_watermark_v2"}).json()
    assert len(hit_res["documents"]) == 1
    assert hit_res["documents"][0]["title"] == "SGLang 前缀缓存白皮书"
    assert "radix_kv_watermark_v2" in (hit_res["documents"][0].get("match_snippet") or "")

    # 验证下划线通配符已 ESCAPE，搜索 radixXkvXwatermarkXv2 绝不误命中
    miss_res = client.get("/api/inbox", params={"q": "radixXkvXwatermarkXv2"}).json()
    assert len(miss_res["documents"]) == 0

    # 单事务批量切换为 off
    batch_res = client.post(
        "/api/thinking/knowledge/batch-mode",
        json={"doc_ids": doc_ids, "kb_mode": "off"},
    )
    assert batch_res.status_code == 200, batch_res.text
    assert batch_res.json()["updated"] == 2
    assert batch_res.json()["counts"]["off"] == 2
