export type CardKind = 'issue' | 'fact' | 'action' | 'option' | 'pro' | 'con' | 'ghost_question' | 'source';
export type NodeOrigin = 'body' | 'node_input' | 'reference' | 'ai_diverged';
export type NodeStage = 'committed' | 'candidate';
export type DivergeMode = 'free_prompt' | 'drill_down' | 'challenge' | 'actionize' | 'broad_explore';
export type EngineTier = 'local' | 'deep_api' | 'auto';
export type EdgeKind = 'tree' | 'reference_link';
export type EntryMode = 'daily_plan' | 'decision' | 'reflection';
export type ThinkingMove = 'framing' | 'branching' | 'weighing' | 'concluding';
export type ReasoningEffort = 'off' | 'low' | 'high' | 'xhigh';
export type RagRelation = 'similar_case' | 'view_shift' | 'archived_attempt';
export type LayoutMode = 'vertical' | 'radial';
export type KbMode = 'context' | 'sidecar' | 'off';
export type CheckpointTriggerKind = 'text_milestone' | 'node_diverge' | 'ref_attach' | 'manual';

export interface GlossaryEntry {
  term: string;
  definition: string;
}

export interface ConfirmedMemoryItem {
  id: string;
  kind: string;
  text: string;
}

export interface PersonalProfileRecord {
  owner_id: string;
  configured: boolean;
  enabled: boolean;
  role_context: string;
  glossary: GlossaryEntry[];
  splitting_prefs: string;
  auto_merge_memories: boolean;
  updated_at: string | null;
  confirmed_memories: ConfirmedMemoryItem[];
  compiled_preview: string;
}

export interface KnowledgeDocumentItem {
  id: string;
  batch_id: string;
  title: string;
  source_kind: string;
  source_path: string | null;
  chars: number;
  chunk_count: number;
  preview: string;
  kb_mode: KbMode;
  created_at: string;
  updated_at: string;
}

export interface ActiveKbItem {
  doc_id: string;
  title: string;
  heading: string;
  snippet: string;
}

export interface ContextEventPayload {
  seq: number;
  profile_active: boolean;
  active_kb: ActiveKbItem[];
}

export interface EvidenceSpan {
  start: number;
  end: number;
  quote: string;
  source_type?: 'diary_body' | 'node_note' | 'inbox_doc';
  source_id?: string;
  chunk_id?: string;
}

export interface ThinkingNode {
  id: string;
  kind: CardKind;
  label: string;
  parent_id: string | null;
  evidence?: EvidenceSpan;
  insert_skeleton?: string;
  pinned?: boolean;
  x?: number;
  y?: number;
  bornAt?: number;
  origin?: NodeOrigin;
  stage?: NodeStage;
  collapsed?: boolean;
  note?: string;
  ref_doc_ids?: string[];
  personal_eligible?: boolean;
}

export interface ThinkingEdge {
  id: string;
  from: string;
  to: string;
  relation: string;
  edge_kind?: EdgeKind;
  bornAt?: number;
}

export interface ThinkingGraphState {
  nodes: ThinkingNode[];
  edges: ThinkingEdge[];
}

export type GraphOp =
  | {
      op: 'upsert_node';
      id: string;
      kind: CardKind;
      label: string;
      parent_id: string | null;
      evidence?: EvidenceSpan;
      insert_skeleton?: string;
      origin?: NodeOrigin;
      stage?: NodeStage;
      note?: string;
      ref_doc_ids?: string[];
    }
  | {
      op: 'upsert_edge';
      id: string;
      from: string;
      to: string;
      relation: string;
      edge_kind?: EdgeKind;
    }
  | {
      op: 'remove_node';
      id: string;
      cascade?: boolean;
    };

export interface DivergeMetaPayload {
  seq: number;
  target_node_id: string;
  mode: DivergeMode;
  tier_used: 'local' | 'deep_api';
  fallback: boolean;
  effort: ReasoningEffort;
  ref_count: number;
  chunk_hits: number;
}

export interface ThinkingCapabilities {
  deep_api_configured: boolean;
  deep_model: string | null;
  embedding_available: boolean;
  embedding_model_id: string;
  mock_mode: boolean;
}

export interface ReferenceOutlineItem {
  level: number;
  heading: string;
  char_start: number;
}

export interface ReferenceChunkItem {
  chunk_id: string;
  chunk_index: number;
  heading: string;
  char_start: number;
  char_end: number;
  chunk_text: string;
}

export interface NodeReferenceItem {
  bind_id: string;
  diary_id: string;
  node_id: string;
  doc_id: string;
  role: 'source_node' | 'attached_ref';
  anchor_quote: string | null;
  anchor_start: number | null;
  anchor_end: number | null;
  created_at: string;
  title: string;
  chars: number;
  summary_text: string;
  outline: ReferenceOutlineItem[];
  chunk_count: number;
}

export interface ReferenceDetailRecord {
  doc_id: string;
  title: string;
  content: string;
  source_kind: string;
  source_path: string | null;
  created_at: string;
  chars: number;
  summary_text: string;
  outline: ReferenceOutlineItem[];
  chunks: ReferenceChunkItem[];
}

export interface SynthesizeResponse {
  markdown: string;
  included_node_ids: string[];
  excluded_reference_count: number;
  excluded_candidate_count: number;
}

export interface GateEventPayload {
  seq: number;
  should_update: boolean;
  thinking_move: ThinkingMove;
  entry_mode?: EntryMode;
  complexity: number;
  label_mass: number;
  need_rag: boolean;
  effort: ReasoningEffort;
  gate_ms: number;
  fallback: boolean;
}

export interface GraphOpEventPayload {
  seq: number;
  op: GraphOp;
  tok_per_sec: number;
}

export interface RagHintItem {
  ref_id: string;
  source_type: string;
  source_id: string;
  title: string;
  snippet: string;
  relation: RagRelation;
  confidence: number;
  target_node_id: string | null;
  created_at: string;
  metadata?: Record<string, unknown>;
}

export interface PinnedReference {
  ref_id: string;
  source_type: string;
  title: string;
  snippet: string;
  relation: RagRelation;
  pinned_at?: string;
}

export interface CheckpointMetrics {
  gate_ms?: number;
  effort?: ReasoningEffort;
  thinking_move?: ThinkingMove;
  entry_mode?: EntryMode;
  tok_per_sec?: number;
  cache_hit?: boolean;
}

export interface CheckpointRecord {
  ckpt_id: string;
  diary_id: string;
  parent_ckpt_id: string | null;
  branch_name: string;
  status: 'active' | 'archived';
  diary_body_snapshot: string;
  graph: ThinkingGraphState;
  pinned_rag: PinnedReference[];
  archive_note: string | null;
  metrics: CheckpointMetrics;
  trigger_kind?: CheckpointTriggerKind;
  focus_node_id?: string | null;
  created_at: string;
}

export interface DoneEventPayload {
  seq: number;
  skipped: boolean;
  ops_count: number;
  ckpt_id?: string | null;
  tok_per_sec?: number;
}

export type StreamPhase = 'idle' | 'pending' | 'gating' | 'streaming' | 'ready' | 'error';

export interface ThinkingTelemetry {
  phase: StreamPhase;
  gateMs: number | null;
  effort: ReasoningEffort;
  thinkingMove: ThinkingMove;
  entryMode: EntryMode;
  tokPerSec: number | null;
  cacheHit: boolean;
  fallback: boolean;
  gatePulseKey: number;
  errorMessage: string | null;
  profileActive: boolean;
  activeKb: ActiveKbItem[];
}

export interface NodeSize {
  width: number;
  height: number;
}

export interface Point2D {
  x: number;
  y: number;
}

export interface ViewportTransform {
  x: number;
  y: number;
  zoom: number;
}

export interface GenerationFocusState {
  nonce: number;
  batchId: number;
  anchorNodeId: string | null;
  latestNodeId: string | null;
  focusNodeIds: string[];
  explicitNodeAction: boolean;
  onlyIfOutsideOrZoomedOut?: boolean;
}

export type PinnedPositionMap = Record<string, Point2D>;

export interface VerifiedUtf16Span {
  utf16Start: number;
  utf16End: number;
  cpStart: number;
  cpEnd: number;
  quote: string;
}

export const CARD_META: Record<
  CardKind,
  { icon: string; badge: string; accentVar: string }
> = {
  issue: { icon: '🎯', badge: '核心议题', accentVar: 'var(--tg-issue)' },
  source: { icon: '📚', badge: '文献源', accentVar: 'var(--tg-source)' },
  fact: { icon: '📌', badge: '事实约束', accentVar: 'var(--tg-fact)' },
  action: { icon: '✅', badge: '行动计划', accentVar: 'var(--tg-action)' },
  option: { icon: '🔀', badge: '备选方案', accentVar: 'var(--tg-option)' },
  pro: { icon: '⚖️', badge: '支撑论据', accentVar: 'var(--tg-pro)' },
  con: { icon: '⚠️', badge: '潜在顾虑', accentVar: 'var(--tg-con)' },
  ghost_question: { icon: '💭', badge: '待思考盲点', accentVar: 'var(--tg-ghost)' },
};

export const DIVERGE_MODE_LABELS: Record<DivergeMode, { label: string; hint: string }> = {
  drill_down: { label: '深挖细化', hint: '拆解核心机制与文献细节' },
  challenge: { label: '反例边界', hint: '揭示隐含前提与失效风险' },
  actionize: { label: '拆解步骤', hint: '转化为可验证的行动项' },
  broad_explore: { label: '广域探索', hint: '补充跨领域视角与对照路线' },
  free_prompt: { label: '自由延伸', hint: '按输入追问或笔记展开' },
};

export const ENTRY_MODE_LABELS: Record<EntryMode, string> = {
  daily_plan: '日常计划',
  decision: '方案权衡',
  reflection: '复盘梳理',
};

export const EFFORT_LABELS: Record<ReasoningEffort, string> = {
  off: '极速直出',
  low: '均衡推演',
  high: '深度推演',
  xhigh: '极限推演',
};

export const MOVE_LABELS: Record<ThinkingMove, string> = {
  framing: '界定议题',
  branching: '展开分叉',
  weighing: '权衡论据',
  concluding: '收敛取舍',
};

export const RAG_RELATION_LABELS: Record<RagRelation, string> = {
  similar_case: '相似经验',
  view_shift: '观点演进',
  archived_attempt: '曾放弃尝试',
};

export const EMPTY_GRAPH: ThinkingGraphState = { nodes: [], edges: [] };

/**
 * 与 JudgmentAnimation.tsx 同源的 Unicode Code Point 精确切片校验，
 * 同时映射回 UTF-16 偏移以便与 <textarea> 光标和镜像高亮对齐；失配时返回 null 优雅降级。
 */
export function verifyCodePointEvidence(
  rawText: string,
  evidence: EvidenceSpan | undefined,
): VerifiedUtf16Span | null {
  if (!evidence || !rawText) return null;
  if (evidence.source_type === 'inbox_doc') return null;
  const { start, end, quote } = evidence;
  if (!Number.isInteger(start) || !Number.isInteger(end) || !quote) return null;
  const chars = Array.from(rawText);
  if (start < 0 || end <= start || end > chars.length) return null;
  if (chars.slice(start, end).join('') !== quote) return null;
  let utf16Start = 0;
  for (let i = 0; i < start; i += 1) {
    utf16Start += chars[i]?.length ?? 0;
  }
  let utf16End = utf16Start;
  for (let i = start; i < end; i += 1) {
    utf16End += chars[i]?.length ?? 0;
  }
  return { utf16Start, utf16End, cpStart: start, cpEnd: end, quote };
}

/** 将 UTF-16 光标偏移换算为 Unicode Code Point 偏移。 */
export function utf16OffsetToCodePoint(rawText: string, utf16Offset: number): number {
  const clamped = Math.max(0, Math.min(rawText.length, utf16Offset));
  let cp = 0;
  let idx = 0;
  while (idx < clamped) {
    const code = rawText.codePointAt(idx);
    idx += code !== undefined && code > 0xffff ? 2 : 1;
    cp += 1;
  }
  return cp;
}

export interface DeleteNodeImpact {
  removedIds: Set<string>;
  promotedIds: Set<string>;
}

/** 统计某节点下所有实线子孙节点数量（排除未采纳候选与待思考盲点，不受折叠状态影响）。 */
export function countSolidDescendants(graph: ThinkingGraphState, nodeId: string): number {
  const descendants = new Set<string>();
  let expanded = true;
  while (expanded) {
    expanded = false;
    for (const node of graph.nodes) {
      if (descendants.has(node.id)) continue;
      if (
        node.parent_id === nodeId ||
        (node.parent_id !== null && descendants.has(node.parent_id))
      ) {
        descendants.add(node.id);
        expanded = true;
      }
    }
  }
  let count = 0;
  for (const node of graph.nodes) {
    if (
      descendants.has(node.id) &&
      node.stage !== 'candidate' &&
      node.kind !== 'ghost_question'
    ) {
      count += 1;
    }
  }
  return count;
}

/** 计算删除指定节点后的受影响集合：待删节点与将被上提保留的实线子节点。 */
export function computeDeleteNodeImpact(
  graph: ThinkingGraphState,
  nodeId: string,
  cascade = false,
): DeleteNodeImpact {
  const removedIds = new Set<string>([nodeId]);
  let expanded = true;
  while (expanded) {
    expanded = false;
    for (const node of graph.nodes) {
      if (removedIds.has(node.id)) continue;
      const shouldCascadeChild =
        cascade || node.kind === 'ghost_question' || node.stage === 'candidate';
      if (shouldCascadeChild && node.parent_id && removedIds.has(node.parent_id)) {
        removedIds.add(node.id);
        expanded = true;
      }
    }
  }

  const promotedIds = new Set<string>();
  for (const node of graph.nodes) {
    if (!removedIds.has(node.id) && node.parent_id && removedIds.has(node.parent_id)) {
      promotedIds.add(node.id);
    }
  }
  return { removedIds, promotedIds };
}

/** 不可变应用单条 GraphOp，保留用户拖拽微调的 pinned/x/y 锚定坐标。 */
export function applyGraphOpClient(
  prev: ThinkingGraphState,
  op: GraphOp,
  nowMs: number = Date.now(),
): ThinkingGraphState {
  if (op.op === 'upsert_node') {
    const nodes = [...prev.nodes];
    let edges = prev.edges.filter(
      (e) =>
        !(
          e.to === op.id &&
          e.edge_kind !== 'reference_link' &&
          e.from !== op.parent_id
        ),
    );
    const existingIndex = nodes.findIndex((n) => n.id === op.id);
    const existing = nodes[existingIndex];
    if (existingIndex >= 0 && existing) {
      nodes[existingIndex] = {
        ...existing,
        id: op.id,
        kind: op.kind,
        label: op.label,
        parent_id: op.parent_id,
        evidence: op.evidence ?? existing.evidence,
        insert_skeleton: op.insert_skeleton ?? existing.insert_skeleton,
        origin: op.origin ?? existing.origin,
        stage: op.stage ?? existing.stage,
        note: op.note ?? existing.note,
        ref_doc_ids: op.ref_doc_ids ?? existing.ref_doc_ids,
      };
    } else {
      nodes.push({
        id: op.id,
        kind: op.kind,
        label: op.label,
        parent_id: op.parent_id,
        evidence: op.evidence,
        insert_skeleton: op.insert_skeleton,
        origin: op.origin,
        stage: op.stage,
        note: op.note,
        ref_doc_ids: op.ref_doc_ids,
        bornAt: nowMs,
      });
    }
    if (
      op.parent_id &&
      !edges.some(
        (e) => e.from === op.parent_id && e.to === op.id && e.edge_kind !== 'reference_link',
      )
    ) {
      edges = [
        ...edges,
        {
          id: `e_${op.parent_id}_${op.id}`,
          from: op.parent_id,
          to: op.id,
          relation: '',
          bornAt: nowMs,
        },
      ];
    }
    return { nodes, edges };
  }

  if (op.op === 'upsert_edge') {
    if (op.edge_kind !== 'reference_link') {
      const dstNode = prev.nodes.find((n) => n.id === op.to);
      if (dstNode && dstNode.parent_id && dstNode.parent_id !== op.from) {
        return prev;
      }
    }
    const edges = [...prev.edges];
    const idx = edges.findIndex(
      (e) => e.id === op.id || (e.from === op.from && e.to === op.to),
    );
    if (idx >= 0) {
      edges[idx] = {
        ...edges[idx],
        id: op.id,
        from: op.from,
        to: op.to,
        relation: op.relation,
        edge_kind: op.edge_kind ?? edges[idx]?.edge_kind,
      };
    } else {
      edges.push({
        id: op.id,
        from: op.from,
        to: op.to,
        relation: op.relation,
        edge_kind: op.edge_kind,
        bornAt: nowMs,
      });
    }
    return { nodes: prev.nodes, edges };
  }

  const byId = new Map(prev.nodes.map((n) => [n.id, n]));
  const { removedIds } = computeDeleteNodeImpact(prev, op.id, Boolean(op.cascade));

  const findSurvivingAncestor = (startParentId: string | null): string | null => {
    let cursor = startParentId;
    const guard = new Set<string>();
    while (cursor && !guard.has(cursor)) {
      guard.add(cursor);
      if (!removedIds.has(cursor) && byId.has(cursor)) {
        return cursor;
      }
      cursor = byId.get(cursor)?.parent_id ?? null;
    }
    return null;
  };

  const reparentPairs: Array<{ from: string; to: string }> = [];
  const nextNodes: ThinkingNode[] = [];
  for (const node of prev.nodes) {
    if (removedIds.has(node.id)) continue;
    if (node.parent_id && removedIds.has(node.parent_id)) {
      const promoted = findSurvivingAncestor(node.parent_id);
      if (promoted) {
        reparentPairs.push({ from: promoted, to: node.id });
      }
      nextNodes.push({ ...node, parent_id: promoted });
    } else {
      nextNodes.push(node);
    }
  }

  const nextEdges = prev.edges.filter(
    (e) => !removedIds.has(e.from) && !removedIds.has(e.to),
  );
  for (const pair of reparentPairs) {
    if (!nextEdges.some((e) => e.from === pair.from && e.to === pair.to)) {
      nextEdges.push({
        id: `e_${pair.from}_${pair.to}`,
        from: pair.from,
        to: pair.to,
        relation: '',
        bornAt: nowMs,
      });
    }
  }
  return { nodes: nextNodes, edges: nextEdges };
}

/** 剥离纯前端瞬态字段（如 bornAt），构造可发送给后端与持久化的规范图谱快照。 */
export function serializeGraphForWire(
  graph: ThinkingGraphState,
  pinnedPositions: PinnedPositionMap,
): ThinkingGraphState {
  return {
    nodes: graph.nodes.map((node) => {
      const pinned = pinnedPositions[node.id];
      const base: ThinkingNode = {
        id: node.id,
        kind: node.kind,
        label: node.label,
        parent_id: node.parent_id,
      };
      if (node.evidence) base.evidence = node.evidence;
      if (node.insert_skeleton) base.insert_skeleton = node.insert_skeleton;
      if (node.origin) base.origin = node.origin;
      if (node.stage) base.stage = node.stage;
      if (node.collapsed) base.collapsed = true;
      if (node.note) base.note = node.note;
      if (node.ref_doc_ids && node.ref_doc_ids.length > 0) base.ref_doc_ids = node.ref_doc_ids;
      if (node.personal_eligible) base.personal_eligible = true;
      if (pinned) {
        base.pinned = true;
        base.x = Math.round(pinned.x * 10) / 10;
        base.y = Math.round(pinned.y * 10) / 10;
      }
      return base;
    }),
    edges: graph.edges
      .filter((edge) => {
        if (edge.edge_kind === 'reference_link') return true;
        const dstNode = graph.nodes.find((n) => n.id === edge.to);
        if (!dstNode) return false;
        if (dstNode.parent_id !== null && dstNode.parent_id !== edge.from) {
          return false;
        }
        return true;
      })
      .map((edge) => ({
        id: edge.id,
        from: edge.from,
        to: edge.to,
        relation: edge.relation,
        ...(edge.edge_kind ? { edge_kind: edge.edge_kind } : {}),
      })),
  };
}

/** 从持久化图谱快照提取已手动微调锁定的节点坐标映射。 */
export function extractPinnedPositions(graph: ThinkingGraphState): PinnedPositionMap {
  const result: PinnedPositionMap = {};
  for (const node of graph.nodes) {
    if (
      node.pinned &&
      typeof node.x === 'number' &&
      Number.isFinite(node.x) &&
      typeof node.y === 'number' &&
      Number.isFinite(node.y)
    ) {
      result[node.id] = { x: node.x, y: node.y };
    }
  }
  return result;
}
