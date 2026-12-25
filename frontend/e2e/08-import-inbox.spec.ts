import { expect, test } from '@playwright/test';
import { mkdtemp, mkdir, rm, writeFile, utimes } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const personal = (id: string, logical = id, version = 1, statement = id) => ({
  schema_version: 'personal-dataset/1', id, logical_id: logical, item_version: version, owner_id: 'pensieve',
  kind: 'fact', payload: { statement }, display_text: statement, statement_type: 'explicit_statement',
  evidence: [{ block: '内容', quote: statement }], review_status: 'approved', memory_eligible: false, export_eligible: true,
});

test('资料先预览再收集、重复不选、原文纯文本展示和两步批次撤销', async ({ page }) => {
  const text = '导入原文🙂\n<script>window.inboxScriptExecuted=true</script>\n保留每一行。';
  const utf16 = Buffer.concat([Buffer.from([0xff, 0xfe]), Buffer.from('UTF-16 资料：第二份原文。', 'utf16le')]);
  await page.goto('/inbox');
  await expect(page.getByRole('heading', { name: '资料库', exact: true })).toBeVisible();
  let applied = 0;
  page.on('request', request => { if (request.url().endsWith('/api/inbox/apply')) applied++; });
  await page.getByLabel('选择资料文件', { exact: true }).setInputFiles([
    { name: '旅行.md', mimeType: 'text/markdown', buffer: Buffer.from(text) },
    { name: '旅行副本.txt', mimeType: 'text/plain', buffer: Buffer.from(text) },
    { name: '第二份.markdown', mimeType: 'text/plain', buffer: utf16 },
  ]);
  await expect(page.getByRole('region', { name: '待导入资料' })).toContainText('待导入 · 3 条');
  await page.getByRole('button', { name: '预览资料', exact: true }).click();
  const preview = page.getByRole('region', { name: '资料导入预览' });
  await expect(preview).toContainText('新增 2 · 重复 1 · 无效 0');
  await expect(preview.getByRole('checkbox', { name: '选择资料 旅行副本', exact: true })).not.toBeChecked();
  await expect(preview.getByRole('checkbox', { name: '选择资料 旅行副本', exact: true })).toBeDisabled();
  expect(applied).toBe(0);
  await page.getByRole('button', { name: '查看原文 旅行', exact: true }).click();
  const original = page.getByRole('dialog', { name: '原文 · 旅行', exact: true });
  await expect(original.locator('pre')).toHaveText(text);
  expect(await page.evaluate(() => 'inboxScriptExecuted' in window)).toBe(false);
  await expect(original.locator('script')).toHaveCount(0);
  await page.keyboard.press('Escape');
  await expect(page.getByRole('button', { name: '查看原文 旅行', exact: true })).toBeFocused();

  const applying = page.waitForResponse(response => response.url().endsWith('/api/inbox/apply'));
  await page.getByRole('button', { name: '确认收集（2 条）', exact: true }).click();
  const response = await applying;
  expect(response.request().postDataJSON().accept_indices).toEqual([0, 2]);
  const result = await response.json();
  await expect(page.getByRole('button', { name: '打开原文 旅行', exact: true })).toBeVisible();
  await page.getByRole('button', { name: '打开原文 第二份', exact: true }).click();
  await expect(page.getByRole('dialog').locator('pre')).toHaveText('UTF-16 资料：第二份原文。');
  await page.getByRole('button', { name: '关闭对话框', exact: true }).click();
  expect(applied).toBe(1);

  await page.getByLabel('选择资料文件', { exact: true }).setInputFiles({ name: '旅行.md', mimeType: 'text/plain', buffer: Buffer.from(text) });
  await page.getByRole('button', { name: '预览资料', exact: true }).click();
  await expect(preview).toContainText('新增 0 · 重复 1');
  await expect(page.getByRole('button', { name: '确认收集（0 条）' })).toBeDisabled();
  await page.getByRole('button', { name: '清空待导入', exact: true }).click();
  await page.getByRole('button', { name: '保留内容', exact: true }).click();
  await expect(preview).toBeVisible();
  await page.getByRole('button', { name: '清空待导入', exact: true }).click();
  await page.getByRole('button', { name: '确认清空待导入', exact: true }).click();
  await page.getByText(/批次记录 ·/).click();
  await page.getByRole('button', { name: `撤销批次 ${result.batch_id}`, exact: true }).click();
  await expect(page.getByRole('dialog', { name: '撤销这批原文？' })).toContainText('只撤销收件箱原文');
  let state = await (await page.request.get('/api/inbox')).json();
  expect(state.documents.filter((item: { batch_id: string }) => item.batch_id === result.batch_id)).toHaveLength(2);
  await page.getByRole('button', { name: '确认撤销收件箱原文', exact: true }).click();
  await expect(page.getByRole('button', { name: '打开原文 旅行', exact: true })).toHaveCount(0);
  state = await (await page.request.get('/api/inbox')).json();
  expect(state.documents.filter((item: { batch_id: string }) => item.batch_id === result.batch_id)).toHaveLength(0);
  expect(state.batches.find((batch: { id: string }) => batch.id === result.batch_id).undone_at).toBeTruthy();
});

test('文件夹过滤隐藏文件，严格解码保留相对路径和时间，取消与页面切换保留输入', async ({ page }) => {
  const folder = await mkdtemp(join(tmpdir(), 'pensieve-inbox-e2e-'));
  try {
    await mkdir(join(folder, '笔记'));
    await mkdir(join(folder, '.obsidian'));
    await mkdir(join(folder, '.git'));
    await writeFile(join(folder, '笔记', '记录.md'), '文件夹中的正文。');
    await utimes(join(folder, '笔记', '记录.md'), new Date('2025-02-03T04:05:06Z'), new Date('2025-02-03T04:05:06Z'));
    const utf16be = Buffer.from('大端 UTF-16 正文。', 'utf16le').swap16();
    await writeFile(join(folder, '大端.txt'), Buffer.concat([Buffer.from([0xfe, 0xff]), utf16be]));
    await writeFile(join(folder, '.obsidian', '秘密.md'), '不能读取');
    await writeFile(join(folder, '.git', 'config.txt'), '不能读取');
    await writeFile(join(folder, '图片.png'), Buffer.from([0x89, 0x50]));
    await writeFile(join(folder, '坏编码.txt'), Buffer.from([0xc3, 0x28]));
    await writeFile(join(folder, '二进制.txt'), Buffer.from([0x41, 0x00, 0x42]));
    await page.goto('/inbox');
    await page.getByLabel('选择资料文件夹', { exact: true }).setInputFiles(folder);
    await expect(page.getByRole('status').filter({ hasText: '已读取 2 个文件' })).toContainText('忽略 3 个');
    await expect(page.getByRole('status').filter({ hasText: '已读取 2 个文件' })).toContainText('未读取 2 个');
    await page.getByText('查看未读取原因（2）').click();
    await expect(page.getByText(/坏编码.txt.*编码无法识别/)).toBeVisible();
    await expect(page.getByText(/二进制.txt.*二进制或控制字符/)).toBeVisible();
    await page.getByLabel('选择资料文件', { exact: true }).setInputFiles([]);
    await expect(page.getByRole('region', { name: '待导入资料' })).toContainText('待导入 · 2 条');
    const previewing = page.waitForRequest(request => request.url().endsWith('/api/inbox/preview'));
    await page.getByRole('button', { name: '预览资料', exact: true }).click();
    const payload = (await previewing).postDataJSON();
    const nested = payload.documents.find((doc: { title: string }) => doc.title === '记录');
    expect(nested.source_path).toMatch(/\/笔记\/记录.md$/);
    expect(nested.source_modified_at).toBe('2025-02-03T04:05:06.000Z');
    await expect(page.getByRole('region', { name: '资料导入预览' })).toContainText('新增 2');
    await page.getByRole('button', { name: '粘贴文本', exact: true }).click();
    await page.getByRole('textbox', { name: '粘贴正文', exact: true }).fill('这段尚未确认，往返页面要保留。');
    await expect(page.getByRole('region', { name: '资料导入预览' })).toHaveCount(0);
    await page.getByRole('link', { name: '数据', exact: true }).click();
    await page.goBack();
    await expect(page.getByRole('textbox', { name: '粘贴正文', exact: true })).toHaveValue('这段尚未确认，往返页面要保留。');
    await expect(page.getByRole('region', { name: '待导入资料' })).toContainText('待导入 · 2 条');
    await page.setViewportSize({ width: 390, height: 844 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  } finally { await rm(folder, { recursive: true, force: true }); }
});

test('文件大小读取前拒绝，超限粘贴不截断，失败可重试且拖入可预览', async ({ page }) => {
  await page.goto('/inbox');
  await page.evaluate(() => {
    const original = File.prototype.arrayBuffer;
    Object.assign(window, { inboxReadCount: 0 });
    File.prototype.arrayBuffer = function () {
      const state = window as Window & { inboxReadCount: number };
      state.inboxReadCount++;
      return original.call(this);
    };
  });
  await page.getByLabel('选择资料文件', { exact: true }).setInputFiles({
    name: '超大.txt', mimeType: 'text/plain', buffer: Buffer.alloc(4_000_005, 65),
  });
  await expect(page.getByRole('alert')).toContainText('超过 4 MB，未读取');
  expect(await page.evaluate(() => (window as Window & { inboxReadCount: number }).inboxReadCount)).toBe(0);
  await page.getByRole('button', { name: '粘贴文本', exact: true }).click();
  const body = page.getByRole('textbox', { name: '粘贴正文', exact: true });
  const huge = '字'.repeat(1_000_001);
  await body.fill(huge);
  await page.getByRole('button', { name: '加入待导入', exact: true }).click();
  await expect(page.getByRole('alert')).toContainText('最多 100 万字');
  expect((await body.inputValue()).length).toBe(huge.length);
  await body.fill('');
  const dataTransfer = await page.evaluateHandle(() => {
    const transfer = new DataTransfer();
    transfer.items.add(new File(['拖入的原文。'], '拖入.md', { type: 'text/markdown', lastModified: 1700000000000 }));
    return transfer;
  });
  await page.locator('.inbox-dropzone').dispatchEvent('drop', { dataTransfer });
  await expect(page.getByRole('region', { name: '待导入资料' })).toContainText('拖入');
  await page.route('**/api/inbox/preview', route => route.abort());
  await page.getByRole('button', { name: '预览资料', exact: true }).click();
  await expect(page.getByRole('alert')).toContainText('连接失败');
  await expect(page.getByRole('region', { name: '待导入资料' })).toContainText('拖入');
  await page.unroute('**/api/inbox/preview');
  await page.getByRole('button', { name: '预览资料', exact: true }).click();
  await expect(page.getByRole('region', { name: '资料导入预览' })).toContainText('新增 1');
});

test('JSONL只选择合法新增和新版本，排除批内重复与同ID冲突，修改后重新预览', async ({ page }) => {
  const prefix = 'inbox-jsonl-e2e';
  const base = personal(`${prefix}-base`, `${prefix}-logical`);
  const contentBase = JSON.stringify(base);
  const seededPreview = await (await page.request.post('/api/imports/preview', { data: { content: contentBase, format: 'personal-jsonl' } })).json();
  const seeded = await page.request.post('/api/imports/apply', { data: { content: contentBase, content_hash: seededPreview.content_hash, accept_ids: [base.id] } });
  expect(seeded.ok()).toBe(true);
  const first = personal(`${prefix}-new`);
  const version = personal(`${prefix}-version`, `${prefix}-logical`, 2);
  const conflict = personal(`${prefix}-conflict`);
  const content = [first, first, version, conflict, { ...conflict, payload: { statement: '冲突的另一份正文' } }, { id: `${prefix}-invalid` }]
    .map(item => JSON.stringify(item)).join('\n');
  await page.goto('/more');
  await expect(page.getByRole('heading', { name: '个人数据集 JSONL 导入', exact: true })).toBeVisible();
  await expect(page.getByText(/不会自动批准或用于训练。JSONL 导入不支持资料库批次撤销/)).toBeVisible();
  const editor = page.getByRole('textbox', { name: 'JSONL 内容', exact: true });
  await editor.fill('不是 JSON');
  await page.getByRole('button', { name: '预览 JSONL', exact: true }).click();
  await expect(page.getByRole('alert')).toContainText('JSON 解析失败');
  await expect(editor).toHaveValue('不是 JSON');
  await page.getByLabel('JSONL 文件', { exact: true }).setInputFiles({ name: '个人.jsonl', mimeType: 'application/json', buffer: Buffer.from(content) });
  await page.getByRole('button', { name: '预览 JSONL', exact: true }).click();
  const preview = page.getByRole('region', { name: 'JSONL 预览' });
  await expect(preview).toContainText('新增 1 · 新版本 1 · 重复 1 · 冲突 2 · 无效 1');
  const checks = preview.getByRole('checkbox');
  await expect(checks.nth(0)).toBeChecked();
  await expect(checks.nth(1)).toBeDisabled();
  await expect(checks.nth(1)).not.toBeChecked();
  await expect(checks.nth(2)).toBeChecked();
  await expect(checks.nth(3)).toBeDisabled();
  await expect(checks.nth(4)).toBeDisabled();
  await expect(checks.nth(5)).toBeDisabled();
  await page.getByLabel('JSONL 文件', { exact: true }).setInputFiles([]);
  await expect(editor).toHaveValue(content);
  await editor.fill(`${content}\n`);
  await expect(preview).toHaveCount(0);
  await page.getByRole('button', { name: '预览 JSONL', exact: true }).click();
  await expect(preview).toBeVisible();
  const applying = page.waitForRequest(request => request.url().endsWith('/api/imports/apply'));
  await page.getByRole('button', { name: '确认导入 JSONL（2 条）', exact: true }).click();
  expect((await applying).postDataJSON().accept_ids).toEqual([first.id, version.id]);
  await expect(page.getByRole('status').filter({ hasText: '已导入 2 条，跳过 4 条' })).toBeVisible();
  await expect(editor).toHaveValue(`${content}\n`);
  await page.getByRole('button', { name: '清空 JSONL', exact: true }).click();
  await page.getByRole('button', { name: '保留内容', exact: true }).click();
  await expect(editor).toHaveValue(`${content}\n`);
  await page.getByRole('button', { name: '清空 JSONL', exact: true }).click();
  await page.getByRole('button', { name: '确认清空 JSONL', exact: true }).click();
  await expect(editor).toHaveValue('');
  const items = (await (await page.request.get('/api/items?status=')).json()).items;
  for (const id of [first.id, version.id]) {
    const item = items.find((entry: { id: string }) => entry.id === id);
    expect(item.memory_eligible).toBe(false);
    expect(item.export_eligible).toBe(false);
  }
});

test('只收集勾选项，未勾选原文仍保留且刷新需要确认', async ({ page }) => {
  await page.goto('/inbox');
  await page.getByLabel('选择资料文件', { exact: true }).setInputFiles([
    { name: '本次收集.txt', mimeType: 'text/plain', buffer: Buffer.from('本次确认的独立正文。') },
    { name: '稍后再看.txt', mimeType: 'text/plain', buffer: Buffer.from('暂不收集的独立正文。') },
  ]);
  await page.getByRole('button', { name: '预览资料', exact: true }).click();
  await page.getByRole('checkbox', { name: '选择资料 稍后再看', exact: true }).uncheck();
  await page.getByRole('button', { name: '确认收集（1 条）', exact: true }).click();
  await expect(page.getByRole('region', { name: '待导入资料' })).toContainText('稍后再看');
  await expect(page.getByRole('region', { name: '待导入资料' })).not.toContainText('本次收集');
  const dialog = page.waitForEvent('dialog');
  // A cancelled reload intentionally never reaches "load"; trigger a real browser reload
  // without Playwright's navigation waiter, then verify the native beforeunload prompt.
  await page.evaluate(() => { setTimeout(() => location.reload(), 0); });
  const confirmation = await dialog;
  expect(confirmation.type()).toBe('beforeunload');
  await confirmation.dismiss();
  await expect(page.getByRole('region', { name: '待导入资料' })).toContainText('稍后再看');
});

test('原文弹窗打开时后退不会让写作页失去焦点，返回收件箱仍有草稿', async ({ page }) => {
  await page.goto('/write?date=2026-12-10');
  await expect(page.getByRole('textbox', { name: '日记正文' })).toBeVisible();
  await page.getByRole('link', { name: '资料库', exact: true }).click();
  await page.getByLabel('选择资料文件', { exact: true }).setInputFiles({
    name: '路由往返.txt', mimeType: 'text/plain', buffer: Buffer.from('弹窗打开时，路由切换也应保留这份草稿。'),
  });
  await page.getByRole('button', { name: '预览资料', exact: true }).click();
  await page.getByRole('button', { name: '查看原文 路由往返', exact: true }).click();
  await expect(page.getByRole('dialog', { name: '原文 · 路由往返' })).toBeVisible();
  await page.goBack();
  const editor = page.getByRole('textbox', { name: '日记正文' });
  await expect(editor).toBeVisible();
  await editor.focus();
  await expect(editor).toBeFocused();
  expect(await page.evaluate(() => document.querySelector('dialog:modal') === null)).toBe(true);
  await page.goForward();
  await expect(page.getByRole('region', { name: '资料导入预览' })).toContainText('路由往返');
  await expect(page.getByRole('dialog')).toHaveCount(0);
});

test('资料导入预设旁路模式、服务端长文深层检索命中片段与多选批量切换知识库模式', async ({ page }) => {
  await page.goto('/inbox');
  const deepDoc = `${'首段导语说明文字。'.repeat(35)}\n深水区关键标记：radix_deep_hit_token_77 在长文尾部出现。`;
  await page.getByLabel('选择资料文件', { exact: true }).setInputFiles([
    { name: '前缀缓存长文.md', mimeType: 'text/markdown', buffer: Buffer.from(deepDoc) },
    { name: '副库对账说明.md', mimeType: 'text/markdown', buffer: Buffer.from('独立副库增量对账与分支保护说明。') },
  ]);
  await page.getByRole('button', { name: '预览资料', exact: true }).click();
  const modePicker = page.getByTestId('inbox-import-kb-mode');
  await expect(modePicker).toBeVisible();
  await modePicker.getByRole('button', { name: '仅旁路' }).click();
  await page.getByRole('button', { name: '确认收集（2 条）', exact: true }).click();
  await expect(page.getByRole('button', { name: '打开原文 前缀缓存长文', exact: true })).toBeVisible();

  // 搜索位于 160 字预览之后的深层标识符，验证服务端全文检索返回命中片段
  await page.getByRole('searchbox', { name: '筛选资料' }).fill('radix_deep_hit_token_77');
  await expect(page.locator('.inbox-doc-excerpt').first()).toContainText('全文命中', { timeout: 5000 });
  await expect(page.locator('.inbox-doc-excerpt').first()).toContainText('radix_deep_hit_token_77');
  await page.getByRole('searchbox', { name: '筛选资料' }).fill('');

  // 开启批量模式将收集的资料一次性切换为「停用」
  await page.getByTestId('inbox-batch-toggle-btn').click();
  await page.getByTestId('inbox-batch-select-all').click();
  await page.getByTestId('inbox-batch-set-off').click();
  await expect(page.getByRole('status')).toContainText('已将');
});
