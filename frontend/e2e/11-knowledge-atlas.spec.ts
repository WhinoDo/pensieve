import { expect, test } from '@playwright/test';

test.describe('桌面端跨画板宏观知识谱系与文献共引工作台', () => {
  test('单快照加载跨画板共引网络、多透镜筛选并一键下钻直达目标画板具体语义卡片', async ({ page }) => {
    await page.setViewportSize({ width: 1400, height: 880 });

    // 在浏览器环境中激活桌面壳层（同 06-desktop-workspace.spec.ts 标准夹具）
    await page.route('**/src/api/base.ts*', async (route) => {
      const response = await route.fetch();
      const source = await response.text();
      await route.fulfill({
        response,
        body: source.replace(
          /export const isLocalDesktop = [\s\S]*?;/,
          'export const isLocalDesktop = true;',
        ),
      });
    });

    await page.addInitScript(() => {
      localStorage.setItem('pensieve-theme', 'dark');
      Object.defineProperty(navigator, 'platform', { value: 'MacIntel' });
      Object.assign(window, {
        pensieveWorkspace: {
          setTheme: () => {},
          onCommand: () => () => {},
        },
      });
    });

    // 通过真实后端接口灌入 2 张共引思考画板与 1 篇共享参考文献
    const docRes = await page.request.post('/api/thinking/knowledge/quick-add', {
      data: {
        title: 'SGLang RadixAttention E2E Reference',
        content: 'RadixAttention shares KV cache prefixes across tree-structured LLM calls.',
        kb_mode: 'context',
      },
    });
    expect(docRes.ok()).toBeTruthy();
    const docId = (await docRes.json()).document.id as string;

    const boardARes = await page.request.post('/api/thinking/boards', {
      data: {
        title: 'E2E 谱系画板 A：前缀缓存策略',
        body: '分析多分支前缀对齐与未闭环淘汰阈值',
      },
    });
    expect(boardARes.ok()).toBeTruthy();
    const boardAId = (await boardARes.json()).board_id as string;

    const boardBRes = await page.request.post('/api/thinking/boards', {
      data: {
        title: 'E2E 谱系画板 B：显存预算公式',
        body: '推导双模型显存驻留水位公式',
      },
    });
    expect(boardBRes.ok()).toBeTruthy();
    const boardBId = (await boardBRes.json()).board_id as string;

    await page.request.post('/api/thinking/checkpoints', {
      data: {
        diary_id: boardAId,
        diary_body_snapshot: '分析多分支前缀对齐与未闭环淘汰阈值',
        branch_name: 'main',
        graph: {
          version: 1,
          nodes: [
            {
              id: 'n-a-open-issue',
              kind: 'issue',
              label: '冷分支 RadixAttention 前缀何时触发驱逐？',
              tag: '前缀树缓存',
              stage: 'committed',
              origin: 'body',
            },
          ],
          edges: [],
        },
      },
    });

    await page.request.post('/api/thinking/checkpoints', {
      data: {
        diary_id: boardBId,
        diary_body_snapshot: '推导双模型显存驻留水位公式',
        branch_name: 'main',
        graph: {
          version: 1,
          nodes: [
            {
              id: 'n-b-root',
              kind: 'issue',
              label: '双模型 RadixAttention 显存上界如何约束？',
              tag: '前缀树缓存',
              stage: 'committed',
              origin: 'body',
            },
            {
              id: 'n-b-target-formula',
              kind: 'formula',
              label: '双模型安全显存预算核心结论公式',
              latex: 'M_{safe} = 0.72 M_{gpu}',
              parent_id: 'n-b-root',
              tag: '前缀树缓存',
              stage: 'committed',
              origin: 'body',
            },
            {
              id: 'n-b-conc',
              kind: 'conclusion',
              label: '预留 28% 显存可零抖动承载 0.6B 门控并发',
              parent_id: 'n-b-root',
              tag: '前缀树缓存',
              stage: 'committed',
              origin: 'body',
            },
          ],
          edges: [
            { id: 'e-b-1', from: 'n-b-root', to: 'n-b-target-formula', kind: 'supports' },
            { id: 'e-b-2', from: 'n-b-root', to: 'n-b-conc', kind: 'resolves' },
          ],
        },
      },
    });

    await page.request.post('/api/thinking/references/attach', {
      data: {
        diary_id: boardAId,
        node_id: 'n-a-open-issue',
        doc_id: docId,
        role: 'attached_ref',
        create_source_node: false,
        anchor_quote: 'shares KV cache prefixes',
      },
    });
    await page.request.post('/api/thinking/references/attach', {
      data: {
        diary_id: boardBId,
        node_id: 'n-b-conc',
        doc_id: docId,
        role: 'attached_ref',
        create_source_node: false,
        anchor_quote: 'tree-structured LLM calls',
      },
    });

    // 1. 打开画板 A 并点击顶栏「跨画板知识谱系」入口
    await page.goto(`/write?board=${boardAId}`);
    await expect(page.locator(`.tg-card-shell[data-node-id="n-a-open-issue"]`)).toBeVisible({
      timeout: 8000,
    });

    await page.getByTestId('desktop-open-atlas-btn').click();
    const modal = page.getByTestId('knowledge-atlas-modal');
    await expect(modal).toBeVisible();
    await expect(page.getByTestId('knowledge-atlas-summary')).toContainText('共引文献');

    // 2. 点击共引文献核心锚点，检查右侧跨画板引用对照表同时展示画板 A 与画板 B
    await page.getByTestId(`atlas-doc-node-${docId}`).click();
    const inspector = page.getByTestId('knowledge-atlas-inspector');
    await expect(inspector).toContainText('SGLang RadixAttention E2E Reference');
    await expect(inspector).toContainText('跨画板引用对照表');
    await expect(inspector).toContainText('E2E 谱系画板 A：前缀缓存策略');
    await expect(inspector).toContainText('E2E 谱系画板 B：显存预算公式');

    // 3. 切换至「∑ 公式与推导」透镜，点击画板 B 圆盘并在右侧一键直达其公式卡片
    await page.getByTestId('atlas-lens-formulas').click();
    await page.getByTestId(`atlas-hub-node-${boardBId}`).click();
    await expect(inspector).toContainText('双模型安全显存预算核心结论公式');

    await page.getByTestId('atlas-jump-card-n-b-target-formula').click();
    await expect(modal).not.toBeVisible();

    // 4. 验证已跨画板跳转至画板 B 且目标公式卡片自动激活聚焦
    await expect(page).toHaveURL(new RegExp(`board=${boardBId}`));
    const targetCard = page.locator('.tg-card-shell[data-node-id="n-b-target-formula"]');
    await expect(targetCard).toBeVisible({ timeout: 8000 });
    await expect(targetCard).toContainText('双模型安全显存预算核心结论公式');
  });
});
