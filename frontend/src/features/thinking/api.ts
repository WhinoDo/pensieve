import { apiURL } from '../../api/base';
import { extractApiErrorDetail } from '../../api/client';
import type { MemoryRecallPreviewResult } from './memoryGovernance';
import type {
  BatchReviewRoutingCasesPayload,
  BatchReviewRoutingCasesResponse,
  CaptureRoutingCasePayload,
  CaptureRoutingCaseResponse,
  CardChatDeltaPayload,
  CardChatDonePayload,
  CardChatMetaPayload,
  CardChatTurn,
  CheckpointMetrics,
  CheckpointRecord,
  ContextEventPayload,
  DivergeMetaPayload,
  DivergeMode,
  DoneEventPayload,
  EngineTier,
  ExportRoutingCasesPayload,
  ExportRoutingCasesResponse,
  GateEventPayload,
  GatewayTuningStatusResponse,
  GlossaryEntry,
  GraphOp,
  GraphOpEventPayload,
  KbMode,
  KnowledgeDocumentItem,
  NodeReferenceItem,
  PatchRoutingCasePayload,
  PersonalProfileRecord,
  PinnedReference,
  RagHintItem,
  RagRelation,
  ReferenceDetailRecord,
  RetractNoisePrunePayload,
  RetractNoisePruneResponse,
  RollbackGatewayTuningResponse,
  RoutingCaseItem,
  RoutingCaseListResponse,
  RunGatewayTuningPayload,
  RunGatewayTuningResponse,
  SynthesizeResponse,
  ThinkingCapabilities,
  ThinkingGraphState,
  ThinkingTopology,
  TourDeltaPayload,
  TourDonePayload,
  TourMetaPayload,
  TourStepPayload,
} from './types';

export interface ThinkingStreamParams {
  diary_id: string;
  diary_date?: string | null;
  parent_ckpt_id?: string | null;
  body: string;
  prev_body: string;
  current_graph: ThinkingGraphState;
  seq: number;
  auto_checkpoint?: boolean;
  refresh_profile?: boolean;
  pruned_locally?: boolean;
  mood?: string | null;
  energy?: string | null;
  topology_override?: ThinkingTopology | null;
}

export interface ThinkingStreamHandlers {
  onGate?: (payload: GateEventPayload) => void;
  onContext?: (payload: ContextEventPayload) => void;
  onGraphOp?: (payload: GraphOpEventPayload) => void;
  onRagHint?: (payload: { seq: number; hint: RagHintItem }) => void;
  onCheckpoint?: (payload: { seq: number; checkpoint: CheckpointRecord }) => void;
  onError?: (payload: { seq: number; message: string }) => void;
  onDone?: (payload: DoneEventPayload) => void;
}

interface ParsedSseBlock {
  event: string;
  data: string;
}

function parseSseBlock(block: string): ParsedSseBlock | null {
  const lines = block.split(/\r?\n/);
  let event = 'message';
  const dataLines: string[] = [];
  for (const rawLine of lines) {
    if (rawLine.startsWith('event:')) {
      event = rawLine.slice(6).trim();
    } else if (rawLine.startsWith('data:')) {
      dataLines.push(rawLine.slice(5).trim());
    }
  }
  if (!dataLines.length) return null;
  return { event, data: dataLines.join('\n') };
}

function dispatchSseEvent(
  parsed: ParsedSseBlock,
  handlers: ThinkingStreamHandlers,
): void {
  let payload: unknown;
  try {
    payload = JSON.parse(parsed.data);
  } catch {
    return;
  }
  if (!payload || typeof payload !== 'object') return;
  switch (parsed.event) {
    case 'gate':
      handlers.onGate?.(payload as GateEventPayload);
      break;
    case 'context':
      handlers.onContext?.(payload as ContextEventPayload);
      break;
    case 'graph_op':
      handlers.onGraphOp?.(payload as GraphOpEventPayload);
      break;
    case 'rag_hint':
      handlers.onRagHint?.(payload as { seq: number; hint: RagHintItem });
      break;
    case 'checkpoint':
      handlers.onCheckpoint?.(payload as { seq: number; checkpoint: CheckpointRecord });
      break;
    case 'error':
      handlers.onError?.(payload as { seq: number; message: string });
      break;
    case 'done':
      handlers.onDone?.(payload as DoneEventPayload);
      break;
    default:
      break;
  }
}

/**
 * 发起 SSE 流式思考图谱请求；支持 AbortSignal 抢占取消，逐帧零缓冲回调。
 */
export async function streamThinkingGraph(
  params: ThinkingStreamParams,
  handlers: ThinkingStreamHandlers,
  signal: AbortSignal,
): Promise<void> {
  const response = await fetch(apiURL('api/thinking/stream'), {
    method: 'POST',
    credentials: 'include',
    headers: {
      'content-type': 'application/json',
      accept: 'text/event-stream',
    },
    body: JSON.stringify(params),
    signal,
  });

  if (!response.ok) {
    throw new Error(`思考图谱请求失败（HTTP ${response.status}）`);
  }

  const reader = response.body?.getReader();
  if (!reader) {
    const fullText = await response.text();
    for (const block of fullText.split(/\r?\n\r?\n/)) {
      const parsed = parseSseBlock(block.trim());
      if (parsed) dispatchSseEvent(parsed, handlers);
    }
    return;
  }

  const decoder = new TextDecoder('utf-8');
  let buffer = '';
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split(/\r?\n\r?\n/);
      buffer = parts.pop() ?? '';
      for (const block of parts) {
        const trimmed = block.trim();
        if (!trimmed) continue;
        const parsed = parseSseBlock(trimmed);
        if (parsed) dispatchSseEvent(parsed, handlers);
      }
    }
    const tail = (buffer + decoder.decode()).trim();
    if (tail) {
      const parsed = parseSseBlock(tail);
      if (parsed) dispatchSseEvent(parsed, handlers);
    }
  } finally {
    reader.releaseLock();
  }
}

export interface CheckpointsListResponse {
  diary_id: string;
  active_ckpt_id: string | null;
  checkpoints: CheckpointRecord[];
}

export async function fetchCheckpoints(
  diaryId: string,
  signal?: AbortSignal,
  options?: { summaryOnly?: boolean },
): Promise<CheckpointsListResponse> {
  const query = new URLSearchParams({ diary_id: diaryId });
  if (options?.summaryOnly) {
    query.set('summary_only', 'true');
  }
  const response = await fetch(
    apiURL(`api/thinking/checkpoints?${query.toString()}`),
    {
      method: 'GET',
      credentials: 'include',
      signal,
    },
  );
  if (!response.ok) {
    throw new Error(`读取思考检查点失败（HTTP ${response.status}）`);
  }
  return (await response.json()) as CheckpointsListResponse;
}

export async function fetchCheckpointDetail(
  ckptId: string,
  diaryId?: string,
  signal?: AbortSignal,
): Promise<CheckpointRecord> {
  const query = diaryId ? `?${new URLSearchParams({ diary_id: diaryId }).toString()}` : '';
  const response = await fetch(
    apiURL(`api/thinking/checkpoints/${encodeURIComponent(ckptId)}${query}`),
    {
      method: 'GET',
      credentials: 'include',
      signal,
    },
  );
  if (!response.ok) {
    throw new Error(`读取检查点详情失败（HTTP ${response.status}）`);
  }
  return (await response.json()) as CheckpointRecord;
}

export async function saveManualCheckpoint(params: {
  diary_id: string;
  parent_ckpt_id: string | null;
  diary_body_snapshot: string;
  graph: ThinkingGraphState;
  branch_name?: string | null;
  metrics?: CheckpointMetrics;
}): Promise<CheckpointRecord> {
  const response = await fetch(apiURL('api/thinking/checkpoints'), {
    method: 'POST',
    credentials: 'include',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(params),
  });
  if (!response.ok) {
    throw new Error(`保存思考检查点失败（HTTP ${response.status}）`);
  }
  return (await response.json()) as CheckpointRecord;
}

export interface RollbackApiResponse {
  active_checkpoint: CheckpointRecord;
  archived_ckpt_ids: string[];
  checkpoints: CheckpointRecord[];
}

export async function rollbackCheckpoint(params: {
  diary_id: string;
  target_ckpt_id: string;
  archive_note?: string | null;
}): Promise<RollbackApiResponse> {
  const response = await fetch(apiURL('api/thinking/rollback'), {
    method: 'POST',
    credentials: 'include',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(params),
  });
  if (!response.ok) {
    throw new Error(`回退思考检查点失败（HTTP ${response.status}）`);
  }
  return (await response.json()) as RollbackApiResponse;
}

export async function pinSidecarReference(params: {
  ckpt_id: string;
  reference: PinnedReference;
  node_id?: string | null;
  predicted_relation?: RagRelation | null;
  gate_prediction?: Record<string, unknown> | null;
}): Promise<{ checkpoint: CheckpointRecord }> {
  const response = await fetch(apiURL('api/thinking/pin-reference'), {
    method: 'POST',
    credentials: 'include',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(params),
  });
  if (!response.ok) {
    throw new Error(`引入历史参考失败（HTTP ${response.status}）`);
  }
  return (await response.json()) as { checkpoint: CheckpointRecord };
}

export async function fetchPersonalProfile(
  signal?: AbortSignal,
): Promise<PersonalProfileRecord> {
  const response = await fetch(apiURL('api/thinking/profile'), {
    method: 'GET',
    credentials: 'include',
    signal,
  });
  if (!response.ok) {
    throw new Error(`读取个人画像失败（HTTP ${response.status}）`);
  }
  return (await response.json()) as PersonalProfileRecord;
}

export async function savePersonalProfileApi(params: {
  enabled: boolean;
  role_context: string;
  glossary: GlossaryEntry[];
  splitting_prefs: string;
  auto_merge_memories: boolean;
}): Promise<PersonalProfileRecord> {
  const response = await fetch(apiURL('api/thinking/profile'), {
    method: 'PUT',
    credentials: 'include',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(params),
  });
  if (!response.ok) {
    throw new Error(`保存个人画像失败（HTTP ${response.status}）`);
  }
  return (await response.json()) as PersonalProfileRecord;
}

export interface KnowledgeListApiResponse {
  documents: KnowledgeDocumentItem[];
  counts: Record<KbMode, number>;
}

export async function fetchKnowledgeDocuments(
  signal?: AbortSignal,
  options?: { countsOnly?: boolean },
): Promise<KnowledgeListApiResponse> {
  const path = options?.countsOnly
    ? 'api/thinking/knowledge?counts_only=true'
    : 'api/thinking/knowledge';
  const response = await fetch(apiURL(path), {
    method: 'GET',
    credentials: 'include',
    signal,
  });
  if (!response.ok) {
    throw new Error(`读取知识库列表失败（HTTP ${response.status}）`);
  }
  return (await response.json()) as KnowledgeListApiResponse;
}

export async function updateKnowledgeMode(
  docId: string,
  kbMode: KbMode,
): Promise<KnowledgeDocumentItem> {
  const response = await fetch(
    apiURL(`api/thinking/knowledge/${encodeURIComponent(docId)}`),
    {
      method: 'PUT',
      credentials: 'include',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ kb_mode: kbMode }),
    },
  );
  if (!response.ok) {
    throw new Error(`更新知识库模式失败（HTTP ${response.status}）`);
  }
  return (await response.json()) as KnowledgeDocumentItem;
}

export async function batchUpdateKnowledgeMode(
  docIds: string[],
  kbMode: KbMode,
): Promise<{
  ok: boolean;
  updated: number;
  kb_mode: KbMode;
  documents: KnowledgeDocumentItem[];
  counts: Record<KbMode, number>;
}> {
  const response = await fetch(apiURL('api/thinking/knowledge/batch-mode'), {
    method: 'POST',
    credentials: 'include',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ doc_ids: docIds, kb_mode: kbMode }),
  });
  if (!response.ok) {
    throw new Error(`批量更新知识库模式失败（HTTP ${response.status}）`);
  }
  return (await response.json()) as {
    ok: boolean;
    updated: number;
    kb_mode: KbMode;
    documents: KnowledgeDocumentItem[];
    counts: Record<KbMode, number>;
  };
}

export async function quickAddKnowledge(params: {
  title: string;
  content: string;
  kb_mode?: KbMode;
}): Promise<{
  ok: boolean;
  added: number;
  skipped: number;
  document: KnowledgeDocumentItem | null;
}> {
  const response = await fetch(apiURL('api/thinking/knowledge/quick-add'), {
    method: 'POST',
    credentials: 'include',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({
      title: params.title,
      content: params.content,
      kb_mode: params.kb_mode ?? 'context',
    }),
  });
  if (!response.ok) {
    const detail = await response
      .json()
      .then((d: unknown) => extractApiErrorDetail(d))
      .catch(() => null);
    throw new Error(detail ?? `保存知识卡片失败（HTTP ${response.status}）`);
  }
  return (await response.json()) as {
    ok: boolean;
    added: number;
    skipped: number;
    document: KnowledgeDocumentItem | null;
  };
}

export async function fetchMemoryRecallPreview(
  params: {
    q: string;
    excludeDiaryId?: string | null;
    excludeDate?: string | null;
    limit?: number;
  },
  signal?: AbortSignal,
): Promise<MemoryRecallPreviewResult> {
  const qs = new URLSearchParams();
  qs.set('q', params.q);
  if (params.excludeDiaryId) qs.set('exclude_diary_id', params.excludeDiaryId);
  if (params.excludeDate) qs.set('exclude_date', params.excludeDate);
  if (params.limit !== undefined) qs.set('limit', String(params.limit));
  const response = await fetch(apiURL(`api/thinking/memory/preview?${qs.toString()}`), {
    method: 'GET',
    credentials: 'include',
    signal,
  });
  if (!response.ok) {
    throw new Error(`预演记忆与知识召回失败（HTTP ${response.status}）`);
  }
  return (await response.json()) as MemoryRecallPreviewResult;
}

// ———————————————————— 节点级自由发散、文献源挂载与笔记汇编 API ————————————————————

let capabilitiesInFlight: Promise<ThinkingCapabilities> | null = null;
let capabilitiesCache: { value: ThinkingCapabilities; expiresAt: number } | null = null;

export async function fetchThinkingCapabilities(
  signal?: AbortSignal,
): Promise<ThinkingCapabilities> {
  if (signal?.aborted) {
    throw new DOMException('Aborted', 'AbortError');
  }
  const now = Date.now();
  if (capabilitiesCache && capabilitiesCache.expiresAt > now) {
    return capabilitiesCache.value;
  }
  if (!capabilitiesInFlight) {
    capabilitiesInFlight = fetch(apiURL('api/thinking/capabilities'), {
      method: 'GET',
      credentials: 'include',
    })
      .then(async (response) => {
        if (!response.ok) {
          throw new Error(`读取引擎能力状态失败（HTTP ${response.status}）`);
        }
        const data = (await response.json()) as ThinkingCapabilities;
        capabilitiesCache = { value: data, expiresAt: Date.now() + 5000 };
        return data;
      })
      .finally(() => {
        capabilitiesInFlight = null;
      });
  }
  if (!signal) {
    return capabilitiesInFlight;
  }
  return new Promise<ThinkingCapabilities>((resolve, reject) => {
    const onAbort = () => reject(new DOMException('Aborted', 'AbortError'));
    signal.addEventListener('abort', onAbort, { once: true });
    capabilitiesInFlight!
      .then(resolve, reject)
      .finally(() => signal.removeEventListener('abort', onAbort));
  });
}

export async function fetchNodeReferences(
  diaryId: string,
  signal?: AbortSignal,
): Promise<{ diary_id: string; references: NodeReferenceItem[] }> {
  const query = new URLSearchParams({ diary_id: diaryId });
  const response = await fetch(
    apiURL(`api/thinking/references?${query.toString()}`),
    {
      method: 'GET',
      credentials: 'include',
      signal,
    },
  );
  if (!response.ok) {
    throw new Error(`读取节点文献列表失败（HTTP ${response.status}）`);
  }
  return (await response.json()) as {
    diary_id: string;
    references: NodeReferenceItem[];
  };
}

export async function fetchReferenceDetail(
  docId: string,
  signal?: AbortSignal,
): Promise<ReferenceDetailRecord> {
  const response = await fetch(
    apiURL(`api/thinking/references/${encodeURIComponent(docId)}`),
    {
      method: 'GET',
      credentials: 'include',
      signal,
    },
  );
  if (!response.ok) {
    throw new Error(`读取文献全文失败（HTTP ${response.status}）`);
  }
  return (await response.json()) as ReferenceDetailRecord;
}

export async function extractReferenceBinaryFile(
  file: File,
): Promise<{ content: string; warnings: string[] }> {
  const ext = file.name.split('.').pop()?.toLowerCase() ?? '';
  if (ext === 'md' || ext === 'markdown' || ext === 'txt') {
    const content = await file.text();
    return { content, warnings: [] };
  }
  const query = new URLSearchParams({ filename: file.name });
  const response = await fetch(apiURL(`api/inbox/extract?${query.toString()}`), {
    method: 'POST',
    credentials: 'include',
    headers: { 'content-type': 'application/octet-stream' },
    body: await file.arrayBuffer(),
  });
  if (!response.ok) {
    let detail = `提取文件内容失败（HTTP ${response.status}）`;
    try {
      const extracted = extractApiErrorDetail(await response.json());
      if (extracted) detail = extracted;
    } catch {
      // 保持默认错误文案
    }
    throw new Error(detail);
  }
  return (await response.json()) as { content: string; warnings: string[] };
}

export interface AttachReferenceParams {
  diary_id: string;
  node_id?: string | null;
  parent_node_id?: string | null;
  doc_id?: string | null;
  title?: string | null;
  content?: string | null;
  source_kind?: 'file' | 'paste';
  source_path?: string | null;
  role?: 'source_node' | 'attached_ref';
  create_source_node?: boolean;
  spawn_card_kind?: 'source' | 'fact' | 'formula' | 'conclusion' | 'con';
  spawn_label?: string | null;
  spawn_latex?: string | null;
  spawn_tag?: string | null;
  anchor_quote?: string | null;
  anchor_start?: number | null;
  anchor_end?: number | null;
  parent_ckpt_id?: string | null;
  diary_body_snapshot?: string;
  current_graph?: ThinkingGraphState;
  auto_checkpoint?: boolean;
}

export interface AttachReferenceApiResponse {
  reference: NodeReferenceItem;
  ops: GraphOp[];
  checkpoint: CheckpointRecord | null;
}

export async function attachNodeReference(
  params: AttachReferenceParams,
): Promise<AttachReferenceApiResponse> {
  const response = await fetch(apiURL('api/thinking/references/attach'), {
    method: 'POST',
    credentials: 'include',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(params),
  });
  if (!response.ok) {
    let detail = `挂载参考文献失败（HTTP ${response.status}）`;
    try {
      const extracted = extractApiErrorDetail(await response.json());
      if (extracted) detail = extracted;
    } catch {
      // 忽略非 JSON 错误体
    }
    throw new Error(detail);
  }
  return (await response.json()) as AttachReferenceApiResponse;
}

export interface DivergeNodeParams {
  diary_id: string;
  target_node_id: string;
  parent_ckpt_id?: string | null;
  base_ckpt_id?: string | null;
  body?: string;
  current_graph: ThinkingGraphState;
  mode: DivergeMode;
  user_prompt?: string;
  engine_tier?: EngineTier;
  auto_commit?: boolean;
  extra_doc_ids?: string[];
  seq: number;
}

export interface DivergeStreamHandlers {
  onMeta?: (payload: DivergeMetaPayload) => void;
  onGraphOp?: (payload: GraphOpEventPayload) => void;
  onCheckpoint?: (payload: { seq: number; checkpoint: CheckpointRecord }) => void;
  onError?: (payload: { seq: number; message: string }) => void;
  onDone?: (payload: DoneEventPayload) => void;
}

function dispatchDivergeEvent(
  parsed: ParsedSseBlock,
  handlers: DivergeStreamHandlers,
): void {
  let payload: unknown;
  try {
    payload = JSON.parse(parsed.data);
  } catch {
    return;
  }
  if (!payload || typeof payload !== 'object') return;
  switch (parsed.event) {
    case 'diverge_meta':
      handlers.onMeta?.(payload as DivergeMetaPayload);
      break;
    case 'graph_op':
      handlers.onGraphOp?.(payload as GraphOpEventPayload);
      break;
    case 'checkpoint':
      handlers.onCheckpoint?.(payload as { seq: number; checkpoint: CheckpointRecord });
      break;
    case 'error':
      handlers.onError?.(payload as { seq: number; message: string });
      break;
    case 'done':
      handlers.onDone?.(payload as DoneEventPayload);
      break;
    default:
      break;
  }
}

export async function streamNodeDivergence(
  params: DivergeNodeParams,
  handlers: DivergeStreamHandlers,
  signal: AbortSignal,
): Promise<void> {
  const response = await fetch(apiURL('api/thinking/diverge'), {
    method: 'POST',
    credentials: 'include',
    headers: {
      'content-type': 'application/json',
      accept: 'text/event-stream',
    },
    body: JSON.stringify(params),
    signal,
  });
  if (!response.ok) {
    throw new Error(`节点发散请求失败（HTTP ${response.status}）`);
  }
  const reader = response.body?.getReader();
  if (!reader) {
    const fullText = await response.text();
    for (const block of fullText.split(/\r?\n\r?\n/)) {
      const parsed = parseSseBlock(block.trim());
      if (parsed) dispatchDivergeEvent(parsed, handlers);
    }
    return;
  }
  const decoder = new TextDecoder('utf-8');
  let buffer = '';
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split(/\r?\n\r?\n/);
      buffer = parts.pop() ?? '';
      for (const block of parts) {
        const trimmed = block.trim();
        if (!trimmed) continue;
        const parsed = parseSseBlock(trimmed);
        if (parsed) dispatchDivergeEvent(parsed, handlers);
      }
    }
    const tail = (buffer + decoder.decode()).trim();
    if (tail) {
      const parsed = parseSseBlock(tail);
      if (parsed) dispatchDivergeEvent(parsed, handlers);
    }
  } finally {
    reader.releaseLock();
  }
}

export interface AdoptNodesApiResponse {
  graph: ThinkingGraphState;
  adopted_ids: string[];
  removed_ids: string[];
  checkpoint: CheckpointRecord | null;
}

export async function adoptThinkingNodes(params: {
  diary_id: string;
  parent_ckpt_id?: string | null;
  focus_node_id?: string | null;
  diary_body_snapshot: string;
  graph: ThinkingGraphState;
  adopt_node_ids: string[];
  dismiss_node_ids?: string[];
  promote_personal?: boolean;
  dismiss_sibling_candidates?: boolean;
}): Promise<AdoptNodesApiResponse> {
  const response = await fetch(apiURL('api/thinking/nodes/adopt'), {
    method: 'POST',
    credentials: 'include',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(params),
  });
  if (!response.ok) {
    throw new Error(`采纳候选节点失败（HTTP ${response.status}）`);
  }
  return (await response.json()) as AdoptNodesApiResponse;
}

export async function synthesizeThinkingGraph(params: {
  graph: ThinkingGraphState;
  include_reference_footnotes?: boolean;
}): Promise<SynthesizeResponse> {
  const response = await fetch(apiURL('api/thinking/synthesize'), {
    method: 'POST',
    credentials: 'include',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(params),
  });
  if (!response.ok) {
    throw new Error(`汇编笔记失败（HTTP ${response.status}）`);
  }
  return (await response.json()) as SynthesizeResponse;
}

// ———————————————————— Spec S2：思考图谱路由与方案偏好采样 API ————————————————————

async function extractRoutingApiError(response: Response, fallback: string): Promise<string> {
  try {
    const parsed: unknown = await response.json();
    const extracted = extractApiErrorDetail(parsed);
    if (extracted) return extracted;
  } catch {
    // 保留默认中文兜底提示
  }
  return `${fallback}（HTTP ${response.status}）`;
}

export async function captureRoutingCase(
  payload: CaptureRoutingCasePayload,
): Promise<CaptureRoutingCaseResponse> {
  const response = await fetch(apiURL('api/thinking/routing-cases/capture'), {
    method: 'POST',
    credentials: 'include',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(await extractRoutingApiError(response, '暂存认知路由样本失败'));
  }
  return (await response.json()) as CaptureRoutingCaseResponse;
}

export async function retractNoisePrune(
  payload: RetractNoisePrunePayload,
): Promise<RetractNoisePruneResponse> {
  const response = await fetch(apiURL('api/thinking/routing-cases/retract-prune'), {
    method: 'POST',
    credentials: 'include',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(await extractRoutingApiError(response, '撤销删废卡草稿失败'));
  }
  return (await response.json()) as RetractNoisePruneResponse;
}

export async function fetchRoutingCases(
  params: {
    diaryId?: string;
    status?: string;
    workflow?: string;
    limit?: number;
    summaryOnly?: boolean;
  } = {},
  signal?: AbortSignal,
): Promise<RoutingCaseListResponse> {
  const query = new URLSearchParams();
  if (params.diaryId) query.set('diary_id', params.diaryId);
  if (params.status) query.set('status', params.status);
  if (params.workflow) query.set('workflow', params.workflow);
  if (typeof params.limit === 'number') query.set('limit', String(params.limit));
  if (params.summaryOnly) query.set('summary_only', 'true');
  const suffix = query.toString() ? `?${query.toString()}` : '';
  const response = await fetch(apiURL(`api/thinking/routing-cases${suffix}`), {
    method: 'GET',
    credentials: 'include',
    signal,
  });
  if (!response.ok) {
    throw new Error(await extractRoutingApiError(response, '读取认知校准样本失败'));
  }
  return (await response.json()) as RoutingCaseListResponse;
}

export async function patchRoutingCase(
  caseId: string,
  payload: PatchRoutingCasePayload,
): Promise<RoutingCaseItem> {
  const response = await fetch(
    apiURL(`api/thinking/routing-cases/${encodeURIComponent(caseId)}`),
    {
      method: 'PATCH',
      credentials: 'include',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(payload),
    },
  );
  if (!response.ok) {
    throw new Error(await extractRoutingApiError(response, '更新认知校准样本失败'));
  }
  return (await response.json()) as RoutingCaseItem;
}

export async function batchReviewRoutingCases(
  payload: BatchReviewRoutingCasesPayload,
): Promise<BatchReviewRoutingCasesResponse> {
  const response = await fetch(apiURL('api/thinking/routing-cases/batch-review'), {
    method: 'POST',
    credentials: 'include',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(await extractRoutingApiError(response, '批量审核认知校准样本失败'));
  }
  return (await response.json()) as BatchReviewRoutingCasesResponse;
}

export async function exportMergedRoutingCases(
  payload: ExportRoutingCasesPayload = {},
): Promise<ExportRoutingCasesResponse> {
  const response = await fetch(apiURL('api/thinking/routing-cases/export'), {
    method: 'POST',
    credentials: 'include',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ ...payload, response_format: 'json' }),
  });
  if (!response.ok) {
    throw new Error(await extractRoutingApiError(response, '预览合流训练数据导出失败'));
  }
  return (await response.json()) as ExportRoutingCasesResponse;
}

export async function downloadMergedRoutingExport(
  format: 'jsonl' | 'zip',
  payload: Omit<ExportRoutingCasesPayload, 'response_format'> = {},
): Promise<{ blob: Blob; filename: string }> {
  const response = await fetch(apiURL('api/thinking/routing-cases/export'), {
    method: 'POST',
    credentials: 'include',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ ...payload, response_format: format }),
  });
  if (!response.ok) {
    throw new Error(await extractRoutingApiError(response, '下载合流训练包失败'));
  }
  const blob = await response.blob();
  const filename =
    format === 'zip' ? 'agentjev_merged_export.zip' : 'agentjev_cases.jsonl';
  return { blob, filename };
}

export async function fetchGatewayTuningStatus(
  signal?: AbortSignal,
): Promise<GatewayTuningStatusResponse> {
  const response = await fetch(apiURL('api/thinking/gateway-tuning/status'), {
    method: 'GET',
    credentials: 'include',
    signal,
  });
  if (!response.ok) {
    throw new Error(await extractRoutingApiError(response, '读取 0.6B 网关进化舱状态失败'));
  }
  return (await response.json()) as GatewayTuningStatusResponse;
}

export async function runGatewayTuning(
  payload: RunGatewayTuningPayload = {},
): Promise<RunGatewayTuningResponse> {
  const response = await fetch(apiURL('api/thinking/gateway-tuning/run'), {
    method: 'POST',
    credentials: 'include',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(await extractRoutingApiError(response, '启动 0.6B 认知网关微调失败'));
  }
  return (await response.json()) as RunGatewayTuningResponse;
}

export async function rollbackGatewayTuning(): Promise<RollbackGatewayTuningResponse> {
  const response = await fetch(apiURL('api/thinking/gateway-tuning/rollback'), {
    method: 'POST',
    credentials: 'include',
  });
  if (!response.ok) {
    throw new Error(await extractRoutingApiError(response, '回退基线决策网关失败'));
  }
  return (await response.json()) as RollbackGatewayTuningResponse;
}

export interface ThinkingBoardSummary {
  board_id: string;
  title: string;
  preview: string;
  node_count: number;
  archived_at?: string | null;
  created_at: string;
  updated_at: string;
}

export interface ThinkingBoardDetail extends ThinkingBoardSummary {
  body: string;
  mood: string | null;
  energy: string | null;
}

export interface WorkspaceSearchHit {
  kind: 'card' | 'board' | 'diary' | 'inbox' | 'personal_item';
  id: string;
  title: string;
  snippet: string;
  badge: string;
  route: string;
  board_id?: string | null;
  diary_date?: string | null;
  node_id?: string | null;
  doc_id?: string | null;
  card_kind?: string | null;
  dev_status?: 'open' | 'investigating' | 'located' | 'verified' | 'pitfall' | null;
  latex?: string | null;
  note?: string | null;
  ref_doc_ids?: string[];
}

export async function searchWorkspaceKnowledge(
  query: string,
  signal?: AbortSignal,
  options?: {
    scope?: 'all' | 'cards' | 'boards' | 'diaries' | 'inbox' | 'items';
    limit?: number;
  },
): Promise<WorkspaceSearchHit[]> {
  const clean = query.trim();
  if (!clean) return [];
  const params = new URLSearchParams({ q: clean });
  if (options?.scope) params.set('scope', options.scope);
  if (options?.limit) params.set('limit', String(options.limit));
  const response = await fetch(
    apiURL(`api/thinking/workspace-search?${params.toString()}`),
    {
      method: 'GET',
      credentials: 'include',
      signal,
    },
  );
  if (!response.ok) {
    throw new Error(`全局检索失败（HTTP ${response.status}）`);
  }
  const data = (await response.json()) as { hits?: WorkspaceSearchHit[] };
  return Array.isArray(data.hits) ? data.hits : [];
}

export async function fetchThinkingBoards(
  signal?: AbortSignal,
): Promise<ThinkingBoardSummary[]> {
  const response = await fetch(apiURL('api/thinking/boards'), {
    method: 'GET',
    credentials: 'include',
    signal,
  });
  if (!response.ok) {
    throw new Error(`读取思考画板列表失败（HTTP ${response.status}）`);
  }
  const data = (await response.json()) as { boards?: ThinkingBoardSummary[] };
  return Array.isArray(data.boards) ? data.boards : [];
}

export interface AtlasCardHighlight {
  node_id: string;
  kind: string;
  label: string;
  tag?: string | null;
  latex?: string | null;
  is_open_issue: boolean;
  route: string;
}

export interface AtlasHubDocRef {
  doc_id: string;
  title: string;
  kb_mode: string;
  node_id?: string | null;
  route: string;
}

export interface AtlasGraphHub {
  hub_id: string;
  hub_kind: 'board' | 'diary';
  board_id?: string | null;
  diary_date?: string | null;
  title: string;
  preview: string;
  route: string;
  archived: boolean;
  updated_at: string;
  latest_ckpt_id?: string | null;
  node_count: number;
  edge_count: number;
  conclusion_count: number;
  formula_count: number;
  issue_count: number;
  open_issue_count: number;
  cited_doc_count: number;
  shared_bridge_count: number;
  concepts: string[];
  highlights: AtlasCardHighlight[];
  cited_docs: AtlasHubDocRef[];
}

export interface AtlasDocCitation {
  hub_id: string;
  hub_title: string;
  hub_kind: 'board' | 'diary';
  node_id?: string | null;
  node_label?: string | null;
  anchor_quote?: string | null;
  route: string;
}

export interface AtlasReferenceDoc {
  doc_id: string;
  title: string;
  source_kind: string;
  kb_mode: string;
  cited_hub_count: number;
  is_co_cited: boolean;
  citations: AtlasDocCitation[];
}

export interface AtlasBridgeEdge {
  edge_id: string;
  source_hub_id: string;
  target_hub_id: string;
  bridge_kind: 'co_citation' | 'concept' | 'hybrid' | 'subboard';
  weight: number;
  shared_doc_ids: string[];
  shared_doc_titles: string[];
  shared_concepts: string[];
}

export interface AtlasWorkspaceSummary {
  total_hubs: number;
  board_hubs: number;
  diary_hubs: number;
  total_cards: number;
  total_conclusions: number;
  total_formulas: number;
  total_open_issues: number;
  cited_doc_count: number;
  co_cited_doc_count: number;
  bridge_edge_count: number;
  isolated_hub_count: number;
}

export interface WorkspaceKnowledgeAtlas {
  summary: AtlasWorkspaceSummary;
  hubs: AtlasGraphHub[];
  documents: AtlasReferenceDoc[];
  bridges: AtlasBridgeEdge[];
}

export async function fetchWorkspaceKnowledgeAtlas(
  options?: {
    includeArchived?: boolean;
    includeDiaries?: boolean;
    limit?: number;
  },
  signal?: AbortSignal,
): Promise<WorkspaceKnowledgeAtlas> {
  const params = new URLSearchParams();
  if (options?.includeArchived) params.set('include_archived', 'true');
  if (options?.includeDiaries === false) params.set('include_diaries', 'false');
  if (typeof options?.limit === 'number') params.set('limit', String(options.limit));
  const qs = params.toString();
  const response = await fetch(
    apiURL(qs ? `api/thinking/atlas?${qs}` : 'api/thinking/atlas'),
    {
      method: 'GET',
      credentials: 'include',
      signal,
    },
  );
  if (!response.ok) {
    throw new Error(`读取跨画板知识谱系失败（HTTP ${response.status}）`);
  }
  return (await response.json()) as WorkspaceKnowledgeAtlas;
}

export interface SplitSubtreeToBoardPayload {
  source_diary_id: string;
  root_node_id: string;
  ckpt_id?: string | null;
  title?: string | null;
  replace_with_portal?: boolean;
}

export interface SplitSubtreeToBoardResponse {
  child_board: ThinkingBoardDetail;
  child_checkpoint: CheckpointRecord;
  source_checkpoint: CheckpointRecord | null;
  extracted_node_count: number;
  compacted_descendant_count: number;
  copied_reference_count: number;
  replace_with_portal: boolean;
  portal_node_id: string;
}

export async function splitSubtreeToBoard(
  payload: SplitSubtreeToBoardPayload,
): Promise<SplitSubtreeToBoardResponse> {
  const response = await fetch(apiURL('api/thinking/boards/split-subtree'), {
    method: 'POST',
    credentials: 'include',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(await extractRoutingApiError(response, '拆分子树为独立专题子画板失败'));
  }
  return (await response.json()) as SplitSubtreeToBoardResponse;
}

export async function createThinkingBoard(
  payload: { title?: string; body?: string } = {},
): Promise<ThinkingBoardDetail> {
  const response = await fetch(apiURL('api/thinking/boards'), {
    method: 'POST',
    credentials: 'include',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(`创建思考画板失败（HTTP ${response.status}）`);
  }
  return (await response.json()) as ThinkingBoardDetail;
}

export async function fetchThinkingBoard(
  boardId: string,
  signal?: AbortSignal,
): Promise<ThinkingBoardDetail> {
  const response = await fetch(apiURL(`api/thinking/boards/${encodeURIComponent(boardId)}`), {
    method: 'GET',
    credentials: 'include',
    signal,
  });
  if (!response.ok) {
    const err = new Error(`读取思考画板失败（HTTP ${response.status}）`) as Error & { status?: number };
    err.status = response.status;
    throw err;
  }
  return (await response.json()) as ThinkingBoardDetail;
}

export async function updateThinkingBoard(
  boardId: string,
  payload: {
    title?: string;
    body?: string;
    mood?: string | null;
    energy?: string | null;
    archived?: boolean;
  },
): Promise<ThinkingBoardDetail> {
  const response = await fetch(apiURL(`api/thinking/boards/${encodeURIComponent(boardId)}`), {
    method: 'PUT',
    credentials: 'include',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(`保存思考画板失败（HTTP ${response.status}）`);
  }
  const detail = (await response.json()) as ThinkingBoardDetail;
  if (payload.archived !== undefined && Boolean(detail.archived_at) !== payload.archived) {
    throw new Error('本地后台服务尚未加载新版归档接口，请完全退出 Pensieve（⌘Q）后重新打开应用');
  }
  return detail;
}

export async function deleteThinkingBoard(boardId: string): Promise<void> {
  const response = await fetch(apiURL(`api/thinking/boards/${encodeURIComponent(boardId)}`), {
    method: 'DELETE',
    credentials: 'include',
  });
  if (!response.ok) {
    throw new Error(`删除思考画板失败（HTTP ${response.status}）`);
  }
}

export interface ImportThinkingBoardPayload {
  filename?: string;
  format?: 'auto' | 'json' | 'md' | 'xmind' | 'canvas' | 'opml';
  content_text?: string;
  content_base64?: string;
  title_override?: string;
  import_mode?: 'deterministic' | 'ai_extract';
}

export interface ImportThinkingBoardResult {
  board: ThinkingBoardDetail;
  checkpoint_id: string;
  source_format: string;
  node_count: number;
  edge_count: number;
  suggest_ai_extract: boolean;
  warnings: string[];
}

export async function importThinkingBoard(
  payload: ImportThinkingBoardPayload,
): Promise<ImportThinkingBoardResult> {
  const response = await fetch(apiURL('api/thinking/boards/import'), {
    method: 'POST',
    credentials: 'include',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(await extractRoutingApiError(response, '导入思考画板失败'));
  }
  return (await response.json()) as ImportThinkingBoardResult;
}

export type ServerBoardExportFormat =
  | 'dossier'
  | 'json'
  | 'md'
  | 'xmind'
  | 'canvas'
  | 'opml'
  | 'mermaid'
  | 'svg';

function parseContentDispositionFilename(
  disp: string,
  format: ServerBoardExportFormat,
): string {
  const utf8Match = /filename\*=UTF-8''([^;]+)/i.exec(disp);
  const plainMatch = /filename="([^"]+)"/i.exec(disp);
  const fallbackExt =
    format === 'dossier'
      ? '.dossier.md'
      : format === 'json'
        ? '.pensieve-board.json'
        : format === 'mermaid'
          ? '.mmd'
          : `.${format}`;
  return utf8Match?.[1]
    ? decodeURIComponent(utf8Match[1])
    : plainMatch?.[1] ?? `pensieve-board${fallbackExt}`;
}

export async function exportThinkingBoardFile(
  boardId: string,
  options: {
    format: ServerBoardExportFormat;
    includeCandidates?: boolean;
    direction?: 'TD' | 'LR';
    svgTheme?: 'adaptive' | 'light' | 'dark';
  },
): Promise<{ blob: Blob; filename: string }> {
  const params = new URLSearchParams({
    format: options.format,
    include_candidates: options.includeCandidates ? 'true' : 'false',
    direction: options.direction ?? 'TD',
    svg_theme: options.svgTheme ?? 'adaptive',
  });
  const response = await fetch(
    apiURL(`api/thinking/boards/${encodeURIComponent(boardId)}/export?${params.toString()}`),
    {
      method: 'GET',
      credentials: 'include',
    },
  );
  if (!response.ok) {
    throw new Error(await extractRoutingApiError(response, '导出思考画板失败'));
  }
  const filename = parseContentDispositionFilename(
    response.headers.get('content-disposition') ?? '',
    options.format,
  );
  return { blob: await response.blob(), filename };
}

export async function exportLiveThinkingGraphFile(options: {
  format: ServerBoardExportFormat;
  diaryId?: string | null;
  title: string;
  body: string;
  graph: ThinkingGraphState;
  mood?: string | null;
  energy?: string | null;
  includeCandidates?: boolean;
  direction?: 'TD' | 'LR';
  svgTheme?: 'adaptive' | 'light' | 'dark';
}): Promise<{ blob: Blob; filename: string }> {
  const response = await fetch(apiURL('api/thinking/export'), {
    method: 'POST',
    credentials: 'include',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({
      format: options.format,
      diary_id: options.diaryId ?? null,
      title: options.title,
      body: options.body,
      graph: options.graph,
      mood: options.mood ?? null,
      energy: options.energy ?? null,
      include_candidates: Boolean(options.includeCandidates),
      direction: options.direction ?? 'TD',
      svg_theme: options.svgTheme ?? 'adaptive',
    }),
  });
  if (!response.ok) {
    throw new Error(await extractRoutingApiError(response, '导出思考图谱失败'));
  }
  const filename = parseContentDispositionFilename(
    response.headers.get('content-disposition') ?? '',
    options.format,
  );
  return { blob: await response.blob(), filename };
}

export interface ThinkingTourStreamParams {
  diary_id: string;
  body: string;
  graph: ThinkingGraphState;
  base_ckpt_id?: string | null;
  root_node_id?: string | null;
  engine_tier?: EngineTier;
  seq: number;
}

export interface ThinkingTourStreamHandlers {
  onMeta?: (payload: TourMetaPayload) => void;
  onStep?: (payload: TourStepPayload) => void;
  onDelta?: (payload: TourDeltaPayload) => void;
  onDone?: (payload: TourDonePayload) => void;
  onError?: (payload: { seq: number; message: string }) => void;
}

export async function streamThinkingTour(
  params: ThinkingTourStreamParams,
  handlers: ThinkingTourStreamHandlers,
  signal: AbortSignal,
): Promise<void> {
  const response = await fetch(apiURL('api/thinking/tour'), {
    method: 'POST',
    credentials: 'include',
    headers: {
      'content-type': 'application/json',
      accept: 'text/event-stream',
    },
    body: JSON.stringify(params),
    signal,
  });
  if (!response.ok) {
    throw new Error(await extractRoutingApiError(response, 'AI 导读请求失败'));
  }

  const dispatch = (parsed: ParsedSseBlock) => {
    let payload: unknown;
    try {
      payload = JSON.parse(parsed.data);
    } catch {
      return;
    }
    if (!payload || typeof payload !== 'object') return;
    switch (parsed.event) {
      case 'tour_meta':
        handlers.onMeta?.(payload as TourMetaPayload);
        break;
      case 'tour_step':
        handlers.onStep?.(payload as TourStepPayload);
        break;
      case 'tour_delta':
        handlers.onDelta?.(payload as TourDeltaPayload);
        break;
      case 'done':
        handlers.onDone?.(payload as TourDonePayload);
        break;
      case 'error':
        handlers.onError?.(payload as { seq: number; message: string });
        break;
      default:
        break;
    }
  };

  const reader = response.body?.getReader();
  if (!reader) {
    const fullText = await response.text();
    for (const block of fullText.split(/\r?\n\r?\n/)) {
      const parsed = parseSseBlock(block.trim());
      if (parsed) dispatch(parsed);
    }
    return;
  }

  const decoder = new TextDecoder('utf-8');
  let buffer = '';
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split(/\r?\n\r?\n/);
      buffer = parts.pop() ?? '';
      for (const block of parts) {
        const trimmed = block.trim();
        if (!trimmed) continue;
        const parsed = parseSseBlock(trimmed);
        if (parsed) dispatch(parsed);
      }
    }
    const tail = (buffer + decoder.decode()).trim();
    if (tail) {
      const parsed = parseSseBlock(tail);
      if (parsed) dispatch(parsed);
    }
  } finally {
    reader.releaseLock();
  }
}

export interface CardChatStreamParams {
  diary_id: string;
  target_node_id: string;
  question: string;
  body: string;
  graph: ThinkingGraphState;
  base_ckpt_id?: string | null;
  history: CardChatTurn[];
  engine_tier?: EngineTier;
  seq: number;
}

export interface CardChatStreamHandlers {
  onMeta?: (payload: CardChatMetaPayload) => void;
  onDelta?: (payload: CardChatDeltaPayload) => void;
  onDone?: (payload: CardChatDonePayload) => void;
  onError?: (payload: { seq: number; message: string }) => void;
}

export async function streamCardChat(
  params: CardChatStreamParams,
  handlers: CardChatStreamHandlers,
  signal: AbortSignal,
): Promise<void> {
  const response = await fetch(apiURL('api/thinking/card-chat'), {
    method: 'POST',
    credentials: 'include',
    headers: {
      'content-type': 'application/json',
      accept: 'text/event-stream',
    },
    body: JSON.stringify(params),
    signal,
  });
  if (!response.ok) {
    throw new Error(await extractRoutingApiError(response, '卡片问答请求失败'));
  }

  const dispatch = (parsed: ParsedSseBlock) => {
    let payload: unknown;
    try {
      payload = JSON.parse(parsed.data);
    } catch {
      return;
    }
    if (!payload || typeof payload !== 'object') return;
    switch (parsed.event) {
      case 'chat_meta':
        handlers.onMeta?.(payload as CardChatMetaPayload);
        break;
      case 'chat_delta':
        handlers.onDelta?.(payload as CardChatDeltaPayload);
        break;
      case 'done':
        handlers.onDone?.(payload as CardChatDonePayload);
        break;
      case 'error':
        handlers.onError?.(payload as { seq: number; message: string });
        break;
      default:
        break;
    }
  };

  const reader = response.body?.getReader();
  if (!reader) {
    const fullText = await response.text();
    for (const block of fullText.split(/\r?\n\r?\n/)) {
      const parsed = parseSseBlock(block.trim());
      if (parsed) dispatch(parsed);
    }
    return;
  }

  const decoder = new TextDecoder('utf-8');
  let buffer = '';
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split(/\r?\n\r?\n/);
      buffer = parts.pop() ?? '';
      for (const block of parts) {
        const trimmed = block.trim();
        if (!trimmed) continue;
        const parsed = parseSseBlock(trimmed);
        if (parsed) dispatch(parsed);
      }
    }
    const tail = (buffer + decoder.decode()).trim();
    if (tail) {
      const parsed = parseSseBlock(tail);
      if (parsed) dispatch(parsed);
    }
  } finally {
    reader.releaseLock();
  }
}
