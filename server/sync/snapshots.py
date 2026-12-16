"""一致快照：固定 H 的公共稀疏登记、有界分页与首次 complete 的 H2（T14）。

- ``create_snapshot`` 默认走**公共稀疏登记**：一个真实短写事务内选择/失效旧
  父、读取已发布水位 H、用窄索引统计条数并只登记父行，不复制正文、不逐行
  回填 ref。H 之后第一次触达某身份时，业务事务里的 journal 捕获为每个仍可读
  的稀疏父冻结该身份的 H 时旧状态（``sync_snapshot_preimages``，B1）。
- 读页把 current 投影/永久墓碑与这些写前副本合并成**固定逻辑视图**：每个读取
  窗口各自一个短读事务，窗口内验证 owner/epoch/status/TTL；先取有界候选
  （每源 200）再反连接/合并，密集 absent 可以零输出但必须前进。current 行的
  “H 时有没有正文”取自迁移 15 的预期详情字节事实（与 current 投影同事务
  维护），不从可变的当前详情行反推。
- 每个墓碑都满足 ``committed_seq <= H``（H 之后的删除只能经 H→H2 增量传播）。
- ``complete_snapshot`` 逐窗校验固定逻辑视图（身份/hash/bytes/ref/墓碑 H/预期
  条数），编码在锁外，最后用一个短写事务重验状态并首次 CAS 固定 H2；重试与
  并发读回同一 H2 与游标。
- 迁移 14 之前物化登记快照仍用 ``position`` 游标与逐行校验，旧格式不能被
  当作新格式解释；``storage_kind='materialized'`` 只留给升级兼容/明确测试夹具。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone

from . import cursors, retention
from .details import (
    detail_expectations_available,
    make_detail_ref,
    preimages_available,
    projection_from_detail,
)
from .repository import SyncProtocolError, SyncRepository
from .schema import LIMITS, canonical_json

SNAPSHOT_TTL_SECONDS = LIMITS["snapshot_ttl_seconds"]
_PAGE_MAX_ITEMS = LIMITS["snapshot_page_max_items"]
_PAGE_MAX_BYTES = LIMITS["snapshot_page_max_bytes"]

# 固定逻辑视图的两个相位：先活动项、后墓碑，与物化副本的 position 顺序一致。
_SPARSE_PHASES = ("active", "deleted")
# 每个来源、每个读取窗口的有界候选行数（A 原型实测的固定上限）。
_SPARSE_CANDIDATE_LIMIT = 200


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.isoformat()


def _snapshot_row(db, snapshot_id: str):
    return db._conn.execute(
        "SELECT * FROM sync_snapshots WHERE snapshot_id=?", (snapshot_id,)
    ).fetchone()


def _assert_usable(row, *, owner_id: str, db) -> None:
    if row is None or row["owner_id"] != owner_id:
        raise SyncProtocolError(
            "snapshot_expired", "快照不存在或不属于当前主体，请重新创建快照", retryable=True
        )
    if row["status"] in ("expired", "invalidated"):
        raise SyncProtocolError(
            "snapshot_expired", "快照已过期或已失效，请重新创建快照", retryable=True
        )
    if row["expires_at"] <= _iso(_now()):
        raise SyncProtocolError(
            "snapshot_expired", "快照已过期，请重新创建快照", retryable=True
        )
    epoch = row["epoch"]
    if epoch and epoch != SyncRepository(db).subject()["epoch"]:
        raise SyncProtocolError(
            "epoch_changed", "数据库世代已变化，请重建快照",
            current_state=SyncRepository(db).subject()["epoch"],
        )


def _snapshot_columns(conn) -> set[str]:
    """真实父表列集：迁移 14 之前没有 ``storage_kind``。"""
    return {str(row[1]) for row in conn.execute("PRAGMA table_info(sync_snapshots)")}


def _storage_kind(row) -> str:
    """父行存储类型；迁移 13 形状的历史切片一律按物化处理。"""
    try:
        value = row["storage_kind"]
    except (IndexError, KeyError):
        return "materialized"
    return "sparse" if value == "sparse" else "materialized"


def _sparse_storage_available(conn, *, has_storage_column: bool | None = None) -> bool:
    """公共稀疏登记所需的迁移 14/15 形状是否齐全。

    历史迁移切片库没有 ``sync_snapshot_preimages``/``storage_kind``，也没有
    迁移 15 的预期详情事实：此时退回原有物化登记（旧库仍可建快照），不隐式
    建表、也不把缺表当成业务拒绝。稀疏读页/complete 依赖预期事实区分“H 时
    没有详情”与“注册后丢失”，缺这张表就不能声称能固定完整视图。
    """
    if has_storage_column is None:
        has_storage_column = "storage_kind" in _snapshot_columns(conn)
    return (
        has_storage_column
        and preimages_available(conn)
        and detail_expectations_available(conn)
    )


def _active_index(conn, table: str) -> str:
    """换表后索引随表移动；只采用当前表上列与条件正确的已知索引。"""
    suffix, columns, predicate = {
        "sync_projection": (
            "projection_owner", ("owner_id", "entity_type", "entity_id"), "",
        ),
        "sync_entity_registry": (
            "registry_tombstone", ("owner_id", "entity_type", "entity_id"),
            "TOMBSTONE_JSON IS NOT NULL",
        ),
    }[table]
    for name in (f"idx_sync_{suffix}", f"idx_sync_stage_{suffix}"):
        row = conn.execute(
            "SELECT tbl_name,sql FROM sqlite_master WHERE type='index' AND name=?",
            (name,),
        ).fetchone()
        if row is None or row[0] != table:
            continue
        actual = tuple(r[2] for r in conn.execute(f'PRAGMA index_info("{name}")'))
        sql = " ".join((row[1] or "").replace('"', '').upper().split())
        where = sql.partition(" WHERE ")[2]
        if actual == columns and where == predicate:
            return name
    raise SyncProtocolError("internal_error", f"同步索引形状不匹配：{table}")


def _count_sparse_view(conn, *, owner_id: str) -> int:
    """用窄索引统计 H 时固定逻辑视图条数（沿用 ``page_count`` 的条数语义）。

    H 时还没有写前副本，因此条数 = 当前同步投影数 + 永久墓碑数。两个 COUNT
    都走 owner/墓碑部分索引，不读投影/墓碑正文。
    """
    projected = int(conn.execute(
        f"SELECT COUNT(*) FROM sync_projection INDEXED BY {_active_index(conn, 'sync_projection')}"
        " WHERE owner_id=?",
        (owner_id,),
    ).fetchone()[0])
    tombstones = int(conn.execute(
        "SELECT COUNT(*) FROM sync_entity_registry"
        f" INDEXED BY {_active_index(conn, 'sync_entity_registry')}"
        " WHERE owner_id=? AND tombstone_json IS NOT NULL",
        (owner_id,),
    ).fetchone()[0])
    return projected + tombstones


def create_snapshot(
    db, *, epoch: str, reason: str, storage_kind: str | None = None
) -> dict:
    """固定 H 并登记快照，返回固定逻辑视图的首页。

    默认路径是公共稀疏登记：登记事务只做“选择并失效旧父 + 登记新父”，被选中
    旧副本的物理排空发生在提交之后，按 200 键/512 KiB 分批短事务推进。新父不
    复制正文；H 之后的变化由 journal 写前副本冻结 H 时旧状态（B1）。

    ``storage_kind='materialized'`` 只用于升级兼容与明确的测试夹具（B1 的物化
    清理/故障负控），HTTP 入口不暴露该参数；迁移 14 之前的旧库自动退回物化。
    """
    repo = SyncRepository(db)
    repo.ensure_read_model()
    subject = repo.subject()
    if epoch != subject["epoch"]:
        raise SyncProtocolError(
            "epoch_changed", "数据库世代已变化，请隔离未发送草稿并重建快照",
            current_state=subject["epoch"],
        )
    owner_id = subject["owner_id"]
    columns = _snapshot_columns(db._conn)
    has_storage_column = "storage_kind" in columns
    sparse_ready = _sparse_storage_available(
        db._conn, has_storage_column=has_storage_column
    )
    if storage_kind is None:
        kind = "sparse" if sparse_ready else "materialized"
    elif storage_kind not in ("sparse", "materialized"):
        raise ValueError(f"unknown snapshot storage kind: {storage_kind!r}")
    elif storage_kind == "sparse" and not sparse_ready:
        raise ValueError("sparse snapshot storage requires migrations 14 and 15")
    else:
        kind = storage_kind
    # 低频周期点：新建快照前物理回收过期副本，并按 90 天/256 MiB 整组淘汰变化
    # 日志。放在真实事务外，避免和快照登记共享长事务。
    retention.sweep(db)
    now = _now()
    expires = now + timedelta(seconds=SNAPSHOT_TTL_SECONDS)
    snapshot_id = f"snap-{uuid.uuid4().hex}"
    with db.transaction():
        conn = db._conn
        # 在读取快照状态前取得写边界，避免与并发提交发生读锁升级竞争。
        conn.execute("UPDATE sync_metadata SET updated_at=updated_at WHERE id=1")
        # 取得写边界后重验 epoch/owner：restore 换 epoch 必须在登记前失败，
        # 不能把旧世代父登记塞进新库。
        state = repo.read_state()
        if state["epoch"] != epoch:
            raise SyncProtocolError(
                "epoch_changed", "数据库世代已变化，请隔离未发送草稿并重建快照",
                current_state=state["epoch"],
            )
        if state["owner_id"] != owner_id:
            raise SyncProtocolError(
                "snapshot_expired", "同步主体已变化，请重新创建快照", retryable=True
            )
        # 冻结上限是“最多 2 个**仍可读取**的快照”：新建的 open 与已 complete
        # 的都占名额。先在本登记事务里**原子地选择并失效**要淘汰的旧副本，
        # 再登记新父；被选中的旧父从这一刻起不再可读，不靠“行还在但别读”。
        stale = _select_copies_to_expire(conn, owner_id=owner_id, moment=now)
        high_water = state["published_seq"]
        if kind == "sparse":
            page_count = _count_sparse_view(conn, owner_id=owner_id)
        else:
            page_count = 0
        if has_storage_column:
            conn.execute(
                "INSERT INTO sync_snapshots("
                " snapshot_id, owner_id, high_water, catch_up_high_water, status,"
                " page_count, created_at, expires_at, completed_at, epoch, storage_kind"
                ") VALUES (?,?,?,NULL,'open',?,?,?,NULL,?,?)",
                (snapshot_id, owner_id, high_water, page_count, _iso(now), _iso(expires),
                 epoch, kind),
            )
        else:
            conn.execute(
                "INSERT INTO sync_snapshots("
                " snapshot_id, owner_id, high_water, catch_up_high_water, status,"
                " page_count, created_at, expires_at, completed_at, epoch"
                ") VALUES (?,?,?,NULL,'open',?,?,?,NULL,?)",
                (snapshot_id, owner_id, high_water, page_count, _iso(now), _iso(expires),
                 epoch),
            )
        if kind == "materialized":
            page_count = _materialize(conn, snapshot_id=snapshot_id, owner_id=owner_id)
            conn.execute(
                "UPDATE sync_snapshots SET page_count=? WHERE snapshot_id=?",
                (page_count, snapshot_id),
            )
    # 旧副本的物理排空发生在登记事务**提交之后**：失败不会回滚已登记的新快照，
    # 旧父仍保持 invalidated（不可读）、已提交的批次保留；下一次 sweep/startup
    # 继续排空，重试 create 也不会重复使用已失效的父。
    _drain_selected_copies(db, owner_id=owner_id, snapshot_ids=stale)
    page = read_page(db, snapshot_id=snapshot_id, cursor=None)
    return {
        "snapshot_id": snapshot_id,
        "high_water": high_water,
        "created_at": _iso(now),
        "expires_at": _iso(expires),
        "page": page,
    }


def _select_copies_to_expire(conn, *, owner_id: str, moment: datetime) -> list[str]:
    """在登记事务里原子选择并失效要排空的旧副本，返回本次选中的 ID。

    两类命中：

    - 已过期/已失效（TTL 到期或上文 purge 失效）的副本；
    - 超出并发上限的**仍可读取**副本（新建的 open 与已 complete 的都占名额），
      按创建时间从最早的开始。

    选中即把仍在 open/complete 的父置为 ``invalidated``：并发客户端最多看到
    ``snapshots_concurrent_max`` 个可读父，不需要等物理删除；已 expired/
    invalidated 的父保持不变。失效与登记新父在同一事务，登记失败一起回滚。

    本函数只做选择+标记，不删子行：大副本的物理排空交给提交后的
    ``_drain_selected_copies``（每批一个短事务）。
    """
    moment_iso = _iso(moment)
    selected = [
        row["snapshot_id"]
        for row in conn.execute(
            "SELECT snapshot_id FROM sync_snapshots WHERE owner_id=?"
            " AND (status IN ('expired','invalidated') OR expires_at<=?)"
            " ORDER BY created_at, snapshot_id",
            (owner_id, moment_iso),
        ).fetchall()
    ]
    readable = conn.execute(
        "SELECT snapshot_id FROM sync_snapshots WHERE owner_id=?"
        " AND status IN ('open','complete') ORDER BY created_at, snapshot_id",
        (owner_id,),
    ).fetchall()
    keep = max(LIMITS["snapshots_concurrent_max"] - 1, 0)
    overflow = [row["snapshot_id"] for row in readable[: max(len(readable) - keep, 0)]]
    for snapshot_id in overflow:
        if snapshot_id in selected:
            continue
        conn.execute(
            "UPDATE sync_snapshots SET status='invalidated'"
            " WHERE owner_id=? AND snapshot_id=? AND status IN ('open','complete')",
            (owner_id, snapshot_id),
        )
        selected.append(snapshot_id)
    return selected


def _drain_selected_copies(db, *, owner_id: str, snapshot_ids: list[str]) -> None:
    """提交后定向排空本次选中的旧副本：每批一个短事务。

    不把循环包在同一个外层事务里（会把整个副本变成一个长事务），也不靠
    CASCADE 整删；每批仍由 ``retention.drain_snapshot_copy`` 保证 ≤200 键/
    ≤512 KiB 真实投影/墓碑字节，批间释放 RLock 与 SQLite 锁。

    只排空**本次登记事务选中的 ID**，不追逐别的 create 刚失效的父（并发 create
    各自负责自己选中的副本，剩余由维护轮继续）。成功返回时旧副本子行与父登记
    已物理为零；若某一批失败，异常在事务边界回滚该批后冒泡——已提交部分不回滚，
    旧父已 invalidated 不再可读，剩余行由下一次 sweep/startup 继续排空。
    """
    for snapshot_id in snapshot_ids:
        while True:
            with db.transaction():
                removed, _freed, done = retention.drain_snapshot_copy(
                    db._conn, owner_id=owner_id, snapshot_id=snapshot_id
                )
                if not done and removed == 0:
                    raise RuntimeError("snapshot cleanup made no physical progress")
            if done:
                break


def _materialize(conn, *, snapshot_id: str, owner_id: str) -> int:
    """在同一事务里用 ``INSERT … SELECT`` 复制当前投影与永久墓碑；返回条数。

    不把整表投影/墓碑读进 Python 再 ``executemany``：物化在 SQLite 内部完成，
    Python 侧只按固定窗口回填无法在 SQL 里表达的 ``detail_ref``（base64url 由
    (type,id,outerV) 决定），因此内存不会随实体数量增长。
    """
    conn.execute(
        """
        INSERT INTO sync_snapshot_items(
          snapshot_id, position, entity_type, entity_id, entity_version, lifecycle,
          projection_json, projection_hash, tombstone_json, detail_ref, detail_bytes
        )
        SELECT ?, ROW_NUMBER() OVER (ORDER BY p.entity_type, p.entity_id) - 1,
               p.entity_type, p.entity_id, p.entity_version, 'active',
               p.projection_json, p.projection_hash, NULL, NULL,
               CASE WHEN d.detail_json IS NULL THEN 0 ELSE d.detail_bytes END
        FROM sync_projection p
        LEFT JOIN sync_entity_details d
          ON d.owner_id = p.owner_id AND d.entity_type = p.entity_type
         AND d.entity_id = p.entity_id AND d.entity_version = p.entity_version
        WHERE p.owner_id = ?
        """,
        (snapshot_id, owner_id),
    )
    projected = int(
        conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_items WHERE snapshot_id=?", (snapshot_id,)
        ).fetchone()[0]
    )
    # 永久墓碑按 tombstone_json 识别，而不是只看 lifecycle='deleted'：旧 T13 purge
    # 对修订写的是 lifecycle='invalidated' + operation='delete'，这里必须照样
    # 让新客户端看到无正文删除证明，不能把已删修订当活动实体重发。
    conn.execute(
        """
        INSERT INTO sync_snapshot_items(
          snapshot_id, position, entity_type, entity_id, entity_version, lifecycle,
          projection_json, projection_hash, tombstone_json, detail_ref, detail_bytes
        )
        SELECT ?,
               ? + ROW_NUMBER() OVER (ORDER BY r.entity_type, r.entity_id) - 1,
               r.entity_type, r.entity_id, r.entity_version, 'deleted',
               NULL, NULL, r.tombstone_json, NULL, 0
        FROM sync_entity_registry r
        WHERE r.owner_id=? AND r.tombstone_json IS NOT NULL
        """,
        (snapshot_id, projected, owner_id),
    )
    # detail_ref 的 base64url 无法在标准 SQL 里计算：按 position 键集分批回填，
    # 每批固定条数，不累积整表 Python 列表。
    last_position = -1
    while True:
        rows = conn.execute(
            "SELECT position, entity_type, entity_id, entity_version"
            " FROM sync_snapshot_items"
            " WHERE snapshot_id=? AND position>? AND detail_bytes>0 AND detail_ref IS NULL"
            " ORDER BY position LIMIT 200",
            (snapshot_id, last_position),
        ).fetchall()
        if not rows:
            break
        conn.executemany(
            "UPDATE sync_snapshot_items SET detail_ref=?"
            " WHERE snapshot_id=? AND position=?",
            [
                (
                    make_detail_ref(
                        row["entity_type"], row["entity_id"], int(row["entity_version"])
                    ),
                    snapshot_id,
                    int(row["position"]),
                )
                for row in rows
            ],
        )
        last_position = int(rows[-1]["position"])
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_items WHERE snapshot_id=?", (snapshot_id,)
        ).fetchone()[0]
    )


def _item(row) -> dict:
    return {
        "entity_type": row["entity_type"],
        "entity_id": row["entity_id"],
        "entity_version": int(row["entity_version"]),
        "lifecycle": row["lifecycle"],
        "projection": json.loads(row["projection_json"]) if row["projection_json"] else None,
        "projection_hash": row["projection_hash"],
        "tombstone": json.loads(row["tombstone_json"]) if row["tombstone_json"] else None,
        "detail_ref": row["detail_ref"],
        "detail_bytes": int(row["detail_bytes"] or 0),
    }


def _integrity_error(message: str) -> SyncProtocolError:
    """固定副本校验失败是服务器内部失败：契约 §6 要求 internal_error retryable=是。"""
    return SyncProtocolError("internal_error", message, retryable=True)


def _assert_copy_integrity(db, *, snapshot_id: str, high_water: int, expected_count: int) -> None:
    """校验固定副本自身完整：数量、位置、逐项身份/版本/hash 与墓碑水位。

    complete 不跟踪客户端末页进度（冻结请求体只有 snapshot_id），但必须保证
    被完成的下发副本本身没有缺页/重复位置/错 hash/读不到详情的外行项。

    校验按 position 键集分批进行（每批固定条数），不把整表 ``fetchall`` 成
    Python 数组；单条 out-of-line 项仍需读取同版本详情重建逻辑投影 hash，但
    只在处理该行时读取一份。
    """
    total = int(
        db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_items WHERE snapshot_id=?", (snapshot_id,)
        ).fetchone()[0]
    )
    if total != expected_count:
        raise _integrity_error("快照副本条数与固定记录不一致，请重建快照")
    checked = 0
    last_position = -1
    while True:
        rows = db._conn.execute(
            "SELECT * FROM sync_snapshot_items WHERE snapshot_id=? AND position>?"
            " ORDER BY position LIMIT 100",
            (snapshot_id, last_position),
        ).fetchall()
        if not rows:
            break
        for item in rows:
            if int(item["position"]) != checked:
                raise _integrity_error("快照副本位置不连续，请重建快照")
            _assert_item_integrity(
                db, item, snapshot_id=snapshot_id, high_water=high_water
            )
            checked += 1
        last_position = int(rows[-1]["position"])
    if checked != expected_count:
        raise _integrity_error("快照副本条数与固定记录不一致，请重建快照")


def _assert_item_header(item, *, high_water: int) -> None:
    """纯校验：身份/生命周期/墓碑水位/hash 长度/详情 ref 与字节数的一致性。

    只读传入的行，不访问数据库：物化副本的完整校验（持读锁）与稀疏视图的
    锁外校验共用同一套断言，不能因为换了存储类型就少校验身份或 hash。
    """
    lifecycle = item["lifecycle"]
    if lifecycle == "deleted":
        try:
            tombstone = json.loads(item["tombstone_json"] or "")
        except ValueError as exc:
            raise _integrity_error("快照墓碑不合法，请重建快照") from exc
        if (
            not isinstance(tombstone, dict)
            or tombstone.get("entity_type") != item["entity_type"]
            or tombstone.get("entity_id") != item["entity_id"]
            or int(tombstone.get("entity_version", 0)) != int(item["entity_version"])
            or int(tombstone.get("committed_seq", 0)) > high_water
        ):
            raise _integrity_error("快照墓碑与实体身份/水位不符，请重建快照")
        if (
            item["projection_json"] is not None
            or item["projection_hash"] is not None
            or item["detail_ref"] is not None
            or int(item["detail_bytes"] or 0) != 0
        ):
            raise _integrity_error("墓碑不得携带正文/详情引用，请重建快照")
        return
    if lifecycle != "active":
        # 物化副本对非墓碑行写冻结的副本状态 active；出现别的值说明副本
        # 被改写或来源未知，不能当合法历史下发。
        raise _integrity_error("快照副本出现未知生命周期，请重建快照")
    if item["tombstone_json"] is not None:
        raise _integrity_error("活动项不得携带墓碑，请重建快照")
    projection_hash = item["projection_hash"]
    if not projection_hash or len(projection_hash) != 64:
        raise _integrity_error("活动项缺少完整投影 hash，请重建快照")
    detail_ref = item["detail_ref"]
    if detail_ref is not None and detail_ref != make_detail_ref(
        item["entity_type"], item["entity_id"], int(item["entity_version"])
    ):
        # ref 必须恰好绑定 (type, id, outerV)，不能指向别的版本/实体。
        raise _integrity_error("快照详情引用与固定版本不一致，请重建快照")
    if item["projection_json"] is None and detail_ref is None:
        # out-of-line 投影必须有详情引用，不能返回无正文的空成功。
        raise _integrity_error("省略投影的实体缺少详情引用，请重建快照")


def _assert_inline_projection(item) -> None:
    """内联投影的 JSON 形状与 canonical hash 必须与冻结 hash 一致。"""
    try:
        projection = json.loads(item["projection_json"])
    except ValueError as exc:
        raise _integrity_error("快照投影不是合法 JSON，请重建快照") from exc
    if not isinstance(projection, dict) or projection.get("entity_type") != item["entity_type"]:
        raise _integrity_error("快照投影内外层实体类型不一致，请重建快照")
    digest = hashlib.sha256(canonical_json(projection).encode("utf-8")).hexdigest()
    if digest != item["projection_hash"]:
        raise _integrity_error("快照投影 hash 与内容不符，请重建快照")


def _assert_out_of_line_detail(item, detail_json: str) -> None:
    """省略投影（>64 KiB）必须能由同一固定版本详情重建完整逻辑投影 hash。"""
    try:
        detail_value = json.loads(detail_json)
    except (TypeError, ValueError) as exc:
        raise _integrity_error("省略投影的详情不是合法 JSON，请重建快照") from exc
    if not isinstance(detail_value, dict):
        raise _integrity_error("省略投影的详情内外层实体类型不一致，请重建快照")
    inner_type = detail_value.get("entity_type")
    # 判断案例的原生 payload 没有 entity_type（judgment-v1 禁止额外字段）。
    if item["entity_type"] == "judgment_case":
        if inner_type not in (None, "judgment_case"):
            raise _integrity_error("省略投影的详情内外层实体类型不一致，请重建快照")
    elif inner_type != item["entity_type"]:
        raise _integrity_error("省略投影的详情内外层实体类型不一致，请重建快照")
    # 省略前完整逻辑投影的 hash 必须能由同一固定版本详情重建（禁止回读
    # 业务 latest）；无法仅凭详情重建的类只做 ref/bytes 绑定校验。
    rebuilt = projection_from_detail(
        detail_value,
        entity_type=item["entity_type"],
        entity_id=item["entity_id"],
        entity_version=int(item["entity_version"]),
        lifecycle=item["lifecycle"],
    )
    if rebuilt is not None:
        digest = hashlib.sha256(canonical_json(rebuilt).encode("utf-8")).hexdigest()
        if digest != item["projection_hash"]:
            raise _integrity_error("省略投影的 hash 与固定版本详情不符，请重建快照")


def _detail_row(db, *, snapshot_id: str, item):
    """该固定版本的详情行（按父 owner 作用域读取，不跨 owner）。"""
    return db._conn.execute(
        "SELECT d.detail_json, d.detail_bytes FROM sync_entity_details d"
        " JOIN sync_snapshots s ON s.snapshot_id=?"
        " WHERE d.owner_id=s.owner_id AND d.entity_type=? AND d.entity_id=?"
        " AND d.entity_version=?",
        (snapshot_id, item["entity_type"], item["entity_id"],
         int(item["entity_version"])),
    ).fetchone()


def _assert_detail_row(item, detail_row) -> None:
    """详情行必须存在，且行字节数/冻结字节数与真实内容一致。"""
    if detail_row is None:
        raise _integrity_error("快照详情引用没有对应的固定版本详情，请重建快照")
    data = detail_row["detail_json"].encode("utf-8")
    if int(detail_row["detail_bytes"]) != len(data):
        raise _integrity_error("快照详情行字节数与内容不一致，请重建快照")
    if int(item["detail_bytes"] or 0) != len(data):
        raise _integrity_error("快照详情字节数与固定版本详情不一致，请重建快照")


def _assert_item_integrity(db, item, *, snapshot_id: str, high_water: int) -> None:
    """校验单个物化副本项（活动/墓碑）的身份、版本、hash 与详情可达性。"""
    _assert_item_header(item, high_water=high_water)
    if item["lifecycle"] == "deleted":
        return
    if item["detail_ref"] is not None:
        detail_row = _detail_row(db, snapshot_id=snapshot_id, item=item)
        _assert_detail_row(item, detail_row)
        if item["projection_json"] is None:
            _assert_out_of_line_detail(item, detail_row["detail_json"])
            return
    _assert_inline_projection(item)


def read_page(db, *, snapshot_id: str, cursor: str | None) -> dict:
    """只读固定逻辑视图的一页；页游标绑定该快照、水位与存储格式。"""
    repo = SyncRepository(db)
    owner_id = repo.owner_id
    payload = None
    if cursor:
        payload = cursors.verify(db, cursor, kind="snap")
        if payload.get("snapshot") != snapshot_id:
            raise SyncProtocolError(
                "cursor_expired", "快照游标不属于该快照，请重新创建快照", retryable=True
            )
    # 先读一次父行判定存储类型：两种格式的游标互不通用，不能把 position 游标
    # 静默解释成 (phase,type,id)，反之亦然。每个具体读取路径会再在自己的读取
    # 窗口里重验 owner/epoch/status/TTL。
    with db.read_snapshot():
        snapshot_row = _snapshot_row(db, snapshot_id)
        _assert_usable(snapshot_row, owner_id=owner_id, db=db)
        kind = _storage_kind(snapshot_row)
    if kind == "sparse":
        if payload is not None and "position" in payload:
            raise SyncProtocolError(
                "cursor_expired", "物化快照游标不能用于稀疏快照，请重新创建快照", retryable=True
            )
        return _read_sparse_page(db, snapshot_id=snapshot_id, cursor=cursor, payload=payload)
    if payload is not None and "phase" in payload:
        raise SyncProtocolError(
            "cursor_expired", "稀疏快照游标不能用于物化快照，请重新创建快照", retryable=True
        )
    return _read_materialized_page(db, snapshot_id=snapshot_id, cursor=cursor, payload=payload)


def _read_materialized_page(db, *, snapshot_id: str, cursor: str | None,
                            payload: dict | None) -> dict:
    """旧物化副本的 position 分页（保持原有行为与兼容性）。"""
    repo = SyncRepository(db)
    owner_id = repo.owner_id
    offset = int(payload["position"]) if payload else 0
    with db.read_snapshot():
        snapshot_row = _snapshot_row(db, snapshot_id)
        _assert_usable(snapshot_row, owner_id=owner_id, db=db)
        rows = db._conn.execute(
            "SELECT * FROM sync_snapshot_items WHERE snapshot_id=? AND position>=?"
            " ORDER BY position LIMIT ?",
            (snapshot_id, offset, _PAGE_MAX_ITEMS + 1),
        ).fetchall()
    # 快照行的 high_water 只能在循环外取得：下面的 item 循环曾把 row 变量
    # 覆盖成 snapshot_items 行（该表没有 high_water）。
    high_water = int(snapshot_row["high_water"])
    items: list[dict] = []
    # 逐项累加 canonical JSON 字节（"[" + a + "," + b + "]"），不反复序列化
    # 已选列表，也不因为“页大小有上限”就当内部读取有界。
    page_bytes = 2
    has_more = False
    for item_row in rows:
        if len(items) >= _PAGE_MAX_ITEMS:
            has_more = True
            break
        candidate = _item(item_row)
        candidate_bytes = page_bytes + len(canonical_json(candidate).encode("utf-8"))
        if items:
            candidate_bytes += 1  # 逗号分隔
        if items and candidate_bytes > _PAGE_MAX_BYTES:
            has_more = True
            break
        items.append(candidate)
        page_bytes = candidate_bytes
    if len(rows) > len(items):
        has_more = True
    next_cursor = None
    if has_more and items:
        last_position = int(rows[len(items) - 1]["position"])
        next_cursor = cursors.mint(
            db, "snap", snapshot=snapshot_id, position=last_position + 1, h=high_water
        )
    return {
        "snapshot_id": snapshot_id,
        "high_water": high_water,
        "cursor": cursor or "",
        "next_cursor": next_cursor,
        "complete": next_cursor is None,
        "page_bytes": page_bytes,
        "items": items,
    }


def _sparse_window(conn, *, snapshot_id: str, owner_id: str, phase: str,
                   after: tuple[str, str]) -> tuple[list, tuple[str, str] | None, bool]:
    """取固定逻辑视图的一个有界键范围窗口（每个来源最多 200 行原始候选）。

    两个来源（current 与写前副本）各自按 ``(entity_type, entity_id)`` 键集推进。
    **LIMIT 必须约束原始扫描**：current 的查询先在内层取 ``(type, id) > after``
    的前 200 行（不提前排除），外层再标记这些行是否已有写前副本（``excluded``）
    并交给 Python 合并。这样“过滤后返回 5 行”不再被误当成“扫描只有 5 行”：
    原始末键与满窗事实来自真实扫描，密集 absent 的窗口仍按原始 cutoff 前进，
    不会跳过尚未下发的 H 后新身份（root 独审两相位反例）。

    ``cutoff`` 取满窗来源原始末键的最小值（都未满取各源末键最大值）；两个来源
    都只贡献 ``<= cutoff`` 的行。整窗可见行为零（全是 absent）时仍然返回原始
    cutoff，调用方据此前进；不使用 OFFSET / ROW_NUMBER / 全表排序 / 长事务。

    返回 ``(合并后的可见行, cutoff, 是否已到相位末尾)``。
    """
    last_type, last_id = after
    limit = _SPARSE_CANDIDATE_LIMIT
    if phase == "active":
        current = conn.execute(
            "SELECT c.entity_type, c.entity_id, c.entity_version,"
            " c.projection_json, c.projection_hash, NULL AS tombstone_json,"
            " c.expectation_version, c.expectation_bytes,"
            " 0 AS detail_bytes, 'active' AS image_kind, 'current' AS origin,"
            " EXISTS (SELECT 1 FROM sync_snapshot_preimages x"
            "  WHERE x.snapshot_id=? AND x.entity_type=c.entity_type"
            "   AND x.entity_id=c.entity_id) AS excluded"
            " FROM ("
            "  SELECT p.entity_type, p.entity_id, p.entity_version,"
            "   p.projection_json, p.projection_hash,"
            "   e.entity_version AS expectation_version,"
            "   e.detail_bytes AS expectation_bytes"
            f"  FROM sync_projection p INDEXED BY {_active_index(conn, 'sync_projection')}"
            "  LEFT JOIN sync_detail_expectations e"
            "   ON e.owner_id=p.owner_id AND e.entity_type=p.entity_type"
            "   AND e.entity_id=p.entity_id"
            "  WHERE p.owner_id=? AND (p.entity_type, p.entity_id)>(?,?)"
            "  ORDER BY p.entity_type, p.entity_id LIMIT ?"
            " ) c"
            " ORDER BY c.entity_type, c.entity_id",
            (snapshot_id, owner_id, last_type, last_id, limit),
        ).fetchall()
    else:
        current = conn.execute(
            "SELECT c.entity_type, c.entity_id, c.entity_version,"
            " NULL AS projection_json, NULL AS projection_hash,"
            " c.tombstone_json, NULL AS expectation_version,"
            " NULL AS expectation_bytes, 0 AS detail_bytes,"
            " 'deleted' AS image_kind, 'current' AS origin,"
            " EXISTS (SELECT 1 FROM sync_snapshot_preimages x"
            "  WHERE x.snapshot_id=? AND x.entity_type=c.entity_type"
            "   AND x.entity_id=c.entity_id) AS excluded"
            " FROM ("
            "  SELECT r.entity_type, r.entity_id, r.entity_version, r.tombstone_json"
            f"  FROM sync_entity_registry r INDEXED BY {_active_index(conn, 'sync_entity_registry')}"
            "  WHERE r.owner_id=? AND r.tombstone_json IS NOT NULL"
            "   AND (r.entity_type, r.entity_id)>(?,?)"
            "  ORDER BY r.entity_type, r.entity_id LIMIT ?"
            " ) c"
            " ORDER BY c.entity_type, c.entity_id",
            (snapshot_id, owner_id, last_type, last_id, limit),
        ).fetchall()
    overlay = conn.execute(
        "SELECT entity_type, entity_id, entity_version, projection_json,"
        " projection_hash, tombstone_json, NULL AS expectation_version,"
        " NULL AS expectation_bytes, detail_bytes, image_kind,"
        " 'preimage' AS origin"
        " FROM sync_snapshot_preimages INDEXED BY idx_sync_preimages_page"
        " WHERE snapshot_id=? AND image_kind=? AND (entity_type, entity_id)>(?,?)"
        " ORDER BY entity_type, entity_id LIMIT ?",
        (snapshot_id, phase, last_type, last_id, limit),
    ).fetchall()
    if not current and not overlay:
        return [], None, True
    # 满窗判定只看**原始**行数：过滤发生在窗口之外，不能再让“过滤后很少”改变
    # 扫描边界的含义。
    full: list[tuple[str, str]] = []
    for rows in (current, overlay):
        if len(rows) == limit:
            full.append((rows[-1]["entity_type"], rows[-1]["entity_id"]))
    if full:
        cutoff = min(full)
    else:
        cutoff = max(
            (rows[-1]["entity_type"], rows[-1]["entity_id"])
            for rows in (current, overlay) if rows
        )
    visible: dict[tuple[str, str], object] = {}
    for row in current:
        key = (row["entity_type"], row["entity_id"])
        if key > cutoff or row["excluded"]:
            # 原始候选里有写前副本的身份（active/deleted/absent）由副本提供旧态；
            # absent 副本不产生可见行，但它排除 H 之后新建的 current 身份。
            continue
        visible[key] = row
    for row in overlay:
        key = (row["entity_type"], row["entity_id"])
        if key <= cutoff:
            visible[key] = row
    merged = [visible[key] for key in sorted(visible)]
    # 任一来源满窗都可能还有候选；两源都未完说明本相位已到末尾。
    return merged, cutoff, not full


def _sparse_detail_bytes(row) -> int:
    """H 时该身份有没有正文：current 用登记事实，写前副本用冻结值。

    current 行必须带有**同版本**的预期详情字节（迁移 15）：缺失或版本错配说明
    元数据本身不见了，不能退化成 0（那会把“有正文、后来丢了”伪装成“本来没有”
    并让 complete 假成功）。写前副本的字节由捕获事务冻结，直接使用。
    """
    if row["image_kind"] == "deleted":
        return 0
    if row["origin"] == "current":
        expected_version = row["expectation_version"]
        if expected_version is None or int(expected_version) != int(row["entity_version"]):
            raise _integrity_error("当前投影缺少可验证的预期详情元数据，请重建快照")
        return int(row["expectation_bytes"] or 0)
    return int(row["detail_bytes"] or 0)


def _sparse_item(row) -> dict:
    """把合并行编码成与物化页相同的 wire 项；``detail_ref`` 由身份推导。"""
    entity_type = row["entity_type"]
    entity_id = row["entity_id"]
    entity_version = int(row["entity_version"])
    deleted = row["image_kind"] == "deleted"
    detail_bytes = _sparse_detail_bytes(row)
    return {
        "entity_type": entity_type,
        "entity_id": entity_id,
        "entity_version": entity_version,
        "lifecycle": "deleted" if deleted else "active",
        "projection": json.loads(row["projection_json"]) if row["projection_json"] else None,
        "projection_hash": row["projection_hash"],
        "tombstone": json.loads(row["tombstone_json"]) if row["tombstone_json"] else None,
        "detail_ref": (
            make_detail_ref(entity_type, entity_id, entity_version)
            if detail_bytes > 0 else None
        ),
        "detail_bytes": detail_bytes,
    }


def _sparse_integrity_item(row) -> dict:
    """complete 校验用的原始字节行（与 ``_assert_item_integrity`` 的列形状对齐）。"""
    entity_type = row["entity_type"]
    entity_id = row["entity_id"]
    entity_version = int(row["entity_version"])
    deleted = row["image_kind"] == "deleted"
    detail_bytes = _sparse_detail_bytes(row)
    return {
        "entity_type": entity_type,
        "entity_id": entity_id,
        "entity_version": entity_version,
        "lifecycle": "deleted" if deleted else "active",
        "projection_json": row["projection_json"],
        "projection_hash": row["projection_hash"],
        "tombstone_json": row["tombstone_json"],
        "detail_ref": (
            make_detail_ref(entity_type, entity_id, entity_version)
            if detail_bytes > 0 else None
        ),
        "detail_bytes": detail_bytes,
    }


def _read_sparse_page(db, *, snapshot_id: str, cursor: str | None,
                      payload: dict | None) -> dict:
    """公共稀疏快照的有界分页：逐窗短读事务、窗口内验证、锁外编码。

    页边界可以停在一个窗口中间（200 项/512 KiB）：下一游标是最后**已下发**
    的身份键，下一请求从该键之后重新取候选，因此截断不会丢行，也不需要缓存
    EOF 或跨请求持锁。整窗都是 absent 时可见行为零，但窗口仍按 cutoff 前进。
    """
    repo = SyncRepository(db)
    owner_id = repo.owner_id
    if payload is None:
        phase = _SPARSE_PHASES[0]
        after = ("", "")
        expected_high_water = None
    else:
        phase = payload["phase"]
        after = (payload["type"], payload["id"])
        expected_high_water = payload.get("h")
    with db.read_snapshot():
        snapshot_row = _snapshot_row(db, snapshot_id)
        _assert_usable(snapshot_row, owner_id=owner_id, db=db)
        high_water = int(snapshot_row["high_water"])
    if expected_high_water is not None and int(expected_high_water) != high_water:
        raise SyncProtocolError(
            "cursor_expired", "快照水位与游标不一致，请重新创建快照", retryable=True
        )
    items: list[dict] = []
    page_bytes = 2
    has_more = False
    emitted: tuple[str, str, str] | None = None
    phase_index = _SPARSE_PHASES.index(phase)
    while phase_index < len(_SPARSE_PHASES) and not has_more:
        current_phase = _SPARSE_PHASES[phase_index]
        if current_phase != phase:
            after = ("", "")
        phase = current_phase
        while True:
            with db.read_snapshot():
                snapshot_row = _snapshot_row(db, snapshot_id)
                _assert_usable(snapshot_row, owner_id=owner_id, db=db)
                if _storage_kind(snapshot_row) != "sparse":
                    raise SyncProtocolError(
                        "cursor_expired", "快照存储格式已变化，请重新创建快照", retryable=True
                    )
                if int(snapshot_row["high_water"]) != high_water:
                    raise SyncProtocolError(
                        "cursor_expired", "快照水位已变化，请重新创建快照", retryable=True
                    )
                merged, cutoff, exhausted = _sparse_window(
                    db._conn, snapshot_id=snapshot_id, owner_id=owner_id,
                    phase=phase, after=after,
                )
            stopped = False
            for index, row in enumerate(merged):
                if len(items) >= _PAGE_MAX_ITEMS:
                    has_more = True
                    stopped = True
                    break
                candidate = _sparse_item(row)
                candidate_bytes = page_bytes + len(canonical_json(candidate).encode("utf-8"))
                if items:
                    candidate_bytes += 1  # 逗号分隔
                if items and candidate_bytes > _PAGE_MAX_BYTES:
                    has_more = True
                    stopped = True
                    break
                items.append(candidate)
                page_bytes = candidate_bytes
                after = (row["entity_type"], row["entity_id"])
                emitted = (phase, after[0], after[1])
                if len(items) >= _PAGE_MAX_ITEMS:
                    more_after = (
                        index + 1 < len(merged)
                        or not exhausted
                        or phase_index + 1 < len(_SPARSE_PHASES)
                    )
                    if more_after:
                        has_more = True
                        stopped = True
                        break
            if stopped:
                break
            if merged:
                after = (merged[-1]["entity_type"], merged[-1]["entity_id"])
            elif cutoff is not None:
                if cutoff <= after:
                    raise RuntimeError("sparse snapshot window made no progress")
                # 整窗被 absent 排除：没有可见行，但必须前进来避免死循环。
                after = cutoff
            if exhausted:
                break
        phase_index += 1
    next_cursor = None
    if has_more:
        if emitted is None:  # pragma: no cover - 防御性：上限只在已有或即将有可见项时触发
            raise RuntimeError("sparse snapshot page reported more without a position")
        next_cursor = cursors.mint(
            db, "snap", snapshot=snapshot_id, phase=emitted[0], type=emitted[1],
            id=emitted[2], h=high_water,
        )
    return {
        "snapshot_id": snapshot_id,
        "high_water": high_water,
        "cursor": cursor or "",
        "next_cursor": next_cursor,
        "complete": next_cursor is None,
        "page_bytes": page_bytes,
        "items": items,
    }


def _sparse_detail_metadata(db, *, snapshot_id: str, item):
    """窗口内只读固定版本详情的**元数据**（字节数 + 内容 hash）。

    不在读锁里读详情正文：一个窗口最多 400 行，真实详情单份可达 8 MiB，整窗
    读进内存既超预算也会把大段 JSON/hash 校验留在 SQLite 读事务内。锁外校验
    通过这里的 ``detail_hash`` 绑定稍后单份读取的正文。
    """
    return db._conn.execute(
        "SELECT d.detail_bytes, d.detail_hash FROM sync_entity_details d"
        " JOIN sync_snapshots s ON s.snapshot_id=?"
        " WHERE d.owner_id=s.owner_id AND d.entity_type=? AND d.entity_id=?"
        " AND d.entity_version=?",
        (snapshot_id, item["entity_type"], item["entity_id"],
         int(item["entity_version"])),
    ).fetchone()


def _read_detail_text(db, *, snapshot_id: str, item, expected_hash: str) -> str:
    """锁外单份读取详情正文，并用窗口内取得的 hash 绑定这次读取；内联投影也不能跳过详情验证。

    每个有详情的项单独一个短读事务、单份正文；读完立刻释放，不把整窗
    8 MiB 详情同时留在内存里。正文在两次读取之间被改写/删除都会在下面对不上
    hash 或读不到行，从而明确失败而不是当成没有正文。
    """
    with db.read_snapshot():
        _assert_usable(_snapshot_row(db, snapshot_id), owner_id=SyncRepository(db).owner_id, db=db)
        detail_row = _detail_row(db, snapshot_id=snapshot_id, item=item)
    if detail_row is None:
        raise _integrity_error("快照详情引用没有对应的固定版本详情，请重建快照")
    data = detail_row["detail_json"].encode("utf-8")
    if int(detail_row["detail_bytes"]) != len(data):
        raise _integrity_error("快照详情行字节数与内容不一致，请重建快照")
    if hashlib.sha256(data).hexdigest() != expected_hash:
        raise _integrity_error("快照详情内容在校验期间变化，请重建快照")
    return detail_row["detail_json"]


def _assert_sparse_item_integrity(db, item, metadata, *, snapshot_id: str,
                                  high_water: int) -> None:
    """锁外校验单个稀疏视图项：纯断言 + 单份详情（不整窗读正文）。

    校验强度与物化副本一致：身份/生命周期/墓碑水位/hash/详情 ref+bytes，以及
    out-of-line 投影由固定版本详情重建的 hash；区别只是取数据的方式——窗口内
    只拿元数据，正文一次一份，计算不在 SQLite 读事务里。
    """
    _assert_item_header(item, high_water=high_water)
    if item["lifecycle"] == "deleted":
        return
    if item["detail_ref"] is None:
        _assert_inline_projection(item)
        return
    if metadata is None:
        raise _integrity_error("快照详情引用没有对应的固定版本详情，请重建快照")
    if int(metadata["detail_bytes"]) != int(item["detail_bytes"] or 0):
        raise _integrity_error("快照详情字节数与固定版本详情不一致，请重建快照")
    text = _read_detail_text(
        db, snapshot_id=snapshot_id, item=item,
        expected_hash=metadata["detail_hash"],
    )
    if len(text.encode("utf-8")) != int(item["detail_bytes"] or 0):
        raise _integrity_error("快照详情字节数与固定版本详情不一致，请重建快照")
    if item["projection_json"] is None:
        _assert_out_of_line_detail(item, text)
        return
    _assert_inline_projection(item)


def _assert_sparse_view_integrity(db, *, snapshot_id: str, high_water: int,
                                  expected_count: int) -> None:
    """逐窗校验固定逻辑视图：身份/版本/hash/详情 ref+bytes/墓碑水位/条数。

    每个键范围窗口仍是一个独立短读事务，窗口内重验 owner/epoch/status/TTL 并
    取得固定输入（合并行 + 每行详情元数据）；JSON/hash 等纯校验与 out-of-line
    正文读取都在**锁释放之后**进行，单份详情一次一份。窗口之间状态变化（purge/
    淘汰/到期/restore）会在下一个窗口的重验里失败；最后 CAS 事务仍重验可读性/
    epoch/floor 并读回同一 H2。中止时抛 ``internal_error``（retryable），与
    物化副本完整性负控同口径。
    """
    repo = SyncRepository(db)
    owner_id = repo.owner_id
    checked = 0
    for phase in _SPARSE_PHASES:
        after: tuple[str, str] = ("", "")
        while True:
            with db.read_snapshot():
                row = _snapshot_row(db, snapshot_id)
                _assert_usable(row, owner_id=owner_id, db=db)
                if int(row["high_water"]) != high_water:
                    raise _integrity_error("快照水位在校验期间变化，请重建快照")
                merged, cutoff, exhausted = _sparse_window(
                    db._conn, snapshot_id=snapshot_id, owner_id=owner_id,
                    phase=phase, after=after,
                )
                window = [_sparse_integrity_item(entry) for entry in merged]
                metadata = [
                    None if (
                        item["lifecycle"] == "deleted" or item["detail_ref"] is None
                    ) else _sparse_detail_metadata(
                        db, snapshot_id=snapshot_id, item=item
                    )
                    for item in window
                ]
            for item, meta in zip(window, metadata):
                _assert_sparse_item_integrity(
                    db, item, meta, snapshot_id=snapshot_id, high_water=high_water,
                )
            checked += len(window)
            if checked > expected_count:
                raise _integrity_error("快照逻辑视图条数超过固定记录，请重建快照")
            if merged:
                after = (merged[-1]["entity_type"], merged[-1]["entity_id"])
            elif cutoff is not None:
                if cutoff <= after:
                    raise _integrity_error("快照逻辑视图无法推进，请重建快照")
                after = cutoff
            if exhausted:
                break
    if checked != expected_count:
        raise _integrity_error("快照逻辑视图条数与固定记录不一致，请重建快照")


def _fix_catch_up_high_water(db, repo, *, snapshot_id: str):
    """在调用方写事务内首次 CAS 固定 H2；已固定时读回同一值。"""
    row = _snapshot_row(db, snapshot_id)
    if row["catch_up_high_water"] is None:
        high_water_catch_up = repo.read_state()["published_seq"]
        db._conn.execute(
            "UPDATE sync_snapshots SET catch_up_high_water=?, status='complete',"
            " completed_at=? WHERE snapshot_id=? AND catch_up_high_water IS NULL",
            (high_water_catch_up, _iso(_now()), snapshot_id),
        )
        # 并发首次 complete 的另一方可能先固定了 H2：CAS 后必须读回真实值，
        # 不能把本次计算值当结果（第二次 UPDATE 命中 0 行）。
        row = _snapshot_row(db, snapshot_id)
    return row


def complete_snapshot(db, *, snapshot_id: str) -> dict:
    """首次完成时固定 H2，返回绑定 H/H2 的追赶游标；重试不漂。

    冻结协议里 complete 的请求体只有 snapshot_id，没有末页进度证明字段，
    因此这里校验的是**固定逻辑视图自身的完整性**（数量、逐项身份/版本/hash、
    详情 bytes/ref、墓碑水位），而不是假造一个客户端交付进度。

    稀疏视图逐窗校验（每窗一个短读事务；窗口内只取固定输入与详情元数据，
    JSON/hash 与 out-of-line 正文校验在锁外逐份进行）后才进入最后一个短写事务：
    重验 owner/epoch/status/TTL、下限与首次 CAS。物化副本保持原有单事务逐行
    校验。固定 H2 只在 CAS 后读回，重试与并发不会漂。
    """
    repo = SyncRepository(db)
    owner_id = repo.owner_id
    repo.ensure_read_model()
    with db.read_snapshot():
        row = _snapshot_row(db, snapshot_id)
        _assert_usable(row, owner_id=owner_id, db=db)
        kind = _storage_kind(row)
        high_water = int(row["high_water"])
        expected_count = int(row["page_count"] or 0)
    if kind == "sparse":
        _assert_sparse_view_integrity(
            db, snapshot_id=snapshot_id, high_water=high_water,
            expected_count=expected_count,
        )
    with db.transaction():
        # 先取写边界再读状态：否则并发的首次 complete 在 SELECT 与 CAS 之间提交时，
        # 本连接会在 rollback-journal 下因“读后升级写锁”返回 database is locked，
        # 而不是重读已固定的 H2。与 create 的写准入顺序一致。
        db._conn.execute("UPDATE sync_metadata SET updated_at=updated_at WHERE id=1")
        row = _snapshot_row(db, snapshot_id)
        _assert_usable(row, owner_id=owner_id, db=db)
        if _storage_kind(row) != kind:
            raise _integrity_error("快照存储格式在校验期间变化，请重建快照")
        if kind == "materialized":
            # 旧物化副本保持原有完整性负控：在同一事务内逐行复核固定副本。
            _assert_copy_integrity(
                db, snapshot_id=snapshot_id, high_water=int(row["high_water"]),
                expected_count=int(row["page_count"] or 0),
            )
        row = _fix_catch_up_high_water(db, repo, snapshot_id=snapshot_id)
        state = repo.read_state()
        if int(row["high_water"]) < int(state["cursor_floor"]):
            # 快照 H 之后历史正文已被清理（来源失效/purge 推进了下限）：追赶窗口
            # 不再可信，明确要求重建，而不是签发一个第一次请求就 cursor_expired
            # 的追赶游标。
            raise SyncProtocolError(
                "snapshot_expired",
                "快照追赶窗口已被清理，请重新创建快照",
                retryable=True,
            )
        cursor = cursors.mint(
            db,
            "changes",
            snapshot=snapshot_id,
            h=int(row["high_water"]),
            h2=int(row["catch_up_high_water"]),
            upper=int(row["catch_up_high_water"]),
            after=int(row["high_water"]),
            floor=int(state["cursor_floor"]),
        )
        return {
            "snapshot_id": snapshot_id,
            "high_water": int(row["high_water"]),
            "catch_up_high_water": int(row["catch_up_high_water"]),
            "catch_up_cursor": cursor,
            "completed_at": row["completed_at"],
            "released": True,
        }
