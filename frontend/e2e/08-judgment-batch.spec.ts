import { expect, test, type Page, type Route } from '@playwright/test';
import {
  FIXTURE_READ_INSTANCE,
  buildBatchPage,
  buildInsights,
  buildSavedRecord,
  caseRefs,
  makeFixture,
  pageFor,
  type BatchFixture,
  type BatchRequestBody,
  type CaseRefFixture,
  type PrepareControl,
} from './fixtures/judgment-batch-payloads';

/**
 * T21 批量案例读取的浏览器测试。
 *
 * 第 1 条走真实 /write 页与现有合成模型服务（端到端真实链）。
 * 第 2–7 条用 Playwright route 对真实组件做受控响应，属于客户端故障/协议测试，
 * 不冒称后端真实数据库集成。
 */

/** 宿主页面日期：与夹具日期不同，真实写作页的面板没有回执，不会发请求。 */
const HOST_DATE = '2026-11-30';

/** A catch-all rejects a wrong diary/revision instead of making /undefined look valid. */
async function routeInsights(page: Page, fixtures: BatchFixture | BatchFixture[], respond: (route: Route, fixture: BatchFixture) => Promise<void> | void) {
  const expected = Array.isArray(fixtures) ? fixtures : [fixtures];
  await page.route('**/api/diaries/*/insights*', route => {
    const url = new URL(route.request().url());
    const fixture = expected.find(item => url.pathname === `/api/diaries/${encodeURIComponent(item.diary)}/insights`
      && url.searchParams.get('revision_id') === item.revisionId);
    expect(fixture, `Unexpected insights URL: ${url.pathname}${url.search}`).toBeDefined();
    if (!fixture) return route.abort();
    expect(route.request().method()).toBe('GET');
    return respond(route, fixture);
  });
}

async function configurePrepare(page: Page, fixture: BatchFixture, id: string, options: { hold?: boolean; error?: string } = {}) {
  const saved = buildSavedRecord(fixture);
  const control: PrepareControl = { id, input: { diary: saved.diary, request: saved.request }, ...options };
  await page.evaluate(detail => window.dispatchEvent(new CustomEvent('judgment-batch:prepare', { detail })), control);
}

async function releasePrepare(page: Page, id: string) {
  await page.evaluate(detail => window.dispatchEvent(new CustomEvent('judgment-batch:release-prepare', { detail })), id);
}

async function switchDate(page: Page, date: string) {
  await page.evaluate(detail => window.dispatchEvent(new CustomEvent('judgment-batch:date', { detail })), { date });
}

async function expectNoPublishedResult(page: Page) {
  const panel = page.getByTestId('judgment-batch-harness');
  await expect(panel.locator('.judgment-motion')).toHaveCount(0);
  await expect(panel.getByText('上次提交已整理完成，可在下方核对选择与用途。')).toHaveCount(0);
  await expect(panel.getByText('这次没有可生成选择题的事件，不需要补造选项。')).toHaveCount(0);
}

/** 预置本地保存记录并挂载真实 JudgmentPanel。 */
async function mountPanel(page: Page, fixture: BatchFixture, extra: BatchFixture[] = []): Promise<void> {
  await page.goto(`/write?date=${HOST_DATE}&jb_date=${fixture.date}&jb_diary=${fixture.diary}`);
  await page.evaluate(({ records }) => {
    for (const record of records) localStorage.setItem(record.key, record.value);
  }, {
    records: [fixture, ...extra].map(item => ({
      key: `pensieve-judgment:${item.date}`,
      value: JSON.stringify(buildSavedRecord(item)),
    })),
  });
  await page.addScriptTag({ type: 'module', url: '/e2e/fixtures/judgment-batch-panel.tsx' });
  await expect(page.getByTestId('judgment-batch-harness')).toBeAttached();
  await expect(page.getByTestId('judgment-batch-harness')).toHaveAttribute('data-harness-ready', 'true');
}

test('真实写作页：只发一次批量案例请求，没有单案例读取，两个事件可导航', async ({ page }) => {
  const batchCalls: string[] = [];
  const singleCaseReads: string[] = [];
  page.on('request', request => {
    const url = request.url();
    if (request.method() === 'POST' && url.includes('/cases/batch')) batchCalls.push(url);
    // 单案例读取是 /api/judgment-cases/{id}；列表接口 /api/judgment-cases?offset= 不算。
    if (request.method() === 'GET' && /\/api\/judgment-cases\/[^/?]+(\?|$)/.test(url)) singleCaseReads.push(url);
  });
  await page.goto('/write?date=2026-11-02');
  await page.getByRole('textbox', { name: '日记正文' })
    .fill('改方案和散步之间，我选了散步。\n读书和跑步之间，我选了读书。');
  await page.getByRole('button', { name: '整理判断', exact: true }).click();
  const nav = page.locator('nav[aria-label="选择事件"]');
  await expect(nav).toContainText('事件 1 / 2', { timeout: 30_000 });
  await page.getByRole('button', { name: '下一个事件', exact: true }).click();
  await expect(nav).toContainText('事件 2 / 2');
  expect(batchCalls).toHaveLength(1);
  expect(singleCaseReads).toHaveLength(0);
});

for (const total of [21, 41]) {
  test(`${total} 项：真实面板按固定页长收集，完整清单每页相同，末个事件可访问`, async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });
    const fixture = makeFixture({ date: '2026-11-03' });
    const refs = caseRefs(total);
    const bodies: BatchRequestBody[] = [];
    await routeInsights(page, fixture, route => route.fulfill({ json: buildInsights(fixture, refs) }));
    await page.route('**/api/processing/*/cases/batch', async route => {
      const body = route.request().postDataJSON() as BatchRequestBody;
      bodies.push(body);
      await route.fulfill({ json: pageFor(fixture, refs, body) });
    });
    await mountPanel(page, fixture);
    const panel = page.getByTestId('judgment-batch-harness');
    const nav = panel.locator('nav[aria-label="选择事件"]');
    await expect(nav).toContainText(`事件 1 / ${total}`, { timeout: 20_000 });

    const expectedPages = Math.ceil(total / 20);
    expect(bodies).toHaveLength(expectedPages);
    expect(bodies.map(body => body.offset)).toEqual(Array.from({ length: expectedPages }, (_, index) => index * 20));
    for (const body of bodies) {
      // 每页都发完整有序清单，不能只发切片。
      expect(body.case_refs).toHaveLength(total);
      expect(body.case_refs.map(ref => ref.case_id)).toEqual(refs.map(ref => ref.case_id));
      expect(body.revision_id).toBe(fixture.revisionId);
      expect(body.recipe_version).toBe(fixture.recipeVersion);
      expect(body.input_hash).toBe(fixture.inputHash);
    }
    expect(bodies[0]!.read_instance).toBeNull();
    for (const body of bodies.slice(1)) expect(body.read_instance).toBe(FIXTURE_READ_INSTANCE);

    for (let index = 2; index <= total; index += 1) {
      await panel.getByRole('button', { name: '下一个事件', exact: true }).click();
      await expect(nav).toContainText(`事件 ${index} / ${total}`);
    }
  });
}

test('第二页延迟：首批不显示成完整或空结果，释放末页后一次出现全量', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  const fixture = makeFixture({ date: '2026-11-04' });
  const refs = caseRefs(21);
  let release: (() => void) | undefined;
  const held = new Promise<void>(resolve => { release = resolve; });
  const offsets: number[] = [];
  await routeInsights(page, fixture, route => route.fulfill({ json: buildInsights(fixture, refs) }));
  await page.route('**/api/processing/*/cases/batch', async route => {
    const body = route.request().postDataJSON() as BatchRequestBody;
    offsets.push(body.offset);
    if (body.offset === 20) await held;
    await route.fulfill({ json: pageFor(fixture, refs, body) }).catch(() => {});
  });
  try {
    await mountPanel(page, fixture);
    const panel = page.getByTestId('judgment-batch-harness');
    await expect.poll(() => offsets.length, { intervals: [20] }).toBe(2);
    await expect(panel.getByText('正在读取整理结果…')).toBeVisible();
    await expect(panel.getByText('这次没有可生成选择题的事件')).toHaveCount(0);
    await expect(panel.locator('.judgment-motion')).toHaveCount(0);
    release!();
    await expect(panel.locator('nav[aria-label="选择事件"]')).toContainText('事件 1 / 21', { timeout: 20_000 });
  } finally {
    release!();
  }
});

test('第二页延迟期间切换日期：旧读取不回写，也不再发后页', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  const first = makeFixture({ date: '2026-11-05', revisionId: 'fixture-revision-0001' });
  const second = makeFixture({ date: '2026-11-06', revisionId: 'fixture-revision-0002', diary: 'fixture-diary-0002' });
  const refs = caseRefs(41);
  let release: (() => void) | undefined;
  const held = new Promise<void>(resolve => { release = resolve; });
  const calls: { revision: string; offset: number }[] = [];
  await routeInsights(page, [first, second], (route, fixture) => {
    return route.fulfill({ json: buildInsights(fixture, refs) });
  });
  await page.route('**/api/processing/*/cases/batch', async route => {
    const body = route.request().postDataJSON() as BatchRequestBody;
    const isSecond = body.revision_id === second.revisionId;
    calls.push({ revision: body.revision_id, offset: body.offset });
    if (!isSecond && body.offset === 20) await held;
    const fixture = isSecond ? second : first;
    await route.fulfill({
      json: pageFor(fixture, refs, body, {}, index => (isSecond ? `新选项 ${index + 1}` : `选项 ${index + 1}`)),
    }).catch(() => {});
  });
  try {
    await mountPanel(page, first, [second]);
    expect(await page.evaluate(key => JSON.parse(localStorage.getItem(key) ?? 'null'), `pensieve-judgment:${second.date}`)).toEqual(buildSavedRecord(second));
    const panel = page.getByTestId('judgment-batch-harness');
    await expect.poll(() => calls.filter(call => call.revision === first.revisionId).length, { intervals: [20] }).toBe(2);
    // 切换日期：旧读取失效，新日期重新读取并收集。
    await page.evaluate((nextDate) => {
      window.dispatchEvent(new CustomEvent('judgment-batch:date', { detail: { date: nextDate } }));
    }, second.date);
    await expect.poll(() => calls.filter(call => call.revision === second.revisionId).length, { intervals: [20] }).toBe(3);
    release!();
    await expect(panel.getByRole('radio', { name: '新选项 1', exact: true })).toBeVisible({ timeout: 20_000 });
    // 旧读取不再发后页。
    await page.waitForTimeout(1200);
    expect(calls.filter(call => call.revision === first.revisionId).length).toBe(2);
    expect(calls.some(call => call.revision === first.revisionId && call.offset === 40)).toBe(false);
    await expect(panel.getByRole('radio', { name: '选项 1', exact: true })).toHaveCount(0);
  } finally {
    release!();
  }
});

test('第二页首次 502：500 毫秒后只重试同页一次，身份与偏移不变且不重复追加', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  const fixture = makeFixture({ date: '2026-11-07' });
  const refs = caseRefs(21);
  const calls: { offset: number; at: number; refs: number; readInstance: string | null }[] = [];
  let failed = false;
  await routeInsights(page, fixture, route => route.fulfill({ json: buildInsights(fixture, refs) }));
  await page.route('**/api/processing/*/cases/batch', async route => {
    const body = route.request().postDataJSON() as BatchRequestBody;
    calls.push({ offset: body.offset, at: Date.now(), refs: body.case_refs.length, readInstance: body.read_instance });
    if (body.offset === 20 && !failed) {
      failed = true;
      await route.fulfill({ status: 502, json: { detail: { code: 'upstream_unavailable', message: '上游暂时不可用', retryable: true } } });
      return;
    }
    await route.fulfill({ json: pageFor(fixture, refs, body) });
  });
  await mountPanel(page, fixture);
  const panel = page.getByTestId('judgment-batch-harness');
  await expect(panel.locator('nav[aria-label="选择事件"]')).toContainText('事件 1 / 21', { timeout: 20_000 });
  const retried = calls.filter(call => call.offset === 20);
  expect(retried).toHaveLength(2);
  expect(retried[0]!.readInstance).toBe(retried[1]!.readInstance);
  expect(retried[0]!.refs).toBe(21);
  expect(retried[1]!.refs).toBe(21);
  expect(retried[1]!.at - retried[0]!.at).toBeGreaterThanOrEqual(450);
  // 成功那次只追加一次：总案例数仍是 21。
  await expect(panel.locator('nav[aria-label="选择事件"]')).toContainText('事件 1 / 21');
});

test('第二页连续失败：第二次后不再请求，显示手动刷新且没有 2.5 秒回环', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  const fixture = makeFixture({ date: '2026-11-08' });
  const refs = caseRefs(21);
  let insightsCalls = 0;
  const calls: number[] = [];
  await routeInsights(page, fixture, route => {
    insightsCalls += 1;
    return route.fulfill({ json: buildInsights(fixture, refs) });
  });
  await page.route('**/api/processing/*/cases/batch', async route => {
    const body = route.request().postDataJSON() as BatchRequestBody;
    calls.push(body.offset);
    if (body.offset === 20) {
      await route.fulfill({ status: 502, json: { detail: { code: 'upstream_unavailable', message: '上游暂时不可用', retryable: true } } });
      return;
    }
    await route.fulfill({ json: pageFor(fixture, refs, body) });
  });
  await mountPanel(page, fixture);
  const panel = page.getByTestId('judgment-batch-harness');
  await expect(panel.getByRole('alert')).toContainText('上游暂时不可用', { timeout: 20_000 });
  await expect(panel.getByRole('button', { name: '刷新结果', exact: true })).toBeVisible();
  await expect(panel.locator('.judgment-motion')).toHaveCount(0);
  const before = calls.length;
  await expectNoPublishedResult(page);
  // 负向窗口跨越旧的 2.5 秒轮询周期：稳定失败不得被反复重跑。
  await page.waitForTimeout(3500);
  expect(calls.length).toBe(before);
  expect(insightsCalls).toBe(1);
});

const httpFailures: { status: number; body: unknown; expected: string }[] = [
  { status: 500, body: { detail: { code: 'stored_result_invalid', message: '存储结果已损坏', retryable: false } }, expected: '存储结果已损坏' },
  { status: 429, body: { detail: { code: 'rate_limited', message: '请求过于频繁', retryable: true } }, expected: '请求过于频繁' },
  { status: 422, body: { detail: [{ loc: ['body', 'case_refs'], msg: 'field required', type: 'missing' }] }, expected: '请求参数不合法' },
];

for (const failure of httpFailures) {
  test(`HTTP ${failure.status}：立即停止自动重试并给出可读错误`, async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });
    const fixture = makeFixture({ date: '2026-11-09' });
    const refs = caseRefs(21);
    const calls: number[] = [];
    await routeInsights(page, fixture, route => route.fulfill({ json: buildInsights(fixture, refs) }));
    await page.route('**/api/processing/*/cases/batch', async route => {
      const body = route.request().postDataJSON() as BatchRequestBody;
      calls.push(body.offset);
      if (body.offset === 20) {
        await route.fulfill({ status: failure.status, json: failure.body });
        return;
      }
      await route.fulfill({ json: pageFor(fixture, refs, body) });
    });
    await mountPanel(page, fixture);
    const panel = page.getByTestId('judgment-batch-harness');
    const alert = panel.getByRole('alert');
    await expect(alert).toContainText(failure.expected, { timeout: 20_000 });
    await expect(alert).not.toContainText('[object Object]');
    await expect(panel.getByRole('button', { name: '刷新结果', exact: true })).toBeVisible();
    await expectNoPublishedResult(page);
    // 不自动重试：跨过旧的 2.5 秒周期也不再有请求。
    await page.waitForTimeout(3000);
    expect(calls.filter(offset => offset === 20)).toHaveLength(1);
  });
}

test('重试等待期间被取消：不再发出同页第二次请求', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  const fixture = makeFixture({ date: '2026-11-10' });
  const refs = caseRefs(21);
  const calls: number[] = [];
  let firstFailure: (() => void) | undefined;
  const failed = new Promise<void>(resolve => { firstFailure = resolve; });
  await routeInsights(page, fixture, route => route.fulfill({ json: buildInsights(fixture, refs) }));
  await page.route('**/api/processing/*/cases/batch', async route => {
    const body = route.request().postDataJSON() as BatchRequestBody;
    calls.push(body.offset);
    if (body.offset === 20 && calls.filter(offset => offset === 20).length === 1) {
      await route.fulfill({ status: 502, json: { detail: { code: 'upstream_unavailable', message: '上游暂时不可用', retryable: true } } });
      firstFailure!();
      return;
    }
    await route.fulfill({ json: pageFor(fixture, refs, body) });
  });
  await mountPanel(page, fixture);
  await failed;
  // 500 毫秒重试等待开始后立刻取消本次读取。
  await page.evaluate(() => {
    window.dispatchEvent(new CustomEvent('judgment-batch:date', { detail: { date: '2026-11-11' } }));
  });
  await page.waitForTimeout(1500);
  expect(calls.filter(offset => offset === 20)).toHaveLength(1);
});

test('首次版本冲突：重读一次洞察并从 offset 0 重启；第二次冲突停止并显示手动刷新', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  const fixture = makeFixture({ date: '2026-11-12' });
  const refs = caseRefs(21);
  let insightsCalls = 0;
  const bodies: BatchRequestBody[] = [];
  await routeInsights(page, fixture, route => {
    insightsCalls += 1;
    return route.fulfill({ json: buildInsights(fixture, refs) });
  });
  await page.route('**/api/processing/*/cases/batch', async route => {
    const body = route.request().postDataJSON() as BatchRequestBody;
    bodies.push(body);
    if (bodies.length <= 2) {
      await route.fulfill({ status: 409, json: { detail: { code: 'case_version_conflict', message: '案例版本已变化', retryable: false } } });
      return;
    }
    await route.fulfill({ json: pageFor(fixture, refs, body) });
  });
  await mountPanel(page, fixture);
  const panel = page.getByTestId('judgment-batch-harness');
  await expect(panel.getByRole('alert')).toContainText('案例版本已变化', { timeout: 20_000 });
  await expect(panel.getByRole('button', { name: '刷新结果', exact: true })).toBeVisible();
  await expect(panel.locator('.judgment-motion')).toHaveCount(0);
  // 一次重读洞察 + 两次批量请求（首次冲突 + 从 offset 0 重启后的冲突）。
  expect(insightsCalls).toBe(2);
  expect(bodies).toHaveLength(2);
  expect(bodies[0]!.offset).toBe(0);
  expect(bodies[0]!.read_instance).toBeNull();
  expect(bodies[1]!.offset).toBe(0);
  expect(bodies[1]!.read_instance).toBeNull();
  // 负向窗口跨越旧的 2.5 秒轮询周期：不得变成无限重启。
  await page.waitForTimeout(3500);
  expect(bodies).toHaveLength(2);
  expect(insightsCalls).toBe(2);
});

const protocolCases: {
  name: string;
  /** 变异落在哪一页：跨页一致性（摘要、读取实例）只能与前一页比对。 */
  offset: number;
  mutate: (args: { fixture: BatchFixture; refs: CaseRefFixture[]; body: BatchRequestBody; page: Record<string, unknown> }) => Record<string, unknown>;
}[] = [
  { name: '提前完成', offset: 0, mutate: ({ page }) => ({ ...page, complete: true }) },
  { name: '错误后续偏移', offset: 0, mutate: ({ page }) => ({ ...page, next_offset: 999 }) },
  { name: '清单摘要不一致', offset: 20, mutate: ({ page }) => ({ ...page, manifest_hash: 'cd'.repeat(32) }) },
  {
    name: '处理身份不一致',
    offset: 0,
    mutate: ({ page }) => ({
      ...page,
      processing: { ...(page.processing as Record<string, unknown>), run_id: 'other-run-0001' },
    }),
  },
  { name: '案例缺项', offset: 0, mutate: ({ page }) => ({ ...page, cases: (page.cases as unknown[]).slice(0, 19) }) },
  {
    name: '案例版本错误',
    offset: 0,
    mutate: ({ page }) => ({
      ...page,
      cases: (page.cases as Record<string, unknown>[]).map((item, index) => (index === 0 ? { ...item, case_version: 99 } : item)),
    }),
  },
  { name: '读取实例不一致', offset: 20, mutate: ({ page }) => ({ ...page, read_instance: 'other-read-instance' }) },
];

for (const scenario of protocolCases) {
  test(`协议异常：${scenario.name} 不发布暂存案例`, async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });
    const fixture = makeFixture({ date: '2026-11-13' });
    const refs = caseRefs(21);
    await routeInsights(page, fixture, route => route.fulfill({ json: buildInsights(fixture, refs) }));
    await page.route('**/api/processing/*/cases/batch', async route => {
      const body = route.request().postDataJSON() as BatchRequestBody;
      const built = pageFor(fixture, refs, body);
      await route.fulfill({ json: body.offset === scenario.offset ? scenario.mutate({ fixture, refs, body, page: built }) : built });
    });
    await mountPanel(page, fixture);
    const panel = page.getByTestId('judgment-batch-harness');
    await expect(panel.getByRole('alert')).toBeVisible({ timeout: 20_000 });
    await expect(panel.locator('.judgment-motion')).toHaveCount(0);
    await expect(panel.getByText('这次没有可生成选择题的事件')).toHaveCount(0);
    await expect(panel.getByRole('button', { name: '刷新结果', exact: true })).toBeVisible();
  });
}

test('末页处理状态已变化：丢弃待发布案例并按真实状态显示', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  const fixture = makeFixture({ date: '2026-11-14' });
  const refs = caseRefs(21);
  let insightsCalls = 0;
  await routeInsights(page, fixture, route => {
    insightsCalls += 1;
    // 末页发现状态已变后重读洞察：这次返回真实状态 stale。
    return route.fulfill({ json: buildInsights(fixture, refs, insightsCalls === 1 ? 'preview_ready' : 'stale') });
  });
  await page.route('**/api/processing/*/cases/batch', async route => {
    const body = route.request().postDataJSON() as BatchRequestBody;
    const isLast = body.offset + 20 >= refs.length;
    await route.fulfill({ json: pageFor(fixture, refs, body, isLast ? { state: 'stale' } : {}) });
  });
  await mountPanel(page, fixture);
  const panel = page.getByTestId('judgment-batch-harness');
  await expect(panel.getByText('原文已更新，请重新整理。')).toBeVisible({ timeout: 20_000 });
  await expect(panel.locator('.judgment-motion')).toHaveCount(0);
  expect(insightsCalls).toBe(2);
});

test('单案例正文超过 512KiB：完整收集，不截断也不额外分页', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  const fixture = makeFixture({ date: '2026-11-15' });
  const refs = caseRefs(1);
  const huge = '长'.repeat(600 * 1024) + '完整尾部🙂';
  let requests = 0;
  await routeInsights(page, fixture, route => route.fulfill({ json: buildInsights(fixture, refs) }));
  await page.route('**/api/processing/*/cases/batch', async route => {
    requests += 1;
    const body = route.request().postDataJSON() as BatchRequestBody;
    await route.fulfill({ json: pageFor(fixture, refs, body, {}, index => (index === 0 ? huge : `选项 ${index + 1}`)) });
  });
  await mountPanel(page, fixture);
  const panel = page.getByTestId('judgment-batch-harness');
  const firstChoice = panel.locator('label.judgment-choice').first();
  await expect(firstChoice).toBeVisible({ timeout: 30_000 });
  expect(requests).toBe(1);
  const text = (await firstChoice.textContent()) ?? '';
  expect(text.length).toBe(huge.length);
  expect(text).toBe(huge);
  expect(text.endsWith('完整尾部🙂')).toBe(true);
});

test('零清单：合法空结果，不发案例请求', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  const fixture = makeFixture({ date: '2026-11-16' });
  let requests = 0;
  await routeInsights(page, fixture, route => route.fulfill({ json: buildInsights(fixture, []) }));
  await page.route('**/api/processing/*/cases/batch', route => {
    requests += 1;
    return route.fulfill({ json: buildBatchPage(fixture, { offset: 0, total: 0, cases: [], complete: true, nextOffset: null }) });
  });
  await mountPanel(page, fixture);
  const panel = page.getByTestId('judgment-batch-harness');
  await expect(panel.getByText('这次没有可生成选择题的事件，不需要补造选项。')).toBeVisible({ timeout: 20_000 });
  expect(requests).toBe(0);
});

test('prepare 真正挂起时立即终止旧41项读取，同日新提交只发布新回执', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  const old = makeFixture({ date: '2026-11-17' });
  const next = makeFixture({ ...old, revisionId: 'new-revision', runId: 'new-run', body: '同日新正文' });
  const refs = caseRefs(41);
  let releasePage = () => {};
  const held = new Promise<void>(resolve => { releasePage = resolve; });
  const calls: { revision: string; offset: number }[] = [];
  let captures = 0;
  await routeInsights(page, [old, next], (route, fixture) => route.fulfill({ json: buildInsights(fixture, refs) }));
  await page.route('**/api/processing/*/cases/batch', async route => {
    const body = route.request().postDataJSON() as BatchRequestBody;
    calls.push({ revision: body.revision_id, offset: body.offset });
    if (body.revision_id === old.revisionId && body.offset === 20) await held;
    const fixture = body.revision_id === old.revisionId ? old : next;
    await route.fulfill({ json: pageFor(fixture, refs, body, {}, i => `${fixture.body}选项${i}`) }).catch(() => {});
  });
  await page.route('**/api/diaries/*/capture', route => {
    captures += 1;
    expect(new URL(route.request().url()).pathname).toBe(`/api/diaries/${next.diary}/capture`);
    expect(route.request().postDataJSON()).toEqual(buildSavedRecord(next).request);
    return route.fulfill({ json: buildSavedRecord(next).receipt });
  });
  try {
    await mountPanel(page, old);
    const panel = page.getByTestId('judgment-batch-harness');
    await expect.poll(() => calls.length).toBe(2);
    await configurePrepare(page, next, 'held-flush', { hold: true });
    await panel.getByRole('button', { name: '整理判断', exact: true }).click();
    await expect(panel).toHaveAttribute('data-prepare-started', 'held-flush');
    releasePage();
    await page.waitForTimeout(800);
    expect(captures).toBe(0);
    expect(calls.filter(call => call.revision === old.revisionId).map(call => call.offset)).toEqual([0, 20]);
    await expectNoPublishedResult(page);
    await releasePrepare(page, 'held-flush');
    await expect(panel.getByRole('radio', { name: '同日新正文选项0', exact: true })).toBeVisible();
    expect(captures).toBe(1);
    expect(calls.filter(call => call.revision === next.revisionId).map(call => call.offset)).toEqual([0, 20, 40]);
    await expect(panel.locator('nav[aria-label="选择事件"]')).toContainText('事件 1 / 41');
  } finally {
    releasePage();
    await releasePrepare(page, 'held-flush');
  }
});

for (const leave of ['date', 'unmount'] as const) {
  test(`prepare 挂起后${leave === 'date' ? '换日' : '卸载'}：旧准备完成不发 capture，不清除新提交的 busy`, async ({ page }) => {
    const first = makeFixture({ date: '2026-11-18' });
    const second = makeFixture({ date: '2026-11-19', diary: 'second-diary', revisionId: 'second-revision', runId: 'second-run' });
    const captureDiaries: string[] = [];
    await routeInsights(page, [first, second], (route, fixture) => route.fulfill({ json: buildInsights(fixture, []) }));
    await page.route('**/api/diaries/*/capture', route => {
      captureDiaries.push(new URL(route.request().url()).pathname);
      return route.fulfill({ json: buildSavedRecord(second).receipt });
    });
    try {
      await mountPanel(page, first, [second]);
      const panel = page.getByTestId('judgment-batch-harness');
      await configurePrepare(page, first, 'old-prepare', { hold: true });
      await panel.getByRole('button', { name: '整理判断', exact: true }).click();
      await expect(panel).toHaveAttribute('data-prepare-started', 'old-prepare');
      if (leave === 'date') {
        await switchDate(page, second.date);
        await configurePrepare(page, second, 'new-prepare', { hold: true });
        await panel.getByRole('button', { name: '整理判断', exact: true }).click();
        await expect(panel).toHaveAttribute('data-prepare-started', 'new-prepare');
        await releasePrepare(page, 'old-prepare');
        await page.waitForTimeout(200);
        await expect(panel.getByRole('button', { name: '正在提交…', exact: true })).toBeDisabled();
        expect(captureDiaries).toEqual([]);
        await releasePrepare(page, 'new-prepare');
        await expect(panel.getByRole('button', { name: '整理判断', exact: true })).toBeEnabled();
        expect(captureDiaries).toEqual([`/api/diaries/${second.diary}/capture`]);
        expect(await page.evaluate(key => JSON.parse(localStorage.getItem(key) ?? 'null'), `pensieve-judgment:${first.date}`)).toEqual(buildSavedRecord(first));
      } else {
        await page.evaluate(() => window.dispatchEvent(new Event('judgment-batch:unmount')));
        await releasePrepare(page, 'old-prepare');
        await page.waitForTimeout(200);
        await expect(panel.locator('.judgment-panel')).toHaveCount(0);
        expect(captureDiaries).toEqual([]);
      }
    } finally {
      await releasePrepare(page, 'old-prepare');
      await releasePrepare(page, 'new-prepare');
    }
  });
}

for (const lateFailure of [false, true]) {
  test(`迟到 capture ${lateFailure ? '失败' : '成功'}不覆盖新日期，也不结束新日期正在进行的提交`, async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });
    const first = makeFixture({ date: '2026-11-20' });
    const second = makeFixture({ date: '2026-11-21', diary: 'later-diary', revisionId: 'later-revision', runId: 'later-run' });
    const late = makeFixture({ ...first, revisionId: 'late-revision', runId: 'late-run' });
    const fresh = makeFixture({ ...second, revisionId: 'fresh-revision', runId: 'fresh-run', body: '新的日期正文' });
    let releaseOld = () => {};
    let releaseNew = () => {};
    const oldHeld = new Promise<void>(resolve => { releaseOld = resolve; });
    const newHeld = new Promise<void>(resolve => { releaseNew = resolve; });
    const captureDiaries: string[] = [];
    await routeInsights(page, [first, second, fresh], (route, fixture) => route.fulfill({ json: buildInsights(fixture, fixture === fresh ? caseRefs(1) : []) }));
    await page.route('**/api/processing/*/cases/batch', route => route.fulfill({
      json: pageFor(fresh, caseRefs(1), route.request().postDataJSON() as BatchRequestBody, {}, () => '新日期选项'),
    }));
    await page.route('**/api/diaries/*/capture', async route => {
      const pathname = new URL(route.request().url()).pathname;
      captureDiaries.push(pathname);
      const isOld = pathname === `/api/diaries/${first.diary}/capture`;
      await (isOld ? oldHeld : newHeld);
      await route.fulfill(isOld && lateFailure
        ? { status: 500, json: { detail: '旧日期提交失败' } }
        : { json: buildSavedRecord(isOld ? late : fresh).receipt }).catch(() => {});
    });
    try {
      await mountPanel(page, first, [second]);
      const panel = page.getByTestId('judgment-batch-harness');
      await configurePrepare(page, first, 'old-capture');
      await panel.getByRole('button', { name: '整理判断', exact: true }).click();
      await expect.poll(() => captureDiaries.length).toBe(1);
      await switchDate(page, second.date);
      await configurePrepare(page, fresh, 'new-capture');
      await panel.getByRole('button', { name: '整理判断', exact: true }).click();
      await expect.poll(() => captureDiaries.length).toBe(2);
      releaseOld();
      await page.waitForTimeout(200);
      await expect(panel.getByRole('button', { name: '正在提交…', exact: true })).toBeDisabled();
      await expect(panel.getByRole('alert')).toHaveCount(0);
      await expectNoPublishedResult(page);
      expect(await page.evaluate(key => JSON.parse(localStorage.getItem(key) ?? 'null').receipt, `pensieve-judgment:${first.date}`)).toBeUndefined();
      releaseNew();
      await expect(panel.getByRole('radio', { name: '新日期选项', exact: true })).toBeVisible();
      expect(await page.evaluate(key => JSON.parse(localStorage.getItem(key) ?? 'null'), `pensieve-judgment:${second.date}`)).toEqual(buildSavedRecord(fresh));
    } finally { releaseOld(); releaseNew(); }
  });
}

test('读取实例冲突：丢弃已收页，仅重读一次洞察并用新实例从零收集', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  const fixture = makeFixture({ date: '2026-11-25' });
  const refs = caseRefs(21);
  let reads = 0;
  const requests: BatchRequestBody[] = [];
  const newInstance = 'new-read-instance';
  await routeInsights(page, fixture, route => { reads += 1; return route.fulfill({ json: buildInsights(fixture, refs) }); });
  await page.route('**/api/processing/*/cases/batch', route => {
    const body = route.request().postDataJSON() as BatchRequestBody;
    requests.push(body);
    if (requests.length === 2) return route.fulfill({ status: 409, json: {
      detail: { code: 'read_identity_changed', message: '读取实例已变化', retryable: false },
    } });
    return route.fulfill({ json: pageFor(fixture, refs, body, reads === 2 ? { readInstance: newInstance } : {},
      i => `${reads === 2 ? '重读' : '旧页'}选项${i}`) });
  });
  await mountPanel(page, fixture);
  const panel = page.getByTestId('judgment-batch-harness');
  await expect(panel.getByRole('radio', { name: '重读选项0', exact: true })).toBeVisible();
  expect(reads).toBe(2);
  expect(requests.map(item => item.offset)).toEqual([0, 20, 0, 20]);
  expect(requests.map(item => item.read_instance)).toEqual([null, FIXTURE_READ_INSTANCE, null, newInstance]);
  await expect(panel.getByRole('radio', { name: '旧页选项0', exact: true })).toHaveCount(0);
  await expect(panel.locator('nav[aria-label="选择事件"]')).toContainText('事件 1 / 21');
  await page.waitForTimeout(2800);
  expect(requests).toHaveLength(4);
});

test('prepare 保存失败可见且不重启旧读取，下一次同日提交仍可成功', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  const old = makeFixture({ date: '2026-11-22' });
  const next = makeFixture({ ...old, revisionId: 'after-save-error', runId: 'after-save-error-run' });
  let insightsCalls = 0;
  let captures = 0;
  await routeInsights(page, [old, next], (route, fixture) => {
    insightsCalls += 1;
    return route.fulfill({ json: buildInsights(fixture, []) });
  });
  await page.route('**/api/diaries/*/capture', route => { captures += 1; return route.fulfill({ json: buildSavedRecord(next).receipt }); });
  await mountPanel(page, old);
  const panel = page.getByTestId('judgment-batch-harness');
  await expect(panel.getByText('这次没有可生成选择题的事件，不需要补造选项。')).toBeVisible();
  await configurePrepare(page, next, 'save-failed', { hold: true, error: '草稿保存失败测试' });
  try {
    await panel.getByRole('button', { name: '整理判断', exact: true }).click();
    await expect(panel).toHaveAttribute('data-prepare-started', 'save-failed');
    await releasePrepare(page, 'save-failed');
    await expect(panel.getByRole('alert')).toHaveText('草稿保存失败测试');
    await expectNoPublishedResult(page);
    await page.waitForTimeout(2800);
    expect(captures).toBe(0);
    expect(insightsCalls).toBe(1);
    await configurePrepare(page, next, 'save-recovered');
    await panel.getByRole('button', { name: '整理判断', exact: true }).click();
    await expect(panel.getByText('这次没有可生成选择题的事件，不需要补造选项。')).toBeVisible();
    expect(captures).toBe(1);
    expect(insightsCalls).toBe(2);
  } finally { await releasePrepare(page, 'save-failed'); }
});

for (const phase of ['initial', 'reload'] as const) {
  test(`${phase} 非 ready 洞察身份错误：不显示错误提交状态、不发布案例`, async ({ page }) => {
    const fixture = makeFixture({ date: '2026-11-23' });
    const foreign = makeFixture({ ...fixture, revisionId: 'foreign-revision', runId: 'foreign-run' });
    const refs = caseRefs(21);
    let reads = 0;
    let batches = 0;
    await routeInsights(page, fixture, route => {
      reads += 1;
      return route.fulfill({ json: phase === 'initial' || reads > 1
        ? buildInsights(foreign, refs, 'terminal_failed') : buildInsights(fixture, refs) });
    });
    await page.route('**/api/processing/*/cases/batch', route => {
      batches += 1;
      const body = route.request().postDataJSON() as BatchRequestBody;
      return route.fulfill({ json: pageFor(fixture, refs, body, body.offset === 20 ? { state: 'stale' } : {}) });
    });
    await mountPanel(page, fixture);
    const panel = page.getByTestId('judgment-batch-harness');
    await expect(panel.getByRole('alert')).toContainText('版本不一致');
    await expect(panel.getByRole('button', { name: '重试整理', exact: true })).toHaveCount(0);
    await expectNoPublishedResult(page);
    await page.waitForTimeout(2800);
    expect(reads).toBe(phase === 'initial' ? 1 : 2);
    expect(batches).toBe(phase === 'initial' ? 0 : 2);
  });
}

for (const field of ['options', 'usage', 'question', 'field_evidence'] as const) {
  test(`身份正确但缺少 ${field}：稳定读取失败，不让渲染崩溃`, async ({ page }) => {
    const fixture = makeFixture({ date: '2026-11-24' });
    const refs = caseRefs(1);
    const pageErrors: string[] = [];
    page.on('pageerror', error => pageErrors.push(error.message));
    let calls = 0;
    await routeInsights(page, fixture, route => route.fulfill({ json: buildInsights(fixture, refs) }));
    await page.route('**/api/processing/*/cases/batch', route => {
      calls += 1;
      const built = pageFor(fixture, refs, route.request().postDataJSON() as BatchRequestBody);
      const cases = built.cases as Record<string, unknown>[];
      delete cases[0]![field];
      return route.fulfill({ json: built });
    });
    await mountPanel(page, fixture);
    const panel = page.getByTestId('judgment-batch-harness');
    await expect(panel.getByRole('alert')).toContainText('案例结构不完整');
    await expect(panel.getByRole('button', { name: '刷新结果', exact: true })).toBeVisible();
    await expectNoPublishedResult(page);
    await page.waitForTimeout(2800);
    expect(calls).toBe(1);
    expect(pageErrors).toEqual([]);
  });
}
