"""T21-A：服务端可靠同步提示（sync_changed / resync_required）。

对应 `docs/plans/2026-10-21-t21-server-events-spec.md` 的验收矩阵：

1. 真实 Database + 领域写入：成功外层事务后、业务锁外收到真实 epoch/head_seq；
2. 回滚 / 内层回滚 / 无变化事务按规则发或不发；
3. EventBus 实例隔离、不透明事件 ID 与 Last-Event-ID 补发语义；
4. 队列溢出与跨线程突发的有界恢复标记；
5. 两个 Database / 两个应用的绑定与解绑隔离；
6. 真实 SSE 输出：事件名、JSON 字段、认证、无正文；
7. 送达顺序等于事件 ID 顺序（重连游标不漏事件）；
8. 提示水位等于真实已提交水位（回收/备份恢复后仍然成立）；
9. 只读恢复 metadata 的兼容性核验与不兼容时的流清理。

只用合成数据与临时数据库，不读 data/pensieve.db、真实日记、备份或导出数据。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient

from server.db import Database
from server.events import (
    EventBus,
    JobEvent,
    ResyncRequiredEvent,
    SyncChangedEvent,
    bind_sync_notifications,
)
from server.main import create_app


# —— 工具 ————————————————————————————————————————————————

# 真实的收尾故障注入：回填 group_size 时失败（与既有事务收尾回归同一手法）。
FLUSH_FAILURE_TRIGGER = (
    "CREATE TRIGGER probe_flush_failure BEFORE UPDATE OF group_size ON sync_changes"
    " BEGIN SELECT RAISE(FAIL, 'synthetic-final-flush-failure'); END"
)

# 真实推进已发布水位的写失败：紧邻被移走的那条水位读回，用来证明"通知事实
# 的读失败可以隔离、提交路径的写失败不可以"。
PUBLISHED_SEQ_FAILURE_TRIGGER = (
    "CREATE TRIGGER probe_published_seq_failure"
    " BEFORE UPDATE OF published_seq ON sync_metadata"
    " BEGIN SELECT RAISE(FAIL, 'synthetic-published-seq-failure'); END"
)

# 通知事实读取用的**规范 SQL**：故障必须落在实际新增的那条 SELECT 上，
# 不能靠 patch 掉 commit_facts 自证（那只能证明"我们自己写的桩"被调用过）。
WATERMARK_SELECT_SQL = "SELECT epoch, published_seq FROM sync_metadata WHERE id=1"


class _WatermarkSelectProxy:
    """只在规范水位 SELECT 上注入故障/计数的真实连接代理。

    其余连接与事务行为全部走真实 SQLite：SAVEPOINT/RELEASE/回滚/提交都必须是
    真实行为，故障只发生在通知事实读取的那一条 SELECT 上。
    """

    def __init__(self, real: Any, *, fail: bool = False) -> None:
        self._real = real
        self.fail = fail
        self.calls = 0
        self.failures = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
        if sql == WATERMARK_SELECT_SQL:
            self.calls += 1
            if self.fail:
                self.failures += 1
                raise sqlite3.OperationalError("synthetic watermark read failure")
        return self._real.execute(sql, *args, **kwargs)


def _drain(queue: asyncio.Queue) -> list[Any]:
    items: list[Any] = []
    while not queue.empty():
        items.append(queue.get_nowait())
    return items


def _committed_watermark(database: Database) -> tuple[str, int]:
    row = database._conn.execute(
        "SELECT epoch, published_seq FROM sync_metadata WHERE id=1"
    ).fetchone()
    assert row is not None, "提交后必须有真实的 sync_metadata 行"
    return (str(row["epoch"]), int(row["published_seq"]))


async def _collect_sse(
    app: Any,
    token: str,
    *,
    target: str,
    last_event_id: str | None = None,
    action: Any = None,
    timeout: float = 8.0,
) -> str:
    """直接驱动 ASGI 应用收集 SSE 输出；只连本机内存应用，不发外部请求。"""
    headers = [
        (b"host", b"test"),
        (b"cookie", f"pensieve_session={token}".encode()),
    ]
    if last_event_id is not None:
        headers.append((b"last-event-id", last_event_id.encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/events",
        "raw_path": b"/api/events",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }
    chunks: list[str] = []
    disconnect = asyncio.Event()

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            chunks.append(message.get("body", b"").decode())

    task = asyncio.create_task(app(scope, receive, send))
    if action is not None:
        deadline = time.time() + timeout
        while time.time() < deadline and ": connected" not in "".join(chunks):
            await asyncio.sleep(0.02)
        action()
    deadline = time.time() + timeout
    while time.time() < deadline and target not in "".join(chunks):
        await asyncio.sleep(0.02)
    disconnect.set()
    await task
    return "".join(chunks)


async def _collect_sse_until_end(
    app: Any,
    token: str,
    *,
    last_event_id: str | None = None,
    timeout: float = 8.0,
) -> str:
    """驱动真实 ASGI 应用直到服务端自己结束流（不靠目标字符串判定）。

    服务端结束流（缺行/不兼容/读取失败）时，响应体结束、订阅在生成器的
    finally 里退订；这里等到应用任务真正结束，清理才是可观察的。
    """
    headers = [
        (b"host", b"test"),
        (b"cookie", f"pensieve_session={token}".encode()),
    ]
    if last_event_id is not None:
        headers.append((b"last-event-id", last_event_id.encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/events",
        "raw_path": b"/api/events",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }
    chunks: list[str] = []
    disconnect = asyncio.Event()

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            chunks.append(message.get("body", b"").decode())

    task = asyncio.create_task(app(scope, receive, send))
    try:
        # 超时必须保留为失败：服务端没有自行结束流，就不能说"流已结束"。
        # 旧实现在超时后主动 disconnect 并吞掉 TimeoutError，于是"只有
        # 客户端先断开才会结束"的服务端也会被判绿——负控就失效了。
        await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
    finally:
        # 有界收尾：断开客户端、取消仍在跑的应用任务，不让泄漏污染后续用例。
        disconnect.set()
        if not task.done():
            task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 - 只做收尾
            pass
    return "".join(chunks)


# —— 1. 提交后通知 ————————————————————————————————————


def test_notification_runs_after_commit_and_outside_business_lock(tmp_path):
    """提示必须发生在真实提交之后、业务锁之外。

    - 独立连接此刻已经能看到业务行 → 提交真的发生了；
    - 回调里另起线程能立刻拿到业务锁 → 回调没有占着业务锁。
    """
    path = tmp_path / "after-commit.db"
    database = Database(path)
    seen: list[dict[str, Any]] = []

    def listener(epoch: str, head_seq: int) -> None:
        conn = sqlite3.connect(path)
        try:
            visible = int(conn.execute("SELECT COUNT(*) FROM diaries").fetchone()[0])
        finally:
            conn.close()
        acquired = threading.Event()

        def probe() -> None:
            with database._lock:
                acquired.set()

        threading.Thread(target=probe, daemon=True).start()
        seen.append(
            {
                "epoch": epoch,
                "head_seq": head_seq,
                "visible": visible,
                "lock_free": acquired.wait(2.0),
            }
        )

    database.add_commit_listener(listener)
    database.insert_diary("2026-10-21", "合成正文")

    assert len(seen) == 1
    assert seen[0]["visible"] == 1, "提示必须发生在真实提交之后"
    assert seen[0]["lock_free"], "回调不得在数据库业务锁内运行"


def test_sync_changed_carries_real_epoch_and_head_seq(tmp_path):
    """提示里的 epoch/head_seq 必须是真实已提交的水位，不是进程内计数。"""
    database = Database(tmp_path / "facts.db")
    bus = EventBus()
    bind_sync_notifications(database, bus)
    sub_id, queue = bus.subscribe()

    database.insert_diary("2026-10-21", "合成正文")

    events = _drain(queue)
    assert len(events) == 1
    event = events[0]
    assert isinstance(event, SyncChangedEvent)
    epoch, head_seq = _committed_watermark(database)
    assert event.epoch == epoch
    assert event.head_seq == head_seq
    assert event.head_seq > 0
    assert event.run_id is None, "没有真实映射时不得编造 run_id"
    bus.unsubscribe(sub_id)


def test_rollback_publishes_nothing_and_keeps_business_uncommitted(tmp_path):
    database = Database(tmp_path / "rollback.db")
    bus = EventBus()
    bind_sync_notifications(database, bus)
    sub_id, queue = bus.subscribe()

    with pytest.raises(RuntimeError):
        with database.transaction():
            database.insert_diary("2026-10-21", "合成正文")
            raise RuntimeError("业务失败")

    assert _drain(queue) == []
    assert bus.history_since(None) == []
    assert database.get_diary_by_date("2026-10-21") is None
    bus.unsubscribe(sub_id)


def test_inner_rollback_is_not_mixed_into_outer_notification(tmp_path):
    """内层回滚的变化不得混入外层提示；外层成功才发一次。"""
    database = Database(tmp_path / "nested.db")
    bus = EventBus()
    bind_sync_notifications(database, bus)
    sub_id, queue = bus.subscribe()

    with database.transaction():
        database.insert_diary("2026-10-21", "外层正文")
        with pytest.raises(RuntimeError):
            with database.transaction():
                database.insert_diary("2026-10-22", "内层正文")
                raise RuntimeError("内层失败")

    events = _drain(queue)
    assert len(events) == 1, "只有外层成功提交才发一次提示"
    event = events[0]
    assert isinstance(event, SyncChangedEvent)
    epoch, head_seq = _committed_watermark(database)
    assert (event.epoch, event.head_seq) == (epoch, head_seq)
    assert database.get_diary_by_date("2026-10-22") is None, "内层变化已回滚"
    assert database.get_diary_by_date("2026-10-21") is not None
    bus.unsubscribe(sub_id)


def test_read_only_transaction_publishes_nothing(tmp_path):
    """纯读取/无同步变化的事务不发提示，也不做额外读。"""
    database = Database(tmp_path / "readonly.db")
    bus = EventBus()
    bind_sync_notifications(database, bus)
    sub_id, queue = bus.subscribe()

    with database.transaction():
        database.get_diary_by_date("2026-10-21")

    assert _drain(queue) == []
    assert bus.history_since(None) == []
    bus.unsubscribe(sub_id)


def test_failing_listener_does_not_fail_committed_business(tmp_path):
    """通知失败不得让已提交业务返回失败，也不得让后续事务不可用。"""
    database = Database(tmp_path / "listener-fail.db")
    calls: list[tuple[str, int]] = []

    def boom(epoch: str, head_seq: int) -> None:
        calls.append((epoch, head_seq))
        raise RuntimeError("通知序列化失败")

    database.add_commit_listener(boom)
    database.insert_diary("2026-10-21", "合成正文")

    assert len(calls) == 1
    assert database.get_diary_by_date("2026-10-21") is not None

    database.insert_diary("2026-10-22", "第二天")
    assert len(calls) == 2, "后续事务仍可用"


def test_maintenance_still_runs_when_notification_fails(tmp_path, monkeypatch):
    """通知异常不得落回回滚分支，也不得跳过提交后的维护。"""
    database = Database(tmp_path / "maintenance.db")
    ran: list[bool] = []
    monkeypatch.setattr(database, "_run_maintenance", lambda: ran.append(True))

    def boom(epoch: str, head_seq: int) -> None:
        raise RuntimeError("通知失败")

    database.add_commit_listener(boom)
    database.insert_diary("2026-10-21", "合成正文")

    assert ran == [True], "维护仍须执行"
    assert database.get_diary_by_date("2026-10-21") is not None


# —— 2. 绑定隔离与解绑 ——————————————————————————————————


def test_unbound_database_publishes_nothing(tmp_path):
    """没有绑定的库（测试库/备份库/隔离副本）不进当前实例的 SSE。"""
    bound = Database(tmp_path / "bound.db")
    unbound = Database(tmp_path / "unbound.db")
    bus = EventBus()
    bind_sync_notifications(bound, bus)
    sub_id, queue = bus.subscribe()

    unbound.insert_diary("2026-10-21", "未绑定的库")
    assert _drain(queue) == []
    assert bus.history_since(None) == []

    bound.insert_diary("2026-10-21", "绑定的库")
    assert len(_drain(queue)) == 1
    bus.unsubscribe(sub_id)


def test_unbind_stops_notifications_and_keeps_other_registrations(tmp_path):
    """解绑只移除自己；别的实例后续注册仍然有效。"""
    database = Database(tmp_path / "unbind.db")
    bus_a = EventBus()
    bus_b = EventBus()
    unbind_a = bind_sync_notifications(database, bus_a)
    bind_sync_notifications(database, bus_b)

    database.insert_diary("2026-10-21", "第一次")
    assert len(bus_a.history_since(None)) == 1
    assert len(bus_b.history_since(None)) == 1

    unbind_a()
    database.insert_diary("2026-10-22", "第二次")
    assert len(bus_a.history_since(None)) == 1, "解绑后不再推送"
    assert len(bus_b.history_since(None)) == 2, "别的注册不受影响"


def test_two_databases_do_not_cross_notify(tmp_path):
    """两个 Database 实例各绑各的：一个库的变化不进另一个库的总线。"""
    database_a = Database(tmp_path / "db-a.db")
    database_b = Database(tmp_path / "db-b.db")
    bus_a = EventBus()
    bus_b = EventBus()
    bind_sync_notifications(database_a, bus_a)
    bind_sync_notifications(database_b, bus_b)

    database_a.insert_diary("2026-10-21", "A 的正文")
    assert len(bus_a.history_since(None)) == 1
    assert bus_b.history_since(None) == []


# —— 3. 事件 ID 与补发语义 ————————————————————————————


def test_two_buses_have_distinct_opaque_event_ids():
    """事件 ID 必须含实例启动标识：两个总线的首个 ID 不同。"""
    bus_a = EventBus()
    bus_b = EventBus()
    first_a = bus_a.publish(job_id="j1", kind="x", status="queued")
    first_b = bus_b.publish(job_id="j1", kind="x", status="queued")

    assert first_a.event_id != first_b.event_id
    assert first_a.event_id != "evt-1", "不得退回可撞旧历史的 evt-N"
    assert bus_a.instance_id != bus_b.instance_id
    # 旧实例的 ID 不能命中新实例的历史
    assert bus_b.history_since(first_a.event_id) == []
    _, _, backlog, recognized = bus_b.subscribe_with_backlog(first_a.event_id)
    assert recognized is False
    assert backlog == []


def test_known_last_event_id_replays_only_later_events():
    bus = EventBus()
    first = bus.publish(job_id="j1", kind="x", status="queued")
    second = bus.publish(job_id="j2", kind="x", status="running")
    third = bus.publish(job_id="j3", kind="x", status="succeeded")

    assert [e.event_id for e in bus.history_since(first.event_id)] == [
        second.event_id,
        third.event_id,
    ]
    _, _, backlog, recognized = bus.subscribe_with_backlog(first.event_id)
    assert recognized is True
    assert [e.event_id for e in backlog] == [second.event_id, third.event_id]


def test_sync_changed_sse_frame_shape():
    """命名帧的字段与形状：只含水位，不含正文。"""
    bus = EventBus()
    event = bus.publish_sync_changed(epoch="ep-1", head_seq=7)
    frame = event.to_sse()
    assert frame.startswith(f"id: {event.event_id}\n")
    assert "event: sync_changed\n" in frame
    payload = json.loads(frame.split("data: ", 1)[1].strip())
    assert payload == {"epoch": "ep-1", "head_seq": 7}
    for forbidden in ("body", "prompt", "answer", "text", "cookie", "token"):
        assert forbidden not in payload


def test_resync_frame_has_no_id_and_carries_reason():
    bus = EventBus()
    frame = ResyncRequiredEvent(reason="history_gap").to_sse(epoch="ep-1", head_seq=3)
    assert "event: resync_required\n" in frame
    assert not frame.startswith("id:")
    payload = json.loads(frame.split("data: ", 1)[1].strip())
    assert payload == {"epoch": "ep-1", "head_seq": 3, "reason": "history_gap"}


# —— 4. 有界溢出与跨线程突发 ————————————————————————————


def test_full_queue_yields_named_resync_marker():
    """队列满时不得静默丢弃：必须留下一个命名恢复标记。"""
    bus = EventBus()
    sub_id, queue = bus.subscribe()
    for i in range(120):
        bus.publish(job_id=f"j{i}", kind="x", status="queued")

    assert queue.qsize() == 100
    items = _drain(queue)
    markers = [item for item in items if isinstance(item, ResyncRequiredEvent)]
    assert markers, "队列溢出必须留下恢复标记"
    assert markers[0].reason == "queue_overflow"
    bus.unsubscribe(sub_id)


def test_cross_thread_burst_stays_bounded():
    """消费者循环暂停期间的跨线程突发必须有界，并合并成恢复标记。"""
    async def scenario():
        bus = EventBus()
        sub_id, queue = bus.subscribe()

        def worker() -> None:
            for i in range(5000):
                bus.publish(job_id=f"j{i}", kind="x", status="queued")

        thread = threading.Thread(target=worker)
        thread.start()
        # 故意占住消费者所在线程的事件循环：跨线程投递只能进暂存区
        time.sleep(0.3)
        thread.join()
        pending = len(bus._subscribers[sub_id].pending)
        await asyncio.sleep(0.1)  # 让排空回调执行
        return bus, sub_id, queue, pending

    bus, sub_id, queue, pending = asyncio.run(scenario())
    try:
        assert pending <= 100, f"跨线程待投递暂存必须有界：{pending}"
        assert queue.qsize() <= 100
        items = _drain(queue)
        markers = [item for item in items if isinstance(item, ResyncRequiredEvent)]
        assert markers, "突发超限必须合并成恢复标记"
        assert markers[0].reason == "queue_overflow"
    finally:
        bus.unsubscribe(sub_id)


def test_publish_to_closed_consumer_loop_does_not_fail():
    """订阅方事件循环已关闭时，发布不得失败。

    这里只证明"发布不失败"。订阅是否被自动清理由下面的用例单独证明
    （test_closed_consumer_loop_auto_releases_subscription）；本用例末尾的
    退订只是测试自身的 bookkeeping。
    """
    bus = EventBus()

    async def scenario():
        sub_id, queue = bus.subscribe()
        return sub_id, queue

    sub_id, queue = asyncio.run(scenario())
    # 事件循环已经结束：跨线程投递会失败，但 publish 必须照常返回
    event = bus.publish(job_id="j1", kind="x", status="queued")
    assert event.job_id == "j1"
    bus.unsubscribe(sub_id)


def test_closed_consumer_loop_auto_releases_subscription():
    """订阅方的 loop 关闭后，订阅必须被自动清理（不靠手动退订证明）。

    旧实现只在投递失败时清空暂存，订阅者仍留在订阅表里：订阅数不归零，
    一个永远收不到事件的订阅者一直占着名额。
    """
    bus = EventBus()

    async def scenario():
        sub_id, queue = bus.subscribe()
        return sub_id, queue, bus._subscribers[sub_id]

    sub_id, queue, sub = asyncio.run(scenario())
    assert bus.subscriber_count == 1

    # 事件循环已经结束：跨线程投递会失败，但 publish 必须照常返回
    event = bus.publish(job_id="j1", kind="x", status="queued")
    assert event.job_id == "j1"

    assert bus.subscriber_count == 0, "关闭的 loop 的订阅必须被自动移除"
    assert not sub.pending, "关闭的订阅不得留下待投递积压"
    assert sub.wakeup_scheduled is False, "关闭的订阅不得留下待调度回调"
    assert sub.closed is True


def test_closed_loop_cleanup_keeps_other_subscriptions():
    """清理一个失效订阅不得误删同一时刻新注册的其他订阅。"""
    bus = EventBus()

    async def scenario():
        sub_id, queue = bus.subscribe()
        return sub_id, queue

    dead_id, dead_queue = asyncio.run(scenario())

    live_id, live_queue = bus.subscribe()
    assert bus.subscriber_count == 2

    bus.publish(job_id="j1", kind="x", status="queued")

    assert bus.subscriber_count == 1, "只应清理真正失效的那个订阅"
    assert live_id in bus._subscribers, "新注册的订阅不得被误删"
    assert dead_id not in bus._subscribers
    assert len(_drain(live_queue)) == 1, "活着的订阅照常收到事件"
    bus.unsubscribe(live_id)


class _RacingLoop:
    """模拟"暂存之后、投递之前 loop 被关闭"的竞态。

    asyncio 的 ``call_soon_threadsafe`` 在 loop 关闭后抛 RuntimeError。这里让
    ``is_closed()`` 先返回 False（暂存阶段还活着），再让投递抛错，复现那条
    真实竞态：事件已经进入投递暂存，投递目标却已经关闭。
    """

    def is_closed(self) -> bool:
        return False

    def call_soon_threadsafe(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("Event loop is closed")


def test_loop_closed_between_staging_and_dispatch_releases_subscription():
    """投递窗口内 loop 关闭：订阅必须被自动清理，不留在订阅表里。"""
    bus = EventBus()

    async def scenario():
        sub_id, queue = bus.subscribe()
        return sub_id, queue, bus._subscribers[sub_id]

    sub_id, queue, sub = asyncio.run(scenario())
    sub.loop = _RacingLoop()

    event = bus.publish(job_id="j1", kind="x", status="queued")
    assert event.job_id == "j1", "投递失败不得让发布失败"

    assert bus.subscriber_count == 0, "投递失败的订阅必须被自动清理"
    assert not sub.pending, "不得留下待投递积压"
    assert sub.wakeup_scheduled is False, "不得留下待调度回调"
    assert sub.closed is True


# —— 5. SSE 真实输出 ————————————————————————————————————


def test_sse_requires_session(tmp_path):
    app = create_app(db_path=tmp_path / "auth.db", auth_password="pw")
    with TestClient(app) as client:
        client.app.state.job_worker.stop()
        response = client.get("/api/events")
        assert response.status_code == 401


def test_sse_emits_named_sync_changed_frame(tmp_path):
    """真实 SSE 输出：事件名、JSON 字段、无正文。"""
    app = create_app(db_path=tmp_path / "sse-sync.db", auth_password="pw")
    with TestClient(app) as client:
        client.app.state.job_worker.stop()
        client.post("/api/login", json={"password": "pw"})
        token = app.state.db.create_session()["token"]

        body = asyncio.run(
            _collect_sse(
                app,
                token,
                target="event: sync_changed",
                action=lambda: app.state.db.insert_diary("2026-10-21", "合成正文"),
            )
        )

    assert "event: sync_changed" in body
    payload = None
    for block in body.split("\n\n"):
        if "event: sync_changed" in block:
            payload = json.loads(
                block.split("data: ", 1)[1].strip()
            )
    assert payload is not None
    assert set(payload) <= {"epoch", "head_seq", "run_id"}
    assert isinstance(payload["epoch"], str) and payload["epoch"]
    assert isinstance(payload["head_seq"], int) and payload["head_seq"] >= 0
    assert "合成正文" not in body, "提示帧不得带正文"


def test_sse_named_resync_for_unknown_last_event_id(tmp_path):
    """未知/淘汰的 Last-Event-ID 必须先发命名恢复帧（带真实水位、不带 id）。"""
    app = create_app(db_path=tmp_path / "sse-resync.db", auth_password="pw")
    with TestClient(app) as client:
        client.app.state.job_worker.stop()
        client.post("/api/login", json={"password": "pw"})
        token = app.state.db.create_session()["token"]
        app.state.db.insert_diary("2026-10-21", "合成正文")
        epoch, head_seq = _committed_watermark(app.state.db)

        body = asyncio.run(
            _collect_sse(
                app,
                token,
                target="event: resync_required",
                last_event_id="evt-deadbeefdeadbeef",
            )
        )

    assert "event: resync_required" in body
    assert ": resync-required" in body, "旧端兼容注释必须保留"
    for block in body.split("\n\n"):
        if "event: resync_required" in block:
            assert not block.startswith("id:"), "控制帧不得伪造游标"
            payload = json.loads(block.split("data: ", 1)[1].strip())
            assert payload["reason"] == "history_gap"
            assert payload["epoch"] == epoch
            assert payload["head_seq"] == head_seq


def test_missing_metadata_row_yields_no_watermark_and_creates_nothing(tmp_path):
    """缺 metadata 行时不输出伪水位，也不创建行、不触发冷 bootstrap。"""
    from server.plugins.writing import _read_committed_watermark
    from server.sync.repository import SyncRepository

    database = Database(tmp_path / "no-metadata.db")
    database._conn.execute("DELETE FROM sync_metadata")
    database._conn.commit()
    assert int(database._conn.execute("SELECT COUNT(*) FROM sync_metadata").fetchone()[0]) == 0

    def explode(*args: Any, **kwargs: Any):
        raise AssertionError("控制帧路径不得触发冷 bootstrap")

    original = SyncRepository.ensure_read_model
    SyncRepository.ensure_read_model = explode  # type: ignore[method-assign]
    try:
        assert _read_committed_watermark(database) is None
    finally:
        SyncRepository.ensure_read_model = original  # type: ignore[method-assign]

    assert (
        int(database._conn.execute("SELECT COUNT(*) FROM sync_metadata").fetchone()[0]) == 0
    ), "控制帧不得创建 metadata 行"


# —— 7. 送达顺序必须等于事件 ID 顺序 ————————————————————


class _PausingBus(EventBus):
    """把第一次发布停在"已分配事件 ID、尚未投递"的窗口。

    旧实现把投递放在锁外：分配 ID 与进入投递暂存之间存在窗口，两个发布
    线程逆调度时会把**后**分配的 ID 先送达订阅者。客户端按先收到（较晚）
    的 ID 重连，服务端只补发该 ID 之后的历史，于是更早的同步提示既不在
    补发区间里、也没有恢复标记——静默漏掉。修复后分配与暂存同属一个临界
    区，这个窗口不再存在。
    """

    def __init__(self) -> None:
        super().__init__()
        self.paused = threading.Event()
        self.resume = threading.Event()
        self._pause_next = True

    def _dispatch(self, *args: Any, **kwargs: Any) -> Any:
        if self._pause_next:
            self._pause_next = False
            self.paused.set()
            if not self.resume.wait(10.0):
                raise AssertionError("测试未放行发布线程")
        return super()._dispatch(*args, **kwargs)


def test_worker_and_loop_publishes_keep_event_id_order():
    """worker 线程先发布、订阅者自己的循环线程后发布：送达顺序 = ID 顺序。

    旧实现里同 loop 的发布直接入队、绕过跨线程暂存：订阅者先收到 id2，
    客户端再按 id2 重连时 history_since 只补 id2 之后的历史，id1 静默丢失。
    """
    async def scenario():
        bus = EventBus()
        sub_id, queue = bus.subscribe()  # 订阅发生在运行中的循环里
        published = threading.Event()

        def worker():
            bus.publish_sync_changed(epoch="ep-1", head_seq=11)
            published.set()

        thread = threading.Thread(target=worker)
        thread.start()
        # 阻塞循环线程：排空回调不可能在下面这次发布之前执行
        assert published.wait(10.0), "worker 未完成发布"
        bus.publish(job_id="j1", kind="extract", status="running")
        thread.join()
        deadline = time.time() + 5.0
        while queue.qsize() < 2 and time.time() < deadline:
            await asyncio.sleep(0.01)
        return bus, sub_id, queue

    bus, sub_id, queue = asyncio.run(scenario())
    try:
        delivered = _drain(queue)
        assert len(delivered) == 2, delivered
        assert isinstance(delivered[0], SyncChangedEvent), "先发布的同步提示必须先送达"
        assert isinstance(delivered[1], JobEvent)
        assert [e.event_id for e in delivered] == [
            e.event_id for e in bus.history_since(None)
        ], "送达顺序必须等于事件 ID（历史）顺序"
        # 客户端按最后收到的 ID 重连：服务端只补发其后的历史。
        assert bus.history_since(delivered[-1].event_id) == []
        # 更早的同步提示必须已在断线前送达（它不在补发区间里）。
        assert isinstance(delivered[0], SyncChangedEvent)
    finally:
        bus.unsubscribe(sub_id)


def test_two_worker_publishes_keep_event_id_order():
    """两个发布线程逆调度时，送达顺序仍必须等于事件 ID 顺序。"""
    bus = _PausingBus()
    sub_id, queue = bus.subscribe()  # 同步订阅：没有跨线程唤醒

    def first_worker():
        bus.publish_sync_changed(epoch="ep-1", head_seq=11)

    thread = threading.Thread(target=first_worker)
    thread.start()
    assert bus.paused.wait(10.0), "第一次发布没有进入投递窗口"
    # 第二次发布在第一次的投递之前完成：后分配的 ID 会先被送达（旧实现）
    bus.publish(job_id="j1", kind="extract", status="running")
    bus.resume.set()
    thread.join()

    delivered = _drain(queue)
    assert len(delivered) == 2, delivered
    assert [e.event_id for e in delivered] == [
        e.event_id for e in bus.history_since(None)
    ], "送达顺序必须等于事件 ID（历史）顺序"
    assert isinstance(delivered[0], SyncChangedEvent)
    bus.unsubscribe(sub_id)


def test_sse_delivers_sync_hint_before_later_job_event(tmp_path):
    """真实 SSE：先发布的同步提示必须先于后发布的任务事件送达。

    客户端按最后收到的 ID 重连；若后发布的事件先到，客户端按它重连时不会
    补发更早的同步提示，也没有恢复标记——静默漏掉。
    """
    app = create_app(db_path=tmp_path / "sse-order.db", auth_password="pw")
    with TestClient(app) as client:
        client.app.state.job_worker.stop()
        client.post("/api/login", json={"password": "pw"})
        token = app.state.db.create_session()["token"]
        bus = app.state.event_bus
        published = threading.Event()

        def worker():
            bus.publish_sync_changed(epoch="ep-1", head_seq=3)
            published.set()

        def action():
            thread = threading.Thread(target=worker)
            thread.start()
            assert published.wait(10.0), "worker 未完成发布"
            bus.publish(job_id="j1", kind="extract", status="running")

        body = asyncio.run(
            _collect_sse(app, token, target="event: job", action=action)
        )

    assert "event: sync_changed" in body
    assert body.index("event: sync_changed") < body.index("event: job")


# —— 8. 提示水位必须是真实已提交水位 ————————————————————


def test_notification_watermark_is_committed_watermark_after_reclaim_and_restore(
    tmp_path, monkeypatch
):
    """旧日志回收 → 完整备份/恢复 → 新业务写：提示水位 = 真实已提交水位。

    完整备份的白名单不含 ``sqlite_sequence``：恢复库的 AUTOINCREMENT 计数
    从头开始，新插入的 seq 可能远小于恢复回来的 published_seq。此时真实
    水位仍是旧值（旧库回收全部日志后 published_seq 不回退），用组内最大
    seq 冒充会让客户端拿偏小的水位去对账。
    """
    from server.sync import journal as journal_module
    from server.sync import retention
    from server.sync.repository import SyncRepository

    base = datetime(2026, 10, 18, 12, 0, 0, tzinfo=timezone.utc)
    clock = [base]
    monkeypatch.setattr(journal_module, "_now_iso", lambda: clock[0].isoformat())
    monkeypatch.setattr(retention, "_now", lambda: clock[0])

    source = Database(tmp_path / "source.db")
    try:
        repo = SyncRepository(source)
        assert repo.ensure_read_model()["ready"]
        source.insert_diary("2026-10-18", "合成正文")
        source.insert_diary("2026-10-17", "第二篇合成正文")
        reclaimed = int(
            source._conn.execute(
                "SELECT published_seq FROM sync_metadata WHERE id=1"
            ).fetchone()[0]
        )
        assert reclaimed >= 2, "本用例要求保留水位至少为 2"

        # 旧日志回收：超过保留窗口的完整事务组被物理淘汰，水位不回退
        clock[0] = base + timedelta(days=91)
        assert retention.maintain(source) is not None, "回收维护没有触发"
        assert (
            source._conn.execute("SELECT COUNT(*) FROM sync_changes").fetchone()[0] == 0
        ), "旧日志没有被回收"
        assert (
            int(
                source._conn.execute(
                    "SELECT published_seq FROM sync_metadata WHERE id=1"
                ).fetchone()[0]
            )
            == reclaimed
        ), "回收不得回退已发布水位"
        backup = source.full_backup()
    finally:
        source.close()

    restored = Database(tmp_path / "restored.db")
    try:
        restored.restore_backup(backup)
        assert (
            restored._conn.execute("SELECT COUNT(*) FROM sync_changes").fetchone()[0]
            == 0
        )
        assert (
            int(
                restored._conn.execute(
                    "SELECT published_seq FROM sync_metadata WHERE id=1"
                ).fetchone()[0]
            )
            == reclaimed
        ), "恢复必须带回真实水位"
        # 备份白名单不含 sqlite_sequence：AUTOINCREMENT 计数没有随包恢复
        assert (
            restored._conn.execute(
                "SELECT COUNT(*) FROM sqlite_sequence WHERE name='sync_changes'"
            ).fetchone()[0]
            == 0
        ), "本用例要求 AUTOINCREMENT 计数未被恢复"

        bus = EventBus()
        bind_sync_notifications(restored, bus)
        sub_id, queue = bus.subscribe()
        restored.insert_diary("2026-10-19", "恢复后的新正文")

        delivered = _drain(queue)
        assert len(delivered) == 1, delivered
        event = delivered[0]
        assert isinstance(event, SyncChangedEvent)
        new_seq = int(
            restored._conn.execute("SELECT MAX(seq) FROM sync_changes").fetchone()[0]
        )
        assert new_seq < reclaimed, "本用例要求新 seq 小于保留水位"
        committed = int(
            restored._conn.execute(
                "SELECT published_seq FROM sync_metadata WHERE id=1"
            ).fetchone()[0]
        )
        assert committed == reclaimed
        assert event.head_seq == committed, "提示水位必须是真实已提交水位"
        bus.unsubscribe(sub_id)
    finally:
        restored.close()


def test_notification_watermark_matches_committed_metadata_on_normal_write(tmp_path):
    """普通正控：没有恢复/回收时，提示水位同样等于真实已提交水位。"""
    database = Database(tmp_path / "normal-watermark.db")
    bus = EventBus()
    bind_sync_notifications(database, bus)
    sub_id, queue = bus.subscribe()

    database.insert_diary("2026-10-21", "合成正文")

    delivered = _drain(queue)
    assert len(delivered) == 1
    event = delivered[0]
    assert isinstance(event, SyncChangedEvent)
    epoch, head_seq = _committed_watermark(database)
    assert (event.epoch, event.head_seq) == (epoch, head_seq)
    bus.unsubscribe(sub_id)


# —— 9. 只读恢复 metadata 的兼容性 ————————————————————


def _break_metadata(database: Database, **columns: Any) -> None:
    """直接改坏 metadata 行（模拟不兼容或损坏的恢复库）。"""
    assignments = ", ".join(f"{name}=?" for name in columns)
    database._conn.execute(
        f"UPDATE sync_metadata SET {assignments} WHERE id=1", tuple(columns.values())
    )
    database._conn.commit()


def test_read_committed_watermark_rejects_incompatible_metadata(tmp_path):
    """缺行/坏版本/无效身份都不得给出伪水位。"""
    from server.plugins.writing import _read_committed_watermark

    database = Database(tmp_path / "incompatible.db")
    database.insert_diary("2026-10-21", "合成正文")
    assert _read_committed_watermark(database) is not None, "正控：真实行必须给出水位"

    _break_metadata(database, contract_version="pensieve-mobile-sync/999")
    assert _read_committed_watermark(database) is None, "坏版本不得给出水位"

    _break_metadata(database, contract_version="pensieve-mobile-sync/1", server_id="")
    assert _read_committed_watermark(database) is None, "缺 server_id 不得给出水位"

    _break_metadata(database, server_id="srv-x", owner_id="someone-else")
    assert _read_committed_watermark(database) is None, "他空间 owner 不得给出水位"

    _break_metadata(database, owner_id="pensieve", epoch="")
    assert _read_committed_watermark(database) is None, "缺 epoch 不得给出水位"

    database._conn.execute("DELETE FROM sync_metadata")
    database._conn.commit()
    assert _read_committed_watermark(database) is None, "缺行不得给出水位"


def test_read_committed_watermark_survives_read_failure(tmp_path):
    """读取异常不得抛出，也不得给出伪水位。"""
    from server.plugins.writing import _read_committed_watermark

    class _Boom:
        def execute(self, *args: Any, **kwargs: Any):
            raise sqlite3.OperationalError("synthetic metadata read failure")

    database = Database(tmp_path / "read-fail.db")
    original = database._conn
    database._conn = _Boom()
    try:
        assert _read_committed_watermark(database) is None
    finally:
        database._conn = original


def _sse_app_with_metadata(tmp_path, name: str):
    app = create_app(db_path=tmp_path / name, auth_password="pw")
    return app


def test_sse_ends_and_unsubscribes_when_metadata_row_missing(tmp_path):
    """缺 metadata 行：结束流、不输出伪水位、生产路径清理订阅。"""
    app = _sse_app_with_metadata(tmp_path, "sse-missing-meta.db")
    with TestClient(app) as client:
        client.app.state.job_worker.stop()
        client.post("/api/login", json={"password": "pw"})
        token = app.state.db.create_session()["token"]
        app.state.db.insert_diary("2026-10-21", "合成正文")
        app.state.db._conn.execute("DELETE FROM sync_metadata")
        app.state.db._conn.commit()

        body = asyncio.run(
            _collect_sse_until_end(app, token, last_event_id="evt-unknown-id")
        )
        assert "event: resync_required" not in body, "缺行不得输出伪水位"
        assert app.state.event_bus.subscriber_count == 0, "流结束必须退订"


def test_sse_ends_and_unsubscribes_when_metadata_version_incompatible(tmp_path):
    """不兼容的协议版本：结束流、不输出伪水位、生产路径清理订阅。"""
    app = _sse_app_with_metadata(tmp_path, "sse-bad-version.db")
    with TestClient(app) as client:
        client.app.state.job_worker.stop()
        client.post("/api/login", json={"password": "pw"})
        token = app.state.db.create_session()["token"]
        app.state.db.insert_diary("2026-10-21", "合成正文")
        _break_metadata(app.state.db, contract_version="pensieve-mobile-sync/999")

        body = asyncio.run(
            _collect_sse_until_end(app, token, last_event_id="evt-unknown-id")
        )
        assert "event: resync_required" not in body, "不兼容不得输出伪水位"
        assert app.state.event_bus.subscriber_count == 0, "流结束必须退订"


def test_sse_ends_and_unsubscribes_when_metadata_identity_invalid(tmp_path):
    """无效身份：结束流、不输出伪水位、生产路径清理订阅。"""
    app = _sse_app_with_metadata(tmp_path, "sse-bad-identity.db")
    with TestClient(app) as client:
        client.app.state.job_worker.stop()
        client.post("/api/login", json={"password": "pw"})
        token = app.state.db.create_session()["token"]
        app.state.db.insert_diary("2026-10-21", "合成正文")
        _break_metadata(app.state.db, server_id="", owner_id="")

        body = asyncio.run(
            _collect_sse_until_end(app, token, last_event_id="evt-unknown-id")
        )
        assert "event: resync_required" not in body, "无效身份不得输出伪水位"
        assert app.state.event_bus.subscriber_count == 0, "流结束必须退订"


def test_sse_ends_and_unsubscribes_when_metadata_read_fails(tmp_path):
    """读取异常：结束流、不输出伪水位、生产路径清理订阅。"""
    app = _sse_app_with_metadata(tmp_path, "sse-read-fail.db")
    with TestClient(app) as client:
        client.app.state.job_worker.stop()
        client.post("/api/login", json={"password": "pw"})
        token = app.state.db.create_session()["token"]
        app.state.db.insert_diary("2026-10-21", "合成正文")

        class _FailingMetadata:
            """只在读 sync_metadata 时失败的真实连接包装。"""

            def __init__(self, real: Any) -> None:
                self._real = real

            def __getattr__(self, name: str) -> Any:
                return getattr(self._real, name)

            def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
                if "sync_metadata" in sql:
                    raise sqlite3.OperationalError("synthetic metadata read failure")
                return self._real.execute(sql, *args, **kwargs)

        app.state.db._conn = _FailingMetadata(app.state.db._conn)
        body = asyncio.run(
            _collect_sse_until_end(app, token, last_event_id="evt-unknown-id")
        )
        assert "event: resync_required" not in body, "读取异常不得输出伪水位"
        assert app.state.event_bus.subscriber_count == 0, "流结束必须退订"


# —— 10. 补充验证 ——————————————————————————————————————


def test_flush_failure_publishes_nothing_and_keeps_rollback(tmp_path):
    """真实回填故障：零事件，业务回滚语义原样。"""
    database = Database(tmp_path / "flush-fail.db")
    bus = EventBus()
    bind_sync_notifications(database, bus)
    sub_id, queue = bus.subscribe()

    database._conn.execute(FLUSH_FAILURE_TRIGGER)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            database.insert_diary("2026-10-21", "合成正文")
    finally:
        database._conn.execute("DROP TRIGGER probe_flush_failure")
        database._commit()

    assert _drain(queue) == [], "收尾失败不得发出提示"
    assert bus.history_since(None) == []
    assert database.get_diary_by_date("2026-10-21") is None, "收尾失败必须整事务回滚"

    # 故障移除后同一条路径照常提交并发提示
    database.insert_diary("2026-10-22", "第二次")
    assert len(_drain(queue)) == 1
    bus.unsubscribe(sub_id)


def test_release_failure_publishes_nothing_and_keeps_rollback(tmp_path):
    """真实 RELEASE 故障：零事件，业务回滚语义原样。"""
    database = Database(tmp_path / "release-fail.db")
    bus = EventBus()
    bind_sync_notifications(database, bus)
    sub_id, queue = bus.subscribe()

    def deny_release(action, first, second, database, source):
        if action == sqlite3.SQLITE_SAVEPOINT and first == "RELEASE":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    database._conn.set_authorizer(deny_release)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            database.insert_diary("2026-10-21", "合成正文")
    finally:
        database._conn.set_authorizer(None)

    assert _drain(queue) == [], "提交点失败不得发出提示"
    assert bus.history_since(None) == []
    assert database.get_diary_by_date("2026-10-21") is None, "提交点失败必须回滚"
    bus.unsubscribe(sub_id)


def test_fact_extraction_failure_publishes_nothing_but_keeps_maintenance(
    tmp_path, monkeypatch
):
    """事实提取异常：零事件、不落回滚分支、维护仍执行。"""
    from server.sync import journal as journal_module

    database = Database(tmp_path / "facts-fail.db")
    bus = EventBus()
    bind_sync_notifications(database, bus)
    sub_id, queue = bus.subscribe()
    ran: list[bool] = []
    monkeypatch.setattr(database, "_run_maintenance", lambda: ran.append(True))

    def boom(self):
        raise RuntimeError("synthetic fact extraction failure")

    monkeypatch.setattr(journal_module.SyncJournal, "commit_facts", boom)
    database.insert_diary("2026-10-21", "合成正文")

    assert _drain(queue) == [], "事实提取失败不得发出伪水位"
    assert ran == [True], "维护仍须执行"
    assert database.get_diary_by_date("2026-10-21") is not None, "业务已提交"
    bus.unsubscribe(sub_id)


def test_sse_queue_overflow_emits_named_resync_without_further_publish(tmp_path):
    """真实 SSE 队列溢出：即使不再发布，也必须看到命名恢复帧。"""
    app = create_app(db_path=tmp_path / "sse-overflow.db", auth_password="pw")
    with TestClient(app) as client:
        client.app.state.job_worker.stop()
        client.post("/api/login", json={"password": "pw"})
        token = app.state.db.create_session()["token"]
        bus = app.state.event_bus
        # 先有真实已提交水位，命名恢复帧才带得出真实 epoch/head_seq
        app.state.db.insert_diary("2026-10-21", "合成正文")

        def action():
            for i in range(200):
                bus.publish(job_id=f"j{i}", kind="extract", status="queued")

        body = asyncio.run(
            _collect_sse(app, token, target="event: resync_required", action=action)
        )

    assert "event: resync_required" in body
    payload = None
    for block in body.split("\n\n"):
        if "event: resync_required" in block:
            payload = json.loads(block.split("data: ", 1)[1].strip())
    assert payload is not None
    assert payload["reason"] == "queue_overflow"
    assert isinstance(payload["epoch"], str) and payload["epoch"]
    assert isinstance(payload["head_seq"], int) and payload["head_seq"] >= 0
    assert "合成正文" not in body, "恢复帧不得带正文"


async def _drive_lifespan(app: Any, *, after_startup: Any = None) -> list[dict[str, Any]]:
    """直接驱动 ASGI lifespan 协议：启动失败会收到 lifespan.startup.failed。

    不依赖测试客户端对 lifespan 的包装：这里要核的是应用自己的解绑路径。

    ``after_startup`` 在 startup 完成之后、shutdown 之前执行（由应用发出的
    ``lifespan.startup.complete`` 驱动）：用来核对"关闭前绑定仍生效、关闭后
    已解绑"的时序——不能在关闭之后再断言绑定还活着。
    """
    scope = {"type": "lifespan", "asgi": {"version": "3.0", "spec_version": "2.3"}}
    messages: list[dict[str, Any]] = []
    state = {"phase": "startup"}

    async def receive():
        if state["phase"] == "startup":
            state["phase"] = "shutdown"
            return {"type": "lifespan.startup"}
        return {"type": "lifespan.shutdown"}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)
        if after_startup is not None and message.get("type") == "lifespan.startup.complete":
            after_startup()

    await app(scope, receive, send)
    return messages


def test_lifespan_unbinds_on_startup_failure_and_on_shutdown(tmp_path):
    """启动异常与正常关闭都必须解绑；关闭前绑定必须仍然生效。

    时序是这里的关键：绑定在 lifespan 期间生效、shutdown 后解绑。旧断言在
    shutdown **之后**要求收到一条提示，正确实现必然失败——那不是"解绑生效"
    的证据，只是把断言写在了错误的时序上。
    """
    app = create_app(db_path=tmp_path / "lifespan.db", auth_password="pw")
    database = app.state.db
    bus = app.state.event_bus

    def boom() -> None:
        raise RuntimeError("synthetic startup failure")

    app.state.job_worker.start = boom
    with pytest.raises((RuntimeError, BaseExceptionGroup)):
        asyncio.run(_drive_lifespan(app))

    # 启动失败后不得再收到提示（绑定已解绑）
    sub_id, queue = bus.subscribe()
    database.insert_diary("2026-10-21", "合成正文")
    assert _drain(queue) == [], "启动失败后不得继续推送"
    bus.unsubscribe(sub_id)

    # 正常关闭：关闭前绑定生效（收到真实提示），关闭后解绑（不再推送）
    app2 = create_app(db_path=tmp_path / "lifespan-ok.db", auth_password="pw")
    bus2 = app2.state.event_bus
    sub_id, queue = bus2.subscribe()
    during: list[int] = []

    def write_during_startup() -> None:
        app2.state.db.insert_diary("2026-10-21", "关闭前的正文")
        during.append(len(_drain(queue)))

    messages = asyncio.run(_drive_lifespan(app2, after_startup=write_during_startup))
    assert [m["type"] for m in messages] == [
        "lifespan.startup.complete",
        "lifespan.shutdown.complete",
    ]
    assert during == [1], "关闭前绑定必须生效：收到一条真实提示"

    app2.state.db.insert_diary("2026-10-22", "关闭后的正文")
    assert _drain(queue) == [], "关闭后不得继续推送"
    bus2.unsubscribe(sub_id)


def test_sse_disconnect_releases_subscription_in_production_path(tmp_path):
    """生产清理路径：SSE 断开后订阅数归零。

    关闭事件循环的用例只能证明"发布不失败"，不能证明生产会自动清理；真正
    的退订在 SSE 生成器的 finally 里，这里走真实 SSE 断开路径核对。
    """
    app = create_app(db_path=tmp_path / "sse-cleanup.db", auth_password="pw")
    with TestClient(app) as client:
        client.app.state.job_worker.stop()
        client.post("/api/login", json={"password": "pw"})
        token = app.state.db.create_session()["token"]
        bus = app.state.event_bus

        def action():
            bus.publish(job_id="j1", kind="extract", status="queued")

        body = asyncio.run(_collect_sse(app, token, target="event: job", action=action))

        assert "event: job" in body
        assert bus.subscriber_count == 0, "SSE 断开后订阅必须归零"


# —— 11. 通知事实的读取隔离 ————————————————————————————————


def test_watermark_read_failure_keeps_business_committed_and_maintenance(
    tmp_path, monkeypatch
):
    """通知事实的读取失败不得回滚业务：正文在、维护跑了、零提示。

    故障落在**实际新增的那条水位 SELECT** 上（真实连接代理，其余连接与
    事务行为照常），不是 patch 掉 commit_facts 自证：旧实现里这条 SELECT 在
    flush 内无条件执行，读失败会让整个业务事务回滚、提交后维护也被取消。
    """
    database = Database(tmp_path / "watermark-read-fail.db")
    bus = EventBus()
    bind_sync_notifications(database, bus)
    sub_id, queue = bus.subscribe()
    ran: list[bool] = []
    monkeypatch.setattr(database, "_run_maintenance", lambda: ran.append(True))

    proxy = _WatermarkSelectProxy(database._conn, fail=True)
    database._conn = proxy
    database.insert_diary("2026-10-21", "合成正文")

    assert proxy.failures == 1, "故障必须落在实际新增的那条水位 SELECT 上"
    assert proxy.calls == 1, "只应读 metadata 单行一次"
    assert database.get_diary_by_date("2026-10-21") is not None, "业务必须已提交"
    assert ran == [True], "提交后维护必须照常执行"
    assert _drain(queue) == [], "事实读取失败不得发出伪水位"
    assert bus.history_since(None) == [], "不得在历史里留下假提示"
    bus.unsubscribe(sub_id)


def test_no_listener_performs_no_watermark_read(tmp_path):
    """没有绑定监听者时不得为通知多读一次 metadata。"""
    database = Database(tmp_path / "no-listener.db")
    proxy = _WatermarkSelectProxy(database._conn)
    database._conn = proxy

    database.insert_diary("2026-10-21", "合成正文")

    assert proxy.calls == 0, "无监听者不得新增通知相关的读"
    assert database.get_diary_by_date("2026-10-21") is not None


def test_transaction_without_changes_performs_no_watermark_read(tmp_path):
    """无变化的事务不得为通知多读一次 metadata。"""
    database = Database(tmp_path / "no-changes.db")
    bus = EventBus()
    bind_sync_notifications(database, bus)
    sub_id, queue = bus.subscribe()
    proxy = _WatermarkSelectProxy(database._conn)
    database._conn = proxy

    with database.transaction():
        database.get_diary_by_date("2026-10-21")

    assert proxy.calls == 0, "无变化的事务不得新增通知相关的读"
    assert _drain(queue) == []
    assert bus.history_since(None) == []
    bus.unsubscribe(sub_id)


def test_listener_reads_watermark_once_and_gets_one_event(tmp_path):
    """正控：有变化且已绑定监听者时只读那一次，并发出一条真实提示。"""
    database = Database(tmp_path / "listener-read.db")
    bus = EventBus()
    bind_sync_notifications(database, bus)
    sub_id, queue = bus.subscribe()
    proxy = _WatermarkSelectProxy(database._conn)
    database._conn = proxy

    database.insert_diary("2026-10-21", "合成正文")

    assert proxy.calls == 1, "有变化且已绑定监听者时才读那一次"
    delivered = _drain(queue)
    assert len(delivered) == 1, delivered
    assert isinstance(delivered[0], SyncChangedEvent)
    # 用独立连接核真实已提交水位（不经过代理，避免污染上面的计数）
    raw = sqlite3.connect(tmp_path / "listener-read.db")
    try:
        row = raw.execute(
            "SELECT epoch, published_seq FROM sync_metadata WHERE id=1"
        ).fetchone()
    finally:
        raw.close()
    assert (delivered[0].epoch, delivered[0].head_seq) == (str(row[0]), int(row[1]))
    bus.unsubscribe(sub_id)


def test_published_seq_write_failure_still_rolls_back(tmp_path):
    """真实 flush 写失败仍然必须回滚：水位读回被移走不等于放宽提交语义。

    故障落在推进 published_seq 的那次真实 UPDATE 上（紧邻被移走的那条读）：
    通知事实的读失败可以隔离，**提交路径的写失败不可以**。
    """
    database = Database(tmp_path / "published-seq-fail.db")
    bus = EventBus()
    bind_sync_notifications(database, bus)
    sub_id, queue = bus.subscribe()

    database._conn.execute(PUBLISHED_SEQ_FAILURE_TRIGGER)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            database.insert_diary("2026-10-21", "合成正文")
    finally:
        database._conn.execute("DROP TRIGGER probe_published_seq_failure")
        database._commit()

    assert _drain(queue) == [], "收尾失败不得发出提示"
    assert bus.history_since(None) == []
    assert database.get_diary_by_date("2026-10-21") is None, "收尾失败必须整事务回滚"
    bus.unsubscribe(sub_id)


# —— 12. 水位类型的真实校验 ————————————————————————————————


def _metadata_connection(published_seq: Any) -> Any:
    """真实 SQLite 连接：published_seq 可空（模拟损坏/异构的恢复库）。"""
    from server.sync.schema import CONTRACT_VERSION, DEFAULT_OWNER

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE sync_metadata ("
        " id INTEGER PRIMARY KEY CHECK (id = 1),"
        " contract_version TEXT NOT NULL,"
        " server_id TEXT NOT NULL,"
        " owner_id TEXT NOT NULL,"
        " epoch TEXT NOT NULL,"
        " published_seq INTEGER,"
        " cursor_floor INTEGER NOT NULL DEFAULT 0,"
        " created_at TEXT NOT NULL,"
        " updated_at TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO sync_metadata(id, contract_version, server_id, owner_id, epoch,"
        " published_seq, cursor_floor, created_at, updated_at)"
        " VALUES (1, ?, ?, ?, ?, ?, 0, 't', 't')",
        (CONTRACT_VERSION, "srv-x", DEFAULT_OWNER, "ep-1", published_seq),
    )
    return conn


class _MetadataOnlyDatabase:
    """只提供水位读取所需最小接口的持有者（真实 SQLite 连接）。"""

    def __init__(self, conn: Any) -> None:
        self._lock = threading.Lock()
        self._conn = conn


def test_watermark_types_are_validated_against_real_sqlite_values():
    """非法水位类型不得被强转伪装成合法值；合法 0 与正常整数照常接受。

    ``int()`` 强转会把非严格 INTEGER 列里的小数截断成整数（``int(3.7)==3``）、
    把字符串与 None 一起伪装成合法水位——那会让客户端拿着一个假水位去对账。
    """
    from server.plugins.writing import _read_committed_watermark

    for bad in (3.7, "seven", None, -1):
        conn = _metadata_connection(bad)
        try:
            assert _read_committed_watermark(_MetadataOnlyDatabase(conn)) is None, bad
        finally:
            conn.close()

    for good in (0, 12):
        conn = _metadata_connection(good)
        try:
            watermark = _read_committed_watermark(_MetadataOnlyDatabase(conn))
            assert watermark == ("ep-1", good), watermark
        finally:
            conn.close()


def test_invalid_watermark_type_publishes_nothing_but_keeps_business(tmp_path):
    """损坏的 metadata（水位类型非法）：不发提示，业务照常提交。"""
    database = Database(tmp_path / "bad-seq.db")
    bus = EventBus()
    bind_sync_notifications(database, bus)
    sub_id, queue = bus.subscribe()

    database.insert_diary("2026-10-21", "合成正文")
    assert len(_drain(queue)) == 1, "正控：合法水位必须发提示"

    # Keep the malformed watermark above the real journal seqs appended below.
    bad_watermark = 10_000.5
    database._conn.execute("UPDATE sync_metadata SET published_seq=? WHERE id=1", (bad_watermark,))
    database._conn.commit()
    database.insert_diary("2026-10-22", "第二天")
    actual = database._conn.execute("SELECT published_seq FROM sync_metadata WHERE id=1").fetchone()["published_seq"]
    assert isinstance(actual, float) and actual == bad_watermark, "fault must survive the business commit"

    assert _drain(queue) == [], "非法水位不得发出伪水位"
    assert database.get_diary_by_date("2026-10-22") is not None, "业务照常提交"
    bus.unsubscribe(sub_id)


def test_sse_ends_without_fake_watermark_when_metadata_type_is_invalid(tmp_path):
    """非法水位类型：结束流、不输出伪水位、生产路径清理订阅。"""
    app = _sse_app_with_metadata(tmp_path, "sse-bad-type.db")
    with TestClient(app) as client:
        client.app.state.job_worker.stop()
        client.post("/api/login", json={"password": "pw"})
        token = app.state.db.create_session()["token"]
        app.state.db.insert_diary("2026-10-21", "合成正文")
        app.state.db._conn.execute(
            "UPDATE sync_metadata SET published_seq=3.7 WHERE id=1"
        )
        app.state.db._conn.commit()

        body = asyncio.run(
            _collect_sse_until_end(app, token, last_event_id="evt-unknown-id")
        )
        assert "event: resync_required" not in body, "非法水位不得输出伪水位"
        assert app.state.event_bus.subscriber_count == 0, "流结束必须退订"
