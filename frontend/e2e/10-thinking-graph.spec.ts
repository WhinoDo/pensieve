import { expect, test } from '@playwright/test';

test.describe('实时辅助思考图谱与 Checkpoint 分支引擎', () => {
  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 1360, height: 860 });
    await page.addInitScript(() => {
      localStorage.removeItem('pensieve-floating-editor-v1');
    });
  });

  test('停笔流式长卡、原文双向定位与虚线盲点飞入补全', async ({ page }) => {
    await page.goto('/write?date=2026-12-14');
    const editor = page.getByRole('textbox', { name: '日记正文' });
    await expect(editor).toBeVisible();
    await expect(page.getByRole('region', { name: '实时思考图谱' })).toBeVisible();

    await editor.fill(
      '核心问题：如何在七天赛期内做出高体感的实时思考图谱？\n方案 B：用 0.6B 零输出门控配合 35B 流式增量卡片。\n优势是命中 RadixAttention 前缀缓存零重算。\n风险是高频打字时请求容易并发堆积。',
    );

    // 停笔 600ms 后自动流式萌发多类 IBIS 卡片
    const solidCards = page.locator('.tg-card-shell[data-node-kind]:not([data-node-kind="ghost_question"])');
    await expect(solidCards.first()).toBeVisible({ timeout: 8000 });
    await expect(solidCards).toHaveCount(4, { timeout: 8000 });
    await expect(page.locator('.tg-card-shell[data-node-kind="ghost_question"]')).toHaveCount(1);

    // 默认极简工作区收起实时遥测条；从「视图与实验」菜单按需开启后显示 0.6B 延迟与 tok/s 读数
    const pane = page.getByRole('region', { name: '实时思考图谱' });
    await expect(pane.locator('.tg-telemetry-row')).toHaveCount(0);
    await pane.getByRole('button', { name: '打开视图与实验菜单' }).click();
    await pane.getByRole('button', { name: '切换实时遥测条' }).click();
    await expect(page.locator('.tg-metrics')).toContainText('ms');
    await expect(page.locator('.tg-metrics')).toContainText('tok/s');
    await page.keyboard.press('Escape');

    // 验证可插拔布局切换（纵向 ↔ 放射），切换后卡片依然完整渲染无报错
    await expect(pane).toHaveAttribute('data-layout-mode', 'vertical');
    await pane.getByRole('button', { name: '放射' }).click();
    await expect(pane).toHaveAttribute('data-layout-mode', 'radial');
    await expect(solidCards).toHaveCount(4);
    await pane.getByRole('button', { name: '纵向' }).click();
    await expect(pane).toHaveAttribute('data-layout-mode', 'vertical');

    // 悬停实线卡片 → 左侧原文出现微光定位高亮，且不抢夺输入框焦点
    await editor.focus();
    await solidCards.first().hover();
    await expect(page.locator('.editor-spotlight-mark')).toBeVisible();
    await expect(editor).toBeFocused();

    // 点击虚线盲点卡（形态 A）→ 默认思考格模式下在下方新建专属回答格并插入干净续写骨架，盲点卡保留在画布并切为「已在左侧待答」；
    // 再次点击仅定位光标不重复插入；在冒号后补写实质回答并停笔后，原盲点卡原地生长为实线子议题并长出回答子卡
    const beforeValue = await editor.inputValue();
    const ghostShell = page.locator('.tg-card-shell[data-node-kind="ghost_question"]').first();
    const ghostId = await ghostShell.getAttribute('data-node-id');
    expect(ghostId).toBeTruthy();
    await ghostShell.locator('.tg-card').click();
    const answerCell = page.getByRole('textbox', { name: '思考格 2' });
    await expect(answerCell).toBeVisible({ timeout: 4000 });
    await expect.poll(async () => (await answerCell.inputValue()).length).toBeGreaterThan(0);
    const seededAnswer = await answerCell.inputValue();
    expect(seededAnswer.includes('______')).toBe(false);
    expect(await editor.inputValue()).toBe(beforeValue);

    const sameGhostCard = page.locator(`.tg-card-shell[data-node-id="${ghostId}"]`);
    await expect(sameGhostCard).toBeVisible();
    await expect(sameGhostCard).toHaveAttribute('data-node-kind', 'ghost_question');
    await expect(sameGhostCard).toHaveAttribute('data-ghost-seeded', 'true');
    await expect(sameGhostCard).toContainText('已在左侧待答');

    // 专属动态下划输入槽：空槽位即时呈现（无 ___ 文本），且随输入字数增加而延长
    const emptyGhostSlot = page.locator(`[data-ghost-slot-id="${ghostId}"][data-ghost-slot-state="empty"]`);
    await expect(emptyGhostSlot).toBeAttached();
    const emptyAfterMetrics = await emptyGhostSlot.evaluate((el) => {
      const style = window.getComputedStyle(el, '::after');
      return { width: parseFloat(style.width), height: parseFloat(style.height), bg: style.backgroundImage };
    });
    expect(emptyAfterMetrics.width).toBeGreaterThan(20);
    expect(emptyAfterMetrics.height).toBeGreaterThanOrEqual(2);
    expect(emptyAfterMetrics.bg).toContain('gradient');

    // 二次点击同一待答盲点卡：仅聚焦定位到专属回答格末尾，绝不重复插入第二格或第二行引导句
    await sameGhostCard.locator('.tg-card').click();
    await expect(page.locator('.tg-cell-row')).toHaveCount(2);
    await expect(answerCell).toHaveValue(seededAnswer);

    // 支持一键撤销刚插入的引导骨架，恢复为单格且盲点卡恢复未种入状态、下划输入槽移除
    await page.getByRole('button', { name: '撤销上次补全' }).click();
    await expect(page.locator('.tg-cell-row')).toHaveCount(1);
    await expect(editor).toHaveValue(beforeValue);
    await expect(sameGhostCard).toHaveAttribute('data-ghost-seeded', 'false');
    await expect(page.locator(`[data-ghost-slot-id="${ghostId}"]`)).toHaveCount(0);

    // 再次点击种入引导骨架，验证下划范围随输入内容实时延长，并在停笔转正后自动撤下
    await sameGhostCard.locator('.tg-card').click();
    await expect(answerCell).toBeVisible({ timeout: 4000 });
    await expect.poll(async () => (await answerCell.inputValue()).length).toBeGreaterThan(0);
    const readyToAnswer = await answerCell.inputValue();

    await answerCell.fill(`${readyToAnswer}先看`);
    const filledGhostSlot = page.locator(`[data-ghost-slot-id="${ghostId}"][data-ghost-slot-state="filled"]`);
    await expect(filledGhostSlot).toBeVisible();
    const shortSlotWidth = await filledGhostSlot.evaluate((el) => el.getBoundingClientRect().width);

    await answerCell.fill(`${readyToAnswer}重点核对首字延迟与显存峰值指标。`);
    const longerSlotWidth = await filledGhostSlot.evaluate((el) => el.getBoundingClientRect().width);
    expect(longerSlotWidth).toBeGreaterThan(shortSlotWidth + 60);

    await expect(sameGhostCard).toHaveAttribute('data-node-kind', 'issue', { timeout: 8000 });
    await expect(page.locator(`[data-ghost-slot-id="${ghostId}"]`)).toHaveCount(0);
    await expect(
      page.locator('.tg-card-shell[data-node-kind="action"], .tg-card-shell[data-node-kind="fact"], .tg-card-shell[data-node-kind="conclusion"]').filter({
        hasText: '重点核对首字延迟与显存峰值指标',
      }),
    ).toBeVisible({ timeout: 8000 });

    // 继续写下一句个人判断建议 → 生成「💡 判断结论」卡片并内嵌展示「✦ AI 评价」
    const afterActionAnswer = await answerCell.inputValue();
    await answerCell.fill(`${afterActionAnswer}\n我的判断是：前线定制反馈必须沉淀进标准产品飞轮。`);
    const conclusionCard = page.locator('.tg-card-shell[data-node-kind="conclusion"]').filter({
      hasText: '前线定制反馈必须沉淀进标准产品飞轮',
    });
    await expect(conclusionCard).toBeVisible({ timeout: 8000 });
    await expect(conclusionCard.locator('.tg-card-kind')).toContainText(/核心主张|判断结论/);
    // AI 评价默认收起为轻量「前提自检」胶囊，避免干扰用户独立判断；点击后可按需展开
    await expect(conclusionCard.locator('.tg-card-ai-review')).toContainText('AI 评价');
    await expect(conclusionCard.locator('.tg-card-ai-review-text')).toHaveCount(0);
    await conclusionCard.locator('.tg-card-ai-review-toggle').click();
    await expect(conclusionCard.locator('.tg-card-ai-review-text')).toBeVisible();
  });

  test('中文输入法组合零触发与续写抢占保留已上屏卡片不闪烁', async ({ page }) => {
    await page.goto('/write?date=2026-12-15');
    const editor = page.getByRole('textbox', { name: '日记正文' });
    await expect(editor).toBeVisible();

    let streamCalls = 0;
    await page.route('**/api/thinking/stream', async (route) => {
      streamCalls += 1;
      await route.continue();
    });

    // 模拟中文拼音输入法组合态：期间绝不触发流式请求
    await editor.dispatchEvent('compositionstart');
    await editor.fill('拼音组合进行中尚未选词确认的临时文本');
    await page.waitForTimeout(850);
    expect(streamCalls).toBe(0);

    // 结束组合后正常触发并渲染初始卡片
    await editor.dispatchEvent('compositionend');
    const cards = page.locator('.tg-card-shell');
    await expect(cards.first()).toBeVisible({ timeout: 8000 });
    const countAfterFirst = await cards.count();
    expect(countAfterFirst).toBeGreaterThan(0);

    // 模拟在飞流被续写抢占：拦截第二轮流延迟返回，期间立刻续写，既有卡片全程保留不清空闪烁
    let aborted = false;
    await page.unroute('**/api/thinking/stream');
    await page.route('**/api/thinking/stream', async (route) => {
      const req = route.request();
      req.frame().page().once('requestfailed', (failed) => {
        if (failed === req) aborted = true;
      });
      await new Promise((resolve) => setTimeout(resolve, 900));
      try {
        await route.continue();
      } catch {
        // 已被前端 AbortController 抢占取消
      }
    });

    await editor.fill('拼音组合进行中尚未选词确认的临时文本，核心议题：测试流式抢占。');
    await page.waitForTimeout(700); // 触发第二轮在飞请求
    await editor.fill('拼音组合进行中尚未选词确认的临时文本，核心议题：测试流式抢占。优势是立即让路且保留既有卡片。');
    // 抢占瞬间已上屏卡片不归零
    expect(await cards.count()).toBeGreaterThanOrEqual(countAfterFirst);
    await expect.poll(() => aborted, { timeout: 4000 }).toBe(true);
  });

  test('手动拖拽微调卡片锁定坐标，后续增量不回弹且支持双击解锁', async ({ page }) => {
    await page.goto('/write?date=2026-12-16');
    const editor = page.getByRole('textbox', { name: '日记正文' });
    await expect(editor).toBeVisible();

    await editor.fill('核心议题：如何确保卡片微调后不回弹？\n方案 A：锁定 pinned 绝对坐标。');
    const rootCard = page.locator('.tg-card-shell[data-node-kind="issue"]').first();
    await expect(rootCard).toBeVisible({ timeout: 8000 });
    await page.waitForTimeout(600); // 等待首次 fitView(420ms) 与初生阻尼完全落定

    const beforeBox = await rootCard.boundingBox();
    expect(beforeBox).not.toBeNull();

    // 手动拖拽卡片微调位置
    await page.mouse.move(beforeBox!.x + beforeBox!.width / 2, beforeBox!.y + beforeBox!.height / 2);
    await page.mouse.down();
    await page.mouse.move(beforeBox!.x + beforeBox!.width / 2 + 72, beforeBox!.y + beforeBox!.height / 2 + 48, { steps: 8 });
    await page.mouse.up();

    await expect(rootCard).toHaveAttribute('data-pinned', 'true');
    const pinnedPosX = Number(await rootCard.getAttribute('data-pos-x'));
    const pinnedPosY = Number(await rootCard.getAttribute('data-pos-y'));
    const pinnedBox = await rootCard.boundingBox();
    expect(pinnedBox).not.toBeNull();
    expect(Math.abs(pinnedBox!.x - beforeBox!.x)).toBeGreaterThan(25);

    // 继续追加文本触发增量长出新卡片 → 已微调卡片坐标保持纹丝不动
    await editor.fill(
      '核心议题：如何确保卡片微调后不回弹？\n方案 A：锁定 pinned 绝对坐标。\n优势是用户亲手整理的构图不会被后续更新打乱。',
    );
    await expect(page.locator('.tg-card-shell[data-node-kind="pro"]')).toBeVisible({ timeout: 8000 });
    await page.waitForTimeout(400);

    const afterPosX = Number(await rootCard.getAttribute('data-pos-x'));
    const afterPosY = Number(await rootCard.getAttribute('data-pos-y'));
    expect(Math.abs(afterPosX - pinnedPosX)).toBeLessThanOrEqual(1);
    expect(Math.abs(afterPosY - pinnedPosY)).toBeLessThanOrEqual(1);
    const afterGrowthBox = await rootCard.boundingBox();
    expect(afterGrowthBox).not.toBeNull();
    expect(Math.abs(afterGrowthBox!.x - pinnedBox!.x)).toBeLessThan(3);
    expect(Math.abs(afterGrowthBox!.y - pinnedBox!.y)).toBeLessThan(3);

    // 双击锁定图标恢复自动排版
    await rootCard.locator('.tg-pin-badge').dblclick();
    await expect(rootCard).toHaveAttribute('data-pinned', 'false');
  });

  test('旁路 📎 历史参考异步到达不阻塞主轨，支持中性查阅与显式引入', async ({ page }) => {
    // 写入一条本地收集资料作为真实旁路历史参考源
    const doc = {
      title: 'SGLang 显存调优备忘',
      content: '在 AMD W7900D 48GB 上建议将静态显存比例控制在 0.74 并使用 EAGLE 投机解码。',
      source_kind: 'paste',
      source_path: null,
      source_modified_at: null,
    };
    const previewRes = await page.request.post('/api/inbox/preview', { data: { documents: [doc] } });
    expect(previewRes.ok()).toBe(true);
    const previewJson = await previewRes.json();
    const applyRes = await page.request.post('/api/inbox/apply', {
      data: { documents: [doc], content_hash: previewJson.content_hash, accept_indices: [0] },
    });
    expect(applyRes.ok()).toBe(true);

    await page.goto('/write?date=2026-12-17');
    const editor = page.getByRole('textbox', { name: '日记正文' });
    await expect(editor).toBeVisible();

    await editor.fill('思考 W7900D 部署 SGLang 的方案选择，优势是 48GB 显存充裕，计划采用 EAGLE 投机解码。');
    const ragBadge = page.locator('.tg-rag-badge').first();
    await expect(ragBadge).toBeVisible({ timeout: 8000 });
    await expect(page.locator('.tg-ref-counter')).toContainText('过往参考');

    await ragBadge.click();
    const popover = page.getByRole('dialog', { name: '过往历史参考' });
    await expect(popover).toBeVisible();
    await expect(popover).toContainText('SGLang 显存调优备忘');
    await popover.getByRole('button', { name: '引入当前思考' }).first().click();
    await expect(popover.getByText('✓ 已引入当前思考')).toBeVisible();
  });

  test('Checkpoint 悬停半透明预览与回滚折叠为已归档分支胶囊', async ({ page }) => {
    await page.goto('/write?date=2026-12-18');
    const editor = page.getByRole('textbox', { name: '日记正文' });
    await expect(editor).toBeVisible();

    const bodyV1 = '第一阶段议题：确认离线思考图谱的基本架构。';
    await editor.fill(bodyV1);
    const ckptDots = page.locator('.tg-ckpt-dot');
    await expect(ckptDots).toHaveCount(1, { timeout: 8000 });

    const bodyV2 = `${bodyV1}\n方案 A：尝试每轮重绘整张 Mermaid 图表。风险是全图闪烁。`;
    await editor.fill(bodyV2);
    await expect(ckptDots).toHaveCount(2, { timeout: 8000 });

    // 待新增圆点 #2 的入场弹簧稳定后记录悬停前坐标，严格验证悬停出现「将折叠 X 步」提示时零偏移（< 0.5px）
    await page.waitForTimeout(260);
    const dot0Before = await ckptDots.nth(0).boundingBox();
    const dot1Before = await ckptDots.nth(1).boundingBox();
    expect(dot0Before).not.toBeNull();
    expect(dot1Before).not.toBeNull();

    // 悬停历史圆点 #1 → 展示预览条、标亮保留目标节点并把后续新增节点降为半透明（data-preview-dimmed="true"）
    await ckptDots.first().hover();
    await expect(page.locator('.tg-rollback-bar')).toBeVisible();
    await expect(page.locator('.tg-archive-preview-pill')).toContainText('将折叠 1 步');
    const dot0After = await ckptDots.nth(0).boundingBox();
    const dot1After = await ckptDots.nth(1).boundingBox();
    expect(Math.abs((dot0After?.x ?? 0) - (dot0Before?.x ?? 0))).toBeLessThan(0.5);
    expect(Math.abs((dot0After?.y ?? 0) - (dot0Before?.y ?? 0))).toBeLessThan(0.5);
    expect(Math.abs((dot1After?.x ?? 0) - (dot1Before?.x ?? 0))).toBeLessThan(0.5);
    expect(Math.abs((dot1After?.y ?? 0) - (dot1Before?.y ?? 0))).toBeLessThan(0.5);
    await expect(page.locator('.tg-card-shell[data-preview-dimmed="true"]').first()).toBeVisible();
    await expect(page.locator('.tg-card-shell[data-preview-target="true"]').first()).toBeVisible();

    // 点击圆点 #1 并确认「回退并分叉」
    await ckptDots.first().click();
    await page.locator('.tg-rollback-note').fill('Mermaid 重绘方案会闪烁');
    await page.getByRole('button', { name: '回退并分叉' }).click();

    await expect(editor).toHaveValue(bodyV1);
    await expect(ckptDots).toHaveCount(1);
    const pane = page.getByRole('region', { name: '实时思考图谱' });
    await pane.getByRole('button', { name: '打开视图与实验菜单' }).click();
    await pane.getByRole('button', { name: '切换实时遥测条' }).click();
    await page.keyboard.press('Escape');
    await expect(page.locator('.tg-cache-chip')).toBeVisible();
    const archivedCapsule = page.locator('.tg-archived-capsule');
    await expect(archivedCapsule).toHaveCount(1);
    await expect(archivedCapsule).toContainText('已归档分支');
    await expect(archivedCapsule).toContainText('#1 后续归档');

    // 从 #1 分叉继续推进到 #2、#3，再从 #3 回退至 #2（不填备注），构造第 2 条归档分支并验证区分度
    const bodyV2Fork = `${bodyV1}\n方案 B：采用 SSE 流式增量指令更新图谱。`;
    await editor.fill(bodyV2Fork);
    await expect(ckptDots).toHaveCount(2, { timeout: 8000 });

    const bodyV3Fork = `${bodyV2Fork}\n方案 C：额外引入远程轮询中转层。`;
    await editor.fill(bodyV3Fork);
    await expect(ckptDots).toHaveCount(3, { timeout: 8000 });

    await ckptDots.nth(1).click();
    await page.getByRole('button', { name: '回退并分叉' }).click();
    await expect(editor).toHaveValue(bodyV2Fork);
    await expect(ckptDots).toHaveCount(2);

    // 两条归档分支聚合为单一入口胶囊（2条），且 #1 与 #2 圆点均带有分叉锚点标记
    await expect(archivedCapsule).toHaveCount(1);
    await expect(archivedCapsule).toContainText('已归档分支 · 2条');
    await expect(page.locator('.tg-ckpt-fork-pip')).toHaveCount(2);

    // 点击已归档胶囊只读对比两条分支（分叉来源与各自增量内容清晰区分），并验证切回早期 #1 分叉分支
    await archivedCapsule.click();
    const drawer = page.getByRole('region', { name: '已归档分支只读视图' });
    await expect(drawer).toBeVisible();
    const branchCards = drawer.locator('.tg-archived-branch-card');
    await expect(branchCards).toHaveCount(2);
    await expect(branchCards.nth(0)).toContainText('#2 后续归档');
    await expect(branchCards.nth(0)).toContainText('方案 C');
    await expect(branchCards.nth(1)).toContainText('自 #1 分叉');
    await expect(branchCards.nth(1)).toContainText('Mermaid 重绘方案会闪烁');

    await branchCards.nth(1).getByRole('button', { name: '切回此步' }).click();
    await expect(editor).toHaveValue(bodyV2);
    await expect(ckptDots).toHaveCount(2);
  });

  test('时间轴滑块双向拖动：实时快照预演、Esc 取消、未打点草稿防丢与向右拉回恢复', async ({ page }) => {
    await page.goto('/write?date=2026-12-26');
    const editor = page.getByRole('textbox', { name: '日记正文' });
    await expect(editor).toBeVisible();

    const s1 = '第一阶段：梳理桌面端离线思考图谱基线。';
    await editor.fill(s1);
    const ckptDots = page.locator('.tg-ckpt-dot');
    const ghostDots = page.locator('.tg-ckpt-ghost-dot');
    await expect(ckptDots).toHaveCount(1, { timeout: 8000 });

    const s2 = `${s1}\n方案甲：采用定时轮询同步画布节点。`;
    await editor.fill(s2);
    await expect(ckptDots).toHaveCount(2, { timeout: 8000 });

    const s3 = `${s2}\n风险是轮询在高频写作下延迟偏高且费电。`;
    await editor.fill(s3);
    await expect(ckptDots).toHaveCount(3, { timeout: 8000 });

    const rulerPointer = page.getByTestId('tg-ckpt-ruler-pointer');
    await expect(rulerPointer).toBeVisible();
    const dot0Box = await ckptDots.nth(0).boundingBox();
    const dot1Box = await ckptDots.nth(1).boundingBox();
    const dot2Box = await ckptDots.nth(2).boundingBox();
    const pointerInitBox = await rulerPointer.boundingBox();
    expect(dot0Box && dot1Box && dot2Box && pointerInitBox).toBeTruthy();
    const x0 = (dot0Box?.x ?? 0) + (dot0Box?.width ?? 0) / 2;
    const x1 = (dot1Box?.x ?? 0) + (dot1Box?.width ?? 0) / 2;
    const x2 = (dot2Box?.x ?? 0) + (dot2Box?.width ?? 0) / 2;
    const rulerY = (pointerInitBox?.y ?? 0) + (pointerInitBox?.height ?? 0) / 2;
    const pointerInitX = (pointerInitBox?.x ?? 0) + (pointerInitBox?.width ?? 0) / 2;
    // 初始箭头尖端正对最新节点 #3 中心
    expect(Math.abs(pointerInitX - x2)).toBeLessThan(1.5);

    // 1) 按住下方刻度箭头向左拖到 #2 与 #3 中间偏左（35% 处，不松手）：箭头连续停在中间，画布/正文预演 #2，按 Esc 弹性归位
    const midBetween2And3Left = x1 + (x2 - x1) * 0.35;
    await page.mouse.move(x2, rulerY);
    await page.mouse.down();
    await page.mouse.move(midBetween2And3Left, rulerY, { steps: 6 });
    await expect
      .poll(async () => {
        const midDragBox = await rulerPointer.boundingBox();
        if (!midDragBox) return 999;
        return Math.abs(midDragBox.x + midDragBox.width / 2 - midBetween2And3Left);
      })
      .toBeLessThan(1.5);
    await expect(page.locator('.editor-scrub-banner')).toBeVisible();
    await expect(editor).toHaveAttribute('readonly', '');
    await expect(editor).toHaveValue(s2);
    await expect(page.locator('.tg-scrub-live-bar')).toContainText('松手归档 1 步');

    await page.keyboard.press('Escape');
    await page.mouse.up();
    await expect(page.locator('.editor-scrub-banner')).toHaveCount(0);
    await expect(editor).toHaveValue(s3);
    await expect(ckptDots).toHaveCount(3);

    // 2) 在 #3 后追加未打点草稿，把下方刻度箭头拖到 #1 与 #2 中间偏左（32% 处）松手：验证箭头从中间位置弹性收回至左侧节点 #1 中心并归档
    await page.route('**/api/thinking/stream', async (route) => {
      await new Promise((resolve) => setTimeout(resolve, 4000));
      await route.abort();
    });
    const draftBody = `${s3}\n补充未打点草稿：顺便记录一个临时灵感。`;
    await editor.fill(draftBody);

    const midBetween1And2Left = x0 + (x1 - x0) * 0.32;
    await page.mouse.move(x2, rulerY);
    await page.mouse.down();
    await page.mouse.move(midBetween1And2Left, rulerY, { steps: 8 });
    await expect(editor).toHaveValue(s1);
    await expect(page.locator('.tg-scrub-live-bar')).toContainText('松手归档 3 步');
    await page.mouse.up();
    await page.unroute('**/api/thinking/stream');

    // 松手后：当前活跃剩 #1，右侧出现 3 个虚线节点 (#2, #3, #4)，且下方箭头弹性收回至 #1 中心对齐
    await expect(ckptDots).toHaveCount(1, { timeout: 6000 });
    await expect(ghostDots).toHaveCount(3);
    await expect(editor).toHaveValue(s1);
    await expect
      .poll(async () => {
        const dBox = await ckptDots.nth(0).boundingBox();
        const pBox = await rulerPointer.boundingBox();
        if (!dBox || !pBox) return 999;
        return Math.abs(pBox.x + pBox.width / 2 - (dBox.x + dBox.width / 2));
      })
      .toBeLessThan(1.5);

    // 滑动归档后轻量补填放弃原因
    const postScrubBar = page.locator('.tg-post-scrub-bar');
    await expect(postScrubBar).toBeVisible();
    await postScrubBar.locator('.tg-rollback-note').fill('轮询方案延迟过高');
    await postScrubBar.getByRole('button', { name: '保存备注' }).click();
    await expect(postScrubBar).toHaveCount(0);

    // 3) 向右把下方刻度箭头拖到 #3 与 #4 虚线节点中间偏右（68% 处）松手：验证弹性收回至右侧 #4 节点中心并恢复全部进度
    const activeBox = await ckptDots.nth(0).boundingBox();
    const ghost2Box = await ghostDots.nth(1).boundingBox();
    const lastGhostBox = await ghostDots.nth(2).boundingBox();
    expect(activeBox && ghost2Box && lastGhostBox).toBeTruthy();
    const startRightX = (activeBox?.x ?? 0) + (activeBox?.width ?? 0) / 2;
    const xGhost3 = (ghost2Box?.x ?? 0) + (ghost2Box?.width ?? 0) / 2;
    const endRightX = (lastGhostBox?.x ?? 0) + (lastGhostBox?.width ?? 0) / 2;
    const midBetween3And4Right = xGhost3 + (endRightX - xGhost3) * 0.68;

    await page.mouse.move(startRightX, rulerY);
    await page.mouse.down();
    await page.mouse.move(midBetween3And4Right, rulerY, { steps: 8 });
    await expect(page.locator('.tg-scrub-live-bar')).toContainText('松手恢复 3 步');
    await expect(editor).toHaveValue(draftBody);
    await page.mouse.up();

    await expect(ckptDots).toHaveCount(4, { timeout: 6000 });
    await expect(ghostDots).toHaveCount(0);
    await expect(editor).toHaveValue(draftBody);
    await expect
      .poll(async () => {
        const d4Box = await ckptDots.nth(3).boundingBox();
        const pBox = await rulerPointer.boundingBox();
        if (!d4Box || !pBox) return 999;
        return Math.abs(pBox.x + pBox.width / 2 - (d4Box.x + d4Box.width / 2));
      })
      .toBeLessThan(1.5);
  });

  test('prefers-reduced-motion: reduce 无障碍降级正常工作', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await page.goto('/write?date=2026-12-19');
    const pane = page.getByRole('region', { name: '实时思考图谱' });
    await expect(pane).toHaveAttribute('data-reduced-motion', 'true');

    const editor = page.getByRole('textbox', { name: '日记正文' });
    await editor.fill('核对无障碍降级模式下的思考图谱输出。优势是切换瞬时响应无晕动。');
    const ghost = page.locator('.tg-card-shell[data-node-kind="ghost_question"] .tg-card');
    await expect(ghost).toBeVisible({ timeout: 8000 });

    // 降级模式下点击虚线盲点卡不出现飞行层，直接新建回答格落地插入
    await ghost.click();
    await expect(page.locator('.tg-ghost-flight')).toHaveCount(0);
    const answerCell = page.getByRole('textbox', { name: '思考格 2' });
    await expect(answerCell).toBeVisible({ timeout: 4000 });
    await expect.poll(async () => await answerCell.inputValue()).toContain('边界条件');
  });

  test('双层删除同步：错字容错不误删、部分删句零延迟剪枝、无 evidence 归纳卡语义移除及清空后时间轴找回', async ({ page }) => {
    await page.goto('/write?date=2026-12-20');
    const editor = page.getByRole('textbox', { name: '日记正文' });
    await expect(editor).toBeVisible();

    const s1 = '核心问题：如何让思考图谱与正文删减保持同步？';
    const s2 = '方案 B：前端按引用即时剪枝配合后端语义对账。';
    const s3 = '风险是如果每次删字都重绘整图会出现明显卡顿闪烁。';
    const initialBody = `${s1}\n${s2}\n${s3}`;
    await editor.fill(initialBody);

    const solidCards = page.locator('.tg-card-shell[data-node-kind]:not([data-node-kind="ghost_question"])');
    const allCards = page.locator('.tg-card-shell');
    await expect(solidCards).toHaveCount(3, { timeout: 8000 });
    const ckptDots = page.locator('.tg-ckpt-dot');
    await expect(ckptDots).toHaveCount(1, { timeout: 8000 });

    // 1) 改两个错字：模拟 0.6B 门控判定措辞微调跳过，验证停笔 350ms 本地剪枝不会误删改错字的卡片
    await page.route('**/api/thinking/stream', async (route) => {
      const payload = route.request().postDataJSON() as { seq: number };
      const sse = [
        `event: gate\ndata: ${JSON.stringify({ seq: payload.seq, should_update: false, thinking_move: 'framing', complexity: 1, label_mass: 0.96, need_rag: false, effort: 'off', gate_ms: 14, fallback: false })}\n\n`,
        `event: done\ndata: ${JSON.stringify({ seq: payload.seq, skipped: true, ops_count: 0 })}\n\n`,
      ].join('');
      await route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
    });

    await editor.fill(`${s1}\n方案 B：前端按饮用即时剪枝配合后端语意对账。\n${s3}`);
    await page.waitForTimeout(550);
    await expect(solidCards).toHaveCount(3);
    await page.unroute('**/api/thinking/stream');

    // 2) 部分删除 s3：先人为延迟后端响应 700ms，验证 s3 已被本地零延迟剪枝，不等后端返回
    let capturedDeletionReq: Record<string, unknown> | null = null;
    let resolveDelayedRoute: (() => void) | null = null;
    const delayedRouteDone = new Promise<void>((resolve) => {
      resolveDelayedRoute = resolve;
    });
    await page.route('**/api/thinking/stream', async (route) => {
      capturedDeletionReq = route.request().postDataJSON() as Record<string, unknown>;
      await new Promise((resolve) => setTimeout(resolve, 700));
      try {
        await route.continue();
      } catch {
        // 请求若已被提前取消或解绑，忽略竞态报错
      } finally {
        resolveDelayedRoute?.();
      }
    });

    await editor.fill(`${s1}\n${s2}`);
    await expect(solidCards).toHaveCount(2, { timeout: 650 });
    await expect(page.locator('.tg-card-shell', { hasText: '明显卡顿闪烁' })).toHaveCount(0);
    await expect.poll(() => capturedDeletionReq !== null, { timeout: 2500 }).toBe(true);
    await delayedRouteDone;
    expect(String(capturedDeletionReq?.prev_body ?? '')).toContain('明显卡顿闪烁');
    await page.unroute('**/api/thinking/stream');

    // 3) 后端语义同步兜底：先通过流注入一张无 evidence 的归纳型卡片，随后删去支撑文本，验证后端 remove_node 精准移除
    let injectedInductive = false;
    await page.route('**/api/thinking/stream', async (route) => {
      const payload = route.request().postDataJSON() as { seq: number };
      if (!injectedInductive) {
        injectedInductive = true;
        const sse = [
          `event: gate\ndata: ${JSON.stringify({ seq: payload.seq, should_update: true, thinking_move: 'weighing', complexity: 2, label_mass: 0.92, need_rag: false, effort: 'off', gate_ms: 16, fallback: false })}\n\n`,
          `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_node', id: 'n_inductive_cloud', kind: 'con', label: '云端费用高昂且断网不可用', parent_id: 'n_root' }, tok_per_sec: 140 })}\n\n`,
          `event: done\ndata: ${JSON.stringify({ seq: payload.seq, skipped: false, ops_count: 1, tok_per_sec: 140 })}\n\n`,
        ].join('');
        await route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
        return;
      }
      await route.continue();
    });

    await editor.fill(`${s1}\n${s2}\n此外云端费用高昂且断网不可用。`);
    const inductiveCard = page.locator('.tg-card-shell', { hasText: '云端费用高昂且断网不可用' });
    await expect(inductiveCard).toBeVisible({ timeout: 4000 });

    // 删除该支撑句子 -> 无 evidence 归纳卡不会由前端误删，由真实后端语义对账输出 remove_node 移除
    await editor.fill(`${s1}\n${s2}`);
    await expect(inductiveCard).toHaveCount(0, { timeout: 6000 });
    await page.unroute('**/api/thinking/stream');

    // 4) 正文清空：停笔 350ms 立即清空右侧画布，历史 Checkpoint 仍留在时间轴，点击最新圆点可一键恢复正文与卡片
    await editor.fill('');
    await expect(allCards).toHaveCount(0, { timeout: 1500 });
    await expect(ckptDots.last()).toBeVisible();

    await ckptDots.last().click();
    const restoreBtn = page.getByRole('button', { name: '恢复此检查点' });
    await expect(restoreBtn).toBeVisible();
    await restoreBtn.click();

    await expect(editor).not.toHaveValue('');
    await expect(solidCards.first()).toBeVisible({ timeout: 4000 });
  });

  test('删改升级：原地覆盖替换同步、20 秒内存墓碑零模型原位复活与刷新防卡片诈尸', async ({ page }) => {
    await page.goto('/write?date=2026-12-25');
    const editor = page.getByRole('textbox', { name: '日记正文' });
    await expect(editor).toBeVisible();

    const s1 = '核心问题：如何设计离线可用的实时思考同步？';
    const s2 = '方案 A：调用外部云端接口省事但成本偏高。';
    const s3 = '风险是每次删字都重绘整图会导致明显闪烁。';
    await editor.fill(`${s1}\n${s2}\n${s3}`);

    const solidCards = page.locator('.tg-card-shell[data-node-kind]:not([data-node-kind="ghost_question"])');
    await expect(solidCards).toHaveCount(3, { timeout: 8000 });
    const ckptDots = page.locator('.tg-ckpt-dot');
    await expect(ckptDots).toHaveCount(1, { timeout: 8000 });

    const s3Card = page.locator('.tg-card-shell', { hasText: '明显闪烁' });
    await expect(s3Card).toBeVisible();
    const originalS3NodeId = await s3Card.getAttribute('data-node-id');
    expect(originalS3NodeId).toBeTruthy();

    // 1) 剪切 s3 等待 350ms 本地剪枝并落剪枝后 Checkpoint，随后将 s3 粘贴回文档开头 -> 命中 20 秒墓碑原 ID 复活且零 /api/thinking/stream 调用
    await editor.fill(`${s1}\n${s2}`);
    await expect(s3Card).toHaveCount(0, { timeout: 1500 });
    await expect(ckptDots).toHaveCount(2, { timeout: 5000 });

    let streamCallsDuringRestore = 0;
    await page.route('**/api/thinking/stream', async (route) => {
      streamCallsDuringRestore += 1;
      await route.continue();
    });

    await editor.fill(`${s3}\n${s1}\n${s2}`);
    const restoredS3Card = page.locator(`.tg-card-shell[data-node-id="${originalS3NodeId}"]`);
    await expect(restoredS3Card).toBeVisible({ timeout: 1500 });
    await page.waitForTimeout(550);
    expect(streamCallsDuringRestore).toBe(0);
    await page.unroute('**/api/thinking/stream');

    // 2) 原地覆盖替换（删 A 写 B，且新句更长，净字数未缩短）：旧方案 A 卡片立即剪枝，新方案 B 卡片生成
    const s2Replaced = '方案 B：完全改用本地 SGLang 双端口引擎离线零网络依赖且响应更稳。';
    await editor.fill(`${s3}\n${s1}\n${s2Replaced}`);
    await expect(page.locator('.tg-card-shell', { hasText: '外部云端接口' })).toHaveCount(0, { timeout: 2500 });
    await expect(page.locator('.tg-card-shell', { hasText: 'SGLang' })).toBeVisible({ timeout: 6000 });

    // 3) 再次删去 s3 并等待后端零模型快路径落剪枝 Checkpoint，刷新页面后验证 s3 卡片不会“诈尸”复活
    await editor.fill(`${s1}\n${s2Replaced}`);
    await expect(page.locator('.tg-card-shell', { hasText: '明显闪烁' })).toHaveCount(0, { timeout: 1500 });
    await page.waitForTimeout(700);

    await page.reload();
    await expect(editor).toBeVisible();
    await expect(solidCards).toHaveCount(2, { timeout: 6000 });
    await expect(page.locator('.tg-card-shell', { hasText: '明显闪烁' })).toHaveCount(0);
  });

  test('全屏思考图谱占满主工作区，悬浮写作舱支持停靠切换、自由拖拽与最小化胶囊恢复', async ({ page }) => {
    await page.goto('/write?date=2026-12-21');
    const mainBox = await page.locator('.shell-main').boundingBox();
    const pane = page.getByRole('region', { name: '实时思考图谱' });
    await expect(pane).toHaveAttribute('data-fullscreen', 'true');
    const paneBox = await pane.boundingBox();
    expect(mainBox).not.toBeNull();
    expect(paneBox).not.toBeNull();
    expect(Math.abs(paneBox!.width - mainBox!.width)).toBeLessThanOrEqual(2);
    expect(Math.abs(paneBox!.height - mainBox!.height)).toBeLessThanOrEqual(2);

    const pod = page.locator('.floating-editor-pod');
    const editor = page.getByRole('textbox', { name: '日记正文' });
    await expect(pod).toHaveAttribute('data-dock-mode', 'left');
    await expect(pod).toHaveAttribute('data-pod-state', 'normal');

    const draft = '核心问题：全屏画布上如何灵活停靠悬浮写作舱？';
    await editor.fill(draft);

    // 切换底部居中停靠
    await pod.getByRole('button', { name: '居底' }).click();
    await expect(pod).toHaveAttribute('data-dock-mode', 'bottom');
    await expect(editor).toHaveValue(draft);

    // 拖拽写作舱顶栏自由移动
    const headerBox = await pod.locator('.floating-pod-header').boundingBox();
    expect(headerBox).not.toBeNull();
    await page.mouse.move(headerBox!.x + 48, headerBox!.y + headerBox!.height / 2);
    await page.mouse.down();
    await page.mouse.move(headerBox!.x + 118, headerBox!.y - 36, { steps: 6 });
    await page.mouse.up();
    await expect(pod).toHaveAttribute('data-dock-mode', 'free');

    // 恢复左侧停靠并验证最小化为悬浮胶囊后再展开
    await pod.getByRole('button', { name: '居左' }).click();
    await expect(pod).toHaveAttribute('data-dock-mode', 'left');

    await pod.getByRole('button', { name: '收起悬浮输入框' }).click();
    await expect(pod).toHaveAttribute('data-pod-state', 'minimized');
    const pill = pod.locator('.floating-pod-pill');
    await expect(pill).toBeVisible();
    await expect(pill).toContainText('2026-12-21');

    await pill.click();
    await expect(pod).toHaveAttribute('data-pod-state', 'normal');
    await expect(editor).toBeVisible();
    await expect(editor).toHaveValue(draft);
  });

  test('悬浮写作舱最小化时点击 💭 虚线盲点卡自动展开并飞入光标处', async ({ page }) => {
    await page.goto('/write?date=2026-12-22');
    const pod = page.locator('.floating-editor-pod');
    const editor = page.getByRole('textbox', { name: '日记正文' });
    const seed =
      '核心问题：最小化输入框浏览全屏图谱时点击盲点卡会发生什么？\n方案 A：自动展开悬浮写作舱再将追问骨架飞入光标。';
    await editor.fill(seed);

    const ghostShell = page.locator('.tg-card-shell[data-node-kind="ghost_question"]').first();
    await expect(ghostShell).toBeVisible({ timeout: 8000 });
    const ghostId = await ghostShell.getAttribute('data-node-id');

    await pod.getByRole('button', { name: '收起悬浮输入框' }).click();
    await expect(pod).toHaveAttribute('data-pod-state', 'minimized');

    await ghostShell.locator('.tg-card').click();
    await expect(pod).toHaveAttribute('data-pod-state', 'normal', { timeout: 4000 });
    const answerCell = page.getByRole('textbox', { name: '思考格 2' });
    await expect(answerCell).toBeVisible({ timeout: 6000 });
    await expect.poll(async () => (await answerCell.inputValue()).length, { timeout: 6000 }).toBeGreaterThan(0);
    expect(await editor.inputValue()).toBe(seed);
    const seededGhost = page.locator(`.tg-card-shell[data-node-id="${ghostId}"]`);
    await expect(seededGhost).toBeVisible();
    await expect(seededGhost).toHaveAttribute('data-node-kind', 'ghost_question');
    await expect(seededGhost).toHaveAttribute('data-ghost-seeded', 'true');
  });

  test('节点操作轮盘：右键滑选发散、手动添加知识节点、挂载文献源节点深挖与清空正文防误删', async ({ page }) => {
    await page.goto('/write?date=2026-12-23');
    const editor = page.getByRole('textbox', { name: '日记正文' });
    await expect(editor).toBeVisible();

    // 1) 自由输入生成初始种子节点（卡片底部不再有旧版常驻按钮排）
    await editor.fill('核心议题：本地 12GB 显卡如何借助文献索引实现深度思考发散？');
    const issueCard = page.locator('.tg-card-shell[data-node-kind="issue"]').first();
    await expect(issueCard).toBeVisible({ timeout: 8000 });
    await expect(issueCard.locator('.tg-card-quick-bar')).toHaveCount(0);
    await page.waitForTimeout(550); // 等待初始 fitView 落定

    // 2) 通过卡片微入口呼出驻留轮盘，选择南片「✎ 添加节点」手动添加一条正式知识子节点
    await issueCard.getByRole('button', { name: '呼出节点操作轮盘' }).click();
    const wheel = page.locator('.tg-wheel-root');
    await expect(wheel).toHaveAttribute('data-wheel-open', 'true');
    await expect(wheel).toHaveAttribute('data-wheel-mode', 'sticky');
    await page.getByRole('menuitem', { name: /添加节点/ }).click();

    const manualDialog = page.getByRole('dialog', { name: '手动添加知识节点' });
    await expect(manualDialog).toBeVisible();
    await manualDialog.getByLabel('知识节点内容').fill('CPU 离线 INT8 向量检索仅占约 30MB 内存');
    await manualDialog.getByRole('button', { name: '添加节点', exact: true }).click();
    await expect(manualDialog).toBeHidden();

    const manualCard = page.locator('.tg-card-shell[data-node-origin="node_input"]', {
      hasText: 'CPU 离线 INT8 向量检索仅占约 30MB 内存',
    });
    await expect(manualCard).toBeVisible({ timeout: 4000 });

    // 3) 在初始节点上按住右键滑向北片「✦ AI 发散」并松开触发，切换为节点焦点输入舱
    const cardBox = await issueCard.locator('.tg-card').boundingBox();
    expect(cardBox).not.toBeNull();
    const cx = cardBox!.x + cardBox!.width / 2;
    const cy = cardBox!.y + cardBox!.height / 2;
    await page.mouse.move(cx, cy);
    await page.mouse.down({ button: 'right' });
    await expect(wheel).toHaveAttribute('data-wheel-open', 'true');
    await page.mouse.move(cx, cy - 58, { steps: 6 });
    await expect(wheel).toHaveAttribute('data-active-action', 'diverge');
    await expect(wheel.locator('.tg-wheel-slice-layer[data-slice-id="diverge"]')).toHaveClass(/is-active/);
    await page.waitForTimeout(240);
    await page.mouse.up({ button: 'right' });

    const focusPanel = page.locator('.tg-focus-panel');
    await expect(focusPanel).toBeVisible();

    // 发散输入框默认折叠不显示，点击发散方向胶囊后展开，再次点击当前激活胶囊或「收起」可折叠
    await expect(focusPanel.locator('.tg-focus-textarea')).toHaveCount(0);
    await expect(focusPanel.locator('.tg-focus-mode-pill')).toBeVisible();
    await focusPanel.locator('.tg-focus-mode-chip').first().click();
    await expect(focusPanel.locator('.tg-focus-textarea')).toBeVisible();

    // 验证深色模式下节点发散输入框与自由写同源（透明直透深色毛玻璃底，浅色墨迹高对比清晰可读，绝无白底白字）
    const prevTheme = await page.evaluate(() => {
      const prev = document.documentElement.getAttribute('data-theme');
      document.documentElement.setAttribute('data-theme', 'dark');
      return prev;
    });
    const darkContrast = await page.evaluate(() => {
      const ta = document.querySelector('.tg-focus-textarea');
      const pod = document.querySelector('.floating-pod-surface');
      if (!ta || !pod) return null;
      const taStyle = window.getComputedStyle(ta);
      const podStyle = window.getComputedStyle(pod);
      return {
        taBg: taStyle.backgroundColor,
        taColor: taStyle.color,
        podBg: podStyle.backgroundColor,
      };
    });
    expect(darkContrast).not.toBeNull();
    expect(darkContrast!.taBg).toBe('rgba(0, 0, 0, 0)');
    // 深色模式文字为浅白 (rgb >= 230)，外层毛玻璃舱底为深色 (rgb <= 45)
    const inkRgb = (darkContrast!.taColor.match(/\d+/g) ?? []).slice(0, 3).map(Number);
    const podRgb = (darkContrast!.podBg.match(/\d+/g) ?? []).slice(0, 3).map(Number);
    expect(Math.min(...inkRgb)).toBeGreaterThanOrEqual(230);
    expect(Math.max(...podRgb)).toBeLessThanOrEqual(45);
    await page.evaluate((prev) => {
      if (prev) document.documentElement.setAttribute('data-theme', prev);
      else document.documentElement.removeAttribute('data-theme');
    }, prevTheme);

    await focusPanel.getByRole('button', { name: '✦ 向外发散' }).click();

    const candidateCards = page.locator('.tg-card-shell[data-node-stage="candidate"]');
    await expect(candidateCards.first()).toBeVisible({ timeout: 8000 });

    // 采纳第一张候选卡转为实线节点
    const firstCandId = await candidateCards.first().getAttribute('data-node-id');
    expect(firstCandId).toBeTruthy();
    await candidateCards.first().getByRole('button', { name: '✓ 采纳' }).click();
    await expect(page.locator(`.tg-card-shell[data-node-id="${firstCandId}"]`)).toHaveAttribute(
      'data-node-stage',
      'committed',
      { timeout: 6000 },
    );

    // 3) 给聚焦节点挂载参考文献并生成 📚 文献源节点
    await focusPanel.getByRole('button', { name: '+ 挂载参考文献' }).click();
    const dialog = page.getByRole('dialog', { name: '挂载参考文献' });
    await expect(dialog).toBeVisible();
    await dialog.getByRole('tab', { name: /粘贴文献摘录/ }).click();
    await dialog.getByLabel(/文献标题/).fill('本地轻量化向量检索方案');
    await dialog
      .getByLabel(/文献正文/)
      .fill(
        '# 零显存语义检索\n\n使用 CPU 上的 INT8 ONNX 中文向量模型对分块文献做离线语义召回，避免占用 GPU 显存。\n\n# 局部上下文控制\n\n每轮节点发散仅向小模型传入祖先路径与 Top-4 文献片段。',
      );
    await dialog.getByRole('button', { name: '确认挂载' }).click();
    await expect(dialog).toBeHidden({ timeout: 6000 });

    const sourceCard = page.locator('.tg-card-shell[data-node-kind="source"]').first();
    await expect(sourceCard).toBeVisible({ timeout: 6000 });

    // 4) 基于文献源节点向深处发散，验证生成带文献原文引用的派生节点并可打开侧边阅读器高亮
    await focusPanel.getByRole('button', { name: '✦ 向外发散' }).click();
    const refQuoteBtn = page.locator('.tg-card-ref-quote').first();
    await expect(refQuoteBtn).toBeVisible({ timeout: 8000 });
    await refQuoteBtn.click();

    const readerDrawer = page.getByRole('complementary', { name: '参考文献原文阅读器' });
    await expect(readerDrawer).toBeVisible({ timeout: 6000 });
    await expect(readerDrawer.locator('.tg-ref-reader-mark')).toBeVisible();
    await readerDrawer.getByRole('button', { name: '关闭文献阅读器' }).click();
    await expect(readerDrawer).toBeHidden();

    // 5) 退出焦点并清空主正文，验证文献源节点、手写知识节点与非正文发散节点受不变量 #1 保护不被误删
    await focusPanel.getByRole('button', { name: '返回自由写' }).click();
    await expect(editor).toBeVisible();
    await editor.fill('');
    await page.waitForTimeout(600);
    await expect(sourceCard).toBeVisible();
    await expect(manualCard).toBeVisible();
  });

  test('长卡片支持「查看全部内容 / 只看缩略」切换，且多分支大图从子节点发散时始终聚焦在正在生成的节点上', async ({ page }) => {
    await page.goto('/write?date=2026-12-24');
    const editor = page.getByRole('textbox', { name: '日记正文' });
    await expect(editor).toBeVisible();

    // 1) 先构造跨度很大的多主题多分支画布（3 棵并列树，总宽逾 2600px）
    await page.route('**/api/thinking/stream', async (route) => {
      const payload = route.request().postDataJSON() as { seq: number };
      const ops = [
        { op: 'upsert_node', id: 'n_t1', kind: 'issue', label: '第一棵主题树：桌面端打包流水线', parent_id: null },
        { op: 'upsert_node', id: 'n_t1_a', kind: 'action', label: 'Windows NSIS 离线安装包验证', parent_id: 'n_t1' },
        { op: 'upsert_node', id: 'n_t1_b', kind: 'action', label: 'macOS DMG 签名公证检查', parent_id: 'n_t1' },
        { op: 'upsert_node', id: 'n_t1_c', kind: 'action', label: 'SQLite 迁移回归冒烟', parent_id: 'n_t1' },
        { op: 'upsert_node', id: 'n_t2', kind: 'issue', label: '第二棵主题树：思考图谱深层推演体验', parent_id: null },
        { op: 'upsert_node', id: 'n_t2_child', kind: 'option', label: '局部路径裁剪配合子节点定向发散', parent_id: 'n_t2' },
        { op: 'upsert_node', id: 'n_t3', kind: 'issue', label: '第三棵主题树：本地向量检索内存预算', parent_id: null },
        { op: 'upsert_node', id: 'n_t3_a', kind: 'fact', label: 'ONNX INT8 权重常驻约 30MB', parent_id: 'n_t3' },
        { op: 'upsert_node', id: 'n_t3_b', kind: 'fact', label: '缺权重自动回退 2-gram 词法召回', parent_id: 'n_t3' },
      ];
      const sse = [
        `event: gate\ndata: ${JSON.stringify({ seq: payload.seq, should_update: true, thinking_move: 'branching', complexity: 3, label_mass: 0.91, need_rag: false, effort: 'low', gate_ms: 15, fallback: false })}\n\n`,
        ...ops.map(
          (op) => `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op, tok_per_sec: 155 })}\n\n`,
        ),
        `event: done\ndata: ${JSON.stringify({ seq: payload.seq, skipped: false, ops_count: ops.length, tok_per_sec: 155 })}\n\n`,
      ].join('');
      await route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
    });

    await editor.fill('多主题测试：同时推进桌面打包、思考图谱子节点发散与本地向量检索三件事。');
    const targetChild = page.locator('.tg-card-shell[data-node-id="n_t2_child"]');
    await expect(targetChild).toBeVisible({ timeout: 8000 });
    await page.unroute('**/api/thinking/stream');

    const readViewportScale = async () =>
      page.evaluate(() => {
        const vp = document.querySelector<HTMLElement>('.react-flow__viewport');
        if (!vp) return 1;
        const m = vp.style.transform.match(/scale\(([^)]+)\)/);
        return m ? Number(m[1]) : 1;
      });

    // 先点「适配」切到全图鸟瞰：由于 3 棵并列树极宽，全图缩放会被拉远到 ~0.49（< 0.55）
    const pane = page.getByRole('region', { name: '实时思考图谱' });
    await pane.locator('.tg-header').getByRole('button', { name: '适配全部卡片视野' }).click();
    await expect.poll(readViewportScale, { timeout: 3000 }).toBeLessThan(0.55);

    // 2) 从子节点 n_t2_child 触发深层发散，返回带超长标题、长补充说明与长原文引用的候选子卡片
    const longLabel =
      '在深层子节点发散时仅按父锚点与当前生成批次计算局部视口包围盒，彻底隔离远端无关主题树的横向跨度干扰并维持高可读字号';
    const longNote =
      '具体机制：当整张画布已经积累十余个跨分支节点时，若继续调用无参全局 fitView 会将镜头缩放到 0.3 倍以下；改用局部生成包围盒配合 0.68 可读缩放下限后，即使连续向下深挖四五层也能一眼看清每张新卡完整论证依据。';
    const longQuote =
      '多主题测试：同时推进桌面打包、思考图谱子节点发散与本地向量检索三件事。';

    await page.route('**/api/thinking/diverge', async (route) => {
      const payload = route.request().postDataJSON() as { seq: number; target_node_id: string };
      const divergeOps = [
        {
          op: 'upsert_node',
          id: 'd_deep_long_1',
          kind: 'pro',
          label: longLabel,
          parent_id: payload.target_node_id,
          origin: 'ai_diverged',
          stage: 'candidate',
          note: longNote,
          evidence: { start: 0, end: longQuote.length, quote: longQuote, source_type: 'diary_body' },
        },
        {
          op: 'upsert_node',
          id: 'd_deep_2',
          kind: 'fact',
          label: '顶栏保留「适配」按钮以便随时切回全图总览',
          parent_id: payload.target_node_id,
          origin: 'ai_diverged',
          stage: 'candidate',
          note: '兼顾生成期局部精读与完成后全局鸟瞰两种视角需求。',
        },
        // 模拟跨分支误发出的实线顺序边，验证前端单父树边守卫彻底拦截不渲染
        {
          op: 'upsert_edge',
          id: 'e_rogue_cross_seq',
          from: 'n_t1_a',
          to: 'd_deep_2',
          relation: '错误顺序线',
        },
      ];
      const sse = [
        `event: meta\ndata: ${JSON.stringify({ seq: payload.seq, target_node_id: payload.target_node_id, mode: 'drill_down', tier_used: 'local', fallback: false, effort: 'low', ref_count: 0, chunk_hits: 0 })}\n\n`,
        ...divergeOps.map(
          (op) => `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op, tok_per_sec: 148 })}\n\n`,
        ),
        `event: done\ndata: ${JSON.stringify({ seq: payload.seq, skipped: false, ops_count: divergeOps.length, tok_per_sec: 148 })}\n\n`,
      ].join('');
      await route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
    });

    await targetChild.getByRole('button', { name: '呼出节点操作轮盘' }).click();
    await page.getByRole('menuitem', { name: /AI 发散/ }).click();
    const focusPanel = page.locator('.tg-focus-panel');
    await expect(focusPanel).toBeVisible();
    await focusPanel.getByRole('button', { name: '✦ 向外发散' }).click();

    const longCard = page.locator('.tg-card-shell[data-node-id="d_deep_long_1"]');
    await expect(longCard).toBeVisible({ timeout: 6000 });

    // 验证镜头已自动从 < 0.45 全图远景拉近聚焦到正在生成的子节点层（缩放 >= 0.72），且新卡片落在左侧输入舱右侧清晰可读区域
    await expect.poll(readViewportScale, { timeout: 4000 }).toBeGreaterThanOrEqual(0.72);
    await page.waitForTimeout(350);
    const podBox = await page.locator('.floating-editor-pod').boundingBox();
    const compactBox = await longCard.locator('.tg-card').boundingBox();
    expect(podBox).not.toBeNull();
    expect(compactBox).not.toBeNull();
    expect(compactBox!.x).toBeGreaterThan(podBox!.x + podBox!.width - 4);
    expect(compactBox!.width).toBeGreaterThanOrEqual(175);

    // 3) 验证长卡片默认处于缩略态并提供「查看全部内容」，点击后完整展开，再点击「只看缩略」恢复紧凑高度
    await expect(longCard).toHaveAttribute('data-expanded', 'false');
    const expandBtn = longCard.getByRole('button', { name: '查看全部内容' });
    await expect(expandBtn).toBeVisible();
    await expandBtn.click();

    await expect(longCard).toHaveAttribute('data-expanded', 'true');
    const collapseBtn = longCard.getByRole('button', { name: '只看缩略' });
    await expect(collapseBtn).toBeVisible();

    const expandedBox = await longCard.locator('.tg-card').boundingBox();
    expect(expandedBox).not.toBeNull();
    expect(expandedBox!.height).toBeGreaterThan(compactBox!.height + 60);

    // 展开态下标题、补充说明与引文均无截断溢出
    const anyClippedWhenExpanded = await longCard.evaluate((el) => {
      const label = el.querySelector<HTMLElement>('.tg-card-label');
      const note = el.querySelector<HTMLElement>('.tg-card-note');
      const quote = el.querySelector<HTMLElement>('.tg-card-quote');
      return (
        Boolean(label && label.scrollHeight > label.clientHeight + 2) ||
        Boolean(note && note.scrollHeight > note.clientHeight + 2) ||
        Boolean(quote && quote.scrollWidth > quote.clientWidth + 2)
      );
    });
    expect(anyClippedWhenExpanded).toBe(false);

    // 点击「只看缩略」恢复紧凑高度
    await collapseBtn.click();
    await expect(longCard).toHaveAttribute('data-expanded', 'false');
    await expect(longCard.getByRole('button', { name: '查看全部内容' })).toBeVisible();
    const restoredBox = await longCard.locator('.tg-card').boundingBox();
    expect(restoredBox).not.toBeNull();
    expect(restoredBox!.height).toBeLessThan(expandedBox!.height - 60);

    // 验证跨分支异常顺序边已被单父树守卫拦截，绝未渲染到画布上
    await expect(page.locator('#e_rogue_cross_seq')).toHaveCount(0);

    // 4) 验证直接删除正式实线节点：先切回全图视野定位另外两棵树的实线卡片，既可通过卡片右上角「删除节点」按钮直接删，也可通过操作轮盘「🗑 删除节点」删，且不改动左侧输入框正文
    await focusPanel.getByRole('button', { name: '返回自由写' }).click();
    await pane.locator('.tg-header').getByRole('button', { name: '适配全部卡片视野' }).click();
    await page.waitForTimeout(450);
    const proseBeforeDelete = await editor.inputValue();
    expect(proseBeforeDelete.length).toBeGreaterThan(10);

    const cardToDeleteByBtn = page.locator('.tg-card-shell[data-node-id="n_t1_c"]');
    await expect(cardToDeleteByBtn).toBeVisible();
    await cardToDeleteByBtn.hover();
    await cardToDeleteByBtn.getByRole('button', { name: '删除节点' }).click();
    await expect(cardToDeleteByBtn).toHaveCount(0);
    await expect(editor).toHaveValue(proseBeforeDelete);

    const cardToDeleteByWheel = page.locator('.tg-card-shell[data-node-id="n_t3_b"]');
    const siblingFactCard = page.locator('.tg-card-shell[data-node-id="n_t3_a"]');
    const branchRootCard = page.locator('.tg-card-shell[data-node-id="n_t3"]');
    const unrelatedRootCard = page.locator('.tg-card-shell[data-node-id="n_t1"]');
    await expect(cardToDeleteByWheel).toBeVisible();
    await cardToDeleteByWheel.getByRole('button', { name: '呼出节点操作轮盘' }).click();

    // 呼出轮盘期间：目标卡片左侧类型色光条加粗高亮并运行闪烁动画，其他卡片光条保持静态 4px
    await expect(cardToDeleteByWheel.locator('.tg-card')).toHaveAttribute('data-wheel-target', 'true');
    const targetRailStyle = await cardToDeleteByWheel.locator('.tg-card-rail').evaluate((el) => {
      const cs = getComputedStyle(el);
      return { width: cs.width, animationName: cs.animationName, boxShadow: cs.boxShadow };
    });
    expect(targetRailStyle.width).toBe('6px');
    expect(targetRailStyle.animationName).toBe('tg-rail-wheel-blink');
    expect(targetRailStyle.boxShadow).not.toBe('none');

    const otherRailStyle = await siblingFactCard.locator('.tg-card-rail').evaluate((el) => {
      const cs = getComputedStyle(el);
      return { width: cs.width, animationName: cs.animationName };
    });
    expect(otherRailStyle.width).toBe('4px');
    expect(otherRailStyle.animationName).toBe('none');

    await page.getByRole('menuitem', { name: /删除节点/ }).click();
    await expect(cardToDeleteByWheel).toHaveCount(0);
    await expect(editor).toHaveValue(proseBeforeDelete);

    // 5) 验证删除全部分支预览：悬停/聚焦「✕ 删整分支」时，所有被涉及到的父子卡片左侧光条全部亮红色，无关分支保持原色
    const unrelatedOriginalColor = await unrelatedRootCard
      .locator('.tg-card-rail')
      .evaluate((el) => getComputedStyle(el).backgroundColor);
    await branchRootCard.getByRole('button', { name: '呼出节点操作轮盘' }).click();
    await page.getByRole('menuitem', { name: /删除/ }).click();
    const deleteBranchBtn = page.locator('[data-wheel-sub-action="delete_branch"]');
    await expect(deleteBranchBtn).toBeVisible();
    await deleteBranchBtn.focus();

    await expect(branchRootCard.locator('.tg-card')).toHaveAttribute('data-delete-branch-preview', 'true');
    await expect(siblingFactCard.locator('.tg-card')).toHaveAttribute('data-delete-branch-preview', 'true');
    await expect(unrelatedRootCard.locator('.tg-card')).toHaveAttribute('data-delete-branch-preview', 'false');

    const rootDeleteRailColor = await branchRootCard
      .locator('.tg-card-rail')
      .evaluate((el) => getComputedStyle(el).backgroundColor);
    const childDeleteRailColor = await siblingFactCard
      .locator('.tg-card-rail')
      .evaluate((el) => getComputedStyle(el).backgroundColor);
    const unrelatedRailColorAfter = await unrelatedRootCard
      .locator('.tg-card-rail')
      .evaluate((el) => getComputedStyle(el).backgroundColor);

    expect(rootDeleteRailColor).toBe('rgb(220, 38, 38)');
    expect(childDeleteRailColor).toBe('rgb(220, 38, 38)');
    expect(unrelatedRailColorAfter).toBe(unrelatedOriginalColor);
    expect(unrelatedRailColorAfter).not.toBe('rgb(220, 38, 38)');

    await deleteBranchBtn.click();
    await expect(branchRootCard).toHaveCount(0);
    await expect(siblingFactCard).toHaveCount(0);
    await expect(unrelatedRootCard).toBeVisible();
    await expect(editor).toHaveValue(proseBeforeDelete);
  });

  test('不同类型候选卡片展示专属快捷选项：备选方案设为倾向、潜在顾虑找预案、行动计划一键写入正文', async ({ page }) => {
    await page.goto('/write?date=2026-12-27');
    const editor = page.getByRole('textbox', { name: '日记正文' });
    await expect(editor).toBeVisible();

    let seeded = false;
    await page.route('**/api/thinking/stream', async (route) => {
      const payload = route.request().postDataJSON() as { seq: number };
      if (!seeded) {
        seeded = true;
        const sse = [
          `event: gate\ndata: ${JSON.stringify({ seq: payload.seq, should_update: true, thinking_move: 'framing', complexity: 3, label_mass: 0.9, need_rag: false, effort: 'low', gate_ms: 12, fallback: false })}\n\n`,
          `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_node', id: 'iss_kind_root', kind: 'issue', label: '卡片差异化选项设计验证', parent_id: null, origin: 'body', stage: 'committed' }, tok_per_sec: 140 })}\n\n`,
          `event: done\ndata: ${JSON.stringify({ seq: payload.seq, skipped: false, ops_count: 1, tok_per_sec: 140 })}\n\n`,
        ].join('');
        await route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
        return;
      }
      await route.continue();
    });

    await editor.fill('核心议题：验证不同语义卡片类型具备专属快捷动作。');
    const rootIssue = page.locator('.tg-card-shell[data-node-id="iss_kind_root"]');
    await expect(rootIssue).toBeVisible({ timeout: 8000 });
    await page.unroute('**/api/thinking/stream');

    // Mock 发散返回 option / con / action 三种不同类型的候选卡片
    await page.route('**/api/thinking/diverge', async (route) => {
      const payload = route.request().postDataJSON() as { seq: number; target_node_id: string };
      const ops = [
        {
          op: 'upsert_node',
          id: 'cand_opt_1',
          kind: 'option',
          label: '按卡片类型动态分发快捷动作',
          parent_id: payload.target_node_id,
          origin: 'ai_diverged',
          stage: 'candidate',
        },
        {
          op: 'upsert_node',
          id: 'cand_con_1',
          kind: 'con',
          label: '按钮过多可能挤占窄卡片排版宽度',
          parent_id: payload.target_node_id,
          origin: 'ai_diverged',
          stage: 'candidate',
        },
        {
          op: 'upsert_node',
          id: 'cand_act_1',
          kind: 'action',
          label: '补齐各卡片类型单元测试与回归校验',
          parent_id: payload.target_node_id,
          origin: 'ai_diverged',
          stage: 'candidate',
        },
      ];
      const sse = [
        `event: diverge_meta\ndata: ${JSON.stringify({ seq: payload.seq, target_node_id: payload.target_node_id, mode: 'broad_explore', tier_used: 'local', fallback: false, effort: 'low', ref_count: 0, chunk_hits: 0 })}\n\n`,
        ...ops.map((op) => `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op, tok_per_sec: 145 })}\n\n`),
        `event: done\ndata: ${JSON.stringify({ seq: payload.seq, skipped: false, ops_count: ops.length, tok_per_sec: 145 })}\n\n`,
      ].join('');
      await route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
    });

    await rootIssue.getByRole('button', { name: '呼出节点操作轮盘' }).click();
    await page.getByRole('menuitem', { name: /AI 发散/ }).click();
    const focusPanel = page.locator('.tg-focus-panel');
    await expect(focusPanel).toBeVisible();
    // issue 节点在聚焦栏默认提供「🔀 展开方案」方向
    await expect(focusPanel.getByRole('button', { name: '🔀 展开方案' })).toHaveAttribute('aria-pressed', 'true');
    await focusPanel.getByRole('button', { name: '✦ 向外发散' }).click();
    await page.unroute('**/api/thinking/diverge');

    const optCard = page.locator('.tg-card-shell[data-node-id="cand_opt_1"]');
    const conCard = page.locator('.tg-card-shell[data-node-id="cand_con_1"]');
    const actCard = page.locator('.tg-card-shell[data-node-id="cand_act_1"]');
    await expect(optCard).toBeVisible({ timeout: 6000 });
    await expect(conCard).toBeVisible();
    await expect(actCard).toBeVisible();

    // 验证三种候选卡片各自呈现专属按钮而非千篇一律的「继续深挖」
    await expect(optCard.getByRole('button', { name: '★ 设为倾向' })).toBeVisible();
    await expect(optCard.getByRole('button', { name: '⚡ 挑刺' })).toBeVisible();
    await expect(conCard.getByRole('button', { name: '🛡 找预案' })).toBeVisible();
    await expect(conCard.getByRole('button', { name: '🔍 查边界' })).toBeVisible();
    await expect(actCard.getByRole('button', { name: '📝 入正文' })).toBeVisible();
    await expect(actCard.getByRole('button', { name: '▸ 拆步骤' })).toBeVisible();

    // 1) 点击备选方案候选卡「★ 设为倾向」：自动采纳转实线并点亮「★ 已倾向」标识
    await optCard.getByRole('button', { name: '★ 设为倾向' }).click();
    await expect(optCard).toHaveAttribute('data-node-stage', 'committed', { timeout: 6000 });
    await expect(optCard.locator('.tg-weighed-chip')).toBeVisible();

    // 2) 点击行动计划候选卡「📝 入正文」：自动采纳转实线并把 Markdown 待办写入日记正文
    await actCard.getByRole('button', { name: '📝 入正文' }).click();
    await expect(actCard).toHaveAttribute('data-node-stage', 'committed', { timeout: 6000 });
    await expect(editor).toHaveValue(/- \[ \] 补齐各卡片类型单元测试与回归校验/);

    // 3) 备选方案卡挂载子节点后，浮层工具栏同时展示「已倾向」与「折叠」，可直接折叠/展开子树
    await optCard.locator('.tg-card').click();
    await optCard.locator('.tg-port-add-btn').click();
    const childDialog = page.getByRole('dialog', { name: '手动添加知识节点' });
    await expect(childDialog).toBeVisible();
    await childDialog.getByLabel('知识节点内容').fill('子步骤：验证配置复用率');
    await childDialog.getByRole('button', { name: '添加节点' }).click();
    await expect(childDialog).toBeHidden();

    const optChildCard = page.locator('.tg-card-shell').filter({ hasText: '子步骤：验证配置复用率' });
    await expect(optChildCard).toBeVisible({ timeout: 5000 });
    await optCard.locator('.tg-card').click();
    await focusPanel.getByRole('button', { name: '更多卡片操作' }).click();
    await expect(page.getByRole('menuitem', { name: /取消方案倾向/ })).toBeVisible();
    await page.keyboard.press('Escape');
    await optCard.locator('.tg-card').click();
    await page.keyboard.press('Space');
    await expect(optChildCard).toHaveCount(0);
    const expandPortBtn = optCard.getByRole('button', { name: /端口展开 1 个子节点/ });
    await expect(expandPortBtn).toBeVisible();
    await expandPortBtn.click();
    await expect(optChildCard).toBeVisible();
  });

  test('空白画布直建核心议题、横向自左向右思维导图流向与空间键盘快捷键游走', async ({ page }) => {
    await page.goto('/write?date=2026-12-28');
    const pane = page.getByRole('region', { name: '实时思考图谱' });
    await expect(pane).toBeVisible();

    // 1) 空画布零节点时底栏与空置遥测行静默隐藏，直接双击全屏空白画布即可创建核心议题根节点（A1）
    await expect(pane.locator('.tg-footer')).toHaveCount(0);
    await expect(pane.locator('.tg-telemetry-row')).toHaveCount(0);
    await pane.locator('.tg-canvas-wrap').dblclick({ position: { x: 640, y: 320 } });
    const rootDialog = page.getByRole('dialog', { name: '手动添加知识节点' });
    await expect(rootDialog).toBeVisible();
    await rootDialog.getByLabel('知识节点内容').fill('思维导图横向空间流直觉改造');
    await rootDialog.getByRole('button', { name: '添加节点' }).click();
    await expect(rootDialog).toBeHidden();

    const rootCard = page.locator('.tg-card-shell[data-root="true"]').first();
    await expect(rootCard).toBeVisible({ timeout: 5000 });
    await expect(rootCard).toHaveAttribute('data-selected', 'true');
    await expect(pane.locator('.tg-footer')).toBeVisible();

    // 2) 切换为「横向」自左向右布局
    await pane.getByRole('button', { name: '横向', exact: true }).click();
    await expect(pane).toHaveAttribute('data-layout-mode', 'horizontal');

    // 3) 无需重新点击，刚建好的根议题卡已处于选中态，直接按 Tab 从右侧出流端口新建子节点，用 Shift+Enter 连加后在空输入框按 Enter 收起并恢复焦点（A6）
    await page.keyboard.press('Tab');
    const childDialog = page.getByRole('dialog', { name: '手动添加知识节点' });
    await expect(childDialog).toBeVisible();
    await childDialog.getByLabel('知识节点内容').fill('解析欠阻尼弹簧消除帧率抖动');
    await page.keyboard.press('Shift+Enter');
    await expect(childDialog).toBeVisible();
    await expect(childDialog.getByLabel('知识节点内容')).toHaveValue('');
    await childDialog.getByLabel('知识节点内容').fill('两段式节点引用缓存隔离重渲染');
    await page.keyboard.press('Shift+Enter');
    await expect(childDialog).toBeVisible();
    await expect(childDialog.getByLabel('知识节点内容')).toHaveValue('');
    await page.keyboard.press('Enter');
    await expect(childDialog).toBeHidden();

    const child1 = page.locator('.tg-card-shell', { hasText: '解析欠阻尼弹簧消除帧率抖动' });
    const child2 = page.locator('.tg-card-shell', { hasText: '两段式节点引用缓存隔离重渲染' });
    await expect(child1).toBeVisible({ timeout: 5000 });
    await expect(child2).toBeVisible({ timeout: 5000 });
    await expect(child2).toHaveAttribute('data-selected', 'true');

    // 横向思维导图：子节点 X 坐标严格位于父节点右侧
    await page.waitForTimeout(380);
    const rootPosX = Number(await rootCard.getAttribute('data-pos-x'));
    const child1PosX = Number(await child1.getAttribute('data-pos-x'));
    expect(child1PosX).toBeGreaterThan(rootPosX + 200);

    // 4) 方向键空间游走、折叠祖先节点自动将选中态上移归位（A5）与 Space / ArrowRight 出流展开连贯校验
    await child1.locator('.tg-card').click();
    await page.keyboard.press('ArrowDown');
    await expect(child2).toHaveAttribute('data-selected', 'true');
    // 当选中态位于子节点 child2 时，先适配安全视野再不点选父节点直接通过轮盘折叠父节点 rootCard：选中焦点自动上移归位至 rootCard，按 ArrowRight 即可重新展开
    await pane.locator('.tg-header').getByRole('button', { name: '适配全部卡片视野' }).click();
    await page.waitForTimeout(260);
    await rootCard.getByRole('button', { name: '呼出节点操作轮盘' }).click();
    await page.getByRole('menuitem', { name: /拍板权衡/ }).hover();
    await page.getByRole('menuitem', { name: /折叠子树/ }).click();
    await expect(child1).toHaveCount(0);
    await expect(rootCard).toHaveAttribute('data-selected', 'true');
    await page.keyboard.press('ArrowRight');
    await expect(child1).toBeVisible();
    await page.keyboard.press('ArrowLeft');
    await expect(rootCard).toHaveAttribute('data-selected', 'true');
    // 鼠标点选根节点后按 Space 可直接折叠子树，按 ArrowRight 沿出流方向自动展开
    await rootCard.locator('.tg-card-label').click();
    await page.keyboard.press('Space');
    await expect(child1).toHaveCount(0);
    await page.keyboard.press('ArrowRight');
    await expect(child1).toBeVisible();
    await page.keyboard.press('ArrowRight');
    await expect(
      page.locator('.tg-card-shell[data-selected="true"]'),
    ).toHaveCount(1);
  });

  test('轮盘发散后单击发散卡片在左侧聚焦舱编辑并采纳，双击正文卡手改后清空草稿不误删', async ({ page }) => {
    await page.goto('/write?date=2026-12-29');
    const editor = page.getByRole('textbox', { name: '日记正文' });
    await expect(editor).toBeVisible();

    let seeded = false;
    await page.route('**/api/thinking/stream', async (route) => {
      const payload = route.request().postDataJSON() as { seq: number };
      if (!seeded) {
        seeded = true;
        const sse = [
          `event: gate\ndata: ${JSON.stringify({ seq: payload.seq, should_update: true, thinking_move: 'framing', complexity: 2, label_mass: 0.9, need_rag: false, effort: 'low', gate_ms: 10, fallback: false })}\n\n`,
          `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_node', id: 'iss_edit_root', kind: 'issue', label: '原始议题标题', parent_id: null, origin: 'body', stage: 'committed', evidence: { start: 0, end: 11, quote: '原始议题：验证左侧编辑' } }, tok_per_sec: 140 })}\n\n`,
          `event: done\ndata: ${JSON.stringify({ seq: payload.seq, skipped: false, ops_count: 1, tok_per_sec: 140 })}\n\n`,
        ].join('');
        await route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
        return;
      }
      await route.continue();
    });

    await editor.fill('原始议题：验证左侧编辑联动体验。');
    const rootCard = page.locator('.tg-card-shell[data-node-id="iss_edit_root"]');
    await expect(rootCard).toBeVisible({ timeout: 8000 });
    await page.unroute('**/api/thinking/stream');

    await page.route('**/api/thinking/diverge', async (route) => {
      const payload = route.request().postDataJSON() as { seq: number; target_node_id: string };
      const sse = [
        `event: diverge_meta\ndata: ${JSON.stringify({ seq: payload.seq, target_node_id: payload.target_node_id, mode: 'broad_explore', tier_used: 'local', fallback: false, effort: 'low', ref_count: 0, chunk_hits: 0 })}\n\n`,
        `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_node', id: 'cand_edit_1', kind: 'fact', label: 'AI 初始发散内容', parent_id: payload.target_node_id, origin: 'ai_diverged', stage: 'candidate' }, tok_per_sec: 150 })}\n\n`,
        `event: done\ndata: ${JSON.stringify({ seq: payload.seq, skipped: false, ops_count: 1, tok_per_sec: 150 })}\n\n`,
      ].join('');
      await route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
    });

    // 1) 通过轮盘触发发散生成候选卡
    await rootCard.getByRole('button', { name: '呼出节点操作轮盘' }).click();
    await page.getByRole('menuitem', { name: /AI 发散/ }).click();
    const focusPanel = page.locator('.tg-focus-panel');
    await expect(focusPanel).toBeVisible();
    await focusPanel.getByRole('button', { name: '✦ 向外发散' }).click();
    await page.unroute('**/api/thinking/diverge');

    const candCard = page.locator('.tg-card-shell[data-node-id="cand_edit_1"]');
    await expect(candCard).toBeVisible({ timeout: 6000 });

    // 2) 单击发散候选卡文本区 -> 左侧聚焦舱切换到该卡并在上方展示内容供编辑
    await candCard.locator('.tg-card-label').click();
    const cardLabelInput = focusPanel.getByRole('textbox', { name: '当前卡片内容' });
    await expect(cardLabelInput).toHaveValue('AI 初始发散内容');
    await expect(focusPanel.locator('.tg-focus-candidate-tag')).toBeVisible();

    // 校验深色模式下卡片编辑框同样透明高对比
    const prevTheme = await page.evaluate(() => {
      const prev = document.documentElement.getAttribute('data-theme');
      document.documentElement.setAttribute('data-theme', 'dark');
      return prev;
    });
    const darkEditStyle = await cardLabelInput.evaluate((el) => {
      const st = window.getComputedStyle(el);
      return { bg: st.backgroundColor, color: st.color };
    });
    expect(darkEditStyle.bg).toBe('rgba(0, 0, 0, 0)');
    const editInkRgb = (darkEditStyle.color.match(/\d+/g) ?? []).slice(0, 3).map(Number);
    expect(Math.min(...editInkRgb)).toBeGreaterThanOrEqual(230);
    await page.evaluate((prev) => {
      if (prev) document.documentElement.setAttribute('data-theme', prev);
      else document.documentElement.removeAttribute('data-theme');
    }, prevTheme);

    // 校验节点聚焦态渐进式披露：顶栏隐藏自由写字数并收纳布局菜单、类型默认折叠、空追问隐藏「记为子节点」
    const podHeader = page.locator('.floating-pod-header');
    await expect(podHeader.locator('.floating-pod-count')).toHaveCount(0);
    const layoutTrigger = podHeader.getByRole('button', { name: '调整输入栏布局' });
    await expect(layoutTrigger).toBeVisible();
    await layoutTrigger.click();
    await expect(page.getByRole('menu', { name: '输入栏布局选项' })).toBeVisible();
    await expect(page.getByRole('menuitemradio', { name: '停靠左侧' })).toHaveAttribute('aria-checked', 'true');
    await page.keyboard.press('Escape');
    await expect(page.getByRole('menu', { name: '输入栏布局选项' })).toHaveCount(0);

    await expect(focusPanel.getByRole('radiogroup', { name: '卡片类型' })).toHaveCount(0);
    await expect(focusPanel.getByRole('button', { name: '✎ 记为子节点' })).toHaveCount(0);
    // 发散追问输入框默认收起；点击胶囊滑块任一方向展开，切换另一方向滑块平移且保持展开，再次点击当前方向或「收起」折叠
    await expect(focusPanel.locator('.tg-focus-textarea')).toHaveCount(0);
    const modeChips = focusPanel.locator('.tg-focus-mode-chip');
    await modeChips.nth(0).click();
    await expect(focusPanel.locator('.tg-focus-textarea')).toBeVisible();
    await focusPanel.locator('.tg-focus-textarea').fill('补充一条临时追问');
    await expect(focusPanel.getByRole('button', { name: '✎ 记为子节点' })).toBeVisible();
    await modeChips.nth(1).click();
    await expect(modeChips.nth(1)).toHaveAttribute('aria-pressed', 'true');
    await expect(focusPanel.locator('.tg-focus-textarea')).toBeVisible();
    await focusPanel.locator('.tg-focus-textarea').fill('');
    await expect(focusPanel.getByRole('button', { name: '✎ 记为子节点' })).toHaveCount(0);
    await modeChips.nth(1).click();
    await expect(focusPanel.locator('.tg-focus-textarea')).toHaveCount(0);
    await modeChips.nth(0).click();
    await expect(focusPanel.locator('.tg-focus-textarea')).toBeVisible();
    await focusPanel.getByRole('button', { name: '收起发散输入框' }).click();
    await expect(focusPanel.locator('.tg-focus-textarea')).toHaveCount(0);

    const deepSwitch = focusPanel.getByRole('switch', { name: /深度推演/ });
    await expect(deepSwitch).toHaveAttribute('aria-checked', 'false');
    await deepSwitch.click();
    await expect(deepSwitch).toHaveAttribute('aria-checked', 'true');
    await deepSwitch.click();
    await expect(deepSwitch).toHaveAttribute('aria-checked', 'false');

    // 验证「+ 文献」精简入口可正常唤起挂载参考文献弹窗
    await focusPanel.getByRole('button', { name: '+ 挂载参考文献' }).click();
    const attachDialog = page.getByRole('dialog', { name: '挂载参考文献' });
    await expect(attachDialog).toBeVisible();
    await attachDialog.getByRole('button', { name: '关闭弹窗' }).click();
    await expect(attachDialog).toBeHidden();

    // 3) 点开类型徽章切换为「方案」、确认自定义主题标签栏可见后收起类型弹层，改文案并添加备注 -> 点击「✓ 保存并采纳」一步转正
    await focusPanel.getByRole('button', { name: /切换卡片类型/ }).click();
    await focusPanel.getByRole('radio', { name: '方案' }).click();
    await expect(focusPanel.getByRole('textbox', { name: '自定义主题标签' })).toBeVisible();
    await focusPanel.getByRole('button', { name: /切换卡片类型/ }).click();
    await expect(focusPanel.getByRole('radiogroup', { name: '卡片类型' })).toHaveCount(0);
    await cardLabelInput.fill('润色后的发散方案');
    await focusPanel.getByRole('button', { name: '+ 备注' }).click();
    await focusPanel.getByRole('textbox', { name: '当前卡片备注' }).fill('来自左栏编辑验证');
    await focusPanel.getByRole('button', { name: '✓ 保存并采纳' }).click();

    await expect(candCard).toHaveAttribute('data-node-stage', 'committed', { timeout: 6000 });
    await expect(candCard).toHaveAttribute('data-node-kind', 'option');
    await expect(candCard).toContainText('润色后的发散方案');
    await expect(candCard).toContainText('来自左栏编辑验证');

    // 4) 验证切换返回自由写后，再次单击已确认发散卡：未修改时隐藏保存栏、更多菜单收纳插入草稿，修改后渐进浮现保存按钮并可清空备注
    await focusPanel.getByRole('button', { name: '返回自由写' }).click();
    await expect(editor).toBeVisible();
    await candCard.locator('.tg-card-label').click();
    await expect(focusPanel.getByRole('textbox', { name: '当前卡片内容' })).toHaveValue('润色后的发散方案');
    await expect(focusPanel.getByRole('textbox', { name: '当前卡片备注' })).toHaveValue('来自左栏编辑验证');
    await expect(focusPanel.getByRole('button', { name: '保存修改' })).toHaveCount(0);
    await focusPanel.getByRole('button', { name: '更多卡片操作' }).click();
    await expect(page.getByRole('menuitem', { name: /插入草稿/ })).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(page.getByRole('menu', { name: '更多卡片操作菜单' })).toHaveCount(0);
    await focusPanel.getByRole('textbox', { name: '当前卡片备注' }).fill('');
    await expect(focusPanel.getByRole('button', { name: '保存修改' })).toBeVisible();
    await focusPanel.getByRole('button', { name: '保存修改' }).click();
    await expect(candCard.locator('.tg-card-note')).toHaveCount(0);

    // 5) 返回自由写，双击正文卡手改标题并直接返回（触发自动保存 & origin 升级为 node_input）
    await focusPanel.getByRole('button', { name: '返回自由写' }).click();
    await expect(editor).toBeVisible();
    await rootCard.locator('.tg-card-label').dblclick();
    await expect(focusPanel.getByRole('textbox', { name: '当前卡片内容' })).toHaveValue('原始议题标题');
    await focusPanel.getByRole('textbox', { name: '当前卡片内容' }).fill('手改后的议题标题');
    await focusPanel.getByRole('button', { name: '返回自由写' }).click();

    await expect(rootCard).toHaveAttribute('data-node-origin', 'node_input');
    await expect(rootCard).toContainText('手改后的议题标题');

    // 6) 清空草稿正文，验证手改升级后的议题卡与发散卡均受不变量 #1 保护不被误删，且底栏提供一键归档清空提示
    await editor.fill('');
    await expect(rootCard).toBeVisible();
    await expect(candCard).toBeVisible();
    const residualBanner = page.locator('.tg-residual-banner');
    await expect(residualBanner).toBeVisible();
    await residualBanner.getByRole('button', { name: '归档并清空画布' }).click();
    await expect(rootCard).toHaveCount(0);
    await expect(candCard).toHaveCount(0);
  });

  test('Jupyter 思考格默认视图、手动运行模式、单格删格精确消卡与清空重置', async ({ page }) => {
    await page.goto('/write?date=2026-12-30');
    const toolbar = page.getByRole('toolbar', { name: '输入舱模式与同步控制' });
    await expect(toolbar).toBeVisible();
    await expect(toolbar.getByRole('button', { name: '▦ 思考格' })).toHaveAttribute('aria-pressed', 'true');
    await expect(toolbar.getByRole('button', { name: '⚡ 自动' })).toHaveAttribute('aria-pressed', 'true');

    // 1) 切为手动运行模式：输入不自动发起流式请求，需按 Shift+Enter 推进运行
    let streamHits = 0;
    await page.route('**/api/thinking/stream', async (route) => {
      streamHits += 1;
      await route.continue();
    });
    await toolbar.getByRole('button', { name: '▶ 手动' }).click();
    const cell1 = page.getByRole('textbox', { name: '日记正文' });
    await cell1.fill('核心议题：验证 Jupyter 思考格分块同步设计。');
    await page.waitForTimeout(750);
    expect(streamHits).toBe(0);
    await expect(page.locator('.tg-cell-row').first()).toHaveAttribute('data-cell-status', 'dirty');

    // Shift+Enter 运行第 1 格并自动创建第 2 格
    await cell1.press('Shift+Enter');
    await expect.poll(() => streamHits, { timeout: 6000 }).toBeGreaterThanOrEqual(1);
    const cell2 = page.getByRole('textbox', { name: '思考格 2' });
    await expect(cell2).toBeVisible();
    await expect(cell2).toBeFocused();
    await expect(page.locator('.tg-card-shell', { hasText: '思考格分块同步设计' })).toBeVisible({ timeout: 8000 });

    // 2) 在第 2 格输入新方案并按 Cmd/Ctrl+Enter 原地运行
    await cell2.fill('方案 A：单格删除零延迟移除该格卡片，不误伤其他格。');
    await cell2.press(process.platform === 'darwin' ? 'Meta+Enter' : 'Control+Enter');
    await expect(page.locator('.tg-card-shell', { hasText: '单格删除零延迟移除' })).toBeVisible({ timeout: 8000 });

    // 3) 删除第 2 格：第 2 格归属卡片 0ms 消失，第 1 格卡片完好保留
    await page.getByRole('button', { name: '删除思考格 2' }).click();
    await expect(page.locator('.tg-cell-row')).toHaveCount(1);
    await expect(page.locator('.tg-card-shell', { hasText: '单格删除零延迟移除' })).toHaveCount(0);
    await expect(page.locator('.tg-card-shell', { hasText: '思考格分块同步设计' })).toBeVisible();

    // 4) 显式点击「清空重置」：归档检查点并一键清净画布，且在时间轴保留可回退检查点
    await toolbar.getByRole('button', { name: '清空重置' }).click();
    await expect(cell1).toHaveValue('');
    await expect(page.locator('.tg-card-shell')).toHaveCount(0);
    await expect(page.locator('.tg-ckpt-dot').first()).toBeVisible();

    // 5) 切换回自动模式与全文视图，确认状态可正常互切
    await toolbar.getByRole('button', { name: '⚡ 自动' }).click();
    await toolbar.getByRole('button', { name: '≡ 全文' }).click();
    await expect(page.locator('.editor-spotlight-wrap .diary-input')).toBeVisible();
    await page.unroute('**/api/thinking/stream');
  });

  test('页面切换按钮统一呈现胶囊滑块，并在切换时平滑缓入缓出对齐目标项', async ({ page }) => {
    await page.setViewportSize({ width: 1400, height: 860 });
    await page.goto('/write?date=2026-12-30');

    const viewGroup = page.getByRole('group', { name: '输入视图模式' });
    const syncGroup = page.getByRole('group', { name: '思考图谱同步方式' });
    const layoutGroup = page.getByRole('group', { name: '图谱生长方向' });
    const dockGroup = page.getByRole('group', { name: '输入框停靠位置' });

    for (const group of [viewGroup, syncGroup, layoutGroup, dockGroup]) {
      await expect(group).toBeVisible();
      await expect(group).toHaveAttribute('data-slider-ready', 'true');
      const radius = await group.evaluate((el) => getComputedStyle(el).borderRadius);
      expect(radius).toBe('999px');
    }

    const assertThumbAligned = async (
      group: ReturnType<typeof page.getByRole>,
      thumbSelector: string,
      targetBtnName: string,
    ) => {
      const thumb = group.locator(thumbSelector);
      const btn = group.getByRole('button', { name: targetBtnName });
      await expect(thumb).toBeVisible();
      const [thumbBox, btnBox, thumbRadius] = await Promise.all([
        thumb.boundingBox(),
        btn.boundingBox(),
        thumb.evaluate((el) => getComputedStyle(el).borderRadius),
      ]);
      expect(thumbRadius).toBe('999px');
      expect(thumbBox).not.toBeNull();
      expect(btnBox).not.toBeNull();
      if (thumbBox && btnBox) {
        expect(Math.abs(thumbBox.x - btnBox.x)).toBeLessThanOrEqual(2);
        expect(Math.abs(thumbBox.y - btnBox.y)).toBeLessThanOrEqual(2);
        expect(Math.abs(thumbBox.width - btnBox.width)).toBeLessThanOrEqual(2);
        expect(Math.abs(thumbBox.height - btnBox.height)).toBeLessThanOrEqual(2);
      }
    };

    // 1) 思考格 ↔ 全文：验证胶囊滑块存在中段滑移过渡并在结束后精确对齐
    await assertThumbAligned(viewGroup, '.tg-cell-seg-thumb', '▦ 思考格');
    const beforeViewBox = await viewGroup.locator('.tg-cell-seg-thumb').boundingBox();
    const fullBtnBox = await viewGroup.getByRole('button', { name: '≡ 全文' }).boundingBox();
    await viewGroup.getByRole('button', { name: '≡ 全文' }).click();
    await page.waitForTimeout(100);
    const midViewBox = await viewGroup.locator('.tg-cell-seg-thumb').boundingBox();
    if (beforeViewBox && midViewBox && fullBtnBox) {
      expect(midViewBox.x).toBeGreaterThan(beforeViewBox.x + 1);
      expect(midViewBox.x).toBeLessThan(fullBtnBox.x - 1);
    }
    await page.waitForTimeout(320);
    await assertThumbAligned(viewGroup, '.tg-cell-seg-thumb', '≡ 全文');

    // 2) 自动 ↔ 手动
    await assertThumbAligned(syncGroup, '.tg-cell-seg-thumb', '⚡ 自动');
    await syncGroup.getByRole('button', { name: '▶ 手动' }).click();
    await page.waitForTimeout(360);
    await assertThumbAligned(syncGroup, '.tg-cell-seg-thumb', '▶ 手动');

    // 3) 纵向 ↔ 横向 ↔ 放射
    await layoutGroup.getByRole('button', { name: '放射' }).click();
    await page.waitForTimeout(360);
    await assertThumbAligned(layoutGroup, '.tg-layout-pill', '放射');
    await layoutGroup.getByRole('button', { name: '横向' }).click();
    await page.waitForTimeout(360);
    await assertThumbAligned(layoutGroup, '.tg-layout-pill', '横向');

    // 4) 居左 ↔ 居底（整舱跨画布切换时，滑块保持轨道局部平滑滑移并精准对齐）
    await dockGroup.getByRole('button', { name: '居底' }).click();
    await page.waitForTimeout(360);
    await assertThumbAligned(dockGroup, '.floating-pod-dock-pill', '居底');
    await dockGroup.getByRole('button', { name: '居左' }).click();
    await page.waitForTimeout(360);
    await assertThumbAligned(dockGroup, '.floating-pod-dock-pill', '居左');

    // 5) 减弱动效模式下立即贴合目标项，无延迟
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await viewGroup.getByRole('button', { name: '▦ 思考格' }).click();
    await page.waitForTimeout(60);
    await assertThumbAligned(viewGroup, '.tg-cell-seg-thumb', '▦ 思考格');
    await page.emulateMedia({ reducedMotion: 'no-preference' });
  });

  test('上方工具条「整理」按钮与快捷键一键解除全部锚定、重排归位并适配安全视野', async ({ page }) => {
    await page.goto('/write?date=2026-12-31');
    const editor = page.getByRole('textbox', { name: '日记正文' });
    await expect(editor).toBeVisible();

    await editor.fill(
      '核心议题：验证顶栏一键整理排列顺序能力。\n方案 A：拖拽打乱多张卡片位置后点击顶栏整理恢复自动排版。\n方案 B：支持快捷键触发整理。',
    );
    const pane = page.getByRole('region', { name: '实时思考图谱' });
    const issueCard = pane.locator('.tg-card-shell[data-node-kind="issue"]').first();
    const optionCard = pane.locator('.tg-card-shell[data-node-kind="option"]').first();
    await expect(issueCard).toBeVisible({ timeout: 8000 });
    await expect(optionCard).toBeVisible({ timeout: 8000 });
    await page.waitForTimeout(600);

    const arrangeBtn = pane.getByRole('button', { name: '自动整理卡片排列顺序' });
    await expect(arrangeBtn).toBeVisible();
    await expect(arrangeBtn).not.toHaveClass(/is-configured/);
    await expect(arrangeBtn.locator('.tg-profile-count')).toHaveCount(0);

    const issueBeforeX = Number(await issueCard.getAttribute('data-pos-x'));
    const issueBeforeY = Number(await issueCard.getAttribute('data-pos-y'));

    // 1) 手动拖拽两张卡片打乱排列（从卡片正文标签区起拖，避开头部 .nodrag 操作按钮）
    const dragCardBy = async (card: typeof issueCard, dx: number, dy: number) => {
      const labelEl = card.locator('.tg-card-label');
      const box = (await labelEl.boundingBox()) ?? (await card.boundingBox());
      expect(box).not.toBeNull();
      const startX = box!.x + Math.min(48, box!.width / 2);
      const startY = box!.y + box!.height / 2;
      await page.mouse.move(startX, startY);
      await page.mouse.down();
      await page.mouse.move(startX + dx, startY + dy, { steps: 8 });
      await page.mouse.up();
    };

    await dragCardBy(issueCard, 96, 64);
    await dragCardBy(optionCard, -84, 72);

    await expect(issueCard).toHaveAttribute('data-pinned', 'true');
    await expect(optionCard).toHaveAttribute('data-pinned', 'true');
    await expect(pane.locator('.tg-footer-stats')).toContainText('已锚定 2 张');
    await expect(arrangeBtn).toHaveClass(/is-configured/);
    await expect(arrangeBtn.locator('.tg-profile-count')).toHaveText('2');

    // 2) 点击顶栏「整理」按钮：清空全部锚定、角标清零、卡片弹性归位至自动森林坐标
    await arrangeBtn.click();
    await expect(issueCard).toHaveAttribute('data-pinned', 'false');
    await expect(optionCard).toHaveAttribute('data-pinned', 'false');
    await expect(pane.locator('.tg-footer-stats')).not.toContainText('已锚定');
    await expect(arrangeBtn).not.toHaveClass(/is-configured/);
    await expect(arrangeBtn.locator('.tg-profile-count')).toHaveCount(0);

    await expect
      .poll(
        async () =>
          Math.hypot(
            Number(await issueCard.getAttribute('data-pos-x')) - issueBeforeX,
            Number(await issueCard.getAttribute('data-pos-y')) - issueBeforeY,
          ),
        { timeout: 3000 },
      )
      .toBeLessThan(2);

    // 校验卡片归位后位于右侧未遮挡视口内（不被左侧悬浮写作舱遮挡）
    const podBox = await page.locator('.floating-editor-pod').boundingBox();
    const settledIssueBox = await issueCard.boundingBox();
    expect(settledIssueBox).not.toBeNull();
    if (podBox) {
      expect(settledIssueBox!.x).toBeGreaterThanOrEqual(podBox.x + podBox.width - 16);
    }

    // 3) 再次拖拽单张卡片并使用快捷键 ⌘/Ctrl+Shift+L 一键整理
    await dragCardBy(optionCard, 88, 56);
    await expect(optionCard).toHaveAttribute('data-pinned', 'true');
    await expect(arrangeBtn.locator('.tg-profile-count')).toHaveText('1');

    // 确保焦点在画布卡片上后触发快捷键 ⌘/Ctrl+Shift+L
    await optionCard.click();
    await page.keyboard.press(process.platform === 'darwin' ? 'Meta+Shift+L' : 'Control+Shift+L');
    await expect(optionCard).toHaveAttribute('data-pinned', 'false');
    await expect(arrangeBtn.locator('.tg-profile-count')).toHaveCount(0);
  });

  test('新建思考画板在模型输出第一版图谱时自动命名，后续更新与手改标题不被覆盖', async ({ page }) => {
    const createdRes = await page.request.post('/api/thinking/boards', { data: {} });
    expect(createdRes.status()).toBe(201);
    const createdBoard = (await createdRes.json()) as { board_id: string; title: string };
    expect(createdBoard.title).toBe('未命名思考画板');

    await page.goto(`/write?board=${encodeURIComponent(createdBoard.board_id)}`);
    const titleInput = page.getByRole('textbox', { name: '思考画板标题' });
    const editor = page.getByRole('textbox', { name: '思考画板正文' });
    await expect(titleInput).toHaveValue('未命名思考画板');
    await expect(editor).toBeVisible();

    // 1) 输入首段思考触发模型输出第一版 → 画板标题自动从「未命名思考画板」更新为模型第一版主题并落库
    await editor.fill('核心议题：构建本地优先双模型思考图谱引擎。\n方案 A：使用 0.6B 门控搭配 35B 主推理。');
    const firstIssueCard = page.locator('.tg-card-shell[data-node-kind="issue"]').first();
    await expect(firstIssueCard).toBeVisible({ timeout: 8000 });

    await expect
      .poll(async () => (await titleInput.inputValue()).trim(), { timeout: 8000 })
      .not.toBe('未命名思考画板');
    const autoGeneratedTitle = (await titleInput.inputValue()).trim();
    expect(autoGeneratedTitle).toContain('本地优先双模型思考图谱引擎');

    // 验证后端持久化的标题未被自动保存正文覆盖回默认名
    await page.waitForTimeout(900);
    const persistedRes = await page.request.get(`/api/thinking/boards/${encodeURIComponent(createdBoard.board_id)}`);
    expect(persistedRes.status()).toBe(200);
    const persisted = (await persistedRes.json()) as { title: string };
    expect(persisted.title).toBe(autoGeneratedTitle);

    // 2) 追加无关新话题触发第二版流式输出 → 仍保持第一版定名不变
    await editor.fill(
      '核心议题：构建本地优先双模型思考图谱引擎。\n方案 A：使用 0.6B 门控搭配 35B 主推理。\n\n另外计划周末整理摄影器材清单。',
    );
    await expect(page.locator('.tg-card-shell', { hasText: '摄影器材清单' })).toBeVisible({ timeout: 8000 });
    await expect(titleInput).toHaveValue(autoGeneratedTitle);

    // 3) 手动改名后刷新仍保留自定义标题
    await titleInput.fill('自定义思考画板标题');
    await titleInput.blur();
    await expect
      .poll(async () => {
        const res = await page.request.get(`/api/thinking/boards/${encodeURIComponent(createdBoard.board_id)}`);
        const data = (await res.json()) as { title: string };
        return data.title;
      }, { timeout: 6000 })
      .toBe('自定义思考画板标题');
  });

  test('AI 全局导读：右上角实时流式讲解、逐站推进运镜且零修改原图谱', async ({ page }) => {
    await page.goto('/write?date=2026-12-21');
    const editor = page.getByRole('textbox', { name: '日记正文' });
    await expect(editor).toBeVisible();

    await editor.fill(
      '核心议题：如何高效浏览百卡大型思考图谱？\n方案 A：仅靠手动缩放拖拽。\n方案 B：引入 AI 全局导读自动运镜。\n优势是能先俯瞰全局再逐个重点推进。\n风险是镜头切换太快容易晃眼。\n我的判断是：按阅读节奏缓冲推进并支持拖动暂停。',
    );
    const solidCards = page.locator('.tg-card-shell[data-node-kind]:not([data-node-kind="ghost_question"])');
    await expect(solidCards.first()).toBeVisible({ timeout: 8000 });
    await expect.poll(async () => solidCards.count(), { timeout: 8000 }).toBeGreaterThanOrEqual(5);

    const cardCountBefore = await solidCards.count();
    const bodyBefore = await editor.inputValue();

    // 从顶栏「视图与实验」菜单启动 AI 导读
    const pane = page.getByRole('region', { name: '实时思考图谱' });
    await pane.getByRole('button', { name: '打开视图与实验菜单' }).click();
    const tourBtn = page.getByRole('button', { name: '启动 AI 全局导读' });
    await expect(tourBtn).toBeVisible();
    await tourBtn.click();

    const tourHud = page.getByRole('region', { name: 'AI 全局导读讲解' });
    await expect(tourHud).toBeVisible({ timeout: 6000 });
    await expect(tourHud).toContainText('全局俯瞰', { timeout: 6000 });
    await expect(tourHud.locator('.tg-tour-narration')).toContainText('实线卡片', { timeout: 8000 });

    // 暂停自动推进并手动切换下一站，验证镜头焦点高亮出现
    await tourHud.getByRole('button', { name: '暂停自动推进' }).click();
    await expect(tourHud).toHaveAttribute('data-tour-status', 'paused');

    const dots = tourHud.locator('.tg-tour-step-dot');
    await expect.poll(async () => dots.count(), { timeout: 8000 }).toBeGreaterThanOrEqual(2);
    await tourHud.getByRole('button', { name: '下一站' }).click();
    await expect(tourHud).toContainText('重点推进', { timeout: 6000 });
    await expect(page.locator('.tg-card-shell[data-tour-focus="true"]').first()).toBeVisible({ timeout: 6000 });

    // 同时打开右侧「卡片提问」面板，等待进场动画稳定后断言：
    // 1) 导读舱严格位于 .tg-top-chrome（顶栏 + 检查点时间轴）下方 >= 8px，绝不压住检查点栏
    // 2) 导读舱与提问舱同列对齐、上下严格分离零重叠
    await tourHud.getByRole('button', { name: '对当前重点卡片提问' }).click();
    const qaPanel = page.getByRole('region', { name: '卡片提问对话' });
    await expect(qaPanel).toBeVisible({ timeout: 4000 });
    const topChrome = page.locator('.tg-top-chrome');
    await expect
      .poll(
        async () => {
          const [chromeBox, tourBox, qaBox] = await Promise.all([
            topChrome.boundingBox(),
            tourHud.boundingBox(),
            qaPanel.boundingBox(),
          ]);
          if (!chromeBox || !tourBox || !qaBox) {
            return { chromeGapOk: false, gapOk: false, alignedOk: false, widthOk: false };
          }
          return {
            chromeGapOk: chromeBox.y + chromeBox.height + 8 <= tourBox.y,
            gapOk: tourBox.y + tourBox.height + 6 <= qaBox.y,
            alignedOk: Math.abs(tourBox.x - qaBox.x) <= 2,
            widthOk: Math.abs(tourBox.width - qaBox.width) <= 2,
          };
        },
        { timeout: 4000 },
      )
      .toEqual({ chromeGapOk: true, gapOk: true, alignedOk: true, widthOk: true });
    await qaPanel.getByRole('button', { name: '关闭卡片提问' }).click();
    await expect(qaPanel).toBeHidden();

    // 关闭导读后，原图谱卡片数量与正文保持 100% 不变
    await tourHud.getByRole('button', { name: '结束 AI 导读' }).click();
    await expect(tourHud).toBeHidden();
    await expect(solidCards).toHaveCount(cardCountBefore);
    await expect(editor).toHaveValue(bodyBefore);
  });

  test('选卡提问：基于选中卡片总结全文并作答，且卡片内容零修改', async ({ page }) => {
    await page.goto('/write?date=2026-12-22');
    const editor = page.getByRole('textbox', { name: '日记正文' });
    await expect(editor).toBeVisible();

    await editor.fill(
      '核心议题：本地知识库如何兼顾隐私与回答质量？\n方案 A：完全离线运行本地小模型。\n方案 B：按需显式调用云端大模型。\n优势是私密正文绝不默认外发。',
    );
    const optionCard = page.locator('.tg-card-shell[data-node-kind="option"]').first();
    await expect(optionCard).toBeVisible({ timeout: 8000 });
    const cardTextBefore = (await optionCard.locator('.tg-card-label').textContent())?.trim() ?? '';
    const bodyBefore = await editor.inputValue();

    // 选中卡片后不再弹出冗余悬浮工具栏，改为从操作轮盘「AI 发散 → 卡片提问」打开纯对话舱
    await optionCard.locator('.tg-card').click();
    await expect(page.locator('.tg-node-toolbar')).toHaveCount(0);
    await optionCard.getByRole('button', { name: '呼出节点操作轮盘' }).click();
    const divergeSlice = page.locator('.tg-wheel-root.is-open [data-wheel-action="diverge"]');
    await expect(divergeSlice).toBeVisible({ timeout: 4000 });
    await divergeSlice.hover();
    const askSubBtn = page.locator('.tg-wheel-root.is-open [data-wheel-sub-action="diverge_ask"]');
    await expect(askSubBtn).toBeVisible({ timeout: 4000 });
    await askSubBtn.click();

    const qaPanel = page.getByRole('region', { name: '卡片提问对话' });
    await expect(qaPanel).toBeVisible({ timeout: 4000 });
    await expect(qaPanel).toContainText('纯对话 · 不改卡');
    await expect(qaPanel.locator('.tg-qa-anchor-label')).toContainText(cardTextBefore);

    // 点击一键总结提问胶囊，验证流式回答包含全文脉络定位
    await qaPanel.getByRole('button', { name: '结合全文总结这张卡片的脉络与核心作用' }).click();
    await expect(qaPanel.locator('.tg-qa-msg--assistant').first()).toContainText('全文脉络定位', {
      timeout: 8000,
    });

    // 关闭对话舱后，原卡片标题与正文草稿保持逐字不变
    await qaPanel.getByRole('button', { name: '关闭卡片提问' }).click();
    await expect(qaPanel).toBeHidden();
    await expect(optionCard.locator('.tg-card-label')).toHaveText(cardTextBefore);
    await expect(editor).toHaveValue(bodyBefore);
  });

  test('光点漫游：方向键驱动光点移动，触碰连线自动穿梭并拉动视角聚焦目标卡片，Esc 退出后恢复常规跳卡', async ({
    page,
  }) => {
    await page.goto('/write?date=2026-12-23');
    const editor = page.getByRole('textbox', { name: '日记正文' });
    await expect(editor).toBeVisible();

    await page.route('**/api/thinking/stream', async (route) => {
      const payload = route.request().postDataJSON() as { seq: number };
      const sse = [
        `event: gate\ndata: ${JSON.stringify({ seq: payload.seq, should_update: true, thinking_move: 'framing', complexity: 2, label_mass: 0.9, need_rag: false, effort: 'low', gate_ms: 9, fallback: false })}\n\n`,
        `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_node', id: 'roam_root', kind: 'issue', label: '漫游起点核心议题', parent_id: null, origin: 'body', stage: 'committed', evidence: { start: 0, end: 8, quote: '漫游起点核心议题' } }, tok_per_sec: 150 })}\n\n`,
        `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_node', id: 'roam_child', kind: 'option', label: '远端滑索目标卡片', parent_id: 'roam_root', origin: 'body', stage: 'committed', evidence: { start: 9, end: 17, quote: '远端滑索目标卡片' } }, tok_per_sec: 150 })}\n\n`,
        `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_node', id: 'roam_child_b', kind: 'con', label: '并列风险分支卡片', parent_id: 'roam_root', origin: 'body', stage: 'committed', evidence: { start: 18, end: 26, quote: '并列风险分支卡片' } }, tok_per_sec: 150 })}\n\n`,
        `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_edge', id: 'e_roam_1', from: 'roam_root', to: 'roam_child', relation: '展开方案' }, tok_per_sec: 150 })}\n\n`,
        `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_edge', id: 'e_roam_2', from: 'roam_root', to: 'roam_child_b', relation: '风险提示' }, tok_per_sec: 150 })}\n\n`,
        `event: done\ndata: ${JSON.stringify({ seq: payload.seq, skipped: false, ops_count: 5, tok_per_sec: 150 })}\n\n`,
      ].join('');
      await route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
    });

    await editor.fill('漫游起点核心议题\n远端滑索目标卡片\n并列风险分支卡片');

    const pane = page.getByRole('region', { name: '实时思考图谱' });
    const rootCard = page.locator('.tg-card-shell[data-node-id="roam_root"]');
    const childCard = page.locator('.tg-card-shell[data-node-id="roam_child"]');
    await expect(rootCard).toBeVisible({ timeout: 8000 });
    await expect(childCard).toBeVisible({ timeout: 8000 });
    await page.waitForTimeout(450);

    // 选中起点根卡片并从顶栏「视图与实验」菜单开启「光点漫游」
    await rootCard.locator('.tg-card').click();
    await expect(rootCard).toHaveAttribute('data-selected', 'true');

    await pane.getByRole('button', { name: '打开视图与实验菜单' }).click();
    const roamBtn = pane.getByRole('button', { name: '切换光点漫游模式' });
    await roamBtn.click();
    await expect(pane).toHaveAttribute('data-dot-roam', 'true');

    const roamDot = page.getByTestId('tg-roam-dot');
    await expect(roamDot).toBeVisible();
    await expect(roamDot).toHaveAttribute('data-last-node-id', 'roam_root');

    // 层叠校验：光点漫游所在的 ViewportPortal 必须严格盖在选中卡片（React Flow elevateNodesOnSelect z-index: 1000）之上，
    // 且由 .react-flow__viewport 自身层叠上下文封闭，绝不越出画布遮挡顶部/底栏 HUD
    const rootStacking = await pane.evaluate((paneEl) => {
      const portal = paneEl.querySelector('.react-flow__viewport-portal');
      const selectedNode = paneEl.querySelector('.react-flow__node.selected');
      const viewport = paneEl.querySelector('.react-flow__viewport');
      return {
        portalZ: portal ? Number.parseInt(getComputedStyle(portal).zIndex, 10) : NaN,
        selectedNodeZ: selectedNode ? Number.parseInt(getComputedStyle(selectedNode).zIndex, 10) : NaN,
        viewportZ: viewport ? Number.parseInt(getComputedStyle(viewport).zIndex, 10) : NaN,
      };
    });
    expect(rootStacking.portalZ).toBeGreaterThan(rootStacking.selectedNodeZ);
    expect(rootStacking.viewportZ).toBe(2);

    // 0) 最小端口间距校验：同一根卡底边两条出边端口在画布世界坐标上宽裕拉开（>= 60px），绝不重叠
    const visiblePortXs = await pane.locator('.tg-dot-roam-port-marker').evaluateAll((els) =>
      els
        .filter((el) => Number.parseFloat((el as SVGElement).style.opacity || '0') > 0.1)
        .map((el) => Number.parseFloat(el.getAttribute('cx') ?? 'NaN'))
        .filter((v) => Number.isFinite(v))
        .sort((a, b) => a - b),
    );
    expect(visiblePortXs.length).toBe(2);
    expect(visiblePortXs[1]! - visiblePortXs[0]!).toBeGreaterThanOrEqual(60);

    // 1) 步长校验：单次轻按向右方向键仅在卡片内微移一小步（< 22px）
    const startX = Number(await roamDot.getAttribute('data-x'));
    await page.keyboard.down('ArrowRight');
    await page.waitForTimeout(75);
    await page.keyboard.up('ArrowRight');
    await page.waitForTimeout(120);
    const afterTapX = Number(await roamDot.getAttribute('data-x'));
    expect(afterTapX - startX).toBeGreaterThanOrEqual(2);
    expect(afterTapX - startX).toBeLessThanOrEqual(22);

    // 2) 严格卡内约束校验：持续按住无连线的左侧方向键，光点始终停在卡片内壁绝不飞出
    const rootPosX = Number(await rootCard.getAttribute('data-pos-x'));
    const rootPosY = Number(await rootCard.getAttribute('data-pos-y'));
    await page.keyboard.down('ArrowLeft');
    await page.waitForTimeout(1400);
    await page.keyboard.up('ArrowLeft');
    const clampedX = Number(await roamDot.getAttribute('data-x'));
    const clampedY = Number(await roamDot.getAttribute('data-y'));
    expect(clampedX).toBeGreaterThanOrEqual(rootPosX + 7);
    expect(clampedX).toBeLessThanOrEqual(rootPosX + 242);
    expect(clampedY).toBeGreaterThanOrEqual(rootPosY + 7);
    await expect(roamDot).toHaveAttribute('data-active-card-id', 'roam_root');

    // 3) 从左内壁按住 ArrowRight + ArrowDown 沿底内壁滑入底边左侧连线端口，自动滑索穿梭并拉动视角至子卡片
    const viewportEl = pane.locator('.react-flow__viewport');
    const transformBefore = await viewportEl.evaluate((el) => el.style.transform);

    await page.keyboard.down('ArrowRight');
    await page.keyboard.down('ArrowDown');
    await expect
      .poll(async () => roamDot.getAttribute('data-last-node-id'), { timeout: 5000 })
      .toBe('roam_child');
    await page.keyboard.up('ArrowRight');
    await page.keyboard.up('ArrowDown');

    // 抵达后：目标语义卡片自动高亮选中、光点约束于子卡内且依然绘制在选中子卡之上，且画布镜头已随滑索快速拉动至新位置
    await expect(childCard).toHaveAttribute('data-selected', 'true');
    await expect(roamDot).toHaveAttribute('data-active-card-id', 'roam_child');
    const childStacking = await pane.evaluate((paneEl) => {
      const portal = paneEl.querySelector('.react-flow__viewport-portal');
      const selectedNode = paneEl.querySelector('.react-flow__node.selected');
      return {
        portalZ: portal ? Number.parseInt(getComputedStyle(portal).zIndex, 10) : NaN,
        selectedNodeZ: selectedNode ? Number.parseInt(getComputedStyle(selectedNode).zIndex, 10) : NaN,
      };
    });
    expect(childStacking.portalZ).toBeGreaterThan(childStacking.selectedNodeZ);
    await expect
      .poll(async () => viewportEl.evaluate((el) => el.style.transform), { timeout: 3000 })
      .not.toBe(transformBefore);

    // 4) 沉浸静读水波沉入与方向键水波浮出：在子卡片上静止停留超时后，光点如水波般沉入卡片并完全隐去
    await expect
      .poll(async () => roamDot.getAttribute('data-presence'), { timeout: 4500 })
      .toBe('submerged');
    await expect(roamDot).toHaveCSS('opacity', '0');
    await expect(pane.locator('.tg-dot-roam-ports')).toHaveCSS('opacity', '0');

    // 下次按下方向键时，触发同心水波涟漪浮出并恢复完全可见与微移响应
    const submergedX = Number(await roamDot.getAttribute('data-x'));
    await page.keyboard.press('ArrowRight');
    await expect
      .poll(
        async () => {
          const presence = await roamDot.getAttribute('data-presence');
          return presence === 'emerging' || presence === 'awake';
        },
        { timeout: 1500 },
      )
      .toBe(true);
    await expect
      .poll(async () => roamDot.getAttribute('data-presence'), { timeout: 2000 })
      .toBe('awake');
    await expect(roamDot).toHaveCSS('opacity', '1');
    expect(Number(await roamDot.getAttribute('data-x'))).toBeGreaterThanOrEqual(submergedX);

    // 按 Esc 退出光点漫游后，光点卸载且常规方向键跳卡恢复正常
    await page.keyboard.press('Escape');
    await expect(pane).toHaveAttribute('data-dot-roam', 'false');
    await expect(roamDot).toHaveCount(0);
    await page.keyboard.press('ArrowUp');
    await expect(rootCard).toHaveAttribute('data-selected', 'true');
  });

  test('右下角缩放倍数控制条：步进放大缩小、快捷预设与滑块实时联动且不与底栏重叠', async ({
    page,
  }) => {
    await page.goto('/write?date=2026-12-01');
    const pane = page.getByRole('region', { name: '实时思考图谱' });
    await expect(pane).toBeVisible();

    // 1) 空画布时缩放条与底栏一并静默隐藏
    await expect(pane.getByTestId('tg-zoom-control')).toHaveCount(0);

    // 创建一个根节点使画布激活
    await pane.locator('.tg-canvas-wrap').dblclick({ position: { x: 640, y: 320 } });
    const rootDialog = page.getByRole('dialog', { name: '手动添加知识节点' });
    await expect(rootDialog).toBeVisible();
    await rootDialog.getByLabel('知识节点内容').fill('右下角缩放组件实测根节点');
    await rootDialog.getByRole('button', { name: '添加节点' }).click();
    await expect(rootDialog).toBeHidden();

    const zoomBar = pane.getByTestId('tg-zoom-control');
    const footer = pane.locator('.tg-footer');
    await expect(zoomBar).toBeVisible({ timeout: 5000 });
    await expect(footer).toBeVisible();

    // 2) 校验位置在右下角且与左侧统计胶囊零重叠
    const paneBox = await pane.boundingBox();
    const zoomBox = await zoomBar.boundingBox();
    const footerBox = await footer.boundingBox();
    expect(paneBox).not.toBeNull();
    expect(zoomBox).not.toBeNull();
    expect(footerBox).not.toBeNull();
    expect(paneBox!.x + paneBox!.width - (zoomBox!.x + zoomBox!.width)).toBeLessThanOrEqual(24);
    expect(paneBox!.y + paneBox!.height - (zoomBox!.y + zoomBox!.height)).toBeLessThanOrEqual(24);
    expect(footerBox!.x + footerBox!.width).toBeLessThanOrEqual(zoomBox!.x + 1);

    const readoutBtn = zoomBar.locator('.tg-zoom-readout');
    const zoomInBtn = zoomBar.getByRole('button', { name: '放大画布' });
    const zoomOutBtn = zoomBar.getByRole('button', { name: '缩小画布' });

    const parsePercent = async () =>
      Number.parseInt(((await readoutBtn.textContent()) ?? '0').replace('%', ''), 10);

    // 3) 展开预设菜单点击 100% 重置，再分别测试放大、缩小与快速双击不误触新建弹窗
    await readoutBtn.click();
    const popover = zoomBar.getByRole('dialog', { name: '选择缩放倍数' });
    await expect(popover).toBeVisible();
    await popover.getByRole('button', { name: '100%', exact: true }).click();
    await expect(popover).toBeHidden();
    await expect.poll(parsePercent, { timeout: 3000 }).toBe(100);

    await zoomInBtn.click();
    await expect.poll(parsePercent, { timeout: 3000 }).toBe(110);
    await zoomOutBtn.click();
    await expect.poll(parsePercent, { timeout: 3000 }).toBe(100);

    // 连续快速双击缩放按钮不应冒泡触发画布双击新建节点对话框
    await zoomInBtn.dblclick();
    await expect(page.getByRole('dialog', { name: '手动添加知识节点' })).toHaveCount(0);

    // 4) 预设选择 150% + 滑块即时拖动到 75% + Esc 仅关闭缩放弹层
    await readoutBtn.click();
    await expect(popover).toBeVisible();
    await popover.getByRole('button', { name: '150%', exact: true }).click();
    await expect.poll(parsePercent, { timeout: 3000 }).toBe(150);

    await readoutBtn.click();
    await expect(popover).toBeVisible();
    const slider = popover.getByRole('slider', { name: '拖动调节缩放倍数' });
    await slider.fill('75');
    await expect.poll(parsePercent, { timeout: 3000 }).toBe(75);
    await page.keyboard.press('Escape');
    await expect(popover).toBeHidden();

    // 5) 点击适配按钮可正常执行且缩放值落回可读范围
    await zoomBar.getByRole('button', { name: '适配全部卡片视野' }).click();
    await expect.poll(parsePercent, { timeout: 3000 }).toBeGreaterThanOrEqual(50);
  });

  test('出屏父卡连线传送门：自动沿入边显现、悬停展开祖先链与摘要、按住偷看回弹、点击直跳祖先', async ({
    page,
  }) => {
    await page.goto('/write?date=2026-12-30');
    const editor = page.getByRole('textbox', { name: '日记正文' });
    await expect(editor).toBeVisible();

    await page.route('**/api/thinking/stream', async (route) => {
      const payload = route.request().postDataJSON() as { seq: number };
      const sse = [
        `event: gate\ndata: ${JSON.stringify({ seq: payload.seq, should_update: true, thinking_move: 'weighing', complexity: 3, label_mass: 0.95, need_rag: false, effort: 'low', gate_ms: 8, fallback: false })}\n\n`,
        `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_node', id: 'portal_root', kind: 'issue', label: '是否采用本地双模型推演架构', parent_id: null, origin: 'body', stage: 'committed', evidence: { start: 0, end: 13, quote: '是否采用本地双模型推演架构' } }, tok_per_sec: 160 })}\n\n`,
        `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_node', id: 'portal_mid', kind: 'option', label: '0.6B 门控搭配 35B 主推演', parent_id: 'portal_root', origin: 'body', stage: 'committed', evidence: { start: 14, end: 29, quote: '0.6B 门控搭配 35B 主推演' } }, tok_per_sec: 160 })}\n\n`,
        `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_node', id: 'portal_parent', kind: 'pro', label: '命中前缀缓存显著降低首字延迟', note: '已实测连续追问复用率超过 85%，首字节稳定低于 120ms', parent_id: 'portal_mid', origin: 'body', stage: 'committed', evidence: { start: 30, end: 44, quote: '命中前缀缓存显著降低首字延迟' } }, tok_per_sec: 160 })}\n\n`,
        `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_node', id: 'portal_leaf', kind: 'fact', label: '需严格保持检查点前缀字节不变', parent_id: 'portal_parent', origin: 'body', stage: 'committed', evidence: { start: 45, end: 59, quote: '需严格保持检查点前缀字节不变' } }, tok_per_sec: 160 })}\n\n`,
        `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_edge', id: 'e_p_1', from: 'portal_root', to: 'portal_mid', relation: '备选方案' }, tok_per_sec: 160 })}\n\n`,
        `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_edge', id: 'e_p_2', from: 'portal_mid', to: 'portal_parent', relation: '支持论据' }, tok_per_sec: 160 })}\n\n`,
        `event: graph_op\ndata: ${JSON.stringify({ seq: payload.seq, op: { op: 'upsert_edge', id: 'e_p_3', from: 'portal_parent', to: 'portal_leaf', relation: '前提约束' }, tok_per_sec: 160 })}\n\n`,
        `event: done\ndata: ${JSON.stringify({ seq: payload.seq, skipped: false, ops_count: 7, tok_per_sec: 160 })}\n\n`,
      ].join('');
      await route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
    });

    await editor.fill(
      '是否采用本地双模型推演架构\n0.6B 门控搭配 35B 主推演\n命中前缀缓存显著降低首字延迟\n需严格保持检查点前缀字节不变',
    );

    const pane = page.getByRole('region', { name: '实时思考图谱' });
    const rootCard = page.locator('.tg-card-shell[data-node-id="portal_root"]');
    const parentCard = page.locator('.tg-card-shell[data-node-id="portal_parent"]');
    const leafCard = page.locator('.tg-card-shell[data-node-id="portal_leaf"]');
    await expect(leafCard).toBeVisible({ timeout: 8000 });
    await page.waitForTimeout(450);

    // 1) 适配全图使父子卡同时可见时，选中叶子节点不应出现多余传送门
    await pane.getByRole('button', { name: '适配全部卡片视野' }).first().click();
    await page.waitForTimeout(450);
    await leafCard.locator('.tg-card').click();
    await expect(leafCard).toHaveAttribute('data-selected', 'true');
    await expect(pane.getByTestId('tg-edge-portal-pill')).toHaveCount(0);

    // 2) 切到 200% 高倍放大，并在空白画布区向上平移使父卡完全移出安全视口顶边、同时叶子卡清晰留在视野内
    const zoomBar = pane.getByTestId('tg-zoom-control');
    await zoomBar.locator('.tg-zoom-readout').click();
    await zoomBar.getByRole('button', { name: '200%', exact: true }).click();
    await page.waitForTimeout(260);

    const parentBox0 = await parentCard.boundingBox();
    const leafBox0 = await leafCard.boundingBox();
    expect(parentBox0).not.toBeNull();
    expect(leafBox0).not.toBeNull();
    // 目标：把父卡底边推到顶栏之上（y <= 40），同时叶子卡落在视口中上部（约 y = 180..360）
    const neededShiftUp = Math.max(0, Math.round(parentBox0!.y + parentBox0!.height - 20));
    const minCardLeft = Math.min(parentBox0!.x, leafBox0!.x);
    const maxCardRight = Math.max(
      parentBox0!.x + parentBox0!.width,
      leafBox0!.x + leafBox0!.width,
    );
    const dragX =
      minCardLeft > 500
        ? Math.round((440 + minCardLeft) / 2)
        : Math.min(1260, Math.round(maxCardRight + 36));
    let remaining = neededShiftUp;
    while (remaining > 0) {
      const step = Math.min(360, remaining);
      await page.mouse.move(dragX, 620);
      await page.mouse.down();
      await page.mouse.move(dragX, 620 - step, { steps: 8 });
      await page.mouse.up();
      remaining -= step;
      await page.waitForTimeout(100);
    }
    await page.waitForTimeout(220);

    // 确认出屏父卡传送门浮现在安全视口顶边，显示父卡标题、关系词与 3 层祖先深度
    const portalPill = pane.getByTestId('tg-edge-portal-pill').first();
    await expect(portalPill).toBeVisible({ timeout: 5000 });
    await expect(portalPill).toHaveAttribute('data-portal-source-id', 'portal_parent');
    await expect(portalPill).toHaveAttribute('data-portal-side', 'top');
    await expect(portalPill).toContainText('命中前缀缓存');
    await expect(portalPill).toContainText('前提约束');
    await expect(portalPill).toContainText('3层');

    // 3) 悬停传送门胶囊：展开完整 3 层祖先路径 + 父卡完整标题与备注摘要
    await portalPill.hover();
    const previewPopover = pane.getByTestId('tg-edge-portal-popover');
    await expect(previewPopover).toBeVisible({ timeout: 3000 });
    await expect(previewPopover).toContainText('是否采用本地双模型');
    await expect(previewPopover).toContainText('0.6B 门控');
    await expect(previewPopover).toContainText('命中前缀缓存显著降低首字延迟');
    await expect(previewPopover).toContainText('首字节稳定低于 120ms');

    // 4) 按住传送门胶囊（> 220ms）触发临时偷看：镜头移向父卡、父卡发光、显示偷看提示条；松手回弹回原视口且仍选中叶子卡
    const viewportEl = pane.locator('.react-flow__viewport');
    const transformBeforePeek = await viewportEl.evaluate((el) => el.style.transform);
    const pillBox = await portalPill.boundingBox();
    expect(pillBox).not.toBeNull();
    await page.mouse.move(pillBox!.x + pillBox!.width / 2, pillBox!.y + pillBox!.height / 2);
    await page.mouse.down();
    await expect(pane.getByTestId('tg-edge-portal-peek-banner')).toBeVisible({ timeout: 3000 });
    await expect(parentCard).toHaveAttribute('data-peek-target', 'true');
    await expect
      .poll(async () => viewportEl.evaluate((el) => el.style.transform), { timeout: 3000 })
      .not.toBe(transformBeforePeek);

    await page.mouse.up();
    await expect(pane.getByTestId('tg-edge-portal-peek-banner')).toHaveCount(0, { timeout: 3000 });
    await expect(leafCard).toHaveAttribute('data-selected', 'true');
    await expect
      .poll(async () => viewportEl.evaluate((el) => el.style.transform), { timeout: 3000 })
      .toBe(transformBeforePeek);

    // 5) 重新悬停胶囊后点击祖先链里的根节点：一步直跳并选中根节点
    await page.mouse.move(1220, 420);
    await portalPill.hover();
    await expect(previewPopover).toBeVisible({ timeout: 3000 });
    await previewPopover.locator('.tg-edge-portal-crumb').first().click();
    await expect(rootCard).toHaveAttribute('data-selected', 'true', { timeout: 3000 });
    await expect(pane.getByTestId('tg-edge-portal-pill')).toHaveCount(0);
  });

  test('插件窄侧栏零模型拆堆栈/Diff 面板：毫秒级解析 Python Traceback 与 Git Diff 并自动召回历史踩坑候选', async ({ page }) => {
    await page.setViewportSize({ width: 440, height: 860 });
    await page.goto('/src/mcp-app/index.html?demo_seed=1');

    await expect(page.getByTestId('mcp-outline-view')).toBeVisible({ timeout: 5000 });
    const initialCountText = await page.getByTestId('mcp-filter-all').innerText();
    expect(initialCountText).toContain('7');

    // 打开 ⚡ 拆堆栈/Diff 面板并一键填入 Python Traceback 示例
    await page.getByTestId('mcp-open-triage-btn').click();
    const sheet = page.getByTestId('mcp-triage-sheet');
    await expect(sheet).toBeVisible();
    await page.getByTestId('mcp-triage-sample-tb').click();

    await expect(page.getByTestId('mcp-triage-kind-pill')).toContainText('Python Traceback');
    await expect(page.getByTestId('mcp-triage-preview')).toContainText('4');
    await expect(page.getByTestId('mcp-triage-preview')).toContainText('thinking.py:1445');

    // 提交生成排障子树并验证自动召回历史踩坑候选
    await page.getByTestId('mcp-triage-submit-btn').click();
    await expect(sheet).toBeHidden();
    await expect(page.getByTestId('mcp-outline-view')).toContainText('sqlite3.OperationalError');
    await expect(page.getByTestId('mcp-outline-view')).toContainText('历史踩坑');

    // 再次拆解 Git Diff 示例并验证检出潜在踩坑风险卡片
    await page.getByTestId('mcp-open-triage-btn').click();
    await page.getByTestId('mcp-triage-sample-diff').click();
    await expect(page.getByTestId('mcp-triage-kind-pill')).toContainText('Git Diff');
    await expect(page.getByTestId('mcp-triage-preview')).toContainText('潜在踩坑风险');
    await page.getByTestId('mcp-triage-submit-btn').click();

    await page.getByTestId('mcp-filter-pitfalls').click();
    await expect(page.getByTestId('mcp-outline-view')).toContainText('SQL LIKE 未显式声明 ESCAPE');
    await expect(page.getByTestId('mcp-outline-view')).toContainText('TypeScript 显式 any 类型逃逸');
  });

  test('空画布一键载入交互式示例推演画板：免模型生成双检查点、公式恒等徽章与独立画板路由', async ({ page }) => {
    await page.goto('/write?date=2025-07-19');
    const pane = page.getByRole('region', { name: '实时思考图谱' });
    await expect(pane).toBeVisible();

    const seedBtn = pane.getByTestId('tg-empty-seed-demo-btn');
    await expect(seedBtn).toBeVisible();
    await seedBtn.click();

    await expect(page).toHaveURL(/\/write\?board=/, { timeout: 6000 });
    await expect(pane.locator('.tg-card-shell[data-node-id="n_demo_issue"]')).toBeVisible({ timeout: 6000 });
    await expect(pane.locator('.tg-card-shell[data-node-id="n_demo_formula_2"]')).toContainText('恒等', {
      timeout: 8000,
    });
    await expect(pane.locator('.tg-ckpt-dot')).toHaveCount(2);

    // 验证跨路由提示保留，且不污染目标日期的日常日记记录
    await expect(page.getByText(/已载入交互式示例画板/)).toBeVisible();
    const diariesResp = await page.request.get('/api/diaries');
    const diariesJson = (await diariesResp.json()) as { diaries: Array<{ diary_date: string }> };
    expect(diariesJson.diaries.some((d) => d.diary_date === '2025-07-19')).toBe(false);
  });

  test('导出高清位图 (.png)：严格 img-src data: CSP 下零报错完成 SVG 栅格化并下载有效 PNG 文件', async ({
    page,
  }) => {
    const cspErrors: string[] = [];
    page.on('console', (msg) => {
      if (msg.type() === 'error' && /content security policy/i.test(msg.text())) {
        cspErrors.push(msg.text());
      }
    });

    // 真实注入严格 img-src 'self' data:（不含 blob:），确保该用例真正覆盖 data:image/svg+xml 栅格化主路径
    await page.route('**/write*', async (route) => {
      if (route.request().resourceType() !== 'document') {
        await route.continue();
        return;
      }
      const response = await route.fetch();
      await route.fulfill({
        response,
        headers: {
          ...response.headers(),
          'content-security-policy': "img-src 'self' data:;",
        },
      });
    });

    await page.goto('/write?date=2025-07-20');
    const pane = page.getByRole('region', { name: '实时思考图谱' });
    await expect(pane).toBeVisible();

    await pane.getByTestId('tg-empty-seed-demo-btn').click();
    await expect(pane.locator('.tg-card-shell[data-node-id="n_demo_issue"]')).toBeVisible({
      timeout: 6000,
    });

    await pane.getByTestId('board-io-trigger-btn').click();
    await expect(pane.getByTestId('board-io-popover')).toBeVisible();

    const downloadPromise = page.waitForEvent('download', { timeout: 10000 });
    await pane.getByTestId('io-export-png').click();
    const download = await downloadPromise;
    expect(download.suggestedFilename().endsWith('.png')).toBe(true);

    const downloadPath = await download.path();
    expect(downloadPath).toBeTruthy();
    const fs = await import('node:fs');
    const bytes = fs.readFileSync(downloadPath!);
    // 校验 PNG 魔数 89 50 4E 47 0D 0A 1A 0A 且输出为非空高清位图
    expect(bytes.length).toBeGreaterThan(1024);
    expect(Array.from(bytes.subarray(0, 8))).toEqual([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
    expect(cspErrors).toEqual([]);
  });
});
