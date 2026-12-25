"""离线同步合并决策、冲突持久化查询与原子解决（保护 C2/C3 与 D1–D6）。

职责：
1. 计算带版本标识的规范化图谱语义摘要（``v2:``，覆盖来源、采纳与个人样本资格字段），兼容既有 v1 裸摘要；
2. 明确桌面界面字段（``pinned``/``x``/``y``/``collapsed``）的桌面所有权，避免副库同步抹除画布排布与固定状态；
3. 以纯函数 ``evaluate_board_merge_decision`` 统一判定正文+图谱单端更新、双端冲突、不确定基线保护与完全趋同；
4. 在 ``lite_sync_conflicts`` 持久化未解决冲突，查询时附带实时冲突修订号与桌面状态标识（D3）；
5. 提供原子解决接口：
   - ``both_modified`` 支持 ``keep_desktop`` / ``accept_lite`` / ``merged``，在写事务内强校验预期版本、
     共用 ``activate_checkpoint_branch_in_tx`` 切换分支、同步修复待处理分支离线文献引用并核对节点挂载（D3/D4/D6）；
   - ``identity_ambiguous`` 与 ``legacy_ownership_conflict`` 走独立归属处置（``bind_existing`` / ``keep_separate``），
     不与正文合并入口混用。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import hashlib
import json
import sqlite3
from typing import Any, Literal
import uuid

from .memory.reference_store import attach_reference_to_node
from .personal import now_iso
from .thinking_graph import (
    ThinkingBoardError,
    _normalize_board_body,
    _normalize_board_title,
    _normalize_optional_tag,
    activate_checkpoint_branch_in_tx,
    next_checkpoint_logical_seq,
    normalize_graph_state,
    select_latest_active_checkpoint_row,
    validate_evidence,
)

ConflictReason = Literal["both_modified", "identity_ambiguous", "legacy_ownership_conflict"]
ConflictResolution = Literal[
    "keep_desktop",
    "accept_lite",
    "merged",
    "bind_existing",
    "keep_separate",
]

BOTH_MODIFIED_RESOLUTIONS: tuple[str, ...] = ("keep_desktop", "accept_lite", "merged")
OWNERSHIP_CONFLICT_RESOLUTIONS: tuple[str, ...] = ("bind_existing", "keep_separate")

GRAPH_DIGEST_V2_PREFIX = "v2:"
VALID_NODE_ORIGINS = frozenset({"body", "node_input", "reference", "ai_diverged"})
# 坐标、折叠与画布固定标志归桌面端持有：不触发语义冲突，在合并副库图谱时按节点 ID 自动保留。
DESKTOP_UI_NODE_FIELDS: tuple[str, ...] = ("pinned", "x", "y", "collapsed")


class LiteConflictNotFound(LookupError):
    """指定的离线同步冲突记录不存在。"""


class LiteConflictError(ValueError):
    """离线同步冲突解决参数、预期版本或依赖状态不合法（映射为 HTTP 409）。"""


def board_content_digest(
    *,
    title: str,
    body: str,
    mood: str | None,
    energy: str | None,
) -> str:
    payload = json.dumps(
        {"title": title, "body": body, "mood": mood, "energy": energy},
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _canonical_node_common(n: dict[str, Any]) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": str(n.get("id") or ""),
        "kind": str(n.get("kind") or "fact"),
        "label": str(n.get("label") or ""),
        "parent_id": n.get("parent_id") or None,
        "stage": str(n.get("stage") or "committed"),
    }
    for opt_str in ("note", "ai_review", "latex", "insert_skeleton", "dev_status"):
        val = n.get(opt_str)
        if isinstance(val, str) and val:
            item[opt_str] = val
    raw_refs = n.get("ref_doc_ids")
    if isinstance(raw_refs, list):
        refs = sorted({str(x).strip() for x in raw_refs if isinstance(x, str) and x.strip()})
        if refs:
            item["ref_doc_ids"] = refs
    ev = n.get("evidence")
    if isinstance(ev, dict) and ev:
        item["evidence"] = ev
    return item


def _canonical_edges(edges: list[dict[str, Any]]) -> list[dict[str, Any]]:
    canonical_edges: list[dict[str, Any]] = []
    for e in edges:
        canonical_edges.append(
            {
                "id": str(e.get("id") or ""),
                "from": str(e.get("from") or ""),
                "to": str(e.get("to") or ""),
                "relation": str(e.get("relation") or ""),
                "edge_kind": str(e.get("edge_kind") or "tree"),
            }
        )
    return sorted(canonical_edges, key=lambda e: (e["id"], e["from"], e["to"]))


def graph_state_digest_v1(graph: dict[str, Any] | None) -> str:
    """旧版（v1 裸 SHA-256）图谱摘要，仅用于与升级前账本中已有裸摘要兼容比对。"""
    normalized = normalize_graph_state(graph if isinstance(graph, dict) else {"nodes": [], "edges": []})
    canonical_nodes = [_canonical_node_common(n) for n in normalized["nodes"]]
    canonical = {
        "nodes": sorted(canonical_nodes, key=lambda n: n["id"]),
        "edges": _canonical_edges(normalized["edges"]),
    }
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _canonical_v2_node(n: dict[str, Any]) -> dict[str, Any]:
    item = _canonical_node_common(n)
    for style_key in ("tag", "icon"):
        style_val = n.get(style_key)
        if isinstance(style_val, str) and style_val:
            item[style_key] = style_val
    raw_origin = n.get("origin")
    if raw_origin in VALID_NODE_ORIGINS:
        item["origin"] = str(raw_origin)
    else:
        item["origin"] = "reference" if item["kind"] == "source" else "node_input"
    raw_pe = n.get("personal_eligible")
    if raw_pe is True:
        item["personal_eligible"] = True
    elif raw_pe is False:
        item["personal_eligible"] = False
    return item


def graph_state_digest(graph: dict[str, Any] | None) -> str:
    """计算带版本标识（``v2:``）的图谱语义 SHA-256 摘要。

    相比 v1，新增影响来源、采纳与个人样本资格的关键语义字段：
    - ``origin``：规范化区分 ``body`` / ``node_input`` / ``reference`` / ``ai_diverged``；
    - ``personal_eligible``：严格区分缺失（``None``）、显式 ``False`` 与显式 ``True``。
    桌面界面字段（``pinned``/``x``/``y``/``collapsed``）由桌面端独立持有，不进入冲突摘要。
    """
    normalized = normalize_graph_state(graph if isinstance(graph, dict) else {"nodes": [], "edges": []})
    canonical_nodes = [_canonical_v2_node(n) for n in normalized["nodes"]]
    canonical = {
        "v": 2,
        "nodes": sorted(canonical_nodes, key=lambda n: n["id"]),
        "edges": _canonical_edges(normalized["edges"]),
    }
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"{GRAPH_DIGEST_V2_PREFIX}{hashlib.sha256(raw.encode('utf-8')).hexdigest()}"


def graph_matches_digest(graph: dict[str, Any] | None, stored_digest: str) -> bool:
    """按存储摘要的版本标识比对图谱语义是否一致（兼容旧库 v1 裸摘要与新版 v2 摘要）。"""
    clean = (stored_digest or "").strip()
    if not clean:
        return False
    if clean.startswith(GRAPH_DIGEST_V2_PREFIX):
        return graph_state_digest(graph) == clean
    return graph_state_digest_v1(graph) == clean


def preserve_desktop_ui_fields(
    incoming_graph: dict[str, Any] | None,
    desktop_graph: dict[str, Any] | None,
) -> dict[str, Any]:
    """将桌面端持有的界面排布与固定字段（pinned/x/y/collapsed）按节点 ID 保留到合入图谱中。"""
    incoming = normalize_graph_state(incoming_graph if isinstance(incoming_graph, dict) else {"nodes": [], "edges": []})
    if not isinstance(desktop_graph, dict):
        return incoming
    desktop_norm = normalize_graph_state(desktop_graph)
    desktop_by_id = {str(n["id"]): n for n in desktop_norm["nodes"]}
    if not desktop_by_id:
        return incoming
    for node in incoming["nodes"]:
        prev = desktop_by_id.get(str(node["id"]))
        if prev is None:
            continue
        for ui_key in DESKTOP_UI_NODE_FIELDS:
            if ui_key in prev and prev[ui_key] is not None:
                node[ui_key] = prev[ui_key]
    return incoming


# ── 共享离线文献引用提取与重写工具（供 lite_sync 与冲突解决共用） ──────────────


def parse_graph_json_safe(raw: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(raw or "{}")
        return parsed if isinstance(parsed, dict) else {"nodes": [], "edges": []}
    except (TypeError, ValueError):
        return {"nodes": [], "edges": []}


def extract_graph_lite_doc_ids(graph: dict[str, Any] | None) -> set[str]:
    found: set[str] = set()
    nodes = graph.get("nodes") if isinstance(graph, dict) and isinstance(graph.get("nodes"), list) else []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        raw_refs = node.get("ref_doc_ids")
        if isinstance(raw_refs, list):
            for item in raw_refs:
                if isinstance(item, str) and item.strip().startswith("litedoc-"):
                    found.add(item.strip())
        ev = node.get("evidence")
        if isinstance(ev, dict) and ev.get("source_type") == "inbox_doc":
            sid = str(ev.get("source_id") or "").strip()
            if sid.startswith("litedoc-"):
                found.add(sid)
    return found


def collect_needed_target_doc_ids(
    graphs: Iterable[dict[str, Any]],
    doc_map: dict[str, str],
) -> set[str]:
    needed: set[str] = set()
    for graph in graphs:
        nodes = graph.get("nodes") if isinstance(graph, dict) and isinstance(graph.get("nodes"), list) else []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            ev = node.get("evidence")
            if isinstance(ev, dict) and ev.get("source_type") == "inbox_doc":
                raw_sid = str(ev.get("source_id") or "").strip()
                mapped_sid = doc_map.get(raw_sid, raw_sid)
                if mapped_sid and not mapped_sid.startswith("litedoc-"):
                    needed.add(mapped_sid)
    return needed


def batch_load_doc_contents_in_tx(
    conn: sqlite3.Connection,
    needed_doc_ids: set[str],
    cache: dict[str, str],
) -> None:
    missing = [did for did in sorted(needed_doc_ids) if did not in cache]
    if not missing:
        return
    for offset in range(0, len(missing), 200):
        batch = missing[offset : offset + 200]
        placeholders = ",".join("?" for _ in batch)
        rows = conn.execute(
            f"""
            SELECT doc.id, doc.content
            FROM inbox_documents doc
            JOIN import_batches b ON b.id = doc.batch_id
            WHERE doc.id IN ({placeholders}) AND b.undone_at IS NULL
            """,
            batch,
        ).fetchall()
        for row in rows:
            if isinstance(row["content"], str):
                cache[str(row["id"])] = row["content"]


def rewrite_graph_doc_ids(
    graph: dict[str, Any],
    doc_map: dict[str, str],
    doc_contents: dict[str, str],
) -> dict[str, Any]:
    normalized = normalize_graph_state(graph)
    for node in normalized["nodes"]:
        raw_refs = node.get("ref_doc_ids")
        if isinstance(raw_refs, list):
            mapped_refs: list[str] = []
            for item in raw_refs:
                if isinstance(item, str) and item.strip():
                    mapped = doc_map.get(item.strip(), item.strip())
                    if mapped not in mapped_refs:
                        mapped_refs.append(mapped)
            node["ref_doc_ids"] = mapped_refs

        ev = node.get("evidence")
        if isinstance(ev, dict) and ev.get("source_type") == "inbox_doc":
            raw_sid = str(ev.get("source_id") or "").strip()
            mapped_sid = doc_map.get(raw_sid, raw_sid)
            candidate_ev = {**ev, "source_id": mapped_sid}
            if mapped_sid in doc_contents:
                validated = validate_evidence(
                    "",
                    candidate_ev,
                    reference_docs={mapped_sid: doc_contents[mapped_sid]},
                )
                if validated is not None:
                    node["evidence"] = validated
                else:
                    node.pop("evidence", None)
            else:
                node["evidence"] = candidate_ev
    return normalized


# ── 纯函数双端合并决策 ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class BoardMergeDecision:
    outcome: Literal["apply_to_active", "no_change", "auto_converged", "conflict_both_modified"]
    source_changed: bool
    desktop_edited: bool
    fully_converged: bool
    reason: str
    source_body_changed: bool = False
    source_graph_changed: bool = False
    desktop_body_edited: bool = False
    desktop_graph_edited: bool = False
    baseline_uncertain: bool = False


def evaluate_board_merge_decision(
    *,
    source_digest: str,
    source_graph_digest: str,
    current_target_digest: str,
    current_target_graph_digest: str,
    last_source_digest: str,
    last_source_graph_digest: str,
    last_target_digest: str,
    last_target_graph_digest: str,
    has_open_conflict: bool,
    source_version_advanced: bool,
    has_pending_ckpts: bool,
    updated_at_advanced: bool,
    target_updated_at_gt_last_synced: bool,
    source_graph_changed_override: bool | None = None,
    desktop_body_edited_override: bool | None = None,
    desktop_graph_edited_override: bool | None = None,
    baseline_uncertain: bool = False,
) -> BoardMergeDecision:
    """纯函数判定离线副库与桌面主库的合并策略（同时考量正文元数据、语义图谱与基线可证明性）。"""
    if last_source_digest:
        source_body_changed = source_digest != last_source_digest
    else:
        source_body_changed = bool(source_version_advanced or updated_at_advanced)

    if source_graph_changed_override is not None:
        source_graph_changed = bool(source_graph_changed_override)
    elif last_source_graph_digest:
        source_graph_changed = bool(
            source_graph_digest and source_graph_digest != last_source_graph_digest
        )
    else:
        source_graph_changed = bool(has_pending_ckpts or source_version_advanced or updated_at_advanced)

    source_changed = source_body_changed or source_graph_changed

    if desktop_body_edited_override is not None:
        desktop_body_edited = bool(desktop_body_edited_override)
    elif last_target_digest:
        desktop_body_edited = current_target_digest != last_target_digest
    else:
        desktop_body_edited = bool(
            target_updated_at_gt_last_synced and current_target_digest != source_digest
        )

    if desktop_graph_edited_override is not None:
        desktop_graph_edited = bool(desktop_graph_edited_override)
    elif last_target_graph_digest:
        desktop_graph_edited = bool(
            current_target_graph_digest and current_target_graph_digest != last_target_graph_digest
        )
    else:
        desktop_graph_edited = False

    desktop_edited = desktop_body_edited or desktop_graph_edited

    body_converged = source_digest == current_target_digest
    graph_converged = (
        bool(source_graph_digest)
        and bool(current_target_graph_digest)
        and source_graph_digest == current_target_graph_digest
    )
    fully_converged = body_converged and graph_converged

    if has_open_conflict:
        if fully_converged:
            return BoardMergeDecision(
                outcome="auto_converged",
                source_changed=source_changed,
                desktop_edited=desktop_edited,
                fully_converged=True,
                reason="open_conflict_fully_converged",
                source_body_changed=source_body_changed,
                source_graph_changed=source_graph_changed,
                desktop_body_edited=desktop_body_edited,
                desktop_graph_edited=desktop_graph_edited,
                baseline_uncertain=baseline_uncertain,
            )
        if source_changed or has_pending_ckpts:
            return BoardMergeDecision(
                outcome="conflict_both_modified",
                source_changed=True,
                desktop_edited=True,
                fully_converged=False,
                reason="open_conflict_source_advanced",
                source_body_changed=source_body_changed,
                source_graph_changed=source_graph_changed,
                desktop_body_edited=desktop_body_edited,
                desktop_graph_edited=desktop_graph_edited,
                baseline_uncertain=baseline_uncertain,
            )
        return BoardMergeDecision(
            outcome="no_change",
            source_changed=False,
            desktop_edited=desktop_edited,
            fully_converged=False,
            reason="open_conflict_unchanged",
            source_body_changed=source_body_changed,
            source_graph_changed=source_graph_changed,
            desktop_body_edited=desktop_body_edited,
            desktop_graph_edited=desktop_graph_edited,
            baseline_uncertain=baseline_uncertain,
        )

    if not source_changed:
        return BoardMergeDecision(
            outcome="no_change",
            source_changed=False,
            desktop_edited=desktop_edited,
            fully_converged=fully_converged,
            reason="source_unchanged",
            source_body_changed=source_body_changed,
            source_graph_changed=source_graph_changed,
            desktop_body_edited=desktop_body_edited,
            desktop_graph_edited=desktop_graph_edited,
            baseline_uncertain=baseline_uncertain,
        )

    if fully_converged:
        return BoardMergeDecision(
            outcome="auto_converged",
            source_changed=True,
            desktop_edited=desktop_edited,
            fully_converged=True,
            reason="content_and_graph_converged",
            source_body_changed=source_body_changed,
            source_graph_changed=source_graph_changed,
            desktop_body_edited=desktop_body_edited,
            desktop_graph_edited=desktop_graph_edited,
            baseline_uncertain=baseline_uncertain,
        )

    if desktop_edited or baseline_uncertain:
        return BoardMergeDecision(
            outcome="conflict_both_modified",
            source_changed=True,
            desktop_edited=True,
            fully_converged=False,
            reason="baseline_uncertain" if (baseline_uncertain and not desktop_edited) else "both_modified",
            source_body_changed=source_body_changed,
            source_graph_changed=source_graph_changed,
            desktop_body_edited=desktop_body_edited,
            desktop_graph_edited=desktop_graph_edited,
            baseline_uncertain=baseline_uncertain,
        )

    return BoardMergeDecision(
        outcome="apply_to_active",
        source_changed=True,
        desktop_edited=False,
        fully_converged=False,
        reason="source_only_modified",
        source_body_changed=source_body_changed,
        source_graph_changed=source_graph_changed,
        desktop_body_edited=desktop_body_edited,
        desktop_graph_edited=desktop_graph_edited,
        baseline_uncertain=False,
    )


# ── 持久化冲突读写、版本标识与实时桌面状态快照 ────────────────────────────────


def has_conflicts_table(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='lite_sync_conflicts'"
        ).fetchone()
        is not None
    )


def compute_conflict_revision(row: sqlite3.Row) -> str:
    """计算冲突当前可见版本的确定性修订号（任一来源内容/检查点/详情更新均立即变化）。"""
    payload = json.dumps(
        {
            "conflict_id": str(row["conflict_id"]),
            "status": str(row["status"]),
            "reason": str(row["reason"]),
            "target_board_id": str(row["target_board_id"]),
            "source_title": str(row["source_title"] or ""),
            "source_version": int(row["source_version"] or 0),
            "source_digest": str(row["source_digest"] or ""),
            "source_graph_digest": str(row["source_graph_digest"] or ""),
            "source_ckpt_id": row["source_ckpt_id"] or None,
            "details_json": str(row["details_json"] or "{}"),
            "updated_at": str(row["updated_at"] or ""),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return f"rev-{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:24]}"


def compute_desktop_state_snapshot_in_tx(
    conn: sqlite3.Connection,
    target_board_id: str,
) -> dict[str, Any]:
    """读取目标画板此刻的实时正文摘要、活动检查点 ID 与活动图谱摘要并签发状态标识。"""
    board_row = conn.execute(
        "SELECT board_id, title, body, mood, energy, updated_at FROM thinking_boards WHERE board_id = ? LIMIT 1",
        (target_board_id,),
    ).fetchone()
    if board_row is None:
        desktop_digest = ""
        desktop_ckpt_id: str | None = None
        desktop_graph_digest = ""
        board_exists = False
    else:
        board_exists = True
        desktop_digest = board_content_digest(
            title=str(board_row["title"] or ""),
            body=str(board_row["body"] or ""),
            mood=board_row["mood"],
            energy=board_row["energy"],
        )
        active_row = select_latest_active_checkpoint_row(conn, target_board_id)
        desktop_ckpt_id = str(active_row["ckpt_id"]) if active_row is not None else None
        desktop_graph_digest = (
            graph_state_digest(parse_graph_json_safe(active_row["graph_json"]))
            if active_row is not None
            else ""
        )
    token_payload = json.dumps(
        {
            "target_board_id": target_board_id,
            "board_exists": board_exists,
            "desktop_digest": desktop_digest,
            "desktop_ckpt_id": desktop_ckpt_id,
            "desktop_graph_digest": desktop_graph_digest,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return {
        "board_row": board_row,
        "board_exists": board_exists,
        "desktop_digest": desktop_digest,
        "desktop_ckpt_id": desktop_ckpt_id,
        "desktop_graph_digest": desktop_graph_digest,
        "desktop_state_token": f"dst-{hashlib.sha256(token_payload.encode('utf-8')).hexdigest()[:24]}",
    }


def load_open_conflict_in_tx(
    conn: sqlite3.Connection,
    *,
    store_key: str,
    source_board_id: str,
    reason: ConflictReason = "both_modified",
) -> sqlite3.Row | None:
    if not has_conflicts_table(conn):
        return None
    return conn.execute(
        """
        SELECT * FROM lite_sync_conflicts
        WHERE store_key = ? AND source_board_id = ? AND reason = ? AND status = 'open'
        ORDER BY updated_at DESC, rowid DESC
        LIMIT 1
        """,
        (store_key, source_board_id, reason),
    ).fetchone()


def _merge_pending_ref_bindings(
    existing_list: Any,
    incoming_list: Any,
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for src in (existing_list, incoming_list):
        if not isinstance(src, list):
            continue
        for item in src:
            if not isinstance(item, dict):
                continue
            nid = str(item.get("node_id") or "").strip()
            did = str(item.get("doc_id") or "").strip()
            role = str(item.get("role") or "source_node")
            if not nid or not did:
                continue
            key = (nid, did, role, item.get("anchor_start"), item.get("anchor_end"))
            if key in seen:
                continue
            seen.add(key)
            merged.append(
                {
                    "node_id": nid,
                    "doc_id": did,
                    "role": role,
                    "anchor_quote": item.get("anchor_quote"),
                    "anchor_start": item.get("anchor_start"),
                    "anchor_end": item.get("anchor_end"),
                }
            )
    return merged


def upsert_open_conflict_in_tx(
    conn: sqlite3.Connection,
    *,
    store_key: str,
    source_board_id: str,
    target_board_id: str,
    reason: ConflictReason,
    source_title: str = "",
    source_body: str = "",
    source_mood: str | None = None,
    source_energy: str | None = None,
    source_version: int = 0,
    source_digest: str = "",
    source_graph_digest: str = "",
    source_ckpt_id: str | None = None,
    desktop_ckpt_id: str | None = None,
    desktop_digest: str = "",
    desktop_graph_digest: str = "",
    details: dict[str, Any] | None = None,
    ts: str | None = None,
) -> tuple[str, bool]:
    """在事务内写入或更新同源未解决冲突；返回 (conflict_id, created_or_updated)。"""
    now_ts = ts or now_iso()
    if not has_conflicts_table(conn):
        return f"lsc-{uuid.uuid4().hex[:12]}", True

    existing = load_open_conflict_in_tx(
        conn,
        store_key=store_key,
        source_board_id=source_board_id,
        reason=reason,
    )
    merged_details = dict(details or {})
    if existing is not None:
        try:
            prev_details = json.loads(existing["details_json"] or "{}")
            if not isinstance(prev_details, dict):
                prev_details = {}
        except (TypeError, ValueError):
            prev_details = {}
        # 冲突尚未解决期间，保留累计的待挂载引用及已发生过的图谱变更标记
        combined_bindings = _merge_pending_ref_bindings(
            prev_details.get("pending_ref_bindings"),
            merged_details.get("pending_ref_bindings"),
        )
        if combined_bindings:
            merged_details["pending_ref_bindings"] = combined_bindings
        if prev_details.get("source_graph_changed") is True:
            merged_details["source_graph_changed"] = True
            merged_details["effective_accept_graph_source"] = "lite"
        if prev_details.get("baseline_uncertain") is True and "baseline_uncertain" not in merged_details:
            merged_details["baseline_uncertain"] = True

    details_str = json.dumps(merged_details, ensure_ascii=False, sort_keys=True)
    if existing is not None:
        cid = str(existing["conflict_id"])
        effective_source_ckpt_id = source_ckpt_id or (existing["source_ckpt_id"] or None)
        unchanged = (
            str(existing["target_board_id"]) == target_board_id
            and str(existing["source_digest"] or "") == source_digest
            and str(existing["source_graph_digest"] or "") == source_graph_digest
            and (existing["source_ckpt_id"] or None) == effective_source_ckpt_id
            and str(existing["desktop_digest"] or "") == desktop_digest
            and str(existing["desktop_graph_digest"] or "") == desktop_graph_digest
            and str(existing["details_json"] or "{}") == details_str
        )
        if unchanged:
            return cid, False
        conn.execute(
            """
            UPDATE lite_sync_conflicts
            SET target_board_id = ?,
                source_title = ?,
                source_body = ?,
                source_mood = ?,
                source_energy = ?,
                source_version = ?,
                source_digest = ?,
                source_graph_digest = ?,
                source_ckpt_id = COALESCE(?, source_ckpt_id),
                desktop_ckpt_id = COALESCE(?, desktop_ckpt_id),
                desktop_digest = ?,
                desktop_graph_digest = ?,
                details_json = ?,
                updated_at = ?
            WHERE conflict_id = ?
            """,
            (
                target_board_id,
                source_title,
                source_body,
                source_mood,
                source_energy,
                max(0, int(source_version)),
                source_digest,
                source_graph_digest,
                source_ckpt_id,
                desktop_ckpt_id,
                desktop_digest,
                desktop_graph_digest,
                details_str,
                now_ts,
                cid,
            ),
        )
        return cid, True

    cid = f"lsc-{uuid.uuid4().hex[:12]}"
    conn.execute(
        """
        INSERT INTO lite_sync_conflicts(
            conflict_id, store_key, source_board_id, target_board_id,
            reason, status, resolution,
            source_title, source_body, source_mood, source_energy,
            source_version, source_digest, source_graph_digest,
            source_ckpt_id, desktop_ckpt_id, desktop_digest, desktop_graph_digest,
            details_json, created_at, updated_at, resolved_at
        ) VALUES (?,?,?,?,?,'open',NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)
        """,
        (
            cid,
            store_key,
            source_board_id,
            target_board_id,
            reason,
            source_title,
            source_body,
            source_mood,
            source_energy,
            max(0, int(source_version)),
            source_digest,
            source_graph_digest,
            source_ckpt_id,
            desktop_ckpt_id,
            desktop_digest,
            desktop_graph_digest,
            details_str,
            now_ts,
            now_ts,
        ),
    )
    return cid, True


def resolve_auto_converged_conflicts_in_tx(
    conn: sqlite3.Connection,
    *,
    store_key: str,
    source_board_id: str,
    ts: str,
) -> int:
    if not has_conflicts_table(conn):
        return 0
    return conn.execute(
        """
        UPDATE lite_sync_conflicts
        SET status = 'resolved',
            resolution = 'auto_converged',
            resolved_at = ?,
            updated_at = ?
        WHERE store_key = ? AND source_board_id = ? AND reason = 'both_modified' AND status = 'open'
        """,
        (ts, ts, store_key, source_board_id),
    ).rowcount


def _allowed_resolutions_for(reason: str) -> list[str]:
    if reason == "both_modified":
        return list(BOTH_MODIFIED_RESOLUTIONS)
    return list(OWNERSHIP_CONFLICT_RESOLUTIONS)


def _row_to_conflict_dict(
    row: sqlite3.Row,
    *,
    live_desktop: dict[str, Any] | None = None,
    include_body: bool = True,
) -> dict[str, Any]:
    try:
        details = json.loads(row["details_json"] or "{}")
        if not isinstance(details, dict):
            details = {}
    except (TypeError, ValueError):
        details = {}
    reason = str(row["reason"])
    return {
        "conflict_id": str(row["conflict_id"]),
        "conflict_revision": compute_conflict_revision(row),
        "store_key": str(row["store_key"]),
        "source_board_id": str(row["source_board_id"]),
        "target_board_id": str(row["target_board_id"]),
        "reason": reason,
        "status": str(row["status"]),
        "resolution": row["resolution"],
        "allowed_resolutions": _allowed_resolutions_for(reason) if row["status"] == "open" else [],
        "source_title": str(row["source_title"] or ""),
        "source_body": str(row["source_body"] or "") if include_body else "",
        "source_mood": row["source_mood"],
        "source_energy": row["source_energy"],
        "source_version": int(row["source_version"] or 0),
        "source_digest": str(row["source_digest"] or ""),
        "source_graph_digest": str(row["source_graph_digest"] or ""),
        "source_ckpt_id": row["source_ckpt_id"],
        "desktop_ckpt_id": row["desktop_ckpt_id"],
        "desktop_digest": str(row["desktop_digest"] or ""),
        "desktop_graph_digest": str(row["desktop_graph_digest"] or ""),
        "current_desktop_ckpt_id": live_desktop["desktop_ckpt_id"] if live_desktop is not None else row["desktop_ckpt_id"],
        "current_desktop_digest": live_desktop["desktop_digest"] if live_desktop is not None else str(row["desktop_digest"] or ""),
        "current_desktop_graph_digest": live_desktop["desktop_graph_digest"] if live_desktop is not None else str(row["desktop_graph_digest"] or ""),
        "desktop_state_token": live_desktop["desktop_state_token"] if live_desktop is not None else "",
        "details": details,
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "resolved_at": row["resolved_at"],
    }


def list_lite_sync_conflicts(
    db: Any,
    *,
    status: Literal["open", "resolved", "all"] = "open",
    board_id: str | None = None,
    limit: int | None = None,
    offset: int = 0,
    include_body: bool = True,
) -> list[dict[str, Any]]:
    """查询持久化离线同步冲突（跨重启、跨备份恢复可见），附带实时冲突修订号与桌面状态标识。"""
    with db._lock:
        if not has_conflicts_table(db._conn):
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if status != "all":
            clauses.append("status = ?")
            params.append(status)
        if board_id and board_id.strip():
            clauses.append("target_board_id = ?")
            params.append(board_id.strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM lite_sync_conflicts {where} ORDER BY updated_at DESC, rowid DESC"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([max(1, int(limit)), max(0, int(offset))])
        elif offset > 0:
            sql += " LIMIT -1 OFFSET ?"
            params.append(max(0, int(offset)))
        rows = db._conn.execute(sql, params).fetchall()

        desktop_cache: dict[str, dict[str, Any]] = {}
        out: list[dict[str, Any]] = []
        for r in rows:
            tid = str(r["target_board_id"])
            if tid not in desktop_cache:
                desktop_cache[tid] = compute_desktop_state_snapshot_in_tx(db._conn, tid)
            out.append(
                _row_to_conflict_dict(
                    r,
                    live_desktop=desktop_cache[tid],
                    include_body=include_body,
                )
            )
    return out


def count_open_lite_sync_conflicts(db: Any) -> int:
    with db._lock:
        if not has_conflicts_table(db._conn):
            return 0
        row = db._conn.execute(
            "SELECT COUNT(*) FROM lite_sync_conflicts WHERE status = 'open'"
        ).fetchone()
    return int(row[0] or 0) if row is not None else 0


# ── D6 事务内待处理分支文献修复与节点挂载核对 ──────────────────────────────────


def _load_active_store_doc_map_in_tx(
    conn: sqlite3.Connection,
    store_key: str,
) -> dict[str, str]:
    has_doc_map = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='lite_sync_doc_map'"
        ).fetchone()
        is not None
    )
    if not has_doc_map:
        return {}
    rows = conn.execute(
        """
        SELECT m.lite_doc_id, m.target_doc_id
        FROM lite_sync_doc_map m
        JOIN inbox_documents doc ON doc.id = m.target_doc_id
        LEFT JOIN import_batches b ON b.id = doc.batch_id
        WHERE m.store_key = ?
          AND (doc.batch_id IS NULL OR (b.id IS NOT NULL AND b.undone_at IS NULL))
        """,
        (store_key,),
    ).fetchall()
    return {str(r["lite_doc_id"]): str(r["target_doc_id"]) for r in rows}


def _has_unresolved_table_in_tx(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='lite_sync_unresolved_refs'"
        ).fetchone()
        is not None
    )


def _has_ckpt_logical_seq_in_tx(conn: sqlite3.Connection) -> bool:
    return any(
        str(r[1]) == "logical_seq"
        for r in conn.execute("PRAGMA table_info(thought_checkpoints)").fetchall()
    )


def _insert_repair_or_aligned_checkpoint_in_tx(
    conn: sqlite3.Connection,
    *,
    ckpt_id: str,
    diary_id: str,
    parent_ckpt_id: str | None,
    branch_name: str,
    body_snapshot: str,
    graph: dict[str, Any],
    pinned_rag_json: str,
    prefix_pinned_rag_json: str | None,
    metrics: dict[str, Any],
    profile_snapshot: str | None,
    trigger_kind: str,
    created_at: str,
) -> None:
    if _has_ckpt_logical_seq_in_tx(conn):
        logical_seq = next_checkpoint_logical_seq(conn, diary_id)
        conn.execute(
            """
            INSERT INTO thought_checkpoints(
                ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                diary_body_snapshot, graph_json, pinned_rag_json, prefix_pinned_rag_json,
                archive_note, metrics_json, profile_snapshot,
                trigger_kind, focus_node_id, logical_seq, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                ckpt_id,
                diary_id,
                parent_ckpt_id,
                branch_name,
                "active",
                body_snapshot,
                json.dumps(graph, ensure_ascii=False),
                pinned_rag_json,
                prefix_pinned_rag_json,
                None,
                json.dumps(metrics, ensure_ascii=False),
                profile_snapshot,
                trigger_kind,
                None,
                logical_seq,
                created_at,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO thought_checkpoints(
                ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                diary_body_snapshot, graph_json, pinned_rag_json, prefix_pinned_rag_json,
                archive_note, metrics_json, profile_snapshot,
                trigger_kind, focus_node_id, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                ckpt_id,
                diary_id,
                parent_ckpt_id,
                branch_name,
                "active",
                body_snapshot,
                json.dumps(graph, ensure_ascii=False),
                pinned_rag_json,
                prefix_pinned_rag_json,
                None,
                json.dumps(metrics, ensure_ascii=False),
                profile_snapshot,
                trigger_kind,
                None,
                created_at,
            ),
        )


def _repair_graph_dependencies_for_accept_in_tx(
    conn: sqlite3.Connection,
    *,
    store_key: str,
    source_board_id: str,
    target_board_id: str,
    promoted_row: sqlite3.Row,
    ts: str,
) -> tuple[str, dict[str, Any]]:
    """接受待处理分支时，在同一事务内解析离线文献依赖并按需追加修复子检查点。

    若分支中仍含尚未入库的 ``litedoc-...``，立即抛出 ``LiteConflictError``（HTTP 409），
    调用方事务完整回滚，不暴露临时离线 ID。
    """
    promoted_ckpt_id = str(promoted_row["ckpt_id"])
    promoted_graph = parse_graph_json_safe(promoted_row["graph_json"])
    graph_lite_ids = extract_graph_lite_doc_ids(promoted_graph)
    if not graph_lite_ids:
        return promoted_ckpt_id, normalize_graph_state(promoted_graph)

    store_doc_map = _load_active_store_doc_map_in_tx(conn, store_key)
    missing_lids = sorted(lid for lid in graph_lite_ids if lid not in store_doc_map)
    if missing_lids:
        raise LiteConflictError(
            f"待接受分支仍存在未完成入库的离线文献依赖（{', '.join(missing_lids)}），请先重新同步补入文献后再接受"
        )

    doc_contents: dict[str, str] = {}
    needed_docs = collect_needed_target_doc_ids([promoted_graph], store_doc_map)
    batch_load_doc_contents_in_tx(conn, needed_docs, doc_contents)
    repaired_graph = rewrite_graph_doc_ids(promoted_graph, store_doc_map, doc_contents)
    resolved_lids = sorted(graph_lite_ids)
    resolved_pairs = [(lid, store_doc_map[lid]) for lid in resolved_lids]
    seed = f"{store_key}:{target_board_id}:{promoted_ckpt_id}:{json.dumps(resolved_pairs, sort_keys=True)}"
    repair_ckpt_id = f"ckpt-repair-{hashlib.sha1(seed.encode('utf-8')).hexdigest()[:12]}"

    existing_repair = conn.execute(
        "SELECT * FROM thought_checkpoints WHERE ckpt_id = ? LIMIT 1",
        (repair_ckpt_id,),
    ).fetchone()
    if existing_repair is None:
        repair_ts = max(ts, str(promoted_row["created_at"] or ts))
        _insert_repair_or_aligned_checkpoint_in_tx(
            conn,
            ckpt_id=repair_ckpt_id,
            diary_id=target_board_id,
            parent_ckpt_id=promoted_ckpt_id,
            branch_name=str(promoted_row["branch_name"] or "main"),
            body_snapshot=str(promoted_row["diary_body_snapshot"] or ""),
            graph=repaired_graph,
            pinned_rag_json=str(promoted_row["pinned_rag_json"] or "[]"),
            prefix_pinned_rag_json=promoted_row["prefix_pinned_rag_json"],
            metrics={
                "synced_from": "lite_store",
                "repair_resolved_docs": resolved_lids,
            },
            profile_snapshot=promoted_row["profile_snapshot"],
            trigger_kind="ref_attach",
            created_at=repair_ts,
        )
    else:
        activate_checkpoint_branch_in_tx(
            conn,
            diary_id=target_board_id,
            target_ckpt_id=repair_ckpt_id,
            allow_pending_conflict_branch=True,
        )
        repaired_graph = normalize_graph_state(parse_graph_json_safe(existing_repair["graph_json"]))

    if _has_unresolved_table_in_tx(conn):
        for lid in resolved_lids:
            conn.execute(
                """
                UPDATE lite_sync_unresolved_refs
                SET resolved_doc_id = ?, repaired_ckpt_id = ?, updated_at = ?
                WHERE store_key = ? AND source_board_id = ? AND lite_doc_id = ? AND repaired_ckpt_id IS NULL
                """,
                (store_doc_map[lid], repair_ckpt_id, ts, store_key, source_board_id, lid),
            )
    return repair_ckpt_id, repaired_graph


def _collect_graph_node_doc_pairs(graph: dict[str, Any]) -> tuple[set[str], set[tuple[str, str]]]:
    norm = normalize_graph_state(graph)
    node_ids: set[str] = set()
    pairs: set[tuple[str, str]] = set()
    for node in norm["nodes"]:
        nid = str(node["id"])
        node_ids.add(nid)
        raw_refs = node.get("ref_doc_ids")
        if isinstance(raw_refs, list):
            for did in raw_refs:
                if isinstance(did, str) and did.strip():
                    pairs.add((nid, did.strip()))
        ev = node.get("evidence")
        if isinstance(ev, dict) and ev.get("source_type") == "inbox_doc":
            sid = str(ev.get("source_id") or "").strip()
            if sid:
                pairs.add((nid, sid))
    return node_ids, pairs


def _reconcile_board_references_in_tx(
    db: Any,
    *,
    store_key: str,
    source_board_id: str,
    target_board_id: str,
    final_graph: dict[str, Any],
    pending_bindings: list[dict[str, Any]],
    attach_from_pending: bool,
    clear_rejected_unresolved: bool,
) -> None:
    """按最终活动图核对画板级节点文献挂载关系，同时保留独立入库的 inbox_documents 资料。"""
    conn = db._conn
    node_ids, graph_pairs = _collect_graph_node_doc_pairs(final_graph)

    if attach_from_pending:
        attached_pairs: set[tuple[str, str]] = set()
        for binding in pending_bindings:
            nid = str(binding.get("node_id") or "").strip()
            did = str(binding.get("doc_id") or "").strip()
            if not nid or not did:
                continue
            if nid not in node_ids:
                continue
            if (nid, did) not in graph_pairs:
                continue
            role = str(binding.get("role") or "source_node")
            if role not in ("source_node", "attached_ref"):
                role = "source_node"
            exists_doc = conn.execute(
                """
                SELECT 1 FROM inbox_documents doc
                JOIN import_batches b ON b.id = doc.batch_id
                WHERE doc.id = ? AND b.undone_at IS NULL
                LIMIT 1
                """,
                (did,),
            ).fetchone()
            if exists_doc is None:
                continue
            attach_reference_to_node(
                db,
                diary_id=target_board_id,
                node_id=nid,
                doc_id=did,
                role=role,  # type: ignore[arg-type]
                anchor_quote=binding.get("anchor_quote") if isinstance(binding.get("anchor_quote"), str) else None,
                anchor_start=binding.get("anchor_start") if type(binding.get("anchor_start")) is int else None,
                anchor_end=binding.get("anchor_end") if type(binding.get("anchor_end")) is int else None,
            )
            attached_pairs.add((nid, did))

        # 兜底：若历史冲突记录尚未携带 pending_ref_bindings，但最终活动图节点直接引用了本副库已入库文献
        store_doc_values = set(_load_active_store_doc_map_in_tx(conn, store_key).values())
        if store_doc_values:
            norm = normalize_graph_state(final_graph)
            for node in norm["nodes"]:
                nid = str(node["id"])
                role = "source_node" if node.get("kind") == "source" else "attached_ref"
                for did in node.get("ref_doc_ids") or []:
                    if not isinstance(did, str) or did not in store_doc_values:
                        continue
                    if (nid, did) in attached_pairs:
                        continue
                    already = conn.execute(
                        "SELECT 1 FROM thinking_node_references WHERE diary_id = ? AND node_id = ? AND doc_id = ? LIMIT 1",
                        (target_board_id, nid, did),
                    ).fetchone()
                    if already is None:
                        attach_reference_to_node(
                            db,
                            diary_id=target_board_id,
                            node_id=nid,
                            doc_id=did,
                            role=role,  # type: ignore[arg-type]
                        )

    # 清理不再存在于最终活动图中的画板级悬空节点挂载（绝不删除 inbox_documents / knowledge_document_chunks）
    existing_refs = conn.execute(
        "SELECT bind_id, node_id, doc_id FROM thinking_node_references WHERE diary_id = ?",
        (target_board_id,),
    ).fetchall()
    for r in existing_refs:
        nid = str(r["node_id"])
        did = str(r["doc_id"])
        if nid not in node_ids or (nid, did) not in graph_pairs:
            conn.execute(
                "DELETE FROM thinking_node_references WHERE bind_id = ?",
                (r["bind_id"],),
            )

    if clear_rejected_unresolved and _has_unresolved_table_in_tx(conn):
        if not extract_graph_lite_doc_ids(final_graph):
            conn.execute(
                """
                DELETE FROM lite_sync_unresolved_refs
                WHERE store_key = ? AND source_board_id = ? AND repaired_ckpt_id IS NULL
                """,
                (store_key, source_board_id),
            )


# ── identity_ambiguous / legacy_ownership_conflict 独立归属处置 ──────────────


def _resolve_identity_or_ownership_conflict_in_tx(
    conn: sqlite3.Connection,
    *,
    row: sqlite3.Row,
    resolution: Literal["bind_existing", "keep_separate"],
    ts: str,
) -> dict[str, Any]:
    conflict_id = str(row["conflict_id"])
    reason = str(row["reason"])
    store_key = str(row["store_key"])
    source_board_id = str(row["source_board_id"])
    target_board_id = str(row["target_board_id"])
    try:
        details = json.loads(row["details_json"] or "{}")
        if not isinstance(details, dict):
            details = {}
    except (TypeError, ValueError):
        details = {}

    if resolution == "bind_existing":
        if reason == "identity_ambiguous":
            legacy_store_key = str(details.get("legacy_store_key") or "").strip()
            if not legacy_store_key:
                raise LiteConflictError("归属冲突缺少 legacy_store_key 核验依据，无法直接绑定既有画板")
            legacy_row = conn.execute(
                """
                SELECT * FROM lite_sync_ledger
                WHERE store_key = ? AND source_board_id = ?
                LIMIT 1
                """,
                (legacy_store_key, source_board_id),
            ).fetchone()
            if legacy_row is None:
                raise LiteConflictError("原旧来源账本记录已不存在，请刷新冲突列表后重试")
            resolved_target = str(legacy_row["target_board_id"])
            foreign_owner = conn.execute(
                """
                SELECT store_key FROM lite_sync_ledger
                WHERE target_board_id = ? AND store_key NOT IN (?, ?)
                LIMIT 1
                """,
                (resolved_target, legacy_store_key, store_key),
            ).fetchone()
            if foreign_owner is not None:
                raise LiteConflictError(
                    f"目标画板 {resolved_target} 已被其他来源占用，不能直接绑定，建议改选 keep_separate"
                )
            already_new = conn.execute(
                "SELECT 1 FROM lite_sync_ledger WHERE store_key = ? AND source_board_id = ? LIMIT 1",
                (store_key, source_board_id),
            ).fetchone()
            if already_new is not None:
                raise LiteConflictError("当前新来源已存在该画板账本，请刷新后核对")
            conn.execute(
                """
                UPDATE lite_sync_ledger
                SET store_key = ?, updated_at = ?
                WHERE store_key = ? AND source_board_id = ?
                """,
                (store_key, ts, legacy_store_key, source_board_id),
            )
            if _has_unresolved_table_in_tx(conn):
                conn.execute(
                    """
                    UPDATE lite_sync_unresolved_refs
                    SET store_key = ?, updated_at = ?
                    WHERE store_key = ? AND source_board_id = ?
                    """,
                    (store_key, ts, legacy_store_key, source_board_id),
                )
            has_doc_map = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='lite_sync_doc_map'"
                ).fetchone()
                is not None
            )
            if has_doc_map:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO lite_sync_doc_map(store_key, lite_doc_id, target_doc_id, updated_at)
                    SELECT ?, lite_doc_id, target_doc_id, ?
                    FROM lite_sync_doc_map
                    WHERE store_key = ?
                    """,
                    (store_key, ts, legacy_store_key),
                )
            final_target_board_id = resolved_target
        else:
            # legacy_ownership_conflict: 核对目标未被其他来源占用后再登记绑定
            foreign_owner = conn.execute(
                """
                SELECT store_key FROM lite_sync_ledger
                WHERE target_board_id = ? AND store_key <> ?
                LIMIT 1
                """,
                (target_board_id, store_key),
            ).fetchone()
            if foreign_owner is not None:
                raise LiteConflictError(
                    f"目标画板 {target_board_id} 已归属其他离线来源，不能绑定既有画板，请改选 keep_separate"
                )
            conn.execute(
                """
                INSERT INTO lite_sync_ledger(
                    store_key, source_board_id, target_board_id, last_updated_at,
                    imported_ckpt_ids_json, imported_ref_ids_json,
                    observed_ckpt_ids_json, observed_ref_ids_json,
                    suppressed_ckpt_ids_json, suppressed_ref_ids_json,
                    last_source_version, last_source_digest, last_target_digest,
                    last_source_graph_digest, last_target_graph_digest,
                    deleted_at, updated_at
                ) VALUES (?,?,?,'','[]','[]','[]','[]','[]','[]',0,'','','','',NULL,?)
                ON CONFLICT(store_key, source_board_id) DO UPDATE SET
                    target_board_id = excluded.target_board_id,
                    updated_at = excluded.updated_at
                """,
                (store_key, source_board_id, target_board_id, ts),
            )
            final_target_board_id = target_board_id
    else:
        # keep_separate: 为当前来源分配独立隔离的目标画板 ID，绝不修改既有画板
        isolated_target = f"board-lite-{hashlib.sha1(f'{store_key}:{source_board_id}'.encode('utf-8')).hexdigest()[:12]}"
        if isolated_target == target_board_id:
            isolated_target = f"board-lite-{hashlib.sha1(f'{store_key}:{source_board_id}:sep'.encode('utf-8')).hexdigest()[:12]}"
        conn.execute(
            """
            INSERT INTO lite_sync_ledger(
                store_key, source_board_id, target_board_id, last_updated_at,
                imported_ckpt_ids_json, imported_ref_ids_json,
                observed_ckpt_ids_json, observed_ref_ids_json,
                suppressed_ckpt_ids_json, suppressed_ref_ids_json,
                last_source_version, last_source_digest, last_target_digest,
                last_source_graph_digest, last_target_graph_digest,
                deleted_at, updated_at
            ) VALUES (?,?,?,'','[]','[]','[]','[]','[]','[]',0,'','','','',NULL,?)
            ON CONFLICT(store_key, source_board_id) DO UPDATE SET
                target_board_id = excluded.target_board_id,
                last_updated_at = '',
                deleted_at = NULL,
                updated_at = excluded.updated_at
            """,
            (store_key, source_board_id, isolated_target, ts),
        )
        final_target_board_id = isolated_target

    conn.execute(
        """
        UPDATE lite_sync_conflicts
        SET status = 'resolved',
            resolution = ?,
            target_board_id = ?,
            resolved_at = ?,
            updated_at = ?
        WHERE conflict_id = ?
        """,
        (resolution, final_target_board_id, ts, ts, conflict_id),
    )
    updated_row = conn.execute(
        "SELECT * FROM lite_sync_conflicts WHERE conflict_id = ? LIMIT 1",
        (conflict_id,),
    ).fetchone()
    assert updated_row is not None
    live_desktop = compute_desktop_state_snapshot_in_tx(conn, final_target_board_id)
    return {
        "conflict": _row_to_conflict_dict(updated_row, live_desktop=live_desktop),
        "target_board_id": final_target_board_id,
        "active_ckpt_id": live_desktop["desktop_ckpt_id"],
    }


# ── 统一原子冲突解决入口 ────────────────────────────────────────────────────


def resolve_lite_sync_conflict(
    db: Any,
    conflict_id: str,
    *,
    resolution: ConflictResolution,
    expected_conflict_revision: str | None = None,
    expected_desktop_state_token: str | None = None,
    expected_desktop_digest: str | None = None,
    expected_desktop_ckpt_id: str | None = None,
    check_desktop_ckpt_id: bool = False,
    expected_desktop_graph_digest: str | None = None,
    title: str | None = None,
    body: str | None = None,
    mood: str | None = None,
    energy: str | None = None,
    graph: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """在同一事务内解决离线同步冲突：强校验乐观并发版本、切换活动分支、修复文献并更新两侧基线。"""
    clean_id = (conflict_id or "").strip()
    if not clean_id:
        raise LiteConflictNotFound("冲突标识不能为空")
    all_valid = set(BOTH_MODIFIED_RESOLUTIONS) | set(OWNERSHIP_CONFLICT_RESOLUTIONS)
    if resolution not in all_valid:
        raise LiteConflictError(f"不支持的冲突解决方式：{resolution}")

    ts = now_iso()
    with db.transaction():
        if not has_conflicts_table(db._conn):
            raise LiteConflictNotFound(f"冲突 {clean_id} 不存在")
        row = db._conn.execute(
            "SELECT * FROM lite_sync_conflicts WHERE conflict_id = ? LIMIT 1",
            (clean_id,),
        ).fetchone()
        if row is None:
            raise LiteConflictNotFound(f"冲突 {clean_id} 不存在")
        if row["status"] != "open":
            raise LiteConflictError("该冲突已解决，无需重复处理")

        # D3：强校验冲突修订号，防止接受后来同步进来的新版来源内容
        live_revision = compute_conflict_revision(row)
        clean_expected_rev = (expected_conflict_revision or "").strip()
        if not clean_expected_rev:
            raise LiteConflictError(
                "解决冲突必须携带 expected_conflict_revision，请先刷新冲突列表并确认所见版本"
            )
        if clean_expected_rev != live_revision:
            raise LiteConflictError(
                "冲突内容已在读取后发生变化，请刷新冲突列表并重新确认后再提交"
            )

        reason = str(row["reason"])
        if reason in ("identity_ambiguous", "legacy_ownership_conflict"):
            if resolution not in OWNERSHIP_CONFLICT_RESOLUTIONS:
                raise LiteConflictError(
                    f"冲突类型 {reason} 仅支持归属处置（bind_existing / keep_separate），不可走正文合并入口"
                )
            return _resolve_identity_or_ownership_conflict_in_tx(
                db._conn,
                row=row,
                resolution=resolution,  # type: ignore[arg-type]
                ts=ts,
            )

        if resolution not in BOTH_MODIFIED_RESOLUTIONS:
            raise LiteConflictError(
                f"冲突类型 {reason} 仅支持 keep_desktop / accept_lite / merged"
            )

        store_key = str(row["store_key"])
        source_board_id = str(row["source_board_id"])
        target_board_id = str(row["target_board_id"])
        source_title = str(row["source_title"] or "未命名思考画板")
        source_body = str(row["source_body"] or "")
        source_mood = row["source_mood"]
        source_energy = row["source_energy"]
        source_version = int(row["source_version"] or 0)
        source_digest = str(row["source_digest"] or "")
        source_graph_digest = str(row["source_graph_digest"] or "")
        source_ckpt_id = row["source_ckpt_id"]
        try:
            details = json.loads(row["details_json"] or "{}")
            if not isinstance(details, dict):
                details = {}
        except (TypeError, ValueError):
            details = {}

        # D3：写事务内同步核对实时桌面正文摘要与活动图谱版本
        live_desktop = compute_desktop_state_snapshot_in_tx(db._conn, target_board_id)
        board_row = live_desktop["board_row"]
        if board_row is None:
            raise LiteConflictError(f"目标画板 {target_board_id} 不存在或已被删除")

        clean_expected_desktop_token = (expected_desktop_state_token or "").strip()
        has_explicit_desktop_fields = (
            expected_desktop_digest is not None and expected_desktop_graph_digest is not None
        )
        if not clean_expected_desktop_token and not has_explicit_desktop_fields:
            raise LiteConflictError(
                "解决双端修改冲突必须携带 expected_desktop_state_token（或桌面正文与图谱摘要），请刷新后重试"
            )
        if clean_expected_desktop_token and clean_expected_desktop_token != live_desktop["desktop_state_token"]:
            raise LiteConflictError(
                "桌面画板正文或活动图谱在读取冲突后已被修改，请刷新冲突列表后重新确认"
            )
        if expected_desktop_digest is not None and expected_desktop_digest != live_desktop["desktop_digest"]:
            raise LiteConflictError(
                "桌面画板正文在读取冲突后已被修改，请刷新冲突列表后重新确认"
            )
        if (
            expected_desktop_graph_digest is not None
            and expected_desktop_graph_digest != live_desktop["desktop_graph_digest"]
        ):
            raise LiteConflictError(
                "桌面画板活动图谱在读取冲突后已被修改，请刷新冲突列表后重新确认"
            )
        if check_desktop_ckpt_id and expected_desktop_ckpt_id != live_desktop["desktop_ckpt_id"]:
            raise LiteConflictError(
                "桌面画板活动检查点在读取冲突后已切换，请刷新冲突列表后重新确认"
            )

        active_ckpt_row = select_latest_active_checkpoint_row(db._conn, target_board_id)
        final_active_ckpt_id: str | None = str(active_ckpt_row["ckpt_id"]) if active_ckpt_row else None
        pending_bindings = _merge_pending_ref_bindings([], details.get("pending_ref_bindings"))
        effective_source_graph_digest = source_graph_digest

        if resolution == "keep_desktop":
            final_title = str(board_row["title"] or "未命名思考画板")
            final_body = str(board_row["body"] or "")
            final_mood = board_row["mood"]
            final_energy = board_row["energy"]
            final_graph = (
                normalize_graph_state(parse_graph_json_safe(active_ckpt_row["graph_json"]))
                if active_ckpt_row is not None
                else {"nodes": [], "edges": []}
            )
            _reconcile_board_references_in_tx(
                db,
                store_key=store_key,
                source_board_id=source_board_id,
                target_board_id=target_board_id,
                final_graph=final_graph,
                pending_bindings=pending_bindings,
                attach_from_pending=False,
                clear_rejected_unresolved=True,
            )
        elif resolution == "accept_lite":
            final_title = source_title
            final_body = source_body
            final_mood = source_mood
            final_energy = source_energy
            source_graph_changed_flag = details.get("source_graph_changed")
            keep_desktop_graph_only = source_graph_changed_flag is False

            if keep_desktop_graph_only:
                # D1/D5：副库仅改标题/元数据而未改图时，保留桌面活动图（保护样本排除与来源属性），
                # 若正文文本与桌面活动检查点快照不同则追加一条正文对齐检查点。
                desktop_graph = (
                    normalize_graph_state(parse_graph_json_safe(active_ckpt_row["graph_json"]))
                    if active_ckpt_row is not None
                    else {"nodes": [], "edges": []}
                )
                monotonic_ts = max(str(board_row["updated_at"] or ""), ts)
                db._conn.execute(
                    """
                    UPDATE thinking_boards
                    SET title = ?, body = ?, mood = ?, energy = ?, updated_at = ?
                    WHERE board_id = ?
                    """,
                    (final_title, final_body, final_mood, final_energy, monotonic_ts, target_board_id),
                )
                if active_ckpt_row is None or str(active_ckpt_row["diary_body_snapshot"] or "") != final_body:
                    aligned_ckpt_id = f"ckpt-align-{uuid.uuid4().hex[:12]}"
                    _insert_repair_or_aligned_checkpoint_in_tx(
                        db._conn,
                        ckpt_id=aligned_ckpt_id,
                        diary_id=target_board_id,
                        parent_ckpt_id=str(active_ckpt_row["ckpt_id"]) if active_ckpt_row is not None else None,
                        branch_name=str(active_ckpt_row["branch_name"] or "main") if active_ckpt_row is not None else "main",
                        body_snapshot=final_body,
                        graph=desktop_graph,
                        pinned_rag_json=str(active_ckpt_row["pinned_rag_json"] or "[]") if active_ckpt_row is not None else "[]",
                        prefix_pinned_rag_json=active_ckpt_row["prefix_pinned_rag_json"] if active_ckpt_row is not None else "[]",
                        metrics={"synced_from": "conflict_accept_meta", "conflict_id": clean_id},
                        profile_snapshot=active_ckpt_row["profile_snapshot"] if active_ckpt_row is not None else None,
                        trigger_kind="manual",
                        created_at=monotonic_ts,
                    )
                    final_active_ckpt_id = aligned_ckpt_id
                final_graph = desktop_graph
                _reconcile_board_references_in_tx(
                    db,
                    store_key=store_key,
                    source_board_id=source_board_id,
                    target_board_id=target_board_id,
                    final_graph=final_graph,
                    pending_bindings=pending_bindings,
                    attach_from_pending=False,
                    clear_rejected_unresolved=True,
                )
            else:
                if not source_ckpt_id:
                    raise LiteConflictError(
                        "待接受的副库冲突缺少对应图谱检查点，无法保证正文与图谱同版本生效，请先重新同步"
                    )
                # 先校验该待处理分支的离线文献依赖是否均已就绪（D6：未就绪在改写任何表前返回 409）
                target_ckpt_row = db._conn.execute(
                    "SELECT * FROM thought_checkpoints WHERE ckpt_id = ? AND diary_id = ? LIMIT 1",
                    (str(source_ckpt_id), target_board_id),
                ).fetchone()
                if target_ckpt_row is None:
                    raise LiteConflictError(f"待接受的来源检查点 {source_ckpt_id} 不存在")
                raw_promoted_graph = parse_graph_json_safe(target_ckpt_row["graph_json"])
                unresolved_lids = extract_graph_lite_doc_ids(raw_promoted_graph)
                if unresolved_lids:
                    active_doc_map = _load_active_store_doc_map_in_tx(db._conn, store_key)
                    missing_lids = sorted(lid for lid in unresolved_lids if lid not in active_doc_map)
                    if missing_lids:
                        raise LiteConflictError(
                            f"待接受分支仍存在未完成入库的离线文献依赖（{', '.join(missing_lids)}），请先重新同步补入文献后再接受"
                        )

                # D4：共用统一事务内分支激活器提升待处理分支
                promoted, _, _ = activate_checkpoint_branch_in_tx(
                    db._conn,
                    diary_id=target_board_id,
                    target_ckpt_id=str(source_ckpt_id),
                    allow_pending_conflict_branch=True,
                )
                # D6：同事务内追加修复子检查点并激活，解决返回后立即可读正式 src-... 引用
                final_active_ckpt_id, final_graph = _repair_graph_dependencies_for_accept_in_tx(
                    db._conn,
                    store_key=store_key,
                    source_board_id=source_board_id,
                    target_board_id=target_board_id,
                    promoted_row=promoted,
                    ts=ts,
                )
                effective_source_graph_digest = graph_state_digest(final_graph)
                monotonic_ts = max(str(board_row["updated_at"] or ""), ts)
                db._conn.execute(
                    """
                    UPDATE thinking_boards
                    SET title = ?, body = ?, mood = ?, energy = ?, updated_at = ?
                    WHERE board_id = ?
                    """,
                    (final_title, final_body, final_mood, final_energy, monotonic_ts, target_board_id),
                )
                _reconcile_board_references_in_tx(
                    db,
                    store_key=store_key,
                    source_board_id=source_board_id,
                    target_board_id=target_board_id,
                    final_graph=final_graph,
                    pending_bindings=pending_bindings,
                    attach_from_pending=True,
                    clear_rejected_unresolved=True,
                )
        else:
            # merged: 写入合并后正文与新活动检查点（同样校验并修复离线引用、核对节点挂载）
            try:
                if title is not None:
                    if not isinstance(title, str):
                        raise LiteConflictError("思考画板标题必须为字符串")
                    if title.replace("\0", "").strip():
                        final_title = _normalize_board_title(title)
                    else:
                        fallback_title = str(board_row["title"] or "").replace("\0", "").strip()
                        final_title = fallback_title[:120] if fallback_title else "未命名思考画板"
                else:
                    fallback_title = str(board_row["title"] or "").replace("\0", "").strip()
                    final_title = fallback_title[:120] if fallback_title else "未命名思考画板"

                if body is not None:
                    if not isinstance(body, str):
                        raise LiteConflictError("思考画板正文必须为字符串")
                    final_body = _normalize_board_body(body)
                else:
                    final_body = str(board_row["body"] or "").replace("\0", "")[:50_000]

                if mood is not None:
                    if not isinstance(mood, str):
                        raise LiteConflictError("思考画板心情必须为字符串")
                    final_mood = _normalize_optional_tag(mood, "心情")
                else:
                    raw_existing_mood = board_row["mood"]
                    final_mood = (
                        raw_existing_mood.replace("\0", "").strip()[:40] or None
                        if isinstance(raw_existing_mood, str)
                        else None
                    )

                if energy is not None:
                    if not isinstance(energy, str):
                        raise LiteConflictError("思考画板精力必须为字符串")
                    final_energy = _normalize_optional_tag(energy, "精力")
                else:
                    raw_existing_energy = board_row["energy"]
                    final_energy = (
                        raw_existing_energy.replace("\0", "").strip()[:40] or None
                        if isinstance(raw_existing_energy, str)
                        else None
                    )
            except ThinkingBoardError as exc:
                raise LiteConflictError(str(exc)) from exc
            if graph is not None:
                candidate_graph = normalize_graph_state(graph)
            elif active_ckpt_row is not None:
                candidate_graph = normalize_graph_state(parse_graph_json_safe(active_ckpt_row["graph_json"]))
            else:
                candidate_graph = {"nodes": [], "edges": []}

            merged_lids = extract_graph_lite_doc_ids(candidate_graph)
            if merged_lids:
                active_doc_map = _load_active_store_doc_map_in_tx(db._conn, store_key)
                missing_lids = sorted(lid for lid in merged_lids if lid not in active_doc_map)
                if missing_lids:
                    raise LiteConflictError(
                        f"合并图谱包含尚未完成入库的离线文献依赖（{', '.join(missing_lids)}），请先重新同步补入文献后再提交"
                    )
                doc_contents: dict[str, str] = {}
                needed_docs = collect_needed_target_doc_ids([candidate_graph], active_doc_map)
                batch_load_doc_contents_in_tx(db._conn, needed_docs, doc_contents)
                final_graph = rewrite_graph_doc_ids(candidate_graph, active_doc_map, doc_contents)
            else:
                final_graph = candidate_graph

            monotonic_ts = max(str(board_row["updated_at"] or ""), ts)
            db._conn.execute(
                """
                UPDATE thinking_boards
                SET title = ?, body = ?, mood = ?, energy = ?, updated_at = ?
                WHERE board_id = ?
                """,
                (final_title, final_body, final_mood, final_energy, monotonic_ts, target_board_id),
            )
            merged_ckpt_id = f"ckpt-merge-{uuid.uuid4().hex[:12]}"
            parent_id = str(active_ckpt_row["ckpt_id"]) if active_ckpt_row is not None else None
            _insert_repair_or_aligned_checkpoint_in_tx(
                db._conn,
                ckpt_id=merged_ckpt_id,
                diary_id=target_board_id,
                parent_ckpt_id=parent_id,
                branch_name=str(active_ckpt_row["branch_name"] or "main") if active_ckpt_row is not None else "main",
                body_snapshot=final_body,
                graph=final_graph,
                pinned_rag_json=str(active_ckpt_row["pinned_rag_json"] or "[]") if active_ckpt_row is not None else "[]",
                prefix_pinned_rag_json=active_ckpt_row["prefix_pinned_rag_json"] if active_ckpt_row is not None else "[]",
                metrics={"synced_from": "conflict_merge", "conflict_id": clean_id},
                profile_snapshot=active_ckpt_row["profile_snapshot"] if active_ckpt_row is not None else None,
                trigger_kind="manual",
                created_at=monotonic_ts,
            )
            final_active_ckpt_id = merged_ckpt_id
            _reconcile_board_references_in_tx(
                db,
                store_key=store_key,
                source_board_id=source_board_id,
                target_board_id=target_board_id,
                final_graph=final_graph,
                pending_bindings=pending_bindings,
                attach_from_pending=True,
                clear_rejected_unresolved=True,
            )

        final_target_digest = board_content_digest(
            title=final_title,
            body=final_body,
            mood=final_mood,
            energy=final_energy,
        )
        final_target_graph_digest = graph_state_digest(final_graph)

        # 若 source_ckpt_id 在冲突解决前已被文献补入，同步将 last_source_graph_digest 推进至正式映射后的 v2 摘要
        if source_ckpt_id and resolution != "accept_lite":
            src_row = db._conn.execute(
                "SELECT graph_json FROM thought_checkpoints WHERE ckpt_id = ? LIMIT 1",
                (str(source_ckpt_id),),
            ).fetchone()
            if src_row is not None:
                src_graph = parse_graph_json_safe(src_row["graph_json"])
                store_doc_map = _load_active_store_doc_map_in_tx(db._conn, store_key)
                if store_doc_map:
                    doc_contents_src: dict[str, str] = {}
                    needed_src = collect_needed_target_doc_ids([src_graph], store_doc_map)
                    batch_load_doc_contents_in_tx(db._conn, needed_src, doc_contents_src)
                    src_graph = rewrite_graph_doc_ids(src_graph, store_doc_map, doc_contents_src)
                effective_source_graph_digest = graph_state_digest(src_graph)

        # 同一事务内更新账本双端基线，确保解决后下一次单端更新不再误报冲突
        ledger_cols = {
            str(r[1]) for r in db._conn.execute("PRAGMA table_info(lite_sync_ledger)").fetchall()
        }
        if {"last_source_graph_digest", "last_target_graph_digest"} <= ledger_cols:
            db._conn.execute(
                """
                UPDATE lite_sync_ledger
                SET last_source_version = MAX(last_source_version, ?),
                    last_source_digest = CASE WHEN ? <> '' THEN ? ELSE last_source_digest END,
                    last_source_graph_digest = CASE WHEN ? <> '' THEN ? ELSE last_source_graph_digest END,
                    last_target_digest = ?,
                    last_target_graph_digest = ?,
                    updated_at = ?
                WHERE store_key = ? AND source_board_id = ?
                """,
                (
                    source_version,
                    source_digest,
                    source_digest,
                    effective_source_graph_digest,
                    effective_source_graph_digest,
                    final_target_digest,
                    final_target_graph_digest,
                    ts,
                    store_key,
                    source_board_id,
                ),
            )
        else:
            db._conn.execute(
                """
                UPDATE lite_sync_ledger
                SET last_source_version = MAX(last_source_version, ?),
                    last_source_digest = CASE WHEN ? <> '' THEN ? ELSE last_source_digest END,
                    last_target_digest = ?,
                    updated_at = ?
                WHERE store_key = ? AND source_board_id = ?
                """,
                (
                    source_version,
                    source_digest,
                    source_digest,
                    final_target_digest,
                    ts,
                    store_key,
                    source_board_id,
                ),
            )

        db._conn.execute(
            """
            UPDATE lite_sync_conflicts
            SET status = 'resolved',
                resolution = ?,
                resolved_at = ?,
                updated_at = ?
            WHERE conflict_id = ?
            """,
            (resolution, ts, ts, clean_id),
        )
        updated_row = db._conn.execute(
            "SELECT * FROM lite_sync_conflicts WHERE conflict_id = ? LIMIT 1",
            (clean_id,),
        ).fetchone()
        assert updated_row is not None
        final_desktop = compute_desktop_state_snapshot_in_tx(db._conn, target_board_id)

    return {
        "conflict": _row_to_conflict_dict(updated_row, live_desktop=final_desktop),
        "target_board_id": target_board_id,
        "active_ckpt_id": final_active_ckpt_id,
    }


# ── 三路语义卡片级差异对比与无损并集合流预览 ──────────────────────────────────

_SEMANTIC_DIFF_FIELD_ORDER: tuple[str, ...] = (
    "label",
    "kind",
    "dev_status",
    "note",
    "tag",
    "icon",
    "parent_id",
    "stage",
    "ai_review",
    "latex",
    "insert_skeleton",
    "ref_doc_ids",
    "origin",
    "personal_eligible",
    "evidence",
)


def _diff_semantic_node_fields(desktop_node: dict[str, Any], lite_node: dict[str, Any]) -> list[str]:
    d_can = _canonical_v2_node(desktop_node)
    l_can = _canonical_v2_node(lite_node)
    changed: list[str] = []
    for key in _SEMANTIC_DIFF_FIELD_ORDER:
        if d_can.get(key) != l_can.get(key):
            changed.append(key)
    return changed


def _split_nonempty_paragraphs(text: str) -> list[str]:
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    return [chunk.strip() for chunk in normalized.split("\n\n") if chunk.strip()]


def _merge_conflict_bodies(
    desktop_body: str,
    lite_body: str,
) -> tuple[str, list[str], list[str]]:
    """构造不破坏桌面既有原文证据区间 [start, end) 的无损并集正文草案。"""
    d_norm = (desktop_body or "").replace("\r\n", "\n").replace("\r", "\n")
    l_norm = (lite_body or "").replace("\r\n", "\n").replace("\r", "\n")
    d_paras = _split_nonempty_paragraphs(d_norm)
    l_paras = _split_nonempty_paragraphs(l_norm)
    d_set = set(d_paras)
    l_set = set(l_paras)

    desktop_only_paras = [p for p in d_paras if p not in l_set and p not in l_norm]
    lite_only_paras: list[str] = []
    seen_lite: set[str] = set()
    for p in l_paras:
        if p not in d_set and p not in d_norm and p not in seen_lite:
            seen_lite.add(p)
            lite_only_paras.append(p)

    if d_norm.strip() == l_norm.strip() or not l_norm.strip():
        merged = desktop_body or ""
    elif not d_norm.strip():
        merged = lite_body or ""
    elif lite_only_paras:
        prefix = (desktop_body or "").rstrip()
        merged = f"{prefix}\n\n" + "\n\n".join(lite_only_paras)
    else:
        merged = desktop_body or ""
    return merged, desktop_only_paras, lite_only_paras


def build_lossless_union_graph(
    desktop_graph: dict[str, Any] | None,
    lite_graph: dict[str, Any] | None,
    *,
    merged_body: str = "",
    prefer_lite_node_ids: set[str] | None = None,
) -> dict[str, Any]:
    """合并桌面活动图谱与插件副库图谱：保留桌面排布坐标、消除单树多父与父子环、对齐原文引用区间。"""
    d_norm = normalize_graph_state(desktop_graph if isinstance(desktop_graph, dict) else {"nodes": [], "edges": []})
    l_norm = preserve_desktop_ui_fields(
        lite_graph if isinstance(lite_graph, dict) else {"nodes": [], "edges": []},
        d_norm,
    )
    d_by_id = {str(n["id"]): n for n in d_norm["nodes"]}
    l_by_id = {str(n["id"]): n for n in l_norm["nodes"]}
    prefer_lite = prefer_lite_node_ids or set()
    incoming_priority_ids = (set(l_by_id) - set(d_by_id)) | set(prefer_lite)

    merged_nodes: list[dict[str, Any]] = []
    for d_node in d_norm["nodes"]:
        nid = str(d_node["id"])
        l_node = l_by_id.get(nid)
        if l_node is None:
            merged_nodes.append(dict(d_node))
            continue
        chosen = dict(l_node if nid in prefer_lite else d_node)
        # 无损合并两侧已挂载的文献 doc_id 列表
        d_refs = d_node.get("ref_doc_ids") if isinstance(d_node.get("ref_doc_ids"), list) else []
        l_refs = l_node.get("ref_doc_ids") if isinstance(l_node.get("ref_doc_ids"), list) else []
        combined_refs = list(
            dict.fromkeys(
                str(r).strip()
                for r in [*d_refs, *l_refs]
                if isinstance(r, str) and str(r).strip()
            )
        )
        if combined_refs:
            chosen["ref_doc_ids"] = combined_refs
        merged_nodes.append(chosen)

    for l_node in l_norm["nodes"]:
        nid = str(l_node["id"])
        if nid not in d_by_id:
            merged_nodes.append(dict(l_node))

    merged_by_id = {str(n["id"]): n for n in merged_nodes}

    # 1. 清理悬空 parent_id 并消除跨端并发重挂导致的父子环
    for node in merged_nodes:
        pid = node.get("parent_id")
        if not isinstance(pid, str) or pid not in merged_by_id or pid == node["id"]:
            node["parent_id"] = None

    for node in merged_nodes:
        chain: list[str] = []
        visited: set[str] = set()
        cur_id: str | None = str(node["id"])
        while cur_id is not None and cur_id in merged_by_id:
            if cur_id in visited:
                cycle_start = chain.index(cur_id)
                cycle_ids = chain[cycle_start:]
                victim_id = next(
                    (cid for cid in reversed(cycle_ids) if cid in incoming_priority_ids),
                    cycle_ids[-1],
                )
                merged_by_id[victim_id]["parent_id"] = None
                break
            visited.add(cur_id)
            chain.append(cur_id)
            next_parent = merged_by_id[cur_id].get("parent_id")
            cur_id = str(next_parent) if isinstance(next_parent, str) and next_parent else None

    # 2. 依据唯一 parent_id 重建单树连线，并去重合并两侧跨分支引用边（edge_kind == 'reference_link'）
    existing_tree_edges: dict[tuple[str, str], dict[str, Any]] = {}
    for e in [*d_norm["edges"], *l_norm["edges"]]:
        if str(e.get("edge_kind") or "tree") != "reference_link":
            key = (str(e["from"]), str(e["to"]))
            if key not in existing_tree_edges:
                existing_tree_edges[key] = e

    merged_edges: list[dict[str, Any]] = []
    used_edge_ids: set[str] = set()
    for node in merged_nodes:
        nid = str(node["id"])
        pid = node.get("parent_id")
        if isinstance(pid, str) and pid in merged_by_id:
            template = existing_tree_edges.get((pid, nid))
            raw_eid = str(template["id"]) if template is not None else f"e_{pid}_{nid}"[:80]
            eid = raw_eid if raw_eid not in used_edge_ids else f"e_{pid}_{nid}_{len(used_edge_ids)}"[:80]
            used_edge_ids.add(eid)
            merged_edges.append(
                {
                    "id": eid,
                    "from": pid,
                    "to": nid,
                    "relation": str(template.get("relation") or "") if template is not None else "",
                    "edge_kind": "tree",
                }
            )

    seen_ref_triples: set[tuple[str, str, str]] = set()
    for e in [*d_norm["edges"], *l_norm["edges"]]:
        if str(e.get("edge_kind") or "tree") != "reference_link":
            continue
        src = str(e.get("from") or "")
        dst = str(e.get("to") or "")
        rel = str(e.get("relation") or "")
        if not src or not dst or src == dst or src not in merged_by_id or dst not in merged_by_id:
            continue
        triple = (src, dst, rel)
        if triple in seen_ref_triples:
            continue
        seen_ref_triples.add(triple)
        raw_eid = str(e.get("id") or f"eref_{src}_{dst}"[:80])
        eid = raw_eid if raw_eid not in used_edge_ids else f"eref_{src}_{dst}_{len(used_edge_ids)}"[:80]
        used_edge_ids.add(eid)
        merged_edges.append(
            {
                "id": eid,
                "from": src,
                "to": dst,
                "relation": rel,
                "edge_kind": "reference_link",
            }
        )

    # 3. 核验或重锚定正文证据区间，防止失效切片偏移
    if merged_body is not None:
        for node in merged_nodes:
            ev = node.get("evidence")
            if not isinstance(ev, dict):
                continue
            src_type = ev.get("source_type")
            if src_type is not None and src_type != "diary_body":
                continue
            quote_str = ev.get("quote")
            start = ev.get("start")
            end = ev.get("end")
            if (
                isinstance(quote_str, str)
                and quote_str
                and isinstance(start, int)
                and isinstance(end, int)
                and 0 <= start < end <= len(merged_body)
                and merged_body[start:end] == quote_str
            ):
                continue
            if isinstance(quote_str, str) and quote_str:
                found_idx = merged_body.find(quote_str)
                if found_idx >= 0:
                    node["evidence"] = {
                        **ev,
                        "start": found_idx,
                        "end": found_idx + len(quote_str),
                    }
                    continue
            node.pop("evidence", None)

    return normalize_graph_state({"nodes": merged_nodes, "edges": merged_edges})


def build_lite_conflict_preview(
    db: Any,
    conflict_id: str,
) -> dict[str, Any]:
    """在单次只读快照内加载双端冲突详情、卡片级三路语义差异与无损并集合流草案。"""
    clean_id = (conflict_id or "").strip()
    if not clean_id:
        raise LiteConflictNotFound("冲突标识不能为空")

    snap_ctx = db.read_snapshot() if hasattr(db, "read_snapshot") else db._lock
    with snap_ctx:
        if not has_conflicts_table(db._conn):
            raise LiteConflictNotFound(f"冲突 {clean_id} 不存在")
        row = db._conn.execute(
            "SELECT * FROM lite_sync_conflicts WHERE conflict_id = ? LIMIT 1",
            (clean_id,),
        ).fetchone()
        if row is None:
            raise LiteConflictNotFound(f"冲突 {clean_id} 不存在")

        store_key = str(row["store_key"])
        target_board_id = str(row["target_board_id"])
        reason = str(row["reason"])
        live_desktop = compute_desktop_state_snapshot_in_tx(db._conn, target_board_id)
        conflict_dict = _row_to_conflict_dict(row, live_desktop=live_desktop, include_body=True)

        board_row = live_desktop["board_row"]
        desktop_title = str(board_row["title"] or "未命名思考画板") if board_row is not None else "目标画板不存在"
        desktop_body = str(board_row["body"] or "") if board_row is not None else ""
        desktop_mood = board_row["mood"] if board_row is not None else None
        desktop_energy = board_row["energy"] if board_row is not None else None

        active_ckpt_row = (
            select_latest_active_checkpoint_row(db._conn, target_board_id)
            if board_row is not None
            else None
        )
        desktop_ckpt_id = str(active_ckpt_row["ckpt_id"]) if active_ckpt_row is not None else None
        desktop_graph = (
            normalize_graph_state(parse_graph_json_safe(active_ckpt_row["graph_json"]))
            if active_ckpt_row is not None
            else {"nodes": [], "edges": []}
        )

        source_title = str(row["source_title"] or desktop_title or "未命名思考画板")
        source_body = str(row["source_body"] or "")
        source_mood = row["source_mood"]
        source_energy = row["source_energy"]
        source_ckpt_id = str(row["source_ckpt_id"]) if row["source_ckpt_id"] else None
        details = conflict_dict.get("details") if isinstance(conflict_dict.get("details"), dict) else {}
        source_graph_changed = details.get("source_graph_changed") is not False

        unresolved_lite_doc_ids: list[str] = []
        if reason != "both_modified":
            lite_graph: dict[str, Any] = {"nodes": [], "edges": []}
        elif not source_graph_changed:
            lite_graph = normalize_graph_state(desktop_graph)
        elif source_ckpt_id:
            src_ckpt_row = db._conn.execute(
                "SELECT graph_json FROM thought_checkpoints WHERE ckpt_id = ? AND diary_id = ? LIMIT 1",
                (source_ckpt_id, target_board_id),
            ).fetchone()
            if src_ckpt_row is not None:
                raw_src_graph = normalize_graph_state(parse_graph_json_safe(src_ckpt_row["graph_json"]))
                lids = extract_graph_lite_doc_ids(raw_src_graph)
                active_doc_map = _load_active_store_doc_map_in_tx(db._conn, store_key) if lids else {}
                if lids:
                    unresolved_lite_doc_ids = sorted(lid for lid in lids if lid not in active_doc_map)
                if active_doc_map:
                    doc_contents: dict[str, str] = {}
                    needed_docs = collect_needed_target_doc_ids([raw_src_graph], active_doc_map)
                    batch_load_doc_contents_in_tx(db._conn, needed_docs, doc_contents)
                    raw_src_graph = rewrite_graph_doc_ids(raw_src_graph, active_doc_map, doc_contents)
                lite_graph = preserve_desktop_ui_fields(raw_src_graph, desktop_graph)
            else:
                lite_graph = {"nodes": [], "edges": []}
        else:
            lite_graph = {"nodes": [], "edges": []}

    d_nodes_by_id = {str(n["id"]): n for n in desktop_graph["nodes"]}
    l_nodes_by_id = {str(n["id"]): n for n in lite_graph["nodes"]}

    desktop_only_cards: list[dict[str, Any]] = []
    lite_only_cards: list[dict[str, Any]] = []
    modified_cards: list[dict[str, Any]] = []
    shared_unchanged_count = 0

    for d_node in desktop_graph["nodes"]:
        nid = str(d_node["id"])
        l_node = l_nodes_by_id.get(nid)
        if l_node is None:
            desktop_only_cards.append(d_node)
            continue
        changed_fields = _diff_semantic_node_fields(d_node, l_node)
        if not changed_fields:
            shared_unchanged_count += 1
        else:
            modified_cards.append(
                {
                    "node_id": nid,
                    "changed_fields": changed_fields,
                    "desktop_node": d_node,
                    "lite_node": l_node,
                }
            )

    for l_node in lite_graph["nodes"]:
        nid = str(l_node["id"])
        if nid not in d_nodes_by_id:
            lite_only_cards.append(l_node)

    suggested_body, desktop_only_paras, lite_only_paras = _merge_conflict_bodies(
        desktop_body,
        source_body,
    )
    suggested_title = (
        desktop_title
        if desktop_title and desktop_title != "未命名思考画板"
        else (source_title or "未命名思考画板")
    )
    suggested_mood = desktop_mood if desktop_mood else source_mood
    suggested_energy = desktop_energy if desktop_energy else source_energy
    suggested_graph = (
        build_lossless_union_graph(
            desktop_graph,
            lite_graph,
            merged_body=suggested_body,
        )
        if reason == "both_modified"
        else desktop_graph
    )

    return {
        "conflict": conflict_dict,
        "desktop": {
            "board_exists": board_row is not None,
            "title": desktop_title,
            "body": desktop_body,
            "mood": desktop_mood,
            "energy": desktop_energy,
            "ckpt_id": desktop_ckpt_id,
            "graph": desktop_graph,
        },
        "lite": {
            "title": source_title,
            "body": source_body,
            "mood": source_mood,
            "energy": source_energy,
            "ckpt_id": source_ckpt_id,
            "graph": lite_graph,
            "source_graph_changed": source_graph_changed,
            "unresolved_lite_doc_ids": unresolved_lite_doc_ids,
        },
        "diff": {
            "title_changed": desktop_title != source_title,
            "body_changed": desktop_body.strip() != source_body.strip(),
            "mood_changed": (desktop_mood or None) != (source_mood or None),
            "energy_changed": (desktop_energy or None) != (source_energy or None),
            "shared_unchanged_count": shared_unchanged_count,
            "desktop_only_cards": desktop_only_cards,
            "lite_only_cards": lite_only_cards,
            "modified_cards": modified_cards,
            "desktop_only_paragraphs": desktop_only_paras,
            "lite_only_paragraphs": lite_only_paras,
        },
        "suggested_merge": {
            "title": suggested_title,
            "body": suggested_body,
            "mood": suggested_mood,
            "energy": suggested_energy,
            "graph": suggested_graph,
        },
    }
