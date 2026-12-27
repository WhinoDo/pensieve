import { expect, test } from '@playwright/test';

test.describe('Iteration 17: Citation-Grounded Card Q&A & Structured Desktop Reference Reader', () => {
  test('jumps from CardQaPanel citation pill to highlighted paper passage, switches multiple docs, distills LaTeX formula card, and converts Q&A answer to candidate card', async ({
    page,
    request,
  }) => {
    const loginRes = await request.post('/api/login', { data: { password: 'test-password' } });
    if (loginRes.status() !== 200 && loginRes.status() !== 404) {
      await request.post('/api/login', { data: { password: 'pw' } });
    }

    const boardRes = await request.post('/api/thinking/boards', {
      data: {
        title: 'SGLang 多文献深读与可溯源问答实验',
        body: '核心目标：基于挂载论文推导树状前缀命中率公式并识别旁路 RAG 前缀污染风险。',
      },
    });
    expect(boardRes.ok()).toBeTruthy();
    const board = (await boardRes.json()) as { board_id: string; body: string };

    const paper1 =
      '# 1. 基数树前缀共享\n\n' +
      '历史检查点一旦固化即锁定字节序列，支持多分支并发复用公共前缀 KV 块。\n\n' +
      '# 2. 命中率定理与公式\n\n' +
      '树状前缀缓存命中率满足 $$H_{\\text{prefix}} = \\frac{|\\text{prefix}(Q) \\cap T|}{|Q|}$$，若将未确认的旁路检索结果拼入根提示词会导致前缀失效。';

    const paper2 =
      '# 1. 0.6B 决策网关软标签校准\n\n' +
      '通过 3:1 通用锚定集混训与一维黄金分割温度校准，可在零遗忘前提下对齐个人门控偏好。';

    const initGraph = {
      nodes: [
        {
          id: 'n-issue-root',
          kind: 'issue',
          tag: '核心议题',
          icon: '🧭',
          label: '如何量化并保护树状前缀缓存命中率？',
          parent_id: null,
          origin: 'body',
          stage: 'committed',
        },
      ],
      edges: [],
    };
    const ckptRes = await request.post('/api/thinking/checkpoints', {
      data: {
        diary_id: board.board_id,
        diary_body_snapshot: board.body,
        graph: initGraph,
      },
    });
    expect(ckptRes.ok()).toBeTruthy();
    const ckpt = (await ckptRes.json()) as { ckpt_id: string };

    const att1 = await request.post('/api/thinking/references/attach', {
      data: {
        diary_id: board.board_id,
        node_id: 'n-issue-root',
        title: 'RadixAttention 前缀缓存论文',
        content: paper1,
        source_kind: 'paste',
        role: 'attached_ref',
        create_source_node: false,
        parent_ckpt_id: ckpt.ckpt_id,
        diary_body_snapshot: board.body,
        current_graph: initGraph,
        auto_checkpoint: true,
      },
    });
    expect(att1.ok()).toBeTruthy();
    const att1Json = (await att1.json()) as { reference: { doc_id: string }; checkpoint: { ckpt_id: string } };

    const att2 = await request.post('/api/thinking/references/attach', {
      data: {
        diary_id: board.board_id,
        node_id: 'n-issue-root',
        title: '0.6B 网关温度校准技术笔记',
        content: paper2,
        source_kind: 'paste',
        role: 'attached_ref',
        create_source_node: false,
        parent_ckpt_id: att1Json.checkpoint.ckpt_id,
        diary_body_snapshot: board.body,
        current_graph: {
          nodes: [{ ...initGraph.nodes[0]!, ref_doc_ids: [att1Json.reference.doc_id] }],
          edges: [],
        },
        auto_checkpoint: true,
      },
    });
    expect(att2.ok()).toBeTruthy();

    await page.goto(`/write?board=${encodeURIComponent(board.board_id)}&focus_node=n-issue-root`);
    const rootCard = page.locator('.react-flow__node', { hasText: '如何量化并保护树状前缀缓存命中率？' });
    await expect(rootCard).toBeVisible();
    await rootCard.dblclick();

    // Open CardQaPanel from focused node action bar (`围绕此卡片提问` button)
    const askBtn = page.getByRole('button', { name: '围绕此卡片提问' });
    await expect(askBtn).toBeVisible();
    await askBtn.click();

    const qaPanel = page.getByRole('region', { name: '卡片提问对话' });
    await expect(qaPanel).toBeVisible();

    const qaInput = qaPanel.getByLabel('围绕选中卡片输入问题');
    await qaInput.fill('树状前缀缓存命中率公式是什么？有什么潜在盲区？');
    await qaPanel.getByRole('button', { name: '提问', exact: true }).click();

    // 1. Verify clickable citation chip appears & convert reply into a dashed candidate card
    const citationChip = qaPanel.locator('.tg-qa-citation-chip', { hasText: 'RadixAttention' }).first();
    await expect(citationChip).toBeVisible();

    const distillQaBtn = qaPanel.getByRole('button', { name: '↘ 转为候选子卡' });
    await expect(distillQaBtn).toBeVisible();
    await distillQaBtn.click();
    await expect(qaPanel.getByRole('button', { name: '✓ 已转入候选卡' })).toBeVisible();

    // 2. Click citation chip -> opens ReferenceReaderDrawer highlighted on exact formula passage + multi-doc switcher!
    await citationChip.click();
    const readerDrawer = page.getByLabel('参考文献原文阅读器');
    await expect(readerDrawer).toBeVisible();
    await expect(readerDrawer.locator('mark.tg-ref-reader-mark').first()).toBeVisible();
    await expect(readerDrawer.getByRole('tab', { name: /0\.6B 网关温度校准/ })).toBeVisible();
    await expect(readerDrawer.getByText('∑ 含 LaTeX 公式')).toBeVisible();

    // 3. One-click distill `+ ∑ 核心公式` from the cited paragraph directly onto the 2D graph!
    await readerDrawer.getByRole('button', { name: '+ ∑ 核心公式' }).click();
    await expect(readerDrawer.getByText(/已提炼.*入图/)).toBeVisible();
  });
});
