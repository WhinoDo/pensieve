"""离线副库来源身份兼容、核验与原子账本迁移（保护 C1）。

职责：
1. 解析副库来源身份（稳定 ``store_meta.store_id`` 优先，保留旧路径哈希与显式克隆重置标记）；
2. 当旧副库首次升级获得稳定 ID 时，严格核验旧来源键、画板 ID、已导入/已观察/已抑制检查点集合及目标归属；
3. 唯一匹配时在同一主库事务内原子迁移账本、文献映射、未解析引用与冲突记录；
4. 证据不足或存在冲突时绝不按路径或画板 ID 盲目合并，返回可诊断归属冲突；
5. 提供只读重复画板候选扫描器，给出证据但不自动删除任何可能有独立编辑的分支。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Literal


def _clean_meta_str(raw: Any, max_len: int = 64) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.replace("\0", "").strip()
    return cleaned[:max_len] if cleaned else None


def parse_str_id_set(raw: Any) -> frozenset[str]:
    """将 JSON 字符串或可迭代对象规范化为非空字符串集合（去重且容忍损坏载荷）。"""
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw or "[]")
        except (TypeError, ValueError):
            parsed = []
    elif isinstance(raw, (list, set, tuple, frozenset)):
        parsed = list(raw)
    else:
        parsed = []
    if not isinstance(parsed, list):
        return frozenset()
    return frozenset(str(x) for x in parsed if isinstance(x, str) and x)


def path_store_key_for(store_path: Path) -> str:
    resolved = str(store_path.expanduser().resolve())
    return "store-" + hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class StoreIdentityInfo:
    store_key: str
    path_store_key: str
    meta_store_id: str | None = None
    declared_legacy_key: str | None = None
    is_explicit_reset: bool = False


@dataclass(frozen=True)
class LegacyLedgerRow:
    source_board_id: str
    target_board_id: str
    imported_ckpt_ids: frozenset[str]
    observed_ckpt_ids: frozenset[str]
    suppressed_ckpt_ids: frozenset[str]
    deleted_at: str | None


@dataclass(frozen=True)
class LegacyMigrationVerdict:
    action: Literal["none", "migrate", "conflict_ambiguous"]
    legacy_store_key: str | None = None
    matched_board_ids: tuple[str, ...] = ()
    reason: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)


def resolve_store_identity(
    store_path: Path,
    lite_conn: sqlite3.Connection,
    tables: set[str],
) -> StoreIdentityInfo:
    """解析副库来源身份及旧来源兼容线索。"""
    p_key = path_store_key_for(store_path)
    meta_store_id: str | None = None
    declared_legacy_key: str | None = None
    is_explicit_reset = False

    if "store_meta" in tables:
        try:
            rows = lite_conn.execute(
                "SELECT key, value FROM store_meta "
                "WHERE key IN ('store_id', 'legacy_store_key', 'store_id_reset_at')"
            ).fetchall()
            meta = {str(r["key"]): r["value"] for r in rows}
            meta_store_id = _clean_meta_str(meta.get("store_id"), 64)
            declared_legacy_key = _clean_meta_str(meta.get("legacy_store_key"), 64)
            is_explicit_reset = bool(_clean_meta_str(meta.get("store_id_reset_at"), 64))
        except sqlite3.Error:
            pass

    if meta_store_id:
        return StoreIdentityInfo(
            store_key=f"meta:{meta_store_id}",
            path_store_key=p_key,
            meta_store_id=meta_store_id,
            declared_legacy_key=None if is_explicit_reset else declared_legacy_key,
            is_explicit_reset=is_explicit_reset,
        )
    return StoreIdentityInfo(
        store_key=p_key,
        path_store_key=p_key,
        meta_store_id=None,
        declared_legacy_key=None,
        is_explicit_reset=False,
    )


def _scoped_target_ckpt_id(store_key: str, target_board_id: str, orig_ckpt_id: str) -> str:
    seed = f"{store_key}:{target_board_id}:{orig_ckpt_id}"
    return f"ckpt-{hashlib.sha1(seed.encode('utf-8')).hexdigest()[:12]}"


def evaluate_legacy_identity_migration(
    *,
    identity: StoreIdentityInfo,
    snapshots: Sequence[Any],
    has_existing_new_key_rows: bool,
    candidate_legacy_key: str | None,
    legacy_rows: Sequence[LegacyLedgerRow],
    target_owners_by_board: dict[str, set[str]],
    target_existing_ckpts: dict[str, set[str]],
    candidate_claimants_count: int = 1,
) -> LegacyMigrationVerdict:
    """无副作用判定是否可将旧路径来源账本唯一、安全地迁移至新稳定 store_id。"""
    if (
        not identity.store_key.startswith("meta:")
        or has_existing_new_key_rows
        or identity.is_explicit_reset
        or not candidate_legacy_key
        or not legacy_rows
    ):
        return LegacyMigrationVerdict(action="none", reason="not_applicable")

    snap_by_board: dict[str, frozenset[str]] = {
        str(s.source_board_id): frozenset(s.ckpt_ids) for s in snapshots
    }
    declared_match = identity.declared_legacy_key == candidate_legacy_key
    overlapping_boards = sorted(
        row.source_board_id for row in legacy_rows if row.source_board_id in snap_by_board
    )

    # 新建的原生副库若未声明旧来源键且与旧路径账本无任何同名画板，直接作为独立来源处理
    if not declared_match and not overlapping_boards:
        return LegacyMigrationVerdict(action="none", reason="independent_new_store")

    if candidate_claimants_count > 1:
        return LegacyMigrationVerdict(
            action="conflict_ambiguous",
            legacy_store_key=candidate_legacy_key,
            reason="multiple_claimants",
            evidence={
                "candidate_legacy_key": candidate_legacy_key,
                "claimants_count": candidate_claimants_count,
                "overlapping_boards": overlapping_boards,
            },
        )

    missing_boards: list[str] = []
    insufficient_ckpt_boards: list[str] = []
    mismatched_ckpt_boards: dict[str, list[str]] = {}
    foreign_owner_boards: dict[str, list[str]] = {}
    target_mismatch_boards: list[str] = []
    matched_boards: list[str] = []

    for row in legacy_rows:
        bid = row.source_board_id
        if bid not in snap_by_board:
            missing_boards.append(bid)
            continue

        snap_ckpts = snap_by_board[bid]
        expected_ckpts = row.imported_ckpt_ids | row.observed_ckpt_ids | row.suppressed_ckpt_ids
        if not expected_ckpts:
            insufficient_ckpt_boards.append(bid)
            continue

        missing_ckpts = sorted(expected_ckpts - snap_ckpts)
        if missing_ckpts:
            mismatched_ckpt_boards[bid] = missing_ckpts
            continue

        other_owners = sorted(
            target_owners_by_board.get(row.target_board_id, set())
            - {candidate_legacy_key, identity.store_key}
        )
        if other_owners:
            foreign_owner_boards[bid] = other_owners
            continue

        # 若目标画板在主库中仍存在且有检查点，核对主库检查点与原导入检查点集合不矛盾
        if row.target_board_id in target_existing_ckpts and row.imported_ckpt_ids:
            main_ckpts = target_existing_ckpts[row.target_board_id]
            if main_ckpts:
                acceptable_main_ids = set(row.imported_ckpt_ids) | {
                    _scoped_target_ckpt_id(candidate_legacy_key, row.target_board_id, cid)
                    for cid in row.imported_ckpt_ids
                }
                if not (main_ckpts & acceptable_main_ids):
                    target_mismatch_boards.append(bid)
                    continue

        matched_boards.append(bid)

    if (
        missing_boards
        or insufficient_ckpt_boards
        or mismatched_ckpt_boards
        or foreign_owner_boards
        or target_mismatch_boards
        or not matched_boards
    ):
        return LegacyMigrationVerdict(
            action="conflict_ambiguous",
            legacy_store_key=candidate_legacy_key,
            matched_board_ids=tuple(matched_boards),
            reason="insufficient_or_conflicting_evidence",
            evidence={
                "candidate_legacy_key": candidate_legacy_key,
                "declared_legacy_key": identity.declared_legacy_key,
                "missing_boards": missing_boards,
                "insufficient_ckpt_boards": insufficient_ckpt_boards,
                "mismatched_ckpt_boards": mismatched_ckpt_boards,
                "foreign_owner_boards": foreign_owner_boards,
                "target_mismatch_boards": target_mismatch_boards,
                "matched_boards": matched_boards,
            },
        )

    return LegacyMigrationVerdict(
        action="migrate",
        legacy_store_key=candidate_legacy_key,
        matched_board_ids=tuple(matched_boards),
        reason="verified_legacy_upgrade",
        evidence={
            "candidate_legacy_key": candidate_legacy_key,
            "declared_legacy_key": identity.declared_legacy_key,
            "matched_boards": matched_boards,
        },
    )


def load_legacy_migration_inputs(
    db: Any,
    *,
    new_store_key: str,
    candidate_legacy_key: str,
    has_v28_cols: bool,
) -> tuple[bool, list[LegacyLedgerRow], dict[str, set[str]], dict[str, set[str]]]:
    """一次加锁读取旧来源迁移判定所需的主库账本、目标归属与目标检查点集合。"""
    with db._lock:
        has_new = (
            db._conn.execute(
                "SELECT 1 FROM lite_sync_ledger WHERE store_key = ? LIMIT 1",
                (new_store_key,),
            ).fetchone()
            is not None
        )
        if has_new:
            return True, [], {}, {}

        if has_v28_cols:
            raw_rows = db._conn.execute(
                """
                SELECT source_board_id, target_board_id,
                       imported_ckpt_ids_json, observed_ckpt_ids_json,
                       suppressed_ckpt_ids_json, deleted_at
                FROM lite_sync_ledger
                WHERE store_key = ?
                """,
                (candidate_legacy_key,),
            ).fetchall()
        else:
            raw_rows = db._conn.execute(
                """
                SELECT source_board_id, target_board_id,
                       imported_ckpt_ids_json, deleted_at
                FROM lite_sync_ledger
                WHERE store_key = ?
                """,
                (candidate_legacy_key,),
            ).fetchall()

        legacy_rows: list[LegacyLedgerRow] = []
        target_ids: list[str] = []
        for r in raw_rows:
            imp = parse_str_id_set(r["imported_ckpt_ids_json"])
            obs = parse_str_id_set(r["observed_ckpt_ids_json"]) | imp if has_v28_cols else imp
            sup = (
                parse_str_id_set(r["suppressed_ckpt_ids_json"])
                if has_v28_cols
                else (imp if r["deleted_at"] else frozenset())
            )
            tid = str(r["target_board_id"])
            legacy_rows.append(
                LegacyLedgerRow(
                    source_board_id=str(r["source_board_id"]),
                    target_board_id=tid,
                    imported_ckpt_ids=imp,
                    observed_ckpt_ids=obs,
                    suppressed_ckpt_ids=sup,
                    deleted_at=r["deleted_at"],
                )
            )
            target_ids.append(tid)

        target_owners: dict[str, set[str]] = {}
        target_ckpts: dict[str, set[str]] = {}
        if target_ids:
            unique_tids = sorted(set(target_ids))
            placeholders = ",".join("?" for _ in unique_tids)
            for row in db._conn.execute(
                f"SELECT target_board_id, store_key FROM lite_sync_ledger WHERE target_board_id IN ({placeholders})",
                unique_tids,
            ).fetchall():
                target_owners.setdefault(str(row["target_board_id"]), set()).add(str(row["store_key"]))

            existing_boards = {
                str(row["board_id"])
                for row in db._conn.execute(
                    f"SELECT board_id FROM thinking_boards WHERE board_id IN ({placeholders})",
                    unique_tids,
                ).fetchall()
            }
            for tid in existing_boards:
                target_ckpts[tid] = set()
            if existing_boards:
                b_list = sorted(existing_boards)
                b_ph = ",".join("?" for _ in b_list)
                for row in db._conn.execute(
                    f"SELECT diary_id, ckpt_id FROM thought_checkpoints WHERE diary_id IN ({b_ph})",
                    b_list,
                ).fetchall():
                    target_ckpts.setdefault(str(row["diary_id"]), set()).add(str(row["ckpt_id"]))

        return False, legacy_rows, target_owners, target_ckpts


def migrate_legacy_store_identity_in_tx(
    conn: sqlite3.Connection,
    *,
    old_store_key: str,
    new_store_key: str,
    updated_at: str,
) -> dict[str, int]:
    """在调用方写事务内，原子将旧路径来源键的账本、文献映射、未解析依赖与冲突迁移至稳定 store_id。"""
    tables = {
        str(r[0])
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('lite_sync_ledger', 'lite_sync_doc_map', 'lite_sync_unresolved_refs', 'lite_sync_conflicts')"
        ).fetchall()
    }
    counts = {"ledger": 0, "doc_map": 0, "unresolved_refs": 0, "conflicts": 0}
    if "lite_sync_ledger" in tables:
        counts["ledger"] = conn.execute(
            "UPDATE lite_sync_ledger SET store_key = ?, updated_at = ? WHERE store_key = ?",
            (new_store_key, updated_at, old_store_key),
        ).rowcount
    if "lite_sync_doc_map" in tables:
        counts["doc_map"] = conn.execute(
            "UPDATE lite_sync_doc_map SET store_key = ?, updated_at = ? WHERE store_key = ?",
            (new_store_key, updated_at, old_store_key),
        ).rowcount
    if "lite_sync_unresolved_refs" in tables:
        counts["unresolved_refs"] = conn.execute(
            "UPDATE lite_sync_unresolved_refs SET store_key = ?, updated_at = ? WHERE store_key = ?",
            (new_store_key, updated_at, old_store_key),
        ).rowcount
    if "lite_sync_conflicts" in tables:
        counts["conflicts"] = conn.execute(
            "UPDATE lite_sync_conflicts SET store_key = ?, updated_at = ? WHERE store_key = ?",
            (new_store_key, updated_at, old_store_key),
        ).rowcount
    return counts


def find_duplicate_lite_board_candidates(db: Any) -> list[dict[str, Any]]:
    """只读扫描历史上因来源键切换已产生的重复画板候选及核验依据，绝不自动删除任何记录。"""
    with db._lock:
        has_ledger = (
            db._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='lite_sync_ledger'"
            ).fetchone()
            is not None
        )
        if not has_ledger:
            return []
        cols = {str(r[1]) for r in db._conn.execute("PRAGMA table_info(lite_sync_ledger)").fetchall()}
        has_v28 = {"observed_ckpt_ids_json", "last_source_digest", "last_target_digest"} <= cols
        if has_v28:
            rows = db._conn.execute(
                """
                SELECT store_key, source_board_id, target_board_id,
                       imported_ckpt_ids_json, observed_ckpt_ids_json,
                       last_source_digest, last_target_digest, deleted_at, updated_at
                FROM lite_sync_ledger
                ORDER BY source_board_id ASC, store_key ASC
                """
            ).fetchall()
        else:
            rows = db._conn.execute(
                """
                SELECT store_key, source_board_id, target_board_id,
                       imported_ckpt_ids_json, deleted_at, updated_at
                FROM lite_sync_ledger
                ORDER BY source_board_id ASC, store_key ASC
                """
            ).fetchall()

        by_source: dict[str, list[sqlite3.Row]] = {}
        for r in rows:
            by_source.setdefault(str(r["source_board_id"]), []).append(r)

        candidates: list[dict[str, Any]] = []
        for source_board_id, group in by_source.items():
            if len(group) < 2:
                continue
            legacy_items = [r for r in group if str(r["store_key"]).startswith("store-")]
            meta_items = [r for r in group if str(r["store_key"]).startswith("meta:")]
            for leg in legacy_items:
                leg_ckpts = parse_str_id_set(leg["imported_ckpt_ids_json"])
                if has_v28:
                    leg_ckpts = leg_ckpts | parse_str_id_set(leg["observed_ckpt_ids_json"])
                for met in meta_items:
                    if str(leg["target_board_id"]) == str(met["target_board_id"]):
                        continue
                    met_ckpts = parse_str_id_set(met["imported_ckpt_ids_json"])
                    if has_v28:
                        met_ckpts = met_ckpts | parse_str_id_set(met["observed_ckpt_ids_json"])
                    shared = sorted(leg_ckpts & met_ckpts)
                    if not shared:
                        continue
                    leg_tid = str(leg["target_board_id"])
                    met_tid = str(met["target_board_id"])
                    leg_exists = (
                        db._conn.execute(
                            "SELECT 1 FROM thinking_boards WHERE board_id = ? LIMIT 1",
                            (leg_tid,),
                        ).fetchone()
                        is not None
                    )
                    met_exists = (
                        db._conn.execute(
                            "SELECT 1 FROM thinking_boards WHERE board_id = ? LIMIT 1",
                            (met_tid,),
                        ).fetchone()
                        is not None
                    )
                    independent_edits = False
                    if met_exists:
                        non_lite_ckpts = db._conn.execute(
                            """
                            SELECT COUNT(*) FROM thought_checkpoints
                            WHERE diary_id = ?
                              AND COALESCE(json_extract(metrics_json, '$.synced_from'), '') <> 'lite_store'
                            """,
                            (met_tid,),
                        ).fetchone()[0]
                        independent_edits = bool(non_lite_ckpts > 0)
                        if not independent_edits and has_v28:
                            src_d = str(met["last_source_digest"] or "")
                            tgt_d = str(met["last_target_digest"] or "")
                            if src_d and tgt_d and src_d != tgt_d:
                                independent_edits = True
                    candidates.append(
                        {
                            "source_board_id": source_board_id,
                            "legacy_store_key": str(leg["store_key"]),
                            "legacy_target_board_id": leg_tid,
                            "legacy_target_exists": leg_exists,
                            "legacy_deleted_at": leg["deleted_at"],
                            "new_store_key": str(met["store_key"]),
                            "new_target_board_id": met_tid,
                            "new_target_exists": met_exists,
                            "shared_ckpt_ids": shared,
                            "has_independent_desktop_edits": independent_edits,
                        }
                    )
    return candidates
