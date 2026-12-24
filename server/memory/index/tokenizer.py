"""统一中英文分词、FTS5 查询安全构造、词法打分与 Markdown 段落切分。"""

from __future__ import annotations

import math
import re

_EN_TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")
_BLANK_SPLIT_RE = re.compile(r"\n\s*\n+")
_TERM_SPLIT_RE = re.compile(r"[\s,，、；;：:（）()【】\[\]/]+")
_FTS_SAFE_RE = re.compile(r"^[a-z0-9_\u4e00-\u9fff]+$")

DEFAULT_CHUNK_SIZE = 320
DEFAULT_CHUNK_OVERLAP = 48
MAX_FTS_SOURCE_CHARS = 8000
MAX_FTS_QUERY_TERMS = 32


def tokenize_query(text: str) -> list[str]:
    """混合提取英文/数字词项与中文 2-gram（短查询保留单字兜底）。"""
    lowered = (text or "").lower().strip()
    if not lowered:
        return []
    tokens: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        if tok and tok not in seen:
            seen.add(tok)
            tokens.append(tok)

    for word in _EN_TOKEN_RE.findall(lowered):
        _add(word)
    for run in _CJK_RUN_RE.findall(lowered):
        if len(run) == 1:
            _add(run)
        else:
            for idx in range(len(run) - 1):
                _add(run[idx : idx + 2])
    return tokens


def tokenize_for_fts(text: str, *, max_chars: int = MAX_FTS_SOURCE_CHARS) -> str:
    """将文本转为适用于 SQLite FTS5 unicode61 的空白分隔词项 + CJK 2-gram 串。

    保留词频以支持 BM25 词频权重，同时对单字中文也保留兜底词项。
    """
    lowered = (text or "")[:max_chars].lower().strip()
    if not lowered:
        return ""
    tokens: list[str] = []
    for word in _EN_TOKEN_RE.findall(lowered):
        tokens.append(word)
    for run in _CJK_RUN_RE.findall(lowered):
        if len(run) == 1:
            tokens.append(run)
        else:
            for idx in range(len(run) - 1):
                tokens.append(run[idx : idx + 2])
    return " ".join(tokens)


def build_fts_match_query(tokens: list[str], *, max_terms: int = MAX_FTS_QUERY_TERMS) -> str:
    """将分词列表构造为零语法注入风险的 FTS5 MATCH 表达式。"""
    if not tokens:
        return ""
    safe: list[str] = []
    seen: set[str] = set()
    # 优先保留英文长词与双字中文词，提高倒排区分度
    ordered = sorted(tokens, key=lambda t: (len(t) < 2, -len(t)))
    for raw in ordered:
        tok = (raw or "").strip().lower()
        if not tok or tok in seen or not _FTS_SAFE_RE.match(tok):
            continue
        seen.add(tok)
        safe.append(f'"{tok}"')
        if len(safe) >= max_terms:
            break
    return " OR ".join(safe)


def lexical_score(query_tokens: list[str], text: str) -> tuple[float, int]:
    """返回 (归一化词法得分, 首个命中字符位置)。"""
    if not query_tokens or not text:
        return 0.0, -1
    lowered = text.lower()
    hits = 0
    first_pos = -1
    weighted_hits = 0.0
    for tok in query_tokens:
        pos = lowered.find(tok)
        if pos >= 0:
            hits += 1
            weighted_hits += 1.2 if len(tok) >= 3 else 1.0
            if first_pos < 0 or pos < first_pos:
                first_pos = pos
    if hits == 0:
        return 0.0, -1
    coverage = hits / max(1, len(query_tokens))
    score = 0.65 * coverage + 0.35 * min(1.0, math.log1p(weighted_hits) / math.log1p(8.0))
    return score, first_pos


def heading_exact_boost(query_lower: str, title: str, heading: str) -> float:
    """当标题或小节名中的核心词（>= 2 字）直接出现在查询中时，给予精准匹配加成。"""
    boost = 0.0
    for source in (title, heading):
        for term in _TERM_SPLIT_RE.split((source or "").lower()):
            term = term.strip()
            if len(term) >= 2 and term in query_lower:
                boost = max(boost, 0.35 if len(term) >= 3 else 0.22)
    return boost


def extract_snippet(text: str, first_pos: int, max_chars: int = 200) -> str:
    """按首个命中字符位置截取紧凑可读摘要。"""
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if len(cleaned) <= max_chars:
        return cleaned
    if first_pos < 0:
        return cleaned[:max_chars].rstrip() + "…"
    approx = min(max(0, first_pos - max_chars // 3), max(0, len(cleaned) - max_chars))
    window = cleaned[approx : approx + max_chars].strip()
    prefix = "…" if approx > 0 else ""
    suffix = "…" if approx + max_chars < len(cleaned) else ""
    return f"{prefix}{window}{suffix}"


def split_markdown_chunks(
    title: str,
    content: str,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overlap: int = DEFAULT_CHUNK_OVERLAP,
) -> list[dict[str, str]]:
    """按 Markdown 标题、空行段落与定长滑窗将文本切分为语义块。"""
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
