import {
  EMPTY_GRAPH,
  type ThinkingGraphState,
  type ThinkingNode,
} from '../features/thinking/types.ts';

export interface BoardSummaryItem {
  board_id: string;
  title: string;
  node_count: number;
  updated_at?: string;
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

export function parseGraph(raw: unknown): ThinkingGraphState {
  if (!isRecord(raw)) return EMPTY_GRAPH;
  const nodes = Array.isArray(raw.nodes) ? (raw.nodes as ThinkingNode[]) : [];
  const edges = Array.isArray(raw.edges) ? (raw.edges as ThinkingGraphState['edges']) : [];
  return { nodes, edges };
}

export function parseBoardSummaries(raw: unknown): BoardSummaryItem[] {
  if (!Array.isArray(raw)) return [];
  const items: BoardSummaryItem[] = [];
  for (const item of raw) {
    if (!isRecord(item) || typeof item.board_id !== 'string') continue;
    items.push({
      board_id: item.board_id,
      title: typeof item.title === 'string' ? item.title : '未命名思考画板',
      node_count: typeof item.node_count === 'number' ? item.node_count : 0,
      updated_at: typeof item.updated_at === 'string' ? item.updated_at : undefined,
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
    payload.board = {
      board_id: raw.board.board_id.trim(),
      title: typeof raw.board.title === 'string' ? raw.board.title : '未命名思考画板',
      ...(typeof raw.board.body === 'string' ? { body: raw.board.body } : {}),
      ...(typeof raw.board.workspace_root === 'string' && raw.board.workspace_root.trim()
        ? { workspace_root: raw.board.workspace_root.trim() }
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
