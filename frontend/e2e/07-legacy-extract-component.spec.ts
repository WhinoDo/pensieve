import { expect, test, type Page } from '@playwright/test';

// DiaryPage is retained for compatibility, but /diary redirects to /write.
// Mount the existing component without adding a production route.
async function mountLegacy(page: Page, date: string) {
  await page.goto(`/write?date=${date}`);
  await expect(page.getByRole('textbox', { name: '日记正文' })).toBeVisible();
  await page.addScriptTag({ type: 'module', url: '/e2e/fixtures/legacy-extract.tsx' });
  const host = page.getByTestId('legacy-extract-harness');
  await expect(host.getByTestId('diary-list')).toBeVisible();
  return host;
}

const result = { accepted: 0, rejected: 0, rows: [], extracted_count: 0 };

test('保留的旧组件：断网后复用键，202 等待后同键取结果', async ({ page }) => {
  const date = '2026-11-10';
  const created = await page.request.post('/api/diaries', { data: { diary_date: date, content: 'synthetic client retry' } });
  expect(created.status()).toBe(201);
  const diary = await created.json();
  const keys: string[] = [];
  await page.route(`**/api/diaries/${diary.id}/extract`, async route => {
    const body = route.request().postDataJSON(); keys.push(body.idempotency_key);
    expect(body.expected_version).toBe(diary.version);
    if (keys.length === 1) await route.abort('failed');
    else await route.fulfill({ status: keys.length === 2 ? 202 : 200,
      json: keys.length === 2 ? { job_id: 'synthetic-job', status: 'running' } : result });
  });
  await page.route('**/api/jobs/synthetic-job', route => route.fulfill({ json: { status: 'succeeded' } }));
  const host = await mountLegacy(page, '2026-11-15');
  await host.getByTestId('diary-list').getByRole('button').filter({ hasText: date }).click();
  await expect(host.getByTestId('diary-content')).toHaveValue('synthetic client retry');
  await host.getByTestId('diary-extract').click();
  await expect(host.getByTestId('diary-extract')).toBeEnabled();
  expect(keys).toHaveLength(1);
  await host.getByTestId('diary-extract').click();
  await expect.poll(() => keys.length).toBe(3);
  await expect(host.getByTestId('diary-extract')).toBeEnabled();
  expect(keys[0]).toBeTruthy(); expect(new Set(keys).size).toBe(1);
});

test('切换日记时取消旧请求，迟到响应不覆盖当前详情', async ({ page }) => {
  const dates = ['2026-11-11', '2026-11-12'];
  const diaries = [];
  for (const date of dates) {
    const response = await page.request.post('/api/diaries', { data: { diary_date: date, content: `synthetic ${date}` } });
    expect(response.status()).toBe(201); diaries.push(await response.json());
  }
  let release: () => void = () => {};
  let entered = false;
  const gate = new Promise<void>(resolve => { release = resolve; });
  let lateDetailReads = 0;
  page.on('request', request => {
    if (entered && request.method() === 'GET' && request.url().endsWith(`/api/diaries/${diaries[0].id}`)) lateDetailReads++;
  });
  await page.route(`**/api/diaries/${diaries[0].id}/extract`, async route => {
    entered = true; await gate;
    await route.fulfill({ json: result }).catch(() => {}); // Aborted browser transport may already be gone.
  });
  try {
    const host = await mountLegacy(page, '2026-11-16');
    await host.getByTestId('diary-list').getByRole('button').filter({ hasText: dates[0] }).click();
    await expect(host.getByTestId('diary-content')).toHaveValue(`synthetic ${dates[0]}`);
    await host.getByTestId('diary-extract').click();
    await expect.poll(() => entered).toBe(true);
    await host.getByTestId('diary-list').getByRole('button').filter({ hasText: dates[1] }).click();
    await expect(host.getByTestId('diary-content')).toHaveValue(`synthetic ${dates[1]}`);
    release();
    await expect(host.getByTestId('diary-extract')).toBeEnabled();
    await page.waitForTimeout(300); // Negative window for the released old response and its follow-up GET.
    expect(lateDetailReads).toBe(0);
    await expect(host.getByTestId('diary-date')).toHaveValue(dates[1]!);
  } finally { release(); }
});
