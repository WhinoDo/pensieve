# Pensieve 客户端与桌面端架构指南

Pensieve 开源版聚焦**跨平台本地优先桌面端（Windows / macOS，Electron）**与**本地 Web 服务（FastAPI + React）**。

桌面端默认使用**本机 SQLite**，安装后无需远程服务器或另装 Python / Node 即可写作、记录与备份；同时保留连接自托管 Pensieve 服务器的入口。本机数据与服务器数据相互独立，切换位置不会自动合并或覆盖数据。

| 端 | 形态 | 代码位置 | 产物与验证 |
| --- | --- | --- | --- |
| macOS 桌面端 | Electron + 内置 FastAPI / React / Pi 运行时 | `clients/desktop/` | DMG / ZIP（arm64 / x64），支持 GitHub Actions 自动打包 |
| Windows 桌面端 | Electron + 内置 FastAPI / React / Pi 运行时 | `clients/desktop/` | NSIS 安装包（x64），支持 GitHub Actions 自动打包 |
| 本地 / 自托管 Web 服务 | FastAPI 直服 `frontend/dist` | `server/`、`frontend/` | `pytest` + `npm run check/build` + Playwright E2E |

---

## 1. 本地 Web 服务模式

```bash
npm ci --prefix frontend
npm run build --prefix frontend      # 构建产物 frontend/dist
export PENSIEVE_AUTH_PASSWORD='change-me'
.venv/bin/python -m server.main
# 访问 http://127.0.0.1:8095/
```

前端构建产物采用相对路径（`vite base: './'`），部署在根路径或反向代理单级子路径（例如 `/pensieve/`）下均可正常工作，SPA 深链由后端回退到 `index.html`，未知 `/api/*` 请求仍准确返回 404。

---

## 2. 桌面客户端（Windows / macOS，Electron）

```mermaid
flowchart LR
  UI[本地 React 界面] -->|pensieve://app| Main[Electron 主进程]
  Main -->|单次启动令牌 / 127.0.0.1| API[内置 FastAPI]
  API --> DB[(本机 SQLite)]
  API -->|本地 SGLang 或外部 API| AI[推理端点]
```

### 核心特性

- **开箱即用**：首次安装直接打开本机数据，无需登录或配置远程服务。
- **双模式切换**：文件菜单 →「选择本机或服务器…」（`Cmd/Ctrl+U`），本地与服务器模式采用隔离会话分区。
- **工作区与实时思考图谱**：采用全画布实时思考图谱舞台搭配可自由停靠/折叠的悬浮写作舱（`Cmd/Ctrl+\` 展开或收起悬浮输入框），支持紧凑顶栏、可收起侧栏（`Cmd/Ctrl+B`）、新建独立思考画板（`Cmd/Ctrl+Shift+N`）、专注模式（`Cmd/Ctrl+Shift+F`）、跨日记与思考画板快速搜索（`Cmd/Ctrl+K`）以及深浅主题。
- **资料收件箱与多格式导入**：离线解析 Markdown / TXT / CSV / TSV / Excel (`.xlsx`) / Word (`.docx`) 与文字 PDF，预览勾选、精确去重与批次撤销；同时支持个人数据集 `personal-dataset/1` JSONL 导入。
- **完整备份与空库恢复**：当前数据库迁移支持 `1–25`（迁移 25 新增非备份 `agent_tokens` 表），完整备份支持 `v16`（向前兼容恢复 `v2–v15`）。请始终使用应用内备份功能，切勿在应用运行时直接拷贝 SQLite 文件。
- **外部 AI Agent 接入（MCP / CLI）**：在「数据 → Agent 接入」签发本机受控 Bearer 令牌后，Claude Code 等 Agent 可经 `agent-endpoint.json` 自动发现端口并调用 `/api/agent/v1/*`（详见 [agent-integration.md](agent-integration.md)）。

### 本机数据存储位置

| 系统 | 默认目录 |
| --- | --- |
| macOS | `~/Library/Application Support/Pensieve/local/pensieve.db` |
| Windows | `%APPDATA%\Pensieve\local\pensieve.db` |

本地 API 仅监听 `127.0.0.1` 随机空闲端口。主进程持有每次启动新生成的令牌，渲染进程不持有令牌或 Node 权限；固定 `pensieve://app` 来源使本地草稿不受端口变化影响。

### 模型配置与安全存储

文件菜单 →「模型设置…」（`Cmd/Ctrl+,`）支持配置：
1. **主生成模型端点**（如本地 SGLang `http://127.0.0.1:30000/v1` 或任意 OpenAI 兼容服务）；
2. **决策门控端点**（如本地 SGLang `http://127.0.0.1:30001`）；
3. **可选广域深推端点**（仅在前端显式触发深度发散时使用，未配置或断网时自动回退本地主模型）。

密钥经 Electron `safeStorage`（macOS Keychain / Windows DPAPI）系统加密后保存在 `model-config.json`，不会回传至渲染进程，也不会包含在应用备份导出中。未保存图形化设置时，自动继承启动环境变量 `PENSIEVE_LLM_*` / `PENSIEVE_DECISION_*` / `PENSIEVE_DEEP_LLM_*`。

### 开发运行与跨平台打包

需要 **Python 3.12+** 与 **Node.js 22.19+**，且二者 CPU 架构必须一致。PyInstaller 打包依赖宿主平台与架构，需在对应系统构建目标安装包（或使用 `.github/workflows/desktop.yml` 在 CI 构建）。

```bash
# 安装构建与运行依赖
python -m pip install -r requirements.txt -r clients/desktop/requirements-build.txt
npm ci --prefix clients/desktop
npm ci --prefix agent-runtime
npm ci --prefix frontend
npm run build --prefix frontend

# 本地开发模式启动桌面端
npm start --prefix clients/desktop

# 打包当前系统安装包
npm run dist:mac --prefix clients/desktop   # macOS: DMG + ZIP
npm run dist:win --prefix clients/desktop   # Windows: NSIS EXE
# 仅生成解压可运行目录
npm run pack --prefix clients/desktop
```

构建脚本 `tools/build_desktop.py` 会按组件计算源码指纹并增量缓存（清单位于 `clients/desktop/resources/.build-manifest.json`），绝不打包 `.env`、个人日记或数据库文件。本地未签名试包可设置 `CSC_IDENTITY_AUTO_DISCOVERY=false`。

### 签名资源层热更新与本地推送

桌面客户端内置基于 **Ed25519 数字签名 + SHA-256 完整性校验** 的资源层热更新引擎（`clients/desktop/hot-update.js`）：
- **客户端体验**：已安装兼容宿主壳的用户可在工作区侧栏左下角点击「检查更新」，或在新版发布后直接点击顶栏/侧栏的「热更新」按钮；客户端后台流式下载资源包、验签并沙箱解压至 `userData/hot-updates/`，随后热重启内置本地服务并刷新页面，无需挂载 DMG 或运行安装向导。
- **自动回退与自愈**：当新版修改了 Electron 宿主主进程（超过清单的 `minShellVersion` 或 `shellAbi`）或未附带签名清单时，页面按钮自动回退为引导下载完整安装包；若热更新服务启动异常，主进程自动回滚至上一有效版本或内置资源。

```bash
# 1. 初始化 Ed25519 密钥对（公钥入库 clients/desktop/hot-update-public.pem，私钥仅存 .local/hot-update-private.pem）
.venv/bin/python tools/hot_update.py keygen

# 2. （一次性）将私钥写入 GitHub Actions Secrets，启用 Tag 发布自动签发全平台热更新包
gh secret set PENSIEVE_HOT_UPDATE_PRIVATE_KEY < .local/hot-update-private.pem

# 3A. 本地极速推送跨平台轻量热更新（仅前端/Agent 运行时/种子数据改动，免编译后端，Mac + Windows 通用）
.venv/bin/python tools/hot_update.py publish-local --version 0.2.5

# 3B. 含 Python 后端改动的全平台发布：修改版本号后推送 Git Tag，由 CI 自动构建三端安装包与签名热更新包
git tag v0.2.5 && git push origin main --tags
```

### 桌面端自动化验证

```bash
npm test --prefix clients/desktop
.venv/bin/python -m pytest tests/test_desktop.py tests/test_desktop_build.py
node clients/desktop/test/smoke.cjs
# 验收已打包成品可指定可执行文件路径：
# PENSIEVE_DESKTOP_EXECUTABLE=/abs/path/to/Pensieve node clients/desktop/test/smoke.cjs
```
