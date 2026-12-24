"""日记插件测试：CRUD、AI 拆解入库与导出隔离。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from server import agent_runtime
from server.main import create_app


@pytest.fixture()
def client(tmp_path: Path):
    frontend_dist = tmp_path / "dist"
    (frontend_dist / "assets").mkdir(parents=True)
    (frontend_dist / "index.html").write_text(
        "<!doctype html><html><body>spa-shell</body></html>", encoding="utf-8"
    )
    app = create_app(
        db_path=tmp_path / "pensieve.db",
        auth_password="test-password",
        frontend_dist=frontend_dist,
    )
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def auth_client(client: TestClient):
    response = client.post("/api/login", json={"password": "test-password"})
    assert response.status_code == 200
    return client


# —— LLM 桩：模拟 OpenAI 兼容接口返回固定 JSON 数组 ————————


class FakeResponse:
    def __init__(self, payload: dict[str, Any]):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


GOOD_ROW: dict[str, Any] = {
    "observed_at": "2026-09-26T08:30:00+08:00",
    "workflow": "morning_plan",
    "state": {
        "datetime": "2026-09-26T08:30:00+08:00",
        "available_minutes": 40,
        "energy": "精神还好",
        "current_goal": "上午完成周报初稿",
        "constraints": ["10:00 站会"],
        "tasks": [
            {
                "id": "A",
                "action": "先写周报",
                "duration_minutes": 30,
                "deadline": "11:00 前提交",
                "delay_cost": "被主管催",
            },
            {
                "id": "B",
                "action": "先回昨晚的邮件",
                "duration_minutes": 15,
                "deadline": None,
                "delay_cost": "未知",
            },
        ],
    },
    "questions": {
        "next_action": {
            "type": "choice",
            "instructions": "假如你处于这个场景，你更认可哪一种下一步行动？",
            "criteria": {"A": "先写周报", "B": "先回昨晚的邮件"},
        }
    },
    "gold": {"next_action": {"answer": "A", "probabilities": {"A": 1.0, "B": 0.0}}},
}

BAD_ROW: dict[str, Any] = {
    "workflow": "not_a_workflow",
    "state": {"datetime": "not-a-time"},
}


@pytest.fixture()
def mock_llm(monkeypatch: pytest.MonkeyPatch):
    """通过显式 MockTransport 让日记提取经过与生产相同的 httpx.Client 策略并返回一好一坏两条候选。"""
    content = json.dumps([GOOD_ROW, BAD_ROW], ensure_ascii=False)
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["payload"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]}, request=request)

    monkeypatch.setattr(agent_runtime, "DEFAULT_HTTP_TRANSPORT", httpx.MockTransport(handler))
    monkeypatch.setenv("PENSIEVE_LLM_BASE_URL", "https://mock.local/v1")
    monkeypatch.setenv("PENSIEVE_LLM_API_KEY", "test-key")
    return captured


def create_diary(client: TestClient, diary_date: str = "2026-09-26") -> dict[str, Any]:
    response = client.post(
        "/api/diaries",
        json={"diary_date": diary_date, "content": "早上纠结先写周报还是先回邮件，最后选了先写周报。"},
    )
    assert response.status_code == 201
    return response.json()


# —— CRUD ————————————————————————————————————————


def test_diary_requires_auth(client: TestClient):
    assert client.get("/api/diaries").status_code == 401
    assert (
        client.post(
            "/api/diaries", json={"diary_date": "2026-09-26", "content": "x"}
        ).status_code
        == 401
    )
    assert client.post("/api/diaries/abc/extract").status_code == 401


def test_diary_crud_and_duplicate_date(auth_client: TestClient):
    diary = create_diary(auth_client)
    diary_id = diary["id"]
    assert diary["diary_date"] == "2026-09-26"
    assert diary["extracted_count"] == 0
    assert diary["last_extracted_at"] is None

    listed = auth_client.get("/api/diaries").json()["diaries"]
    assert [item["id"] for item in listed] == [diary_id]
    assert listed[0]["chars"] > 0
    assert "content_preview" in listed[0]

    detail = auth_client.get(f"/api/diaries/{diary_id}").json()
    assert detail["content"].startswith("早上纠结")

    updated = auth_client.put(
        f"/api/diaries/{diary_id}",
        json={"content": "补充：其实先泡了咖啡。", "expected_version": detail["version"]},
    )
    assert updated.status_code == 200
    assert updated.json()["content"].endswith("先泡了咖啡。")

    duplicate = auth_client.post(
        "/api/diaries",
        json={"diary_date": "2026-09-26", "content": "同一天再写一篇"},
    )
    assert duplicate.status_code == 409

    bad_date = auth_client.post(
        "/api/diaries",
        json={"diary_date": "2026-13-40", "content": "不存在的日期"},
    )
    assert bad_date.status_code == 400

    version = auth_client.get(f"/api/diaries/{diary_id}").json()["version"]
    assert auth_client.delete(f"/api/diaries/{diary_id}", params={"expected_version": version}).status_code == 200
    assert auth_client.get(f"/api/diaries/{diary_id}").status_code == 404
    assert auth_client.delete(f"/api/diaries/{diary_id}", params={"expected_version": version}).status_code == 404


@pytest.mark.parametrize("submitted", ["", "原先提交的正文，必须保持不变。"])
def test_diary_list_preview_tracks_unsent_drafts_without_changing_submitted_content(auth_client: TestClient, submitted: str):
    created = auth_client.post("/api/diaries/ensure", json={"diary_date": "2026-09-26"})
    assert created.status_code == 201
    ensured = created.json()
    diary_id = ensured["id"]
    if submitted:
        version = auth_client.get(f"/api/diaries/{diary_id}").json()["version"]
        committed = auth_client.put(f"/api/diaries/{diary_id}", json={"content": submitted, "expected_version": version})
        assert committed.status_code == 200
        # 提交正文会重置草稿；ensure 幂等，重新读取当前草稿版本。
        ensured = auth_client.post("/api/diaries/ensure", json={"diary_date": "2026-09-26"}).json()
    revisions = auth_client.get(f"/api/diaries/{diary_id}/revisions").json()
    draft_version = ensured.get("draft", {}).get("draft_version", 1)
    for draft in ("最新未提交的草稿内容。" * 12, "更短的新草稿", ""):
        saved = auth_client.put(f"/api/diaries/{diary_id}/draft", json={"body": draft, "expected_version": draft_version})
        assert saved.status_code == 200
        draft_version = saved.json()["draft_version"]
        response = auth_client.get("/api/diaries")
        assert response.status_code == 200
        listed = response.json()["diaries"]
        assert len(listed) == 1
        assert listed[0]["id"] == diary_id
        assert listed[0]["content_preview"] == draft[:80]
        assert listed[0]["chars"] == len(draft)
        assert listed[0]["content"] == submitted
        assert auth_client.get(f"/api/diaries/{diary_id}").json()["content"] == submitted
        assert auth_client.get(f"/api/diaries/{diary_id}/revisions").json() == revisions


def test_diary_list_preview_falls_back_to_legacy_content_only_when_no_draft_exists(auth_client: TestClient):
    diary = create_diary(auth_client)
    database = auth_client.app.state.db
    with database.transaction():
        database._conn.execute("DELETE FROM diary_drafts WHERE diary_id=?", (diary["id"],))
    assert database.get_draft(diary["id"]) is None
    response = auth_client.get("/api/diaries")
    assert response.status_code == 200
    listed = response.json()["diaries"]
    assert len(listed) == 1
    assert listed[0]["content_preview"] == diary["content"][:80]
    assert listed[0]["chars"] == len(diary["content"])
    assert listed[0]["content"] == diary["content"]
    assert auth_client.get(f"/api/diaries/{diary['id']}").json()["content"] == diary["content"]
    assert database.get_draft(diary["id"]) is None


# —— AI 拆解 ——————————————————————————————————————


def test_extract_inserts_reconstructed_pending_rows(auth_client: TestClient, mock_llm):
    diary = create_diary(auth_client)
    result = auth_client.post(
        f"/api/diaries/{diary['id']}/extract", json={"expected_version": diary["version"]}
    )
    assert result.status_code == 200
    body = result.json()
    assert body["accepted"] == 1
    assert body["rejected"] == 1  # 非法 workflow 的候选被丢弃
    assert len(body["rows"]) == 1

    row = body["rows"][0]
    assert row["source"] == "reconstructed"
    assert row["reviewed"] is False
    assert row["group_id"] == f"dia-{diary['diary_date']}"
    assert row["id"].startswith("dia-")
    assert row["gold"]["next_action"]["answer"] == "A"
    # 请求确实带了日记原文
    user_content = mock_llm["payload"]["messages"][1]["content"]
    assert "【日记原文】" in user_content

    # 列表统计与 last_extracted_at 更新
    listed = auth_client.get("/api/diaries").json()["diaries"][0]
    assert listed["extracted_count"] == 1
    assert listed["last_extracted_at"] is not None

    # 详情携带已拆解场景摘要（待审核状态可见）
    detail = auth_client.get(f"/api/diaries/{diary['id']}").json()
    assert len(detail["extracted_rows"]) == 1
    assert detail["extracted_rows"][0]["id"] == row["id"]
    assert detail["extracted_rows"][0]["reviewed"] is False
    assert detail["extracted_rows"][0]["current_goal"] == "上午完成周报初稿"

    # 拆解审计入库
    database = auth_client.app.state.db
    with database._lock:
        runs = database._conn.execute(
            "SELECT method, accepted, rejected FROM generation_runs"
        ).fetchall()
    assert [tuple(r) for r in runs] == [("diary_extract", 1, 1)]

    # 未确认不入导出；标注确认后进入导出
    exported = auth_client.get("/api/export", params={"label_version": "v1"}).text
    assert row["id"] not in exported

    confirmed = dict(row)
    confirmed["reviewed"] = True
    record_version = auth_client.get(f"/api/records/{row['id']}").json()["version"]
    saved = auth_client.put(
        f"/api/records/{row['id']}",
        json={"row": confirmed, "expected_version": record_version},
    )
    assert saved.status_code == 200
    exported = auth_client.get("/api/export", params={"label_version": "v1"}).text
    assert row["id"] in exported
    assert '"source": "reconstructed"' in exported


def test_extract_without_llm_key_returns_502(auth_client: TestClient, monkeypatch: pytest.MonkeyPatch):
    for name in ("PENSIEVE_LLM_BASE_URL", "LLM_BASE_URL", "PENSIEVE_LLM_API_KEY", "LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    diary = create_diary(auth_client)
    response = auth_client.post(
        f"/api/diaries/{diary['id']}/extract", json={"expected_version": diary["version"]}
    )
    assert response.status_code == 502
    assert "未配置 LLM 密钥" in response.json()["detail"]


def test_extract_missing_diary_404(auth_client: TestClient):
    assert auth_client.post("/api/diaries/no-such-id/extract").status_code == 404


def test_reextract_prompt_includes_previous_goals(auth_client: TestClient, mock_llm):
    """再次拆解时，已拆过的场景目标要注入提示词做去重。"""
    diary = create_diary(auth_client)
    assert auth_client.post(
        f"/api/diaries/{diary['id']}/extract", json={"expected_version": diary["version"]}
    ).status_code == 200

    mock_llm["payload"] = None  # 清空上次捕获
    # 首次拆解已推进日记版本：再次拆解必须带当前版本，不能用旧令牌。
    version = auth_client.get(f"/api/diaries/{diary['id']}").json()["version"]
    result = auth_client.post(
        f"/api/diaries/{diary['id']}/extract", json={"expected_version": version}
    )
    assert result.status_code == 200

    user_content = mock_llm["payload"]["messages"][1]["content"]
    assert "【这篇日记此前已拆解过的场景】" in user_content
    assert "上午完成周报初稿" in user_content

    # 首次拆解（无历史）不注入去重段
    another = create_diary(auth_client, diary_date="2026-09-25")
    mock_llm["payload"] = None
    auth_client.post(
        f"/api/diaries/{another['id']}/extract", json={"expected_version": another["version"]}
    )
    assert "【这篇日记此前已拆解过的场景】" not in mock_llm["payload"]["messages"][1]["content"]


# —— 事务原子性 / 修订快照 ——————————————————————————


def test_update_diary_creates_revision_snapshot(auth_client: TestClient):
    """PUT 必须冻结快照：原来守卫依赖 list_revisions()，而 create_diary 不建
    revision，导致新建日记每次 PUT 都静默覆盖、审计链永远为空。"""
    database = auth_client.app.state.db
    diary = create_diary(auth_client)
    diary_id = diary["id"]
    assert database.list_revisions(diary_id) == []

    version = auth_client.get(f"/api/diaries/{diary_id}").json()["version"]
    first = auth_client.put(
        f"/api/diaries/{diary_id}", json={"content": "第二版正文。", "expected_version": version}
    )
    assert first.status_code == 200
    assert first.json()["version"] == auth_client.get(f"/api/diaries/{diary_id}").json()["version"]
    revisions = database.list_revisions(diary_id)
    assert len(revisions) == 1
    assert database.get_revision(revisions[0]["id"])["raw_text"] == "第二版正文。"
    # 最新 revision 必须指向当前正文，否则 source_is_current 会全量失效
    row = database._conn.execute(
        "SELECT latest_revision_id FROM diaries WHERE id=?", (diary_id,)
    ).fetchone()
    assert row["latest_revision_id"] == revisions[0]["id"]

    second = auth_client.put(
        f"/api/diaries/{diary_id}",
        json={"content": "第三版正文。", "expected_version": first.json()["version"]},
    )
    assert second.status_code == 200
    assert len(database.list_revisions(diary_id)) == 2


def test_update_diary_identical_content_does_not_duplicate_revision(
    auth_client: TestClient,
):
    """连续相同正文复用最近 revision，不产生重复版本。"""
    database = auth_client.app.state.db
    diary = create_diary(auth_client)
    version = diary["version"]
    assert auth_client.put(
        f"/api/diaries/{diary['id']}", json={"content": "同一份正文。", "expected_version": version}
    ).status_code == 200
    current = auth_client.get(f"/api/diaries/{diary['id']}").json()["version"]
    assert auth_client.put(
        f"/api/diaries/{diary['id']}", json={"content": "同一份正文。", "expected_version": current}
    ).status_code == 200
    assert len(database.list_revisions(diary["id"])) == 1


def _multi_good_rows(count: int) -> str:
    """构造 count 条互不相同、且都能通过校验的场景 JSON。"""
    rows = []
    for i in range(count):
        row = json.loads(json.dumps(GOOD_ROW))
        row["state"]["current_goal"] = f"目标 {i}"
        row["state"]["datetime"] = f"2026-09-26T08:{30 + i:02d}:00+08:00"
        rows.append(row)
    return json.dumps(rows, ensure_ascii=False)


def test_extract_rolls_back_all_writes_on_midway_failure(
    auth_client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    """逐行写入中途失败时，已写入的行必须一并回滚（不能留半成品）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": _multi_good_rows(3)}}]}, request=request)

    monkeypatch.setattr(agent_runtime, "DEFAULT_HTTP_TRANSPORT", httpx.MockTransport(handler))
    monkeypatch.setenv("PENSIEVE_LLM_BASE_URL", "https://mock.local/v1")
    monkeypatch.setenv("PENSIEVE_LLM_API_KEY", "test-key")

    database = auth_client.app.state.db
    diary = create_diary(auth_client)
    original = database.insert_if_absent
    calls = {"n": 0}

    def flaky(row, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:  # 第一条已"写入"后才炸
            raise RuntimeError("boom")
        return original(row, *args, **kwargs)

    database.insert_if_absent = flaky
    with pytest.raises(RuntimeError):
        auth_client.post(
            f"/api/diaries/{diary['id']}/extract", json={"expected_version": diary["version"]}
        )
    database.insert_if_absent = original

    assert calls["n"] == 2, "应当已尝试写入第二条"
    assert database.count_diary_records(diary["diary_date"]) == 0, "第一条应被回滚"
    assert database.get_diary(diary["id"])["last_extracted_at"] is None, "提取标记应回滚"


def test_extract_truncates_to_max_scenarios(
    auth_client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    """模型返回超量场景时按 MAX_SCENARIOS 截断，实际入库不超过上限。"""
    from server.plugins.diary import MAX_SCENARIOS

    content = _multi_good_rows(MAX_SCENARIOS + 3)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]}, request=request)

    monkeypatch.setattr(agent_runtime, "DEFAULT_HTTP_TRANSPORT", httpx.MockTransport(handler))
    monkeypatch.setenv("PENSIEVE_LLM_BASE_URL", "https://mock.local/v1")
    monkeypatch.setenv("PENSIEVE_LLM_API_KEY", "test-key")

    diary = create_diary(auth_client)
    response = auth_client.post(
        f"/api/diaries/{diary['id']}/extract", json={"expected_version": diary["version"]}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["accepted"] == MAX_SCENARIOS
    assert len(body["rows"]) == MAX_SCENARIOS
    database = auth_client.app.state.db
    assert database.count_diary_records(diary["diary_date"]) == MAX_SCENARIOS


def test_put_does_not_silently_unwithdraw_a_withdrawn_diary(auth_client: TestClient):
    """撤回是用户的显式动作：后续 PUT 不能靠 create_revision 把它悄悄复活。

    create_revision 内部会 `UPDATE diaries SET withdrawn=0` 并触发
    mark_source_stale，所以撤回后的日记必须跳过快照。
    """
    database = auth_client.app.state.db
    diary = create_diary(auth_client)
    diary_id = diary["id"]

    auth_client.post(
        f"/api/diaries/{diary_id}/withdraw",
        json={"reason": "这篇不想用于训练", "expected_version": diary["version"]},
    )
    assert database.is_withdrawn(diary_id) is True
    withdrawn_revs = len(database.list_revisions(diary_id))

    withdrawn_version = auth_client.get(f"/api/diaries/{diary_id}").json()["version"]
    response = auth_client.put(
        f"/api/diaries/{diary_id}",
        json={"content": "撤回后又编辑的内容。", "expected_version": withdrawn_version},
    )
    assert response.status_code == 200
    assert database.is_withdrawn(diary_id) is True, "PUT 不应撤销用户的撤回"
    assert len(database.list_revisions(diary_id)) == withdrawn_revs, "撤回日记不应再建版本"
