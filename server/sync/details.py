"""固定版本详情、wire 投影与无正文来源索引（T14）。

本模块是「业务行 → wire 投影 / 版本详情」的唯一映射处：

- ``capture_current`` 在**登记该版本的同一个业务事务内**读取业务行。调用方必须
  在业务写入之后、提交之前调用（``server/sync/journal.py`` 就是这样做的），所以
  它读到的是本次事件冻结的状态，而不是 outer flush 时的 latest；修订的
  span/segment 顺序问题由 ``db.create_revision`` 在 reconcile 之后再登记解决。
- ``store_capture`` 把详情按 (type, id, entity_version) 存一次规范 JSON 字节，
  同时记录无正文来源边（不依赖会被业务 DELETE CASCADE 抹掉的外键）。
- ``build_wire_projection`` 按 ``docs/contracts/android-sync-v1.md`` §13.1 的
  逐类映射构造 wire 投影；内部 T13 metadata 不是 wire payload，不能原样透传。
- ``read_chunk`` 按 256 KiB 规范 UTF-8 字节分页返回 ``DetailChunk``。

详情从不保存 base64 副本，也不保存多份分页；分页只在读取时切分。
"""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from typing import Any, Iterable

from ..spans import decode_wire_spans
from .schema import canonical_json

# 投影内联上限（契约 §7）；超过时投影置 null，只保留省略前完整逻辑投影的 hash。
INLINE_MAX_BYTES = 64 * 1024
DETAIL_CHUNK_MAX_BYTES = 256 * 1024
DETAIL_TOTAL_MAX_BYTES = 8 * 1024 * 1024
# 冻结的 8 MiB 总量 / 256 KiB 页 → 任何合法详情最多这么多页；页序号必须先在
# Python 里按这个界限拒绝，再做 SQL 整数绑定（见 ``read_chunk``）。
DETAIL_MAX_CHUNKS = -(-DETAIL_TOTAL_MAX_BYTES // DETAIL_CHUNK_MAX_BYTES)
# 单次业务写入内回收单个实体旧版本详情的上限：业务提交关键区里不能按实体
# 全部历史做无界扫描。候选集先按该上限截断（升序从最旧版本开始走），引用
# 过滤只发生在这个有界窗口内；窗口以外的版本只有在日志整组淘汰、快照副本
# 物理删除、迁移/恢复一次性登记这些**真实事件**登记后才会由维护轮复核。
MAX_ENTITY_RECLAIM_ROWS = 64

# 迁移 10：初始化完成标记（runtime 表 ``sync_runtime_state``）。迁移 9 只登记
# 版本号，base64url 形式的跨实体引用必须由 Python 从冻结投影重建；把“回填
# 已完成”与“迁移版本已记录”分开，进程在两步之间中断时可以安全重试。
# v1 回填跳过过期物化副本；升级须重建一次，随后启动仍复用完成标记。
NESTED_REFS_STATE_KEY = "nested_detail_refs_v2"

# 生命周期中「不再发布正文」的状态：删除与来源失效都不写详情（失效 answer
# 必须保留安全无正文状态投影，见 §13.2「回答边界」）。personal_item 例外：
# source_stale 的条目在界面上仍可见，详情只保留用户可见状态与来源。
_NO_DETAIL_LIFECYCLES: dict[str, frozenset[str]] = {
    "judgment_answer": frozenset({"invalidated"}),
    "judgment_case": frozenset({"invalidated"}),
    "candidate": frozenset({"invalidated"}),
    "revision": frozenset({"invalidated"}),
    "export_file": frozenset({"invalidated"}),
}

# 来源失效时必须停止发布正文的实体（旧私密引用不得继续可读）。personal_item
# 不在此列：source_stale 的条目在界面上仍可见，只是不可导出。
PRIVATE_INVALIDATED_TYPES = frozenset(
    {"judgment_answer", "judgment_case", "candidate", "export_file"}
)

_DETAIL_REF_PREFIX = "d."

# wire 投影里唯一可能带详情 ref 的字段（按契约 §13.1 逐类冻结）。只认这些
# 字段，不把正文/展示文本里恰好以 ``d.`` 开头的字符串当引用（否则一条合成的
# 草稿正文就能凭空“引用”一个不存在的旧版本）。
DETAIL_REF_FIELDS: tuple[str, ...] = (
    "body_ref",
    "record_ref",
    "answer_ref",
    "payload_ref",
    "prompt_ref",
    "item_ref",
)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64url(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def make_detail_ref(entity_type: str, entity_id: str, entity_version: int) -> str:
    """不透明但可校验的版本详情引用：绑定 type/id/outerV，不含正文。"""
    payload = canonical_json([entity_type, entity_id, int(entity_version)])
    return _DETAIL_REF_PREFIX + _b64url(payload.encode("utf-8"))


def parse_detail_ref(ref: str) -> tuple[str, str, int]:
    if not isinstance(ref, str) or not ref.startswith(_DETAIL_REF_PREFIX) or len(ref) > 4096:
        raise ValueError("无效的详情引用")
    try:
        value = json.loads(_unb64url(ref[len(_DETAIL_REF_PREFIX):]).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:  # 包括 base64/JSON 错误
        raise ValueError("无效的详情引用") from exc
    if (
        not isinstance(value, list)
        or len(value) != 3
        or not isinstance(value[0], str)
        or not isinstance(value[1], str)
        or type(value[2]) is not int
        or value[2] < 1
    ):
        raise ValueError("无效的详情引用")
    return value[0], value[1], value[2]


def _json(text: Any, default: Any) -> Any:
    if text is None or text == "":
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _obj(text: Any) -> dict[str, Any]:
    value = _json(text, {})
    return value if isinstance(value, dict) else {}


def _list(text: Any) -> list[Any]:
    value = _json(text, [])
    return value if isinstance(value, list) else []


def _evidence(value: Any) -> list[dict[str, Any]]:
    """只保留证据的真实形状 block/quote/span，不补造缺失来源。"""
    items: list[dict[str, Any]] = []
    for entry in value or []:
        if not isinstance(entry, dict):
            continue
        span = entry.get("span")
        if not (
            isinstance(span, list)
            and len(span) == 2
            and all(type(part) is int and part >= 0 for part in span)
        ):
            span = None
        block = entry.get("block")
        quote = entry.get("quote")
        items.append(
            {
                "block": block if isinstance(block, str) else None,
                "quote": quote if isinstance(quote, str) else None,
                "span": span,
            }
        )
    return items


def personal_item_export_eligible(
    *,
    status: str,
    lineage: dict[str, Any],
    source: dict[str, Any],
) -> bool:
    """按个人条目权威状态与血缘计算导出资格（对齐 datasets/export.py）。"""
    if status != "approved":
        return False
    lineage_flag = lineage.get("export_eligible")
    if isinstance(lineage_flag, bool):
        return lineage_flag
    return bool(source)


def question_task(question_type: str, metadata: dict[str, Any]) -> str | None:
    """契约 §13 的 type+phase → judgment Task 冻结映射。"""
    if question_type != "decision_review":
        return None
    phase = metadata.get("phase")
    if phase == "observed_action":
        return "predict_observed_action"
    if phase == "endorsed_preference":
        return "predict_endorsed_action"
    return None


def _date_generation(conn: Any, owner_id: str, diary_date: str | None) -> int:
    if not diary_date:
        return 1
    row = conn.execute(
        "SELECT generation FROM sync_date_generations WHERE owner_id=? AND diary_date=?",
        (owner_id, diary_date),
    ).fetchone()
    return int(row["generation"]) if row else 1


def next_date_generation(conn: Any, owner_id: str, diary_date: str) -> int:
    """日期槽位的下一个 generation：删除不回收，重建 = 墓碑 generation + 1。"""
    current = 0
    row = conn.execute(
        "SELECT generation FROM sync_date_generations WHERE owner_id=? AND diary_date=?",
        (owner_id, diary_date),
    ).fetchone()
    if row:
        current = int(row["generation"])
    tomb = conn.execute(
        "SELECT MAX(diary_generation) FROM sync_entity_registry"
        " WHERE owner_id=? AND lifecycle='deleted' AND diary_date=?",
        (owner_id, diary_date),
    ).fetchone()
    if tomb and tomb[0] is not None:
        current = max(current, int(tomb[0]))
    return current + 1


def current_date_generation(conn: Any, owner_id: str, diary_date: str | None) -> int:
    return _date_generation(conn, owner_id, diary_date)


# —— 业务行 → 版本详情 ——————————————————————————————————————


def capture_current(
    conn: Any,
    *,
    owner_id: str,
    entity_type: str,
    entity_id: str,
    entity_version: int,
    lifecycle: str,
    hint: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, list[tuple[str, str]]]:
    """读取该实体**当前事务内**的业务状态，返回 (详情, 无正文来源边)。

    业务行已不存在或该状态不发布正文时返回 ``(None, [])``；这绝不等于成功读取
    （读侧缺失是 404/410）。
    """
    hint = hint or {}
    if lifecycle in ("deleted",):
        return None, []
    if lifecycle in _NO_DETAIL_LIFECYCLES.get(entity_type, frozenset()):
        return None, []

    if entity_type == "diary":
        row = conn.execute(
            "SELECT id, diary_date, content, latest_revision_id, withdrawn FROM diaries WHERE id=?",
            (entity_id,),
        ).fetchone()
        if row is None:
            return None, []
        generation = hint.get("diary_generation") or _date_generation(
            conn, owner_id, row["diary_date"]
        )
        detail = {
            "entity_type": "diary",
            "diary_date": row["diary_date"],
            "diary_version": int(entity_version),
            "diary_generation": int(generation),
            "withdrawn": bool(row["withdrawn"]),
            "body": row["content"] or "",
            "latest_revision_id": row["latest_revision_id"],
        }
        return detail, []

    if entity_type == "draft":
        row = conn.execute(
            "SELECT diary_id, body, draft_version, device_id, accepted_spans_json"
            " FROM diary_drafts WHERE diary_id=?",
            (entity_id,),
        ).fetchone()
        if row is None:
            return None, []
        detail = {
            "entity_type": "draft",
            "draft_version": int(row["draft_version"]),
            "body": row["body"] or "",
            # 来源是草稿业务事实（wire UTF-16 区间）：NULL 表示旧来源未知，读为 []；
            # 不从 latest revision 反推区间/quote/hash，也不把 hint 当权威来源。
            "accepted_spans": decode_wire_spans(row["accepted_spans_json"]),
            "device_id": row["device_id"],
        }
        return detail, [("diary", row["diary_id"])]

    if entity_type == "revision":
        row = conn.execute(
            "SELECT id, diary_id, revision_no, raw_text, body_hash, template_version,"
            " template_date, submitted_at FROM diary_revisions WHERE id=?",
            (entity_id,),
        ).fetchone()
        if row is None:
            return None, []
        body = row["raw_text"] or ""
        spans = [
            {
                "range_start": int(item["range_start"]),
                "range_end": int(item["range_end"]),
                "origin": item["origin"],
                "suggestion_id": item["suggestion_id"],
                "text": item["text"],
            }
            for item in conn.execute(
                "SELECT range_start, range_end, origin, suggestion_id, text FROM revision_spans"
                " WHERE revision_id=? ORDER BY range_start",
                (entity_id,),
            ).fetchall()
        ]
        segments = []
        for item in conn.execute(
            "SELECT m.segment_id, m.range_start, m.range_end, s.origin, s.suggestion_id"
            " FROM revision_segments m JOIN source_segments s ON s.id=m.segment_id"
            " WHERE m.revision_id=? ORDER BY m.range_start",
            (entity_id,),
        ).fetchall():
            start, end = int(item["range_start"]), int(item["range_end"])
            segments.append(
                {
                    "segment_id": item["segment_id"],
                    "range_start": start,
                    "range_end": end,
                    # 切片 hash（map_segment 口径），不是整篇 body_hash。
                    "content_hash": hashlib.sha256(body[start:end].encode("utf-8")).hexdigest(),
                    "origin": item["origin"],
                    "suggestion_id": item["suggestion_id"],
                }
            )
        detail = {
            "entity_type": "revision",
            "revision_id": row["id"],
            "diary_id": row["diary_id"],
            "revision_no": int(row["revision_no"]),
            "body": body,
            "body_hash": row["body_hash"],
            "template_version": row["template_version"],
            "template_date": row["template_date"],
            "submitted_at": row["submitted_at"],
            "revision_spans": spans,
            "segments": segments,
        }
        return detail, [("diary", row["diary_id"])]

    if entity_type == "judgment_case":
        version = hint.get("case_version")
        query = "SELECT * FROM judgment_case_versions WHERE case_id=?"
        params: list[Any] = [entity_id]
        if version is not None:
            query += " AND case_version=?"
            params.append(int(version))
        query += " ORDER BY case_version DESC LIMIT 1"
        row = conn.execute(query, tuple(params)).fetchone()
        if row is None:
            return None, []
        detail = _json(row["payload_json"], None)
        if not isinstance(detail, dict):
            return None, []
        sources: list[tuple[str, str]] = []
        for dep in conn.execute(
            "SELECT revision_id, run_id FROM judgment_dependencies WHERE case_id=? AND case_version=?",
            (row["case_id"], int(row["case_version"])),
        ).fetchall():
            if dep["revision_id"]:
                sources.append(("revision", dep["revision_id"]))
            if dep["run_id"]:
                sources.append(("run", dep["run_id"]))
                run = conn.execute(
                    "SELECT revision_id FROM processing_runs WHERE id=?", (dep["run_id"],)
                ).fetchone()
                if run and run["revision_id"]:
                    sources.append(("revision", run["revision_id"]))
        return detail, sorted(set(sources))

    if entity_type == "judgment_answer":
        row = conn.execute(
            "SELECT id, case_id, expected_case_version, payload_json, created_at"
            " FROM judgment_answers WHERE id=?",
            (entity_id,),
        ).fetchone()
        if row is None:
            return None, []
        payload = _obj(row["payload_json"])
        answer = payload.get("answer")
        if not isinstance(answer, dict):
            return None, []
        detail = {
            "entity_type": "judgment_answer",
            "answer_id": row["id"],
            "answer_version": 1,
            "created_at": row["created_at"],
            "case_id": row["case_id"],
            "answer": answer,
        }
        return detail, [("case", row["case_id"])]

    if entity_type == "personal_item":
        row = conn.execute("SELECT * FROM dataset_items WHERE id=?", (entity_id,)).fetchone()
        if row is None:
            return None, []
        lineage = _obj(row["lineage_json"])
        source = _obj(row["source_json"])
        payload = _obj(row["payload_json"])
        evidence = _evidence(lineage.get("evidence") or source.get("evidence"))
        origin = source.get("source") if isinstance(source.get("source"), dict) else source
        clean_source = None
        if origin:
            clean_source = {
                "revision_id": origin.get("revision_id"),
                "diary_id": origin.get("diary_id"),
                "diary_date": origin.get("diary_date"),
                "answer_id": origin.get("answer_id"),
            }
        export_eligible = hint.get("export_eligible")
        if export_eligible is None:
            export_eligible = personal_item_export_eligible(
                status=row["status"],
                lineage=lineage,
                source=source,
            )
        detail = {
            "entity_type": "personal_item",
            "logical_id": row["logical_id"],
            "item_version": int(row["item_version"]),
            "kind": row["kind"],
            "payload": payload,
            "evidence": evidence,
            "lineage": {
                "supersedes_id": lineage.get("supersedes_id"),
                "valid_from": lineage.get("valid_from"),
                "valid_to": lineage.get("valid_to"),
                "recorded_at": lineage.get("recorded_at") or row["created_at"],
            },
            "content_hash": row["content_hash"],
            "status": row["status"],
            "export_eligible": bool(export_eligible),
            "display_text": row["display_text"],
            "statement_type": hint.get("statement_type", lineage.get("statement_type")),
            "source": clean_source,
            "occurred_at": lineage.get("occurred_at"),
            "time_precision": lineage.get("time_precision"),
            "uncertainty_reasons": list(lineage.get("uncertainty_reasons") or []),
        }
        sources: list[tuple[str, str]] = []
        if clean_source and clean_source.get("revision_id"):
            sources.append(("revision", clean_source["revision_id"]))
        if clean_source and clean_source.get("diary_id"):
            sources.append(("diary", clean_source["diary_id"]))
        if clean_source and clean_source.get("answer_id"):
            sources.append(("answer", clean_source["answer_id"]))
        candidate = conn.execute(
            "SELECT revision_id FROM candidates WHERE id=?", (entity_id,)
        ).fetchone()
        if candidate:
            sources.append(("revision", candidate["revision_id"]))
        return detail, sorted(set(sources))

    if entity_type == "question":
        row = conn.execute("SELECT * FROM questions_v2 WHERE id=?", (entity_id,)).fetchone()
        if row is None:
            return None, []
        metadata = {
            key: _obj(row["metadata_json"]).get(key)
            for key in ("phase", "topic", "group_size")
            if key in _obj(row["metadata_json"])
        }
        answers = [
            {
                "answer_id": item["id"],
                "answer_version": int(item["answer_version"]),
                "raw_response": item["raw_response"],
                "created_at": item["created_at"],
            }
            for item in conn.execute(
                "SELECT id, answer_version, raw_response, created_at FROM answers_v2"
                " WHERE question_id=? ORDER BY created_at, id",
                (entity_id,),
            ).fetchall()
        ]
        detail = {
            "entity_type": "question",
            "question_version": int(row["question_version"]),
            "type": row["type"],
            "task": question_task(row["type"], metadata),
            "status": row["status"],
            "prompt": row["prompt"],
            "options": [option for option in _list(row["options_json"]) if isinstance(option, str)],
            "source_refs": [ref for ref in _list(row["source_refs"]) if isinstance(ref, str)],
            "candidate_refs": [ref for ref in _list(row["candidate_refs"]) if isinstance(ref, str)],
            "metadata": metadata,
            "answers": answers,
        }
        sources = [("candidate", ref) for ref in detail["candidate_refs"]]
        sources += [("revision", ref) for ref in detail["source_refs"]]
        for answer in answers:
            sources.append(("answer", answer["answer_id"]))
        return detail, sorted(set(sources))

    if entity_type == "candidate":
        row = conn.execute("SELECT * FROM candidates WHERE id=?", (entity_id,)).fetchone()
        if row is None:
            return None, []
        quality = _obj(row["quality_json"])
        metadata = _obj(row["metadata_json"])
        revision = conn.execute(
            "SELECT r.diary_id, d.diary_date FROM diary_revisions r"
            " LEFT JOIN diaries d ON d.id=r.diary_id WHERE r.id=?",
            (row["revision_id"],),
        ).fetchone()
        detail = {
            "entity_type": "candidate",
            "candidate_version": int(entity_version),
            "revision_id": row["revision_id"],
            "kind": row["kind"],
            "statement_type": row["statement_type"],
            "payload": _obj(row["payload_json"]),
            "evidence": _evidence(_json(row["evidence_json"], [])),
            "display_text": row["display_text"],
            "source": {
                "revision_id": row["revision_id"],
                "diary_id": revision["diary_id"] if revision else None,
                "diary_date": revision["diary_date"] if revision else None,
            },
            "quality": {
                "statement_type": quality.get("statement_type") or row["statement_type"],
                "uncertainty_reasons": list(quality.get("uncertainty_reasons") or []),
                "memory_eligible": bool(quality.get("memory_eligible", False)),
                "export_eligible": bool(quality.get("export_eligible", False)),
            },
            "metadata": {
                "time_precision": metadata.get("time_precision"),
                "occurred_at": metadata.get("occurred_at"),
                "uncertainty_reasons": list(metadata.get("uncertainty_reasons") or []),
            },
        }
        return detail, [("revision", row["revision_id"])]

    if entity_type == "export_file":
        row = conn.execute("SELECT * FROM dataset_exports WHERE id=?", (entity_id,)).fetchone()
        if row is None:
            return None, []
        manifest = _obj(row["manifest_json"])
        files = _obj(row["files_json"])
        recipe = row["recipe"] or ""
        kind = "judgment_package" if recipe.startswith("judgment-export/") else "personal_data"
        manifest = {key: value for key, value in manifest.items() if key != "preview_samples"}
        file_hashes = manifest.get("file_hashes") if isinstance(manifest.get("file_hashes"), dict) else {}
        if not file_hashes or not (manifest.get("recipe_version") or recipe):
            # 预览/未完成导出没有冻结清单与逐文件 hash：不发布详情（另有投影状态）。
            return None, []
        detail = {
            "entity_type": "export_file",
            "export_id": row["id"],
            "kind": kind,
            "status": "ready" if row["status"] == "succeeded" else "invalidated",
            "format": row["format"],
            "recipe_version": manifest.get("recipe_version") or recipe,
            "download_ref": (
                f"/api/dataset-exports/{row['id']}/download"
                if kind == "judgment_package"
                else f"/api/datasets/exports/{row['id']}"
            ),
            "manifest": manifest,
            "files": [
                {
                    "name": name,
                    "byte_size": len(content.encode("utf-8")),
                    "content_hash": file_hashes.get(name)
                    or hashlib.sha256(content.encode("utf-8")).hexdigest(),
                }
                for name, content in files.items()
            ],
            # 整包 hash/size 未被记录就是 null，不能拿成员 hash 凑。
            "package_content_hash": None,
            "package_size": None,
        }
        sources: list[tuple[str, str]] = []
        for member in manifest.get("members") or []:
            if isinstance(member, dict) and member.get("case_id"):
                sources.append(("case", member["case_id"]))
        for member in manifest.get("items") or []:
            if isinstance(member, dict) and (member.get("item_id") or member.get("id")):
                sources.append(("item", member.get("item_id") or member.get("id")))
        return detail, sorted(set(sources))

    return None, []


def store_capture(
    conn: Any,
    *,
    owner_id: str,
    entity_type: str,
    entity_id: str,
    entity_version: int,
    lifecycle: str,
    detail: dict[str, Any] | None,
    sources: Iterable[tuple[str, str]],
    captured_at: str,
) -> tuple[dict[str, Any] | None, str | None, int]:
    """写入固定版本详情与来源边。

    返回 ``(wire_projection 可内联时的完整逻辑投影, projection_hash, detail_bytes)``；
    内联与否由调用方按 canonical 预算决定，这里只负责把详情按版本存一次。
    """
    projection_hash = None
    detail_bytes = 0
    if detail is not None:
        text = canonical_json(detail)
        data = text.encode("utf-8")
        detail_bytes = len(data)
        projection_hash = None  # 由调用方按完整逻辑投影计算
        conn.execute(
            """
            INSERT INTO sync_entity_details(
              owner_id, entity_type, entity_id, entity_version, lifecycle,
              detail_json, detail_bytes, detail_hash, captured_at
            ) VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(owner_id, entity_type, entity_id, entity_version) DO UPDATE SET
              lifecycle=excluded.lifecycle,
              detail_json=excluded.detail_json,
              detail_bytes=excluded.detail_bytes,
              detail_hash=excluded.detail_hash,
              captured_at=excluded.captured_at
            """,
            (
                owner_id,
                entity_type,
                entity_id,
                int(entity_version),
                lifecycle,
                text,
                detail_bytes,
                hashlib.sha256(data).hexdigest(),
                captured_at,
            ),
        )
    else:
        conn.execute(
            "DELETE FROM sync_entity_details WHERE owner_id=? AND entity_type=?"
            " AND entity_id=? AND entity_version=?",
            (owner_id, entity_type, entity_id, int(entity_version)),
        )
    conn.execute(
        "DELETE FROM sync_entity_sources WHERE owner_id=? AND entity_type=? AND entity_id=? AND entity_version=?",
        (owner_id, entity_type, entity_id, int(entity_version)),
    )
    if detail is None:
        # 不发布正文的版本（删除/失效）也不保留嵌套引用：没有可读详情，
        # 指向别的版本的引用也不能继续替它占住目标内容。
        _delete_version_refs(
            conn,
            owner_id=owner_id,
            entity_type=entity_type,
            entity_id=entity_id,
            entity_version=int(entity_version),
        )
        # 不发布正文的版本（删除/失效）也不保留来源边：它们没有可读详情，
        # 备份的一致性检查要求 source 边指向真实存在的版本详情。
        return detail, projection_hash, detail_bytes
    for source_type, source_id in sources:
        if not source_id:
            continue
        conn.execute(
            "INSERT OR IGNORE INTO sync_entity_sources("
            " owner_id, entity_type, entity_id, entity_version, source_type, source_id"
            ") VALUES (?,?,?,?,?,?)",
            (owner_id, entity_type, entity_id, int(entity_version), source_type, source_id),
        )
    return detail, projection_hash, detail_bytes


def purge_entity_details(conn: Any, *, owner_id: str, entity_type: str, entity_id: str) -> None:
    """清除一个实体的全部版本详情与来源边（删除/来源失效时使用）。

    墓碑、日期 generation 与最小去重证明没有正文，保留在 registry/日期表里。
    """
    # 该实体作为源发布的嵌套引用即将消失：先把它指向的目标版本登记进有界 GC
    # 候选（否则目标失去最后一条引用后没有任何事件能再唤醒它）。
    release_nested_ref_targets(
        conn, owner_id=owner_id, entity_type=entity_type, entity_id=entity_id
    )
    conn.execute(
        "DELETE FROM sync_entity_details WHERE owner_id=? AND entity_type=? AND entity_id=?",
        (owner_id, entity_type, entity_id),
    )
    conn.execute(
        "DELETE FROM sync_entity_sources WHERE owner_id=? AND entity_type=? AND entity_id=?",
        (owner_id, entity_type, entity_id),
    )
    conn.execute(
        "DELETE FROM sync_detail_refs WHERE owner_id=? AND source_type=? AND source_id=?",
        (owner_id, entity_type, entity_id),
    )


# —— 无有效引用的同步副本回收 ————————————————————————————
#
# 同步详情副本是**同步侧**的可重建副本，不是用户业务历史：业务历史由业务表
# 自己保存。tombstone/generation/映射/回执证明没有正文，绝不在这里删除。
# 一个 ``(owner, type, id, version)`` 详情只有在下列引用都不存在时才可回收：
#
# - 当前投影（``sync_projection`` 同一 outerV，含 out-of-line 投影）；
# - 保留窗口内仍可下发的变化记录（``sync_changes`` 同一 outerV）；
# - 仍有效、可读取的快照固定副本（``sync_snapshot_items`` 带 detail_bytes）；
# - 仍存在的固定版本投影里以嵌套 ref 指向它（accepted candidate 的
#   ``item_ref``）：目标必须是当时那个 outerV，不能用 latest 冒充；
# - 以及它自己的来源边/嵌套引用（与详情同生共死，必须一起删）。
#
# 回收只处理有界候选（实体级写区回收或维护轮队列），不按主键全表扫：被回收的
# 版本一旦再次出现于新变化/快照，会由捕获路径重新写入，不会伪造旧正文。

def _current_projection_ref(alias: str) -> str:
    return (
        "EXISTS (SELECT 1 FROM sync_projection r"
        f" WHERE r.owner_id={alias}.owner_id AND r.entity_type={alias}.entity_type"
        f" AND r.entity_id={alias}.entity_id AND r.entity_version={alias}.entity_version)"
    )


def _log_ref(alias: str) -> str:
    return (
        "EXISTS (SELECT 1 FROM sync_changes r"
        f" WHERE r.owner_id={alias}.owner_id AND r.entity_type={alias}.entity_type"
        f" AND r.entity_id={alias}.entity_id AND r.entity_version={alias}.entity_version)"
    )


def preimages_available(conn: Any) -> bool:
    """稀疏写前副本表是否已建（迁移 14）。

    历史迁移切片/旧源库可能还没有这张表：此时既没有写前副本可保护，也不应
    在这里隐式建表。迁移/恢复/GC 查询都先过这一判定，避免把缺表变成永久业务
    拒绝。

    只有**成功执行**的 ``sqlite_master`` 查询才能把“查不到表”解释为历史兼容；
    探测本身失败（被中断、IO/损坏、连接错误）必须向调用方传播，让业务事务
    回滚。这里曾把 ``sqlite3.OperationalError`` 当成“没有表”：真实中断时
    写前副本被静默跳过，旧正文失去保护却照常提交（root 独审复现）。这比
    ``nested_refs_available`` 的同类判断危险得多——那边退化成保守的“不跑破坏性
    GC”，这里退化成“不留旧副本”，不能共用静默分支。
    """
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_snapshot_preimages'"
    ).fetchone() is not None


# 稀疏快照的写前副本同样是“固定版本正文”的引用来源：只要子行还没有被物理
# 删除，普通 GC 就不能回收它指向的同一 outerV 详情——即使父登记已经过期或
# 已失效（§8：_snapshot_ref 不按 status/TTL 排除尚未删除的子行）。
def _snapshot_ref(alias: str, *, preimages: bool = True) -> str:
    items = (
        "EXISTS (SELECT 1 FROM sync_snapshot_items r"
        " JOIN sync_snapshots s ON s.snapshot_id=r.snapshot_id"
        f" WHERE s.owner_id={alias}.owner_id AND r.entity_type={alias}.entity_type"
        f" AND r.entity_id={alias}.entity_id AND r.entity_version={alias}.entity_version"
        " AND r.detail_bytes>0)"
    )
    if not preimages:
        return "(" + items + ")"
    stored = (
        "EXISTS (SELECT 1 FROM sync_snapshot_preimages r"
        " JOIN sync_snapshots s ON s.snapshot_id=r.snapshot_id"
        f" WHERE s.owner_id={alias}.owner_id AND r.entity_type={alias}.entity_type"
        f" AND r.entity_id={alias}.entity_id AND r.entity_version={alias}.entity_version"
        " AND r.image_kind='active' AND r.detail_bytes>0)"
    )
    return "(" + items + " OR " + stored + ")"


# 嵌套引用只在**源版本详情仍然存在**时生效：源详情被回收/清除时它的 ref 行
# 同时删除，目标版本随后就能真正回收，不会无限保留全部历史。
def _nested_ref(alias: str) -> str:
    return (
        "EXISTS (SELECT 1 FROM sync_detail_refs r"
        f" WHERE r.owner_id={alias}.owner_id AND r.ref_type={alias}.entity_type"
        f" AND r.ref_id={alias}.entity_id AND r.ref_version={alias}.entity_version"
        " AND EXISTS (SELECT 1 FROM sync_entity_details o"
        " WHERE o.owner_id=r.owner_id AND o.entity_type=r.source_type"
        "  AND o.entity_id=r.source_id AND o.entity_version=r.source_version))"
    )


def _unreferenced_sql(alias: str, *, preimages: bool = True) -> str:
    return (
        "NOT " + _current_projection_ref(alias)
        + " AND NOT " + _log_ref(alias)
        + " AND NOT " + _snapshot_ref(alias, preimages=preimages)
        + " AND NOT " + _nested_ref(alias)
    )


def _unreferenced_sql_for(conn: Any, alias: str) -> str:
    """按当前库的真实表集拼“无引用”谓词（历史切片没有迁移 14 时不带副本表）。"""
    return _unreferenced_sql(alias, preimages=preimages_available(conn))


def _detail_is_unreferenced(conn: Any, *, owner_id: str, entity_type: str,
                            entity_id: str, entity_version: int,
                            preimages: bool | None = None) -> bool:
    """按**当前**真实引用判定一个详情版本是否已无引用。

    批次开始时的预计算值会在批次内失效（同批更早的候选刚删掉了指向本版本的
    最后一条嵌套引用），所以受保护候选在处理时还要再复核一次；已判为无引用的
    候选不会因为删除而重新变成被引用，无需重算。

    ``preimages`` 由批量调用方传入（整批用同一份表存在性判定），单条调用时
    留空则按当前库结构自行判断。
    """
    predicate = (
        _unreferenced_sql("d", preimages=preimages)
        if preimages is not None
        else _unreferenced_sql_for(conn, "d")
    )
    row = conn.execute(
        "SELECT (" + predicate + ") FROM sync_entity_details d"
        " WHERE d.owner_id=? AND d.entity_type=? AND d.entity_id=? AND d.entity_version=?",
        (owner_id, entity_type, entity_id, int(entity_version)),
    ).fetchone()
    return bool(row[0]) if row is not None else False


def release_nested_ref_targets(conn: Any, *, owner_id: str, entity_type: str,
                               entity_id: str,
                               entity_version: int | None = None) -> int:
    """把即将失去源引用的目标版本登记进有界 GC 候选。

    嵌套引用只在源版本详情仍存在时生效（见 ``_nested_ref``），删边或删源详情
    会让目标失去保护。目标不会因为自己的日志/快照/同实体写入再收到事件，所以
    释放方向必须显式登记；登记只做 ``INSERT OR IGNORE``，维护轮仍按真实引用
    逐条复核，不会盲删。
    """
    query = (
        "INSERT OR IGNORE INTO sync_gc_candidates("
        " owner_id, entity_type, entity_id, entity_version)"
        " SELECT owner_id, ref_type, ref_id, ref_version FROM sync_detail_refs"
        " WHERE owner_id=? AND source_type=? AND source_id=?"
    )
    params: tuple[Any, ...] = (owner_id, entity_type, entity_id)
    if entity_version is not None:
        query += " AND source_version=?"
        params += (int(entity_version),)
    return int(conn.execute(query, params).rowcount or 0)


def _delete_version_refs(conn: Any, *, owner_id: str, entity_type: str, entity_id: str,
                         entity_version: int) -> int:
    """删除该版本自身发布的嵌套引用（与版本详情同生共死）。"""
    release_nested_ref_targets(
        conn,
        owner_id=owner_id,
        entity_type=entity_type,
        entity_id=entity_id,
        entity_version=entity_version,
    )
    return int(conn.execute(
        "DELETE FROM sync_detail_refs WHERE owner_id=? AND source_type=?"
        " AND source_id=? AND source_version=?",
        (owner_id, entity_type, entity_id, int(entity_version)),
    ).rowcount or 0)


def _delete_detail_sources(conn: Any, *, owner_id: str, entity_type: str, entity_id: str,
                           entity_version: int) -> int:
    removed = conn.execute(
        "DELETE FROM sync_entity_sources WHERE owner_id=? AND entity_type=?"
        " AND entity_id=? AND entity_version=?",
        (owner_id, entity_type, entity_id, int(entity_version)),
    ).rowcount
    _delete_version_refs(
        conn,
        owner_id=owner_id,
        entity_type=entity_type,
        entity_id=entity_id,
        entity_version=int(entity_version),
    )
    return int(removed or 0)


def reclaim_entity_detail_versions(conn: Any, *, owner_id: str, entity_type: str,
                                   entity_id: str,
                                   limit: int | None = None) -> int:
    """实体进入新版本后回收该实体无引用的旧版本详情副本。

    在当前业务事务内调用（新变化/新投影已落库之后），因此“刚登记的版本”
    一定被引用、不会被误删；90 天窗口内仍有变化记录的旧版本继续保留。

    候选**本身就是有界的**：先按 ``entity_version`` 升序取至多
    ``MAX_ENTITY_RECLAIM_ROWS`` 个版本行，再在这批候选里做引用过滤——不是先
    按引用全扫实体历史、只用 LIMIT 限制命中数。多出来的版本不在这里续扫：
    它们要么仍被日志/快照引用（引用消失时由整组淘汰/副本删除事件精确登记），
    要么是 bootstrap 基线捕获的当前版本（下一次写就落在窗口内）。因此单次写区
    的 SQL 工作与实体历史长度无关，也不再按实体全部历史做无界队列入队。
    """
    max_rows = MAX_ENTITY_RECLAIM_ROWS if limit is None else max(1, int(limit))
    window = conn.execute(
        "SELECT d.entity_version FROM sync_entity_details d"
        " WHERE d.owner_id=? AND d.entity_type=? AND d.entity_id=?"
        " ORDER BY d.entity_version LIMIT ?",
        (owner_id, entity_type, entity_id, max_rows),
    ).fetchall()
    removed = 0
    for row in window:
        entity_version = int(row["entity_version"])
        if not _detail_is_unreferenced(
            conn,
            owner_id=owner_id,
            entity_type=entity_type,
            entity_id=entity_id,
            entity_version=entity_version,
        ):
            continue
        _delete_detail_sources(
            conn,
            owner_id=owner_id,
            entity_type=entity_type,
            entity_id=entity_id,
            entity_version=entity_version,
        )
        removed += int(conn.execute(
            "DELETE FROM sync_entity_details WHERE owner_id=? AND entity_type=?"
            " AND entity_id=? AND entity_version=?",
            (owner_id, entity_type, entity_id, entity_version),
        ).rowcount or 0)
    return removed


def queue_change_group_candidates(conn: Any, *, owner_id: str, group_id: str) -> int:
    """日志整组淘汰前，把它涉及过的版本登记为 GC 候选。

    失去日志引用只可能发生在被淘汰的那些行上，因此不需要每轮全表扫描详情；
    淘汰前按 ``group_id`` 精确登记，维护轮再逐条复核引用是否真的都没了。
    """
    return int(conn.execute(
        "INSERT OR IGNORE INTO sync_gc_candidates("
        " owner_id, entity_type, entity_id, entity_version)"
        " SELECT DISTINCT c.owner_id, c.entity_type, c.entity_id, c.entity_version"
        " FROM sync_changes c"
        " WHERE c.owner_id=? AND c.group_id=?"
        # 当前投影版本一定仍被引用：不必入队，否则大组淘汰后队列里全是“确定
        # 还要保留”的当前版本，白占维护轮预算。旧版本的引用消失由写区单实体
        # 回收（见 ``reclaim_entity_detail_versions``）或当前投影替换/删除时的
        # 释放登记（见 ``queue_projection_release_candidate``）处理。
        " AND NOT EXISTS (SELECT 1 FROM sync_projection p"
        "  WHERE p.owner_id=c.owner_id AND p.entity_type=c.entity_type"
        "   AND p.entity_id=c.entity_id AND p.entity_version=c.entity_version)",
        (owner_id, group_id),
    ).rowcount or 0)


def queue_projection_release_candidate(conn: Any, *, owner_id: str, entity_type: str,
                                       entity_id: str, entity_version: int) -> int:
    """当前投影被替换/移除时，精确登记**前一固定版本**的引用释放事件。

    日志整组淘汰会跳过“仍是当前投影”的版本（见
    ``queue_change_group_candidates``），而写区回收只覆盖实体最早的有界窗口：
    如果前一版本在它仍是当前投影时日志连同它的事务组被清掉（同组的别的来源
    被 purge），它退出当前投影后就再没有任何事件能发现它——队列/窗口都不会再
    见到这个固定版本。因此在替换/删除当前投影的**同一事务**里显式登记它。

    登记是 O(1)（详情主键命中）且有界的：只有该版本的详情仍存在、并且按当前
    真实引用谓词确实已无引用时才入队。仍被保留窗口内的变化日志、有效快照固定
    副本或嵌套引用保护的版本继续保持原 bytes，由各自真实的释放事件负责。
    """
    version = int(entity_version)
    if version <= 0:
        return 0
    return int(conn.execute(
        "INSERT OR IGNORE INTO sync_gc_candidates("
        " owner_id, entity_type, entity_id, entity_version)"
        " SELECT d.owner_id, d.entity_type, d.entity_id, d.entity_version"
        " FROM sync_entity_details d"
        " WHERE d.owner_id=? AND d.entity_type=? AND d.entity_id=?"
        " AND d.entity_version=? AND " + _unreferenced_sql_for(conn, "d"),
        (owner_id, entity_type, entity_id, version),
    ).rowcount or 0)


# —— current 版本的预期详情字节事实（迁移 15 / spec §21.6–§21.7） ——————
#
# 稀疏快照不复制正文：读页与 complete 需要在不回读业务 latest 的前提下知道
# “H 时这个 current 版本有没有详情、多少字节”。``sync_entity_details`` 的当前
# 行在注册之后可能被维护/主动清除/失效路径删掉；只看该行会把“当时有、后来
# 丢了”静默当成“本来就没有”（root 独审反例：删除固定版本详情行后 complete
# 仍成功）。迁移 15 的窄 runtime 表把这一事实与 current 投影同事务保存。
#
# 不变量（读侧依赖）：
# - 每个 ``sync_projection`` 行有且只有一行**同版本**的预期；
# - 写入口（``SyncJournal.record`` / bootstrap 的 ``baseline``）在写入/替换/
#   删除投影的同一事务维护；
# - 首次迁移与备份恢复各回填一次；普通重启保留，不在启动时重扫。
#
# 事实缺失或版本错配不能退化成 0：那是“元数据丢了”，必须让业务回滚或让
# complete 失败关闭。


class DetailExpectationError(RuntimeError):
    """current 版本的预期详情事实缺失/错配（必须回滚调用方业务事务）。"""


def detail_expectations_available(conn: Any) -> bool:
    """迁移 15 的预期详情表是否已建。

    历史迁移切片没有这张表：此时稀疏存储本身不可用（``create_snapshot`` 退回
    物化），这里只作兼容判断，不隐式建表。探测本身失败（中断/IO/损坏）向
    调用方传播，不能把“查不了”当成“没有表”而静默少记事实。
    """
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_detail_expectations'"
    ).fetchone() is not None


def expected_detail_bytes(conn: Any, *, owner_id: str, entity_type: str,
                          entity_id: str, entity_version: int) -> int:
    """读取 current 版本登记时的预期详情字节（缺失/错配明确失败）。"""
    row = conn.execute(
        "SELECT entity_version, detail_bytes FROM sync_detail_expectations"
        " WHERE owner_id=? AND entity_type=? AND entity_id=?",
        (owner_id, entity_type, entity_id),
    ).fetchone()
    if row is None:
        raise DetailExpectationError(
            f"当前投影缺少预期详情元数据：{entity_type}/{entity_id}"
        )
    if int(row["entity_version"]) != int(entity_version):
        raise DetailExpectationError(
            f"预期详情元数据版本与当前投影不一致：{entity_type}/{entity_id}"
        )
    return int(row["detail_bytes"] or 0)


def current_detail_bytes(conn: Any, *, owner_id: str, entity_type: str,
                         entity_id: str, entity_version: int) -> int:
    """current 版本“有没有外置详情”的权威事实。

    迁移 15 已应用时必须走预期表（缺失/错配抛 ``DetailExpectationError``，让
    调用方的业务事务回滚或让 complete 失败）；历史切片没有表时退回直接读
    固定版本详情，保持旧库可建物化快照。
    """
    if detail_expectations_available(conn):
        return expected_detail_bytes(
            conn,
            owner_id=owner_id,
            entity_type=entity_type,
            entity_id=entity_id,
            entity_version=int(entity_version),
        )
    row = conn.execute(
        "SELECT detail_bytes FROM sync_entity_details"
        " WHERE owner_id=? AND entity_type=? AND entity_id=? AND entity_version=?",
        (owner_id, entity_type, entity_id, int(entity_version)),
    ).fetchone()
    return int(row["detail_bytes"] or 0) if row is not None else 0


def set_detail_expectation(conn: Any, *, owner_id: str, entity_type: str,
                           entity_id: str, entity_version: int,
                           detail_bytes: int) -> None:
    """与 current 投影写入/替换同事务登记预期事实（O(1) 主键 upsert）。"""
    if not detail_expectations_available(conn):
        return
    conn.execute(
        "INSERT INTO sync_detail_expectations("
        " owner_id, entity_type, entity_id, entity_version, detail_bytes"
        ") VALUES (?,?,?,?,?)"
        " ON CONFLICT(owner_id, entity_type, entity_id) DO UPDATE SET"
        " entity_version=excluded.entity_version,"
        " detail_bytes=excluded.detail_bytes",
        (owner_id, entity_type, entity_id, int(entity_version), int(detail_bytes)),
    )


def clear_detail_expectation(conn: Any, *, owner_id: str, entity_type: str,
                            entity_id: str) -> None:
    """current 投影被删除（或详情被主动清除、随后没有投影）时同事务删除事实。"""
    if not detail_expectations_available(conn):
        return
    conn.execute(
        "DELETE FROM sync_detail_expectations"
        " WHERE owner_id=? AND entity_type=? AND entity_id=?",
        (owner_id, entity_type, entity_id),
    )


def rebuild_detail_expectations(conn: Any) -> int:
    """备份恢复后一次性重建：持久投影 + 固定版本详情 → 预期字节。

    恢复已经在同一事务里清空全部 runtime 表，这里只从**持久**来源重建；与
    嵌套引用重建/GC 登记同事务，中断整体回滚，下次恢复重试。旧版本详情已经
    缺失的行只能记 0（恢复时没有更早的事实），恢复之后任何缺失/错配都由读侧
    失败关闭，不再静默当成“本来没有详情”。
    """
    if not detail_expectations_available(conn):
        return 0
    conn.execute("DELETE FROM sync_detail_expectations")
    return int(conn.execute(
        "INSERT INTO sync_detail_expectations("
        " owner_id, entity_type, entity_id, entity_version, detail_bytes"
        ")"
        " SELECT p.owner_id, p.entity_type, p.entity_id, p.entity_version,"
        " COALESCE(d.detail_bytes, 0)"
        " FROM sync_projection p"
        " LEFT JOIN sync_entity_details d"
        "  ON d.owner_id=p.owner_id AND d.entity_type=p.entity_type"
        "  AND d.entity_id=p.entity_id AND d.entity_version=p.entity_version"
    ).rowcount or 0)


# —— 稀疏快照的写前副本（迁移 14 / spec §4–§8） ————————————————————
#
# 稀疏快照不在登记时复制整份投影：业务第一次改动某身份前，这里把该身份在 H
# 时的**旧同步状态**冻结成一行写前副本。旧状态只从 ``sync_projection``（当前
# 投影）与 ``sync_entity_registry.tombstone_json``（永久无正文墓碑）读取，绝不
# 回读业务 latest——那时业务行可能已经被本事务覆盖。
#
# 资格只看：同 owner、同 epoch、状态 open/complete、未过期。**不按
# H>=cursor_floor 过滤**：旧页仍可读，H 低于 floor 也必须继续冻结（complete 时
# 再明确要求重建，不能因此丢掉固定 H 的旧状态）。
#
# 同一父里的同一身份只写第一次（``INSERT OR IGNORE``）：同组多次触达、先改后改
# 都不得覆盖，两个快照各自保留各自的 H 旧态。写入与业务/日志/详情同事务，
# 任何失败（含嵌套 savepoint 回滚）一起回滚。
_READABLE_SPARSE_PARENTS_SQL = (
    "SELECT s.snapshot_id FROM sync_snapshots s"
    " WHERE s.owner_id=? AND s.status IN ('open','complete')"
    " AND s.expires_at>? AND s.epoch=? AND s.storage_kind='sparse'"
    " ORDER BY s.created_at, s.snapshot_id"
)


def capture_preimages(
    conn: Any,
    *,
    owner_id: str,
    epoch: str,
    entity_type: str,
    entity_id: str,
    captured_at: str,
) -> int:
    """为仍可读的稀疏父冻结该身份在 H 时的旧状态；返回新写入行数。

    必须在参数/版本校验之后、旧同步投影被覆盖或私密详情被清除之前调用
    （见 ``SyncJournal.record``）。旧状态的三条分支：

    - ``active``：H 时存在当前投影，保存旧 outerV/内联投影/hash 与外置详情
      字节提示（不复制正文）；
    - ``deleted``：H 时只剩永久墓碑，保存无正文删除证明；
    - ``absent``：H 时既无投影也无墓碑（H 之后新建），只记录“当时不存在”。

    detail_bytes 不是“现在能不能读到该行”，而是**current 版本登记时就已确定的
    事实**（迁移 15 的预期表）：该行随后被维护/主动清除删除时，写前副本仍保留
    真实字节数，complete 据此失败关闭。迁移 15 已应用而预期缺失/版本错配时抛
    ``DetailExpectationError``，让调用方的业务事务一起回滚（不能悄悄把有待验证
    正文的身份捕获成 0）。历史切片没有迁移 15 的表时退回直接读固定版本详情，
    缺失即 0：那时没有更早的事实来源，且稀疏存储未启用。
    """
    if not preimages_available(conn):
        return 0
    parents = conn.execute(
        _READABLE_SPARSE_PARENTS_SQL, (owner_id, captured_at, epoch)
    ).fetchall()
    if not parents:
        return 0
    projection = conn.execute(
        "SELECT p.entity_version, p.projection_json, p.projection_hash"
        " FROM sync_projection p"
        " WHERE p.owner_id=? AND p.entity_type=? AND p.entity_id=?",
        (owner_id, entity_type, entity_id),
    ).fetchone()
    tombstone = None
    if projection is None:
        tombstone = conn.execute(
            "SELECT entity_version, tombstone_json FROM sync_entity_registry"
            " WHERE owner_id=? AND entity_type=? AND entity_id=?",
            (owner_id, entity_type, entity_id),
        ).fetchone()
    if projection is not None:
        detail_bytes = current_detail_bytes(
            conn,
            owner_id=owner_id,
            entity_type=entity_type,
            entity_id=entity_id,
            entity_version=int(projection["entity_version"]),
        )
        values: tuple[Any, ...] = (
            "active",
            int(projection["entity_version"]),
            projection["projection_json"],
            projection["projection_hash"],
            None,
            detail_bytes,
        )
    elif tombstone is not None and tombstone["tombstone_json"]:
        values = (
            "deleted",
            int(tombstone["entity_version"]),
            None,
            None,
            tombstone["tombstone_json"],
            0,
        )
    else:
        values = ("absent", None, None, None, None, 0)
    inserted = 0
    for parent in parents:
        # 只忽略已冻结的身份；约束失败必须让业务回滚，不能悄悄漏掉旧状态。
        inserted += int(conn.execute(
            "INSERT INTO sync_snapshot_preimages("
            " snapshot_id, entity_type, entity_id, image_kind, entity_version,"
            " projection_json, projection_hash, tombstone_json, detail_bytes, captured_at"
            ") VALUES (?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(snapshot_id, entity_type, entity_id) DO NOTHING",
            (parent["snapshot_id"], entity_type, entity_id, *values, captured_at),
        ).rowcount or 0)
    return inserted


def queue_preimage_detail_candidates(conn: Any, *, owner_id: str,
                                     keys: Iterable[tuple[str, str, int]]) -> int:
    """把给定的写前副本活动键登记为有界 GC 候选（与删除使用同一键集）。

    只要该版本不再是当前投影版本，删除副本后它就可能失去最后一个引用；仍然
    是当前投影的版本不需要入队（当前投影会继续保护它的详情）。
    """
    count = 0
    for entity_type, entity_id, entity_version in keys:
        count += int(conn.execute(
            "INSERT OR IGNORE INTO sync_gc_candidates("
            " owner_id, entity_type, entity_id, entity_version)"
            " SELECT ?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM sync_projection p"
            "  WHERE p.owner_id=? AND p.entity_type=? AND p.entity_id=?"
            "   AND p.entity_version=?)",
            (
                owner_id, entity_type, entity_id, int(entity_version),
                owner_id, entity_type, entity_id, int(entity_version),
            ),
        ).rowcount or 0)
    return count


def purge_preimages(conn: Any, *, owner_id: str,
                    identities: Iterable[tuple[str, str]]) -> int:
    """主动清除：在**同一次业务事务**里删光这些身份的全部写前副本。

    来源闭包内的旧正文必须先清副本、再登记后续墓碑；否则下一次 journal 捕获
    会从已经“失效但仍能读到”的副本重新把旧态写回来（§17 的第三个负控）。
    先按真实键集登记 GC 候选（它们可能持有旧详情最后一个引用），再删行。
    """
    if not preimages_available(conn) or not identities:
        return 0
    removed = 0
    for entity_type, entity_id in sorted(set(identities)):
        keys = [
            (row["entity_type"], row["entity_id"], int(row["entity_version"]))
            for row in conn.execute(
                "SELECT p.entity_type, p.entity_id, p.entity_version"
                " FROM sync_snapshot_preimages p"
                " JOIN sync_snapshots s ON s.snapshot_id=p.snapshot_id"
                " WHERE s.owner_id=? AND p.entity_type=? AND p.entity_id=?"
                " AND p.image_kind='active' AND p.detail_bytes>0",
                (owner_id, entity_type, entity_id),
            ).fetchall()
        ]
        queue_preimage_detail_candidates(conn, owner_id=owner_id, keys=keys)
        removed += int(conn.execute(
            "DELETE FROM sync_snapshot_preimages"
            " WHERE entity_type=? AND entity_id=?"
            " AND snapshot_id IN (SELECT snapshot_id FROM sync_snapshots WHERE owner_id=?)",
            (entity_type, entity_id, owner_id),
        ).rowcount or 0)
    return removed


def queue_snapshot_candidates(conn: Any, *, owner_id: str, snapshot_id: str) -> int:
    """快照副本（整份）物理删除前，把带详情引用的版本登记为 GC 候选。

    整份删除（create 的名额淘汰）在 SQL 里一次入队，不把实体身份读进 Python；
    分批清理用下面的键集版本。
    """
    return int(conn.execute(
        "INSERT OR IGNORE INTO sync_gc_candidates("
        " owner_id, entity_type, entity_id, entity_version)"
        " SELECT DISTINCT ?, i.entity_type, i.entity_id, i.entity_version"
        " FROM sync_snapshot_items i"
        " WHERE i.snapshot_id=? AND i.detail_bytes>0"
        " AND NOT EXISTS (SELECT 1 FROM sync_projection p"
        "  WHERE p.owner_id=? AND p.entity_type=i.entity_type"
        "   AND p.entity_id=i.entity_id AND p.entity_version=i.entity_version)",
        (owner_id, snapshot_id, owner_id),
    ).rowcount or 0)


def queue_snapshot_preimage_candidates(conn: Any, *, owner_id: str,
                                       snapshot_id: str) -> int:
    """快照副本（整份）物理删除前，把写前副本里的活动版本登记为 GC 候选。"""
    if not preimages_available(conn):
        return 0
    return int(conn.execute(
        "INSERT OR IGNORE INTO sync_gc_candidates("
        " owner_id, entity_type, entity_id, entity_version)"
        " SELECT DISTINCT ?, p.entity_type, p.entity_id, p.entity_version"
        " FROM sync_snapshot_preimages p"
        " WHERE p.snapshot_id=? AND p.image_kind='active' AND p.detail_bytes>0"
        " AND NOT EXISTS (SELECT 1 FROM sync_projection c"
        "  WHERE c.owner_id=? AND c.entity_type=p.entity_type"
        "   AND c.entity_id=p.entity_id AND c.entity_version=p.entity_version)",
        (owner_id, snapshot_id, owner_id),
    ).rowcount or 0)


def queue_snapshot_item_detail_candidates(conn: Any, *, owner_id: str,
                                        keys: Iterable[tuple[str, str, int]]) -> int:
    """把给定的物化副本行身份登记为 GC 候选（与分批删除使用同一键集）。

    有界清理每次只删一批：入队必须只针对本批键（而不是整份快照），否则队列
    会被还没删的行挤满，也不满足“同一键集入队及删除”。
    """
    count = 0
    for entity_type, entity_id, entity_version in keys:
        count += int(conn.execute(
            "INSERT OR IGNORE INTO sync_gc_candidates("
            " owner_id, entity_type, entity_id, entity_version)"
            " SELECT ?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM sync_projection p"
            "  WHERE p.owner_id=? AND p.entity_type=? AND p.entity_id=?"
            "   AND p.entity_version=?)",
            (
                owner_id, entity_type, entity_id, int(entity_version),
                owner_id, entity_type, entity_id, int(entity_version),
            ),
        ).rowcount or 0)
    return count


def queue_all_details(conn: Any) -> int:
    """把现有全部详情登记为 GC 候选（迁移/恢复后一次，随后按预算收敛）。

    迁移与恢复都没有 Python 侧“谁刚失去引用”的事件，只能整体登记；队列只做
    ``INSERT OR IGNORE``，每轮复核的是真实引用而不是盲删。
    """
    return int(conn.execute(
        "INSERT OR IGNORE INTO sync_gc_candidates("
        " owner_id, entity_type, entity_id, entity_version)"
        " SELECT owner_id, entity_type, entity_id, entity_version FROM sync_entity_details"
    ).rowcount or 0)


def pending_detail_candidates(conn: Any, *, owner_id: str) -> bool:
    """是否还有未处理完的 GC 候选（维护准入门槛与 ``more_work`` 共用）。"""
    return conn.execute(
        "SELECT 1 FROM sync_gc_candidates WHERE owner_id=? LIMIT 1", (owner_id,)
    ).fetchone() is not None


def reclaim_unreferenced_details(conn: Any, *, owner_id: str, limit: int) -> tuple[int, int]:
    """有界回收无引用详情副本：只处理**已登记候选**，单轮最多 ``limit`` 条。

    候选来自日志整组淘汰/快照物理删除/单实体写区回收/迁移与恢复的一次性登记；
    每条候选在这里重新复核四条真实引用，命中才删除详情与来源边/嵌套引用。
    单轮工作量 = ``limit`` 次主键命中（每个候选在详情主键上 O(1) 判定），与详情
    总量无关；未处理完的候选留在队列里，由下一次维护继续（维持门槛与
    ``more_work`` 都看队列）。

    返回 ``(删除的详情行数, 删除的来源边行数)``。
    """
    has_preimages = preimages_available(conn)
    rows = conn.execute(
        "SELECT c.entity_type, c.entity_id, c.entity_version,"
        " (" + _unreferenced_sql("c", preimages=has_preimages) + ") AS unreferenced"
        " FROM sync_gc_candidates c WHERE c.owner_id=?"
        " ORDER BY c.entity_type, c.entity_id, c.entity_version LIMIT ?",
        (owner_id, max(1, int(limit))),
    ).fetchall()
    removed_details = 0
    removed_sources = 0
    for row in rows:
        entity_type = row["entity_type"]
        entity_id = row["entity_id"]
        entity_version = int(row["entity_version"])
        unreferenced = bool(row["unreferenced"])
        if not unreferenced:
            # 批次开始时的预计算值可能已过时：同批更早的候选刚删掉了指向本
            # 候选的最后一条嵌套引用（源详情与 ref 行随详情一起删）。此时必须
            # 按当前真实引用再判一次，否则目标会因为旧的 “被引用” 结果出队而
            # 永久漏回收（它自己不再有任何日志/快照/同实体写事件）。
            unreferenced = _detail_is_unreferenced(
                conn,
                owner_id=owner_id,
                entity_type=entity_type,
                entity_id=entity_id,
                entity_version=entity_version,
                preimages=has_preimages,
            )
        if unreferenced:
            removed_sources += _delete_detail_sources(
                conn,
                owner_id=owner_id,
                entity_type=entity_type,
                entity_id=entity_id,
                entity_version=entity_version,
            )
            removed_details += conn.execute(
                "DELETE FROM sync_entity_details WHERE owner_id=? AND entity_type=?"
                " AND entity_id=? AND entity_version=?",
                (owner_id, entity_type, entity_id, entity_version),
            ).rowcount
        conn.execute(
            "DELETE FROM sync_gc_candidates WHERE owner_id=? AND entity_type=?"
            " AND entity_id=? AND entity_version=?",
            (owner_id, entity_type, entity_id, entity_version),
        )
    return removed_details, removed_sources


def nested_detail_refs(projection: Any, *, entity_type: str, entity_id: str,
                       entity_version: int) -> list[tuple[str, str, int]]:
    """wire 投影里指向**其它**固定版本详情的引用（当前只有 candidate.item_ref）。

    自身版本引用（``body_ref``/``record_ref``/``answer_ref``/``payload_ref``/
    ``prompt_ref``）不登记：目标就是本行自己，登记只会让它永远“被引用”。
    只认真正可解析的详情 ref（``d.`` 前缀），来源 ID/下载地址不受影响。
    """
    if not isinstance(projection, dict):
        return []
    refs: set[tuple[str, str, int]] = set()
    for field in DETAIL_REF_FIELDS:
        value = projection.get(field)
        if not isinstance(value, str) or not value.startswith(_DETAIL_REF_PREFIX):
            continue
        try:
            ref_type, ref_id, ref_version = parse_detail_ref(value)
        except ValueError:
            continue
        if (
            ref_type == entity_type
            and ref_id == entity_id
            and ref_version == int(entity_version)
        ):
            continue
        refs.add((ref_type, ref_id, int(ref_version)))
    return sorted(refs)


def store_nested_detail_refs(conn: Any, *, owner_id: str, entity_type: str, entity_id: str,
                             entity_version: int, projection: Any,
                             captured_at: str) -> int:
    """登记该冻结版本投影里的跨实体详情引用（与版本详情同生共死）。"""
    conn.execute(
        "DELETE FROM sync_detail_refs WHERE owner_id=? AND source_type=?"
        " AND source_id=? AND source_version=?",
        (owner_id, entity_type, entity_id, int(entity_version)),
    )
    return _insert_nested_detail_refs(
        conn,
        owner_id=owner_id,
        entity_type=entity_type,
        entity_id=entity_id,
        entity_version=int(entity_version),
        projection=projection,
        captured_at=captured_at,
    )


def _insert_nested_detail_refs(conn: Any, *, owner_id: str, entity_type: str,
                               entity_id: str, entity_version: int, projection: Any,
                               captured_at: str) -> int:
    """只登记不清理的分支，供一次性重建把多份冻结来源并成并集。"""
    refs = nested_detail_refs(
        projection,
        entity_type=entity_type,
        entity_id=entity_id,
        entity_version=int(entity_version),
    )
    for ref_type, ref_id, ref_version in refs:
        conn.execute(
            "INSERT OR IGNORE INTO sync_detail_refs("
            " owner_id, source_type, source_id, source_version,"
            " ref_type, ref_id, ref_version, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                owner_id,
                entity_type,
                entity_id,
                int(entity_version),
                ref_type,
                ref_id,
                int(ref_version),
                captured_at,
            ),
        )
    return len(refs)


def rebuild_nested_detail_refs(conn: Any) -> int:
    """从**冻结**来源重建嵌套引用（迁移/初次启动与备份恢复后各一次）。

    ``sync_detail_refs`` 是运行时派生状态：恢复前会被清空，迁移 9 之前也没有
    它。冻结投影的事实来源有三份（迁移 14 起再加写前副本），都必须扫：

    - ``sync_projection``：当前读模型里的固定版本投影；
    - ``sync_changes``：保留窗口内仍可下发的变化组投影；
    - ``sync_snapshot_items`` + ``sync_snapshots``：**还有子行**的快照副本冻结
      投影。直升级时一个旧 candidate 版本可能只被快照副本持有，它内联的
      ``item_ref`` 不在当前投影/保留日志里；不扫快照就会让目标版本被迁移的
      全量 GC 队列回收；

      这里**不按父 status/TTL 过滤**：保护依据是子行仍然物理存在（与
      ``_snapshot_ref`` 一致）。父登记已过期但子行还没排空时，旧 candidate
      的嵌套 ``item_ref`` 仍必须保护旧 item 版本；按父 TTL 过滤会让重启重建
      丢掉它，随后 GC 把仍被冻结副本引用的旧版本删掉（root 独审 materialized
      反例）。最后一次引用随子行删除而消失，收敛仍然成立；
    - ``sync_snapshot_preimages``：稀疏快照的写前副本（迁移 14），不管父登记
      是否仍可读——子行还在就仍保护旧版本。

    投影被省略（>64 KiB）的行既不携带也不下发 ``item_ref``，因此不需要保护
    目标版本。多个来源对同一源版本的引用取**并集**（``INSERT OR IGNORE`` 且
    不在单源处删除），避免后扫到的冻结形状覆盖前一份。
    """
    conn.execute("DELETE FROM sync_detail_refs")
    total = 0
    sources: list[tuple[str, tuple[Any, ...]]] = [
        (
            "SELECT owner_id, entity_type, entity_id, entity_version, projection_json,"
            " updated_at AS seen_at FROM sync_projection WHERE projection_json IS NOT NULL",
            (),
        ),
        (
            "SELECT owner_id, entity_type, entity_id, entity_version, projection_json,"
            " committed_at AS seen_at FROM sync_changes WHERE projection_json IS NOT NULL",
            (),
        ),
        (
            "SELECT s.owner_id, i.entity_type, i.entity_id, i.entity_version,"
            " i.projection_json, s.created_at AS seen_at"
            " FROM sync_snapshot_items i"
            " JOIN sync_snapshots s ON s.snapshot_id=i.snapshot_id"
            " WHERE i.projection_json IS NOT NULL",
            (),
        ),
    ]
    if preimages_available(conn):
        # 迁移 14 的写前副本是第四种冻结来源：一个旧 candidate 版本可能只被
        # 未删除的写前副本持有（当前投影/日志/物化副本都已不在），重启重建
        # 时必须照样登记它的 ``item_ref``，否则目标旧 item 版本会被当成无引用
        # 回收（§13 重启反例）。不按父 status/TTL 过滤：子行只要还在，就在保护
        # 范围里；父被物理回收时子行先于父按同一事务删除。
        sources.append(
            (
                "SELECT s.owner_id, p.entity_type, p.entity_id, p.entity_version,"
                " p.projection_json, p.captured_at AS seen_at"
                " FROM sync_snapshot_preimages p"
                " JOIN sync_snapshots s ON s.snapshot_id=p.snapshot_id"
                " WHERE p.image_kind='active' AND p.projection_json IS NOT NULL",
                (),
            )
        )
    for query, params in sources:
        for row in conn.execute(query, params):
            total += _insert_nested_detail_refs(
                conn,
                owner_id=row["owner_id"],
                entity_type=row["entity_type"],
                entity_id=row["entity_id"],
                entity_version=int(row["entity_version"]),
                projection=_json(row["projection_json"], None),
                captured_at=str(row["seen_at"]),
            )
    return total


def nested_refs_ready(conn: Any) -> bool:
    """一次性引用重建是否已完成（迁移 10 的 runtime 完成标记）。

    不能把“迁移 9 已记录”当作“Python 回填已成功”：两者不是同一个原子完成点。
    标记缺失（包括尚未建表的旧库）时返回 False，破坏性 GC 不得运行。
    """
    try:
        row = conn.execute(
            "SELECT value FROM sync_runtime_state WHERE key=?", (NESTED_REFS_STATE_KEY,)
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    return row is not None and str(row[0]) == "1"


def nested_refs_available(conn: Any) -> bool:
    """派生引用索引与完成标记表都已存在（迁移 9/10 已应用）。

    未应用这两条迁移的库（例如按历史切片构造的 v6 源库、其他模块的迁移失败
    用例）没有派生状态可重建，也不应在这里隐式建表：由迁移负责建表，这里只
    判断能否安全回填。
    """
    try:
        for table in ("sync_detail_refs", "sync_runtime_state"):
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if row is None:
                return False
    except sqlite3.OperationalError:
        return False
    return True


def mark_nested_refs_ready(conn: Any, *, now: str) -> None:
    """在重建引用的**同一事务**里写下完成标记。"""
    conn.execute(
        "INSERT INTO sync_runtime_state(key, value, updated_at) VALUES (?,?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (NESTED_REFS_STATE_KEY, "1", now),
    )


def item_ref(conn: Any, owner_id: str, entity_id: str, entity_type: str) -> str | None:
    row = conn.execute(
        "SELECT entity_version FROM sync_entity_registry"
        " WHERE owner_id=? AND entity_type=? AND entity_id=? AND lifecycle<>'deleted'",
        (owner_id, entity_type, entity_id),
    ).fetchone()
    if not row:
        return None
    return make_detail_ref(entity_type, entity_id, int(row["entity_version"]))


# —— 详情 + 冻结状态 → wire 投影 ——————————————————————————————


def projection_from_detail(
    detail: dict[str, Any] | None,
    *,
    entity_type: str,
    entity_id: str,
    entity_version: int,
    lifecycle: str,
) -> dict[str, Any] | None:
    """仅凭固定版本详情重建完整逻辑 wire 投影（complete 副本校验用）。

    只覆盖投影不依赖登记生命周期的类（快照副本行的 ``lifecycle`` 列是
    “active/墓碑”副本状态，不是登记时的实体生命周期）；返回 ``None`` 表示该类
    必须保留登记时冻结的状态，不能靠猜生命周期重建。复用与
    :func:`build_wire_projection` 相同的字段口径，不引入第二套投影：

    - diary：日期/generation/withdrawn 都在详情里；
    - draft：body/draft_version/accepted_spans 都是注册时冻结的；
    - revision：revision_no/body_hash/template_version 都是不可变行字段。

    judgment_case/question 的投影状态由登记生命周期决定，personal_item 的
    ``source_state``/``export_eligible`` 可能来自登记 hint，candidate 的
    ``item_ref`` 指向当前 registry，因此这些类不能仅凭详情重建。
    """
    if detail is None or lifecycle == "deleted":
        return None
    ref = make_detail_ref(entity_type, entity_id, int(entity_version))

    if entity_type == "diary":
        return {
            "entity_type": "diary",
            "diary_date": detail.get("diary_date"),
            "diary_version": int(entity_version),
            "diary_generation": int(detail.get("diary_generation") or 1),
            "withdrawn": bool(detail.get("withdrawn")),
        }

    if entity_type == "draft":
        return {
            "entity_type": "draft",
            "body": detail.get("body") or "",
            "draft_version": int(detail.get("draft_version") or 0),
            "accepted_spans": list(detail.get("accepted_spans") or []),
        }

    if entity_type == "revision":
        return {
            "entity_type": "revision",
            "revision_no": int(detail.get("revision_no") or 0),
            "body_hash": detail.get("body_hash"),
            "template_version": detail.get("template_version"),
            "body_ref": ref,
        }

    return None


def build_wire_projection(
    conn: Any,
    *,
    owner_id: str,
    entity_type: str,
    entity_id: str,
    entity_version: int,
    lifecycle: str,
    detail: dict[str, Any] | None,
    hint: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """按 §13.1 构造完整逻辑 wire 投影（未做 64 KiB 省略）。

    delete 没有投影；其余状态（含来源失效）都必须给出状态投影，不能返回 null
    让客户端跳过状态 guard。可变状态只从本次登记冻结的 hint/业务行取，绝不回读
    latest。
    """
    hint = hint or {}
    ref = make_detail_ref(entity_type, entity_id, int(entity_version))
    if lifecycle == "deleted":
        return None

    if entity_type == "diary":
        diary_date = hint.get("diary_date")
        generation = hint.get("diary_generation")
        withdrawn = hint.get("withdrawn")
        if diary_date is None or generation is None or withdrawn is None:
            row = conn.execute(
                "SELECT diary_date, withdrawn FROM diaries WHERE id=?", (entity_id,)
            ).fetchone()
            if row is None:
                return None
            diary_date = diary_date if diary_date is not None else row["diary_date"]
            generation = (
                generation
                if generation is not None
                else _date_generation(conn, owner_id, row["diary_date"])
            )
            withdrawn = withdrawn if withdrawn is not None else bool(row["withdrawn"])
        return {
            "entity_type": "diary",
            "diary_date": diary_date,
            "diary_version": int(entity_version),
            "diary_generation": int(generation),
            "withdrawn": bool(withdrawn),
        }

    if entity_type == "draft":
        version = hint.get("draft_version")
        body = hint.get("body")
        spans = None
        if detail is not None:
            version = detail.get("draft_version", version)
            body = detail.get("body", body)
            spans = detail.get("accepted_spans")
        if version is None or body is None or spans is None:
            row = conn.execute(
                "SELECT draft_version, body, accepted_spans_json FROM diary_drafts"
                " WHERE diary_id=?",
                (entity_id,),
            ).fetchone()
            if row is None:
                return None
            version = version if version is not None else row["draft_version"]
            body = body if body is not None else (row["body"] or "")
            if spans is None:
                # 业务列是草稿来源的权威值；不读 hint 里的旧 accepted_spans。
                spans = decode_wire_spans(row["accepted_spans_json"])
        return {
            "entity_type": "draft",
            "body": body,
            "draft_version": int(version),
            "accepted_spans": list(spans),
        }

    if entity_type == "revision":
        revision_no = hint.get("revision_no")
        body_hash = hint.get("body_hash")
        template_version = hint.get("template_version")
        if detail is not None:
            revision_no = detail.get("revision_no", revision_no)
            body_hash = detail.get("body_hash", body_hash)
            template_version = detail.get("template_version", template_version)
        if revision_no is None or body_hash is None or template_version is None:
            row = conn.execute(
                "SELECT revision_no, body_hash, template_version FROM diary_revisions WHERE id=?",
                (entity_id,),
            ).fetchone()
            if row is None:
                return None
            revision_no = revision_no if revision_no is not None else row["revision_no"]
            body_hash = body_hash if body_hash is not None else row["body_hash"]
            template_version = (
                template_version if template_version is not None else row["template_version"]
            )
        return {
            "entity_type": "revision",
            "revision_no": int(revision_no),
            "body_hash": body_hash,
            "template_version": template_version,
            "body_ref": ref,
        }

    if entity_type == "judgment_case":
        case_version = hint.get("case_version")
        source_state = hint.get("source_state")
        if detail is not None:
            case_version = detail.get("case_version", case_version)
        if case_version is None:
            row = conn.execute(
                "SELECT case_version FROM judgment_case_versions WHERE case_id=?"
                " ORDER BY case_version DESC LIMIT 1",
                (entity_id,),
            ).fetchone()
            if row is None:
                return None
            case_version = row["case_version"]
        return {
            "entity_type": "judgment_case",
            "case_version": int(case_version),
            "source_state": "current" if lifecycle == "current" else "invalidated",
            "record_ref": ref,
        }

    if entity_type == "judgment_answer":
        row = conn.execute(
            "SELECT case_id, expected_case_version, payload_json FROM judgment_answers WHERE id=?",
            (entity_id,),
        ).fetchone()
        if row is None:
            return None
        answer = _obj(row["payload_json"]).get("answer")
        if not isinstance(answer, dict):
            return None
        active = lifecycle not in ("invalidated", "deleted")
        return {
            "entity_type": "judgment_answer",
            "answer_version": 1,
            "case_id": row["case_id"],
            "expected_case_version": int(row["expected_case_version"]),
            "question_id": answer.get("question_id"),
            "question_version": answer.get("question_version"),
            "options_version": answer.get("options_version"),
            "state": "active" if active else "invalidated",
            # 失效回答绝不继续携带旧私密 ref。
            "answer_ref": ref if active else None,
        }

    if entity_type == "personal_item":
        item_version = hint.get("item_version")
        status = hint.get("status")
        source_state = hint.get("source_state")
        if detail is not None:
            item_version = detail.get("item_version", item_version)
            status = detail.get("status", status)
        if item_version is None:
            row = conn.execute(
                "SELECT item_version, status FROM dataset_items WHERE id=?", (entity_id,)
            ).fetchone()
            if row is None:
                return None
            item_version = row["item_version"]
            status = status if status is not None else row["status"]
        if source_state is None:
            source_state = (
                "stale"
                if lifecycle == "invalidated"
                else lifecycle if lifecycle in ("superseded", "revoked") else "current"
            )
        export_eligible = hint.get("export_eligible")
        if export_eligible is None:
            export_eligible = detail.get("export_eligible") if detail else False
        return {
            "entity_type": "personal_item",
            "item_version": int(item_version),
            "source_state": source_state,
            "payload_ref": ref,
            "export_eligible": bool(export_eligible),
        }

    if entity_type == "question":
        version = hint.get("question_version")
        state = hint.get("state")
        if detail is not None:
            version = detail.get("question_version", version)
        if version is None:
            row = conn.execute(
                "SELECT question_version FROM questions_v2 WHERE id=?", (entity_id,)
            ).fetchone()
            if row is None:
                return None
            version = row["question_version"]
        if state is None:
            state = lifecycle if lifecycle in ("open", "answered", "skipped") else "skipped"
        return {
            "entity_type": "question",
            "question_version": int(version),
            "state": state,
            "prompt_ref": ref,
        }

    if entity_type == "candidate":
        item = item_ref(conn, owner_id, entity_id, "personal_item")
        return {
            "entity_type": "candidate",
            "candidate_version": int(entity_version),
            "state": lifecycle,
            # accepted 的 item_ref 只是确认后的条目引用，不能顶替候选自身详情。
            "item_ref": item if lifecycle == "accepted" else None,
        }

    if entity_type == "export_file":
        row = conn.execute(
            "SELECT recipe, status, manifest_json, files_json FROM dataset_exports WHERE id=?",
            (entity_id,),
        ).fetchone()
        if row is None:
            return None
        manifest = _obj(row["manifest_json"])
        hashes = manifest.get("file_hashes") if isinstance(manifest.get("file_hashes"), dict) else {}
        files = _obj(row["files_json"])
        content_hash = None
        if len(hashes) == 1 and len(files) == 1:
            content_hash = next(iter(hashes.values()))
        byte_size = None
        if len(files) == 1:
            only = next(iter(files.values()))
            byte_size = len(only.encode("utf-8"))
        recipe = row["recipe"] or ""
        kind = "judgment_package" if recipe.startswith("judgment-export/") else "personal_data"
        return {
            "entity_type": "export_file",
            "export_id": entity_id,
            "kind": kind,
            # 生命周期是本次登记的权威状态：失效登记不能被仍为 succeeded 的
            # 业务行改回 ready（投影状态与变化操作必须一致）。
            "status": (
                "ready"
                if lifecycle != "invalidated" and row["status"] == "succeeded"
                else "invalidated"
            ),
            "content_hash": content_hash,
            "byte_size": byte_size,
        }

    return None


def encode_projection(projection: dict[str, Any] | None, projection_hash: str | None) -> tuple[str | None, str | None]:
    """冻结内联/省略规则：只有完整逻辑投影 ≤64 KiB 才内联。

    返回 ``(projection_json_or_None, projection_hash)``。省略时 projection_hash 仍是
    省略前完整逻辑投影的 canonical hash，绝不是 ``sha256(null)``。
    """
    if projection is None:
        return None, projection_hash
    text = canonical_json(projection)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if len(text.encode("utf-8")) > INLINE_MAX_BYTES:
        return None, digest
    return text, digest


# —— 详情读取 ————————————————————————————————————————————


def read_chunk(
    conn: Any,
    *,
    owner_id: str,
    ref: str,
    chunk_index: int,
) -> dict[str, Any]:
    """按固定版本读取详情分页；缺失/已失效抛 ``DetailUnavailable``。"""
    entity_type, entity_id, entity_version = parse_detail_ref(ref)
    # 纵深防护：永久墓碑/删除/失效实体的历史详情即使物理行还在也不能
    # 读出来（坏备份、旧文件或绕过 purge 的写入）。正常捕获会在失效时清掉
    # 正文，这里只是最后一道围栏。
    state = conn.execute(
        "SELECT lifecycle, tombstone_json FROM sync_entity_registry"
        " WHERE owner_id=? AND entity_type=? AND entity_id=?",
        (owner_id, entity_type, entity_id),
    ).fetchone()
    if state is not None:
        if state["tombstone_json"] or state["lifecycle"] == "deleted":
            raise DetailUnavailable(
                kind="deleted",
                message="该实体已被删除，详情不可读",
                entity_type=entity_type,
                entity_id=entity_id,
                entity_version=int(entity_version),
            )
        if state["lifecycle"] == "invalidated" and entity_type in PRIVATE_INVALIDATED_TYPES:
            raise DetailUnavailable(
                kind="invalidated",
                message="该实体来源已失效，详情不可读",
                entity_type=entity_type,
                entity_id=entity_id,
                entity_version=int(entity_version),
            )
    # 分块读取只搬这一页的字节：总长度与总 hash 用捕获时和正文同事务写入的
    # ``detail_bytes``/``detail_hash``（备份校验逐行重算过），不在每次分页
    # 请求里把最多 8 MiB 全文编码/哈希一遍。SQL 直接对 UTF-8 BLOB 做字节
    # 切片，页边界按字节而不是码点切，客户端按 bytes 重组。
    if not isinstance(chunk_index, int) or isinstance(chunk_index, bool) or chunk_index < 0:
        raise DetailUnavailable(
            kind="bad_chunk",
            message="详情分页序号超出范围",
            entity_type=entity_type,
            entity_id=entity_id,
            entity_version=int(entity_version),
        )
    if chunk_index >= DETAIL_MAX_CHUNKS:
        # 冻结预算（总量 8 MiB / 页 256 KiB）下任何合法详情的页数都不超过
        # ``DETAIL_MAX_CHUNKS``：在 SQL 整数绑定**之前**就按这个固定上限拒绝。
        # 2**45 这类页序号会让 ``chunk*page+1`` 超出 SQLite 的 64 位整数而抛
        # OverflowError（被外层路由转成 500），越界应是客户端错误 bad_chunk/400，
        # 不能靠截断/取模/空成功夹混过去。
        raise DetailUnavailable(
            kind="bad_chunk",
            message="详情分页序号超出范围",
            entity_type=entity_type,
            entity_id=entity_id,
            entity_version=int(entity_version),
        )
    row = conn.execute(
        "SELECT detail_bytes, detail_hash,"
        " LENGTH(CAST(detail_json AS BLOB)) AS actual_bytes,"
        " substr(CAST(detail_json AS BLOB), ?, ?) AS page_bytes"
        " FROM sync_entity_details"
        " WHERE owner_id=? AND entity_type=? AND entity_id=? AND entity_version=?",
        (
            chunk_index * DETAIL_CHUNK_MAX_BYTES + 1,
            DETAIL_CHUNK_MAX_BYTES,
            owner_id,
            entity_type,
            entity_id,
            int(entity_version),
        ),
    ).fetchone()
    if row is None:
        raise DetailUnavailable(
            kind="missing",
            message="该版本详情不存在或已被清除",
            entity_type=entity_type,
            entity_id=entity_id,
            entity_version=int(entity_version),
        )
    total_bytes = int(row["detail_bytes"] or 0)
    total_hash = row["detail_hash"] or ""
    if int(row["actual_bytes"] or 0) != total_bytes or len(total_hash) != 64:
        # 存储字节与捕获时记录的长度/hash 不一致：这是同步副本自身损坏，
        # 不能把一段无法校验的内容当成功分块发出去。
        raise DetailUnavailable(
            kind="missing",
            message="该版本详情长度或哈希不一致，请重建同步副本",
            entity_type=entity_type,
            entity_id=entity_id,
            entity_version=int(entity_version),
        )
    if total_bytes > DETAIL_TOTAL_MAX_BYTES:
        raise DetailUnavailable(
            kind="too_large",
            message="实体详情超过 8 MiB，请改用在线读取",
            entity_type=entity_type,
            entity_id=entity_id,
            entity_version=int(entity_version),
        )
    page_count = max(1, -(-total_bytes // DETAIL_CHUNK_MAX_BYTES))
    if chunk_index >= page_count:
        raise DetailUnavailable(
            kind="bad_chunk",
            message="详情分页序号超出范围",
            entity_type=entity_type,
            entity_id=entity_id,
            entity_version=int(entity_version),
        )
    offset = chunk_index * DETAIL_CHUNK_MAX_BYTES
    page = bytes(row["page_bytes"] or b"")
    if len(page) != min(DETAIL_CHUNK_MAX_BYTES, max(total_bytes - offset, 0)):
        raise DetailUnavailable(
            kind="missing",
            message="详情分块字节边界与记录不一致，请重建同步副本",
            entity_type=entity_type,
            entity_id=entity_id,
            entity_version=int(entity_version),
        )
    return {
        "detail_ref": ref,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "entity_version": int(entity_version),
        "total_bytes": total_bytes,
        "total_hash": total_hash,
        "mode": "bytes",
        "page_index": chunk_index,
        "page_count": page_count,
        "offset": offset,
        "length": len(page),
        "data_b64": base64.b64encode(page).decode("ascii"),
        "items": None,
        "page_hash": hashlib.sha256(page).hexdigest(),
    }


class DetailUnavailable(RuntimeError):
    """详情不可读：缺失（404）、已失效（410）或过大（422）。"""

    def __init__(self, *, kind: str, message: str, entity_type: str,
                 entity_id: str, entity_version: int):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.entity_type = entity_type
        self.entity_id = entity_id
        self.entity_version = entity_version
