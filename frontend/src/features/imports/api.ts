import { apiURL } from '../../api/base';
import { isObject } from '../../types/guards';

export type InboxInput = {
  title: string; content: string; source_kind: 'file' | 'paste';
  source_path: string | null; source_modified_at: string | null;
};
export type InboxItem = Omit<InboxInput, 'content'> & {
  id: string; batch_id: string; created_at: string; chars: number; preview: string;
  match_snippet?: string;
};
export type InboxDocument = InboxItem & { content: string };
export type InboxBatch = { id: string; created_at: string; document_count: number; undone_at: string | null };
export type InboxPreviewItem = Omit<InboxInput, 'content'> & {
  index: number; chars: number; status: 'new' | 'duplicate' | 'invalid'; error?: string;
};
export type InboxPreview = {
  content_hash: string; total: number; counts: { new: number; duplicate: number; invalid: number };
  items: InboxPreviewItem[];
};
export type JsonlStatus = 'new' | 'new_version' | 'duplicate' | 'conflict' | 'invalid';
export type JsonlItem = {
  index: number; id: string; status: JsonlStatus; display_text?: string; error?: string; item_version?: number;
};
export type JsonlPreview = {
  content_hash: string; total: number; counts: Record<JsonlStatus, number>; items: JsonlItem[];
};
export type ApplyResult = { ok: boolean; added: number; skipped: number; total: number; batch_id?: string };
export type ExtractResult = { content: string; warnings: string[] };

async function request(path: string, body?: unknown, options: { rawBody?: Blob | ArrayBuffer; timeoutMs?: number } = {}): Promise<Record<string, unknown>> {
  let response: Response;
  try {
    const rawPayload =
      options.rawBody instanceof Blob ? await options.rawBody.arrayBuffer() : options.rawBody;
    response = await fetch(apiURL(path), {
      credentials: 'same-origin', signal: AbortSignal.timeout(options.timeoutMs ?? 30_000),
      ...(rawPayload !== undefined
        ? { method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: rawPayload }
        : body === undefined ? {} : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
    });
  } catch (error) {
    throw new Error(error instanceof Error && error.name === 'TimeoutError'
      ? '请求超时，待导入内容仍保留，请重试。' : '连接失败，待导入内容仍保留，请检查连接后重试。');
  }
  const data: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = isObject(data) ? data.detail : null;
    throw new Error(typeof detail === 'string' ? detail : `请求失败（${response.status}），请重试。`);
  }
  if (!isObject(data)) throw new Error('服务返回内容异常，请重试。');
  return data;
}

const malformed = () => new Error('服务返回结构异常，请刷新后重试。');
const nullableString = (value: unknown): value is string | null => typeof value === 'string' || value === null;

/** Only bytes and a basename go to the extractor; relative source paths stay in the import preview. */
export async function extractDocument(file: File): Promise<ExtractResult> {
  const filename = file.name.replaceAll('\\', '/').split('/').at(-1) || file.name;
  const data = await request(`/api/inbox/extract?filename=${encodeURIComponent(filename)}`, undefined, {
    rawBody: file, timeoutMs: 60_000,
  });
  if (typeof data.content !== 'string' || !Array.isArray(data.warnings) ||
      !data.warnings.every((warning: unknown) => typeof warning === 'string')) throw malformed();
  return { content: data.content, warnings: data.warnings };
}

function isInboxItem(value: unknown): value is InboxItem {
  return isObject(value) && typeof value.id === 'string' && typeof value.batch_id === 'string' &&
    typeof value.title === 'string' && typeof value.created_at === 'string' && typeof value.chars === 'number' &&
    typeof value.preview === 'string' && (value.source_kind === 'file' || value.source_kind === 'paste') &&
    nullableString(value.source_path) && nullableString(value.source_modified_at);
}

export async function loadInbox(query?: string): Promise<{ documents: InboxItem[]; batches: InboxBatch[] }> {
  const cleanQ = (query ?? '').trim();
  const path = cleanQ ? `/api/inbox?q=${encodeURIComponent(cleanQ)}` : '/api/inbox';
  const data = await request(path);
  if (!Array.isArray(data.documents) || !data.documents.every(isInboxItem) ||
      !Array.isArray(data.batches) || !data.batches.every((batch: unknown) => isObject(batch) &&
        typeof batch.id === 'string' && typeof batch.created_at === 'string' &&
        typeof batch.document_count === 'number' && nullableString(batch.undone_at))) throw malformed();
  return { documents: data.documents, batches: data.batches as InboxBatch[] };
}
export async function loadDocument(id: string): Promise<InboxDocument> {
  const data = await request(`/api/inbox/${encodeURIComponent(id)}`);
  if (!isObject(data.document) || typeof data.document.content !== 'string' || !isInboxItem(data.document)) throw malformed();
  return data.document as InboxDocument;
}
export async function previewInbox(documents: InboxInput[]): Promise<InboxPreview> {
  const data = await request('/api/inbox/preview', { documents });
  if (typeof data.content_hash !== 'string' || typeof data.total !== 'number' || !isObject(data.counts) ||
      !['new', 'duplicate', 'invalid'].every(key => typeof (data.counts as Record<string, unknown>)[key] === 'number') ||
      !Array.isArray(data.items) || !data.items.every((item: unknown) => isObject(item) &&
        typeof item.index === 'number' && Number.isInteger(item.index) && item.index >= 0 && item.index < documents.length &&
        typeof item.title === 'string' && typeof item.chars === 'number' &&
        ['new', 'duplicate', 'invalid'].includes(String(item.status)) &&
        nullableString(item.source_path) && nullableString(item.source_modified_at))) throw malformed();
  return data as unknown as InboxPreview;
}
async function apply(path: string, body: unknown): Promise<ApplyResult> {
  const data = await request(path, body);
  if (data.ok !== true || !['added', 'skipped', 'total'].every(key => typeof data[key] === 'number')) throw malformed();
  return data as unknown as ApplyResult;
}
export const applyInbox = (
  documents: InboxInput[],
  content_hash: string,
  accept_indices: number[],
  kb_mode?: 'context' | 'sidecar' | 'off',
) =>
  apply('/api/inbox/apply', {
    documents,
    content_hash,
    accept_indices,
    ...(kb_mode && kb_mode !== 'context' ? { kb_mode } : {}),
  });
export const undoBatch = (id: string) => request(`/api/inbox/batches/${encodeURIComponent(id)}/undo`, { confirm: true });

export async function previewJsonl(content: string): Promise<JsonlPreview> {
  const data = await request('/api/imports/preview', { content, format: 'personal-jsonl' });
  const statuses = ['new', 'new_version', 'duplicate', 'conflict', 'invalid'];
  if (typeof data.content_hash !== 'string' || typeof data.total !== 'number' || !isObject(data.counts) ||
      !statuses.every(key => typeof (data.counts as Record<string, unknown>)[key] === 'number') ||
      !Array.isArray(data.items) || !data.items.every((item: unknown) => isObject(item) &&
        typeof item.index === 'number' && statuses.includes(String(item.status)))) throw malformed();
  // Malformed rows may contain a non-string id; keep the error visible without trying to render an object.
  const items = data.items.map((item: Record<string, unknown>) => ({
    ...item, id: typeof item.id === 'string' ? item.id : `第 ${Number(item.index) + 1} 条`,
    display_text: typeof item.display_text === 'string' ? item.display_text : undefined,
    error: typeof item.error === 'string' ? item.error : undefined,
  })) as JsonlItem[];
  return { ...data, items } as unknown as JsonlPreview;
}
export const applyJsonl = (content: string, content_hash: string, accept_ids: string[]) =>
  apply('/api/imports/apply', { content, content_hash, accept_ids });
