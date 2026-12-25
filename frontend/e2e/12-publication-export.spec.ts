import { expect, test } from '@playwright/test';

test.describe('出版级研究汇编报告、自适应矢量 SVG 与日记图谱全格式导出工作台', () => {
  test('支持研究汇编 (.dossier.md) 文献脚注即时预览复制，以及自适应矢量 SVG 明暗双底色实时检验', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1380, height: 880 });

    // 1. 灌入 1 篇旁路文献与 1 张含公式、未闭环议题与踩坑锚点的思考画板
    const docRes = await page.request.post('/api/thinking/knowledge/quick-add', {
      data: {
        title: 'SGLang RadixAttention Export Benchmark Paper',
        content: 'Immutable prefix blocks guarantee deterministic KV cache reuse across branches.',
        kb_mode: 'sidecar',
      },
    });
    expect(docRes.ok()).toBeTruthy();
    const docId = (await docRes.json()).document.id as string;

    const boardRes = await page.request.post('/api/thinking/boards', {
      data: {
        title: 'E2E 出版级研究汇编导出画板',
        body: '验证结论速览、公式推导与参考文献脚注一体化输出。',
      },
    });
    expect(boardRes.ok()).toBeTruthy();
    const boardId = (await boardRes.json()).board_id as string;

    await page.request.post('/api/thinking/checkpoints', {
      data: {
        diary_id: boardId,
        diary_body_snapshot: '验证结论速览、公式推导与参考文献脚注一体化输出。',
        branch_name: 'main',
        graph: {
          nodes: [
            {
              id: 'n-exp-root',
              kind: 'issue',
              label: '如何将多分支思考图谱一键导出为可发表的技术研究汇编？',
              tag: '研究汇编',
              stage: 'committed',
              origin: 'body',
            },
            {
              id: 'n-exp-open',
              kind: 'issue',
              label: '跨画板批量合集导出的目录层级深度阈值待定',
              tag: '待决边界',
              parent_id: 'n-exp-root',
              stage: 'committed',
              origin: 'body',
            },
            {
              id: 'n-exp-conc',
              kind: 'conclusion',
              label: '单遍拓扑扫描可同时输出结论速览、待闭环清单与 GFM 文献脚注',
              tag: '核心结论',
              parent_id: 'n-exp-root',
              stage: 'committed',
              origin: 'body',
            },
            {
              id: 'n-exp-formula',
              kind: 'formula',
              label: '分带二分避障时间复杂度',
              latex: 'T(V, E) = O(V \\log V + E \\log V)',
              parent_id: 'n-exp-conc',
              stage: 'committed',
              origin: 'body',
            },
          ],
          edges: [
            { id: 'ee1', from: 'n-exp-root', to: 'n-exp-open' },
            { id: 'ee2', from: 'n-exp-root', to: 'n-exp-conc' },
            { id: 'ee3', from: 'n-exp-conc', to: 'n-exp-formula' },
          ],
        },
      },
    });

    await page.request.post('/api/thinking/references/attach', {
      data: {
        diary_id: boardId,
        node_id: 'n-exp-conc',
        doc_id: docId,
        role: 'attached_ref',
        create_source_node: false,
        anchor_quote: 'Immutable prefix blocks guarantee deterministic KV cache reuse',
      },
    });

    // 2. 打开画板，展开「导入/导出」菜单，预览「研究汇编 (.dossier.md)」
    await page.goto(`/write?board=${boardId}`);
    await expect(page.locator('.tg-card-shell[data-node-id="n-exp-conc"]')).toBeVisible({
      timeout: 8000,
    });

    await page.getByTestId('board-io-trigger-btn').click();
    await expect(page.getByTestId('board-io-popover')).toBeVisible();
    await page.getByTestId('io-preview-dossier').click();

    const previewModal = page.getByTestId('board-export-preview-modal');
    await expect(previewModal).toBeVisible();
    const sourcePre = page.getByTestId('export-preview-source-code');
    await expect(sourcePre).toContainText('## 一、核心结论与公式速览');
    await expect(sourcePre).toContainText('## 二、待闭环议题与行动清单');
    await expect(sourcePre).toContainText('SGLang RadixAttention Export Benchmark Paper');
    await expect(sourcePre).toContainText('Immutable prefix blocks guarantee deterministic KV cache reuse');

    await page.getByTestId('export-preview-copy-btn').click();
    await expect(page.getByTestId('export-preview-copy-btn')).toContainText('已复制');
    await page.getByTestId('export-preview-close-btn').click();
    await expect(previewModal).not.toBeVisible();

    // 3. 重新打开「导入/导出」菜单，预览「自适应矢量图 (.svg)」并切换明暗底色与源码标签
    await page.getByTestId('board-io-trigger-btn').click();
    await page.getByTestId('io-preview-svg').click();
    await expect(previewModal).toBeVisible();
    await expect(page.getByTestId('export-preview-svg-canvas').locator('svg')).toHaveAttribute(
      'data-ps-theme',
      'adaptive',
    );
    await page.getByTestId('export-preview-svg-toggle-backdrop').click();
    await page.getByTestId('export-preview-svg-tab-source').click();
    await expect(page.getByTestId('export-preview-source-code')).toContainText(
      '@media(prefers-color-scheme:dark)',
    );
    await page.keyboard.press('Escape');
    await expect(previewModal).not.toBeVisible();
  });
});
