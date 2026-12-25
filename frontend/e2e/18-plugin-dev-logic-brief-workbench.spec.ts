import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { expect, test } from '@playwright/test';

const APP_HTML_PATH = path.resolve(
  import.meta.dirname,
  '../../tools/mcp-app/pensieve-app.html',
);

test.describe('Iteration 19 — 插件窄侧栏开发逻辑脉络梳理、卡点轮转与防坑攻关简报工作台', () => {
  test('460px 插件侧栏：零模型拆解开发调用脉络、一键轮转下一卡点、检视因果链与踩坑护栏并注入防坑实现简报', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 460, height: 860 });
    const fileUrl = `${pathToFileURL(APP_HTML_PATH).href}?demo_seed=1&theme=dark`;
    await page.goto(fileUrl);

    // 1. 验证窄侧栏自动进入大纲视图并显示实时攻关进度条与「⏭ 下一卡点」按钮
    await expect(page.getByTestId('mcp-dev-progress-strip')).toBeVisible();
    const nextBlockerBtn = page.getByTestId('mcp-next-blocker-btn');
    await expect(nextBlockerBtn).toBeVisible();
    await nextBlockerBtn.click();
    await expect(page.locator('.mcp-toast')).toContainText('卡点');

    // 2. 打开「⚡ 拆堆栈/Diff」，点击「⛓️ 示例调用脉络」零模型生成顺序调用链、卡点与踩坑护栏
    await page.getByTestId('mcp-open-triage-btn').click();
    const triageSheet = page.getByTestId('mcp-triage-sheet');
    await expect(triageSheet).toBeVisible();
    await page.getByTestId('mcp-triage-sample-flow').click();
    await expect(page.getByTestId('mcp-triage-kind-pill')).toContainText('开发调用脉络');
    await page.getByTestId('mcp-triage-submit-btn').click();
    await expect(triageSheet).toBeHidden();

    // 新生成的调用链卡点出现在大纲中，点击该卡点选中它
    const flowBlockerCard = page
      .locator('.mcp-outline-card')
      .filter({ hasText: '同请求重复两次扫描 80 行 dataset_items JSON' })
      .first();
    await expect(flowBlockerCard).toBeVisible();
    await flowBlockerCard.click();

    // 3. 打开「🧭 脉络·简报」面板，核对根到当前卡点的 3 步上游因果链与关联踩坑护栏
    await page.getByTestId('mcp-open-logic-brief-btn').click();
    const briefSheet = page.getByTestId('mcp-logic-brief-sheet');
    await expect(briefSheet).toBeVisible();
    await expect(
      briefSheet.locator('.mcp-logic-sec-title', { hasText: '上游执行与因果链' }),
    ).toBeVisible();
    await expect(
      briefSheet.locator('.mcp-logic-sec-title', { hasText: '关联踩坑护栏' }),
    ).toBeVisible();
    await expect(briefSheet).toContainText('撤回或更正记忆必须 0ms 立即失效');

    // 4. 切换简报模式（防坑实现 -> 验收清单 -> 防坑实现），并点击「✓ 已解决」原地闭环当前卡点
    await page.getByTestId('mcp-brief-mode-verification').click();
    await expect(page.getByTestId('mcp-brief-preview')).toContainText('[Pensieve 验收清单简报]');
    await page.getByTestId('mcp-brief-mode-anti_pitfall_impl').click();
    await expect(page.getByTestId('mcp-brief-preview')).toContainText('[Pensieve 防坑实现简报]');

    const verifyInlineBtn = briefSheet.getByRole('button', { name: '✓ 已解决' }).first();
    await expect(verifyInlineBtn).toBeVisible();
    await verifyInlineBtn.click();

    // 5. 一键注入 Agent 上下文并切到 2D 图谱检视完整拓扑
    await page.getByTestId('mcp-inject-brief-btn').click();
    await expect(page.locator('.mcp-toast')).toContainText('防坑实现简报');
    await page.getByTestId('mcp-logic-brief-close-btn').click();

    await page.getByTestId('mcp-view-graph-btn').click();
    await expect(page.locator('.react-flow__node').first()).toBeVisible();
  });
});
