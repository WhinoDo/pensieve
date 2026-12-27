# Pensieve 外部 AI Agent 接入指南（Claude Code / MCP / CLI）

Pensieve 通过 **本地受控 HTTP 插件（`/api/agent/v1/*`） + 零依赖双模桥接器（[pensieve_agent.py](../tools/pensieve_agent.py)）** 向 Claude Code、Cursor、Antigravity 与本地脚本开放以下能力：

- **直接写入**：新建或追加**思考画板**、投递**资料收件箱**（自动哈希去重、可整批撤销）、安全追加**日记草稿**（可选触发**提交整理**生成待审候选）。
- **AI 卡片生成与发散**：复用内置实时思考图谱管线，将自由文本或思考画板拆解为 IBIS **语义卡片**与连线（带原文证据与旁路参考提示），或围绕单张卡片深度发散。
- **AI 内容总结**：对思考画板先做确定性图谱合流（隔离未确认候选与外部文献），再调用内置模型输出结构化执行摘要、核心要点与行动项。

---

## 1. 快速接入 Claude Code

1. 启动 Pensieve 桌面端（或本地 Web 服务）。
2. 打开左侧 **数据 → Agent 接入** 标签页。
3. 填写备注名（如 `Claude Code`），按需勾选权限（`读取` / `写入` / `AI 推演`），点击 **生成新令牌**。
4. 复制一次性生成的命令并在终端执行：

```bash
claude mcp add pensieve -s user -e PENSIEVE_AGENT_TOKEN=psv_xxx -- python3 "/path/to/pensieve_agent.py" mcp
```

5. （可选）安装领域操作指南 Skill 并一键写入 `mcp__pensieve__*` 免重复确认规则（一次授权后持续推卡不再每次弹窗）：

```bash
python3 "/path/to/pensieve_agent.py" install-skill --allow-permissions
```

---

## 2. 安全边界与数据隔离

- **仅限本机回环**：桌面端本地服务仅监听 `127.0.0.1`；运行期间在应用数据目录写入权限为 `0600` 的 `agent-endpoint.json`（仅记录端口、PID 与模式，**不含任何密钥或令牌**），退出时自动清理。
- **严格令牌隔离**：数据库 `agent_tokens` 表仅存储令牌 SHA-256 哈希与展示前缀，**不进入业务完整备份包**。桌面网关层对 `/api/agent/v1/*` 剥离 Cookie 与内部桌面令牌，物理阻断外部令牌访问 `/api/backup`、`/api/agent-tokens` 与其他内部会话接口。
- **个人数据集零静默污染**：外部 Agent 无法跳过人工核对直接写入个人**数据条目**（`personal item`）；触发**提交整理**（`trigger_capture: true`）也仅产出待审**候选**。
- **模型密钥不外泄**：AI 卡片生成与内容总结直接复用 Pensieve 已配置的本地 SGLang 或系统加密保存的模型端点，密钥全程保留在应用进程内存。

---

## 3. MCP 工具与 CLI 命令速查

| 权限 | MCP 工具 | CLI 子命令 | 用途 |
| :--- | :--- | :--- | :--- |
| `read` | `pensieve_get_context` | `context` | 获取运行状态、模型能力、今日日记、画板与收件箱摘要 |
| `read` | `pensieve_read_board` | `read-board <board_id>` | 读取画板正文、最新图谱卡片与参考文献 |
| `write` | `pensieve_upsert_board` | `upsert-board` | 新建画板，或追加/替换画板正文 |
| `write` | `pensieve_attach_reference` | `attach-reference` | 沙箱提取本地 PDF/Office/文本并挂载为画板 `source` 文献源节点 |
| `write` | `pensieve_add_inbox` | `add-inbox` | 一步去重入库资料收件箱（`context` / `sidecar` / `off`） |
| `write` | `pensieve_append_diary` | `append-diary` | 安全追加日记草稿（保留既有采纳片段偏移） |
| `ai`（落库需 `write`） | `pensieve_generate_cards` | `generate-cards` | 同步返回 IBIS 语义卡片、连线、证据切片与旁路提示 |
| `ai`（落库需 `write`） | `pensieve_diverge_card` | `diverge-card` | 围绕指定卡片发散子卡片（5 种模式） |
| `ai`（另存需 `write`） | `pensieve_summarize` | `summarize` | 图谱合流或自由文本结构化总结 |

诊断连通性与权限（输出脱敏，不含令牌明文）：

```bash
PENSIEVE_AGENT_TOKEN=psv_xxx python3 tools/pensieve_agent.py doctor
```

---

## 4. 常见问题排查

- **连接失败**：确认 Pensieve 桌面端或本地 Web 服务正在运行；若使用自定义地址，可显式设置 `PENSIEVE_API_URL=http://127.0.0.1:8095`。
- **HTTP 401**：令牌为空、无效或已被吊销；请在「数据 → Agent 接入」重新签发。
- **HTTP 403**：令牌缺少对应权限（例如仅 `ai` 权限尝试传入 `persist_board_id` 或 `save_to_board_title`）。
- **HTTP 503**：本地 SGLang 或模型端点未启动/未配置；写入类接口（画板、收件箱、日记）仍可正常离线使用。

---

## 5. 右侧栏 MCP App 插件生态（Antigravity / Codex 桌面端）

Pensieve 提供基于 **MCP Apps 标准（SEP-1865，`@modelcontextprotocol/ext-apps`）** 的单文件离线右侧栏思考画板插件（`ui://pensieve/board.html`）：

- **双模自动切换与启动回流**：检测到运行中的 Pensieve 桌面端与 `PENSIEVE_AGENT_TOKEN` 时自动连接主库；未启动桌面端时自动回退至独立 SQLite 副库（`~/.pensieve/plugin-boards.db` 或 `${PLUGIN_DATA}/plugin-boards.db`），并在下次启动 Pensieve 桌面端时自动静默扫描、将新增思考画板、检查点图谱与暂存文献幂等合入主库。
- **内置多格式导入导出**：支持 `.pensieve-board.json`、层级 `.md`、`.xmind`、Obsidian `.canvas`、`.opml`、Mermaid `.mmd`（导出）以及前端矢量 `.svg` / 高清 `.png`（导出）。
- **构建与打包**：

```bash
npm run build:mcp-app --prefix frontend
python3 tools/build_plugins.py
# 一键安装到本机 Antigravity 插件目录：
python3 tools/build_plugins.py --install-antigravity
```

- **新增关键 MCP 工具与流式免重复授权机制**：
  - `pensieve_open_board`：空参打开最近活跃画板（Antigravity 声明 `aux_pane` 与 `global` 入口）；同时支持直接传入可选 `ops` / `title` / `body` / `replace_graph` **一步打开并通过 `ontoolinputpartial` 流式实时渐进画出卡片**（无需先调 `pensieve_push_cards` 再二次调用刷新）。
  - **一次许可持续生卡**：全部工具均声明标准 MCP `annotations`（只读工具 `readOnlyHint: true`，本机沙箱写工具 `destructiveHint: false, openWorldHint: false`）。在 Antigravity 首次弹窗点击 Always Allow（或在 `Settings → Permission Grants` 中添加 `mcp(pensieve_pensieve/*)`）即可全程免重复审批；Claude Code 可执行 `python3 tools/pensieve_agent.py allow-permissions --client claude` 一键写入 `mcp__pensieve__*`。
  - `pensieve_push_cards`：纯后台或 CLI 批量推送 IBIS 语义卡片 `ops`（已打开的右侧栏内置 1s 级修订指纹同步，自动无感长出新卡）。
  - `pensieve_app_*`（`visibility: ["app"]`）：仅右侧栏 UI 调用的画板切换、指纹同步、即时保存与导入导出工具，对大模型隐藏不占上下文且不触发工具审批。
