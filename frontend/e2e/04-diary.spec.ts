import { expect, test } from '@playwright/test';
const sample = (date: string) => `【开头】\n日期：${date}\n一句话：工作环境。\n\n【状态】\n精力：好\n心情：平静\n\n【内容】\n我平时喜欢安静的工作环境。`;

test('写作、真实 Pi 处理、答题确认与导出完整闭环', async ({ page }) => {
  await page.goto('/write?date=2026-09-10');
  const editor = page.getByRole('textbox', { name: '日记正文' });
  await expect(page.getByRole('status').filter({ hasText: /^已保存$/ })).toBeVisible();
  await expect(page.locator('textarea')).toHaveCount(1);
  await editor.fill(sample('2026-09-10'));
  await page.getByRole('button', { name: '完成记录', exact: true }).click();
  await expect(page.getByRole('status').filter({ hasText: '整理完成，可以去答题确认结果' })).toBeVisible({ timeout: 20000 });
  await page.getByRole('link', { name: '去答题确认', exact: true }).click();
  await page.getByRole('button', { name: '全部准确', exact: true }).click();
  await expect(page.getByText('待确认队列已清空')).toBeVisible();
  const data = await page.request.get('/api/items');
  const item = (await data.json()).items[0];
  expect(item.source.revision_id).toBeTruthy(); expect(item.evidence[0].quote).toContain('安静'); expect(item.export_eligible).toBe(true);
  await page.getByRole('link', { name: '数据', exact: true }).click();
  await page.getByRole('button', { name: '生成个人数据集', exact: true }).click();
  await expect(page.getByRole('link', { name: 'train.jsonl', exact: true })).toBeVisible();
  const url = await page.getByRole('link', { name: 'train.jsonl', exact: true }).getAttribute('href');
  expect(await (await page.request.get(url!)).text()).toContain('安静');
});

test('空白日期只读取，首次输入等待创建期间继续编辑也只创建一次', async ({ page }) => {
  const date = '2026-11-01';
  let creates = 0;
  let release: (() => void) | undefined;
  const held = new Promise<void>(resolve => { release = resolve; });
  await page.route('**/api/diaries/ensure', async route => {
    creates++;
    const response = await route.fetch();
    await held;
    await route.fulfill({ response });
  });
  await page.goto(`/write?date=${date}`);
  const editor = page.getByRole('textbox', { name: '日记正文' });
  await expect(page.getByRole('status').filter({ hasText: /^已保存$/ })).toBeVisible();
  await page.waitForTimeout(1600); // An idle autosave interval must not create an empty diary.
  expect(creates).toBe(0);
  expect((await (await page.request.get(`/api/diaries/today?diary_date=${date}`)).json()).diary).toBeNull();
  const creating = page.waitForRequest(request => request.url().endsWith('/api/diaries/ensure'));
  await editor.fill(sample(date));
  await creating;
  const latest = `${sample(date)}\n创建期间补充的内容。`;
  await editor.fill(latest);
  await page.getByRole('button', { name: '完成记录', exact: true }).click();
  release!();
  await expect(page.getByRole('status').filter({ hasText: '整理完成，可以去答题确认结果' })).toBeVisible({ timeout: 20000 });
  expect(creates).toBe(1);
  expect((await (await page.request.get(`/api/diaries/today?diary_date=${date}`)).json()).draft.body).toBe(latest);
});

test('首次创建失败保留草稿，重新提交可创建保存', async ({ page }) => {
  const date = '2026-11-02';
  await page.goto(`/write?date=${date}`);
  await expect(page.getByRole('status').filter({ hasText: /^已保存$/ })).toBeVisible();
  await page.route('**/api/diaries/ensure', route => route.fulfill({ status: 503, json: { detail: '临时不可用' } }));
  const editor = page.getByRole('textbox', { name: '日记正文' });
  await editor.fill(sample(date));
  await page.getByRole('button', { name: '完成记录', exact: true }).click();
  await expect(page.locator('.editor-feedback')).toContainText('同步失败，本次尚未提交');
  await expect(editor).toHaveValue(sample(date));
  expect((await (await page.request.get(`/api/diaries/today?diary_date=${date}`)).json()).diary).toBeNull();
  await page.unroute('**/api/diaries/ensure');
  await page.getByRole('button', { name: '完成记录', exact: true }).click();
  await expect(page.getByRole('status').filter({ hasText: '整理完成，可以去答题确认结果' })).toBeVisible({ timeout: 20000 });
  expect((await (await page.request.get(`/api/diaries/today?diary_date=${date}`)).json()).draft.body).toBe(sample(date));
});

test('自动保存只在正文变化时运行，刷新保留记录', async ({ page }) => {
  await page.goto('/write?date=2026-09-11');
  await expect(page.getByRole('status').filter({ hasText: /^已保存$/ })).toBeVisible();
  const requests: string[] = [];
  page.on('request', r => { if (r.method() === 'PUT' && r.url().endsWith('/draft')) requests.push(r.postData()!); });
  await page.getByRole('textbox', { name: '日记正文' }).fill(sample('2026-09-11'));
  await expect(page.getByRole('status').filter({ hasText: /^已保存$/ })).toBeVisible();
  await page.waitForTimeout(3000); // Observe a full idle interval; there must be no periodic saves.
  expect(requests).toHaveLength(1);
  await page.reload();
  await expect(page.getByRole('textbox', { name: '日记正文' })).toHaveValue(sample('2026-09-11'));
});

test('服务器不可达时刷新恢复本地副本，联网后同步', async ({ page }) => {
  await page.goto('/write?date=2026-09-12');
  await expect(page.getByRole('status').filter({ hasText: /^已保存$/ })).toBeVisible();
  await page.route('**/api/diaries/**', route => route.abort('failed'));
  await page.getByRole('textbox', { name: '日记正文' }).fill(sample('2026-09-12'));
  await expect(page.getByRole('status').filter({ hasText: '联网后同步' })).toBeVisible();
  await page.reload();
  await expect(page.getByRole('textbox', { name: '日记正文' })).toHaveValue(sample('2026-09-12'));
  await page.unroute('**/api/diaries/**');
  await page.evaluate(() => window.dispatchEvent(new Event('online')));
  await expect(page.getByRole('status').filter({ hasText: /^已保存$/ })).toBeVisible();
});

test('版本冲突保留双方副本，手动确认前不覆盖服务端', async ({ page }) => {
  await page.goto('/write?date=2026-09-13');
  await expect(page.getByRole('status').filter({ hasText: /^已保存$/ })).toBeVisible();
  const diary = await (await page.request.post('/api/diaries/ensure', { data: { diary_date: '2026-09-13' } })).json();
  const other = sample('2026-09-13') + '\n另一个设备的输入';
  await page.request.put(`/api/diaries/${diary.id}/draft`, { data: { body: other, expected_version: diary.draft.draft_version } });
  await page.getByRole('textbox', { name: '日记正文' }).fill(sample('2026-09-13') + '\n此设备输入');
  await expect(page.getByRole('alert')).toContainText('另一台设备');
  await page.getByRole('button', { name: '保留当前副本并手动合并' }).click();
  await page.waitForTimeout(1600);
  const before = await (await page.request.post('/api/diaries/ensure', { data: { diary_date: '2026-09-13' } })).json();
  expect(before.draft.body).toBe(other);
  await page.getByRole('textbox', { name: '日记正文' }).fill(other + '\n此设备输入');
  await page.getByRole('button', { name: '确认合并并保存' }).click();
  await expect(page.getByRole('status').filter({ hasText: /^已保存$/ })).toBeVisible();
});

test('深浅主题和手机宽度保持单输入框且无横向溢出', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/write?date=2026-09-15');
  const theme = page.locator('.theme-toggle');
  for (let i = 0; i < 3; i++) {
    await theme.click();
    expect(await page.locator('html').getAttribute('data-theme')).toMatch(/^(light|dark)$/);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  }
  for (const width of [360, 768, 901, 1024, 1280, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  }
  await page.emulateMedia({ reducedMotion: 'no-preference' });
  const ribbon = page.locator('.aurora-ribbon-flow').first();
  const initialTransform = await ribbon.evaluate(el => getComputedStyle(el).transform);
  const editorBox = await page.getByRole('textbox', { name: '日记正文' }).boundingBox();
  await expect.poll(() => ribbon.evaluate(el => getComputedStyle(el).transform)).not.toBe(initialTransform);
  expect(await page.getByRole('textbox', { name: '日记正文' }).boundingBox()).toEqual(editorBox);
  await page.emulateMedia({ reducedMotion: 'reduce' });
  expect(await page.locator('.aurora-ribbon-flow').evaluateAll(nodes => nodes.every(el => getComputedStyle(el).animationName === 'none'))).toBe(true);
  expect(await page.locator('.aurora-ribbons').evaluate(el => getComputedStyle(el).animationName)).toBe('none');
  await expect(page.locator('textarea')).toHaveCount(1);
});

test('子路径导航与保存使用同一挂载前缀', async ({ page }) => {
  await page.goto('/pensieve/write?date=2026-09-16');
  await expect(page.getByRole('status').filter({ hasText: /^已保存$/ })).toBeVisible();
  const saved = page.waitForResponse(r => r.url().includes('/pensieve/api/diaries/') && r.request().method() === 'PUT');
  await page.getByRole('textbox', { name: '日记正文' }).fill(sample('2026-09-16'));
  expect((await saved).ok()).toBe(true);
  await page.getByRole('link', { name: '资料库', exact: true }).click();
  await expect(page).toHaveURL(/\/pensieve\/inbox$/);
});

test('完成记录遇到空内容立即解释原因，输入正文后可完成整理', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/write?date=2026-10-05');
  await expect(page.getByRole('status').filter({ hasText: /^已保存$/ })).toBeVisible();
  const editor = page.getByRole('textbox', { name: '日记正文' });
  const complete = page.getByRole('button', { name: '完成记录', exact: true });
  let submits = 0;
  page.on('request', r => { if (r.url().endsWith('/submit')) submits++; });
  await complete.click();
  await expect(page.getByRole('alert')).toContainText('还没有正文');
  expect(submits).toBe(0);
  await editor.fill('今天很忙，我平时喜欢安静的工作环境。');
  await expect(page.getByRole('alert')).toHaveCount(0);
  await complete.click();
  await expect(page.getByRole('link', { name: '去答题确认' })).toBeVisible({ timeout: 20000 });
  await expect(page.locator('.write-editor .editor-feedback')).toContainText('整理完成');
  expect(submits).toBe(1);
});

test('草稿同步失败时完成记录明确显示未提交且保留正文', async ({ page }) => {
  await page.goto('/write?date=2026-10-06');
  await expect(page.getByRole('status').filter({ hasText: /^已保存$/ })).toBeVisible();
  await page.route('**/api/diaries/*/draft', route => route.abort());
  const editor = page.getByRole('textbox', { name: '日记正文' });
  await editor.fill(sample('2026-10-06'));
  await page.getByRole('button', { name: '完成记录', exact: true }).click();
  await expect(page.locator('.editor-feedback')).toContainText('同步失败，本次尚未提交');
  await expect(editor).toHaveValue(sample('2026-10-06'));
  await expect(page.getByRole('button', { name: '完成记录', exact: true })).toBeEnabled();
});

test('提交接口的校验错误显示具体缺失项', async ({ page }) => {
  await page.goto('/write?date=2026-10-07');
  await expect(page.getByRole('status').filter({ hasText: /^已保存$/ })).toBeVisible();
  await page.route('**/api/diaries/*/submit', route => route.fulfill({ status: 422, json: { detail: { message: '文档结构未就绪', problems: ['缺少有效日期'] } } }));
  await page.getByRole('textbox', { name: '日记正文' }).fill(sample('2026-10-07'));
  await page.getByRole('button', { name: '完成记录', exact: true }).click();
  await expect(page.locator('.editor-feedback')).toHaveText('暂时无法整理：缺少有效日期');
});

test('请求超时后结束等待并允许重试', async ({ page }) => {
  await page.goto('/write?date=2026-10-08');
  await expect(page.getByRole('status').filter({ hasText: /^已保存$/ })).toBeVisible();
  await page.route('**/api/diaries/*/submit', () => {});
  await page.getByRole('textbox', { name: '日记正文' }).fill(sample('2026-10-08'));
  const request = page.waitForRequest(r => r.url().endsWith('/submit'));
  await page.getByRole('button', { name: '完成记录', exact: true }).click();
  await request;
  await expect(page.locator('.editor-feedback')).toContainText('请求超时', { timeout: 20000 });
  await expect(page.getByRole('button', { name: '完成记录', exact: true })).toBeEnabled();
});

test('自由记录整理判断，刷新恢复未确认案例，手机可读', async ({ page }) => {
  await page.goto('/write?date=2026-10-15');
  const editor = page.getByRole('textbox', { name: '日记正文' });
  await editor.fill('改方案和散步之间，我选了散步。');
  await page.getByRole('button', { name: '整理判断', exact: true }).click();
  await expect(page.getByText('待核对的选择', { exact: true })).toBeVisible({ timeout: 20000 });
  await expect(page.getByRole('button', { name: '实际行为：我选了散步。，查看原文出处' })).toBeVisible();
  await page.reload();
  await expect(page.locator('.judgment-heading > details')).not.toHaveAttribute('open');
  await expect(page.getByText('待核对的选择', { exact: true })).toBeVisible();
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByRole('region', { name: '判断草稿' }).scrollIntoViewIfNeeded();
  const buttonBox = await page.getByRole('button', { name: '整理判断', exact: true }).boundingBox();
  const summaryBox = await page.locator('.judgment-heading > details > summary').boundingBox();
  expect(buttonBox!.x).toBeGreaterThanOrEqual(summaryBox!.x + summaryBox!.width);
  expect(Math.abs(buttonBox!.y - summaryBox!.y)).toBeLessThan(2);
  await expect(page.getByRole('heading', { name: '本人确认', exact: true })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBeTruthy();
  await page.screenshot({ path: '/tmp/pensieve-judgment-mobile.png', fullPage: true });
});

test('整理动效使用真实证据，支持跳过、溯源和减少动态效果', async ({ page }) => {
  await page.goto('/write?date=2026-10-16');
  let first = true;
  await page.route('**/api/diaries/*/insights?*', async route => {
    const response = await route.fetch();
    const data = await response.json();
    if (first) {
      first = false;
      await route.fulfill({ json: { ...data, processing: { ...data.processing, state: 'extracting' }, case_refs: [], events: [] } });
    } else await route.fulfill({ response });
  });
  const text = '🙂我不是不想工作。\n改方案和散步之间，我选了散步。\n读书和跑步之间，我选了读书。';
  await page.getByRole('textbox', { name: '日记正文' }).fill(text);
  await page.getByRole('button', { name: '整理判断', exact: true }).click();
  await expect(page.getByText('正在识别记录中的事件…', { exact: true })).toBeVisible();
  await expect(page.locator('.judgment-motion')).toHaveCount(0);
  const animation = page.locator('.judgment-motion');
  await expect(animation).toHaveAttribute('data-phase', '0', { timeout: 20000 });
  await expect(animation.locator('.judgment-source')).toContainText('🙂我不是不想工作。');
  await expect(animation.locator('[data-evidence~="field-0"]')).toHaveText('改方案');
  await expect(animation).toHaveAttribute('data-phase', '2');
  await page.getByRole('button', { name: '跳过动画', exact: true }).click();
  await expect(animation).toHaveAttribute('data-phase', '3');
  expect(await animation.locator('[data-token]').evaluateAll(nodes => nodes.every(n => n.getAnimations().length === 0))).toBeTruthy();
  await animation.getByRole('button', { name: '选项 1：改方案，查看原文出处' }).click();
  await expect(animation.locator('[data-evidence~="field-0"]')).toHaveAttribute('data-focused', 'true');
  await page.getByRole('button', { name: '重播整理过程', exact: true }).click();
  await expect(animation).toHaveAttribute('data-phase', '0');
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await expect(animation).toHaveAttribute('data-phase', '3');
  await expect(page.getByRole('button', { name: '重播整理过程', exact: true })).toHaveCount(0);
  await page.getByRole('button', { name: '下一个事件', exact: true }).click();
  await expect(animation.locator('[data-evidence~="field-0"]')).toHaveText('读书');
  await expect(animation).toHaveAttribute('data-phase', '3');
  await page.setViewportSize({ width: 390, height: 844 });
  await animation.scrollIntoViewIfNeeded();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy();
  await page.screenshot({ path: '/tmp/pensieve-evidence-motion-mobile.png', fullPage: true });
  await page.reload();
  await expect(page.locator('.judgment-heading > details')).not.toHaveAttribute('open');
  await expect(page.locator('.judgment-motion')).toHaveAttribute('data-phase', '3');
});

test('本人确认与训练授权分开保存，预览导出后撤回立即阻断下载', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.goto('/write?date=2026-10-17');
  await page.getByRole('textbox', { name: '日记正文' }).fill('改方案和散步之间，我选了散步。');
  await page.getByRole('button', { name: '整理判断', exact: true }).click();
  const review = page.getByRole('region', { name: '本人确认' });
  await expect(review).toBeVisible({ timeout: 20000 });
  await review.getByRole('radio', { name: '改方案', exact: true }).check();
  await review.getByRole('button', { name: '保存选择', exact: true }).click();
  await expect(review).toContainText('你的认可选择：改方案');
  await expect(review.getByRole('checkbox', { name: '允许这条判断用于训练' })).not.toBeChecked();
  await review.getByRole('checkbox', { name: '我已核对原文，选项及认可选择无误' }).check();
  await review.getByRole('button', { name: '确认并保存用途' }).click();
  await expect(review).toContainText('仅保存确认，未允许训练。');
  await review.getByRole('checkbox', { name: '我已核对原文，选项及认可选择无误' }).check();
  await review.getByRole('checkbox', { name: '允许这条判断用于训练' }).check();
  await review.getByRole('button', { name: '确认并保存用途' }).click();
  await expect(review).toContainText('已允许训练');
  await page.reload();
  await expect(page.locator('.judgment-heading > details')).not.toHaveAttribute('open');
  await expect(review).toContainText('已允许训练');
  await review.getByRole('button', { name: '查看训练输入' }).click();
  await review.getByText(/实际输入与目标/).click();
  await expect(review.locator('pre')).toContainText('predict_endorsed_action');
  await page.setViewportSize({ width: 390, height: 844 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy();
  await page.goto('/more');
  await page.getByRole('button', { name: '预览判断训练导出' }).click();
  await expect(page.getByText(/可导出 1 条/)).toBeVisible();
  await page.getByRole('button', { name: '生成固定训练包' }).click();
  const link = page.getByRole('link', { name: '下载判断训练包（ZIP）' });
  await expect(link).toBeVisible();
  const url = await link.getAttribute('href');
  expect((await page.request.get(url!)).status()).toBe(200);
  await page.goto('/write?date=2026-10-17');
  await review.getByRole('button', { name: '撤回确认', exact: true }).click();
  // 撤回前先就地二次确认，默认焦点在「取消」
  await expect(review.getByRole('button', { name: '取消', exact: true })).toBeFocused();
  await review.getByRole('button', { name: '确认撤回', exact: true }).click();
  await expect(review).toContainText('确认已撤回');
  expect((await page.request.get(url!)).status()).toBe(409);
  await page.screenshot({ path: '/tmp/pensieve-review-mobile.png', fullPage: true });
});

test('核对页聚焦次级按钮按回车不误确认，批量确认与撤回条目需二次确认', async ({ page }) => {
  // 先清空前序用例遗留的待答追问与待审候选，确保本用例只核对 2026-09-19 / 2026-09-20 的生成结果
  for (let guard = 0; guard < 16; guard += 1) {
    const nextQ = (await (await page.request.get('/api/questions/next')).json()) as {
      question: { id: string; entity_version: number } | null;
    };
    if (!nextQ.question) break;
    await page.request.post(`/api/questions/${nextQ.question.id}/answers`, {
      data: {
        response: '',
        action: 'skip',
        expected_entity_version: nextQ.question.entity_version,
      },
    });
  }
  const leftover = (await (await page.request.get('/api/candidates/pending')).json()) as {
    candidates: Array<{ id: string; entity_version: number }>;
  };
  for (const cand of leftover.candidates ?? []) {
    await page.request.post(`/api/candidates/${cand.id}/review`, {
      data: { action: 'reject', expected_entity_version: cand.entity_version },
    });
  }

  await page.goto('/write?date=2026-09-19');
  await page.getByRole('textbox', { name: '日记正文' }).fill(sample('2026-09-19'));
  await page.getByRole('button', { name: '完成记录', exact: true }).click();
  await expect(page.getByRole('status').filter({ hasText: '整理完成，可以去答题确认结果' })).toBeVisible({ timeout: 20000 });

  await page.getByRole('link', { name: '去答题确认', exact: true }).click();
  // 先跳过汇总追问，进入单条候选聚焦流（等待旧问题卡退场动画结束）
  await page.getByRole('button', { name: '暂时跳过', exact: true }).click();
  await expect(page.getByRole('button', { name: '暂时跳过', exact: true })).toHaveCount(0);
  await expect(page.getByRole('button', { name: '不准确', exact: true })).toBeVisible();

  // 批量确认必须先弹确认框且默认焦点在「逐条核对」，取消不落库
  await page.getByRole('button', { name: '全部准确', exact: true }).click();
  const batchDialog = page.getByRole('dialog', { name: /全部确认 \d+ 条候选/ });
  await expect(batchDialog.getByRole('button', { name: '逐条核对', exact: true })).toBeFocused();
  await batchDialog.getByRole('button', { name: '逐条核对', exact: true }).click();
  await expect(batchDialog).toHaveCount(0);

  // 键盘聚焦「不准确」按 Enter 必须执行驳回，不能被全局 Enter 抢走误批入库
  const beforeItems = ((await (await page.request.get('/api/items')).json()).items as Array<{ source?: { diary_date?: string } }>)
    .filter(item => item.source?.diary_date === '2026-09-19');
  const rejectBtn = page.getByRole('button', { name: '不准确', exact: true });
  await rejectBtn.focus();
  await page.keyboard.press('Enter');
  await expect(page.getByText('已标记为不准确')).toBeVisible();
  const afterRejectItems = ((await (await page.request.get('/api/items')).json()).items as Array<{ source?: { diary_date?: string } }>)
    .filter(item => item.source?.diary_date === '2026-09-19');
  expect(afterRejectItems).toHaveLength(beforeItems.length);

  // 再为另一日生成候选，验证批量确认通过后在「已沉淀」撤回条目同样需要二次确认
  await page.goto('/write?date=2026-09-20');
  await page.getByRole('textbox', { name: '日记正文' }).fill(sample('2026-09-20'));
  await page.getByRole('button', { name: '完成记录', exact: true }).click();
  await expect(page.getByRole('status').filter({ hasText: '整理完成，可以去答题确认结果' })).toBeVisible({ timeout: 20000 });
  await page.getByRole('link', { name: '去答题确认', exact: true }).click();
  await page.getByRole('button', { name: '暂时跳过', exact: true }).click();
  await expect(page.getByRole('button', { name: '暂时跳过', exact: true })).toHaveCount(0);
  await page.getByRole('button', { name: '全部准确', exact: true }).click();
  await page.getByRole('dialog', { name: /全部确认 \d+ 条候选/ }).getByRole('button', { name: '全部确认', exact: true }).click();

  await page.getByRole('tab', { name: /已沉淀/ }).click();
  const row = page.locator('.ps-archive-item').filter({ hasText: '2026-09-20' }).first();
  await row.getByRole('button', { name: '撤回', exact: true }).click();
  const revokeDialog = page.getByRole('dialog', { name: '撤回这条数据条目？' });
  await expect(revokeDialog.getByRole('button', { name: '保留', exact: true })).toBeFocused();
  await revokeDialog.getByRole('button', { name: '确认撤回', exact: true }).click();
  await expect(page.getByText(/已撤回该条目/)).toBeVisible();
});
