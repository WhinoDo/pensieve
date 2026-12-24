"""pensieve-mobile-sync/1 的持久化底座契约。

本模块是同步表的唯一形状来源：迁移 6 的 DDL、冻结的协议上限/能力与
备份策略分类都在这里。它不读写业务数据；仓储见 ``repository.py``，
HTTP 见 ``plugins/mobile_sync.py``。

改这里必须同步：
- ``docs/contracts/android-sync-v1.md`` / ``.openapi.json``（协议契约）
- ``server/migrations.py``（迁移 6 引入本文件声明的表）
- ``server/backup.py``（持久表白名单与运行时排除表）
- ``tests/test_mobile_sync_migration.py``
"""

from __future__ import annotations

import json
from typing import Any

CONTRACT_VERSION = "pensieve-mobile-sync/1"

# 首版固定单用户空间：现有业务行的 owner 就是 pensieve。owner 由服务器写入
# sync_metadata 并在能力发现时下发，客户端永远不能指定（见 repository.py）。
DEFAULT_OWNER = "pensieve"

# 冻结上限：与 docs/contracts/android-sync-v1.openapi.json 的
# CapabilitiesLimits const 一一对应；改这里必须同步契约与 fixture。
LIMITS: dict[str, int] = {
    "body_max_code_points": 50_000,
    "accepted_spans_max": 100,
    "operations_per_request": 1,
    "snapshot_page_max_items": 200,
    "snapshot_page_max_bytes": 512 * 1024,
    "projection_inline_max_bytes": 64 * 1024,
    "detail_chunk_max_bytes": 256 * 1024,
    "detail_total_max_bytes": 8 * 1024 * 1024,
    "snapshot_ttl_seconds": 1800,
    "snapshots_concurrent_max": 2,
    "changes_page_max_items": 200,
    "changes_page_max_bytes": 512 * 1024,
}

# 目标操作集合：与契约 Operation.type 枚举一致（顺序即契约顺序），是 T15 要
# 接入的完整写操作清单；T04 fixture 保留同一集合。它本身不代表已实现。
CONTRACT_OPERATION_TYPES: tuple[str, ...] = (
    "save_draft",
    "capture",
    "judgment_answer",
    "judgment_review",
    "question_answer",
    "candidate_review",
    "item_supersede",
    "item_revoke",
    "diary_withdraw",
    "diary_purge",
    "dataset_export_create",
)

# capabilities 只公告**当前真实接入**的移动写入口（LAYA-21 回修 F2）：
# T12 只有只读 capabilities 路由，没有任何操作写入口，因此为空；
# T15 每接入一种操作时同步加入 FEATURES，并由 live 回归核对公告与路由一致。
# 本批公告 save_draft、capture、judgment_answer、judgment_review、
# question_answer、candidate_review、item_supersede、item_revoke、diary_withdraw、
# diary_purge 与 dataset_export_create（个人/判断两个真实域）。目标枚举里的 11
# 类都已实现；T15 仍缺旧 extract 任务键，公告 11 类不等于完整任务完成。
FEATURES: tuple[str, ...] = (
    "save_draft",
    "capture",
    "judgment_answer",
    "judgment_review",
    "question_answer",
    "candidate_review",
    "item_supersede",
    "item_revoke",
    "diary_withdraw",
    "diary_purge",
    "dataset_export_create",
)

ENTITY_TYPES: tuple[str, ...] = (
    "diary",
    "draft",
    "revision",
    "judgment_case",
    "judgment_answer",
    "personal_item",
    "question",
    "candidate",
    "export_file",
)

# 各实体生命周期的并集（docs/contracts/android-sync-v1.md §3）。
LIFECYCLES = frozenset(
    {
        "active",
        "withdrawn",
        "deleted",
        "invalidated",
        "current",
        "superseded",
        "revoked",
        "open",
        "answered",
        "skipped",
        "proposed",
        "needs_clarification",
        "ready_for_review",
        "accepted",
        "rejected",
        "ready",
        "expired",
    }
)

# 每个实体允许的生命周期子集（契约 §3 的表格逐行冻结）。同步日志的写入
# 边界按这张表校验：DDL 没有 CHECK（T12 独审 F5），自由字符串不能进同步数据。
ENTITY_LIFECYCLES: dict[str, frozenset[str]] = {
    "diary": frozenset({"active", "withdrawn", "deleted"}),
    "draft": frozenset({"active", "deleted"}),
    "revision": frozenset({"active", "invalidated"}),
    "judgment_case": frozenset({"current", "invalidated", "deleted"}),
    "judgment_answer": frozenset({"active", "invalidated"}),
    "personal_item": frozenset({"active", "superseded", "revoked", "invalidated", "deleted"}),
    "question": frozenset({"open", "answered", "skipped", "deleted"}),
    "candidate": frozenset(
        {"proposed", "needs_clarification", "ready_for_review", "accepted", "rejected", "invalidated", "deleted"}
    ),
    "export_file": frozenset({"ready", "expired", "invalidated"}),
}

# 变化记录的操作语义（契约 ChangeRecord.lifecycle 的枚举）。
CHANGE_OPERATIONS: tuple[str, ...] = ("upsert", "delete", "invalidate")

# 操作结果状态（契约 OperationResult.state）。
RECEIPT_STATES: tuple[str, ...] = ("applied", "conflict", "deleted", "invalidated", "rejected")

# 读模型版本：迁移 7 起的新存储形态。metadata.read_model_version=1 表示首次
# ``ensure_read_model`` 基线已经原子落库；0/缺失表示仍需 bootstrap（旧 v2–v6
# 备份恢复后的默认值，见 server/backup.py）。
READ_MODEL_VERSION = 1

# —— 备份策略 ————————————————————————————————————————————————
# persistent：进入完整备份白名单（迁移 7 起为 v7）；恢复时按原行导入。
# runtime：临时快照表与本地签名 key，不进入备份；恢复前清理（见 server/backup.py）。
#
# ``PERSISTENT_SYNC_TABLES_V6`` 冻结 v6 包的表集合：备份格式 v6 必须继续按这个
# 形状校验，新增持久表只能追加到 v7 及以后，不能改写旧格式。
PERSISTENT_SYNC_TABLES_V6: tuple[str, ...] = (
    "sync_metadata",
    "sync_entity_registry",
    "sync_client_entity_ids",
    "sync_date_generations",
    "sync_projection",
    "sync_changes",
    "sync_operation_receipts",
)
# 迁移 7：固定版本详情与无正文来源索引不可重建，必须进备份；快照/签名 key 是
# 运行时副本，恢复时清理即可重建（key 清理同时使旧 cursor 失效）。
PERSISTENT_SYNC_TABLES: tuple[str, ...] = PERSISTENT_SYNC_TABLES_V6 + (
    "sync_entity_details",
    "sync_entity_sources",
)
# 子表在前：恢复清理时先删两张快照子表（固定副本行、稀疏写前副本）再删
# ``sync_snapshots`` 父登记。迁移 14 的 ``sync_snapshot_preimages`` 是稀疏快照
# 的写前副本，与 ``sync_snapshot_items`` 同属一次快照的冻结内容，同样不进完整
# 备份：恢复时清空，快照整体重建（见 server/backup.py）。
RUNTIME_SYNC_TABLES: tuple[str, ...] = (
    "sync_snapshot_items",
    "sync_snapshot_preimages",
    "sync_snapshots",
    "sync_read_keys",
    # 迁移 8：变化日志真实 UTF-8 字节账本。它是 ``sync_changes`` 的纯派生状态：
    # 由同事务触发器精确维护，恢复时按运行时表清空后随日志行重放自动重建，
    # 因此不进完整备份，也不允许被手工改写成“看起来没超限”。
    "sync_log_accounting",
    # 迁移 9：有界维护的两份**运行时派生状态**。
    # - ``sync_gc_candidates``：可能失去引用的详情版本队列（淘汰日志/删快照时
    #   精确登记，维护轮按预算逐条复核引用），恢复时清空后由迁移/恢复的一次性
    #   登记重建；
    # - ``sync_detail_refs``：冻结版本投影里的跨实体详情引用（accepted
    #   candidate.item_ref）。它是持久投影/日志的派生索引：恢复前清空，恢复
    #   后由 ``details.rebuild_nested_detail_refs`` 从备份内联投影重建。
    "sync_gc_candidates",
    "sync_detail_refs",
    # 迁移 10：初始化完成标记（键值 runtime 状态）。它记录“一次性 Python 回填
    # 已完成”这一事实，而不是把迁移版本号当成本地初始化完成的等价物；恢复前
    # 清空，恢复事务内重建引用后与标记同事务写入。
    "sync_runtime_state",
    # 迁移 15：current 版本的“预期详情字节”事实（runtime 派生状态）。
    # ``sync_entity_details`` 的当前版本行可能在注册后因清理/失效/主动清除而
    # 消失；稀疏页与 complete 必须仍能区分“本来没有详情”与“后来丢了详情”。
    # 它是 ``sync_projection`` + ``sync_entity_details`` 的派生事实：恢复前清空，
    # 恢复事务内从持久投影/详情一次性重建（见 server/backup.py），普通重启保留。
    "sync_detail_expectations",
    # 迁移 16：冷初始化的同库 stage 表（B1，见 server/sync/bootstrap.py）。
    # 七张 ``sync_stage_*`` 在冷期分批承载基线，发布才由 B2 用单事务换名；
    # 构建/崩溃期间 active 七表零行写入。stage 是 runtime：不进完整备份，
    # 恢复前清空（不会恢复半成品基线），下次持有效认领的构建开头分批清理。
    "sync_stage_entity_registry",
    "sync_stage_projection",
    "sync_stage_entity_details",
    "sync_stage_entity_sources",
    "sync_stage_detail_refs",
    "sync_stage_detail_expectations",
    "sync_stage_date_generations",
)
SYNC_TABLES: tuple[str, ...] = PERSISTENT_SYNC_TABLES + RUNTIME_SYNC_TABLES
BACKUP_STRATEGIES: dict[str, str] = {
    **{table: "persistent" for table in PERSISTENT_SYNC_TABLES},
    **{table: "runtime" for table in RUNTIME_SYNC_TABLES},
}


def canonical_json(value: Any) -> str:
    """请求/投影 hash 的规范序列化（契约 fixture 的 hash_canonicalization）。

    ``sha256(canonical_json(value).encode('utf-8'))`` 是操作请求、投影与
    详情分页的哈希口径；客户端与服务端必须逐字节一致。
    """
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class SyncSchemaCompatibilityError(RuntimeError):
    """数据库的同步契约版本超出本程序支持范围；禁止继续写入。"""


# —— 迁移 6：同步底座表 ————————————————————————————————————————
# 投影、变化、回执、registry、日期 generation 与快照登记一次建齐；
# 业务写入与变化登记同事务由 T13 接入，快照/增量语义由 T14/T15 扩展。
MIGRATION_STATEMENTS: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS sync_metadata (
      id INTEGER PRIMARY KEY CHECK (id = 1),
      contract_version TEXT NOT NULL,
      server_id TEXT NOT NULL,
      owner_id TEXT NOT NULL,
      epoch TEXT NOT NULL,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_entity_registry (
      owner_id TEXT NOT NULL,
      entity_type TEXT NOT NULL,
      entity_id TEXT NOT NULL,
      entity_version INTEGER NOT NULL CHECK (entity_version >= 1),
      lifecycle TEXT NOT NULL,
      diary_date TEXT,
      diary_generation INTEGER CHECK (diary_generation IS NULL OR diary_generation >= 1),
      committed_seq INTEGER CHECK (committed_seq IS NULL OR committed_seq >= 1),
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL,
      PRIMARY KEY (owner_id, entity_type, entity_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sync_registry_owner ON sync_entity_registry(owner_id, entity_type)",
    """
    CREATE TABLE IF NOT EXISTS sync_client_entity_ids (
      owner_id TEXT NOT NULL,
      client_entity_id TEXT NOT NULL,
      entity_type TEXT NOT NULL,
      entity_id TEXT NOT NULL,
      created_at TEXT NOT NULL,
      PRIMARY KEY (owner_id, client_entity_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sync_client_entity ON sync_client_entity_ids(entity_type, entity_id)",
    """
    CREATE TABLE IF NOT EXISTS sync_date_generations (
      owner_id TEXT NOT NULL,
      diary_date TEXT NOT NULL,
      generation INTEGER NOT NULL CHECK (generation >= 1),
      entity_id TEXT,
      updated_at TEXT NOT NULL,
      PRIMARY KEY (owner_id, diary_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_projection (
      owner_id TEXT NOT NULL,
      entity_type TEXT NOT NULL,
      entity_id TEXT NOT NULL,
      entity_version INTEGER NOT NULL CHECK (entity_version >= 1),
      lifecycle TEXT NOT NULL,
      projection_json TEXT,
      projection_hash TEXT CHECK (projection_hash IS NULL OR length(projection_hash) = 64),
      committed_seq INTEGER NOT NULL CHECK (committed_seq >= 1),
      updated_at TEXT NOT NULL,
      PRIMARY KEY (owner_id, entity_type, entity_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sync_projection_owner ON sync_projection(owner_id, entity_type, entity_id)",
    """
    CREATE TABLE IF NOT EXISTS sync_changes (
      seq INTEGER PRIMARY KEY AUTOINCREMENT,
      owner_id TEXT NOT NULL,
      group_id TEXT NOT NULL,
      group_size INTEGER NOT NULL CHECK (group_size >= 1),
      entity_type TEXT NOT NULL,
      entity_id TEXT NOT NULL,
      entity_version INTEGER NOT NULL CHECK (entity_version >= 1),
      operation TEXT NOT NULL CHECK (operation IN ('upsert', 'delete', 'invalidate')),
      lifecycle TEXT NOT NULL,
      projection_json TEXT,
      projection_hash TEXT CHECK (projection_hash IS NULL OR length(projection_hash) = 64),
      tombstone_json TEXT,
      committed_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sync_changes_owner_seq ON sync_changes(owner_id, seq)",
    "CREATE INDEX IF NOT EXISTS idx_sync_changes_entity ON sync_changes(entity_type, entity_id, seq)",
    """
    CREATE TABLE IF NOT EXISTS sync_operation_receipts (
      op_id TEXT PRIMARY KEY,
      owner_id TEXT NOT NULL,
      request_hash TEXT NOT NULL CHECK (length(request_hash) = 64),
      state TEXT NOT NULL CHECK (state IN ('applied', 'conflict', 'deleted', 'invalidated', 'rejected')),
      result_json TEXT NOT NULL,
      entity_type TEXT,
      entity_id TEXT,
      entity_version INTEGER CHECK (entity_version IS NULL OR entity_version >= 1),
      committed_seq INTEGER CHECK (committed_seq IS NULL OR committed_seq >= 1),
      epoch TEXT NOT NULL,
      applied INTEGER NOT NULL CHECK (applied IN (0, 1)),
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sync_receipts_entity ON sync_operation_receipts(entity_type, entity_id, committed_seq)",
    """
    CREATE TABLE IF NOT EXISTS sync_snapshots (
      snapshot_id TEXT PRIMARY KEY,
      owner_id TEXT NOT NULL,
      high_water INTEGER NOT NULL CHECK (high_water >= 0),
      catch_up_high_water INTEGER CHECK (catch_up_high_water IS NULL OR catch_up_high_water >= high_water),
      status TEXT NOT NULL CHECK (status IN ('open', 'complete', 'expired', 'invalidated')),
      page_count INTEGER CHECK (page_count IS NULL OR page_count >= 0),
      created_at TEXT NOT NULL,
      expires_at TEXT NOT NULL,
      completed_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sync_snapshots_owner ON sync_snapshots(owner_id, status, expires_at)",
    """
    CREATE TABLE IF NOT EXISTS sync_snapshot_items (
      snapshot_id TEXT NOT NULL REFERENCES sync_snapshots(snapshot_id) ON DELETE CASCADE,
      position INTEGER NOT NULL CHECK (position >= 0),
      entity_type TEXT NOT NULL,
      entity_id TEXT NOT NULL,
      entity_version INTEGER NOT NULL CHECK (entity_version >= 1),
      lifecycle TEXT NOT NULL,
      projection_json TEXT,
      projection_hash TEXT CHECK (projection_hash IS NULL OR length(projection_hash) = 64),
      tombstone_json TEXT,
      PRIMARY KEY (snapshot_id, position)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sync_snapshot_items_entity ON sync_snapshot_items(snapshot_id, entity_type, entity_id)",
]


# —— 迁移 7：T14 读模型存储 ————————————————————————————————————————
# 只追加读模型所需列/表，不改迁移 6 已发布的 DDL：
# - metadata 记录读模型完成标记、已发布水位与游标下限；
# - registry 增加永久轻墓碑（无正文，删除后仍保留去重/generation 证明）；
# - snapshot 记录签发 epoch（跨 epoch 的旧快照/游标明确失效）；
# - 两张 persistent 表保存固定版本详情与无正文来源索引；
# - 一个 runtime 表保存本地 HMAC 私钥（正常重启稳定，备份排除、restore 清理）。
MIGRATION_7_STATEMENTS: list[str] = [
    "ALTER TABLE sync_metadata ADD COLUMN read_model_version INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE sync_metadata ADD COLUMN published_seq INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE sync_metadata ADD COLUMN cursor_floor INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE sync_metadata ADD COLUMN ready_at TEXT",
    "ALTER TABLE sync_entity_registry ADD COLUMN tombstone_json TEXT",
    "ALTER TABLE sync_snapshots ADD COLUMN epoch TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE sync_snapshot_items ADD COLUMN detail_ref TEXT",
    "ALTER TABLE sync_snapshot_items ADD COLUMN detail_bytes INTEGER NOT NULL DEFAULT 0",
    """
    CREATE TABLE IF NOT EXISTS sync_entity_details (
      owner_id TEXT NOT NULL,
      entity_type TEXT NOT NULL,
      entity_id TEXT NOT NULL,
      entity_version INTEGER NOT NULL CHECK (entity_version >= 1),
      lifecycle TEXT NOT NULL,
      detail_json TEXT NOT NULL,
      detail_bytes INTEGER NOT NULL CHECK (detail_bytes >= 0),
      detail_hash TEXT NOT NULL CHECK (length(detail_hash) = 64),
      captured_at TEXT NOT NULL,
      PRIMARY KEY (owner_id, entity_type, entity_id, entity_version)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sync_details_entity ON sync_entity_details(owner_id, entity_type, entity_id)",
    """
    CREATE TABLE IF NOT EXISTS sync_entity_sources (
      owner_id TEXT NOT NULL,
      entity_type TEXT NOT NULL,
      entity_id TEXT NOT NULL,
      entity_version INTEGER NOT NULL CHECK (entity_version >= 1),
      source_type TEXT NOT NULL,
      source_id TEXT NOT NULL,
      PRIMARY KEY (owner_id, entity_type, entity_id, entity_version, source_type, source_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sync_sources_source ON sync_entity_sources(owner_id, source_type, source_id)",
    """
    CREATE TABLE IF NOT EXISTS sync_read_keys (
      key_id TEXT PRIMARY KEY,
      secret TEXT NOT NULL,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    )
    """,
]


# —— 迁移 8：变化日志字节账本 ————————————————————————————————
# 保留策略需要“当前日志真实 UTF-8 字节是否已超过 256 MiB”的**精确**答案，
# 但不能每次业务提交都 SUM 全部日志（物理库 >256 MiB 时那会退化成每键全扫）。
# 这里用一张 runtime 派生表 + ``sync_changes`` 上的同事务触发器记账：插入/
# 更新(投影/墓碑)/删除各走一次 O(1) 增减，不依赖调用方自觉；漏记任何一条
# 删除路径都会让账本和真实字节不一致，所以不把计数代码散落到各调用点。
#
# 迁移时按真实日志回填一次；备份恢复时该表按 runtime 清理，恢复写入
# ``sync_changes`` 的每一行都会再次触发记账，因此恢复后仍然精确。
# 计费口径与保留文档一致：只算变化行携带的投影/墓碑 UTF-8 字节（不含
# SQLite 页开销/索引），数据库实际磁盘另由执行器单独测量。
_LOG_BYTES_EXPR = (
    "LENGTH(CAST(COALESCE({alias}.projection_json, '') AS BLOB))"
    " + LENGTH(CAST(COALESCE({alias}.tombstone_json, '') AS BLOB))"
)


def _log_bytes_delta(new_alias: str, old_alias: str) -> str:
    return (
        "(" + _LOG_BYTES_EXPR.format(alias=new_alias) + ")"
        " - (" + _LOG_BYTES_EXPR.format(alias=old_alias) + ")"
    )


MIGRATION_8_STATEMENTS: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS sync_log_accounting (
      owner_id TEXT PRIMARY KEY,
      bytes INTEGER NOT NULL CHECK (bytes >= 0),
      updated_at TEXT NOT NULL
    )
    """,
    # 无引用详情回收按 (entity_type, entity_id, entity_version) 反查有效快照
    # 固定副本；现有索引以 snapshot_id 打头，缺少这个反查路径。
    "CREATE INDEX IF NOT EXISTS idx_sync_snapshot_items_identity"
    " ON sync_snapshot_items(entity_type, entity_id, entity_version)",
    # 一次性回填真实日志字节（迁移前没有触发器）。
    "INSERT INTO sync_log_accounting(owner_id, bytes, updated_at)"
    " SELECT owner_id, SUM("
    + _LOG_BYTES_EXPR.format(alias="sync_changes")
    + "), datetime('now') FROM sync_changes GROUP BY owner_id",
    # 插入：先保证 owner 行存在（INSERT OR IGNORE 在冲突时是 no-op），再精确加。
    """
    CREATE TRIGGER IF NOT EXISTS sync_changes_log_bytes_ai
    AFTER INSERT ON sync_changes
    BEGIN
      INSERT OR IGNORE INTO sync_log_accounting(owner_id, bytes, updated_at)
      VALUES (NEW.owner_id, 0, datetime('now'));
      UPDATE sync_log_accounting
         SET bytes = bytes + (
    """
    + _LOG_BYTES_EXPR.format(alias="NEW")
    + """
         ),
             updated_at = datetime('now')
       WHERE owner_id = NEW.owner_id;
    END
    """,
    # 墓碑是在插入后回填的，必须按列级 UPDATE 触发器校正差额；group_size 回填
    # 不改字节列，不触发这里。
    """
    CREATE TRIGGER IF NOT EXISTS sync_changes_log_bytes_au
    AFTER UPDATE OF projection_json, tombstone_json ON sync_changes
    BEGIN
      UPDATE sync_log_accounting
         SET bytes = MAX(0, bytes + (
    """
    + _log_bytes_delta("NEW", "OLD")
    + """
         )),
             updated_at = datetime('now')
       WHERE owner_id = NEW.owner_id;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS sync_changes_log_bytes_ad
    AFTER DELETE ON sync_changes
    BEGIN
      UPDATE sync_log_accounting
         SET bytes = MAX(0, bytes - (
    """
    + _LOG_BYTES_EXPR.format(alias="OLD")
    + """
         )),
             updated_at = datetime('now')
       WHERE owner_id = OLD.owner_id;
    END
    """,
]


# —— 迁移 9：有界维护状态与查询路径 ——————————————————————————————
# 迁移 8 之后仍有两个资源缺口：
#
# 1. 整组淘汰每轮从头逐行扫描，最旧一组大于行预算时永远结算不了（零进展）；
#    逐组 DELETE 也没有 ``(owner_id, group_id)`` 索引。
# 2. 无引用详情回收用 ``LIMIT`` 限制的是**命中数**，不是候选扫描量；一次清完
#    512 条后，触发它的日志/副本已经消失，准入门槛不再成立，剩余积压永远滞留。
#
# 这里只加必要的最小状态与索引，不改旧迁移、不改持久表形状，备份仍为 v7：
# - ``sync_gc_candidates``（runtime）：可能失去引用的详情版本队列。日志整组
#   淘汰/快照物理删除时精确登记，维护轮按固定预算逐条复核四条真实引用；
# - ``sync_detail_refs``（runtime）：冻结投影里的跨实体详情引用（当前只有
#   accepted candidate 的 ``item_ref``），目标版本在源详情仍存在时不可回收；
# - 两条查询路径索引：按组精确聚合/整组删除、按固定版本反查日志引用
#   （写区单实体回收与 GC 复核都用 ``(owner, type, id, version)``）。
MIGRATION_9_STATEMENTS: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS sync_gc_candidates (
      owner_id TEXT NOT NULL,
      entity_type TEXT NOT NULL,
      entity_id TEXT NOT NULL,
      entity_version INTEGER NOT NULL CHECK (entity_version >= 1),
      PRIMARY KEY (owner_id, entity_type, entity_id, entity_version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_detail_refs (
      owner_id TEXT NOT NULL,
      source_type TEXT NOT NULL,
      source_id TEXT NOT NULL,
      source_version INTEGER NOT NULL CHECK (source_version >= 1),
      ref_type TEXT NOT NULL,
      ref_id TEXT NOT NULL,
      ref_version INTEGER NOT NULL CHECK (ref_version >= 1),
      created_at TEXT NOT NULL,
      PRIMARY KEY (owner_id, source_type, source_id, source_version, ref_type, ref_id, ref_version)
    )
    """,
    # GC 复核按“目标版本”反查：详情主键扫描时用它一次命中引用行。
    "CREATE INDEX IF NOT EXISTS idx_sync_detail_refs_target"
    " ON sync_detail_refs(owner_id, ref_type, ref_id, ref_version)",
    # 整组聚合（COUNT/MAX/SUM 按组精确取边界）与整组 DELETE 的实际查询路径。
    "CREATE INDEX IF NOT EXISTS idx_sync_changes_owner_group"
    " ON sync_changes(owner_id, group_id, seq)",
    # 四类引用复核（写区单实体回收、GC 队列）按固定版本反查日志，不再全扫 owner。
    "CREATE INDEX IF NOT EXISTS idx_sync_changes_owner_version"
    " ON sync_changes(owner_id, entity_type, entity_id, entity_version)",
    # 已有历史详情一次性登记：迁移前没有“刚失去日志/快照引用”的事件，只能整体
    # 入队；队列只做 INSERT OR IGNORE，之后按真实引用复核，不是盲删。
    "INSERT OR IGNORE INTO sync_gc_candidates("
    " owner_id, entity_type, entity_id, entity_version)"
    " SELECT owner_id, entity_type, entity_id, entity_version FROM sync_entity_details",
]


# —— 迁移 10：初始化完成标记 ————————————————————————————————————
# 迁移 9 只登记版本号；跨实体引用的 base64url 正文只能由 Python 从冻结投影
# 重建（见 ``details.rebuild_nested_detail_refs``）。两个步骤不是同一个原子完成
# 点：进程在“迁移 9 已提交、Python 回填未执行”之间退出时，下次启动若只看
# 迁移版本就会永久跳过回填，而迁移 9 已把全部详情登记进 GC 队列——引用索引
# 不完整时的破坏性 GC 会删掉仍被冻结投影引用的目标版本。
#
# 因此单独记录一个 runtime 完成标记：回填与标记在同一事务里完成，标记缺失就
# 重试；标记存在就不再做全库重扫。它不进入完整备份（恢复清空后重建并重写）。
MIGRATION_10_STATEMENTS: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS sync_runtime_state (
      key TEXT PRIMARY KEY,
      value TEXT NOT NULL,
      updated_at TEXT NOT NULL
    )
    """,
]


# —— 迁移 13：回执 committed_seq 允许无写去重证明的 0 ————————————
# wire 的 ``OperationReceipt.committed_seq`` 允许 >= 0；迁移 6 的 DDL 只允许
# NULL 或 >= 1。已满足的 client_entity_id ensure 与 no-op 保存不写变化日志，
# 它们的去重证明只能用“本事务已确认的 published_seq”，新库可以是 0。
#
# 只放宽这一列约束：列集合、主键、索引与所有已有行保持不变，因此持久表集
# 与完整备份 v8 的形状不变。迁移 6 的历史 DDL 不原地修改；这里用一次真实
# 的表重建（SQLite 无法就地改 CHECK），在迁移自身的单事务里完成，失败整体
# 回滚，重试从头执行。
MIGRATION_13_STATEMENTS: list[str] = [
    """
    CREATE TABLE sync_operation_receipts_v13 (
      op_id TEXT PRIMARY KEY,
      owner_id TEXT NOT NULL,
      request_hash TEXT NOT NULL CHECK (length(request_hash) = 64),
      state TEXT NOT NULL CHECK (state IN ('applied', 'conflict', 'deleted', 'invalidated', 'rejected')),
      result_json TEXT NOT NULL,
      entity_type TEXT,
      entity_id TEXT,
      entity_version INTEGER CHECK (entity_version IS NULL OR entity_version >= 1),
      committed_seq INTEGER CHECK (committed_seq IS NULL OR committed_seq >= 0),
      epoch TEXT NOT NULL,
      applied INTEGER NOT NULL CHECK (applied IN (0, 1)),
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    )
    """,
    "INSERT INTO sync_operation_receipts_v13 SELECT * FROM sync_operation_receipts",
    "DROP TABLE sync_operation_receipts",
    "ALTER TABLE sync_operation_receipts_v13 RENAME TO sync_operation_receipts",
    "CREATE INDEX IF NOT EXISTS idx_sync_receipts_entity"
    " ON sync_operation_receipts(entity_type, entity_id, committed_seq)",
]


# —— 迁移 14：稀疏快照的写前副本（B1 生产接线） ————————————————————
# T14 的稀疏快照不再在登记时复制整份投影，而是在业务**第一次**改动某身份前
# 把该身份在 H 时的旧状态冻结成一份写前副本（spec §4/§5）。表形状由原型
# （§13/§16/§17/§20）核定：
#
# - 主键 ``(snapshot_id, entity_type, entity_id)``：同一身份在每个快照里只保留
#   第一次旧状态，仅身份主键冲突时忽略插入，其它约束失败回滚；两个快照各自
#   冻结各自的 H；
# - ``image_kind`` 三态：``absent`` 只记录“H 时不存在”（不带正文），用于排除
#   H 之后新建的身份；``active`` 保存旧 outerV + 内联投影/hash + 外置详情字节
#   提示；``deleted`` 保存无正文墓碑（重建删除证明）；
# - ``detail_ref`` 不落库：它由 ``(type, id, outerV)`` 唯一决定，读页时计算；
# - 三条索引分别服务分页（父内按 image_kind 分相、再按身份键集）、GC 反查
#   （按完整身份反查仍存在的旧副本，含失效/过期父）、以及 registry 墓碑的
#   窄索引（计数/墓碑分页不读全部 registry 正文）。
#
# ``sync_snapshots.storage_kind`` 默认 ``materialized``，旧物化快照行保持原语义；
# 只有稀疏登记路径显式写 ``sparse``。改本迁移只能追加新迁移号，不能原地改 6–13。
MIGRATION_14_STATEMENTS: list[str] = [
    "ALTER TABLE sync_snapshots ADD COLUMN storage_kind TEXT NOT NULL"
    " DEFAULT 'materialized' CHECK (storage_kind IN ('materialized','sparse'))",
    """
    CREATE TABLE IF NOT EXISTS sync_snapshot_preimages (
      snapshot_id TEXT NOT NULL REFERENCES sync_snapshots(snapshot_id) ON DELETE CASCADE,
      entity_type TEXT NOT NULL,
      entity_id TEXT NOT NULL,
      image_kind TEXT NOT NULL CHECK (image_kind IN ('absent', 'active', 'deleted')),
      entity_version INTEGER CHECK (entity_version IS NULL OR entity_version >= 1),
      projection_json TEXT,
      projection_hash TEXT CHECK (projection_hash IS NULL OR length(projection_hash) = 64),
      tombstone_json TEXT,
      detail_bytes INTEGER NOT NULL DEFAULT 0 CHECK (detail_bytes >= 0),
      captured_at TEXT NOT NULL,
      PRIMARY KEY (snapshot_id, entity_type, entity_id),
      CHECK (
        (image_kind = 'absent'
          AND entity_version IS NULL
          AND projection_json IS NULL
          AND projection_hash IS NULL
          AND tombstone_json IS NULL
          AND detail_bytes = 0)
        OR (image_kind = 'active'
          AND entity_version IS NOT NULL
          AND projection_hash IS NOT NULL
          AND tombstone_json IS NULL)
        OR (image_kind = 'deleted'
          AND entity_version IS NOT NULL
          AND projection_json IS NULL
          AND projection_hash IS NULL
          AND tombstone_json IS NOT NULL
          AND detail_bytes = 0)
      )
    )
    """,
    # 分页：父内先按副本相（absent/active/deleted 由 B2 合并视图排序）再按身份
    # 键集推进；不用 OFFSET。
    "CREATE INDEX IF NOT EXISTS idx_sync_preimages_page"
    " ON sync_snapshot_preimages(snapshot_id, image_kind, entity_type, entity_id)",
    # GC 反查：详情回收按完整身份 (type, id, version) 命中“仍在保护正文”的
    # 旧副本；部分索引只覆盖真正带外置详情的活动副本，避免把 absent/墓碑也
    # 卷进索引。
    "CREATE INDEX IF NOT EXISTS idx_sync_preimages_ref"
    " ON sync_snapshot_preimages(entity_type, entity_id, entity_version, snapshot_id)"
    " WHERE image_kind = 'active' AND detail_bytes > 0",
    # registry 墓碑的窄索引：墓碑计数/分页只看有无墓碑，不把正文列读进扫描。
    "CREATE INDEX IF NOT EXISTS idx_sync_registry_tombstone"
    " ON sync_entity_registry(owner_id, entity_type, entity_id)"
    " WHERE tombstone_json IS NOT NULL",
]


# —— 迁移 15：current 版本的预期详情字节事实 ————————————————————————
# 稀疏快照不复制正文：H 时的 current 投影靠 ``sync_projection`` + 写前副本重建，
# 详情的“有没有正文/多少字节”原先只能从 ``sync_entity_details`` 的**当前行**
# 推断。那一行在注册之后可能被维护/主动清除/失效路径删除，于是同一行既可能
# 表示“H 时本来没有详情”，也可能表示“H 时有详情、后来丢了”——用
# ``COALESCE(d.detail_bytes, 0)`` 会把后者静默写成 0，complete 假成功
# （root 独审反例）。
#
# 这张窄 runtime 表只保存“current 身份/版本对应的预期详情字节”这一事实：
# - 每个 ``sync_projection`` 行有且只有一行同版本预期（主键去掉版本，替换时
#   覆盖，删除投影时同事务删除）；
# - 由 projection 写入/替换/删除的真实入口（journal.record、bootstrap 的
#   ``baseline``）在同一业务事务维护，不新增扫描；
# - 首次迁移与备份恢复各回填一次，普通重启保留（不在启动时重扫）。
#
# 它是派生状态而不是新的业务事实：不进入完整备份（运行时表），不改写 6–14。
MIGRATION_15_STATEMENTS: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS sync_detail_expectations (
      owner_id TEXT NOT NULL,
      entity_type TEXT NOT NULL,
      entity_id TEXT NOT NULL,
      entity_version INTEGER NOT NULL CHECK (entity_version >= 1),
      detail_bytes INTEGER NOT NULL CHECK (detail_bytes >= 0),
      PRIMARY KEY (owner_id, entity_type, entity_id)
    )
    """,
    # 一次性回填：迁移前已存在的 current 投影按当时的固定版本详情记录事实。
    # 详情行已经缺失的旧行只能记 0（那时没有更早的事实来源）；迁移之后任何
    # 缺失/版本错配都由读侧明确失败，不再静默变 0。
    """
    INSERT INTO sync_detail_expectations(
      owner_id, entity_type, entity_id, entity_version, detail_bytes
    )
    SELECT p.owner_id, p.entity_type, p.entity_id, p.entity_version,
           COALESCE(d.detail_bytes, 0)
    FROM sync_projection p
    LEFT JOIN sync_entity_details d
      ON d.owner_id = p.owner_id AND d.entity_type = p.entity_type
     AND d.entity_id = p.entity_id AND d.entity_version = p.entity_version
    """,
]


# —— 迁移 16：冷初始化的同库 stage 表（T14 B1） ——————————————————————
# 冷基线不再写 active 七表：它先把基线分批构建到 7 张与 active **同库异名**的
# ``sync_stage_*`` 表，发布（B2）在一个事务里完成“名字交换 + 终态 CAS”。因此
# 外部任何时刻只能看到旧的未 ready 图像或完整的新图像，没有中间态；崩溃/期限/
# epoch 变化只留下可被下次持有效认领的构建分批清理的 stage 残留。
#
# - 列/PK/CHECK 与同源 active 表逐字相同（registry 的 ``tombstone_json`` 是
#   迁移 7 追加列，这里按最终列序内联），换名后形状不退化；
# - 索引列签名与 active 的 ``idx_sync_*`` 相同，但使用独立名字：换名后 active
#   会带另一族索引名，健康检查必须按 ``PRAGMA index_info`` 的列签名判断，不能
#   按名字判断；两族索引在构建期始终存在，``CREATE INDEX`` 永不进发布事务。
# - 不加 FK/触发器/新状态表：认领、阶段、H 与计数用既有
#   ``sync_runtime_state['cold_bootstrap']`` 键（runtime，恢复清空）。
MIGRATION_16_STATEMENTS: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS sync_stage_entity_registry (
      owner_id TEXT NOT NULL,
      entity_type TEXT NOT NULL,
      entity_id TEXT NOT NULL,
      entity_version INTEGER NOT NULL CHECK (entity_version >= 1),
      lifecycle TEXT NOT NULL,
      diary_date TEXT,
      diary_generation INTEGER CHECK (diary_generation IS NULL OR diary_generation >= 1),
      committed_seq INTEGER CHECK (committed_seq IS NULL OR committed_seq >= 1),
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL,
      tombstone_json TEXT,
      PRIMARY KEY (owner_id, entity_type, entity_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sync_stage_registry_owner"
    " ON sync_stage_entity_registry(owner_id, entity_type)",
    "CREATE INDEX IF NOT EXISTS idx_sync_stage_registry_tombstone"
    " ON sync_stage_entity_registry(owner_id, entity_type, entity_id)"
    " WHERE tombstone_json IS NOT NULL",
    """
    CREATE TABLE IF NOT EXISTS sync_stage_projection (
      owner_id TEXT NOT NULL,
      entity_type TEXT NOT NULL,
      entity_id TEXT NOT NULL,
      entity_version INTEGER NOT NULL CHECK (entity_version >= 1),
      lifecycle TEXT NOT NULL,
      projection_json TEXT,
      projection_hash TEXT CHECK (projection_hash IS NULL OR length(projection_hash) = 64),
      committed_seq INTEGER NOT NULL CHECK (committed_seq >= 1),
      updated_at TEXT NOT NULL,
      PRIMARY KEY (owner_id, entity_type, entity_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sync_stage_projection_owner"
    " ON sync_stage_projection(owner_id, entity_type, entity_id)",
    """
    CREATE TABLE IF NOT EXISTS sync_stage_entity_details (
      owner_id TEXT NOT NULL,
      entity_type TEXT NOT NULL,
      entity_id TEXT NOT NULL,
      entity_version INTEGER NOT NULL CHECK (entity_version >= 1),
      lifecycle TEXT NOT NULL,
      detail_json TEXT NOT NULL,
      detail_bytes INTEGER NOT NULL CHECK (detail_bytes >= 0),
      detail_hash TEXT NOT NULL CHECK (length(detail_hash) = 64),
      captured_at TEXT NOT NULL,
      PRIMARY KEY (owner_id, entity_type, entity_id, entity_version)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sync_stage_details_entity"
    " ON sync_stage_entity_details(owner_id, entity_type, entity_id)",
    """
    CREATE TABLE IF NOT EXISTS sync_stage_entity_sources (
      owner_id TEXT NOT NULL,
      entity_type TEXT NOT NULL,
      entity_id TEXT NOT NULL,
      entity_version INTEGER NOT NULL CHECK (entity_version >= 1),
      source_type TEXT NOT NULL,
      source_id TEXT NOT NULL,
      PRIMARY KEY (owner_id, entity_type, entity_id, entity_version, source_type, source_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sync_stage_sources_source"
    " ON sync_stage_entity_sources(owner_id, source_type, source_id)",
    """
    CREATE TABLE IF NOT EXISTS sync_stage_detail_refs (
      owner_id TEXT NOT NULL,
      source_type TEXT NOT NULL,
      source_id TEXT NOT NULL,
      source_version INTEGER NOT NULL CHECK (source_version >= 1),
      ref_type TEXT NOT NULL,
      ref_id TEXT NOT NULL,
      ref_version INTEGER NOT NULL CHECK (ref_version >= 1),
      created_at TEXT NOT NULL,
      PRIMARY KEY (owner_id, source_type, source_id, source_version, ref_type, ref_id, ref_version)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sync_stage_detail_refs_target"
    " ON sync_stage_detail_refs(owner_id, ref_type, ref_id, ref_version)",
    """
    CREATE TABLE IF NOT EXISTS sync_stage_detail_expectations (
      owner_id TEXT NOT NULL,
      entity_type TEXT NOT NULL,
      entity_id TEXT NOT NULL,
      entity_version INTEGER NOT NULL CHECK (entity_version >= 1),
      detail_bytes INTEGER NOT NULL CHECK (detail_bytes >= 0),
      PRIMARY KEY (owner_id, entity_type, entity_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_stage_date_generations (
      owner_id TEXT NOT NULL,
      diary_date TEXT NOT NULL,
      generation INTEGER NOT NULL CHECK (generation >= 1),
      entity_id TEXT,
      updated_at TEXT NOT NULL,
      PRIMARY KEY (owner_id, diary_date)
    )
    """,
]
