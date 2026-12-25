"""权威主表实时状态守卫（LiveStatusGuard）。

硬红线：无论 Cascade 派生索引是否完成异步清理，任何检索结果在返回调用方之前，
必须经由本守卫批量回查 SQLite 权威业务主表，保证：
1. dataset_items 仍为 status='approved'、版本号匹配且 memory_eligible=True；
2. diaries 未执行来源撤回（withdrawn=0）且仍指向该最新修订；
3. inbox_documents 所属 import_batches 未撤销（undone_at IS NULL）且 kb_mode 满足过滤条件。
"""

from __future__ import annotations

import json
from typing import Any


def _read_ctx(db: Any) -> Any:
    return db.read_snapshot() if hasattr(db, "read_snapshot") else db._lock


class LiveStatusGuard:
    """面向派生检索结果的零延迟主表权威校验器。"""

    @staticmethod
    def filter_dataset_items(
        db: Any,
        items: list[tuple[str, int]],
        *,
        owner_id: str | None = None,
        kind: str | None = None,
        exclude_diary_id: str | None = None,
        exclude_date: str | None = None,
        valid_from: str | None = None,
        valid_to: str | None = None,
    ) -> set[tuple[str, int]]:
        """批量校验 (item_id, item_version)，返回当前仍合法的集合。"""
        if not items:
            return set()
        unique_ids = list({item_id for item_id, _ver in items if item_id})
        if not unique_ids:
            return set()

        live_rows: dict[str, dict[str, Any]] = {}
        with _read_ctx(db):
            for offset in range(0, len(unique_ids), 200):
                batch = unique_ids[offset : offset + 200]
                placeholders = ",".join("?" for _ in batch)
                rows = db._conn.execute(
                    f"""
                    SELECT id, item_version, owner_id, kind, status, lineage_json, source_json
                    FROM dataset_items
                    WHERE id IN ({placeholders})
                    """,
                    batch,
                ).fetchall()
                for r in rows:
                    live_rows[str(r["id"])] = dict(r)

        allowed: set[tuple[str, int]] = set()
        for item_id, expected_ver in items:
            row = live_rows.get(item_id)
            if not row:
                continue
            if row.get("status") != "approved" or int(row.get("item_version") or 0) != int(expected_ver):
                continue
            if owner_id and str(row.get("owner_id") or "pensieve") != owner_id:
                continue
            if kind and str(row.get("kind") or "") != kind:
                continue
            try:
                lineage = json.loads(row.get("lineage_json") or "{}")
                source = json.loads(row.get("source_json") or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(lineage, dict) or not lineage.get("memory_eligible"):
                continue
            if exclude_diary_id and isinstance(source, dict) and source.get("diary_id") == exclude_diary_id:
                continue
            if exclude_date and isinstance(source, dict) and source.get("diary_date") == exclude_date:
                continue
            if valid_from:
                item_valid_to = lineage.get("valid_to")
                if item_valid_to is not None and str(item_valid_to) < valid_from:
                    continue
            if valid_to:
                item_valid_from = lineage.get("valid_from")
                if item_valid_from is not None and str(item_valid_from) > valid_to:
                    continue
            allowed.add((item_id, int(expected_ver)))
        return allowed

    @staticmethod
    def filter_diary_revisions(
        db: Any,
        revision_ids: list[str],
        *,
        owner_id: str | None = None,
        exclude_diary_id: str | None = None,
        exclude_date: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """批量校验日记修订仍为未撤回日记的最新定稿，返回合法 revision_id -> 元信息映射。"""
        unique_ids = list({rid for rid in revision_ids if rid})
        if not unique_ids:
            return {}
        allowed: dict[str, dict[str, Any]] = {}
        with _read_ctx(db):
            for offset in range(0, len(unique_ids), 200):
                batch = unique_ids[offset : offset + 200]
                placeholders = ",".join("?" for _ in batch)
                rows = db._conn.execute(
                    f"""
                    SELECT r.id AS revision_id, r.diary_id, r.revision_no,
                           substr(r.raw_text, 1, 1000) AS raw_text_head,
                           r.submitted_at, d.diary_date, d.owner_id, d.withdrawn, d.latest_revision_id
                    FROM diary_revisions r
                    JOIN diaries d ON d.id = r.diary_id
                    WHERE r.id IN ({placeholders})
                    """,
                    batch,
                ).fetchall()
                for r in rows:
                    if int(r["withdrawn"] or 0) != 0:
                        continue
                    if str(r["latest_revision_id"] or "") != str(r["revision_id"]):
                        continue
                    if owner_id and str(r["owner_id"] or "pensieve") != owner_id:
                        continue
                    if exclude_diary_id and str(r["diary_id"]) == exclude_diary_id:
                        continue
                    if exclude_date and str(r["diary_date"]) == exclude_date:
                        continue
                    allowed[str(r["revision_id"])] = {
                        "diary_id": str(r["diary_id"]),
                        "diary_date": str(r["diary_date"]),
                        "revision_no": int(r["revision_no"]),
                        "submitted_at": str(r["submitted_at"]),
                        "raw_text": str(r["raw_text_head"] or ""),
                    }
        return allowed

    @staticmethod
    def filter_inbox_documents(
        db: Any,
        doc_ids: list[str],
        *,
        allowed_modes: frozenset[str] = frozenset({"context", "sidecar"}),
    ) -> dict[str, dict[str, Any]]:
        """批量校验收件箱文档所属批次未撤销且 kb_mode 处于允许集合。"""
        unique_ids = list({did for did in doc_ids if did})
        if not unique_ids:
            return {}
        allowed: dict[str, dict[str, Any]] = {}
        with _read_ctx(db):
            for offset in range(0, len(unique_ids), 200):
                batch = unique_ids[offset : offset + 200]
                placeholders = ",".join("?" for _ in batch)
                rows = db._conn.execute(
                    f"""
                    SELECT doc.id, doc.batch_id, doc.title, doc.source_kind,
                           doc.source_path, doc.created_at,
                           COALESCE(meta.kb_mode, 'context') AS kb_mode
                    FROM inbox_documents doc
                    JOIN import_batches b ON b.id = doc.batch_id
                    LEFT JOIN knowledge_document_meta meta ON meta.doc_id = doc.id
                    WHERE doc.id IN ({placeholders})
                      AND b.undone_at IS NULL
                    """,
                    batch,
                ).fetchall()
                for r in rows:
                    mode = str(r["kb_mode"] or "context")
                    if mode not in allowed_modes:
                        continue
                    allowed[str(r["id"])] = {
                        "doc_id": str(r["id"]),
                        "batch_id": str(r["batch_id"]),
                        "title": str(r["title"] or "").strip() or "参考资料",
                        "source_kind": str(r["source_kind"]),
                        "source_path": r["source_path"],
                        "kb_mode": mode,
                        "created_at": str(r["created_at"]),
                    }
        return allowed
