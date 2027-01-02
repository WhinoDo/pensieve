# Pensieve 客户端与桌面端架构指南

Pensieve 开源版聚焦**纯 Rust 跨平台本地优先桌面端（Windows / macOS，Tauri v2）**与**纯 Rust 本地 Web 服务（Axum `pensieve-server` + React）**。

桌面端默认使用**本机 SQLite**，安装后无需远程服务器或另装 Python / Node 即可写作、记录与备份；同时保留连接自托管 Pensieve 服务器的入口。本机数据与服务器数据相互独立，切换位置不会自动合并或覆盖数据。

| 端 | 形态 | 代码位置 | 产物与验证 |
| --- | --- | --- | --- |
| macOS 桌面端 | Tauri v2 + 内置纯 Rust 服务 / SQLite / React | `crates/pensieve-desktop/` | DMG / app.tar.gz（arm64 / x64），GitHub Actions 自动打包 |
| Windows 桌面端 | Tauri v2 + 内置纯 Rust 服务 / SQLite / React | `crates/pensieve-desktop/` | NSIS 安装包（x64），GitHub Actions 自动打包 |
| 本地 / 自托管 Web 服务 | 纯 Rust `pensieve-server` 直服 `frontend/dist` | `crates/pensieve-server/`、`frontend/` | `cargo test --workspace` + `npm run check/build` + Playwright E2E |

> 旧 Electron 宿主壳（原 `clients/desktop/`）已随纯 Rust Tauri v2 主线完成下线；原 FastAPI 后端（`server/`）已进入契约冻结期，仅保留用于 OpenAPI Schema 生成与兼容性对照测试。

---

## 1. 本地 Web 服务模式

```bash
npm ci --prefix frontend
npm run build --prefix frontend      # 构建产物 frontend/dist
export PENSIEVE_AUTH_PASSWORD='change-me'
cargo run --release -p pensieve-server
# 访问 http://127.0.0.1:8095/
```

前端构建产物采用相对路径（`vite base: './'`），部署在根路径或反向代理单级子路径（例如 `/pensieve/`）下均可正常工作，SPA 深链由后端回退到 `index.html`，未知 `/api/*` 请求仍准确返回 404。

---

## 2. 桌面客户端（Windows / macOS，Tauri v2 纯 Rust）

```mermaid
flowchart LR
  UI[本地 React 界面] -->|pensieve://app| Shell[Tauri v2 纯 Rust 宿主]
  Shell -->|进程内 / 127.0.0.1 单次令牌| API[内置 Axum 服务]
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

### 未签名安装包首次打开放行与 SHA-256 校验（macOS / Windows）

Pensieve 开源发行安装包采用 GitHub Actions 透明构建并附带 `SHA256SUMS.txt` 校验清单，暂未附加商业 Apple Developer ID 公证或付费 Windows EV 代码签名证书。**首次安装启动**时若遇到系统安全拦截，可按以下步骤校验并放行（后续通过应用内 Ed25519 签名热更新升级时不会再次触发系统拦截）。

#### 1. 安装前核验 SHA-256 校验值

将下载的安装包与对应 GitHub Release 中的 `SHA256SUMS.txt` 比对哈希值，确认传输完整无篡改：

```bash
# macOS / Linux 终端：计算单个安装包 SHA-256
shasum -a 256 ~/Downloads/Pensieve-*-arm64.dmg

# 或将安装包与 SHA256SUMS.txt 放在同一目录直接批量校验
shasum -a 256 -c SHA256SUMS.txt --ignore-missing
```

```powershell
# Windows PowerShell：计算 NSIS 安装向导 SHA-256
Get-FileHash "$HOME\Downloads\Pensieve-Setup-*-x64.exe" -Algorithm SHA256
```

#### 2. macOS Gatekeeper 首次启动排雷

将 `Pensieve.app` 拖入 `/Applications`（应用程序）目录后，可能出现以下两种 Gatekeeper 提示：

| 常见系统弹窗提示 | 触发原因 | 放行操作步骤 |
| --- | --- | --- |
| **「无法打开“Pensieve”，因为无法验证开发者」** | 浏览器下载附加了 `com.apple.quarantine` 隔离属性且应用未经 Apple 商业公证 | **方式一（访达 / 系统设置）**：在「访达 → 应用程序」中**按住 `Control` 或右键点击 `Pensieve.app` → 打开**；在 macOS 15 Sequoia 及更新系统上，打开 **系统设置 → 隐私与安全性**，滑至底部点击 **仍要打开（Open Anyway）** 并验证系统密码或 Touch ID。<br>**方式二（终端一键放行）**：运行下方 `xattr -cr` 命令。 |
| **「“Pensieve”已损坏，无法打开。你应该将它移到废纸篓」** | 并非镜像损坏（可先用 `shasum -a 256` 验证哈希一致），而是 Apple Silicon 对带浏览器隔离标记的未公证应用的默认拦截提示 | 打开「终端（Terminal）」执行：<br>`xattr -cr /Applications/Pensieve.app`<br>清除隔离扩展属性后，直接双击图标即可正常启动。 |

```bash
# macOS 终端一键清除隔离标记（仅首次安装 DMG / ZIP 时需执行一次）
xattr -cr /Applications/Pensieve.app
```

#### 3. Windows Defender SmartScreen 首次安装放行

首次双击运行 `Pensieve-Setup-*-x64.exe` 时，若弹出蓝色 **「Windows 已保护你的电脑（Windows protected your PC）」** 提示窗：

1. 点击弹窗正文下方的 **「更多信息（More info）」** 文字链接；
2. 核对展开的应用文件名为 `Pensieve-Setup-<版本号>-x64.exe`（可配合上方 `Get-FileHash` 核验 SHA-256）；
3. 点击右下角出现的 **「仍要运行（Run anyway）」** 按钮进入安装向导（支持自定义安装目录）。
4. **覆盖升级数据安全**：后续版本覆盖运行安装向导或卸载重装程序本体，均不会清空 `%APPDATA%\Pensieve\local\pensieve.db` 中的本地日记、思考画板与系统加密凭据。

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

密钥仅保存在操作系统原生凭据库（macOS Keychain / Windows Credential Manager）中，`model-config.json` 仅保存非敏感端点元数据，不会回传至渲染进程，也不会包含在应用备份导出中。未保存图形化设置时，自动继承启动环境变量 `PENSIEVE_LLM_*` / `PENSIEVE_DECISION_*` / `PENSIEVE_DEEP_LLM_*`。

### 开发运行与跨平台打包

需要 **Rust 1.85+（Cargo）** 与 **Node.js 22.19+**（Windows 需安装 Visual Studio C++ Build Tools 与 WebView2，macOS 需安装 Xcode Command Line Tools）。安装包由 `.github/workflows/desktop.yml` 自动跨平台构建并附带 `SHA256SUMS.txt` 与 Cloudflare R2 镜像清单。

```bash
# 构建前端与 MCP App 静态资源
npm ci --prefix frontend
npm run build --prefix frontend
npm run build:mcp-app --prefix frontend

# 本地编译并启动纯 Rust Tauri v2 桌面端
cargo run -p pensieve-desktop

# 打包当前系统安装包（DMG / NSIS EXE + Tauri Updater 签名产物）
npx @tauri-apps/cli@2 build --config crates/pensieve-desktop/tauri.conf.json
```

子窗页面资产（`model-settings.html`、`first-run.html`、`provider-presets.js` 等）与 Ed25519 公钥（`hot-update-public.pem`）统一收口在 `crates/pensieve-desktop/assets/`，图标母版与多分辨率图标位于 `crates/pensieve-desktop/icons/`（可通过 `python tools/build_icons.py` 确定性重新生成）。构建流程绝不打包 `.env`、个人日记或数据库文件。

### 版本检查与更新分发

- 桌面端内置 Cloudflare 镜像（`pensieve-download-manifest/1`）与 GitHub Releases 双源更新检查器，并在 `crates/pensieve-desktop/src/updater_crypto.rs` 中保留 Ed25519 SPKI 清单验签能力（公钥位于 `crates/pensieve-desktop/assets/hot-update-public.pem`，与 `tauri.conf.json` 中的 `plugins.updater.pubkey` 对应同一 32 字节原始 Ed25519 公钥）。
- 推送 `vX.Y.Z` Git Tag 后，`.github/workflows/desktop.yml` 会自动构建三端安装包、生成 `SHA256SUMS.txt` 与 `latest.json` 下载清单（`tools/publish_download_manifest.py`）并发布至 GitHub Releases 与镜像源。

### 桌面端自动化验证

```bash
cargo clippy --workspace --all-targets -- -D warnings
cargo test -p pensieve-desktop
node tests/test-desktop-subwindows.mjs
cargo build --release -p pensieve-desktop
PENSIEVE_DESKTOP_BIN=target/release/pensieve-desktop .venv/bin/python -m pytest tests/test_rust_phase4_desktop.py -q
# 隔离临时数据目录实机冒烟（不触碰本机真实数据）
PENSIEVE_SMOKE=1 PENSIEVE_MOCK_KEYCHAIN=1 PENSIEVE_USER_DATA=/tmp/pensieve-smoke ./target/release/pensieve-desktop
```
