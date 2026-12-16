import { expect, test as setup } from '@playwright/test';
import { AUTH_STATE, E2E_PASSWORD } from './constants';

/** 每次运行登录一次并保存会话，供后续测试项目复用（避免触发登录限流）。 */
setup('建立会话', async ({ page }) => {
  await page.goto('/write');
  await page.getByRole('textbox', { name: '密码' }).fill(E2E_PASSWORD);
  await page.getByRole('button', { name: '登录' }).click();
  // 显式断言登录成功（写作页正文编辑器就绪），失败时给出明确信号而非裸超时。
  await expect(page.getByRole('textbox', { name: '日记正文' })).toBeVisible();
  await page.context().storageState({ path: AUTH_STATE });
});
