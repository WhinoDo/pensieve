"""Pensieve 统一记忆编排服务门面（Service 层）。

单向依赖：server/plugins/ -> server/memory/service.py -> tracks/ & index/。
"""

from __future__ import annotations

from typing import Any

from .index import CascadeIndexer, OptionalOnnxEmbedder
from .profile_kb import retrieve_knowledge_context
from .sidecar_rag import SidecarCandidate, SidecarHistoryRetriever


class MemoryService:
    """统一编排 Cascade 派生索引重建、状态统计与旁路/知识库检索。"""

    def __init__(
        self,
        database: Any,
        *,
        embedder: OptionalOnnxEmbedder | None = None,
    ) -> None:
        self.db = database
        self._embedder = embedder

    def _active_embedder(self) -> OptionalOnnxEmbedder:
        return self._embedder if self._embedder is not None else OptionalOnnxEmbedder()

    def rebuild_cascade(self, *, owner_id: str = "pensieve") -> dict[str, Any]:
        """从权威 SQLite 主表全量重建运行时 Cascade 派生索引。"""
        return CascadeIndexer.rebuild_all(
            self.db,
            owner_id=owner_id,
            embedder=self._active_embedder(),
        )

    def cascade_stats(self) -> dict[str, Any]:
        """返回当前 Cascade 派生索引表规模统计（仅用于诊断与可观测性）。"""
        if not CascadeIndexer.ensure_ready(self.db):
            return {"ready": False, "units": {}, "vectors": 0}
        with self.db._lock:
            unit_rows = self.db._conn.execute(
                "SELECT unit_kind, count(*) AS cnt FROM memory_cascade_units GROUP BY unit_kind"
            ).fetchall()
            vec_count = self.db._conn.execute(
                "SELECT count(*) FROM memory_cascade_vectors"
            ).fetchone()[0]
        return {
            "ready": True,
            "units": {str(r["unit_kind"]): int(r["cnt"]) for r in unit_rows},
            "vectors": int(vec_count),
        }

    def retrieve_sidecar(
        self,
        query: str,
        *,
        exclude_diary_id: str | None = None,
        exclude_date: str | None = None,
        owner_id: str = "pensieve",
        limit: int = 5,
        sync_inbox: bool = True,
    ) -> list[SidecarCandidate]:
        retriever = SidecarHistoryRetriever(self.db, embedder=self._embedder)
        return retriever.retrieve(
            query,
            exclude_diary_id=exclude_diary_id,
            exclude_date=exclude_date,
            owner_id=owner_id,
            limit=limit,
            sync_inbox=sync_inbox,
        )

    def retrieve_kb_context(
        self,
        query: str,
        *,
        limit: int = 2,
        sync_inbox: bool = True,
    ) -> list[dict[str, Any]]:
        return retrieve_knowledge_context(
            self.db,
            query,
            limit=limit,
            embedder=self._active_embedder(),
            sync_inbox=sync_inbox,
        )
