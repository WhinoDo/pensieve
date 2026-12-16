"""T14 Step5：变化日志与快照副本的保留/回收（真实资源门槛）。

冻结契约（``docs/contracts/android-sync-v1.md`` §7）：

- 变化日志保留 **90 天或每空间 256 MiB，先到者按完整事务组淘汰**，不留下半个
  组；被淘汰窗口的旧游标明确 ``cursor_expired``；
- 快照 TTL 30 分钟，过期副本必须**物理回收**，不能只把 status 改成 expired 就
  继续占磁盘；同时最多 2 个**仍可读取**的快照（新建的 open + 已 complete 的
  都算），淘汰副本按同一策略物理清理；
- 淘汰只删变化日志/同步副本行，不删仍可被当前投影、有效快照或窗口内增量引用
  的固定版本详情；无引用后的同步详情副本可回收，永久墓碑/日期 generation/
  映射/最小回执证明永不在这里删除。

维护有三个生产可达入口：新建快照前、真实业务写入**提交并释放业务锁之后**，
以及 HTTP 读侧进入（``state``/``changes``）；应用启动另有一次性恢复入口
（``startup_recovery``）。只看 ``changes`` 或没有新业务写时也会真实回收，不靠
“读时拒绝 TTL”代替物理清理。

准入与单轮工作量都有明确上限：

- 变化日志真实 UTF-8 字节来自 ``sync_log_accounting``（迁移 8 的同事务触发器
  账本），查询 O(1)，不再在物理库 >256 MiB 时每次提交 ``SUM`` 全部日志；
- 是否超期/过期用 ``(owner_id, seq)`` 与快照到期索引各取一行判断；
- 一轮 ``sweep`` 按**完整事务组边界**淘汰日志（单轮有组数/字节上限，且行数
  预算在整组结束后判断，不会因最旧组过大而永久卡住），快照副本与无引用详情
  也各有单轮预算；没做完时准入条件仍然成立，下一次触发继续。

无引用详情回收不再靠“每轮扫一遍详情表”发现候选：淘汰日志/物理删快照时把
涉及过的版本登记进 ``sync_gc_candidates``，维护轮按固定预算逐条复核引用。因此
单轮 SQL 工作量与详情总量无关，剩余候选通过 ``pending_detail_candidates`` 让
准入门槛在 ``state``/``changes``/启动/新快照上继续为真，不靠新业务写或新快照
“吵醒”回收。

字节计费口径与账本一致：只算变化行 ``projection_json``/``tombstone_json`` 的
真实 UTF-8 字节；SQLite 页/索引与实际磁盘由 D3 执行器单独测量，不混作一项。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from . import details as detail_store
from .repository import SyncRepository
from .schema import READ_MODEL_VERSION

CHANGES_RETENTION_DAYS = 90
CHANGES_RETENTION_BYTES = 256 * 1024 * 1024

# 单轮明确上限：避免一次维护把整库日志/详情读进 Python 或长时间持有业务锁。
# 组不可拆，行数预算在整组边界后判断（见 ``_evict_groups``）。
_MAX_SCAN_ROWS = 20_000
_MAX_EVICT_GROUPS = 2_048
_MAX_ROUND_BYTES = 64 * 1024 * 1024
# 无引用详情的单轮候选上限：队列里每条候选只做一次主键命中判定。
_MAX_DETAIL_ROWS = 512
# 过期/失效快照副本的单轮物理清理上限（剩余由后续轮继续）。
_MAX_EXPIRED_SNAPSHOTS = 8
# 快照副本与退休 stage 共享清理预算（spec §8/§23）：一个事务 ≤200 个候选键、
# ≤512 KiB；跨父、跨表递减，快照优先。快照计投影/墓碑 UTF-8 字节，不含外置
# detail_bytes 提示；stage 计所有列的真实字节（含详情正文）。超限 stage 首行
# 只在本事务尚未清理任何行时单独删除，避免永久零进展。
_MAX_COPY_ROWS = 200
_MAX_COPY_BYTES = 512 * 1024
# 页迁移与逻辑行清理分开限额；不在业务回执内重建整个文件。
_MAX_RECLAIM_PAGES = 128

# 投影/墓碑列的真实 UTF-8 字节数：SQLite 的 ``LENGTH(TEXT)`` 返回字符数，
# 中文/emoji 会低估实际占用。与迁移 8 触发器里的表达式逐字一致。
_BLOB_BYTES = "LENGTH(CAST(COALESCE({column}, '') AS BLOB))"
_PAYLOAD_BYTES_SQL = _BLOB_BYTES.format(column="projection_json") + (
    " + " + _BLOB_BYTES.format(column="tombstone_json")
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.isoformat()


def _thresholds() -> tuple[int, int]:
    """当前保留策略（日志上限/字节上限），在调用时读取以便策略可注入。"""
    return max(1, int(CHANGES_RETENTION_DAYS)), int(CHANGES_RETENTION_BYTES)


def changes_bytes(conn, owner_id: str) -> int:
    """当前日志投影/墓碑真实 UTF-8 字节（触发器账本，O(1)）。"""
    row = conn.execute(
        "SELECT bytes FROM sync_log_accounting WHERE owner_id=?", (owner_id,)
    ).fetchone()
    return int(row["bytes"]) if row is not None else 0


def maintenance_due(db, *, now: datetime | None = None) -> bool:
    """有界门槛检查：只有确实超期/超限/有过期副本才值得跑一次完整 sweep。

    - 旧 v2–v6 恢复在首次 bootstrap 之前（``read_model_version`` 未就绪）没有
      可回收的读模型，直接跳过；
    - 最旧变化行早于保留窗口时到期（``idx_sync_changes_owner_seq`` 取首行）；
    - 任一快照副本已过期/已失效时必须物理回收；
    - 日志字节超过上限：直接读迁移 8 的账本，不再全表 ``SUM`` 或依赖数据库
      物理大小（库大但日志小时不该每写一次就全扫）；
    - 有界 GC 队列还有未处理候选：一轮只处理有限条，剩下的必须继续准入，
      不能因为触发它的日志/副本已经清完就不再进来（否则旧详情永远滞留）。
    - 已发布且没有任何构建认领时，退休 stage 继续按快照剩余预算回收。
    - 同一保护条件下，INCREMENTAL 文件的空闲页每次最多回收 128 页。

    整个判断只做 O(1)/索引查询，不写库；调用方负责持有 ``db._lock``。
    """
    moment = now or _now()
    row = db._conn.execute(
        "SELECT owner_id, epoch, read_model_version FROM sync_metadata WHERE id=1"
    ).fetchone()
    if row is None or int(row["read_model_version"] or 0) < READ_MODEL_VERSION:
        return False
    owner_id = row["owner_id"]
    keep_days, max_bytes = _thresholds()
    cutoff = _iso(moment - timedelta(days=keep_days))
    oldest = db._conn.execute(
        "SELECT committed_at FROM sync_changes WHERE owner_id=? ORDER BY seq LIMIT 1",
        (owner_id,),
    ).fetchone()
    if oldest is not None and str(oldest["committed_at"]) < cutoff:
        return True
    if db._conn.execute(
        "SELECT 1 FROM sync_snapshots WHERE owner_id=?"
        " AND (status IN ('expired','invalidated') OR expires_at<=?) LIMIT 1",
        (owner_id, _iso(moment)),
    ).fetchone() is not None:
        return True
    if detail_store.pending_detail_candidates(db._conn, owner_id=owner_id):
        return True
    return changes_bytes(db._conn, owner_id) > max_bytes or _retired_stage_pending(
        db._conn, owner_id=owner_id, epoch=row["epoch"]
    ) or _reclaimable_pages(db._conn, owner_id=owner_id, epoch=row["epoch"]) > 0


def _unclaimed_ready(conn, *, owner_id: str, epoch: str) -> bool:
    """逻辑删除/页迁移共用保护；未知或过期认领也保留。"""
    from . import bootstrap

    metadata = conn.execute(
        "SELECT owner_id, epoch, read_model_version FROM sync_metadata WHERE id=1"
    ).fetchone()
    if metadata is None or (metadata["owner_id"], metadata["epoch"],
                            metadata["read_model_version"]) != (owner_id, epoch, READ_MODEL_VERSION):
        return False
    return conn.execute(
        "SELECT 1 FROM sync_runtime_state WHERE key=?", (bootstrap.CLAIM_KEY,)
    ).fetchone() is None


def _retired_stage_pending(conn, *, owner_id: str, epoch: str) -> bool:
    """只回收已发布且无人认领的完整 stage。"""
    from . import bootstrap

    if not _unclaimed_ready(conn, owner_id=owner_id, epoch=epoch):
        return False
    names = ",".join("?" for _ in bootstrap.STAGE_TABLES)
    if conn.execute(
        f"SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN ({names})",
        bootstrap.STAGE_TABLES,
    ).fetchone()[0] != len(bootstrap.STAGE_TABLES):
        return False
    return any(conn.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone() is not None
               for table in bootstrap.STAGE_TABLES)


def _reclaimable_pages(conn, *, owner_id: str, epoch: str) -> int:
    """旧 NONE/FULL 布局不触发新维护，不在此处执行全库 VACUUM。"""
    if not _unclaimed_ready(conn, owner_id=owner_id, epoch=epoch):
        return 0
    if conn.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
        return 0
    return int(conn.execute("PRAGMA freelist_count").fetchone()[0])


def _drain_retired_stage(conn, *, owner_id: str, epoch: str, max_rows: int,
                         max_bytes: int, guarantee_progress: bool) -> tuple[int, int]:
    """调用方先取得 SQLite 写边界；复核身份/认领后使用快照的剩余预算。"""
    from . import bootstrap

    if max_rows <= 0 or not _retired_stage_pending(conn, owner_id=owner_id, epoch=epoch):
        return 0, 0
    removed, freed = 0, 0
    for suffix, (columns, _) in bootstrap._STAGE_LAYOUT.items():
        table = f"sync_stage_{suffix}"
        payload = " + ".join(_BLOB_BYTES.format(column=f'"{column}"') for column in columns)
        rows = _bounded_copy_batch(
            conn, f'SELECT rowid AS stage_rowid, ({payload}) AS payload_bytes FROM "{table}" ORDER BY rowid',
            (), max_rows=max_rows - removed, max_bytes=max_bytes - freed,
            guarantee_progress=guarantee_progress and removed == 0,
        )
        if not rows:
            if conn.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone() is not None:
                break
            continue
        placeholders = ",".join("?" for _ in rows)
        deleted = conn.execute(f'DELETE FROM "{table}" WHERE rowid IN ({placeholders})',
                               [row["stage_rowid"] for row in rows]).rowcount
        if deleted != len(rows):
            raise RuntimeError("retired stage cleanup did not delete the selected rows")
        removed += deleted
        freed += sum(int(row["payload_bytes"]) for row in rows)
        if removed >= max_rows or freed >= max_bytes:
            break
    return removed, freed


def maintain(db, *, now: datetime | None = None) -> dict[str, int] | None:
    """生产维护入口；未命中门槛时不做任何写。

    维护需要共享 SQLite 连接，必须自己拿锁：业务写入在**释放**自己的事务锁
    之后才触发这里（``Database.transaction`` 的同步 finally），但**仍在同一次
    业务调用返回之前**——因此它不被算在业务事务的临界区里（不会把业务写锁
    拉长），却确实计在业务方法/HTTP 回执的总耗时内。D3 的写延迟要按“业务写 +
    后置有界维护”一起看，不能声称回执不含维护；反过来维护持锁时间也被单轮
    工作量上限约束，不把同步重活塞进业务提交的关键区。

    返回 ``sweep`` 的计数字典；未运行返回 ``None``。维护失败由调用方决定是否
    上报（业务写已经提交，不能因此让调用方以为写失败）。
    """
    moment = now or _now()
    with db._lock:
        if not maintenance_due(db, now=moment):
            return None
        return sweep(db, now=moment)


def startup_recovery(db, *, now: datetime | None = None) -> dict[str, int] | None:
    """应用启动时的一次性回收入口（旧副本/超限日志不等到下一次写）。"""
    try:
        return maintain(db, now=now)
    except Exception:  # noqa: BLE001 - 启动回收失败不能阻止服务起读
        import logging

        logging.getLogger(__name__).exception("同步维护启动回收失败")
        return None


def sweep(
    db,
    *,
    now: datetime | None = None,
    keep_days: int | None = None,
    max_bytes: int | None = None,
) -> dict[str, int]:
    """回收过期快照、退休 stage、超期/超限的完整变化组与无引用详情副本。

    返回计数字典（``snapshots`` / ``snapshot_items`` / ``groups`` / ``changes`` /
    ``details`` / ``detail_sources`` / ``stage_rows`` / ``stage_bytes`` /
    ``reclaimed_pages`` / ``more_work``），便于 D3 资源测量核对，
    不用“响应有上限”冒充磁盘门槛。

    无引用详情不按主键扫全表：淘汰日志/删副本时把涉及过的版本登记进
    ``sync_gc_candidates``，这里只按固定预算处理队列，剩余候选由
    ``more_work``/``maintenance_due`` 继续，不靠新业务写或新快照唤醒。

    队列里还有两种事件在登记：嵌套引用的**源**被删除时，它指向的目标版本
    重新入队（否则最后一条引用消失后没有人再唤醒目标）；批次处理时受保护
    候选还按当前真实引用复核一次，避免用批次开头的旧预计算值把目标无条件
    出队。引用索引未完整（初始化中断）时不做任何详情删除。
    """
    default_days, default_bytes = _thresholds()
    days = default_days if keep_days is None else max(1, int(keep_days))
    cap = default_bytes if max_bytes is None else int(max_bytes)
    repo = SyncRepository(db)
    metadata = repo.metadata()
    owner_id, epoch = metadata["owner_id"], metadata["epoch"]
    moment = now or _now()
    cutoff = _iso(moment - timedelta(days=days))

    with db.transaction():
        conn = db._conn
        # SAVEPOINT 本身不取写锁；先写后查，才能看到竞争连接刚提交的认领。
        conn.execute("UPDATE sync_metadata SET updated_at=updated_at WHERE id=1")
        removed_snapshots, removed_items, removed_copy_bytes = _sweep_snapshots(
            conn, owner_id=owner_id, expired_before=_iso(moment)
        )
        removed_stage, removed_stage_bytes = _drain_retired_stage(
            conn, owner_id=owner_id, epoch=epoch,
            max_rows=_MAX_COPY_ROWS - removed_items,
            max_bytes=max(0, _MAX_COPY_BYTES - removed_copy_bytes),
            guarantee_progress=removed_items == 0,
        )
        removed_groups, removed_changes, max_removed_seq = _evict_groups(
            conn, owner_id=owner_id, cutoff=cutoff, cap=cap
        )
        if max_removed_seq:
            # 整组淘汰后旧窗口明确失效；published_seq 不下降（契约 §4）。
            conn.execute(
                "UPDATE sync_metadata SET cursor_floor=MAX(cursor_floor, ?),"
                " updated_at=? WHERE id=1",
                (max_removed_seq, _iso(moment)),
            )
        removed_details, removed_sources = 0, 0
        if detail_store.nested_refs_ready(conn):
            removed_details, removed_sources = detail_store.reclaim_unreferenced_details(
                conn, owner_id=owner_id, limit=_MAX_DETAIL_ROWS
            )
        free_pages = _reclaimable_pages(conn, owner_id=owner_id, epoch=epoch)
        reclaimed_pages = 0
        if free_pages:
            # 必须读尽 pragma 游标才完成这一批；物理截断仍取决于 WAL checkpoint。
            conn.execute(f"PRAGMA incremental_vacuum({_MAX_RECLAIM_PAGES})").fetchall()
            reclaimed_pages = free_pages - int(conn.execute("PRAGMA freelist_count").fetchone()[0])
        # 跨实体引用索引未完整（初始化中断/标记缺失）时不得做破坏性 GC：
        # 迁移 9 已把全部详情登记为候选，在 refs 表重建之前删“看起来无引用”
        # 的目标会删掉仍被冻结投影引用的旧版本。日志/快照回收不受影响，剩余
        # 候选保留在队列里等下一次（构造器会在使用前重试回填并写标记）。
        remaining = changes_bytes(conn, owner_id)
        oldest = conn.execute(
            "SELECT committed_at FROM sync_changes WHERE owner_id=? ORDER BY seq LIMIT 1",
            (owner_id,),
        ).fetchone()
        expired_left = conn.execute(
            "SELECT 1 FROM sync_snapshots WHERE owner_id=?"
            " AND (status IN ('expired','invalidated') OR expires_at<=?) LIMIT 1",
            (owner_id, _iso(moment)),
        ).fetchone() is not None
        more_work = bool(
            remaining > cap
            or (oldest is not None and str(oldest["committed_at"]) < cutoff)
            or expired_left
            or detail_store.pending_detail_candidates(conn, owner_id=owner_id)
            or _retired_stage_pending(conn, owner_id=owner_id, epoch=epoch)
            or _reclaimable_pages(conn, owner_id=owner_id, epoch=epoch) > 0
        )

    return {
        "snapshots": removed_snapshots,
        "snapshot_items": removed_items,
        # 本轮回删的快照子行投影/墓碑 UTF-8 字节（不含外置 detail_bytes），
        # 用于核对每批 512 KiB 预算；与日志字节账本各自独立。
        "snapshot_bytes": removed_copy_bytes,
        "stage_rows": removed_stage,
        "stage_bytes": removed_stage_bytes,
        "reclaimed_pages": reclaimed_pages,
        "groups": removed_groups,
        "changes": removed_changes,
        "details": removed_details,
        "detail_sources": removed_sources,
        # 仍有超限字节/超期整组/过期副本/未处理完的 GC 候选时，明确告知调用方
        # 与执行器“还没收敛”，不把节流当完成；下一次触发（写后/读侧/新建快照/
        # 启动）会继续，不靠新业务写把积压“吵醒”。
        "more_work": 1 if more_work else 0,
    }


def _sweep_snapshots(conn, *, owner_id: str, expired_before: str) -> tuple[int, int, int]:
    """有界清理过期/失效快照副本；父行只在两张子表都空后删除。

    旧实现把一个快照的全部子行整批 ``DELETE``，大副本会重造长事务（§16）。
    现在每轮对每个快照只删一批（≤200 键/≤512 KiB）：先按同一键集登记详情 GC
    候选，再删行；剩余子行留在库里，父登记不删，``more_work``/准入门槛继续
    为真，下一个触发入口接着推进。

    **预算是整个调用事务合计的**，不在每份副本处重置：一轮 ``sweep`` 是一个
    真实事务，两个过期父不能各拿一份 200 键/512 KiB（root 独审实测跨父删
    400 行/1,015,146 B）。预算耗尽就停止本轮，剩余副本留给下一次触发。

    返回 ``(完全清掉的快照数, 删除的子行数, 释放的投影/墓碑字节数)``；未清完
    的快照不计入第一个值，父登记保留供下一个入口继续。
    """
    removed_snapshots = 0
    removed_rows = 0
    removed_bytes = 0
    row_budget = _MAX_COPY_ROWS
    byte_budget = _MAX_COPY_BYTES
    rows = conn.execute(
        "SELECT snapshot_id FROM sync_snapshots WHERE owner_id=?"
        " AND (status IN ('expired','invalidated') OR expires_at<=?)"
        " ORDER BY created_at, snapshot_id LIMIT ?",
        (owner_id, expired_before, _MAX_EXPIRED_SNAPSHOTS),
    ).fetchall()
    for row in rows:
        if row_budget <= 0:
            break
        removed, freed, done = drain_snapshot_copy(
            conn,
            owner_id=owner_id,
            snapshot_id=row["snapshot_id"],
            max_rows=row_budget,
            max_bytes=byte_budget,
            # 只有本轮还没删过任何行时才强制收第一行：否则会在剩余预算之外
            # 再多删一行（甚至从下一张子表强收），整个事务超出总预算。
            guarantee_progress=removed_rows == 0,
        )
        removed_rows += removed
        removed_bytes += freed
        row_budget -= removed
        byte_budget -= freed
        if done:
            removed_snapshots += 1
    return removed_snapshots, removed_rows, removed_bytes


def _copy_has_children(conn, snapshot_id: str) -> bool:
    """两种存储的子表是否都空了（父登记只在这之后才删）。"""
    if conn.execute(
        "SELECT 1 FROM sync_snapshot_items WHERE snapshot_id=? LIMIT 1", (snapshot_id,)
    ).fetchone() is not None:
        return True
    if detail_store.preimages_available(conn) and conn.execute(
        "SELECT 1 FROM sync_snapshot_preimages WHERE snapshot_id=? LIMIT 1", (snapshot_id,)
    ).fetchone() is not None:
        return True
    return False


def _bounded_copy_batch(conn, select_sql: str, params: tuple[str], *,
                        max_rows: int, max_bytes: int,
                        guarantee_progress: bool = True) -> list:
    """取一批子行键：先限行数，再按真实投影/墓碑 UTF-8 字节截断前缀。

    字节计入 SQL（``LENGTH(CAST(... AS BLOB))``，与迁移 8 账本同口径），不把
    正文批量拉进 Python。``guarantee_progress`` 只在整个事务还没删过任何行时
    为真：此时允许收下第一行（保证每轮都有进展）；预算已被同一事务的前一批
    用完时必须返回空批，不能在 0 预算下强收一行（root 独审混合子表反例）。
    """
    if max_rows <= 0:
        return []
    rows = conn.execute(select_sql + " LIMIT ?", (*params, max_rows)).fetchall()
    chosen: list = []
    used = 0
    for row in rows:
        size = int(row["payload_bytes"] or 0)
        if chosen and used + size > max_bytes:
            break
        if not chosen and not guarantee_progress and used + size > max_bytes:
            break
        chosen.append(row)
        used += size
    return chosen


def drain_snapshot_copy(conn, *, owner_id: str, snapshot_id: str,
                        max_rows: int | None = None,
                        max_bytes: int | None = None,
                        guarantee_progress: bool = True) -> tuple[int, int, bool]:
    """删一批快照子行（两种存储），父行只在两张子表都空后删。

    调用方持有事务：GC 候选入队与删除使用**同一键集、同一事务**；批次退出即
    释放锁，大副本由多次短事务持续推进。返回
    ``(删除子行数, 释放的投影/墓碑字节数, 是否已完全删除父行)``。

    ``max_rows``/``max_bytes`` 是**本次调用（即本事务）**的剩余预算：
    ``retention.sweep`` 跨多份过期副本时递减传递。两张子表共享同一份剩余
    预算，第一张用完后第二张不再强收（除非本事务还没删过任何行，见
    ``_bounded_copy_batch``）。

    ``guarantee_progress=False`` 用于“本事务已经删过别的行/副本”的后续调用：
    此时没有进展也不能越预算。快照登记事务（``snapshots.create_snapshot``）
    提交后的定向排空每批都是一次独立短事务，因此总是拿完整预算与进展保证。
    """
    row_budget = _MAX_COPY_ROWS if max_rows is None else max(0, int(max_rows))
    byte_budget = _MAX_COPY_BYTES if max_bytes is None else max(0, int(max_bytes))
    removed = 0
    freed = 0

    item_rows = _bounded_copy_batch(
        conn,
        "SELECT position, entity_type, entity_id, entity_version, detail_bytes,"
        " (" + _PAYLOAD_BYTES_SQL + ") AS payload_bytes"
        " FROM sync_snapshot_items WHERE snapshot_id=? ORDER BY position",
        (snapshot_id,),
        max_rows=row_budget,
        max_bytes=byte_budget,
        guarantee_progress=guarantee_progress,
    )
    if item_rows:
        detail_store.queue_snapshot_item_detail_candidates(
            conn,
            owner_id=owner_id,
            keys=[
                (row["entity_type"], row["entity_id"], int(row["entity_version"]))
                for row in item_rows
                if int(row["detail_bytes"] or 0) > 0
            ],
        )
        for row in item_rows:
            freed += int(row["payload_bytes"] or 0)
            deleted = conn.execute(
                "DELETE FROM sync_snapshot_items WHERE snapshot_id=? AND position=?",
                (snapshot_id, int(row["position"])),
            ).rowcount
            if deleted != 1:
                raise RuntimeError("snapshot item cleanup did not delete the selected row")
            removed += deleted

    remaining_rows = row_budget - len(item_rows)
    remaining_bytes = max(byte_budget - freed, 0)
    if remaining_rows > 0 and detail_store.preimages_available(conn):
        preimage_rows = _bounded_copy_batch(
            conn,
            "SELECT entity_type, entity_id, entity_version, image_kind, detail_bytes,"
            " (" + _PAYLOAD_BYTES_SQL + ") AS payload_bytes"
            " FROM sync_snapshot_preimages WHERE snapshot_id=?"
            " ORDER BY entity_type, entity_id",
            (snapshot_id,),
            max_rows=remaining_rows,
            max_bytes=remaining_bytes,
            # 第一张子表已经删过行就说明本事务有进展；此时剩余预算不足时
            # 必须留到下一批，不能“0 预算强收首行”。
            guarantee_progress=guarantee_progress and not item_rows,
        )
        if preimage_rows:
            detail_store.queue_preimage_detail_candidates(
                conn,
                owner_id=owner_id,
                keys=[
                    (row["entity_type"], row["entity_id"], int(row["entity_version"]))
                    for row in preimage_rows
                    if row["image_kind"] == "active" and int(row["detail_bytes"] or 0) > 0
                ],
            )
            for row in preimage_rows:
                freed += int(row["payload_bytes"] or 0)
                deleted = conn.execute(
                    "DELETE FROM sync_snapshot_preimages"
                    " WHERE snapshot_id=? AND entity_type=? AND entity_id=?",
                    (snapshot_id, row["entity_type"], row["entity_id"]),
                ).rowcount
                if deleted != 1:
                    raise RuntimeError("snapshot preimage cleanup did not delete the selected row")
                removed += deleted

    if not _copy_has_children(conn, snapshot_id):
        # 两张子表都空了才删父登记：不靠 CASCADE 做无界级联删除。
        conn.execute("DELETE FROM sync_snapshots WHERE snapshot_id=?", (snapshot_id,))
        return removed, freed, True
    return removed, freed, False


def _evict_groups(conn, *, owner_id: str, cutoff: str, cap: int) -> tuple[int, int, int]:
    """按整组淘汰窗口外的/最旧的日志，单轮按**整组边界**计量。

    组不可拆，所以单轮工作以完整事务组为单位：取最旧一组，按
    ``(owner_id, group_id)`` 索引对它做一次精确聚合（行数/末序号/末时间/字节）
    后整组删除，再看下一组。行数预算在**整组结束后**判断，所以一个大于行预算的
    合法大组也能一次整组淘汰（不会永远卡在最旧组、零进展），但不会为了凑预算
    跨组无限读；字节预算仍是本轮的累计上限。剩余工作由下一次触发继续。

    返回 ``(淘汰组数, 删除变化行数, 最大被删 seq)``；floor 由调用方推到整组末尾。
    """
    remaining = changes_bytes(conn, owner_id)
    removed_groups = 0
    removed_changes = 0
    max_removed_seq = 0
    freed = 0
    scanned = 0
    while removed_groups < _MAX_EVICT_GROUPS and freed < _MAX_ROUND_BYTES:
        if scanned >= _MAX_SCAN_ROWS:
            break
        head = conn.execute(
            "SELECT group_id FROM sync_changes WHERE owner_id=? ORDER BY seq LIMIT 1",
            (owner_id,),
        ).fetchone()
        if head is None:
            break
        group_id = head["group_id"]
        agg = conn.execute(
            "SELECT COUNT(*) AS rows, MAX(seq) AS last_seq, MAX(committed_at) AS last_at,"
            " COALESCE(SUM(" + _PAYLOAD_BYTES_SQL + "), 0) AS bytes"
            " FROM sync_changes WHERE owner_id=? AND group_id=?",
            (owner_id, group_id),
        ).fetchone()
        group_rows = int(agg["rows"] or 0)
        if group_rows == 0:
            # 读到的组行已经不存在（并发/已删）：不能空转。
            break
        group_bytes = int(agg["bytes"] or 0)
        group_last_seq = int(agg["last_seq"])
        expired = str(agg["last_at"]) < cutoff
        over_cap = remaining - freed > cap
        if not expired and not over_cap:
            # 组按 seq 顺序保留：更晚的组不会更旧，也不会让占用回到上限内。
            break
        # 淘汰前把本组涉及过的版本登记为 GC 候选：失去日志引用只可能发生
        # 在被删的这些行上，不能靠维护轮全表扫详情去发现它们。
        detail_store.queue_change_group_candidates(
            conn, owner_id=owner_id, group_id=group_id
        )
        deleted = int(conn.execute(
            "DELETE FROM sync_changes WHERE owner_id=? AND group_id=?",
            (owner_id, group_id),
        ).rowcount or 0)
        if deleted == 0:
            break
        removed_groups += 1
        removed_changes += deleted
        freed += group_bytes
        scanned += group_rows
        if group_last_seq > max_removed_seq:
            max_removed_seq = group_last_seq
    # 本轮预算用尽不代表回收完成：是否仍有工作由调用方按剩余字节/时间门槛/
    # 过期副本/GC 队列再判断（见 ``sweep`` 的 ``more_work`` 与 ``maintenance_due``）。
    return removed_groups, removed_changes, max_removed_seq
