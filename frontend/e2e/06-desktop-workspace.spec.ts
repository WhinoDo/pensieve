import { expect, test } from '@playwright/test';

type WorkspaceTest = { themes: string[]; command: (value: 'search' | 'focus') => void };

test.beforeEach(async ({ page }) => {
  // Exercise the desktop React shell in a headless browser; native IPC is covered by Electron smoke.
  await page.route('**/src/api/base.ts*', async route => {
    const response = await route.fetch();
    const source = await response.text();
    await route.fulfill({ response, body: source.replace(/export const isLocalDesktop = [\s\S]*?;/, 'export const isLocalDesktop = true;') });
  });
  await page.addInitScript(() => {
    localStorage.setItem('pensieve-theme', 'light');
    Object.defineProperty(navigator, 'platform', { value: 'Win32' });
    const themes: string[] = [];
    const listeners = new Set<(value: 'search' | 'focus') => void>();
    Object.assign(window, {
      pensieveWorkspace: {
        setTheme: (theme: string) => themes.push(theme),
        onCommand: (callback: (value: 'search' | 'focus') => void) => { listeners.add(callback); return () => listeners.delete(callback); },
      },
      workspaceTest: { themes, command: (value: 'search' | 'focus') => listeners.forEach(callback => callback(value)) },
    });
  });
  const diaries = Array.from({ length: 24 }, (_, index) => ({
    id: `search-fixture-${index}`, diary_date: `2025-01-${String(index + 1).padStart(2, '0')}`,
    content_preview: index === 0 ? '旅行中的重要决定' : '日常记录', chars: 8,
    last_extracted_at: null, extracted_count: 0, created_at: '', updated_at: '', version: 1,
  }));
  await page.route('**/api/diaries', route => route.fulfill({ json: { diaries } }));
  await page.goto('/write?date=2025-02-01');
  await expect(page.getByRole('textbox', { name: '日记正文' })).toBeVisible();
});

test('桌面搜索覆盖全部摘要、键盘选择、焦点约束与关闭恢复', async ({ page }) => {
  const editor = page.getByRole('textbox', { name: '日记正文' });
  await editor.focus();
  await page.keyboard.press('Control+k');
  const dialog = page.getByRole('dialog', { name: '快速打开日记' });
  const input = dialog.getByRole('combobox');
  await expect(input).toBeFocused();
  await expect(dialog.getByRole('option')).toHaveCount(24);
  await page.keyboard.press('Tab');
  await expect(dialog.getByRole('button', { name: '关闭日记搜索' })).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(input).toBeFocused();
  await page.keyboard.press('Shift+Tab');
  await expect(dialog.getByRole('button', { name: '关闭日记搜索' })).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(dialog).not.toBeVisible();
  await expect(editor).toBeFocused();

  await page.getByRole('button', { name: '搜索日记', exact: true }).click();
  await input.fill('旅行');
  await expect(dialog.getByRole('option')).toHaveCount(1);
  await expect(dialog.getByRole('option')).toContainText('2025-01-01');
  await input.fill('没有这篇日记');
  await expect(dialog.getByRole('status')).toHaveText('没有找到匹配的日记');
  await input.fill('2025-01-2');
  await expect(dialog.getByRole('option')).toHaveCount(5);
  await page.keyboard.press('ArrowDown');
  await expect(dialog.getByRole('option').nth(1)).toHaveAttribute('aria-selected', 'true');
  await page.keyboard.press('Enter');
  await expect(page).toHaveURL(/\/write\?date=2025-01-23$/);
  await expect(dialog).not.toBeVisible();
});

test('桌面命令和专注快捷键可用，Windows主题与桥同步', async ({ page }) => {
  const workspace = page.locator('.desktop-workspace');
  await page.keyboard.press('Control+Shift+f');
  await expect(workspace).toHaveAttribute('data-focused', 'true');
  await page.evaluate(() => (window as Window & { workspaceTest: WorkspaceTest }).workspaceTest.command('focus'));
  await expect(workspace).toHaveAttribute('data-focused', 'false');
  await page.evaluate(() => (window as Window & { workspaceTest: WorkspaceTest }).workspaceTest.command('search'));
  await expect(page.getByRole('dialog', { name: '快速打开日记' })).toBeVisible();
  await page.keyboard.press('Escape');

  await expect(page.locator('.desktop-titlebar')).toHaveCSS('background-color', 'rgb(244, 244, 243)');
  await page.getByRole('button', { name: '当前主题 浅色，点击切换' }).click();
  await expect(page.locator('.desktop-titlebar')).toHaveCSS('background-color', 'rgb(40, 43, 41)');
  await expect.poll(() => page.evaluate(() => (window as Window & { workspaceTest: WorkspaceTest }).workspaceTest.themes.at(-1))).toBe('dark');
  await page.emulateMedia({ colorScheme: 'light' });
  await page.getByRole('button', { name: '当前主题 深色，点击切换' }).click();
  await expect.poll(() => page.evaluate(() => (window as Window & { workspaceTest: WorkspaceTest }).workspaceTest.themes.at(-1))).toBe('light');
  await page.emulateMedia({ colorScheme: 'dark' });
  await expect(page.locator('.desktop-titlebar')).toHaveCSS('background-color', 'rgb(40, 43, 41)');
  await expect.poll(() => page.evaluate(() => (window as Window & { workspaceTest: WorkspaceTest }).workspaceTest.themes.at(-1))).toBe('dark');
});
