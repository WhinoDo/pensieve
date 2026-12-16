"""固定日记模板 v1：解析、校验与结构提示。

模板是同一份纯文本中的三个一级块（不是多个表单）：
    【开头】 日期 / 一句话
    【状态】 精力 / 心情
    【内容】 正文

解析层只读：保存原文，不重写用户文本。结构提示供前端本地展示，
正式提取前需补齐三个标题。legacy_unstructured 仅用于旧日记迁移。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date as date_type
from typing import Any

TEMPLATE_VERSION = "diary-template/1"

BLOCK_HEADER_RE = re.compile(r"^[ \t]*(?:【(?P<bare>[^】]+)】|#{1,3}[ \t]+(?P<md>.+?))[ \t]*$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
FIELD_RE = re.compile(r"^[ \t]*(?P<key>[^：:]{1,20})[ \t]*[：:][ \t]*(?P<value>.*)$")

# 标题别名 → 规范块名
BLOCK_ALIASES = {
    "开头": "开头",
    "header": "开头",
    "start": "开头",
    "状态": "状态",
    "status": "状态",
    "state": "状态",
    "内容": "内容",
    "content": "内容",
    "body": "内容",
}

# 字段别名 → 规范字段名（块内）
FIELD_ALIASES = {
    "日期": "日期",
    "date": "日期",
    "一句话": "一句话",
    "summary": "一句话",
    "one_liner": "一句话",
    "精力": "精力",
    "energy": "精力",
    "心情": "心情",
    "mood": "心情",
}

REQUIRED_BLOCKS = ("开头", "状态", "内容")

DEFAULT_TEMPLATE = """【开头】
日期：{date}
一句话：

【状态】
精力：
心情：

【内容】

"""


@dataclass
class BlockSpan:
    name: str  # 开头 / 状态 / 内容 / 未识别标题
    start: int  # 含标题行
    end: int  # 不含下一块标题
    header_line: int
    fields: dict[str, str] = field(default_factory=dict)
    paragraphs: list[tuple[int, int]] = field(default_factory=list)  # (start, end) 正文段落


@dataclass
class TemplateParse:
    template_version: str = TEMPLATE_VERSION
    blocks: list[BlockSpan] = field(default_factory=list)
    fields: dict[str, str] = field(default_factory=dict)  # 全局规范字段
    date: str | None = None
    content_text: str = ""
    has_required_blocks: bool = False
    structure_hints: list[str] = field(default_factory=list)
    raw_length: int = 0


def default_template(today: str | None = None) -> str:
    if today is None:
        today = date_type.today().isoformat()
    return DEFAULT_TEMPLATE.format(date=today)


def _normalize_header(header: str) -> str:
    key = header.strip().lower()
    return BLOCK_ALIASES.get(key, BLOCK_ALIASES.get(header.strip(), header.strip()))


def _normalize_field(key: str) -> str:
    stripped = key.strip()
    return FIELD_ALIASES.get(stripped, FIELD_ALIASES.get(stripped.lower(), stripped))


def parse_template(text: str) -> TemplateParse:
    """解析模板文本；永不抛异常，只记录结构提示。"""
    result = TemplateParse(raw_length=len(text))
    if not text.strip():
        result.structure_hints.append("内容为空")
        return result

    lines = text.splitlines(keepends=True)
    offsets: list[int] = []
    pos = 0
    for line in lines:
        offsets.append(pos)
        pos += len(line)

    def line_no(idx: int) -> int:
        return idx + 1

    def span(start_line: int, end_line: int) -> tuple[int, int]:
        start = offsets[start_line]
        end = offsets[end_line] if end_line < len(offsets) else len(text)
        return start, end

    # 1) 定位块标题行
    header_indices: list[tuple[int, str]] = []
    for idx, line in enumerate(lines):
        # rstrip 两种换行：CRLF 输入若残留 \r，标题正则的 $ 匹配不上，
        # 整篇会掉进“缺少分块标题”分支
        match = BLOCK_HEADER_RE.match(line.rstrip("\r\n"))
        if not match:
            continue
        raw = (match.group("bare") or match.group("md") or "").strip()
        if not raw:
            continue
        header_indices.append((idx, _normalize_header(raw)))

    if not header_indices:
        result.structure_hints.append("缺少【开头】【状态】【内容】分块标题")
        # 整篇当作未分块正文
        result.content_text = text
        return result

    # 2) 切块
    for i, (h_idx, name) in enumerate(header_indices):
        end_line = header_indices[i + 1][0] if i + 1 < len(header_indices) else len(lines)
        start, end = span(h_idx, end_line)
        block = BlockSpan(name=name, start=start, end=end, header_line=line_no(h_idx))
        # 块内逐行
        body_lines = lines[h_idx + 1 : end_line]
        para_start: int | None = None
        para_start_line = 0
        for j, raw_line in enumerate(body_lines):
            abs_line = h_idx + 1 + j
            stripped = raw_line.strip()
            # 字段行只在开头/状态块识别：【内容】里的“注意：…”这类冒号行
            # 一旦当成字段写入全局 fields，会覆盖日期等规范字段
            field_match = (
                FIELD_RE.match(raw_line.rstrip("\r\n"))
                if name in ("开头", "状态")
                else None
            )
            if field_match and stripped and not stripped.startswith("-"):
                key = _normalize_field(field_match.group("key"))
                value = field_match.group("value").strip()
                block.fields[key] = value
                result.fields[key] = value
                if para_start is not None:
                    p_start, p_end = span(para_start_line, abs_line)
                    block.paragraphs.append((p_start, p_end))
                    para_start = None
                continue
            if not stripped:
                if para_start is not None:
                    p_start, p_end = span(para_start_line, abs_line)
                    block.paragraphs.append((p_start, p_end))
                    para_start = None
                continue
            if para_start is None:
                para_start_line = abs_line
                para_start = abs_line
        if para_start is not None:
            p_start, p_end = span(para_start_line, end_line)
            block.paragraphs.append((p_start, p_end))
        result.blocks.append(block)

    # 3) 规范字段与日期
    result.date = result.fields.get("日期") or None
    if result.date:
        if not DATE_RE.match(result.date):
            result.structure_hints.append("日期格式需是 YYYY-MM-DD")
            result.date = None
        else:
            try:
                date_type.fromisoformat(result.date)
            except ValueError:
                result.structure_hints.append(f"日期不存在：{result.date}")
                result.date = None

    # 4) 内容块文本
    for block in result.blocks:
        if block.name == "内容":
            start, end = block.start, block.end
            header_end = text.find("\n", start)
            body_start = header_end + 1 if header_end != -1 else end
            result.content_text = text[body_start:end].strip("\n")

    # 5) 结构提示
    present = {b.name for b in result.blocks}
    missing = [name for name in REQUIRED_BLOCKS if name not in present]
    if missing:
        result.structure_hints.append("缺少分块：" + "、".join(f"【{m}】" for m in missing))
    names = [b.name for b in result.blocks]
    for name in REQUIRED_BLOCKS:
        if names.count(name) > 1:
            result.structure_hints.append(f"重复的【{name}】分块")
    unknown = [b.name for b in result.blocks if b.name not in REQUIRED_BLOCKS]
    if unknown:
        result.structure_hints.append("未识别的分块：" + "、".join(unknown))
    if "内容" in present and not result.content_text.strip():
        result.structure_hints.append("【内容】为空，正式整理需要实际文本")

    result.has_required_blocks = not missing
    return result


def is_submittable(text: str) -> tuple[bool, list[str]]:
    """正式提交（触发提取）前的最低要求。"""
    parsed = parse_template(text)
    problems = list(parsed.structure_hints)
    if not parsed.has_required_blocks:
        return False, problems
    if not parsed.date:
        problems.append("缺少有效日期")
    if not parsed.content_text.strip():
        problems.append("缺少实际内容")
    ok = parsed.has_required_blocks and bool(parsed.date) and bool(parsed.content_text.strip())
    return ok, problems


def _ensure_date_in_segment(block_text: str, date_value: str) -> str:
    """把日期行补进（或替换进）以【开头】标题行开头的块文本；只动日期行。"""
    lines = block_text.splitlines(keepends=True)
    for i in range(1, len(lines)):
        match = FIELD_RE.match(lines[i].rstrip("\r\n"))
        if match and _normalize_field(match.group("key")) == "日期":
            eol = "\r\n" if lines[i].endswith("\r\n") else "\n"
            lines[i] = f"日期：{date_value}" + eol
            return "".join(lines)
    if lines and not lines[0].endswith("\n"):
        lines[0] = lines[0].rstrip("\r") + "\n"
    eol = "\r\n" if (lines and lines[0].endswith("\r\n")) else "\n"
    lines.insert(1, f"日期：{date_value}" + eol)
    return "".join(lines)


def repair_structure(text: str, today: str | None = None) -> str:
    """一键补回结构：只补缺失标题，不代填内容、不搬移正文。

    已有块原样保留；缺标题的自由文本归入【内容】。
    """
    parsed = parse_template(text)
    if parsed.has_required_blocks and parsed.date:
        return text

    date_value = parsed.date or today or date_type.today().isoformat()

    if not parsed.blocks:
        # 完全未分块：重建头部，原文收拢到【内容】
        header_lines = ["【开头】", f"日期：{date_value}"]
        one_liner = parsed.fields.get("一句话", "")
        header_lines.append(f"一句话：{one_liner}")
        header_lines.append("")
        header_lines.append("【状态】")
        header_lines.append(f"精力：{parsed.fields.get('精力', '')}")
        header_lines.append(f"心情：{parsed.fields.get('心情', '')}")
        header_lines.append("")
        content = parsed.content_text.strip("\n")
        parts = header_lines + ["【内容】"]
        parts.append(content if content else text.strip("\n"))
        return "\n".join(parts) + "\n"

    # 已有块原样保留（不把原文整体倒进新块），缺失的标题追加在后面；
    # 块外自由文本归入【内容】
    ordered = sorted(parsed.blocks, key=lambda b: b.start)
    free_parts: list[str] = []
    block_texts: list[str] = []
    pos = 0
    for block in ordered:
        free_parts.append(text[pos:block.start])
        block_texts.append(text[block.start:block.end])
        pos = block.end
    free_parts.append(text[pos:])
    free_text = "".join(free_parts).strip("\n")

    present = {b.name for b in ordered}
    if "开头" in present and parsed.date is None:
        # 块在但日期缺失/非法：把日期行补进该块
        index = next(i for i, b in enumerate(ordered) if b.name == "开头")
        block_texts[index] = _ensure_date_in_segment(block_texts[index], date_value)

    output: list[str] = []
    if "开头" not in present:
        one_liner = parsed.fields.get("一句话", "")
        output.extend(["【开头】\n", f"日期：{date_value}\n", f"一句话：{one_liner}\n", "\n"])
    output.extend(block_texts)
    if "状态" not in present:
        output.append(
            "\n".join(["【状态】", f"精力：{parsed.fields.get('精力', '')}", f"心情：{parsed.fields.get('心情', '')}", ""])
        )
    if "内容" not in present:
        output.append("\n".join(["【内容】"] + ([free_text] if free_text else [])) + "\n")
    elif free_text:
        output.append(free_text + "\n")
    return "".join(output)


def parse_result_to_dict(parsed: TemplateParse) -> dict[str, Any]:
    return {
        "template_version": parsed.template_version,
        "date": parsed.date,
        "fields": dict(parsed.fields),
        "content_text": parsed.content_text,
        "has_required_blocks": parsed.has_required_blocks,
        "structure_hints": list(parsed.structure_hints),
        "raw_length": parsed.raw_length,
        "blocks": [
            {
                "name": b.name,
                "start": b.start,
                "end": b.end,
                "header_line": b.header_line,
                "fields": dict(b.fields),
                "paragraphs": [list(p) for p in b.paragraphs],
            }
            for b in parsed.blocks
        ],
    }
