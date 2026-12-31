"""Pensieve 0.6B 认知决策网关离线防遗忘微调、温度校准与 :30001 热重载工具（Spec S3 / 科目 1C）。

全链路流程：
1. 读取合流导出的个人 `agentjev_cases.jsonl` 与免联网通用锚定基线集 `data/seed/gateway_anchor_cases.jsonl`；
2. 按 `group_id` 同源防泄漏切分为 `train / dev / calibration / test`（独立组 < 10 时自动启用 `small_sample_mode` 保底），
   并强制断言零跨区 `case_id / group_id / state_hash` 泄漏；
3. 按 `3:1` 稳态权重混入通用锚定集，采用软交叉熵（Soft Cross-Entropy）微调：
   - `--backend torch`：基于 PyTorch + Transformers + 零外部 `peft` 依赖内置 fp32 `LoRALinear` + 逐条梯度累积，
     完成后原地 `merge_and_unload` 并将温度校准系数 1/T* 解绑烘焙进 `lm_head.weight`（确保 T=1.0 推理即校准分布），
     导出标准 HF `.safetensors` 目录；
   - `--backend toy`：纯 Python 标准库可微多题型对数线性门控模型（同步将 1/T* 烘焙进权重），用于无 GPU/无 PyTorch 环境的 CPU/Mock 全链路闭环测试；
4. 在 `calibration` 分区执行一维温度校准 T* ∈ [0.5, 2.5]，并用烘焙后的真实部署权重在 T=1.0 下执行双门禁验收：
   - 质量门禁：`personal_dev_soft_ce` 下降 且 `anchor_dev_soft_ce` 劣化 <= +0.03 nats；
   - 协议门禁：热重载 `POST :30001/update_weights_from_disk` 后预热并发送 `yes_no / choice / score` 标准探针，
     验证 HTTP 200、延迟达标、分布合法；任一失败则自动原子回退至基线权重；
5. 输出微调前后 Top-5 历史纠偏样本的 `:30001/v1/decisions` Before / After 路由翻转对比报告。
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import importlib.util
import json
import math
import os
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.agent_runtime import is_offline_mode
from server.thinking_graph import (
    GATE_QUESTION_SPECS,
    SIDECAR_REL_NO_DESC,
    SIDECAR_REL_YES_DESC,
    _should_trust_env,
)

DEFAULT_ANCHOR_PATH = ROOT / "data" / "seed" / "gateway_anchor_cases.jsonl"
DEFAULT_RUNS_ROOT = ROOT / "data" / "models" / "personal-gateway"
MAX_PATH_UTF8_BYTES = 2048

_EN_TOK_RE = re.compile(r"[a-z0-9_]{2,}")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_ABS_PATH_RE = re.compile(r"(?:[A-Za-z]:\\[^\s\"'<>|]+|(?<![:\w])/(?:Users|home|mnt|var|tmp|private|opt|etc|root|Volumes|data)/[^\s\"'<>|,]*)")


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sanitize_error_text(text: str | None) -> str:
    """剥离错误文本中可能携带的本机绝对路径，避免通过 API 响应泄漏宿主目录结构。"""
    if not text:
        return ""
    return _ABS_PATH_RE.sub("<local-path>", str(text))[:400]


def is_valid_hf_weight_dir(path: str | Path | None) -> bool:
    """校验目录是否为 SGLang 可直接热加载的完整 HF 权重目录（含 config.json 与 safetensors）。"""
    if not path:
        return False
    p = Path(path)
    if not p.is_dir():
        return False
    if not (p / "config.json").is_file():
        return False
    return any(p.glob("*.safetensors"))


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _state_hash(state_obj: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(state_obj).encode("utf-8")).hexdigest()


def _softmax(logits: list[float], temperature: float = 1.0) -> list[float]:
    t = max(1e-4, float(temperature))
    scaled = [float(v) / t for v in logits]
    m = max(scaled)
    exps = [math.exp(v - m) for v in scaled]
    s = sum(exps) or 1.0
    return [v / s for v in exps]


def _soft_cross_entropy(logits: list[float], target: list[float], temperature: float = 1.0) -> float:
    probs = _softmax(logits, temperature=temperature)
    loss = 0.0
    for p, q in zip(target, probs):
        if p > 0.0:
            loss -= p * math.log(max(q, 1e-12))
    return loss


def _mean_soft_ce(
    logits_list: list[list[float]],
    targets: list[list[float]],
    temperature: float = 1.0,
) -> float:
    if not logits_list:
        return 0.0
    total = sum(_soft_cross_entropy(lg, tg, temperature=temperature) for lg, tg in zip(logits_list, targets))
    return total / len(logits_list)


def fit_temperature_1d(
    logits_list: list[list[float]],
    targets: list[list[float]],
    *,
    t_min: float = 0.5,
    t_max: float = 2.5,
    iterations: int = 48,
) -> tuple[float, float, float]:
    """在 calibration 分区上执行确定性一维黄金分割搜索，拟合最优温度系数 T* ∈ [0.5, 2.5]。"""
    if not logits_list:
        return 1.0, 0.0, 0.0
    before = _mean_soft_ce(logits_list, targets, temperature=1.0)
    a, b = float(t_min), float(t_max)
    phi = (math.sqrt(5.0) - 1.0) / 2.0
    c = b - phi * (b - a)
    d = a + phi * (b - a)
    fc = _mean_soft_ce(logits_list, targets, temperature=c)
    fd = _mean_soft_ce(logits_list, targets, temperature=d)
    for _ in range(iterations):
        if fc < fd:
            b, d, fd = d, c, fc
            c = b - phi * (b - a)
            fc = _mean_soft_ce(logits_list, targets, temperature=c)
        else:
            a, c, fc = c, d, fd
            d = a + phi * (b - a)
            fd = _mean_soft_ce(logits_list, targets, temperature=d)
    best_t = (a + b) / 2.0
    candidates = [1.0, t_min, t_max, best_t]
    best_t = min(candidates, key=lambda t: _mean_soft_ce(logits_list, targets, temperature=t))
    after = _mean_soft_ce(logits_list, targets, temperature=best_t)
    return round(best_t, 4), round(before, 6), round(after, 6)


# ======================================================================
# 1. AgentJev 数据加载、校验与同源防泄漏切分
# ======================================================================


@dataclass(frozen=True)
class PreparedItem:
    item_id: str
    case_id: str
    group_id: str
    workflow: str
    state: dict[str, Any]
    state_text: str
    question_id: str
    question_type: str  # "boolean" | "score" | "choice"
    instructions: str
    keys: tuple[str, ...]
    option_texts: tuple[str, ...]
    target: tuple[float, ...]
    raw_criteria: Any


def load_jsonl_cases(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise FileNotFoundError(f"案例文件不存在：{path.name}")
    rows: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        rows.append(json.loads(line))
    return rows


def expand_case_to_items(row: dict[str, Any]) -> list[PreparedItem]:
    """将单条 AgentJev 案例行展开为标准问题训练项（与 prepare_pensieve_data.py::convert 同构）。"""
    case_id = str(row["id"])
    group_id = str(row.get("group_id") or f"case:{case_id}")
    workflow = str(row["workflow"])
    state_obj = json.loads(row["state"]) if isinstance(row["state"], str) else dict(row["state"])
    questions = json.loads(row["questions"]) if isinstance(row["questions"], str) else dict(row["questions"])
    gold = json.loads(row["gold"]) if isinstance(row["gold"], str) else dict(row["gold"])
    state_text = _canonical_json(state_obj)

    items: list[PreparedItem] = []
    for qid, q in questions.items():
        raw_type = str(q["type"])
        qtype = "boolean" if raw_type == "noul" else raw_type
        instructions = str(q["instructions"])
        criteria = q.get("criteria")
        if qtype == "boolean":
            keys = ("false", "true")
            option_texts = ("false", "true")
        elif qtype == "score":
            levels = [str(x) for x in (criteria or [])]
            if len(levels) < 2:
                raise ValueError(f"{case_id}:{qid} score 档位不足 2 个")
            keys = tuple(str(i) for i in range(len(levels)))
            option_texts = tuple(levels)
        elif qtype == "choice":
            if not isinstance(criteria, dict) or len(criteria) < 2:
                raise ValueError(f"{case_id}:{qid} choice 选项不足 2 个")
            keys = tuple(str(k) for k in criteria.keys())
            option_texts = tuple(str(criteria[k]) for k in keys)
        else:
            raise ValueError(f"{case_id}:{qid} 不支持的问题类型：{raw_type!r}")

        for cand in option_texts:
            path_text = f"[STATE] {state_text}\n[QUESTION] {instructions}\n[CANDIDATE] {cand}"
            if len(path_text.encode("utf-8")) > MAX_PATH_UTF8_BYTES:
                raise ValueError(f"{case_id}:{qid} 候选路径超出 {MAX_PATH_UTF8_BYTES} UTF-8 字节上限")

        probs_map = (gold.get(qid) or {}).get("probabilities")
        if not isinstance(probs_map, dict):
            raise ValueError(f"{case_id}:{qid} 缺少 gold.probabilities")
        raw_target = [float(probs_map[k]) for k in keys]
        if min(raw_target) < 0.0 or sum(raw_target) <= 0.0:
            raise ValueError(f"{case_id}:{qid} 的 gold 概率分布非法")
        total = sum(raw_target)
        norm_target = tuple(v / total for v in raw_target)
        items.append(
            PreparedItem(
                item_id=f"{case_id}:{qid}",
                case_id=case_id,
                group_id=group_id,
                workflow=workflow,
                state=state_obj,
                state_text=state_text,
                question_id=qid,
                question_type=qtype,
                instructions=instructions,
                keys=keys,
                option_texts=option_texts,
                target=norm_target,
                raw_criteria=criteria,
            )
        )
    return items


def split_cases_by_group(
    rows: list[dict[str, Any]],
    *,
    seed: str = "20261217",
    anchor_mode: bool = False,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    """按 group_id 同源防泄漏切分，并强制校验跨分区零 id / group_id / state 泄漏。"""
    if not rows:
        raise ValueError("输入案例为空，无法切分")

    def group_key(r: dict[str, Any]) -> str:
        return str(r.get("group_id") or f"case:{r['id']}")

    groups: dict[str, list[dict[str, Any]]] = {}
    state_owner: dict[str, str] = {}
    dropped_dup_states = 0
    for r in rows:
        gk = group_key(r)
        st_obj = json.loads(r["state"]) if isinstance(r["state"], str) else r["state"]
        sh = _state_hash(st_obj)
        prev_owner = state_owner.get(sh)
        if prev_owner is not None and prev_owner != gk:
            dropped_dup_states += 1
            continue
        state_owner.setdefault(sh, gk)
        groups.setdefault(gk, []).append(r)

    group_keys = sorted(
        groups.keys(),
        key=lambda g: hashlib.sha256(f"{seed}:{g}".encode("utf-8")).hexdigest(),
    )
    n_groups = len(group_keys)
    small_sample_mode = (not anchor_mode) and n_groups < 10
    calibration_shares_dev = False

    splits: dict[str, list[dict[str, Any]]] = {"train": [], "dev": [], "calibration": [], "test": []}

    if anchor_mode:
        if n_groups < 3:
            raise ValueError(f"锚定集至少需要 3 个独立来源组，当前仅 {n_groups} 个")
        n_dev = max(1, round(0.10 * n_groups))
        n_cal = max(1, round(0.10 * n_groups))
        n_train = max(1, n_groups - n_dev - n_cal)
        for idx, gk in enumerate(group_keys):
            if idx < n_train:
                target = "train"
            elif idx < n_train + n_dev:
                target = "dev"
            else:
                target = "calibration"
            splits[target].extend(groups[gk])
    elif n_groups < 2:
        raise ValueError(f"个人样本独立来源组数不足（当前 {n_groups} 组，至少需要 2 个不同日记组以防止泄漏验证）")
    elif small_sample_mode:
        if n_groups == 2:
            splits["train"].extend(groups[group_keys[0]])
            splits["dev"].extend(groups[group_keys[1]])
            splits["calibration"].extend(groups[group_keys[1]])
            calibration_shares_dev = True
        elif n_groups == 3:
            splits["train"].extend(groups[group_keys[0]])
            splits["dev"].extend(groups[group_keys[1]])
            splits["calibration"].extend(groups[group_keys[2]])
        else:
            n_test = 1 if n_groups >= 6 else 0
            n_dev = 1
            n_cal = 1
            n_train = n_groups - n_dev - n_cal - n_test
            for idx, gk in enumerate(group_keys):
                if idx < n_train:
                    target = "train"
                elif idx < n_train + n_dev:
                    target = "dev"
                elif idx < n_train + n_dev + n_cal:
                    target = "calibration"
                else:
                    target = "test"
                splits[target].extend(groups[gk])
    else:
        total_rows = sum(len(v) for v in groups.values())
        side_target = max(1, round(0.10 * total_rows))
        counts = {"train": 0, "dev": 0, "calibration": 0, "test": 0}
        for gk in group_keys:
            if counts["train"] < total_rows * 0.70:
                target = "train"
            elif counts["dev"] < side_target:
                target = "dev"
            elif counts["calibration"] < side_target:
                target = "calibration"
            else:
                target = "test"
            splits[target].extend(groups[gk])
            counts[target] += len(groups[gk])
        # 倾斜组借调保护：从所有非目标分区中挑组数最多且 >= 2 的分区借出末尾组，确保 train/dev/calibration 均非空
        for need in ("dev", "calibration", "train"):
            if splits[need]:
                continue
            donor_candidates = [
                (name, list(dict.fromkeys(group_key(r) for r in splits[name])))
                for name in ("test", "dev", "train", "calibration")
                if name != need
            ]
            donor_candidates = [(name, g_list) for name, g_list in donor_candidates if len(g_list) >= 2]
            if donor_candidates:
                donor_candidates.sort(key=lambda item: len(item[1]), reverse=True)
                donor_name, donor_groups = donor_candidates[0]
                moved_g = donor_groups[-1]
                moved = [r for r in splits[donor_name] if group_key(r) == moved_g]
                splits[donor_name] = [r for r in splits[donor_name] if group_key(r) != moved_g]
                splits[need].extend(moved)

    check_names = ("train", "dev", "test") if calibration_shares_dev else ("train", "dev", "calibration", "test")
    seen_ids: set[str] = set()
    seen_groups: set[str] = set()
    seen_states: set[str] = set()
    for name in check_names:
        part = splits[name]
        ids = {str(r["id"]) for r in part}
        gks = {group_key(r) for r in part}
        sts = {
            _state_hash(json.loads(r["state"]) if isinstance(r["state"], str) else r["state"])
            for r in part
        }
        if seen_ids & ids:
            raise ValueError(f"防泄漏校验失败：case_id 跨分区重复 ({name})")
        if seen_groups & gks:
            raise ValueError(f"防泄漏校验失败：group_id 跨分区重复 ({name})")
        if seen_states & sts:
            raise ValueError(f"防泄漏校验失败：state 内容跨分区重复 ({name})")
        seen_ids |= ids
        seen_groups |= gks
        seen_states |= sts

    meta = {
        "seed": seed,
        "total_input_cases": len(rows),
        "dropped_duplicate_states": dropped_dup_states,
        "total_groups": n_groups,
        "small_sample_mode": small_sample_mode,
        "calibration_shares_dev": calibration_shares_dev,
        "partition_counts": {k: len(v) for k, v in splits.items()},
        "partition_groups": {k: len({group_key(r) for r in v}) for k, v in splits.items()},
    }
    return splits, meta


def sample_mixed_steps(
    personal_items: list[PreparedItem],
    anchor_items: list[PreparedItem],
    *,
    num_steps: int,
    anchor_mix_ratio: float = 3.0,
    batch_size: int = 4,
    seed: int = 42,
) -> tuple[list[list[PreparedItem]], dict[str, int]]:
    """按 3:1 通用锚定配比组装训练步批次（默认 75% 通用锚定 + 25% 个人样本）。"""
    if not personal_items:
        raise ValueError("个人 train 分区为空，无法微调")
    rng = random.Random(seed)
    p_anchor = anchor_mix_ratio / (anchor_mix_ratio + 1.0) if anchor_items and anchor_mix_ratio > 0 else 0.0
    batches: list[list[PreparedItem]] = []
    counts = {"anchor_samples": 0, "personal_samples": 0}

    p_idx = 0
    a_idx = 0
    p_order = list(personal_items)
    a_order = list(anchor_items)
    rng.shuffle(p_order)
    rng.shuffle(a_order)

    for _ in range(max(1, num_steps)):
        batch: list[PreparedItem] = []
        for _slot in range(max(1, batch_size)):
            use_anchor = bool(a_order) and (rng.random() < p_anchor)
            if use_anchor:
                if a_idx >= len(a_order):
                    rng.shuffle(a_order)
                    a_idx = 0
                batch.append(a_order[a_idx])
                a_idx += 1
                counts["anchor_samples"] += 1
            else:
                if p_idx >= len(p_order):
                    rng.shuffle(p_order)
                    p_idx = 0
                batch.append(p_order[p_idx])
                p_idx += 1
                counts["personal_samples"] += 1
        batches.append(batch)
    return batches, counts


# ======================================================================
# 2. 纯 Python Toy 后端（本地 CPU/Mock 全闭环，零重型依赖）
# ======================================================================


def _tokenize_features(text: str) -> list[str]:
    lowered = (text or "").lower()
    tokens: list[str] = []
    for w in _EN_TOK_RE.findall(lowered):
        tokens.append(w)
    for run in _CJK_RE.findall(lowered):
        if len(run) == 1:
            tokens.append(run)
        else:
            for i in range(len(run) - 1):
                tokens.append(run[i : i + 2])
    return tokens


class ToyDecisionGatewayModel:
    """可微哈希对数线性多题型门控模型：用于无 GPU/无 PyTorch 环境真实验证 3:1 混训、温度烘焙与门禁回退。"""

    def __init__(self, *, num_buckets: int = 4096, weights: list[float] | None = None) -> None:
        self.num_buckets = num_buckets
        self.weights: list[float] = list(weights) if weights is not None else [0.0] * num_buckets

    def _bucket(self, key: str) -> int:
        digest = hashlib.blake2b(key.encode("utf-8"), digest_size=8).digest()
        return int.from_bytes(digest, "little") % self.num_buckets

    def _featurize(self, item: PreparedItem) -> list[list[tuple[int, float]]]:
        base_tokens = _tokenize_features(item.state_text)[:48]
        inst_tokens = _tokenize_features(item.instructions)[:12]
        per_key: list[list[tuple[int, float]]] = []
        for idx, (k, opt_text) in enumerate(zip(item.keys, item.option_texts)):
            feats: Counter[int] = Counter()
            prefix = f"{item.workflow}|{item.question_id}|{k}"
            feats[self._bucket(f"bias|{prefix}")] += 1.0
            for tok in base_tokens:
                feats[self._bucket(f"st|{prefix}|{tok}")] += 1.0
            for tok in inst_tokens:
                feats[self._bucket(f"in|{prefix}|{tok}")] += 0.5
            opt_tokens = _tokenize_features(opt_text)[:16]
            overlap = set(base_tokens) & set(opt_tokens)
            for tok in overlap:
                feats[self._bucket(f"ov|{item.workflow}|{item.question_id}|{tok}")] += 1.2
            for tok in opt_tokens:
                feats[self._bucket(f"op|{prefix}|{tok}")] += 0.6
            feats[self._bucket(f"pos|{item.workflow}|{item.question_id}|{idx}")] += 0.5
            norm = math.sqrt(sum(v * v for v in feats.values())) or 1.0
            per_key.append([(b, v / norm) for b, v in feats.items()])
        return per_key

    def score_item(self, item: PreparedItem) -> list[float]:
        feats_per_key = self._featurize(item)
        return [sum(self.weights[b] * v for b, v in flist) for flist in feats_per_key]

    def score_dataset(self, items: list[PreparedItem]) -> tuple[list[list[float]], list[list[float]]]:
        logits = [self.score_item(it) for it in items]
        targets = [list(it.target) for it in items]
        return logits, targets

    def bake_temperature(self, temperature: float) -> None:
        """将 1/T* 烘焙进线性权重，使 T=1.0 推理输出与温度缩放后分布严格一致。"""
        t = max(1e-4, float(temperature))
        if abs(t - 1.0) > 1e-6:
            self.weights = [w / t for w in self.weights]

    def train_batches(
        self,
        batches: list[list[PreparedItem]],
        *,
        lr: float = 0.6,
        weight_decay: float = 1e-4,
    ) -> list[float]:
        step_losses: list[float] = []
        for step_idx, batch in enumerate(batches):
            grads: dict[int, float] = {}
            batch_loss = 0.0
            for item in batch:
                feats_per_key = self._featurize(item)
                logits = [sum(self.weights[b] * v for b, v in flist) for flist in feats_per_key]
                probs = _softmax(logits)
                batch_loss += _soft_cross_entropy(logits, list(item.target))
                for k_idx, flist in enumerate(feats_per_key):
                    diff = probs[k_idx] - item.target[k_idx]
                    for b, v in flist:
                        grads[b] = grads.get(b, 0.0) + diff * v
            inv_bs = 1.0 / max(1, len(batch))
            step_lr = lr / (1.0 + 0.015 * step_idx)
            for b, g in grads.items():
                self.weights[b] -= step_lr * (g * inv_bs + weight_decay * self.weights[b])
            step_losses.append(round(batch_loss * inv_bs, 6))
        return step_losses

    def save(self, out_dir: Path, *, temperature: float, metadata: dict[str, Any]) -> None:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "config.json").write_text(
            json.dumps({"model_type": "pensieve_toy_gateway", "num_buckets": self.num_buckets}, indent=2) + "\n",
            encoding="utf-8",
        )
        (out_dir / "gateway_weights.json").write_text(
            json.dumps({"num_buckets": self.num_buckets, "weights": [round(w, 6) for w in self.weights]}),
            encoding="utf-8",
        )
        (out_dir / "temperature.json").write_text(
            json.dumps({"temperature": temperature, "baked_into_weights": True}, indent=2) + "\n",
            encoding="utf-8",
        )
        (out_dir / "run_manifest.json").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )


# ======================================================================
# 3. 真 PyTorch + Transformers 内置零依赖 fp32 LoRA 后端（支持 4070S / Colab / W7900D）
# ======================================================================


def detect_hardware_strategy() -> dict[str, Any]:
    """只读探测本地硬件档位与显存余量，绝不在 Web 主进程内初始化 CUDA 上下文浪费显存。"""
    torch_available = importlib.util.find_spec("torch") is not None
    transformers_available = importlib.util.find_spec("transformers") is not None
    info: dict[str, Any] = {
        "torch_available": torch_available,
        "transformers_available": transformers_available,
        "device": "cpu",
        "profile": "cpu",
        "vram_total_gb": None,
        "vram_free_gb": None,
        "strategy": "cpu_or_toy",
        "recommended_micro_batch": 2,
        "recommended_lora_rank": 16,
        "gradient_checkpointing": False,
        "degradation_hint": None,
    }

    raw_min_vram = (os.environ.get("PENSIEVE_GATEWAY_MIN_VRAM_GB") or "").strip()
    min_safe_vram_gb = 2.2
    if raw_min_vram:
        try:
            parsed_min = float(raw_min_vram)
            if math.isfinite(parsed_min) and parsed_min >= 0.5:
                min_safe_vram_gb = parsed_min
        except ValueError:
            pass
    force_cuda = (os.environ.get("PENSIEVE_GATEWAY_FORCE_CUDA") or "").strip().lower() in ("1", "true", "yes", "on")

    def _apply_vram_policy(free_gb: float) -> None:
        if free_gb >= 5.0:
            info["device"] = "cuda"
            info["strategy"] = "live_coexist_bf16_lora"
            info["recommended_micro_batch"] = 2
            info["recommended_lora_rank"] = 16
            info["gradient_checkpointing"] = False
            info["degradation_hint"] = None
        elif free_gb >= min_safe_vram_gb or force_cuda:
            info["device"] = "cuda"
            info["strategy"] = "low_vram_grad_ckpt_or_pause_decision"
            info["recommended_micro_batch"] = 1
            info["recommended_lora_rank"] = 8
            info["gradient_checkpointing"] = True
            info["degradation_hint"] = None
        else:
            info["device"] = "cpu"
            info["strategy"] = "insufficient_vram_cpu_fallback"
            info["recommended_micro_batch"] = 1
            info["recommended_lora_rank"] = 8
            info["gradient_checkpointing"] = True
            info["degradation_hint"] = (
                f"当前 GPU 空闲显存不足（{free_gb:.2f} GiB < 安全阈值 {min_safe_vram_gb:.1f} GiB），"
                "已自动切换低显存保护模式（回退 CPU 微调以避免触发 OOM 中断 :30000 在途请求；"
                "如需 GPU 加速请待主模型并发空闲或调低 PENSIEVE_MAIN_MEM_FRACTION）。"
            )

    # 1) 优先用只读 rocm-smi / /dev/kfd 检测 AMD ROCm (W7900D)
    if shutil.which("rocm-smi") or Path("/dev/kfd").exists():
        info["device"] = "cuda"
        info["profile"] = "rocm-w7900d"
        info["strategy"] = "live_coexist_bf16_lora"
        try:
            out = subprocess.check_output(
                ["rocm-smi", "--showmeminfo", "vram", "--json"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            )
            data = json.loads(out)
            if isinstance(data, dict) and data:
                first = next(iter(data.values()))
                total_b = float(first.get("VRAM Total Memory (B)", 0))
                used_b = float(first.get("VRAM Total Used Memory (B)", 0))
                if total_b > 0:
                    total_gb = round(total_b / (1024**3), 2)
                    free_gb = round(max(0.0, total_b - used_b) / (1024**3), 2)
                    info["vram_total_gb"] = total_gb
                    info["vram_free_gb"] = free_gb
                    _apply_vram_policy(free_gb)
        except Exception:
            pass
        return info

    # 2) 用只读 nvidia-smi 探测 NVIDIA CUDA 显存，不触发 torch.cuda.init() 占用显存
    if shutil.which("nvidia-smi"):
        try:
            line = subprocess.check_output(
                [
                    "nvidia-smi",
                    "--query-gpu=name,memory.total,memory.free",
                    "--format=csv,noheader,nounits",
                ],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            ).splitlines()[0]
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 3:
                gpu_name = parts[0]
                total_gb = round(float(parts[1]) / 1024.0, 2)
                free_gb = round(float(parts[2]) / 1024.0, 2)
                info["gpu_name"] = gpu_name
                info["vram_total_gb"] = total_gb
                info["vram_free_gb"] = free_gb
                info["profile"] = "local-12g" if total_gb <= 16.0 else "cuda-large"
                _apply_vram_policy(free_gb)
        except Exception:
            pass
    return info


def _load_causal_lm_compat(AutoModelForCausalLM: Any, base_model_path: str, dtype: Any) -> Any:
    """兼容 transformers >= 4.56 (dtype=) 与旧版 (torch_dtype=)。"""
    try:
        return AutoModelForCausalLM.from_pretrained(
            base_model_path,
            dtype=dtype,
            local_files_only=True,
            trust_remote_code=True,
        )
    except TypeError:
        return AutoModelForCausalLM.from_pretrained(
            base_model_path,
            torch_dtype=dtype,
            local_files_only=True,
            trust_remote_code=True,
        )


def _run_torch_lora_finetune(
    *,
    base_model_path: str | None,
    tiny_model: bool,
    personal_train: list[PreparedItem],
    personal_dev: list[PreparedItem],
    personal_cal: list[PreparedItem],
    anchor_train: list[PreparedItem],
    anchor_dev: list[PreparedItem],
    anchor_cal: list[PreparedItem],
    candidate_dir: Path,
    num_steps: int,
    anchor_mix_ratio: float,
    batch_size: int,
    lr: float,
    lora_rank: int,
    lora_alpha: int,
    seed: int,
    corrupt_weights: bool,
    hardware: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """零外部 `peft` 依赖的纯 PyTorch 内置 fp32 LoRA 软交叉熵微调 + 逐条梯度累积 + 温度解绑烘焙。"""
    import torch  # type: ignore[import-not-found]
    import torch.nn as nn  # type: ignore[import-not-found]
    import torch.nn.functional as F  # type: ignore[import-not-found]
    from transformers import AutoModelForCausalLM, AutoTokenizer, Qwen2Config, Qwen2ForCausalLM  # type: ignore[import-not-found]

    torch.manual_seed(seed)
    hw_force_cpu = (hardware or {}).get("strategy") == "insufficient_vram_cpu_fallback"
    use_cuda = torch.cuda.is_available() and (not tiny_model) and (not hw_force_cpu)
    device = torch.device("cuda" if use_cuda else "cpu")
    dtype = torch.bfloat16 if (device.type == "cuda" and torch.cuda.is_bf16_supported()) else torch.float32
    if device.type == "cuda":
        torch.cuda.reset_peak_memory_stats(device)

    class _ByteTokenizer:
        """仅用于 --tiny-model 纯离线零下载 CPU/GPU 端到端测试的确定性字节分词器。"""

        pad_token_id = 0
        eos_token_id = 1

        def encode(self, text: str, add_special_tokens: bool = False) -> list[int]:
            raw = text.encode("utf-8", errors="ignore")[:220]
            return [2 + (b % 250) for b in raw] or [2]

        def save_pretrained(self, out_dir: Path) -> None:
            (out_dir / "byte_tokenizer.json").write_text(json.dumps({"vocab_size": 256}), encoding="utf-8")

    if tiny_model:
        cfg = Qwen2Config(
            vocab_size=256,
            hidden_size=48,
            intermediate_size=96,
            num_hidden_layers=2,
            num_attention_heads=2,
            num_key_value_heads=2,
            max_position_embeddings=512,
            tie_word_embeddings=True,
        )
        model: Any = Qwen2ForCausalLM(cfg).to(device=device, dtype=torch.float32)
        tokenizer: Any = _ByteTokenizer()
    else:
        if not base_model_path or not is_valid_hf_weight_dir(base_model_path):
            raise ValueError("--backend torch 必须提供包含 config.json 与 safetensors 的本地 --base-model-path 目录")
        tokenizer = AutoTokenizer.from_pretrained(base_model_path, local_files_only=True, trust_remote_code=True)
        model = _load_causal_lm_compat(AutoModelForCausalLM, base_model_path, dtype).to(device)

    if hasattr(model, "config") and hasattr(model.config, "use_cache"):
        model.config.use_cache = False
    use_grad_ckpt = bool((hardware or {}).get("gradient_checkpointing")) and not tiny_model
    if use_grad_ckpt and hasattr(model, "gradient_checkpointing_enable"):
        model.gradient_checkpointing_enable()
        if hasattr(model, "enable_input_require_grads"):
            model.enable_input_require_grads()

    effective_lora_rank = (
        max(1, int(lora_rank))
        if tiny_model
        else max(1, min(int(lora_rank), int((hardware or {}).get("recommended_lora_rank") or lora_rank)))
    )
    effective_lora_alpha = (
        max(1, int(lora_alpha))
        if effective_lora_rank == lora_rank
        else max(1, int(round(float(lora_alpha) * float(effective_lora_rank) / max(1.0, float(lora_rank)))))
    )

    class LoRALinear(nn.Module):
        """fp32 参数存储避免 bf16 小步长更新下溢，前向与 merge 均保持数值稳定。"""

        def __init__(self, base: nn.Linear, r: int, alpha: int) -> None:
            super().__init__()
            if not base.weight.is_floating_point():
                raise TypeError("LoRALinear 仅支持浮点线性层，不支持量化整数权重层")
            self.base = base
            self.base.weight.requires_grad_(False)
            if self.base.bias is not None:
                self.base.bias.requires_grad_(False)
            self.r = r
            self.scaling = float(alpha) / float(r)
            in_f, out_f = base.in_features, base.out_features
            dev = base.weight.device
            self.lora_a = nn.Parameter(torch.empty((r, in_f), device=dev, dtype=torch.float32))
            self.lora_b = nn.Parameter(torch.zeros((out_f, r), device=dev, dtype=torch.float32))
            nn.init.kaiming_uniform_(self.lora_a, a=math.sqrt(5.0))

        def forward(self, x: Any) -> Any:
            base_out = self.base(x)
            lora_delta = F.linear(F.linear(x.float(), self.lora_a), self.lora_b) * self.scaling
            return base_out + lora_delta.to(base_out.dtype)

        @torch.no_grad()
        def merged_linear(self) -> nn.Linear:
            delta = (self.lora_b.float() @ self.lora_a.float()) * self.scaling
            merged_w = (self.base.weight.data.float() + delta).to(self.base.weight.dtype)
            self.base.weight.data.copy_(merged_w)
            return self.base

    for p in model.parameters():
        p.requires_grad_(False)
    target_suffixes = ("q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj")
    injected: list[tuple[nn.Module, str, LoRALinear]] = []
    for _mod_name, module in list(model.named_modules()):
        for child_name, child in list(module.named_children()):
            if isinstance(child, nn.Linear) and child_name in target_suffixes and child.weight.is_floating_point():
                wrapped = LoRALinear(child, r=effective_lora_rank, alpha=effective_lora_alpha)
                setattr(module, child_name, wrapped)
                injected.append((module, child_name, wrapped))
    if not injected:
        raise RuntimeError("未在目标模型中匹配到可注入 LoRA 的浮点线性层")
    injected_count = len(injected)

    trainable_params = [p for p in model.parameters() if p.requires_grad]

    def _encode_ids(text: str, *, max_len: int = 384) -> list[int]:
        if tiny_model:
            return tokenizer.encode(text, add_special_tokens=False)
        return list(tokenizer.encode(text, add_special_tokens=False))[:max_len]

    def _build_prefix_ids(item: PreparedItem) -> list[int]:
        user_msg = f"[STATE] {item.state_text[:500]}\n[QUESTION] {item.instructions}"
        if not tiny_model and hasattr(tokenizer, "apply_chat_template"):
            try:
                rendered = tokenizer.apply_chat_template(
                    [{"role": "user", "content": user_msg}],
                    tokenize=False,
                    add_generation_prompt=True,
                    enable_thinking=False,
                )
                return _encode_ids(rendered, max_len=448)
            except TypeError:
                rendered = tokenizer.apply_chat_template(
                    [{"role": "user", "content": user_msg}],
                    tokenize=False,
                    add_generation_prompt=True,
                )
                return _encode_ids(rendered, max_len=448)
            except Exception:
                pass
        return _encode_ids(f"{user_msg}\n[ANSWER] ", max_len=384)

    def _candidate_label(item: PreparedItem, key: str, opt_text: str) -> str:
        if item.question_type == "boolean":
            return "yes" if key == "true" else "no"
        if item.question_type == "score":
            return str(int(key) + 1)
        return key

    def _score_item_tensor(item: PreparedItem) -> Any:
        prefix_ids = _build_prefix_ids(item)
        scores = []
        for k, opt_text in zip(item.keys, item.option_texts):
            cand_ids = _encode_ids(_candidate_label(item, k, opt_text), max_len=16)[:8] or [1]
            full_ids = prefix_ids + cand_ids
            inp = torch.tensor([full_ids], dtype=torch.long, device=device)
            keep_n = len(cand_ids) + 1
            try:
                out = model(input_ids=inp, use_cache=False, logits_to_keep=keep_n)
            except TypeError:
                out = model(input_ids=inp)
            logits = out.logits[0]
            if int(logits.shape[0]) == keep_n:
                target_logits = logits[: len(cand_ids)]
            else:
                start_pos = len(prefix_ids) - 1
                target_logits = logits[start_pos : start_pos + len(cand_ids)]
            log_probs = F.log_softmax(target_logits.float(), dim=-1)
            target_toks = torch.tensor(cand_ids, dtype=torch.long, device=device)
            cand_score = log_probs.gather(-1, target_toks.unsqueeze(-1)).squeeze(-1).mean()
            scores.append(cand_score)
        return torch.stack(scores)

    @torch.no_grad()
    def _eval_items(items: list[PreparedItem]) -> tuple[list[list[float]], list[list[float]]]:
        model.eval()
        logits_all: list[list[float]] = []
        targets_all: list[list[float]] = []
        for it in items:
            sc = _score_item_tensor(it).detach().cpu().tolist()
            logits_all.append([float(x) for x in sc])
            targets_all.append(list(it.target))
        return logits_all, targets_all

    optimizer: Any = None
    try:
        p_dev_logits_before, p_dev_targets = _eval_items(personal_dev)
        a_dev_logits_before, a_dev_targets = _eval_items(anchor_dev)
        personal_dev_ce_before = round(_mean_soft_ce(p_dev_logits_before, p_dev_targets), 6)
        anchor_dev_ce_before = round(_mean_soft_ce(a_dev_logits_before, a_dev_targets), 6)

        effective_bs = min(batch_size, int((hardware or {}).get("recommended_micro_batch") or batch_size))
        batches, mix_counts = sample_mixed_steps(
            personal_train,
            anchor_train,
            num_steps=num_steps,
            anchor_mix_ratio=anchor_mix_ratio,
            batch_size=max(1, effective_bs),
            seed=seed,
        )

        optimizer = torch.optim.AdamW(trainable_params, lr=lr, weight_decay=0.01)
        step_losses: list[float] = []
        model.train()
        for batch in batches:
            optimizer.zero_grad(set_to_none=True)
            inv_bs = 1.0 / max(1, len(batch))
            step_loss_val = 0.0
            # 逐条反向传播做梯度累积：每条 item 完成后立刻释放计算图，避免 batch 级显存峰值放大
            for item in batch:
                scores = _score_item_tensor(item)
                target_t = torch.tensor(item.target, dtype=torch.float32, device=device)
                item_loss = -(target_t * F.log_softmax(scores, dim=-1)).sum()
                step_loss_val += float(item_loss.detach().cpu().item()) * inv_bs
                (item_loss * inv_bs).backward()
            torch.nn.utils.clip_grad_norm_(trainable_params, 1.0)
            optimizer.step()
            step_losses.append(round(step_loss_val, 6))

        if corrupt_weights:
            with torch.no_grad():
                for _, _, lora_mod in injected:
                    lora_mod.lora_b.data.fill_(5.0)

        # 1) 先在 calibration 分区拟合最优温度系数 T*
        cal_items = [*personal_cal, *anchor_cal[: max(4, len(personal_cal) * 3)]]
        cal_logits, cal_targets = _eval_items(cal_items)
        best_temp, cal_ce_before, cal_ce_after = fit_temperature_1d(cal_logits, cal_targets)

        # 2) 原地 merge_and_unload 合并 LoRA 权重
        for parent_mod, child_name, lora_mod in injected:
            setattr(parent_mod, child_name, lora_mod.merged_linear())

        # 3) 将 1/T* 烘焙进独立解绑的 lm_head.weight（严禁连带缩放共享的 embed_tokens！）
        temperature_baked = False
        lm_head = model.get_output_embeddings() if hasattr(model, "get_output_embeddings") else None
        if lm_head is not None and isinstance(lm_head, nn.Linear) and abs(best_temp - 1.0) > 1e-4:
            orig_tie = bool(getattr(model.config, "tie_word_embeddings", False))
            orig_weight = lm_head.weight
            orig_bias = lm_head.bias
            if orig_tie:
                model.config.tie_word_embeddings = False
            scaled_w = (orig_weight.detach().float() / float(best_temp)).to(orig_weight.dtype).clone()
            lm_head.weight = nn.Parameter(scaled_w, requires_grad=False)
            if orig_bias is not None:
                scaled_b = (orig_bias.detach().float() / float(best_temp)).to(orig_bias.dtype).clone()
                lm_head.bias = nn.Parameter(scaled_b, requires_grad=False)
            # 复核烘焙后在 T=1.0 下 calibration 交叉熵是否确有改善（防多 token 候选因非共享 logsumexp 反而退化）
            baked_cal_logits, _ = _eval_items(cal_items)
            baked_cal_ce = round(_mean_soft_ce(baked_cal_logits, cal_targets, temperature=1.0), 6)
            if baked_cal_ce <= cal_ce_before + 1e-6:
                temperature_baked = True
                cal_ce_after = baked_cal_ce
            else:
                lm_head.weight = orig_weight
                lm_head.bias = orig_bias
                if orig_tie:
                    model.config.tie_word_embeddings = True
                best_temp = 1.0
                cal_ce_after = cal_ce_before

        # 4) 质量门禁严格在 T=1.0 下对真实待部署权重重算，保证门禁所验即线上所跑
        p_dev_logits_after, _ = _eval_items(personal_dev)
        a_dev_logits_after, _ = _eval_items(anchor_dev)
        personal_dev_ce_after = round(_mean_soft_ce(p_dev_logits_after, p_dev_targets, temperature=1.0), 6)
        anchor_dev_ce_after = round(_mean_soft_ce(a_dev_logits_after, a_dev_targets, temperature=1.0), 6)

        candidate_dir.mkdir(parents=True, exist_ok=True)
        model.save_pretrained(candidate_dir, safe_serialization=True)
        tokenizer.save_pretrained(candidate_dir)
        (candidate_dir / "temperature.json").write_text(
            json.dumps({"temperature": best_temp, "baked_into_lm_head": temperature_baked}, indent=2) + "\n",
            encoding="utf-8",
        )
        peak_alloc_mib = (
            round(float(torch.cuda.max_memory_allocated(device)) / (1024.0 * 1024.0), 2)
            if device.type == "cuda"
            else None
        )
        peak_reserved_mib = (
            round(float(torch.cuda.max_memory_reserved(device)) / (1024.0 * 1024.0), 2)
            if device.type == "cuda"
            else None
        )
    except torch.cuda.OutOfMemoryError as exc:
        raise ValueError(
            "GPU 剩余显存不足触发低显存保护（已自动释放临时显存，未影响 :30000 在途请求）："
            "请等待主模型高并发请求结束后重试，或调小 --lora-rank / 调低 PENSIEVE_MAIN_MEM_FRACTION。"
        ) from exc
    finally:
        # 必须在调用 :30001/update_weights_from_disk 前彻底释放本进程 PyTorch 缓存池，防止 40GB 卡双常驻热重载时显存撞顶
        model = None
        optimizer = None
        trainable_params.clear()
        injected.clear()
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

    return {
        "backend": "torch_tiny" if tiny_model else "torch_lora",
        "device": str(device),
        "lora_layers": injected_count,
        "effective_lora_rank": effective_lora_rank,
        "gradient_checkpointing": use_grad_ckpt,
        "temperature_baked": temperature_baked,
        "cuda_cache_released": True,
        "peak_cuda_allocated_mib": peak_alloc_mib,
        "peak_cuda_reserved_mib": peak_reserved_mib,
        "mix_counts": mix_counts,
        "step_losses": step_losses,
        "temperature_before": 1.0,
        "temperature_after": best_temp,
        "calibration_ce_before": cal_ce_before,
        "calibration_ce_after": cal_ce_after,
        "personal_dev_ce_before": personal_dev_ce_before,
        "personal_dev_ce_after": personal_dev_ce_after,
        "anchor_dev_ce_before": anchor_dev_ce_before,
        "anchor_dev_ce_after": anchor_dev_ce_after,
    }


# ======================================================================
# 4. :30001/v1/decisions 协议自检、热重载、Before/After 回放与原子回退
# ======================================================================


def _extract_answers_dict(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    for key in ("answers", "decisions", "results", "outputs"):
        val = data.get(key)
        if isinstance(val, dict):
            return val
    return None


def _build_probe_payload(model_name: str) -> dict[str, Any]:
    su_spec = GATE_QUESTION_SPECS["should_update"]
    tm_spec = GATE_QUESTION_SPECS["thinking_move"]
    cp_spec = GATE_QUESTION_SPECS["complexity"]
    return {
        "model": model_name,
        "input": "当前正文：对比本地双模型与单模型部署方案，参考上周显存复盘记录评估复杂度。",
        "questions": [
            {
                "id": "probe_yes_no",
                "type": "yes_no",
                "question": su_spec["question"],
                "yes": su_spec["yes"],
                "no": su_spec["no"],
            },
            {
                "id": "probe_choice",
                "type": "choice",
                "question": tm_spec["question"],
                "options": [{"name": name, "description": desc} for name, desc in tm_spec["options"]],
            },
            {
                "id": "probe_score",
                "type": "score",
                "question": cp_spec["question"],
                "levels": list(cp_spec["levels"]),
            },
        ],
    }


def _validate_decision_response(data: dict[str, Any], expected_ids: tuple[str, ...]) -> tuple[bool, str]:
    answers = _extract_answers_dict(data)
    if answers is None:
        return False, "响应缺少 answers 字典"
    for qid in expected_ids:
        entry = answers.get(qid)
        if not isinstance(entry, dict):
            return False, f"响应缺少题项 {qid}"
        probs = entry.get("probabilities")
        if not isinstance(probs, dict) or not probs:
            return False, f"题项 {qid} 缺少 probabilities"
        vals = []
        for v in probs.values():
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) or float(v) < 0:
                return False, f"题项 {qid} 概率含非法数值"
            vals.append(float(v))
        if abs(sum(vals) - 1.0) > 0.05:
            return False, f"题项 {qid} 概率和偏离 1.0 ({sum(vals):.4f})"
        mass = entry.get("label_mass")
        if mass is not None and (not isinstance(mass, (int, float)) or not math.isfinite(float(mass)) or float(mass) <= 0):
            return False, f"题项 {qid} label_mass 非法 ({mass!r})"
    return True, "ok"


def resolve_probe_max_ms(explicit: float | None = None) -> float:
    if explicit is not None:
        return float(explicit)
    raw = (os.environ.get("PENSIEVE_GATEWAY_PROBE_MAX_MS") or "").strip()
    if raw:
        try:
            val = float(raw)
            if math.isfinite(val) and val >= 10.0:
                return val
        except ValueError:
            pass
    return 100.0


def probe_decision_gateway(
    decision_url: str,
    model_name: str,
    *,
    api_key: str = "EMPTY",
    max_latency_ms: float | None = None,
    warmup: bool = True,
    timeout: float = 10.0,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """向 :30001/v1/decisions 发送 yes_no / choice / score 三题型探针，预热后校验协议与延迟门禁。"""
    limit_ms = resolve_probe_max_ms(max_latency_ms)
    url = decision_url.rstrip("/") + "/v1/decisions"
    headers = {"content-type": "application/json"}
    if api_key:
        headers["authorization"] = f"Bearer {api_key}"
    payload = _build_probe_payload(model_name)
    t0 = time.perf_counter()
    try:
        with httpx.Client(timeout=timeout, trust_env=_should_trust_env(decision_url), transport=transport) as client:
            if warmup:
                warm_resp = client.post(url, headers=headers, json=payload)
                if warm_resp.status_code != 200:
                    warm_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    return {"ok": False, "http_status": warm_resp.status_code, "latency_ms": warm_ms, "reason": f"HTTP {warm_resp.status_code}"}
            t0 = time.perf_counter()
            resp = client.post(url, headers=headers, json=payload)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if resp.status_code != 200:
            return {"ok": False, "http_status": resp.status_code, "latency_ms": latency_ms, "reason": f"HTTP {resp.status_code}"}
        body = resp.json()
        valid, reason = _validate_decision_response(body, ("probe_yes_no", "probe_choice", "probe_score"))
        if not valid:
            return {"ok": False, "http_status": 200, "latency_ms": latency_ms, "reason": reason}
        if latency_ms > limit_ms:
            return {
                "ok": False,
                "http_status": 200,
                "latency_ms": latency_ms,
                "reason": f"探针延迟 {latency_ms}ms 超出门禁上限 {limit_ms}ms",
            }
        return {"ok": True, "http_status": 200, "latency_ms": latency_ms, "reason": "ok"}
    except Exception as exc:  # noqa: BLE001
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "ok": False,
            "http_status": None,
            "latency_ms": latency_ms,
            "reason": sanitize_error_text(f"{type(exc).__name__}: {exc}"),
        }


def _item_to_sglang_question(item: PreparedItem) -> dict[str, Any]:
    if item.question_type == "boolean":
        spec = GATE_QUESTION_SPECS.get(item.question_id)
        if spec and spec.get("sglang_type") == "yes_no":
            yes_desc = spec["yes"]
            no_desc = spec["no"]
        elif item.question_id == "rel":
            yes_desc = SIDECAR_REL_YES_DESC
            no_desc = SIDECAR_REL_NO_DESC
        else:
            yes_desc = "满足条件，答案为是"
            no_desc = "不满足条件，答案为否"
        return {
            "id": item.question_id,
            "type": "yes_no",
            "question": item.instructions,
            "yes": yes_desc,
            "no": no_desc,
        }
    if item.question_type == "score":
        return {
            "id": item.question_id,
            "type": "score",
            "question": item.instructions,
            "levels": list(item.option_texts),
        }
    return {
        "id": item.question_id,
        "type": "choice",
        "question": item.instructions,
        "options": [{"name": k, "description": desc} for k, desc in zip(item.keys, item.option_texts)],
    }


def _normalize_decision_answer(item: PreparedItem, ans: dict[str, Any]) -> tuple[str | None, float | None]:
    """将 SGLang `/v1/decisions` 返回值（含 score 连续浮点期望值与 1-based 键）归一到目标离散键。"""
    probs = ans.get("probabilities") if isinstance(ans.get("probabilities"), dict) else {}
    top_prob: float | None = None
    valid_probs: dict[str, float] = {}
    for k, v in probs.items():
        if not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(float(v)):
            valid_probs[str(k)] = float(v)
    if valid_probs:
        top_prob = round(max(valid_probs.values()), 4)

    if item.question_type == "boolean":
        raw_val = ans.get("choice", ans.get("answer", ans.get("value")))
        if isinstance(raw_val, bool):
            return ("true" if raw_val else "false"), top_prob
        if isinstance(raw_val, str):
            low = raw_val.strip().lower()
            if low in ("yes", "true", "1"):
                return "true", top_prob
            if low in ("no", "false", "0"):
                return "false", top_prob
        if valid_probs:
            best_k = max(valid_probs.items(), key=lambda kv: kv[1])[0].strip().lower()
            return ("true" if best_k in ("yes", "true") else "false"), top_prob
        return None, top_prob

    if item.question_type == "score":
        k_count = len(item.keys)
        # 1) 优先从 probabilities 最大概率键提取（自动适配 0-based "0".."4" 与 1-based "1".."5"）
        if valid_probs:
            int_probs: list[tuple[int, float]] = []
            for pk, pv in valid_probs.items():
                try:
                    int_probs.append((int(float(pk)), pv))
                except ValueError:
                    continue
            if int_probs:
                min_key = min(k for k, _ in int_probs)
                is_one_based = min_key >= 1 and max(k for k, _ in int_probs) <= k_count
                best_raw_k = max(int_probs, key=lambda kv: kv[1])[0]
                zero_idx = best_raw_k - 1 if is_one_based else best_raw_k
                zero_idx = max(0, min(k_count - 1, zero_idx))
                return str(zero_idx), top_prob
        # 2) 回退：SGLang 1.0 对 score 题常返回连续浮点期望值（如 2.3718），按四舍五入归一到 0..K-1
        raw_score = ans.get("score", ans.get("value", ans.get("answer")))
        if not isinstance(raw_score, bool) and isinstance(raw_score, (int, float)) and math.isfinite(float(raw_score)):
            fval = float(raw_score)
            # 1..K 区间默认按 1-based 映射（与 thinking_graph.py:2471 口径一致），0 值保留 0
            zero_idx = int(round(fval)) - 1 if fval >= 1.0 else int(round(fval))
            zero_idx = max(0, min(k_count - 1, zero_idx))
            return str(zero_idx), top_prob
        return None, top_prob

    # choice
    raw_choice = ans.get("choice", ans.get("value", ans.get("answer")))
    if isinstance(raw_choice, str) and raw_choice.strip():
        return raw_choice.strip(), top_prob
    if valid_probs:
        return max(valid_probs.items(), key=lambda kv: kv[1])[0], top_prob
    return None, top_prob


def query_replay_predictions(
    decision_url: str,
    model_name: str,
    items: list[PreparedItem],
    *,
    api_key: str = "EMPTY",
    timeout: float = 10.0,
    transport: httpx.BaseTransport | None = None,
) -> list[dict[str, Any]]:
    """对 Top-5 验证样本向 :30001/v1/decisions 采集当前路由预测，用于构造 Before/After 对比卡。"""
    url = decision_url.rstrip("/") + "/v1/decisions"
    headers = {"content-type": "application/json"}
    if api_key:
        headers["authorization"] = f"Bearer {api_key}"
    results: list[dict[str, Any]] = []
    with httpx.Client(timeout=timeout, trust_env=_should_trust_env(decision_url), transport=transport) as client:
        for item in items[:5]:
            payload = {
                "model": model_name,
                "input": item.state_text[:800],
                "questions": [_item_to_sglang_question(item)],
            }
            try:
                resp = client.post(url, headers=headers, json=payload)
                resp.raise_for_status()
                body = resp.json()
                answers = _extract_answers_dict(body) or {}
                ans = answers.get(item.question_id) if isinstance(answers.get(item.question_id), dict) else {}
                top_key, top_prob = _normalize_decision_answer(item, ans)
                gold_best_idx = max(range(len(item.target)), key=lambda i: item.target[i])
                results.append(
                    {
                        "item_id": item.item_id,
                        "workflow": item.workflow,
                        "question_id": item.question_id,
                        "question_type": item.question_type,
                        "gold_answer": item.keys[gold_best_idx],
                        "predicted": top_key,
                        "top_prob": top_prob,
                        "probabilities": ans.get("probabilities") or {},
                    }
                )
            except Exception as exc:  # noqa: BLE001
                results.append(
                    {
                        "item_id": item.item_id,
                        "workflow": item.workflow,
                        "question_id": item.question_id,
                        "question_type": item.question_type,
                        "error": sanitize_error_text(f"{type(exc).__name__}: {exc}"),
                    }
                )
    return results


def _pid_matches_sglang(pid: int) -> bool:
    """校验目标 PID 确属 SGLang 进程，防 PID 复用或误杀无关宿主进程。"""
    if pid <= 1 or pid == os.getpid():
        return False
    proc_cmdline = Path(f"/proc/{pid}/cmdline")
    if proc_cmdline.is_file():
        try:
            cmd = proc_cmdline.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="ignore").lower()
            return "sglang" in cmd
        except OSError:
            return False
    try:
        out = subprocess.check_output(
            ["ps", "-p", str(pid), "-o", "command="],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).lower()
        return "sglang" in out
    except Exception:
        return False


def _safe_pid_restart(
    pid_file: Path,
    restart_cmd: list[str] | str,
    new_model_path: str,
    *,
    decision_url: str,
    wait_ready_seconds: float = 30.0,
) -> dict[str, Any]:
    """仅终止已核验为 SGLang 的自有托管 PID 并以 argv（禁用 shell=True）安全重启，等待 /health 就绪。"""
    t0 = time.perf_counter()
    if pid_file.is_file():
        raw_pid = pid_file.read_text(encoding="utf-8").strip()
        if raw_pid.isdigit():
            pid = int(raw_pid)
            if pid <= 1 or pid == os.getpid():
                return {
                    "ok": False,
                    "method": "managed_pid_restart",
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "detail": f"拒绝终止非法 PID={pid}",
                }
            if _pid_matches_sglang(pid):
                try:
                    os.kill(pid, signal.SIGTERM)
                except PermissionError:
                    return {
                        "ok": False,
                        "method": "managed_pid_restart",
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                        "detail": f"无权限终止 PID={pid}",
                    }
                except ProcessLookupError:
                    pass
                exited = False
                for _ in range(30):
                    try:
                        os.kill(pid, 0)
                        time.sleep(0.2)
                    except ProcessLookupError:
                        exited = True
                        break
                    except PermissionError:
                        break
                if not exited:
                    return {
                        "ok": False,
                        "method": "managed_pid_restart",
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                        "detail": f"旧 SGLang 进程 (PID={pid}) 未在超时内退出，取消重启以防端口冲突",
                    }

    argv = list(restart_cmd) if isinstance(restart_cmd, list) else shlex.split(str(restart_cmd))
    if not argv:
        return {
            "ok": False,
            "method": "managed_pid_restart",
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "detail": "重启命令为空",
        }
    env = dict(os.environ)
    env["PENSIEVE_DECISION_MODEL"] = str(new_model_path)
    proc = subprocess.Popen(argv, shell=False, start_new_session=True, env=env)
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(proc.pid), encoding="utf-8")

    health_url = decision_url.rstrip("/") + "/health"
    deadline = time.perf_counter() + max(1.0, wait_ready_seconds)
    ready = False
    with httpx.Client(timeout=2.0, trust_env=_should_trust_env(decision_url)) as client:
        while time.perf_counter() < deadline:
            if proc.poll() is not None:
                return {
                    "ok": False,
                    "method": "managed_pid_restart",
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "detail": f"新 SGLang 进程提前退出 (exit={proc.returncode})",
                }
            try:
                resp = client.get(health_url)
                if resp.status_code == 200:
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(0.3)

    return {
        "ok": ready,
        "method": "managed_pid_restart",
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "pid": proc.pid,
        "detail": "restarted_managed_pid" if ready else "重启后等待 /health 就绪超时",
    }


def reload_weights_on_gateway(
    decision_url: str,
    model_path: str,
    *,
    weight_version: str,
    admin_api_key: str | None = None,
    pid_file: Path | None = None,
    restart_cmd: list[str] | str | None = None,
    timeout: float = 30.0,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """优先通过 SGLang 原生 POST /update_weights_from_disk 零停机热重载，不支持时按自有 PID 安全重启。"""
    # 面对真实远程端点（transport is None）时强制校验目录为合法 HF 权重（或在线态 Repo ID）
    if transport is None and (Path(model_path).exists() or is_offline_mode()):
        if not is_valid_hf_weight_dir(model_path):
            return {
                "ok": False,
                "method": "update_weights_from_disk",
                "elapsed_ms": 0.0,
                "http_status": None,
                "detail": "目标权重目录缺少 config.json 或 *.safetensors，已拦截热重载",
            }

    url = decision_url.rstrip("/") + "/update_weights_from_disk"
    headers = {"content-type": "application/json"}
    if admin_api_key:
        headers["authorization"] = f"Bearer {admin_api_key}"
    payload = {
        "model_path": str(model_path),
        "flush_cache": True,
        "abort_all_requests": False,
        "weight_version": weight_version,
    }
    t0 = time.perf_counter()
    try:
        with httpx.Client(timeout=timeout, trust_env=_should_trust_env(decision_url), transport=transport) as client:
            resp = client.post(url, headers=headers, json=payload)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if resp.status_code == 200:
            body = resp.json() if resp.content else {}
            if isinstance(body, dict) and body.get("success") is False:
                return {
                    "ok": False,
                    "method": "update_weights_from_disk",
                    "elapsed_ms": elapsed_ms,
                    "http_status": 200,
                    "detail": sanitize_error_text(str(body.get("message") or body)),
                }
            return {
                "ok": True,
                "method": "update_weights_from_disk",
                "elapsed_ms": elapsed_ms,
                "http_status": 200,
                "detail": "ok",
            }
        if resp.status_code in (404, 405, 501) and pid_file and restart_cmd:
            return _safe_pid_restart(pid_file, restart_cmd, model_path, decision_url=decision_url)
        return {
            "ok": False,
            "method": "update_weights_from_disk",
            "elapsed_ms": elapsed_ms,
            "http_status": resp.status_code,
            "detail": sanitize_error_text(resp.text[:300]),
        }
    except Exception as exc:  # noqa: BLE001
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "ok": False,
            "method": "update_weights_from_disk",
            "elapsed_ms": elapsed_ms,
            "http_status": None,
            "detail": sanitize_error_text(f"{type(exc).__name__}: {exc}"),
        }


def _build_before_after_diff(before_list: list[dict[str, Any]], after_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
    after_by_id = {row["item_id"]: row for row in after_list}
    diffs: list[dict[str, Any]] = []
    for b in before_list:
        a = after_by_id.get(b["item_id"], {})
        diffs.append(
            {
                "item_id": b["item_id"],
                "workflow": b.get("workflow"),
                "question_id": b.get("question_id"),
                "question_type": b.get("question_type"),
                "gold_answer": b.get("gold_answer"),
                "before_predicted": b.get("predicted"),
                "before_prob": b.get("top_prob"),
                "after_predicted": a.get("predicted"),
                "after_prob": a.get("top_prob"),
                "flipped": b.get("predicted") != a.get("predicted"),
                "aligned_after": a.get("predicted") == b.get("gold_answer") if a.get("predicted") is not None else False,
            }
        )
    return diffs


# ======================================================================
# 5. 端到端流水线编排与 runs.json 原子持久化
# ======================================================================


def run_finetune_pipeline(
    *,
    personal_cases_path: Path,
    anchor_cases_path: Path = DEFAULT_ANCHOR_PATH,
    output_root: Path = DEFAULT_RUNS_ROOT,
    backend: str = "auto",
    base_model_path: str | None = None,
    tiny_model: bool = False,
    num_steps: int = 80,
    anchor_mix_ratio: float = 3.0,
    batch_size: int = 4,
    lr: float | None = None,
    lora_rank: int = 16,
    lora_alpha: int = 32,
    seed: str = "20261217",
    max_anchor_drift: float = 0.03,
    min_personal_gain: float = 0.0,
    decision_url: str | None = None,
    decision_model: str = "Qwen/Qwen3-0.6B",
    decision_api_key: str = "EMPTY",
    admin_api_key: str | None = None,
    hot_reload: bool = False,
    probe_max_ms: float | None = None,
    pid_file: Path | None = None,
    restart_cmd: list[str] | str | None = None,
    corrupt_weights: bool = False,
    force_reload_even_if_quality_fails: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """执行 Spec S3 完整微调、温度烘焙、双门禁验证与可选热重载闭环。"""
    t_total0 = time.perf_counter()
    hw = detect_hardware_strategy()
    prior_store = load_runs_store(output_root)
    prior_active_version = str(prior_store.get("active_version") or "baseline")

    resolved_backend = backend
    if resolved_backend == "auto":
        if hw["torch_available"] and hw["transformers_available"] and (tiny_model or is_valid_hf_weight_dir(base_model_path)):
            resolved_backend = "torch"
        else:
            resolved_backend = "toy"

    personal_rows = load_jsonl_cases(personal_cases_path)
    anchor_rows = load_jsonl_cases(anchor_cases_path)

    p_splits, p_split_meta = split_cases_by_group(personal_rows, seed=seed, anchor_mode=False)
    a_splits, a_split_meta = split_cases_by_group(anchor_rows, seed=seed, anchor_mode=True)

    personal_train = [it for r in p_splits["train"] for it in expand_case_to_items(r)]
    personal_dev = [it for r in p_splits["dev"] for it in expand_case_to_items(r)]
    personal_cal = [it for r in p_splits["calibration"] for it in expand_case_to_items(r)]
    anchor_train = [it for r in a_splits["train"] for it in expand_case_to_items(r)]
    anchor_dev = [it for r in a_splits["dev"] for it in expand_case_to_items(r)]
    anchor_cal = [it for r in a_splits["calibration"] for it in expand_case_to_items(r)]

    run_id = f"gw-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{hashlib.sha256(str(time.time_ns()).encode()).hexdigest()[:6]}"
    candidate_dir = output_root / "runs" / run_id / "candidate_weights"
    candidate_dir.mkdir(parents=True, exist_ok=True)
    seed_int = int(hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8], 16)

    if resolved_backend == "torch":
        train_metrics = _run_torch_lora_finetune(
            base_model_path=base_model_path,
            tiny_model=tiny_model,
            personal_train=personal_train,
            personal_dev=personal_dev,
            personal_cal=personal_cal,
            anchor_train=anchor_train,
            anchor_dev=anchor_dev,
            anchor_cal=anchor_cal,
            candidate_dir=candidate_dir,
            num_steps=num_steps,
            anchor_mix_ratio=anchor_mix_ratio,
            batch_size=batch_size,
            lr=lr if lr is not None else (5e-3 if tiny_model else 1e-4),
            lora_rank=lora_rank,
            lora_alpha=lora_alpha,
            seed=seed_int,
            corrupt_weights=corrupt_weights,
            hardware=hw,
        )
    elif resolved_backend == "toy":
        base_model = ToyDecisionGatewayModel()
        anchor_pre_batches, _ = sample_mixed_steps(
            anchor_train,
            [],
            num_steps=min(40, max(12, len(anchor_train) // 3)),
            anchor_mix_ratio=0.0,
            batch_size=batch_size,
            seed=seed_int + 1,
        )
        base_model.train_batches(anchor_pre_batches, lr=0.45)

        p_dev_lg_before, p_dev_tg = base_model.score_dataset(personal_dev)
        a_dev_lg_before, a_dev_tg = base_model.score_dataset(anchor_dev)
        p_dev_ce_before = round(_mean_soft_ce(p_dev_lg_before, p_dev_tg), 6)
        a_dev_ce_before = round(_mean_soft_ce(a_dev_lg_before, a_dev_tg), 6)

        tuned_model = ToyDecisionGatewayModel(weights=list(base_model.weights))
        mixed_batches, mix_counts = sample_mixed_steps(
            personal_train,
            anchor_train,
            num_steps=num_steps,
            anchor_mix_ratio=anchor_mix_ratio,
            batch_size=batch_size,
            seed=seed_int + 2,
        )
        step_losses = tuned_model.train_batches(mixed_batches, lr=lr if lr is not None else 0.55)
        if corrupt_weights:
            tuned_model.weights = [-w * 4.0 + 3.5 for w in tuned_model.weights]

        cal_items = [*personal_cal, *anchor_cal[: max(4, len(personal_cal) * 3)]]
        cal_lg, cal_tg = tuned_model.score_dataset(cal_items)
        best_temp, cal_ce_before, cal_ce_after = fit_temperature_1d(cal_lg, cal_tg)

        # 将 1/T* 烘焙进权重后，按 T=1.0 真实部署口径重算 dev 指标
        tuned_model.bake_temperature(best_temp)
        p_dev_lg_after, _ = tuned_model.score_dataset(personal_dev)
        a_dev_lg_after, _ = tuned_model.score_dataset(anchor_dev)
        p_dev_ce_after = round(_mean_soft_ce(p_dev_lg_after, p_dev_tg, temperature=1.0), 6)
        a_dev_ce_after = round(_mean_soft_ce(a_dev_lg_after, a_dev_tg, temperature=1.0), 6)

        tuned_model.save(
            candidate_dir,
            temperature=best_temp,
            metadata={"run_id": run_id, "backend": "toy", "temperature": best_temp, "temperature_baked": True},
        )
        train_metrics = {
            "backend": "toy",
            "device": "cpu",
            "temperature_baked": True,
            "mix_counts": mix_counts,
            "step_losses": step_losses,
            "temperature_before": 1.0,
            "temperature_after": best_temp,
            "calibration_ce_before": cal_ce_before,
            "calibration_ce_after": cal_ce_after,
            "personal_dev_ce_before": p_dev_ce_before,
            "personal_dev_ce_after": p_dev_ce_after,
            "anchor_dev_ce_before": a_dev_ce_before,
            "anchor_dev_ce_after": a_dev_ce_after,
        }
    else:
        raise ValueError(f"不支持的 backend: {resolved_backend!r}")

    # 门禁 1：质量门禁（基于烘焙后真实部署权重在 T=1.0 下的指标）
    personal_gain = round(train_metrics["personal_dev_ce_before"] - train_metrics["personal_dev_ce_after"], 6)
    anchor_drift = round(train_metrics["anchor_dev_ce_after"] - train_metrics["anchor_dev_ce_before"], 6)
    quality_reasons: list[str] = []
    if personal_gain <= min_personal_gain:
        quality_reasons.append(
            f"personal_dev_soft_ce 未改善 (before={train_metrics['personal_dev_ce_before']}, after={train_metrics['personal_dev_ce_after']})"
        )
    if anchor_drift > max_anchor_drift:
        quality_reasons.append(
            f"anchor_dev_soft_ce 劣化 +{anchor_drift:.4f} 超出上限 +{max_anchor_drift:.4f} nats"
        )
    quality_gate_passed = len(quality_reasons) == 0

    # 门禁 2 + 热重载 + Before/After 回放 + 失败自动原子回退
    reload_info: dict[str, Any] = {
        "attempted": False,
        "reloaded": False,
        "probe_passed": None,
        "probe_latency_ms": None,
        "probe_reason": None,
        "rollback_performed": False,
        "rollback_ok": None,
        "before_after_replay": [],
    }
    active_version = prior_active_version

    if hot_reload and decision_url and (quality_gate_passed or force_reload_even_if_quality_fails):
        # B2 红线：禁止将 toy 伪权重推送给真实远程 SGLang（仅允许注入 MockTransport 的测试闭环）
        if resolved_backend == "toy" and transport is None:
            reload_info["attempted"] = False
            reload_info["probe_reason"] = (
                "当前为 toy 模拟后端（未配置本地 PENSIEVE_DECISION_MODEL_PATH 或缺少 PyTorch），"
                "已阻止向真实 :30001 推送伪权重。"
            )
        else:
            reload_info["attempted"] = True
            replay_targets = personal_dev[:5]
            before_preds = query_replay_predictions(
                decision_url,
                decision_model,
                replay_targets,
                api_key=decision_api_key,
                transport=transport,
            )
            res = reload_weights_on_gateway(
                decision_url,
                str(candidate_dir),
                weight_version=run_id,
                admin_api_key=admin_api_key,
                pid_file=pid_file,
                restart_cmd=restart_cmd,
                transport=transport,
            )
            reload_info["reload_call"] = res
            if res.get("ok"):
                probe = probe_decision_gateway(
                    decision_url,
                    decision_model,
                    api_key=decision_api_key,
                    max_latency_ms=probe_max_ms,
                    warmup=True,
                    transport=transport,
                )
                reload_info["probe_passed"] = probe["ok"]
                reload_info["probe_latency_ms"] = probe["latency_ms"]
                reload_info["probe_reason"] = sanitize_error_text(probe["reason"])
                if probe["ok"]:
                    reload_info["reloaded"] = True
                    active_version = run_id
                    after_preds = query_replay_predictions(
                        decision_url,
                        decision_model,
                        replay_targets,
                        api_key=decision_api_key,
                        transport=transport,
                    )
                    reload_info["before_after_replay"] = _build_before_after_diff(before_preds, after_preds)
                else:
                    # 协议自检未通过 -> 立刻原子回退到基线权重；若回退亦失败标为 unknown 保持按钮可重试
                    reload_info["rollback_performed"] = True
                    rollback_target = base_model_path or decision_model
                    rb = reload_weights_on_gateway(
                        decision_url,
                        str(rollback_target),
                        weight_version="baseline",
                        admin_api_key=admin_api_key,
                        pid_file=pid_file,
                        restart_cmd=restart_cmd,
                        transport=transport,
                    )
                    reload_info["rollback_ok"] = bool(rb.get("ok"))
                    reload_info["rollback_call"] = rb
                    active_version = "baseline" if rb.get("ok") else "unknown"
            else:
                reload_info["probe_passed"] = False
                reload_info["probe_reason"] = sanitize_error_text(f"热重载接口失败：{res.get('detail')}")

    overall_passed = quality_gate_passed and (reload_info["probe_passed"] is not False)
    status = "deployed" if reload_info["reloaded"] else ("ready" if overall_passed else "rejected_by_gate")
    duration_sec = round(time.perf_counter() - t_total0, 3)

    report: dict[str, Any] = {
        "run_id": run_id,
        "created_at": _now_iso(),
        "status": status,
        "active_version": active_version,
        "duration_seconds": duration_sec,
        "hardware": hw,
        "personal_split": p_split_meta,
        "anchor_split": a_split_meta,
        "training": {
            "backend": train_metrics["backend"],
            "device": train_metrics["device"],
            "num_steps": num_steps,
            "anchor_mix_ratio": anchor_mix_ratio,
            "mix_counts": train_metrics["mix_counts"],
            "loss_start": train_metrics["step_losses"][0] if train_metrics["step_losses"] else None,
            "loss_end": train_metrics["step_losses"][-1] if train_metrics["step_losses"] else None,
            "temperature_before": train_metrics["temperature_before"],
            "temperature_after": train_metrics["temperature_after"],
            "temperature_baked": bool(train_metrics.get("temperature_baked")),
            "calibration_ce_before": train_metrics["calibration_ce_before"],
            "calibration_ce_after": train_metrics["calibration_ce_after"],
            **{
                k: train_metrics[k]
                for k in (
                    "lora_layers",
                    "effective_lora_rank",
                    "gradient_checkpointing",
                    "cuda_cache_released",
                    "peak_cuda_allocated_mib",
                    "peak_cuda_reserved_mib",
                )
                if k in train_metrics
            },
        },
        "gates": {
            "quality_passed": quality_gate_passed,
            "quality_reasons": quality_reasons,
            "personal_dev_ce_before": train_metrics["personal_dev_ce_before"],
            "personal_dev_ce_after": train_metrics["personal_dev_ce_after"],
            "personal_dev_gain": personal_gain,
            "anchor_dev_ce_before": train_metrics["anchor_dev_ce_before"],
            "anchor_dev_ce_after": train_metrics["anchor_dev_ce_after"],
            "anchor_dev_drift": anchor_drift,
            "max_anchor_drift": max_anchor_drift,
            "probe_passed": reload_info["probe_passed"],
            "probe_latency_ms": reload_info["probe_latency_ms"],
            "probe_reason": reload_info["probe_reason"],
            "overall_passed": overall_passed,
        },
        "reload": reload_info,
        # 本地路径仅写 runs.json（Git 已忽略），绝不回传进 SQLite、便携备份或 API 响应
        "local_candidate_dir": str(candidate_dir),
    }

    _append_run_record(output_root, report, base_model_path=base_model_path or decision_model)
    return report


def rollback_decision_gateway(
    *,
    output_root: Path = DEFAULT_RUNS_ROOT,
    decision_url: str,
    decision_model: str = "Qwen/Qwen3-0.6B",
    base_model_path: str | None = None,
    decision_api_key: str = "EMPTY",
    admin_api_key: str | None = None,
    probe_max_ms: float | None = None,
    pid_file: Path | None = None,
    restart_cmd: list[str] | str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """一键原子回退 :30001 至初始通用基线模型并执行协议自检。"""
    target_path = base_model_path or decision_model
    if transport is None and is_offline_mode() and not is_valid_hf_weight_dir(target_path):
        record = {
            "action": "rollback",
            "ok": False,
            "active_version": load_runs_store(output_root).get("active_version", "unknown"),
            "rolled_back_at": _now_iso(),
            "reload": {"ok": False, "detail": "离线回退缺少有效的本地基线权重目录（请配置 PENSIEVE_DECISION_MODEL_PATH）"},
            "probe": {"ok": False, "latency_ms": None, "reason": "离线回退缺少有效的本地基线权重目录（请配置 PENSIEVE_DECISION_MODEL_PATH）"},
        }
        return record

    res = reload_weights_on_gateway(
        decision_url,
        str(target_path),
        weight_version="baseline",
        admin_api_key=admin_api_key,
        pid_file=pid_file,
        restart_cmd=restart_cmd,
        transport=transport,
    )
    probe = (
        probe_decision_gateway(
            decision_url,
            decision_model,
            api_key=decision_api_key,
            max_latency_ms=probe_max_ms,
            warmup=True,
            transport=transport,
        )
        if res.get("ok")
        else {"ok": False, "latency_ms": None, "reason": sanitize_error_text(str(res.get("detail")))}
    )
    ok = bool(res.get("ok") and probe.get("ok"))
    record = {
        "action": "rollback",
        "ok": ok,
        "active_version": "baseline" if ok else "unknown",
        "rolled_back_at": _now_iso(),
        "reload": res,
        "probe": probe,
    }
    state = load_runs_store(output_root)
    state["active_version"] = "baseline" if ok else "unknown"
    state["last_rollback"] = record
    _write_runs_store(output_root, state)
    return record


def load_runs_store(output_root: Path = DEFAULT_RUNS_ROOT) -> dict[str, Any]:
    runs_file = output_root / "runs.json"
    if not runs_file.is_file():
        return {"active_version": "baseline", "base_model": None, "runs": [], "last_rollback": None}
    try:
        data = json.loads(runs_file.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("active_version", "baseline")
            data.setdefault("runs", [])
            return data
    except Exception:
        pass
    return {"active_version": "baseline", "base_model": None, "runs": [], "last_rollback": None}


def _write_runs_store(output_root: Path, state: dict[str, Any]) -> None:
    """原子写入 runs.json（同目录临时文件 + os.replace），防止并发读取读到截断 JSON。"""
    output_root.mkdir(parents=True, exist_ok=True)
    runs_file = output_root / "runs.json"
    content = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".runs-", suffix=".tmp", dir=str(output_root))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, runs_file)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _append_run_record(output_root: Path, report: dict[str, Any], *, base_model_path: str) -> None:
    state = load_runs_store(output_root)
    state["base_model"] = base_model_path
    state["active_version"] = report["active_version"]
    runs = list(state.get("runs") or [])
    runs.insert(0, report)
    state["runs"] = runs[:20]
    _write_runs_store(output_root, state)


def main() -> None:
    parser = argparse.ArgumentParser(description="Pensieve 0.6B 认知决策网关微调、校准与热重载工具")
    parser.add_argument("--personal-cases", type=Path, help="合流导出的个人 agentjev_cases.jsonl")
    parser.add_argument("--anchor-cases", type=Path, default=DEFAULT_ANCHOR_PATH, help="通用锚定基线集 JSONL")
    parser.add_argument("--output-root", type=Path, default=DEFAULT_RUNS_ROOT, help="本地产物与运行日志目录（Git 已忽略）")
    parser.add_argument("--backend", choices=("auto", "toy", "torch"), default="auto")
    parser.add_argument("--base-model-path", default=os.environ.get("PENSIEVE_DECISION_MODEL_PATH"))
    parser.add_argument("--tiny-model", action="store_true", help="torch 后端下构建内存微型因果模型用于无权重闭环测试")
    parser.add_argument("--steps", type=int, default=80)
    parser.add_argument("--anchor-mix-ratio", type=float, default=3.0)
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--lr", type=float, default=None)
    parser.add_argument("--lora-rank", type=int, default=16)
    parser.add_argument("--lora-alpha", type=int, default=32)
    parser.add_argument("--seed", default="20261217")
    parser.add_argument("--max-anchor-drift", type=float, default=0.03)
    parser.add_argument("--decision-url", default=os.environ.get("PENSIEVE_DECISION_BASE_URL"))
    parser.add_argument("--decision-model", default=os.environ.get("PENSIEVE_DECISION_MODEL", "Qwen/Qwen3-0.6B"))
    parser.add_argument("--decision-api-key", default=os.environ.get("PENSIEVE_DECISION_API_KEY", "EMPTY"))
    parser.add_argument("--admin-api-key", default=os.environ.get("PENSIEVE_SGLANG_ADMIN_API_KEY"))
    parser.add_argument("--hot-reload", action="store_true")
    parser.add_argument("--probe-max-ms", type=float, default=None)
    parser.add_argument("--rollback", action="store_true", help="原子回退 :30001 至基线模型")
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args()

    if args.rollback:
        if not args.decision_url:
            raise SystemExit("--rollback 需要指定 --decision-url（或 PENSIEVE_DECISION_BASE_URL）")
        res = rollback_decision_gateway(
            output_root=args.output_root,
            decision_url=args.decision_url,
            decision_model=args.decision_model,
            base_model_path=args.base_model_path,
            decision_api_key=args.decision_api_key,
            admin_api_key=args.admin_api_key,
            probe_max_ms=args.probe_max_ms,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if not res["ok"]:
            sys.exit(1)
        return

    if not args.personal_cases:
        raise SystemExit("需要指定 --personal-cases 路径（或使用 --rollback）")

    report = run_finetune_pipeline(
        personal_cases_path=args.personal_cases,
        anchor_cases_path=args.anchor_cases,
        output_root=args.output_root,
        backend=args.backend,
        base_model_path=args.base_model_path,
        tiny_model=args.tiny_model,
        num_steps=args.steps,
        anchor_mix_ratio=args.anchor_mix_ratio,
        batch_size=args.batch_size,
        lr=args.lr,
        lora_rank=args.lora_rank,
        lora_alpha=args.lora_alpha,
        seed=args.seed,
        max_anchor_drift=args.max_anchor_drift,
        decision_url=args.decision_url,
        decision_model=args.decision_model,
        decision_api_key=args.decision_api_key,
        admin_api_key=args.admin_api_key,
        hot_reload=args.hot_reload,
        probe_max_ms=args.probe_max_ms,
    )
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report["gates"]["overall_passed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
