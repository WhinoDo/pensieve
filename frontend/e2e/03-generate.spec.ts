import { expect, test } from '@playwright/test';
import { LEGACY_LABEL_ROUTE } from './constants';
import { expectToast, login } from './helpers';

test.describe('智能出题', () => {
  test('填提示词 → 模板出题 → 预览卡片 → 覆盖缺口面板', async ({ page }) => {
    await login(page);
    await page.goto('/generate');
    await expect(page.getByRole('heading', { name: '智能出题' })).toBeVisible();

    await page
      .getByRole('textbox', { name: '你希望考察什么场景？' })
      .fill('周末想彻底收拾厨房，但朋友约了下午看电影；昨晚没睡好，精力有限。请构造 2–3 个候选行动的取舍题，时间压力中等，允许信息不全。');
    await page.getByRole('combobox', { name: '出题方式' }).selectOption({ label: '仅模板' });
    await page.getByRole('combobox', { name: '侧重场景' }).selectOption({ label: '任务冲突' });
    await page.getByRole('spinbutton', { name: '生成数量' }).fill('3');

    await page.getByRole('button', { name: '生成题目' }).click();
    const status = page.getByTestId('generate-status');
    await expect(status).toContainText('已生成 3 题（template');
    await expect(status).toContainText('已应用场景提示词');
    await expectToast(page, '已加入 3 道待答题');
    await expect(page.locator('.preview-card')).toHaveCount(3);

    // 覆盖缺口：条件面板 + chip 应用到侧栏条件
    await page.getByRole('button', { name: '查看覆盖缺口' }).click();
    const panel = page.getByTestId('coverage-panel');
    await expect(panel).toBeVisible();
    await expect(panel).toContainText('energy —');
    await panel.getByRole('button', { name: /energy=high/ }).click();
    await expect(page.getByRole('combobox', { name: '能量档' })).toHaveValue('high');
    await expectToast(page, '已应用到侧重条件');
    await panel.getByRole('button', { name: '收起' }).click();
    await expect(page.getByTestId('coverage-panel')).toHaveCount(0);
  });

  test('生成结果进入待答队列（侧栏可见）', async ({ page }) => {
    await login(page);
    await page.goto('/generate');
    await page.getByRole('spinbutton', { name: '生成数量' }).fill('2');
    await page.getByRole('button', { name: '生成题目' }).click();
    await expect(page.getByTestId('generate-status')).toContainText('已生成 2 题');

    await page.goto(LEGACY_LABEL_ROUTE);
    await expect(page.getByRole('heading', { name: '待回答' })).toBeVisible();
    const pending = await page.evaluate(async () => {
      const response = await fetch('/api/records?filter=pending', { credentials: 'same-origin' });
      return (await response.json()).records.length;
    });
    expect(pending).toBeGreaterThanOrEqual(2);
  });
});
