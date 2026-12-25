import { expect, test } from '@playwright/test';

test.describe('Iteration 16: Personal Routing Dataset Governance & 0.6B Gateway Workbench', () => {
  test('uses summary_only on mount, renders inline evidence & board provenance, batch-authorizes approved cases, and inspects merged AgentJev export', async ({
    page,
    request,
  }) => {
    const loginRes = await request.post('/api/login', { data: { password: 'test-password' } });
    if (loginRes.status() !== 200 && loginRes.status() !== 404) {
      await request.post('/api/login', { data: { password: 'pw' } });
    }

    // 1. Seed 2 distinct boards/diaries so >= 2 lineage groups exist for 0.6B gateway tuning & merged export
    const b1Res = await request.post('/api/thinking/boards', {
      data: {
        title: 'SGLang 树状前缀缓存架构决策',
        body: '对比本地 0.6B 决策网关预判与全量主模型直推的延迟与显存边界。',
      },
    });
    expect(b1Res.ok()).toBeTruthy();
    const b1 = (await b1Res.json()) as { board_id: string; body: string };

    const b2Res = await request.post('/api/thinking/boards', {
      data: {
        title: '离线插件副库三路合流复盘',
        body: '记录并发修改同一张思考画板时的卡片级并集合流与码点重锚定规则。',
      },
    });
    expect(b2Res.ok()).toBeTruthy();
    const b2 = (await b2Res.json()) as { board_id: string; body: string };

    // Capture 1 IBIS option weighing case on b1 (pre-approve without training authorization to test batch authorize_training)
    const cap1 = await request.post('/api/thinking/routing-cases/capture', {
      data: {
        signal_kind: 'ibis_option_weighing',
        diary_id: b1.board_id,
        issue_node_id: 'issue_gw_1',
        selected_option_id: 'opt_dual',
        options: [
          {
            option_id: 'opt_dual',
            text: '0.6B 决策网关 + 35B 主思考双端口隔离',
            pros_summary: ['零前缀污染', '亚毫秒门控'],
            pro_count: 2,
          },
          {
            option_id: 'opt_single',
            text: '单模型混杂旁路 RAG 提示词',
            cons_summary: ['破坏 RadixAttention 命中率'],
            con_count: 1,
          },
        ],
        goal: '保障 RadixAttention 树状前缀缓存命中率',
        constraints: ['12GB/48GB 双档兼容', '零外网离线可用'],
        confidence_tier: 'clear',
      },
    });
    expect(cap1.ok()).toBeTruthy();
    const case1 = ((await cap1.json()) as { cases: Array<{ case_id: string; case_version: number }> }).cases[0]!;
    await request.patch(`/api/thinking/routing-cases/${case1.case_id}`, {
      data: {
        expected_case_version: case1.case_version,
        action: 'approve',
        training_authorized: false,
      },
    });

    // Capture 1 sidecar_pin case on b2 ( also pre-approve without training authorization )
    const cap2 = await request.post('/api/thinking/routing-cases/capture', {
      data: {
        signal_kind: 'sidecar_pin',
        diary_id: b2.board_id,
        node_id: 'node_merge_2',
        ref_id: 'item:iter14-merge',
        ref_title: '三路并集零偏移笔记',
        ref_snippet: '桌面端原文保持前缀零偏移，插件新增卡片按 Unicode 码点重锚定。',
        relation: 'view_shift',
        predicted_relation: 'similar_case',
        query: b2.body,
        raw_body: b2.body,
      },
    });
    expect(cap2.ok()).toBeTruthy();
    const cap2Cases = ((await cap2.json()) as { cases: Array<{ case_id: string; case_version: number }> }).cases;
    for (const c of cap2Cases) {
      await request.patch(`/api/thinking/routing-cases/${c.case_id}`, {
        data: {
          expected_case_version: c.case_version,
          action: 'approve',
          training_authorized: false,
        },
      });
    }

    // Capture 1 wheel_noise_prune case on b1 (stays pending to verify exclusion diagnostics & inline slice preview)
    const quote = '对比本地 0.6B 决策网关预判与全量主模型直推';
    const qStart = b1.body.indexOf(quote);
    const cap3 = await request.post('/api/thinking/routing-cases/capture', {
      data: {
        signal_kind: 'wheel_noise_prune',
        diary_id: b1.board_id,
        node: {
          id: 'node_noise_1',
          kind: 'fact',
          label: '冗余背景复述卡',
          origin: 'body',
          stage: 'committed',
          evidence: { start: qStart, end: qStart + quote.length, quote },
        },
        raw_body: b1.body,
        body_retained: true,
      },
    });
    expect(cap3.ok()).toBeTruthy();

    // Track routing-cases requests on /more mount to verify summary_only=true fast path
    const routingRequests: string[] = [];
    page.on('request', (req) => {
      if (req.url().includes('/api/thinking/routing-cases')) {
        routingRequests.push(req.url());
      }
    });

    await page.goto('/more');
    await expect(page.getByRole('heading', { name: '0.6B 认知网关与图谱软标签数据' })).toBeVisible();
    await expect
      .poll(() => routingRequests.some((u) => u.includes('summary_only=true')))
      .toBeTruthy();
    expect(routingRequests.some((u) => !u.includes('summary_only=true'))).toBeFalsy();

    // 2. Expand review workbench -> verify board provenance link, inline evidence/context preview & batch authorize_training
    await page.getByRole('button', { name: /展开逐条核对与批量授权/ }).click();
    await expect(page.getByRole('link', { name: /画板《SGLang 树状前缀缓存架构决策》/ }).first()).toBeVisible();
    await expect(page.getByText(/删卡对应原文证据/).first()).toBeVisible();
    await expect(
      page.locator('.rc-context-quote').filter({ hasText: '桌面端原文保持前缀零偏移' }),
    ).toBeVisible();

    const batchAuthBtn = page.getByRole('button', { name: /批量开启训练授权/ });
    await expect(batchAuthBtn).toBeVisible();
    await batchAuthBtn.click();
    await expect(page.getByText(/已批量为 .* 条已确认样本开启 0.6B 网关训练授权/)).toBeVisible();

    // 3. Preview merged AgentJev export -> inspect exclusion reason bucket & structured JSONL sample
    await page.getByRole('button', { name: '预览双通道合流导出' }).click();
    await expect(page.getByText(/可合流导出 \d+ 条案例/)).toBeVisible();
    await expect(page.getByText(/未进入合流训练集的原因分布/)).toBeVisible();
    await page.getByText(/未进入合流训练集的原因分布/).click();
    await expect(page.getByText(/待本人核对确认/)).toBeVisible();

    await page.getByText(/查看训推同构 AgentJev 软概率训练样本/).click();
    await expect(page.locator('.ps-code-pre').filter({ hasText: '"probabilities"' })).toBeVisible();
  });
});
