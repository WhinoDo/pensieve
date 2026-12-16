"""证据定位与校验引擎（计划 §7.5、D03）。

模型返回原文引用和块标识，应用在固定 revision 中精确定位并验证，
不信任模型计算的数字偏移。范围以 Unicode code point 计、左闭右开。
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from typing import Any

# 引用在同一文本中出现多次时，结合块/段落定位；仍不唯一 → 不可自动接受
MAX_QUOTE_OCCURRENCES = 3


@dataclass
class EvidenceSpan:
    quote: str
    block: str | None
    start: int  # Unicode code point index，左闭
    end: int  # 右开
    occurrence_index: int = 0
    unique: bool = True


@dataclass
class EvidenceCheck:
    ok: bool
    spans: list[EvidenceSpan] = field(default_factory=list)
    # 与传入 evidence 逐项对齐（定位失败的项为 None）。spans 只含成功项，
    # 按 spans 下标回填会在有失败项时整体错位。
    spans_by_index: list[EvidenceSpan | None] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    unknown_fields: list[str] = field(default_factory=list)


def to_codepoint_index(text: str, char_index: int) -> int:
    """把 Python 字符串索引（码位）校验为合法位置。

    Python 3 的 str 索引即 Unicode code point，组合字符天然占一码位。
    这里只做边界检查，保证区间合法。
    """
    if char_index < 0 or char_index > len(text):
        raise ValueError(f"位置越界：{char_index} / {len(text)}")
    return char_index


def locate_quote(
    text: str,
    quote: str,
    *,
    block: str | None = None,
    block_text: str | None = None,
    occurrence_index: int = 0,
) -> EvidenceSpan | None:
    """在原文中定位引用。优先在块文本中找，再全文。

    返回左闭右开区间 [start, end)（Unicode code point）。
    引用不存在返回 None；多次出现时记录 occurrence_index。
    """
    if not quote or not quote.strip():
        return None

    search_in = text
    base_offset = 0
    if block_text and block_text is not text:
        # 块文本必须在全文中真实定位到才可信；找不到时不能保留 base_offset=0
        # 继续按块内坐标计数，否则会拼出指向无关文本的伪 span
        idx = text.find(block_text)
        if idx >= 0:
            search_in = block_text
            base_offset = idx

    # 收集所有出现位置
    positions: list[int] = []
    start = 0
    while True:
        found = search_in.find(quote, start)
        if found < 0:
            break
        positions.append(found)
        start = found + 1
        if len(positions) > MAX_QUOTE_OCCURRENCES:
            break

    if not positions and block_text:
        # 块内找不到，退回全文
        return locate_quote(text, quote, block=block, block_text=None, occurrence_index=occurrence_index)

    if not positions:
        return None

    if occurrence_index >= len(positions):
        return None

    pos = positions[occurrence_index]
    absolute = pos + base_offset
    start_idx = to_codepoint_index(text, absolute)
    end_idx = to_codepoint_index(text, absolute + len(quote))
    return EvidenceSpan(
        quote=quote,
        block=block,
        start=start_idx,
        end=end_idx,
        occurrence_index=occurrence_index,
        unique=len(positions) == 1,
    )


def validate_evidence_list(
    revision_text: str,
    evidence: list[dict[str, Any]],
    *,
    blocks: dict[str, str] | None = None,
) -> EvidenceCheck:
    """校验一组证据引用是否能在 revision 中唯一定位。

    blocks: {块名: 块文本} 用于块内定位（与 template.parse 的结果对齐）。
    """
    result = EvidenceCheck(ok=True)
    if not evidence:
        result.ok = False
        result.problems.append("至少需要一条证据引用")
        return result

    for entry in evidence:
        result.spans_by_index.append(None)
        if not isinstance(entry, dict):
            result.ok = False
            result.problems.append("证据项必须是对象")
            continue
        quote = entry.get("quote")
        block = entry.get("block")
        span_hint = entry.get("span")

        if not isinstance(quote, str) or not quote.strip():
            result.ok = False
            result.problems.append("证据缺少有效 quote")
            continue

        block_text = (blocks or {}).get(block) if block and blocks else None
        try:
            span = locate_quote(revision_text, quote, block=block, block_text=block_text)
        except ValueError:
            # 定位越界（如 block_text 失配导致偏移错乱）按单项证据问题上报，
            # 不得中断整批候选的校验
            result.ok = False
            result.problems.append(f"引用定位越界：「{quote[:30]}…」")
            continue
        if span is None:
            result.ok = False
            result.problems.append(f"引用在原文中找不到：「{quote[:30]}…」")
            continue

        if not span.unique:
            # 多次出现：若应用侧给了 span 且吻合，可接受；否则待澄清
            if span_hint and isinstance(span_hint, (list, tuple)) and len(span_hint) == 2:
                try:
                    hinted_start, hinted_end = int(span_hint[0]), int(span_hint[1])
                    if hinted_start == span.start and hinted_end == span.end:
                        span.unique = True  # 显式定位
                    else:
                        result.problems.append(
                            f"引用出现多次且 span 不匹配：「{quote[:20]}…」"
                        )
                        result.ok = False
                        continue
                except (TypeError, ValueError):
                    result.ok = False
                    result.problems.append("span 格式非法")
                    continue
            else:
                result.problems.append(
                    f"引用出现多次，无法唯一定位：「{quote[:20]}…」"
                )
                result.ok = False
                continue

        # 模型给的 span 若存在，必须与实际定位一致
        if span_hint and isinstance(span_hint, (list, tuple)) and len(span_hint) == 2:
            try:
                hs, he = int(span_hint[0]), int(span_hint[1])
                if hs != span.start or he != span.end:
                    result.problems.append(
                        f"span 与实际定位不一致：声明 [{hs},{he})，实际 [{span.start},{span.end})"
                    )
                    result.ok = False
                    continue
            except (TypeError, ValueError):
                result.ok = False
                result.problems.append("span 格式非法")
                continue

        result.spans.append(span)
        result.spans_by_index[-1] = span

    return result


def check_quote_supports_conclusion(
    quote: str,
    display_text: str,
    payload: dict[str, Any],
) -> tuple[bool, list[str]]:
    """基础支撑检查：结论关键信息是否在引用中可找到线索。

    这是启发式，不能替代人工审阅；只在明显不相关时标记。
    """
    problems: list[str] = []
    if not quote.strip():
        return False, ["引用为空"]

    # 抽取 payload 中字符串值，看是否有显著词出现在引用里
    keywords: list[str] = []
    if display_text.strip():
        # display_text 本身也按文档约定的 2-gram 重叠参与计算
        keywords.append(display_text)
    for value in payload.values():
        if isinstance(value, str) and len(value) >= 2:
            keywords.append(value)
        elif isinstance(value, list):
            for v in value:
                if isinstance(v, str) and len(v) >= 2:
                    keywords.append(v)

    # display_text 的 2-gram 与 quote 的重叠率
    quote_compact = "".join(quote.split())
    overlap = 0
    total = 0
    for kw in keywords[:6]:
        compact_kw = "".join(kw.split())
        total += 1
        # 关键词的任意 2 连字出现在引用中即算弱支撑
        found = False
        for i in range(max(1, len(compact_kw) - 1)):
            bigram = compact_kw[i : i + 2]
            if bigram and bigram in quote_compact:
                found = True
                break
        if found:
            overlap += 1

    if total > 0 and overlap == 0:
        problems.append("结论关键词与引用无明显重叠，请人工核对")
    return len(problems) == 0, problems


def annotate_candidates(
    revision_text: str,
    candidates: list[dict[str, Any]],
    *,
    blocks: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """给候选附加证据校验结果：span 修正、状态建议、问题列表。

    - 引用定位成功：回填 span
    - 唯一且支撑充分：review_status 保持 proposed
    - 出现多次/不匹配：needs_clarification
    - 找不到引用：rejected（无来源的模型结论不能进入 approved）
    """
    annotated: list[dict[str, Any]] = []
    for cand in candidates:
        item = dict(cand)
        evidence = item.get("evidence") or []
        check = validate_evidence_list(revision_text, evidence, blocks=blocks)
        quality = dict(item.get("quality") or {})
        quality["evidence_ok"] = check.ok
        quality["evidence_problems"] = check.problems

        # 回填 span：spans_by_index 与 evidence 逐项对齐，定位失败的项不回填
        new_evidence = []
        for idx, entry in enumerate(evidence):
            entry_copy = dict(entry) if isinstance(entry, dict) else {"quote": None}
            span = check.spans_by_index[idx] if idx < len(check.spans_by_index) else None
            if span is not None:
                entry_copy["span"] = [span.start, span.end]
            new_evidence.append(entry_copy)
        item["evidence"] = new_evidence

        if not check.ok:
            # 无任何引用或全部找不到 → 拒收（无来源的模型结论不能进 approved）
            has_quote = any(
                isinstance(ev, dict) and str(ev.get("quote") or "").strip()
                for ev in (item.get("evidence") or [])
            )
            all_missing = all("找不到" in p for p in check.problems) and check.problems
            if not has_quote or all_missing:
                item["review_status"] = "rejected"
                quality["reject_reason"] = (
                    "no_evidence" if not has_quote else "evidence_not_found"
                )
            else:
                item["review_status"] = "needs_clarification"
        else:
            # 支撑启发式
            quote = ""
            for ev in new_evidence:
                if isinstance(ev, dict) and ev.get("quote"):
                    quote = str(ev["quote"])
                    break
            supported, support_problems = check_quote_supports_conclusion(
                quote, item.get("display_text") or "", item.get("payload") or {}
            )
            if not supported:
                quality["support_problems"] = support_problems
                item["review_status"] = "needs_clarification"

        item["quality"] = quality
        annotated.append(item)
    return annotated


def normalize_text(text: str) -> str:
    """文本规范化：NFC 统一组合字符，保留原文另行保存。"""
    return unicodedata.normalize("NFC", text)
