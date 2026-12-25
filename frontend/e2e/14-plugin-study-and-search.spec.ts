import path from 'node:path';
import { pathToFileURL, fileURLToPath } from 'node:url';
import { expect, test } from '@playwright/test';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const APP_HTML_FILE = path.resolve(__dirname, '..', '..', 'tools', 'mcp-app', 'pensieve-app.html');

test.describe('插件窄侧栏新知识原文精读摘录生卡与跨全库经验召回工作台', () => {
  test('支持 420px 侧栏跨全库召回历史踩坑候选卡，以及打开挂载文献按章节摘录生成带精确偏移的公式与踩坑子卡', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 420, height: 860 });
    const appFileUrl = `${pathToFileURL(APP_HTML_FILE).href}?demo_seed=1`;
    await page.goto(appFileUrl);

    await expect(page.getByTestId('mcp-outline-view')).toBeVisible();
    await expect(page.getByTestId('mcp-outline-card-dbg_source_doc')).toBeVisible();

    // 1. 切换「本板 ⇄ 🌐 全库」搜索历史踩坑并一键引为虚线待确认候选卡
    await page.getByTestId('mcp-search-scope-toggle').click();
    await expect(page.getByTestId('mcp-search-scope-toggle')).toContainText('全库');

    await page.getByTestId('mcp-search-input').fill('溢出页');
    await expect(page.getByTestId('mcp-global-search-results')).toBeVisible();
    await expect(page.getByTestId('mcp-global-hit-0')).toContainText('历史踩坑');

    await page.getByTestId('mcp-cite-hit-0').click();
    // 自动返回当前画板大纲并以虚线 candidate 隔离呈现
    await expect(page.getByTestId('mcp-outline-view')).toBeVisible();
    await expect(page.locator('.mcp-outline-card.is-candidate')).toHaveCount(2);

    // 2. 点击文献卡片上的「📖 精读原文」，按章节浏览并一键摘录生成带 KaTeX 渲染的公式子卡
    await page.getByTestId('mcp-open-ref-dbg_source_doc').click();
    const reader = page.getByTestId('mcp-ref-reader-sheet');
    await expect(reader).toBeVisible();
    await expect(reader).toContainText('3 个偏移分块');

    // 从第 2 个分块一键摘录生成公式卡
    await page.getByTestId('mcp-spawn-chunk-1-formula').click();
    await page.getByTestId('mcp-ref-reader-close-btn').click();
    await expect(reader).toBeHidden();

    // 切换到「📚 知识&公式」筛选芯片，验证新摘录的公式卡已生成并完成 KaTeX 排版渲染
    await page.getByTestId('mcp-filter-knowledge').click();
    await expect(page.locator('.mcp-outline-formula .katex').first()).toBeVisible();
    await expect(page.getByTestId('mcp-outline-view')).toContainText('缓存收益与命中率公式');
  });
});
