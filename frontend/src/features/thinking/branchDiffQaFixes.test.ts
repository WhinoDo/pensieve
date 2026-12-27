import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import { computeCheckpointGraphDiff } from './checkpointBranches.ts';
import type { ThinkingGraphState } from './types.ts';
import { buildCellNodeIndex, computeCellSpans, type ThinkingCell } from '../writing/thinkingCells.ts';

function extractDeclarationsForSelector(css: string, selectorRegex: RegExp): string[] {
  const uncommented = css.replace(/\/\*[\s\S]*?\*\//g, '');
  const bodies: string[] = [];
  const blockRegex = /([^{}]+)\{([^{}]*)\}/g;
  let match: RegExpExecArray | null;
  while ((match = blockRegex.exec(uncommented)) !== null) {
    const selector = match[1]!.trim();
    if (selectorRegex.test(selector)) {
      bodies.push(match[2]!);
    }
  }
  return bodies;
}

function readDeclarationPx(bodies: readonly string[], prop: string): number | null {
  const re = new RegExp(`\\b${prop}\\s*:\\s*(0|[0-9.]+px)(?:\\s|;|!|$)`);
  for (let i = bodies.length - 1; i >= 0; i -= 1) {
    const m = re.exec(bodies[i]!);
    if (m) return Number(m[1]!.replace(/px$/, ''));
  }
  return null;
}

test('BUG-20a4e0-R2-1: BranchDiffHud avoids left floating pod via --tg-safe-left and WritePage folds measured top chrome height into safeViewportInsets.top', () => {
  const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const writePage = fs.readFileSync(new URL('../writing/WritePage.tsx', import.meta.url), 'utf8');

  // 1) 全屏画布下 BranchDiffHud 必须按 --tg-safe-left / --tg-safe-right 收缩左右边距，避免被居左悬浮写作舱或右侧抽屉遮挡
  const hudFullscreenBlocks = extractDeclarationsForSelector(
    css,
    /^\.tg-pane--fullscreen\s+\.tg-branch-diff-hud$/,
  );
  assert.ok(hudFullscreenBlocks.length > 0, 'expected .tg-pane--fullscreen .tg-branch-diff-hud rule');
  assert.ok(
    hudFullscreenBlocks.some((body) => /margin-left\s*:[\s\S]*--tg-safe-left/.test(body) || /margin\s*:[\s\S]*--tg-safe-left/.test(body)),
    'expected .tg-pane--fullscreen .tg-branch-diff-hud to reserve left space using --tg-safe-left',
  );
  assert.ok(
    hudFullscreenBlocks.some((body) => /margin-right\s*:[\s\S]*--tg-safe-right/.test(body) || /margin\s*:[\s\S]*--tg-safe-right/.test(body)),
    'expected .tg-pane--fullscreen .tg-branch-diff-hud to reserve right space using --tg-safe-right',
  );

  // 2) WritePage 的 effectiveSafeInsets.top 必须计入实测的 .tg-top-chrome 底边（railTopPx），防止收起左舱后 BranchDiffHud 仍压住根节点 n1
  assert.match(
    writePage,
    /effectiveSafeInsets\s*=\s*useMemo<ViewportSafeInsets>\(\(\)\s*=>\s*\{[\s\S]*?railTopPx[\s\S]*?top\s*:/,
    'expected effectiveSafeInsets to derive top from measured railTopPx so fitView clears BranchDiffHud',
  );
  assert.match(
    writePage,
    /setRailTopPx[\s\S]*?\},\s*\[[^\]]*comparePair[^\]]*\]\);/,
    'expected .tg-top-chrome ResizeObserver effect to re-run when comparePair toggles',
  );
  assert.match(
    writePage,
    /if\s*\(\s*comparePair\s*&&\s*railTopPx\s*!==\s*null\s*\)\s*\{[\s\S]*?setDiffAutoFitNonce/,
    'expected WritePage to refit canvas once measured railTopPx updates during active comparePair',
  );
});

test('BUG-20a4e0-R2-2: comparePair locks editor readOnly in both cell/full modes and keeps left cell badges bound to active editorGraph', () => {
  const writePage = fs.readFileSync(new URL('../writing/WritePage.tsx', import.meta.url), 'utf8');
  const cellList = fs.readFileSync(new URL('../writing/ThinkingCellList.tsx', import.meta.url), 'utf8');

  // 行为复现：main 第 5 格绑定 n5，第 6 格无卡；branch-2 在第 6 格偏移范围新增 n6。
  // 用 mergedGraph 建索引会误把 n6 挂到 main 第 6 格，而用 active editorGraph（main）建索引则保持第 5 格 1 卡、第 6 格 0 卡。
  const cells: ThinkingCell[] = [
    { id: 'c1', text: '议题：检索方案选型' },
    { id: 'c2', text: '收敛约束：12GB 冷启动不超过 3 秒' },
    { id: 'c3', text: '未打点草稿：还需验证索引构建耗时与内存峰值' },
  ];
  const spans = computeCellSpans(cells);
  const c2 = spans[1]!;
  const c3 = spans[2]!;
  const mainGraph: ThinkingGraphState = {
    nodes: [
      {
        id: 'n1',
        kind: 'issue',
        label: '检索方案选型',
        parent_id: null,
        evidence: { start: spans[0]!.cpStart, end: spans[0]!.cpEnd, quote: spans[0]!.text },
      },
      {
        id: 'n5',
        kind: 'conclusion',
        label: '冷启动约束',
        parent_id: 'n1',
        evidence: { start: c2.cpStart, end: c2.cpEnd, quote: c2.text },
      },
    ],
    edges: [{ id: 'e1', from: 'n1', to: 'n5', relation: '收敛' }],
  };
  const branch2Graph: ThinkingGraphState = {
    nodes: [
      mainGraph.nodes[0]!,
      {
        id: 'n6',
        kind: 'option',
        label: '方案 C：Tantivy',
        parent_id: 'n1',
        evidence: { start: c3.cpStart, end: c3.cpEnd, quote: c3.text },
      },
    ],
    edges: [{ id: 'e2', from: 'n1', to: 'n6', relation: '候选' }],
  };
  const diff = computeCheckpointGraphDiff(mainGraph, branch2Graph);
  const mergedIndex = buildCellNodeIndex(diff.mergedGraph, spans, new Map());
  assert.ok(
    (mergedIndex.nodeIdsByCellId.get('c3')?.length ?? 0) > 0,
    'sanity check: merged diff graph leaks branch-2 node into main cell c3',
  );
  const activeIndex = buildCellNodeIndex(mainGraph, spans, new Map());
  assert.deepEqual(activeIndex.nodeIdsByCellId.get('c2'), ['n5']);
  assert.deepEqual(activeIndex.nodeIdsByCellId.get('c3') ?? [], []);

  // 源码契约：WritePage 必须区分画布渲染用 displayedGraph 与左舱索引/高亮用 editorGraph
  assert.match(
    writePage,
    /const\s+isEditorReadOnly\s*=\s*Boolean\(scrubCkpt\)\s*\|\|\s*isComparingBranches\s*;/,
    'expected isEditorReadOnly to cover both scrubCkpt and comparePair',
  );
  assert.match(
    writePage,
    /const\s+editorGraph\s*=\s*scrubCkpt\s*&&\s*!scrubCkpt\.summary_only\s*\?\s*scrubCkpt\.graph\s*:\s*thinking\.graph\s*;/,
    'expected editorGraph to exclude branchDiffResult.mergedGraph',
  );
  assert.match(
    writePage,
    /buildCellNodeIndex\(\s*editorGraph\s*,\s*displayedCellSpans\s*,\s*thinking\.cellOwnerMap\s*\)/,
    'expected nodeIdsByCellId to be built from editorGraph instead of displayedGraph',
  );
  assert.match(
    writePage,
    /displayedNodesById\s*=\s*useMemo\(\s*\(\)\s*=>\s*new Map\(editorGraph\.nodes\.map/,
    'expected displayedNodesById to read from editorGraph',
  );
  assert.match(
    writePage,
    /<ThinkingCellList[\s\S]*?readOnly=\{isEditorReadOnly\s*\|\|\s*boardMissing\}/,
    'expected ThinkingCellList to lock readOnly during comparePair',
  );
  assert.match(
    writePage,
    /id="diary-body"[\s\S]*?readOnly=\{isEditorReadOnly\s*\|\|\s*boardMissing\}/,
    'expected full-text textarea to lock readOnly during comparePair',
  );
  assert.match(
    writePage,
    /const\s+handleCellChange\s*=\s*useCallback\([\s\S]*?if\s*\(\s*scrubCkpt\s*\|\|\s*comparePair\s*\)\s*return;/,
    'expected handleCellChange to ignore edits during comparePair',
  );
  assert.match(
    writePage,
    /async\s+function\s+submit\(\)\s*\{[\s\S]*?if\s*\(\s*!ready\s*\|\|\s*submitting\s*\|\|\s*scrubCkpt\s*\|\|\s*comparePair\s*\)\s*return;/,
    'expected submit() to bail out during comparePair',
  );
  assert.match(
    cellList,
    /readOnlyRef\.current/,
    'expected ThinkingCellList keyboard handler to block mutating/syncing shortcuts while readOnly',
  );
});

test('BUG-20a4e0-R2-3: BranchDiffHud compact buttons and archived compare/restore buttons reset global 44px min-size and align at >=24px height', () => {
  const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');

  const compactSelectors: Array<{ label: string; regex: RegExp; minH: number }> = [
    { label: '.tg-branch-diff-swap-btn', regex: /^\.tg-branch-diff-swap-btn$/, minH: 24 },
    { label: '.tg-branch-diff-pill', regex: /^\.tg-branch-diff-pill$/, minH: 24 },
    { label: '.tg-branch-diff-step-btn', regex: /^\.tg-branch-diff-step-btn$/, minH: 24 },
    {
      label: '.tg-branch-diff-cherry/restore/close',
      regex: /\.tg-branch-diff-close-btn$/,
      minH: 24,
    },
    { label: '.tg-archived-compare-btn', regex: /^\.tg-archived-compare-btn$/, minH: 24 },
    { label: '.tg-pane .tg-archived-restore-btn', regex: /^\.tg-pane\s+\.tg-archived-restore-btn$/, minH: 24 },
  ];

  for (const spec of compactSelectors) {
    const blocks = extractDeclarationsForSelector(css, spec.regex);
    assert.ok(blocks.length > 0, `expected CSS rule for ${spec.label}`);
    const minHeight = readDeclarationPx(blocks, 'min-height');
    const minWidth = readDeclarationPx(blocks, 'min-width');
    assert.ok(
      minHeight !== null && minHeight >= spec.minH && minHeight <= 32,
      `expected ${spec.label} min-height in [${spec.minH}, 32]px, got ${String(minHeight)}`,
    );
    assert.ok(
      minWidth !== null && minWidth <= 32,
      `expected ${spec.label} to override global min-width: 44px with <= 32px, got ${String(minWidth)}`,
    );
  }

  const compareMinH = readDeclarationPx(
    extractDeclarationsForSelector(css, /^\.tg-archived-compare-btn$/),
    'min-height',
  );
  const restoreMinH = readDeclarationPx(
    extractDeclarationsForSelector(css, /^\.tg-pane\s+\.tg-archived-restore-btn$/),
    'min-height',
  );
  assert.equal(
    compareMinH,
    restoreMinH,
    `expected archived compare button (${String(compareMinH)}px) and restore button (${String(restoreMinH)}px) to share identical min-height`,
  );
});

test('BUG-20a4e0-R2-4: cherry-pick reuses target node ID when absent, advances comparePair base to HEAD, clears empty filter, and renders adopted notice', () => {
  const writePage = fs.readFileSync(new URL('../writing/WritePage.tsx', import.meta.url), 'utf8');
  const session = fs.readFileSync(new URL('./useThinkingSession.ts', import.meta.url), 'utf8');
  const hud = fs.readFileSync(new URL('./BranchDiffHud.tsx', import.meta.url), 'utf8');

  // 1) 行为验证：按 target 节点 ID 并入主线 #3 后重算 diff，n7 立即转为 unchanged 且不冒出伪 −基线独有
  const root: ThinkingGraphState['nodes'][number] = {
    id: 'n1',
    kind: 'issue',
    label: '本地知识库检索方案选型',
    parent_id: null,
  };
  const mainV2: ThinkingGraphState = {
    nodes: [
      root,
      { id: 'n6', kind: 'option', label: '方案 C：Tantivy + 稀疏向量', parent_id: 'n1' },
    ],
    edges: [{ id: 'e_n1_n6', from: 'n1', to: 'n6', relation: '' }],
  };
  const archivedBranch: ThinkingGraphState = {
    nodes: [
      root,
      { id: 'n6', kind: 'conclusion', label: '优先方案 A：SQLite FTS5 + BM25', parent_id: 'n1' },
      { id: 'n7', kind: 'conclusion', label: '优先方案 A：SQLite FTS5 + BM25', parent_id: 'n1' },
    ],
    edges: [
      { id: 'e_n1_n6', from: 'n1', to: 'n6', relation: '' },
      { id: 'e_n1_n7', from: 'n1', to: 'n7', relation: '' },
    ],
  };

  const beforeDiff = computeCheckpointGraphDiff(mainV2, archivedBranch);
  assert.equal(beforeDiff.counts.added, 1);
  assert.equal(beforeDiff.counts.modified, 1);
  assert.equal(beforeDiff.counts.removed, 0);
  assert.equal(beforeDiff.diffByNodeId.get('n7')?.status, 'added');

  const mainV3WithAdoptedId: ThinkingGraphState = {
    nodes: [
      ...mainV2.nodes,
      {
        id: 'n7',
        kind: 'conclusion',
        label: '优先方案 A：SQLite FTS5 + BM25',
        parent_id: 'n1',
        origin: 'node_input',
        stage: 'committed',
      },
    ],
    edges: [
      ...mainV2.edges,
      { id: 'e_n1_n7', from: 'n1', to: 'n7', relation: '分支采纳', edge_kind: 'tree' },
    ],
  };
  const afterDiff = computeCheckpointGraphDiff(mainV3WithAdoptedId, archivedBranch);
  assert.equal(afterDiff.counts.added, 0);
  assert.equal(afterDiff.counts.removed, 0);
  assert.equal(afterDiff.counts.modified, 1);
  assert.equal(afterDiff.diffByNodeId.get('n7')?.status, 'unchanged');

  // 2) 源码契约：addManualChildNode 支持 preferredNodeId（仅在不存在时复用）并同步 activeCkptRef
  assert.match(
    session,
    /preferredNodeId\?:\s*string;/,
    'expected addManualChildNode options to accept optional preferredNodeId',
  );
  assert.match(
    session,
    /const\s+preferredId\s*=\s*options\.preferredNodeId\?\.trim\(\);[\s\S]*?!graphRef\.current\.nodes\.some\(\(n\)\s*=>\s*n\.id\s*===\s*preferredId\)/,
    'expected addManualChildNode to reuse preferredNodeId only when absent in current graph',
  );
  assert.match(
    session,
    /const\s+created\s*=\s*await\s+saveManualCheckpoint\([\s\S]*?activeCkptRef\.current\s*=\s*created\.ckpt_id;/,
    'expected addManualChildNode to sync activeCkptRef.current immediately after checkpoint save',
  );

  // 3) 源码契约：handleCherryPickSelectedDiffNode 复用目标 ID、推进基线至 HEAD、保留防重入锁、显示已并入提示并清理归零筛选
  assert.match(
    writePage,
    /preferredNodeId:\s*selectedGraphNode\.id/,
    'expected handleCherryPickSelectedDiffNode to pass preferredNodeId: selectedGraphNode.id',
  );
  assert.match(
    writePage,
    /baseCkptId:\s*'HEAD'/,
    'expected handleCherryPickSelectedDiffNode to advance active comparePair baseCkptId to HEAD',
  );
  assert.match(
    writePage,
    /cherryPickingRef\.current/,
    'expected handleCherryPickSelectedDiffNode to guard against double-click races',
  );
  assert.match(
    writePage,
    /if\s*\(\s*!branchDiffResult\s*\|\|\s*diffFilter\s*===\s*'all'\s*\)\s*return;\s*if\s*\(\s*branchDiffResult\.counts\[diffFilter\]\s*===\s*0\s*\)/,
    'expected WritePage to reset diffFilter to all when the active filter count drops to 0',
  );
  assert.match(
    hud,
    /statusNotice\?:\s*string\s*\|\s*null;/,
    'expected BranchDiffHud to support statusNotice prop for cherry-pick confirmation',
  );
  assert.match(
    hud,
    /tg-branch-diff-adopted-notice/,
    'expected BranchDiffHud to render adopted notice badge when statusNotice is present',
  );
});

test('BUG-20a4e0-R2-7: FloatingEditorPod wordCount tracks displayedText during scrub preview and WritePage reserves scrub-live-bar clearance with auto-fit', () => {
  const writePage = fs.readFileSync(new URL('../writing/WritePage.tsx', import.meta.url), 'utf8');

  assert.match(
    writePage,
    /const\s+wordCount\s*=\s*useMemo\(\(\)\s*=>\s*countDisplayWords\(displayedText\),\s*\[displayedText\]\);/,
    'expected WritePage wordCount to derive from displayedText rather than active text during scrub preview',
  );
  assert.match(
    writePage,
    /querySelector<HTMLElement>\('\.tg-scrub-live-bar'\)/,
    'expected WritePage to measure .tg-scrub-live-bar bottom edge for safe top inset clearance',
  );
  assert.match(
    writePage,
    /scrubBarBottomPx[\s\S]*?effectiveSafeInsets\s*=\s*useMemo<ViewportSafeInsets>\(\(\)\s*=>\s*\{[\s\S]*?scrubBarBottomPx/,
    'expected effectiveSafeInsets to incorporate measured scrubBarBottomPx',
  );
  assert.match(
    writePage,
    /fitViewNonce=\{thinking\.fitViewNonce\s*\+\s*dockFitNonce\s*\+\s*diffAutoFitNonce\s*\+\s*scrubAutoFitNonce\}/,
    'expected WritePage to trigger canvas fit-all via scrubAutoFitNonce during bidirectional scrub preview',
  );
  assert.match(
    writePage,
    /const\s+hydratedScrubCkptId\s*=\s*scrubCkpt\s*&&\s*!scrubCkpt\.summary_only\s*\?\s*scrubCkpt\.ckpt_id\s*:\s*null;[\s\S]*?setScrubAutoFitNonce/,
    'expected WritePage to bump scrubAutoFitNonce when hydrated scrub checkpoint changes',
  );
});

test('BUG-20a4e0-R2-8: archived branch delta tags use CSS ellipsis instead of hard slice truncation and .tg-archived-groups exposes overflow scroll fade cue', () => {
  const timeline = fs.readFileSync(new URL('./CheckpointTimeline.tsx', import.meta.url), 'utf8');
  const branchGraph = fs.readFileSync(new URL('./CheckpointBranchGraph.tsx', import.meta.url), 'utf8');
  const css = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');

  assert.doesNotMatch(
    timeline,
    /node\.label\.slice\(0,\s*24\)|\(ref\.title\s*\|\|\s*ref\.ref_id\)\.slice\(0,\s*22\)/,
    'expected CheckpointTimeline renderDeltaBadges not to hard-slice badge labels without ellipsis',
  );
  assert.doesNotMatch(
    branchGraph,
    /node\.label\.slice\(0,\s*18\)/,
    'expected CheckpointBranchGraph inspector tag not to hard-slice node labels without ellipsis',
  );

  const tagBlocks = extractDeclarationsForSelector(
    css,
    /^\.tg-archived-tags\s+\.tg-archived-tag$/,
  );
  assert.ok(tagBlocks.length > 0, 'expected CSS rule for .tg-archived-tags .tg-archived-tag');
  assert.ok(
    tagBlocks.some((body) => /text-overflow\s*:\s*ellipsis/.test(body) && /overflow\s*:\s*hidden/.test(body)),
    'expected .tg-archived-tags .tg-archived-tag to truncate with CSS text-overflow: ellipsis',
  );

  assert.match(timeline, /computeScrollEdgeState/, 'expected CheckpointTimeline to reuse computeScrollEdgeState');
  assert.match(
    timeline,
    /data-overflow-bottom=\{archivedScrollEdges\.hasBottomOverflow\s*\?\s*'true'\s*:\s*'false'\}/,
    'expected .tg-archived-groups to expose data-overflow-bottom attribute',
  );
  assert.match(
    css,
    /\.tg-archived-groups\[data-overflow-bottom='true'\]\s*\{[^}]*mask-image:\s*linear-gradient/s,
    'expected .tg-archived-groups bottom overflow fade mask CSS',
  );
  assert.match(
    css,
    /\.tg-archived-groups\[data-overflow-top='true'\]\s*\{[^}]*mask-image:\s*linear-gradient/s,
    'expected .tg-archived-groups top overflow fade mask CSS',
  );
});

test('BUG-20a4e0-R2-9: archived capsule, small segmented view switcher buttons, and restore button meet >=24px target height', () => {
  const tgCss = fs.readFileSync(new URL('./thinking-graph.css', import.meta.url), 'utf8');
  const wsCss = fs.readFileSync(new URL('../../ui/workspace.css', import.meta.url), 'utf8');

  const tgTargets: Array<{ label: string; regex: RegExp }> = [
    { label: '.tg-pane .tg-archived-capsule', regex: /^\.tg-pane\s+\.tg-archived-capsule$/ },
    { label: '.tg-pane .tg-archived-restore-btn', regex: /^\.tg-pane\s+\.tg-archived-restore-btn$/ },
  ];
  for (const spec of tgTargets) {
    const blocks = extractDeclarationsForSelector(tgCss, spec.regex);
    assert.ok(blocks.length > 0, `expected CSS rule for ${spec.label}`);
    const minH = readDeclarationPx(blocks, 'min-height');
    assert.ok(minH !== null && minH >= 24, `expected ${spec.label} min-height >= 24px, got ${String(minH)}`);
  }

  const segBlocks = extractDeclarationsForSelector(
    wsCss,
    /^\.app-layout\s+\.ps-segmented--sm\s+\.ps-segmented-btn$/,
  );
  assert.ok(segBlocks.length > 0, 'expected CSS rule for .app-layout .ps-segmented--sm .ps-segmented-btn');
  const segMinH = readDeclarationPx(segBlocks, 'min-height');
  assert.ok(
    segMinH !== null && segMinH >= 24,
    `expected .ps-segmented--sm .ps-segmented-btn min-height >= 24px, got ${String(segMinH)}`,
  );
});
