import { expect, test } from '@playwright/test';
import { mkdtemp, mkdir, readFile, rm, utimes, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const fixtures = resolve(dirname(fileURLToPath(import.meta.url)), '../../tests/fixtures/imports');
type InputDocument = { title: string; content: string; source_path: string; source_modified_at: string };
type SavedDocument = { id: string; batch_id: string };

test('五种真实文档逐个提取，预览前不入库，表格与页码保留并沿用去重撤销', async ({ page }) => {
  await page.goto('/inbox');
  await expect(page.getByText(/会上传到已连接的服务器提取文本/)).toBeVisible();
  const baseline: { documents: SavedDocument[] } = await (await page.request.get('/api/inbox')).json();
  const names = ['数据.csv', '制表.tsv', '工作簿.xlsx', '文稿.docx', '分页.pdf'];
  const extensions = ['csv', 'tsv', 'xlsx', 'docx', 'pdf'];
  const payloads = await Promise.all(names.map(async (name, index) => ({
    name, mimeType: 'application/octet-stream', buffer: await readFile(join(fixtures, `sample.${extensions[index]}`)),
  })));
  const extractions: { filename: string; type: string | undefined; method: string }[] = [];
  let applies = 0;
  page.on('request', request => {
    const url = new URL(request.url());
    if (url.pathname === '/api/inbox/extract') extractions.push({
      filename: url.searchParams.get('filename') || '', type: request.headers()['content-type'], method: request.method(),
    });
    if (url.pathname === '/api/inbox/apply') applies++;
  });
  let releaseFirst: (() => void) | undefined;
  const firstHeld = new Promise<void>(resolve => { releaseFirst = resolve; });
  await page.route('**/api/inbox/extract?*', async route => {
    const response = await route.fetch();
    if (new URL(route.request().url()).searchParams.get('filename') === names[0]) await firstHeld;
    await route.fulfill({ response });
  });
  await page.getByLabel('选择资料文件', { exact: true }).setInputFiles(payloads);
  await expect(page.getByRole('status').filter({ hasText: '正在提取文本（1/5）：数据.csv' })).toBeVisible();
  expect(extractions).toHaveLength(1);
  releaseFirst!();
  await expect(page.getByRole('region', { name: '待导入资料' })).toContainText('待导入 · 5 条', { timeout: 60_000 });
  expect(extractions).toEqual(names.map(filename => ({ filename, type: 'application/octet-stream', method: 'POST' })));
  expect(applies).toBe(0);
  const afterExtract: { documents: SavedDocument[] } = await (await page.request.get('/api/inbox')).json();
  expect(afterExtract.documents.map(item => item.id).sort()).toEqual(baseline.documents.map(item => item.id).sort());

  const previewRequest = page.waitForRequest(request => request.url().endsWith('/api/inbox/preview'));
  await page.getByRole('button', { name: '预览资料', exact: true }).click();
  const documents: InputDocument[] = (await previewRequest).postDataJSON().documents;
  expect(documents.map(item => item.source_path)).toEqual(names);
  documents.forEach(item => expect(Number.isNaN(Date.parse(item.source_modified_at))).toBe(false));
  expect(documents[0]!.content).toContain('CSV synthetic source');
  expect(documents[1]!.content).toContain('TSV synthetic source');
  const workbook = documents[2]!.content;
  expect(workbook).toContain('XLSX first sheet');
  expect(workbook.indexOf('XLSX first sheet')).toBeLessThan(workbook.indexOf('XLSX second sheet'));
  const docx = documents[3]!.content;
  expect(docx).toContain('DOCX opening paragraph');
  expect(docx).toContain('DOCX table cell');
  expect(docx).toContain('DOCX closing paragraph');
  expect(docx.indexOf('DOCX opening paragraph')).toBeLessThan(docx.indexOf('DOCX table cell'));
  expect(docx.indexOf('DOCX table cell')).toBeLessThan(docx.indexOf('DOCX closing paragraph'));
  const pdf = documents[4]!.content;
  expect(pdf).toMatch(/1[\s\S]*PDF first page/);
  expect(pdf).toMatch(/2[\s\S]*PDF second page/);
  await expect(page.getByRole('region', { name: '资料导入预览' })).toContainText('新增 5 · 重复 0 · 无效 0');
  await page.getByRole('button', { name: '查看原文 工作簿', exact: true }).click();
  await expect(page.getByRole('dialog').locator('pre')).toHaveText(workbook);
  await page.getByRole('button', { name: '关闭对话框', exact: true }).click();
  const applying = page.waitForResponse(response => response.url().endsWith('/api/inbox/apply'));
  await page.getByRole('button', { name: '确认收集（5 条）', exact: true }).click();
  const result = await (await applying).json();
  await expect(page.getByRole('button', { name: '打开原文 文稿', exact: true })).toBeVisible();
  const saved: { documents: SavedDocument[] } = await (await page.request.get('/api/inbox')).json();
  const batch = saved.documents.filter(item => item.batch_id === result.batch_id);
  expect(batch).toHaveLength(5);
  for (const item of batch) {
    const detail = (await (await page.request.get(`/api/inbox/${item.id}`)).json()).document;
    expect(detail.content).toBe(documents.find(document => document.title === detail.title)!.content);
  }

  await page.getByLabel('选择资料文件', { exact: true }).setInputFiles(payloads[0]!);
  await expect(page.getByRole('region', { name: '待导入资料' })).toContainText('待导入 · 1 条');
  await page.getByRole('button', { name: '预览资料', exact: true }).click();
  await expect(page.getByRole('region', { name: '资料导入预览' })).toContainText('新增 0 · 重复 1');
  await expect(page.getByRole('checkbox', { name: '选择资料 数据', exact: true })).toBeDisabled();
  await page.getByText(/批次记录 ·/).click();
  await page.getByRole('button', { name: `撤销批次 ${result.batch_id}` }).click();
  await page.getByRole('button', { name: '确认撤销收件箱原文', exact: true }).click();
  await expect(page.getByRole('button', { name: '打开原文 文稿', exact: true })).toHaveCount(0);
  const undone: { documents: SavedDocument[] } = await (await page.request.get('/api/inbox')).json();
  expect(undone.documents.map(item => item.id).sort()).toEqual(baseline.documents.map(item => item.id).sort());
});

test('目录提取保留来源，逐个处理，失败与提醒可见且原有待导入不丢失', async ({ page }) => {
  const folder = await mkdtemp(join(tmpdir(), 'pensieve-document-e2e-'));
  try {
    await mkdir(join(folder, '资料'));
    await mkdir(join(folder, '.obsidian'));
    await writeFile(join(folder, '资料', '记录.csv'), 'title,value\nfolder CSV source,中文资料\n');
    await utimes(join(folder, '资料', '记录.csv'), new Date('2025-06-07T08:09:10Z'), new Date('2025-06-07T08:09:10Z'));
    await writeFile(join(folder, '损坏.docx'), '这不是一个 DOCX 压缩文档');
    await writeFile(join(folder, '.obsidian', '隐藏.pdf'), '不应上传');
    await writeFile(join(folder, '旧表格.xls'), '不支持旧格式');
    await page.goto('/inbox');
    await page.getByLabel('选择资料文件', { exact: true }).setInputFiles({
      name: '尚未确认.md', mimeType: 'text/markdown', buffer: Buffer.from('此前选择的资料仍要保留。'),
    });
    await expect(page.getByRole('region', { name: '待导入资料' })).toContainText('尚未确认');
    const requests: string[] = [];
    await page.route('**/api/inbox/extract?*', async route => {
      const filename = new URL(route.request().url()).searchParams.get('filename') || '';
      requests.push(filename);
      const response = await route.fetch();
      if (filename === '记录.csv') {
        const data = await response.json();
        await route.fulfill({ response, json: { ...data, warnings: [...data.warnings, '测试提醒：仅保留表格中的文本。'] } });
      } else await route.fulfill({ response });
    });
    await page.getByLabel('选择资料文件夹', { exact: true }).setInputFiles(folder);
    await expect(page.getByRole('status').filter({ hasText: '已读取 1 个文件' })).toContainText('忽略 2 个', { timeout: 60_000 });
    await expect(page.getByRole('status').filter({ hasText: '已读取 1 个文件' })).toContainText('未读取 1 个');
    expect(requests.sort()).toEqual(['损坏.docx', '记录.csv'].sort());
    await page.getByText('查看未读取原因（1）').click();
    await expect(page.locator('.inbox-rejected')).toContainText('损坏.docx');
    await expect(page.getByRole('region', { name: '文本提取提醒' })).toContainText('测试提醒：仅保留表格中的文本。');
    await expect(page.getByRole('region', { name: '待导入资料' })).toContainText('尚未确认');
    const previewRequest = page.waitForRequest(request => request.url().endsWith('/api/inbox/preview'));
    await page.getByRole('button', { name: '预览资料', exact: true }).click();
    const docs: InputDocument[] = (await previewRequest).postDataJSON().documents;
    const source = docs.find(item => item.title === '记录')!;
    expect(source.source_path).toMatch(/\/资料\/记录.csv$/);
    expect(source.source_modified_at).toBe('2025-06-07T08:09:10.000Z');
    expect(source.content).toContain('folder CSV source');
    await page.getByRole('button', { name: '粘贴文本', exact: true }).click();
    await page.getByRole('textbox', { name: '粘贴正文' }).fill('仍未提交的粘贴内容。');
    await page.getByRole('button', { name: '移除待导入资料 记录', exact: true }).click();
    await expect(page.getByRole('region', { name: '文本提取提醒' })).toHaveCount(0);
    await page.setViewportSize({ width: 390, height: 844 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  } finally { await rm(folder, { recursive: true, force: true }); }
});

test('新格式体积在上传前限制，提取响应异常不会破坏现有资料', async ({ page }) => {
  await page.goto('/inbox');
  let requests = 0;
  page.on('request', request => { if (new URL(request.url()).pathname === '/api/inbox/extract') requests++; });
  await page.getByLabel('选择资料文件', { exact: true }).setInputFiles({
    name: '太大.pdf', mimeType: 'application/pdf', buffer: Buffer.alloc(20 * 1024 * 1024 + 1, 65),
  });
  await expect(page.getByRole('alert')).toContainText('超过 20 MiB，未上传或提取');
  expect(requests).toBe(0);
  // Synthetic metadata makes the batch boundary cheap to test; the real single-file limit is exercised above.
  const transfer = await page.evaluateHandle(() => {
    const files = new DataTransfer();
    for (const name of ['第一份.pdf', '第二份.pdf']) {
      const file = new File(['small test body'], name, { type: 'application/pdf' });
      Object.defineProperty(file, 'size', { value: 20 * 1024 * 1024 });
      files.items.add(file);
    }
    return files;
  });
  await page.locator('.inbox-dropzone').dispatchEvent('drop', { dataTransfer: transfer });
  await expect(page.getByRole('alert')).toContainText('超过 40 MB');
  expect(requests).toBe(0);
  await page.getByLabel('选择资料文件', { exact: true }).setInputFiles({
    name: '保留.txt', mimeType: 'text/plain', buffer: Buffer.from('提取失败也要保留的正文。'),
  });
  await expect(page.getByRole('region', { name: '待导入资料' })).toContainText('保留');
  await page.route('**/api/inbox/extract?*', route => route.fulfill({ json: { content: { invalid: true }, warnings: '错误类型' } }));
  await page.getByLabel('选择资料文件', { exact: true }).setInputFiles({
    name: '异常.csv', mimeType: 'text/csv', buffer: Buffer.from('title,value\nx,y\n'),
  });
  await expect(page.getByText('查看未读取原因（1）')).toBeVisible();
  await page.getByText('查看未读取原因（1）').click();
  await expect(page.locator('.inbox-rejected')).toContainText('服务返回结构异常');
  await expect(page.getByRole('region', { name: '待导入资料' })).toContainText('待导入 · 1 条');
  await expect(page.getByRole('region', { name: '待导入资料' })).toContainText('保留');
  await page.unroute('**/api/inbox/extract?*');
  await page.route('**/api/inbox/extract?*', route => route.abort());
  await page.getByLabel('选择资料文件', { exact: true }).setInputFiles({
    name: '离线.csv', mimeType: 'text/csv', buffer: Buffer.from('title,value\nx,y\n'),
  });
  await expect(page.locator('.inbox-rejected')).toContainText('离线.csv');
  await expect(page.locator('.inbox-rejected')).toContainText('连接失败');
  await expect(page.getByRole('region', { name: '待导入资料' })).toContainText('待导入 · 1 条');
  await expect(page.getByRole('region', { name: '待导入资料' })).toContainText('保留');
});
