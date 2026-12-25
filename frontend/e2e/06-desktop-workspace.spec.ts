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
  await expect(dialog.getByRole('status')).toHaveText('没有找到匹配的卡片、画板、日记或资料');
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

test('侧栏收起与展开共用顶栏固定位置切换按钮，具备双层定宽视差过渡与减弱动态瞬切降级', async ({ page }) => {
  const titlebar = page.locator('.desktop-titlebar');
  const breadcrumb = titlebar.locator('.desktop-breadcrumb');
  const sidebar = page.locator('#desktop-sidebar');
  const sidebarInner = sidebar.locator('.desktop-sidebar-inner');

  await expect(sidebar).toHaveAttribute('data-state', 'expanded');
  await expect(sidebar.getByRole('button', { name: /侧栏/ })).toHaveCount(0);
  await expect.poll(async () => (await sidebar.boundingBox())?.width ?? 0).toBe(224);

  const collapseBtn = titlebar.getByRole('button', { name: '收起侧栏' });
  await expect(collapseBtn).toHaveAttribute('aria-expanded', 'true');
  const beforeBtnBox = await collapseBtn.boundingBox();
  const beforeCrumbBox = await breadcrumb.boundingBox();
  expect(beforeBtnBox).not.toBeNull();
  expect(beforeCrumbBox).not.toBeNull();

  // 点击顶栏收起按钮：内层舞台保持 224px 定宽不折行，外壳平滑收拢至 0px 并切换为 collapsed + hidden
  await collapseBtn.click();
  await expect(page.getByRole('complementary', { name: '工作区侧栏' })).toHaveCount(0);
  await expect(sidebarInner).toHaveCSS('width', '224px');
  await expect(sidebar).toHaveAttribute('data-state', 'collapsed');
  await expect(sidebar).toHaveCSS('visibility', 'hidden');
  await expect.poll(async () => (await sidebar.boundingBox())?.width ?? -1).toBe(0);

  // 同一枚顶栏切换按钮原地变为「展开侧栏」，按钮与面包屑坐标零位移，无需跨区域移动鼠标即可再次点击展开
  const expandBtn = titlebar.getByRole('button', { name: '展开侧栏' });
  await expect(expandBtn).toBeVisible();
  await expect(expandBtn).toHaveAttribute('aria-expanded', 'false');
  const afterBtnBox = await expandBtn.boundingBox();
  const afterCrumbBox = await breadcrumb.boundingBox();
  expect(afterBtnBox?.x).toBe(beforeBtnBox?.x);
  expect(afterBtnBox?.y).toBe(beforeBtnBox?.y);
  expect(afterCrumbBox?.x).toBe(beforeCrumbBox?.x);

  await expandBtn.click();
  await expect(sidebar).toHaveAttribute('data-state', 'expanded');
  await expect(page.getByRole('complementary', { name: '工作区侧栏' })).toBeVisible();
  await expect(titlebar.getByRole('button', { name: '收起侧栏' })).toHaveAttribute('aria-expanded', 'true');
  await expect.poll(async () => Math.round((await sidebar.boundingBox())?.width ?? 0)).toBe(224);

  // prefers-reduced-motion: reduce 下零延迟瞬切收起与展开
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.keyboard.press('Control+b');
  await expect(sidebar).toHaveAttribute('data-state', 'collapsed');
  await expect(sidebar).toHaveCSS('visibility', 'hidden');
  await page.keyboard.press('Control+b');
  await expect(sidebar).toHaveAttribute('data-state', 'expanded');
  await expect(sidebar).toHaveCSS('visibility', 'visible');
});

test('侧栏一体化记录行支持画布与日期日记归档恢复、仅撤回来源及永久清除', async ({ page }) => {
  type MockDiary = {
    id: string;
    diary_date: string;
    content_preview: string;
    chars: number;
    last_extracted_at: string | null;
    extracted_count: number;
    created_at: string;
    updated_at: string;
    version: number;
    withdrawn?: boolean;
    archived_at?: string | null;
  };
  type MockBoard = {
    board_id: string;
    title: string;
    preview: string;
    node_count: number;
    archived_at: string | null;
    created_at: string;
    updated_at: string;
  };

  let diaryRows: MockDiary[] = [
    {
      id: 'diary-20261218',
      diary_date: '2026-12-18',
      content_preview: '今日研究记录',
      chars: 6,
      last_extracted_at: null,
      extracted_count: 0,
      created_at: '2026-12-18T10:00:00+08:00',
      updated_at: '2026-12-18T10:15:00+08:00',
      version: 1,
      withdrawn: false,
      archived_at: null,
    },
    {
      id: 'diary-20261217',
      diary_date: '2026-12-17',
      content_preview: '昨日复盘记录',
      chars: 6,
      last_extracted_at: null,
      extracted_count: 0,
      created_at: '2026-12-17T10:00:00+08:00',
      updated_at: '2026-12-17T10:15:00+08:00',
      version: 1,
      withdrawn: false,
      archived_at: null,
    },
  ];
  let boardRows: MockBoard[] = [
    {
      board_id: 'board-demo0001',
      title: '未命名思考画板',
      preview: '画板草稿',
      node_count: 5,
      archived_at: null,
      created_at: '2026-12-18T11:00:00+08:00',
      updated_at: '2026-12-18T11:05:00+08:00',
    },
  ];

  await page.route('**/api/diaries', (route) => route.fulfill({ json: { diaries: diaryRows } }));
  await page.route('**/api/thinking/boards', (route) => route.fulfill({ json: { boards: boardRows } }));
  await page.route('**/api/thinking/boards/board-demo0001', async (route) => {
    const method = route.request().method();
    if (method === 'PUT') {
      const payload = route.request().postDataJSON() as { archived?: boolean };
      boardRows = boardRows.map((b) =>
        b.board_id === 'board-demo0001'
          ? { ...b, archived_at: payload.archived ? '2026-12-18T12:00:00+08:00' : null }
          : b,
      );
      await route.fulfill({
        json: { ...boardRows[0], body: '导图草稿', mood: null, energy: null },
      });
      return;
    }
    if (method === 'DELETE') {
      boardRows = [];
      await route.fulfill({ json: { board_id: 'board-demo0001', deleted: true } });
      return;
    }
    await route.fulfill({ json: { ...boardRows[0], body: '导图草稿', mood: null, energy: null } });
  });
  await page.route('**/api/diaries/*/state', async (route) => {
    const url = route.request().url();
    const id = url.split('/api/diaries/')[1]?.split('/state')[0] ?? '';
    const payload = route.request().postDataJSON() as { archived?: boolean };
    const archivedAt = payload.archived ? '2026-12-18T12:01:00+08:00' : null;
    diaryRows = diaryRows.map((d) => (d.id === id ? { ...d, archived_at: archivedAt } : d));
    await route.fulfill({
      json: { diary_id: id, mood: null, energy: null, archived_at: archivedAt, updated_at: '2026-12-18T12:01:00+08:00' },
    });
  });
  await page.route('**/api/diaries/*/withdraw', async (route) => {
    const id = route.request().url().split('/api/diaries/')[1]?.split('/withdraw')[0] ?? '';
    diaryRows = diaryRows.map((d) => (d.id === id ? { ...d, withdrawn: true, version: d.version + 1 } : d));
    await route.fulfill({ json: { ok: true, diary_id: id, affected_items: 1 } });
  });
  await page.route('**/api/diaries/*/purge', async (route) => {
    const id = route.request().url().split('/api/diaries/')[1]?.split('/purge')[0] ?? '';
    diaryRows = diaryRows.filter((d) => d.id !== id);
    await route.fulfill({ json: { ok: true, scope: 'all', affected_items: 1 } });
  });

  await page.goto('/write?date=2026-12-18');
  const recents = page.getByRole('region', { name: '最近记录' });
  await expect(recents.getByRole('link', { name: '未命名思考画板', exact: true })).toBeVisible();
  await expect(recents.getByRole('link', { name: '2026-12-18', exact: true })).toBeVisible();
  await expect(recents.getByRole('link', { name: '2026-12-17', exact: true })).toBeVisible();

  // 0. 鼠标悬浮记录行与按钮时，即时呈现按钮功能提示气泡与内联功能文字
  await recents.getByRole('link', { name: '未命名思考画板', exact: true }).hover();
  const archiveBoardBtn = recents.getByRole('button', { name: '归档思考画板 未命名思考画板' });
  await archiveBoardBtn.hover();
  await expect(page.getByRole('tooltip')).toContainText('归档此思考画板');
  await expect(archiveBoardBtn.locator('.desktop-record-action-label')).toHaveText('归档');

  // 1. 一键归档思考画板并从「已归档」展开恢复
  await archiveBoardBtn.click();
  await expect(recents.getByRole('link', { name: '未命名思考画板', exact: true })).toHaveCount(0);
  const archivedRegion = page.getByRole('region', { name: '已归档记录' });
  await archivedRegion.getByRole('button', { name: /^已归档/ }).click();
  await expect(archivedRegion.getByRole('link', { name: '未命名思考画板', exact: true })).toBeVisible();
  await archivedRegion.getByRole('button', { name: '取消归档思考画板 未命名思考画板' }).click({ force: true });
  await expect(recents.getByRole('link', { name: '未命名思考画板', exact: true })).toBeVisible();

  // 2. 日期日记弹窗支持次级选项「仅撤回来源」
  await recents.getByRole('button', { name: '清除日记 2026-12-17' }).click({ force: true });
  const diaryDialog = page.getByRole('dialog', { name: '处理日记 2026-12-17？' });
  await expect(diaryDialog).toBeVisible();
  await diaryDialog.getByRole('button', { name: '仅撤回来源' }).click();
  await expect(diaryDialog).not.toBeVisible();
  await expect(recents.getByLabel('已撤回来源')).toHaveText('已撤回');

  // 3. 日期日记永久清除后立即从侧栏消失，不自动复活
  await recents.getByRole('button', { name: '清除日记 2026-12-18' }).click({ force: true });
  const purgeDialog = page.getByRole('dialog', { name: '处理日记 2026-12-18？' });
  await purgeDialog.getByRole('button', { name: '确认永久清除' }).click();
  await expect(recents.getByRole('link', { name: '2026-12-18', exact: true })).toHaveCount(0);
});
