"""Pensieve × SGLang 思考图谱压测、sglang.benchmark.serving 驱动与 PyTorch Profiler 火焰图判读工具（科目 1B）。

支持 4 个子命令：
1. replay         ：双端口回放 seed/thinking_benchmark_replay.jsonl（:30001 门控/旁路 + :30000 流式 XGrammar + RadixAttention 命中 + 可选 /start_profile 抓包）
2. export-openai  ：将回放集编译为 `sglang.benchmark.serving --dataset-name openai` 原生 JSONL（自动适配 Qwen3/Qwen4）
3. serving        ：一键驱动 `python -m sglang.benchmark.serving` 与 `SGLANG_TORCH_PROFILER_DIR` 抓包（支持 --dry-run）
4. analyze-trace  ：零依赖解析 Chrome / Perfetto Trace (.trace.json / .trace.json.gz)，量化 GPU 利用率、CPU 调度空泡占比与 XGrammar/Scheduler 热点
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import math
import os
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.memory.sidecar_rag import SidecarCandidate
from server.thinking_graph import (
    DecisionGateClient,
    NdjsonGraphOpParser,
    ThinkingStreamClient,
    _should_trust_env,
    analyze_body_deletion,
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


def build_case_messages_and_payload(
    case: dict[str, Any],
    *,
    model: str,
    structured_output: bool = True,
    gate_decision: Any = None,
    effort_override: str | None = None,
    stream: bool = True,
) -> tuple[list[dict[str, str]], dict[str, Any], bool]:
    """按线上 thinking.py 完全同构逻辑构造单条回放用例的 messages 与 /v1/chat/completions 请求体。"""
    body = str(case.get("body") or "")
    prev_body = str(case.get("prev_body") or "")
    current_graph = normalize_graph_state(case.get("current_graph"))
    ancestor_chain = list(case.get("ancestor_chain") or [])
    sanitized_body, ambient_meta = sanitize_thinking_input(body)

    deletion = analyze_body_deletion(prev_body, body)
    allow_remove = bool(current_graph["nodes"]) and deletion.is_significant
    profile_snapshot = ""
    if ancestor_chain and isinstance(ancestor_chain[0], dict):
        profile_snapshot = str(ancestor_chain[0].get("profile_snapshot") or "").strip()

    if gate_decision is not None:
        profile = gate_decision.profile
        thinking_move = gate_decision.thinking_move
        entry_mode = gate_decision.entry_mode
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

    messages = build_prefix_aligned_messages(
        ancestor_chain,
        current_body=sanitized_body,
        current_graph=current_graph,
        thinking_move=thinking_move,
        entry_mode=entry_mode,
        deleted_text=deletion.deleted_text if allow_remove else "",
        profile_snapshot=profile_snapshot,
        ambient_meta=ambient_meta or None,
    )
    stream_client = ThinkingStreamClient(base_url="http://127.0.0.1:30000/v1", model=model)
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
) -> dict[str, Any]:
    """直接以 SSE 流式请求 :30000/v1/chat/completions，精确统计 TTFT、First-Op、JSON 合规率与 cached_tokens。"""
    _, payload, allow_remove = build_case_messages_and_payload(
        case,
        model=model,
        structured_output=structured_output,
        gate_decision=gate_decision,
        effort_override=effort_override,
        stream=True,
    )
    body = str(case.get("body") or "")
    current_graph = normalize_graph_state(case.get("current_graph"))
    parser = NdjsonGraphOpParser(body)
    headers = {"content-type": "application/json"}
    if api_key:
        headers["authorization"] = f"Bearer {api_key}"

    started = time.perf_counter()
    ttft_ms: float | None = None
    first_op_ms: float | None = None
    valid_ops = 0
    content_chunks: list[str] = []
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
        first_op_ms = None
        valid_ops = 0
        content_chunks = []
        usage = {}
        parser = NdjsonGraphOpParser(body)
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
                    delta = choices[0].get("delta") or {}
                    text_piece = delta.get("content") or ""
                    reasoning_piece = delta.get("reasoning_content") or ""
                    if (text_piece or reasoning_piece) and ttft_ms is None:
                        ttft_ms = (time.perf_counter() - started) * 1000.0
                    if text_piece:
                        content_chunks.append(text_piece)
                        for _op in parser.feed(text_piece):
                            valid_ops += 1
                            if first_op_ms is None:
                                first_op_ms = (time.perf_counter() - started) * 1000.0
                for _op in parser.flush():
                    valid_ops += 1
                    if first_op_ms is None:
                        first_op_ms = (time.perf_counter() - started) * 1000.0
                error_text = None
                break
        except Exception as exc:  # noqa: BLE001
            error_text = f"{type(exc).__name__}: {exc}"
            break

    total_ms = (time.perf_counter() - started) * 1000.0
    full_content = "".join(content_chunks).strip()

    # 校验 XGrammar JSON 合规性（单对象 {"ops":[...]} 或 NDJSON 行）
    json_valid = False
    if full_content and error_text is None:
        try:
            parsed_obj = json.loads(full_content)
            json_valid = isinstance(parsed_obj, dict) and isinstance(parsed_obj.get("ops"), list)
        except json.JSONDecodeError:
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

    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    prompt_details = usage.get("prompt_tokens_details") or {}
    cached_tokens = int(prompt_details.get("cached_tokens") or usage.get("cached_tokens") or 0)
    tok_per_sec = round(completion_tokens / max(total_ms / 1000.0, 1e-3), 2) if completion_tokens > 0 else None

    return {
        "ok": error_text is None,
        "error": error_text,
        "ttft_ms": round(ttft_ms, 2) if ttft_ms is not None else None,
        "first_op_ms": round(first_op_ms, 2) if first_op_ms is not None else None,
        "total_ms": round(total_ms, 2),
        "valid_ops": valid_ops,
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
    timeout: float = 90.0,
    transport: httpx.AsyncBaseTransport | None = None,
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

        async def run_one(case: dict[str, Any]) -> dict[str, Any]:
            async with sem:
                entry: dict[str, Any] = {
                    "case_id": case["case_id"],
                    "category": case["category"],
                    "session_group": case["session_group"],
                    "turn_index": case["turn_index"],
                    "expects_radix_hit": bool(case.get("expects_radix_hit")),
                    "gate": None,
                    "sidecar": None,
                    "main": None,
                }
                gate_obj: Any = None
                if not skip_decision:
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
                    case.get("expected_should_update") is not False
                    or (entry["gate"] is not None and entry["gate"]["should_update"])
                )
                if should_call_main:
                    entry["main"] = await _run_single_main_stream(
                        main_http,
                        main_base_url=main_base_url,
                        api_key=main_api_key,
                        case=case,
                        model=main_model,
                        structured_output=structured_output,
                        gate_decision=gate_obj,
                    )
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
                    ok, code, msg = await _post_control(main_http, f"{main_root}/stop_profile", admin_api_key=admin_api_key)
                    profile_meta["main_stopped"] = ok
                    profile_meta["notes"].append(f"main /stop_profile -> ok={ok} http={code} {msg}".strip())
                if profile_meta["decision_started"]:
                    ok, code, msg = await _post_control(dec_http, f"{decision_root}/stop_profile", admin_api_key=admin_api_key)
                    profile_meta["decision_stopped"] = ok
                    profile_meta["notes"].append(f"decision /stop_profile -> ok={ok} http={code} {msg}".strip())

    # 汇总核心指标
    gate_ms_list = [r["gate"]["gate_ms"] for r in results if r["gate"] is not None]
    gate_fallbacks = sum(1 for r in results if r["gate"] is not None and r["gate"]["fallback"])
    gate_masses = [r["gate"]["label_mass"] for r in results if r["gate"] is not None]
    sidecar_ms_list = [r["sidecar"]["sidecar_ms"] for r in results if r["sidecar"] is not None]

    main_rows = [r for r in results if r["main"] is not None]
    main_ok_rows = [r for r in main_rows if r["main"]["ok"]]
    ttft_list = [r["main"]["ttft_ms"] for r in main_ok_rows if r["main"]["ttft_ms"] is not None]
    first_op_list = [r["main"]["first_op_ms"] for r in main_ok_rows if r["main"]["first_op_ms"] is not None]
    total_ms_list = [r["main"]["total_ms"] for r in main_ok_rows]
    tps_list = [r["main"]["tok_per_sec"] for r in main_ok_rows if r["main"]["tok_per_sec"] is not None]
    json_valid_count = sum(1 for r in main_ok_rows if r["main"]["json_valid"])
    total_valid_ops = sum(int(r["main"]["valid_ops"]) for r in main_ok_rows)

    radix_cold_ttft = [
        r["main"]["ttft_ms"]
        for r in main_ok_rows
        if r["category"] == "checkpoint_radix_hit" and not r["expects_radix_hit"] and r["main"]["ttft_ms"] is not None
    ]
    radix_warm_ttft = [
        r["main"]["ttft_ms"]
        for r in main_ok_rows
        if r["category"] == "checkpoint_radix_hit" and r["expects_radix_hit"] and r["main"]["ttft_ms"] is not None
    ]
    radix_warm_ratios = [
        r["main"]["cache_hit_ratio"]
        for r in main_ok_rows
        if r["category"] == "checkpoint_radix_hit"
        and r["expects_radix_hit"]
        and r["main"]["cache_hit_ratio"] is not None
    ]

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
            "succeeded": len(main_ok_rows),
            "failed": len(main_rows) - len(main_ok_rows),
            "json_valid_count": json_valid_count,
            "json_compliance_rate": round(json_valid_count / len(main_ok_rows), 4) if main_ok_rows else None,
            "total_valid_ops": total_valid_ops,
            "ttft": summarize_ms(ttft_list),
            "first_op": summarize_ms(first_op_list),
            "e2e_latency": summarize_ms(total_ms_list),
            "mean_tok_per_sec": round(sum(tps_list) / len(tps_list), 2) if tps_list else None,
            "radix_attention": {
                "cold_turns": summarize_ms(radix_cold_ttft),
                "warm_turns": summarize_ms(radix_warm_ttft),
                "mean_cached_token_ratio": (
                    round(sum(radix_warm_ratios) / len(radix_warm_ratios), 4) if radix_warm_ratios else None
                ),
            },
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
    # 若有 GPU 区间，按首个 GPU kernel 到最后一个 GPU kernel 的窗口测算真实 GPU 忙碌率与 CPU 调度空泡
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


def _print_replay_summary(report: dict[str, Any]) -> None:
    dec = report["decision_summary"]
    main = report["main_summary"]
    radix = main["radix_attention"]
    print("============================================================")
    print("Pensieve × SGLang 双端口思考图谱回放压测摘要")
    print(f"  回放集       : {report['dataset']} ({report['cases_total']} 条, 并发={report['concurrency']}, XGrammar={report['structured_output']})")
    print(f"  总耗时       : {report['wall_seconds']} s")
    print(
        f"  :30001 门控  : n={dec['count']} | P50={dec['p50_ms']} ms | P95={dec['p95_ms']} ms | "
        f"P99={dec['p99_ms']} ms | fallback={dec['fallback_count']} | mean_mass={dec['mean_label_mass']}"
    )
    if dec["sidecar"]["count"]:
        print(f"  :30001 旁路  : n={dec['sidecar']['count']} | P50={dec['sidecar']['p50_ms']} ms | P95={dec['sidecar']['p95_ms']} ms")
    print(
        f"  :30000 主模  : ok={main['succeeded']}/{main['requests']} | JSON合规={main['json_compliance_rate']} | "
        f"合法Op={main['total_valid_ops']} | 吞吐={main['mean_tok_per_sec']} tok/s"
    )
    print(
        f"  TTFT / 首卡  : TTFT P50={main['ttft']['p50_ms']} ms (P95={main['ttft']['p95_ms']} ms) | "
        f"First-Op P50={main['first_op']['p50_ms']} ms"
    )
    print(
        f"  Radix 前缀   : 冷首轮 TTFT={radix['cold_turns']['mean_ms']} ms vs "
        f"热分支/回退 TTFT={radix['warm_turns']['mean_ms']} ms | cached_ratio={radix['mean_cached_token_ratio']}"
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
    print(f"  XGrammar耗时 : {analysis['xgrammar_total_ms']} ms | Scheduler 耗时: {analysis['scheduler_total_ms']} ms")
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
    parser = argparse.ArgumentParser(description="Pensieve × SGLang 压测回放与 PyTorch Profiler 工具")
    sub = parser.add_subparsers(dest="command", required=True)

    # 1) replay
    p_rep = sub.add_parser("replay", help="双端口回放思考图谱压测集（支持 /start_profile 抓包）")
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
    p_srv.add_argument("--num-prompts", type=int, default=38)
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

    args = parser.parse_args()

    if args.command == "replay":
        cats = {c.strip() for c in args.categories.split(",") if c.strip()} if args.categories else None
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


if __name__ == "__main__":
    main()
