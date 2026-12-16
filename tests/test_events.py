"""事件总线与 SSE：发布、历史补发、订阅。"""

from __future__ import annotations

import asyncio
import json
import threading
import time

from server.events import EventBus, ResyncRequiredEvent, SyncChangedEvent


def test_publish_and_subscribe():
    bus = EventBus()
    sub_id, queue = bus.subscribe()
    bus.publish(job_id="j1", kind="extract", status="running", revision_id="r1")
    event = queue.get_nowait()
    assert event.job_id == "j1"
    assert event.status == "running"
    assert event.revision_id == "r1"
    bus.unsubscribe(sub_id)
    assert bus.subscriber_count == 0


def test_history_since():
    bus = EventBus()
    e1 = bus.publish(job_id="j1", kind="extract", status="queued")
    e2 = bus.publish(job_id="j1", kind="extract", status="running")
    e3 = bus.publish(job_id="j1", kind="extract", status="succeeded")
    # 无 last_event_id → 全量
    assert len(bus.history_since(None)) == 3
    # 从 e1 之后 → e2, e3
    after = bus.history_since(e1.event_id)
    assert [e.event_id for e in after] == [e2.event_id, e3.event_id]


def test_sse_format():
    bus = EventBus()
    event = bus.publish(job_id="j1", kind="extract", status="succeeded")
    sse = event.to_sse()
    assert sse.startswith(f"id: {event.event_id}\n")
    assert "event: job\n" in sse
    assert '"status":"succeeded"' in sse.replace(" ", "")


def test_slow_consumer_does_not_block():
    bus = EventBus()
    sub_id, queue = bus.subscribe()
    # 填满队列（maxsize=100）
    for i in range(110):
        bus.publish(job_id=f"j{i}", kind="x", status="queued")
    # 发布不抛异常，队列被限流
    assert queue.qsize() == 100
    bus.unsubscribe(sub_id)


def test_publish_from_worker_thread_defers_to_subscriber_loop():
    """worker 线程 publish 时不得直接写订阅方的 asyncio.Queue。

    asyncio.Queue 跨线程 put_nowait 不保证唤醒：必须经 call_soon_threadsafe
    回到订阅方的事件循环执行。此处断言线程 join 之后、事件循环尚未让出控制权
    之前，队列仍为空——旧实现会立即可读。
    """

    async def scenario():
        bus = EventBus()
        sub_id, queue = bus.subscribe()
        thread = threading.Thread(
            target=lambda: bus.publish(job_id="j-thread", kind="extract", status="running")
        )
        thread.start()
        thread.join()
        assert queue.qsize() == 0, "跨线程投递不应直接落队列"
        await asyncio.sleep(0)  # 让事件循环处理 call_soon_threadsafe 回调
        return bus, sub_id, queue

    bus, sub_id, queue = asyncio.run(scenario())
    try:
        assert queue.get_nowait().job_id == "j-thread"
    finally:
        bus.unsubscribe(sub_id)
    assert bus.subscriber_count == 0


# —— T21-A：不透明事件 ID、命名提示帧与有界溢出 ————————————


def test_event_ids_are_instance_scoped_and_opaque():
    """事件 ID 必须含实例启动标识：重启归零的 evt-N 会撞上旧进程的历史。"""
    bus_a = EventBus()
    bus_b = EventBus()
    first_a = bus_a.publish(job_id="j1", kind="extract", status="queued")
    first_b = bus_b.publish(job_id="j1", kind="extract", status="queued")

    assert first_a.event_id != first_b.event_id
    assert first_a.event_id != "evt-1"
    assert first_a.event_id.startswith("evt-")
    # 旧实例的 ID 不能命中新实例的历史
    assert bus_b.history_since(first_a.event_id) == []
    _, _, backlog, recognized = bus_b.subscribe_with_backlog(first_a.event_id)
    assert recognized is False
    assert backlog == []


def test_sync_changed_frame_only_carries_watermark():
    bus = EventBus()
    event = bus.publish_sync_changed(epoch="ep-1", head_seq=12)
    frame = event.to_sse()
    assert "event: sync_changed\n" in frame
    assert frame.startswith(f"id: {event.event_id}\n")
    payload = json.loads(frame.split("data: ", 1)[1].strip())
    assert payload == {"epoch": "ep-1", "head_seq": 12}


def test_resync_required_frame_has_no_event_id():
    frame = ResyncRequiredEvent(reason="queue_overflow").to_sse(epoch="ep-1", head_seq=4)
    assert "event: resync_required\n" in frame
    assert not frame.startswith("id:")
    payload = json.loads(frame.split("data: ", 1)[1].strip())
    assert payload == {"epoch": "ep-1", "head_seq": 4, "reason": "queue_overflow"}


def test_overflowing_queue_keeps_a_resync_marker():
    """满队列不得静默丢弃：丢最旧的一条，换成一个命名恢复标记。"""
    bus = EventBus()
    sub_id, queue = bus.subscribe()
    for i in range(120):
        bus.publish(job_id=f"j{i}", kind="x", status="queued")

    assert queue.qsize() == 100
    items = []
    while not queue.empty():
        items.append(queue.get_nowait())
    markers = [item for item in items if isinstance(item, ResyncRequiredEvent)]
    assert markers, "溢出后必须能看到恢复标记"
    assert markers[0].reason == "queue_overflow"
    bus.unsubscribe(sub_id)


def test_cross_thread_staging_is_bounded():
    """跨线程只保留一个待调度唤醒，暂存区有明确上限。"""

    async def scenario():
        bus = EventBus()
        sub_id, queue = bus.subscribe()

        def worker():
            for i in range(3000):
                bus.publish(job_id=f"j{i}", kind="x", status="queued")

        thread = threading.Thread(target=worker)
        thread.start()
        time.sleep(0.3)  # 占住消费者线程的事件循环
        thread.join()
        pending = len(bus._subscribers[sub_id].pending)
        await asyncio.sleep(0.1)
        return bus, sub_id, queue, pending

    bus, sub_id, queue, pending = asyncio.run(scenario())
    try:
        assert pending <= 100, f"待投递暂存必须有界：{pending}"
        assert queue.qsize() <= 100
    finally:
        bus.unsubscribe(sub_id)


def test_sync_changed_event_enters_history_for_backlog():
    """同步提示也进历史：新订阅者能靠 Last-Event-ID 补发。"""
    bus = EventBus()
    event = bus.publish_sync_changed(epoch="ep-1", head_seq=3)
    assert isinstance(event, SyncChangedEvent)
    assert [e.event_id for e in bus.history_since(event.event_id)] == []
    _, _, backlog, recognized = bus.subscribe_with_backlog(None)
    assert recognized is True
    assert [e.event_id for e in backlog] == [event.event_id]
