#!/usr/bin/env bash
# Pensieve × SGLang 黑客松离线评测兼容入口（直接委托给 scripts/start_local_sglang.sh）
set -euo pipefail
exec "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/start_local_sglang.sh" "$@"
