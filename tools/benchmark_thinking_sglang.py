"""Pensieve × SGLang 思考图谱压测、并发阶梯、消融对比台与 PyTorch Profiler 火焰图判读工具（Track A-2 / 阶段 2B）。

支持 5 个子命令：
1. replay         ：双端口回放 seed/thinking_benchmark_replay.jsonl（:30001 门控/旁路 + :30000 流式 XGrammar + TPOT + 首条冷编译/后续热 TTFT + /metrics 快照 + --concurrency-sweep 并发阶梯 + 可选 /start_profile 抓包）
2. export-openai  ：将回放集编译为 `sglang.benchmark.serving --dataset-name openai` 原生 JSONL（自动适配 Qwen3/Qwen4 与 node_diverge）
3. serving        ：一键驱动 `python -m sglang.benchmark.serving` 与 `SGLANG_TORCH_PROFILER_DIR` 抓包（支持 --dry-run）
4. analyze-trace  ：零依赖解析 Chrome / Perfetto Trace (.trace.json / .trace.json.gz)，量化 GPU 利用率、CPU 调度空泡占比与 XGrammar/Scheduler 热点
5. compare        ：输入 Baseline 与 Candidate 报告（JSON 或目录），输出标准 Markdown 消融对比表并执行硬性语义无损回归门禁
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.memory.sidecar_rag import SidecarCandidate
from server.thinking_graph import (
    DecisionGateClient,
    NdjsonGraphOpParser,
    ThinkingStreamClient,
    VALID_THINKING_TOPOLOGIES,
    _should_trust_env,
    analyze_body_deletion,
    build_divergence_response_format,
    build_node_divergence_messages,
    build_prefix_aligned_messages,
    normalize_graph_state,
    sanitize_thinking_input,
    select_reasoning_profile,
)

DEFAULT_DATASET = ROOT / "seed" / "thinking_benchmark_replay.jsonl"

_XGRAMMAR_KEYWORDS = (
    "xgrammar",
    "grammar",
    "bitmask",
    "fsm",
    "guided",
    "constrained",
    "json_schema",
    "apply_token_bitmask",
    "accept_token",
    "fill_next_token_bitmask",
)
_SCHEDULER_KEYWORDS = (
    "scheduler",
    "get_next_batch",
    "prepare_for_extend",
    "prepare_for_decode",
    "radix",
    "match_prefix",
    "tokenize",
    "detokenize",
    "sample",
)
_PROM_LINE_RE = re.compile(
    r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?|NaN|\+Inf|-Inf)(?:\s+\d+)?$"
)
_MAX_TOTAL_TOKENS_LOG_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"max_total_num_tokens\s*[=:]\s*(\d+)", re.IGNORECASE),
    re.compile(r"max_total_tokens\s*[=:]\s*(\d+)", re.IGNORECASE),
    re.compile(r"#max-total-token[s]?\s*[=:]\s*(\d+)", re.IGNORECASE),
    re.compile(r'"max_total_num_tokens"\s*:\s*(\d+)'),
)


def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    rank = (len(ordered) - 1) * max(0.0, min(100.0, p)) / 100.0
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return round(ordered[lo], 2)
    val = ordered[lo] + (ordered[hi] - ordered[lo]) * (rank - lo)
    return round(val, 2)


def summarize_ms(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "mean_ms": None, "p50_ms": None, "p95_ms": None, "p99_ms": None, "max_ms": None}
    return {
        "count": len(values),
        "mean_ms": round(sum(values) / len(values), 2),
        "p50_ms": percentile(values, 50),
        "p95_ms": percentile(values, 95),
        "p99_ms": percentile(values, 99),
        "max_ms": round(max(values), 2),
    }


def parse_concurrency_sweep(raw: str) -> list[int]:
    """解析逗号分隔并发阶梯（如 '1,4,8'），去重并保留正整数顺序。"""
    levels: list[int] = []
    for part in (raw or "").split(","):
        token = part.strip()
        if not token:
            continue
        val = int(token)
        if val <= 0:
            raise ValueError(f"并发度必须为正整数：{val}")
        if val not in levels:
            levels.append(val)
    if not levels:
        raise ValueError("并发阶梯不能为空（示例：--concurrency-sweep 1,4,8）")
    return levels


def load_replay_cases(
    dataset_path: Path,
    *,
    categories: set[str] | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for raw in dataset_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        item = json.loads(line)
        if categories and item.get("category") not in categories:
            continue
        rows.append(item)
        if limit is not None and len(rows) >= limit:
            break
    return rows


def _server_root(base_url: str) -> str:
    cleaned = base_url.rstrip("/")
    if cleaned.endswith("/v1"):
        return cleaned[:-3]
    return cleaned


def _extract_schema_name(payload: dict[str, Any]) -> str | None:
    rf = payload.get("response_format")
    if isinstance(rf, dict):
        js = rf.get("json_schema")
        if isinstance(js, dict) and isinstance(js.get("name"), str):
            return js["name"]
    return None


def build_case_messages_and_payload(
    case: dict[str, Any],
    *,
    model: str,
    structured_output: bool = True,
    gate_decision: Any = None,
    effort_override: str | None = None,
    stream: bool = True,
) -> tuple[list[dict[str, str]], dict[str, Any], bool]:
    """按线上 thinking.py / thinking_service.py 完全同构逻辑构造单条回放用例（含主思考流与 node_diverge）。"""
    body = str(case.get("body") or "")
    prev_body = str(case.get("prev_body") or "")
    current_graph = normalize_graph_state(case.get("current_graph"))
    ancestor_chain = list(case.get("ancestor_chain") or [])
    profile_snapshot = ""
    if ancestor_chain and isinstance(ancestor_chain[0], dict):
        profile_snapshot = str(ancestor_chain[0].get("profile_snapshot") or "").strip()

    stream_client = ThinkingStreamClient(base_url="http://127.0.0.1:30000/v1", model=model)

    # 专项分支：自由节点定向发散（node_diverge）
    is_diverge = case.get("category") == "node_diverge" or isinstance(case.get("diverge"), dict)
    if is_diverge:
        div = case.get("diverge") if isinstance(case.get("diverge"), dict) else {}
        mode = str(div.get("mode") or "drill_down")
        auto_commit = bool(div.get("auto_commit", False))
        target_node_id = str(div.get("target_node_id") or "")
        if effort_override:
            if effort_override == "xhigh":
                profile = select_reasoning_profile(5, 0.40, allow_xhigh=True)
            else:
                effort_to_comp = {"off": 1, "low": 3, "high": 5}
                profile = select_reasoning_profile(effort_to_comp.get(effort_override, 3), 0.90)
        elif mode == "free_prompt" and auto_commit:
            profile = select_reasoning_profile(2, 0.90)
        elif mode in ("challenge", "broad_explore"):
            profile = select_reasoning_profile(5, 0.72)
        else:
            profile = select_reasoning_profile(3, 0.88)

        messages = build_node_divergence_messages(
            graph=current_graph,
            target_node_id=target_node_id,
            mode=mode,  # type: ignore[arg-type]
            user_prompt=str(div.get("user_prompt") or ""),
            profile_snapshot=profile_snapshot,
            reference_summaries=div.get("reference_summaries") or None,
            reference_chunks=div.get("reference_chunks") or None,
        )
        payload = stream_client.build_request_payload(
            messages=messages,
            profile=profile,
            allow_remove=False,
            structured_output=False,
        )
        payload["max_tokens"] = max(int(payload.get("max_tokens") or 1024), 2048)
        if structured_output:
            payload["response_format"] = build_divergence_response_format(max_items=8)
        payload["stream"] = stream
        if stream:
            payload["stream_options"] = {"include_usage": True}
        return messages, payload, False

    sanitized_body, ambient_meta = sanitize_thinking_input(body)
    deletion = analyze_body_deletion(prev_body, body)
    allow_remove = bool(current_graph["nodes"]) and deletion.is_significant

    resolved_topology: str | None = None
    if gate_decision is not None:
        profile = gate_decision.profile
        thinking_move = gate_decision.thinking_move
        entry_mode = gate_decision.entry_mode
        resolved_topology = getattr(gate_decision, "resolved_topology", None)
    else:
        complexity = int(case.get("expected_complexity") or 3)
        profile = select_reasoning_profile(complexity, 0.90)
        if effort_override:
            if effort_override == "xhigh":
                profile = select_reasoning_profile(5, 0.40, allow_xhigh=True)
            else:
                effort_to_comp = {"off": 1, "low": 3, "high": 5}
                profile = select_reasoning_profile(effort_to_comp.get(effort_override, complexity), 0.90)
        thinking_move = "weighing" if complexity >= 4 else ("branching" if complexity == 3 else "framing")
        entry_mode = "decision" if complexity >= 3 else "daily_plan"
        cand_topo = case.get("expected_topology")
        if isinstance(cand_topo, str) and cand_topo in VALID_THINKING_TOPOLOGIES:
            resolved_topology = cand_topo

    messages = build_prefix_aligned_messages(
        ancestor_chain,
        current_body=sanitized_body,
        current_graph=current_graph,
        thinking_move=thinking_move,
        entry_mode=entry_mode,
        topology=resolved_topology,  # type: ignore[arg-type]
        deleted_text=deletion.deleted_text if allow_remove else "",
        profile_snapshot=profile_snapshot,
        ambient_meta=ambient_meta or None,
    )
    payload = stream_client.build_request_payload(
        messages=messages,
        profile=profile,
        allow_remove=allow_remove,
        structured_output=structured_output,
    )
    payload["stream"] = stream
    if stream:
        payload["stream_options"] = {"include_usage": True}
    return messages, payload, allow_remove


def export_openai_dataset(
    dataset_path: Path,
    output_path: Path | None,
    *,
    model: str,
    structured_output: bool = True,
    categories: set[str] | None = None,
    limit: int | None = None,
    only_updatable: bool = True,
    write_file: bool = True,
) -> dict[str, Any]:
    """导出可供 `sglang.benchmark.serving --dataset-name openai` 消费的 JSONL（先过滤再截断 limit）。"""
    all_cases = load_replay_cases(dataset_path, categories=categories, limit=None)
    filtered = [c for c in all_cases if not (only_updatable and c.get("expected_should_update") is False)]
    selected = filtered[:limit] if limit is not None else filtered
    exported: list[dict[str, Any]] = []
    for case in selected:
        _, payload, _ = build_case_messages_and_payload(
            case,
            model=model,
            structured_output=structured_output,
            stream=True,
        )
        row: dict[str, Any] = {
            "messages": payload["messages"],
            "max_tokens": payload.get("max_tokens", 1024),
            "temperature": payload.get("temperature", 0.6),
            "top_p": payload.get("top_p", 0.95),
        }
        if "response_format" in payload:
            row["response_format"] = payload["response_format"]
        if "chat_template_kwargs" in payload:
            row["chat_template_kwargs"] = payload["chat_template_kwargs"]
        if "reasoning_effort" in payload:
            row["reasoning_effort"] = payload["reasoning_effort"]
        if "custom_params" in payload:
            row["custom_params"] = payload["custom_params"]
        exported.append(row)

    if write_file and output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in exported),
            encoding="utf-8",
        )
    return {
        "input_cases": len(all_cases),
        "eligible_cases": len(filtered),
        "exported_requests": len(exported),
        "output_path": str(output_path) if output_path is not None else None,
        "model": model,
        "structured_output": structured_output,
    }


# ---------------------------------------------------------------------------
# Prometheus /metrics、启动日志 max_total_tokens 与 GPU 显存水位采集
# ---------------------------------------------------------------------------


def parse_prometheus_metrics(text: str) -> dict[str, Any]:
    """解析 SGLang `/metrics` Prometheus 文本，提取 cache_hit_rate、KV Cache 使用率与核心计数器。"""
    samples_by_name: dict[str, list[float]] = defaultdict(list)
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = _PROM_LINE_RE.match(line)
        if not m:
            continue
        metric_name, _labels, val_str = m.group(1), m.group(2), m.group(3)
        try:
            val = float(val_str)
        except ValueError:
            continue
        if not math.isfinite(val):
            continue
        samples_by_name[metric_name].append(val)

    def _first_match(*candidates: str, agg: str = "mean") -> float | None:
        for cand in candidates:
            vals = samples_by_name.get(cand)
            if vals:
                res = sum(vals) if agg == "sum" else (sum(vals) / len(vals))
                return round(res, 6)
        # 仅兼容已知命名空间前缀（sglang:<short> / sglang_<short> / 裸名 <short>），避免 max_token_usage 等后缀误匹配
        for cand in candidates:
            short = cand.split(":")[-1]
            allowed_aliases = (short, f"sglang:{short}", f"sglang_{short}")
            for alias in allowed_aliases:
                vals = samples_by_name.get(alias)
                if vals:
                    res = sum(vals) if agg == "sum" else (sum(vals) / len(vals))
                    return round(res, 6)
        return None

    cached_tot = _first_match("sglang:cached_tokens_total", "cached_tokens_total", agg="sum")
    prompt_tot = _first_match("sglang:prompt_tokens_total", "prompt_tokens_total", agg="sum")
    cache_hit_rate = _first_match("sglang:cache_hit_rate", "cache_hit_rate")
    if cache_hit_rate is None and cached_tot is not None and prompt_tot is not None and prompt_tot > 0:
        cache_hit_rate = round(cached_tot / prompt_tot, 6)

    kv_cache_usage = _first_match(
        "sglang:token_usage",
        "sglang:kv_cache_usage",
        "sglang:gpu_cache_usage_perc",
        "token_usage",
        "kv_cache_usage",
    )
    num_used_tokens = _first_match("sglang:num_used_tokens", "num_used_tokens", agg="sum")
    max_total_num_tokens = _first_match("sglang:max_total_num_tokens", "max_total_num_tokens", agg="sum")
    num_running_reqs = _first_match("sglang:num_running_reqs", "num_running_reqs", agg="sum")
    num_queue_reqs = _first_match("sglang:num_queue_reqs", "num_queue_reqs", agg="sum")
    gen_throughput = _first_match("sglang:gen_throughput", "gen_throughput", agg="sum")

    raw_gauges = {
        k: round(sum(v) / len(v), 6)
        for k, v in sorted(samples_by_name.items())
        if not k.endswith(("_bucket", "_created"))
    }
    return {
        "metric_families_parsed": len(samples_by_name),
        "cache_hit_rate": cache_hit_rate,
        "cached_tokens_total": cached_tot,
        "prompt_tokens_total": prompt_tot,
        "kv_cache_usage": kv_cache_usage,
        "num_used_tokens": int(round(num_used_tokens)) if num_used_tokens is not None else None,
        "max_total_num_tokens": int(round(max_total_num_tokens)) if max_total_num_tokens is not None else None,
        "num_running_reqs": num_running_reqs,
        "num_queue_reqs": num_queue_reqs,
        "gen_throughput": gen_throughput,
        "raw_gauges": dict(list(raw_gauges.items())[:40]),
    }


async def fetch_sglang_metrics_snapshot(
    client: httpx.AsyncClient,
    server_root: str,
) -> dict[str, Any]:
    """安全抓取 SGLang `/metrics` 快照；未开启 `--enable-metrics` 或端点不可达时优雅降级。"""
    url = f"{server_root.rstrip('/')}/metrics"
    try:
        resp = await client.get(url)
    except Exception as exc:  # noqa: BLE001
        return {
            "available": False,
            "http_status": None,
            "reason": f"unreachable ({type(exc).__name__}: {exc})",
            "cache_hit_rate": None,
            "kv_cache_usage": None,
        }
    if resp.status_code == 404:
        return {
            "available": False,
            "http_status": 404,
            "reason": "metrics_not_enabled (HTTP 404; launch SGLang with --enable-metrics to expose /metrics)",
            "cache_hit_rate": None,
            "kv_cache_usage": None,
        }
    if resp.status_code >= 400:
        return {
            "available": False,
            "http_status": resp.status_code,
            "reason": f"http_{resp.status_code}",
            "cache_hit_rate": None,
            "kv_cache_usage": None,
        }
    parsed = parse_prometheus_metrics(resp.text)
    if parsed["metric_families_parsed"] == 0:
        return {
            "available": False,
            "http_status": resp.status_code,
            "reason": "empty_or_non_prometheus_payload",
            "cache_hit_rate": None,
            "kv_cache_usage": None,
        }
    return {
        "available": True,
        "http_status": resp.status_code,
        "reason": None,
        **parsed,
    }


async def fetch_sglang_server_token_capacity(
    client: httpx.AsyncClient,
    server_root: str,
    *,
    admin_api_key: str | None = None,
) -> int | None:
    """尝试从 SGLang `/get_server_info` 提取 KV 池 `max_total_num_tokens`（不可达时返回 None）。"""
    headers: dict[str, str] = {}
    if admin_api_key:
        headers["authorization"] = f"Bearer {admin_api_key}"
    try:
        resp = await client.get(f"{server_root.rstrip('/')}/get_server_info", headers=headers)
        if resp.status_code >= 400:
            return None
        data = resp.json()
        if not isinstance(data, dict):
            return None
        for key in ("max_total_num_tokens", "max_total_tokens"):
            val = data.get(key)
            if isinstance(val, int) and val > 0:
                return val
        states = data.get("internal_states")
        if isinstance(states, list):
            for st in states:
                if isinstance(st, dict):
                    for key in ("max_total_num_tokens", "max_total_tokens"):
                        val = st.get(key)
                        if isinstance(val, int) and val > 0:
                            return val
    except Exception:  # noqa: BLE001
        return None
    return None


def extract_max_total_tokens_from_log(log_path: Path | None) -> dict[str, Any]:
    """从 SGLang 启动日志文件提取最后一次打印的 `max_total_num_tokens` / `max_total_tokens`。"""
    if log_path is None:
        return {"max_total_tokens": None, "source": None, "reason": "no_log_path_provided"}
    if not log_path.is_file():
        return {"max_total_tokens": None, "source": None, "reason": f"log_not_found:{log_path.name}"}
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"max_total_tokens": None, "source": None, "reason": f"log_read_error:{type(exc).__name__}"}
    best_pos = -1
    last_hit: int | None = None
    for pat in _MAX_TOTAL_TOKENS_LOG_PATTERNS:
        for m in pat.finditer(text):
            val = int(m.group(1))
            if val > 0 and m.start() >= best_pos:
                best_pos = m.start()
                last_hit = val
    if last_hit is not None:
        return {"max_total_tokens": last_hit, "source": f"log:{log_path.name}", "reason": None}
    return {"max_total_tokens": None, "source": None, "reason": "pattern_not_found_in_log"}


def parse_gpu_vram_output(tool_name: str, stdout: str) -> dict[str, Any]:
    """纯函数解析 nvidia-smi / rocm-smi / amd-smi 显存输出，统一换算为 MiB 与使用率。"""
    clean = (stdout or "").strip()
    if not clean:
        return {"available": False, "tool": tool_name, "reason": "empty_output"}

    if tool_name == "nvidia-smi":
        first = clean.splitlines()[0]
        parts = [p.strip() for p in first.split(",")]
        if len(parts) >= 3:
            try:
                name = parts[0]
                used_mib = float(re.sub(r"[^0-9.]", "", parts[1]))
                total_mib = float(re.sub(r"[^0-9.]", "", parts[2]))
                free_mib = (
                    float(re.sub(r"[^0-9.]", "", parts[3]))
                    if len(parts) >= 4 and re.sub(r"[^0-9.]", "", parts[3])
                    else max(0.0, total_mib - used_mib)
                )
                return {
                    "available": True,
                    "tool": "nvidia-smi",
                    "device_name": name,
                    "used_mib": round(used_mib, 1),
                    "total_mib": round(total_mib, 1),
                    "free_mib": round(free_mib, 1),
                    "used_pct": round((used_mib / total_mib) * 100.0, 2) if total_mib > 0 else None,
                }
            except ValueError:
                pass
        return {"available": False, "tool": "nvidia-smi", "reason": "unrecognized_csv_format"}

    if tool_name in ("rocm-smi", "amd-smi"):
        try:
            data = json.loads(clean)
        except json.JSONDecodeError:
            data = None

        if isinstance(data, dict):
            # rocm-smi --showmeminfo vram --json: {"card0": {"VRAM Total Memory (B)": "51522895872", "VRAM Total Used Memory (B)": "..."}}
            for card_key, card_val in data.items():
                if not isinstance(card_val, dict):
                    continue
                tot_b: float | None = None
                used_b: float | None = None
                for k, v in card_val.items():
                    kl = k.lower()
                    try:
                        num_v = float(str(v).strip())
                    except (ValueError, TypeError):
                        continue
                    if "vram" in kl and "total" in kl and "used" not in kl:
                        tot_b = num_v
                    elif "vram" in kl and "used" in kl:
                        used_b = num_v
                if tot_b and tot_b > 0 and used_b is not None:
                    used_mib = used_b / (1024.0 * 1024.0)
                    total_mib = tot_b / (1024.0 * 1024.0)
                    return {
                        "available": True,
                        "tool": tool_name,
                        "device_name": card_key,
                        "used_mib": round(used_mib, 1),
                        "total_mib": round(total_mib, 1),
                        "free_mib": round(max(0.0, total_mib - used_mib), 1),
                        "used_pct": round((used_mib / total_mib) * 100.0, 2),
                    }
        elif isinstance(data, list) and data:
            # amd-smi metric --mem-usage --json: [{"gpu": 0, "mem_usage": {"total_vram": {"value": 49152, "unit": "MB"}, "used_vram": {"value": 36200, "unit": "MB"}}}]
            first_gpu = data[0] if isinstance(data[0], dict) else {}
            mem = first_gpu.get("mem_usage") or first_gpu.get("vram") or first_gpu
            if isinstance(mem, dict):
                def _to_mib(entry: Any) -> float | None:
                    if isinstance(entry, (int, float)):
                        return float(entry)
                    if isinstance(entry, dict) and isinstance(entry.get("value"), (int, float)):
                        val = float(entry["value"])
                        unit = str(entry.get("unit") or "MB").upper()
                        if "GB" in unit or "GIB" in unit:
                            return val * 1024.0
                        if "KB" in unit or "KIB" in unit:
                            return val / 1024.0
                        if unit == "B" or "BYTE" in unit:
                            return val / (1024.0 * 1024.0)
                        return val
                    return None

                total_mib_v = _to_mib(mem.get("total_vram") or mem.get("total"))
                used_mib_v = _to_mib(mem.get("used_vram") or mem.get("used"))
                if total_mib_v and total_mib_v > 0 and used_mib_v is not None:
                    asic_info = first_gpu.get("asic") if isinstance(first_gpu.get("asic"), dict) else {}
                    return {
                        "available": True,
                        "tool": tool_name,
                        "device_name": str(asic_info.get("market_name") or f"gpu{first_gpu.get('gpu', 0)}"),
                        "used_mib": round(used_mib_v, 1),
                        "total_mib": round(total_mib_v, 1),
                        "free_mib": round(max(0.0, total_mib_v - used_mib_v), 1),
                        "used_pct": round((used_mib_v / total_mib_v) * 100.0, 2),
                    }
        return {"available": False, "tool": tool_name, "reason": "unrecognized_rocm_json"}

    return {"available": False, "tool": tool_name, "reason": "unsupported_tool"}


def collect_gpu_vram_snapshot() -> dict[str, Any]:
    """探测本机 GPU 显存水位（依次尝试 rocm-smi / amd-smi / nvidia-smi；无本地 GPU 时优雅返回不可用）。"""
    probes: list[tuple[str, list[str]]] = [
        ("amd-smi", ["amd-smi", "metric", "--mem-usage", "--json"]),
        ("rocm-smi", ["rocm-smi", "--showmeminfo", "vram", "--json"]),
        (
            "nvidia-smi",
            [
                "nvidia-smi",
                "--query-gpu=name,memory.used,memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ],
        ),
    ]
    for tool_name, cmd in probes:
        if not shutil.which(cmd[0]):
            continue
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=4.0,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                parsed = parse_gpu_vram_output(tool_name, proc.stdout)
                if parsed.get("available"):
                    return parsed
        except Exception:  # noqa: BLE001
            continue
    return {"available": False, "tool": None, "reason": "no_local_gpu_smi_available"}


async def _post_control(
    client: httpx.AsyncClient,
    url: str,
    payload: dict[str, Any] | None = None,
    *,
    admin_api_key: str | None = None,
) -> tuple[bool, int | None, str]:
    headers: dict[str, str] = {}
    if admin_api_key:
        headers["authorization"] = f"Bearer {admin_api_key}"
    try:
        resp = (
            await client.post(url, json=payload, headers=headers)
            if payload is not None
            else await client.post(url, headers=headers)
        )
        return resp.status_code < 400, resp.status_code, resp.text[:300]
    except Exception as exc:  # noqa: BLE001
        return False, None, f"{type(exc).__name__}: {exc}"


def _count_raw_quotes_in_output(full_content: str) -> int:
    """统计模型原始 JSON 输出中声称带有非空 quote 的节点操作数（用于与 Unicode 精确校验通过数对照）。"""
    if not full_content:
        return 0
    raw_ops: list[Any] = []
    try:
        parsed = json.loads(full_content)
        if isinstance(parsed, dict) and isinstance(parsed.get("ops"), list):
            raw_ops = parsed["ops"]
    except json.JSONDecodeError:
        for ln in full_content.splitlines():
            s = ln.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    raw_ops.append(obj)
            except json.JSONDecodeError:
                continue

    count = 0
    for item in raw_ops:
        if not isinstance(item, dict) or item.get("op") != "upsert_node":
            continue
        q = item.get("quote")
        if isinstance(q, str) and q.strip():
            count += 1
            continue
        ev = item.get("evidence")
        if isinstance(ev, dict) and isinstance(ev.get("quote"), str) and ev["quote"].strip():
            count += 1
        elif isinstance(ev, str) and ev.strip():
            count += 1
    return count


def _verify_op_unicode_slice(
    op: dict[str, Any],
    *,
    body: str,
    reference_docs: dict[str, str] | None = None,
) -> bool:
    """严格复核已解析 op 的 evidence 是否满足半开区间 Unicode code point 逐字恒等 `raw[start:end] == quote`。"""
    ev = op.get("evidence")
    if not isinstance(ev, dict):
        return False
    start = ev.get("start")
    end = ev.get("end")
    quote_str = ev.get("quote")
    if not (type(start) is int and type(end) is int and isinstance(quote_str, str) and quote_str and 0 <= start < end):
        return False
    if ev.get("source_type") == "inbox_doc":
        src_id = str(ev.get("source_id") or "")
        doc_text = (reference_docs or {}).get(src_id, "")
        return end <= len(doc_text) and doc_text[start:end] == quote_str
    return end <= len(body) and body[start:end] == quote_str


async def _run_single_main_stream(
    client: httpx.AsyncClient,
    *,
    main_base_url: str,
    api_key: str,
    case: dict[str, Any],
    model: str,
    structured_output: bool,
    gate_decision: Any = None,
    effort_override: str | None = None,
    dispatch_seq: int = 0,
) -> dict[str, Any]:
    """直接以 SSE 流式请求 :30000/v1/chat/completions，精确统计 TTFT、TPOT、First-Op、JSON 合规率、卡片类型分布与 quote 切片率。"""
    _, payload, _allow_remove = build_case_messages_and_payload(
        case,
        model=model,
        structured_output=structured_output,
        gate_decision=gate_decision,
        effort_override=effort_override,
        stream=True,
    )
    schema_name = _extract_schema_name(payload)
    body = str(case.get("body") or "")
    is_diverge = case.get("category") == "node_diverge" or isinstance(case.get("diverge"), dict)
    div_cfg = case.get("diverge") if isinstance(case.get("diverge"), dict) else {}
    raw_ref_docs = div_cfg.get("reference_docs")
    reference_docs = {str(k): str(v) for k, v in raw_ref_docs.items()} if isinstance(raw_ref_docs, dict) and raw_ref_docs else None
    default_origin = "ai_diverged" if is_diverge else None
    default_stage = ("committed" if div_cfg.get("auto_commit") else "candidate") if is_diverge else None

    headers = {"content-type": "application/json"}
    if api_key:
        headers["authorization"] = f"Bearer {api_key}"

    started = time.perf_counter()
    ttft_ms: float | None = None
    first_content_ms: float | None = None
    first_op_ms: float | None = None
    validated_ops: list[dict[str, Any]] = []
    content_chunks: list[str] = []
    reasoning_chunks: list[str] = []
    finish_reason: str | None = None
    usage: dict[str, Any] = {}
    error_text: str | None = None
    schema_fallback_used = False

    attempts = [payload]
    if "response_format" in payload:
        fb = dict(payload)
        fb.pop("response_format", None)
        attempts.append(fb)

    for attempt_idx, req_payload in enumerate(attempts):
        started = time.perf_counter()
        ttft_ms = None
        first_content_ms = None
        first_op_ms = None
        validated_ops = []
        content_chunks = []
        reasoning_chunks = []
        finish_reason = None
        usage = {}
        parser = NdjsonGraphOpParser(
            body,
            reference_docs=reference_docs,
            default_origin=default_origin,  # type: ignore[arg-type]
            default_stage=default_stage,  # type: ignore[arg-type]
        )
        try:
            async with client.stream(
                "POST",
                f"{main_base_url.rstrip('/')}/chat/completions",
                headers=headers,
                json=req_payload,
            ) as resp:
                if resp.status_code in (400, 422) and attempt_idx + 1 < len(attempts):
                    await resp.aread()
                    schema_fallback_used = True
                    continue
                resp.raise_for_status()
                async for raw_line in resp.aiter_lines():
                    line = raw_line.strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(chunk.get("usage"), dict):
                        usage = chunk["usage"]
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    fr = choices[0].get("finish_reason")
                    if isinstance(fr, str) and fr:
                        finish_reason = fr
                    delta = choices[0].get("delta") or {}
                    text_piece = delta.get("content") or ""
                    reasoning_piece = delta.get("reasoning_content") or ""
                    if (text_piece or reasoning_piece) and ttft_ms is None:
                        ttft_ms = (time.perf_counter() - started) * 1000.0
                    if reasoning_piece:
                        reasoning_chunks.append(reasoning_piece)
                    if text_piece:
                        if first_content_ms is None:
                            first_content_ms = (time.perf_counter() - started) * 1000.0
                        content_chunks.append(text_piece)
                        for op_item in parser.feed(text_piece):
                            validated_ops.append(op_item)
                            if first_op_ms is None:
                                first_op_ms = (time.perf_counter() - started) * 1000.0
                for op_item in parser.flush():
                    validated_ops.append(op_item)
                    if first_op_ms is None:
                        first_op_ms = (time.perf_counter() - started) * 1000.0
                error_text = None
                break
        except Exception as exc:  # noqa: BLE001
            error_text = f"{type(exc).__name__}: {exc}"
            break

    total_ms = (time.perf_counter() - started) * 1000.0
    full_content = "".join(content_chunks).strip()
    valid_ops = len(validated_ops)

    # 校验 XGrammar JSON 合规性：启用 structured_output 且未发生 schema 降级时，严格要求单对象 JSON（禁止放行裸多行 NDJSON）
    expects_single_json_obj = ("response_format" in payload) and (not schema_fallback_used)
    json_valid = False
    if full_content and error_text is None:
        try:
            parsed_obj = json.loads(full_content)
            json_valid = isinstance(parsed_obj, dict) and isinstance(parsed_obj.get("ops"), list)
        except json.JSONDecodeError:
            if not expects_single_json_obj:
                non_empty = [ln.strip() for ln in full_content.splitlines() if ln.strip()]
                if non_empty:
                    ok_lines = 0
                    for ln in non_empty:
                        try:
                            obj = json.loads(ln)
                            if isinstance(obj, dict) and "op" in obj:
                                ok_lines += 1
                        except json.JSONDecodeError:
                            pass
                    json_valid = ok_lines == len(non_empty)

    card_kind_counts: dict[str, int] = defaultdict(int)
    quote_verified_count = 0
    solid_nodes_count = 0
    for op_item in validated_ops:
        if op_item.get("op") == "upsert_node":
            k = str(op_item.get("kind") or "fact")
            card_kind_counts[k] += 1
            if k not in ("ghost_question", "source"):
                solid_nodes_count += 1
            if _verify_op_unicode_slice(op_item, body=body, reference_docs=reference_docs):
                quote_verified_count += 1

    raw_quotes_count = _count_raw_quotes_in_output(full_content)
    quote_checked_count = max(raw_quotes_count, quote_verified_count)

    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    prompt_details = usage.get("prompt_tokens_details") or {}
    cached_tokens = int(prompt_details.get("cached_tokens") or usage.get("cached_tokens") or 0)
    tok_per_sec = round(completion_tokens / max(total_ms / 1000.0, 1e-3), 2) if completion_tokens > 0 else None
    tpot_ms = (
        round(max(0.0, total_ms - ttft_ms) / (completion_tokens - 1), 2)
        if (ttft_ms is not None and completion_tokens > 1)
        else None
    )

    return {
        "ok": error_text is None,
        "error": error_text,
        "dispatch_seq": dispatch_seq,
        "schema_name": schema_name,
        "effort_sent": payload.get("reasoning_effort"),
        "max_tokens_sent": payload.get("max_tokens"),
        "finish_reason": finish_reason,
        "truncated_by_length": finish_reason == "length",
        "reasoning_chars": sum(len(x) for x in reasoning_chunks),
        "ttft_ms": round(ttft_ms, 2) if ttft_ms is not None else None,
        "first_content_ms": round(first_content_ms, 2) if first_content_ms is not None else None,
        "tpot_ms": tpot_ms,
        "first_op_ms": round(first_op_ms, 2) if first_op_ms is not None else None,
        "total_ms": round(total_ms, 2),
        "valid_ops": valid_ops,
        "solid_nodes": solid_nodes_count,
        "card_kind_counts": dict(sorted(card_kind_counts.items())),
        "quote_checked_count": quote_checked_count,
        "quote_verified_count": quote_verified_count,
        "quote_alignment_rate": (
            round(quote_verified_count / quote_checked_count, 4) if quote_checked_count > 0 else None
        ),
        "json_valid": json_valid,
        "schema_fallback_used": schema_fallback_used,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cached_tokens": cached_tokens,
        "cache_hit_ratio": round(cached_tokens / prompt_tokens, 4) if prompt_tokens > 0 else None,
        "tok_per_sec": tok_per_sec,
    }


async def run_replay_benchmark(
    *,
    dataset_path: Path,
    main_base_url: str,
    main_model: str,
    main_api_key: str,
    decision_base_url: str,
    decision_model: str,
    decision_api_key: str,
    categories: set[str] | None = None,
    limit: int | None = None,
    concurrency: int = 1,
    structured_output: bool = True,
    skip_main: bool = False,
    skip_decision: bool = False,
    flush_cache: bool = False,
    enable_profile: bool = False,
    profile_decision: bool = False,
    profile_output_dir: str | None = None,
    profile_num_steps: int = 5,
    profile_activities: list[str] | None = None,
    profile_prefix: str = "pensieve_replay",
    admin_api_key: str | None = None,
    server_log_path: Path | None = None,
    timeout: float = 240.0,
    transport: httpx.AsyncBaseTransport | None = None,
    fsm_already_warm: bool = False,
) -> dict[str, Any]:
    cases = load_replay_cases(dataset_path, categories=categories, limit=limit)
    if not cases:
        raise ValueError(f"回放集为空：{dataset_path}")

    main_root = _server_root(main_base_url)
    decision_root = _server_root(decision_base_url)
    gate_client = DecisionGateClient(
        base_url=decision_base_url,
        model=decision_model,
        api_key=decision_api_key,
        timeout=min(15.0, timeout),
        transport=transport,
    )

    profile_meta: dict[str, Any] = {
        "enabled": enable_profile,
        "output_dir": profile_output_dir,
        "main_started": False,
        "main_stopped": False,
        "decision_started": False,
        "decision_stopped": False,
        "notes": [],
    }

    metrics_before: dict[str, Any] = {"available": False, "reason": "skipped"}
    metrics_after: dict[str, Any] = {"available": False, "reason": "skipped"}
    server_info_max_tokens: int | None = None

    async with httpx.AsyncClient(
        timeout=timeout,
        trust_env=_should_trust_env(main_base_url),
        transport=transport,
    ) as main_http, httpx.AsyncClient(
        timeout=min(30.0, timeout),
        trust_env=_should_trust_env(decision_base_url),
        transport=transport,
    ) as dec_http:
        if flush_cache:
            if not skip_main:
                await _post_control(main_http, f"{main_root}/flush_cache", admin_api_key=admin_api_key)
            if not skip_decision:
                await _post_control(dec_http, f"{decision_root}/flush_cache", admin_api_key=admin_api_key)

        if not skip_main:
            metrics_before = await fetch_sglang_metrics_snapshot(main_http, main_root)
            server_info_max_tokens = await fetch_sglang_server_token_capacity(
                main_http, main_root, admin_api_key=admin_api_key
            )

        bench_epoch_start = time.time()
        if enable_profile:
            activities = profile_activities or ["CPU", "GPU"]
            prof_req: dict[str, Any] = {
                "activities": activities,
                "num_steps": profile_num_steps,
                "profile_prefix": f"{profile_prefix}_main",
            }
            if profile_output_dir:
                prof_req["output_dir"] = profile_output_dir
            if not skip_main:
                ok, code, msg = await _post_control(
                    main_http, f"{main_root}/start_profile", prof_req, admin_api_key=admin_api_key
                )
                profile_meta["main_started"] = ok
                profile_meta["notes"].append(f"main /start_profile -> ok={ok} http={code} {msg}".strip())
            if profile_decision and not skip_decision:
                dec_req = {**prof_req, "profile_prefix": f"{profile_prefix}_decision"}
                ok, code, msg = await _post_control(
                    dec_http, f"{decision_root}/start_profile", dec_req, admin_api_key=admin_api_key
                )
                profile_meta["decision_started"] = ok
                profile_meta["notes"].append(f"decision /start_profile -> ok={ok} http={code} {msg}".strip())

        sem = asyncio.Semaphore(max(1, int(concurrency)))
        dispatch_counter = 0
        vram_snapshots: list[dict[str, Any]] = []
        vram_initial = collect_gpu_vram_snapshot()
        if vram_initial.get("available"):
            vram_snapshots.append(vram_initial)

        async def run_one(case: dict[str, Any]) -> dict[str, Any]:
            nonlocal dispatch_counter
            async with sem:
                is_diverge = case.get("category") == "node_diverge" or isinstance(case.get("diverge"), dict)
                entry: dict[str, Any] = {
                    "case_id": case["case_id"],
                    "category": case["category"],
                    "session_group": case["session_group"],
                    "turn_index": case["turn_index"],
                    "expects_radix_hit": bool(case.get("expects_radix_hit")),
                    "expected_topology": case.get("expected_topology"),
                    "gate": None,
                    "sidecar": None,
                    "main": None,
                }
                gate_obj: Any = None
                if not skip_decision and not is_diverge:
                    graph_summary = json.dumps(
                        normalize_graph_state(case.get("current_graph")),
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    sanitized_body, _ = sanitize_thinking_input(str(case.get("body") or ""))
                    sanitized_prev, _ = sanitize_thinking_input(str(case.get("prev_body") or ""))
                    gate = await gate_client.evaluate_turn(
                        body=sanitized_body,
                        prev_body=sanitized_prev,
                        graph_summary=graph_summary,
                    )
                    gate_obj = gate
                    entry["gate"] = {
                        "gate_ms": round(gate.gate_ms, 2),
                        "should_update": gate.should_update,
                        "thinking_move": gate.thinking_move,
                        "topology": gate.resolved_topology,
                        "complexity": gate.complexity,
                        "label_mass": round(gate.label_mass, 4),
                        "need_rag": gate.need_rag,
                        "effort": gate.profile.effort,
                        "fallback": gate.fallback,
                    }
                    raw_cands = case.get("sidecar_candidates") or []
                    if raw_cands:
                        cands = [
                            SidecarCandidate(
                                ref_id=str(c["ref_id"]),
                                source_type=c.get("source_type", "dataset_item"),
                                source_id=str(c["ref_id"]),
                                title=str(c.get("title") or ""),
                                snippet=str(c.get("snippet") or ""),
                                full_text=str(c.get("snippet") or ""),
                                created_at="2026-12-01T00:00:00Z",
                                score=0.85,
                            )
                            for c in raw_cands
                        ]
                        t_sc = time.perf_counter()
                        hints = await gate_client.filter_sidecar_candidates(
                            query=sanitized_body,
                            candidates=cands,
                            target_node_id=None,
                        )
                        sc_ms = (time.perf_counter() - t_sc) * 1000.0
                        entry["sidecar"] = {
                            "sidecar_ms": round(sc_ms, 2),
                            "candidates": len(cands),
                            "kept": len(hints),
                            "relations": [h.relation for h in hints],
                        }

                should_call_main = not skip_main and (
                    is_diverge
                    or case.get("expected_should_update") is not False
                    or (entry["gate"] is not None and entry["gate"]["should_update"])
                )
                if should_call_main:
                    cur_seq = dispatch_counter
                    dispatch_counter += 1
                    entry["main"] = await _run_single_main_stream(
                        main_http,
                        main_base_url=main_base_url,
                        api_key=main_api_key,
                        case=case,
                        model=main_model,
                        structured_output=structured_output,
                        gate_decision=gate_obj,
                        dispatch_seq=cur_seq,
                    )
                    if cur_seq == 0 or (concurrency > 1 and cur_seq % max(1, concurrency) == 0):
                        snap = await asyncio.to_thread(collect_gpu_vram_snapshot)
                        if snap.get("available"):
                            vram_snapshots.append(snap)
                return entry

        # 同 session_group 按 turn_index 顺序执行以保证 RadixAttention 前缀复用真实有效；
        # 不同 session_group 可受 concurrency 控制并发。
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        group_order: list[str] = []
        for c in cases:
            g = str(c.get("session_group") or c["case_id"])
            if g not in groups:
                group_order.append(g)
            groups[g].append(c)

        async def run_group(group_cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
            ordered = sorted(group_cases, key=lambda x: int(x.get("turn_index") or 1))
            out: list[dict[str, Any]] = []
            for item in ordered:
                out.append(await run_one(item))
            return out

        bench_t0 = time.perf_counter()
        try:
            if concurrency <= 1:
                results: list[dict[str, Any]] = []
                for g in group_order:
                    results.extend(await run_group(groups[g]))
            else:
                nested = await asyncio.gather(*(run_group(groups[g]) for g in group_order))
                results = [item for sub in nested for item in sub]
            wall_sec = round(time.perf_counter() - bench_t0, 3)
        finally:
            if enable_profile:
                if profile_meta["main_started"]:
                    ok, code, msg = await _post_control(
                        main_http, f"{main_root}/stop_profile", admin_api_key=admin_api_key
                    )
                    profile_meta["main_stopped"] = ok
                    profile_meta["notes"].append(f"main /stop_profile -> ok={ok} http={code} {msg}".strip())
                if profile_meta["decision_started"]:
                    ok, code, msg = await _post_control(
                        dec_http, f"{decision_root}/stop_profile", admin_api_key=admin_api_key
                    )
                    profile_meta["decision_stopped"] = ok
                    profile_meta["notes"].append(f"decision /stop_profile -> ok={ok} http={code} {msg}".strip())
            if not skip_main:
                metrics_after = await fetch_sglang_metrics_snapshot(main_http, main_root)

    # 汇总核心指标
    gate_ms_list = [r["gate"]["gate_ms"] for r in results if r["gate"] is not None]
    gate_fallbacks = sum(1 for r in results if r["gate"] is not None and r["gate"]["fallback"])
    gate_masses = [r["gate"]["label_mass"] for r in results if r["gate"] is not None]
    sidecar_ms_list = [r["sidecar"]["sidecar_ms"] for r in results if r["sidecar"] is not None]

    main_rows = [r for r in results if r["main"] is not None]
    main_ok_rows = [r for r in main_rows if r["main"]["ok"]]
    ordered_ok_rows = sorted(main_ok_rows, key=lambda r: int(r["main"].get("dispatch_seq") or 0))

    ttft_list = [r["main"]["ttft_ms"] for r in ordered_ok_rows if r["main"]["ttft_ms"] is not None]
    tpot_list = [r["main"]["tpot_ms"] for r in ordered_ok_rows if r["main"].get("tpot_ms") is not None]
    first_op_list = [r["main"]["first_op_ms"] for r in ordered_ok_rows if r["main"]["first_op_ms"] is not None]
    total_ms_list = [r["main"]["total_ms"] for r in ordered_ok_rows]
    tps_list = [r["main"]["tok_per_sec"] for r in ordered_ok_rows if r["main"]["tok_per_sec"] is not None]
    total_completion_tokens = sum(int(r["main"].get("completion_tokens") or 0) for r in ordered_ok_rows)
    aggregate_tok_per_sec = round(total_completion_tokens / max(wall_sec, 1e-3), 2) if total_completion_tokens > 0 else None

    json_valid_count = sum(1 for r in ordered_ok_rows if r["main"]["json_valid"])
    truncated_count = sum(1 for r in ordered_ok_rows if r["main"].get("truncated_by_length"))
    schema_fallback_count = sum(1 for r in ordered_ok_rows if r["main"].get("schema_fallback_used"))
    total_valid_ops = sum(int(r["main"]["valid_ops"]) for r in ordered_ok_rows)
    total_solid_nodes = sum(int(r["main"].get("solid_nodes") or 0) for r in ordered_ok_rows)
    total_quote_checked = sum(int(r["main"].get("quote_checked_count") or 0) for r in ordered_ok_rows)
    total_quote_verified = sum(int(r["main"].get("quote_verified_count") or 0) for r in ordered_ok_rows)
    quote_alignment_rate = (
        round(total_quote_verified / total_quote_checked, 4) if total_quote_checked > 0 else None
    )

    card_kind_dist: dict[str, int] = defaultdict(int)
    for r in ordered_ok_rows:
        for k, cnt in (r["main"].get("card_kind_counts") or {}).items():
            card_kind_dist[k] += int(cnt)

    # 区分首条请求 XGrammar FSM 冷编译耗时/TTFT vs 后续热请求 TTFT（以及按 schema 首次 vs 后续）
    first_req_case_id: str | None = None
    first_req_schema: str | None = None
    first_req_cold_ttft_ms: float | None = None
    subsequent_ttft_list: list[float] = []
    per_schema_cold_ttft: dict[str, float] = {}
    schema_warm_ttft_list: list[float] = []

    for r in ordered_ok_rows:
        m_info = r["main"]
        t_val = m_info.get("ttft_ms")
        sname = str(m_info.get("schema_name") or "unconstrained")
        is_cold_dispatch = (not fsm_already_warm) and int(m_info.get("dispatch_seq") or 0) == 0
        if is_cold_dispatch and first_req_cold_ttft_ms is None:
            first_req_case_id = r["case_id"]
            first_req_schema = sname
            first_req_cold_ttft_ms = t_val
        elif t_val is not None:
            subsequent_ttft_list.append(t_val)
        if t_val is not None:
            if (not fsm_already_warm) and sname not in per_schema_cold_ttft:
                per_schema_cold_ttft[sname] = t_val
            else:
                schema_warm_ttft_list.append(t_val)

    subsequent_warm_summary = summarize_ms(subsequent_ttft_list)
    cold_vs_warm_p50_delta = (
        round(first_req_cold_ttft_ms - subsequent_warm_summary["p50_ms"], 2)
        if (first_req_cold_ttft_ms is not None and subsequent_warm_summary["p50_ms"] is not None)
        else None
    )

    radix_cold_ttft = [
        r["main"]["ttft_ms"]
        for r in ordered_ok_rows
        if r["category"] == "checkpoint_radix_hit" and not r["expects_radix_hit"] and r["main"]["ttft_ms"] is not None
    ]
    radix_warm_ttft = [
        r["main"]["ttft_ms"]
        for r in ordered_ok_rows
        if r["category"] == "checkpoint_radix_hit" and r["expects_radix_hit"] and r["main"]["ttft_ms"] is not None
    ]
    radix_warm_ratios = [
        r["main"]["cache_hit_ratio"]
        for r in ordered_ok_rows
        if r["category"] == "checkpoint_radix_hit"
        and r["expects_radix_hit"]
        and r["main"]["cache_hit_ratio"] is not None
    ]

    # 汇总启动日志 max_total_tokens（若未传日志则回退 /metrics 或 /get_server_info）与本机 GPU 显存水位
    log_tokens_info = extract_max_total_tokens_from_log(server_log_path)
    max_total_tokens = log_tokens_info["max_total_tokens"]
    max_total_tokens_source = log_tokens_info["source"]
    if max_total_tokens is None and metrics_after.get("max_total_num_tokens"):
        max_total_tokens = int(metrics_after["max_total_num_tokens"])
        max_total_tokens_source = "prometheus_metrics"
    elif max_total_tokens is None and server_info_max_tokens is not None:
        max_total_tokens = server_info_max_tokens
        max_total_tokens_source = "get_server_info"

    effective_cache_hit_rate = metrics_after.get("cache_hit_rate")
    if (
        metrics_before.get("available")
        and metrics_after.get("available")
        and isinstance(metrics_before.get("cached_tokens_total"), (int, float))
        and isinstance(metrics_after.get("cached_tokens_total"), (int, float))
        and isinstance(metrics_before.get("prompt_tokens_total"), (int, float))
        and isinstance(metrics_after.get("prompt_tokens_total"), (int, float))
    ):
        d_prompt = float(metrics_after["prompt_tokens_total"]) - float(metrics_before["prompt_tokens_total"])
        d_cached = float(metrics_after["cached_tokens_total"]) - float(metrics_before["cached_tokens_total"])
        if d_prompt > 0 and d_cached >= 0:
            effective_cache_hit_rate = round(d_cached / d_prompt, 6)

    gpu_vram = collect_gpu_vram_snapshot()
    if gpu_vram.get("available"):
        vram_snapshots.append(gpu_vram)
    if vram_snapshots:
        used_vals = [float(s["used_mib"]) for s in vram_snapshots if isinstance(s.get("used_mib"), (int, float))]
        free_vals = [float(s["free_mib"]) for s in vram_snapshots if isinstance(s.get("free_mib"), (int, float))]
        if not gpu_vram.get("available"):
            gpu_vram = dict(vram_snapshots[-1])
        else:
            gpu_vram = dict(gpu_vram)
        if used_vals:
            gpu_vram["peak_used_mib"] = round(max(used_vals), 1)
            total_mib = gpu_vram.get("total_mib")
            if isinstance(total_mib, (int, float)) and total_mib > 0:
                gpu_vram["peak_used_pct"] = round((max(used_vals) / float(total_mib)) * 100.0, 2)
        if free_vals:
            gpu_vram["min_free_mib"] = round(min(free_vals), 1)

    report: dict[str, Any] = {
        "mode": "replay",
        "dataset": str(dataset_path),
        "cases_total": len(results),
        "concurrency": concurrency,
        "structured_output": structured_output,
        "wall_seconds": wall_sec,
        "endpoints": {
            "main_base_url": main_base_url,
            "main_model": main_model,
            "decision_base_url": decision_base_url,
            "decision_model": decision_model,
        },
        "decision_summary": {
            **summarize_ms(gate_ms_list),
            "fallback_count": gate_fallbacks,
            "mean_label_mass": round(sum(gate_masses) / len(gate_masses), 4) if gate_masses else None,
            "sidecar": summarize_ms(sidecar_ms_list),
        },
        "main_summary": {
            "requests": len(main_rows),
            "succeeded": len(ordered_ok_rows),
            "failed": len(main_rows) - len(ordered_ok_rows),
            "json_valid_count": json_valid_count,
            "json_compliance_rate": round(json_valid_count / len(ordered_ok_rows), 4) if ordered_ok_rows else None,
            "truncated_count": truncated_count,
            "schema_fallback_count": schema_fallback_count,
            "total_valid_ops": total_valid_ops,
            "total_solid_nodes": total_solid_nodes,
            "card_kind_distribution": dict(sorted(card_kind_dist.items())),
            "quote_checked_count": total_quote_checked,
            "quote_verified_count": total_quote_verified,
            "quote_alignment_rate": quote_alignment_rate,
            "ttft": summarize_ms(ttft_list),
            "xgrammar_fsm_ttft": {
                "first_request_case_id": first_req_case_id,
                "first_request_schema": first_req_schema,
                "first_request_cold_ttft_ms": first_req_cold_ttft_ms,
                "subsequent_warm_ttft": subsequent_warm_summary,
                "cold_vs_warm_p50_delta_ms": cold_vs_warm_p50_delta,
                "per_schema_cold_ttft_ms": per_schema_cold_ttft,
                "per_schema_warm_ttft": summarize_ms(schema_warm_ttft_list),
            },
            "tpot": summarize_ms(tpot_list),
            "first_op": summarize_ms(first_op_list),
            "e2e_latency": summarize_ms(total_ms_list),
            "mean_tok_per_sec": round(sum(tps_list) / len(tps_list), 2) if tps_list else None,
            "total_completion_tokens": total_completion_tokens,
            "aggregate_tok_per_sec": aggregate_tok_per_sec,
            "radix_attention": {
                "cold_turns": summarize_ms(radix_cold_ttft),
                "warm_turns": summarize_ms(radix_warm_ttft),
                "mean_cached_token_ratio": (
                    round(sum(radix_warm_ratios) / len(radix_warm_ratios), 4) if radix_warm_ratios else None
                ),
            },
        },
        "telemetry": {
            "metrics_before": metrics_before,
            "metrics_after": metrics_after,
            "cache_hit_rate": effective_cache_hit_rate,
            "kv_cache_usage": metrics_after.get("kv_cache_usage"),
            "max_total_tokens": max_total_tokens,
            "max_total_tokens_source": max_total_tokens_source,
            "log_probe": log_tokens_info,
            "gpu_vram": gpu_vram,
        },
        "profiler": profile_meta,
        "results": results,
    }

    if enable_profile and profile_output_dir and (profile_meta["main_started"] or profile_meta["decision_started"]):
        pdir = Path(profile_output_dir)
        if pdir.is_dir():
            traces = find_trace_files(pdir, since_epoch=bench_epoch_start - 1.0, prefix=profile_prefix)
            profile_meta["discovered_traces"] = [str(p) for p in traces]
            if traces:
                profile_meta["latest_trace_analysis"] = analyze_trace_file(traces[0])

    return report


async def run_concurrency_sweep(
    *,
    concurrency_levels: list[int],
    dataset_path: Path,
    main_base_url: str,
    main_model: str,
    main_api_key: str,
    decision_base_url: str,
    decision_model: str,
    decision_api_key: str,
    categories: set[str] | None = None,
    limit: int | None = None,
    structured_output: bool = True,
    skip_main: bool = False,
    skip_decision: bool = False,
    flush_cache: bool = False,
    enable_profile: bool = False,
    profile_decision: bool = False,
    profile_output_dir: str | None = None,
    profile_num_steps: int = 5,
    profile_prefix: str = "pensieve_sweep",
    admin_api_key: str | None = None,
    server_log_path: Path | None = None,
    timeout: float = 240.0,
    transport: httpx.AsyncBaseTransport | None = None,
    fsm_already_warm: bool = False,
) -> dict[str, Any]:
    """按并发阶梯（如 [1, 4, 8]）依次执行回放压测，自动计算相对首档并发的延迟膨胀比与系统总吞吐扩展比。"""
    if not concurrency_levels:
        raise ValueError("concurrency_levels 不能为空")

    runs_by_c: dict[str, dict[str, Any]] = {}
    ordered_reports: list[dict[str, Any]] = []
    for idx, c in enumerate(concurrency_levels):
        is_last = idx == len(concurrency_levels) - 1
        rep = await run_replay_benchmark(
            dataset_path=dataset_path,
            main_base_url=main_base_url,
            main_model=main_model,
            main_api_key=main_api_key,
            decision_base_url=decision_base_url,
            decision_model=decision_model,
            decision_api_key=decision_api_key,
            categories=categories,
            limit=limit,
            concurrency=c,
            structured_output=structured_output,
            skip_main=skip_main,
            skip_decision=skip_decision,
            flush_cache=flush_cache,
            enable_profile=enable_profile and is_last,
            profile_decision=profile_decision and is_last,
            profile_output_dir=profile_output_dir,
            profile_num_steps=profile_num_steps,
            profile_prefix=f"{profile_prefix}_c{c}",
            admin_api_key=admin_api_key,
            server_log_path=server_log_path,
            timeout=timeout,
            transport=transport,
            fsm_already_warm=(idx > 0),
        )
        runs_by_c[str(c)] = rep
        ordered_reports.append(rep)

    anchor = ordered_reports[0]
    anchor_main = anchor["main_summary"]
    base_ttft_p50 = anchor_main["ttft"]["p50_ms"]
    base_ttft_p95 = anchor_main["ttft"]["p95_ms"]
    base_tpot_p50 = anchor_main["tpot"]["p50_ms"]
    base_e2e_p50 = anchor_main["e2e_latency"]["p50_ms"]
    base_agg_tps = anchor_main["aggregate_tok_per_sec"]

    def _ratio(cur: float | None, ref: float | None) -> float | None:
        if cur is None or ref is None or ref <= 0:
            return None
        return round(cur / ref, 3)

    sweep_levels: list[dict[str, Any]] = []
    for c, rep in zip(concurrency_levels, ordered_reports):
        msum = rep["main_summary"]
        wall = float(rep["wall_seconds"] or 0.0)
        succ = int(msum["succeeded"] or 0)
        req_per_sec = round(succ / max(wall, 1e-3), 3) if succ > 0 else 0.0
        ttft_p50 = msum["ttft"]["p50_ms"]
        ttft_p95 = msum["ttft"]["p95_ms"]
        tpot_p50 = msum["tpot"]["p50_ms"]
        e2e_p50 = msum["e2e_latency"]["p50_ms"]
        agg_tps = msum["aggregate_tok_per_sec"]
        sweep_levels.append(
            {
                "concurrency": c,
                "wall_seconds": wall,
                "requests_succeeded": succ,
                "requests_failed": msum["failed"],
                "json_compliance_rate": msum["json_compliance_rate"],
                "req_per_sec": req_per_sec,
                "mean_tok_per_sec": msum["mean_tok_per_sec"],
                "aggregate_tok_per_sec": agg_tps,
                "throughput_scaling_ratio": _ratio(agg_tps, base_agg_tps),
                "ttft_p50_ms": ttft_p50,
                "ttft_p95_ms": ttft_p95,
                "tpot_p50_ms": tpot_p50,
                "e2e_p50_ms": e2e_p50,
                "ttft_p50_inflation_ratio": _ratio(ttft_p50, base_ttft_p50),
                "ttft_p95_inflation_ratio": _ratio(ttft_p95, base_ttft_p95),
                "tpot_p50_inflation_ratio": _ratio(tpot_p50, base_tpot_p50),
                "e2e_p50_inflation_ratio": _ratio(e2e_p50, base_e2e_p50),
            }
        )

    combined = dict(anchor)
    combined["concurrency_sweep"] = concurrency_levels
    combined["sweep_summary"] = {
        "anchor_concurrency": concurrency_levels[0],
        "levels": sweep_levels,
    }
    combined["runs_by_concurrency"] = runs_by_c
    return combined


# ---------------------------------------------------------------------------
# PyTorch Profiler / Chrome Trace 解析
# ---------------------------------------------------------------------------


def find_trace_files(
    path: Path,
    *,
    since_epoch: float | None = None,
    prefix: str | None = None,
) -> list[Path]:
    """查找目录中按修改时间降序排列的 PyTorch Profiler Trace 文件（可按运行起始时间与前缀过滤）。"""
    if path.is_file():
        return [path]
    if not path.is_dir():
        return []
    candidates = [
        p
        for p in path.rglob("*")
        if p.is_file()
        and (p.name.endswith(".trace.json.gz") or p.name.endswith(".trace.json") or p.name.endswith(".json.gz"))
    ]
    if since_epoch is not None:
        candidates = [p for p in candidates if p.stat().st_mtime >= since_epoch]
    if prefix:
        matched = [p for p in candidates if prefix in p.name]
        if matched:
            candidates = matched
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates


def _merge_intervals(intervals: list[tuple[float, float]]) -> float:
    """合并重叠的时间区间（微秒），返回去重后的总覆盖时长。"""
    if not intervals:
        return 0.0
    ordered = sorted(intervals, key=lambda x: x[0])
    total = 0.0
    cur_start, cur_end = ordered[0]
    for start, end in ordered[1:]:
        if start <= cur_end:
            if end > cur_end:
                cur_end = end
        else:
            total += max(0.0, cur_end - cur_start)
            cur_start, cur_end = start, end
    total += max(0.0, cur_end - cur_start)
    return total


def analyze_trace_file(trace_path: Path, *, top_k: int = 12) -> dict[str, Any]:
    """解析 PyTorch Profiler / Chrome Trace（.json / .json.gz），量化 GPU 利用率、CPU 空泡与 XGrammar 热点。"""
    if trace_path.is_dir():
        traces = find_trace_files(trace_path)
        if not traces:
            raise FileNotFoundError(f"目录中未找到 .trace.json(.gz) 文件：{trace_path}")
        trace_path = traces[0]
    if not trace_path.is_file():
        raise FileNotFoundError(f"Trace 文件不存在：{trace_path}")

    if trace_path.suffix == ".gz" or trace_path.name.endswith(".json.gz"):
        with gzip.open(trace_path, "rt", encoding="utf-8") as fh:
            payload = json.load(fh)
    else:
        payload = json.loads(trace_path.read_text(encoding="utf-8"))

    events = payload.get("traceEvents") if isinstance(payload, dict) else payload
    if not isinstance(events, list):
        raise ValueError(f"非法 Chrome Trace 格式：{trace_path}")

    gpu_intervals: list[tuple[float, float]] = []
    gpu_by_name: dict[str, list[float]] = defaultdict(list)
    cpu_by_name: dict[str, list[float]] = defaultdict(list)
    xgrammar_by_name: dict[str, list[float]] = defaultdict(list)
    xgrammar_intervals: list[tuple[float, float]] = []
    scheduler_by_name: dict[str, list[float]] = defaultdict(list)
    scheduler_intervals: list[tuple[float, float]] = []
    category_dur_us: dict[str, float] = defaultdict(float)

    min_ts: float | None = None
    max_end: float | None = None
    complete_events = 0

    for ev in events:
        if not isinstance(ev, dict) or ev.get("ph") != "X":
            continue
        ts = ev.get("ts")
        dur = ev.get("dur")
        if not isinstance(ts, (int, float)) or not isinstance(dur, (int, float)) or dur < 0:
            continue
        complete_events += 1
        start = float(ts)
        end = start + float(dur)
        if min_ts is None or start < min_ts:
            min_ts = start
        if max_end is None or end > max_end:
            max_end = end

        cat = str(ev.get("cat") or "other")
        cat_lower = cat.lower()
        name = str(ev.get("name") or "")
        name_lower = name.lower()
        category_dur_us[cat] += float(dur)

        # 严格限定真实 GPU 执行事件：显式排除 PyTorch Kineto 的 gpu_user_annotation / ac2g，
        # 避免整段 ProfilerStep 标注覆盖核间空隙掩盖真实 CPU 调度空泡。
        is_annotation = "annotation" in cat_lower or cat_lower == "ac2g"
        is_gpu = (not is_annotation) and (
            cat_lower in ("kernel", "gpu_memcpy", "gpu_memset", "hip_kernel", "cuda_kernel")
            or "kernel" in cat_lower
        )
        if is_gpu:
            gpu_intervals.append((start, end))
            gpu_by_name[name].append(float(dur))
        else:
            cpu_by_name[name].append(float(dur))
            if any(kw in name_lower or kw in cat_lower for kw in _XGRAMMAR_KEYWORDS):
                xgrammar_by_name[name].append(float(dur))
                xgrammar_intervals.append((start, end))
            if any(kw in name_lower for kw in _SCHEDULER_KEYWORDS):
                scheduler_by_name[name].append(float(dur))
                scheduler_intervals.append((start, end))

    span_us = max(0.0, (max_end - min_ts)) if (min_ts is not None and max_end is not None) else 0.0
    gpu_busy_us = _merge_intervals(gpu_intervals)
    if gpu_intervals:
        gpu_window_start = min(a for a, _ in gpu_intervals)
        gpu_window_end = max(b for _, b in gpu_intervals)
        gpu_window_us = max(1e-6, gpu_window_end - gpu_window_start)
        gpu_busy_pct = round(min(100.0, (gpu_busy_us / gpu_window_us) * 100.0), 2)
        cpu_bubble_us = max(0.0, gpu_window_us - gpu_busy_us)
        cpu_bubble_pct = round(max(0.0, 100.0 - gpu_busy_pct), 2)
    else:
        gpu_window_us = span_us
        gpu_busy_pct = 0.0
        cpu_bubble_us = span_us
        cpu_bubble_pct = 100.0 if span_us > 0 else 0.0

    def _top_table(bucket: dict[str, list[float]], limit_n: int) -> list[dict[str, Any]]:
        rows = [
            {
                "name": name[:140],
                "count": len(durs),
                "total_ms": round(sum(durs) / 1000.0, 3),
                "mean_ms": round((sum(durs) / len(durs)) / 1000.0, 3),
                "max_ms": round(max(durs) / 1000.0, 3),
            }
            for name, durs in bucket.items()
        ]
        rows.sort(key=lambda r: r["total_ms"], reverse=True)
        return rows[:limit_n]

    xgrammar_total_ms = round(sum(sum(v) for v in xgrammar_by_name.values()) / 1000.0, 3)
    xgrammar_wall_ms = round(_merge_intervals(xgrammar_intervals) / 1000.0, 3)
    scheduler_total_ms = round(sum(sum(v) for v in scheduler_by_name.values()) / 1000.0, 3)
    scheduler_wall_ms = round(_merge_intervals(scheduler_intervals) / 1000.0, 3)

    return {
        "trace_file": str(trace_path),
        "file_size_bytes": trace_path.stat().st_size,
        "total_events": len(events),
        "complete_events": complete_events,
        "trace_span_ms": round(span_us / 1000.0, 3),
        "gpu_window_ms": round(gpu_window_us / 1000.0, 3),
        "gpu_busy_ms": round(gpu_busy_us / 1000.0, 3),
        "gpu_busy_pct": gpu_busy_pct,
        "cpu_bubble_ms": round(cpu_bubble_us / 1000.0, 3),
        "cpu_bubble_pct": cpu_bubble_pct,
        "xgrammar_total_ms": xgrammar_total_ms,
        "xgrammar_wall_ms": xgrammar_wall_ms,
        "scheduler_total_ms": scheduler_total_ms,
        "scheduler_wall_ms": scheduler_wall_ms,
        "categories_ms": {
            k: round(v / 1000.0, 3)
            for k, v in sorted(category_dur_us.items(), key=lambda kv: kv[1], reverse=True)[:12]
        },
        "top_gpu_kernels": _top_table(gpu_by_name, top_k),
        "top_cpu_ops": _top_table(cpu_by_name, top_k),
        "xgrammar_hotspots": _top_table(xgrammar_by_name, top_k),
        "scheduler_hotspots": _top_table(scheduler_by_name, top_k),
        "viewer_hint": "在浏览器打开 https://ui.perfetto.dev 或 chrome://tracing 直接拖入该 .trace.json(.gz) 文件查看时间轴火焰图。",
    }


# ---------------------------------------------------------------------------
# compare 子命令：消融对比表生成与硬性语义无损回归门禁
# ---------------------------------------------------------------------------


def load_benchmark_bundle(target: Path) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """从 JSON 文件或产物目录加载 replay 压测报告（及可选的同目录 Profiler Trace 分析）。"""
    trace_analysis: dict[str, Any] | None = None
    if target.is_file():
        report = json.loads(target.read_text(encoding="utf-8"))
        embedded = (report.get("profiler") or {}).get("latest_trace_analysis")
        if isinstance(embedded, dict):
            trace_analysis = embedded
        return report, trace_analysis

    if target.is_dir():
        report_candidates = [
            target / "replay_report.json",
            *sorted(p for p in target.glob("*.json") if p.name != "trace_analysis.json" and not p.name.endswith(".trace.json")),
        ]
        report_path = next((p for p in report_candidates if p.is_file()), None)
        if report_path is None:
            raise FileNotFoundError(f"目录中未找到 replay_report.json 压测报告：{target}")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        embedded = (report.get("profiler") or {}).get("latest_trace_analysis")
        if isinstance(embedded, dict):
            trace_analysis = embedded
        elif (target / "trace_analysis.json").is_file():
            trace_analysis = json.loads((target / "trace_analysis.json").read_text(encoding="utf-8"))
        else:
            traces = find_trace_files(target)
            if traces:
                trace_analysis = analyze_trace_file(traces[0])
        return report, trace_analysis

    raise FileNotFoundError(f"压测报告路径不存在：{target}")


def _compute_distribution_tvd(base_dist: dict[str, int], cand_dist: dict[str, int]) -> float:
    """计算两组卡片类型频数分布的总变差距离 TVD = 0.5 * sum |P(k) - Q(k)| ∈ [0, 1]。"""
    base_tot = sum(int(v) for v in base_dist.values() if int(v) > 0)
    cand_tot = sum(int(v) for v in cand_dist.values() if int(v) > 0)
    if base_tot == 0 and cand_tot == 0:
        return 0.0
    if base_tot == 0 or cand_tot == 0:
        return 1.0
    all_kinds = set(base_dist.keys()) | set(cand_dist.keys())
    l1 = sum(
        abs((int(base_dist.get(k, 0)) / base_tot) - (int(cand_dist.get(k, 0)) / cand_tot))
        for k in all_kinds
    )
    return round(0.5 * l1, 4)


def _effective_quote_rate(main_summary: dict[str, Any]) -> float | None:
    """提取有效 quote Unicode 切片对齐率；若存在实线卡但未输出任何 quote（checked==0 且 solid>0 且曾配置过），供门禁判别。"""
    rate = main_summary.get("quote_alignment_rate")
    if isinstance(rate, (int, float)):
        return float(rate)
    return None


def compare_benchmark_reports(
    baseline_report: dict[str, Any],
    candidate_report: dict[str, Any],
    *,
    baseline_trace: dict[str, Any] | None = None,
    candidate_trace: dict[str, Any] | None = None,
    min_ops_ratio: float = 1.0,
    max_kind_tvd: float = 0.25,
    quote_rate_tolerance: float = 0.0,
    min_quote_coverage_ratio: float = 0.7,
) -> dict[str, Any]:
    """对比 Baseline 与 Candidate 压测报告，输出四层指标变化及 4 项硬性语义回归门禁判决。"""
    b_main = baseline_report.get("main_summary") or {}
    c_main = candidate_report.get("main_summary") or {}
    b_dec = baseline_report.get("decision_summary") or {}
    c_dec = candidate_report.get("decision_summary") or {}
    b_tel = baseline_report.get("telemetry") or {}
    c_tel = candidate_report.get("telemetry") or {}

    gates: list[dict[str, Any]] = []

    # 门禁 1：JSON 合规率必须 100%，且无请求失败、无 schema 降级回退
    c_reqs = int(c_main.get("requests") or 0)
    c_succ = int(c_main.get("succeeded") or 0)
    c_failed = int(c_main.get("failed") or 0)
    c_json_rate = c_main.get("json_compliance_rate")
    c_schema_fb = int(c_main.get("schema_fallback_count") or 0)
    b_json_rate = b_main.get("json_compliance_rate")
    gate_json_ok = (
        c_reqs > 0
        and c_succ == c_reqs
        and c_failed == 0
        and c_json_rate is not None
        and float(c_json_rate) >= 1.0
        and c_schema_fb == 0
    )
    json_reason = (
        "JSON 合规率 100% 且零请求失败/零 Schema 降级"
        if gate_json_ok
        else (
            f"Candidate JSON 合规率或请求完整性不达标：json_compliance_rate={c_json_rate} "
            f"(要求 1.0), succeeded={c_succ}/{c_reqs}, schema_fallback_count={c_schema_fb}"
        )
    )
    gates.append(
        {
            "id": "json_compliance_100pct",
            "name": "XGrammar JSON 合规率 100%",
            "passed": gate_json_ok,
            "baseline": b_json_rate,
            "candidate": c_json_rate,
            "threshold": "== 1.0 (100%, 0 failed, 0 schema fallback)",
            "detail": json_reason,
        }
    )

    # 门禁 2：合法 Op 总数不得退化
    b_ops = int(b_main.get("total_valid_ops") or 0)
    c_ops = int(c_main.get("total_valid_ops") or 0)
    required_min_ops = int(math.ceil(b_ops * min_ops_ratio))
    gate_ops_ok = c_ops >= required_min_ops and (b_ops == 0 or c_ops > 0)
    ops_reason = (
        f"合法 Op 数未退化（{b_ops} -> {c_ops}, 门槛 >= {required_min_ops}）"
        if gate_ops_ok
        else f"Candidate 合法 Op 数退化：{c_ops} < 门槛 {required_min_ops} (Baseline={b_ops}, min_ratio={min_ops_ratio})"
    )
    gates.append(
        {
            "id": "valid_ops_non_degraded",
            "name": "合法 Graph Op 总数不退化",
            "passed": gate_ops_ok,
            "baseline": b_ops,
            "candidate": c_ops,
            "threshold": f">= {required_min_ops} (ratio >= {min_ops_ratio})",
            "detail": ops_reason,
        }
    )

    # 门禁 3：卡片类型分布不得退化（Baseline 出现过的类型零丢失 + 总变差距离 TVD <= max_kind_tvd）
    b_dist: dict[str, int] = {k: int(v) for k, v in (b_main.get("card_kind_distribution") or {}).items() if int(v) > 0}
    c_dist: dict[str, int] = {k: int(v) for k, v in (c_main.get("card_kind_distribution") or {}).items() if int(v) > 0}
    missing_kinds = sorted(k for k in b_dist if c_dist.get(k, 0) <= 0)
    kind_tvd = _compute_distribution_tvd(b_dist, c_dist)
    gate_kind_ok = len(missing_kinds) == 0 and kind_tvd <= max_kind_tvd
    if gate_kind_ok:
        kind_reason = f"卡片类型零丢失（{len(c_dist)} 类），分布偏移 TVD={kind_tvd:.4f} <= {max_kind_tvd:.2f}"
    else:
        parts = []
        if missing_kinds:
            parts.append(f"丢失卡片类型 {missing_kinds}")
        if kind_tvd > max_kind_tvd:
            parts.append(f"分布偏移 TVD={kind_tvd:.4f} 超过上限 {max_kind_tvd:.2f}")
        kind_reason = "Candidate 卡片类型分布退化：" + "；".join(parts)
    gates.append(
        {
            "id": "card_kind_distribution",
            "name": "语义卡片类型覆盖与分布稳定",
            "passed": gate_kind_ok,
            "baseline": b_dist,
            "candidate": c_dist,
            "kind_tvd": kind_tvd,
            "missing_kinds": missing_kinds,
            "threshold": f"missing_kinds == [] and TVD <= {max_kind_tvd:.2f}",
            "detail": kind_reason,
        }
    )

    # 门禁 4：quote Unicode 原文切片对齐通过率不得退化
    b_q_rate = _effective_quote_rate(b_main)
    c_q_rate = _effective_quote_rate(c_main)
    b_q_checked = int(b_main.get("quote_checked_count") or 0)
    c_q_checked = int(c_main.get("quote_checked_count") or 0)
    if b_q_rate is not None and c_q_rate is None and int(c_main.get("total_solid_nodes") or 0) > 0:
        # Baseline 有原文引文校验，但 Candidate 完全丢失所有 quote 字段
        c_q_rate_eval: float | None = 0.0
    else:
        c_q_rate_eval = c_q_rate

    if b_q_rate is None and c_q_rate_eval is None:
        gate_quote_ok = True
        quote_reason = "双方均无带 quote 样本（跳过切片率对比）"
    elif b_q_rate is not None and c_q_rate_eval is not None:
        min_q = round(b_q_rate - quote_rate_tolerance, 6)
        min_q_count = max(1, int(math.floor(b_q_checked * min_quote_coverage_ratio))) if b_q_checked > 0 else 0
        rate_ok = c_q_rate_eval + 1e-9 >= min_q
        coverage_ok = b_q_checked == 0 or c_q_checked >= min_q_count
        gate_quote_ok = rate_ok and coverage_ok
        if gate_quote_ok:
            quote_reason = (
                f"quote Unicode 切片通过率与覆盖数未退化（{b_q_rate:.4f} -> {c_q_rate_eval:.4f}, "
                f"checked {b_q_checked}->{c_q_checked} >= {min_q_count}）"
            )
        elif not coverage_ok:
            quote_reason = (
                f"Candidate quote 覆盖数大幅流失：checked={c_q_checked} < 门槛 {min_q_count} "
                f"(Baseline={b_q_checked}, min_coverage_ratio={min_quote_coverage_ratio})"
            )
        else:
            quote_reason = (
                f"Candidate quote Unicode 切片通过率退化：{c_q_rate_eval:.4f} < {min_q:.4f} "
                f"(Baseline={b_q_rate:.4f}, checked {b_q_checked}->{c_q_checked})"
            )
    else:
        gate_quote_ok = c_q_rate_eval is not None and c_q_rate_eval > 0
        quote_reason = f"quote 切片率 baseline={b_q_rate} -> candidate={c_q_rate_eval}"

    gates.append(
        {
            "id": "quote_unicode_slice_alignment",
            "name": "quote Unicode 原文切片对齐通过率",
            "passed": gate_quote_ok,
            "baseline": b_q_rate,
            "candidate": c_q_rate_eval,
            "threshold": f">= baseline - {quote_rate_tolerance:.4f}",
            "detail": quote_reason,
        }
    )

    def _metric_row(
        label: str,
        b_val: float | int | None,
        c_val: float | int | None,
        *,
        unit: str = "",
        lower_is_better: bool | None = True,
    ) -> dict[str, Any]:
        delta: float | None = None
        pct: float | None = None
        if isinstance(b_val, (int, float)) and isinstance(c_val, (int, float)):
            delta = round(float(c_val) - float(b_val), 4)
            if abs(float(b_val)) > 1e-9:
                pct = round(((float(c_val) - float(b_val)) / abs(float(b_val))) * 100.0, 2)
        return {
            "metric": label,
            "unit": unit,
            "baseline": b_val,
            "candidate": c_val,
            "delta": delta,
            "delta_pct": pct,
            "lower_is_better": lower_is_better,
        }

    b_fsm = b_main.get("xgrammar_fsm_ttft") or {}
    c_fsm = c_main.get("xgrammar_fsm_ttft") or {}
    b_radix = b_main.get("radix_attention") or {}
    c_radix = c_main.get("radix_attention") or {}

    metrics_rows = [
        _metric_row(":30001 门控延迟 P50", b_dec.get("p50_ms"), c_dec.get("p50_ms"), unit="ms", lower_is_better=True),
        _metric_row(":30001 门控延迟 P95", b_dec.get("p95_ms"), c_dec.get("p95_ms"), unit="ms", lower_is_better=True),
        _metric_row(":30001 门控 Fallback 次数", b_dec.get("fallback_count"), c_dec.get("fallback_count"), unit="count", lower_is_better=True),
        _metric_row(
            ":30000 首条请求冷编译 TTFT",
            b_fsm.get("first_request_cold_ttft_ms"),
            c_fsm.get("first_request_cold_ttft_ms"),
            unit="ms",
            lower_is_better=True,
        ),
        _metric_row(
            ":30000 后续热请求 TTFT P50",
            (b_fsm.get("subsequent_warm_ttft") or {}).get("p50_ms"),
            (c_fsm.get("subsequent_warm_ttft") or {}).get("p50_ms"),
            unit="ms",
            lower_is_better=True,
        ),
        _metric_row(
            ":30000 整体 TTFT P50",
            (b_main.get("ttft") or {}).get("p50_ms"),
            (c_main.get("ttft") or {}).get("p50_ms"),
            unit="ms",
            lower_is_better=True,
        ),
        _metric_row(
            ":30000 整体 TTFT P95",
            (b_main.get("ttft") or {}).get("p95_ms"),
            (c_main.get("ttft") or {}).get("p95_ms"),
            unit="ms",
            lower_is_better=True,
        ),
        _metric_row(
            ":30000 首卡片延迟 First-Op P50",
            (b_main.get("first_op") or {}).get("p50_ms"),
            (c_main.get("first_op") or {}).get("p50_ms"),
            unit="ms",
            lower_is_better=True,
        ),
        _metric_row(
            ":30000 解码步耗时 TPOT P50",
            (b_main.get("tpot") or {}).get("p50_ms"),
            (c_main.get("tpot") or {}).get("p50_ms"),
            unit="ms/tok",
            lower_is_better=True,
        ),
        _metric_row(
            ":30000 解码步耗时 TPOT P95",
            (b_main.get("tpot") or {}).get("p95_ms"),
            (c_main.get("tpot") or {}).get("p95_ms"),
            unit="ms/tok",
            lower_is_better=True,
        ),
        _metric_row(
            ":30000 单请求均速",
            b_main.get("mean_tok_per_sec"),
            c_main.get("mean_tok_per_sec"),
            unit="tok/s",
            lower_is_better=False,
        ),
        _metric_row(
            ":30000 系统聚合吞吐",
            b_main.get("aggregate_tok_per_sec"),
            c_main.get("aggregate_tok_per_sec"),
            unit="tok/s",
            lower_is_better=False,
        ),
        _metric_row(
            "Radix 冷首轮 Mean TTFT",
            (b_radix.get("cold_turns") or {}).get("mean_ms"),
            (c_radix.get("cold_turns") or {}).get("mean_ms"),
            unit="ms",
            lower_is_better=True,
        ),
        _metric_row(
            "Radix 热分支/回退 Mean TTFT",
            (b_radix.get("warm_turns") or {}).get("mean_ms"),
            (c_radix.get("warm_turns") or {}).get("mean_ms"),
            unit="ms",
            lower_is_better=True,
        ),
        _metric_row(
            "Radix 热轮次 Cached Token 占比",
            b_radix.get("mean_cached_token_ratio"),
            c_radix.get("mean_cached_token_ratio"),
            unit="ratio",
            lower_is_better=False,
        ),
        _metric_row(
            "SGLang /metrics cache_hit_rate",
            b_tel.get("cache_hit_rate"),
            c_tel.get("cache_hit_rate"),
            unit="ratio",
            lower_is_better=False,
        ),
        _metric_row(
            "SGLang /metrics kv_cache_usage",
            b_tel.get("kv_cache_usage"),
            c_tel.get("kv_cache_usage"),
            unit="ratio",
            lower_is_better=None,
        ),
        _metric_row(
            "KV 池 max_total_tokens",
            b_tel.get("max_total_tokens"),
            c_tel.get("max_total_tokens"),
            unit="tokens",
            lower_is_better=False,
        ),
        _metric_row(
            "GPU 显存水位 (Used)",
            (b_tel.get("gpu_vram") or {}).get("used_mib"),
            (c_tel.get("gpu_vram") or {}).get("used_mib"),
            unit="MiB",
            lower_is_better=True,
        ),
    ]

    if baseline_trace or candidate_trace:
        bt = baseline_trace or {}
        ct = candidate_trace or {}
        metrics_rows.extend(
            [
                _metric_row("Profiler GPU 忙碌率", bt.get("gpu_busy_pct"), ct.get("gpu_busy_pct"), unit="%", lower_is_better=False),
                _metric_row("Profiler CPU 调度空泡占比", bt.get("cpu_bubble_pct"), ct.get("cpu_bubble_pct"), unit="%", lower_is_better=True),
                _metric_row("Profiler XGrammar 去重墙钟", bt.get("xgrammar_wall_ms"), ct.get("xgrammar_wall_ms"), unit="ms", lower_is_better=True),
                _metric_row("Profiler Scheduler 去重墙钟", bt.get("scheduler_wall_ms"), ct.get("scheduler_wall_ms"), unit="ms", lower_is_better=True),
            ]
        )

    # 若报告包含并发阶梯，提取阶梯对照行
    b_sweep = {int(x["concurrency"]): x for x in ((baseline_report.get("sweep_summary") or {}).get("levels") or [])}
    c_sweep = {int(x["concurrency"]): x for x in ((candidate_report.get("sweep_summary") or {}).get("levels") or [])}
    sweep_rows: list[dict[str, Any]] = []
    for conc in sorted(set(b_sweep.keys()) | set(c_sweep.keys())):
        bs = b_sweep.get(conc) or {}
        cs = c_sweep.get(conc) or {}
        sweep_rows.append(
            {
                "concurrency": conc,
                "base_agg_tps": bs.get("aggregate_tok_per_sec"),
                "cand_agg_tps": cs.get("aggregate_tok_per_sec"),
                "base_ttft_p50_ms": bs.get("ttft_p50_ms"),
                "cand_ttft_p50_ms": cs.get("ttft_p50_ms"),
                "base_ttft_inflation": bs.get("ttft_p50_inflation_ratio"),
                "cand_ttft_inflation": cs.get("ttft_p50_inflation_ratio"),
                "base_tpot_p50_ms": bs.get("tpot_p50_ms"),
                "cand_tpot_p50_ms": cs.get("tpot_p50_ms"),
            }
        )

    failed_gates = [g for g in gates if not g["passed"]]
    return {
        "passed": len(failed_gates) == 0,
        "failed_gate_ids": [g["id"] for g in failed_gates],
        "failed_reasons": [g["detail"] for g in failed_gates],
        "gates": gates,
        "metrics_rows": metrics_rows,
        "sweep_rows": sweep_rows,
        "card_kind_comparison": {
            "baseline": b_dist,
            "candidate": c_dist,
            "tvd": kind_tvd,
            "missing_kinds": missing_kinds,
        },
        "meta": {
            "baseline_model": (baseline_report.get("endpoints") or {}).get("main_model"),
            "candidate_model": (candidate_report.get("endpoints") or {}).get("main_model"),
            "baseline_cases": baseline_report.get("cases_total"),
            "candidate_cases": candidate_report.get("cases_total"),
            "baseline_concurrency": baseline_report.get("concurrency"),
            "candidate_concurrency": candidate_report.get("concurrency"),
        },
    }


def _fmt_val(val: Any, unit: str = "") -> str:
    if val is None:
        return "N/A"
    if isinstance(val, float):
        txt = f"{val:.4f}" if unit == "ratio" else f"{val:.2f}"
    else:
        txt = str(val)
    return f"{txt} {unit}".strip() if unit and unit != "ratio" else txt


def _fmt_delta(delta: float | None, pct: float | None, unit: str = "") -> str:
    if delta is None:
        return "N/A"
    sign = "+" if delta > 0 else ""
    d_str = f"{sign}{delta:.4f}" if unit == "ratio" else f"{sign}{delta:.2f}"
    if pct is not None:
        p_sign = "+" if pct > 0 else ""
        return f"{d_str} ({p_sign}{pct:.2f}%)"
    return d_str


def render_comparison_markdown(
    comparison: dict[str, Any],
    *,
    baseline_label: str = "Baseline",
    candidate_label: str = "Candidate",
) -> str:
    """将消融对比结果渲染为标准 GitHub-Flavored Markdown 报告。"""
    verdict = "PASS（通过全部硬性语义回归门禁）" if comparison["passed"] else "FAIL（触发硬性语义退化门禁拦截）"
    meta = comparison["meta"]
    lines: list[str] = [
        "# Pensieve × SGLang 单变量消融对比报告",
        "",
        f"- **门禁综合判决**：**{verdict}**",
        f"- **{baseline_label}**：model=`{meta.get('baseline_model')}` | cases=`{meta.get('baseline_cases')}` | concurrency=`{meta.get('baseline_concurrency')}`",
        f"- **{candidate_label}**：model=`{meta.get('candidate_model')}` | cases=`{meta.get('candidate_cases')}` | concurrency=`{meta.get('candidate_concurrency')}`",
        "",
        "## 1. 硬性语义无损回归门禁（Semantic Regression Gates）",
        "",
        f"| 门禁项 | 状态 | {baseline_label} | {candidate_label} | 门禁阈值与判定说明 |",
        "| :--- | :---: | :--- | :--- | :--- |",
    ]
    for g in comparison["gates"]:
        badge = "PASS" if g["passed"] else "FAIL"
        b_disp = json.dumps(g["baseline"], ensure_ascii=False) if isinstance(g["baseline"], dict) else str(g["baseline"])
        c_disp = json.dumps(g["candidate"], ensure_ascii=False) if isinstance(g["candidate"], dict) else str(g["candidate"])
        lines.append(f"| {g['name']} | **{badge}** | `{b_disp}` | `{c_disp}` | {g['detail']} |")

    if comparison["failed_reasons"]:
        lines.extend(["", "### 门禁拦截退化明细", ""])
        for reason in comparison["failed_reasons"]:
            lines.append(f"- **退化项**：{reason}")

    lines.extend(
        [
            "",
            "## 2. 四层性能、缓存与资源水位对比",
            "",
            f"| 观测指标 | {baseline_label} | {candidate_label} | 变化量 (Delta / %) |",
            "| :--- | ---: | ---: | ---: |",
        ]
    )
    for row in comparison["metrics_rows"]:
        u = row["unit"]
        lines.append(
            f"| {row['metric']} | {_fmt_val(row['baseline'], u)} | {_fmt_val(row['candidate'], u)} | {_fmt_delta(row['delta'], row['delta_pct'], u)} |"
        )

    if comparison["sweep_rows"]:
        lines.extend(
            [
                "",
                "## 3. 多分支并发阶梯延迟膨胀与吞吐对比 (`--concurrency-sweep`)",
                "",
                f"| 并发度 | {baseline_label} 总吞吐 (tok/s) | {candidate_label} 总吞吐 (tok/s) | {baseline_label} TTFT P50 / 膨胀比 | {candidate_label} TTFT P50 / 膨胀比 | {baseline_label} TPOT P50 | {candidate_label} TPOT P50 |",
                "| :---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for srow in comparison["sweep_rows"]:
            b_inf = f"{_fmt_val(srow['base_ttft_p50_ms'], 'ms')} ({srow['base_ttft_inflation']}x)" if srow["base_ttft_p50_ms"] is not None else "N/A"
            c_inf = f"{_fmt_val(srow['cand_ttft_p50_ms'], 'ms')} ({srow['cand_ttft_inflation']}x)" if srow["cand_ttft_p50_ms"] is not None else "N/A"
            lines.append(
                f"| `{srow['concurrency']}` | {_fmt_val(srow['base_agg_tps'])} | {_fmt_val(srow['cand_agg_tps'])} | {b_inf} | {c_inf} | {_fmt_val(srow['base_tpot_p50_ms'], 'ms/tok')} | {_fmt_val(srow['cand_tpot_p50_ms'], 'ms/tok')} |"
            )

    kc = comparison["card_kind_comparison"]
    all_kinds = sorted(set(kc["baseline"].keys()) | set(kc["candidate"].keys()))
    if all_kinds:
        lines.extend(
            [
                "",
                f"## 4. 语义卡片类型分布对照（TVD = `{kc['tvd']:.4f}`）",
                "",
                f"| 卡片类型 (`kind`) | {baseline_label} 数量 | {candidate_label} 数量 | 差值 |",
                "| :--- | ---: | ---: | ---: |",
            ]
        )
        for k in all_kinds:
            bv = int(kc["baseline"].get(k, 0))
            cv = int(kc["candidate"].get(k, 0))
            diff = cv - bv
            sign = "+" if diff > 0 else ""
            lines.append(f"| `{k}` | {bv} | {cv} | {sign}{diff} |")

    return "\n".join(lines) + "\n"


def build_serving_command(
    *,
    sglang_python: str,
    base_url: str,
    model: str,
    tokenizer: str | None,
    dataset_path: Path,
    num_prompts: int,
    max_concurrency: int,
    output_file: Path | None,
    enable_profile: bool,
    profile_output_dir: str | None,
    profile_num_steps: int,
    profile_prefix: str,
    flush_cache: bool,
    admin_api_key: str | None = None,
) -> list[str]:
    cmd = [
        sglang_python,
        "-m",
        "sglang.benchmark.serving",
        "--backend",
        "sglang-oai-chat",
        "--base-url",
        _server_root(base_url),
        "--model",
        model,
        "--dataset-name",
        "openai",
        "--dataset-path",
        str(dataset_path),
        "--num-prompts",
        str(num_prompts),
        "--max-concurrency",
        str(max_concurrency),
        "--cache-report",
        "--output-details",
        "--disable-tqdm",
    ]
    if tokenizer:
        cmd.extend(["--tokenizer", tokenizer])
    if output_file is not None:
        cmd.extend(["--output-file", str(output_file)])
    if flush_cache:
        cmd.append("--flush-cache")
    if admin_api_key:
        cmd.extend(["--admin-api-key", admin_api_key])
    if enable_profile:
        cmd.extend(["--profile", "--profile-activities", "CPU", "GPU", "--profile-num-steps", str(profile_num_steps)])
        if profile_output_dir:
            cmd.extend(["--profile-output-dir", profile_output_dir])
        if profile_prefix:
            cmd.extend(["--profile-prefix", profile_prefix])
    return cmd


def build_mock_sglang_transport(dataset_path: Path = DEFAULT_DATASET) -> httpx.MockTransport:
    """构造零 GPU 确定性离线双端口 SGLang MockTransport（供 `replay --mock` 与无卡回归验收使用）。"""
    cases = load_replay_cases(dataset_path) if dataset_path.is_file() else []
    trivial_probes = [
        str(c.get("body") or "").strip()
        for c in cases
        if c.get("expected_should_update") is False and str(c.get("body") or "").strip()
    ]
    prompt_tokens_acc = 0
    cached_tokens_acc = 0
    req_seq = 0

    def _pick_valid_quote(text: str) -> str | None:
        cleaned = (text or "").strip()
        if not cleaned:
            return None
        for line in reversed(cleaned.splitlines()):
            seg = line.strip()
            if len(seg) >= 6 and not seg.startswith("【"):
                q = seg[: min(len(seg), 22)]
                if q in text:
                    return q
        q = cleaned[: min(len(cleaned), 18)]
        return q if q and q in text else None

    def _match_case(messages: list[dict[str, Any]], is_diverge: bool) -> dict[str, Any] | None:
        if not messages:
            return None
        last_user = str(messages[-1].get("content") or "")
        for c in cases:
            c_is_div = c.get("category") == "node_diverge" or isinstance(c.get("diverge"), dict)
            if c_is_div != is_diverge:
                continue
            if is_diverge:
                div = c.get("diverge") or {}
                up = str(div.get("user_prompt") or "")
                tid = str(div.get("target_node_id") or "")
                if (up and up in last_user) or (tid and f'"{tid}"' in last_user):
                    return c
            else:
                san_body, _ = sanitize_thinking_input(str(c.get("body") or ""))
                probe = san_body.strip()[-32:] if san_body.strip() else ""
                if probe and probe in last_user:
                    return c
        return None

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal prompt_tokens_acc, cached_tokens_acc, req_seq
        path = request.url.path
        if path in ("/flush_cache", "/start_profile", "/stop_profile", "/health"):
            return httpx.Response(200, json={"status": "ok"})
        if path == "/get_server_info":
            return httpx.Response(200, json={"max_total_num_tokens": 32768})
        if path == "/metrics":
            hit_rate = round(cached_tokens_acc / prompt_tokens_acc, 6) if prompt_tokens_acc > 0 else 0.0
            prom = (
                f'sglang:cache_hit_rate{{tp="0"}} {hit_rate}\n'
                f'sglang:cached_tokens_total{{tp="0"}} {cached_tokens_acc}\n'
                f'sglang:prompt_tokens_total{{tp="0"}} {prompt_tokens_acc}\n'
                'sglang:token_usage{tp="0"} 0.2750\n'
                'sglang:num_used_tokens{tp="0"} 9011\n'
                'sglang:max_total_num_tokens{tp="0"} 32768\n'
            )
            return httpx.Response(200, text=prom)
        if path == "/v1/decisions":
            body = json.loads(request.content.decode("utf-8"))
            msgs = body.get("messages") or []
            user_txt = str(msgs[-1].get("content") or "") if msgs else ""
            is_trivial = any(tok in user_txt for tok in trivial_probes)
            answers: dict[str, Any] = {}
            for q in body.get("questions", []):
                qid = q["id"]
                qtype = q["type"]
                if qtype == "yes_no":
                    yes_p = 0.06 if (qid == "should_update" and is_trivial) else 0.93
                    choice = "yes" if yes_p >= 0.5 else "no"
                    answers[qid] = {
                        "type": "yes_no",
                        "choice": choice,
                        "label_mass": 0.97,
                        "probabilities": {"yes": yes_p, "no": round(1.0 - yes_p, 4)},
                    }
                elif qtype == "choice":
                    opts = [o["name"] for o in q.get("options", [])] or ["framing"]
                    first = opts[0]
                    rest_p = round(0.12 / max(1, len(opts) - 1), 4) if len(opts) > 1 else 0.0
                    probs = {name: (0.88 if idx == 0 else rest_p) for idx, name in enumerate(opts)}
                    answers[qid] = {"type": "choice", "choice": first, "label_mass": 0.95, "probabilities": probs}
                else:
                    answers[qid] = {
                        "type": "score",
                        "score": 3,
                        "label_mass": 0.94,
                        "probabilities": {"1": 0.05, "2": 0.15, "3": 0.60, "4": 0.15, "5": 0.05},
                    }
            return httpx.Response(200, json={"answers": answers})
        if path == "/v1/chat/completions":
            req_seq += 1
            req_json = json.loads(request.content.decode("utf-8"))
            msgs = req_json.get("messages") or []
            schema_name = ((req_json.get("response_format") or {}).get("json_schema") or {}).get("name")
            is_div = schema_name == "thinking_node_divergence_ops"
            matched = _match_case(msgs, is_div)
            has_ckpt = any("[CHECKPOINT" in str(m.get("content", "")) for m in msgs)

            if is_div:
                div_cfg = (matched or {}).get("diverge") or {}
                parent_id = str(div_cfg.get("target_node_id") or "n_root")
                ref_docs = div_cfg.get("reference_docs") or {}
                ops_list: list[dict[str, Any]] = [
                    {
                        "op": "upsert_node",
                        "id": f"div_opt_{req_seq}",
                        "kind": "option",
                        "tag": "发散分支",
                        "icon": "🔀",
                        "label": "单变量消融备选路径",
                        "parent_id": parent_id,
                        "note": "围绕目标节点展开的可验证子假设",
                    },
                    {
                        "op": "upsert_node",
                        "id": f"div_con_{req_seq}",
                        "kind": "con",
                        "tag": "边界反例",
                        "icon": "⚠️",
                        "label": "高并发下需防草稿拒绝率反噬",
                        "parent_id": f"div_opt_{req_seq}",
                    },
                ]
                if isinstance(ref_docs, dict) and ref_docs:
                    src_id, doc_txt = next(iter(ref_docs.items()))
                    dq = _pick_valid_quote(str(doc_txt))
                    if dq:
                        ops_list[0]["evidence"] = {
                            "source_type": "inbox_doc",
                            "source_id": str(src_id),
                            "quote": dq,
                        }
                op_payload = json.dumps({"focus_angle": "定向发散与边界推演", "ops": ops_list}, ensure_ascii=False)
            else:
                raw_body = str((matched or {}).get("body") or "")
                q_str = _pick_valid_quote(raw_body)
                topo = str((matched or {}).get("expected_topology") or "tradeoff_decision")
                exp_kinds = list((matched or {}).get("expected_card_kinds") or [])
                root_id = f"m_root_{req_seq}"
                ops_list = [
                    {
                        "op": "upsert_node",
                        "id": root_id,
                        "kind": "issue",
                        "tag": "核心议题",
                        "icon": "🎯",
                        "label": "双模型推理与结构化思考权衡",
                        "parent_id": None,
                        "quote": q_str,
                    },
                    {
                        "op": "upsert_node",
                        "id": f"m_opt_{req_seq}",
                        "kind": "option" if "action" not in exp_kinds else "action",
                        "tag": "执行方案",
                        "icon": "🛠️",
                        "label": "锁定前缀缓存并执行门禁对账",
                        "parent_id": root_id,
                        "quote": q_str,
                    },
                ]
                if "formula" in exp_kinds or req_seq % 5 == 0:
                    ops_list.append(
                        {
                            "op": "upsert_node",
                            "id": f"m_fmt_{req_seq}",
                            "kind": "formula",
                            "tag": "关键公式",
                            "icon": "∑",
                            "label": "有效解码延迟关系",
                            "parent_id": root_id,
                            "latex": r"T_{\text{step}} = T_{\text{compute}} + T_{\text{mem}}",
                            "quote": q_str,
                        }
                    )
                if "conclusion" in exp_kinds or req_seq % 6 == 0:
                    ops_list.append(
                        {
                            "op": "upsert_node",
                            "id": f"m_conc_{req_seq}",
                            "kind": "conclusion",
                            "tag": "阶段结论",
                            "icon": "✅",
                            "label": "满足语义无损门禁后方可合入",
                            "parent_id": root_id,
                            "ai_review": "结论与实测约束一致，需持续监控尾延迟边界。",
                            "quote": q_str,
                        }
                    )
                else:
                    ops_list.append(
                        {
                            "op": "upsert_node",
                            "id": f"m_pro_{req_seq}",
                            "kind": "pro" if req_seq % 2 == 0 else "fact",
                            "tag": "关键依据",
                            "icon": "📌",
                            "label": "零输出门控与前缀对齐降低无效开销",
                            "parent_id": f"m_opt_{req_seq}",
                            "quote": q_str,
                        }
                    )
                op_payload = json.dumps(
                    {
                        "topology": topo,
                        "anchor_parent_id": None,
                        "active_topic": "思考图谱离线回放",
                        "is_new_topic": not has_ckpt,
                        "ops": ops_list,
                    },
                    ensure_ascii=False,
                )

            p_tok = 420 if has_ckpt else 260
            c_tok = 290 if has_ckpt else (60 if req_seq > 1 else 0)
            prompt_tokens_acc += p_tok
            cached_tokens_acc += c_tok
            mid = max(1, len(op_payload) // 2)
            sse = (
                f'data: {json.dumps({"choices": [{"delta": {"content": op_payload[:20]}}]}, ensure_ascii=False)}\n\n'
                f'data: {json.dumps({"choices": [{"delta": {"content": op_payload[20:mid]}}]}, ensure_ascii=False)}\n\n'
                f'data: {json.dumps({"choices": [{"delta": {"content": op_payload[mid:]}}]}, ensure_ascii=False)}\n\n'
                f'data: {json.dumps({"choices": [], "usage": {"prompt_tokens": p_tok, "completion_tokens": 48, "prompt_tokens_details": {"cached_tokens": c_tok}}})}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _print_replay_summary(report: dict[str, Any]) -> None:
    dec = report["decision_summary"]
    main = report["main_summary"]
    radix = main["radix_attention"]
    fsm = main.get("xgrammar_fsm_ttft") or {}
    tel = report.get("telemetry") or {}
    print("============================================================")
    print("Pensieve × SGLang 双端口思考图谱回放压测摘要")
    print(
        f"  回放集       : {report['dataset']} ({report['cases_total']} 条, "
        f"并发={report['concurrency']}, XGrammar={report['structured_output']})"
    )
    print(f"  总耗时       : {report['wall_seconds']} s")
    print(
        f"  :30001 门控  : n={dec['count']} | P50={dec['p50_ms']} ms | P95={dec['p95_ms']} ms | "
        f"P99={dec['p99_ms']} ms | fallback={dec['fallback_count']} | mean_mass={dec['mean_label_mass']}"
    )
    if dec["sidecar"]["count"]:
        print(f"  :30001 旁路  : n={dec['sidecar']['count']} | P50={dec['sidecar']['p50_ms']} ms | P95={dec['sidecar']['p95_ms']} ms")
    print(
        f"  :30000 主模  : ok={main['succeeded']}/{main['requests']} | JSON合规={main['json_compliance_rate']} | "
        f"合法Op={main['total_valid_ops']} | quote对齐={main.get('quote_alignment_rate')} | "
        f"均速={main['mean_tok_per_sec']} tok/s | 总吞吐={main.get('aggregate_tok_per_sec')} tok/s"
    )
    print(
        f"  TTFT / TPOT  : TTFT P50={main['ttft']['p50_ms']} ms (P95={main['ttft']['p95_ms']} ms) | "
        f"TPOT P50={main['tpot']['p50_ms']} ms/tok (P95={main['tpot']['p95_ms']} ms/tok) | "
        f"First-Op P50={main['first_op']['p50_ms']} ms"
    )
    print(
        f"  XGrammar 冷热: 首条冷编译 TTFT={fsm.get('first_request_cold_ttft_ms')} ms "
        f"(schema={fsm.get('first_request_schema')}) vs 后续热请求 P50={(fsm.get('subsequent_warm_ttft') or {}).get('p50_ms')} ms"
    )
    print(
        f"  Radix 前缀   : 冷首轮 TTFT={radix['cold_turns']['mean_ms']} ms vs "
        f"热分支/回退 TTFT={radix['warm_turns']['mean_ms']} ms | cached_ratio={radix['mean_cached_token_ratio']}"
    )
    m_after = tel.get("metrics_after") or {}
    if m_after.get("available"):
        print(
            f"  /metrics 快照: cache_hit_rate={tel.get('cache_hit_rate')} | "
            f"kv_cache_usage={tel.get('kv_cache_usage')} | max_total_tokens={tel.get('max_total_tokens')}"
        )
    else:
        print(
            f"  /metrics 快照: 不可用 ({m_after.get('reason')}) | "
            f"max_total_tokens={tel.get('max_total_tokens')} ({tel.get('max_total_tokens_source')})"
        )
    vram = tel.get("gpu_vram") or {}
    if vram.get("available"):
        print(f"  GPU 显存水位 : {vram.get('device_name')} | {vram.get('used_mib')}/{vram.get('total_mib')} MiB ({vram.get('used_pct')}%)")
    if "sweep_summary" in report:
        print("  并发阶梯汇总 :")
        for lv in report["sweep_summary"]["levels"]:
            print(
                f"    - c={lv['concurrency']}: 总吞吐={lv['aggregate_tok_per_sec']} tok/s "
                f"({lv['throughput_scaling_ratio']}x) | TTFT P50={lv['ttft_p50_ms']} ms "
                f"(膨胀={lv['ttft_p50_inflation_ratio']}x) | TPOT P50={lv['tpot_p50_ms']} ms/tok"
            )
    if report["profiler"]["enabled"]:
        print(f"  Profiler     : {'; '.join(report['profiler']['notes'])}")
    print("============================================================")


def _print_trace_summary(analysis: dict[str, Any]) -> None:
    print("============================================================")
    print("PyTorch Profiler / Chrome Trace 火焰图判读报告")
    print(f"  Trace 文件   : {analysis['trace_file']} ({analysis['file_size_bytes']} bytes)")
    print(f"  事件数       : {analysis['complete_events']} complete / {analysis['total_events']} total")
    print(f"  GPU 窗口     : {analysis['gpu_window_ms']} ms | GPU 忙碌 {analysis['gpu_busy_ms']} ms ({analysis['gpu_busy_pct']}%)")
    print(f"  CPU 调度空泡 : {analysis['cpu_bubble_ms']} ms ({analysis['cpu_bubble_pct']}%)")
    print(f"  XGrammar耗时 : {analysis['xgrammar_total_ms']} ms (去重墙钟 {analysis['xgrammar_wall_ms']} ms) | Scheduler 耗时: {analysis['scheduler_total_ms']} ms")
    if analysis["top_gpu_kernels"]:
        print("  Top GPU Kernels:")
        for row in analysis["top_gpu_kernels"][:5]:
            print(f"    - {row['total_ms']:8.3f} ms ({row['count']:4d}x) {row['name']}")
    if analysis["xgrammar_hotspots"]:
        print("  XGrammar 热点:")
        for row in analysis["xgrammar_hotspots"][:5]:
            print(f"    - {row['total_ms']:8.3f} ms ({row['count']:4d}x) {row['name']}")
    print(f"  可视化判读   : {analysis['viewer_hint']}")
    print("============================================================")


def main() -> None:
    parser = argparse.ArgumentParser(description="Pensieve × SGLang 压测回放、并发阶梯、消融对比与 PyTorch Profiler 工具")
    sub = parser.add_subparsers(dest="command", required=True)

    # 1) replay
    p_rep = sub.add_parser("replay", help="双端口回放思考图谱压测集（支持 --concurrency-sweep 与 /start_profile 抓包）")
    p_rep.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    p_rep.add_argument("--main-base-url", default=os.environ.get("PENSIEVE_LLM_BASE_URL", "http://127.0.0.1:30000/v1"))
    p_rep.add_argument("--main-model", default=os.environ.get("PENSIEVE_LLM_MODEL", "Qwen/Qwen3-4B-FP8"))
    p_rep.add_argument("--main-api-key", default=os.environ.get("PENSIEVE_LLM_API_KEY", "EMPTY"))
    p_rep.add_argument("--decision-base-url", default=os.environ.get("PENSIEVE_DECISION_BASE_URL", "http://127.0.0.1:30001"))
    p_rep.add_argument("--decision-model", default=os.environ.get("PENSIEVE_DECISION_MODEL", "Qwen/Qwen3-0.6B"))
    p_rep.add_argument("--decision-api-key", default=os.environ.get("PENSIEVE_DECISION_API_KEY", "EMPTY"))
    p_rep.add_argument("--categories", help="逗号分隔类别过滤")
    p_rep.add_argument("--limit", type=int, default=None)
    p_rep.add_argument("--concurrency", type=int, default=1)
    p_rep.add_argument("--concurrency-sweep", default=None, help="逗号分隔并发阶梯（如 1,4,8），自动测算延迟膨胀比与吞吐扩展比")
    p_rep.add_argument("--mock", action="store_true", help="使用内置确定性双端口 SGLang MockTransport 离线实测全链路")
    p_rep.add_argument("--no-structured-output", action="store_true")
    p_rep.add_argument("--skip-main", action="store_true")
    p_rep.add_argument("--skip-decision", action="store_true")
    p_rep.add_argument("--flush-cache", action="store_true")
    p_rep.add_argument("--profile", action="store_true")
    p_rep.add_argument("--profile-decision", action="store_true")
    p_rep.add_argument("--profile-output-dir", default=os.environ.get("SGLANG_TORCH_PROFILER_DIR"))
    p_rep.add_argument("--profile-num-steps", type=int, default=5)
    p_rep.add_argument("--profile-prefix", default="pensieve_replay")
    p_rep.add_argument("--admin-api-key", default=os.environ.get("PENSIEVE_SGLANG_ADMIN_API_KEY"))
    p_rep.add_argument(
        "--server-log-path",
        type=Path,
        default=Path(os.environ["PENSIEVE_SGLANG_MAIN_LOG"]) if os.environ.get("PENSIEVE_SGLANG_MAIN_LOG") else None,
        help="可选：SGLang 主模型启动日志路径（用于提取 max_total_tokens）",
    )
    p_rep.add_argument("--timeout", type=float, default=240.0, help="单条请求流式超时秒数（默认 240s，覆盖 35B c=8 长思考链）")
    p_rep.add_argument("--output", type=Path, default=None)

    # 2) export-openai
    p_exp = sub.add_parser("export-openai", help="导出 sglang.benchmark.serving --dataset-name openai JSONL")
    p_exp.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    p_exp.add_argument("--output", type=Path, required=True)
    p_exp.add_argument("--model", default=os.environ.get("PENSIEVE_LLM_MODEL", "Qwen/Qwen3-4B-FP8"))
    p_exp.add_argument("--no-structured-output", action="store_true")
    p_exp.add_argument("--categories", help="逗号分隔类别过滤")
    p_exp.add_argument("--limit", type=int, default=None)

    # 3) serving
    p_srv = sub.add_parser("serving", help="一键驱动 sglang.benchmark.serving + PyTorch Profiler")
    p_srv.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    p_srv.add_argument("--openai-jsonl", type=Path, default=ROOT / "data" / "bench-traces" / "pensieve_openai_requests.jsonl")
    p_srv.add_argument("--sglang-python", default=os.environ.get("PENSIEVE_SGLANG_PYTHON", sys.executable))
    p_srv.add_argument("--base-url", default=os.environ.get("PENSIEVE_LLM_BASE_URL", "http://127.0.0.1:30000/v1"))
    p_srv.add_argument("--model", default=os.environ.get("PENSIEVE_LLM_MODEL", "Qwen/Qwen3-4B-FP8"))
    p_srv.add_argument("--tokenizer", default=os.environ.get("PENSIEVE_BENCH_TOKENIZER"))
    p_srv.add_argument("--num-prompts", type=int, default=54)
    p_srv.add_argument("--max-concurrency", type=int, default=4)
    p_srv.add_argument("--no-structured-output", action="store_true")
    p_srv.add_argument("--flush-cache", action="store_true")
    p_srv.add_argument("--profile", action="store_true")
    p_srv.add_argument("--profile-output-dir", default=os.environ.get("SGLANG_TORCH_PROFILER_DIR"))
    p_srv.add_argument("--profile-num-steps", type=int, default=5)
    p_srv.add_argument("--profile-prefix", default="pensieve_serving")
    p_srv.add_argument("--admin-api-key", default=os.environ.get("PENSIEVE_SGLANG_ADMIN_API_KEY"))
    p_srv.add_argument("--output-file", type=Path, default=ROOT / "data" / "bench-traces" / "sglang_serving_result.jsonl")
    p_srv.add_argument("--dry-run", action="store_true")

    # 4) analyze-trace
    p_tr = sub.add_parser("analyze-trace", help="判读 PyTorch Profiler / Chrome Trace 火焰图")
    p_tr.add_argument("--trace", type=Path, required=True, help=".trace.json(.gz) 文件或所在目录")
    p_tr.add_argument("--top-k", type=int, default=12)
    p_tr.add_argument("--output", type=Path, default=None)

    # 5) compare
    p_cmp = sub.add_parser("compare", help="生成 Baseline vs Candidate Markdown 消融对比表并执行硬性语义回归门禁")
    p_cmp.add_argument("--baseline", type=Path, required=True, help="基线压测报告 JSON 路径或产物目录")
    p_cmp.add_argument("--candidate", type=Path, required=True, help="实验组压测报告 JSON 路径或产物目录")
    p_cmp.add_argument("--baseline-label", default="Baseline")
    p_cmp.add_argument("--candidate-label", default="Candidate")
    p_cmp.add_argument("--min-ops-ratio", type=float, default=1.0, help="合法 Op 总数最低保留比例（默认 1.0 零退化）")
    p_cmp.add_argument("--max-kind-tvd", type=float, default=0.25, help="卡片类型分布最大允许总变差距离 TVD（默认 0.25）")
    p_cmp.add_argument("--quote-rate-tolerance", type=float, default=0.0, help="quote Unicode 切片通过率最大允许容差（默认 0.0 零退化）")
    p_cmp.add_argument(
        "--min-quote-coverage-ratio",
        type=float,
        default=0.7,
        help="quote 校验覆盖条数最低保留比例（默认 0.7，防止大量漏填引文蒙混过关）",
    )
    p_cmp.add_argument("--output", type=Path, default=None, help="输出 Markdown 对比报告路径")
    p_cmp.add_argument("--json-output", type=Path, default=None, help="可选：输出结构化 JSON 对比判决路径")

    args = parser.parse_args()

    if args.command == "replay":
        cats = {c.strip() for c in args.categories.split(",") if c.strip()} if args.categories else None
        mock_transport = build_mock_sglang_transport(args.dataset) if args.mock else None
        if args.concurrency_sweep:
            levels = parse_concurrency_sweep(args.concurrency_sweep)
            report = asyncio.run(
                run_concurrency_sweep(
                    concurrency_levels=levels,
                    dataset_path=args.dataset,
                    main_base_url=args.main_base_url,
                    main_model=args.main_model,
                    main_api_key=args.main_api_key,
                    decision_base_url=args.decision_base_url,
                    decision_model=args.decision_model,
                    decision_api_key=args.decision_api_key,
                    categories=cats,
                    limit=args.limit,
                    structured_output=not args.no_structured_output,
                    skip_main=args.skip_main,
                    skip_decision=args.skip_decision,
                    flush_cache=args.flush_cache,
                    enable_profile=args.profile,
                    profile_decision=args.profile_decision,
                    profile_output_dir=args.profile_output_dir,
                    profile_num_steps=args.profile_num_steps,
                    profile_prefix=args.profile_prefix,
                    admin_api_key=args.admin_api_key,
                    server_log_path=args.server_log_path,
                    timeout=args.timeout,
                    transport=mock_transport,
                )
            )
        else:
            report = asyncio.run(
                run_replay_benchmark(
                    dataset_path=args.dataset,
                    main_base_url=args.main_base_url,
                    main_model=args.main_model,
                    main_api_key=args.main_api_key,
                    decision_base_url=args.decision_base_url,
                    decision_model=args.decision_model,
                    decision_api_key=args.decision_api_key,
                    categories=cats,
                    limit=args.limit,
                    concurrency=args.concurrency,
                    structured_output=not args.no_structured_output,
                    skip_main=args.skip_main,
                    skip_decision=args.skip_decision,
                    flush_cache=args.flush_cache,
                    enable_profile=args.profile,
                    profile_decision=args.profile_decision,
                    profile_output_dir=args.profile_output_dir,
                    profile_num_steps=args.profile_num_steps,
                    profile_prefix=args.profile_prefix,
                    admin_api_key=args.admin_api_key,
                    server_log_path=args.server_log_path,
                    timeout=args.timeout,
                    transport=mock_transport,
                )
            )
        _print_replay_summary(report)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"✓ 详细压测报告已写入：{args.output}")
        return

    if args.command == "export-openai":
        cats = {c.strip() for c in args.categories.split(",") if c.strip()} if args.categories else None
        summary = export_openai_dataset(
            args.dataset,
            args.output,
            model=args.model,
            structured_output=not args.no_structured_output,
            categories=cats,
            limit=args.limit,
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return

    if args.command == "serving":
        export_summary = export_openai_dataset(
            args.dataset,
            args.openai_jsonl,
            model=args.model,
            structured_output=not args.no_structured_output,
            limit=args.num_prompts,
            write_file=not args.dry_run,
        )
        cmd = build_serving_command(
            sglang_python=args.sglang_python,
            base_url=args.base_url,
            model=args.model,
            tokenizer=args.tokenizer,
            dataset_path=args.openai_jsonl,
            num_prompts=min(args.num_prompts, export_summary["exported_requests"]),
            max_concurrency=args.max_concurrency,
            output_file=args.output_file,
            enable_profile=args.profile,
            profile_output_dir=args.profile_output_dir,
            profile_num_steps=args.profile_num_steps,
            profile_prefix=args.profile_prefix,
            flush_cache=args.flush_cache,
            admin_api_key=args.admin_api_key,
        )
        if args.dry_run:
            redacted: list[str] = []
            mask_next = False
            for part in cmd:
                if mask_next:
                    redacted.append("<REDACTED>")
                    mask_next = False
                    continue
                redacted.append(part)
                if part == "--admin-api-key":
                    mask_next = True
            print(f"[DRY-RUN] EXPORT: {json.dumps(export_summary, ensure_ascii=False)}")
            print("[DRY-RUN] CMD:   ", " ".join(redacted))
            return
        if args.output_file:
            args.output_file.parent.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env.setdefault("NO_PROXY", "*")
        env.setdefault("no_proxy", "*")
        serving_start = time.time()
        if args.profile_output_dir:
            Path(args.profile_output_dir).mkdir(parents=True, exist_ok=True)
            env["SGLANG_TORCH_PROFILER_DIR"] = args.profile_output_dir
        subprocess.run(cmd, check=True, env=env)
        if args.profile and args.profile_output_dir and Path(args.profile_output_dir).is_dir():
            traces = find_trace_files(Path(args.profile_output_dir), since_epoch=serving_start - 1.0, prefix=args.profile_prefix)
            if traces:
                _print_trace_summary(analyze_trace_file(traces[0]))
        return

    if args.command == "analyze-trace":
        analysis = analyze_trace_file(args.trace, top_k=args.top_k)
        _print_trace_summary(analysis)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(analysis, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"✓ 火焰图分析 JSON 已写入：{args.output}")
        return

    if args.command == "compare":
        base_rep, base_trace = load_benchmark_bundle(args.baseline)
        cand_rep, cand_trace = load_benchmark_bundle(args.candidate)
        comparison = compare_benchmark_reports(
            base_rep,
            cand_rep,
            baseline_trace=base_trace,
            candidate_trace=cand_trace,
            min_ops_ratio=args.min_ops_ratio,
            max_kind_tvd=args.max_kind_tvd,
            quote_rate_tolerance=args.quote_rate_tolerance,
            min_quote_coverage_ratio=args.min_quote_coverage_ratio,
        )
        markdown = render_comparison_markdown(
            comparison,
            baseline_label=args.baseline_label,
            candidate_label=args.candidate_label,
        )
        print(markdown)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(markdown, encoding="utf-8")
            print(f"✓ Markdown 消融对比报告已写入：{args.output}")
        if args.json_output:
            args.json_output.parent.mkdir(parents=True, exist_ok=True)
            args.json_output.write_text(json.dumps(comparison, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if not comparison["passed"]:
            print(
                f"✗ 硬性语义回归门禁未通过（失败项={comparison['failed_gate_ids']}）："
                + " | ".join(comparison["failed_reasons"]),
                file=sys.stderr,
            )
            raise SystemExit(1)


if __name__ == "__main__":
    main()
