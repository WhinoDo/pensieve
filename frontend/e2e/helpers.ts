import { expect, type Page } from '@playwright/test';
import { E2E_PASSWORD, LEGACY_LABEL_ROUTE } from './constants';

export { E2E_PASSWORD };

/** 登录（已有会话则跳过），等待标注页就绪。 */
export async function login(page: Page, password = E2E_PASSWORD): Promise<void> {
  await page.goto(LEGACY_LABEL_ROUTE);
  const box = page.getByRole('textbox', { name: '密码' });
  const heading = page.getByRole('heading', { name: '待回答' });
  // 先等「已登录」或「登录框」其一出现：两者皆缺失说明页面未就绪，直接失败，
  // 而不是静默跳过登录、最后在无关的标题断言上超时。
  await expect(box.or(heading).first()).toBeVisible();
  if (await box.isVisible()) {
    await box.fill(password);
    await page.getByRole('button', { name: '登录' }).click();
  }
  await expect(heading).toBeVisible();
}

/** 断言 toast 出现指定文案（自动重试，避免读到上一条 toast 的残留文案）。 */
export async function expectToast(page: Page, text: string): Promise<void> {
  // 页面可同时展示多个 status；通知断言只读取共享 Toast 容器。
  const toast = page.locator('#toast[role="status"]');
  await expect(toast).toBeVisible();
  await expect(toast).toContainText(text, { timeout: 5_000 });
}

/** 在页面会话内调用后端 API（带 Cookie）。 */
export async function apiInPage<T>(page: Page, path: string, init?: RequestInit): Promise<T> {
  return page.evaluate(
    async ({ path, init }) => {
      const response = await fetch(path, {
        credentials: 'same-origin',
        ...init,
        // 调用方 headers 与默认头合并，而不是整体覆盖丢掉 Content-Type。
        headers: {
          'Content-Type': 'application/json',
          ...Object.fromEntries(new Headers(init?.headers)),
        },
      });
      if (!response.ok) {
        // 带上响应体前段，便于定位后端错误；空体/读取失败时退化为状态码。
        const body = await response.text().catch(() => '');
        throw new Error(`${path} → ${response.status}${body ? `：${body.slice(0, 300)}` : ''}`);
      }
      return response.json() as Promise<T>;
    },
    { path, init },
  );
}
