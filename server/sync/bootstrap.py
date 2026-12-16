"""T14 冷初始化 B1：隔离一致副本与同库 stage 分批构建。

内部入口 ``build_stage(db, scratch_dir)`` 构建 stage，回执的 ``ready`` 恒为 0；
``publish_stage(db, receipt)`` 有界追平 delta 后原子发布。两者均由调用者显式
调用，尚不接生产 ensure/submit/读入口等待。

边界（见 ``docs/plans/2026-10-19-t14-cold-bootstrap-spec.md`` §1–§4）：

- **一致副本**：用独立只读 SQLite 连接（``mode=ro``）显式 ``BEGIN`` 并先做一次
  真实 SELECT，把版本固定成一个读快照，再分步 ``backup`` 到 ``scratch_dir``。
  文件库在 WAL 下这个快照与真实写者并行，写者提交不会让复制从头重启；全过程
  不持有主库 ``Database`` 的 RLock，也不在主库上开长读事务。``progress`` 回调
  只做有界期限/取消检查——回调里写主库会被 SQLite 当成源被外部修改，让本次
  backup 从第一页重启。
- **先清残留**：拿到有效认领后，在开始复制前就分批清掉旧 ``sync_stage_*``
  残留，避免把上次中断的 runtime 数据再复制一遍；每批仍在同一事务里复核
  owner/epoch/token CAS，别人的认领不被清理。
- **复用基线逻辑**：只在**私有副本**上调用既有
  ``SyncRepository._ensure_private_read_model``；本模块不复制 A–E 的捕获/序列化/
  墓碑规则，也不改 repository 的生产路径。
- **只写 stage**：把副本的七张基线表按有界批次（200 行 / 512 KiB）导入主库
  同库异名的 ``sync_stage_*`` 表；active 七表、``sync_metadata`` 的
  ready/published_seq/cursor_floor、业务表/回执/任务全程零行写入。
- **进程隔离**：私有副本上的原子捕获 构建放在本次构建自己的
  子进程里跑（spawn+exec 启动，父进程不 fork 已打开的主库连接，等待期间也
  不持主 ``Database`` 的 RLock）。子进程只拿到本次 scratch 路径、认领的
  owner/epoch/token 与主库的真实路径/文件身份；它退出并关闭连接后父进程才
  重开副本，重新核表形状、owner/epoch、迁移版本与 H，然后分批导入。取消/
  期限/非零退出/启动失败都先有界终止并回收本次子进程，再按原错误码中止，
  不写 stage_ready。
- **可丢弃副本策略**（Spec §16）：只有本 worker 独占、可重建的副本连接允许
  ``synchronous=OFF``（journal 仍 WAL，设置后读回 0），并须在结果里确认；
  主库、原始只读输入和父连接仍 WAL/FULL(2)，不经过 ``Database`` 加全局开关。
  副本路径在打开前就与主库真实身份比对（同路径/``..``/符号/硬链接/错 token
  一律拒绝），拒绝不打开、不迁移、不写主库。
- **一次性缓存与归属**：每次构建都重新复制。副本路径通过主库身份围栏后，先
  确认整个固定文件族（副本、三个 sidecar、归属记录）都没有被占用，再用
  ``O_EXCL`` 排他写下极小的归属记录 ``cold-bootstrap-<token>.db.owner``
  （内容只含本库主库的真实路径/文件身份与本次 token），然后才创建副本。任何
  未归属的族内占用都直接拒绝：既不覆盖预存记录，也不删它的 sidecar。清理只
  承认这份记录：目录里别的数据库的有效副本、恰好叫缓存名的真实数据库、没有
  记录或记录编码/格式未知的文件都不删；主库文件族（含符号/硬链接别名）在
  任何错误与 ``finally`` 路径上都不可删。拒绝路径不等于取得清理所有权。
  失败/取消/kill/IO 错误都不复用、不导入半成品。
- **有界清理**：残留清理逐候选复核已有 deadline/cancel，错误或取消后不继续
  无界扫描。
- **认领**：既有 runtime 键 ``sync_runtime_state['cold_bootstrap']`` 承载
  token/owner/epoch/H/lease/phase；每一批落 stage 都在**同一事务**里用旧值的
  真实 CAS 续租并复核主库 owner/epoch，所以竞争者、过期接管与 token 丢失都
  不会与另一次构建混写。不枚举 PID，也不启用后台线程/常驻服务。
- **失败**：active 提交图像不变；关闭全部连接、删除本次 scratch 与 sidecar，
  只释放自己的 token。stage 残留留给下一个持有效认领的构建开头分批清理。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .repository import SyncProtocolError, SyncRepository
from .schema import READ_MODEL_VERSION, canonical_json

logger = logging.getLogger(__name__)

__all__ = [
    "BATCH_BYTES",
    "BATCH_ROWS",
    "CLAIM_KEY",
    "ColdBuildError",
    "STAGE_SUFFIXES",
    "STAGE_TABLES",
    "build_stage",
    "publish_stage",
]

# 既有 runtime 状态键：认领/阶段/H/lease/计数都放在这里，恢复时随运行时表清空。
CLAIM_KEY = "cold_bootstrap"

# 私有副本的文件名前缀与归属记录后缀：只有带本库归属记录的文件才允许清理。
CACHE_PREFIX = "cold-bootstrap-"
OWNER_RECORD_SUFFIX = ".owner"

# (列顺序, 主键顺序) 与同源 active 表逐字相同；迁移 16 建表，``_verify_stage_shape``
# 在构建时再与副本的同源表做一次核对。
_STAGE_LAYOUT: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "entity_registry": (
        (
            "owner_id",
            "entity_type",
            "entity_id",
            "entity_version",
            "lifecycle",
            "diary_date",
            "diary_generation",
            "committed_seq",
            "created_at",
            "updated_at",
            "tombstone_json",
        ),
        ("owner_id", "entity_type", "entity_id"),
    ),
    "projection": (
        (
            "owner_id",
            "entity_type",
            "entity_id",
            "entity_version",
            "lifecycle",
            "projection_json",
            "projection_hash",
            "committed_seq",
            "updated_at",
        ),
        ("owner_id", "entity_type", "entity_id"),
    ),
    "entity_details": (
        (
            "owner_id",
            "entity_type",
            "entity_id",
            "entity_version",
            "lifecycle",
            "detail_json",
            "detail_bytes",
            "detail_hash",
            "captured_at",
        ),
        ("owner_id", "entity_type", "entity_id", "entity_version"),
    ),
    "entity_sources": (
        (
            "owner_id",
            "entity_type",
            "entity_id",
            "entity_version",
            "source_type",
            "source_id",
        ),
        ("owner_id", "entity_type", "entity_id", "entity_version", "source_type", "source_id"),
    ),
    "detail_refs": (
        (
            "owner_id",
            "source_type",
            "source_id",
            "source_version",
            "ref_type",
            "ref_id",
            "ref_version",
            "created_at",
        ),
        ("owner_id", "source_type", "source_id", "source_version", "ref_type", "ref_id", "ref_version"),
    ),
    "detail_expectations": (
        ("owner_id", "entity_type", "entity_id", "entity_version", "detail_bytes"),
        ("owner_id", "entity_type", "entity_id"),
    ),
    "date_generations": (
        ("owner_id", "diary_date", "generation", "entity_id", "updated_at"),
        ("owner_id", "diary_date"),
    ),
}

STAGE_SUFFIXES: tuple[str, ...] = tuple(_STAGE_LAYOUT)
STAGE_TABLES: tuple[str, ...] = tuple(f"sync_stage_{suffix}" for suffix in STAGE_SUFFIXES)

# 复用既有预算惯例：正常批 200 行 / 512 KiB；单条超限不拆行、不截断，独占一批。
BATCH_ROWS = 200
BATCH_BYTES = 512 * 1024
# 清理残留 stage 也分批提交，单批行数同样有界。
CLEAN_BATCH_ROWS = 200
BACKGROUND_WORK_SECONDS = 0.050
BACKGROUND_YIELD_SECONDS = 0.110
# 分步 backup 的单步页数：小步让真实写者能在步间提交，也让期限/取消检查足够密。
COPY_STEP_PAGES = 64
# 冷轮预算沿用 ≤300s；lease 在预算之外再加余量，覆盖复制阶段的整段耗时。
DEFAULT_BUDGET_SECONDS = 300.0
LEASE_MARGIN_SECONDS = 30.0

# 读模型构建交给本次构建自己的子进程：父进程只等它，不继承主库连接/锁。
WORKER_PATH = Path(__file__).with_name("_bootstrap_worker.py")
WORKER_POLL_SECONDS = 0.05
TERMINATE_GRACE_SECONDS = 5.0
KILL_GRACE_SECONDS = 5.0
WORKER_STDERR_TAIL_CHARS = 2000
# 子进程允许回传的结构化错误码；其余一律归到 cold_build_failed。
_CHILD_ERROR_CODES = frozenset(
    {
        "cold_build_failed",
        "cold_build_superseded",
        "cold_build_cancelled",
        "cold_build_deadline",
    }
)
# 子进程环境只保留运行解释器所需，不传宿主的数据路径/密钥等变量。
_WORKER_ENV_KEYS = frozenset(
    {
        "PATH",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "SYSTEMROOT",
        "TEMP",
        "TMP",
        "TMPDIR",
    }
)
# 仅供测试向子进程注入有界慢/故障工作负载；正式构建恒为空，也不进回执。
_WORKER_TEST_ARGS: tuple[str, ...] = ()


class ColdBuildError(RuntimeError):
    """冷基线构建的结构化失败；``code`` 标明拒绝/中止原因。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def build_stage(
    db,
    scratch_dir,
    *,
    budget_seconds: float = DEFAULT_BUDGET_SECONDS,
    cancel: Any = None,
) -> dict:
    """在私有一致副本上完成基线，并把七张表分批导入主库 stage 表。

    返回最小构建回执（``ready`` 恒为 0）：token/epoch/owner/high_water/计数/
    批数/最大写区。``cancel`` 是可选的有界取消信号（实现 ``is_set()``），
    期限与取消都只产生“active 不变、清理 scratch、释放自己的 token”的中止。
    """
    return _Build(
        db, scratch_dir, budget_seconds=budget_seconds, cancel=cancel
    ).run()


def publish_stage(db, receipt: dict, *, budget_seconds=DEFAULT_BUDGET_SECONDS, cancel=None):
    """追平已构建的 stage；只有水位闭合后的短事务才能使其成为正式基线。"""
    return _Publish(db, receipt, budget_seconds=budget_seconds, cancel=cancel).run()


def _ensure_published(db, *, budget_seconds=DEFAULT_BUDGET_SECONDS, cancel=None):
    """公开冷读共用一个期限；等待期间不占用主 Database 的锁。"""
    deadline = time.monotonic() + max(0.0, float(budget_seconds))
    repo = SyncRepository(db)
    subject = None
    discard_token = None
    try:
        while True:
            with db._lock:
                if getattr(db, "_transaction_depth", 0) or db._conn.in_transaction:
                    existing = repo._select_metadata()
                    if (existing is None
                            or int(existing["read_model_version"] or 0) < READ_MODEL_VERSION):
                        raise ColdBuildError("cold_build_unavailable", "事务/保存点内不能构建读模型")
                state = repo.read_state()
                identity = (state["owner_id"], state["epoch"])
                if subject is not None and identity != subject:
                    raise ColdBuildError("cold_build_superseded", "等待期间主体或 epoch 已变化")
                subject = identity
                if state["ready"]:
                    return state
                if cancel is not None and cancel.is_set():
                    raise ColdBuildError("cold_build_cancelled", "等待读模型已取消")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ColdBuildError("cold_build_deadline", "等待读模型超出预算")
                path = db._conn.execute("PRAGMA database_list").fetchone()[2]
                if not path:
                    raise ColdBuildError("cold_build_unavailable", "冷构建需要独立数据库文件")
                _, claim = _read_claim(db._conn)
                busy = _lease_is_live(claim)
                receipt = None
                if (claim is not None and not busy
                        and claim.get("phase") in {"stage_ready", "publish"}
                        and claim.get("owner") == identity[0]
                        and claim.get("epoch") == identity[1]
                        and isinstance(claim.get("token"), str) and claim["token"]
                        and claim["token"] != discard_token
                        and type(claim.get("high_water")) is int
                        and claim["high_water"] >= state["cursor_floor"]):
                    receipt = {key: claim[key] for key in ("token", "owner", "epoch", "high_water")}
            if busy:
                delay = min(.05, remaining)
                if cancel is None:
                    time.sleep(delay)
                else:
                    cancel.wait(delay)
                continue
            try:
                if receipt is None:
                    build_stage(db, Path(path + ".sync-bootstrap"),
                                budget_seconds=max(0.0, deadline - time.monotonic()), cancel=cancel)
                else:
                    publish_stage(db, receipt,
                                  budget_seconds=max(0.0, deadline - time.monotonic()), cancel=cancel)
            except ColdBuildError as error:
                if error.code in {"cold_build_busy", "cold_build_conflict"}:
                    continue
                if error.code == "cold_build_superseded":
                    # 被裁剪的 stage 不能反复续用；下一轮重新取得认领并构建。
                    discard_token = receipt["token"] if receipt else None
                    continue
                raise
    except ColdBuildError as error:
        raise SyncProtocolError("internal_error", "读模型暂不可用，请稍后重试",
                                retryable=True) from error


class _TailChanged(Exception):
    """拿到最终写锁前又有提交；回滚并继续在有界批次中处理数据。"""


class _Publish:
    def __init__(self, db, receipt, *, budget_seconds, cancel):
        if (
            not isinstance(receipt, dict)
            or any(not isinstance(receipt.get(k), str) or not receipt[k]
                   for k in ("token", "owner", "epoch"))
            or type(receipt.get("high_water")) is not int
            or receipt["high_water"] < 0
        ):
            raise ColdBuildError("cold_build_failed", "无效的 stage 构建回执")
        self._db, self._receipt, self._cancel = db, dict(receipt), cancel
        self._deadline = time.monotonic() + max(0.0, float(budget_seconds))
        self._high = receipt["high_water"]
        self._watermark = self._high
        self._claim_raw = self._claim = None
        self._final_claim_raw = None
        self._batches = self._tail_retries = 0
        self._max_write_ms = 0.0
        self._background_yield_at: float | None = None

    def run(self):
        with self._db._lock:
            if getattr(self._db, "_transaction_depth", 0) or self._db._conn.in_transaction:
                raise ColdBuildError("cold_build_unavailable", "禁止在事务/保存点内发布基线")
            self._check_deadline()
            state = SyncRepository(self._db).read_state()
            if any(state[k] != self._receipt[r] for k, r in (("owner_id", "owner"), ("epoch", "epoch"))):
                raise ColdBuildError("cold_build_superseded", "构建回执的主体或 epoch 已失效")
            if state["ready"]:
                return state
        try:
            self._acquire()
            while True:
                self._catch_up()
                if self._finish():
                    state = SyncRepository(self._db).read_state()
                    return dict(state, publish_batches=self._batches,
                                publish_tail_retries=self._tail_retries,
                                publish_max_write_ms=round(self._max_write_ms, 3))
        finally:
            self._release_lease()

    def _check_deadline(self):
        if self._cancel is not None and self._cancel.is_set():
            raise ColdBuildError("cold_build_cancelled", "基线发布已取消")
        if time.monotonic() > self._deadline:
            raise ColdBuildError("cold_build_deadline", "基线发布超出预算")

    def _lease_until(self):
        return time.time() + max(0.0, self._deadline - time.monotonic()) + LEASE_MARGIN_SECONDS

    def _assert_subject(self):
        row = self._db._conn.execute("SELECT * FROM sync_metadata WHERE id=1").fetchone()
        if (row is None or row["owner_id"] != self._receipt["owner"]
                or row["epoch"] != self._receipt["epoch"]
                or int(row["read_model_version"] or 0) >= READ_MODEL_VERSION):
            raise ColdBuildError("cold_build_superseded", "基线发布期间主体/epoch/ready 已变化")
        if int(row["cursor_floor"] or 0) > self._high:
            raise ColdBuildError("cold_build_superseded", "冻结后的日志或私密正文已裁剪，须重建 stage")

    def _acquire(self):
        with self._db.transaction():
            # 先取 SQLite 写锁，避免读快照升级时与另一连接的 writer 冲突。
            self._db._conn.execute("UPDATE sync_metadata SET updated_at=updated_at WHERE id=1")
            raw, claim = _read_claim(self._db._conn)
            if (claim is None or any(claim.get(k) != self._receipt[k]
                                     for k in ("token", "owner", "epoch", "high_water"))):
                raise ColdBuildError("cold_build_conflict", "stage 已被其他构建接管")
            if claim.get("phase") != "stage_ready":
                if claim.get("phase") != "publish" or _lease_is_live(claim):
                    raise ColdBuildError("cold_build_busy", "stage 尚不可发布或已有发布者")
            watermark = claim.get("applied_watermark", self._high)
            if type(watermark) is not int or watermark < self._high:
                raise ColdBuildError("cold_build_failed", "stage 的追平水位无效")
            pending = dict(claim, applied_watermark=watermark)
            raw, claim = _renew_claim(self._db, raw, pending, phase="publish",
                                      lease_until=self._lease_until())
            self._assert_subject()
        self._claim_raw, self._claim, self._watermark = raw, claim, watermark

    @contextmanager
    def _write_batch(self):
        self._check_deadline()
        started = time.monotonic()
        try:
            with self._db.transaction():
                raw, record = _renew_claim(self._db, self._claim_raw, self._claim,
                                           phase="publish", lease_until=self._lease_until())
                self._assert_subject()
                pending = dict(record)
                yield self._db._conn, pending
                self._check_deadline()
                if pending != record:
                    raw, record = _renew_claim(self._db, raw, pending, phase="publish",
                                               lease_until=self._lease_until())
            self._claim_raw, self._claim = raw, record
            self._watermark = record["applied_watermark"]
            self._batches += 1
        finally:
            self._max_write_ms = max(self._max_write_ms, (time.monotonic() - started) * 1000)
        _yield_to_writers(self)

    def _target_high(self, conn):
        high = int(conn.execute("SELECT COALESCE(MAX(seq),0) FROM sync_changes").fetchone()[0])
        published = int(conn.execute("SELECT published_seq FROM sync_metadata WHERE id=1").fetchone()[0])
        if high < self._watermark or published > high:
            raise ColdBuildError("cold_build_superseded", "追平所需的日志水位已被裁剪")
        return high

    @staticmethod
    def _rows(cursor):
        rows, size = [], 0
        try:
            for row in cursor:
                weight = _row_bytes(row)
                if rows and size + weight > BATCH_BYTES:
                    break
                rows.append(tuple(row))
                size += weight
                if len(rows) >= BATCH_ROWS:
                    break
        finally:
            cursor.close()
        return rows

    def _catch_up(self):
        while True:
            with self._write_batch() as (conn, pending):
                target = self._target_high(conn)
                cursor = conn.execute(
                    "SELECT * FROM sync_changes WHERE owner_id=? AND seq>? AND seq<=?"
                    " ORDER BY seq LIMIT ?",
                    (self._receipt["owner"], self._watermark, target, BATCH_ROWS),
                )
                columns = tuple(d[0] for d in cursor.description)
                rows = self._rows(cursor)
                if not rows:
                    pending["applied_watermark"] = target  # 其他 owner 的 seq 间隙合法。
            if not rows:
                return
            for values in rows:
                self._apply_event(dict(zip(columns, values)))

    def _delete_rows(self, suffix, key, version=None):
        fields = ("owner_id", "source_type", "source_id") if suffix == "detail_refs" else (
            "owner_id", "entity_type", "entity_id"
        )
        where = " AND ".join(f'"{f}"=?' for f in fields)
        args = key
        if version is not None:
            field = "source_version" if suffix == "detail_refs" else "entity_version"
            where += f' AND "{field}"=?'
            args += (version,)
        while True:
            # 只有本认领的发布者写stage；空检查不写水位，后续写批仍核CAS。
            with self._db._lock:
                if self._db._conn.execute(
                    f'SELECT 1 FROM "sync_stage_{suffix}" WHERE {where} LIMIT 1', args,
                ).fetchone() is None:
                    return
            with self._write_batch() as (conn, _):
                deleted = conn.execute(
                    f'DELETE FROM "sync_stage_{suffix}" WHERE rowid IN'
                    f' (SELECT rowid FROM "sync_stage_{suffix}" WHERE {where} LIMIT ?)',
                    (*args, CLEAN_BATCH_ROWS),
                ).rowcount
            if deleted < CLEAN_BATCH_ROWS:
                return

    def _copy_version(self, suffix, key, version):
        columns, primary = _STAGE_LAYOUT[suffix]
        fields = ("owner_id", "source_type", "source_id", "source_version") if suffix == "detail_refs" else (
            "owner_id", "entity_type", "entity_id", "entity_version"
        )
        where = " AND ".join(f'"{f}"=?' for f in fields)
        names = ",".join(f'"{f}"' for f in columns)
        order = ",".join(f'"{f}"' for f in primary)
        placeholders = ",".join("?" for _ in columns)
        last = None
        while True:
            after = f" AND ({order})>({','.join('?' for _ in primary)})" if last else ""
            args = (*key, version, *(last or ()), BATCH_ROWS)
            # 非空时仍在原写批内重新读固定版本，保留并发/裁剪校验与批预算。
            with self._db._lock:
                if self._db._conn.execute(
                    f'SELECT 1 FROM "sync_{suffix}" WHERE {where}{after} LIMIT 1', args[:-1],
                ).fetchone() is None:
                    return
            with self._write_batch() as (conn, _):
                rows = self._rows(conn.execute(
                    f'SELECT {names} FROM "sync_{suffix}" WHERE {where}{after}'
                    f' ORDER BY {order} LIMIT ?', args,
                ))
                if rows:
                    conn.executemany(
                        f'INSERT OR REPLACE INTO "sync_stage_{suffix}" ({names})'
                        f' VALUES ({placeholders})', rows,
                    )
            if not rows:
                return
            last = tuple(rows[-1][columns.index(k)] for k in primary)

    def _apply_event(self, event):
        from .details import PRIVATE_INVALIDATED_TYPES

        key = (event["owner_id"], event["entity_type"], event["entity_id"])
        version = int(event["entity_version"])
        private = event["operation"] == "delete" or (
            event["lifecycle"] == "invalidated" and event["entity_type"] in PRIVATE_INVALIDATED_TYPES
        )
        for suffix in ("entity_details", "entity_sources", "detail_refs"):
            self._delete_rows(suffix, key, None if private else version)
            if not private:
                self._copy_version(suffix, key, version)
        with self._write_batch() as (conn, pending):
            current = conn.execute(
                "SELECT * FROM sync_entity_registry WHERE owner_id=? AND entity_type=? AND entity_id=?", key
            ).fetchone()
            if current is None or int(current["entity_version"]) < version:
                raise ColdBuildError("cold_build_superseded", "delta 的实体登记缺失或版本倒退")
            old = conn.execute(
                "SELECT diary_date FROM sync_stage_entity_registry"
                " WHERE owner_id=? AND entity_type=? AND entity_id=?", key
            ).fetchone()
            dates = {current["diary_date"], old[0] if old else None} - {None}
            registry = dict(current)
            registry.update(entity_version=version, lifecycle=event["lifecycle"],
                            committed_seq=event["seq"], updated_at=event["committed_at"],
                            tombstone_json=event["tombstone_json"])
            columns = _STAGE_LAYOUT["entity_registry"][0]
            conn.execute(
                f"INSERT OR REPLACE INTO sync_stage_entity_registry VALUES ({','.join('?' for _ in columns)})",
                tuple(registry[c] for c in columns),
            )
            conn.execute("DELETE FROM sync_stage_projection WHERE owner_id=? AND entity_type=? AND entity_id=?", key)
            conn.execute("DELETE FROM sync_stage_detail_expectations WHERE owner_id=? AND entity_type=? AND entity_id=?", key)
            if event["operation"] != "delete" and (
                event["projection_json"] is not None or event["projection_hash"] is not None
            ):
                conn.execute("INSERT INTO sync_stage_projection VALUES (?,?,?,?,?,?,?,?,?)", (
                    *key, version, event["lifecycle"], event["projection_json"],
                    event["projection_hash"], event["seq"], event["committed_at"],
                ))
                detail = conn.execute(
                    "SELECT detail_bytes,detail_hash FROM sync_entity_details"
                    " WHERE owner_id=? AND entity_type=? AND entity_id=? AND entity_version=?",
                    (*key, version),
                ).fetchone()
                copied = conn.execute(
                    "SELECT detail_bytes,detail_hash FROM sync_stage_entity_details"
                    " WHERE owner_id=? AND entity_type=? AND entity_id=? AND entity_version=?",
                    (*key, version),
                ).fetchone()
                expected = conn.execute(
                    "SELECT entity_version,detail_bytes FROM sync_detail_expectations"
                    " WHERE owner_id=? AND entity_type=? AND entity_id=?", key,
                ).fetchone()
                if ((tuple(detail) if detail else None) != (tuple(copied) if copied else None)
                        or (expected is not None and int(expected[0]) == version
                            and int(expected[1]) > 0
                            and (detail is None or int(detail[0]) != int(expected[1])))):
                    raise ColdBuildError("cold_build_failed", "delta 的固定版本详情缺失或复制后变化")
                conn.execute("INSERT INTO sync_stage_detail_expectations VALUES (?,?,?,?,?)",
                             (*key, version, int(detail[0]) if detail else 0))
            for date in dates:
                conn.execute(
                    "INSERT OR REPLACE INTO sync_stage_date_generations"
                    " SELECT * FROM sync_date_generations WHERE owner_id=? AND diary_date=?",
                    (key[0], date),
                )
            pending["applied_watermark"] = int(event["seq"])

    def _finish(self):
        self._check_deadline()
        started = time.monotonic()
        try:
            with self._db.transaction():
                raw, _ = _renew_claim(self._db, self._claim_raw, self._claim,
                                     phase="publish", lease_until=self._lease_until())
                self._assert_subject()
                high = self._target_high(self._db._conn)
                if high != self._watermark:
                    raise _TailChanged()
                # 最终写区只做 DDL/metadata；新 delta 始终退回有界数据批次处理。
                for suffix in STAGE_SUFFIXES:
                    _rename_table(self._db._conn, f"sync_{suffix}", f"sync_publish_{suffix}")
                    _rename_table(self._db._conn, f"sync_stage_{suffix}", f"sync_{suffix}")
                    _rename_table(self._db._conn, f"sync_publish_{suffix}", f"sync_stage_{suffix}")
                self._final_claim_raw = raw
                self._check_deadline()
                self._finalize(high)
            self._claim_raw = self._claim = None
            return True
        except _TailChanged:
            self._tail_retries += 1
            return False
        finally:
            self._final_claim_raw = None
            self._max_write_ms = max(self._max_write_ms, (time.monotonic() - started) * 1000)

    def _finalize(self, high):
        conn = self._db._conn
        now = _now_iso()
        changed = conn.execute(
            "UPDATE sync_metadata SET read_model_version=?,published_seq=MAX(published_seq,?),"
            " cursor_floor=MAX(cursor_floor,?),ready_at=?,updated_at=?"
            " WHERE id=1 AND owner_id=? AND epoch=? AND read_model_version<?",
            (READ_MODEL_VERSION, high, high, now, now, self._receipt["owner"],
             self._receipt["epoch"], READ_MODEL_VERSION),
        ).rowcount
        released = conn.execute("DELETE FROM sync_runtime_state WHERE key=? AND value=?",
                                (CLAIM_KEY, self._final_claim_raw)).rowcount
        if changed != 1 or released != 1:
            raise ColdBuildError("cold_build_conflict", "最终基线发布 CAS 失败")

    def _release_lease(self):
        if self._claim_raw is not None:
            try:
                with self._db.transaction():
                    _renew_claim(self._db, self._claim_raw, self._claim,
                                 phase="stage_ready", lease_until=None)
            except Exception:  # 清理不能覆盖原错误，也不能改其他 token 的认领。
                logger.exception("释放发布租约失败；认领须在原期限后重新取得")


def _yield_to_writers(owner):
    # 连续短事务也可能饿住另一连接；让出时间仍计入原冷构建期限。
    owner._check_deadline()
    now = time.monotonic()
    if owner._background_yield_at is None:
        owner._background_yield_at = now + BACKGROUND_WORK_SECONDS
        return
    if now < owner._background_yield_at:
        return
    until = now + BACKGROUND_YIELD_SECONDS
    while True:
        owner._check_deadline()
        now = time.monotonic()
        remaining = min(until - now, owner._deadline - now)
        if remaining <= 0:
            break
        time.sleep(min(.05, remaining))
    owner._check_deadline()
    owner._background_yield_at = time.monotonic() + BACKGROUND_WORK_SECONDS


def _rename_table(conn, source, target):
    # 名字只由内部固定的 STAGE_SUFFIXES 构造，不接收请求参数。
    conn.execute(f'ALTER TABLE "{source}" RENAME TO "{target}"')


# —— 认领：既有 runtime 键上的真实 CAS ————————————————————————————————


def _read_claim(conn) -> tuple[str | None, dict | None]:
    row = conn.execute(
        "SELECT value FROM sync_runtime_state WHERE key=?", (CLAIM_KEY,)
    ).fetchone()
    if row is None:
        return None, None
    raw = row[0]
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        return raw, None
    if not isinstance(record, dict):
        return raw, None
    return raw, record


def _lease_is_live(record: dict | None) -> bool:
    if record is None:
        return False
    lease_until = record.get("lease_until")
    if not isinstance(lease_until, (int, float)):
        return False
    return float(lease_until) > time.time()


def _take_claim(
    db, *, owner_id: str, epoch: str, lease_until: float
) -> tuple[str, dict, str]:
    """写入本次构建的认领；有效租约存在时明确忙，过期接管必须以旧值为 CAS。"""
    token = uuid.uuid4().hex
    stamp = _now_iso()
    record = {
        "token": token,
        "owner": owner_id,
        "epoch": epoch,
        "high_water": 0,
        "phase": "claim",
        "lease_until": float(lease_until),
        "claimed_at": stamp,
        "updated_at": stamp,
    }
    value = canonical_json(record)
    with db.transaction():
        # 与 operations 的写准入一致：SAVEPOINT 本身不持 SQLite 写锁。
        db._conn.execute("UPDATE sync_metadata SET updated_at=updated_at WHERE id=1")
        raw, existing = _read_claim(db._conn)
        if _lease_is_live(existing):
            raise ColdBuildError(
                "cold_build_busy", "另一个冷初始化构建仍持有有效认领，不能同时写 stage"
            )
        if raw is None:
            cursor = db._conn.execute(
                "INSERT INTO sync_runtime_state(key, value, updated_at) VALUES (?,?,?)"
                " ON CONFLICT(key) DO NOTHING",
                (CLAIM_KEY, value, stamp),
            )
        else:
            # 过期接管（或释放后的再认领）必须在读到的旧值上做 CAS，不能盲写。
            cursor = db._conn.execute(
                "UPDATE sync_runtime_state SET value=?, updated_at=?"
                " WHERE key=? AND value=?",
                (value, stamp, CLAIM_KEY, raw),
            )
        if cursor.rowcount != 1:
            raise ColdBuildError(
                "cold_build_busy", "冷初始化认领已被其他构建抢先，本次不写 stage"
            )
    return token, record, value


def _renew_claim(
    db,
    claim_raw: str,
    record: dict,
    *,
    phase: str,
    lease_until: float | None = None,
    high_water: int | None = None,
) -> tuple[str, dict]:
    """在同一事务内续租/推进阶段；旧值 CAS 失败即认领已丢失或被接管。

    ``lease_until`` 为 ``None`` 表示本构建结束、不再占用租约（记录保留给 B2
    发布使用），此时其它构建可以合法接管并清理 stage。
    """
    updated = dict(record)
    updated["phase"] = phase
    updated["updated_at"] = _now_iso()
    if high_water is not None:
        updated["high_water"] = int(high_water)
    updated["lease_until"] = None if lease_until is None else float(lease_until)
    value = canonical_json(updated)
    cursor = db._conn.execute(
        "UPDATE sync_runtime_state SET value=?, updated_at=? WHERE key=? AND value=?",
        (value, updated["updated_at"], CLAIM_KEY, claim_raw),
    )
    if cursor.rowcount != 1:
        raise ColdBuildError(
            "cold_build_conflict", "冷初始化认领已丢失或被接管，放弃本批 stage 写入"
        )
    return value, updated


def _release_claim(db, claim_raw: str) -> None:
    """只删除仍然等于自己旧值的认领；绝不删除别人的 token。"""
    with db.transaction():
        db._conn.execute(
            "DELETE FROM sync_runtime_state WHERE key=? AND value=?",
            (CLAIM_KEY, claim_raw),
        )


# —— 构建 ————————————————————————————————————————————————————————


class _Build:
    def __init__(self, db, scratch_dir, *, budget_seconds: float, cancel: Any):
        self._db = db
        self._scratch_dir = Path(scratch_dir)
        self._budget_seconds = max(0.0, float(budget_seconds))
        self._deadline = time.monotonic() + self._budget_seconds
        self._cancel = cancel
        self._token: str | None = None
        self._claim: dict | None = None
        self._claim_raw: str | None = None
        self._copy_db = None
        self._scratch_path: Path | None = None
        self._main_identity: str | None = None
        self._copy_version: int | None = None
        self._counts: dict[str, int] = {}
        self._batches = 0
        self._max_write_ms = 0.0
        self._background_yield_at: float | None = None
        self._keep_claim = False

    # —— 主流程 ————————————————————————————————————————————————

    def run(self) -> dict:
        self._refuse_nested_write()
        # 惰性身份行可能尚未生成；只允许补这一行，不碰 ready/seq/floor。
        meta = SyncRepository(self._db).metadata()
        owner_id = str(meta["owner_id"])
        epoch = str(meta["epoch"])
        try:
            self._token, self._claim, self._claim_raw = _take_claim(
                self._db,
                owner_id=owner_id,
                epoch=epoch,
                lease_until=self._lease_until(),
            )
            self._check_deadline()
            self._scratch_dir.mkdir(parents=True, exist_ok=True)
            # 只做绝对化，不用 resolve()：后者会跟随末尾符号链接，清理时就会
            # unlink 到它指向的主库。路径别名由下面的真实身份围栏拒绝。
            self._scratch_path = Path(
                os.path.abspath(
                    self._scratch_dir / f"cold-bootstrap-{self._token}.db"
                )
            )
            # 在打开/写入副本之前拒绝主库混入：不靠文件名或 owner/epoch 猜测。
            self._main_identity = self._guard_private_scratch()
            # 先核 stage 形状（缺迁移 16 时在清理任何行之前失败，也不白做复制），
            # 再按有效认领清残留与上次的半成品，最后才复制。
            self._verify_stage_shape()
            self._discard_stale_copies()
            # 本次副本路径已被占用（未归属或无法清理）时拒绝覆盖，不删别人的文件。
            self._refuse_foreign_scratch()
            self._clear_stage()
            self._check_deadline()
            # 归属记录先于副本创建：kill 在复制中间留下的半成品下次仍可被本库清理。
            self._record_cache_ownership()
            self._copy_version = _copy_database(
                self._db.path,
                self._scratch_path,
                deadline=self._deadline,
                cancel=self._cancel,
            )
            self._check_deadline()
            # 复制阶段不续租（回调不能写主库）；认领时的 lease 已覆盖整个预算。
            self._touch(phase="copy")
            high_water = self._bootstrap_copy()
            self._touch(phase="stage", high_water=high_water)
            for suffix in STAGE_SUFFIXES:
                self._import_table(suffix)
            self._check_deadline()
            with self._db.transaction():
                value, record = _renew_claim(
                    self._db,
                    self._claim_raw,
                    self._claim,
                    phase="stage_ready",
                    lease_until=None,
                    high_water=high_water,
                )
                self._assert_subject()
            # 事务提交成功后才把它当成已提交的认领值；回滚时内存仍指向旧值。
            self._claim_raw, self._claim = value, record
            self._keep_claim = True
            return self._receipt(high_water)
        finally:
            self._cleanup()

    # —— 前置与阶段 ————————————————————————————————————————————

    def _refuse_nested_write(self) -> None:
        """任意业务事务/SAVEPOINT 内禁止构建（spec §6）。"""
        with self._db._lock:
            if getattr(self._db, "_transaction_depth", 0) or self._db._conn.in_transaction:
                raise ColdBuildError(
                    "cold_build_unavailable", "禁止在业务事务/保存点内构建冷基线"
                )

    def _lease_until(self) -> float:
        remaining = max(0.0, self._deadline - time.monotonic())
        return time.time() + remaining + LEASE_MARGIN_SECONDS

    def _touch(self, *, phase: str, high_water: int | None = None) -> None:
        with self._db.transaction():
            value, record = _renew_claim(
                self._db,
                self._claim_raw,
                self._claim,
                phase=phase,
                lease_until=self._lease_until(),
                high_water=high_water,
            )
            self._assert_subject()
        # 只在事务提交后推进内存中的认领值（回滚时它仍是库里已提交的旧值）。
        self._claim_raw, self._claim = value, record

    def _guard_private_scratch(self) -> str:
        """在打开/写入 scratch 之前拒绝主库混入，返回主库真实文件身份。

        这里只用路径与文件身份判定：同路径、``..`` 别名、符号/硬链接都会落到
        同一真实路径或同一 ``st_dev:st_ino``；不凭文件名、owner 或 epoch 认为
        某个文件就是本次私有副本。失败发生在任何副本读写之前。
        """
        try:
            main_real = os.path.realpath(self._db.path)
            scratch_real = os.path.realpath(self._scratch_path)
        except OSError as exc:
            raise ColdBuildError(
                "cold_build_failed", f"无法解析主库/私有副本路径：{exc}"
            ) from exc
        if main_real == scratch_real:
            raise ColdBuildError(
                "cold_build_failed", "私有副本路径与主库相同，拒绝打开或写入主库"
            )
        main_identity = _file_identity(self._db.path)
        if main_identity is None:
            raise ColdBuildError(
                "cold_build_failed", "无法确认主库文件身份，拒绝创建可丢弃副本"
            )
        scratch_identity = _file_identity(self._scratch_path)
        if scratch_identity is not None and scratch_identity == main_identity:
            raise ColdBuildError(
                "cold_build_failed",
                "私有副本路径与主库是同一文件（符号/硬链接别名），拒绝覆盖主库",
            )
        return main_identity

    def _discard_stale_copies(self) -> None:
        """清掉**本库自己**上次留下的副本文件族；未归属的文件一律保留。

        过期认领被接管后旧 scratch 可能还在；它们只可能是未完成/已失败的副本，
        绝不能再被当成一致的输入。但“文件名像缓存”不是删除授权：同目录里另一个
        数据库正在用的有效副本、恰好叫缓存名的真实数据库、无归属记录的未知文件
        都保留。删除失败只记日志，随后的真实复制会自己失败，不会被当成“已有副本
        可复用”。扫描逐候选复核 deadline/cancel，不在取消后继续无界清理。
        """
        try:
            candidates = sorted(self._scratch_dir.glob(f"{CACHE_PREFIX}*.db*"))
        except OSError:
            logger.exception("枚举冷初始化 scratch 目录失败：%s", self._scratch_dir)
            return
        bases: list[Path] = []
        seen: set[Path] = set()
        for candidate in candidates:
            self._check_deadline()
            base = _cache_base(candidate)
            if base is None or base in seen:
                continue
            seen.add(base)
            bases.append(base)
        for base in bases:
            self._check_deadline()
            if base.is_dir():
                continue
            self._remove_owned_cache(base)

    def _refuse_foreign_scratch(self) -> None:
        """本次副本文件族已被占用时拒绝覆盖：本库残留已在上一阶段清理。

        检查的是整个固定文件族（数据库、三个 sidecar、归属记录），因为文件名
        本身不是写入或删除授权：只剩 ``.owner`` 或某个 sidecar 时，继续构建会
        覆盖或删掉不属于本库的文件。这里既不删除也不打开占用者：可能是别的
        数据库的文件、目录或符号链接。
        """
        for candidate in _cache_family(self._scratch_path):
            if _file_identity(candidate) is not None or candidate.is_symlink():
                raise ColdBuildError(
                    "cold_build_failed",
                    f"本次私有副本文件族已被占用（未归属或未能清理），"
                    f"拒绝覆盖：{candidate}",
                )

    def _record_cache_ownership(self) -> None:
        """排他写下本库归属记录；不覆盖、不跟随预存记录。

        归属记录先于副本创建，清理只承认这份记录；``O_EXCL`` 让并发者或残留
        记录的出现变成显式失败，而不是被静默覆盖成“本库的缓存”。
        """
        marker = _owner_record_path(self._scratch_path)
        payload = _cache_owner_record(self._db.path, self._token)
        try:
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise ColdBuildError(
                "cold_build_failed",
                f"私有副本归属记录已存在（未归属或未能清理），拒绝覆盖：{marker}",
            ) from exc
        except OSError as exc:
            raise ColdBuildError(
                "cold_build_failed",
                f"无法记录私有副本归属，拒绝创建可丢弃副本：{exc}",
            ) from exc
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
        except OSError as exc:
            # 这份记录是本次 O_EXCL 刚创建的，写失败时只能由本次删除；否则半截
            # 记录会永久占住当前 token 文件族，让后续构建都无法开始。
            try:
                marker.unlink()
            except OSError:
                logger.exception("清理未写完的冷初始化归属记录失败：%s", marker)
            raise ColdBuildError(
                "cold_build_failed",
                f"无法写入私有副本归属记录，拒绝创建可丢弃副本：{exc}",
            ) from exc

    def _owns_cache(self, base: Path) -> bool:
        """只有归属记录明确指向本库主库路径的缓存文件才属于本库。

        读不了、解不了或编码不是 UTF-8 的未知记录只是“没有归属证明”，一律保留
        并跳过；真实的 IO 错误仍照常记录日志并放弃该候选。
        """
        try:
            raw = _owner_record_path(base).read_text(encoding="utf-8")
        except FileNotFoundError:
            return False
        except UnicodeDecodeError:
            logger.warning("跳过编码未知的冷初始化归属记录：%s", base)
            return False
        except OSError:
            logger.exception("读取冷初始化副本归属记录失败：%s", base)
            return False
        try:
            record = json.loads(raw)
        except ValueError:
            return False
        if not isinstance(record, dict):
            return False
        try:
            main_real = os.path.realpath(self._db.path)
        except OSError:
            return False
        return record.get("main_db") == main_real

    def _remove_owned_cache(self, base: Path) -> None:
        """删除一份已证明属于本库的缓存文件族；主库与未归属文件永不触碰。"""
        if self._main_identity is None:
            logger.error("缺少主库文件身份，拒绝清理冷初始化缓存：%s", base)
            return
        if not self._owns_cache(base):
            logger.warning("跳过没有本库归属记录的冷初始化缓存：%s", base)
            return
        # 归属记录放最后删：中途崩溃时剩余文件仍可被本库识别并清理。
        for candidate in _cache_family(base):
            if _file_identity(candidate) == self._main_identity:
                logger.error("拒绝删除与主库同一文件的冷初始化缓存：%s", candidate)
                continue
            try:
                candidate.unlink()
            except FileNotFoundError:
                continue
            except OSError:
                logger.exception("删除冷初始化缓存失败：%s", candidate)

    def _assert_subject(self) -> None:
        """主库 owner/epoch 必须仍是认领时的值；变化即整体放弃本次 stage。"""
        row = self._db._conn.execute(
            "SELECT owner_id, epoch FROM sync_metadata WHERE id=1"
        ).fetchone()
        if (
            row is None
            or str(row["owner_id"]) != self._claim["owner"]
            or str(row["epoch"]) != self._claim["epoch"]
        ):
            raise ColdBuildError(
                "cold_build_superseded", "主库 owner/epoch 在构建期间变化，放弃本次 stage"
            )

    def _bootstrap_copy(self) -> int:
        """把既有读模型构建交给独立子进程，再在父进程重开副本复核并固定 H。"""
        from ..db import Database  # 局部导入：避免与 server.db 的模块级导入成环

        reported = self._run_read_model_worker()
        # 子进程已退出并关闭自己的连接，父进程才重新打开同一份私有副本。
        copy_db = Database(self._scratch_path)
        self._copy_db = copy_db
        self._verify_copy_shape()
        meta = copy_db._conn.execute(
            "SELECT owner_id, epoch FROM sync_metadata WHERE id=1"
        ).fetchone()
        if (
            meta is None
            or str(meta["owner_id"]) != self._claim["owner"]
            or str(meta["epoch"]) != self._claim["epoch"]
            or str(meta["owner_id"]) != reported["owner"]
            or str(meta["epoch"]) != reported["epoch"]
        ):
            raise ColdBuildError(
                "cold_build_superseded", "一致副本的 owner/epoch 与主库不符，放弃本次 stage"
            )
        version = _schema_version(copy_db._conn)
        if version != reported["version"] or (
            self._copy_version is not None and version != self._copy_version
        ):
            raise ColdBuildError(
                "cold_build_failed",
                "一致副本的迁移版本在构建期间变化，放弃本次 stage",
            )
        high_water = int(
            copy_db._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM sync_changes"
            ).fetchone()[0]
        )
        if high_water != reported["high_water"]:
            raise ColdBuildError(
                "cold_build_failed", "一致副本的 H 与子进程构建结果不一致，放弃本次 stage"
            )
        return high_water

    # —— 子进程：启动、等待与结果复核 ————————————————————————————

    def _run_read_model_worker(self) -> dict:
        """启动唯一构建子进程并等它退出；等待期间不持主库 RLock、不碰主连接。"""
        scratch = self._scratch_path
        args = [
            sys.executable,
            str(WORKER_PATH),
            "--scratch",
            str(scratch),
            "--owner",
            str(self._claim["owner"]),
            "--epoch",
            str(self._claim["epoch"]),
            "--token",
            str(self._token),
            "--main-db",
            os.path.realpath(self._db.path),
            "--main-identity",
            str(self._main_identity),
            *_WORKER_TEST_ARGS,
        ]
        try:
            proc = _spawn_worker(args, cwd=str(scratch.parent), env=_worker_env())
        except OSError as exc:
            raise ColdBuildError(
                "cold_build_failed", f"无法启动冷初始化子进程：{exc}"
            ) from exc
        try:
            out, err = self._wait_worker(proc)
        finally:
            try:
                if proc.poll() is None:
                    _terminate_child(proc)
            finally:
                for pipe in (proc.stdout, proc.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except OSError:
                            logger.exception("关闭冷初始化子进程管道失败")
        if proc.returncode != 0:
            raise _child_failure(proc.returncode, _parse_worker_payload(err), err)
        payload = _parse_worker_payload(out)
        if payload is None or payload.get("ok") is not True:
            raise ColdBuildError(
                "cold_build_failed",
                "冷初始化子进程没有返回有效构建结果" + _stderr_tail(err),
            )
        try:
            reported = {
                "owner": str(payload["owner"]),
                "epoch": str(payload["epoch"]),
                "high_water": int(payload["high_water"]),
                "version": int(payload["version"]),
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise ColdBuildError(
                "cold_build_failed", f"冷初始化子进程返回结果不完整：{exc}"
            ) from None
        # 子进程必须自己确认只在可丢弃副本上用了 WAL/同步降级；没确认就不导入。
        # 类型也必须严格：JSON 的 false/0.0 与整数 0 相等但不是同一确认。
        synchronous = payload.get("synchronous")
        journal_mode = payload.get("journal_mode")
        if (
            type(synchronous) is not int
            or synchronous != 0
            or not isinstance(journal_mode, str)
            or journal_mode.lower() != "wal"
        ):
            raise ColdBuildError(
                "cold_build_failed",
                "冷初始化子进程没有确认可丢弃副本的 WAL/同步级别策略，拒绝导入"
                f"（synchronous={synchronous!r}，journal_mode={journal_mode!r}）",
            )
        return reported

    def _wait_worker(self, proc) -> tuple[bytes, bytes]:
        """等待时持续排空管道；取消、期限及意外异常统一由调用方 finally 回收。"""
        while True:
            self._check_deadline()
            try:
                return proc.communicate(timeout=WORKER_POLL_SECONDS)
            except subprocess.TimeoutExpired:
                pass

    def _verify_stage_shape(self) -> None:
        """核对主库 stage 表的列序（缺迁移 16 时明确失败，且在清理之前）。"""
        for suffix, (columns, _pk) in _STAGE_LAYOUT.items():
            stage_columns = _table_columns(self._db._conn, f"sync_stage_{suffix}")
            if stage_columns != columns:
                raise ColdBuildError(
                    "cold_build_failed",
                    f"sync_stage_{suffix} 的列与冻结基线形状不一致（缺少迁移 16？）",
                )

    def _verify_copy_shape(self) -> None:
        """核对一致副本中同源表的列序，防止旧库/半套迁移被当成基线复制。"""
        for suffix, (columns, _pk) in _STAGE_LAYOUT.items():
            source_columns = _table_columns(self._copy_db._conn, f"sync_{suffix}")
            if source_columns != columns:
                raise ColdBuildError(
                    "cold_build_failed",
                    f"sync_{suffix} 的列与本模块冻结的基线形状不一致",
                )

    # —— 分批清理与导入 ————————————————————————————————————————

    def _clear_stage(self) -> None:
        """在复制之前分批清掉上次残留的 stage 行，每批一个短事务。

        只有持有有效认领（本构建自己的 token）才会走到这里：每批都在同一事务内
        用旧值 CAS 续租并复核主库 owner/epoch，认领丢失或被接管即整体失败，
        不会清掉别人的 stage。
        """
        for suffix in STAGE_SUFFIXES:
            table = f"sync_stage_{suffix}"
            while True:
                self._check_deadline()
                started = time.monotonic()
                with self._db.transaction():
                    value, record = self._renew_for_batch()
                    cursor = self._db._conn.execute(
                        f'DELETE FROM "{table}" WHERE rowid IN'
                        f' (SELECT rowid FROM "{table}" LIMIT ?)',
                        (CLEAN_BATCH_ROWS,),
                    )
                    deleted = cursor.rowcount
                self._claim_raw, self._claim = value, record
                self._record_write(started)
                _yield_to_writers(self)
                if deleted <= 0:
                    break

    def _import_table(self, suffix: str) -> None:
        columns, primary_key = _STAGE_LAYOUT[suffix]
        stage_table = f"sync_stage_{suffix}"
        source_table = f"sync_{suffix}"
        column_sql = ", ".join(f'"{column}"' for column in columns)
        order_sql = ", ".join(f'"{column}"' for column in primary_key)
        placeholders = ", ".join("?" for _ in columns)
        insert_sql = f'INSERT INTO "{stage_table}" ({column_sql}) VALUES ({placeholders})'
        imported = 0
        cursor = self._copy_db._conn.execute(
            f'SELECT {column_sql} FROM "{source_table}" ORDER BY {order_sql}'
        )
        try:
            while True:
                rows = cursor.fetchmany(BATCH_ROWS)  # 不 fetchall 整张详情表
                if not rows:
                    break
                for batch in _split_batches(rows):
                    self._check_deadline()
                    started = time.monotonic()
                    with self._db.transaction():
                        value, record = self._renew_for_batch()
                        self._db._conn.executemany(
                            insert_sql, [tuple(row) for row in batch]
                        )
                    self._claim_raw, self._claim = value, record
                    self._record_write(started)
                    _yield_to_writers(self)
                    self._batches += 1
                    imported += len(batch)
        finally:
            cursor.close()
        self._counts[suffix] = imported

    def _renew_for_batch(self) -> tuple[str, dict]:
        """每批落 stage 前复核 token/owner/epoch（与写入同一事务）。"""
        value, record = _renew_claim(
            self._db,
            self._claim_raw,
            self._claim,
            phase="stage",
            lease_until=self._lease_until(),
        )
        self._assert_subject()
        return value, record

    # —— 收尾 ————————————————————————————————————————————————

    def _receipt(self, high_water: int) -> dict:
        return {
            "ready": 0,
            "token": self._token,
            "epoch": self._claim["epoch"],
            "owner": self._claim["owner"],
            "high_water": int(high_water),
            "counts": {f"sync_stage_{suffix}": self._counts.get(suffix, 0)
                       for suffix in STAGE_SUFFIXES},
            "batches": self._batches,
            "max_write_ms": round(self._max_write_ms, 3),
        }

    def _check_deadline(self) -> None:
        if self._cancel is not None and self._cancel.is_set():
            raise ColdBuildError("cold_build_cancelled", "冷基线构建已被取消")
        if time.monotonic() > self._deadline:
            raise ColdBuildError("cold_build_deadline", "冷基线构建超出预算，放弃本次 stage")

    def _record_write(self, started: float) -> None:
        self._max_write_ms = max(self._max_write_ms, (time.monotonic() - started) * 1000.0)

    def _cleanup(self) -> None:
        """关闭连接、删除本次副本文件族；只释放自己的认领。

        删除只走归属记录：拒绝路径（例如副本路径就是主库）没有记录，所以主库及其
        sidecar 不会被 ``finally`` 删掉；未归属文件同样保留。
        """
        if self._copy_db is not None:
            try:
                self._copy_db.close()
            except Exception:  # noqa: BLE001 - 清理失败不能掩盖原异常
                logger.exception("关闭冷初始化副本连接失败")
            self._copy_db = None
        if self._scratch_path is not None:
            try:
                self._remove_owned_cache(self._scratch_path)
            except Exception:  # noqa: BLE001 - 清理失败不能掩盖原异常
                logger.exception("清理冷初始化副本文件族失败")
            self._scratch_path = None
        if not self._keep_claim and self._claim_raw is not None:
            try:
                _release_claim(self._db, self._claim_raw)
            except Exception:  # noqa: BLE001
                logger.exception("释放冷初始化认领失败")
            self._claim_raw = None


# —— 副本与批次工具 ——————————————————————————————————————————————


def _copy_database(source, target, *, deadline: float, cancel: Any) -> int:
    """独立只读连接 + 固定读快照分步复制；回调抛异常立即中止，始终关闭连接。

    返回复制完成时的 schema 迁移版本，供父进程在子进程构建后核对版本未变。

    ``BEGIN`` 本身是惰性的：不先做一次真实 SELECT 就不会真正固定版本，
    ``backup`` 每一步都可能在外部写入后从头重启。固定读快照后（WAL 下与写者
    并行、rollback journal 下阻塞写者提交），分步复制始终读同一个版本，
    异常/取消/超时都在 ``finally`` 里释放读快照并关闭源/目标句柄。
    """
    def progress(_status: int, _remaining: int, _total: int) -> None:
        # Python backup 的 progress 返回值不控制复制；必须抛异常。
        if cancel is not None and cancel.is_set():
            raise ColdBuildError("cold_build_cancelled", "一致副本已取消，不写 stage")
        if time.monotonic() > deadline:
            raise ColdBuildError("cold_build_deadline", "一致副本超出预算，不写 stage")

    source_uri = f"file:{quote(Path(source).as_posix())}?mode=ro"
    handle = target_conn = None
    try:
        handle = sqlite3.connect(source_uri, uri=True)
        # 显式读事务 + 一次真实读取：两者都不可省，否则版本没有被固定。
        handle.execute("BEGIN")
        handle.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        expected = handle.execute(
            "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
        ).fetchone()[0]
        target_conn = sqlite3.connect(str(target))
        handle.backup(target_conn, pages=COPY_STEP_PAGES, progress=progress)
        target_conn.commit()
        copied = target_conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
        ).fetchone()[0]
        if expected != copied:
            raise ColdBuildError("cold_build_failed", "一致副本迁移版本不匹配，不写 stage")
        return int(copied)
    except sqlite3.Error as exc:
        raise ColdBuildError("cold_build_failed", f"生成一致副本失败：{exc}") from exc
    finally:
        try:
            if target_conn is not None:
                target_conn.close()
        finally:
            if handle is not None:
                try:
                    if handle.in_transaction:
                        handle.rollback()  # 释放固定读快照，不留持有读锁的连接
                except sqlite3.Error:
                    logger.exception("释放一致副本读快照失败")
                finally:
                    handle.close()


def _spawn_worker(args: list[str], *, cwd: str, env: dict[str, str]):
    """唯一的子进程启动点（spawn+exec、close_fds）：测试只包一层记录真实 PID。"""
    return subprocess.Popen(
        args,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        close_fds=True,
    )


def _worker_env() -> dict[str, str]:
    """子进程环境：只保留解释器运行所需，另关闭字节码写入（不写仓库）。"""
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in _WORKER_ENV_KEYS
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _terminate_child(proc) -> None:
    """有界终止并回收精确子进程；未回收时显式失败，不假称已经清理。"""
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        logger.exception("终止冷初始化子进程失败，将尝试强制退出")
    try:
        proc.wait(timeout=TERMINATE_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired as exc:
            raise ColdBuildError(
                "cold_build_failed", "冷初始化子进程在强制退出后仍未回收"
            ) from exc


def _child_failure(returncode: int, payload: dict | None, err) -> ColdBuildError:
    """把子进程非零退出映射成结构化失败，保留子进程原来的错误码与说明。"""
    code = "cold_build_failed"
    message = None
    if payload is not None and payload.get("ok") is False:
        candidate = payload.get("code")
        if isinstance(candidate, str) and candidate in _CHILD_ERROR_CODES:
            code = candidate
        raw_message = payload.get("message")
        if isinstance(raw_message, str) and raw_message:
            message = raw_message
    if message is None:
        if returncode < 0:
            message = f"冷初始化子进程被信号 {-returncode} 终止"
        else:
            message = f"冷初始化子进程异常退出（returncode={returncode}）"
    return ColdBuildError(code, f"{message}{_stderr_tail(err)}")


def _parse_worker_payload(raw) -> dict | None:
    """取管道输出里最后一行可解析的 JSON 对象（worker 每个结果只写一行）。"""
    if not raw:
        return None
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    for line in reversed(text.splitlines()):
        candidate = line.strip()
        if not candidate or not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _stderr_tail(raw, limit: int = WORKER_STDERR_TAIL_CHARS) -> str:
    """非 JSON 诊断只回传有界尾部，不把整段栈灌进错误信息。"""
    if not raw:
        return ""
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    text = text.strip()
    if not text:
        return ""
    if len(text) > limit:
        text = text[-limit:]
    return f"；子进程诊断：{text}"


def _schema_version(conn) -> int:
    return int(
        conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
        ).fetchone()[0]
    )


def _split_batches(rows, limit_bytes: int = BATCH_BYTES):
    """按行数/字节有界分批；单条超限的行独占一批，不截断也不丢弃。"""
    batch: list = []
    size = 0
    for row in rows:
        row_bytes = _row_bytes(row)
        if batch and size + row_bytes > limit_bytes:
            yield batch
            batch = []
            size = 0
        batch.append(row)
        size += row_bytes
    if batch:
        yield batch


def _row_bytes(row) -> int:
    """近似载荷字节（UTF-8 文本/blob）：只用于批次预算，不是协议口径。"""
    total = 0
    for value in row:
        if isinstance(value, str):
            total += len(value.encode("utf-8"))
        elif isinstance(value, (bytes, bytearray)):
            total += len(value)
    return total


def _table_columns(conn, table: str) -> tuple[str, ...]:
    try:
        return tuple(row[1] for row in conn.execute(f'PRAGMA table_info("{table}")'))
    except sqlite3.Error:
        return ()


def _file_identity(path) -> str | None:
    """设备号:inode 形式的真实文件身份；跟随符号链接，硬链接别名同值。"""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None
    return f"{info.st_dev}:{info.st_ino}"


def _sidecar_paths(path: Path) -> tuple[Path, ...]:
    return (
        path,
        Path(f"{path}-journal"),
        Path(f"{path}-wal"),
        Path(f"{path}-shm"),
    )


def _owner_record_path(path: Path) -> Path:
    """副本归属记录：与副本同目录的极小伴随文件（``<db>.owner``）。"""
    return Path(f"{path}{OWNER_RECORD_SUFFIX}")


def _cache_owner_record(main_db_path, token: str | None = None) -> str:
    """本库副本归属记录的内容；只有本库写过它的缓存才允许被清理。"""
    return json.dumps(
        {
            "main_db": os.path.realpath(main_db_path),
            "main_identity": _file_identity(main_db_path),
            "token": None if token is None else str(token),
            "created_at": _now_iso(),
        },
        ensure_ascii=False,
    )


def _cache_base(candidate: Path) -> Path | None:
    """把缓存目录里的一个文件归到它所属的 ``cold-bootstrap-<token>.db``。"""
    name = candidate.name
    if not name.startswith(CACHE_PREFIX):
        return None
    for suffix in ("-journal", "-wal", "-shm", OWNER_RECORD_SUFFIX):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    if not name.endswith(".db"):
        return None
    return candidate.with_name(name)


def _cache_family(path: Path) -> tuple[Path, ...]:
    """一份副本可能出现的全部文件：数据库、三个 sidecar、归属记录（最后删）。"""
    return (*_sidecar_paths(path), _owner_record_path(path))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
