"""把标注完成的案例转成 AgentJev（text_jev_train）训练数据行。

输出行与上游 typed-decisions parquet 的行同构：id / workflow / state /
questions / gold 五个字段，其中三个对象序列化为 JSON 字符串，这样
`scripts/prepare_data.py::convert()` 的读取逻辑可以原样消费。Colab 侧
配套的 `tools/prepare_pensieve_data.py` 负责案例级切分并调用上游转换。
"""

from __future__ import annotations

import json
from typing import Any

from .schema import SchemaError

MAX_SCORE_LEVELS = 10


def _require_distinct(values: list[str], row_id: str, qid: str) -> None:
    seen: set[str] = set()
    for value in values:
        if value in seen:
            raise SchemaError(f"{row_id} 的问题 {qid} 存在重复的候选描述：{value}，上游训练会拒绝")
        seen.add(value)


def to_agentjev_case(row: dict[str, Any]) -> dict[str, str]:
    """把一条标注行转成 AgentJev 案例行；校验上游合同会拒绝的边界。

    保留 group_id（来源组）供下游按组切分，防止同源样本跨分区泄漏。
    """
    row_id = str(row.get("id", "?"))
    questions = row.get("questions") or {}
    # 逐项断类型：questions 必须是 mapping、每个 question 必须是对象，
    # 否则 question.get() 会抛 AttributeError，而调用方只翻译 SchemaError，
    # 结果是一路裸 500。
    if not isinstance(questions, dict):
        raise SchemaError(f"{row_id} 的 questions 必须是对象")
    for qid, question in questions.items():
        if not isinstance(question, dict):
            raise SchemaError(f"{row_id} 的问题 {qid} 必须是对象")
        qtype = question.get("type")
        if qtype == "score":
            levels = [str(item) for item in (question.get("criteria") or [])]
            if not 2 <= len(levels) <= MAX_SCORE_LEVELS:
                raise SchemaError(
                    f"{row_id} 的问题 {qid} 评分档位需要 2–{MAX_SCORE_LEVELS} 个（当前 {len(levels)}）"
                )
            _require_distinct(levels, row_id, qid)
        elif qtype == "choice":
            criteria = question.get("criteria") or {}
            _require_distinct([str(value) for value in criteria.values()], row_id, qid)

    cleaned: dict[str, Any] = {}
    for qid, question in questions.items():
        # 上游 convert() 对 noul 直接透传 criteria，None 会被 contract 拒绝
        if question.get("type") == "noul" and not question.get("criteria"):
            question = {key: value for key, value in question.items() if key != "criteria"}
        cleaned[qid] = question

    # 缺关键字段的坏行给出可读错误，而不是裸 KeyError
    for key in ("id", "workflow", "state", "gold"):
        if key not in row:
            raise SchemaError(f"标注行缺少字段 {key}：{row_id}")
    # 序列化前确认可 JSON 化：否则 json.dumps 抛 TypeError，同样逃逸成裸 500
    try:
        state_json = json.dumps(row["state"], ensure_ascii=False, separators=(",", ":"))
        questions_json = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
        gold_json = json.dumps(row["gold"], ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise SchemaError(f"{row_id} 含无法序列化的内容：{exc}") from exc

    return {
        "id": row["id"],
        "group_id": row.get("group_id", ""),  # 来源组：dia-日期 或事件 lineage
        "workflow": row["workflow"],
        "state": state_json,
        "questions": questions_json,
        "gold": gold_json,
    }


def to_agentjev_cases(rows: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [to_agentjev_case(row) for row in rows]
