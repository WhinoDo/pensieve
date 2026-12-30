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
from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import io
import json
import math
import re
from typing import Any, Literal
import unicodedata
import uuid
import xml.etree.ElementTree as ET
import zipfile

ImportFormat = Literal["json", "md", "xmind", "canvas", "opml"]
ExportFormat = Literal["dossier", "json", "md", "xmind", "canvas", "opml", "mermaid", "svg"]
SvgThemeMode = Literal["adaptive", "light", "dark"]
CardKind = Literal[
    "issue", "conclusion", "formula", "fact", "action", "option", "pro", "con", "ghost_question", "source"
]

VALID_CARD_KINDS: frozenset[str] = frozenset(
    {"issue", "conclusion", "formula", "fact", "action", "option", "pro", "con", "ghost_question", "source"}
)
VALID_ORIGINS: frozenset[str] = frozenset({"body", "node_input", "reference", "ai_diverged"})
VALID_STAGES: frozenset[str] = frozenset({"committed", "candidate"})
VALID_DEV_STATUSES: frozenset[str] = frozenset(
    {"open", "investigating", "located", "verified", "pitfall"}
)
VALID_IMPORT_FORMATS: frozenset[str] = frozenset({"json", "md", "xmind", "canvas", "opml"})
VALID_EXPORT_FORMATS: frozenset[str] = frozenset(
    {"dossier", "json", "md", "xmind", "canvas", "opml", "mermaid", "svg"}
)

# ZIP / 载荷安全上限（防 ZIP 炸弹与内存耗尽）
MAX_ARCHIVE_BYTES = 16 * 1024 * 1024
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 32 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 64
MAX_IMPORT_NODES = 1200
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
    "dossier": ("text/markdown; charset=utf-8", ".dossier.md"),
    "json": ("application/json; charset=utf-8", ".pensieve-board.json"),
    "md": ("text/markdown; charset=utf-8", ".md"),
    "xmind": ("application/vnd.xmind.workbook", ".xmind"),
    "canvas": ("application/json; charset=utf-8", ".canvas"),
    "opml": ("text/xml; charset=utf-8", ".opml"),
    "mermaid": ("text/plain; charset=utf-8", ".mmd"),
    "svg": ("image/svg+xml; charset=utf-8", ".svg"),
}

_DEV_STATUS_EXPORT_LABELS: dict[str, str] = {
    "open": "🔴 待排查",
    "investigating": "🟡 排查中",
    "located": "🔵 已定位",
    "verified": "✅ 已验证",
    "pitfall": "🕳️ 踩坑点",
}

_KB_MODE_EXPORT_LABELS: dict[str, str] = {
    "context": "全局常驻",
    "sidecar": "按需旁路",
    "off": "仅存档",
}

SVG_CARD_WIDTH = 260
SVG_CARD_HEIGHT = 92
_SVG_HEADER_HEIGHT = 32
_SVG_BODY_PAD_TOP = 9
_SVG_BODY_PAD_BOTTOM = 10
_SVG_LABEL_LINE_H = 18
_SVG_NOTE_LINE_H = 16
_SVG_NOTE_GAP = 6
_SVG_TRAY_PAD_TOP = 8
_SVG_TRAY_PAD_BOTTOM = 9
_SVG_TRAY_SECTION_GAP = 7
_SVG_QUOTE_LINE_H = 15
_SVG_AI_REVIEW_LINE_H = 15
_SVG_REF_LINE_H = 16

SVG_KIND_COLORS: dict[str, tuple[str, str, str]] = {
    "issue": ("#5d50a5", "#eef0fa", "#242048"),
    "conclusion": ("#a16207", "#fef9e7", "#3b2c0a"),
    "formula": ("#0f766e", "#effcf9", "#133e3b"),
    "fact": ("#3b7a8c", "#f1f6f8", "#1a2f36"),
    "action": ("#2563eb", "#eff5ff", "#17294d"),
    "option": ("#0d9488", "#eefbf9", "#123b38"),
    "pro": ("#16a34a", "#eefcf3", "#143d24"),
    "con": ("#d97706", "#fff8eb", "#422006"),
    "source": ("#b45309", "#fef6ec", "#40220b"),
    "ghost_question": ("#7c6ec9", "#f3f1fb", "#262344"),
}

_SVG_KIND_TEXT_COLORS: dict[str, tuple[str, str]] = {
    "issue": ("#4338ca", "#c4b5fd"),
    "conclusion": ("#854d0e", "#fde047"),
    "formula": ("#115e59", "#5eead4"),
    "fact": ("#234e5c", "#7fd3ea"),
    "action": ("#1d4ed8", "#93c5fd"),
    "option": ("#0f6a61", "#5eead4"),
    "pro": ("#166534", "#86efac"),
    "con": ("#92400e", "#fcd34d"),
    "source": ("#92400e", "#fcd34d"),
    "ghost_question": ("#4c3f91", "#d8b4fe"),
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


_EMOJI_TO_KIND: dict[str, CardKind] = {
    "🎯": "issue",
    "💡": "conclusion",
    "∑": "formula",
    "📌": "fact",
    "✅": "action",
    "☑": "action",
    "☑️": "action",
    "☐": "action",
    "🔀": "option",
    "👍": "pro",
    "⚖️": "pro",
    "⚖": "pro",
    "⚠️": "con",
    "⚠": "con",
    "💭": "ghost_question",
    "📚": "source",
}

_IO_EMPTY_TAGS = frozenset(
    {"卡片", "节点", "语义卡片", "思考卡片", "内容", "条目", "标签", "card", "node", "tag", "null", "none", "n/a"}
)
_IO_TAG_WRAP = " \t\r\n[]【】「」『』（）()<>《》:：·-—_"
_IO_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\uac00-\ud7af]")
_PRIORITY_OR_CODE_BRACKET_RE = re.compile(r"^(?:[A-Za-z]{1,4}\d+(?:[.\-_/:].*)?|\d+.*)$")
_MD_META_COMMENT_RE = re.compile(r"\s*<!--\s*pensieve:([a-z0-9_=\s]+?)\s*-->\s*$", re.IGNORECASE)
_MD_META_KV_RE = re.compile(r"([a-z_]+)=([a-z_]+)", re.IGNORECASE)
_MD_NOTE_LINE_MARKER_RE = re.compile(r"\s*<!--\s*pensieve:note\s*-->\s*$", re.IGNORECASE)
_MD_AI_REVIEW_LINE_MARKER_RE = re.compile(r"\s*<!--\s*pensieve:ai_review\s*-->\s*$", re.IGNORECASE)
_AI_REVIEW_PREFIX_RE = re.compile(
    r"^(?:💡\s*)?(?:AI\s*(?:评价|审视|点评)|评价)\s*[:：]\s*",
    re.IGNORECASE,
)
_MD_AI_REVIEW_QUOTE_RE = re.compile(
    r"^(?:💡\s*)?(?:AI\s*(?:评价|审视|点评)|评价)\s*[:：]\s*(.+)$",
    re.IGNORECASE,
)
_NOTE_LATEX_BLOCK_RE = re.compile(r"^(?:公式\s*[:：]\s*)?\$\$([\s\S]+?)\$\$$")
_NOTE_AI_REVIEW_BLOCK_RE = re.compile(
    r"^(?:>\s*)?(?:💡\s*)?(?:AI\s*(?:评价|审视|点评))\s*[:：]\s*([\s\S]+)$",
    re.IGNORECASE,
)
_MD_REF_EDGE_LINE_RE = re.compile(r"^[-*+]\s+(.+?)\s+—\(([^()\n]+)\)→\s+(.+)$")


def _clean_ai_review_text(raw: Any) -> str:
    """规范化 AI 评价文本并循环剥离重复前导 ``AI 评价：``，防止往返导出叠加前缀。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    while True:
        stripped = _AI_REVIEW_PREFIX_RE.sub("", text, count=1).strip()
        if stripped == text:
            break
        text = stripped
    return text


def _strip_markdown_meta_comment(raw: str) -> tuple[str, CardKind | None, str | None]:
    match = _MD_META_COMMENT_RE.search(raw)
    if not match:
        return raw, None, None
    pairs = _MD_META_KV_RE.findall(match.group(1))
    if not pairs:
        return raw, None, None
    explicit_kind: CardKind | None = None
    explicit_dev_status: str | None = None
    for key_raw, val_raw in pairs:
        key = key_raw.strip().lower()
        val = val_raw.strip().lower()
        if key == "kind" and val in VALID_CARD_KINDS:
            explicit_kind = val  # type: ignore[assignment]
        elif key == "dev_status" and val in VALID_DEV_STATUSES:
            explicit_dev_status = val
    cleaned = raw[: match.start()].rstrip()
    return cleaned, explicit_kind, explicit_dev_status


def _split_note_fields_for_export(node: dict[str, Any]) -> tuple[str, str, str]:
    raw_note = str(node.get("note") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    raw_latex = _clean_latex(node.get("latex"))
    ai_review_clean = _clean_ai_review_text(node.get("ai_review"))
    return raw_note, raw_latex, ai_review_clean


def _apply_explicit_kind(
    parsed_kind: CardKind,
    custom_tag: str | None,
    custom_icon: str | None,
    explicit_kind: CardKind | None,
) -> tuple[CardKind, str | None, str | None]:
    if explicit_kind is None:
        return parsed_kind, custom_tag, custom_icon
    next_tag = None if custom_tag and custom_tag == KIND_TAG_BY_KIND.get(explicit_kind) else custom_tag
    next_icon = None if custom_icon and custom_icon == KIND_EMOJI_BY_KIND.get(explicit_kind) else custom_icon
    return explicit_kind, next_tag, next_icon


def _has_pensieve_card_prefix(raw_heading_content: str) -> bool:
    """判断标题文本是否携带 Pensieve 导出的结构化语义前缀（图标、标准标签或 pensieve 元数据注释）。"""
    cleaned, explicit_kind, explicit_dev_status = _strip_markdown_meta_comment(raw_heading_content)
    if explicit_kind is not None or explicit_dev_status is not None:
        return True
    text = cleaned.strip()
    if not text:
        return False
    checkbox_match = re.match(r"^\[(?: |x|X)\]\s+(.*)$", text)
    if checkbox_match:
        text = checkbox_match.group(1).strip()
    lead_icon = _clean_io_icon(text)
    if lead_icon and text.startswith(lead_icon):
        after_icon = text[len(lead_icon) :]
        if after_icon and (after_icon[0].isspace() or after_icon[0] in "[【"):
            return True
    bracket_match = re.match(r"^[\[\【]\s*([^\]\】\n]{1,16}?)\s*[\]\】]\s*(.+)$", text)
    if bracket_match and bracket_match.group(1).strip().lower() in _TAG_TO_KIND:
        return True
    return False


def _extract_note_latex_and_ai_review(raw_text: str | None) -> tuple[str | None, str | None, str | None]:
    """从 XMind / OPML / Canvas 段落文本中分离独立 ``公式：$$...$$`` 与 ``AI 评价：...`` 块，保留真实备注。"""
    normalized = (raw_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return None, None, None
    blocks = [blk.strip() for blk in re.split(r"\n\s*\n", normalized) if blk.strip()]
    note_parts: list[str] = []
    extracted_latex: str | None = None
    extracted_ai_review: str | None = None

    for block in blocks:
        if extracted_latex is None:
            latex_match = _NOTE_LATEX_BLOCK_RE.match(block)
            if latex_match:
                cleaned = _clean_latex(latex_match.group(1))
                if cleaned:
                    extracted_latex = cleaned
                    continue
        if extracted_ai_review is None:
            ai_match = _NOTE_AI_REVIEW_BLOCK_RE.match(block)
            if ai_match:
                raw_lines = ai_match.group(1).splitlines()
                unquoted = [
                    re.sub(r"^>\s?", "", ln).strip() if idx > 0 else ln.strip()
                    for idx, ln in enumerate(raw_lines)
                ]
                cleaned_review = _clean_ai_review_text("\n".join(ln for ln in unquoted if ln))
                if cleaned_review:
                    extracted_ai_review = cleaned_review
                    continue
        note_parts.append(block)

    note_out = "\n\n".join(note_parts).strip() or None
    return note_out, extracted_latex, extracted_ai_review


def _clean_io_icon(value: Any) -> str:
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
    if not cluster or len(cluster) > MAX_ICON_CHARS or _IO_CJK_RE.search(cluster):
        return ""
    if "\u20e3" not in cluster and any(0x21 <= ord(ch) <= 0x7E for ch in cluster):
        return ""
    if all(unicodedata.category(ch).startswith("C") for ch in cluster):
        return ""
    return cluster


def _clean_io_tag(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = re.sub(r"\s+", " ", value.strip()).strip(_IO_TAG_WRAP)
    if not text:
        return ""
    lead_icon = _clean_io_icon(text)
    if lead_icon and text.startswith(lead_icon):
        rest = text[len(lead_icon) :].strip(_IO_TAG_WRAP)
        if not rest:
            return ""
        text = rest
    chars = [
        ch
        for ch in text
        if unicodedata.category(ch).startswith(("L", "N")) or ch in (" ", "-", "/", "+", "&", "·")
    ]
    cleaned = re.sub(r"\s+", " ", "".join(chars)).strip(" -/+&·")[:MAX_TAG_CHARS].strip()
    if not cleaned or cleaned.lower() in _IO_EMPTY_TAGS:
        return ""
    return cleaned


def _resolve_node_tag(node: dict[str, Any]) -> str:
    custom = _clean_io_tag(node.get("tag"))
    if custom:
        return custom
    kind = str(node.get("kind") or "fact")
    return KIND_TAG_BY_KIND.get(kind, kind)


def _resolve_node_emoji(node: dict[str, Any]) -> str:
    custom = _clean_io_icon(node.get("icon"))
    if custom:
        return custom
    kind = str(node.get("kind") or "fact")
    return KIND_EMOJI_BY_KIND.get(kind, "")


def _parse_card_prefix_from_text(
    raw: str,
    *,
    default: CardKind,
) -> tuple[CardKind, str, str | None, str | None]:
    """从文本前缀解析 (kind, clean_label, custom_tag, custom_icon)，支持标准与自定义动态标签往返。"""
    text = raw.strip()
    if not text:
        return default, "", None, None

    kind: CardKind = default
    # 1) Markdown checkbox: [ ] / [x]
    checkbox_match = re.match(r"^\[(?: |x|X)\]\s+(.*)$", text)
    if checkbox_match:
        kind = "action"
        text = checkbox_match.group(1).strip()

    # 2) Obsidian Canvas 导出的粗体头部: **emoji [tag]** label
    bold_head = re.match(r"^\*\*([^*\n]{1,32})\*\*\s+(.+)$", text)
    if bold_head:
        text = f"{bold_head.group(1).strip()} {bold_head.group(2).strip()}"

    # 3) 提取可选前导视觉图标
    parsed_icon: str | None = None
    lead_icon = _clean_io_icon(text)
    if lead_icon and text.startswith(lead_icon):
        after_icon = text[len(lead_icon) :]
        if after_icon and (after_icon[0].isspace() or after_icon[0] in "[【"):
            parsed_icon = lead_icon
            if lead_icon in _EMOJI_TO_KIND and kind == default and checkbox_match is None:
                kind = _EMOJI_TO_KIND[lead_icon]
            text = after_icon.strip()

    # 4) 提取可选 [标签]（防误伤 [0,0] 等纯数字/坐标括号）
    parsed_tag: str | None = None
    bracket_match = re.match(r"^[\[\【]\s*([^\]\】\n]{1,16}?)\s*[\]\】]\s*(.+)$", text)
    if bracket_match:
        raw_bracket = bracket_match.group(1).strip()
        rest_label = bracket_match.group(2).strip()
        lower_key = raw_bracket.lower()
        if lower_key in _TAG_TO_KIND:
            kind = _TAG_TO_KIND[lower_key]
            text = rest_label or text
        elif (
            "," not in raw_bracket
            and ";" not in raw_bracket
            and "=" not in raw_bracket
            and any(unicodedata.category(ch).startswith("L") for ch in raw_bracket)
            and not _PRIORITY_OR_CODE_BRACKET_RE.match(raw_bracket)
        ):
            cleaned_tag = _clean_io_tag(raw_bracket)
            if cleaned_tag and (
                parsed_icon is not None
                or (
                    len(cleaned_tag) >= 2
                    and bool(_IO_CJK_RE.search(raw_bracket))
                )
            ):
                parsed_tag = cleaned_tag
                text = rest_label or text

    # 5) 兜底兼容既有正则前缀
    if parsed_icon is None and parsed_tag is None:
        for pattern, pat_kind in _KIND_FROM_LABEL_PREFIX:
            if pattern.match(text):
                stripped = pattern.sub("", text, count=1).strip()
                return pat_kind, stripped or text, None, None

    if parsed_tag and parsed_tag == KIND_TAG_BY_KIND.get(kind):
        parsed_tag = None
    if parsed_icon and parsed_icon == KIND_EMOJI_BY_KIND.get(kind):
        parsed_icon = None
    return kind, text or raw.strip(), parsed_tag, parsed_icon


def _parse_kind_from_text(raw: str, *, default: CardKind) -> tuple[CardKind, str]:
    kind, clean_label, _tag, _icon = _parse_card_prefix_from_text(raw, default=default)
    return kind, clean_label


def _kind_from_labels(labels: list[str] | None, *, default: CardKind) -> CardKind:
    if not labels:
        return default
    for raw in labels:
        key = str(raw).strip().lower()
        if key in _TAG_TO_KIND:
            return _TAG_TO_KIND[key]
    return default


def _custom_tag_from_labels(labels: list[str] | None, *, kind: CardKind) -> str | None:
    if not labels:
        return None
    for raw in labels:
        text = str(raw).strip()
        if not text or text.lower() in _TAG_TO_KIND:
            continue
        cleaned = _clean_io_tag(text)
        if cleaned and cleaned != KIND_TAG_BY_KIND.get(kind):
            return cleaned
    return None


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
    tag: str | None = None,
    icon: str | None = None,
    note: str | None = None,
    ai_review: str | None = None,
    latex: str | None = None,
    pinned: bool = False,
    x: float | None = None,
    y: float | None = None,
    origin: str = "node_input",
    stage: str = "committed",
    dev_status: str | None = None,
) -> dict[str, Any]:
    node: dict[str, Any] = {
        "id": node_id[:MAX_NODE_ID_CHARS],
        "kind": kind if kind in VALID_CARD_KINDS else "fact",
        "label": _truncate(label or "未命名节点", MAX_LABEL_CHARS),
        "parent_id": parent_id[:MAX_NODE_ID_CHARS] if parent_id else None,
        "origin": origin if origin in VALID_ORIGINS else "node_input",
        "stage": stage if stage in VALID_STAGES else "committed",
    }
    cleaned_dev_status = dev_status.strip() if isinstance(dev_status, str) else ""
    if cleaned_dev_status in VALID_DEV_STATUSES:
        node["dev_status"] = cleaned_dev_status
    cleaned_tag = _clean_io_tag(tag)
    if cleaned_tag:
        node["tag"] = cleaned_tag
    cleaned_icon = _clean_io_icon(icon)
    if cleaned_icon:
        node["icon"] = cleaned_icon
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
            tag=str(item.get("tag") or "") or None,
            icon=str(item.get("icon") or "") or None,
            note=str(item.get("note") or "") or None,
            ai_review=str(item.get("ai_review") or "") or None,
            latex=str(item.get("latex") or "") or None,
            pinned=bool(item.get("pinned")),
            x=float(item["x"]) if _is_finite_number(item.get("x")) else None,
            y=float(item["y"]) if _is_finite_number(item.get("y")) else None,
            origin=raw_origin,
            stage=raw_stage,
            dev_status=str(item.get("dev_status") or "").strip() or None,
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
    in_body_snapshot = False
    saw_body_snapshot = False
    snapshot_body_lines: list[str] = []
    in_ref_section = False
    ref_edge_specs: list[tuple[str, str, str]] = []
    in_ai_review_quote = False
    pending_note_blank_lines = 0
    inferred_title: str | None = None

    def _append_note_line(line_text: str) -> None:
        nonlocal pending_note_blank_lines
        if last_node is None:
            return
        existing_note = last_node.get("note") or ""
        sep = "\n" * (1 + pending_note_blank_lines) if existing_note else ""
        pending_note_blank_lines = 0
        last_node["note"] = _truncate(f"{existing_note}{sep}{line_text}", MAX_NOTE_CHARS)

    for line_idx, raw_line in enumerate(lines):
        if in_body_snapshot:
            snapshot_body_lines.append(raw_line)
            continue

        stripped = raw_line.strip()
        if not in_math_block and stripped.startswith("```"):
            in_ai_review_quote = False
            pending_note_blank_lines = 0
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
            in_ai_review_quote = False
            pending_note_blank_lines = 0
            if in_math_block:
                if last_node is not None and not last_node.get("latex") and math_buffer:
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
            in_ai_review_quote = False
            pending_note_blank_lines = 0
            continue

        if in_ref_section:
            if not re.match(r"^(#{1,6})\s+", stripped):
                ref_match = _MD_REF_EDGE_LINE_RE.match(stripped)
                if ref_match:
                    ref_edge_specs.append(
                        (ref_match.group(1).strip(), ref_match.group(2).strip(), ref_match.group(3).strip())
                    )
                continue
            in_ref_section = False

        # 独立块公式 $$...$$ 归入上一节点的 latex（若为 formula 或尚未填公式）
        inline_math_block = re.match(r"^\$\$(.+?)\$\$$", stripped)
        if inline_math_block and last_node is not None and not last_node.get("latex"):
            in_ai_review_quote = False
            pending_note_blank_lines = 0
            expr = _clean_latex(inline_math_block.group(1))
            if expr:
                last_node["latex"] = expr
            continue

        # 跳过纯水平分隔线或表格分隔行
        if re.match(r"^(?:---+|\*\*\*+|___+)$", stripped):
            in_ai_review_quote = False
            pending_note_blank_lines = 0
            continue

        # 引用块归入上一节点的 ai_review 或 note（优先识别显式 pensieve:note / pensieve:ai_review 行标记）
        quote_match = re.match(r"^>\s*(.*)$", stripped)
        if quote_match and last_node is not None:
            qtext = quote_match.group(1).strip()
            if _MD_NOTE_LINE_MARKER_RE.search(qtext):
                clean_qtext = _MD_NOTE_LINE_MARKER_RE.sub("", qtext, count=1).rstrip()
                _append_note_line(clean_qtext)
                in_ai_review_quote = False
                continue
            if _MD_AI_REVIEW_LINE_MARKER_RE.search(qtext):
                marked_review = _MD_AI_REVIEW_LINE_MARKER_RE.sub("", qtext, count=1).strip()
                cleaned_review = _clean_ai_review_text(marked_review)
                pending_note_blank_lines = 0
                if cleaned_review:
                    last_node["ai_review"] = _truncate(cleaned_review, MAX_AI_REVIEW_CHARS)
                    in_ai_review_quote = True
                continue
            if not qtext:
                if not in_ai_review_quote and last_node.get("note"):
                    pending_note_blank_lines += 1
                continue
            ai_match = _MD_AI_REVIEW_QUOTE_RE.match(qtext)
            if ai_match:
                cleaned_review = _clean_ai_review_text(ai_match.group(1))
                pending_note_blank_lines = 0
                if cleaned_review:
                    last_node["ai_review"] = _truncate(cleaned_review, MAX_AI_REVIEW_CHARS)
                    in_ai_review_quote = True
            elif in_ai_review_quote:
                existing_review = last_node.get("ai_review") or ""
                last_node["ai_review"] = _truncate(
                    (existing_review + "\n" if existing_review else "") + qtext,
                    MAX_AI_REVIEW_CHARS,
                )
            else:
                _append_note_line(qtext)
            continue

        in_ai_review_quote = False
        pending_note_blank_lines = 0

        # Markdown 标题
        heading_match = re.match(r"^(#{1,6})\s+(.+)$", stripped)
        if heading_match:
            depth = len(heading_match.group(1))
            raw_content = heading_match.group(2).strip()
            if depth == 2 and raw_content == "原始正文快照":
                in_body_snapshot = True
                saw_body_snapshot = True
                continue
            if depth == 2 and raw_content == "跨分支关联":
                in_ref_section = True
                continue
            content, explicit_kind, explicit_dev_status = _strip_markdown_meta_comment(raw_content)
            # 识别 export_markdown 生成的顶层 `# {title}` 文档标题封装，避免往返多出幽灵根节点
            if (
                not nodes
                and depth == 1
                and explicit_kind is None
                and explicit_dev_status is None
                and not _has_pensieve_card_prefix(content)
            ):
                next_non_empty = next(
                    (ln.strip() for ln in lines[line_idx + 1 :] if ln.strip()),
                    "",
                )
                next_h2 = re.match(r"^##\s+(.+)$", next_non_empty)
                if next_h2 and _has_pensieve_card_prefix(next_h2.group(1).strip()):
                    inferred_title = _truncate(content.strip(), 120)
                    continue
            while stack and stack[-1][0] >= depth:
                stack.pop()
            parent_id = stack[-1][1] if stack else None
            default_kind: CardKind = "issue" if parent_id is None else "fact"
            kind, clean_label, custom_tag, custom_icon = _parse_card_prefix_from_text(content, default=default_kind)
            kind, custom_tag, custom_icon = _apply_explicit_kind(kind, custom_tag, custom_icon, explicit_kind)
            if inferred_title is None and depth == 1:
                inferred_title = _truncate(clean_label, 120)
            nid = _dedupe_node_id(None, seen_ids, "m")
            node = _make_node(
                nid,
                kind,
                clean_label,
                parent_id,
                tag=custom_tag,
                icon=custom_icon,
                origin="node_input",
                stage="committed",
                dev_status=explicit_dev_status,
            )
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
            content, explicit_kind, explicit_dev_status = _strip_markdown_meta_comment(list_match.group(2).strip())
            while stack and stack[-1][0] >= depth:
                stack.pop()
            parent_id = stack[-1][1] if stack else None
            default_kind = "issue" if parent_id is None else "fact"
            kind, clean_label, custom_tag, custom_icon = _parse_card_prefix_from_text(content, default=default_kind)
            kind, custom_tag, custom_icon = _apply_explicit_kind(kind, custom_tag, custom_icon, explicit_kind)
            nid = _dedupe_node_id(None, seen_ids, "m")
            node = _make_node(
                nid,
                kind,
                clean_label,
                parent_id,
                tag=custom_tag,
                icon=custom_icon,
                origin="node_input",
                stage="committed",
                dev_status=explicit_dev_status,
            )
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

    if ref_edge_specs:
        id_by_label: dict[str, str] = {}
        for n in nodes:
            id_by_label.setdefault(n["label"], n["id"])
        for src_label, rel, dst_label in ref_edge_specs:
            src_id = id_by_label.get(src_label)
            dst_id = id_by_label.get(dst_label)
            if src_id and dst_id and src_id != dst_id:
                edges.append(_make_edge(src_id, dst_id, rel, edge_kind="reference_link"))

    body_out = (
        "\n".join(snapshot_body_lines).strip()[:MAX_BODY_CHARS]
        if saw_body_snapshot
        else text[:MAX_BODY_CHARS]
    )

    return ImportedBoard(
        title=inferred_title or fallback_title,
        body=body_out,
        graph=_enforce_single_tree_parent(nodes, edges),
        source_format="md",
        suggest_ai_extract=is_non_tree_report(body_out if saw_body_snapshot else text),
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
        str_labels = [str(x) for x in labels]
        default_kind: CardKind = "issue" if depth == 0 else "fact"
        kind = _kind_from_labels(str_labels, default=default_kind)
        has_structured_labels = any(x.strip().lower() in _TAG_TO_KIND for x in str_labels)
        if has_structured_labels:
            clean_label = raw_title
            text_icon: str | None = None
            lead_icon = _clean_io_icon(raw_title)
            if lead_icon and raw_title.startswith(lead_icon):
                after_icon = raw_title[len(lead_icon) :]
                if after_icon and after_icon[0].isspace():
                    clean_label = after_icon.strip() or raw_title
                    if lead_icon != KIND_EMOJI_BY_KIND.get(kind):
                        text_icon = lead_icon
            custom_tag = _custom_tag_from_labels(str_labels, kind=kind)
        else:
            kind, clean_label, text_tag, text_icon = _parse_card_prefix_from_text(raw_title, default=kind)
            custom_tag = text_tag or _custom_tag_from_labels(str_labels, kind=kind)

        if topic.get("pensieve_structured_notes") is True:
            note = str(topic.get("pensieve_note") or "").strip() or None
            extracted_latex = _clean_latex(str(topic.get("pensieve_latex") or "")) or None
            extracted_ai_review = _clean_ai_review_text(topic.get("pensieve_ai_review")) or None
        else:
            raw_note: str | None = None
            notes_obj = topic.get("notes")
            if isinstance(notes_obj, dict):
                plain = notes_obj.get("plain")
                if isinstance(plain, dict) and plain.get("content"):
                    raw_note = str(plain["content"])
                elif notes_obj.get("realHTML") and isinstance(notes_obj["realHTML"], dict):
                    raw_html = str(notes_obj["realHTML"].get("content") or "")
                    raw_note = re.sub(r"<[^>]+>", "", raw_html)
            note, extracted_latex, extracted_ai_review = _extract_note_latex_and_ai_review(raw_note)

        raw_dev_status = str(topic.get("pensieve_dev_status") or "").strip().lower()
        explicit_dev_status = raw_dev_status if raw_dev_status in VALID_DEV_STATUSES else None

        nodes.append(
            _make_node(
                nid,
                kind,
                clean_label,
                parent_id,
                tag=custom_tag,
                icon=text_icon,
                note=note,
                ai_review=extracted_ai_review,
                latex=extracted_latex,
                origin="node_input",
                stage="committed",
                dev_status=explicit_dev_status,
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
            if root.get("pensieve_virtual_root") is True:
                children = root.get("children")
                if isinstance(children, dict):
                    for group_key in ("detached", "attached"):
                        items = children.get(group_key)
                        if isinstance(items, list):
                            for child in items:
                                if isinstance(child, dict):
                                    _walk_topic(child, None, 0)
            else:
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

        raw_norm = raw_content.replace("\r\n", "\n").replace("\r", "\n")
        raw_lines = raw_norm.split("\n")
        first_idx = next((i for i, ln in enumerate(raw_lines) if ln.strip()), None)
        if first_idx is None:
            head = "未命名卡片"
            rest_text = ""
        else:
            head = raw_lines[first_idx].strip()
            rest_text = "\n".join(raw_lines[first_idx + 1 :])
        head = re.sub(r"^#{1,6}\s+", "", head)
        if item.get("pensieve_structured_notes") is True:
            note = str(item.get("pensieve_note") or "").strip() or None
            extracted_latex = _clean_latex(str(item.get("pensieve_latex") or "")) or None
            extracted_ai_review = _clean_ai_review_text(item.get("pensieve_ai_review")) or None
        else:
            note, extracted_latex, extracted_ai_review = _extract_note_latex_and_ai_review(rest_text)
        kind, clean_label, custom_tag, custom_icon = _parse_card_prefix_from_text(head, default=default_kind)
        raw_canvas_kind = str(item.get("pensieve_kind") or "").strip().lower()
        explicit_canvas_kind: CardKind | None = (
            raw_canvas_kind if raw_canvas_kind in VALID_CARD_KINDS else None  # type: ignore[assignment]
        )
        kind, custom_tag, custom_icon = _apply_explicit_kind(kind, custom_tag, custom_icon, explicit_canvas_kind)
        raw_canvas_dev_status = str(item.get("pensieve_dev_status") or "").strip().lower()
        explicit_canvas_dev_status = (
            raw_canvas_dev_status if raw_canvas_dev_status in VALID_DEV_STATUSES else None
        )

        x = float(item["x"]) if _is_finite_number(item.get("x")) else None
        y = float(item["y"]) if _is_finite_number(item.get("y")) else None
        node = _make_node(
            nid,
            kind,
            clean_label,
            None,
            tag=custom_tag,
            icon=custom_icon,
            note=note,
            ai_review=extracted_ai_review,
            latex=extracted_latex,
            pinned=x is not None and y is not None,
            x=x,
            y=y,
            origin="node_input",
            stage="committed",
            dev_status=explicit_canvas_dev_status,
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
    id_map: dict[str, str] = {}
    id_ref_edges: list[tuple[str, str, str]] = []
    label_ref_edges: list[tuple[str, str, str]] = []

    def _walk_outline(el: ET.Element, parent_id: str | None, depth: int) -> None:
        if len(nodes) >= MAX_IMPORT_NODES:
            return
        if el.attrib.get("_pensieve_section") == "reference_links":
            for ref_el in el.findall("./outline"):
                src_raw = (ref_el.attrib.get("_from") or "").strip()
                dst_raw = (ref_el.attrib.get("_to") or "").strip()
                rel_raw = (ref_el.attrib.get("_relation") or "关联引用").strip()
                if src_raw and dst_raw:
                    id_ref_edges.append((src_raw, dst_raw, rel_raw))
                    continue
                ref_text = (ref_el.attrib.get("text") or "").strip()
                ref_match = _MD_REF_EDGE_LINE_RE.match(f"- {ref_text}")
                if ref_match:
                    label_ref_edges.append(
                        (ref_match.group(1).strip(), ref_match.group(3).strip(), ref_match.group(2).strip())
                    )
            return
        raw_text_attr = (el.attrib.get("text") or el.attrib.get("title") or "").strip()
        note_attr = (el.attrib.get("_note") or el.attrib.get("note") or "").strip() or None
        raw_opml_kind = (el.attrib.get("_kind") or el.attrib.get("pensieve_kind") or "").strip().lower()
        explicit_opml_kind: CardKind | None = (
            raw_opml_kind if raw_opml_kind in VALID_CARD_KINDS else None  # type: ignore[assignment]
        )
        raw_opml_dev_status = (
            el.attrib.get("_dev_status") or el.attrib.get("pensieve_dev_status") or ""
        ).strip().lower()
        explicit_opml_dev_status = (
            raw_opml_dev_status if raw_opml_dev_status in VALID_DEV_STATUSES else None
        )
        if raw_text_attr:
            default_kind: CardKind = "issue" if depth == 0 else "fact"
            kind, clean_label, custom_tag, custom_icon = _parse_card_prefix_from_text(raw_text_attr, default=default_kind)
            kind, custom_tag, custom_icon = _apply_explicit_kind(kind, custom_tag, custom_icon, explicit_opml_kind)
            if el.attrib.get("_pensieve_structured_notes") == "1":
                note = (el.attrib.get("_raw_note") or "").strip() or None
                extracted_latex = _clean_latex(el.attrib.get("_latex")) or None
                extracted_ai_review = _clean_ai_review_text(el.attrib.get("_ai_review")) or None
            else:
                note, extracted_latex, extracted_ai_review = _extract_note_latex_and_ai_review(note_attr)
            orig_id = (el.attrib.get("id") or "").strip()
            nid = _dedupe_node_id(orig_id, seen, "o")
            if orig_id:
                id_map[orig_id] = nid
            nodes.append(
                _make_node(
                    nid,
                    kind,
                    clean_label,
                    parent_id,
                    tag=custom_tag,
                    icon=custom_icon,
                    note=note,
                    ai_review=extracted_ai_review,
                    latex=extracted_latex,
                    origin="node_input",
                    dev_status=explicit_opml_dev_status,
                )
            )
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

    for src_raw, dst_raw, rel in id_ref_edges:
        src_id = id_map.get(src_raw)
        dst_id = id_map.get(dst_raw)
        if src_id and dst_id and src_id != dst_id:
            edges.append(_make_edge(src_id, dst_id, rel, edge_kind="reference_link"))
    if label_ref_edges:
        id_by_label: dict[str, str] = {}
        for n in nodes:
            id_by_label.setdefault(n["label"], n["id"])
        for src_label, dst_label, rel in label_ref_edges:
            src_id = id_by_label.get(src_label)
            dst_id = id_by_label.get(dst_label)
            if src_id and dst_id and src_id != dst_id:
                edges.append(_make_edge(src_id, dst_id, rel, edge_kind="reference_link"))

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
        tag = _resolve_node_tag(node)
        emoji = _resolve_node_emoji(node)
        label = str(node.get("label") or "").strip()
        prefix = f"{emoji} [{tag}] " if emoji else f"[{tag}] "
        if kind == "action":
            marker = "- [ ] "
        else:
            marker = "- "

        if tag.lower() in _TAG_TO_KIND:
            inferred_kind: str = _TAG_TO_KIND[tag.lower()]
        elif emoji in _EMOJI_TO_KIND:
            inferred_kind = _EMOJI_TO_KIND[emoji]
        elif kind == "action" and depth > 1:
            inferred_kind = "action"
        else:
            inferred_kind = "issue" if depth == 0 else "fact"
        meta_parts: list[str] = []
        if kind in VALID_CARD_KINDS and inferred_kind != kind:
            meta_parts.append(f"kind={kind}")
        dev_status = str(node.get("dev_status") or "").strip()
        if dev_status in VALID_DEV_STATUSES:
            meta_parts.append(f"dev_status={dev_status}")
        meta_comment = f" <!-- pensieve:{' '.join(meta_parts)} -->" if meta_parts else ""

        if depth <= 1:
            heading_level = min(6, depth + 2)
            lines.append(f"{'#' * heading_level} {prefix}{label}{meta_comment}")
        else:
            indent = "  " * (depth - 2)
            lines.append(f"{indent}{marker}{prefix}{label}{meta_comment}")

        note, latex, ai_review = _split_note_fields_for_export(node)
        if latex:
            math_indent = "  " * max(0, depth - 1) if depth > 1 else ""
            lines.append(f"{math_indent}$$\n{math_indent}{latex}\n{math_indent}$$")

        if note:
            quote_indent = "  " * max(0, depth - 1) if depth > 1 else ""
            for nl in note.splitlines():
                stripped_nl = nl.strip()
                if not stripped_nl:
                    lines.append(f"{quote_indent}>")
                elif (
                    _MD_NOTE_LINE_MARKER_RE.search(stripped_nl)
                    or _MD_AI_REVIEW_LINE_MARKER_RE.search(stripped_nl)
                    or _AI_REVIEW_PREFIX_RE.match(stripped_nl)
                    or _MD_AI_REVIEW_QUOTE_RE.match(stripped_nl)
                ):
                    lines.append(f"{quote_indent}> {stripped_nl} <!-- pensieve:note -->")
                else:
                    lines.append(f"{quote_indent}> {stripped_nl}")

        if ai_review:
            quote_indent = "  " * max(0, depth - 1) if depth > 1 else ""
            for r_idx, rl in enumerate(ln.strip() for ln in ai_review.splitlines() if ln.strip()):
                if r_idx == 0:
                    lines.append(f"{quote_indent}> 💡 AI 评价：{rl} <!-- pensieve:ai_review -->")
                else:
                    lines.append(f"{quote_indent}> {rl}")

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


def _first_non_empty_note_line(raw: Any, limit: int = 80) -> str:
    if not raw:
        return ""
    for line in str(raw).splitlines():
        stripped = line.strip()
        if stripped:
            return stripped[:limit]
    return ""


def _format_inline_code(text: str) -> str:
    runs = re.findall(r"`+", text)
    fence_len = max((len(r) for r in runs), default=0) + 1
    fence = "`" * fence_len
    if text.startswith("`") or text.endswith("`") or (text.startswith(" ") and text.endswith(" ")):
        return f"{fence} {text} {fence}"
    return f"{fence}{text}{fence}"


def export_research_dossier(
    *,
    title: str,
    body: str,
    graph: dict[str, Any],
    references: list[dict[str, Any]] | None = None,
    mood: str | None = None,
    energy: str | None = None,
    include_candidates: bool = False,
) -> bytes:
    """导出出版级研究与排障汇编报告（.dossier.md）。

    单遍 O(V+E) 拓扑聚合：
    1. 自动提炼「核心结论与公式速览」及「待闭环议题与行动/踩坑清单」；
    2. 严格区分个人论证结论与外部参考文献，将挂载文献（thinking_node_references / source 节点）
       与原文码点切片（node.evidence）统一生成标准 GFM 脚注（[^ref-k] / [^ev-k]）。
    """
    nodes, tree_edges, ref_edges = _filter_graph_for_export(
        graph, include_candidates=include_candidates
    )
    roots, children_map = _build_children_index(nodes)
    node_by_id: dict[str, dict[str, Any]] = {str(n["id"]): n for n in nodes}

    downstream: dict[str, list[str]] = {}
    for n in nodes:
        pid = str(n.get("parent_id") or "")
        nid = str(n["id"])
        if pid and pid in node_by_id and pid != nid:
            downstream.setdefault(pid, []).append(nid)
    for e in tree_edges + ref_edges:
        src = str(e.get("from") or "")
        dst = str(e.get("to") or "")
        if src in node_by_id and dst in node_by_id and src != dst:
            downstream.setdefault(src, []).append(dst)

    # 1. O(V+E) 拓扑判定未闭环议题（下游子树中不存在已确认的 conclusion 或 action）
    open_issue_ids: set[str] = set()
    for n in nodes:
        if n.get("stage") == "candidate" or str(n.get("kind") or "") != "issue":
            continue
        start_id = str(n["id"])
        visited: set[str] = {start_id}
        stack: list[str] = list(downstream.get(start_id, ()))
        resolved = False
        while stack:
            curr_id = stack.pop()
            if curr_id in visited:
                continue
            visited.add(curr_id)
            curr = node_by_id.get(curr_id)
            if curr is None:
                continue
            if curr.get("stage") != "candidate" and str(curr.get("kind") or "") in (
                "conclusion",
                "action",
            ):
                resolved = True
                break
            for nxt in downstream.get(curr_id, ()):
                if nxt not in visited:
                    stack.append(nxt)
        if not resolved:
            open_issue_ids.add(start_id)

    # 2. 构建去重后的文献脚注与原文证据切片脚注索引
    footnote_defs: list[tuple[str, str]] = []
    node_footnotes: dict[str, list[str]] = {}
    ref_fn_by_key: dict[tuple[str, str], str] = {}
    distinct_ref_docs: set[str] = set()
    ref_counter = 0
    ev_counter = 0

    for ref in references or []:
        if not isinstance(ref, dict):
            continue
        nid = str(ref.get("node_id") or "").strip()
        if not nid or nid not in node_by_id:
            continue
        doc_id = str(ref.get("doc_id") or "").strip()
        doc_title = " ".join(str(ref.get("title") or doc_id or "参考文献").split())
        quote_raw = " ".join(str(ref.get("anchor_quote") or "").split())
        kb_mode = _KB_MODE_EXPORT_LABELS.get(str(ref.get("kb_mode") or "context"), "资料库")
        distinct_ref_docs.add(doc_id or doc_title)
        dedup_key = (doc_id or doc_title, quote_raw[:160])
        fn_id = ref_fn_by_key.get(dedup_key)
        if fn_id is None:
            ref_counter += 1
            fn_id = f"ref-{ref_counter}"
            ref_fn_by_key[dedup_key] = fn_id
            desc = f"**《{doc_title}》**（{kb_mode}）"
            if quote_raw:
                desc += f" — 原文摘录：“{_truncate(quote_raw, 180)}”"
            footnote_defs.append((fn_id, desc))
        bucket = node_footnotes.setdefault(nid, [])
        if fn_id not in bucket:
            bucket.append(fn_id)

    for n in nodes:
        nid = str(n["id"])
        kind = str(n.get("kind") or "fact")
        if kind == "source":
            src_title = " ".join(str(n.get("label") or "外部参考文献").split())
            distinct_ref_docs.add(f"src:{src_title}")
            dedup_key = (f"src:{src_title}", str(n.get("note") or "")[:120])
            if dedup_key not in ref_fn_by_key:
                ref_counter += 1
                fn_id = f"ref-{ref_counter}"
                ref_fn_by_key[dedup_key] = fn_id
                note_excerpt = " ".join(str(n.get("note") or "").split())
                desc = f"**《{src_title}》**（文献源节点）"
                if note_excerpt:
                    desc += f" — “{_truncate(note_excerpt, 160)}”"
                footnote_defs.append((fn_id, desc))
            else:
                fn_id = ref_fn_by_key[dedup_key]
            bucket = node_footnotes.setdefault(nid, [])
            if fn_id not in bucket:
                bucket.append(fn_id)

        ev = n.get("evidence")
        if isinstance(ev, dict) and isinstance(ev.get("quote"), str) and ev["quote"].strip():
            ev_quote = " ".join(ev["quote"].split())
            start = ev.get("start")
            end = ev.get("end")
            src_type = str(ev.get("source_type") or "diary_body")
            if src_type == "inbox_doc":
                src_label = "挂载文献切片"
            elif src_type == "node_note":
                src_label = "卡片备注切片"
            else:
                src_label = "思考原文锚点"
            span_txt = (
                f" `[{start}..{end})`"
                if isinstance(start, int) and isinstance(end, int)
                else ""
            )
            ev_counter += 1
            fn_id = f"ev-{ev_counter}"
            footnote_defs.append((fn_id, f"{src_label}{span_txt} — “{_truncate(ev_quote, 180)}”"))
            node_footnotes.setdefault(nid, []).append(fn_id)

    def _fn_suffix(nid: str) -> str:
        fns = node_footnotes.get(nid)
        if not fns:
            return ""
        return " " + "".join(f"[^{fid}]" for fid in fns)

    conclusions = [
        n for n in nodes if n.get("stage") != "candidate" and str(n.get("kind")) == "conclusion"
    ]
    formulas = [
        n
        for n in nodes
        if n.get("stage") != "candidate" and bool(_clean_latex(n.get("latex")))
    ]
    open_issues = [n for n in nodes if str(n["id"]) in open_issue_ids]
    actions = [
        n for n in nodes if n.get("stage") != "candidate" and str(n.get("kind")) == "action"
    ]
    pitfalls = [
        n
        for n in nodes
        if str(n.get("dev_status") or "") in ("pitfall", "open", "investigating")
        and str(n["id"]) not in open_issue_ids
    ]

    clean_title = (title or "思考画板研究汇编").strip() or "思考画板研究汇编"
    lines: list[str] = [
        f"# {clean_title}",
        "",
        (
            f"> **Pensieve 研究与排障汇编** · 语义卡片 **{len(nodes)}** 张 · "
            f"核心结论 **{len(conclusions)}** 条 · 公式推导 **{len(formulas)}** 处 · "
            f"待闭环议题 **{len(open_issues)}** 项 · 参考文献 **{len(distinct_ref_docs)}** 篇"
        ),
    ]
    if mood or energy:
        meta_bits = []
        if mood:
            meta_bits.append(f"状态：{mood}")
        if energy:
            meta_bits.append(f"精力：{energy}")
        lines.append(f"> {' · '.join(meta_bits)}")
    lines.append("")

    # 一、核心结论与公式速览
    if conclusions or formulas:
        lines.append("## 一、核心结论与公式速览")
        lines.append("")
        for c_node in conclusions:
            cid = str(c_node["id"])
            tag = _resolve_node_tag(c_node)
            lines.append(
                f"- 💡 **[{tag}]** {str(c_node.get('label') or '').strip()}{_fn_suffix(cid)}"
            )
            c_latex = _clean_latex(c_node.get("latex"))
            if c_latex:
                lines.append("  $$")
                for fl in c_latex.splitlines():
                    lines.append(f"  {fl}")
                lines.append("  $$")
            ai_rev = _clean_ai_review_text(c_node.get("ai_review"))
            if ai_rev:
                lines.append(f"  > 审视提示：{ai_rev}")
        for f_node in formulas:
            if str(f_node.get("kind")) == "conclusion":
                continue
            fid = str(f_node["id"])
            f_latex = _clean_latex(f_node.get("latex"))
            if not f_latex:
                continue
            tag = _resolve_node_tag(f_node)
            lines.append(
                f"- ∑ **[{tag}]** {str(f_node.get('label') or '').strip()}{_fn_suffix(fid)}"
            )
            lines.append("  $$")
            for fl in f_latex.splitlines():
                lines.append(f"  {fl}")
            lines.append("  $$")
        lines.append("")

    # 二、待闭环议题、踩坑点与行动清单
    if open_issues or pitfalls or actions:
        lines.append("## 二、待闭环议题与行动清单")
        lines.append("")
        for oi in open_issues:
            oid = str(oi["id"])
            lines.append(
                f"- [ ] ⚠️ **[待闭环议题]** {str(oi.get('label') or '').strip()}{_fn_suffix(oid)}"
            )
        for pf in pitfalls:
            pid = str(pf["id"])
            st_badge = _DEV_STATUS_EXPORT_LABELS.get(str(pf.get("dev_status") or ""), "排查项")
            note_first = _first_non_empty_note_line(pf.get("note"), 80)
            note_tail = f"（{_format_inline_code(note_first)}）" if note_first else ""
            lines.append(
                f"- [ ] **[{st_badge}]** {str(pf.get('label') or '').strip()}{note_tail}{_fn_suffix(pid)}"
            )
        for act in actions:
            aid = str(act["id"])
            done = "[x]" if str(act.get("dev_status") or "") == "verified" else "[ ]"
            lines.append(
                f"- {done} ✅ **[行动]** {str(act.get('label') or '').strip()}{_fn_suffix(aid)}"
            )
        lines.append("")

    # 三、完整论证与推导脉络
    if roots:
        lines.append("## 三、完整论证与推导脉络")
        lines.append("")

        def _emit_dossier_node(node: dict[str, Any], depth: int) -> None:
            nid = str(node["id"])
            kind = str(node.get("kind") or "fact")
            tag = _resolve_node_tag(node)
            emoji = _resolve_node_emoji(node)
            label = str(node.get("label") or "").strip()
            dev_st = _DEV_STATUS_EXPORT_LABELS.get(str(node.get("dev_status") or ""), "")
            open_flag = " · ⚠️ 待闭环" if nid in open_issue_ids else ""
            dev_flag = f" · {dev_st}" if dev_st else ""
            badge = f"{emoji} [{tag}{dev_flag}{open_flag}] ".strip() + " "

            if depth == 0:
                lines.append(f"### {badge}{label}{_fn_suffix(nid)}")
            else:
                indent = "  " * (depth - 1)
                marker = "- [ ] " if kind == "action" else "- "
                lines.append(f"{indent}{marker}**{badge.strip()}** {label}{_fn_suffix(nid)}")

            indent_inner = "  " * max(0, depth)
            latex = _clean_latex(node.get("latex"))
            if latex:
                lines.append(f"{indent_inner}$$")
                for ml in latex.splitlines():
                    lines.append(f"{indent_inner}{ml}")
                lines.append(f"{indent_inner}$$")

            note = str(node.get("note") or "").strip()
            if note:
                for nl in note.splitlines():
                    if nl.strip():
                        lines.append(f"{indent_inner}> {nl.strip()}")

            ai_review = _clean_ai_review_text(node.get("ai_review"))
            if ai_review:
                lines.append(f"{indent_inner}> 💡 审视提示：{ai_review}")

            if depth == 0:
                lines.append("")
            for child in children_map.get(nid, []):
                _emit_dossier_node(child, depth + 1)
            if depth == 0 and children_map.get(nid):
                lines.append("")

        for r_node in roots:
            _emit_dossier_node(r_node, 0)

    if ref_edges:
        lines.append("### 跨分支关联与佐证")
        lines.append("")
        for e in ref_edges:
            src_n = node_by_id.get(str(e.get("from") or ""))
            dst_n = node_by_id.get(str(e.get("to") or ""))
            if not src_n or not dst_n:
                continue
            rel = str(e.get("relation") or "关联佐证")
            lines.append(
                f"- {str(src_n.get('label') or '')} —（*{rel}*）→ {str(dst_n.get('label') or '')}"
            )
        lines.append("")

    if body.strip():
        lines.append("## 四、原始思考正文快照")
        lines.append("")
        lines.append(body.strip())
        lines.append("")

    if footnote_defs:
        sec_num = "五" if body.strip() else "四"
        lines.append(f"## {sec_num}、参考文献与原文证据索引")
        lines.append("")
        for fn_id, fn_text in footnote_defs:
            lines.append(f"[^{fn_id}]: {fn_text}")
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
        base_tag = KIND_TAG_BY_KIND.get(kind, kind)
        tag = _resolve_node_tag(node)
        emoji = _resolve_node_emoji(node)
        default_emoji = KIND_EMOJI_BY_KIND.get(kind, "")
        title_str = str(node.get("label") or "未命名节点")
        if emoji and emoji != default_emoji:
            title_str = f"{emoji} {title_str}"
        labels_out = [tag] if tag == base_tag else [tag, base_tag]
        topic: dict[str, Any] = {
            "id": nid,
            "title": title_str,
            "labels": labels_out,
        }
        dev_status = str(node.get("dev_status") or "").strip()
        if dev_status in VALID_DEV_STATUSES:
            topic["pensieve_dev_status"] = dev_status
        raw_note, raw_latex, ai_review_clean = _split_note_fields_for_export(node)
        note_parts: list[str] = []
        if raw_latex:
            note_parts.append(f"公式：$${raw_latex}$$")
        if raw_note:
            note_parts.append(raw_note)
        if ai_review_clean:
            note_parts.append(f"AI 评价：{ai_review_clean}")
        if note_parts:
            topic["notes"] = {"plain": {"content": "\n\n".join(note_parts)}}
            topic["pensieve_structured_notes"] = True
            if raw_note:
                topic["pensieve_note"] = raw_note
            if raw_latex:
                topic["pensieve_latex"] = raw_latex
            if ai_review_clean:
                topic["pensieve_ai_review"] = ai_review_clean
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
            "pensieve_virtual_root": True,
            "children": {"detached": [_to_topic(r) for r in roots]},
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
        tag = _resolve_node_tag(node)
        emoji = _resolve_node_emoji(node)
        raw_note, raw_latex, ai_review_clean = _split_note_fields_for_export(node)
        text_parts = [f"**{emoji} [{tag}]** {str(node.get('label') or '').strip()}".strip()]
        if raw_latex:
            text_parts.append(f"$$\n{raw_latex}\n$$")
        if raw_note:
            text_parts.append(raw_note)
        if ai_review_clean:
            review_lines = [rl.strip() for rl in ai_review_clean.splitlines() if rl.strip()]
            if review_lines:
                quoted = [f"> 💡 AI 评价：{review_lines[0]}"] + [f"> {rl}" for rl in review_lines[1:]]
                text_parts.append("\n".join(quoted))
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
        if kind in VALID_CARD_KINDS:
            entry["pensieve_kind"] = kind
        dev_status = str(node.get("dev_status") or "").strip()
        if dev_status in VALID_DEV_STATUSES:
            entry["pensieve_dev_status"] = dev_status
        if raw_note or raw_latex or ai_review_clean:
            entry["pensieve_structured_notes"] = True
            if raw_note:
                entry["pensieve_note"] = raw_note
            if raw_latex:
                entry["pensieve_latex"] = raw_latex
            if ai_review_clean:
                entry["pensieve_ai_review"] = ai_review_clean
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
    nodes, _, ref_edges = _filter_graph_for_export(graph, include_candidates=include_candidates)
    roots, children_map = _build_children_index(nodes)

    opml = ET.Element("opml", {"version": "2.0"})
    head = ET.SubElement(opml, "head")
    title_el = ET.SubElement(head, "title")
    title_el.text = title or "思考画板"
    body = ET.SubElement(opml, "body")

    def _emit_outline(parent_el: ET.Element, node: dict[str, Any]) -> None:
        kind = str(node.get("kind") or "fact")
        tag = _resolve_node_tag(node)
        emoji = _resolve_node_emoji(node)
        label = str(node.get("label") or "").strip()
        prefix_icon = f"{emoji} " if emoji else ""
        attrib: dict[str, str] = {
            "id": str(node["id"]),
            "text": f"{prefix_icon}[{tag}] {label}",
        }
        if kind in VALID_CARD_KINDS:
            attrib["_kind"] = kind
        dev_status = str(node.get("dev_status") or "").strip()
        if dev_status in VALID_DEV_STATUSES:
            attrib["_dev_status"] = dev_status
        raw_note, raw_latex, ai_review_clean = _split_note_fields_for_export(node)
        notes: list[str] = []
        if raw_latex:
            notes.append(f"公式：$${raw_latex}$$")
        if raw_note:
            notes.append(raw_note)
        if ai_review_clean:
            notes.append(f"AI 评价：{ai_review_clean}")
        if notes:
            attrib["_note"] = "\n\n".join(notes)
            attrib["_pensieve_structured_notes"] = "1"
            if raw_note:
                attrib["_raw_note"] = raw_note
            if raw_latex:
                attrib["_latex"] = raw_latex
            if ai_review_clean:
                attrib["_ai_review"] = ai_review_clean
        el = ET.SubElement(parent_el, "outline", attrib)
        for child in children_map.get(str(node["id"]), []):
            _emit_outline(el, child)

    for root in roots:
        _emit_outline(body, root)

    if ref_edges:
        ref_group = ET.SubElement(
            body,
            "outline",
            {"text": "跨分支关联", "_pensieve_section": "reference_links"},
        )
        label_by_id = {str(n["id"]): str(n.get("label") or "") for n in nodes}
        for e in ref_edges:
            src_id = str(e.get("from") or "")
            dst_id = str(e.get("to") or "")
            rel = str(e.get("relation") or "关联引用")
            src_label = label_by_id.get(src_id, src_id)
            dst_label = label_by_id.get(dst_id, dst_id)
            ET.SubElement(
                ref_group,
                "outline",
                {
                    "text": f"{src_label} —({rel})→ {dst_label}",
                    "_from": src_id,
                    "_to": dst_id,
                    "_relation": rel,
                },
            )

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
        return (
            _escape_xml(raw)
            .replace("\r\n", " ")
            .replace("\r", " ")
            .replace("\n", " ")
            .replace("[", "［")
            .replace("]", "］")
        )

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
        tag = _resolve_node_tag(node)
        emoji = _resolve_node_emoji(node)
        prefix = f"{emoji} [{tag}]" if emoji else f"[{tag}]"
        label = _esc(f"{prefix} {str(node.get('label') or '').strip()}")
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


def _split_graphemes(text: str) -> list[str]:
    """按视觉字素簇切分文本，避免测宽或截断拆裂复合 Emoji（ZWJ / 肤色 / 国旗）与组合符。"""
    clusters: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        start = i
        first_cp = ord(text[i])
        i += 1
        if 0x1F1E6 <= first_cp <= 0x1F1FF and i < n and 0x1F1E6 <= ord(text[i]) <= 0x1F1FF:
            i += 1
        else:
            while i < n:
                cp = ord(text[i])
                if (
                    cp in (0xFE0E, 0xFE0F, 0x20E3)
                    or 0x1F3FB <= cp <= 0x1F3FF
                    or 0xE0020 <= cp <= 0xE007F
                    or unicodedata.combining(text[i]) > 0
                ):
                    i += 1
                    continue
                if cp == 0x200D and i + 1 < n:
                    i += 2
                    continue
                break
        clusters.append(text[start:i])
    return clusters


def _is_emoji_grapheme(cluster: str) -> bool:
    if not cluster:
        return False
    if "\u200d" in cluster or "\ufe0f" in cluster or "\u20e3" in cluster:
        return True
    first_cp = ord(cluster[0])
    if 0x1F1E6 <= first_cp <= 0x1F1FF and len(cluster) >= 2 and 0x1F1E6 <= ord(cluster[1]) <= 0x1F1FF:
        return True
    return (
        0x1F000 <= first_cp <= 0x1FAFF
        or 0x2600 <= first_cp <= 0x27BF
        or 0x2300 <= first_cp <= 0x23FF
        or 0x2B50 <= first_cp <= 0x2B55
    )


def _svg_badge_grapheme_units(cluster: str) -> float:
    if _is_emoji_grapheme(cluster):
        return 2.45
    cp = ord(cluster[0])
    if cp <= 0x20:
        return 0.55
    if cp <= 0x7F:
        ch = cluster[0]
        if ch in "il1|.,:;!'\"()[]{}":
            return 0.65
        if ch in "MWmw":
            return 1.55
        if "A" <= ch <= "Z":
            return 1.25
        return 1.0
    if unicodedata.east_asian_width(cluster[0]) in ("W", "F"):
        return 1.85
    return 1.25


def _svg_text_grapheme_units(cluster: str) -> float:
    if _is_emoji_grapheme(cluster):
        return 1.85
    return 1.85 if ord(cluster[0]) > 127 else 1.0


def _truncate_graphemes_with_ellipsis(
    text: str,
    max_units: float,
    unit_fn: Callable[[str], float],
    *,
    ellipsis_units: float = 1.5,
) -> str:
    clusters = _split_graphemes(text)
    if not clusters:
        return ""
    if sum(unit_fn(g) for g in clusters) <= max_units:
        return text
    budget = max_units - ellipsis_units
    out = ""
    used = 0.0
    for g in clusters:
        step = unit_fn(g)
        if used + step > budget:
            return (out.rstrip() if out else g) + "…"
        out += g
        used += step
    return out.rstrip() + "…"


def _format_svg_badge(badge: str, dev_label: str = "") -> tuple[str, float]:
    """按视觉字素簇计算 SVG 徽标胶囊宽度（左右留白 >= 10px），超宽时加省略号截断并避让状态徽标。"""
    px_per_unit = 6.0
    h_pad_px = 20.0
    inner_w = float(SVG_CARD_WIDTH - 14 - 12)
    dev_est_px = 0.0
    if dev_label:
        dev_est_px = (
            sum(_svg_badge_grapheme_units(g) for g in _split_graphemes(dev_label))
            * px_per_unit
            * (10.0 / 10.5)
        )
    max_badge_w = inner_w - (round(dev_est_px + 10.0, 1) if dev_label else 0.0)
    max_text_units = max(4.0, (max_badge_w - h_pad_px) / px_per_unit)

    cleaned = re.sub(r"\s+", " ", badge).strip()
    display = _truncate_graphemes_with_ellipsis(
        cleaned,
        max_text_units,
        _svg_badge_grapheme_units,
        ellipsis_units=1.85,
    )
    est_px = sum(_svg_badge_grapheme_units(g) for g in _split_graphemes(display)) * px_per_unit
    badge_w = max(56.0, min(max_badge_w, round(est_px + h_pad_px, 1)))
    return display, badge_w


_PORTAL_MARKER_RE = re.compile(r"\[pensieve:portal:[^\]\n]+\]", re.IGNORECASE)
_QUOTE_DEDUP_STRIP_RE = re.compile(r"[\s，。！？、；：,.!?;:「」『』“”\"'（）()]")

_MATH_SERIF_FONT = "'STIX Two Math', 'Cambria Math', 'Times New Roman', Georgia, serif"
_MATH_TEXT_FONT = "-apple-system, BlinkMacSystemFont, 'PingFang SC', 'Microsoft YaHei', sans-serif"

_MATH_SYMBOLS: dict[str, tuple[str, bool, str]] = {
    "alpha": ("α", True, "ord"), "beta": ("β", True, "ord"), "gamma": ("γ", True, "ord"),
    "delta": ("δ", True, "ord"), "epsilon": ("ε", True, "ord"), "varepsilon": ("ε", True, "ord"),
    "zeta": ("ζ", True, "ord"), "eta": ("η", True, "ord"), "theta": ("θ", True, "ord"),
    "vartheta": ("ϑ", True, "ord"), "iota": ("ι", True, "ord"), "kappa": ("κ", True, "ord"),
    "lambda": ("λ", True, "ord"), "mu": ("μ", True, "ord"), "nu": ("ν", True, "ord"),
    "xi": ("ξ", True, "ord"), "pi": ("π", True, "ord"), "varpi": ("ϖ", True, "ord"),
    "rho": ("ρ", True, "ord"), "varrho": ("ϱ", True, "ord"), "sigma": ("σ", True, "ord"),
    "varsigma": ("ς", True, "ord"), "tau": ("τ", True, "ord"), "upsilon": ("υ", True, "ord"),
    "phi": ("ϕ", True, "ord"), "varphi": ("φ", True, "ord"), "chi": ("χ", True, "ord"),
    "psi": ("ψ", True, "ord"), "omega": ("ω", True, "ord"),
    "Gamma": ("Γ", False, "ord"), "Delta": ("Δ", False, "ord"), "Theta": ("Θ", False, "ord"),
    "Lambda": ("Λ", False, "ord"), "Xi": ("Ξ", False, "ord"), "Pi": ("Π", False, "ord"),
    "Sigma": ("Σ", False, "ord"), "Upsilon": ("Υ", False, "ord"), "Phi": ("Φ", False, "ord"),
    "Psi": ("Ψ", False, "ord"), "Omega": ("Ω", False, "ord"),
    "pm": ("±", False, "bin"), "mp": ("∓", False, "bin"), "times": ("×", False, "bin"),
    "cdot": ("·", False, "bin"), "div": ("÷", False, "bin"), "ast": ("∗", False, "bin"),
    "star": ("⋆", False, "bin"), "circ": ("∘", False, "bin"), "bullet": ("•", False, "bin"),
    "oplus": ("⊕", False, "bin"), "ominus": ("⊖", False, "bin"), "otimes": ("⊗", False, "bin"),
    "odot": ("⊙", False, "bin"), "cup": ("∪", False, "bin"), "cap": ("∩", False, "bin"),
    "land": ("∧", False, "bin"), "wedge": ("∧", False, "bin"), "lor": ("∨", False, "bin"),
    "vee": ("∨", False, "bin"), "setminus": ("∖", False, "bin"),
    "le": ("≤", False, "rel"), "leq": ("≤", False, "rel"), "leqslant": ("≤", False, "rel"),
    "ge": ("≥", False, "rel"), "geq": ("≥", False, "rel"), "geqslant": ("≥", False, "rel"),
    "ne": ("≠", False, "rel"), "neq": ("≠", False, "rel"), "approx": ("≈", False, "rel"),
    "equiv": ("≡", False, "rel"), "sim": ("∼", False, "rel"), "simeq": ("≃", False, "rel"),
    "cong": ("≅", False, "rel"), "propto": ("∝", False, "rel"), "ll": ("≪", False, "rel"),
    "gg": ("≫", False, "rel"), "in": ("∈", False, "rel"), "notin": ("∉", False, "rel"),
    "ni": ("∋", False, "rel"), "subset": ("⊂", False, "rel"), "subseteq": ("⊆", False, "rel"),
    "supset": ("⊃", False, "rel"), "supseteq": ("⊇", False, "rel"), "to": ("→", False, "rel"),
    "rightarrow": ("→", False, "rel"), "leftarrow": ("←", False, "rel"), "leftrightarrow": ("↔", False, "rel"),
    "Rightarrow": ("⇒", False, "rel"), "Leftarrow": ("⇐", False, "rel"), "Leftrightarrow": ("⇔", False, "rel"),
    "implies": ("⇒", False, "rel"), "iff": ("⇔", False, "rel"), "mapsto": ("↦", False, "rel"),
    "perp": ("⊥", False, "rel"), "parallel": ("∥", False, "rel"), "mid": ("∣", False, "rel"),
    "infty": ("∞", False, "ord"), "partial": ("∂", False, "ord"), "nabla": ("∇", False, "ord"),
    "forall": ("∀", False, "ord"), "exists": ("∃", False, "ord"), "nexists": ("∄", False, "ord"),
    "neg": ("¬", False, "ord"), "lnot": ("¬", False, "ord"), "emptyset": ("∅", False, "ord"),
    "varnothing": ("∅", False, "ord"), "dots": ("…", False, "ord"), "ldots": ("…", False, "ord"),
    "cdots": ("⋯", False, "ord"), "vdots": ("⋮", False, "ord"), "ddots": ("⋱", False, "ord"),
    "angle": ("∠", False, "ord"), "triangle": ("△", False, "ord"),
    "therefore": ("∴", False, "rel"), "because": ("∵", False, "rel"),
    "prime": ("′", False, "ord"), "ell": ("ℓ", True, "ord"), "hbar": ("ℏ", True, "ord"),
    "Re": ("ℜ", False, "ord"), "Im": ("ℑ", False, "ord"), "aleph": ("ℵ", False, "ord"),
    "%": ("%", False, "ord"), "#": ("#", False, "ord"), "&": ("&", False, "ord"),
    "_": ("_", False, "ord"), "$": ("$", False, "ord"), "{": ("{", False, "ord"),
    "}": ("}", False, "ord"), "|": ("‖", False, "ord"), "langle": ("⟨", False, "ord"),
    "rangle": ("⟩", False, "ord"), "lfloor": ("⌊", False, "ord"), "rfloor": ("⌋", False, "ord"),
    "lceil": ("⌈", False, "ord"), "rceil": ("⌉", False, "ord"), "backslash": ("\\", False, "ord"),
}

_MATH_BIG_OPS: dict[str, tuple[str, bool, float]] = {
    "sum": ("∑", True, 1.42), "prod": ("∏", True, 1.42), "coprod": ("∐", True, 1.42),
    "int": ("∫", False, 1.48), "iint": ("∬", False, 1.48), "iiint": ("∭", False, 1.48),
    "oint": ("∮", False, 1.48), "bigcup": ("⋃", True, 1.38), "bigcap": ("⋂", True, 1.38),
    "bigoplus": ("⨁", True, 1.38), "bigotimes": ("⨂", True, 1.38),
}

_MATH_FUNCS: dict[str, tuple[str, bool]] = {
    "sin": ("sin", False), "cos": ("cos", False), "tan": ("tan", False), "cot": ("cot", False),
    "sec": ("sec", False), "csc": ("csc", False), "arcsin": ("arcsin", False),
    "arccos": ("arccos", False), "arctan": ("arctan", False), "sinh": ("sinh", False),
    "cosh": ("cosh", False), "tanh": ("tanh", False), "log": ("log", False),
    "ln": ("ln", False), "lg": ("lg", False), "exp": ("exp", False),
    "lim": ("lim", True), "limsup": ("lim sup", True), "liminf": ("lim inf", True),
    "max": ("max", True), "min": ("min", True), "sup": ("sup", True), "inf": ("inf", True),
    "arg": ("arg", False), "argmax": ("arg max", True), "argmin": ("arg min", True),
    "det": ("det", False), "dim": ("dim", False), "ker": ("ker", False), "deg": ("deg", False),
    "gcd": ("gcd", False), "Pr": ("Pr", False), "softmax": ("softmax", False),
    "sigmoid": ("sigmoid", False), "mod": ("mod", False), "pmod": ("mod", False),
}

_MATH_BB: dict[str, str] = {
    "C": "ℂ", "E": "𝔼", "F": "𝔽", "H": "ℍ", "I": "𝕀", "N": "ℕ",
    "P": "ℙ", "Q": "ℚ", "R": "ℝ", "Z": "ℤ", "1": "𝟙",
}
_MATH_CAL: dict[str, str] = {
    "A": "𝒜", "B": "ℬ", "C": "𝒞", "D": "𝒟", "E": "ℰ", "F": "ℱ", "G": "𝒢", "H": "ℋ",
    "I": "ℐ", "J": "𝒥", "K": "𝒦", "L": "ℒ", "M": "ℳ", "N": "𝒩", "O": "𝒪", "P": "𝒫",
    "Q": "𝒬", "R": "ℛ", "S": "𝒮", "T": "𝒯", "U": "𝒰", "V": "𝒱", "W": "𝒲", "X": "𝒳",
    "Y": "𝒴", "Z": "𝒵",
}
_MATH_SPACES: dict[str, float] = {
    ",": 0.17, ":": 0.22, ";": 0.28, "!": -0.1, " ": 0.28,
    "quad": 0.85, "qquad": 1.6, "enspace": 0.45, "thinspace": 0.17,
}


@dataclass
class _SvgMathBox:
    width: float
    ascent: float
    descent: float
    render: Callable[[float, float, str], str]


class _TexParser:
    def __init__(self, src: str) -> None:
        self.src = src
        self.pos = 0

    def parse(self, stop_tokens: tuple[str, ...] = ()) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        n = len(self.src)
        while self.pos < n:
            self._skip_ws()
            if self.pos >= n:
                break
            if stop_tokens and self._matches_stop(stop_tokens):
                break
            if self.src[self.pos] == "}":
                break
            atom = self._parse_scripted()
            if atom is not None:
                items.append(atom)
        return items[0] if len(items) == 1 else {"type": "row", "items": items}

    def _skip_ws(self) -> None:
        n = len(self.src)
        while self.pos < n and self.src[self.pos].isspace():
            self.pos += 1

    def _matches_stop(self, stop_tokens: tuple[str, ...]) -> bool:
        for tok in stop_tokens:
            if self.src.startswith(tok, self.pos):
                if tok.startswith("\\") and tok[-1].isalpha():
                    nxt = self.src[self.pos + len(tok) : self.pos + len(tok) + 1]
                    if nxt.isalpha():
                        continue
                return True
        return False

    def _parse_scripted(self) -> dict[str, Any] | None:
        base = self._parse_primary()
        if base is None:
            return None
        sup: dict[str, Any] | None = None
        sub: dict[str, Any] | None = None
        explicit_limits: bool | None = None
        n = len(self.src)
        while self.pos < n:
            self._skip_ws()
            if self.pos >= n:
                break
            if self.src.startswith("\\limits", self.pos) and not self.src[self.pos + 7 : self.pos + 8].isalpha():
                self.pos += 7
                explicit_limits = True
                continue
            if self.src.startswith("\\nolimits", self.pos) and not self.src[self.pos + 9 : self.pos + 10].isalpha():
                self.pos += 9
                explicit_limits = False
                continue
            ch = self.src[self.pos]
            if ch == "^":
                self.pos += 1
                sup = self._parse_group_or_atom()
            elif ch == "_":
                self.pos += 1
                sub = self._parse_group_or_atom()
            elif ch == "'":
                primes = ""
                while self.pos < n and self.src[self.pos] == "'":
                    primes += "′"
                    self.pos += 1
                pnode: dict[str, Any] = {"type": "atom", "text": primes, "font": "serif"}
                sup = {"type": "row", "items": [sup, pnode]} if sup else pnode
            else:
                break
        if sup is None and sub is None:
            return base
        base_limits = bool(base.get("limits")) if base.get("type") == "atom" else False
        return {
            "type": "script",
            "base": base,
            "sup": sup,
            "sub": sub,
            "limits": base_limits if explicit_limits is None else explicit_limits,
        }

    def _parse_group_or_atom(self) -> dict[str, Any]:
        self._skip_ws()
        if self.pos >= len(self.src):
            return {"type": "row", "items": []}
        if self.src[self.pos] == "{":
            self.pos += 1
            inner = self.parse(("}",))
            if self.pos < len(self.src) and self.src[self.pos] == "}":
                self.pos += 1
            return inner
        return self._parse_primary() or {"type": "row", "items": []}

    def _parse_raw_brace_text(self) -> str:
        self._skip_ws()
        n = len(self.src)
        if self.pos >= n:
            return ""
        if self.src[self.pos] != "{":
            ch = self.src[self.pos]
            self.pos += 1
            return ch
        self.pos += 1
        depth = 1
        start = self.pos
        while self.pos < n and depth > 0:
            ch = self.src[self.pos]
            if ch == "\\" and self.pos + 1 < n:
                self.pos += 2
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            if depth > 0:
                self.pos += 1
        text = self.src[start : self.pos]
        if self.pos < n and self.src[self.pos] == "}":
            self.pos += 1
        return re.sub(r"\\([%&#_{}$])", r"\1", text)

    def _read_cmd(self) -> str:
        n = len(self.src)
        if self.pos >= n:
            return ""
        if not self.src[self.pos].isalpha():
            ch = self.src[self.pos]
            self.pos += 1
            return ch
        start = self.pos
        while self.pos < n and self.src[self.pos].isalpha():
            self.pos += 1
        return self.src[start : self.pos]

    def _parse_delim(self) -> str:
        self._skip_ws()
        if self.pos >= len(self.src):
            return "."
        ch = self.src[self.pos]
        if ch == "\\":
            self.pos += 1
            cmd = self._read_cmd()
            mapping = {
                "{": "{", "}": "}", "|": "‖", "langle": "⟨", "rangle": "⟩",
                "lfloor": "⌊", "rfloor": "⌋", "lceil": "⌈", "rceil": "⌉",
                "lvert": "|", "rvert": "|", "lVert": "‖", "rVert": "‖",
            }
            if cmd in mapping:
                return mapping[cmd]
            if cmd in _MATH_SYMBOLS:
                return _MATH_SYMBOLS[cmd][0]
            return cmd
        self.pos += 1
        return ch

    def _parse_primary(self) -> dict[str, Any] | None:
        self._skip_ws()
        n = len(self.src)
        if self.pos >= n:
            return None
        ch = self.src[self.pos]
        if ch == "{":
            self.pos += 1
            inner = self.parse(("}",))
            if self.pos < n and self.src[self.pos] == "}":
                self.pos += 1
            return inner
        if ch == "\\":
            self.pos += 1
            return self._handle_cmd(self._read_cmd())
        if "0" <= ch <= "9":
            start = self.pos
            while self.pos < n and (("0" <= self.src[self.pos] <= "9") or self.src[self.pos] == "."):
                self.pos += 1
            return {"type": "atom", "text": self.src[start : self.pos], "font": "serif", "italic": False}
        if ("a" <= ch <= "z") or ("A" <= ch <= "Z"):
            self.pos += 1
            return {"type": "atom", "text": ch, "font": "serif", "italic": True}
        self.pos += 1
        if ch in ("+", "-", "*"):
            return {"type": "atom", "text": "−" if ch == "-" else ch, "font": "serif", "spacing": "bin"}
        if ch in ("=", "<", ">", ":"):
            return {"type": "atom", "text": ch, "font": "serif", "spacing": "rel"}
        if ch in (",", ";"):
            return {"type": "atom", "text": ch, "font": "serif", "spacing": "punct"}
        if ord(ch) >= 0x2E80:
            return {"type": "atom", "text": ch, "font": "sans", "italic": False}
        return {"type": "atom", "text": ch, "font": "serif"}

    def _handle_cmd(self, cmd: str) -> dict[str, Any] | None:
        if not cmd:
            return None
        if cmd == "\\":
            return {"type": "space", "em": 0.4}
        if cmd in (
            "displaystyle", "textstyle", "scriptstyle", "scriptscriptstyle",
            "big", "Big", "bigg", "Bigg", "bigl", "bigr", "Bigl", "Bigr",
        ):
            return None
        if cmd in _MATH_SPACES:
            return {"type": "space", "em": _MATH_SPACES[cmd]}
        if cmd in ("frac", "dfrac", "tfrac", "cfrac"):
            num = self._parse_group_or_atom()
            den = self._parse_group_or_atom()
            return {"type": "frac", "num": num, "den": den}
        if cmd == "sqrt":
            self._skip_ws()
            idx_node = None
            if self.pos < len(self.src) and self.src[self.pos] == "[":
                self.pos += 1
                idx_node = self.parse(("]",))
                if self.pos < len(self.src) and self.src[self.pos] == "]":
                    self.pos += 1
            return {"type": "sqrt", "body": self._parse_group_or_atom(), "index": idx_node}
        if cmd == "left":
            left_d = self._parse_delim()
            body = self.parse(("\\right",))
            right_d = "."
            if self.src.startswith("\\right", self.pos):
                self.pos += 6
                right_d = self._parse_delim()
            return {"type": "delim", "left": left_d, "right": right_d, "body": body}
        if cmd == "right":
            d = self._parse_delim()
            return None if d == "." else {"type": "atom", "text": d, "font": "serif"}
        if cmd == "begin":
            env = self._parse_raw_brace_text().strip()
            return self._parse_env(env)
        if cmd in ("hat", "widehat", "bar", "overline", "underline", "vec", "tilde", "widetilde", "dot", "ddot"):
            norm = "hat" if cmd == "widehat" else ("tilde" if cmd == "widetilde" else cmd)
            return {"type": "accent", "kind": norm, "body": self._parse_group_or_atom()}
        if cmd in ("text", "textrm", "textsf", "mbox", "hbox"):
            return {"type": "atom", "text": self._parse_raw_brace_text(), "font": "sans", "italic": False}
        if cmd in ("mathrm", "operatorname", "rm"):
            return {"type": "atom", "text": self._parse_raw_brace_text(), "font": "serif", "italic": False, "spacing": "op"}
        if cmd in ("mathbf", "boldsymbol", "bm", "textbf"):
            return _apply_math_style(self._parse_group_or_atom(), bold=True, italic=cmd in ("boldsymbol", "bm"))
        if cmd in ("mathit", "textit"):
            return _apply_math_style(self._parse_group_or_atom(), italic=True)
        if cmd == "mathbb":
            raw = self._parse_raw_brace_text()
            return {"type": "atom", "text": "".join(_MATH_BB.get(c, c) for c in raw), "font": "serif", "italic": False}
        if cmd in ("mathcal", "mathscr"):
            raw = self._parse_raw_brace_text()
            return {"type": "atom", "text": "".join(_MATH_CAL.get(c, c) for c in raw), "font": "serif", "italic": False}
        if cmd in ("color", "textcolor"):
            self._parse_raw_brace_text()
            return self._parse_group_or_atom() if cmd == "textcolor" else None
        if cmd in _MATH_BIG_OPS:
            ch_op, lims, sc = _MATH_BIG_OPS[cmd]
            return {"type": "atom", "text": ch_op, "font": "serif", "spacing": "op", "scale": sc, "limits": lims}
        if cmd in _MATH_FUNCS:
            txt, lims = _MATH_FUNCS[cmd]
            return {"type": "atom", "text": txt, "font": "serif", "italic": False, "spacing": "op", "limits": lims}
        if cmd in _MATH_SYMBOLS:
            ch_sym, it, sp = _MATH_SYMBOLS[cmd]
            return {"type": "atom", "text": ch_sym, "font": "serif", "italic": it, "spacing": sp}
        return {"type": "atom", "text": cmd, "font": "serif", "italic": False}

    def _parse_env(self, env: str) -> dict[str, Any]:
        end_tok = f"\\end{{{env}}}"
        rows: list[list[dict[str, Any]]] = []
        cur_row: list[dict[str, Any]] = []
        n = len(self.src)
        while self.pos < n:
            cell = self.parse(("&", "\\\\", end_tok))
            cur_row.append(cell)
            self._skip_ws()
            if self.src.startswith("&", self.pos):
                self.pos += 1
                continue
            if self.src.startswith("\\\\", self.pos):
                self.pos += 2
                self._skip_ws()
                if self.pos < n and self.src[self.pos] == "[":
                    end_b = self.src.find("]", self.pos)
                    if end_b >= 0:
                        self.pos = end_b + 1
                rows.append(cur_row)
                cur_row = []
                continue
            if self.src.startswith(end_tok, self.pos):
                self.pos += len(end_tok)
                break
            break
        if cur_row and not (len(cur_row) == 1 and cur_row[0].get("type") == "row" and not cur_row[0].get("items")):
            rows.append(cur_row)
        return {"type": "matrix", "env": env, "rows": rows}


def _apply_math_style(ast: dict[str, Any], *, bold: bool | None = None, italic: bool | None = None) -> dict[str, Any]:
    if ast.get("type") == "atom":
        out = dict(ast)
        if bold is not None:
            out["bold"] = bold
        if italic is not None:
            out["italic"] = italic
        return out
    if ast.get("type") == "row":
        return {"type": "row", "items": [_apply_math_style(it, bold=bold, italic=italic) for it in ast.get("items", [])]}
    return ast


def _measure_math_str(text: str, font_size: float, italic: bool = False, bold: bool = False) -> float:
    em = 0.0
    for ch in text:
        cp = ord(ch)
        if cp <= 0x20:
            em += 0.28
        elif ch in "ilI1|.,:;!'′":
            em += 0.34
        elif ch in "()[]{}⟨⟩⌊⌋⌈⌉":
            em += 0.38
        elif ch in "frtj":
            em += 0.42
        elif ch in "mwMW∑∏⋃⋂⨁⨂":
            em += 0.88
        elif ch in "∫∬∭∮":
            em += 0.56 if ch == "∫" else (0.85 if ch == "∬" else 1.05)
        elif ch in "·•∘":
            em += 0.34
        elif ch in "−+×÷=<>≤≥≠≈≡∼≃≅∝±∓→←↔⇒⇐⇔↦∈∉⊂⊆⊃⊇∧∨∪∩":
            em += 0.66
        elif ch in "≪≫":
            em += 0.92
        elif 0x1D400 <= cp <= 0x1D7FF:
            em += 0.78
        elif cp >= 0x2E80:
            em += 1.02
        elif "A" <= ch <= "Z":
            em += 0.70
        elif "0" <= ch <= "9":
            em += 0.54
        else:
            em += 0.56
    return em * font_size * (1.04 if italic else 1.0) * (1.06 if bold else 1.0)


def _render_math_delim(delim: str, x: float, top_y: float, bot_y: float, font_size: float, color: str) -> tuple[float, str]:
    if not delim or delim == ".":
        return 0.0, ""
    h = max(font_size * 1.15, bot_y - top_y)
    mid_y = (top_y + bot_y) / 2.0
    if h <= font_size * 1.42:
        w = _measure_math_str(delim, font_size)
        bl = mid_y + font_size * 0.32
        return w, f'<text x="{x + w / 2:.2f}" y="{bl:.2f}" text-anchor="middle" font-size="{font_size:.1f}" font-family="{_MATH_SERIF_FONT}" fill="{color}">{_escape_xml(delim)}</text>'
    sw = max(1.0, font_size * 0.085)
    y0 = top_y + 1.0
    y1 = bot_y - 1.0
    if delim in ("(", ")"):
        w = max(5.2, min(9.5, font_size * 0.44 + h * 0.05))
        bow = w * 0.68
        d = (
            f"M {x + w - 1:.2f} {y0:.2f} Q {x + w - 1 - bow:.2f} {mid_y:.2f}, {x + w - 1:.2f} {y1:.2f}"
            if delim == "("
            else f"M {x + 1:.2f} {y0:.2f} Q {x + 1 + bow:.2f} {mid_y:.2f}, {x + 1:.2f} {y1:.2f}"
        )
        return w, f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{sw:.2f}" stroke-linecap="round" />'
    if delim in ("[", "]", "⌊", "⌋", "⌈", "⌉"):
        w = max(5.0, font_size * 0.42)
        is_left = delim in ("[", "⌊", "⌈")
        has_top = delim in ("[", "]", "⌈", "⌉")
        has_bot = delim in ("[", "]", "⌊", "⌋")
        spine_x = x + 1.4 if is_left else x + w - 1.4
        tip_x = x + w - 0.8 if is_left else x + 0.8
        parts = [f"M {tip_x:.2f} {y0:.2f} H {spine_x:.2f}" if has_top else f"M {spine_x:.2f} {y0:.2f}", f"V {y1:.2f}"]
        if has_bot:
            parts.append(f"H {tip_x:.2f}")
        return w, f'<path d="{" ".join(parts)}" fill="none" stroke="{color}" stroke-width="{sw:.2f}" stroke-linecap="square" stroke-linejoin="miter" />'
    if delim in ("{", "}"):
        w = max(6.8, font_size * 0.56)
        r = min(4.5, (y1 - y0) * 0.16)
        mid_x = x + w * 0.52
        outer_x = x + 1.0 if delim == "{" else x + w - 1.0
        inner_x = x + w - 0.8 if delim == "{" else x + 0.8
        d = (
            f"M {inner_x:.2f} {y0:.2f} Q {mid_x:.2f} {y0:.2f}, {mid_x:.2f} {y0 + r:.2f} "
            f"V {mid_y - r:.2f} Q {mid_x:.2f} {mid_y:.2f}, {outer_x:.2f} {mid_y:.2f} "
            f"Q {mid_x:.2f} {mid_y:.2f}, {mid_x:.2f} {mid_y + r:.2f} "
            f"V {y1 - r:.2f} Q {mid_x:.2f} {y1:.2f}, {inner_x:.2f} {y1:.2f}"
        )
        return w, f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{sw:.2f}" stroke-linecap="round" />'
    if delim in ("|", "‖"):
        is_dbl = delim == "‖"
        w = max(6.0, font_size * 0.48) if is_dbl else max(4.0, font_size * 0.32)
        if is_dbl:
            mk = (
                f'<line x1="{x + w * 0.32:.2f}" y1="{y0:.2f}" x2="{x + w * 0.32:.2f}" y2="{y1:.2f}" stroke="{color}" stroke-width="{sw:.2f}" />'
                f'<line x1="{x + w * 0.68:.2f}" y1="{y0:.2f}" x2="{x + w * 0.68:.2f}" y2="{y1:.2f}" stroke="{color}" stroke-width="{sw:.2f}" />'
            )
            return w, mk
        return w, f'<line x1="{x + w / 2:.2f}" y1="{y0:.2f}" x2="{x + w / 2:.2f}" y2="{y1:.2f}" stroke="{color}" stroke-width="{sw:.2f}" />'
    if delim in ("⟨", "⟩"):
        w = max(5.5, font_size * 0.46)
        d = (
            f"M {x + w - 1:.2f} {y0:.2f} L {x + 1.2:.2f} {mid_y:.2f} L {x + w - 1:.2f} {y1:.2f}"
            if delim == "⟨"
            else f"M {x + 1:.2f} {y0:.2f} L {x + w - 1.2:.2f} {mid_y:.2f} L {x + 1:.2f} {y1:.2f}"
        )
        return w, f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{sw:.2f}" stroke-linecap="round" stroke-linejoin="round" />'
    w = _measure_math_str(delim, font_size)
    return w, f'<text x="{x + w / 2:.2f}" y="{mid_y + font_size * 0.32:.2f}" text-anchor="middle" font-size="{font_size:.1f}" font-family="{_MATH_SERIF_FONT}" fill="{color}">{_escape_xml(delim)}</text>'


def _layout_math_ast(ast: dict[str, Any], font_size: float, display_style: bool) -> _SvgMathBox:
    t = ast.get("type")
    if t == "space":
        return _SvgMathBox(max(0.0, float(ast.get("em", 0.0)) * font_size), font_size * 0.72, font_size * 0.2, lambda _x, _y, _c: "")
    if t == "atom":
        text = str(ast.get("text") or "")
        sc = float(ast.get("scale") or 1.0)
        eff = font_size * sc
        italic = bool(ast.get("italic"))
        bold = bool(ast.get("bold"))
        sp = str(ast.get("spacing") or "ord")
        tw = _measure_math_str(text, eff, italic, bold)
        pad_l = font_size * 0.18 if sp == "bin" else (font_size * 0.24 if sp == "rel" else (font_size * (0.1 if sc > 1.0 else 0.14) if sp == "op" else 0.0))
        pad_r = font_size * 0.18 if sp == "bin" else (font_size * 0.24 if sp == "rel" else (font_size * 0.16 if sp in ("punct", "op") else 0.0))
        y_shift = eff * 0.08 if sc > 1.2 else 0.0
        asc = max(font_size * 0.74, eff * 0.76 - y_shift)
        desc = max(font_size * 0.22, eff * 0.24 + y_shift)
        ff = _MATH_TEXT_FONT if ast.get("font") == "sans" else _MATH_SERIF_FONT
        st_attr = ' font-style="italic"' if italic else ""
        wt_attr = ' font-weight="700"' if bold else ""
        esc = _escape_xml(text)
        return _SvgMathBox(
            pad_l + tw + pad_r, asc, desc,
            lambda x, by, col: f'<text x="{x + pad_l:.2f}" y="{by + y_shift:.2f}" font-size="{eff:.1f}" font-family="{ff}"{st_attr}{wt_attr} fill="{col}">{esc}</text>',
        )
    if t == "row":
        items = ast.get("items") or []
        if not items:
            return _SvgMathBox(0.0, font_size * 0.72, font_size * 0.2, lambda _x, _y, _c: "")
        boxes = [_layout_math_ast(it, font_size, display_style) for it in items]
        offsets: list[float] = []
        w = 0.0
        asc = font_size * 0.72
        desc = font_size * 0.2
        for b in boxes:
            offsets.append(w)
            w += b.width
            asc = max(asc, b.ascent)
            desc = max(desc, b.descent)
        return _SvgMathBox(w, asc, desc, lambda x, by, col: "".join(b.render(x + off, by, col) for b, off in zip(boxes, offsets)))
    if t == "frac":
        cs = max(7.2, font_size * (0.84 if display_style else 0.78))
        nb = _layout_math_ast(ast["num"], cs, False)
        db = _layout_math_ast(ast["den"], cs, False)
        inner_w = max(nb.width, db.width)
        hpad = max(2.5, font_size * 0.2)
        w = inner_w + hpad * 2.0
        axis = font_size * 0.29
        gap_a = max(1.8, font_size * 0.16)
        gap_b = max(2.0, font_size * 0.18)
        bar_t = max(0.85, font_size * 0.072)
        n_rel = -(axis + bar_t / 2.0 + gap_a + nb.descent)
        d_rel = -(axis - bar_t / 2.0 - gap_b - db.ascent)
        asc = max(font_size * 0.78, -n_rel + nb.ascent)
        desc = max(font_size * 0.28, d_rel + db.descent)

        def _render_frac(x: float, by: float, col: str) -> str:
            left = x + font_size * 0.06
            bar_y = by - axis
            return (
                nb.render(left + (w - nb.width) / 2.0, by + n_rel, col)
                + f'<line x1="{left:.2f}" y1="{bar_y:.2f}" x2="{left + w:.2f}" y2="{bar_y:.2f}" stroke="{col}" stroke-width="{bar_t:.2f}" />'
                + db.render(left + (w - db.width) / 2.0, by + d_rel, col)
            )

        return _SvgMathBox(w + font_size * 0.12, asc, desc, _render_frac)
    if t == "sqrt":
        bb = _layout_math_ast(ast["body"], font_size, display_style)
        ib = _layout_math_ast(ast["index"], max(6.8, font_size * 0.62), False) if ast.get("index") else None
        rt = max(0.85, font_size * 0.072)
        tc = max(2.2, font_size * 0.19)
        hw = max(6.8, font_size * 0.58)
        idx_w = max(0.0, ib.width - hw * 0.42) if ib else 0.0
        rpad = max(2.0, font_size * 0.14)
        asc = bb.ascent + tc + rt
        desc = max(bb.descent, font_size * 0.22)
        w = idx_w + hw + bb.width + rpad

        def _render_sqrt(x: float, by: float, col: str) -> str:
            top_y = by - asc + rt / 2.0
            bot_y = by + desc * 0.85
            bx = x + idx_w + hw
            knee_y = by - bb.ascent * 0.36
            pd = f"M {x + idx_w + 0.6:.2f} {knee_y + 1.4:.2f} L {x + idx_w + hw * 0.36:.2f} {knee_y:.2f} L {x + idx_w + hw * 0.58:.2f} {bot_y:.2f} L {bx - 0.8:.2f} {top_y:.2f} H {bx + bb.width + rpad * 0.5:.2f}"
            imk = ib.render(x + idx_w + hw * 0.38 - ib.width, knee_y - 2.0, col) if ib else ""
            return imk + f'<path d="{pd}" fill="none" stroke="{col}" stroke-width="{rt:.2f}" stroke-linecap="round" stroke-linejoin="round" />' + bb.render(bx, by, col)

        return _SvgMathBox(w, asc, desc, _render_sqrt)
    if t == "script":
        bb = _layout_math_ast(ast["base"], font_size, display_style)
        ss = max(6.8, font_size * 0.72)
        sup_b = _layout_math_ast(ast["sup"], ss, False) if ast.get("sup") else None
        sub_b = _layout_math_ast(ast["sub"], ss, False) if ast.get("sub") else None
        if ast.get("limits") and display_style:
            col_w = max(bb.width, sup_b.width if sup_b else 0.0, sub_b.width if sub_b else 0.0)
            gap = max(1.4, font_size * 0.12)
            sup_rel = -(bb.ascent + gap + sup_b.descent) if sup_b else 0.0
            sub_rel = (bb.descent + gap + sub_b.ascent) if sub_b else 0.0
            asc = (-sup_rel + sup_b.ascent) if sup_b else bb.ascent
            desc = (sub_rel + sub_b.descent) if sub_b else bb.descent

            def _render_lim(x: float, by: float, col: str) -> str:
                cx = x + font_size * 0.04 + col_w / 2.0
                out = [bb.render(cx - bb.width / 2.0, by, col)]
                if sup_b:
                    out.append(sup_b.render(cx - sup_b.width / 2.0, by + sup_rel, col))
                if sub_b:
                    out.append(sub_b.render(cx - sub_b.width / 2.0, by + sub_rel, col))
                return "".join(out)

            return _SvgMathBox(col_w + font_size * 0.14, asc, desc, _render_lim)
        sup_s = max(bb.ascent * 0.56, font_size * 0.42)
        sub_s = max(bb.descent + font_size * 0.16, font_size * 0.24)
        sw = max(sup_b.width if sup_b else 0.0, sub_b.width if sub_b else 0.0)
        asc = max(bb.ascent, sup_s + sup_b.ascent) if sup_b else bb.ascent
        desc = max(bb.descent, sub_s + sub_b.descent) if sub_b else bb.descent
        gx = max(0.6, font_size * 0.05)

        def _render_scr(x: float, by: float, col: str) -> str:
            sx = x + bb.width + gx
            out = [bb.render(x, by, col)]
            if sup_b:
                out.append(sup_b.render(sx, by - sup_s, col))
            if sub_b:
                out.append(sub_b.render(sx, by + sub_s, col))
            return "".join(out)

        return _SvgMathBox(bb.width + gx + sw, asc, desc, _render_scr)
    if t == "delim":
        bb = _layout_math_ast(ast["body"], font_size, display_style)
        top_r = -(bb.ascent + 1.0)
        bot_r = bb.descent + 1.0
        lw, _ = _render_math_delim(str(ast["left"]), 0.0, top_r, bot_r, font_size, "currentColor")
        rw, _ = _render_math_delim(str(ast["right"]), 0.0, top_r, bot_r, font_size, "currentColor")
        pad = 1.2

        def _render_del(x: float, by: float, col: str) -> str:
            l_w, l_m = _render_math_delim(str(ast["left"]), x, by + top_r, by + bot_r, font_size, col)
            bx = x + l_w + pad
            _, r_m = _render_math_delim(str(ast["right"]), bx + bb.width + pad, by + top_r, by + bot_r, font_size, col)
            return l_m + bb.render(bx, by, col) + r_m

        return _SvgMathBox(lw + pad + bb.width + pad + rw, max(bb.ascent + 1.0, font_size * 0.78), max(bb.descent + 1.0, font_size * 0.24), _render_del)
    if t == "accent":
        bb = _layout_math_ast(ast["body"], font_size, display_style)
        sw = max(0.85, font_size * 0.072)
        kind = str(ast.get("kind") or "hat")
        if kind == "underline":
            ed = max(2.6, font_size * 0.22)
            return _SvgMathBox(
                bb.width, bb.ascent, bb.descent + ed,
                lambda x, by, col: bb.render(x, by, col) + f'<line x1="{x:.2f}" y1="{by + bb.descent + ed * 0.55:.2f}" x2="{x + bb.width:.2f}" y2="{by + bb.descent + ed * 0.55:.2f}" stroke="{col}" stroke-width="{sw:.2f}" />',
            )
        ea = max(3.6, font_size * 0.3)

        def _render_acc(x: float, by: float, col: str) -> str:
            cx = x + bb.width / 2.0
            ay = by - bb.ascent - ea * 0.45
            if kind == "hat":
                hw = min(bb.width * 0.5, font_size * 0.34)
                mk = f'<path d="M {cx - hw:.2f} {ay + 1.6:.2f} L {cx:.2f} {ay - 1.2:.2f} L {cx + hw:.2f} {ay + 1.6:.2f}" fill="none" stroke="{col}" stroke-width="{sw:.2f}" stroke-linecap="round" stroke-linejoin="round" />'
            elif kind in ("bar", "overline"):
                mk = f'<line x1="{x:.2f}" y1="{ay:.2f}" x2="{x + bb.width:.2f}" y2="{ay:.2f}" stroke="{col}" stroke-width="{sw:.2f}" />'
            elif kind == "vec":
                x0 = x + 0.5
                x1 = x + max(bb.width - 0.5, 4.0)
                mk = f'<path d="M {x0:.2f} {ay:.2f} H {x1:.2f} M {x1 - 2.4:.2f} {ay - 1.5:.2f} L {x1:.2f} {ay:.2f} L {x1 - 2.4:.2f} {ay + 1.5:.2f}" fill="none" stroke="{col}" stroke-width="{sw:.2f}" stroke-linecap="round" stroke-linejoin="round" />'
            elif kind == "tilde":
                hw = min(bb.width * 0.48, font_size * 0.36)
                mk = f'<path d="M {cx - hw:.2f} {ay + 0.6:.2f} Q {cx - hw * 0.5:.2f} {ay - 1.6:.2f}, {cx:.2f} {ay:.2f} Q {cx + hw * 0.5:.2f} {ay + 1.6:.2f}, {cx + hw:.2f} {ay - 0.6:.2f}" fill="none" stroke="{col}" stroke-width="{sw:.2f}" stroke-linecap="round" />'
            elif kind == "dot":
                mk = f'<circle cx="{cx:.2f}" cy="{ay:.2f}" r="{max(0.95, font_size * 0.08):.2f}" fill="{col}" />'
            else:
                dx = max(1.8, font_size * 0.14)
                r = max(0.9, font_size * 0.075)
                mk = f'<circle cx="{cx - dx:.2f}" cy="{ay:.2f}" r="{r:.2f}" fill="{col}" /><circle cx="{cx + dx:.2f}" cy="{ay:.2f}" r="{r:.2f}" fill="{col}" />'
            return bb.render(x, by, col) + mk

        return _SvgMathBox(bb.width, bb.ascent + ea, bb.descent, _render_acc)
    if t == "matrix":
        cs = max(8.0, font_size * 0.88)
        cboxes = [[_layout_math_ast(c, cs, False) for c in row] for row in ast.get("rows") or []]
        ncols = max((len(r) for r in cboxes), default=0)
        if not cboxes or ncols == 0:
            return _SvgMathBox(0.0, font_size * 0.72, font_size * 0.2, lambda _x, _y, _c: "")
        col_w = [0.0] * ncols
        r_asc: list[float] = []
        r_desc: list[float] = []
        for r in cboxes:
            ra = cs * 0.72
            rd = cs * 0.22
            for ci, b in enumerate(r):
                col_w[ci] = max(col_w[ci], b.width)
                ra = max(ra, b.ascent)
                rd = max(rd, b.descent)
            r_asc.append(ra)
            r_desc.append(rd)
        cgap = font_size * 0.55
        rgap = font_size * 0.28
        in_w = sum(col_w) + max(0, ncols - 1) * cgap
        in_h = sum(r_asc) + sum(r_desc) + max(0, len(cboxes) - 1) * rgap
        dmap = {"cases": ("{", "."), "pmatrix": ("(", ")"), "bmatrix": ("[", "]"), "Bmatrix": ("{", "}"), "vmatrix": ("|", "|"), "Vmatrix": ("‖", "‖")}
        env = str(ast.get("env") or "")
        ld, rd_sym = dmap.get(env, (".", "."))
        axis = font_size * 0.29
        asc = in_h / 2.0 + axis
        desc = max(0.0, in_h / 2.0 - axis)
        lw, _ = _render_math_delim(ld, 0.0, -asc, desc, font_size, "currentColor")
        rw, _ = _render_math_delim(rd_sym, 0.0, -asc, desc, font_size, "currentColor")
        pad = 2.5 if (ld != "." or rd_sym != ".") else 0.0

        def _render_mat(x: float, by: float, col: str) -> str:
            ty = by - asc
            bty = by + desc
            l_w, l_m = _render_math_delim(ld, x, ty, bty, font_size, col)
            gx = x + l_w + pad
            _, r_m = _render_math_delim(rd_sym, gx + in_w + pad, ty, bty, font_size, col)
            parts = [l_m, r_m]
            cy = ty
            for ri, r in enumerate(cboxes):
                rb = cy + r_asc[ri]
                cx = gx
                for ci, b in enumerate(r):
                    ax = cx if (env == "cases" or env.startswith("align")) else cx + (col_w[ci] - b.width) / 2.0
                    parts.append(b.render(ax, rb, col))
                    cx += col_w[ci] + cgap
                cy += r_asc[ri] + r_desc[ri] + rgap
            return "".join(parts)

        return _SvgMathBox(lw + pad + in_w + pad + rw, asc, desc, _render_mat)
    return _SvgMathBox(0.0, font_size * 0.72, font_size * 0.2, lambda _x, _y, _c: "")


def _split_top_level_latex_lines(raw_latex: str) -> list[str]:
    norm = raw_latex.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not norm:
        return []
    lines: list[str] = []
    buf: list[str] = []
    env_d = 0
    brace_d = 0
    i = 0
    n = len(norm)
    while i < n:
        if norm.startswith("\\begin{", i):
            env_d += 1
            buf.append("\\begin{")
            i += 7
            continue
        if norm.startswith("\\end{", i):
            env_d = max(0, env_d - 1)
            buf.append("\\end{")
            i += 5
            continue
        ch = norm[i]
        if ch == "{":
            brace_d += 1
        elif ch == "}":
            brace_d = max(0, brace_d - 1)
        if env_d == 0 and brace_d == 0:
            if ch == "\n":
                seg = "".join(buf).strip()
                if seg:
                    lines.append(seg)
                buf = []
                i += 1
                continue
            if ch == "\\" and i + 1 < n and norm[i + 1] == "\\":
                seg = "".join(buf).strip()
                if seg:
                    lines.append(seg)
                buf = []
                i += 2
                if i < n and norm[i] == "[":
                    end_b = norm.find("]", i)
                    if end_b >= 0:
                        i = end_b + 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        lines.append(tail)
    return lines


def _is_clean_math_break(node: dict[str, Any]) -> bool:
    return node.get("type") == "atom" and node.get("spacing") in ("rel", "bin", "punct")


def _split_wide_math_row(items: list[dict[str, Any]], max_width: float, font_size: float) -> list[dict[str, Any]]:
    if len(items) <= 1:
        return [{"type": "row", "items": list(items)}]
    lines: list[dict[str, Any]] = []
    cur: list[dict[str, Any]] = []
    cur_w = 0.0
    last_brk = -1
    for item in items:
        bw = _layout_math_ast(item, font_size, True).width
        if cur_w + bw > max_width and cur and last_brk >= 0:
            lines.append({"type": "row", "items": cur[: last_brk + 1]})
            cur = cur[last_brk + 1 :] + [item]
            cur_w = sum(_layout_math_ast(nd, font_size, True).width for nd in cur)
            last_brk = max((k for k, nd in enumerate(cur) if _is_clean_math_break(nd)), default=-1)
        else:
            cur.append(item)
            cur_w += bw
            if _is_clean_math_break(item):
                last_brk = len(cur) - 1
    if cur:
        lines.append({"type": "row", "items": cur})
    return lines


def _plan_svg_math_block(raw_latex: str, max_width: float, font_size: float = 12.2) -> dict[str, Any] | None:
    cleaned = raw_latex.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        return None
    raw_lines = _split_top_level_latex_lines(cleaned)
    if not raw_lines:
        return None
    planned: list[tuple[_SvgMathBox, float, float, float]] = []
    line_gap = 6.0
    total_h = 0.0
    for rl in raw_lines:
        ast = _TexParser(rl).parse()
        whole = _layout_math_ast(ast, font_size, True)
        segs = (
            [ast]
            if whole.width <= max_width / 0.78 or ast.get("type") != "row"
            else _split_wide_math_row(ast.get("items") or [], max_width / 0.84, font_size)
        )
        for s_idx, seg in enumerate(segs):
            box = _layout_math_ast(seg, font_size, True)
            indent = 10.0 if s_idx > 0 else 0.0
            avail = max(40.0, max_width - indent)
            sc = max(0.56, avail / box.width) if box.width > avail else 1.0
            if planned:
                total_h += line_gap
            bl_off = total_h + box.ascent * sc
            total_h += (box.ascent + box.descent) * sc
            planned.append((box, sc, indent, bl_off))
    return {"raw_latex": cleaned, "height": max(16.0, math.ceil(total_h)), "lines": planned}


def _render_svg_math_block(plan: dict[str, Any], x: float, y: float, color: str) -> str:
    parts: list[str] = []
    for box, sc, indent, bl_off in plan["lines"]:
        lx = x + indent
        ly = y + bl_off
        if abs(sc - 1.0) < 0.005:
            parts.append(box.render(lx, ly, color))
        else:
            parts.append(
                f'<g transform="translate({lx:.2f} {ly:.2f}) scale({sc:.3f})">'
                + box.render(0.0, 0.0, color)
                + "</g>"
            )
    esc = _escape_xml(str(plan["raw_latex"]))
    return f'<g class="ps-math" data-latex="{esc}" aria-label="{esc}">{"".join(parts)}</g>'


def _wrap_svg_text_lines(text: str, max_units: float = 31.0, max_lines: int = 24) -> list[str]:
    cleaned = re.sub(r"[ \t]+", " ", str(text or "")).strip()
    if not cleaned:
        return [""]
    if max_lines <= 1:
        return [_truncate_graphemes_with_ellipsis(cleaned, max_units, _svg_text_grapheme_units)]
    clusters = _split_graphemes(cleaned)
    lines: list[str] = []
    line_start = 0
    units = 0.0
    last_break = -1
    last_break_units = 0.0
    idx = 0
    n = len(clusters)

    def _is_ascii_word(c: str) -> bool:
        return len(c) == 1 and (c.isalnum() or c in "_.-")

    while idx < n:
        cluster = clusters[idx]
        step = _svg_text_grapheme_units(cluster)
        if cluster == " ":
            last_break = idx
            last_break_units = units
        if units + step > max_units and idx > line_start:
            split_idx = idx
            if (
                _is_ascii_word(cluster)
                and _is_ascii_word(clusters[idx - 1])
                and last_break > line_start
                and last_break_units >= max_units * 0.55
            ):
                split_idx = last_break
            line_txt = "".join(clusters[line_start:split_idx]).rstrip()
            if line_txt:
                lines.append(line_txt)
            next_start = split_idx
            while next_start < n and clusters[next_start] == " ":
                next_start += 1
            if len(lines) == max_lines - 1:
                rest = "".join(clusters[next_start:]).strip()
                if rest:
                    lines.append(_truncate_graphemes_with_ellipsis(rest, max_units, _svg_text_grapheme_units))
                return lines
            line_start = next_start
            idx = next_start
            units = 0.0
            last_break = -1
            last_break_units = 0.0
            continue
        units += step
        idx += 1
    tail = "".join(clusters[line_start:]).strip()
    if tail:
        lines.append(tail)
    return lines or [""]


def _wrap_svg_multiline(text: str, max_units: float, max_total_lines: int) -> list[str]:
    paragraphs = str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    for p_idx, para in enumerate(paragraphs):
        remaining = max_total_lines - len(out)
        if remaining <= 0:
            break
        raw = para.strip()
        if not raw:
            continue
        has_more = any(p.strip() for p in paragraphs[p_idx + 1 :])
        if remaining == 1 and has_more:
            clipped = _truncate_graphemes_with_ellipsis(raw, max_units - 1.5, _svg_text_grapheme_units)
            out.append(clipped if clipped.endswith("…") else f"{clipped}…")
            break
        out.extend(_wrap_svg_text_lines(raw, max_units, remaining))
    return out


def _plan_svg_card(node: dict[str, Any], refs_by_node: dict[str, list[str]]) -> dict[str, Any]:
    kind = str(node.get("kind") or "fact")
    safe_kind = kind if kind in SVG_KIND_COLORS else "fact"
    badge_tag = _resolve_node_tag(node)
    badge_icon = _resolve_node_emoji(node)
    raw_badge = f"{badge_icon} {badge_tag}".strip() if badge_icon else badge_tag
    dev_st = _DEV_STATUS_EXPORT_LABELS.get(str(node.get("dev_status") or ""), "")
    badge_text, badge_w = _format_svg_badge(raw_badge, dev_st)

    label_lines = _wrap_svg_multiline(str(node.get("label") or ""), 32.0, 24) or [""]
    raw_note = _PORTAL_MARKER_RE.sub("", str(node.get("note") or "")).strip()
    note_lines = _wrap_svg_multiline(raw_note, 34.0, 20) if raw_note else []

    raw_latex = _clean_latex(node.get("latex"))
    math_plan = _plan_svg_math_block(raw_latex, float(SVG_CARD_WIDTH - 24)) if raw_latex else None

    ev = node.get("evidence")
    raw_quote = str(ev.get("quote") or "").strip() if isinstance(ev, dict) else ""
    is_dup_quote = False
    if raw_quote:
        nl = _QUOTE_DEDUP_STRIP_RE.sub("", str(node.get("label") or "")).lower()
        nq = _QUOTE_DEDUP_STRIP_RE.sub("", raw_quote).lower()
        is_dup_quote = bool(nq and nq in nl)
    quote_lines = _wrap_svg_multiline(f"“{raw_quote}”", 35.0, 10) if (raw_quote and not is_dup_quote) else []

    raw_ai = _clean_ai_review_text(node.get("ai_review"))
    ai_lines = _wrap_svg_multiline(f"AI 审视：{raw_ai}", 35.0, 10) if raw_ai else []

    ref_lines: list[str] = []
    if kind != "source":
        nid = str(node.get("id") or "")
        bound_titles = refs_by_node.get(nid) or []
        if bound_titles:
            for bt in bound_titles[:6]:
                ref_lines.append(_truncate_graphemes_with_ellipsis(f"文献：{bt.strip()}", 34.0, _svg_text_grapheme_units))
            if len(bound_titles) > 6:
                ref_lines.append(f"… 其余 {len(bound_titles) - 6} 篇文献")
        elif isinstance(node.get("ref_doc_ids"), list) and node["ref_doc_ids"]:
            ref_lines.append(f"关联文献 · {len(node['ref_doc_ids'])} 篇")

    body_h = _SVG_BODY_PAD_TOP + len(label_lines) * _SVG_LABEL_LINE_H
    if note_lines:
        body_h += _SVG_NOTE_GAP + len(note_lines) * _SVG_NOTE_LINE_H
    body_h += _SVG_BODY_PAD_BOTTOM

    tray_secs: list[float] = []
    if math_plan:
        tray_secs.append(float(math_plan["height"]) + 2.0)
    if quote_lines:
        tray_secs.append(float(len(quote_lines) * _SVG_QUOTE_LINE_H))
    if ai_lines:
        tray_secs.append(float(len(ai_lines) * _SVG_AI_REVIEW_LINE_H))
    if ref_lines:
        tray_secs.append(float(len(ref_lines) * _SVG_REF_LINE_H))
    has_tray = bool(tray_secs)
    tray_h = (
        _SVG_TRAY_PAD_TOP + sum(tray_secs) + max(0, len(tray_secs) - 1) * _SVG_TRAY_SECTION_GAP + _SVG_TRAY_PAD_BOTTOM
        if has_tray
        else 0.0
    )
    tray_off_y = float(_SVG_HEADER_HEIGHT + body_h)
    height = max(float(SVG_CARD_HEIGHT), tray_off_y + tray_h)
    return {
        "node": node,
        "safe_kind": safe_kind,
        "badge_text": badge_text,
        "badge_w": badge_w,
        "dev_label": dev_st,
        "label_lines": label_lines,
        "note_lines": note_lines,
        "math_plan": math_plan,
        "quote_lines": quote_lines,
        "ai_lines": ai_lines,
        "ref_lines": ref_lines,
        "has_tray": has_tray,
        "tray_offset_y": tray_off_y,
        "height": height,
    }


def _cubic_bezier_1d_extrema(p0: float, p1: float, p2: float, p3: float) -> tuple[float, float]:
    lo = min(p0, p3)
    hi = max(p0, p3)

    def _ev(t: float) -> float:
        u = 1.0 - t
        return u * u * u * p0 + 3.0 * u * u * t * p1 + 3.0 * u * t * t * p2 + t * t * t * p3

    a = -p0 + 3.0 * p1 - 3.0 * p2 + p3
    b = 2.0 * (p0 - 2.0 * p1 + p2)
    c = p1 - p0
    roots: list[float] = []
    if abs(a) < 1e-8:
        if abs(b) > 1e-8:
            roots.append(-c / b)
    else:
        disc = b * b - 4.0 * a * c
        if disc >= 0.0:
            sq = math.sqrt(disc)
            roots.extend([(-b + sq) / (2.0 * a), (-b - sq) / (2.0 * a)])
    for t in roots:
        if 0.0 < t < 1.0:
            v = _ev(t)
            lo = min(lo, v)
            hi = max(hi, v)
    return lo, hi


def _eval_cubic(p0: float, p1: float, p2: float, p3: float, t: float) -> float:
    u = 1.0 - t
    return u * u * u * p0 + 3.0 * u * u * t * p1 + 3.0 * u * t * t * p2 + t * t * t * p3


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
    heights_by_id: dict[str, float] | None = None,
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

    def _card_h(nid: str) -> float:
        return float((heights_by_id or {}).get(nid, SVG_CARD_HEIGHT))

    if layout_mode == "vertical":
        raw_x: dict[str, float] = {}
        depth_by_id: dict[str, int] = {}
        max_fan_by_depth: dict[int, float] = {}
        max_h_by_depth: dict[int, float] = {}
        cursor_x = 0.0
        col_gap = float(SVG_CARD_WIDTH) + 52.0

        def _place_vx(node: dict[str, Any], depth: int) -> float:
            nonlocal cursor_x
            nid = str(node["id"])
            depth_by_id[nid] = depth
            max_h_by_depth[depth] = max(max_h_by_depth.get(depth, float(SVG_CARD_HEIGHT)), _card_h(nid))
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
            acc_y += max_h_by_depth.get(lvl, float(SVG_CARD_HEIGHT)) + 64.0 + extra_gap

        out_v: dict[str, tuple[float, float]] = {}
        for node in nodes:
            nid = str(node["id"])
            if isinstance(node.get("x"), (int, float)) and isinstance(node.get("y"), (int, float)):
                out_v[nid] = (float(node["x"]), float(node["y"]))
            else:
                out_v[nid] = (raw_x.get(nid, 0.0), level_y.get(depth_by_id.get(nid, 0), 0.0))
        return out_v

    positions: dict[str, tuple[float, float]] = {}
    col_gap = float(SVG_CARD_WIDTH) + 74.0
    row_gap = 28.0
    cursor_y = 0.0

    def _place_h(node: dict[str, Any], depth: int) -> float:
        nonlocal cursor_y
        nid = str(node["id"])
        ch = _card_h(nid)
        children = children_map.get(nid, [])
        has_coords = isinstance(node.get("x"), (int, float)) and isinstance(node.get("y"), (int, float))
        if not children:
            if has_coords:
                positions[nid] = (float(node["x"]), float(node["y"]))
                cursor_y += ch + row_gap
                return positions[nid][1] + ch / 2.0
            y = cursor_y
            cursor_y += ch + row_gap
            positions[nid] = (float(depth * col_gap), y)
            return y + ch / 2.0
        child_cy = [_place_h(child, depth + 1) for child in children]
        center_y = sum(child_cy) / len(child_cy)
        if has_coords:
            positions[nid] = (float(node["x"]), float(node["y"]))
        else:
            positions[nid] = (float(depth * col_gap), center_y - ch / 2.0)
        return positions[nid][1] + ch / 2.0

    for root in roots:
        _place_h(root, 0)
    return positions


def _resolve_svg_vertical_overlaps(
    nodes: list[dict[str, Any]],
    positions: dict[str, tuple[float, float]],
    heights_by_id: dict[str, float],
) -> None:
    ordered = sorted(
        [
            [str(n["id"]), positions.get(str(n["id"]), (0.0, 0.0))[0], positions.get(str(n["id"]), (0.0, 0.0))[1], heights_by_id.get(str(n["id"]), float(SVG_CARD_HEIGHT))]
            for n in nodes
        ],
        key=lambda item: (item[2], item[1]),
    )
    for i in range(len(ordered)):
        cur = ordered[i]
        for j in range(i):
            prev = ordered[j]
            if prev[1] < cur[1] + SVG_CARD_WIDTH + 8.0 and prev[1] + SVG_CARD_WIDTH + 8.0 > cur[1]:
                if cur[2] < prev[2] + prev[3] + 24.0:
                    cur[2] = prev[2] + prev[3] + 24.0
        positions[str(cur[0])] = (float(cur[1]), float(cur[2]))


def render_board_svg(
    *,
    title: str,
    graph: dict[str, Any],
    include_candidates: bool = False,
    layout_mode: Literal["vertical", "horizontal"] = "vertical",
    dark: bool = False,
    svg_theme: SvgThemeMode | None = None,
    references: list[dict[str, Any]] | None = None,
) -> tuple[str, int, int]:
    """零依赖生成自包含瑞士分舱 IBIS 思考图谱矢量图（支持真矢量 LaTeX 公式、明暗自适应、双向避障与防重叠标题）。"""
    resolved_theme: SvgThemeMode = (
        svg_theme if svg_theme in ("adaptive", "light", "dark") else ("dark" if dark else "light")
    )
    is_dark_default = resolved_theme == "dark"

    nodes, tree_edges, ref_edges = _filter_graph_for_export(graph, include_candidates=include_candidates)
    refs_by_node: dict[str, list[str]] = {}
    for ref in references or []:
        if not isinstance(ref, dict):
            continue
        rnid = str(ref.get("node_id") or "").strip()
        rtitle = str(ref.get("title") or "").strip()
        if rnid and rtitle:
            bucket = refs_by_node.setdefault(rnid, [])
            if rtitle not in bucket:
                bucket.append(rtitle)

    plans_by_id: dict[str, dict[str, Any]] = {}
    heights_by_id: dict[str, float] = {}
    has_explicit_coords = False
    for node in nodes:
        nid = str(node["id"])
        plan = _plan_svg_card(node, refs_by_node)
        plans_by_id[nid] = plan
        heights_by_id[nid] = float(plan["height"])
        if isinstance(node.get("x"), (int, float)) and isinstance(node.get("y"), (int, float)):
            has_explicit_coords = True

    positions = _compute_svg_positions(nodes, layout_mode=layout_mode, heights_by_id=heights_by_id)
    if (has_explicit_coords or layout_mode == "horizontal") and len(nodes) > 1:
        _resolve_svg_vertical_overlaps(nodes, positions, heights_by_id)

    allowed_ids = {str(n["id"]) for n in nodes}

    # 构建 Y 分带 + X 排序空间桶（供双向引用边避障与连线标签防撞检测使用）
    band_h = float(SVG_CARD_HEIGHT)
    y_bands: dict[int, list[tuple[float, float, float, str]]] = {}
    for oid in allowed_ids:
        opos = positions.get(oid)
        if opos is None:
            continue
        oh = heights_by_id.get(oid, float(SVG_CARD_HEIGHT))
        b0 = int(math.floor(opos[1] / band_h))
        b1 = int(math.floor((opos[1] + oh) / band_h))
        entry = (opos[0], opos[1], oh, oid)
        for b_idx in range(b0, b1 + 1):
            y_bands.setdefault(b_idx, []).append(entry)
    for bucket in y_bands.values():
        bucket.sort(key=lambda item: item[0])

    def _query_rect(left: float, top: float, right: float, bottom: float, ex_a: str = "", ex_b: str = "") -> list[tuple[float, float, float, str]]:
        if right <= left or bottom <= top or not y_bands:
            return []
        hits: list[tuple[float, float, float, str]] = []
        seen_ids: set[str] = set()
        b_start = int(math.floor(top / band_h))
        b_end = int(math.floor(bottom / band_h))
        min_ox = left - float(SVG_CARD_WIDTH)
        for b_idx in range(b_start, b_end + 1):
            bucket = y_bands.get(b_idx)
            if not bucket:
                continue
            pos_idx = bisect_left(bucket, (min_ox, float("-inf"), 0.0, ""))
            while pos_idx < len(bucket):
                ox, oy, oh, oid = bucket[pos_idx]
                if ox >= right:
                    break
                if oid not in (ex_a, ex_b) and oid not in seen_ids and ox + SVG_CARD_WIDTH > left and oy + oh > top and oy < bottom:
                    seen_ids.add(oid)
                    hits.append((ox, oy, oh, oid))
                pos_idx += 1
        return hits

    edge_geoms: list[dict[str, Any]] = []
    for edge in tree_edges + ref_edges:
        src = str(edge.get("from") or "")
        dst = str(edge.get("to") or "")
        if src not in allowed_ids or dst not in allowed_ids:
            continue
        from_pos = positions.get(src)
        to_pos = positions.get(dst)
        if from_pos is None or to_pos is None:
            continue
        fh = heights_by_id.get(src, float(SVG_CARD_HEIGHT))
        th = heights_by_id.get(dst, float(SVG_CARD_HEIGHT))
        is_ref = edge.get("edge_kind") == "reference_link"

        if is_ref and layout_mode == "vertical":
            dx_center = to_pos[0] - from_pos[0]
            if to_pos[1] >= from_pos[1] + fh + 12.0:
                x1, y1 = from_pos[0] + SVG_CARD_WIDTH / 2.0, from_pos[1] + fh
                x2, y2 = to_pos[0] + SVG_CARD_WIDTH / 2.0, to_pos[1]
                cx1, cy1, cx2, cy2 = x1, (y1 + y2) / 2.0, x2, (y1 + y2) / 2.0
            elif from_pos[1] >= to_pos[1] + th + 12.0:
                x1, y1 = from_pos[0] + SVG_CARD_WIDTH / 2.0, from_pos[1]
                x2, y2 = to_pos[0] + SVG_CARD_WIDTH / 2.0, to_pos[1] + th
                cx1, cy1, cx2, cy2 = x1, (y1 + y2) / 2.0, x2, (y1 + y2) / 2.0
            else:
                c_left = from_pos[0] + SVG_CARD_WIDTH if dx_center >= 0 else to_pos[0] + SVG_CARD_WIDTH
                c_right = to_pos[0] if dx_center >= 0 else from_pos[0]
                b_top = min(from_pos[1], to_pos[1])
                b_bot = max(from_pos[1] + fh, to_pos[1] + th)
                hits = _query_rect(c_left + 2.0, b_top + 4.0, c_right - 2.0, b_bot - 4.0, src, dst) if c_right > c_left + 4.0 else []
                if not hits:
                    x1 = from_pos[0] + SVG_CARD_WIDTH if dx_center >= 0 else from_pos[0]
                    y1 = from_pos[1] + fh / 2.0
                    x2 = to_pos[0] if dx_center >= 0 else to_pos[0] + SVG_CARD_WIDTH
                    y2 = to_pos[1] + th / 2.0
                    cx1, cy1, cx2, cy2 = (x1 + x2) / 2.0, y1, (x1 + x2) / 2.0, y2
                else:
                    max_obs_bot = max((oy + oh for _, oy, oh, _ in hits), default=b_bot)
                    x1, y1 = from_pos[0] + SVG_CARD_WIDTH / 2.0, from_pos[1] + fh
                    x2, y2 = to_pos[0] + SVG_CARD_WIDTH / 2.0, to_pos[1] + th
                    clearance = min(48.0, max(24.0, 18.0 + abs(dx_center) * 0.025))
                    apex_y = max(b_bot, max_obs_bot) + clearance
                    ctrl_y = (4.0 * apex_y - 0.5 * (y1 + y2)) / 3.0
                    cx1, cy1, cx2, cy2 = x1, ctrl_y, x2, ctrl_y
        elif is_ref and layout_mode == "horizontal":
            f_right = from_pos[0] + SVG_CARD_WIDTH
            t_right = to_pos[0] + SVG_CARD_WIDTH
            dy_center = (to_pos[1] + th / 2.0) - (from_pos[1] + fh / 2.0)
            if to_pos[0] >= f_right + 12.0 or from_pos[0] >= t_right + 12.0:
                ltr = to_pos[0] >= f_right + 12.0
                c_left = f_right if ltr else t_right
                c_right = to_pos[0] if ltr else from_pos[0]
                b_top = min(from_pos[1], to_pos[1])
                b_bot = max(from_pos[1] + fh, to_pos[1] + th)
                hits = _query_rect(c_left + 2.0, b_top + 4.0, c_right - 2.0, b_bot - 4.0, src, dst)
                if not hits:
                    x1 = f_right if ltr else from_pos[0]
                    y1 = from_pos[1] + fh / 2.0
                    x2 = to_pos[0] if ltr else t_right
                    y2 = to_pos[1] + th / 2.0
                    cx1, cy1, cx2, cy2 = (x1 + x2) / 2.0, y1, (x1 + x2) / 2.0, y2
                else:
                    max_obs_bot = max((oy + oh for _, oy, oh, _ in hits), default=b_bot)
                    x1, y1 = from_pos[0] + SVG_CARD_WIDTH / 2.0, from_pos[1] + fh
                    x2, y2 = to_pos[0] + SVG_CARD_WIDTH / 2.0, to_pos[1] + th
                    clearance = min(54.0, max(26.0, 20.0 + abs(to_pos[0] - from_pos[0]) * 0.03))
                    apex_y = max(b_bot, max_obs_bot) + clearance
                    ctrl_y = (4.0 * apex_y - 0.5 * (y1 + y2)) / 3.0
                    cx1, cy1, cx2, cy2 = x1, ctrl_y, x2, ctrl_y
            else:
                b_left = min(from_pos[0], to_pos[0])
                b_right = max(f_right, t_right)
                c_top = from_pos[1] + fh if dy_center >= 0 else to_pos[1] + th
                c_bot = to_pos[1] if dy_center >= 0 else from_pos[1]
                hits = _query_rect(b_left + 4.0, c_top + 4.0, b_right - 4.0, c_bot - 4.0, src, dst) if c_bot > c_top + 4.0 else []
                if not hits and c_bot >= c_top + 8.0:
                    x1 = from_pos[0] + SVG_CARD_WIDTH / 2.0
                    y1 = from_pos[1] + fh if dy_center >= 0 else from_pos[1]
                    x2 = to_pos[0] + SVG_CARD_WIDTH / 2.0
                    y2 = to_pos[1] if dy_center >= 0 else to_pos[1] + th
                    cx1, cy1, cx2, cy2 = x1, (y1 + y2) / 2.0, x2, (y1 + y2) / 2.0
                else:
                    clearance = min(72.0, max(36.0, 28.0 + abs(dy_center) * 0.05))
                    max_r = max((ox + SVG_CARD_WIDTH for ox, _, _, _ in hits), default=b_right)
                    right_apex = max(b_right, max_r) + clearance
                    right_clear = not _query_rect(b_right + 4.0, min(from_pos[1], to_pos[1]), right_apex + 24.0, max(from_pos[1] + fh, to_pos[1] + th), src, dst)
                    if right_clear:
                        x1, y1 = f_right, from_pos[1] + fh / 2.0
                        x2, y2 = t_right, to_pos[1] + th / 2.0
                        ctrl_x = (4.0 * right_apex - 0.5 * (x1 + x2)) / 3.0
                        cx1, cy1, cx2, cy2 = ctrl_x, y1, ctrl_x, y2
                    else:
                        min_l = min((ox for ox, _, _, _ in hits), default=b_left)
                        left_apex = min(b_left, min_l) - clearance
                        x1, y1 = from_pos[0], from_pos[1] + fh / 2.0
                        x2, y2 = to_pos[0], to_pos[1] + th / 2.0
                        ctrl_x = (4.0 * left_apex - 0.5 * (x1 + x2)) / 3.0
                        cx1, cy1, cx2, cy2 = ctrl_x, y1, ctrl_x, y2
        elif layout_mode == "horizontal":
            x1, y1 = from_pos[0] + SVG_CARD_WIDTH, from_pos[1] + fh / 2.0
            x2, y2 = to_pos[0], to_pos[1] + th / 2.0
            cx1, cy1, cx2, cy2 = (x1 + x2) / 2.0, y1, (x1 + x2) / 2.0, y2
        else:
            x1, y1 = from_pos[0] + SVG_CARD_WIDTH / 2.0, from_pos[1] + fh
            x2, y2 = to_pos[0] + SVG_CARD_WIDTH / 2.0, to_pos[1]
            cx1, cy1, cx2, cy2 = x1, (y1 + y2) / 2.0, x2, (y1 + y2) / 2.0

        raw_rel = re.sub(r"\s+", " ", str(edge.get("relation") or "")).strip()
        relation = _truncate_graphemes_with_ellipsis(raw_rel, 16.0, _svg_text_grapheme_units) if raw_rel else ""
        pill_w = max(36, round(sum(_svg_text_grapheme_units(g) for g in _split_graphemes(relation)) * 5.6 + 14.0)) if relation else 0
        pill_x = _eval_cubic(x1, cx1, cx2, x2, 0.5)
        pill_y = _eval_cubic(y1, cy1, cy2, y2, 0.5)
        if relation and pill_w > 0 and _query_rect(pill_x - pill_w / 2.0 - 2.0, pill_y - 11.0, pill_x + pill_w / 2.0 + 2.0, pill_y + 11.0):
            for cand_t in (0.35, 0.65, 0.28, 0.72):
                tx = _eval_cubic(x1, cx1, cx2, x2, cand_t)
                ty = _eval_cubic(y1, cy1, cy2, y2, cand_t)
                if not _query_rect(tx - pill_w / 2.0 - 2.0, ty - 11.0, tx + pill_w / 2.0 + 2.0, ty + 11.0):
                    pill_x, pill_y = tx, ty
                    break

        c_min_x, c_max_x = _cubic_bezier_1d_extrema(x1, cx1, cx2, x2)
        c_min_y, c_max_y = _cubic_bezier_1d_extrema(y1, cy1, cy2, y2)
        edge_geoms.append({
            "is_ref": is_ref, "x1": x1, "y1": y1, "cx1": cx1, "cy1": cy1, "cx2": cx2, "cy2": cy2, "x2": x2, "y2": y2,
            "relation": relation, "pill_x": pill_x, "pill_y": pill_y, "pill_w": pill_w,
            "min_x": min(c_min_x - 2.0, pill_x - pill_w / 2.0), "max_x": max(c_max_x + 2.0, pill_x + pill_w / 2.0),
            "min_y": min(c_min_y - 2.0, pill_y - 10.0 if relation else c_min_y - 2.0),
            "max_y": max(c_max_y + 2.0, pill_y + 10.0 if relation else c_max_y + 2.0),
        })

    if nodes:
        min_x = min(positions.get(str(n["id"]), (0.0, 0.0))[0] for n in nodes)
        min_y = min(positions.get(str(n["id"]), (0.0, 0.0))[1] for n in nodes)
        max_x = max(positions.get(str(n["id"]), (0.0, 0.0))[0] + SVG_CARD_WIDTH for n in nodes)
        max_y = max(positions.get(str(n["id"]), (0.0, 0.0))[1] + heights_by_id[str(n["id"])] for n in nodes)
        for g in edge_geoms:
            min_x = min(min_x, float(g["min_x"]))
            min_y = min(min_y, float(g["min_y"]))
            max_x = max(max_x, float(g["max_x"]))
            max_y = max(max_y, float(g["max_y"]))
    else:
        min_x, min_y = 0.0, 0.0
        max_x, max_y = float(SVG_CARD_WIDTH), float(SVG_CARD_HEIGHT)

    pad = 48
    header_h = 44
    content_w = max_x - min_x
    raw_title = (title or "思考画板").strip() or "思考画板"
    counter_text = f"Pensieve · {len(nodes)} 张语义卡片"
    right_meta_px = math.ceil(sum(_svg_text_grapheme_units(g) for g in _split_graphemes(counter_text)) * 6.4) + 28
    title_units = sum(_svg_text_grapheme_units(g) for g in _split_graphemes(raw_title))
    desired_header_w = min(600, max(480, math.ceil(title_units * 9.2) + 12 + right_meta_px + pad * 2))
    width = max(desired_header_w, math.ceil(content_w + pad * 2))
    height = max(240, math.ceil(max_y - min_y + pad * 2 + header_h))
    extra_x = max(0.0, float(width) - (content_w + pad * 2))
    offset_x = float(pad) + extra_x / 2.0 - min_x
    offset_y = float(pad + header_h) - min_y

    bg = "#1d201f" if is_dark_default else "#f7f8f6"
    card_bg = "#252827" if is_dark_default else "#ffffff"
    header_bg = "#262a28" if is_dark_default else "#fafaf7"
    tray_bg = "#1c1f1e" if is_dark_default else "#f1f2ee"
    rule_stroke = "#343936" if is_dark_default else "#e2e4de"
    border = "#393e3a" if is_dark_default else "#d8dad4"
    text_main = "#e4e6e3" if is_dark_default else "#303432"
    text_sub = "#aeb5af" if is_dark_default else "#626963"
    edge_stroke = "#78807a" if is_dark_default else "#8c938d"

    edge_path_markup: list[str] = []
    edge_label_markup: list[str] = []
    for g in edge_geoms:
        is_ref = bool(g["is_ref"])
        stroke = "#0284c7" if is_ref else f"var(--ps-edge, {edge_stroke})"
        stroke_w = "1.45" if is_ref else "1.75"
        dash = ' stroke-dasharray="5 4"' if is_ref else ""
        edge_path_markup.append(
            f'<path d="M {g["x1"] + offset_x:.1f} {g["y1"] + offset_y:.1f} '
            f'C {g["cx1"] + offset_x:.1f} {g["cy1"] + offset_y:.1f}, '
            f'{g["cx2"] + offset_x:.1f} {g["cy2"] + offset_y:.1f}, '
            f'{g["x2"] + offset_x:.1f} {g["y2"] + offset_y:.1f}" '
            f'fill="none" stroke="{stroke}" stroke-width="{stroke_w}"{dash} stroke-linecap="round" />'
        )
        if g["relation"] and g["pill_w"] > 0:
            px = float(g["pill_x"]) + offset_x
            py = float(g["pill_y"]) + offset_y
            pw = int(g["pill_w"])
            edge_label_markup.append(
                "<g>"
                f'<rect x="{px - pw / 2.0:.1f}" y="{py - 9.0:.1f}" width="{pw}" height="18" rx="4" '
                f'fill="var(--ps-card, {card_bg})" stroke="var(--ps-border, {border})" stroke-width="0.9" />'
                f'<text x="{px:.1f}" y="{py + 3.5:.1f}" text-anchor="middle" font-size="10" font-weight="500" '
                f'fill="var(--ps-sub, {text_sub})">{_escape_xml(str(g["relation"]))}</text>'
                "</g>"
            )

    node_markup: list[str] = []
    for node in nodes:
        nid = str(node["id"])
        plan = plans_by_id[nid]
        px, py = positions.get(nid, (0.0, 0.0))
        x = px + offset_x
        y = py + offset_y
        ch = float(plan["height"])
        sk = str(plan["safe_kind"])
        accent, light_fill, dark_fill = SVG_KIND_COLORS[sk]
        light_txt, dark_txt = _SVG_KIND_TEXT_COLORS[sk]
        badge_fill = f"var(--ps-fill-{sk}, {dark_fill if is_dark_default else light_fill})"
        kind_txt_fill = f"var(--ps-text-{sk}, {dark_txt if is_dark_default else light_txt})"

        hr = 7.0
        hx0, hx1 = x + 0.5, x + SVG_CARD_WIDTH - 0.5
        hy0, hy1 = y + 0.5, y + _SVG_HEADER_HEIGHT
        header_path = (
            f'<path d="M {hx0:.1f} {hy0 + hr:.1f} Q {hx0:.1f} {hy0:.1f} {hx0 + hr:.1f} {hy0:.1f} '
            f'H {hx1 - hr:.1f} Q {hx1:.1f} {hy0:.1f} {hx1:.1f} {hy0 + hr:.1f} '
            f'V {hy1:.1f} H {hx0:.1f} Z" fill="var(--ps-header, {header_bg})" />'
        )
        dev_pill = (
            f'<text x="{x + SVG_CARD_WIDTH - 12:.1f}" y="{y + 21:.1f}" text-anchor="end" '
            f'font-size="10" font-weight="600" fill="var(--ps-sub, {text_sub})">{_escape_xml(str(plan["dev_label"]))}</text>'
            if plan["dev_label"]
            else ""
        )

        body_parts: list[str] = []
        cy = y + _SVG_HEADER_HEIGHT + _SVG_BODY_PAD_TOP
        for idx, line in enumerate(plan["label_lines"]):
            body_parts.append(
                f'<text x="{x + 12:.1f}" y="{cy + idx * _SVG_LABEL_LINE_H + 12.5:.1f}" font-size="12.5" font-weight="500" '
                f'fill="var(--ps-ink, {text_main})">{_escape_xml(line)}</text>'
            )
        cy += len(plan["label_lines"]) * _SVG_LABEL_LINE_H
        if plan["note_lines"]:
            cy += _SVG_NOTE_GAP
            for idx, line in enumerate(plan["note_lines"]):
                body_parts.append(
                    f'<text x="{x + 12:.1f}" y="{cy + idx * _SVG_NOTE_LINE_H + 11.5:.1f}" font-size="11" '
                    f'fill="var(--ps-sub, {text_sub})">{_escape_xml(line)}</text>'
                )

        tray_parts: list[str] = []
        if plan["has_tray"]:
            tx0, tx1 = x + 0.5, x + SVG_CARD_WIDTH - 0.5
            ty0, ty1 = y + float(plan["tray_offset_y"]), y + ch - 0.5
            tr = 7.0
            tray_parts.append(
                f'<path d="M {tx0:.1f} {ty0:.1f} H {tx1:.1f} V {ty1 - tr:.1f} '
                f'Q {tx1:.1f} {ty1:.1f} {tx1 - tr:.1f} {ty1:.1f} H {tx0 + tr:.1f} '
                f'Q {tx0:.1f} {ty1:.1f} {tx0:.1f} {ty1 - tr:.1f} Z" fill="var(--ps-tray, {tray_bg})" />'
                f'<line x1="{x:.1f}" y1="{ty0:.1f}" x2="{x + SVG_CARD_WIDTH:.1f}" y2="{ty0:.1f}" stroke="var(--ps-rule, {rule_stroke})" stroke-width="1" />'
            )
            ty = ty0 + _SVG_TRAY_PAD_TOP
            placed = False

            def _gap() -> None:
                nonlocal ty, placed
                if placed:
                    ty += _SVG_TRAY_SECTION_GAP
                placed = True

            if plan["math_plan"]:
                _gap()
                tray_parts.append(_render_svg_math_block(plan["math_plan"], x + 12.0, ty + 1.0, kind_txt_fill))
                ty += float(plan["math_plan"]["height"]) + 2.0
            if plan["quote_lines"]:
                _gap()
                qh = len(plan["quote_lines"]) * _SVG_QUOTE_LINE_H
                tray_parts.append(
                    f'<rect x="{x + 12:.1f}" y="{ty + 1.5:.1f}" width="2" height="{max(10, qh - 3):.1f}" rx="1" fill="var(--ps-border, {border})" />'
                )
                for idx, ql in enumerate(plan["quote_lines"]):
                    tray_parts.append(
                        f'<text x="{x + 19:.1f}" y="{ty + idx * _SVG_QUOTE_LINE_H + 11:.1f}" font-size="10.5" fill="var(--ps-sub, {text_sub})">{_escape_xml(ql)}</text>'
                    )
                ty += qh
            if plan["ai_lines"]:
                _gap()
                ah = len(plan["ai_lines"]) * _SVG_AI_REVIEW_LINE_H
                tray_parts.append(
                    f'<rect x="{x + 12:.1f}" y="{ty + 1.5:.1f}" width="2" height="{max(10, ah - 3):.1f}" rx="1" fill="{accent}" opacity="0.72" />'
                )
                for idx, al in enumerate(plan["ai_lines"]):
                    bl = ty + idx * _SVG_AI_REVIEW_LINE_H + 11.0
                    if idx == 0 and al.startswith("AI 审视："):
                        tray_parts.append(
                            f'<text x="{x + 19:.1f}" y="{bl:.1f}" font-size="10.5" fill="var(--ps-sub, {text_sub})">'
                            f'<tspan font-weight="600" fill="{kind_txt_fill}">AI 审视：</tspan>{_escape_xml(al[6:])}</text>'
                        )
                    else:
                        tray_parts.append(
                            f'<text x="{x + 19:.1f}" y="{bl:.1f}" font-size="10.5" fill="var(--ps-sub, {text_sub})">{_escape_xml(al)}</text>'
                        )
                ty += ah
            if plan["ref_lines"]:
                _gap()
                for idx, rline in enumerate(plan["ref_lines"]):
                    tray_parts.append(
                        f'<text x="{x + 12:.1f}" y="{ty + idx * _SVG_REF_LINE_H + 11.5:.1f}" font-size="10.5" font-weight="500" fill="{kind_txt_fill}">{_escape_xml(rline)}</text>'
                    )

        is_corner_tick = node.get("stage") == "candidate" or str(node.get("kind") or "") == "ghost_question"
        tick_len = 8.0
        corner_ticks = (
            f'<path d="M {x - 0.5:.1f} {y + tick_len:.1f} V {y - 0.5:.1f} H {x + tick_len:.1f} '
            f'M {x + SVG_CARD_WIDTH - tick_len:.1f} {y - 0.5:.1f} H {x + SVG_CARD_WIDTH + 0.5:.1f} V {y + tick_len:.1f} '
            f'M {x - 0.5:.1f} {y + ch - tick_len:.1f} V {y + ch + 0.5:.1f} H {x + tick_len:.1f} '
            f'M {x + SVG_CARD_WIDTH - tick_len:.1f} {y + ch + 0.5:.1f} H {x + SVG_CARD_WIDTH + 0.5:.1f} V {y + ch - tick_len:.1f}" '
            f'fill="none" stroke="{accent}" stroke-width="1.75" stroke-linecap="square" />'
            if is_corner_tick
            else ""
        )

        badge_w = float(plan["badge_w"])
        node_markup.append(
            "<g>"
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{SVG_CARD_WIDTH}" height="{ch:.0f}" rx="8" '
            f'fill="var(--ps-card, {card_bg})" stroke="var(--ps-border, {border})" stroke-width="1" />'
            f"{header_path}"
            f'{"".join(tray_parts)}'
            f'<line x1="{x:.1f}" y1="{y + _SVG_HEADER_HEIGHT:.1f}" x2="{x + SVG_CARD_WIDTH:.1f}" y2="{y + _SVG_HEADER_HEIGHT:.1f}" stroke="var(--ps-rule, {rule_stroke})" stroke-width="1" />'
            f'<rect x="{x + 7:.1f}" y="{y + 10:.1f}" width="4" height="12" rx="1.2" fill="{accent}" />'
            f'<rect x="{x + 14:.1f}" y="{y + 7:.1f}" width="{badge_w:.1f}" height="18" rx="4" fill="{badge_fill}" />'
            f'<text x="{x + 14 + badge_w / 2:.1f}" y="{y + 20:.1f}" text-anchor="middle" font-size="10.5" font-weight="700" fill="{kind_txt_fill}">'
            f'{_escape_xml(str(plan["badge_text"]))}</text>'
            f"{dev_pill}"
            f'{"".join(body_parts)}'
            f"{corner_ticks}"
            "</g>"
        )

    light_vars = (
        "--ps-bg:#f7f8f6;--ps-card:#ffffff;--ps-header:#fafaf7;--ps-tray:#f1f2ee;--ps-rule:#e2e4de;--ps-border:#d8dad4;--ps-ink:#303432;--ps-sub:#626963;--ps-edge:#8c938d;"
        + "".join(
            f"--ps-fill-{k}:{lf};--ps-text-{k}:{_SVG_KIND_TEXT_COLORS[k][0]};"
            for k, (_ac, lf, _df) in SVG_KIND_COLORS.items()
        )
    )
    dark_vars = (
        "--ps-bg:#1d201f;--ps-card:#252827;--ps-header:#262a28;--ps-tray:#1c1f1e;--ps-rule:#343936;--ps-border:#393e3a;--ps-ink:#e4e6e3;--ps-sub:#aeb5af;--ps-edge:#78807a;"
        + "".join(
            f"--ps-fill-{k}:{df};--ps-text-{k}:{_SVG_KIND_TEXT_COLORS[k][1]};"
            for k, (_ac, _lf, df) in SVG_KIND_COLORS.items()
        )
    )
    if resolved_theme == "adaptive":
        style_block = f"<style>:root{{{light_vars}}}@media(prefers-color-scheme:dark){{:root{{{dark_vars}}}}}</style>"
    elif resolved_theme == "dark":
        style_block = f"<style>:root{{{dark_vars}}}</style>"
    else:
        style_block = f"<style>:root{{{light_vars}}}</style>"

    avail_title_px = max(96.0, float(width - pad * 2 - right_meta_px))
    max_title_units = max(10.0, avail_title_px / 9.2)
    clean_title = _truncate_graphemes_with_ellipsis(raw_title, max_title_units, _svg_text_grapheme_units)

    svg = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
        f'data-ps-theme="{resolved_theme}" '
        "font-family=\"-apple-system, BlinkMacSystemFont, 'PingFang SC', 'Microsoft YaHei', sans-serif\">"
        f"{style_block}"
        f'<rect width="{width}" height="{height}" fill="var(--ps-bg, {bg})" />'
        f'<text x="{pad}" y="{pad + 10}" font-size="18" font-weight="600" fill="var(--ps-ink, {text_main})">{_escape_xml(clean_title)}</text>'
        f'<text x="{width - pad}" y="{pad + 10}" text-anchor="end" font-size="11.5" fill="var(--ps-sub, {text_sub})">'
        f"{_escape_xml(counter_text)}</text>"
        + "".join(edge_path_markup)
        + "".join(node_markup)
        + "".join(edge_label_markup)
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
    svg_theme: SvgThemeMode | None = None,
    references: list[dict[str, Any]] | None = None,
) -> bytes:
    svg, _, _ = render_board_svg(
        title=title,
        graph=graph,
        include_candidates=include_candidates,
        layout_mode=layout_mode,
        dark=dark,
        svg_theme=svg_theme,
        references=references,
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
    references: list[dict[str, Any]] | None = None,
    svg_theme: SvgThemeMode = "adaptive",
) -> tuple[bytes, str, str]:
    """返回 ``(bytes, mime_type, filename)``。"""
    resolved = (fmt or "").strip().lower()
    if resolved not in VALID_EXPORT_FORMATS:
        raise ThinkingIOError(f"不支持的导出格式：{fmt}")
    mime, _ = EXPORT_MIME_TYPES[resolved]
    filename = sanitize_export_filename(title, resolved)  # type: ignore[arg-type]

    if resolved == "dossier":
        data = export_research_dossier(
            title=title,
            body=body,
            graph=graph,
            references=references,
            mood=mood,
            energy=energy,
            include_candidates=include_candidates,
        )
    elif resolved == "json":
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
            svg_theme=svg_theme,
            references=references,
        )
    else:
        raise ThinkingIOError(f"不支持的导出格式：{fmt}")

    return data, mime, filename
