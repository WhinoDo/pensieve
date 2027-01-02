#!/usr/bin/env bash
# Pensieve × Google Colab 大显存离线部署演练与产物回收编排脚本（阶段三：专场 3A / 3B / 3C）
#
# 设计红线：
#   1. 零隐私上云：源码包仅收集 `git ls-files -co --exclude-standard` 受控文件并经条目黑名单双重审计，物理阻断 .env / .local / *.db / 私钥上传；
#   2. 48GB + Triton 等效路径：远端统一走 `start_local_sglang.sh --profile colab-w7900d-sim`，不调 NVIDIA 专属算子；
#   3. Drive 持久化 + 本地 NVMe 加载：权重从 `/content/drive/MyDrive/pensieve-models` 拷入 `/content/models` 再启动 SGLang；
#   4. 用完即焚防空烧：支持 `pull --stop` 在拉回评测报告与火焰图后立即执行 `colab stop` 释放计费实例。
#
# 宿主机侧用法（本机开发机驱动 colab CLI）：
#   ./scripts/colab_rehearsal.sh preflight [-s <session>] [--auth oauth2|adc]
#   ./scripts/colab_rehearsal.sh bundle [--output /tmp/pensieve-colab.tar.gz] [--dry-run]
#   ./scripts/colab_rehearsal.sh sync -s <session> [--auth oauth2|adc] [--transport exec|ssh] [--dry-run]
#   ./scripts/colab_rehearsal.sh exec-stage -s <session> <bootstrap|stage-models|3ab|3c> [--env KEY=VAL ...] [-- stage_args...]
#   ./scripts/colab_rehearsal.sh pull -s <session> [--dest data/colab-runs/<dir>] [--stop] [--dry-run]
#
# Colab VM 侧用法（在远端 /content/pensieve 内执行，也可由 exec-stage 自动触发）：
#   ./scripts/colab_rehearsal.sh vm-bootstrap [--dry-run]
#   ./scripts/colab_rehearsal.sh vm-stage-models [--only-decision] [--drive-cache <dir>] [--local-dir /content/models] [--dry-run]
#   ./scripts/colab_rehearsal.sh vm-bench-3ab [--limit 40] [--sgl-eval-task mmlu|gsm8k|none] [--sgl-eval-num 1000] [--dry-run]
#   ./scripts/colab_rehearsal.sh vm-tune-3c [--personal-cases <jsonl>] [--steps 60] [--dry-run]
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

usage() {
  sed -n '2,22p' "$0"
}

resolve_colab_bin() {
  if [[ -n "${COLAB_BIN:-}" ]]; then
    if [[ -x "$COLAB_BIN" ]]; then
      echo "$COLAB_BIN"
      return 0
    fi
    echo "错误：指定的 COLAB_BIN 不可执行：$COLAB_BIN" >&2
    return 1
  fi
  if command -v colab >/dev/null 2>&1; then
    command -v colab
    return 0
  fi
  if [[ -x "$HOME/.local/bin/colab" ]]; then
    echo "$HOME/.local/bin/colab"
    return 0
  fi
  echo "错误：未找到 colab CLI（可通过 uv tool install google-colab-cli 安装）。" >&2
  return 1
}

model_slug() {
  # 将 HuggingFace Repo ID（如 Qwen/Qwen3-0.6B）映射为安全的单层本地目录名（Qwen--Qwen3-0.6B）
  local repo="$1"
  repo="${repo#/}"
  repo="${repo%/}"
  printf '%s' "${repo//\//--}"
}

audit_archive_privacy() {
  local archive_path="$1"
  local entries
  entries="$(tar -zt < "$archive_path")"
  if [[ -z "$entries" ]]; then
    echo "✗ 归档为空：$archive_path" >&2
    return 1
  fi
  local bad=()
  local line
  while IFS= read -r line; do
    [[ -n "$line" ]] || continue
    case "$line" in
      .env.example|*/.env.example|crates/pensieve-desktop/assets/hot-update-public.pem)
        continue
        ;;
      .env|.env.*|*/.env|*/.env.*|.local/*|*/.local/*|*.db|*.db-shm|*.db-wal|*.sqlite|*.sqlite3|*.pem|*.key|*runs.json)
        bad+=("$line")
        ;;
    esac
  done <<< "$entries"

  if (( ${#bad[@]} > 0 )); then
    echo "✗ 隐私安全审计未通过！归档中发现禁止上云的敏感条目：" >&2
    printf '  - %s\n' "${bad[@]}" >&2
    rm -f "$archive_path"
    return 1
  fi
  local count
  count="$(printf '%s\n' "$entries" | wc -l | tr -d ' ')"
  echo "✓ 源码包隐私审计通过：共 ${count} 个受控条目（零 .env / .local / *.db / 私钥）"
}

run_vm_cmd() {
  # 在远端 Colab 会话中执行命令并透传退出码；默认走 `colab exec`（免 SSH 密钥、规避 SSH 并发 429 限制）
  local colab_bin="$1"
  local auth_mode="$2"
  local transport="$3"
  local session="$4"
  local remote_cwd="$5"
  shift 5
  local -a env_pairs=()
  while (( $# > 0 )); do
    if [[ "$1" == "--" ]]; then
      shift
      break
    fi
    env_pairs+=("$1")
    shift
  done
  local -a argv=("$@")

  local -a colab_prefix=("$colab_bin")
  if [[ -n "$auth_mode" ]]; then
    colab_prefix+=("--auth=${auth_mode}")
  fi

  if [[ "$transport" == "ssh" ]]; then
    local quoted_cmd="cd $(printf '%q' "$remote_cwd") && env"
    local pair
    for pair in ${env_pairs[@]+"${env_pairs[@]}"}; do
      quoted_cmd+=" $(printf '%q' "$pair")"
    done
    local arg
    for arg in "${argv[@]}"; do
      quoted_cmd+=" $(printf '%q' "$arg")"
    done
    "${colab_prefix[@]}" ssh -s "$session" -- "$quoted_cmd" </dev/null
    return $?
  fi

  # transport == exec：通过 colab exec --env 传递参数列表，由 Python subprocess.run 直接执行并透传返回码
  local argv_json
  argv_json="$(python3 - "${argv[@]}" <<'PY'
import json, sys
print(json.dumps(sys.argv[1:], ensure_ascii=False))
PY
)"
  local -a exec_args=(
    exec -s "$session"
    --timeout "${PENSIEVE_COLAB_EXEC_TIMEOUT:-600}"
    --env "PENSIEVE_REMOTE_CWD=${remote_cwd}"
    --env "PENSIEVE_REMOTE_ARGV_JSON=${argv_json}"
  )
  local pair
  for pair in ${env_pairs[@]+"${env_pairs[@]}"}; do
    exec_args+=(--env "$pair")
  done
  "${colab_prefix[@]}" "${exec_args[@]}" <<'PY'
import json, os, subprocess, sys
cwd = os.environ["PENSIEVE_REMOTE_CWD"]
argv = json.loads(os.environ["PENSIEVE_REMOTE_ARGV_JSON"])
os.makedirs(cwd, exist_ok=True)
proc = subprocess.Popen(
    argv,
    cwd=cwd,
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    bufsize=1,
)
assert proc.stdout is not None
for line in proc.stdout:
    sys.stdout.write(line)
    sys.stdout.flush()
rc = proc.wait()
if rc != 0:
    sys.exit(rc)
PY
}

cmd_preflight() {
  local session=""
  local auth_mode=""
  local dry_run=0
  while (( $# > 0 )); do
    case "$1" in
      -s|--session) session="${2:-}"; shift 2 ;;
      --auth) auth_mode="${2:-}"; shift 2 ;;
      --auth=*) auth_mode="${1#--auth=}"; shift ;;
      --dry-run) dry_run=1; shift ;;
      *) echo "未知参数：$1" >&2; exit 2 ;;
    esac
  done

  local colab_bin
  colab_bin="$(resolve_colab_bin)"
  local -a prefix=("$colab_bin")
  [[ -n "$auth_mode" ]] && prefix+=("--auth=${auth_mode}")

  echo "=== Pensieve × Colab 开卡前本地预检 ==="
  echo "  colab CLI : $colab_bin"
  echo "  仓库目录  : $ROOT_DIR"
  if (( dry_run == 1 )); then
    echo "  [DRY-RUN] 将依次执行：${prefix[*]} whoami / sessions / usage"
    return 0
  fi

  echo "--- [1/3] 鉴权状态 ---"
  "${prefix[@]}" whoami | grep -E '^(Auth provider:|Expires in:|Scopes:)' || true
  echo "--- [2/3] 活跃会话（防重复开机与遗留空烧）---"
  "${prefix[@]}" sessions
  if [[ -n "$session" ]]; then
    echo "--- [2b] 指定会话状态 (${session}) ---"
    "${prefix[@]}" status -s "$session" || true
  fi
  echo "--- [3/3] 计算单元余额 ---"
  "${prefix[@]}" usage
}

cmd_bundle() {
  local output=""
  local dry_run=0
  while (( $# > 0 )); do
    case "$1" in
      -o|--output) output="${2:-}"; shift 2 ;;
      --dry-run) dry_run=1; shift ;;
      *) echo "未知参数：$1" >&2; exit 2 ;;
    esac
  done

  if [[ -z "$output" ]]; then
    output="${TMPDIR:-/tmp}/pensieve-colab-bundle-$$.tar.gz"
  fi

  if (( dry_run == 1 )); then
    echo "[DRY-RUN] 将通过 git ls-files 受控清单生成纯净工作树源码包：$output（并执行敏感文件审计）"
    return 0
  fi

  mkdir -p "$(dirname "$output")"
  python3 - "$ROOT_DIR" "$output" <<'PY'
import os, subprocess, sys, tarfile

root_dir, out_path = sys.argv[1], sys.argv[2]
raw = subprocess.check_output(
    ["git", "-C", root_dir, "ls-files", "-co", "--exclude-standard", "-z"]
)
rel_paths = sorted({p.decode("utf-8") for p in raw.split(b"\0") if p})
with tarfile.open(out_path, "w:gz") as tf:
    for rel in rel_paths:
        full = os.path.join(root_dir, rel)
        if not os.path.isfile(full) or os.path.islink(full):
            continue
        tf.add(full, arcname=rel, recursive=False)
PY
  audit_archive_privacy "$output"
  local size_kb
  size_kb="$(du -k "$output" | awk '{print $1}')"
  echo "✓ 纯净演练源码包已就绪：$output (${size_kb} KB)"
}

cmd_sync() {
  local session=""
  local auth_mode=""
  local transport="exec"
  local remote_dir="/content/pensieve"
  local dry_run=0
  while (( $# > 0 )); do
    case "$1" in
      -s|--session) session="${2:-}"; shift 2 ;;
      --auth) auth_mode="${2:-}"; shift 2 ;;
      --auth=*) auth_mode="${1#--auth=}"; shift ;;
      --transport) transport="${2:-}"; shift 2 ;;
      --remote-dir) remote_dir="${2:-}"; shift 2 ;;
      --dry-run) dry_run=1; shift ;;
      *) echo "未知参数：$1" >&2; exit 2 ;;
    esac
  done

  if [[ -z "$session" ]]; then
    echo "错误：sync 需要通过 -s <session> 指定目标 Colab 会话名称。" >&2
    exit 2
  fi

  local tmp_tar="${TMPDIR:-/tmp}/pensieve-colab-sync-${session}-$$.tar.gz"
  if (( dry_run == 1 )); then
    echo "[DRY-RUN] sync -> session=${session} transport=${transport} remote_dir=${remote_dir}"
    cmd_bundle --output "$tmp_tar" --dry-run
    echo "[DRY-RUN] colab upload -s ${session} ${tmp_tar} /content/pensieve-src.tar.gz"
    echo "[DRY-RUN] 远端解压至 ${remote_dir}（保留已有 data/bench-traces 与 data/profiler-traces）"
    return 0
  fi

  local colab_bin
  colab_bin="$(resolve_colab_bin)"
  local -a prefix=("$colab_bin")
  [[ -n "$auth_mode" ]] && prefix+=("--auth=${auth_mode}")

  trap 'rm -f "$tmp_tar"' RETURN
  cmd_bundle --output "$tmp_tar"

  echo "正在上传纯净源码包至 Colab 会话 '${session}' ..."
  "${prefix[@]}" upload -s "$session" "$tmp_tar" "/content/pensieve-src.tar.gz"

  echo "正在远端解压同步至 ${remote_dir} ..."
  run_vm_cmd "$colab_bin" "$auth_mode" "$transport" "$session" "/content" -- \
    bash -c "mkdir -p $(printf '%q' "$remote_dir") && tar -xzf /content/pensieve-src.tar.gz -C $(printf '%q' "$remote_dir") && chmod +x $(printf '%q' "$remote_dir")/scripts/*.sh && rm -f /content/pensieve-src.tar.gz"
  echo "✓ 代码已同步至 ${session}:${remote_dir}"
}

cmd_exec_stage() {
  local session=""
  local auth_mode=""
  local transport="exec"
  local remote_dir="/content/pensieve"
  local stage=""
  local dry_run=0
  local -a env_pairs=()
  local -a stage_args=()

  while (( $# > 0 )); do
    case "$1" in
      -s|--session) session="${2:-}"; shift 2 ;;
      --auth) auth_mode="${2:-}"; shift 2 ;;
      --auth=*) auth_mode="${1#--auth=}"; shift ;;
      --transport) transport="${2:-}"; shift 2 ;;
      --remote-dir) remote_dir="${2:-}"; shift 2 ;;
      --env) env_pairs+=("${2:-}"); shift 2 ;;
      --env=*) env_pairs+=("${1#--env=}"); shift ;;
      --dry-run) dry_run=1; shift ;;
      --)
        shift
        stage_args+=("$@")
        break
        ;;
      bootstrap|stage-models|3ab|3c)
        stage="$1"
        shift
        ;;
      *)
        if [[ -z "$stage" ]]; then
          echo "未知参数或阶段名：$1（可选阶段：bootstrap | stage-models | 3ab | 3c）" >&2
          exit 2
        fi
        stage_args+=("$1")
        shift
        ;;
    esac
  done

  if [[ -z "$session" || -z "$stage" ]]; then
    echo "错误：用法 ./scripts/colab_rehearsal.sh exec-stage -s <session> <bootstrap|stage-models|3ab|3c> [--env K=V ...]" >&2
    exit 2
  fi

  local vm_subcmd="vm-${stage}"
  case "$stage" in
    bootstrap) vm_subcmd="vm-bootstrap" ;;
    stage-models) vm_subcmd="vm-stage-models" ;;
    3ab) vm_subcmd="vm-bench-3ab" ;;
    3c) vm_subcmd="vm-tune-3c" ;;
  esac

  if (( dry_run == 1 )); then
    local redacted_envs=()
    local pair
    for pair in ${env_pairs[@]+"${env_pairs[@]}"}; do
      case "$pair" in
        *TOKEN*=*|*KEY*=*|*SECRET*=*|*PASSWORD*=*)
          redacted_envs+=("${pair%%=*}=<REDACTED>")
          ;;
        *)
          redacted_envs+=("$pair")
          ;;
      esac
    done
    echo "[DRY-RUN] 将在远端 ${session}:${remote_dir} (transport=${transport}) 执行：./scripts/colab_rehearsal.sh ${vm_subcmd} ${stage_args[*]:-}"
    if (( ${#redacted_envs[@]} > 0 )); then
      echo "[DRY-RUN] 注入环境变量：${redacted_envs[*]}"
    fi
    return 0
  fi

  local colab_bin
  colab_bin="$(resolve_colab_bin)"
  run_vm_cmd "$colab_bin" "$auth_mode" "$transport" "$session" "$remote_dir" \
    ${env_pairs[@]+"${env_pairs[@]}"} -- \
    ./scripts/colab_rehearsal.sh "$vm_subcmd" ${stage_args[@]+"${stage_args[@]}"}
}

cmd_pull() {
  local session=""
  local auth_mode=""
  local transport="exec"
  local remote_dir="/content/pensieve"
  local dest=""
  local stop_after=0
  local include_weights=0
  local dry_run=0

  while (( $# > 0 )); do
    case "$1" in
      -s|--session) session="${2:-}"; shift 2 ;;
      --auth) auth_mode="${2:-}"; shift 2 ;;
      --auth=*) auth_mode="${1#--auth=}"; shift ;;
      --transport) transport="${2:-}"; shift 2 ;;
      --remote-dir) remote_dir="${2:-}"; shift 2 ;;
      --dest) dest="${2:-}"; shift 2 ;;
      --stop) stop_after=1; shift ;;
      --include-gateway-weights) include_weights=1; shift ;;
      --dry-run) dry_run=1; shift ;;
      *) echo "未知参数：$1" >&2; exit 2 ;;
    esac
  done

  if [[ -z "$session" ]]; then
    echo "错误：pull 需要通过 -s <session> 指定目标 Colab 会话名称。" >&2
    exit 2
  fi

  local ts
  ts="$(date +%Y%m%d-%H%M%S)"
  if [[ -z "$dest" ]]; then
    dest="$ROOT_DIR/data/colab-runs/${session}-${ts}"
  fi

  if (( dry_run == 1 )); then
    echo "[DRY-RUN] 将打包远端 ${session}:${remote_dir}/data/{bench-traces,profiler-traces,sglang-logs} 并下载至：${dest}"
    if (( stop_after == 1 )); then
      echo "[DRY-RUN] 下载校验完成后将自动执行：colab stop -s ${session}"
    else
      echo "[DRY-RUN] 未传 --stop：保留远端会话（用完请执行 colab stop -s ${session}）"
    fi
    return 0
  fi

  local colab_bin
  colab_bin="$(resolve_colab_bin)"
  local -a prefix=("$colab_bin")
  [[ -n "$auth_mode" ]] && prefix+=("--auth=${auth_mode}")

  local remote_tar="/content/pensieve-colab-artifacts-${ts}.tar.gz"
  local pack_script
  if (( include_weights == 1 )); then
    pack_script='tar -czf "$1" $(for p in data/bench-traces data/profiler-traces data/sglang-logs data/models/personal-gateway; do [ -e "$p" ] && echo "$p"; done)'
  else
    pack_script='tar -czf "$1" --exclude="*.safetensors" --exclude="*.bin" $(for p in data/bench-traces data/profiler-traces data/sglang-logs data/models/personal-gateway/runs.json; do [ -e "$p" ] && echo "$p"; done)'
  fi

  echo "正在远端打包实验报告与 Profiler 火焰图 ..."
  run_vm_cmd "$colab_bin" "$auth_mode" "$transport" "$session" "$remote_dir" -- \
    bash -c "$pack_script" _ "$remote_tar"

  mkdir -p "$dest"
  local local_tar="$dest/artifacts.tar.gz"
  echo "正在拉回评测产物至 ${dest} ..."
  "${prefix[@]}" download -s "$session" "$remote_tar" "$local_tar"
  tar -xz -C "$dest" < "$local_tar"
  echo "✓ 产物已完整解压至：${dest}"

  if (( stop_after == 1 )); then
    echo "正在执行用完即焚：释放 Colab 计费实例 '${session}' ..."
    "${prefix[@]}" stop -s "$session"
    echo "✓ 实例 '${session}' 已停止计费。"
  else
    echo "⚠ 提醒：实例 '${session}' 仍在计费运行中；确认所有实验完成后请立即执行："
    echo "  colab stop -s ${session}"
  fi
}

resolve_vm_python() {
  local vm_venv="${PENSIEVE_VM_VENV:-/content/.venv-sglang}"
  if [[ -n "${PENSIEVE_VM_PYTHON:-}" && -x "${PENSIEVE_VM_PYTHON}" ]]; then
    echo "$PENSIEVE_VM_PYTHON"
    return 0
  fi
  if [[ -x "${vm_venv}/bin/python" ]]; then
    echo "${vm_venv}/bin/python"
    return 0
  fi
  command -v python3 || command -v python
}

cmd_vm_bootstrap() {
  local dry_run=0
  local sglang_spec="${PENSIEVE_COLAB_SGLANG_SPEC:-sglang[all]}"
  local vm_venv="${PENSIEVE_VM_VENV:-/content/.venv-sglang}"
  local py_ver="${PENSIEVE_VM_PYTHON_VERSION:-3.12}"
  while (( $# > 0 )); do
    case "$1" in
      --sglang-spec) sglang_spec="${2:-}"; shift 2 ;;
      --venv) vm_venv="${2:-}"; shift 2 ;;
      --python) py_ver="${2:-}"; shift 2 ;;
      --dry-run) dry_run=1; shift ;;
      *) echo "未知参数：$1" >&2; exit 2 ;;
    esac
  done

  echo "=== [Colab VM] 硬件预检与 SGLang 离线演练依赖安装 ==="
  if (( dry_run == 1 )); then
    echo "[DRY-RUN] 检查 nvidia-smi / free -g / df -h /content"
    echo "[DRY-RUN] 创建隔离虚拟环境：${vm_venv} (Python ${py_ver}) 并安装 ${sglang_spec} huggingface_hub -r requirements.txt（以及可选 sgl-eval）"
    return 0
  fi

  nvidia-smi || { echo "✗ 未检测到 NVIDIA GPU，请确认 Colab Runtime 已绑定 GPU。" >&2; exit 1; }
  free -g || true
  df -h /content || true

  local vm_py
  if command -v uv >/dev/null 2>&1; then
    if [[ ! -x "${vm_venv}/bin/python" ]]; then
      echo "创建 Python ${py_ver} 隔离虚拟环境（规避 Colab 系统 Python 3.13 缺少 outlines-core 预编译轮子）：${vm_venv}"
      uv venv --python "$py_ver" "$vm_venv"
    fi
    vm_py="${vm_venv}/bin/python"
    uv pip install --python "$vm_py" "$sglang_spec" "huggingface_hub[cli]" -r "$ROOT_DIR/requirements.txt"
    uv pip install --python "$vm_py" sgl-eval || echo "ℹ 可选包 sgl-eval 未安装（仅影响 --sgl-eval-task，不影响回放压测与 3C 微调）"
  else
    vm_py="$(command -v python3 || command -v python)"
    "$vm_py" -m pip install --upgrade pip
    "$vm_py" -m pip install "$sglang_spec" "huggingface_hub[cli]" -r "$ROOT_DIR/requirements.txt"
    "$vm_py" -m pip install sgl-eval || echo "ℹ 可选包 sgl-eval 未安装"
  fi

  "$vm_py" -m sglang.launch_server --help >/dev/null
  echo "✓ SGLang 与 Pensieve 运行依赖就绪 ($("$vm_py" --version), venv=${vm_venv})"
}

stage_single_repo() {
  local repo="$1"
  local local_root="$2"
  local drive_root="$3"
  local dry_run="$4"
  [[ -n "$repo" ]] || return 0

  local slug
  slug="$(model_slug "$repo")"
  local dst="${local_root}/${slug}"
  local drive_dir="${drive_root}/${slug}"

  has_valid_weights() {
    local d="$1"
    [[ -f "$d/config.json" ]] && compgen -G "$d/*.safetensors" >/dev/null
  }

  if (( dry_run == 1 )); then
    echo "[DRY-RUN] 准备权重 ${repo} -> 本地 NVMe: ${dst} (Drive 缓存: ${drive_dir})"
    return 0
  fi

  if has_valid_weights "$dst"; then
    echo "✓ 本地 NVMe 权重已就绪，跳过拷贝：$dst"
    return 0
  fi

  mkdir -p "$local_root"
  if [[ -n "$drive_root" && -d "$drive_dir" ]] && has_valid_weights "$drive_dir"; then
    echo "从 Google Drive 缓存高速拷入本地 NVMe：${drive_dir} -> ${dst} ..."
    rm -rf "$dst.partial"
    cp -a "$drive_dir" "$dst.partial"
    mv "$dst.partial" "$dst"
    echo "✓ 权重已从 Drive 就绪：$dst"
    return 0
  fi

  echo "本地与 Drive 均无缓存，正在从 HuggingFace 拉取 ${repo} -> ${dst} ..."
  local vm_py
  vm_py="$(resolve_vm_python)"
  "$vm_py" - "$repo" "$dst" <<'PY'
import os, sys
from huggingface_hub import snapshot_download

repo_id, local_dir = sys.argv[1], sys.argv[2]
token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or None
snapshot_download(
    repo_id=repo_id,
    local_dir=local_dir,
    token=token,
    ignore_patterns=["*.msgpack", "*.h5", "original/*"],
)
PY
  if ! has_valid_weights "$dst"; then
    echo "✗ 下载后未找到 config.json 或 *.safetensors：$dst" >&2
    exit 1
  fi
  echo "✓ 权重下载完成：$dst"

  if [[ -n "$drive_root" && -d "$(dirname "$drive_root")" ]]; then
    echo "正在将权重归档至 Google Drive 持久化目录（后续专场免重复下载）：${drive_dir} ..."
    mkdir -p "$drive_root"
    rm -rf "${drive_dir}.partial"
    cp -a "$dst" "${drive_dir}.partial"
    rm -rf "$drive_dir"
    mv "${drive_dir}.partial" "$drive_dir"
    echo "✓ Drive 持久化备份完成：${drive_dir}"
  else
    echo "ℹ 未检测到已挂载的 Google Drive ($(dirname "${drive_root:-/content/drive/MyDrive}"))，仅保留于本地 /content/models。"
  fi
}

cmd_vm_stage_models() {
  local local_dir="${PENSIEVE_MODEL_DIR:-/content/models}"
  local drive_cache="${PENSIEVE_DRIVE_MODEL_CACHE:-/content/drive/MyDrive/pensieve-models}"
  local decision_repo="${PENSIEVE_DECISION_REPO:-Qwen/Qwen3-0.6B}"
  local main_repo="${PENSIEVE_MAIN_REPO:-}"
  local draft_repo="${PENSIEVE_SPEC_DRAFT_REPO:-}"
  local only_decision=0
  local dry_run=0

  while (( $# > 0 )); do
    case "$1" in
      --local-dir) local_dir="${2:-}"; shift 2 ;;
      --drive-cache) drive_cache="${2:-}"; shift 2 ;;
      --decision-repo) decision_repo="${2:-}"; shift 2 ;;
      --main-repo) main_repo="${2:-}"; shift 2 ;;
      --draft-repo) draft_repo="${2:-}"; shift 2 ;;
      --only-decision) only_decision=1; shift ;;
      --dry-run) dry_run=1; shift ;;
      *) echo "未知参数：$1" >&2; exit 2 ;;
    esac
  done

  stage_single_repo "$decision_repo" "$local_dir" "$drive_cache" "$dry_run"
  if (( only_decision == 0 )); then
    if [[ -z "$main_repo" ]]; then
      echo "错误：未指定主模型 Repo ID。请设置 PENSIEVE_MAIN_REPO（例如 INT4 量化仓库）或传 --main-repo <repo>，若仅演练 0.6B 微调请加 --only-decision。" >&2
      exit 2
    fi
    stage_single_repo "$main_repo" "$local_dir" "$drive_cache" "$dry_run"
    if [[ -n "$draft_repo" ]]; then
      stage_single_repo "$draft_repo" "$local_dir" "$drive_cache" "$dry_run"
    fi
  fi
}

cmd_vm_bench_3ab() {
  local local_dir="${PENSIEVE_MODEL_DIR:-/content/models}"
  local decision_repo="${PENSIEVE_DECISION_REPO:-Qwen/Qwen3-0.6B}"
  local main_repo="${PENSIEVE_MAIN_REPO:-}"
  local main_served="${PENSIEVE_MAIN_SERVED_NAME:-Qwen4-35B-A3B}"
  local limit="${PENSIEVE_BENCH_LIMIT:-40}"
  local sgl_eval_task="${PENSIEVE_SGL_EVAL_TASK:-none}"
  local sgl_eval_num="${PENSIEVE_SGL_EVAL_NUM:-1000}"
  local tag="${PENSIEVE_RUN_TAG:-3ab}"
  local dry_run=0

  while (( $# > 0 )); do
    case "$1" in
      --local-dir) local_dir="${2:-}"; shift 2 ;;
      --main-repo) main_repo="${2:-}"; shift 2 ;;
      --main-served-name) main_served="${2:-}"; shift 2 ;;
      --limit) limit="${2:-}"; shift 2 ;;
      --sgl-eval-task) sgl_eval_task="${2:-}"; shift 2 ;;
      --sgl-eval-num) sgl_eval_num="${2:-}"; shift 2 ;;
      --tag) tag="${2:-}"; shift 2 ;;
      --dry-run) dry_run=1; shift ;;
      *) echo "未知参数：$1" >&2; exit 2 ;;
    esac
  done

  if [[ -z "$main_repo" ]]; then
    echo "错误：vm-bench-3ab 需要通过 PENSIEVE_MAIN_REPO 或 --main-repo 指定已落盘的主模型仓库 ID。" >&2
    exit 2
  fi

  # 若对比组为 DaisyRose-27B 且未显式覆盖对外模型名，自动使用原仓库名以命中 qwen3_sglang 方言
  local main_repo_lower
  main_repo_lower="$(printf '%s' "$main_repo" | tr '[:upper:]' '[:lower:]')"
  if [[ "$main_repo_lower" == *daisyrose* && -z "${PENSIEVE_MAIN_SERVED_NAME:-}" ]]; then
    main_served="$main_repo"
  fi

  local dec_path="${local_dir}/$(model_slug "$decision_repo")"
  local main_path="${local_dir}/$(model_slug "$main_repo")"
  local trace_dir="$ROOT_DIR/data/profiler-traces/${tag}"
  local out_dir="$ROOT_DIR/data/bench-traces/${tag}"

  if (( dry_run == 1 )); then
    echo "=== [DRY-RUN] 专场 3A/3B：48GB + Triton 模拟启动、回放压测与火焰图抓包 ==="
    PENSIEVE_GPU_BACKEND="${PENSIEVE_GPU_BACKEND:-cuda}" \
    PENSIEVE_GPU_VRAM_GB="${PENSIEVE_GPU_VRAM_GB:-80}" \
    PENSIEVE_DECISION_MODEL="$dec_path" \
    PENSIEVE_DECISION_SERVED_NAME="$decision_repo" \
    PENSIEVE_MAIN_MODEL="$main_path" \
    PENSIEVE_MAIN_SERVED_NAME="$main_served" \
    PENSIEVE_SGLANG_ADMIN_API_KEY="dry-run-admin-token" \
    SGLANG_TORCH_PROFILER_DIR="$trace_dir" \
      "$ROOT_DIR/scripts/start_local_sglang.sh" --profile colab-w7900d-sim --dry-run
    echo "[DRY-RUN] 回放压测：./scripts/benchmark_sglang_profile.sh --replay --profile --limit ${limit} (输出目录: ${out_dir})"
    if [[ "$sgl_eval_task" != "none" ]]; then
      echo "[DRY-RUN] 精度评测：sgl-eval run ${sgl_eval_task} --base-url http://127.0.0.1:30000/v1 --num-examples ${sgl_eval_num}"
    fi
    return 0
  fi

  if [[ ! -f "$dec_path/config.json" || ! -f "$main_path/config.json" ]]; then
    echo "✗ 本地 NVMe 权重目录未就绪（$dec_path 或 $main_path），请先运行 vm-stage-models。" >&2
    exit 1
  fi

  mkdir -p "$trace_dir" "$out_dir" "$ROOT_DIR/data/sglang-logs"
  local vm_py
  vm_py="$(resolve_vm_python)"
  export PENSIEVE_PYTHON="$vm_py"
  export PENSIEVE_SGLANG_PYTHON="$vm_py"
  export PATH="$(dirname "$vm_py"):$PATH"
  local admin_key
  admin_key="$("$vm_py" -c 'import secrets; print(secrets.token_urlsafe(24))')"
  local verify_db="${TMPDIR:-/tmp}/pensieve-colab-${tag}.db"
  rm -f "$verify_db" "${verify_db}-shm" "${verify_db}-wal"

  export PENSIEVE_DB="$verify_db"
  export PENSIEVE_DECISION_MODEL="$dec_path"
  export PENSIEVE_DECISION_SERVED_NAME="$decision_repo"
  export PENSIEVE_MAIN_MODEL="$main_path"
  export PENSIEVE_MAIN_SERVED_NAME="$main_served"
  export PENSIEVE_SGLANG_ADMIN_API_KEY="$admin_key"
  export SGLANG_TORCH_PROFILER_DIR="$trace_dir"
  export PENSIEVE_OFFLINE=1

  STACK_3AB_PID=""
  cleanup_3ab() {
    if [[ -n "${STACK_3AB_PID:-}" ]] && kill -0 "$STACK_3AB_PID" 2>/dev/null; then
      echo "正在优雅回收 SGLang 双模型栈 (PID=${STACK_3AB_PID}) ..."
      kill -TERM "$STACK_3AB_PID" 2>/dev/null || true
      wait "$STACK_3AB_PID" 2>/dev/null || true
    fi
  }
  trap cleanup_3ab EXIT INT TERM

  "$ROOT_DIR/scripts/start_local_sglang.sh" --profile colab-w7900d-sim >"$out_dir/stack-launch.log" 2>&1 &
  STACK_3AB_PID="$!"

  echo "等待双模型与 Pensieve 服务完成就绪自检（最长 420s）..."
  local waited=0
  while (( waited < 420 )); do
    if ! kill -0 "$STACK_3AB_PID" 2>/dev/null; then
      echo "✗ 启动进程提前退出，最近日志：" >&2
      tail -n 50 "$out_dir/stack-launch.log" >&2 || true
      exit 1
    fi
    if curl -fsS --noproxy '*' --max-time 2 "http://127.0.0.1:8095/api/health" >/dev/null 2>&1; then
      echo "✓ 双模型与 Pensieve 服务已就绪 (${waited}s)"
      break
    fi
    sleep 2
    waited=$((waited + 2))
  done
  if (( waited >= 420 )); then
    echo "✗ 等待服务超时 (>420s)" >&2
    tail -n 50 "$out_dir/stack-launch.log" >&2 || true
    exit 1
  fi

  nvidia-smi >"$out_dir/vram_steady.txt" 2>&1 || true

  echo "--- [1/3] 执行双端口回放压测与 PyTorch Profiler 抓包 (limit=${limit}) ---"
  PENSIEVE_LLM_BASE_URL="http://127.0.0.1:30000/v1" \
  PENSIEVE_LLM_MODEL="$main_served" \
  PENSIEVE_DECISION_BASE_URL="http://127.0.0.1:30001" \
  PENSIEVE_DECISION_MODEL="$decision_repo" \
  PENSIEVE_BENCH_OUT_DIR="$out_dir" \
  SGLANG_TORCH_PROFILER_DIR="$trace_dir" \
    "$ROOT_DIR/scripts/benchmark_sglang_profile.sh" --replay --profile --limit "$limit"

  if compgen -G "$trace_dir/*.trace.json*" >/dev/null; then
    echo "--- [2/3] 解析 Chrome/Perfetto Trace CPU 空泡与 XGrammar 热点 ---"
    PENSIEVE_BENCH_OUT_DIR="$out_dir" \
      "$ROOT_DIR/scripts/benchmark_sglang_profile.sh" --analyze-trace "$trace_dir"
  else
    echo "ℹ 未在 ${trace_dir} 发现 .trace.json(.gz) 文件，请核对 replay_report.json 中的 profiler 字段。"
  fi

  if [[ "$sgl_eval_task" != "none" ]]; then
    echo "--- [3/3] 执行 sgl-eval 量化精度评测 (${sgl_eval_task}, n=${sgl_eval_num}) ---"
    sgl-eval run "$sgl_eval_task" \
      --base-url "http://127.0.0.1:30000/v1" \
      --num-examples "$sgl_eval_num" \
      | tee "$out_dir/sgl_eval_${sgl_eval_task}.log"
  fi

  echo "✓ 专场 3A/3B 实验完成，产物目录：${out_dir} 与 ${trace_dir}"
}

cmd_vm_tune_3c() {
  local local_dir="${PENSIEVE_MODEL_DIR:-/content/models}"
  local decision_repo="${PENSIEVE_DECISION_REPO:-Qwen/Qwen3-0.6B}"
  local cases_path="${PENSIEVE_PERSONAL_CASES:-}"
  local steps="${PENSIEVE_TUNE_STEPS:-60}"
  local tag="${PENSIEVE_RUN_TAG:-3c}"
  local holdout_path="${PENSIEVE_HOLDOUT_CASES:-}"
  local anchor_mix="${PENSIEVE_ANCHOR_MIX_RATIO:-3.0}"
  local dry_run=0

  while (( $# > 0 )); do
    case "$1" in
      --local-dir) local_dir="${2:-}"; shift 2 ;;
      --cases|--personal-cases) cases_path="${2:-}"; shift 2 ;;
      --holdout|--holdout-cases) holdout_path="${2:-}"; shift 2 ;;
      --anchor-mix-ratio) anchor_mix="${2:-}"; shift 2 ;;
      --steps) steps="${2:-}"; shift 2 ;;
      --tag) tag="${2:-}"; shift 2 ;;
      --dry-run) dry_run=1; shift ;;
      *) echo "未知参数：$1" >&2; exit 2 ;;
    esac
  done

  local dec_path="${local_dir}/$(model_slug "$decision_repo")"
  local out_dir="$ROOT_DIR/data/bench-traces/${tag}"
  local report_path="$out_dir/gateway_tuning_report.json"

  if (( dry_run == 1 )); then
    echo "=== [DRY-RUN] 专场 3C：0.6B 认知网关 fp32 LoRA 微调、温度校准烘焙与 :30001 热重载 ==="
    echo "[DRY-RUN] 基线权重：${dec_path}"
    echo "[DRY-RUN] 个人样本：${cases_path:-<未指定，将从 gateway_anchor_cases.jsonl 构造隔离合成冒烟集>}"
    echo "[DRY-RUN] 执行：python3 tools/finetune_decision_gateway.py --backend torch --base-model-path ${dec_path} --steps ${steps} --hot-reload --decision-url http://127.0.0.1:30001 --json-out ${report_path}"
    return 0
  fi

  if [[ ! -f "$dec_path/config.json" ]]; then
    echo "✗ 未找到 0.6B 基线权重：$dec_path（请先运行 vm-stage-models --only-decision）" >&2
    exit 1
  fi

  mkdir -p "$out_dir" "$ROOT_DIR/data/sglang-logs"
  local vm_py
  vm_py="$(resolve_vm_python)"
  export PENSIEVE_PYTHON="$vm_py"
  export PENSIEVE_SGLANG_PYTHON="$vm_py"
  export PATH="$(dirname "$vm_py"):$PATH"
  if [[ -z "$cases_path" ]]; then
    cases_path="${TMPDIR:-/tmp}/pensieve-3c-synthetic-smoke.jsonl"
    echo "ℹ 未传入真实个人样本包，正在生成同构合成冒烟集（仅用于链路与热重载时延验证）：${cases_path}"
    "$vm_py" - "$ROOT_DIR/data/seed/gateway_anchor_cases.jsonl" "$cases_path" <<'PY'
import json, sys
src, dst = sys.argv[1], sys.argv[2]
rows = []
with open(src, "r", encoding="utf-8") as fh:
    for idx, line in enumerate(fh):
        if idx >= 48:
            break
        item = json.loads(line)
        item["case_id"] = f"smoke-{idx:03d}"
        item["group_id"] = f"diary-smoke-{idx // 4:02d}"
        rows.append(json.dumps(item, ensure_ascii=False))
with open(dst, "w", encoding="utf-8") as out:
    out.write("\n".join(rows) + "\n")
PY
  fi

  local admin_key="${PENSIEVE_SGLANG_ADMIN_API_KEY:-}"
  DEC_3C_PID=""
  cleanup_3c() {
    if [[ -n "${DEC_3C_PID:-}" ]] && kill -0 "$DEC_3C_PID" 2>/dev/null; then
      echo "正在停止 :30001 决策网关 (PID=${DEC_3C_PID}) ..."
      kill -TERM "$DEC_3C_PID" 2>/dev/null || true
      wait "$DEC_3C_PID" 2>/dev/null || true
    fi
  }
  trap cleanup_3c EXIT INT TERM

  if ! curl -fsS --noproxy '*' --max-time 2 "http://127.0.0.1:30001/health" >/dev/null 2>&1; then
    admin_key="$("$vm_py" -c 'import secrets; print(secrets.token_urlsafe(24))')"
    export PENSIEVE_SGLANG_ADMIN_API_KEY="$admin_key"
    export SGLANG_ADMIN_API_KEY="$admin_key"
    export PENSIEVE_OFFLINE=1
    export HF_HUB_OFFLINE=1
    export TRANSFORMERS_OFFLINE=1
    local dec_mem="${PENSIEVE_DECISION_MEM_FRACTION:-0.12}"
    local -a dec_launch=(
      "$vm_py" -m sglang.launch_server
      --model-path "$dec_path"
      --served-model-name "$decision_repo"
      --host 127.0.0.1
      --port 30001
      --tp 1
      --context-length 8192
      --mem-fraction-static "$dec_mem"
    )
    local _help
    _help="$("$vm_py" -m sglang.launch_server --help 2>&1 || true)"
    if [[ -z "$_help" || "$_help" == *"--admin-api-key"* ]]; then
      dec_launch+=(--admin-api-key "$admin_key")
    fi
    if [[ "$_help" == *"--disable-prefill-cuda-graph"* ]]; then
      dec_launch+=(--disable-prefill-cuda-graph)
    fi
    if [[ "$_help" == *"--cuda-graph-max-bs-decode"* ]]; then
      dec_launch+=(--cuda-graph-max-bs-decode 8)
    fi
    echo "正在启动 :30001 决策网关 (${decision_repo}, mem=${dec_mem}) ..."
    "${dec_launch[@]}" >"$ROOT_DIR/data/sglang-logs/sglang-decision-3c.log" 2>&1 &
    DEC_3C_PID="$!"
    local waited=0
    local dec_ready=0
    while (( waited < 240 )); do
      if ! kill -0 "$DEC_3C_PID" 2>/dev/null; then
        echo "✗ :30001 进程提前退出：" >&2
        tail -n 40 "$ROOT_DIR/data/sglang-logs/sglang-decision-3c.log" >&2 || true
        exit 1
      fi
      if curl -fsS --noproxy '*' --max-time 2 "http://127.0.0.1:30001/health" >/dev/null 2>&1; then
        echo "✓ :30001 已就绪 (${waited}s)"
        dec_ready=1
        break
      fi
      if (( waited > 0 && waited % 10 == 0 )); then
        echo "  ... 等待 :30001 启动中 (${waited}s)"
      fi
      sleep 1
      waited=$((waited + 1))
    done
    if (( dec_ready == 0 )); then
      echo "✗ 等待 :30001 启动超时 (>240s)：" >&2
      tail -n 40 "$ROOT_DIR/data/sglang-logs/sglang-decision-3c.log" >&2 || true
      exit 1
    fi
  fi

  if [[ -n "$holdout_path" && -f "$holdout_path" ]]; then
    echo "--- [Before] 在留出泛化集上评测基线 :30001/v1/decisions (${holdout_path}) ---"
    "$vm_py" "$ROOT_DIR/tools/build_persona_benchmark.py" \
      --eval-holdout \
      --holdout-out "$holdout_path" \
      --decision-url "http://127.0.0.1:30001" \
      --decision-model "$decision_repo" \
      --out "$out_dir/holdout_before.json"
  fi

  "$vm_py" "$ROOT_DIR/tools/finetune_decision_gateway.py" \
    --backend torch \
    --personal-cases "$cases_path" \
    --anchor-cases "$ROOT_DIR/data/seed/gateway_anchor_cases.jsonl" \
    --base-model-path "$dec_path" \
    --decision-model "$decision_repo" \
    --steps "$steps" \
    --anchor-mix-ratio "$anchor_mix" \
    --hot-reload \
    --decision-url "http://127.0.0.1:30001" \
    --json-out "$report_path"

  if [[ -n "$holdout_path" && -f "$holdout_path" ]]; then
    echo "--- [After] 在留出泛化集上评测热重载后 :30001/v1/decisions (${holdout_path}) ---"
    "$vm_py" "$ROOT_DIR/tools/build_persona_benchmark.py" \
      --eval-holdout \
      --holdout-out "$holdout_path" \
      --decision-url "http://127.0.0.1:30001" \
      --decision-model "$decision_repo" \
      --out "$out_dir/holdout_after.json"

    "$vm_py" - "$out_dir/holdout_before.json" "$out_dir/holdout_after.json" "$out_dir/holdout_diff.json" <<'PY'
import json, sys
from pathlib import Path
before = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
after = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
b_map = {r["item_id"]: r for r in before["items"]}
a_map = {r["item_id"]: r for r in after["items"]}
rows = []
flips = 0
aligned_flips = 0
regressed = 0
for item_id, b in b_map.items():
    a = a_map.get(item_id)
    if not a:
        continue
    flipped = b["predicted"] != a["predicted"]
    if flipped:
        flips += 1
        if a["correct"] and not b["correct"]:
            aligned_flips += 1
        elif b["correct"] and not a["correct"]:
            regressed += 1
    rows.append({
        "item_id": item_id,
        "workflow": b["workflow"],
        "question_id": b["question_id"],
        "gold_answer": b["gold_answer"],
        "before_predicted": b["predicted"],
        "before_gold_prob": b["gold_prob"],
        "after_predicted": a["predicted"],
        "after_gold_prob": a["gold_prob"],
        "prob_delta": round(a["gold_prob"] - b["gold_prob"], 4),
        "flipped": flipped,
        "before_correct": b["correct"],
        "after_correct": a["correct"],
    })
diff = {
    "total_items": before["total_items"],
    "accuracy_before": before["accuracy"],
    "accuracy_after": after["accuracy"],
    "accuracy_gain": round(after["accuracy"] - before["accuracy"], 4),
    "mean_gold_prob_before": before["mean_gold_prob"],
    "mean_gold_prob_after": after["mean_gold_prob"],
    "mean_gold_prob_gain": round(after["mean_gold_prob"] - before["mean_gold_prob"], 4),
    "total_flips": flips,
    "aligned_flips": aligned_flips,
    "regressed_flips": regressed,
    "by_task_before": before["by_task"],
    "by_task_after": after["by_task"],
    "items": rows,
}
Path(sys.argv[3]).write_text(json.dumps(diff, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(json.dumps({k: v for k, v in diff.items() if k != "items"}, ensure_ascii=False, indent=2))
PY
  fi

  echo "✓ 专场 3C 微调与热重载验证完成，报告路径：${report_path}"
}

SUBCMD="${1:-help}"
shift || true
case "$SUBCMD" in
  preflight)       cmd_preflight "$@" ;;
  bundle)          cmd_bundle "$@" ;;
  sync)            cmd_sync "$@" ;;
  exec-stage)      cmd_exec_stage "$@" ;;
  pull)            cmd_pull "$@" ;;
  vm-bootstrap)    cmd_vm_bootstrap "$@" ;;
  vm-stage-models) cmd_vm_stage_models "$@" ;;
  vm-bench-3ab)    cmd_vm_bench_3ab "$@" ;;
  vm-tune-3c)      cmd_vm_tune_3c "$@" ;;
  -h|--help|help)  usage ;;
  *)
    echo "未知子命令：$SUBCMD" >&2
    usage >&2
    exit 2
    ;;
esac
