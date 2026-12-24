"""同步底座仓储：服务端主体、epoch 校验与能力发现。

T12 只提供底座能力：

- ``sync_metadata`` 单例由服务器在首次访问时生成并持久化，正常重启
  （同一数据库文件）保持 ``server_id``/``epoch`` 稳定；恢复备份、替换
  数据库或大范围 purge 后的 epoch 轮换由 T16 在恢复路径实现。
- ``owner_id`` 来自服务端 metadata，方法不接受 owner 参数，客户端不能
  指定 owner 或跨空间读取。
- 协议版本与 epoch 不匹配时返回结构化错误（契约 §6），供 T13–T15 的
  快照/变化/操作路由复用。

快照、变化、回执与操作写入不在本单；T14/T15 在本仓储上扩展。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from . import details as detail_store
from .schema import (
    CONTRACT_VERSION,
    DEFAULT_OWNER,
    FEATURES,
    LIMITS,
    READ_MODEL_VERSION,
    SyncSchemaCompatibilityError,
    canonical_json,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class SyncProtocolError(RuntimeError):
    """结构化同步协议错误：code/message/retryable 与契约 §6 对齐。"""

    def __init__(self, code: str, message: str, *, retryable: bool = False,
                 current_state: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.current_state = current_state

    def as_error(self) -> dict[str, str | bool]:
        payload: dict[str, str | bool] = {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.current_state is not None:
            payload["current_state"] = self.current_state
        return payload


class SyncRepository:
    def __init__(self, database):
        self._db = database

    # —— 主体 ————————————————————————————————————————————————

    def metadata(self) -> dict:
        """读取（必要时生成）服务端主体。生成只发生一次并落库。

        连接与其余 ``Database`` 访问共享同一把可重入锁；本方法整体持锁，
        避免并发读取与另一线程的生成提交在共享 sqlite3 连接上交错
        （LAYA-21 回修 F1：capabilities 并发下曾出现间歇 500）。
        """
        with self._db._lock:
            row = self._select_metadata()
            if row is None:
                return self._create_metadata()
            self._assert_supported(row)
            return dict(row)

    @property
    def owner_id(self) -> str:
        """服务端单用户空间 owner；调用方不得传入客户端提供的 owner。"""
        return self.metadata()["owner_id"]

    def subject(self) -> dict[str, str]:
        meta = self.metadata()
        return {
            "server_id": meta["server_id"],
            "owner_id": meta["owner_id"],
            "epoch": meta["epoch"],
        }

    # —— 能力 ————————————————————————————————————————————————

    def capabilities(self) -> dict:
        """能力发现：冻结的 contract_version/limits + 已实现操作 + 服务端主体。"""
        meta = self.metadata()
        return {
            "contract_version": CONTRACT_VERSION,
            "server_id": meta["server_id"],
            "owner_id": meta["owner_id"],
            "epoch": meta["epoch"],
            "limits": dict(LIMITS),
            "features": list(FEATURES),
        }

    # —— 请求前置校验 ————————————————————————————————————————

    def assert_epoch(self, epoch: str | None) -> None:
        """请求声明的 epoch 必须等于当前数据库世代，否则不查回执、不落库。"""
        current = self.metadata()["epoch"]
        if epoch != current:
            raise SyncProtocolError(
                "epoch_changed",
                "数据库世代已变化，请隔离未发送草稿并重建快照",
                current_state=current,
            )

    def assert_contract_version(self, version: str | None) -> None:
        """不兼容协议版本明确拒绝，不静默重释已发送操作。"""
        if version != CONTRACT_VERSION:
            raise SyncProtocolError(
                "invalid_request",
                f"不支持的同步协议版本：{version!r}",
            )

    # —— 操作回执与离线身份映射 ————————————————————————————————
    #
    # 调用方必须在真实 SQLite 写边界内（``Database.transaction()`` 里已做一次
    # sync_metadata 写入）使用这些 helper：本类的 RLock 与 ready 时只读的
    # ensure_read_model 都不是跳连接的写准入。

    def find_receipt(self, op_id: str):
        return self._db._conn.execute(
            "SELECT * FROM sync_operation_receipts WHERE op_id=?", (op_id,)
        ).fetchone()

    def record_receipt(
        self,
        *,
        op_id: str,
        owner_id: str,
        request_hash: str,
        state: str,
        result: dict,
        epoch: str,
        applied: bool,
        entity_type: str | None = None,
        entity_id: str | None = None,
        entity_version: int | None = None,
        committed_seq: int | None = None,
    ) -> None:
        """写入最小去重结果；必须与业务写入处于同一事务。"""
        now = _now_iso()
        self._db._conn.execute(
            "INSERT INTO sync_operation_receipts("
            " op_id, owner_id, request_hash, state, result_json, entity_type,"
            " entity_id, entity_version, committed_seq, epoch, applied,"
            " created_at, updated_at"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                op_id,
                owner_id,
                request_hash,
                state,
                canonical_json(result),
                entity_type,
                entity_id,
                entity_version,
                committed_seq,
                epoch,
                1 if applied else 0,
                now,
                now,
            ),
        )

    def find_client_entity(self, owner_id: str, client_entity_id: str):
        return self._db._conn.execute(
            "SELECT * FROM sync_client_entity_ids"
            " WHERE owner_id=? AND client_entity_id=?",
            (owner_id, client_entity_id),
        ).fetchone()

    def record_client_entity(
        self, *, owner_id: str, client_entity_id: str,
        entity_type: str, entity_id: str,
    ) -> None:
        """登记永久客户端身份映射；同键不同实体是内部不一致，不能静默覆盖。"""
        self._db._conn.execute(
            "INSERT INTO sync_client_entity_ids("
            " owner_id, client_entity_id, entity_type, entity_id, created_at"
            ") VALUES (?,?,?,?,?)",
            (owner_id, client_entity_id, entity_type, entity_id, _now_iso()),
        )


    # —— 内部 ————————————————————————————————————————————————

    # —— 读模型 ————————————————————————————————————————————

    def read_state(self) -> dict:
        """读模型状态：ready/已发布水位/游标下限/epoch。"""
        meta = self.metadata()
        return {
            "ready": int(meta.get("read_model_version") or 0) >= READ_MODEL_VERSION,
            "read_model_version": int(meta.get("read_model_version") or 0),
            "published_seq": int(meta.get("published_seq") or 0),
            "cursor_floor": int(meta.get("cursor_floor") or 0),
            "epoch": meta["epoch"],
            "server_id": meta["server_id"],
            "owner_id": meta["owner_id"],
            "ready_at": meta.get("ready_at"),
        }

    def ensure_read_model(self) -> dict:
        """公开读入口：复用隔离构建/有界发布，ready 时仅返回已提交状态。"""
        from . import bootstrap

        return bootstrap._ensure_published(
            self._db, budget_seconds=bootstrap.DEFAULT_BUDGET_SECONDS
        )

    def _ensure_private_read_model(self) -> dict:
        """仅在已核身份的可丢弃副本内，原子捕获九类实体；原文版本语义不变。"""
        state = self.read_state()  # metadata 缺失时仍走既有惰性创建。
        if state["ready"]:
            return state
        with self._db.transaction():
            conn = self._db._conn
            # 立即取得写锁，使并发 bootstrap 在这一步排队而不是各自扫描。
            conn.execute("UPDATE sync_metadata SET updated_at=updated_at WHERE id=1")
            row = self._select_metadata()
            if row is not None and int(row["read_model_version"] or 0) >= READ_MODEL_VERSION:
                return self.read_state()
            self._bootstrap_read_model(
                conn,
                owner_id=row["owner_id"] if row else DEFAULT_OWNER,
                epoch=row["epoch"] if row else "",
            )
            max_seq = int(
                conn.execute("SELECT COALESCE(MAX(seq), 0) FROM sync_changes").fetchone()[0]
            )
            now = _now_iso()
            conn.execute(
                "UPDATE sync_metadata SET read_model_version=?, published_seq=?, cursor_floor=?,"
                " ready_at=?, updated_at=? WHERE id=1",
                (READ_MODEL_VERSION, max_seq, max_seq, now, now),
            )
        return self.read_state()

    def _register_baseline_entity(self, conn, *, owner_id, entity_type, entity_id,
                                  version, lifecycle, hint, baseline_seq, now):
        """只登记基线身份；不捕获正文、不写 journal，也不推进已有版本。"""
        diary_date = hint.get("diary_date")
        diary_generation = hint.get("diary_generation")
        conn.execute(
            """
            INSERT INTO sync_entity_registry(
              owner_id, entity_type, entity_id, entity_version, lifecycle,
              diary_date, diary_generation, committed_seq, created_at, updated_at,
              tombstone_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,NULL)
            ON CONFLICT(owner_id, entity_type, entity_id) DO UPDATE SET
              lifecycle=excluded.lifecycle,
              diary_date=COALESCE(excluded.diary_date, sync_entity_registry.diary_date),
              diary_generation=COALESCE(excluded.diary_generation, sync_entity_registry.diary_generation),
              committed_seq=COALESCE(sync_entity_registry.committed_seq, excluded.committed_seq),
              updated_at=excluded.updated_at
            """,
            (
                owner_id,
                entity_type,
                entity_id,
                version,
                lifecycle,
                diary_date,
                diary_generation,
                baseline_seq if baseline_seq >= 1 else None,
                now,
                now,
            ),
        )

    def _ensure_legacy_registry(self, conn, entity_type: str, entity_id: str) -> bool:
        """冷期只补日记/草稿身份；不冻结无日志正文，也不修复 ready 库的缺行。"""
        if entity_type not in {"diary", "draft"}:
            raise ValueError("不支持的初始登记类型")
        state = self.read_state()
        owner_id = state["owner_id"]
        if conn.execute(
            "SELECT 1 FROM sync_entity_registry WHERE owner_id=?"
            " AND entity_type=? AND entity_id=?", (owner_id, entity_type, entity_id),
        ).fetchone() is not None:
            return True
        if state["ready"]:
            return False
        row = conn.execute(
            "SELECT diary_date, withdrawn FROM diaries WHERE id=? AND owner_id=?",
            (entity_id, owner_id),
        ).fetchone()
        if row is None or (entity_type == "draft" and conn.execute(
            "SELECT 1 FROM diary_drafts WHERE diary_id=?", (entity_id,),
        ).fetchone() is None) or conn.execute(
            "SELECT 1 FROM sync_changes WHERE owner_id=? AND entity_type=?"
            " AND entity_id=? AND operation='delete' LIMIT 1", (owner_id, entity_type, entity_id),
        ).fetchone() is not None:
            return False
        hint = {}
        lifecycle = "active"
        if entity_type == "diary":
            from .journal import diary_lifecycle

            lifecycle = diary_lifecycle(withdrawn=bool(row["withdrawn"]))
            hint = {"diary_date": row["diary_date"],
                    "diary_generation": detail_store.current_date_generation(conn, owner_id, row["diary_date"])}
        high = int(conn.execute("SELECT COALESCE(MAX(seq),0) FROM sync_changes").fetchone()[0])
        self._register_baseline_entity(
            conn, owner_id=owner_id, entity_type=entity_type, entity_id=entity_id,
            version=1, lifecycle=lifecycle, hint=hint, baseline_seq=high, now=_now_iso(),
        )
        return True

    def _bootstrap_read_model(self, conn, *, owner_id: str, epoch: str) -> None:
        """盘点九类现存实体与已知永久墓碑，建立读模型基线。

        已登记实体不推进版本（保已有 CAS/outerV），只补基线详情/投影；
        未登记旧实体以 outerV=1 + 当前 wire 投影/详情/来源首次登记。
        已知永久墓碑（registry.tombstone_json 非空）原样保留，不复活、不重建正文。
        """
        from .journal import (
            candidate_lifecycle,
            case_lifecycle,
            diary_lifecycle,
            item_lifecycle,
            question_lifecycle,
        )

        baseline_seq = int(
            conn.execute("SELECT COALESCE(MAX(seq), 0) FROM sync_changes").fetchone()[0]
        )
        now = _now_iso()

        # 先依据既有 registry 与已冻结 delete 日志圈定永久删除事实，再盘点业务行。
        # 旧 T13 purge 对修订写的是 lifecycle='invalidated' + operation='delete'，
        # 只看 lifecycle='deleted' 会把已删修订当活动实体重建正文，因此两种事实都
        # 必须沿用；registry 若已在删除之后再次登记（committed_seq 更大），说明该
        # 日志不是当前事实，不能反过来把新状态改成墓碑。
        delete_facts: dict[tuple[str, str], dict] = {}
        for row in conn.execute(
            "SELECT entity_type, entity_id, entity_version, seq, tombstone_json"
            " FROM sync_changes WHERE owner_id=? AND operation='delete' ORDER BY seq",
            (owner_id,),
        ).fetchall():
            delete_facts[(row["entity_type"], row["entity_id"])] = {
                "entity_version": int(row["entity_version"]),
                "seq": int(row["seq"]),
                "tombstone_json": row["tombstone_json"],
            }
        for row in conn.execute(
            "SELECT entity_type, entity_id, entity_version, committed_seq, tombstone_json"
            " FROM sync_entity_registry WHERE owner_id=? AND lifecycle='deleted'",
            (owner_id,),
        ).fetchall():
            delete_facts.setdefault(
                (row["entity_type"], row["entity_id"]),
                {
                    "entity_version": int(row["entity_version"]),
                    "seq": int(row["committed_seq"] or 0),
                    "tombstone_json": row["tombstone_json"],
                },
            )
        permanent: set[tuple[str, str]] = set()
        for (entity_type, entity_id), fact in delete_facts.items():
            registry = conn.execute(
                "SELECT entity_version, diary_generation, diary_date, committed_seq,"
                " tombstone_json FROM sync_entity_registry"
                " WHERE owner_id=? AND entity_type=? AND entity_id=?",
                (owner_id, entity_type, entity_id),
            ).fetchone()
            if registry is not None and registry["committed_seq"] is not None:
                if int(registry["committed_seq"]) > int(fact["seq"]):
                    continue  # 删除后又登记了新状态：不能回溯成墓碑
            if registry is not None and registry["tombstone_json"]:
                permanent.add((entity_type, entity_id))
                continue
            version = (
                int(registry["entity_version"])
                if registry is not None
                else int(fact["entity_version"])
            )
            generation = (
                int(registry["diary_generation"] or 1) if registry is not None else 1
            )
            diary_date = registry["diary_date"] if registry is not None else None
            seq = int(fact["seq"] or 0)
            if fact["tombstone_json"]:
                # 旧日志里的墓碑已是冻结的无正文删除证明（含 generation/日期/seq）。
                tombstone_text = fact["tombstone_json"]
            else:
                tombstone_text = canonical_json(
                    {
                        "entity_type": entity_type,
                        "entity_id": entity_id,
                        "entity_version": version,
                        "generation": generation,
                        "diary_date": diary_date,
                        "committed_seq": max(seq, 1),
                        "epoch": epoch,
                    }
                )
            if registry is None:
                # 全量 purge 后业务行已不在、registry 也可能被连带清掉的历史：
                # 只重建无正文登记，供快照下发墓碑。
                conn.execute(
                    "INSERT INTO sync_entity_registry("
                    " owner_id, entity_type, entity_id, entity_version, lifecycle,"
                    " diary_date, diary_generation, committed_seq, created_at, updated_at,"
                    " tombstone_json"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        owner_id,
                        entity_type,
                        entity_id,
                        version,
                        "deleted",
                        diary_date,
                        generation,
                        max(seq, 1),
                        now,
                        now,
                        tombstone_text,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE sync_entity_registry SET tombstone_json=?, updated_at=?"
                    " WHERE owner_id=? AND entity_type=? AND entity_id=?",
                    (tombstone_text, now, owner_id, entity_type, entity_id),
                )
            permanent.add((entity_type, entity_id))

        def baseline(entity_type: str, entity_id: str, lifecycle: str,
                     hint: dict) -> None:
            existing = conn.execute(
                "SELECT entity_version, lifecycle, tombstone_json FROM sync_entity_registry"
                " WHERE owner_id=? AND entity_type=? AND entity_id=?",
                (owner_id, entity_type, entity_id),
            ).fetchone()
            if existing is not None:
                if existing["tombstone_json"] or (entity_type, entity_id) in permanent:
                    return
                if existing["lifecycle"] == "deleted":
                    return
                # 基线不得降低已有安全状态：已失效的私密实体不能被重建为 active
                # 并重新发布旧正文（例如首次 ensure 发生在失效登记之后）。
                if (
                    existing["lifecycle"] == "invalidated"
                    and entity_type in detail_store.PRIVATE_INVALIDATED_TYPES
                ):
                    lifecycle = "invalidated"
            version = int(existing["entity_version"]) if existing else 1
            if existing is not None and not (
                existing["lifecycle"] == "invalidated"
                and entity_type in detail_store.PRIVATE_INVALIDATED_TYPES
            ):
                key = (owner_id, entity_type, entity_id, version)
                frozen = conn.execute(
                    "SELECT detail_bytes,lifecycle FROM sync_entity_details"
                    " WHERE owner_id=? AND entity_type=? AND entity_id=? AND entity_version=?",
                    key,
                ).fetchone()
                projection = conn.execute(
                    "SELECT projection_json,lifecycle,updated_at FROM sync_projection"
                    " WHERE owner_id=? AND entity_type=? AND entity_id=? AND entity_version=?",
                    key,
                ).fetchone()
                if (frozen is not None and projection is not None
                        and frozen["lifecycle"] == existing["lifecycle"] == projection["lifecycle"]):
                    # 同 outerV 的完整内容不可从业务 latest 重捕获；仅补旧迁移派生事实。
                    detail_store.set_detail_expectation(
                        conn, owner_id=owner_id, entity_type=entity_type, entity_id=entity_id,
                        entity_version=version, detail_bytes=int(frozen["detail_bytes"]),
                    )
                    detail_store._insert_nested_detail_refs(
                        conn, owner_id=owner_id, entity_type=entity_type, entity_id=entity_id,
                        entity_version=version,
                        projection=json.loads(projection["projection_json"])
                        if projection["projection_json"] is not None else None,
                        captured_at=projection["updated_at"],
                    )
                    return
            detail, sources = detail_store.capture_current(
                conn,
                owner_id=owner_id,
                entity_type=entity_type,
                entity_id=entity_id,
                entity_version=version,
                lifecycle=lifecycle,
                hint=hint,
            )
            wire = detail_store.build_wire_projection(
                conn,
                owner_id=owner_id,
                entity_type=entity_type,
                entity_id=entity_id,
                entity_version=version,
                lifecycle=lifecycle,
                detail=detail,
                hint=hint,
            )
            projection_json, projection_hash = detail_store.encode_projection(wire, None)
            _captured_detail, _captured_hash, detail_bytes = detail_store.store_capture(
                conn,
                owner_id=owner_id,
                entity_type=entity_type,
                entity_id=entity_id,
                entity_version=version,
                lifecycle=lifecycle,
                detail=detail,
                sources=sources,
                captured_at=now,
            )
            if wire is not None and detail is not None:
                # 基线与正常 record 必须用同一冻结 wire 登记跨实体引用：
                # accepted candidate 的 item_ref 在首次 ensure 时就已经发布，
                # 只在 journal 路径登记的话，bootstrap 生成的边会在旧 item
                # 版本被日志淘汰/同实体回收时失去保护（当前发布的旧 ref 变成
                # 不可读）。同一事务内、同一 outerV，不靠读时取 latest。
                detail_store.store_nested_detail_refs(
                    conn,
                    owner_id=owner_id,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    entity_version=version,
                    projection=wire,
                    captured_at=now,
                )
            self._register_baseline_entity(
                conn, owner_id=owner_id, entity_type=entity_type, entity_id=entity_id,
                version=version, lifecycle=lifecycle, hint=hint,
                baseline_seq=baseline_seq, now=now,
            )
            if wire is not None:
                conn.execute(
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
                        owner_id,
                        entity_type,
                        entity_id,
                        version,
                        lifecycle,
                        projection_json,
                        projection_hash,
                        max(baseline_seq, 1),
                        now,
                    ),
                )
                # 与当前投影同事务登记预期详情字节（迁移 15）：基线也是真实的
                # “current 版本 + 固定详情”写入点，稀疏快照的读页/complete 依赖它。
                detail_store.set_detail_expectation(
                    conn,
                    owner_id=owner_id,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    entity_version=version,
                    detail_bytes=detail_bytes,
                )

        for row in conn.execute("SELECT id, diary_date, withdrawn FROM diaries").fetchall():
            generation = detail_store.current_date_generation(
                conn, owner_id, row["diary_date"]
            )
            baseline(
                "diary",
                row["id"],
                diary_lifecycle(withdrawn=bool(row["withdrawn"])),
                {
                    "diary_date": row["diary_date"],
                    "diary_generation": generation,
                    "withdrawn": bool(row["withdrawn"]),
                },
            )
            conn.execute(
                "INSERT INTO sync_date_generations(owner_id, diary_date, generation, entity_id, updated_at)"
                " VALUES (?,?,?,?,?)"
                " ON CONFLICT(owner_id, diary_date) DO UPDATE SET"
                " generation=MAX(sync_date_generations.generation, excluded.generation),"
                " entity_id=CASE WHEN excluded.generation>sync_date_generations.generation"
                " THEN excluded.entity_id ELSE COALESCE(sync_date_generations.entity_id,excluded.entity_id) END,"
                " updated_at=CASE WHEN excluded.generation>sync_date_generations.generation"
                " THEN excluded.updated_at ELSE sync_date_generations.updated_at END",
                (owner_id, row["diary_date"], generation, row["id"], now),
            )
        for row in conn.execute("SELECT diary_id FROM diary_drafts").fetchall():
            baseline("draft", row["diary_id"], "active", {})
        for row in conn.execute(
            "SELECT id, diary_id, revision_no, body_hash, template_version FROM diary_revisions"
        ).fetchall():
            baseline(
                "revision",
                row["id"],
                "active",
                {
                    "revision_no": int(row["revision_no"]),
                    "body_hash": row["body_hash"],
                    "template_version": row["template_version"],
                    "diary_id": row["diary_id"],
                },
            )
        for row in conn.execute(
            "SELECT case_id, MAX(case_version) AS v FROM judgment_case_versions GROUP BY case_id"
        ).fetchall():
            state = conn.execute(
                "SELECT source_state FROM judgment_case_versions WHERE case_id=? AND case_version=?",
                (row["case_id"], row["v"]),
            ).fetchone()
            baseline(
                "judgment_case",
                row["case_id"],
                case_lifecycle(source_state=(state["source_state"] if state else "stale")),
                {"case_version": int(row["v"])},
            )
        for row in conn.execute(
            "SELECT id, case_id, expected_case_version FROM judgment_answers"
        ).fetchall():
            # answer 的活性跟随它**绑定的 case 版本**（expected_case_version），
            # 不能拿该 case 的最新版本代替：V1 绑定 stale、V3 才 current 时，
            # 旧回答必须保持失效，首次基线不得把它复活成 active。
            bound = conn.execute(
                "SELECT source_state FROM judgment_case_versions"
                " WHERE case_id=? AND case_version=?",
                (row["case_id"], int(row["expected_case_version"] or 0)),
            ).fetchone()
            if bound is not None:
                answer_lifecycle = (
                    "active" if bound["source_state"] == "current" else "invalidated"
                )
            else:
                any_version = conn.execute(
                    "SELECT 1 FROM judgment_case_versions WHERE case_id=? LIMIT 1",
                    (row["case_id"],),
                ).fetchone()
                if any_version is not None:
                    # 案例有版本历史却找不到绑定的那一版：无法证明它仍然有效，
                    # 按失效处理，不默认 active。
                    answer_lifecycle = "invalidated"
                else:
                    # 完全没有案例版本行（更旧的库）：只能沿用 registry 里该
                    # case 的已知安全状态，仍不把 deleted/invalidated 复活。
                    case_state = conn.execute(
                        "SELECT lifecycle FROM sync_entity_registry"
                        " WHERE owner_id=? AND entity_type='judgment_case' AND entity_id=?",
                        (owner_id, row["case_id"]),
                    ).fetchone()
                    answer_lifecycle = (
                        "active"
                        if case_state is None or case_state["lifecycle"] == "current"
                        else "invalidated"
                    )
            baseline(
                "judgment_answer",
                row["id"],
                answer_lifecycle,
                {"case_id": row["case_id"]},
            )
        for row in conn.execute(
            "SELECT id, item_version, status, lineage_json, source_json FROM dataset_items"
        ).fetchall():
            lineage = detail_store._obj(row["lineage_json"])
            source = detail_store._obj(row["source_json"])
            baseline(
                "personal_item",
                row["id"],
                item_lifecycle(row["status"]),
                {
                    "item_version": int(row["item_version"]),
                    "status": row["status"],
                    "export_eligible": detail_store.personal_item_export_eligible(
                        status=row["status"],
                        lineage=lineage,
                        source=source,
                    ),
                },
            )
        for row in conn.execute(
            "SELECT id, question_version, status FROM questions_v2"
        ).fetchall():
            baseline(
                "question",
                row["id"],
                question_lifecycle(row["status"]),
                {"question_version": int(row["question_version"])},
            )
        for row in conn.execute("SELECT id, status FROM candidates").fetchall():
            baseline("candidate", row["id"], candidate_lifecycle(row["status"]), {})
        for row in conn.execute(
            "SELECT id, status FROM dataset_exports WHERE status IN ('succeeded','invalidated')"
        ).fetchall():
            baseline(
                "export_file",
                row["id"],
                "ready" if row["status"] == "succeeded" else "invalidated",
                {},
            )

        # 旧永久墓碑（T13 删除）在上面已按冻结 delete 日志/registry 回填；这里
        # 只保底处理“仍缺墓碑但已永久禁读”的登记（例如 lifecycle=deleted 且旧
        # 日志已不存在的库），仍不重建任何正文。
        for tomb in conn.execute(
            "SELECT entity_type, entity_id, entity_version, diary_generation, diary_date, committed_seq"
            " FROM sync_entity_registry WHERE owner_id=? AND lifecycle='deleted'"
            " AND tombstone_json IS NULL",
            (owner_id,),
        ).fetchall():
            tombstone = {
                "entity_type": tomb["entity_type"],
                "entity_id": tomb["entity_id"],
                "entity_version": int(tomb["entity_version"]),
                "generation": int(tomb["diary_generation"] or 1),
                "diary_date": tomb["diary_date"],
                "committed_seq": max(int(tomb["committed_seq"] or baseline_seq), 1),
                "epoch": epoch,
            }
            conn.execute(
                "UPDATE sync_entity_registry SET tombstone_json=?"
                " WHERE owner_id=? AND entity_type=? AND entity_id=? AND lifecycle='deleted'",
                (
                    canonical_json(tombstone),
                    owner_id,
                    tomb["entity_type"],
                    tomb["entity_id"],
                ),
            )

    def _select_metadata(self):
        # 调用方必须持有 self._db._lock（metadata()/ _create_metadata() 均持有）。
        return self._db._conn.execute(
            "SELECT * FROM sync_metadata WHERE id = 1"
        ).fetchone()

    def _create_metadata(self) -> dict:
        now = _now_iso()
        server_id = f"srv-{uuid.uuid4().hex}"
        epoch = f"ep-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:12]}"
        with self._db._lock:
            # 并发/多进程下只允许一个赢家：落库后一律读回已存身份。
            self._db._conn.execute(
                "INSERT OR IGNORE INTO sync_metadata"
                "(id, contract_version, server_id, owner_id, epoch, created_at, updated_at)"
                " VALUES (1, ?, ?, ?, ?, ?, ?)",
                (CONTRACT_VERSION, server_id, DEFAULT_OWNER, epoch, now, now),
            )
            self._db._commit()
            row = self._select_metadata()
        assert row is not None
        self._assert_supported(row)
        return dict(row)

    @staticmethod
    def _assert_supported(row) -> None:
        if row["contract_version"] != CONTRACT_VERSION:
            raise SyncSchemaCompatibilityError(
                "数据库的同步契约版本不受此程序支持；请使用兼容版本，禁止继续写入"
            )
        if not row["server_id"] or not row["owner_id"] or not row["epoch"]:
            raise SyncSchemaCompatibilityError("同步元信息不完整；请先核对迁移或恢复状态")
