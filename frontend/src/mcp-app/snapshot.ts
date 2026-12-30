import {
  EMPTY_GRAPH,
  stripEmojiText,
  type ThinkingGraphState,
  type ThinkingNode,
} from '../features/thinking/types.ts';

export interface BoardSummaryItem {
  board_id: string;
  title: string;
  node_count: number;
  updated_at?: string;
  revision_token?: string;
}

export interface BoardSnapshotPayload {
  mode?: 'desktop' | 'lite';
  workspace_root?: string;
  resolved_anchors?: Record<string, string>;
  missing_anchors?: string[];
  board?: {
    board_id: string;
    title: string;
    body?: string;
    workspace_root?: string;
    content_version?: number;
    revision_token?: string;
  };
  board_id?: string;
  boards?: BoardSummaryItem[];
  graph?: ThinkingGraphState;
  checkpoint_id?: string | null;
  ephemeral?: boolean;
}

export interface ToolCallEnvelope {
  content?: Array<{ type: string; text?: string }>;
  structuredContent?: Record<string, unknown>;
  isError?: boolean;
}

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function sanitizePluginNode(node: ThinkingNode): ThinkingNode {
  const { icon: _ignoredIcon, ...rest } = node;
  const cleanedLabel = stripEmojiText(rest.label);
  return {
    ...rest,
    label: cleanedLabel || rest.label,
    ...(typeof rest.tag === 'string' ? { tag: stripEmojiText(rest.tag) || undefined } : {}),
    ...(typeof rest.note === 'string' ? { note: stripEmojiText(rest.note) || undefined } : {}),
    ...(typeof rest.ai_review === 'string'
      ? { ai_review: stripEmojiText(rest.ai_review) || undefined }
      : {}),
  };
}

export function parseGraph(raw: unknown): ThinkingGraphState {
  if (!isRecord(raw)) return EMPTY_GRAPH;
  const nodes = Array.isArray(raw.nodes)
    ? (raw.nodes as ThinkingNode[]).map((n) => (isRecord(n) ? sanitizePluginNode(n as ThinkingNode) : n))
    : [];
  const edges = Array.isArray(raw.edges) ? (raw.edges as ThinkingGraphState['edges']) : [];
  return { nodes, edges };
}

export function parseBoardSummaries(raw: unknown): BoardSummaryItem[] {
  if (!Array.isArray(raw)) return [];
  const items: BoardSummaryItem[] = [];
  for (const item of raw) {
    if (!isRecord(item) || typeof item.board_id !== 'string') continue;
    const rawTitle = typeof item.title === 'string' ? stripEmojiText(item.title) : '';
    items.push({
      board_id: item.board_id,
      title: rawTitle || '未命名思考画板',
      node_count: typeof item.node_count === 'number' ? item.node_count : 0,
      updated_at: typeof item.updated_at === 'string' ? item.updated_at : undefined,
      ...(typeof item.revision_token === 'string' && item.revision_token.trim()
        ? { revision_token: item.revision_token.trim() }
        : {}),
    });
  }
  return items;
}

export function extractSnapshot(raw: unknown): BoardSnapshotPayload | null {
  if (!isRecord(raw)) return null;
  const payload: BoardSnapshotPayload = {};
  if (raw.mode === 'desktop' || raw.mode === 'lite') {
    payload.mode = raw.mode;
  }
  if (typeof raw.workspace_root === 'string' && raw.workspace_root.trim()) {
    payload.workspace_root = raw.workspace_root.trim();
  }
  if (isRecord(raw.resolved_anchors)) {
    const map: Record<string, string> = {};
    for (const [k, v] of Object.entries(raw.resolved_anchors)) {
      if (typeof v === 'string' && k.trim() && v.trim()) {
        map[k.trim()] = v.trim();
      }
    }
    if (Object.keys(map).length > 0) {
      payload.resolved_anchors = map;
    }
  }
  if (Array.isArray(raw.missing_anchors)) {
    const missing = raw.missing_anchors
      .filter((item): item is string => typeof item === 'string' && Boolean(item.trim()))
      .map((s) => s.trim());
    if (missing.length > 0) {
      payload.missing_anchors = missing;
    }
  }
  if (isRecord(raw.board) && typeof raw.board.board_id === 'string' && raw.board.board_id.trim()) {
    const cleanTitle =
      typeof raw.board.title === 'string' ? stripEmojiText(raw.board.title) : '';
    payload.board = {
      board_id: raw.board.board_id.trim(),
      title: cleanTitle || '未命名思考画板',
      ...(typeof raw.board.body === 'string' ? { body: stripEmojiText(raw.board.body) } : {}),
      ...(typeof raw.board.workspace_root === 'string' && raw.board.workspace_root.trim()
        ? { workspace_root: raw.board.workspace_root.trim() }
        : {}),
      ...(typeof raw.board.content_version === 'number' && Number.isFinite(raw.board.content_version)
        ? { content_version: Math.trunc(raw.board.content_version) }
        : {}),
      ...(typeof raw.board.revision_token === 'string' && raw.board.revision_token.trim()
        ? { revision_token: raw.board.revision_token.trim() }
        : {}),
    };
    if (!payload.workspace_root && payload.board.workspace_root) {
      payload.workspace_root = payload.board.workspace_root;
    }
  }
  if (typeof raw.board_id === 'string' && raw.board_id.trim()) {
    payload.board_id = raw.board_id.trim();
  }
  if (Array.isArray(raw.boards)) {
    payload.boards = parseBoardSummaries(raw.boards);
  }
  if (isRecord(raw.graph)) {
    payload.graph = parseGraph(raw.graph);
  } else if (Array.isArray(raw.nodes) && Array.isArray(raw.edges)) {
    payload.graph = parseGraph({ nodes: raw.nodes, edges: raw.edges });
  }
  if (typeof raw.checkpoint_id === 'string' || raw.checkpoint_id === null) {
    payload.checkpoint_id = raw.checkpoint_id;
  } else if (typeof raw.ckpt_id === 'string' || raw.ckpt_id === null) {
    payload.checkpoint_id = raw.ckpt_id;
  }
  if (raw.persisted === false && !payload.board && !payload.board_id) {
    payload.ephemeral = true;
  }
  return payload;
}

export function parseEnvelopeJson(result: ToolCallEnvelope): Record<string, unknown> | null {
  if (result.structuredContent && isRecord(result.structuredContent)) {
    return result.structuredContent;
  }
  const firstText = result.content?.find((block) => block.type === 'text' && typeof block.text === 'string')?.text;
  if (!firstText) return null;
  try {
    const parsed: unknown = JSON.parse(firstText);
    return isRecord(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

export type SnapshotTransition =
  | {
      kind: 'switch_and_load';
      boardId: string;
    }
  | {
      kind: 'apply_resolved';
    };

/**
 * 判断一次 MCP 工具快照是否触发跨画板切换且缺失 graph：
 * 若切换到不同 boardId 且未带 graph，必须先清空当前图谱、暂停自动保存并主动加载目标画板，杜绝旧画板覆写新画板。
 */
export function resolveSnapshotTransition(
  prevBoardId: string | null,
  snap: BoardSnapshotPayload,
): SnapshotTransition {
  const incomingBoardId = snap.board?.board_id ?? snap.board_id ?? null;
  const boardChanged = Boolean(incomingBoardId && incomingBoardId !== prevBoardId);
  if (boardChanged && !snap.graph && !snap.ephemeral && incomingBoardId) {
    return { kind: 'switch_and_load', boardId: incomingBoardId };
  }
  return { kind: 'apply_resolved' };
}

export function isStandaloneWindow(
  win?: { parent?: unknown } | null,
): boolean {
  if (!win) return true;
  try {
    return win.parent === win;
  } catch {
    return false;
  }
}

export interface HostConnectErrorClassification {
  isStandaloneFallback: boolean;
  message: string | null;
}

/**
 * 分类 MCP App 宿主握手错误：
 * - 独立离线环境或宿主不支持 ui/initialize（-32601 / Method not found / not implemented）时静默回退；
 * - 其余异常统一映射为清晰的中文提示，绝不向用户暴露原始英文协议错误。
 */
export function classifyHostConnectError(err: unknown): HostConnectErrorClassification {
  const code = isRecord(err) && typeof err.code === 'number' ? err.code : null;
  const rawMessage =
    err instanceof Error
      ? err.message
      : isRecord(err) && typeof err.message === 'string'
        ? err.message
        : typeof err === 'string'
          ? err
          : '';
  if (
    code === -32601 ||
    /\bmethod not found\b/i.test(rawMessage) ||
    /\bnot implemented\b/i.test(rawMessage)
  ) {
    return { isStandaloneFallback: true, message: null };
  }
  const hasChinese = /[\u4e00-\u9fff]/.test(rawMessage);
  return {
    isStandaloneFallback: false,
    message:
      hasChinese && !/\b(?:method not found|timeout|rpc|postmessage)\b/i.test(rawMessage)
        ? rawMessage
        : '当前为离线预览模式，未检测到 MCP 宿主连接',
  };
}
