"""节点级参考文献索引与精确字符偏移分块检索层。

核心职责：
1. 对 ``inbox_documents`` 中的参考文献按 Markdown 标题、空行段落与定长滑窗切分，
   严格保证每块的 ``content[char_start:char_end] == chunk_text``（精确 Unicode 切片）；
2. 生成紧凑结构摘要（``summary_text``）与章节大纲（``outline_json``），避免把数万字全文
   直接塞入本地 12GB/16K 小模型窗口；
3. 管理 ``thinking_node_references`` 节点文献绑定，并在向深处发散时支持沿祖先路径继承文献池，
   按当前查询召回 Top-K 原文块（支持 CPU ONNX 向量懒缓存 + 缺权重无缝回退 2-gram 词法评分）。
"""

from __future__ import annotations

import array
import json
import logging
import re
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from ..personal import now_iso
from .index import (
    OptionalOnnxEmbedder,
    cosine_similarity as _cosine_similarity,
    heading_exact_boost as _heading_exact_boost,
    lexical_score as _lexical_score,
    tokenize_query,
)

ReferenceRole = Literal["source_node", "attached_ref"]
VALID_REFERENCE_ROLES: frozenset[str] = frozenset({"source_node", "attached_ref"})

REF_CHUNK_TARGET_CHARS = 360
REF_CHUNK_OVERLAP_CHARS = 60
MAX_SUMMARY_CHARS = 320
MAX_OUTLINE_ITEMS = 24

_HEADING_LINE_RE = re.compile(r"^[ \t]*(#{1,4})\s+(.+?)\s*$")
_LINE_SPAN_RE = re.compile(r"[^\n]*(?:\n|$)")


@dataclass(frozen=True)
class ReferenceChunkMatch:
    chunk_id: str
    doc_id: str
    doc_title: str
    chunk_index: int
    heading: str
    char_start: int
    char_end: int
    chunk_text: str
    score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "doc_id": self.doc_id,
            "doc_title": self.doc_title,
            "chunk_index": self.chunk_index,
            "heading": self.heading,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "chunk_text": self.chunk_text,
            "score": round(float(self.score), 4),
        }


def _trim_span(content: str, start: int, end: int) -> tuple[int, int] | None:
    while start < end and content[start].isspace():
        start += 1
    while end > start and content[end - 1].isspace():
        end -= 1
    if start >= end:
        return None
    return start, end


def split_document_chunks_with_offsets(
    title: str,
    content: str,
    *,
    chunk_size: int = REF_CHUNK_TARGET_CHARS,
    overlap: int = REF_CHUNK_OVERLAP_CHARS,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """将文献原文切分为带精确 Unicode 字符区间的段落块，并提取目录大纲与结构摘要。

    硬不变量：返回的所有 chunk 均严格满足 ``content[c["char_start"]:c["char_end"]] == c["chunk_text"]``。
    """
    raw = content or ""
    if not raw.strip():
        return [], [], ""

    # 1. 按原始换行扫描行区间，识别 Markdown 标题并按空行切分自然段（零换行符改写，保留精确偏移）
    default_heading = (title or "").strip()[:120]
    current_heading = default_heading
    outline: list[dict[str, Any]] = []
    # (heading, para_start, para_end)
    paragraphs: list[tuple[str, int, int]] = []
    para_start: int | None = None
    para_end: int = 0

    def _flush_para() -> None:
        nonlocal para_start, para_end
        if para_start is not None:
            trimmed = _trim_span(raw, para_start, para_end)
            if trimmed is not None:
                paragraphs.append((current_heading, trimmed[0], trimmed[1]))
            para_start = None

    for match in _LINE_SPAN_RE.finditer(raw):
        line_start, line_end = match.span()
        if line_start == line_end:
            break
        line_no_nl = raw[line_start:line_end].rstrip("\r\n")
        if not line_no_nl.strip():
            _flush_para()
            continue
        heading_match = _HEADING_LINE_RE.match(line_no_nl)
        if heading_match:
            _flush_para()
            level = len(heading_match.group(1))
            heading_text = heading_match.group(2).strip()[:120]
            current_heading = heading_text or default_heading
            if len(outline) < MAX_OUTLINE_ITEMS:
                outline.append(
                    {
                        "level": level,
                        "heading": current_heading,
                        "char_start": line_start,
                    }
                )
            continue
        if para_start is None:
            para_start = line_start
        para_end = line_end
    _flush_para()

    # 若全文仅含标题行无正文段，退化为将整篇非空正文作单块
    if not paragraphs:
        trimmed = _trim_span(raw, 0, len(raw))
        if trimmed is not None:
            paragraphs.append((current_heading, trimmed[0], trimmed[1]))

    # 2. 在同章节内合并短自然段至 chunk_size，超长段落按步长滑窗切分并裁去边界空白
    chunks: list[dict[str, Any]] = []
    step = max(80, chunk_size - overlap)

    def _emit_span(heading: str, start: int, end: int) -> None:
        trimmed = _trim_span(raw, start, end)
        if trimmed is None:
            return
        s, e = trimmed
        if e - s <= chunk_size:
            chunks.append(
                {
                    "chunk_index": len(chunks),
                    "heading": heading,
                    "char_start": s,
                    "char_end": e,
                    "chunk_text": raw[s:e],
                }
            )
            return
        cursor = s
        while cursor < e:
            win_end = min(e, cursor + chunk_size)
            sub = _trim_span(raw, cursor, win_end)
            if sub is not None:
                chunks.append(
                    {
                        "chunk_index": len(chunks),
                        "heading": heading,
                        "char_start": sub[0],
                        "char_end": sub[1],
                        "chunk_text": raw[sub[0] : sub[1]],
                    }
                )
            if win_end >= e:
                break
            cursor += step

    group_heading = ""
    group_start: int | None = None
    group_end = 0
    for heading, p_start, p_end in paragraphs:
        if group_start is None:
            group_heading = heading
            group_start = p_start
            group_end = p_end
            continue
        if heading == group_heading and (p_end - group_start) <= chunk_size:
            group_end = p_end
        else:
            _emit_span(group_heading, group_start, group_end)
            group_heading = heading
            group_start = p_start
            group_end = p_end
    if group_start is not None:
        _emit_span(group_heading, group_start, group_end)

    # 3. 提炼紧凑离线结构摘要（标题清单 + 开头核心概述，总长 <= MAX_SUMMARY_CHARS）
    summary_parts: list[str] = []
    if outline:
        headings_preview = " / ".join(item["heading"] for item in outline[:6])
        summary_parts.append(f"章节：{headings_preview}")
    if chunks:
        lead = re.sub(r"\s+", " ", chunks[0]["chunk_text"]).strip()
        summary_parts.append(lead[:220])
    summary = "；".join(part for part in summary_parts if part)
    if len(summary) > MAX_SUMMARY_CHARS:
        summary = summary[: MAX_SUMMARY_CHARS - 1].rstrip() + "…"
    return chunks, outline, summary


def index_reference_document(db: Any, doc_id: str, *, force: bool = False) -> dict[str, Any]:
    """为指定 ``inbox_documents`` 生成或刷新偏移分块、目录大纲与结构摘要。"""
    with db._lock:
        doc_row = db._conn.execute(
            """
            SELECT doc.id, doc.title, doc.content, doc.source_kind, doc.source_path, doc.created_at,
                   meta.kb_mode, meta.summary_text, meta.outline_json
            FROM inbox_documents doc
            JOIN import_batches b ON b.id = doc.batch_id
            LEFT JOIN knowledge_document_meta meta ON meta.doc_id = doc.id
            WHERE doc.id = ? AND b.undone_at IS NULL
            LIMIT 1
            """,
            (doc_id,),
        ).fetchone()
    if doc_row is None:
        raise LookupError("目标参考文献不存在或所属导入批次已撤销")

    with db._lock:
        existing_count = db._conn.execute(
            "SELECT count(*) FROM knowledge_document_chunks WHERE doc_id = ?",
            (doc_id,),
        ).fetchone()[0]

    title = str(doc_row["title"] or "").strip() or "未命名文献"
    content = str(doc_row["content"] or "")
    existing_summary = str(doc_row["summary_text"] or "")
    existing_outline_raw = str(doc_row["outline_json"] or "[]")

    if existing_count > 0 and not force:
        try:
            outline = json.loads(existing_outline_raw)
            if not isinstance(outline, list):
                outline = []
        except (TypeError, ValueError):
            outline = []
        return {
            "doc_id": doc_id,
            "title": title,
            "chars": len(content),
            "chunk_count": int(existing_count),
            "summary_text": existing_summary,
            "outline": outline,
            "kb_mode": str(doc_row["kb_mode"] or "context"),
        }

    chunks, outline, summary = split_document_chunks_with_offsets(title, content)
    now = now_iso()
    outline_json = json.dumps(outline, ensure_ascii=False)
    kb_mode = str(doc_row["kb_mode"] or "context")

    with db.transaction():
        db._conn.execute(
            """
            INSERT INTO knowledge_document_meta(doc_id, kb_mode, summary_text, outline_json, updated_at)
            VALUES (?,?,?,?,?)
            ON CONFLICT(doc_id) DO UPDATE SET
                summary_text = excluded.summary_text,
                outline_json = excluded.outline_json,
                updated_at = excluded.updated_at
            """,
            (doc_id, kb_mode, summary, outline_json, now),
        )
        db._conn.execute("DELETE FROM knowledge_document_chunks WHERE doc_id = ?", (doc_id,))
        for chunk in chunks:
            chunk_id = f"chk-{doc_id[:16]}-{chunk['chunk_index']}"
            db._conn.execute(
                """
                INSERT INTO knowledge_document_chunks(
                    chunk_id, doc_id, chunk_index, heading,
                    char_start, char_end, chunk_text, created_at
                ) VALUES (?,?,?,?,?,?,?,?)
                """,
                (
                    chunk_id,
                    doc_id,
                    int(chunk["chunk_index"]),
                    str(chunk["heading"]),
                    int(chunk["char_start"]),
                    int(chunk["char_end"]),
                    str(chunk["chunk_text"]),
                    now,
                ),
            )
    return {
        "doc_id": doc_id,
        "title": title,
        "chars": len(content),
        "chunk_count": len(chunks),
        "summary_text": summary,
        "outline": outline,
        "kb_mode": kb_mode,
    }


def attach_reference_to_node(
    db: Any,
    *,
    diary_id: str,
    node_id: str,
    doc_id: str,
    role: ReferenceRole = "source_node",
    anchor_quote: str | None = None,
    anchor_start: int | None = None,
    anchor_end: int | None = None,
) -> dict[str, Any]:
    """将文献绑定到指定节点（自动索引分块并校验可选划词切片）。"""
    clean_diary = (diary_id or "").strip()
    clean_node = (node_id or "").strip()
    if not clean_diary or not clean_node:
        raise ValueError("diary_id 与 node_id 不能为空")
    if role not in VALID_REFERENCE_ROLES:
        raise ValueError(f"不支持的文献绑定角色：{role!r}")

    indexed = index_reference_document(db, doc_id)
    with db._lock:
        doc_row = db._conn.execute(
            "SELECT content FROM inbox_documents WHERE id = ? LIMIT 1",
            (doc_id,),
        ).fetchone()
    if doc_row is None:
        raise LookupError("目标参考文献不存在")
    content = str(doc_row["content"] or "")

    resolved_quote: str | None = None
    resolved_start: int | None = None
    resolved_end: int | None = None
    if anchor_quote is not None and anchor_quote.strip():
        resolved_quote = anchor_quote.strip()[:600]
    if anchor_start is not None or anchor_end is not None:
        if (
            type(anchor_start) is not int
            or type(anchor_end) is not int
            or not (0 <= anchor_start < anchor_end <= len(content))
        ):
            raise ValueError("文献划词切片偏移越界")
        resolved_start = anchor_start
        resolved_end = anchor_end
        if not resolved_quote:
            resolved_quote = content[anchor_start:anchor_end][:600]
    elif resolved_quote:
        pos = content.find(resolved_quote)
        if pos >= 0:
            resolved_start = pos
            resolved_end = pos + len(resolved_quote)

    now = now_iso()
    bind_id = f"ref-{uuid.uuid4().hex[:12]}"
    with db.transaction():
        # 同一节点重复挂同一篇文献且无新划词锚点时直接复用原绑定，避免产生冗余记录
        existing = db._conn.execute(
            """
            SELECT * FROM thinking_node_references
            WHERE diary_id = ? AND node_id = ? AND doc_id = ? AND role = ?
              AND COALESCE(anchor_start, -1) = COALESCE(?, -1)
              AND COALESCE(anchor_end, -1) = COALESCE(?, -1)
            LIMIT 1
            """,
            (clean_diary, clean_node, doc_id, role, resolved_start, resolved_end),
        ).fetchone()
        if existing is not None:
            bind_row = dict(existing)
        else:
            db._conn.execute(
                """
                INSERT INTO thinking_node_references(
                    bind_id, diary_id, node_id, doc_id, role,
                    anchor_quote, anchor_start, anchor_end, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?)
                """,
                (
                    bind_id,
                    clean_diary,
                    clean_node,
                    doc_id,
                    role,
                    resolved_quote,
                    resolved_start,
                    resolved_end,
                    now,
                ),
            )
            bind_row = {
                "bind_id": bind_id,
                "diary_id": clean_diary,
                "node_id": clean_node,
                "doc_id": doc_id,
                "role": role,
                "anchor_quote": resolved_quote,
                "anchor_start": resolved_start,
                "anchor_end": resolved_end,
                "created_at": now,
            }

    return {
        **bind_row,
        "title": indexed["title"],
        "summary_text": indexed["summary_text"],
        "chunk_count": indexed["chunk_count"],
        "chars": indexed["chars"],
        "outline": indexed["outline"],
    }


def list_node_references(
    db: Any,
    diary_id: str,
    *,
    node_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """查询指定日记（或指定节点集合）挂载的参考文献列表。"""
    params: list[Any] = [diary_id]
    where = ["r.diary_id = ?", "b.undone_at IS NULL"]
    if node_ids:
        clean_ids = [nid for nid in node_ids if nid]
        if not clean_ids:
            return []
        placeholders = ",".join("?" for _ in clean_ids)
        where.append(f"r.node_id IN ({placeholders})")
        params.extend(clean_ids)
    sql = (
        "SELECT r.bind_id, r.diary_id, r.node_id, r.doc_id, r.role, "
        "       r.anchor_quote, r.anchor_start, r.anchor_end, r.created_at, "
        "       doc.title, length(doc.content) AS chars, "
        "       COALESCE(meta.summary_text, '') AS summary_text, "
        "       COALESCE(meta.outline_json, '[]') AS outline_json, "
        "       (SELECT count(*) FROM knowledge_document_chunks c WHERE c.doc_id = r.doc_id) AS chunk_count "
        "FROM thinking_node_references r "
        "JOIN inbox_documents doc ON doc.id = r.doc_id "
        "JOIN import_batches b ON b.id = doc.batch_id "
        f"LEFT JOIN knowledge_document_meta meta ON meta.doc_id = r.doc_id "
        f"WHERE {' AND '.join(where)} "
        "ORDER BY r.created_at ASC, r.rowid ASC"
    )
    with db._lock:
        rows = db._conn.execute(sql, params).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        try:
            outline = json.loads(row["outline_json"] or "[]")
            if not isinstance(outline, list):
                outline = []
        except (TypeError, ValueError):
            outline = []
        result.append(
            {
                "bind_id": str(row["bind_id"]),
                "diary_id": str(row["diary_id"]),
                "node_id": str(row["node_id"]),
                "doc_id": str(row["doc_id"]),
                "role": str(row["role"]),
                "anchor_quote": row["anchor_quote"],
                "anchor_start": row["anchor_start"],
                "anchor_end": row["anchor_end"],
                "created_at": str(row["created_at"]),
                "title": str(row["title"] or "未命名文献"),
                "chars": int(row["chars"] or 0),
                "summary_text": str(row["summary_text"] or ""),
                "outline": outline,
                "chunk_count": int(row["chunk_count"] or 0),
            }
        )
    return result


def get_reference_document_detail(db: Any, doc_id: str) -> dict[str, Any]:
    """返回参考文献全文、摘要、章节目录与偏移分块列表（供侧边文献阅读器高亮使用）。"""
    indexed = index_reference_document(db, doc_id)
    with db._lock:
        doc_row = db._conn.execute(
            """
            SELECT doc.id, doc.title, doc.content, doc.source_kind, doc.source_path, doc.created_at
            FROM inbox_documents doc
            JOIN import_batches b ON b.id = doc.batch_id
            WHERE doc.id = ? AND b.undone_at IS NULL
            LIMIT 1
            """,
            (doc_id,),
        ).fetchone()
        chunk_rows = db._conn.execute(
            """
            SELECT chunk_id, chunk_index, heading, char_start, char_end, chunk_text
            FROM knowledge_document_chunks
            WHERE doc_id = ?
            ORDER BY chunk_index ASC
            """,
            (doc_id,),
        ).fetchall()
    if doc_row is None:
        raise LookupError("目标参考文献不存在或所属批次已撤销")
    return {
        "doc_id": str(doc_row["id"]),
        "title": str(doc_row["title"] or "未命名文献"),
        "content": str(doc_row["content"] or ""),
        "source_kind": str(doc_row["source_kind"]),
        "source_path": doc_row["source_path"],
        "created_at": str(doc_row["created_at"]),
        "chars": indexed["chars"],
        "summary_text": indexed["summary_text"],
        "outline": indexed["outline"],
        "chunks": [
            {
                "chunk_id": str(r["chunk_id"]),
                "chunk_index": int(r["chunk_index"]),
                "heading": str(r["heading"] or ""),
                "char_start": int(r["char_start"]),
                "char_end": int(r["char_end"]),
                "chunk_text": str(r["chunk_text"]),
            }
            for r in chunk_rows
        ],
    }


def _pack_vector(vec: list[float]) -> bytes:
    buf = array.array("f", (float(v) for v in vec))
    return buf.tobytes()


def _unpack_vector(blob: bytes, expected_dim: int) -> list[float]:
    buf = array.array("f")
    buf.frombytes(blob)
    if len(buf) != expected_dim:
        return []
    return list(buf)


def _load_or_compute_chunk_vectors(
    db: Any,
    chunks: list[dict[str, Any]],
    embedder: OptionalOnnxEmbedder,
) -> dict[str, list[float]]:
    """优先命中 ``knowledge_chunk_embeddings`` 缓存，未命中部分批量编码并回写缓存。"""
    if not embedder.available or not chunks:
        return {}
    model_id = embedder.model_id
    chunk_ids = [str(c["chunk_id"]) for c in chunks]
    placeholders = ",".join("?" for _ in chunk_ids)
    vectors: dict[str, list[float]] = {}
    with db._lock:
        rows = db._conn.execute(
            f"""
            SELECT chunk_id, dim, vector_blob
            FROM knowledge_chunk_embeddings
            WHERE model_id = ? AND chunk_id IN ({placeholders})
            """,
            (model_id, *chunk_ids),
        ).fetchall()
    for row in rows:
        vec = _unpack_vector(bytes(row["vector_blob"]), int(row["dim"]))
        if vec:
            vectors[str(row["chunk_id"])] = vec

    missing = [c for c in chunks if str(c["chunk_id"]) not in vectors]
    if not missing:
        return vectors

    texts = [f"{c['doc_title']} {c['heading']} {c['chunk_text'][:260]}" for c in missing]
    encoded = embedder.encode(texts)
    if not encoded or len(encoded) != len(missing):
        return vectors

    now = now_iso()
    to_cache: list[tuple[str, str, int, bytes, str]] = []
    for chunk, vec in zip(missing, encoded):
        if not vec:
            continue
        cid = str(chunk["chunk_id"])
        vectors[cid] = vec
        to_cache.append((cid, model_id, len(vec), _pack_vector(vec), now))
    if to_cache:
        try:
            with db.transaction():
                db._conn.executemany(
                    """
                    INSERT INTO knowledge_chunk_embeddings(chunk_id, model_id, dim, vector_blob, updated_at)
                    VALUES (?,?,?,?,?)
                    ON CONFLICT(chunk_id, model_id) DO UPDATE SET
                        dim = excluded.dim,
                        vector_blob = excluded.vector_blob,
                        updated_at = excluded.updated_at
                    """,
                    to_cache,
                )
        except Exception as exc:
            # 向量缓存属于运行时派生加速层，写入失败记录匿名诊断但不阻断主检索
            logging.getLogger(__name__).debug(
                "chunk_embeddings_cache_write_degraded error=%s", type(exc).__name__
            )
    return vectors


def retrieve_reference_chunks(
    db: Any,
    doc_ids: list[str],
    query: str,
    *,
    limit: int = 5,
    embedder: OptionalOnnxEmbedder | None = None,
) -> list[ReferenceChunkMatch]:
    """在指定参考文献集合内检索与发散方向最相关的 Top-K 原文段落块。"""
    unique_doc_ids: list[str] = []
    seen_docs: set[str] = set()
    for doc_id in doc_ids:
        clean = (doc_id or "").strip()
        if clean and clean not in seen_docs:
            seen_docs.add(clean)
            unique_doc_ids.append(clean)
    if not unique_doc_ids:
        return []

    # 确保所有目标文献均已完成偏移分块索引
    for doc_id in unique_doc_ids:
        try:
            index_reference_document(db, doc_id)
        except LookupError:
            continue

    placeholders = ",".join("?" for _ in unique_doc_ids)
    with db._lock:
        rows = db._conn.execute(
            f"""
            SELECT c.chunk_id, c.doc_id, c.chunk_index, c.heading,
                   c.char_start, c.char_end, c.chunk_text, doc.title AS doc_title
            FROM knowledge_document_chunks c
            JOIN inbox_documents doc ON doc.id = c.doc_id
            JOIN import_batches b ON b.id = doc.batch_id
            WHERE c.doc_id IN ({placeholders}) AND b.undone_at IS NULL
            ORDER BY c.doc_id ASC, c.chunk_index ASC
            """,
            unique_doc_ids,
        ).fetchall()
    if not rows:
        return []

    chunks = [dict(r) for r in rows]
    clean_query = (query or "").strip()
    query_tokens = tokenize_query(clean_query)
    query_lower = clean_query.lower()

    active_embedder = embedder if embedder is not None else OptionalOnnxEmbedder()
    query_vec: list[float] | None = None
    chunk_vectors: dict[str, list[float]] = {}
    if clean_query and active_embedder.available:
        encoded_q = active_embedder.encode([clean_query[:260]])
        if encoded_q and encoded_q[0]:
            query_vec = encoded_q[0]
            chunk_vectors = _load_or_compute_chunk_vectors(db, chunks, active_embedder)

    scored: list[ReferenceChunkMatch] = []
    for chunk in chunks:
        doc_title = str(chunk["doc_title"] or "未命名文献")
        heading = str(chunk["heading"] or "")
        body = str(chunk["chunk_text"] or "")
        searchable = f"{doc_title}\n{heading}\n{body}"
        if query_tokens:
            lex, _ = _lexical_score(query_tokens, searchable)
            boost = _heading_exact_boost(query_lower, doc_title, heading)
            lex_total = min(1.5, lex + boost)
        else:
            # 无明确查询词（例如刚挂文献直接点击「拆解核心论点」）时优先取开头与各章首块
            lex_total = max(0.2, 0.8 - int(chunk["chunk_index"]) * 0.05)

        vec = chunk_vectors.get(str(chunk["chunk_id"]))
        if query_vec is not None and vec:
            sim = _cosine_similarity(query_vec, vec)
            total = 0.62 * sim + 0.38 * min(1.0, lex_total)
        else:
            total = lex_total

        scored.append(
            ReferenceChunkMatch(
                chunk_id=str(chunk["chunk_id"]),
                doc_id=str(chunk["doc_id"]),
                doc_title=doc_title,
                chunk_index=int(chunk["chunk_index"]),
                heading=heading,
                char_start=int(chunk["char_start"]),
                char_end=int(chunk["char_end"]),
                chunk_text=body,
                score=total,
            )
        )

    scored.sort(key=lambda item: (-item.score, item.chunk_index))
    # 若多篇文献并存，先保证每篇至少有机会入选最高分 1 块，避免单篇长文献垄断全部名额
    if len(unique_doc_ids) > 1 and limit >= 2:
        picked: list[ReferenceChunkMatch] = []
        picked_ids: set[str] = set()
        for doc_id in unique_doc_ids:
            best_for_doc = next((m for m in scored if m.doc_id == doc_id), None)
            if best_for_doc is not None and best_for_doc.chunk_id not in picked_ids:
                picked.append(best_for_doc)
                picked_ids.add(best_for_doc.chunk_id)
                if len(picked) >= limit:
                    break
        for item in scored:
            if len(picked) >= limit:
                break
            if item.chunk_id not in picked_ids:
                picked.append(item)
                picked_ids.add(item.chunk_id)
        picked.sort(key=lambda item: (-item.score, item.chunk_index))
        return picked[:limit]

    return scored[:limit]


def load_board_reference_lookup(
    db: Any,
    board_id: str,
    extra_doc_ids: set[str],
) -> tuple[dict[str, str], dict[str, list[tuple[int, int, str]]]]:
    """批量加载画板已挂载文献与指定 doc_id 的原文及偏移分块表，供 Agent 推卡对齐原文切片。"""
    doc_ids = {d for d in extra_doc_ids if d}
    with db._lock:
        bound_rows = db._conn.execute(
            "SELECT DISTINCT doc_id FROM thinking_node_references WHERE diary_id = ?",
            (board_id,),
        ).fetchall()
        for r in bound_rows:
            if r["doc_id"]:
                doc_ids.add(str(r["doc_id"]))
        if not doc_ids:
            return {}, {}
        ordered_ids = sorted(doc_ids)
        placeholders = ",".join("?" for _ in ordered_ids)
        doc_rows = db._conn.execute(
            f"""
            SELECT doc.id, doc.content
            FROM inbox_documents doc
            JOIN import_batches b ON b.id = doc.batch_id
            WHERE doc.id IN ({placeholders}) AND b.undone_at IS NULL
            """,
            ordered_ids,
        ).fetchall()
        valid_ids = [str(r["id"]) for r in doc_rows]
        if not valid_ids:
            return {}, {}
        c_placeholders = ",".join("?" for _ in valid_ids)
        chunk_rows = db._conn.execute(
            f"""
            SELECT doc_id, chunk_id, char_start, char_end
            FROM knowledge_document_chunks
            WHERE doc_id IN ({c_placeholders})
            ORDER BY chunk_index ASC
            """,
            valid_ids,
        ).fetchall()
    contents = {str(r["id"]): str(r["content"] or "") for r in doc_rows}
    chunks_by_doc: dict[str, list[tuple[int, int, str]]] = {}
    for cr in chunk_rows:
        chunks_by_doc.setdefault(str(cr["doc_id"]), []).append(
            (int(cr["char_start"]), int(cr["char_end"]), str(cr["chunk_id"]))
        )
    return contents, chunks_by_doc
