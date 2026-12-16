import { expect, test } from '@playwright/test';
import { E2E_PASSWORD } from './constants';
import { login } from './helpers';

test.describe('登录门', () => {
  test('错误密码提示，正确密码进入写作页且刷新免登录', async ({ page }) => {
    await page.goto('/write');
    const box = page.getByRole('textbox', { name: '密码' });
    await expect(box).toBeVisible();

    await box.fill('wrong-pass');
    await page.getByRole('button', { name: '登录' }).click();
    await expect(page.getByRole('alert')).toContainText('密码错误');

    await box.fill(E2E_PASSWORD);
    await page.getByRole('button', { name: '登录' }).click();
    await expect(page.getByRole('textbox', { name: '日记正文' })).toBeVisible();

    await page.reload();
    await expect(page.getByRole('textbox', { name: '日记正文' })).toBeVisible();
    await expect(page.getByRole('textbox', { name: '密码' })).toHaveCount(0);
  });

  test('已登录用户从根路径重定向到写作页', async ({ page }) => {
    await login(page);
    await page.goto('/');
    await page.waitForURL('**/write');
    await expect(page).toHaveURL(/\/write$/);
  });
});
