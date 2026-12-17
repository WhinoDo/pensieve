# Build on SGLang 2027 黑客松开源基线与离线评测指南

本文档用于明确 **Pensieve** 在参与「Build on SGLang」黑客松时的**赛前既有开源基线声明**、**AMD Radeon PRO W7900D (48GB) 离线一键评测流程**，以及**赛期 5 天新增功能与 Commit 对照记录表**（赛前演练与分级测试排期详见 [开发与分级测试推进计划](DEVELOPMENT_PLAN.md)）。

---

## 1. 赛前已有开源基线声明（Anchored to `v0.1.0`）

为严格区分赛前已有的开源底座与赛期内的新增开发成果，Pensieve 首个正式开源版本已于赛前公开发布并锚定至 Git Tag **`v0.1.0`**：

- **开源仓库**：`https://github.com/WhinoDo/pensieve`
- **基线版本标签**：`v0.1.0`（Release Tag：`https://github.com/WhinoDo/pensieve/releases/tag/v0.1.0`）
- **开源协议**：Apache-2.0（详见根目录 [LICENSE](../../LICENSE)）

### `v0.1.0` 赛前基线已包含能力清单

| 模块 | 路径 | `v0.1.0` 已具备的基线能力 |
| --- | --- | --- |
| **实时思考图谱与节点发散引擎** | `server/thinking_graph.py`、`server/plugins/thinking.py`、`frontend/src/features/thinking/` | IBIS 5 类语义卡片 + `source` 文献源节点、`POST /api/thinking/stream` 流式 NDJSON Graph Ops、任意节点发散 `/diverge`、采纳 `/nodes/adopt`、汇编 `/synthesize`、`@xyflow/react` + `d3-hierarchy` + `Motion v12` 画布与拖拽坐标锁定 |
| **SGLang 双模型协同协议** | `server/thinking_graph.py`、`scripts/start_local_sglang.sh`、`scripts/hackathon_start.sh` | `:30001` `Qwen/Qwen3-0.6B` `/v1/decisions` 零输出 Token 门控、`:30000` 主生成模型动态 `reasoning_effort`（`off/low/high/xhigh`）路由、Checkpoint 前缀树对齐 `RadixAttention` 缓存 |
| **Checkpoint 分支与回退** | `server/migrations.py`（18–21）、`server/backup.py`（v13） | `thought_checkpoints` 持久化分支树、时间轴悬停预览、无损回退与旧分支折叠归档 |
| **旁路离线 RAG 与文献深挖** | `server/memory/sidecar_rag.py`、`server/memory/reference_store.py`、`tools/download_embedding_model.py` | 零显存 SQLite 词法 + 可选 CPU INT8 ONNX `bge-small-zh-v1.5` 检索、节点挂载 PDF/DOCX/XLSX/CSV/MD/TXT 文献与划词派生源节点 |
| **可溯源个人判断数据集与桌面端** | `server/`、`agent-runtime/`、`frontend/`、`clients/desktop/`、`tools/` | Unicode code point 证据强校验、Pi Agent 候选提取、本人核对与独立训练授权、AgentJev 路由数据导出、Electron 跨平台桌面客户端 |

> 凡是在 `v0.1.0` Tag 之后、赛期 `2027-01-11` 至 `2027-01-15` 之间提交的新特性与优化，均通过独立 Commit 增量记录于下方第 3 节对照表，便于评委通过 `git diff v0.1.0..HEAD` 透明审阅。

---

## 2. W7900D (48GB) 离线一键评测指南

### 2.1 一键启动命令（兼容赛事评测入口）

仓库提供产品级入口 `scripts/start_local_sglang.sh`，同时保留 `scripts/hackathon_start.sh` 作为赛事零摩擦兼容入口（内部直接 `exec` 转发至 `start_local_sglang.sh`）：

```bash
# 1) 干跑自检：确认自动识别 ROCm W7900D 48GB 架构与完整启动参数（不拉起进程）
./scripts/hackathon_start.sh --dry-run

# 2) 正式离线一键启动（自动拉起 :30001 决策网关 + :30000 主生成引擎 + :8095 Pensieve）
#    默认开启 PENSIEVE_OFFLINE=1（HF_HUB_OFFLINE=1 / TRANSFORMERS_OFFLINE=1 / 禁用上报）
./scripts/hackathon_start.sh
```

常用环境变量覆盖（本地离线权重路径）：

```bash
export PENSIEVE_MAIN_MODEL="/models/Qwen4-35B-A3B-INT4"
export PENSIEVE_MAIN_SERVED_NAME="Qwen4-35B-A3B"
export PENSIEVE_DECISION_MODEL="/models/Qwen3-0.6B"
export PENSIEVE_DECISION_SERVED_NAME="Qwen/Qwen3-0.6B"
export PENSIEVE_EMBEDDING_MODEL_PATH="/models/bge-small-zh-v1.5-onnx"   # 可选，0 显存 CPU ONNX
export PENSIEVE_BIND_HOST="0.0.0.0"                                     # 如需局域网访问

./scripts/hackathon_start.sh
```

### 2.2 W7900D (48GB) 自动调优参数说明

脚本检测到 ROCm 环境（`rocm-smi` / `rocminfo` / `/dev/kfd`）时自动应用以下参数：

| 组件 | 端口 | 自动配置要点 |
| --- | --- | --- |
| **决策门控模型** | `:30001` | `Qwen/Qwen3-0.6B`，`--tp 1 --context-length 8192 --mem-fraction-static 0.08`；严禁附加 `--enable-mis` / `--dllm-algorithm` / 自定义 chat template，启动后自动执行 `/v1/decisions` 零输出自检 |
| **主生成模型** | `:30000` | `Qwen4-35B-A3B`，采用 `--speculative-algorithm EAGLE --speculative-num-steps 3 --speculative-eagle-topk 1 --speculative-num-draft-tokens 4 --mem-fraction-static 0.74 --max-running-requests 8`；自动规避 `flashinfer` 与 `--qsa-indexer-dtype`；Host 可用内存 `< 36GB` 时自动附加 `--ple-offload-backend file` |
| **旁路向量检索** | CPU 进程内 | 自动探测 `data/models/bge-small-zh-v1.5-onnx` 或 `PENSIEVE_EMBEDDING_MODEL_PATH`（0 显存）；缺权重时自动退化词法检索，零报错 |
| **Pensieve 服务** | `:8095` | 自动注入上述双端口地址并等待 `/api/health` 就绪，浏览器打开 `http://127.0.0.1:8095/write`（默认演示密码 `pensieve-demo`，可用 `PENSIEVE_AUTH_PASSWORD` 覆盖） |

### 2.3 其他算力档位与无卡复核

```bash
# 12GB 消费级 NVIDIA 显卡轻量档（如 RTX 4070 Super：Qwen3-0.6B + Qwen3-4B-FP8）
./scripts/hackathon_start.sh --profile local-12g

# 无 GPU 快速功能与动效验收（内置 MockThinkingEngine）
./scripts/hackathon_start.sh --mock
```

### 2.4 预置离线向量模型（可选）

若评测机有联网预准备窗口，可提前拉取 CPU INT8 ONNX 中文检索模型：

```bash
.venv/bin/python tools/download_embedding_model.py
```

---

## 3. 赛期 5 天（2027.01.11 – 01.15）新增特性与 Commit 对照表

> 以下表格预留给黑客松正式赛期逐日填写；评审阶段可直接运行 `git log v0.1.0..HEAD --oneline` 核对全部增量提交。

| 日期 | Commit SHA | 涉及模块 | 新增特性 / SGLang 深度优化摘要 | 验证方式与实测指标 |
| --- | --- | --- | --- | --- |
| 2027-01-11 (Day 1) | _TBD_ | _TBD_ | _赛期填写_ | _TBD_ |
| 2027-01-12 (Day 2) | _TBD_ | _TBD_ | _赛期填写_ | _TBD_ |
| 2027-01-13 (Day 3) | _TBD_ | _TBD_ | _赛期填写_ | _TBD_ |
| 2027-01-14 (Day 4) | _TBD_ | _TBD_ | _赛期填写_ | _TBD_ |
| 2027-01-15 (Day 5) | _TBD_ | _TBD_ | _赛期填写_ | _TBD_ |
