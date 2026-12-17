#!/usr/bin/env bash
# Pensieve × SGLang 一键压测与 PyTorch Profiler 火焰图抓包脚本（科目 1B）
# 用法：
#   ./scripts/benchmark_sglang_profile.sh --replay [--profile] [--limit 10]      # 双端口回放压测（:30001 + :30000）
#   ./scripts/benchmark_sglang_profile.sh --serving [--profile] [--dry-run]      # 驱动 sglang.benchmark.serving + Profiler
#   ./scripts/benchmark_sglang_profile.sh --analyze-trace <path-or-dir>          # 判读 .trace.json(.gz) CPU 空泡与 XGrammar 热点
# 常用环境变量：
#   PENSIEVE_LLM_BASE_URL=http://127.0.0.1:30000/v1
#   PENSIEVE_LLM_MODEL=Qwen/Qwen3-4B-FP8
#   PENSIEVE_DECISION_BASE_URL=http://127.0.0.1:30001
#   PENSIEVE_DECISION_MODEL=Qwen/Qwen3-0.6B
#   PENSIEVE_SGLANG_PYTHON=~/.venvs/sglang/bin/python
#   PENSIEVE_BENCH_TOKENIZER=~/models/pensieve-sglang/Qwen/Qwen3-4B-FP8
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
    --analyze-trace)
      MODE="analyze-trace"
      if (( $# < 2 )) || [[ -z "$2" ]]; then
        echo "错误：--analyze-trace 需要指定 Trace 文件或目录" >&2
        exit 2
      fi
      TRACE_TARGET="$2"
      shift 2
      ;;
    -h|--help)
      sed -n '2,14p' "$0"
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
    exec "$PYTHON_BIN" "$ROOT_DIR/tools/benchmark_thinking_sglang.py" replay \
      --profile-output-dir "$TRACE_DIR" \
      --output "$OUT_DIR/replay_report.json" \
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
    exec "$PYTHON_BIN" "$ROOT_DIR/tools/benchmark_thinking_sglang.py" analyze-trace \
      --trace "$TRACE_TARGET" \
      --output "$OUT_DIR/trace_analysis.json" \
      ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
    ;;
esac
