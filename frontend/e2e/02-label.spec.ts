import { expect, test } from '@playwright/test';
import { apiInPage, expectToast, login } from './helpers';
import type { RecordItem } from '../src/types/label';

/** 标注全流程：空状态 → 种子 → 答题确认 → 跳过/找回 → 编辑器 → 新建 → 待答空状态。
 * 串行执行，各步共享同一次性数据库的状态推进。 */
test.describe.configure({ mode: 'serial' });

test.describe('标注全流程', () => {
  let seeded = false;

  test('空库显示「还没有任何记录」空状态', async ({ page }) => {
    await login(page);
    const empty = page.getByTestId('empty-none');
    await expect(empty).toBeVisible();
    await expect(empty).toContainText('还没有任何记录');
    await expect(empty.getByRole('button', { name: '添加生活题' })).toBeVisible();
  });

  test('种子生活题后进入答题面板并完成确认（gold 落库）', async ({ page }) => {
    await login(page);
    await page.getByRole('button', { name: '添加生活题' }).click();
    await expectToast(page, '生活题：新增 30，已存在 0');
    seeded = true;

    await expect(page.locator('.case-item')).toHaveCount(30);
    await expect(page.getByTestId('current-record-title')).not.toBeEmpty();

    // 答题：选项 A + 理由 → 确认
    await page.getByRole('radio', { name: /^A ·/ }).check();
    await page.getByText('选择理由（可选，不进入模型输入）').click();
    await page.getByPlaceholder('写下你做这个选择的取舍原则').fill('时间紧，先做必做项');
    await page.getByRole('button', { name: '确认答案并下一条' }).click();
    await expectToast(page, '已确认并保存');

    // 侧栏「已确认」筛选可见该记录
    await page.getByRole('button', { name: '已确认', exact: true }).click();
    await expect(page.locator('.case-item')).toHaveCount(1);

    // gold + 理由按契约落库
    const done = await apiInPage<{ records: { row: { gold: Record<string, { answer: string }>; annotation?: { reason?: string } } }[] }>(
      page,
      '/api/records?filter=done',
    );
    expect(done.records).toHaveLength(1);
    expect(done.records[0].row.gold.next_action.answer).toBe('A');
    expect(done.records[0].row.annotation?.reason).toBe('时间紧，先做必做项');

    await page.getByRole('button', { name: '全部', exact: true }).click();
  });

  test('跳过后可在「已跳过」找回（确认弹窗）', async ({ page }) => {
    await login(page);
    await page.getByRole('button', { name: '待回答', exact: true }).click();
    // 打开第一条待答并跳过
    await page.locator('.case-item').first().click();
    const skippedTitle = await page.getByTestId('current-record-title').textContent();
    await page.getByRole('button', { name: '这题不回答，跳过' }).click();
    await expectToast(page, '已跳过，可在「已跳过」找回');

    await page.getByRole('button', { name: '已跳过', exact: true }).click();
    await expect(page.locator('.case-item')).toHaveCount(1);

    // 点击被跳过记录 → 应用内确认框 → 恢复待答
    await page.locator('.case-item').first().click();
    const dialog = page.getByRole('dialog');
    await expect(dialog).toBeVisible();
    await expect(dialog).toContainText('重新加入待回答？');
    await dialog.getByRole('button', { name: '确定' }).click();

    await expect(page.locator('.case-item')).toHaveCount(0); // 不再是已跳过
    const pending = await apiInPage<{ records: unknown[] }>(page, '/api/records?filter=pending');
    const titles = await apiInPage<{ records: RecordItem[] }>(
      page,
      '/api/records?filter=all',
    );
    void skippedTitle;
    expect(pending.records.length).toBeGreaterThan(0);
    expect(titles.records.length).toBe(30);
  });

  test('编辑器预填、修改并保存', async ({ page }) => {
    await login(page);
    await page.getByRole('button', { name: '待回答', exact: true }).click();
    await page.locator('.case-item').first().click();
    await page.getByRole('button', { name: '编辑场景' }).click();
    await expect(page.getByRole('heading', { name: '编辑场景' })).toBeVisible();

    const goal = page.getByLabel('当前目标');
    const original = await goal.getAttribute('value');
    expect(original).not.toBe('');

    await goal.fill('E2E：编辑器改过的目标');
    await page.getByRole('button', { name: '保存场景，开始回答' }).click();
    await expectToast(page, '场景已保存');
    await expect(page.getByTestId('current-record-title')).toHaveText(/编辑器改过的目标/);
    await expect(page.locator('.context-pairs').getByText('E2E：编辑器改过的目标')).toBeVisible();
  });

  test('新建真实场景并保存', async ({ page }) => {
    await login(page);
    await page.getByRole('button', { name: '＋ 新建真实场景' }).click();
    await expect(page.getByRole('heading', { name: '新建真实场景' })).toBeVisible();

    await page.getByLabel('可用分钟').fill('25');
    await page.getByLabel('精力 / 睡眠 / 情绪').fill('状态平稳');
    await page.getByLabel('当前目标').fill('E2E 新建：散步还是先洗澡');
    await page.getByLabel('固定安排与硬约束（一行一条）').fill('九点熄灯');
    await page.getByLabel('行动').nth(0).fill('先散步放松');
    await page.getByLabel('行动').nth(1).fill('先洗澡省时间');

    await page.getByRole('button', { name: '保存场景，开始回答' }).click();
    await expectToast(page, '场景已保存');
    await expect(page.getByTestId('current-record-title')).toHaveText(/散步还是先洗澡/);
    await expect(page.locator('.case-item', { hasText: '散步还是先洗澡' })).toHaveCount(1);
  });

  test('待答清空后显示「还没有待回答的场景」空状态', async ({ page }) => {
    await login(page);
    // 批量跳过除当前外的全部待答（构造「只剩一条」），再由 UI 跳过最后一条
    await page.getByTestId('current-record-title').waitFor({ state: 'visible' });
    const currentTitle = await page.getByTestId('current-record-title').textContent();
    await apiInPage<{ records: RecordItem[] }>(page, '/api/records?filter=pending').then(async ({ records }) => {
      for (const record of records) {
        if (record.row.state.current_goal === currentTitle) continue;
        expect(record.version).toBeTruthy();
        await apiInPage(page, `/api/records/${record.row.id}/skip`, {
          method: 'POST',
          body: JSON.stringify({ skipped: true, expected_version: record.version }),
        });
      }
    });

    await page.reload();
    await login(page);
    await page.getByRole('button', { name: '这题不回答，跳过' }).click();
    const empty = page.getByTestId('empty-pending');
    await expect(empty).toBeVisible();
    await expect(empty).toContainText('还没有待回答的场景');
    await expect(empty.getByRole('link', { name: '智能出题' })).toBeVisible();
    expect(await page.getByTestId('empty-none').count()).toBe(0);
  });
});
