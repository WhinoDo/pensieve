#!/usr/bin/env bash
# Pensieve 本地 SGLang 双模型一键启动脚本（ROCm W7900D 48GB / NVIDIA CUDA / 12GB 轻量档 / Mock）
# 用法：
#   ./scripts/start_local_sglang.sh                             # 自动探测 ROCm / CUDA（<=16GB 显存自动切 local-12g）并拉起 :30001 + :30000 + :8095
#   ./scripts/start_local_sglang.sh --profile local-12g         # 显式启用 12GB 显卡轻量档位（Qwen3-0.6B + Qwen3-4B-FP8）
#   ./scripts/start_local_sglang.sh --profile colab-w7900d-sim  # Colab A100/G4 模拟 W7900D 48GB 显存上限 + Triton 执行路径
#   ./scripts/start_local_sglang.sh --dry-run                   # 仅打印探测结果与实际启动命令，不拉起进程
#   ./scripts/start_local_sglang.sh --mock                      # 无 GPU 演示模式（内置 MockThinkingEngine）
# 常用环境变量：
#   PENSIEVE_BIND_HOST=0.0.0.0                       # 监听地址（默认 127.0.0.1；跨机联调设 0.0.0.0）
#   PENSIEVE_OFFLINE=1                               # 离线模式（默认 1；首次在线拉权重可设 0）
#   PENSIEVE_MAIN_MODEL=...                          # 主模型 ID 或本地目录路径
#   PENSIEVE_DECISION_MODEL=...                      # 决策模型 ID 或本地目录路径
#   PENSIEVE_MAIN_SERVED_NAME=...                    # 可选：主模型对外名称（传本地路径时建议设为 Qwen4-35B-A3B 或 Qwen/Qwen3-4B-FP8）
#   PENSIEVE_DECISION_SERVED_NAME=...                # 可选：决策模型对外名称（传本地路径时建议设为 Qwen/Qwen3-0.6B）
#   PENSIEVE_SPEC_ALGO=EAGLE|NEXTN|none              # 可选：ROCm / Colab 模拟档投机算法（可设 NEXTN 或 none 关闭对照）
#   PENSIEVE_SPEC_STEPS=3                            # 可选：投机步数（配合 PENSIEVE_SPEC_DRAFT_TOKENS / PENSIEVE_SPEC_EAGLE_TOPK）
#   PENSIEVE_PLE_OFFLOAD_BACKEND=file|pinned|none    # 可选：显式覆盖 Qwen4 PLE 嵌入表卸载后端
#   SGLANG_TORCH_PROFILER_DIR=...                    # 可选：PyTorch Profiler 火焰图 Trace 输出目录（支持 /start_profile 抓包）
#   PENSIEVE_SGLANG_ADMIN_API_KEY=...                # 可选：SGLang 1.0+ 管理接口密钥（启用 /start_profile 与 /update_weights_from_disk 必需）
#   PENSIEVE_ROCM_DISABLE_AITER=1                    # 可选（ROCm RDNA3）：禁用 AITER 算子（导出 SGLANG_USE_AITER=0 AITER_ENABLE=0）
#   PENSIEVE_ROCM_DISABLE_FUSED_MLA=1                # 可选（ROCm RDNA3）：禁用融合 MLA 路径（导出 SGLANG_ROCM_FUSED_DECODE_MLA=0 SGLANG_DISABLE_FUSED_MLA=1）
#   PENSIEVE_ATTENTION_BACKEND=triton                # 可选：显式指定/覆盖 Attention 后端（如 triton，自动防重复传参）
#   PENSIEVE_DISABLE_CUDA_GRAPH=1                    # 可选（ROCm / Colab）：为 :30000 主模型附加 --disable-cuda-graph
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_DIR="${PENSIEVE_LOG_DIR:-$ROOT_DIR/data/sglang-logs}"
DRY_RUN=0
MOCK_MODE="${PENSIEVE_THINKING_MOCK:-0}"
PROFILE="${PENSIEVE_PROFILE:-auto}"

while (( $# > 0 )); do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --mock)
      MOCK_MODE=1
      shift
      ;;
    --profile)
      if (( $# < 2 )) || [[ -z "$2" ]]; then
        echo "错误：--profile 需要指定档位名称（auto | local-12g | competition | rocm-w7900d | cuda-qwen4 | colab-w7900d-sim）" >&2
        exit 2
      fi
      PROFILE="$2"
      shift 2
      ;;
    --profile=*)
      PROFILE="${1#--profile=}"
      shift
      ;;
    -h|--help)
      sed -n '2,24p' "$0"
      exit 0
      ;;
    *)
      echo "未知参数：$1" >&2
      exit 2
      ;;
  esac
done

COLAB_W7900D_SIM=0
case "$PROFILE" in
  auto|local-12g|competition) ;;
  rocm-w7900d)
    PROFILE="competition"
    export PENSIEVE_GPU_BACKEND="${PENSIEVE_GPU_BACKEND:-rocm}"
    ;;
  cuda-qwen4)
    PROFILE="competition"
    export PENSIEVE_GPU_BACKEND="${PENSIEVE_GPU_BACKEND:-cuda}"
    ;;
  colab-w7900d-sim)
    COLAB_W7900D_SIM=1
    ;;
  *)
    echo "未知档位：${PROFILE}（可选：auto | local-12g | competition | rocm-w7900d | cuda-qwen4 | colab-w7900d-sim）" >&2
    exit 2
    ;;
esac

# 默认开启断网离线模式（赛事评审环境无公网）；若需在线拉权重可显式传 PENSIEVE_OFFLINE=0
export PENSIEVE_OFFLINE="${PENSIEVE_OFFLINE:-1}"
if [[ "$PENSIEVE_OFFLINE" == "1" ]]; then
  export HF_HUB_OFFLINE=1
  export TRANSFORMERS_OFFLINE=1
  export SGLANG_DISABLE_USAGE_STATS=1
fi

PYTHON_BIN="${PENSIEVE_PYTHON:-$ROOT_DIR/.venv/bin/python}"
if [[ ! -x "$PYTHON_BIN" ]]; then
  PYTHON_BIN="$(command -v python3 || command -v python)"
fi
SGLANG_PYTHON="${PENSIEVE_SGLANG_PYTHON:-$PYTHON_BIN}"
# 当通过 PENSIEVE_SGLANG_PYTHON 指定未激活的独立虚拟环境（如 Colab /content/.venv-sglang/bin/python）时，
# 自动将其 bin 目录加入 PATH，防止 SGLang JIT 算子编译调用 ninja 等内置工具报 FileNotFoundError
if [[ "$SGLANG_PYTHON" == */* && -x "$SGLANG_PYTHON" ]]; then
  _sglang_bin_dir="$(cd "$(dirname "$SGLANG_PYTHON")" 2>/dev/null && pwd || true)"
  if [[ -n "$_sglang_bin_dir" && ":$PATH:" != *":${_sglang_bin_dir}:"* ]]; then
    export PATH="${_sglang_bin_dir}:$PATH"
  fi
fi

BIND_HOST="${PENSIEVE_BIND_HOST:-127.0.0.1}"
if [[ "$BIND_HOST" == "0.0.0.0" || "$BIND_HOST" == "::" ]]; then
  PROBE_HOST="127.0.0.1"
else
  PROBE_HOST="$BIND_HOST"
fi

MAIN_PORT="${PENSIEVE_MAIN_PORT:-30000}"
DECISION_PORT="${PENSIEVE_DECISION_PORT:-30001}"
APP_PORT="${PENSIEVE_APP_PORT:-8095}"
DECISION_MODEL="${PENSIEVE_DECISION_MODEL:-Qwen/Qwen3-0.6B}"

detect_gpu_backend() {
  if [[ -n "${PENSIEVE_GPU_BACKEND:-}" ]]; then
    echo "$PENSIEVE_GPU_BACKEND"
    return
  fi
  if command -v rocm-smi >/dev/null 2>&1 || command -v rocminfo >/dev/null 2>&1 || [[ -e /dev/kfd ]]; then
    echo "rocm"
    return
  fi
  if command -v nvidia-smi >/dev/null 2>&1; then
    echo "cuda"
    return
  fi
  echo "cpu"
}

detect_avail_ram_gb() {
  if [[ -n "${PENSIEVE_AVAIL_RAM_GB:-}" ]]; then
    echo "$PENSIEVE_AVAIL_RAM_GB"
    return
  fi
  if command -v free >/dev/null 2>&1; then
    free -g | awk '/^Mem:/ {print ($7 != "" ? $7 : $4)}'
    return
  fi
  if command -v sysctl >/dev/null 2>&1; then
    local bytes
    bytes="$(sysctl -n hw.memsize 2>/dev/null || echo 0)"
    echo $(( bytes / 1024 / 1024 / 1024 ))
    return
  fi
  echo 32
}

detect_cuda_vram_gb() {
  if [[ -n "${PENSIEVE_GPU_VRAM_GB:-}" ]]; then
    echo "$PENSIEVE_GPU_VRAM_GB"
    return
  fi
  if command -v nvidia-smi >/dev/null 2>&1; then
    local mib
    mib="$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits 2>/dev/null | head -n 1 | tr -dc '0-9')"
    if [[ -n "$mib" ]]; then
      echo $(( mib / 1024 ))
      return
    fi
  fi
  echo 48
}

detect_cuda_compute_major() {
  local raw="${PENSIEVE_CUDA_COMPUTE_CAP:-}"
  if [[ -z "$raw" ]] && command -v nvidia-smi >/dev/null 2>&1; then
    raw="$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null | head -n 1 | tr -d '[:space:]')"
  fi
  if [[ -n "$raw" ]]; then
    local major="${raw%%.*}"
    major="$(printf '%s' "$major" | tr -dc '0-9')"
    if [[ -n "$major" ]]; then
      echo "$major"
      return
    fi
  fi
  # 无 nvidia-smi 的 dry-run 测试环境默认按 SM90 (H200/Hopper) 处理
  echo 9
}

GPU_BACKEND="$(detect_gpu_backend)"
AVAIL_RAM_GB="$(detect_avail_ram_gb)"
CUDA_VRAM_GB="$(detect_cuda_vram_gb)"
CUDA_COMPUTE_MAJOR="$(detect_cuda_compute_major)"

# 判断是否命中 12GB 本地平替档位或 Qwen3 主模型兼容模式（正式比赛 48GB W7900D 与大显存 CUDA 保持零退化）
LOCAL_12G_PROFILE=0
if [[ "$PROFILE" == "local-12g" ]]; then
  LOCAL_12G_PROFILE=1
elif [[ "$PROFILE" == "auto" && "$GPU_BACKEND" == "cuda" ]] && (( CUDA_VRAM_GB <= 16 )); then
  LOCAL_12G_PROFILE=1
fi

if [[ -n "${PENSIEVE_MAIN_MODEL:-}" ]]; then
  MAIN_MODEL="$PENSIEVE_MAIN_MODEL"
elif (( LOCAL_12G_PROFILE == 1 )); then
  MAIN_MODEL="Qwen/Qwen3-4B-FP8"
else
  MAIN_MODEL="Qwen4-35B-A3B"
fi

MAIN_SERVED_NAME="${PENSIEVE_MAIN_SERVED_NAME:-$MAIN_MODEL}"
DECISION_SERVED_NAME="${PENSIEVE_DECISION_SERVED_NAME:-$DECISION_MODEL}"

MAIN_MODEL_LOWER="$(printf '%s' "$MAIN_MODEL" | tr '[:upper:]' '[:lower:]')"
MAIN_SERVED_LOWER="$(printf '%s' "$MAIN_SERVED_NAME" | tr '[:upper:]' '[:lower:]')"
IS_QWEN3_MAIN=0
if [[ ( "$MAIN_MODEL_LOWER" == *qwen3* || "$MAIN_SERVED_LOWER" == *qwen3* || "$MAIN_MODEL_LOWER" == *daisyrose* || "$MAIN_SERVED_LOWER" == *daisyrose* ) && "$MAIN_MODEL_LOWER" != *qwen4* && "$MAIN_SERVED_LOWER" != *qwen4* ]]; then
  IS_QWEN3_MAIN=1
fi

USE_QWEN3_COMPAT=0
if (( LOCAL_12G_PROFILE == 1 || IS_QWEN3_MAIN == 1 )); then
  USE_QWEN3_COMPAT=1
fi

ROCM_ENV_OVERRIDES=()
if (( COLAB_W7900D_SIM == 1 )); then
  EFFECTIVE_PROFILE="colab-w7900d-sim"
elif (( LOCAL_12G_PROFILE == 1 )); then
  EFFECTIVE_PROFILE="local-12g"
elif (( IS_QWEN3_MAIN == 1 )); then
  EFFECTIVE_PROFILE="qwen3-compat"
elif [[ "$GPU_BACKEND" == "rocm" ]]; then
  EFFECTIVE_PROFILE="rocm-w7900d"
elif [[ "$GPU_BACKEND" == "cuda" ]]; then
  EFFECTIVE_PROFILE="cuda-qwen4"
else
  EFFECTIVE_PROFILE="cpu"
fi

SIM_TARGET_VRAM_GB="${PENSIEVE_SIM_TARGET_VRAM_GB:-48}"
scale_sim_mem_fraction() {
  local base_frac="$1"
  local target_gb="$2"
  local actual_gb="$3"
  awk -v b="$base_frac" -v t="$target_gb" -v a="$actual_gb" 'BEGIN {
    if (a > t && a > 0 && t > 0) {
      f = b * t / a;
      if (f < 0.03) f = 0.03;
      if (f > b) f = b;
      printf "%.2f", f;
    } else {
      printf "%s", b;
    }
  }'
}

append_w7900d_speculative_flags() {
  local spec_algo="${PENSIEVE_SPEC_ALGO:-EAGLE}"
  local spec_lower
  spec_lower="$(printf '%s' "$spec_algo" | tr '[:upper:]' '[:lower:]')"
  if [[ -z "$spec_lower" || "$spec_lower" == "none" || "$spec_lower" == "off" || "$spec_lower" == "disabled" || "$spec_lower" == "0" ]]; then
    return
  fi
  MAIN_CMD+=(
    --speculative-algorithm "$spec_algo"
    --speculative-num-steps "${PENSIEVE_SPEC_STEPS:-3}"
  )
  local eagle_topk="${PENSIEVE_SPEC_EAGLE_TOPK:-1}"
  local topk_lower
  topk_lower="$(printf '%s' "$eagle_topk" | tr '[:upper:]' '[:lower:]')"
  if [[ -n "$topk_lower" && "$topk_lower" != "none" && "$topk_lower" != "off" ]]; then
    MAIN_CMD+=(--speculative-eagle-topk "$eagle_topk")
  fi
  MAIN_CMD+=(--speculative-num-draft-tokens "${PENSIEVE_SPEC_DRAFT_TOKENS:-4}")
  if [[ -n "${PENSIEVE_SPEC_DRAFT_MODEL:-}" ]]; then
    MAIN_CMD+=(--speculative-draft-model-path "$PENSIEVE_SPEC_DRAFT_MODEL")
  fi
}

# 安全写入或覆盖 MAIN_CMD 中的键值参数 / 布尔开关，杜绝重复传参冲突
set_main_cmd_kv_flag() {
  local flag="$1"
  local val="$2"
  local idx
  for (( idx = 0; idx < ${#MAIN_CMD[@]}; idx++ )); do
    if [[ "${MAIN_CMD[$idx]}" == "$flag" ]]; then
      if (( idx + 1 < ${#MAIN_CMD[@]} )); then
        MAIN_CMD[$((idx + 1))]="$val"
      else
        MAIN_CMD+=("$val")
      fi
      return
    fi
  done
  MAIN_CMD+=("$flag" "$val")
}

add_main_cmd_bool_flag() {
  local flag="$1"
  local arg
  for arg in "${MAIN_CMD[@]}"; do
    if [[ "$arg" == "$flag" ]]; then
      return
    fi
  done
  MAIN_CMD+=("$flag")
}

# 若系统无 /usr/local/cuda/bin/nvcc，自动探测 SGLang 虚拟环境内置的 nvidia/cu* (如 nvidia-cuda-nvcc)，供 SGLang JIT 算子使用
detect_bundled_cuda_home() {
  local py_bin="$1"
  if [[ -z "$py_bin" || ! -x "$py_bin" ]]; then
    return
  fi
  local venv_root
  venv_root="$(cd "$(dirname "$py_bin")/.." 2>/dev/null && pwd || true)"
  [[ -n "$venv_root" ]] || return
  local cand
  for cand in "$venv_root"/lib/python*/site-packages/nvidia/cu* "$venv_root"/lib/python*/site-packages/nvidia/cuda_nvcc; do
    if [[ -x "$cand/bin/nvcc" ]]; then
      echo "$cand"
      return
    fi
  done
}

USED_BUNDLED_CUDA=0
if [[ "$GPU_BACKEND" == "cuda" ]]; then
  if [[ -z "${CUDA_HOME:-}" || ! -x "${CUDA_HOME}/bin/nvcc" ]]; then
    if [[ -x "/usr/local/cuda/bin/nvcc" ]]; then
      export CUDA_HOME="/usr/local/cuda"
    else
      BUNDLED_CUDA_HOME="$(detect_bundled_cuda_home "$SGLANG_PYTHON")"
      if [[ -n "$BUNDLED_CUDA_HOME" ]]; then
        USED_BUNDLED_CUDA=1
        if [[ -d "$BUNDLED_CUDA_HOME/lib" && ! -e "$BUNDLED_CUDA_HOME/lib64" ]]; then
          ln -s lib "$BUNDLED_CUDA_HOME/lib64" 2>/dev/null || true
        fi
        if [[ -d "$BUNDLED_CUDA_HOME/lib" && ! -e "$BUNDLED_CUDA_HOME/lib/libcudart.so" ]]; then
          _cudart_target="$(ls "$BUNDLED_CUDA_HOME/lib"/libcudart.so.* 2>/dev/null | head -n 1 || true)"
          if [[ -n "$_cudart_target" ]]; then
            ln -s "$(basename "$_cudart_target")" "$BUNDLED_CUDA_HOME/lib/libcudart.so" 2>/dev/null || true
          fi
        fi
        export CUDA_HOME="$BUNDLED_CUDA_HOME"
        export PATH="$CUDA_HOME/bin:$PATH"
        if [[ -d "$CUDA_HOME/lib" ]]; then
          export LD_LIBRARY_PATH="$CUDA_HOME/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
        fi
      fi
    fi
  fi
fi

QWEN3_ATTN_BACKEND="${PENSIEVE_ATTENTION_BACKEND:-}"
QWEN3_SAMPLING_BACKEND="${PENSIEVE_SAMPLING_BACKEND:-}"
if (( USE_QWEN3_COMPAT == 1 )) && [[ "$GPU_BACKEND" == "cuda" ]]; then
  # 无系统 CUDA Toolkit 或仅依赖虚拟环境内置 CUDA 13.5 时，使用 triton + pytorch 采样跳过 flashinfer 的 CCCL 头文件版本冲突
  if (( USED_BUNDLED_CUDA == 1 )) || ( ! command -v nvcc >/dev/null 2>&1 && [[ ! -x "${CUDA_HOME:-/usr/local/cuda}/bin/nvcc" ]] ); then
    if [[ -z "$QWEN3_ATTN_BACKEND" ]]; then
      QWEN3_ATTN_BACKEND="triton"
    fi
    if [[ -z "$QWEN3_SAMPLING_BACKEND" ]]; then
      QWEN3_SAMPLING_BACKEND="pytorch"
    fi
  fi
fi

# 1) 构造 :30001 决策网关模型启动命令（严禁启用 --enable-mis / --dllm-algorithm / 自定义 chat template）
DECISION_CMD=(
  "$SGLANG_PYTHON" -m sglang.launch_server
  --model-path "$DECISION_MODEL"
  --host "$BIND_HOST"
  --port "$DECISION_PORT"
  --tp 1
  --context-length 8192
)
if [[ -n "${PENSIEVE_DECISION_SERVED_NAME:-}" ]]; then
  DECISION_CMD+=(--served-model-name "$PENSIEVE_DECISION_SERVED_NAME")
fi
if (( COLAB_W7900D_SIM == 1 )); then
  DECISION_CMD+=(--attention-backend "${PENSIEVE_ATTENTION_BACKEND:-triton}")
elif (( USE_QWEN3_COMPAT == 1 )) && [[ -n "$QWEN3_ATTN_BACKEND" ]]; then
  DECISION_CMD+=(--attention-backend "$QWEN3_ATTN_BACKEND")
fi
if (( USE_QWEN3_COMPAT == 1 )) && [[ -n "$QWEN3_SAMPLING_BACKEND" ]]; then
  DECISION_CMD+=(--sampling-backend "$QWEN3_SAMPLING_BACKEND")
fi
if (( COLAB_W7900D_SIM == 1 )); then
  # 40GB A100 等 <=42GB 卡上 :30001 0.6B 收紧至 0.06 (~2.4GB)，为 :30000 KV 池与在线 0.6B 微调预留余量
  if (( CUDA_VRAM_GB > 0 && CUDA_VRAM_GB <= 42 )); then
    SIM_DECISION_MEM="0.06"
  else
    SIM_DECISION_MEM="$(scale_sim_mem_fraction "0.08" "$SIM_TARGET_VRAM_GB" "$CUDA_VRAM_GB")"
  fi
  DECISION_CMD+=(--mem-fraction-static "${PENSIEVE_DECISION_MEM_FRACTION:-$SIM_DECISION_MEM}")
elif (( USE_QWEN3_COMPAT == 1 )); then
  DECISION_CMD+=(--mem-fraction-static "${PENSIEVE_DECISION_MEM_FRACTION:-0.15}")
elif [[ "$GPU_BACKEND" == "rocm" ]]; then
  DECISION_CMD+=(--mem-fraction-static "${PENSIEVE_DECISION_MEM_FRACTION:-0.08}")
elif (( CUDA_VRAM_GB > 0 && CUDA_VRAM_GB <= 42 )); then
  DECISION_CMD+=(--mem-fraction-static "${PENSIEVE_DECISION_MEM_FRACTION:-0.06}")
else
  DECISION_CMD+=(--mem-fraction-static "${PENSIEVE_DECISION_MEM_FRACTION:-0.10}")
fi

# 2) 构造 :30000 主生成模型启动命令（按 Colab 48GB 模拟、12GB/Qwen3 平替、ROCm W7900D 48GB、大显存 CUDA 自动调优）
MAIN_CMD=(
  "$SGLANG_PYTHON" -m sglang.launch_server
  --model-path "$MAIN_MODEL"
  --host "$BIND_HOST"
  --port "$MAIN_PORT"
  --tp 1
  --max-running-requests 8
)
if [[ -n "${PENSIEVE_MAIN_SERVED_NAME:-}" ]]; then
  MAIN_CMD+=(--served-model-name "$PENSIEVE_MAIN_SERVED_NAME")
fi

apply_rocm_rdna3_overrides() {
  # 预留 RDNA 3 (gfx1100) 4 个默认零退化的可选环境变量开关
  if [[ "${PENSIEVE_ROCM_DISABLE_AITER:-0}" == "1" ]]; then
    export SGLANG_USE_AITER=0
    export AITER_ENABLE=0
    ROCM_ENV_OVERRIDES+=("SGLANG_USE_AITER=0" "AITER_ENABLE=0")
  fi
  if [[ "${PENSIEVE_ROCM_DISABLE_FUSED_MLA:-0}" == "1" ]]; then
    export SGLANG_ROCM_FUSED_DECODE_MLA=0
    export SGLANG_DISABLE_FUSED_MLA=1
    ROCM_ENV_OVERRIDES+=("SGLANG_ROCM_FUSED_DECODE_MLA=0" "SGLANG_DISABLE_FUSED_MLA=1")
  fi
  if [[ -n "${PENSIEVE_ATTENTION_BACKEND:-}" ]]; then
    set_main_cmd_kv_flag --attention-backend "$PENSIEVE_ATTENTION_BACKEND"
  fi
  if [[ "${PENSIEVE_DISABLE_CUDA_GRAPH:-0}" == "1" ]]; then
    add_main_cmd_bool_flag --disable-cuda-graph
  fi
}

ROCM_ENV_OVERRIDES=()
if (( COLAB_W7900D_SIM == 1 )); then
  # Colab 大显存实例模拟 W7900D (48GB + Triton)：
  # - >48GB 卡（如 80GB/96GB）按 48GB 上限自动向下折算静态显存比例；
  # - <=42GB 卡（如 40GB A100，扣除 :30001 后 pre_model_load_memory~35.4GB，35B INT4+MTP 草稿层共占 ~26.0GB）：
  #   0.74 仅剩 0.12GB 导致 max_mamba_cache_size=-3 启动崩溃，校准为 0.88（预留 ~4.24GB 空闲显存供激活与 0.6B 在线微调，分配 ~5.1GB 给 Mamba+KV 池）
  if (( USE_QWEN3_COMPAT == 0 && CUDA_VRAM_GB > 0 && CUDA_VRAM_GB <= 42 )); then
    SIM_MAIN_MEM="0.88"
  else
    SIM_MAIN_MEM="$(scale_sim_mem_fraction "0.74" "$SIM_TARGET_VRAM_GB" "$CUDA_VRAM_GB")"
  fi
  MAIN_CMD+=(--attention-backend "${PENSIEVE_ATTENTION_BACKEND:-triton}")
  if [[ "${PENSIEVE_DISABLE_CUDA_GRAPH:-1}" == "1" ]]; then
    MAIN_CMD+=(--disable-cuda-graph)
  fi
  if (( USE_QWEN3_COMPAT == 1 )); then
    MAIN_CMD+=(
      --reasoning-parser qwen3
      --context-length "${PENSIEVE_MAIN_CONTEXT_LENGTH:-16384}"
    )
    if [[ -n "$QWEN3_SAMPLING_BACKEND" ]]; then
      MAIN_CMD+=(--sampling-backend "$QWEN3_SAMPLING_BACKEND")
    fi
  else
    MAIN_CMD+=(--trust-remote-code)
    _q4_parser="${PENSIEVE_REASONING_PARSER:-qwen4}"
    if [[ "$_q4_parser" != "none" && "$_q4_parser" != "off" ]]; then
      MAIN_CMD+=(--reasoning-parser "$_q4_parser")
    fi
    append_w7900d_speculative_flags
    if [[ -n "${PENSIEVE_MAIN_CONTEXT_LENGTH:-}" ]]; then
      MAIN_CMD+=(--context-length "$PENSIEVE_MAIN_CONTEXT_LENGTH")
    elif [[ "$MAIN_MODEL" == *FP8* || "$MAIN_MODEL" == *fp8* ]]; then
      MAIN_CMD+=(--context-length 16384)
    fi
  fi
  MAIN_CMD+=(--mem-fraction-static "${PENSIEVE_MAIN_MEM_FRACTION:-$SIM_MAIN_MEM}")
elif (( USE_QWEN3_COMPAT == 1 )); then
  # 12GB 本地平替或 Qwen3 / DaisyRose 主模型：严禁附加 Qwen4 专属参数（qsa-indexer / NEXTN / EAGLE / PLE offload）
  MAIN_CMD+=(
    --reasoning-parser qwen3
    --context-length "${PENSIEVE_MAIN_CONTEXT_LENGTH:-16384}"
    --mem-fraction-static "${PENSIEVE_MAIN_MEM_FRACTION:-0.65}"
  )
  if [[ -n "$QWEN3_ATTN_BACKEND" ]]; then
    MAIN_CMD+=(--attention-backend "$QWEN3_ATTN_BACKEND")
  fi
  if [[ -n "$QWEN3_SAMPLING_BACKEND" ]]; then
    MAIN_CMD+=(--sampling-backend "$QWEN3_SAMPLING_BACKEND")
  fi
  if [[ "$GPU_BACKEND" == "rocm" ]]; then
    apply_rocm_rdna3_overrides
  fi
elif [[ "$GPU_BACKEND" == "rocm" ]]; then
  # AMD Radeon PRO W7900D (48GB)：去掉 --qsa-indexer-dtype 与 flashinfer，采用可调优投机解码（默认 EAGLE 3/1/4）
  MAIN_CMD+=(--trust-remote-code)
  _q4_parser="${PENSIEVE_REASONING_PARSER:-qwen4}"
  if [[ "$_q4_parser" != "none" && "$_q4_parser" != "off" ]]; then
    MAIN_CMD+=(--reasoning-parser "$_q4_parser")
  fi
  apply_rocm_rdna3_overrides
  append_w7900d_speculative_flags
  MAIN_CMD+=(--mem-fraction-static "${PENSIEVE_MAIN_MEM_FRACTION:-0.74}")
  if [[ -n "${PENSIEVE_MAIN_CONTEXT_LENGTH:-}" ]]; then
    MAIN_CMD+=(--context-length "$PENSIEVE_MAIN_CONTEXT_LENGTH")
  elif [[ "$MAIN_MODEL" == *FP8* || "$MAIN_MODEL" == *fp8* ]]; then
    MAIN_CMD+=(--context-length 16384)
  fi
elif [[ "$GPU_BACKEND" == "cuda" ]]; then
  SPEC_ALGO="${PENSIEVE_CUDA_SPEC_ALGO:-NEXTN}"
  MAIN_CMD+=(--trust-remote-code)
  _q4_parser="${PENSIEVE_REASONING_PARSER:-qwen4}"
  if [[ "$_q4_parser" != "none" && "$_q4_parser" != "off" ]]; then
    MAIN_CMD+=(--reasoning-parser "$_q4_parser")
  fi
  # SGLang 1.0+ 要求 --qsa-indexer-dtype fp8_e4m3 仅用于 SM90/SM100/SM120 (Hopper/Blackwell)；SM80/86/89 (A100/4090) 保持 auto/bf16
  if [[ -n "${PENSIEVE_QSA_INDEXER_DTYPE:-}" ]]; then
    MAIN_CMD+=(--qsa-indexer-dtype "$PENSIEVE_QSA_INDEXER_DTYPE")
  elif (( CUDA_COMPUTE_MAJOR >= 9 )); then
    MAIN_CMD+=(--qsa-indexer-dtype fp8_e4m3)
  fi
  if (( CUDA_VRAM_GB > 0 && CUDA_VRAM_GB <= 42 )); then
    CUDA_MAIN_DEFAULT_MEM="0.88"
  else
    CUDA_MAIN_DEFAULT_MEM="0.78"
  fi
  MAIN_CMD+=(
    --attention-backend flashinfer
    --speculative-algorithm "$SPEC_ALGO"
    --mem-fraction-static "${PENSIEVE_MAIN_MEM_FRACTION:-$CUDA_MAIN_DEFAULT_MEM}"
  )
  if (( CUDA_VRAM_GB > 96 )); then
    MAIN_CMD+=(--no-ple-offload-embedding)
  fi
fi

# <=96GB 显存（含 ROCm W7900D、Colab 模拟档、A100/RTX5090）仅对 Qwen4 显式开启 --ple-offload-embedding（卸载 20~41GB n-gram 表）；
# Host RAM < 36GB（或显式指定 PENSIEVE_PLE_OFFLOAD_BACKEND=file）时同时配对 --ple-offload-backend file；Qwen3 / local-12g 严禁附加
SKIP_PLE_OFFLOAD=0
if (( USE_QWEN3_COMPAT == 1 )); then
  SKIP_PLE_OFFLOAD=1
elif (( COLAB_W7900D_SIM == 0 )) && [[ "$GPU_BACKEND" == "cuda" ]] && (( CUDA_VRAM_GB > 96 )); then
  SKIP_PLE_OFFLOAD=1
fi
if [[ "$GPU_BACKEND" != "cpu" ]] && (( SKIP_PLE_OFFLOAD == 0 )); then
  if [[ -n "${PENSIEVE_PLE_OFFLOAD_BACKEND:-}" ]]; then
    _ple_lower="$(printf '%s' "$PENSIEVE_PLE_OFFLOAD_BACKEND" | tr '[:upper:]' '[:lower:]')"
    if [[ "$_ple_lower" == "none" || "$_ple_lower" == "off" || "$_ple_lower" == "disabled" || "$_ple_lower" == "0" ]]; then
      MAIN_CMD+=(--no-ple-offload-embedding)
    else
      MAIN_CMD+=(--ple-offload-embedding --ple-offload-backend "$PENSIEVE_PLE_OFFLOAD_BACKEND")
    fi
  elif (( AVAIL_RAM_GB < 36 )); then
    MAIN_CMD+=(--ple-offload-embedding --ple-offload-backend file)
  else
    MAIN_CMD+=(--ple-offload-embedding)
  fi
fi

# 自动发现可选的本地 CPU INT8 ONNX 中文向量模型（0 显存占用，不存在时静默回退词法检索）
if [[ -z "${PENSIEVE_EMBEDDING_MODEL_PATH:-}" ]]; then
  for _emb_dir in \
    "$ROOT_DIR/data/models/bge-small-zh-v1.5-onnx" \
    "$HOME/models/pensieve-sglang/bge-small-zh-v1.5-onnx"; do
    if [[ -f "$_emb_dir/tokenizer.json" ]] && { [[ -f "$_emb_dir/model_quantized.onnx" ]] || [[ -f "$_emb_dir/model.onnx" ]]; }; then
      export PENSIEVE_EMBEDDING_MODEL_PATH="$_emb_dir"
      break
    fi
  done
fi

# 兼容 Colab 非登录 SSH / 极简环境 PATH 缺失 /tools/node/bin 导致 Pi Runtime 找不到 node
if ! command -v node >/dev/null 2>&1 && [[ -x "/tools/node/bin/node" ]]; then
  export PATH="/tools/node/bin:$PATH"
fi

# 3) 构造 :8095 Pensieve 服务命令
APP_CMD=(
  "$PYTHON_BIN" -m uvicorn server.main:app
  --host "$BIND_HOST"
  --port "$APP_PORT"
)

echo "============================================================"
echo "Pensieve × SGLang 本地离线思考图谱启动器"
echo "  运行档位      : $EFFECTIVE_PROFILE (请求=${PROFILE})"
echo "  GPU 后端      : $GPU_BACKEND"
if [[ "$GPU_BACKEND" == "cuda" ]]; then
  echo "  CUDA 显存     : ${CUDA_VRAM_GB} GB"
fi
echo "  主机可用内存  : ${AVAIL_RAM_GB} GB"
echo "  绑定地址      : $BIND_HOST"
echo "  离线模式      : $PENSIEVE_OFFLINE (Mock=$MOCK_MODE)"
if (( ${#ROCM_ENV_OVERRIDES[@]} > 0 )); then
  echo "  ROCm 算子覆盖 : ${ROCM_ENV_OVERRIDES[*]}"
fi
if [[ -n "${SGLANG_TORCH_PROFILER_DIR:-}" ]]; then
  export SGLANG_TORCH_PROFILER_DIR
  echo "  Profiler 目录 : $SGLANG_TORCH_PROFILER_DIR"
fi
if [[ -n "${PENSIEVE_SGLANG_ADMIN_API_KEY:-}" ]]; then
  echo "  管理接口密钥  : 已配置（支持 /start_profile 与 /update_weights_from_disk）"
fi
echo "  决策模型      : $DECISION_SERVED_NAME -> ${BIND_HOST}:$DECISION_PORT"
echo "  主生成模型    : $MAIN_SERVED_NAME -> ${BIND_HOST}:$MAIN_PORT"
echo "  Pensieve 服务 : http://${BIND_HOST}:$APP_PORT"
echo "============================================================"

# 按当前 SGLang 版本提前探测支持的管理与可观测性参数，保证 --dry-run 与实际启动命令完全一致
# 注意：sglang 1.0+ 的 --help 输出超过 200KB，在 set -o pipefail 下使用 grep -q 会触发 SIGPIPE (141) 误判，改用 bash 内置子串匹配
if [[ "$MOCK_MODE" != "1" ]]; then
  _sglang_help="$("$SGLANG_PYTHON" -m sglang.launch_server --help 2>&1 || true)"
  # SGLang 1.0+ 已移除旧参数 --disable-cuda-graph，需自动升级为 --disable-decode-cuda-graph + --disable-prefill-cuda-graph
  if [[ "$_sglang_help" == *"--disable-decode-cuda-graph"* ]]; then
    _upgraded_main_cmd=()
    for _arg in "${MAIN_CMD[@]}"; do
      if [[ "$_arg" == "--disable-cuda-graph" ]]; then
        _upgraded_main_cmd+=(--disable-decode-cuda-graph)
        if [[ "$_sglang_help" == *"--disable-prefill-cuda-graph"* ]]; then
          _upgraded_main_cmd+=(--disable-prefill-cuda-graph)
        fi
      else
        _upgraded_main_cmd+=("$_arg")
      fi
    done
    MAIN_CMD=("${_upgraded_main_cmd[@]}")
  fi
  if [[ "$GPU_BACKEND" != "cpu" ]]; then
    # :30001 决策网关仅承载 /v1/decisions 零输出打分，关闭耗时的 prefill CUDA Graph 并限制 decode Graph batch<=8，
    # 防止在 40GB+ 大显存卡上捕获 bs=1..128 + prefill Graph 耗时 >180s 触发超时并额外占用 ~1.5GiB 显存
    if [[ "$_sglang_help" == *"--disable-prefill-cuda-graph"* ]]; then
      DECISION_CMD+=(--disable-prefill-cuda-graph)
    fi
    if [[ "$_sglang_help" == *"--cuda-graph-max-bs-decode"* ]]; then
      DECISION_CMD+=(--cuda-graph-max-bs-decode 8)
    elif [[ "$_sglang_help" == *"--cuda-graph-max-bs "* ]]; then
      DECISION_CMD+=(--cuda-graph-max-bs 8)
    fi
  fi
  if (( USE_QWEN3_COMPAT == 1 && COLAB_W7900D_SIM == 0 )) && [[ "$GPU_BACKEND" == "cuda" ]]; then
    if [[ "$_sglang_help" == *"--cuda-graph-max-bs-decode"* ]]; then
      MAIN_CMD+=(--cuda-graph-max-bs-decode 8)
    elif [[ "$_sglang_help" == *"--cuda-graph-max-bs "* ]]; then
      MAIN_CMD+=(--cuda-graph-max-bs 8)
    fi
  fi
  if [[ "$_sglang_help" == *"--enable-cache-report"* ]]; then
    MAIN_CMD+=(--enable-cache-report)
  fi
  if [[ "${PENSIEVE_ENABLE_METRICS:-1}" == "1" && "$_sglang_help" == *"--enable-metrics"* ]]; then
    MAIN_CMD+=(--enable-metrics)
  fi
  # SGLang 1.0+ ReasonerGrammarBackend 仅在开启 --enable-strict-thinking 时激活 XGrammar token filter：
  # 1) 在 <think> 内屏蔽 <|im_end|> / <tool_call> 等提前终止 token；
  # 2) 使逐请求 custom_params.thinking_budget (max_think_tokens) 确定性生效，防止 35B high/xhigh 长思维链挤爆 max_tokens 截断 JSON
  if (( USE_QWEN3_COMPAT == 0 )) && [[ "${PENSIEVE_ENABLE_STRICT_THINKING:-1}" == "1" && "$_sglang_help" == *"--enable-strict-thinking"* ]]; then
    MAIN_CMD+=(--enable-strict-thinking)
  fi
  if [[ -n "${PENSIEVE_SGLANG_ADMIN_API_KEY:-}" ]]; then
    if [[ -z "$_sglang_help" || "$_sglang_help" == *"--admin-api-key"* || "$DRY_RUN" == "1" ]]; then
      DECISION_CMD+=(--admin-api-key "$PENSIEVE_SGLANG_ADMIN_API_KEY")
      MAIN_CMD+=(--admin-api-key "$PENSIEVE_SGLANG_ADMIN_API_KEY")
    fi
  fi
fi

print_redacted_cmd() {
  local redact_next=0
  local arg
  for arg in "$@"; do
    if (( redact_next == 1 )); then
      printf "<REDACTED> "
      redact_next=0
      continue
    fi
    printf "%q " "$arg"
    if [[ "$arg" == "--admin-api-key" ]]; then
      redact_next=1
    fi
  done
}

if [[ "$DRY_RUN" == "1" ]]; then
  if [[ "$MOCK_MODE" == "1" ]]; then
    echo "[DRY-RUN] Mock 模式：跳过 SGLang GPU 服务，仅启动 Pensieve（PENSIEVE_THINKING_MOCK=1）"
  else
    if (( ${#ROCM_ENV_OVERRIDES[@]} > 0 )); then
      echo "[DRY-RUN] ROCM_ENV:     export ${ROCM_ENV_OVERRIDES[*]}"
    fi
    printf "[DRY-RUN] DECISION_CMD: "
    print_redacted_cmd "${DECISION_CMD[@]}"
    echo ""
    printf "[DRY-RUN] MAIN_CMD:     "
    print_redacted_cmd "${MAIN_CMD[@]}"
    echo ""
  fi
  printf "[DRY-RUN] APP_CMD:      "
  print_redacted_cmd "${APP_CMD[@]}"
  echo ""
  exit 0
fi

mkdir -p "$LOG_DIR"
if [[ -n "${SGLANG_TORCH_PROFILER_DIR:-}" ]]; then
  mkdir -p "$SGLANG_TORCH_PROFILER_DIR"
fi
PIDS=()

cleanup() {
  echo ""
  echo "正在停止 Pensieve 与 SGLang 进程…"
  for pid in "${PIDS[@]:-}"; do
    if kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
    fi
  done
  wait 2>/dev/null || true
}
trap cleanup EXIT INT TERM

wait_http() {
  local name="$1"
  local url="$2"
  local timeout_sec="$3"
  local watch_pid="${4:-}"
  local log_file="${5:-}"
  local elapsed=0
  while (( elapsed < timeout_sec )); do
    if [[ -n "$watch_pid" ]] && ! kill -0 "$watch_pid" 2>/dev/null; then
      echo "✗ ${name} 进程提前退出（PID=${watch_pid}）" >&2
      if [[ -n "$log_file" && -f "$log_file" ]]; then
        echo "--- 最近日志：${log_file} ---" >&2
        tail -n 40 "$log_file" >&2 || true
      fi
      return 1
    fi
    if curl -fsS --noproxy '*' --max-time 2 "$url" >/dev/null 2>&1; then
      echo "✓ ${name} 已就绪：${url}"
      return 0
    fi
    sleep 1
    elapsed=$((elapsed + 1))
  done
  echo "✗ ${name} 启动超时（>${timeout_sec}s）：${url}" >&2
  if [[ -n "$log_file" && -f "$log_file" ]]; then
    echo "--- 最近日志：${log_file} ---" >&2
    tail -n 40 "$log_file" >&2 || true
  fi
  return 1
}

if [[ "$MOCK_MODE" != "1" ]]; then
  if [[ "$GPU_BACKEND" == "cpu" ]]; then
    echo "未检测到 ROCm 或 CUDA GPU；如需无卡演示请使用 --mock 参数。" >&2
    exit 1
  fi

  echo "[1/3] 启动 SGLang 决策网关 (${BIND_HOST}:$DECISION_PORT)…"
  "${DECISION_CMD[@]}" >"$LOG_DIR/sglang-decision.log" 2>&1 &
  DECISION_PID="$!"
  PIDS+=("$DECISION_PID")
  wait_http "决策网关 ${DECISION_SERVED_NAME}" "http://${PROBE_HOST}:${DECISION_PORT}/health" "${PENSIEVE_DECISION_WAIT_SEC:-240}" "$DECISION_PID" "$LOG_DIR/sglang-decision.log"

  echo "  -> 执行 /v1/decisions 零输出健康自检…"
  curl -fsS --noproxy '*' --max-time 5 -X POST "http://${PROBE_HOST}:${DECISION_PORT}/v1/decisions" \
    -H "content-type: application/json" \
    -d "{\"model\":\"${DECISION_SERVED_NAME}\",\"input\":\"ping\",\"questions\":[{\"id\":\"ok\",\"type\":\"yes_no\",\"question\":\"ready?\"}]}" \
    >/dev/null && echo "  ✓ /v1/decisions 自检通过"

  echo "[2/3] 启动 SGLang 主生成引擎 (${BIND_HOST}:$MAIN_PORT)…"
  MAIN_EXTRA_PYTHONPATH="${PYTHONPATH:-}"
  if (( USE_QWEN3_COMPAT == 0 )) && [[ "${PENSIEVE_DISABLE_PLE_FP8_SHIM:-0}" != "1" ]] && [[ -d "$ROOT_DIR/scripts/sglang_compat" ]]; then
    MAIN_EXTRA_PYTHONPATH="$ROOT_DIR/scripts/sglang_compat${MAIN_EXTRA_PYTHONPATH:+:$MAIN_EXTRA_PYTHONPATH}"
  fi
  if (( COLAB_W7900D_SIM == 1 && USE_QWEN3_COMPAT == 0 )); then
    export PENSIEVE_FORCE_QSA_TRITON_DECODE="${PENSIEVE_FORCE_QSA_TRITON_DECODE:-1}"
  fi
  PYTHONPATH="$MAIN_EXTRA_PYTHONPATH" "${MAIN_CMD[@]}" >"$LOG_DIR/sglang-main.log" 2>&1 &
  MAIN_PID="$!"
  PIDS+=("$MAIN_PID")
  wait_http "主生成引擎 ${MAIN_SERVED_NAME}" "http://${PROBE_HOST}:${MAIN_PORT}/health" "${PENSIEVE_MAIN_WAIT_SEC:-540}" "$MAIN_PID" "$LOG_DIR/sglang-main.log"
else
  echo "[1-2/3] 已启用 Mock 模式（PENSIEVE_THINKING_MOCK=1），跳过 SGLang GPU 进程。"
fi

echo "[3/3] 启动 Pensieve 服务端 (${BIND_HOST}:$APP_PORT)…"
export PENSIEVE_LLM_BASE_URL="http://${PROBE_HOST}:${MAIN_PORT}/v1"
export PENSIEVE_LLM_MODEL="$MAIN_SERVED_NAME"
export PENSIEVE_LLM_API_KEY="${PENSIEVE_LLM_API_KEY:-EMPTY}"
export PENSIEVE_DECISION_BASE_URL="http://${PROBE_HOST}:${DECISION_PORT}"
export PENSIEVE_DECISION_MODEL="$DECISION_SERVED_NAME"
if [[ -d "$DECISION_MODEL" ]]; then
  export PENSIEVE_DECISION_MODEL_PATH="$DECISION_MODEL"
fi
export PENSIEVE_FRONTEND_DIST="${PENSIEVE_FRONTEND_DIST:-$ROOT_DIR/frontend/dist}"
export PENSIEVE_THINKING_MOCK="$MOCK_MODE"
export PENSIEVE_AUTH_PASSWORD="${PENSIEVE_AUTH_PASSWORD:-pensieve-demo}"

cd "$ROOT_DIR"
"${APP_CMD[@]}" >"$LOG_DIR/pensieve-server.log" 2>&1 &
APP_PID="$!"
PIDS+=("$APP_PID")
wait_http "Pensieve API" "http://${PROBE_HOST}:${APP_PORT}/api/health" 45 "$APP_PID" "$LOG_DIR/pensieve-server.log"

echo ""
echo "全部服务已就绪，访问：http://${PROBE_HOST}:${APP_PORT}/write"
if [[ "$BIND_HOST" == "0.0.0.0" ]]; then
  echo "已开启跨机监听（0.0.0.0）：可通过本机局域网 / Tailscale IP 访问 :${DECISION_PORT} / :${MAIN_PORT} / :${APP_PORT}"
fi
echo "默认演示密码：${PENSIEVE_AUTH_PASSWORD}（按 Ctrl+C 一键停止全部进程）"
wait "$APP_PID"
