"""Cascade 统一派生记忆索引同步引擎与双路混合检索器。

职责：
1. 维护 ``memory_cascade_units`` / ``memory_cascade_fts`` / ``memory_cascade_vectors``
   三张运行时派生缓存表（均不进完整备份包，支持按 ``content_hash`` 增量对账与空库一键重建）；
2. 提供统一双路混合检索（FTS5 倒排粗排 + 全库 1-Bit POPCNT 粗排 -> 存储 float32 原向量精排
   + RRF 融合），离线缺 ONNX 模型时无缝退化为纯 FTS5/词法检索。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Literal

from ...personal import now_iso
from .embedder import OptionalOnnxEmbedder
from .quant1bit import (
    bits_bytes_to_int,
    dot_product,
    hybrid_fuse_score,
    l2_normalize,
    pack_norm_vector,
    quantize_1bit,
    rank_1bit_candidates,
    unpack_norm_vector,
)
from .tokenizer import (
    build_fts_match_query,
    heading_exact_boost,
    lexical_score,
    split_markdown_chunks,
    tokenize_for_fts,
    tokenize_query,
)

CascadeUnitKind = Literal["dataset_item", "diary_chunk", "inbox_chunk", "memory_index"]

DEFAULT_LEX_TOP_K = 64
DEFAULT_VEC_TOP_K = 64
MAX_EMBED_BATCH_PER_QUERY = 128


def content_hash(text: str) -> str:
    """计算派生索引单元的确定性内容哈希（SHA-256 前 32 位十六进制）。"""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class CascadeUnit:
    unit_id: str
    owner_id: str
    unit_kind: CascadeUnitKind
    source_id: str
    source_version: int
    chunk_index: int
    title: str
    heading: str
    body_text: str
    metadata: dict[str, Any] = field(default_factory=dict)
    source_created_at: str = ""

    @property
    def searchable_text(self) -> str:
        parts = [self.title.strip()]
        if self.heading.strip() and self.heading.strip() != self.title.strip():
            parts.append(self.heading.strip())
        parts.append(self.body_text.strip())
        return "\n".join(p for p in parts if p)

    @property
    def embed_text(self) -> str:
        parts = [self.title.strip()]
        if self.heading.strip() and self.heading.strip() != self.title.strip():
            parts.append(self.heading.strip())
        parts.append(self.body_text.strip())
        return " ".join(p for p in parts if p)[:512]

    @property
    def hash(self) -> str:
        return content_hash(
            f"{self.unit_kind}|{self.source_id}|{self.source_version}|{self.title}|{self.heading}|{self.body_text}"
        )


@dataclass(frozen=True)
class HybridSearchHit:
    unit_id: str
    owner_id: str
    unit_kind: CascadeUnitKind
    source_id: str
    source_version: int
    chunk_index: int
    title: str
    heading: str
    body_text: str
    metadata: dict[str, Any]
    source_created_at: str
    score: float
    lex_score: float
    vec_score: float | None
    first_pos: int


def _cascade_tables_ready_conn(conn: sqlite3.Connection) -> bool:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
        "('memory_cascade_units', 'memory_cascade_fts', 'memory_cascade_vectors')"
    ).fetchall()
    return len(rows) == 3


def _read_ctx(db: Any) -> Any:
    return db.read_snapshot() if hasattr(db, "read_snapshot") else db._lock


def _cascade_tables_ready(db: Any) -> bool:
    with _read_ctx(db):
        return _cascade_tables_ready_conn(db._conn)


def _delete_unit_ids_in_tx(conn: sqlite3.Connection, unit_ids: Iterable[str]) -> int:
    ids = list(dict.fromkeys(str(uid) for uid in unit_ids if uid))
    if not ids or not _cascade_tables_ready_conn(conn):
        return 0
    for offset in range(0, len(ids), 200):
        batch = ids[offset : offset + 200]
        placeholders = ",".join("?" for _ in batch)
        conn.execute(f"DELETE FROM memory_cascade_fts WHERE unit_id IN ({placeholders})", batch)
        conn.execute(f"DELETE FROM memory_cascade_vectors WHERE unit_id IN ({placeholders})", batch)
        conn.execute(f"DELETE FROM memory_cascade_units WHERE unit_id IN ({placeholders})", batch)
    return len(ids)


def _upsert_units_in_tx(conn: sqlite3.Connection, units: list[CascadeUnit]) -> dict[str, int]:
    if not units or not _cascade_tables_ready_conn(conn):
        return {"upserted": 0, "unchanged": 0, "metadata_updated": 0}
    unit_ids = [u.unit_id for u in units]
    existing_rows: dict[str, tuple[str, str, str]] = {}
    for offset in range(0, len(unit_ids), 200):
        batch = unit_ids[offset : offset + 200]
        placeholders = ",".join("?" for _ in batch)
        rows = conn.execute(
            f"SELECT unit_id, content_hash, metadata_json, source_created_at "
            f"FROM memory_cascade_units WHERE unit_id IN ({placeholders})",
            batch,
        ).fetchall()
        for r in rows:
            existing_rows[str(r["unit_id"])] = (
                str(r["content_hash"]),
                str(r["metadata_json"] or "{}"),
                str(r["source_created_at"] or ""),
            )

    now = now_iso()
    full_changed: list[tuple[CascadeUnit, str, str]] = []
    meta_changed: list[tuple[CascadeUnit, str]] = []
    unchanged = 0
    for unit in units:
        h = unit.hash
        meta_json = json.dumps(unit.metadata, ensure_ascii=False, sort_keys=True)
        prev = existing_rows.get(unit.unit_id)
        if prev is not None and prev[0] == h:
            prev_meta_norm = prev[1]
            try:
                parsed_prev = json.loads(prev_meta_norm)
                if isinstance(parsed_prev, dict):
                    prev_meta_norm = json.dumps(parsed_prev, ensure_ascii=False, sort_keys=True)
            except (TypeError, ValueError):
                pass
            target_created = unit.source_created_at or prev[2] or now
            if prev_meta_norm == meta_json and prev[2] == target_created:
                unchanged += 1
            else:
                meta_changed.append((unit, meta_json))
        else:
            full_changed.append((unit, h, meta_json))

    for unit, meta_json in meta_changed:
        prev_created = existing_rows[unit.unit_id][2]
        conn.execute(
            """
            UPDATE memory_cascade_units
            SET metadata_json = ?, source_created_at = ?, updated_at = ?
            WHERE unit_id = ?
            """,
            (meta_json, unit.source_created_at or prev_created or now, now, unit.unit_id),
        )

    for unit, h, meta_json in full_changed:
        conn.execute(
            """
            INSERT INTO memory_cascade_units(
                unit_id, owner_id, unit_kind, source_id, source_version, chunk_index,
                title, heading, body_text, metadata_json, content_hash,
                source_created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(unit_id) DO UPDATE SET
                owner_id = excluded.owner_id,
                unit_kind = excluded.unit_kind,
                source_id = excluded.source_id,
                source_version = excluded.source_version,
                chunk_index = excluded.chunk_index,
                title = excluded.title,
                heading = excluded.heading,
                body_text = excluded.body_text,
                metadata_json = excluded.metadata_json,
                content_hash = excluded.content_hash,
                source_created_at = excluded.source_created_at,
                updated_at = excluded.updated_at
            """,
            (
                unit.unit_id,
                unit.owner_id,
                unit.unit_kind,
                unit.source_id,
                int(unit.source_version),
                int(unit.chunk_index),
                unit.title,
                unit.heading,
                unit.body_text,
                meta_json,
                h,
                unit.source_created_at or now,
                now,
            ),
        )
        conn.execute(
            "DELETE FROM memory_cascade_fts WHERE unit_id = ?",
            (unit.unit_id,),
        )
        title_toks = tokenize_for_fts(f"{unit.title} {unit.heading}")
        body_toks = tokenize_for_fts(unit.body_text)
        conn.execute(
            """
            INSERT INTO memory_cascade_fts(unit_id, owner_id, unit_kind, title_tokens, body_tokens)
            VALUES (?,?,?,?,?)
            """,
            (unit.unit_id, unit.owner_id, unit.unit_kind, title_toks, body_toks),
        )
        conn.execute(
            "DELETE FROM memory_cascade_vectors WHERE unit_id = ? AND content_hash <> ?",
            (unit.unit_id, h),
        )

    return {
        "upserted": len(full_changed),
        "unchanged": unchanged,
        "metadata_updated": len(meta_changed),
    }


class CascadeIndexer:
    """SQLite 主表 -> 运行时 Cascade 派生索引的增量对账与全量重建器。"""

    @staticmethod
    def ensure_ready(db: Any) -> bool:
        return _cascade_tables_ready(db)

    @staticmethod
    def delete_unit_ids_in_tx(conn: sqlite3.Connection, unit_ids: Iterable[str]) -> int:
        """在调用方已开启的写事务内按安全顺序批量删除 Cascade 单元、FTS 与向量。"""
        return _delete_unit_ids_in_tx(conn, unit_ids)

    @staticmethod
    def delete_sources_in_tx(
        conn: sqlite3.Connection,
        unit_kind: CascadeUnitKind,
        source_ids: Iterable[str],
    ) -> int:
        """在调用方已开启的写事务内按 (unit_kind, source_id) 批量清理派生索引。"""
        clean_ids = list(dict.fromkeys(str(sid) for sid in source_ids if sid))
        if not clean_ids or not _cascade_tables_ready_conn(conn):
            return 0
        unit_ids: list[str] = []
        for offset in range(0, len(clean_ids), 200):
            batch = clean_ids[offset : offset + 200]
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"SELECT unit_id FROM memory_cascade_units WHERE unit_kind = ? AND source_id IN ({placeholders})",
                [unit_kind, *batch],
            ).fetchall()
            unit_ids.extend(str(r["unit_id"]) for r in rows)
        return _delete_unit_ids_in_tx(conn, unit_ids)

    @staticmethod
    def purge_diary_in_tx(
        conn: sqlite3.Connection,
        *,
        diary_id: str,
        revision_ids: Iterable[str] = (),
        item_ids: Iterable[str] = (),
        memory_ids: Iterable[str] = (),
    ) -> int:
        """在日记永久清除的同一事务内彻底清除该日记、修订、派生条目与记忆对应的 Cascade 索引。"""
        if not _cascade_tables_ready_conn(conn):
            return 0
        unit_ids: list[str] = []
        clean_revs = list(dict.fromkeys(str(r) for r in revision_ids if r))
        clean_items = list(dict.fromkeys(str(i) for i in item_ids if i))
        clean_mems = list(dict.fromkeys(str(m) for m in memory_ids if m))

        for offset in range(0, len(clean_revs), 200):
            batch = clean_revs[offset : offset + 200]
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"SELECT unit_id FROM memory_cascade_units WHERE unit_kind = 'diary_chunk' AND source_id IN ({placeholders})",
                batch,
            ).fetchall()
            unit_ids.extend(str(r["unit_id"]) for r in rows)

        if diary_id:
            rows = conn.execute(
                """
                SELECT unit_id FROM memory_cascade_units
                WHERE unit_kind = 'diary_chunk'
                  AND json_valid(metadata_json)
                  AND json_extract(metadata_json, '$.diary_id') = ?
                """,
                (diary_id,),
            ).fetchall()
            unit_ids.extend(str(r["unit_id"]) for r in rows)

        for offset in range(0, len(clean_items), 200):
            batch = clean_items[offset : offset + 200]
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"SELECT unit_id FROM memory_cascade_units "
                f"WHERE unit_kind IN ('dataset_item', 'memory_index') AND source_id IN ({placeholders})",
                batch,
            ).fetchall()
            unit_ids.extend(str(r["unit_id"]) for r in rows)

        if clean_mems:
            mem_unit_ids = [f"mem:{mid}" for mid in clean_mems]
            for offset in range(0, len(mem_unit_ids), 200):
                batch = mem_unit_ids[offset : offset + 200]
                placeholders = ",".join("?" for _ in batch)
                rows = conn.execute(
                    f"SELECT unit_id FROM memory_cascade_units WHERE unit_id IN ({placeholders})",
                    batch,
                ).fetchall()
                unit_ids.extend(str(r["unit_id"]) for r in rows)

        return _delete_unit_ids_in_tx(conn, unit_ids)

    @staticmethod
    def upsert_units(
        db: Any,
        units: list[CascadeUnit],
        *,
        verify_live: Callable[[sqlite3.Connection, list[CascadeUnit]], list[CascadeUnit]] | None = None,
    ) -> dict[str, int]:
        """幂等批量写入/更新 Cascade 单元；content_hash 未变则零失效向量，仅元数据变化时原位更新元数据。"""
        if not units or not _cascade_tables_ready(db):
            return {"upserted": 0, "unchanged": 0, "metadata_updated": 0}
        with db.transaction():
            live_units = verify_live(db._conn, units) if verify_live is not None else units
            res = _upsert_units_in_tx(db._conn, live_units)
            CascadeIndexer._invalidate_db_watermarks(db)
            return res

    @staticmethod
    def delete_unit(db: Any, unit_id: str) -> bool:
        if not unit_id or not _cascade_tables_ready(db):
            return False
        with db.transaction():
            deleted = _delete_unit_ids_in_tx(db._conn, [unit_id]) > 0
            CascadeIndexer._invalidate_db_watermarks(db)
            return deleted

    @staticmethod
    def delete_source(db: Any, unit_kind: CascadeUnitKind, source_id: str) -> int:
        if not source_id or not _cascade_tables_ready(db):
            return 0
        with db.transaction():
            deleted = CascadeIndexer.delete_sources_in_tx(db._conn, unit_kind, [source_id])
            CascadeIndexer._invalidate_db_watermarks(db)
            return deleted

    @staticmethod
    def prune_orphans_in_tx(conn: sqlite3.Connection) -> dict[str, int]:
        """在调用方已开启的写事务内，按权威主表复核并仅删除已失效/孤儿 Cascade 派生单元。

        可重入、绝不触碰任何业务主表，保留全部有效来源的单元、FTS 与向量缓存。
        """
        if not _cascade_tables_ready_conn(conn):
            return {"deleted": 0, "diary_chunk": 0, "dataset_item": 0, "inbox_chunk": 0, "memory_index": 0}

        has_mem_table = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_index'"
            ).fetchone()
            is not None
        )
        orphan_ids_by_kind: dict[str, list[str]] = {
            "diary_chunk": [
                str(r["unit_id"])
                for r in conn.execute(
                    """
                    SELECT u.unit_id FROM memory_cascade_units u
                    WHERE u.unit_kind = 'diary_chunk'
                      AND NOT EXISTS (
                          SELECT 1 FROM diary_revisions r
                          JOIN diaries d ON d.latest_revision_id = r.id
                          WHERE r.id = u.source_id
                            AND d.withdrawn = 0
                            AND trim(COALESCE(r.raw_text, '')) <> ''
                      )
                    """
                ).fetchall()
            ],
            "dataset_item": [
                str(r["unit_id"])
                for r in conn.execute(
                    """
                    SELECT u.unit_id FROM memory_cascade_units u
                    WHERE u.unit_kind = 'dataset_item'
                      AND NOT EXISTS (
                          SELECT 1 FROM dataset_items di
                          WHERE di.id = u.source_id
                            AND di.item_version = u.source_version
                            AND di.status = 'approved'
                            AND json_valid(di.lineage_json)
                            AND json_extract(di.lineage_json, '$.memory_eligible') = 1
                      )
                    """
                ).fetchall()
            ],
            "inbox_chunk": [
                str(r["unit_id"])
                for r in conn.execute(
                    """
                    SELECT u.unit_id FROM memory_cascade_units u
                    WHERE u.unit_kind = 'inbox_chunk'
                      AND NOT EXISTS (
                          SELECT 1 FROM inbox_documents doc
                          JOIN import_batches b ON b.id = doc.batch_id
                          LEFT JOIN knowledge_document_meta meta ON meta.doc_id = doc.id
                          WHERE doc.id = u.source_id
                            AND b.undone_at IS NULL
                            AND COALESCE(meta.kb_mode, 'context') <> 'off'
                            AND trim(COALESCE(doc.content, '')) <> ''
                      )
                    """
                ).fetchall()
            ],
            "memory_index": (
                [
                    str(r["unit_id"])
                    for r in conn.execute(
                        """
                        SELECT u.unit_id FROM memory_cascade_units u
                        WHERE u.unit_kind = 'memory_index'
                          AND NOT EXISTS (
                              SELECT 1 FROM memory_index mi
                              WHERE ('mem:' || mi.memory_id) = u.unit_id
                          )
                        """
                    ).fetchall()
                ]
                if has_mem_table
                else []
            ),
        }

        all_orphans: list[str] = []
        for ids in orphan_ids_by_kind.values():
            all_orphans.extend(ids)
        deleted = _delete_unit_ids_in_tx(conn, all_orphans) if all_orphans else 0
        return {
            "deleted": deleted,
            "diary_chunk": len(orphan_ids_by_kind["diary_chunk"]),
            "dataset_item": len(orphan_ids_by_kind["dataset_item"]),
            "inbox_chunk": len(orphan_ids_by_kind["inbox_chunk"]),
            "memory_index": len(orphan_ids_by_kind["memory_index"]),
        }

    @staticmethod
    def prune_orphans(db: Any) -> dict[str, int]:
        """事务内按权威主表复核并清理全部 Cascade 派生孤儿记录（幂等、可重入）。"""
        if not _cascade_tables_ready(db):
            return {"deleted": 0, "diary_chunk": 0, "dataset_item": 0, "inbox_chunk": 0, "memory_index": 0}
        with db.transaction():
            res = CascadeIndexer.prune_orphans_in_tx(db._conn)
            CascadeIndexer._invalidate_db_watermarks(db)
            return res

    @staticmethod
    def reconcile_kind(
        db: Any,
        unit_kind: CascadeUnitKind,
        desired_units: list[CascadeUnit],
        *,
        owner_id: str | None = None,
        verify_live: Callable[[sqlite3.Connection, list[CascadeUnit]], list[CascadeUnit]] | None = None,
        filter_stale_deletions: Callable[[sqlite3.Connection, list[sqlite3.Row], set[str]], list[str]] | None = None,
    ) -> dict[str, int]:
        """将该 unit_kind（及可选 owner_id）原子同步为已校验存活的 desired_units。

        同时守住两条并发不变量：
        1. ``verify_live`` 在写事务内复核本轮候选，防止慢任务把已撤回/清除的旧来源重新写回；
        2. ``filter_stale_deletions`` 在写事务内复核待删除差集，防止慢任务把并发新增的有效来源误删。
        """
        if not _cascade_tables_ready(db):
            return {"upserted": 0, "unchanged": 0, "metadata_updated": 0, "deleted": 0}
        with db.transaction():
            live_units = verify_live(db._conn, desired_units) if verify_live is not None else desired_units
            desired_ids = {u.unit_id for u in live_units}
            live_source_ids = {u.source_id for u in live_units}
            if owner_id is not None:
                existing_rows = db._conn.execute(
                    "SELECT unit_id, source_id, source_version FROM memory_cascade_units WHERE unit_kind = ? AND owner_id = ?",
                    (unit_kind, owner_id),
                ).fetchall()
            else:
                existing_rows = db._conn.execute(
                    "SELECT unit_id, source_id, source_version FROM memory_cascade_units WHERE unit_kind = ?",
                    (unit_kind,),
                ).fetchall()
            candidate_delete_rows = [r for r in existing_rows if str(r["unit_id"]) not in desired_ids]
            if filter_stale_deletions is not None and candidate_delete_rows:
                stale_ids = filter_stale_deletions(db._conn, candidate_delete_rows, live_source_ids)
            else:
                stale_ids = [str(r["unit_id"]) for r in candidate_delete_rows]
            deleted = _delete_unit_ids_in_tx(db._conn, stale_ids) if stale_ids else 0
            stats = _upsert_units_in_tx(db._conn, live_units)
        return {**stats, "deleted": deleted}

    @staticmethod
    def _query_live_dataset_items(
        conn: sqlite3.Connection,
        owner_id: str,
        item_ids: list[str],
    ) -> dict[str, int]:
        live: dict[str, int] = {}
        for offset in range(0, len(item_ids), 200):
            batch = item_ids[offset : offset + 200]
            placeholders = ",".join("?" for _ in batch)
            live_rows = conn.execute(
                f"""
                SELECT id, item_version, lineage_json
                FROM dataset_items
                WHERE owner_id = ? AND status = 'approved' AND id IN ({placeholders})
                """,
                [owner_id, *batch],
            ).fetchall()
            for lr in live_rows:
                try:
                    lin = json.loads(lr["lineage_json"] or "{}")
                except (TypeError, ValueError):
                    continue
                if isinstance(lin, dict) and lin.get("memory_eligible"):
                    live[str(lr["id"])] = int(lr["item_version"])
        return live

    @staticmethod
    def _query_live_diary_revisions(
        conn: sqlite3.Connection,
        owner_id: str,
        rev_ids: list[str],
    ) -> dict[str, tuple[int, str]]:
        live: dict[str, tuple[int, str]] = {}
        for offset in range(0, len(rev_ids), 200):
            batch = rev_ids[offset : offset + 200]
            placeholders = ",".join("?" for _ in batch)
            live_rows = conn.execute(
                f"""
                SELECT r.id AS revision_id, r.revision_no, r.raw_text
                FROM diary_revisions r
                JOIN diaries d ON d.latest_revision_id = r.id
                WHERE d.owner_id = ? AND d.withdrawn = 0 AND r.id IN ({placeholders})
                """,
                [owner_id, *batch],
            ).fetchall()
            for lr in live_rows:
                live_raw = str(lr["raw_text"] or "").strip()
                if live_raw:
                    live[str(lr["revision_id"])] = (int(lr["revision_no"]), content_hash(live_raw))
        return live

    @staticmethod
    def _query_live_inbox_documents(
        conn: sqlite3.Connection,
        doc_ids: list[str],
    ) -> dict[str, tuple[str, str]]:
        live: dict[str, tuple[str, str]] = {}
        for offset in range(0, len(doc_ids), 200):
            batch = doc_ids[offset : offset + 200]
            placeholders = ",".join("?" for _ in batch)
            live_rows = conn.execute(
                f"""
                SELECT doc.id, doc.content, COALESCE(meta.kb_mode, 'context') AS kb_mode
                FROM inbox_documents doc
                JOIN import_batches b ON b.id = doc.batch_id
                LEFT JOIN knowledge_document_meta meta ON meta.doc_id = doc.id
                WHERE b.undone_at IS NULL
                  AND COALESCE(meta.kb_mode, 'context') <> 'off'
                  AND doc.id IN ({placeholders})
                """,
                batch,
            ).fetchall()
            for lr in live_rows:
                live_content = str(lr["content"] or "").strip()
                if live_content:
                    live[str(lr["id"])] = (str(lr["kb_mode"] or "context"), content_hash(live_content))
        return live

    @staticmethod
    def _query_live_memory_index(
        conn: sqlite3.Connection,
        mem_ids: list[str],
    ) -> dict[str, tuple[str, int]]:
        live: dict[str, tuple[str, int]] = {}
        for offset in range(0, len(mem_ids), 200):
            batch = mem_ids[offset : offset + 200]
            placeholders = ",".join("?" for _ in batch)
            live_rows = conn.execute(
                f"SELECT memory_id, item_id, item_version FROM memory_index WHERE memory_id IN ({placeholders})",
                batch,
            ).fetchall()
            for lr in live_rows:
                live[f"mem:{lr['memory_id']}"] = (str(lr["item_id"]), int(lr["item_version"]))
        return live

    @staticmethod
    def _build_dataset_item_units(rows: list[sqlite3.Row]) -> list[CascadeUnit]:
        units: list[CascadeUnit] = []
        for row in rows:
            try:
                lineage = json.loads(row["lineage_json"] or "{}")
                source = json.loads(row["source_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(lineage, dict) or not lineage.get("memory_eligible"):
                continue
            display = str(row["display_text"] or "").strip()
            if not display:
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                except (TypeError, ValueError):
                    payload = {}
                display = json.dumps(payload, ensure_ascii=False)
            if not display:
                continue
            units.append(
                CascadeUnit(
                    unit_id=f"item:{row['id']}",
                    owner_id=str(row["owner_id"]),
                    unit_kind="dataset_item",
                    source_id=str(row["id"]),
                    source_version=int(row["item_version"]),
                    chunk_index=0,
                    title=f"已确认{row['kind']}条目",
                    heading="",
                    body_text=display,
                    metadata={
                        "kind": str(row["kind"]),
                        "logical_id": str(row["logical_id"]),
                        "item_version": int(row["item_version"]),
                        "source": source if isinstance(source, dict) else {},
                    },
                    source_created_at=str(row["updated_at"] or row["created_at"]),
                )
            )
        return units

    @staticmethod
    def _build_diary_revision_units(rows: list[sqlite3.Row]) -> tuple[list[CascadeUnit], dict[str, str]]:
        units: list[CascadeUnit] = []
        source_hashes: dict[str, str] = {}
        for row in rows:
            raw_text = str(row["raw_text"] or "").strip()
            if not raw_text:
                continue
            rev_id = str(row["revision_id"])
            source_hashes[rev_id] = content_hash(raw_text)
            title = f"{row['diary_date']} 日记定稿"
            chunks = split_markdown_chunks(title, raw_text, chunk_size=480, overlap=64)
            if not chunks:
                chunks = [{"heading": title, "text": raw_text}]
            for idx, chunk in enumerate(chunks[:1000]):
                units.append(
                    CascadeUnit(
                        unit_id=f"diary:{rev_id}:{idx}",
                        owner_id=str(row["owner_id"]),
                        unit_kind="diary_chunk",
                        source_id=rev_id,
                        source_version=int(row["revision_no"]),
                        chunk_index=idx,
                        title=title,
                        heading=str(chunk.get("heading") or ""),
                        body_text=str(chunk.get("text") or ""),
                        metadata={
                            "diary_id": str(row["diary_id"]),
                            "diary_date": str(row["diary_date"]),
                            "revision_no": int(row["revision_no"]),
                        },
                        source_created_at=str(row["submitted_at"]),
                    )
                )
        return units, source_hashes

    @staticmethod
    def _build_inbox_document_units(rows: list[sqlite3.Row]) -> tuple[list[CascadeUnit], dict[str, tuple[str, str]]]:
        units: list[CascadeUnit] = []
        source_hashes: dict[str, tuple[str, str]] = {}
        for row in rows:
            content = str(row["content"] or "").strip()
            if not content:
                continue
            doc_id = str(row["id"])
            title = str(row["title"] or "").strip() or "参考资料"
            kb_mode = str(row["kb_mode"] or "context")
            source_hashes[doc_id] = (kb_mode, content_hash(content))
            chunks = split_markdown_chunks(title, content)
            if not chunks:
                chunks = [{"heading": title, "text": content}]
            for idx, chunk in enumerate(chunks[:4000]):
                units.append(
                    CascadeUnit(
                        unit_id=f"inbox:{doc_id}:{idx}",
                        owner_id="pensieve",
                        unit_kind="inbox_chunk",
                        source_id=doc_id,
                        source_version=1,
                        chunk_index=idx,
                        title=title,
                        heading=str(chunk.get("heading") or ""),
                        body_text=str(chunk.get("text") or ""),
                        metadata={
                            "doc_id": doc_id,
                            "batch_id": str(row["batch_id"]),
                            "source_kind": str(row["source_kind"]),
                            "source_path": row["source_path"],
                            "kb_mode": kb_mode,
                        },
                        source_created_at=str(row["created_at"]),
                    )
                )
        return units, source_hashes

    @staticmethod
    def _build_memory_index_units(rows: list[sqlite3.Row]) -> tuple[list[CascadeUnit], dict[str, tuple[str, int]]]:
        units: list[CascadeUnit] = []
        mem_expect: dict[str, tuple[str, int]] = {}
        for row in rows:
            try:
                meta = json.loads(row["metadata_json"] or "{}")
                if not isinstance(meta, dict):
                    meta = {}
            except (TypeError, ValueError):
                continue
            owner_id = str(meta.get("owner_id") or "pensieve")
            mem_id = str(row["memory_id"])
            uid = f"mem:{mem_id}"
            mem_expect[uid] = (str(row["item_id"]), int(row["item_version"]))
            units.append(
                CascadeUnit(
                    unit_id=uid,
                    owner_id=owner_id,
                    unit_kind="memory_index",
                    source_id=str(row["item_id"]),
                    source_version=int(row["item_version"]),
                    chunk_index=0,
                    title="",
                    heading="",
                    body_text=str(row["text"] or ""),
                    metadata={**meta, "memory_id": mem_id},
                    source_created_at=str(row["created_at"]),
                )
            )
        return units, mem_expect

    @staticmethod
    def _get_db_watermarks(db: Any) -> dict[tuple[str, str], tuple[Any, ...]]:
        wm = getattr(db, "_cascade_sync_watermarks", None)
        if not isinstance(wm, dict):
            wm = {}
            try:
                setattr(db, "_cascade_sync_watermarks", wm)
            except Exception:
                pass
        return wm

    @staticmethod
    def _invalidate_db_watermarks(db: Any) -> None:
        wm = getattr(db, "_cascade_sync_watermarks", None)
        if isinstance(wm, dict):
            wm.clear()

    @staticmethod
    def _can_use_watermark_fast_skip() -> bool:
        return CascadeIndexer.reconcile_kind is _DEFAULT_RECONCILE_KIND

    @staticmethod
    def _probe_dataset_items_watermark(conn: sqlite3.Connection, owner_id: str) -> tuple[Any, ...]:
        src_row = conn.execute(
            """
            SELECT COUNT(*),
                   COALESCE(MAX(updated_at), ''),
                   COALESCE(SUM(item_version), 0),
                   COALESCE(SUM(LENGTH(COALESCE(payload_json, ''))), 0),
                   COALESCE(SUM(LENGTH(COALESCE(lineage_json, ''))), 0)
            FROM dataset_items
            WHERE owner_id = ? AND status = 'approved'
            """,
            (owner_id,),
        ).fetchone()
        idx_row = conn.execute(
            """
            SELECT COUNT(*), COALESCE(MAX(source_created_at), '')
            FROM memory_cascade_units
            WHERE unit_kind = 'dataset_item' AND owner_id = ?
            """,
            (owner_id,),
        ).fetchone()
        return (*tuple(src_row or ()), *tuple(idx_row or ()))

    @staticmethod
    def _probe_diary_revisions_watermark(conn: sqlite3.Connection, owner_id: str) -> tuple[Any, ...]:
        # 使用主记录头内联 64 字节 body_hash 替代 LENGTH(r.raw_text)，彻底避免遍历数 MB 溢出页链；
        # 索引表使用 idx_cascade_units_kind_owner 覆盖扫描替代 COUNT(DISTINCT source_id) 临时排序。
        src_row = conn.execute(
            """
            SELECT COUNT(*),
                   COALESCE(MAX(r.submitted_at), ''),
                   COALESCE(SUM(r.revision_no), 0),
                   COALESCE(MAX(COALESCE(r.body_hash, '')), ''),
                   COALESCE(
                       SUM(
                           UNICODE(SUBSTR(COALESCE(r.body_hash, ''), 1, 1)) * 257 +
                           UNICODE(SUBSTR(COALESCE(r.body_hash, ''), 9, 1))
                       ),
                       0
                   )
            FROM diary_revisions r
            JOIN diaries d ON d.latest_revision_id = r.id
            WHERE d.owner_id = ? AND d.withdrawn = 0
            """,
            (owner_id,),
        ).fetchone()
        idx_row = conn.execute(
            """
            SELECT COUNT(*), COALESCE(MAX(source_created_at), '')
            FROM memory_cascade_units
            WHERE unit_kind = 'diary_chunk' AND owner_id = ?
            """,
            (owner_id,),
        ).fetchone()
        return (*tuple(src_row or ()), *tuple(idx_row or ()))

    @staticmethod
    def _probe_inbox_documents_watermark(conn: sqlite3.Connection) -> tuple[Any, ...]:
        # 使用内联 content_hash 替代 LENGTH(doc.content) 与 trim(doc.content)，零溢出页读取。
        src_row = conn.execute(
            """
            SELECT COUNT(*),
                   COALESCE(MAX(doc.created_at), ''),
                   COALESCE(MAX(COALESCE(meta.updated_at, '')), ''),
                   COALESCE(SUM(CASE WHEN COALESCE(meta.kb_mode, 'context') = 'sidecar' THEN 1 ELSE 0 END), 0),
                   COALESCE(MAX(COALESCE(doc.content_hash, '')), ''),
                   COALESCE(
                       SUM(
                           UNICODE(SUBSTR(COALESCE(doc.content_hash, ''), 1, 1)) * 257 +
                           UNICODE(SUBSTR(COALESCE(doc.content_hash, ''), 9, 1))
                       ),
                       0
                   )
            FROM inbox_documents doc
            JOIN import_batches b ON b.id = doc.batch_id
            LEFT JOIN knowledge_document_meta meta ON meta.doc_id = doc.id
            WHERE b.undone_at IS NULL
              AND COALESCE(meta.kb_mode, 'context') <> 'off'
            """
        ).fetchone()
        idx_row = conn.execute(
            """
            SELECT COUNT(*), COALESCE(MAX(source_created_at), '')
            FROM memory_cascade_units
            WHERE unit_kind = 'inbox_chunk'
            """
        ).fetchone()
        return (*tuple(src_row or ()), *tuple(idx_row or ()))

    @staticmethod
    def sync_dataset_items(db: Any, *, owner_id: str = "pensieve") -> dict[str, int]:
        """同步当前权威 dataset_items（仅 approved 且 memory_eligible）到 Cascade。"""
        if not _cascade_tables_ready(db):
            return {"upserted": 0, "unchanged": 0, "deleted": 0}
        wm_cache = CascadeIndexer._get_db_watermarks(db)
        cache_key = ("dataset_item", owner_id)
        if CascadeIndexer._can_use_watermark_fast_skip():
            with _read_ctx(db):
                wm = CascadeIndexer._probe_dataset_items_watermark(db._conn, owner_id)
            if wm_cache.get(cache_key) == wm:
                return {"upserted": 0, "unchanged": int(wm[-2]), "deleted": 0}
        with db._lock:
            rows = db._conn.execute(
                """
                SELECT id, logical_id, item_version, owner_id, kind, payload_json,
                       display_text, lineage_json, source_json, created_at, updated_at
                FROM dataset_items
                WHERE owner_id = ? AND status = 'approved'
                ORDER BY updated_at DESC, id ASC
                """,
                (owner_id,),
            ).fetchall()
        units = CascadeIndexer._build_dataset_item_units(rows)

        def _verify_live_items(conn: sqlite3.Connection, candidates: list[CascadeUnit]) -> list[CascadeUnit]:
            if not candidates:
                return []
            ids = list(dict.fromkeys(u.source_id for u in candidates))
            live = CascadeIndexer._query_live_dataset_items(conn, owner_id, ids)
            return [u for u in candidates if live.get(u.source_id) == int(u.source_version)]

        def _filter_stale_item_deletions(
            conn: sqlite3.Connection,
            candidate_rows: list[sqlite3.Row],
            live_source_ids: set[str],
        ) -> list[str]:
            external_ids = list(
                dict.fromkeys(
                    str(r["source_id"]) for r in candidate_rows if str(r["source_id"]) not in live_source_ids
                )
            )
            live = CascadeIndexer._query_live_dataset_items(conn, owner_id, external_ids) if external_ids else {}
            stale: list[str] = []
            for r in candidate_rows:
                sid = str(r["source_id"])
                if sid in live_source_ids or live.get(sid) != int(r["source_version"]):
                    stale.append(str(r["unit_id"]))
            return stale

        result = CascadeIndexer.reconcile_kind(
            db,
            "dataset_item",
            units,
            owner_id=owner_id,
            verify_live=_verify_live_items,
            filter_stale_deletions=_filter_stale_item_deletions,
        )
        with db._lock:
            wm_cache[cache_key] = CascadeIndexer._probe_dataset_items_watermark(
                db._conn, owner_id
            )
        return result

    @staticmethod
    def sync_diary_revisions(db: Any, *, owner_id: str = "pensieve") -> dict[str, int]:
        """同步未撤回日记最新定稿到 Cascade（按自然段落切块以提升长文命中精度）。"""
        if not _cascade_tables_ready(db):
            return {"upserted": 0, "unchanged": 0, "deleted": 0}
        wm_cache = CascadeIndexer._get_db_watermarks(db)
        cache_key = ("diary_chunk", owner_id)
        if CascadeIndexer._can_use_watermark_fast_skip():
            with _read_ctx(db):
                wm = CascadeIndexer._probe_diary_revisions_watermark(db._conn, owner_id)
            if wm_cache.get(cache_key) == wm:
                return {"upserted": 0, "unchanged": int(wm[-2]), "deleted": 0}
        with db._lock:
            rows = db._conn.execute(
                """
                SELECT r.id AS revision_id, r.diary_id, r.revision_no, r.raw_text,
                       r.submitted_at, d.diary_date, d.owner_id
                FROM diary_revisions r
                JOIN diaries d ON d.latest_revision_id = r.id
                WHERE d.owner_id = ? AND d.withdrawn = 0
                ORDER BY d.diary_date DESC, r.submitted_at DESC
                """,
                (owner_id,),
            ).fetchall()
        units, source_hashes = CascadeIndexer._build_diary_revision_units(rows)

        def _verify_live_diaries(conn: sqlite3.Connection, candidates: list[CascadeUnit]) -> list[CascadeUnit]:
            if not candidates:
                return []
            rev_ids = list(dict.fromkeys(u.source_id for u in candidates))
            live = CascadeIndexer._query_live_diary_revisions(conn, owner_id, rev_ids)
            return [
                u
                for u in candidates
                if live.get(u.source_id) == (int(u.source_version), source_hashes.get(u.source_id, ""))
            ]

        def _filter_stale_diary_deletions(
            conn: sqlite3.Connection,
            candidate_rows: list[sqlite3.Row],
            live_source_ids: set[str],
        ) -> list[str]:
            external_rev_ids = list(
                dict.fromkeys(
                    str(r["source_id"]) for r in candidate_rows if str(r["source_id"]) not in live_source_ids
                )
            )
            live = (
                CascadeIndexer._query_live_diary_revisions(conn, owner_id, external_rev_ids)
                if external_rev_ids
                else {}
            )
            stale: list[str] = []
            for r in candidate_rows:
                sid = str(r["source_id"])
                if sid in live_source_ids:
                    stale.append(str(r["unit_id"]))
                    continue
                live_info = live.get(sid)
                if live_info is None or live_info[0] != int(r["source_version"]):
                    stale.append(str(r["unit_id"]))
            return stale

        result = CascadeIndexer.reconcile_kind(
            db,
            "diary_chunk",
            units,
            owner_id=owner_id,
            verify_live=_verify_live_diaries,
            filter_stale_deletions=_filter_stale_diary_deletions,
        )
        with db._lock:
            wm_cache[cache_key] = CascadeIndexer._probe_diary_revisions_watermark(
                db._conn, owner_id
            )
        return result

    @staticmethod
    def sync_inbox_documents(db: Any) -> dict[str, int]:
        """同步未撤销批次且未停用（kb_mode <> 'off'）的收件箱资料段落块到 Cascade。"""
        if not _cascade_tables_ready(db):
            return {"upserted": 0, "unchanged": 0, "deleted": 0}
        wm_cache = CascadeIndexer._get_db_watermarks(db)
        cache_key = ("inbox_chunk", "")
        if CascadeIndexer._can_use_watermark_fast_skip():
            with _read_ctx(db):
                wm = CascadeIndexer._probe_inbox_documents_watermark(db._conn)
            if wm_cache.get(cache_key) == wm:
                return {"upserted": 0, "unchanged": int(wm[-2]), "deleted": 0}
        with db._lock:
            rows = db._conn.execute(
                """
                SELECT doc.id, doc.batch_id, doc.title, doc.content,
                       doc.source_kind, doc.source_path, doc.created_at,
                       COALESCE(meta.kb_mode, 'context') AS kb_mode
                FROM inbox_documents doc
                JOIN import_batches b ON b.id = doc.batch_id
                LEFT JOIN knowledge_document_meta meta ON meta.doc_id = doc.id
                WHERE b.undone_at IS NULL
                  AND COALESCE(meta.kb_mode, 'context') <> 'off'
                ORDER BY doc.created_at DESC, doc.id ASC
                """
            ).fetchall()
        units, source_hashes = CascadeIndexer._build_inbox_document_units(rows)

        def _verify_live_inbox(conn: sqlite3.Connection, candidates: list[CascadeUnit]) -> list[CascadeUnit]:
            if not candidates:
                return []
            doc_ids = list(dict.fromkeys(u.source_id for u in candidates))
            live = CascadeIndexer._query_live_inbox_documents(conn, doc_ids)
            return [u for u in candidates if live.get(u.source_id) == source_hashes.get(u.source_id)]

        def _filter_stale_inbox_deletions(
            conn: sqlite3.Connection,
            candidate_rows: list[sqlite3.Row],
            live_source_ids: set[str],
        ) -> list[str]:
            external_doc_ids = list(
                dict.fromkeys(
                    str(r["source_id"]) for r in candidate_rows if str(r["source_id"]) not in live_source_ids
                )
            )
            live = CascadeIndexer._query_live_inbox_documents(conn, external_doc_ids) if external_doc_ids else {}
            stale: list[str] = []
            for r in candidate_rows:
                sid = str(r["source_id"])
                if sid in live_source_ids or sid not in live:
                    stale.append(str(r["unit_id"]))
            return stale

        result = CascadeIndexer.reconcile_kind(
            db,
            "inbox_chunk",
            units,
            verify_live=_verify_live_inbox,
            filter_stale_deletions=_filter_stale_inbox_deletions,
        )
        with db._lock:
            wm_cache[cache_key] = CascadeIndexer._probe_inbox_documents_watermark(db._conn)
        return result

    @staticmethod
    def sync_memory_index(db: Any) -> dict[str, int]:
        """同步持久表 memory_index 到 Cascade（供 SQLiteMemoryAdapter 突破 200 条窗口限制）。"""
        with db._lock:
            has_table = db._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_index'"
            ).fetchone()
            if not has_table:
                return {"upserted": 0, "unchanged": 0, "deleted": 0}
            rows = db._conn.execute(
                "SELECT memory_id, item_id, item_version, text, metadata_json, created_at FROM memory_index"
            ).fetchall()
        units, mem_expect = CascadeIndexer._build_memory_index_units(rows)

        def _verify_live_memory(conn: sqlite3.Connection, candidates: list[CascadeUnit]) -> list[CascadeUnit]:
            if not candidates:
                return []
            mem_ids = list(
                dict.fromkeys(
                    str(u.metadata.get("memory_id") or u.unit_id.removeprefix("mem:")) for u in candidates
                )
            )
            live = CascadeIndexer._query_live_memory_index(conn, mem_ids)
            return [u for u in candidates if live.get(u.unit_id) == mem_expect.get(u.unit_id)]

        def _filter_stale_memory_deletions(
            conn: sqlite3.Connection,
            candidate_rows: list[sqlite3.Row],
            live_source_ids: set[str],
        ) -> list[str]:
            mem_ids = list(
                dict.fromkeys(str(r["unit_id"]).removeprefix("mem:") for r in candidate_rows)
            )
            live = CascadeIndexer._query_live_memory_index(conn, mem_ids) if mem_ids else {}
            stale: list[str] = []
            for r in candidate_rows:
                uid = str(r["unit_id"])
                if live.get(uid) != (str(r["source_id"]), int(r["source_version"])):
                    stale.append(uid)
            return stale

        return CascadeIndexer.reconcile_kind(
            db,
            "memory_index",
            units,
            verify_live=_verify_live_memory,
            filter_stale_deletions=_filter_stale_memory_deletions,
        )

    @staticmethod
    def ensure_vectors(
        db: Any,
        *,
        embedder: OptionalOnnxEmbedder,
        unit_kinds: tuple[CascadeUnitKind, ...],
        owner_id: str | None = None,
        max_encode: int = MAX_EMBED_BATCH_PER_QUERY,
    ) -> int:
        """为目标范围中缺失或 content_hash 已过期的 Cascade 单元懒生成 1-Bit 签名与归一化原向量。"""
        if not embedder.available or not unit_kinds or not _cascade_tables_ready(db):
            return 0
        model_id = embedder.model_id
        kind_placeholders = ",".join("?" for _ in unit_kinds)
        params: list[Any] = [model_id, *unit_kinds]
        owner_clause = ""
        if owner_id is not None:
            owner_clause = "AND u.owner_id = ?"
            params.append(owner_id)
        params.append(max(1, int(max_encode)))

        with db._lock:
            missing_rows = db._conn.execute(
                f"""
                SELECT u.unit_id, u.title, u.heading, u.body_text, u.content_hash
                FROM memory_cascade_units u
                LEFT JOIN memory_cascade_vectors v
                  ON v.unit_id = u.unit_id AND v.model_id = ?
                WHERE u.unit_kind IN ({kind_placeholders})
                  {owner_clause}
                  AND (v.unit_id IS NULL OR v.content_hash <> u.content_hash)
                ORDER BY u.source_created_at DESC, u.unit_id ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
        if not missing_rows:
            return 0

        texts: list[str] = []
        for r in missing_rows:
            title = str(r["title"] or "").strip()
            heading = str(r["heading"] or "").strip()
            body = str(r["body_text"] or "").strip()
            parts = [title]
            if heading and heading != title:
                parts.append(heading)
            parts.append(body)
            texts.append(" ".join(p for p in parts if p)[:512])

        encoded = embedder.encode(texts)
        if not encoded or len(encoded) != len(missing_rows):
            return 0

        now = now_iso()
        records: list[tuple[str, str, int, bytes, bytes, str, str]] = []
        for row, vec in zip(missing_rows, encoded):
            norm = l2_normalize(vec)
            if not norm:
                continue
            bits = quantize_1bit(norm)
            blob = pack_norm_vector(norm)
            records.append(
                (
                    str(row["unit_id"]),
                    model_id,
                    len(norm),
                    bits,
                    blob,
                    str(row["content_hash"]),
                    now,
                )
            )
        if not records:
            return 0
        try:
            with db.transaction():
                rec_ids = [r[0] for r in records]
                live_hashes: dict[str, str] = {}
                for offset in range(0, len(rec_ids), 200):
                    batch = rec_ids[offset : offset + 200]
                    placeholders = ",".join("?" for _ in batch)
                    live_rows = db._conn.execute(
                        f"SELECT unit_id, content_hash FROM memory_cascade_units WHERE unit_id IN ({placeholders})",
                        batch,
                    ).fetchall()
                    for lr in live_rows:
                        live_hashes[str(lr["unit_id"])] = str(lr["content_hash"])
                live_records = [r for r in records if live_hashes.get(r[0]) == r[5]]
                if not live_records:
                    return 0
                db._conn.executemany(
                    """
                    INSERT INTO memory_cascade_vectors(
                        unit_id, model_id, dim, bits_blob, norm_vector_blob, content_hash, updated_at
                    ) VALUES (?,?,?,?,?,?,?)
                    ON CONFLICT(unit_id, model_id) DO UPDATE SET
                        dim = excluded.dim,
                        bits_blob = excluded.bits_blob,
                        norm_vector_blob = excluded.norm_vector_blob,
                        content_hash = excluded.content_hash,
                        updated_at = excluded.updated_at
                    """,
                    live_records,
                )
            return len(live_records)
        except Exception:
            # 向量缓存属运行时派生加速层，写入异常绝不阻断主检索
            return 0

    @staticmethod
    def rebuild_all(
        db: Any,
        *,
        owner_id: str = "pensieve",
        embedder: OptionalOnnxEmbedder | None = None,
    ) -> dict[str, Any]:
        """清空并从权威 SQLite 业务表全量重建 Cascade 派生索引（支持空库恢复自愈）。"""
        if not _cascade_tables_ready(db):
            return {"rebuilt": False}
        with db.transaction():
            db._conn.execute("DELETE FROM memory_cascade_vectors")
            db._conn.execute("DELETE FROM memory_cascade_fts")
            db._conn.execute("DELETE FROM memory_cascade_units")
            CascadeIndexer._invalidate_db_watermarks(db)
        stats = {
            "rebuilt": True,
            "dataset_item": CascadeIndexer.sync_dataset_items(db, owner_id=owner_id),
            "diary_chunk": CascadeIndexer.sync_diary_revisions(db, owner_id=owner_id),
            "inbox_chunk": CascadeIndexer.sync_inbox_documents(db),
            "memory_index": CascadeIndexer.sync_memory_index(db),
            "vectors_encoded": 0,
        }
        if embedder is not None and embedder.available:
            stats["vectors_encoded"] = CascadeIndexer.ensure_vectors(
                db,
                embedder=embedder,
                unit_kinds=("dataset_item", "diary_chunk", "inbox_chunk", "memory_index"),
                max_encode=2000,
            )
        return stats


_DEFAULT_RECONCILE_KIND = CascadeIndexer.reconcile_kind


def _fts_candidates(
    db: Any,
    *,
    match_expr: str,
    unit_kinds: tuple[CascadeUnitKind, ...],
    owner_id: str | None,
    top_k: int,
) -> list[str]:
    if not match_expr or not unit_kinds or top_k <= 0:
        return []
    kind_placeholders = ",".join("?" for _ in unit_kinds)
    params: list[Any] = [match_expr, *unit_kinds]
    owner_clause = ""
    if owner_id is not None:
        owner_clause = "AND owner_id = ?"
        params.append(owner_id)
    params.append(top_k)
    sql = (
        f"SELECT unit_id FROM memory_cascade_fts "
        f"WHERE memory_cascade_fts MATCH ? AND unit_kind IN ({kind_placeholders}) {owner_clause} "
        f"ORDER BY bm25(memory_cascade_fts, 0.0, 0.0, 0.0, 2.0, 1.0) ASC "
        f"LIMIT ?"
    )
    try:
        with _read_ctx(db):
            rows = db._conn.execute(sql, params).fetchall()
        return [str(r["unit_id"]) for r in rows]
    except sqlite3.OperationalError:
        return []


def hybrid_search(
    db: Any,
    query: str,
    *,
    unit_kinds: tuple[CascadeUnitKind, ...],
    owner_id: str | None = None,
    embedder: OptionalOnnxEmbedder | None = None,
    lex_top_k: int = DEFAULT_LEX_TOP_K,
    vec_top_k: int = DEFAULT_VEC_TOP_K,
    kind_weights: dict[str, float] | None = None,
    include_heading_boost: bool = False,
    min_vec_only_score: float = 0.15,
) -> list[HybridSearchHit]:
    """双路混合检索：FTS5 倒排粗排 + 全库 1-Bit POPCNT 粗排 -> 存储 float32 原向量精排与 RRF 融合。"""
    normalized_query = (query or "").strip()
    if not normalized_query or not unit_kinds or not _cascade_tables_ready(db):
        return []

    query_tokens = tokenize_query(normalized_query)
    query_lower = normalized_query.lower()

    # 1. 词法路（FTS5 单次倒排查出 Top-K）
    match_expr = build_fts_match_query(query_tokens)
    lex_ids = _fts_candidates(
        db,
        match_expr=match_expr,
        unit_kinds=unit_kinds,
        owner_id=owner_id,
        top_k=lex_top_k,
    )
    lex_rank_map: dict[str, int] = {uid: rank for rank, uid in enumerate(lex_ids, start=1)}

    # 2. 语义路（1-Bit POPCNT 全库粗排，彻底覆盖字面零重合的纯语义相关记忆）
    q_norm: list[float] | None = None
    vec_coarse_ids: list[str] = []
    active_embedder = embedder if (embedder is not None and embedder.available) else None
    if active_embedder is not None:
        CascadeIndexer.ensure_vectors(
            db,
            embedder=active_embedder,
            unit_kinds=unit_kinds,
            owner_id=owner_id,
        )
        encoded_q = active_embedder.encode([normalized_query[:512]])
        if encoded_q and encoded_q[0]:
            q_norm = l2_normalize(encoded_q[0])
        if q_norm:
            q_bits = bits_bytes_to_int(quantize_1bit(q_norm))
            kind_placeholders = ",".join("?" for _ in unit_kinds)
            params: list[Any] = [active_embedder.model_id, *unit_kinds]
            owner_clause = ""
            if owner_id is not None:
                owner_clause = "AND u.owner_id = ?"
                params.append(owner_id)
            with _read_ctx(db):
                bit_rows = db._conn.execute(
                    f"""
                    SELECT v.unit_id, v.dim, v.bits_blob
                    FROM memory_cascade_vectors v
                    JOIN memory_cascade_units u ON u.unit_id = v.unit_id
                    WHERE v.model_id = ?
                      AND u.unit_kind IN ({kind_placeholders})
                      {owner_clause}
                      AND v.content_hash = u.content_hash
                    """,
                    params,
                ).fetchall()
            if bit_rows:
                bit_candidates = (
                    (str(r["unit_id"]), int(r["dim"]), bits_bytes_to_int(bytes(r["bits_blob"])))
                    for r in bit_rows
                )
                ranked_1bit = rank_1bit_candidates(q_bits, bit_candidates, top_k=vec_top_k)
                vec_coarse_ids = [uid for uid, _dist in ranked_1bit]

    # 3. 并集批量回取单元正文 + 存储原向量精确重排
    candidate_ids: list[str] = []
    seen_ids: set[str] = set()
    for uid in (*lex_ids, *vec_coarse_ids):
        if uid not in seen_ids:
            seen_ids.add(uid)
            candidate_ids.append(uid)
    if not candidate_ids:
        return []

    placeholders = ",".join("?" for _ in candidate_ids)
    with _read_ctx(db):
        unit_rows = db._conn.execute(
            f"""
            SELECT unit_id, owner_id, unit_kind, source_id, source_version, chunk_index,
                   title, heading, body_text, metadata_json, source_created_at
            FROM memory_cascade_units
            WHERE unit_id IN ({placeholders})
            """,
            candidate_ids,
        ).fetchall()

    unit_map = {str(r["unit_id"]): r for r in unit_rows}
    if not unit_map:
        return []

    # 按主键批量取回归一化 float32 向量做精确余弦重排
    exact_vec_scores: dict[str, float] = {}
    vec_rank_map: dict[str, int] = {}
    if q_norm and active_embedder is not None:
        with _read_ctx(db):
            vec_rows = db._conn.execute(
                f"""
                SELECT unit_id, dim, norm_vector_blob
                FROM memory_cascade_vectors
                WHERE model_id = ? AND unit_id IN ({placeholders})
                """,
                [active_embedder.model_id, *candidate_ids],
            ).fetchall()
        for r in vec_rows:
            uid = str(r["unit_id"])
            vec = unpack_norm_vector(bytes(r["norm_vector_blob"]), int(r["dim"]))
            if vec and len(vec) == len(q_norm):
                exact_vec_scores[uid] = dot_product(q_norm, vec)
        sorted_vec = sorted(exact_vec_scores.items(), key=lambda kv: kv[1], reverse=True)
        vec_rank_map = {uid: rank for rank, (uid, _s) in enumerate(sorted_vec, start=1)}

    weights = kind_weights or {}
    hits: list[HybridSearchHit] = []
    for uid in candidate_ids:
        row = unit_map.get(uid)
        if row is None:
            continue
        title = str(row["title"] or "")
        heading = str(row["heading"] or "")
        body_text = str(row["body_text"] or "")
        searchable = (
            f"{title}\n{heading}\n{body_text}"
            if heading and heading != title
            else f"{title}\n{body_text}"
        )
        lex_s, first_pos = lexical_score(query_tokens, searchable)
        if include_heading_boost:
            lex_s = lex_s + heading_exact_boost(query_lower, title, heading)
        vec_s = exact_vec_scores.get(uid)

        if vec_s is None and lex_s <= 0.0:
            continue

        u_kind = str(row["unit_kind"])
        k_weight = float(weights.get(u_kind, 1.0))
        final_score = hybrid_fuse_score(
            vec_score=vec_s,
            lex_score=lex_s,
            vec_rank=vec_rank_map.get(uid),
            lex_rank=lex_rank_map.get(uid),
            kind_weight=k_weight,
        )
        if vec_s is not None and lex_s <= 0.0 and final_score < min_vec_only_score:
            continue

        try:
            meta = json.loads(row["metadata_json"] or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except (TypeError, ValueError):
            meta = {}

        hits.append(
            HybridSearchHit(
                unit_id=uid,
                owner_id=str(row["owner_id"]),
                unit_kind=u_kind,  # type: ignore[arg-type]
                source_id=str(row["source_id"]),
                source_version=int(row["source_version"]),
                chunk_index=int(row["chunk_index"]),
                title=title,
                heading=heading,
                body_text=body_text,
                metadata=meta,
                source_created_at=str(row["source_created_at"]),
                score=final_score,
                lex_score=lex_s,
                vec_score=vec_s,
                first_pos=first_pos,
            )
        )

    hits.sort(key=lambda h: (h.score, h.source_created_at, h.unit_id), reverse=True)
    return hits
