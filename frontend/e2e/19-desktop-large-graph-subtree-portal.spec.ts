import { expect, test } from '@playwright/test';

test.describe('Iteration 20 — 桌面端庞大知识图谱子树模块化拆分子画板与跨画板双向传送门联邦', () => {
  test('聚焦庞大画板深层分支拆分为独立专题子画板、原画板折叠为传送门卡、双向一键穿梭并在宏观知识谱系检视父子专题拆分桥接', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1440, height: 900 });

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

    const docRes = await page.request.post('/api/thinking/knowledge/quick-add', {
      data: {
        title: 'RadixAttention 大型前缀树复用定理',
        content: '树状前缀缓存命中率公式 H = |prefix(Q) ∩ T| / |Q|，确保多分支推演共享已固化检查点。',
        kb_mode: 'sidecar',
      },
    });
    expect(docRes.ok()).toBeTruthy();
    const docId = (await docRes.json()).document.id as string;

    const boardRes = await page.request.post('/api/thinking/boards', {
      data: {
        title: '大型系统知识总谱：SGLang 双模型与数据治理',
        body: '统领双模型推理前缀对齐、三源记忆水位守卫与离线同步冲突合并三大核心子域。',
      },
    });
    expect(boardRes.ok()).toBeTruthy();
    const parentBoardId = (await boardRes.json()).board_id as string;

    await page.request.post('/api/thinking/checkpoints', {
      data: {
        diary_id: parentBoardId,
        diary_body_snapshot: '统领双模型推理前缀对齐、三源记忆水位守卫与离线同步冲突合并三大核心子域。',
        branch_name: 'main',
        graph: {
          version: 1,
          nodes: [
            {
              id: 'n-master-root',
              kind: 'issue',
              label: 'SGLang 双模型与个人数据治理全系统总纲',
              tag: '系统总纲',
              stage: 'committed',
              origin: 'node_input',
              parent_id: null,
            },
            {
              id: 'n-radix-subroot',
              kind: 'issue',
              label: 'RadixAttention 前缀对齐与缓存命中深挖',
              tag: '子域议题',
              stage: 'committed',
              origin: 'node_input',
              parent_id: 'n-master-root',
            },
            {
              id: 'n-radix-formula',
              kind: 'formula',
              label: '树状前缀缓存命中率上界公式',
              latex: 'H_{\\text{prefix}} = \\frac{|\\text{prefix}(Q) \\cap T|}{|Q|}',
              stage: 'committed',
              origin: 'reference',
              ref_doc_ids: [docId],
              parent_id: 'n-radix-subroot',
            },
            {
              id: 'n-radix-guard',
              kind: 'con',
              label: '未获 pin-reference 确认的旁路 RAG 严禁拼入根提示词',
              stage: 'committed',
              origin: 'node_input',
              parent_id: 'n-radix-subroot',
            },
            {
              id: 'n-radix-conc',
              kind: 'conclusion',
              label: '严格按父子 Checkpoint 链顺序追加可保持 100% 历史前缀命中',
              stage: 'committed',
              origin: 'node_input',
              parent_id: 'n-radix-subroot',
            },
            {
              id: 'n-memory-branch',
              kind: 'fact',
              label: '三源旁路记忆内联哈希水位快跳（4.04x 提速）',
              tag: '记忆引擎',
              stage: 'committed',
              origin: 'node_input',
              parent_id: 'n-master-root',
            },
          ],
          edges: [
            { id: 'e1', from: 'n-master-root', to: 'n-radix-subroot', relation: '子域' },
            { id: 'e2', from: 'n-radix-subroot', to: 'n-radix-formula', relation: '定理' },
            { id: 'e3', from: 'n-radix-subroot', to: 'n-radix-guard', relation: '护栏' },
            { id: 'e4', from: 'n-radix-subroot', to: 'n-radix-conc', relation: '结论' },
            { id: 'e5', from: 'n-master-root', to: 'n-memory-branch', relation: '模块' },
          ],
        },
      },
    });

    await page.request.post('/api/thinking/references/attach', {
      data: {
        diary_id: parentBoardId,
        node_id: 'n-radix-formula',
        doc_id: docId,
        role: 'attached_ref',
        create_source_node: false,
        anchor_quote: '树状前缀缓存命中率公式',
      },
    });

    // 1. 打开大型父画板并双击聚焦「RadixAttention 前缀对齐与缓存命中深挖」分支根节点
    await page.goto(`/write?board=${parentBoardId}&focus_node=n-radix-subroot`);
    const subrootCard = page.locator('.tg-card-shell[data-node-id="n-radix-subroot"]');
    await expect(subrootCard).toBeVisible({ timeout: 10000 });
    await subrootCard.dblclick();

    // 2. 在底部聚焦台点击「🌿 拆分子板 (4)」，检视实时统计并执行「拆分并留在本板」
    const openSplitBtn = page.getByTestId('tg-open-split-subtree-btn');
    await expect(openSplitBtn).toBeVisible({ timeout: 8000 });
    await expect(openSplitBtn).toContainText('拆分子板 (4)');
    await openSplitBtn.click();

    const splitPanel = page.getByTestId('tg-split-subtree-panel');
    await expect(splitPanel).toBeVisible();
    await expect(page.getByTestId('tg-split-subtree-stats')).toContainText('收纳 4 张卡片（子孙 3 张）');
    await page.getByTestId('tg-split-subtree-title-input').fill('专题子画板：RadixAttention 前缀对齐定理');
    await page.getByTestId('tg-split-and-stay-btn').click();

    // 3. 验证父画板已当场瘦身 3 张子孙卡，并将分支根转化为带「进入专题子画板 ↗」胶囊的传送门卡
    await expect(page.locator('.tg-card-shell[data-node-id="n-radix-formula"]')).toHaveCount(0);
    const childPortalPill = subrootCard.getByTestId('tg-card-portal-to_child');
    await expect(childPortalPill).toBeVisible();

    // 4. 点击画布卡片上的「进入专题子画板 ↗」一键穿梭至新建子画板，核对 4 张卡片与「↖ 返回父画板」胶囊
    await childPortalPill.click();
    await expect(page).not.toHaveURL(new RegExp(`board=${parentBoardId}`));
    await expect(page.locator('.tg-card-shell[data-node-id="n-radix-formula"]')).toBeVisible({
      timeout: 8000,
    });
    const childRootCard = page.locator('.tg-card-shell[data-node-id="n-radix-subroot"]');
    const backPortalPill = childRootCard.getByTestId('tg-card-portal-to_parent');
    await expect(backPortalPill).toBeVisible();

    // 5. 打开「跨画板知识谱系」核验自动识别出的「🧭 父子专题拆分」跨画板桥接边
    await page.getByTestId('desktop-open-atlas-btn').click();
    const atlasModal = page.getByTestId('knowledge-atlas-modal');
    await expect(atlasModal).toBeVisible();
    await expect(page.getByTestId('knowledge-atlas-inspector')).toContainText('父子专题拆分');
    await page.keyboard.press('Escape');
    await expect(atlasModal).toBeHidden();

    // 6. 点击顶栏常驻「↖ 返回父画板」传送门胶囊（无论当前视口缩放或左栏展开状态均可一键穿梭回父画板）
    const headerBackPortal = page.getByTestId('board-header-back-portal-btn');
    await expect(headerBackPortal).toBeVisible();
    await headerBackPortal.click();
    await expect(page).toHaveURL(new RegExp(`board=${parentBoardId}`));
    await expect(page.locator('.tg-card-shell[data-node-id="n-memory-branch"]')).toBeVisible();
  });
});
