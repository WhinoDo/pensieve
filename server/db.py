"""SQLite persistence for cases, sessions, drafts, revisions, and jobs."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import sqlite3
import threading
import uuid
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .migrations import check_schema_compatibility, run_migrations
from .personal import content_hash as personal_content_hash
from .schema import SchemaError, validate_row
from .spans import (
    decode_wire_spans,
    encode_wire_spans,
    validate_wire_spans,
)
from .sync.details import (
    current_date_generation,
    next_date_generation,
    personal_item_export_eligible,
)
from .sync.schema import DEFAULT_OWNER, canonical_json
from .sync.journal import (
    candidate_lifecycle,
    case_lifecycle,
    current_entity_version,
    diary_lifecycle,
    entity_versions,
    item_lifecycle,
    question_lifecycle,
    record_change,
    shared_journal,
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS records (
  id TEXT PRIMARY KEY,
  group_id TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  source TEXT NOT NULL,
  reviewed INTEGER NOT NULL DEFAULT 0,
  skipped INTEGER NOT NULL DEFAULT 0,
  label_version TEXT NOT NULL,
  workflow TEXT NOT NULL,
  row_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_records_status ON records(reviewed, skipped, workflow);
CREATE INDEX IF NOT EXISTS idx_records_group_observed ON records(group_id, observed_at);
CREATE TABLE IF NOT EXISTS generation_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at TEXT NOT NULL,
  method TEXT NOT NULL,
  workflow TEXT,
  requested INTEGER NOT NULL,
  accepted INTEGER NOT NULL,
  rejected INTEGER NOT NULL,
  detail_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS diaries (
  id TEXT PRIMARY KEY,
  diary_date TEXT NOT NULL UNIQUE,
  content TEXT NOT NULL,
  last_extracted_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# 来源边登记时使用捕获入口的简写：case/item 分别对应 judgment_case/personal_item。
# 递归闭包与反向边清理必须同时覆盖两种写法，否则 typed answer/export 这类在
# `source_type='case'|'item'` 边上的实体在业务 CASCADE 后不会被清到。
# ``answer`` 是旧 ``answers_v2`` 行，绝不能当作 typed ``judgment_answer`` 的别名。
SOURCE_TYPE_ALIASES: dict[str, tuple[str, ...]] = {
    "judgment_case": ("case",),
    "personal_item": ("item",),
}


def source_type_variants(entity_type: str) -> tuple[str, ...]:
    """一个实体类型在来源边里可能出现的主名与历史简写。"""
    return (entity_type, *SOURCE_TYPE_ALIASES.get(entity_type, ()))


class Database:
    """业务库连接：文件库在构造时切到 WAL（冷初始化一致副本的前提）。

    WAL 只在这里为**可写业务库**设置。只读来源（冻结种子、旧库、备份、参考读）
    不得经过本类：它们应继续用现有 ``mode=ro`` 连接，或先复制到自有工作文件，
    否则会把对方 header 改成 WAL 并在其目录留下 ``-wal``/``-shm``。
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._transaction_depth = 0
        self._rollback_only = False
        # 真实业务写入提交后跑一次低频回收维护（T14 Step5）。只在本次外层事务
        # 确实提交过同步变化时置位，避免恢复/备份等只读事务触发回收。
        self._maintenance_pending = False
        # 提交后事实回调（可解绑）：业务事务真实提交后，把本次提交的
        # epoch/水位交给进程内通知。回调在业务锁外运行，失败不改业务结论。
        # 用不可变元组保存：读端不需要拿业务锁，也不会与事务临界区互相等待。
        self._commit_listeners: tuple[Any, ...] = ()
        self._commit_listener_lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        try:
            # 未来 schema 的拒绝先于任何模式变更：拒绝写时不能顺手改 header 或
            # 留下 sidecar（兼容性测试逐字节比对这些源文件）。
            check_schema_compatibility(self._conn)
            # 页回收信息必须在首次建表前启用；已有库不在启动请求里重建。
            if (
                not self._is_memory_database()
                and self._conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
                and self._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1"
                ).fetchone() is None
            ):
                self._conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                if self._conn.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
                    raise sqlite3.OperationalError("新数据库增量回收布局未生效")
            self._enable_wal()
            self._conn.execute("PRAGMA busy_timeout = 15000")
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.executescript(SCHEMA_SQL)
            self._commit()
            self.migrations_applied = run_migrations(self._conn)
            if 2 in self.migrations_applied:
                self._repair_personal_lineage()
            self._ensure_nested_detail_refs()
        except BaseException:
            self._conn.close()
            raise

    def _is_memory_database(self) -> bool:
        """内存库没有独立文件、也无法切 WAL：按 SQLite 实际能力保持默认模式。"""
        return not self._conn.execute("PRAGMA database_list").fetchone()["file"]

    def _enable_wal(self) -> None:
        """文件库切到 WAL 并复核真的生效；失败显式报错，不静默降级。

        只有 WAL 能让「独立只读连接上的固定读快照」与真实写者并行，冷初始化
        的一致副本依赖这一点；退回 rollback journal 会让复制在正常写入下反复
        重启（Spec §12）。模式切换必须在事务之外：``PRAGMA journal_mode`` 在
        事务内会失败，所以本调用紧跟 schema 兼容检查、在任何业务事务之前。

        只读场景不能用本类（见类注释），只能只读连接或自有工作副本。
        """
        if self._is_memory_database():
            return
        if self._conn.in_transaction:
            raise sqlite3.OperationalError("无法在事务内切换 WAL 日志模式")
        current = self._conn.execute("PRAGMA journal_mode").fetchone()[0]
        if str(current).lower() == "wal":
            return  # 已是 WAL：不重复请求模式切换（避免无谓的写锁等待）
        row = None
        try:
            row = self._conn.execute("PRAGMA journal_mode = WAL").fetchone()
        except sqlite3.Error as exc:
            raise sqlite3.OperationalError(
                f"无法把数据库切换到 WAL 日志模式（当前 {current!r}）：{exc}；"
                "冷初始化一致副本需要 WAL，不能静默退回 rollback journal"
            ) from exc
        applied = None if row is None else str(row[0])
        if applied is None or applied.lower() != "wal":
            raise sqlite3.OperationalError(
                f"无法把数据库切换到 WAL 日志模式（请求前 {current!r}，结果 {applied!r}）："
                "冷初始化一致副本需要 WAL，不能静默退回 rollback journal"
            )
        # SQLite 把日志模式持久化在 header；再读一次确认没有别的连接把它改回去。
        confirmed = self._conn.execute("PRAGMA journal_mode").fetchone()[0]
        if str(confirmed).lower() != "wal":
            raise sqlite3.OperationalError(
                f"WAL 日志模式未生效（复核得到 {confirmed!r}），拒绝继续写入"
            )

    def _commit(self) -> None:
        if self._rollback_only:
            raise sqlite3.OperationalError("事务已失效，不能继续写入或提交")
        if not self._transaction_depth:
            self._conn.commit()

    @contextmanager
    def transaction(self):
        """业务变化与同步日志共用事务，嵌套保存点失败只撤销本层。

        提交后的保留/回收维护**不在**业务写锁内执行：外层 SAVEPOINT 释放
        （真实提交）后先退出 ``_lock``，再由本生成器收尾调用
        ``_run_maintenance``。维护自己重新取锁（见 ``retention.maintain``），
        维护异常也不会冒泡成业务失败。

        提交后的同步提示同理：外层提交成功时在锁内取本次真实提交的
        epoch/水位事实，退出业务锁后再交给非阻塞的进程内通知。通知失败
        不改业务结论，也不落回回滚分支。

        但这不等于“业务回执不含维护耗时”：``_run_maintenance`` 是在同一次业务
        方法/HTTP 调用返回**之前**同步执行的有界步骤，D3 的写延迟必须把“业务写
        + 后置维护”一起计量；它只能保证不拉长业务事务锁的临界区。
        """
        run_maintenance = False
        commit_facts: tuple[str, int] | None = None
        try:
            with self._lock:
                if self._rollback_only:
                    raise sqlite3.OperationalError("事务已失效，不能继续写入或提交")
                outer = self._transaction_depth == 0
                name = f"business_{self._transaction_depth}"
                self._conn.execute(f"SAVEPOINT {name}")
                self._transaction_depth += 1
                journal = getattr(self, "_journal", None) if not outer else None
                mark = journal.mark() if journal is not None else None
                try:
                    yield
                    if self._rollback_only:
                        raise sqlite3.OperationalError("事务已失效，不能继续写入或提交")
                    if outer:
                        self._flush_journal()
                        # 锁内只取事实、不发通知：通知必须等业务锁释放后再交出去。
                        commit_facts = self._commit_facts()
                    # RELEASE 也是提交点，必须和业务、组大小回填走同一回滚分支。
                    self._conn.execute(f"RELEASE {name}")
                except BaseException:
                    # 回滚分支：本次提交没有发生，不能留下任何提交后事实。
                    commit_facts = None
                    try:
                        self._rollback(name, journal, mark)
                        self._conn.execute(f"RELEASE {name}")
                    except BaseException:
                        # 内层清理失败后，外层只能放弃整个事务。
                        self._rollback_only = True
                        if outer:
                            try:
                                self._conn.rollback()
                            except BaseException:
                                self._conn.close()
                                raise
                            self._rollback_only = False
                    else:
                        if outer:
                            self._rollback_only = False
                    self._maintenance_pending = False
                    raise
                finally:
                    self._transaction_depth -= 1
                    if outer:
                        self._reset_journal()
                        if self._maintenance_pending:
                            self._maintenance_pending = False
                            run_maintenance = True
        finally:
            if commit_facts is not None:
                # 成功 RELEASE 之后、业务锁之外：通知失败不得让已提交业务返回
                # 失败，也不得跳过随后的维护。
                try:
                    self._notify_commit(commit_facts)
                except Exception as exc:  # noqa: BLE001 - 通知异常不改业务结论
                    logging.getLogger(__name__).error(
                        "提交后同步通知失败：%s", type(exc).__name__
                    )
            if run_maintenance:
                # 到这里业务锁已经释放（with 已退出）：维护必须重新获取连接锁，
                # 不能把“已提交业务写”再算进维护失败。
                self._run_maintenance()

    def _rollback(self, name: str, journal: Any, mark: Any) -> None:
        """撤销本保存点，并让同步变更组不含被撤销的记录。"""
        self._conn.execute(f"ROLLBACK TO {name}")
        self._rollback_journal(journal, mark)

    def _rollback_journal(self, journal: Any, mark: Any) -> None:
        """保存点被撤销后裁掉（或丢弃）其中登记的同步变化。

        ``journal`` 是进入本保存点时已存在的共享组，没有则为 None。首次登记
        发生在被回滚的嵌套保存点里时，进入时捕获到的就是 None，因此这里重新
        取一次：那时创建的组所有记录都随保存点一起撤销了，不能留在
        ``db._journal`` 上继续给外层使用（会留下已关闭的对象和已回滚的
        ``_seq``，使声明的 group_size 大于实际记录数）。
        """
        current = getattr(self, "_journal", None)
        if journal is not None:
            if current is journal:
                journal.rollback_to(mark)
            return
        if current is not None:
            current.discard()
            self._journal = None

    def _flush_journal(self) -> None:
        """回填外层事务变更组的 ``group_size``（仍在事务内，随 RELEASE 提交）。"""
        journal = getattr(self, "_journal", None)
        if journal is not None:
            journal.flush()
            # 只在真的提交过同步变化的事务后回收；RELEASE 失败会走回滚分支。
            self._maintenance_pending = True

    # —— 提交后事实回调（可解绑）——————————————————————————————

    def add_commit_listener(self, listener: Any) -> None:
        """登记提交后事实回调 ``listener(epoch, head_seq)``。

        回调在业务锁之外、提交成功之后运行：只用于进程内提示，不得在回调里
        发网络请求、扫表或启动模型。绑定的是**这个 Database 实例**——别的库
        （测试库、备份库、隔离副本）没有绑定，它们的变化不会进入本实例的
        通知。
        """
        with self._commit_listener_lock:
            self._commit_listeners = (*self._commit_listeners, listener)

    def remove_commit_listener(self, listener: Any) -> None:
        """解绑提交后事实回调；只移除这一个，不影响别的实例后续注册。"""
        with self._commit_listener_lock:
            self._commit_listeners = tuple(
                item for item in self._commit_listeners if item is not listener
            )

    def _commit_facts(self) -> tuple[str, int] | None:
        """本次外层提交要发布的真实水位事实 ``(epoch, head_seq)``。

        复用本次 journal 在同一事务里读回的事实：``head_seq`` 就是随本次
        提交真正落库的 ``sync_metadata.published_seq``（由 journal 从实际
        更新结果读回，不假设 AUTOINCREMENT 一定大于保留水位）。最多读
        metadata 单行——不 bootstrap、不回扫全库。

        **没有绑定监听者、或本次没有同步变化时连那一行都不读**：读事实是
        通知的准备工作，不是业务需要（Spec：确需读 metadata 只读取单行，
        且只在有变化且已绑定监听者时执行）。

        事实提取失败不得把已提交的业务变成失败：这里返回 None（不发提示），
        客户端仍可按既有轮询/对账路径收敛；业务写与提交后维护照常执行。
        """
        if not self._commit_listeners:
            return None
        journal = getattr(self, "_journal", None)
        if journal is None:
            return None
        try:
            return journal.commit_facts()
        except Exception as exc:  # noqa: BLE001 - 事实提取失败不改业务结论
            logging.getLogger(__name__).error(
                "提交后事实提取失败：%s", type(exc).__name__
            )
            return None

    def _notify_commit(self, facts: tuple[str, int]) -> None:
        """把已提交的同步事实交给进程内通知（业务锁之外）。

        通知失败不得让已提交业务返回失败、触发重复业务执行或改变回执/回收
        语义：这里逐个回调单独兜底，只记脱敏的异常种类，不输出正文、原始
        SQL 或令牌。
        """
        epoch, head_seq = facts
        for listener in self._commit_listeners:
            try:
                listener(epoch, head_seq)
            except Exception as exc:  # noqa: BLE001 - 通知失败不改业务结论
                logging.getLogger(__name__).error(
                    "提交后同步通知失败：%s", type(exc).__name__
                )

    def _run_maintenance(self) -> None:
        """提交后的有界日志/快照回收（T14 Step5）。

        业务写已经提交：维护失败不能回滚、也不能让调用方以为写失败。门槛检查
        与真实 ``sweep`` 都在 ``server.sync.retention`` 里，只在确实超期/超限
        时运行，并跳过首次 bootstrap 之前的旧库。

        维护在业务事务锁释放之后才进入；这里重新取锁是一个**独立、有界**的
        临界区（单轮扫描/淘汰/详情回收都有上限），不是原业务提交锁的延长。
        若此时另一线程仍在事务/读快照里，维护会被外层回滚静默丢弃，因此只记
        触发意图、留到下一次提交，不在别人的事务里嵌套维护。
        """
        with self._lock:
            if self._conn.in_transaction:
                self._maintenance_pending = True
                return
            try:
                from .sync import retention

                retention.maintain(self)
            except Exception:  # noqa: BLE001 - 维护失败不影响已提交业务写
                logging.getLogger(__name__).exception("同步日志回收维护失败")

    def _reset_journal(self) -> None:
        """外层事务结束即丢弃变更组；下次业务事务重新开组。

        异常路径下 ``SyncJournal`` 可能从未构造过（首次登记发生在被回滚的
        嵌套保存点里时，进入嵌套时捕获到的还是 None），也可能已登记过若干行并随
        SAVEPOINT 一起回滚，因此这里无条件清理，不留跨事务的旧组。
        """
        journal = getattr(self, "_journal", None)
        if journal is not None:
            journal.discard()
        self._journal = None

    @contextmanager
    def read_snapshot(self):
        """在一个真实 SQLite 读事务里读取，使多次 SELECT 看到同一提交快照。

        ``_lock`` 只是本实例的可重入锁：另一个 ``Database``/CLI 连接仍可在本实例
        两次 SELECT 之间提交，于是「先读业务行、再读 CAS 令牌」会返回「旧正文 +
        新令牌」，陈旧客户端拿这个令牌就能通过 CAS 覆盖刚提交的新正文（T13 B4）。

        SQLite 的读事务从第一次 SELECT 起固定快照到事务结束：WAL 下写者继续
        提交而本事务仍看固定快照，rollback journal 下则持 SHARED 锁让写者短暂
        等待。两种模式都必须显式 BEGIN，否则上面的陈旧令牌就能通过 CAS：
        - 已在调用者事务/保存点或未提交连接中：直接加入，不提交也不回滚调用者事务；
        - 固定快照可能让竞争写者短暂等待（WAL 下不会），这是读一致性的代价，不是死锁。
        """
        with self._lock:
            if self._transaction_depth or self._conn.in_transaction:
                yield
                return
            self._conn.execute("BEGIN")
            try:
                yield
            except BaseException:
                try:
                    if self._conn.in_transaction:
                        self._conn.rollback()
                except BaseException:
                    # 读事务收尾失败后连接不可再用，与事务失败路径一样关闭连接。
                    self._discard_connection()
                raise
            else:
                if self._conn.in_transaction:
                    try:
                        # 只读事务没有可提交内容；rollback 释放快照锁且不提交任何意外写入。
                        self._conn.rollback()
                    except BaseException:
                        # 正常读完之后收尾失败同样要放弃连接：残留的读事务会让下一次
                        # SAVEPOINT/RELEASE 只结束保存点，HTTP 却返回成功（R1 假成功）。
                        self._discard_connection()
                        raise

    def _discard_connection(self) -> None:
        """读事务收尾失败：关闭并标记失效，避免残留事务被当成本次新事务。"""
        self._rollback_only = True
        try:
            self._conn.close()
        except BaseException:
            # 关闭失败也保持 _rollback_only：写入/提交必须继续显式失败。
            pass

    def _ensure_nested_detail_refs(self) -> None:
        """保证跨实体详情引用索引完整（迁移 9 的 Python 回填可安全重试）。

        迁移 9 只登记版本号；历史 accepted candidate 的 ``item_ref`` 是
        base64url 正文，纯 SQL 迁移算不出来，必须由 Python 从冻结投影重建。
        “版本 9 已记录”与“回填已完成”不是同一个原子完成点：进程在两步之间
        退出或回填事务失败时，下次启动必须重试。

        - 标记存在：不再全库重扫（启动常驻成本与详情总量无关）；
        - 标记缺失：在**同一个事务**里重建引用并写标记，所以两者要么都生效
          要么都不生效，下次启动仍会重试；
        - 回填先于任何维护轮（启动恢复在构造之后），且 ``retention`` 在标记
          缺失时拒绝破坏性 GC。
        """
        from .sync import details as detail_store

        with self._lock:
            if detail_store.nested_refs_ready(self._conn):
                return
            if not detail_store.nested_refs_available(self._conn):
                # 迁移 9/10 还没应用（例如只套了历史迁移切片的库）：没有派生
                # 状态可重建，也不能在这里隐式建表；真正升级的那次构造会在
                # 迁移跑完后进来回填。
                return
            with self.transaction():
                detail_store.rebuild_nested_detail_refs(self._conn)
                detail_store.mark_nested_refs_ready(self._conn, now=_now())

    def _repair_personal_lineage(self) -> None:
        """Recover fields from retained candidates; never invent missing sources."""
        with self.transaction():
            candidates = {c["id"]: c for c in self.list_candidates()}
            seen = set()
            for c in candidates.values():
                fingerprint = self._body_hash(json.dumps([c["kind"], c["statement_type"], c["payload"], c["evidence"]], ensure_ascii=False, sort_keys=True))
                key = (c["revision_id"], fingerprint)
                if key not in seen:
                    self._conn.execute("UPDATE candidates SET fingerprint=? WHERE id=?", (fingerprint, c["id"]))
                    seen.add(key)
            for item in self.list_dataset_items():
                c = candidates.get(item["id"])
                if c:
                    item["source"] = c["source"]
                    item["evidence"] = c["evidence"]
                    revision = self.get_revision(c["revision_id"]) or {}
                    valid = self.source_is_current(c["revision_id"]) and bool(c["evidence"]) and all(e.get("quote") and e["quote"] in revision.get("raw_text", "") for e in c["evidence"])
                    item["export_eligible"] = bool(valid and item["status"] == "approved" and c["statement_type"] != "inferred_reason")
                    item["memory_eligible"] = bool(item["export_eligible"] and item["kind"] in {"fact", "preference"} and c["statement_type"] in {"explicit_statement", "endorsed_preference"})
                elif not item.get("source"):
                    item.update(status="source_stale", export_eligible=False, memory_eligible=False)
                self.upsert_dataset_item(item)
                if item.get("memory_eligible"):
                    self.create_job("memory_sync", f"{item['id']}:{item['item_version']}", input_ref=item["id"])

    def close(self) -> None:
        self._conn.close()

    def create_session(self, ttl_days: int = 30) -> dict[str, str]:
        token = uuid.uuid4().hex
        created = datetime.now(timezone.utc)
        expires = created + timedelta(days=ttl_days)
        with self._lock:
            self._conn.execute(
                "INSERT INTO sessions(token, created_at, expires_at) VALUES (?,?,?)",
                (token, created.isoformat(), expires.isoformat()),
            )
            self._commit()
        return {"token": token, "expires_at": expires.isoformat()}

    def get_session(self, token: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT expires_at FROM sessions WHERE token=?", (token,)
            ).fetchone()
        if not row:
            return False
        if row["expires_at"] < _now():
            self.delete_session(token)
            return False
        return True

    def delete_session(self, token: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM sessions WHERE token=?", (token,))
            self._commit()

    # —— 本地外部 AI Agent 访问令牌（不进入业务备份） ——————————

    AGENT_TOKEN_SCOPES: tuple[str, ...] = ("read", "write", "ai", "screen")

    @classmethod
    def _normalize_agent_scopes(cls, scopes: list[str] | tuple[str, ...]) -> list[str]:
        cleaned = {str(scope).strip() for scope in scopes if isinstance(scope, str) and str(scope).strip()}
        if not cleaned:
            raise SchemaError("至少需要选择一个令牌权限范围")
        invalid = sorted(cleaned - set(cls.AGENT_TOKEN_SCOPES))
        if invalid:
            raise SchemaError(f"不支持的令牌权限：{', '.join(invalid)}")
        return [scope for scope in cls.AGENT_TOKEN_SCOPES if scope in cleaned]

    @staticmethod
    def _hash_agent_token(raw_token: str) -> str:
        return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    @staticmethod
    def _serialize_agent_token(row: sqlite3.Row) -> dict[str, Any]:
        try:
            scopes_raw = json.loads(row["scopes_json"])
            scopes = [str(s) for s in scopes_raw] if isinstance(scopes_raw, list) else []
        except (TypeError, ValueError):
            scopes = []
        return {
            "id": str(row["id"]),
            "label": str(row["label"]),
            "token_prefix": str(row["token_prefix"]),
            "scopes": scopes,
            "created_at": str(row["created_at"]),
            "last_used_at": row["last_used_at"],
            "revoked_at": row["revoked_at"],
        }

    def create_agent_token(
        self,
        label: str,
        scopes: list[str] | tuple[str, ...],
    ) -> dict[str, Any]:
        clean_label = str(label or "").strip()
        if not clean_label or len(clean_label) > 80:
            raise SchemaError("令牌备注名长度需在 1–80 个字符之间")
        normalized_scopes = self._normalize_agent_scopes(scopes)
        token_id = f"tok-{uuid.uuid4().hex[:12]}"
        raw_token = f"psv_{secrets.token_urlsafe(32)}"
        token_prefix = raw_token[:12]
        token_hash = self._hash_agent_token(raw_token)
        created_at = _now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO agent_tokens(
                    id, label, token_prefix, token_hash, scopes_json, created_at, last_used_at, revoked_at
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL)
                """,
                (
                    token_id,
                    clean_label,
                    token_prefix,
                    token_hash,
                    json.dumps(normalized_scopes, ensure_ascii=False),
                    created_at,
                ),
            )
            self._commit()
        return {
            "id": token_id,
            "label": clean_label,
            "token_prefix": token_prefix,
            "scopes": normalized_scopes,
            "created_at": created_at,
            "last_used_at": None,
            "revoked_at": None,
            "raw_token": raw_token,
        }

    def list_agent_tokens(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, label, token_prefix, scopes_json, created_at, last_used_at, revoked_at
                FROM agent_tokens
                ORDER BY created_at DESC, rowid DESC
                """
            ).fetchall()
        return [self._serialize_agent_token(row) for row in rows]

    def verify_agent_token(
        self,
        raw_token: str,
        *,
        touch_interval_seconds: int = 30,
    ) -> dict[str, Any] | None:
        if not isinstance(raw_token, str):
            return None
        candidate = raw_token.strip()
        if not candidate.startswith("psv_") or len(candidate) < 20 or len(candidate) > 200:
            return None
        candidate_hash = self._hash_agent_token(candidate)
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id, label, token_prefix, token_hash, scopes_json, created_at, last_used_at, revoked_at
                FROM agent_tokens
                WHERE token_hash = ?
                """,
                (candidate_hash,),
            ).fetchone()
            if not row or not hmac.compare_digest(str(row["token_hash"]), candidate_hash):
                return None
            if row["revoked_at"] is not None:
                return None
            now_dt = datetime.now(timezone.utc)
            now_str = now_dt.isoformat()
            should_touch = True
            last_used = row["last_used_at"]
            if isinstance(last_used, str) and last_used:
                try:
                    prev_dt = datetime.fromisoformat(last_used)
                    if (now_dt - prev_dt).total_seconds() < touch_interval_seconds:
                        should_touch = False
                except ValueError:
                    should_touch = True
            result = self._serialize_agent_token(row)
            if should_touch:
                self._conn.execute(
                    "UPDATE agent_tokens SET last_used_at = ? WHERE id = ?",
                    (now_str, result["id"]),
                )
                self._commit()
                result["last_used_at"] = now_str
        return result

    def revoke_agent_token(self, token_id: str) -> dict[str, Any] | None:
        clean_id = str(token_id or "").strip()
        if not clean_id:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id, label, token_prefix, scopes_json, created_at, last_used_at, revoked_at
                FROM agent_tokens
                WHERE id = ?
                """,
                (clean_id,),
            ).fetchone()
            if not row:
                return None
            if row["revoked_at"] is None:
                revoked_at = _now()
                self._conn.execute(
                    "UPDATE agent_tokens SET revoked_at = ? WHERE id = ?",
                    (revoked_at, clean_id),
                )
                self._commit()
                row = self._conn.execute(
                    """
                    SELECT id, label, token_prefix, scopes_json, created_at, last_used_at, revoked_at
                    FROM agent_tokens
                    WHERE id = ?
                    """,
                    (clean_id,),
                ).fetchone()
        return self._serialize_agent_token(row)

    def list_records(self, filter_name: str = "all") -> list[dict[str, Any]]:
        sql = "SELECT row_json, skipped, reviewed, updated_at FROM records"
        with self._lock:
            rows = self._conn.execute(sql).fetchall()
        items = []
        for row in rows:
            record = {
                "row": json.loads(row["row_json"]),
                "skipped": bool(row["skipped"]),
                # 旧记录没有版本列：用行级 updated_at 作为 CAS 令牌。
                "version": row["updated_at"],
            }
            reviewed = bool(row["reviewed"])
            if filter_name == "pending" and (reviewed or record["skipped"]):
                continue
            if filter_name == "done" and not reviewed:
                continue
            if filter_name == "skipped" and not record["skipped"]:
                continue
            items.append(record)
        items.sort(key=lambda item: item["row"].get("observed_at", ""))
        return items

    def get_record(self, record_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT row_json, skipped, updated_at FROM records WHERE id=?", (record_id,)
            ).fetchone()
        if not row:
            return None
        return {"row": json.loads(row["row_json"]), "skipped": bool(row["skipped"]),
                "version": row["updated_at"]}

    def upsert_record(self, row: dict[str, Any], skipped: bool | None = None) -> dict[str, Any]:
        validate_row(row, allow_unanswered=not row.get("reviewed"))
        payload = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        now = _now()
        with self._lock:
            existing = self._conn.execute(
                "SELECT skipped FROM records WHERE id=?", (row["id"],)
            ).fetchone()
            skipped_value = bool(existing["skipped"]) if existing else False
            if skipped is not None:
                skipped_value = bool(skipped)
            self._conn.execute(
                """
                INSERT INTO records(
                  id, group_id, observed_at, source, reviewed, skipped,
                  label_version, workflow, row_json, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                  group_id=excluded.group_id,
                  observed_at=excluded.observed_at,
                  source=excluded.source,
                  reviewed=excluded.reviewed,
                  skipped=excluded.skipped,
                  label_version=excluded.label_version,
                  workflow=excluded.workflow,
                  row_json=excluded.row_json,
                  updated_at=excluded.updated_at
                """,
                (
                    row["id"],
                    row["group_id"],
                    row["observed_at"],
                    row["source"],
                    1 if row.get("reviewed") else 0,
                    1 if skipped_value else 0,
                    row["label_version"],
                    row["workflow"],
                    payload,
                    now,
                    now,
                ),
            )
            self._commit()
        return {"row": row, "skipped": skipped_value}

    def delete_record(self, record_id: str) -> bool:
        # 读取与删除必须同锁：分两次加锁时，并发确认可以把 reviewed 翻成 1
        # 后仍被这里删掉。
        with self._lock:
            row = self._conn.execute(
                "SELECT reviewed FROM records WHERE id=?", (record_id,)
            ).fetchone()
            if not row:
                return False
            if row["reviewed"]:
                raise SchemaError("已确认的正式记录不能删除")
            cursor = self._conn.execute(
                "DELETE FROM records WHERE id=? AND reviewed=0", (record_id,)
            )
            self._commit()
        return cursor.rowcount > 0

    def set_skipped(self, record_id: str, skipped: bool) -> dict[str, Any] | None:
        record = self.get_record(record_id)
        if not record:
            return None
        with self._lock:
            self._conn.execute(
                "UPDATE records SET skipped=?, updated_at=? WHERE id=?",
                (1 if skipped else 0, _now(), record_id),
            )
            self._commit()
        record["skipped"] = skipped
        return record

    def insert_if_absent(
        self, row: dict[str, Any], skipped: bool = False
    ) -> dict[str, Any]:
        """Create a new record. Reject if the id already exists (no silent overwrite)."""
        validate_row(row, allow_unanswered=not row.get("reviewed"))
        # 检查与写入同锁：分开时并发写入者可在间隙插入同 id，被 upsert 静默覆盖
        with self._lock:
            existing = self._conn.execute(
                "SELECT id FROM records WHERE id=?", (row["id"],)
            ).fetchone()
            if existing:
                raise SchemaError(f"场景 {row['id']} 已存在，不能覆盖")
            return self.upsert_record(row, skipped=skipped)

    def merge_records(self, incoming: list[dict[str, Any]]) -> dict[str, int]:
        # 整批 plan+write 在同一事务里：既防并发导入互相覆盖，也避免中途失败留下半批。
        with self.transaction():
            # Validate and plan first so a conflict aborts before any write.
            planned: list[tuple[dict[str, Any], bool]] = []
            added = 0
            skipped = 0
            seen: set[str] = set()
            for item in incoming:
                row = item["row"]
                validate_row(row, allow_unanswered=not row.get("reviewed"))
                if row["id"] in seen:
                    raise SchemaError(f"文件内重复的场景标识：{row['id']}")
                seen.add(row["id"])
                current = self.get_record(row["id"])
                if current:
                    if json.dumps(current["row"], sort_keys=True) != json.dumps(row, sort_keys=True):
                        raise SchemaError(
                            f"场景 {row['id']} 已存在但内容不同。为避免覆盖，整批导入已取消。"
                        )
                    skipped += 1
                    continue
                planned.append((row, bool(item.get("skipped"))))
            for row, skip_flag in planned:
                self.upsert_record(row, skipped=skip_flag)
                added += 1
            return {"added": added, "skipped": skipped}

    def export_rows(self, label_version: str) -> list[dict[str, Any]]:
        rows = []
        for record in self.list_records("done"):
            row = record["row"]
            if row.get("source") == "demo":
                continue
            if row.get("label_version") != label_version:
                continue
            rows.append(row)
        rows.sort(key=lambda item: (item.get("observed_at", ""), item.get("id", "")))
        return rows

    def stats(self) -> dict[str, Any]:
        items = self.list_records("all")
        formal = [
            item
            for item in items
            if item["row"].get("reviewed") and item["row"].get("source") != "demo"
        ]
        by_workflow = {name: 0 for name in ("morning_plan", "conflict", "rest_vs_work")}
        for item in formal:
            workflow = item["row"].get("workflow")
            if workflow in by_workflow:
                by_workflow[workflow] += 1
        pending = sum(1 for item in items if not item["row"].get("reviewed") and not item["skipped"])
        skipped = sum(1 for item in items if item["skipped"])
        return {
            "total": len(items),
            "formal": len(formal),
            "pending": pending,
            "skipped": skipped,
            "by_workflow": by_workflow,
            "goals": [30, 100, 300],
            "goal": next((goal for goal in (30, 100, 300) if len(formal) < goal), 300),
        }

    def record_generation(
        self,
        method: str,
        workflow: str | None,
        requested: int,
        accepted: int,
        rejected: int,
        detail: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO generation_runs(
                  created_at, method, workflow, requested, accepted, rejected, detail_json
                ) VALUES (?,?,?,?,?,?,?)
                """,
                (
                    _now(),
                    method,
                    workflow,
                    requested,
                    accepted,
                    rejected,
                    json.dumps(detail or {}, ensure_ascii=False),
                ),
            )
            self._commit()

    # —— 日记（每日一篇）：拆解出的场景以 group_id = dia-<date> 关联回日记 ———

    DIARY_COLUMNS = (
        "id, diary_date, content, last_extracted_at, created_at, updated_at"
    )

    @staticmethod
    def _diary_item(row: sqlite3.Row) -> dict[str, Any]:
        content = row["content"]
        return {
            "id": row["id"],
            "diary_date": row["diary_date"],
            "content": content,
            "content_preview": content[:80],
            "chars": len(content),
            "last_extracted_at": row["last_extracted_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_diaries(self) -> list[dict[str, Any]]:
        # 正文与 CAS 令牌必须来自同一读快照：先取正文再逐条查版本，并发写可以在
        # 两次读取之间提交，使响应变成「旧正文 + 新版本」，客户端据此提交就会
        # 用旧正文覆盖刚写入的内容。读事务（read_snapshot）使正文、抽取计数和
        # 全部 diary 版本来自同一个 SQLite 快照；锁只保护本实例，不能代替它。
        with self.read_snapshot():
            rows = self._conn.execute(
                """SELECT d.id, d.diary_date, d.content, d.last_extracted_at, d.created_at, d.updated_at,
                          COALESCE(draft.body, d.content) AS preview_body
                   FROM diaries d LEFT JOIN diary_drafts draft ON draft.diary_id = d.id
                   ORDER BY d.diary_date DESC"""
            ).fetchall()
            counts = self._conn.execute(
                "SELECT group_id, COUNT(*) FROM records WHERE group_id LIKE 'dia-%' GROUP BY group_id"
            ).fetchall()
            # 迁移 2 的 lineage 修复会走这条路径，那时同步表还不存在；没有行就不查版本。
            versions = entity_versions(self, "diary") if rows else {}
            diary_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(diaries)")} if rows else set()
            withdrawn_by_id: dict[str, bool] = {}
            if rows and "withdrawn" in diary_cols:
                withdrawn_by_id = {
                    r["id"]: bool(r["withdrawn"])
                    for r in self._conn.execute("SELECT id, withdrawn FROM diaries").fetchall()
                }
            archived_by_id: dict[str, str | None] = {}
            if rows and self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='diary_states'"
            ).fetchone():
                state_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(diary_states)")}
                if "archived_at" in state_cols:
                    archived_by_id = {
                        r["diary_id"]: r["archived_at"]
                        for r in self._conn.execute(
                            "SELECT diary_id, archived_at FROM diary_states WHERE archived_at IS NOT NULL"
                        ).fetchall()
                    }
        by_group = {row["group_id"]: int(row[1]) for row in counts}
        items = [self._diary_item(row) for row in rows]
        for item, row in zip(items, rows):
            item["content_preview"] = row["preview_body"][:80]
            item["chars"] = len(row["preview_body"])
            item["extracted_count"] = by_group.get(f"dia-{item['diary_date']}", 0)
            item["version"] = versions.get(item["id"], 0)
            item["withdrawn"] = withdrawn_by_id.get(item["id"], False)
            item["archived_at"] = archived_by_id.get(item["id"])
        return items

    def get_diary(self, diary_id: str) -> dict[str, Any] | None:
        # 同上：正文、抽取行与版本在同一个 SQLite 读快照里读出，避免 CAS 令牌漂移。
        with self.read_snapshot():
            row = self._conn.execute(
                f"SELECT {self.DIARY_COLUMNS} FROM diaries WHERE id=?", (diary_id,)
            ).fetchone()
            if not row:
                return None
            item = self._diary_item(row)
            records = self._conn.execute(
                "SELECT row_json, reviewed FROM records WHERE group_id=? ORDER BY observed_at",
                (f"dia-{row['diary_date']}",),
            ).fetchall()
            item["extracted_count"] = len(records)
            extracted_rows = []
            for record in records:
                decoded = json.loads(record["row_json"])
                state = decoded.get("state") or {}
                extracted_rows.append(
                    {
                        "id": decoded.get("id"),
                        "workflow": decoded.get("workflow"),
                        "current_goal": state.get("current_goal"),
                        "reviewed": bool(record["reviewed"]),
                    }
                )
            item["extracted_rows"] = extracted_rows
            # 同一读事务内读版本：与上面的正文行同属一个快照。
            item["version"] = current_entity_version(self, "diary", diary_id)
            diary_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(diaries)")}
            if "withdrawn" in diary_cols:
                w_row = self._conn.execute(
                    "SELECT withdrawn FROM diaries WHERE id=?", (diary_id,)
                ).fetchone()
                item["withdrawn"] = bool(w_row and w_row["withdrawn"])
            else:
                item["withdrawn"] = False
            archived_at: str | None = None
            if self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='diary_states'"
            ).fetchone():
                state_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(diary_states)")}
                if "archived_at" in state_cols:
                    st_row = self._conn.execute(
                        "SELECT archived_at FROM diary_states WHERE diary_id=?", (diary_id,)
                    ).fetchone()
                    if st_row:
                        archived_at = st_row["archived_at"]
            item["archived_at"] = archived_at
        return item

    def get_diary_by_date(self, diary_date: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM diaries WHERE diary_date=?", (diary_date,)
            ).fetchone()
        if not row:
            return None
        return self.get_diary(row["id"])

    def insert_diary(
        self,
        diary_date: str,
        content: str,
        *,
        accepted_spans: list[dict[str, Any]] | None = None,
        device_id: str | None = None,
    ) -> dict[str, Any]:
        diary_id = f"diary-{uuid.uuid4().hex[:12]}"
        now = _now()
        # 业务行、同步日志与首个草稿必须同生共死：日志登记失败时日记行和
        # 草稿一起回滚，不能留下只有业务行的半成品（T13 回修 F3）。
        with self.transaction():
            # 日期 generation 必须在取得写边界的同一事务内计算：先在事务外算出
            # generation，另一个连接可能在两步之间创建同日期日记并 purge，本连接
            # 就会复用已删除的旧 generation。这里先用一次真实写入取得写边界，
            # 再按最终提交状态读 generation；迁移 6 之前的升级前种子没有同步表，
            # 退回 generation=1（迁移后由 ensure_read_model 基线补齐日期槽位）。
            try:
                self._conn.execute(
                    "UPDATE sync_date_generations SET updated_at=updated_at"
                    " WHERE owner_id=? AND diary_date=?",
                    ("pensieve", diary_date),
                )
                generation = next_date_generation(self._conn, "pensieve", diary_date)
            except sqlite3.OperationalError:
                generation = 1
            if self.get_diary_by_date(diary_date):
                raise SchemaError(f"{diary_date} 的日记已存在，每天只能写一篇")
            self._conn.execute(
                "INSERT INTO diaries(id, diary_date, content, last_extracted_at, created_at, updated_at)"
                " VALUES (?,?,?,NULL,?,?)",
                (diary_id, diary_date, content, now, now),
            )
            # 业务行与同步登记同事务：任一端读到日记前，同步日志已可见。
            record_change(
                self,
                entity_type="diary",
                entity_id=diary_id,
                lifecycle=diary_lifecycle(withdrawn=False),
                projection={
                    "entity_type": "diary",
                    "diary_date": diary_date,
                    "diary_version": 0,
                    "diary_generation": generation,
                    "withdrawn": False,
                },
                diary_date=diary_date,
                diary_generation=generation,
            )
            self.save_draft(
                diary_id, content, device_id=device_id, accepted_spans=accepted_spans
            )
        diary = self.get_diary(diary_id)
        assert diary is not None  # 刚插入必然存在
        return diary

    def update_diary(self, diary_id: str, content: str) -> dict[str, Any] | None:
        with self.transaction():
            row = self._conn.execute(
                "SELECT id, withdrawn, diary_date FROM diaries WHERE id=?", (diary_id,)
            ).fetchone()
            if not row:
                return None
            self._conn.execute(
                "UPDATE diaries SET content=?, updated_at=? WHERE id=?",
                (content, _now(), diary_id),
            )
            record_change(
                self,
                entity_type="diary",
                entity_id=diary_id,
                lifecycle=diary_lifecycle(withdrawn=bool(row["withdrawn"])),
                projection={
                    "entity_type": "diary",
                    "diary_date": row["diary_date"],
                    "withdrawn": bool(row["withdrawn"]),
                },
                diary_date=row["diary_date"],
            )
            # 草稿与日记正文在同一事务内更新；save_draft 还会推进日记的
            # 同步版本，见该方法内的跨实体说明。
            self.save_draft(diary_id, content, device_id=None)
        return self.get_diary(diary_id)

    def is_withdrawn(self, diary_id: str) -> bool:
        """日记是否处于用户主动撤回状态（withdrawn 不在 DIARY_COLUMNS 里）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT withdrawn FROM diaries WHERE id=?", (diary_id,)
            ).fetchone()
        return bool(row and row["withdrawn"])

    def delete_diary(self, diary_id: str) -> bool:
        """删除一篇日记及其派生实体：与 ``DELETE /api/diaries/{id}`` 同一语义。

        旧实现只 ``DELETE FROM diaries``：一旦该日记已有修订，``diary_revisions``
        的外键会让删除直接失败；即便没有修订，草稿/修订/候选等派生行的原文仍会
        留在业务表与同步历史里。删除与 purge 一样必须是“清掉全部相关正文 + 保留
        无正文墓碑/generation”，因此这里复用同一 provenence 清理路径，而不是维护
        第二套删除逻辑。
        """
        with self.transaction():
            row = self._conn.execute(
                "SELECT diary_date FROM diaries WHERE id=?", (diary_id,)
            ).fetchone()
            if not row:
                return False
            self.purge_source(diary_id)
        return True

    def set_diary_extracted(self, diary_id: str, when: str | None = None) -> None:
        with self.transaction():
            row = self._conn.execute(
                "SELECT diary_date, withdrawn FROM diaries WHERE id=?", (diary_id,)
            ).fetchone()
            if not row:
                return
            self._conn.execute(
                "UPDATE diaries SET last_extracted_at=?, updated_at=? WHERE id=?",
                (when or _now(), _now(), diary_id),
            )
            # 抽取状态变化不改变正文，但同步投影必须能观察到（独立 entity_version）。
            record_change(
                self,
                entity_type="diary",
                entity_id=diary_id,
                lifecycle=diary_lifecycle(withdrawn=bool(row["withdrawn"])),
                projection={
                    "entity_type": "diary",
                    "diary_date": row["diary_date"],
                    "withdrawn": bool(row["withdrawn"]),
                },
                diary_date=row["diary_date"],
            )
            self._commit()

    def count_diary_records(self, diary_date: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM records WHERE group_id=?", (f"dia-{diary_date}",)
            ).fetchone()
        return int(row[0]) if row else 0

    def diary_records(self, diary_date: str) -> list[dict[str, Any]]:
        """该日记已拆出的场景摘要（详情展示 + 拆解提示词去重用）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT row_json, reviewed FROM records WHERE group_id=? ORDER BY observed_at",
                (f"dia-{diary_date}",),
            ).fetchall()
        items = []
        for row in rows:
            record = json.loads(row["row_json"])
            state = record.get("state") or {}
            items.append(
                {
                    "id": record.get("id"),
                    "workflow": record.get("workflow"),
                    "current_goal": state.get("current_goal"),
                    "reviewed": bool(row["reviewed"]),
                }
            )
        return items

    # —— 草稿（可变、乐观并发） ————————————————————————————————

    def get_draft(self, diary_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT diary_id, body, draft_version, device_id, updated_at,"
                " accepted_spans_json FROM diary_drafts WHERE diary_id=?",
                (diary_id,),
            ).fetchone()
        if not row:
            return None
        return {
            "diary_id": row["diary_id"],
            "body": row["body"],
            "draft_version": int(row["draft_version"]),
            "device_id": row["device_id"],
            "updated_at": row["updated_at"],
            "accepted_spans": decode_wire_spans(row["accepted_spans_json"]),
        }

    def save_draft(
        self,
        diary_id: str,
        body: str,
        *,
        expected_version: int | None = None,
        device_id: str | None = None,
        accepted_spans: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """保存草稿。expected_version 为 None 时强制覆盖；否则版本不匹配抛冲突。

        ``accepted_spans`` 是 wire UTF-16 区间，原样存进业务列；``None`` 是旧
        调用路径：正文未变保留已有来源，正文变化则清空（旧区间不能套到新
        正文）。相同正文 + 相同来源是 no-op，不推进 draft 版本或同步围栏。
        """
        now = _now()
        with self.transaction():
            # 先取跨连接写锁再读版本，避免遇到快照写者时从读事务升级而立即 BUSY。
            self._conn.execute(
                "UPDATE diary_drafts SET draft_version=draft_version WHERE diary_id=?",
                (diary_id,),
            )
            existing = self._conn.execute(
                "SELECT * FROM diary_drafts WHERE diary_id=?", (diary_id,)
            ).fetchone()
            current = int(existing["draft_version"]) if existing else 0
            if expected_version is not None and expected_version != current:
                raise SchemaError(
                    f"版本冲突：服务端草稿版本 {current}，客户端期望 {expected_version}"
                )
            stored_spans = (
                decode_wire_spans(existing["accepted_spans_json"])
                if existing is not None
                else []
            )
            if accepted_spans is None:
                wire_spans = stored_spans if existing is not None and existing["body"] == body else []
            else:
                wire_spans = validate_wire_spans(body, accepted_spans)
            if existing is not None and existing["body"] == body:
                if stored_spans == wire_spans:
                    return {
                        "diary_id": existing["diary_id"],
                        "body": existing["body"],
                        "draft_version": current,
                        "device_id": existing["device_id"],
                        "updated_at": existing["updated_at"],
                        "accepted_spans": stored_spans,
                    }
            next_version = current + 1
            spans_json = encode_wire_spans(wire_spans)
            self._conn.execute(
                """
                INSERT INTO diary_drafts(
                  diary_id, body, draft_version, device_id, updated_at, accepted_spans_json
                )
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(diary_id) DO UPDATE SET
                  body=excluded.body,
                  draft_version=excluded.draft_version,
                  device_id=excluded.device_id,
                  updated_at=excluded.updated_at,
                  accepted_spans_json=excluded.accepted_spans_json
                """,
                (diary_id, body, next_version, device_id, now, spans_json),
            )
            record_change(
                self,
                entity_type="draft",
                entity_id=diary_id,
                lifecycle="active",
                projection={
                    "entity_type": "draft",
                    "draft_version": next_version,
                    "device_id": device_id,
                    "body_hash": self._body_hash(body),
                    "chars": len(body),
                },
            )
            # 跨实体版本围栏（T13 回修：根因检查）：草稿与日记正文共用
            # ``PUT /api/diaries/{id}`` 这一写入面，而该路由只携带日记的
            # entity_version。若草稿写入不推进日记版本，另一端的旧日记
            # 读取后 PUT 会静默覆盖这里的新草稿（仅把 CAS 移进事务无法
            # 解决跨实体绕过）。草稿变化同样改变日记聚合，因此在此递增
            # 日记同步版本；任何旧版本的日记 PUT/DELETE 都会 409。
            diary_row = self._conn.execute(
                "SELECT diary_date, withdrawn FROM diaries WHERE id=?", (diary_id,)
            ).fetchone()
            if diary_row:
                record_change(
                    self,
                    entity_type="diary",
                    entity_id=diary_id,
                    lifecycle=diary_lifecycle(withdrawn=bool(diary_row["withdrawn"])),
                    projection={
                        "entity_type": "diary",
                        "diary_date": diary_row["diary_date"],
                        "withdrawn": bool(diary_row["withdrawn"]),
                    },
                    diary_date=diary_row["diary_date"],
                )
            self._commit()
        return {
            "diary_id": diary_id,
            "body": body,
            "draft_version": next_version,
            "device_id": device_id,
            "updated_at": now,
            "accepted_spans": wire_spans,
        }

    def ensure_draft_from_diary(self, diary_id: str, body: str) -> dict[str, Any] | None:
        """GET today 的草稿补建：仅在草稿仍不存在且来源仍是当前正文时建初始草稿。

        「检查不存在 → 仍不存在才补建 → 返回真实当前草稿」必须是一个原子边界。
        原来的 `get_draft` 返回 None 之后，路由再调用无 `expected_version` 的
        `save_draft` 强制覆盖：另一请求在这两步之间用 `expected_version=0`
        保存的新草稿已被 200 确认，却会被补建写成旧正文（T13 S1，root 在
        b4b 用真实旧 b99 库两 HTTP 连接复现）。

        这里在同一个外层事务（同一把 RLock）内重新检查，并用
        `expected_version=0` 让「另一连接已建草稿」变成可捕获的冲突，而不是
        覆盖；冲突时回退到该时刻的真实草稿。已有草稿时不做任何写入，也不
        产生多余版本。

        补建来源同样必须重查（T13 D1，root 用真实旧 b99 库复现）：
        路由在事务外读到的 diary 正文可能已经过时。若另一请求在这之间真实
        确认了 DELETE（或 content_only purge 清空正文），来源日记已不存在或
        正文已空，此时绝不能用缓存旧正文回填：那会把被确认删除的内容重新
        写进 `diary_drafts`，并把 draft 墓碑复活成 active 投影。来源已消失时
        返回 None（不发明写），来源仍存在但正文已被改写时以库内当前正文为准，
        不写旧缓存正文。
        """
        with self.transaction():
            existing = self.get_draft(diary_id)
            if existing is not None:
                return existing
            # 同一事务内重查实际来源，不能信任路由在事务外捕获的 diary 行。
            source = self._conn.execute(
                "SELECT content FROM diaries WHERE id=?", (diary_id,)
            ).fetchone()
            if source is None:
                return None
            current_body = source["content"] or ""
            if not current_body:
                # content_only purge 清空正文：没有可补建的当前正文。
                return None
            try:
                return self.save_draft(diary_id, current_body, expected_version=0)
            except SchemaError:
                # 实例之外（另一 Database/CLI 连接）在本实例检查后又提交了草稿：
                # 补建让位给真实当前草稿，绝不覆盖另一请求已确认的内容。
                return self.get_draft(diary_id)

    # —— 不可变提交版本 ————————————————————————————————————

    @staticmethod
    def _body_hash(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def create_revision(
        self,
        diary_id: str,
        raw_text: str,
        *,
        template_version: str,
        template_date: str | None = None,
        accepted_spans: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """冻结提交快照。同一日记连续相同正文复用最近 revision。"""
        accepted_spans = sorted(accepted_spans or [], key=lambda s: s['start'])
        previous_end = 0
        for span in accepted_spans:
            if (type(span['start']) is not int or type(span['end']) is not int or
                    not previous_end <= span['start'] < span['end'] <= len(raw_text) or
                    raw_text[span['start']:span['end']] != span['text']):
                raise SchemaError('补全来源范围无效或重叠')
            previous_end = span['end']
        body_hash = self._body_hash(raw_text)
        now = _now()
        with self.transaction():
            diary = self._conn.execute(
                "SELECT id, withdrawn, diary_date FROM diaries WHERE id=?", (diary_id,)
            ).fetchone()
            if not diary:
                raise SchemaError("日记不存在")
            latest = self._conn.execute(
                "SELECT id, revision_no, body_hash FROM diary_revisions"
                " WHERE diary_id=? ORDER BY revision_no DESC LIMIT 1",
                (diary_id,),
            ).fetchone()
            if latest and latest["body_hash"] == body_hash and not diary["withdrawn"]:
                for span in accepted_spans:
                    if not self._conn.execute('SELECT 1 FROM revision_spans WHERE revision_id=? AND range_start=? AND range_end=? AND text=? AND suggestion_id=?', (latest['id'], span['start'], span['end'], span['text'], span['suggestion_id'])).fetchone():
                        raise SchemaError('已提交版本的来源标记不可改写')
                return self.get_revision(latest["id"])  # type: ignore[return-value]
            self._conn.execute("UPDATE diaries SET withdrawn=0 WHERE id=?", (diary_id,))
            revision_no = (int(latest["revision_no"]) if latest else 0) + 1
            revision_id = f"rev-{uuid.uuid4().hex[:12]}"
            self._conn.execute(
                """
                INSERT INTO diary_revisions(
                  id, diary_id, revision_no, raw_text, body_hash,
                  template_version, template_date, submitted_at
                ) VALUES (?,?,?,?,?,?,?,?)
                """,
                (
                    revision_id,
                    diary_id,
                    revision_no,
                    raw_text,
                    body_hash,
                    template_version,
                    template_date,
                    now,
                ),
            )
            for span in accepted_spans or []:
                self.add_revision_span(revision_id, span['start'], span['end'], span['text'],
                                       origin='ai_suggested_user_accepted', suggestion_id=span['suggestion_id'])
            if self._conn.execute("SELECT 1 FROM sqlite_master WHERE name='source_segments'").fetchone():
                from .capture import reconcile
                # Withdrawal is a new provenance boundary; never resurrect old segment IDs.
                reconcile(self, revision_id, latest['id'] if latest and not diary['withdrawn'] else None)
            # 详情/来源必须在 span 与 reconcile 冻结 segments 之后捕获，否则会把
            # 一份空 segments 当成该修订的固定详情（T14 生产接线缺口）。
            record_change(
                self,
                entity_type="revision",
                entity_id=revision_id,
                lifecycle="active",
                projection={
                    "entity_type": "revision",
                    "diary_id": diary_id,
                    "revision_no": revision_no,
                    "body_hash": body_hash,
                    "template_version": template_version,
                    "template_date": template_date,
                },
            )
            self._conn.execute(
                "UPDATE diaries SET latest_revision_id=?, updated_at=? WHERE id=?",
                (revision_id, now, diary_id),
            )
            # 聚合变更之后再登记日记：create_revision 会推进 diaries.latest_revision_id，
            # 若只在 update_diary/save_draft 时登记，旧 PUT 会留下“真实日记已指向新
            # 修订、固定日记详情仍是最旧值”的持久漂移，客户端没有新变化可纠正。
            record_change(
                self,
                entity_type="diary",
                entity_id=diary_id,
                lifecycle=diary_lifecycle(withdrawn=False),
                projection={
                    "entity_type": "diary",
                    "diary_date": diary["diary_date"],
                    "withdrawn": False,
                },
                diary_date=diary["diary_date"],
            )
            if latest:
                self.mark_source_stale(diary_id=diary_id, preserve_unchanged=not diary["withdrawn"])
            self._commit()
        result = self.get_revision(revision_id)
        assert result is not None
        return result

    def get_revision(self, revision_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT *, LENGTH(raw_text) AS chars FROM diary_revisions WHERE id=?",
                (revision_id,),
            ).fetchone()
        if not row:
            return None
        return dict(row)

    def list_revisions(self, diary_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, diary_id, revision_no, body_hash, template_version,"
                " template_date, submitted_at, LENGTH(raw_text) AS chars"
                " FROM diary_revisions WHERE diary_id=? ORDER BY revision_no",
                (diary_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def add_revision_span(
        self,
        revision_id: str,
        range_start: int,
        range_end: int,
        text: str,
        *,
        origin: str = "user",
        suggestion_id: str | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO revision_spans(revision_id, range_start, range_end, origin, suggestion_id, text)
                VALUES (?,?,?,?,?,?)
                """,
                (revision_id, range_start, range_end, origin, suggestion_id, text),
            )
            self._commit()

    # —— 任务（幂等、租约） ——————————————————————————————————

    def acquire_write_gate(self, diary_id: str | None = None) -> None:
        """真实跨连接写准入：SAVEPOINT/RLock 本身不是 SQLite 写锁。

        键控任务/回执的「先查后领」必须在真实写锁之后：否则两个连接都能在对方
        提交前看到「无任务 + 旧版本」，同键请求会变成两次执行。先做一次真实写入
        取得写锁；迁移 6 之前的库没有同步元信息表，退回对目标日记行的真实写入。
        调用方负责外层 ``transaction()``（同一连接上的后续读写都在这把锁里）。
        """
        metadata = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_metadata'"
        ).fetchone()
        if metadata is not None:
            self._conn.execute("UPDATE sync_metadata SET updated_at=updated_at WHERE id=1")
            return
        if diary_id:
            self._conn.execute(
                "UPDATE diaries SET updated_at=updated_at WHERE id=?", (diary_id,)
            )

    def create_job(
        self,
        kind: str,
        idempotency_key: str,
        *,
        input_ref: str | None = None,
        max_attempts: int = 3,
    ) -> dict[str, Any]:
        """幂等创建任务：同 kind+key 返回既有任务。"""
        now = _now()
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM jobs WHERE kind=? AND idempotency_key=?",
                (kind, idempotency_key),
            ).fetchone()
            if existing:
                return dict(existing)
            job_id = f"job-{uuid.uuid4().hex[:12]}"
            self._conn.execute(
                """
                INSERT INTO jobs(id, kind, idempotency_key, status, input_ref, max_attempts, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?)
                """,
                (job_id, kind, idempotency_key, "queued", input_ref, max_attempts, now, now),
            )
            self._commit()
            row = self._conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None

    def record_job_request(
        self, job_id: str, *, input_hash: str, request: dict[str, Any]
    ) -> None:
        """在领取事务内冻结任务请求身份（无正文），供同键重放与崩溃恢复核对。

        结果 payload 与身份分开存放：``result_json`` 的 ``request`` 只有日记 ID、
        版本、正文哈希与请求哈希，不含正文/quote/候选；任务结果本身仍只存计数与
        ``record_ids``。finish_job 覆盖 ``result_json`` 时由调用方把身份一起带上。
        """
        with self.transaction():
            self._conn.execute(
                "UPDATE jobs SET input_hash=?, result_json=? WHERE id=?",
                (
                    input_hash,
                    json.dumps(
                        {"request": request}, ensure_ascii=False, allow_nan=False
                    ),
                    job_id,
                ),
            )
            self._commit()

    def find_job(self, kind: str, idempotency_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE kind=? AND idempotency_key=?",
                (kind, idempotency_key),
            ).fetchone()
        return dict(row) if row else None

    def lease_job(self, job_id: str, owner: str, ttl_seconds: int = 300, *, stage_keys: tuple[tuple[str, str], ...] = ()) -> dict[str, Any] | None:
        """领取任务：queued/retryable 或租约过期的 running。"""
        now = datetime.now(timezone.utc)
        expires = now + timedelta(seconds=ttl_seconds)
        with self.transaction():
            job = self.get_job(job_id)
            if not job:
                return None
            if job['run_id']:
                run = self._conn.execute('SELECT * FROM processing_runs WHERE id=?', (job['run_id'],)).fetchone()
                if (job['kind'] != 'judgment_stage' or (job['recipe_version'], job['step']) not in stage_keys
                    or job['step'] not in {'extract', 'validate'} or not run
                    or run['status'] not in {'queued', 'extracting', 'validating', 'retryable_failed'}
                    or not self.source_is_current(run['revision_id'])
                    or any(job[j] != run[r] for j, r in [('owner_id','owner_id'), ('input_ref','revision_id'), ('input_hash','input_hash'), ('recipe_version','recipe_version')])):
                    return None
                if job['step'] == 'validate' and not self._conn.execute(
                    "SELECT 1 FROM jobs WHERE run_id=? AND step='extract' AND status='succeeded' AND result_json IS NOT NULL", (run['id'],)).fetchone():
                    return None
            changed = self._conn.execute(
                "UPDATE jobs SET status='running', lease_owner=?, lease_expires_at=?,"
                " attempts=attempts+1, lease_generation=lease_generation+1, updated_at=?"
                " WHERE id=? AND (next_attempt_at IS NULL OR next_attempt_at<=?)"
                " AND (status='queued' OR (status='running' AND (lease_expires_at IS NULL OR lease_expires_at<=?)))",
                (owner, expires.isoformat(), now.isoformat(), job_id, now.isoformat(), now.isoformat()),
            ).rowcount
            if changed and job['run_id']:
                self._conn.execute('UPDATE processing_runs SET status=?,error_code=NULL,updated_at=? WHERE id=?',
                                   ('extracting' if job['step'] == 'extract' else 'validating', _now(), job['run_id']))
            return self.get_job(job_id) if changed else None

    def job_lease_is_current(self, lease: dict[str, Any]) -> bool:
        """Call inside the result transaction, before any business writes."""
        current = self.get_job(lease['id'])
        return bool(current and current['status'] == 'running'
                    and current['lease_owner'] == lease.get('lease_owner')
                    and current['lease_generation'] == lease.get('lease_generation')
                    and current['lease_expires_at'] and current['lease_expires_at'] > _now())

    def finish_job(
        self,
        job_id: str,
        status: str,
        *,
        result_ref: str | None = None,
        error_code: str | None = None,
        error_detail: str | None = None,
        lease: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if status not in {"succeeded", "failed", "cancelled", "stale"}:
            raise SchemaError(f"非法任务终态：{status}")
        now = _now()
        with self.transaction():
            if lease is not None and (lease.get("id") != job_id or not self.job_lease_is_current(lease)):
                return None
            self._conn.execute(
                "UPDATE jobs SET status=?, result_ref=?, result_json=?, error_code=?, error_detail=?,"
                " lease_owner=NULL, lease_expires_at=NULL, next_attempt_at=NULL, finished_at=?, updated_at=? WHERE id=?",
                (status, result_ref, json.dumps(result, ensure_ascii=False, allow_nan=False) if result is not None else None,
                 error_code, error_detail, now, now, job_id),
            )
            job = self.get_job(job_id)
            if job and job['run_id'] and status != 'succeeded':
                self._conn.execute('UPDATE processing_runs SET status=?,error_code=?,updated_at=? WHERE id=?',
                                   ('terminal_failed' if status == 'failed' else status, error_code, now, job['run_id']))
            return job

    def get_owned_diary(self, diary_id: str, *, owner_id: str = "pensieve") -> dict[str, Any] | None:
        """按 owner_id 隔离读取单条日记原始行（不开启新事务，可安全复用外层事务）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM diaries WHERE id=? AND owner_id=?",
                (diary_id, owner_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def read_sync_metadata_row(self) -> dict[str, Any] | None:
        """只读单行 sync_metadata 真实已提交水位（不初始化 metadata、不触发 bootstrap）。"""
        return read_sync_metadata_row(self)

    def latest_failed_job_for_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE run_id=? AND status='failed' ORDER BY created_at DESC LIMIT 1",
                (run_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def count_model_calls_for_run(self, run_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT count(*) FROM model_calls WHERE run_id=?",
                (run_id,),
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def requeue_job(self, job_id: str, error_code: str | None = None, error_detail: str | None = None,
                    *, lease: dict[str, Any] | None = None, reset_attempts: bool = False) -> dict[str, Any] | None:
        """Worker retries back off; explicit user retries can run immediately."""
        now = datetime.now(timezone.utc)
        with self.transaction():
            if lease is not None and (lease.get("id") != job_id or not self.job_lease_is_current(lease)):
                return None
            job = self.get_job(job_id)
            if job and job['run_id']:
                run = self._conn.execute('SELECT * FROM processing_runs WHERE id=?', (job['run_id'],)).fetchone()
                if (not run or run['status'] in {'cancelled', 'stale', 'preview_ready'}
                    or (lease is None and job['status'] != 'failed')
                    or not self.source_is_current(run['revision_id'])):
                    return None
            delay = min(300, 2 ** min(9, max(1, int(lease['attempts'])))) if lease else 0
            if reset_attempts:
                self._conn.execute(
                    "UPDATE jobs SET attempts=0, status='queued', lease_owner=NULL, lease_expires_at=NULL,"
                    " error_code=?, error_detail=?, updated_at=?, next_attempt_at=?, finished_at=NULL WHERE id=?",
                    (error_code, error_detail, now.isoformat(), (now + timedelta(seconds=delay)).isoformat(), job_id),
                )
            else:
                self._conn.execute(
                    "UPDATE jobs SET status='queued', lease_owner=NULL, lease_expires_at=NULL,"
                    " error_code=?, error_detail=?, updated_at=?, next_attempt_at=?, finished_at=NULL WHERE id=?",
                    (error_code, error_detail, now.isoformat(), (now + timedelta(seconds=delay)).isoformat(), job_id),
                )
            if job and job['run_id']:
                self._conn.execute('UPDATE processing_runs SET status=?,error_code=?,updated_at=? WHERE id=?',
                                   ('retryable_failed' if lease else 'queued', error_code, now.isoformat(), job['run_id']))
            return self.get_job(job_id)

    def list_jobs(self, kind: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        sql = "SELECT * FROM jobs"
        params: list[Any] = []
        if kind:
            sql += " WHERE kind=?"
            params.append(kind)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def runnable_jobs(self, limit: int = 30, *, stage_keys: tuple[tuple[str, str], ...] = ()) -> list[dict[str, Any]]:
        allowed = "run_id IS NULL"
        params: list[Any] = []
        if stage_keys:
            allowed += " OR (kind='judgment_stage' AND (" + ' OR '.join('(recipe_version=? AND step=?)' for _ in stage_keys) + '))'
            params.extend(value for key in stage_keys for value in key)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM jobs WHERE ({allowed}) AND (next_attempt_at IS NULL OR next_attempt_at<=?) AND (status='queued' OR (status='running' AND (lease_expires_at IS NULL OR lease_expires_at<?))) ORDER BY created_at LIMIT ?",
                (*params, _now(), _now(), limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def source_is_current(self, revision_id: str) -> bool:
        revision = self.get_revision(revision_id)
        if not revision:
            return False
        with self._lock:
            row = self._conn.execute("SELECT latest_revision_id, withdrawn FROM diaries WHERE id=?", (revision["diary_id"],)).fetchone()
        return bool(row and not row["withdrawn"] and row["latest_revision_id"] == revision_id)

    def evidence_is_current(self, revision_id: str, evidence: list[dict]) -> bool:
        from .capture import evidence_is_current
        with self._lock:
            return evidence_is_current(self, revision_id, evidence)

    def invalidate_exports(self, item_ids: set[str]) -> set[str]:
        """把引用了这些个人条目的导出标为失效，返回**本次实际失效**的导出 ID。

        返回值给 ``purge_source`` 当写前副本清除闭包用：只有本事务真正命中的
        export_file 才需要清副本，不能把整个事务组登记过的身份都当成闭包
        （root 独审：同组较早的无关写入会被误删）。
        """
        # 导出失效是同步可见的业务变化：状态更新与 ``export_file`` 日志必须
        # 同事务（T13 回修 F1）。否则撤回/更正/purge 后客户端仍把旧导出
        # 当作 ready。
        invalidated: set[str] = set()
        with self.transaction():
            rows = self._conn.execute(
                "SELECT id, format, recipe, manifest_json FROM dataset_exports"
                " WHERE status='succeeded' AND recipe NOT LIKE 'judgment-export/%'"
            ).fetchall()
            for row in rows:
                manifest = json.loads(row["manifest_json"] or "{}")
                ids = {it["id"] for it in manifest.get("items", [])}
                if not ids or ids & item_ids:
                    self._conn.execute(
                        "UPDATE dataset_exports SET status='invalidated', files_json=NULL WHERE id=?",
                        (row["id"],),
                    )
                    record_change(
                        self,
                        entity_type="export_file",
                        entity_id=row["id"],
                        lifecycle="invalidated",
                        projection={
                            "entity_type": "export_file",
                            "recipe": row["recipe"],
                            "status": "invalidated",
                            "format": row["format"],
                        },
                    )
                    invalidated.add(row["id"])
            self._commit()
        return invalidated

    # —— 候选条目 ————————————————————————————————————————

    def insert_candidates(self, revision_id: str, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        now = _now()
        inserted: list[dict[str, Any]] = []
        with self.transaction():
            from .capture import evidence_identity
            approved_ids = {i['id'] for i in self.list_dataset_items(status='approved')}
            prior_candidates: list[dict[str, Any]] = []
            if approved_ids:
                approved_list = list(approved_ids)
                for off in range(0, len(approved_list), 200):
                    chunk = approved_list[off : off + 200]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = self._conn.execute(
                        f"SELECT id, revision_id, kind, statement_type, payload_json, evidence_json FROM candidates WHERE id IN ({placeholders}) AND revision_id <> ?",
                        [*chunk, revision_id],
                    ).fetchall()
                    for r in rows:
                        prior_candidates.append(
                            {
                                "id": r["id"],
                                "revision_id": r["revision_id"],
                                "kind": r["kind"],
                                "statement_type": r["statement_type"],
                                "payload": json.loads(r["payload_json"]),
                                "evidence": json.loads(r["evidence_json"]),
                            }
                        )
            prior = [
                c
                for c in prior_candidates
                if self.evidence_is_current(c["revision_id"], c["evidence"])
            ]
            revision_row = self.get_revision(revision_id) or {}
            rev_diary_id = revision_row.get("diary_id", "")
            rev_raw_text = str(revision_row.get("raw_text") or "")
            rev_diary_date_row = (
                self._conn.execute("SELECT diary_date FROM diaries WHERE id = ?", (rev_diary_id,)).fetchone()
                if rev_diary_id
                else None
            )
            rev_diary_date = rev_diary_date_row["diary_date"] if rev_diary_date_row else None

            def signature(rid, cand):
                refs = evidence_identity(self, rid, cand.get('evidence', []))
                if not refs:
                    return None
                anchors = [(quote, tuple((sid, max(a, start)-a, min(b, end)-a) for sid, a, b in parts)) for quote, start, end, parts in refs]
                return json.dumps([cand.get('kind'), cand.get('statement_type'), cand.get('payload'), anchors], ensure_ascii=False, sort_keys=True)

            def semantic_quote_key(cand):
                ev_list = cand.get("evidence") or []
                quotes = [
                    str(ev.get("quote") or "").strip()
                    for ev in ev_list
                    if isinstance(ev, dict) and str(ev.get("quote") or "").strip()
                ]
                if not quotes:
                    return None
                return json.dumps(
                    [cand.get("kind"), cand.get("statement_type"), cand.get("payload"), quotes],
                    ensure_ascii=False,
                    sort_keys=True,
                )

            preserved = {signature(c['revision_id'], c) for c in prior}
            preserved.discard(None)

            # 同日记跨修订增量去重与已拒绝项复活抑制：
            # 1) 同一篇日记旧修订上仍有效（evidence_is_current）的待审候选不重复入队；
            # 2) 同一篇日记旧修订上已被用户显式判为 rejected 且原文摘录未改写的误提项不再复活。
            suppressed_same_diary_keys: set[str] = set()
            if rev_diary_id:
                same_diary_rows = self._conn.execute(
                    """
                    SELECT c.id, c.revision_id, c.kind, c.statement_type,
                           c.payload_json, c.evidence_json, c.status
                    FROM candidates c
                    JOIN diary_revisions r ON r.id = c.revision_id
                    WHERE r.diary_id = ?
                      AND c.revision_id <> ?
                      AND c.status IN ('proposed', 'needs_clarification', 'ready_for_review', 'rejected')
                    """,
                    (rev_diary_id, revision_id),
                ).fetchall()
                for srow in same_diary_rows:
                    scand = {
                        "id": srow["id"],
                        "revision_id": srow["revision_id"],
                        "kind": srow["kind"],
                        "statement_type": srow["statement_type"],
                        "payload": json.loads(srow["payload_json"]),
                        "evidence": json.loads(srow["evidence_json"]),
                    }
                    s_status = str(srow["status"])
                    if s_status == "rejected":
                        quotes = [
                            str(ev.get("quote") or "").strip()
                            for ev in scand["evidence"]
                            if isinstance(ev, dict) and str(ev.get("quote") or "").strip()
                        ]
                        still_present = bool(quotes) and all(q in rev_raw_text for q in quotes)
                        if not still_present and not self.evidence_is_current(scand["revision_id"], scand["evidence"]):
                            continue
                    else:
                        if not self.evidence_is_current(scand["revision_id"], scand["evidence"]):
                            continue
                    sig = signature(scand["revision_id"], scand)
                    if sig is not None:
                        preserved.add(sig)
                    sq_key = semantic_quote_key(scand)
                    if sq_key is not None:
                        suppressed_same_diary_keys.add(sq_key)

            seen_batch_keys: set[str] = set()
            for cand in candidates:
                cand_sig = signature(revision_id, cand)
                if cand_sig in preserved:
                    continue
                cand_sq_key = semantic_quote_key(cand)
                if cand_sq_key is not None and (
                    cand_sq_key in suppressed_same_diary_keys or cand_sq_key in seen_batch_keys
                ):
                    continue
                if cand_sq_key is not None:
                    seen_batch_keys.add(cand_sq_key)
                metadata = {k: v for k, v in cand.items() if k not in {"id", "payload", "evidence", "status", "review_status"}}
                metadata["source"] = {**(cand.get("source") or {}), "revision_id": revision_id,
                                      "diary_id": rev_diary_id or None, "diary_date": rev_diary_date}
                fingerprint = self._body_hash(json.dumps([cand.get("kind"), cand.get("statement_type"), cand.get("payload"), cand.get("evidence")], ensure_ascii=False, sort_keys=True))
                cand_id = cand.get("id") or f"cand-{uuid.uuid4().hex[:12]}"
                payload = json.dumps(cand.get("payload") or {}, ensure_ascii=False)
                evidence = json.dumps(cand.get("evidence") or [], ensure_ascii=False)
                quality = json.dumps(
                    {
                        "statement_type": cand.get("statement_type"),
                        "uncertainty_reasons": cand.get("uncertainty_reasons") or [],
                        "memory_eligible": bool(cand.get("memory_eligible", False)),
                        "export_eligible": bool(cand.get("export_eligible", False)),
                    },
                    ensure_ascii=False,
                )
                cursor = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO candidates(
                      id, revision_id, kind, payload_json, evidence_json,
                      display_text, statement_type, quality_json, status,
                      extraction_run_id, created_at, updated_at, metadata_json, fingerprint
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        cand_id,
                        revision_id,
                        cand.get("kind", "fact"),
                        payload,
                        evidence,
                        cand.get("display_text"),
                        cand.get("statement_type", "explicit_statement"),
                        quality,
                        cand.get("review_status", cand.get("status", "proposed")),
                        cand.get("extraction_run_id"),
                        now,
                        now,
                        json.dumps(metadata, ensure_ascii=False),
                        fingerprint,
                    ),
                )
                # OR IGNORE 静默跳过的行（如重跑时确定性 id 撞车）不算已持久化
                if cursor.rowcount:
                    record_change(
                        self,
                        entity_type="candidate",
                        entity_id=cand_id,
                        lifecycle=candidate_lifecycle(cand.get("review_status", cand.get("status", "proposed"))),
                        projection={
                            "entity_type": "candidate",
                            "revision_id": revision_id,
                            "kind": cand.get("kind", "fact"),
                            "status": cand.get("review_status", cand.get("status", "proposed")),
                        },
                    )
                    inserted.append({**cand, "id": cand_id})
            self._commit()
        return inserted

    def list_candidates(
        self,
        revision_id: str | None = None,
        status: str | None = None,
        *,
        statuses: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        sql = """
            SELECT c.*,
                   r.diary_id AS _rev_diary_id,
                   r.revision_no AS _rev_no,
                   d.diary_date AS _rev_diary_date
            FROM candidates c
            LEFT JOIN diary_revisions r ON r.id = c.revision_id
            LEFT JOIN diaries d ON d.id = r.diary_id
            WHERE 1=1
        """
        params: list[Any] = []
        if revision_id:
            sql += " AND c.revision_id=?"
            params.append(revision_id)
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            sql += f" AND c.status IN ({placeholders})"
            params.extend(statuses)
        elif status:
            sql += " AND c.status=?"
            params.append(status)
        sql += " ORDER BY c.created_at"
        # 正文与 CAS 令牌同一读快照（否则并发写会让列表给出「旧状态 + 新版本」）。
        with self.read_snapshot():
            rows = self._conn.execute(sql, params).fetchall()
            versions = entity_versions(self, "candidate") if rows else {}
        items = []
        for row in rows:
            meta = json.loads(row["metadata_json"] or "{}")
            src = {
                **(meta.get("source") or {}),
                "diary_id": row["_rev_diary_id"],
                "revision_id": row["revision_id"],
                "diary_date": row["_rev_diary_date"],
            }
            if row["_rev_no"] is not None:
                src["revision_no"] = row["_rev_no"]
            items.append(
                {
                    **meta,
                    "id": row["id"],
                    "revision_id": row["revision_id"],
                    "kind": row["kind"],
                    "payload": json.loads(row["payload_json"]),
                    "evidence": json.loads(row["evidence_json"]),
                    "display_text": row["display_text"],
                    "statement_type": row["statement_type"],
                    "quality": json.loads(row["quality_json"] or "{}"),
                    "status": row["status"],
                    "extraction_run_id": row["extraction_run_id"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "source": src,
                    "entity_version": versions.get(row["id"], 0),
                }
            )
        return items

    def set_candidate_status(self, candidate_id: str, status: str) -> bool:
        with self.transaction():
            row = self._conn.execute(
                "SELECT kind, status FROM candidates WHERE id=?", (candidate_id,)
            ).fetchone()
            if not row:
                return False
            cursor = self._conn.execute(
                "UPDATE candidates SET status=?, updated_at=? WHERE id=?",
                (status, _now(), candidate_id),
            )
            if cursor.rowcount:
                record_change(
                    self,
                    entity_type="candidate",
                    entity_id=candidate_id,
                    lifecycle=candidate_lifecycle(status),
                    projection={"entity_type": "candidate", "kind": row["kind"], "status": status},
                )
            self._commit()
        return cursor.rowcount > 0

    # —— 正式条目 ————————————————————————————————————————

    def upsert_dataset_item(self, item: dict[str, Any]) -> dict[str, Any]:
        now = _now()
        lineage = dict(item.get("lineage") or {})
        for key in ("evidence", "occurred_at", "time_precision", "recorded_at", "valid_from", "valid_to", "model_id", "prompt_version", "extraction_run_id", "uncertainty_reasons", "supersedes_id"):
            if key in item:
                lineage[key] = item[key]
        # 顶层资格字段并入 lineage，保证 round-trip
        if "memory_eligible" in item:
            lineage["memory_eligible"] = bool(item["memory_eligible"])
        if "export_eligible" in item:
            lineage["export_eligible"] = bool(item["export_eligible"])
        if "statement_type" in item:
            lineage.setdefault("statement_type", item["statement_type"])
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO dataset_items(
                  id, logical_id, item_version, owner_id, kind, payload_json,
                  display_text, status, lineage_json, source_json, content_hash,
                  created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(logical_id, item_version) DO UPDATE SET
                  payload_json=excluded.payload_json,
                  display_text=excluded.display_text,
                  status=excluded.status,
                  lineage_json=excluded.lineage_json,
                  source_json=excluded.source_json,
                  content_hash=excluded.content_hash,
                  updated_at=excluded.updated_at
                """,
                (
                    item["id"],
                    item["logical_id"],
                    int(item["item_version"]),
                    item.get("owner_id", "pensieve"),
                    item["kind"],
                    json.dumps(item.get("payload") or {}, ensure_ascii=False),
                    item.get("display_text"),
                    item.get("status", item.get("review_status", "approved")),
                    json.dumps(lineage, ensure_ascii=False),
                    json.dumps(item.get("source") or {}, ensure_ascii=False),
                    item.get("content_hash") or personal_content_hash(item.get("payload") or {}),
                    now,
                    now,
                ),
            )
            status = item.get("status", item.get("review_status", "approved"))
            source_obj = item.get("source") or {}
            record_change(
                self,
                entity_type="personal_item",
                entity_id=item["id"],
                lifecycle=item_lifecycle(status),
                projection={
                    "entity_type": "personal_item",
                    "item_version": int(item["item_version"]),
                    "logical_id": item["logical_id"],
                    "status": status,
                    "source_state": "current" if status != "source_stale" else "stale",
                    "export_eligible": personal_item_export_eligible(
                        status=status,
                        lineage=lineage,
                        source=source_obj if isinstance(source_obj, dict) else {},
                    ),
                    "memory_eligible": bool(item.get("memory_eligible", lineage.get("memory_eligible", False))),
                },
            )
            self._commit()
        return item

    @staticmethod
    def _decode_dataset_item_row(row: Any, *, entity_version: int = 0) -> dict[str, Any]:
        lineage = json.loads(row["lineage_json"] or "{}")
        return {
            **lineage,
            "schema_version": "personal-dataset/1",
            "review_status": row["status"],
            "id": row["id"],
            "logical_id": row["logical_id"],
            "item_version": int(row["item_version"]),
            "owner_id": row["owner_id"],
            "kind": row["kind"],
            "payload": json.loads(row["payload_json"]),
            "display_text": row["display_text"],
            "status": row["status"],
            "lineage": lineage,
            "source": json.loads(row["source_json"] or "{}"),
            "content_hash": row["content_hash"],
            "memory_eligible": bool(lineage.get("memory_eligible", False)),
            "export_eligible": bool(lineage.get("export_eligible", True)),
            "statement_type": lineage.get("statement_type"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "entity_version": entity_version,
        }

    def get_dataset_item(
        self,
        item_id: str,
        *,
        item_version: int | None = None,
    ) -> dict[str, Any] | None:
        """按主键（及可选版本号）精确读取单条个人数据条目，避免记忆任务全表扫描。"""
        if not item_id:
            return None
        with self.read_snapshot():
            if item_version is None:
                row = self._conn.execute(
                    "SELECT * FROM dataset_items WHERE id = ? LIMIT 1",
                    (item_id,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM dataset_items WHERE id = ? AND item_version = ? LIMIT 1",
                    (item_id, int(item_version)),
                ).fetchone()
            if row is None:
                return None
            owner_id = row["owner_id"] or DEFAULT_OWNER
            ver_row = self._conn.execute(
                "SELECT entity_version FROM sync_entity_registry"
                " WHERE owner_id=? AND entity_type='personal_item' AND entity_id=?",
                (owner_id, row["id"]),
            ).fetchone()
            ev = int(ver_row["entity_version"]) if ver_row is not None else 0
        return self._decode_dataset_item_row(row, entity_version=ev)

    def find_dataset_items_for_import(
        self,
        *,
        item_ids: Iterable[str],
        logical_ids: Iterable[str],
    ) -> list[dict[str, Any]]:
        """按批次涉及的 id 与 logical_id 精准批量读取现有条目（消除导入预览/提交全表扫描）。"""
        def _safe_utf8_keys(values: Iterable[str]) -> list[str]:
            out: list[str] = []
            seen: set[str] = set()
            for v in values:
                if not isinstance(v, str) or not v or v in seen:
                    continue
                try:
                    v.encode("utf-8")
                except UnicodeEncodeError:
                    continue
                seen.add(v)
                out.append(v)
            return out

        clean_ids = _safe_utf8_keys(item_ids)
        clean_logicals = _safe_utf8_keys(logical_ids)
        if not clean_ids and not clean_logicals:
            return []
        rows_by_id: dict[str, Any] = {}
        with self.read_snapshot():
            for offset in range(0, len(clean_ids), 200):
                batch = clean_ids[offset : offset + 200]
                placeholders = ",".join("?" for _ in batch)
                for row in self._conn.execute(
                    f"SELECT * FROM dataset_items WHERE id IN ({placeholders})",
                    batch,
                ).fetchall():
                    rows_by_id[str(row["id"])] = row
            for offset in range(0, len(clean_logicals), 200):
                batch = clean_logicals[offset : offset + 200]
                placeholders = ",".join("?" for _ in batch)
                for row in self._conn.execute(
                    f"SELECT * FROM dataset_items WHERE logical_id IN ({placeholders})",
                    batch,
                ).fetchall():
                    rows_by_id[str(row["id"])] = row
            versions = entity_versions(self, "personal_item") if rows_by_id else {}
        return [
            self._decode_dataset_item_row(row, entity_version=versions.get(row["id"], 0))
            for row in rows_by_id.values()
        ]

    def get_dataset_export(self, export_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM dataset_exports WHERE id=?", (export_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def list_dataset_exports(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, format, status, created_at, manifest_json "
                "FROM dataset_exports ORDER BY created_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_dataset_items(self, status: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM dataset_items"
        params: list[Any] = []
        if status:
            sql += " WHERE status=?"
            params.append(status)
        sql += " ORDER BY created_at"
        # 与 list_candidates 同理：条目正文与同步版本来自同一读快照。
        with self.read_snapshot():
            rows = self._conn.execute(sql, params).fetchall()
            versions = entity_versions(self, "personal_item") if rows else {}
        return [
            self._decode_dataset_item_row(row, entity_version=versions.get(row["id"], 0))
            for row in rows
        ]

    # —— 题目与答案 ————————————————————————————————————

    def insert_question(self, question: dict[str, Any]) -> dict[str, Any]:
        """写入 questions_v2；同 id 幂等。"""
        now = _now()
        with self.transaction():
            cursor = self._conn.execute(
                """
                INSERT OR IGNORE INTO questions_v2(
                  id, type, prompt, source_refs, candidate_refs,
                  question_version, status, created_at, updated_at, options_json, metadata_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    question["id"],
                    question["type"],
                    question["prompt"],
                    question.get("source_refs", "[]"),
                    question.get("candidate_refs", "[]"),
                    int(question.get("question_version", 1)),
                    question.get("status", "open"),
                    question.get("created_at", now),
                    now,
                    json.dumps(question.get("options") or [], ensure_ascii=False),
                    json.dumps(question.get("metadata") or {}, ensure_ascii=False),
                ),
            )
            if cursor.rowcount:
                record_change(
                    self,
                    entity_type="question",
                    entity_id=question["id"],
                    lifecycle=question_lifecycle(question.get("status", "open")),
                    projection={
                        "entity_type": "question",
                        "type": question["type"],
                        "status": question.get("status", "open"),
                    },
                )
            self._commit()
        return question

    def list_questions(self, status: str | None = "open") -> list[dict[str, Any]]:
        sql = "SELECT * FROM questions_v2"
        params: list[Any] = []
        if status:
            sql += " WHERE status=?"
            params.append(status)
        sql += " ORDER BY created_at"
        # 题目正文与 CAS 令牌同一读快照。
        with self.read_snapshot():
            rows = self._conn.execute(sql, params).fetchall()
            versions = entity_versions(self, "question") if rows else {}
        items = []
        for row in rows:
            items.append(
                {
                    "id": row["id"],
                    "type": row["type"],
                    "prompt": row["prompt"],
                    "options": json.loads(row["options_json"]),
                    "metadata": json.loads(row["metadata_json"]),
                    "source_refs": json.loads(row["source_refs"] or "[]"),
                    "candidate_refs": json.loads(row["candidate_refs"] or "[]"),
                    "question_version": int(row["question_version"]),
                    "status": row["status"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "entity_version": versions.get(row["id"], 0),
                }
            )
        return items

    def get_question(self, question_id: str) -> dict[str, Any] | None:
        for q in self.list_questions(status=None):
            if q["id"] == question_id:
                return q
        return None

    def set_question_status(self, question_id: str, status: str, *, operation: str | None = None) -> bool:
        with self.transaction():
            cursor = self._conn.execute(
                "UPDATE questions_v2 SET status=?, updated_at=? WHERE id=?",
                (status, _now(), question_id),
            )
            if cursor.rowcount:
                record_change(
                    self,
                    entity_type="question",
                    entity_id=question_id,
                    lifecycle=question_lifecycle(status),
                    operation=operation,
                    projection={"entity_type": "question", "status": status},
                )
            self._commit()
        return cursor.rowcount > 0

    def insert_answer(
        self, question_id: str, raw_response: str, answer_version: int = 1
    ) -> dict[str, Any]:
        answer_id = f"ans-{uuid.uuid4().hex[:10]}"
        now = _now()
        with self.transaction():
            self._conn.execute(
                "INSERT INTO answers_v2(id, question_id, answer_version, raw_response, created_at)"
                " VALUES (?,?,?,?,?)",
                (answer_id, question_id, answer_version, raw_response, now),
            )
            self._conn.execute(
                "UPDATE questions_v2 SET status='answered', updated_at=? WHERE id=?",
                (now, question_id),
            )
            record_change(
                self,
                entity_type="question",
                entity_id=question_id,
                lifecycle="answered",
                projection={"entity_type": "question", "status": "answered", "answer_version": answer_version},
            )
            self._commit()
        return {
            "id": answer_id,
            "question_id": question_id,
            "answer_version": answer_version,
            "raw_response": raw_response,
            "created_at": now,
        }

    # —— 旧日记迁移 ————————————————————————————————————

    def migrate_legacy_diaries(self) -> dict[str, int]:
        """为没有 revision 的旧日记生成 revision 1 + 草稿（计划 §18.2）。

        - 原样正文成为 revision 1，标记 legacy_unstructured
        - 当前可编辑副本成为草稿
        - 不自动插模板、不伪造证据
        幂等：已有 revision 的日记跳过。
        """
        migrated = 0
        skipped = 0
        with self._lock:
            diaries = self._conn.execute(
                "SELECT id, diary_date, content FROM diaries"
            ).fetchall()
        for diary in diaries:
            diary_id = diary["id"]
            existing_revs = self.list_revisions(diary_id)
            if existing_revs:
                skipped += 1
                continue
            content = diary["content"] or ""
            if not content.strip():
                skipped += 1
                continue
            # 迁移的 flag、revision 与草稿同一事务：日志登记失败时整篇回滚，
            # 不能留下“有 flag 没 revision”或“有 revision 没草稿”的半成品。
            with self.transaction():
                # 标记 legacy（写入 legacy_flag 列）
                try:
                    self._conn.execute(
                        "UPDATE diaries SET legacy_flag='legacy_unstructured' WHERE id=?",
                        (diary_id,),
                    )
                except sqlite3.OperationalError:  # noqa: BLE001 - 旧表可能没有列
                    pass
                self.create_revision(
                    diary_id,
                    content,
                    template_version="legacy_unstructured",
                    template_date=diary["diary_date"],
                )
                self.save_draft(diary_id, content, device_id="migration")
            migrated += 1
        return {"migrated": migrated, "skipped": skipped}

    # —— 完整备份 / 恢复对账 ————————————————————————————————

    def set_item_status(self, item_id: str, status: str) -> bool:
        # 索引清理 + 状态更新同生共死：invalidate_exports 内部的 _commit
        # 在事务内是 no-op，避免状态更新失败时索引已被单独提交掉。
        with self.transaction():
            if status != "approved":
                self._conn.execute("DELETE FROM memory_index WHERE item_id=?", (item_id,))
                self._conn.execute("DELETE FROM memory_links WHERE item_id=?", (item_id,))
                self.invalidate_exports({item_id})
            cursor = self._conn.execute(
                "UPDATE dataset_items SET status=?, updated_at=? WHERE id=?",
                (status, _now(), item_id),
            )
            if cursor.rowcount:
                row = self._conn.execute(
                    "SELECT lineage_json, source_json FROM dataset_items WHERE id=?",
                    (item_id,),
                ).fetchone()
                try:
                    raw_lineage = json.loads(row["lineage_json"] or "{}") if row else {}
                except (TypeError, ValueError):
                    raw_lineage = {}
                try:
                    raw_source = json.loads(row["source_json"] or "{}") if row else {}
                except (TypeError, ValueError):
                    raw_source = {}
                export_eligible = personal_item_export_eligible(
                    status=status,
                    lineage=raw_lineage if isinstance(raw_lineage, dict) else {},
                    source=raw_source if isinstance(raw_source, dict) else {},
                )
                record_change(
                    self,
                    entity_type="personal_item",
                    entity_id=item_id,
                    lifecycle=item_lifecycle(status),
                    projection={
                        "entity_type": "personal_item",
                        "status": status,
                        "export_eligible": export_eligible,
                    },
                )
            self._commit()
        return cursor.rowcount > 0

    def supersede_item(
        self,
        item_id: str,
        new_payload: dict[str, Any],
        *,
        new_version: int | None = None,
    ) -> dict[str, Any] | None:
        """旧版本 → superseded，创建新版本并建立 supersedes 关系。"""
        with self.transaction():
            items = self.list_dataset_items()
            old = next((it for it in items if it["id"] == item_id), None)
            if not old:
                return None
            logical_id = old["logical_id"]
            version = new_version or (max(
                (int(it["item_version"]) for it in items if it["logical_id"] == logical_id),
                default=0,
            ) + 1)
            lineage = dict(old.get("lineage") or {})
            lineage["supersedes_id"] = old["id"]
            new_item = {
                **old,
                "id": f"{logical_id}@v{version}",
                "logical_id": logical_id,
                "item_version": version,
                "owner_id": old.get("owner_id", "pensieve"),
                "kind": old["kind"],
                "payload": new_payload,
                "display_text": old.get("display_text"),
                "status": "approved",
                # upsert 将顶层字段并入 lineage，不能带回旧版本的追溯指针。
                "supersedes_id": old["id"],
                "lineage": lineage,
                "source": old.get("source") or {},
                "content_hash": personal_content_hash(new_payload),
            }
            self.set_item_status(item_id, "superseded")
            self.upsert_dataset_item(new_item)
            return new_item

    def items_by_source(self, diary_id: str | None = None, revision_id: str | None = None) -> list[dict[str, Any]]:
        """按来源查条目（lineage 联动用）。"""
        items = self.list_dataset_items()
        results = []
        for it in items:
            source = it.get("source") or {}
            if diary_id and source.get("diary_id") == diary_id:
                results.append(it)
            elif revision_id and source.get("revision_id") == revision_id:
                results.append(it)
        return results

    def mark_source_stale(self, diary_id: str | None = None, revision_id: str | None = None, *, preserve_unchanged: bool = False) -> int:
        """来源被修改/删除时，受影响条目标记 source_stale 并退出新导出。"""
        affected = self.items_by_source(diary_id=diary_id, revision_id=revision_id)
        if preserve_unchanged:
            affected = [it for it in affected if not self.evidence_is_current(it.get('source', {}).get('revision_id'), it.get('evidence', []))]
        count = 0
        for it in affected:
            if it["status"] in {"approved", "ready_for_review"}:
                self.set_item_status(it["id"], "source_stale")
                count += 1
        revisions = {r["id"] for r in self.list_revisions(diary_id)} if diary_id else ({revision_id} if revision_id else set())
        candidate_ids: set[str] = set()
        if revisions:
            rev_list = [r for r in revisions if r]
            for off in range(0, len(rev_list), 200):
                chunk = rev_list[off : off + 200]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT id, revision_id, evidence_json FROM candidates WHERE revision_id IN ({placeholders})",
                    chunk,
                ).fetchall()
                for r in rows:
                    if not preserve_unchanged or not self.evidence_is_current(
                        r["revision_id"], json.loads(r["evidence_json"])
                    ):
                        candidate_ids.add(r["id"])
        with self.transaction():
            # 来源失效的登记落在调用方外层事务的共享组里；这里不能 new 一个
            # SyncJournal，否则撤回会另开一个组（T13 事务收尾反例 3）。
            journal = shared_journal(self)
            for rid in revisions:
                for case_row in self._conn.execute("SELECT * FROM judgment_case_versions WHERE source_state='current' AND ((case_id,case_version) IN (SELECT case_id,case_version FROM judgment_dependencies WHERE revision_id=? AND kind='evidence') OR run_id IN (SELECT id FROM processing_runs WHERE revision_id=?))", (rid, rid)).fetchall():
                    case = json.loads(case_row['payload_json'])
                    refs = [ref for entries in case['field_evidence'].values() for ref in entries if 'revision_id' in ref]
                    survives = preserve_unchanged and refs and all(self.evidence_is_current(ref.get('revision_id'), [{'quote': ref['quote'], 'span': [ref.get('start'), ref.get('end')]}]) for ref in refs)
                    if not survives:
                        from .judgments.review import invalidate
                        invalidate(self, {case_row['case_id']})
                        self._conn.execute("UPDATE judgment_case_versions SET source_state='stale' WHERE case_id=? AND case_version=?", (case_row['case_id'], case_row['case_version']))
                        # 来源失效必须让同步投影观察到：case_version 不变，
                        # 但独立 entity_version 递增（T13 步骤 3）。
                        journal.record(
                            entity_type="judgment_case",
                            entity_id=case_row['case_id'],
                            lifecycle=case_lifecycle(source_state="stale"),
                            projection={
                                "entity_type": "judgment_case",
                                "case_version": case_row['case_version'],
                                "source_state": "stale",
                            },
                        )
                        # 绑定的 typed answer 也必须登记无正文 invalidated（旧私密回答
                        # 不再可读），不能把这条安全语义推迟到 T15 操作端点。
                        for answer_row in self._conn.execute(
                            "SELECT id FROM judgment_answers"
                            " WHERE case_id=? AND expected_case_version<=?",
                            (case_row['case_id'], case_row['case_version']),
                        ).fetchall():
                            state_row = self._conn.execute(
                                "SELECT lifecycle FROM sync_entity_registry"
                                " WHERE owner_id=? AND entity_type='judgment_answer' AND entity_id=?",
                                ("pensieve", answer_row['id']),
                            ).fetchone()
                            if state_row is not None and state_row['lifecycle'] == 'invalidated':
                                continue
                            journal.record(
                                entity_type="judgment_answer",
                                entity_id=answer_row['id'],
                                lifecycle="invalidated",
                                projection={
                                    "entity_type": "judgment_answer",
                                    "state": "invalidated",
                                },
                            )
                self._conn.execute("UPDATE processing_runs SET status='stale', updated_at=? WHERE revision_id=? AND status NOT IN ('cancelled','stale')", (_now(), rid))
                self._conn.execute("UPDATE jobs SET status='stale', lease_owner=NULL, lease_expires_at=NULL WHERE run_id IN (SELECT id FROM processing_runs WHERE revision_id=?) AND status IN ('queued','running')", (rid,))
            for cid in candidate_ids:
                self.set_candidate_status(cid, "source_stale")
            for q in self.list_questions(status=None):
                if candidate_ids.intersection(q["candidate_refs"]):
                    # 题目映射到 skipped，但变化语义仍是来源失效，必须
                    # 显式 invalidate（F4 冻结映射）。
                    self.set_question_status(q["id"], "stale", operation="invalidate")
            for job in self.list_jobs(limit=100000):
                if job["input_ref"] in revisions and job["status"] in {"queued", "running"}:
                    self.finish_job(job["id"], "stale")
            self.invalidate_exports({it["id"] for it in affected})
            # 思考图谱路由与方案偏好案例：日记来源撤回时一律标为 source_stale 并撤除训练授权；
            # 若仅正文编辑生成新修订（preserve_unchanged=True），仅失效其正文证据已变更的案例。
            routing_rows = (
                self._conn.execute(
                    "SELECT case_id, evidence_json FROM thinking_routing_cases WHERE diary_id=? AND status != 'source_stale'",
                    (diary_id,),
                ).fetchall()
                if diary_id
                else (
                    self._conn.execute(
                        "SELECT case_id, evidence_json FROM thinking_routing_cases WHERE revision_id=? AND status != 'source_stale'",
                        (revision_id,),
                    ).fetchall()
                    if revision_id
                    else []
                )
            )
            if routing_rows:
                latest_body: str | None = None
                if preserve_unchanged and diary_id:
                    diary_row = self._conn.execute(
                        "SELECT latest_revision_id, content, withdrawn FROM diaries WHERE id=?",
                        (diary_id,),
                    ).fetchone()
                    if diary_row is not None and not diary_row["withdrawn"]:
                        if diary_row["latest_revision_id"]:
                            rev_row = self.get_revision(diary_row["latest_revision_id"])
                            latest_body = rev_row["raw_text"] if rev_row else str(diary_row["content"] or "")
                        else:
                            latest_body = str(diary_row["content"] or "")
                now_ts = _now()
                for rrow in routing_rows:
                    survives = False
                    if preserve_unchanged and latest_body is not None:
                        try:
                            ev_list = json.loads(rrow["evidence_json"] or "[]")
                        except (TypeError, ValueError):
                            ev_list = []
                        body_quotes = [
                            str(ev["quote"])
                            for ev in ev_list
                            if isinstance(ev, dict)
                            and ev.get("source_type") in (None, "diary_body")
                            and isinstance(ev.get("quote"), str)
                            and ev["quote"]
                        ]
                        survives = all(quote in latest_body for quote in body_quotes)
                    if not survives:
                        self._conn.execute(
                            """
                            UPDATE thinking_routing_cases
                            SET status = 'source_stale',
                                training_authorized = 0,
                                case_version = case_version + 1,
                                updated_at = ?
                            WHERE case_id = ?
                            """,
                            (now_ts, rrow["case_id"]),
                        )
        return count

    from .backup import TABLES as BACKUP_TABLES

    def full_backup(self) -> dict[str, Any]:
        from .backup import full_backup
        return full_backup(self)

    def restore_backup(self, backup: dict[str, Any]) -> dict[str, int]:
        from .backup import restore_backup
        return restore_backup(self, backup)

    def _purge_sync_history(self, *, diary_id, revisions, candidates, item_ids, question_ids,
                            case_ids) -> set[tuple[str, str]]:
        """purge 前圈定全部历史版本并清除同步侧正文副本。

        - 命中来源用登记时冻结的 ``sync_entity_sources``（不依赖会被业务 DELETE
          CASCADE 抹掉的外键），并按 `(source_type, source_id)` 递归到闭包：
          revision/run→case→answer 这类传递来源不能只算一轮，否则 cascade 删掉
          业务行后旧 answer 详情仍然可读；
        - 删除这些实体的**全部版本详情**、来源边、携带正文的旧变化日志（按完整
          事务组删除，不留可重放的伪完整组）与回执正文；
        - 保留永久墓碑/日期 generation/最小去重证明（它们没有正文）。
        """
        conn = self._conn
        owner = "pensieve"
        from .sync.details import (
            purge_preimages,
            queue_change_group_candidates,
            release_nested_ref_targets,
        )
        from .sync.receipts import purged_result

        targets: set[tuple[str, str]] = {("diary", diary_id)}
        for entity_type, ids in (
            ("revision", revisions),
            ("candidate", candidates),
            ("personal_item", item_ids),
            ("question", question_ids),
            ("judgment_case", case_ids),
        ):
            for entity_id in ids:
                if entity_id:
                    targets.add((entity_type, entity_id))
        # 类型化传递闭包：只沿登记时冻结的 (source_type, source_id) 边，避免
        # 跨领域同 ID 互相误清；一直迭代到不再有新实体命中。来源边用捕获入口的
        # 简写（case/item），实体自己的类型是 judgment_case/personal_item，所以
        # 每一跳都要按别名集合匹配，否则 typed answer/export 会在业务 CASCADE
        # 之后仍然 active 可读。
        pending = sorted(targets)
        while pending:
            source_type, source_id = pending.pop()
            variants = source_type_variants(source_type)
            marks = ",".join("?" * len(variants))
            for row in conn.execute(
                "SELECT DISTINCT entity_type, entity_id FROM sync_entity_sources"
                f" WHERE owner_id=? AND source_type IN ({marks}) AND source_id=?",
                (owner, *variants, source_id),
            ).fetchall():
                found = (row["entity_type"], row["entity_id"])
                if found not in targets:
                    targets.add(found)
                    pending.append(found)
        for entity_type, entity_id in sorted(targets):
            conn.execute(
                "DELETE FROM sync_entity_details WHERE owner_id=? AND entity_type=? AND entity_id=?",
                (owner, entity_type, entity_id),
            )
            # 该实体作为源发布的嵌套引用即将消失：失去最后引用的目标不会被
            # 它自己的日志/快照再唤醒，必须先登记进有界 GC 队列。
            release_nested_ref_targets(
                conn, owner_id=owner, entity_type=entity_type, entity_id=entity_id
            )
            # 迁移 9 的嵌套引用是派生的：purge 掉目标后，它作为源和被指向的行
            # 都不能留下（否则旧 ref 行会一直让无引用目标“看起来被引用”）。
            conn.execute(
                "DELETE FROM sync_detail_refs WHERE owner_id=? AND source_type=? AND source_id=?",
                (owner, entity_type, entity_id),
            )
            conn.execute(
                "DELETE FROM sync_detail_refs WHERE owner_id=? AND ref_type=? AND ref_id=?",
                (owner, entity_type, entity_id),
            )
            conn.execute(
                "DELETE FROM sync_snapshot_items WHERE snapshot_id IN"
                " (SELECT snapshot_id FROM sync_snapshots WHERE owner_id=?)"
                " AND entity_type=? AND entity_id=?",
                (owner, entity_type, entity_id),
            )
        for source_type, source_id in sorted(targets):
            variants = source_type_variants(source_type)
            marks = ",".join("?" * len(variants))
            conn.execute(
                "DELETE FROM sync_entity_sources"
                f" WHERE owner_id=? AND source_type IN ({marks}) AND source_id=?",
                (owner, *variants, source_id),
            )
        for entity_type, entity_id in sorted(targets):
            conn.execute(
                "DELETE FROM sync_entity_sources WHERE owner_id=? AND entity_type=? AND entity_id=?",
                (owner, entity_type, entity_id),
            )
            # 旧变化日志同样携带正文（draft 全文、typed answer 等）。删除整个
            # 事务组而不是只清一类行：group_size/seq 仍然自洽，且不会留下
            # “有墓碑无组”的可重放半组。删除后游标下限会推进，旧窗口明确失效。
            groups = [
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT group_id FROM sync_changes"
                    " WHERE owner_id=? AND entity_type=? AND entity_id=?",
                    (owner, entity_type, entity_id),
                ).fetchall()
            ]
            for group_id in groups:
                # 整组删除会同时带走其它实体（同组的草稿/候选等）的日志引用，
                # 失去引用的旧详情不能靠全表扫描发现：删除前登记 GC 候选。
                queue_change_group_candidates(conn, owner_id=owner, group_id=group_id)
                conn.execute(
                    "DELETE FROM sync_changes WHERE owner_id=? AND group_id=?",
                    (owner, group_id),
                )
            # purge 只清正文；合法回执保留完整去重结果，遗留证明不足时由 GET 拒绝。
            variants = source_type_variants(entity_type)
            marks = ",".join("?" * len(variants))
            for receipt in conn.execute(
                "SELECT * FROM sync_operation_receipts"
                f" WHERE owner_id=? AND entity_type IN ({marks}) AND entity_id=?",
                (owner, *variants, entity_id),
            ).fetchall():
                result = purged_result(receipt)
                conn.execute(
                    "UPDATE sync_operation_receipts SET state=?, result_json=?, updated_at=?"
                    " WHERE op_id=?",
                    (result.get("state", receipt["state"]), canonical_json(result),
                     _now(), receipt["op_id"]),
                )
        # 稀疏写前副本属于同一来源闭包：必须在本业务事务里物理清掉正文/墓碑行，
        # 否则旧快照仍可读出被清除的日记/草稿正文。先按真实键集登记详情 GC
        # 候选，再删行；owner 范围只看本空间，不碰其他来源。
        purge_preimages(conn, owner_id=owner, identities=sorted(targets))
        # 携带被清正文的快照整体失效（不含正文，只需重新建档）。
        conn.execute(
            "UPDATE sync_snapshots SET status='invalidated'"
            " WHERE owner_id=? AND status IN ('open','complete')",
            (owner,),
        )
        return targets

    def _purge_diary_extract_jobs(self, diary_id: str) -> None:
        """purge 时清空旧 extract 任务结果并终结；保留无正文请求身份供同键重放。

        调用方已持有 ``purge_source`` 的外层事务。保留 ``request``（日记 ID、版本、
        正文/请求哈希）才能让同一任务键在删除后仍得到稳定的 ``source_deleted``，
        而不是被误判为「同键不同意图」；``record_ids`` 与任何结果计数一并清除。
        """
        rows = self._conn.execute(
            "SELECT id, result_json FROM jobs WHERE kind='diary_extract' AND input_ref=?",
            (diary_id,),
        ).fetchall()
        now = _now()
        for row in rows:
            request = None
            try:
                stored = json.loads(row["result_json"]) if row["result_json"] else {}
            except (TypeError, ValueError):
                stored = {}
            if isinstance(stored, dict) and isinstance(stored.get("request"), dict):
                request = stored["request"]
            payload: dict[str, Any] = {
                "error": {"code": "source_deleted", "message": "日记已被删除，拆解结果未保存"}
            }
            if request is not None:
                payload["request"] = request
            self._conn.execute(
                "UPDATE jobs SET status='failed', error_code='source_deleted', error_detail=NULL,"
                " result_ref=NULL, result_json=?, lease_owner=NULL, lease_expires_at=NULL,"
                " next_attempt_at=NULL, finished_at=?, updated_at=? WHERE id=?",
                (
                    json.dumps(payload, ensure_ascii=False, allow_nan=False),
                    now,
                    now,
                    row["id"],
                ),
            )

    def get_diary_state(self, diary_id: str) -> dict[str, Any]:
        """读取日记的轻量心情/精力与归档状态（未设置时返回全 None）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT diary_id, mood, energy, archived_at, updated_at FROM diary_states WHERE diary_id=?",
                (diary_id,),
            ).fetchone()
        if not row:
            return {
                "diary_id": diary_id,
                "mood": None,
                "energy": None,
                "archived_at": None,
                "updated_at": None,
            }
        return {
            "diary_id": row["diary_id"],
            "mood": row["mood"],
            "energy": row["energy"],
            "archived_at": row["archived_at"],
            "updated_at": row["updated_at"],
        }

    def save_diary_state(
        self,
        diary_id: str,
        *,
        mood: str | None = None,
        energy: str | None = None,
        archived: bool | None = None,
        update_mood: bool = True,
        update_energy: bool = True,
        update_archived: bool = False,
    ) -> dict[str, Any]:
        """更新日记的轻量心情/精力/归档状态；三项均为空时清理行。"""
        updated_at = _now()
        with self.transaction():
            if not self.get_diary(diary_id):
                raise SchemaError("日记不存在")
            existing = self._conn.execute(
                "SELECT mood, energy, archived_at FROM diary_states WHERE diary_id=?",
                (diary_id,),
            ).fetchone()
            def _clean_state_tag(raw: Any) -> str | None:
                if not isinstance(raw, str):
                    return None
                cleaned = raw.replace("\0", "").strip()
                return cleaned[:40] if cleaned else None

            clean_mood = (
                _clean_state_tag(mood)
                if update_mood
                else (_clean_state_tag(existing["mood"]) if existing else None)
            )
            clean_energy = (
                _clean_state_tag(energy)
                if update_energy
                else (_clean_state_tag(existing["energy"]) if existing else None)
            )
            if update_archived:
                if archived:
                    next_archived_at = (
                        existing["archived_at"]
                        if existing and existing["archived_at"]
                        else updated_at
                    )
                else:
                    next_archived_at = None
            else:
                next_archived_at = existing["archived_at"] if existing else None

            if clean_mood is None and clean_energy is None and next_archived_at is None:
                self._conn.execute("DELETE FROM diary_states WHERE diary_id=?", (diary_id,))
                return {
                    "diary_id": diary_id,
                    "mood": None,
                    "energy": None,
                    "archived_at": None,
                    "updated_at": None,
                }
            self._conn.execute(
                """
                INSERT INTO diary_states(diary_id, mood, energy, archived_at, updated_at)
                VALUES (?,?,?,?,?)
                ON CONFLICT(diary_id) DO UPDATE SET
                    mood = excluded.mood,
                    energy = excluded.energy,
                    archived_at = excluded.archived_at,
                    updated_at = excluded.updated_at
                """,
                (diary_id, clean_mood, clean_energy, next_archived_at, updated_at),
            )
        return {
            "diary_id": diary_id,
            "mood": clean_mood,
            "energy": clean_energy,
            "archived_at": next_archived_at,
            "updated_at": updated_at,
        }

    def purge_source(self, diary_id: str, *, content_only: bool = False) -> int:
        """Remove content and every linked derivative, retaining only content-free audit IDs."""
        with self.transaction():
            diary = self.get_diary(diary_id) or {}
            diary_generation = current_date_generation(self._conn, "pensieve", diary.get("diary_date"))
            self._conn.execute("DELETE FROM records WHERE group_id=?", (f"dia-{diary.get('diary_date', '')}",))
            revisions = {r["id"] for r in self.list_revisions(diary_id)}
            candidates = {c["id"] for c in self.list_candidates() if c["revision_id"] in revisions}
            items = [i for i in self.list_dataset_items() if i["source"].get("diary_id") == diary_id or i["source"].get("revision_id") in revisions or i["id"] in candidates]
            item_ids = {i["id"] for i in items}
            answers = {i["source"].get("answer_id") for i in items}
            question_ids = {q["id"] for q in self.list_questions(status=None) if candidates.intersection(q["candidate_refs"]) or revisions.intersection(q["source_refs"])}
            for aid in answers:
                row = self._conn.execute("SELECT question_id FROM answers_v2 WHERE id=?", (aid,)).fetchone()
                if row:
                    question_ids.add(row[0])
            from .judgments.review import invalidate
            native_ids = {r[0] for r in self._conn.execute("SELECT case_id FROM judgment_case_versions WHERE run_id IN (SELECT p.id FROM processing_runs p JOIN diary_revisions r ON r.id=p.revision_id WHERE r.diary_id=?)", (diary_id,))}
            # 业务 CASCADE 之前就必须圈定全部受影响 case：生成 run 属于本日记，
            # 或在 judgment_dependencies 里以任一 kind 引用本日记修订（多来源
            # case 的 B 证据）。旧 v5/v6 恢复后首次 bootstrap 之前没有
            # sync_entity_sources 闭包可依赖，导出正文仍必须交给同一个真实失效器。
            affected_case_ids = set(native_ids)
            for rid in revisions:
                affected_case_ids |= {
                    row[0]
                    for row in self._conn.execute(
                        "SELECT DISTINCT case_id FROM judgment_dependencies WHERE revision_id=?",
                        (rid,),
                    ).fetchall()
                }
            for rid in revisions:
                self._conn.execute("DELETE FROM judgment_case_versions WHERE case_id IN (SELECT case_id FROM judgment_dependencies WHERE revision_id=?) OR case_id IN (SELECT case_id FROM judgment_case_versions WHERE run_id IN (SELECT id FROM processing_runs WHERE revision_id=?))", (rid, rid))
            # Snapshots can carry original personal text: invalidate and clear their bytes.
            # 返回值是本事务实际失效的个人导出 ID，只用于清理它们自己的写前副本。
            personal_export_ids = self.invalidate_exports(item_ids)
            for qid in question_ids:
                self._conn.execute("DELETE FROM answers_v2 WHERE question_id=?", (qid,))
                self._conn.execute("DELETE FROM questions_v2 WHERE id=?", (qid,))
            memory_ids: set[str] = set()
            for iid in item_ids:
                memory_ids.update(
                    str(r[0])
                    for r in self._conn.execute(
                        "SELECT memory_id FROM memory_index WHERE item_id=?", (iid,)
                    ).fetchall()
                    if r[0]
                )
                self._conn.execute("DELETE FROM memory_index WHERE item_id=?", (iid,))
                self._conn.execute("DELETE FROM memory_links WHERE item_id=?", (iid,))
                self._conn.execute("DELETE FROM dataset_items WHERE id=?", (iid,))
                self._conn.execute("DELETE FROM jobs WHERE input_ref=?", (iid,))
            from .memory.index.cascade import CascadeIndexer

            CascadeIndexer.purge_diary_in_tx(
                self._conn,
                diary_id=diary_id,
                revision_ids=revisions,
                item_ids=item_ids,
                memory_ids=memory_ids,
            )
            for rid in revisions:
                self._conn.execute("DELETE FROM model_calls WHERE run_id IN (SELECT id FROM processing_runs WHERE revision_id=?)", (rid,))
                self._conn.execute("DELETE FROM jobs WHERE run_id IN (SELECT id FROM processing_runs WHERE revision_id=?)", (rid,))
                self._conn.execute("DELETE FROM processing_runs WHERE revision_id=?", (rid,))
                self._conn.execute("DELETE FROM revision_segments WHERE revision_id=?", (rid,))
                self._conn.execute("DELETE FROM candidates WHERE revision_id=?", (rid,))
                self._conn.execute("DELETE FROM revision_spans WHERE revision_id=?", (rid,))
                self._conn.execute("DELETE FROM jobs WHERE input_ref=?", (rid,))
            # 旧 `/extract` 的键控任务以日记 ID 为 input_ref，不在上面的修订循环里。
            # 清除结果里的 record_ids（无正文）并把任务终结为 source_deleted：purge 后
            # 同键重放只能得到删除状态，迟到的模型结果也因租约被清空而不能复活记录。
            self._purge_diary_extract_jobs(diary_id)
            for row in self._conn.execute("SELECT id, detail_json FROM generation_runs").fetchall():
                detail = json.loads(row["detail_json"])
                if detail.get("revision_id") in revisions or detail.get("diary_id") == diary_id:
                    self._conn.execute("DELETE FROM generation_runs WHERE id=?", (row["id"],))
            # 删除与同步墓碑同事务：清掉正文后，客户端必须能从同步日志看到
            # delete/invalidate，而不是静默跳过被抹去的历史。
            # 组是外层事务的共享组：显式上下文不能另开 group_id，否则一次
            # 清除会变成多组（T13 事务收尾反例 3）。
            # 正文与业务关系先清，再登记同步变化/墓碑：否则 content_only 会把
            # 待删除的旧正文当成新详情再发布一次（T14 生产接线缺口）。
            self._conn.execute("DELETE FROM source_segments WHERE diary_id=?", (diary_id,))
            self._conn.execute("DELETE FROM diary_states WHERE diary_id=?", (diary_id,))
            thinking_keys = [diary_id]
            diary_date_val = diary.get("diary_date")
            if isinstance(diary_date_val, str) and diary_date_val:
                date_graph_id = f"diary-{diary_date_val}"
                if date_graph_id != diary_id:
                    thinking_keys.append(date_graph_id)
            placeholders = ",".join("?" for _ in thinking_keys)
            key_params = tuple(thinking_keys)
            self._conn.execute(
                f"DELETE FROM thinking_routing_cases WHERE diary_id IN ({placeholders})",
                key_params,
            )
            self._conn.execute(
                f"UPDATE thought_checkpoints SET parent_ckpt_id = NULL WHERE diary_id IN ({placeholders})",
                key_params,
            )
            self._conn.execute(
                f"DELETE FROM thought_checkpoints WHERE diary_id IN ({placeholders})",
                key_params,
            )
            self._conn.execute(
                f"DELETE FROM thinking_node_references WHERE diary_id IN ({placeholders})",
                key_params,
            )
            if content_only:
                self._conn.execute("UPDATE diaries SET content='', withdrawn=1 WHERE id=?", (diary_id,))
                self._conn.execute("UPDATE diary_revisions SET raw_text='' WHERE diary_id=?", (diary_id,))
                self._conn.execute(
                    "UPDATE diary_drafts SET body='', accepted_spans_json=NULL WHERE diary_id=?",
                    (diary_id,),
                )
            else:
                self._conn.execute("DELETE FROM diary_revisions WHERE diary_id=?", (diary_id,))
                self._conn.execute("DELETE FROM diary_drafts WHERE diary_id=?", (diary_id,))
                self._conn.execute("DELETE FROM diaries WHERE id=?", (diary_id,))
            # 同步侧正文副本：清当前/历史详情、来源边与相关快照副本，保留无正文墓碑。
            purged_targets = self._purge_sync_history(
                diary_id=diary_id,
                revisions=revisions,
                candidates=candidates,
                item_ids=item_ids,
                question_ids=question_ids,
                case_ids=affected_case_ids,
            )
            # affected_case_ids 覆盖“生成 run 属于本日记”与“依赖本日记修订”两类；
            # 后者在旧库首次 bootstrap 前没有同步来源边，也必须走同一个业务导出
            # 失效器，否则 files_json/preview_samples 会留下 B 的私密正文。
            matched_cases = {
                entity_id for entity_type, entity_id in purged_targets
                if entity_type == "judgment_case"
            }
            judgment_export_ids = invalidate(self, affected_case_ids | matched_cases)
            journal = shared_journal(self)
            # 旧日志组已按整组删除：本事务的组计数必须裁到真实存活行，不能把
            # 已删除的 seq 仍算进 group_size/published_seq。
            journal.prune_missing_changes()
            with self.transaction():
                for rid in revisions:
                    journal.record(entity_type="revision", entity_id=rid, lifecycle="invalidated",
                                   operation="delete")
                journal.record(entity_type="draft", entity_id=diary_id, lifecycle="deleted",
                               operation="delete", diary_date=diary.get("diary_date"),
                               diary_generation=diary_generation)
                for case_id in affected_case_ids:
                    journal.record(entity_type="judgment_case", entity_id=case_id, lifecycle="deleted",
                                   operation="delete")
                for cid in candidates:
                    journal.record(entity_type="candidate", entity_id=cid, lifecycle="deleted",
                                   operation="delete")
                for iid in item_ids:
                    journal.record(entity_type="personal_item", entity_id=iid, lifecycle="deleted",
                                   operation="delete")
                for qid in question_ids:
                    journal.record(entity_type="question", entity_id=qid, lifecycle="deleted",
                                   operation="delete")
                if content_only:
                    journal.record(
                        entity_type="diary", entity_id=diary_id, lifecycle="withdrawn",
                        projection={"entity_type": "diary", "diary_date": diary.get("diary_date"),
                                    "withdrawn": True, "content_removed": True},
                        diary_date=diary.get("diary_date"),
                        diary_generation=diary_generation,
                    )
                else:
                    journal.record(entity_type="diary", entity_id=diary_id, lifecycle="deleted",
                                   operation="delete", diary_date=diary.get("diary_date"),
                                   diary_generation=diary_generation)
                # 只经无正文来源边命中的实体（多来源案例/回答/题目/条目）也必须
                # 收到墓碑，不能因为业务行已被 CASCADE 删除就静默留在 active。
                handled = {("revision", rid) for rid in revisions}
                handled |= {("candidate", cid) for cid in candidates}
                handled |= {("personal_item", iid) for iid in item_ids}
                handled |= {("question", qid) for qid in question_ids}
                handled |= {("judgment_case", cid) for cid in affected_case_ids}
                handled |= {("diary", diary_id), ("draft", diary_id)}
                extra_lifecycle = {
                    "judgment_case": ("deleted", "delete"),
                    # 业务行已随 case CASCADE 删除：保留无正文失效 + 删除证明。
                    "judgment_answer": ("invalidated", "delete"),
                    "personal_item": ("deleted", "delete"),
                    "question": ("deleted", "delete"),
                    # 导出业务行仍在（只有 status 失效）：登记 invalidate，详情/清单
                    # 正文已在上面的 _purge_sync_history 清除。
                    "export_file": ("invalidated", "invalidate"),
                }
                for entity_type, entity_id in sorted(purged_targets - handled):
                    mapped = extra_lifecycle.get(entity_type)
                    if mapped is None:
                        continue
                    lifecycle, operation = mapped
                    journal.record(
                        entity_type=entity_type,
                        entity_id=entity_id,
                        lifecycle=lifecycle,
                        operation=operation,
                    )
                # 较早被失效的个人导出与判断导出已经在本事务里被失效器/业务入口
                # 登记过（部分在来源边删除前）。这里只用**这两个失效器本次实际
                # 命中的** export_file 身份清写前副本：不能用整个事务组登记过的
                # 身份（同一外层事务里较早的无关日记写入会被误删，root 独审
                # full/content_only 都复现），也不能用 purge 前后的集合差
                # （同一身份可能在 purge 前就被触达）。与 `_purge_sync_history`
                # 的闭包算法无关，不复制、不扩大父失效范围（§17）。
                from .sync.details import purge_preimages

                purge_preimages(
                    self._conn,
                    owner_id="pensieve",
                    identities=[
                        ("export_file", export_id)
                        for export_id in sorted(
                            set(personal_export_ids) | set(judgment_export_ids)
                        )
                    ],
                )
                # 完整组 floor：purge 后的旧游标/旧引用必须明确失效。
                self._conn.execute(
                    "UPDATE sync_metadata SET cursor_floor=MAX(cursor_floor,"
                    " COALESCE((SELECT MAX(seq) FROM sync_changes),0)) WHERE id=1"
                )
            return len(items)


def read_sync_metadata_row(database: Any) -> dict[str, Any] | None:
    """只读单行 sync_metadata 真实已提交水位，兼容仅提供 ``_lock``/``_conn`` 的最小测试替身。"""
    with database._lock:
        row = database._conn.execute(
            "SELECT contract_version, server_id, owner_id, epoch, published_seq"
            " FROM sync_metadata WHERE id=1"
        ).fetchone()
    return dict(row) if row is not None else None


def list_approved_dataset_item_summaries(
    database: Any,
    *,
    owner_id: str = DEFAULT_OWNER,
) -> list[dict[str, Any]]:
    """在当前读快照或锁内读取已沉淀条目的轻量摘要（kind / display_text / payload），避免插件层触碰 ``_conn``。"""
    with database._lock:
        rows = database._conn.execute(
            """
            SELECT kind, display_text, payload_json
            FROM dataset_items
            WHERE owner_id = ? AND status = 'approved'
            """,
            (owner_id,),
        ).fetchall()
    return [
        {
            "kind": r["kind"],
            "display_text": r["display_text"],
            "payload": json.loads(r["payload_json"] or "{}"),
        }
        for r in rows
    ]
