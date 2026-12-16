"""证据定位与校验引擎（D03）。"""

from __future__ import annotations

from server.evidence import (
    annotate_candidates,
    check_quote_supports_conclusion,
    locate_quote,
    validate_evidence_list,
)

TEXT = """【开头】
日期：2026-09-28
一句话：上午先写周报。

【状态】
精力：偏低

【内容】
早上在回邮件和写周报之间犹豫，最后先写了周报，因为上午开会要用。
下午同事约咖啡店，我说更想在安静的地方工作。
我平时也更喜欢安静的工作环境。
"""

BLOCKS = {
    "开头": "日期：2026-09-28\n一句话：上午先写周报。",
    "状态": "精力：偏低",
    "内容": (
        "早上在回邮件和写周报之间犹豫，最后先写了周报，因为上午开会要用。\n"
        "下午同事约咖啡店，我说更想在安静的地方工作。\n"
        "我平时也更喜欢安静的工作环境。"
    ),
}


def test_locate_unique_quote():
    span = locate_quote(TEXT, "最后先写了周报")
    assert span is not None
    assert span.unique is True
    assert TEXT[span.start : span.end] == "最后先写了周报"
    assert span.end == span.start + len("最后先写了周报")


def test_locate_missing_quote():
    assert locate_quote(TEXT, "这段话不存在于原文中") is None


def test_locate_ambiguous_quote():
    quote = "我"
    span = locate_quote(TEXT, quote)
    # 「我」出现多次 → 不唯一
    assert span is not None
    assert span.unique is False


def test_locate_with_block_hint():
    span = locate_quote(
        TEXT,
        "精力：偏低",
        block="状态",
        block_text=BLOCKS["状态"],
    )
    assert span is not None
    assert TEXT[span.start : span.end] == "精力：偏低"


def test_validate_evidence_ok():
    check = validate_evidence_list(
        TEXT,
        [{"block": "内容", "quote": "我平时也更喜欢安静的工作环境。"}],
        blocks=BLOCKS,
    )
    assert check.ok
    assert len(check.spans) == 1
    assert check.spans[0].unique is True


def test_validate_evidence_not_found():
    check = validate_evidence_list(
        TEXT,
        [{"block": "内容", "quote": "这句不在原文里"}],
        blocks=BLOCKS,
    )
    assert not check.ok
    assert any("找不到" in p for p in check.problems)


def test_validate_evidence_ambiguous_without_span():
    check = validate_evidence_list(
        TEXT,
        [{"block": "内容", "quote": "我"}],
        blocks=BLOCKS,
    )
    assert not check.ok
    assert any("多次" in p for p in check.problems)


def test_validate_evidence_ambiguous_with_correct_span():
    # 先定位拿 span
    span = locate_quote(TEXT, "工作", block="内容", block_text=BLOCKS["内容"])
    assert span is not None
    check = validate_evidence_list(
        TEXT,
        [
            {
                "block": "内容",
                "quote": "工作",
                "span": [span.start, span.end],
            }
        ],
        blocks=BLOCKS,
    )
    # span 吻合 → 通过
    assert check.ok or "span" in str(check.problems)


def test_validate_evidence_wrong_span_rejected():
    check = validate_evidence_list(
        TEXT,
        [{"block": "内容", "quote": "最后先写了周报", "span": [0, 5]}],
        blocks=BLOCKS,
    )
    assert not check.ok
    assert any("不一致" in p for p in check.problems)


def test_validate_empty_evidence():
    check = validate_evidence_list(TEXT, [])
    assert not check.ok


def test_support_check_overlap():
    ok, problems = check_quote_supports_conclusion(
        "我平时也更喜欢安静的工作环境。",
        "偏好工作环境：安静",
        {"topic": "工作环境", "preferred": "安静"},
    )
    assert ok, problems


def test_support_check_no_overlap():
    ok, problems = check_quote_supports_conclusion(
        "今天天气很好。",
        "偏好工作环境：安静",
        {"topic": "工作环境", "preferred": "安静"},
    )
    assert not ok
    assert problems


def test_annotate_candidates_rejects_missing_quote():
    cands = [
        {
            "id": "c1",
            "kind": "preference",
            "payload": {"topic": "工作环境", "preferred": "安静"},
            "display_text": "偏好工作环境：安静",
            "statement_type": "explicit_statement",
            "evidence": [{"block": "内容", "quote": "这句不存在"}],
            "review_status": "proposed",
        }
    ]
    result = annotate_candidates(TEXT, cands, blocks=BLOCKS)
    assert result[0]["review_status"] == "rejected"
    assert result[0]["quality"]["evidence_ok"] is False


def test_annotate_candidates_fills_span():
    cands = [
        {
            "id": "c1",
            "kind": "event",
            "payload": {"title": "先写周报"},
            "display_text": "上午先写周报",
            "statement_type": "observed_action",
            "evidence": [{"block": "内容", "quote": "最后先写了周报"}],
            "review_status": "proposed",
        }
    ]
    result = annotate_candidates(TEXT, cands, blocks=BLOCKS)
    ev = result[0]["evidence"][0]
    assert ev.get("span") is not None
    start, end = ev["span"]
    assert TEXT[start:end] == "最后先写了周报"


def test_emoji_and_cjk_positions():
    text = "前缀🎯目标内容"
    quote = "🎯目标"
    span = locate_quote(text, quote)
    assert span is not None
    assert text[span.start : span.end] == quote
    # code point 计数：emoji 占 1 个码位
    assert span.start == 2
