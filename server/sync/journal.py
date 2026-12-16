"""业务写入的同步日志登记（T13）。

契约要求「业务更新、变更日志（同事务 group_id/group_size）写在同一事务」
（``docs/contracts/android-sync-v1.md`` §4.1）。本模块提供唯一的登记入口：
调用方持有 ``Database._lock`` 且处于同一事务（``Database.transaction()``
或方法内部 commit 前），在 commit 之前调用这里；登记与业务写入要么一起
提交，要么一起回滚。

- ``SyncJournal`` 是单个事务的变更组；``flush`` 时回填 ``group_size``。
- ``entity_version`` 是同步投影自己的单调版本，与 ``draft_version`` /
  ``case_version`` / ``item_version`` 等业务版本独立：来源失效等场景即使
  业务版本不变也必须递增（T13 步骤 3）。
- 生命周期按 ``ENTITY_LIFECYCLES`` 冻结集合校验（T12 独审 F5），业务状态
  通过本模块的映射函数转换，客户端字符串不能直接落库。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

from . import details as detail_store
from .repository import SyncRepository
from .schema import (
    CHANGE_OPERATIONS,
    DEFAULT_OWNER,
    ENTITY_LIFECYCLES,
    ENTITY_TYPES,
    canonical_json,
)


class SyncJournalError(ValueError):
    """同步日志写入被拒绝（实体/生命周期/版本不合法）。"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_entity_lifecycle(entity_type: str, lifecycle: str) -> None:
    if entity_type not in ENTITY_TYPES:
        raise SyncJournalError(f"未知同步实体类型：{entity_type!r}")
    allowed = ENTITY_LIFECYCLES[entity_type]
    if lifecycle not in allowed:
        raise SyncJournalError(
            f"{entity_type} 不允许生命周期 {lifecycle!r}；允许：{sorted(allowed)}"
        )


# —— 业务状态 → 冻结生命周期 的显式映射 ————————————————————————

def diary_lifecycle(*, withdrawn: bool, deleted: bool = False) -> str:
    if deleted:
        return "deleted"
    return "withdrawn" if withdrawn else "active"


def item_lifecycle(status: str) -> str:
    return {
        "approved": "active",
        "ready_for_review": "active",
        "superseded": "superseded",
        "revoked": "revoked",
        "source_stale": "invalidated",
        "rejected": "invalidated",
    }.get(status, "invalidated")


def question_lifecycle(status: str) -> str:
    return {
        "open": "open",
        "answered": "answered",
        "deferred": "skipped",
        "dismissed": "skipped",
        "skipped": "skipped",
        "stale": "skipped",
    }.get(status, "skipped")


def candidate_lifecycle(status: str) -> str:
    return {
        "proposed": "proposed",
        "needs_clarification": "needs_clarification",
        "ready_for_review": "ready_for_review",
        "approved": "accepted",
        "rejected": "rejected",
        "source_stale": "invalidated",
    }.get(status, "invalidated")


def case_lifecycle(*, source_state: str, deleted: bool = False) -> str:
    if deleted:
        return "deleted"
    return "current" if source_state == "current" else "invalidated"


def operation_for_lifecycle(lifecycle: str) -> str:
    """冻结变化操作与实体生命周期的映射（T13 回修 F4）。

    契约 ``ChangeRecord.lifecycle`` 只有 ``upsert`` / ``delete`` /
    ``invalidate`` 三个值（``docs/contracts/android-sync-v1.md`` §4），而
    ``sync_changes`` 同时保存变更种类（``operation``）与实体生命周期
    （``lifecycle``）。T14 下发时以 ``operation`` 映射契约字段，因此：

    - 实体生命周期 ``invalidated``（来源失效、撤回、导出失效等）必须登记为
      ``invalidate``，否则客户端会把失效当普通 upsert；
    - 其余非删除变化是 ``upsert``（投影里携带 revoked/superseded 等状态）；
    - ``delete`` 只由显式墓碑路径给出，不从生命周期推断。
    """
    return "invalidate" if lifecycle == "invalidated" else "upsert"


class SyncJournal:
    """一个 SQLite 事务内的变更组。

    变更组由外层事务创建与提交：``Database.transaction()`` 通过
    ``shared_journal()`` 取得同一个实例，最外层提交前统一 ``flush()``。
    显式 ``with`` 只是拿到这个共享组的便捷写法，退出时不会 flush/close
    ——提前收尾会把一次业务事务拆成多个半组（T13 事务收尾反例 3）。
    """

    def __init__(self, db: Any, *, owner_id: str = DEFAULT_OWNER):
        if getattr(db, "_transaction_depth", 0) <= 0:
            # 登记与业务写入必须同事务：没有外层事务时，业务行会留在连接
            # 未提交的事务里，之后任何 _commit() 都可能把它单独提交
            # （T13 回修 F3 机制一）。宁可直接拒绝，也不留半提交。
            raise SyncJournalError(
                "同步登记必须与业务写入处于同一事务：请先用 Database.transaction() 包裹"
            )
        self._db = db
        self._conn = db._conn
        self.owner_id = owner_id
        self.group_id = f"grp-{uuid.uuid4().hex}"
        self._seqs: list[int] = []
        self._closed = False
        # 本组是否清除了私密历史正文（来源失效）；在 flush 时一次性推进下限，
        # 不能逐条推进，否则同一事务组的后续记录会把同组前几条挡在下限之外。
        self._floor_after_purge = False
        # 确保同步主体存在，epoch 供删除墓碑使用；同事务内不重复提交。
        self.epoch = SyncRepository(db).metadata()["epoch"]

    def record(
        self,
        *,
        entity_type: str,
        entity_id: str,
        lifecycle: str,
        projection: dict[str, Any] | None = None,
        operation: str | None = None,
        entity_version: int | None = None,
        diary_date: str | None = None,
        diary_generation: int | None = None,
    ) -> int:
        """登记一条变化并返回 committed_seq。必须在事务提交前调用。"""
        if self._closed:
            raise SyncJournalError("变更组已关闭，不能继续登记")
        validate_entity_lifecycle(entity_type, lifecycle)
        if operation is None:
            operation = operation_for_lifecycle(lifecycle)
        if operation not in CHANGE_OPERATIONS:
            raise SyncJournalError(f"未知变化操作：{operation!r}")
        if not entity_id:
            raise SyncJournalError("entity_id 不能为空")
        now = _now_iso()
        hint = dict(projection or {})
        row = self._conn.execute(
            "SELECT entity_version, diary_generation FROM sync_entity_registry"
            " WHERE owner_id=? AND entity_type=? AND entity_id=?",
            (self.owner_id, entity_type, entity_id),
        ).fetchone()
        current = int(row["entity_version"]) if row else 0
        if entity_version is None:
            entity_version = current + 1
        elif entity_version <= current:
            raise SyncJournalError(
                f"entity_version 必须递增：当前 {current}，收到 {entity_version}"
            )
        # 删除与来源失效立即停止发布正文：旧私密 ref 不得继续可读（墓碑/去重
        # 证明没有正文，保留在 registry 与日期表里）。
        # 在这之前（参数/版本校验通过后、旧同步投影被覆盖/私密详情被清除前）
        # 先为仍可读的稀疏父冻结该身份在 H 时的旧状态：写前副本只读旧同步
        # 投影/永久墓碑，不回读业务 latest；与业务/日志/详情同事务，任何失败
        # （含嵌套 savepoint 回滚）一起回滚。物化快照路径不受影响。
        detail_store.capture_preimages(
            self._conn,
            owner_id=self.owner_id,
            epoch=self.epoch,
            entity_type=entity_type,
            entity_id=entity_id,
            captured_at=now,
        )
        if operation == "delete" or (
            lifecycle == "invalidated"
            and entity_type in detail_store.PRIVATE_INVALIDATED_TYPES
        ):
            detail_store.purge_entity_details(
                self._conn,
                owner_id=self.owner_id,
                entity_type=entity_type,
                entity_id=entity_id,
            )
            if operation != "delete":
                # 清掉历史私密正文后，已发出的旧窗口不能再拼出“inner ref 存在但
                # outer 详情已消失”的伪有效旧 active 记录：本事务提交时把游标
                # 下限推进到整组末尾（见 flush），包含该历史的窗口明确
                # cursor_expired；新快照仍从当前 published_seq 起算，不被挡住。
                self._floor_after_purge = True
        if diary_generation is None:
            if diary_date:
                diary_generation = detail_store.current_date_generation(
                    self._conn, self.owner_id, diary_date
                )
            elif row is not None and row["diary_generation"] is not None:
                diary_generation = int(row["diary_generation"])
        # 在同一业务事务、业务写入之后捕获本次事件的固定版本详情与来源。
        detail: dict[str, Any] | None = None
        sources: list[tuple[str, str]] = []
        if operation != "delete":
            detail, sources = detail_store.capture_current(
                self._conn,
                owner_id=self.owner_id,
                entity_type=entity_type,
                entity_id=entity_id,
                entity_version=entity_version,
                lifecycle=lifecycle,
                hint=hint,
            )
        wire = detail_store.build_wire_projection(
            self._conn,
            owner_id=self.owner_id,
            entity_type=entity_type,
            entity_id=entity_id,
            entity_version=entity_version,
            lifecycle=lifecycle,
            detail=detail,
            hint=hint,
        )
        if operation != "delete" and wire is None:
            # 业务行已不存在（历史迁移/合成登记/purge 后的 CASCADE）时保留调用方
            # 冻结的状态投影或上一条冻结投影，绝不回读 latest；仍无法给出投影
            # 则拒绝写入半套变化。失效答案必须带安全无正文状态（不能 projection
            # 省略把状态 guard 一起跳过）。
            previous = self._conn.execute(
                "SELECT projection_json FROM sync_projection"
                " WHERE owner_id=? AND entity_type=? AND entity_id=?",
                (self.owner_id, entity_type, entity_id),
            ).fetchone()
            frozen = None
            if previous is not None and previous["projection_json"]:
                try:
                    frozen = json.loads(previous["projection_json"])
                except ValueError:
                    frozen = None
            if isinstance(frozen, dict):
                # 上一条冻结投影是完整 wire 投影：用它补全调用方只给状态字段的
                # 部分 hint（例如 purge 后 CASCADE 已删业务行的 answer），仍然
                # 不回读 latest 正文。
                wire = {**frozen, **hint, "entity_type": entity_type}
                if lifecycle == "invalidated":
                    if entity_type == "judgment_answer":
                        wire["state"] = "invalidated"
                        wire["answer_ref"] = None
                    elif entity_type == "candidate":
                        wire["state"] = "invalidated"
                        wire["item_ref"] = None
                    elif entity_type == "export_file":
                        wire["status"] = "invalidated"
            elif hint.get("entity_type"):
                wire = {**hint}
            else:
                # 业务行已不存在且调用方没有冻结状态（历史迁移/合成登记路径）：
                # 只保留类型标识，不编造正文、不回读 latest。
                wire = {"entity_type": entity_type}
        projection_json, projection_hash = detail_store.encode_projection(wire, None)
        # current 版本的预期详情字节事实（迁移 15）：必须和下面写入/替换/删除
        # 当前投影的同一事务维护，稀疏读页与 complete 才能区分“本来没有详情”
        # 与“注册后丢失”。删除路径不写详情，事实在删除投影处一起清掉。
        detail_bytes = 0
        if operation != "delete":
            _captured_detail, _captured_hash, detail_bytes = detail_store.store_capture(
                self._conn,
                owner_id=self.owner_id,
                entity_type=entity_type,
                entity_id=entity_id,
                entity_version=entity_version,
                lifecycle=lifecycle,
                detail=detail,
                sources=sources,
                captured_at=now,
            )
            # 投影里的跨实体详情引用（accepted candidate 的 item_ref）与本次
            # 版本详情同事务登记：目标版本在它仍被这一冻结版本引用时不能被 GC，
            # 失效后引用行随详情一起消失，目标才能真正回收。
            detail_store.store_nested_detail_refs(
                self._conn,
                owner_id=self.owner_id,
                entity_type=entity_type,
                entity_id=entity_id,
                entity_version=entity_version,
                projection=wire,
                captured_at=now,
            )
        self._conn.execute(
            """
            INSERT INTO sync_entity_registry(
              owner_id, entity_type, entity_id, entity_version, lifecycle,
              diary_date, diary_generation, committed_seq, created_at, updated_at,
              tombstone_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,NULL)
            ON CONFLICT(owner_id, entity_type, entity_id) DO UPDATE SET
              entity_version=excluded.entity_version,
              lifecycle=excluded.lifecycle,
              diary_date=COALESCE(excluded.diary_date, sync_entity_registry.diary_date),
              diary_generation=COALESCE(excluded.diary_generation, sync_entity_registry.diary_generation),
              committed_seq=excluded.committed_seq,
              updated_at=excluded.updated_at,
              tombstone_json=NULL
            """,
            (
                self.owner_id,
                entity_type,
                entity_id,
                entity_version,
                lifecycle,
                diary_date,
                diary_generation,
                None,
                now,
                now,
            ),
        )
        cursor = self._conn.execute(
            """
            INSERT INTO sync_changes(
              owner_id, group_id, group_size, entity_type, entity_id,
              entity_version, operation, lifecycle, projection_json,
              projection_hash, tombstone_json, committed_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                self.owner_id,
                self.group_id,
                1,
                entity_type,
                entity_id,
                entity_version,
                operation,
                lifecycle,
                projection_json,
                projection_hash,
                None,
                now,
            ),
        )
        seq = int(cursor.lastrowid)
        self._seqs.append(seq)
        self._conn.execute(
            "UPDATE sync_entity_registry SET committed_seq=?, updated_at=?"
            " WHERE owner_id=? AND entity_type=? AND entity_id=?",
            (seq, now, self.owner_id, entity_type, entity_id),
        )
        # 本次投影写入前仍有效的固定版本：当前投影被替换/移除后，它会失去
        # “当前引用”这一保护，必须在本事务显式登记为有界 GC 候选。
        prior_projection = self._conn.execute(
            "SELECT entity_version FROM sync_projection"
            " WHERE owner_id=? AND entity_type=? AND entity_id=?",
            (self.owner_id, entity_type, entity_id),
        ).fetchone()
        prior_version = (
            int(prior_projection["entity_version"]) if prior_projection is not None else None
        )
        if operation == "delete":
            self._conn.execute(
                "DELETE FROM sync_projection WHERE owner_id=? AND entity_type=? AND entity_id=?",
                (self.owner_id, entity_type, entity_id),
            )
            detail_store.clear_detail_expectation(
                self._conn,
                owner_id=self.owner_id,
                entity_type=entity_type,
                entity_id=entity_id,
            )
            tombstone = {
                "entity_type": entity_type,
                "entity_id": entity_id,
                "entity_version": entity_version,
                "generation": diary_generation or 1,
                "diary_date": diary_date,
                "committed_seq": seq,
                "epoch": self.epoch,
            }
            self._conn.execute(
                "UPDATE sync_changes SET tombstone_json=? WHERE seq=?",
                (canonical_json(tombstone), seq),
            )
            # registry 保留同一条无正文墓碑：日志被淘汰后新客户端仍能看到
            # 删除证明与日期 generation（快照也从这里复制墓碑）。
            self._conn.execute(
                "UPDATE sync_entity_registry SET tombstone_json=?, updated_at=?"
                " WHERE owner_id=? AND entity_type=? AND entity_id=?",
                (canonical_json(tombstone), now, self.owner_id, entity_type, entity_id),
            )
        elif projection_json is not None or projection_hash is not None:
            # 区分“没有逻辑投影”（wire=None，删除/无实体）与“逻辑投影合法但超过
            # 64 KiB 内联上限”（projection_json=None + 完整 hash）：后者必须保留
            # 当前实体行与 hash，否则 ready 后写过的大投影会让快照直接消失这个实体。
            self._conn.execute(
                """
                INSERT INTO sync_projection(
                  owner_id, entity_type, entity_id, entity_version, lifecycle,
                  projection_json, projection_hash, committed_seq, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(owner_id, entity_type, entity_id) DO UPDATE SET
                  entity_version=excluded.entity_version,
                  lifecycle=excluded.lifecycle,
                  projection_json=excluded.projection_json,
                  projection_hash=excluded.projection_hash,
                  committed_seq=excluded.committed_seq,
                  updated_at=excluded.updated_at
                """,
                (
                    self.owner_id,
                    entity_type,
                    entity_id,
                    entity_version,
                    lifecycle,
                    projection_json,
                    projection_hash,
                    seq,
                    now,
                ),
            )
            detail_store.set_detail_expectation(
                self._conn,
                owner_id=self.owner_id,
                entity_type=entity_type,
                entity_id=entity_id,
                entity_version=entity_version,
                detail_bytes=detail_bytes,
            )
        else:
            self._conn.execute(
                "DELETE FROM sync_projection WHERE owner_id=? AND entity_type=? AND entity_id=?",
                (self.owner_id, entity_type, entity_id),
            )
            detail_store.clear_detail_expectation(
                self._conn,
                owner_id=self.owner_id,
                entity_type=entity_type,
                entity_id=entity_id,
            )
        # 本实体已进入新版本：回收不再被当前投影/窗口内变化/有效快照/嵌套引用
        # 引用的旧同步详情副本（业务历史仍在业务表里）。新登记的版本刚刚落库，
        # 一定被引用，不会被误删。写区只在一个**有界窗口**（按版本升序、至多
        # ``MAX_ENTITY_RECLAIM_ROWS`` 行）内做引用复核，不按实体全部历史扫描；
        # 窗口外版本只在日志整组淘汰/快照副本删除/当前投影替换或删除/恢复登记
        # 这些真实事件后由维护轮（有界队列）复核。
        detail_store.reclaim_entity_detail_versions(
            self._conn,
            owner_id=self.owner_id,
            entity_type=entity_type,
            entity_id=entity_id,
        )
        # 前一当前版本刚刚失去投影保护：日志整组淘汰曾跳过它（它当时仍是当前
        # 投影），写区窗口又只覆盖实体最早的有界版本，所以这一释放方向必须
        # 显式入队，否则该固定版本会永久漏回收。是否真能删仍由维护轮按真实
        # 引用逐条复核，日志/快照/嵌套引用仍在时保持原 bytes。
        if prior_version is not None:
            detail_store.queue_projection_release_candidate(
                self._conn,
                owner_id=self.owner_id,
                entity_type=entity_type,
                entity_id=entity_id,
                entity_version=prior_version,
            )
        if diary_date and diary_generation:
            self._conn.execute(
                "INSERT INTO sync_date_generations(owner_id, diary_date, generation, entity_id, updated_at)"
                " VALUES (?,?,?,?,?)"
                " ON CONFLICT(owner_id, diary_date) DO UPDATE SET"
                " generation=MAX(sync_date_generations.generation, excluded.generation),"
                " entity_id=excluded.entity_id, updated_at=excluded.updated_at",
                (self.owner_id, diary_date, int(diary_generation), entity_id, now),
            )
        return seq

    def mark(self) -> tuple[tuple[int, ...], bool]:
        """记录保存点进入时的完整登记状态，供嵌套回滚原样恢复。

        purge 会在组内裁掉已被整组删除的 seq（``prune_missing_changes``），
        所以“列表长度”不能当保存点标记：裁尾会连带删掉保存点之前的真实
        记录，使声明的 ``group_size`` 小于实际存活行数。这里冻结完整 seq
        集合，`_floor_after_purge` 也在内——否则内层私密失效随 SQL 回滚，
        外层提交仍会推进游标下限，让有效游标无必要地过期。"""
        return (tuple(self._seqs), self._floor_after_purge)

    def prune_missing_changes(self) -> None:
        """purge 按完整事务组删除旧日志后，把本组计数裁到真实存活记录。

        删除是为了不留可重放的正文（draft 全文等）；但 ``group_size`` 与
        ``published_seq`` 必须继续等于提交时实际存在的组内记录数，否则客户端
        会看到“声明 N 条、实际更少”的半组。

        组查询必须带 ``owner_id``：本组的行都由 ``record`` 用 ``self.owner_id``
        写入，只看 ``group_id`` 会对全表（或整条覆盖索引）做 SCAN；补上 owner
        条件后命中 ``idx_sync_changes_owner_group(owner_id, group_id, seq)``，
        且另一个 owner 同名组的行不会被当成本组存活记录。"""
        if not self._seqs:
            return
        existing = {
            int(row[0])
            for row in self._conn.execute(
                "SELECT seq FROM sync_changes WHERE owner_id=? AND group_id=?",
                (self.owner_id, self.group_id),
            ).fetchall()
        }
        self._seqs = [seq for seq in self._seqs if seq in existing]

    def rollback_to(self, mark: tuple[tuple[int, ...], bool]) -> None:
        """嵌套保存点回滚：恢复进入保存点时的完整登记状态。

        该保存点内登记的变化已从库里撤销，组内计数同样不能保留它们，否则
        group_size 会大于组内实际记录数（契约 §10.4）；而被本保存点内 purge
        裁掉的更早记录随 ROLLBACK TO 重新出现在库里，必须一并恢复。"""
        seqs, floor_after_purge = mark
        self._seqs = list(seqs)
        self._floor_after_purge = bool(floor_after_purge)

    def flush(self) -> None:
        """回填事务组大小。由 ``Database.transaction()`` 在外层事务提交前调用。

        回填是提交的一部分：先写库再置 ``_closed``，这样回填本身失败（触发器
        拒绝、磁盘/约束错误）时组仍是打开状态，外层可以按普通业务失败处理，
        不会留下已经不能继续登记、却还要被提交的半组。

        回填同样按 ``owner_id`` 限定本组：缺 owner 条件时该 UPDATE 是全表
        SCAN，而且会连带改写另一个 owner 同名 ``group_id`` 已提交的行。"""
        if self._closed:
            return
        if self._seqs:
            self._conn.execute(
                "UPDATE sync_changes SET group_size=? WHERE owner_id=? AND group_id=?",
                (len(self._seqs), self.owner_id, self.group_id),
            )
            # 外层 flush 只推进已发布水位：内容在 record 时已冻结，这里不回读
            # 任何业务 latest。published_seq 在日志被清理后也不下降。
            self._conn.execute(
                "UPDATE sync_metadata SET published_seq=MAX(published_seq, ?), updated_at=?"
                " WHERE id=1",
                (max(self._seqs), _now_iso()),
            )
            # 水位的读回不在这里做（见 commit_facts）：flush 是提交路径，
            # 在这里读 metadata 会让一次通知事实的读取失败把已经写好的业务
            # 带回滚分支，而且无监听者/无变化的事务也会平白多一次读。
            if self._floor_after_purge:
                # 整组末尾即下限：旧窗口（含被清正文的历史）明确失效，本组新
                # 记录仍在新快照的 H=published_seq 之后可读。
                self._conn.execute(
                    "UPDATE sync_metadata SET cursor_floor=MAX(cursor_floor,"
                    " COALESCE((SELECT MAX(seq) FROM sync_changes),0)) WHERE id=1"
                )
        self._closed = True

    def _read_committed_watermark(self) -> tuple[str, int] | None:
        """读回本次提交真正落库的 ``(epoch, published_seq)``。

        读的是同事务里刚更新过的那一行（单行主键命中，不是仓储入口，不会
        bootstrap、不会回扫全库）。行缺失或字段不合法时返回 None：这时
        没有可信水位，就不发提示——不能拿组内最大 seq 冒充真实水位。

        类型必须按 SQLite 的真实返回类型核，不能用 ``int()`` 强转：非严格
        INTEGER 列里的小数会被截断成整数、字符串与 None 也会被强转成合法
        水位，于是损坏/异构恢复库会输出一个看起来正常、其实是伪造的水位。
        合法 0 与正常整数照常接受。
        """
        row = self._conn.execute(
            "SELECT epoch, published_seq FROM sync_metadata WHERE id=1"
        ).fetchone()
        if row is None:
            return None
        epoch = row["epoch"]
        if not isinstance(epoch, str) or not epoch:
            return None
        published_seq = row["published_seq"]
        if isinstance(published_seq, bool) or not isinstance(published_seq, int):
            return None
        if published_seq < 0:
            return None
        return (epoch, published_seq)

    def commit_facts(self) -> tuple[str, int] | None:
        """本次提交要发布的真实水位事实：``(epoch, head_seq)``。

        ``head_seq`` 是本次提交**真正落库**的 ``sync_metadata.published_seq``，
        这里从同事务里刚更新过的那一行读回（见 ``_read_committed_watermark``）。
        它不一定等于本组最大 seq：旧库回收全部日志后经完整备份/恢复，
        恢复库的 AUTOINCREMENT 计数从头开始，新插入的 seq 可能小于保留水位，
        真实水位仍是旧值——用组内最大 seq 冒充会让客户端拿一个偏小的水位
        去对账，静默跳过中间的真实变化。

        ``epoch`` 与水位取自同一行，保证两者自洽。

        **读回发生在这里、而不是 ``flush()`` 里**：``Database._commit_facts``
        先过监听者门（没有绑定监听者就不调用本方法），本方法再按“本次确实
        有变化”短路（没有变化就不读那一行）。于是无监听者、无变化的事务不
        会为通知多读一次 metadata；反过来，一次通知事实的读取失败也不会把
        已经写好的业务带回滚分支——异常由 ``Database._commit_facts`` 隔离，
        业务与提交后维护照常，只是这一轮不发提示。

        本组没有登记任何变化时返回 None（无变化的事务不发提示）。必须在
        外层 ``flush()`` 之后、变更组被丢弃之前调用。
        """
        if not self._seqs:
            return None
        return self._read_committed_watermark()

    def discard(self) -> None:
        """丢弃变更组：不再参与提交，也不再回填。

        用于外层事务结束（含失败回滚）后的清理。它只影响 Python 侧状态，不改
        库——事务是否已经提交由 SAVEPOINT 决定，不能靠这里补写。
        """
        self._closed = True
        self._seqs = []

    def __enter__(self) -> "SyncJournal":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        # 显式上下文不拥有事务，也不拥有提交点：共享组由外层事务统一回填并
        # 随最外层 RELEASE 提交，这里提前 flush/close 会把一次业务事务拆成
        # 多组（T13 事务收尾反例 3）。
        return None


def shared_journal(db: Any) -> SyncJournal:
    """当前业务事务的共享变更组。

    同一个外层 ``Database.transaction()`` 只创建一次：外层事务内每一次
    ``record_change``（日记/草稿/修订/候选/条目/题目/案例/导出/墓碑）都落在
    同一 ``group_id`` 下并连续编号，提交前统一回填 ``group_size``，满足契约
    §10.4「同一事务的记录连续且始终整组下发」。逐个路由手工拼分组会让一次
    业务事务变成多个半组，客户端无法整组应用。

    没有外层事务时 ``SyncJournal`` 直接拒绝（T13 回修 F3），因此这里拿到的
    一定是与业务写入同生共死的组。
    """
    journal = getattr(db, "_journal", None)
    if journal is None:
        journal = SyncJournal(db)
        db._journal = journal
    return journal


def record_change(
    db: Any,
    *,
    entity_type: str,
    entity_id: str,
    lifecycle: str,
    projection: dict[str, Any] | None = None,
    operation: str | None = None,
    entity_version: int | None = None,
    diary_date: str | None = None,
    diary_generation: int | None = None,
) -> int:
    """单条变化的便捷入口；仍必须在业务事务提交前调用。

    登记进入外层事务的共享组，不另起 group_id。"""
    return shared_journal(db).record(
        entity_type=entity_type,
        entity_id=entity_id,
        lifecycle=lifecycle,
        projection=projection,
        operation=operation,
        entity_version=entity_version,
        diary_date=diary_date,
        diary_generation=diary_generation,
    )


# —— 读取侧：CAS 令牌 ————————————————————————————————————

def entity_versions(db: Any, entity_type: str) -> dict[str, int]:
    """一次性读取某实体类型的全部同步版本。

    列表接口必须用它构造一致快照：先取业务行再读版本，另一个 SQLite 连接可在
    两次读之间提交，返回「旧正文 + 新版本」的错配令牌（CAS 令牌漂移）。
    因此它必须和业务行查询一起放在 ``Database.read_snapshot()`` 里。"""
    with db._lock:
        rows = db._conn.execute(
            "SELECT entity_id, entity_version FROM sync_entity_registry"
            " WHERE owner_id=? AND entity_type=?",
            (DEFAULT_OWNER, entity_type),
        ).fetchall()
    return {row["entity_id"]: int(row["entity_version"]) for row in rows}


def current_entity_version(db: Any, entity_type: str, entity_id: str) -> int:
    """同步投影的当前版本；没有登记过时为 0（首次写入后为 1）。

    与业务行配对返回给客户端时，必须和该业务行查询同属一个
    ``Database.read_snapshot()``，否则两个连接/事务提交会让令牌与正文错配。"""
    with db._lock:
        row = db._conn.execute(
            "SELECT entity_version FROM sync_entity_registry"
            " WHERE owner_id=? AND entity_type=? AND entity_id=?",
            (DEFAULT_OWNER, entity_type, entity_id),
        ).fetchone()
    return int(row["entity_version"]) if row else 0


def current_lifecycle(db: Any, entity_type: str, entity_id: str) -> str | None:
    with db._lock:
        row = db._conn.execute(
            "SELECT lifecycle FROM sync_entity_registry"
            " WHERE owner_id=? AND entity_type=? AND entity_id=?",
            (DEFAULT_OWNER, entity_type, entity_id),
        ).fetchone()
    return row["lifecycle"] if row else None


def dataset_eligibility_version(db: Any) -> int:
    """个人数据集资格版本：最后一次 personal_item 变化的 committed_seq。

    与判断训练包的 ``eligibility_version`` 分开；导出创建必须绑定它，
    防止客户端用过期快照创建导出。"""
    with db._lock:
        row = db._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM sync_changes"
            " WHERE owner_id=? AND entity_type='personal_item'",
            (DEFAULT_OWNER,),
        ).fetchone()
    return int(row[0]) if row else 0
