import { DEV_STATUS_META, type ThinkingGraphState, type ThinkingNode } from '../features/thinking/types.ts';
import { extractNodeSourceAnchors, type SourceAnchor } from './sourceRefs.ts';

export type DevBriefMode = 'root_cause' | 'anti_pitfall_impl' | 'verification';

export const DEV_BRIEF_MODE_META: Record<
  DevBriefMode,
  { label: string; icon: string; subtitle: string }
> = {
  root_cause: {
    label: '根因排障',
    icon: '🩺',
    subtitle: '携带故障现象、上游因果链与可疑 file:line 锚点交给 Agent 深挖根因',
  },
  anti_pitfall_impl: {
    label: '防坑实现',
    icon: '🛠️',
    subtitle: '锁定架构执行脉络、数学不变量与已知 🕳️ 踩坑护栏，防止改代码重蹈覆辙',
  },
  verification: {
    label: '验收清单',
    icon: '✅',
    subtitle: '汇总未闭环卡点、修复行动项与关联文件锚点，生成可逐项勾选的回归清单',
  },
};

export interface DevNodeWithAnchors {
  node: ThinkingNode;
  anchors: SourceAnchor[];
}

export interface DevProgressSummary {
  totalCommitted: number;
  resolvedCount: number;
  blockerCount: number;
  pitfallCount: number;
  completionPercent: number;
}

export interface BoardDevLogicAnalysis {
  boardTitle: string;
  progress: DevProgressSummary;
  orderedBlockers: ThinkingNode[];
  focusNode: ThinkingNode | null;
  causalChain: DevNodeWithAnchors[];
  branchPitfalls: DevNodeWithAnchors[];
  actionSteps: DevNodeWithAnchors[];
  formulas: ThinkingNode[];
}

export function isUnresolvedBlockerNode(node: ThinkingNode): boolean {
  if (node.stage === 'candidate') return false;
  if (node.dev_status === 'open' || node.dev_status === 'investigating') return true;
  if (node.kind === 'ghost_question') return true;
  if (
    node.kind === 'issue' &&
    node.dev_status !== 'located' &&
    node.dev_status !== 'verified' &&
    node.dev_status !== 'pitfall'
  ) {
    return true;
  }
  return false;
}

function isResolvedDevNode(node: ThinkingNode): boolean {
  if (node.stage === 'candidate') return false;
  if (node.dev_status === 'verified' || node.dev_status === 'located') return true;
  if (!node.dev_status && (node.kind === 'conclusion' || node.kind === 'formula')) return true;
  return false;
}

function isPitfallGuardrailNode(node: ThinkingNode): boolean {
  return node.dev_status === 'pitfall' || node.kind === 'con';
}

/**
 * 在下一个待解卡点之间循环跳转（按树状深度优先顺序稳定轮转）。
 */
export function pickNextBlockerId(
  orderedBlockers: ReadonlyArray<ThinkingNode>,
  currentSelectedId: string | null,
): string | null {
  if (orderedBlockers.length === 0) return null;
  if (!currentSelectedId) return orderedBlockers[0]?.id ?? null;
  const idx = orderedBlockers.findIndex((n) => n.id === currentSelectedId);
  if (idx < 0) return orderedBlockers[0]?.id ?? null;
  const next = orderedBlockers[(idx + 1) % orderedBlockers.length];
  return next?.id ?? null;
}

/**
 * 零模型提取当前画板的开发执行脉络、上游因果路径、分支踩坑护栏与待解卡点进度。
 */
export function analyzeBoardDevLogic(
  graph: ThinkingGraphState,
  selectedNodeId: string | null,
  boardTitle: string,
): BoardDevLogicAnalysis {
  const byId = new Map<string, ThinkingNode>(graph.nodes.map((n) => [n.id, n]));
  const childrenMap = new Map<string | null, ThinkingNode[]>();
  for (const n of graph.nodes) {
    const pid = n.parent_id && byId.has(n.parent_id) ? n.parent_id : null;
    const bucket = childrenMap.get(pid);
    if (bucket) bucket.push(n);
    else childrenMap.set(pid, [n]);
  }

  // 深度优先稳定遍历，避免父指针环导致死循环
  const dfsOrdered: ThinkingNode[] = [];
  const visited = new Set<string>();
  const walk = (pid: string | null) => {
    for (const child of childrenMap.get(pid) ?? []) {
      if (visited.has(child.id)) continue;
      visited.add(child.id);
      dfsOrdered.push(child);
      walk(child.id);
    }
  };
  walk(null);
  for (const orphan of graph.nodes) {
    if (!visited.has(orphan.id)) {
      visited.add(orphan.id);
      dfsOrdered.push(orphan);
    }
  }

  const committedNodes = dfsOrdered.filter((n) => n.stage !== 'candidate');
  const orderedBlockers = committedNodes.filter(isUnresolvedBlockerNode);
  const resolvedCount = committedNodes.filter(isResolvedDevNode).length;
  const pitfallNodesAll = dfsOrdered.filter(isPitfallGuardrailNode);

  const actionableDenom = resolvedCount + orderedBlockers.length;
  const completionPercent =
    actionableDenom > 0
      ? Math.round((resolvedCount / actionableDenom) * 100)
      : committedNodes.length > 0
        ? 100
        : 0;

  const focusNode =
    (selectedNodeId ? byId.get(selectedNodeId) : undefined) ??
    orderedBlockers[0] ??
    committedNodes[0] ??
    dfsOrdered[0] ??
    null;

  // 向上回溯根到焦点的完整因果链
  const chainNodesRev: ThinkingNode[] = [];
  const chainIds = new Set<string>();
  let cursor: ThinkingNode | undefined = focusNode ?? undefined;
  while (cursor && !chainIds.has(cursor.id)) {
    chainIds.add(cursor.id);
    chainNodesRev.push(cursor);
    cursor = cursor.parent_id ? byId.get(cursor.parent_id) : undefined;
  }
  const causalChain: DevNodeWithAnchors[] = chainNodesRev.reverse().map((node) => ({
    node,
    anchors: extractNodeSourceAnchors(node),
  }));

  // 收集当前焦点子树 ID，以便聚合沿途祖先旁侧与当前子树下的所有踩坑护栏与行动项
  const focusSubtreeIds = new Set<string>();
  if (focusNode) {
    const collectSub = (nid: string) => {
      if (focusSubtreeIds.has(nid)) return;
      focusSubtreeIds.add(nid);
      for (const ch of childrenMap.get(nid) ?? []) {
        collectSub(ch.id);
      }
    };
    collectSub(focusNode.id);
  }

  const relatedBranchPitfalls = pitfallNodesAll.filter(
    (p) =>
      chainIds.has(p.id) ||
      focusSubtreeIds.has(p.id) ||
      (p.parent_id !== null && chainIds.has(p.parent_id)),
  );
  const effectivePitfalls =
    relatedBranchPitfalls.length > 0 ? relatedBranchPitfalls : pitfallNodesAll;

  const branchPitfalls: DevNodeWithAnchors[] = effectivePitfalls.slice(0, 6).map((node) => ({
    node,
    anchors: extractNodeSourceAnchors(node),
  }));

  const rawActions = committedNodes.filter(
    (n) =>
      n.kind === 'action' ||
      n.kind === 'conclusion' ||
      n.dev_status === 'located' ||
      n.dev_status === 'verified',
  );
  const scopedActions = rawActions.filter(
    (n) => chainIds.has(n.id) || focusSubtreeIds.has(n.id) || (n.parent_id !== null && chainIds.has(n.parent_id)),
  );
  const actionSteps: DevNodeWithAnchors[] = (
    scopedActions.length > 0 ? scopedActions : rawActions
  )
    .slice(0, 6)
    .map((node) => ({
      node,
      anchors: extractNodeSourceAnchors(node),
    }));

  const formulas = committedNodes.filter(
    (n) => n.kind === 'formula' || Boolean(n.latex && n.latex.trim()),
  );

  return {
    boardTitle: boardTitle.trim() || '开发思考画板',
    progress: {
      totalCommitted: committedNodes.length,
      resolvedCount,
      blockerCount: orderedBlockers.length,
      pitfallCount: pitfallNodesAll.length,
      completionPercent,
    },
    orderedBlockers,
    focusNode,
    causalChain,
    branchPitfalls,
    actionSteps,
    formulas,
  };
}

function formatStatusTag(node: ThinkingNode): string {
  if (node.dev_status) {
    const m = DEV_STATUS_META[node.dev_status];
    return `[${m.icon} ${m.label}]`;
  }
  return node.stage === 'candidate' ? '[待确认候选]' : '';
}

/**
 * 按当前研发阶段（根因排障 / 防坑实现 / 验收清单）汇编高信噪比 Agent 协同攻关简报。
 */
export function composeCodingAgentBrief(
  analysis: BoardDevLogicAnalysis,
  mode: DevBriefMode,
): string {
  const { boardTitle, progress, focusNode, causalChain, branchPitfalls, orderedBlockers, actionSteps, formulas } =
    analysis;
  const modeMeta = DEV_BRIEF_MODE_META[mode];
  const lines: string[] = [
    `# [Pensieve ${modeMeta.label}简报] ${boardTitle}`,
    `- 攻关进度：已定位/验证 ${progress.resolvedCount} 项 · 待解卡点 ${progress.blockerCount} 项 · 踩坑护栏 ${progress.pitfallCount} 项（完成度 ${progress.completionPercent}%）`,
  ];

  if (focusNode) {
    lines.push(`- 当前焦点：${formatStatusTag(focusNode)} ${focusNode.label}`.replace(/\s+/g, ' '));
  }

  if (causalChain.length > 0) {
    lines.push('', '## 1. 上游开发逻辑与因果脉络');
    causalChain.forEach(({ node, anchors }, idx) => {
      const ancText = anchors.length > 0 ? `（源码：${anchors.map((a) => a.canonical).join(', ')}）` : '';
      const st = formatStatusTag(node);
      lines.push(`${idx + 1}. ${st ? `${st} ` : ''}${node.label}${ancText}`);
      if (node.note && node.note.trim()) {
        lines.push(`   - 备注：${node.note.trim().replace(/\s+/g, ' ').slice(0, 180)}`);
      }
    });
  }

  if (branchPitfalls.length > 0) {
    lines.push('', '## 2. 关联踩坑护栏（修改代码时严禁触犯）');
    for (const { node, anchors } of branchPitfalls) {
      const ancText = anchors.length > 0 ? ` [${anchors.map((a) => a.canonical).join(', ')}]` : '';
      lines.push(`- 🕳️ ${node.label}${ancText}`);
      if (node.note && node.note.trim()) {
        lines.push(`  - 边界说明：${node.note.trim().replace(/\s+/g, ' ').slice(0, 180)}`);
      }
    }
  }

  if (mode === 'anti_pitfall_impl' && formulas.length > 0) {
    lines.push('', '## 3. 复杂度与数学不变量约束');
    for (const fn of formulas.slice(0, 3)) {
      lines.push(`- ∑ ${fn.label}${fn.latex ? `：\`${fn.latex}\`` : ''}`);
    }
  }

  if (mode === 'verification' || orderedBlockers.length > 0) {
    const secNo = mode === 'anti_pitfall_impl' && formulas.length > 0 ? 4 : 3;
    lines.push('', `## ${secNo}. 待闭环卡点与执行核对清单`);
    for (const blk of orderedBlockers.slice(0, 6)) {
      const ancs = extractNodeSourceAnchors(blk);
      const ancText = ancs.length > 0 ? ` (${ancs.map((a) => a.canonical).join(', ')})` : '';
      lines.push(`- [ ] 🔴 [待解卡点] ${blk.label}${ancText}`);
    }
    for (const { node, anchors } of actionSteps.slice(0, 5)) {
      const checked = node.dev_status === 'verified' ? 'x' : ' ';
      const ancText = anchors.length > 0 ? ` (${anchors.map((a) => a.canonical).join(', ')})` : '';
      lines.push(`- [${checked}] 🛠️ ${node.label}${ancText}`);
    }
  }

  lines.push('');
  if (mode === 'root_cause') {
    lines.push('请沿上述因果链与源码行号定位根本原因，结合踩坑护栏验证假设，并给出最小化修复方案。');
  } else if (mode === 'anti_pitfall_impl') {
    lines.push('请严格遵守上述架构脉络、数学不变量与踩坑护栏完成代码实现，确保零退化。');
  } else {
    lines.push('请逐项核对未闭环卡点与回归测试锚点，给出实测验证结果。');
  }

  return lines.join('\n');
}
