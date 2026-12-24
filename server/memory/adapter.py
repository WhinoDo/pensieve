"""长期记忆适配层（计划 §12）。

MemoryAdapter 统一协调访问：只写入 approved 且 memory_eligible 的条目；
召回结果经 LiveStatusGuard 实时回查 SQLite 主表保证撤销立即生效。
SQLiteMemoryAdapter 通过 Cascade 派生索引（FTS5 + 可选 1-Bit 混合向量精排）
突破早期 LIMIT 200 窗口截断，同时保留 memory_index 持久表用于完整备份。
"""

from __future__ import annotations

import json
import logging
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from ..personal import now_iso
from .index import CascadeIndexer, CascadeUnit, OptionalOnnxEmbedder, hybrid_search, tokenize_query
from .tracks.guard import LiveStatusGuard

logger = logging.getLogger(__name__)


@dataclass
class MemoryRecord:
    memory_id: str
    item_id: str
    item_version: int
    text: str
    metadata: dict[str, Any]
    score: float | None = None


class MemoryAdapter(ABC):
    """记忆后端抽象：显式写入、对账、召回、删除。"""

    @abstractmethod
    def write(
        self,
        *,
        item_id: str,
        item_version: int,
        text: str,
        metadata: dict[str, Any],
    ) -> str | None:
        """写入一条已确认条目。返回 memory_id；重复写入应幂等。

        infer=False 语义：直接使用 text，不再抽取/改写事实。
        """

    @abstractmethod
    def reconcile(self, item_id: str, item_version: int) -> str | None:
        """崩溃窗口对账：按 item_id+item_version 找既有索引项。

        找到则补映射返回 memory_id，否则返回 None（需重新 write）。
        """

    @abstractmethod
    def recall(
        self,
        query: str,
        *,
        limit: int = 5,
        filters: dict[str, Any] | None = None,
    ) -> list[MemoryRecord]:
        """语义召回。filters 含 owner、valid 时间范围、kind 等。"""

    @abstractmethod
    def forget(self, item_id: str, item_version: int) -> bool:
        """删除/失效一个条目的记忆投影。"""


class SQLiteMemoryAdapter(MemoryAdapter):
    """基于 SQLite + Cascade 派生索引的记忆实现（FTS5 倒排 + 可选 1-Bit 混合向量精排）。

    保留 memory_index 持久表用于完整备份，通过 Cascade 索引突破 200 条窗口截断；
    每次召回经 LiveStatusGuard 实时回查 dataset_items，保证来源可追溯、撤销即时生效。
    """

    def __init__(self, database: Any, *, embedder: OptionalOnnxEmbedder | None = None):
        self.db = database
        self._embedder = embedder
        self._ensure_table()

    def _ensure_table(self) -> None:
        with self.db._lock:
            exists = self.db._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_index'"
            ).fetchone()
        if exists is None:
            raise RuntimeError("memory_index 表尚未初始化，请先执行数据库迁移")

    def write(
        self,
        *,
        item_id: str,
        item_version: int,
        text: str,
        metadata: dict[str, Any],
    ) -> str | None:
        existing = self.reconcile(item_id, item_version)
        if existing:
            return existing
        memory_id = f"mem-{item_id}-v{item_version}"
        created_at = now_iso()
        with self.db._lock:
            self.db._conn.execute(
                """
                INSERT OR IGNORE INTO memory_index(memory_id, item_id, item_version, text, metadata_json, created_at)
                VALUES (?,?,?,?,?,?)
                """,
                (
                    memory_id,
                    item_id,
                    item_version,
                    text,
                    json.dumps(metadata, ensure_ascii=False),
                    created_at,
                ),
            )
            self.db._commit()
        owner_id = str(metadata.get("owner_id") or "pensieve")
        CascadeIndexer.upsert_units(
            self.db,
            [
                CascadeUnit(
                    unit_id=f"mem:{memory_id}",
                    owner_id=owner_id,
                    unit_kind="memory_index",
                    source_id=item_id,
                    source_version=int(item_version),
                    chunk_index=0,
                    title="",
                    heading="",
                    body_text=text,
                    metadata={**metadata, "memory_id": memory_id},
                    source_created_at=created_at,
                )
            ],
        )
        return memory_id

    def reconcile(self, item_id: str, item_version: int) -> str | None:
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT memory_id FROM memory_index WHERE item_id=? AND item_version=?",
                (item_id, item_version),
            ).fetchone()
        return row["memory_id"] if row else None

    def recall(
        self,
        query: str,
        *,
        limit: int = 5,
        filters: dict[str, Any] | None = None,
    ) -> list[MemoryRecord]:
        """Cascade FTS5 + 可选 1-Bit 混合召回 + LiveStatusGuard 实时回查（撤销条目立即不可见）。"""
        if limit <= 0:
            return []
        filters = filters or {}
        owner = filters.get("owner_id")
        kind = filters.get("kind")
        valid_from, valid_to = filters.get("valid_from"), filters.get("valid_to")
        normalized_query = (query or "").strip()

        # 非空查询且具备标准分词或向量能力时走 Cascade 索引（突破 200 条上限并支持 1-Bit 向量精排）
        if normalized_query and CascadeIndexer.ensure_ready(self.db) and (
            tokenize_query(normalized_query) or (self._embedder is not None and self._embedder.available)
        ):
            CascadeIndexer.sync_memory_index(self.db)
            hits = hybrid_search(
                self.db,
                normalized_query,
                unit_kinds=("memory_index",),
                owner_id=owner,
                embedder=self._embedder,
                lex_top_k=max(64, limit * 8),
                vec_top_k=max(64, limit * 8),
            )
            if hits:
                allowed = LiveStatusGuard.filter_dataset_items(
                    self.db,
                    [(h.source_id, h.source_version) for h in hits],
                    valid_from=valid_from,
                    valid_to=valid_to,
                )
                results: list[MemoryRecord] = []
                for hit in hits:
                    if (hit.source_id, hit.source_version) not in allowed:
                        continue
                    meta = {k: v for k, v in hit.metadata.items() if k != "memory_id"}
                    if kind and meta.get("kind") != kind:
                        continue
                    memory_id = str(hit.metadata.get("memory_id") or hit.unit_id.removeprefix("mem:"))
                    results.append(
                        MemoryRecord(
                            memory_id=memory_id,
                            item_id=hit.source_id,
                            item_version=hit.source_version,
                            text=hit.body_text,
                            metadata=meta,
                            score=hit.score,
                        )
                    )
                    if len(results) >= limit:
                        break
                return results
            return []

        # 空查询或单字符拉丁回退：按 SQL 过滤与 LiveStatusGuard 实时回查
        where: list[str] = []
        params: list[Any] = []
        join = ""
        if owner or kind:
            where.append("json_valid(metadata_json)")
        if owner:
            where.append("COALESCE(json_extract(metadata_json,'$.owner_id'),'pensieve')=?")
            params.append(owner)
        if kind:
            where.append("json_extract(metadata_json,'$.kind')=?")
            params.append(kind)
        if valid_from or valid_to:
            join = " JOIN dataset_items d ON d.id=m.item_id AND d.item_version=m.item_version"
            if valid_from:
                where.append("(json_extract(d.lineage_json,'$.valid_to') IS NULL OR json_extract(d.lineage_json,'$.valid_to')>=?)")
                params.append(valid_from)
            if valid_to:
                where.append("(json_extract(d.lineage_json,'$.valid_from') IS NULL OR json_extract(d.lineage_json,'$.valid_from')<=?)")
                params.append(valid_to)
        sql = f"SELECT m.* FROM memory_index m{join}"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY m.created_at DESC LIMIT 200"
        with self.db._lock:
            rows = self.db._conn.execute(sql, params).fetchall()

        results = []
        query_lower = normalized_query.lower()
        query_tokens = set(
            re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]{2}", query_lower)
            + [
                query_lower[i : i + 2]
                for i in range(len(query_lower) - 1)
                if re.match(r"[\u4e00-\u9fff]{2}", query_lower[i : i + 2])
            ]
        )
        allowed = LiveStatusGuard.filter_dataset_items(
            self.db,
            [(str(r["item_id"]), int(r["item_version"])) for r in rows],
            valid_from=valid_from,
            valid_to=valid_to,
        )
        for row in rows:
            try:
                metadata = json.loads(row["metadata_json"] or "{}")
            except (ValueError, TypeError):
                continue
            text_lower = row["text"].lower()
            score = 0.0
            for token in query_tokens:
                if token and token in text_lower:
                    score += 1.0
            if score <= 0 and query_lower:
                continue
            if (str(row["item_id"]), int(row["item_version"])) not in allowed:
                continue
            results.append(
                MemoryRecord(
                    memory_id=row["memory_id"],
                    item_id=row["item_id"],
                    item_version=int(row["item_version"]),
                    text=row["text"],
                    metadata=metadata,
                    score=score,
                )
            )
        results.sort(key=lambda r: r.score or 0, reverse=True)
        return results[:limit]

    def forget(self, item_id: str, item_version: int) -> bool:
        with self.db._lock:
            rows = self.db._conn.execute(
                "SELECT memory_id FROM memory_index WHERE item_id=? AND item_version=?",
                (item_id, item_version),
            ).fetchall()
            cursor = self.db._conn.execute(
                "DELETE FROM memory_index WHERE item_id=? AND item_version=?",
                (item_id, item_version),
            )
            self.db._commit()
        for r in rows:
            CascadeIndexer.delete_unit(self.db, f"mem:{r['memory_id']}")
        return cursor.rowcount > 0

    def _get_item_status(self, item_id: str) -> dict[str, Any] | None:
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT status, item_version, lineage_json FROM dataset_items WHERE id=? LIMIT 1",
                (item_id,),
            ).fetchone()
        return dict(row) if row else None

    def sync_item(self, item: dict[str, Any]) -> str | None:
        """业务层入口：审核通过且 memory_eligible 才写入。"""
        if item.get("status") != "approved":
            return None
        if not item.get("memory_eligible", False):
            return None
        text = item.get("display_text") or json.dumps(item.get("payload") or {}, ensure_ascii=False)
        return self.write(
            item_id=item.get("id") or item.get("logical_id", ""),
            item_version=int(item.get("item_version", 1)),
            text=text,
            metadata={
                "kind": item.get("kind"),
                "owner_id": item.get("owner_id", "pensieve"),
                "logical_id": item.get("logical_id"),
                "statement_type": item.get("statement_type"),
                "source": item.get("source") or {},
            },
        )


def memory_sync_handler(database: Any, adapter: MemoryAdapter) -> Any:
    """JobWorker handler：把 approved 条目同步到记忆索引。"""

    def handle(job: dict[str, Any]) -> dict[str, Any]:
        with database.transaction():
            item_ref = job.get("input_ref") or ""
            # 先精确查完整 ID，避免误拆包含 '@' 的标识；仅在精确查找未命中时按 id@version 回退。
            target = database.get_dataset_item(item_ref)
            if not target and "@" in item_ref:
                base, _, version = item_ref.rpartition("@")
                if version.isdigit():
                    target = database.get_dataset_item(base, item_version=int(version))
            if not target:
                return {"result_ref": "deleted"}
            if target["status"] != "approved" or not target.get("memory_eligible"):
                adapter.forget(target["id"], target["item_version"])
                return {"result_ref": "skipped"}

            # 先对账再写，避免重复
            memory_id = adapter.reconcile(target["id"], target.get("item_version", 1))
            if memory_id is None:
                if isinstance(adapter, SQLiteMemoryAdapter):
                    memory_id = adapter.sync_item(target)
                else:
                    # 与 sync_item 对齐：保留 owner/logical_id 等元数据；空 display_text 回退 payload。
                    text = target.get("display_text") or json.dumps(target.get("payload") or {}, ensure_ascii=False)
                    memory_id = adapter.write(
                        item_id=target["id"],
                        item_version=int(target.get("item_version", 1)),
                        text=text,
                        metadata={
                            "kind": target.get("kind"),
                            "owner_id": target.get("owner_id", "pensieve"),
                            "logical_id": target.get("logical_id"),
                            "statement_type": target.get("statement_type"),
                            "source": target.get("source") or {},
                        },
                    )

            # 记录映射
            with database._lock:
                database._conn.execute(
                    """
                    INSERT INTO memory_links(item_id, item_version, memory_id, sync_status, created_at, updated_at)
                    VALUES (?,?,?,?,?,?)
                    ON CONFLICT(item_id, item_version) DO UPDATE SET
                      memory_id=excluded.memory_id,
                      sync_status=excluded.sync_status,
                      updated_at=excluded.updated_at
                    """,
                    (
                        target["id"],
                        int(target.get("item_version", 1)),
                        memory_id,
                        "synced" if memory_id else "skipped",
                        now_iso(),
                        now_iso(),
                    ),
                )
                database._commit()
            return {"result_ref": memory_id or "skipped"}

    return handle
