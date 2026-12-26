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

  test('对话输入框多卡累计附件队列、胶囊悬停摘要与防误触附言发送弹窗', async ({ page }) => {
    await page.setViewportSize({ width: 460, height: 860 });
    const fileUrl = `${pathToFileURL(APP_HTML_PATH).href}?demo_seed=1&theme=dark`;
    await page.goto(fileUrl);

    const attachBtn = page.getByTestId('mcp-attach-context-btn');
    await expect(attachBtn).toHaveText('📎 全图放入输入框');

    // 1. 选中第一张卡片并放入输入框：按钮切换为「✓ 已在输入框 · 移出」，出现待发胶囊队列条
    await page.getByTestId('mcp-outline-card-dbg_h1').click();
    await expect(attachBtn).toHaveText('📎 放入输入框');
    await attachBtn.click();
    await expect(attachBtn).toHaveText('✓ 已在输入框 · 移出');

    const stagedStrip = page.getByTestId('mcp-staged-strip');
    await expect(stagedStrip).toBeVisible();
    await expect(stagedStrip).toContainText('已在输入框 (1)');
    const pillH1 = page.getByTestId('mcp-staged-pill-dbg_h1');
    await expect(pillH1).toHaveAttribute('title', /\[根因分支 A · 🔵已定位\]/);

    // 2. 选中跨分支第二张公式卡：按钮提示「📎 追加进输入框 (1)」，点击后累计为 2 张而不覆盖第 1 张
    await page.getByTestId('mcp-outline-card-dbg_formula').click();
    await expect(attachBtn).toHaveText('📎 追加进输入框 (1)');
    await attachBtn.click();
    await expect(stagedStrip).toContainText('已在输入框 (2)');
    await expect(page.getByTestId('mcp-staged-pill-dbg_h1')).toBeVisible();
    await expect(page.getByTestId('mcp-staged-pill-dbg_formula')).toBeVisible();

    // 也支持通过大纲卡片右上角回形针快捷按钮追加第 3 张踩坑卡
    await page.getByTestId('mcp-stage-btn-dbg_pitfall').click();
    await expect(stagedStrip).toContainText('已在输入框 (3)');

    // 单颗胶囊点击 × 移出后保留其余 2 张
    await page.getByTestId('mcp-unstage-pill-dbg_pitfall').click();
    await expect(stagedStrip).toContainText('已在输入框 (2)');

    // 3. 点击「💬 附言发给 Agent」不会单次盲发，而是弹出附言确认框，支持快捷指令芯片 + 自定义补充说明
    const composeTrigger = page.getByTestId('mcp-compose-send-btn');
    await expect(composeTrigger).toBeVisible();
    await composeTrigger.click();

    const composePopover = page.getByTestId('mcp-compose-popover');
    await expect(composePopover).toBeVisible();
    await expect(composePopover).toContainText('将携带已选 2 张卡片因果链发给 Agent');

    await page.getByTestId('mcp-compose-preset-minimal_fix').click();
    const composeInput = page.getByTestId('mcp-compose-input');
    await expect(composeInput).toHaveValue(/最小侵入的修改方案/);
    await composeInput.fill('请重点检查 run_in_threadpool 的事务边界，先给最小方案。');

    await page.getByTestId('mcp-compose-submit-btn').click();
    await expect(composePopover).toBeHidden();
    await expect(stagedStrip).toBeHidden();
    await expect(page.locator('.mcp-toast')).toContainText('已携带 2 张卡片因果链与附言发给 Agent');
  });

  test('左上角画板切换器支持多轮连续往返切板且不会遗留 busy=true 置灰锁死', async ({ page }) => {
    await page.setViewportSize({ width: 460, height: 860 });
    const fileUrl = `${pathToFileURL(APP_HTML_PATH).href}?demo_seed=1&theme=dark`;
    await page.goto(fileUrl);

    const pickerBtn = page.getByTestId('mcp-board-picker-btn');
    const triageBtn = page.getByTestId('mcp-open-triage-btn');

    await expect(pickerBtn).toBeEnabled();
    await expect(pickerBtn).toContainText('SSE 阻塞与检索踩坑复盘');

    // 第 1 次切板：切到《新知识精读：RadixAttention 前缀缓存机制》
    await pickerBtn.click();
    await page
      .getByRole('option', { name: /新知识精读：RadixAttention 前缀缓存机制/ })
      .click();

    await expect(pickerBtn).toContainText('RadixAttention 前缀缓存机制');
    await expect(page.getByTestId('mcp-outline-card-rx_root')).toBeVisible();
    // 验证 busy 令牌已彻底释放，依赖 !busy 的按钮与切换器均未置灰锁死
    await expect(pickerBtn).toBeEnabled();
    await expect(triageBtn).toBeEnabled();

    // 第 2 次切板：切回《Agent 协同排障：SSE 阻塞与检索踩坑复盘》
    await pickerBtn.click();
    await page
      .getByRole('option', { name: /Agent 协同排障：SSE 阻塞与检索踩坑复盘/ })
      .click();

    await expect(pickerBtn).toContainText('SSE 阻塞与检索踩坑复盘');
    await expect(page.getByTestId('mcp-outline-card-dbg_root')).toBeVisible();
    await expect(pickerBtn).toBeEnabled();
    await expect(triageBtn).toBeEnabled();
  });

  test('防误触附言弹窗边界回归：IME 输入法选词保护、组合态中途关闭复位、Shift+Enter 换行、快捷芯片幂等与切板自动收起', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 460, height: 860 });
    const fileUrl = `${pathToFileURL(APP_HTML_PATH).href}?demo_seed=1&theme=dark`;
    await page.goto(fileUrl);

    await page.getByTestId('mcp-outline-card-dbg_fix').click();
    const composeTrigger = page.getByTestId('mcp-compose-send-btn');
    await composeTrigger.click();

    const composePopover = page.getByTestId('mcp-compose-popover');
    const composeInput = page.getByTestId('mcp-compose-input');
    await expect(composePopover).toBeVisible();

    // 1. 快捷芯片连点两次保持幂等，不重复拼接相同提示词
    const edgeChip = page.getByTestId('mcp-compose-preset-edge_tests');
    await edgeChip.click();
    const singleChipVal = await composeInput.inputValue();
    await edgeChip.click();
    await expect(composeInput).toHaveValue(singleChipVal);

    // 2. Shift+Enter 仅插入换行，绝不误触发发送
    await composeInput.focus();
    await page.keyboard.press('Shift+Enter');
    await page.keyboard.type('补充第二行约束');
    await expect(composePopover).toBeVisible();
    await expect(composeInput).toHaveValue(`${singleChipVal}\n补充第二行约束`);

    // 3. IME 中文输入法 composing 期间按 Enter 与 Escape 均被安全拦截，不误发送、不误关窗
    await composeInput.evaluate((el) => {
      el.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }));
      el.dispatchEvent(
        new KeyboardEvent('keydown', {
          key: 'Enter',
          keyCode: 229,
          bubbles: true,
          cancelable: true,
        }),
      );
      el.dispatchEvent(
        new KeyboardEvent('keydown', {
          key: 'Escape',
          keyCode: 229,
          bubbles: true,
          cancelable: true,
        }),
      );
    });
    await expect(composePopover).toBeVisible();

    // 4. 模拟 composing 尚未结束时用户直接点击「取消」卸载弹窗：重开后 composing 锁必须已清零，Escape 与 Enter 恢复正常响应
    await page.getByTestId('mcp-compose-cancel-btn').click();
    await expect(composePopover).toBeHidden();

    await composeTrigger.click();
    await expect(composePopover).toBeVisible();
    // 草稿在误关后仍保留不丢字
    await expect(composeInput).toContainText('补充第二行约束');

    // Escape 正常关闭弹窗
    await composeInput.focus();
    await page.keyboard.press('Escape');
    await expect(composePopover).toBeHidden();

    // 5. 弹窗展开期间切换画板，弹窗自动安全收起，防止把旧画板附言错发到新画板
    await composeTrigger.click();
    await expect(composePopover).toBeVisible();
    await page.getByTestId('mcp-board-picker-btn').click();
    await page
      .getByRole('option', { name: /新知识精读：RadixAttention 前缀缓存机制/ })
      .click();
    await expect(composePopover).toBeHidden();

    // 在新画板选中卡片后重开弹窗，非 composing 态按裸 Enter 正常提交并清空草稿
    await page.getByTestId('mcp-outline-card-rx_root').click();
    await composeTrigger.click();
    await expect(composePopover).toBeVisible();
    await composeInput.fill('核对 RadixAttention 前缀字节不可变边界');
    await composeInput.press('Enter');
    await expect(composePopover).toBeHidden();
    await expect(page.locator('.mcp-toast')).toContainText('已将');

    // 6. 切换到 2D 图谱视图，验证插件图谱卡片表面直接渲染可点击的「📄 文件:行号」源码跳转胶囊
    await page.getByTestId('mcp-view-graph-btn').click();
    const graphAnchorChip = page.getByTestId(
      'mcp-graph-anchor-rx_root-realtime-thinking-graph.md:42',
    );
    await expect(graphAnchorChip).toBeVisible();
    await graphAnchorChip.click();
    await expect(page.locator('.mcp-toast')).toContainText(
      'docs/architecture/realtime-thinking-graph.md:42',
    );
  });
});
