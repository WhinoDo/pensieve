"""T13 S1/S2：GET today 草稿补建的原子边界 + 旧 extract 的版本/来源围栏。

两处缺陷都由 root 在固定源 `b4b77c6881efb35a0a9ad0b0e668cacac1a856dd` 上用真实
FastAPI/HTTP/SQLite 复现（`docs/reviews/android-native/t13-r1-pass-and-today-extract-reproduction-b4b.md`）：

- **S1**：真实旧 `b99` 提交日记后在 `save_draft` 入口中断 → 旧库持久「有正文、无草稿」。
  新应用 A 的 `GET /api/diaries/today` 在 `get_draft` 读到 None；另一请求 B 用
  `expected_version=0` 保存新草稿并 **200**；A 继续无版本强制补建，把 B 已确认的
  新草稿覆盖成旧正文 v2。最小正控要求「检查不存在 → 仍不存在才补建 → 返回真实
  当前草稿」是一个原子边界，已有草稿的 GET 不产生多余写/版本。
- **S2**：旧 `POST /api/diaries/{id}/extract` 不看版本：模型运行期间正文被另一请求
  PUT 成新正文并 200 后，迟到结果仍然 200 并把没处理过的新正文标成已抽取。最少正控
  要求缺版本 400、陈旧 409 且不调用模型；耗时模型保持在写事务外；发布时在同一业务
  事务内重查版本与来源（存在/未撤回），失败不留 records/抽取状态/记账/journal。

本文件是冻结回归：先在完整旧 `b4b` 源上命中上述具体业务断言失败（另存唯一负控日志），
再在新源上正控。只用合成日记与临时 SQLite；不读 `data/pensieve.db`、真实日记、备份或导出。
旧库形状用最小可移植合成：与 pre-T13 `b99` 的 `insert_diary` 一致地只持久日记正文行
（无草稿、无活动事务、无同步登记），不删除新库登记行制造不可能状态。
"""

from __future__ import annotations

import threading
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from server.db import Database
from server.main import create_app
from server.sync.journal import current_entity_version

LEGACY_DATE = "2026-10-04"
LEGACY_CONTENT = "旧库正文：早上先整理桌面再回邮件，最后选了先回邮件。"
NEW_DRAFT = "另一请求确认的新草稿：先写周报。"
EDITED_CONTENT = "模型运行期间另一请求写入的新正文：改成先写周报。"

READER_THREAD = "t13-s1-today-reader"
GATE_SECONDS = 15.0
JOIN_SECONDS = 30.0


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=tmp_path / "t13-today-extract.db", auth_password="pw")
    with TestClient(app) as c:
        app.state.job_worker.stop()
        assert c.post("/api/login", json={"password": "pw"}).status_code == 200
        yield c


# —— 合成旧库形状（pre-T13 b99 中断后的持久数据） ——————————————


def seed_legacy_diary(
    db: Database,
    diary_date: str = LEGACY_DATE,
    content: str = LEGACY_CONTENT,
) -> str:
    """只持久日记正文行：等同旧 `b99` 在 `save_draft` 入口被中断后的库。

    旧 `insert_diary` 先 COMMIT 日记行、随后才调用 `save_draft`；在入口受控中断
    后关闭连接，库里就是「正文存在、草稿不存在、没有活动事务、同步登记为空」。
    新代码的 `insert_diary` 已把两者并入同一事务，无法再产生该形状，所以这里
    按同一列集合直接写业务行，不经过新库的草稿/登记行。
    """
    diary_id = f"diary-{uuid.uuid4().hex[:12]}"
    now = "2026-10-04T08:00:00+00:00"
    with db._lock:
        db._conn.execute(
            "INSERT INTO diaries(id, diary_date, content, created_at, updated_at)"
            " VALUES (?,?,?,?,?)",
            (diary_id, diary_date, content, now, now),
        )
        db._commit()
    return diary_id


def diary_snapshot(db: Database, diary_id: str, diary_date: str) -> dict[str, Any]:
    diary = db.get_diary(diary_id) or {}
    with db._lock:
        runs = db._conn.execute("SELECT COUNT(*) FROM generation_runs").fetchone()[0]
        journal = db._conn.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE owner_id='pensieve'"
        ).fetchone()[0]
    return {
        "content": diary.get("content"),
        "last_extracted_at": diary.get("last_extracted_at"),
        "version": current_entity_version(db, "diary", diary_id),
        "records": db.count_diary_records(diary_date),
        "runs": int(runs),
        "journal_rows": int(journal),
    }


# —— S1：GET today 补建不得覆盖另一请求已确认的草稿 ————————————


def test_today_backfill_keeps_draft_confirmed_by_another_request(client: TestClient):
    """旧 b4b 源在此断言失败：B 得 200，GET today 却把草稿覆盖回旧正文 v2。"""
    db = client.app.state.db
    diary_id = seed_legacy_diary(db)

    # 独立连接核对持久形状：正文在、草稿不在、没有活动事务、版本为 0。
    other = Database(db.path)
    try:
        assert other.get_diary(diary_id)["content"] == LEGACY_CONTENT
        assert other.get_draft(diary_id) is None
        assert other._conn.in_transaction is False
        assert current_entity_version(other, "diary", diary_id) == 0
    finally:
        other.close()

    real_get_draft = db.get_draft
    observed = threading.Event()
    writer_go = threading.Event()
    writer_done = threading.Event()
    observed_in_transaction: list[bool] = []

    def gated_get_draft(target_id: str):
        draft = real_get_draft(target_id)
        # 只有读取方会在这里看到 None（写入方 200 路径不读草稿），所以不需要
        # 线程名过滤：TestClient 在 AnyIO worker 线程里执行端点。
        if draft is None and not observed.is_set():
            # 控制点：真实「无草稿」读取已经返回 None，且不在任何事务里。
            observed_in_transaction.append(bool(db._conn.in_transaction))
            observed.set()
            writer_go.set()
            # 有限等待另一请求的真实结果；正确锁等待不算死锁，也不能跳过写者。
            writer_done.wait(GATE_SECONDS)
        return draft

    db.get_draft = gated_get_draft  # type: ignore[method-assign]
    outcome: dict[str, Any] = {}

    def reader() -> None:
        outcome["response"] = client.get(f"/api/diaries/today?diary_date={LEGACY_DATE}")

    thread = threading.Thread(target=reader, name=READER_THREAD, daemon=True)
    try:
        thread.start()
        assert writer_go.wait(GATE_SECONDS), "GET today 没有走到无草稿读取后的控制点"

        writer = client.put(
            f"/api/diaries/{diary_id}/draft",
            json={"body": NEW_DRAFT, "expected_version": 0},
        )
        writer_done.set()
        thread.join(JOIN_SECONDS)
    finally:
        db.get_draft = real_get_draft  # type: ignore[method-assign]

    assert observed.is_set()
    assert observed_in_transaction == [False], "控制点必须落在无活动事务的真实读取之后"
    assert not thread.is_alive(), "GET today 没有被放行完成"
    assert writer.status_code == 200, writer.text
    assert writer.json()["body"] == NEW_DRAFT
    assert writer.json()["draft_version"] == 1

    response = outcome["response"]
    assert response.status_code == 200, response.text
    body = response.json()
    # 目标断言：另一请求 200 确认过的新草稿必须保留，且返回真实当前版本。
    assert body["draft"] is not None
    assert body["draft"]["body"] == NEW_DRAFT, "GET today 补建覆盖了另一请求已确认的新草稿"
    assert body["draft"]["draft_version"] == 1
    assert body["diary"]["content"] == LEGACY_CONTENT  # 日记正文没有被补建改写

    # 真实已提交库（独立连接）同样是新草稿。
    verify = Database(db.path)
    try:
        stored = verify.get_draft(diary_id)
        assert stored is not None and stored["body"] == NEW_DRAFT
        assert int(stored["draft_version"]) == 1
        assert verify.get_diary(diary_id)["content"] == LEGACY_CONTENT
    finally:
        verify.close()


def test_today_backfills_legacy_diary_once_without_competition(client: TestClient):
    """无竞争时补建仍成立：返回正文草稿 v1，并在独立连接可见。"""
    db = client.app.state.db
    diary_id = seed_legacy_diary(db, "2026-10-05")

    response = client.get("/api/diaries/today?diary_date=2026-10-05")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["draft"]["body"] == LEGACY_CONTENT
    assert body["draft"]["draft_version"] == 1
    assert current_entity_version(db, "diary", diary_id) == 1

    verify = Database(db.path)
    try:
        assert verify.get_draft(diary_id)["body"] == LEGACY_CONTENT
    finally:
        verify.close()


def test_today_with_existing_draft_writes_nothing(client: TestClient):
    """已有草稿的 GET 不应产生多余写/版本（补建只在草稿不存在时发生）。"""
    db = client.app.state.db
    diary = client.post(
        "/api/diaries", json={"diary_date": "2026-10-06", "content": LEGACY_CONTENT}
    ).json()
    before = diary_snapshot(db, diary["id"], "2026-10-06")
    draft_version = db.get_draft(diary["id"])["draft_version"]

    response = client.get("/api/diaries/today?diary_date=2026-10-06")
    assert response.status_code == 200, response.text
    assert response.json()["draft"]["body"] == LEGACY_CONTENT
    assert response.json()["draft"]["draft_version"] == draft_version

    after = diary_snapshot(db, diary["id"], "2026-10-06")
    assert after == before, "已有草稿的 GET 产生了多余写入或版本变化"


# —— D1：已确认删除/清空后，GET today 不得把缓存正文重新持久化 ————————


def draft_persistence_state(db: Database, diary_id: str) -> dict[str, Any]:
    """独立连接/同一连接读取 draft 的持久落地形状（不看响应码）。"""
    registry = db._conn.execute(
        "SELECT lifecycle, entity_version FROM sync_entity_registry"
        " WHERE owner_id='pensieve' AND entity_type='draft' AND entity_id=?",
        (diary_id,),
    ).fetchone()
    return {
        "drafts": db._conn.execute(
            "SELECT COUNT(*) FROM diary_drafts WHERE diary_id=?", (diary_id,)
        ).fetchone()[0],
        "diary": db.get_diary(diary_id),
        "draft": db.get_draft(diary_id),
        "registry_lifecycle": registry["lifecycle"] if registry else None,
        "projection_rows": db._conn.execute(
            "SELECT COUNT(*) FROM sync_projection"
            " WHERE owner_id='pensieve' AND entity_type='draft' AND entity_id=?",
            (diary_id,),
        ).fetchone()[0],
        "active_draft_changes": db._conn.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE owner_id='pensieve'"
            " AND entity_type='draft' AND entity_id=? AND lifecycle='active'",
            (diary_id,),
        ).fetchone()[0],
    }


def _interleaved_today_read(client: TestClient, diary_id: str, diary_date: str, release_action):
    """A 的 GET today 在 get_draft 读 None（无事务）后暂停；执行 B 后放行 A。

    返回 (B 的真实响应, 放行前的独立连接持久状态, A 的响应)。门控有界，
    不把正确锁等待当死锁，也不跳过真实写者。
    """
    db = client.app.state.db
    real_get_draft = db.get_draft
    observed = threading.Event()
    action_go = threading.Event()
    action_done = threading.Event()
    observed_in_transaction: list[bool] = []

    def gated_get_draft(target_id: str):
        draft = real_get_draft(target_id)
        if draft is None and not observed.is_set():
            observed_in_transaction.append(bool(db._conn.in_transaction))
            observed.set()
            action_go.set()
            action_done.wait(GATE_SECONDS)
        return draft

    db.get_draft = gated_get_draft  # type: ignore[method-assign]
    outcome: dict[str, Any] = {}

    def reader() -> None:
        outcome["response"] = client.get(f"/api/diaries/today?diary_date={diary_date}")

    thread = threading.Thread(target=reader, name=READER_THREAD, daemon=True)
    released: dict[str, Any] = {}
    try:
        thread.start()
        assert action_go.wait(GATE_SECONDS), "GET today 没有走到无草稿读取后的控制点"
        result = release_action()
        # 放行 A 之前用独立连接确认 B 的落库已经提交。
        committed = Database(db.path)
        try:
            released["in_transaction"] = bool(committed._conn.in_transaction)
            released["state"] = draft_persistence_state(committed, diary_id)
        finally:
            committed.close()
        action_done.set()
        thread.join(JOIN_SECONDS)
    finally:
        db.get_draft = real_get_draft  # type: ignore[method-assign]

    assert observed.is_set()
    assert observed_in_transaction == [False], "控制点必须落在无活动事务的真实读取之后"
    assert not thread.is_alive(), "GET today 没有被放行完成"
    return result, released, outcome["response"]


def test_today_backfill_does_not_resurrect_after_confirmed_delete(client: TestClient):
    """旧 eee08aa 源在此失败：B 真实 DELETE 200 后 A 的 GET 把旧正文写回草稿。

    真实交错：A 的 `get_draft` 已返回 None（无活动事务）→ B 用真实
    `DELETE /api/diaries/{id}?expected_version=0` 得到 200 且独立连接确认删除已提交
    → A 才继续补建。旧响应可以携带请求开始时的读快照，但不得重新持久化被删正文，
    也不得把 draft 删除墓碑复活成 active 投影。
    """
    db = client.app.state.db
    diary_id = seed_legacy_diary(db, "2026-10-11")

    deleted, released, response = _interleaved_today_read(
        client,
        diary_id,
        "2026-10-11",
        lambda: client.delete(f"/api/diaries/{diary_id}", params={"expected_version": 0}),
    )
    assert deleted.status_code == 200, deleted.text
    assert released["in_transaction"] is False
    assert released["state"]["diary"] is None
    assert released["state"]["drafts"] == 0
    assert released["state"]["registry_lifecycle"] == "deleted"

    # 目标断言：业务/registry/projection/journal 都不得出现被删正文或 active 复活。
    verify = Database(db.path)
    try:
        state = draft_persistence_state(verify, diary_id)
        assert state["diary"] is None, "已确认删除的日记被重新创建"
        assert state["drafts"] == 0, "已确认删除的正文被 GET today 重新写成草稿行"
        assert state["draft"] is None
        assert state["registry_lifecycle"] == "deleted", "draft 删除墓碑被复活"
        assert state["projection_rows"] == 0, "draft 投影在删除后重新变为 active"
        assert state["active_draft_changes"] == 0, "删除后仍有 active 草稿日志"
    finally:
        verify.close()

    # 允许 200 携带请求开始时的读快照（日记正文/草稿字段），该断言顺带说明
    # 状态码不是判定依据。
    assert response.status_code == 200, response.text
    assert response.json()["draft"] is None


def test_today_backfill_does_not_resurrect_after_content_only_purge(client: TestClient):
    """同一共享清除路径：content_only purge 与 GET today 交错时不得补回旧正文。"""
    db = client.app.state.db
    diary_id = seed_legacy_diary(db, "2026-10-12")

    purged, released, response = _interleaved_today_read(
        client,
        diary_id,
        "2026-10-12",
        lambda: client.post(
            f"/api/diaries/{diary_id}/purge",
            json={"scope": "content_only", "confirm": True, "expected_version": 0},
        ),
    )
    assert purged.status_code == 200, purged.text
    assert released["in_transaction"] is False
    diary = released["state"]["diary"]
    assert diary is not None and (diary.get("content") or "") == ""
    assert released["state"]["drafts"] == 0
    assert released["state"]["registry_lifecycle"] == "deleted"

    verify = Database(db.path)
    try:
        state = draft_persistence_state(verify, diary_id)
        assert state["drafts"] == 0, "content_only purge 后 GET today 重新写入了草稿行"
        assert state["registry_lifecycle"] == "deleted"
        assert state["projection_rows"] == 0, "被清空正文的 draft 投影重新变为 active"
        assert state["active_draft_changes"] == 0
        assert (state["diary"].get("content") or "") == "", "已清空的正文被重新写入"
    finally:
        verify.close()

    assert response.status_code == 200, response.text
    assert response.json()["draft"] is None


# —— S2：旧 extract 的版本围栏与发布时来源重查 ———————————————


@pytest.fixture()
def stub_model(monkeypatch: pytest.MonkeyPatch):
    """记录入参、返回合法空结果的模型边界桩（路由/SQLite/事务均真实）。"""
    calls: list[dict[str, Any]] = []

    def fake_extract(content: str, diary_date: str, existing_goals=None):
        calls.append(
            {
                "content": content,
                "diary_date": diary_date,
                "existing_goals": list(existing_goals or []),
            }
        )
        return [], 0

    monkeypatch.setattr("server.plugins.diary.extract_scenarios", fake_extract)
    return calls


def test_extract_requires_current_version(client: TestClient, stub_model):
    """缺版本 400 / 陈旧 409 且不落库；合法当前版本 200 才调用模型。"""
    db = client.app.state.db
    diary = client.post(
        "/api/diaries", json={"diary_date": "2026-10-07", "content": LEGACY_CONTENT}
    ).json()
    before = diary_snapshot(db, diary["id"], "2026-10-07")
    assert before["last_extracted_at"] is None

    # 1) 旧客户端完全不发请求体（历史 /extract 的真实调用形状）。
    legacy = client.post(f"/api/diaries/{diary['id']}/extract")
    assert legacy.status_code == 400, legacy.text
    detail = legacy.json()["detail"]
    assert detail["code"] == "version_required"
    assert detail["current_version"] == before["version"]

    # 2) 空对象同样明确拒绝。
    assert client.post(f"/api/diaries/{diary['id']}/extract", json={}).status_code == 400

    # 3) 陈旧令牌（旧版本与未来版本都是陈旧）。
    for stale in {0, before["version"] + 1}:
        response = client.post(
            f"/api/diaries/{diary['id']}/extract", json={"expected_version": stale}
        )
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "version_conflict"

    # 无效请求都没有进入模型调用，也没有落库。
    assert stub_model == []
    assert diary_snapshot(db, diary["id"], "2026-10-07") == before

    # 4) 合法当前版本：真实写入 records 状态/记账/journal，并推进日记版本。
    ok = client.post(
        f"/api/diaries/{diary['id']}/extract", json={"expected_version": before["version"]}
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["accepted"] == 0
    assert len(stub_model) == 1
    assert stub_model[0]["content"] == LEGACY_CONTENT
    after = diary_snapshot(db, diary["id"], "2026-10-07")
    assert after["last_extracted_at"] is not None
    assert after["runs"] == before["runs"] + 1
    assert after["version"] == before["version"] + 1
    assert after["journal_rows"] > before["journal_rows"]


def test_extract_accepts_legacy_zero_version_for_first_cas(client: TestClient, stub_model):
    """存量日记（同步登记为空，版本 0）的合法首次写入令牌是 0。"""
    db = client.app.state.db
    diary_id = seed_legacy_diary(db, "2026-10-09")
    assert current_entity_version(db, "diary", diary_id) == 0

    response = client.post(
        f"/api/diaries/{diary_id}/extract", json={"expected_version": 0}
    )
    assert response.status_code == 200, response.text
    assert len(stub_model) == 1
    assert db.get_diary(diary_id)["last_extracted_at"] is not None
    assert current_entity_version(db, "diary", diary_id) == 1


def test_extract_rejects_late_result_after_source_edit(client: TestClient, monkeypatch):
    """模型运行期间正文被另一 HTTP PUT 改掉：旧结果 409，且不落任何半成品。"""
    db = client.app.state.db
    diary = client.post(
        "/api/diaries", json={"diary_date": "2026-10-10", "content": LEGACY_CONTENT}
    ).json()
    before = diary_snapshot(db, diary["id"], "2026-10-10")

    in_model = threading.Event()
    release = threading.Event()
    seen: dict[str, Any] = {}

    def blocking_extract(content: str, diary_date: str, existing_goals=None):
        seen["content"] = content
        in_model.set()
        assert release.wait(GATE_SECONDS), "模型桩没有被放行"
        return [], 0

    monkeypatch.setattr("server.plugins.diary.extract_scenarios", blocking_extract)
    outcome: dict[str, Any] = {}

    def reader() -> None:
        outcome["response"] = client.post(
            f"/api/diaries/{diary['id']}/extract",
            json={"expected_version": before["version"]},
        )

    thread = threading.Thread(target=reader, name="t13-s2-extract", daemon=True)
    thread.start()
    assert in_model.wait(GATE_SECONDS), "extract 没有进入模型边界"
    after_edit: dict[str, Any] = {}
    try:
        # 模型在锁外：另一请求的真实读与写都能完成。
        assert client.get(f"/api/diaries/{diary['id']}").status_code == 200
        edited = client.put(
            f"/api/diaries/{diary['id']}",
            json={"content": EDITED_CONTENT, "expected_version": before["version"]},
        )
        assert edited.status_code == 200, edited.text
        after_edit = diary_snapshot(db, diary["id"], "2026-10-10")
    finally:
        release.set()
        thread.join(JOIN_SECONDS)

    assert not thread.is_alive()
    response = outcome["response"]
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "version_conflict"
    assert seen["content"] == LEGACY_CONTENT, "模型处理的必须是初始读取的旧正文"

    after = diary_snapshot(db, diary["id"], "2026-10-10")
    assert after["content"] == EDITED_CONTENT
    assert after["last_extracted_at"] is None, "没处理过的新正文不能被标成已抽取"
    assert after["version"] > before["version"], "编辑必须真实推进版本"
    # 被拒绝的迟到结果不得留下 records/抽取状态/记账/journal。
    assert after == after_edit


@pytest.mark.parametrize("action", ["withdraw", "delete"])
def test_extract_rejects_late_result_after_source_removed(
    client: TestClient, monkeypatch, action: str
):
    """模型运行期间来源被撤回/删除：旧结果被拒绝，不写 records/抽取状态/记账。"""
    db = client.app.state.db
    diary_date = "2026-10-11" if action == "withdraw" else "2026-10-12"
    diary = client.post(
        "/api/diaries", json={"diary_date": diary_date, "content": LEGACY_CONTENT}
    ).json()
    before = diary_snapshot(db, diary["id"], diary_date)

    in_model = threading.Event()
    release = threading.Event()

    def blocking_extract(content: str, diary_date: str, existing_goals=None):
        in_model.set()
        assert release.wait(GATE_SECONDS), "模型桩没有被放行"
        return [], 0

    monkeypatch.setattr("server.plugins.diary.extract_scenarios", blocking_extract)
    outcome: dict[str, Any] = {}

    def reader() -> None:
        outcome["response"] = client.post(
            f"/api/diaries/{diary['id']}/extract",
            json={"expected_version": before["version"]},
        )

    thread = threading.Thread(target=reader, name="t13-s2-extract-removed", daemon=True)
    thread.start()
    assert in_model.wait(GATE_SECONDS)
    try:
        if action == "withdraw":
            changed = client.post(
                f"/api/diaries/{diary['id']}/withdraw",
                json={"reason": "测试撤回", "expected_version": before["version"]},
            )
        else:
            changed = client.delete(
                f"/api/diaries/{diary['id']}",
                params={"expected_version": before["version"]},
            )
        assert changed.status_code == 200, changed.text
    finally:
        release.set()
        thread.join(JOIN_SECONDS)

    assert not thread.is_alive()
    response = outcome["response"]
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] in {"source_withdrawn", "source_missing"}

    after = diary_snapshot(db, diary["id"], diary_date)
    assert after["records"] == before["records"]
    assert after["runs"] == before["runs"], "被拒绝的迟到结果不能写入记账"
    if action == "withdraw":
        assert after["last_extracted_at"] is None
        assert db.is_withdrawn(diary["id"]) is True
    else:
        assert db.get_diary(diary["id"]) is None


def test_extract_model_failure_writes_nothing(client: TestClient, monkeypatch):
    """模型失败必须整体不落库：没有 rows/抽取状态/记账/版本变化。"""
    db = client.app.state.db
    diary = client.post(
        "/api/diaries", json={"diary_date": "2026-10-13", "content": LEGACY_CONTENT}
    ).json()
    before = diary_snapshot(db, diary["id"], "2026-10-13")

    def boom(content: str, diary_date: str, existing_goals=None):
        raise RuntimeError("mock model down")

    monkeypatch.setattr("server.plugins.diary.extract_scenarios", boom)
    response = client.post(
        f"/api/diaries/{diary['id']}/extract", json={"expected_version": before["version"]}
    )
    assert response.status_code == 502, response.text
    assert diary_snapshot(db, diary["id"], "2026-10-13") == before
