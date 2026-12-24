"""思考画板导入与导出纯转换内核（零外部依赖，仅使用 Python 3.10+ 标准库）。

同时服务于 FastAPI 服务端（``server/plugins/thinking.py``、``agent_api.py``）与
外部 MCP 插件独立模式（``tools/pensieve_agent.py``）。

工程不变量：
1. 所有外部结构化文件导入的语义卡片强制 ``origin="node_input"``、``stage="committed"``，
   确保前端 ``prune.ts`` 在正文编辑时不会误删导入子树。
2. ``.xmind`` 解压严格限制压缩大小、解压总字节与条目数量（防 ZIP 炸弹）；
   ``.opml`` 显式拒绝 ``<!DOCTYPE`` / ``<!ENTITY``（防 XXE）。
3. 导出默认排除未采纳 ``candidate`` 与 ``ghost_question`` 盲点卡。
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import io
import json
import math
import re
from typing import Any, Literal
import uuid
import xml.etree.ElementTree as ET
import zipfile

ImportFormat = Literal["json", "md", "xmind", "canvas", "opml"]
ExportFormat = Literal["json", "md", "xmind", "canvas", "opml", "mermaid", "svg"]
CardKind = Literal[
    "issue", "conclusion", "formula", "fact", "action", "option", "pro", "con", "ghost_question", "source"
]

VALID_CARD_KINDS: frozenset[str] = frozenset(
    {"issue", "conclusion", "formula", "fact", "action", "option", "pro", "con", "ghost_question", "source"}
)
VALID_ORIGINS: frozenset[str] = frozenset({"body", "node_input", "reference", "ai_diverged"})
VALID_STAGES: frozenset[str] = frozenset({"committed", "candidate"})
VALID_IMPORT_FORMATS: frozenset[str] = frozenset({"json", "md", "xmind", "canvas", "opml"})
VALID_EXPORT_FORMATS: frozenset[str] = frozenset({"json", "md", "xmind", "canvas", "opml", "mermaid", "svg"})

# ZIP / 载荷安全上限（防 ZIP 炸弹与内存耗尽）
MAX_ARCHIVE_BYTES = 16 * 1024 * 1024
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 32 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 64
MAX_IMPORT_NODES = 1200
MAX_NODE_ID_CHARS = 64
MAX_LABEL_CHARS = 240
MAX_NOTE_CHARS = 8000
MAX_AI_REVIEW_CHARS = 2000
MAX_LATEX_CHARS = 600
MAX_EDGE_ID_CHARS = 80
MAX_EDGE_RELATION_CHARS = 40
MAX_EVIDENCE_ID_CHARS = 128
MAX_BODY_CHARS = 50_000

NATIVE_SCHEMA_VERSION = 1

KIND_TAG_BY_KIND: dict[str, str] = {
    "issue": "议题",
    "conclusion": "结论",
    "formula": "公式",
    "fact": "事实",
    "action": "行动",
    "option": "方案",
    "pro": "支撑",
    "con": "顾虑",
    "ghost_question": "盲点",
    "source": "文献",
}

KIND_EMOJI_BY_KIND: dict[str, str] = {
    "issue": "🎯",
    "conclusion": "💡",
    "formula": "∑",
    "fact": "📌",
    "action": "✅",
    "option": "🔀",
    "pro": "👍",
    "con": "⚠️",
    "ghost_question": "💭",
    "source": "📚",
}

CANVAS_COLOR_BY_KIND: dict[str, str] = {
    "issue": "5",       # cyan/blue
    "conclusion": "4",  # green
    "formula": "5",     # teal/cyan
    "fact": "",         # default neutral
    "action": "6",      # purple
    "option": "3",      # yellow
    "pro": "4",         # green
    "con": "1",         # red
    "ghost_question": "2",  # orange
    "source": "5",      # cyan
}

_KIND_FROM_LABEL_PREFIX: list[tuple[re.Pattern[str], CardKind]] = [
    (re.compile(r"^(?:🎯\s*)?\[\s*(?:议题|issue|问题|主题)\s*\]\s*", re.IGNORECASE), "issue"),
    (re.compile(r"^(?:💡\s*)?\[\s*(?:结论|conclusion|判断|主张)\s*\]\s*", re.IGNORECASE), "conclusion"),
    (re.compile(r"^(?:∑\s*)?\[\s*(?:公式|formula|数学公式|方程)\s*\]\s*", re.IGNORECASE), "formula"),
    (re.compile(r"^(?:📌\s*)?\[\s*(?:事实|fact|约束|背景)\s*\]\s*", re.IGNORECASE), "fact"),
    (re.compile(r"^(?:✅\s*|☑️\s*)?\[\s*(?:行动|action|待办|todo)\s*\]\s*", re.IGNORECASE), "action"),
    (re.compile(r"^(?:🔀\s*)?\[\s*(?:方案|option|备选)\s*\]\s*", re.IGNORECASE), "option"),
    (re.compile(r"^(?:👍\s*)?\[\s*(?:支撑|利|优势|pro)\s*\]\s*", re.IGNORECASE), "pro"),
    (re.compile(r"^(?:⚠️?\s*)?\[\s*(?:顾虑|弊|风险|con)\s*\]\s*", re.IGNORECASE), "con"),
    (re.compile(r"^(?:💭\s*)?\[\s*(?:盲点|追问|ghost_question|待思考)\s*\]\s*", re.IGNORECASE), "ghost_question"),
    (re.compile(r"^(?:📚\s*)?\[\s*(?:文献|source|参考)\s*\]\s*", re.IGNORECASE), "source"),
    (re.compile(r"^🎯\s+"), "issue"),
    (re.compile(r"^💡\s+"), "conclusion"),
    (re.compile(r"^∑\s+"), "formula"),
    (re.compile(r"^📌\s+"), "fact"),
    (re.compile(r"^(?:✅|☑|☐)\s*"), "action"),
    (re.compile(r"^🔀\s+"), "option"),
    (re.compile(r"^👍\s+"), "pro"),
    (re.compile(r"^⚠️?\s+"), "con"),
    (re.compile(r"^💭\s+"), "ghost_question"),
    (re.compile(r"^📚\s+"), "source"),
]

_TAG_TO_KIND: dict[str, CardKind] = {
    "issue": "issue", "议题": "issue", "问题": "issue", "主题": "issue",
    "conclusion": "conclusion", "结论": "conclusion", "判断": "conclusion",
    "formula": "formula", "公式": "formula", "数学公式": "formula", "方程": "formula",
    "fact": "fact", "事实": "fact", "约束": "fact",
    "action": "action", "行动": "action", "待办": "action", "todo": "action",
    "option": "option", "方案": "option", "备选": "option",
    "pro": "pro", "支撑": "pro", "利": "pro", "优势": "pro",
    "con": "con", "顾虑": "con", "弊": "con", "风险": "con",
    "ghost_question": "ghost_question", "盲点": "ghost_question",
    "source": "source", "文献": "source", "参考": "source",
}

EXPORT_MIME_TYPES: dict[str, tuple[str, str]] = {
    "json": ("application/json; charset=utf-8", ".pensieve-board.json"),
    "md": ("text/markdown; charset=utf-8", ".md"),
    "xmind": ("application/vnd.xmind.workbook", ".xmind"),
    "canvas": ("application/json; charset=utf-8", ".canvas"),
    "opml": ("text/xml; charset=utf-8", ".opml"),
    "mermaid": ("text/plain; charset=utf-8", ".mmd"),
    "svg": ("image/svg+xml; charset=utf-8", ".svg"),
}

SVG_CARD_WIDTH = 260
SVG_CARD_HEIGHT = 92

SVG_KIND_COLORS: dict[str, tuple[str, str, str]] = {
    "issue": ("#4f46e5", "#eef2ff", "#1e1b4b"),
    "conclusion": ("#059669", "#ecfdf5", "#064e3b"),
    "formula": ("#0f766e", "#f0fdfa", "#134e4a"),
    "fact": ("#64748b", "#f8fafc", "#1e293b"),
    "action": ("#7c3aed", "#f5f3ff", "#2e1065"),
    "option": ("#0891b2", "#ecfeff", "#164e63"),
    "pro": ("#16a34a", "#f0fdf4", "#14532d"),
    "con": ("#d97706", "#fffbeb", "#451a03"),
    "source": ("#0284c7", "#f0f9ff", "#0c4a6e"),
    "ghost_question": ("#94a3b8", "#f8fafc", "#1e293b"),
}


class ThinkingIOError(ValueError):
    """导入/导出格式非法或超过安全边界。"""


@dataclass
class ImportedBoard:
    title: str
    body: str
    graph: dict[str, Any]
    source_format: ImportFormat
    mood: str | None = None
    energy: str | None = None
    suggest_ai_extract: bool = False
    warnings: list[str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "body": self.body,
            "graph": self.graph,
            "source_format": self.source_format,
            "mood": self.mood,
            "energy": self.energy,
            "suggest_ai_extract": self.suggest_ai_extract,
            "warnings": list(self.warnings or []),
        }


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _truncate(text: str, limit: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _strip_ext(filename: str) -> str:
    name = (filename or "").strip()
    if not name:
        return "导入思考画板"
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    if name.lower().endswith(".pensieve-board.json"):
        base = name[: -len(".pensieve-board.json")]
    elif "." in name:
        base = name.rsplit(".", 1)[0]
    else:
        base = name
    return _truncate(base or "导入思考画板", 120)


def sanitize_export_filename(title: str, fmt: ExportFormat) -> str:
    _, ext = EXPORT_MIME_TYPES[fmt]
    clean = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", (title or "思考画板").strip())
    clean = re.sub(r"\s+", " ", clean).strip(" .")
    if not clean:
        clean = "pensieve-board"
    if len(clean) > 64:
        clean = clean[:64].rstrip(" .")
    return f"{clean}{ext}"


def detect_import_format(filename: str | None, content_text: str | None = None) -> ImportFormat:
    lower = (filename or "").strip().lower()
    if lower.endswith(".pensieve-board.json") or lower.endswith(".json"):
        return "json"
    if lower.endswith(".xmind"):
        return "xmind"
    if lower.endswith(".canvas"):
        return "canvas"
    if lower.endswith(".opml") or lower.endswith(".xml"):
        return "opml"
    if lower.endswith(".md") or lower.endswith(".markdown") or lower.endswith(".txt"):
        return "md"

    sample = (content_text or "").lstrip()
    if sample.startswith("{") or sample.startswith("["):
        try:
            parsed = json.loads(sample)
            if isinstance(parsed, dict) and ("nodes" in parsed and "edges" in parsed):
                # 区分 Obsidian Canvas 与 Pensieve 原生包
                if parsed.get("schema_version") or "graph" in parsed:
                    return "json"
                raw_nodes = parsed.get("nodes")
                if isinstance(raw_nodes, list) and raw_nodes and isinstance(raw_nodes[0], dict):
                    if "fromNode" in (parsed["edges"][0] if parsed.get("edges") else {}):
                        return "canvas"
                    if "text" in raw_nodes[0] and "x" in raw_nodes[0]:
                        return "canvas"
        except ValueError:
            pass
        return "json"
    if sample.startswith("<?xml") or "<opml" in sample[:400].lower():
        return "opml"
    return "md"


def _parse_kind_from_text(raw: str, *, default: CardKind) -> tuple[CardKind, str]:
    text = raw.strip()
    if not text:
        return default, ""

    # Markdown checkbox: - [ ] / - [x]
    checkbox_match = re.match(r"^\[(?: |x|X)\]\s+(.*)$", text)
    if checkbox_match:
        return "action", checkbox_match.group(1).strip()

    for pattern, kind in _KIND_FROM_LABEL_PREFIX:
        if pattern.match(text):
            stripped = pattern.sub("", text, count=1).strip()
            return kind, stripped or text

    return default, text


def _kind_from_labels(labels: list[str] | None, *, default: CardKind) -> CardKind:
    if not labels:
        return default
    for raw in labels:
        key = str(raw).strip().lower()
        if key in _TAG_TO_KIND:
            return _TAG_TO_KIND[key]
    return default


def _clean_latex(raw: str | None) -> str:
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    for _ in range(2):
        if len(text) >= 4 and text.startswith("$$") and text.endswith("$$"):
            text = text[2:-2].strip()
        elif len(text) >= 4 and text.startswith("\\[") and text.endswith("\\]"):
            text = text[2:-2].strip()
        elif len(text) >= 2 and text.startswith("$") and text.endswith("$") and "\n" not in text:
            text = text[1:-1].strip()
        else:
            break
    return text[:MAX_LATEX_CHARS]


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _make_node(
    node_id: str,
    kind: CardKind,
    label: str,
    parent_id: str | None,
    *,
    note: str | None = None,
    ai_review: str | None = None,
    latex: str | None = None,
    pinned: bool = False,
    x: float | None = None,
    y: float | None = None,
    origin: str = "node_input",
    stage: str = "committed",
) -> dict[str, Any]:
    node: dict[str, Any] = {
        "id": node_id[:MAX_NODE_ID_CHARS],
        "kind": kind if kind in VALID_CARD_KINDS else "fact",
        "label": _truncate(label or "未命名节点", MAX_LABEL_CHARS),
        "parent_id": parent_id[:MAX_NODE_ID_CHARS] if parent_id else None,
        "origin": origin if origin in VALID_ORIGINS else "node_input",
        "stage": stage if stage in VALID_STAGES else "committed",
    }
    if note and note.strip():
        node["note"] = note.strip()[:MAX_NOTE_CHARS]
    if ai_review and ai_review.strip():
        node["ai_review"] = ai_review.strip()[:MAX_AI_REVIEW_CHARS]
    cleaned_latex = _clean_latex(latex)
    if cleaned_latex:
        node["latex"] = cleaned_latex
    if pinned:
        node["pinned"] = True
    if x is not None and y is not None and _is_finite_number(x) and _is_finite_number(y):
        node["x"] = round(float(x), 2)
        node["y"] = round(float(y), 2)
    return node


def _make_edge(
    from_id: str,
    to_id: str,
    relation: str = "衍生",
    *,
    edge_kind: str = "tree",
    edge_id: str | None = None,
) -> dict[str, Any]:
    eid = edge_id or f"e_{from_id}_{to_id}_{uuid.uuid4().hex[:4]}"
    return {
        "id": eid[:MAX_EDGE_ID_CHARS],
        "from": from_id[:MAX_NODE_ID_CHARS],
        "to": to_id[:MAX_NODE_ID_CHARS],
        "relation": (relation or "衍生")[:MAX_EDGE_RELATION_CHARS],
        "edge_kind": edge_kind if edge_kind in ("tree", "reference_link") else "tree",
    }


def _dedupe_node_id(raw_id: str | None, seen: set[str], fallback_prefix: str = "n") -> str:
    candidate = re.sub(r"[^a-zA-Z0-9_-]", "_", (raw_id or "").strip())[:56]
    if not candidate:
        candidate = f"{fallback_prefix}_{len(seen) + 1}"
    if candidate not in seen:
        seen.add(candidate)
        return candidate
    idx = 2
    while f"{candidate}_{idx}" in seen:
        idx += 1
    unique = f"{candidate}_{idx}"[:64]
    seen.add(unique)
    return unique


def _enforce_single_tree_parent(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> dict[str, Any]:
    """保证主图谱满足单父无环树，跨分支多余边降级为 reference_link。"""
    node_map = {n["id"]: n for n in nodes}
    # 清理悬空 parent_id 与自环
    for node in nodes:
        pid = node.get("parent_id")
        if not pid or pid == node["id"] or pid not in node_map:
            node["parent_id"] = None

    # 破环
    for node in nodes:
        visited: set[str] = {node["id"]}
        cur = node.get("parent_id")
        while cur:
            if cur in visited:
                node["parent_id"] = None
                break
            visited.add(cur)
            cur = node_map[cur].get("parent_id")

    seen_edge_pairs: set[tuple[str, str, str]] = set()
    clean_edges: list[dict[str, Any]] = []
    # 确保每个有 parent_id 的节点都有对应 tree 边
    parent_pairs: set[tuple[str, str]] = set()
    for node in nodes:
        pid = node.get("parent_id")
        if pid:
            parent_pairs.add((pid, node["id"]))

    for edge in edges:
        src = edge.get("from")
        dst = edge.get("to")
        if not src or not dst or src == dst or src not in node_map or dst not in node_map:
            continue
        kind = edge.get("edge_kind") or "tree"
        if kind == "tree" and (src, dst) not in parent_pairs:
            kind = "reference_link"
        key = (str(src), str(dst), str(kind))
        if key in seen_edge_pairs:
            continue
        seen_edge_pairs.add(key)
        clean_edges.append(
            _make_edge(
                str(src),
                str(dst),
                str(edge.get("relation") or ("关联引用" if kind == "reference_link" else "展开")),
                edge_kind=str(kind),
                edge_id=str(edge.get("id") or "") or None,
            )
        )

    for src, dst in parent_pairs:
        key = (src, dst, "tree")
        if key not in seen_edge_pairs:
            seen_edge_pairs.add(key)
            clean_edges.append(_make_edge(src, dst, "展开", edge_kind="tree"))

    return {"nodes": nodes[:MAX_IMPORT_NODES], "edges": clean_edges}


def is_non_tree_report(text: str) -> bool:
    """启发式判断 Markdown 是否更像非树状技术/排查报告，提示用户可选 AI 提炼建图。"""
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) < 12:
        return False
    table_lines = sum(1 for line in lines if line.lstrip().startswith("|"))
    code_fences = sum(1 for line in lines if line.lstrip().startswith("```"))
    bullet_lines = sum(1 for line in lines if re.match(r"^\s*(?:[-*+]|\d+\.)\s+", line))
    headings = [len(m.group(1)) for line in lines if (m := re.match(r"^(#{1,6})\s+", line))]
    max_depth = len(set(headings))
    if (table_lines >= 4 or code_fences >= 2) and bullet_lines < len(lines) * 0.35 and max_depth <= 2:
        return True
    if len(text) > 1200 and not headings and bullet_lines < 3:
        return True
    return False


# ———————————————————— 导入解析器 ————————————————————


def import_native_json(raw_text: str, *, fallback_title: str = "导入思考画板") -> ImportedBoard:
    try:
        payload = json.loads(raw_text)
    except ValueError as exc:
        raise ThinkingIOError(f"JSON 解析失败：{exc}") from exc

    if not isinstance(payload, dict):
        raise ThinkingIOError("原生画板 JSON 顶层必须是对象")

    # 兼容直接传 {"graph": {...}} 或裸 {"nodes": [...], "edges": [...]}
    graph_raw = payload.get("graph") if isinstance(payload.get("graph"), dict) else payload
    raw_nodes = graph_raw.get("nodes")
    raw_edges = graph_raw.get("edges") or []
    if not isinstance(raw_nodes, list):
        raise ThinkingIOError("JSON 缺少 nodes 数组")

    title = _truncate(str(payload.get("title") or fallback_title), 120) or fallback_title
    body = str(payload.get("body") or "")[:MAX_BODY_CHARS]
    mood = str(payload["mood"]).strip()[:40] if payload.get("mood") else None
    energy = str(payload["energy"]).strip()[:40] if payload.get("energy") else None

    seen: set[str] = set()
    id_map: dict[str, str] = {}
    staged: list[tuple[dict[str, Any], str | None]] = []
    for item in raw_nodes[:MAX_IMPORT_NODES]:
        if not isinstance(item, dict):
            continue
        orig_id = str(item.get("id") or "")
        new_id = _dedupe_node_id(orig_id, seen, "n")
        if orig_id:
            id_map[orig_id] = new_id
        kind_raw = str(item.get("kind") or "fact")
        kind: CardKind = kind_raw if kind_raw in VALID_CARD_KINDS else "fact"  # type: ignore[assignment]
        label = str(item.get("label") or "")
        # 原生包导入保留原 origin，但若是 body 且没有正文支持则降为 node_input 防剪枝误杀
        raw_origin = str(item.get("origin") or "node_input")
        if raw_origin == "body" and not body.strip():
            raw_origin = "node_input"
        raw_stage = str(item.get("stage") or "committed")
        node = _make_node(
            new_id,
            kind,
            label,
            None,
            note=str(item.get("note") or "") or None,
            ai_review=str(item.get("ai_review") or "") or None,
            latex=str(item.get("latex") or "") or None,
            pinned=bool(item.get("pinned")),
            x=float(item["x"]) if _is_finite_number(item.get("x")) else None,
            y=float(item["y"]) if _is_finite_number(item.get("y")) else None,
            origin=raw_origin,
            stage=raw_stage,
        )
        if isinstance(item.get("evidence"), dict):
            ev = item["evidence"]
            if (
                type(ev.get("start")) is int
                and type(ev.get("end")) is int
                and isinstance(ev.get("quote"), str)
                and ev["start"] >= 0
                and ev["end"] > ev["start"]
                and ev["quote"]
            ):
                clean_ev: dict[str, Any] = {
                    "start": ev["start"],
                    "end": ev["end"],
                    "quote": ev["quote"],
                }
                if ev.get("source_type") in ("diary_body", "node_note", "inbox_doc"):
                    clean_ev["source_type"] = ev["source_type"]
                if isinstance(ev.get("source_id"), str) and ev["source_id"].strip():
                    clean_ev["source_id"] = ev["source_id"].strip()[:MAX_EVIDENCE_ID_CHARS]
                if isinstance(ev.get("chunk_id"), str) and ev["chunk_id"].strip():
                    clean_ev["chunk_id"] = ev["chunk_id"].strip()[:MAX_EVIDENCE_ID_CHARS]
                node["evidence"] = clean_ev
        if isinstance(item.get("insert_skeleton"), str) and item["insert_skeleton"].strip():
            node["insert_skeleton"] = item["insert_skeleton"].strip()
        if isinstance(item.get("collapsed"), bool):
            node["collapsed"] = item["collapsed"]
        staged.append((node, str(item["parent_id"]) if item.get("parent_id") else None))

    nodes: list[dict[str, Any]] = []
    for node, orig_parent in staged:
        if orig_parent and orig_parent in id_map:
            node["parent_id"] = id_map[orig_parent]
        nodes.append(node)

    edges: list[dict[str, Any]] = []
    if isinstance(raw_edges, list):
        for e in raw_edges:
            if not isinstance(e, dict):
                continue
            src = id_map.get(str(e.get("from") or ""))
            dst = id_map.get(str(e.get("to") or ""))
            if src and dst:
                edges.append(
                    _make_edge(
                        src,
                        dst,
                        str(e.get("relation") or "展开"),
                        edge_kind=str(e.get("edge_kind") or "tree"),
                    )
                )

    return ImportedBoard(
        title=title,
        body=body,
        graph=_enforce_single_tree_parent(nodes, edges),
        source_format="json",
        mood=mood,
        energy=energy,
    )


def import_markdown(raw_text: str, *, fallback_title: str = "导入 Markdown 画板") -> ImportedBoard:
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    # 栈保存 (depth, node_id)；heading 深度用 1..6，列表深度用 100 + indent_level
    stack: list[tuple[int, str]] = []
    last_node: dict[str, Any] | None = None
    in_code_block = False
    code_buffer: list[str] = []
    in_math_block = False
    math_buffer: list[str] = []
    inferred_title: str | None = None

    for raw_line in lines:
        stripped = raw_line.strip()
        if not in_math_block and stripped.startswith("```"):
            if in_code_block:
                if last_node is not None and code_buffer:
                    block = "\n".join(code_buffer).strip()
                    existing_note = last_node.get("note") or ""
                    last_node["note"] = _truncate(
                        (existing_note + "\n\n" if existing_note else "") + block,
                        MAX_NOTE_CHARS,
                    )
                code_buffer = []
                in_code_block = False
            else:
                in_code_block = True
            continue
        if in_code_block:
            code_buffer.append(raw_line)
            continue

        if stripped == "$$":
            if in_math_block:
                if last_node is not None and last_node.get("kind") == "formula" and math_buffer:
                    expr = _clean_latex("\n".join(math_buffer))
                    if expr:
                        last_node["latex"] = expr
                math_buffer = []
                in_math_block = False
            else:
                in_math_block = True
            continue
        if in_math_block:
            math_buffer.append(raw_line.strip())
            continue

        if not stripped:
            continue

        # 独立块公式 $$...$$ 归入上一节点的 latex（若为 formula 或尚未填公式）
        inline_math_block = re.match(r"^\$\$(.+?)\$\$$", stripped)
        if inline_math_block and last_node is not None and last_node.get("kind") == "formula":
            expr = _clean_latex(inline_math_block.group(1))
            if expr:
                last_node["latex"] = expr
            continue

        # 跳过纯水平分隔线或表格分隔行
        if re.match(r"^(?:---+|\*\*\*+|___+)$", stripped):
            continue

        # 引用块归入上一节点的 ai_review 或 note
        quote_match = re.match(r"^>\s*(.*)$", stripped)
        if quote_match and last_node is not None:
            qtext = quote_match.group(1).strip()
            ai_match = re.match(r"^(?:💡\s*)?(?:AI\s*(?:评价|审视|点评)|评价)\s*[:：]\s*(.+)$", qtext, re.IGNORECASE)
            if ai_match:
                last_node["ai_review"] = _truncate(ai_match.group(1), MAX_AI_REVIEW_CHARS)
            elif qtext:
                existing_note = last_node.get("note") or ""
                last_node["note"] = _truncate(
                    (existing_note + "\n" if existing_note else "") + qtext,
                    MAX_NOTE_CHARS,
                )
            continue

        # Markdown 标题
        heading_match = re.match(r"^(#{1,6})\s+(.+)$", stripped)
        if heading_match:
            depth = len(heading_match.group(1))
            content = heading_match.group(2).strip()
            while stack and stack[-1][0] >= depth:
                stack.pop()
            parent_id = stack[-1][1] if stack else None
            default_kind: CardKind = "issue" if parent_id is None else "fact"
            kind, clean_label = _parse_kind_from_text(content, default=default_kind)
            if inferred_title is None and depth == 1:
                inferred_title = _truncate(clean_label, 120)
            nid = _dedupe_node_id(None, seen_ids, "m")
            node = _make_node(nid, kind, clean_label, parent_id, origin="node_input", stage="committed")
            nodes.append(node)
            if parent_id:
                edges.append(_make_edge(parent_id, nid, "展开"))
            stack.append((depth, nid))
            last_node = node
            if len(nodes) >= MAX_IMPORT_NODES:
                break
            continue

        # 缩进列表项
        list_match = re.match(r"^(\s*)(?:[-*+]|\d+[.)])\s+(.+)$", raw_line)
        if list_match:
            indent_raw = list_match.group(1).replace("\t", "  ")
            indent_level = len(indent_raw) // 2
            depth = 100 + indent_level
            content = list_match.group(2).strip()
            while stack and stack[-1][0] >= depth:
                stack.pop()
            parent_id = stack[-1][1] if stack else None
            default_kind = "issue" if parent_id is None else "fact"
            kind, clean_label = _parse_kind_from_text(content, default=default_kind)
            nid = _dedupe_node_id(None, seen_ids, "m")
            node = _make_node(nid, kind, clean_label, parent_id, origin="node_input", stage="committed")
            nodes.append(node)
            if parent_id:
                edges.append(_make_edge(parent_id, nid, "展开"))
            stack.append((depth, nid))
            last_node = node
            if len(nodes) >= MAX_IMPORT_NODES:
                break
            continue

        # 普通段落：若尚无节点则创建根节点；否则追加至上一节点备注
        if last_node is not None and not stripped.startswith("|"):
            existing_note = last_node.get("note") or ""
            if len(existing_note) < 600:
                last_node["note"] = _truncate(
                    (existing_note + "\n" if existing_note else "") + stripped,
                    MAX_NOTE_CHARS,
                )
        elif not nodes:
            nid = _dedupe_node_id(None, seen_ids, "m")
            node = _make_node(nid, "issue", _truncate(stripped, 120), None, note=stripped, origin="node_input")
            nodes.append(node)
            stack.append((1, nid))
            last_node = node

    if not nodes:
        raise ThinkingIOError("Markdown 内容为空，无法生成思考画板节点")

    return ImportedBoard(
        title=inferred_title or fallback_title,
        body=text[:MAX_BODY_CHARS],
        graph=_enforce_single_tree_parent(nodes, edges),
        source_format="md",
        suggest_ai_extract=is_non_tree_report(text),
    )


def import_xmind_bytes(raw_bytes: bytes, *, fallback_title: str = "导入 XMind 画板") -> ImportedBoard:
    if len(raw_bytes) > MAX_ARCHIVE_BYTES:
        raise ThinkingIOError("XMind 文件超过 16 MiB 安全上限")

    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes), "r")
    except zipfile.BadZipFile as exc:
        raise ThinkingIOError("不是有效的 XMind（ZIP）文件") from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ARCHIVE_ENTRIES:
            raise ThinkingIOError("XMind 包内条目数超过安全上限")
        total_uncompressed = sum(info.file_size for info in infos)
        if total_uncompressed > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
            raise ThinkingIOError("XMind 解压后体积超过 32 MiB 安全上限")

        if "content.json" not in zf.namelist():
            raise ThinkingIOError("仅支持 XMind Zen / 2020+ 格式（缺少 content.json）")
        try:
            content = json.loads(zf.read("content.json").decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ThinkingIOError(f"XMind content.json 解析失败：{exc}") from exc

    sheets = content if isinstance(content, list) else ([content] if isinstance(content, dict) else [])
    if not sheets:
        raise ThinkingIOError("XMind 文件不包含任何画布（sheet）")

    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    id_map: dict[str, str] = {}
    relationships: list[dict[str, Any]] = []
    board_title: str | None = None

    def _walk_topic(topic: dict[str, Any], parent_id: str | None, depth: int) -> None:
        if len(nodes) >= MAX_IMPORT_NODES or not isinstance(topic, dict):
            return
        raw_id = str(topic.get("id") or "")
        nid = _dedupe_node_id(raw_id, seen_ids, "x")
        if raw_id:
            id_map[raw_id] = nid

        raw_title = str(topic.get("title") or "未命名主题").strip()
        labels = topic.get("labels") if isinstance(topic.get("labels"), list) else []
        default_kind: CardKind = "issue" if depth == 0 else "fact"
        kind = _kind_from_labels([str(x) for x in labels], default=default_kind)
        kind, clean_label = _parse_kind_from_text(raw_title, default=kind)

        note: str | None = None
        notes_obj = topic.get("notes")
        if isinstance(notes_obj, dict):
            plain = notes_obj.get("plain")
            if isinstance(plain, dict) and plain.get("content"):
                note = str(plain["content"])
            elif notes_obj.get("realHTML") and isinstance(notes_obj["realHTML"], dict):
                raw_html = str(notes_obj["realHTML"].get("content") or "")
                note = re.sub(r"<[^>]+>", "", raw_html)

        nodes.append(
            _make_node(
                nid,
                kind,
                clean_label,
                parent_id,
                note=note,
                origin="node_input",
                stage="committed",
            )
        )
        if parent_id:
            edges.append(_make_edge(parent_id, nid, "展开"))

        children = topic.get("children")
        if isinstance(children, dict):
            for group_key in ("attached", "detached"):
                items = children.get(group_key)
                if isinstance(items, list):
                    for child in items:
                        if isinstance(child, dict):
                            _walk_topic(child, nid if group_key == "attached" else None, depth + (1 if group_key == "attached" else 0))

    for sheet in sheets:
        if not isinstance(sheet, dict):
            continue
        root = sheet.get("rootTopic")
        if isinstance(root, dict):
            if board_title is None:
                board_title = _truncate(str(sheet.get("title") or root.get("title") or fallback_title), 120)
            _walk_topic(root, None, 0)
        rels = sheet.get("relationships")
        if isinstance(rels, list):
            relationships.extend(r for r in rels if isinstance(r, dict))

    for rel in relationships:
        src = id_map.get(str(rel.get("end1Id") or ""))
        dst = id_map.get(str(rel.get("end2Id") or ""))
        if src and dst and src != dst:
            edges.append(_make_edge(src, dst, str(rel.get("title") or "关联引用"), edge_kind="reference_link"))

    if not nodes:
        raise ThinkingIOError("XMind 中未找到可用主题节点")

    return ImportedBoard(
        title=board_title or fallback_title,
        body="",
        graph=_enforce_single_tree_parent(nodes, edges),
        source_format="xmind",
    )


def import_canvas(raw_text: str, *, fallback_title: str = "导入 Canvas 白板") -> ImportedBoard:
    try:
        payload = json.loads(raw_text)
    except ValueError as exc:
        raise ThinkingIOError(f"JSON Canvas 解析失败：{exc}") from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("nodes"), list):
        raise ThinkingIOError("Canvas 文件必须包含 nodes 数组")

    raw_nodes = payload["nodes"]
    raw_edges = payload.get("edges") if isinstance(payload.get("edges"), list) else []

    seen: set[str] = set()
    id_map: dict[str, str] = {}
    nodes: list[dict[str, Any]] = []
    node_by_id: dict[str, dict[str, Any]] = {}

    for item in raw_nodes[:MAX_IMPORT_NODES]:
        if not isinstance(item, dict):
            continue
        orig_id = str(item.get("id") or "")
        nid = _dedupe_node_id(orig_id, seen, "c")
        if orig_id:
            id_map[orig_id] = nid

        ntype = str(item.get("type") or "text")
        if ntype == "file":
            raw_content = str(item.get("file") or "引用文件")
            default_kind: CardKind = "source"
        elif ntype == "link":
            raw_content = str(item.get("url") or "外部链接")
            default_kind = "source"
        else:
            raw_content = str(item.get("text") or "未命名卡片")
            default_kind = "fact"

        lines = [line.strip() for line in raw_content.splitlines() if line.strip()]
        head = lines[0] if lines else "未命名卡片"
        head = re.sub(r"^#{1,6}\s+", "", head)
        note = "\n".join(lines[1:]) if len(lines) > 1 else None
        kind, clean_label = _parse_kind_from_text(head, default=default_kind)

        x = float(item["x"]) if _is_finite_number(item.get("x")) else None
        y = float(item["y"]) if _is_finite_number(item.get("y")) else None
        node = _make_node(
            nid,
            kind,
            clean_label,
            None,
            note=note,
            pinned=x is not None and y is not None,
            x=x,
            y=y,
            origin="node_input",
            stage="committed",
        )
        nodes.append(node)
        node_by_id[nid] = node

    if not nodes:
        raise ThinkingIOError("Canvas 中没有可用节点")

    # 入度为 0 或首个节点视为根 issue，第一条入边定 parent_id，其余入边降级 reference_link
    edges: list[dict[str, Any]] = []
    has_parent: set[str] = set()
    for e in raw_edges:
        if not isinstance(e, dict):
            continue
        src = id_map.get(str(e.get("fromNode") or ""))
        dst = id_map.get(str(e.get("toNode") or ""))
        if not src or not dst or src == dst:
            continue
        rel_label = str(e.get("label") or "")
        if dst not in has_parent:
            has_parent.add(dst)
            node_by_id[dst]["parent_id"] = src
            edges.append(_make_edge(src, dst, rel_label or "展开", edge_kind="tree"))
        else:
            edges.append(_make_edge(src, dst, rel_label or "关联引用", edge_kind="reference_link"))

    graph = _enforce_single_tree_parent(nodes, edges)
    for node in graph["nodes"]:
        if node.get("parent_id") is None and node["kind"] == "fact":
            node["kind"] = "issue"

    return ImportedBoard(
        title=fallback_title,
        body="",
        graph=graph,
        source_format="canvas",
    )


def import_opml(raw_text: str, *, fallback_title: str = "导入 OPML 大纲") -> ImportedBoard:
    lower_head = raw_text[:4096].lower()
    if "<!doctype" in lower_head or "<!entity" in lower_head:
        raise ThinkingIOError("出于安全考虑，拒绝解析包含 DOCTYPE 或 ENTITY 声明的 XML")
    try:
        root = ET.fromstring(raw_text)
    except ET.ParseError as exc:
        raise ThinkingIOError(f"OPML XML 解析失败：{exc}") from exc

    title_el = root.find("./head/title")
    title = _truncate((title_el.text or "").strip() if title_el is not None else "", 120) or fallback_title
    body_el = root.find("./body")
    if body_el is None:
        raise ThinkingIOError("OPML 缺少 <body> 节点")

    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _walk_outline(el: ET.Element, parent_id: str | None, depth: int) -> None:
        if len(nodes) >= MAX_IMPORT_NODES:
            return
        raw_text_attr = (el.attrib.get("text") or el.attrib.get("title") or "").strip()
        note_attr = (el.attrib.get("_note") or el.attrib.get("note") or "").strip() or None
        if raw_text_attr:
            default_kind: CardKind = "issue" if depth == 0 else "fact"
            kind, clean_label = _parse_kind_from_text(raw_text_attr, default=default_kind)
            nid = _dedupe_node_id(el.attrib.get("id"), seen, "o")
            nodes.append(_make_node(nid, kind, clean_label, parent_id, note=note_attr, origin="node_input"))
            if parent_id:
                edges.append(_make_edge(parent_id, nid, "展开"))
            next_parent = nid
            next_depth = depth + 1
        else:
            next_parent = parent_id
            next_depth = depth

        for child in el.findall("./outline"):
            _walk_outline(child, next_parent, next_depth)

    for outline in body_el.findall("./outline"):
        _walk_outline(outline, None, 0)

    if not nodes:
        raise ThinkingIOError("OPML 中未找到 <outline> 节点")

    return ImportedBoard(
        title=title,
        body="",
        graph=_enforce_single_tree_parent(nodes, edges),
        source_format="opml",
    )


def import_board_payload(
    *,
    filename: str | None = None,
    fmt: str | None = None,
    content_text: str | None = None,
    content_base64: str | None = None,
) -> ImportedBoard:
    fallback_title = _strip_ext(filename or "")
    raw_bytes: bytes | None = None
    if content_base64:
        try:
            raw_bytes = base64.b64decode(content_base64, validate=True)
        except ValueError as exc:
            raise ThinkingIOError("Base64 文件内容非法") from exc
        if len(raw_bytes) > MAX_ARCHIVE_BYTES:
            raise ThinkingIOError("上传文件超过 16 MiB 上限")

    resolved_fmt = (fmt or "").strip().lower()
    if not resolved_fmt or resolved_fmt == "auto":
        resolved_fmt = detect_import_format(filename, content_text)
    if resolved_fmt not in VALID_IMPORT_FORMATS:
        raise ThinkingIOError(f"不支持的导入格式：{resolved_fmt}")

    if resolved_fmt == "xmind":
        if raw_bytes is None:
            raise ThinkingIOError("XMind 文件必须以二进制 Base64 传入")
        return import_xmind_bytes(raw_bytes, fallback_title=fallback_title)

    if content_text is None:
        if raw_bytes is None:
            raise ThinkingIOError("缺少导入文件内容")
        try:
            content_text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ThinkingIOError("文本文件必须使用 UTF-8 编码") from exc

    if resolved_fmt == "json":
        return import_native_json(content_text, fallback_title=fallback_title)
    if resolved_fmt == "md":
        return import_markdown(content_text, fallback_title=fallback_title)
    if resolved_fmt == "canvas":
        return import_canvas(content_text, fallback_title=fallback_title)
    if resolved_fmt == "opml":
        return import_opml(content_text, fallback_title=fallback_title)
    raise ThinkingIOError(f"不支持的导入格式：{resolved_fmt}")


# ———————————————————— 导出序列化器 ————————————————————


def _filter_graph_for_export(
    graph: dict[str, Any],
    *,
    include_candidates: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    raw_nodes = graph.get("nodes") if isinstance(graph.get("nodes"), list) else []
    raw_edges = graph.get("edges") if isinstance(graph.get("edges"), list) else []

    nodes: list[dict[str, Any]] = []
    allowed_ids: set[str] = set()
    for n in raw_nodes:
        if not isinstance(n, dict) or not n.get("id"):
            continue
        if not include_candidates:
            if n.get("stage") == "candidate" or n.get("kind") == "ghost_question":
                continue
        nid = str(n["id"])
        allowed_ids.add(nid)
        nodes.append(dict(n))

    tree_edges: list[dict[str, Any]] = []
    ref_edges: list[dict[str, Any]] = []
    for e in raw_edges:
        if not isinstance(e, dict):
            continue
        src = str(e.get("from") or "")
        dst = str(e.get("to") or "")
        if src not in allowed_ids or dst not in allowed_ids:
            continue
        if e.get("edge_kind") == "reference_link":
            ref_edges.append(e)
        else:
            tree_edges.append(e)

    return nodes, tree_edges, ref_edges


def _build_children_index(nodes: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    node_ids = {str(n["id"]) for n in nodes}
    roots: list[dict[str, Any]] = []
    children_by_parent: dict[str, list[dict[str, Any]]] = {}
    for node in nodes:
        pid = str(node.get("parent_id") or "")
        if pid and pid in node_ids and pid != str(node["id"]):
            children_by_parent.setdefault(pid, []).append(node)
        else:
            roots.append(node)
    return roots, children_by_parent


def _compute_fallback_positions(nodes: list[dict[str, Any]]) -> dict[str, tuple[int, int]]:
    """无已固定坐标时，为 Canvas 导出计算确定性分层坐标（避免全部堆叠在 0,0）。"""
    roots, children_map = _build_children_index(nodes)
    positions: dict[str, tuple[int, int]] = {}
    cursor_x = 0
    col_gap = 310
    row_gap = 170

    def _place(node: dict[str, Any], depth: int) -> int:
        nonlocal cursor_x
        nid = str(node["id"])
        children = children_map.get(nid, [])
        if not children:
            if isinstance(node.get("x"), (int, float)) and isinstance(node.get("y"), (int, float)):
                positions[nid] = (int(round(float(node["x"]))), int(round(float(node["y"]))))
                cursor_x += col_gap
                return positions[nid][0]
            x = cursor_x
            cursor_x += col_gap
            positions[nid] = (x, depth * row_gap)
            return x
        child_xs = [_place(child, depth + 1) for child in children]
        center_x = sum(child_xs) // len(child_xs)
        if isinstance(node.get("x"), (int, float)) and isinstance(node.get("y"), (int, float)):
            positions[nid] = (int(round(float(node["x"]))), int(round(float(node["y"]))))
        else:
            positions[nid] = (center_x, depth * row_gap)
        return positions[nid][0]

    for root in roots:
        _place(root, 0)
    return positions


def export_native_json(
    *,
    board_id: str | None,
    title: str,
    body: str,
    graph: dict[str, Any],
    mood: str | None = None,
    energy: str | None = None,
    include_candidates: bool = True,
) -> bytes:
    nodes, tree_edges, ref_edges = _filter_graph_for_export(graph, include_candidates=include_candidates)
    payload = {
        "schema_version": NATIVE_SCHEMA_VERSION,
        "format": "pensieve-board",
        "exported_at": _now_iso(),
        "board_id": board_id,
        "title": title,
        "body": body,
        "mood": mood,
        "energy": energy,
        "graph": {
            "nodes": nodes,
            "edges": tree_edges + ref_edges,
        },
    }
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


def export_markdown(
    *,
    title: str,
    body: str,
    graph: dict[str, Any],
    include_candidates: bool = False,
) -> bytes:
    nodes, _, ref_edges = _filter_graph_for_export(graph, include_candidates=include_candidates)
    roots, children_map = _build_children_index(nodes)
    label_by_id = {str(n["id"]): str(n.get("label") or "") for n in nodes}

    lines: list[str] = [f"# {title or '思考画板'}", ""]

    def _emit_node(node: dict[str, Any], depth: int) -> None:
        kind = str(node.get("kind") or "fact")
        tag = KIND_TAG_BY_KIND.get(kind, kind)
        emoji = KIND_EMOJI_BY_KIND.get(kind, "")
        label = str(node.get("label") or "").strip()
        prefix = f"{emoji} [{tag}] " if emoji else f"[{tag}] "
        if kind == "action":
            marker = "- [ ] "
        else:
            marker = "- "

        if depth <= 1:
            heading_level = min(6, depth + 2)
            lines.append(f"{'#' * heading_level} {prefix}{label}")
        else:
            indent = "  " * (depth - 2)
            lines.append(f"{indent}{marker}{prefix}{label}")

        latex = _clean_latex(node.get("latex"))
        if latex:
            math_indent = "  " * max(0, depth - 1) if depth > 1 else ""
            lines.append(f"{math_indent}$$\n{math_indent}{latex}\n{math_indent}$$")

        note = str(node.get("note") or "").strip()
        if note:
            quote_indent = "  " * max(0, depth - 1) if depth > 1 else ""
            for nl in note.splitlines():
                if nl.strip():
                    lines.append(f"{quote_indent}> {nl.strip()}")

        ai_review = str(node.get("ai_review") or "").strip()
        if ai_review:
            quote_indent = "  " * max(0, depth - 1) if depth > 1 else ""
            lines.append(f"{quote_indent}> 💡 AI 评价：{ai_review}")

        if depth <= 1:
            lines.append("")

        for child in children_map.get(str(node["id"]), []):
            _emit_node(child, depth + 1)
        if depth <= 1 and children_map.get(str(node["id"])):
            lines.append("")

    for root in roots:
        _emit_node(root, 0)

    if ref_edges:
        lines.append("## 跨分支关联")
        lines.append("")
        for e in ref_edges:
            src_label = label_by_id.get(str(e.get("from") or ""), str(e.get("from") or ""))
            dst_label = label_by_id.get(str(e.get("to") or ""), str(e.get("to") or ""))
            rel = str(e.get("relation") or "关联引用")
            lines.append(f"- {src_label} —({rel})→ {dst_label}")
        lines.append("")

    if body.strip():
        lines.append("## 原始正文快照")
        lines.append("")
        lines.append(body.strip())
        lines.append("")

    return "\n".join(lines).encode("utf-8")


def export_xmind_bytes(
    *,
    title: str,
    graph: dict[str, Any],
    include_candidates: bool = False,
) -> bytes:
    nodes, _, ref_edges = _filter_graph_for_export(graph, include_candidates=include_candidates)
    roots, children_map = _build_children_index(nodes)

    def _to_topic(node: dict[str, Any]) -> dict[str, Any]:
        nid = str(node["id"])
        kind = str(node.get("kind") or "fact")
        topic: dict[str, Any] = {
            "id": nid,
            "title": str(node.get("label") or "未命名节点"),
            "labels": [KIND_TAG_BY_KIND.get(kind, kind)],
        }
        note_parts: list[str] = []
        if node.get("latex"):
            note_parts.append(f"公式：$${_clean_latex(node.get('latex'))}$$")
        if node.get("note"):
            note_parts.append(str(node["note"]).strip())
        if node.get("ai_review"):
            note_parts.append(f"AI 评价：{str(node['ai_review']).strip()}")
        if note_parts:
            topic["notes"] = {"plain": {"content": "\n\n".join(note_parts)}}
        children = children_map.get(nid, [])
        if children:
            topic["children"] = {"attached": [_to_topic(c) for c in children]}
        return topic

    if len(roots) == 1:
        root_topic = _to_topic(roots[0])
    else:
        root_topic = {
            "id": f"root_{uuid.uuid4().hex[:8]}",
            "title": title or "思考画板",
            "children": {"attached": [_to_topic(r) for r in roots]},
        }

    relationships = [
        {
            "id": str(e.get("id") or f"rel_{idx}"),
            "end1Id": str(e.get("from") or ""),
            "end2Id": str(e.get("to") or ""),
            "title": str(e.get("relation") or "关联引用"),
        }
        for idx, e in enumerate(ref_edges, start=1)
    ]

    sheet: dict[str, Any] = {
        "id": f"sheet_{uuid.uuid4().hex[:8]}",
        "title": title or "思考画板",
        "rootTopic": root_topic,
    }
    if relationships:
        sheet["relationships"] = relationships

    manifest = {"file-entries": {"content.json": {}, "metadata.json": {}}}
    metadata = {"creator": {"name": "Pensieve", "version": "1.0"}}

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("content.json", json.dumps([sheet], ensure_ascii=False, indent=2))
        zf.writestr("metadata.json", json.dumps(metadata, ensure_ascii=False, indent=2))
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    return buf.getvalue()


def export_canvas(
    *,
    graph: dict[str, Any],
    include_candidates: bool = False,
) -> bytes:
    nodes, tree_edges, ref_edges = _filter_graph_for_export(graph, include_candidates=include_candidates)
    positions = _compute_fallback_positions(nodes)

    canvas_nodes: list[dict[str, Any]] = []
    for node in nodes:
        nid = str(node["id"])
        kind = str(node.get("kind") or "fact")
        tag = KIND_TAG_BY_KIND.get(kind, kind)
        emoji = KIND_EMOJI_BY_KIND.get(kind, "")
        text_parts = [f"**{emoji} [{tag}]** {str(node.get('label') or '').strip()}".strip()]
        if node.get("latex"):
            text_parts.append(f"$$\n{_clean_latex(node.get('latex'))}\n$$")
        if node.get("note"):
            text_parts.append(str(node["note"]).strip())
        if node.get("ai_review"):
            text_parts.append(f"> 💡 AI 评价：{str(node['ai_review']).strip()}")
        x, y = positions.get(nid, (0, 0))
        entry: dict[str, Any] = {
            "id": nid,
            "type": "text",
            "x": x,
            "y": y,
            "width": 260,
            "height": 120 if len(text_parts) > 1 else 84,
            "text": "\n\n".join(text_parts),
        }
        color = CANVAS_COLOR_BY_KIND.get(kind)
        if color:
            entry["color"] = color
        canvas_nodes.append(entry)

    canvas_edges: list[dict[str, Any]] = []
    for idx, e in enumerate(tree_edges + ref_edges, start=1):
        edge_obj: dict[str, Any] = {
            "id": str(e.get("id") or f"e_{idx}"),
            "fromNode": str(e.get("from") or ""),
            "toNode": str(e.get("to") or ""),
            "fromSide": "bottom",
            "toSide": "top",
        }
        rel = str(e.get("relation") or "").strip()
        if rel:
            edge_obj["label"] = rel
        canvas_edges.append(edge_obj)

    return json.dumps({"nodes": canvas_nodes, "edges": canvas_edges}, ensure_ascii=False, indent=2).encode("utf-8")


def export_opml(
    *,
    title: str,
    graph: dict[str, Any],
    include_candidates: bool = False,
) -> bytes:
    nodes, _, _ = _filter_graph_for_export(graph, include_candidates=include_candidates)
    roots, children_map = _build_children_index(nodes)

    opml = ET.Element("opml", {"version": "2.0"})
    head = ET.SubElement(opml, "head")
    title_el = ET.SubElement(head, "title")
    title_el.text = title or "思考画板"
    body = ET.SubElement(opml, "body")

    def _emit_outline(parent_el: ET.Element, node: dict[str, Any]) -> None:
        kind = str(node.get("kind") or "fact")
        tag = KIND_TAG_BY_KIND.get(kind, kind)
        label = str(node.get("label") or "").strip()
        attrib: dict[str, str] = {"text": f"[{tag}] {label}"}
        notes: list[str] = []
        if node.get("latex"):
            notes.append(f"公式：$${_clean_latex(node.get('latex'))}$$")
        if node.get("note"):
            notes.append(str(node["note"]).strip())
        if node.get("ai_review"):
            notes.append(f"AI 评价：{str(node['ai_review']).strip()}")
        if notes:
            attrib["_note"] = "\n\n".join(notes)
        el = ET.SubElement(parent_el, "outline", attrib)
        for child in children_map.get(str(node["id"]), []):
            _emit_outline(el, child)

    for root in roots:
        _emit_outline(body, root)

    xml_bytes = ET.tostring(opml, encoding="utf-8", xml_declaration=True)
    return xml_bytes


def export_mermaid(
    *,
    graph: dict[str, Any],
    direction: Literal["TD", "LR"] = "TD",
    include_candidates: bool = False,
) -> bytes:
    nodes, tree_edges, ref_edges = _filter_graph_for_export(graph, include_candidates=include_candidates)
    safe_id_map: dict[str, str] = {}
    for idx, n in enumerate(nodes, start=1):
        safe_id_map[str(n["id"])] = f"N{idx}"

    def _esc(raw: str) -> str:
        return raw.replace('"', "&quot;").replace("\n", " ").replace("[", "［").replace("]", "］")

    lines = [
        f"flowchart {direction}",
        "  classDef issue fill:#e0e7ff,stroke:#4f46e5,stroke-width:2px,color:#1e1b4b",
        "  classDef conclusion fill:#d1fae5,stroke:#059669,stroke-width:2px,color:#064e3b",
        "  classDef formula fill:#f0fdfa,stroke:#0f766e,stroke-width:1.5px,color:#134e4a",
        "  classDef fact fill:#f1f5f9,stroke:#64748b,stroke-width:1px,color:#0f172a",
        "  classDef action fill:#ede9fe,stroke:#7c3aed,stroke-width:1.5px,color:#2e1065",
        "  classDef option fill:#cffafe,stroke:#0891b2,stroke-width:1.5px,color:#164e63",
        "  classDef pro fill:#dcfce7,stroke:#16a34a,stroke-width:1.5px,color:#14532d",
        "  classDef con fill:#fef3c7,stroke:#d97706,stroke-width:1.5px,color:#78350f",
        "  classDef source fill:#e0f2fe,stroke:#0284c7,stroke-width:1.5px,color:#0c4a6e",
        "  classDef ghost_question fill:#f8fafc,stroke:#94a3b8,stroke-dasharray: 4 3,color:#475569",
    ]

    for node in nodes:
        sid = safe_id_map[str(node["id"])]
        kind = str(node.get("kind") or "fact")
        tag = KIND_TAG_BY_KIND.get(kind, kind)
        label = _esc(f"[{tag}] {str(node.get('label') or '').strip()}")
        lines.append(f'  {sid}["{label}"]:::{kind}')

    for e in tree_edges:
        src = safe_id_map.get(str(e.get("from") or ""))
        dst = safe_id_map.get(str(e.get("to") or ""))
        if src and dst:
            rel = _esc(str(e.get("relation") or "").strip())
            if rel and rel != "展开":
                lines.append(f'  {src} -->|"{rel}"| {dst}')
            else:
                lines.append(f"  {src} --> {dst}")

    for e in ref_edges:
        src = safe_id_map.get(str(e.get("from") or ""))
        dst = safe_id_map.get(str(e.get("to") or ""))
        if src and dst:
            rel = _esc(str(e.get("relation") or "引用").strip())
            lines.append(f'  {src} -.->|"{rel}"| {dst}')

    return ("\n".join(lines) + "\n").encode("utf-8")


def _escape_xml(raw: str) -> str:
    return (
        str(raw)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _wrap_svg_text_lines(text: str, max_units: float = 26.0, max_lines: int = 2) -> list[str]:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if not cleaned:
        return [""]
    lines: list[str] = []
    current = ""
    units = 0.0
    consumed = 0
    for idx, ch in enumerate(cleaned):
        step = 1.85 if ord(ch) > 127 else 1.0
        if units + step > max_units and current:
            lines.append(current)
            consumed = idx
            if len(lines) == max_lines - 1:
                rest = cleaned[consumed:].strip()
                last = ""
                last_units = 0.0
                for rch in rest:
                    rstep = 1.85 if ord(rch) > 127 else 1.0
                    if last_units + rstep > max_units - 1.5:
                        last += "…"
                        break
                    last += rch
                    last_units += rstep
                if last:
                    lines.append(last)
                return lines
            current = ch
            units = step
        else:
            current += ch
            units += step
    if current:
        lines.append(current)
    return lines


_SVG_KIND_ORDER: dict[str, int] = {
    "issue": 0,
    "conclusion": 1,
    "fact": 2,
    "option": 3,
    "pro": 4,
    "con": 5,
    "formula": 6,
    "action": 7,
    "source": 8,
    "ghost_question": 9,
}


def _compute_svg_positions(
    nodes: list[dict[str, Any]],
    *,
    layout_mode: Literal["vertical", "horizontal"] = "vertical",
    preserve_order: bool = False,
) -> dict[str, tuple[float, float]]:
    roots, children_map = _build_children_index(nodes)
    if not preserve_order:
        for pid, kids in children_map.items():
            children_map[pid] = sorted(
                kids,
                key=lambda item: _SVG_KIND_ORDER.get(str(item.get("kind") or "fact"), 5),
            )
    else:
        for pid, kids in children_map.items():
            children_map[pid] = sorted(
                kids,
                key=lambda item: 1 if item.get("kind") == "ghost_question" else 0,
            )

    if layout_mode == "vertical":
        raw_x: dict[str, float] = {}
        depth_by_id: dict[str, int] = {}
        max_fan_by_depth: dict[int, float] = {}
        cursor_x = 0.0
        col_gap = 310.0

        def _place_vx(node: dict[str, Any], depth: int) -> float:
            nonlocal cursor_x
            nid = str(node["id"])
            depth_by_id[nid] = depth
            children = children_map.get(nid, [])
            has_coords = isinstance(node.get("x"), (int, float)) and isinstance(node.get("y"), (int, float))
            if not children:
                if has_coords:
                    raw_x[nid] = float(node["x"])
                    cursor_x += col_gap
                    return raw_x[nid]
                x_val = cursor_x
                cursor_x += col_gap
                raw_x[nid] = x_val
                return x_val
            child_xs = [_place_vx(child, depth + 1) for child in children]
            if len(child_xs) >= 3:
                span = max(child_xs) - min(child_xs)
                if span > max_fan_by_depth.get(depth, 0.0):
                    max_fan_by_depth[depth] = span
            center_x = sum(child_xs) / len(child_xs)
            raw_x[nid] = float(node["x"]) if has_coords else center_x
            return raw_x[nid]

        for root in roots:
            _place_vx(root, 0)

        max_depth = max(depth_by_id.values(), default=0)
        level_y: dict[int, float] = {}
        acc_y = 0.0
        for lvl in range(max_depth + 1):
            level_y[lvl] = acc_y
            fan = max_fan_by_depth.get(lvl, 0.0)
            extra_gap = min(48.0, round((fan - 360.0) * 0.045)) if fan > 360.0 else 0.0
            acc_y += float(SVG_CARD_HEIGHT) + 64.0 + extra_gap

        out_v: dict[str, tuple[float, float]] = {}
        for node in nodes:
            nid = str(node["id"])
            if isinstance(node.get("x"), (int, float)) and isinstance(node.get("y"), (int, float)):
                out_v[nid] = (float(node["x"]), float(node["y"]))
            else:
                out_v[nid] = (raw_x.get(nid, 0.0), level_y.get(depth_by_id.get(nid, 0), 0.0))
        return out_v
    positions: dict[str, tuple[float, float]] = {}
    col_gap = 330
    row_gap = 128
    cursor_y = 0

    def _place_h(node: dict[str, Any], depth: int) -> int:
        nonlocal cursor_y
        nid = str(node["id"])
        children = children_map.get(nid, [])
        has_coords = isinstance(node.get("x"), (int, float)) and isinstance(node.get("y"), (int, float))
        if not children:
            if has_coords:
                positions[nid] = (float(node["x"]), float(node["y"]))
                cursor_y += row_gap
                return int(round(float(node["y"])))
            y = cursor_y
            cursor_y += row_gap
            positions[nid] = (float(depth * col_gap), float(y))
            return y
        child_ys = [_place_h(child, depth + 1) for child in children]
        center_y = sum(child_ys) // len(child_ys)
        if has_coords:
            positions[nid] = (float(node["x"]), float(node["y"]))
        else:
            positions[nid] = (float(depth * col_gap), float(center_y))
        return int(round(positions[nid][1]))

    for root in roots:
        _place_h(root, 0)
    return positions


def render_board_svg(
    *,
    title: str,
    graph: dict[str, Any],
    include_candidates: bool = False,
    layout_mode: Literal["vertical", "horizontal"] = "vertical",
    dark: bool = False,
) -> tuple[str, int, int]:
    """零依赖生成自包含 IBIS 思考图谱矢量图，返回 ``(svg_markup, width, height)``。"""
    nodes, tree_edges, ref_edges = _filter_graph_for_export(graph, include_candidates=include_candidates)
    positions = _compute_svg_positions(nodes, layout_mode=layout_mode)
    allowed_ids = {str(n["id"]) for n in nodes}

    if nodes:
        xs = [positions.get(str(n["id"]), (0.0, 0.0))[0] for n in nodes]
        ys = [positions.get(str(n["id"]), (0.0, 0.0))[1] for n in nodes]
        min_x = min(xs)
        min_y = min(ys)
        max_x = max(x + SVG_CARD_WIDTH for x in xs)
        max_y = max(y + SVG_CARD_HEIGHT for y in ys)
    else:
        min_x, min_y = 0.0, 0.0
        max_x, max_y = float(SVG_CARD_WIDTH), float(SVG_CARD_HEIGHT)

    pad = 48
    header_h = 44
    width = max(420, int(-(-(max_x - min_x + pad * 2) // 1)))
    height = max(240, int(-(-(max_y - min_y + pad * 2 + header_h) // 1)))
    offset_x = pad - min_x
    offset_y = pad + header_h - min_y

    bg = "#0f172a" if dark else "#f8fafc"
    card_bg = "#1e293b" if dark else "#ffffff"
    border = "#334155" if dark else "#e2e8f0"
    text_main = "#f1f5f9" if dark else "#0f172a"
    text_sub = "#94a3b8" if dark else "#475569"
    edge_stroke = "#64748b" if dark else "#94a3b8"

    edge_markup: list[str] = []
    for edge in tree_edges + ref_edges:
        src = str(edge.get("from") or "")
        dst = str(edge.get("to") or "")
        if src not in allowed_ids or dst not in allowed_ids:
            continue
        from_pos = positions.get(src)
        to_pos = positions.get(dst)
        if from_pos is None or to_pos is None:
            continue
        is_ref = edge.get("edge_kind") == "reference_link"
        if is_ref and layout_mode == "vertical":
            dx_center = to_pos[0] - from_pos[0]
            if to_pos[1] >= from_pos[1] + SVG_CARD_HEIGHT + 12:
                x1 = from_pos[0] + SVG_CARD_WIDTH / 2 + offset_x
                y1 = from_pos[1] + SVG_CARD_HEIGHT + offset_y
                x2 = to_pos[0] + SVG_CARD_WIDTH / 2 + offset_x
                y2 = to_pos[1] + offset_y
                cx1, cy1 = x1, (y1 + y2) / 2
                cx2, cy2 = x2, (y1 + y2) / 2
            elif from_pos[1] >= to_pos[1] + SVG_CARD_HEIGHT + 12:
                x1 = from_pos[0] + SVG_CARD_WIDTH / 2 + offset_x
                y1 = from_pos[1] + offset_y
                x2 = to_pos[0] + SVG_CARD_WIDTH / 2 + offset_x
                y2 = to_pos[1] + SVG_CARD_HEIGHT + offset_y
                cx1, cy1 = x1, (y1 + y2) / 2
                cx2, cy2 = x2, (y1 + y2) / 2
            else:
                c_left = from_pos[0] + SVG_CARD_WIDTH if dx_center >= 0 else to_pos[0] + SVG_CARD_WIDTH
                c_right = to_pos[0] if dx_center >= 0 else from_pos[0]
                b_top = min(from_pos[1], to_pos[1])
                b_bot = max(from_pos[1] + SVG_CARD_HEIGHT, to_pos[1] + SVG_CARD_HEIGHT)
                blocked = False
                max_obs_bot = b_bot
                for other_id, opos in positions.items():
                    if other_id in (src, dst) or other_id not in allowed_ids:
                        continue
                    if (
                        opos[0] + SVG_CARD_WIDTH > c_left + 2
                        and opos[0] < c_right - 2
                        and opos[1] + SVG_CARD_HEIGHT > b_top + 4
                        and opos[1] < b_bot - 4
                    ):
                        blocked = True
                        max_obs_bot = max(max_obs_bot, opos[1] + SVG_CARD_HEIGHT)
                if not blocked:
                    x1 = (from_pos[0] + SVG_CARD_WIDTH if dx_center >= 0 else from_pos[0]) + offset_x
                    y1 = from_pos[1] + SVG_CARD_HEIGHT / 2 + offset_y
                    x2 = (to_pos[0] if dx_center >= 0 else to_pos[0] + SVG_CARD_WIDTH) + offset_x
                    y2 = to_pos[1] + SVG_CARD_HEIGHT / 2 + offset_y
                    cx1, cy1 = (x1 + x2) / 2, y1
                    cx2, cy2 = (x1 + x2) / 2, y2
                else:
                    x1 = from_pos[0] + SVG_CARD_WIDTH / 2 + offset_x
                    y1 = from_pos[1] + SVG_CARD_HEIGHT + offset_y
                    x2 = to_pos[0] + SVG_CARD_WIDTH / 2 + offset_x
                    y2 = to_pos[1] + SVG_CARD_HEIGHT + offset_y
                    clearance = min(48.0, max(24.0, 18.0 + abs(dx_center) * 0.025))
                    apex_y = max_obs_bot + offset_y + clearance
                    avg_y = 0.5 * (y1 + y2)
                    ctrl_y = (4.0 * apex_y - avg_y) / 3.0
                    cx1, cy1 = x1, ctrl_y
                    cx2, cy2 = x2, ctrl_y
        elif layout_mode == "horizontal":
            x1 = from_pos[0] + SVG_CARD_WIDTH + offset_x
            y1 = from_pos[1] + SVG_CARD_HEIGHT / 2 + offset_y
            x2 = to_pos[0] + offset_x
            y2 = to_pos[1] + SVG_CARD_HEIGHT / 2 + offset_y
            cx1, cy1 = (x1 + x2) / 2, y1
            cx2, cy2 = (x1 + x2) / 2, y2
        else:
            x1 = from_pos[0] + SVG_CARD_WIDTH / 2 + offset_x
            y1 = from_pos[1] + SVG_CARD_HEIGHT + offset_y
            x2 = to_pos[0] + SVG_CARD_WIDTH / 2 + offset_x
            y2 = to_pos[1] + offset_y
            cx1, cy1 = x1, (y1 + y2) / 2
            cx2, cy2 = x2, (y1 + y2) / 2
        stroke = "#0284c7" if is_ref else edge_stroke
        stroke_w = "1.35" if is_ref else "1.75"
        dash = ' stroke-dasharray="4 5" stroke-opacity="0.45"' if is_ref else ""
        edge_markup.append(
            f'<path d="M {x1:.1f} {y1:.1f} C {cx1:.1f} {cy1:.1f}, {cx2:.1f} {cy2:.1f}, {x2:.1f} {y2:.1f}" '
            f'fill="none" stroke="{stroke}" stroke-width="{stroke_w}"{dash} stroke-linecap="round" />'
        )

    node_markup: list[str] = []
    for node in nodes:
        nid = str(node["id"])
        px, py = positions.get(nid, (0.0, 0.0))
        x = px + offset_x
        y = py + offset_y
        kind = str(node.get("kind") or "fact")
        accent, light_fill, dark_fill = SVG_KIND_COLORS.get(kind, SVG_KIND_COLORS["fact"])
        badge_fill = dark_fill if dark else light_fill
        badge = KIND_TAG_BY_KIND.get(kind, kind)
        raw_latex = _clean_latex(node.get("latex")) if kind == "formula" else ""
        if raw_latex:
            lines = _wrap_svg_text_lines(str(node.get("label") or ""), 26.0, 1)
            latex_line = _wrap_svg_text_lines(raw_latex.replace("\n", " "), 28.0, 1)[0]
            text_lines = (
                f'<text x="{x + 16:.1f}" y="{y + 44:.1f}" font-size="13" font-weight="500" fill="{text_main}">'
                f"{_escape_xml(lines[0])}</text>"
                f'<text x="{x + 16:.1f}" y="{y + 68:.1f}" font-size="11.5" font-family="ui-monospace, Menlo, monospace" fill="{accent}">'
                f"{_escape_xml(latex_line)}</text>"
            )
        else:
            lines = _wrap_svg_text_lines(str(node.get("label") or ""), 26.0, 2)
            text_lines = "".join(
                f'<text x="{x + 16:.1f}" y="{y + 46 + idx * 18:.1f}" font-size="13" font-weight="500" fill="{text_main}">'
                f"{_escape_xml(line)}</text>"
                for idx, line in enumerate(lines)
            )
        dash_attr = (
            ' stroke-dasharray="5 4"'
            if node.get("stage") == "candidate" or kind == "ghost_question"
            else ""
        )
        node_markup.append(
            "<g>"
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{SVG_CARD_WIDTH}" height="{SVG_CARD_HEIGHT}" '
            f'rx="12" fill="{card_bg}" stroke="{border}" stroke-width="1"{dash_attr} />'
            f'<rect x="{x:.1f}" y="{y + 10:.1f}" width="4" height="{SVG_CARD_HEIGHT - 20}" rx="2" fill="{accent}" />'
            f'<rect x="{x + 14:.1f}" y="{y + 10:.1f}" width="56" height="18" rx="9" fill="{badge_fill}" />'
            f'<text x="{x + 42:.1f}" y="{y + 23:.1f}" text-anchor="middle" font-size="10.5" font-weight="600" fill="{accent}">'
            f"{_escape_xml(badge)}</text>"
            f"{text_lines}"
            "</g>"
        )

    clean_title = (title or "思考画板").strip() or "思考画板"
    svg = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
        "font-family=\"-apple-system, BlinkMacSystemFont, 'PingFang SC', 'Microsoft YaHei', sans-serif\">"
        f'<rect width="{width}" height="{height}" fill="{bg}" />'
        f'<text x="{pad}" y="{pad + 10}" font-size="18" font-weight="600" fill="{text_main}">{_escape_xml(clean_title)}</text>'
        f'<text x="{width - pad}" y="{pad + 10}" text-anchor="end" font-size="11.5" fill="{text_sub}">'
        f"Pensieve · {len(nodes)} 张语义卡片</text>"
        + "".join(edge_markup)
        + "".join(node_markup)
        + "</svg>"
    )
    return svg, width, height


def export_svg(
    *,
    title: str,
    graph: dict[str, Any],
    include_candidates: bool = False,
    layout_mode: Literal["vertical", "horizontal"] = "vertical",
    dark: bool = False,
) -> bytes:
    svg, _, _ = render_board_svg(
        title=title,
        graph=graph,
        include_candidates=include_candidates,
        layout_mode=layout_mode,
        dark=dark,
    )
    return svg.encode("utf-8")


def export_board_payload(
    *,
    fmt: str,
    board_id: str | None,
    title: str,
    body: str,
    graph: dict[str, Any],
    mood: str | None = None,
    energy: str | None = None,
    include_candidates: bool = False,
    direction: Literal["TD", "LR"] = "TD",
) -> tuple[bytes, str, str]:
    """返回 ``(bytes, mime_type, filename)``。"""
    resolved = (fmt or "").strip().lower()
    if resolved not in VALID_EXPORT_FORMATS:
        raise ThinkingIOError(f"不支持的导出格式：{fmt}")
    mime, _ = EXPORT_MIME_TYPES[resolved]
    filename = sanitize_export_filename(title, resolved)  # type: ignore[arg-type]

    if resolved == "json":
        data = export_native_json(
            board_id=board_id,
            title=title,
            body=body,
            graph=graph,
            mood=mood,
            energy=energy,
            include_candidates=include_candidates,
        )
    elif resolved == "md":
        data = export_markdown(title=title, body=body, graph=graph, include_candidates=include_candidates)
    elif resolved == "xmind":
        data = export_xmind_bytes(title=title, graph=graph, include_candidates=include_candidates)
    elif resolved == "canvas":
        data = export_canvas(graph=graph, include_candidates=include_candidates)
    elif resolved == "opml":
        data = export_opml(title=title, graph=graph, include_candidates=include_candidates)
    elif resolved == "mermaid":
        data = export_mermaid(graph=graph, direction=direction, include_candidates=include_candidates)
    elif resolved == "svg":
        data = export_svg(
            title=title,
            graph=graph,
            include_candidates=include_candidates,
            layout_mode="horizontal" if direction == "LR" else "vertical",
        )
    else:
        raise ThinkingIOError(f"不支持的导出格式：{fmt}")

    return data, mime, filename
