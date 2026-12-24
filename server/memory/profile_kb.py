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
from .index import (
    CascadeIndexer,
    OptionalOnnxEmbedder,
    heading_exact_boost as _heading_exact_boost,
    hybrid_search,
    split_markdown_chunks,
)
from .tracks.guard import LiveStatusGuard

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
    return split_markdown_chunks(title, content, chunk_size=chunk_size, overlap=overlap)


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


def set_knowledge_document_mode(
    db: Any,
    doc_id: str,
    kb_mode: str,
    *,
    sync_index: bool = True,
) -> dict[str, Any]:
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
    if sync_index:
        if kb_mode == "off":
            CascadeIndexer.delete_source(db, "inbox_chunk", doc_id)
        else:
            CascadeIndexer.sync_inbox_documents(db)
    docs = list_knowledge_documents(db)
    match = next((d for d in docs if d["id"] == doc_id), None)
    if match is None:
        raise LookupError("目标资料不存在或已撤销")
    return match


def retrieve_knowledge_context(
    db: Any,
    query: str,
    *,
    limit: int = 2,
    max_total_chars: int = MAX_KB_CONTEXT_CHARS,
    min_score: float = 0.22,
    embedder: OptionalOnnxEmbedder | None = None,
    sync_inbox: bool = True,
) -> list[dict[str, Any]]:
    """检索 ``kb_mode='context'`` 的知识库段落块，供当轮 ``[LIVE_TURN]`` 尾部背景注入。

    复用 Cascade 派生分块与 1-Bit + 原向量缓存，避免每次请求重切文档与重跑 ONNX 编码。
    """
    normalized_query = (query or "").strip()
    if not normalized_query or limit <= 0:
        return []

    if sync_inbox:
        CascadeIndexer.sync_inbox_documents(db)
    raw_hits = hybrid_search(
        db,
        normalized_query,
        unit_kinds=("inbox_chunk",),
        embedder=embedder,
        include_heading_boost=True,
        min_vec_only_score=min_score,
    )
    if not raw_hits:
        return []

    valid_docs = LiveStatusGuard.filter_inbox_documents(
        db,
        [h.source_id for h in raw_hits],
        allowed_modes=frozenset({"context"}),
    )

    scored = [
        (h.score, h)
        for h in raw_hits
        if h.source_id in valid_docs and h.score >= min_score
    ]
    if not scored:
        return []

    results: list[dict[str, Any]] = []
    used_chars = 0
    per_doc_count: dict[str, int] = {}
    for score, hit in scored:
        doc_id = hit.source_id
        if per_doc_count.get(doc_id, 0) >= 1 and len(scored) > limit:
            continue
        remaining = max_total_chars - used_chars
        if remaining < 40:
            break
        title = valid_docs[doc_id]["title"]
        heading = hit.heading
        text = re.sub(r"\s+", " ", hit.body_text).strip()
        prefix_label = f"{heading}：" if heading and heading != title else ""
        snippet_raw = f"{prefix_label}{text}"
        snippet = snippet_raw[: min(240, remaining)].rstrip()
        if len(snippet_raw) > len(snippet):
            snippet += "…"
        used_chars += len(snippet)
        per_doc_count[doc_id] = per_doc_count.get(doc_id, 0) + 1
        results.append(
            {
                "doc_id": doc_id,
                "title": title,
                "heading": heading,
                "snippet": snippet,
                "score": round(float(score), 4),
            }
        )
        if len(results) >= limit:
            break
    return results
