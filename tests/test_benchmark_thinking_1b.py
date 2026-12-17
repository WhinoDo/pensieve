"""科目 1B：思考图谱压测回放集、sglang.benchmark.serving 导出与 PyTorch Profiler 火焰图判读测试。"""

from __future__ import annotations

import asyncio
import gzip
import json
from pathlib import Path

import httpx
import pytest

from tools.benchmark_thinking_sglang import (
    DEFAULT_DATASET,
    analyze_trace_file,
    build_case_messages_and_payload,
    build_serving_command,
    export_openai_dataset,
    load_replay_cases,
    run_replay_benchmark,
)
from tools.build_thinking_benchmark_replay import build_replay_cases, validate_replay_cases


def test_committed_replay_dataset_matches_generator_and_covers_all_categories():
    assert DEFAULT_DATASET.is_file()
    cases = load_replay_cases(DEFAULT_DATASET)
    counts = validate_replay_cases(cases)
    assert len(cases) == 40
    assert counts == {
        "checkpoint_radix_hit": 10,
        "deletion_reconcile": 6,
        "initial_graph": 10,
        "multi_topic_switch": 8,
        "sidecar_rag": 6,
    }
    assert cases == build_replay_cases()


def test_export_openai_dataset_respects_qwen3_and_qwen4_invariants(tmp_path):
    q3_out = tmp_path / "q3.jsonl"
    summary_q3 = export_openai_dataset(DEFAULT_DATASET, q3_out, model="Qwen/Qwen3-4B-FP8", limit=12)
    assert summary_q3["exported_requests"] >= 10
    rows_q3 = [json.loads(ln) for ln in q3_out.read_text(encoding="utf-8").splitlines() if ln.strip()]
    for row in rows_q3:
        assert "messages" in row and len(row["messages"]) >= 2
        assert "response_format" in row
        assert "chat_template_kwargs" in row
        assert "reasoning_effort" not in row

    q4_out = tmp_path / "q4.jsonl"
    export_openai_dataset(DEFAULT_DATASET, q4_out, model="Qwen4-35B-A3B", limit=12)
    rows_q4 = [json.loads(ln) for ln in q4_out.read_text(encoding="utf-8").splitlines() if ln.strip()]
    for row in rows_q4:
        assert row["reasoning_effort"] in {"off", "low", "high", "xhigh"}
        assert row["reasoning_effort"] != "medium"
        assert "chat_template_kwargs" not in row


def test_replay_benchmark_with_mock_sglang_and_profile_hooks(tmp_path):
    called_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        called_paths.append(path)
        if path in ("/flush_cache", "/start_profile", "/stop_profile"):
            return httpx.Response(200, json={"status": "ok"})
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
            op_payload = json.dumps(
                {"ops": [{"op": "upsert_node", "id": "n1", "kind": "issue", "label": "压测节点", "parent_id": None}]},
                ensure_ascii=False,
            )
            sse = (
                f'data: {json.dumps({"choices": [{"delta": {"content": op_payload}}]})}\n\n'
                f'data: {json.dumps({"choices": [], "usage": {"prompt_tokens": 300, "completion_tokens": 24, "prompt_tokens_details": {"cached_tokens": 210 if is_warm else 0}}})}\n\n'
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
            categories={"checkpoint_radix_hit", "sidecar_rag"},
            limit=7,
            concurrency=2,
            flush_cache=True,
            enable_profile=True,
            profile_decision=True,
            profile_output_dir=str(tmp_path),
            transport=transport,
        )
    )
    assert report["cases_total"] == 7
    assert report["decision_summary"]["fallback_count"] == 0
    assert report["main_summary"]["succeeded"] == 7
    assert report["main_summary"]["json_compliance_rate"] == 1.0
    assert report["main_summary"]["radix_attention"]["mean_cached_token_ratio"] == pytest.approx(0.7, abs=0.01)
    assert report["profiler"]["main_started"] is True
    assert report["profiler"]["main_stopped"] is True
    assert "/start_profile" in called_paths and "/stop_profile" in called_paths


def test_analyze_trace_file_computes_gpu_busy_cpu_bubble_and_xgrammar_hotspots(tmp_path):
    trace_obj = {
        "traceEvents": [
            # GPU window: 1000..3000 us (2.0 ms), GPU busy: [1000,1600] U [2200,3000] = 1400 us (70%), bubble = 600 us (30%)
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
            # 两个真实 kernel：[1000,1500] 与 [2500,3000]，总窗口 2000us，真实 GPU busy = 1000us (50%)，bubble = 1000us (50%)
            {"ph": "X", "cat": "kernel", "name": "cutlass_gemm", "ts": 1000, "dur": 500},
            {"ph": "X", "cat": "kernel", "name": "flash_attn_fwd", "ts": 2500, "dur": 500},
            # 噪声 annotation 覆盖整个区间 [1000, 3000]：若误计为 GPU busy 会使 bubble 归零
            {"ph": "X", "cat": "gpu_user_annotation", "name": "sglang_step", "ts": 1000, "dur": 2000},
            {"ph": "X", "cat": "ac2g", "name": "cudaLaunchKernel", "ts": 1500, "dur": 900},
            # 嵌套 xgrammar 调用：[1600, 2100] (500us) 包含子事件 [1700, 2000] (300us)，去重墙钟应为 0.50ms 而非 0.80ms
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
        limit=38,
        only_updatable=True,
        write_file=False,
    )
    assert not dry_path.exists()
    assert summary["exported_requests"] == 38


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
