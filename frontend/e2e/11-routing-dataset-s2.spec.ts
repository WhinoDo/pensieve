import { expect, test } from '@playwright/test';

test.describe('Spec S2：思考图谱伴随采样、软倾向拍板与认知校准抽屉', () => {
  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 1360, height: 860 });
    await page.addInitScript(() => {
      localStorage.removeItem('pensieve-floating-editor-v1');
    });
  });

  test('外部 source 文献节点不触发发散采样与 IBIS 拍板（多源防污染围栏）', async ({ page }) => {
    const date = '2026-11-21';
    const diaryId = `diary-${date}`;
    await page.goto(`/write?date=${date}`);

    // 通过「文献起步」挂载一篇外部资料，生成 kind="source" 文献源节点
    await page.getByRole('button', { name: '文献起步', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: '挂载参考文献' });
    await expect(dialog).toBeVisible();
    await dialog.getByRole('tab', { name: /粘贴文献摘录/ }).click();
    await dialog.getByLabel('文献标题 / 来源名称').fill('SGLang 论文摘录');
    await dialog.getByLabel(/文献正文或关键章节/).fill('RadixAttention 通过前缀树复用多轮对话 KV 缓存，显著降低 TTFT。');
    await dialog.getByRole('button', { name: '确认挂载' }).click();
    await expect(dialog).toBeHidden();

    const sourceCard = page.locator('.tg-card-shell[data-node-kind="source"]').first();
    await expect(sourceCard).toBeVisible({ timeout: 8000 });

    // 聚焦在文献源节点上不应出现 IBIS 拍板倾向条，且对其发散不产生个人路由样本
    await expect(page.locator('.tg-weigh-strip')).toHaveCount(0);
    await page.getByRole('button', { name: '向外发散' }).click();
    await expect(page.locator('.tg-card-shell[data-node-stage="candidate"]').first()).toBeVisible({
      timeout: 8000,
    });

    const listRes = await page.request.get(`/api/thinking/routing-cases?diary_id=${encodeURIComponent(diaryId)}`);
    expect(listRes.ok()).toBe(true);
    const listJson = (await listRes.json()) as { cases: unknown[] };
    expect(listJson.cases).toHaveLength(0);
  });

  test('📎 旁路浮层引入后可一键切换 3 枚关系胶囊纠偏，忽略则记录困难负样本', async ({ page }) => {
    const date = '2026-11-22';
    const diaryId = `diary-${date}`;

    // 写入两条可命中的收集资料，验证一条引入+改关系胶囊、一条点击忽略
    const docs = [
      {
        title: 'W7900D 显存预算旧笔记',
        content: '早期认为 W7900D 48GB 部署 SGLang 无法兼顾 0.6B 微调，后来验证剩余 8.5GB 足够后台零停机训练。',
        source_kind: 'paste',
        source_path: null,
        source_modified_at: null,
      },
      {
        title: 'W7900D 散热风扇噪声排查',
        content: 'W7900D 满载部署 SGLang 时风扇转速策略与机箱风道记录，与方案选型无关。',
        source_kind: 'paste',
        source_path: null,
        source_modified_at: null,
      },
    ];
    const previewRes = await page.request.post('/api/inbox/preview', { data: { documents: docs } });
    expect(previewRes.ok()).toBe(true);
    const previewJson = (await previewRes.json()) as { content_hash: string };
    const applyRes = await page.request.post('/api/inbox/apply', {
      data: { documents: docs, content_hash: previewJson.content_hash, accept_indices: [0, 1] },
    });
    expect(applyRes.ok()).toBe(true);

    await page.goto(`/write?date=${date}`);
    const editor = page.getByRole('textbox', { name: '日记正文' });
    await editor.fill(
      '核心问题：如何在 W7900D 48GB 上离线部署 SGLang 并推进 0.6B 微调热重载方案？\n优势是 48GB 显存充裕。',
    );

    const ragBadge = page.locator('.tg-rag-badge').first();
    await expect(ragBadge).toBeVisible({ timeout: 8000 });
    await ragBadge.click();

    const popover = page.getByRole('dialog', { name: '过往历史参考' });
    await expect(popover).toBeVisible();
    const firstItem = popover.locator('.tg-rag-item').first();
    await firstItem.getByRole('button', { name: '引入当前思考' }).click();
    await expect(firstItem.getByText('✓ 已引入当前思考')).toBeVisible();

    // 引入后展示 3 枚微型关系胶囊，点击切换为「观点演进」触发高权重纠偏样本
    const viewShiftBtn = firstItem.getByRole('button', { name: '观点演进' });
    await expect(viewShiftBtn).toBeVisible();
    await viewShiftBtn.click();
    await expect(viewShiftBtn).toHaveAttribute('aria-pressed', 'true');

    // 若浮层中还有第二条参考，点击「忽略」捕获 sidecar_dismiss 困难负样本
    const itemCount = await popover.locator('.tg-rag-item').count();
    if (itemCount >= 2) {
      await popover.locator('.tg-rag-item').nth(1).getByRole('button', { name: '忽略' }).click();
    }

    await expect
      .poll(
        async () => {
          const res = await page.request.get(
            `/api/thinking/routing-cases?diary_id=${encodeURIComponent(diaryId)}`,
          );
          const data = (await res.json()) as {
            cases: Array<{
              workflow: string;
              signal_kind: string;
              gold: Record<string, { answer: unknown; probabilities: Record<string, number> }>;
            }>;
          };
          const pinRag = data.cases.find(
            (c) => c.workflow === 'sidecar_rag' && c.signal_kind === 'sidecar_pin',
          );
          return pinRag?.gold.tag?.answer ?? null;
        },
        { timeout: 6000 },
      )
      .toBe('view_shift');

    const res = await page.request.get(`/api/thinking/routing-cases?diary_id=${encodeURIComponent(diaryId)}`);
    const payload = (await res.json()) as {
      cases: Array<{ workflow: string; signal_kind: string; training_authorized: boolean }>;
    };
    expect(payload.cases.some((c) => c.workflow === 'thinking_gate' && c.signal_kind === 'sidecar_pin')).toBe(
      true,
    );
    if (itemCount >= 2) {
      expect(
        payload.cases.some((c) => c.workflow === 'sidecar_rag' && c.signal_kind === 'sidecar_dismiss'),
      ).toBe(true);
    }
    // 伴随采集默认绝不静默授权训练
    expect(payload.cases.every((c) => c.training_authorized === false)).toBe(true);
  });

  test('轮盘删废卡 3s 正文保留、弱模型二选一防误批与 30s 手动建卡交互自抵消', async ({ page }) => {
    const date = '2026-11-23';
    const diaryId = `diary-${date}`;
    await page.goto(`/write?date=${date}`);
    const editor = page.getByRole('textbox', { name: '日记正文' });

    await editor.fill(
      '核心问题：今天要整理实时思考图谱的交互细节。\n方案 A：保留轻量轮盘操作。\n优势是单手高频操作非常顺手。\n风险是误触删除可能误伤正常节点。',
    );
    const proCard = page.locator('.tg-card-shell[data-node-kind="pro"]').first();
    const conCard = page.locator('.tg-card-shell[data-node-kind="con"]').first();
    await expect(proCard).toBeVisible({ timeout: 8000 });
    await expect(conCard).toBeVisible({ timeout: 8000 });

    // 1) 通过轮盘单删 pro 卡片且保留正文 -> 等待 3s 后落盘 wheel_noise_prune 待审样本
    await proCard.locator('.tg-wheel-trigger').click();
    const deleteSliceBtn = page.locator('.tg-wheel-root.is-open [data-wheel-action="delete_node"]');
    await expect(deleteSliceBtn).toBeVisible();
    await deleteSliceBtn.click();
    await expect(proCard).toHaveCount(0);

    await expect
      .poll(
        async () => {
          const res = await page.request.get(
            `/api/thinking/routing-cases?diary_id=${encodeURIComponent(diaryId)}`,
          );
          const data = (await res.json()) as {
            cases: Array<{ signal_kind: string; status: string; default_batch_selected: boolean }>;
          };
          return data.cases.find((c) => c.signal_kind === 'wheel_noise_prune')?.status ?? null;
        },
        { timeout: 6500 },
      )
      .toBe('needs_review');

    // 打开右下角整理校准抽屉：确认展示弱模型标识、删废卡不带批量复选框、且强制二选一
    const expandBtn = page.getByRole('button', { name: '展开判断草稿' });
    await expect(expandBtn).toBeVisible({ timeout: 5000 });
    await expandBtn.click();

    const pruneCard = page.locator('.rc-card[data-signal-kind="wheel_noise_prune"]').first();
    await expect(pruneCard).toBeVisible();
    await expect(pruneCard).toContainText('弱模型');
    await expect(pruneCard.locator('.rc-batch-checkbox')).toHaveCount(0);
    await expect(pruneCard.getByRole('button', { name: /确实不用出卡/ })).toBeVisible();
    await pruneCard.getByRole('button', { name: '只是模型写差了（忽略）' }).click();
    await expect(pruneCard).toHaveAttribute('data-status', 'rejected');

    // 2) 再通过轮盘单删 con 卡片，3s 落盘后在 30s 内通过轮盘在同议题手动新建卡片 -> 自动触发自抵消（revoked）
    await conCard.locator('.tg-wheel-trigger').click();
    await expect(deleteSliceBtn).toBeVisible();
    await deleteSliceBtn.click();
    await expect(conCard).toHaveCount(0);

    await expect
      .poll(
        async () => {
          const res = await page.request.get(
            `/api/thinking/routing-cases?diary_id=${encodeURIComponent(diaryId)}`,
          );
          const data = (await res.json()) as {
            cases: Array<{ signal_kind: string; status: string }>;
          };
          return data.cases.filter((c) => c.signal_kind === 'wheel_noise_prune' && c.status === 'needs_review').length;
        },
        { timeout: 6500 },
      )
      .toBe(1);

    // 在议题节点上呼出轮盘添加手动子节点，触发 30s 交互自抵消
    const issueCard = page.locator('.tg-card-shell[data-node-kind="issue"]').first();
    await issueCard.locator('.tg-wheel-trigger').click();
    const addSliceBtn = page.locator('.tg-wheel-root.is-open [data-wheel-action="add_node"]');
    await expect(addSliceBtn).toBeVisible();
    await addSliceBtn.click();
    const manualPop = page.getByRole('dialog', { name: '手动添加知识节点' });
    await expect(manualPop).toBeVisible();
    await manualPop.getByLabel('知识节点内容').fill('补充更准确的边界风险描述');
    await manualPop.getByRole('button', { name: '添加节点' }).click();

    await expect
      .poll(
        async () => {
          const res = await page.request.get(
            `/api/thinking/routing-cases?diary_id=${encodeURIComponent(diaryId)}`,
          );
          const data = (await res.json()) as {
            cases: Array<{ signal_kind: string; status: string; retract_reason: string | null }>;
          };
          return data.cases.some(
            (c) =>
              c.signal_kind === 'wheel_noise_prune' &&
              c.status === 'revoked' &&
              c.retract_reason === 'auto_retracted_rewrite',
          );
        },
        { timeout: 5000 },
      )
      .toBe(true);
  });

  test('IBIS 多方案 4 档拍板、轮盘深挖升级、审核与独立训练授权物理分离及降动效降级', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });
    const date = '2026-11-24';
    const diaryId = `diary-${date}`;
    await page.goto(`/write?date=${date}`);

    // 注入含 2 个已确认个人 option 的清晰 IBIS 子树，并模拟网关低复杂度（complexity = 2）
    let seeded = false;
    await page.route('**/api/thinking/stream', async (route) => {
      const payload = route.request().postDataJSON() as { seq: number };
      if (!seeded) {
        seeded = true;
        const sse = [
          `event: gate\ndata: ${JSON.stringify({ seq: payload.seq, should_update: true, thinking_move: 'framing', complexity: 2, label_mass: 0.9, need_rag: false, effort: 'low', gate_ms: 15, fallback: false })}\n\n`,
          `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_node', id: 'iss_arch', kind: 'issue', label: '0.6B 决策网关微调路线', parent_id: null, origin: 'body', stage: 'committed' }, tok_per_sec: 120 })}\n\n`,
          `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_node', id: 'opt_anchor', kind: 'option', label: '3:1 通用锚定混训 0.6B', parent_id: 'iss_arch', origin: 'body', stage: 'committed' }, tok_per_sec: 120 })}\n\n`,
          `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_node', id: 'opt_big', kind: 'option', label: '直接微调 35B 主生成模型', parent_id: 'iss_arch', origin: 'body', stage: 'committed' }, tok_per_sec: 120 })}\n\n`,
          `event: done\ndata: ${JSON.stringify({ seq: payload.seq, skipped: false, ops_count: 3, tok_per_sec: 120, generator_model: 'Qwen4-35B-A3B' })}\n\n`,
        ].join('');
        await route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
        return;
      }
      await route.continue();
    });

    const editor = page.getByRole('textbox', { name: '日记正文' });
    await editor.fill(
      '核心议题：0.6B 决策网关微调路线怎么选？方案一：3:1 通用锚定混训 0.6B；方案二：直接微调 35B 主生成模型。',
    );
    const issueCard = page.locator('.tg-card-shell[data-node-id="iss_arch"]');
    await expect(issueCard).toBeVisible({ timeout: 8000 });
    await page.unroute('**/api/thinking/stream');

    // 1) 拍板前：议题卡原位提示「⚖️ 待拍板 (2)」，且盲选期绝不提前剧透 0.6B 镜像预判（防带偏）
    await expect(issueCard.locator('.tg-fork-weigh-chip')).toContainText('待拍板');
    await issueCard.locator('.tg-fork-weigh-chip').click();
    const weighStrip = page.locator('.tg-weigh-strip');
    await expect(weighStrip).toBeVisible();
    await expect(weighStrip.getByTestId('tg-weigh-mirror')).toHaveCount(0);

    // 填写一句话取舍理由，切换「果断拍板」并暂存待审 -> 原地展开 0.6B 个人镜像对照，且未选分支保留为「未选分支」留痕态
    await weighStrip.getByRole('button', { name: /记一句取舍理由/ }).click();
    await weighStrip.getByLabel('本次拍板取舍理由').fill('通用锚定混训防遗忘且 90 秒可零停机热重载');
    await weighStrip.getByRole('button', { name: '果断拍板' }).click();
    await weighStrip.getByRole('button', { name: '暂存待审' }).click();
    await expect(weighStrip).toContainText('已暂存待审');
    await expect(weighStrip.getByTestId('tg-weigh-mirror')).toContainText('0.6B 个人镜像');
    await expect(issueCard.locator('.tg-fork-weigh-chip')).toContainText('已拍板');
    await expect(page.locator('.tg-card-shell[data-node-id="opt_anchor"] .tg-weighed-chip')).toBeVisible();
    await expect(page.locator('.tg-card-shell[data-node-id="opt_anchor"] .tg-card-note')).toContainText(
      '拍板理由：通用锚定混训防遗忘且 90 秒可零停机热重载',
    );
    await expect(
      page.locator('.tg-card-shell[data-node-id="opt_big"] .tg-unselected-branch-chip'),
    ).toContainText('未选分支');

    // 2) 对议题节点触发轮盘「反例边界」发散 -> 因原判 complexity = 2 <= 3，捕获 wheel_diverge_escalation
    await issueCard.locator('.tg-wheel-trigger').click();
    const divergeSliceBtn = page.locator('.tg-wheel-root.is-open [data-wheel-action="diverge"]');
    await expect(divergeSliceBtn).toBeVisible();
    await divergeSliceBtn.click();
    const focusBar = page.getByLabel('节点局部聚焦发散面板');
    await expect(focusBar).toBeVisible();
    await focusBar.getByRole('button', { name: '反例边界' }).click();
    await focusBar.getByRole('button', { name: '向外发散' }).click();

    await expect
      .poll(
        async () => {
          const res = await page.request.get(
            `/api/thinking/routing-cases?diary_id=${encodeURIComponent(diaryId)}`,
          );
          const data = (await res.json()) as { cases: Array<{ signal_kind: string }> };
          const kinds = new Set(data.cases.map((c) => c.signal_kind));
          return kinds.has('ibis_option_weighing') && kinds.has('wheel_diverge_escalation');
        },
        { timeout: 8000 },
      )
      .toBe(true);

    // 3) 展开整理校准抽屉：不勾选独立「训练授权」直接一键确认 -> 验证未授权样本绝不进入合流导出！
    await page.getByRole('button', { name: '展开判断草稿' }).click();
    const calibration = page.getByRole('region', { name: '认知网关与方案偏好校准' });
    await expect(calibration).toBeVisible();

    const authCheckbox = calibration.getByLabel('允许用于微调个人 0.6B 网关（训练授权）');
    await expect(authCheckbox).not.toBeChecked();
    await calibration.getByRole('button', { name: /一键确认入库/ }).click();
    await expect(calibration).toContainText('仅保存确认，未开启训练授权');

    // 验证未勾选训练授权时，合流导出严格为 0 条（严禁静默入训）
    const exportBeforeRes = await page.request.post('/api/thinking/routing-cases/export', {
      data: { diary_ids: [diaryId], include_judgments: false, include_routing: true, response_format: 'json' },
    });
    expect(exportBeforeRes.ok()).toBe(true);
    const exportBefore = (await exportBeforeRes.json()) as { case_count: number };
    expect(exportBefore.case_count).toBe(0);

    // 4) 显式勾选单条「允许训练」后，前往 /more 数据页预览双通道合流导出
    const inlineAuthChecks = calibration.getByLabel('允许训练');
    const count = await inlineAuthChecks.count();
    expect(count).toBeGreaterThanOrEqual(2);
    for (let i = 0; i < count; i += 1) {
      await inlineAuthChecks.nth(i).check();
    }

    const exportAfterRes = await page.request.post('/api/thinking/routing-cases/export', {
      data: { diary_ids: [diaryId], include_judgments: false, include_routing: true, response_format: 'json' },
    });
    expect(exportAfterRes.ok()).toBe(true);
    const exportAfter = (await exportAfterRes.json()) as {
      case_count: number;
      question_count: number;
      cases: Array<{ group_id: string }>;
    };
    expect(exportAfter.case_count).toBe(2);
    expect(exportAfter.question_count).toBe(3);
    expect(exportAfter.cases.every((c) => c.group_id === `diary-${diaryId}`)).toBe(true);

    // 验证数据页「0.6B 认知网关与图谱软标签数据」面板可正常加载并预览合流导出
    await page.goto('/more');
    const datasetPanel = page.getByRole('region', { name: '0.6B 认知网关与图谱软标签数据' });
    await expect(datasetPanel).toBeVisible();
    await datasetPanel.getByRole('button', { name: '预览双通道合流导出' }).click();
    await expect(datasetPanel).toContainText('可合流导出');
  });

  test('拍板反转时展示 0.6B 思维突破镜像，并支持在拍板条原位显式点击训练授权', async ({ page }) => {
    const date = '2026-11-25';
    const diaryId = `diary-${date}`;
    await page.goto(`/write?date=${date}`);

    let seeded = false;
    await page.route('**/api/thinking/stream', async (route) => {
      const payload = route.request().postDataJSON() as { seq: number };
      if (!seeded) {
        seeded = true;
        const sse = [
          `event: gate\ndata: ${JSON.stringify({ seq: payload.seq, should_update: true, thinking_move: 'weighing', complexity: 3, label_mass: 0.9, need_rag: false, effort: 'low', gate_ms: 11, fallback: false })}\n\n`,
          `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_node', id: 'iss_m', kind: 'issue', label: '本地思考模型参数选型', parent_id: null, origin: 'body', stage: 'committed' }, tok_per_sec: 130 })}\n\n`,
          `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_node', id: 'opt_1', kind: 'option', label: '沿用过往习惯选默认大模型', parent_id: 'iss_m', origin: 'body', stage: 'committed' }, tok_per_sec: 130 })}\n\n`,
          `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_node', id: 'opt_2', kind: 'option', label: '改用克制双小模型防思维带偏', parent_id: 'iss_m', origin: 'body', stage: 'committed' }, tok_per_sec: 130 })}\n\n`,
          `event: done\ndata: ${JSON.stringify({ seq: payload.seq, skipped: false, ops_count: 3, tok_per_sec: 130 })}\n\n`,
        ].join('');
        await route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
        return;
      }
      await route.continue();
    });

    await page.getByRole('textbox', { name: '日记正文' }).fill('本地思考模型参数选型：默认大模型还是克制双小模型？');
    const issueCard = page.locator('.tg-card-shell[data-node-id="iss_m"]');
    await expect(issueCard).toBeVisible({ timeout: 8000 });
    await page.unroute('**/api/thinking/stream');

    await issueCard.locator('.tg-fork-weigh-chip').click();
    const weighStrip = page.locator('.tg-weigh-strip');
    await expect(weighStrip).toBeVisible();
    // 盲选期无镜像提示
    await expect(weighStrip.getByTestId('tg-weigh-mirror')).toHaveCount(0);

    // 选择第二个分支（与 Mock 0.6B 默认先验相反）并暂存 -> 出现「⚡ 思维突破」镜像提示
    await weighStrip.getByRole('radio', { name: /改用克制双小模型防思维带偏/ }).click();
    await weighStrip.getByRole('button', { name: '暂存待审' }).click();
    const mirrorBox = weighStrip.getByTestId('tg-weigh-mirror');
    await expect(mirrorBox).toBeVisible();
    await expect(mirrorBox).toContainText('思维突破');

    // 原位点击显式训练授权前，导出数为 0；点击「批准并授权训练 0.6B」后立即可进入训练导出
    const beforeExp = await (
      await page.request.post('/api/thinking/routing-cases/export', {
        data: { diary_ids: [diaryId], include_judgments: false, include_routing: true, response_format: 'json' },
      })
    ).json();
    expect(beforeExp.case_count).toBe(0);

    await weighStrip.getByTestId('tg-weigh-authorize-btn').click();
    await expect(weighStrip.getByTestId('tg-weigh-authorized-pill')).toBeVisible();

    const afterExp = await (
      await page.request.post('/api/thinking/routing-cases/export', {
        data: { diary_ids: [diaryId], include_judgments: false, include_routing: true, response_format: 'json' },
      })
    ).json();
    expect(afterExp.case_count).toBe(1);
  });
});
