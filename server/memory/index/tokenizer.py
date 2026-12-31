"""统一中英文分词、FTS5 查询安全构造、词法打分与 Markdown 段落切分。

默认优先委托给 ``pensieve_core_rs``（PyO3 原生安全 Rust 内核），
在未安装扩展模块或设置 ``PENSIEVE_FORCE_PURE_PYTHON=1`` 时无缝回退纯 Python 实现。
"""

from __future__ import annotations

from collections.abc import Iterable
import math
import os
import re
import sys

try:
    import pensieve_core_rs as _rs
except ImportError:
    _rs = None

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


def _use_rust_backend() -> bool:
    return _rs is not None and os.environ.get("PENSIEVE_FORCE_PURE_PYTHON") != "1"


def using_rust_backend() -> bool:
    """返回当前调用是否启用了 ``pensieve_core_rs`` 原生安全 Rust 后端。"""
    return _use_rust_backend()


USING_RUST_BACKEND: bool = using_rust_backend()


def _require_int(value: object, name: str = "value") -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a non-boolean int, got {type(value).__name__}")
    return value


def _normalize_optional_tokens(tokens: Iterable[str | None] | None) -> list[str]:
    if tokens is None:
        return []
    out: list[str] = []
    for item in tokens:
        if item is None:
            out.append("")
        elif isinstance(item, str):
            out.append(item)
        else:
            raise TypeError(f"token must be str or None, got {type(item).__name__}")
    return out


def _py_tokenize_query(text: str | None) -> list[str]:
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


def _py_tokenize_for_fts(text: str | None, *, max_chars: int = MAX_FTS_SOURCE_CHARS) -> str:
    """将文本转为适用于 SQLite FTS5 unicode61 的空白分隔词项 + CJK 2-gram 串。"""
    cap = min(_require_int(max_chars, "max_chars"), sys.maxsize)
    if cap <= 0:
        return ""
    lowered = (text or "")[:cap].lower().strip()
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


def _py_build_fts_match_query(
    tokens: Iterable[str | None] | None,
    *,
    max_terms: int = MAX_FTS_QUERY_TERMS,
) -> str:
    """将分词列表构造为零语法注入风险的 FTS5 MATCH 表达式。"""
    limit = min(_require_int(max_terms, "max_terms"), sys.maxsize)
    normalized = _normalize_optional_tokens(tokens)
    if not normalized or limit <= 0:
        return ""
    safe: list[str] = []
    seen: set[str] = set()
    # 优先保留英文长词与双字中文词，提高倒排区分度
    ordered = sorted(normalized, key=lambda t: (len(t) < 2, -len(t)))
    for raw in ordered:
        tok = raw.strip().lower()
        if not tok or tok in seen or not _FTS_SAFE_RE.match(tok):
            continue
        seen.add(tok)
        safe.append(f'"{tok}"')
        if len(safe) >= limit:
            break
    return " OR ".join(safe)


def _py_lexical_score(
    query_tokens: Iterable[str | None] | None,
    text: str | None,
) -> tuple[float, int]:
    """返回 (归一化词法得分, 首个命中字符位置)。"""
    normalized = _normalize_optional_tokens(query_tokens)
    if not normalized or not text:
        return 0.0, -1
    lowered = text.lower()
    hits = 0
    first_pos = -1
    weighted_hits = 0.0
    for tok in normalized:
        pos = lowered.find(tok)
        if pos >= 0:
            hits += 1
            weighted_hits += 1.2 if len(tok) >= 3 else 1.0
            if first_pos < 0 or pos < first_pos:
                first_pos = pos
    if hits == 0:
        return 0.0, -1
    coverage = hits / max(1, len(normalized))
    score = 0.65 * coverage + 0.35 * min(1.0, math.log1p(weighted_hits) / math.log1p(8.0))
    return score, first_pos


def _py_heading_exact_boost(
    query_lower: str | None,
    title: str | None,
    heading: str | None,
) -> float:
    """当标题或小节名中的核心词（>= 2 字）直接出现在查询中时，给予精准匹配加成。"""
    q_low = query_lower or ""
    boost = 0.0
    for source in (title, heading):
        for term in _TERM_SPLIT_RE.split((source or "").lower()):
            term = term.strip()
            if len(term) >= 2 and term in q_low:
                boost = max(boost, 0.35 if len(term) >= 3 else 0.22)
    return boost


def _py_extract_snippet(text: str | None, first_pos: int, max_chars: int = 200) -> str:
    """按首个命中字符位置截取紧凑可读摘要。"""
    pos = max(-sys.maxsize - 1, min(_require_int(first_pos, "first_pos"), sys.maxsize))
    cap = max(0, min(_require_int(max_chars, "max_chars"), sys.maxsize))
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if not cleaned:
        return ""
    if len(cleaned) <= cap:
        return cleaned
    if pos < 0:
        return cleaned[:cap].rstrip() + "…"
    approx = min(max(0, pos - cap // 3), max(0, len(cleaned) - cap))
    window = cleaned[approx : approx + cap].strip()
    prefix = "…" if approx > 0 else ""
    suffix = "…" if approx + cap < len(cleaned) else ""
    return f"{prefix}{window}{suffix}"


def _py_split_markdown_chunks(
    title: str | None,
    content: str | None,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overlap: int = DEFAULT_CHUNK_OVERLAP,
) -> list[dict[str, str]]:
    """按 Markdown 标题、空行段落与定长滑窗将文本切分为语义块。"""
    c_size = max(1, min(_require_int(chunk_size, "chunk_size"), sys.maxsize))
    c_overlap = max(0, min(_require_int(overlap, "overlap"), sys.maxsize))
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
            elif len(assembled) + 1 + len(para) <= c_size:
                assembled = f"{assembled}\n{para}"
            else:
                chunks.append({"heading": heading, "text": assembled})
                assembled = para
        if assembled:
            if len(assembled) <= c_size:
                chunks.append({"heading": heading, "text": assembled})
            else:
                step = max(80, c_size - c_overlap)
                cursor = 0
                while cursor < len(assembled):
                    piece = assembled[cursor : cursor + c_size].strip()
                    if piece:
                        chunks.append({"heading": heading, "text": piece})
                    if cursor + c_size >= len(assembled):
                        break
                    cursor += step
    return chunks


def tokenize_query(text: str | None) -> list[str]:
    """混合提取英文/数字词项与中文 2-gram（短查询保留单字兜底）。"""
    if _use_rust_backend():
        return _rs.tokenize_query(text)
    return _py_tokenize_query(text)


def tokenize_for_fts(text: str | None, *, max_chars: int = MAX_FTS_SOURCE_CHARS) -> str:
    """将文本转为适用于 SQLite FTS5 unicode61 的空白分隔词项 + CJK 2-gram 串。"""
    if _use_rust_backend():
        return _rs.tokenize_for_fts(text, max_chars=max_chars)
    return _py_tokenize_for_fts(text, max_chars=max_chars)


def build_fts_match_query(
    tokens: Iterable[str | None] | None,
    *,
    max_terms: int = MAX_FTS_QUERY_TERMS,
) -> str:
    """将分词列表构造为零语法注入风险的 FTS5 MATCH 表达式。"""
    if _use_rust_backend():
        return _rs.build_fts_match_query(tokens, max_terms=max_terms)
    return _py_build_fts_match_query(tokens, max_terms=max_terms)


def lexical_score(
    query_tokens: Iterable[str | None] | None,
    text: str | None,
) -> tuple[float, int]:
    """返回 (归一化词法得分, 首个命中字符位置)。"""
    if _use_rust_backend():
        return _rs.lexical_score(query_tokens, text)
    return _py_lexical_score(query_tokens, text)


def heading_exact_boost(
    query_lower: str | None,
    title: str | None,
    heading: str | None,
) -> float:
    """当标题或小节名中的核心词（>= 2 字）直接出现在查询中时，给予精准匹配加成。"""
    if _use_rust_backend():
        return _rs.heading_exact_boost(query_lower, title, heading)
    return _py_heading_exact_boost(query_lower, title, heading)


def extract_snippet(text: str | None, first_pos: int, max_chars: int = 200) -> str:
    """按首个命中字符位置截取紧凑可读摘要。"""
    if _use_rust_backend():
        return _rs.extract_snippet(text, first_pos, max_chars)
    return _py_extract_snippet(text, first_pos, max_chars)


def split_markdown_chunks(
    title: str | None,
    content: str | None,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overlap: int = DEFAULT_CHUNK_OVERLAP,
) -> list[dict[str, str]]:
    """按 Markdown 标题、空行段落与定长滑窗将文本切分为语义块。"""
    if _use_rust_backend():
        return _rs.split_markdown_chunks(title, content, chunk_size=chunk_size, overlap=overlap)
    return _py_split_markdown_chunks(title, content, chunk_size=chunk_size, overlap=overlap)
