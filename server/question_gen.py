"""从候选生成答题任务（计划 §9、E01）。

题目来源明确，不诱导答案；默认只提出最有价值的少量问题。
行为（observed_action）与认可偏好（endorsed_preference）分开提问。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .personal import now_iso

# 题目类型
Q_VERIFY = "extraction_verify"  # 提取核对
Q_MISSING = "missing_info"  # 缺失补充
Q_PREFERENCE = "preference_confirm"  # 偏好确认
Q_CONFLICT = "conflict_clarify"  # 冲突澄清
Q_DECISION = "decision_review"  # 决策回顾

MAX_AUTO_QUESTIONS = 3


def _q(type_: str, prompt: str, candidate_refs: list[str], **extra: Any) -> dict[str, Any]:
    options = extra.pop("options", None)
    source_refs = extra.pop("source_refs", [])
    explicit_metadata = extra.pop("metadata", None) or {}
    # 显式 metadata 与其余关键字段合并，而不是整体替换
    metadata = dict(extra)
    metadata.update(explicit_metadata)
    # id 需覆盖题面本身：同类型同候选集但 prompt/options 不同的题不能共用 id
    payload = [type_, sorted(candidate_refs), metadata, prompt, options]
    return {
        "id": "q-" + hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:20],
        "type": type_,
        "prompt": prompt,
        "candidate_refs": candidate_refs,
        "source_refs": source_refs,
        "question_version": 1,
        "status": "open",
        "created_at": now_iso(),
        "options": options,
        "metadata": metadata,
    }


def generate_confirmation_group(
    candidates: list[dict[str, Any]],
    *,
    diary_date: str | None = None,
) -> list[dict[str, Any]]:
    """一篇日记的批量确认：一条题覆盖一组明确候选。

    只对 evidence 充分、statement 明确的候选做批量核对；
    证据有问题或推断类的单独提问。
    """
    clear: list[dict[str, Any]] = []
    unclear: list[dict[str, Any]] = []
    for cand in candidates:
        status = cand.get("review_status") or cand.get("status") or "proposed"
        quality = cand.get("quality") or {}
        if status == "rejected":
            continue
        if quality.get("evidence_ok") is False or status == "needs_clarification":
            unclear.append(cand)
        elif cand.get("statement_type") in {"inferred_reason", "outcome"}:
            unclear.append(cand)
        elif (
            cand.get("statement_type") == "observed_action"
            and cand.get("kind") in {"preference", "decision"}
        ):
            # 做过 ≠ 认可：行为类偏好/决策需单独确认是否也是认可偏好
            unclear.append(cand)
        else:
            clear.append(cand)

    questions: list[dict[str, Any]] = []
    if clear:
        labels = [c.get("display_text") or c.get("id", "") for c in clear]
        date_part = f"（{diary_date}）" if diary_date else ""
        questions.append(
            _q(
                Q_VERIFY,
                f"这些内容是否准确表达了你今天的记录{date_part}？\n"
                + "\n".join(f"· {label}" for label in labels[:8]),
                [c["id"] for c in clear[:8]],
                options=["全部准确", "部分不准确", "都不准确"],
                # 元数据只声明题面实际列出的数量，未列出的不假装已覆盖
                group_size=min(len(clear), 8),
            )
        )

    # 需澄清的各自成题（最多补满到 MAX_AUTO_QUESTIONS）
    for cand in unclear:
        if len(questions) >= MAX_AUTO_QUESTIONS:
            break
        questions.append(_clarify_question(cand))
    return questions


def _clarify_question(cand: dict[str, Any]) -> dict[str, Any]:
    kind = cand.get("kind", "")
    statement = cand.get("statement_type", "")
    display = cand.get("display_text") or ""
    cand_id = cand.get("id", "")

    if statement == "inferred_reason":
        return _q(
            Q_MISSING,
            f"记录里提到「{display}」，这是你当时的想法吗？",
            [cand_id],
            options=["是，当时就是这么想的", "不是，只是我的推测以外的原因", "不确定"],
        )
    if kind == "decision" and statement == "observed_action":
        # 行为类决策走决策回顾口径，不套偏好确认的问法
        payload = cand.get("payload") or {}
        situation = payload.get("situation", "")
        chosen = payload.get("chosen", "")
        return _q(
            Q_DECISION,
            f"在「{situation}」的情况下，当时你做了什么？",
            [cand_id],
            options=[chosen] if chosen else None,
            metadata={"phase": "observed_action"},
        )
    if kind == "preference" or statement == "observed_action":
        # 行为 vs 偏好：做过 ≠ 认可
        return _q(
            Q_PREFERENCE,
            f"「{display}」——你平时也倾向这样，还是仅限当时的情况？",
            [cand_id],
            options=["平时也这样", "仅限当时", "不确定"],
        )
    return _q(
        Q_MISSING,
        f"关于「{display}」，有什么需要补充或更正的吗？",
        [cand_id],
        options=["没有，是准确的", "需要更正", "不记得"],
    )


def generate_decision_review(decision_candidate: dict[str, Any]) -> list[dict[str, Any]]:
    """决策回顾：实际行为与现在认可分开。"""
    cand_id = decision_candidate.get("id", "")
    payload = decision_candidate.get("payload") or {}
    situation = payload.get("situation", "")
    chosen = payload.get("chosen", "")
    return [
        _q(
            Q_DECISION,
            f"在「{situation}」的情况下，当时你做了什么？",
            [cand_id],
            options=[chosen] if chosen else None,
            metadata={"phase": "observed_action"},
        ),
        _q(
            Q_DECISION,
            f"回看当时的情况，你也认可「{chosen}」吗？",
            [cand_id],
            options=["认可", "不认可", "不确定"],
            metadata={"phase": "endorsed_preference"},
        ),
    ]


def generate_conflict_clarify(
    new_candidate: dict[str, Any],
    existing_items: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """同主题偏好冲突时生成澄清题。"""
    new_pref = new_candidate.get("payload") or {}
    topic = new_pref.get("topic", "")
    if not topic:
        return None
    for old in existing_items:
        if old.get("kind") != "preference":
            continue
        old_pref = old.get("payload") or {}
        if old_pref.get("topic") == topic and old_pref.get("preferred") != new_pref.get("preferred"):
            return _q(
                Q_CONFLICT,
                f"之前记录过你偏好「{old_pref.get('preferred', '')}」（{topic}），"
                f"这次提到「{new_pref.get('preferred', '')}」，是情境不同还是想法变了？",
                [new_candidate.get("id", ""), old.get("id", "")],
                options=["情境不同", "想法变了", "两者都有关", "不确定"],
                metadata={"topic": topic},
            )
    return None


def prioritize(questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """默认只保留最有价值的 0–3 个问题。"""
    order = {Q_CONFLICT: 0, Q_PREFERENCE: 1, Q_MISSING: 2, Q_VERIFY: 3, Q_DECISION: 4}
    return sorted(questions, key=lambda q: order.get(q["type"], 9))[:MAX_AUTO_QUESTIONS]


def to_question_row(question: dict[str, Any]) -> dict[str, Any]:
    """写入 questions_v2 表。"""
    return {
        "id": question["id"],
        "options": question.get("options") or [],
        "metadata": question.get("metadata") or {},
        "type": question["type"],
        "prompt": question["prompt"],
        "source_refs": json.dumps(question.get("source_refs") or [], ensure_ascii=False),
        "candidate_refs": json.dumps(question.get("candidate_refs") or [], ensure_ascii=False),
        "question_version": question.get("question_version", 1),
        "status": question.get("status", "open"),
        "created_at": question.get("created_at") or now_iso(),
        "updated_at": now_iso(),
    }
