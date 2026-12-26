import { expect, test } from '@playwright/test';

test.describe('Iteration 18 — 个人认知画像实时前缀预算、知识库批量分流与三源召回预演工作台', () => {
  test('实时编译 650 字前缀预算、批量切换知识库模式、双轨召回预演引为候选卡并一键跳读原文高亮', async ({
    page,
    request,
  }) => {
    const loginRes = await request.post('/api/login', { data: { password: 'test-password' } });
    if (loginRes.status() !== 200 && loginRes.status() !== 404) {
      await request.post('/api/login', { data: { password: 'pw' } });
    }

    const ctxDocRes = await request.post('/api/thinking/knowledge/quick-add', {
      data: {
        title: 'Iter18 RadixAttention 会话前缀锁定手册',
        content:
          '## 1. 会话首部固定契约\n\n个人认知画像在会话首轮固化入系统前缀，整篇日记与检查点回滚期间保持字节恒等以命中 RadixAttention 键值缓存。',
        kb_mode: 'context',
      },
    });
    expect(ctxDocRes.ok()).toBeTruthy();

    const sideDocRes = await request.post('/api/thinking/knowledge/quick-add', {
      data: {
        title: 'Iter18 旁路历史 RAG 防污染踩坑录',
        content:
          '## 2. 旁路隔离原则\n\n过往日记与旁路资料未获用户主动点击引入前，绝不自动拼入主拆解提示词，从根源杜绝陈旧上下文污染当前思考。',
        kb_mode: 'context',
      },
    });
    expect(sideDocRes.ok()).toBeTruthy();

    const boardRes = await request.post('/api/thinking/boards', {
      data: {
        title: 'Iter18 记忆分流治理验证画板',
        body: '验证会话固定前缀与旁路历史 RAG 分流机制。',
      },
    });
    expect(boardRes.ok()).toBeTruthy();
    const board = (await boardRes.json()) as { board_id: string; body: string };

    const ckptRes = await request.post('/api/thinking/checkpoints', {
      data: {
        diary_id: board.board_id,
        diary_body_snapshot: board.body,
        trigger_kind: 'manual',
        graph: {
          nodes: [
            {
              id: 'n_root_18',
              kind: 'issue',
              tag: '核心议题',
              icon: '🎯',
              label: '如何兼顾 RadixAttention 前缀命中率与长期个人记忆召回？',
              parent_id: null,
              origin: 'body',
              stage: 'committed',
            },
          ],
          edges: [],
        },
      },
    });
    expect(ckptRes.ok()).toBeTruthy();

    await page.goto(`/write?board=${encodeURIComponent(board.board_id)}&focus_node=n_root_18`);
    await expect(page.getByText('如何兼顾 RadixAttention 前缀命中率与长期个人记忆召回？').first()).toBeVisible();

    // 1. 从顶栏「视图与实验」菜单打开「个人画像 · 知识库」抽屉，验证输入角色背景时实时更新 650 字前缀预算
    const pane = page.getByRole('region', { name: '实时思考图谱' });
    await pane.getByRole('button', { name: '打开视图与实验菜单' }).click();
    await pane.getByRole('button', { name: '打开个人画像与知识库配置' }).click();

    const drawer = page.getByRole('dialog', { name: '个人画像与知识库配置' });
    await expect(drawer).toBeVisible();
    await expect(drawer.getByText('RadixAttention 会话固定前缀预算')).toBeVisible();

    const roleTextarea = drawer.locator('#tg-profile-role');
    await roleTextarea.fill('负责本地 SGLang 双模型推理与个人思考工具架构设计，坚持克制零膨胀。');
    await expect(drawer.locator('.tg-profile-budget-bar')).toContainText('/650 字');
    await drawer.getByRole('button', { name: '仅保存' }).click();
    await expect(drawer.getByText(/已保存/)).toBeVisible();

    // 2. 切换到「知识库」标签，一键批量设为「仅旁路」，再将前缀锁定手册切回「背景注入」
    await drawer.getByRole('tab', { name: /知识库/ }).click();
    await expect(drawer.getByText('Iter18 旁路历史 RAG 防污染踩坑录')).toBeVisible();

    const batchSidecarBtn = drawer.getByRole('button', { name: '全设为仅旁路' });
    await expect(batchSidecarBtn).toBeVisible();
    await batchSidecarBtn.click();
    await expect(drawer.getByText(/已批量将/)).toBeVisible();

    const manualGroup = drawer.getByRole('group', {
      name: 'Iter18 RadixAttention 会话前缀锁定手册 的知识库模式',
    });
    await manualGroup.getByRole('button', { name: '背景注入' }).click();

    // 3. 切换到「召回预演」沙盒标签，输入话题运行零副作用双轨预演
    await drawer.getByRole('tab', { name: '召回预演' }).click();
    const queryInput = drawer.getByLabel('预演记忆召回话题');
    await queryInput.fill('RadixAttention 会话前缀与旁路历史 RAG 隔离');
    await drawer.getByRole('button', { name: '立即预演' }).click();

    // 验证当轮背景注入块命中《会话前缀锁定手册》，旁路长期记忆候选命中《防污染踩坑录》
    await expect(drawer.getByText('✦ 当轮背景注入块（LIVE_TURN）')).toBeVisible();
    await expect(
      drawer.locator('.tg-recall-card.is-context').filter({ hasText: 'Iter18 RadixAttention 会话前缀锁定手册' }),
    ).toBeVisible();
    const sidecarHitCard = drawer
      .locator('.tg-recall-card')
      .filter({ hasText: 'Iter18 旁路历史 RAG 防污染踩坑录' })
      .first();
    await expect(sidecarHitCard).toBeVisible();

    // 4. 点击「+ 引为候选卡」将旁路记忆受控引入当前画布，再点击「📖 阅读原文」直接打开高亮文献阅读器
    await sidecarHitCard.getByRole('button', { name: '+ 引为候选卡' }).click();
    await expect(sidecarHitCard.getByRole('button', { name: '✓ 已引为候选卡' })).toBeVisible();

    await sidecarHitCard.getByRole('button', { name: '📖 阅读原文' }).click();
    await expect(drawer).toBeHidden();

    // 文献阅读器自动打开并高亮匹配的旁路隔离原则段落
    const reader = page.locator('.tg-ref-reader-drawer');
    await expect(reader).toBeVisible();
    await expect(reader.getByText('Iter18 旁路历史 RAG 防污染踩坑录').first()).toBeVisible();
    await expect(reader.locator('mark.tg-ref-reader-mark')).toBeVisible();
  });
});
