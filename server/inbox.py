"""Original source documents, independent of diaries and reviewed datasets."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import PureWindowsPath
from typing import Any

from .schema import SchemaError

MAX_DOCUMENTS = 500
MAX_CONTENT = 1_000_000
MAX_TOTAL_CONTENT = 10_000_000
DOCUMENT_FIELDS = ("title", "content", "source_kind", "source_path", "source_modified_at")
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)")


class PreviewChanged(SchemaError):
    pass


class InboxNotFound(LookupError):
    pass


def validate_timestamp(value: Any) -> datetime:
    """Validate an explicit ISO timestamp, without changing its stored spelling."""
    if not isinstance(value, str) or len(value) > 64 or not _TIMESTAMP.fullmatch(value):
        raise SchemaError("来源时间必须是带时区的 ISO8601 日期时间")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SchemaError("来源时间不是有效日期时间") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise SchemaError("来源时间必须包含时区")
    return parsed


def document_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def normalize_safe_source_path(raw: Any) -> str | None:
    """Normalize arbitrary external paths/URLs into a backup-safe relative path (privacy & SchemaError guard)."""
    if not isinstance(raw, str):
        return None
    text = raw.replace("\0", "").strip()
    if not text:
        return None
    # Strip URL scheme and query/fragment while keeping readable host/path
    scheme_match = re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://(.*)$", text)
    if scheme_match:
        text = scheme_match.group(1).split("?", 1)[0].split("#", 1)[0]
    text = text.replace("\\", "/")
    # Strip Windows drive prefixes such as C:
    text = re.sub(r"^[A-Za-z]:+", "", text)
    # Strip personal OS home directory prefix (/Users/<name>/ or /home/<name>/) for open-source privacy
    text = re.sub(r"^/(?:Users|home)/[^/]+/", "", text)
    parts = [part.strip() for part in text.split("/") if part.strip() and part.strip() not in (".", "..")]
    if not parts:
        return None
    cleaned = "/".join(parts)
    if len(cleaned) > 2048:
        cleaned = cleaned[:2048].rstrip("/")
        parts = [p for p in cleaned.split("/") if p and p not in (".", "..")]
        cleaned = "/".join(parts)
    if (
        not cleaned
        or cleaned.startswith("/")
        or "\\" in cleaned
        or PureWindowsPath(cleaned).drive
        or any(part in ("", ".", "..") for part in cleaned.split("/"))
    ):
        return None
    return cleaned


def validate_document(value: Any) -> dict[str, Any]:
    """Pure validation shared by import and backup restore; preserve original text."""
    if not isinstance(value, dict):
        raise SchemaError("每份资料必须是对象")
    title, content, kind = value.get("title"), value.get("content"), value.get("source_kind")
    if not isinstance(title, str) or not title.strip() or len(title) > 300 or "\0" in title:
        raise SchemaError("标题不能为空，且不得超过 300 个字符或包含 NUL")
    if not isinstance(content, str) or not content.strip():
        raise SchemaError("正文不能为空")
    if len(content) > MAX_CONTENT:
        raise SchemaError(f"单份资料正文不得超过 {MAX_CONTENT:,} 个字符")
    if "\0" in content:
        raise SchemaError("正文不能包含 NUL")
    if kind not in ("file", "paste"):
        raise SchemaError("来源类型必须是 file 或 paste")
    source_path = value.get("source_path")
    if source_path is not None:
        if not isinstance(source_path, str) or not source_path or len(source_path) > 2048 or "\0" in source_path:
            raise SchemaError("来源路径须为不超过 2048 个字符的非空相对路径")
        if (source_path.startswith("/") or "\\" in source_path or PureWindowsPath(source_path).drive
                or any(part in ("", ".", "..") for part in source_path.split("/"))):
            raise SchemaError("来源路径仅支持正斜杠相对路径，不能含绝对路径、盘符、空段或 . / ..")
    elif kind == "file":
        raise SchemaError("文件资料必须包含来源相对路径")
    modified = value.get("source_modified_at")
    if modified is not None:
        validate_timestamp(modified)
    try:
        for text in (title, content, source_path or ""):
            text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise SchemaError("资料包含无效 Unicode 字符") from exc
    return dict(zip(DOCUMENT_FIELDS, (title, content, kind, source_path, modified)))


def _request_hash(documents: Any) -> str:
    if not isinstance(documents, list) or len(documents) > MAX_DOCUMENTS:
        raise SchemaError(f"每批最多导入 {MAX_DOCUMENTS} 份资料")
    total = sum(len(item["content"]) for item in documents
                if isinstance(item, dict) and isinstance(item.get("content"), str))
    if total > MAX_TOTAL_CONTENT:
        raise SchemaError(f"每批正文总计不得超过 {MAX_TOTAL_CONTENT:,} 个字符")
    digest = hashlib.sha256()
    # ASCII JSON escapes allow malformed Unicode to be reported per item in preview.
    encoder = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    try:
        for chunk in encoder.iterencode(documents):
            digest.update(chunk.encode("ascii"))
    except (ValueError, TypeError) as exc:
        raise SchemaError("资料必须是有效的 JSON 数据") from exc
    return digest.hexdigest()


def _existing_hashes(database, hashes: list[str]) -> set[str]:
    if not hashes:
        return set()
    placeholders = ",".join("?" for _ in hashes)
    return {row[0] for row in database._conn.execute(
        f"SELECT content_hash FROM inbox_documents WHERE content_hash IN ({placeholders})", hashes
    )}


def _preview_text(value: Any, maximum: int, fallback=None):
    if not isinstance(value, str):
        return fallback
    # Invalid input still needs a serializable preview; valid source text is never changed.
    return value[:maximum].encode("utf-8", errors="replace").decode("utf-8")


def preview_documents(database, documents: list[Any]) -> dict[str, Any]:
    content_hash = _request_hash(documents)
    items, hashes = [], {}
    for index, raw in enumerate(documents):
        value = raw if isinstance(raw, dict) else {}
        item = {
            "index": index,
            "title": _preview_text(value.get("title"), 300, ""),
            "source_path": _preview_text(value.get("source_path"), 2048),
            "source_modified_at": _preview_text(value.get("source_modified_at"), 64),
            "source_kind": value.get("source_kind") if value.get("source_kind") in ("file", "paste") else None,
            "chars": len(value["content"]) if isinstance(value.get("content"), str) else 0,
            "status": "invalid",
        }
        try:
            document = validate_document(raw)
            hashes[index] = document_hash(document["content"])
        except SchemaError as exc:
            item["error"] = str(exc)
        items.append(item)
    with database._lock:
        seen = _existing_hashes(database, list(set(hashes.values())))
    counts = {"new": 0, "duplicate": 0, "invalid": 0}
    for item in items:
        digest = hashes.get(item["index"])
        if digest is not None:
            item["status"] = "duplicate" if digest in seen else "new"
            seen.add(digest)
        counts[item["status"]] += 1
    return {"content_hash": content_hash, "total": len(documents), "counts": counts, "items": items}


def _insert_batch_documents_in_tx(
    conn,
    documents: list[dict[str, Any]],
) -> tuple[str, list[str]]:
    """在调用方事务内统一写入 import_batches 与 inbox_documents 行，返回 (batch_id, doc_ids)。"""
    batch_id = f"imp-{uuid.uuid4().hex}"
    created_at = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO import_batches(id,created_at,document_count,undone_at) VALUES (?,?,?,NULL)",
        (batch_id, created_at, len(documents)),
    )
    doc_ids: list[str] = []
    for document in documents:
        doc_id = f"src-{uuid.uuid4().hex}"
        conn.execute(
            """INSERT INTO inbox_documents
               (id,batch_id,title,content,content_hash,source_kind,source_path,source_modified_at,created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                doc_id,
                batch_id,
                document["title"],
                document["content"],
                document["content_hash"],
                document["source_kind"],
                document["source_path"],
                document["source_modified_at"],
                created_at,
            ),
        )
        doc_ids.append(doc_id)
    return batch_id, doc_ids


def apply_documents(
    database,
    documents: list[Any],
    content_hash: str,
    accept_indices: list[int],
    *,
    kb_mode: str | None = None,
) -> dict[str, Any]:
    if kb_mode is not None and kb_mode not in ("context", "sidecar", "off"):
        raise SchemaError("不支持的知识库参与模式")
    if _request_hash(documents) != content_hash:
        raise PreviewChanged("资料已变化，请重新预览后再导入")
    if (not isinstance(accept_indices, list) or not 1 <= len(accept_indices) <= MAX_DOCUMENTS
            or any(type(index) is not int or not 0 <= index < len(documents) for index in accept_indices)
            or len(set(accept_indices)) != len(accept_indices)):
        raise SchemaError("请明确选择有效且不重复的资料序号")
    selected = []
    for index in sorted(accept_indices):
        try:
            document = validate_document(documents[index])
        except SchemaError as exc:
            raise SchemaError(f"第 {index + 1} 份资料无效：{exc}") from exc
        selected.append({**document, "content_hash": document_hash(document["content"])})
    new_doc_ids: list[str] = []
    with database.transaction():
        seen = _existing_hashes(database, [item["content_hash"] for item in selected])
        new = []
        for document in selected:
            if document["content_hash"] not in seen:
                new.append(document)
                seen.add(document["content_hash"])
        batch_id = None
        if new:
            batch_id, new_doc_ids = _insert_batch_documents_in_tx(database._conn, new)
            if kb_mode is not None and new_doc_ids:
                ts = datetime.now(timezone.utc).isoformat()
                database._conn.executemany(
                    """
                    INSERT INTO knowledge_document_meta(doc_id, kb_mode, updated_at)
                    VALUES (?,?,?)
                    ON CONFLICT(doc_id) DO UPDATE SET
                        kb_mode = excluded.kb_mode,
                        updated_at = excluded.updated_at
                    """,
                    [(did, kb_mode, ts) for did in new_doc_ids],
                )
    if kb_mode in ("context", "sidecar") and new_doc_ids:
        try:
            from .memory.index import CascadeIndexer

            CascadeIndexer.sync_inbox_documents(database)
        except Exception:
            pass
    return {"ok": True, "batch_id": batch_id, "added": len(new),
            "skipped": len(documents) - len(new), "total": len(documents)}


def find_or_ingest_document(
    database,
    *,
    title: str,
    content: str,
    source_kind: str = "paste",
    source_path: str | None = None,
    source_modified_at: str | None = None,
) -> dict[str, Any]:
    """按内容哈希去重查找或单事务入库单份资料。

    统一收敛快捷知识、思考引用、Agent 挂载与 Lite 暂存的查重/建批/反查逻辑；
    复用既有资料时是否覆盖 ``kb_mode``、是否建立节点绑定与是否同步检索索引，
    均由调用方按自身用例语义显式决定。
    """
    clean_title = (title or "").strip()[:300]
    clean_content = (content or "").strip()
    clean_kind = "file" if source_kind == "file" else "paste"
    clean_path = (source_path or "").strip() if isinstance(source_path, str) and source_path.strip() else None
    if clean_kind == "file" and not clean_path:
        clean_path = clean_title or None
    document = validate_document(
        {
            "title": clean_title,
            "content": clean_content,
            "source_kind": clean_kind,
            "source_path": clean_path if clean_kind == "file" else None,
            "source_modified_at": source_modified_at,
        }
    )
    digest = document_hash(document["content"])
    with database.transaction():
        existing = database._conn.execute(
            """
            SELECT doc.id, doc.batch_id FROM inbox_documents doc
            JOIN import_batches b ON b.id = doc.batch_id
            WHERE doc.content_hash = ? AND b.undone_at IS NULL
            LIMIT 1
            """,
            (digest,),
        ).fetchone()
        if existing is not None:
            return {
                "doc_id": str(existing["id"]),
                "batch_id": str(existing["batch_id"]),
                "created": False,
                "added": 0,
                "skipped": 1,
            }
        batch_id, doc_ids = _insert_batch_documents_in_tx(
            database._conn,
            [{**document, "content_hash": digest}],
        )
        doc_id = doc_ids[0]
    return {
        "doc_id": doc_id,
        "batch_id": batch_id,
        "created": True,
        "added": 1,
        "skipped": 0,
    }


_SUMMARY = """id,batch_id,title,source_kind,source_path,source_modified_at,created_at,
              length(content) AS chars,substr(content,1,160) AS preview"""


def _escape_inbox_like(raw_q: str) -> str:
    return raw_q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def list_inbox(database, *, query: str | None = None) -> dict[str, Any]:
    clean_q = (query or "").replace("\0", "").strip()[:200]
    with database._lock:
        if not clean_q:
            documents = database._conn.execute(
                f"SELECT {_SUMMARY} FROM inbox_documents ORDER BY created_at DESC,id"
            ).fetchall()
            docs_out = [dict(row) for row in documents]
        else:
            needle_low = clean_q.lower()
            like_pat = f"%{_escape_inbox_like(needle_low)}%"
            rows = database._conn.execute(
                f"""
                SELECT {_SUMMARY},
                       instr(lower(content), ?) AS hit_pos,
                       CASE
                           WHEN instr(lower(content), ?) > 0
                           THEN substr(content, max(1, instr(lower(content), ?) - 36), 160)
                           ELSE NULL
                       END AS raw_hit_snippet
                FROM inbox_documents
                WHERE lower(title) LIKE ? ESCAPE '\\'
                   OR lower(COALESCE(source_path, '')) LIKE ? ESCAPE '\\'
                   OR lower(content) LIKE ? ESCAPE '\\'
                ORDER BY created_at DESC, id
                """,
                (needle_low, needle_low, needle_low, like_pat, like_pat, like_pat),
            ).fetchall()
            docs_out = []
            for row in rows:
                d = dict(row)
                hit_pos = int(d.pop("hit_pos", 0) or 0)
                raw_snip = d.pop("raw_hit_snippet", None)
                if raw_snip:
                    compact_snip = re.sub(r"\s+", " ", str(raw_snip).strip())
                    d["match_snippet"] = ("…" if hit_pos > 37 else "") + compact_snip
                docs_out.append(d)
        batches = database._conn.execute(
            "SELECT id,created_at,document_count,undone_at FROM import_batches ORDER BY created_at DESC,id"
        ).fetchall()
    return {"documents": docs_out, "batches": [dict(row) for row in batches]}


def get_document(database, document_id: str) -> dict[str, Any]:
    with database._lock:
        row = database._conn.execute(
            f"SELECT {_SUMMARY},content FROM inbox_documents WHERE id=?", (document_id,)
        ).fetchone()
    if row is None:
        raise InboxNotFound("资料不存在或已撤销")
    return {"document": dict(row)}


def undo_batch(database, batch_id: str) -> dict[str, Any]:
    with database.transaction():
        batch = database._conn.execute("SELECT undone_at FROM import_batches WHERE id=?", (batch_id,)).fetchone()
        if batch is None:
            raise InboxNotFound("导入批次不存在")
        removed = 0
        undone_at = batch["undone_at"]
        if undone_at is None:
            doc_ids = [
                str(r["id"])
                for r in database._conn.execute(
                    "SELECT id FROM inbox_documents WHERE batch_id=?",
                    (batch_id,),
                ).fetchall()
            ]
            database._conn.execute(
                "DELETE FROM knowledge_document_meta WHERE doc_id IN (SELECT id FROM inbox_documents WHERE batch_id=?)",
                (batch_id,),
            )
            removed = database._conn.execute("DELETE FROM inbox_documents WHERE batch_id=?", (batch_id,)).rowcount
            undone_at = datetime.now(timezone.utc).isoformat()
            database._conn.execute("UPDATE import_batches SET undone_at=? WHERE id=?", (undone_at, batch_id))
            if doc_ids:
                has_lite_doc_map = (
                    database._conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='lite_sync_doc_map'"
                    ).fetchone()
                    is not None
                )
                if has_lite_doc_map:
                    for offset in range(0, len(doc_ids), 200):
                        chunk = doc_ids[offset : offset + 200]
                        placeholders = ",".join("?" for _ in chunk)
                        database._conn.execute(
                            f"DELETE FROM lite_sync_doc_map WHERE target_doc_id IN ({placeholders})",
                            chunk,
                        )
                from .memory.index import CascadeIndexer

                CascadeIndexer.delete_sources_in_tx(database._conn, "inbox_chunk", doc_ids)
        else:
            doc_ids = []
    return {"ok": True, "batch_id": batch_id, "removed": removed, "undone_at": undone_at}
