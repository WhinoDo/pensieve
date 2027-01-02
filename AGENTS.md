# Pensieve 开发与协作守则

本文件为 **Pensieve**（开源仓库 `WhinoDo/pensieve`，Apache-2.0）的开发入口与工程守则。`CLAUDE.md` 直接导入本文件，所有开发守则统一在此维护。

---

## 1. 当前开发主线与基线

- **唯一开发主线**：纯 Rust 单进程跨平台本地优先桌面端（Windows / macOS，Tauri v2 `crates/pensieve-desktop` + 内置 Axum `crates/pensieve-server` / SQLite `crates/pensieve-storage` / React 前端 `frontend/`）与 **SGLang 双模型实时思考图谱**（`crates/`、`frontend/`、`agent-runtime/`、`scripts/`、`tools/`）。
- **旧 Python 后端冻结策略（`server/`）**：`server/`（FastAPI）已进入**契约冻结期**，仅作为 OpenAPI Schema（`frontend/openapi.json`）、数据库迁移/备份兼容基准与 Rust 一致性对照（`tests/test_rust_conformance_harness.py`、`crates/pensieve-pybridge`）保留。**严禁**再向 `server/` 新增业务特性或做双写维护；仅在变更公开 API 契约或冻结同步/备份协议时同步最小契约定义，直至后续阶段完成纯 Rust 彻底切换。
- **开源与赛事基线**：首个公开发行版锚定 Git Tag `v0.1.0`（见 [Build on SGLang 2027 指南](docs/hackathon/BUILD_ON_SGLANG_2027.md)）。后续新特性与优化以原子化、语义化 Commit 增量提交，保持 `git diff v0.1.0..HEAD` 清晰可审阅。
- **核心文档入口**：
  - 实时思考图谱与节点发散 Spec：[realtime-thinking-graph.md](docs/architecture/realtime-thinking-graph.md)、[node-divergent-thinking-graph.md](docs/architecture/node-divergent-thinking-graph.md)
  - 架构与客户端指南：[frontend.md](docs/frontend.md)、[server-framework.md](docs/server-framework.md)、[clients.md](docs/clients.md)、[CONTRIBUTING.md](CONTRIBUTING.md)
  - 领域用语与架构决策：[GLOSSARY.md](GLOSSARY.md)、[docs/adr/](docs/adr/)

---

## 2. 核心工程红线（不变量）

### 2.1 SGLang 双模型与实时思考图谱
- **`Qwen4` 思考档位枚举**：严格限定 `Literal["off", "low", "high", "xhigh"]`，严禁传入 `"medium"`。
- **`RadixAttention` 前缀对齐与旁路隔离**：主思考 Prompt 严格按父子 Checkpoint 链顺序追加，已固化 Checkpoint 块字节永不改写；未获用户主动点击 `pin-reference` 确认的旁路历史 RAG 结果**绝不拼入** `:30000` 主模型 Prompt。
- **多源证据归属隔离**：正文为线性思考的唯一事实源，原文证据切片严格校验 Unicode code point 半开区间（`raw.slice(start, end) === quote`）；`prune.ts` 仅对 `origin === 'body'` 节点按主正文剪枝，绝不误删节点发散与文献派生子树；未确认 `candidate` 与外部 `source` 文献不得静默污染个人数据集或长期记忆库。
- **算力档位零退化**：`local-12g`（12GB 消费级 CUDA：`Qwen3-0.6B` + `Qwen3-4B-FP8`）与 `rocm-w7900d`（48GB W7900D：`Qwen3-0.6B` + `Qwen4-35B-A3B`）必须保持双档兼容，修改一方不得破坏另一方；`:30001` 决策网关严禁附加 `--enable-mis` / `--dllm-algorithm` / 自定义 chat template。
- **无外网可离线回退**：可选的 CPU ONNX 向量模型缺失或外部深推 API 未配置/断网时，必须平滑回退到本地词法检索与本地主模型，不抛错阻断核心写作与思考。

### 2.2 前端与 60fps 交互动效
- **严格 TypeScript 与零显式 `any`**：必须通过 `npm run check --prefix frontend`（`tsc --noEmit` + `scripts/check-no-any.mjs`）；未知载荷一律使用 `unknown` 与运行时窄化。
- **OpenAPI 契约逐字节同步**：修改任何后端路由或 Pydantic Schema 后，必须重新运行 `npm run api --prefix frontend` 同步 `frontend/openapi.json` 与 `frontend/src/api/schema.d.ts`（`tests/test_mobile_sync_write_coverage.py` 会校验逐字节一致）。
- **画布动效职责分离**：在 `@xyflow/react` 自定义节点外框上**禁止**直接开启 `<motion.div layout>`（避免与画布缩放 `transform` 矩阵冲突）；节点坐标与连线位移走 `requestAnimationFrame` 阻尼插值，卡片内部进退场与胶囊滑块走 `Motion v12`；卡片禁止叠加嵌套 `backdrop-filter`；严格遵守 `prefers-reduced-motion: reduce`、IME 输入法 `isComposing` 保护与窗口失焦动画暂停。

### 2.3 SQLite 迁移、完整备份与冻结契约
- **单调追加迁移**：新增或修改表结构只能在 `crates/pensieve-storage`（及契约参考 `server/migrations.py` 的 `MIGRATIONS`）末尾单调递增追加，禁止改写已发布的历史迁移。
- **备份白名单强制同步**：每次数据库结构变更必须同步更新备份白名单（`crates/pensieve-storage` 与契约参考 `server/backup.py`）：
  - 持久业务表升级 `VERSION` 并加入最新 `TABLES` 白名单，同时保留旧版本（`v2` 至上一版）空库恢复兼容；
  - 运行时派生缓存表（如 `knowledge_chunk_embeddings`、`RUNTIME_SYNC_TABLES`）显式登记为运行时表，不得混入备份快照。
- **冻结契约与独立基准**：遵循 [ADR 0001](docs/adr/0001-frozen-contracts-are-not-refactor-targets.md) 与 [ADR 0002](docs/adr/0002-benchmark-oracle-stays-independent.md)，线上冻结同步契约与基准独立复算不作为重构合并对象。
- **Rust 安全与服务端边界**：工作区 Rust crate 保持 `#![forbid(unsafe_code)]` 且 `cargo clippy --workspace --all-targets -- -D warnings` 零警告；契约参考层 `server/pensieve/` 保持零应用知识。

### 2.4 桌面端安全边界
- 纯 Rust Tauri v2 桌面端（`crates/pensieve-desktop`）将本地 Axum API 绑定在进程内或 `127.0.0.1` 随机空闲端口并校验单次启动令牌，WebView 通过严格 CSP 与自定义 `pensieve://` 协议隔离渲染上下文；子窗资产与 Ed25519 公钥统一收口在 `crates/pensieve-desktop/assets/`。
- 模型密钥必须经操作系统原生凭据库（macOS Keychain / Windows Credential Manager，对应 `crates/pensieve-desktop/src/keychain_config.rs`）加密保存，严禁明文落盘、回传渲染进程或写入业务备份；严禁擅自改动 `crates/pensieve-desktop/tauri.conf.json` 中的 `plugins.updater.pubkey`。

---

## 3. 开源隐私与本地配置边界

- **严格防泄密红线**：本仓库面向公开开源社区，严禁将任何个人数据或私密基础设施信息写入已跟踪文件、Commit 信息、Issue 或 PR，包括：
  - `.env`、`/.local/`、`/data/`、`*.db`、`*.sqlite*`、日志与构建产物；
  - API 密钥、密码、令牌、私钥、真实日记或个人导出数据；
  - 私有内网/Tailscale IP、个人域名、私密 SSH 主机别名、本机绝对路径或个人邮箱。
- **本地模型与本机运维覆盖配置（Git 已忽略）**：
  - 如工作区存在已被 `.gitignore` 忽略的 `.env` 或 `.local/windows-sglang.md`（以及 `.local/` 下的本机辅助脚本），在执行本地联调、真模型测试或查询/启停本机远程模型服务时，优先读取并使用它们。
  - 上述文件仅作本机开发使用，提交代码前务必核对 `git status` 与 `git diff`，确保它们不会被误加入暂存区。

---

## 4. 开发流程、验证与收尾守则

### 4.1 推进与审查原则
- **一次只推进一个可验收结果**：接手任务先核对当前目标、受影响调用链与失败证据，不盲目扩大改动范围。
- **先轻量 Spec，再动架构**：跨模块、数据模型、同步契约或关键性能路径变更前，先写明问题与实证、目标与不变量、影响面、取舍方案、验收证据与回退策略。
- **保留真实门槛**：改函数前先查所有调用者；使用现有业务入口和隔离临时目录/合成夹具（不触碰用户真实 `local/pensieve.db`）。禁止通过跳过测试、放宽断言/阈值、缩小样本规模或删除失败用例绕过验收。
- **如实区分验证级别**：严格区分「静态类型/语法检查」「单元测试」「Mock 端到端测试」「真实本地模型实测」「成品安装包冒烟」，不把静态通过或小样本通过称为完整验收。

### 4.2 按改动面选择验证

| 改动范围 | 必跑验证命令 |
| :--- | :--- |
| Rust 内核 / 服务 / 思考图谱 | `cargo clippy --workspace --all-targets -- -D warnings`、`cargo test --workspace` |
| Python 契约参考 / 迁移 / 备份 | `.venv/bin/python -m pytest tests/test_backup_restore.py tests/test_schema_compatibility.py tests/test_judgment_migration.py tests/test_mobile_sync_migration.py tests/test_mobile_sync_write_coverage.py -q`（或全量 CI pytest） |
| 共用内核、子窗资产与 Pi 运行时 | `node tests/test-core.mjs`、`node tests/test-framework.mjs`、`node tests/test-desktop-subwindows.mjs`、`npm test --prefix agent-runtime` |
| 前端代码 / 样式 / 动效 / API 类型 | `npm run check --prefix frontend`、`npm test --prefix frontend`、`npm run build --prefix frontend`（交互/关键链路改动补跑 `npm run e2e --prefix frontend`） |
| 纯 Rust Tauri v2 桌面端 | `cargo test -p pensieve-desktop`、`.venv/bin/python -m pytest tests/test_rust_phase4_desktop.py -q` 及隔离 `PENSIEVE_SMOKE=1 PENSIEVE_MOCK_KEYCHAIN=1 PENSIEVE_USER_DATA=/tmp/...` 实机冒烟 |
| SGLang 启动与部署脚本 | `bash -n scripts/start_local_sglang.sh scripts/hackathon_start.sh scripts/setup_wsl_4070s.sh scripts/benchmark_sglang_profile.sh scripts/colab_rehearsal.sh` 及多档位 `--dry-run` 校验 |
| 纯文档改动 | 核对链接、命令准确性与 `git diff`，不重复运行无关测试 |

### 4.3 进程清理与任务汇报
- **自有进程收尾**：每次开发或验证窗口结束，优雅停止并核验本轮自行启动的开发服务、构建进程与占用端口；**严禁按进程名批量强杀，不得误停用户应用、共享后台服务或长期驻留的模型服务（除非用户明确要求停机）**。
- **简洁汇报**：任务完成简报聚焦四点——**提交/分支、实际改动、已执行及结果、未验证或阻断项**。

---

## 5. 表达与前端 Skill 路由

- **表达方式**：默认简体中文，先结论后理由；使用短句和常见词，领域概念统一按 [GLOSSARY.md](GLOSSARY.md) 命名；保留关键条件、不确定性与验证结果。
- **前端 Skill 路由**（本机已配置对应设计/前端 Skill 时按场景选用；改法明确的日常小改直接修改）：

| Skill | 适用场景 |
| :--- | :--- |
| `oil-ui` | 设计方向探索、多风格对比页、基于真实截图的视觉评审 |
| `ui-ux-pro-max` | 查具体候选或明确规则：配色、字体搭配、图标、图表、动效、无障碍 |
| `design-system` | 定义 token（primitive → semantic → component）和组件规范 |
| `ui-styling` | 在 React 中使用 Tailwind / 组件样式编写界面 |
| `web-design-guidelines` | 按 Web 界面规范审查现有页面 |
| `vercel-react-best-practices` | React 性能与写法最佳实践 |

- **前端风格参考**：[UI 风格图鉴 · 38 种界面风格参考](https://ui.nite07.com/)。平时不主动抓取；当用户要求寻找、对比或模仿不同 UI 设计风格时，再访问该站查看具体风格的实现代码并据此模仿。
