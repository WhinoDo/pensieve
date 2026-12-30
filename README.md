# Pensieve

**简体中文** | [English](README_EN.md)

**边写边生长的本地优先思考图谱工作台。**

在桌面端自由落笔，或在 Claude Code / Codex / Antigravity 右侧栏推演方案，停笔瞬间自动长出带原文 Unicode 切片证据强校验的 IBIS **语义卡片**、符号代数恒等验算的**公式卡片**与可无损分叉回退的**检查点**。全部记录默认保存在本地 SQLite，结合本地 SGLang 双模型协同（`:30001` 毫秒级零输出门控 + `:30000` `RadixAttention` 前缀复用）或单云端 API Key 开箱即用，还能将经本人确认的日常权衡伴随沉淀为训练专属 `0.6B` 认知网关的可溯源个人判断数据集。

[![License](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
[![Release](https://img.shields.io/badge/Release-v0.2.14-brightgreen.svg)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](pyproject.toml)
[![Node](https://img.shields.io/badge/Node-22.19%2B-339933.svg)](package.json)

### 75 秒实拍宣传片（有声 · 1080p）

https://github.com/user-attachments/assets/0e9d989b-a13c-417c-883d-d22fe33320f4

| 时间 | 章节 | 亮点演示 |
| :--- | :--- | :--- |
| `00:17` | **边写边成图** | 左侧自由落笔，停笔瞬间右侧实时流式长出 IBIS 语义卡片与结构脉络 |
| `00:28` | **卡片回溯原句** | 点击卡片即精准高亮原文 Unicode 切片，正文始终为唯一事实源 |
| `00:35` | **切换图谱布局** | 纵向/横向多视角布局、语义缩放与 120fps 零高斯模糊光幕画布 |
| `00:41` | **操作轮盘发散** | 选中卡片召唤操作轮盘，局部深挖细化、找反例边界或拆解行动步骤 |
| `00:46` | **跨画板与资料库** | 跨画板知识图谱星图（Knowledge Atlas）、资料收件箱文献精读与零显存旁路召回 |
| `01:03` | **浅色预览与导出** | 深浅主题与双色 Radix Tree 图标实时切换，一键导出出版级 `.svg` / `.png` / `.xmind` / `.canvas` / `.mmd` |

### 30 秒选择你的起步方式

| 入口 | 适用场景 | 极速体验路径 |
| :--- | :--- | :--- |
| **1. 本地优先桌面客户端** | 日常深度写作、文献划词溯源与离线思考 | 启动即直入本机数据；空画布支持**一键载入交互式示例推演画板**（免配模型即可体验双检查点标尺回退与公式恒等），或 30 秒选定 15 家本地/云端模型预设（见[模式 C](#模式-celectron-本地优先桌面客户端内置三模式一键预设)） |
| **2. AI 编程 IDE 右侧栏画板（MCP App）** | 在 Claude Code / Codex / Antigravity 中梳理复杂排障与架构权衡 | **无需本地显卡与额外 API Key**，宿主自带大模型直接将推演结构实时推送为右侧栏 IBIS **思考画板**，后续打开桌面端自动静默回流主库（见[模式 D](#模式-d接入-claude-code--codex--antigravity-右侧栏思考画板)与 [Agent 接入指南](docs/agent-integration.md)） |
| **3. 本地 SGLang 双模型 / 无卡 `--mock`** | 48GB W7900D / 12GB 独显离线极速流，或零配置浏览器尝鲜 | `./scripts/start_local_sglang.sh` 一键拉起双模型，或 `./scripts/start_local_sglang.sh --mock` 零显卡体验完整动效（见[模式 A / B](#模式-a无-gpu-快速体验--mock-演示-或-纯云端-openai-兼容-api)） |

---

## 核心特性

- **自由写作与节点发散实时思考图谱**：采用统一 IBIS 语义卡片流（`issue` / `conclusion` / `formula` / `fact` / `action` / `option` / `pro` / `con` / `ghost_question` / `source`），基于 `@xyflow/react` + `d3-hierarchy` 阻尼插值 + `Motion v12` 与零高斯模糊 120fps 光幕背景渲染；支持拖拽锚定坐标、子树折叠、跨分支引用边、LaTeX 公式符号恒等验算，以及选中任意节点召唤操作轮盘触发「深挖细化 / 找反例边界 / 拆行动步骤 / 广域探索」局部发散。
- **IDE 右侧栏 MCP App、伴随并行长卡与出版级导出**：原生支持 MCP Apps 标准（SEP-1865）与 Antigravity 生命周期 Hook 伴随后台 Worker（支持 `smart` / `always` / `off` 模式切换与大纲折叠），在 Claude Code / Codex / Antigravity 中一边对话一边自动生长结构化**思考画板**；支持出版级动态分舱矢量 `.svg`、高清 `.png`、研究档案 `.dossier.md`、`.xmind`、Obsidian `.canvas`、`.opml` 与 `.mmd` 导入导出，并在桌面端启动时幂等回流本地主库。
- **单主干三态自动分流（离线 SGLang / 混合 / 纯云端开箱即用）**：旗舰模式运行本地 SGLang 双模型（`:30001` 20ms 零输出门控 + `:30000` 主生成流 + `RadixAttention` 前缀复用）；日常可用「本地实时 + 按需云端深推」混合态；无独显设备填入单个 OpenAI / DeepSeek / Gemini / 智谱兼容 API Key 即可开箱体验（自动剥离 SGLang 专属字段、记忆 `json_schema` 能力、0ms 短路 `:30001` 并切换 `1.2s` 省流防抖）。
- **原文 Unicode 切片证据强校验**：从正文提取的图谱节点、事实偏好候选与判断案例均严格校验 Unicode code point 半开区间切片（`raw.slice(start, end) === quote`），正文为唯一事实源，不暗中篡改用户输入。
- **Checkpoint 分支回退与前缀缓存加速**：每次思考里程碑落库至 `thought_checkpoints`，支持时间轴悬停差异预览与一键无损回退分叉（旧分支平滑折叠归档）；Prompt 严格按父子 Checkpoint 路径顺序追加，精准命中 SGLang `RadixAttention` 前缀树缓存。
- **跨画板知识图谱（Knowledge Atlas）与零显存旁路文献深挖**：在主思考流之外异步运行本地混合检索（SQLite 词法 + 可选 CPU INT8 ONNX `bge-small-zh-v1.5`，0 显存占用），静默呈现 `📎` 历史参考角标；支持为任意节点挂载本地 PDF / DOCX / XLSX / CSV / MD / TXT 文献并划词派生可溯源 `source` 节点，同时提供支持缩放自适应标签与孤立点筛选的跨画板知识星图。
- **可溯源个人判断数据集与 `0.6B` 认知网关微调闭环**：写作期间伴随采集画布操作与 IBIS 软倾向信号（`thinking_routing_cases`），写完后经受限 Pi Agent 提取事实与判断候选，经本人核对与独立训练授权后按确定性防泄漏分区合流导出 AgentJev 训练包，并支持内置零 `peft` 依赖 PyTorch LoRA 微调 `Qwen3-0.6B` 与 `:30001` 热重载。
- **本地优先 Electron 桌面端与双色 Radix Tree 图标**：内置 React 前端、FastAPI + SQLite 后端与 Node Pi 运行时，支持 macOS / Windows 独立安装与离线写作；模型设置内置三模式一键预设，凭据经系统 `safeStorage` 加密存储，支持应用内深浅/跟随主题实时切换 **Pensieve Radix Tree** 图标与 Ed25519 签名热更新。

---

## 架构概览

```mermaid
flowchart LR
  subgraph Client["前端与桌面端 (Electron Desktop / Web)"]
    UI["React 19 + TypeScript<br/>自由写作 · 思考图谱 (@xyflow/react + Motion) · 资料收件箱 · 核对导出"]
  end

  subgraph Core["本地服务底座 (FastAPI + SQLite :8095)"]
    API["server/main.py + PensieveModule 插件<br/>thinking / routing_dataset / writing / diary / review / inbox / export / sync"]
    DB[("本地 SQLite<br/>schema v30 · backup v19")]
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

#### macOS / Windows 未签名安装包首次打开与 SHA-256 校验指引

开源免费分发的桌面安装包暂未附加商业 Apple Developer ID 公证或 Windows EV 代码签名证书，**仅首次安装打开**时需按以下方式系统放行（后续应用内 Ed25519 签名热更新不会再次拦截）：

- **安装包 SHA-256 校验**（对照 GitHub Release 附带的 `SHA256SUMS.txt`）：
  - macOS / Linux：`shasum -a 256 Pensieve-*-arm64.dmg`（或同目录执行 `shasum -a 256 -c SHA256SUMS.txt --ignore-missing`）
  - Windows PowerShell：`Get-FileHash .\Pensieve-Setup-*-x64.exe -Algorithm SHA256`
- **macOS（提示“无法验证开发者”或“已损坏，无法打开”）**：
  1. **终端一键解除隔离属性（最快，同时解决 Apple Silicon 误报“已损坏”）**：拖入「应用程序」后执行 `xattr -cr /Applications/Pensieve.app`，随后正常双击打开；
  2. **访达与系统设置放行**：在「访达 → 应用程序」中**右键点击 `Pensieve.app` → 打开**，或在 **系统设置 → 隐私与安全性** 底部点击 **仍要打开**。
- **Windows（SmartScreen 蓝色弹窗“Windows 已保护你的电脑”）**：
  点击弹窗中的 **更多信息（More info）** → 点击右下角 **仍要运行（Run anyway）** 即可完成安装（覆盖安装自动保留 `%APPDATA%\Pensieve\` 本地数据；完整排雷说明见 [docs/clients.md](docs/clients.md)）。

### 模式 D：接入 Claude Code / Codex / Antigravity 右侧栏思考画板

无需本地显卡，直接复用宿主 AI 编程工具的大模型在右侧栏实时渲染与编辑 IBIS **思考画板**（未启动桌面端时自动落盘独立副库，下次启动桌面端自动静默回流合入主库）：

```bash
# 构建单文件离线 MCP App 并一键安装到本机 Antigravity 插件目录
npm run build:mcp-app --prefix frontend
python3 tools/build_plugins.py --install-antigravity

# 或在桌面端「数据 → Agent 接入」签发受控本机令牌接入 Claude Code：
claude mcp add pensieve -s user -e PENSIEVE_AGENT_TOKEN=psv_xxx -- python3 "$(pwd)/tools/pensieve_agent.py" mcp
```

完整权限隔离机制与工具清单详见 [外部 AI Agent 与 MCP App 接入指南](docs/agent-integration.md)。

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
- [外部 AI Agent 与右侧栏 MCP App 接入指南](docs/agent-integration.md)
- [实时辅助思考图谱设计 Spec](docs/architecture/realtime-thinking-graph.md)
- [自由节点发散与文献源深挖 Spec](docs/architecture/node-divergent-thinking-graph.md)
- [个人路由数据集与 0.6B 认知网关微调闭环 Spec](docs/architecture/personal-routing-dataset-loop.md)
- [通用自托管部署参考](deploy/README.md)
- [贡献指南与分支维护规范](CONTRIBUTING.md) · [安全策略](SECURITY.md) · [变更日志](CHANGELOG.md)
- [Build on SGLang 2027 黑客松基线与 W7900D 离线评测指南](docs/hackathon/BUILD_ON_SGLANG_2027.md)

---

## 开源协议

本项目基于 **Apache License 2.0** 开源，详见 [LICENSE](LICENSE)。
