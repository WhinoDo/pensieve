"""Sustainable question generation: LLM first, deterministic templates as fallback."""

from __future__ import annotations

import json
import logging
import os
import random
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from .schema import SchemaError, validate_row

logger = logging.getLogger(__name__)

WORKFLOWS = ("morning_plan", "conflict", "rest_vs_work")

DOMAINS = [
    ("早餐｜省时间还是慢慢吃", ["08:10 必须出门", "家中有鸡蛋和面包", "楼下早餐店约排队 5 分钟"]),
    ("家务｜先洗衣还是整理厨房", ["衣物够穿两天", "厨房台面有昨晚的餐具", "午后要外出"]),
    ("采购｜小店方便还是超市齐全", ["家里有米和鸡蛋", "小店往返 15 分钟但品类少", "超市往返加购物 40 分钟"]),
    ("出行｜直达公交还是换乘地铁", ["公交 25 分钟但可能堵车", "地铁换乘一次共 35 分钟", "目的地附近停车位紧张"]),
    ("学习｜精读一节还是快速浏览", ["明天讨论会要用到这篇", "全文 12 页", "手头还有未回消息"]),
    ("社交｜赴约还是改期", ["朋友临时约晚饭", "今晚原计划整理房间", "往返约 40 分钟"]),
    ("消费｜现在买还是再等等", ["购物车里有一件必需品", "本周有折扣但预算偏紧", "家里旧的还能用几天"]),
    ("休息｜先躺一会儿还是出门走走", ["下午还有两小时空档", "昨晚只睡了 5 小时", "窗外天气不错"]),
]

ENERGY_VARIANTS = {
    "low": ["很疲惫，只想少做决定", "睡眠不足，注意力一般", "刚忙完，精力偏低"],
    "normal": ["精力正常", "精神还好", "状态平稳"],
    "high": ["精力充沛", "头脑清醒，想推进事情", "状态很好"],
}

TIME_BUDGETS = {
    "low": [90, 120, 180],
    "medium": [45, 60, 75],
    "high": [20, 30, 40],
}

LLM_PROMPT = """你是个人决策数据集的出题助手。请生成 {count} 条**合成**决策场景，用于训练个人偏好模型。
必须是合法 JSON 数组，不要 Markdown 代码围栏。每条对象字段与下面完全一致：

{{
  "schema_version": 2,
  "id": "syn-{{slug}}-{{seq}}",
  "group_id": "syn-group-{{slug}}-{{seq}}",
  "observed_at": "ISO8601 含 +08:00 时区",
  "source": "synthetic",
  "reviewed": false,
  "label_version": "v1",
  "workflow": "morning_plan | conflict | rest_vs_work",
  "state": {{
    "datetime": "与 observed_at 相同",
    "available_minutes": 20-180 的整数,
    "energy": "一句话精力描述",
    "current_goal": "具体目标，含取舍",
    "constraints": ["2-4 条当时可知的约束"],
    "tasks": [
      {{"id": "A", "action": "具体行动", "duration_minutes": 10-90 或 null, "deadline": "当时可知的截止或 null", "delay_cost": "推迟后果或 '未知'"}}
    ]
  }},
  "questions": {{
    "next_action": {{
      "type": "choice",
      "instructions": "假如你遇到这个场景，你更认可哪一种下一步行动？没有标准答案，不想回答可以跳过。",
      "criteria": {{"A": "与 tasks 中 A 的 action 相同", "B": "...", "C": "..."}}
    }}
  }},
  "gold": {{}}
}}

硬性要求：
1. 每条 2–8 个候选行动，行动彼此可区分，不能是“认真做事 vs 无意义刷手机”这种无取舍对立。
2. 只写决策当时可知的信息，不要写事后结果；不知道的用 null 或“未知”。
3. 覆盖目标：workflow 优先 {workflows}；能量档 {energies}；时间压力 {pressures}；允许包含信息不全的场景。
4. id 必须全局唯一，使用 syn- 前缀。
5. source 固定为 synthetic，reviewed 固定为 false，gold 固定为空对象。
6. 使用中文。
只返回 JSON 数组。"""


def _infer_energy(energy: str, available: float) -> str:
    text = energy.lower()
    if any(token in text for token in ("疲惫", "不足", "低", "困", "累", "只想")):
        return "low"
    if any(token in text for token in ("充沛", "很好", "清醒", "状态好")):
        return "high"
    if available is not None and available <= 30:
        return "low"
    return "normal"


# 压力分档的边界直接由 TIME_BUDGETS 推导：此前这里写死 available<=30/<=60，
# 与 [20,30,40]/[45,60,75] 的实际取值对不上（40 分钟的 high 档被判成 medium，
# 75 分钟的 medium 档被判成 low），模板生成与反推的 round-trip 就此断裂。
_PRESSURE_HIGH_MAX = max(TIME_BUDGETS["high"])
_PRESSURE_MEDIUM_MAX = max(TIME_BUDGETS["medium"])
_PRESSURE_LOW_MIN = min(TIME_BUDGETS["low"])


def _infer_pressure(available: float, tasks: list[dict[str, Any]]) -> str:
    deadlines = []
    for task in tasks:
        deadline = str(task.get("deadline") or "")
        if any(token in deadline for token in ("今天", "小时", "必须", "马上", "立即")):
            deadlines.append("high")
        elif deadline and deadline != "未知":
            deadlines.append("medium")
    if not deadlines:
        return "low" if available >= _PRESSURE_LOW_MIN else "medium"
    if "high" in deadlines or available <= _PRESSURE_HIGH_MAX:
        return "high"
    if available <= _PRESSURE_MEDIUM_MAX:
        return "medium"
    return "low"


def _infer_info_gap(row: dict[str, Any]) -> str:
    state = row.get("state", {})
    texts = [str(state.get("energy") or ""), str(state.get("current_goal") or "")]
    texts.extend(str(item) for item in state.get("constraints") or [])
    for task in state.get("tasks") or []:
        texts.append(str(task.get("delay_cost") or ""))
        texts.append(str(task.get("deadline") or ""))
    blob = " ".join(texts)
    if any(token in blob for token in ("未知", "不确定", "不清楚", "留空", "没说明")):
        return "missing"
    return "complete"


def describe_row(row: dict[str, Any]) -> dict[str, str]:
    state = row.get("state", {})
    available = float(state.get("available_minutes") or 0)
    return {
        "workflow": row.get("workflow") or "",
        "energy": _infer_energy(str(state.get("energy") or ""), available),
        "time_pressure": _infer_pressure(available, list(state.get("tasks") or [])),
        "info_gap": _infer_info_gap(row),
    }


def coverage_report(rows: list[dict[str, Any]]) -> dict[str, Any]:
    dims = {
        "workflow": {name: 0 for name in WORKFLOWS},
        "energy": {"low": 0, "normal": 0, "high": 0},
        "time_pressure": {"low": 0, "medium": 0, "high": 0},
        "info_gap": {"complete": 0, "missing": 0},
    }
    for row in rows:
        tags = describe_row(row)
        for dim, value in tags.items():
            if value in dims[dim]:
                dims[dim][value] += 1
    threshold = max(3, len(rows) // 6) if rows else 3
    gaps = []
    for dim, counts in dims.items():
        for key, count in counts.items():
            if count < threshold:
                gaps.append({"dimension": dim, "value": key, "count": count})
    gaps.sort(key=lambda item: (item["count"], item["dimension"], item["value"]))
    return {"threshold": threshold, "dimensions": dims, "gaps": gaps}


def _unique_id(prefix: str = "syn") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _stamp(offset_minutes: int = 0) -> str:
    moment = datetime.now(timezone(timedelta(hours=8))) + timedelta(minutes=offset_minutes)
    return moment.replace(second=0, microsecond=0).isoformat()


def build_template_case(
    workflow: str,
    energy: str = "normal",
    pressure: str = "medium",
    rng: random.Random | None = None,
) -> dict[str, Any]:
    rng = rng or random.Random()
    title, constraints = DOMAINS[rng.randrange(len(DOMAINS))]
    budget_choices = TIME_BUDGETS[pressure]
    available = budget_choices[rng.randrange(len(budget_choices))]
    energy_text = ENERGY_VARIANTS[energy][rng.randrange(len(ENERGY_VARIANTS[energy]))]
    seq = uuid.uuid4().hex[:6]
    plan = {
        "morning_plan": [
            ("先做最短可完成的一步", max(10, available // 3)),
            ("集中做完整任务", available),
            ("先处理紧急杂事，再回到主任务", max(15, available // 2)),
        ],
        "conflict": [
            ("优先处理有硬截止的事项", max(15, available // 2)),
            ("拆成小步推进两件事", max(20, int(available * 0.7))),
            ("先澄清优先级，再决定", min(20, max(10, available // 4))),
        ],
        "rest_vs_work": [
            ("继续推进当前任务", available),
            ("先休息 15 分钟再评估", 15),
            ("降低强度做轻量任务", max(15, available // 2)),
        ],
    }[workflow]
    tasks = []
    criteria = {}
    for index, (action, duration) in enumerate(plan):
        key = chr(ord("A") + index)
        tasks.append(
            {
                "id": key,
                "action": action,
                "duration_minutes": duration,
                # medium 档的 deadline 不能含 high 档关键词（今天/小时/必须/…），
                # 否则 _infer_pressure 会把它归回 high，medium 覆盖永远填不上
                "deadline": "今天内" if pressure == "high" else ("下班前" if pressure == "medium" else None),
                "delay_cost": "见场景约束；未说明的后果不作假设",
            }
        )
        criteria[key] = action
    stamp = _stamp(rng.randrange(-180, 180))
    row = {
        "schema_version": 2,
        "id": f"syn-tpl-{seq}",
        "group_id": f"syn-tpl-group-{seq}",
        "observed_at": stamp,
        "source": "synthetic",
        "reviewed": False,
        "label_version": "v1",
        "workflow": workflow,
        "state": {
            "datetime": stamp,
            "available_minutes": available,
            "energy": energy_text,
            "current_goal": title,
            "constraints": list(constraints)
            + (
                ["部分后果未说明，可按未知处理"]
                if rng.random() < 0.35
                else []
            ),
            "tasks": tasks,
        },
        "questions": {
            "next_action": {
                "type": "choice",
                "instructions": "假如你遇到这个场景，你更认可哪一种下一步行动？没有标准答案，不想回答可以跳过。",
                "criteria": criteria,
            }
        },
        "gold": {},
    }
    validate_row(row, allow_unanswered=True)
    return row


def generate_template_cases(
    count: int = 5,
    workflows: list[str] | None = None,
    gaps: list[dict[str, str]] | None = None,
    seed: int | None = None,
) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    targets = list(workflows or WORKFLOWS)
    for name in targets:
        if name not in WORKFLOWS:
            raise SchemaError(f"未知 workflow：{name}")
    energy = "normal"
    pressure = "medium"
    for gap in gaps or []:
        if gap.get("dimension") == "energy" and gap.get("value") in ENERGY_VARIANTS:
            energy = gap["value"]
        if gap.get("dimension") == "time_pressure" and gap.get("value") in TIME_BUDGETS:
            pressure = gap["value"]
    rows = []
    for index in range(count):
        workflow = targets[index % len(targets)]
        rows.append(build_template_case(workflow, energy=energy, pressure=pressure, rng=rng))
    return rows


def strip_thinking_tags(text: str) -> str:
    """剥离本地推理模型偶发混入 content 的 <think>...</think>、孤立 </think> 与 Markdown 围栏。"""
    cleaned = re.sub(r"<think>[\s\S]*?</think>", "", text or "", flags=re.IGNORECASE)
    # 兼容 Qwen3 chat template 预置开标签 <think> 导致模型仅输出正文 + 孤立 </think> 的情况
    closing_matches = list(re.finditer(r"</think>", cleaned, flags=re.IGNORECASE))
    if closing_matches:
        cleaned = cleaned[closing_matches[-1].end():]
    # 若模型输出被截断在未闭合的 <think> 中，去掉尾部未闭合标签之后的内容
    cleaned = re.sub(r"<think>[\s\S]*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _decode_first_json_value(text: str, expected_type: type, opener: str) -> Any:
    """优先直接 json.loads 原文（避免误伤引文中含 <think> 的合法 JSON），再做容错剥离与扫描。"""
    raw = (text or "").strip()
    if not raw:
        raise SchemaError("模型返回内容为空")
    # 1) 原文已是合法的目标 JSON 结构：直接原样返回，绝不误改引文中的 <think> 字样
    try:
        direct = json.loads(raw)
        if isinstance(direct, expected_type):
            return direct
    except json.JSONDecodeError:
        pass

    cleaned = strip_thinking_tags(raw)
    if not cleaned:
        raise SchemaError("模型返回内容为空")

    # 2) 剥离思考与围栏后整段解析
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, expected_type):
            return parsed
    except json.JSONDecodeError:
        pass

    # 3) 优先检查显式 Markdown 代码块
    for block_match in re.finditer(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned, flags=re.IGNORECASE):
        try:
            candidate = json.loads(block_match.group(1).strip())
            if isinstance(candidate, expected_type):
                return candidate
        except json.JSONDecodeError:
            continue

    # 4) 回退扫描所有合法 JSON 片段：数组场景优先选元素为对象的数组，避免前言引用 [1] 抢占结果
    decoder = json.JSONDecoder()
    candidates: list[Any] = []
    idx = 0
    while True:
        pos = cleaned.find(opener, idx)
        if pos < 0:
            break
        try:
            parsed, end = decoder.raw_decode(cleaned, pos)
        except json.JSONDecodeError:
            idx = pos + 1
            continue
        if isinstance(parsed, expected_type):
            candidates.append(parsed)
            idx = max(pos + 1, end)
        else:
            idx = pos + 1

    if candidates:
        if expected_type is list:
            dict_lists = [c for c in candidates if c and all(isinstance(el, dict) for el in c)]
            if dict_lists:
                return max(dict_lists, key=len)
            has_dict_lists = [c for c in candidates if any(isinstance(el, dict) for el in c)]
            if has_dict_lists:
                return max(has_dict_lists, key=len)
            empty_lists = [c for c in candidates if len(c) == 0]
            if empty_lists:
                return empty_lists[-1]
        return candidates[0]

    if expected_type is list:
        raise SchemaError("模型未返回 JSON 数组")
    raise SchemaError("模型未返回 JSON 对象")


def extract_json_object(text: str) -> dict[str, Any]:
    return _decode_first_json_value(text, dict, "{")


def extract_json_array(text: str) -> list[Any]:
    return _decode_first_json_value(text, list, "[")


def generate_llm_cases(
    count: int = 5,
    workflows: list[str] | None = None,
    gaps: list[dict[str, str]] | None = None,
    prompt: str | None = None,
    timeout: float = 60.0,
) -> tuple[list[dict[str, Any]], int]:
    """调用 LLM 生成案例。返回 (通过校验的行, 被 validate_row 拒掉的行数)。"""
    from .agent_runtime import adapt_extract_payload, post_json_respecting_offline

    base_url = os.environ.get("PENSIEVE_LLM_BASE_URL") or os.environ.get("LLM_BASE_URL")
    api_key = os.environ.get("PENSIEVE_LLM_API_KEY") or os.environ.get("LLM_API_KEY")
    model = os.environ.get("PENSIEVE_LLM_MODEL") or os.environ.get("LLM_MODEL") or "glm-5.3-flash"
    if not base_url or not api_key:
        raise RuntimeError("未配置 LLM 密钥")
    targets = workflows or list(WORKFLOWS)
    # 与模板路径一致：未知 workflow 在调模型前就拒绝，免得整批输出被静默丢光
    for name in targets:
        if name not in WORKFLOWS:
            raise SchemaError(f"未知 workflow：{name}")
    energies = sorted({gap.get("value", "normal") for gap in (gaps or []) if gap.get("dimension") == "energy"}) or [
        "low",
        "normal",
        "high",
    ]
    pressures = sorted(
        {gap.get("value", "medium") for gap in (gaps or []) if gap.get("dimension") == "time_pressure"}
    ) or ["low", "medium", "high"]
    prompt_text = LLM_PROMPT.format(
        count=count,
        workflows=", ".join(targets),
        energies=", ".join(energies),
        pressures=", ".join(pressures),
    )
    scenario = (prompt or "").strip()
    if scenario:
        prompt_text += (
            "\n\n【出题人场景提示词】请严格围绕下面描述构造场景细节（人物关系、时间压力、"
            "取舍对象可以具体化），但不要把提示词里的事后结果写进题面：\n"
            + scenario
        )
    url = base_url.rstrip("/") + "/chat/completions"
    payload = adapt_extract_payload(
        {
            "model": model,
            "temperature": 0.7,
            "messages": [
                {"role": "system", "content": "你只输出合法 JSON，不要解释。"},
                {"role": "user", "content": prompt_text},
            ],
        }
    )
    response = post_json_respecting_offline(
        url,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json_body=payload,
        timeout=timeout,
        httpx_mod=httpx,
    )
    response.raise_for_status()
    body = response.json()
    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise SchemaError("模型返回结构异常，无法解析生成结果") from exc
    if not isinstance(content, str):
        raise SchemaError("模型返回内容缺失，无法解析生成结果")
    items = extract_json_array(content)
    rows = []
    invalid = 0
    for item in items:
        if not isinstance(item, dict):
            invalid += 1
            continue
        row = dict(item)
        row.setdefault("schema_version", 2)
        row.setdefault("source", "synthetic")
        row.setdefault("reviewed", False)
        row.setdefault("gold", {})
        row.setdefault("label_version", "v1")
        if not str(row.get("id", "")).startswith("syn-"):
            row["id"] = _unique_id()
        if not row.get("group_id"):
            row["group_id"] = f"{row['id']}-group"
        try:
            validate_row(row, allow_unanswered=True)
        except SchemaError:
            invalid += 1
            continue
        rows.append(row)
    return rows, invalid


def generate_cases(
    count: int = 5,
    workflows: list[str] | None = None,
    gaps: list[dict[str, str]] | None = None,
    method: str = "auto",
    prompt: str | None = None,
) -> dict[str, Any]:
    count = max(1, min(int(count), 30))
    scenario = (prompt or "").strip()
    rejected = 0
    used = method
    rows: list[dict[str, Any]] = []
    if method in ("auto", "llm"):
        try:
            rows, invalid = generate_llm_cases(
                count=count, workflows=workflows, gaps=gaps, prompt=scenario or None
            )
            # 模型输出被校验丢弃的数量要如实上报，便于发现失控的模型
            rejected += invalid
            used = "llm"
        except Exception as exc:  # noqa: BLE001 - LLM 失败回退模板，但必须留下诊断
            logger.warning("LLM 出题失败，回退模板：%s", type(exc).__name__)
            rows = []
            rejected += 1
            if method == "llm":
                used = "template"
    if not rows:
        rows = generate_template_cases(count=count, workflows=workflows, gaps=gaps)
        if scenario:
            # Keep the custom brief visible even on the offline path.
            for row in rows:
                goal = str(row.get("state", {}).get("current_goal") or "")
                row.setdefault("state", {})
                row["state"]["current_goal"] = f"{goal}｜场景提示：{scenario[:80]}"
                constraints = list(row["state"].get("constraints") or [])
                constraints.append(f"出题提示：{scenario[:120]}")
                row["state"]["constraints"] = constraints
        used = "template"
    accepted = rows[:count]
    return {
        "method": used,
        "rows": accepted,
        "rejected": rejected + max(0, len(rows) - len(accepted)),
        "prompt_used": bool(scenario),
    }
