"""旁路离线历史 RAG 检索器（仅只读查询本地三源数据，零显存占用）。

检索范围：
1. ``dataset_items``：仅限当前 SQLite 中仍为 ``status='approved'`` 且
   ``lineage_json.memory_eligible`` 为真的正式个人条目（严格回查主表状态，
   已撤回/已取代/未审核条目一律不可见）。
2. ``diary_revisions``：非当前篇、非当日、未撤回的历史日记最新定稿。
3. ``inbox_documents``：已确认且未撤销批次（``import_batches.undone_at IS NULL``）
   的收集资料文档。

排序策略：
- 默认使用无外部依赖的混合词项 + 中文 2-gram 词法检索（零报错、纯本地 SQLite）；
- 若配置了本地 CPU ONNX Embedding 权重（或注入自定义 ``embedder``），自动在 CPU 上
  对粗排候选计算余弦相似度并与词法得分融合，无模型文件时无缝退化。
"""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

SourceType = Literal["dataset_item", "diary_revision", "inbox_document"]
EmbedderFn = Callable[[list[str]], list[list[float]]]

_EN_TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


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


def tokenize_query(text: str) -> list[str]:
    """混合提取英文/数字词项与中文 2-gram（短查询保留单字兜底）。"""
    lowered = (text or "").lower().strip()
    if not lowered:
        return []
    tokens: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        if tok and tok not in seen:
            seen.add(tok)
            tokens.append(tok)

    for word in _EN_TOKEN_RE.findall(lowered):
        _add(word)
    for run in _CJK_RUN_RE.findall(lowered):
        if len(run) == 1:
            _add(run)
        else:
            for idx in range(len(run) - 1):
                _add(run[idx : idx + 2])
    return tokens


def _cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    if not vec_a or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    return max(0.0, min(1.0, dot / (norm_a * norm_b)))


def _lexical_score(query_tokens: list[str], text: str) -> tuple[float, int]:
    """返回 (归一化词法得分, 首个命中字符位置)。"""
    if not query_tokens or not text:
        return 0.0, -1
    lowered = text.lower()
    hits = 0
    first_pos = -1
    weighted_hits = 0.0
    for tok in query_tokens:
        pos = lowered.find(tok)
        if pos >= 0:
            hits += 1
            # 英文长词与双字中文词赋予略高权重
            weighted_hits += 1.2 if len(tok) >= 3 else 1.0
            if first_pos < 0 or pos < first_pos:
                first_pos = pos
    if hits == 0:
        return 0.0, -1
    coverage = hits / max(1, len(query_tokens))
    # 融合命中覆盖率与对数命中数，值域平滑落在 (0, 1.5]
    score = 0.65 * coverage + 0.35 * min(1.0, math.log1p(weighted_hits) / math.log1p(8.0))
    return score, first_pos


def _extract_snippet(text: str, first_pos: int, max_chars: int = 200) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if len(cleaned) <= max_chars:
        return cleaned
    if first_pos < 0:
        return cleaned[:max_chars].rstrip() + "…"
    # 映射大致命中位置到规整文本窗口
    approx = min(max(0, first_pos - max_chars // 3), max(0, len(cleaned) - max_chars))
    window = cleaned[approx : approx + max_chars].strip()
    prefix = "…" if approx > 0 else ""
    suffix = "…" if approx + max_chars < len(cleaned) else ""
    return f"{prefix}{window}{suffix}"


_EMBEDDER_CACHE: dict[str, tuple[Any, Any, str]] = {}
_DEFAULT_EMBEDDING_CANDIDATES: tuple[Path, ...] = (
    Path("data/models/bge-small-zh-v1.5-onnx"),
    Path.home() / "models" / "pensieve-sglang" / "bge-small-zh-v1.5-onnx",
)


def _resolve_onnx_files(path: Path) -> tuple[Path, Path] | None:
    """从目录或文件路径解析 (model.onnx, tokenizer.json)，兼容 INT8 量化文件名。"""
    if path.is_file():
        tok = path.parent / "tokenizer.json"
        if not tok.is_file():
            tok = path.parent.parent / "tokenizer.json"
        return (path, tok) if tok.is_file() else None
    if not path.is_dir():
        return None
    tok = path / "tokenizer.json"
    if not tok.is_file():
        return None
    for name in ("model_quantized.onnx", "model.onnx", "onnx/model_quantized.onnx", "onnx/model.onnx"):
        candidate = path / name
        if candidate.is_file():
            return (candidate, tok)
    return None


class OptionalOnnxEmbedder:
    """可选本地 CPU ONNX 向量编码器；缺少依赖或权重时自动静默退化，内置同路径会话缓存。"""

    def __init__(
        self,
        *,
        model_path: str | Path | None = None,
        embedder: EmbedderFn | None = None,
        model_id: str | None = None,
    ) -> None:
        self._custom_embedder = embedder
        self._session: Any = None
        self._tokenizer: Any = None
        self._available = False
        self._model_id = (model_id or "").strip() or "none"
        if embedder is not None:
            self._available = True
            self._model_id = (model_id or "").strip() or "custom-embedder"
            return
        resolved = model_path or os.environ.get("PENSIEVE_EMBEDDING_MODEL_PATH")
        if resolved:
            pair = _resolve_onnx_files(Path(resolved))
        else:
            pair = None
            for default_dir in _DEFAULT_EMBEDDING_CANDIDATES:
                pair = _resolve_onnx_files(default_dir)
                if pair is not None:
                    break
        if pair is None:
            return
        model_file, tokenizer_file = pair
        cache_key = f"{model_file.resolve()}::{tokenizer_file.resolve()}"
        cached = _EMBEDDER_CACHE.get(cache_key)
        if cached is not None:
            self._session, self._tokenizer, self._model_id = cached
            self._available = True
            return
        try:
            import onnxruntime as ort  # type: ignore[import-not-found]
            from tokenizers import Tokenizer  # type: ignore[import-not-found]

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 2
            self._session = ort.InferenceSession(
                str(model_file),
                sess_options=opts,
                providers=["CPUExecutionProvider"],
            )
            self._tokenizer = Tokenizer.from_file(str(tokenizer_file))
            self._tokenizer.enable_truncation(max_length=256)
            self._tokenizer.enable_padding(length=None)
            self._model_id = (model_id or "").strip() or f"onnx:{model_file.parent.name}/{model_file.name}"
            self._available = True
            _EMBEDDER_CACHE[cache_key] = (self._session, self._tokenizer, self._model_id)
        except Exception:
            # 缺少 onnxruntime/tokenizers 或模型损坏时优雅回退词法检索，绝不阻断主流程
            self._session = None
            self._tokenizer = None
            self._available = False
            self._model_id = "none"

    @property
    def available(self) -> bool:
        return self._available

    @property
    def model_id(self) -> str:
        return self._model_id

    def encode(self, texts: list[str]) -> list[list[float]] | None:
        if not self._available or not texts:
            return None
        if self._custom_embedder is not None:
            try:
                vectors = self._custom_embedder(texts)
                if len(vectors) == len(texts):
                    return vectors
            except Exception:
                return None
            return None
        if self._session is None or self._tokenizer is None:
            return None
        try:
            encodings = self._tokenizer.encode_batch(texts)
            input_ids = [enc.ids for enc in encodings]
            attention_mask = [enc.attention_mask for enc in encodings]
            input_names = {inp.name for inp in self._session.get_inputs()}
            feeds: dict[str, Any] = {}
            if "input_ids" in input_names:
                feeds["input_ids"] = input_ids
            if "attention_mask" in input_names:
                feeds["attention_mask"] = attention_mask
            if "token_type_ids" in input_names:
                feeds["token_type_ids"] = [[0] * len(ids) for ids in input_ids]
            outputs = self._session.run(None, feeds)
            if not outputs:
                return None
            first = outputs[0]
            vectors: list[list[float]] = []
            for idx, item in enumerate(first):
                # 兼容 [batch, dim]（已池化）与 [batch, seq, dim]（mean pooling）
                if hasattr(item, "ndim") and item.ndim == 2:
                    mask = attention_mask[idx]
                    denom = max(1, sum(mask))
                    pooled = [
                        float(sum(item[t][d] * mask[t] for t in range(len(mask))) / denom)
                        for d in range(len(item[0]))
                    ]
                    vectors.append(pooled)
                else:
                    vectors.append([float(v) for v in item])
            return vectors
        except Exception:
            return None


class SidecarHistoryRetriever:
    """只读旁路历史检索器（SQLite 三源混合 + 可选 CPU ONNX 语义粗排）。"""

    def __init__(
        self,
        database: Any,
        *,
        embedder: EmbedderFn | None = None,
        model_path: str | Path | None = None,
    ) -> None:
        self.db = database
        self._embedder = OptionalOnnxEmbedder(model_path=model_path, embedder=embedder)

    @property
    def vector_enabled(self) -> bool:
        return self._embedder.available

    def _fetch_approved_dataset_items(
        self,
        *,
        owner_id: str,
        exclude_diary_id: str | None,
        exclude_date: str | None = None,
    ) -> list[dict[str, Any]]:
        """检索并逐条回查 SQLite 主表状态：仅放行 approved 且 memory_eligible 条目。"""
        with self.db._lock:
            rows = self.db._conn.execute(
                """
                SELECT id, logical_id, item_version, owner_id, kind, payload_json,
                       display_text, status, lineage_json, source_json, created_at, updated_at
                FROM dataset_items
                WHERE owner_id = ? AND status = 'approved'
                ORDER BY updated_at DESC
                LIMIT 300
                """,
                (owner_id,),
            ).fetchall()

        verified: list[dict[str, Any]] = []
        for row in rows:
            # 严格回查当前主键行状态，确保并发撤回/失效即时不可见
            with self.db._lock:
                live = self.db._conn.execute(
                    "SELECT status, item_version, lineage_json FROM dataset_items WHERE id = ? LIMIT 1",
                    (row["id"],),
                ).fetchone()
            if not live or live["status"] != "approved" or live["item_version"] != row["item_version"]:
                continue
            try:
                lineage = json.loads(live["lineage_json"] or "{}")
                source = json.loads(row["source_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(lineage, dict) or not lineage.get("memory_eligible"):
                continue
            if exclude_diary_id and isinstance(source, dict) and source.get("diary_id") == exclude_diary_id:
                continue
            if exclude_date and isinstance(source, dict) and source.get("diary_date") == exclude_date:
                continue
            display = (row["display_text"] or "").strip()
            if not display:
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                except (TypeError, ValueError):
                    payload = {}
                display = json.dumps(payload, ensure_ascii=False)
            if not display:
                continue
            verified.append(
                {
                    "ref_id": f"item:{row['id']}",
                    "source_type": "dataset_item",
                    "source_id": str(row["id"]),
                    "title": f"已确认{row['kind']}条目",
                    "full_text": display,
                    "created_at": str(row["updated_at"] or row["created_at"]),
                    "metadata": {
                        "kind": row["kind"],
                        "logical_id": row["logical_id"],
                        "item_version": int(row["item_version"]),
                        "source": source if isinstance(source, dict) else {},
                    },
                }
            )
        return verified

    def _fetch_historical_diary_revisions(
        self,
        *,
        owner_id: str,
        exclude_diary_id: str | None,
        exclude_date: str | None,
    ) -> list[dict[str, Any]]:
        """只读检索非当前篇、非当日、未撤回的历史日记最新定稿。"""
        where = ["d.owner_id = ?", "d.withdrawn = 0"]
        params: list[Any] = [owner_id]
        if exclude_diary_id:
            where.append("d.id <> ?")
            params.append(exclude_diary_id)
        if exclude_date:
            where.append("d.diary_date <> ?")
            params.append(exclude_date)
        sql = (
            "SELECT r.id AS revision_id, r.diary_id, r.revision_no, r.raw_text, "
            "       r.submitted_at, d.diary_date "
            "FROM diary_revisions r "
            "JOIN diaries d ON d.latest_revision_id = r.id "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY d.diary_date DESC, r.submitted_at DESC "
            "LIMIT 200"
        )
        with self.db._lock:
            rows = self.db._conn.execute(sql, params).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            raw_text = (row["raw_text"] or "").strip()
            if not raw_text:
                continue
            items.append(
                {
                    "ref_id": f"diary:{row['revision_id']}",
                    "source_type": "diary_revision",
                    "source_id": str(row["revision_id"]),
                    "title": f"{row['diary_date']} 日记定稿",
                    "full_text": raw_text,
                    "created_at": str(row["submitted_at"]),
                    "metadata": {
                        "diary_id": row["diary_id"],
                        "diary_date": row["diary_date"],
                        "revision_no": int(row["revision_no"]),
                    },
                }
            )
        return items

    def _fetch_inbox_documents(self) -> list[dict[str, Any]]:
        """只读检索未撤销批次且未被设为停用（kb_mode <> 'off'）的收集参考资料。"""
        with self.db._lock:
            rows = self.db._conn.execute(
                """
                SELECT doc.id, doc.batch_id, doc.title, doc.content,
                       doc.source_kind, doc.source_path, doc.created_at,
                       COALESCE(meta.kb_mode, 'context') AS kb_mode
                FROM inbox_documents doc
                JOIN import_batches b ON b.id = doc.batch_id
                LEFT JOIN knowledge_document_meta meta ON meta.doc_id = doc.id
                WHERE b.undone_at IS NULL
                  AND COALESCE(meta.kb_mode, 'context') <> 'off'
                ORDER BY doc.created_at DESC
                LIMIT 200
                """
            ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            content = (row["content"] or "").strip()
            if not content:
                continue
            title = (row["title"] or "").strip() or "参考资料"
            items.append(
                {
                    "ref_id": f"inbox:{row['id']}",
                    "source_type": "inbox_document",
                    "source_id": str(row["id"]),
                    "title": title,
                    "full_text": f"{title}\n{content}",
                    "created_at": str(row["created_at"]),
                    "metadata": {
                        "batch_id": row["batch_id"],
                        "source_kind": row["source_kind"],
                        "source_path": row["source_path"],
                        "kb_mode": row["kb_mode"],
                    },
                }
            )
        return items

    def retrieve(
        self,
        query: str,
        *,
        exclude_diary_id: str | None = None,
        exclude_date: str | None = None,
        owner_id: str = "pensieve",
        limit: int = 5,
    ) -> list[SidecarCandidate]:
        """对本地三源数据做混合检索，返回 Top-N 旁路候选（不写任何表）。"""
        normalized_query = (query or "").strip()
        if not normalized_query or limit <= 0:
            return []

        pool: list[dict[str, Any]] = []
        pool.extend(
            self._fetch_approved_dataset_items(
                owner_id=owner_id,
                exclude_diary_id=exclude_diary_id,
                exclude_date=exclude_date,
            )
        )
        pool.extend(
            self._fetch_historical_diary_revisions(
                owner_id=owner_id,
                exclude_diary_id=exclude_diary_id,
                exclude_date=exclude_date,
            )
        )
        pool.extend(self._fetch_inbox_documents())
        if not pool:
            return []

        query_tokens = tokenize_query(normalized_query)
        scored_pool: list[tuple[float, int, dict[str, Any]]] = []
        for entry in pool:
            lex_score, first_pos = _lexical_score(query_tokens, entry["full_text"])
            scored_pool.append((lex_score, first_pos, entry))

        # 若本地 CPU 向量可用，对最近/词法靠前的最多 48 条做向量余弦精排融合
        vector_scores: dict[str, float] = {}
        if self._embedder.available:
            scored_pool.sort(key=lambda pair: (pair[0], pair[2]["created_at"]), reverse=True)
            rerank_slice = scored_pool[:48]
            texts_to_encode = [normalized_query] + [
                item[2]["full_text"][:512] for item in rerank_slice
            ]
            vectors = self._embedder.encode(texts_to_encode)
            if vectors and len(vectors) == len(texts_to_encode):
                q_vec = vectors[0]
                for idx, (_, _, entry) in enumerate(rerank_slice):
                    sim = _cosine_similarity(q_vec, vectors[idx + 1])
                    vector_scores[entry["ref_id"]] = sim

        candidates: list[SidecarCandidate] = []
        for lex_score, first_pos, entry in scored_pool:
            vec_score = vector_scores.get(entry["ref_id"])
            if vec_score is not None:
                final_score = 0.65 * vec_score + 0.35 * min(1.0, lex_score)
                if final_score < 0.15 and lex_score <= 0.0:
                    continue
            else:
                if lex_score <= 0.0:
                    continue
                final_score = lex_score

            # 已确认个人条目给轻微权重加成（结构化高信号记忆）
            if entry["source_type"] == "dataset_item":
                final_score *= 1.08

            snippet = _extract_snippet(entry["full_text"], first_pos)
            candidates.append(
                SidecarCandidate(
                    ref_id=entry["ref_id"],
                    source_type=entry["source_type"],
                    source_id=entry["source_id"],
                    title=entry["title"],
                    snippet=snippet,
                    full_text=entry["full_text"][:1000],
                    created_at=entry["created_at"],
                    score=final_score,
                    metadata=entry["metadata"],
                )
            )

        candidates.sort(key=lambda item: (item.score, item.created_at), reverse=True)
        return candidates[:limit]
