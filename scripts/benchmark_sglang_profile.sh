#!/usr/bin/env bash
# Pensieve × SGLang 一键压测、并发阶梯、消融对比与 PyTorch Profiler 火焰图抓包脚本（Track A-2）
# 用法：
#   ./scripts/benchmark_sglang_profile.sh --replay [--mock] [--profile] [--limit 10] [--concurrency-sweep 1,4,8]
#   ./scripts/benchmark_sglang_profile.sh --serving [--profile] [--dry-run]
#   ./scripts/benchmark_sglang_profile.sh --analyze-trace <path-or-dir>
#   ./scripts/benchmark_sglang_profile.sh --compare --baseline <dir_or_json> --candidate <dir_or_json> [--output <md_path>]
# 常用环境变量：
#   PENSIEVE_LLM_BASE_URL=http://127.0.0.1:30000/v1
#   PENSIEVE_LLM_MODEL=Qwen/Qwen3-4B-FP8
#   PENSIEVE_DECISION_BASE_URL=http://127.0.0.1:30001
#   PENSIEVE_DECISION_MODEL=Qwen/Qwen3-0.6B
#   PENSIEVE_SGLANG_PYTHON=~/.venvs/sglang/bin/python
#   PENSIEVE_BENCH_TOKENIZER=~/models/pensieve-sglang/Qwen/Qwen3-4B-FP8
#   PENSIEVE_SGLANG_MAIN_LOG=./data/sglang-logs/sglang-main.log
#   SGLANG_TORCH_PROFILER_DIR=./data/profiler-traces
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${PENSIEVE_PYTHON:-$ROOT_DIR/.venv/bin/python}"
if [[ ! -x "$PYTHON_BIN" ]]; then
  PYTHON_BIN="$(command -v python3 || command -v python)"
fi
SGLANG_PYTHON="${PENSIEVE_SGLANG_PYTHON:-$PYTHON_BIN}"
TRACE_DIR="${SGLANG_TORCH_PROFILER_DIR:-$ROOT_DIR/data/profiler-traces}"
OUT_DIR="${PENSIEVE_BENCH_OUT_DIR:-$ROOT_DIR/data/bench-traces}"

MODE="replay"
TRACE_TARGET=""
HAS_OUTPUT_ARG=0
EXTRA_ARGS=()

while (( $# > 0 )); do
  case "$1" in
    --replay)
      MODE="replay"
      shift
      ;;
    --serving)
      MODE="serving"
      shift
      ;;
    --compare)
      MODE="compare"
      shift
      ;;
    --analyze-trace)
      MODE="analyze-trace"
      if (( $# < 2 )) || [[ -z "$2" ]]; then
        echo "错误：--analyze-trace 需要指定 Trace 文件或目录" >&2
        exit 2
      fi
      TRACE_TARGET="$2"
      shift 2
      ;;
    --output|--output=*)
      HAS_OUTPUT_ARG=1
      EXTRA_ARGS+=("$1")
      if [[ "$1" == "--output" ]] && (( $# >= 2 )); then
        EXTRA_ARGS+=("$2")
        shift 2
      else
        shift
      fi
      ;;
    -h|--help)
      sed -n '2,16p' "$0"
      exit 0
      ;;
    *)
      EXTRA_ARGS+=("$1")
      shift
      ;;
  esac
done

mkdir -p "$OUT_DIR"
export SGLANG_TORCH_PROFILER_DIR="$TRACE_DIR"

case "$MODE" in
  replay)
    DEFAULT_OUT=()
    if (( HAS_OUTPUT_ARG == 0 )); then
      DEFAULT_OUT=(--output "$OUT_DIR/replay_report.json")
    fi
    exec "$PYTHON_BIN" "$ROOT_DIR/tools/benchmark_thinking_sglang.py" replay \
      --profile-output-dir "$TRACE_DIR" \
      ${DEFAULT_OUT[@]+"${DEFAULT_OUT[@]}"} \
      ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
    ;;
  serving)
    exec "$PYTHON_BIN" "$ROOT_DIR/tools/benchmark_thinking_sglang.py" serving \
      --sglang-python "$SGLANG_PYTHON" \
      --profile-output-dir "$TRACE_DIR" \
      --output-file "$OUT_DIR/sglang_serving_result.jsonl" \
      ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
    ;;
  analyze-trace)
    DEFAULT_OUT=()
    if (( HAS_OUTPUT_ARG == 0 )); then
      DEFAULT_OUT=(--output "$OUT_DIR/trace_analysis.json")
    fi
    exec "$PYTHON_BIN" "$ROOT_DIR/tools/benchmark_thinking_sglang.py" analyze-trace \
      --trace "$TRACE_TARGET" \
      ${DEFAULT_OUT[@]+"${DEFAULT_OUT[@]}"} \
      ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
    ;;
  compare)
    DEFAULT_OUT=()
    if (( HAS_OUTPUT_ARG == 0 )); then
      DEFAULT_OUT=(--output "$OUT_DIR/ablation_compare.md")
    fi
    exec "$PYTHON_BIN" "$ROOT_DIR/tools/benchmark_thinking_sglang.py" compare \
      ${DEFAULT_OUT[@]+"${DEFAULT_OUT[@]}"} \
      ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
    ;;
esac
