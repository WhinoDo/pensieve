export type CardKind = 'issue' | 'conclusion' | 'formula' | 'fact' | 'action' | 'option' | 'pro' | 'con' | 'ghost_question' | 'source';
export type NodeOrigin = 'body' | 'node_input' | 'reference' | 'ai_diverged';
export type NodeStage = 'committed' | 'candidate';
export type DevStatus = 'open' | 'investigating' | 'located' | 'verified' | 'pitfall';

export const DEV_STATUS_ORDER: readonly DevStatus[] = [
  'open',
  'investigating',
  'located',
  'verified',
  'pitfall',
];

export const DEV_STATUS_META: Record<
  DevStatus,
  { label: string; shortLabel: string; icon: string }
> = {
  open: { label: '待排查', shortLabel: '待查', icon: '🔴' },
  investigating: { label: '排查中', shortLabel: '排查中', icon: '🟠' },
  located: { label: '已定位', shortLabel: '已定位', icon: '🔵' },
  verified: { label: '已验证', shortLabel: '已验证', icon: '🟢' },
  pitfall: { label: '踩坑点', shortLabel: '踩坑', icon: '🕳️' },
};
export type DivergeMode = 'free_prompt' | 'drill_down' | 'challenge' | 'actionize' | 'broad_explore';
export type EngineTier = 'local' | 'deep_api' | 'auto';
export type EdgeKind = 'tree' | 'reference_link';
export type EntryMode = 'daily_plan' | 'decision' | 'reflection';
export type ThinkingTopology =
  | 'concept_hierarchy'
  | 'causal_derivation'
  | 'tradeoff_decision'
  | 'action_breakdown'
  | 'free_reflection';
export type SiblingOrderMode = 'document_order' | 'semantic_kind';
export type TopologySource =
  | 'manual_override'
  | 'sglang_gate'
  | 'structural_heuristic'
  | 'fallback';
export type ThinkingMove = 'framing' | 'branching' | 'weighing' | 'concluding';
export type ReasoningEffort = 'off' | 'low' | 'high' | 'xhigh';
export type RagRelation = 'similar_case' | 'view_shift' | 'archived_attempt';
export type LayoutMode = 'vertical' | 'horizontal' | 'radial';
export type SemanticZoomLod = 'macro' | 'compact' | 'detail';

/**
 * 三级语义缩放 LOD 带回差量化器（仅在节点数 >= 24 的大画布启用，跨越阈值带回差防闪烁）：
 * - macro (< 0.34，退出 > 0.37)：宏观星图概览，大字号标题与子树计数，卸载次要 DOM 与 ResizeObserver；
 * - compact (0.34 ~ 0.56，退出 > 0.60)：中距紧凑概览；
 * - detail (>= 0.56)：近距完整语义交互卡。
 */
export function resolveSemanticZoomLod(
  zoom: number,
  prevLod: SemanticZoomLod,
  nodeCount: number,
): SemanticZoomLod {
  if (nodeCount < 24 || !Number.isFinite(zoom)) return 'detail';
  if (prevLod === 'macro') {
    if (zoom <= 0.37) return 'macro';
    return zoom < 0.58 ? 'compact' : 'detail';
  }
  if (prevLod === 'compact') {
    if (zoom < 0.32) return 'macro';
    if (zoom <= 0.60) return 'compact';
    return 'detail';
  }
  if (zoom < 0.33) return 'macro';
  if (zoom < 0.55) return 'compact';
  return 'detail';
}
export type KbMode = 'context' | 'sidecar' | 'off';

export const KB_MODE_LABELS: Record<KbMode, string> = {
  context: '背景注入',
  sidecar: '仅旁路',
  off: '停用',
};

export const KB_MODE_OPTIONS: ReadonlyArray<{
  value: KbMode;
  label: string;
  title: string;
}> = [
  {
    value: 'context',
    label: KB_MODE_LABELS.context,
    title: '按段落检索命中后，自动注入当轮思考尾部辅助理解术语与业务关系',
  },
  {
    value: 'sidecar',
    label: KB_MODE_LABELS.sidecar,
    title: '仅作为卡片右上角 📎 旁路参考提示，不自动进入主拆解模型',
  },
  {
    value: 'off',
    label: KB_MODE_LABELS.off,
    title: '仅保留原文存档，不参与实时思考检索',
  },
];

export function formatKbModeLabel(mode: string | null | undefined): string | null {
  if (mode === 'context' || mode === 'sidecar' || mode === 'off') {
    return KB_MODE_LABELS[mode];
  }
  return null;
}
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
  tag?: string;
  icon?: string;
  label: string;
  parent_id: string | null;
  evidence?: EvidenceSpan;
  /** 纯前端瞬态字段：evidence 因失配被暂清时保留原引文，供后续整句删净时仍可剪枝；wire 序列化时剥离。 */
  detached_evidence_quote?: string;
  insert_skeleton?: string;
  pinned?: boolean;
  x?: number;
  y?: number;
  bornAt?: number;
  origin?: NodeOrigin;
  stage?: NodeStage;
  dev_status?: DevStatus;
  collapsed?: boolean;
  note?: string;
  ai_review?: string;
  latex?: string;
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
      tag?: string;
      icon?: string;
      label: string;
      parent_id: string | null;
      evidence?: EvidenceSpan;
      insert_skeleton?: string;
      origin?: NodeOrigin;
      stage?: NodeStage;
      dev_status?: DevStatus | null;
      note?: string;
      ai_review?: string;
      latex?: string;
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

export type ThinkingRuntimeMode = 'local_sglang' | 'hybrid' | 'cloud_api' | 'mock';
export type ThinkingGateMode = 'sglang_decisions' | 'heuristic_only' | 'mock';

export interface ThinkingCapabilities {
  deep_api_configured: boolean;
  deep_model: string | null;
  embedding_available: boolean;
  embedding_model_id: string;
  mock_mode: boolean;
  runtime_mode?: ThinkingRuntimeMode;
  gate_mode?: ThinkingGateMode;
  primary_is_local?: boolean;
  recommended_debounce_ms?: number;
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
  topology?: ThinkingTopology;
  topology_source?: TopologySource;
  sibling_order?: SiblingOrderMode;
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
  topology?: ThinkingTopology;
  topology_source?: TopologySource;
  sibling_order?: SiblingOrderMode;
  tok_per_sec?: number;
  cache_hit?: boolean;
  generator_model?: string | null;
}

export interface CheckpointDeltaNodeDigest {
  id: string;
  kind: CardKind;
  label: string;
  tag?: string | null;
  icon?: string | null;
  stage?: ThinkingNode['stage'] | null;
}

export interface CheckpointDeltaSummary {
  added_count: number;
  updated_count: number;
  removed_count: number;
  reparented_count: number;
  added_nodes: CheckpointDeltaNodeDigest[];
  updated_nodes: CheckpointDeltaNodeDigest[];
  text_diff_kind: 'unchanged' | 'added' | 'modified' | 'deleted';
  text_snippet: string;
}

export type BranchDiffStatus =
  | 'added'
  | 'removed'
  | 'modified'
  | 'reparented'
  | 'unchanged';

export type BranchDiffField =
  | 'label'
  | 'formula'
  | 'kind'
  | 'stage'
  | 'note'
  | 'parent';

export interface BranchNodeDiffInfo {
  nodeId: string;
  status: BranchDiffStatus;
  changedFields: BranchDiffField[];
  baseLabel?: string;
  baseLatex?: string;
  baseParentId?: string | null;
}

export interface CheckpointRecord {
  ckpt_id: string;
  diary_id: string;
  parent_ckpt_id: string | null;
  branch_name: string;
  status: 'active' | 'archived';
  diary_body_snapshot: string;
  body_preview?: string | null;
  graph: ThinkingGraphState;
  summary_only?: boolean;
  node_count?: number | null;
  edge_count?: number | null;
  delta_summary?: CheckpointDeltaSummary | null;
  pinned_rag: PinnedReference[];
  archive_note: string | null;
  metrics: CheckpointMetrics;
  trigger_kind?: CheckpointTriggerKind;
  focus_node_id?: string | null;
  created_at: string;
}

export function getCheckpointNodeCount(
  ckpt: Pick<CheckpointRecord, 'node_count' | 'graph'>,
): number {
  return typeof ckpt.node_count === 'number'
    ? ckpt.node_count
    : ckpt.graph.nodes.length;
}

export function getCheckpointEdgeCount(
  ckpt: Pick<CheckpointRecord, 'edge_count' | 'graph'>,
): number {
  return typeof ckpt.edge_count === 'number'
    ? ckpt.edge_count
    : ckpt.graph.edges.length;
}

export interface DoneEventPayload {
  seq: number;
  skipped: boolean;
  ops_count: number;
  completion_reason?: string;
  ckpt_id?: string | null;
  tok_per_sec?: number;
  generator_model?: string | null;
  board_title?: string | null;
}

export type RoutingWorkflow = 'graph_choice' | 'thinking_gate' | 'sidecar_rag';

export type RoutingSignalKind =
  | 'ibis_option_weighing'
  | 'wheel_diverge_escalation'
  | 'wheel_noise_prune'
  | 'sidecar_pin'
  | 'sidecar_dismiss';

export type RoutingCaseStatus =
  | 'draft'
  | 'needs_review'
  | 'approved'
  | 'rejected'
  | 'revoked'
  | 'source_stale';

export type PreferenceTier = 'close_call' | 'slight' | 'clear' | 'decisive';
export type GeneratorTier = 'weak' | 'strong' | 'unknown';
export type RoutingReviewMode = 'standard' | 'prune_disambiguate';
export type PruneResolution = 'confirm_no_card' | 'bad_model_output';
export type PruneRetractAction =
  | 'manual_create'
  | 'sibling_edit'
  | 'regenerate'
  | 'diverge'
  | 'ibis_weighing';

export interface RoutingQuestionChoice {
  type: 'choice';
  instructions: string;
  criteria: Record<string, string>;
}

export interface RoutingQuestionScore {
  type: 'score';
  instructions: string;
  criteria: string[];
}

export interface RoutingQuestionNoul {
  type: 'noul';
  instructions: string;
  criteria?: null | Record<string, never> | never[];
}

export type RoutingQuestionSpec =
  | RoutingQuestionChoice
  | RoutingQuestionScore
  | RoutingQuestionNoul;

export interface RoutingGoldEntry {
  answer: string | number | boolean;
  probabilities: Record<string, number>;
}

export interface RoutingCaseItem {
  case_id: string;
  owner_id: string;
  diary_id: string;
  revision_id: string | null;
  ckpt_id: string | null;
  group_id: string;
  dedup_key: string;
  workflow: RoutingWorkflow;
  signal_kind: RoutingSignalKind;
  title: string;
  source_title?: string | null;
  source_route?: string | null;
  source_node_ids: string[];
  evidence: Array<Record<string, unknown>>;
  state: Record<string, unknown>;
  questions: Record<string, RoutingQuestionSpec>;
  gold: Record<string, RoutingGoldEntry>;
  gate_prediction: Record<string, unknown> | null;
  generator_model: string | null;
  generator_tier: GeneratorTier;
  review_mode: RoutingReviewMode;
  default_batch_selected: boolean;
  retract_reason: string | null;
  prune_resolution: PruneResolution | null;
  context_meta: Record<string, unknown>;
  disagreement_score: number;
  status: RoutingCaseStatus;
  training_authorized: boolean;
  case_version: number;
  created_at: string;
  updated_at: string;
}

export interface RoutingCaseSummary {
  total: number;
  group_count: number;
  authorized_count: number;
  authorized_group_count: number;
  high_disagreement_count: number;
  aligned_count: number;
  noise_prune_pending_count: number;
  weak_generator_count: number;
  by_status: Record<string, number>;
  by_workflow: Record<string, number>;
  question_types: Record<string, number>;
  authorized_question_types: Record<string, number>;
}

export interface RoutingCaseListResponse {
  cases: RoutingCaseItem[];
  summary: RoutingCaseSummary;
}

export interface IbisOptionCaptureInput {
  option_id: string;
  text: string;
  node_id?: string | null;
  pros_summary?: string[];
  cons_summary?: string[];
  pro_count?: number;
  con_count?: number;
  archived?: boolean;
  kind?: CardKind;
  origin?: NodeOrigin;
  stage?: NodeStage;
  personal_eligible?: boolean;
}

export type CaptureRoutingCasePayload =
  | {
      signal_kind: 'ibis_option_weighing';
      diary_id: string;
      issue_node_id: string;
      selected_option_id: string;
      graph?: ThinkingGraphState;
      options?: IbisOptionCaptureInput[];
      goal?: string | null;
      constraints?: string[];
      energy?: string | null;
      confidence_tier?: PreferenceTier;
      primary_prob?: number | null;
      archived_option_ids?: string[];
      raw_body?: string | null;
      revision_id?: string | null;
      ckpt_id?: string | null;
      gate_prediction?: Record<string, unknown> | null;
      evidence?: Array<Record<string, unknown>>;
      generator_model?: string | null;
      initial_status?: 'draft' | 'needs_review';
    }
  | {
      signal_kind: 'wheel_noise_prune';
      diary_id: string;
      node: ThinkingNode;
      raw_body: string;
      body_retained?: boolean;
      graph?: ThinkingGraphState;
      graph_summary?: string | null;
      issue_node_id?: string | null;
      generator_model?: string | null;
      revision_id?: string | null;
      ckpt_id?: string | null;
      gate_prediction?: Record<string, unknown> | null;
      evidence?: Array<Record<string, unknown>>;
      initial_status?: 'draft' | 'needs_review';
    }
  | {
      signal_kind: 'wheel_diverge_escalation';
      diary_id: string;
      node: ThinkingNode;
      diverge_mode:
        | 'challenge'
        | 'diverge_challenge'
        | 'broad_explore'
        | 'drill_down'
        | 'diverge_drill'
        | 'actionize'
        | 'diverge_action';
      raw_body?: string;
      graph?: ThinkingGraphState;
      graph_summary?: string | null;
      gate_complexity?: number | null;
      generator_model?: string | null;
      revision_id?: string | null;
      ckpt_id?: string | null;
      gate_prediction?: Record<string, unknown> | null;
      evidence?: Array<Record<string, unknown>>;
      initial_status?: 'draft' | 'needs_review';
    }
  | {
      signal_kind: 'sidecar_pin';
      diary_id: string;
      node_id?: string;
      ref_id: string;
      ref_title?: string;
      ref_snippet?: string;
      relation?: RagRelation;
      predicted_relation?: RagRelation | null;
      relation_overridden?: boolean;
      query?: string;
      raw_body?: string;
      target_node?: ThinkingNode | null;
      graph?: ThinkingGraphState;
      graph_summary?: string | null;
      revision_id?: string | null;
      ckpt_id?: string | null;
      gate_prediction?: Record<string, unknown> | null;
      evidence?: Array<Record<string, unknown>>;
      initial_status?: 'draft' | 'needs_review';
    }
  | {
      signal_kind: 'sidecar_dismiss';
      diary_id: string;
      node_id?: string;
      ref_id: string;
      ref_title?: string;
      ref_snippet?: string;
      query?: string;
      raw_body?: string;
      target_node?: ThinkingNode | null;
      revision_id?: string | null;
      ckpt_id?: string | null;
      gate_prediction?: Record<string, unknown> | null;
      evidence?: Array<Record<string, unknown>>;
      initial_status?: 'draft' | 'needs_review';
    };

export interface MirrorPrediction {
  available: boolean;
  source?: 'sglang_decisions' | 'mock' | 'client_provided' | 'unavailable';
  question_id?: string;
  predicted_option_id?: string | null;
  predicted_prob?: number | null;
  selected_option_id?: string | null;
  selected_prob?: number | null;
  probabilities?: Record<string, number>;
  aligned?: boolean | null;
  disagreement_score?: number | null;
  gate_ms?: number | null;
}

export interface CaptureRoutingCaseResponse {
  captured: boolean;
  captured_count: number;
  skipped_reason: string | null;
  retracted_prune_ids: string[];
  cases: RoutingCaseItem[];
  mirror_prediction?: MirrorPrediction | null;
}

export interface RetractNoisePrunePayload {
  diary_id: string;
  trigger_action?: PruneRetractAction;
  quote?: string | null;
  quote_hash?: string | null;
  node_id?: string | null;
  parent_node_id?: string | null;
  issue_node_id?: string | null;
  window_seconds?: number;
  match_diary_window?: boolean;
}

export interface RetractNoisePruneResponse {
  retracted: boolean;
  retracted_count: number;
  retracted_case_ids: string[];
  cases: RoutingCaseItem[];
}

export interface PatchRoutingCasePayload {
  expected_case_version: number;
  selected_option_id?: string | null;
  confidence_tier?: PreferenceTier | null;
  primary_prob?: number | null;
  archived_option_ids?: string[] | null;
  selected_relation?: RagRelation | null;
  gold?: Record<string, RoutingGoldEntry> | null;
  action?: 'approve' | 'reject' | 'revoke' | null;
  training_authorized?: boolean | null;
  prune_resolution?: PruneResolution | null;
}

export type BatchRoutingReviewAction =
  | 'approve'
  | 'reject'
  | 'revoke'
  | 'authorize_training'
  | 'revoke_training';

export interface BatchReviewRoutingCasesPayload {
  case_ids: string[];
  action: BatchRoutingReviewAction;
  training_authorized?: boolean;
  expected_versions?: Record<string, number>;
  include_noise_prune?: boolean;
}

export interface BatchReviewRoutingCasesResponse {
  updated_count: number;
  action: BatchRoutingReviewAction;
  training_authorized: boolean;
  cases: RoutingCaseItem[];
  summary: RoutingCaseSummary;
}

export interface ExportRoutingCasesPayload {
  include_judgments?: boolean;
  include_routing?: boolean;
  diary_ids?: string[] | null;
  workflows?: Array<'personal_choice' | 'graph_choice' | 'thinking_gate' | 'sidecar_rag'> | null;
  response_format?: 'json' | 'zip' | 'jsonl';
}

export interface ExportRoutingCasesResponse {
  cases_jsonl: string;
  cases: Array<Record<string, string>>;
  manifest: Record<string, unknown>;
  case_count: number;
  question_count: number;
  group_count: number;
}

export type StreamPhase = 'idle' | 'pending' | 'gating' | 'streaming' | 'ready' | 'error';

export interface ThinkingTelemetry {
  phase: StreamPhase;
  gateMs: number | null;
  effort: ReasoningEffort;
  thinkingMove: ThinkingMove;
  entryMode: EntryMode;
  topology?: ThinkingTopology;
  topologySource?: TopologySource;
  siblingOrder?: SiblingOrderMode;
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

export interface CardMeta {
  icon: string;
  badge: string;
  accentVar: string;
}

export const CARD_META: Record<CardKind, CardMeta> = {
  issue: { icon: '🎯', badge: '核心议题', accentVar: 'var(--tg-issue)' },
  conclusion: { icon: '💡', badge: '判断结论', accentVar: 'var(--tg-conclusion)' },
  formula: { icon: '∑', badge: '数学公式', accentVar: 'var(--tg-formula)' },
  source: { icon: '📚', badge: '文献源', accentVar: 'var(--tg-source)' },
  fact: { icon: '📌', badge: '事实约束', accentVar: 'var(--tg-fact)' },
  action: { icon: '✅', badge: '行动计划', accentVar: 'var(--tg-action)' },
  option: { icon: '🔀', badge: '备选方案', accentVar: 'var(--tg-option)' },
  pro: { icon: '⚖️', badge: '支撑论据', accentVar: 'var(--tg-pro)' },
  con: { icon: '⚠️', badge: '潜在顾虑', accentVar: 'var(--tg-con)' },
  ghost_question: { icon: '💭', badge: '待思考盲点', accentVar: 'var(--tg-ghost)' },
};

export const MAX_TAG_LENGTH = 12;
export const MAX_ICON_LENGTH = 8;
/** HTML input maxLength 按 UTF-16 码元截断，需足够容纳 8 码点复合 ZWJ Emoji（如 👨‍👩‍👧‍👦 = 7 码点 / 11 码元）。 */
export const MAX_ICON_INPUT_UTF16_LENGTH = 24;

const GENERIC_EMPTY_CARD_TAGS = new Set([
  '卡片',
  '节点',
  '语义卡片',
  '思考卡片',
  '内容',
  '条目',
  '标签',
  'card',
  'node',
  'tag',
  'null',
  'none',
  'n/a',
]);

const CJK_OR_KANA_HANGUL_RE = /[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\uac00-\ud7af]/u;
const TAG_WRAP_EDGE_RE = /^[\s[\]【】「」『』（）()<>《》:：·\-—_]+|[\s[\]【】「」『』（）()<>《》:：·\-—_]+$/gu;
const TAG_ALLOWED_CHAR_RE = /[\p{L}\p{N}\s\-/+&·]/u;
const CONTROL_ONLY_CHAR_RE = /^\p{C}+$/u;

function isRegionalIndicatorCp(cp: number): boolean {
  return cp >= 0x1f1e6 && cp <= 0x1f1ff;
}

function isIconContinuationChar(ch: string): boolean {
  const cp = ch.codePointAt(0) ?? 0;
  if (cp === 0xfe0e || cp === 0xfe0f || cp === 0x20e3) return true;
  if (cp >= 0x1f3fb && cp <= 0x1f3ff) return true;
  if (cp >= 0xe0020 && cp <= 0xe007f) return true;
  return /\p{M}/u.test(ch);
}

/**
 * 提取并校验单个视觉图标（Emoji 或学科符号，如 🩺 / ∑ / ⚡）；
 * 若误填普通英文单词、汉字或超长乱码，安全回退为空字符串。
 */
export function cleanCardIcon(raw: unknown): string {
  if (typeof raw !== 'string') return '';
  const trimmed = raw.trim();
  if (!trimmed) return '';
  const firstToken = trimmed.split(/\s+/u)[0] ?? '';
  if (!firstToken) return '';

  const cps = Array.from(firstToken);
  if (cps.length === 0) return '';
  let end = 1;
  const firstCp = cps[0]!.codePointAt(0) ?? 0;
  const secondCp = cps.length >= 2 ? (cps[1]!.codePointAt(0) ?? 0) : 0;
  if (isRegionalIndicatorCp(firstCp) && cps.length >= 2 && isRegionalIndicatorCp(secondCp)) {
    end = 2;
  } else {
    while (end < cps.length) {
      const ch = cps[end]!;
      const cp = ch.codePointAt(0) ?? 0;
      if (isIconContinuationChar(ch)) {
        end += 1;
        continue;
      }
      if (cp === 0x200d && end + 1 < cps.length) {
        end += 2;
        continue;
      }
      break;
    }
  }

  const clusterCps = cps.slice(0, end);
  if (clusterCps.length === 0 || clusterCps.length > MAX_ICON_LENGTH) return '';
  const cluster = clusterCps.join('');
  if (CJK_OR_KANA_HANGUL_RE.test(cluster)) return '';
  const hasKeycap = cluster.includes('\u20e3');
  if (
    !hasKeycap &&
    clusterCps.some((ch) => {
      const cp = ch.codePointAt(0) ?? 0;
      return cp >= 0x21 && cp <= 0x7e;
    })
  ) {
    return '';
  }
  if (CONTROL_ONLY_CHAR_RE.test(cluster)) return '';
  return cluster;
}

const PICTOGRAPHIC_EMOJI_RE = /[\p{Extended_Pictographic}\u23E9-\u23FA\uFE0F\u200D]+/gu;

/**
 * 剥离文本中的彩色 Emoji 象形图标与组合序列，保留数学与学科符号（如 ∑ / ≤ / ≡ / → / ×）及正常标点。
 */
export function stripEmojiText(raw: string): string {
  if (!raw) return '';
  return raw.replace(PICTOGRAPHIC_EMOJI_RE, '').replace(/[ \t]{2,}/g, ' ').trim();
}

/**
 * 清洗动态卡片主题标签（剥离外层括号、混入的前导 Emoji 与泛化废词，上限 12 个 Unicode 字符）。
 */
export function cleanCardTag(raw: unknown): string {
  if (typeof raw !== 'string') return '';
  let text = raw.replace(/\s+/gu, ' ').trim().replace(TAG_WRAP_EDGE_RE, '');
  if (!text) return '';
  const leadingIcon = cleanCardIcon(text);
  if (leadingIcon && text.startsWith(leadingIcon)) {
    const rest = text.slice(leadingIcon.length).replace(TAG_WRAP_EDGE_RE, '');
    if (!rest) return '';
    text = rest;
  }
  const kept: string[] = [];
  for (const ch of Array.from(text)) {
    if (TAG_ALLOWED_CHAR_RE.test(ch)) {
      kept.push(ch);
    }
  }
  const normalized = kept
    .join('')
    .replace(/\s+/gu, ' ')
    .replace(/^[\s\-/+&·]+|[\s\-/+&·]+$/gu, '');
  if (!normalized) return '';
  const clamped = Array.from(normalized).slice(0, MAX_TAG_LENGTH).join('').trim();
  if (!clamped || GENERIC_EMPTY_CARD_TAGS.has(clamped.toLowerCase())) {
    return '';
  }
  return clamped;
}

/** 安全读取卡片底层原型元信息；历史脏数据或未知 kind 一律回退至 fact，防止运行时 TypeError 白屏。 */
export function getCardMeta(kind: unknown): CardMeta {
  if (typeof kind === 'string' && Object.hasOwn(CARD_META, kind)) {
    return CARD_META[kind as CardKind];
  }
  return CARD_META.fact;
}

const OVERTURNED_CONCLUSION_TAGS = new Set(['已被推翻', '已推翻', '已废弃', '已作废']);
const OVERTURNED_CONCLUSION_ICON = '↩️';
const OVERTURNED_ALLOWED_ICONS = new Set([OVERTURNED_CONCLUSION_ICON, '🚫']);

/** 判断结论卡是否已被后序思考推翻/替代（供弱化配色、划线与回退图标共用）。 */
export function isOverturnedConclusionNode(
  node: Pick<ThinkingNode, 'kind' | 'tag'> | null | undefined,
): boolean {
  if (!node || node.kind !== 'conclusion') return false;
  const tag = cleanCardTag(node.tag);
  return Boolean(tag && OVERTURNED_CONCLUSION_TAGS.has(tag));
}

/**
 * 读取卡片面向用户展示的元信息：
 * 底层色系 accentVar 锚定在 kind 原型，图标与角色标签优先展示模型直出或用户自定义的 icon / tag，缺省平滑回退。
 */
export function getCardDisplayMeta(
  node: Pick<ThinkingNode, 'kind' | 'tag' | 'icon'> | null | undefined,
): CardMeta {
  const base = getCardMeta(node?.kind);
  if (!node) return base;
  const customIcon = cleanCardIcon(node.icon);
  const customTag = cleanCardTag(node.tag);
  const isOverturned = isOverturnedConclusionNode(node);
  const resolvedIcon = isOverturned
    ? OVERTURNED_ALLOWED_ICONS.has(customIcon)
      ? customIcon
      : OVERTURNED_CONCLUSION_ICON
    : customIcon || base.icon;
  if (!customIcon && !customTag && !isOverturned) return base;
  return {
    icon: resolvedIcon,
    badge: customTag || base.badge,
    accentVar: base.accentVar,
  };
}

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

export const TOPOLOGY_LABELS: Record<ThinkingTopology, string> = {
  concept_hierarchy: '概念拆解',
  causal_derivation: '公式推导',
  tradeoff_decision: '方案权衡',
  action_breakdown: '行动拆解',
  free_reflection: '复盘梳理',
};

export const TOPOLOGY_TO_SIBLING_ORDER: Record<ThinkingTopology, SiblingOrderMode> = {
  concept_hierarchy: 'document_order',
  causal_derivation: 'document_order',
  tradeoff_decision: 'semantic_kind',
  action_breakdown: 'semantic_kind',
  free_reflection: 'semantic_kind',
};

export function resolveTopologyFromEntryMode(entryMode: EntryMode | undefined): ThinkingTopology {
  if (entryMode === 'daily_plan') return 'action_breakdown';
  if (entryMode === 'decision') return 'tradeoff_decision';
  return 'free_reflection';
}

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

export const RAG_RELATION_ORDER: readonly RagRelation[] = [
  'similar_case',
  'view_shift',
  'archived_attempt',
];

export const PREFERENCE_TIER_OPTIONS: ReadonlyArray<{
  tier: PreferenceTier;
  label: string;
  shortProb: string;
  hint: string;
}> = [
  { tier: 'close_call', label: '难分高下', shortProb: '≈54%', hint: '两个方案都合理，仅微弱倾向首选' },
  { tier: 'slight', label: '略微倾向', shortProb: '70%', hint: '有倾向，但备选仍有明显吸引力' },
  { tier: 'clear', label: '明确倾向', shortProb: '85%', hint: '权衡利弊后已有清晰主次（默认）' },
  { tier: 'decisive', label: '果断拍板', shortProb: '95%', hint: '备选已被证伪或明确放弃' },
];

export const ROUTING_WORKFLOW_LABELS: Record<RoutingWorkflow, string> = {
  graph_choice: '图谱方案权衡',
  thinking_gate: '网关思考路由',
  sidecar_rag: '旁路参考筛选',
};

export const ROUTING_SIGNAL_LABELS: Record<RoutingSignalKind, string> = {
  ibis_option_weighing: 'IBIS 方案拍板',
  wheel_diverge_escalation: '深挖升级纠偏',
  wheel_noise_prune: '删废卡纠偏',
  sidecar_pin: '引入历史参考',
  sidecar_dismiss: '忽略无关参考',
};

export const EMPTY_GRAPH: ThinkingGraphState = { nodes: [], edges: [] };

/**
 * 基于预切分 Unicode Code Point 数组做 O(quote_len) 切片校验（单帧对多张卡片批量校验零重复 Array.from(rawText)）。
 */
export function verifyCodePointEvidenceFromPoints(
  chars: readonly string[],
  evidence: EvidenceSpan | undefined,
): boolean {
  if (!evidence || chars.length === 0) return false;
  if (evidence.source_type === 'inbox_doc') return false;
  const { start, end, quote } = evidence;
  if (!Number.isInteger(start) || !Number.isInteger(end) || !quote) return false;
  if (start < 0 || end <= start || end > chars.length) return false;
  return chars.slice(start, end).join('') === quote;
}

/** 将 Unicode Code Point 偏移精确换算为 UTF-16 字符串索引（越界时收敛至 rawText.length）。 */
export function codePointToUtf16Offset(rawText: string, cpOffset: number): number {
  if (cpOffset <= 0 || !rawText) return 0;
  let cp = 0;
  let idx = 0;
  const len = rawText.length;
  while (idx < len && cp < cpOffset) {
    const code = rawText.codePointAt(idx);
    idx += code !== undefined && code > 0xffff ? 2 : 1;
    cp += 1;
  }
  return idx;
}

/**
 * 与 JudgmentAnimation.tsx 同源的 Unicode Code Point 精确切片校验（零整篇 Array.from 分配），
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
  if (start < 0 || end <= start) return null;

  let cp = 0;
  let idx = 0;
  const len = rawText.length;
  while (idx < len && cp < start) {
    const code = rawText.codePointAt(idx);
    idx += code !== undefined && code > 0xffff ? 2 : 1;
    cp += 1;
  }
  if (cp < start) return null;
  const utf16Start = idx;

  while (idx < len && cp < end) {
    const code = rawText.codePointAt(idx);
    idx += code !== undefined && code > 0xffff ? 2 : 1;
    cp += 1;
  }
  if (cp < end) return null;
  const utf16End = idx;

  if (rawText.slice(utf16Start, utf16End) !== quote) return null;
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

/** 统计某节点下所有实线子孙节点数量（排除未采纳候选与待思考盲点，不受折叠状态影响，单遍 O(N) 邻接遍历）。 */
export function countSolidDescendants(graph: ThinkingGraphState, nodeId: string): number {
  const childrenByParent = new Map<string, ThinkingNode[]>();
  for (const node of graph.nodes) {
    if (!node.parent_id) continue;
    const bucket = childrenByParent.get(node.parent_id);
    if (bucket) bucket.push(node);
    else childrenByParent.set(node.parent_id, [node]);
  }
  const visited = new Set<string>([nodeId]);
  const queue: ThinkingNode[] = [...(childrenByParent.get(nodeId) ?? [])];
  let count = 0;
  for (let i = 0; i < queue.length; i += 1) {
    const cur = queue[i]!;
    if (visited.has(cur.id)) continue;
    visited.add(cur.id);
    if (cur.stage !== 'candidate' && cur.kind !== 'ghost_question') {
      count += 1;
    }
    const kids = childrenByParent.get(cur.id);
    if (kids) {
      for (const kid of kids) {
        if (!visited.has(kid.id)) queue.push(kid);
      }
    }
  }
  return count;
}

/** 计算删除指定节点后的受影响集合：待删节点与将被上提保留的实线子节点（单遍 O(N) 邻接遍历）。 */
export function computeDeleteNodeImpact(
  graph: ThinkingGraphState,
  nodeId: string,
  cascade = false,
): DeleteNodeImpact {
  const childrenByParent = new Map<string, ThinkingNode[]>();
  for (const node of graph.nodes) {
    if (!node.parent_id) continue;
    const bucket = childrenByParent.get(node.parent_id);
    if (bucket) bucket.push(node);
    else childrenByParent.set(node.parent_id, [node]);
  }

  const removedIds = new Set<string>([nodeId]);
  const promotedIds = new Set<string>();
  const queue: string[] = [nodeId];
  for (let i = 0; i < queue.length; i += 1) {
    const pid = queue[i]!;
    const kids = childrenByParent.get(pid);
    if (!kids) continue;
    for (const child of kids) {
      if (removedIds.has(child.id)) continue;
      const shouldCascadeChild =
        cascade || child.kind === 'ghost_question' || child.stage === 'candidate';
      if (shouldCascadeChild) {
        removedIds.add(child.id);
        queue.push(child.id);
      } else {
        promotedIds.add(child.id);
      }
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
    const hasExplicitTag = Object.hasOwn(op, 'tag');
    const cleanedOpTag = hasExplicitTag ? cleanCardTag(op.tag) : '';
    const hasExplicitIcon = Object.hasOwn(op, 'icon');
    const cleanedOpIcon = hasExplicitIcon ? cleanCardIcon(op.icon) : '';
    const hasExplicitLatex = Object.hasOwn(op, 'latex');
    const cleanedOpLatex =
      typeof op.latex === 'string' ? normalizeLatexInput(op.latex) : '';
    const hasExplicitDevStatus = Object.hasOwn(op, 'dev_status');
    const cleanedDevStatus =
      op.dev_status && op.dev_status in DEV_STATUS_META ? op.dev_status : undefined;
    if (existingIndex >= 0 && existing) {
      const sameKind = existing.kind === op.kind;
      const nextTag = hasExplicitTag
        ? cleanedOpTag || undefined
        : sameKind
          ? existing.tag
          : undefined;
      const nextIcon = hasExplicitIcon
        ? cleanedOpIcon || undefined
        : sameKind
          ? existing.icon
          : undefined;
      const nextLatex = hasExplicitLatex
        ? cleanedOpLatex || undefined
        : sameKind
          ? existing.latex
          : undefined;
      const nextDevStatus = hasExplicitDevStatus ? cleanedDevStatus : existing.dev_status;
      nodes[existingIndex] = {
        ...existing,
        id: op.id,
        kind: op.kind,
        tag: nextTag,
        icon: nextIcon,
        label: op.label,
        parent_id: op.parent_id,
        evidence: op.evidence ?? existing.evidence,
        insert_skeleton:
          op.kind === 'ghost_question'
            ? (op.insert_skeleton ?? existing.insert_skeleton)
            : undefined,
        origin: op.origin ?? existing.origin,
        stage: op.stage ?? existing.stage,
        dev_status: nextDevStatus,
        note: op.note ?? existing.note,
        ai_review:
          op.ai_review ?? (sameKind ? existing.ai_review : undefined),
        latex: nextLatex,
        ref_doc_ids: op.ref_doc_ids ?? existing.ref_doc_ids,
      };
    } else {
      nodes.push({
        id: op.id,
        kind: op.kind,
        ...(cleanedOpTag ? { tag: cleanedOpTag } : {}),
        ...(cleanedOpIcon ? { icon: cleanedOpIcon } : {}),
        label: op.label,
        parent_id: op.parent_id,
        evidence: op.evidence,
        insert_skeleton: op.insert_skeleton,
        origin: op.origin,
        stage: op.stage,
        ...(cleanedDevStatus ? { dev_status: cleanedDevStatus } : {}),
        note: op.note,
        ai_review: op.ai_review,
        latex: cleanedOpLatex || undefined,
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
    let src = op.from;
    let dst = op.to;
    let edgeId = op.id;
    if (!src || !dst || src === dst) {
      return prev;
    }
    let flippedFromReverse = false;
    if (op.edge_kind !== 'reference_link') {
      const dstNode = prev.nodes.find((n) => n.id === dst);
      if (dstNode && dstNode.parent_id !== src) {
        const srcNode = prev.nodes.find((n) => n.id === src);
        if (srcNode && srcNode.parent_id === dst) {
          // 模型将父子边方向写反（如子节点 -> 根节点）：自动翻转为正向父子边并保留 relation
          src = op.to;
          dst = op.from;
          edgeId = `e_${src}_${dst}`;
          flippedFromReverse = true;
        } else {
          return prev;
        }
      }
    }
    const edges = [...prev.edges];
    const idx = edges.findIndex(
      (e) => e.id === edgeId || (e.from === src && e.to === dst),
    );
    if (idx >= 0) {
      const existing = edges[idx];
      const nextRelation =
        flippedFromReverse && !op.relation && existing?.relation
          ? existing.relation
          : op.relation;
      edges[idx] = {
        ...existing,
        id: edgeId,
        from: src,
        to: dst,
        relation: nextRelation,
        edge_kind: op.edge_kind ?? existing?.edge_kind,
      };
    } else {
      edges.push({
        id: edgeId,
        from: src,
        to: dst,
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

export const DEFAULT_TREE_RELATION_BY_KIND: Partial<Record<CardKind, string>> = {
  fact: '补充知识',
  conclusion: '核心判断',
  formula: '公式推导',
  issue: '拆解子问题',
  option: '备选方案',
  pro: '支持论据',
  con: '风险顾虑',
  action: '落地行动',
  source: '文献依据',
};

export const MAX_LATEX_LENGTH = 600;
export const MIN_COMPACT_FORMULA_SCALE = 0.68;

/**
 * 计算卡片缩略态数学公式的自适应字号缩放系数：
 * - 基于布局像素（免疫画布 transform zoom）将自然宽度缩排至容器可用宽度内；
 * - 未溢出时返回 1；超出最小可读下限（0.68）时保持下限并交由横向滚动 + 渐隐提示接管。
 */
export function computeCompactFormulaScale(
  naturalWidth: number,
  containerWidth: number,
  minScale = MIN_COMPACT_FORMULA_SCALE,
): number {
  if (
    !Number.isFinite(naturalWidth) ||
    !Number.isFinite(containerWidth) ||
    naturalWidth <= 0 ||
    containerWidth <= 0
  ) {
    return 1;
  }
  if (naturalWidth <= containerWidth) return 1;
  const raw = (containerWidth / naturalWidth) * 0.97;
  const floored = Math.floor(raw * 100) / 100;
  return Math.max(minScale, Math.min(1, floored));
}

export interface FormulaWheelMetrics {
  scrollWidth: number;
  clientWidth: number;
  scrollHeight: number;
  clientHeight: number;
}

export interface FormulaWheelEventLike {
  deltaX: number;
  deltaY: number;
  shiftKey: boolean;
  ctrlKey: boolean;
  metaKey: boolean;
}

/**
 * 判定滚轮事件是否应由溢出公式容器独占消费（挂载 nowheel 隔离 ReactFlow panOnScroll）：
 * - Ctrl/Meta 捏合缩放始终放行给画布缩放；
 * - 横向溢出且具备横向滚轮意图（deltaX != 0 或 Shift+deltaY）时隔离；
 * - 纵向溢出且存在纵向滚轮（deltaY != 0）时隔离。
 */
export function shouldIsolateFormulaWheel(
  metrics: FormulaWheelMetrics,
  event: FormulaWheelEventLike,
): boolean {
  if (event.ctrlKey || event.metaKey) return false;
  const canScrollX = metrics.scrollWidth > metrics.clientWidth + 1;
  const canScrollY = metrics.scrollHeight > metrics.clientHeight + 1;
  const hasHorizontalIntent =
    Math.abs(event.deltaX) > 0 || (event.shiftKey && Math.abs(event.deltaY) > 0);
  if (canScrollX && hasHorizontalIntent) return true;
  if (canScrollY && Math.abs(event.deltaY) > 0) return true;
  return false;
}

const CTRL_LATEX_PATTERNS: ReadonlyArray<[RegExp, string]> = [
  [/\x0c(?=[A-Za-z])/g, '\\f'],
  [/\x08(?=[A-Za-z])/g, '\\b'],
  [/\t(?=(?:ext|extrm|extbf|extit|exttt|imes|heta|au|an|o|riangle|ilde|frac)\b)/g, '\\t'],
  [/\r(?=(?:ho|ight|ightarrow|angle|eal|m)\b)/g, '\\r'],
  [/\n(?=(?:eq|e|abla|u|otin|eg|ewline|i)\b)/g, '\\n'],
];
const UNICODE_SUP_MAP: Record<string, string> = {
  '⁰': '0', '¹': '1', '²': '2', '³': '3', '⁴': '4',
  '⁵': '5', '⁶': '6', '⁷': '7', '⁸': '8', '⁹': '9',
  '⁺': '+', '⁻': '-',
};
const UNICODE_SUB_MAP: Record<string, string> = {
  '₀': '0', '₁': '1', '₂': '2', '₃': '3', '₄': '4',
  '₅': '5', '₆': '6', '₇': '7', '₈': '8', '₉': '9',
};
const UNICODE_SUP_RUN_RE = /[⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻]+/g;
const UNICODE_SUB_RUN_RE = /[₀₁₂₃₄₅₆₇₈₉]+/g;
const UNICODE_MATH_TO_LATEX: Record<string, string> = {
  α: '\\alpha', β: '\\beta', γ: '\\gamma', δ: '\\delta',
  ε: '\\epsilon', ϵ: '\\epsilon', ζ: '\\zeta', η: '\\eta',
  θ: '\\theta', ϑ: '\\vartheta', ι: '\\iota', κ: '\\kappa',
  λ: '\\lambda', μ: '\\mu', ν: '\\nu', ξ: '\\xi',
  π: '\\pi', ϖ: '\\varpi', ρ: '\\rho', ϱ: '\\varrho',
  σ: '\\sigma', ς: '\\varsigma', τ: '\\tau', υ: '\\upsilon',
  φ: '\\phi', ϕ: '\\varphi', χ: '\\chi', ψ: '\\psi', ω: '\\omega',
  Γ: '\\Gamma', Δ: '\\Delta', Θ: '\\Theta', Λ: '\\Lambda',
  Ξ: '\\Xi', Π: '\\Pi', Σ: '\\Sigma', Υ: '\\Upsilon',
  Φ: '\\Phi', Ψ: '\\Psi', Ω: '\\Omega',
  '∑': '\\sum', '∏': '\\prod', '∫': '\\int', '∞': '\\infty',
  '∂': '\\partial', '∇': '\\nabla', '∀': '\\forall', '∃': '\\exists',
  '∈': '\\in', '∉': '\\notin', '⊆': '\\subseteq', '⊇': '\\supseteq',
  '⊂': '\\subset', '⊃': '\\supset', '∪': '\\cup', '∩': '\\cap',
  '→': '\\rightarrow', '←': '\\leftarrow', '⇒': '\\Rightarrow',
  '⇐': '\\Leftarrow', '⇔': '\\Leftrightarrow', '↦': '\\mapsto',
  '÷': '\\div', '−': '-', '⋅': '\\cdot', '⋯': '\\cdots', '…': '\\ldots',
  '∼': '\\sim', '≃': '\\simeq', '≡': '\\equiv', '∝': '\\propto',
  '⊥': '\\perp', '∥': '\\parallel', '⟨': '\\langle', '⟩': '\\rangle',
};
const UNICODE_MATH_CHAR_RE = new RegExp(
  `[${Object.keys(UNICODE_MATH_TO_LATEX).map((ch) => ch.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('')}]`,
  'g',
);
const TEXT_BRACE_CMDS = new Set([
  'text', 'textrm', 'textbf', 'textit', 'texttt', 'textsf', 'textup', 'textsl', 'textnormal', 'operatorname',
]);
const KNOWN_LATEX_COMMANDS = new Set([
  'alpha', 'beta', 'gamma', 'delta', 'epsilon', 'varepsilon', 'zeta', 'eta',
  'theta', 'vartheta', 'iota', 'kappa', 'varkappa', 'lambda', 'mu', 'nu', 'xi',
  'omicron', 'pi', 'varpi', 'rho', 'varrho', 'sigma', 'varsigma', 'tau', 'upsilon',
  'phi', 'varphi', 'chi', 'psi', 'omega', 'Gamma', 'Delta', 'Theta', 'Lambda',
  'Xi', 'Pi', 'Sigma', 'Upsilon', 'Phi', 'Psi', 'Omega', 'digamma',
  'varGamma', 'varDelta', 'varTheta', 'varLambda', 'varXi', 'varPi', 'varSigma',
  'varUpsilon', 'varPhi', 'varPsi', 'varOmega',
  'frac', 'dfrac', 'tfrac', 'cfrac', 'sqrt', 'binom', 'dbinom', 'tbinom', 'choose',
  'atop', 'over', 'begin', 'end', 'left', 'right', 'middle', 'big', 'Big', 'bigg',
  'Bigg', 'bigl', 'bigr', 'bigm', 'Bigr', 'Bigl', 'Bigm', 'biggl', 'biggr', 'biggm',
  'Biggl', 'Biggr', 'Biggm', 'newline', 'cr', 'hline', 'substack', 'boxed',
  'text', 'textrm', 'textbf', 'textit', 'texttt', 'textsf', 'textup', 'textsl',
  'textmd', 'textnormal', 'emph', 'mathrm', 'mathbf', 'mathcal', 'mathbb', 'mathfrak',
  'mathsf', 'mathtt', 'mathit', 'mathnormal', 'boldsymbol', 'bm', 'pmb', 'rm', 'bf',
  'it', 'sf', 'tt', 'cal', 'operatorname', 'operatornamewithlimits', 'limits',
  'nolimits', 'displaylimits', 'displaystyle', 'textstyle', 'scriptstyle',
  'scriptscriptstyle', 'color', 'textcolor', 'cancel', 'bcancel', 'xcancel',
  'sum', 'prod', 'coprod', 'int', 'iint', 'iiint', 'oint', 'bigcup', 'bigcap',
  'bigoplus', 'bigotimes', 'bigvee', 'bigwedge', 'bigsqcup', 'bigodot', 'biguplus',
  'lim', 'liminf', 'limsup', 'log', 'ln', 'lg', 'exp', 'sin', 'cos', 'tan', 'cot',
  'sec', 'csc', 'arcsin', 'arccos', 'arctan', 'sinh', 'cosh', 'tanh', 'coth',
  'max', 'min', 'sup', 'inf', 'arg', 'det', 'dim', 'deg', 'gcd', 'hom', 'ker',
  'Pr', 'mod', 'bmod', 'pmod', 'pod', 'erf', 'erfc',
  'le', 'leq', 'leqslant', 'leqq', 'ge', 'geq', 'geqslant', 'geqq', 'ne', 'neq',
  'approx', 'equiv', 'sim', 'simeq', 'cong', 'propto', 'doteq', 'triangleq',
  'asymp', 'prec', 'succ', 'preceq', 'succeq', 'll', 'gg', 'lesssim', 'gtrsim',
  'in', 'notin', 'ni', 'subset', 'subseteq', 'subsetneq', 'supset', 'supseteq',
  'supsetneq', 'sqsubset', 'sqsubseteq', 'sqsupset', 'sqsupseteq', 'cup', 'cap',
  'setminus', 'smallsetminus', 'uplus', 'sqcup', 'sqcap', 'emptyset', 'varnothing',
  'forall', 'exists', 'nexists', 'not', 'neg', 'lnot', 'land', 'lor', 'wedge', 'vee',
  'mid', 'nmid', 'perp', 'parallel', 'models', 'vdash', 'dashv',
  'cdot', 'cdots', 'ldots', 'vdots', 'ddots', 'dots', 'dotsb', 'dotsc', 'dotsi',
  'dotsm', 'dotso', 'times', 'div', 'pm', 'mp', 'oplus', 'otimes', 'odot', 'circ',
  'bullet', 'star', 'dagger', 'ddagger', 'diamond', 'bigcirc', 'nabla', 'partial',
  'infty', 'ell', 'hbar', 'hslash', 'Re', 'Im', 'aleph', 'wp', 'prime', 'imath',
  'jmath', 'top', 'bot', 'surd', 'angle', 'triangle', 'triangledown', 'triangleleft',
  'triangleright', 'square', 'blacksquare', 'Box', 'Diamond', 'lozenge', 'checkmark',
  'flat', 'natural', 'sharp', 'degree', 'bowtie', 'frown', 'smile', 'wr', 'colon',
  'to', 'mapsto', 'longmapsto', 'rightarrow', 'leftarrow', 'leftrightarrow',
  'Rightarrow', 'Leftarrow', 'Leftrightarrow', 'implies', 'iff', 'impliedby',
  'longleftarrow', 'longrightarrow', 'longleftrightarrow', 'Longleftarrow',
  'Longrightarrow', 'Longleftrightarrow', 'uparrow', 'downarrow', 'updownarrow',
  'Uparrow', 'Downarrow', 'Updownarrow', 'hookrightarrow', 'hookleftarrow',
  'xrightarrow', 'xleftarrow', 'nearrow', 'searrow', 'swarrow', 'nwarrow',
  'lfloor', 'rfloor', 'lceil', 'rceil', 'langle', 'rangle', 'lvert', 'rvert',
  'lVert', 'rVert', 'vert', 'Vert', 'backslash', 'overline', 'underline',
  'overbrace', 'underbrace', 'overset', 'underset', 'stackrel', 'hat', 'widehat',
  'tilde', 'widetilde', 'bar', 'vec', 'dot', 'ddot', 'dddot', 'check', 'acute',
  'grave', 'breve', 'mathring', 'overrightarrow', 'overleftarrow',
  'underrightarrow', 'underleftarrow',
  'quad', 'qquad', 'enspace', 'thinspace', 'medspace', 'thickspace', 'negthinspace',
  'hspace', 'vspace', 'kern', 'mkern', 'phantom', 'hphantom', 'vphantom', 'tag',
  'tiny', 'scriptsize', 'footnotesize', 'small', 'normalsize', 'large', 'Large',
  'LARGE', 'huge', 'Huge', 'mathclap', 'mathllap', 'mathrlap', 'llap', 'rlap', 'clap',
]);

const BARE_BRACE_CMD_RE =
  /(?<![\\A-Za-z])(text|textrm|textbf|textit|texttt|mathrm|mathbf|mathcal|mathbb|operatorname|frac|dfrac|tfrac|sqrt|overline|underline|widehat|hat|bar|tilde|vec)\s*\{/g;

const BARE_LATEX_COMMANDS = [
  'subseteq', 'supseteq', 'subset', 'supset',
  'rightarrow', 'leftarrow', 'Rightarrow', 'Leftarrow', 'implies', 'iff', 'mapsto',
  'varepsilon', 'vartheta', 'varpi', 'varrho', 'varsigma', 'varphi',
  'epsilon', 'lambda', 'partial', 'approx', 'propto', 'forall', 'exists',
  'cdots', 'ldots', 'nabla', 'infty', 'equiv', 'simeq', 'times', 'notin',
  'qquad', 'quad', 'cdot', 'dots', 'leq', 'geq', 'neq', 'pm', 'mp',
  'Gamma', 'Delta', 'Theta', 'Lambda', 'Sigma', 'Upsilon', 'Phi', 'Psi', 'Omega',
  'alpha', 'gamma', 'delta', 'theta', 'kappa', 'sigma', 'omega',
  'beta', 'zeta', 'iota', 'upsilon', 'eta', 'rho', 'tau', 'phi', 'chi', 'psi', 'mu', 'nu', 'xi', 'pi',
  'le', 'ge', 'ne',
] as const;

const CONTEXTUAL_BARE_REL_COMMANDS: ReadonlySet<string> = new Set(['le', 'ge', 'ne']);
const NON_OPERAND_LATEX_CMDS: ReadonlySet<string> = new Set([
  'quad', 'qquad', 'enspace', 'thinspace', 'medspace', 'thickspace',
  'frac', 'dfrac', 'tfrac', 'cfrac', 'sqrt',
  'text', 'textrm', 'textbf', 'textit', 'texttt', 'operatorname',
  'left', 'right', 'le', 'leq', 'ge', 'geq', 'ne', 'neq',
  'approx', 'equiv', 'sim', 'simeq', 'propto',
  'to', 'mapsto', 'rightarrow', 'leftarrow', 'Rightarrow', 'Leftarrow', 'implies', 'iff',
  'in', 'notin', 'subset', 'subseteq', 'supset', 'supseteq',
  'cdot', 'times', 'div', 'pm', 'mp', 'sum', 'prod', 'int', 'lim',
]);

const BARE_LATEX_CMD_RE = new RegExp(
  `(?<![\\\\A-Za-z])(${BARE_LATEX_COMMANDS.join('|')})(?![A-Za-z])`,
  'g',
);
const ASCII_MATH_OP_RE = /(?<!\\)\b(softmax|argmax|argmin)\s*\(/g;
const LATEX_TEXT_SPAN_RE = /(\\(?:text|textrm|texttt|textbf|textit)\s*\{[^{}]*\})/;
const LATEX_PROTECTED_SPAN_RE =
  /(\\(?:text|textrm|texttt|textbf|textit|mathrm|operatorname)\s*\{[^{}]*\})/;
const LATEX_WRAPPED_CMD_RE =
  /\\(?:text|textrm|texttt|textbf|textit|mathrm|operatorname|mathbf|mathit|mathsf|mathtt)\s*$/;
const SNAKE_IDENT_TOKEN_RE =
  /(?<![\\A-Za-z0-9_])[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+(?![A-Za-z0-9_])/g;
const BARE_UNIT_TOKEN_RE =
  /(?<![A-Za-z_])(\d+(?:\.\d+)?)\s*(GiB|MiB|KiB|TiB|PiB|GB\/s|MB\/s|KB\/s|tok\/s|GB|MB|KB|TB|PB|kHz|MHz|GHz|Hz|ms|us|ns|fps|QPS|TPS)(?![A-Za-z0-9_])/g;
const BARE_ENGLISH_CONNECTOR_RE =
  /(?:\s*[,;]\s*(?:[Ww]hen|[Ww]here|otherwise|given|then|if|and)|\s+(?:when|where|otherwise|given|then|if|and))(?:\s*[,;]\s*|\s+)/g;
const MATH_LIKE_CONTENT_RE = /[=<>+\-*/^_\\]|(?<![A-Za-z])[A-Za-z](?![A-Za-z])/;
const PURE_NUMERIC_CONST_RE = /^-?\d+(?:\.\d+)?$/;
const PURE_MATH_GAP_RE = /^[=+\-*/<>≤≥≠≈→⇒↔]+$/;
const HAS_CJK_RE = /[\u4e00-\u9fff]/;
const TRAILING_PARTIAL_CMD_RE = /\\[A-Za-z]*$/;
const FRAC_CMD_RE = /\\(?:frac|dfrac|tfrac)(?![A-Za-z])/g;
const SQRT_CMD_RE = /\\sqrt(?![A-Za-z])/g;
const ASCII_REL_REPLACEMENTS: ReadonlyArray<[string, string]> = [
  ['<=', ' \\le '],
  ['>=', ' \\ge '],
  ['!=', ' \\ne '],
  ['≤', ' \\le '],
  ['≥', ' \\ge '],
  ['≠', ' \\ne '],
  ['≈', ' \\approx '],
  ['·', ' \\cdot '],
  ['×', ' \\times '],
  ['±', ' \\pm '],
];

function restoreJsonEscapedLatex(raw: string): string {
  let text = raw;
  for (const [pat, repl] of CTRL_LATEX_PATTERNS) {
    text = text.replace(pat, repl);
  }
  return text
    .replace(/\x0c/g, ' ')
    .replace(/\x08/g, '')
    .replace(/\r\n/g, '\n')
    .replace(/\r/g, '\n');
}

function stripOuterLatexDelimiters(raw: string): string {
  let text = raw.trim();
  for (let i = 0; i < 2; i += 1) {
    if (text.length >= 4 && text.startsWith('$$') && text.endsWith('$$')) {
      text = text.slice(2, -2).trim();
    } else if (text.length >= 4 && text.startsWith('\\[') && text.endsWith('\\]')) {
      text = text.slice(2, -2).trim();
    } else if (text.length >= 4 && text.startsWith('\\(') && text.endsWith('\\)')) {
      text = text.slice(2, -2).trim();
    } else if (
      text.length >= 2 &&
      text.startsWith('$') &&
      text.endsWith('$') &&
      !text.includes('\n') &&
      !text.slice(1, -1).includes('$')
    ) {
      text = text.slice(1, -1).trim();
    } else {
      break;
    }
  }
  return text;
}

function isUnescapedAt(text: string, pos: number): boolean {
  let backslashes = 0;
  for (let k = pos - 1; k >= 0 && text[k] === '\\'; k -= 1) {
    backslashes += 1;
  }
  return backslashes % 2 === 0;
}

function stripLatexTextSpans(expr: string): string {
  return expr.replace(new RegExp(LATEX_TEXT_SPAN_RE.source, 'g'), ' ');
}

function hasBalancedBraces(expr: string): boolean {
  let depth = 0;
  for (let i = 0; i < expr.length; i += 1) {
    if (!isUnescapedAt(expr, i)) continue;
    const ch = expr[i];
    if (ch === '{') {
      depth += 1;
    } else if (ch === '}') {
      depth -= 1;
      if (depth < 0) return false;
    }
  }
  return depth === 0;
}

function consumeBraceGroup(text: string, start: number): { content: string; end: number } | null {
  let pos = start;
  while (pos < text.length && /\s/.test(text[pos] ?? '')) pos += 1;
  if (pos >= text.length || text[pos] !== '{') return null;
  let depth = 1;
  let scan = pos + 1;
  while (scan < text.length && depth > 0) {
    if (isUnescapedAt(text, scan)) {
      if (text[scan] === '{') depth += 1;
      else if (text[scan] === '}') depth -= 1;
    }
    scan += 1;
  }
  if (depth !== 0) return null;
  return { content: text.slice(pos + 1, scan - 1), end: scan };
}

function hasEmptyRequiredMathArg(expr: string): boolean {
  FRAC_CMD_RE.lastIndex = 0;
  let match: RegExpExecArray | null = FRAC_CMD_RE.exec(expr);
  while (match !== null) {
    const first = consumeBraceGroup(expr, match.index + match[0].length);
    if (first !== null) {
      if (!first.content.trim()) return true;
      const second = consumeBraceGroup(expr, first.end);
      if (second !== null && !second.content.trim()) return true;
    }
    match = FRAC_CMD_RE.exec(expr);
  }
  SQRT_CMD_RE.lastIndex = 0;
  match = SQRT_CMD_RE.exec(expr);
  while (match !== null) {
    let pos = match.index + match[0].length;
    while (pos < expr.length && /\s/.test(expr[pos] ?? '')) pos += 1;
    if (pos < expr.length && expr[pos] === '[') {
      const closeBracket = expr.indexOf(']', pos + 1);
      if (closeBracket >= 0) pos = closeBracket + 1;
    }
    const radicand = consumeBraceGroup(expr, pos);
    if (radicand !== null && !radicand.content.trim()) return true;
    match = SQRT_CMD_RE.exec(expr);
  }
  return false;
}

function hasUnknownLatexCommand(expr: string): boolean {
  const n = expr.length;
  let i = 0;
  while (i < n) {
    if (expr[i] !== '\\') {
      i += 1;
      continue;
    }
    if (i + 1 >= n) return true;
    const nxt = expr[i + 1] ?? '';
    if (nxt === '\\') {
      i += 2;
      continue;
    }
    if (/[A-Za-z]/.test(nxt)) {
      let j = i + 2;
      while (j < n && /[A-Za-z]/.test(expr[j] ?? '')) j += 1;
      const cmd = expr.slice(i + 1, j);
      if (!KNOWN_LATEX_COMMANDS.has(cmd)) return true;
      if (TEXT_BRACE_CMDS.has(cmd)) {
        const group = consumeBraceGroup(expr, j);
        if (group !== null) {
          i = group.end;
          continue;
        }
      }
      i = j;
      continue;
    }
    i += 2;
  }
  return false;
}

function isValidFormulaLatex(expr: string, allowUnbalanced = false): boolean {
  const cleaned = expr.trim();
  if (!cleaned) return false;
  const outside = stripLatexTextSpans(cleaned);
  if (HAS_CJK_RE.test(outside)) return false;
  if (!MATH_LIKE_CONTENT_RE.test(outside) && !PURE_NUMERIC_CONST_RE.test(outside.trim())) return false;
  if (hasUnknownLatexCommand(cleaned)) return false;
  if (hasEmptyRequiredMathArg(cleaned)) return false;
  if (!allowUnbalanced && !hasBalancedBraces(cleaned)) return false;
  return true;
}

function extractExplicitMathSpans(text: string): Array<{ start: number; end: number; inner: string }> {
  const spans: Array<{ start: number; end: number; inner: string }> = [];
  const n = text.length;
  let i = 0;
  while (i < n) {
    if (text.startsWith('$$', i) && isUnescapedAt(text, i)) {
      let closeIdx = -1;
      for (let j = i + 2; j < n - 1; j += 1) {
        if (text.startsWith('$$', j) && isUnescapedAt(text, j)) {
          closeIdx = j;
          break;
        }
      }
      if (closeIdx < 0) {
        i += 2;
        continue;
      }
      const inner = text.slice(i + 2, closeIdx).trim();
      if (!inner) {
        i = closeIdx + 2;
        continue;
      }
      if (HAS_CJK_RE.test(stripLatexTextSpans(inner)) || !hasBalancedBraces(inner)) {
        i += 2;
        continue;
      }
      if (isValidFormulaLatex(inner)) {
        spans.push({ start: i, end: closeIdx + 2, inner });
      }
      i = closeIdx + 2;
      continue;
    }

    if (text.startsWith('\\[', i) && isUnescapedAt(text, i)) {
      let closeIdx = -1;
      for (let j = i + 2; j < n - 1; j += 1) {
        if (text.startsWith('\\]', j) && isUnescapedAt(text, j)) {
          closeIdx = j;
          break;
        }
      }
      if (closeIdx < 0) {
        i += 2;
        continue;
      }
      const inner = text.slice(i + 2, closeIdx).trim();
      if (inner && isValidFormulaLatex(inner)) {
        spans.push({ start: i, end: closeIdx + 2, inner });
      }
      i = closeIdx + 2;
      continue;
    }

    if (text.startsWith('\\(', i) && isUnescapedAt(text, i)) {
      let closeIdx = -1;
      for (let j = i + 2; j < n - 1; j += 1) {
        if (text.startsWith('\\)', j) && isUnescapedAt(text, j)) {
          closeIdx = j;
          break;
        }
      }
      if (closeIdx < 0) {
        i += 2;
        continue;
      }
      const inner = text.slice(i + 2, closeIdx).trim();
      if (inner && isValidFormulaLatex(inner)) {
        spans.push({ start: i, end: closeIdx + 2, inner });
      }
      i = closeIdx + 2;
      continue;
    }

    if (text[i] === '$' && isUnescapedAt(text, i) && text[i + 1] !== '$') {
      const maxEnd = Math.min(n, i + 1 + MAX_LATEX_LENGTH + 1);
      let closeIdx = -1;
      for (let j = i + 1; j < maxEnd; j += 1) {
        const ch = text[j];
        if (ch === '\n') break;
        if (ch === '$' && isUnescapedAt(text, j)) {
          if (text[j + 1] === '$') break;
          closeIdx = j;
          break;
        }
      }
      if (closeIdx < 0) {
        i += 1;
        continue;
      }
      const inner = text.slice(i + 1, closeIdx).trim();
      if (!inner) {
        i = closeIdx + 1;
        continue;
      }
      if (HAS_CJK_RE.test(stripLatexTextSpans(inner)) || !hasBalancedBraces(inner)) {
        i += 1;
        continue;
      }
      if (isValidFormulaLatex(inner)) {
        spans.push({ start: i, end: closeIdx + 1, inner });
      }
      i = closeIdx + 1;
      continue;
    }

    i += 1;
  }
  return spans;
}

function stripMixedLatexDelimiters(raw: string): string {
  const outer = stripOuterLatexDelimiters(raw);
  if (!outer) return '';
  const hasUnescapedDollar = /(?<!\\)\$/.test(outer);
  const hasDelim =
    hasUnescapedDollar ||
    outer.includes('\\[') ||
    outer.includes('\\(') ||
    outer.includes('\\]') ||
    outer.includes('\\)');
  if (!hasDelim) return outer;

  const spans = extractExplicitMathSpans(outer);

  if (spans.length === 1) {
    const only = spans[0]!;
    const outside = `${outer.slice(0, only.start)}${outer.slice(only.end)}`.trim();
    if (!outside || HAS_CJK_RE.test(outside) || /^[。！？!?；;，,:.：\s]+$/.test(outside)) {
      return only.inner;
    }
  }
  if (spans.length >= 2) {
    const pieces: string[] = [];
    let prevEnd: number | null = null;
    for (const span of spans) {
      if (prevEnd !== null) {
        const gap = outer.slice(prevEnd, span.start).trim();
        if (gap && !HAS_CJK_RE.test(gap) && PURE_MATH_GAP_RE.test(gap)) {
          pieces.push(` ${gap} `);
        } else {
          pieces.push(' \\quad ');
        }
      }
      pieces.push(span.inner);
      prevEnd = span.end;
    }
    return pieces.join('').trim();
  }
  const fallback = outer.replace(/(?<!\\)\$/g, '').trim();
  return fallback && isValidFormulaLatex(fallback, true) ? fallback : '';
}

function convertNestedAsciiSqrt(seg: string): string {
  const pat = /(?<![\\A-Za-z])sqrt\s*\(/g;
  let out = '';
  let pos = 0;
  while (pos < seg.length) {
    pat.lastIndex = pos;
    const match = pat.exec(seg);
    if (!match) {
      out += seg.slice(pos);
      break;
    }
    out += seg.slice(pos, match.index);
    const openEnd = match.index + match[0].length;
    let depth = 1;
    let scan = openEnd;
    while (scan < seg.length && depth > 0) {
      const ch = seg[scan];
      if (ch === '(') depth += 1;
      else if (ch === ')') depth -= 1;
      scan += 1;
    }
    if (depth === 0) {
      const inner = convertNestedAsciiSqrt(seg.slice(openEnd, scan - 1));
      out += `\\sqrt{${inner}}`;
      pos = scan;
    } else {
      out += seg.slice(match.index, openEnd);
      pos = openEnd;
    }
  }
  return out;
}

function replaceUnicodeMathChars(seg: string): string {
  let cur = seg.replace(UNICODE_SUP_RUN_RE, (run) => {
    const converted = Array.from(run, (ch) => UNICODE_SUP_MAP[ch] ?? ch).join('');
    return converted.length === 1 ? `^${converted}` : `^{${converted}}`;
  });
  cur = cur.replace(UNICODE_SUB_RUN_RE, (run) => {
    const converted = Array.from(run, (ch) => UNICODE_SUB_MAP[ch] ?? ch).join('');
    return converted.length === 1 ? `_${converted}` : `_{${converted}}`;
  });
  return cur.replace(UNICODE_MATH_CHAR_RE, (ch, offset: number, whole: string) => {
    const cmd = UNICODE_MATH_TO_LATEX[ch] ?? ch;
    const nextChar = whole[offset + ch.length] ?? '';
    return cmd.startsWith('\\') && /[A-Za-z]/.test(nextChar) ? `${cmd} ` : cmd;
  });
}

function convertUnicodeSqrt(seg: string): string {
  if (!seg.includes('√')) return seg;
  let out = '';
  let pos = 0;
  const n = seg.length;
  while (pos < n) {
    const idx = seg.indexOf('√', pos);
    if (idx < 0) {
      out += seg.slice(pos);
      break;
    }
    out += seg.slice(pos, idx);
    let scan = idx + 1;
    while (scan < n && /\s/.test(seg[scan] ?? '')) scan += 1;
    if (scan < n && seg[scan] === '(') {
      let depth = 1;
      let j = scan + 1;
      while (j < n && depth > 0) {
        if (seg[j] === '(') depth += 1;
        else if (seg[j] === ')') depth -= 1;
        j += 1;
      }
      if (depth === 0) {
        const inner = convertUnicodeSqrt(seg.slice(scan + 1, j - 1));
        out += `\\sqrt{${inner}}`;
        pos = j;
        continue;
      }
    }
    if (scan < n && seg[scan] === '{') {
      const group = consumeBraceGroup(seg, scan);
      if (group !== null) {
        const inner = convertUnicodeSqrt(group.content);
        out += `\\sqrt{${inner}}`;
        pos = group.end;
        continue;
      }
    }
    const atomMatch = /^(\\[A-Za-z]+|[A-Za-z0-9]+)(?:(_(?:\{[^{}]*\}|[A-Za-z0-9])|\^(?:\{[^{}]*\}|[A-Za-z0-9])))*/.exec(
      seg.slice(scan),
    );
    if (atomMatch) {
      out += `\\sqrt{${atomMatch[0]}}`;
      pos = scan + atomMatch[0].length;
      continue;
    }
    out += '√';
    pos = idx + 1;
  }
  return out;
}

function isStandaloneBareRelOp(
  beforeAll: string,
  seg: string,
  start: number,
  end: number,
  afterAll: string,
): boolean {
  const prevChar = start > 0 ? seg[start - 1] ?? '' : '';
  if (prevChar === '_' || prevChar === '^') return false;
  const nextChar = end < seg.length ? seg[end] ?? '' : '';
  if (/[0-9_]/.test(nextChar)) return false;

  const leftAll = (beforeAll + seg.slice(0, start)).trimEnd();
  if (!leftAll) return false;
  const lastCh = leftAll[leftAll.length - 1] ?? '';
  if (!/[A-Za-z0-9}\])']/.test(lastCh)) return false;
  const prevCmdMatch = /\\([A-Za-z]+)$/.exec(leftAll);
  if (prevCmdMatch && prevCmdMatch[1] && NON_OPERAND_LATEX_CMDS.has(prevCmdMatch[1])) {
    return false;
  }

  const rightAll = (seg.slice(end) + afterAll).trimStart();
  if (!rightAll) return false;
  const firstR = rightAll[0] ?? '';
  return /[A-Za-z0-9\\({[+\-|√]/.test(firstR);
}

function replaceBareLatexCommands(beforeAll: string, seg: string, afterAll: string): string {
  return seg.replace(BARE_LATEX_CMD_RE, (match, cmd: string, offset: number) => {
    if (CONTEXTUAL_BARE_REL_COMMANDS.has(cmd)) {
      if (!isStandaloneBareRelOp(beforeAll, seg, offset, offset + match.length, afterAll)) {
        return cmd;
      }
    }
    return `\\${cmd}`;
  });
}

function isMultiWordUnderscoreIdentifier(token: string): boolean {
  const parts = token.split('_');
  if (parts.length < 2 || parts.some((p) => !p)) return false;
  if (parts.length >= 3) {
    const alphaMulti = parts.filter((p) => p.length >= 2 && /[A-Za-z]/.test(p)).length;
    return alphaMulti >= 2;
  }
  const head = parts[0] ?? '';
  const tail = parts[1] ?? '';
  return (
    head.length >= 2 &&
    tail.length >= 2 &&
    /[A-Za-z]/.test(head) &&
    /[A-Za-z]/.test(tail)
  );
}

/** 将裸露的多词下划线标识符包裹为 \text{...} 并转义 \_，跳过已有文本命令与上下标花括号组。 */
function wrapUnderscoreIdentifiersOutsideProtected(expr: string): string {
  if (!expr.includes('_')) return expr;
  const out: string[] = [];
  const n = expr.length;
  let pos = 0;
  let bufStart = 0;

  const flushPlain = (endIdx: number) => {
    if (endIdx <= bufStart) return;
    const seg = expr.slice(bufStart, endIdx);
    out.push(
      seg.replace(SNAKE_IDENT_TOKEN_RE, (tok) =>
        isMultiWordUnderscoreIdentifier(tok)
          ? `\\text{${tok.replaceAll('_', '\\_')}}`
          : tok,
      ),
    );
  };

  while (pos < n) {
    const ch = expr[pos];
    if ((ch === '_' || ch === '^') && pos + 1 < n && expr[pos + 1] === '{') {
      const group = consumeBraceGroup(expr, pos + 1);
      if (group !== null) {
        flushPlain(pos);
        out.push(expr.slice(pos, group.end));
        pos = group.end;
        bufStart = pos;
        continue;
      }
    }
    if (ch === '{') {
      const prefix = expr.slice(Math.max(0, pos - 24), pos);
      if (LATEX_WRAPPED_CMD_RE.test(prefix)) {
        const group = consumeBraceGroup(expr, pos);
        if (group !== null) {
          flushPlain(pos);
          out.push(expr.slice(pos, group.end));
          pos = group.end;
          bufStart = pos;
          continue;
        }
      }
    }
    if (ch === '\\' && pos + 1 < n && expr[pos + 1] === '_') {
      flushPlain(pos);
      out.push('\\_');
      pos += 2;
      bufStart = pos;
      continue;
    }
    pos += 1;
  }
  flushPlain(n);
  return out.join('');
}

function normalizeAsciiMathOutsideText(expr: string): string {
  const withBraces = expr.replace(BARE_BRACE_CMD_RE, '\\$1{');
  const parts = withBraces.split(LATEX_PROTECTED_SPAN_RE);
  const out: string[] = [];
  for (let idx = 0; idx < parts.length; idx += 1) {
    const seg = parts[idx] ?? '';
    if (idx % 2 === 1 || !seg) {
      out.push(seg);
      continue;
    }
    let cur = replaceUnicodeMathChars(seg);
    cur = convertUnicodeSqrt(cur);
    cur = convertNestedAsciiSqrt(cur);
    cur = cur.replace(ASCII_MATH_OP_RE, '\\operatorname{$1}(');
    for (const [src, dst] of ASCII_REL_REPLACEMENTS) {
      cur = cur.replaceAll(src, dst);
    }
    cur = cur.replace(BARE_ENGLISH_CONNECTOR_RE, (tok) =>
      tok.includes(',') || tok.includes(';') ? '; \\quad ' : ' \\quad ',
    );
    const beforeAll = out.join('');
    const afterAll = parts.slice(idx + 1).join('');
    cur = replaceBareLatexCommands(beforeAll, cur, afterAll);
    cur = cur.replace(BARE_UNIT_TOKEN_RE, '$1\\text{ $2}');
    out.push(cur);
  }
  return wrapUnderscoreIdentifiersOutsideProtected(out.join(''));
}

/** 还原控制字符误转义、剥离单/多段定界符与中文混排、补全缺失反斜杠命令并按 Unicode Code Point 安全截断。 */
export function normalizeLatexInput(raw: string): string {
  let text = restoreJsonEscapedLatex(raw).trim();
  if (!text) return '';
  text = stripMixedLatexDelimiters(text);
  if (!text) return '';
  text = normalizeAsciiMathOutsideText(text);
  if (text.includes('\\begin{')) {
    text = text
      .split('\n')
      .map((line) => line.replace(/\s+$/, ''))
      .join('\n')
      .trim();
  } else {
    text = text.replace(/\s+/g, ' ').trim();
  }
  if (!isValidFormulaLatex(text, true)) return '';
  const chars = Array.from(text);
  if (chars.length <= MAX_LATEX_LENGTH) return text;
  let clipped = chars.slice(0, MAX_LATEX_LENGTH).join('');
  const nextChar = chars[MAX_LATEX_LENGTH] ?? '';
  if (/[A-Za-z]/.test(nextChar) || clipped.endsWith('\\')) {
    clipped = clipped.replace(TRAILING_PARTIAL_CMD_RE, '').trimEnd();
  }
  return clipped;
}

export interface UpdateNodeFieldsPatch {
  label?: string;
  kind?: CardKind;
  tag?: string | null;
  icon?: string | null;
  note?: string | null;
  latex?: string | null;
  origin?: NodeOrigin;
  stage?: NodeStage;
}

export interface UpdateNodeFieldsResult {
  graph: ThinkingGraphState;
  changed: boolean;
  updatedNode: ThinkingNode | null;
}

/** 截断字符串到最多 maxCp 个 Unicode Code Point（与后端 Pydantic max_length 口径一致）。 */
function clampCodePoints(value: string, maxCp: number): string {
  const chars = Array.from(value);
  return chars.length > maxCp ? chars.slice(0, maxCp).join('') : value;
}

const GENERIC_FORMULA_TAGS: ReadonlySet<string> = new Set([
  '核心公式',
  '数学公式',
  '公式推导',
  '公式',
]);

/**
 * 不可变更新指定节点的标题、类型、备注、来源或阶段：
 * - 显式支持清空备注（note 为空字符串或 null 时删除字段，而非沿用旧值）；
 * - 已有公式的 formula 卡片清空 latex 后自动降级为 fact（并清理默认公式标签/∑图标与默认边关系词）；
 * - 若节点为 source / ghost_question，锁定其 kind 不被误改；
 * - 若 kind 改变且父子树边 relation 仍是旧类型的默认关系词，同步更新为新类型关系词。
 */
export function updateNodeFieldsClient(
  prev: ThinkingGraphState,
  nodeId: string,
  patch: UpdateNodeFieldsPatch,
): UpdateNodeFieldsResult {
  const index = prev.nodes.findIndex((n) => n.id === nodeId);
  const existing = index >= 0 ? prev.nodes[index] : undefined;
  if (!existing) {
    return { graph: prev, changed: false, updatedNode: null };
  }

  let nextLabel = existing.label;
  if (patch.label !== undefined) {
    const cleaned = clampCodePoints(patch.label.trim(), 240);
    if (cleaned) {
      nextLabel = cleaned;
    }
  }

  const kindLocked = existing.kind === 'source' || existing.kind === 'ghost_question';
  const requestedKind: CardKind =
    !kindLocked && patch.kind && patch.kind !== 'source' && patch.kind !== 'ghost_question'
      ? patch.kind
      : existing.kind;

  let nextTag = existing.tag ? cleanCardTag(existing.tag) || undefined : undefined;
  if (patch.tag !== undefined) {
    const cleanedTag = patch.tag === null ? '' : cleanCardTag(patch.tag);
    nextTag = cleanedTag || undefined;
  }

  let nextIcon = existing.icon ? cleanCardIcon(existing.icon) || undefined : undefined;
  if (patch.icon !== undefined) {
    const cleanedIcon = patch.icon === null ? '' : cleanCardIcon(patch.icon);
    nextIcon = cleanedIcon || undefined;
  }

  let nextNote = existing.note;
  if (patch.note !== undefined) {
    const cleanedNote =
      patch.note === null ? '' : clampCodePoints(patch.note.trim(), 400);
    nextNote = cleanedNote ? cleanedNote : undefined;
  }

  let nextLatex = existing.latex;
  if (patch.latex !== undefined) {
    const cleanedLatex = patch.latex === null ? '' : normalizeLatexInput(patch.latex);
    nextLatex = cleanedLatex ? cleanedLatex : undefined;
  }

  const prevLatexNormalized = existing.latex ? normalizeLatexInput(existing.latex) : '';
  const clearedExistingFormula =
    existing.kind === 'formula' &&
    Boolean(prevLatexNormalized) &&
    patch.latex !== undefined &&
    nextLatex === undefined &&
    requestedKind === 'formula';
  const nextKind: CardKind = clearedExistingFormula ? 'fact' : requestedKind;
  if (clearedExistingFormula) {
    if (nextTag && GENERIC_FORMULA_TAGS.has(nextTag)) {
      nextTag = undefined;
    }
    if (nextIcon === '∑') {
      nextIcon = undefined;
    }
  }

  const nextOrigin = patch.origin ?? existing.origin;
  const nextStage = patch.stage ?? existing.stage;

  const changed =
    nextLabel !== existing.label ||
    nextKind !== existing.kind ||
    nextTag !== existing.tag ||
    nextIcon !== existing.icon ||
    nextNote !== existing.note ||
    nextLatex !== existing.latex ||
    nextOrigin !== existing.origin ||
    nextStage !== existing.stage;

  if (!changed) {
    return { graph: prev, changed: false, updatedNode: existing };
  }

  const updatedNode: ThinkingNode = { ...existing };
  updatedNode.label = nextLabel;
  updatedNode.kind = nextKind;
  if (nextTag !== undefined) updatedNode.tag = nextTag;
  else delete updatedNode.tag;
  if (nextIcon !== undefined) updatedNode.icon = nextIcon;
  else delete updatedNode.icon;
  if (nextNote !== undefined) updatedNode.note = nextNote;
  else delete updatedNode.note;
  if (nextLatex !== undefined) updatedNode.latex = nextLatex;
  else delete updatedNode.latex;
  if (existing.kind === 'conclusion' && nextKind !== 'conclusion') {
    delete updatedNode.ai_review;
  }
  if (nextOrigin !== undefined) updatedNode.origin = nextOrigin;
  if (nextStage !== undefined) updatedNode.stage = nextStage;

  const nextNodes = [...prev.nodes];
  nextNodes[index] = updatedNode;

  let nextEdges = prev.edges;
  if (nextKind !== existing.kind && existing.parent_id) {
    const oldDefault = DEFAULT_TREE_RELATION_BY_KIND[existing.kind];
    const newDefault = DEFAULT_TREE_RELATION_BY_KIND[nextKind];
    if (oldDefault && newDefault) {
      let edgesChanged = false;
      const mapped = prev.edges.map((edge) => {
        if (
          edge.edge_kind !== 'reference_link' &&
          edge.from === existing.parent_id &&
          edge.to === existing.id &&
          edge.relation === oldDefault
        ) {
          edgesChanged = true;
          return { ...edge, relation: newDefault };
        }
        return edge;
      });
      if (edgesChanged) nextEdges = mapped;
    }
  }

  return {
    graph: { nodes: nextNodes, edges: nextEdges },
    changed: true,
    updatedNode,
  };
}

const GHOST_TOPIC_PREFIX_RE = /^(?:待思考|待追问|盲点|追问|问题)[:：\s]+/;
const GHOST_QUESTION_OR_BLANK_RE = /[？?]|[_＿]{2,}/u;
const GHOST_TRAILING_BLANK_RE = /[_＿\s]+$/u;

/** 剥离待思考盲点标题的前缀标签与首尾空白。 */
export function cleanGhostTopicLabel(label: string): string {
  const cleaned = label.trim().replace(GHOST_TOPIC_PREFIX_RE, '').trim();
  return cleaned || label.trim();
}

const FIRST_PERSON_SKELETON_PREFIX_RE =
  /^(?:关于|针对|对于|围绕|如果|假如|我认为|我的|我打算|我准备|我觉得)/u;

function stripRawGhostSkeleton(
  node: Pick<ThinkingNode, 'insert_skeleton'>,
): string {
  const rawSkel = (node.insert_skeleton ?? '').trim();
  if (!rawSkel) return '';
  const blankMatch = /[_＿]{2,}/.exec(rawSkel);
  if (blankMatch && blankMatch.index > 0) {
    const prefix = rawSkel.slice(0, blankMatch.index).trimEnd();
    if (prefix) return prefix;
  }
  return rawSkel.replace(/[_＿\s…]+$/u, '');
}

/** 提取盲点卡片插入草稿时的干净引导前缀（自动剥离末尾 ______ 占位符，并归一化为冒号结尾的第一人称引导句）。 */
export function extractGhostSkeletonPrefix(
  node: Pick<ThinkingNode, 'label' | 'insert_skeleton'>,
): string {
  const topic = cleanGhostTopicLabel(node.label);
  const stripped = stripRawGhostSkeleton(node);
  if (stripped) {
    if (stripped.endsWith('：') || stripped.endsWith(':')) {
      return stripped;
    }
    if (FIRST_PERSON_SKELETON_PREFIX_RE.test(stripped) && !/[？?]$/u.test(stripped)) {
      return `${stripped}：`;
    }
    const cleanQ = stripped.replace(/[？?。!！；;\s]+$/u, '').trim();
    if (cleanQ) {
      return `关于「${cleanQ}」，我的判断是：`;
    }
  }
  return topic ? `关于「${topic}」，我的判断是：` : '';
}

export interface ResolvedGhostPromptInBody {
  seeded: boolean;
  skeletonPrefix: string;
  /** 命中引导行在 rawText 中的 UTF-16 起始偏移（未命中为 -1） */
  utf16LineStart: number;
  /** 命中引导前缀末尾的 UTF-16 偏移（未命中为 -1） */
  utf16PrefixEnd: number;
  /** 回答输入范围在 rawText 中的 UTF-16 起始偏移（未命中为 -1） */
  utf16AnswerStart: number;
  /** 回答输入范围在 rawText 中的 UTF-16 结束偏移（空槽位时等于 utf16AnswerStart，未命中为 -1） */
  utf16AnswerEnd: number;
  /** 命中引导行（或紧邻下一行回答）末尾的 UTF-16 偏移，供光标一键定位续写（未命中为 -1） */
  utf16LineEnd: number;
}

/**
 * 检测某张虚线盲点卡的续写引导骨架是否已存在于当前草稿正文中：
 * - 若已存在，再次点击该盲点卡时直接聚焦定位到该行末尾，避免重复插入多行相同引导句；
 * - 若引导冒号后为空但紧邻下一行已写下非疑问陈述回答，则回答范围自动延伸至下一行（与后端 detect_ghost_answer_span 一致）；
 * - 同时供画布盲点卡展示「✍️ 已在左侧待答 · 点击定位」待答提示态与编辑器动态下划输入槽定位。
 */
export function resolveGhostPromptInBody(
  rawText: string,
  node: Pick<ThinkingNode, 'label' | 'insert_skeleton'>,
): ResolvedGhostPromptInBody {
  const skeletonPrefix = extractGhostSkeletonPrefix(node);
  const topic = cleanGhostTopicLabel(node.label);
  const topicNoQ = topic.replace(/[？?]+$/u, '').trim();
  const candidates: string[] = [];
  if (skeletonPrefix) {
    candidates.push(skeletonPrefix);
  }
  const rawStripped = stripRawGhostSkeleton(node);
  if (rawStripped && !candidates.includes(rawStripped)) {
    candidates.push(rawStripped);
  }
  for (const t of [topic, topicNoQ]) {
    if (!t) continue;
    for (const cand of [
      `关于「${t}」，我的判断是：`,
      `关于「${t}」,我的判断是:`,
      `关于“${t}”，我的判断是：`,
    ]) {
      if (!candidates.includes(cand)) {
        candidates.push(cand);
      }
    }
  }

  if (!rawText || candidates.length === 0) {
    return {
      seeded: false,
      skeletonPrefix,
      utf16LineStart: -1,
      utf16PrefixEnd: -1,
      utf16AnswerStart: -1,
      utf16AnswerEnd: -1,
      utf16LineEnd: -1,
    };
  }

  const lines: Array<{ start: number; end: number; text: string }> = [];
  let cursor = 0;
  while (cursor <= rawText.length) {
    const nl = rawText.indexOf('\n', cursor);
    if (nl < 0) {
      lines.push({ start: cursor, end: rawText.length, text: rawText.slice(cursor) });
      break;
    }
    lines.push({ start: cursor, end: nl, text: rawText.slice(cursor, nl) });
    cursor = nl + 1;
  }

  for (let i = lines.length - 1; i >= 0; i -= 1) {
    const line = lines[i];
    if (!line || !line.text.trim()) continue;
    for (const cand of candidates) {
      const rel = line.text.indexOf(cand);
      if (rel >= 0) {
        const matchStart = line.start + rel;
        const prefixEnd = matchStart + cand.length;
        const sameLineTail = rawText.slice(prefixEnd, line.end);
        const hasSameLineContent = sameLineTail.replace(GHOST_TRAILING_BLANK_RE, '').replace(/^[\s_＿]+/u, '').length > 0;
        if (!hasSameLineContent && i + 1 < lines.length) {
          const nextLine = lines[i + 1];
          const nextTrimmed = nextLine?.text.trim() ?? '';
          if (
            nextLine
            && nextTrimmed
            && !nextTrimmed.startsWith('关于「')
            && !nextTrimmed.startsWith('关于“')
            && !nextTrimmed.includes('我的判断是：')
            && !GHOST_QUESTION_OR_BLANK_RE.test(nextTrimmed)
          ) {
            const leadWs = nextLine.text.length - nextLine.text.trimStart().length;
            return {
              seeded: true,
              skeletonPrefix,
              utf16LineStart: matchStart,
              utf16PrefixEnd: prefixEnd,
              utf16AnswerStart: nextLine.start + leadWs,
              utf16AnswerEnd: nextLine.end,
              utf16LineEnd: nextLine.end,
            };
          }
        }
        return {
          seeded: true,
          skeletonPrefix,
          utf16LineStart: matchStart,
          utf16PrefixEnd: prefixEnd,
          utf16AnswerStart: prefixEnd,
          utf16AnswerEnd: line.end,
          utf16LineEnd: line.end,
        };
      }
    }
  }

  return {
    seeded: false,
    skeletonPrefix,
    utf16LineStart: -1,
    utf16PrefixEnd: -1,
    utf16AnswerStart: -1,
    utf16AnswerEnd: -1,
    utf16LineEnd: -1,
  };
}

export interface GhostInputSlot {
  nodeId: string;
  prefixStart: number;
  prefixEnd: number;
  answerStart: number;
  answerEnd: number;
  isEmpty: boolean;
  isCaretInside: boolean;
  isFresh: boolean;
}

export interface EditorSpotlightSpan {
  start: number;
  end: number;
  fresh: boolean;
}

export type EditorBackdropSegment =
  | {
      kind: 'text';
      key: string;
      text: string;
      spotlight: 'normal' | 'fresh' | null;
      ghostRole: 'prefix' | 'slot' | null;
      ghostNodeId: string | null;
      ghostActive: boolean;
      ghostFresh: boolean;
    }
  | {
      kind: 'ghost-empty-anchor';
      key: string;
      ghostNodeId: string;
      ghostActive: boolean;
      ghostFresh: boolean;
    };

/**
 * 汇总当前正文中已种入的全部待思考盲点输入槽位（去重重叠行，按文本偏移升序）。
 * 输入槽位仅由活跃的 `ghost_question` 节点驱动；盲点原地转正为实线卡后自动撤下下划范围。
 */
export function resolveGhostInputSlots(
  rawText: string,
  nodes: ReadonlyArray<Pick<ThinkingNode, 'id' | 'kind' | 'label' | 'insert_skeleton'>>,
  options?: {
    caretUtf16?: number | null;
    editorFocused?: boolean;
    freshGhostNodeId?: string | null;
  },
): GhostInputSlot[] {
  if (!rawText || nodes.length === 0) return [];
  const caret = options?.caretUtf16 ?? null;
  const focused = Boolean(options?.editorFocused);
  const freshId = options?.freshGhostNodeId ?? null;
  const slots: GhostInputSlot[] = [];
  const seenPrefixRanges = new Set<string>();

  for (const node of nodes) {
    if (node.kind !== 'ghost_question') continue;
    const resolved = resolveGhostPromptInBody(rawText, node);
    if (!resolved.seeded || resolved.utf16LineStart < 0 || resolved.utf16PrefixEnd < resolved.utf16LineStart) {
      continue;
    }
    const prefixKey = `${resolved.utf16LineStart}:${resolved.utf16PrefixEnd}`;
    if (seenPrefixRanges.has(prefixKey)) continue;
    seenPrefixRanges.add(prefixKey);

    const prefixStart = Math.max(0, Math.min(rawText.length, resolved.utf16LineStart));
    const prefixEnd = Math.max(prefixStart, Math.min(rawText.length, resolved.utf16PrefixEnd));
    const answerStart = Math.max(0, Math.min(rawText.length, resolved.utf16AnswerStart));
    const answerEnd = Math.max(answerStart, Math.min(rawText.length, resolved.utf16AnswerEnd));
    const isEmpty = answerEnd <= answerStart;
    const isCaretInside =
      focused
      && caret !== null
      && (caret >= prefixStart && caret <= Math.max(prefixEnd, answerEnd));

    slots.push({
      nodeId: node.id,
      prefixStart,
      prefixEnd,
      answerStart,
      answerEnd,
      isEmpty,
      isCaretInside,
      isFresh: freshId === node.id,
    });
  }

  slots.sort((a, b) => a.prefixStart - b.prefixStart || a.answerStart - b.answerStart);
  return slots;
}

/**
 * 将原文证据微光高亮（`activeSpotlight`）与盲点输入槽（`ghostSlots`）拆分为互不重叠的渲染切片。
 * 不变量：按顺序拼接全部 `kind === 'text'` 切片的 `text` 严格等于原始 `text`。
 */
export function buildEditorBackdropSegments(
  text: string,
  activeSpotlight: EditorSpotlightSpan | null,
  ghostSlots: ReadonlyArray<GhostInputSlot>,
): EditorBackdropSegment[] {
  if (!text) return [];
  const safeSpot =
    activeSpotlight && activeSpotlight.end > activeSpotlight.start
      ? {
          start: Math.max(0, Math.min(text.length, activeSpotlight.start)),
          end: Math.max(0, Math.min(text.length, activeSpotlight.end)),
          fresh: activeSpotlight.fresh,
        }
      : null;
  const spotValid = safeSpot && safeSpot.end > safeSpot.start ? safeSpot : null;

  if (!spotValid && ghostSlots.length === 0) {
    return [
      {
        kind: 'text',
        key: `t-0-${text.length}`,
        text,
        spotlight: null,
        ghostRole: null,
        ghostNodeId: null,
        ghostActive: false,
        ghostFresh: false,
      },
    ];
  }

  const boundarySet = new Set<number>([0, text.length]);
  if (spotValid) {
    boundarySet.add(spotValid.start);
    boundarySet.add(spotValid.end);
  }
  const emptyAnchorsByOffset = new Map<number, GhostInputSlot[]>();
  for (const slot of ghostSlots) {
    boundarySet.add(slot.prefixStart);
    boundarySet.add(slot.prefixEnd);
    boundarySet.add(slot.answerStart);
    boundarySet.add(slot.answerEnd);
    if (slot.isEmpty) {
      const bucket = emptyAnchorsByOffset.get(slot.answerStart);
      if (bucket) bucket.push(slot);
      else emptyAnchorsByOffset.set(slot.answerStart, [slot]);
    }
  }

  const boundaries = Array.from(boundarySet).sort((a, b) => a - b);
  const segments: EditorBackdropSegment[] = [];

  for (let i = 0; i < boundaries.length - 1; i += 1) {
    const start = boundaries[i]!;
    const end = boundaries[i + 1]!;
    const anchors = emptyAnchorsByOffset.get(start);
    if (anchors) {
      for (const slot of anchors) {
        segments.push({
          kind: 'ghost-empty-anchor',
          key: `ge-${slot.nodeId}-${start}`,
          ghostNodeId: slot.nodeId,
          ghostActive: slot.isCaretInside,
          ghostFresh: slot.isFresh,
        });
      }
    }
    if (end <= start) continue;

    const spotlight =
      spotValid && start >= spotValid.start && end <= spotValid.end
        ? (spotValid.fresh ? 'fresh' : 'normal')
        : null;

    let ghostRole: 'prefix' | 'slot' | null = null;
    let ghostNodeId: string | null = null;
    let ghostActive = false;
    let ghostFresh = false;
    for (const slot of ghostSlots) {
      if (!slot.isEmpty && start >= slot.answerStart && end <= slot.answerEnd) {
        ghostRole = 'slot';
        ghostNodeId = slot.nodeId;
        ghostActive = slot.isCaretInside;
        ghostFresh = slot.isFresh;
        break;
      }
    }
    if (!ghostRole) {
      for (const slot of ghostSlots) {
        if (start >= slot.prefixStart && end <= slot.prefixEnd) {
          ghostRole = 'prefix';
          ghostNodeId = slot.nodeId;
          ghostActive = slot.isCaretInside;
          ghostFresh = slot.isFresh;
          break;
        }
      }
    }

    segments.push({
      kind: 'text',
      key: `t-${start}-${end}`,
      text: text.slice(start, end),
      spotlight,
      ghostRole,
      ghostNodeId,
      ghostActive,
      ghostFresh,
    });
  }

  const endAnchors = emptyAnchorsByOffset.get(text.length);
  if (endAnchors) {
    for (const slot of endAnchors) {
      segments.push({
        kind: 'ghost-empty-anchor',
        key: `ge-${slot.nodeId}-${text.length}`,
        ghostNodeId: slot.nodeId,
        ghostActive: slot.isCaretInside,
        ghostFresh: slot.isFresh,
      });
    }
  }

  return segments;
}

/** 剥离纯前端瞬态字段（如 bornAt），构造可发送给后端与持久化的规范图谱快照。 */
export function serializeGraphForWire(
  graph: ThinkingGraphState,
  pinnedPositions: PinnedPositionMap,
): ThinkingGraphState {
  const nodesById = new Map<string, ThinkingNode>();
  for (const node of graph.nodes) {
    nodesById.set(node.id, node);
  }
  return {
    nodes: graph.nodes.map((node) => {
      const pinned = pinnedPositions[node.id];
      const base: ThinkingNode = {
        id: node.id,
        kind: node.kind,
        label: node.label,
        parent_id: node.parent_id,
      };
      const cleanTag = cleanCardTag(node.tag);
      if (cleanTag) base.tag = cleanTag;
      const cleanIcon = cleanCardIcon(node.icon);
      if (cleanIcon) base.icon = cleanIcon;
      if (node.evidence) base.evidence = node.evidence;
      if (node.insert_skeleton) base.insert_skeleton = node.insert_skeleton;
      if (node.origin) base.origin = node.origin;
      if (node.stage) base.stage = node.stage;
      if (node.dev_status && node.dev_status in DEV_STATUS_META) {
        base.dev_status = node.dev_status;
      }
      if (node.collapsed) base.collapsed = true;
      if (node.note) base.note = node.note;
      if (node.ai_review) base.ai_review = node.ai_review;
      if (node.latex) base.latex = node.latex;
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
        const dstNode = nodesById.get(edge.to);
        if (!dstNode) return false;
        if (dstNode.parent_id !== edge.from) {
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

export interface GatewayReplayDiffItem {
  item_id: string;
  workflow: string | null;
  question_id: string | null;
  question_type: string | null;
  gold_answer: string | null;
  before_predicted: string | null;
  before_prob: number | null;
  after_predicted: string | null;
  after_prob: number | null;
  flipped: boolean;
  aligned_after: boolean;
}

export interface GatewayTuningRunSummary {
  run_id: string;
  created_at: string;
  status: string;
  active_version: string;
  duration_seconds: number;
  backend: string;
  device: string;
  num_steps: number;
  anchor_mix_ratio: number;
  temperature_before: number;
  temperature_after: number;
  personal_dev_ce_before: number | null;
  personal_dev_ce_after: number | null;
  personal_dev_gain: number | null;
  anchor_dev_ce_before: number | null;
  anchor_dev_ce_after: number | null;
  anchor_dev_drift: number | null;
  quality_passed: boolean;
  quality_reasons: string[];
  probe_passed: boolean | null;
  probe_latency_ms: number | null;
  probe_reason: string | null;
  overall_passed: boolean;
  reloaded: boolean;
  rollback_performed: boolean;
  before_after_replay: GatewayReplayDiffItem[];
}

export interface GatewayTuningStatusResponse {
  active_version: string;
  decision_model: string;
  decision_endpoint_configured: boolean;
  anchor_seed_ready: boolean;
  running: boolean;
  can_train: boolean;
  min_groups_required: number;
  recommended_cases: number;
  recommended_groups: number;
  authorized_summary: {
    total_cases: number;
    total_questions: number;
    group_count: number;
    small_sample_mode: boolean;
    sources: { judgment_cases?: number; routing_cases?: number };
    workflows: Record<string, number>;
    question_types: { choice: number; score: number; boolean: number };
  };
  hardware: {
    profile: string;
    device: string;
    torch_available: boolean;
    transformers_available: boolean;
    strategy: string;
    vram_free_gb: number | null;
  };
  latest_run: GatewayTuningRunSummary | null;
  recent_runs: GatewayTuningRunSummary[];
}

export interface RunGatewayTuningPayload {
  backend?: 'auto' | 'toy' | 'torch';
  num_steps?: number;
  anchor_mix_ratio?: number;
  max_anchor_drift?: number;
  hot_reload?: boolean;
}

export interface RunGatewayTuningResponse {
  ok: boolean;
  run: GatewayTuningRunSummary | null;
  status: GatewayTuningStatusResponse;
}

export interface RollbackGatewayTuningResponse {
  ok: boolean;
  active_version: string;
  reloaded_remote: boolean;
  probe_passed: boolean | null;
  probe_latency_ms: number | null;
  reason: string;
  status: GatewayTuningStatusResponse;
}

export type TourStepKind = 'overview' | 'milestone';

export interface TourMetaPayload {
  seq: number;
  total_cards: number;
  planned_steps: number;
  tier_used: 'local' | 'deep_api';
  fallback: boolean;
  effort: ReasoningEffort;
}

export interface TourStepPayload {
  seq: number;
  step_index: number;
  kind: TourStepKind;
  title: string;
  primary_node_id: string;
  focus_node_ids: string[];
  fallback?: boolean;
}

export interface TourDeltaPayload {
  seq: number;
  step_index: number;
  delta: string;
  tok_per_sec: number;
}

export interface TourDonePayload {
  seq: number;
  steps_count: number;
  tier_used: 'local' | 'deep_api';
  fallback: boolean;
  tok_per_sec: number;
}

export interface TourStepState {
  stepIndex: number;
  kind: TourStepKind;
  title: string;
  primaryNodeId: string;
  focusNodeIds: string[];
  narration: string;
  fallback?: boolean;
}

export const CARD_CHAT_MAX_HISTORY_TURNS = 20;
export const CARD_CHAT_MAX_TURN_CHARS = 8000;
export const CARD_CHAT_MAX_QUESTION_CHARS = 4000;

/** 按 Unicode code point 截断文本，与 Python `len(str)` 上限精确对齐且不拆分代理对。 */
export function truncateCodePoints(text: string, maxChars: number): string {
  if (text.length <= maxChars) return text;
  const chars = Array.from(text);
  return chars.length <= maxChars ? text : chars.slice(0, maxChars).join('');
}

/** 规范化并按 Unicode code point 截断端口加号按钮无障碍标签，杜绝尾随空格引发双空格残句。 */
export function formatPortAddAriaLabel(label: string, maxCodePoints = 18): string {
  const normalized = label.replace(/\s+/g, ' ').trim();
  const short = truncateCodePoints(normalized, maxCodePoints).trim();
  return short ? `为 ${short} 添加子节点` : '为当前节点添加子节点';
}

/** 解析思考图谱顶栏状态胶囊文案：画布为空且处于非活跃态时统一显示「待输入」，避免残留上一轮动作标签。 */
export function resolveGraphStatusText(
  telemetry: Pick<ThinkingTelemetry, 'phase' | 'topology' | 'entryMode' | 'thinkingMove'>,
  nodeCount: number,
): string {
  const sceneLabel = telemetry.topology
    ? TOPOLOGY_LABELS[telemetry.topology]
    : ENTRY_MODE_LABELS[telemetry.entryMode];
  if (telemetry.phase === 'pending') return '感知停笔…';
  if (telemetry.phase === 'gating') return '判别中';
  if (telemetry.phase === 'streaming') return `生长 · ${sceneLabel}`;
  if (telemetry.phase === 'error') return '离线待命';
  if (nodeCount > 0) return `${sceneLabel} · ${MOVE_LABELS[telemetry.thinkingMove]}`;
  return '待输入';
}

export interface CardChatTurn {
  role: 'user' | 'assistant';
  content: string;
}

export interface CardChatCitation {
  chunk_id: string;
  doc_id: string;
  doc_title: string;
  heading: string;
  char_start: number;
  char_end: number;
  snippet: string;
  score: number;
}

export interface CardChatMetaPayload {
  seq: number;
  target_node_id: string;
  tier_used: 'local' | 'deep_api';
  fallback: boolean;
  effort: ReasoningEffort;
  ref_count: number;
  chunk_hits: number;
  citations?: CardChatCitation[];
  read_only: boolean;
}

export interface CardChatDeltaPayload {
  seq: number;
  delta: string;
  tok_per_sec: number;
}

export interface CardChatDonePayload {
  seq: number;
  chars: number;
  tier_used?: 'local' | 'deep_api';
  fallback?: boolean;
  tok_per_sec?: number;
  read_only: boolean;
}

export interface CardChatMessage {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  streaming?: boolean;
  error?: boolean;
  meta?: {
    tierUsed: 'local' | 'deep_api';
    fallback: boolean;
    chunkHits: number;
    citations?: CardChatCitation[];
    tokPerSec: number | null;
  };
}

export type FormulaEquivalenceStatus = 'equivalent' | 'different' | 'unknown';

/**
 * 提取图谱中所有「父子双方均携带非空 latex 公式」的节点对（纯数据结构零重依赖）。
 */
export function collectFormulaChildPairs(
  graph: ThinkingGraphState,
): Array<{ childId: string; parentLatex: string; childLatex: string }> {
  const byId = new Map(graph.nodes.map((n) => [n.id, n]));
  const pairs: Array<{ childId: string; parentLatex: string; childLatex: string }> = [];
  for (const node of graph.nodes) {
    if (!node.parent_id || !node.latex?.trim()) continue;
    const parent = byId.get(node.parent_id);
    if (!parent || !parent.latex?.trim()) continue;
    pairs.push({
      childId: node.id,
      parentLatex: parent.latex,
      childLatex: node.latex,
    });
  }
  return pairs;
}

/**
 * 零依赖轻量规范化公式比对（供未挂载 5.4MB 符号代数引擎的窄副栏插件兜底识别完全恒等式）。
 */
export function evaluateLightweightFormulaEquivalences(
  graph: ThinkingGraphState,
): Record<string, FormulaEquivalenceStatus> {
  const pairs = collectFormulaChildPairs(graph);
  if (pairs.length === 0) return {};
  const result: Record<string, FormulaEquivalenceStatus> = {};
  for (const pair of pairs) {
    const pNorm = normalizeLatexInput(pair.parentLatex).replace(/\s+/g, '');
    const cNorm = normalizeLatexInput(pair.childLatex).replace(/\s+/g, '');
    result[pair.childId] = pNorm && pNorm === cNorm ? 'equivalent' : 'unknown';
  }
  return result;
}

/**
 * 决定卡片底部是否显示「查看全部内容 / 只看缩略」切换按钮：
 * 仅在已展开、DOM 实际发生截断/溢出、存在隐藏挂载文献，或包含显式换行（收起态会折叠空白）时显示，
 * 避免短单行引文或短标题因固定字符数阈值误报冗余展开按钮。
 */
export function shouldShowCardExpandButton(input: {
  hasToggleHandler: boolean;
  isExpanded: boolean;
  domTruncated: boolean;
  hasExtraRefs: boolean;
  label: string;
  latex?: string | null;
  note?: string | null;
  shownQuote?: string | null;
}): boolean {
  if (!input.hasToggleHandler) return false;
  if (input.isExpanded || input.domTruncated || input.hasExtraRefs) return true;
  return (
    input.label.includes('\n') ||
    Boolean(input.latex && input.latex.includes('\n')) ||
    Boolean(input.note && input.note.includes('\n')) ||
    Boolean(input.shownQuote && input.shownQuote.includes('\n'))
  );
}
