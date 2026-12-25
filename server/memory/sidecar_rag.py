"""旁路离线历史 RAG 检索器（基于 Cascade 派生索引 + 1-Bit 混合精排 + 权威主表实时守卫）。

检索范围：
1. ``dataset_items``：仅限当前 SQLite 中仍为 ``status='approved'`` 且
   ``lineage_json.memory_eligible`` 为真的正式个人条目（经 LiveStatusGuard 实时回查主表，
   已撤回/已取代/未审核条目一律不可见）。
2. ``diary_revisions``：非当前篇、非当日、未撤回的历史日记最新定稿。
3. ``inbox_documents``：已确认且未撤销批次（``import_batches.undone_at IS NULL``）
   且 ``kb_mode <> 'off'`` 的收集资料文档。

排序策略：
- 统一由 ``CascadeIndexer`` 增量维护 FTS5 倒排索引与 1-Bit 二值签名/归一化原向量缓存；
- 存在可用本地 CPU ONNX 模型（或自定义 ``embedder``）时，执行全库 1-Bit POPCNT 粗排 + FTS5 粗排，
  并集加载存储 float32 原向量做精确余弦与 RRF 融合；缺权重时无缝退化为纯 FTS5/词法检索。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import time
from typing import Any, Literal

from .index import (
    CascadeIndexer,
    EmbedderFn,
    OptionalOnnxEmbedder,
    cosine_similarity as _cosine_similarity,
    extract_snippet as _extract_snippet,
    hybrid_search,
    lexical_score as _lexical_score,
    tokenize_query,
)
from .index.embedder import (
    _DEFAULT_EMBEDDING_CANDIDATES,
    _EMBEDDER_CACHE,
    _resolve_onnx_files,
    probe_onnx_embedding_availability,
)
from .tracks.guard import LiveStatusGuard

SourceType = Literal["dataset_item", "diary_revision", "inbox_document"]
_SIDECAR_ONNX_MEMO: dict[str, Any] = {"env_val": None, "expires_at": 0.0, "ok": False}
_UNAVAILABLE_EMBEDDER: OptionalOnnxEmbedder | None = None

__all__ = [
    "EmbedderFn",
    "OptionalOnnxEmbedder",
    "SidecarCandidate",
    "SidecarHistoryRetriever",
    "SourceType",
    "_DEFAULT_EMBEDDING_CANDIDATES",
    "_EMBEDDER_CACHE",
    "_cosine_similarity",
    "_extract_snippet",
    "_lexical_score",
    "_resolve_onnx_files",
    "tokenize_query",
]


@dataclass(frozen=True)
class SidecarCandidate:
    """一条供旁路参考轨消费的只读历史候选。"""

    ref_id: str
    source_type: SourceType
    source_id: str
    title: str
    snippet: str
    full_text: str
    created_at: str
    score: float
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref_id": self.ref_id,
            "source_type": self.source_type,
            "source_id": self.source_id,
            "title": self.title,
            "snippet": self.snippet,
            "created_at": self.created_at,
            "score": round(float(self.score), 4),
            "metadata": dict(self.metadata),
        }


class SidecarHistoryRetriever:
    """旁路历史检索器（Cascade 派生索引 + 1-Bit 混合精排 + 权威主表实时守卫）。"""

    def __init__(
        self,
        database: Any,
        *,
        embedder: EmbedderFn | OptionalOnnxEmbedder | None = None,
        model_path: str | Path | None = None,
        model_id: str | None = None,
    ) -> None:
        global _UNAVAILABLE_EMBEDDER
        self.db = database
        if isinstance(embedder, OptionalOnnxEmbedder):
            self._embedder = embedder
        elif embedder is None and model_path is None and model_id is None:
            env_val = os.environ.get("PENSIEVE_EMBEDDING_MODEL_PATH") or ""
            now_m = time.monotonic()
            if _SIDECAR_ONNX_MEMO["env_val"] == env_val and now_m < float(_SIDECAR_ONNX_MEMO["expires_at"]):
                onnx_ok = bool(_SIDECAR_ONNX_MEMO["ok"])
            else:
                onnx_ok, _ = probe_onnx_embedding_availability()
                _SIDECAR_ONNX_MEMO.update({"env_val": env_val, "expires_at": now_m + 15.0, "ok": onnx_ok})
            if onnx_ok:
                self._embedder = OptionalOnnxEmbedder()
            else:
                if _UNAVAILABLE_EMBEDDER is None:
                    _UNAVAILABLE_EMBEDDER = OptionalOnnxEmbedder(model_path="__pensieve_none__")
                self._embedder = _UNAVAILABLE_EMBEDDER
        else:
            self._embedder = OptionalOnnxEmbedder(
                model_path=model_path,
                embedder=embedder,
                model_id=model_id,
            )

    @property
    def embedder(self) -> OptionalOnnxEmbedder:
        return self._embedder

    @property
    def vector_enabled(self) -> bool:
        return self._embedder.available

    def retrieve(
        self,
        query: str,
        *,
        exclude_diary_id: str | None = None,
        exclude_date: str | None = None,
        owner_id: str = "pensieve",
        limit: int = 5,
        sync_inbox: bool = True,
    ) -> list[SidecarCandidate]:
        """对本地三源数据做混合检索，返回 Top-N 旁路候选（绝不修改任何业务表）。"""
        normalized_query = (query or "").strip()
        if not normalized_query or limit <= 0:
            return []

        # 1. 增量对账运行时 Cascade 派生索引（content_hash 未变则零写入、零失效向量）
        CascadeIndexer.sync_dataset_items(self.db, owner_id=owner_id)
        CascadeIndexer.sync_diary_revisions(self.db, owner_id=owner_id)
        if sync_inbox:
            CascadeIndexer.sync_inbox_documents(self.db)

        # inbox_documents 全局共享（owner_id='pensieve'）；若调用方传非默认 owner_id，
        # 粗排不限制 owner_id，在 LiveStatusGuard 阶段精确按 owner_id 校验 dataset_item/diary。
        search_owner = owner_id if owner_id == "pensieve" else None
        raw_hits = hybrid_search(
            self.db,
            normalized_query,
            unit_kinds=("dataset_item", "diary_chunk", "inbox_chunk"),
            owner_id=search_owner,
            embedder=self._embedder,
            kind_weights={"dataset_item": 1.08, "diary_chunk": 1.0, "inbox_chunk": 1.0},
            min_vec_only_score=0.15,
        )
        if not raw_hits:
            return []

        # 2. 权威主表实时状态守卫：撤回/撤销/当日/当前篇 0ms 延迟立即拦截
        item_pairs = [
            (h.source_id, h.source_version)
            for h in raw_hits
            if h.unit_kind == "dataset_item"
        ]
        diary_rev_ids = [h.source_id for h in raw_hits if h.unit_kind == "diary_chunk"]
        inbox_doc_ids = [h.source_id for h in raw_hits if h.unit_kind == "inbox_chunk"]

        valid_items = (
            LiveStatusGuard.filter_dataset_items(
                self.db,
                item_pairs,
                owner_id=owner_id,
                exclude_diary_id=exclude_diary_id,
                exclude_date=exclude_date,
            )
            if item_pairs
            else set()
        )
        valid_diaries = (
            LiveStatusGuard.filter_diary_revisions(
                self.db,
                diary_rev_ids,
                owner_id=owner_id,
                exclude_diary_id=exclude_diary_id,
                exclude_date=exclude_date,
            )
            if diary_rev_ids
            else {}
        )
        valid_inbox = (
            LiveStatusGuard.filter_inbox_documents(
                self.db,
                inbox_doc_ids,
                allowed_modes=frozenset({"context", "sidecar"}),
            )
            if inbox_doc_ids
            else {}
        )

        # 3. 按来源实体归并去重（同篇日记或同份资料多个分块只保留最高分片段），保持既有 ref_id 契约
        candidates: list[SidecarCandidate] = []
        seen_refs: set[str] = set()
        for hit in raw_hits:
            if hit.unit_kind == "dataset_item":
                if (hit.source_id, hit.source_version) not in valid_items:
                    continue
                ref_id = f"item:{hit.source_id}"
                if ref_id in seen_refs:
                    continue
                seen_refs.add(ref_id)
                snippet = _extract_snippet(hit.body_text, hit.first_pos)
                meta = dict(hit.metadata)
                meta.setdefault("full_excerpt", _extract_snippet(hit.body_text, hit.first_pos, max_chars=520))
                candidates.append(
                    SidecarCandidate(
                        ref_id=ref_id,
                        source_type="dataset_item",
                        source_id=hit.source_id,
                        title=hit.title,
                        snippet=snippet,
                        full_text=hit.body_text[:1000],
                        created_at=hit.source_created_at,
                        score=hit.score,
                        metadata=meta,
                    )
                )
            elif hit.unit_kind == "diary_chunk":
                live_diary = valid_diaries.get(hit.source_id)
                if live_diary is None:
                    continue
                ref_id = f"diary:{hit.source_id}"
                if ref_id in seen_refs:
                    continue
                seen_refs.add(ref_id)
                snippet = _extract_snippet(hit.body_text, hit.first_pos)
                candidates.append(
                    SidecarCandidate(
                        ref_id=ref_id,
                        source_type="diary_revision",
                        source_id=hit.source_id,
                        title=f"{live_diary['diary_date']} 日记定稿",
                        snippet=snippet,
                        full_text=live_diary["raw_text"][:1000],
                        created_at=live_diary["submitted_at"],
                        score=hit.score,
                        metadata={
                            "diary_id": live_diary["diary_id"],
                            "diary_date": live_diary["diary_date"],
                            "revision_no": live_diary["revision_no"],
                            "full_excerpt": _extract_snippet(hit.body_text, hit.first_pos, max_chars=520),
                        },
                    )
                )
            elif hit.unit_kind == "inbox_chunk":
                live_doc = valid_inbox.get(hit.source_id)
                if live_doc is None:
                    continue
                ref_id = f"inbox:{hit.source_id}"
                if ref_id in seen_refs:
                    continue
                seen_refs.add(ref_id)
                full_text = f"{live_doc['title']}\n{hit.body_text}"
                snippet = _extract_snippet(hit.body_text, hit.first_pos)
                candidates.append(
                    SidecarCandidate(
                        ref_id=ref_id,
                        source_type="inbox_document",
                        source_id=hit.source_id,
                        title=live_doc["title"],
                        snippet=snippet,
                        full_text=full_text[:1000],
                        created_at=live_doc["created_at"],
                        score=hit.score,
                        metadata={
                            "batch_id": live_doc["batch_id"],
                            "source_kind": live_doc["source_kind"],
                            "source_path": live_doc["source_path"],
                            "kb_mode": live_doc["kb_mode"],
                            "heading": hit.heading,
                            "full_excerpt": _extract_snippet(hit.body_text, hit.first_pos, max_chars=520),
                        },
                    )
                )
            if len(candidates) >= limit:
                break

        candidates.sort(key=lambda item: (item.score, item.created_at), reverse=True)
        return candidates[:limit]
