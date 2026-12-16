"""故障用例测试（计划 §21.5 关键场景）。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from server.db import Database
from server.main import create_app
from server.memory.adapter import SQLiteMemoryAdapter

SAMPLE = """【开头】
日期：2026-09-28
一句话：故障用例。

【状态】
精力：好
心情：平静

【内容】
这是一篇用于故障演练的日记。
"""


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=tmp_path / "fault.db", auth_password="pw")
    with TestClient(app) as c:
        app.state.job_worker.stop()
        c.post("/api/login", json={"password": "pw"})
        yield c


# 1. 服务端已保存但响应丢失后客户端重试 → 幂等

def test_draft_retry_is_idempotent(client: TestClient):
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    diary_id = diary["id"]
    v = diary["draft"]["draft_version"]
    # 保存
    r1 = client.put(f"/api/diaries/{diary_id}/draft", json={"body": "v1", "expected_version": v})
    assert r1.status_code == 200
    # 网络重试：同一 expected_version 不再匹配 → 409 而非覆盖
    r2 = client.put(f"/api/diaries/{diary_id}/draft", json={"body": "v1", "expected_version": v})
    assert r2.status_code == 409
    # 用最新版本重试成功
    current = r2.json()["detail"]["server_draft"]["draft_version"]
    r3 = client.put(f"/api/diaries/{diary_id}/draft", json={"body": "v1", "expected_version": current})
    assert r3.status_code == 200


# 2. 同 revision 重复提交不新建任务

def test_submit_retry_idempotent(client: TestClient):
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    r1 = client.post(f"/api/diaries/{diary['id']}/submit", json={"body": SAMPLE, "expected_version": diary["draft"]["draft_version"]}).json()
    r2 = client.post(f"/api/diaries/{diary['id']}/submit", json={"body": SAMPLE, "expected_version": r1["draft"]["draft_version"]}).json()
    assert r1["job_id"] == r2["job_id"]
    assert r1["revision_id"] == r2["revision_id"]


# 3. 提取运行时用户再次提交 → 新旧任务共存，不覆盖

def test_resubmit_during_extract(client: TestClient):
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    first = client.post(f"/api/diaries/{diary['id']}/submit", json={"body": SAMPLE, "expected_version": diary["draft"]["draft_version"]}).json()
    updated = SAMPLE.replace("平静", "开心")
    second = client.post(f"/api/diaries/{diary['id']}/submit", json={"body": updated, "expected_version": first["draft"]["draft_version"]}).json()
    assert second["revision_id"] != first["revision_id"]
    assert second["job_id"] != first["job_id"]
    # 两个任务都在
    j1 = client.get(f"/api/jobs/{first['job_id']}").json()
    j2 = client.get(f"/api/jobs/{second['job_id']}").json()
    assert j1["status"] == "stale"
    assert j2["status"] in {"queued", "running", "succeeded"}


# 4. worker 在模型返回后、写库前崩溃 → 任务可重试不重复

def test_worker_crash_recoverable(tmp_path):
    db = Database(tmp_path / "crash.db")
    diary = db.insert_diary("2026-09-28", SAMPLE)
    rev = db.create_revision(diary["id"], SAMPLE, template_version="t", template_date="2026-09-28")
    job = db.create_job("extract", f"{rev['id']}:r", input_ref=rev["id"])
    # 模拟：lease 后崩溃（不 finish）
    leased = db.lease_job(job["id"], "worker-1", ttl_seconds=0)  # 立即过期
    assert leased is not None
    # 租约过期后另一 worker 可领取
    again = db.lease_job(job["id"], "worker-2", ttl_seconds=60)
    assert again is not None
    assert again["attempts"] == 2  # 重试计数增加
    db.close()


# 5. 无可提取信息 → 任务 succeeded 空结果合法

def test_empty_extraction_is_legal(client: TestClient, monkeypatch):
    monkeypatch.setattr("server.extract_personal.extract_personal_candidates", lambda *args: ([], 0))
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    submit = client.post(f"/api/diaries/{diary['id']}/submit", json={"body": SAMPLE, "expected_version": diary["draft"]["draft_version"]}).json()
    worker = client.app.state.job_worker
    if worker:
        for _ in range(3):
            worker.run_once()
    job = client.get(f"/api/jobs/{submit['job_id']}").json()
    assert job["status"] == "succeeded"  # 模型已执行并返回合法空候选
    pending = client.get("/api/candidates/pending").json()
    assert pending["total"] == 0


# 6. 导出后撤回来源 → 再次导出不包含

def test_export_excludes_withdrawn_source(client: TestClient):
    db = client.app.state.db
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    # 注入正式条目
    db.upsert_dataset_item(
        {
            "id": "item-1",
            "logical_id": "l-1",
            "item_version": 1,
            "kind": "fact",
            "payload": {"statement": "x"},
            "display_text": "x",
            "status": "approved",
            "source": {"diary_id": diary["id"], "revision_id": "r1"},
            "content_hash": "h",
        }
    )
    exp1 = client.post("/api/datasets/exports", json={"format": "personal-jsonl", "expected_version": client.get('/api/items').json()["dataset_version"]}).json()
    assert exp1["manifest"]["item_count"] == 1

    # 撤回来源
    client.post(f"/api/diaries/{diary['id']}/withdraw", json={"expected_version": diary["version"]})
    exp2 = client.post("/api/datasets/exports", json={"format": "personal-jsonl", "expected_version": client.get('/api/items').json()["dataset_version"]}).json()
    assert exp2["manifest"]["item_count"] == 0  # source_stale 不进导出


# 7. 无依据候选不能进入 approved

def test_candidate_without_evidence_rejected(client: TestClient):
    db = client.app.state.db
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    submit = client.post(f"/api/diaries/{diary['id']}/submit", json={"body": SAMPLE, "expected_version": diary["draft"]["draft_version"]}).json()
    db.insert_candidates(
        submit["revision_id"],
        [
            {
                "id": "c-no-ev",
                "kind": "fact",
                "payload": {"statement": "无依据"},
                "display_text": "无依据",
                "statement_type": "inferred_reason",
                "evidence": [],
                "review_status": "proposed",
            }
        ],
    )
    # 证据校验：无引用 → rejected
    from server.evidence import annotate_candidates

    cands = db.list_candidates(revision_id=submit["revision_id"])
    annotated = annotate_candidates(SAMPLE, cands)
    assert annotated[0]["review_status"] == "rejected"


# 8. 撤销条目后记忆召回为 0

def test_revoked_item_not_recalled(tmp_path):
    db = Database(tmp_path / "mem.db")
    adapter = SQLiteMemoryAdapter(db)
    db.upsert_dataset_item(
        {
            "id": "item-1",
            "logical_id": "l-1",
            "item_version": 1,
            "kind": "fact",
            "payload": {"statement": "重要"},
            "display_text": "重要内容",
            "status": "approved",
            "source": {},
            "content_hash": "h",
            "memory_eligible": True,
        }
    )
    adapter.sync_item(db.list_dataset_items()[0])
    assert len(adapter.recall("重要")) == 1
    # 撤销
    db.set_item_status("item-1", "revoked")
    assert len(adapter.recall("重要")) == 0
    db.close()


# 9. Mem0 写成功但映射未保存 → 对账不重复

def test_memory_reconcile_after_crash(tmp_path):
    db = Database(tmp_path / "rec.db")
    adapter = SQLiteMemoryAdapter(db)
    # 模拟：写入成功但映射未保存
    adapter.write(item_id="item-1", item_version=1, text="x", metadata={})
    # 恢复后 handler 对账
    from server.memory.adapter import memory_sync_handler

    db.upsert_dataset_item(
        {
            "id": "item-1",
            "logical_id": "l-1",
            "item_version": 1,
            "kind": "fact",
            "payload": {"statement": "x"},
            "display_text": "x",
            "status": "approved",
            "source": {},
            "content_hash": "h",
            "memory_eligible": True,
        }
    )
    handler = memory_sync_handler(db, adapter)
    result = handler({"input_ref": "item-1@1"})
    # 对账找到已有 memory_id，不重复 add
    assert result["result_ref"] == adapter.reconcile("item-1", 1)
    # 仍然只有一条
    with db._lock:
        count = db._conn.execute("SELECT COUNT(*) FROM memory_index").fetchone()[0]
    assert count == 1
    db.close()


# 10. 版本冲突时保留用户刚输入的文本

def test_conflict_preserves_local_text(client: TestClient):
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    diary_id = diary["id"]
    # 设备 A 保存
    client.put(f"/api/diaries/{diary_id}/draft", json={"body": "A的文本", "expected_version": diary["draft"]["draft_version"]})
    # 设备 B 用旧版本 → 409，服务端草稿保留 A 的
    r = client.put(f"/api/diaries/{diary_id}/draft", json={"body": "B的文本", "expected_version": diary["draft"]["draft_version"]})
    assert r.status_code == 409
    server_draft = r.json()["detail"]["server_draft"]
    assert server_draft["body"] == "A的文本"
