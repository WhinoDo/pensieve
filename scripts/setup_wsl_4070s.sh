#!/usr/bin/env bash
# Pensieve × SGLang Windows WSL2 (RTX 4070 Super 12GB + 32GB RAM) 一键部署与真模型联调验收脚本
# 用法（在 Windows WSL2 Ubuntu 内进入 Pensieve 仓库根目录执行）：
#   ./scripts/setup_wsl_4070s.sh                    # 完整流程：预检 -> 安装独立 venv -> 下载权重 -> 离线拉起 -> 五项实测（完成后保持服务运行）
#   ./scripts/setup_wsl_4070s.sh --check-only       # 仅做 GPU/显存/内存/端口安全预检，不安装不启动
#   ./scripts/setup_wsl_4070s.sh --skip-install     # 跳过 sglang[all] 安装，直接检查权重并拉起验收
#   ./scripts/setup_wsl_4070s.sh --skip-download    # 跳过权重下载（纯离线启动本地权重并验收）
#   ./scripts/setup_wsl_4070s.sh --verify-only      # 对已运行的 :30001/:30000/:8095 直接执行五项实测
#   ./scripts/setup_wsl_4070s.sh --stop-after-verify # 跑完五项实测后自动停止本脚本拉起的进程并退出
#   ./scripts/setup_wsl_4070s.sh --source modelscope # 指定下载源：auto（默认，魔搭优先）| modelscope | huggingface
#   ./scripts/setup_wsl_4070s.sh --dry-run          # 仅打印路径与执行计划，不做实际安装、下载或启动
# 常用环境变量：
#   PENSIEVE_SGLANG_VENV=~/.venvs/sglang            # 独立 SGLang 虚拟环境路径
#   PENSIEVE_MODEL_DIR=~/models/pensieve-sglang     # 本地模型权重目录
#   PENSIEVE_BIND_HOST=0.0.0.0                      # 监听地址（默认 0.0.0.0，便于本机与跨机联调）
#   PENSIEVE_PIP_INDEX_URL=...                      # 可选：国内 PyPI 镜像（如 https://pypi.tuna.tsinghua.edu.cn/simple）
#   HF_ENDPOINT=https://hf-mirror.com               # 可选：HuggingFace 镜像
#   PENSIEVE_ALLOW_LOW_VRAM=1                       # 可选：空闲显存 <10.2GB 时仍强行继续
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HACKATHON_SCRIPT="$ROOT_DIR/scripts/start_local_sglang.sh"

SGLANG_VENV="${PENSIEVE_SGLANG_VENV:-$HOME/.venvs/sglang}"
MODEL_DIR="${PENSIEVE_MODEL_DIR:-$HOME/models/pensieve-sglang}"
LOG_DIR="${PENSIEVE_LOG_DIR:-$ROOT_DIR/data/hackathon-logs}"
BIND_HOST="${PENSIEVE_BIND_HOST:-0.0.0.0}"
MAIN_PORT="${PENSIEVE_MAIN_PORT:-30000}"
DECISION_PORT="${PENSIEVE_DECISION_PORT:-30001}"
APP_PORT="${PENSIEVE_APP_PORT:-8095}"
MAIN_MEM_FRACTION="${PENSIEVE_MAIN_MEM_FRACTION:-0.62}"
AUTH_PASSWORD="${PENSIEVE_AUTH_PASSWORD:-pensieve-demo}"
SGLANG_SPEC="${PENSIEVE_SGLANG_SPEC:-sglang[all]}"
MODEL_SOURCE="${PENSIEVE_MODEL_SOURCE:-auto}"

DECISION_REPO="Qwen/Qwen3-0.6B"
MAIN_REPO="Qwen/Qwen3-4B-FP8"
DECISION_DIR="$MODEL_DIR/$DECISION_REPO"
MAIN_DIR="$MODEL_DIR/$MAIN_REPO"

# 隔离联调库：默认使用独立 demo SQLite，不触碰用户真实 local/pensieve.db
USER_SPECIFIED_DB=0
if [[ -n "${PENSIEVE_DB:-}" ]]; then
  USER_SPECIFIED_DB=1
  VERIFY_DB="$PENSIEVE_DB"
else
  VERIFY_DB="$ROOT_DIR/data/wsl-4070s-verify/pensieve.db"
fi

CHECK_ONLY=0
SKIP_INSTALL=0
SKIP_DOWNLOAD=0
VERIFY_ONLY=0
STOP_AFTER_VERIFY=0
DRY_RUN=0

while (( $# > 0 )); do
  case "$1" in
    --check-only)
      CHECK_ONLY=1
      shift
      ;;
    --skip-install)
      SKIP_INSTALL=1
      shift
      ;;
    --skip-download)
      SKIP_DOWNLOAD=1
      shift
      ;;
    --verify-only)
      VERIFY_ONLY=1
      shift
      ;;
    --stop-after-verify)
      STOP_AFTER_VERIFY=1
      shift
      ;;
    --source)
      if (( $# < 2 )) || [[ -z "$2" ]]; then
        echo "错误：--source 需要参数（auto | modelscope | huggingface）" >&2
        exit 2
      fi
      MODEL_SOURCE="$2"
      shift 2
      ;;
    --source=*)
      MODEL_SOURCE="${1#--source=}"
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      sed -n '2,18p' "$0"
      exit 0
      ;;
    *)
      echo "未知参数：$1" >&2
      exit 2
      ;;
  esac
done

case "$MODEL_SOURCE" in
  auto|modelscope|huggingface) ;;
  *)
    echo "未知下载源：${MODEL_SOURCE}（可选：auto | modelscope | huggingface）" >&2
    exit 2
    ;;
esac

if [[ ! -x "$HACKATHON_SCRIPT" ]]; then
  echo "错误：未找到可执行脚本 $HACKATHON_SCRIPT" >&2
  exit 1
fi

log_section() {
  echo ""
  echo "============================================================"
  echo "$1"
  echo "============================================================"
}

# 选择适合 SGLang 的基础 Python（优先 3.12 / 3.11 / 3.10）
pick_sglang_base_python() {
  if [[ -n "${PENSIEVE_SGLANG_BASE_PYTHON:-}" ]]; then
    echo "$PENSIEVE_SGLANG_BASE_PYTHON"
    return
  fi
  local cand
  for cand in python3.12 python3.11 python3.10 python3; do
    if command -v "$cand" >/dev/null 2>&1; then
      command -v "$cand"
      return
    fi
  done
  echo ""
}

# 检查模型目录是否已完整落地（包含 config.json 且至少有一个 safetensors 权重文件）
model_dir_ready() {
  local dir="$1"
  [[ -f "$dir/config.json" ]] || return 1
  compgen -G "$dir/*.safetensors" >/dev/null 2>&1 || compgen -G "$dir/model*.safetensors" >/dev/null 2>&1
}

# ———————————————————— 1. 资源与安全预检 ————————————————————
preflight_check() {
  log_section "[步骤 1/4] WSL2 资源与安全预检（只读检查，不强杀宿主进程/不重启 WSL）"

  if [[ -r /proc/version ]] && grep -qiE "microsoft|wsl" /proc/version; then
    echo "✓ 检测到 WSL2 Linux 运行环境"
  else
    echo "ℹ 当前非 WSL2 内核（$(uname -s)），仍按 12GB CUDA 流程检查"
  fi

  if ! command -v nvidia-smi >/dev/null 2>&1; then
    echo "✗ 未找到 nvidia-smi：请确认已在 Windows 宿主安装最新 NVIDIA 驱动并在 WSL2 中启用 GPU 透传。" >&2
    exit 1
  fi

  local gpu_csv gpu_name total_mib free_mib used_mib
  gpu_csv="$(nvidia-smi --query-gpu=name,memory.total,memory.free,memory.used --format=csv,noheader,nounits 2>/dev/null | head -n 1 || true)"
  if [[ -z "$gpu_csv" ]]; then
    echo "✗ nvidia-smi 无法读取 GPU 信息，请检查 WSL2 GPU 驱动状态。" >&2
    exit 1
  fi

  IFS=',' read -r gpu_name total_mib free_mib used_mib <<<"$gpu_csv"
  gpu_name="$(printf '%s' "$gpu_name" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
  total_mib="$(printf '%s' "$total_mib" | tr -dc '0-9')"
  free_mib="$(printf '%s' "$free_mib" | tr -dc '0-9')"
  used_mib="$(printf '%s' "$used_mib" | tr -dc '0-9')"

  local total_gb free_gb used_gb
  total_gb="$(awk "BEGIN {printf \"%.2f\", ${total_mib:-0}/1024}")"
  free_gb="$(awk "BEGIN {printf \"%.2f\", ${free_mib:-0}/1024}")"
  used_gb="$(awk "BEGIN {printf \"%.2f\", ${used_mib:-0}/1024}")"

  echo "  GPU 型号    : $gpu_name"
  echo "  总显存      : ${total_gb} GiB (${total_mib} MiB)"
  echo "  已占 / 空闲 : ${used_gb} GiB / ${free_gb} GiB (${used_mib} / ${free_mib} MiB)"

  # 10.2 GiB = 10445 MiB（预留约 1.8GB 给 Windows DWM 桌面）
  if (( free_mib < 10445 )); then
    echo "✗ 当前空闲显存 ${free_gb} GiB < 10.20 GiB 最低门槛。" >&2
    echo "  建议先手动关闭 Windows 上占用显存的应用（游戏、多余浏览器 WebGL 标签页、Ollama/LM Studio 等），本脚本不会自动强杀宿主进程。" >&2
    if [[ "${PENSIEVE_ALLOW_LOW_VRAM:-0}" != "1" ]]; then
      echo "  如确认仍要强行尝试，可设置 PENSIEVE_ALLOW_LOW_VRAM=1 后重试。" >&2
      exit 1
    fi
    echo "⚠ 已设置 PENSIEVE_ALLOW_LOW_VRAM=1，继续执行。"
  else
    echo "✓ 空闲显存满足 >= 10.2 GiB 要求"
  fi

  if command -v free >/dev/null 2>&1; then
    local ram_total_mb ram_avail_mb ram_total_gb ram_avail_gb
    ram_total_mb="$(free -m | awk '/^Mem:/ {print $2}')"
    ram_avail_mb="$(free -m | awk '/^Mem:/ {print ($7 != "" ? $7 : $4)}')"
    ram_total_gb="$(awk "BEGIN {printf \"%.1f\", ${ram_total_mb:-0}/1024}")"
    ram_avail_gb="$(awk "BEGIN {printf \"%.1f\", ${ram_avail_mb:-0}/1024}")"
    echo "  WSL2 内存   : 总计 ${ram_total_gb} GiB / 可用 ${ram_avail_gb} GiB"

    if (( ram_total_mb < 20480 || ram_avail_mb < 14336 )); then
      echo ""
      echo "⚠ 检测到 WSL2 可用/上限内存偏紧（当前总计 ${ram_total_gb} GiB，可用 ${ram_avail_gb} GiB）："
      echo "  1) 请检查 Windows 上的 Hyper-V 虚拟机或其他高内存占用的后台进程是否已正常关闭并释放内存。"
      echo "  2) 建议在 Windows 的 %USERPROFILE%\\.wslconfig 中配置："
      echo "       [wsl2]"
      echo "       memory=24GB"
      echo "       swap=8GB"
      echo "     修改后在你方便时于 Windows PowerShell 手动执行 wsl --shutdown 生效（本脚本不会擅自重启 WSL）。"
      echo ""
    else
      echo "✓ WSL2 内存充裕"
    fi
  fi

  local model_parent
  model_parent="$(dirname "$MODEL_DIR")"
  mkdir -p "$model_parent"
  if command -v df >/dev/null 2>&1; then
    local avail_kb avail_gb
    avail_kb="$(df -Pk "$model_parent" | awk 'NR==2 {print $4}')"
    avail_gb=$(( avail_kb / 1024 / 1024 ))
    echo "  模型盘剩余  : ${avail_gb} GiB ($MODEL_DIR)"
    if (( avail_gb < 15 )) && (( SKIP_DOWNLOAD == 0 )); then
      echo "⚠ 磁盘剩余不足 15 GiB，若尚未缓存模型权重与虚拟环境，建议清理空间或通过 PENSIEVE_MODEL_DIR 改到大容量磁盘。"
    fi
  fi

  if (( VERIFY_ONLY == 0 && CHECK_ONLY == 0 )); then
    local port
    for port in "$DECISION_PORT" "$MAIN_PORT" "$APP_PORT"; do
      if curl -fsS --noproxy '*' --max-time 1 "http://127.0.0.1:${port}/health" >/dev/null 2>&1 || \
         curl -fsS --noproxy '*' --max-time 1 "http://127.0.0.1:${port}/api/health" >/dev/null 2>&1; then
        echo "✗ 端口 :${port} 已有活跃服务监听；若服务已就绪可直接运行 --verify-only，或先手动停止旧服务。" >&2
        exit 1
      fi
    done
  fi
}

# ———————————————————— 2. 独立虚拟环境与权重准备 ————————————————————
setup_environments() {
  log_section "[步骤 2/4] 独立 Python 虚拟环境与依赖准备"

  local base_py
  base_py="$(pick_sglang_base_python)"
  if [[ -z "$base_py" ]]; then
    echo "✗ 未找到 python3，请先在 WSL2 Ubuntu 中安装 python3 / python3-venv。" >&2
    exit 1
  fi
  echo "  SGLang 基础 Python : $base_py ($("$base_py" --version 2>&1))"
  echo "  SGLang 虚拟环境    : $SGLANG_VENV"

  if (( SKIP_INSTALL == 0 )); then
    if [[ ! -x "$SGLANG_VENV/bin/python" ]]; then
      echo "  -> 创建独立虚拟环境 $SGLANG_VENV …"
      if command -v uv >/dev/null 2>&1; then
        uv venv "$SGLANG_VENV" --python "${PENSIEVE_SGLANG_PYTHON_VERSION:-3.12}"
      else
        "$base_py" -m venv "$SGLANG_VENV"
      fi
    fi

    local pip_index_args=()
    if [[ -n "${PENSIEVE_PIP_INDEX_URL:-}" ]]; then
      pip_index_args=(-i "$PENSIEVE_PIP_INDEX_URL")
    fi

    echo "  -> 安装/校验 $SGLANG_SPEC …"
    if command -v uv >/dev/null 2>&1; then
      uv pip install --no-cache --python "$SGLANG_VENV/bin/python" --upgrade "$SGLANG_SPEC" ${pip_index_args[@]+"${pip_index_args[@]}"}
    else
      "$SGLANG_VENV/bin/python" -m pip install --upgrade pip ${pip_index_args[@]+"${pip_index_args[@]}"}
      "$SGLANG_VENV/bin/python" -m pip install --upgrade "$SGLANG_SPEC" ${pip_index_args[@]+"${pip_index_args[@]}"}
    fi
  else
    echo "  -> 已指定 --skip-install，复用现有环境 $SGLANG_VENV"
  fi

  if [[ ! -x "$SGLANG_VENV/bin/python" ]]; then
    echo "✗ 未找到 $SGLANG_VENV/bin/python，请去掉 --skip-install 后重试。" >&2
    exit 1
  fi

  "$SGLANG_VENV/bin/python" - <<'PY'
import sglang, torch
print(f"✓ SGLang {getattr(sglang, '__version__', 'unknown')} | PyTorch {torch.__version__} | CUDA available={torch.cuda.is_available()}")
if not torch.cuda.is_available():
    raise SystemExit("✗ PyTorch 未检测到 CUDA，请确认已安装 CUDA 版 PyTorch / SGLang 依赖。")
print(f"  CUDA Device: {torch.cuda.get_device_name(0)}")
PY

  # 确认 Pensieve 服务端 Python（默认复用仓库 .venv，若缺失则自动初始化 requirements.txt）
  local app_pip_index_args=()
  if [[ -n "${PENSIEVE_PIP_INDEX_URL:-}" ]]; then
    app_pip_index_args=(-i "$PENSIEVE_PIP_INDEX_URL")
  fi
  APP_PYTHON="${PENSIEVE_PYTHON:-$ROOT_DIR/.venv/bin/python}"
  if [[ ! -x "$APP_PYTHON" ]]; then
    echo "  -> 初始化 Pensieve 后端虚拟环境 $ROOT_DIR/.venv …"
    if command -v uv >/dev/null 2>&1; then
      uv venv "$ROOT_DIR/.venv" --python "$base_py"
      uv pip install --python "$ROOT_DIR/.venv/bin/python" -r "$ROOT_DIR/requirements.txt" ${app_pip_index_args[@]+"${app_pip_index_args[@]}"}
    else
      "$base_py" -m venv "$ROOT_DIR/.venv"
      "$ROOT_DIR/.venv/bin/python" -m pip install -r "$ROOT_DIR/requirements.txt" ${app_pip_index_args[@]+"${app_pip_index_args[@]}"}
    fi
    APP_PYTHON="$ROOT_DIR/.venv/bin/python"
  elif ! "$APP_PYTHON" -c "import fastapi, uvicorn, httpx" >/dev/null 2>&1; then
    echo "  -> 补齐 Pensieve 服务端依赖 ($ROOT_DIR/requirements.txt)…"
    "$APP_PYTHON" -m pip install -r "$ROOT_DIR/requirements.txt" ${app_pip_index_args[@]+"${app_pip_index_args[@]}"}
  fi
  echo "✓ Pensieve 后端 Python：$APP_PYTHON"
}

download_single_model() {
  local repo_id="$1"
  local target_dir="$2"

  if model_dir_ready "$target_dir"; then
    echo "✓ 本地权重已就绪，跳过下载：$target_dir"
    return 0
  fi

  mkdir -p "$target_dir"

  try_modelscope() {
    echo "  -> [ModelScope] 下载 $repo_id -> $target_dir …"
    if ! "$SGLANG_VENV/bin/python" -c "import modelscope" >/dev/null 2>&1; then
      if command -v uv >/dev/null 2>&1; then
        uv pip install --python "$SGLANG_VENV/bin/python" modelscope
      else
        "$SGLANG_VENV/bin/python" -m pip install modelscope
      fi
    fi
    "$SGLANG_VENV/bin/python" - "$repo_id" "$target_dir" <<'PY'
import sys
from modelscope.hub.snapshot_download import snapshot_download

repo_id, target_dir = sys.argv[1], sys.argv[2]
path = snapshot_download(repo_id, local_dir=target_dir)
print(f"✓ ModelScope 下载完成：{path}")
PY
  }

  try_huggingface() {
    echo "  -> [HuggingFace] 下载 $repo_id -> $target_dir …"
    if ! "$SGLANG_VENV/bin/python" -c "import huggingface_hub" >/dev/null 2>&1; then
      if command -v uv >/dev/null 2>&1; then
        uv pip install --python "$SGLANG_VENV/bin/python" huggingface_hub
      else
        "$SGLANG_VENV/bin/python" -m pip install huggingface_hub
      fi
    fi
    "$SGLANG_VENV/bin/python" - "$repo_id" "$target_dir" <<'PY'
import sys
from huggingface_hub import snapshot_download

repo_id, target_dir = sys.argv[1], sys.argv[2]
path = snapshot_download(repo_id=repo_id, local_dir=target_dir)
print(f"✓ HuggingFace 下载完成：{path}")
PY
  }

  case "$MODEL_SOURCE" in
    modelscope)
      try_modelscope
      ;;
    huggingface)
      try_huggingface
      ;;
    auto)
      if ! try_modelscope; then
        echo "⚠ ModelScope 下载失败，自动回退 HuggingFace…" >&2
        try_huggingface
      fi
      ;;
  esac

  if ! model_dir_ready "$target_dir"; then
    echo "✗ 模型目录校验失败（缺少 config.json 或 .safetensors）：$target_dir" >&2
    exit 1
  fi
}

prepare_models() {
  log_section "[步骤 2.5/4] 模型权重准备（魔搭 ModelScope 优先 / 支持离线复用）"
  echo "  模型根目录 : $MODEL_DIR"
  echo "  下载源策略 : $MODEL_SOURCE"

  if (( SKIP_DOWNLOAD == 1 )); then
    echo "  -> 已指定 --skip-download，仅校验本地离线权重完整性"
    if ! model_dir_ready "$DECISION_DIR"; then
      echo "✗ 缺少决策模型本地权重：$DECISION_DIR" >&2
      exit 1
    fi
    if ! model_dir_ready "$MAIN_DIR"; then
      echo "✗ 缺少主生成模型本地权重：$MAIN_DIR" >&2
      exit 1
    fi
    echo "✓ 双模型本地离线权重校验通过"
    return 0
  fi

  download_single_model "$DECISION_REPO" "$DECISION_DIR"
  download_single_model "$MAIN_REPO" "$MAIN_DIR"
  echo "✓ 双模型权重已就绪，后续将以 PENSIEVE_OFFLINE=1 断网离线模式启动"
}

# ———————————————————— 3. 拉起双模型与 Pensieve 服务 ————————————————————
STACK_PID=""

cleanup_stack() {
  if [[ -n "$STACK_PID" ]] && kill -0 "$STACK_PID" 2>/dev/null; then
    echo ""
    echo "正在停止双 SGLang 与 Pensieve 联调进程组 (PID=$STACK_PID)…"
    kill -TERM "$STACK_PID" 2>/dev/null || true
    wait "$STACK_PID" 2>/dev/null || true
  fi
}

seed_isolated_verify_db() {
  # 仅在未指定用户数据库时，向独立联调库写入 1 条已确认历史经验，确保 rag_hint 旁路检索可实测命中
  if (( USER_SPECIFIED_DB == 1 )); then
    return 0
  fi
  mkdir -p "$(dirname "$VERIFY_DB")"
  "$APP_PYTHON" - "$ROOT_DIR" "$VERIFY_DB" <<'PY'
import hashlib, json, sys
from pathlib import Path

root_dir, db_path = sys.argv[1], sys.argv[2]
sys.path.insert(0, root_dir)
from server.db import Database

db = Database(Path(db_path))
try:
    text = (
        "历史部署复盘：在 12GB 显存的 RTX 4070 Super 上运行 SGLang 双模型联调时，"
        "将 Qwen3-0.6B 静态显存限制在 0.15、Qwen3-4B-FP8 限制在 0.65，总计不超过 0.80，"
        "可避免与 Windows DWM 桌面抢占显存引发 OOM，同时保留 RadixAttention 前缀复用。"
    )
    with db.transaction():
        exists = db._conn.execute(
            "SELECT 1 FROM dataset_items WHERE id = ? LIMIT 1",
            ("wsl-4070s-verify-seed",),
        ).fetchone()
        if not exists:
            db._conn.execute(
                """
                INSERT INTO dataset_items(
                    id, logical_id, item_version, owner_id, kind, payload_json,
                    display_text, status, lineage_json, source_json, content_hash,
                    created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    "wsl-4070s-verify-seed",
                    "pref-wsl-4070s-verify-seed",
                    1,
                    "pensieve",
                    "preference",
                    json.dumps({"note": text}, ensure_ascii=False),
                    text,
                    "approved",
                    json.dumps({"memory_eligible": True, "export_eligible": False}),
                    json.dumps({"diary_date": "2026-12-01", "source": "wsl_4070s_verify_seed"}),
                    hashlib.sha256(text.encode("utf-8")).hexdigest(),
                    "2026-12-01T10:00:00Z",
                    "2026-12-01T10:00:00Z",
                ),
            )
finally:
    db.close()
print(f"✓ 独立联调库已就绪（含 1 条历史复盘种子，未触碰真实用户库）：{db_path}")
PY
}

launch_stack() {
  log_section "[步骤 3/4] 以离线 local-12g 档位拉起 :${DECISION_PORT} / :${MAIN_PORT} / :${APP_PORT}"
  seed_isolated_verify_db
  mkdir -p "$LOG_DIR"

  trap cleanup_stack EXIT INT TERM

  PENSIEVE_OFFLINE=1 \
  PENSIEVE_BIND_HOST="$BIND_HOST" \
  PENSIEVE_MAIN_PORT="$MAIN_PORT" \
  PENSIEVE_DECISION_PORT="$DECISION_PORT" \
  PENSIEVE_APP_PORT="$APP_PORT" \
  PENSIEVE_MAIN_MEM_FRACTION="$MAIN_MEM_FRACTION" \
  PENSIEVE_SGLANG_PYTHON="$SGLANG_VENV/bin/python" \
  PENSIEVE_PYTHON="$APP_PYTHON" \
  PENSIEVE_DECISION_MODEL="$DECISION_DIR" \
  PENSIEVE_DECISION_SERVED_NAME="$DECISION_REPO" \
  PENSIEVE_MAIN_MODEL="$MAIN_DIR" \
  PENSIEVE_MAIN_SERVED_NAME="$MAIN_REPO" \
  PENSIEVE_DB="$VERIFY_DB" \
  PENSIEVE_AUTH_PASSWORD="$AUTH_PASSWORD" \
  PENSIEVE_LOG_DIR="$LOG_DIR" \
    "$HACKATHON_SCRIPT" --profile local-12g >"$LOG_DIR/wsl-4070s-launcher.log" 2>&1 &
  STACK_PID="$!"

  echo "  启动器 PID : ${STACK_PID}（日志：${LOG_DIR}/wsl-4070s-launcher.log）"
  echo "  等待双模型与 Pensieve 服务依次就绪…"

  local elapsed=0 timeout=420
  while (( elapsed < timeout )); do
    if ! kill -0 "$STACK_PID" 2>/dev/null; then
      echo "✗ 启动器提前退出，请查看日志：" >&2
      tail -n 60 "$LOG_DIR/wsl-4070s-launcher.log" >&2 || true
      exit 1
    fi
    if curl -fsS --noproxy '*' --max-time 2 "http://127.0.0.1:${DECISION_PORT}/health" >/dev/null 2>&1 && \
       curl -fsS --noproxy '*' --max-time 2 "http://127.0.0.1:${MAIN_PORT}/health" >/dev/null 2>&1 && \
       curl -fsS --noproxy '*' --max-time 2 "http://127.0.0.1:${APP_PORT}/api/health" >/dev/null 2>&1; then
      echo "✓ 三个端口全部就绪（耗时 ${elapsed}s）：:${DECISION_PORT} / :${MAIN_PORT} / :${APP_PORT}"
      return 0
    fi
    sleep 2
    elapsed=$((elapsed + 2))
    if (( elapsed % 20 == 0 )); then
      echo "  …仍在加载模型权重（已等待 ${elapsed}s）"
    fi
  done

  echo "✗ 等待服务就绪超时（>${timeout}s），最近日志如下：" >&2
  tail -n 60 "$LOG_DIR/wsl-4070s-launcher.log" >&2 || true
  exit 1
}

# ———————————————————— 4. 五项真模型端到端验收 ————————————————————
run_verification() {
  log_section "[步骤 4/4] 端到端真模型五项实测验证"

  # ---- 验收项 1：nvidia-smi 实际显存占用 ----
  echo "--- [验证 1/5] nvidia-smi 双模型驻留显存占用 ---"
  if command -v nvidia-smi >/dev/null 2>&1; then
    local vram_line used_mib total_mib used_gb total_gb
    vram_line="$(nvidia-smi --query-gpu=name,memory.used,memory.total,memory.free,utilization.gpu --format=csv,noheader)"
    echo "  GPU 状态：$vram_line"
    used_mib="$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits | head -n 1 | tr -dc '0-9')"
    total_mib="$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits | head -n 1 | tr -dc '0-9')"
    used_gb="$(awk "BEGIN {printf \"%.2f\", ${used_mib:-0}/1024}")"
    total_gb="$(awk "BEGIN {printf \"%.2f\", ${total_mib:-0}/1024}")"
    echo "  计算进程显存分布："
    nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv,noheader 2>/dev/null | sed 's/^/    /' || true
    # 10.8 GiB = 11059 MiB
    if (( used_mib < 11059 )); then
      echo "  ✓ 显存校验通过：总占用 ${used_gb} / ${total_gb} GiB (< 10.80 GiB，无 OOM)"
    else
      echo "  ⚠ 显存总占用 ${used_gb} GiB >= 10.80 GiB，建议调低 PENSIEVE_MAIN_MEM_FRACTION（如 0.60）" >&2
    fi
  else
    echo "  ⚠ 未找到 nvidia-smi，跳过显存读数"
  fi

  echo ""
  echo "--- [验证 2/5] POST :${DECISION_PORT}/v1/decisions 真实 4 题并行门控 ---"
  "$APP_PYTHON" - "$DECISION_PORT" "$DECISION_REPO" <<'PY'
import json, sys, time
import httpx

port, model = sys.argv[1], sys.argv[2]
url = f"http://127.0.0.1:{port}/v1/decisions"
payload = {
    "model": model,
    "input": (
        "当前正文全貌：核心议题是在 12GB 显存的 RTX 4070 Super 上搭建本地 SGLang 双模型联调环境，"
        "参考之前部署经验对比单模型方案与 0.6B 门控 + 4B-FP8 流式出图两套备选方案。\n"
        "本轮新增片段：方案 B 用 Qwen3-0.6B 做零输出门控、Qwen3-4B-FP8 做流式增量卡片，优势是显存可控且支持前缀复用。\n"
        "已有图谱摘要：{\"nodes\":[],\"edges\":[]}"
    ),
    "questions": [
        {
            "id": "should_update",
            "type": "yes_no",
            "question": "新增文本是否引入了新的事实、议题、备选方案、利弊论据或明显转折（而非纯措辞微调或未写完半句）？",
            "yes": "引入了新的实质思考内容，需要增量更新思考图谱",
            "no": "仅措辞微调、停顿或未写完半句，无需更新图谱",
        },
        {
            "id": "thinking_move",
            "type": "choice",
            "question": "识别当前思考推进动作：",
            "options": [
                {"name": "framing", "description": "界定核心议题或摆事实约束"},
                {"name": "branching", "description": "展开新的备选方案或路径分叉"},
                {"name": "weighing", "description": "权衡方案的支撑理由或潜在风险代价"},
                {"name": "concluding", "description": "收敛取舍或形成阶段性结论"},
            ],
        },
        {
            "id": "complexity",
            "type": "score",
            "question": "评估本次图谱增量推演的思维复杂度：",
            "levels": [
                "1分：极简顺延，单点事实补充",
                "2分：简单归纳，局部节点延展",
                "3分：中等结构，存在方案对比或因果链",
                "4分：较高复杂，多维利弊权衡",
                "5分：深度复杂，含多重隐含前提与冲突取舍",
            ],
        },
        {
            "id": "need_rag",
            "type": "yes_no",
            "question": "当前段落是否涉及个人过往经验、长期约束或需要对照历史资料？",
            "yes": "需要检索历史日记、复盘经验或已收集资料作旁路参考",
            "no": "纯当下新话题，无需检索历史资料",
        },
    ],
}

with httpx.Client(timeout=15.0, trust_env=False) as client:
    # 预热一次消除首次 JIT 抖动
    t_warm0 = time.perf_counter()
    r0 = client.post(url, json=payload)
    warm_ms = (time.perf_counter() - t_warm0) * 1000.0
    r0.raise_for_status()

    t1 = time.perf_counter()
    r1 = client.post(url, json=payload)
    ms = (time.perf_counter() - t1) * 1000.0
    r1.raise_for_status()
    data = r1.json()

print(f"  HTTP {r1.status_code} | 首次延迟 {warm_ms:.1f} ms | 稳态 4 题并行延迟 {ms:.1f} ms")
entries = data.get("answers") or data.get("decisions") or data.get("results") or data.get("outputs")
if isinstance(entries, dict):
    for name, item in entries.items():
        if isinstance(item, dict):
            probs = item.get("probabilities")
            mass = item.get("label_mass")
            picked = item.get("choice", item.get("score"))
            print(f"    - {name} ({item.get('type')}): picked={picked!r} | label_mass={mass:.4f} | probabilities={json.dumps(probs, ensure_ascii=False)}")
        else:
            print(f"    - {name}: {json.dumps(item, ensure_ascii=False)}")
elif isinstance(entries, list):
    for item in entries:
        name = item.get("name") or item.get("id")
        val = item.get("value", item.get("answer", item.get("choice", item.get("score"))))
        mass = item.get("label_mass")
        probs = item.get("probabilities")
        print(f"    - {name}: value={val!r} | label_mass={mass} | probabilities={json.dumps(probs, ensure_ascii=False)}")
else:
    print(f"  原始响应：{json.dumps(data, ensure_ascii=False)}")
PY

  echo ""
  echo "--- [验证 3/5] POST :${APP_PORT}/api/thinking/stream 端到端 SSE 流式实测 ---"
  "$APP_PYTHON" - "$APP_PORT" "$AUTH_PASSWORD" <<'PY'
import json, sys, time
import httpx

port, password = sys.argv[1], sys.argv[2]
base = f"http://127.0.0.1:{port}"
body_text = (
    "核心议题：在 12GB 显存的 RTX 4070 Super 上，如何搭建稳定的本地 SGLang 双模型联调环境？"
    "参考之前的部署复盘经验，我对比了两套备选方案："
    "方案 A 是单模型同时承担门控和图谱生成，缺点是每次停笔都会触发高延迟推理且容易卡顿；"
    "方案 B 是用 Qwen3-0.6B 做零输出门控、Qwen3-4B-FP8 做流式增量 IBIS 卡片，"
    "优势是显存可控且支持 RadixAttention 前缀复用，但需要精细控制静态显存比例防止 OOM。"
)

events: list[tuple[str, dict]] = []
with httpx.Client(timeout=60.0, trust_env=False) as client:
    login = client.post(f"{base}/api/login", json={"password": password})
    login.raise_for_status()

    t0 = time.perf_counter()
    first_op_ms = None
    with client.stream(
        "POST",
        f"{base}/api/thinking/stream",
        json={
            "diary_id": "wsl-4070s-e2e",
            "diary_date": "2026-12-14",
            "body": body_text,
            "prev_body": "",
            "seq": 1,
        },
    ) as resp:
        resp.raise_for_status()
        current_event = "message"
        data_lines: list[str] = []
        for raw_line in resp.iter_lines():
            if raw_line.startswith("event:"):
                current_event = raw_line[6:].strip()
            elif raw_line.startswith("data:"):
                data_lines.append(raw_line[5:].strip())
            elif raw_line == "":
                if data_lines:
                    payload = json.loads("\n".join(data_lines))
                    events.append((current_event, payload))
                    if current_event == "graph_op" and first_op_ms is None:
                        first_op_ms = (time.perf_counter() - t0) * 1000.0
                    current_event = "message"
                    data_lines = []
        if data_lines:
            events.append((current_event, json.loads("\n".join(data_lines))))
    total_ms = (time.perf_counter() - t0) * 1000.0

event_names = [n for n, _ in events]
gates = [d for n, d in events if n == "gate"]
ops = [d for n, d in events if n == "graph_op"]
rags = [d for n, d in events if n == "rag_hint"]
ckpts = [d for n, d in events if n == "checkpoint"]
dones = [d for n, d in events if n == "done"]
errors = [d for n, d in events if n == "error"]

print(f"  SSE 事件序列 : {event_names}")
print(f"  首卡片延迟   : {f'{first_op_ms:.1f} ms' if first_op_ms is not None else 'N/A'} | 总耗时 {total_ms:.1f} ms")
if gates:
    g = gates[0]
    print(f"  [gate]       should_update={g.get('should_update')} move={g.get('thinking_move')} "
          f"complexity={g.get('complexity')} mass={g.get('label_mass')} need_rag={g.get('need_rag')} "
          f"effort={g.get('effort')} gate_ms={g.get('gate_ms')}ms fallback={g.get('fallback')}")
    if g.get("fallback") is True:
        print("  ⚠ 警告：gate 返回 fallback=True，说明 :30001/v1/decisions 未直接生效而退回了启发式兜底，请检查 sglang-decision.log。", file=sys.stderr)
print(f"  [graph_op]   共 {len(ops)} 条合法 IBIS 操作：")
for item in ops[:10]:
    op = item.get("op", {})
    if op.get("op") == "upsert_node":
        print(f"    - node {op.get('id')} [{op.get('kind')}] parent={op.get('parent_id')}: {op.get('label')}")
    else:
        print(f"    - {op.get('op')} {op}")
print(f"  [rag_hint]   共 {len(rags)} 条旁路历史参考：")
for item in rags:
    h = item.get("hint", {})
    print(f"    - [{h.get('relation')}] conf={h.get('confidence')} {h.get('title')}: {str(h.get('snippet', ''))[:70]}")
if ckpts:
    c = ckpts[0]["checkpoint"]
    m = c.get("metrics", {})
    print(f"  [checkpoint] ckpt_id={c.get('ckpt_id')} branch={c.get('branch_name')} "
          f"tok/s={m.get('tok_per_sec')} effort={m.get('effort')} gate_ms={m.get('gate_ms')}ms")
if dones:
    print(f"  [done]       {json.dumps(dones[-1], ensure_ascii=False)}")
if errors:
    print(f"  ✗ [error]    {json.dumps(errors, ensure_ascii=False)}", file=sys.stderr)
    sys.exit(1)

missing = []
if not gates:
    missing.append("gate")
if not ops:
    missing.append("graph_op")
if not ckpts:
    missing.append("checkpoint")
if missing:
    print(f"  ✗ 缺少必要 SSE 事件：{missing}", file=sys.stderr)
    sys.exit(1)
if not rags:
    print("  ℹ 未产出 rag_hint（若使用 --verify-only 且运行库暂无历史记录，属正常现象；完整模式会自动向独立联调库写入 1 条复盘种子）。")
else:
    print("  ✓ 四类核心 SSE 事件（gate / graph_op / rag_hint / checkpoint）全部验收通过")
PY

  echo ""
  echo "--- [验证 4/5] 离线「提交整理」提取闭环实测（/capture + /submit） ---"
  "$APP_PYTHON" - "$APP_PORT" "$AUTH_PASSWORD" <<'PY'
import json, sys, time, uuid
import httpx

port, password = sys.argv[1], sys.argv[2]
base = f"http://127.0.0.1:{port}"
diary_date = "2099-12-30"
diary_text = (
    "【开头】\n"
    f"日期：{diary_date}\n"
    "一句话：验证本地离线双模型提交整理闭环\n\n"
    "【状态】\n"
    "精力：专注\n"
    "心情：平静\n\n"
    "【内容】\n"
    "今天在评估本地实时思考方案时，我对比了单模型直接跑思考图谱和拆成零输出门控加轻量流式出图两套方案。"
    "最后选了拆成零输出门控加轻量流式出图，因为单模型停笔延迟太高。"
)

with httpx.Client(timeout=90.0, trust_env=False) as client:
    client.post(f"{base}/api/login", json={"password": password}).raise_for_status()
    ensured = client.post(f"{base}/api/diaries/ensure", json={"diary_date": diary_date})
    ensured.raise_for_status()
    diary = ensured.json()
    diary_id = diary["id"]
    draft_ver = (diary.get("draft") or {}).get("draft_version") or 0

    t0 = time.perf_counter()
    cap_resp = client.post(
        f"{base}/api/diaries/{diary_id}/capture",
        json={
            "body": diary_text,
            "capture_mode": "template",
            "expected_version": draft_ver,
            "idempotency_key": f"wsl-verify-cap-{uuid.uuid4().hex[:10]}",
            "accepted_spans": [],
        },
    )
    cap_resp.raise_for_status()
    cap = cap_resp.json()
    rev_id = cap["revision_id"]
    next_ver = cap["draft_version"]

    # 轮询原生判断拆解处理完成
    insights = None
    for _ in range(90):
        ins_resp = client.get(f"{base}/api/diaries/{diary_id}/insights", params={"revision_id": rev_id})
        ins_resp.raise_for_status()
        insights = ins_resp.json()
        state = insights["processing"]["state"]
        if state in ("preview_ready", "terminal_failed", "retryable_failed", "stale"):
            break
        time.sleep(0.5)
    cap_ms = (time.perf_counter() - t0) * 1000.0
    if not insights or insights["processing"]["state"] != "preview_ready":
        print(f"  ✗ capture 整理失败：{json.dumps(insights, ensure_ascii=False)}", file=sys.stderr)
        sys.exit(1)
    print(f"  ✓ /capture 拆解完成 ({cap_ms:.0f} ms): state={insights['processing']['state']} cases={len(insights.get('case_refs') or [])}")

    # 验证 /submit 个人候选提取任务
    t1 = time.perf_counter()
    sub_resp = client.post(
        f"{base}/api/diaries/{diary_id}/submit",
        json={
            "body": diary_text + "\n补充：晚上打算早点休息。",
            "expected_version": next_ver,
            "capture_mode": "template",
            "accepted_spans": [],
        },
    )
    sub_resp.raise_for_status()
    sub = sub_resp.json()
    job_id = sub["job_id"]
    job = None
    for _ in range(90):
        jr = client.get(f"{base}/api/jobs/{job_id}")
        jr.raise_for_status()
        job = jr.json()
        if job["status"] in ("succeeded", "failed", "cancelled", "stale"):
            break
        time.sleep(0.5)
    sub_ms = (time.perf_counter() - t1) * 1000.0
    if not job or job["status"] != "succeeded":
        print(f"  ✗ /submit 提取失败：{json.dumps(job, ensure_ascii=False)}", file=sys.stderr)
        sys.exit(1)
    result = json.loads(job.get("result_json") or "{}")
    print(f"  ✓ /submit 个人提取完成 ({sub_ms:.0f} ms): accepted={result.get('accepted')} rejected={result.get('rejected')}")
PY

  echo ""
  echo "--- [验证 5/5] Pensieve 桌面端「模型设置」(⌘, / Ctrl+,) 精确配置 ---"
  local wsl_ip win_lan_ip tailscale_ip
  wsl_ip="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
  win_lan_ip=""
  if command -v powershell.exe >/dev/null 2>&1; then
    win_lan_ip="$(powershell.exe -NoProfile -Command "(Get-NetIPAddress -AddressFamily IPv4 | Where-Object { \$_.IPAddress -notlike '127.*' -and \$_.IPAddress -notlike '169.254.*' -and \$_.InterfaceAlias -notlike '*WSL*' -and \$_.InterfaceAlias -notlike '*vEthernet*' } | Select-Object -First 1 -ExpandProperty IPAddress)" 2>/dev/null | tr -d '\r\n' || true)"
  fi
  tailscale_ip=""
  if command -v tailscale >/dev/null 2>&1; then
    tailscale_ip="$(tailscale ip -4 2>/dev/null | head -n 1 | tr -d '\r\n' || true)"
  elif command -v tailscale.exe >/dev/null 2>&1; then
    tailscale_ip="$(tailscale.exe ip -4 2>/dev/null | head -n 1 | tr -d '\r\n' || true)"
  fi

  local remote_ip="${tailscale_ip:-${win_lan_ip:-<Windows_局域网或Tailscale_IP>}}"
  echo "  探测到的网络地址：WSL2=${wsl_ip:-N/A} | Windows LAN=${win_lan_ip:-N/A} | Tailscale=${tailscale_ip:-N/A}"
  echo ""
  echo "  [场景 A] Windows 本机 Pensieve 桌面端（Ctrl+, -> 模型设置）："
  echo "    API 地址（主生成端点） : http://127.0.0.1:${MAIN_PORT}/v1"
  echo "    模型名称               : ${MAIN_REPO}"
  echo "    API 密钥               : EMPTY"
  echo "    决策端点地址           : http://127.0.0.1:${DECISION_PORT}"
  echo "    决策模型名称           : ${DECISION_REPO}"
  echo ""
  echo "  [场景 B] Mac 跨机 Pensieve 桌面端（⌘, -> 模型设置）："
  echo "    API 地址（主生成端点） : http://${remote_ip}:${MAIN_PORT}/v1"
  echo "    模型名称               : ${MAIN_REPO}"
  echo "    API 密钥               : EMPTY"
  echo "    决策端点地址           : http://${remote_ip}:${DECISION_PORT}"
  echo "    决策模型名称           : ${DECISION_REPO}"
  echo ""
  echo "  ℹ 若 Mac 跨机直连 Windows IP 端口不通（WSL2 默认 NAT 模式），可在 Windows 侧二选一："
  echo "    1) 推荐（Win11 22H2+）：在 %USERPROFILE%\\.wslconfig 的 [wsl2] 下加 networkingMode=mirrored（放行 30000/30001 入站）；"
  echo "    2) 或在 Windows 管理员 PowerShell 执行端口转发（把 WSL2 IP ${wsl_ip:-<WSL_IP>} 映射到宿主）："
  echo "       netsh interface portproxy add v4tov4 listenaddress=0.0.0.0 listenport=${MAIN_PORT} connectaddress=${wsl_ip:-<WSL_IP>} connectport=${MAIN_PORT}"
  echo "       netsh interface portproxy add v4tov4 listenaddress=0.0.0.0 listenport=${DECISION_PORT} connectaddress=${wsl_ip:-<WSL_IP>} connectport=${DECISION_PORT}"
}

if (( DRY_RUN == 1 )); then
  log_section "[DRY-RUN] Windows WSL2 RTX 4070 Super 部署与验收计划"
  echo "  仓库目录         : $ROOT_DIR"
  echo "  SGLang 独立环境  : $SGLANG_VENV ($SGLANG_SPEC)"
  echo "  模型目录         : $MODEL_DIR (下载源: $MODEL_SOURCE)"
  echo "    - 决策模型     : $DECISION_DIR (--served-model-name $DECISION_REPO)"
  echo "    - 主生成模型   : $MAIN_DIR (--served-model-name $MAIN_REPO)"
  echo "  联调数据库       : $VERIFY_DB (user_specified=$USER_SPECIFIED_DB)"
  echo "  绑定地址与端口   : ${BIND_HOST} -> :${DECISION_PORT} / :${MAIN_PORT} / :${APP_PORT}"
  echo "  模式开关         : check_only=$CHECK_ONLY skip_install=$SKIP_INSTALL skip_download=$SKIP_DOWNLOAD verify_only=$VERIFY_ONLY stop_after_verify=$STOP_AFTER_VERIFY"
  echo ""
  echo "  [DRY-RUN] 实际启动命令预览（调用 scripts/hackathon_start.sh --profile local-12g --dry-run）："
  PENSIEVE_GPU_BACKEND=cuda \
  PENSIEVE_GPU_VRAM_GB=12 \
  PENSIEVE_AVAIL_RAM_GB=20 \
  PENSIEVE_BIND_HOST="$BIND_HOST" \
  PENSIEVE_MAIN_PORT="$MAIN_PORT" \
  PENSIEVE_DECISION_PORT="$DECISION_PORT" \
  PENSIEVE_APP_PORT="$APP_PORT" \
  PENSIEVE_MAIN_MEM_FRACTION="$MAIN_MEM_FRACTION" \
  PENSIEVE_SGLANG_PYTHON="$SGLANG_VENV/bin/python" \
  PENSIEVE_DECISION_MODEL="$DECISION_DIR" \
  PENSIEVE_DECISION_SERVED_NAME="$DECISION_REPO" \
  PENSIEVE_MAIN_MODEL="$MAIN_DIR" \
  PENSIEVE_MAIN_SERVED_NAME="$MAIN_REPO" \
  PENSIEVE_OFFLINE=1 \
  PENSIEVE_THINKING_MOCK=0 \
    "$HACKATHON_SCRIPT" --profile local-12g --dry-run
  exit 0
fi

if (( VERIFY_ONLY == 1 )); then
  APP_PYTHON="${PENSIEVE_PYTHON:-$ROOT_DIR/.venv/bin/python}"
  if [[ ! -x "$APP_PYTHON" ]]; then
    APP_PYTHON="$(command -v python3 || command -v python)"
  fi
  run_verification
  exit 0
fi

preflight_check
if (( CHECK_ONLY == 1 )); then
  echo ""
  echo "✓ 资源与安全预检完成（--check-only 模式退出）。"
  exit 0
fi

setup_environments
prepare_models
launch_stack
run_verification

if (( STOP_AFTER_VERIFY == 1 )); then
  echo ""
  echo "✓ 五项真模型验收完成（--stop-after-verify 模式即将清理本脚本拉起的进程）。"
  exit 0
fi

echo ""
echo "============================================================"
echo "✓ 全部五项验收完成，双 SGLang 与 Pensieve 服务保持运行中。"
echo "  Web 写作入口 : http://127.0.0.1:${APP_PORT}/write (密码: ${AUTH_PASSWORD})"
echo "  日志目录     : ${LOG_DIR}"
echo "  按 Ctrl+C 一键安全停止全部服务。"
echo "============================================================"
wait "$STACK_PID"
