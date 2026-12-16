"""个人认知画像与段落级知识库检索层。

职责边界：
1. 个人认知画像（``personal_profiles``）：存储用户主动维护的角色背景、私人术语词表、
   拆解粒度与角度偏好，并按开关融合已通过答题确认的 ``dataset_items``（仅 ``approved`` 且
   ``memory_eligible`` 的 ``fact``/``preference``）。汇编结果作为会话固定前缀块注入
   ``system`` 消息，保证同一篇日记与 Checkpoint 回滚期间 100% 命中 SGLang RadixAttention。
2. 知识库文档模式（``knowledge_document_meta`` + ``inbox_documents``）：复用资料收件箱
   文档，按 Markdown 标题/空行/滑窗切分为段落块；``kb_mode='context'`` 的高置信命中块仅拼入
   当轮 ``[LIVE_TURN]`` 尾部，不污染历史检查点前缀，也不得被模型写入卡片 ``quote``。
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Literal

from ..personal import now_iso
from .sidecar_rag import OptionalOnnxEmbedder, _cosine_similarity, _lexical_score, tokenize_query

DEFAULT_OWNER = "pensieve"
KbMode = Literal["context", "sidecar", "off"]
VALID_KB_MODES: frozenset[str] = frozenset({"context", "sidecar", "off"})

MAX_ROLE_CONTEXT_CHARS = 600
MAX_SPLITTING_PREFS_CHARS = 600
MAX_GLOSSARY_ITEMS = 80
MAX_TERM_CHARS = 60
MAX_DEFINITION_CHARS = 200
MAX_COMPILED_PROFILE_CHARS = 650

CHUNK_TARGET_CHARS = 320
CHUNK_OVERLAP_CHARS = 48
MAX_KB_CONTEXT_CHARS = 480

_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")
_BLANK_SPLIT_RE = re.compile(r"\n\s*\n+")
_TERM_SPLIT_RE = re.compile(r"[\s,，、；;：:（）()【】\[\]/]+")


def _clean_multiline(value: Any, *, max_len: int) -> str:
    if not isinstance(value, str):
        return ""
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in value.replace("\r\n", "\n").split("\n")]
    compact = "\n".join(line for line in lines if line)
    return compact[:max_len]


def normalize_glossary(raw: Any) -> list[dict[str, str]]:
    """规范化私人术语词表：去重、限长、过滤空术语。"""
    if not isinstance(raw, list):
        return []
    cleaned: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        term = re.sub(r"\s+", " ", str(item.get("term") or "").strip())[:MAX_TERM_CHARS]
        if not term:
            continue
        key = term.lower()
        if key in seen:
            continue
        seen.add(key)
        definition = re.sub(r"\s+", " ", str(item.get("definition") or "").strip())[:MAX_DEFINITION_CHARS]
        cleaned.append({"term": term, "definition": definition})
        if len(cleaned) >= MAX_GLOSSARY_ITEMS:
            break
    return cleaned


def list_confirmed_memory_summaries(
    db: Any,
    *,
    owner_id: str = DEFAULT_OWNER,
    limit: int = 12,
) -> list[dict[str, str]]:
    """读取已确认且可入记忆的长期事实与偏好（回查最新状态，撤回/失效立即可见）。"""
    with db._lock:
        rows = db._conn.execute(
            """
            SELECT id, item_version, kind, display_text, payload_json, lineage_json
            FROM dataset_items
            WHERE owner_id = ? AND status = 'approved' AND kind IN ('fact', 'preference')
            ORDER BY updated_at DESC, id ASC
            LIMIT 80
            """,
            (owner_id,),
        ).fetchall()

    items: list[dict[str, str]] = []
    for row in rows:
        try:
            lineage = json.loads(row["lineage_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(lineage, dict) or not lineage.get("memory_eligible"):
            continue
        text = re.sub(r"\s+", " ", str(row["display_text"] or "").strip())
        if not text:
            try:
                payload = json.loads(row["payload_json"] or "{}")
                if isinstance(payload, dict):
                    text = re.sub(r"\s+", " ", str(payload.get("statement") or payload.get("preferred") or "").strip())
            except (TypeError, ValueError):
                text = ""
        if not text:
            continue
        items.append({"id": str(row["id"]), "kind": str(row["kind"]), "text": text[:120]})
        if len(items) >= limit:
            break
    return items


def compile_personal_profile_block(
    db: Any,
    *,
    owner_id: str = DEFAULT_OWNER,
    max_chars: int = MAX_COMPILED_PROFILE_CHARS,
) -> str:
    """将已启用的个人认知画像汇编为紧凑、确定性的系统前缀文本。

    未配置个人画像行或已关闭（``enabled=0``）时返回空字符串，确保零配置场景下前缀零变化。
    """
    with db._lock:
        row = db._conn.execute(
            "SELECT * FROM personal_profiles WHERE owner_id = ? LIMIT 1",
            (owner_id,),
        ).fetchone()
    if row is None or not int(row["enabled"]):
        return ""

    role_context = _clean_multiline(row["role_context"], max_len=MAX_ROLE_CONTEXT_CHARS)
    splitting_prefs = _clean_multiline(row["splitting_prefs"], max_len=MAX_SPLITTING_PREFS_CHARS)
    try:
        glossary = normalize_glossary(json.loads(row["glossary_json"] or "[]"))
    except (TypeError, ValueError):
        glossary = []
    auto_merge = bool(int(row["auto_merge_memories"]))

    sections: list[str] = []
    if role_context:
        sections.append(f"角色与工作背景：{role_context}")
    if glossary:
        terms_text = "；".join(
            f"{item['term']}（{item['definition']}）" if item["definition"] else item["term"]
            for item in glossary
        )
        sections.append(f"常用术语表：{terms_text}")
    if splitting_prefs:
        sections.append(f"拆解角度与粒度偏好：{splitting_prefs}")
    if auto_merge:
        memories = list_confirmed_memory_summaries(db, owner_id=owner_id, limit=8)
        if memories:
            # 按 (kind, id) 稳定排序，确保相同数据下前缀字节完全确定
            memories.sort(key=lambda m: (m["kind"], m["id"]))
            mem_lines = "；".join(m["text"] for m in memories)
            sections.append(f"已确认的长期个人事实与偏好：{mem_lines}")

    if not sections:
        return ""
    compiled = "\n".join(sections)
    if len(compiled) > max_chars:
        compiled = compiled[: max_chars - 1].rstrip() + "…"
    return compiled


def get_personal_profile(db: Any, *, owner_id: str = DEFAULT_OWNER) -> dict[str, Any]:
    """读取个人画像配置、自动聚合记忆预览与编译后的前缀文本。"""
    with db._lock:
        row = db._conn.execute(
            "SELECT * FROM personal_profiles WHERE owner_id = ? LIMIT 1",
            (owner_id,),
        ).fetchone()
    confirmed = list_confirmed_memory_summaries(db, owner_id=owner_id, limit=12)
    if row is None:
        return {
            "owner_id": owner_id,
            "configured": False,
            "enabled": False,
            "role_context": "",
            "glossary": [],
            "splitting_prefs": "",
            "auto_merge_memories": False,
            "updated_at": None,
            "confirmed_memories": confirmed,
            "compiled_preview": "",
        }
    try:
        glossary = normalize_glossary(json.loads(row["glossary_json"] or "[]"))
    except (TypeError, ValueError):
        glossary = []
    return {
        "owner_id": str(row["owner_id"]),
        "configured": True,
        "enabled": bool(int(row["enabled"])),
        "role_context": str(row["role_context"] or ""),
        "glossary": glossary,
        "splitting_prefs": str(row["splitting_prefs"] or ""),
        "auto_merge_memories": bool(int(row["auto_merge_memories"])),
        "updated_at": str(row["updated_at"]),
        "confirmed_memories": confirmed,
        "compiled_preview": compile_personal_profile_block(db, owner_id=owner_id),
    }


def save_personal_profile(
    db: Any,
    *,
    owner_id: str = DEFAULT_OWNER,
    enabled: bool,
    role_context: str,
    glossary: list[dict[str, Any]],
    splitting_prefs: str,
    auto_merge_memories: bool,
) -> dict[str, Any]:
    """保存或更新个人认知画像，返回最新结构化视图与前缀预览。"""
    clean_role = _clean_multiline(role_context, max_len=MAX_ROLE_CONTEXT_CHARS)
    clean_prefs = _clean_multiline(splitting_prefs, max_len=MAX_SPLITTING_PREFS_CHARS)
    clean_glossary = normalize_glossary(glossary)
    updated_at = now_iso()
    with db.transaction():
        db._conn.execute(
            """
            INSERT INTO personal_profiles(
                owner_id, enabled, role_context, glossary_json,
                splitting_prefs, auto_merge_memories, updated_at
            ) VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(owner_id) DO UPDATE SET
                enabled = excluded.enabled,
                role_context = excluded.role_context,
                glossary_json = excluded.glossary_json,
                splitting_prefs = excluded.splitting_prefs,
                auto_merge_memories = excluded.auto_merge_memories,
                updated_at = excluded.updated_at
            """,
            (
                owner_id,
                1 if enabled else 0,
                clean_role,
                json.dumps(clean_glossary, ensure_ascii=False),
                clean_prefs,
                1 if auto_merge_memories else 0,
                updated_at,
            ),
        )
    return get_personal_profile(db, owner_id=owner_id)


def split_document_chunks(
    title: str,
    content: str,
    *,
    chunk_size: int = CHUNK_TARGET_CHARS,
    overlap: int = CHUNK_OVERLAP_CHARS,
) -> list[dict[str, str]]:
    """按 Markdown 标题、空行段落与定长滑窗将文档切分为语义块，避免长文档只检索开头。"""
    text = (content or "").replace("\r\n", "\n").strip()
    if not text:
        return []

    sections: list[tuple[str, str]] = []
    current_heading = (title or "").strip()
    buffer_lines: list[str] = []

    def _flush() -> None:
        block = "\n".join(buffer_lines).strip()
        buffer_lines.clear()
        if block:
            sections.append((current_heading, block))

    for raw_line in text.split("\n"):
        heading_match = _HEADING_RE.match(raw_line.strip())
        if heading_match:
            _flush()
            current_heading = heading_match.group(2).strip()[:120]
        else:
            buffer_lines.append(raw_line)
    _flush()

    chunks: list[dict[str, str]] = []
    for heading, body in sections:
        paragraphs = [p.strip() for p in _BLANK_SPLIT_RE.split(body) if p.strip()]
        assembled = ""
        for para in paragraphs:
            if not assembled:
                assembled = para
            elif len(assembled) + 1 + len(para) <= chunk_size:
                assembled = f"{assembled}\n{para}"
            else:
                chunks.append({"heading": heading, "text": assembled})
                assembled = para
        if assembled:
            if len(assembled) <= chunk_size:
                chunks.append({"heading": heading, "text": assembled})
            else:
                step = max(80, chunk_size - overlap)
                cursor = 0
                while cursor < len(assembled):
                    piece = assembled[cursor : cursor + chunk_size].strip()
                    if piece:
                        chunks.append({"heading": heading, "text": piece})
                    if cursor + chunk_size >= len(assembled):
                        break
                    cursor += step
    return chunks


def list_knowledge_documents(db: Any) -> list[dict[str, Any]]:
    """列出全部未撤销的收件箱资料及其知识库参与模式（默认 context）。"""
    with db._lock:
        rows = db._conn.execute(
            """
            SELECT doc.id, doc.batch_id, doc.title, doc.content,
                   doc.source_kind, doc.source_path, doc.created_at,
                   COALESCE(meta.kb_mode, 'context') AS kb_mode,
                   meta.updated_at AS meta_updated_at
            FROM inbox_documents doc
            JOIN import_batches b ON b.id = doc.batch_id
            LEFT JOIN knowledge_document_meta meta ON meta.doc_id = doc.id
            WHERE b.undone_at IS NULL
            ORDER BY doc.created_at DESC, doc.id ASC
            LIMIT 300
            """
        ).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        content = str(row["content"] or "")
        title = str(row["title"] or "").strip() or "未命名资料"
        chunks = split_document_chunks(title, content)
        items.append(
            {
                "id": str(row["id"]),
                "batch_id": str(row["batch_id"]),
                "title": title,
                "source_kind": str(row["source_kind"]),
                "source_path": row["source_path"],
                "chars": len(content),
                "chunk_count": len(chunks),
                "preview": re.sub(r"\s+", " ", content.strip())[:160],
                "kb_mode": str(row["kb_mode"]),
                "created_at": str(row["created_at"]),
                "updated_at": str(row["meta_updated_at"] or row["created_at"]),
            }
        )
    return items


def set_knowledge_document_mode(db: Any, doc_id: str, kb_mode: str) -> dict[str, Any]:
    """切换某份已收集资料的知识库参与模式（context / sidecar / off）。"""
    if kb_mode not in VALID_KB_MODES:
        raise ValueError(f"不支持的知识库模式：{kb_mode!r}")
    updated_at = now_iso()
    with db.transaction():
        exists = db._conn.execute(
            """
            SELECT doc.id FROM inbox_documents doc
            JOIN import_batches b ON b.id = doc.batch_id
            WHERE doc.id = ? AND b.undone_at IS NULL
            LIMIT 1
            """,
            (doc_id,),
        ).fetchone()
        if exists is None:
            raise LookupError("目标资料不存在或已撤销")
        db._conn.execute(
            """
            INSERT INTO knowledge_document_meta(doc_id, kb_mode, updated_at)
            VALUES (?,?,?)
            ON CONFLICT(doc_id) DO UPDATE SET
                kb_mode = excluded.kb_mode,
                updated_at = excluded.updated_at
            """,
            (doc_id, kb_mode, updated_at),
        )
    docs = list_knowledge_documents(db)
    match = next((d for d in docs if d["id"] == doc_id), None)
    if match is None:
        raise LookupError("目标资料不存在或已撤销")
    return match


def _heading_exact_boost(query_lower: str, title: str, heading: str) -> float:
    """当标题或小节名中的核心词（>= 2 字）直接出现在当前句子中时，给予精准匹配加成。"""
    boost = 0.0
    for source in (title, heading):
        for term in _TERM_SPLIT_RE.split((source or "").lower()):
            term = term.strip()
            if len(term) >= 2 and term in query_lower:
                boost = max(boost, 0.35 if len(term) >= 3 else 0.22)
    return boost


def retrieve_knowledge_context(
    db: Any,
    query: str,
    *,
    limit: int = 2,
    max_total_chars: int = MAX_KB_CONTEXT_CHARS,
    min_score: float = 0.22,
    embedder: OptionalOnnxEmbedder | None = None,
) -> list[dict[str, Any]]:
    """检索 ``kb_mode='context'`` 的知识库段落块，供当轮 ``[LIVE_TURN]`` 尾部背景注入。"""
    normalized_query = (query or "").strip()
    if not normalized_query or limit <= 0:
        return []

    with db._lock:
        rows = db._conn.execute(
            """
            SELECT doc.id, doc.title, doc.content, doc.created_at
            FROM inbox_documents doc
            JOIN import_batches b ON b.id = doc.batch_id
            LEFT JOIN knowledge_document_meta meta ON meta.doc_id = doc.id
            WHERE b.undone_at IS NULL
              AND COALESCE(meta.kb_mode, 'context') = 'context'
            ORDER BY doc.created_at DESC
            LIMIT 120
            """
        ).fetchall()
    if not rows:
        return []

    query_tokens = tokenize_query(normalized_query)
    if not query_tokens:
        return []
    query_lower = normalized_query.lower()

    chunk_pool: list[tuple[float, dict[str, Any]]] = []
    for row in rows:
        doc_id = str(row["id"])
        title = str(row["title"] or "").strip() or "知识库资料"
        chunks = split_document_chunks(title, str(row["content"] or ""))
        for idx, chunk in enumerate(chunks[:60]):
            heading = chunk["heading"]
            text = chunk["text"]
            searchable = f"{title}\n{heading}\n{text}" if heading and heading != title else f"{title}\n{text}"
            lex_score, _ = _lexical_score(query_tokens, searchable)
            boost = _heading_exact_boost(query_lower, title, heading)
            base_score = lex_score + boost
            if base_score <= 0.0 and not (embedder and embedder.available):
                continue
            chunk_pool.append(
                (
                    base_score,
                    {
                        "doc_id": doc_id,
                        "chunk_index": idx,
                        "title": title,
                        "heading": heading,
                        "text": re.sub(r"\s+", " ", text).strip(),
                        "created_at": str(row["created_at"]),
                    },
                )
            )
    if not chunk_pool:
        return []

    chunk_pool.sort(key=lambda pair: (pair[0], pair[1]["created_at"]), reverse=True)

    vector_scores: dict[tuple[str, int], float] = {}
    if embedder is not None and embedder.available:
        rerank_slice = chunk_pool[:32]
        texts = [normalized_query] + [
            f"{item['title']} {item['heading']} {item['text']}"[:512] for _, item in rerank_slice
        ]
        vecs = embedder.encode(texts)
        if vecs and len(vecs) == len(texts):
            q_vec = vecs[0]
            for i, (_, item) in enumerate(rerank_slice):
                vector_scores[(item["doc_id"], item["chunk_index"])] = _cosine_similarity(q_vec, vecs[i + 1])

    scored: list[tuple[float, dict[str, Any]]] = []
    for base_score, item in chunk_pool:
        vec = vector_scores.get((item["doc_id"], item["chunk_index"]))
        if vec is not None:
            final_score = 0.60 * vec + 0.40 * min(1.0, base_score)
        else:
            final_score = min(1.5, base_score)
        if final_score >= min_score:
            scored.append((final_score, item))

    scored.sort(key=lambda pair: (pair[0], pair[1]["created_at"]), reverse=True)

    results: list[dict[str, Any]] = []
    used_chars = 0
    per_doc_count: dict[str, int] = {}
    for score, item in scored:
        doc_id = item["doc_id"]
        if per_doc_count.get(doc_id, 0) >= 1 and len(scored) > limit:
            continue
        remaining = max_total_chars - used_chars
        if remaining < 40:
            break
        prefix_label = f"{item['heading']}：" if item["heading"] and item["heading"] != item["title"] else ""
        snippet_raw = f"{prefix_label}{item['text']}"
        snippet = snippet_raw[: min(240, remaining)].rstrip()
        if len(snippet_raw) > len(snippet):
            snippet += "…"
        used_chars += len(snippet)
        per_doc_count[doc_id] = per_doc_count.get(doc_id, 0) + 1
        results.append(
            {
                "doc_id": doc_id,
                "title": item["title"],
                "heading": item["heading"],
                "snippet": snippet,
                "score": round(float(score), 4),
            }
        )
        if len(results) >= limit:
            break
    return results
