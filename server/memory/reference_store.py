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
import math
import re
import threading
import uuid
from bisect import bisect_right
from collections import OrderedDict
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
_HEADING_BOOST_SPLIT_RE = re.compile(r"[\s,，、；;：:（）()【】\[\]/]+")
_INV_LOG1P_8 = 1.0 / math.log1p(8.0)
_MAX_DOC_TOKEN_MEMO = 512


@dataclass
class _CachedDocChunkIndex:
    entries: tuple[
        tuple[str, str, str, int, str, int, int, str, str, tuple[tuple[str, float], ...]],
        ...,
    ]
    joined_lower: str
    end_offsets: tuple[int, ...]
    boost_postings: dict[str, tuple[tuple[str, float, tuple[int, ...]], ...]]
    token_memo: dict[str, tuple[int, ...]]


_REF_CHUNK_CACHE_LOCK = threading.Lock()
_REF_CHUNK_CACHE_MAX_DOCS = 256
# Key: (doc_id, content_hash) -> _CachedDocChunkIndex
_REF_DOC_CHUNK_INDEX_CACHE: OrderedDict[tuple[str, str], _CachedDocChunkIndex] = OrderedDict()
_ONNX_PROBE_MEMO: dict[str, Any] = {"env_val": None, "expires_at": 0.0, "ok": False}


def _build_cached_doc_chunk_index(dtitle: str, rows: list[Any], did: str) -> _CachedDocChunkIndex:
    """为单篇文献构建 C 级连续块缓冲区、二分偏移表与章节加成倒排表（零冷启动逐字切分损耗）。"""
    built: list[tuple[str, str, str, int, str, int, int, str, str, tuple[tuple[str, float], ...]]] = []
    searchables: list[str] = []
    end_offsets: list[int] = []
    running_offset = 0
    raw_boost_postings: dict[tuple[str, float], list[int]] = {}
    heading_boost_memo: dict[str, tuple[tuple[str, float], ...]] = {}

    for local_idx, r in enumerate(rows):
        heading = str(r["heading"] or "")
        body = str(r["chunk_text"] or "")
        searchable_lower = f"{dtitle}\n{heading}\n{body}".lower()
        searchables.append(searchable_lower)
        running_offset += len(searchable_lower) + 1
        end_offsets.append(running_offset)

        boost_terms = heading_boost_memo.get(heading)
        if boost_terms is None:
            boost_terms = _extract_heading_boost_terms(dtitle, heading)
            heading_boost_memo[heading] = boost_terms

        built.append(
            (
                str(r["chunk_id"]),
                did,
                dtitle,
                int(r["chunk_index"]),
                heading,
                int(r["char_start"]),
                int(r["char_end"]),
                body,
                searchable_lower,
                boost_terms,
            )
        )

        for term, tw in boost_terms:
            bkey = (term, tw)
            bbucket = raw_boost_postings.get(bkey)
            if bbucket is None:
                raw_boost_postings[bkey] = [local_idx]
            else:
                bbucket.append(local_idx)

    grouped_boost: dict[str, list[tuple[str, float, tuple[int, ...]]]] = {}
    for (term, tw), idxs in raw_boost_postings.items():
        prefix = term[:2]
        gb = grouped_boost.get(prefix)
        entry = (term, tw, tuple(idxs))
        if gb is None:
            grouped_boost[prefix] = [entry]
        else:
            gb.append(entry)

    return _CachedDocChunkIndex(
        entries=tuple(built),
        joined_lower="\x00".join(searchables),
        end_offsets=tuple(end_offsets),
        boost_postings={k: tuple(v) for k, v in grouped_boost.items()},
        token_memo={},
    )


def _lookup_doc_token_postings(doc_idx: _CachedDocChunkIndex, tok: str) -> tuple[int, ...]:
    """利用 C fastsearch + 二分跨块跳转定位命中块下标，并懒缓存高频查询词项。"""
    memo = doc_idx.token_memo
    hit = memo.get(tok)
    if hit is not None:
        return hit
    joined = doc_idx.joined_lower
    offsets = doc_idx.end_offsets
    find = joined.find
    matched: list[int] = []
    cursor = 0
    while True:
        pos = find(tok, cursor)
        if pos < 0:
            break
        idx = bisect_right(offsets, pos)
        matched.append(idx)
        cursor = offsets[idx]
    res = tuple(matched)
    if len(memo) < _MAX_DOC_TOKEN_MEMO:
        memo[tok] = res
    return res


def _extract_heading_boost_terms(doc_title: str, heading: str) -> tuple[tuple[str, float], ...]:
    """预提取标题与章节名核心词项及精确匹配加成权重，消除每次检索的正则切分开销。"""
    best_by_term: dict[str, float] = {}
    for src in (doc_title, heading):
        for raw_term in _HEADING_BOOST_SPLIT_RE.split((src or "").lower()):
            term = raw_term.strip()
            if len(term) >= 2:
                w = 0.35 if len(term) >= 3 else 0.22
                if w > best_by_term.get(term, 0.0):
                    best_by_term[term] = w
    return tuple(best_by_term.items())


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


def _read_ctx(db: Any) -> Any:
    return db.read_snapshot() if hasattr(db, "read_snapshot") else db._lock


def index_reference_document(db: Any, doc_id: str, *, force: bool = False) -> dict[str, Any]:
    """为指定 ``inbox_documents`` 生成或刷新偏移分块、目录大纲与结构摘要（已索引时走标量快路径，零 content 溢出页读取）。"""
    if not force:
        with _read_ctx(db):
            fast_row = db._conn.execute(
                """
                SELECT doc.id,
                       doc.title,
                       length(doc.content) AS chars,
                       meta.kb_mode,
                       meta.summary_text,
                       meta.outline_json,
                       (SELECT count(*) FROM knowledge_document_chunks c WHERE c.doc_id = doc.id) AS existing_count
                FROM inbox_documents doc
                JOIN import_batches b ON b.id = doc.batch_id
                LEFT JOIN knowledge_document_meta meta ON meta.doc_id = doc.id
                WHERE doc.id = ? AND b.undone_at IS NULL
                LIMIT 1
                """,
                (doc_id,),
            ).fetchone()
        if fast_row is None:
            raise LookupError("目标参考文献不存在或所属导入批次已撤销")
        existing_count = int(fast_row["existing_count"] or 0)
        if existing_count > 0:
            title = str(fast_row["title"] or "").strip() or "未命名文献"
            existing_summary = str(fast_row["summary_text"] or "")
            existing_outline_raw = str(fast_row["outline_json"] or "[]")
            try:
                outline = json.loads(existing_outline_raw)
                if not isinstance(outline, list):
                    outline = []
            except (TypeError, ValueError):
                outline = []
            return {
                "doc_id": doc_id,
                "title": title,
                "chars": int(fast_row["chars"] or 0),
                "chunk_count": existing_count,
                "summary_text": existing_summary,
                "outline": outline,
                "kb_mode": str(fast_row["kb_mode"] or "context"),
            }

    with _read_ctx(db):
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

    title = str(doc_row["title"] or "").strip() or "未命名文献"
    content = str(doc_row["content"] or "")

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
    with _REF_CHUNK_CACHE_LOCK:
        for k in [ck for ck in _REF_DOC_CHUNK_INDEX_CACHE if ck[0] == doc_id]:
            _REF_DOC_CHUNK_INDEX_CACHE.pop(k, None)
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


def list_export_reference_citations(
    db: Any,
    diary_id: str,
) -> list[dict[str, Any]]:
    """单次只读快照读取画板/日记挂载的轻量参考文献引用元数据（跳过 doc.content 溢出页与分块统计）。"""
    clean_id = (diary_id or "").strip()
    if not clean_id:
        return []
    with db.read_snapshot():
        rows = db._conn.execute(
            """
            SELECT r.node_id,
                   r.doc_id,
                   r.role,
                   r.anchor_quote,
                   r.anchor_start,
                   r.anchor_end,
                   doc.title,
                   doc.source_path,
                   COALESCE(meta.kb_mode, 'context') AS kb_mode
            FROM thinking_node_references r
            JOIN inbox_documents doc ON doc.id = r.doc_id
            JOIN import_batches b ON b.id = doc.batch_id
            LEFT JOIN knowledge_document_meta meta ON meta.doc_id = r.doc_id
            WHERE r.diary_id = ? AND b.undone_at IS NULL
            ORDER BY r.created_at ASC, r.rowid ASC
            """,
            (clean_id,),
        ).fetchall()
    return [
        {
            "node_id": str(r["node_id"] or ""),
            "doc_id": str(r["doc_id"] or ""),
            "role": str(r["role"] or "attached_ref"),
            "anchor_quote": r["anchor_quote"],
            "anchor_start": r["anchor_start"],
            "anchor_end": r["anchor_end"],
            "title": str(r["title"] or "未命名文献"),
            "source_path": r["source_path"],
            "kb_mode": str(r["kb_mode"] or "context"),
        }
        for r in rows
    ]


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
    """在指定参考文献集合内检索与发散/提问方向最相关的 Top-K 原文段落块（单次标量水位 + 不可变分块内存索引快路径）。"""
    unique_doc_ids: list[str] = []
    seen_docs: set[str] = set()
    for doc_id in doc_ids:
        clean = (doc_id or "").strip()
        if clean and clean not in seen_docs:
            seen_docs.add(clean)
            unique_doc_ids.append(clean)
    if not unique_doc_ids:
        return []

    placeholders = ",".join("?" for _ in unique_doc_ids)
    with _read_ctx(db):
        meta_rows = db._conn.execute(
            f"""
            SELECT doc.id AS doc_id,
                   doc.title AS doc_title,
                   doc.content_hash AS content_hash,
                   EXISTS(
                       SELECT 1 FROM knowledge_document_chunks c WHERE c.doc_id = doc.id LIMIT 1
                   ) AS has_chunks
            FROM inbox_documents doc
            JOIN import_batches b ON b.id = doc.batch_id
            WHERE doc.id IN ({placeholders}) AND b.undone_at IS NULL
            """,
            unique_doc_ids,
        ).fetchall()
    if not meta_rows:
        return []

    meta_by_doc: dict[str, tuple[str, str, bool]] = {
        str(r["doc_id"]): (
            str(r["doc_title"] or "未命名文献"),
            str(r["content_hash"] or ""),
            bool(r["has_chunks"]),
        )
        for r in meta_rows
    }

    # 仅对尚未切分分块的新文献按需建立偏移索引（已索引文献零 doc.content 溢出页读取、零分块计数扫描）
    for doc_id in list(unique_doc_ids):
        info = meta_by_doc.get(doc_id)
        if info is not None and not info[2]:
            try:
                indexed = index_reference_document(db, doc_id)
                meta_by_doc[doc_id] = (info[0], info[1], int(indexed["chunk_count"]) > 0)
            except LookupError:
                meta_by_doc.pop(doc_id, None)

    active_doc_ids = [d for d in unique_doc_ids if d in meta_by_doc and meta_by_doc[d][2]]
    if not active_doc_ids:
        return []

    cached_by_doc: dict[str, _CachedDocChunkIndex] = {}
    missing_doc_ids: list[str] = []
    with _REF_CHUNK_CACHE_LOCK:
        for doc_id in active_doc_ids:
            _, chash, _ = meta_by_doc[doc_id]
            ckey = (doc_id, chash)
            hit = _REF_DOC_CHUNK_INDEX_CACHE.get(ckey)
            if hit is not None:
                _REF_DOC_CHUNK_INDEX_CACHE.move_to_end(ckey)
                cached_by_doc[doc_id] = hit
            else:
                missing_doc_ids.append(doc_id)

    if missing_doc_ids:
        miss_ph = ",".join("?" for _ in missing_doc_ids)
        with _read_ctx(db):
            chunk_rows = db._conn.execute(
                f"""
                SELECT chunk_id, doc_id, chunk_index, heading, char_start, char_end, chunk_text
                FROM knowledge_document_chunks
                WHERE doc_id IN ({miss_ph})
                ORDER BY doc_id ASC, chunk_index ASC
                """,
                missing_doc_ids,
            ).fetchall()
        grouped_raw: dict[str, list[Any]] = {d: [] for d in missing_doc_ids}
        for r in chunk_rows:
            did = str(r["doc_id"])
            if did in grouped_raw:
                grouped_raw[did].append(r)

        built_indices: dict[str, _CachedDocChunkIndex] = {}
        for did in missing_doc_ids:
            dtitle, _, _ = meta_by_doc[did]
            built_indices[did] = _build_cached_doc_chunk_index(dtitle, grouped_raw.get(did, []), did)

        with _REF_CHUNK_CACHE_LOCK:
            for did in missing_doc_ids:
                _, chash, _ = meta_by_doc[did]
                doc_idx = built_indices[did]
                cached_by_doc[did] = doc_idx
                if doc_idx.entries:
                    ckey = (did, chash)
                    _REF_DOC_CHUNK_INDEX_CACHE[ckey] = doc_idx
                    _REF_DOC_CHUNK_INDEX_CACHE.move_to_end(ckey)
                    while len(_REF_DOC_CHUNK_INDEX_CACHE) > _REF_CHUNK_CACHE_MAX_DOCS:
                        _REF_DOC_CHUNK_INDEX_CACHE.popitem(last=False)

    ordered_doc_ids = sorted(active_doc_ids)
    has_any_entries = any(bool(cached_by_doc.get(did) and cached_by_doc[did].entries) for did in ordered_doc_ids)
    if not has_any_entries:
        return []

    clean_query = (query or "").strip()
    query_tokens = tokenize_query(clean_query)
    token_weights = tuple((tok, 1.2 if len(tok) >= 3 else 1.0) for tok in query_tokens)
    inv_q_len = 1.0 / max(1, len(token_weights))
    query_lower = clean_query.lower()

    active_embedder = embedder
    if active_embedder is None and clean_query:
        import os as _os
        import time as _time

        env_val = _os.environ.get("PENSIEVE_EMBEDDING_MODEL_PATH") or ""
        now_m = _time.monotonic()
        if _ONNX_PROBE_MEMO["env_val"] == env_val and now_m < float(_ONNX_PROBE_MEMO["expires_at"]):
            onnx_ok = bool(_ONNX_PROBE_MEMO["ok"])
        else:
            from .index.embedder import probe_onnx_embedding_availability

            onnx_ok, _ = probe_onnx_embedding_availability()
            _ONNX_PROBE_MEMO.update({"env_val": env_val, "expires_at": now_m + 15.0, "ok": onnx_ok})
        if onnx_ok:
            active_embedder = OptionalOnnxEmbedder()

    query_vec: list[float] | None = None
    chunk_vectors: dict[str, list[float]] = {}
    if clean_query and active_embedder is not None and active_embedder.available:
        encoded_q = active_embedder.encode([clean_query[:260]])
        if encoded_q and encoded_q[0]:
            query_vec = encoded_q[0]
            all_entries = [
                entry
                for did in ordered_doc_ids
                for entry in (cached_by_doc[did].entries if did in cached_by_doc else ())
            ]
            chunk_dicts_for_vec = [
                {
                    "chunk_id": e[0],
                    "doc_title": e[2],
                    "heading": e[4],
                    "chunk_text": e[7],
                }
                for e in all_entries
            ]
            chunk_vectors = _load_or_compute_chunk_vectors(db, chunk_dicts_for_vec, active_embedder)

    scored: list[ReferenceChunkMatch] = []
    if token_weights and query_vec is None:
        query_2grams = (
            {query_lower[i : i + 2] for i in range(len(query_lower) - 1)}
            if len(query_lower) >= 2
            else set()
        )
        num_active_docs = len(active_doc_ids)
        for did in ordered_doc_ids:
            doc_idx = cached_by_doc.get(did)
            if doc_idx is None or not doc_idx.entries:
                continue
            entries = doc_idx.entries
            num_chunks = len(entries)
            bpost = doc_idx.boost_postings

            matched_tokens: list[tuple[tuple[int, ...] | None, float]] = []
            special_set: set[int] = set()
            uniform_hits = 0
            uniform_weight = 0.0

            for tok, weight in token_weights:
                cand = _lookup_doc_token_postings(doc_idx, tok)
                c_len = len(cand)
                if c_len == 0:
                    continue
                if c_len == num_chunks:
                    matched_tokens.append((None, weight))
                    uniform_hits += 1
                    uniform_weight += weight
                else:
                    matched_tokens.append((cand, weight))
                    special_set.update(cand)

            boost_by_idx: dict[int, float] = {}
            for bg in query_2grams:
                b_entries = bpost.get(bg)
                if b_entries:
                    for term, tw, idxs in b_entries:
                        if term in query_lower:
                            if len(idxs) == num_chunks and not boost_by_idx and not special_set:
                                # 全文标题统一加成：同样共享统一基准分，无需展开全部块
                                pass
                            for idx in idxs:
                                if tw > boost_by_idx.get(idx, 0.0):
                                    boost_by_idx[idx] = tw

            # 若 boost 在整篇文献所有块上完全一致（如仅命中 doc_title），也可并入 uniform_boost
            uniform_boost = 0.0
            if boost_by_idx:
                if len(boost_by_idx) == num_chunks:
                    distinct_boosts = set(boost_by_idx.values())
                    if len(distinct_boosts) == 1:
                        uniform_boost = next(iter(distinct_boosts))
                    else:
                        special_set.update(boost_by_idx.keys())
                else:
                    special_set.update(boost_by_idx.keys())

            if special_set:
                special_sorted = sorted(special_set)
                hit_counts: dict[int, int] = {idx: 0 for idx in special_sorted}
                hit_weights: dict[int, float] = {idx: 0.0 for idx in special_sorted}
                for cand_or_all, weight in matched_tokens:
                    targets = special_sorted if cand_or_all is None else cand_or_all
                    for idx in targets:
                        hit_counts[idx] += 1
                        hit_weights[idx] += weight

                for idx in special_sorted:
                    e = entries[idx]
                    hits = hit_counts[idx]
                    if hits > 0:
                        lex = 0.65 * (hits * inv_q_len) + 0.35 * min(
                            1.0, math.log1p(hit_weights[idx]) * _INV_LOG1P_8
                        )
                    else:
                        lex = 0.0
                    lex_total = min(1.5, lex + boost_by_idx.get(idx, uniform_boost))
                    scored.append(
                        ReferenceChunkMatch(
                            chunk_id=e[0],
                            doc_id=e[1],
                            doc_title=e[2],
                            chunk_index=e[3],
                            heading=e[4],
                            char_start=e[5],
                            char_end=e[6],
                            chunk_text=e[7],
                            score=lex_total,
                        )
                    )

            # 所有不在 special_set 中的块拥有完全相同的 uniform_total 得分且按 chunk_index 递增，
            # 单篇文献至多前 limit 个非特化块可能进入全局 Top-limit（支配剪枝定理）。
            non_special_needed = (
                1
                if (not special_set and uniform_hits == 0 and uniform_boost == 0.0 and num_active_docs >= limit)
                else limit
            )
            if non_special_needed > 0 and len(special_set) < num_chunks:
                if uniform_hits > 0:
                    u_lex = 0.65 * (uniform_hits * inv_q_len) + 0.35 * min(
                        1.0, math.log1p(uniform_weight) * _INV_LOG1P_8
                    )
                else:
                    u_lex = 0.0
                uniform_total = min(1.5, u_lex + uniform_boost)
                added_u = 0
                for idx, e in enumerate(entries):
                    if idx in special_set:
                        continue
                    scored.append(
                        ReferenceChunkMatch(
                            chunk_id=e[0],
                            doc_id=e[1],
                            doc_title=e[2],
                            chunk_index=e[3],
                            heading=e[4],
                            char_start=e[5],
                            char_end=e[6],
                            chunk_text=e[7],
                            score=uniform_total,
                        )
                    )
                    added_u += 1
                    if added_u >= non_special_needed:
                        break
    else:
        all_entries = [
            entry
            for did in ordered_doc_ids
            for entry in (cached_by_doc[did].entries if did in cached_by_doc else ())
        ]
        for (
            chunk_id,
            doc_id,
            doc_title,
            chunk_index,
            heading,
            char_start,
            char_end,
            body,
            searchable_lower,
            boost_terms,
        ) in all_entries:
            if token_weights:
                hits = 0
                weighted_hits = 0.0
                for tok, weight in token_weights:
                    if tok in searchable_lower:
                        hits += 1
                        weighted_hits += weight
                if hits > 0:
                    lex = 0.65 * (hits * inv_q_len) + 0.35 * min(1.0, math.log1p(weighted_hits) * _INV_LOG1P_8)
                else:
                    lex = 0.0
                boost = 0.0
                for term, tw in boost_terms:
                    if term in query_lower and tw > boost:
                        boost = tw
                lex_total = min(1.5, lex + boost)
            else:
                # 无明确查询词（例如刚挂文献直接点击「拆解核心论点」）时优先取开头与各章首块
                lex_total = max(0.2, 0.8 - chunk_index * 0.05)

            vec = chunk_vectors.get(chunk_id) if query_vec is not None else None
            if query_vec is not None and vec:
                sim = _cosine_similarity(query_vec, vec)
                total = 0.62 * sim + 0.38 * min(1.0, lex_total)
            else:
                total = lex_total

            scored.append(
                ReferenceChunkMatch(
                    chunk_id=chunk_id,
                    doc_id=doc_id,
                    doc_title=doc_title,
                    chunk_index=chunk_index,
                    heading=heading,
                    char_start=char_start,
                    char_end=char_end,
                    chunk_text=body,
                    score=total,
                )
            )

    scored.sort(key=lambda item: (-item.score, item.chunk_index))
    # 若多篇文献并存，先保证每篇至少有机会入选最高分 1 块，避免单篇长文献垄断全部名额
    if len(active_doc_ids) > 1 and limit >= 2:
        picked: list[ReferenceChunkMatch] = []
        picked_ids: set[str] = set()
        for doc_id in active_doc_ids:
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
