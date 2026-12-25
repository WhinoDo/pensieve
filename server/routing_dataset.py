"""思考图谱伴随式个人数据集采集、软概率编码与双通道合流导出服务（Spec S1）。

核心工程不变量：
1. 冻结契约零触碰：不修改 ``pensieve-judgment/1`` 与 ``pensieve-mobile-sync/1``，
   在独立持久表 ``thinking_routing_cases`` 存储画布采集样本，并在 AgentJev 导出层与
   已授权的原生 ``JudgmentCase`` 按 ``group_id = f"diary-{diary_id}"`` 合流。
2. 本人审核与训练授权物理分离：采集阶段仅落 ``needs_review`` / ``draft`` 且
   ``training_authorized = 0``；仅当 ``status = 'approved'``、``training_authorized = 1``
   且所属日记未撤回/未清除时方可进入合流导出。
3. 多源证据隔离：严格拒绝 ``kind == 'source'``、``origin == 'reference'``（且未显式
   ``personal_eligible == True``）以及 ``stage == 'candidate'`` 节点进入个人样本；
   日记正文证据切片严格校验 Unicode code point 半开区间 ``raw[start:end] == quote``。
4. 训推同构：所有 ``thinking_gate`` 与 ``sidecar_rag`` 题目均复用
   ``server.thinking_graph`` 共享常量，导出前逐条校验 ``to_agentjev_case`` 与
   ``<= 2048`` UTF-8 字节候选路径上限。
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import re
import threading
import uuid
import zipfile
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Literal
from urllib.parse import quote as _url_quote

from .agentjev import MAX_SCORE_LEVELS, to_agentjev_case
from .judgments.adapters import encode as encode_judgment_case
from .judgments.exports import input_fits as judgment_input_fits
from .judgments.exports import latest as latest_judgment_rows
from .judgments.exports import reasons as judgment_blocking_reasons
from .judgments.review import validate_label as validate_judgment_label
from .judgments.schema import AnswerRequest, JudgmentCase
from .personal import now_iso
from .schema import SchemaError
from .thinking_graph import (
    GATE_THINKING_MOVE_OPTIONS,
    SIDECAR_SNIPPET_MAX_CHARS,
    SIDECAR_TAG_OPTIONS,
    VALID_RAG_RELATIONS,
    build_agentjev_gate_question,
    build_agentjev_sidecar_rel_question,
    build_agentjev_sidecar_tag_question,
)

DEFAULT_OWNER_ID = "pensieve"
MAX_PATH_UTF8_BYTES = 2048
DEFAULT_DISAGREEMENT_SCORE = 0.50
DEFAULT_PRUNE_RETRACT_WINDOW_SECONDS = 30
ROUTING_EXPORT_RECIPE = "routing-merged-export/1"

GeneratorTier = Literal["weak", "strong", "unknown"]
PruneResolution = Literal["confirm_no_card", "bad_model_output"]
PruneRetractAction = Literal["manual_create", "sibling_edit", "regenerate", "diverge", "ibis_weighing"]

_MODEL_SIZE_RE = re.compile(r"(?:^|[^0-9])(\d+(?:\.\d+)?)\s*[bB](?:[^a-zA-Z0-9]|$)")
_WEAK_MODEL_HINTS = ("mock", "mini", "small", "nano", "tiny", "flash-lite")

RoutingWorkflow = Literal["graph_choice", "thinking_gate", "sidecar_rag"]
RoutingSignalKind = Literal[
    "ibis_option_weighing",
    "wheel_diverge_escalation",
    "wheel_noise_prune",
    "sidecar_pin",
    "sidecar_dismiss",
]
RoutingCaseStatus = Literal[
    "draft",
    "needs_review",
    "approved",
    "rejected",
    "revoked",
    "source_stale",
]
PreferenceTier = Literal["close_call", "slight", "clear", "decisive"]

VALID_ROUTING_WORKFLOWS: frozenset[str] = frozenset({"graph_choice", "thinking_gate", "sidecar_rag"})
VALID_SIGNAL_KINDS: frozenset[str] = frozenset(
    {
        "ibis_option_weighing",
        "wheel_diverge_escalation",
        "wheel_noise_prune",
        "sidecar_pin",
        "sidecar_dismiss",
    }
)
VALID_ROUTING_STATUSES: frozenset[str] = frozenset(
    {"draft", "needs_review", "approved", "rejected", "revoked", "source_stale"}
)
VALID_PREFERENCE_TIERS: frozenset[str] = frozenset({"close_call", "slight", "clear", "decisive"})

GRAPH_CHOICE_QUESTION_ID = "endorsed_option"
GRAPH_CHOICE_INSTRUCTIONS = "predict_endorsed_action: 结合当前议题目标与约束，现在回看你更认可哪个方案？"

# 通道 B 轮盘发散升级：统一兼容前端轮盘动作名与后端 DivergeMode
DIVERGE_ESCALATION_SPECS: dict[str, dict[str, Any]] = {
    "challenge": {
        "canonical_mode": "challenge",
        "complexity_answer": 4,
        "complexity_probs": {"0": 0.02, "1": 0.05, "2": 0.13, "3": 0.32, "4": 0.48},
        "thinking_move": "weighing",
    },
    "diverge_challenge": {
        "canonical_mode": "challenge",
        "complexity_answer": 4,
        "complexity_probs": {"0": 0.02, "1": 0.05, "2": 0.13, "3": 0.32, "4": 0.48},
        "thinking_move": "weighing",
    },
    "broad_explore": {
        "canonical_mode": "broad_explore",
        "complexity_answer": 4,
        "complexity_probs": {"0": 0.02, "1": 0.05, "2": 0.13, "3": 0.32, "4": 0.48},
        "thinking_move": "branching",
    },
    "drill_down": {
        "canonical_mode": "drill_down",
        "complexity_answer": 3,
        "complexity_probs": {"0": 0.03, "1": 0.09, "2": 0.22, "3": 0.46, "4": 0.20},
        "thinking_move": "branching",
    },
    "diverge_drill": {
        "canonical_mode": "drill_down",
        "complexity_answer": 3,
        "complexity_probs": {"0": 0.03, "1": 0.09, "2": 0.22, "3": 0.46, "4": 0.20},
        "thinking_move": "branching",
    },
    "actionize": {
        "canonical_mode": "actionize",
        "complexity_answer": 3,
        "complexity_probs": {"0": 0.03, "1": 0.09, "2": 0.22, "3": 0.46, "4": 0.20},
        "thinking_move": "concluding",
    },
    "diverge_action": {
        "canonical_mode": "actionize",
        "complexity_answer": 3,
        "complexity_probs": {"0": 0.03, "1": 0.09, "2": 0.22, "3": 0.46, "4": 0.20},
        "thinking_move": "concluding",
    },
}

_THINKING_MOVE_KEYS: tuple[str, ...] = tuple(name for name, _ in GATE_THINKING_MOVE_OPTIONS)
_SIDECAR_TAG_KEYS: tuple[str, ...] = tuple(name for name, _ in SIDECAR_TAG_OPTIONS)


class RoutingCaseError(SchemaError):
    """路由与图谱数据集业务校验失败（对应 HTTP 400/422）。"""


class RoutingCaseNotFound(RoutingCaseError):
    """目标路由案例不存在（对应 HTTP 404）。"""


class RoutingCaseConflict(RoutingCaseError):
    """乐观锁冲突、来源失效或状态机前置不满足（对应 HTTP 409）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _clean_text(value: Any, *, max_len: int = 240) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = " ".join(value.replace("\x00", "").split())
    return cleaned[:max_len].strip()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _state_hash(state_obj: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(state_obj).encode("utf-8")).hexdigest()


def sanitize_generator_model(raw: str | None) -> str | None:
    """脱敏主模型来源标识：剥离本机路径，仅保留可读模型名或 org/repo 短标识。"""
    if not isinstance(raw, str):
        return None
    cleaned = raw.replace("\x00", "").strip()
    if not cleaned:
        return None
    looks_like_path = (
        "\\" in cleaned
        or ":" in cleaned
        or ".." in cleaned
        or cleaned.startswith(("/", "~", "."))
        or cleaned.count("/") > 1
    )
    if looks_like_path:
        parts = [seg.strip() for seg in re.split(r"[/\\]+", cleaned) if seg.strip() and seg.strip() not in (".", "..")]
        cleaned = parts[-1] if parts else ""
    cleaned = cleaned.lstrip("./~").strip()
    if not cleaned:
        return None
    return cleaned[:120]


def classify_generator_tier(model_name: str | None) -> GeneratorTier:
    """按参数量级识别主模型强弱档位（如 4B/8B/mock -> weak，27B/35B -> strong）。"""
    clean = sanitize_generator_model(model_name)
    if not clean:
        return "unknown"
    matches = _MODEL_SIZE_RE.findall(clean)
    if matches:
        # MoE 模型如 Qwen4-35B-A3B 含多个 B 标识，取最大总参量级（35B）避免被激活参数 A3B 误判
        max_b = max(float(m) for m in matches)
        if max_b <= 14.0:
            return "weak"
        if max_b >= 20.0:
            return "strong"
        return "unknown"
    lowered = clean.lower()
    if any(hint in lowered for hint in _WEAK_MODEL_HINTS):
        return "weak"
    return "unknown"


def _resolve_root_issue_id(graph: dict[str, Any] | None, node: dict[str, Any]) -> str | None:
    """沿画布父链向上查找所属 issue 节点 ID，用于删废卡 30s 交互自抵消匹配。"""
    if node.get("kind") == "issue" and node.get("id"):
        return str(node["id"])
    parent_id = str(node.get("parent_id") or "").strip()
    if not parent_id:
        return None
    if not isinstance(graph, dict) or not isinstance(graph.get("nodes"), list):
        return parent_id
    by_id = {str(n["id"]): n for n in graph["nodes"] if isinstance(n, dict) and n.get("id")}
    cursor: str | None = parent_id
    seen: set[str] = set()
    last_valid: str | None = parent_id
    while cursor and cursor not in seen:
        seen.add(cursor)
        cur_node = by_id.get(cursor)
        if cur_node is None:
            break
        last_valid = cursor
        if cur_node.get("kind") == "issue":
            return cursor
        nxt = cur_node.get("parent_id")
        cursor = str(nxt).strip() if isinstance(nxt, str) and nxt.strip() else None
    return last_valid


def is_personal_eligible_node(node: dict[str, Any]) -> bool:
    """多源防污染围栏：仅允许已确认的个人思考节点进入方案权衡与正向路由采样。

    硬性禁止：
    - ``kind == 'source'``（文献源节点）与 ``kind == 'ghost_question'``；
    - ``stage == 'candidate'``（未采纳候选发散卡片）；
    - ``origin == 'reference'`` 且未显式 ``personal_eligible == True`` 的文献派生卡片；
    - 显式 ``personal_eligible is False`` 的节点。
    """
    if not isinstance(node, dict):
        return False
    kind = node.get("kind")
    if kind in ("source", "ghost_question"):
        return False
    stage = node.get("stage")
    if stage is not None and stage != "committed":
        return False
    if node.get("personal_eligible") is False:
        return False
    origin = node.get("origin") or "body"
    if origin == "reference" and node.get("personal_eligible") is not True:
        return False
    return True


def validate_body_evidence_spans(
    raw_body: str | None,
    evidence: list[dict[str, Any]],
    *,
    require_non_empty: bool = False,
) -> list[dict[str, Any]]:
    """校验绑定日记正文的原文切片（Unicode code point 半开区间 ``raw[start:end] == quote``）。"""
    normalized: list[dict[str, Any]] = []
    body_ev_count = 0
    for item in evidence:
        if not isinstance(item, dict):
            raise RoutingCaseError("证据条目必须是对象")
        source_type = item.get("source_type")
        quote = item.get("quote")
        if not isinstance(quote, str) or not quote.strip():
            raise RoutingCaseError("证据原文 quote 不能为空")
        if source_type in (None, "diary_body"):
            start = item.get("start")
            end = item.get("end")
            if type(start) is not int or type(end) is not int or start < 0 or end <= start:
                raise RoutingCaseError("正文证据起止偏移必须是合法的非负整数半开区间")
            if len(quote) != end - start:
                raise RoutingCaseError("正文证据偏移区间长度与 quote 的 Unicode 字符数不一致")
            if raw_body is not None:
                if end > len(raw_body) or raw_body[start:end] != quote:
                    raise RoutingCaseError("正文证据切片与日记原文不匹配（raw[start:end] != quote）")
            body_ev_count += 1
            normalized.append(
                {
                    "start": start,
                    "end": end,
                    "quote": quote,
                    "source_type": "diary_body",
                }
            )
        else:
            entry: dict[str, Any] = {
                "quote": quote,
                "source_type": str(source_type),
            }
            if item.get("source_id"):
                entry["source_id"] = str(item["source_id"])
            if item.get("start") is not None or item.get("end") is not None:
                start = item.get("start")
                end = item.get("end")
                if type(start) is not int or type(end) is not int or start < 0 or end <= start:
                    raise RoutingCaseError("证据偏移必须是合法的半开区间")
                if len(quote) != end - start:
                    raise RoutingCaseError("证据偏移区间长度与 quote 长度不一致")
                entry["start"] = start
                entry["end"] = end
            normalized.append(entry)
    if require_non_empty and body_ev_count == 0:
        raise RoutingCaseError("缺少有效的日记正文证据切片")
    return normalized


def routing_question_keys(question: dict[str, Any]) -> list[str]:
    """返回 AgentJev 路由/方案题目的合法概率键列表（支持 choice 语义键、score 0..N-1、noul false/true）。"""
    if not isinstance(question, dict):
        raise RoutingCaseError("问题定义必须是对象")
    unknown = set(question) - {"type", "instructions", "criteria"}
    if unknown:
        raise RoutingCaseError(f"问题包含不支持的字段：{sorted(unknown)}")
    qtype = question.get("type")
    instructions = question.get("instructions")
    if not isinstance(instructions, str) or not instructions.strip():
        raise RoutingCaseError("问题说明 instructions 不能为空")
    criteria = question.get("criteria")
    if qtype == "choice":
        if not isinstance(criteria, dict) or len(criteria) < 2:
            raise RoutingCaseError("选择题至少需要两个选项")
        seen_labels: set[str] = set()
        keys: list[str] = []
        for key, label in criteria.items():
            if not isinstance(key, str) or not key.strip():
                raise RoutingCaseError("选项键不能为空")
            if not isinstance(label, str) or not label.strip():
                raise RoutingCaseError("选项描述不能为空")
            if label in seen_labels:
                raise RoutingCaseError(f"选择题存在重复的选项描述：{label}")
            seen_labels.add(label)
            keys.append(key)
        return keys
    if qtype == "score":
        if not isinstance(criteria, list) or not (2 <= len(criteria) <= MAX_SCORE_LEVELS):
            raise RoutingCaseError(f"评分题需要 2–{MAX_SCORE_LEVELS} 个有序档位")
        seen_levels: set[str] = set()
        for item in criteria:
            if not isinstance(item, str) or not item.strip():
                raise RoutingCaseError("评分档位描述不能为空")
            if item in seen_levels:
                raise RoutingCaseError(f"评分题存在重复档位描述：{item}")
            seen_levels.add(item)
        return [str(i) for i in range(len(criteria))]
    if qtype == "noul":
        if criteria not in (None, [], {}):
            raise RoutingCaseError("是非题（noul）不应携带 criteria")
        return ["false", "true"]
    raise RoutingCaseError(f"不支持的问题类型：{qtype!r}")


def validate_routing_question_and_gold(
    questions: dict[str, Any],
    gold: dict[str, Any],
    *,
    row_id: str = "case",
) -> None:
    """严格校验三题型 questions 与软概率 gold（归一、类型精确、唯一最大值等于 answer）。"""
    if not isinstance(questions, dict) or not questions:
        raise RoutingCaseError(f"{row_id} 至少需要一个问题")
    if not isinstance(gold, dict):
        raise RoutingCaseError(f"{row_id} 的 gold 必须是对象")
    if set(gold) != set(questions):
        raise RoutingCaseError(f"{row_id} 的 gold 题号集合与 questions 不一致")

    for qid, question in questions.items():
        if not isinstance(qid, str) or not qid.strip():
            raise RoutingCaseError(f"{row_id} 存在空问题标识")
        keys = routing_question_keys(question)
        entry = gold.get(qid)
        if not isinstance(entry, dict):
            raise RoutingCaseError(f"{row_id}:{qid} 的答案必须是对象")
        if "answer" not in entry or "probabilities" not in entry:
            raise RoutingCaseError(f"{row_id}:{qid} 缺少 answer 或 probabilities")
        probs = entry["probabilities"]
        if not isinstance(probs, dict):
            raise RoutingCaseError(f"{row_id}:{qid} 的 probabilities 必须是对象")
        if set(probs) != set(keys) or len(probs) != len(keys):
            raise RoutingCaseError(f"{row_id}:{qid} 的概率键集合不匹配")
        values: list[float] = []
        for k in keys:
            raw_v = probs[k]
            if isinstance(raw_v, bool) or not isinstance(raw_v, (int, float)):
                raise RoutingCaseError(f"{row_id}:{qid} 的概率必须是 0 到 1 的有限数值")
            num = float(raw_v)
            if not math.isfinite(num) or num < 0.0 or num > 1.0:
                raise RoutingCaseError(f"{row_id}:{qid} 的概率必须在 [0, 1] 范围内")
            values.append(num)
        if abs(sum(values) - 1.0) > 1e-6:
            raise RoutingCaseError(f"{row_id}:{qid} 的概率总和必须为 1")

        max_val = max(values)
        max_indices = [idx for idx, v in enumerate(values) if v == max_val]
        if len(max_indices) != 1:
            raise RoutingCaseError(f"{row_id}:{qid} 的最大概率键必须唯一")
        best_key = keys[max_indices[0]]
        qtype = question["type"]
        answer = entry["answer"]
        if qtype == "choice":
            if not isinstance(answer, str) or answer != best_key:
                raise RoutingCaseError(f"{row_id}:{qid} 的 choice answer 与唯一最大概率键不一致")
        elif qtype == "score":
            if isinstance(answer, bool) or not isinstance(answer, int) or answer != int(best_key):
                raise RoutingCaseError(f"{row_id}:{qid} 的 score answer 与唯一最大概率键不一致")
        elif qtype == "noul":
            if not isinstance(answer, bool) or answer != (best_key == "true"):
                raise RoutingCaseError(f"{row_id}:{qid} 的 noul answer 与唯一最大概率键不一致")


def _question_candidates(question: dict[str, Any]) -> list[str]:
    qtype = question.get("type")
    if qtype == "choice":
        return [str(v) for v in (question.get("criteria") or {}).values()]
    if qtype == "score":
        return [str(v) for v in (question.get("criteria") or [])]
    if qtype == "noul":
        return ["false", "true"]
    return []


def routing_case_input_fits(
    state_obj: dict[str, Any],
    questions: dict[str, Any],
    *,
    max_bytes: int = MAX_PATH_UTF8_BYTES,
) -> bool:
    """校验编码后每条候选路径（STATE + QUESTION + CANDIDATE）严格 <= 2048 UTF-8 字节。"""
    state_text = _canonical_json(state_obj)
    for question in questions.values():
        instructions = str(question.get("instructions") or "")
        for candidate in _question_candidates(question):
            path_text = f"[STATE] {state_text}\n[QUESTION] {instructions}\n[CANDIDATE] {candidate}"
            if len(path_text.encode("utf-8")) > max_bytes:
                return False
    return True


def _normalize_rounded_probabilities(
    probs: dict[str, float],
    best_key: str,
    *,
    digits: int = 6,
) -> dict[str, float]:
    """将概率分布确定性舍入到指定小数位，并把舍入尾差归拢至主选项保证总和精确为 1.0。"""
    rounded = {k: round(float(v), digits) for k, v in probs.items()}
    other_sum = sum(v for k, v in rounded.items() if k != best_key)
    rounded[best_key] = round(1.0 - other_sum, digits)
    return rounded


def compute_ibis_soft_probabilities(
    options: list[dict[str, Any]],
    selected_option_id: str,
    *,
    confidence_tier: PreferenceTier = "clear",
    primary_prob: float | None = None,
) -> dict[str, float]:
    """计算通道 A（IBIS 决策子树）归一化软倾向概率分布（Spec §4.1）。

    公式：
    - 预设档位：
      * ``close_call``（难分高下）: ``max(0.52, 1/K + 0.04)``
      * ``slight``（略微倾向）: ``0.70``
      * ``clear``（明确倾向，默认）: ``0.85``
      * ``decisive``（果断拍板）: ``0.95``
    - 其余方案 ``j != o*``：
      ``s_j = 0.35 * (n_pro_j - n_con_j - I_archived(o_j))``，按 softmax 分配 ``1 - alpha``；
    - 若 ``K >= 3`` 且存在次优方案 ``>= alpha - 0.01``，执行迭代注水上限截断并重归一化，
      恒保证 ``sum == 1.0`` 且唯一最大值键严格等于 ``selected_option_id``。
    """
    if len(options) < 2:
        raise RoutingCaseError("IBIS 方案权衡至少需要 2 个备选方案")
    option_ids = [str(opt["option_id"]) for opt in options]
    if len(set(option_ids)) != len(option_ids):
        raise RoutingCaseError("备选方案 option_id 存在重复")
    if selected_option_id not in option_ids:
        raise RoutingCaseError(f"选定的方案 {selected_option_id!r} 不在备选列表中")

    k = len(options)
    if primary_prob is not None:
        if isinstance(primary_prob, bool) or not isinstance(primary_prob, (int, float)) or not math.isfinite(float(primary_prob)):
            raise RoutingCaseError("主选概率质量 primary_prob 必须是有限数值")
        alpha = float(primary_prob)
        min_alpha = max(round(1.0 / k + 0.02, 4), 0.36)
        if not (min_alpha <= alpha <= 0.99):
            raise RoutingCaseError(f"主选概率质量需位于 [{min_alpha}, 0.99] 区间内")
    else:
        if confidence_tier not in VALID_PREFERENCE_TIERS:
            raise RoutingCaseError(f"不支持的把握度档位：{confidence_tier!r}")
        if confidence_tier == "close_call":
            alpha = max(0.52, (1.0 / k) + 0.04)
        elif confidence_tier == "slight":
            alpha = 0.70
        elif confidence_tier == "clear":
            alpha = 0.85
        else:
            alpha = 0.95

    other_opts = [opt for opt in options if str(opt["option_id"]) != selected_option_id]
    logits: dict[str, float] = {}
    for opt in other_opts:
        oid = str(opt["option_id"])
        n_pro = int(opt.get("pro_count", len(opt.get("pros_summary") or [])))
        n_con = int(opt.get("con_count", len(opt.get("cons_summary") or [])))
        is_archived = 1 if bool(opt.get("archived", False)) else 0
        logits[oid] = 0.35 * (n_pro - n_con - is_archived)

    max_logit = max(logits.values())
    weights = {oid: math.exp(score - max_logit) for oid, score in logits.items()}

    cap = alpha - 0.01
    remaining_mass = 1.0 - alpha
    assigned: dict[str, float] = {}
    free_ids = list(logits.keys())

    while free_ids:
        total_weight = sum(weights[oid] for oid in free_ids)
        proposals = {oid: remaining_mass * (weights[oid] / total_weight) for oid in free_ids}
        if k < 3:
            assigned.update(proposals)
            break
        over = [oid for oid, val in proposals.items() if val >= cap]
        if not over:
            assigned.update(proposals)
            break
        for oid in over:
            assigned[oid] = cap
            remaining_mass -= cap
        free_ids = [oid for oid in free_ids if oid not in assigned]

    raw_probs: dict[str, float] = {}
    for oid in option_ids:
        raw_probs[oid] = alpha if oid == selected_option_id else assigned[oid]
    result = _normalize_rounded_probabilities(raw_probs, selected_option_id, digits=6)
    # 最终安全断言：唯一最大键严格等于 selected_option_id
    runner_up = max(v for oid, v in result.items() if oid != selected_option_id)
    if result[selected_option_id] <= runner_up:
        raise RoutingCaseError("软概率计算未能保证主选方案为唯一最大值")
    return result


def _extract_predicted_distribution(
    qid: str,
    question: dict[str, Any],
    gate_prediction: dict[str, Any],
) -> dict[str, float] | None:
    """将多种上游预测结构（完整概率字典 / SGLang 条目 / GateDecision 摘要）归一化为分布 p_hat。"""
    keys = routing_question_keys(question)
    qtype = question["type"]

    raw_entry: Any = gate_prediction.get(qid)
    if isinstance(raw_entry, dict) and isinstance(raw_entry.get("probabilities"), dict):
        raw_entry = raw_entry["probabilities"]

    # 1) 直接提供了完整的概率字典
    if isinstance(raw_entry, dict):
        mapped: dict[str, float] = {}
        for k in keys:
            val = raw_entry.get(k)
            if val is None and qtype == "noul":
                alt = "yes" if k == "true" else "no"
                val = raw_entry.get(alt, raw_entry.get(alt.capitalize()))
            if val is not None and not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(float(val)):
                mapped[k] = max(0.0, float(val))
        if len(mapped) == len(keys) and sum(mapped.values()) > 0:
            total = sum(mapped.values())
            return {k: mapped[k] / total for k in keys}

    # 2) 兼容 GateDecision / SidecarHint 的摘要预测字段
    if qtype == "noul":
        if qid == "rel" and "confidence" in gate_prediction:
            conf = max(0.0, min(1.0, float(gate_prediction["confidence"])))
            return {"true": conf, "false": 1.0 - conf}
        if isinstance(raw_entry, bool):
            conf = float(gate_prediction.get("confidence", gate_prediction.get("label_mass", 0.85)))
            conf = max(0.5, min(1.0, conf))
            return {"true": conf, "false": 1.0 - conf} if raw_entry else {"false": conf, "true": 1.0 - conf}
        return None

    if qtype == "score":
        # GateDecision.complexity 是 1..5 整数，AgentJev score 键是 0..4 字符串
        raw_score = raw_entry
        if raw_score is None and qid == "complexity":
            raw_score = gate_prediction.get("complexity")
        if raw_score is not None and not isinstance(raw_score, bool) and isinstance(raw_score, (int, float)):
            # 若明确标注 zero_based=True 则按 0..4 解释，否则按 GateDecision 1..5 减 1
            zero_based = bool(gate_prediction.get("zero_based", False))
            idx = int(round(float(raw_score))) - (0 if zero_based else 1)
            idx = max(0, min(len(keys) - 1, idx))
            mass = float(gate_prediction.get("label_mass", gate_prediction.get("confidence", 0.80)))
            mass = max(1.0 / len(keys), min(1.0, mass))
            other = (1.0 - mass) / max(1, len(keys) - 1)
            return {k: (mass if k == str(idx) else other) for k in keys}
        return None

    if qtype == "choice":
        predicted_key: str | None = None
        if isinstance(raw_entry, str) and raw_entry in keys:
            predicted_key = raw_entry
        elif qid == "tag":
            rel_val = gate_prediction.get("relation") or gate_prediction.get("predicted_relation")
            if isinstance(rel_val, str) and rel_val in keys:
                predicted_key = rel_val
        if predicted_key is not None:
            conf = float(gate_prediction.get("tag_confidence", gate_prediction.get("confidence", 0.80)))
            conf = max(1.0 / len(keys), min(1.0, conf))
            other = (1.0 - conf) / max(1, len(keys) - 1)
            return {k: (conf if k == predicted_key else other) for k in keys}
    return None


def compute_disagreement_score(
    questions: dict[str, Any],
    gold: dict[str, Any],
    gate_prediction: dict[str, Any] | None,
) -> float:
    """计算与 :30001 原始预测的一范数纠偏价值分 d(p, p_hat) = 0.5 * sum |p_k - p_hat_k| ∈ [0, 1]。

    多题案例取各题纠偏分的最大值以置顶最严重误判；无原始预测或预测来自启发式兜底（fallback=True，如纯云端模式）时，
    按 Spec 默认返回 0.50，既保留本人 gold 软标签用于 0.6B 微调，又避免假常数干扰纠偏置顶排序。
    """
    if not isinstance(gate_prediction, dict) or not gate_prediction or gate_prediction.get("fallback") is True:
        return DEFAULT_DISAGREEMENT_SCORE
    scores: list[float] = []
    for qid, question in questions.items():
        if qid not in gold:
            continue
        p_hat = _extract_predicted_distribution(qid, question, gate_prediction)
        if p_hat is None:
            continue
        p = gold[qid]["probabilities"]
        l1_half = 0.5 * sum(abs(float(p[k]) - float(p_hat[k])) for k in p_hat)
        scores.append(max(0.0, min(1.0, l1_half)))
    if not scores:
        return DEFAULT_DISAGREEMENT_SCORE
    return round(max(scores), 4)


def _trim_state_for_budget(
    state_obj: dict[str, Any],
    questions: dict[str, Any],
    *,
    max_bytes: int = MAX_PATH_UTF8_BYTES,
) -> dict[str, Any]:
    """按确定性字符预算裁剪 state 文本字段，确保所有候选路径 <= 2048 UTF-8 字节。"""
    if routing_case_input_fits(state_obj, questions, max_bytes=max_bytes):
        return state_obj

    working = json.loads(json.dumps(state_obj, ensure_ascii=False))
    # 逐轮收缩长字段（保结构不删键）
    for ratio in (0.75, 0.55, 0.40, 0.28, 0.18, 0.10):
        # 1) thinking_gate / sidecar_rag 字段
        for key in ("body_excerpt", "delta_excerpt", "graph_summary", "query", "deleted_excerpt"):
            val = working.get(key)
            if isinstance(val, str) and len(val) > 24:
                working[key] = val[: max(24, int(len(val) * ratio))].strip()
        cand = working.get("candidate")
        if isinstance(cand, dict) and isinstance(cand.get("snippet"), str) and len(cand["snippet"]) > 24:
            cand["snippet"] = cand["snippet"][: max(24, int(len(cand["snippet"]) * ratio))].strip()
        # 2) graph_choice 字段
        ctx = working.get("context")
        if isinstance(ctx, dict):
            if isinstance(ctx.get("goal"), str) and len(ctx["goal"]) > 24:
                ctx["goal"] = ctx["goal"][: max(24, int(len(ctx["goal"]) * ratio))].strip()
            if isinstance(ctx.get("constraints"), list):
                ctx["constraints"] = [
                    str(c)[: max(16, int(len(str(c)) * ratio))].strip()
                    for c in ctx["constraints"][:4]
                    if str(c).strip()
                ]
        opts = working.get("options")
        if isinstance(opts, list):
            for opt in opts:
                if not isinstance(opt, dict):
                    continue
                for list_key in ("pros_summary", "cons_summary"):
                    if isinstance(opt.get(list_key), list):
                        opt[list_key] = [
                            str(s)[: max(12, int(len(str(s)) * ratio))].strip()
                            for s in opt[list_key][:2]
                            if str(s).strip()
                        ]
        if routing_case_input_fits(working, questions, max_bytes=max_bytes):
            return working

    # 极端长选项文案兜底：保留核心摘要，避免阻塞采集但仍严守 <= 2048 字节上限
    ctx = working.get("context")
    if isinstance(ctx, dict) and isinstance(ctx.get("constraints"), list):
        ctx["constraints"] = [str(c)[:28] for c in ctx["constraints"][:2]]
    opts = working.get("options")
    if isinstance(opts, list):
        for opt in opts:
            if isinstance(opt, dict):
                opt["pros_summary"] = []
                opt["cons_summary"] = []
    if routing_case_input_fits(working, questions, max_bytes=max_bytes):
        return working
    raise RoutingCaseError("training_input_too_long")


def _compact_graph_summary(graph: dict[str, Any] | None, *, max_nodes: int = 12) -> str:
    if not isinstance(graph, dict):
        return ""
    nodes = graph.get("nodes")
    if not isinstance(nodes, list):
        return ""
    parts: list[str] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        if not is_personal_eligible_node(node):
            continue
        label = _clean_text(node.get("label"), max_len=36)
        kind = str(node.get("kind") or "fact")
        if label:
            parts.append(f"[{kind}]{label}")
        if len(parts) >= max_nodes:
            break
    return "；".join(parts)


# ———————————————————— 通道 A / B 样本构造器 ————————————————————


def build_ibis_option_weighing_record(
    *,
    diary_id: str,
    issue_node_id: str,
    selected_option_id: str,
    graph: dict[str, Any] | None = None,
    options: list[dict[str, Any]] | None = None,
    goal: str | None = None,
    constraints: list[str] | None = None,
    energy: str | None = None,
    confidence_tier: PreferenceTier = "clear",
    primary_prob: float | None = None,
    archived_option_ids: list[str] | None = None,
    raw_body: str | None = None,
    revision_id: str | None = None,
    ckpt_id: str | None = None,
    gate_prediction: dict[str, Any] | None = None,
    evidence: list[dict[str, Any]] | None = None,
    generator_model: str | None = None,
) -> dict[str, Any]:
    """通道 A：将 IBIS 决策子树编译为 ``graph_choice`` 软倾向案例（严守决策前白名单与防文献污染）。"""
    clean_diary_id = _clean_text(diary_id, max_len=128)
    clean_issue_id = _clean_text(issue_node_id, max_len=64)
    if not clean_diary_id or not clean_issue_id:
        raise RoutingCaseError("diary_id 与 issue_node_id 不能为空")

    archived_set = {str(oid).strip() for oid in (archived_option_ids or []) if str(oid).strip()}
    resolved_goal = _clean_text(goal, max_len=160)
    resolved_constraints: list[str] = [
        _clean_text(c, max_len=80) for c in (constraints or []) if _clean_text(c, max_len=80)
    ][:4]
    resolved_options: list[dict[str, Any]] = []
    source_node_ids: list[str] = [clean_issue_id]
    collected_evidence: list[dict[str, Any]] = list(evidence or [])

    if isinstance(graph, dict) and isinstance(graph.get("nodes"), list):
        nodes_by_id = {
            str(n["id"]): n
            for n in graph["nodes"]
            if isinstance(n, dict) and n.get("id")
        }
        issue_node = nodes_by_id.get(clean_issue_id)
        if issue_node is not None:
            if not is_personal_eligible_node(issue_node):
                raise RoutingCaseError("外部文献源节点或未确认候选节点禁止生成个人方案偏好样本")
            if not resolved_goal:
                resolved_goal = _clean_text(issue_node.get("label"), max_len=160)
            ev = issue_node.get("evidence")
            if isinstance(ev, dict) and ev.get("source_type") in (None, "diary_body") and not collected_evidence:
                collected_evidence.append(ev)

        if not resolved_constraints:
            for node in graph["nodes"]:
                if not isinstance(node, dict) or node.get("kind") != "fact":
                    continue
                if node.get("parent_id") != clean_issue_id:
                    continue
                if not is_personal_eligible_node(node):
                    continue
                fact_label = _clean_text(node.get("label"), max_len=80)
                if fact_label and fact_label not in resolved_constraints:
                    resolved_constraints.append(fact_label)
                if len(resolved_constraints) >= 4:
                    break

        if options is None:
            # 从画布直接抽取挂载在 issue 下的已确认个人 option 子节点及其 pro/con 子卡
            for node in graph["nodes"]:
                if not isinstance(node, dict) or node.get("kind") != "option":
                    continue
                if node.get("parent_id") != clean_issue_id:
                    continue
                if not is_personal_eligible_node(node):
                    continue
                opt_node_id = str(node["id"])
                pros: list[str] = []
                cons: list[str] = []
                pro_count = 0
                con_count = 0
                for child in graph["nodes"]:
                    if not isinstance(child, dict) or child.get("parent_id") != opt_node_id:
                        continue
                    if not is_personal_eligible_node(child):
                        continue
                    c_label = _clean_text(child.get("label"), max_len=60)
                    if child.get("kind") == "pro":
                        pro_count += 1
                        if c_label and len(pros) < 2:
                            pros.append(c_label)
                    elif child.get("kind") == "con":
                        con_count += 1
                        if c_label and len(cons) < 2:
                            cons.append(c_label)
                resolved_options.append(
                    {
                        "option_id": f"opt_{opt_node_id}" if not opt_node_id.startswith("opt_") else opt_node_id,
                        "node_id": opt_node_id,
                        "text": _clean_text(node.get("label"), max_len=120),
                        "pros_summary": pros,
                        "cons_summary": cons,
                        "pro_count": pro_count,
                        "con_count": con_count,
                        "archived": opt_node_id in archived_set or f"opt_{opt_node_id}" in archived_set,
                    }
                )
                ev = node.get("evidence")
                if isinstance(ev, dict) and ev.get("source_type") in (None, "diary_body") and evidence is None:
                    collected_evidence.append(ev)

    if options is not None:
        for opt in options:
            if not isinstance(opt, dict):
                raise RoutingCaseError("option 项必须是对象")
            # 若显式传入节点元数据，同样执行防外部文献/候选节点污染校验
            if any(k in opt for k in ("kind", "origin", "stage", "personal_eligible")):
                if not is_personal_eligible_node(opt):
                    raise RoutingCaseError("外部文献源节点或未确认候选节点禁止作为个人偏好选项")
            oid = _clean_text(opt.get("option_id") or opt.get("id"), max_len=64)
            text = _clean_text(opt.get("text") or opt.get("label"), max_len=120)
            if not oid or not text:
                raise RoutingCaseError("每个备选方案必须包含非空的 option_id 与 text")
            pros = [_clean_text(p, max_len=60) for p in (opt.get("pros_summary") or []) if _clean_text(p, max_len=60)][:2]
            cons = [_clean_text(c, max_len=60) for c in (opt.get("cons_summary") or []) if _clean_text(c, max_len=60)][:2]
            node_id = _clean_text(opt.get("node_id") or oid, max_len=64)
            resolved_options.append(
                {
                    "option_id": oid,
                    "node_id": node_id,
                    "text": text,
                    "pros_summary": pros,
                    "cons_summary": cons,
                    "pro_count": int(opt.get("pro_count", len(pros))),
                    "con_count": int(opt.get("con_count", len(cons))),
                    "archived": bool(opt.get("archived", False)) or oid in archived_set or node_id in archived_set,
                }
            )

    # 兼容传原始 node_id 或 opt_{node_id}
    normalized_selected = _clean_text(selected_option_id, max_len=64)
    if normalized_selected not in {o["option_id"] for o in resolved_options}:
        prefixed = f"opt_{normalized_selected}"
        if prefixed in {o["option_id"] for o in resolved_options}:
            normalized_selected = prefixed
        else:
            raise RoutingCaseError(f"选定方案 {selected_option_id!r} 不在已确认个人备选方案中")

    if len(resolved_options) < 2:
        raise RoutingCaseError("IBIS 决策子树至少需要 2 个已确认的个人备选方案")

    # 最多保留 6 项备选方案：保证主选方案恒被保留
    if len(resolved_options) > 6:
        selected_item = next(o for o in resolved_options if o["option_id"] == normalized_selected)
        others = [o for o in resolved_options if o["option_id"] != normalized_selected]
        others.sort(key=lambda o: (o["pro_count"] + o["con_count"], not o["archived"]), reverse=True)
        resolved_options = [selected_item, *others[:5]]

    # 校验选项描述两两不同（AgentJev 合同要求）
    texts = [o["text"] for o in resolved_options]
    if len(set(texts)) != len(texts):
        raise RoutingCaseError("备选方案文案存在重复，无法构成合法选择题")

    for opt in resolved_options:
        nid = str(opt.get("node_id") or opt["option_id"])
        if nid not in source_node_ids:
            source_node_ids.append(nid)

    validated_evidence = (
        validate_body_evidence_spans(raw_body, collected_evidence, require_non_empty=False)
        if collected_evidence
        else []
    )

    # 严格决策前白名单：不含任何 outcome、archive_note 或最终答案
    state_obj: dict[str, Any] = {
        "task": "predict_endorsed_action",
        "context": {
            "energy": _clean_text(energy, max_len=40) or None,
            "goal": resolved_goal or "当前议题方案权衡",
            "constraints": resolved_constraints,
        },
        "options": [
            {
                "option_id": opt["option_id"],
                "text": opt["text"],
                "pros_summary": opt["pros_summary"],
                "cons_summary": opt["cons_summary"],
            }
            for opt in resolved_options
        ],
    }

    questions = {
        GRAPH_CHOICE_QUESTION_ID: {
            "type": "choice",
            "instructions": GRAPH_CHOICE_INSTRUCTIONS,
            "criteria": {opt["option_id"]: opt["text"] for opt in resolved_options},
        }
    }
    probs = compute_ibis_soft_probabilities(
        resolved_options,
        normalized_selected,
        confidence_tier=confidence_tier,
        primary_prob=primary_prob,
    )
    gold = {
        GRAPH_CHOICE_QUESTION_ID: {
            "answer": normalized_selected,
            "probabilities": probs,
        }
    }

    state_obj = _trim_state_for_budget(state_obj, questions)
    validate_routing_question_and_gold(questions, gold, row_id=f"ibis:{clean_diary_id}:{clean_issue_id}")
    disagreement = compute_disagreement_score(questions, gold, gate_prediction)
    title = f"方案权衡：{resolved_goal or resolved_options[0]['text']}"[:120]

    return {
        "diary_id": clean_diary_id,
        "revision_id": _clean_text(revision_id, max_len=128) or None,
        "ckpt_id": _clean_text(ckpt_id, max_len=64) or None,
        "group_id": f"diary-{clean_diary_id}",
        "dedup_key": f"ibis:{clean_diary_id}:{clean_issue_id}",
        "workflow": "graph_choice",
        "signal_kind": "ibis_option_weighing",
        "title": title,
        "source_node_ids": source_node_ids,
        "evidence": validated_evidence,
        "state": state_obj,
        "questions": questions,
        "gold": gold,
        "gate_prediction": gate_prediction,
        "generator_model": sanitize_generator_model(generator_model),
        "context_meta": {"issue_node_id": clean_issue_id},
        "disagreement_score": disagreement,
        # 附加元数据用于后续 PATCH 重算软概率（不进入 AgentJev state）
        "_ibis_option_meta": [
            {
                "option_id": opt["option_id"],
                "pro_count": opt["pro_count"],
                "con_count": opt["con_count"],
                "archived": opt["archived"],
            }
            for opt in resolved_options
        ],
    }


def build_wheel_noise_prune_record(
    *,
    diary_id: str,
    node: dict[str, Any],
    raw_body: str,
    body_retained: bool = True,
    graph: dict[str, Any] | None = None,
    graph_summary: str | None = None,
    revision_id: str | None = None,
    ckpt_id: str | None = None,
    gate_prediction: dict[str, Any] | None = None,
    evidence: list[dict[str, Any]] | None = None,
    generator_model: str | None = None,
    issue_node_id: str | None = None,
) -> dict[str, Any] | None:
    """通道 B-1：轮盘删废卡（3s 正文保留确认）→ ``thinking_gate: should_update = false``。"""
    clean_diary_id = _clean_text(diary_id, max_len=128)
    if not clean_diary_id:
        raise RoutingCaseError("diary_id 不能为空")
    if not body_retained:
        return None
    if not isinstance(node, dict):
        raise RoutingCaseError("被删除的卡片节点不能为空")
    if not is_personal_eligible_node(node):
        raise RoutingCaseError("外部文献源节点或未确认候选节点禁止生成删废卡路由样本")
    origin = node.get("origin") or "body"
    if origin != "body":
        raise RoutingCaseError("仅 origin == 'body' 的正文实线卡片删除可生成 should_update 负样本")

    node_id = _clean_text(node.get("id"), max_len=64)
    if not node_id:
        raise RoutingCaseError("节点 id 不能为空")

    ev_list: list[dict[str, Any]] = list(evidence or [])
    if not ev_list and isinstance(node.get("evidence"), dict):
        ev_list.append(node["evidence"])
    validated_evidence = validate_body_evidence_spans(raw_body, ev_list, require_non_empty=True)
    primary_quote = str(validated_evidence[0]["quote"])
    quote_hash = hashlib.sha256(primary_quote.encode("utf-8")).hexdigest()[:16]

    summary = _clean_text(graph_summary, max_len=400) if graph_summary else _compact_graph_summary(graph)
    state_obj: dict[str, Any] = {
        "signal": "wheel_noise_prune",
        "body_excerpt": raw_body[-800:],
        "delta_excerpt": primary_quote[:300],
        "pruned_card": {
            "kind": str(node.get("kind") or "fact"),
            "label": _clean_text(node.get("label"), max_len=120),
        },
        "graph_summary": summary,
    }
    questions = {
        "should_update": build_agentjev_gate_question("should_update"),
    }
    gold = {
        "should_update": {
            "answer": False,
            "probabilities": {"false": 0.90, "true": 0.10},
        }
    }
    state_obj = _trim_state_for_budget(state_obj, questions)
    validate_routing_question_and_gold(questions, gold, row_id=f"prune:{clean_diary_id}:{quote_hash}")
    disagreement = compute_disagreement_score(questions, gold, gate_prediction)
    label = _clean_text(node.get("label"), max_len=60) or primary_quote[:40]
    clean_model = sanitize_generator_model(generator_model)
    resolved_parent_id = _clean_text(node.get("parent_id"), max_len=64) or None
    resolved_issue_id = _clean_text(issue_node_id, max_len=64) or _resolve_root_issue_id(graph, node)
    context_meta: dict[str, Any] = {
        "quote_hash": quote_hash,
        "quote_preview": primary_quote[:80],
    }
    if resolved_parent_id:
        context_meta["parent_node_id"] = resolved_parent_id
    if resolved_issue_id:
        context_meta["issue_node_id"] = resolved_issue_id

    return {
        "diary_id": clean_diary_id,
        "revision_id": _clean_text(revision_id, max_len=128) or None,
        "ckpt_id": _clean_text(ckpt_id, max_len=64) or None,
        "group_id": f"diary-{clean_diary_id}",
        "dedup_key": f"prune:{clean_diary_id}:{quote_hash}",
        "workflow": "thinking_gate",
        "signal_kind": "wheel_noise_prune",
        "title": f"删废卡纠偏：{label}"[:120],
        "source_node_ids": [node_id],
        "evidence": validated_evidence,
        "state": state_obj,
        "questions": questions,
        "gold": gold,
        "gate_prediction": gate_prediction,
        "generator_model": clean_model,
        "context_meta": context_meta,
        "disagreement_score": disagreement,
    }


def build_wheel_diverge_escalation_record(
    *,
    diary_id: str,
    node: dict[str, Any],
    diverge_mode: str,
    raw_body: str = "",
    graph: dict[str, Any] | None = None,
    graph_summary: str | None = None,
    gate_complexity: int | None = None,
    revision_id: str | None = None,
    ckpt_id: str | None = None,
    gate_prediction: dict[str, Any] | None = None,
    evidence: list[dict[str, Any]] | None = None,
    generator_model: str | None = None,
) -> dict[str, Any] | None:
    """通道 B-2：低复杂度预测下主动触发轮盘发散 → ``thinking_gate: complexity + thinking_move``。"""
    clean_diary_id = _clean_text(diary_id, max_len=128)
    if not clean_diary_id:
        raise RoutingCaseError("diary_id 不能为空")
    if not isinstance(node, dict):
        raise RoutingCaseError("目标节点不能为空")
    if not is_personal_eligible_node(node):
        raise RoutingCaseError("外部文献源节点或未确认候选节点禁止生成发散升级路由样本")

    node_id = _clean_text(node.get("id"), max_len=64)
    if not node_id:
        raise RoutingCaseError("目标节点 id 不能为空")

    spec = DIVERGE_ESCALATION_SPECS.get(str(diverge_mode or "").strip())
    if spec is None:
        raise RoutingCaseError(f"不支持的轮盘发散模式：{diverge_mode!r}")

    effective_complexity = gate_complexity
    if effective_complexity is None and isinstance(gate_prediction, dict):
        raw_c = gate_prediction.get("complexity")
        if not isinstance(raw_c, bool) and isinstance(raw_c, (int, float)):
            effective_complexity = int(round(float(raw_c)))
    if effective_complexity is not None and effective_complexity > 3:
        # 网关已判定高复杂度（4/5 档），不构成低判升级纠偏
        return None

    ev_list: list[dict[str, Any]] = list(evidence or [])
    if not ev_list and isinstance(node.get("evidence"), dict) and node["evidence"].get("source_type") in (None, "diary_body"):
        ev_list.append(node["evidence"])
    validated_evidence = (
        validate_body_evidence_spans(raw_body if raw_body else None, ev_list, require_non_empty=False)
        if ev_list
        else []
    )

    canonical_mode = str(spec["canonical_mode"])
    target_move = str(spec["thinking_move"])
    move_probs = {
        k: (0.82 if k == target_move else 0.06)
        for k in _THINKING_MOVE_KEYS
    }
    summary = _clean_text(graph_summary, max_len=400) if graph_summary else _compact_graph_summary(graph)
    node_label = _clean_text(node.get("label"), max_len=120)
    state_obj: dict[str, Any] = {
        "signal": "wheel_diverge_escalation",
        "body_excerpt": raw_body[-800:] if raw_body else node_label,
        "target_node": {
            "id": node_id,
            "kind": str(node.get("kind") or "issue"),
            "label": node_label,
        },
        "graph_summary": summary,
    }
    questions = {
        "complexity": build_agentjev_gate_question("complexity"),
        "thinking_move": build_agentjev_gate_question("thinking_move"),
    }
    gold = {
        "complexity": {
            "answer": int(spec["complexity_answer"]),
            "probabilities": dict(spec["complexity_probs"]),
        },
        "thinking_move": {
            "answer": target_move,
            "probabilities": move_probs,
        },
    }
    state_obj = _trim_state_for_budget(state_obj, questions)
    dedup_key = f"esc:{clean_diary_id}:{node_id}:{canonical_mode}"
    validate_routing_question_and_gold(questions, gold, row_id=dedup_key)
    disagreement = compute_disagreement_score(questions, gold, gate_prediction)

    return {
        "diary_id": clean_diary_id,
        "revision_id": _clean_text(revision_id, max_len=128) or None,
        "ckpt_id": _clean_text(ckpt_id, max_len=64) or None,
        "group_id": f"diary-{clean_diary_id}",
        "dedup_key": dedup_key,
        "workflow": "thinking_gate",
        "signal_kind": "wheel_diverge_escalation",
        "title": f"深挖升级（{canonical_mode}）：{node_label or node_id}"[:120],
        "source_node_ids": [node_id],
        "evidence": validated_evidence,
        "state": state_obj,
        "questions": questions,
        "gold": gold,
        "gate_prediction": gate_prediction,
        "generator_model": sanitize_generator_model(generator_model),
        "context_meta": {
            "issue_node_id": _resolve_root_issue_id(graph, node),
            "parent_node_id": _clean_text(node.get("parent_id"), max_len=64) or None,
        },
        "disagreement_score": disagreement,
    }


def _build_sidecar_tag_probabilities(
    relation: str,
    *,
    overridden: bool,
) -> dict[str, float]:
    if relation not in VALID_RAG_RELATIONS:
        raise RoutingCaseError(f"不支持的旁路参考关系类型：{relation!r}")
    primary = 0.92 if overridden else 0.88
    other = round((1.0 - primary) / (len(_SIDECAR_TAG_KEYS) - 1), 6)
    probs = {k: (primary if k == relation else other) for k in _SIDECAR_TAG_KEYS}
    return _normalize_rounded_probabilities(probs, relation, digits=6)


def build_sidecar_pin_records(
    *,
    diary_id: str,
    node_id: str,
    ref_id: str,
    ref_title: str,
    ref_snippet: str,
    relation: str = "similar_case",
    predicted_relation: str | None = None,
    relation_overridden: bool = False,
    query: str = "",
    raw_body: str = "",
    target_node: dict[str, Any] | None = None,
    graph: dict[str, Any] | None = None,
    graph_summary: str | None = None,
    revision_id: str | None = None,
    ckpt_id: str | None = None,
    gate_prediction: dict[str, Any] | None = None,
    evidence: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """通道 B-3：引入 📎 旁路参考 → 同时生成 ``sidecar_rag (rel+tag)`` 与 ``thinking_gate (need_rag)`` 两条样本。"""
    clean_diary_id = _clean_text(diary_id, max_len=128)
    clean_node_id = _clean_text(node_id, max_len=64) or "canvas"
    clean_ref_id = _clean_text(ref_id, max_len=128)
    clean_title = _clean_text(ref_title, max_len=160)
    clean_snippet = _clean_text(ref_snippet, max_len=400)
    if not clean_diary_id or not clean_ref_id:
        raise RoutingCaseError("diary_id 与 ref_id 不能为空")
    if not clean_title and not clean_snippet:
        raise RoutingCaseError("旁路参考标题与摘要不能同时为空")
    if not clean_title:
        clean_title = clean_snippet[:40]

    if target_node is not None and not is_personal_eligible_node(target_node):
        raise RoutingCaseError("外部文献源节点或未确认候选节点禁止生成旁路引入样本")

    is_overridden = bool(relation_overridden) or (
        isinstance(predicted_relation, str)
        and predicted_relation in VALID_RAG_RELATIONS
        and predicted_relation != relation
    )
    effective_query = _clean_text(query or raw_body, max_len=600)
    if not effective_query:
        raise RoutingCaseError("旁路参考采样需要非空的思考上下文 query 或正文内容")

    validated_evidence = (
        validate_body_evidence_spans(raw_body if raw_body else None, list(evidence), require_non_empty=False)
        if evidence
        else []
    )
    summary = _clean_text(graph_summary, max_len=400) if graph_summary else _compact_graph_summary(graph)

    # 1) sidecar_rag: rel (noul) + tag (choice)
    rag_state = {
        "query": effective_query[-600:],
        "candidate": {
            "ref_id": clean_ref_id,
            "title": clean_title,
            "snippet": clean_snippet[:SIDECAR_SNIPPET_MAX_CHARS],
        },
    }
    rag_questions = {
        "rel": build_agentjev_sidecar_rel_question(clean_title, clean_snippet),
        "tag": build_agentjev_sidecar_tag_question(clean_title),
    }
    rag_gold = {
        "rel": {
            "answer": True,
            "probabilities": {"false": 0.05, "true": 0.95},
        },
        "tag": {
            "answer": relation,
            "probabilities": _build_sidecar_tag_probabilities(relation, overridden=is_overridden),
        },
    }
    rag_state = _trim_state_for_budget(rag_state, rag_questions)
    rag_dedup = f"pin:{clean_diary_id}:{clean_node_id}:{clean_ref_id}"
    validate_routing_question_and_gold(rag_questions, rag_gold, row_id=rag_dedup)
    rag_pred: dict[str, Any] | None = dict(gate_prediction) if isinstance(gate_prediction, dict) else None
    if predicted_relation and (rag_pred is None or "relation" not in rag_pred and "tag" not in rag_pred):
        rag_pred = {**(rag_pred or {}), "predicted_relation": predicted_relation}
    rag_disagreement = compute_disagreement_score(rag_questions, rag_gold, rag_pred)

    rag_record = {
        "diary_id": clean_diary_id,
        "revision_id": _clean_text(revision_id, max_len=128) or None,
        "ckpt_id": _clean_text(ckpt_id, max_len=64) or None,
        "group_id": f"diary-{clean_diary_id}",
        "dedup_key": rag_dedup,
        "workflow": "sidecar_rag",
        "signal_kind": "sidecar_pin",
        "title": f"引入旁路参考（{relation}）：{clean_title}"[:120],
        "source_node_ids": [clean_node_id],
        "evidence": validated_evidence,
        "state": rag_state,
        "questions": rag_questions,
        "gold": rag_gold,
        "gate_prediction": rag_pred,
        "disagreement_score": rag_disagreement,
    }

    # 2) thinking_gate: need_rag (noul)
    gate_state = {
        "signal": "sidecar_pin",
        "body_excerpt": (raw_body or effective_query)[-800:],
        "delta_excerpt": effective_query[-300:],
        "graph_summary": summary,
    }
    gate_questions = {
        "need_rag": build_agentjev_gate_question("need_rag"),
    }
    gate_gold = {
        "need_rag": {
            "answer": True,
            "probabilities": {"false": 0.06, "true": 0.94},
        }
    }
    gate_state = _trim_state_for_budget(gate_state, gate_questions)
    gate_dedup = f"pin:{clean_diary_id}:{clean_node_id}:{clean_ref_id}:need_rag"
    validate_routing_question_and_gold(gate_questions, gate_gold, row_id=gate_dedup)
    gate_disagreement = compute_disagreement_score(gate_questions, gate_gold, gate_prediction)

    gate_record = {
        "diary_id": clean_diary_id,
        "revision_id": _clean_text(revision_id, max_len=128) or None,
        "ckpt_id": _clean_text(ckpt_id, max_len=64) or None,
        "group_id": f"diary-{clean_diary_id}",
        "dedup_key": gate_dedup,
        "workflow": "thinking_gate",
        "signal_kind": "sidecar_pin",
        "title": f"确认需要历史参考：{clean_title}"[:120],
        "source_node_ids": [clean_node_id],
        "evidence": validated_evidence,
        "state": gate_state,
        "questions": gate_questions,
        "gold": gate_gold,
        "gate_prediction": gate_prediction,
        "disagreement_score": gate_disagreement,
    }

    return [rag_record, gate_record]


def build_sidecar_dismiss_record(
    *,
    diary_id: str,
    node_id: str,
    ref_id: str,
    ref_title: str,
    ref_snippet: str,
    query: str = "",
    raw_body: str = "",
    target_node: dict[str, Any] | None = None,
    revision_id: str | None = None,
    ckpt_id: str | None = None,
    gate_prediction: dict[str, Any] | None = None,
    evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """通道 B-4：忽略 📎 旁路提示（困难负样本）→ ``sidecar_rag: rel = false``（不附带伪 tag 题）。"""
    clean_diary_id = _clean_text(diary_id, max_len=128)
    clean_node_id = _clean_text(node_id, max_len=64) or "canvas"
    clean_ref_id = _clean_text(ref_id, max_len=128)
    clean_title = _clean_text(ref_title, max_len=160)
    clean_snippet = _clean_text(ref_snippet, max_len=400)
    if not clean_diary_id or not clean_ref_id:
        raise RoutingCaseError("diary_id 与 ref_id 不能为空")
    if not clean_title and not clean_snippet:
        raise RoutingCaseError("旁路参考标题与摘要不能同时为空")
    if not clean_title:
        clean_title = clean_snippet[:40]

    if target_node is not None and not is_personal_eligible_node(target_node):
        raise RoutingCaseError("外部文献源节点或未确认候选节点禁止生成旁路忽略样本")

    effective_query = _clean_text(query or raw_body, max_len=600)
    if not effective_query:
        raise RoutingCaseError("旁路忽略采样需要非空的思考上下文 query 或正文内容")

    validated_evidence = (
        validate_body_evidence_spans(raw_body if raw_body else None, list(evidence), require_non_empty=False)
        if evidence
        else []
    )
    rag_state = {
        "query": effective_query[-600:],
        "candidate": {
            "ref_id": clean_ref_id,
            "title": clean_title,
            "snippet": clean_snippet[:SIDECAR_SNIPPET_MAX_CHARS],
        },
    }
    rag_questions = {
        "rel": build_agentjev_sidecar_rel_question(clean_title, clean_snippet),
    }
    rag_gold = {
        "rel": {
            "answer": False,
            "probabilities": {"false": 0.92, "true": 0.08},
        }
    }
    rag_state = _trim_state_for_budget(rag_state, rag_questions)
    dedup_key = f"dismiss:{clean_diary_id}:{clean_node_id}:{clean_ref_id}"
    validate_routing_question_and_gold(rag_questions, rag_gold, row_id=dedup_key)
    disagreement = compute_disagreement_score(rag_questions, rag_gold, gate_prediction)

    return {
        "diary_id": clean_diary_id,
        "revision_id": _clean_text(revision_id, max_len=128) or None,
        "ckpt_id": _clean_text(ckpt_id, max_len=64) or None,
        "group_id": f"diary-{clean_diary_id}",
        "dedup_key": dedup_key,
        "workflow": "sidecar_rag",
        "signal_kind": "sidecar_dismiss",
        "title": f"忽略无关旁路参考：{clean_title}"[:120],
        "source_node_ids": [clean_node_id],
        "evidence": validated_evidence,
        "state": rag_state,
        "questions": rag_questions,
        "gold": rag_gold,
        "gate_prediction": gate_prediction,
        "disagreement_score": disagreement,
    }


# ———————————————————— 持久化与审阅服务 ————————————————————


def _resolve_source_provenance(
    diary_id: str,
    source_node_ids: list[str],
    *,
    board_title: str | None = None,
    diary_date: str | None = None,
) -> tuple[str | None, str | None]:
    """根据关联的思考画板标题或历史日记日期生成人类可读来源标题与一键直达画布路由。"""
    clean_did = str(diary_id or "").strip()
    if not clean_did:
        return None, None
    focus_node = next(
        (str(nid).strip() for nid in source_node_ids if isinstance(nid, str) and str(nid).strip() and str(nid).strip() != "canvas"),
        None,
    )
    focus_qs = f"&focus_node={_url_quote(focus_node, safe='')}" if focus_node else ""
    clean_btitle = (board_title or "").strip()
    clean_ddate = (diary_date or "").strip()
    if clean_btitle:
        return f"画板《{clean_btitle[:48]}》", f"/write?board={_url_quote(clean_did, safe='')}{focus_qs}"
    if clean_ddate:
        return f"日记 {clean_ddate}", f"/write?date={_url_quote(clean_ddate, safe='')}{focus_qs}"
    if clean_did.startswith("board-"):
        return f"思考画板 {clean_did[-8:]}", f"/write?board={_url_quote(clean_did, safe='')}{focus_qs}"
    if re.fullmatch(r"diary-\d{4}-\d{2}-\d{2}", clean_did):
        d_str = clean_did[6:]
        return f"日记 {d_str}", f"/write?date={d_str}{focus_qs}"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", clean_did):
        return f"日记 {clean_did}", f"/write?date={clean_did}{focus_qs}"
    return None, None


_ROUTING_CASE_JOINED_SELECT = """
SELECT r.*,
       b.title AS board_title,
       COALESCE(
           d.diary_date,
           CASE
               WHEN b.board_id IS NULL
                AND r.diary_id GLOB 'diary-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
               THEN substr(r.diary_id, 7)
               ELSE NULL
           END
       ) AS matched_diary_date
FROM thinking_routing_cases r
LEFT JOIN thinking_boards b ON b.board_id = r.diary_id
LEFT JOIN diaries d ON (
    d.id = r.diary_id
    OR (
        r.diary_id GLOB 'diary-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
        AND d.diary_date = substr(r.diary_id, 7)
    )
)
"""


def _row_to_routing_case(row: Any) -> dict[str, Any]:
    keys = row.keys()
    generator_model = row["generator_model"] if "generator_model" in keys else None
    raw_meta = row["context_meta_json"] if "context_meta_json" in keys else "{}"
    try:
        context_meta = json.loads(raw_meta or "{}")
        if not isinstance(context_meta, dict):
            context_meta = {}
    except (TypeError, ValueError):
        context_meta = {}
    signal_kind = str(row["signal_kind"])
    status = str(row["status"])
    is_noise_prune = signal_kind == "wheel_noise_prune"
    source_node_ids = [str(x) for x in (json.loads(row["source_node_ids_json"] or "[]") or [])]
    board_title = str(row["board_title"]) if "board_title" in keys and row["board_title"] else None
    diary_date = str(row["matched_diary_date"]) if "matched_diary_date" in keys and row["matched_diary_date"] else None
    source_title, source_route = _resolve_source_provenance(
        str(row["diary_id"]),
        source_node_ids,
        board_title=board_title,
        diary_date=diary_date,
    )
    return {
        "case_id": row["case_id"],
        "owner_id": row["owner_id"],
        "diary_id": row["diary_id"],
        "revision_id": row["revision_id"],
        "ckpt_id": row["ckpt_id"],
        "group_id": row["group_id"],
        "dedup_key": row["dedup_key"],
        "workflow": row["workflow"],
        "signal_kind": signal_kind,
        "title": row["title"],
        "source_title": source_title,
        "source_route": source_route,
        "source_node_ids": source_node_ids,
        "evidence": json.loads(row["evidence_json"] or "[]"),
        "state": json.loads(row["state_json"]),
        "questions": json.loads(row["questions_json"]),
        "gold": json.loads(row["gold_json"]),
        "gate_prediction": json.loads(row["gate_prediction_json"]) if row["gate_prediction_json"] else None,
        "generator_model": generator_model,
        "generator_tier": classify_generator_tier(generator_model),
        "review_mode": "prune_disambiguate" if is_noise_prune else "standard",
        "default_batch_selected": False if is_noise_prune else status in ("draft", "needs_review"),
        "retract_reason": context_meta.get("retract_reason"),
        "prune_resolution": context_meta.get("prune_resolution"),
        "context_meta": context_meta,
        "disagreement_score": float(row["disagreement_score"]),
        "status": status,
        "training_authorized": bool(row["training_authorized"]),
        "case_version": int(row["case_version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _diary_is_withdrawn(db: Any, diary_id: str) -> bool:
    row = db._conn.execute("SELECT withdrawn FROM diaries WHERE id = ?", (diary_id,)).fetchone()
    return bool(row is not None and row["withdrawn"])


def upsert_routing_case(
    db: Any,
    record: dict[str, Any],
    *,
    owner_id: str = DEFAULT_OWNER_ID,
    initial_status: Literal["draft", "needs_review"] = "needs_review",
) -> dict[str, Any]:
    """按 ``(owner_id, dedup_key)`` 幂等暂存一条待审路由/图谱案例（恒设 ``training_authorized = 0``）。"""
    if initial_status not in ("draft", "needs_review"):
        raise RoutingCaseError("采集暂存状态只能是 draft 或 needs_review")
    diary_id = str(record["diary_id"])
    dedup_key = str(record["dedup_key"])
    workflow = str(record["workflow"])
    signal_kind = str(record["signal_kind"])
    state_obj = record["state"]
    questions = record["questions"]
    gold = record["gold"]

    if workflow not in VALID_ROUTING_WORKFLOWS:
        raise RoutingCaseError(f"不支持的 workflow：{workflow!r}")
    if signal_kind not in VALID_SIGNAL_KINDS:
        raise RoutingCaseError(f"不支持的 signal_kind：{signal_kind!r}")
    validate_routing_question_and_gold(questions, gold, row_id=dedup_key)
    if not routing_case_input_fits(state_obj, questions):
        raise RoutingCaseError("training_input_too_long")
    # 落库前即以 AgentJev 契约试编一次，避免脏样本入库
    to_agentjev_case(
        {
            "id": dedup_key,
            "group_id": f"diary-{diary_id}",
            "workflow": workflow,
            "state": state_obj,
            "questions": questions,
            "gold": gold,
        }
    )

    now = now_iso()
    with db.transaction():
        if _diary_is_withdrawn(db, diary_id):
            raise RoutingCaseConflict("source_changed", "日记已来源撤回，不能继续采集路由样本")

        existing = db._conn.execute(
            "SELECT case_id, case_version FROM thinking_routing_cases WHERE owner_id = ? AND dedup_key = ?",
            (owner_id, dedup_key),
        ).fetchone()

        source_node_ids_json = json.dumps(record.get("source_node_ids") or [], ensure_ascii=False)
        evidence_json = json.dumps(record.get("evidence") or [], ensure_ascii=False)
        state_json = _canonical_json(state_obj)
        questions_json = json.dumps(questions, ensure_ascii=False, separators=(",", ":"))
        gold_json = json.dumps(gold, ensure_ascii=False, separators=(",", ":"))
        gate_pred = record.get("gate_prediction")
        gate_prediction_json = (
            json.dumps(gate_pred, ensure_ascii=False, separators=(",", ":"))
            if isinstance(gate_pred, dict)
            else None
        )
        generator_model = sanitize_generator_model(record.get("generator_model"))
        raw_meta = record.get("context_meta")
        context_meta_json = json.dumps(
            raw_meta if isinstance(raw_meta, dict) else {},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        disagreement = max(0.0, min(1.0, float(record.get("disagreement_score", DEFAULT_DISAGREEMENT_SCORE))))

        if existing is not None:
            case_id = str(existing["case_id"])
            db._conn.execute(
                """
                UPDATE thinking_routing_cases
                SET revision_id = ?,
                    ckpt_id = ?,
                    title = ?,
                    source_node_ids_json = ?,
                    evidence_json = ?,
                    state_json = ?,
                    questions_json = ?,
                    gold_json = ?,
                    gate_prediction_json = ?,
                    generator_model = COALESCE(?, generator_model),
                    context_meta_json = ?,
                    disagreement_score = ?,
                    status = ?,
                    training_authorized = 0,
                    case_version = case_version + 1,
                    updated_at = ?
                WHERE case_id = ?
                """,
                (
                    record.get("revision_id"),
                    record.get("ckpt_id"),
                    str(record["title"]),
                    source_node_ids_json,
                    evidence_json,
                    state_json,
                    questions_json,
                    gold_json,
                    gate_prediction_json,
                    generator_model,
                    context_meta_json,
                    disagreement,
                    initial_status,
                    now,
                    case_id,
                ),
            )
        else:
            case_id = f"rcase-{uuid.uuid4().hex[:16]}"
            db._conn.execute(
                """
                INSERT INTO thinking_routing_cases(
                    case_id, owner_id, diary_id, revision_id, ckpt_id, group_id,
                    dedup_key, workflow, signal_kind, title, source_node_ids_json,
                    evidence_json, state_json, questions_json, gold_json,
                    gate_prediction_json, generator_model, context_meta_json,
                    disagreement_score, status, training_authorized, case_version,
                    created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    case_id,
                    owner_id,
                    diary_id,
                    record.get("revision_id"),
                    record.get("ckpt_id"),
                    f"diary-{diary_id}",
                    dedup_key,
                    workflow,
                    signal_kind,
                    str(record["title"]),
                    source_node_ids_json,
                    evidence_json,
                    state_json,
                    questions_json,
                    gold_json,
                    gate_prediction_json,
                    generator_model,
                    context_meta_json,
                    disagreement,
                    initial_status,
                    0,
                    1,
                    now,
                    now,
                ),
            )
        row = db._conn.execute(
            f"{_ROUTING_CASE_JOINED_SELECT} WHERE r.case_id = ?",
            (case_id,),
        ).fetchone()
    assert row is not None
    return _row_to_routing_case(row)


def _compute_routing_summary(cases: list[dict[str, Any]]) -> dict[str, Any]:
    by_status: dict[str, int] = {s: 0 for s in sorted(VALID_ROUTING_STATUSES)}
    by_workflow: dict[str, int] = {w: 0 for w in sorted(VALID_ROUTING_WORKFLOWS)}
    question_types: dict[str, int] = {"choice": 0, "score": 0, "noul": 0}
    authorized_question_types: dict[str, int] = {"choice": 0, "score": 0, "noul": 0}
    groups: set[str] = set()
    authorized_groups: set[str] = set()
    authorized_count = 0
    high_disagreement_count = 0
    aligned_count = 0
    noise_prune_pending_count = 0
    weak_generator_count = 0

    for item in cases:
        status = item["status"]
        workflow = item["workflow"]
        by_status[status] = by_status.get(status, 0) + 1
        by_workflow[workflow] = by_workflow.get(workflow, 0) + 1
        groups.add(item["group_id"])
        is_authorized = status == "approved" and bool(item["training_authorized"])
        if is_authorized:
            authorized_count += 1
            authorized_groups.add(item["group_id"])
        if float(item["disagreement_score"]) >= 0.15:
            high_disagreement_count += 1
        else:
            aligned_count += 1
        if item.get("signal_kind") == "wheel_noise_prune" and status in ("draft", "needs_review"):
            noise_prune_pending_count += 1
        if item.get("generator_tier") == "weak":
            weak_generator_count += 1
        for q in (item.get("questions") or {}).values():
            qtype = q.get("type")
            if qtype in question_types:
                question_types[qtype] += 1
                if is_authorized:
                    authorized_question_types[qtype] += 1

    return {
        "total": len(cases),
        "group_count": len(groups),
        "authorized_count": authorized_count,
        "authorized_group_count": len(authorized_groups),
        "high_disagreement_count": high_disagreement_count,
        "aligned_count": aligned_count,
        "noise_prune_pending_count": noise_prune_pending_count,
        "weak_generator_count": weak_generator_count,
        "by_status": by_status,
        "by_workflow": by_workflow,
        "question_types": question_types,
        "authorized_question_types": authorized_question_types,
    }


def list_routing_cases(
    db: Any,
    *,
    owner_id: str = DEFAULT_OWNER_ID,
    diary_id: str | None = None,
    status: str | None = None,
    workflow: str | None = None,
    limit: int = 200,
    summary_only: bool = False,
) -> dict[str, Any]:
    """按纠偏价值分降序查询待审/已审路由与图谱方案样本，并附带题型覆盖度统计（支持 summary_only 标量快路径）。"""
    clauses = ["r.owner_id = ?"]
    params: list[Any] = [owner_id]
    if diary_id is not None and diary_id.strip():
        clauses.append("r.diary_id = ?")
        params.append(diary_id.strip())
    if status is not None and status.strip():
        clean_status = status.strip()
        if clean_status not in VALID_ROUTING_STATUSES:
            raise RoutingCaseError(f"不支持的状态筛选：{clean_status!r}")
        clauses.append("r.status = ?")
        params.append(clean_status)
    if workflow is not None and workflow.strip():
        clean_workflow = workflow.strip()
        if clean_workflow not in VALID_ROUTING_WORKFLOWS:
            raise RoutingCaseError(f"不支持的 workflow 筛选：{clean_workflow!r}")
        clauses.append("r.workflow = ?")
        params.append(clean_workflow)

    where_sql = " AND ".join(clauses)
    bounded_limit = max(1, min(1000, int(limit)))
    snap_ctx = db.read_snapshot() if hasattr(db, "read_snapshot") else db._lock
    if summary_only:
        with snap_ctx:
            rows = db._conn.execute(
                f"""
                SELECT r.group_id,
                       r.workflow,
                       r.signal_kind,
                       r.status,
                       r.training_authorized,
                       r.disagreement_score,
                       r.generator_model,
                       r.questions_json
                FROM thinking_routing_cases r
                WHERE {where_sql}
                ORDER BY r.disagreement_score DESC, r.updated_at DESC, r.case_id ASC
                LIMIT ?
                """,
                (*params, bounded_limit),
            ).fetchall()
        light_items: list[dict[str, Any]] = []
        for r in rows:
            try:
                qs = json.loads(r["questions_json"] or "{}")
                if not isinstance(qs, dict):
                    qs = {}
            except (TypeError, ValueError):
                qs = {}
            light_items.append(
                {
                    "group_id": str(r["group_id"]),
                    "workflow": str(r["workflow"]),
                    "signal_kind": str(r["signal_kind"]),
                    "status": str(r["status"]),
                    "training_authorized": bool(r["training_authorized"]),
                    "disagreement_score": float(r["disagreement_score"]),
                    "generator_tier": classify_generator_tier(r["generator_model"]),
                    "questions": qs,
                }
            )
        return {
            "cases": [],
            "summary": _compute_routing_summary(light_items),
        }

    with snap_ctx:
        rows = db._conn.execute(
            f"""
            {_ROUTING_CASE_JOINED_SELECT}
            WHERE {where_sql}
            ORDER BY r.disagreement_score DESC, r.updated_at DESC, r.case_id ASC
            LIMIT ?
            """,
            (*params, bounded_limit),
        ).fetchall()
    cases = [_row_to_routing_case(r) for r in rows]
    return {
        "cases": cases,
        "summary": _compute_routing_summary(cases),
    }


def get_routing_case(
    db: Any,
    case_id: str,
    *,
    owner_id: str = DEFAULT_OWNER_ID,
) -> dict[str, Any] | None:
    snap_ctx = db.read_snapshot() if hasattr(db, "read_snapshot") else db._lock
    with snap_ctx:
        row = db._conn.execute(
            f"{_ROUTING_CASE_JOINED_SELECT} WHERE r.case_id = ? AND r.owner_id = ?",
            (case_id, owner_id),
        ).fetchone()
    return _row_to_routing_case(row) if row is not None else None


def update_routing_case(
    db: Any,
    case_id: str,
    *,
    owner_id: str = DEFAULT_OWNER_ID,
    expected_case_version: int,
    selected_option_id: str | None = None,
    confidence_tier: PreferenceTier | None = None,
    primary_prob: float | None = None,
    archived_option_ids: list[str] | None = None,
    selected_relation: str | None = None,
    gold: dict[str, Any] | None = None,
    action: Literal["approve", "reject", "revoke"] | None = None,
    training_authorized: bool | None = None,
    prune_resolution: PruneResolution | None = None,
) -> dict[str, Any]:
    """本人微调软倾向滑块、修正旁路关系标签、删废卡二选一或单条审核与训练授权（乐观锁校验）。"""
    if type(expected_case_version) is not int or expected_case_version < 1:
        raise RoutingCaseError("expected_case_version 必须是 >= 1 的整数")
    if prune_resolution is not None and prune_resolution not in ("confirm_no_card", "bad_model_output"):
        raise RoutingCaseError(f"不支持的删废卡裁决选项：{prune_resolution!r}")

    now = now_iso()
    with db.transaction():
        row = db._conn.execute(
            "SELECT * FROM thinking_routing_cases WHERE case_id = ? AND owner_id = ?",
            (case_id, owner_id),
        ).fetchone()
        if row is None:
            raise RoutingCaseNotFound(f"路由案例 {case_id} 不存在")
        if int(row["case_version"]) != expected_case_version:
            raise RoutingCaseConflict("case_version_conflict", "此案例已更新，请刷新后再试")

        current_status = str(row["status"])
        diary_id = str(row["diary_id"])
        workflow = str(row["workflow"])
        signal_kind = str(row["signal_kind"])
        state_obj = json.loads(row["state_json"])
        questions = json.loads(row["questions_json"])
        current_gold = json.loads(row["gold_json"])
        gate_pred = json.loads(row["gate_prediction_json"]) if row["gate_prediction_json"] else None
        raw_meta = row["context_meta_json"] if "context_meta_json" in row.keys() else "{}"
        context_meta: dict[str, Any] = json.loads(raw_meta or "{}") if isinstance(raw_meta, str) else {}
        if not isinstance(context_meta, dict):
            context_meta = {}
        new_gold = json.loads(json.dumps(current_gold, ensure_ascii=False))
        gold_changed = False

        if prune_resolution is not None:
            if signal_kind != "wheel_noise_prune":
                raise RoutingCaseError("仅 wheel_noise_prune 删废卡样本支持 prune_resolution 二选一裁决")
            if prune_resolution == "bad_model_output":
                if action == "approve" or training_authorized is True:
                    raise RoutingCaseError("标为「只是模型写差了」的删废卡样本不可同时批准或开启训练授权")
                action = "reject"
                training_authorized = False
                context_meta["prune_resolution"] = "bad_model_output"
                context_meta["retract_reason"] = "bad_model_output"
            elif prune_resolution == "confirm_no_card":
                context_meta["prune_resolution"] = "confirm_no_card"
                context_meta.pop("retract_reason", None)
                if action is None:
                    action = "approve"

        # 1) 通道 A：通过滑块/主选重算软倾向概率
        if selected_option_id is not None or confidence_tier is not None or primary_prob is not None:
            if workflow != "graph_choice":
                raise RoutingCaseError("仅 graph_choice 案例支持调整方案倾向滑块")
            archived_set = {str(oid).strip() for oid in (archived_option_ids or []) if str(oid).strip()}
            state_options = [
                {**opt, "archived": str(opt.get("option_id")) in archived_set}
                for opt in (state_obj.get("options") or [])
                if isinstance(opt, dict)
            ]
            chosen = selected_option_id or str(current_gold[GRAPH_CHOICE_QUESTION_ID]["answer"])
            tier: PreferenceTier = confidence_tier or "clear"
            probs = compute_ibis_soft_probabilities(
                state_options,
                chosen,
                confidence_tier=tier,
                primary_prob=primary_prob,
            )
            new_gold = {
                GRAPH_CHOICE_QUESTION_ID: {
                    "answer": chosen,
                    "probabilities": probs,
                }
            }
            gold_changed = True

        # 2) 通道 B：修正 sidecar_rag 的 tag 关系分类（手动改选纠偏权重 0.92）
        if selected_relation is not None:
            if workflow != "sidecar_rag" or "tag" not in questions:
                raise RoutingCaseError("仅含 tag 题的 sidecar_rag 案例支持修正关系分类")
            new_gold["tag"] = {
                "answer": selected_relation,
                "probabilities": _build_sidecar_tag_probabilities(selected_relation, overridden=True),
            }
            gold_changed = True

        # 3) 显式覆盖 gold（逐项严格校验）
        if gold is not None:
            new_gold = gold
            gold_changed = True

        validate_routing_question_and_gold(questions, new_gold, row_id=case_id)
        new_disagreement = compute_disagreement_score(questions, new_gold, gate_pred)

        # 4) 状态机与训练授权独立开关校验
        new_status = current_status
        new_authorized = bool(row["training_authorized"])

        if action == "approve":
            if current_status == "source_stale" or _diary_is_withdrawn(db, diary_id):
                raise RoutingCaseConflict("source_changed", "来源日记已撤回或正文失效，无法批准该案例")
            new_status = "approved"
            # 显式传入才变更训练授权；默认保持 False，防止静默入训
            new_authorized = bool(training_authorized) if training_authorized is not None else False
        elif action == "reject":
            new_status = "rejected"
            new_authorized = False
        elif action == "revoke":
            new_status = "revoked"
            new_authorized = False
        else:
            if gold_changed and current_status == "approved":
                # 修改了软标签而未同步重新批准：回退为待审并撤除训练授权，等待本人再次确认
                new_status = "needs_review"
                new_authorized = False
            if training_authorized is not None:
                if training_authorized:
                    if new_status != "approved":
                        raise RoutingCaseConflict("needs_approval", "必须先批准案例才可开启训练授权")
                    if _diary_is_withdrawn(db, diary_id):
                        raise RoutingCaseConflict("source_changed", "来源日记已撤回，无法开启训练授权")
                    new_authorized = True
                else:
                    new_authorized = False

        next_version = expected_case_version + 1
        db._conn.execute(
            """
            UPDATE thinking_routing_cases
            SET gold_json = ?,
                context_meta_json = ?,
                disagreement_score = ?,
                status = ?,
                training_authorized = ?,
                case_version = ?,
                updated_at = ?
            WHERE case_id = ?
            """,
            (
                json.dumps(new_gold, ensure_ascii=False, separators=(",", ":")),
                json.dumps(context_meta, ensure_ascii=False, separators=(",", ":")),
                new_disagreement,
                new_status,
                1 if new_authorized else 0,
                next_version,
                now,
                case_id,
            ),
        )
        audit_action = (
            f"prune_{prune_resolution}"
            if prune_resolution is not None
            else (action or ("authorize_training" if training_authorized is not None else "update_gold"))
        )
        db._conn.execute(
            """
            INSERT INTO review_events(target_type, target_id, action, before_ref, after_ref, actor, created_at)
            VALUES ('thinking_routing_case', ?, ?, ?, ?, 'user', ?)
            """,
            (case_id, audit_action, str(expected_case_version), str(next_version), now),
        )
        updated = db._conn.execute(
            f"{_ROUTING_CASE_JOINED_SELECT} WHERE r.case_id = ?",
            (case_id,),
        ).fetchone()
    assert updated is not None
    return _row_to_routing_case(updated)


BatchRoutingAction = Literal[
    "approve",
    "reject",
    "revoke",
    "authorize_training",
    "revoke_training",
]


def batch_review_routing_cases(
    db: Any,
    *,
    owner_id: str = DEFAULT_OWNER_ID,
    case_ids: list[str],
    action: BatchRoutingAction,
    training_authorized: bool = False,
    expected_versions: dict[str, int] | None = None,
    include_noise_prune: bool = False,
) -> dict[str, Any]:
    """一键批量审核与独立训练授权开关（批量预载 + executemany 单事务原子提交，消除 5N 逐行查询风暴）。

    防呆规则：
    - ``action == 'approve'`` 且 ``include_noise_prune is False`` 时，拒绝批量批准 ``wheel_noise_prune`` 删废卡样本；
    - ``action == 'authorize_training'`` 仅允许对已确认（``status == 'approved'``）且来源未撤回的样本批量开启训练授权；
    - ``action == 'revoke_training'`` 仅批量撤回训练授权，保留本人已确认（``status == 'approved'``）状态不丢失。
    """
    unique_ids = list(dict.fromkeys(cid.strip() for cid in case_ids if isinstance(cid, str) and cid.strip()))
    if not unique_ids:
        raise RoutingCaseError("case_ids 不能为空")
    if len(unique_ids) > 200:
        raise RoutingCaseError("单次批量审核最多支持 200 条案例")
    if action not in ("approve", "reject", "revoke", "authorize_training", "revoke_training"):
        raise RoutingCaseError(f"不支持的批量审核动作：{action!r}")

    now = now_iso()
    placeholders = ",".join("?" for _ in unique_ids)

    with db.transaction():
        preloaded_rows = db._conn.execute(
            f"""
            SELECT r.*,
                   COALESCE(d.withdrawn, 0) AS diary_withdrawn,
                   b.title AS board_title,
                   COALESCE(
                       d.diary_date,
                       CASE
                           WHEN b.board_id IS NULL
                            AND r.diary_id GLOB 'diary-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                           THEN substr(r.diary_id, 7)
                           ELSE NULL
                       END
                   ) AS matched_diary_date
            FROM thinking_routing_cases r
            LEFT JOIN thinking_boards b ON b.board_id = r.diary_id
            LEFT JOIN diaries d ON (
                d.id = r.diary_id
                OR (
                    r.diary_id GLOB 'diary-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                    AND d.diary_date = substr(r.diary_id, 7)
                )
            )
            WHERE r.owner_id = ? AND r.case_id IN ({placeholders})
            """,
            (owner_id, *unique_ids),
        ).fetchall()
        rows_by_id = {str(r["case_id"]): r for r in preloaded_rows}

        update_params: list[tuple[str, int, str, int, str, str]] = []
        audit_params: list[tuple[str, str, str, str, str]] = []
        effective_training = False

        for cid in unique_ids:
            row = rows_by_id.get(cid)
            if row is None:
                raise RoutingCaseNotFound(f"路由案例 {cid} 不存在")
            current_ver = int(row["case_version"])
            if expected_versions is not None and cid in expected_versions:
                if expected_versions[cid] != current_ver:
                    raise RoutingCaseConflict("case_version_conflict", f"案例 {cid} 版本已变更，请刷新后重试")

            diary_withdrawn = bool(int(row["diary_withdrawn"] or 0))
            current_status = str(row["status"])

            if action == "approve":
                if row["signal_kind"] == "wheel_noise_prune" and not include_noise_prune:
                    raise RoutingCaseConflict(
                        "noise_prune_requires_explicit_confirm",
                        "删废卡样本默认不参与一键批量批准，请在抽屉单独确认「确实不用出卡」或「只是模型写差了」",
                    )
                if current_status == "source_stale" or diary_withdrawn:
                    raise RoutingCaseConflict("source_changed", f"案例 {cid} 来源日记已失效或撤回，无法批准")
                row_target_status = "approved"
                row_auth = bool(training_authorized)
            elif action == "reject":
                row_target_status = "rejected"
                row_auth = False
            elif action == "revoke":
                row_target_status = "revoked"
                row_auth = False
            elif action == "authorize_training":
                if current_status != "approved":
                    raise RoutingCaseConflict("needs_approval", f"必须先批准案例 {cid} 才可开启训练授权")
                if diary_withdrawn:
                    raise RoutingCaseConflict("source_changed", f"案例 {cid} 来源日记已撤回，无法开启训练授权")
                row_target_status = "approved"
                row_auth = True
            else:  # revoke_training
                row_target_status = current_status
                row_auth = False

            effective_training = row_auth
            raw_meta = row["context_meta_json"] if "context_meta_json" in row.keys() else "{}"
            meta: dict[str, Any] = json.loads(raw_meta or "{}") if isinstance(raw_meta, str) else {}
            if not isinstance(meta, dict):
                meta = {}
            if row["signal_kind"] == "wheel_noise_prune" and action == "approve":
                meta["prune_resolution"] = "confirm_no_card"
                meta.pop("retract_reason", None)

            next_ver = current_ver + 1
            update_params.append(
                (
                    row_target_status,
                    1 if row_auth else 0,
                    json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                    next_ver,
                    now,
                    cid,
                )
            )
            audit_params.append((cid, f"batch_{action}", str(current_ver), str(next_ver), now))

        db._conn.executemany(
            """
            UPDATE thinking_routing_cases
            SET status = ?,
                training_authorized = ?,
                context_meta_json = ?,
                case_version = ?,
                updated_at = ?
            WHERE case_id = ?
            """,
            update_params,
        )
        db._conn.executemany(
            """
            INSERT INTO review_events(target_type, target_id, action, before_ref, after_ref, actor, created_at)
            VALUES ('thinking_routing_case', ?, ?, ?, ?, 'user', ?)
            """,
            audit_params,
        )
        refreshed_rows = db._conn.execute(
            f"{_ROUTING_CASE_JOINED_SELECT} WHERE r.owner_id = ? AND r.case_id IN ({placeholders})",
            (owner_id, *unique_ids),
        ).fetchall()
        refreshed_by_id = {str(r["case_id"]): r for r in refreshed_rows}
        updated_cases = [_row_to_routing_case(refreshed_by_id[cid]) for cid in unique_ids]

    return {
        "updated_count": len(updated_cases),
        "action": action,
        "training_authorized": effective_training,
        "cases": updated_cases,
        "summary": _compute_routing_summary(updated_cases),
    }


def _parse_iso_utc(raw: str) -> datetime:
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def retract_recent_noise_prune_cases(
    db: Any,
    *,
    diary_id: str,
    owner_id: str = DEFAULT_OWNER_ID,
    trigger_action: PruneRetractAction = "regenerate",
    quote: str | None = None,
    quote_hash: str | None = None,
    node_id: str | None = None,
    parent_node_id: str | None = None,
    issue_node_id: str | None = None,
    window_seconds: int = DEFAULT_PRUNE_RETRACT_WINDOW_SECONDS,
    match_diary_window: bool = False,
    now_override: str | None = None,
) -> dict[str, Any]:
    """删废卡 30s 交互自抵消：撤销刚暂存但用户紧接着修正/重生成的未审 ``wheel_noise_prune`` 草稿。

    仅作用于 ``status IN ('draft', 'needs_review')`` 且 ``training_authorized = 0``、
    距 ``updated_at`` 不超过 ``window_seconds`` 秒的记录；撤销后置为 ``revoked`` 并记录审计事件。
    """
    clean_diary_id = _clean_text(diary_id, max_len=128)
    if not clean_diary_id:
        raise RoutingCaseError("diary_id 不能为空")
    bounded_window = max(1, min(300, int(window_seconds)))
    now_str = now_override or now_iso()
    now_dt = _parse_iso_utc(now_str)

    clean_quote = _clean_text(quote, max_len=400) if quote else ""
    computed_qhash = (
        quote_hash.strip()
        if isinstance(quote_hash, str) and quote_hash.strip()
        else (hashlib.sha256(clean_quote.encode("utf-8")).hexdigest()[:16] if clean_quote else "")
    )
    target_ids = {
        v.strip()
        for v in (node_id, parent_node_id, issue_node_id)
        if isinstance(v, str) and v.strip()
    }
    has_explicit_selector = bool(clean_quote or computed_qhash or target_ids)

    retracted_cases: list[dict[str, Any]] = []
    with db.transaction():
        rows = db._conn.execute(
            """
            SELECT * FROM thinking_routing_cases
            WHERE owner_id = ?
              AND diary_id = ?
              AND signal_kind = 'wheel_noise_prune'
              AND status IN ('draft', 'needs_review')
              AND training_authorized = 0
            ORDER BY updated_at DESC, case_id ASC
            """,
            (owner_id, clean_diary_id),
        ).fetchall()

        for row in rows:
            try:
                updated_dt = _parse_iso_utc(str(row["updated_at"]))
            except ValueError:
                continue
            elapsed = (now_dt - updated_dt).total_seconds()
            if elapsed < -2.0 or elapsed > bounded_window:
                continue

            raw_meta = row["context_meta_json"] if "context_meta_json" in row.keys() else "{}"
            meta: dict[str, Any] = json.loads(raw_meta or "{}") if isinstance(raw_meta, str) else {}
            if not isinstance(meta, dict):
                meta = {}
            ev_list = json.loads(row["evidence_json"] or "[]")
            source_nodes = set(json.loads(row["source_node_ids_json"] or "[]"))

            matched = False
            if match_diary_window or (not has_explicit_selector and trigger_action == "regenerate"):
                matched = True
            else:
                row_qhash = str(meta.get("quote_hash") or "")
                if computed_qhash and row_qhash and computed_qhash == row_qhash:
                    matched = True
                if not matched and clean_quote and len(clean_quote) >= 4:
                    row_quotes = [
                        str(ev.get("quote") or "")
                        for ev in ev_list
                        if isinstance(ev, dict) and ev.get("quote")
                    ]
                    if meta.get("quote_preview"):
                        row_quotes.append(str(meta["quote_preview"]))
                    for rq in row_quotes:
                        clean_rq = _clean_text(rq, max_len=400)
                        if len(clean_rq) >= 4 and (clean_quote in clean_rq or clean_rq in clean_quote):
                            matched = True
                            break
                if not matched and target_ids:
                    row_topic_ids = set(source_nodes)
                    for mk in ("parent_node_id", "issue_node_id"):
                        mv = meta.get(mk)
                        if isinstance(mv, str) and mv.strip():
                            row_topic_ids.add(mv.strip())
                    if target_ids & row_topic_ids:
                        matched = True

            if not matched:
                continue

            meta["retract_reason"] = "auto_retracted_rewrite"
            meta["retracted_by_action"] = trigger_action
            meta["retracted_at"] = now_str
            cur_ver = int(row["case_version"])
            next_ver = cur_ver + 1
            cid = str(row["case_id"])
            db._conn.execute(
                """
                UPDATE thinking_routing_cases
                SET status = 'revoked',
                    training_authorized = 0,
                    context_meta_json = ?,
                    case_version = ?,
                    updated_at = ?
                WHERE case_id = ?
                """,
                (
                    json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                    next_ver,
                    now_str,
                    cid,
                ),
            )
            db._conn.execute(
                """
                INSERT INTO review_events(target_type, target_id, action, before_ref, after_ref, actor, created_at)
                VALUES ('thinking_routing_case', ?, 'auto_retract_prune', ?, ?, 'system', ?)
                """,
                (cid, str(cur_ver), str(next_ver), now_str),
            )
            refreshed = db._conn.execute(
                "SELECT * FROM thinking_routing_cases WHERE case_id = ?",
                (cid,),
            ).fetchone()
            assert refreshed is not None
            retracted_cases.append(_row_to_routing_case(refreshed))

    return {
        "retracted": len(retracted_cases) > 0,
        "retracted_count": len(retracted_cases),
        "retracted_case_ids": [c["case_id"] for c in retracted_cases],
        "cases": retracted_cases,
    }


# ———————————————————— 思考图谱接口内部伴随采集钩子 ————————————————————


def capture_sidecar_pin_from_checkpoint(
    db: Any,
    *,
    checkpoint: dict[str, Any],
    reference: dict[str, Any],
    node_id: str | None = None,
    predicted_relation: str | None = None,
    gate_prediction: dict[str, Any] | None = None,
    owner_id: str = DEFAULT_OWNER_ID,
) -> list[dict[str, Any]]:
    """供 ``POST /api/thinking/pin-reference`` 内部调用的伴随采样钩子（不阻断主引入链路）。"""
    diary_id = str(checkpoint.get("diary_id") or "").strip()
    ckpt_id = str(checkpoint.get("ckpt_id") or "").strip() or None
    body = str(checkpoint.get("diary_body_snapshot") or "")
    graph = checkpoint.get("graph") if isinstance(checkpoint.get("graph"), dict) else {}
    nodes = graph.get("nodes") if isinstance(graph.get("nodes"), list) else []

    resolved_node_id = _clean_text(node_id or checkpoint.get("focus_node_id"), max_len=64)
    target_node: dict[str, Any] | None = None
    if resolved_node_id:
        target_node = next((n for n in nodes if isinstance(n, dict) and n.get("id") == resolved_node_id), None)
    if target_node is None:
        # 回退取画布最后一个已确认个人节点
        for n in reversed(nodes):
            if isinstance(n, dict) and is_personal_eligible_node(n):
                target_node = n
                resolved_node_id = str(n.get("id") or "canvas")
                break
    if target_node is not None and not is_personal_eligible_node(target_node):
        return []
    if not resolved_node_id:
        resolved_node_id = "canvas"
    if not body.strip():
        return []

    records = build_sidecar_pin_records(
        diary_id=diary_id,
        node_id=resolved_node_id,
        ref_id=str(reference.get("ref_id") or ""),
        ref_title=str(reference.get("title") or ""),
        ref_snippet=str(reference.get("snippet") or ""),
        relation=str(reference.get("relation") or "similar_case"),
        predicted_relation=predicted_relation,
        query=body,
        raw_body=body,
        target_node=target_node,
        graph=graph,
        ckpt_id=ckpt_id,
        gate_prediction=gate_prediction,
    )
    return [upsert_routing_case(db, rec, owner_id=owner_id) for rec in records]


def capture_rollback_option_weighing(
    db: Any,
    *,
    diary_id: str,
    active_checkpoint: dict[str, Any],
    archived_ckpt_ids: list[str],
    checkpoints: list[dict[str, Any]],
    archive_note: str | None = None,
    owner_id: str = DEFAULT_OWNER_ID,
) -> list[dict[str, Any]]:
    """供 ``POST /api/thinking/rollback`` 内部调用的检查点回退方案对比采样钩子（Spec §4.1 条件 2）。

    当填写了 ``archive_note`` 且被归档分支与当前活跃分支在同一父 ``issue`` 下存在不同已确认
    个人 ``option`` 节点时，自动生成一条 ``ibis_option_weighing`` 待审案例（被归档选项附加
    ``archived=True`` 惩罚；``archive_note`` 绝不写入决策前 ``state``）。
    """
    if not archive_note or not archive_note.strip() or not archived_ckpt_ids:
        return []
    active_graph = active_checkpoint.get("graph") if isinstance(active_checkpoint.get("graph"), dict) else {}
    active_nodes = [n for n in (active_graph.get("nodes") or []) if isinstance(n, dict) and is_personal_eligible_node(n)]
    if not active_nodes:
        return []

    archived_set = set(archived_ckpt_ids)
    archived_ckpts = [c for c in checkpoints if c.get("ckpt_id") in archived_set]
    if not archived_ckpts:
        return []
    latest_archived = archived_ckpts[-1]
    archived_graph = latest_archived.get("graph") if isinstance(latest_archived.get("graph"), dict) else {}
    archived_nodes = [n for n in (archived_graph.get("nodes") or []) if isinstance(n, dict) and is_personal_eligible_node(n)]
    if not archived_nodes:
        return []

    def _collect_issue_options(nodes: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        issues: dict[str, dict[str, Any]] = {}
        for n in nodes:
            if n.get("kind") == "issue" and n.get("id"):
                issues[str(n["id"])] = {"node": n, "options": {}, "facts": []}
        for n in nodes:
            pid = str(n.get("parent_id") or "")
            if pid not in issues:
                continue
            if n.get("kind") == "fact":
                lbl = _clean_text(n.get("label"), max_len=80)
                if lbl:
                    issues[pid]["facts"].append(lbl)
            elif n.get("kind") == "option" and n.get("id"):
                oid = str(n["id"])
                pros = [
                    _clean_text(c.get("label"), max_len=60)
                    for c in nodes
                    if c.get("parent_id") == oid and c.get("kind") == "pro" and _clean_text(c.get("label"), max_len=60)
                ]
                cons = [
                    _clean_text(c.get("label"), max_len=60)
                    for c in nodes
                    if c.get("parent_id") == oid and c.get("kind") == "con" and _clean_text(c.get("label"), max_len=60)
                ]
                issues[pid]["options"][oid] = {
                    "option_id": f"opt_{oid}" if not oid.startswith("opt_") else oid,
                    "node_id": oid,
                    "text": _clean_text(n.get("label"), max_len=120),
                    "pros_summary": pros[:2],
                    "cons_summary": cons[:2],
                    "pro_count": len(pros),
                    "con_count": len(cons),
                }
        return issues

    active_issues = _collect_issue_options(active_nodes)
    archived_issues = _collect_issue_options(archived_nodes)
    captured: list[dict[str, Any]] = []

    for issue_id, active_bucket in active_issues.items():
        archived_bucket = archived_issues.get(issue_id)
        if archived_bucket is None:
            continue
        active_opts = active_bucket["options"]
        archived_opts = archived_bucket["options"]
        # 需要活跃分支至少有 1 个 option，且被归档分支存在活跃分支中没有的不同 option（按文案去重）
        active_texts = {o["text"] for o in active_opts.values() if o["text"]}
        archived_only = [
            {**o, "archived": True}
            for o in archived_opts.values()
            if o["text"] and o["text"] not in active_texts
        ]
        active_list = [{**o, "archived": False} for o in active_opts.values() if o["text"]]
        if not active_list or not archived_only:
            continue
        combined: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for item in (*active_list, *archived_only):
            oid = item["option_id"]
            if oid in seen_ids:
                oid = f"{oid}_arch"
                item = {**item, "option_id": oid}
            seen_ids.add(oid)
            combined.append(item)
        if len(combined) < 2:
            continue
        goal = _clean_text(active_bucket["node"].get("label"), max_len=160)
        constraints = list(dict.fromkeys([*active_bucket["facts"], *archived_bucket["facts"]]))[:4]
        record = build_ibis_option_weighing_record(
            diary_id=diary_id,
            issue_node_id=issue_id,
            selected_option_id=active_list[0]["option_id"],
            options=combined,
            goal=goal,
            constraints=constraints,
            confidence_tier="decisive",
            ckpt_id=str(active_checkpoint.get("ckpt_id") or "") or None,
        )
        captured.append(upsert_routing_case(db, record, owner_id=owner_id))
    return captured


# ———————————————————— 双通道防泄漏合流导出（AgentJev） ————————————————————

_MERGED_SUMMARY_CACHE_LOCK = threading.Lock()
_MERGED_SUMMARY_CACHE_MAX = 32
_MERGED_SUMMARY_CACHE: OrderedDict[
    tuple[int, str, str],
    tuple[tuple[Any, ...], dict[str, Any]],
] = OrderedDict()

_ENCODED_AGENTJEV_CACHE_MAX = 4096
_ENCODED_AGENTJEV_CACHE: OrderedDict[
    tuple[Any, ...],
    tuple[dict[str, str], str, tuple[str, ...]],
] = OrderedDict()


def _get_cached_encoded_agentjev(key: tuple[Any, ...]) -> tuple[dict[str, str], str, tuple[str, ...]] | None:
    with _MERGED_SUMMARY_CACHE_LOCK:
        hit = _ENCODED_AGENTJEV_CACHE.get(key)
        if hit is not None:
            _ENCODED_AGENTJEV_CACHE.move_to_end(key)
        return hit


def _put_cached_encoded_agentjev(
    key: tuple[Any, ...],
    val: tuple[dict[str, str], str, tuple[str, ...]],
) -> None:
    with _MERGED_SUMMARY_CACHE_LOCK:
        _ENCODED_AGENTJEV_CACHE[key] = val
        _ENCODED_AGENTJEV_CACHE.move_to_end(key)
        while len(_ENCODED_AGENTJEV_CACHE) > _ENCODED_AGENTJEV_CACHE_MAX:
            _ENCODED_AGENTJEV_CACHE.popitem(last=False)


def _resolve_judgment_group_id_preloaded(
    run_diary_by_id: dict[str, str],
    row: dict[str, Any],
    case: dict[str, Any],
) -> tuple[str, str | None]:
    """基于批量预载的 ``run_id -> diary_id`` 映射解析原生 JudgmentCase 对应的 ``diary-{diary_id}`` 来源组。"""
    lineage = str(case.get("lineage_group_id") or "")
    run_id = str(row.get("run_id") or "").strip()
    diary_id: str | None = run_diary_by_id.get(run_id) if run_id else None
    if diary_id is None and lineage.startswith("diary-"):
        diary_id = lineage[len("diary-") :]
    if diary_id:
        return f"diary-{diary_id}", diary_id
    return lineage or f"case:{case['case_id']}", None


def _validate_judgment_label_preloaded(case: JudgmentCase, answer_row: Any | None) -> None:
    """与冻结层 ``server.judgments.review.validate_label`` 逐项同构的内存标签校验（消除逐案例单条 SELECT）。"""
    if not case.label:
        return
    row = answer_row
    if (
        not row
        or row["owner_id"] != case.owner_id
        or row["case_id"] != case.case_id
        or row["expected_case_version"] >= case.case_version
    ):
        raise SchemaError("本人回答来源不符")
    answer = AnswerRequest.model_validate_json(row["payload_json"]).answer
    if (
        answer.action != "select"
        or answer.expected_case_version != row["expected_case_version"]
        or (
            answer.question_id,
            answer.question_version,
            answer.options_version,
            answer.option_id,
        )
        != (
            case.question.question_id,
            case.question.question_version,
            case.question.options_version,
            case.label.option_id,
        )
    ):
        raise SchemaError("本人回答版本或选项不符")
    if case.label.label_version != row["expected_case_version"] + 1:
        raise SchemaError("标签版本与回答不符")
    if case.label.label_observed_at.isoformat() != datetime.fromisoformat(row["created_at"]).isoformat():
        raise SchemaError("本人回答时间不符")
    refs = case.field_evidence.get("label", [])
    if len(refs) != 1:
        raise SchemaError("标签缺少回答证据")
    ref = refs[0]
    if (
        getattr(ref, "answer_id", None),
        getattr(ref, "answer_version", None),
        getattr(ref, "question_id", None),
        getattr(ref, "question_version", None),
        ref.quote,
        ref.content_hash,
    ) != (
        row["id"],
        1,
        answer.question_id,
        answer.question_version,
        answer.option_id,
        hashlib.sha256(answer.option_id.encode()).hexdigest(),
    ):
        raise SchemaError("标签回答证据不符")


def _query_merged_export_watermark(conn: Any, owner_id: str) -> tuple[Any, ...]:
    """单条标量查询采集影响双通道合流导出的 4 张表版本指纹（~0.08ms，零大载荷反序列化）。"""
    row = conn.execute(
        """
        SELECT
            (SELECT COUNT(*) FROM thinking_routing_cases WHERE owner_id = ?) AS rc_cnt,
            (SELECT COALESCE(MAX(rowid), 0) FROM thinking_routing_cases WHERE owner_id = ?) AS rc_max_rid,
            (SELECT COALESCE(SUM(case_version), 0) FROM thinking_routing_cases WHERE owner_id = ?) AS rc_sum_ver,
            (SELECT COALESCE(SUM(training_authorized), 0) FROM thinking_routing_cases WHERE owner_id = ?) AS rc_sum_auth,
            (SELECT COALESCE(MAX(updated_at), '') FROM thinking_routing_cases WHERE owner_id = ?) AS rc_max_ts,
            (SELECT COUNT(*) FROM judgment_case_versions WHERE owner_id = ?) AS jc_cnt,
            (SELECT COALESCE(MAX(rowid), 0) FROM judgment_case_versions WHERE owner_id = ?) AS jc_max_rid,
            (SELECT COALESCE(SUM(case_version), 0) FROM judgment_case_versions WHERE owner_id = ?) AS jc_sum_ver,
            (SELECT COALESCE(SUM(CASE WHEN source_state = 'current' THEN 1 ELSE 0 END), 0) FROM judgment_case_versions WHERE owner_id = ?) AS jc_cur,
            (SELECT COUNT(*) FROM judgment_answers WHERE owner_id = ?) AS ja_cnt,
            (SELECT COALESCE(MAX(rowid), 0) FROM judgment_answers WHERE owner_id = ?) AS ja_max_rid,
            (SELECT COUNT(*) FROM diaries) AS d_cnt,
            (SELECT COALESCE(MAX(rowid), 0) FROM diaries) AS d_max_rid,
            (SELECT COALESCE(SUM(COALESCE(withdrawn, 0)), 0) FROM diaries) AS d_sum_wd,
            (SELECT COALESCE(MAX(updated_at), '') FROM diaries) AS d_max_ts
        """,
        (owner_id,) * 11,
    ).fetchone()
    return tuple(row) if row is not None else ()


def summarize_authorized_merged_cases(
    db: Any,
    *,
    owner_id: str = DEFAULT_OWNER_ID,
) -> dict[str, Any]:
    """供 0.6B 认知网关进化舱高频状态探测使用的标量水位缓存摘要快路径。"""
    cache_key = (id(db), str(getattr(db, "path", "") or ""), owner_id)
    snap_ctx = db.read_snapshot() if hasattr(db, "read_snapshot") else db._lock
    with snap_ctx:
        watermark = _query_merged_export_watermark(db._conn, owner_id)
    with _MERGED_SUMMARY_CACHE_LOCK:
        cached = _MERGED_SUMMARY_CACHE.get(cache_key)
        if cached is not None and cached[0] == watermark:
            _MERGED_SUMMARY_CACHE.move_to_end(cache_key)
            return json.loads(json.dumps(cached[1]))

    merged = export_merged_agentjev_cases(
        db,
        owner_id=owner_id,
        include_judgments=True,
        include_routing=True,
    )
    manifest = merged["manifest"]
    qtypes = dict(manifest.get("question_types") or {"choice": 0, "score": 0, "noul": 0})
    summary = {
        "total_cases": int(merged["case_count"]),
        "total_questions": int(merged["question_count"]),
        "group_count": int(merged["group_count"]),
        "small_sample_mode": bool(manifest.get("small_sample_mode", True)),
        "sources": dict(manifest.get("sources") or {"judgment_cases": 0, "routing_cases": 0}),
        "workflows": dict(manifest.get("workflows") or {}),
        "question_types": {
            "choice": int(qtypes.get("choice", 0)),
            "score": int(qtypes.get("score", 0)),
            "boolean": int(qtypes.get("noul", 0)),
        },
    }
    with _MERGED_SUMMARY_CACHE_LOCK:
        _MERGED_SUMMARY_CACHE[cache_key] = (watermark, summary)
        _MERGED_SUMMARY_CACHE.move_to_end(cache_key)
        while len(_MERGED_SUMMARY_CACHE) > _MERGED_SUMMARY_CACHE_MAX:
            _MERGED_SUMMARY_CACHE.popitem(last=False)
    return json.loads(json.dumps(summary))


def export_merged_agentjev_cases(
    db: Any,
    *,
    owner_id: str = DEFAULT_OWNER_ID,
    include_judgments: bool = True,
    include_routing: bool = True,
    diary_ids: list[str] | None = None,
    workflows: list[str] | None = None,
) -> dict[str, Any]:
    """单次只读快照合流导出已授权原生 ``JudgmentCase`` 与 ``thinking_routing_cases``（批量预载消除 3J+4 逐行查询风暴）。

    不变量：
    - 同一篇日记的所有样本统一共享 ``group_id = f"diary-{diary_id}"``；
    - 跨不同 ``group_id`` 的完全相同规范化 ``state`` 自动去重，防止切分跨区泄漏；
    - 每条输出行均通过 ``to_agentjev_case`` 与 ``<= 2048`` UTF-8 字节上限校验；
    - 纯只读快照读取，零写锁竞争、不修改任何冻结表（``judgment_case_versions`` / ``dataset_exports`` / 同步表）。
    """
    diary_filter = {d.strip() for d in diary_ids if d and d.strip()} if diary_ids else None
    workflow_filter = {w.strip() for w in workflows if w and w.strip()} if workflows else None

    exported_cases: list[dict[str, str]] = []
    members: list[dict[str, Any]] = []
    exclusions: list[dict[str, Any]] = []
    seen_case_ids: set[str] = set()
    seen_state_owner: dict[str, str] = {}
    workflow_counts: dict[str, int] = {}
    question_type_counts: dict[str, int] = {"choice": 0, "score": 0, "noul": 0}
    source_counts = {"judgment_cases": 0, "routing_cases": 0}
    total_questions = 0

    snap_ctx = db.read_snapshot() if hasattr(db, "read_snapshot") else db._lock
    with snap_ctx:
        # 1) 通道 0：原生 JudgmentCase（批量预载 processing_runs / diaries / judgment_answers，零改动冻结契约）
        if include_judgments and (workflow_filter is None or "personal_choice" in workflow_filter):
            j_rows = list(latest_judgment_rows(db, owner_id))
            parsed_j_cases: list[tuple[dict[str, Any], dict[str, Any]]] = [
                (row, json.loads(row["payload_json"])) for row in j_rows
            ]

            run_ids = sorted(
                {str(row.get("run_id") or "").strip() for row, _ in parsed_j_cases if row.get("run_id")}
            )
            run_diary_by_id: dict[str, str] = {}
            for offset in range(0, len(run_ids), 400):
                batch = run_ids[offset : offset + 400]
                ph = ",".join("?" for _ in batch)
                for rrow in db._conn.execute(
                    f"""
                    SELECT p.id AS run_id, r.diary_id
                    FROM processing_runs p
                    JOIN diary_revisions r ON r.id = p.revision_id
                    WHERE p.id IN ({ph})
                    """,
                    batch,
                ).fetchall():
                    if rrow["diary_id"]:
                        run_diary_by_id[str(rrow["run_id"])] = str(rrow["diary_id"])

            candidate_diary_ids: set[str] = set()
            candidate_answer_ids: set[str] = set()
            resolved_groups: list[tuple[dict[str, Any], dict[str, Any], str, str | None]] = []
            for row, case_dict in parsed_j_cases:
                group_id, resolved_diary_id = _resolve_judgment_group_id_preloaded(
                    run_diary_by_id,
                    row,
                    case_dict,
                )
                resolved_groups.append((row, case_dict, group_id, resolved_diary_id))
                if resolved_diary_id:
                    candidate_diary_ids.add(resolved_diary_id)
                label_obj = case_dict.get("label")
                if isinstance(label_obj, dict) and label_obj.get("answer_id"):
                    candidate_answer_ids.add(str(label_obj["answer_id"]))

            withdrawn_diary_ids: set[str] = set()
            sorted_diary_ids = sorted(candidate_diary_ids)
            for offset in range(0, len(sorted_diary_ids), 400):
                batch = sorted_diary_ids[offset : offset + 400]
                ph = ",".join("?" for _ in batch)
                for drow in db._conn.execute(
                    f"SELECT id FROM diaries WHERE id IN ({ph}) AND COALESCE(withdrawn, 0) != 0",
                    batch,
                ).fetchall():
                    withdrawn_diary_ids.add(str(drow["id"]))

            answers_by_id: dict[str, Any] = {}
            sorted_answer_ids = sorted(candidate_answer_ids)
            for offset in range(0, len(sorted_answer_ids), 400):
                batch = sorted_answer_ids[offset : offset + 400]
                ph = ",".join("?" for _ in batch)
                for arow in db._conn.execute(
                    f"SELECT * FROM judgment_answers WHERE id IN ({ph})",
                    batch,
                ).fetchall():
                    answers_by_id[str(arow["id"])] = arow

            for row, case_dict, group_id, resolved_diary_id in resolved_groups:
                case_id = str(case_dict["case_id"])
                if diary_filter is not None and resolved_diary_id not in diary_filter:
                    continue

                blocked = list(judgment_blocking_reasons(row))
                if resolved_diary_id and resolved_diary_id in withdrawn_diary_ids:
                    blocked.append("source_withdrawn")

                if blocked:
                    exclusions.append({"case_id": case_id, "source": "judgment_case", "reasons": blocked})
                    continue

                ans_id_raw = (
                    str(case_dict["label"]["answer_id"])
                    if isinstance(case_dict.get("label"), dict) and case_dict["label"].get("answer_id")
                    else ""
                )
                ans_row = answers_by_id.get(ans_id_raw)
                j_cache_key: tuple[Any, ...] | None = (
                    (
                        "j",
                        str(row["payload_json"]),
                        str(ans_row["id"]),
                        str(ans_row["payload_json"]),
                        str(ans_row["created_at"]),
                        int(ans_row["expected_case_version"]),
                        str(ans_row["owner_id"]),
                        str(ans_row["case_id"]),
                        group_id,
                    )
                    if ans_row is not None
                    else None
                )
                cached_j = _get_cached_encoded_agentjev(j_cache_key) if j_cache_key is not None else None
                if cached_j is not None:
                    agentjev_row, s_hash, qtypes_tuple = cached_j
                else:
                    model_input: dict[str, Any] | None = None
                    encoded_row: dict[str, Any] | None = None
                    try:
                        validated = JudgmentCase.model_validate(case_dict)
                        _validate_judgment_label_preloaded(validated, ans_row)
                        model_input, encoded_row = encode_judgment_case(case_dict)
                        if not judgment_input_fits(model_input):
                            blocked.append("training_input_too_long")
                    except SchemaError:
                        blocked.append("invalid_label_or_schema")

                    if blocked or encoded_row is None:
                        exclusions.append({"case_id": case_id, "source": "judgment_case", "reasons": blocked})
                        continue

                    state_obj = json.loads(encoded_row["state"])
                    questions_obj = json.loads(encoded_row["questions"])
                    raw_gold = json.loads(encoded_row["gold"])
                    q_id = case_dict["question"]["question_id"]
                    gold_obj = {
                        q_id: {
                            "answer": case_dict["label"]["option_id"],
                            "probabilities": {
                                k: float(v) for k, v in raw_gold[q_id]["probabilities"].items()
                            },
                        }
                    }
                    s_hash = _state_hash(state_obj)
                    agentjev_row = to_agentjev_case(
                        {
                            "id": case_id,
                            "group_id": group_id,
                            "workflow": "personal_choice",
                            "state": state_obj,
                            "questions": questions_obj,
                            "gold": gold_obj,
                        }
                    )
                    qtypes_tuple = tuple(str(q.get("type") or "") for q in questions_obj.values())
                    if j_cache_key is not None:
                        _put_cached_encoded_agentjev(j_cache_key, (agentjev_row, s_hash, qtypes_tuple))

                prior_group = seen_state_owner.get(s_hash)
                if prior_group is not None and prior_group != group_id:
                    exclusions.append(
                        {
                            "case_id": case_id,
                            "source": "judgment_case",
                            "reasons": ["duplicate_state_across_groups"],
                        }
                    )
                    continue

                seen_case_ids.add(case_id)
                seen_state_owner.setdefault(s_hash, group_id)
                exported_cases.append(agentjev_row)
                source_counts["judgment_cases"] += 1
                workflow_counts["personal_choice"] = workflow_counts.get("personal_choice", 0) + 1
                for qtype in qtypes_tuple:
                    if qtype in question_type_counts:
                        question_type_counts[qtype] += 1
                    total_questions += 1
                members.append(
                    {
                        "case_id": case_id,
                        "source": "judgment_case",
                        "workflow": "personal_choice",
                        "signal_kind": "judgment_case",
                        "group_id": group_id,
                        "case_version": int(case_dict["case_version"]),
                    }
                )

        # 2) 通道 A & B：thinking_routing_cases
        if include_routing:
            rows = db._conn.execute(
                """
                SELECT r.*, COALESCE(d.withdrawn, 0) AS diary_withdrawn
                FROM thinking_routing_cases r
                LEFT JOIN diaries d ON d.id = r.diary_id
                WHERE r.owner_id = ?
                ORDER BY r.created_at ASC, r.case_id ASC
                """,
                (owner_id,),
            ).fetchall()
            for r in rows:
                case_id = str(r["case_id"])
                diary_id = str(r["diary_id"])
                workflow = str(r["workflow"])
                if diary_filter is not None and diary_id not in diary_filter:
                    continue
                if workflow_filter is not None and workflow not in workflow_filter:
                    continue

                blocked: list[str] = []
                if r["status"] != "approved":
                    blocked.append(f"status_{r['status']}")
                if int(r["training_authorized"]) != 1:
                    blocked.append("training_not_authorized")
                if int(r["diary_withdrawn"]) != 0:
                    blocked.append("source_withdrawn")
                if case_id in seen_case_ids:
                    blocked.append("duplicate_case_id")

                group_id = f"diary-{diary_id}"
                if r["group_id"] != group_id:
                    blocked.append("group_id_mismatch")

                if blocked:
                    exclusions.append({"case_id": case_id, "source": "routing_case", "reasons": blocked})
                    continue

                r_cache_key = (
                    "r",
                    case_id,
                    group_id,
                    workflow,
                    str(r["state_json"]),
                    str(r["questions_json"]),
                    str(r["gold_json"]),
                )
                cached_r = _get_cached_encoded_agentjev(r_cache_key)
                if cached_r is not None:
                    agentjev_row, s_hash, qtypes_tuple = cached_r
                else:
                    state_obj = {}
                    questions_obj = {}
                    gold_obj = {}
                    try:
                        state_obj = json.loads(r["state_json"])
                        questions_obj = json.loads(r["questions_json"])
                        gold_obj = json.loads(r["gold_json"])
                        validate_routing_question_and_gold(questions_obj, gold_obj, row_id=case_id)
                        if not routing_case_input_fits(state_obj, questions_obj):
                            blocked.append("training_input_too_long")
                    except (ValueError, SchemaError):
                        blocked.append("invalid_routing_case")

                    if blocked:
                        exclusions.append({"case_id": case_id, "source": "routing_case", "reasons": blocked})
                        continue

                    s_hash = _state_hash(state_obj)
                    agentjev_row = to_agentjev_case(
                        {
                            "id": case_id,
                            "group_id": group_id,
                            "workflow": workflow,
                            "state": state_obj,
                            "questions": questions_obj,
                            "gold": gold_obj,
                        }
                    )
                    qtypes_tuple = tuple(str(q.get("type") or "") for q in questions_obj.values())
                    _put_cached_encoded_agentjev(r_cache_key, (agentjev_row, s_hash, qtypes_tuple))

                prior_group = seen_state_owner.get(s_hash)
                if prior_group is not None and prior_group != group_id:
                    exclusions.append(
                        {
                            "case_id": case_id,
                            "source": "routing_case",
                            "reasons": ["duplicate_state_across_groups"],
                        }
                    )
                    continue

                seen_case_ids.add(case_id)
                seen_state_owner.setdefault(s_hash, group_id)
                exported_cases.append(agentjev_row)
                source_counts["routing_cases"] += 1
                workflow_counts[workflow] = workflow_counts.get(workflow, 0) + 1
                for qtype in qtypes_tuple:
                    if qtype in question_type_counts:
                        question_type_counts[qtype] += 1
                    total_questions += 1
                members.append(
                    {
                        "case_id": case_id,
                        "source": "routing_case",
                        "workflow": workflow,
                        "signal_kind": str(r["signal_kind"]),
                        "group_id": group_id,
                        "case_version": int(r["case_version"]),
                    }
                )

    cases_jsonl = "".join(
        json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
        for row in exported_cases
    )
    groups = sorted({row["group_id"] for row in exported_cases if row.get("group_id")})
    manifest = {
        "format": "agentjev",
        "recipe_version": ROUTING_EXPORT_RECIPE,
        "owner_id": owner_id,
        "created_at": now_iso(),
        "cases_sha256": hashlib.sha256(cases_jsonl.encode("utf-8")).hexdigest(),
        "total_cases": len(exported_cases),
        "total_questions": total_questions,
        "group_count": len(groups),
        "groups": groups,
        "small_sample_mode": len(groups) < 10,
        "sources": source_counts,
        "workflows": workflow_counts,
        "question_types": question_type_counts,
        "members": members,
        "exclusions": exclusions,
    }
    return {
        "cases_jsonl": cases_jsonl,
        "cases": exported_cases,
        "manifest": manifest,
        "case_count": len(exported_cases),
        "question_count": total_questions,
        "group_count": len(groups),
    }


def build_merged_export_zip(export_result: dict[str, Any]) -> bytes:
    """将合流导出结果打包为确定性 ZIP（含 ``agentjev_cases.jsonl`` 与 ``manifest.json``）。"""
    output = io.BytesIO()
    manifest_text = json.dumps(export_result["manifest"], ensure_ascii=False, indent=2) + "\n"
    files = {
        "agentjev_cases.jsonl": str(export_result["cases_jsonl"]),
        "manifest.json": manifest_text,
    }
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in files.items():
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, text.encode("utf-8"))
    return output.getvalue()
