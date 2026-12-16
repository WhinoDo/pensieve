import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';
import { expect, test } from '@playwright/test';
import { ModuleKind, transpileModule } from 'typescript';

test('仅内置桌面地址在断网状态下仍可访问 API', () => {
  const source = readFileSync(new URL('../src/api/base.ts', import.meta.url), 'utf8');
  const { outputText } = transpileModule(source, { compilerOptions: { module: ModuleKind.CommonJS } });
  for (const [url, online, local, available] of [
    ['pensieve://app/', false, true, true],
    ['pensieve://app/write', true, true, true],
    ['pensieve://app.evil/', false, false, false],
    ['https://app/', false, false, false],
    ['http://127.0.0.1/', false, false, false],
    ['https://example.com/pensieve/write', true, false, true],
  ] as const) {
    const context = { exports: {} as { isLocalDesktop: boolean; isApiAvailable: () => boolean; appBase: string },
      window: { location: new URL(url) }, navigator: { onLine: online } };
    runInNewContext(outputText, context);
    expect(context.exports.isLocalDesktop, url).toBe(local);
    expect(context.exports.isApiAvailable(), url).toBe(available);
    expect(context.exports.appBase).toBe(url.includes('/pensieve/') ? '/pensieve' : '');
  }
});

test('网页断网仍只暂存正文，恢复联网后才同步', async ({ page }) => {
  const date = '2026-10-20';
  const text = '断网时保留的网页草稿，联网后再同步。';
  await page.goto(`/write?date=${date}`);
  await expect(page.getByRole('status').filter({ hasText: /^已保存$/ })).toBeVisible();
  let writes = 0;
  page.on('request', request => { if (request.method() === 'PUT' && request.url().endsWith('/draft')) writes++; });
  // 仅改变网络状态提示，让 API 保持可达，验证网页不会绕过离线限制。
  await page.evaluate(() => {
    Object.defineProperty(navigator, 'onLine', { configurable: true, get: () => false });
    window.dispatchEvent(new Event('offline'));
  });
  await page.getByRole('textbox', { name: '日记正文' }).fill(text);
  await expect(page.getByRole('status').filter({ hasText: '联网后同步' })).toBeVisible();
  await page.waitForTimeout(1600);
  expect(writes).toBe(0);
  expect((await (await page.request.get(`/api/diaries/today?diary_date=${date}`)).json()).diary).toBeNull();
  await page.addInitScript(() => Object.defineProperty(navigator, 'onLine', { configurable: true, get: () => false }));
  await page.reload();
  await expect(page.getByRole('textbox', { name: '日记正文' })).toHaveValue(text);
  await page.evaluate(() => {
    Object.defineProperty(navigator, 'onLine', { configurable: true, get: () => true });
    window.dispatchEvent(new Event('online'));
  });
  await expect(page.getByRole('status').filter({ hasText: /^已保存$/ })).toBeVisible();
  expect(writes).toBe(1);
  expect((await (await page.request.get(`/api/diaries/today?diary_date=${date}`)).json()).draft.body).toBe(text);
});
