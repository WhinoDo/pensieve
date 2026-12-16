"""Accepted completion spans：wire（UTF-16）校验与 code point 转换。

浏览器/Kotlin 的 ``accepted_spans`` 是 UTF-16 code unit 半开区间；
``revision_spans`` 与 Evidence 使用 Unicode code point。两种坐标只能在一处
换算，避免把已转换的列表再按 UTF-16 解释一次。

本模块从 ``plugins/writing.py`` 的旧 normalizer 提取而来：db/backup/读模型
读业务列时不能反向依赖 FastAPI 插件。领域失败抛 :class:`SpanRangeError`
（``SchemaError`` 子类），旧 HTTP 路由再映射回 422。
"""

from __future__ import annotations

import json
from typing import Any

from .schema import SchemaError

MAX_ACCEPTED_SPANS = 100


class SpanRangeError(SchemaError):
    """补全来源 payload 不能被存储的稳定领域拒绝。"""


def _wire_span(span: Any) -> tuple[int, int, str, str]:
    if not isinstance(span, dict):
        raise SpanRangeError("补全来源范围无效")
    start, end = span.get("start"), span.get("end")
    text, suggestion_id = span.get("text"), span.get("suggestion_id")
    # ``bool`` 是 int 的子类：真值不是偏移量，必须按严格类型拒绝。
    if type(start) is not int or type(end) is not int:
        raise SpanRangeError("补全来源范围无效")
    if not isinstance(text, str) or not isinstance(suggestion_id, str):
        raise SpanRangeError("补全来源范围无效")
    return start, end, text, suggestion_id


def validate_wire_spans(text: str, spans: Any) -> list[dict[str, Any]]:
    """校验 wire UTF-16 区间并返回按 start 排序的规范副本。

    范围内必须有原文（``text`` 逐字等于选中片段）、不能落在代理对中间、
    不能重叠；空正文只允许空列表。返回的列表仍是 wire 坐标。
    """
    if not isinstance(text, str):
        raise SpanRangeError("补全来源范围无效")
    if isinstance(spans, (str, bytes, dict)) or not isinstance(spans, (list, tuple)):
        raise SpanRangeError("补全来源范围无效")
    if len(spans) > MAX_ACCEPTED_SPANS:
        raise SpanRangeError("补全来源数量超过上限")
    encoded = text.encode("utf-16-le")
    total = len(encoded) // 2
    parsed: list[dict[str, Any]] = []
    for item in spans:
        start, end, value, suggestion_id = _wire_span(item)
        if not 0 <= start < end <= total:
            raise SpanRangeError("补全来源范围无效")
        try:
            prefix = encoded[: start * 2].decode("utf-16-le")
            selection = encoded[start * 2 : end * 2].decode("utf-16-le")
        except UnicodeDecodeError as exc:
            # 切在代理对中间：两端都不是合法文本边界。
            raise SpanRangeError("补全来源范围无效") from exc
        if selection != value:
            raise SpanRangeError("补全文本已变化，请刷新来源标记")
        parsed.append(
            {
                "start": start,
                "end": end,
                "text": selection,
                "suggestion_id": suggestion_id,
            }
        )
    parsed.sort(key=lambda span: span["start"])
    previous_end = 0
    for span in parsed:
        if span["start"] < previous_end:
            raise SpanRangeError("补全来源范围无效或重叠")
        previous_end = span["end"]
    return parsed


def wire_to_codepoints(text: str, wire_spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把已校验的 wire 区间转换为 revision_spans 的 code point 区间。"""
    if not wire_spans:
        return []
    encoded = text.encode("utf-16-le")
    converted: list[dict[str, Any]] = []
    for span in wire_spans:
        start, end = int(span["start"]), int(span["end"])
        try:
            prefix = encoded[: start * 2].decode("utf-16-le")
            selection = encoded[start * 2 : end * 2].decode("utf-16-le")
        except UnicodeDecodeError as exc:
            raise SpanRangeError("补全来源范围无效") from exc
        converted.append(
            {
                "start": len(prefix),
                "end": len(prefix) + len(selection),
                "text": selection,
                "suggestion_id": span["suggestion_id"],
            }
        )
    return converted


def normalize_accepted_spans(text: str, spans: Any) -> list[dict[str, Any]]:
    """校验 wire 区间并返回 revision_spans 使用的 code point 区间。"""
    return wire_to_codepoints(text, validate_wire_spans(text, spans))


def encode_wire_spans(spans: list[dict[str, Any]]) -> str:
    """草稿业务列的规范 JSON 文本。

    与 ``sync.schema.canonical_json`` 同口径（键排序/紧凑分隔符/保留
    Unicode），但在本模块内直接序列化：spans 是 db/backup/details 共用的
    叶子模块，不能反向导入 sync 包（会在 sync 初始化时形成循环导入）。
    """
    return json.dumps(
        spans, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def decode_wire_spans(value: str | None) -> list[dict[str, Any]]:
    """读取草稿业务列。``NULL`` 表示旧来源未知，按空列表读取。"""
    if value is None:
        return []
    try:
        spans = json.loads(value)
    except (TypeError, ValueError) as exc:
        raise SpanRangeError("草稿来源不是合法 JSON") from exc
    if not isinstance(spans, list):
        raise SpanRangeError("草稿来源必须是列表")
    decoded: list[dict[str, Any]] = []
    for item in spans:
        start, end, text, suggestion_id = _wire_span(item)
        if not 0 <= start < end:
            raise SpanRangeError("草稿来源范围无效")
        decoded.append(
            {
                "start": start,
                "end": end,
                "text": text,
                "suggestion_id": suggestion_id,
            }
        )
    return decoded
