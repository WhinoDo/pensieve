import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { extractApiErrorDetail } from '../../api/errorDetail.ts';
import { buildGraphSvgMarkup, buildSelectedNodesContextText } from './boardIo.ts';
import { computeAutoForestLayout } from './layout.ts';
import {
  CARD_CHAT_MAX_HISTORY_TURNS,
  CARD_CHAT_MAX_QUESTION_CHARS,
  CARD_CHAT_MAX_TURN_CHARS,
  CARD_META,
  applyGraphOpClient,
  cleanCardIcon,
  cleanCardTag,
  getCardDisplayMeta,
  getCardMeta,
  serializeGraphForWire,
  truncateCodePoints,
  updateNodeFieldsClient,
  type CardKind,
  type ThinkingGraphState,
} from './types.ts';

test('V02: getCardMeta safely resolves all valid kinds and falls back to fact for dirty or prototype keys', () => {
  for (const kind of Object.keys(CARD_META) as CardKind[]) {
    assert.equal(getCardMeta(kind), CARD_META[kind]);
  }
  for (const dirty of ['summary', 'question', 'note', '', null, undefined, 42, 'toString', 'constructor', '__proto__']) {
    assert.equal(getCardMeta(dirty), CARD_META.fact);
  }
});

test('V02: SVG export, context summary, and layout never throw on dirty node.kind values', () => {
  const dirtyGraph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'summary' as CardKind, label: '历史脏节点', parent_id: null },
      { id: 'n2', kind: 'question' as CardKind, label: '未知子节点', parent_id: 'n1' },
      { id: 'n3', kind: 'toString' as CardKind, label: '原型键节点', parent_id: 'n1' },
    ],
    edges: [
      { id: 'e1', from: 'n1', to: 'n2', relation: '展开' },
      { id: 'e2', from: 'n1', to: 'n3', relation: '展开' },
    ],
  };

  const svg = buildGraphSvgMarkup({
    graph: dirtyGraph,
    title: '脏数据容错',
    pinnedPositions: {},
  });
  assert.match(svg.svg, /事实约束/);
  assert.match(svg.svg, /历史脏节点/);

  const summary = buildSelectedNodesContextText(dirtyGraph.nodes, '脏数据容错');
  assert.match(summary, /\[事实约束\] 历史脏节点/);
  assert.match(summary, /\[事实约束\] 原型键节点/);

  const forest = computeAutoForestLayout(dirtyGraph, 'vertical', undefined, 'semantic_kind');
  assert.equal(forest.autoCoords.size, 3);
  for (const pos of forest.autoCoords.values()) {
    assert.ok(Number.isFinite(pos.x) && Number.isFinite(pos.y));
  }
});

test('V06: card-chat limits and truncateCodePoints align with Python max_length without splitting surrogate pairs', () => {
  assert.equal(CARD_CHAT_MAX_HISTORY_TURNS, 20);
  assert.equal(CARD_CHAT_MAX_TURN_CHARS, 8000);
  assert.equal(CARD_CHAT_MAX_QUESTION_CHARS, 4000);

  const emojiStr = '🚀'.repeat(4005);
  const clamped = truncateCodePoints(emojiStr, CARD_CHAT_MAX_QUESTION_CHARS);
  assert.equal(Array.from(clamped).length, 4000);
  assert.equal(clamped.includes('\uFFFD'), false);
  // 末位不得为截断后的孤立高代理码元
  const lastCode = clamped.charCodeAt(clamped.length - 1);
  assert.ok(!(lastCode >= 0xd800 && lastCode <= 0xdbff));

  assert.equal(truncateCodePoints('短问题', 4000), '短问题');
});

test('V09: extractApiErrorDetail unpacks string and object {code, message, current_version} details', () => {
  assert.equal(extractApiErrorDetail({ detail: '纯字符串错误' }), '纯字符串错误');
  assert.equal(
    extractApiErrorDetail({
      detail: { code: 'version_conflict', message: '版本已过期，请刷新后重试', current_version: 5 },
    }),
    '版本已过期，请刷新后重试',
  );
  assert.equal(
    extractApiErrorDetail({ detail: { code: 'version_required', message: '   ' } }),
    'version_required',
  );
  assert.equal(extractApiErrorDetail({ detail: '' }), null);
  assert.equal(extractApiErrorDetail(null), null);
  assert.equal(extractApiErrorDetail('not-an-object'), null);
});

test('Adaptive card tag & icon: cleaning, fallback, cross-kind latex facet, and SVG/context export', () => {
  assert.equal(cleanCardIcon('🩺'), '🩺');
  assert.equal(cleanCardIcon('⚠️ 风险'), '⚠️');
  assert.equal(cleanCardIcon('∑'), '∑');
  assert.equal(cleanCardIcon('fact'), '');
  assert.equal(cleanCardIcon('核心'), '');

  assert.equal(cleanCardTag(' [🩺 根因假设] '), '根因假设');
  assert.equal(cleanCardTag('SLO 约束'), 'SLO 约束');
  assert.equal(cleanCardTag('卡片'), '');
  assert.equal(cleanCardTag('node'), '');

  let graph = applyGraphOpClient(
    { nodes: [], edges: [] },
    {
      op: 'upsert_node',
      id: 'n1',
      kind: 'fact',
      tag: '🧱 显存预算',
      icon: '🧱',
      label: 'W7900D 单卡 48GB',
      parent_id: null,
      latex: '$$M_{kv} \\le 27\\text{ GB}$$',
    },
  );
  const n1 = graph.nodes[0]!;
  assert.equal(n1.tag, '显存预算');
  assert.equal(n1.icon, '🧱');
  assert.equal(n1.latex, 'M_{kv} \\le 27\\text{ GB}');

  const display = getCardDisplayMeta(n1);
  assert.equal(display.icon, '🧱');
  assert.equal(display.badge, '显存预算');
  assert.equal(display.accentVar, CARD_META.fact.accentVar);

  // 用户双击编辑清空 tag/icon 后平滑回退至底层 kind 原型徽标，且切换 kind 不丢失已填公式
  const updated = updateNodeFieldsClient(graph, 'n1', {
    kind: 'con',
    tag: '',
    icon: null,
  });
  assert.equal(updated.changed, true);
  assert.equal(updated.updatedNode?.tag, undefined);
  assert.equal(updated.updatedNode?.icon, undefined);
  assert.equal(updated.updatedNode?.latex, 'M_{kv} \\le 27\\text{ GB}');
  assert.equal(getCardDisplayMeta(updated.updatedNode).badge, CARD_META.con.badge);

  const wire = serializeGraphForWire(graph, {});
  assert.equal(wire.nodes[0]?.tag, '显存预算');
  assert.equal(wire.nodes[0]?.icon, '🧱');

  const svg = buildGraphSvgMarkup({ graph, title: '主题卡片测试' });
  assert.match(svg.svg, /🧱 显存预算/);
  assert.match(svg.svg, /M_\{kv\}/);

  const summary = buildSelectedNodesContextText(graph.nodes, '主题卡片测试');
  assert.match(summary, /\[🧱 显存预算\] W7900D 单卡 48GB/);
});

test('Cross-kind latex pairs & checkpoint delta track tag/icon/latex updates', async () => {
  const { collectFormulaChildPairs } = await import('./formulaCompute.ts');
  const { summarizeCheckpointDelta } = await import('./checkpointBranches.ts');

  const baseGraph: ThinkingGraphState = {
    nodes: [
      {
        id: 'p1',
        kind: 'fact',
        tag: '已知等式',
        icon: '📐',
        label: '平方差展开前',
        latex: 'x^2 - 1',
        parent_id: null,
      },
      {
        id: 'c1',
        kind: 'conclusion',
        tag: '推演结论',
        icon: '✅',
        label: '因式分解形式',
        latex: '(x-1)(x+1)',
        parent_id: 'p1',
      },
    ],
    edges: [{ id: 'e_p1_c1', from: 'p1', to: 'c1', relation: '推导' }],
  };

  const pairs = collectFormulaChildPairs(baseGraph);
  assert.equal(pairs.length, 1);
  assert.equal(pairs[0]?.childId, 'c1');

  const parentCkpt = {
    ckpt_id: 'ck1',
    diary_id: 'b1',
    parent_ckpt_id: null,
    branch_name: 'main',
    status: 'active' as const,
    diary_body_snapshot: '草稿',
    graph: baseGraph,
    pinned_rag: [],
    trigger_kind: 'text_milestone' as const,
    focus_node_id: null,
    archive_note: null,
    metrics: {},
    created_at: '2026-12-24T10:00:00Z',
  };
  const nextGraph: ThinkingGraphState = {
    ...baseGraph,
    nodes: [
      { ...baseGraph.nodes[0]!, tag: '关键前提' },
      baseGraph.nodes[1]!,
    ],
  };
  const childCkpt = {
    ...parentCkpt,
    ckpt_id: 'ck2',
    parent_ckpt_id: 'ck1',
    graph: nextGraph,
  };
  const delta = summarizeCheckpointDelta(childCkpt, parentCkpt);
  assert.equal(delta.updatedNodes.length, 1);
  assert.equal(delta.updatedNodes[0]?.id, 'p1');
});

test('Semantic zoom LOD hysteresis & 180-node spatial-grid radial layout stay stable and overlap-free', async () => {
  const { resolveSemanticZoomLod } = await import('./types.ts');

  // 小画布（< 24 节点）始终保持 detail，零心智突变
  assert.equal(resolveSemanticZoomLod(0.2, 'detail', 12), 'detail');

  // 大画布（>= 24 节点）三档回差切换无抖动
  let lod = resolveSemanticZoomLod(0.28, 'detail', 120);
  assert.equal(lod, 'macro');
  // 在 0.35（处于 0.32~0.37 回差带内）保持 macro 不来回闪烁
  lod = resolveSemanticZoomLod(0.35, lod, 120);
  assert.equal(lod, 'macro');
  lod = resolveSemanticZoomLod(0.42, lod, 120);
  assert.equal(lod, 'compact');
  lod = resolveSemanticZoomLod(0.57, lod, 120);
  assert.equal(lod, 'compact');
  lod = resolveSemanticZoomLod(0.65, lod, 120);
  assert.equal(lod, 'detail');

  // 180 节点（触发 >= 48 节点二维空间哈希碰撞网格）放射布局无 NaN 且两两无重叠
  const nodes: ThinkingGraphState['nodes'] = [
    { id: 'r0', kind: 'issue', label: '根节点', parent_id: null },
  ];
  const edges: ThinkingGraphState['edges'] = [];
  for (let i = 1; i < 180; i += 1) {
    const pid = i <= 6 ? 'r0' : `n_${Math.floor((i - 1) / 3)}`;
    nodes.push({ id: `n_${i}`, kind: 'fact', label: `节点 ${i}`, parent_id: pid });
    edges.push({ id: `e_${pid}_n_${i}`, from: pid, to: `n_${i}`, relation: '展开' });
  }
  const radial = computeAutoForestLayout({ nodes, edges }, 'radial', undefined, 'semantic_kind');
  assert.equal(radial.autoCoords.size, 180);
  const coords = Array.from(radial.autoCoords.values());
  for (let i = 0; i < coords.length; i += 1) {
    const a = coords[i]!;
    assert.ok(Number.isFinite(a.x) && Number.isFinite(a.y));
    for (let j = i + 1; j < coords.length; j += 1) {
      const b = coords[j]!;
      const overlapX = 248 - Math.abs(a.x - b.x);
      const overlapY = 108 - Math.abs(a.y - b.y);
      assert.ok(!(overlapX > 2 && overlapY > 2), `节点重叠: (${a.x},${a.y}) vs (${b.x},${b.y})`);
    }
  }
});

test('R3-3: NodeFocusBar icon input avoids UTF-16 truncation of ZWJ compound Emoji sequences', () => {
  const familyEmoji = '👨‍👩‍👧‍👦';
  assert.equal(Array.from(familyEmoji).length, 7);
  assert.equal(familyEmoji.length, 11);
  assert.equal(cleanCardIcon(familyEmoji), familyEmoji);
  assert.equal(cleanCardIcon('👩🏻‍💻'), '👩🏻‍💻');
  assert.equal(cleanCardIcon('🏳️‍🌈'), '🏳️‍🌈');

  const source = readFileSync(new URL('./NodeFocusBar.tsx', import.meta.url), 'utf8');
  assert.ok(
    !source.includes('maxLength={MAX_ICON_LENGTH}'),
    'NodeFocusBar .tg-focus-icon-input 不得直接将按 Unicode 码点计数的 MAX_ICON_LENGTH 赋给按 UTF-16 截断的 HTML maxLength',
  );
  assert.match(
    source,
    /className="tg-focus-icon-input"[\s\S]{0,240}maxLength=\{MAX_ICON_INPUT_UTF16_LENGTH\}/,
  );
});

test('BUG-299cb0-R1-6: ai-review toggle meets >=24px hit target with consistent font and expanded review is unclamped', () => {
  const css = readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const toggleMatch = css.match(/\.tg-card-ai-review-toggle\s*\{([^}]*)\}/);
  assert.ok(toggleMatch, 'missing .tg-card-ai-review-toggle rule');
  const toggleBody = toggleMatch[1]!;
  const minHeightMatch = toggleBody.match(/min-height:\s*(\d+(?:\.\d+)?)px/);
  assert.ok(minHeightMatch && Number(minHeightMatch[1]) >= 24, `expected min-height >= 24px, got ${minHeightMatch?.[1]}`);
  assert.match(toggleBody, /font-size:\s*10\.5px/);
  assert.match(toggleBody, /line-height:\s*1\.25/);

  const cardTsx = readFileSync(new URL('./ThinkingCardNode.tsx', import.meta.url), 'utf8');
  assert.match(
    cardTsx,
    /aiReviewOpen \?\s*\(\s*<p[\s\S]{0,160}className="tg-card-ai-review-text is-expanded"/,
  );
});

test('BUG-299cb0-R1-7: cell actions meet >=3:1 contrast in dark/light mode and >=24x24px hit target', () => {
  const relLum = (hex: string): number => {
    const channels = [1, 3, 5].map((i) => {
      const s = parseInt(hex.slice(i, i + 2), 16) / 255;
      return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * channels[0]! + 0.7152 * channels[1]! + 0.0722 * channels[2]!;
  };
  const blendHex = (fg: string, bg: string, alpha: number): string => {
    const toHex = (v: number) => Math.round(v).toString(16).padStart(2, '0');
    const c = [1, 3, 5].map(
      (i) =>
        alpha * parseInt(fg.slice(i, i + 2), 16) +
        (1 - alpha) * parseInt(bg.slice(i, i + 2), 16),
    );
    return `#${toHex(c[0]!)}${toHex(c[1]!)}${toHex(c[2]!)}`;
  };
  const contrast = (a: string, b: string): number => {
    const l1 = relLum(a);
    const l2 = relLum(b);
    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  };

  const css = readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const actionsMatch = css.match(/\.tg-cell-actions\s*\{([^}]*)\}/);
  assert.ok(actionsMatch, 'missing .tg-cell-actions rule');
  const opacityMatch = actionsMatch[1]!.match(/opacity:\s*([0-9.]+)/);
  assert.ok(opacityMatch, 'missing opacity on .tg-cell-actions');
  const opacity = Number(opacityMatch[1]);
  // Dark mode: --ink-secondary (#ccccd6) over active dark cell (#2c2f2e)
  const darkFg = blendHex('#ccccd6', '#2c2f2e', opacity);
  assert.ok(contrast(darkFg, '#2c2f2e') >= 4.5, `dark contrast ${contrast(darkFg, '#2c2f2e').toFixed(2)} < 4.5`);
  // Light mode: --ink-secondary (#626963) over muted light surface (#f7f8f6)
  const lightFg = blendHex('#626963', '#f7f8f6', opacity);
  assert.ok(contrast(lightFg, '#f7f8f6') >= 3.0, `light contrast ${contrast(lightFg, '#f7f8f6').toFixed(2)} < 3.0`);

  const btnMatch = css.match(/\.tg-cell-act-btn\s*\{([^}]*)\}/);
  assert.ok(btnMatch, 'missing .tg-cell-act-btn rule');
  const widthMatch = btnMatch[1]!.match(/(?<!min-)width:\s*(\d+(?:\.\d+)?)px/);
  const heightMatch = btnMatch[1]!.match(/(?<!min-)height:\s*(\d+(?:\.\d+)?)px/);
  assert.ok(widthMatch && Number(widthMatch[1]) >= 24, `expected width >= 24px, got ${widthMatch?.[1]}`);
  assert.ok(heightMatch && Number(heightMatch[1]) >= 24, `expected height >= 24px, got ${heightMatch?.[1]}`);
});

test('BUG-299cb0-R1-8: status pill resets on empty canvas, guidance/placeholder avoid orphans, port aria-label trims cleanly, and spotlight adds horizontal padding', async () => {
  const typesMod = (await import('./types.ts')) as Record<string, unknown>;
  assert.equal(typeof typesMod.resolveGraphStatusText, 'function', 'missing resolveGraphStatusText export');
  assert.equal(typeof typesMod.formatPortAddAriaLabel, 'function', 'missing formatPortAddAriaLabel export');

  const resolveGraphStatusText = typesMod.resolveGraphStatusText as (
    telemetry: {
      phase: string;
      topology: string | null;
      entryMode: string;
      thinkingMove: string;
    },
    nodeCount: number,
  ) => string;
  const formatPortAddAriaLabel = typesMod.formatPortAddAriaLabel as (
    label: string,
    maxCodePoints?: number,
  ) => string;

  // 1) Status pill resets to 待输入 when canvas has 0 nodes even if stale weighing move remained
  assert.equal(
    resolveGraphStatusText(
      { phase: 'idle', topology: 'tradeoff_decision', entryMode: 'decision', thinkingMove: 'weighing' },
      0,
    ),
    '待输入',
  );
  assert.equal(
    resolveGraphStatusText(
      { phase: 'ready', topology: 'tradeoff_decision', entryMode: 'decision', thinkingMove: 'weighing' },
      0,
    ),
    '待输入',
  );
  assert.equal(
    resolveGraphStatusText(
      { phase: 'ready', topology: 'tradeoff_decision', entryMode: 'decision', thinkingMove: 'weighing' },
      3,
    ),
    '方案权衡 · 权衡论据',
  );

  const sessionTs = readFileSync(new URL('./useThinkingSession.ts', import.meta.url), 'utf8');
  assert.match(sessionTs, /function resetTelemetryToIdle\(/);
  assert.equal((sessionTs.match(/resetTelemetryToIdle\(prev\)/g) ?? []).length >= 3, true);

  const paneTsx = readFileSync(new URL('./ThinkingGraphPane.tsx', import.meta.url), 'utf8');
  assert.match(paneTsx, /resolveGraphStatusText\(telemetry,\s*graph\.nodes\.length\)/);

  // 2) Empty state guidance avoids splitting 「双击」 across lines
  assert.match(paneTsx, /在悬浮写作舱自由输入，停笔即长出卡片；[\s\S]{0,60}<br \/>[\s\S]{0,60}也可直接双击空白画布创建核心议题节点。/);
  const css = readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const emptyPMatch = css.match(/\.tg-empty-state p\s*\{([^}]*)\}/);
  assert.ok(emptyPMatch, 'missing .tg-empty-state p rule');
  const maxWidthMatch = emptyPMatch[1]!.match(/max-width:\s*(\d+)px/);
  assert.ok(maxWidthMatch && Number(maxWidthMatch[1]) >= 320, `expected max-width >= 320px, got ${maxWidthMatch?.[1]}`);

  const cellListTsx = readFileSync(new URL('../writing/ThinkingCellList.tsx', import.meta.url), 'utf8');
  assert.ok(!cellListTsx.includes('Shift+Enter 推进下一格…'), 'old wrapping placeholder should be shortened');
  assert.ok(cellListTsx.includes('写下想法或议题，Shift+Enter 下一格…'));
  assert.ok(cellListTsx.includes('写下要拆解的议题，Shift+Enter 下一格…'));

  // 3) .tg-port-add-btn aria-label trims and collapses whitespace without cutting surrogate pairs
  assert.equal(
    formatPortAddAriaLabel('直接落地同步 PostgreSQL 主从直写'),
    '为 直接落地同步 PostgreSQL 添加子节点',
  );
  assert.equal(formatPortAddAriaLabel('   \t  '), '为当前节点添加子节点');
  const emojiAria = formatPortAddAriaLabel('🚀'.repeat(25));
  assert.equal(emojiAria, `为 ${'🚀'.repeat(18)} 添加子节点`);
  assert.equal(emojiAria.includes('\uFFFD'), false);

  const cardTsx = readFileSync(new URL('./ThinkingCardNode.tsx', import.meta.url), 'utf8');
  assert.ok(!cardTsx.includes('node.label.slice(0, 18)'), 'must not slice UTF-16 without trimming');
  assert.match(cardTsx, /formatPortAddAriaLabel\(plainCardLabel\)/);

  // 4) Multiline .editor-spotlight-mark adds horizontal padding balanced by negative margin to avoid cutting glyphs
  const spotMatch = css.match(/\.editor-spotlight-mark\s*\{([^}]*)\}/);
  assert.ok(spotMatch, 'missing .editor-spotlight-mark rule');
  assert.match(spotMatch[1]!, /padding:\s*1px 4px 1px 5px;/);
  assert.match(spotMatch[1]!, /margin:\s*0 -4px 0 -5px;/);
});

test('BUG-299cb0-R2-5: wheel effect pill clears top toolbar buttons in split and fullscreen modes', () => {
  const css = readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const stageMatch = css.match(/(?<!\.tg-pane--fullscreen )\.tg-wheel-effect-stage\s*\{([^}]*)\}/);
  assert.ok(stageMatch, 'missing .tg-wheel-effect-stage rule');
  const stageTop = stageMatch[1]!.match(/top:\s*(\d+)px/);
  assert.ok(stageTop && Number(stageTop[1]) >= 72, `expected .tg-wheel-effect-stage top >= 72px, got ${stageTop?.[1]}`);

  const fullMatch = css.match(/\.tg-pane--fullscreen\s+\.tg-wheel-effect-stage\s*\{([^}]*)\}/);
  if (fullMatch) {
    const fullTop = fullMatch[1]!.match(/top:\s*(\d+)px/);
    assert.ok(
      fullTop && Number(fullTop[1]) >= 72,
      `expected .tg-pane--fullscreen .tg-wheel-effect-stage top >= 72px, got ${fullTop?.[1]}`,
    );
  }

  const wheelTsx = readFileSync(new URL('./NodeActionWheel.tsx', import.meta.url), 'utf8');
  assert.match(wheelTsx, /querySelector(?:<[^>]+>)?\('\.tg-header'\)/, 'wheel should measure .tg-header bottom for wrapped/error toolbars');
});

test('BUG-299cb0-R2-6: ManualNodePopover uses CSS ellipsis instead of slice(0, 12) and fits input placeholder', () => {
  const wheelTsx = readFileSync(new URL('./NodeActionWheel.tsx', import.meta.url), 'utf8');
  const css = readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');

  assert.ok(!wheelTsx.includes('draft.parentNode.label.slice(0, 12)'), 'must not hard-truncate parent label without ellipsis');

  const boxWMatch = wheelTsx.match(/const boxW = (\d+);/);
  const cssPopoverMatch = css.match(/\.tg-manual-node-popover\s*\{([^}]*)\}/);
  assert.ok(boxWMatch && cssPopoverMatch, 'missing ManualNodePopover width constants');
  const cssWidthMatch = cssPopoverMatch[1]!.match(/width:\s*(\d+)px/);
  assert.ok(cssWidthMatch, 'missing .tg-manual-node-popover width');
  assert.equal(Number(boxWMatch[1]), Number(cssWidthMatch[1]), 'JS boxW and CSS width must stay aligned');
  assert.ok(Number(cssWidthMatch[1]) >= 308, `expected popover width >= 308px, got ${cssWidthMatch[1]}`);

  const titleSmallMatch = css.match(/\.tg-manual-node-title small\s*\{([^}]*)\}/);
  assert.ok(titleSmallMatch, 'missing .tg-manual-node-title small rule');
  assert.match(titleSmallMatch[1]!, /min-width:\s*0/);
  assert.match(titleSmallMatch[1]!, /overflow:\s*hidden/);
  assert.match(titleSmallMatch[1]!, /text-overflow:\s*ellipsis/);
  assert.match(titleSmallMatch[1]!, /white-space:\s*nowrap/);

  const placeholderMatch = wheelTsx.match(/:\s*'([^']*回车添加[^']*)'/);
  assert.ok(placeholderMatch, 'missing default input placeholder');
  assert.ok(
    Array.from(placeholderMatch[1]!).length <= 17,
    `placeholder should fit comfortably without clipping, got len=${Array.from(placeholderMatch[1]!).length}: ${placeholderMatch[1]}`,
  );
});

test('BUG-299cb0-R2-7: high-frequency controls meet 24px target size, cell count badge shows selection feedback, and cell 1 aria-label aligns with cell indexing', () => {
  const css = readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const assertMinSize = (selectorRe: RegExp, label: string, needMinWidth: boolean) => {
    const match = css.match(selectorRe);
    assert.ok(match, `missing CSS rule for ${label}`);
    const body = match[1]!;
    const minH = body.match(/min-height:\s*(\d+(?:\.\d+)?)px/);
    assert.ok(minH && Number(minH[1]) >= 24, `expected ${label} min-height >= 24px, got ${minH?.[1]}`);
    if (needMinWidth) {
      const minW = body.match(/min-width:\s*(\d+(?:\.\d+)?)px/);
      assert.ok(minW && Number(minW[1]) >= 24, `expected ${label} min-width >= 24px, got ${minW?.[1]}`);
    }
  };

  assertMinSize(/\.tg-cell-tag\.tg-cell-tag--clickable\s*\{([^}]*)\}/, '.tg-cell-tag.tg-cell-tag--clickable', true);
  assertMinSize(/\.tg-pane button\.tg-port-add-btn\s*\{([^}]*)\}/, '.tg-pane button.tg-port-add-btn', true);
  assertMinSize(/\.tg-pane \.tg-ckpt-dot\s*\{([^}]*)\}/, '.tg-pane .tg-ckpt-dot', true);
  assertMinSize(/\.tg-pane \.tg-ckpt-ghost-dot\s*\{([^}]*)\}/, '.tg-pane .tg-ckpt-ghost-dot', true);
  assertMinSize(/(?<!\.tg-pane--fullscreen )\.tg-pane \.tg-timeline-save-btn\s*\{([^}]*)\}/, '.tg-pane .tg-timeline-save-btn', true);
  assertMinSize(/\.tg-pane--fullscreen \.tg-pane \.tg-timeline-save-btn\s*\{([^}]*)\}/, '.tg-pane--fullscreen .tg-pane .tg-timeline-save-btn', true);
  assertMinSize(/\.tg-pane \.tg-card-expand-btn\s*\{([^}]*)\}/, '.tg-pane .tg-card-expand-btn', true);
  assertMinSize(/\.floating-editor-pod \.floating-pod-state-chip-trigger\s*\{([^}]*)\}/, '.floating-pod-state-chip-trigger', true);
  assertMinSize(/\.floating-editor-pod \.floating-pod-dock-group button\s*\{([^}]*)\}/, '.floating-pod-dock-group button', true);
  assertMinSize(/\.tg-cell-seg button\s*\{([^}]*)\}/, '.tg-cell-seg button', true);

  // `.tg-cell-tag.tg-cell-tag--clickable` must appear after `.tg-cell-tag` so padding/min-height aren't overridden
  const baseTagIdx = css.search(/\.tg-cell-tag\s*\{/);
  const clickableTagIdx = css.search(/\.tg-cell-tag\.tg-cell-tag--clickable\s*\{/);
  assert.ok(baseTagIdx >= 0 && clickableTagIdx > baseTagIdx, 'clickable tag rule should override base .tg-cell-tag');

  // Selected badge feedback styling exists
  assert.match(css, /\.tg-cell-tag\.tg-cell-tag--clickable\.is-selected/);

  // Cell 1 textarea keeps diary/board label substring for E2E while aligning with 「思考格 N」 semantics
  const cellListTsx = readFileSync(new URL('../writing/ThinkingCellList.tsx', import.meta.url), 'utf8');
  assert.match(cellListTsx, /selectedNodeId\?:\s*string\s*\|\s*null/);
  assert.match(cellListTsx, /aria-pressed=\{selectedCardIndex\s*>=\s*0\}/);
  assert.match(cellListTsx, /\$\{selectedCardIndex \+ 1\}\/\$\{cardCount\} 卡/);
  assert.match(cellListTsx, /aria-label=\{isPrimary \? `\$\{primaryLabel\}（思考格 1）` : `思考格 \$\{index \+ 1\}`\}/);

  const writePageTsx = readFileSync(new URL('../writing/WritePage.tsx', import.meta.url), 'utf8');
  assert.match(writePageTsx, /<ThinkingCellList[\s\S]*selectedNodeId=\{selectedNodeId\}/);

  // ReactFlow node object mirrors data.isSelected so `.react-flow__node.selected` stays aligned with `[data-selected="true"]`
  const paneTsx = readFileSync(new URL('./ThinkingGraphPane.tsx', import.meta.url), 'utf8');
  assert.match(paneTsx, /prev\.selected\s*===\s*data\.isSelected/);
  assert.match(paneTsx, /selected:\s*data\.isSelected/);
});

test('BUG-299cb0-R2-8: card expand toggle hides on untruncated short quotes and cell placeholders avoid orphan wrapping', async () => {
  const typesMod = (await import('./types.ts')) as Record<string, unknown>;
  assert.equal(typeof typesMod.shouldShowCardExpandButton, 'function', 'missing shouldShowCardExpandButton export');

  const shouldShowCardExpandButton = typesMod.shouldShowCardExpandButton as (input: {
    hasToggleHandler: boolean;
    isExpanded: boolean;
    domTruncated: boolean;
    hasExtraRefs: boolean;
    label: string;
    latex?: string | null;
    note?: string | null;
    shownQuote?: string | null;
  }) => boolean;

  // Short quote that fits completely on one line (19 chars, ASCII+CJK) must NOT show expand button
  assert.equal(
    shouldShowCardExpandButton({
      hasToggleHandler: true,
      isExpanded: false,
      domTruncated: false,
      hasExtraRefs: false,
      label: 'SQLite FTS5 部署简单',
      shownQuote: 'SQLite FTS5 部署简单零依赖',
    }),
    false,
  );

  // Single-line label > 46 chars without DOM truncation or newline must NOT trigger false positive
  assert.equal(
    shouldShowCardExpandButton({
      hasToggleHandler: true,
      isExpanded: false,
      domTruncated: false,
      hasExtraRefs: false,
      label: 'SQLite FTS5 with custom unicode61 tokenizer works well',
    }),
    false,
  );

  // Actual DOM truncation, expanded state, extra refs, or explicit newline DO show toggle
  assert.equal(
    shouldShowCardExpandButton({
      hasToggleHandler: true,
      isExpanded: false,
      domTruncated: true,
      hasExtraRefs: false,
      label: '短标题',
      shownQuote: '推翻之前的结论 A！实测同步双写导致 P99 延迟飙升至 850ms',
    }),
    true,
  );
  assert.equal(
    shouldShowCardExpandButton({
      hasToggleHandler: true,
      isExpanded: true,
      domTruncated: false,
      hasExtraRefs: false,
      label: '短标题',
    }),
    true,
  );
  assert.equal(
    shouldShowCardExpandButton({
      hasToggleHandler: true,
      isExpanded: false,
      domTruncated: false,
      hasExtraRefs: true,
      label: '短标题',
    }),
    true,
  );
  assert.equal(
    shouldShowCardExpandButton({
      hasToggleHandler: true,
      isExpanded: false,
      domTruncated: false,
      hasExtraRefs: false,
      label: '第一行\n第二行',
    }),
    true,
  );
  assert.equal(
    shouldShowCardExpandButton({
      hasToggleHandler: false,
      isExpanded: false,
      domTruncated: true,
      hasExtraRefs: true,
      label: '第一行\n第二行',
    }),
    false,
  );

  const cardTsx = readFileSync(new URL('./ThinkingCardNode.tsx', import.meta.url), 'utf8');
  assert.ok(!cardTsx.includes('Array.from(shownQuote).length > 16'), 'must not force expand button via 16-char quote heuristic');
  assert.match(cardTsx, /shouldShowCardExpandButton\(/);

  // Verify cell placeholders stay concise to prevent orphaned 「格…」 wrap inside 400px floating pod
  const cellListTsx = readFileSync(new URL('../writing/ThinkingCellList.tsx', import.meta.url), 'utf8');
  assert.ok(!cellListTsx.includes('运行并新增格'));
  assert.ok(cellListTsx.includes('继续下一段思考，Shift+Enter 新增格…'));
});

test('BUG-299cb0-R3-8: NodeFocusBar breadcrumb uses single-line CSS ellipsis instead of hard slice truncation', () => {
  const focusBarTsx = readFileSync(new URL('./NodeFocusBar.tsx', import.meta.url), 'utf8');
  assert.ok(
    !focusBarTsx.includes('item.label.slice(0, isDirectParent ? 18 : 12)'),
    'NodeFocusBar must not hard-slice breadcrumb labels without ellipsis',
  );
  assert.match(focusBarTsx, /className=\{`tg-focus-crumb\$\{isDirectParent \? ' is-parent' : ''\}`\}[\s\S]{0,180}title=\{`切换到父卡片：\$\{item\.label\}`\}[\s\S]{0,120}>\s*\{item\.label\}\s*<\/button>/);

  const css = readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const containerMatch = css.match(/\.tg-focus-breadcrumb\s*\{([^}]*)\}/);
  assert.ok(containerMatch, 'missing .tg-focus-breadcrumb rule');
  assert.match(containerMatch[1]!, /flex-wrap:\s*nowrap/);
  assert.match(containerMatch[1]!, /overflow:\s*hidden/);
  assert.match(containerMatch[1]!, /text-overflow:\s*ellipsis/);
  assert.match(containerMatch[1]!, /white-space:\s*nowrap/);

  const wrapMatch = css.match(/\.tg-focus-crumb-wrap\s*\{([^}]*)\}/);
  assert.ok(wrapMatch, 'missing .tg-focus-crumb-wrap rule');
  assert.match(wrapMatch[1]!, /min-width:\s*0/);

  const crumbMatch = css.match(/\.tg-focus-panel\s+\.tg-focus-crumb\s*\{([^}]*)\}/);
  assert.ok(crumbMatch, 'missing .tg-focus-panel .tg-focus-crumb rule');
  assert.match(crumbMatch[1]!, /display:\s*block/);
  assert.match(crumbMatch[1]!, /overflow:\s*hidden/);
  assert.match(crumbMatch[1]!, /text-overflow:\s*ellipsis/);
  assert.match(crumbMatch[1]!, /white-space:\s*nowrap/);
});

test('BUG-299cb0-R4-7: rollback popover uses opaque surface and note inputs avoid truncation with aria-label', () => {
  const css = readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');

  // Every .tg-rollback-bar block that declares background must use opaque var(--tg-surface), never translucent --accent-soft
  const rollbackRuleBodies = Array.from(
    css.matchAll(/(?:^|\n)(?:\.tg-pane--fullscreen\s+)?\.tg-rollback-bar(?:\s*,\s*\.tg-pane--fullscreen\s+\.tg-archived-drawer)?\s*\{([^}]*)\}/g),
    (m) => m[1]!,
  );
  assert.ok(rollbackRuleBodies.length >= 2, 'expected fullscreen and base .tg-rollback-bar rules');
  const bgDecls = rollbackRuleBodies
    .flatMap((body) => Array.from(body.matchAll(/background\s*:\s*([^;]+);/g), (m) => m[1]!.trim()));
  assert.ok(bgDecls.length >= 2, 'expected explicit opaque background on .tg-rollback-bar');
  for (const bg of bgDecls) {
    assert.equal(bg, 'var(--tg-surface)', `expected opaque var(--tg-surface) on .tg-rollback-bar, got ${bg}`);
  }

  const controlsMatch = css.match(/\.tg-rollback-controls\s*\{([^}]*)\}/);
  assert.ok(controlsMatch, 'missing .tg-rollback-controls rule');
  assert.match(controlsMatch[1]!, /flex-wrap:\s*wrap/);

  const noteMatch = css.match(/\.tg-rollback-note\s*\{([^}]*)\}/);
  assert.ok(noteMatch, 'missing .tg-rollback-note rule');
  const minW = noteMatch[1]!.match(/min-width:\s*(\d+(?:\.\d+)?)px/);
  assert.ok(minW && Number(minW[1]) >= 150, `expected .tg-rollback-note min-width >= 150px, got ${minW?.[1]}`);
  const minH = noteMatch[1]!.match(/min-height:\s*(\d+(?:\.\d+)?)px/);
  assert.ok(minH && Number(minH[1]) >= 24, `expected .tg-rollback-note min-height >= 24px, got ${minH?.[1]}`);

  const timelineTsx = readFileSync(new URL('./CheckpointTimeline.tsx', import.meta.url), 'utf8');
  const noteInputs = Array.from(
    timelineTsx.matchAll(/<input[\s\S]*?className="tg-rollback-note"[\s\S]*?\/>/g),
    (m) => m[0],
  );
  assert.equal(noteInputs.length, 2, 'expected both rollback and post-scrub .tg-rollback-note inputs');
  for (const inputTag of noteInputs) {
    assert.match(inputTag, /aria-label="[^"]+"/, `missing aria-label on input: ${inputTag}`);
    const phMatch = inputTag.match(/placeholder="([^"]+)"/);
    assert.ok(phMatch, `missing placeholder on input: ${inputTag}`);
    assert.ok(
      Array.from(phMatch[1]!).length <= 12,
      `rollback note placeholder too long for compact popover (${Array.from(phMatch[1]!).length} chars): ${phMatch[1]}`,
    );
  }
});

test('BUG-299cb0-R4-8: weighing strip avoids 44x44 global button leak, high-frequency controls meet 24px, and fork chip has emoji-free aria-label', () => {
  const css = readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const readPx = (body: string, prop: string): number | null => {
    const match = body.match(new RegExp(`(?:^|[;\\s])${prop}:\\s*(\\d+(?:\\.\\d+)?)(?:px)?(?:\\s*;|$)`));
    return match ? Number(match[1]) : null;
  };

  // Weighing strip overrides global button { min-width: 44px; min-height: 44px }
  const closeMatch = css.match(/\.tg-weigh-strip\s+\.tg-weigh-close\s*\{([^}]*)\}/);
  assert.ok(closeMatch, 'missing .tg-weigh-strip .tg-weigh-close override rule');
  const closeMinW = readPx(closeMatch[1]!, 'min-width');
  const closeMinH = readPx(closeMatch[1]!, 'min-height');
  assert.ok(closeMinW !== null && closeMinW >= 24 && closeMinW <= 28, `expected .tg-weigh-close min-width in [24,28], got ${closeMinW}`);
  assert.ok(closeMinH !== null && closeMinH >= 24 && closeMinH <= 28, `expected .tg-weigh-close min-height in [24,28], got ${closeMinH}`);

  const rationaleMatch = css.match(/\.tg-weigh-strip\s+\.tg-weigh-rationale-toggle\s*\{([^}]*)\}/);
  assert.ok(rationaleMatch, 'missing .tg-weigh-strip .tg-weigh-rationale-toggle override rule');
  const ratMinW = readPx(rationaleMatch[1]!, 'min-width');
  const ratMinH = readPx(rationaleMatch[1]!, 'min-height');
  assert.equal(ratMinW, 0, `expected .tg-weigh-rationale-toggle min-width: 0, got ${ratMinW}`);
  assert.ok(ratMinH !== null && ratMinH >= 24 && ratMinH <= 28, `expected .tg-weigh-rationale-toggle min-height in [24,28], got ${ratMinH}`);

  const authBtnMatch = css.match(/\.tg-weigh-strip\s+\.tg-weigh-authorize-btn\s*\{([^}]*)\}/);
  assert.ok(authBtnMatch, 'missing .tg-weigh-strip .tg-weigh-authorize-btn override rule');
  const authMinW = readPx(authBtnMatch[1]!, 'min-width');
  const authMinH = readPx(authBtnMatch[1]!, 'min-height');
  assert.equal(authMinW, 0, `expected .tg-weigh-authorize-btn min-width: 0, got ${authMinW}`);
  assert.ok(authMinH !== null && authMinH >= 24 && authMinH <= 30, `expected .tg-weigh-authorize-btn min-height in [24,30], got ${authMinH}`);

  // Fork weigh chip & card delete button meet 24px target size
  const forkChipMatch = css.match(/\.tg-pane\s+\.tg-fork-weigh-chip\s*\{([^}]*)\}/);
  assert.ok(forkChipMatch, 'missing .tg-pane .tg-fork-weigh-chip rule');
  assert.ok((readPx(forkChipMatch[1]!, 'min-width') ?? 0) >= 24, 'expected .tg-fork-weigh-chip min-width >= 24px');
  assert.ok((readPx(forkChipMatch[1]!, 'min-height') ?? 0) >= 24, 'expected .tg-fork-weigh-chip min-height >= 24px');

  const delMatch = css.match(/\.tg-pane\s+\.tg-delete-trigger\s*\{([^}]*)\}/);
  assert.ok(delMatch, 'missing .tg-pane .tg-delete-trigger rule');
  assert.ok((readPx(delMatch[1]!, 'width') ?? 0) >= 24, 'expected .tg-delete-trigger width >= 24px');
  assert.ok((readPx(delMatch[1]!, 'height') ?? 0) >= 24, 'expected .tg-delete-trigger height >= 24px');
  assert.ok((readPx(delMatch[1]!, 'min-width') ?? 0) >= 24, 'expected .tg-delete-trigger min-width >= 24px');
  assert.ok((readPx(delMatch[1]!, 'min-height') ?? 0) >= 24, 'expected .tg-delete-trigger min-height >= 24px');

  // Fork weigh chip has explicit emoji-free aria-label
  const cardTsx = readFileSync(new URL('./ThinkingCardNode.tsx', import.meta.url), 'utf8');
  const forkBtnMatch = cardTsx.match(/className=\{`tg-fork-weigh-chip[\s\S]*?>/);
  assert.ok(forkBtnMatch, 'missing .tg-fork-weigh-chip button in ThinkingCardNode.tsx');
  assert.match(forkBtnMatch[0], /aria-label=/, 'missing aria-label on .tg-fork-weigh-chip');
  const ariaChunk = forkBtnMatch[0].match(/aria-label=\{([\s\S]*?)\}/)?.[1] ?? '';
  assert.ok(!/[\u{2600}-\u{27BF}\u{1F300}-\u{1FAFF}]/u.test(ariaChunk), `aria-label must not contain raw emoji: ${ariaChunk}`);
});

test('BUG-20a4e0-R1-9: NodeFocusBar kind trigger never wraps or hides chevron when pod scrollbar narrows width, and timeline track reserves ring padding', () => {
  const css = readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');

  const triggerMatch = css.match(/\.tg-focus-panel\s+\.tg-focus-kind-trigger\s*\{([^}]*)\}/);
  assert.ok(triggerMatch, 'missing .tg-focus-panel .tg-focus-kind-trigger rule');
  assert.match(triggerMatch[1]!, /white-space:\s*nowrap/);
  assert.match(triggerMatch[1]!, /flex-shrink:\s*0/);

  const chevronMatch = css.match(/\.tg-focus-kind-chevron\s*\{([^}]*)\}/);
  assert.ok(chevronMatch, 'missing .tg-focus-kind-chevron rule');
  assert.match(chevronMatch[1]!, /flex-shrink:\s*0/);

  const iconMatch = css.match(/\.tg-focus-kind-trigger-icon\s*\{([^}]*)\}/);
  assert.ok(iconMatch, 'missing .tg-focus-kind-trigger-icon rule');
  assert.match(iconMatch[1]!, /flex-shrink:\s*0/);

  const lockedMatch = css.match(/\.tg-focus-kind-locked\s*\{([^}]*)\}/);
  assert.ok(lockedMatch, 'missing .tg-focus-kind-locked rule');
  assert.match(lockedMatch[1]!, /white-space:\s*nowrap/);
  assert.match(lockedMatch[1]!, /flex-shrink:\s*0/);

  const toolbarMatch = css.match(/\.tg-focus-card-toolbar\s*\{([^}]*)\}/);
  assert.ok(toolbarMatch, 'missing .tg-focus-card-toolbar rule');
  assert.match(toolbarMatch[1]!, /flex-wrap:\s*wrap/);

  const trackMatch = css.match(/\.tg-timeline-track\s*\{([^}]*)\}/);
  assert.ok(trackMatch, 'missing .tg-timeline-track rule');
  const padMatch = trackMatch[1]!.match(/padding:\s*\d+px\s+(\d+)px\s+\d+px/);
  assert.ok(padMatch && Number(padMatch[1]) >= 8, `expected .tg-timeline-track horizontal padding >= 8px, got ${padMatch?.[1]}`);

  const connectorMatch = css.match(/\.tg-ckpt-connector\s*\{([^}]*)\}/);
  assert.ok(connectorMatch, 'missing .tg-ckpt-connector rule');
  assert.match(connectorMatch[1]!, /flex-shrink:\s*0/);
});

test('BUG-20a4e0-R1-10: manual popover close/kind chips >=24px, card triggers >=26px for 98% zoom, wheel menuitem aria-label emoji-free and sticky focus moves into menu', () => {
  const css = readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const readPx = (body: string, prop: string): number | null => {
    const match = body.match(new RegExp(`(?:^|[;\\s])${prop}:\\s*(\\d+(?:\\.\\d+)?)(?:px)?(?:\\s*;|$)`));
    return match ? Number(match[1]) : null;
  };

  const closeMatch = css.match(/\.tg-pane\s+\.tg-manual-node-close\s*\{([^}]*)\}/);
  assert.ok(closeMatch, 'missing .tg-pane .tg-manual-node-close rule');
  assert.ok((readPx(closeMatch[1]!, 'width') ?? 0) >= 24, 'expected .tg-manual-node-close width >= 24px');
  assert.ok((readPx(closeMatch[1]!, 'height') ?? 0) >= 24, 'expected .tg-manual-node-close height >= 24px');
  assert.ok((readPx(closeMatch[1]!, 'min-width') ?? 0) >= 24, 'expected .tg-manual-node-close min-width >= 24px');
  assert.ok((readPx(closeMatch[1]!, 'min-height') ?? 0) >= 24, 'expected .tg-manual-node-close min-height >= 24px');

  const chipMatch = css.match(/\.tg-pane\s+\.tg-manual-kind-chip\s*\{([^}]*)\}/);
  assert.ok(chipMatch, 'missing .tg-pane .tg-manual-kind-chip rule');
  assert.ok((readPx(chipMatch[1]!, 'min-height') ?? 0) >= 24, 'expected .tg-manual-kind-chip min-height >= 24px');
  assert.ok((readPx(chipMatch[1]!, 'min-width') ?? 0) >= 24, 'expected .tg-manual-kind-chip min-width >= 24px');

  // 26px * 0.98 = 25.48px >= 24px even at 98% zoom
  for (const [sel, label] of [
    [/\.tg-pane\s+\.tg-wheel-trigger\s*\{([^}]*)\}/, '.tg-wheel-trigger'],
    [/\.tg-pane\s+\.tg-delete-trigger\s*\{([^}]*)\}/, '.tg-delete-trigger'],
  ] as const) {
    const match = css.match(sel);
    assert.ok(match, `missing ${label} rule`);
    assert.ok((readPx(match[1]!, 'width') ?? 0) >= 26, `expected ${label} width >= 26px`);
    assert.ok((readPx(match[1]!, 'height') ?? 0) >= 26, `expected ${label} height >= 26px`);
    assert.ok((readPx(match[1]!, 'min-width') ?? 0) >= 26, `expected ${label} min-width >= 26px`);
    assert.ok((readPx(match[1]!, 'min-height') ?? 0) >= 26, `expected ${label} min-height >= 26px`);
    assert.match(match[1]!, /flex-shrink:\s*0/, `expected ${label} flex-shrink: 0`);
  }

  const wheelTsx = readFileSync(new URL('./NodeActionWheel.tsx', import.meta.url), 'utf8');
  assert.ok(
    !/aria-label=\{`\$\{act\.icon\}/.test(wheelTsx) &&
      !/aria-label=\{`\$\{item\.sub\.icon\}/.test(wheelTsx),
    'wheel menuitem aria-label must not prepend raw act.icon/item.sub.icon',
  );
  assert.match(wheelTsx, /aria-label=\{formatWheelMenuAriaLabel\(act\.label\)\}/);
  assert.match(wheelTsx, /aria-label=\{formatWheelMenuAriaLabel\(item\.sub\.label,\s*item\.sub\.caption\)\}/);
  assert.match(wheelTsx, /hubRef\.current\?\.focus\(\{\s*preventScroll:\s*true\s*\}\)/);
});

test('BUG-20a4e0-R1-11: left pod cell toolbar stays single-row compact at 400px and cell stack fades/hints on overflow', () => {
  const css = readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');

  const toolbarMatch = css.match(/\.tg-cell-toolbar\s*\{([^}]*)\}/);
  assert.ok(toolbarMatch, 'missing .tg-cell-toolbar rule');
  const toolbarPadMatch = toolbarMatch[1]!.match(/padding:\s*\d+px\s+(\d+)px/);
  assert.ok(toolbarPadMatch && Number(toolbarPadMatch[1]) <= 8, `expected .tg-cell-toolbar horizontal padding <= 8px, got ${toolbarPadMatch?.[1]}`);

  const leftRightMatch = css.match(/\.tg-cell-toolbar-left,\s*\.tg-cell-toolbar-right\s*\{([^}]*)\}/);
  assert.ok(leftRightMatch, 'missing .tg-cell-toolbar-left/.tg-cell-toolbar-right rule');
  assert.match(leftRightMatch[1]!, /flex-wrap:\s*nowrap/);

  const segBtnMatch = css.match(/\.tg-cell-seg button\s*\{([^}]*)\}/);
  assert.ok(segBtnMatch, 'missing .tg-cell-seg button rule');
  const segPadMatch = segBtnMatch[1]!.match(/padding:\s*\d+px\s+(\d+)px/);
  assert.ok(segPadMatch && Number(segPadMatch[1]) <= 7, `expected .tg-cell-seg button horizontal padding <= 7px, got ${segPadMatch?.[1]}`);

  const toolBtnMatch = css.match(/\.tg-cell-tool-btn\s*\{([^}]*)\}/);
  assert.ok(toolBtnMatch, 'missing .tg-cell-tool-btn rule');
  const toolPadMatch = toolBtnMatch[1]!.match(/padding:\s*\d+px\s+(\d+)px/);
  assert.ok(toolPadMatch && Number(toolPadMatch[1]) <= 6, `expected .tg-cell-tool-btn horizontal padding <= 6px, got ${toolPadMatch?.[1]}`);

  assert.match(css, /\.tg-cell-stack-shell\s*\{[^}]*position:\s*relative[^}]*min-height:\s*0/s);
  assert.match(css, /\.tg-cell-stack\[data-overflow-bottom='true'\]\s*\{[^}]*mask-image:\s*linear-gradient/s);
  assert.match(css, /\.tg-cell-stack\[data-overflow-top='true'\]\s*\{[^}]*mask-image:\s*linear-gradient/s);
  assert.match(css, /\.tg-cell-stack::-webkit-scrollbar-thumb/);
  const hintMatch = css.match(/\.tg-cell-stack-scroll-hint\s*\{([^}]*)\}/);
  assert.ok(hintMatch, 'missing .tg-cell-stack-scroll-hint rule');
  assert.match(hintMatch[1]!, /pointer-events:\s*none/);
  assert.ok(!/backdrop-filter/.test(hintMatch[1]!), 'scroll hint must not nest backdrop-filter inside floating pod');

  const cellListTsx = readFileSync(new URL('../writing/ThinkingCellList.tsx', import.meta.url), 'utf8');
  assert.match(cellListTsx, /computeScrollEdgeState/);
  assert.match(cellListTsx, /className="tg-cell-stack-shell"/);
  assert.match(cellListTsx, /data-overflow-top=/);
  assert.match(cellListTsx, /data-overflow-bottom=/);
  assert.match(cellListTsx, /tg-cell-stack-scroll-hint/);
});

test('card header keeps tag and external-ref badge aligned without right-floating staircase wrap', () => {
  const css = readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const cardTsx = readFileSync(new URL('./ThinkingCardNode.tsx', import.meta.url), 'utf8');

  // 1. Header outer row stays nowrap so right-corner action tools never drop to a staircase second row
  const headerMatch = css.match(/(?:^|\n)\.tg-card-header\s*\{([^}]*)\}/);
  assert.ok(headerMatch, 'missing .tg-card-header rule');
  assert.match(headerMatch[1]!, /flex-wrap:\s*nowrap/, 'expected .tg-card-header flex-wrap: nowrap');

  // 2. Left main group wraps cleanly left-aligned when extra badges appear, never floats to right
  const headerMainMatch = css.match(/(?:^|\n)\.tg-card-header-main\s*\{([^}]*)\}/);
  assert.ok(headerMainMatch, 'missing .tg-card-header-main rule');
  assert.match(headerMainMatch[1]!, /flex-wrap:\s*wrap/, 'expected .tg-card-header-main flex-wrap: wrap');
  assert.match(headerMainMatch[1]!, /min-width:\s*0/, 'expected .tg-card-header-main min-width: 0');

  // 3. Kind badge can shrink cleanly on ultra-long tags instead of breaking header alignment
  const kindMatch = css.match(/(?:^|\n)\.tg-card-kind\s*\{([^}]*)\}/);
  assert.ok(kindMatch, 'missing .tg-card-kind rule');
  assert.ok(
    !/flex-shrink:\s*0/.test(kindMatch[1]!),
    'expected .tg-card-kind not to lock flex-shrink: 0 so ellipsis works when space is tight',
  );

  // 4. Right tools container stays single-row pinned to top-right and only holds corner action triggers
  const toolsMatch = css.match(/(?:^|\n)\.tg-card-tools\s*\{([^}]*)\}/);
  assert.ok(toolsMatch, 'missing .tg-card-tools rule');
  assert.match(toolsMatch[1]!, /flex-wrap:\s*nowrap/, 'expected .tg-card-tools flex-wrap: nowrap');
  assert.match(toolsMatch[1]!, /flex-shrink:\s*0/, 'expected .tg-card-tools flex-shrink: 0');

  // 5. External reference chip renders inside .tg-card-header-main alongside .tg-card-kind (not trapped inside .tg-card-tools)
  const mainSlotMatch = cardTsx.match(/className="tg-card-header-main">([\s\S]*?)<\/div>\s*(?:\{hasHeaderActions|<div className="tg-card-tools")/);
  assert.ok(mainSlotMatch, 'expected .tg-card-header-main wrapping tag + metadata chips in ThinkingCardNode.tsx');
  assert.match(mainSlotMatch[1]!, /tg-card-kind/, 'expected .tg-card-kind inside .tg-card-header-main');
  assert.match(mainSlotMatch[1]!, /tg-external-fence-chip/, 'expected .tg-external-fence-chip inside .tg-card-header-main');
});

test('card expand toggle renders above attached reference links and ref chips avoid global 44px button bloat', () => {
  const css = readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const cardTsx = readFileSync(new URL('./ThinkingCardNode.tsx', import.meta.url), 'utf8');

  const expandIdx = cardTsx.indexOf('className="tg-card-expand-row"');
  const refBadgesIdx = cardTsx.indexOf('className="tg-card-ref-badges"');
  assert.ok(expandIdx > 0 && refBadgesIdx > 0, 'missing .tg-card-expand-row or .tg-card-ref-badges in ThinkingCardNode.tsx');
  assert.ok(
    expandIdx < refBadgesIdx,
    'expected .tg-card-expand-row to render before .tg-card-ref-badges so reference links stay in the footer below expand toggle',
  );

  const chipMatch = css.match(/\.tg-pane\s+\.tg-card-ref-chip\s*\{([^}]*)\}/);
  assert.ok(chipMatch, 'missing .tg-pane .tg-card-ref-chip rule to override global 44px button min-height');
  const minHMatch = chipMatch[1]!.match(/min-height:\s*(\d+)px/);
  assert.ok(minHMatch && Number(minHMatch[1]) >= 24 && Number(minHMatch[1]) <= 28, `expected .tg-card-ref-chip min-height in [24, 28]px, got ${minHMatch?.[1]}`);
  assert.match(chipMatch[1]!, /text-align:\s*left/);
  assert.match(chipMatch[1]!, /text-overflow:\s*ellipsis/);
});
