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

    // 顶栏遥测显示 0.6B 延迟与 tok/s 读数
    await expect(page.locator('.tg-metrics')).toContainText('ms');
    await expect(page.locator('.tg-metrics')).toContainText('tok/s');

    // 验证可插拔布局切换（纵向 ↔ 放射），切换后卡片依然完整渲染无报错
    const pane = page.getByRole('region', { name: '实时思考图谱' });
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

    // 点击虚线盲点卡 → 飞行胶囊在可见视口内飞向光标并插入第一人称句式骨架，同时支持撤销
    const beforeValue = await editor.inputValue();
    await page.locator('.tg-card-shell[data-node-kind="ghost_question"] .tg-card').click();
    await expect.poll(async () => (await editor.inputValue()).length).toBeGreaterThan(beforeValue.length);
    await expect(page.locator('.tg-card-shell[data-node-kind="ghost_question"]')).toHaveCount(0);
    await page.getByRole('button', { name: '撤销上次补全' }).click();
    await expect(editor).toHaveValue(beforeValue);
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

    await editor.fill('核心议题：测试流式抢占。方案 A：第一轮扩展。');
    await page.waitForTimeout(700); // 触发第二轮在飞请求
    await editor.fill('核心议题：测试流式抢占。方案 A：第一轮扩展。优势是立即让路且保留既有卡片。');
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

    // 悬停历史圆点 #1 → 展示预览条、标亮保留目标节点并把后续新增节点降为半透明（data-preview-dimmed="true"）
    await ckptDots.first().hover();
    await expect(page.locator('.tg-rollback-bar')).toBeVisible();
    await expect(page.locator('.tg-card-shell[data-preview-dimmed="true"]').first()).toBeVisible();
    await expect(page.locator('.tg-card-shell[data-preview-target="true"]').first()).toBeVisible();

    // 点击圆点 #1 并确认「回退并分叉」
    await ckptDots.first().click();
    await page.locator('.tg-rollback-note').fill('Mermaid 重绘方案会闪烁');
    await page.getByRole('button', { name: '回退并分叉' }).click();

    await expect(editor).toHaveValue(bodyV1);
    await expect(ckptDots).toHaveCount(1);
    await expect(page.locator('.tg-cache-chip')).toBeVisible();
    const archivedCapsule = page.locator('.tg-archived-capsule');
    await expect(archivedCapsule).toBeVisible();
    await expect(archivedCapsule).toContainText('已归档分支');

    // 点击已归档胶囊只读查看被放弃的实验分支，并验证可切回该分支
    await archivedCapsule.click();
    const drawer = page.getByRole('region', { name: '已归档分支只读视图' });
    await expect(drawer).toBeVisible();
    await expect(drawer).toContainText('Mermaid 重绘方案会闪烁');
    await drawer.getByRole('button', { name: '切回此步' }).first().click();
    await expect(editor).toHaveValue(bodyV2);
    await expect(ckptDots).toHaveCount(2);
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

    // 降级模式下点击虚线盲点卡不出现飞行层，直接落地插入
    await ghost.click();
    await expect(page.locator('.tg-ghost-flight')).toHaveCount(0);
    await expect.poll(async () => await editor.inputValue()).toContain('边界条件');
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

    // 2) 部分删除 s3：先人为延迟后端响应 700ms，验证停笔 350ms 瞬间 s3 已被本地零延迟剪枝，不等后端返回
    let capturedDeletionReq: Record<string, unknown> | null = null;
    await page.route('**/api/thinking/stream', async (route) => {
      capturedDeletionReq = route.request().postDataJSON() as Record<string, unknown>;
      await new Promise((resolve) => setTimeout(resolve, 700));
      await route.continue();
    });

    await editor.fill(`${s1}\n${s2}`);
    await expect(solidCards).toHaveCount(2, { timeout: 650 });
    await expect(page.locator('.tg-card-shell', { hasText: '明显卡顿闪烁' })).toHaveCount(0);
    await page.waitForTimeout(800);
    expect(capturedDeletionReq).not.toBeNull();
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

    const ghostCard = page.locator('.tg-card-shell[data-node-kind="ghost_question"] .tg-card');
    await expect(ghostCard).toBeVisible({ timeout: 8000 });

    await pod.getByRole('button', { name: '收起悬浮输入框' }).click();
    await expect(pod).toHaveAttribute('data-pod-state', 'minimized');

    await ghostCard.click();
    await expect(pod).toHaveAttribute('data-pod-state', 'normal', { timeout: 4000 });
    await expect.poll(async () => (await editor.inputValue()).length, { timeout: 6000 }).toBeGreaterThan(seed.length);
    await expect(page.locator('.tg-card-shell[data-node-kind="ghost_question"]')).toHaveCount(0);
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
    await page.getByRole('menuitem', { name: '✎ 添加节点' }).click();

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
    await pane.getByRole('button', { name: '适配全部卡片视野' }).click();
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
    await page.getByRole('menuitem', { name: '✦ AI 发散' }).click();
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
    await pane.getByRole('button', { name: '适配全部卡片视野' }).click();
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
    await expect(cardToDeleteByWheel).toBeVisible();
    await cardToDeleteByWheel.getByRole('button', { name: '呼出节点操作轮盘' }).click();
    await page.getByRole('menuitem', { name: '🗑 删除节点' }).click();
    await expect(cardToDeleteByWheel).toHaveCount(0);
    await expect(editor).toHaveValue(proseBeforeDelete);
  });
});
