"""个人信息提取：从日记 revision 产出 personal-dataset/1 候选。

模型只提出候选；证据位置由应用在 revision 中校验。
允许零条、未知字段与不确定说明；不要求每篇固定产量。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import uuid
from typing import Any

from .agent_runtime import complete

from .evidence import annotate_candidates
from .personal import PersonalSchemaError, validate_candidate
from .question_gen import generate_confirmation_group, prioritize, to_question_row
from .questions import extract_json_array

EXTRACT_TIMEOUT = 120.0
QWEN4_EXTRACT_TIMEOUT = 240.0
EXTRACT_RECIPE = "extract-v2"


def _default_extract_timeout() -> float:
    model_name = (
        os.environ.get("PENSIEVE_LLM_MODEL")
        or os.environ.get("LLM_MODEL")
        or ""
    ).strip().lower()
    if "qwen4" in model_name:
        return QWEN4_EXTRACT_TIMEOUT
    return EXTRACT_TIMEOUT


def resolve_extract_timeout() -> float:
    # 无论是否显式配置 PENSIEVE_EXTRACT_TIMEOUT，均须保持严格小于 JobWorker 租约（默认 300s），避免未超时前被回收引发重复扣费/丢结果
    try:
        lease_ttl = float(os.environ.get("PENSIEVE_JOB_LEASE_TTL", "300"))
        if not math.isfinite(lease_ttl) or lease_ttl <= 20.0:
            lease_ttl = 300.0
    except ValueError:
        lease_ttl = 300.0
    max_bound = max(5.0, min(285.0, lease_ttl - 15.0))

    default_val = _default_extract_timeout()
    raw = os.environ.get("PENSIEVE_EXTRACT_TIMEOUT")
    if raw is None or not raw.strip():
        return max(5.0, min(max_bound, default_val))
    try:
        value = float(raw)
    except ValueError:
        return max(5.0, min(max_bound, default_val))
    if not math.isfinite(value):
        return max(5.0, min(max_bound, default_val))
    return max(5.0, min(max_bound, value))

# 与 jobs.py 的重试判定共用，避免双处维护同一句文案
MODEL_NOT_CONFIGURED_MESSAGE = "模型尚未配置：请设置 PENSIEVE_LLM_BASE_URL 和 PENSIEVE_LLM_API_KEY 后重新整理"

PERSONAL_EXTRACT_PROMPT = """你是个人数据集整理助手。下面是一篇日记的提交版本。请从中提取可以进入「个人数据集」的信息候选。

允许的类型 kind：
- fact：个人事实（如「目前在学习某门课程」）
- preference：偏好（如「平时喜欢安静的工作环境」）
- event：经历事件（如「上午先写周报，午饭后回邮件」）
- state：短时状态（如「今天上午精力偏低」）
- decision：情境决策（如「在两项任务之间先选有截止时间的一项」）

statement_type 取值：
- explicit_statement：用户明确自述
- observed_action：当天实际做了什么
- endorsed_preference：用户认可的选择或原则
- reported_reason：用户自述的原因
- inferred_reason：模型推测的原因（只能作假设）
- outcome：事后结果

硬性要求：
1. 每条必须有 evidence：至少一条原文引用（quote 必须逐字来自日记，block 写「开头/状态/内容」）。
2. 没有证据的信息不要提取；宁可少提，也不要补造。
3. 实际行为与认可偏好分开：做过某件事不代表赞同它。
4. 可以返回空数组；可以保留未知字段为 null。
5. 不要推断人格、诊断、价值观标签。
6. 只输出合法 JSON 数组，不要 Markdown 代码围栏。
7. 他人引语不是用户自己的偏好。保留否定词；不要把一次实际行为推成长期偏好。
8. 「未记录、想不起来、尚不清楚」表示信息缺失，保留相关字段为 null 或放入 uncertainty_reasons，不单独提取成个人事实。
9. 不生成空状态占位条目；state.value 必须有用户实际填写的内容。【开头】的日期和标题只是文档元数据，不能单独当作经历事件。
10. decision.reported_reason 只有用户明确说出原因时才可填写，同时必须给出 reported_reason_quote 逐字引用。
    如果用户说想不起来、不知道原因，或未说明原因，这两个字段都必须为 null；缺失说明放入 uncertainty_reasons。

每条对象结构：
{
  "kind": "fact|preference|event|state|decision",
  "display_text": "一句话可读表达",
  "payload": { ... 类型相关字段，缺失用 null ... },
  "statement_type": "explicit_statement|observed_action|endorsed_preference|reported_reason|inferred_reason|outcome",
  "evidence": [{"block": "内容", "quote": "逐字原文"}],
  "occurred_at": "可选 ISO 时间或 null",
  "time_precision": "minute|hour|half_day|day|month|unknown",
  "uncertainty_reasons": ["可选"]
}

payload 按 kind：
- fact: {"statement": "..."}
- preference: {"topic": "...", "preferred": "...", "scope": "...或null", "strength": null}
- event: {"title": "...", "description": "...或null"}
- state: {"dimension": "精力|心情|...", "value": "..."}
- decision: {"situation": "...", "options": ["..."], "chosen": "...", "reported_reason": "...或null", "reported_reason_quote": "原因原文或null"}
"""


def _llm_config() -> tuple[str, str, str] | None:
    base_url = os.environ.get("PENSIEVE_LLM_BASE_URL") or os.environ.get("LLM_BASE_URL")
    api_key = os.environ.get("PENSIEVE_LLM_API_KEY") or os.environ.get("LLM_API_KEY")
    model = (
        os.environ.get("PENSIEVE_LLM_MODEL")
        or os.environ.get("LLM_MODEL")
        or "glm-5.3-flash"
    )
    if not base_url or not api_key:
        return None
    return base_url, api_key, model


def extract_personal_candidates(
    raw_text: str,
    diary_date: str,
    revision_id: str,
) -> tuple[list[dict[str, Any]], int]:
    """返回 (合法候选, 校验失败数)；未配置模型时明确报错。"""
    config = _llm_config()
    if config is None:
        raise ValueError(MODEL_NOT_CONFIGURED_MESSAGE)
    base_url, api_key, model = config
    payload = {
        "model": model,
        "temperature": 0.3,
        "messages": [
            {"role": "system", "content": "你只输出合法 JSON 数组，不要解释。"},
            {
                "role": "user",
                "content": f"{PERSONAL_EXTRACT_PROMPT}\n\n【日记日期】{diary_date}\n\n【日记原文】\n{raw_text}",
            },
        ],
    }
    body = complete(payload, base_url, api_key, kind="extract", timeout=resolve_extract_timeout())
    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError("模型返回结构异常，无法解析提取结果") from exc
    if not isinstance(content, str):
        raise ValueError("模型返回内容缺失，无法解析提取结果")
    items = extract_json_array(content)
    run_id = f"run-{uuid.uuid4().hex[:8]}"
    candidates: list[dict[str, Any]] = []
    rejected = 0
    for item in items:
        if not isinstance(item, dict):
            rejected += 1
            continue
        raw = dict(item)
        if raw.get("kind") == "decision" and isinstance(raw.get("payload"), dict):
            data = dict(raw["payload"])
            reason, quote = data.get("reported_reason"), data.get("reported_reason_quote")
            missing = r"想不起来|记不清|不记得|不清楚|不知道|未记录|未说明|未知|不详|无法回忆"
            if reason and (not isinstance(quote, str) or not quote or quote not in raw_text or re.search(missing, str(reason) + quote)):
                data.update(reported_reason=None, reported_reason_quote=None)
                raw["uncertainty_reasons"] = [*(raw.get("uncertainty_reasons") or []), "选择原因缺少直接原文依据，保留为空，待本人确认"]
            raw["payload"] = data
        if raw.get("kind") == "state" and (not isinstance(raw.get("payload"), dict) or raw["payload"].get("value") in (None, "", "未记录", "未知", "不清楚")):
            rejected += 1
            continue
        raw["id"] = "cand-" + hashlib.sha256(json.dumps([revision_id, raw.get("kind"), raw.get("statement_type"), raw.get("payload"), raw.get("evidence")], sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]
        raw["source"] = {"diary_id": None, "revision_id": revision_id, "diary_date": diary_date}
        raw["extraction_run_id"] = run_id
        raw["model_id"] = model
        raw["prompt_version"] = EXTRACT_RECIPE
        raw["review_status"] = "proposed"
        # 补 span：在原文中定位 quote；出现多次时位置有歧义，
        # 交给证据校验去标记澄清，不能擅自取第一次出现的位置
        for ev in raw.get("evidence") or []:
            if isinstance(ev, dict) and isinstance(ev.get("quote"), str):
                quote = ev["quote"]
                first = raw_text.find(quote)
                if first >= 0 and raw_text.find(quote, first + 1) == -1:
                    ev["span"] = [first, first + len(quote)]
        try:
            validated = validate_candidate(raw)
        except PersonalSchemaError:
            rejected += 1
            continue
        candidates.append(validated)

    # 证据定位与支撑校验：修正 span，必要时降级状态
    candidates = annotate_candidates(raw_text, candidates)
    return candidates, rejected


def extract_personal_handler(database: Any) -> Any:
    """JobWorker handler：revision → candidates。"""

    def handle(job: dict[str, Any]) -> dict[str, Any]:
        current = database.get_job(job['id']) or {}
        if current.get('status') == 'succeeded':
            return json.loads(current.get('result_json') or '{}')
        if not database.job_lease_is_current(job):
            return {"result_ref": "lease_lost", "accepted": 0, "rejected": 0}
        revision_id = job.get("input_ref") or ""
        revision = database.get_revision(revision_id)
        if not revision:
            raise ValueError(f"revision 不存在：{revision_id}")
        raw_text = revision.get("raw_text")
        if not isinstance(raw_text, str):
            raise ValueError(f"revision 缺少提交正文：{revision_id}")
        diary = database.get_diary(revision.get("diary_id") or "") or {}
        diary_date = diary.get("diary_date") or revision.get("template_date") or ""
        candidates, rejected = extract_personal_candidates(raw_text, diary_date, revision_id)
        with database.transaction():
            if not database.job_lease_is_current(job):
                return {"result_ref": "lease_lost", "accepted": 0, "rejected": 0}
            if not database.source_is_current(revision_id):
                stale_result = {"result_ref": "stale", "accepted": 0, "rejected": 0}
                if not database.finish_job(
                    job['id'],
                    'succeeded',
                    lease=job,
                    result_ref='stale',
                    result=stale_result,
                ):
                    return {"result_ref": "lease_lost", "accepted": 0, "rejected": 0}
                return stale_result
            if candidates:
                candidates = database.insert_candidates(revision_id, candidates)
            database.record_generation(
                method="personal_extract",
                workflow=None,
                requested=len(candidates) + rejected,
                accepted=len(candidates),
                rejected=rejected,
                detail={"revision_id": revision_id, "job_id": job["id"]},
            )
            # 生成确认/澄清题（幂等：本 revision 已有 open 题时跳过；
            # 其他 revision 的 open 题不应抑制本篇的题目生成）
            if candidates:
                existing = [
                    q for q in database.list_questions(status="open")
                    if revision_id in (q.get("source_refs") or [])
                ]
                if not existing:
                    questions = prioritize(
                        generate_confirmation_group(candidates, diary_date=diary_date)
                    )
                    for q in questions:
                        q["source_refs"] = [revision_id]
                        database.insert_question(to_question_row(q))
            result = {
                "result_ref": f"candidates:{revision_id}",
                "accepted": len(candidates),
                "rejected": rejected,
            }
            if not database.finish_job(
                job['id'],
                'succeeded',
                lease=job,
                result_ref=result['result_ref'],
                result=result,
            ):
                raise RuntimeError('任务租约已失效')
        return result

    return handle
