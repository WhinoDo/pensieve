# Build on SGLang 2027 黑客松开源基线与离线评测指南

本文档用于明确 **Pensieve** 在参与「Build on SGLang」黑客松时的**赛前既有开源基线声明**、**AMD Radeon PRO W7900D (48GB) 离线一键评测流程**，以及**正式赛期 7 天（`2027-01-11` – `2027-01-17`）新增功能与 Commit 对照记录表**（赛前演练排期详见 [开发与分级测试推进计划](DEVELOPMENT_PLAN.md)，赛场单变量消融执行卡详见 [赛期实验假设清单](EXPERIMENT_HYPOTHESES.md)）。

---

## 1. 赛前已有开源基线声明（Anchored to `v0.1.0` & Pre-Hackathon Freeze Tag）

### 1.1 首个公开发行历史基线锚点（`v0.1.0`）

为严格区分赛前已有的开源底座与赛期内的新增开发成果，Pensieve 首个正式开源版本已于赛前公开发布并锚定至 Git Tag **`v0.1.0`**：

- **开源仓库**：`https://github.com/WhinoDo/pensieve`
- **首个开源基线标签**：`v0.1.0`（Release Tag：`https://github.com/WhinoDo/pensieve/releases/tag/v0.1.0`）
- **开源协议**：Apache-2.0（详见根目录 [LICENSE](../../LICENSE)）

#### `v0.1.0` 赛前基线已包含能力清单

| 模块 | 路径 | `v0.1.0` 已具备的基线能力 |
| --- | --- | --- |
| **实时思考图谱与节点发散引擎** | `server/thinking_graph.py`、`server/plugins/thinking.py`、`frontend/src/features/thinking/` | IBIS 5 类语义卡片 + `source` 文献源节点、`POST /api/thinking/stream` 流式 NDJSON Graph Ops、任意节点发散 `/diverge`、采纳 `/nodes/adopt`、汇编 `/synthesize`、`@xyflow/react` + `d3-hierarchy` + `Motion v12` 画布与拖拽坐标锁定 |
| **SGLang 双模型协同协议** | `server/thinking_graph.py`、`scripts/start_local_sglang.sh`、`scripts/hackathon_start.sh` | `:30001` `Qwen/Qwen3-0.6B` `/v1/decisions` 零输出 Token 门控、`:30000` 主生成模型动态 `reasoning_effort`（`off/low/high/xhigh`）路由、Checkpoint 前缀树对齐 `RadixAttention` 缓存 |
| **Checkpoint 分支与回退** | `server/migrations.py`（18–21）、`server/backup.py`（v13） | `thought_checkpoints` 持久化分支树、时间轴悬停预览、无损回退与旧分支折叠归档 |
| **旁路离线 RAG 与文献深挖** | `server/memory/sidecar_rag.py`、`server/memory/reference_store.py`、`tools/download_embedding_model.py` | 零显存 SQLite 词法 + 可选 CPU INT8 ONNX `bge-small-zh-v1.5` 检索、节点挂载 PDF/DOCX/XLSX/CSV/MD/TXT 文献与划词派生源节点 |
| **可溯源个人判断数据集与桌面端** | `server/`、`agent-runtime/`、`frontend/`、`clients/desktop/`、`tools/` | Unicode code point 证据强校验、Pi Agent 候选提取、本人核对与独立训练授权、AgentJev 路由数据导出、Electron 跨平台桌面客户端 |

### 1.2 赛前公开封版基线 Tag 声明（`2027-01-09` 锁定）

在 `v0.1.0` 首个公开发行版之后、正式开赛（`2027-01-11`）之前，仓库在公开 `main` 主干上持续完成了桌面应用架构加固、个人路由软标签伴随采样底座、二期 **56 条零隐私思考图谱压测回放集**（`seed/thinking_benchmark_replay.jsonl`）、**四层观测与自动化消融门禁工具**（`tools/benchmark_thinking_sglang.py compare`）、**ROCm RDNA 3 环境变量开关预留**以及 **[赛期实验假设清单](EXPERIMENT_HYPOTHESES.md)**。

为确保赛前准备与赛期 7 天真机冲刺成果边界 100% 透明可审计：

- **赛前公开封版基线 Tag（`<pre-hackathon-tag>`）**：将于 **`2027-01-09`** 在 `main` 分支完成全量 L1–L4 门禁与脱敏审计后正式打标锁定并发布公开 GitHub Release（基于当前已发布 `v0.2.9` 顺延封版，如 **`v0.2.10`**；锁死后绝不移动或覆盖）。
- **双维度透明代码审阅**：
  - 审阅自首个公开版本以来的完整项目演进：`git diff v0.1.0..HEAD`（或 `git log v0.1.0..HEAD --oneline`）；
  - 精确核验 **`2027-01-11` – `2027-01-17` 正式赛期 7 天**内的全部 SGLang 专项优化与 W7900D 真机消融增量提交：`git diff <pre-hackathon-tag>..HEAD`（例如 `git diff v0.2.10..HEAD`）。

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

此外，`scripts/start_local_sglang.sh` 在 `rocm` 分支预留了 4 个默认零退化的 RDNA 3（`gfx1100`）单变量消融开关（`PENSIEVE_ROCM_DISABLE_AITER`、`PENSIEVE_ROCM_DISABLE_FUSED_MLA`、`PENSIEVE_ATTENTION_BACKEND`、`PENSIEVE_DISABLE_CUDA_GRAPH`），配合 `scripts/benchmark_sglang_profile.sh --compare` 可一键复现 [EXPERIMENT_HYPOTHESES.md](EXPERIMENT_HYPOTHESES.md) 中的 `H0–H4` 实验。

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

## 3. 正式赛期 7 天（2027.01.11 – 01.17）新增特性与 Commit 对照表

> 以下表格预留给黑客松正式赛期（`2027-01-11` Day 1 至 `2027-01-17` Day 7）逐日填写；评审阶段可直接运行 `git log <pre-hackathon-tag>..HEAD --oneline`（或 `git log v0.1.0..HEAD --oneline`）核对全部增量提交与消融指标。

| 日期 | Commit SHA | 涉及模块 | 新增特性 / SGLang 深度优化摘要 | 验证方式与实测指标 |
| --- | --- | --- | --- | --- |
| 2027-01-11 (Day 1) | _TBD_ | _TBD_ | _赛期填写（W7900D 首航、H0 RDNA 3 边界核验与 Baseline 锁定）_ | _TBD_ |
| 2027-01-12 (Day 2) | _TBD_ | _TBD_ | _赛期填写（H1 XGrammar Schema 瘦身与 H2 RadixAttention 前缀消融）_ | _TBD_ |
| 2027-01-13 (Day 3) | _TBD_ | _TBD_ | _赛期填写（H3 EAGLE 投机步数、1/4/8 并发吞吐与 RDNA 3 调度去空泡）_ | _TBD_ |
| 2027-01-14 (Day 4) | _TBD_ | _TBD_ | _赛期填写（H4 48GB 余量 0.6B 后台微调与 <2s 零停机热重载闭环）_ | _TBD_ |
| 2027-01-15 (Day 5) | _TBD_ | _TBD_ | _赛期填写（全链路消融总表收口与进化舱端到端联调）_ | _TBD_ |
| 2027-01-16 (Day 6) | _TBD_ | _TBD_ | _赛期填写（纯净断网环境一键冷启动终验与 90s 实测演示录制）_ | _TBD_ |
| 2027-01-17 (Day 7) | _TBD_ | _TBD_ | _赛期填写（最终文档 SHA 对账、作品打包提交与评审复核缓冲）_ | _TBD_ |
