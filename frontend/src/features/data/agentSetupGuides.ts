export type AgentScope = 'read' | 'write' | 'ai' | 'screen';

export type AgentClientId = 'claude_code' | 'codex' | 'zcode' | 'generic_mcp';

export type SetupGuideMode = 'command' | 'prompt';

export interface AgentEndpointInfo {
  host: string;
  port: number;
  base_url: string;
  mode: string;
  endpoint_file: string;
  bridge_script_path: string;
  skill_path: string;
  python_command: string;
  mcp_command_template: string;
}

export interface AgentClientMeta {
  id: AgentClientId;
  label: string;
  defaultTokenLabel: string;
  tagline: string;
  primaryTitle: string;
  primaryCopyLabel: string;
  secondaryTitle: string;
  secondaryCopyLabel: string;
  configHint: string;
}

export interface GeneratedAgentGuide {
  primarySnippet: string;
  secondarySnippet: string;
  agentPrompt: string;
  hasLiveToken: boolean;
}

export const TOKEN_PLACEHOLDER = '<PENSIEVE_AGENT_TOKEN>';

export const AGENT_CLIENT_MAP: Record<AgentClientId, AgentClientMeta> = {
  claude_code: {
    id: 'claude_code',
    label: 'Claude Code',
    defaultTokenLabel: 'Claude Code',
    tagline: 'Anthropic 官方终端编码 Agent，支持一行 CLI 注册与 Skill 指南安装。',
    primaryTitle: '终端一键挂载命令（Claude Code CLI）',
    primaryCopyLabel: '复制挂载命令',
    secondaryTitle: '可选：安装 Pensieve Skill 操作指南',
    secondaryCopyLabel: '复制安装命令',
    configHint:
      '执行后重启或重载 Claude Code 会话；可追加 `--allow-permissions` 一键将 `mcp__pensieve__*` 写入免重复确认列表。',
  },
  codex: {
    id: 'codex',
    label: 'Codex',
    defaultTokenLabel: 'Codex',
    tagline: 'OpenAI Codex CLI / Desktop，支持 `codex mcp add` 命令或 `config.toml` 配置。',
    primaryTitle: '终端一键挂载命令（Codex CLI）',
    primaryCopyLabel: '复制 Codex 命令',
    secondaryTitle: '或直接写入 ~/.codex/config.toml',
    secondaryCopyLabel: '复制 TOML 配置',
    configHint: 'Codex CLI 与桌面端共用 `~/.codex/config.toml`；所有工具已声明非破坏性本地安全注解，首次批准一次后持续免弹窗。',
  },
  zcode: {
    id: 'zcode',
    label: 'ZCode',
    defaultTokenLabel: 'ZCode',
    tagline: 'ZCode / 兼容标准 `mcpServers` JSON 的 AI 编程助手，支持 stdio MCP 协议。',
    primaryTitle: 'ZCode MCP 配置片段（mcpServers JSON）',
    primaryCopyLabel: '复制 JSON 配置',
    secondaryTitle: '终端连通性与权限自检命令（doctor）',
    secondaryCopyLabel: '复制自检命令',
    configHint: '将下方 JSON 合并到 ZCode 的 MCP 设置文件中，保存后刷新 MCP 服务即可。',
  },
  generic_mcp: {
    id: 'generic_mcp',
    label: 'Antigravity / 通用 MCP',
    defaultTokenLabel: 'Antigravity / MCP',
    tagline: '适用于 Antigravity、Cursor、Windsurf、Cline 等任意支持 stdio 协议的 MCP 客户端。',
    primaryTitle: '标准 MCP 配置片段（mcp_config.json / mcpServers）',
    primaryCopyLabel: '复制标准配置',
    secondaryTitle: '终端连通性与权限自检命令（doctor）',
    secondaryCopyLabel: '复制自检命令',
    configHint:
      '写入客户端的 `mcp_config.json` 后重载服务；在 Antigravity 的 Permission Grants 中添加 `mcp(pensieve_pensieve/*)`（插件）或 `mcp(pensieve/*)` 即可一次授权持续流式生卡。',
  },
};

export const AGENT_CLIENT_LIST: readonly AgentClientMeta[] = [
  AGENT_CLIENT_MAP.claude_code,
  AGENT_CLIENT_MAP.codex,
  AGENT_CLIENT_MAP.zcode,
  AGENT_CLIENT_MAP.generic_mcp,
];

const SCOPE_NAME_MAP: Record<AgentScope, string> = {
  read: '读取（read）',
  write: '写入（write）',
  ai: 'AI 推演（ai）',
  screen: '主窗口截屏（screen）',
};

function isWindowsPath(raw: string): boolean {
  return /^[A-Za-z]:[\\/]/.test(raw) || raw.includes('\\');
}

function quotePosix(value: string): string {
  if (/^[A-Za-z0-9_./:@=-]+$/.test(value)) return value;
  return `'${value.replaceAll("'", "'\\''")}'`;
}

function quoteWin(value: string): string {
  if (/^[A-Za-z0-9_./:@\\=-]+$/.test(value) && !value.includes(' ')) return value;
  return `"${value.replaceAll('"', '\\"')}"`;
}

function quoteArg(value: string, win: boolean): string {
  return win ? quoteWin(value) : quotePosix(value);
}

function escapeTomlString(value: string): string {
  return value.replaceAll('\\', '\\\\').replaceAll('"', '\\"');
}

function resolveCliInvocation(endpoint: AgentEndpointInfo): {
  command: string;
  scriptArg: string | null;
} {
  const command = endpoint.python_command.trim();
  const script = endpoint.bridge_script_path.trim();
  if (!script || script === command) {
    return { command: command || script, scriptArg: null };
  }
  return { command, scriptArg: script };
}

function buildMcpServersJson(endpoint: AgentEndpointInfo, token: string): string {
  const { command, scriptArg } = resolveCliInvocation(endpoint);
  return JSON.stringify(
    {
      mcpServers: {
        pensieve: {
          command,
          args: scriptArg ? [scriptArg, 'mcp'] : ['mcp'],
          env: {
            PENSIEVE_AGENT_TOKEN: token,
            PENSIEVE_ENDPOINT_FILE: endpoint.endpoint_file,
          },
        },
      },
    },
    null,
    2,
  );
}

function buildCodexToml(endpoint: AgentEndpointInfo, token: string): string {
  const { command, scriptArg } = resolveCliInvocation(endpoint);
  const argsToml = scriptArg
    ? `["${escapeTomlString(scriptArg)}", "mcp"]`
    : '["mcp"]';
  return [
    '[mcp_servers.pensieve]',
    `command = "${escapeTomlString(command)}"`,
    `args = ${argsToml}`,
    '',
    '[mcp_servers.pensieve.env]',
    `PENSIEVE_AGENT_TOKEN = "${escapeTomlString(token)}"`,
    `PENSIEVE_ENDPOINT_FILE = "${escapeTomlString(endpoint.endpoint_file)}"`,
  ].join('\n');
}

function buildDoctorCommand(endpoint: AgentEndpointInfo, token: string, win: boolean): string {
  const { command, scriptArg } = resolveCliInvocation(endpoint);
  const cmdParts = scriptArg
    ? [quoteArg(command, win), quoteArg(scriptArg, win), 'doctor']
    : [quoteArg(command, win), 'doctor'];
  if (win) {
    return [
      `$env:PENSIEVE_AGENT_TOKEN=${quoteWin(token)};`,
      `$env:PENSIEVE_ENDPOINT_FILE=${quoteWin(endpoint.endpoint_file)};`,
      `& ${cmdParts.join(' ')}`,
    ].join(' ');
  }
  return [
    `PENSIEVE_AGENT_TOKEN=${quotePosix(token)}`,
    `PENSIEVE_ENDPOINT_FILE=${quotePosix(endpoint.endpoint_file)}`,
    ...cmdParts,
  ].join(' ');
}

function buildSkillInstallCommand(endpoint: AgentEndpointInfo, win: boolean): string {
  const { command, scriptArg } = resolveCliInvocation(endpoint);
  const cmdParts = scriptArg
    ? [quoteArg(command, win), quoteArg(scriptArg, win), 'install-skill']
    : [quoteArg(command, win), 'install-skill'];
  return win ? `& ${cmdParts.join(' ')}` : cmdParts.join(' ');
}

function buildClaudeCommand(endpoint: AgentEndpointInfo, token: string, win: boolean): string {
  const { command, scriptArg } = resolveCliInvocation(endpoint);
  const cmdParts = scriptArg
    ? [quoteArg(command, win), quoteArg(scriptArg, win), 'mcp']
    : [quoteArg(command, win), 'mcp'];
  const tokArg = quoteArg(`PENSIEVE_AGENT_TOKEN=${token}`, win);
  const epArg = quoteArg(`PENSIEVE_ENDPOINT_FILE=${endpoint.endpoint_file}`, win);
  return `claude mcp add pensieve -s user -e ${tokArg} -e ${epArg} -- ${cmdParts.join(' ')}`;
}

function buildCodexCommand(endpoint: AgentEndpointInfo, token: string, win: boolean): string {
  const { command, scriptArg } = resolveCliInvocation(endpoint);
  const cmdParts = scriptArg
    ? [quoteArg(command, win), quoteArg(scriptArg, win), 'mcp']
    : [quoteArg(command, win), 'mcp'];
  const tokArg = quoteArg(`PENSIEVE_AGENT_TOKEN=${token}`, win);
  const epArg = quoteArg(`PENSIEVE_ENDPOINT_FILE=${endpoint.endpoint_file}`, win);
  return `codex mcp add pensieve --env ${tokArg} --env ${epArg} -- ${cmdParts.join(' ')}`;
}

function buildAgentReferencePrompt(params: {
  clientId: AgentClientId;
  endpoint: AgentEndpointInfo;
  token: string;
  scopes: readonly AgentScope[];
  primarySnippet: string;
  doctorCommand: string;
}): string {
  const { clientId, endpoint, token, scopes, primarySnippet, doctorCommand } = params;
  const meta = AGENT_CLIENT_MAP[clientId];
  const hasScreen = scopes.includes('screen');
  const scopeText = scopes.length > 0
    ? scopes.map((s) => SCOPE_NAME_MAP[s] ?? s).join('、')
    : '读取（read）';
  const snippetLang = clientId === 'zcode' || clientId === 'generic_mcp' ? 'json' : 'bash';
  const tokenNotice = token === TOKEN_PLACEHOLDER
    ? '（请先将 `<PENSIEVE_AGENT_TOKEN>` 替换为在 Pensieve「数据 → Agent 接入」生成的真实令牌）'
    : '（已填入本机受控令牌，仅限在本机客户端使用，切勿提交到仓库或公开日志）';

  const screenshotRule = hasScreen
    ? '- 视觉快照与截屏：`pensieve_capture_screenshot`。当前令牌已开启 `screen` 权限，支持 `target="window"` 截取当前 Pensieve 桌面主窗口（仅返回 png/jpeg，不自动弹出最小化窗口，不截取模型设置窗），也支持 `target="board"` 导出指定画板矢量图（`format="svg"`，离线可用）或高清位图（`format="png"`）。'
    : '- 画板矢量图与位图快照：`pensieve_capture_screenshot`。当前令牌未开启 `screen` 权限，仅可传 `target="board"` + `board_id` 获取指定画板矢量图（`format="svg"`）或位图（`format="png"`），不要调用 `target="window"`。';

  return [
    `请帮我接入并按以下约定使用本机 Pensieve MCP 服务（目标客户端：${meta.label}）。`,
    '',
    '## 1. 连接与自检',
    `- 端口发现文件：\`${endpoint.endpoint_file}\`（仅监听 127.0.0.1，支持动态清单热更新）`,
    `- 当前授权范围：${scopeText}`,
    `- 令牌说明：${tokenNotice}`,
    '- 如当前环境尚未挂载名为 `pensieve` 的 MCP 服务，请按下方配置完成挂载：',
    '',
    `\`\`\`${snippetLang}`,
    primarySnippet,
    '```',
    '',
    '- 挂载或更新后，可用以下命令校验连通性与权限（输出 `ok: true` 即就绪）：',
    '',
    '```bash',
    doctorCommand,
    '```',
    '',
    '## 2. 一次许可持续生卡与左文右图同步规则',
    '- **一步流式画卡**：在支持右侧栏 MCP App 的宿主（Antigravity / Codex）中，直接调用 `pensieve_open_board` 并传入 `ops`（及可选 `title` / `board_id`），即可在输出左侧回答的同时在右侧栏流式渐进画出卡片，无需先调 `pensieve_push_cards` 再调 `pensieve_open_board`；首次许可后全程复用同一工具免重复弹窗（Antigravity 也可在 Permission Grants 中配置 `mcp(pensieve_pensieve/*)` 或 `mcp(pensieve/*)`，Claude Code 可运行 `allow-permissions` 写入 `mcp__pensieve__*`）。',
    '- **建立上下文**：先调用 `pensieve_get_context` 获取活跃思考画板与模型能力；查看单张画板详情与图谱用 `pensieve_read_board`。',
    '- **写入分流（防静默污染）**：',
    '  - 调研笔记、方案草稿、架构推演 → `pensieve_open_board`（带 `ops` 流式生卡）或 `pensieve_upsert_board`（默认 `mode="append"`） / `pensieve_push_cards`。',
    '  - 外部文章、文档摘录、参考材料 → `pensieve_add_inbox`（自动去重并返回可撤销 `batch_id`）。',
    '  - 用户本人当日经历或随笔 → `pensieve_append_diary`（严禁把外部调研结论伪装成用户个人事实写入日记）。',
    '- **思考图谱 AI**：拆解卡片用 `pensieve_generate_cards`（未要求落库时不传 `persist_board_id`），单卡深化用 `pensieve_diverge_card`，合流总结用 `pensieve_summarize`。',
    screenshotRule,
  ].join('\n');
}

export function buildAgentSetupGuide(params: {
  clientId: AgentClientId;
  endpoint: AgentEndpointInfo;
  rawToken: string | null;
  scopes: readonly AgentScope[];
}): GeneratedAgentGuide {
  const { clientId, endpoint, rawToken, scopes } = params;
  const cleanToken = rawToken && rawToken.trim() ? rawToken.trim() : TOKEN_PLACEHOLDER;
  const hasLiveToken = cleanToken !== TOKEN_PLACEHOLDER;
  const win = isWindowsPath(endpoint.python_command) || isWindowsPath(endpoint.bridge_script_path);
  const doctorCommand = buildDoctorCommand(endpoint, cleanToken, win);

  let primarySnippet: string;
  let secondarySnippet: string;

  if (clientId === 'claude_code') {
    primarySnippet = buildClaudeCommand(endpoint, cleanToken, win);
    secondarySnippet = buildSkillInstallCommand(endpoint, win);
  } else if (clientId === 'codex') {
    primarySnippet = buildCodexCommand(endpoint, cleanToken, win);
    secondarySnippet = buildCodexToml(endpoint, cleanToken);
  } else {
    primarySnippet = buildMcpServersJson(endpoint, cleanToken);
    secondarySnippet = doctorCommand;
  }

  const agentPrompt = buildAgentReferencePrompt({
    clientId,
    endpoint,
    token: cleanToken,
    scopes,
    primarySnippet,
    doctorCommand,
  });

  return {
    primarySnippet,
    secondarySnippet,
    agentPrompt,
    hasLiveToken,
  };
}
