# Pensieve

**本地优先的实时思考图谱与可溯源个人判断数据集工作台。**

Pensieve 将日常自由写作、实时语义推演图谱、可回退的思考检查点（Checkpoint）与本人确认的个人判断数据集融为一体。全部记录默认保存在本地 SQLite，结合本地 SGLang 双模型推理与零显存 CPU 检索，既能在写作停笔瞬间丝滑长出思考结构，也能把经本人核对的思考结论沉淀为可审计、可用于小模型路由微调的高质量个人数据集。

[![License](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
[![Release](https://img.shields.io/badge/Release-v0.2.6-brightgreen.svg)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](pyproject.toml)
[![Node](https://img.shields.io/badge/Node-22.19%2B-339933.svg)](package.json)

---

## 核心特性

- **自由写作与节点发散实时思考图谱**：采用统一 IBIS 语义卡片流（`issue` / `fact` / `option` / `pro` / `con` / `ghost_question` / `source`），基于 `@xyflow/react` + `d3-hierarchy` 阻尼插值 + `Motion v12` 渲染；支持拖拽锚定坐标、子树折叠、跨分支引用边，以及选中任意节点触发「深挖细化 / 找反例边界 / 拆行动步骤 / 广域探索」局部发散。
- **单主干三态自动分流（离线 SGLang / 混合 / 纯云端开箱即用）**：旗舰模式运行本地 SGLang 双模型（`:30001` 20ms 零输出门控 + `:30000` 主生成流 + `RadixAttention` 前缀复用）；日常可用「本地实时 + 按需云端深推」混合态；无独显设备填入单个 OpenAI / DeepSeek / Gemini / 智谱兼容 API Key 即可开箱体验（自动剥离 SGLang 专属字段、记忆 `json_schema` 能力、0ms 短路 `:30001` 并切换 `1.2s` 省流防抖）。
- **原文 Unicode 切片证据强校验**：从正文提取的图谱节点、事实偏好候选与判断案例均严格校验 Unicode code point 半开区间切片（`raw.slice(start, end) === quote`），正文为唯一事实源，不暗中篡改用户输入。
- **Checkpoint 分支回退与前缀缓存加速**：每次思考里程碑落库至 `thought_checkpoints`，支持时间轴悬停差异预览与一键无损回退分叉（旧分支平滑折叠归档）；Prompt 严格按父子 Checkpoint 路径顺序追加，精准命中 SGLang `RadixAttention` 前缀树缓存。
- **零显存旁路本地知识检索与文献深挖**：在主思考流之外异步运行本地混合检索（SQLite 词法 + 可选 CPU INT8 ONNX `bge-small-zh-v1.5`，0 显存占用），静默呈现 `📎` 历史参考角标；支持为任意节点挂载本地 PDF / DOCX / XLSX / CSV / MD / TXT 文献并划词派生可溯源 `source` 节点。
- **可溯源个人判断数据集与 `0.6B` 认知网关微调闭环**：写作期间伴随采集画布操作与 IBIS 软倾向信号（`thinking_routing_cases`），写完后经受限 Pi Agent 提取事实与判断候选，经本人核对与独立训练授权后按确定性防泄漏分区合流导出 AgentJev 训练包，并支持内置零 `peft` 依赖 PyTorch LoRA 微调 `Qwen3-0.6B` 与 `:30001` 热重载。
- **本地优先 Electron 桌面端**：内置 React 前端、FastAPI + SQLite 后端与 Node Pi 运行时，支持 macOS / Windows 独立安装与离线写作；模型设置内置三模式一键预设，凭据经系统 `safeStorage` 加密存储，同时支持按需切换连接自托管服务器。

---

## 架构概览

```mermaid
flowchart LR
  subgraph Client["前端与桌面端 (Electron Desktop / Web)"]
    UI["React 19 + TypeScript<br/>自由写作 · 思考图谱 (@xyflow/react + Motion) · 资料收件箱 · 核对导出"]
  end

  subgraph Core["本地服务底座 (FastAPI + SQLite :8095)"]
    API["server/main.py + PensieveModule 插件<br/>thinking / routing_dataset / writing / diary / review / inbox / export / sync"]
    DB[("本地 SQLite<br/>schema v24 · backup v16")]
    RAG["旁路离线检索 (0 显存)<br/>SQLite FTS/词法 + CPU ONNX bge-small-zh"]
    PI["Pi Agent 运行时<br/>agent-runtime (无外部工具执行权限)"]
    API --> DB
    API --> RAG
    API --> PI
  end

  subgraph Inference["本地 SGLang 双模型协同 (可选外部 API)"]
    GATE["决策门控引擎 (:30001)<br/>Qwen3-0.6B · POST /v1/decisions<br/>0 Output Token (<30ms)"]
    MAIN["主生成引擎 (:30000)<br/>Qwen4-35B-A3B / Qwen3-4B-FP8<br/>动态 reasoning_effort · RadixAttention · 流式 NDJSON"]
    DEEP["可选 Tier-2 外部 OpenAI 兼容 API<br/>仅用户显式点击「广域深推」时触发"]
  end

  UI <-->|"HTTP / SSE (text/event-stream)"| API
  API -->|"更新过滤 / 复杂度打分 / RAG 筛选"| GATE
  API -->|"流式增量图谱 Ops & 节点发散"| MAIN
  API -.->|"显式点选 · 断网平滑回退本地"| DEEP
```

---

## 快速开始

环境要求：**Python 3.12+**、**Node.js 22.19+**。

### 通用初始化

```bash
git clone https://github.com/WhinoDo/pensieve.git
cd pensieve

python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt

npm ci --prefix agent-runtime --ignore-scripts
npm ci --prefix frontend
npm run build --prefix frontend
```

### 三种运行形态自动分流对照

Pensieve 会根据 `PENSIEVE_LLM_BASE_URL`、`:30001` 决策端点配置与 `PENSIEVE_OFFLINE` 自动选择运行态，无需切换分支或修改代码：

| 运行形态 | 适用设备与场景 | 门控与微调飞轮 | 停笔防抖与协议适配 |
| :--- | :--- | :--- | :--- |
| **`local_sglang`（旗舰推荐 / 离线默认）** | AMD W7900D 48GB / NVIDIA 12GB+ 显卡，断网隐私写作与黑客松离线评测 | `:30001` `/v1/decisions` 20ms 真概率门控 + `0.6B` 微调热重载 | `420ms / 1200ms` 极速出卡；保留 `XGrammar` 与 Qwen4/Qwen3 专属思考档位 |
| **`hybrid`（日常主力推荐）** | 有本地显卡，希望日常 200ms 零账单写作 + 疑难节点按需调旗舰云模型 | 日常打字走本地 `:30001` 真门控并沉淀个人路由数据集 | 日常流 `420ms / 1200ms` 走本地；点选「广域深推」按需调 `PENSIEVE_DEEP_LLM_*` |
| **`cloud_api`（无卡 30 秒开箱即用）** | 无独立显卡的 Mac / 轻薄本，仅填一个 OpenAI / DeepSeek / Gemini / 智谱 API Key | 0ms 短路跳过 `:30001`，直走本地启发式（仍保留本人 `gold` 软标签） | 自动放宽至 `1200ms / 2000ms` + 最小 4 字增量门槛；自动清洗 `top_k` 并记忆 `json_schema` 能力 |

### 模式 A：无 GPU 快速体验（`--mock` 演示 或 纯云端 OpenAI 兼容 API）

**1) 零显卡内置演示模式（推荐首次体验思考图谱与 Checkpoint 分支）：**

```bash
./scripts/start_local_sglang.sh --mock
# 打开 http://127.0.0.1:8095/write（默认演示密码 pensieve-demo）
```

**2) 纯云端 OpenAI 兼容 API 开箱即用（Mac / 轻薄本推荐）：**

```bash
cp .env.example .env
# 编辑 .env：
#   1. 设置 PENSIEVE_AUTH_PASSWORD 与公网 PENSIEVE_LLM_BASE_URL / MODEL / API_KEY
#   2. 注释掉 PENSIEVE_DECISION_BASE_URL，并设置 PENSIEVE_OFFLINE=0
# 系统会自动识别为 cloud_api 模式：剥离非标参数、缓存 json_schema 支持度、跳过 :30001 并切换 1.2s 省流防抖
set -a && source .env && set +a
.venv/bin/python -m server.main
# 打开 http://127.0.0.1:8095/write
```

### 模式 B：本地 SGLang 双模型离线一键启动（及可选混合深推）

支持 AMD ROCm（如 W7900D 48GB）、NVIDIA CUDA 与 12GB 消费级显卡轻量档位，默认启用离线模式（`PENSIEVE_OFFLINE=1`）：

```bash
# 查看当前机器自动探测结果与实际启动命令（不拉起进程）
./scripts/start_local_sglang.sh --dry-run

# 自动探测硬件并一键启动 :30001（决策网关）+ :30000（主生成模型）+ :8095（Pensieve）
./scripts/start_local_sglang.sh

# 12GB 显存轻量档（Qwen/Qwen3-0.6B + Qwen/Qwen3-4B-FP8）
./scripts/start_local_sglang.sh --profile local-12g

# 可选：预先下载零显存 CPU INT8 ONNX 中文向量模型，增强旁路历史检索与文献语义召回
.venv/bin/python tools/download_embedding_model.py
```

> 若希望开启 **本地实时 + 云端按需深推（`hybrid`）**，在非离线环境（`PENSIEVE_OFFLINE=0`）额外配置 `PENSIEVE_DEEP_LLM_BASE_URL / MODEL / API_KEY` 即可；断网或 `PENSIEVE_OFFLINE=1` 时自动平滑回退本地主模型，零报错。环境变量完整说明见 [.env.example](.env.example)；Windows WSL2 + RTX 4070 Super (12GB) 一键部署参考 [scripts/setup_wsl_4070s.sh](scripts/setup_wsl_4070s.sh)。

### 模式 C：Electron 本地优先桌面客户端（内置三模式一键预设）

桌面端「模型设置」顶部内置 **本地 SGLang 双模型 / 本地实时 + 云端深推 / 纯云端 API 开箱即用** 三个快捷预设按钮，API 密钥经系统 `safeStorage` 加密存储，重启即自动切换运行态与停笔防抖策略：

```bash
pip install -r clients/desktop/requirements-build.txt
npm ci --prefix clients/desktop

# 开发模式启动桌面客户端（默认使用本机 SQLite，无需额外起服务）
npm start --prefix clients/desktop

# 打包当前系统安装包（产物输出至 clients/desktop/release/）
npm run dist:mac --prefix clients/desktop   # macOS DMG + ZIP
npm run dist:win --prefix clients/desktop   # Windows NSIS EXE
```

---

## 目录结构

```text
pensieve/
├── server/               # FastAPI + SQLite 本地服务底座、思考图谱引擎、旁路 RAG、备份迁移与插件体系
├── frontend/             # Vite + TypeScript (严格零 any) + React 19 前端与 Playwright E2E
├── clients/desktop/      # Electron 跨平台本地优先桌面端（Windows / macOS）
├── agent-runtime/        # 受限 Pi Agent 推理运行时（无外部工具执行权限）
├── js/                   # 共用 schema v2 校验内核（js/core.js）与轻量信号内核（js/pensieve/）
├── scripts/              # 本地 SGLang 双模型启动器（start_local_sglang.sh / hackathon_start.sh）
├── tools/                # 桌面构建、ONNX 向量模型下载、数据集导出与数据库迁移/压缩工具
├── seed/                 # 公开合成演示题与生活决策示例（不含个人隐私）
├── docs/                 # 前端/服务端架构、思考图谱设计、API 契约与黑客松基线说明
├── deploy/               # 通用自托管 systemd + Nginx 参考配置
└── tests/                # Python 后端、迁移备份、同步契约、思考图谱与 Node 内核全套测试
```

---

## 开发与测试

```bash
# Python 后端全量测试（全部基于临时 SQLite，不触碰本地数据）
.venv/bin/python -m pytest -q

# Node 共享内核与信号框架单测
node tests/test-core.mjs
node tests/test-framework.mjs

# Agent 运行时与桌面端单测
npm test --prefix agent-runtime
npm test --prefix clients/desktop

# 前端严格类型、零显式 any 守门与生产构建
npm run check --prefix frontend
npm run build --prefix frontend

# 浏览器端到端测试（自动拉起临时后端与本地模拟模型）
npm run e2e --prefix frontend
```

---

## 文档导航

- [前端架构与类型生成指南](docs/frontend.md)
- [服务端插件微框架指南](docs/server-framework.md)
- [桌面客户端运行与打包指南](docs/clients.md)
- [实时辅助思考图谱设计 Spec](docs/architecture/realtime-thinking-graph.md)
- [自由节点发散与文献源深挖 Spec](docs/architecture/node-divergent-thinking-graph.md)
- [个人路由数据集与 0.6B 认知网关微调闭环 Spec](docs/architecture/personal-routing-dataset-loop.md)
- [通用自托管部署参考](deploy/README.md)
- [贡献指南与分支维护规范](CONTRIBUTING.md) · [安全策略](SECURITY.md) · [变更日志](CHANGELOG.md)
- [Build on SGLang 2027 黑客松基线与 W7900D 离线评测指南](docs/hackathon/BUILD_ON_SGLANG_2027.md) · [三支线并行开发与 GitHub 维护计划](docs/hackathon/DEVELOPMENT_PLAN.md)

---

## 开源协议

本项目基于 **Apache License 2.0** 开源，详见 [LICENSE](LICENSE)。
