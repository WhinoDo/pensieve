"""Pensieve 插件独立轻量 SQLite 存储（零外部依赖，仅用 Python 标准库 sqlite3）。

当用户尚未安装或未启动 Pensieve 桌面端（或未配置 PENSIEVE_AGENT_TOKEN）时，
``tools/pensieve_agent.py`` 自动回退到此模块，保证 Antigravity、Codex 与 Claude Code
离线思考画板开箱即用；同时将副库路径登记到 ``~/.pensieve/lite-stores.json``，
供下次 Pensieve 桌面端启动时自动静默合入主库。
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import random
import secrets
import sqlite3
import tempfile
import threading
import time
from typing import Any
import unicodedata
import re
import uuid

MAX_STAGE_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_STAGE_TEXT_CHARS = 1_000_000
TEXT_FILE_EXTENSIONS = frozenset({".md", ".markdown", ".txt", ".tex", ".rst", ".json"})
MAX_REGISTERED_STORES = 32

VALID_CARD_KINDS = frozenset(
    {"issue", "conclusion", "formula", "fact", "action", "option", "pro", "con", "ghost_question", "source"}
)
VALID_NODE_ORIGINS = frozenset({"body", "node_input", "reference", "ai_diverged"})
VALID_NODE_STAGES = frozenset({"committed", "candidate"})
VALID_DEV_STATUSES = frozenset({"open", "investigating", "located", "verified", "pitfall"})
VALID_EDGE_KINDS = frozenset({"tree", "reference_link"})
VALID_EVIDENCE_SOURCE_TYPES = frozenset({"diary_body", "node_note", "inbox_doc"})

MAX_NODE_ID_CHARS = 64
MAX_TAG_CHARS = 12
MAX_ICON_CHARS = 8
MAX_LABEL_CHARS = 240
MAX_NOTE_CHARS = 8000
MAX_AI_REVIEW_CHARS = 2000
MAX_LATEX_CHARS = 600
MAX_EDGE_ID_CHARS = 80
MAX_EDGE_RELATION_CHARS = 40
MAX_EVIDENCE_ID_CHARS = 128


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def default_lite_db_path(data_dir: str | Path | None = None) -> Path:
    explicit = str(data_dir or "").strip() or os.environ.get("PENSIEVE_PLUGIN_DATA", "").strip()
    if explicit:
        return Path(explicit).expanduser() / "plugin-boards.db"
    return Path.home() / ".pensieve" / "plugin-boards.db"


def default_lite_registry_path() -> Path:
    explicit = os.environ.get("PENSIEVE_LITE_REGISTRY_PATH", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return Path.home() / ".pensieve" / "lite-stores.json"


def _temp_root_candidates() -> tuple[Path, ...]:
    raw_roots = [tempfile.gettempdir()]
    if os.name == "posix":
        raw_roots.extend(["/tmp", "/private/tmp"])
    roots: list[Path] = []
    for raw in raw_roots:
        try:
            resolved = Path(raw).resolve()
        except OSError:
            continue
        if resolved not in roots:
            roots.append(resolved)
    return tuple(roots)


def is_temp_test_store_path(path: str | Path) -> bool:
    """判断路径是否位于系统临时目录或 pytest 沙箱内，防止测试副库污染本机真实登记表。"""
    raw_path = Path(path).expanduser()
    raw_parts_lower = {p.lower() for p in raw_path.parts}
    if any(p.startswith("pytest-of-") or p.startswith("pensieve-tests-") for p in raw_parts_lower):
        return True
    try:
        resolved = raw_path.resolve()
    except OSError:
        return True
    for tmp_root in _temp_root_candidates():
        try:
            if resolved == tmp_root or resolved.is_relative_to(tmp_root):
                return True
        except ValueError:
            continue
    resolved_parts_lower = {p.lower() for p in resolved.parts}
    return any(
        p.startswith("pytest-of-") or p.startswith("pensieve-tests-")
        for p in resolved_parts_lower
    )


def register_lite_store_path(
    db_path: str | Path,
    *,
    registry_path: str | Path | None = None,
) -> None:
    """将副库绝对路径幂等登记到本机索引文件，供桌面端启动自动扫描合入。"""
    try:
        resolved_db_path = Path(db_path).expanduser().resolve()
        resolved_db = str(resolved_db_path)
        reg_file = Path(registry_path).expanduser() if registry_path else default_lite_registry_path()
        resolved_reg_file = reg_file.resolve()
        reg_is_temp = is_temp_test_store_path(resolved_reg_file)
        if not reg_is_temp and (
            os.environ.get("PENSIEVE_SMOKE_TEST") == "1"
            or is_temp_test_store_path(db_path)
            or is_temp_test_store_path(resolved_db_path)
        ):
            # 严禁将临时目录/pytest/冒烟测试副库路径写入用户真实 ~/.pensieve/lite-stores.json
            return
        reg_file.parent.mkdir(parents=True, exist_ok=True)

        existing_items: list[dict[str, str]] = []
        if reg_file.is_file():
            try:
                loaded = json.loads(reg_file.read_text(encoding="utf-8"))
                raw_stores = loaded.get("stores") if isinstance(loaded, dict) else None
                if isinstance(raw_stores, list):
                    for item in raw_stores:
                        if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip():
                            item_path = item["path"].strip()
                            if not reg_is_temp and is_temp_test_store_path(item_path):
                                continue
                            existing_items.append(
                                {
                                    "path": item_path,
                                    "updated_at": str(item.get("updated_at") or ""),
                                }
                            )
            except (OSError, ValueError):
                existing_items = []

        ts = _now_iso()
        merged: list[dict[str, str]] = [{"path": resolved_db, "updated_at": ts}]
        seen = {resolved_db}
        for item in existing_items:
            p = item["path"]
            if p not in seen:
                seen.add(p)
                merged.append(item)
            if len(merged) >= MAX_REGISTERED_STORES:
                break

        payload = json.dumps({"version": 1, "stores": merged}, ensure_ascii=False, indent=2) + "\n"
        tmp = reg_file.with_name(f".{reg_file.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(payload)
            os.replace(tmp, reg_file)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        # 只读沙箱环境登记失败绝不阻断离线画板读写
        return


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


_LITE_EMPTY_TAGS = frozenset(
    {"卡片", "节点", "语义卡片", "思考卡片", "内容", "条目", "标签", "card", "node", "tag", "null", "none", "n/a"}
)
_LITE_TAG_WRAP = " \t\r\n[]【】「」『』（）()<>《》:：·-—_"
_LITE_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\uac00-\ud7af]")


def _clean_lite_icon(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    parts = value.strip().split()
    if not parts or not parts[0]:
        return ""
    token = parts[0]
    n = len(token)
    end = 1
    if 0x1F1E6 <= ord(token[0]) <= 0x1F1FF and n >= 2 and 0x1F1E6 <= ord(token[1]) <= 0x1F1FF:
        end = 2
    else:
        while end < n:
            cp = ord(token[end])
            if (
                cp in (0xFE0E, 0xFE0F, 0x20E3)
                or 0x1F3FB <= cp <= 0x1F3FF
                or 0xE0020 <= cp <= 0xE007F
                or unicodedata.combining(token[end]) > 0
            ):
                end += 1
                continue
            if cp == 0x200D and end + 1 < n:
                end += 2
                continue
            break
    cluster = token[:end]
    if not cluster or len(cluster) > MAX_ICON_CHARS or _LITE_CJK_RE.search(cluster):
        return ""
    if "\u20e3" not in cluster and any(0x21 <= ord(ch) <= 0x7E for ch in cluster):
        return ""
    if all(unicodedata.category(ch).startswith("C") for ch in cluster):
        return ""
    return cluster


def _clean_lite_tag(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = re.sub(r"\s+", " ", value.strip()).strip(_LITE_TAG_WRAP)
    if not text:
        return ""
    lead_icon = _clean_lite_icon(text)
    if lead_icon and text.startswith(lead_icon):
        rest = text[len(lead_icon) :].strip(_LITE_TAG_WRAP)
        if not rest:
            return ""
        text = rest
    chars = [
        ch
        for ch in text
        if unicodedata.category(ch).startswith(("L", "N")) or ch in (" ", "-", "/", "+", "&", "·")
    ]
    cleaned = re.sub(r"\s+", " ", "".join(chars)).strip(" -/+&·")[:MAX_TAG_CHARS].strip()
    if not cleaned or cleaned.lower() in _LITE_EMPTY_TAGS:
        return ""
    return cleaned


def _clean_lite_latex(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    for _ in range(2):
        if len(text) >= 4 and text.startswith("$$") and text.endswith("$$"):
            text = text[2:-2].strip()
        elif len(text) >= 4 and text.startswith("\\[") and text.endswith("\\]"):
            text = text[2:-2].strip()
        elif len(text) >= 4 and text.startswith("\\(") and text.endswith("\\)"):
            text = text[2:-2].strip()
        elif (
            len(text) >= 2
            and text.startswith("$")
            and text.endswith("$")
            and "\n" not in text
            and text[1:-1].count("$") == 0
        ):
            text = text[1:-1].strip()
        else:
            break
    if not text:
        return ""
    if "\\begin{" in text:
        text = "\n".join(line.rstrip() for line in text.split("\n")).strip()
    else:
        text = re.sub(r"\s+", " ", text).strip()
    return text[:MAX_LATEX_CHARS]


def _normalize_evidence(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    start = raw.get("start")
    end = raw.get("end")
    quote = raw.get("quote")
    if (
        type(start) is not int
        or type(end) is not int
        or start < 0
        or end <= 0
        or not isinstance(quote, str)
        or not quote
    ):
        return None
    out: dict[str, Any] = {"start": start, "end": end, "quote": quote}
    source_type = raw.get("source_type")
    if isinstance(source_type, str) and source_type in VALID_EVIDENCE_SOURCE_TYPES:
        out["source_type"] = source_type
    source_id = raw.get("source_id")
    if isinstance(source_id, str) and source_id:
        out["source_id"] = source_id[:MAX_EVIDENCE_ID_CHARS]
    chunk_id = raw.get("chunk_id")
    if isinstance(chunk_id, str) and chunk_id:
        out["chunk_id"] = chunk_id[:MAX_EVIDENCE_ID_CHARS]
    return out


def _normalize_graph(graph: dict[str, Any] | None) -> dict[str, Any]:
    raw_nodes = graph.get("nodes") if isinstance(graph, dict) and isinstance(graph.get("nodes"), list) else []
    raw_edges = graph.get("edges") if isinstance(graph, dict) and isinstance(graph.get("edges"), list) else []
    nodes: list[dict[str, Any]] = []
    node_ids: set[str] = set()
    for item in raw_nodes:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        nid = str(item["id"]).strip()[:MAX_NODE_ID_CHARS]
        if not nid or nid in node_ids:
            continue
        node_ids.add(nid)
        node = dict(item)
        node["id"] = nid
        raw_kind = node.get("kind")
        node["kind"] = raw_kind if isinstance(raw_kind, str) and raw_kind in VALID_CARD_KINDS else "fact"
        if "tag" in node:
            cleaned_tag = _clean_lite_tag(node.get("tag"))
            if cleaned_tag:
                node["tag"] = cleaned_tag
            else:
                node.pop("tag", None)
        if "icon" in node:
            cleaned_icon = _clean_lite_icon(node.get("icon"))
            if cleaned_icon:
                node["icon"] = cleaned_icon
            else:
                node.pop("icon", None)
        raw_label = node.get("label")
        node["label"] = (
            raw_label.strip()[:MAX_LABEL_CHARS]
            if isinstance(raw_label, str) and raw_label.strip()
            else "未命名节点"
        )
        raw_origin = node.get("origin")
        if not isinstance(raw_origin, str) or raw_origin not in VALID_NODE_ORIGINS:
            node["origin"] = "reference" if node["kind"] == "source" else "node_input"
        raw_stage = node.get("stage")
        if not isinstance(raw_stage, str) or raw_stage not in VALID_NODE_STAGES:
            node["stage"] = "committed"
        if "dev_status" in node:
            raw_ds = node.get("dev_status")
            if isinstance(raw_ds, str) and raw_ds in VALID_DEV_STATUSES:
                node["dev_status"] = raw_ds
            else:
                node.pop("dev_status", None)
        raw_parent = node.get("parent_id")
        if isinstance(raw_parent, str) and raw_parent.strip():
            clean_parent = raw_parent.strip()[:MAX_NODE_ID_CHARS]
            node["parent_id"] = None if clean_parent == nid else clean_parent
        else:
            node["parent_id"] = None
        if "note" in node and node["note"] is not None:
            node["note"] = str(node["note"])[:MAX_NOTE_CHARS]
        if "ai_review" in node and node["ai_review"] is not None:
            node["ai_review"] = str(node["ai_review"])[:MAX_AI_REVIEW_CHARS]
        if "latex" in node and node["latex"] is not None:
            cleaned_ltx = _clean_lite_latex(node["latex"])
            if cleaned_ltx:
                node["latex"] = cleaned_ltx
            else:
                node.pop("latex", None)
        if "evidence" in node and node["evidence"] is not None:
            clean_ev = _normalize_evidence(node["evidence"])
            if clean_ev is not None:
                node["evidence"] = clean_ev
            else:
                node.pop("evidence", None)
        if "insert_skeleton" in node and node["insert_skeleton"] is not None and not isinstance(node["insert_skeleton"], str):
            node.pop("insert_skeleton", None)
        for bool_key in ("pinned", "collapsed", "personal_eligible"):
            if bool_key in node and node[bool_key] is not None and not isinstance(node[bool_key], bool):
                node.pop(bool_key, None)
        for coord_key in ("x", "y"):
            if coord_key in node and node[coord_key] is not None:
                if _is_finite_number(node[coord_key]):
                    node[coord_key] = float(node[coord_key])
                else:
                    node.pop(coord_key, None)
        if "ref_doc_ids" in node and node["ref_doc_ids"] is not None:
            if isinstance(node["ref_doc_ids"], list):
                node["ref_doc_ids"] = [
                    str(x).strip() for x in node["ref_doc_ids"] if isinstance(x, str) and x.strip()
                ]
            else:
                node.pop("ref_doc_ids", None)
        nodes.append(node)
    edges: list[dict[str, Any]] = []
    seen_edges: set[str] = set()
    for item in raw_edges:
        if not isinstance(item, dict):
            continue
        src = str(item.get("from") or "").strip()[:MAX_NODE_ID_CHARS]
        dst = str(item.get("to") or "").strip()[:MAX_NODE_ID_CHARS]
        if not src or not dst or src == dst or src not in node_ids or dst not in node_ids:
            continue
        eid = str(item.get("id") or f"e_{src}_{dst}_{uuid.uuid4().hex[:4]}").strip()[:MAX_EDGE_ID_CHARS]
        if not eid or eid in seen_edges:
            continue
        seen_edges.add(eid)
        edge = dict(item)
        edge["id"] = eid
        edge["from"] = src
        edge["to"] = dst
        raw_rel = edge.get("relation")
        edge["relation"] = str(raw_rel if raw_rel is not None else "展开")[:MAX_EDGE_RELATION_CHARS]
        raw_edge_kind = edge.get("edge_kind")
        edge["edge_kind"] = raw_edge_kind if isinstance(raw_edge_kind, str) and raw_edge_kind in VALID_EDGE_KINDS else "tree"
        edges.append(edge)
    return {"nodes": nodes, "edges": edges}


def _prepare_lite_upsert_node(op: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, bool]]:
    nid = str(op.get("id") or "").strip()[:MAX_NODE_ID_CHARS]
    if not nid or not str(op.get("label") or "").strip():
        return None, {}
    raw_kind = op.get("kind")
    resolved_kind = raw_kind if isinstance(raw_kind, str) and raw_kind in VALID_CARD_KINDS else "fact"
    raw_origin = op.get("origin")
    resolved_origin = (
        raw_origin
        if isinstance(raw_origin, str) and raw_origin in VALID_NODE_ORIGINS
        else ("reference" if resolved_kind == "source" else "node_input")
    )
    raw_stage = op.get("stage")
    resolved_stage = raw_stage if isinstance(raw_stage, str) and raw_stage in VALID_NODE_STAGES else "committed"
    next_node: dict[str, Any] = {
        "id": nid,
        "kind": resolved_kind,
        "label": str(op.get("label")).strip()[:MAX_LABEL_CHARS],
        "parent_id": str(op["parent_id"]).strip()[:MAX_NODE_ID_CHARS] if op.get("parent_id") else None,
        "origin": resolved_origin,
        "stage": resolved_stage,
    }
    if next_node["parent_id"] == nid:
        next_node["parent_id"] = None
    if next_node["kind"] == "source":
        next_node["origin"] = "reference"
    cleared_tag = False
    if "tag" in op:
        cleaned_tag = _clean_lite_tag(op.get("tag"))
        if cleaned_tag:
            next_node["tag"] = cleaned_tag
        else:
            cleared_tag = True
    cleared_dev_status = False
    if "dev_status" in op:
        raw_ds = op.get("dev_status")
        if isinstance(raw_ds, str) and raw_ds in VALID_DEV_STATUSES:
            next_node["dev_status"] = raw_ds
        else:
            cleared_dev_status = True
    cleared_icon = False
    if "icon" in op:
        cleaned_icon = _clean_lite_icon(op.get("icon"))
        if cleaned_icon:
            next_node["icon"] = cleaned_icon
        else:
            cleared_icon = True
    cleared_note = False
    if "note" in op:
        if op["note"] is None:
            cleared_note = True
        else:
            clean_note = str(op["note"])[:MAX_NOTE_CHARS]
            if clean_note:
                next_node["note"] = clean_note
            else:
                cleared_note = True
    if op.get("ai_review"):
        next_node["ai_review"] = str(op["ai_review"])[:MAX_AI_REVIEW_CHARS]
    if op.get("insert_skeleton") and isinstance(op["insert_skeleton"], str):
        next_node["insert_skeleton"] = op["insert_skeleton"]
    cleared_latex = False
    if "latex" in op:
        cleaned_ltx = _clean_lite_latex(op.get("latex"))
        if cleaned_ltx:
            next_node["latex"] = cleaned_ltx
        else:
            cleared_latex = True
    if isinstance(op.get("ref_doc_ids"), list):
        clean_refs = [str(x).strip() for x in op["ref_doc_ids"] if isinstance(x, str) and x.strip()]
        if clean_refs:
            next_node["ref_doc_ids"] = clean_refs
    clean_ev = _normalize_evidence(op.get("evidence"))
    if clean_ev is not None:
        next_node["evidence"] = clean_ev
    if isinstance(op.get("collapsed"), bool):
        next_node["collapsed"] = op["collapsed"]
    if isinstance(op.get("pinned"), bool):
        next_node["pinned"] = op["pinned"]
    if isinstance(op.get("personal_eligible"), bool):
        next_node["personal_eligible"] = op["personal_eligible"]
    if _is_finite_number(op.get("x")) and _is_finite_number(op.get("y")):
        next_node["x"] = float(op["x"])
        next_node["y"] = float(op["y"])
    flags = {
        "cleared_tag": cleared_tag,
        "cleared_dev_status": cleared_dev_status,
        "cleared_icon": cleared_icon,
        "cleared_note": cleared_note,
        "cleared_latex": cleared_latex,
    }
    return next_node, flags


def apply_lite_graph_ops_batch(
    graph: dict[str, Any] | None,
    ops: list[dict[str, Any]] | None,
) -> tuple[dict[str, Any], int]:
    """以单入单出规范化与哈希索引 O(V + E + M) 批量合并离线画板操作，替代逐步 O(M * V) 重洗。"""
    state = _normalize_graph(graph)
    if not ops:
        return state, 0
    nodes: list[dict[str, Any]] = state["nodes"]
    edges: list[dict[str, Any]] = state["edges"]
    node_idx_by_id: dict[str, int] = {n["id"]: i for i, n in enumerate(nodes)}
    edge_idx_by_id: dict[str, int] = {e["id"]: i for i, e in enumerate(edges)}
    tree_edge_pairs: set[tuple[str, str]] = {
        (e["from"], e["to"]) for e in edges if e.get("edge_kind") != "reference_link"
    }
    applied = 0

    for op in ops:
        if not isinstance(op, dict):
            continue
        raw_op = str(op.get("op") or "").strip()
        if raw_op in ("upsert_node", "add_node", "create_node", "update_node"):
            op_type: str | None = "upsert_node"
        elif raw_op in ("upsert_edge", "add_edge", "create_edge", "update_edge"):
            op_type = "upsert_edge"
        elif raw_op in ("remove_node", "delete_node"):
            op_type = "remove_node"
        elif not raw_op:
            if op.get("from") and op.get("to"):
                op_type = "upsert_edge"
            elif op.get("id") and any(
                k in op for k in ("label", "kind", "latex", "note", "dev_status", "tag")
            ):
                op_type = "upsert_node"
            else:
                op_type = None
        else:
            op_type = raw_op
        if op_type == "upsert_node":
            applied += 1
            next_node, flags = _prepare_lite_upsert_node(op)
            if next_node is None:
                continue
            nid = next_node["id"]
            idx = node_idx_by_id.get(nid, -1)
            if idx >= 0:
                merged = dict(nodes[idx])
                if next_node.get("pinned") is False and "x" not in next_node and "y" not in next_node:
                    merged.pop("x", None)
                    merged.pop("y", None)
                if flags["cleared_tag"] or merged.get("kind") != next_node.get("kind"):
                    merged.pop("tag", None)
                if flags["cleared_icon"] or merged.get("kind") != next_node.get("kind"):
                    merged.pop("icon", None)
                if flags["cleared_note"]:
                    merged.pop("note", None)
                if flags["cleared_dev_status"]:
                    merged.pop("dev_status", None)
                if flags["cleared_latex"] or (
                    merged.get("kind") != next_node.get("kind")
                    and next_node.get("kind") != "formula"
                    and "latex" not in next_node
                ):
                    merged.pop("latex", None)
                merged.update(next_node)
                nodes[idx] = merged
            else:
                node_idx_by_id[nid] = len(nodes)
                nodes.append(next_node)

            parent_id = next_node.get("parent_id")
            if parent_id and (parent_id, nid) not in tree_edge_pairs:
                eid = f"e_{parent_id}_{nid}"[:MAX_EDGE_ID_CHARS]
                auto_edge = {
                    "id": eid,
                    "from": parent_id,
                    "to": nid,
                    "relation": "展开",
                    "edge_kind": "tree",
                }
                existing_eidx = edge_idx_by_id.get(eid, -1)
                if existing_eidx >= 0:
                    edges[existing_eidx] = auto_edge
                else:
                    edge_idx_by_id[eid] = len(edges)
                    edges.append(auto_edge)
                tree_edge_pairs.add((parent_id, nid))

        elif op_type == "upsert_edge":
            applied += 1
            src = str(op.get("from") or "").strip()[:MAX_NODE_ID_CHARS]
            dst = str(op.get("to") or "").strip()[:MAX_NODE_ID_CHARS]
            if not src or not dst or src == dst:
                continue
            eid = str(op.get("id") or f"e_{src}_{dst}_{uuid.uuid4().hex[:4]}").strip()[:MAX_EDGE_ID_CHARS]
            edge_kind = str(op.get("edge_kind") or "tree")
            if edge_kind not in VALID_EDGE_KINDS:
                edge_kind = "tree"
            next_edge = {
                "id": eid,
                "from": src,
                "to": dst,
                "relation": str(op.get("relation") or "展开")[:MAX_EDGE_RELATION_CHARS],
                "edge_kind": edge_kind,
            }
            eidx = edge_idx_by_id.get(eid, -1)
            if eidx >= 0:
                old_edge = edges[eidx]
                if old_edge.get("edge_kind") != "reference_link":
                    tree_edge_pairs.discard((old_edge["from"], old_edge["to"]))
                edges[eidx] = next_edge
            else:
                edge_idx_by_id[eid] = len(edges)
                edges.append(next_edge)
            if edge_kind != "reference_link":
                tree_edge_pairs.add((src, dst))

        elif op_type == "remove_node":
            applied += 1
            nid = str(op.get("id") or "").strip()
            if not nid or nid not in node_idx_by_id:
                continue
            cascade = bool(op.get("cascade"))
            removed = {nid}
            if cascade:
                children_by_parent: dict[str, list[str]] = {}
                for n in nodes:
                    pid = n.get("parent_id")
                    if isinstance(pid, str) and pid:
                        children_by_parent.setdefault(pid, []).append(n["id"])
                stack = [nid]
                while stack:
                    cur = stack.pop()
                    for child_id in children_by_parent.get(cur, ()):
                        if child_id not in removed:
                            removed.add(child_id)
                            stack.append(child_id)
            nodes = [n for n in nodes if n["id"] not in removed]
            for n in nodes:
                if n.get("parent_id") in removed:
                    n["parent_id"] = None
            edges = [e for e in edges if e["from"] not in removed and e["to"] not in removed]
            node_idx_by_id = {n["id"]: i for i, n in enumerate(nodes)}
            edge_idx_by_id = {e["id"]: i for i, e in enumerate(edges)}
            tree_edge_pairs = {
                (e["from"], e["to"]) for e in edges if e.get("edge_kind") != "reference_link"
            }

    return _normalize_graph({"nodes": nodes, "edges": edges}), applied


def apply_lite_graph_op(graph: dict[str, Any], op: dict[str, Any]) -> dict[str, Any]:
    merged, _ = apply_lite_graph_ops_batch(graph, [op] if isinstance(op, dict) else [])
    return merged


def apply_pin_patches_to_graph(
    graph: dict[str, Any] | None,
    pin_patches: dict[str, Any] | None,
) -> dict[str, Any]:
    """仅原地补丁指定节点的 pinned/x/y 坐标，绝不丢弃并发新增的节点或连线。"""
    base = _normalize_graph(graph)
    if not isinstance(pin_patches, dict) or not pin_patches:
        return base
    next_nodes: list[dict[str, Any]] = []
    for node in base["nodes"]:
        nid = str(node.get("id") or "")
        patch = pin_patches.get(nid)
        if not isinstance(patch, dict):
            next_nodes.append(dict(node))
            continue
        updated = dict(node)
        pinned_flag = patch.get("pinned")
        if pinned_flag is False:
            updated["pinned"] = False
            updated.pop("x", None)
            updated.pop("y", None)
        else:
            x_val = patch.get("x")
            y_val = patch.get("y")
            if _is_finite_number(x_val) and _is_finite_number(y_val):
                updated["pinned"] = True
                updated["x"] = round(float(x_val), 2)
                updated["y"] = round(float(y_val), 2)
        next_nodes.append(updated)
    return _normalize_graph({"nodes": next_nodes, "edges": [dict(e) for e in base["edges"]]})


def merge_graph_concurrent(
    latest_graph: dict[str, Any] | None,
    incoming_graph: dict[str, Any] | None,
    removed_node_ids: list[str] | None = None,
) -> dict[str, Any]:
    """当 DB 版本高于 UI 基线版本时，执行无损节点级三路合并：保留 UI 编辑与显式删除，同时保留旁路并发新增节点。"""
    latest = _normalize_graph(latest_graph)
    incoming = _normalize_graph(incoming_graph)
    removed_set = {
        str(item).strip()
        for item in (removed_node_ids or ())
        if isinstance(item, str) and item.strip()
    }

    merged_nodes: list[dict[str, Any]] = []
    incoming_ids: set[str] = set()
    for node in incoming["nodes"]:
        nid = str(node.get("id") or "")
        if not nid or nid in removed_set:
            continue
        incoming_ids.add(nid)
        merged_nodes.append(dict(node))

    preserved_concurrent_ids: set[str] = set()
    for node in latest["nodes"]:
        nid = str(node.get("id") or "")
        if not nid or nid in incoming_ids or nid in removed_set:
            continue
        preserved_concurrent_ids.add(nid)
        copied = dict(node)
        if copied.get("parent_id") in removed_set:
            copied["parent_id"] = None
        merged_nodes.append(copied)

    valid_ids = {str(n["id"]) for n in merged_nodes}
    merged_edges: list[dict[str, Any]] = []
    seen_edge_ids: set[str] = set()
    tree_pairs: set[tuple[str, str]] = set()

    for edge in incoming["edges"]:
        src = str(edge.get("from") or "")
        dst = str(edge.get("to") or "")
        eid = str(edge.get("id") or "")
        if src not in valid_ids or dst not in valid_ids or not eid or eid in seen_edge_ids:
            continue
        merged_edges.append(dict(edge))
        seen_edge_ids.add(eid)
        if edge.get("edge_kind") != "reference_link":
            tree_pairs.add((src, dst))

    for edge in latest["edges"]:
        src = str(edge.get("from") or "")
        dst = str(edge.get("to") or "")
        eid = str(edge.get("id") or "")
        if src not in valid_ids or dst not in valid_ids:
            continue
        is_ref_link = edge.get("edge_kind") == "reference_link"
        if not is_ref_link and src not in preserved_concurrent_ids and dst not in preserved_concurrent_ids:
            continue
        if eid in seen_edge_ids:
            continue
        if not is_ref_link and (src, dst) in tree_pairs:
            continue
        merged_edges.append(dict(edge))
        seen_edge_ids.add(eid)
        if not is_ref_link:
            tree_pairs.add((src, dst))

    return _normalize_graph({"nodes": merged_nodes, "edges": merged_edges})


def _preview_lite_chunks(content: str, *, max_chunks: int = 20) -> list[dict[str, Any]]:
    raw = content or ""
    if not raw.strip():
        return []
    chunks: list[dict[str, Any]] = []
    step = 300
    window = 360
    pos = 0
    idx = 0
    while pos < len(raw) and len(chunks) < max_chunks:
        end = min(len(raw), pos + window)
        s, e = pos, end
        while s < e and raw[s].isspace():
            s += 1
        while e > s and raw[e - 1].isspace():
            e -= 1
        if s < e:
            chunks.append(
                {
                    "chunk_id": f"litechunk-{idx}",
                    "chunk_index": idx,
                    "heading": "",
                    "char_start": s,
                    "char_end": e,
                    "preview": raw[s : min(e, s + 160)],
                }
            )
            idx += 1
        if end >= len(raw):
            break
        pos += step
    return chunks


class LiteBoardStore:
    """线程安全的单文件 SQLite 思考画板库。"""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path else default_lite_db_path()
        self._lock = threading.Lock()
        self._initialized = False
        self._conn: sqlite3.Connection | None = None
        self._conn_ino: int | None = None
        self._board_search_cache: dict[str, tuple[int, list[dict[str, Any]]]] = {}

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None
                self._conn_ino = None

    def __del__(self) -> None:
        conn = getattr(self, "_conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        cur_ino: int | None = None
        try:
            if self.db_path.is_file():
                cur_ino = self.db_path.stat().st_ino
        except OSError:
            cur_ino = None
        if self._conn is not None and self._initialized and (cur_ino is None or cur_ino != self._conn_ino):
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None
            self._conn_ino = None
            self._initialized = False
            self._board_search_cache.clear()
        if self._conn is None:
            conn = sqlite3.connect(str(self.db_path), timeout=3.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            # 保持单文件回滚日志模式（零 -wal/-shm 旁路文件），确保 plugin-boards.db 任意时刻重命名/拷贝均完整一致
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("PRAGMA busy_timeout=3000")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self._conn = conn
        conn = self._conn
        if not self._initialized:
            preexisting_tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            had_legacy_tables = bool(
                preexisting_tables & {"boards", "checkpoints", "references_staging"}
            )
            had_existing_store_id = False
            if "store_meta" in preexisting_tables:
                existing_meta = conn.execute(
                    "SELECT value FROM store_meta WHERE key = 'store_id' LIMIT 1"
                ).fetchone()
                had_existing_store_id = bool(
                    existing_meta is not None and str(existing_meta["value"] or "").strip()
                )
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS store_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS boards (
                    board_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL DEFAULT '',
                    mood TEXT,
                    energy TEXT,
                    graph_json TEXT NOT NULL DEFAULT '{"nodes":[],"edges":[]}',
                    node_count INTEGER DEFAULT NULL,
                    content_version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS checkpoints (
                    ckpt_id TEXT PRIMARY KEY,
                    board_id TEXT NOT NULL,
                    body_snapshot TEXT NOT NULL DEFAULT '',
                    graph_json TEXT NOT NULL,
                    metrics_json TEXT NOT NULL DEFAULT '{}',
                    save_seq INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_lite_ckpts_board ON checkpoints(board_id, created_at);
                CREATE TABLE IF NOT EXISTS references_staging (
                    ref_id TEXT PRIMARY KEY,
                    doc_id TEXT NOT NULL,
                    board_id TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'source_node',
                    title TEXT NOT NULL,
                    content TEXT NOT NULL DEFAULT '',
                    filename TEXT,
                    content_base64 TEXT,
                    kb_mode TEXT NOT NULL DEFAULT 'sidecar',
                    source_path TEXT,
                    anchor_quote TEXT,
                    anchor_start INTEGER,
                    anchor_end INTEGER,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_lite_refs_board ON references_staging(board_id, created_at);
                CREATE TABLE IF NOT EXISTS inbox_staging (
                    doc_id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    kb_mode TEXT NOT NULL DEFAULT 'sidecar',
                    source_path TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_lite_inbox_created ON inbox_staging(created_at DESC);
                """
            )
            board_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(boards)").fetchall()}
            if "content_version" not in board_cols:
                conn.execute("ALTER TABLE boards ADD COLUMN content_version INTEGER NOT NULL DEFAULT 1")
            if "workspace_root" not in board_cols:
                conn.execute("ALTER TABLE boards ADD COLUMN workspace_root TEXT")
            if "node_count" not in board_cols:
                conn.execute("ALTER TABLE boards ADD COLUMN node_count INTEGER DEFAULT NULL")
                conn.execute(
                    """
                    UPDATE boards
                    SET node_count = CASE
                        WHEN graph_json IS NOT NULL AND json_valid(graph_json)
                        THEN COALESCE(json_array_length(graph_json, '$.nodes'), 0)
                        ELSE 0
                    END
                    WHERE node_count IS NULL
                    """
                )
            ckpt_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(checkpoints)").fetchall()}
            if "save_seq" not in ckpt_cols:
                conn.execute("ALTER TABLE checkpoints ADD COLUMN save_seq INTEGER NOT NULL DEFAULT 0")
                conn.execute("UPDATE checkpoints SET save_seq = rowid WHERE save_seq = 0")
            meta_row = conn.execute(
                "SELECT value FROM store_meta WHERE key = 'store_id' LIMIT 1"
            ).fetchone()
            if meta_row is None or not str(meta_row["value"] or "").strip():
                conn.execute(
                    "INSERT OR REPLACE INTO store_meta(key, value) VALUES ('store_id', ?)",
                    (f"ls-{uuid.uuid4().hex}",),
                )
                if had_legacy_tables and not had_existing_store_id:
                    resolved_str = str(self.db_path.expanduser().resolve())
                    legacy_key = "store-" + hashlib.sha256(resolved_str.encode("utf-8")).hexdigest()[:16]
                    conn.execute(
                        "INSERT OR IGNORE INTO store_meta(key, value) VALUES ('legacy_store_key', ?)",
                        (legacy_key,),
                    )
                    conn.execute(
                        "INSERT OR IGNORE INTO store_meta(key, value) VALUES ('legacy_upgraded_at', ?)",
                        (_now_iso(),),
                    )
            conn.commit()
            self._initialized = True
            try:
                self._conn_ino = self.db_path.stat().st_ino if self.db_path.is_file() else None
            except OSError:
                self._conn_ino = None
            register_lite_store_path(self.db_path)
        return conn

    def _run_write_tx(self, callback: Any) -> Any:
        """在保持 journal_mode=DELETE 的前提下，以短事务 BEGIN IMMEDIATE + 退避重试安全执行多进程写操作。"""
        with self._lock:
            last_err: sqlite3.OperationalError | None = None
            backoff_delays = (0.025, 0.06, 0.14, 0.30)
            for attempt in range(len(backoff_delays) + 1):
                conn = self._connect()
                try:
                    if conn.in_transaction:
                        conn.rollback()
                    conn.execute("BEGIN IMMEDIATE")
                    result = callback(conn)
                    conn.commit()
                    return result
                except sqlite3.OperationalError as exc:
                    try:
                        if conn.in_transaction:
                            conn.rollback()
                    except sqlite3.Error:
                        pass
                    msg = str(exc).lower()
                    if ("locked" in msg or "busy" in msg) and attempt < len(backoff_delays):
                        last_err = exc
                        delay = backoff_delays[attempt]
                        time.sleep(delay + random.uniform(0.0, delay * 0.35))
                        continue
                    raise
                except Exception:
                    try:
                        if conn.in_transaction:
                            conn.rollback()
                    except sqlite3.Error:
                        pass
                    raise
            assert last_err is not None
            raise last_err

    def get_store_id(self) -> str:
        """返回该离线副库的持久稳定身份 ID（移动或改名文件保持同一身份；主动克隆若需独立身份请调用 reset_store_id）。"""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM store_meta WHERE key = 'store_id' LIMIT 1"
            ).fetchone()
            return str(row["value"]) if row is not None else ""

    def reset_store_id(self) -> str:
        """为主动克隆出的副库重新生成独立 store_id，并清除旧来源归属痕迹，避免与源副库共用同步账本。"""
        new_id = f"ls-{uuid.uuid4().hex}"
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO store_meta(key, value) VALUES ('store_id', ?)",
                (new_id,),
            )
            conn.execute(
                "DELETE FROM store_meta WHERE key IN ('legacy_store_key', 'legacy_upgraded_at')"
            )
            conn.execute(
                "INSERT OR REPLACE INTO store_meta(key, value) VALUES ('store_id_reset_at', ?)",
                (_now_iso(),),
            )
            conn.commit()
        return new_id

    def get_last_workspace_root(self) -> str | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM store_meta WHERE key = 'last_workspace_root' LIMIT 1"
            ).fetchone()
        val = str(row["value"]).strip() if row is not None and row["value"] else ""
        return val or None

    def set_board_workspace_root(self, board_id: str, workspace_root: str) -> None:
        clean_bid = (board_id or "").strip()
        clean_ws = (workspace_root or "").strip()[:1024]
        if not clean_bid or not clean_ws:
            return
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE boards SET workspace_root = ? WHERE board_id = ?",
                (clean_ws, clean_bid),
            )
            conn.execute(
                "INSERT OR REPLACE INTO store_meta(key, value) VALUES ('last_workspace_root', ?)",
                (clean_ws,),
            )
            conn.commit()

    def list_boards(self) -> list[dict[str, Any]]:
        """零 graph_json / body 溢出页反序列化快路径读取画板列表（对裸 SQL 插入的旧行自动回退 json_array_length）。"""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT board_id,
                       title,
                       substr(COALESCE(body, ''), 1, 120) AS preview,
                       COALESCE(
                           node_count,
                           CASE
                               WHEN graph_json IS NOT NULL AND json_valid(graph_json)
                               THEN json_array_length(graph_json, '$.nodes')
                               ELSE 0
                           END,
                           0
                       ) AS resolved_node_count,
                       COALESCE(content_version, 1) AS resolved_content_version,
                       created_at,
                       updated_at
                FROM boards
                ORDER BY updated_at DESC, rowid DESC
                """
            ).fetchall()
        return [
            {
                "board_id": row["board_id"],
                "title": row["title"],
                "preview": row["preview"] or "",
                "node_count": int(row["resolved_node_count"] or 0),
                "content_version": int(row["resolved_content_version"] or 1),
                "revision_token": (
                    f"{row['updated_at'] or ''}:"
                    f"v{int(row['resolved_content_version'] or 1)}:"
                    f"{int(row['resolved_node_count'] or 0)}"
                ),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]

    def get_board(self, board_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT board_id, title, body, mood, energy, workspace_root, graph_json, content_version, created_at, updated_at FROM boards WHERE board_id = ? LIMIT 1",
                (board_id,),
            ).fetchone()
            ref_rows = conn.execute(
                "SELECT ref_id, doc_id, board_id, node_id, role, title, length(content) AS chars, kb_mode, source_path, anchor_quote, anchor_start, anchor_end, created_at FROM references_staging WHERE board_id = ? ORDER BY created_at ASC, rowid ASC",
                (board_id,),
            ).fetchall()
        if row is None:
            return None
        try:
            graph = _normalize_graph(json.loads(row["graph_json"] or "{}"))
        except ValueError:
            graph = {"nodes": [], "edges": []}
        ws_val = str(row["workspace_root"]).strip() if row["workspace_root"] else None
        content_ver = int(row["content_version"] or 1)
        node_cnt = len(graph["nodes"])
        return {
            "board": {
                "board_id": row["board_id"],
                "title": row["title"],
                "body": row["body"],
                "mood": row["mood"],
                "energy": row["energy"],
                **({"workspace_root": ws_val} if ws_val else {}),
                "node_count": node_cnt,
                "content_version": content_ver,
                "revision_token": f"{row['updated_at'] or ''}:v{content_ver}:{node_cnt}",
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            },
            "graph": graph,
            "references": [dict(r) for r in ref_rows],
        }

    def patch_node_positions(
        self,
        board_id: str,
        pin_patches: dict[str, Any],
        *,
        title: str | None = None,
        body: str | None = None,
    ) -> dict[str, Any] | None:
        """原子坐标补丁快路径：仅更新节点坐标与图钉状态，绝不覆盖旁路并发新增的卡片，也不产生检查点膨胀。"""
        clean_bid = (board_id or "").strip()
        if not clean_bid:
            return None
        ts = _now_iso()

        def _tx(conn: sqlite3.Connection) -> dict[str, Any] | None:
            existing = conn.execute(
                "SELECT board_id, title, body, mood, energy, workspace_root, graph_json, content_version, created_at FROM boards WHERE board_id = ?",
                (clean_bid,),
            ).fetchone()
            if existing is None:
                return None
            try:
                latest_graph = _normalize_graph(json.loads(existing["graph_json"] or "{}"))
            except ValueError:
                latest_graph = {"nodes": [], "edges": []}
            patched_graph = apply_pin_patches_to_graph(latest_graph, pin_patches)
            final_title = title.strip()[:120] if title is not None and title.strip() else str(existing["title"])
            final_body = body[:50_000] if body is not None else str(existing["body"])
            final_ws = str(existing["workspace_root"]).strip() if existing["workspace_root"] else None
            next_version = int(existing["content_version"] or 1) + 1
            final_node_count = len(patched_graph["nodes"])
            graph_str = json.dumps(patched_graph, ensure_ascii=False)
            conn.execute(
                """
                UPDATE boards
                SET title = ?, body = ?, graph_json = ?, node_count = ?, content_version = ?, updated_at = ?
                WHERE board_id = ?
                """,
                (final_title, final_body, graph_str, final_node_count, next_version, ts, clean_bid),
            )
            ckpt_id: str | None = None
            latest_ckpt = conn.execute(
                "SELECT ckpt_id FROM checkpoints WHERE board_id = ? ORDER BY save_seq DESC, rowid DESC LIMIT 1",
                (clean_bid,),
            ).fetchone()
            if latest_ckpt is not None:
                ckpt_id = str(latest_ckpt["ckpt_id"])
                conn.execute("UPDATE checkpoints SET graph_json = ? WHERE ckpt_id = ?", (graph_str, ckpt_id))
            return {
                "board": {
                    "board_id": clean_bid,
                    "title": final_title,
                    "body": final_body,
                    "mood": existing["mood"],
                    "energy": existing["energy"],
                    **({"workspace_root": final_ws} if final_ws else {}),
                    "node_count": final_node_count,
                    "content_version": next_version,
                    "revision_token": f"{ts}:v{next_version}:{final_node_count}",
                    "created_at": str(existing["created_at"]),
                    "updated_at": ts,
                },
                "graph": patched_graph,
                "checkpoint_id": ckpt_id,
            }

        saved = self._run_write_tx(_tx)
        if saved is not None:
            register_lite_store_path(self.db_path)
        return saved

    def save_board(
        self,
        *,
        board_id: str | None = None,
        title: str | None = None,
        body: str | None = None,
        mood: str | None = None,
        energy: str | None = None,
        workspace_root: str | None = None,
        graph: dict[str, Any] | None = None,
        metrics: dict[str, Any] | None = None,
        create_ckpt: bool = True,
        base_content_version: int | None = None,
        removed_node_ids: list[str] | None = None,
        pin_patches: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ts = _now_iso()
        clean_ws_arg = (workspace_root or "").strip()[:1024] or None

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            existing = None
            if board_id:
                existing = conn.execute(
                    "SELECT board_id, title, body, mood, energy, workspace_root, graph_json, content_version, created_at FROM boards WHERE board_id = ?",
                    (board_id,),
                ).fetchone()
            if existing is None:
                bid = board_id or f"board-{uuid.uuid4().hex[:12]}"
                final_title = (title or "").strip()[:120] or "未命名思考画板"
                final_body = (body or "")[:50_000]
                final_mood = mood
                final_energy = energy
                final_ws = clean_ws_arg
                final_graph = _normalize_graph(graph)
                final_node_count = len(final_graph["nodes"])
                next_version = 1
                conn.execute(
                    """
                    INSERT INTO boards(board_id, title, body, mood, energy, workspace_root, graph_json, node_count, content_version, created_at, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        bid,
                        final_title,
                        final_body,
                        final_mood,
                        final_energy,
                        final_ws,
                        json.dumps(final_graph, ensure_ascii=False),
                        final_node_count,
                        next_version,
                        ts,
                        ts,
                    ),
                )
                created_at = ts
            else:
                bid = str(existing["board_id"])
                final_title = (title.strip()[:120] if title is not None and title.strip() else str(existing["title"]))
                final_body = (body[:50_000] if body is not None else str(existing["body"]))
                final_mood = mood if mood is not None else existing["mood"]
                final_energy = energy if energy is not None else existing["energy"]
                existing_ws = str(existing["workspace_root"]).strip() if existing["workspace_root"] else None
                final_ws = clean_ws_arg if clean_ws_arg is not None else existing_ws
                existing_ver = int(existing["content_version"] or 1)
                next_version = existing_ver + 1
                try:
                    latest_graph = _normalize_graph(json.loads(existing["graph_json"] or "{}"))
                except ValueError:
                    latest_graph = {"nodes": [], "edges": []}
                if pin_patches is not None and not create_ckpt:
                    final_graph = apply_pin_patches_to_graph(latest_graph, pin_patches)
                elif graph is not None:
                    if base_content_version is not None and existing_ver > int(base_content_version):
                        final_graph = merge_graph_concurrent(
                            latest_graph,
                            graph,
                            removed_node_ids=removed_node_ids,
                        )
                    else:
                        final_graph = _normalize_graph(graph)
                else:
                    final_graph = latest_graph
                final_node_count = len(final_graph["nodes"])
                conn.execute(
                    """
                    UPDATE boards
                    SET title = ?, body = ?, mood = ?, energy = ?, workspace_root = ?, graph_json = ?, node_count = ?, content_version = ?, updated_at = ?
                    WHERE board_id = ?
                    """,
                    (
                        final_title,
                        final_body,
                        final_mood,
                        final_energy,
                        final_ws,
                        json.dumps(final_graph, ensure_ascii=False),
                        final_node_count,
                        next_version,
                        ts,
                        bid,
                    ),
                )
                created_at = str(existing["created_at"])

            if final_ws:
                conn.execute(
                    "INSERT OR REPLACE INTO store_meta(key, value) VALUES ('last_workspace_root', ?)",
                    (final_ws,),
                )

            ckpt_id: str | None = None
            if create_ckpt:
                ckpt_id = f"ckpt-{uuid.uuid4().hex[:12]}"
                max_seq_row = conn.execute(
                    "SELECT COALESCE(MAX(save_seq), 0) FROM checkpoints WHERE board_id = ?",
                    (bid,),
                ).fetchone()
                next_save_seq = int(max_seq_row[0] or 0) + 1
                conn.execute(
                    """
                    INSERT INTO checkpoints(ckpt_id, board_id, body_snapshot, graph_json, metrics_json, save_seq, created_at)
                    VALUES (?,?,?,?,?,?,?)
                    """,
                    (
                        ckpt_id,
                        bid,
                        final_body,
                        json.dumps(final_graph, ensure_ascii=False),
                        json.dumps(metrics or {}, ensure_ascii=False),
                        next_save_seq,
                        ts,
                    ),
                )
            else:
                latest_ckpt = conn.execute(
                    "SELECT ckpt_id FROM checkpoints WHERE board_id = ? ORDER BY save_seq DESC, rowid DESC LIMIT 1",
                    (bid,),
                ).fetchone()
                if latest_ckpt is not None:
                    ckpt_id = str(latest_ckpt["ckpt_id"])
                    conn.execute(
                        "UPDATE checkpoints SET graph_json = ? WHERE ckpt_id = ?",
                        (json.dumps(final_graph, ensure_ascii=False), ckpt_id),
                    )
            return {
                "board": {
                    "board_id": bid,
                    "title": final_title,
                    "body": final_body,
                    "mood": final_mood,
                    "energy": final_energy,
                    **({"workspace_root": final_ws} if final_ws else {}),
                    "node_count": final_node_count,
                    "content_version": next_version,
                    "revision_token": f"{ts}:v{next_version}:{final_node_count}",
                    "created_at": created_at,
                    "updated_at": ts,
                },
                "graph": final_graph,
                "checkpoint_id": ckpt_id,
            }

        saved = self._run_write_tx(_tx)
        register_lite_store_path(self.db_path)
        return saved

    def push_cards(
        self,
        *,
        board_id: str | None = None,
        title: str | None = None,
        body: str | None = None,
        workspace_root: str | None = None,
        ops: list[dict[str, Any]] | None = None,
        replace_graph: bool = False,
        metrics: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """在单个原子 BEGIN IMMEDIATE 事务中完成读取最新图谱、合入 ops 与提交，防止多进程并发 push 互相覆写。"""
        ts = _now_iso()
        clean_ws_arg = (workspace_root or "").strip()[:1024] or None
        incoming_ops = list(ops or [])

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            existing = None
            if board_id:
                existing = conn.execute(
                    "SELECT board_id, title, body, mood, energy, workspace_root, graph_json, content_version, created_at FROM boards WHERE board_id = ?",
                    (board_id,),
                ).fetchone()
            if existing is None:
                base_graph: dict[str, Any] = {"nodes": [], "edges": []}
                bid = board_id or f"board-{uuid.uuid4().hex[:12]}"
                final_title = (title or "").strip()[:120] or "未命名思考画板"
                final_body = (body or "")[:50_000]
                final_mood = None
                final_energy = None
                final_ws = clean_ws_arg
                next_version = 1
                created_at = ts
            else:
                bid = str(existing["board_id"])
                if replace_graph:
                    base_graph = {"nodes": [], "edges": []}
                else:
                    try:
                        base_graph = _normalize_graph(json.loads(existing["graph_json"] or "{}"))
                    except ValueError:
                        base_graph = {"nodes": [], "edges": []}
                final_title = title.strip()[:120] if title is not None and title.strip() else str(existing["title"])
                final_body = body[:50_000] if body is not None else str(existing["body"])
                final_mood = existing["mood"]
                final_energy = existing["energy"]
                existing_ws = str(existing["workspace_root"]).strip() if existing["workspace_root"] else None
                final_ws = clean_ws_arg if clean_ws_arg is not None else existing_ws
                next_version = int(existing["content_version"] or 1) + 1
                created_at = str(existing["created_at"])

            working, applied = apply_lite_graph_ops_batch(base_graph, incoming_ops)
            final_node_count = len(working["nodes"])
            graph_str = json.dumps(working, ensure_ascii=False)
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO boards(board_id, title, body, mood, energy, workspace_root, graph_json, node_count, content_version, created_at, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        bid,
                        final_title,
                        final_body,
                        final_mood,
                        final_energy,
                        final_ws,
                        graph_str,
                        final_node_count,
                        next_version,
                        ts,
                        ts,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE boards
                    SET title = ?, body = ?, workspace_root = ?, graph_json = ?, node_count = ?, content_version = ?, updated_at = ?
                    WHERE board_id = ?
                    """,
                    (final_title, final_body, final_ws, graph_str, final_node_count, next_version, ts, bid),
                )

            if final_ws:
                conn.execute(
                    "INSERT OR REPLACE INTO store_meta(key, value) VALUES ('last_workspace_root', ?)",
                    (final_ws,),
                )

            ckpt_id = f"ckpt-{uuid.uuid4().hex[:12]}"
            max_seq_row = conn.execute(
                "SELECT COALESCE(MAX(save_seq), 0) FROM checkpoints WHERE board_id = ?",
                (bid,),
            ).fetchone()
            next_save_seq = int(max_seq_row[0] or 0) + 1
            merged_metrics = dict(metrics) if isinstance(metrics, dict) else {
                "source": "agent_push_cards",
                "topology": "concept_hierarchy",
                "sibling_order": "document_order",
            }
            merged_metrics["applied_ops"] = applied
            conn.execute(
                """
                INSERT INTO checkpoints(ckpt_id, board_id, body_snapshot, graph_json, metrics_json, save_seq, created_at)
                VALUES (?,?,?,?,?,?,?)
                """,
                (
                    ckpt_id,
                    bid,
                    final_body,
                    graph_str,
                    json.dumps(merged_metrics, ensure_ascii=False),
                    next_save_seq,
                    ts,
                ),
            )
            return {
                "created": existing is None,
                "applied_ops": applied,
                "board": {
                    "board_id": bid,
                    "title": final_title,
                    "body": final_body,
                    "mood": final_mood,
                    "energy": final_energy,
                    **({"workspace_root": final_ws} if final_ws else {}),
                    "node_count": final_node_count,
                    "content_version": next_version,
                    "revision_token": f"{ts}:v{next_version}:{final_node_count}",
                    "created_at": created_at,
                    "updated_at": ts,
                },
                "graph": working,
                "checkpoint_id": ckpt_id,
            }

        saved = self._run_write_tx(_tx)
        register_lite_store_path(self.db_path)
        return saved

    def attach_reference(
        self,
        *,
        board_id: str | None = None,
        board_title: str | None = None,
        title: str | None = None,
        content: str | None = None,
        filename: str | None = None,
        content_base64: str | None = None,
        kb_mode: str = "sidecar",
        source_path: str | None = None,
        node_id: str | None = None,
        parent_node_id: str | None = None,
        create_source_node: bool = True,
        anchor_quote: str | None = None,
        anchor_start: int | None = None,
        anchor_end: int | None = None,
    ) -> dict[str, Any]:
        """离线模式下暂存参考文献并生成 source 文献源节点；桌面端启动时自动解析 PDF 并迁移为正式文献源。"""
        clean_kb_mode = kb_mode if kb_mode in ("sidecar", "context", "off") else "sidecar"
        clean_filename = Path(filename).name.strip() if isinstance(filename, str) and filename.strip() else None
        resolved_text = (content or "").strip()
        resolved_b64: str | None = None

        if not resolved_text and content_base64:
            try:
                raw_bytes = base64.b64decode(content_base64, validate=True)
            except Exception as exc:
                raise ValueError("content_base64 不是有效的 Base64 数据") from exc
            if not raw_bytes:
                raise ValueError("上传的文献内容为空")
            if len(raw_bytes) > MAX_STAGE_UPLOAD_BYTES:
                raise ValueError("文献体积超过 20 MiB 上限")
            suffix = Path(clean_filename or "").suffix.lower()
            if suffix in TEXT_FILE_EXTENSIONS:
                try:
                    decoded = raw_bytes.decode("utf-8-sig")
                except UnicodeDecodeError as exc:
                    raise ValueError("文本文件不是有效的 UTF-8 编码") from exc
                if "\0" in decoded or not decoded.strip():
                    raise ValueError("文本文件为空或包含二进制控制字符")
                resolved_text = decoded.strip()
            else:
                if not clean_filename:
                    raise ValueError("二进制文献必须提供带扩展名的 filename（如 paper.pdf）")
                resolved_b64 = base64.b64encode(raw_bytes).decode("ascii")

        if not resolved_text and not resolved_b64:
            raise ValueError("请提供文献正文 content 或二进制文件（file_path / content_base64）")
        if len(resolved_text) > MAX_STAGE_TEXT_CHARS:
            raise ValueError(
                f"文献文本超过 {MAX_STAGE_TEXT_CHARS:,} 字符上限（当前 {len(resolved_text):,} 字符），请拆分后挂载"
            )

        derived_title = (
            (title or "").strip()
            or (Path(clean_filename).stem.strip() if clean_filename else "")
            or "参考文献"
        )[:300]

        digest_material = resolved_text.encode("utf-8") if resolved_text else (resolved_b64 or "").encode("ascii")
        doc_id = f"litedoc-{hashlib.sha1(digest_material).hexdigest()[:12]}"

        clean_bid = (board_id or "").strip() or None
        existing = self.get_board(clean_bid) if clean_bid else None
        created_board = existing is None
        working_graph = existing["graph"] if existing is not None else {"nodes": [], "edges": []}

        clean_parent = (parent_node_id or "").strip()[:64] or None
        clean_node = (node_id or "").strip()[:64] or None
        clean_quote = (anchor_quote or "").strip()[:600] or None

        ops: list[dict[str, Any]] = []
        if create_source_node:
            seed = f"{doc_id}:{clean_parent or 'root'}:{anchor_start or ''}:{clean_quote or ''}"
            target_node_id = clean_node or f"src_{hashlib.sha1(seed.encode('utf-8')).hexdigest()[:8]}"
            role = "source_node"
            label = f"摘录：{clean_quote[:22]}" if clean_quote else derived_title[:42]
            summary_note = (
                resolved_text[:220].replace("\n", " ")
                if resolved_text
                else f"待桌面端解析二进制文献：{clean_filename or derived_title}"
            )
            node_op: dict[str, Any] = {
                "op": "upsert_node",
                "id": target_node_id,
                "kind": "source",
                "label": label,
                "parent_id": clean_parent,
                "origin": "reference",
                "stage": "committed",
                "ref_doc_ids": [doc_id],
                "note": summary_note,
            }
            if resolved_text and clean_quote:
                pos = resolved_text.find(clean_quote)
                if pos >= 0:
                    anchor_start = pos
                    anchor_end = pos + len(clean_quote)
                    node_op["evidence"] = {
                        "start": anchor_start,
                        "end": anchor_end,
                        "quote": clean_quote,
                        "source_type": "inbox_doc",
                        "source_id": doc_id,
                    }
            ops.append(node_op)
            if clean_parent:
                ops.append(
                    {
                        "op": "upsert_edge",
                        "id": f"e_{clean_parent}_{target_node_id}",
                        "from": clean_parent,
                        "to": target_node_id,
                        "relation": "参考文献",
                        "edge_kind": "tree",
                    }
                )
            working_graph, _ = apply_lite_graph_ops_batch(working_graph, ops)
        else:
            if not clean_node:
                raise ValueError("create_source_node=false 时必须指定已存在的 node_id")
            target_node_id = clean_node
            role = "attached_ref"
            matched = False
            for node in working_graph["nodes"]:
                if node.get("id") == target_node_id:
                    refs = list(node.get("ref_doc_ids") or [])
                    if doc_id not in refs:
                        refs.append(doc_id)
                    node["ref_doc_ids"] = refs
                    matched = True
                    break
            if not matched:
                raise ValueError(f"目标节点 {target_node_id} 不存在于当前思考画板")

        saved = self.save_board(
            board_id=existing["board"]["board_id"] if existing else clean_bid,
            title=(board_title or derived_title)[:120] if created_board else board_title,
            graph=working_graph,
            metrics={"source": "agent_attach_reference", "doc_id": doc_id},
        )
        final_board_id = saved["board"]["board_id"]
        ref_id = f"literef-{uuid.uuid4().hex[:12]}"
        ts = _now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO references_staging(
                    ref_id, doc_id, board_id, node_id, role, title,
                    content, filename, content_base64, kb_mode, source_path,
                    anchor_quote, anchor_start, anchor_end, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    ref_id,
                    doc_id,
                    final_board_id,
                    target_node_id,
                    role,
                    derived_title,
                    resolved_text,
                    clean_filename,
                    resolved_b64,
                    clean_kb_mode,
                    source_path,
                    clean_quote,
                    anchor_start if (anchor_start is not None and anchor_end is not None) else None,
                    anchor_end if (anchor_start is not None and anchor_end is not None) else None,
                    ts,
                ),
            )
            conn.commit()
        register_lite_store_path(self.db_path)

        chunks_preview = _preview_lite_chunks(resolved_text)
        return {
            "ok": True,
            "mode": "lite",
            "created_board": created_board,
            "board": saved["board"],
            "checkpoint_id": saved["checkpoint_id"],
            "doc_id": doc_id,
            "source_node_id": target_node_id,
            "graph": saved["graph"],
            "ops": ops,
            "reference": {
                "bind_id": ref_id,
                "diary_id": final_board_id,
                "node_id": target_node_id,
                "doc_id": doc_id,
                "role": role,
                "title": derived_title,
                "chars": len(resolved_text),
                "chunk_count": len(chunks_preview),
                "summary_text": resolved_text[:240] if resolved_text else "",
                "outline": [],
                "anchor_quote": clean_quote,
                "anchor_start": anchor_start if (anchor_start is not None and anchor_end is not None) else None,
                "anchor_end": anchor_end if (anchor_start is not None and anchor_end is not None) else None,
                "created_at": ts,
            },
            "chunks_preview": chunks_preview,
            "warnings": (
                ["当前桌面端未运行，二进制文献已安全暂存至离线副库，将在下次桌面端启动时自动沙箱解析并补齐原文分块。"]
                if resolved_b64 and not resolved_text
                else []
            ),
        }

    def add_inbox(
        self,
        *,
        title: str,
        content: str,
        kb_mode: str = "sidecar",
        source_path: str | None = None,
    ) -> dict[str, Any]:
        """离线模式下按内容 SHA-1 幂等去重暂存资料收件箱条目，待桌面端同步时自动合入正式收件箱。"""
        clean_title = (title or "").strip()[:300]
        clean_content = (content or "").strip()
        if not clean_title:
            raise ValueError("资料标题不能为空")
        if not clean_content:
            raise ValueError("资料正文不能为空")
        if len(clean_content) > 200_000:
            raise ValueError("资料正文超过 200,000 字符上限")
        clean_kb_mode = kb_mode if kb_mode in ("context", "sidecar", "off") else "sidecar"
        clean_source = (source_path or "").strip()[:512] or None
        digest = hashlib.sha1(clean_content.encode("utf-8")).hexdigest()[:12]
        doc_id = f"liteinbox-{digest}"
        ts = _now_iso()
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT doc_id, batch_id, kb_mode, created_at FROM inbox_staging WHERE doc_id = ? LIMIT 1",
                (doc_id,),
            ).fetchone()
            if existing is not None:
                if existing["kb_mode"] != clean_kb_mode:
                    conn.execute(
                        "UPDATE inbox_staging SET kb_mode = ? WHERE doc_id = ?",
                        (clean_kb_mode, doc_id),
                    )
                    conn.commit()
                added, skipped = 0, 1
                batch_id = str(existing["batch_id"])
                created_at = str(existing["created_at"])
            else:
                batch_id = f"litebatch-{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO inbox_staging(doc_id, batch_id, title, content, kb_mode, source_path, created_at)
                    VALUES (?,?,?,?,?,?,?)
                    """,
                    (doc_id, batch_id, clean_title, clean_content, clean_kb_mode, clean_source, ts),
                )
                conn.commit()
                added, skipped = 1, 0
                created_at = ts
        register_lite_store_path(self.db_path)
        return {
            "ok": True,
            "mode": "lite",
            "doc_id": doc_id,
            "batch_id": batch_id,
            "added": added,
            "skipped": skipped,
            "kb_mode": clean_kb_mode,
            "title": clean_title,
            "chars": len(clean_content),
            "created_at": created_at,
        }

    def list_inbox_recent(self, *, limit: int = 15) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT doc_id, batch_id, title, substr(content, 1, 200) AS preview, length(content) AS chars, kb_mode, source_path, created_at FROM inbox_staging ORDER BY created_at DESC LIMIT ?",
                (max(1, min(limit, 100)),),
            ).fetchall()
        return [
            {
                "id": str(r["doc_id"]),
                "doc_id": str(r["doc_id"]),
                "batch_id": str(r["batch_id"]),
                "title": str(r["title"]),
                "preview": str(r["preview"] or ""),
                "chars": int(r["chars"] or 0),
                "kb_mode": str(r["kb_mode"] or "sidecar"),
                "source_path": r["source_path"],
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    def _load_cached_board_search_records(
        self,
        conn: sqlite3.Connection,
    ) -> list[tuple[str, str, list[dict[str, Any]]]]:
        """按 (board_id, content_version) 增量缓存已解码节点索引，未修改画板零 graph_json 溢出页读取与零重复 JSON 解析。"""
        meta_rows = conn.execute(
            "SELECT board_id, title, COALESCE(content_version, 1) AS content_version "
            "FROM boards ORDER BY updated_at DESC, rowid DESC"
        ).fetchall()
        if not meta_rows:
            self._board_search_cache.clear()
            return []

        live_ids = {str(r["board_id"]) for r in meta_rows}
        for stale_id in list(self._board_search_cache):
            if stale_id not in live_ids:
                self._board_search_cache.pop(stale_id, None)

        missing_ids = [
            str(r["board_id"])
            for r in meta_rows
            if self._board_search_cache.get(str(r["board_id"]), (-1, []))[0] != int(r["content_version"])
        ]
        if missing_ids:
            fetched_graphs: dict[str, str] = {}
            for offset in range(0, len(missing_ids), 200):
                batch = missing_ids[offset : offset + 200]
                placeholders = ",".join("?" for _ in batch)
                for grow in conn.execute(
                    f"SELECT board_id, graph_json FROM boards WHERE board_id IN ({placeholders})",
                    batch,
                ).fetchall():
                    fetched_graphs[str(grow["board_id"])] = str(grow["graph_json"] or "{}")

            meta_ver_by_id = {str(r["board_id"]): int(r["content_version"]) for r in meta_rows}
            for bid, raw_json in fetched_graphs.items():
                try:
                    graph = json.loads(raw_json)
                except ValueError:
                    graph = {}
                records: list[dict[str, Any]] = []
                for node in (graph.get("nodes") or []) if isinstance(graph, dict) else []:
                    if not isinstance(node, dict):
                        continue
                    nid = str(node.get("id") or "").strip()
                    label = str(node.get("label") or "").strip()
                    if not nid or not label:
                        continue
                    kind = str(node.get("kind") or "fact")
                    tag = str(node.get("tag") or "")
                    icon = str(node.get("icon") or "")
                    note = str(node.get("note") or "")
                    latex = str(node.get("latex") or "")
                    dev_status = node.get("dev_status") if isinstance(node.get("dev_status"), str) else None
                    stage = str(node.get("stage") or "committed")
                    raw_refs = node.get("ref_doc_ids")
                    ref_ids = (
                        [str(x).strip() for x in raw_refs if isinstance(x, str) and str(x).strip()]
                        if isinstance(raw_refs, list)
                        else []
                    )
                    hay_lower = f"{label}\n{tag}\n{note}\n{latex}\n{dev_status or ''}".lower()
                    records.append(
                        {
                            "id": nid,
                            "kind": kind,
                            "tag": tag,
                            "icon": icon,
                            "label": label,
                            "note": note,
                            "latex": latex,
                            "dev_status": dev_status,
                            "stage": stage,
                            "ref_doc_ids": ref_ids,
                            "hay_lower": hay_lower,
                        }
                    )
                self._board_search_cache[bid] = (meta_ver_by_id.get(bid, 1), records)

        out: list[tuple[str, str, list[dict[str, Any]]]] = []
        for r in meta_rows:
            bid = str(r["board_id"])
            btitle = str(r["title"] or "思考画板")
            cached = self._board_search_cache.get(bid)
            out.append((bid, btitle, cached[1] if cached is not None else []))
        return out

    def search_knowledge(
        self,
        query: str,
        *,
        scope: str = "all",
        limit: int = 20,
    ) -> dict[str, Any]:
        """离线模式下跨副库画板语义卡片、画板正文、挂载文献与收件箱暂存条目执行即时检索（C 层预筛 + 版本化节点缓存）。"""
        clean_q = (query or "").replace("\0", "").strip()
        clean_scope = scope if scope in ("all", "cards", "boards", "inbox") else "all"
        if not clean_q:
            return {"ok": True, "mode": "lite", "query": "", "hits": []}
        needle = clean_q.lower()
        cap = max(1, min(limit, 50))
        hits: list[dict[str, Any]] = []

        with self._lock, self._connect() as conn:
            board_index = (
                self._load_cached_board_search_records(conn)
                if clean_scope in ("all", "cards")
                else []
            )
            matched_boards = (
                conn.execute(
                    """
                    SELECT board_id, title, substr(body, 1, 180) AS body_head
                    FROM boards
                    WHERE instr(lower(title), ?) > 0 OR instr(lower(body), ?) > 0
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (needle, needle, cap),
                ).fetchall()
                if clean_scope in ("all", "boards")
                else []
            )
            inbox_rows = (
                conn.execute(
                    """
                    SELECT doc_id,
                           title,
                           instr(lower(content), ?) AS match_pos,
                           substr(content, max(1, instr(lower(content), ?) - 24), 130) AS excerpt
                    FROM inbox_staging
                    WHERE instr(lower(title), ?) > 0 OR instr(lower(content), ?) > 0
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (needle, needle, needle, needle, cap),
                ).fetchall()
                if clean_scope in ("all", "inbox")
                else []
            )
            ref_rows = (
                conn.execute(
                    """
                    SELECT doc_id,
                           board_id,
                           title,
                           instr(lower(content), ?) AS match_pos,
                           substr(content, max(1, instr(lower(content), ?) - 24), 130) AS excerpt
                    FROM references_staging
                    WHERE content != ''
                      AND (instr(lower(title), ?) > 0 OR instr(lower(content), ?) > 0)
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (needle, needle, needle, needle, cap),
                ).fetchall()
                if clean_scope in ("all", "inbox")
                else []
            )

        if clean_scope in ("all", "cards"):
            for bid, btitle, nodes in board_index:
                if len(hits) >= cap:
                    break
                for nd in nodes:
                    if needle in nd["hay_lower"]:
                        nid = nd["id"]
                        icon = nd["icon"]
                        tag = nd["tag"] or nd["kind"] or "卡片"
                        badge = f"{icon} {tag}".strip()
                        extra = nd["latex"] or nd["note"]
                        hits.append(
                            {
                                "kind": "card",
                                "id": f"{bid}:{nid}",
                                "board_id": bid,
                                "node_id": nid,
                                "doc_id": None,
                                "title": nd["label"][:140],
                                "badge": badge[:24] or "卡片",
                                "card_kind": nd["kind"],
                                "dev_status": nd["dev_status"],
                                "latex": nd["latex"] or None,
                                "note": nd["note"] or None,
                                "ref_doc_ids": list(nd["ref_doc_ids"]),
                                "route": f"/write?board={bid}&focus_node={nid}",
                                "snippet": f"画板《{btitle}》" + (f" · {extra[:90]}" if extra else ""),
                            }
                        )
                        if len(hits) >= cap:
                            break

        if clean_scope in ("all", "boards") and len(hits) < cap:
            for brow in matched_boards:
                if len(hits) >= cap:
                    break
                bid = str(brow["board_id"])
                hits.append(
                    {
                        "kind": "board",
                        "id": bid,
                        "board_id": bid,
                        "node_id": None,
                        "doc_id": None,
                        "title": str(brow["title"] or "思考画板"),
                        "badge": "思考画板",
                        "route": f"/write?board={bid}",
                        "snippet": str(brow["body_head"] or "")[:140].replace("\n", " ") or "独立思考画板",
                    }
                )

        if clean_scope in ("all", "inbox") and len(hits) < cap:
            seen_docs: set[str] = set()
            for r in [*inbox_rows, *ref_rows]:
                if len(hits) >= cap:
                    break
                did = str(r["doc_id"])
                if did in seen_docs:
                    continue
                seen_docs.add(did)
                rtitle = str(r["title"] or "资料")
                raw_excerpt = str(r["excerpt"] or "").replace("\n", " ").strip()
                pos = int(r["match_pos"] or 0)
                snippet = f"…{raw_excerpt}" if pos > 24 else raw_excerpt
                hits.append(
                    {
                        "kind": "inbox",
                        "id": did,
                        "doc_id": did,
                        "board_id": r["board_id"] if "board_id" in r.keys() else None,
                        "node_id": None,
                        "title": rtitle,
                        "badge": "资料库",
                        "route": "/inbox",
                        "snippet": snippet[:160],
                    }
                )

        return {"ok": True, "mode": "lite", "query": clean_q, "hits": hits[:cap]}

    def get_reference_detail(self, doc_id: str) -> dict[str, Any]:
        """离线模式下读取已挂载暂存文献（litedoc-*）或收件箱暂存资料（liteinbox-*）的目录大纲与精确字符偏移分块。"""
        clean_id = (doc_id or "").strip()
        if not clean_id:
            raise LookupError("目标参考文献标识不能为空")

        with self._lock, self._connect() as conn:
            ref_row = conn.execute(
                """
                SELECT doc_id, title, content, filename, source_path, created_at
                FROM references_staging
                WHERE doc_id = ?
                ORDER BY CASE WHEN content != '' THEN 0 ELSE 1 END ASC, rowid DESC
                LIMIT 1
                """,
                (clean_id,),
            ).fetchone()
            inbox_row = (
                None
                if ref_row is not None
                else conn.execute(
                    "SELECT doc_id, title, content, source_path, created_at FROM inbox_staging WHERE doc_id = ? LIMIT 1",
                    (clean_id,),
                ).fetchone()
            )

        if ref_row is None and inbox_row is None:
            raise LookupError(f"目标参考文献不存在：{clean_id}")

        if ref_row is not None:
            title = str(ref_row["title"] or "未命名文献")
            content = str(ref_row["content"] or "")
            source_path = ref_row["source_path"] or ref_row["filename"]
            source_kind = "file" if source_path else "paste"
            created_at = str(ref_row["created_at"] or "")
        else:
            assert inbox_row is not None
            title = str(inbox_row["title"] or "未命名资料")
            content = str(inbox_row["content"] or "")
            source_path = inbox_row["source_path"]
            source_kind = "paste"
            created_at = str(inbox_row["created_at"] or "")

        heading_re = re.compile(r"^[ \t]*(#{1,4})\s+(.+?)\s*$")
        line_re = re.compile(r"[^\n]*(?:\n|$)")
        outline: list[dict[str, Any]] = []
        paragraphs: list[tuple[str, int, int]] = []
        current_heading = title[:120]
        p_start: int | None = None
        p_end = 0

        def _trim(s: int, e: int) -> tuple[int, int] | None:
            while s < e and content[s].isspace():
                s += 1
            while e > s and content[e - 1].isspace():
                e -= 1
            return (s, e) if s < e else None

        def _flush() -> None:
            nonlocal p_start, p_end
            if p_start is not None:
                tr = _trim(p_start, p_end)
                if tr is not None:
                    paragraphs.append((current_heading, tr[0], tr[1]))
                p_start = None

        for m in line_re.finditer(content):
            ls_pos, le_pos = m.span()
            if ls_pos == le_pos:
                break
            line_no_nl = content[ls_pos:le_pos].rstrip("\r\n")
            if not line_no_nl.strip():
                _flush()
                continue
            hm = heading_re.match(line_no_nl)
            if hm:
                _flush()
                lvl = len(hm.group(1))
                htxt = hm.group(2).strip()[:120] or title[:120]
                current_heading = htxt
                if len(outline) < 24:
                    outline.append({"level": lvl, "heading": htxt, "char_start": ls_pos})
                continue
            if p_start is None:
                p_start = ls_pos
            p_end = le_pos
        _flush()

        if not paragraphs and content.strip():
            tr_all = _trim(0, len(content))
            if tr_all is not None:
                paragraphs.append((current_heading, tr_all[0], tr_all[1]))

        chunks: list[dict[str, Any]] = []
        chunk_size = 360
        step = 300
        for htxt, s_idx, e_idx in paragraphs:
            cursor = s_idx
            while cursor < e_idx:
                win_end = min(e_idx, cursor + chunk_size)
                sub = _trim(cursor, win_end)
                if sub is not None:
                    c_idx = len(chunks)
                    chunks.append(
                        {
                            "chunk_id": f"litechunk-{clean_id[:16]}-{c_idx}",
                            "chunk_index": c_idx,
                            "heading": htxt,
                            "char_start": sub[0],
                            "char_end": sub[1],
                            "chunk_text": content[sub[0] : sub[1]],
                        }
                    )
                if win_end >= e_idx:
                    break
                cursor += step

        summary_parts: list[str] = []
        if outline:
            summary_parts.append("章节：" + " / ".join(o["heading"] for o in outline[:6]))
        if chunks:
            summary_parts.append(" ".join(chunks[0]["chunk_text"].split())[:220])
        elif not content:
            summary_parts.append("二进制离线暂存文献（待桌面端启动后沙箱解析全文分块）")

        return {
            "ok": True,
            "mode": "lite",
            "doc_id": clean_id,
            "title": title,
            "content": content,
            "source_kind": source_kind,
            "source_path": source_path,
            "created_at": created_at,
            "chars": len(content),
            "summary_text": "；".join(summary_parts)[:320],
            "outline": outline,
            "chunks": chunks,
        }

    def recall_pitfall_candidates(
        self,
        keywords: list[str],
        *,
        exclude_board_id: str | None = None,
        limit: int = 3,
    ) -> list[dict[str, Any]]:
        """按排障关键词从离线副库历史画板踩坑/根因卡与旁路收件箱召回高相关经验（零个人日记触碰）。"""
        raw_kws = [k.strip() for k in keywords if isinstance(k, str) and len(k.strip()) >= 2]
        cleaned_kws = [(k, k.lower()) for k in raw_kws]
        if not cleaned_kws:
            return []
        cap = max(1, min(limit, 5))
        with self._lock, self._connect() as conn:
            board_index = self._load_cached_board_search_records(conn)
            kw_clauses = " OR ".join("instr(lower(title), ?) > 0 OR instr(lower(substr(content, 1, 1500)), ?) > 0" for _ in cleaned_kws)
            kw_params: list[str] = []
            for _, kw_low in cleaned_kws:
                kw_params.extend([kw_low, kw_low])
            inbox_rows = conn.execute(
                f"SELECT doc_id, title, substr(content, 1, 1500) AS content_head, kb_mode, source_path "
                f"FROM inbox_staging WHERE kb_mode != 'off' AND ({kw_clauses}) ORDER BY created_at DESC",
                kw_params,
            ).fetchall()

        scored: list[tuple[int, dict[str, Any]]] = []
        seen_labels: set[str] = set()

        for bid, btitle, nodes in board_index:
            if exclude_board_id and bid == exclude_board_id:
                continue
            for node in nodes:
                if node["stage"] == "candidate":
                    continue
                ds = node["dev_status"] or ""
                kind = node["kind"]
                if ds not in ("pitfall", "verified", "located") and kind not in ("con", "conclusion"):
                    continue
                label = node["label"]
                if not label or label.lower() in seen_labels:
                    continue
                if is_noisy_diagnostic_card_text(label):
                    continue
                hay = f"{node['hay_lower']} {btitle.lower()}"
                matched = [orig for orig, low in cleaned_kws if low in hay]
                if not has_specific_recall_match(matched):
                    continue
                score = sum(3 if len(kw) >= 5 else 1 for kw in matched) + (2 if ds == "pitfall" else 1)
                seen_labels.add(label.lower())
                scored.append(
                    (
                        score,
                        {
                            "source_kind": "card",
                            "board_id": bid,
                            "board_title": btitle,
                            "node_id": node["id"],
                            "label": label,
                            "note": node["note"],
                            "dev_status": "pitfall" if (ds == "pitfall" or kind == "con") else "verified",
                            "matched_keywords": [m.lower() for m in matched[:4]],
                        },
                    )
                )

        for r in inbox_rows:
            rtitle = str(r["title"] or "收件箱复盘").strip()
            if not rtitle or rtitle.lower() in seen_labels:
                continue
            if is_noisy_diagnostic_card_text(rtitle):
                continue
            rcontent = str(r["content_head"] or "")
            hay = f"{rtitle} {r['source_path'] or ''} {rcontent}".lower()
            matched = [orig for orig, low in cleaned_kws if low in hay]
            if not has_specific_recall_match(matched):
                continue
            score = sum(3 if len(kw) >= 5 else 1 for kw in matched)
            pos = rcontent.lower().find(matched[0].lower())
            snippet = (
                rcontent[max(0, pos - 20) : pos + 120].replace("\n", " ").strip()
                if pos >= 0
                else rcontent[:120].replace("\n", " ").strip()
            )
            seen_labels.add(rtitle.lower())
            scored.append(
                (
                    score,
                    {
                        "source_kind": "inbox",
                        "doc_id": str(r["doc_id"]),
                        "board_title": "资料收件箱",
                        "label": rtitle,
                        "note": (f"{r['source_path']} · " if r["source_path"] else "") + snippet,
                        "dev_status": "pitfall" if ("踩坑" in hay or "pitfall" in hay) else "verified",
                        "matched_keywords": [m.lower() for m in matched[:4]],
                    },
                )
            )

        scored.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in scored[:cap]]

    def triage_diagnostic(
        self,
        *,
        raw_text: str,
        board_id: str | None = None,
        title: str | None = None,
        parent_node_id: str | None = None,
        recall_pitfalls: bool = True,
        persist: bool = True,
        workspace_root: str | None = None,
    ) -> dict[str, Any]:
        """离线零模型确定性解析堆栈 / 编译器报错 / git diff，并自动挂载历史踩坑候选卡片。"""
        plan = parse_diagnostic_to_graph_ops(raw_text, parent_node_id=parent_node_id)
        clean_bid = (board_id or "").strip() or None
        existing = self.get_board(clean_bid) if clean_bid else None
        base_graph = existing["graph"] if existing is not None else {"nodes": [], "edges": []}
        existing_ids = {str(n.get("id")) for n in base_graph.get("nodes") or [] if isinstance(n, dict)}

        recalled_hits: list[dict[str, Any]] = []
        recall_ops: list[dict[str, Any]] = []
        if recall_pitfalls and plan["keywords"]:
            recalled_hits = self.recall_pitfall_candidates(
                plan["keywords"],
                exclude_board_id=existing["board"]["board_id"] if existing else clean_bid,
                limit=3,
            )
            recall_ops, recalled_hits = build_pitfall_recall_ops(
                root_node_id=plan["root_node_id"],
                hits=recalled_hits,
                existing_node_ids=existing_ids | {str(op.get("id")) for op in plan["ops"] if op.get("id")},
            )

        all_ops = [*plan["ops"], *recall_ops]
        merged_graph, applied_ops = apply_lite_graph_ops_batch(base_graph, all_ops)

        if not persist:
            return {
                "ok": True,
                "mode": "lite",
                "persisted": False,
                "created": False,
                "diagnostic_kind": plan["diagnostic_kind"],
                "summary_title": plan["summary_title"],
                "root_node_id": plan["root_node_id"],
                "anchors": plan["anchors"],
                "keywords": plan["keywords"],
                "risk_count": plan["risk_count"],
                "recalled_pitfalls": recalled_hits,
                "applied_ops": applied_ops,
                "ops": all_ops,
                "board": existing["board"] if existing else None,
                "checkpoint_id": None,
                "graph": merged_graph,
            }

        resolved_title = (
            (title or "").strip()[:120]
            or (None if existing is not None else plan["summary_title"])
        )
        saved = self.push_cards(
            board_id=existing["board"]["board_id"] if existing else clean_bid,
            title=resolved_title,
            workspace_root=workspace_root,
            ops=all_ops,
            metrics={
                "source": "diagnostic_triage",
                "diagnostic_kind": plan["diagnostic_kind"],
                "recalled_count": len(recalled_hits),
            },
        )
        return {
            "ok": True,
            "mode": "lite",
            "persisted": True,
            "created": bool(saved.get("created")),
            "diagnostic_kind": plan["diagnostic_kind"],
            "summary_title": plan["summary_title"],
            "root_node_id": plan["root_node_id"],
            "anchors": plan["anchors"],
            "keywords": plan["keywords"],
            "risk_count": plan["risk_count"],
            "recalled_pitfalls": recalled_hits,
            "applied_ops": applied_ops,
            "ops": all_ops,
            "board": saved["board"],
            "boards": self.list_boards(),
            "checkpoint_id": saved["checkpoint_id"],
            "graph": saved["graph"],
        }


# —— 零模型确定性报错堆栈 / 编译器诊断 / Git Diff 因果拆树与祖先连通投影 ————

_PY_FRAME_RE = re.compile(r'^\s*File "([^"]+)", line (\d+)(?:, in ([^\s]+))?')
_PY_EXC_RE = re.compile(
    r"^\s*(?:E\s+)?([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning|Exit|Interrupt|Failure|Fault))\s*(?::\s*(.*))?$"
)
_JS_FRAME_RE = re.compile(
    r"^\s*at\s+(?:([^\s(]+)\s+\()?((?:\/|[A-Za-z]:[\\/]|[A-Za-z0-9_.-]+[\\/])[^():\s]+\.[A-Za-z0-9]+):(\d+)(?::(\d+))?\)?"
)
_JS_ERR_HEAD_RE = re.compile(r"^\s*([A-Za-z0-9_]*(?:Error|Exception)):\s+(.+)$")
_TSC_DIAG_RE = re.compile(
    r"^\s*([^\s(:]+\.[A-Za-z0-9]+)(?:\((\d+),(\d+)\)|:(\d+):(\d+))\s*[-:]?\s*(error|warning)\s+([A-Za-z]+\d+):\s*(.+)$",
    re.IGNORECASE,
)
_RUST_ERR_RE = re.compile(r"^\s*error(?:\[([A-Z]\d+)\])?:\s*(.+)$")
_RUST_LOC_RE = re.compile(r"^\s*-->\s*([^\s:]+\.rs):(\d+):(\d+)")
_COLON_DIAG_RE = re.compile(
    r"^\s*([^\s:]+\.(?:py|pyi|ts|tsx|js|jsx|mjs|cjs|go|rs|java|kt|c|cc|cpp|h|hpp|swift|rb|sql)):(\d+)(?::(\d+))?:\s*(?:(error|warning|fatal|note)[\s:\[\]A-Za-z0-9_-]*:\s*)?(.+)$",
    re.IGNORECASE,
)
_DIFF_FILE_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_DIFF_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:\s*(.*))?$")
_NOISE_PATH_FRAGMENTS = (
    "/site-packages/",
    "\\site-packages\\",
    "node_modules/",
    "node_modules\\",
    "<frozen ",
    "node:internal",
    "/opt/homebrew/Cellar/python@",
    "/Library/Frameworks/Python.framework/",
    "/usr/lib/python",
    "/usr/local/lib/python",
)

_DIAG_KEYWORD_STOPWORDS = frozenset(
    {
        "error",
        "errors",
        "exception",
        "traceback",
        "file",
        "line",
        "from",
        "import",
        "none",
        "true",
        "false",
        "created",
        "completed",
        "command",
        "exited",
        "code",
        "output",
        "failed",
        "failure",
        "warning",
        "status",
        "source",
        "type",
        "content",
        "step",
        "step_index",
        "index",
        "generic",
        "model",
        "done",
        "info",
        "debug",
        "there",
        "were",
        "that",
        "with",
        "this",
        "think",
        "because",
        "running",
        "again",
        "request",
        "bypasssandbox",
        "explicit",
        "user",
        "related",
    }
)

_RAW_LOG_WRAPPER_LINE_RE = re.compile(
    r"^(?:"
    r"(?:Created|Completed)\s+At\s*:\s*\d{4}-\d{2}-\d{2}[T\s].*|"
    r"Command\s+exited\s+with\s+code\s+-?\d+\.?|"
    r"Command\s+output\s*:|"
    r"No\s+output\s+from\s+the\s+command\.?|"
    r"There\s+were\s+sandbox\s+errors\b.*|"
    r"If\s+you\s+think\s+the\s+failure\s+is\s+because\s+of\s+running\s+in\s+the\s+sandbox\b.*"
    r")$",
    re.IGNORECASE,
)
_TRANSCRIPT_JSON_KEYS = (
    '"step_index"',
    '"created_at"',
    '"tool_calls"',
    '"source":"model"',
    '"source": "model"',
    '"type":"generic"',
    '"type": "generic"',
)
_SHORT_TECH_ACRONYM_RE = re.compile(r"^(?:[A-Z][A-Z0-9]{1,4}|E\d{2,4}|TS\d{3,5})$")
_GENERIC_ERROR_SIGNAL_RE = re.compile(
    r"(?:error|exception|fatal|panic|failed|denied|refused|not\s+found|timeout|cannot|invalid|unable|traceback|assertion|报错|失败|异常|冲突|超时|拒绝)",
    re.IGNORECASE,
)


def is_raw_transcript_json_line(text: str) -> bool:
    """精确识别 Antigravity JSONL 转录行，避免误伤常规 API 报错 JSON（如 {\"status\":\"error\"}）。"""
    clean = str(text or "").strip()
    if not clean.startswith("{"):
        return False
    lower = clean.lower()
    if '"step_index"' in lower:
        return True
    hit_count = sum(1 for key in _TRANSCRIPT_JSON_KEYS if key in lower)
    return hit_count >= 2


def is_noisy_diagnostic_card_text(text: str) -> bool:
    """识别原始 JSONL 转录、命令时间戳包装或沙箱提示等低可读性日志垃圾，防止污染卡片与历史召回。"""
    clean = str(text or "").strip()
    if not clean:
        return True
    if is_raw_transcript_json_line(clean):
        return True
    first_line = clean.splitlines()[0].strip()
    if _RAW_LOG_WRAPPER_LINE_RE.match(first_line):
        return True
    lower = clean.lower()
    if "there were sandbox errors" in lower and "bypasssandbox" in lower:
        return True
    return False


def has_specific_recall_match(matched: list[str]) -> bool:
    """过滤单一泛词误召回：命中 >=2 个有效词，或命中单个技术缩写/错误码/中文词/高区分度词时放行。"""
    useful = [kw for kw in matched if kw and kw.lower() not in _DIAG_KEYWORD_STOPWORDS]
    if not useful:
        return False
    if len(useful) >= 2:
        return True
    kw = useful[0]
    if _SHORT_TECH_ACRONYM_RE.match(kw):
        return True
    if any(ch in kw for ch in ("_", ".", "/", ":")):
        return len(kw) >= 4
    if any("\u4e00" <= ch <= "\u9fff" for ch in kw):
        return len(kw) >= 2
    return len(kw) >= 4


def _strip_diagnostic_boilerplate_lines(lines: list[str]) -> list[str]:
    kept: list[str] = []
    for raw in lines:
        s = raw.strip()
        if not s:
            continue
        if _RAW_LOG_WRAPPER_LINE_RE.match(s) or is_raw_transcript_json_line(s):
            continue
        kept.append(s)
    return kept

_DIFF_RISK_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "SQL LIKE 未显式声明 ESCAPE 转义通配符",
        re.compile(r"\bLIKE\s+\?", re.IGNORECASE),
        "含 _ 或 % 的标识符查询可能误匹配或漏召回，建议核对 ESCAPE '\\\\' 与参数转义",
    ),
    (
        "异步上下文疑似混入阻塞式调用",
        re.compile(r"\b(?:time\.sleep|subprocess\.run|requests\.(?:get|post))\s*\("),
        "在 async 路由或事件循环中直接调用同步阻塞函数会拖慢并发响应，建议卸载至线程池",
    ),
    (
        "数据库表结构破坏性变更风险",
        re.compile(r"\b(?:DROP\s+TABLE|ALTER\s+TABLE)\b", re.IGNORECASE),
        "请确认遵循单调追加迁移并同步更新 server/backup.py 备份白名单",
    ),
    (
        "TypeScript 显式 any 类型逃逸",
        re.compile(r"(?::\s*any\b|\bas\s+any\b|<any>)"),
        "违反零显式 any 契约，建议改为 unknown 配合运行时类型窄化",
    ),
    (
        "画布节点动效或嵌套毛玻璃性能隐患",
        re.compile(r"(?:backdrop-filter|<motion\.div[^>]*\blayout\b)"),
        "画布自定义节点禁止直接开启 layout 矩阵动画或叠加嵌套 backdrop-filter",
    ),
    (
        "宽泛裸异常吞没风险",
        re.compile(r"^\+\s*except\s*:\s*$"),
        "裸 except 会吞掉 SystemExit/KeyboardInterrupt 并掩盖真实故障栈",
    ),
)


def _normalize_diag_path(raw_path: str) -> tuple[str, str]:
    cleaned = raw_path.strip().strip('"').strip("'").replace("\\", "/")
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    parts = [p for p in cleaned.split("/") if p]
    basename = parts[-1] if parts else cleaned
    return cleaned, basename


def _is_noise_frame_path(path: str) -> bool:
    return any(frag in path for frag in _NOISE_PATH_FRAGMENTS)


def _extract_diag_keywords(
    *,
    error_codes: list[str],
    anchors: list[dict[str, Any]],
    headline: str,
) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []

    def _push(token: str) -> None:
        clean = token.strip()
        low = clean.lower()
        if len(clean) < 3 or low in seen:
            return
        if low in _DIAG_KEYWORD_STOPWORDS or clean.isdigit():
            return
        seen.add(low)
        out.append(clean)

    for code in error_codes:
        _push(code)
    for anc in anchors:
        _push(str(anc.get("basename") or ""))
        stem = Path(str(anc.get("basename") or "")).stem
        if len(stem) >= 4:
            _push(stem)
    for tok in re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}|[\u4e00-\u9fff]{2,8}", headline):
        _push(tok)
        if len(out) >= 10:
            break
    return out[:10]


def parse_diagnostic_to_graph_ops(
    raw_text: str,
    *,
    parent_node_id: str | None = None,
    id_prefix: str | None = None,
) -> dict[str, Any]:
    """零模型毫秒级解析报错堆栈 / 编译器错误 / git diff 为金字塔排障语义卡片树。"""
    text = (raw_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise ValueError("待拆解的排障日志或 diff 不能为空")
    if len(text) > 200_000:
        text = text[:200_000]

    lines = text.split("\n")
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:6]
    prefix = (id_prefix or f"diag_{digest}").strip()[:24]
    clean_parent = (parent_node_id or "").strip()[:MAX_NODE_ID_CHARS] or None

    ops: list[dict[str, Any]] = []
    anchors: list[dict[str, Any]] = []
    seen_anchors: set[str] = set()
    error_codes: list[str] = []

    def _record_anchor(raw_p: str, line_no: int | None, end_no: int | None = None) -> dict[str, Any]:
        norm_p, base = _normalize_diag_path(raw_p)
        suffix = (
            f":{line_no}-{end_no}"
            if (line_no and end_no and end_no > line_no)
            else (f":{line_no}" if line_no else "")
        )
        canonical = f"{norm_p}{suffix}"
        item = {
            "path": norm_p,
            "basename": base,
            "line": line_no,
            "end_line": end_no if (end_no and line_no and end_no > line_no) else None,
            "canonical": canonical,
        }
        if canonical not in seen_anchors:
            seen_anchors.add(canonical)
            anchors.append(item)
        return item

    # 1. 检测 Unified Git Diff
    if any(line.startswith("diff --git ") for line in lines) or (
        any(line.startswith("@@ -") for line in lines) and any(line.startswith("+++ ") for line in lines)
    ):
        files: list[dict[str, Any]] = []
        cur_file: dict[str, Any] | None = None
        cur_hunk_new_line = 0
        for line in lines:
            m_file = _DIFF_FILE_RE.match(line)
            if m_file:
                norm_p, base = _normalize_diag_path(m_file.group(2))
                cur_file = {
                    "path": norm_p,
                    "basename": base,
                    "added": 0,
                    "removed": 0,
                    "hunks": [],
                    "risks": [],
                }
                files.append(cur_file)
                continue
            if line.startswith("+++ b/") and cur_file is None:
                norm_p, base = _normalize_diag_path(line[6:])
                cur_file = {
                    "path": norm_p,
                    "basename": base,
                    "added": 0,
                    "removed": 0,
                    "hunks": [],
                    "risks": [],
                }
                files.append(cur_file)
                continue
            if cur_file is None:
                continue
            m_hunk = _DIFF_HUNK_RE.match(line)
            if m_hunk:
                new_start = int(m_hunk.group(3))
                new_len = int(m_hunk.group(4) or "1")
                new_end = new_start + max(0, new_len - 1)
                ctx = (m_hunk.group(5) or "").strip()[:60]
                cur_hunk_new_line = new_start
                anc = _record_anchor(cur_file["path"], new_start, new_end if new_end > new_start else None)
                cur_file["hunks"].append({"anchor": anc["canonical"], "context": ctx, "line": new_start})
                continue
            if line.startswith("+") and not line.startswith("+++"):
                cur_file["added"] += 1
                added_code = line[1:]
                for risk_title, risk_re, risk_hint in _DIFF_RISK_RULES:
                    if risk_title == "SQL LIKE 未显式声明 ESCAPE 转义通配符" and "ESCAPE" in added_code.upper():
                        continue
                    if risk_re.search(line if risk_title.startswith("宽泛") else added_code):
                        risk_anc = _record_anchor(cur_file["path"], cur_hunk_new_line or 1)
                        cur_file["risks"].append(
                            {
                                "title": risk_title,
                                "hint": risk_hint,
                                "anchor": risk_anc["canonical"],
                                "snippet": added_code.strip()[:110],
                            }
                        )
                cur_hunk_new_line += 1
            elif line.startswith("-") and not line.startswith("---"):
                cur_file["removed"] += 1
            elif not line.startswith("\\"):
                cur_hunk_new_line += 1

        total_added = sum(f["added"] for f in files)
        total_removed = sum(f["removed"] for f in files)
        total_risks = sum(len(f["risks"]) for f in files)
        root_id = f"{prefix}_root"
        summary_title = f"Diff 走查：{len(files)} 个文件 (+{total_added}/-{total_removed})"
        ops.append(
            {
                "op": "upsert_node",
                "id": root_id,
                "kind": "issue",
                "tag": "变更走查",
                "dev_status": "pitfall" if total_risks > 0 else "investigating",
                "label": f"Git Diff 走查：{len(files)} 个文件变更（+{total_added} / -{total_removed}）",
                "parent_id": clean_parent,
                "note": "涉及文件：" + "、".join(f["path"] for f in files[:5])
                + (f" 等 {len(files)} 处" if len(files) > 5 else ""),
            }
        )
        for idx, f_info in enumerate(files[:4]):
            f_node_id = f"{prefix}_f{idx}"
            hunk_anchors = [h["anchor"] for h in f_info["hunks"][:3]]
            ctxs = [h["context"] for h in f_info["hunks"] if h["context"]][:2]
            note_parts = []
            if hunk_anchors:
                note_parts.append("变更锚点 " + "，".join(hunk_anchors))
            if ctxs:
                note_parts.append("函数/上下文：" + " | ".join(ctxs))
            ops.append(
                {
                    "op": "upsert_node",
                    "id": f_node_id,
                    "kind": "fact",
                    "tag": "文件变更",
                    "dev_status": "located",
                    "label": f"{f_info['basename']}（+{f_info['added']} / -{f_info['removed']}，{max(1, len(f_info['hunks']))} 处 Hunk）",
                    "parent_id": root_id,
                    "note": "；".join(note_parts) or f_info["path"],
                }
            )
            seen_risk_titles: set[str] = set()
            for r_idx, risk in enumerate(f_info["risks"]):
                if risk["title"] in seen_risk_titles or r_idx >= 2:
                    continue
                seen_risk_titles.add(risk["title"])
                ops.append(
                    {
                        "op": "upsert_node",
                        "id": f"{f_node_id}_r{r_idx}",
                        "kind": "con",
                        "tag": "潜在踩坑",
                        "dev_status": "pitfall",
                        "label": f"{risk['title']}（{f_info['basename']}）",
                        "parent_id": f_node_id,
                        "note": f"定位 {risk['anchor']}：{risk['hint']} | 代码：{risk['snippet']}",
                    }
                )
        keywords = _extract_diag_keywords(
            error_codes=error_codes,
            anchors=anchors,
            headline=" ".join(f["basename"] for f in files[:4]),
        )
        return {
            "diagnostic_kind": "git_diff",
            "summary_title": summary_title[:120],
            "root_node_id": root_id,
            "ops": ops,
            "anchors": anchors,
            "keywords": keywords,
            "risk_count": total_risks,
        }

    # 2. 检测 Python Traceback
    py_frames: list[dict[str, Any]] = []
    py_exc_type = ""
    py_exc_msg = ""
    for i, line in enumerate(lines):
        m_py = _PY_FRAME_RE.match(line)
        if m_py:
            raw_p, line_str, fn_name = m_py.group(1), m_py.group(2), m_py.group(3) or "<module>"
            line_no = int(line_str)
            code_line = ""
            if i + 1 < len(lines) and not _PY_FRAME_RE.match(lines[i + 1]) and not _PY_EXC_RE.match(lines[i + 1]):
                cand_code = lines[i + 1].strip()
                if cand_code and not cand_code.startswith("^") and not cand_code.startswith("~"):
                    code_line = cand_code[:120]
            anc = _record_anchor(raw_p, line_no)
            py_frames.append(
                {
                    "anchor": anc,
                    "func": fn_name,
                    "code": code_line,
                    "is_noise": _is_noise_frame_path(anc["path"]),
                }
            )
            continue
        m_exc = _PY_EXC_RE.match(line)
        if m_exc:
            py_exc_type = m_exc.group(1).strip()
            py_exc_msg = (m_exc.group(2) or "").strip()

    if py_frames:
        exc_title = f"{py_exc_type}: {py_exc_msg}" if (py_exc_type and py_exc_msg) else (py_exc_type or "Python 运行时异常")
        if py_exc_type:
            error_codes.append(py_exc_type.split(".")[-1])
        project_frames = [f for f in py_frames if not f["is_noise"]]
        effective_frames = project_frames if project_frames else py_frames
        crash = effective_frames[-1]
        root_id = f"{prefix}_root"
        ops.append(
            {
                "op": "upsert_node",
                "id": root_id,
                "kind": "issue",
                "tag": "异常故障",
                "dev_status": "open",
                "label": exc_title[:180],
                "parent_id": clean_parent,
                "note": f"崩溃落点 {crash['anchor']['canonical']}（in {crash['func']}），共 {len(py_frames)} 层栈帧",
            }
        )
        ops.append(
            {
                "op": "upsert_node",
                "id": f"{prefix}_crash",
                "kind": "fact",
                "tag": "崩溃栈顶",
                "dev_status": "located",
                "label": f"栈顶定位：{crash['anchor']['basename']}:{crash['anchor']['line']} in {crash['func']}",
                "parent_id": root_id,
                "note": f"{crash['anchor']['canonical']}" + (f" — `{crash['code']}`" if crash["code"] else ""),
            }
        )
        upstream = effective_frames[:-1][-3:]
        if upstream:
            chain_str = " → ".join(f"{f['anchor']['canonical']} ({f['func']})" for f in upstream)
            ops.append(
                {
                    "op": "upsert_node",
                    "id": f"{prefix}_chain",
                    "kind": "fact",
                    "tag": "上游调用链",
                    "dev_status": "investigating",
                    "label": f"上游业务调用路径（{len(upstream)} 跳）："
                    + " → ".join(f["func"] for f in upstream),
                    "parent_id": root_id,
                    "note": f"调用链源码锚点：{chain_str}",
                }
            )
        ops.append(
            {
                "op": "upsert_node",
                "id": f"{prefix}_act",
                "kind": "action",
                "tag": "核验行动",
                "dev_status": "open",
                "label": f"核对 {crash['func']} 入参边界与 {py_exc_type or '异常'} 触发条件并补回归用例",
                "parent_id": root_id,
                "note": f"优先检查 {crash['anchor']['canonical']}",
            }
        )
        keywords = _extract_diag_keywords(error_codes=error_codes, anchors=anchors, headline=exc_title)
        return {
            "diagnostic_kind": "python_traceback",
            "summary_title": f"排障：{exc_title[:64]}",
            "root_node_id": root_id,
            "ops": ops,
            "anchors": anchors,
            "keywords": keywords,
            "risk_count": 0,
        }

    # 3. 检测 V8 / JS / TS Stack Trace
    js_frames: list[dict[str, Any]] = []
    js_head = ""
    for line in lines:
        if not js_head:
            m_head = _JS_ERR_HEAD_RE.match(line)
            if m_head:
                error_codes.append(m_head.group(1))
                js_head = f"{m_head.group(1)}: {m_head.group(2).strip()}"
                continue
        m_js = _JS_FRAME_RE.match(line)
        if m_js:
            fn_name = (m_js.group(1) or "<anonymous>").strip()
            raw_p = m_js.group(2)
            line_no = int(m_js.group(3))
            anc = _record_anchor(raw_p, line_no)
            js_frames.append(
                {
                    "anchor": anc,
                    "func": fn_name,
                    "is_noise": _is_noise_frame_path(anc["path"]),
                }
            )

    if js_frames:
        headline = js_head or lines[0].strip()[:160] or "JS/TS 运行时错误"
        proj_js = [f for f in js_frames if not f["is_noise"]]
        eff_js = proj_js if proj_js else js_frames
        top = eff_js[0]
        root_id = f"{prefix}_root"
        ops.append(
            {
                "op": "upsert_node",
                "id": root_id,
                "kind": "issue",
                "tag": "前端/Node异常",
                "dev_status": "open",
                "label": headline[:180],
                "parent_id": clean_parent,
                "note": f"首发故障点 {top['anchor']['canonical']}（in {top['func']}）",
            }
        )
        ops.append(
            {
                "op": "upsert_node",
                "id": f"{prefix}_top",
                "kind": "fact",
                "tag": "故障栈顶",
                "dev_status": "located",
                "label": f"栈顶位置：{top['anchor']['short'] if 'short' in top['anchor'] else top['anchor']['basename']}:{top['anchor']['line']} ({top['func']})",
                "parent_id": root_id,
                "note": f"源码定位：{top['anchor']['canonical']}",
            }
        )
        callers = eff_js[1:4]
        if callers:
            ops.append(
                {
                    "op": "upsert_node",
                    "id": f"{prefix}_callers",
                    "kind": "fact",
                    "tag": "调用上下文",
                    "dev_status": "investigating",
                    "label": "调用栈路径：" + " ← ".join(f["func"] for f in callers),
                    "parent_id": root_id,
                    "note": "关联锚点：" + "，".join(f["anchor"]["canonical"] for f in callers),
                }
            )
        ops.append(
            {
                "op": "upsert_node",
                "id": f"{prefix}_fix",
                "kind": "action",
                "tag": "修复验证",
                "dev_status": "open",
                "label": f"修复 {top['anchor']['basename']}:{top['anchor']['line']} 空值/类型守卫并补充单测",
                "parent_id": root_id,
                "note": f"核验 {top['anchor']['canonical']}",
            }
        )
        keywords = _extract_diag_keywords(error_codes=error_codes, anchors=anchors, headline=headline)
        return {
            "diagnostic_kind": "js_stack",
            "summary_title": f"排障：{headline[:64]}",
            "root_node_id": root_id,
            "ops": ops,
            "anchors": anchors,
            "keywords": keywords,
            "risk_count": 0,
        }

    # 4.0 检测 pytest / go test / node --test 测试失败报告（优先于通用 file:line:msg 编译诊断）
    pytest_fail_re = re.compile(r"^\s*FAILED\s+([^\s:]+)::([^\s-]+)(?:\s+-\s+(.+))?$")
    go_fail_re = re.compile(r"^\s*---\s*FAIL:\s+([A-Za-z0-9_/]+)\s*(?:\(([^)]+)\))?")
    node_fail_re = re.compile(r"^\s*[✖✘]\s+(.+?)(?:\s+\([\d.]+m?s\))?$")
    file_line_err_re = re.compile(r"^\s*([A-Za-z0-9_./-]+\.(?:py|ts|tsx|js|jsx|go|rs)):(\d+):\s*(.*)$")

    if any(pytest_fail_re.match(ln) or go_fail_re.match(ln) or node_fail_re.match(ln) for ln in lines):
        failed_tests: list[dict[str, Any]] = []
        assertion_hints: list[str] = []
        for line in lines:
            m_pf = pytest_fail_re.match(line)
            if m_pf:
                anc = _record_anchor(m_pf.group(1), None)
                failed_tests.append(
                    {
                        "name": f"{anc['basename']}::{m_pf.group(2)}",
                        "reason": (m_pf.group(3) or "").strip(),
                        "anchor": anc["canonical"],
                    }
                )
                continue
            m_gf = go_fail_re.match(line)
            if m_gf:
                failed_tests.append(
                    {
                        "name": m_gf.group(1),
                        "reason": f"耗时 {m_gf.group(2)}" if m_gf.group(2) else "Go 单测失败",
                        "anchor": "",
                    }
                )
                continue
            m_nf = node_fail_re.match(line)
            if m_nf:
                test_name = m_nf.group(1).strip()
                if test_name.lower().rstrip(":") in ("failing tests", "failed tests"):
                    continue
                if any(ft["name"] == test_name for ft in failed_tests):
                    continue
                failed_tests.append({"name": test_name, "reason": "", "anchor": ""})
                continue
            if line.lstrip().startswith("E   "):
                clean_e = line.lstrip()[1:].strip()
                if clean_e and len(assertion_hints) < 4:
                    assertion_hints.append(clean_e[:140])
                continue
            m_fle = file_line_err_re.match(line)
            if m_fle:
                anc = _record_anchor(m_fle.group(1), int(m_fle.group(2)))
                msg_part = m_fle.group(3).strip()
                if failed_tests and (not failed_tests[-1]["anchor"] or ":" not in failed_tests[-1]["anchor"]):
                    failed_tests[-1]["anchor"] = anc["canonical"]
                    if msg_part and not failed_tests[-1]["reason"]:
                        failed_tests[-1]["reason"] = msg_part[:120]
                elif msg_part and len(assertion_hints) < 4:
                    assertion_hints.append(f"{anc['canonical']}: {msg_part[:110]}")

        if failed_tests:
            root_id = f"{prefix}_root"
            ops.append(
                {
                    "op": "upsert_node",
                    "id": root_id,
                    "kind": "issue",
                    "tag": "单测回归失败",
                    "dev_status": "open",
                    "label": f"测试回归失败：{len(failed_tests)} 个用例未通过",
                    "parent_id": clean_parent,
                    "note": (
                        "断言摘要：" + " | ".join(assertion_hints[:2])
                        if assertion_hints
                        else "失败用例：" + "、".join(t["name"] for t in failed_tests[:3])
                    ),
                }
            )
            for idx, ft in enumerate(failed_tests[:5]):
                tid = f"{prefix}_t{idx}"
                ops.append(
                    {
                        "op": "upsert_node",
                        "id": tid,
                        "kind": "con",
                        "tag": "失败用例",
                        "dev_status": "open",
                        "label": f"{ft['name']}" + (f" — {ft['reason'][:90]}" if ft["reason"] else ""),
                        "parent_id": root_id,
                        "note": (
                            f"定位源码 {ft['anchor']}"
                            + (f" · {assertion_hints[idx]}" if idx < len(assertion_hints) else "")
                        ).strip(" ·")
                        or (assertion_hints[0] if assertion_hints else "检查输入夹具与边界断言"),
                    }
                )
            ops.append(
                {
                    "op": "upsert_node",
                    "id": f"{prefix}_tfix",
                    "kind": "action",
                    "tag": "回归验证",
                    "dev_status": "open",
                    "label": f"修复 {failed_tests[0]['name']} 断言差异并重跑全套回归",
                    "parent_id": root_id,
                    "note": "关联锚点：" + ("，".join(a["canonical"] for a in anchors[:4]) or failed_tests[0]["name"]),
                }
            )
            keywords = _extract_diag_keywords(
                error_codes=error_codes,
                anchors=anchors,
                headline=" ".join(t["name"] + " " + t["reason"] for t in failed_tests[:2]),
            )
            return {
                "diagnostic_kind": "test_report",
                "summary_title": f"测试分诊：{len(failed_tests)} 个失败用例",
                "root_node_id": root_id,
                "ops": ops,
                "anchors": anchors,
                "keywords": keywords,
                "risk_count": len(failed_tests),
            }

    # 4. 检测 TypeScript / Rust / Go / GCC 编译器诊断行
    diag_items: list[dict[str, Any]] = []
    pending_rust_err: tuple[str, str] | None = None
    for line in lines:
        m_tsc = _TSC_DIAG_RE.match(line)
        if m_tsc:
            raw_p = m_tsc.group(1)
            line_no = int(m_tsc.group(2) or m_tsc.group(4))
            code = m_tsc.group(7).upper()
            msg = m_tsc.group(8).strip()
            error_codes.append(code)
            anc = _record_anchor(raw_p, line_no)
            diag_items.append({"anchor": anc, "code": code, "message": msg})
            continue
        m_rerr = _RUST_ERR_RE.match(line)
        if m_rerr:
            rcode = (m_rerr.group(1) or "RUSTC").upper()
            error_codes.append(rcode)
            pending_rust_err = (rcode, m_rerr.group(2).strip())
            continue
        m_rloc = _RUST_LOC_RE.match(line)
        if m_rloc and pending_rust_err is not None:
            anc = _record_anchor(m_rloc.group(1), int(m_rloc.group(2)))
            diag_items.append({"anchor": anc, "code": pending_rust_err[0], "message": pending_rust_err[1]})
            pending_rust_err = None
            continue
        m_col = _COLON_DIAG_RE.match(line)
        if m_col:
            anc = _record_anchor(m_col.group(1), int(m_col.group(2)))
            diag_items.append(
                {
                    "anchor": anc,
                    "code": (m_col.group(4) or "DIAG").upper(),
                    "message": m_col.group(5).strip(),
                }
            )

    if diag_items:
        by_file: dict[str, list[dict[str, Any]]] = {}
        for item in diag_items:
            by_file.setdefault(item["anchor"]["path"], []).append(item)
        root_id = f"{prefix}_root"
        codes_preview = " / ".join(dict.fromkeys(d["code"] for d in diag_items if d["code"]))[:40]
        ops.append(
            {
                "op": "upsert_node",
                "id": root_id,
                "kind": "issue",
                "tag": "编译/静态诊断",
                "dev_status": "open",
                "label": f"静态检查/编译报错：{len(diag_items)} 处问题（涉及 {len(by_file)} 个文件）",
                "parent_id": clean_parent,
                "note": (f"诊断码：{codes_preview} · " if codes_preview else "")
                + "涉及：" + "、".join(list(by_file.keys())[:4]),
            }
        )
        for f_idx, (fpath, f_diags) in enumerate(list(by_file.items())[:3]):
            base_name = f_diags[0]["anchor"]["basename"]
            f_id = f"{prefix}_cf{f_idx}"
            ops.append(
                {
                    "op": "upsert_node",
                    "id": f_id,
                    "kind": "fact",
                    "tag": "报错文件",
                    "dev_status": "located",
                    "label": f"{base_name}（{len(f_diags)} 处报错）",
                    "parent_id": root_id,
                    "note": "锚点汇总：" + "，".join(d["anchor"]["canonical"] for d in f_diags[:4]),
                }
            )
            for d_idx, d in enumerate(f_diags[:3]):
                ops.append(
                    {
                        "op": "upsert_node",
                        "id": f"{f_id}_d{d_idx}",
                        "kind": "con",
                        "tag": d["code"][:10] or "报错项",
                        "dev_status": "open",
                        "label": f"[{d['code']}] {d['message'][:130]}",
                        "parent_id": f_id,
                        "note": f"定位源码 {d['anchor']['canonical']}",
                    }
                )
        keywords = _extract_diag_keywords(
            error_codes=error_codes,
            anchors=anchors,
            headline=" ".join(d["message"] for d in diag_items[:2]),
        )
        return {
            "diagnostic_kind": "compiler_diag",
            "summary_title": f"编译诊断：{len(diag_items)} 处报错",
            "root_node_id": root_id,
            "ops": ops,
            "anchors": anchors,
            "keywords": keywords,
            "risk_count": 0,
        }

    # 4.6 检测开发者调用脉络 / 执行逻辑草图（A -> B -> C / => / →）
    arrow_split_re = re.compile(r"\s*(?:->|=>|→|⟶)\s*")
    merged_flow_text = re.sub(r"\n\s*(?:->|=>|→|⟶)\s*", " -> ", text)
    flow_segments: list[str] = []
    for raw_ln in merged_flow_text.split("\n"):
        ln = raw_ln.strip()
        if not ln:
            continue
        parts = [p.strip() for p in arrow_split_re.split(ln) if p.strip()]
        if len(parts) >= 3:
            flow_segments.extend(parts)
    if len(flow_segments) >= 3:
        inline_anc_re = re.compile(
            r"([A-Za-z0-9_./-]+\.(?:py|ts|tsx|js|jsx|go|rs|java|sql|json|yaml|yml|md)):(\d+)(?:-(\d+))?"
        )
        bracket_directive_re = re.compile(
            r"^(.*?)\[\s*(卡点|阻塞|blocker|踩坑|风险|注意|pitfall|已验证|结论|verified)\s*[:：]\s*([^\]]+?)\s*\](.*)$",
            re.IGNORECASE,
        )
        prefix_directive_re = re.compile(
            r"^\s*(卡点|阻塞|blocker|踩坑|风险|注意|pitfall|已验证|结论|verified)\s*[:：]\s*(.+?)\s*$",
            re.IGNORECASE,
        )

        def _classify_flow_directive(raw_seg: str) -> tuple[str | None, str]:
            kw = ""
            core = ""
            outer = ""
            m_br = bracket_directive_re.match(raw_seg)
            if m_br:
                kw = m_br.group(2).lower()
                core = m_br.group(3).strip()
                outer = " ".join(
                    p for p in (m_br.group(1).strip(), m_br.group(4).strip()) if p
                ).strip(" -·,，")
            else:
                m_pr = prefix_directive_re.match(raw_seg)
                if m_pr:
                    kw = m_pr.group(1).lower()
                    core = m_pr.group(2).strip().rstrip("]").strip()
            if not kw:
                return None, raw_seg
            label_val = f"{core}（{outer}）" if (outer and outer not in core) else core
            if kw in ("卡点", "阻塞", "blocker"):
                return "blocker", label_val
            if kw in ("踩坑", "风险", "注意", "pitfall"):
                return "pitfall", label_val
            return "verified", label_val

        root_id = f"{prefix}_root"
        first_seg = flow_segments[0]
        for m_a in inline_anc_re.finditer(text):
            _record_anchor(
                m_a.group(1),
                int(m_a.group(2)),
                int(m_a.group(3)) if m_a.group(3) else None,
            )

        risk_cnt = 0
        ops.append(
            {
                "op": "upsert_node",
                "id": root_id,
                "kind": "issue",
                "tag": "开发脉络",
                "dev_status": "located",
                "label": f"执行脉络入口：{first_seg[:140]}",
                "parent_id": clean_parent,
                "note": f"共梳理 {len(flow_segments)} 个调用/约束环节"
                + (f" · 首处锚点 {anchors[0]['canonical']}" if anchors else ""),
            }
        )
        prev_chain_id = root_id
        for s_idx, seg in enumerate(flow_segments[1:9], start=1):
            sid = f"{prefix}_s{s_idx}"
            seg_anchors = [
                f"{m.group(1)}:{m.group(2)}" + (f"-{m.group(3)}" if m.group(3) else "")
                for m in inline_anc_re.finditer(seg)
            ]
            d_kind, d_label = _classify_flow_directive(seg)
            if d_kind == "pitfall":
                risk_cnt += 1
                ops.append(
                    {
                        "op": "upsert_node",
                        "id": sid,
                        "kind": "con",
                        "tag": "踩坑护栏",
                        "dev_status": "pitfall",
                        "label": d_label[:160],
                        "parent_id": prev_chain_id,
                        "note": (
                            f"源码护栏 {seg_anchors[0]}" if seg_anchors else "修改此链路时严禁触发该边界陷阱"
                        ),
                    }
                )
                # 踩坑护栏挂在当前环节旁，不打断主调用链父指针
                continue
            if d_kind == "blocker":
                ops.append(
                    {
                        "op": "upsert_node",
                        "id": sid,
                        "kind": "issue",
                        "tag": "链路卡点",
                        "dev_status": "open",
                        "label": d_label[:160],
                        "parent_id": prev_chain_id,
                        "note": f"待解卡点位置：{seg_anchors[0]}" if seg_anchors else "需优先核实此环节假设与瓶颈",
                    }
                )
                prev_chain_id = sid
                continue
            if d_kind == "verified":
                ops.append(
                    {
                        "op": "upsert_node",
                        "id": sid,
                        "kind": "conclusion",
                        "tag": "已验环节",
                        "dev_status": "verified",
                        "label": d_label[:160],
                        "parent_id": prev_chain_id,
                        "note": f"已验证锚点：{seg_anchors[0]}" if seg_anchors else "已通过实测核验",
                    }
                )
                prev_chain_id = sid
                continue
            ops.append(
                {
                    "op": "upsert_node",
                    "id": sid,
                    "kind": "fact",
                    "tag": f"第 {s_idx + 1} 跳",
                    "dev_status": "located",
                    "label": seg[:160],
                    "parent_id": prev_chain_id,
                    "note": f"调用锚点：{', '.join(seg_anchors)}" if seg_anchors else f"承接上一跳调用步骤 #{s_idx}",
                }
            )
            prev_chain_id = sid

        keywords = _extract_diag_keywords(
            error_codes=error_codes,
            anchors=anchors,
            headline=" ".join(flow_segments[:3]),
        )
        return {
            "diagnostic_kind": "call_flow",
            "summary_title": f"开发脉络：{len(flow_segments)} 步调用链",
            "root_node_id": root_id,
            "ops": ops,
            "anchors": anchors,
            "keywords": keywords,
            "risk_count": risk_cnt,
        }

    # 5. 通用日志精炼拆解（剥离时间戳/沙箱包装，绝不把大段原始日志重复贴成多张卡）
    cleaned_lines = _strip_diagnostic_boilerplate_lines(lines)
    for m_any in re.finditer(
        r"([A-Za-z0-9_./-]+\.(?:py|ts|tsx|js|jsx|go|rs|java|sql|json|yaml|yml|md)):(\d+)",
        "\n".join(cleaned_lines) if cleaned_lines else text,
    ):
        _record_anchor(m_any.group(1), int(m_any.group(2)))

    signal_lines = [ln for ln in cleaned_lines if _GENERIC_ERROR_SIGNAL_RE.search(ln)]
    if signal_lines:
        headline = signal_lines[0][:120]
    elif cleaned_lines:
        headline = cleaned_lines[0][:120]
    else:
        headline = "命令执行异常（无有效错误正文，疑似环境或沙箱受限）"

    detail_points: list[str] = []
    if anchors:
        detail_points.append("• 关联源码：" + "，".join(a["canonical"] for a in anchors[:4]))
    extra_signal = next((ln for ln in (signal_lines[1:] or cleaned_lines) if ln[:80] != headline[:80]), "")
    if extra_signal:
        detail_points.append(f"• 补充线索：{extra_signal[:120]}")

    root_id = f"{prefix}_root"
    root_op: dict[str, Any] = {
        "op": "upsert_node",
        "id": root_id,
        "kind": "issue",
        "tag": "异常判断",
        "dev_status": "open",
        "label": headline,
        "parent_id": clean_parent,
    }
    if detail_points:
        root_op["note"] = "\n".join(detail_points)[:260]
    ops.append(root_op)
    keywords = _extract_diag_keywords(error_codes=error_codes, anchors=anchors, headline=headline)
    return {
        "diagnostic_kind": "generic_log",
        "summary_title": f"异常判断：{headline[:56]}",
        "root_node_id": root_id,
        "ops": ops,
        "anchors": anchors,
        "keywords": keywords,
        "risk_count": 0,
    }


def build_pitfall_recall_ops(
    *,
    root_node_id: str,
    hits: list[dict[str, Any]],
    existing_node_ids: set[str],
    max_items: int = 3,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """将召回的历史踩坑/已验证卡片或旁路收件箱经验封装为只读 stage='candidate' 虚线候选卡片。"""
    ops: list[dict[str, Any]] = []
    accepted_hits: list[dict[str, Any]] = []
    for hit in hits[: max(0, max_items)]:
        seed = f"{root_node_id}:{hit.get('source_kind')}:{hit.get('board_id') or hit.get('doc_id')}:{hit.get('label')}"
        cand_id = f"pit_{hashlib.sha1(seed.encode('utf-8')).hexdigest()[:8]}"
        if cand_id in existing_node_ids:
            continue
        existing_node_ids.add(cand_id)
        is_pitfall = hit.get("dev_status") == "pitfall"
        src_title = str(hit.get("board_title") or "历史知识库")
        kws = "、".join(hit.get("matched_keywords") or [])
        raw_note = str(hit.get("note") or "").strip()
        note_prefix = f"召回自《{src_title}》" + (f"（命中：{kws}）" if kws else "")
        full_note = f"{note_prefix}：{raw_note}" if raw_note else note_prefix
        node_op: dict[str, Any] = {
            "op": "upsert_node",
            "id": cand_id,
            "kind": "con" if is_pitfall else "conclusion",
            "tag": "历史踩坑" if is_pitfall else "历史经验",
            "dev_status": "pitfall" if is_pitfall else "verified",
            "label": str(hit.get("label") or "历史踩坑提示")[:180],
            "parent_id": root_node_id,
            "origin": "reference",
            "stage": "candidate",
            "note": full_note[:600],
        }
        if hit.get("doc_id"):
            node_op["ref_doc_ids"] = [str(hit["doc_id"])]
        ops.append(node_op)
        accepted_hits.append({**hit, "candidate_node_id": cand_id})
    return ops, accepted_hits


def project_agent_board_view_connected(
    graph: dict[str, Any],
    view: str,
) -> tuple[dict[str, Any], str | None, list[dict[str, Any]] | None]:
    """统一投影思考画板视图：open_blockers 视图自动保留所有未闭环卡点的祖先节点与连通树边。"""
    nodes = list(graph.get("nodes") or [])
    edges = list(graph.get("edges") or [])
    if view == "full":
        return graph, None, None

    by_id = {str(n.get("id")): n for n in nodes if isinstance(n, dict) and n.get("id")}
    children_map: dict[str | None, list[dict[str, Any]]] = {}
    for n in nodes:
        if not isinstance(n, dict) or not n.get("id"):
            continue
        pid = str(n["parent_id"]) if n.get("parent_id") and str(n["parent_id"]) in by_id else None
        children_map.setdefault(pid, []).append(n)

    if view == "outline":
        lines: list[str] = []
        visited: set[str] = set()

        def _walk(parent_key: str | None, depth: int) -> None:
            for child in children_map.get(parent_key, ()):
                cid = str(child["id"])
                if cid in visited:
                    continue
                visited.add(cid)
                ds = f" ({child['dev_status']})" if child.get("dev_status") else ""
                tag = str(child.get("tag") or child.get("kind") or "fact")
                note_part = f" — {str(child['note']).replace(chr(10), ' ')[:120]}" if child.get("note") else ""
                latex_part = f" `$${child['latex']}$$`" if child.get("latex") else ""
                lines.append(f"{'  ' * depth}- [{tag}{ds}] `{cid}` {child.get('label') or ''}{latex_part}{note_part}")
                _walk(cid, depth + 1)

        _walk(None, 0)
        slim_nodes = [
            {
                k: n[k]
                for k in ("id", "kind", "tag", "icon", "label", "parent_id", "stage", "dev_status", "note", "latex")
                if k in n and n[k] is not None
            }
            for n in nodes
            if isinstance(n, dict) and n.get("id")
        ]
        return {"nodes": slim_nodes, "edges": edges}, "\n".join(lines), None

    # view == "open_blockers"
    blockers: list[dict[str, Any]] = []
    included_ids: set[str] = set()
    for n in nodes:
        if not isinstance(n, dict) or not n.get("id"):
            continue
        nid = str(n["id"])
        ds = n.get("dev_status")
        kind = str(n.get("kind") or "")
        kids = children_map.get(nid, [])
        has_verified_resolution = any(
            k.get("dev_status") in ("located", "verified") or k.get("kind") == "conclusion"
            for k in kids
        )
        is_open_blocker = (
            ds in ("open", "investigating", "pitfall")
            or (ds is None and kind in ("ghost_question", "issue", "con") and not has_verified_resolution)
        )
        if not is_open_blocker:
            continue
        included_ids.add(nid)
        chain: list[str] = []
        cur: str | None = str(n["parent_id"]) if n.get("parent_id") else None
        seen_anc: set[str] = {nid}
        while cur and cur not in seen_anc and cur in by_id:
            seen_anc.add(cur)
            included_ids.add(cur)
            chain.append(str(by_id[cur].get("label") or cur))
            nxt = by_id[cur].get("parent_id")
            cur = str(nxt) if nxt else None
        chain.reverse()
        blockers.append(
            {
                "id": nid,
                "kind": kind,
                "tag": n.get("tag"),
                "dev_status": ds or "open",
                "label": n.get("label"),
                "note": n.get("note"),
                "ancestor_path": chain,
            }
        )

    slim_keys = ("id", "kind", "tag", "icon", "label", "parent_id", "stage", "dev_status", "note", "latex")
    blocker_ids = {b["id"] for b in blockers}
    filtered_nodes: list[dict[str, Any]] = []
    for n in nodes:
        if not isinstance(n, dict) or n.get("id") not in included_ids:
            continue
        nid = str(n["id"])
        if nid in blocker_ids:
            filtered_nodes.append(n)
        else:
            filtered_nodes.append({k: n[k] for k in slim_keys if k in n and n[k] is not None})
    filtered_edges = [
        e for e in edges if e.get("from") in included_ids and e.get("to") in included_ids
    ]
    return {"nodes": filtered_nodes, "edges": filtered_edges}, None, blockers
