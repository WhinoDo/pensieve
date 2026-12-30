<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="clients/desktop/build/icon.png">
    <source media="(prefers-color-scheme: light)" srcset="clients/desktop/build/icon-light.png">
    <img src="clients/desktop/build/icon.png" width="112" alt="Pensieve 图标">
  </picture>
</p>

<h1 align="center">Pensieve</h1>

<p align="center">
  <strong>边写边生长的本地优先思考图谱工作台</strong><br>
  左侧像笔记一样自由落笔，右侧停笔瞬间整理成可回溯原句的结构图谱，也能直接放进 IDE 侧栏陪你推演。
</p>

<p align="center">
  <a href="https://github.com/WhinoDo/pensieve/releases/latest"><strong>下载桌面版</strong></a>
  &nbsp; · &nbsp;
  <a href="#开始使用">开始使用</a>
  &nbsp; · &nbsp;
  <a href="#功能">功能</a>
  &nbsp; · &nbsp;
  <a href="#在-ai-编程工具里边聊边画">IDE 侧栏画板</a>
  &nbsp; · &nbsp;
  <a href="#模型接入">模型接入</a>
  &nbsp; · &nbsp;
  <a href="CHANGELOG.md">更新记录</a>
  &nbsp; · &nbsp;
  <a href="README_EN.md">English</a>
</p>

<p align="center">macOS (Apple Silicon / Intel) · Windows 10/11 · v0.2.14 · 简体中文 / English · Apache-2.0</p>

https://github.com/user-attachments/assets/f11623d2-5b0d-4c44-a105-18fa3f897e12

<p align="center">
  <sub>75 秒实拍演示（有声 · 1080p）：边写边成图 · 原文回溯 · 多视角布局 · 操作轮盘发散 · 跨画板资料库 · 多格式导出</sub>
</p>

<details>
<summary>查看 75 秒宣传片章节时间点</summary>

| 时间 | 章节 | 演示内容 |
| --- | --- | --- |
| `00:17` | **边写边成图** | 左侧自由落笔，停笔瞬间右侧实时流式长出 IBIS 语义卡片与结构脉络 |
| `00:28` | **卡片回溯原句** | 点击卡片即精确高亮原文 Unicode 切片，正文始终为唯一事实源 |
| `00:35` | **切换图谱布局** | 纵向/横向多视角布局、语义缩放与 120fps 零高斯模糊光幕画布 |
| `00:41` | **操作轮盘发散** | 选中卡片召唤操作轮盘，局部深挖细化、找反例边界或拆解行动步骤 |
| `00:46` | **跨画板与资料库** | 跨画板知识谱系星图、资料收件箱文献精读与零显存旁路召回 |
| `01:03` | **浅色预览与导出** | 深浅主题与双色 Radix Tree 图标实时切换，一键导出出版级 `.svg` / `.png` / `.xmind` / `.canvas` / `.mmd` |

</details>

## 开始使用

**免配置先体验**　打开桌面客户端，在空画布点击「载入示例推演画板」，不用配置显卡或 API Key，就能直接试滑时间轴检查点、点开原文高亮与公式恒等验算。

**灵活接入常用模型**　打开「模型设置」，填入任意 OpenAI 兼容端点（OpenAI、DeepSeek、Gemini、智谱或本地兼容推理服务）即可开箱使用，也可按需配置独立的深度推理端点。密钥仅经系统钥匙串 / DPAPI 加密保存在本机。

**数据默认留在本地**　所有笔记、思考画板、检查点与文献摘录全部存在本地 SQLite。后续小版本更新走应用内 Ed25519 签名热更新，无需反复重装。

1. **下载安装**　从 [GitHub Releases](https://github.com/WhinoDo/pensieve/releases/latest) 获取对应系统的安装包：macOS 下载 `.dmg`（Apple Silicon 选 `arm64`，Intel 选 `x64`）拖入「应用程序」；Windows 运行 `Pensieve-Setup-*-x64.exe`。
2. **完成首次启动**　桌面端内置全部前后端与本地数据库，打开即可开始离线写作；需要实时生成图谱时，在右上角「模型设置」选择任意预设。
3. **边写边长图**　在左侧像平常一样写下想法、权衡或草稿。每次停顿后，右侧会自动流式整理出议题、结论、事实、利弊、公式与行动项卡片。
4. **回溯与局部深挖**　单击任意卡片会在正文高亮对应原句；选中卡片唤出操作轮盘，可就地继续「深挖细化 / 找反例边界 / 拆行动步骤 / 广域探索」，不会改写你的原文。
5. **分叉回退与导出**　思路推翻重来时，在顶部时间标尺一键回退分叉，旧分支无损归档；整理完可直接导出出版级 `.svg` / 高清 `.png` / `.dossier.md` / `.xmind` / Obsidian `.canvas` / `.mmd`。

> [!NOTE]
> Pensieve 作为免费开源软件分发，安装包暂未附带商业 Apple 公证或 Windows EV 代码签名，仅**首次打开**时会触发系统拦截（后续应用内 Ed25519 热更新不会再次提示）。建议先对照 Release 中的 `SHA256SUMS.txt` 核验完整性。

<details>
<summary>查看 macOS / Windows 首次打开放行与 SHA-256 校验方法</summary>

- **校验 SHA-256**：
  - macOS / Linux：`shasum -a 256 -c SHA256SUMS.txt --ignore-missing`
  - Windows PowerShell：`Get-FileHash .\Pensieve-Setup-*-x64.exe -Algorithm SHA256`
- **macOS 提示“无法验证开发者”或 Apple Silicon 误报“已损坏”**：
  - 拖入「应用程序」后，在终端执行 `xattr -cr /Applications/Pensieve.app` 即可正常双击打开；
  - 或在「访达 → 应用程序」中右键点击 `Pensieve.app` → 打开，再到「系统设置 → 隐私与安全性」底部点击「仍要打开」。
- **Windows 弹出 SmartScreen 蓝屏提示**：
  - 点击「更多信息（More info）」→「仍要运行（Run anyway）」。覆盖安装会自动保留 `%APPDATA%\Pensieve\` 下的全部本地数据。
- 完整说明与目录路径见 [桌面端指南](docs/clients.md)。

</details>

## 功能

| 想做什么 | 在 Pensieve 里怎么做 |
| --- | --- |
| 边写边把混乱思路理顺 | 左侧自由写作或按思考格分段推进，停笔瞬间右侧实时流式长出 IBIS 语义卡片，支持拖拽锚定坐标与 120fps 零高斯模糊光幕画布。 |
| 确认卡片是否曲解原意 | 每张正文卡片严格校验 Unicode code point 半开区间切片（`raw.slice(start, end) === quote`），点击卡片直接定位并高亮原句。 |
| 围绕某个点继续深挖或找反例 | 选中任意节点唤出操作轮盘，局部触发深挖细化、反例边界、行动拆解或广域探索，派生子树受保护不会被正文剪枝误删。 |
| 推演公式并检查代数等价 | 支持行内与块级 LaTeX 公式卡片，自动校验与父公式的符号代数恒等关系（`≡ 恒等`），并支持卡片内公式横向滚动与编辑纠错。 |
| 推翻重来但不丢旧思路 | 每次思考里程碑落盘为检查点（Checkpoint），悬停时间轴预览增删差异，一键无损回退分叉并将旧分支平滑归档。 |
| 精读 PDF / 长文并保留出处 | 把 PDF、DOCX、XLSX、CSV、Markdown 或 TXT 放入资料收件箱，划词挂载为可溯源 `source` 节点，旁路检索零显存静默提示历史参考。 |
| 跨多篇笔记看知识关联 | 按 <kbd>⌘⇧G</kbd> 打开跨画板知识谱系星图（Knowledge Atlas），支持缩放自适应标签、过滤孤立节点、聚焦选中节点与共引文献浏览。 |
| 导出给论文、同事或其他工具 | 一键导出动态分舱矢量 `.svg`、高清 `.png`、研究档案 `.dossier.md`、`.xmind`、Obsidian `.canvas`、`.opml` 与 Mermaid `.mmd`。 |
| 按习惯切换深浅外观与图标 | 支持深浅主题平滑切换，以及 **Pensieve Radix Tree** 深色/浅色/跟随主题图标实时切换（同步更新 Dock、任务栏与顶栏标志）。 |

### 在 AI 编程工具里边聊边画

不启动独立写作界面、没有本地显卡，也可以直接把 Pensieve 当作 **Claude Code、Codex 与 Antigravity** 的右侧栏思考画板（原生支持 MCP Apps SEP-1865）。

> 帮我梳理这套重试状态机的死锁根因，并在右侧画板里列出排查证据、踩坑点和修复方案对比。

对话进行时，Antigravity 生命周期 Hook 伴随后台 Worker 会在右侧栏自动长出结构化 IBIS 卡片（支持面板内一键切换 `smart` / `always` / `off` 伴随模式与大纲树折叠）。未启动桌面端时卡片自动写入隔离副库，下次打开桌面端静默合入本地主库。

<details>
<summary>查看 Antigravity / Codex / Claude Code 一键接入命令</summary>

```bash
# 构建单文件离线 MCP App 并一键安装到本机 Antigravity 插件目录
npm run build:mcp-app --prefix frontend
python3 tools/build_plugins.py --install-antigravity

# 或在桌面端「数据 → Agent 接入」签发受控本机令牌接入 Claude Code
claude mcp add pensieve -s user -e PENSIEVE_AGENT_TOKEN=psv_xxx -- python3 "$(pwd)/tools/pensieve_agent.py" mcp
```

完整权限隔离机制与工具列表见 [外部 AI Agent 与 MCP App 接入指南](docs/agent-integration.md)。

</details>

## 小技巧

| 操作 | 快捷键 |
| --- | --- |
| 全局跨画板检索并直达卡片 | <kbd>⌘K</kbd>（Windows：<kbd>Ctrl+K</kbd>） |
| 打开跨画板知识谱系星图 | <kbd>⌘⇧G</kbd>（Windows：<kbd>Ctrl+Shift+G</kbd>） |
| 立即打点保存当前检查点 | <kbd>⌘⇧S</kbd>（Windows：<kbd>Ctrl+Shift+S</kbd>） |
| 收起或展开写作浮窗，全屏看图谱 | <kbd>⌘\</kbd>（Windows：<kbd>Ctrl+\</kbd>） |
| 立即运行当前思考格 / 提交编辑 | <kbd>⌘↵</kbd>（Windows：<kbd>Ctrl+↵</kbd>） |
| 在画布中按方向游走、建子卡、折叠子树 | <kbd>↑</kbd> <kbd>↓</kbd> <kbd>←</kbd> <kbd>→</kbd> · <kbd>Tab</kbd> · <kbd>Space</kbd> |
| 启停方向键光点漫游 | <kbd>⌘⇧E</kbd>（Windows：<kbd>Ctrl+Shift+E</kbd>） |
| 沿检查点时间轴前后切换版本 | <kbd>[</kbd> / <kbd>]</kbd> |

选中卡片进入底部聚焦条编辑时，按 <kbd>⌘S</kbd> 保存当前卡片，切走时也会自动保存；<kbd>⌘⇧S</kbd> 始终留给全局保存检查点，不会互相冲突。

<details>
<summary>怎么把日常权衡沉淀成可溯源的个人判断数据集？</summary>

写作与整理画板期间，Pensieve 会在本地伴随记录你在真实场景里的软倾向信号；写完后由无外部工具权限的受限 Pi Agent 提炼候选条目。只有经过你本人逐条核对、并单独开启「训练授权」的条目，才会按确定性防泄漏分区导出为结构化个人判断数据集。完整设计见 [个人路由数据集闭环 Spec](docs/architecture/personal-routing-dataset-loop.md)。

</details>

<details>
<summary>为什么旁路检索结果不会自动拼进主模型 Prompt？</summary>

Pensieve 坚持正文为线性思考的唯一事实源：旁路本地检索（SQLite 词法 + 可选零显存 CPU INT8 ONNX `bge-small-zh-v1.5`）只在界面侧静默提示 `📎` 历史参考，未经你手动点击固定引用（`pin-reference`），绝不静默拼入主生成 Prompt；同样，外部文献 `source` 节点与未核对候选也不会静默污染你的个人数据集。

</details>

## 模型接入

Pensieve 支持无缝接入任意 OpenAI 兼容模型接口，也支持纯离线写作与内置示例体验：

| 接入方式 | 适用场景 | 特点 |
| --- | --- | --- |
| **云端 API 开箱即用** | MacBook / 轻薄本等无独立显卡设备 | 仅填一个 OpenAI / DeepSeek / Gemini / 智谱兼容 API Key，自动开启省流防抖与结构化输出兼容探测 |
| **本地推理服务** | 自建本机或局域网推理环境 | 填写本地 OpenAI 兼容端点，支持全离线隐私写作，断网不阻断核心编辑与本地检索 |
| **按需云端深推（可选）** | 日常轻量模型 + 疑难分支调旗舰模型 | 仅在用户显式点击「广域深推」时调用独立深推端点，未配置或断网时自动平滑回退主模型 |

<details>
<summary>查看命令行 .env 配置与可选本地向量模型准备</summary>

```bash
# 复制示例配置并填写 PENSIEVE_AUTH_PASSWORD 与 PENSIEVE_LLM_BASE_URL / MODEL / API_KEY
cp .env.example .env
set -a && source .env && set +a
.venv/bin/python -m server.main
# 打开 http://127.0.0.1:8095/write

# 可选：预先下载零显存 CPU INT8 ONNX 中文向量模型，增强旁路历史检索与文献语义召回
.venv/bin/python tools/download_embedding_model.py
```

</details>

<details>
<summary>查看系统架构图与核心文档导航</summary>

```mermaid
flowchart LR
  subgraph Client["前端与桌面端 (Electron Desktop / Web / MCP App)"]
    UI["React 19 + 严格 TypeScript<br/>自由写作 · 思考图谱 (@xyflow/react + Motion) · 知识星图 · 资料收件箱"]
  end

  subgraph Core["本地服务底座 (FastAPI + SQLite :8095)"]
    API["server/main.py + PensieveModule 插件<br/>thinking / routing_dataset / writing / review / inbox / export / sync"]
    DB[("本地 SQLite<br/>schema v30 · backup v19")]
    RAG["零显存旁路检索<br/>SQLite FTS/词法 + CPU ONNX bge-small-zh"]
    PI["受限 Pi Agent 运行时<br/>agent-runtime (无外部工具权限)"]
    API --> DB
    API --> RAG
    API --> PI
  end

  subgraph Inference["模型推理层 (OpenAI 兼容云端或本地端点)"]
    MAIN["主推理端点<br/>流式增量图谱生成 · 节点发散 · 公式校验"]
    DEEP["可选外部深推端点<br/>仅显式点击「广域深推」触发"]
  end

  UI <-->|"HTTP / SSE"| API
  API --> MAIN
  API -.-> DEEP
```

- 领域术语：[GLOSSARY.md](GLOSSARY.md) · 贡献规范：[CONTRIBUTING.md](CONTRIBUTING.md) · 安全策略：[SECURITY.md](SECURITY.md)
- 架构与客户端：[前端架构](docs/frontend.md) · [服务端插件微框架](docs/server-framework.md) · [桌面客户端](docs/clients.md) · [Agent 与 MCP 接入](docs/agent-integration.md)
- 设计 Spec：[实时思考图谱](docs/architecture/realtime-thinking-graph.md) · [节点发散与文献深挖](docs/architecture/node-divergent-thinking-graph.md) · [个人路由数据集闭环](docs/architecture/personal-routing-dataset-loop.md) · [自托管部署参考](deploy/README.md)

</details>

## 从源码构建与测试

<details>
<summary>需要 Python 3.12+ 与 Node.js 22.19+</summary>

```bash
git clone https://github.com/WhinoDo/pensieve.git
cd pensieve

python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt

npm ci --prefix agent-runtime --ignore-scripts
npm ci --prefix frontend
npm run build --prefix frontend

# 开发模式启动 Electron 桌面端，或打包本机安装包
pip install -r clients/desktop/requirements-build.txt
npm ci --prefix clients/desktop
npm start --prefix clients/desktop
# npm run dist:mac --prefix clients/desktop  /  npm run dist:win --prefix clients/desktop
```

```bash
# 全套本地验证（全部运行在隔离临时目录，不触碰个人数据库）
.venv/bin/python -m pytest -q
node tests/test-core.mjs && node tests/test-framework.mjs
npm test --prefix agent-runtime
npm test --prefix clients/desktop
npm run check --prefix frontend && npm test --prefix frontend && npm run build --prefix frontend
```

</details>

## 许可

源代码采用 [Apache License 2.0](LICENSE)。相关归属说明见 [NOTICE](NOTICE)。
