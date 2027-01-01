import assert from 'node:assert/strict';
import test from 'node:test';
import {
  AGENT_CLIENT_LIST,
  buildAgentSetupGuide,
  TOKEN_PLACEHOLDER,
  type AgentEndpointInfo,
} from './agentSetupGuides.ts';

const POSIX_ENDPOINT: AgentEndpointInfo = {
  host: '127.0.0.1',
  port: 55117,
  base_url: 'http://127.0.0.1:55117',
  mode: 'desktop',
  endpoint_file: '/Users/demo/Library/Application Support/Pensieve/local/agent-endpoint.json',
  bridge_script_path: '/Users/demo/Library/Application Support/Pensieve/local/bin/pensieve_agent.py',
  skill_path: '/Users/demo/Library/Application Support/Pensieve/local/bin/claude-skill/SKILL.md',
  python_command: '/opt/venv/bin/python',
  mcp_command_template: 'claude mcp add pensieve ...',
};

const WIN_ENDPOINT: AgentEndpointInfo = {
  host: '127.0.0.1',
  port: 55117,
  base_url: 'http://127.0.0.1:55117',
  mode: 'desktop',
  endpoint_file: 'C:\\Users\\Alice Smith\\AppData\\Roaming\\Pensieve\\local\\agent-endpoint.json',
  bridge_script_path: 'C:\\Users\\Alice Smith\\AppData\\Roaming\\Pensieve\\local\\bin\\pensieve_agent.py',
  skill_path: 'C:\\Users\\Alice Smith\\AppData\\Roaming\\Pensieve\\local\\bin\\claude-skill\\SKILL.md',
  python_command: 'C:\\Program Files\\Python312\\python.exe',
  mcp_command_template: 'claude mcp add pensieve ...',
};

test('generates valid commands, JSON/TOML snippets, and reference prompts for all clients', () => {
  assert.deepEqual(
    AGENT_CLIENT_LIST.map((item) => item.id),
    ['claude_code', 'codex', 'zcode', 'generic_mcp'],
  );

  const claude = buildAgentSetupGuide({
    clientId: 'claude_code',
    endpoint: POSIX_ENDPOINT,
    rawToken: 'psv_live_token_123',
    scopes: ['read', 'write', 'ai', 'screen'],
  });
  assert.equal(claude.hasLiveToken, true);
  assert.match(claude.primarySnippet, /^claude mcp add pensieve -s user /);
  assert.match(claude.primarySnippet, /PENSIEVE_AGENT_TOKEN=psv_live_token_123/);
  assert.match(claude.primarySnippet, /PENSIEVE_ENDPOINT_FILE=/);
  assert.match(claude.secondarySnippet, /install-skill$/);
  assert.match(claude.agentPrompt, /当前令牌已开启 `screen` 权限/);

  const codex = buildAgentSetupGuide({
    clientId: 'codex',
    endpoint: POSIX_ENDPOINT,
    rawToken: null,
    scopes: ['read', 'write', 'ai'],
  });
  assert.equal(codex.hasLiveToken, false);
  assert.match(codex.primarySnippet, /^codex mcp add pensieve --env /);
  assert.match(codex.primarySnippet, new RegExp(TOKEN_PLACEHOLDER));
  assert.match(codex.secondarySnippet, /\[mcp_servers\.pensieve\]/);
  assert.match(codex.secondarySnippet, /\[mcp_servers\.pensieve\.env\]/);
  assert.match(codex.agentPrompt, /当前令牌未开启 `screen` 权限/);

  for (const clientId of ['zcode', 'generic_mcp'] as const) {
    const guide = buildAgentSetupGuide({
      clientId,
      endpoint: POSIX_ENDPOINT,
      rawToken: 'psv_live_token_456',
      scopes: ['read', 'write'],
    });
    const parsed = JSON.parse(guide.primarySnippet) as {
      mcpServers: {
        pensieve: {
          command: string;
          args: string[];
          env: Record<string, string>;
        };
      };
    };
    assert.equal(parsed.mcpServers.pensieve.command, POSIX_ENDPOINT.python_command);
    assert.deepEqual(parsed.mcpServers.pensieve.args, [POSIX_ENDPOINT.bridge_script_path, 'mcp']);
    assert.equal(parsed.mcpServers.pensieve.env.PENSIEVE_AGENT_TOKEN, 'psv_live_token_456');
    assert.equal(parsed.mcpServers.pensieve.env.PENSIEVE_ENDPOINT_FILE, POSIX_ENDPOINT.endpoint_file);
    assert.match(guide.secondarySnippet, /doctor$/);
  }
});

test('escapes Windows paths safely in TOML, JSON, and PowerShell doctor commands', () => {
  const codexWin = buildAgentSetupGuide({
    clientId: 'codex',
    endpoint: WIN_ENDPOINT,
    rawToken: 'psv_win_tok',
    scopes: ['read'],
  });
  assert.match(codexWin.secondarySnippet, /C:\\\\Program Files\\\\Python312\\\\python\.exe/);

  const zcodeWin = buildAgentSetupGuide({
    clientId: 'zcode',
    endpoint: WIN_ENDPOINT,
    rawToken: 'psv_win_tok',
    scopes: ['read'],
  });
  const parsed = JSON.parse(zcodeWin.primarySnippet) as {
    mcpServers: { pensieve: { command: string } };
  };
  assert.equal(parsed.mcpServers.pensieve.command, WIN_ENDPOINT.python_command);
  assert.match(zcodeWin.secondarySnippet, /^\$env:PENSIEVE_AGENT_TOKEN=/);
});

test('avoids duplicating standalone Rust binary when python_command equals bridge_script_path', () => {
  const rustCliEndpoint: AgentEndpointInfo = {
    host: '127.0.0.1',
    port: 55117,
    base_url: 'http://127.0.0.1:55117',
    mode: 'desktop',
    endpoint_file: '/Users/demo/Library/Application Support/Pensieve/agent-endpoint.json',
    bridge_script_path: 'pensieve-cli',
    skill_path: '',
    python_command: 'pensieve-cli',
    mcp_command_template: 'pensieve-cli mcp',
  };

  const claude = buildAgentSetupGuide({
    clientId: 'claude_code',
    endpoint: rustCliEndpoint,
    rawToken: 'psv_rust_tok',
    scopes: ['read', 'write'],
  });
  assert.match(claude.primarySnippet, /-- pensieve-cli mcp$/);
  assert.doesNotMatch(claude.primarySnippet, /pensieve-cli pensieve-cli/);
  assert.equal(claude.secondarySnippet, 'pensieve-cli install-skill');

  const codex = buildAgentSetupGuide({
    clientId: 'codex',
    endpoint: rustCliEndpoint,
    rawToken: 'psv_rust_tok',
    scopes: ['read'],
  });
  assert.match(codex.primarySnippet, /-- pensieve-cli mcp$/);
  assert.match(codex.secondarySnippet, /command = "pensieve-cli"/);
  assert.match(codex.secondarySnippet, /args = \["mcp"\]/);

  const zcode = buildAgentSetupGuide({
    clientId: 'zcode',
    endpoint: rustCliEndpoint,
    rawToken: 'psv_rust_tok',
    scopes: ['read'],
  });
  const parsed = JSON.parse(zcode.primarySnippet) as {
    mcpServers: { pensieve: { command: string; args: string[] } };
  };
  assert.equal(parsed.mcpServers.pensieve.command, 'pensieve-cli');
  assert.deepEqual(parsed.mcpServers.pensieve.args, ['mcp']);
  assert.match(zcode.secondarySnippet, /pensieve-cli doctor$/);
  assert.doesNotMatch(zcode.secondarySnippet, /pensieve-cli pensieve-cli/);
});
