"""写作域：模板 v1、草稿并发、不可变提交、幂等任务。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from server.main import create_app
from server.template import default_template, is_submittable, parse_template, repair_structure


SAMPLE = """【开头】
日期：2026-09-28
一句话：上午比较累，先做了有明确截止时间的事。

【状态】
精力：偏低，昨晚睡得晚。
心情：有点焦虑，交完东西后轻松了一些。

【内容】
早上还有大约四十分钟。我在回邮件和写周报之间犹豫，
最后先写了周报，因为上午开会要用。

下午同事问我要不要一起去咖啡店，我说更想在安静的地方工作。
我平时也更喜欢安静的工作环境。
"""


# —— 模板解析 ————————————————————————————————————————————

def test_parse_sample_has_required_blocks():
    parsed = parse_template(SAMPLE)
    assert parsed.has_required_blocks
    assert parsed.date == "2026-09-28"
    assert "周报" in parsed.content_text
    assert parsed.fields.get("精力")
    ok, problems = is_submittable(SAMPLE)
    assert ok, problems


def test_parse_missing_blocks_gives_hints():
    parsed = parse_template("随便写点什么，没有模板。")
    assert not parsed.has_required_blocks
    assert any("缺少" in hint for hint in parsed.structure_hints)


def test_parse_accepts_markdown_aliases():
    text = "## Header\ndate: 2026-09-28\n\n## Status\nenergy: 好\n\n## Content\n正文在这里。\n"
    parsed = parse_template(text)
    assert parsed.has_required_blocks
    assert parsed.date == "2026-09-28"


def test_parse_fullwidth_and_ascii_colon():
    text = "【开头】\n日期：2026-09-28\n一句话: 测试\n\n【状态】\n精力：好\n心情: 不错\n\n【内容】\n内容。\n"
    parsed = parse_template(text)
    assert parsed.fields.get("一句话") == "测试"
    assert parsed.fields.get("心情") == "不错"


def test_parse_invalid_date_hint():
    text = SAMPLE.replace("2026-09-28", "2026-13-99")
    parsed = parse_template(text)
    assert parsed.date is None
    assert any("日期" in hint for hint in parsed.structure_hints)


def test_repair_structure_only_adds_headers():
    loose = "今天开会，有点累。"
    repaired = repair_structure(loose, today="2026-09-28")
    assert "【开头】" in repaired
    assert "【状态】" in repaired
    assert "【内容】" in repaired
    assert "今天开会，有点累。" in repaired
    assert "日期：2026-09-28" in repaired


def test_repair_keeps_complete_template():
    assert repair_structure(SAMPLE) == SAMPLE


# —— API：模板 / 草稿 / 提交 / 任务 ————————————————————————

@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=tmp_path / "test.db", auth_password="pw")
    with TestClient(app) as c:
        c.post("/api/login", json={"password": "pw"})
        yield c


def test_template_endpoint(client: TestClient):
    res = client.get("/api/templates/diary")
    assert res.status_code == 200
    data = res.json()
    assert data["template_version"] == "diary-template/1"
    assert data["blocks"] == ["开头", "状态", "内容"]


def test_parse_endpoint(client: TestClient):
    res = client.post("/api/templates/parse", json={"text": SAMPLE})
    data = res.json()
    assert data["has_required_blocks"] is True
    assert data["submittable"] is True


def test_ensure_diary_idempotent(client: TestClient):
    db = client.app.state.db
    first = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"})
    assert first.status_code == 201
    body1 = first.json()
    assert body1["created"] is True
    assert body1["content"] == ""
    assert body1["draft"]["body"] == ""
    # T13 S3：ensure 不只是前置请求——它必须在本路径首次写入 diary/draft 业务行与
    # 对应同步登记（不靠后续 submit 的日志反推）。
    def journal(entity_type):
        return db._conn.execute(
            "SELECT * FROM sync_changes WHERE owner_id='pensieve' AND entity_type=? AND entity_id=?"
            " ORDER BY seq", (entity_type, body1["id"])).fetchall()
    diary_rows = journal("diary")
    draft_rows = journal("draft")
    assert diary_rows and diary_rows[0]["lifecycle"] == "active"
    assert len(draft_rows) == 1 and draft_rows[0]["lifecycle"] == "active"
    for entity_type, rows in (("diary", diary_rows), ("draft", draft_rows)):
        registry = db._conn.execute(
            "SELECT * FROM sync_entity_registry WHERE owner_id='pensieve' AND entity_type=?"
            " AND entity_id=?", (entity_type, body1["id"])).fetchone()
        assert registry is not None
        assert int(registry["entity_version"]) == int(rows[-1]["entity_version"])
        assert int(registry["committed_seq"]) == int(rows[-1]["seq"])
    before = [(row["seq"], row["entity_version"], row["lifecycle"])
              for row in diary_rows + draft_rows]

    second = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"})
    body2 = second.json()
    assert body2["created"] is False
    assert body2["id"] == body1["id"]
    # 重复请求不产生新版本/新日志。
    after = [(row["seq"], row["entity_version"], row["lifecycle"])
             for row in journal("diary") + journal("draft")]
    assert after == before, "重复 ensure 产生了新同步版本/日志"
    assert body2["draft"]["draft_version"] == body1["draft"]["draft_version"]


def test_draft_optimistic_concurrency(client: TestClient):
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    diary_id = diary["id"]
    # ensure 会写入空白草稿，当前版本 >= 1
    current_version = diary.get("draft", {}).get("draft_version", 1)
    # 用正确版本保存
    res1 = client.put(
        f"/api/diaries/{diary_id}/draft",
        json={"body": "v1", "expected_version": current_version},
    )
    assert res1.status_code == 200
    v1 = res1.json()["draft_version"]
    # 用过期版本保存 → 409
    res2 = client.put(
        f"/api/diaries/{diary_id}/draft",
        json={"body": "v2", "expected_version": current_version},
    )
    assert res2.status_code == 409
    detail = res2.json()["detail"]
    assert "版本冲突" in detail["message"]
    assert detail["server_draft"]["body"] == "v1"
    # 用正确版本保存
    res3 = client.put(
        f"/api/diaries/{diary_id}/draft",
        json={"body": "v2", "expected_version": v1},
    )
    assert res3.status_code == 200
    assert res3.json()["draft_version"] == v1 + 1


def test_submit_creates_revision_and_job(client: TestClient):
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    diary_id = diary["id"]
    version = diary["draft"]["draft_version"]
    res = client.post(f"/api/diaries/{diary_id}/submit", json={"body": SAMPLE, "expected_version": version})
    assert res.status_code == 200
    data = res.json()
    assert data["revision_no"] == 1
    assert data["job_id"].startswith("job-")
    # 相同正文再次提交 → 复用 revision，任务幂等
    res2 = client.post(f"/api/diaries/{diary_id}/submit", json={"body": SAMPLE, "expected_version": data["draft"]["draft_version"]})
    data2 = res2.json()
    assert data2["revision_id"] == data["revision_id"]
    assert data2["job_id"] == data["job_id"]
    # 修订列表
    revs = client.get(f"/api/diaries/{diary_id}/revisions").json()["revisions"]
    assert len(revs) == 1


def test_submit_rejects_incomplete_template(client: TestClient):
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    res = client.post(f"/api/diaries/{diary['id']}/submit", json={"body": "没有模板的正文", "expected_version": diary["draft"]["draft_version"]})
    assert res.status_code == 422
    problems = res.json()["detail"]["problems"]
    assert problems


def test_submit_new_body_creates_new_revision(client: TestClient):
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    diary_id = diary["id"]
    first = client.post(f"/api/diaries/{diary_id}/submit", json={"body": SAMPLE, "expected_version": diary["draft"]["draft_version"]}).json()
    updated = SAMPLE.replace("有点焦虑", "比较平静")
    second = client.post(f"/api/diaries/{diary_id}/submit", json={"body": updated, "expected_version": first["draft"]["draft_version"]}).json()
    assert second["revision_id"] != first["revision_id"]
    assert second["revision_no"] == 2
    assert second["job_id"] != first["job_id"]


def test_job_idempotent_and_retry(client: TestClient):
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    res = client.post(f"/api/diaries/{diary['id']}/submit", json={"body": SAMPLE, "expected_version": diary["draft"]["draft_version"]}).json()
    job_id = res["job_id"]
    job = client.get(f"/api/jobs/{job_id}").json()
    assert job["status"] == "queued"
    assert job["kind"] == "extract"
    # 失败后可重试
    client.app.state.db.finish_job(job_id, "failed", error_code="model_unavailable")
    retry = client.post(f"/api/jobs/{job_id}/retry")
    assert retry.status_code == 200
    assert retry.json()["status"] == "queued"


def test_legacy_writing_assist_routes_removed(client: TestClient):
    registered_paths = {getattr(route, "path", None) for route in client.app.routes}
    assert "/api/writing/assist" not in registered_paths
    assert "/api/writing/ignore" not in registered_paths
    res_assist = client.post(
        "/api/writing/assist",
        json={"body": "自由写作正文", "draft_seq": 1, "document_hash": "abc"},
    )
    assert res_assist.status_code in {404, 405}
    res_ignore = client.post("/api/writing/ignore", json={"hint_id": "struct-1"})
    assert res_ignore.status_code in {404, 405}


def test_backup_includes_diaries_and_revisions(client: TestClient):
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-09-28"}).json()
    client.post(f"/api/diaries/{diary['id']}/submit", json={"body": SAMPLE, "expected_version": diary["draft"]["draft_version"]})
    res = client.get("/api/backup")
    payload = json.loads(res.content)
    assert payload["version"] == 19
    assert payload["diaries"]
    assert payload["diary_revisions"]
    assert payload["jobs"]


def test_diary_state_crud_and_freeform_submit(client: TestClient):
    """验证轻量日记状态（mood/energy）存取与清空，以及无模板自由正文提交。"""
    diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-12-15"}).json()
    diary_id = diary["id"]

    # 1) 写入心情与精力后，/api/diaries/today 正确带回 state
    put_res = client.put(
        f"/api/diaries/{diary_id}/state",
        json={"mood": "不错", "energy": "高"},
    )
    assert put_res.status_code == 200
    assert put_res.json()["mood"] == "不错"
    assert put_res.json()["energy"] == "高"

    today = client.get("/api/diaries/today?diary_date=2026-12-15").json()
    assert today["state"]["mood"] == "不错"
    assert today["state"]["energy"] == "高"

    # 2) 清空两项后删除记录，today 回归 None
    clear_res = client.put(
        f"/api/diaries/{diary_id}/state",
        json={"mood": None, "energy": None},
    )
    assert clear_res.status_code == 200
    today_cleared = client.get("/api/diaries/today?diary_date=2026-12-15").json()
    assert today_cleared["state"]["mood"] is None
    assert today_cleared["state"]["energy"] is None

    # 3) capture_mode=freeform 支持无模板正文提交，空正文返回 422
    empty_res = client.post(
        f"/api/diaries/{diary_id}/submit",
        json={"body": "   ", "expected_version": diary["draft"]["draft_version"], "capture_mode": "freeform"},
    )
    assert empty_res.status_code == 422

    free_body = "今天是开发 Pensieve Demo 第一天，先把输入输出链路跑通，晚上学习 SGLang 用法。"
    ok_res = client.post(
        f"/api/diaries/{diary_id}/submit",
        json={"body": free_body, "expected_version": diary["draft"]["draft_version"], "capture_mode": "freeform"},
    )
    assert ok_res.status_code == 200
    revs = client.get(f"/api/diaries/{diary_id}/revisions").json()["revisions"]
    assert len(revs) == 1
    assert revs[0]["template_version"] == "freeform/1"
    assert revs[0]["template_date"] == "2026-12-15"
    rev_detail = client.get(f"/api/diaries/{diary_id}/revisions/{revs[0]['id']}").json()["revision"]
    assert rev_detail["raw_text"] == free_body
    assert client.get(f"/api/diaries/{diary_id}/revisions/rev-missing").status_code == 404

    # 4) 重新写入状态后撤回清理应一并清除 diary_states
    client.put(f"/api/diaries/{diary_id}/state", json={"mood": "专注", "energy": "中"})
    client.app.state.db.purge_source(diary_id, content_only=False)
    cleared_state = client.app.state.db.get_diary_state(diary_id)
    assert cleared_state["mood"] is None and cleared_state["energy"] is None

