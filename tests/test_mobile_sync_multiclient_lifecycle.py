"""B30-A：网页与手机两端的删除重建与 epoch 交互验收（T18 第 1/3/4 点）。

与已有覆盖的分工（先查后写，避免重复实现）：

- ``tests/test_mobile_sync_reconciliation.py`` 已覆盖**手机内部**的两连接同基准
  CAS、手机换新 op_id 解冲突、合成异 owner 防御；它没有网页这一端，也没有
  网页的删除/重建/epoch 链路。
- ``tests/test_mobile_sync_operations.py`` 的
  ``test_ensure_keeps_confirmed_body_and_deleted_mapping_cannot_resurrect`` 与
  ``test_stable_conflict_and_generation_stale_are_persisted_and_replayed`` 已覆盖
  “旧 client_entity_id 不可复活 / 旧 generation 被拒”；但它们重建时用
  ``_next_generation(db, date)`` 直接取本地代数，重建代数的来源不是服务端事实，
  也没有“重建之后旧写再来一次”的断言。
- capture 在来源被删除后的行为已由
  ``tests/test_mobile_sync_operations.py::test_capture_purge_keeps_bodyless_proof_and_never_requeues``
  完整覆盖（无正文删除证明、op_id/hash 不变、不新排 writing job），本文件**引用
  而不重写**。

本文件补的是**网页这一端参与同一条链**的整链验收（都走真实 HTTP 路由）：

1. 网页真实草稿保存路由 ``PUT /api/diaries/{id}/draft``（写作页真实调用，CAS
   令牌是 ``draft_version``）与手机 ``POST /api/mobile-sync/operations`` 的
   ``save_draft`` 在**同一基准**上竞争；
2. 网页真实永久清除 ``POST /api/diaries/{id}/purge``（前端“永久清除”按钮的
   真实调用）与手机持旧 entity_id / 旧 client_entity_id / 旧 generation 的待写；
3. 合成 metadata 丢失后 server_id 与 epoch 同时重建的协议边界；不证明同 server_id 的 epoch 轮换。

**顺序说明（不要误读成并发）**：用例 1 用的是**受控先后**（网页先写、手机后写），
验证的是“同一基准上后写者被稳定拒绝 + 重读基准后可写回”这条链路，**不是线程级
并行**。线程级双连接并发 CAS 已在 ``tests/test_mobile_sync_reconciliation.py``
覆盖，本文件不重复实现。

三条用例都只挂真实插件、用临时合成库与合成正文；writing 插件的 JobWorker 在
lifespan 里启动后立即停止：不排任何模型任务、不调用任何外部服务，也不留后台
线程。

**关于共用夹具的偏离（不改 ``status_api``）**：
``tests/test_mobile_sync_operations.py`` 的 ``status_api`` 只挂
``mobile_sync_plugin, review_plugin``，因此**网页真实草稿保存路由**
（``PUT /api/diaries/{id}/draft`` 与 ``GET /api/diaries/today``，在 writing
插件里）根本不在该应用上。本文件**没有改动任何旧夹具**，而是按同一形状新建
本地 ``multiclient_api`` 夹具：同样的临时库 + ``auth_password`` + 同样的
``TestClient`` 登录方式，只多挂 ``writing_plugin`` 以拿到网页真实路由；HTTP
夹具（``_op`` / ``_post`` / ``_get`` / ``_result`` / ``_metadata`` /
``_next_generation`` / ``_registry`` / ``_stored_row``）全部直接复用
``tests/test_mobile_sync_operations.py``，不重复实现。
"""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from server.main import create_app
from server.plugins import mobile_sync_plugin, review_plugin, writing_plugin
from tests.test_mobile_sync_operations import (
    CONTRACT_VERSION,
    _get,
    _metadata,
    _next_generation,
    _op,
    _post,
    _registry,
    _result,
    _stored_row,
)

PASSWORD = "synthetic-multiclient-password"


@pytest.fixture
def multiclient_api(tmp_path, monkeypatch):
    """同一个应用上的两个**独立会话**客户端：网页与手机。

    两个 ``TestClient`` 各有自己的 cookie jar，各自登录后拿到不同的
    ``pensieve_session``；断言里会核对两者确实不是同一个会话。writing 插件的
    JobWorker 只在 lifespan 里启动，本用例立刻把它停掉：既不留后台线程，也不
    排任何模型任务（不会调用任何外部服务）。
    """
    monkeypatch.delenv("PENSIEVE_MAINTENANCE", raising=False)
    app = create_app(
        db_path=tmp_path / "multiclient-lifecycle.db",
        auth_password=PASSWORD,
        plugins=(mobile_sync_plugin, review_plugin, writing_plugin),
    )
    web = TestClient(app)
    phone = TestClient(app)
    try:
        with web:
            worker = getattr(app.state, "job_worker", None)
            if worker is not None:
                worker.stop()
            assert web.post("/api/login", json={"password": PASSWORD}).status_code == 200
            assert phone.post("/api/login", json={"password": PASSWORD}).status_code == 200
            assert web.cookies.get("pensieve_session")
            assert phone.cookies.get("pensieve_session")
            assert web.cookies.get("pensieve_session") != phone.cookies.get("pensieve_session")
            yield SimpleNamespace(app=app, web=web, phone=phone, db=app.state.db)
    finally:
        phone.close()
        web.close()
        app.state.db.close()


# —— 网页真实路由（写作页与“永久清除”按钮的真实调用）—————————————————


def _web_today(web, diary_date: str) -> dict:
    """``GET /api/diaries/today``：日记身份 + 草稿 + 版本（网页读基准）。"""
    response = web.get("/api/diaries/today", params={"diary_date": diary_date})
    assert response.status_code == 200, response.text
    return response.json()


def _web_save_draft(web, diary_id: str, body: str, expected_version: int):
    """``PUT /api/diaries/{id}/draft``：网页真实草稿保存（CAS=draft_version）。"""
    return web.put(f"/api/diaries/{diary_id}/draft", json={
        "body": body,
        "expected_version": expected_version,
        "device_id": "web-device",
    })


def _web_purge(web, diary_id: str, expected_version: int):
    """``POST /api/diaries/{id}/purge``：网页真实永久清除（scope=all）。"""
    return web.post(f"/api/diaries/{diary_id}/purge", json={
        "scope": "all",
        "confirm": True,
        "expected_version": expected_version,
    })


# —— 手机真实路由（同步协议命名空间）—————————————————————————————


def _open_snapshot(client, epoch: str, *, reason: str = "initial") -> str:
    """``POST /api/mobile-sync/snapshots``：登记快照，返回 snapshot_id。"""
    created = client.post("/api/mobile-sync/snapshots", json={
        "contract_version": CONTRACT_VERSION,
        "epoch": epoch,
        "reason": reason,
    })
    assert created.status_code == 201, created.text
    return created.json()["snapshot_id"]


def _snapshot_items(client, snapshot_id: str) -> list[dict]:
    """``GET /api/mobile-sync/snapshots/{id}``：按 next_cursor 翻完整个固定视图。"""
    items: list[dict] = []
    cursor = None
    while True:
        params = {"cursor": cursor} if cursor else None
        response = client.get(f"/api/mobile-sync/snapshots/{snapshot_id}", params=params)
        assert response.status_code == 200, response.text
        page = response.json()
        items.extend(page["items"])
        cursor = page.get("next_cursor")
        if not cursor:
            assert page.get("complete") is True, page
            return items


def _catch_up_cursor(client, epoch: str) -> str:
    """真实客户端流程：建快照 → 完成快照，拿到可用的增量游标。"""
    snapshot_id = _open_snapshot(client, epoch)
    completed = client.post(f"/api/mobile-sync/snapshots/{snapshot_id}/complete")
    assert completed.status_code == 200, completed.text
    return completed.json()["catch_up_cursor"]


def _published_changes(client, cursor: str) -> dict:
    """``GET /api/mobile-sync/changes``：真实已发布增量窗口。"""
    response = client.get("/api/mobile-sync/changes", params={"cursor": cursor})
    assert response.status_code == 200, response.text
    return response.json()


def _read_detail(client, detail_ref: str) -> dict:
    """``GET /api/mobile-sync/details/{ref}``：固定版本详情（base64 → JSON）。"""
    response = client.get(f"/api/mobile-sync/details/{detail_ref}")
    assert response.status_code == 200, response.text
    chunk = response.json()
    assert chunk["mode"] == "bytes", chunk
    return json.loads(base64.b64decode(chunk["data_b64"]).decode("utf-8"))


def _draft_items(items: list[dict], diary_id: str) -> list[dict]:
    return [
        item for item in items
        if item["entity_type"] == "draft" and item["entity_id"] == diary_id
    ]


# —— 用例 1：网页真实草稿保存与手机 ops 同基准竞争 ————————————————————


def test_web_draft_save_and_phone_operation_compete_on_the_same_baseline(multiclient_api):
    """网页真实草稿保存路由与手机 ops 在同一 draft_version 基准上竞争。

    顺序是**受控先后**（网页先写、手机后写），不是线程并行：

    - 两端持同一基准（同一草稿行、同一 ``draft_version``）时，网页先写成功；
    - 手机仍持旧基准写入 → 稳定 ``version_conflict``，落库正文不混入；
    - 手机按真实 published/detail 当前基准换**新 op_id** 写入 → 成功；
    - 旧拒绝的 GET 与重放逐字段稳定，且不新增第二行回执。
    """
    web = multiclient_api.web
    phone = multiclient_api.phone
    db = multiclient_api.db
    epoch = _metadata(db)["epoch"]
    date = "2026-11-11"
    body_v1 = "合成正文第一版：两端同基准。"
    body_web = "合成正文第二版：网页先写。"
    body_phone = "合成正文第三版：手机对账后合并。"

    # —— 手机离线创建（真实 POST /api/mobile-sync/operations）——
    # 代数只用夹具 helper 取“初始槽位”：这不是重建决策，重建决策见用例 2。
    [created] = _result(_post(phone, epoch, _op(
        "op-mc1-create", client_entity_id="cli-mc1-phone", diary_date=date,
        diary_generation=_next_generation(db, date), body=body_v1,
    )))
    assert created["state"] == "applied" and created["receipt"]["applied"] is True
    diary_id = created["receipt"]["entity_ref"]["entity_id"]
    baseline = created["receipt"]["result_version"]
    assert baseline == 1
    assert created["receipt"]["entity_generation"] == 1

    # —— 网页读到同一基准（真实 GET /api/diaries/today）——
    view = _web_today(web, date)
    assert view["diary"]["id"] == diary_id
    assert view["draft"]["body"] == body_v1
    assert view["draft"]["draft_version"] == baseline, "两端必须持同一 draft_version 基准"
    assert db.get_draft(diary_id)["body"] == body_v1

    # 手机先开一个真实追赶游标（快照 → 完成 → 增量窗口），窗口固定在网页写入之前。
    catch_up = _catch_up_cursor(phone, epoch)

    # —— 网页先写成功（真实 PUT /api/diaries/{id}/draft）——
    saved = _web_save_draft(web, diary_id, body_web, baseline)
    assert saved.status_code == 200, saved.text
    assert saved.json()["draft_version"] == baseline + 1
    assert db.get_draft(diary_id)["body"] == body_web
    assert db.get_draft(diary_id)["draft_version"] == baseline + 1

    # —— 手机持旧基准写入：稳定 version_conflict ——
    stale_op = _op(
        "op-mc1-stale", entity_id=diary_id, expected_version=baseline,
        body="合成正文：手机基于旧基准的改写。", device_id="phone-device",
    )
    [conflicted] = _result(_post(phone, epoch, stale_op))
    assert conflicted["state"] == "conflict" and conflicted["receipt"] is None
    assert conflicted["error"]["code"] == "version_conflict"
    assert conflicted["error"]["current_version"] == baseline + 1
    assert conflicted["error"]["retryable"] is False
    # 落库正文只能来自网页那次写入，手机的旧基准正文没有混入。
    assert db.get_draft(diary_id)["body"] == body_web
    assert db.get_draft(diary_id)["draft_version"] == baseline + 1
    conflict_row = _stored_row(db, "op-mc1-stale")
    assert conflict_row["state"] == "conflict" and conflict_row["applied"] == 0
    assert conflict_row["entity_version"] is None
    assert conflict_row["committed_seq"] is None

    # —— 手机重新读取真实 published/detail 当前基准 ——
    # 固定窗口此刻为空（网页的写入发生在窗口之后）；终页检查点在请求时固定新
    # 上界，所以下一次请求就能看到网页那次写入。
    before_window = _published_changes(phone, catch_up)
    assert not [
        change for change in before_window["changes"]
        if change["entity_type"] == "draft" and change["entity_id"] == diary_id
    ], "写入前的窗口不得包含网页那次写入"
    checkpoint = before_window["next_cursor"]
    assert checkpoint, "终页必须给出可用的检查点游标"

    window = _published_changes(phone, checkpoint)
    draft_changes = [
        change for change in window["changes"]
        if change["entity_type"] == "draft" and change["entity_id"] == diary_id
    ]
    assert draft_changes, "网页的写入必须在真实 published 增量窗口里可见"
    draft_change = draft_changes[-1]
    assert draft_change["projection"]["draft_version"] == baseline + 1
    assert draft_change["detail_ref"]
    detail = _read_detail(phone, draft_change["detail_ref"])
    assert detail["draft_version"] == baseline + 1
    assert detail["body"] == body_web

    # —— 手机按新基准换新 op_id 写入：成功 ——
    [reconciled] = _result(_post(phone, epoch, _op(
        "op-mc1-reconciled", entity_id=diary_id, expected_version=baseline + 1,
        body=body_phone, device_id="phone-device",
    )))
    assert reconciled["state"] == "applied" and reconciled["receipt"]["applied"] is True
    assert reconciled["receipt"]["result_version"] == baseline + 2
    assert reconciled["receipt"]["entity_ref"]["entity_id"] == diary_id
    assert db.get_draft(diary_id)["body"] == body_phone
    assert db.get_draft(diary_id)["draft_version"] == baseline + 2

    # —— 旧拒绝逐字段稳定（GET 与同 op_id 重放都不新增第二行）——
    replay = _get(phone, "op-mc1-stale", epoch)
    assert replay.status_code == 200, replay.text
    assert replay.json() == conflicted
    assert _stored_row(db, "op-mc1-stale") == conflict_row
    [replayed] = _result(_post(phone, epoch, stale_op))
    assert replayed == conflicted
    assert _stored_row(db, "op-mc1-stale") == conflict_row
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id='op-mc1-stale'"
    ).fetchone()[0] == 1

    # —— 网页侧读到的是同一条服务端状态 ——
    view_after = _web_today(web, date)
    assert view_after["draft"]["body"] == body_phone
    assert view_after["draft"]["draft_version"] == baseline + 2


# —— 用例 2：网页真实永久清除与手机旧身份待写 ————————————————————————


def test_web_purge_rejects_late_phone_writes_and_allows_explicit_rebuild(multiclient_api):
    """网页真实永久清除后，手机持旧身份/旧代数的待写必须稳定拒绝且不复活。

    - 旧 entity_id → ``entity_deleted``；旧 client_entity_id → ``entity_deleted``；
      旧 generation（新 client_entity_id）→ ``generation_stale``；
    - 重建代数来自**服务端已返回的事实**（墓碑 generation 与服务端报出的
      ``current_generation``），不在操作决策里调用 ``_next_generation(db)``；
    - 用户显式用新 client_entity_id 重建后，再次晚到的旧写仍被拒绝，且同日期
      的新实体不被覆盖；
    - GET / 重放 / 旧详情引用都不得返回被删除的正文。
    """
    web = multiclient_api.web
    phone = multiclient_api.phone
    db = multiclient_api.db
    epoch = _metadata(db)["epoch"]
    date = "2026-11-12"
    body_v1 = "合成正文第一版：将被网页清除。"
    body_v2 = "合成正文第二版：手机确认过的草稿。"
    body_rebuild = "合成正文：用户在清除后显式重建的这一天。"

    # —— 手机离线创建并确认第二版（真实 POST operations）——
    # 代数只用夹具 helper 取“初始槽位”；重建代数必须来自服务端事实（见下）。
    [created] = _result(_post(phone, epoch, _op(
        "op-mc2-create", client_entity_id="cli-mc2-phone", diary_date=date,
        diary_generation=_next_generation(db, date), body=body_v1,
    )))
    diary_id = created["receipt"]["entity_ref"]["entity_id"]
    assert created["receipt"]["result_version"] == 1

    [confirmed] = _result(_post(phone, epoch, _op(
        "op-mc2-confirm", entity_id=diary_id, expected_version=1, body=body_v2,
        device_id="phone-device",
    )))
    assert confirmed["state"] == "applied"
    assert confirmed["receipt"]["result_version"] == 2

    # 手机先同步一次，拿到被清除前那版草稿的详情引用（真实快照页）。
    items = _snapshot_items(phone, _open_snapshot(phone, epoch))
    draft_items = _draft_items(items, diary_id)
    assert len(draft_items) == 1
    stale_detail_ref = draft_items[0]["detail_ref"]
    assert stale_detail_ref
    assert draft_items[0]["projection"]["draft_version"] == 2

    # —— 网页真实永久清除 ——
    view = _web_today(web, date)
    assert view["diary"]["id"] == diary_id
    purged = _web_purge(web, diary_id, view["diary"]["version"])
    assert purged.status_code == 200, purged.text
    assert db.get_diary_by_date(date) is None
    assert db.get_draft(diary_id) is None
    tombstone_row = _registry(db, "draft", diary_id)
    assert tombstone_row["lifecycle"] == "deleted"
    assert tombstone_row["tombstone_json"]

    # —— 手机持旧 entity_id 的晚到写：entity_deleted ——
    [late_entity] = _result(_post(phone, epoch, _op(
        "op-mc2-late-entity", entity_id=diary_id, expected_version=1,
        body="合成正文：迟到的旧 entity_id 改写。", device_id="phone-device",
    )))
    assert late_entity["state"] == "deleted" and late_entity["receipt"] is None
    assert late_entity["error"]["code"] == "entity_deleted"
    assert late_entity["error"]["current_state"] == "deleted"
    assert late_entity["error"]["current_generation"] == 1
    assert db.get_diary_by_date(date) is None

    # —— 手机持旧 client_entity_id 的晚到写：entity_deleted（不得复活）——
    [late_mapping] = _result(_post(phone, epoch, _op(
        "op-mc2-late-mapping", client_entity_id="cli-mc2-phone", diary_date=date,
        diary_generation=1, body="合成正文：迟到的旧离线映射。",
    )))
    assert late_mapping["state"] == "deleted" and late_mapping["receipt"] is None
    assert late_mapping["error"]["code"] == "entity_deleted"
    assert late_mapping["error"]["current_generation"] == 1
    assert db.get_diary_by_date(date) is None

    # —— 手机持旧 generation 的晚到写（新 client_entity_id）：generation_stale ——
    [late_generation] = _result(_post(phone, epoch, _op(
        "op-mc2-late-generation", client_entity_id="cli-mc2-phone-b", diary_date=date,
        diary_generation=1, body="合成正文：迟到的旧代数新建。",
    )))
    assert late_generation["state"] == "conflict" and late_generation["receipt"] is None
    assert late_generation["error"]["code"] == "generation_stale"
    assert late_generation["error"]["current_generation"] == 2
    assert db.get_diary_by_date(date) is None

    # —— 客户端核对已发布墓碑：重建代数来自服务端事实 ——
    mirror_items = _snapshot_items(phone, _open_snapshot(phone, epoch))
    deleted_items = _draft_items(mirror_items, diary_id)
    assert len(deleted_items) == 1
    deleted_item = deleted_items[0]
    assert deleted_item["lifecycle"] == "deleted"
    assert deleted_item["projection"] is None
    tombstone = deleted_item["tombstone"]
    assert tombstone["generation"] == 1
    assert tombstone["diary_date"] == date
    # 墓碑代数 + 1 必须等于服务端报出的当前代数：重建代数因此来自服务端返回的
    # 事实，而不是本地 helper 直接算出来的数。
    assert tombstone["generation"] + 1 == late_generation["error"]["current_generation"]
    rebuild_generation = late_generation["error"]["current_generation"]

    # —— 用户显式用新 client_entity_id + 服务端给出的新代数重建 ——
    [rebuilt] = _result(_post(phone, epoch, _op(
        "op-mc2-rebuild", client_entity_id="cli-mc2-phone-b2", diary_date=date,
        diary_generation=rebuild_generation, body=body_rebuild,
    )))
    assert rebuilt["state"] == "applied" and rebuilt["receipt"]["applied"] is True
    new_diary_id = rebuilt["receipt"]["entity_ref"]["entity_id"]
    assert new_diary_id != diary_id
    assert rebuilt["receipt"]["entity_generation"] == rebuild_generation
    assert db.get_diary_by_date(date)["id"] == new_diary_id
    assert db.get_draft(new_diary_id)["body"] == body_rebuild

    # —— 重建之后再次晚到的旧写仍然拒绝，且不覆盖同日期的新实体 ——
    new_draft_before = db.get_draft(new_diary_id)
    [late_entity_again] = _result(_post(phone, epoch, _op(
        "op-mc2-late-entity-2", entity_id=diary_id, expected_version=1,
        body="合成正文：重建之后才到的旧 entity_id。", device_id="phone-device",
    )))
    assert late_entity_again["state"] == "deleted"
    assert late_entity_again["error"]["code"] == "entity_deleted"

    [late_mapping_again] = _result(_post(phone, epoch, _op(
        "op-mc2-late-mapping-2", client_entity_id="cli-mc2-phone", diary_date=date,
        diary_generation=1, body="合成正文：重建之后才到的旧离线映射。",
    )))
    assert late_mapping_again["state"] == "deleted"
    assert late_mapping_again["error"]["code"] == "entity_deleted"

    assert db.get_draft(new_diary_id) == new_draft_before
    assert db.get_diary_by_date(date)["id"] == new_diary_id
    assert db.get_draft(new_diary_id)["body"] == body_rebuild

    # —— GET / 重放 / 旧详情引用都不得返回被删除正文 ——
    for op_id, result in (
        ("op-mc2-late-entity", late_entity),
        ("op-mc2-late-mapping", late_mapping),
        ("op-mc2-late-generation", late_generation),
    ):
        replay = _get(phone, op_id, epoch)
        assert replay.status_code == 200, replay.text
        assert replay.json() == result
        assert body_v1 not in replay.text
        assert body_v2 not in replay.text
    gone = phone.get(f"/api/mobile-sync/details/{stale_detail_ref}")
    assert gone.status_code == 410, gone.text
    assert gone.json()["code"] == "entity_deleted"
    assert body_v1 not in gone.text
    assert body_v2 not in gone.text


# —— 用例 3：epoch 变化 ————————————————————————————————————————


def test_metadata_recreation_rejects_old_epoch_and_accepts_new_identity(multiclient_api):
    """epoch 变化：旧世代的写与读都不能当作当前世代重放，新世代可正常写入。

    本例是 metadata 丢失的故障注入，不是单独轮换 epoch；当前代码库**还没有**公开的“轮换 epoch”接口（恢复路径
    的轮换属 T16），因此这里走服务端**唯一真实**的世代生成路径——主体行缺失时
    服务端自己铸造新的 ``epoch``/``server_id``
    （``server/sync/repository.py`` 的 ``metadata() -> _create_metadata()``）。
    这里不手写 epoch 字符串、不伪造任何 HTTP 响应；新世代由真实的
    ``GET /api/mobile-sync/capabilities`` 观察。

    **能力边界**：本地“未发送草稿队列”的停发与 UI 提示是 Android 端行为，不在
    Python 后端的可验证范围内；本用例只证明服务端侧的写入/读取边界，不声称
    覆盖了 Android 停发或 UI。
    """
    phone = multiclient_api.phone
    db = multiclient_api.db
    old_subject = _metadata(db)
    old_epoch = old_subject["epoch"]
    old_date = "2026-11-13"
    body_old = "合成正文：旧世代写入。"

    old_op = _op(
        "op-mc3-old-epoch", client_entity_id="cli-mc3-phone", diary_date=old_date,
        diary_generation=_next_generation(db, old_date), body=body_old,
    )
    [created] = _result(_post(phone, old_epoch, old_op))
    assert created["state"] == "applied" and created["receipt"]["applied"] is True
    diary_id = created["receipt"]["entity_ref"]["entity_id"]
    old_row = _stored_row(db, "op-mc3-old-epoch")
    assert old_row["epoch"] == old_epoch and old_row["applied"] == 1

    # Synthetic metadata loss recreates both server_id and epoch; this is not an epoch-only restore.
    with db.transaction():
        db._conn.execute("DELETE FROM sync_metadata WHERE id=1")
    capabilities = phone.get("/api/mobile-sync/capabilities")
    assert capabilities.status_code == 200, capabilities.text
    new_epoch = capabilities.json()["epoch"]
    assert new_epoch != old_epoch
    assert capabilities.json()["server_id"] != old_subject["server_id"]

    # —— 旧 epoch 的新操作：请求级拒绝，不落库、不写回执 ——
    stale_post = _post(phone, old_epoch, _op(
        "op-mc3-stale-post", client_entity_id="cli-mc3-stale", diary_date="2026-11-14",
        diary_generation=1, body="合成正文：旧世代的新操作。",
    ))
    assert stale_post.status_code == 409, stale_post.text
    assert stale_post.json()["code"] == "epoch_changed"
    assert db._conn.execute(
        "SELECT COUNT(*) FROM sync_operation_receipts WHERE op_id='op-mc3-stale-post'"
    ).fetchone()[0] == 0
    assert db.get_diary_by_date("2026-11-14") is None

    # —— 旧 epoch 的 GET：请求级拒绝 ——
    stale_get = _get(phone, "op-mc3-old-epoch", old_epoch)
    assert stale_get.status_code == 409, stale_get.text
    assert stale_get.json()["code"] == "epoch_changed"

    # —— 新 epoch 读旧世代已保存的 op：不能作为当前世代重放 ——
    unknown = _get(phone, "op-mc3-old-epoch", new_epoch)
    assert unknown.status_code == 200, unknown.text
    assert unknown.json()["state"] == "unknown"
    assert unknown.json()["receipt"] is None
    assert unknown.json()["error"] is None

    # —— 用新 epoch 重放**同一个** op：仍是拒绝，不执行、不改旧行 ——
    old_op_replay = _post(phone, new_epoch, old_op)
    assert old_op_replay.status_code == 409, old_op_replay.text
    assert old_op_replay.json()["code"] == "epoch_changed"
    assert _stored_row(db, "op-mc3-old-epoch") == old_row
    assert db.get_draft(diary_id)["body"] == body_old

    # —— 正控：按新 capabilities 观察到的 epoch，新 op_id 可以正常写入 ——
    new_date = "2026-11-15"
    [fresh] = _result(_post(phone, new_epoch, _op(
        "op-mc3-new-epoch", client_entity_id="cli-mc3-new", diary_date=new_date,
        diary_generation=_next_generation(db, new_date), body="合成正文：新世代写入。",
    )))
    assert fresh["state"] == "applied" and fresh["receipt"]["applied"] is True
    assert fresh["receipt"]["entity_generation"] == 1
    assert _stored_row(db, "op-mc3-new-epoch")["epoch"] == new_epoch
    assert db.get_diary_by_date(new_date) is not None
