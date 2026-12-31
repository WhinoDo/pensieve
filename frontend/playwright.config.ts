import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { defineConfig } from '@playwright/test';
import { AUTH_STATE, E2E_PASSWORD } from './e2e/constants';

const E2E_PLUGIN_DATA =
  process.env.PENSIEVE_PLUGIN_DATA ??
  fs.mkdtempSync(path.join(os.tmpdir(), 'pensieve-e2e-plugin-'));
const E2E_LITE_REGISTRY = path.join(E2E_PLUGIN_DATA, 'lite-stores.json');
process.env.PENSIEVE_PLUGIN_DATA = E2E_PLUGIN_DATA;
process.env.PENSIEVE_LITE_REGISTRY_PATH = E2E_LITE_REGISTRY;

/**
 * E2E：一次性后端（临时 SQLite，:8096）+ Vite dev（:5175，/api 代理到 8096）。
 * 全程不触碰真实 data/pensieve.db；替代手工浏览器验证。
 * 会话通过 setup 项目建立一次（storageState），避免触发登录限流。
 */
const E2E_PORT = 5175;
const API_PORT = 8096;
const E2E_BACKEND = (process.env.PENSIEVE_E2E_BACKEND ?? 'python').trim().toLowerCase();
if (E2E_BACKEND !== 'python' && E2E_BACKEND !== 'rust') {
  throw new Error(`Unsupported PENSIEVE_E2E_BACKEND="${E2E_BACKEND}" (expected "python" or "rust")`);
}
// Python 解释器：默认取 venv（Windows 为 Scripts/），可用 PENSIEVE_E2E_PYTHON 覆盖。
const PYTHON_BIN =
  process.env.PENSIEVE_E2E_PYTHON ??
  (process.platform === 'win32' ? '.venv/Scripts/python.exe' : '.venv/bin/python');

const BACKEND_ENV: Record<string, string> = {
  PENSIEVE_E2E_BACKEND: E2E_BACKEND,
  PENSIEVE_AUTH_PASSWORD: E2E_PASSWORD,
  PENSIEVE_PLUGIN_DATA: E2E_PLUGIN_DATA,
  PENSIEVE_LITE_REGISTRY_PATH: E2E_LITE_REGISTRY,
  ...(E2E_BACKEND === 'rust'
    ? {
        PENSIEVE_THINKING_MOCK: '1',
        PENSIEVE_OFFLINE: '1',
      }
    : {}),
};

export default defineConfig({
  testDir: './e2e',
  timeout: 60_000,
  fullyParallel: false,
  workers: 1,
  reporter: [['list']],
  use: {
    baseURL: `http://127.0.0.1:${E2E_PORT}`,
    trace: 'retain-on-failure',
  },
  projects: [
    {
      name: 'setup',
      testMatch: /auth\.setup\.ts/,
    },
    {
      name: 'auth',
      testMatch: /01-auth\.spec\.ts/,
      dependencies: ['setup'],
    },
    {
      name: 'main',
      // 匹配全部 spec、仅排除 auth 相关文件：新增 spec 自动纳入，避免白名单漏跑。
      testMatch: /.*\.spec\.ts/,
      testIgnore: /auth\.setup\.ts|01-auth\.spec\.ts/,
      dependencies: ['setup'],
      use: { storageState: AUTH_STATE },
    },
  ],
  webServer: [
    {
      command: `${PYTHON_BIN} -m tests.e2e_server`,
      cwd: '..',
      url: `http://127.0.0.1:${API_PORT}/api/health`,
      reuseExistingServer: false,
      timeout: E2E_BACKEND === 'rust' ? 180_000 : 30_000,
      env: BACKEND_ENV,
    },
    {
      command: `npx vite --host 127.0.0.1 --port ${E2E_PORT} --strictPort`,
      url: `http://127.0.0.1:${E2E_PORT}/`,
      reuseExistingServer: false,
      timeout: 30_000,
      env: {
        PENSIEVE_API_TARGET: `http://127.0.0.1:${API_PORT}`,
      },
    },
  ],
});
