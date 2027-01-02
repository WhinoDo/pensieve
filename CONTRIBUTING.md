# Contributing to Pensieve

欢迎参与 Pensieve 开发！请阅读本指南了解环境搭建、工程规范、验证命令与提交流程。

## 1. 开发环境准备

需要 **Rust 1.85+（Cargo）**、**Node.js 22.19+** 与 **Python 3.12+**（仅用于契约校验与对照测试）。

```bash
# 克隆仓库
git clone https://github.com/WhinoDo/pensieve.git
cd pensieve

# 1) Rust 工具链校验（纯 Rust 服务端与 Tauri v2 桌面端）
cargo check --workspace

# 2) 安装前端与 Agent 运行时依赖
npm ci --prefix agent-runtime --ignore-scripts
npm ci --prefix frontend

# 3) 可选：Python 虚拟环境（用于 OpenAPI 契约对照与基准脚本）
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 4) 配置本地环境变量（不提交到 Git）
cp .env.example .env
```

如需运行本地 SGLang 双模型推理，建议在独立虚拟环境中安装 `sglang[all]`，并通过 `scripts/start_local_sglang.sh --dry-run` 确认本机 GPU 探测结果。

## 2. 工程与代码规范

### 前端（`frontend/`）

- **严格 TypeScript、零显式 `any`**：所有源码必须通过 `npm run check --prefix frontend`（`tsc --noEmit` 严格模式 + `scripts/check-no-any.mjs` 守门）。未知载荷一律走 `unknown` 与运行时结构窄化。
- **OpenAPI 类型同步**：修改任何后端路由或 Pydantic Schema 后，必须重新同步 `frontend/openapi.json` 并生成类型：
  ```bash
  # 启动本地后端后执行
  npm run api --prefix frontend
  ```
  `tests/test_mobile_sync_write_coverage.py` 会校验实时 `app.openapi()` 与已提交 `frontend/openapi.json` 逐字节一致。
- **性能与无障碍**：尊重 `prefers-reduced-motion: reduce` 与窗口失焦暂停规则；思考图谱卡片避免嵌套 `backdrop-filter`，保证缩放平移与拖拽微调满帧。

### 后端与 SQLite 数据层（`crates/` 为主，`server/` 契约冻结）

- **纯 Rust 唯一开发主线**：所有新增服务端 API、实时思考图谱、存储引擎与桌面端能力均在 `crates/`（`pensieve-server`、`pensieve-storage`、`pensieve-thinking`、`pensieve-ingest`、`pensieve-desktop` 等）实现；工作区统一遵守 `#![forbid(unsafe_code)]` 与 `cargo clippy --workspace --all-targets -- -D warnings` 零警告。
- **`server/` 契约冻结原则**：旧 Python FastAPI 后端（`server/`）仅保留用于 `frontend/openapi.json` 生成、SQLite 迁移/备份兼容基准与 Rust 一致性对照测试，**不再**接收新业务特性或双写改造。
- **SQLite 迁移与完整备份同步规则（强制）**：
  1. 新增或修改表结构时，必须在迁移表末尾追加严格单调递增的迁移步骤，禁止修改已发布的旧迁移（Rust `crates/pensieve-storage` 与契约参考 `server/migrations.py` 保持对齐）。
  2. 必须同步更新备份白名单（`crates/pensieve-storage` 与契约参考 `server/backup.py`）：
     - **持久业务表**必须升级 `VERSION` 并加入最新 `TABLES` 白名单，同时保留旧版本备份（`v2` 至上一版）的空库恢复兼容；
     - **运行时派生缓存表**（如 `knowledge_chunk_embeddings` 或 `RUNTIME_SYNC_TABLES`）必须显式登记为运行时表，不得混入备份快照。
  3. 同步更新并运行 `cargo test -p pensieve-storage` 以及 `tests/test_backup_restore.py`、`tests/test_schema_compatibility.py`、`tests/test_judgment_migration.py` 与 `tests/test_mobile_sync_migration.py`。
- **证据与隐私不变量**：正文引用证据坚持 Unicode code point 半开区间强校验；未确认候选与外部文献摘录不得静默污染个人数据集或长期记忆库。

### 桌面端（`crates/pensieve-desktop/`，Tauri v2）

- 纯 Rust Tauri v2 单进程桌面端内置 Axum 本地服务与 SQLite 存储，仅绑定本地隔离上下文并校验单次启动令牌；子窗资产（`model-settings`、`first-run`）与 Ed25519 公钥集中存放在 `crates/pensieve-desktop/assets/`。
- 图形化模型凭据必须经系统原生密钥链（macOS Keychain / Windows Credential Manager）加密存储，不得明文落盘、回传渲染进程或随业务备份导出。

## 3. 全套测试与构建检查

提交 PR 前，请确认受影响范围及以下基线门禁全部通过：

```bash
# Rust 工作区 Lint 与单测
cargo clippy --workspace --all-targets -- -D warnings
cargo test --workspace

# Python 契约参考、迁移、备份与工具测试
.venv/bin/python -m pytest -q

# 共用内核、信号框架与桌面子窗资产 Node 测试
node tests/test-core.mjs
node tests/test-framework.mjs
node tests/test-desktop-subwindows.mjs

# Agent 运行时单测
npm test --prefix agent-runtime

# 前端严格类型、零 any 检查、单测与生产构建
npm run check --prefix frontend
npm test --prefix frontend
npm run build --prefix frontend

# 可选：纯 Rust Tauri 桌面端无头协议与实机冒烟测试
cargo build --release -p pensieve-desktop
PENSIEVE_DESKTOP_BIN=target/release/pensieve-desktop .venv/bin/python -m pytest tests/test_rust_phase4_desktop.py -q

# 可选：Playwright 浏览器端到端测试（使用隔离临时库与本地模拟模型）
npm run e2e --prefix frontend

# 可选：本地 SGLang 启动脚本语法与多档位干跑校验
bash -n scripts/start_local_sglang.sh scripts/hackathon_start.sh scripts/setup_wsl_4070s.sh scripts/benchmark_sglang_profile.sh scripts/colab_rehearsal.sh
PENSIEVE_GPU_BACKEND=rocm ./scripts/start_local_sglang.sh --dry-run
```

## 4. 分支维护策略与 Pull Request 提交流程

### 单主干与三支线协作约定

Pensieve 保持 **`main` 为唯一长期稳定主干**，不维护长期分叉的开源/赛事平行分支，按以下约定推进并行开发：

- **日常开源与功能支线**：从 `main` 切出短生命周期分支（`feat/*`、`fix/*`、`docs/oss-*`），验证通过合回 `main` 后立即删除旧分支。
- **SGLang 性能演练支线**：赛前通用性能与压测脚本通过 `exp/sglang-*` 短分支合入 `main` 并在 `2027-01-10` 封版 `v0.2.0`；已发布 Tag（如 `v0.1.0`、`v0.2.0`）保持不可变。
- **赛期独占分支与冻结窗口**：`2026-12-30` – `2027-01-15` 为开源新特性冻结期（仅合入阻断级 Bug 修复与 SGLang 离线优化）；`2027-01-11` – `01-15` 赛期增量在 `hackathon/sglang-2027` 独占推进，赛后统一合回 `main` 并发布 `v0.3.0`。

### Pull Request 提交清单

1. Fork 本仓库并从 `main` 创建语义化特性或修复分支（如 `feat/thinking-radial-layout`、`fix/backup-restore-check`）。
2. 保持提交聚焦、原子化，提交信息清晰说明改动内容与原因。
3. 严禁提交 `.env`、`/.local/`、API 密钥、个人日记、SQLite 数据库文件（`*.db` / `*.sqlite*`）、个人导出训练包、构建产物或测试日志。
4. 在 PR 描述中按 `.github/PULL_REQUEST_TEMPLATE.md` 填写改动动机、验证命令与结果、兼容性及风险说明。

## 5. 许可证

向本仓库提交的任何贡献均默认按照根目录 [LICENSE](LICENSE) 中的 **Apache-2.0** 协议授权。
