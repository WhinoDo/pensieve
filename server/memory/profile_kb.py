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

from collections import OrderedDict
import json
import math
import re
import threading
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

_PROFILE_CACHE_LOCK = threading.Lock()
_PROFILE_CACHE_MAX = 64
# Key: (id(db), db_path, owner_id) -> (watermark_tuple, profile_dict_template, raw_compiled_str)
_PROFILE_VIEW_CACHE: OrderedDict[
    tuple[int, str, str],
    tuple[tuple[Any, ...], dict[str, Any], str],
] = OrderedDict()


def _read_ctx(db: Any) -> Any:
    return db.read_snapshot() if hasattr(db, "read_snapshot") else db._lock


def _db_cache_key(db: Any, owner_id: str) -> tuple[int, str, str]:
    return (id(db), str(getattr(db, "path", "")), owner_id)


def _truncate_compiled_profile(raw_compiled: str, max_chars: int) -> str:
    if not raw_compiled:
        return ""
    if len(raw_compiled) > max_chars:
        return raw_compiled[: max_chars - 1].rstrip() + "…"
    return raw_compiled


def _query_profile_watermark(db: Any, owner_id: str) -> tuple[Any, ...]:
    """单条只读标量查询提取个人画像与已确认事实/偏好的权威水位指纹（零 JSON 解析）。"""
    with _read_ctx(db):
        row = db._conn.execute(
            """
            SELECT
                (
                    SELECT updated_at || '|' || enabled || '|' || auto_merge_memories || '|' ||
                           COALESCE(role_context, '') || '|' ||
                           COALESCE(glossary_json, '') || '|' ||
                           COALESCE(splitting_prefs, '')
                    FROM personal_profiles
                    WHERE owner_id = ?
                    LIMIT 1
                ) AS prof_sig,
                COUNT(*) AS mem_cnt,
                COALESCE(MAX(updated_at), '') AS mem_max_upd,
                COALESCE(
                    SUM(
                        item_version * 131 +
                        length(COALESCE(display_text, '')) +
                        length(COALESCE(payload_json, '')) +
                        length(COALESCE(lineage_json, ''))
                    ),
                    0
                ) AS mem_fp
            FROM dataset_items
            WHERE owner_id = ? AND status = 'approved' AND kind IN ('fact', 'preference')
            """,
            (owner_id, owner_id),
        ).fetchone()
    if row is None:
        return (None, 0, "", 0)
    return (
        row["prof_sig"],
        int(row["mem_cnt"] or 0),
        str(row["mem_max_upd"] or ""),
        int(row["mem_fp"] or 0),
    )


def _clone_profile_dict(template: dict[str, Any]) -> dict[str, Any]:
    return {
        **template,
        "glossary": [dict(g) for g in template.get("glossary", ())],
        "confirmed_memories": [dict(m) for m in template.get("confirmed_memories", ())],
    }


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
    with _read_ctx(db):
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


def _resolve_cached_profile_bundle(
    db: Any,
    *,
    owner_id: str = DEFAULT_OWNER,
) -> tuple[dict[str, Any], str]:
    """通过标量水位校验获取缓存的个人画像视图与未截断编译前缀，冷未命中时单趟读取汇编。"""
    ckey = _db_cache_key(db, owner_id)
    watermark = _query_profile_watermark(db, owner_id)
    with _PROFILE_CACHE_LOCK:
        cached = _PROFILE_VIEW_CACHE.get(ckey)
        if cached is not None and cached[0] == watermark:
            _PROFILE_VIEW_CACHE.move_to_end(ckey)
            return cached[1], cached[2]

    with _read_ctx(db):
        row = db._conn.execute(
            "SELECT * FROM personal_profiles WHERE owner_id = ? LIMIT 1",
            (owner_id,),
        ).fetchone()
    confirmed = list_confirmed_memory_summaries(db, owner_id=owner_id, limit=12)

    if row is None:
        profile_dict: dict[str, Any] = {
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
        raw_compiled = ""
    else:
        enabled = bool(int(row["enabled"]))
        auto_merge = bool(int(row["auto_merge_memories"]))
        raw_role = str(row["role_context"] or "")
        raw_prefs = str(row["splitting_prefs"] or "")
        try:
            glossary = normalize_glossary(json.loads(row["glossary_json"] or "[]"))
        except (TypeError, ValueError):
            glossary = []

        raw_compiled = ""
        if enabled:
            role_clean = _clean_multiline(raw_role, max_len=MAX_ROLE_CONTEXT_CHARS)
            prefs_clean = _clean_multiline(raw_prefs, max_len=MAX_SPLITTING_PREFS_CHARS)
            sections: list[str] = []
            if role_clean:
                sections.append(f"角色与工作背景：{role_clean}")
            if glossary:
                terms_text = "；".join(
                    f"{item['term']}（{item['definition']}）" if item["definition"] else item["term"]
                    for item in glossary
                )
                sections.append(f"常用术语表：{terms_text}")
            if prefs_clean:
                sections.append(f"拆解角度与粒度偏好：{prefs_clean}")
            if auto_merge and confirmed:
                mem_slice = sorted(confirmed[:8], key=lambda m: (m["kind"], m["id"]))
                mem_lines = "；".join(m["text"] for m in mem_slice)
                sections.append(f"已确认的长期个人事实与偏好：{mem_lines}")
            if sections:
                raw_compiled = "\n".join(sections)

        profile_dict = {
            "owner_id": str(row["owner_id"]),
            "configured": True,
            "enabled": enabled,
            "role_context": raw_role,
            "glossary": glossary,
            "splitting_prefs": raw_prefs,
            "auto_merge_memories": auto_merge,
            "updated_at": str(row["updated_at"]),
            "confirmed_memories": confirmed,
            "compiled_preview": _truncate_compiled_profile(raw_compiled, MAX_COMPILED_PROFILE_CHARS),
        }

    # 重新读取一次水位以确保存入缓存的水位与刚读出的内容严格一致
    post_watermark = _query_profile_watermark(db, owner_id)
    if post_watermark == watermark:
        with _PROFILE_CACHE_LOCK:
            _PROFILE_VIEW_CACHE[ckey] = (watermark, profile_dict, raw_compiled)
            _PROFILE_VIEW_CACHE.move_to_end(ckey)
            while len(_PROFILE_VIEW_CACHE) > _PROFILE_CACHE_MAX:
                _PROFILE_VIEW_CACHE.popitem(last=False)

    return profile_dict, raw_compiled


def compile_personal_profile_block(
    db: Any,
    *,
    owner_id: str = DEFAULT_OWNER,
    max_chars: int = MAX_COMPILED_PROFILE_CHARS,
) -> str:
    """将已启用的个人认知画像汇编为紧凑、确定性的系统前缀文本。

    未配置个人画像行或已关闭（``enabled=0``）时返回空字符串，确保零配置场景下前缀零变化。
    """
    _, raw_compiled = _resolve_cached_profile_bundle(db, owner_id=owner_id)
    return _truncate_compiled_profile(raw_compiled, max_chars)


def get_personal_profile(db: Any, *, owner_id: str = DEFAULT_OWNER) -> dict[str, Any]:
    """读取个人画像配置、自动聚合记忆预览与编译后的前缀文本。"""
    template, _ = _resolve_cached_profile_bundle(db, owner_id=owner_id)
    return _clone_profile_dict(template)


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
    with _PROFILE_CACHE_LOCK:
        _PROFILE_VIEW_CACHE.pop(_db_cache_key(db, owner_id), None)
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


def count_knowledge_documents_by_mode(db: Any) -> dict[str, int]:
    """轻量聚合各知识库模式文档数（零正文读取、零正则分块，供 /write 首屏徽标毫秒级水合）。"""
    counts = {"context": 0, "sidecar": 0, "off": 0}
    with _read_ctx(db):
        rows = db._conn.execute(
            """
            SELECT kb_mode, COUNT(*) AS cnt
            FROM (
                SELECT COALESCE(meta.kb_mode, 'context') AS kb_mode
                FROM inbox_documents doc
                JOIN import_batches b ON b.id = doc.batch_id
                LEFT JOIN knowledge_document_meta meta ON meta.doc_id = doc.id
                WHERE b.undone_at IS NULL
                ORDER BY doc.created_at DESC, doc.id ASC
                LIMIT 300
            )
            GROUP BY kb_mode
            """
        ).fetchall()
    for row in rows:
        mode = str(row["kb_mode"])
        if mode in counts:
            counts[mode] = int(row["cnt"] or 0)
    return counts


_DOC_CHUNK_CACHE_MAX = 2048
_DOC_CHUNK_CACHE_LOCK = threading.Lock()
_DOC_CHUNK_COUNT_CACHE: OrderedDict[str, int] = OrderedDict()


def _lookup_cached_chunk_count(cache_key: str) -> int | None:
    with _DOC_CHUNK_CACHE_LOCK:
        val = _DOC_CHUNK_COUNT_CACHE.get(cache_key)
        if val is not None:
            _DOC_CHUNK_COUNT_CACHE.move_to_end(cache_key)
        return val


def _store_cached_chunk_count(cache_key: str, count: int) -> None:
    with _DOC_CHUNK_CACHE_LOCK:
        _DOC_CHUNK_COUNT_CACHE[cache_key] = count
        _DOC_CHUNK_COUNT_CACHE.move_to_end(cache_key)
        while len(_DOC_CHUNK_COUNT_CACHE) > _DOC_CHUNK_CACHE_MAX:
            _DOC_CHUNK_COUNT_CACHE.popitem(last=False)


def _hydrate_knowledge_rows(db: Any, rows: list[Any]) -> list[dict[str, Any]]:
    if not rows:
        return []
    miss_ids: list[str] = []
    cached_counts: dict[str, int] = {}
    for row in rows:
        doc_id = str(row["id"])
        title = str(row["title"] or "").strip() or "未命名资料"
        chash = str(row["content_hash"] or doc_id)
        ckey = f"{title}\0{chash}"
        hit = _lookup_cached_chunk_count(ckey)
        if hit is not None:
            cached_counts[doc_id] = hit
        else:
            miss_ids.append(doc_id)

    miss_contents: dict[str, str] = {}
    if miss_ids:
        with _read_ctx(db):
            for off in range(0, len(miss_ids), 100):
                batch_ids = miss_ids[off : off + 100]
                placeholders = ",".join("?" for _ in batch_ids)
                c_rows = db._conn.execute(
                    f"SELECT id, content FROM inbox_documents WHERE id IN ({placeholders})",
                    batch_ids,
                ).fetchall()
                for cr in c_rows:
                    miss_contents[str(cr["id"])] = str(cr["content"] or "")

    items: list[dict[str, Any]] = []
    for row in rows:
        doc_id = str(row["id"])
        title = str(row["title"] or "").strip() or "未命名资料"
        chash = str(row["content_hash"] or doc_id)
        ckey = f"{title}\0{chash}"
        chunk_cnt = cached_counts.get(doc_id)
        if chunk_cnt is None:
            full_text = miss_contents.get(doc_id, "")
            chunk_cnt = len(split_document_chunks(title, full_text))
            _store_cached_chunk_count(ckey, chunk_cnt)
        head_text = str(row["head_text"] or "")
        items.append(
            {
                "id": doc_id,
                "batch_id": str(row["batch_id"]),
                "title": title,
                "source_kind": str(row["source_kind"]),
                "source_path": row["source_path"],
                "chars": int(row["chars"] or 0),
                "chunk_count": chunk_cnt,
                "preview": re.sub(r"\s+", " ", head_text.strip())[:160],
                "kb_mode": str(row["kb_mode"]),
                "created_at": str(row["created_at"]),
                "updated_at": str(row["meta_updated_at"] or row["created_at"]),
            }
        )
    return items


def _get_knowledge_documents_by_ids(db: Any, doc_ids: list[str]) -> list[dict[str, Any]]:
    if not doc_ids:
        return []
    placeholders = ",".join("?" for _ in doc_ids)
    with _read_ctx(db):
        rows = db._conn.execute(
            f"""
            SELECT doc.id, doc.batch_id, doc.title, doc.content_hash,
                   length(doc.content) AS chars,
                   substr(doc.content, 1, 320) AS head_text,
                   doc.source_kind, doc.source_path, doc.created_at,
                   COALESCE(meta.kb_mode, 'context') AS kb_mode,
                   meta.updated_at AS meta_updated_at
            FROM inbox_documents doc
            JOIN import_batches b ON b.id = doc.batch_id
            LEFT JOIN knowledge_document_meta meta ON meta.doc_id = doc.id
            WHERE doc.id IN ({placeholders}) AND b.undone_at IS NULL
            ORDER BY doc.created_at DESC, doc.id ASC
            """,
            doc_ids,
        ).fetchall()
    return _hydrate_knowledge_rows(db, rows)


def list_knowledge_documents(db: Any) -> list[dict[str, Any]]:
    """列出全部未撤销的收件箱资料及其知识库参与模式（利用不可变 content_hash 缓存分块数，跳过溢出页大文本读取）。"""
    with _read_ctx(db):
        rows = db._conn.execute(
            """
            SELECT doc.id, doc.batch_id, doc.title, doc.content_hash,
                   length(doc.content) AS chars,
                   substr(doc.content, 1, 320) AS head_text,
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
    return _hydrate_knowledge_rows(db, rows)


def set_knowledge_document_mode(
    db: Any,
    doc_id: str,
    kb_mode: str,
    *,
    sync_index: bool = True,
) -> dict[str, Any]:
    """切换单份已收集资料的知识库参与模式（仅回读单行元数据，不再全表重切 300 篇正文分块）。"""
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
    matched = _get_knowledge_documents_by_ids(db, [doc_id])
    if not matched:
        raise LookupError("目标资料不存在或已撤销")
    return matched[0]


def batch_set_knowledge_document_mode(
    db: Any,
    doc_ids: list[str],
    kb_mode: str,
    *,
    sync_index: bool = True,
) -> dict[str, Any]:
    """单事务批量切换多份资料的知识库参与模式，并仅执行一次索引同步。"""
    if kb_mode not in VALID_KB_MODES:
        raise ValueError(f"不支持的知识库模式：{kb_mode!r}")
    cleaned_ids = list(dict.fromkeys(str(d).strip() for d in doc_ids if isinstance(d, str) and str(d).strip()))
    if not cleaned_ids:
        return {"updated": 0, "kb_mode": kb_mode, "documents": [], "counts": count_knowledge_documents_by_mode(db)}

    updated_at = now_iso()
    valid_ids: list[str] = []
    with db.transaction():
        for off in range(0, len(cleaned_ids), 100):
            chunk = cleaned_ids[off : off + 100]
            placeholders = ",".join("?" for _ in chunk)
            rows = db._conn.execute(
                f"""
                SELECT doc.id FROM inbox_documents doc
                JOIN import_batches b ON b.id = doc.batch_id
                WHERE doc.id IN ({placeholders}) AND b.undone_at IS NULL
                """,
                chunk,
            ).fetchall()
            valid_ids.extend(str(r["id"]) for r in rows)
        if valid_ids:
            db._conn.executemany(
                """
                INSERT INTO knowledge_document_meta(doc_id, kb_mode, updated_at)
                VALUES (?,?,?)
                ON CONFLICT(doc_id) DO UPDATE SET
                    kb_mode = excluded.kb_mode,
                    updated_at = excluded.updated_at
                """,
                [(did, kb_mode, updated_at) for did in valid_ids],
            )

    if sync_index and valid_ids:
        if kb_mode == "off":
            for did in valid_ids:
                CascadeIndexer.delete_source(db, "inbox_chunk", did)
        else:
            CascadeIndexer.sync_inbox_documents(db)

    docs = _get_knowledge_documents_by_ids(db, valid_ids)
    return {
        "updated": len(valid_ids),
        "kb_mode": kb_mode,
        "documents": docs,
        "counts": count_knowledge_documents_by_mode(db),
    }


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


def preview_memory_recall(
    db: Any,
    query: str,
    *,
    owner_id: str = DEFAULT_OWNER,
    exclude_diary_id: str | None = None,
    exclude_date: str | None = None,
    limit: int = 6,
) -> dict[str, Any]:
    """零副作用预演指定话题下的双轨记忆与知识库召回（LIVE_TURN 背景注入 + 📎 旁路长期记忆）。"""
    from .sidecar_rag import SidecarHistoryRetriever

    clean_q = (query or "").strip()
    profile = get_personal_profile(db, owner_id=owner_id)
    compiled = str(profile.get("compiled_preview") or "")
    kb_counts = count_knowledge_documents_by_mode(db)

    if not clean_q:
        return {
            "query": "",
            "profile_enabled": bool(profile.get("configured") and profile.get("enabled") and compiled),
            "profile_chars": len(compiled),
            "profile_budget_max": MAX_COMPILED_PROFILE_CHARS,
            "compiled_profile": compiled,
            "kb_counts": kb_counts,
            "context_chunks": [],
            "sidecar_items": [],
        }

    # 先执行一次收件箱增量同步，避免双轨检索重复同步
    CascadeIndexer.sync_inbox_documents(db)
    context_chunks = retrieve_knowledge_context(
        db,
        clean_q,
        limit=3,
        sync_inbox=False,
    )
    sidecar_raw = SidecarHistoryRetriever(db).retrieve(
        clean_q,
        exclude_diary_id=exclude_diary_id,
        exclude_date=exclude_date,
        owner_id=owner_id,
        limit=max(1, min(12, int(limit))),
        sync_inbox=False,
    )

    sidecar_items: list[dict[str, Any]] = []
    for cand in sidecar_raw:
        meta = cand.metadata or {}
        sidecar_items.append(
            {
                "ref_id": cand.ref_id,
                "source_type": cand.source_type,
                "source_id": cand.source_id,
                "title": cand.title,
                "snippet": cand.snippet,
                "full_excerpt": str(meta.get("full_excerpt") or cand.full_text[:520] or cand.snippet),
                "score": round(float(cand.score), 4),
                "created_at": cand.created_at,
                "diary_date": str(meta["diary_date"]) if meta.get("diary_date") else None,
                "doc_id": cand.source_id if cand.source_type == "inbox_document" else None,
                "kb_mode": str(meta["kb_mode"]) if meta.get("kb_mode") else None,
                "item_kind": str(meta["kind"]) if meta.get("kind") else None,
                "heading": str(meta["heading"]) if meta.get("heading") else None,
            }
        )

    return {
        "query": clean_q,
        "profile_enabled": bool(profile.get("configured") and profile.get("enabled") and compiled),
        "profile_chars": len(compiled),
        "profile_budget_max": MAX_COMPILED_PROFILE_CHARS,
        "compiled_profile": compiled,
        "kb_counts": kb_counts,
        "context_chunks": context_chunks,
        "sidecar_items": sidecar_items,
    }
