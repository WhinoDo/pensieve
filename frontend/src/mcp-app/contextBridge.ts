import { buildSelectedNodesContextText } from '../features/thinking/boardIo.ts';
import {
  cleanCardIcon,
  DEV_STATUS_META,
  getCardDisplayMeta,
  getCardMeta,
  type ThinkingGraphState,
  type ThinkingNode,
} from '../features/thinking/types.ts';
import { DEV_BRIEF_MODE_META, type DevBriefMode } from './devLogicBrief.ts';
import { extractNodeSourceAnchors } from './sourceRefs.ts';

export interface StagedContextState {
  nodeIds: string[];
  wholeBoard: boolean;
  briefMode: DevBriefMode | null;
}

export const EMPTY_STAGED_CONTEXT: StagedContextState = {
  nodeIds: [],
  wholeBoard: false,
  briefMode: null,
};

export interface AntigravityPillUiMeta {
  label: string;
  description?: string;
}

export interface HostModelContextTextBlock {
  type: 'text';
  text: string;
  _meta: {
    'com.google.antigravity/ui': AntigravityPillUiMeta;
  };
}

export interface AttachButtonPresentation {
  label: string;
  title: string;
  isStaged: boolean;
}

export interface QuickComposePreset {
  id: string;
  chipLabel: string;
  promptText: string;
}

export const COMPOSE_QUICK_PRESETS: readonly QuickComposePreset[] = [
  {
    id: 'root_cause',
    chipLabel: '🔍 定位根因与行号',
    promptText: '请围绕上述节点继续定位根因，核对关键源码文件路径与精确行号。',
  },
  {
    id: 'minimal_fix',
    chipLabel: '🛠️ 最小修改方案',
    promptText: '请基于上述因果链与约束给出最小侵入的修改方案，先确认方案再改代码。',
  },
  {
    id: 'edge_tests',
    chipLabel: '🧪 补齐边界测试',
    promptText: '请针对上述节点涉及的边界条件与踩坑点，设计并补齐回归测试用例。',
  },
  {
    id: 'tradeoff',
    chipLabel: '🧭 评估取舍与风险',
    promptText: '请评估上述节点的方案取舍、潜在回归风险与可执行验证步骤。',
  },
];

export const DEFAULT_COMPOSE_INSTRUCTION =
  '请围绕上述思考画板节点继续定位分析，并给出下一步可执行方案。';

export function appendComposeQuickPreset(
  currentNote: string,
  presetPrompt: string,
): string {
  const cleanPrompt = presetPrompt.trim();
  if (!cleanPrompt) return currentNote;
  const trimmedCurrent = currentNote.trim();
  if (!trimmedCurrent) return cleanPrompt;
  const existingLines = trimmedCurrent.split('\n').map((line) => line.trim());
  if (existingLines.includes(cleanPrompt)) {
    return trimmedCurrent;
  }
  return `${trimmedCurrent}\n${cleanPrompt}`;
}

function collapseSingleLine(raw: string): string {
  return raw.replace(/\s+/g, ' ').trim();
}

export function truncateGraphemes(text: string, maxChars: number): string {
  const clean = collapseSingleLine(text);
  const chars = Array.from(clean);
  if (chars.length <= maxChars) return clean;
  return `${chars.slice(0, Math.max(1, maxChars - 1)).join('')}…`;
}

export function hasActiveStagedContext(state: StagedContextState): boolean {
  return state.nodeIds.length > 0 || state.wholeBoard || state.briefMode !== null;
}

export function countStagedContextItems(state: StagedContextState): number {
  if (state.nodeIds.length > 0) return state.nodeIds.length;
  if (state.wholeBoard || state.briefMode !== null) return 1;
  return 0;
}

export function toggleStagedNode(
  state: StagedContextState,
  nodeId: string,
): { next: StagedContextState; action: 'added' | 'removed' } {
  if (state.nodeIds.includes(nodeId)) {
    return {
      next: {
        nodeIds: state.nodeIds.filter((id) => id !== nodeId),
        wholeBoard: false,
        briefMode: null,
      },
      action: 'removed',
    };
  }
  return {
    next: {
      nodeIds: [...state.nodeIds, nodeId],
      wholeBoard: false,
      briefMode: null,
    },
    action: 'added',
  };
}

export function removeStagedNode(
  state: StagedContextState,
  nodeId: string,
): StagedContextState {
  if (!state.nodeIds.includes(nodeId)) return state;
  return {
    nodeIds: state.nodeIds.filter((id) => id !== nodeId),
    wholeBoard: false,
    briefMode: null,
  };
}

export function toggleStagedWholeBoard(
  state: StagedContextState,
): { next: StagedContextState; action: 'added' | 'removed' } {
  if (state.wholeBoard) {
    return { next: EMPTY_STAGED_CONTEXT, action: 'removed' };
  }
  return {
    next: {
      nodeIds: [],
      wholeBoard: true,
      briefMode: null,
    },
    action: 'added',
  };
}

export function stageDevBriefContext(mode: DevBriefMode): StagedContextState {
  return {
    nodeIds: [],
    wholeBoard: false,
    briefMode: mode,
  };
}

export function pruneStagedContextForGraph(
  state: StagedContextState,
  graph: ThinkingGraphState,
): StagedContextState {
  if (!hasActiveStagedContext(state)) return state;
  const existingIds = new Set(graph.nodes.map((n) => n.id));
  const keptNodeIds = state.nodeIds.filter((id) => existingIds.has(id));
  const hasCommittedNodes = graph.nodes.some((n) => n.stage !== 'candidate');
  const keptWholeBoard = state.wholeBoard && hasCommittedNodes;
  if (
    keptNodeIds.length === state.nodeIds.length &&
    keptWholeBoard === state.wholeBoard
  ) {
    return state;
  }
  return {
    nodeIds: keptNodeIds,
    wholeBoard: keptWholeBoard,
    briefMode: state.briefMode,
  };
}

export function buildNodePillUiMeta(
  node: ThinkingNode,
  boardTitle: string,
): AntigravityPillUiMeta {
  const meta = getCardDisplayMeta(node);
  const fallbackIcon = getCardMeta(node.kind).icon;
  const icon = cleanCardIcon(node.icon) || meta.icon || fallbackIcon;
  const label = `Pensieve · ${icon} ${truncateGraphemes(node.label, 16)}`;

  const statusPart =
    node.dev_status && DEV_STATUS_META[node.dev_status]
      ? ` · ${DEV_STATUS_META[node.dev_status].icon}${DEV_STATUS_META[node.dev_status].label}`
      : '';
  const anchors = extractNodeSourceAnchors(node);
  const anchorPart =
    anchors.length > 0
      ? ` (${anchors
          .slice(0, 2)
          .map((a) => a.shortDisplay)
          .join(', ')})`
      : '';
  const detailSource = node.note?.trim()
    ? collapseSingleLine(node.note)
    : node.latex?.trim()
      ? `公式: ${collapseSingleLine(node.latex)}`
      : '';
  const detailPart = detailSource ? ` — ${truncateGraphemes(detailSource, 64)}` : '';
  const boardPrefix = boardTitle.trim() ? `《${truncateGraphemes(boardTitle, 18)}》 ` : '';

  return {
    label,
    description: `${boardPrefix}[${meta.badge}${statusPart}] ${collapseSingleLine(node.label)}${anchorPart}${detailPart}`,
  };
}

export function buildStagedModelContextBlocks(params: {
  staged: StagedContextState;
  graph: ThinkingGraphState;
  boardTitle: string;
  compiledDevBrief?: string;
}): HostModelContextTextBlock[] {
  const { staged, graph, boardTitle, compiledDevBrief = '' } = params;
  const cleanTitle = boardTitle.trim() || '思考画板';

  if (staged.nodeIds.length > 0) {
    const byId = new Map<string, ThinkingNode>(graph.nodes.map((n) => [n.id, n]));
    const blocks: HostModelContextTextBlock[] = [];
    for (const id of staged.nodeIds) {
      const node = byId.get(id);
      if (!node) continue;
      blocks.push({
        type: 'text',
        text: buildSelectedNodesContextText([node], cleanTitle, graph),
        _meta: {
          'com.google.antigravity/ui': buildNodePillUiMeta(node, cleanTitle),
        },
      });
    }
    return blocks;
  }

  if (staged.wholeBoard) {
    const committedNodes = graph.nodes.filter((n) => n.stage !== 'candidate');
    if (committedNodes.length === 0) return [];
    return [
      {
        type: 'text',
        text: buildSelectedNodesContextText(committedNodes, cleanTitle, graph),
        _meta: {
          'com.google.antigravity/ui': {
            label: `Pensieve · 全图(${committedNodes.length}卡) ${truncateGraphemes(cleanTitle, 12)}`,
            description: `画板《${cleanTitle}》全部 ${committedNodes.length} 张已确认语义卡片与拓扑脉络（不含虚线待确认候选）`,
          },
        },
      },
    ];
  }

  if (staged.briefMode && compiledDevBrief.trim()) {
    const briefMeta = DEV_BRIEF_MODE_META[staged.briefMode];
    return [
      {
        type: 'text',
        text: compiledDevBrief,
        _meta: {
          'com.google.antigravity/ui': {
            label: `Pensieve · ${briefMeta.icon} ${briefMeta.label}简报`,
            description: `画板《${cleanTitle}》 · ${briefMeta.subtitle}`,
          },
        },
      },
    ];
  }

  return [];
}

export function resolveAttachButtonPresentation(
  selectedNode: ThinkingNode | null,
  staged: StagedContextState,
): AttachButtonPresentation {
  if (selectedNode) {
    const alreadyStaged = staged.nodeIds.includes(selectedNode.id);
    if (alreadyStaged) {
      return {
        label: '✓ 已在输入框 · 移出',
        title: '该卡片已在对话输入框附件栏中，点击从输入框移出',
        isStaged: true,
      };
    }
    if (staged.nodeIds.length > 0) {
      return {
        label: `📎 追加进输入框 (${staged.nodeIds.length})`,
        title: `保留输入框已有 ${staged.nodeIds.length} 张卡片胶囊，将当前卡片及上游因果链一并追加进去（不自动发送）`,
        isStaged: false,
      };
    }
    return {
      label: '📎 放入输入框',
      title: '将当前卡片及上游因果链作为附件胶囊放入对话输入框（不自动发送，可继续补充文字或多选卡片）',
      isStaged: false,
    };
  }

  if (staged.wholeBoard) {
    return {
      label: '✓ 全图已在输入框 · 移出',
      title: '当前画板全图上下文已在对话输入框附件栏中，点击移出',
      isStaged: true,
    };
  }
  return {
    label: '📎 全图放入输入框',
    title: '将当前画板全部已确认语义卡片作为附件胶囊放入对话输入框（不自动发送）',
    isStaged: false,
  };
}

export function resolveComposeTargetNodes(
  selectedNode: ThinkingNode | null,
  staged: StagedContextState,
  graph: ThinkingGraphState,
): ThinkingNode[] {
  if (staged.nodeIds.length > 0) {
    const byId = new Map<string, ThinkingNode>(graph.nodes.map((n) => [n.id, n]));
    const resolved: ThinkingNode[] = [];
    for (const id of staged.nodeIds) {
      const node = byId.get(id);
      if (node) resolved.push(node);
    }
    if (selectedNode && !staged.nodeIds.includes(selectedNode.id)) {
      resolved.push(selectedNode);
    }
    if (resolved.length > 0) return resolved;
  }
  if (selectedNode) return [selectedNode];
  if (staged.wholeBoard) {
    return graph.nodes.filter((n) => n.stage !== 'candidate');
  }
  return [];
}

export function buildComposeAgentMessageText(params: {
  targetNodes: ThinkingNode[];
  boardTitle: string;
  graph: ThinkingGraphState;
  userNote: string;
}): string {
  const { targetNodes, boardTitle, graph, userNote } = params;
  const contextBlock = buildSelectedNodesContextText(
    targetNodes,
    boardTitle.trim() || '思考画板',
    graph,
  );
  const instruction = userNote.trim() || DEFAULT_COMPOSE_INSTRUCTION;
  return `${contextBlock}\n\n${instruction}`;
}
