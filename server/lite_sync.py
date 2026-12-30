"""离线副库（plugin-boards.db）向桌面主库（pensieve.db）的启动静默对账与幂等合入。

设计不变量：
1. 只读打开副库（``mode=ro``），绝不与外部仍在运行的 Claude Code / Codex MCP 进程争抢写锁，也不物理删除副库文件；
2. 权威同步账本（``lite_sync_ledger`` / ``lite_sync_doc_map`` / ``lite_sync_unresolved_refs`` / ``lite_sync_conflicts``）随主库事务同提交并纳入完整备份；旧副库升级获得稳定 ``store_id`` 时须核验旧来源键、画板 ID、检查点集合与目标归属后原子迁移，证据不足绝不按路径或画板 ID 盲目合并（C1）；
3. 检查点导入按来源保存顺序（``save_seq`` / ``rowid``）重建并写入单调 ``logical_seq``，保留原始 ``created_at`` 展示，时钟回拨不导致正文与活动图分离（C2）；
4. 双端并发修改时保留桌面正文与桌面活动图，副库检查点落入待处理归档分支并持久化至 ``lite_sync_conflicts``，支持启动提示、跨重启查询与原子解决；自动趋同须同时校验正文与图状态（C3）；
5. 写事务内重新核对账本版本、删除标记与目标存在性，与计划前置状态不一致则放弃提交并重算计划，保持附件提取在事务外（C4）；
6. 增量加载按画板与待处理 ID 分批读取大字段并核对来源版本一致性，避免拉取全量历史正文与附件后再在 Python 过滤（C8）。
"""

from __future__ import annotations

import base64
from collections.abc import Iterable
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
from typing import Any, Literal
from urllib.parse import quote

from . import inbox_extract
from .inbox import find_or_ingest_document, normalize_safe_source_path, validate_timestamp
from .lite_sync_conflicts import (
    BoardMergeDecision,
    LiteConflictError,
    LiteConflictNotFound,
    batch_load_doc_contents_in_tx,
    board_content_digest,
    build_lite_conflict_preview,
    build_lossless_union_graph,
    collect_needed_target_doc_ids,
    count_open_lite_sync_conflicts,
    evaluate_board_merge_decision,
    extract_graph_lite_doc_ids,
    graph_matches_digest,
    graph_state_digest,
    list_lite_sync_conflicts,
    load_open_conflict_in_tx,
    parse_graph_json_safe,
    preserve_desktop_ui_fields,
    resolve_auto_converged_conflicts_in_tx,
    resolve_lite_sync_conflict,
    rewrite_graph_doc_ids,
    upsert_open_conflict_in_tx,
)
from .lite_sync_identity import (
    StoreIdentityInfo,
    evaluate_legacy_identity_migration,
    find_duplicate_lite_board_candidates,
    load_legacy_migration_inputs,
    migrate_legacy_store_identity_in_tx,
    parse_str_id_set,
    resolve_store_identity,
)
from .memory.profile_kb import set_knowledge_document_mode
from .memory.reference_store import attach_reference_to_node
from .personal import now_iso
from .schema import SchemaError
from .thinking_graph import (
    next_checkpoint_logical_seq,
    normalize_graph_state,
    select_latest_active_checkpoint_row,
)

logger = logging.getLogger(__name__)

MAX_LITE_DB_BYTES = 512 * 1024 * 1024
TEXT_EXTENSIONS = frozenset({".md", ".markdown", ".txt", ".tex", ".rst", ".json"})
MAX_REPLAN_ATTEMPTS = 4
CKPT_BATCH_SIZE = 200
REF_BATCH_SIZE = 100

__all__ = [
    "BoardLedgerState",
    "BoardSyncDecision",
    "LiteConflictError",
    "LiteConflictNotFound",
    "SourceBoardSnapshot",
    "build_lite_conflict_preview",
    "build_lossless_union_graph",
    "count_open_lite_sync_conflicts",
    "discover_lite_store_paths",
    "find_duplicate_lite_board_candidates",
    "list_lite_sync_conflicts",
    "plan_board_sync",
    "resolve_lite_sync_conflict",
    "sync_lite_stores_to_db",
]


class _StaleSyncPlanError(RuntimeError):
    """写事务内复核发现账本版本、删除状态或目标存在性与规划时不一致。"""


class _SourceSnapshotChangedError(RuntimeError):
    """扫描快照与加载详情之间，外部进程更新了副库同一画板的版本。"""


@dataclass(frozen=True)
class _LedgerCapabilities:
    has_v27_ledger: bool
    has_v28_cols: bool
    has_v29_cols: bool
    has_unresolved_table: bool
    has_conflicts_table: bool
    has_ckpt_logical_seq: bool


@dataclass(frozen=True)
class BoardLedgerState:
    target_board_id: str
    last_updated_at: str
    imported_ckpt_ids: frozenset[str]
    imported_ref_ids: frozenset[str]
    observed_ckpt_ids: frozenset[str]
    observed_ref_ids: frozenset[str]
    suppressed_ckpt_ids: frozenset[str]
    suppressed_ref_ids: frozenset[str]
    last_source_version: int
    last_source_digest: str
    last_target_digest: str
    deleted_at: str | None
    from_db: bool
    legacy_unscoped: bool = False
    last_source_graph_digest: str = ""
    last_target_graph_digest: str = ""
    ledger_updated_at: str = ""


@dataclass(frozen=True)
class SourceBoardSnapshot:
    store_key: str
    source_board_id: str
    created_at: str
    updated_at: str
    content_version: int
    has_content_version_col: bool
    ckpt_ids: tuple[str, ...]
    ref_ids: tuple[str, ...]
    synth_fallback: dict[str, Any] | None
    inline_source_digest: str = ""


@dataclass(frozen=True)
class BoardSyncDecision:
    action: Literal[
        "skip",
        "backfill_ledger_only",
        "record_deleted_advance",
        "check_conflict_convergence",
        "conflict_legacy_ownership",
        "sync_work",
    ]
    pending_ckpt_ids: tuple[str, ...] = ()
    pending_ref_ids: tuple[str, ...] = ()
    has_resolvable_repairs: bool = False
    source_meta_advanced: bool = False
    is_deleted_state: bool = False
    effective_suppressed_ckpts: frozenset[str] = field(default_factory=frozenset)
    effective_suppressed_refs: frozenset[str] = field(default_factory=frozenset)
    reason: str = ""


@dataclass(frozen=True)
class _PreparedRef:
    ref_id: str
    lite_doc_id: str
    node_id: str
    role: str
    title: str
    content: str
    kb_mode: str
    source_path: str | None
    anchor_quote: str | None
    anchor_start: int | None
    anchor_end: int | None


@dataclass
class _BoardCommitOutcome:
    target_board_id: str
    boards_created: int = 0
    boards_updated: int = 0
    checkpoints_imported: int = 0
    checkpoints_repaired: int = 0
    references_imported: int = 0
    ingested_any_doc: bool = False
    errors: list[str] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    imported_ckpt_ids: set[str] = field(default_factory=set)
    imported_ref_ids: set[str] = field(default_factory=set)
    observed_ckpt_ids: set[str] = field(default_factory=set)
    observed_ref_ids: set[str] = field(default_factory=set)
    suppressed_ckpt_ids: set[str] = field(default_factory=set)
    suppressed_ref_ids: set[str] = field(default_factory=set)
    doc_map: dict[str, str] = field(default_factory=dict)
    last_updated_at: str = ""
    deleted_at: str | None = None
    ledger_written: bool = False


def _safe_str(raw: Any, max_len: int, *, default: str = "") -> str:
    if not isinstance(raw, str):
        return default
    cleaned = raw.replace("\0", "").strip()
    return cleaned[:max_len] if cleaned else default


def _safe_body(raw: Any, max_len: int = 50_000) -> str:
    if not isinstance(raw, str):
        return ""
    return raw.replace("\0", "")[:max_len]


def _safe_optional_tag(raw: Any, max_len: int = 40) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.replace("\0", "").strip()
    return cleaned[:max_len] if cleaned else None


def _safe_timestamp(raw: Any, fallback: str) -> str:
    if isinstance(raw, str) and raw.strip():
        candidate = raw.strip()
        try:
            validate_timestamp(candidate)
            return candidate
        except SchemaError:
            pass
    return fallback


def _board_content_digest(
    *,
    title: str,
    body: str,
    mood: str | None,
    energy: str | None,
) -> str:
    return board_content_digest(title=title, body=body, mood=mood, energy=energy)


def _temp_root_candidates() -> tuple[Path, ...]:
    raw_roots = [tempfile.gettempdir()]
    if os.name == "posix":
        raw_roots.extend(["/tmp", "/private/tmp"])
    roots: list[Path] = []
    for raw in raw_roots:
        try:
            resolved = Path(raw).resolve()
        except OSError:
            continue
        if resolved not in roots:
            roots.append(resolved)
    return tuple(roots)


def _is_temp_test_path(path: Path) -> bool:
    """判断路径是否位于系统临时目录或 pytest 沙箱内。"""
    raw_path = path.expanduser()
    raw_parts_lower = {p.lower() for p in raw_path.parts}
    if any(p.startswith("pytest-of-") or p.startswith("pensieve-tests-") for p in raw_parts_lower):
        return True
    try:
        resolved = raw_path.resolve()
    except OSError:
        return True
    for tmp_root in _temp_root_candidates():
        try:
            if resolved == tmp_root or resolved.is_relative_to(tmp_root):
                return True
        except ValueError:
            continue
    resolved_parts_lower = {p.lower() for p in resolved.parts}
    return any(
        p.startswith("pytest-of-") or p.startswith("pensieve-tests-")
        for p in resolved_parts_lower
    )


def _is_temp_test_data_dir(data_dir: Path) -> bool:
    """隔离单元测试与冒烟测试的临时目录，避免未显式指定注册表时误扫开发者本机 ~/.pensieve。"""
    if os.environ.get("PENSIEVE_SMOKE_TEST") == "1":
        return True
    return _is_temp_test_path(data_dir)


def discover_lite_store_paths(db: Any) -> list[Path]:
    """按显式配置或本机默认登记表发现所有待扫描的 plugin-boards.db 文件。"""
    explicit_reg = os.environ.get("PENSIEVE_LITE_REGISTRY_PATH", "").strip()
    explicit_plugin_data = os.environ.get("PENSIEVE_PLUGIN_DATA", "").strip()
    is_explicit_override = bool(explicit_reg or explicit_plugin_data)
    candidates: list[Path] = []

    if is_explicit_override:
        if explicit_reg:
            candidates.extend(_read_registry_paths(Path(explicit_reg).expanduser()))
        if explicit_plugin_data:
            candidates.append(Path(explicit_plugin_data).expanduser() / "plugin-boards.db")
    else:
        db_path = Path(getattr(db, "path", "")).expanduser()
        if not str(db_path) or _is_temp_test_data_dir(db_path.parent):
            return []
        home = Path.home()
        for reg_candidate in _read_registry_paths(home / ".pensieve" / "lite-stores.json"):
            # 防御默认用户登记表中残存的临时目录 / pytest 副库，严禁同步回真实主库
            if _is_temp_test_path(reg_candidate):
                continue
            candidates.append(reg_candidate)
        candidates.append(home / ".pensieve" / "plugin-boards.db")
        candidates.append(home / ".gemini" / "antigravity" / "plugin_data" / "pensieve" / "plugin-boards.db")

    valid_paths: list[Path] = []
    seen: set[str] = set()
    for path in candidates:
        try:
            if not path.exists() or path.is_symlink() or not path.is_file():
                continue
            stat = path.stat()
            if stat.st_size <= 0 or stat.st_size > MAX_LITE_DB_BYTES:
                continue
            resolved = path.resolve()
        except OSError:
            continue
        if not is_explicit_override and _is_temp_test_path(resolved):
            continue
        key = str(resolved)
        if key not in seen:
            seen.add(key)
            valid_paths.append(resolved)
    return valid_paths


def _read_registry_paths(reg_file: Path) -> list[Path]:
    if not reg_file.is_file():
        return []
    try:
        payload = json.loads(reg_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    raw_stores = payload.get("stores") if isinstance(payload, dict) else None
    if not isinstance(raw_stores, list):
        return []
    out: list[Path] = []
    for item in raw_stores:
        if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip():
            out.append(Path(item["path"].strip()).expanduser())
    return out


def _default_state_path(db: Any) -> Path:
    return Path(db.path).resolve().parent / "lite-sync-state.json"


def _load_sync_state(path: Path) -> tuple[dict[str, Any], str | None]:
    """读取可选 JSON 进度镜像；破损时返回诊断说明，不影响 SQLite 权威账本。"""
    empty: dict[str, Any] = {"version": 3, "boards": {}, "doc_map": {}, "store_doc_maps": {}}
    if not path.is_file():
        return empty, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return empty, f"state_file_read: {type(exc).__name__}"
    if not isinstance(data, dict):
        return empty, "state_file_read: invalid_root"
    boards = data.get("boards") if isinstance(data.get("boards"), dict) else {}
    doc_map = data.get("doc_map") if isinstance(data.get("doc_map"), dict) else {}
    raw_scoped = data.get("store_doc_maps") if isinstance(data.get("store_doc_maps"), dict) else {}
    store_doc_maps: dict[str, dict[str, str]] = {}
    for sk, mapping in raw_scoped.items():
        if isinstance(sk, str) and isinstance(mapping, dict):
            store_doc_maps[sk] = {
                str(k): str(v) for k, v in mapping.items() if isinstance(k, str) and isinstance(v, str)
            }
    return {
        "version": 3,
        "boards": boards,
        "doc_map": {str(k): str(v) for k, v in doc_map.items() if isinstance(k, str) and isinstance(v, str)},
        "store_doc_maps": store_doc_maps,
    }, None


def _save_sync_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(raw)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _open_readonly_sqlite(db_file: Path) -> sqlite3.Connection:
    posix_path = db_file.as_posix()
    encoded = quote(posix_path, safe="/:")
    uri = f"file:{encoded}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=3.0)
    conn.row_factory = sqlite3.Row
    return conn


def _resolve_store_key(store_path: Path, lite_conn: sqlite3.Connection, tables: set[str]) -> str:
    """兼容旧调用方：返回推导后的 store_key。"""
    return resolve_store_identity(store_path, lite_conn, tables).store_key


def _ledger_capabilities(db: Any) -> _LedgerCapabilities:
    with db._lock:
        tables = {
            str(r[0])
            for r in db._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name IN ('lite_sync_ledger', 'lite_sync_doc_map', 'lite_sync_unresolved_refs', 'lite_sync_conflicts')"
            ).fetchall()
        }
        has_base = {"lite_sync_ledger", "lite_sync_doc_map"} <= tables
        has_v28_cols = False
        has_v29_cols = False
        if has_base:
            cols = {str(r[1]) for r in db._conn.execute("PRAGMA table_info(lite_sync_ledger)").fetchall()}
            has_v28_cols = {
                "observed_ckpt_ids_json",
                "observed_ref_ids_json",
                "suppressed_ckpt_ids_json",
                "suppressed_ref_ids_json",
                "last_source_version",
                "last_source_digest",
                "last_target_digest",
            } <= cols
            has_v29_cols = has_v28_cols and {"last_source_graph_digest", "last_target_graph_digest"} <= cols
        ckpt_cols = {
            str(r[1]) for r in db._conn.execute("PRAGMA table_info(thought_checkpoints)").fetchall()
        }
    return _LedgerCapabilities(
        has_v27_ledger=has_base,
        has_v28_cols=has_v28_cols,
        has_v29_cols=has_v29_cols,
        has_unresolved_table="lite_sync_unresolved_refs" in tables,
        has_conflicts_table="lite_sync_conflicts" in tables,
        has_ckpt_logical_seq="logical_seq" in ckpt_cols,
    )


def _read_ledger_row_in_tx(
    conn: sqlite3.Connection,
    *,
    caps: _LedgerCapabilities,
    store_key: str,
    source_board_id: str,
) -> sqlite3.Row | None:
    if not caps.has_v27_ledger:
        return None
    if caps.has_v29_cols:
        return conn.execute(
            """
            SELECT store_key, source_board_id, target_board_id, last_updated_at,
                   imported_ckpt_ids_json, imported_ref_ids_json,
                   observed_ckpt_ids_json, observed_ref_ids_json,
                   suppressed_ckpt_ids_json, suppressed_ref_ids_json,
                   last_source_version, last_source_digest, last_target_digest,
                   last_source_graph_digest, last_target_graph_digest,
                   deleted_at, updated_at
            FROM lite_sync_ledger
            WHERE store_key = ? AND source_board_id = ?
            LIMIT 1
            """,
            (store_key, source_board_id),
        ).fetchone()
    if caps.has_v28_cols:
        return conn.execute(
            """
            SELECT store_key, source_board_id, target_board_id, last_updated_at,
                   imported_ckpt_ids_json, imported_ref_ids_json,
                   observed_ckpt_ids_json, observed_ref_ids_json,
                   suppressed_ckpt_ids_json, suppressed_ref_ids_json,
                   last_source_version, last_source_digest, last_target_digest,
                   deleted_at, updated_at
            FROM lite_sync_ledger
            WHERE store_key = ? AND source_board_id = ?
            LIMIT 1
            """,
            (store_key, source_board_id),
        ).fetchone()
    return conn.execute(
        """
        SELECT store_key, source_board_id, target_board_id, last_updated_at,
               imported_ckpt_ids_json, imported_ref_ids_json, deleted_at, updated_at
        FROM lite_sync_ledger
        WHERE store_key = ? AND source_board_id = ?
        LIMIT 1
        """,
        (store_key, source_board_id),
    ).fetchone()


def _ledger_state_from_row(
    row: sqlite3.Row,
    *,
    caps: _LedgerCapabilities,
) -> BoardLedgerState:
    imported_ckpts = parse_str_id_set(row["imported_ckpt_ids_json"])
    imported_refs = parse_str_id_set(row["imported_ref_ids_json"])
    if caps.has_v28_cols:
        observed_ckpts = parse_str_id_set(row["observed_ckpt_ids_json"]) | imported_ckpts
        observed_refs = parse_str_id_set(row["observed_ref_ids_json"]) | imported_refs
        suppressed_ckpts = parse_str_id_set(row["suppressed_ckpt_ids_json"])
        suppressed_refs = parse_str_id_set(row["suppressed_ref_ids_json"])
        last_source_version = int(row["last_source_version"] or 0)
        last_source_digest = str(row["last_source_digest"] or "")
        last_target_digest = str(row["last_target_digest"] or "")
    else:
        observed_ckpts = imported_ckpts
        observed_refs = imported_refs
        suppressed_ckpts = imported_ckpts if row["deleted_at"] else frozenset()
        suppressed_refs = imported_refs if row["deleted_at"] else frozenset()
        last_source_version = 0
        last_source_digest = ""
        last_target_digest = ""
    last_source_graph_digest = str(row["last_source_graph_digest"] or "") if caps.has_v29_cols else ""
    last_target_graph_digest = str(row["last_target_graph_digest"] or "") if caps.has_v29_cols else ""
    return BoardLedgerState(
        target_board_id=str(row["target_board_id"]),
        last_updated_at=str(row["last_updated_at"] or ""),
        imported_ckpt_ids=imported_ckpts,
        imported_ref_ids=imported_refs,
        observed_ckpt_ids=observed_ckpts,
        observed_ref_ids=observed_refs,
        suppressed_ckpt_ids=suppressed_ckpts,
        suppressed_ref_ids=suppressed_refs,
        last_source_version=last_source_version,
        last_source_digest=last_source_digest,
        last_target_digest=last_target_digest,
        deleted_at=row["deleted_at"],
        from_db=True,
        legacy_unscoped=False,
        last_source_graph_digest=last_source_graph_digest,
        last_target_graph_digest=last_target_graph_digest,
        ledger_updated_at=str(row["updated_at"] or ""),
    )


def _ledger_state_from_json_fallback(
    *,
    store_key: str,
    source_board_id: str,
    json_boards_state: dict[str, Any],
) -> BoardLedgerState | None:
    scoped_entry = json_boards_state.get(f"{store_key}::{source_board_id}")
    if isinstance(scoped_entry, dict):
        imported_ckpts = parse_str_id_set(scoped_entry.get("imported_ckpt_ids"))
        imported_refs = parse_str_id_set(scoped_entry.get("imported_ref_ids"))
        observed_ckpts = parse_str_id_set(scoped_entry.get("observed_ckpt_ids")) | imported_ckpts
        observed_refs = parse_str_id_set(scoped_entry.get("observed_ref_ids")) | imported_refs
        suppressed_ckpts = parse_str_id_set(scoped_entry.get("suppressed_ckpt_ids"))
        suppressed_refs = parse_str_id_set(scoped_entry.get("suppressed_ref_ids"))
        return BoardLedgerState(
            target_board_id=str(scoped_entry.get("target_board_id") or source_board_id),
            last_updated_at=str(scoped_entry.get("last_updated_at") or ""),
            imported_ckpt_ids=imported_ckpts,
            imported_ref_ids=imported_refs,
            observed_ckpt_ids=observed_ckpts,
            observed_ref_ids=observed_refs,
            suppressed_ckpt_ids=suppressed_ckpts,
            suppressed_ref_ids=suppressed_refs,
            last_source_version=int(scoped_entry.get("last_source_version") or 0),
            last_source_digest=str(scoped_entry.get("last_source_digest") or ""),
            last_target_digest=str(scoped_entry.get("last_target_digest") or ""),
            deleted_at=None,
            from_db=False,
            legacy_unscoped=False,
        )

    unscoped_entry = json_boards_state.get(source_board_id)
    if isinstance(unscoped_entry, dict):
        imported_ckpts = parse_str_id_set(unscoped_entry.get("imported_ckpt_ids"))
        imported_refs = parse_str_id_set(unscoped_entry.get("imported_ref_ids"))
        return BoardLedgerState(
            target_board_id=str(unscoped_entry.get("target_board_id") or source_board_id),
            last_updated_at=str(unscoped_entry.get("last_updated_at") or ""),
            imported_ckpt_ids=imported_ckpts,
            imported_ref_ids=imported_refs,
            observed_ckpt_ids=imported_ckpts,
            observed_ref_ids=imported_refs,
            suppressed_ckpt_ids=frozenset(),
            suppressed_ref_ids=frozenset(),
            last_source_version=0,
            last_source_digest="",
            last_target_digest="",
            deleted_at=None,
            from_db=False,
            legacy_unscoped=True,
        )
    return None


@dataclass
class _StoreSyncPreload:
    """单副库增量规划阶段的批量只读预载快照（消除 _attempt==0 时的 5B 次主库查询风暴）。"""

    ledgers_by_source: dict[str, BoardLedgerState]
    existing_target_ids: set[str]
    other_store_owned_targets: set[str]
    unresolved_by_source: dict[str, set[str]]
    open_both_modified_sources: set[str]


def _preload_store_sync_context(
    db: Any,
    *,
    store_key: str,
    snapshots: list[SourceBoardSnapshot],
    json_boards_state: dict[str, Any],
    caps: _LedgerCapabilities,
) -> _StoreSyncPreload:
    ledgers_by_source: dict[str, BoardLedgerState] = {}
    existing_target_ids: set[str] = set()
    other_store_owned_targets: set[str] = set()
    unresolved_by_source: dict[str, set[str]] = {}
    open_both_modified_sources: set[str] = set()

    if not snapshots:
        return _StoreSyncPreload(
            ledgers_by_source=ledgers_by_source,
            existing_target_ids=existing_target_ids,
            other_store_owned_targets=other_store_owned_targets,
            unresolved_by_source=unresolved_by_source,
            open_both_modified_sources=open_both_modified_sources,
        )

    snap_ctx = db.read_snapshot() if hasattr(db, "read_snapshot") else db._lock
    with snap_ctx:
        if caps.has_v27_ledger:
            if caps.has_v29_cols:
                select_cols = (
                    "store_key, source_board_id, target_board_id, last_updated_at, "
                    "imported_ckpt_ids_json, imported_ref_ids_json, "
                    "observed_ckpt_ids_json, observed_ref_ids_json, "
                    "suppressed_ckpt_ids_json, suppressed_ref_ids_json, "
                    "last_source_version, last_source_digest, last_target_digest, "
                    "last_source_graph_digest, last_target_graph_digest, "
                    "deleted_at, updated_at"
                )
            elif caps.has_v28_cols:
                select_cols = (
                    "store_key, source_board_id, target_board_id, last_updated_at, "
                    "imported_ckpt_ids_json, imported_ref_ids_json, "
                    "observed_ckpt_ids_json, observed_ref_ids_json, "
                    "suppressed_ckpt_ids_json, suppressed_ref_ids_json, "
                    "last_source_version, last_source_digest, last_target_digest, "
                    "deleted_at, updated_at"
                )
            else:
                select_cols = (
                    "store_key, source_board_id, target_board_id, last_updated_at, "
                    "imported_ckpt_ids_json, imported_ref_ids_json, deleted_at, updated_at"
                )
            for row in db._conn.execute(
                f"SELECT {select_cols} FROM lite_sync_ledger WHERE store_key = ?",
                (store_key,),
            ).fetchall():
                ledgers_by_source[str(row["source_board_id"])] = _ledger_state_from_row(row, caps=caps)

        json_fallback_targets: list[str] = []
        for snap in snapshots:
            if snap.source_board_id not in ledgers_by_source:
                fb = _ledger_state_from_json_fallback(
                    store_key=store_key,
                    source_board_id=snap.source_board_id,
                    json_boards_state=json_boards_state,
                )
                if fb is not None:
                    ledgers_by_source[snap.source_board_id] = fb
                    json_fallback_targets.append(fb.target_board_id)

        candidate_targets = list(dict.fromkeys(ld.target_board_id for ld in ledgers_by_source.values()))
        for offset in range(0, len(candidate_targets), 400):
            batch = candidate_targets[offset : offset + 400]
            placeholders = ",".join("?" for _ in batch)
            rows = db._conn.execute(
                f"SELECT board_id FROM thinking_boards WHERE board_id IN ({placeholders})",
                batch,
            ).fetchall()
            existing_target_ids.update(str(r["board_id"]) for r in rows)

        if caps.has_v27_ledger and json_fallback_targets:
            uniq_fb_targets = list(dict.fromkeys(json_fallback_targets))
            for offset in range(0, len(uniq_fb_targets), 400):
                batch = uniq_fb_targets[offset : offset + 400]
                placeholders = ",".join("?" for _ in batch)
                rows = db._conn.execute(
                    f"SELECT DISTINCT target_board_id FROM lite_sync_ledger "
                    f"WHERE target_board_id IN ({placeholders}) AND store_key <> ?",
                    [*batch, store_key],
                ).fetchall()
                other_store_owned_targets.update(str(r["target_board_id"]) for r in rows)

        if caps.has_unresolved_table:
            for row in db._conn.execute(
                "SELECT source_board_id, lite_doc_id FROM lite_sync_unresolved_refs "
                "WHERE store_key = ? AND repaired_ckpt_id IS NULL",
                (store_key,),
            ).fetchall():
                sbid = str(row["source_board_id"] or "")
                lid = str(row["lite_doc_id"] or "")
                if sbid and lid:
                    unresolved_by_source.setdefault(sbid, set()).add(lid)

        if caps.has_conflicts_table:
            for row in db._conn.execute(
                "SELECT DISTINCT source_board_id FROM lite_sync_conflicts "
                "WHERE store_key = ? AND reason = 'both_modified' AND status = 'open'",
                (store_key,),
            ).fetchall():
                sbid = str(row["source_board_id"] or "")
                if sbid:
                    open_both_modified_sources.add(sbid)

    return _StoreSyncPreload(
        ledgers_by_source=ledgers_by_source,
        existing_target_ids=existing_target_ids,
        other_store_owned_targets=other_store_owned_targets,
        unresolved_by_source=unresolved_by_source,
        open_both_modified_sources=open_both_modified_sources,
    )


def _load_ledger_entry(
    db: Any,
    *,
    store_key: str,
    source_board_id: str,
    json_boards_state: dict[str, Any],
    caps: _LedgerCapabilities,
) -> BoardLedgerState | None:
    """从 SQLite 权威账本读取同步状态；仅当账本无行时读取旧 JSON 进度供归属校验与补录。"""
    if caps.has_v27_ledger:
        with db._lock:
            row = _read_ledger_row_in_tx(
                db._conn,
                caps=caps,
                store_key=store_key,
                source_board_id=source_board_id,
            )
        if row is not None:
            return _ledger_state_from_row(row, caps=caps)

    return _ledger_state_from_json_fallback(
        store_key=store_key,
        source_board_id=source_board_id,
        json_boards_state=json_boards_state,
    )


def _verify_ledger_precondition_in_tx(
    conn: sqlite3.Connection,
    *,
    caps: _LedgerCapabilities,
    store_key: str,
    source_board_id: str,
    planned_ledger: BoardLedgerState | None,
    planned_target_exists: bool,
) -> None:
    """C4 事务内并发复核：账本版本、删除标记或目标存在性与规划时不一致则拒绝本次提交并重算计划。"""
    if caps.has_v27_ledger:
        current_row = _read_ledger_row_in_tx(
            conn,
            caps=caps,
            store_key=store_key,
            source_board_id=source_board_id,
        )
        if planned_ledger is None or not planned_ledger.from_db:
            if current_row is not None:
                raise _StaleSyncPlanError("ledger_created_concurrently")
        else:
            if current_row is None:
                raise _StaleSyncPlanError("ledger_removed_concurrently")
            if (
                str(current_row["target_board_id"]) != planned_ledger.target_board_id
                or current_row["deleted_at"] != planned_ledger.deleted_at
                or str(current_row["updated_at"] or "") != planned_ledger.ledger_updated_at
            ):
                raise _StaleSyncPlanError("ledger_changed_concurrently")
            if caps.has_v28_cols:
                if (
                    int(current_row["last_source_version"] or 0) != planned_ledger.last_source_version
                    or parse_str_id_set(current_row["suppressed_ckpt_ids_json"]) != planned_ledger.suppressed_ckpt_ids
                    or parse_str_id_set(current_row["suppressed_ref_ids_json"]) != planned_ledger.suppressed_ref_ids
                ):
                    raise _StaleSyncPlanError("ledger_boundary_changed_concurrently")

    if planned_ledger is not None:
        current_target_exists = (
            conn.execute(
                "SELECT 1 FROM thinking_boards WHERE board_id = ? LIMIT 1",
                (planned_ledger.target_board_id,),
            ).fetchone()
            is not None
        )
        if current_target_exists != planned_target_exists:
            raise _StaleSyncPlanError("target_existence_changed_concurrently")


def _collect_store_lite_doc_ids(
    lite_conn: sqlite3.Connection,
    *,
    has_refs_table: bool,
) -> set[str]:
    owned: set[str] = set()
    if has_refs_table:
        for r in lite_conn.execute("SELECT DISTINCT doc_id FROM references_staging").fetchall():
            did = _safe_str(r["doc_id"], 128)
            if did:
                owned.add(did)
    return owned


def _load_store_doc_map(
    db: Any,
    *,
    store_key: str,
    use_sql_ledger: bool,
    store_scoped_json_map: dict[str, str],
    legacy_global_json_map: dict[str, str],
    owned_lite_doc_ids: set[str],
) -> tuple[dict[str, str], dict[str, str]]:
    effective: dict[str, str] = {}
    backfill_candidates: dict[str, str] = {}

    if use_sql_ledger:
        with db._lock:
            rows = db._conn.execute(
                """
                SELECT m.lite_doc_id, m.target_doc_id
                FROM lite_sync_doc_map m
                JOIN inbox_documents doc ON doc.id = m.target_doc_id
                LEFT JOIN import_batches b ON b.id = doc.batch_id
                WHERE m.store_key = ?
                  AND (doc.batch_id IS NULL OR (b.id IS NOT NULL AND b.undone_at IS NULL))
                """,
                (store_key,),
            ).fetchall()
        for row in rows:
            effective[str(row["lite_doc_id"])] = str(row["target_doc_id"])

    candidate_sources: dict[str, str] = {}
    for lid, tid in store_scoped_json_map.items():
        if lid not in effective:
            candidate_sources[lid] = tid
    for lid in owned_lite_doc_ids:
        if lid not in effective and lid not in candidate_sources and lid in legacy_global_json_map:
            candidate_sources[lid] = legacy_global_json_map[lid]

    if candidate_sources:
        target_ids = list(dict.fromkeys(candidate_sources.values()))
        existing_targets: set[str] = set()
        with db._lock:
            for offset in range(0, len(target_ids), 200):
                batch = target_ids[offset : offset + 200]
                placeholders = ",".join("?" for _ in batch)
                found = db._conn.execute(
                    f"""
                    SELECT doc.id
                    FROM inbox_documents doc
                    LEFT JOIN import_batches b ON b.id = doc.batch_id
                    WHERE doc.id IN ({placeholders})
                      AND (doc.batch_id IS NULL OR (b.id IS NOT NULL AND b.undone_at IS NULL))
                    """,
                    batch,
                ).fetchall()
                existing_targets.update(str(r["id"]) for r in found)
        for lid, tid in candidate_sources.items():
            if tid in existing_targets:
                effective[lid] = tid
                backfill_candidates[lid] = tid

    return effective, backfill_candidates


def _allocate_target_board_id(conn: sqlite3.Connection, *, store_key: str, source_board_id: str) -> str:
    existing_claim = conn.execute(
        "SELECT store_key FROM lite_sync_ledger WHERE target_board_id = ? LIMIT 1",
        (source_board_id,),
    ).fetchone()
    if existing_claim is not None and str(existing_claim["store_key"]) != store_key:
        return f"board-lite-{hashlib.sha1(f'{store_key}:{source_board_id}'.encode('utf-8')).hexdigest()[:12]}"
    existing_board = conn.execute(
        "SELECT 1 FROM thinking_boards WHERE board_id = ? LIMIT 1",
        (source_board_id,),
    ).fetchone()
    if existing_board is not None and existing_claim is None:
        return f"board-lite-{hashlib.sha1(f'{store_key}:{source_board_id}'.encode('utf-8')).hexdigest()[:12]}"
    return source_board_id


def _upsert_ledger_in_tx(
    conn: sqlite3.Connection,
    *,
    caps: _LedgerCapabilities,
    store_key: str,
    source_board_id: str,
    target_board_id: str,
    last_updated_at: str,
    imported_ckpt_ids: Iterable[str],
    imported_ref_ids: Iterable[str],
    observed_ckpt_ids: Iterable[str],
    observed_ref_ids: Iterable[str],
    suppressed_ckpt_ids: Iterable[str],
    suppressed_ref_ids: Iterable[str],
    last_source_version: int,
    last_source_digest: str,
    last_target_digest: str,
    last_source_graph_digest: str,
    last_target_graph_digest: str,
    deleted_at: str | None,
    updated_at: str,
) -> None:
    if caps.has_v29_cols:
        conn.execute(
            """
            INSERT INTO lite_sync_ledger(
                store_key, source_board_id, target_board_id, last_updated_at,
                imported_ckpt_ids_json, imported_ref_ids_json,
                observed_ckpt_ids_json, observed_ref_ids_json,
                suppressed_ckpt_ids_json, suppressed_ref_ids_json,
                last_source_version, last_source_digest, last_target_digest,
                last_source_graph_digest, last_target_graph_digest,
                deleted_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(store_key, source_board_id) DO UPDATE SET
                target_board_id = excluded.target_board_id,
                last_updated_at = excluded.last_updated_at,
                imported_ckpt_ids_json = excluded.imported_ckpt_ids_json,
                imported_ref_ids_json = excluded.imported_ref_ids_json,
                observed_ckpt_ids_json = excluded.observed_ckpt_ids_json,
                observed_ref_ids_json = excluded.observed_ref_ids_json,
                suppressed_ckpt_ids_json = excluded.suppressed_ckpt_ids_json,
                suppressed_ref_ids_json = excluded.suppressed_ref_ids_json,
                last_source_version = excluded.last_source_version,
                last_source_digest = excluded.last_source_digest,
                last_target_digest = excluded.last_target_digest,
                last_source_graph_digest = excluded.last_source_graph_digest,
                last_target_graph_digest = excluded.last_target_graph_digest,
                deleted_at = excluded.deleted_at,
                updated_at = excluded.updated_at
            """,
            (
                store_key,
                source_board_id,
                target_board_id,
                last_updated_at,
                json.dumps(sorted(set(imported_ckpt_ids)), ensure_ascii=False),
                json.dumps(sorted(set(imported_ref_ids)), ensure_ascii=False),
                json.dumps(sorted(set(observed_ckpt_ids)), ensure_ascii=False),
                json.dumps(sorted(set(observed_ref_ids)), ensure_ascii=False),
                json.dumps(sorted(set(suppressed_ckpt_ids)), ensure_ascii=False),
                json.dumps(sorted(set(suppressed_ref_ids)), ensure_ascii=False),
                max(0, int(last_source_version)),
                last_source_digest,
                last_target_digest,
                last_source_graph_digest,
                last_target_graph_digest,
                deleted_at,
                updated_at,
            ),
        )
    elif caps.has_v28_cols:
        conn.execute(
            """
            INSERT INTO lite_sync_ledger(
                store_key, source_board_id, target_board_id, last_updated_at,
                imported_ckpt_ids_json, imported_ref_ids_json,
                observed_ckpt_ids_json, observed_ref_ids_json,
                suppressed_ckpt_ids_json, suppressed_ref_ids_json,
                last_source_version, last_source_digest, last_target_digest,
                deleted_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(store_key, source_board_id) DO UPDATE SET
                target_board_id = excluded.target_board_id,
                last_updated_at = excluded.last_updated_at,
                imported_ckpt_ids_json = excluded.imported_ckpt_ids_json,
                imported_ref_ids_json = excluded.imported_ref_ids_json,
                observed_ckpt_ids_json = excluded.observed_ckpt_ids_json,
                observed_ref_ids_json = excluded.observed_ref_ids_json,
                suppressed_ckpt_ids_json = excluded.suppressed_ckpt_ids_json,
                suppressed_ref_ids_json = excluded.suppressed_ref_ids_json,
                last_source_version = excluded.last_source_version,
                last_source_digest = excluded.last_source_digest,
                last_target_digest = excluded.last_target_digest,
                deleted_at = excluded.deleted_at,
                updated_at = excluded.updated_at
            """,
            (
                store_key,
                source_board_id,
                target_board_id,
                last_updated_at,
                json.dumps(sorted(set(imported_ckpt_ids)), ensure_ascii=False),
                json.dumps(sorted(set(imported_ref_ids)), ensure_ascii=False),
                json.dumps(sorted(set(observed_ckpt_ids)), ensure_ascii=False),
                json.dumps(sorted(set(observed_ref_ids)), ensure_ascii=False),
                json.dumps(sorted(set(suppressed_ckpt_ids)), ensure_ascii=False),
                json.dumps(sorted(set(suppressed_ref_ids)), ensure_ascii=False),
                max(0, int(last_source_version)),
                last_source_digest,
                last_target_digest,
                deleted_at,
                updated_at,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO lite_sync_ledger(
                store_key, source_board_id, target_board_id, last_updated_at,
                imported_ckpt_ids_json, imported_ref_ids_json, deleted_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(store_key, source_board_id) DO UPDATE SET
                target_board_id = excluded.target_board_id,
                last_updated_at = excluded.last_updated_at,
                imported_ckpt_ids_json = excluded.imported_ckpt_ids_json,
                imported_ref_ids_json = excluded.imported_ref_ids_json,
                deleted_at = excluded.deleted_at,
                updated_at = excluded.updated_at
            """,
            (
                store_key,
                source_board_id,
                target_board_id,
                last_updated_at,
                json.dumps(sorted(set(imported_ckpt_ids)), ensure_ascii=False),
                json.dumps(sorted(set(imported_ref_ids)), ensure_ascii=False),
                deleted_at,
                updated_at,
            ),
        )


def _upsert_doc_map_in_tx(
    conn: sqlite3.Connection,
    *,
    store_key: str,
    lite_doc_id: str,
    target_doc_id: str,
    updated_at: str,
) -> None:
    conn.execute(
        """
        INSERT INTO lite_sync_doc_map(store_key, lite_doc_id, target_doc_id, updated_at)
        VALUES (?,?,?,?)
        ON CONFLICT(store_key, lite_doc_id) DO UPDATE SET
            target_doc_id = excluded.target_doc_id,
            updated_at = excluded.updated_at
        """,
        (store_key, lite_doc_id, target_doc_id, updated_at),
    )


def _record_unresolved_refs_in_tx(
    conn: sqlite3.Connection,
    *,
    store_key: str,
    source_board_id: str,
    target_board_id: str,
    target_ckpt_id: str,
    unresolved_lite_doc_ids: set[str],
    ts: str,
) -> None:
    for lite_doc_id in sorted(unresolved_lite_doc_ids):
        conn.execute(
            """
            INSERT INTO lite_sync_unresolved_refs(
                store_key, source_board_id, target_board_id, lite_doc_id, target_ckpt_id,
                resolved_doc_id, repaired_ckpt_id, created_at, updated_at
            ) VALUES (?,?,?,?,?,NULL,NULL,?,?)
            ON CONFLICT(store_key, source_board_id, lite_doc_id, target_ckpt_id) DO NOTHING
            """,
            (store_key, source_board_id, target_board_id, lite_doc_id, target_ckpt_id, ts, ts),
        )


def _load_open_unresolved_lite_docs(
    db: Any,
    *,
    store_key: str,
    source_board_id: str,
    has_unresolved_table: bool,
) -> set[str]:
    if not has_unresolved_table:
        return set()
    with db._lock:
        rows = db._conn.execute(
            """
            SELECT DISTINCT lite_doc_id FROM lite_sync_unresolved_refs
            WHERE store_key = ? AND source_board_id = ? AND repaired_ckpt_id IS NULL
            """,
            (store_key, source_board_id),
        ).fetchall()
    return {str(r["lite_doc_id"]) for r in rows if r["lite_doc_id"]}


def _has_open_board_conflict(
    db: Any,
    *,
    store_key: str,
    source_board_id: str,
    has_conflicts_table: bool,
) -> bool:
    if not has_conflicts_table:
        return False
    with db._lock:
        return (
            load_open_conflict_in_tx(
                db._conn,
                store_key=store_key,
                source_board_id=source_board_id,
                reason="both_modified",
            )
            is not None
        )


def _ingest_staged_doc(
    db: Any,
    *,
    title: str,
    content: str,
    kb_mode: str,
    source_path: str | None,
    sync_index: bool = False,
) -> str:
    from .inbox import normalize_safe_source_path

    safe_source_path = normalize_safe_source_path(source_path)
    source_kind = "file" if safe_source_path else "paste"
    result = find_or_ingest_document(
        db,
        title=title,
        content=content,
        source_kind=source_kind,
        source_path=safe_source_path,
    )
    doc_id = str(result.get("doc_id") or "")
    if not doc_id:
        return ""
    if result.get("created"):
        set_knowledge_document_mode(db, doc_id, kb_mode, sync_index=sync_index)  # type: ignore[arg-type]
    return doc_id


def _extract_staged_reference_content(row: sqlite3.Row) -> str:
    inline_text = str(row["content"] or "").replace("\0", "").strip()
    if inline_text:
        return inline_text
    raw_b64 = row["content_base64"]
    filename = str(row["filename"] or "").strip()
    if not isinstance(raw_b64, str) or not raw_b64.strip() or not filename:
        raise ValueError("离线暂存文献缺少可提取内容")
    raw_bytes = base64.b64decode(raw_b64, validate=True)
    if not raw_bytes or len(raw_bytes) > inbox_extract.MAX_UPLOAD:
        raise ValueError("离线暂存文献为空或超过 20 MiB")
    safe_name = Path(filename).name
    suffix = Path(safe_name).suffix.lower()
    if suffix in TEXT_EXTENSIONS:
        decoded = raw_bytes.decode("utf-8-sig")
        if "\0" in decoded or not decoded.strip():
            raise ValueError("离线文本文件为空或包含 NUL")
        return decoded.strip()
    extension = inbox_extract.validate_filename(safe_name)
    with tempfile.TemporaryDirectory(prefix="pensieve-lite-ref-") as tmp_dir:
        tmp_file = f"{tmp_dir}/input"
        with os.fdopen(os.open(tmp_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
            handle.write(raw_bytes)
        extracted = inbox_extract.extract_file(tmp_file, extension)
    content = str(extracted.get("content") or "").replace("\0", "").strip()
    if not content:
        raise ValueError("离线二进制文献未能提取出有效文本")
    return content


def _insert_checkpoint_in_tx(
    conn: sqlite3.Connection,
    *,
    caps: _LedgerCapabilities,
    ckpt_id: str,
    diary_id: str,
    parent_ckpt_id: str | None,
    branch_name: str,
    status: Literal["active", "archived"],
    body_snapshot: str,
    graph: dict[str, Any],
    pinned_rag_json: str,
    prefix_pinned_rag_json: str | None,
    archive_note: str | None,
    metrics: dict[str, Any],
    profile_snapshot: str | None,
    trigger_kind: str,
    focus_node_id: str | None,
    created_at: str,
) -> None:
    graph_str = json.dumps(graph, ensure_ascii=False)
    metrics_str = json.dumps(metrics, ensure_ascii=False)
    if caps.has_ckpt_logical_seq:
        logical_seq = next_checkpoint_logical_seq(conn, diary_id)
        conn.execute(
            """
            INSERT INTO thought_checkpoints(
                ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                diary_body_snapshot, graph_json, pinned_rag_json, prefix_pinned_rag_json,
                archive_note, metrics_json, profile_snapshot,
                trigger_kind, focus_node_id, logical_seq, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                ckpt_id,
                diary_id,
                parent_ckpt_id,
                branch_name,
                status,
                body_snapshot,
                graph_str,
                pinned_rag_json,
                prefix_pinned_rag_json,
                archive_note,
                metrics_str,
                profile_snapshot,
                trigger_kind,
                focus_node_id,
                logical_seq,
                created_at,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO thought_checkpoints(
                ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                diary_body_snapshot, graph_json, pinned_rag_json, prefix_pinned_rag_json,
                archive_note, metrics_json, profile_snapshot,
                trigger_kind, focus_node_id, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                ckpt_id,
                diary_id,
                parent_ckpt_id,
                branch_name,
                status,
                body_snapshot,
                graph_str,
                pinned_rag_json,
                prefix_pinned_rag_json,
                archive_note,
                metrics_str,
                profile_snapshot,
                trigger_kind,
                focus_node_id,
                created_at,
            ),
        )


# ── 阶段 1：轻量扫描来源副库快照 ────────────────────────────────────────────


def _scan_board_row_to_snapshot(
    lite_conn: sqlite3.Connection,
    b_meta: sqlite3.Row,
    *,
    store_key: str,
    has_version_col: bool,
    has_ckpts_table: bool,
    has_save_seq_col: bool,
    has_refs_table: bool,
    now_fallback: str,
    preloaded_ckpt_ids: list[str] | None = None,
    preloaded_ref_ids: list[str] | None = None,
) -> SourceBoardSnapshot | None:
    source_board_id = _safe_str(b_meta["board_id"], 128)
    if not source_board_id:
        return None
    lite_created_at = _safe_timestamp(b_meta["created_at"], now_fallback)
    lite_updated_at = _safe_timestamp(b_meta["updated_at"], lite_created_at)
    content_version = int(b_meta["content_version"]) if has_version_col else 0
    inline_digest = ""
    if not has_version_col:
        inline_digest = _board_content_digest(
            title=_safe_str(b_meta["title"], 120, default="未命名思考画板"),
            body=_safe_body(b_meta["body"]),
            mood=_safe_optional_tag(b_meta["mood"]),
            energy=_safe_optional_tag(b_meta["energy"]),
        )

    ckpt_id_list: list[str] = []
    if preloaded_ckpt_ids is not None:
        ckpt_id_list = list(preloaded_ckpt_ids)
    elif has_ckpts_table:
        # C2：严格按来源保存顺序（save_seq / rowid）扫描，免疫时钟回拨导致的检查点逆序
        order_clause = (
            "CASE WHEN save_seq > 0 THEN save_seq ELSE rowid END ASC, rowid ASC"
            if has_save_seq_col
            else "rowid ASC"
        )
        ckpt_rows = lite_conn.execute(
            f"SELECT ckpt_id FROM checkpoints WHERE board_id = ? ORDER BY {order_clause}",
            (source_board_id,),
        ).fetchall()
        ckpt_id_list = [cid for r in ckpt_rows if (cid := _safe_str(r["ckpt_id"], 128))]

    synth_fallback: dict[str, Any] | None = None
    if not ckpt_id_list:
        b_synth = lite_conn.execute(
            "SELECT body, graph_json, created_at, updated_at FROM boards WHERE board_id = ? LIMIT 1",
            (source_board_id,),
        ).fetchone()
        if b_synth is not None:
            synth_seed = f"{source_board_id}:{b_synth['updated_at'] or ''}:{b_synth['graph_json'] or ''}"
            synth_id = f"ckpt-lite-{hashlib.sha1(synth_seed.encode('utf-8')).hexdigest()[:12]}"
            ckpt_id_list = [synth_id]
            synth_fallback = {
                "ckpt_id": synth_id,
                "body_snapshot": _safe_body(b_synth["body"]),
                "graph_raw": b_synth["graph_json"],
                "metrics_raw": "{}",
                "created_at": b_synth["updated_at"] or b_synth["created_at"],
            }

    ref_id_list: list[str] = []
    if preloaded_ref_ids is not None:
        ref_id_list = list(preloaded_ref_ids)
    elif has_refs_table:
        ref_rows = lite_conn.execute(
            "SELECT ref_id FROM references_staging WHERE board_id = ? ORDER BY rowid ASC",
            (source_board_id,),
        ).fetchall()
        ref_id_list = [rid for r in ref_rows if (rid := _safe_str(r["ref_id"], 128))]

    return SourceBoardSnapshot(
        store_key=store_key,
        source_board_id=source_board_id,
        created_at=lite_created_at,
        updated_at=lite_updated_at,
        content_version=content_version,
        has_content_version_col=has_version_col,
        ckpt_ids=tuple(ckpt_id_list),
        ref_ids=tuple(ref_id_list),
        synth_fallback=synth_fallback,
        inline_source_digest=inline_digest,
    )


def _scan_source_board_snapshots(
    lite_conn: sqlite3.Connection,
    *,
    store_key: str,
    tables: set[str],
    now_fallback: str,
) -> list[SourceBoardSnapshot]:
    board_cols = {str(r[1]) for r in lite_conn.execute("PRAGMA table_info(boards)").fetchall()}
    has_version_col = "content_version" in board_cols
    has_ckpts_table = "checkpoints" in tables
    has_save_seq_col = (
        "save_seq" in {str(r[1]) for r in lite_conn.execute("PRAGMA table_info(checkpoints)").fetchall()}
        if has_ckpts_table
        else False
    )
    has_refs_table = "references_staging" in tables

    if has_version_col:
        meta_rows = lite_conn.execute(
            "SELECT board_id, created_at, updated_at, COALESCE(content_version, 1) AS content_version "
            "FROM boards ORDER BY rowid ASC"
        ).fetchall()
    else:
        meta_rows = lite_conn.execute(
            "SELECT board_id, title, body, mood, energy, created_at, updated_at "
            "FROM boards ORDER BY rowid ASC"
        ).fetchall()

    if not meta_rows:
        return []

    ckpts_by_board: dict[str, list[str]] | None = None
    if has_ckpts_table:
        ckpts_by_board = {}
        order_clause = (
            "board_id ASC, CASE WHEN save_seq > 0 THEN save_seq ELSE rowid END ASC, rowid ASC"
            if has_save_seq_col
            else "board_id ASC, rowid ASC"
        )
        for crow in lite_conn.execute(
            f"SELECT board_id, ckpt_id FROM checkpoints ORDER BY {order_clause}"
        ).fetchall():
            bid = _safe_str(crow["board_id"], 128)
            cid = _safe_str(crow["ckpt_id"], 128)
            if bid and cid:
                ckpts_by_board.setdefault(bid, []).append(cid)

    refs_by_board: dict[str, list[str]] | None = None
    if has_refs_table:
        refs_by_board = {}
        for rrow in lite_conn.execute(
            "SELECT board_id, ref_id FROM references_staging ORDER BY rowid ASC"
        ).fetchall():
            bid = _safe_str(rrow["board_id"], 128)
            rid = _safe_str(rrow["ref_id"], 128)
            if bid and rid:
                refs_by_board.setdefault(bid, []).append(rid)

    snapshots: list[SourceBoardSnapshot] = []
    for b_meta in meta_rows:
        bid = _safe_str(b_meta["board_id"], 128)
        snap = _scan_board_row_to_snapshot(
            lite_conn,
            b_meta,
            store_key=store_key,
            has_version_col=has_version_col,
            has_ckpts_table=has_ckpts_table,
            has_save_seq_col=has_save_seq_col,
            has_refs_table=has_refs_table,
            now_fallback=now_fallback,
            preloaded_ckpt_ids=ckpts_by_board.get(bid, []) if ckpts_by_board is not None else None,
            preloaded_ref_ids=refs_by_board.get(bid, []) if refs_by_board is not None else None,
        )
        if snap is not None:
            snapshots.append(snap)
    return snapshots


def _rescan_single_board_snapshot(
    lite_conn: sqlite3.Connection,
    *,
    store_key: str,
    source_board_id: str,
    tables: set[str],
    now_fallback: str,
) -> SourceBoardSnapshot | None:
    board_cols = {str(r[1]) for r in lite_conn.execute("PRAGMA table_info(boards)").fetchall()}
    has_version_col = "content_version" in board_cols
    has_ckpts_table = "checkpoints" in tables
    has_save_seq_col = (
        "save_seq" in {str(r[1]) for r in lite_conn.execute("PRAGMA table_info(checkpoints)").fetchall()}
        if has_ckpts_table
        else False
    )
    has_refs_table = "references_staging" in tables
    if has_version_col:
        b_meta = lite_conn.execute(
            "SELECT board_id, created_at, updated_at, COALESCE(content_version, 1) AS content_version "
            "FROM boards WHERE board_id = ? LIMIT 1",
            (source_board_id,),
        ).fetchone()
    else:
        b_meta = lite_conn.execute(
            "SELECT board_id, title, body, mood, energy, created_at, updated_at "
            "FROM boards WHERE board_id = ? LIMIT 1",
            (source_board_id,),
        ).fetchone()
    if b_meta is None:
        return None
    return _scan_board_row_to_snapshot(
        lite_conn,
        b_meta,
        store_key=store_key,
        has_version_col=has_version_col,
        has_ckpts_table=has_ckpts_table,
        has_save_seq_col=has_save_seq_col,
        has_refs_table=has_refs_table,
        now_fallback=now_fallback,
    )


# ── 阶段 2：无副作用同步决策（纯函数） ──────────────────────────────────────


def plan_board_sync(
    snapshot: SourceBoardSnapshot,
    ledger: BoardLedgerState | None,
    *,
    existing_target_in_main: bool,
    open_unresolved_lite_docs: set[str],
    store_doc_map: dict[str, str],
    use_sql_ledger: bool,
    legacy_ownership_conflict: bool,
    has_open_conflict: bool = False,
) -> BoardSyncDecision:
    """根据来源快照、账本边界与目标存在性，无副作用推导出本画板应执行的同步动作。"""
    if legacy_ownership_conflict:
        return BoardSyncDecision(
            action="conflict_legacy_ownership",
            reason="legacy_ownership_conflict",
        )

    imported_ckpts = ledger.imported_ckpt_ids if ledger else frozenset()
    imported_refs = ledger.imported_ref_ids if ledger else frozenset()
    observed_ckpts = ledger.observed_ckpt_ids if ledger else frozenset()
    observed_refs = ledger.observed_ref_ids if ledger else frozenset()
    suppressed_ckpts = ledger.suppressed_ckpt_ids if ledger else frozenset()
    suppressed_refs = ledger.suppressed_ref_ids if ledger else frozenset()
    last_synced_updated_at = ledger.last_updated_at if ledger else ""

    was_deleted = bool(
        ledger
        and (
            ledger.deleted_at is not None
            or (not existing_target_in_main and bool(last_synced_updated_at))
        )
    )

    effective_suppressed_ckpts = suppressed_ckpts | (observed_ckpts if was_deleted else frozenset())
    effective_suppressed_refs = suppressed_refs | (observed_refs if was_deleted else frozenset())

    pending_ckpt_ids = tuple(
        cid
        for cid in snapshot.ckpt_ids
        if cid not in imported_ckpts and cid not in effective_suppressed_ckpts
    )
    pending_ref_ids = tuple(
        rid
        for rid in snapshot.ref_ids
        if rid not in imported_refs and rid not in effective_suppressed_refs
    )

    has_resolvable_repairs = (
        not was_deleted
        and existing_target_in_main
        and not has_open_conflict
        and any(lid in store_doc_map for lid in open_unresolved_lite_docs)
    )

    source_meta_advanced = False
    if ledger is None or not last_synced_updated_at:
        source_meta_advanced = True
    elif (
        snapshot.has_content_version_col
        and ledger.last_source_version > 0
        and snapshot.content_version > ledger.last_source_version
    ):
        source_meta_advanced = True
    elif snapshot.updated_at > last_synced_updated_at:
        source_meta_advanced = True
    elif (
        not snapshot.has_content_version_col
        and snapshot.inline_source_digest
        and ledger.last_source_digest
        and snapshot.inline_source_digest != ledger.last_source_digest
    ):
        source_meta_advanced = True
    elif bool(pending_ckpt_ids) and not ledger.last_source_digest:
        source_meta_advanced = True

    needs_legacy_backfill = bool(use_sql_ledger and ledger is not None and not ledger.from_db)

    if was_deleted:
        if not pending_ckpt_ids and not pending_ref_ids:
            if needs_legacy_backfill:
                return BoardSyncDecision(
                    action="backfill_ledger_only",
                    is_deleted_state=True,
                    effective_suppressed_ckpts=effective_suppressed_ckpts,
                    effective_suppressed_refs=effective_suppressed_refs,
                    reason="legacy_deleted_backfill",
                )
            if source_meta_advanced:
                return BoardSyncDecision(
                    action="record_deleted_advance",
                    source_meta_advanced=True,
                    is_deleted_state=True,
                    effective_suppressed_ckpts=effective_suppressed_ckpts,
                    effective_suppressed_refs=effective_suppressed_refs,
                    reason="deleted_meta_only_advance",
                )
            return BoardSyncDecision(
                action="skip",
                is_deleted_state=True,
                effective_suppressed_ckpts=effective_suppressed_ckpts,
                effective_suppressed_refs=effective_suppressed_refs,
                reason="deleted_unchanged",
            )
        return BoardSyncDecision(
            action="sync_work",
            pending_ckpt_ids=pending_ckpt_ids,
            pending_ref_ids=pending_ref_ids,
            has_resolvable_repairs=False,
            source_meta_advanced=source_meta_advanced,
            is_deleted_state=True,
            effective_suppressed_ckpts=effective_suppressed_ckpts,
            effective_suppressed_refs=effective_suppressed_refs,
            reason="deleted_new_content",
        )

    if not pending_ckpt_ids and not pending_ref_ids and not has_resolvable_repairs and not source_meta_advanced:
        if needs_legacy_backfill:
            return BoardSyncDecision(
                action="backfill_ledger_only",
                is_deleted_state=False,
                effective_suppressed_ckpts=effective_suppressed_ckpts,
                effective_suppressed_refs=effective_suppressed_refs,
                reason="legacy_unchanged_backfill",
            )
        if has_open_conflict and existing_target_in_main:
            return BoardSyncDecision(
                action="check_conflict_convergence",
                is_deleted_state=False,
                effective_suppressed_ckpts=effective_suppressed_ckpts,
                effective_suppressed_refs=effective_suppressed_refs,
                reason="open_conflict_check_convergence",
            )
        return BoardSyncDecision(
            action="skip",
            is_deleted_state=False,
            effective_suppressed_ckpts=effective_suppressed_ckpts,
            effective_suppressed_refs=effective_suppressed_refs,
            reason="unchanged",
        )

    return BoardSyncDecision(
        action="sync_work",
        pending_ckpt_ids=pending_ckpt_ids,
        pending_ref_ids=pending_ref_ids,
        has_resolvable_repairs=has_resolvable_repairs,
        source_meta_advanced=source_meta_advanced,
        is_deleted_state=False,
        effective_suppressed_ckpts=effective_suppressed_ckpts,
        effective_suppressed_refs=effective_suppressed_refs,
        reason="delta_work",
    )


# ── 阶段 3：按待处理 ID 分批加载大字段与事务外文献提取（C8） ────────────────


def _load_board_full_work(
    lite_conn: sqlite3.Connection,
    *,
    source_board_id: str,
    pending_ckpt_ids: tuple[str, ...],
    pending_ref_ids: tuple[str, ...],
    has_ckpts_table: bool,
    has_refs_table: bool,
    synth_fallback: dict[str, Any] | None,
    expected_snapshot: SourceBoardSnapshot | None = None,
) -> tuple[sqlite3.Row | None, list[dict[str, Any]], list[sqlite3.Row]]:
    """按画板与待处理 ID 分批精确读取大字段，避免拉取历史检查点/历史附件后再在 Python 筛选。"""
    has_version_col = bool(expected_snapshot and expected_snapshot.has_content_version_col)
    if expected_snapshot is None:
        board_cols = {str(r[1]) for r in lite_conn.execute("PRAGMA table_info(boards)").fetchall()}
        has_version_col = "content_version" in board_cols

    if has_version_col:
        board_row = lite_conn.execute(
            "SELECT board_id, title, body, mood, energy, graph_json, "
            "COALESCE(content_version, 1) AS content_version, created_at, updated_at "
            "FROM boards WHERE board_id = ? LIMIT 1",
            (source_board_id,),
        ).fetchone()
    else:
        board_row = lite_conn.execute(
            "SELECT board_id, title, body, mood, energy, graph_json, created_at, updated_at "
            "FROM boards WHERE board_id = ? LIMIT 1",
            (source_board_id,),
        ).fetchone()
    if board_row is None:
        return None, [], []

    # C8：核对扫描快照与详情读取之间的来源版本一致性，防止混入两次保存
    if expected_snapshot is not None:
        loaded_updated = _safe_timestamp(board_row["updated_at"], expected_snapshot.created_at)
        if expected_snapshot.has_content_version_col:
            loaded_version = int(board_row["content_version"] or 1)
            if loaded_version != expected_snapshot.content_version or loaded_updated != expected_snapshot.updated_at:
                raise _SourceSnapshotChangedError("board_version_changed_between_scan_and_load")
        else:
            if loaded_updated != expected_snapshot.updated_at:
                raise _SourceSnapshotChangedError("legacy_board_timestamp_changed_between_scan_and_load")
            if expected_snapshot.inline_source_digest:
                loaded_digest = _board_content_digest(
                    title=_safe_str(board_row["title"], 120, default="未命名思考画板"),
                    body=_safe_body(board_row["body"]),
                    mood=_safe_optional_tag(board_row["mood"]),
                    energy=_safe_optional_tag(board_row["energy"]),
                )
                if loaded_digest != expected_snapshot.inline_source_digest:
                    raise _SourceSnapshotChangedError("legacy_board_digest_changed_between_scan_and_load")

    pending_ckpts: list[dict[str, Any]] = []
    if synth_fallback is not None:
        if synth_fallback["ckpt_id"] in set(pending_ckpt_ids):
            pending_ckpts.append(synth_fallback)
    elif has_ckpts_table and pending_ckpt_ids:
        ckpt_by_id: dict[str, dict[str, Any]] = {}
        unique_ckpt_ids = list(dict.fromkeys(pending_ckpt_ids))
        for offset in range(0, len(unique_ckpt_ids), CKPT_BATCH_SIZE):
            batch = unique_ckpt_ids[offset : offset + CKPT_BATCH_SIZE]
            placeholders = ",".join("?" for _ in batch)
            rows = lite_conn.execute(
                f"SELECT ckpt_id, body_snapshot, graph_json, metrics_json, created_at "
                f"FROM checkpoints WHERE board_id = ? AND ckpt_id IN ({placeholders})",
                [source_board_id, *batch],
            ).fetchall()
            for c_row in rows:
                cid = _safe_str(c_row["ckpt_id"], 128)
                if cid:
                    ckpt_by_id[cid] = {
                        "ckpt_id": cid,
                        "body_snapshot": _safe_body(c_row["body_snapshot"]),
                        "graph_raw": c_row["graph_json"],
                        "metrics_raw": c_row["metrics_json"],
                        "created_at": c_row["created_at"],
                    }
        # 严格按扫描阶段确定的来源保存顺序归并
        for cid in pending_ckpt_ids:
            item = ckpt_by_id.get(cid)
            if item is not None:
                pending_ckpts.append(item)

    pending_refs: list[sqlite3.Row] = []
    if has_refs_table and pending_ref_ids:
        ref_by_id: dict[str, sqlite3.Row] = {}
        unique_ref_ids = list(dict.fromkeys(pending_ref_ids))
        for offset in range(0, len(unique_ref_ids), REF_BATCH_SIZE):
            batch = unique_ref_ids[offset : offset + REF_BATCH_SIZE]
            placeholders = ",".join("?" for _ in batch)
            rows = lite_conn.execute(
                f"SELECT ref_id, doc_id, board_id, node_id, role, title, content, filename, "
                f"content_base64, kb_mode, source_path, anchor_quote, anchor_start, anchor_end, created_at "
                f"FROM references_staging WHERE board_id = ? AND ref_id IN ({placeholders})",
                [source_board_id, *batch],
            ).fetchall()
            for r_row in rows:
                rid = _safe_str(r_row["ref_id"], 128)
                if rid:
                    ref_by_id[rid] = r_row
        for rid in pending_ref_ids:
            item_row = ref_by_id.get(rid)
            if item_row is not None:
                pending_refs.append(item_row)

    return board_row, pending_ckpts, pending_refs


def _prepare_extracted_refs(
    pending_refs: list[sqlite3.Row],
    *,
    cached_by_ref_id: dict[str, _PreparedRef] | None = None,
) -> tuple[list[_PreparedRef], list[str]]:
    """在事务外沙箱提取离线暂存文献，绝不在 SQLite 写锁内起子进程。"""
    prepared: list[_PreparedRef] = []
    errors: list[str] = []
    for r_row in pending_refs:
        ref_id = _safe_str(r_row["ref_id"], 128)
        lite_doc_id = _safe_str(r_row["doc_id"], 128)
        node_id = _safe_str(r_row["node_id"], 64)
        role = str(r_row["role"] or "source_node")
        if role not in ("source_node", "attached_ref"):
            role = "source_node"
        if not ref_id or not node_id:
            continue
        if cached_by_ref_id is not None and ref_id in cached_by_ref_id:
            prepared.append(cached_by_ref_id[ref_id])
            continue
        try:
            text_content = _extract_staged_reference_content(r_row)
            ref_title = _safe_str(r_row["title"], 300, default="参考文献")
            kb_mode_raw = str(r_row["kb_mode"] or "sidecar")
            kb_mode = kb_mode_raw if kb_mode_raw in ("sidecar", "context", "off") else "sidecar"
            src_path = _safe_str(r_row["source_path"], 300) or _safe_str(r_row["filename"], 300) or None
            item = _PreparedRef(
                ref_id=ref_id,
                lite_doc_id=lite_doc_id,
                node_id=node_id,
                role=role,
                title=ref_title,
                content=text_content,
                kb_mode=kb_mode,
                source_path=src_path,
                anchor_quote=r_row["anchor_quote"] if isinstance(r_row["anchor_quote"], str) else None,
                anchor_start=r_row["anchor_start"] if type(r_row["anchor_start"]) is int else None,
                anchor_end=r_row["anchor_end"] if type(r_row["anchor_end"]) is int else None,
            )
            prepared.append(item)
            if cached_by_ref_id is not None:
                cached_by_ref_id[ref_id] = item
        except Exception as exc:
            errors.append(f"ref {ref_id}: {exc}")
    return prepared, errors


# ── 阶段 4：单画板原子提交、未解析依赖补偿与冲突趋同复核 ──────────────────────


def _repair_unresolved_graph_in_tx(
    conn: sqlite3.Connection,
    *,
    caps: _LedgerCapabilities,
    store_key: str,
    source_board_id: str,
    target_board_id: str,
    tx_doc_map: dict[str, str],
    doc_contents_cache: dict[str, str],
    ts: str,
) -> int:
    """当缺失离线文献后续补入成功时，追加一条可去重修复检查点，保留历史分支与冻结前缀。"""
    latest_row = select_latest_active_checkpoint_row(conn, target_board_id)
    if latest_row is None:
        return 0

    latest_graph = parse_graph_json_safe(latest_row["graph_json"])
    graph_lite_ids = extract_graph_lite_doc_ids(latest_graph)
    open_tracked: set[str] = set()
    if caps.has_unresolved_table:
        open_rows = conn.execute(
            """
            SELECT DISTINCT lite_doc_id FROM lite_sync_unresolved_refs
            WHERE store_key = ? AND source_board_id = ? AND repaired_ckpt_id IS NULL
            """,
            (store_key, source_board_id),
        ).fetchall()
        open_tracked = {str(r["lite_doc_id"]) for r in open_rows if r["lite_doc_id"]}

    resolvable_in_graph = sorted(lid for lid in graph_lite_ids if lid in tx_doc_map)
    resolvable_tracked = sorted(lid for lid in open_tracked if lid in tx_doc_map)
    if not resolvable_in_graph and not resolvable_tracked:
        return 0

    latest_ckpt_id = str(latest_row["ckpt_id"])
    repaired_count = 0
    repair_ckpt_id = latest_ckpt_id

    if resolvable_in_graph:
        needed_docs = collect_needed_target_doc_ids([latest_graph], tx_doc_map)
        batch_load_doc_contents_in_tx(conn, needed_docs, doc_contents_cache)
        repaired_graph = rewrite_graph_doc_ids(latest_graph, tx_doc_map, doc_contents_cache)
        if repaired_graph != normalize_graph_state(latest_graph):
            resolved_pairs = [(lid, tx_doc_map[lid]) for lid in resolvable_in_graph]
            seed = f"{store_key}:{target_board_id}:{latest_ckpt_id}:{json.dumps(resolved_pairs, sort_keys=True)}"
            repair_ckpt_id = f"ckpt-repair-{hashlib.sha1(seed.encode('utf-8')).hexdigest()[:12]}"
            already = conn.execute(
                "SELECT 1 FROM thought_checkpoints WHERE ckpt_id = ? LIMIT 1",
                (repair_ckpt_id,),
            ).fetchone()
            if already is None:
                repair_ts = max(ts, str(latest_row["created_at"] or ts))
                repair_metrics = {
                    "synced_from": "lite_store",
                    "repair_resolved_docs": resolvable_in_graph,
                }
                _insert_checkpoint_in_tx(
                    conn,
                    caps=caps,
                    ckpt_id=repair_ckpt_id,
                    diary_id=target_board_id,
                    parent_ckpt_id=latest_ckpt_id,
                    branch_name=str(latest_row["branch_name"] or "main"),
                    status="active",
                    body_snapshot=str(latest_row["diary_body_snapshot"] or ""),
                    graph=repaired_graph,
                    pinned_rag_json=str(latest_row["pinned_rag_json"] or "[]"),
                    prefix_pinned_rag_json=latest_row["prefix_pinned_rag_json"],
                    archive_note=None,
                    metrics=repair_metrics,
                    profile_snapshot=latest_row["profile_snapshot"],
                    trigger_kind="ref_attach",
                    focus_node_id=None,
                    created_at=repair_ts,
                )
                repaired_count = 1
                remaining_unresolved = extract_graph_lite_doc_ids(repaired_graph)
                if caps.has_unresolved_table and remaining_unresolved:
                    _record_unresolved_refs_in_tx(
                        conn,
                        store_key=store_key,
                        source_board_id=source_board_id,
                        target_board_id=target_board_id,
                        target_ckpt_id=repair_ckpt_id,
                        unresolved_lite_doc_ids=remaining_unresolved,
                        ts=ts,
                    )

    if caps.has_unresolved_table:
        all_resolved = sorted(set(resolvable_in_graph) | set(resolvable_tracked))
        for lid in all_resolved:
            conn.execute(
                """
                UPDATE lite_sync_unresolved_refs
                SET resolved_doc_id = ?, repaired_ckpt_id = ?, updated_at = ?
                WHERE store_key = ? AND source_board_id = ? AND lite_doc_id = ? AND repaired_ckpt_id IS NULL
                """,
                (tx_doc_map[lid], repair_ckpt_id, ts, store_key, source_board_id, lid),
            )

    return repaired_count


def _check_and_resolve_open_conflict_convergence(
    db: Any,
    *,
    caps: _LedgerCapabilities,
    snapshot: SourceBoardSnapshot,
    ledger: BoardLedgerState,
    planned_target_exists: bool,
) -> bool:
    """当副库无新写入但存在未解决双端冲突时，仅在正文与活动图均完全趋同时自动收敛冲突。"""
    if not caps.has_conflicts_table:
        return False
    ts = now_iso()
    with db.transaction():
        _verify_ledger_precondition_in_tx(
            db._conn,
            caps=caps,
            store_key=snapshot.store_key,
            source_board_id=snapshot.source_board_id,
            planned_ledger=ledger,
            planned_target_exists=planned_target_exists,
        )
        open_row = load_open_conflict_in_tx(
            db._conn,
            store_key=snapshot.store_key,
            source_board_id=snapshot.source_board_id,
            reason="both_modified",
        )
        if open_row is None:
            return False
        board_row = db._conn.execute(
            "SELECT title, body, mood, energy FROM thinking_boards WHERE board_id = ? LIMIT 1",
            (ledger.target_board_id,),
        ).fetchone()
        if board_row is None:
            return False
        current_target_digest = _board_content_digest(
            title=str(board_row["title"] or ""),
            body=str(board_row["body"] or ""),
            mood=board_row["mood"],
            energy=board_row["energy"],
        )
        active_ckpt = select_latest_active_checkpoint_row(db._conn, ledger.target_board_id)
        active_graph = parse_graph_json_safe(active_ckpt["graph_json"]) if active_ckpt is not None else {}
        current_target_graph_digest = graph_state_digest(active_graph)
        src_digest = str(open_row["source_digest"] or "")
        src_graph_digest = str(open_row["source_graph_digest"] or "")
        if not (
            src_digest
            and src_graph_digest
            and current_target_digest == src_digest
            and graph_matches_digest(active_graph, src_graph_digest)
        ):
            return False

        resolve_auto_converged_conflicts_in_tx(
            db._conn,
            store_key=snapshot.store_key,
            source_board_id=snapshot.source_board_id,
            ts=ts,
        )
        if caps.has_v27_ledger:
            _upsert_ledger_in_tx(
                db._conn,
                caps=caps,
                store_key=snapshot.store_key,
                source_board_id=snapshot.source_board_id,
                target_board_id=ledger.target_board_id,
                last_updated_at=max(ledger.last_updated_at, snapshot.updated_at),
                imported_ckpt_ids=ledger.imported_ckpt_ids,
                imported_ref_ids=ledger.imported_ref_ids,
                observed_ckpt_ids=set(ledger.observed_ckpt_ids) | set(snapshot.ckpt_ids),
                observed_ref_ids=set(ledger.observed_ref_ids) | set(snapshot.ref_ids),
                suppressed_ckpt_ids=ledger.suppressed_ckpt_ids,
                suppressed_ref_ids=ledger.suppressed_ref_ids,
                last_source_version=max(ledger.last_source_version, snapshot.content_version),
                last_source_digest=src_digest,
                last_target_digest=current_target_digest,
                last_source_graph_digest=current_target_graph_digest,
                last_target_graph_digest=current_target_graph_digest,
                deleted_at=None,
                updated_at=ts,
            )
    return True


def _reconstruct_baseline_checkpoint_in_tx(
    conn: sqlite3.Connection,
    *,
    caps: _LedgerCapabilities,
    store_key: str,
    target_board_id: str,
    imported_ckpt_ids: frozenset[str],
) -> sqlite3.Row | None:
    """D2：基于账本已导入检查点与来源映射还原上次成功同步的共同祖先检查点。

    排除未解决冲突分支上的 ``conflict_pending`` 归档检查点；按拓扑深度、逻辑序号、时间戳与 rowid
    选出最新一条已同步检查点（含其挂接的文献修复子检查点）。无法证明时返回 ``None``。
    """
    if not imported_ckpt_ids:
        return None
    if caps.has_ckpt_logical_seq:
        rows = conn.execute(
            """
            SELECT ckpt_id, parent_ckpt_id, status, diary_body_snapshot, graph_json,
                   metrics_json, logical_seq, created_at, rowid AS _rowid
            FROM thought_checkpoints
            WHERE diary_id = ?
            ORDER BY
                CASE WHEN logical_seq > 0 THEN 0 ELSE 1 END ASC,
                logical_seq ASC,
                created_at ASC,
                rowid ASC
            """,
            (target_board_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT ckpt_id, parent_ckpt_id, status, diary_body_snapshot, graph_json,
                   metrics_json, 0 AS logical_seq, created_at, rowid AS _rowid
            FROM thought_checkpoints
            WHERE diary_id = ?
            ORDER BY created_at ASC, rowid ASC
            """,
            (target_board_id,),
        ).fetchall()
    if not rows:
        return None

    by_id = {str(r["ckpt_id"]): r for r in rows}
    depths: dict[str, int] = {}
    for cid in by_id:
        depth = 0
        cursor = by_id[cid]["parent_ckpt_id"]
        seen = {cid}
        while cursor and str(cursor) in by_id and str(cursor) not in seen:
            seen.add(str(cursor))
            depth += 1
            cursor = by_id[str(cursor)]["parent_ckpt_id"]
        depths[cid] = depth

    acceptable_ids = set(imported_ckpt_ids) | {
        f"ckpt-{hashlib.sha1(f'{store_key}:{target_board_id}:{orig}'.encode('utf-8')).hexdigest()[:12]}"
        for orig in imported_ckpt_ids
    }

    def _metrics_of(row: sqlite3.Row) -> dict[str, Any]:
        try:
            parsed = json.loads(row["metrics_json"] or "{}")
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}

    matched_ids: set[str] = set()
    for row in rows:
        cid = str(row["ckpt_id"])
        metrics = _metrics_of(row)
        if metrics.get("conflict_pending") is True and row["status"] != "active":
            continue
        if cid in acceptable_ids:
            matched_ids.add(cid)

    # 兼容旧路径 store_key 迁移后保留的 scoped ckpt_id：若精确 ID 未命中，仅接受非待处理 lite_store 源快照
    if not matched_ids:
        for row in rows:
            cid = str(row["ckpt_id"])
            metrics = _metrics_of(row)
            if (
                metrics.get("synced_from") == "lite_store"
                and not metrics.get("conflict_pending")
                and "repair_resolved_docs" not in metrics
            ):
                matched_ids.add(cid)

    if not matched_ids:
        return None

    # 纳入挂在已同步检查点之上的正式文献修复检查点
    changed = True
    while changed:
        changed = False
        for row in rows:
            cid = str(row["ckpt_id"])
            if cid in matched_ids:
                continue
            pid = str(row["parent_ckpt_id"]) if row["parent_ckpt_id"] else None
            if not pid or pid not in matched_ids:
                continue
            metrics = _metrics_of(row)
            if (
                metrics.get("synced_from") == "lite_store"
                and "repair_resolved_docs" in metrics
                and (not metrics.get("conflict_pending") or row["status"] == "active")
            ):
                matched_ids.add(cid)
                changed = True

    candidates = [by_id[cid] for cid in matched_ids]
    candidates.sort(
        key=lambda r: (
            depths.get(str(r["ckpt_id"]), 0),
            int(r["logical_seq"] or 0),
            str(r["created_at"] or ""),
            int(r["_rowid"] or 0),
        )
    )
    return candidates[-1]


def _make_synthesized_board_ckpt(
    *,
    store_key: str,
    target_board_id: str,
    source_digest: str,
    source_graph_digest: str,
    body_snapshot: str,
    graph: dict[str, Any],
    created_at: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """D5：当副库以 create_ckpt=False 修改正文或图谱时，构造确定性可重放的补偿检查点。"""
    seed = f"{store_key}:{target_board_id}:{source_digest}:{source_graph_digest}"
    synth_id = f"ckpt-litesync-{hashlib.sha1(seed.encode('utf-8')).hexdigest()[:12]}"
    item = {
        "ckpt_id": synth_id,
        "body_snapshot": body_snapshot,
        "graph_raw": json.dumps(graph, ensure_ascii=False),
        "metrics_raw": json.dumps({"synthesized_from_board": True}, ensure_ascii=False),
        "created_at": created_at,
    }
    return item, normalize_graph_state(graph)


@dataclass(frozen=True)
class _BoardCommitPlan:
    is_new_board: bool
    is_conflict_branch: bool
    should_update_board_row: bool
    should_auto_converge_conflict: bool
    source_graph_changed: bool
    effective_accept_graph_source: Literal["lite", "desktop"]
    baseline_uncertain: bool
    skip_active_ckpt_overwrite: bool
    ckpt_entries: tuple[tuple[dict[str, Any], dict[str, Any]], ...]
    mark_only_ckpt_ids: tuple[str, ...]
    next_source_version: int
    next_source_digest: str
    next_source_graph_digest: str
    next_target_digest: str
    next_target_graph_digest: str
    current_target_digest: str
    current_target_graph_digest: str
    source_graph_digest: str
    decision_reason: str


def _existing_conflict_ckpt_matches_source(
    conn: sqlite3.Connection,
    *,
    open_conflict_row: sqlite3.Row | None,
    clean_body: str,
    source_graph_digest: str,
    tx_doc_map: dict[str, str],
    doc_contents_cache: dict[str, str],
) -> bool:
    if open_conflict_row is None or not open_conflict_row["source_ckpt_id"]:
        return False
    existing_row = conn.execute(
        "SELECT diary_body_snapshot, graph_json FROM thought_checkpoints WHERE ckpt_id = ? LIMIT 1",
        (str(open_conflict_row["source_ckpt_id"]),),
    ).fetchone()
    if existing_row is None:
        return False
    if str(existing_row["diary_body_snapshot"] or "") != clean_body:
        return False
    existing_graph = parse_graph_json_safe(existing_row["graph_json"])
    rewritten_existing = rewrite_graph_doc_ids(existing_graph, tx_doc_map, doc_contents_cache)
    return graph_state_digest(rewritten_existing) == source_graph_digest


def _plan_board_commit_in_tx(
    conn: sqlite3.Connection,
    *,
    caps: _LedgerCapabilities,
    snapshot: SourceBoardSnapshot,
    ledger: BoardLedgerState | None,
    target_board_id: str,
    clean_title: str,
    clean_body: str,
    clean_mood: str | None,
    clean_energy: str | None,
    source_digest: str,
    pending_ckpts: list[dict[str, Any]],
    rewritten_pending_graphs: list[dict[str, Any]],
    board_latest_graph_rewritten: dict[str, Any],
    current_board: sqlite3.Row | None,
    latest_active_row: sqlite3.Row | None,
    open_conflict_row: sqlite3.Row | None,
    tx_doc_map: dict[str, str],
    doc_contents_cache: dict[str, str],
) -> _BoardCommitPlan:
    """无写库副作用的单板合入规划器：统一处理 D1 语义摘要、D2 升级基线还原与 D5 无检查点补偿。"""
    last_synced_updated_at = ledger.last_updated_at if ledger else ""
    last_source_version = ledger.last_source_version if ledger else 0
    last_source_digest = ledger.last_source_digest if ledger else ""
    last_target_digest = ledger.last_target_digest if ledger else ""
    last_source_graph_digest = ledger.last_source_graph_digest if ledger else ""
    last_target_graph_digest = ledger.last_target_graph_digest if ledger else ""

    source_tip_graph = rewritten_pending_graphs[-1] if rewritten_pending_graphs else board_latest_graph_rewritten
    source_graph_digest = graph_state_digest(source_tip_graph)

    desktop_active_graph = (
        parse_graph_json_safe(latest_active_row["graph_json"])
        if latest_active_row is not None
        else {"nodes": [], "edges": []}
    )
    current_target_graph_digest = graph_state_digest(desktop_active_graph)
    next_source_version = max(last_source_version, snapshot.content_version)

    if current_board is None:
        if pending_ckpts:
            ckpt_entries = tuple(zip(pending_ckpts, rewritten_pending_graphs))
        else:
            ckpt_entries = (
                _make_synthesized_board_ckpt(
                    store_key=snapshot.store_key,
                    target_board_id=target_board_id,
                    source_digest=source_digest,
                    source_graph_digest=source_graph_digest,
                    body_snapshot=clean_body,
                    graph=board_latest_graph_rewritten,
                    created_at=snapshot.updated_at,
                ),
            )
        return _BoardCommitPlan(
            is_new_board=True,
            is_conflict_branch=False,
            should_update_board_row=False,
            should_auto_converge_conflict=False,
            source_graph_changed=True,
            effective_accept_graph_source="lite",
            baseline_uncertain=False,
            skip_active_ckpt_overwrite=False,
            ckpt_entries=ckpt_entries,
            mark_only_ckpt_ids=(),
            next_source_version=next_source_version,
            next_source_digest=source_digest,
            next_source_graph_digest=source_graph_digest,
            next_target_digest=source_digest,
            next_target_graph_digest=source_graph_digest,
            current_target_digest=source_digest,
            current_target_graph_digest=current_target_graph_digest,
            source_graph_digest=source_graph_digest,
            decision_reason="new_board",
        )

    current_target_digest = _board_content_digest(
        title=str(current_board["title"] or ""),
        body=str(current_board["body"] or ""),
        mood=current_board["mood"],
        energy=current_board["energy"],
    )

    # D1/D2：若账本缺少图谱摘要或仍为旧版 v1 裸摘要，从上次成功导入的检查点还原共同祖先基线
    needs_baseline_lookup = bool(
        ledger is not None
        and (
            not last_target_graph_digest
            or not last_source_graph_digest
            or not last_target_digest
            or not last_target_graph_digest.startswith("v2:")
            or not last_source_graph_digest.startswith("v2:")
        )
    )
    baseline_row = (
        _reconstruct_baseline_checkpoint_in_tx(
            conn,
            caps=caps,
            store_key=snapshot.store_key,
            target_board_id=target_board_id,
            imported_ckpt_ids=ledger.imported_ckpt_ids if ledger is not None else frozenset(),
        )
        if needs_baseline_lookup
        else None
    )
    baseline_graph = parse_graph_json_safe(baseline_row["graph_json"]) if baseline_row is not None else None
    baseline_graph_digest = graph_state_digest(baseline_graph) if baseline_graph is not None else ""

    source_graph_changed_override: bool | None = None
    if last_source_graph_digest:
        if last_source_graph_digest.startswith("v2:"):
            source_graph_changed_override = source_graph_digest != last_source_graph_digest
        elif baseline_graph is not None and graph_matches_digest(baseline_graph, last_source_graph_digest):
            source_graph_changed_override = source_graph_digest != baseline_graph_digest
        else:
            source_graph_changed_override = not graph_matches_digest(source_tip_graph, last_source_graph_digest)
    elif baseline_graph is not None:
        source_graph_changed_override = source_graph_digest != baseline_graph_digest

    desktop_graph_edited_override: bool | None = None
    baseline_uncertain = False
    if last_target_graph_digest:
        if last_target_graph_digest.startswith("v2:"):
            desktop_graph_edited_override = current_target_graph_digest != last_target_graph_digest
        elif baseline_graph is not None and graph_matches_digest(baseline_graph, last_target_graph_digest):
            desktop_graph_edited_override = current_target_graph_digest != baseline_graph_digest
        else:
            desktop_graph_edited_override = not graph_matches_digest(desktop_active_graph, last_target_graph_digest)
    elif ledger is not None:
        if baseline_graph is not None:
            desktop_graph_edited_override = current_target_graph_digest != baseline_graph_digest
        else:
            baseline_uncertain = True

    desktop_body_edited_override: bool | None = None
    if not last_target_digest and ledger is not None and baseline_row is not None:
        if str(current_board["body"] or "") != str(baseline_row["diary_body_snapshot"] or ""):
            desktop_body_edited_override = True

    merge_decision: BoardMergeDecision = evaluate_board_merge_decision(
        source_digest=source_digest,
        source_graph_digest=source_graph_digest,
        current_target_digest=current_target_digest,
        current_target_graph_digest=current_target_graph_digest,
        last_source_digest=last_source_digest,
        last_source_graph_digest=last_source_graph_digest,
        last_target_digest=last_target_digest,
        last_target_graph_digest=last_target_graph_digest,
        has_open_conflict=open_conflict_row is not None,
        source_version_advanced=bool(
            snapshot.has_content_version_col
            and last_source_version > 0
            and snapshot.content_version > last_source_version
        ),
        has_pending_ckpts=bool(pending_ckpts),
        updated_at_advanced=snapshot.updated_at > last_synced_updated_at,
        target_updated_at_gt_last_synced=str(current_board["updated_at"] or "") > last_synced_updated_at,
        source_graph_changed_override=source_graph_changed_override,
        desktop_body_edited_override=desktop_body_edited_override,
        desktop_graph_edited_override=desktop_graph_edited_override,
        baseline_uncertain=baseline_uncertain,
    )

    prev_conflict_graph_changed = False
    if open_conflict_row is not None:
        try:
            prev_details = json.loads(open_conflict_row["details_json"] or "{}")
            if isinstance(prev_details, dict) and prev_details.get("source_graph_changed") is True:
                prev_conflict_graph_changed = True
        except (TypeError, ValueError):
            pass

    if merge_decision.outcome == "apply_to_active":
        source_body_text_changed = clean_body != str(current_board["body"] or "")
        # D1 & D5：副库仅改标题/标签且正文与语义图均未改变时，不覆盖桌面活动图，也不新增多余快照
        if (
            not merge_decision.source_graph_changed
            and not source_body_text_changed
            and latest_active_row is not None
        ):
            return _BoardCommitPlan(
                is_new_board=False,
                is_conflict_branch=False,
                should_update_board_row=source_digest != current_target_digest,
                should_auto_converge_conflict=False,
                source_graph_changed=False,
                effective_accept_graph_source="desktop",
                baseline_uncertain=False,
                skip_active_ckpt_overwrite=True,
                ckpt_entries=(),
                mark_only_ckpt_ids=tuple(c["ckpt_id"] for c in pending_ckpts),
                next_source_version=next_source_version,
                next_source_digest=source_digest,
                next_source_graph_digest=source_graph_digest,
                next_target_digest=source_digest,
                next_target_graph_digest=current_target_graph_digest,
                current_target_digest=current_target_digest,
                current_target_graph_digest=current_target_graph_digest,
                source_graph_digest=source_graph_digest,
                decision_reason="title_or_meta_only_preserve_desktop_graph",
            )

        if pending_ckpts:
            preserved_entries = tuple(
                (c_item, preserve_desktop_ui_fields(g_item, desktop_active_graph))
                for c_item, g_item in zip(pending_ckpts, rewritten_pending_graphs)
            )
        else:
            # 若桌面活动图仅差本次新入库的 litedoc -> src 重写，则交由 _repair_unresolved_graph_in_tx
            # 追加正式修复检查点（ckpt-repair-*），不误走 D5 无检查点合成路径。
            desktop_after_doc_map = rewrite_graph_doc_ids(
                desktop_active_graph, tx_doc_map, doc_contents_cache
            )
            only_pending_doc_repair = bool(
                latest_active_row is not None
                and extract_graph_lite_doc_ids(desktop_active_graph)
                and str(latest_active_row["diary_body_snapshot"] or "") == clean_body
                and graph_state_digest(desktop_after_doc_map) == source_graph_digest
            )
            if only_pending_doc_repair:
                preserved_entries = ()
            else:
                # D5 场景 1：副库关闭 create_ckpt 但修改了正文或图谱，按需追加一条可重放检查点
                preserved_board_graph = preserve_desktop_ui_fields(
                    board_latest_graph_rewritten, desktop_active_graph
                )
                preserved_entries = (
                    _make_synthesized_board_ckpt(
                        store_key=snapshot.store_key,
                        target_board_id=target_board_id,
                        source_digest=source_digest,
                        source_graph_digest=source_graph_digest,
                        body_snapshot=clean_body,
                        graph=preserved_board_graph,
                        created_at=snapshot.updated_at,
                    ),
                )
        return _BoardCommitPlan(
            is_new_board=False,
            is_conflict_branch=False,
            should_update_board_row=source_digest != current_target_digest,
            should_auto_converge_conflict=False,
            source_graph_changed=merge_decision.source_graph_changed,
            effective_accept_graph_source="lite",
            baseline_uncertain=False,
            skip_active_ckpt_overwrite=False,
            ckpt_entries=preserved_entries,
            mark_only_ckpt_ids=(),
            next_source_version=next_source_version,
            next_source_digest=source_digest,
            next_source_graph_digest=source_graph_digest,
            next_target_digest=source_digest,
            next_target_graph_digest=source_graph_digest,
            current_target_digest=current_target_digest,
            current_target_graph_digest=current_target_graph_digest,
            source_graph_digest=source_graph_digest,
            decision_reason=merge_decision.reason,
        )

    if merge_decision.outcome == "conflict_both_modified":
        effective_source_graph_changed = bool(
            merge_decision.source_graph_changed
            or prev_conflict_graph_changed
            or (baseline_uncertain and source_graph_digest != current_target_graph_digest)
        )
        effective_accept_source: Literal["lite", "desktop"] = (
            "lite" if effective_source_graph_changed else "desktop"
        )
        if pending_ckpts:
            conflict_entries = tuple(zip(pending_ckpts, rewritten_pending_graphs))
        elif effective_source_graph_changed and not _existing_conflict_ckpt_matches_source(
            conn,
            open_conflict_row=open_conflict_row,
            clean_body=clean_body,
            source_graph_digest=source_graph_digest,
            tx_doc_map=tx_doc_map,
            doc_contents_cache=doc_contents_cache,
        ):
            # D5 场景 2：双端冲突期间副库以 create_ckpt=False 改图，落盘可重放待处理检查点
            conflict_entries = (
                _make_synthesized_board_ckpt(
                    store_key=snapshot.store_key,
                    target_board_id=target_board_id,
                    source_digest=source_digest,
                    source_graph_digest=source_graph_digest,
                    body_snapshot=clean_body,
                    graph=board_latest_graph_rewritten,
                    created_at=snapshot.updated_at,
                ),
            )
        else:
            conflict_entries = ()

        return _BoardCommitPlan(
            is_new_board=False,
            is_conflict_branch=True,
            should_update_board_row=False,
            should_auto_converge_conflict=False,
            source_graph_changed=effective_source_graph_changed,
            effective_accept_graph_source=effective_accept_source,
            baseline_uncertain=merge_decision.baseline_uncertain,
            skip_active_ckpt_overwrite=False,
            ckpt_entries=conflict_entries,
            mark_only_ckpt_ids=(),
            next_source_version=next_source_version,
            next_source_digest=source_digest,
            next_source_graph_digest=source_graph_digest,
            next_target_digest=last_target_digest,
            next_target_graph_digest=last_target_graph_digest,
            current_target_digest=current_target_digest,
            current_target_graph_digest=current_target_graph_digest,
            source_graph_digest=source_graph_digest,
            decision_reason=merge_decision.reason,
        )

    if merge_decision.outcome == "auto_converged":
        return _BoardCommitPlan(
            is_new_board=False,
            is_conflict_branch=False,
            should_update_board_row=False,
            should_auto_converge_conflict=open_conflict_row is not None,
            source_graph_changed=False,
            effective_accept_graph_source="desktop",
            baseline_uncertain=False,
            skip_active_ckpt_overwrite=True,
            ckpt_entries=(),
            mark_only_ckpt_ids=tuple(c["ckpt_id"] for c in pending_ckpts),
            next_source_version=next_source_version,
            next_source_digest=source_digest,
            next_source_graph_digest=source_graph_digest,
            next_target_digest=current_target_digest,
            next_target_graph_digest=current_target_graph_digest,
            current_target_digest=current_target_digest,
            current_target_graph_digest=current_target_graph_digest,
            source_graph_digest=source_graph_digest,
            decision_reason=merge_decision.reason,
        )

    # no_change（例如仅有文献待修补或已处于未解决冲突但副库无新改）
    preserved_target_graph_digest = (
        last_target_graph_digest
        if (last_target_graph_digest and last_target_graph_digest.startswith("v2:"))
        else (baseline_graph_digest if baseline_graph_digest else last_target_graph_digest)
    )
    preserved_source_graph_digest = (
        last_source_graph_digest
        if (last_source_graph_digest and last_source_graph_digest.startswith("v2:"))
        else (baseline_graph_digest if baseline_graph_digest else last_source_graph_digest)
    )
    return _BoardCommitPlan(
        is_new_board=False,
        is_conflict_branch=open_conflict_row is not None,
        should_update_board_row=False,
        should_auto_converge_conflict=False,
        source_graph_changed=prev_conflict_graph_changed,
        effective_accept_graph_source="lite" if prev_conflict_graph_changed else "desktop",
        baseline_uncertain=False,
        skip_active_ckpt_overwrite=True,
        ckpt_entries=(),
        mark_only_ckpt_ids=tuple(c["ckpt_id"] for c in pending_ckpts),
        next_source_version=next_source_version,
        next_source_digest=last_source_digest or source_digest,
        next_source_graph_digest=preserved_source_graph_digest or source_graph_digest,
        next_target_digest=last_target_digest or current_target_digest,
        next_target_graph_digest=preserved_target_graph_digest,
        current_target_digest=current_target_digest,
        current_target_graph_digest=current_target_graph_digest,
        source_graph_digest=source_graph_digest,
        decision_reason=merge_decision.reason,
    )


def _ingest_board_staged_refs_in_tx(
    db: Any,
    *,
    caps: _LedgerCapabilities,
    store_key: str,
    extracted_refs: list[_PreparedRef],
    tx_doc_map: dict[str, str],
    doc_contents_cache: dict[str, str],
    outcome: _BoardCommitOutcome,
    ledger_ts: str,
) -> list[dict[str, Any]]:
    """在事务内逐篇幂等入库已提取的离线暂存文献并登记 lite_sync_doc_map。"""
    staged_bindings: list[dict[str, Any]] = []
    for item in extracted_refs:
        try:
            with db.transaction():
                real_doc_id = _ingest_staged_doc(
                    db,
                    title=item.title,
                    content=item.content,
                    kb_mode=item.kb_mode,
                    source_path=item.source_path,
                    sync_index=False,
                )
                if real_doc_id:
                    outcome.ingested_any_doc = True
                    if item.lite_doc_id:
                        tx_doc_map[item.lite_doc_id] = real_doc_id
                        if caps.has_v27_ledger:
                            _upsert_doc_map_in_tx(
                                db._conn,
                                store_key=store_key,
                                lite_doc_id=item.lite_doc_id,
                                target_doc_id=real_doc_id,
                                updated_at=ledger_ts,
                            )
                    doc_contents_cache[real_doc_id] = item.content
                    staged_bindings.append(
                        {
                            "ref_id": item.ref_id,
                            "node_id": item.node_id,
                            "doc_id": real_doc_id,
                            "role": item.role,
                            "anchor_quote": item.anchor_quote,
                            "anchor_start": item.anchor_start,
                            "anchor_end": item.anchor_end,
                        }
                    )
        except Exception as exc:
            outcome.errors.append(f"ref {item.ref_id}: {exc}")
    return staged_bindings


def _write_planned_checkpoints_in_tx(
    conn: sqlite3.Connection,
    *,
    caps: _LedgerCapabilities,
    snapshot: SourceBoardSnapshot,
    target_board_id: str,
    plan: _BoardCommitPlan,
    desktop_active_ckpt_id: str | None,
    open_conflict_row: sqlite3.Row | None,
    tx_imported_ckpts: set[str],
    outcome: _BoardCommitOutcome,
    ledger_ts: str,
) -> tuple[str | None, str, str]:
    """按规划结果写入活动或待处理归档检查点链，返回 (last_imported_ckpt_id, branch_name, newest_ts)。"""
    is_conflict_branch = plan.is_conflict_branch
    if is_conflict_branch:
        ckpt_branch_name = (
            f"lite-conflict-{hashlib.sha1(f'{snapshot.store_key}:{snapshot.source_board_id}'.encode('utf-8')).hexdigest()[:8]}"
        )
        prev_conflict_ckpt = (
            str(open_conflict_row["source_ckpt_id"])
            if (open_conflict_row is not None and open_conflict_row["source_ckpt_id"])
            else None
        )
        if prev_conflict_ckpt:
            exists_prev = conn.execute(
                "SELECT 1 FROM thought_checkpoints WHERE ckpt_id = ? AND diary_id = ? LIMIT 1",
                (prev_conflict_ckpt, target_board_id),
            ).fetchone()
            parent_ckpt_id: str | None = prev_conflict_ckpt if exists_prev is not None else desktop_active_ckpt_id
        else:
            parent_ckpt_id = desktop_active_ckpt_id
        ckpt_status: Literal["active", "archived"] = "archived"
        ckpt_archive_note: str | None = "离线副库并发修改待解决"
    else:
        parent_ckpt_id = desktop_active_ckpt_id
        ckpt_status = "active"
        ckpt_branch_name = "main"
        ckpt_archive_note = None

    newest_ckpt_ts = snapshot.updated_at
    last_imported_target_ckpt_id: str | None = None
    for c_item, rewritten_graph in plan.ckpt_entries:
        orig_ckpt_id = c_item["ckpt_id"]
        existing_ckpt = conn.execute(
            "SELECT diary_id FROM thought_checkpoints WHERE ckpt_id = ? LIMIT 1",
            (orig_ckpt_id,),
        ).fetchone()
        if existing_ckpt is not None:
            if str(existing_ckpt["diary_id"]) == target_board_id:
                tx_imported_ckpts.add(orig_ckpt_id)
                parent_ckpt_id = orig_ckpt_id
                last_imported_target_ckpt_id = orig_ckpt_id
                continue
            target_ckpt_id = (
                f"ckpt-{hashlib.sha1(f'{snapshot.store_key}:{target_board_id}:{orig_ckpt_id}'.encode('utf-8')).hexdigest()[:12]}"
            )
        else:
            target_ckpt_id = orig_ckpt_id

        try:
            parsed_metrics = json.loads(c_item["metrics_raw"] or "{}")
            if not isinstance(parsed_metrics, dict):
                parsed_metrics = {}
        except (TypeError, ValueError):
            parsed_metrics = {}
        parsed_metrics = {
            **parsed_metrics,
            "synced_from": "lite_store",
            **({"conflict_pending": True} if is_conflict_branch else {}),
        }
        ckpt_ts = _safe_timestamp(c_item["created_at"], snapshot.updated_at)
        if ckpt_ts > newest_ckpt_ts:
            newest_ckpt_ts = ckpt_ts

        _insert_checkpoint_in_tx(
            conn,
            caps=caps,
            ckpt_id=target_ckpt_id,
            diary_id=target_board_id,
            parent_ckpt_id=parent_ckpt_id,
            branch_name=ckpt_branch_name,
            status=ckpt_status,
            body_snapshot=c_item["body_snapshot"],
            graph=rewritten_graph,
            pinned_rag_json="[]",
            prefix_pinned_rag_json="[]",
            archive_note=ckpt_archive_note,
            metrics=parsed_metrics,
            profile_snapshot=None,
            trigger_kind="manual",
            focus_node_id=None,
            created_at=ckpt_ts,
        )
        parent_ckpt_id = target_ckpt_id
        last_imported_target_ckpt_id = target_ckpt_id
        tx_imported_ckpts.add(orig_ckpt_id)
        outcome.checkpoints_imported += 1

        still_unresolved = extract_graph_lite_doc_ids(rewritten_graph)
        if caps.has_unresolved_table and still_unresolved:
            _record_unresolved_refs_in_tx(
                conn,
                store_key=snapshot.store_key,
                source_board_id=snapshot.source_board_id,
                target_board_id=target_board_id,
                target_ckpt_id=target_ckpt_id,
                unresolved_lite_doc_ids=still_unresolved,
                ts=ledger_ts,
            )

    return last_imported_target_ckpt_id, ckpt_branch_name, newest_ckpt_ts


def _commit_single_board(
    db: Any,
    *,
    caps: _LedgerCapabilities,
    snapshot: SourceBoardSnapshot,
    ledger: BoardLedgerState | None,
    planned_target_exists: bool,
    decision: BoardSyncDecision,
    board_row: sqlite3.Row,
    pending_ckpts: list[dict[str, Any]],
    extracted_refs: list[_PreparedRef],
    store_doc_map: dict[str, str],
    legacy_doc_backfill: dict[str, str],
    doc_contents_cache: dict[str, str],
) -> _BoardCommitOutcome:
    clean_title = _safe_str(board_row["title"], 120, default="未命名思考画板")
    clean_body = _safe_body(board_row["body"])
    clean_mood = _safe_optional_tag(board_row["mood"])
    clean_energy = _safe_optional_tag(board_row["energy"])
    source_digest = _board_content_digest(
        title=clean_title,
        body=clean_body,
        mood=clean_mood,
        energy=clean_energy,
    )

    known_target_id = ledger.target_board_id if ledger else None
    last_synced_updated_at = ledger.last_updated_at if ledger else ""
    last_source_version = ledger.last_source_version if ledger else 0
    last_source_digest = ledger.last_source_digest if ledger else ""
    last_target_digest = ledger.last_target_digest if ledger else ""
    last_source_graph_digest = ledger.last_source_graph_digest if ledger else ""
    last_target_graph_digest = ledger.last_target_graph_digest if ledger else ""

    tx_imported_ckpts = set(ledger.imported_ckpt_ids) if ledger else set()
    tx_imported_refs = set(ledger.imported_ref_ids) if ledger else set()
    tx_observed_ckpts = (set(ledger.observed_ckpt_ids) if ledger else set()) | set(snapshot.ckpt_ids)
    tx_observed_refs = (set(ledger.observed_ref_ids) if ledger else set()) | set(snapshot.ref_ids)
    tx_suppressed_ckpts = set(decision.effective_suppressed_ckpts)
    tx_suppressed_refs = set(decision.effective_suppressed_refs)
    tx_doc_map = dict(store_doc_map)

    outcome = _BoardCommitOutcome(
        target_board_id=known_target_id or snapshot.source_board_id,
        imported_ckpt_ids=tx_imported_ckpts,
        imported_ref_ids=tx_imported_refs,
        observed_ckpt_ids=tx_observed_ckpts,
        observed_ref_ids=tx_observed_refs,
        suppressed_ckpt_ids=tx_suppressed_ckpts,
        suppressed_ref_ids=tx_suppressed_refs,
        doc_map=tx_doc_map,
        last_updated_at=max(last_synced_updated_at, snapshot.updated_at),
        deleted_at=ledger.deleted_at if ledger else None,
    )

    # A1 防线：已删除态且无任何实际可提交的新检查点或已提取新文献，不重建画板
    if decision.is_deleted_state and not pending_ckpts and not extracted_refs:
        if caps.has_v27_ledger and known_target_id:
            ts = now_iso()
            with db.transaction():
                _verify_ledger_precondition_in_tx(
                    db._conn,
                    caps=caps,
                    store_key=snapshot.store_key,
                    source_board_id=snapshot.source_board_id,
                    planned_ledger=ledger,
                    planned_target_exists=planned_target_exists,
                )
                _upsert_ledger_in_tx(
                    db._conn,
                    caps=caps,
                    store_key=snapshot.store_key,
                    source_board_id=snapshot.source_board_id,
                    target_board_id=known_target_id,
                    last_updated_at=max(last_synced_updated_at, snapshot.updated_at),
                    imported_ckpt_ids=tx_imported_ckpts,
                    imported_ref_ids=tx_imported_refs,
                    observed_ckpt_ids=tx_observed_ckpts,
                    observed_ref_ids=tx_observed_refs,
                    suppressed_ckpt_ids=tx_suppressed_ckpts,
                    suppressed_ref_ids=tx_suppressed_refs,
                    last_source_version=max(last_source_version, snapshot.content_version),
                    last_source_digest=last_source_digest,
                    last_target_digest=last_target_digest,
                    last_source_graph_digest=last_source_graph_digest,
                    last_target_graph_digest=last_target_graph_digest,
                    deleted_at=(ledger.deleted_at if ledger else None) or ts,
                    updated_at=ts,
                )
            outcome.ledger_written = True
            outcome.deleted_at = (ledger.deleted_at if ledger else None) or ts
        return outcome

    with db.transaction():
        # C4：事务内首步复核账本与删除状态，若与规划时不一致立刻中止并交外层重算
        _verify_ledger_precondition_in_tx(
            db._conn,
            caps=caps,
            store_key=snapshot.store_key,
            source_board_id=snapshot.source_board_id,
            planned_ledger=ledger,
            planned_target_exists=planned_target_exists,
        )

        if known_target_id:
            target_board_id = known_target_id
        elif caps.has_v27_ledger:
            target_board_id = _allocate_target_board_id(
                db._conn,
                store_key=snapshot.store_key,
                source_board_id=snapshot.source_board_id,
            )
        else:
            target_board_id = snapshot.source_board_id
        outcome.target_board_id = target_board_id

        ledger_ts = now_iso()

        if caps.has_v27_ledger and legacy_doc_backfill:
            for lid, tid in legacy_doc_backfill.items():
                _upsert_doc_map_in_tx(
                    db._conn,
                    store_key=snapshot.store_key,
                    lite_doc_id=lid,
                    target_doc_id=tid,
                    updated_at=ledger_ts,
                )

        staged_bindings = _ingest_board_staged_refs_in_tx(
            db,
            caps=caps,
            store_key=snapshot.store_key,
            extracted_refs=extracted_refs,
            tx_doc_map=tx_doc_map,
            doc_contents_cache=doc_contents_cache,
            outcome=outcome,
            ledger_ts=ledger_ts,
        )

        if decision.is_deleted_state and not pending_ckpts and not staged_bindings:
            if caps.has_v27_ledger:
                _upsert_ledger_in_tx(
                    db._conn,
                    caps=caps,
                    store_key=snapshot.store_key,
                    source_board_id=snapshot.source_board_id,
                    target_board_id=target_board_id,
                    last_updated_at=max(last_synced_updated_at, snapshot.updated_at),
                    imported_ckpt_ids=tx_imported_ckpts,
                    imported_ref_ids=tx_imported_refs,
                    observed_ckpt_ids=tx_observed_ckpts,
                    observed_ref_ids=tx_observed_refs,
                    suppressed_ckpt_ids=tx_suppressed_ckpts,
                    suppressed_ref_ids=tx_suppressed_refs,
                    last_source_version=max(last_source_version, snapshot.content_version),
                    last_source_digest=last_source_digest,
                    last_target_digest=last_target_digest,
                    last_source_graph_digest=last_source_graph_digest,
                    last_target_graph_digest=last_target_graph_digest,
                    deleted_at=(ledger.deleted_at if ledger else None) or ledger_ts,
                    updated_at=ledger_ts,
                )
            outcome.deleted_at = (ledger.deleted_at if ledger else None) or ledger_ts
            outcome.ledger_written = True
            return outcome

        # 解析本轮待写入检查点图谱及板面最新图谱，按需批量读取引用文献正文
        parsed_pending_graphs = [parse_graph_json_safe(c["graph_raw"]) for c in pending_ckpts]
        board_latest_graph_raw = parse_graph_json_safe(board_row["graph_json"])
        needed_docs = collect_needed_target_doc_ids(
            [*parsed_pending_graphs, board_latest_graph_raw],
            tx_doc_map,
        )
        batch_load_doc_contents_in_tx(db._conn, needed_docs, doc_contents_cache)

        rewritten_pending_graphs = [
            rewrite_graph_doc_ids(pg, tx_doc_map, doc_contents_cache)
            for pg in parsed_pending_graphs
        ]
        board_latest_graph_rewritten = rewrite_graph_doc_ids(
            board_latest_graph_raw, tx_doc_map, doc_contents_cache
        )

        current_board = db._conn.execute(
            "SELECT board_id, title, body, mood, energy, updated_at FROM thinking_boards WHERE board_id = ? LIMIT 1",
            (target_board_id,),
        ).fetchone()
        latest_active_row = select_latest_active_checkpoint_row(db._conn, target_board_id)
        desktop_active_ckpt_id: str | None = str(latest_active_row["ckpt_id"]) if latest_active_row else None
        open_conflict_row = (
            load_open_conflict_in_tx(
                db._conn,
                store_key=snapshot.store_key,
                source_board_id=snapshot.source_board_id,
                reason="both_modified",
            )
            if caps.has_conflicts_table
            else None
        )

        plan = _plan_board_commit_in_tx(
            db._conn,
            caps=caps,
            snapshot=snapshot,
            ledger=ledger,
            target_board_id=target_board_id,
            clean_title=clean_title,
            clean_body=clean_body,
            clean_mood=clean_mood,
            clean_energy=clean_energy,
            source_digest=source_digest,
            pending_ckpts=pending_ckpts,
            rewritten_pending_graphs=rewritten_pending_graphs,
            board_latest_graph_rewritten=board_latest_graph_rewritten,
            current_board=current_board,
            latest_active_row=latest_active_row,
            open_conflict_row=open_conflict_row,
            tx_doc_map=tx_doc_map,
            doc_contents_cache=doc_contents_cache,
        )

        is_conflict_branch = plan.is_conflict_branch
        next_source_version = plan.next_source_version
        next_source_digest = plan.next_source_digest
        next_source_graph_digest = plan.next_source_graph_digest
        next_target_digest = plan.next_target_digest
        next_target_graph_digest = plan.next_target_graph_digest

        if plan.is_new_board:
            db._conn.execute(
                """
                INSERT INTO thinking_boards(
                    board_id, title, body, mood, energy, archived_at, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?)
                """,
                (
                    target_board_id,
                    clean_title,
                    clean_body,
                    clean_mood,
                    clean_energy,
                    None,
                    snapshot.created_at,
                    snapshot.updated_at,
                ),
            )
            outcome.boards_created += 1
        elif plan.should_update_board_row and current_board is not None:
            monotonic_updated_at = max(str(current_board["updated_at"] or ""), snapshot.updated_at)
            db._conn.execute(
                """
                UPDATE thinking_boards
                SET title = ?, body = ?, mood = ?, energy = ?, updated_at = ?
                WHERE board_id = ?
                """,
                (
                    clean_title,
                    clean_body,
                    clean_mood,
                    clean_energy,
                    monotonic_updated_at,
                    target_board_id,
                ),
            )
            outcome.boards_updated += 1
        elif plan.should_auto_converge_conflict:
            resolve_auto_converged_conflicts_in_tx(
                db._conn,
                store_key=snapshot.store_key,
                source_board_id=snapshot.source_board_id,
                ts=ledger_ts,
            )

        for skipped_cid in plan.mark_only_ckpt_ids:
            tx_imported_ckpts.add(skipped_cid)

        last_imported_target_ckpt_id, ckpt_branch_name, newest_ckpt_ts = _write_planned_checkpoints_in_tx(
            db._conn,
            caps=caps,
            snapshot=snapshot,
            target_board_id=target_board_id,
            plan=plan,
            desktop_active_ckpt_id=desktop_active_ckpt_id,
            open_conflict_row=open_conflict_row,
            tx_imported_ckpts=tx_imported_ckpts,
            outcome=outcome,
            ledger_ts=ledger_ts,
        )

        # D6：冲突待解决期间，文献已安全入库（inbox_documents + lite_sync_doc_map），
        # 但非桌面活动图节点的画板级挂载暂存到冲突详情 pending_ref_bindings，待解决后再按最终活动图核对生效。
        pending_ref_bindings: list[dict[str, Any]] = []
        if is_conflict_branch:
            for binding in staged_bindings:
                pending_ref_bindings.append(
                    {
                        "node_id": binding["node_id"],
                        "doc_id": binding["doc_id"],
                        "role": binding["role"],
                        "anchor_quote": binding["anchor_quote"],
                        "anchor_start": binding["anchor_start"],
                        "anchor_end": binding["anchor_end"],
                    }
                )
                tx_imported_refs.add(binding["ref_id"])
                outcome.references_imported += 1

            conflict_source_ckpt_id = (
                last_imported_target_ckpt_id
                or (
                    str(open_conflict_row["source_ckpt_id"])
                    if (open_conflict_row is not None and open_conflict_row["source_ckpt_id"])
                    else None
                )
            )
            conflict_details: dict[str, Any] = {
                "branch_name": ckpt_branch_name,
                "imported_pending_ckpts": outcome.checkpoints_imported,
                "source_graph_changed": plan.source_graph_changed,
                "effective_accept_graph_source": plan.effective_accept_graph_source,
            }
            if plan.baseline_uncertain:
                conflict_details["baseline_uncertain"] = True
            if pending_ref_bindings:
                conflict_details["pending_ref_bindings"] = pending_ref_bindings

            conflict_id, emitted = upsert_open_conflict_in_tx(
                db._conn,
                store_key=snapshot.store_key,
                source_board_id=snapshot.source_board_id,
                target_board_id=target_board_id,
                reason="both_modified",
                source_title=clean_title,
                source_body=clean_body,
                source_mood=clean_mood,
                source_energy=clean_energy,
                source_version=next_source_version,
                source_digest=source_digest,
                source_graph_digest=plan.source_graph_digest,
                source_ckpt_id=conflict_source_ckpt_id,
                desktop_ckpt_id=desktop_active_ckpt_id,
                desktop_digest=plan.current_target_digest,
                desktop_graph_digest=plan.current_target_graph_digest,
                details=conflict_details,
                ts=ledger_ts,
            )
            if emitted or plan.decision_reason != "open_conflict_unchanged":
                outcome.conflicts.append(
                    {
                        "conflict_id": conflict_id,
                        "store_key": snapshot.store_key,
                        "source_board_id": snapshot.source_board_id,
                        "target_board_id": target_board_id,
                        "reason": "both_modified",
                        "source_ckpt_id": conflict_source_ckpt_id or "",
                        "desktop_ckpt_id": desktop_active_ckpt_id or "",
                    }
                )
        else:
            if newest_ckpt_ts > snapshot.updated_at and not plan.skip_active_ckpt_overwrite:
                db._conn.execute(
                    "UPDATE thinking_boards SET updated_at = MAX(updated_at, ?) WHERE board_id = ?",
                    (newest_ckpt_ts, target_board_id),
                )

            for binding in staged_bindings:
                try:
                    with db.transaction():
                        attach_reference_to_node(
                            db,
                            diary_id=target_board_id,
                            node_id=binding["node_id"],
                            doc_id=binding["doc_id"],
                            role=binding["role"],
                            anchor_quote=binding["anchor_quote"],
                            anchor_start=binding["anchor_start"],
                            anchor_end=binding["anchor_end"],
                        )
                    tx_imported_refs.add(binding["ref_id"])
                    outcome.references_imported += 1
                except Exception as exc:
                    outcome.errors.append(f"bind {binding['ref_id']}: {exc}")

            outcome.checkpoints_repaired = _repair_unresolved_graph_in_tx(
                db._conn,
                caps=caps,
                store_key=snapshot.store_key,
                source_board_id=snapshot.source_board_id,
                target_board_id=target_board_id,
                tx_doc_map=tx_doc_map,
                doc_contents_cache=doc_contents_cache,
                ts=ledger_ts,
            )
            # 修复检查点可能更新活动图谱，重算最新目标图谱摘要，避免下轮被误判为桌面手改
            if outcome.checkpoints_repaired > 0:
                final_active_row = select_latest_active_checkpoint_row(db._conn, target_board_id)
                if final_active_row is not None:
                    next_target_graph_digest = graph_state_digest(
                        parse_graph_json_safe(final_active_row["graph_json"])
                    )

        committed_new_content = bool(
            outcome.checkpoints_imported > 0
            or outcome.references_imported > 0
            or outcome.checkpoints_repaired > 0
        )
        final_deleted_at: str | None = (
            None
            if (not decision.is_deleted_state or committed_new_content)
            else ((ledger.deleted_at if ledger else None) or ledger_ts)
        )
        outcome.deleted_at = final_deleted_at

        if caps.has_v27_ledger:
            _upsert_ledger_in_tx(
                db._conn,
                caps=caps,
                store_key=snapshot.store_key,
                source_board_id=snapshot.source_board_id,
                target_board_id=target_board_id,
                last_updated_at=max(last_synced_updated_at, snapshot.updated_at),
                imported_ckpt_ids=tx_imported_ckpts,
                imported_ref_ids=tx_imported_refs,
                observed_ckpt_ids=tx_observed_ckpts,
                observed_ref_ids=tx_observed_refs,
                suppressed_ckpt_ids=tx_suppressed_ckpts,
                suppressed_ref_ids=tx_suppressed_refs,
                last_source_version=next_source_version,
                last_source_digest=next_source_digest,
                last_target_digest=next_target_digest,
                last_source_graph_digest=next_source_graph_digest,
                last_target_graph_digest=next_target_graph_digest,
                deleted_at=final_deleted_at,
                updated_at=now_iso(),
            )
            outcome.ledger_written = True

    return outcome


def _check_legacy_ownership_conflict(
    db: Any,
    *,
    snapshot: SourceBoardSnapshot,
    ledger: BoardLedgerState,
    unscoped_claimants: dict[str, list[tuple[str, tuple[str, ...]]]],
    use_sql_ledger: bool,
) -> bool:
    if ledger.from_db:
        return False

    target_id = ledger.target_board_id
    if use_sql_ledger:
        with db._lock:
            existing_owner = db._conn.execute(
                """
                SELECT store_key FROM lite_sync_ledger
                WHERE target_board_id = ? AND store_key <> ?
                LIMIT 1
                """,
                (target_id, snapshot.store_key),
            ).fetchone()
        if existing_owner is not None:
            return True

    if not ledger.legacy_unscoped:
        return False

    claimants = unscoped_claimants.get(snapshot.source_board_id, [])
    if len(claimants) <= 1:
        return False

    with db._lock:
        main_ckpt_ids = {
            str(r["ckpt_id"])
            for r in db._conn.execute(
                "SELECT ckpt_id FROM thought_checkpoints WHERE diary_id = ?",
                (target_id,),
            ).fetchall()
        }
    if not main_ckpt_ids:
        return True
    matching_stores = [
        sk for sk, cids in claimants if any(cid in main_ckpt_ids for cid in cids)
    ]
    if len(matching_stores) == 1 and matching_stores[0] == snapshot.store_key:
        return False
    return True


def _backfill_legacy_ledger(
    db: Any,
    lite_conn: sqlite3.Connection,
    *,
    caps: _LedgerCapabilities,
    snapshot: SourceBoardSnapshot,
    ledger: BoardLedgerState,
    planned_target_exists: bool,
    decision: BoardSyncDecision,
    legacy_doc_backfill: dict[str, str],
) -> None:
    """升级后在无增量同步路径中原子补录 SQLite 账本、文献映射与已删除状态（不写业务表）。"""
    board_row = lite_conn.execute(
        "SELECT title, body, mood, energy, graph_json FROM boards WHERE board_id = ? LIMIT 1",
        (snapshot.source_board_id,),
    ).fetchone()
    source_digest = ""
    source_graph_digest = ""
    if board_row is not None:
        source_digest = _board_content_digest(
            title=_safe_str(board_row["title"], 120, default="未命名思考画板"),
            body=_safe_body(board_row["body"]),
            mood=_safe_optional_tag(board_row["mood"]),
            energy=_safe_optional_tag(board_row["energy"]),
        )
        source_graph_digest = graph_state_digest(parse_graph_json_safe(board_row["graph_json"]))

    ts = now_iso()
    with db.transaction():
        _verify_ledger_precondition_in_tx(
            db._conn,
            caps=caps,
            store_key=snapshot.store_key,
            source_board_id=snapshot.source_board_id,
            planned_ledger=ledger,
            planned_target_exists=planned_target_exists,
        )
        target_row = db._conn.execute(
            "SELECT title, body, mood, energy FROM thinking_boards WHERE board_id = ? LIMIT 1",
            (ledger.target_board_id,),
        ).fetchone()
        target_exists = target_row is not None
        target_digest = ""
        target_graph_digest = ""
        if target_row is not None:
            target_digest = _board_content_digest(
                title=str(target_row["title"] or ""),
                body=str(target_row["body"] or ""),
                mood=target_row["mood"],
                energy=target_row["energy"],
            )
            # D2：仅从已导入共同祖先检查点还原图谱基线，绝不直接把可能已被本地修改的活动图当成上次同步基线
            baseline_ckpt = _reconstruct_baseline_checkpoint_in_tx(
                db._conn,
                caps=caps,
                store_key=snapshot.store_key,
                target_board_id=ledger.target_board_id,
                imported_ckpt_ids=ledger.imported_ckpt_ids,
            )
            if baseline_ckpt is not None:
                target_graph_digest = graph_state_digest(parse_graph_json_safe(baseline_ckpt["graph_json"]))

        observed_ckpts = set(ledger.observed_ckpt_ids) | set(snapshot.ckpt_ids)
        observed_refs = set(ledger.observed_ref_ids) | set(snapshot.ref_ids)
        if target_exists:
            deleted_at: str | None = None
            suppressed_ckpts = set(decision.effective_suppressed_ckpts)
            suppressed_refs = set(decision.effective_suppressed_refs)
        else:
            deleted_at = ledger.deleted_at or ts
            suppressed_ckpts = set(observed_ckpts)
            suppressed_refs = set(observed_refs)

        _upsert_ledger_in_tx(
            db._conn,
            caps=caps,
            store_key=snapshot.store_key,
            source_board_id=snapshot.source_board_id,
            target_board_id=ledger.target_board_id,
            last_updated_at=max(ledger.last_updated_at, snapshot.updated_at),
            imported_ckpt_ids=ledger.imported_ckpt_ids,
            imported_ref_ids=ledger.imported_ref_ids,
            observed_ckpt_ids=observed_ckpts,
            observed_ref_ids=observed_refs,
            suppressed_ckpt_ids=suppressed_ckpts,
            suppressed_ref_ids=suppressed_refs,
            last_source_version=max(ledger.last_source_version, snapshot.content_version),
            last_source_digest=source_digest or ledger.last_source_digest,
            last_target_digest=target_digest or ledger.last_target_digest,
            last_source_graph_digest=source_graph_digest or ledger.last_source_graph_digest,
            last_target_graph_digest=target_graph_digest or ledger.last_target_graph_digest,
            deleted_at=deleted_at,
            updated_at=ts,
        )
        for lid, tid in legacy_doc_backfill.items():
            _upsert_doc_map_in_tx(
                db._conn,
                store_key=snapshot.store_key,
                lite_doc_id=lid,
                target_doc_id=tid,
                updated_at=ts,
            )


def _migrate_json_mirror_store_key(
    json_boards_state: dict[str, Any],
    store_doc_maps_json: dict[str, dict[str, str]],
    *,
    old_store_key: str,
    new_store_key: str,
) -> bool:
    changed = False
    prefix = f"{old_store_key}::"
    for key in list(json_boards_state.keys()):
        if key.startswith(prefix):
            bid = key[len(prefix) :]
            new_key = f"{new_store_key}::{bid}"
            if new_key not in json_boards_state:
                json_boards_state[new_key] = json_boards_state[key]
            json_boards_state.pop(key, None)
            changed = True
    if old_store_key in store_doc_maps_json:
        merged = dict(store_doc_maps_json.pop(old_store_key))
        merged.update(store_doc_maps_json.get(new_store_key, {}))
        store_doc_maps_json[new_store_key] = merged
        changed = True
    return changed


def _sync_single_board_with_replan(
    db: Any,
    lite_conn: sqlite3.Connection,
    *,
    caps: _LedgerCapabilities,
    tables: set[str],
    store_key: str,
    initial_snapshot: SourceBoardSnapshot,
    json_boards_state: dict[str, Any],
    store_doc_map: dict[str, str],
    legacy_doc_backfill: dict[str, str],
    doc_contents_cache: dict[str, str],
    unscoped_claimants: dict[str, list[tuple[str, tuple[str, ...]]]],
    now_fallback: str,
    preloaded: _StoreSyncPreload | None = None,
) -> tuple[dict[str, Any], dict[str, str], bool, bool]:
    """对单块画板执行 规划 -> 分批加载 -> 事务外提取 -> 事务内复核提交，支持并发变更重算。"""
    delta: dict[str, Any] = {
        "boards_created": 0,
        "boards_updated": 0,
        "checkpoints_imported": 0,
        "checkpoints_repaired": 0,
        "references_imported": 0,
        "conflicts": [],
        "errors": [],
    }
    has_ckpts_table = "checkpoints" in tables
    has_refs_table = "references_staging" in tables
    snap = initial_snapshot
    extracted_cache: dict[str, _PreparedRef] = {}
    state_dirty = False
    ingested_any_doc = False
    current_doc_map = store_doc_map
    current_legacy_backfill = legacy_doc_backfill

    for _attempt in range(MAX_REPLAN_ATTEMPTS):
        if _attempt == 0 and preloaded is not None:
            ledger = preloaded.ledgers_by_source.get(snap.source_board_id)
            if ledger is None:
                legacy_conflict = False
            elif ledger.from_db:
                legacy_conflict = False
            elif ledger.legacy_unscoped and len(unscoped_claimants.get(snap.source_board_id, [])) > 1:
                legacy_conflict = _check_legacy_ownership_conflict(
                    db,
                    snapshot=snap,
                    ledger=ledger,
                    unscoped_claimants=unscoped_claimants,
                    use_sql_ledger=caps.has_v27_ledger,
                )
            else:
                legacy_conflict = bool(
                    caps.has_v27_ledger and ledger.target_board_id in preloaded.other_store_owned_targets
                )
            existing_target = bool(ledger is not None and ledger.target_board_id in preloaded.existing_target_ids)
            open_unresolved = set(preloaded.unresolved_by_source.get(snap.source_board_id, ()))
            has_open_conflict = snap.source_board_id in preloaded.open_both_modified_sources
        else:
            ledger = _load_ledger_entry(
                db,
                store_key=store_key,
                source_board_id=snap.source_board_id,
                json_boards_state=json_boards_state,
                caps=caps,
            )
            legacy_conflict = (
                _check_legacy_ownership_conflict(
                    db,
                    snapshot=snap,
                    ledger=ledger,
                    unscoped_claimants=unscoped_claimants,
                    use_sql_ledger=caps.has_v27_ledger,
                )
                if ledger is not None
                else False
            )
            existing_target = False
            if ledger is not None:
                with db._lock:
                    existing_target = (
                        db._conn.execute(
                            "SELECT 1 FROM thinking_boards WHERE board_id = ? LIMIT 1",
                            (ledger.target_board_id,),
                        ).fetchone()
                        is not None
                    )
            open_unresolved = _load_open_unresolved_lite_docs(
                db,
                store_key=store_key,
                source_board_id=snap.source_board_id,
                has_unresolved_table=caps.has_unresolved_table,
            )
            has_open_conflict = _has_open_board_conflict(
                db,
                store_key=store_key,
                source_board_id=snap.source_board_id,
                has_conflicts_table=caps.has_conflicts_table,
            )

        decision = plan_board_sync(
            snap,
            ledger,
            existing_target_in_main=existing_target,
            open_unresolved_lite_docs=open_unresolved,
            store_doc_map=current_doc_map,
            use_sql_ledger=caps.has_v27_ledger,
            legacy_ownership_conflict=legacy_conflict,
            has_open_conflict=has_open_conflict,
        )

        if decision.action == "skip":
            return delta, current_doc_map, state_dirty, ingested_any_doc

        if decision.action == "conflict_legacy_ownership":
            target_id = ledger.target_board_id if ledger else snap.source_board_id
            if caps.has_conflicts_table:
                with db.transaction():
                    cid, _ = upsert_open_conflict_in_tx(
                        db._conn,
                        store_key=store_key,
                        source_board_id=snap.source_board_id,
                        target_board_id=target_id,
                        reason="legacy_ownership_conflict",
                        details={"claimants": len(unscoped_claimants.get(snap.source_board_id, []))},
                    )
            else:
                cid = ""
            delta["conflicts"].append(
                {
                    **({"conflict_id": cid} if cid else {}),
                    "store_key": store_key,
                    "source_board_id": snap.source_board_id,
                    "target_board_id": target_id,
                    "reason": "legacy_ownership_conflict",
                }
            )
            return delta, current_doc_map, state_dirty, ingested_any_doc

        if decision.action == "check_conflict_convergence" and ledger is not None:
            try:
                _check_and_resolve_open_conflict_convergence(
                    db,
                    caps=caps,
                    snapshot=snap,
                    ledger=ledger,
                    planned_target_exists=existing_target,
                )
            except _StaleSyncPlanError:
                continue
            return delta, current_doc_map, state_dirty, ingested_any_doc

        if decision.action == "backfill_ledger_only" and ledger is not None:
            try:
                _backfill_legacy_ledger(
                    db,
                    lite_conn,
                    caps=caps,
                    snapshot=snap,
                    ledger=ledger,
                    planned_target_exists=existing_target,
                    decision=decision,
                    legacy_doc_backfill=current_legacy_backfill,
                )
                json_boards_state[f"{store_key}::{snap.source_board_id}"] = {
                    "target_board_id": ledger.target_board_id,
                    "last_updated_at": max(ledger.last_updated_at, snap.updated_at),
                    "imported_ckpt_ids": sorted(ledger.imported_ckpt_ids),
                    "imported_ref_ids": sorted(ledger.imported_ref_ids),
                    "observed_ckpt_ids": sorted(set(ledger.observed_ckpt_ids) | set(snap.ckpt_ids)),
                    "observed_ref_ids": sorted(set(ledger.observed_ref_ids) | set(snap.ref_ids)),
                    "last_source_version": max(ledger.last_source_version, snap.content_version),
                }
                state_dirty = True
            except _StaleSyncPlanError:
                continue
            except Exception as exc:
                delta["errors"].append(f"backfill {snap.source_board_id}: {exc}")
            return delta, current_doc_map, state_dirty, ingested_any_doc

        if decision.action == "record_deleted_advance" and ledger is not None:
            next_updated_at = max(ledger.last_updated_at, snap.updated_at)
            ts = now_iso()
            try:
                if caps.has_v27_ledger:
                    with db.transaction():
                        _verify_ledger_precondition_in_tx(
                            db._conn,
                            caps=caps,
                            store_key=store_key,
                            source_board_id=snap.source_board_id,
                            planned_ledger=ledger,
                            planned_target_exists=existing_target,
                        )
                        _upsert_ledger_in_tx(
                            db._conn,
                            caps=caps,
                            store_key=store_key,
                            source_board_id=snap.source_board_id,
                            target_board_id=ledger.target_board_id,
                            last_updated_at=next_updated_at,
                            imported_ckpt_ids=ledger.imported_ckpt_ids,
                            imported_ref_ids=ledger.imported_ref_ids,
                            observed_ckpt_ids=set(ledger.observed_ckpt_ids) | set(snap.ckpt_ids),
                            observed_ref_ids=set(ledger.observed_ref_ids) | set(snap.ref_ids),
                            suppressed_ckpt_ids=decision.effective_suppressed_ckpts,
                            suppressed_ref_ids=decision.effective_suppressed_refs,
                            last_source_version=max(ledger.last_source_version, snap.content_version),
                            last_source_digest=ledger.last_source_digest,
                            last_target_digest=ledger.last_target_digest,
                            last_source_graph_digest=ledger.last_source_graph_digest,
                            last_target_graph_digest=ledger.last_target_graph_digest,
                            deleted_at=ledger.deleted_at or ts,
                            updated_at=ts,
                        )
            except _StaleSyncPlanError:
                continue
            json_boards_state[f"{store_key}::{snap.source_board_id}"] = {
                "target_board_id": ledger.target_board_id,
                "last_updated_at": next_updated_at,
                "imported_ckpt_ids": sorted(ledger.imported_ckpt_ids),
                "imported_ref_ids": sorted(ledger.imported_ref_ids),
                "observed_ckpt_ids": sorted(set(ledger.observed_ckpt_ids) | set(snap.ckpt_ids)),
                "observed_ref_ids": sorted(set(ledger.observed_ref_ids) | set(snap.ref_ids)),
                "suppressed_ckpt_ids": sorted(decision.effective_suppressed_ckpts),
                "suppressed_ref_ids": sorted(decision.effective_suppressed_refs),
                "last_source_version": max(ledger.last_source_version, snap.content_version),
            }
            state_dirty = True
            return delta, current_doc_map, state_dirty, ingested_any_doc

        # action == "sync_work"
        try:
            b_row, pending_ckpts, pending_refs = _load_board_full_work(
                lite_conn,
                source_board_id=snap.source_board_id,
                pending_ckpt_ids=decision.pending_ckpt_ids,
                pending_ref_ids=decision.pending_ref_ids,
                has_ckpts_table=has_ckpts_table,
                has_refs_table=has_refs_table,
                synth_fallback=snap.synth_fallback,
                expected_snapshot=snap,
            )
        except _SourceSnapshotChangedError:
            rescanned = _rescan_single_board_snapshot(
                lite_conn,
                store_key=store_key,
                source_board_id=snap.source_board_id,
                tables=tables,
                now_fallback=now_fallback,
            )
            if rescanned is None:
                return delta, current_doc_map, state_dirty, ingested_any_doc
            snap = rescanned
            continue

        if b_row is None:
            return delta, current_doc_map, state_dirty, ingested_any_doc

        extracted_refs, extract_errors = _prepare_extracted_refs(
            pending_refs,
            cached_by_ref_id=extracted_cache,
        )

        try:
            outcome = _commit_single_board(
                db,
                caps=caps,
                snapshot=snap,
                ledger=ledger,
                planned_target_exists=existing_target,
                decision=decision,
                board_row=b_row,
                pending_ckpts=pending_ckpts,
                extracted_refs=extracted_refs,
                store_doc_map=current_doc_map,
                legacy_doc_backfill=current_legacy_backfill,
                doc_contents_cache=doc_contents_cache,
            )
        except _StaleSyncPlanError:
            continue
        except Exception as exc:
            delta["errors"].extend(extract_errors)
            delta["errors"].append(f"board {snap.source_board_id}: {exc}")
            return delta, current_doc_map, state_dirty, ingested_any_doc

        delta["errors"].extend(extract_errors)
        delta["boards_created"] += outcome.boards_created
        delta["boards_updated"] += outcome.boards_updated
        delta["checkpoints_imported"] += outcome.checkpoints_imported
        delta["checkpoints_repaired"] += outcome.checkpoints_repaired
        delta["references_imported"] += outcome.references_imported
        delta["conflicts"].extend(outcome.conflicts)
        delta["errors"].extend(outcome.errors)
        current_doc_map = outcome.doc_map
        current_legacy_backfill = {}
        if outcome.ingested_any_doc:
            ingested_any_doc = True
        if preloaded is not None and outcome.boards_created > 0 and outcome.target_board_id:
            preloaded.existing_target_ids.add(outcome.target_board_id)

        json_boards_state[f"{store_key}::{snap.source_board_id}"] = {
            "target_board_id": outcome.target_board_id,
            "last_updated_at": outcome.last_updated_at,
            "imported_ckpt_ids": sorted(outcome.imported_ckpt_ids),
            "imported_ref_ids": sorted(outcome.imported_ref_ids),
            "observed_ckpt_ids": sorted(outcome.observed_ckpt_ids),
            "observed_ref_ids": sorted(outcome.observed_ref_ids),
            "suppressed_ckpt_ids": sorted(outcome.suppressed_ckpt_ids),
            "suppressed_ref_ids": sorted(outcome.suppressed_ref_ids),
            "last_source_version": max(ledger.last_source_version if ledger else 0, snap.content_version),
        }
        state_dirty = True
        return delta, current_doc_map, state_dirty, ingested_any_doc

    delta["errors"].append(f"board {snap.source_board_id}: sync_replan_exhausted")
    return delta, current_doc_map, state_dirty, ingested_any_doc


def sync_lite_stores_to_db(
    db: Any,
    *,
    store_paths: Iterable[Path] | None = None,
    state_path: Path | None = None,
) -> dict[str, Any]:
    """扫描已登记的离线副库并将新增/更新的思考画板、图谱检查点与暂存文献源节点幂等合入主库。"""
    paths = [Path(p).expanduser() for p in store_paths] if store_paths is not None else discover_lite_store_paths(db)
    resolved_state_path = state_path or _default_state_path(db)
    sync_state, state_read_err = _load_sync_state(resolved_state_path)
    json_boards_state: dict[str, Any] = sync_state["boards"]
    legacy_global_json_doc_map: dict[str, str] = sync_state["doc_map"]
    store_doc_maps_json: dict[str, dict[str, str]] = sync_state["store_doc_maps"]
    doc_contents_cache: dict[str, str] = {}
    caps = _ledger_capabilities(db)

    summary: dict[str, Any] = {
        "scanned_stores": 0,
        "boards_created": 0,
        "boards_updated": 0,
        "checkpoints_imported": 0,
        "checkpoints_repaired": 0,
        "references_imported": 0,
        "inbox_imported": 0,
        "identities_migrated": 0,
        "conflicts": [],
        "errors": [],
    }
    if state_read_err:
        summary["errors"].append(state_read_err)
    if not paths:
        return summary

    state_dirty = False
    ingested_any_doc = False
    now_fallback = now_iso()

    opened_stores: list[tuple[Path, sqlite3.Connection, set[str], StoreIdentityInfo, list[SourceBoardSnapshot]]] = []
    unscoped_claimants: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
    legacy_key_claimants: dict[str, int] = {}

    for store_path in paths:
        if not store_path.is_file():
            continue
        try:
            lite_conn = _open_readonly_sqlite(store_path)
        except sqlite3.Error as exc:
            summary["errors"].append(f"{store_path.name}: {exc}")
            continue
        try:
            tables = {
                str(r["name"])
                for r in lite_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "boards" not in tables:
                lite_conn.close()
                continue
            identity = resolve_store_identity(store_path, lite_conn, tables)
            snapshots = _scan_source_board_snapshots(
                lite_conn,
                store_key=identity.store_key,
                tables=tables,
                now_fallback=now_fallback,
            )
            if identity.store_key.startswith("meta:") and not identity.is_explicit_reset:
                cand_legacy = identity.declared_legacy_key or identity.path_store_key
                legacy_key_claimants[cand_legacy] = legacy_key_claimants.get(cand_legacy, 0) + 1
            for snap in snapshots:
                if (
                    snap.source_board_id in json_boards_state
                    and f"{identity.store_key}::{snap.source_board_id}" not in json_boards_state
                ):
                    unscoped_claimants.setdefault(snap.source_board_id, []).append(
                        (identity.store_key, snap.ckpt_ids)
                    )
            opened_stores.append((store_path, lite_conn, tables, identity, snapshots))
        except sqlite3.Error as exc:
            summary["errors"].append(f"{store_path.name}: {exc}")
            lite_conn.close()

    for store_path, lite_conn, tables, identity, snapshots in opened_stores:
        try:
            summary["scanned_stores"] += 1
            store_key = identity.store_key
            ambiguous_board_ids: set[str] = set()

            # C1：旧副库升级获得稳定 store_id 时的安全账本迁移核验
            if caps.has_v27_ledger and store_key.startswith("meta:") and not identity.is_explicit_reset:
                candidate_legacy_key = identity.declared_legacy_key or identity.path_store_key
                has_new, legacy_rows, target_owners, target_ckpts = load_legacy_migration_inputs(
                    db,
                    new_store_key=store_key,
                    candidate_legacy_key=candidate_legacy_key,
                    has_v28_cols=caps.has_v28_cols,
                )
                verdict = evaluate_legacy_identity_migration(
                    identity=identity,
                    snapshots=snapshots,
                    has_existing_new_key_rows=has_new,
                    candidate_legacy_key=candidate_legacy_key,
                    legacy_rows=legacy_rows,
                    target_owners_by_board=target_owners,
                    target_existing_ckpts=target_ckpts,
                    candidate_claimants_count=legacy_key_claimants.get(candidate_legacy_key, 1),
                )
                if verdict.action == "migrate" and verdict.legacy_store_key:
                    mig_ts = now_iso()
                    with db.transaction():
                        migrate_legacy_store_identity_in_tx(
                            db._conn,
                            old_store_key=verdict.legacy_store_key,
                            new_store_key=store_key,
                            updated_at=mig_ts,
                        )
                    summary["identities_migrated"] += 1
                    if _migrate_json_mirror_store_key(
                        json_boards_state,
                        store_doc_maps_json,
                        old_store_key=verdict.legacy_store_key,
                        new_store_key=store_key,
                    ):
                        state_dirty = True
                elif verdict.action == "conflict_ambiguous" and verdict.legacy_store_key:
                    legacy_by_board = {r.source_board_id: r for r in legacy_rows}
                    affected_boards = sorted(
                        {s.source_board_id for s in snapshots if s.source_board_id in legacy_by_board}
                        | ({s.source_board_id for s in snapshots} if identity.declared_legacy_key else set())
                    )
                    if not affected_boards and legacy_rows:
                        affected_boards = [legacy_rows[0].source_board_id]
                    ambiguous_board_ids.update(affected_boards)
                    for bid in affected_boards:
                        target_id = legacy_by_board[bid].target_board_id if bid in legacy_by_board else bid
                        cid = ""
                        emitted = True
                        if caps.has_conflicts_table:
                            with db.transaction():
                                cid, emitted = upsert_open_conflict_in_tx(
                                    db._conn,
                                    store_key=store_key,
                                    source_board_id=bid,
                                    target_board_id=target_id,
                                    reason="identity_ambiguous",
                                    details={
                                        "legacy_store_key": verdict.legacy_store_key,
                                        "verdict_reason": verdict.reason,
                                        **verdict.evidence,
                                    },
                                )
                        if emitted:
                            summary["conflicts"].append(
                                {
                                    **({"conflict_id": cid} if cid else {}),
                                    "store_key": store_key,
                                    "source_board_id": bid,
                                    "target_board_id": target_id,
                                    "reason": "identity_ambiguous",
                                }
                            )

            has_refs_table = "references_staging" in tables
            owned_lite_docs = _collect_store_lite_doc_ids(lite_conn, has_refs_table=has_refs_table)
            store_doc_map, legacy_doc_backfill = _load_store_doc_map(
                db,
                store_key=store_key,
                use_sql_ledger=caps.has_v27_ledger,
                store_scoped_json_map=store_doc_maps_json.get(store_key, {}),
                legacy_global_json_map=legacy_global_json_doc_map,
                owned_lite_doc_ids=owned_lite_docs,
            )

            store_preload = _preload_store_sync_context(
                db,
                store_key=store_key,
                snapshots=[s for s in snapshots if s.source_board_id not in ambiguous_board_ids],
                json_boards_state=json_boards_state,
                caps=caps,
            )

            for snap in snapshots:
                if snap.source_board_id in ambiguous_board_ids:
                    continue
                delta, store_doc_map, board_dirty, board_ingested = _sync_single_board_with_replan(
                    db,
                    lite_conn,
                    caps=caps,
                    tables=tables,
                    store_key=store_key,
                    initial_snapshot=snap,
                    json_boards_state=json_boards_state,
                    store_doc_map=store_doc_map,
                    legacy_doc_backfill=legacy_doc_backfill,
                    doc_contents_cache=doc_contents_cache,
                    unscoped_claimants=unscoped_claimants,
                    now_fallback=now_fallback,
                    preloaded=store_preload,
                )
                summary["boards_created"] += delta["boards_created"]
                summary["boards_updated"] += delta["boards_updated"]
                summary["checkpoints_imported"] += delta["checkpoints_imported"]
                summary["checkpoints_repaired"] += delta["checkpoints_repaired"]
                summary["references_imported"] += delta["references_imported"]
                summary["conflicts"].extend(delta["conflicts"])
                summary["errors"].extend(delta["errors"])
                if board_dirty:
                    legacy_doc_backfill = {}
                    if store_doc_map:
                        store_doc_maps_json[store_key] = dict(store_doc_map)
                    state_dirty = True
                if board_ingested:
                    ingested_any_doc = True

            if "inbox_staging" in tables:
                pending_inbox_ids = [
                    did
                    for id_row in lite_conn.execute(
                        "SELECT doc_id FROM inbox_staging ORDER BY created_at ASC, rowid ASC"
                    ).fetchall()
                    if (did := str(id_row["doc_id"] or "").strip()) and did not in store_doc_map
                ]
                inbox_rows: list[sqlite3.Row] = []
                for offset in range(0, len(pending_inbox_ids), 200):
                    batch_ids = pending_inbox_ids[offset : offset + 200]
                    placeholders = ",".join("?" for _ in batch_ids)
                    inbox_rows.extend(
                        lite_conn.execute(
                            f"SELECT doc_id, title, content, kb_mode, source_path "
                            f"FROM inbox_staging WHERE doc_id IN ({placeholders}) "
                            f"ORDER BY created_at ASC, rowid ASC",
                            batch_ids,
                        ).fetchall()
                    )
                for irow in inbox_rows:
                    lite_doc_id = str(irow["doc_id"] or "").strip()
                    if not lite_doc_id or lite_doc_id in store_doc_map:
                        continue
                    ititle = str(irow["title"] or "").strip()[:300] or "插件沉淀资料"
                    icontent = str(irow["content"] or "").strip()
                    if not icontent:
                        continue
                    ikb = str(irow["kb_mode"] or "sidecar").strip()
                    if ikb not in ("context", "sidecar", "off"):
                        ikb = "sidecar"
                    safe_src = normalize_safe_source_path(irow["source_path"])
                    try:
                        ing = find_or_ingest_document(
                            db,
                            title=ititle,
                            content=icontent,
                            source_kind="paste",
                            source_path=safe_src,
                        )
                        target_doc_id = str(ing.get("doc_id") or "")
                        if target_doc_id:
                            set_knowledge_document_mode(db, target_doc_id, ikb, sync_index=False)
                            store_doc_map[lite_doc_id] = target_doc_id
                            if caps.has_v27_ledger:
                                with db.transaction():
                                    _upsert_doc_map_in_tx(
                                        db._conn,
                                        store_key=store_key,
                                        lite_doc_id=lite_doc_id,
                                        target_doc_id=target_doc_id,
                                        updated_at=now_iso(),
                                    )
                            store_doc_maps_json[store_key] = dict(store_doc_map)
                            summary["inbox_imported"] += 1
                            ingested_any_doc = True
                            state_dirty = True
                    except Exception as exc:
                        summary["errors"].append(f"{store_path.name}:{lite_doc_id}: {exc}")
        except sqlite3.Error as exc:
            summary["errors"].append(f"{store_path.name}: {exc}")
        finally:
            lite_conn.close()

    if ingested_any_doc:
        try:
            from .memory.index import CascadeIndexer

            CascadeIndexer.sync_inbox_documents(db)
        except Exception as exc:
            logger.debug("lite_sync_cascade_inbox_refresh_failed error=%s", type(exc).__name__)

    if state_dirty:
        sync_state["version"] = 3
        sync_state["boards"] = json_boards_state
        sync_state["store_doc_maps"] = store_doc_maps_json
        try:
            _save_sync_state(resolved_state_path, sync_state)
        except OSError as exc:
            summary["errors"].append(f"state_file_write: {type(exc).__name__}")

    return summary
