"""Schema v2 validation shared by API handlers and generation."""

from __future__ import annotations

import math
import re
from typing import Any
from datetime import datetime

WORKFLOWS = {"morning_plan", "conflict", "rest_vs_work"}
SOURCES = {"real", "reconstructed", "synthetic", "demo"}
TIME_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?(?:Z|(?P<sign>[+-])(?P<oh>\d{2}):(?P<om>\d{2}))$"
)
OPTION_KEY_RE = re.compile(r"^[A-H]$")


class SchemaError(ValueError):
    pass


def _require_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SchemaError(f"{field} 不能为空")
    return value


def _is_object(value: Any) -> bool:
    return isinstance(value, dict)


def validate_time(value: str) -> None:
    match = TIME_RE.match(value)
    if not match:
        raise SchemaError(f"时间格式无效：{value}")
    year, month, day = int(match.group(1)[:4]), int(match.group(1)[5:7]), int(match.group(1)[8:10])
    hour, minute = int(match.group(2)), int(match.group(3))
    second = int(match.group(4) or 0)
    # 时区偏移只被正则收下，不代表合法：+99:99 这类要在此挡住
    if match.group("sign"):
        offset_hours, offset_minutes = int(match.group("oh")), int(match.group("om"))
        if offset_hours > 23 or offset_minutes > 59:
            raise SchemaError(f"时间格式无效：{value}")
    try:
        datetime(year, month, day, hour, minute, second)
    except ValueError as exc:
        raise SchemaError(f"时间不存在：{value}") from exc


def question_keys(question: dict[str, Any]) -> list[str]:
    if not _is_object(question):
        raise SchemaError("问题定义必须是对象")
    unknown = set(question) - {"type", "instructions", "criteria"}
    if unknown:
        raise SchemaError("问题包含当前训练格式不支持的字段")
    qtype = question.get("type")
    instructions = _require_text(question.get("instructions"), "问题说明")
    criteria = question.get("criteria")
    if qtype == "choice":
        if not _is_object(criteria) or len(criteria) < 2:
            raise SchemaError("选择题至少需要两个选项")
        for key, label in criteria.items():
            _require_text(key, "选项名称")
            _require_text(label, "选项描述")
            if not re.fullmatch(r"[A-Z]{1,2}", key):
                raise SchemaError("选项名称需要是 A–Z 的字母")
        return list(criteria.keys())
    if qtype == "score":
        if not isinstance(criteria, list) or len(criteria) < 2:
            raise SchemaError("评分题需要有序档位列表")
        for item in criteria:
            _require_text(item, "评分档位")
        return [str(i) for i in range(len(criteria))]
    if qtype == "noul":
        if criteria not in (None, [], {}):
            raise SchemaError("是非题不需要 criteria")
        return ["false", "true"]
    raise SchemaError(f"不支持的问题类型：{qtype}")


def gold_for(question: dict[str, Any], key: str) -> dict[str, Any]:
    keys = question_keys(question)
    if key not in keys:
        raise SchemaError("答案不在选项中")
    qtype = question["type"]
    if qtype == "choice":
        answer: Any = key
    elif qtype == "score":
        answer = int(key)
    else:
        answer = key == "true"
    return {
        "answer": answer,
        "probabilities": {k: (1.0 if k == key else 0.0) for k in keys},
    }


def validate_gold(question: dict[str, Any], gold: Any, qid: str) -> None:
    keys = question_keys(question)
    if not _is_object(gold):
        raise SchemaError(f"{qid} 的答案必须是对象")
    if "answer" not in gold or "probabilities" not in gold:
        raise SchemaError(f"{qid} 的答案缺少 answer 或 probabilities")
    probs = gold["probabilities"]
    if not _is_object(probs):
        raise SchemaError(f"{qid} 的概率必须是对象")
    if set(probs) != set(keys) or len(probs) != len(keys):
        raise SchemaError(f"{qid} 的概率键不匹配")
    values = []
    for key in keys:
        value = probs[key]
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise SchemaError("概率需要是 0 到 1 的有限数值")
        number = float(value)
        if not math.isfinite(number) or number < 0 or number > 1:
            raise SchemaError("概率需要是 0 到 1 的有限数值")
        values.append(number)
    if abs(sum(values) - 1.0) > 1e-6:
        raise SchemaError("概率总和必须为 1")
    best = keys[values.index(max(values))]
    qtype = question["type"]
    answer = gold["answer"]
    # 先按题型校验 answer 的类型：Python 里 True == 1、1 == True，不校验的话
    # noul 会接受 1/0 当布尔，score 会接受 True 当整数。
    if qtype == "choice" and not isinstance(answer, str):
        raise SchemaError(f"{qid} 的 answer 必须是选项字符串")
    if qtype == "score" and (not isinstance(answer, int) or isinstance(answer, bool)):
        raise SchemaError(f"{qid} 的 answer 必须是整数")
    if qtype == "noul" and not isinstance(answer, bool):
        raise SchemaError(f"{qid} 的 answer 必须是布尔值")
    if qtype == "choice" and answer != best:
        raise SchemaError(f"{qid} 的 answer 与最大概率不一致")
    if qtype == "score" and answer != int(best):
        raise SchemaError(f"{qid} 的 answer 与最大概率不一致")
    if qtype == "noul" and answer != (best == "true"):
        raise SchemaError(f"{qid} 的 answer 与最大概率不一致")


def validate_row(row: Any, allow_unanswered: bool = False) -> dict[str, Any]:
    if not _is_object(row):
        raise SchemaError("记录必须是对象")
    for key in ("id", "group_id", "observed_at", "label_version", "workflow"):
        _require_text(row.get(key), key)
    if row.get("schema_version") != 2:
        raise SchemaError("schema_version 必须为 2")
    if row.get("workflow") not in WORKFLOWS:
        raise SchemaError("workflow 不在支持列表中")
    # 先断类型再做集合成员判断：source 若是 list/dict，未哈希会抛
    # TypeError: unhashable type，而不是期望的 SchemaError。
    _require_text(row.get("source"), "source")
    if row.get("source") not in SOURCES:
        raise SchemaError("source 不在支持列表中")
    if not isinstance(row.get("reviewed"), bool):
        raise SchemaError("reviewed 必须是布尔值")
    validate_time(row["observed_at"])
    state = row.get("state")
    if not _is_object(state):
        raise SchemaError("缺少 state")
    minutes = state.get("available_minutes")
    if not isinstance(minutes, (int, float)) or isinstance(minutes, bool):
        raise SchemaError("available_minutes 必须是数值")
    # NaN / Infinity 同样是 float 且 < 0 为假，会静默通过；与概率校验保持一致
    if not math.isfinite(minutes):
        raise SchemaError("available_minutes 必须是有限数值")
    if minutes < 0:
        raise SchemaError("available_minutes 不能为负")
    for key in ("datetime", "energy", "current_goal"):
        _require_text(state.get(key), f"state.{key}")
    validate_time(state["datetime"])
    if not isinstance(state.get("constraints"), list):
        raise SchemaError("constraints 必须是列表")
    for item in state["constraints"]:
        _require_text(item, "constraint")
    tasks = state.get("tasks")
    if not isinstance(tasks, list) or not (2 <= len(tasks) <= 8):
        raise SchemaError("候选行动需要 2–8 个")
    seen_keys: set[str] = set()
    for task in tasks:
        if not _is_object(task):
            raise SchemaError("候选行动字段无效")
        for key in ("id", "action", "duration_minutes", "deadline", "delay_cost"):
            if key not in task:
                raise SchemaError("候选行动字段无效")
        task_id = task.get("id")
        if not isinstance(task_id, str) or not OPTION_KEY_RE.match(task_id):
            raise SchemaError("行动标识需要是 A–H")
        if task_id in seen_keys:
            raise SchemaError("候选行动标识重复")
        seen_keys.add(task_id)
        _require_text(task.get("action"), "候选行动")
        duration = task.get("duration_minutes")
        if duration is not None and (
            not isinstance(duration, (int, float))
            or isinstance(duration, bool)
            or duration < 0
            or not float(duration).is_integer()
        ):
            raise SchemaError("行动耗时应为非负整数或 null")
        if task.get("deadline") is not None:
            _require_text(task.get("deadline"), "deadline")
        if task.get("delay_cost") is not None:
            _require_text(task.get("delay_cost"), "delay_cost")
    questions = row.get("questions")
    if not _is_object(questions) or not questions:
        raise SchemaError("至少需要一个问题")
    gold = row.get("gold")
    if not _is_object(gold):
        raise SchemaError("gold 必须是对象")
    for qid, question in questions.items():
        _require_text(qid, "问题 ID")
        question_keys(question)
        if qid not in gold:
            if not allow_unanswered:
                raise SchemaError(f"{qid} 缺少答案")
            continue
        validate_gold(question, gold[qid], qid)
    for qid in gold:
        if qid not in questions:
            raise SchemaError("答案中包含未知的问题")
    if row.get("reviewed") and (not gold or any(qid not in gold for qid in questions)):
        raise SchemaError("已确认的记录必须完成全部答案")
    return row


def parse_import(content: str) -> dict[str, Any]:
    text = content.lstrip("\ufeff").strip()
    if not text:
        raise SchemaError("导入内容为空")
    try:
        import json

        parsed = json.loads(text)
    except json.JSONDecodeError:
        rows = []
        for index, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise SchemaError(f"第 {index} 行不是有效的 JSON") from exc
        parsed = rows
    if isinstance(parsed, dict) and parsed.get("format") == "pensieve-backup":
        records_list = parsed.get("records", [])
        # json.loads 会把 "records": null / 标量原样收下，直接迭代抛裸 TypeError
        if not isinstance(records_list, list):
            raise SchemaError("备份 records 必须是列表")
        records = []
        for item in records_list:
            if not _is_object(item) or "row" not in item:
                raise SchemaError("备份记录格式无效")
            row = item["row"]
            if not _is_object(row):
                raise SchemaError("备份记录格式无效")
            validate_row(row, allow_unanswered=not row.get("reviewed"))
            records.append({"row": row, "skipped": bool(item.get("skipped"))})
        return {"records": records, "editor_draft": parsed.get("editorDraft")}
    rows = parsed if isinstance(parsed, list) else [parsed]
    records = []
    for row in rows:
        validate_row(row, allow_unanswered=not (row.get("reviewed") if _is_object(row) else False))
        records.append({"row": row, "skipped": False})
    return {"records": records, "editor_draft": None}
