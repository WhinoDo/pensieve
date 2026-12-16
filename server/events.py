"""进程内任务事件总线：SSE `/api/events` 的后端。

每个订阅者是一个队列；任务状态变化时广播。不持久化事件历史——
前端刷新后用 `/api/jobs/{id}` 快照对账，断线重连靠 Last-Event-ID 语义
或安全回退到查询。

除旧的 ``event: job`` 外，本模块还承载两类**提示**事件：

- ``sync_changed``：一次已提交的同步变化，只带真实水位与 epoch，提示客户端
  重新读取权威状态。它不是同步日志本身，也不是业务成功回执；
- ``resync_required``：失联恢复信号（``history_gap`` / ``queue_overflow``），
  接收方按既有快照、游标协议重新对账，不因通知清空本地库。

事件 ID 是不透明串：每个总线实例带一个高熵启动标识。重启归零的 ``evt-N``
会撞上旧进程的历史，让“已知 ID 只补发之后历史”变成静默丢事件。

**送达顺序必须等于事件 ID 顺序。** 客户端按最后收到的 ID 重连时，服务端只补发
该 ID 之后的历史；若“先分配的 ID”反而后送达，客户端就会先拿到较新的 ID、
再按它重连，于是较早的事件既不在补发区间里、也没有恢复标记——静默漏掉同步提示。
因此分配 ID、进历史、进入每订阅者的投递暂存必须在同一个临界区里完成，
任何线程（包括订阅者自己的事件循环线程）都走同一条有序投递路径。
"""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

# 保留最近事件供新订阅者快速对账（有限环形缓冲）
_HISTORY_SIZE = 50
# 每个订阅者的队列槽位
_QUEUE_SIZE = 100
# 跨线程待投递暂存上限：突发超限合并为一个 resync 标记，不把无界积压转移到
# 事件循环回调或另一个列表。
_PENDING_LIMIT = 100


@dataclass
class JobEvent:
    event_id: str
    job_id: str
    kind: str
    status: str
    revision_id: str | None = None
    error_code: str | None = None
    created_at: str = ""

    def to_sse(self) -> str:
        payload = {
            "event_id": self.event_id,
            "job_id": self.job_id,
            "kind": self.kind,
            "status": self.status,
            "revision_id": self.revision_id,
            "error_code": self.error_code,
            "created_at": self.created_at,
        }
        return (
            f"id: {self.event_id}\n"
            f"event: job\n"
            f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
        )


@dataclass(frozen=True)
class SyncChangedEvent:
    """一次已提交的同步变化提示。

    只含真实水位：``epoch`` 是本次事务的主体世代，``head_seq`` 是本次提交
    真正落库的 ``sync_metadata.published_seq``。不含正文、来源文本、错误原文
    或任何凭据。``run_id`` 只有在真实核过映射时才填，否则省略。
    """

    event_id: str
    epoch: str
    head_seq: int
    run_id: str | None = None

    def to_sse(self) -> str:
        payload: dict[str, Any] = {"epoch": self.epoch, "head_seq": int(self.head_seq)}
        if self.run_id:
            payload["run_id"] = self.run_id
        return (
            f"id: {self.event_id}\n"
            f"event: sync_changed\n"
            f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
        )


@dataclass(frozen=True)
class ResyncRequiredEvent:
    """恢复信号：不带 ``id``（不伪造一个未进入历史的游标）。

    水位不在这里固化：内部控制标记可以不携带数据库信息，实际输出时由
    绑定实例现读真实、已提交的 epoch/head_seq；读不到就不输出这一帧。
    """

    reason: str

    def to_sse(self, *, epoch: str, head_seq: int) -> str:
        payload = {
            "epoch": epoch,
            "head_seq": int(head_seq),
            "reason": self.reason,
        }
        return (
            f"event: resync_required\n"
            f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
        )


# 进历史的提示事件（可被 Last-Event-ID 定位）
HintEvent = JobEvent | SyncChangedEvent
# 队列里还可能有恢复标记（无 id，不进历史）
QueueEvent = HintEvent | ResyncRequiredEvent


def _running_loop() -> asyncio.AbstractEventLoop | None:
    """当前线程的运行中事件循环；无（如同步调用/worker 线程）返回 None。"""
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _offer(queue: asyncio.Queue, event: QueueEvent) -> None:
    """入队；满队列时用一个恢复标记占住可读槽位，不静默丢弃。

    慢消费者被丢的那一条不能就此消失：丢最旧的一条，换成一个
    ``resync_required`` 标记，客户端按既有协议重新对账。连续溢出仍然有界，
    且队列里始终至少留着一个恢复标记。
    """
    try:
        queue.put_nowait(event)
        return
    except asyncio.QueueFull:
        pass
    try:
        queue.get_nowait()
    except asyncio.QueueEmpty:
        pass
    try:
        queue.put_nowait(ResyncRequiredEvent(reason="queue_overflow"))
    except asyncio.QueueFull:
        pass


class _Subscriber:
    """一个订阅者：队列、所属事件循环与跨线程待投递暂存。

    ``pending`` 是**唯一**的投递顺序来源：不论发布者是不是该订阅者的事件
    循环线程，事件都先按顺序进入这里，再由订阅者循环里的一个排空回调送进
    队列。绕过暂存直接写队列（哪怕写队列的线程就是循环线程）会让后分配的
    事件 ID 先于先分配的送达，破坏“送达顺序 == ID 顺序”。

    ``loop`` 为 None 表示同步订阅（没有运行中的事件循环）：此时没有跨线程
    唤醒问题，直接入队即可。

    ``closed`` 标记这个订阅者已经被移出订阅表（退订，或它的投递目标事件
    循环已经关闭）：排空回调再到达时直接空转，不再往队列里塞东西。
    """

    __slots__ = ("sub_id", "queue", "loop", "pending", "wakeup_scheduled", "closed")

    def __init__(self, sub_id: str, loop: asyncio.AbstractEventLoop | None) -> None:
        self.sub_id = sub_id
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=_QUEUE_SIZE)
        self.loop = loop
        self.pending: deque[QueueEvent] = deque()
        self.wakeup_scheduled = False
        self.closed = False


class EventBus:
    """线程安全的进程内事件总线。

    publish() 可能在 worker 线程被调用，而订阅者的 asyncio.Queue 归属
    订阅方所在的事件循环线程——asyncio.Queue 不是线程安全的，跨线程直接
    put_nowait 无法保证唤醒。因此这里记录每个订阅者的事件循环，入队一律
    经由 call_soon_threadsafe 回到该循环执行；订阅时若无运行循环（同步调用
    场景，如单测）则退化为直接入队。

    跨线程投递只保留**一个**待调度唤醒：待投递暂存有明确上限，超限合并成
    一个恢复标记。既不把无界积压转移到事件循环回调，也不静默丢掉慢消费者
    本应看到的变化。

    无论发布来自哪个线程，事件都按同一条有序路径进入每个订阅者：分配 ID、
    进历史、进投递暂存在同一个临界区里完成，送达顺序因此恒等于事件 ID
    顺序（见模块注释：送达乱序会让客户端按 ID 重连时静默漏事件）。

    订阅方的事件循环一旦关闭，这个订阅者就再也收不到投递：投递路径会把它
    移出订阅表（有界清暂存），订阅数随之归零——不靠调用方记得退订，也不
    等待一个已经关闭的 loop。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: dict[str, _Subscriber] = {}
        self._history: deque[HintEvent] = deque(maxlen=_HISTORY_SIZE)
        self._seq = 0
        # 每个实例的启动标识：事件 ID 必须是含高熵实例标识的不透明串。
        self._instance_id = uuid.uuid4().hex

    # —— 事件 ID ————————————————————————————————————————

    def _next_event_id(self) -> str:
        """不透明事件 ID：实例启动标识 + 递增序号（必须在锁内调用）。"""
        self._seq += 1
        return f"evt-{self._instance_id}-{self._seq}"

    @property
    def instance_id(self) -> str:
        """本实例的启动标识（高熵、进程内唯一）。"""
        return self._instance_id

    # —— 发布 ————————————————————————————————————————————

    def publish(
        self,
        *,
        job_id: str,
        kind: str,
        status: str,
        revision_id: str | None = None,
        error_code: str | None = None,
    ) -> JobEvent:
        from datetime import datetime, timezone

        with self._lock:
            event = JobEvent(
                event_id=self._next_event_id(),
                job_id=job_id,
                kind=kind,
                status=status,
                revision_id=revision_id,
                error_code=error_code,
                created_at=datetime.now(timezone.utc).isoformat(),
            )
            self._history.append(event)
            subscribers = list(self._subscribers.values())
            # 分配 ID、进历史、进每订阅者的有序暂存同属一个临界区：拆开做
            # 会让“后分配的 ID”越过“先分配的 ID”先送达订阅者。
            to_wake = self._stage_locked(subscribers, event)
        self._dispatch(to_wake)
        return event

    def publish_sync_changed(
        self, *, epoch: str, head_seq: int, run_id: str | None = None
    ) -> SyncChangedEvent:
        """广播一次已提交的同步变化提示（只含水位，不含正文）。"""
        with self._lock:
            event = SyncChangedEvent(
                event_id=self._next_event_id(),
                epoch=str(epoch),
                head_seq=int(head_seq),
                run_id=run_id,
            )
            self._history.append(event)
            subscribers = list(self._subscribers.values())
            to_wake = self._stage_locked(subscribers, event)
        self._dispatch(to_wake)
        return event

    def publish_resync_required(self, *, reason: str) -> ResyncRequiredEvent:
        """广播恢复信号：不进历史、不占 id（不伪造一个未进入历史的游标）。"""
        event = ResyncRequiredEvent(reason=reason)
        with self._lock:
            subscribers = list(self._subscribers.values())
            to_wake = self._stage_locked(subscribers, event)
        self._dispatch(to_wake)
        return event

    # —— 投递 ————————————————————————————————————————————

    def _stage_locked(
        self, subscribers: list[_Subscriber], event: QueueEvent
    ) -> list[_Subscriber]:
        """把事件按顺序放进每个订阅者的投递暂存（必须在锁内调用）。

        返回需要唤醒的订阅者：每个订阅者最多一个待唤醒回调，待投递暂存与
        队列都有明确上限。

        同步订阅（没有运行中的事件循环）没有跨线程唤醒问题，直接在锁内入队
        ——同一把锁保证入队顺序与事件 ID 顺序一致。

        订阅方的事件循环已经关闭时，这个订阅者再也收不到投递：事件由
        history 快照兜底，这里直接把它移出订阅表（有界清暂存），不能留着
        一个永远收不到事件的订阅者白占名额，也不能去等一个已经关闭的 loop。
        """
        to_wake: list[_Subscriber] = []
        for sub in subscribers:
            if sub.loop is None:
                _offer(sub.queue, event)
                continue
            if sub.loop.is_closed():
                self._drop_subscriber_locked(sub)
                continue
            if len(sub.pending) >= _PENDING_LIMIT:
                # 突发超限：旧通知合并成一个恢复标记，客户端重新对账。
                sub.pending.clear()
                sub.pending.append(ResyncRequiredEvent(reason="queue_overflow"))
            else:
                sub.pending.append(event)
            if not sub.wakeup_scheduled:
                sub.wakeup_scheduled = True
                to_wake.append(sub)
        return to_wake

    def _dispatch(self, to_wake: list[_Subscriber]) -> None:
        """唤醒已暂存事件的订阅者（必须在锁外调用）。

        每个订阅者只保留一个待调度唤醒：待投递暂存有上限，超限合并成恢复
        标记，既不把无界积压转移到事件循环回调，也不静默丢掉慢消费者本应
        看到的变化。
        """
        for sub in to_wake:
            try:
                sub.loop.call_soon_threadsafe(self._drain, sub)
            except RuntimeError:
                # 订阅方事件循环已关闭（含 call_soon_threadsafe 与关闭并发的
                # 竞态）：这个订阅者不会再收到投递，事件由 history 快照兜底。
                # 在同一把锁下移除**这个**订阅者并有界清暂存：不删掉别的
                # 订阅者，也不等待一个已经关闭的 loop。
                with self._lock:
                    self._drop_subscriber_locked(sub)

    def _drop_subscriber_locked(self, sub: _Subscriber) -> None:
        """在同一把锁下移除**这个**订阅者，并有界清空它的暂存。

        身份校验（订阅表里登记的确实是这个对象）：只能删掉真正对应的那个
        订阅，不能误删同一时刻新注册的另一个订阅者。
        """
        if self._subscribers.get(sub.sub_id) is sub:
            del self._subscribers[sub.sub_id]
        sub.pending.clear()
        sub.wakeup_scheduled = False
        sub.closed = True

    def _drain(self, sub: _Subscriber) -> None:
        """在订阅者所属事件循环里把暂存事件放进队列（有界、保序）。"""
        with self._lock:
            if sub.closed:
                return
            pending = list(sub.pending)
            sub.pending.clear()
            sub.wakeup_scheduled = False
        for event in pending:
            _offer(sub.queue, event)

    # —— 订阅 ————————————————————————————————————————————

    def subscribe(self) -> tuple[str, asyncio.Queue]:
        """注册订阅者，返回 (subscription_id, queue)。"""
        # 全长 uuid：截短到 8 位 hex 只有 32 bit 熵，碰撞会静默顶掉既有订阅者
        sub_id = uuid.uuid4().hex
        sub = _Subscriber(sub_id, _running_loop())
        with self._lock:
            self._subscribers[sub_id] = sub
        return sub_id, sub.queue

    def unsubscribe(self, sub_id: str) -> None:
        with self._lock:
            sub = self._subscribers.get(sub_id)
            if sub is not None:
                # 退订后不再有待投递事件：释放暂存，排空回调到达时是空转。
                self._drop_subscriber_locked(sub)

    def _history_since_locked(self, last_event_id: str | None) -> tuple[list[HintEvent], bool]:
        """在持有 self._lock 时取增量历史。返回 (事件, last_event_id 是否可识别)。"""
        events = list(self._history)
        if not last_event_id:
            return events, True
        for i, ev in enumerate(events):
            if ev.event_id == last_event_id:
                return events[i + 1 :], True
        # 带 id 但已不在环形缓冲里（淘汰/进程重启）：不能把整段旧历史当增量
        # 重放（客户端会重复收到已处理事件）。
        return [], False

    def subscribe_with_backlog(
        self, last_event_id: str | None = None
    ) -> tuple[str, asyncio.Queue, list[HintEvent], bool]:
        """原子地注册订阅者并返回补发积压。

        在同一把锁下"先取历史、再注册订阅者"，因此：
          - 注册前发布的事件只会出现在积压里（当时还不是订阅者）
          - 注册后发布的事件只会出现在队列里（当时历史已取走）
        两者不重叠，调用方无需再按 event_id 去重。

        第四个返回值表示 last_event_id 是否仍可识别；为 False 时积压为空，
        调用方应改用 `/api/jobs/{id}` 快照对账，并发出命名恢复帧。
        """
        sub_id = uuid.uuid4().hex
        sub = _Subscriber(sub_id, _running_loop())
        with self._lock:
            backlog, recognized = self._history_since_locked(last_event_id)
            self._subscribers[sub_id] = sub
        return sub_id, sub.queue, backlog, recognized

    def history_since(self, last_event_id: str | None) -> list[HintEvent]:
        with self._lock:
            events, _recognized = self._history_since_locked(last_event_id)
        return events

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)


def bind_sync_notifications(database: Any, bus: EventBus) -> Callable[[], None]:
    """把某个 Database 实例的提交后事实接到总线；返回解绑函数。

    绑定的是**具体 Database 实例**：测试库、备份库、隔离 bootstrap 副本没有
    绑定，它们的变化不会进入当前应用的 SSE。解绑只移除这一个回调，不影响
    别的实例后续注册。
    """
    def _on_commit(epoch: str, head_seq: int) -> None:
        bus.publish_sync_changed(epoch=epoch, head_seq=head_seq)

    database.add_commit_listener(_on_commit)
    return lambda: database.remove_commit_listener(_on_commit)


# 全局总线实例（app.state.event_bus 也可引用同一对象）
_default_bus = EventBus()


def get_default_bus() -> EventBus:
    return _default_bus
