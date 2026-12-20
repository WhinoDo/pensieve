import { expect, type Page } from '@playwright/test';
import { E2E_PASSWORD, WRITE_ROUTE } from './constants';

export { E2E_PASSWORD };

/** 登录（已有会话则跳过），等待写作与思考图谱主页面就绪。 */
export async function login(page: Page, password = E2E_PASSWORD): Promise<void> {
  await page.goto(WRITE_ROUTE);
  const box = page.getByRole('textbox', { name: '密码' });
  const editor = page.getByRole('textbox', { name: '日记正文' });
  await expect(box.or(editor).first()).toBeVisible();
  if (await box.isVisible()) {
    await box.fill(password);
    await page.getByRole('button', { name: '登录' }).click();
  }
  await expect(editor).toBeVisible();
}

/** 在页面会话内调用后端 API（带 Cookie）。 */
export async function apiInPage<T>(page: Page, path: string, init?: RequestInit): Promise<T> {
  return page.evaluate(
    async ({ path, init }) => {
      const response = await fetch(path, {
        credentials: 'same-origin',
        ...init,
        headers: {
          'Content-Type': 'application/json',
          ...Object.fromEntries(new Headers(init?.headers)),
        },
      });
      if (!response.ok) {
        const body = await response.text().catch(() => '');
        throw new Error(`${path} → ${response.status}${body ? `：${body.slice(0, 300)}` : ''}`);
      }
      return response.json() as Promise<T>;
    },
    { path, init },
  );
}
