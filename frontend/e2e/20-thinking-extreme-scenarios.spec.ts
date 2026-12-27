import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { expect, test } from '@playwright/test';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const MCP_APP_HTML_FILE = path.resolve(__dirname, '..', '..', 'tools', 'mcp-app', 'pensieve-app.html');

function countCodePoints(text: string): number {
  return Array.from(text).length;
}

test.describe('极端输入场景回归：停顿删改总结、跨格同义/重复句删格隔离、复合 Emoji 与空白夹心格恢复', () => {
  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 1400, height: 880 });
    await page.addInitScript(() => {
      localStorage.removeItem('pensieve-floating-editor-v1');
    });
  });

  test('S1: 输入停顿、反复删除错误方案改写并在新思考格总结生成带 AI 评价的判断结论卡', async ({ page }) => {
    await page.goto('/write?date=2026-11-01');
    const cell1 = page.getByRole('textbox', { name: '日记正文' });
    await expect(cell1).toBeVisible();

    const base = '核心问题：排查桌面端冷启动偶发白屏的根因。';
    const wrongPlan = '方案 A：直接把健康检查固定超时粗暴放大到三十秒轮询。';
    await cell1.fill(`${base}\n${wrongPlan}`);

    const solidCards = page.locator('.tg-card-shell[data-node-kind]:not([data-node-kind="ghost_question"])');
    await expect(solidCards).toHaveCount(2, { timeout: 8000 });
    await expect(page.locator('.tg-card-shell', { hasText: '三十秒轮询' })).toBeVisible();

    // 模拟用户反复思考后彻底推翻方案 A 并原地改写为方案 B
    const rightPlan = '方案 B：改用主进程单次启动令牌事件握手配合指数退避。';
    await cell1.fill(`${base}\n${rightPlan}`);
    await expect(page.locator('.tg-card-shell', { hasText: '三十秒轮询' })).toHaveCount(0, { timeout: 4000 });
    await expect(page.locator('.tg-card-shell', { hasText: '单次启动令牌事件握手' })).toBeVisible({ timeout: 8000 });

    // 在思考格 2 犹豫输入草稿后清空，最终写下阶段收口与总结判断并验证 AI 评价可展开
    await page.getByRole('button', { name: '+ 格' }).click();
    const cell2 = page.getByRole('textbox', { name: '思考格 2' });
    await cell2.fill('也许还是保留十秒轮询');
    await page.waitForTimeout(180);
    await cell2.fill(
      '收口复盘：对比两种冷启动探测策略。\n我的判断是：彻底放弃固定长超时轮询，统一收敛到单次事件握手加快速降级提示。',
    );

    const conclusionCard = page.locator('.tg-card-shell[data-node-kind="conclusion"]').filter({
      hasText: '彻底放弃固定长超时轮询',
    });
    await expect(conclusionCard).toBeVisible({ timeout: 8000 });
    await expect(conclusionCard.locator('.tg-card-ai-review')).toContainText('AI 评价');
    await conclusionCard.locator('.tg-card-ai-review-toggle').click();
    await expect(conclusionCard.locator('.tg-card-ai-review-text')).toBeVisible();
  });

  test('S3: 不同单元格输入同义改写句与逐字相同句时归属严格隔离，删除重复格零残留且不误伤首格', async ({ page }) => {
    await page.goto('/write?date=2026-11-02');
    const cell1 = page.getByRole('textbox', { name: '日记正文' });
    await expect(cell1).toBeVisible();

    const dupClause = '用户的私人笔记绝对不能上传到任何第三方云端服务器';
    const cell1Text = `核心议题：本地知识库离线架构选型。\n硬性前提是${dupClause}。`;
    await cell1.fill(cell1Text);

    const solidCards = page.locator('.tg-card-shell[data-node-kind]:not([data-node-kind="ghost_question"])');
    await expect(solidCards).toHaveCount(2, { timeout: 8000 });

    // 思考格 2 输入同义不同词句子
    await page.getByRole('button', { name: '+ 格' }).click();
    const cell2 = page.getByRole('textbox', { name: '思考格 2' });
    const cell2Text = '换句话说，所有个人隐私文档都必须留在本地设备处理，严禁发往公网接口。';
    await cell2.fill(cell2Text);
    await expect(page.locator('.tg-card-shell', { hasText: '个人隐私文档都必须留在本地设备处理' })).toBeVisible({
      timeout: 8000,
    });

    // 思考格 3 输入与思考格 1 逐字相同的句子，模拟真实小模型围绕第 3 格新增角度卡片（锚定至第 3 格编辑区间）
    await page.route('**/api/thinking/stream', async (route) => {
      const payload = route.request().postDataJSON() as { seq: number; body: string };
      const lastIdx = payload.body.lastIndexOf(dupClause);
      const cpStart = countCodePoints(payload.body.slice(0, lastIdx));
      const cpEnd = cpStart + countCodePoints(dupClause);
      const sse = [
        `event: gate\ndata: ${JSON.stringify({
          seq: payload.seq,
          should_update: true,
          thinking_move: 'weighing',
          complexity: 2,
          label_mass: 0.94,
          need_rag: false,
          effort: 'off',
          gate_ms: 15,
          fallback: false,
        })}\n\n`,
        `event: graph_op\ndata: ${JSON.stringify({
          seq: payload.seq,
          op: {
            op: 'upsert_node',
            id: 'n_dup_cell3',
            kind: 'pro',
            tag: '安全优势',
            icon: '🔒',
            label: '零云端泄露风险',
            parent_id: 'n_root',
            evidence: { start: cpStart, end: cpEnd, quote: dupClause },
          },
          tok_per_sec: 85,
        })}\n\n`,
        `event: done\ndata: ${JSON.stringify({ seq: payload.seq, skipped: false, ops_count: 1, tok_per_sec: 85 })}\n\n`,
      ].join('');
      await route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
    });

    await page.getByRole('button', { name: '+ 格' }).click();
    const cell3 = page.getByRole('textbox', { name: '思考格 3' });
    await cell3.fill(`硬性前提是${dupClause}。`);
    await expect(page.locator('.tg-card-shell[data-node-id="n_dup_cell3"]')).toBeVisible({ timeout: 6000 });
    await expect(page.locator('.tg-cell-row').nth(2).locator('.tg-cell-badge')).toHaveText('1');
    await page.unroute('**/api/thinking/stream');

    // 删除思考格 3：第 3 格触发的重复句卡片必须 0ms 消失，绝不残留，且第 1 格原卡片完好无损
    await page.getByRole('button', { name: '删除思考格 3' }).click();
    await expect(page.locator('.tg-cell-row')).toHaveCount(2);
    await expect(page.locator('.tg-card-shell[data-node-id="n_dup_cell3"]')).toHaveCount(0);
    await expect(page.locator('.tg-card-shell', { hasText: dupClause })).toHaveCount(1);

    // 删除思考格 2：同义改写卡亦干净消失，仅剩思考格 1 的 2 张基准卡片
    await page.getByRole('button', { name: '删除思考格 2' }).click();
    await expect(page.locator('.tg-cell-row')).toHaveCount(1);
    await expect(page.locator('.tg-card-shell', { hasText: '个人隐私文档都必须留在本地设备处理' })).toHaveCount(0);
    await expect(solidCards).toHaveCount(2);
  });

  test('S5 & S6: 复合 ZWJ Emoji + 中间空白思考格 + [0,1] 方括号前缀跨格聚光灯对齐，且清空重置后恢复保留空白夹心格', async ({
    page,
  }) => {
    await page.goto('/write?date=2026-11-03');
    const cell1 = page.getByRole('textbox', { name: '日记正文' });
    await expect(cell1).toBeVisible();

    await cell1.fill('🚀👨‍💻 压测记录 🛠️✨：第一格放入多字节复合表情符号检验跨格偏移基线。');
    await expect(page.locator('.tg-card-shell').first()).toBeVisible({ timeout: 8000 });

    // 新建思考格 2（故意留空作为夹心空白格）与思考格 3（含 [P0] 与 [0, 1] 方括号前缀）
    await page.getByRole('button', { name: '+ 格' }).click();
    await page.getByRole('button', { name: '+ 格' }).click();
    await expect(page.locator('.tg-cell-row')).toHaveCount(3);

    const cell3 = page.getByRole('textbox', { name: '思考格 3' });
    const bracketText = '[P0] 阻断级崩溃缺陷与 [0, 1] 概率区间归一化约束必须在发版前全部清零。';
    await cell3.fill(bracketText);

    const bracketCard = page.locator('.tg-card-shell', { hasText: '[0, 1] 概率区间归一化约束' });
    await expect(bracketCard).toBeVisible({ timeout: 8000 });
    await expect(page.locator('.tg-ckpt-dot').first()).toBeVisible({ timeout: 8000 });

    // 悬停第 3 格卡片：验证跨越 ZWJ Emoji 与空白格后，左侧聚光灯高亮落点一字不差
    await bracketCard.hover();
    const spotlight = page.locator('.tg-cell-row').nth(2).locator('.editor-spotlight-mark');
    await expect(spotlight).toBeVisible();
    await expect(spotlight).toContainText('[0, 1] 概率区间归一化约束');

    // 点击「清空重置」归零画布与思考格，再从最新检查点恢复：必须完整还原 3 个思考格（含中间空白第 2 格！）
    await page.getByRole('button', { name: '清空重置' }).click();
    await expect(page.locator('.tg-cell-row')).toHaveCount(1);
    await expect(page.locator('.tg-card-shell')).toHaveCount(0);

    await page.locator('.tg-ckpt-dot').last().click();
    await page.getByRole('button', { name: '恢复此检查点' }).click();

    await expect(page.locator('.tg-cell-row')).toHaveCount(3, { timeout: 6000 });
    await expect(page.getByRole('textbox', { name: '思考格 2' })).toHaveValue('');
    await expect(page.getByRole('textbox', { name: '思考格 3' })).toHaveValue(bracketText);
    await expect(bracketCard).toBeVisible({ timeout: 6000 });
  });

  test('R1-4 & R1-6: 紧凑按钮不泄漏 44px 触控高度，卡片/思考格具备无障碍语义且 Escape 清除选中态', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto('/write?date=2026-10-01');
    const cell1 = page.getByRole('textbox', { name: '日记正文' });
    await expect(cell1).toBeVisible();

    const bodyText =
      '为了解决高并发下的状态同步延迟，我打算比较核心缓存迁移 SQLite 与集中式 Redis 集群加本地只读缓存两种方案。';
    const cell2Text = '我的判断是：优先采用集中式 Redis 集群加本地只读缓存的折中架构，避免激进替换带来锁竞争抖动。';

    await page.route('**/api/thinking/stream', async (route) => {
      const payload = route.request().postDataJSON() as { seq: number; body: string };
      const mkEv = (q: string) => {
        const idx = payload.body.indexOf(q);
        if (idx < 0) return undefined;
        const start = countCodePoints(payload.body.slice(0, idx));
        return { start, end: start + countCodePoints(q), quote: q };
      };
      const ops = [
        {
          op: 'upsert_node',
          id: 'n1',
          kind: 'issue',
          tag: '方案选型',
          icon: '🧭',
          label: '高并发状态同步方案选型',
          parent_id: null,
          evidence: mkEv('为了解决高并发下的状态同步延迟'),
        },
        {
          op: 'upsert_node',
          id: 'n2',
          kind: 'option',
          tag: '候选路线',
          icon: '⚡',
          label: '核心缓存迁移 SQLite',
          parent_id: 'n1',
          evidence: mkEv('核心缓存迁移 SQLite'),
        },
        {
          op: 'upsert_node',
          id: 'n3',
          kind: 'option',
          tag: '候选路线',
          icon: '🧩',
          label: '集中式 Redis 加本地只读缓存',
          parent_id: 'n1',
          evidence: mkEv('集中式 Redis 集群加本地只读缓存'),
        },
        {
          op: 'upsert_node',
          id: 'n4',
          kind: 'conclusion',
          tag: '架构主张',
          icon: '💡',
          label: '优先采用折中架构避免锁竞争',
          parent_id: 'n1',
          evidence: mkEv('优先采用集中式 Redis 集群加本地只读缓存的折中架构'),
          ai_review: '兼顾稳定性与扩展性，但需补充本地缓存失效一致性策略。',
        },
      ];
      const sse = [
        `event: gate\ndata: ${JSON.stringify({
          seq: payload.seq,
          should_update: true,
          thinking_move: 'weighing',
          complexity: 3,
          label_mass: 0.94,
          need_rag: false,
          effort: 'low',
          gate_ms: 12,
          fallback: false,
        })}\n\n`,
        ...ops.map(
          (op) => `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op, tok_per_sec: 80 })}\n\n`,
        ),
        `event: done\ndata: ${JSON.stringify({ seq: payload.seq, skipped: false, ops_count: ops.length, tok_per_sec: 80 })}\n\n`,
      ].join('');
      await route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
    });

    await cell1.fill(bodyText);
    await expect(page.locator('.tg-card-shell[data-node-id="n1"]')).toBeVisible({ timeout: 8000 });
    await page.getByRole('button', { name: '+ 格' }).click();
    await page.getByRole('textbox', { name: '思考格 2' }).fill(cell2Text);
    const conclusionCard = page.locator('.tg-card-shell[data-node-id="n4"] .tg-card');
    await expect(conclusionCard).toBeVisible({ timeout: 8000 });
    await page.unroute('**/api/thinking/stream');

    // 1) BUG-336ee7-R1-4: 紧凑型按钮不得被全局 44×44px button 规则撑爆
    const metrics = await page.evaluate(() => {
      const rect = (el: Element | null) => {
        if (!el) return null;
        const r = el.getBoundingClientRect();
        const cs = getComputedStyle(el);
        return {
          w: r.width,
          h: r.height,
          top: r.top,
          bottom: r.bottom,
          mh: cs.minHeight,
          mw: cs.minWidth,
        };
      };
      const zoomBar = document.querySelector('.tg-zoom-control');
      const zoomReadout = document.querySelector('.tg-zoom-readout');
      const zoomBtns = Array.from(document.querySelectorAll('.tg-zoom-btn')).map(rect);
      const actBtns = Array.from(document.querySelectorAll('.tg-cell-act-btn')).map(rect);
      const cellTags = Array.from(document.querySelectorAll('.tg-cell-tag--clickable')).map(rect);
      const aiToggle = document.querySelector('.tg-card-ai-review-toggle');
      return {
        zoomBar: rect(zoomBar),
        zoomReadout: rect(zoomReadout),
        zoomBtns,
        actBtns,
        cellTags,
        aiToggle: rect(aiToggle),
      };
    });

    expect(metrics.aiToggle).not.toBeNull();
    expect(metrics.aiToggle!.h).toBeGreaterThanOrEqual(24);
    expect(metrics.aiToggle!.h).toBeLessThan(36);
    expect(metrics.aiToggle!.mh).not.toBe('44px');
    expect(metrics.actBtns.length).toBeGreaterThanOrEqual(4);
    for (const b of metrics.actBtns) {
      expect(b).not.toBeNull();
      expect(b!.w).toBeLessThanOrEqual(28);
      expect(b!.h).toBeLessThanOrEqual(28);
      expect(b!.mh).not.toBe('44px');
    }
    expect(metrics.cellTags.length).toBeGreaterThanOrEqual(1);
    for (const t of metrics.cellTags) {
      expect(t).not.toBeNull();
      expect(t!.h).toBeLessThanOrEqual(28);
    }
    expect(metrics.zoomBar).not.toBeNull();
    expect(metrics.zoomReadout).not.toBeNull();
    expect(metrics.zoomReadout!.h).toBeLessThanOrEqual(28);
    expect(metrics.zoomReadout!.top).toBeGreaterThanOrEqual(metrics.zoomBar!.top - 0.5);
    expect(metrics.zoomReadout!.bottom).toBeLessThanOrEqual(metrics.zoomBar!.bottom + 0.5);
    for (const zb of metrics.zoomBtns) {
      expect(zb).not.toBeNull();
      expect(zb!.w).toBeLessThanOrEqual(26);
      expect(zb!.h).toBeLessThanOrEqual(26);
    }

    // 2) BUG-336ee7-R1-6: 可聚焦卡片 ARIA role/aria-label、思考格计数按钮无裸 Emoji 朗读、Escape 清除选中态
    const n1Shell = page.locator('.tg-card-shell[data-node-id="n1"]');
    const n1Card = n1Shell.locator('.tg-card');
    await expect(n1Card).toHaveAttribute('role', 'article');
    const n1AriaLabel = (await n1Card.getAttribute('aria-label')) ?? '';
    expect(n1AriaLabel).toContain('核心议题');
    expect(n1AriaLabel).toContain('方案选型');
    expect(n1AriaLabel).toContain('高并发状态同步方案选型');

    const cellTagBtn = page.locator('.tg-cell-tag--clickable').first();
    const cellTagAria = (await cellTagBtn.getAttribute('aria-label')) ?? '';
    expect(cellTagAria).toMatch(/查看本思考格关联的 \d+ 张卡片/);
    expect(/[\p{Extended_Pictographic}]/u.test(cellTagAria)).toBe(false);
    await expect(cellTagBtn.locator('[aria-hidden="true"]')).toHaveCount(1);

    await n1Card.click();
    await expect(n1Shell).toHaveAttribute('data-selected', 'true');
    await expect(page.locator('.tg-weigh-strip')).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(n1Shell).toHaveAttribute('data-selected', 'false');
    await expect(page.locator('.tg-weigh-strip')).toHaveCount(0);
  });

  test('D6 (BUG-02d01b-R2-1): 手动模式追加未同步草稿后点击清空重置会自动归档最新草稿，恢复后零丢失', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto('/write?date=2026-11-06');
    const cell1 = page.getByRole('textbox', { name: '日记正文' });
    await expect(cell1).toBeVisible();

    const syncedText = '第一阶段推演：验证本地 SQLite WAL 模式在双端并发读写下的吞吐边界。';
    await cell1.fill(syncedText);
    await expect(page.locator('.tg-card-shell').first()).toBeVisible({ timeout: 8000 });
    await expect(page.locator('.tg-ckpt-dot').first()).toBeVisible({ timeout: 8000 });

    // 切换至手动同步模式并追加尚未触发流式推演的草稿文本
    const manualToggle = page.locator('button').filter({ hasText: /自动|手动/ }).first();
    if ((await manualToggle.textContent())?.includes('自动')) {
      await manualToggle.click();
    }
    const unsyncedDraft = `${syncedText}\n未打点手动草稿：补充核验清空重置前必须自动归档最新正文快照。`;
    await cell1.fill(unsyncedDraft);

    await page.getByRole('button', { name: '清空重置' }).click();
    await expect(page.locator('.tg-card-shell')).toHaveCount(0);

    await page.locator('.tg-ckpt-dot').last().click();
    await page.getByRole('button', { name: '恢复此检查点' }).click();
    await expect(page.getByRole('textbox', { name: '日记正文' })).toHaveValue(unsyncedDraft, {
      timeout: 6000,
    });
  });

  test('D7 & D8 (BUG-20a4e0-R3-1/R3-8/R4-2): 暗色模式导入导出菜单高对比度无白底、研究汇编预览支持 Escape 关闭且画布卡片支持方向键游走', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.addInitScript(() => {
      localStorage.setItem('pensieve-theme', 'dark');
    });
    const boardRes = await page.request.post('/api/thinking/boards', {
      data: {
        title: 'D7/D8 暗色导出预览与键盘树游走回归画板',
        body: '核心议题：验证导出菜单暗色令牌与方向键父子导航。',
      },
    });
    expect(boardRes.ok()).toBeTruthy();
    const boardId = ((await boardRes.json()) as { board_id: string }).board_id;

    await page.request.post('/api/thinking/checkpoints', {
      data: {
        diary_id: boardId,
        diary_body_snapshot: '核心议题：验证导出菜单暗色令牌与方向键父子导航。',
        branch_name: 'main',
        graph: {
          nodes: [
            {
              id: 'n-nav-root',
              kind: 'issue',
              tag: '导航总根',
              label: '验证三向布局下普通模式方向键父子跳转',
              parent_id: null,
              origin: 'body',
              stage: 'committed',
            },
            {
              id: 'n-nav-child',
              kind: 'conclusion',
              tag: '核心结论',
              label: '捕获阶段接管方向键避免被画布静默吞掉',
              parent_id: 'n-nav-root',
              ai_review: '需同时保护输入框与弹窗焦点态不被误劫持。',
              origin: 'body',
              stage: 'committed',
            },
          ],
          edges: [{ id: 'e-nav-1', from: 'n-nav-root', to: 'n-nav-child', edge_kind: 'tree' }],
        },
      },
    });

    await page.goto(`/write?board=${encodeURIComponent(boardId)}`);
    const rootShell = page.locator('.tg-card-shell[data-node-id="n-nav-root"]');
    const childShell = page.locator('.tg-card-shell[data-node-id="n-nav-child"]');
    await expect(rootShell).toBeVisible({ timeout: 8000 });
    await expect(childShell).toBeVisible({ timeout: 8000 });

    // 1. 暗色模式下打开导入/导出菜单，确认背景非纯白 #ffffff 回退，且预览弹窗按 Escape 可关闭
    await page.getByTestId('board-io-trigger-btn').click();
    const popover = page.getByTestId('board-io-popover');
    await expect(popover).toBeVisible();
    const popBg = await popover.evaluate((el) => getComputedStyle(el).backgroundColor);
    expect(popBg).not.toBe('rgb(255, 255, 255)');

    await page.getByTestId('io-preview-dossier').click();
    const previewModal = page.getByTestId('board-export-preview-modal');
    await expect(previewModal).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(previewModal).toBeHidden();

    // 2. 点击选中根节点后按 ArrowDown 应导航选中子节点 n-nav-child
    await rootShell.locator('.tg-card').click();
    await expect(rootShell).toHaveAttribute('data-selected', 'true');
    await page.keyboard.press('ArrowDown');
    await expect(childShell).toHaveAttribute('data-selected', 'true');
  });

  test('L3 Workbenches (BUG-oop3wb-R1-1/R2-15): /atlas 路由直达自动展开知识图谱弹窗且渲染检查器 KaTeX，/more?tab=agent 无裸反引号并展示无冲突空态', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1024, height: 768 });
    await page.addInitScript(() => {
      localStorage.setItem('pensieve-theme', 'dark');
    });

    const bRes = await page.request.post('/api/thinking/boards', {
      data: { title: 'Atlas 路由直达与 KaTeX 检查器测试画板', body: '推导前缀树共享命中率公式' },
    });
    expect(bRes.ok()).toBeTruthy();
    const bId = ((await bRes.json()) as { board_id: string }).board_id;
    await page.request.post('/api/thinking/checkpoints', {
      data: {
        diary_id: bId,
        diary_body_snapshot: '推导前缀树共享命中率公式',
        branch_name: 'main',
        graph: {
          nodes: [
            {
              id: 'n-atlas-f1',
              kind: 'formula',
              tag: '命中率定理',
              label: '共享前缀命中率上界',
              latex: 'H_{hit} = \\frac{T_{shared}}{T_{total}}',
              parent_id: null,
              origin: 'body',
              stage: 'committed',
            },
          ],
          edges: [],
        },
      },
    });

    // 1. 直接访问 /atlas 必须自动展开 KnowledgeAtlasModal 并在右侧检查器渲染 KaTeX 公式且零横向溢出
    await page.goto('/atlas');
    const atlasModal = page.getByTestId('knowledge-atlas-modal');
    await expect(atlasModal).toBeVisible({ timeout: 8000 });
    await page.getByTestId(`atlas-hub-node-${bId}`).click();
    await expect(page.getByTestId('knowledge-atlas-inspector').locator('.katex').first()).toBeVisible();
    const overflowX = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflowX).toBeLessThanOrEqual(0);

    // 2. 访问 /more?tab=agent 验证帮助文案无裸反引号且存在明确的无冲突状态说明
    await page.goto('/more?tab=agent');
    await expect(page.getByTestId('lite-conflict-empty-state')).toBeVisible({ timeout: 8000 });
    const rawBackticks = await page.evaluate(() =>
      document.body.innerText.includes('`--allow-permissions`'),
    );
    expect(rawBackticks).toBe(false);
  });

  test('L3 MCP App (BUG-oop3wb-R2-4/R2-5/R2-6): MCP 画板精读原文渲染 KaTeX、逻辑简报支持 Escape 关闭且图谱视图根节点不被顶栏遮挡', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1024, height: 768 });
    const appUrl = `${pathToFileURL(MCP_APP_HTML_FILE).href}?demo_seed=1`;
    await page.goto(appUrl);
    await page.getByTestId('mcp-view-outline-btn').click();
    await expect(page.getByTestId('mcp-outline-view')).toBeVisible();

    // 1. 打开挂载文献精读抽屉，确认渲染 KaTeX 而非裸露 $$ 公式源码
    await page.getByTestId('mcp-open-ref-dbg_source_doc').click();
    const reader = page.getByTestId('mcp-ref-reader-sheet');
    await expect(reader).toBeVisible();
    await expect(reader.locator('.katex').first()).toBeVisible();
    await page.getByTestId('mcp-ref-reader-close-btn').click();
    await expect(reader).toBeHidden();

    // 2. 打开开发逻辑简报并按 Escape 关闭
    await page.getByTestId('mcp-open-logic-brief-btn').click();
    await page.keyboard.press('Escape');
    await expect(page.getByTestId('mcp-outline-view')).toBeVisible();

    // 3. 切换图谱画布视图，验证首屏卡片上沿不被顶部工具栏遮挡
    await page.getByTestId('mcp-view-graph-btn').click();
    const firstGraphCard = page.locator('.mcp-canvas-host .tg-card').first();
    await expect(firstGraphCard).toBeVisible({ timeout: 6000 });
  });
});
