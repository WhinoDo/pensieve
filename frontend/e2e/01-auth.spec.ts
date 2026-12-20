import { expect, test } from '@playwright/test';
import { E2E_PASSWORD } from './constants';
import { login } from './helpers';

test.describe('登录门与路由退役重定向', () => {
  test('错误密码提示，正确密码进入写作页、刷新免登录且支持退出会话', async ({ page }) => {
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

    await page.getByRole('button', { name: '退出' }).click();
    await expect(page.getByRole('textbox', { name: '密码' })).toBeVisible();
  });

  test('根路径及历史退役路由自动平滑重定向到现代入口', async ({ page }) => {
    await login(page);
    await page.goto('/');
    await page.waitForURL('**/write');
    await expect(page).toHaveURL(/\/write$/);

    await page.goto('/diary');
    await page.waitForURL('**/write');
    await expect(page).toHaveURL(/\/write$/);

    await page.goto('/generate');
    await page.waitForURL('**/write');
    await expect(page).toHaveURL(/\/write$/);

    await page.goto('/label');
    await page.waitForURL('**/answer');
    await expect(page).toHaveURL(/\/answer$/);

    await page.goto('/label-legacy');
    await page.waitForURL('**/answer');
    await expect(page).toHaveURL(/\/answer$/);
  });
});
