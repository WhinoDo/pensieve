"""科目 1B & Track A-2：思考图谱 56 条压测回放集、四层指标、并发阶梯、compare 消融门禁与火焰图判读测试。"""

from __future__ import annotations

import asyncio
import copy
import gzip
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from tools.benchmark_thinking_sglang import (
    DEFAULT_DATASET,
    ROOT,
    analyze_trace_file,
    build_case_messages_and_payload,
    build_serving_command,
    compare_benchmark_reports,
    export_openai_dataset,
    extract_max_total_tokens_from_log,
    fetch_sglang_metrics_snapshot,
    load_benchmark_bundle,
    load_replay_cases,
    parse_concurrency_sweep,
    parse_gpu_vram_output,
    parse_prometheus_metrics,
    render_comparison_markdown,
    run_concurrency_sweep,
    run_replay_benchmark,
)
from tools.build_thinking_benchmark_replay import (
    VALID_DIVERGE_MODES,
    VALID_TOPOLOGIES,
    build_replay_cases,
    validate_replay_cases,
)


def test_committed_replay_dataset_matches_generator_and_covers_v2_schema():
    assert DEFAULT_DATASET.is_file()
    raw_lines = DEFAULT_DATASET.read_text(encoding="utf-8").splitlines()
    assert 52 <= len(raw_lines) <= 60
    cases = load_replay_cases(DEFAULT_DATASET)
    counts = validate_replay_cases(cases)
    assert len(cases) == 56
    assert counts == {
        "checkpoint_radix_hit": 11,
        "deletion_reconcile": 7,
        "initial_graph": 12,
        "multi_topic_switch": 10,
        "node_diverge": 9,
        "sidecar_rag": 7,
    }
    assert 8 <= counts["node_diverge"] <= 10
    assert cases == build_replay_cases()

    # 显式校验 5 类 topology、跨轮次 topology 切换、5 类发散模式、formula(latex) 与 conclusion(ai_review)
    topos = {c["expected_topology"] for c in cases}
    assert topos == VALID_TOPOLOGIES
    by_session: dict[str, list[str]] = {}
    for c in cases:
        by_session.setdefault(c["session_group"], []).append(c["expected_topology"])
    assert any(len(set(seq)) >= 2 for seq in by_session.values())

    diverge_cases = [c for c in cases if c["category"] == "node_diverge"]
    assert {c["diverge"]["mode"] for c in diverge_cases} == VALID_DIVERGE_MODES

    has_formula_latex = any(
        any(n.get("kind") == "formula" and n.get("latex") for n in c["current_graph"].get("nodes", []))
        or "formula" in (c.get("expected_card_kinds") or [])
        for c in cases
    )
    has_conclusion_review = any(
        any(n.get("kind") == "conclusion" and n.get("ai_review") for n in c["current_graph"].get("nodes", []))
        or "conclusion" in (c.get("expected_card_kinds") or [])
        for c in cases
    )
    assert has_formula_latex
    assert has_conclusion_review


def test_build_case_messages_and_payload_supports_node_diverge_schema():
    diverge_cases = load_replay_cases(DEFAULT_DATASET, categories={"node_diverge"})
    assert 8 <= len(diverge_cases) <= 10
    open_book = next(c for c in diverge_cases if c["diverge"].get("reference_chunks"))
    messages, payload, allow_remove = build_case_messages_and_payload(
        open_book,
        model="Qwen4-35B-A3B",
        structured_output=True,
    )
    assert allow_remove is False
    assert payload["max_tokens"] >= 2048
    assert payload["response_format"]["json_schema"]["name"] == "thinking_node_divergence_ops"
    assert any("参考文献原文片段" in m["content"] for m in messages)


def test_export_openai_dataset_respects_qwen3_and_qwen4_invariants(tmp_path):
    q3_out = tmp_path / "q3.jsonl"
    summary_q3 = export_openai_dataset(DEFAULT_DATASET, q3_out, model="Qwen/Qwen3-4B-FP8", limit=16)
    assert summary_q3["exported_requests"] == 16
    rows_q3 = [json.loads(ln) for ln in q3_out.read_text(encoding="utf-8").splitlines() if ln.strip()]
    for row in rows_q3:
        assert "messages" in row and len(row["messages"]) >= 2
        assert "response_format" in row
        assert "chat_template_kwargs" in row
        assert "reasoning_effort" not in row

    q4_out = tmp_path / "q4.jsonl"
    export_openai_dataset(DEFAULT_DATASET, q4_out, model="Qwen4-35B-A3B", categories={"node_diverge", "initial_graph"}, limit=16)
    rows_q4 = [json.loads(ln) for ln in q4_out.read_text(encoding="utf-8").splitlines() if ln.strip()]
    schema_names = {r["response_format"]["json_schema"]["name"] for r in rows_q4}
    assert "thinking_graph_ops" in schema_names
    assert "thinking_node_divergence_ops" in schema_names
    for row in rows_q4:
        assert row["reasoning_effort"] in {"off", "low", "high", "xhigh"}
        assert row["reasoning_effort"] != "medium"
        assert "chat_template_kwargs" not in row
        if row["reasoning_effort"] == "off":
            assert "custom_params" not in row
        else:
            assert isinstance(row.get("custom_params"), dict)
            assert row["custom_params"]["thinking_budget"] in {512, 1024, 1536}
            assert row["max_tokens"] - row["custom_params"]["thinking_budget"] >= 2048


def test_parse_prometheus_metrics_log_tokens_and_gpu_vram():
    prom_text = """
# HELP sglang:cache_hit_rate Prefix cache hit rate
# TYPE sglang:cache_hit_rate gauge
sglang:cache_hit_rate{model_name="Qwen4-35B-A3B",tp_rank="0"} 0.6825
# TYPE sglang:token_usage gauge
sglang:token_usage{model_name="Qwen4-35B-A3B"} 0.415
sglang:num_used_tokens{model_name="Qwen4-35B-A3B"} 12450
sglang:max_total_num_tokens{model_name="Qwen4-35B-A3B"} 30000
sglang:num_running_reqs{model_name="Qwen4-35B-A3B"} 4
sglang:gen_throughput{model_name="Qwen4-35B-A3B"} 92.4
"""
    parsed = parse_prometheus_metrics(prom_text)
    assert parsed["cache_hit_rate"] == pytest.approx(0.6825)
    assert parsed["kv_cache_usage"] == pytest.approx(0.415)
    assert parsed["num_used_tokens"] == 12450
    assert parsed["max_total_num_tokens"] == 30000
    assert parsed["gen_throughput"] == pytest.approx(92.4)

    # Counter fallback when cache_hit_rate gauge is absent
    counter_only = parse_prometheus_metrics(
        "sglang:cached_tokens_total 750\nsglang:prompt_tokens_total 1000\nsglang:kv_cache_usage 0.25\n"
    )
    assert counter_only["cache_hit_rate"] == pytest.approx(0.75)
    assert counter_only["kv_cache_usage"] == pytest.approx(0.25)

    nv = parse_gpu_vram_output("nvidia-smi", "NVIDIA GeForce RTX 4070 SUPER, 10694, 12282, 1304\n")
    assert nv["available"] is True
    assert nv["used_mib"] == pytest.approx(10694.0)
    assert nv["total_mib"] == pytest.approx(12282.0)

    rocm = parse_gpu_vram_output(
        "rocm-smi",
        json.dumps({"card0": {"VRAM Total Memory (B)": "51522895872", "VRAM Total Used Memory (B)": "38654705664"}}),
    )
    assert rocm["available"] is True
    assert rocm["total_mib"] == pytest.approx(49136.0, abs=1.0)
    assert rocm["used_mib"] == pytest.approx(36864.0, abs=1.0)

    amdsmi = parse_gpu_vram_output(
        "amd-smi",
        json.dumps(
            [
                {
                    "gpu": 0,
                    "asic": {"market_name": "AMD Radeon PRO W7900 Dual Slot"},
                    "mem_usage": {
                        "total_vram": {"value": 49152, "unit": "MB"},
                        "used_vram": {"value": 35840, "unit": "MB"},
                    },
                }
            ]
        ),
    )
    assert amdsmi["available"] is True
    assert amdsmi["used_mib"] == pytest.approx(35840.0)
    assert amdsmi["total_mib"] == pytest.approx(49152.0)


def test_metrics_graceful_degradation_on_404_and_log_extraction(tmp_path):
    log_file = tmp_path / "sglang-main.log"
    log_file.write_text(
        "[2026-12-26 10:00:01] Init memory pool, #max-total-token: 17980, kv_cache_dtype=fp8\n"
        "[2026-12-26 10:00:03] max_total_num_tokens=28640\n",
        encoding="utf-8",
    )
    extracted = extract_max_total_tokens_from_log(log_file)
    assert extracted["max_total_tokens"] == 28640
    assert extracted["source"] == "log:sglang-main.log"

    def handler_404(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "Not Found"})

    async def _probe():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_404)) as client:
            return await fetch_sglang_metrics_snapshot(client, "http://127.0.0.1:30000")

    snap = asyncio.run(_probe())
    assert snap["available"] is False
    assert snap["http_status"] == 404
    assert "metrics_not_enabled" in snap["reason"]


def test_replay_benchmark_tracks_tpot_cold_fsm_metrics_and_diverge(tmp_path):
    called_paths: list[str] = []
    log_path = tmp_path / "sglang-main.log"
    log_path.write_text("KV cache initialized: max_total_num_tokens=24576\n", encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        called_paths.append(path)
        if path in ("/flush_cache", "/start_profile", "/stop_profile"):
            return httpx.Response(200, json={"status": "ok"})
        if path == "/metrics":
            prom = (
                'sglang:cache_hit_rate{tp="0"} 0.64\n'
                'sglang:token_usage{tp="0"} 0.32\n'
            )
            return httpx.Response(200, text=prom)
        if path == "/get_server_info":
            return httpx.Response(200, json={"max_total_num_tokens": 24576})
        if path == "/v1/decisions":
            body = json.loads(request.content.decode("utf-8"))
            answers: dict[str, object] = {}
            for q in body.get("questions", []):
                qid = q["id"]
                qtype = q["type"]
                if qtype == "yes_no":
                    answers[qid] = {"type": "yes_no", "choice": "yes", "label_mass": 0.96, "probabilities": {"yes": 0.92, "no": 0.08}}
                elif qtype == "choice":
                    first = q["options"][0]["name"]
                    probs = {opt["name"]: (0.85 if i == 0 else 0.15 / max(1, len(q["options"]) - 1)) for i, opt in enumerate(q["options"])}
                    answers[qid] = {"type": "choice", "choice": first, "label_mass": 0.94, "probabilities": probs}
                else:
                    answers[qid] = {"type": "score", "score": 3, "label_mass": 0.91, "probabilities": {"1": 0.05, "2": 0.15, "3": 0.60, "4": 0.15, "5": 0.05}}
            return httpx.Response(200, json={"answers": answers})
        if path == "/v1/chat/completions":
            req_json = json.loads(request.content.decode("utf-8"))
            is_warm = any("[CHECKPOINT" in str(m.get("content", "")) for m in req_json.get("messages", []))
            schema_name = ((req_json.get("response_format") or {}).get("json_schema") or {}).get("name")
            if schema_name == "thinking_node_divergence_ops":
                op_payload = json.dumps(
                    {
                        "focus_angle": "深挖算子与边界",
                        "ops": [
                            {
                                "op": "upsert_node",
                                "id": "d_1",
                                "kind": "formula",
                                "tag": "临界公式",
                                "icon": "∑",
                                "label": "投机收益不等式",
                                "parent_id": "nd_root",
                                "latex": r"\alpha > \alpha_{\text{crit}}",
                            }
                        ],
                    },
                    ensure_ascii=False,
                )
            else:
                op_payload = json.dumps(
                    {
                        "topology": "tradeoff_decision",
                        "anchor_parent_id": None,
                        "active_topic": "压测议题",
                        "is_new_topic": True,
                        "ops": [
                            {
                                "op": "upsert_node",
                                "id": "n1",
                                "kind": "issue",
                                "tag": "核心议题",
                                "icon": "🎯",
                                "label": "压测节点",
                                "parent_id": None,
                                "quote": None,
                            }
                        ],
                    },
                    ensure_ascii=False,
                )
            sse = (
                f'data: {json.dumps({"choices": [{"delta": {"content": op_payload[:16]}}]})}\n\n'
                f'data: {json.dumps({"choices": [{"delta": {"content": op_payload[16:]}}]})}\n\n'
                f'data: {json.dumps({"choices": [], "usage": {"prompt_tokens": 300, "completion_tokens": 25, "prompt_tokens_details": {"cached_tokens": 210 if is_warm else 0}}})}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    report = asyncio.run(
        run_replay_benchmark(
            dataset_path=DEFAULT_DATASET,
            main_base_url="http://127.0.0.1:30000/v1",
            main_model="Qwen/Qwen3-4B-FP8",
            main_api_key="EMPTY",
            decision_base_url="http://127.0.0.1:30001",
            decision_model="Qwen/Qwen3-0.6B",
            decision_api_key="EMPTY",
            categories={"checkpoint_radix_hit", "node_diverge"},
            limit=8,
            concurrency=2,
            flush_cache=True,
            enable_profile=True,
            profile_decision=True,
            profile_output_dir=str(tmp_path),
            server_log_path=log_path,
            transport=transport,
        )
    )
    assert report["cases_total"] == 8
    assert report["decision_summary"]["fallback_count"] == 0
    msum = report["main_summary"]
    assert msum["succeeded"] == 8
    assert msum["json_compliance_rate"] == 1.0
    assert msum["tpot"]["count"] == 8
    assert msum["tpot"]["p50_ms"] is not None
    assert msum["xgrammar_fsm_ttft"]["first_request_cold_ttft_ms"] is not None
    assert msum["xgrammar_fsm_ttft"]["subsequent_warm_ttft"]["count"] == 7
    assert report["telemetry"]["cache_hit_rate"] == pytest.approx(0.64)
    assert report["telemetry"]["kv_cache_usage"] == pytest.approx(0.32)
    assert report["telemetry"]["max_total_tokens"] == 24576
    assert report["profiler"]["main_started"] is True
    assert report["profiler"]["main_stopped"] is True
    assert "/start_profile" in called_paths and "/stop_profile" in called_paths


def test_concurrency_sweep_computes_inflation_and_scaling():
    assert parse_concurrency_sweep("1, 4, 8, 4") == [1, 4, 8]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/decisions":
            return httpx.Response(
                200,
                json={
                    "answers": {
                        "should_update": {"type": "yes_no", "choice": "yes", "label_mass": 0.98, "probabilities": {"yes": 0.95, "no": 0.05}},
                        "thinking_move": {"type": "choice", "choice": "framing", "label_mass": 0.95, "probabilities": {"framing": 0.9, "branching": 0.1}},
                        "complexity": {"type": "score", "score": 2, "label_mass": 0.95, "probabilities": {"0": 0.1, "1": 0.8, "2": 0.1}},
                        "need_rag": {"type": "yes_no", "choice": "no", "label_mass": 0.98, "probabilities": {"yes": 0.05, "no": 0.95}},
                    }
                },
            )
        if request.url.path == "/v1/chat/completions":
            payload = json.dumps({"ops": [{"op": "upsert_node", "id": "n1", "kind": "issue", "label": "并发节点", "parent_id": None}]}, ensure_ascii=False)
            sse = (
                f'data: {json.dumps({"choices": [{"delta": {"content": payload}}]})}\n\n'
                f'data: {json.dumps({"choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 20}})}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})
        return httpx.Response(404)

    sweep_report = asyncio.run(
        run_concurrency_sweep(
            concurrency_levels=[1, 4],
            dataset_path=DEFAULT_DATASET,
            main_base_url="http://127.0.0.1:30000/v1",
            main_model="Qwen/Qwen3-4B-FP8",
            main_api_key="EMPTY",
            decision_base_url="http://127.0.0.1:30001",
            decision_model="Qwen/Qwen3-0.6B",
            decision_api_key="EMPTY",
            categories={"initial_graph"},
            limit=4,
            transport=httpx.MockTransport(handler),
        )
    )
    assert sweep_report["concurrency_sweep"] == [1, 4]
    levels = sweep_report["sweep_summary"]["levels"]
    assert [lv["concurrency"] for lv in levels] == [1, 4]
    assert levels[0]["ttft_p50_inflation_ratio"] == pytest.approx(1.0)
    assert levels[1]["aggregate_tok_per_sec"] > 0
    assert set(sweep_report["runs_by_concurrency"].keys()) == {"1", "4"}


def test_compare_markdown_and_hard_semantic_regression_gates(tmp_path):
    base_report = {
        "mode": "replay",
        "dataset": str(DEFAULT_DATASET),
        "cases_total": 12,
        "concurrency": 1,
        "endpoints": {"main_model": "Qwen4-35B-A3B"},
        "decision_summary": {"p50_ms": 18.2, "p95_ms": 26.4, "fallback_count": 0},
        "main_summary": {
            "requests": 10,
            "succeeded": 10,
            "failed": 0,
            "json_valid_count": 10,
            "json_compliance_rate": 1.0,
            "schema_fallback_count": 0,
            "total_valid_ops": 36,
            "total_solid_nodes": 32,
            "card_kind_distribution": {
                "issue": 10,
                "option": 8,
                "pro": 4,
                "con": 4,
                "formula": 3,
                "conclusion": 3,
                "action": 4,
            },
            "quote_checked_count": 30,
            "quote_verified_count": 30,
            "quote_alignment_rate": 1.0,
            "ttft": {"p50_ms": 145.0, "p95_ms": 220.0},
            "xgrammar_fsm_ttft": {
                "first_request_cold_ttft_ms": 480.0,
                "subsequent_warm_ttft": {"p50_ms": 138.0},
            },
            "tpot": {"p50_ms": 14.5, "p95_ms": 18.0},
            "first_op": {"p50_ms": 390.0},
            "mean_tok_per_sec": 68.5,
            "aggregate_tok_per_sec": 68.5,
            "radix_attention": {
                "cold_turns": {"mean_ms": 190.0},
                "warm_turns": {"mean_ms": 95.0},
                "mean_cached_token_ratio": 0.72,
            },
        },
        "telemetry": {
            "cache_hit_rate": 0.68,
            "kv_cache_usage": 0.31,
            "max_total_tokens": 32768,
            "gpu_vram": {"used_mib": 36200.0},
        },
    }

    # 1) 正向优化 Candidate：延迟下降、吞吐上升、语义无损 -> PASS 且 CLI exit code 0
    good_cand = copy.deepcopy(base_report)
    good_cand["main_summary"]["ttft"]["p50_ms"] = 112.0
    good_cand["main_summary"]["xgrammar_fsm_ttft"]["first_request_cold_ttft_ms"] = 210.0
    good_cand["main_summary"]["tpot"]["p50_ms"] = 11.8
    good_cand["main_summary"]["mean_tok_per_sec"] = 84.2
    good_cand["main_summary"]["total_valid_ops"] = 37

    base_dir = tmp_path / "baseline_dir"
    cand_dir = tmp_path / "candidate_dir"
    base_dir.mkdir()
    cand_dir.mkdir()
    (base_dir / "replay_report.json").write_text(json.dumps(base_report), encoding="utf-8")
    (cand_dir / "replay_report.json").write_text(json.dumps(good_cand), encoding="utf-8")

    loaded_rep, _ = load_benchmark_bundle(base_dir)
    assert loaded_rep["cases_total"] == 12
    cmp_ok = compare_benchmark_reports(base_report, good_cand)
    assert cmp_ok["passed"] is True
    md = render_comparison_markdown(cmp_ok, baseline_label="H0-Base", candidate_label="H1-SlimSchema")
    assert "PASS（通过全部硬性语义回归门禁）" in md
    assert "H1-SlimSchema" in md
    assert ":30000 解码步耗时 TPOT P50" in md

    out_md = tmp_path / "compare_pass.md"
    cli_pass = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools" / "benchmark_thinking_sglang.py"),
            "compare",
            "--baseline",
            str(base_dir),
            "--candidate",
            str(cand_dir),
            "--output",
            str(out_md),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert cli_pass.returncode == 0, cli_pass.stderr
    assert out_md.is_file()

    # 2) 四类语义退化必须全部触发 FAIL 且 CLI 返回非 0 退出码
    bad_json = copy.deepcopy(good_cand)
    bad_json["main_summary"]["json_compliance_rate"] = 0.95
    assert "json_compliance_100pct" in compare_benchmark_reports(base_report, bad_json)["failed_gate_ids"]

    bad_ops = copy.deepcopy(good_cand)
    bad_ops["main_summary"]["total_valid_ops"] = 28
    assert "valid_ops_non_degraded" in compare_benchmark_reports(base_report, bad_ops)["failed_gate_ids"]

    bad_kinds = copy.deepcopy(good_cand)
    bad_kinds["main_summary"]["card_kind_distribution"].pop("formula")
    cmp_bad_kinds = compare_benchmark_reports(base_report, bad_kinds)
    assert "card_kind_distribution" in cmp_bad_kinds["failed_gate_ids"]
    assert "formula" in cmp_bad_kinds["card_kind_comparison"]["missing_kinds"]

    bad_quote = copy.deepcopy(good_cand)
    bad_quote["main_summary"]["quote_alignment_rate"] = 0.85
    bad_quote_path = tmp_path / "bad_quote.json"
    bad_quote_path.write_text(json.dumps(bad_quote), encoding="utf-8")
    cli_fail = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools" / "benchmark_thinking_sglang.py"),
            "compare",
            "--baseline",
            str(base_dir),
            "--candidate",
            str(bad_quote_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert cli_fail.returncode != 0
    assert "quote_unicode_slice_alignment" in cli_fail.stderr


def test_analyze_trace_file_computes_gpu_busy_cpu_bubble_and_xgrammar_hotspots(tmp_path):
    trace_obj = {
        "traceEvents": [
            {"ph": "X", "cat": "kernel", "name": "triton_poi_fused_attn", "ts": 1000, "dur": 600},
            {"ph": "X", "cat": "kernel", "name": "cutlass_gemm_fp8", "ts": 2200, "dur": 800},
            {"ph": "X", "cat": "python_function", "name": "xgrammar::apply_token_bitmask_inplace", "ts": 1620, "dur": 450},
            {"ph": "X", "cat": "cpu_op", "name": "Scheduler.get_next_batch_to_run", "ts": 2080, "dur": 110},
        ]
    }
    gz_path = tmp_path / "sample.trace.json.gz"
    with gzip.open(gz_path, "wt", encoding="utf-8") as fh:
        json.dump(trace_obj, fh)

    analysis = analyze_trace_file(tmp_path)
    assert analysis["trace_file"] == str(gz_path)
    assert analysis["gpu_window_ms"] == pytest.approx(2.0, abs=0.01)
    assert analysis["gpu_busy_ms"] == pytest.approx(1.4, abs=0.01)
    assert analysis["gpu_busy_pct"] == pytest.approx(70.0, abs=0.1)
    assert analysis["cpu_bubble_ms"] == pytest.approx(0.6, abs=0.01)
    assert analysis["cpu_bubble_pct"] == pytest.approx(30.0, abs=0.1)
    assert analysis["xgrammar_total_ms"] == pytest.approx(0.45, abs=0.01)
    assert analysis["scheduler_total_ms"] == pytest.approx(0.11, abs=0.01)
    assert analysis["xgrammar_hotspots"][0]["name"] == "xgrammar::apply_token_bitmask_inplace"


def test_build_serving_command_includes_profile_and_tokenizer(tmp_path):
    cmd = build_serving_command(
        sglang_python="/opt/sglang/bin/python",
        base_url="http://127.0.0.1:30000/v1",
        model="Qwen/Qwen3-4B-FP8",
        tokenizer="/models/Qwen/Qwen3-4B-FP8",
        dataset_path=tmp_path / "req.jsonl",
        num_prompts=20,
        max_concurrency=4,
        output_file=tmp_path / "out.jsonl",
        enable_profile=True,
        profile_output_dir="/tmp/traces",
        profile_num_steps=5,
        profile_prefix="pensieve_test",
        flush_cache=True,
    )
    joined = " ".join(cmd)
    assert "-m sglang.benchmark.serving" in joined
    assert "--dataset-name openai" in joined
    assert "--tokenizer /models/Qwen/Qwen3-4B-FP8" in joined
    assert "--profile-output-dir /tmp/traces" in joined
    assert "--cache-report" in joined


def test_analyze_trace_ignores_gpu_user_annotation_and_deduplicates_nested_xgrammar(tmp_path):
    """H2 回归：gpu_user_annotation 跨空闲区不得遮蔽 CPU Bubble，嵌套 xgrammar 需计算去重 wall_ms。"""
    trace_obj = {
        "traceEvents": [
            {"ph": "X", "cat": "kernel", "name": "cutlass_gemm", "ts": 1000, "dur": 500},
            {"ph": "X", "cat": "kernel", "name": "flash_attn_fwd", "ts": 2500, "dur": 500},
            {"ph": "X", "cat": "gpu_user_annotation", "name": "sglang_step", "ts": 1000, "dur": 2000},
            {"ph": "X", "cat": "ac2g", "name": "cudaLaunchKernel", "ts": 1500, "dur": 900},
            {"ph": "X", "cat": "python_function", "name": "xgrammar::outer", "ts": 1600, "dur": 500},
            {"ph": "X", "cat": "python_function", "name": "xgrammar::inner", "ts": 1700, "dur": 300},
        ]
    }
    gz_path = tmp_path / "h2.trace.json.gz"
    with gzip.open(gz_path, "wt", encoding="utf-8") as fh:
        json.dump(trace_obj, fh)

    analysis = analyze_trace_file(tmp_path)
    assert analysis["gpu_busy_pct"] == pytest.approx(50.0, abs=0.1)
    assert analysis["cpu_bubble_pct"] == pytest.approx(50.0, abs=0.1)
    assert analysis["xgrammar_total_ms"] == pytest.approx(0.80, abs=0.01)
    assert analysis["xgrammar_wall_ms"] == pytest.approx(0.50, abs=0.01)


def test_export_openai_dataset_filters_before_limit_and_respects_dry_run_no_write(tmp_path):
    """M3/M4 回归：先过滤 only_updatable 再截断 limit；write_file=False 不落盘。"""
    dry_path = tmp_path / "should_not_exist.jsonl"
    summary = export_openai_dataset(
        DEFAULT_DATASET,
        dry_path,
        model="Qwen/Qwen3-4B-FP8",
        limit=54,
        only_updatable=True,
        write_file=False,
    )
    assert not dry_path.exists()
    assert summary["exported_requests"] == 54


def test_replay_benchmark_calls_stop_profile_even_on_request_failure(tmp_path):
    """M4 回归：压测中途出现网络/HTTP 异常时 finally 仍须发送 /stop_profile，防止远端 Profiler 锁死。"""
    called_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        called_paths.append(path)
        if path in ("/flush_cache", "/start_profile", "/stop_profile"):
            return httpx.Response(200, json={"status": "ok"})
        if path == "/v1/decisions":
            return httpx.Response(500, text="boom")
        if path == "/v1/chat/completions":
            raise httpx.ConnectError("simulated network drop")
        return httpx.Response(404)

    report = asyncio.run(
        run_replay_benchmark(
            dataset_path=DEFAULT_DATASET,
            main_base_url="http://127.0.0.1:30000/v1",
            main_model="Qwen/Qwen3-4B-FP8",
            main_api_key="EMPTY",
            decision_base_url="http://127.0.0.1:30001",
            decision_model="Qwen/Qwen3-0.6B",
            decision_api_key="EMPTY",
            categories={"initial_graph"},
            limit=2,
            concurrency=1,
            enable_profile=True,
            profile_output_dir=str(tmp_path),
            transport=httpx.MockTransport(handler),
        )
    )
    assert report["profiler"]["main_started"] is True
    assert report["profiler"]["main_stopped"] is True
    assert "/stop_profile" in called_paths


def test_build_case_messages_and_payload_honors_gate_decision_profile():
    """M4 回归：payload 采样参数根据 0.6B gate_decision 动态构造。"""
    cases = load_replay_cases(DEFAULT_DATASET)
    case = cases[0]
    from server.thinking_graph import GateDecision, select_reasoning_profile

    gate = GateDecision(
        should_update=True,
        thinking_move="weighing",
        complexity=5,
        label_mass=0.45,
        need_rag=False,
        profile=select_reasoning_profile(5, 0.45, allow_xhigh=True),
        gate_ms=12.0,
        entry_mode="decision",
    )
    _, payload_q4, _ = build_case_messages_and_payload(case, model="Qwen4-35B-A3B", gate_decision=gate)
    assert payload_q4["reasoning_effort"] == "xhigh"
    _, payload_q3, _ = build_case_messages_and_payload(case, model="Qwen/Qwen3-4B-FP8", gate_decision=gate)
    assert payload_q3["chat_template_kwargs"] == {"enable_thinking": True}


def test_code_review_hardening_and_cli_mock_replay_compare_e2e(tmp_path):
    """覆盖严格单对象 JSON 合规性、quote 覆盖数流失拦截、Prometheus/VRAM 边界及 CLI --mock 全链路。"""
    # 1) Prometheus 不得将 max_token_usage 误匹配为 token_usage
    no_false_hit = parse_prometheus_metrics("sglang:max_token_usage 0.99\n")
    assert no_false_hit["kv_cache_usage"] is None

    # 2) rocm-smi N/A 字段与 amd-smi asic=null + KiB 单位容错
    rocm_na = parse_gpu_vram_output(
        "rocm-smi",
        json.dumps({"card0": {"VRAM Total Memory (B)": "N/A", "VRAM Total Used Memory (B)": "1024"}}),
    )
    assert rocm_na["available"] is False
    amd_kib = parse_gpu_vram_output(
        "amd-smi",
        json.dumps(
            [
                {
                    "gpu": 0,
                    "asic": None,
                    "mem_usage": {
                        "total_vram": {"value": 1048576, "unit": "KiB"},
                        "used_vram": {"value": 524288, "unit": "KiB"},
                    },
                }
            ]
        ),
    )
    assert amd_kib["available"] is True
    assert amd_kib["total_mib"] == pytest.approx(1024.0)
    assert amd_kib["used_mib"] == pytest.approx(512.0)

    # 3) structured_output=True 时若返回多行裸 NDJSON，json_valid 必须为 False
    def raw_ndjson_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            ndjson = (
                '{"op":"upsert_node","id":"n1","kind":"issue","label":"A","parent_id":null}\n'
                '{"op":"upsert_node","id":"n2","kind":"fact","label":"B","parent_id":"n1"}\n'
            )
            sse = f'data: {json.dumps({"choices": [{"delta": {"content": ndjson}}]})}\n\ndata: [DONE]\n\n'
            return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={"status": "ok"})

    rep_ndjson = asyncio.run(
        run_replay_benchmark(
            dataset_path=DEFAULT_DATASET,
            main_base_url="http://127.0.0.1:30000/v1",
            main_model="Qwen/Qwen3-4B-FP8",
            main_api_key="EMPTY",
            decision_base_url="http://127.0.0.1:30001",
            decision_model="Qwen/Qwen3-0.6B",
            decision_api_key="EMPTY",
            categories={"initial_graph"},
            limit=1,
            skip_decision=True,
            structured_output=True,
            transport=httpx.MockTransport(raw_ndjson_handler),
        )
    )
    assert rep_ndjson["main_summary"]["json_compliance_rate"] == 0.0

    # 4) CLI `replay --mock --concurrency-sweep 1,4,8` + `compare` 全链路实跑且退出码为 0，并校验 quote 覆盖流失拦截
    base_json = tmp_path / "mock_base.json"
    cand_json = tmp_path / "mock_sweep.json"
    cmp_md = tmp_path / "mock_ablation.md"

    r_base = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools" / "benchmark_thinking_sglang.py"),
            "replay",
            "--mock",
            "--output",
            str(base_json),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert r_base.returncode == 0, r_base.stderr

    r_cand = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools" / "benchmark_thinking_sglang.py"),
            "replay",
            "--mock",
            "--concurrency-sweep",
            "1,4,8",
            "--output",
            str(cand_json),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert r_cand.returncode == 0, r_cand.stderr

    r_cmp = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools" / "benchmark_thinking_sglang.py"),
            "compare",
            "--baseline",
            str(base_json),
            "--candidate",
            str(cand_json),
            "--output",
            str(cmp_md),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert r_cmp.returncode == 0, r_cmp.stderr
    assert cmp_md.is_file()

    # 构造 quote 覆盖数从 N 掉到 1 的退化报告，验证 Gate 4 准确拦截
    base_data = json.loads(base_json.read_text(encoding="utf-8"))
    dropped_quote = copy.deepcopy(base_data)
    dropped_quote["main_summary"]["quote_checked_count"] = 1
    dropped_quote["main_summary"]["quote_verified_count"] = 1
    dropped_quote["main_summary"]["quote_alignment_rate"] = 1.0
    cmp_drop = compare_benchmark_reports(base_data, dropped_quote)
    assert cmp_drop["passed"] is False
    assert "quote_unicode_slice_alignment" in cmp_drop["failed_gate_ids"]


def test_35b_long_cot_truncation_finish_reason_and_peak_vram_telemetry(monkeypatch):
    """回归验证（Loop 2 · 35B 长思考链截断与 c=8 峰值显存遥测）：
    1. 流式响应携带 reasoning_content 且最终以 finish_reason='length' 截断时，
       单条结果与 main_summary 必须精确记录 finish_reason、truncated_by_length、reasoning_chars、first_content_ms 与 truncated_count；
    2. 压测飞行途中采样到更高 GPU 显存占用时，telemetry.gpu_vram 必须保留 peak_used_mib 与 min_free_mib。
    """
    import tools.benchmark_thinking_sglang as bench_mod

    vram_samples = iter(
        [
            {"available": True, "tool": "nvidia-smi", "device_name": "A100", "used_mib": 34200.0, "total_mib": 40960.0, "free_mib": 6760.0, "used_pct": 83.5},
            {"available": True, "tool": "nvidia-smi", "device_name": "A100", "used_mib": 37950.0, "total_mib": 40960.0, "free_mib": 3010.0, "used_pct": 92.65},
            {"available": True, "tool": "nvidia-smi", "device_name": "A100", "used_mib": 34500.0, "total_mib": 40960.0, "free_mib": 6460.0, "used_pct": 84.23},
        ]
    )
    monkeypatch.setattr(
        bench_mod,
        "collect_gpu_vram_snapshot",
        lambda: next(vram_samples, {"available": True, "tool": "nvidia-smi", "device_name": "A100", "used_mib": 34500.0, "total_mib": 40960.0, "free_mib": 6460.0, "used_pct": 84.23}),
    )

    def truncated_cot_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/metrics":
            return httpx.Response(200, text="")
        if request.url.path == "/v1/chat/completions":
            sse = (
                'data: {"choices":[{"delta":{"reasoning_content":"深度推演第一段..."},"finish_reason":null}]}\n\n'
                'data: {"choices":[{"delta":{"reasoning_content":"继续耗尽预算..."},"finish_reason":null}]}\n\n'
                'data: {"choices":[{"delta":{"content":"{\\"topology\\":\\"tradeoff_decision\\",\\"ops\\":["},"finish_reason":"length"}],"usage":{"prompt_tokens":512,"completion_tokens":2048}}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})
        return httpx.Response(404)

    rep = asyncio.run(
        run_replay_benchmark(
            dataset_path=DEFAULT_DATASET,
            main_base_url="http://127.0.0.1:30000/v1",
            main_model="Qwen4-35B-A3B",
            main_api_key="EMPTY",
            decision_base_url="http://127.0.0.1:30001",
            decision_model="Qwen/Qwen3-0.6B",
            decision_api_key="EMPTY",
            categories={"initial_graph"},
            limit=1,
            skip_decision=True,
            structured_output=True,
            timeout=180.0,
            transport=httpx.MockTransport(truncated_cot_handler),
        )
    )
    row = rep["results"][0]["main"]
    assert row["finish_reason"] == "length"
    assert row["truncated_by_length"] is True
    assert row["reasoning_chars"] > 10
    assert row["first_content_ms"] is not None
    assert row["json_valid"] is False
    assert rep["main_summary"]["truncated_count"] == 1
    assert rep["telemetry"]["gpu_vram"]["peak_used_mib"] == 37950.0
    assert rep["telemetry"]["gpu_vram"]["min_free_mib"] == 3010.0

