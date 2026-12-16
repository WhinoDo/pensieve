"""长期记忆适配层（计划 §12）。

MemoryAdapter 统一协调访问：只写入 approved 且 memory_eligible 的条目；
召回结果回查 SQLite 保证撤销立即生效。第一版提供 SQLite 回退实现，
Mem0 OSS 作为可替换后端（接口保持一致）。
"""

from __future__ import annotations

import json
import logging
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from ..personal import now_iso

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
    """基于 SQLite 的检索回退实现（无向量，关键词匹配）。

    生产向量索引由 Mem0/Qdrant 提供；本实现保证来源可追溯、
    撤销即时生效，语义能力有限但接口一致。
    """

    def __init__(self, database: Any):
        self.db = database
        self._ensure_table()

    def _ensure_table(self) -> None:
        with self.db._lock:
            self.db._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS memory_index (
                  memory_id TEXT PRIMARY KEY,
                  item_id TEXT NOT NULL,
                  item_version INTEGER NOT NULL,
                  text TEXT NOT NULL,
                  metadata_json TEXT NOT NULL,
                  created_at TEXT NOT NULL,
                  UNIQUE (item_id, item_version)
                )
                """
            )
            self.db._commit()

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
                    now_iso(),
                ),
            )
            self.db._commit()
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
        """关键词匹配 + SQLite 回查（撤销条目立即不可见）。"""
        filters = filters or {}
        # owner/kind/valid 谓词下推到 SQL：先过滤再 LIMIT，避免新增条目挤掉目标匹配。
        owner = filters.get("owner_id")
        kind = filters.get("kind")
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
        valid_from, valid_to = filters.get("valid_from"), filters.get("valid_to")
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
        sql += " ORDER BY created_at DESC LIMIT 200"
        with self.db._lock:
            rows = self.db._conn.execute(sql, params).fetchall()

        results: list[MemoryRecord] = []
        query_lower = query.lower()
        # 分词只依赖查询本身，提到循环外避免逐行重算。
        query_tokens = set(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]{2}", query_lower) + [query_lower[i:i+2] for i in range(len(query_lower)-1) if re.match(r"[\u4e00-\u9fff]{2}", query_lower[i:i+2])])
        for row in rows:
            try:
                metadata = json.loads(row["metadata_json"] or "{}")
            except (ValueError, TypeError):
                continue  # 坏行跳过，不放弃整个召回
            # 简易相关性：查询词在 text 中出现
            text_lower = row["text"].lower()
            score = 0.0
            for token in query_tokens:
                if token and token in text_lower:
                    score += 1.0
            if score <= 0 and query_lower:
                continue
            # 回查 SQLite：条目必须仍然 approved
            item = self._get_item_status(row["item_id"])
            if not item or item.get("status") != "approved" or item["item_version"] != row["item_version"]:
                continue  # 撤销/失效立即退出召回
            try:
                eligible = json.loads(item.get("lineage_json") or "{}").get("memory_eligible")
            except (ValueError, TypeError):
                continue
            if not eligible:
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
            cursor = self.db._conn.execute(
                "DELETE FROM memory_index WHERE item_id=? AND item_version=?",
                (item_id, item_version),
            )
            self.db._commit()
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
            target = next((it for it in database.list_dataset_items() if it["id"] == item_ref), None)
            if not target and "@" in item_ref:
                base, _, version = item_ref.rpartition("@")
                if version.isdigit():
                    target = next((it for it in database.list_dataset_items() if it["id"] == base and it["item_version"] == int(version)), None)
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
