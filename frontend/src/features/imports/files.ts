import { extractDocument, type InboxInput } from './api';

export const MAX_FILES = 500;
export const MAX_DOCUMENT_CHARS = 1_000_000;
export const MAX_BATCH_CHARS = 10_000_000;
// UTF-8 needs at most four bytes per Unicode character. Check before allocating buffers.
export const MAX_FILE_BYTES = 4_000_004;
export const MAX_EXTRACT_FILE_BYTES = 20 * 1024 * 1024;
export const MAX_BATCH_BYTES = 40_000_004;
export const MAX_JSONL_CHARS = 20_000_000;
export const SUPPORTED_FILE_ACCEPT = '.md,.markdown,.txt,.csv,.tsv,.xlsx,.docx,.pdf';
const SUPPORTED_EXTENSION = /\.(md|markdown|txt|csv|tsv|xlsx|docx|pdf)$/i;
const EXTRACT_EXTENSION = /\.(csv|tsv|xlsx|docx|pdf)$/i;
export type ReadProgress = { current: number; total: number; path: string; extracting: boolean };
export type FileWarnings = { path: string; warnings: string[] };

export function characterCount(text: string): number {
  let count = 0;
  for (const _character of text) count++;
  return count;
}

export function decodeText(buffer: ArrayBuffer): string {
  const bytes = new Uint8Array(buffer);
  if ((bytes[0] === 0xff && bytes[1] === 0xfe && bytes[2] === 0 && bytes[3] === 0) ||
      (bytes[0] === 0 && bytes[1] === 0 && bytes[2] === 0xfe && bytes[3] === 0xff)) {
    throw new Error('不支持 UTF-32，请先转为 UTF-8。');
  }
  const encoding = bytes[0] === 0xff && bytes[1] === 0xfe ? 'utf-16le'
    : bytes[0] === 0xfe && bytes[1] === 0xff ? 'utf-16be' : 'utf-8';
  let content: string;
  try {
    content = new TextDecoder(encoding, { fatal: true }).decode(bytes);
  } catch {
    throw new Error('编码无法识别，请使用 UTF-8 或带 BOM 的 UTF-16 文本。');
  }
  // Valid Unicode can still carry a binary payload; do not silently turn it into prose.
  if (/[\u0000-\u0008\u000b\u000e-\u001f\u007f]/.test(content)) {
    throw new Error('检测到二进制或控制字符，未读取为文本。');
  }
  return content;
}

export function sourcePath(file: File): string {
  return (file.webkitRelativePath || file.name).replaceAll('\\', '/');
}

export function isSupportedFile(file: File): boolean {
  const path = sourcePath(file);
  return !path.split('/').some(part => part.startsWith('.')) && SUPPORTED_EXTENSION.test(path);
}

export async function readDocuments(files: File[], existing: InboxInput[] = [], onProgress?: (progress: ReadProgress) => void): Promise<{
  documents: InboxInput[]; ignored: number; rejected: { path: string; reason: string }[]; warnings: FileWarnings[];
}> {
  const supported = files.filter(isSupportedFile);
  if (supported.length + existing.length > MAX_FILES) throw new Error('一次最多导入 500 个文件或文本，请分批选择。');
  const large = supported.find(file => file.size > (EXTRACT_EXTENSION.test(file.name) ? MAX_EXTRACT_FILE_BYTES : MAX_FILE_BYTES));
  if (large) throw new Error(EXTRACT_EXTENSION.test(large.name)
    ? `「${sourcePath(large)}」超过 20 MiB，未上传或提取。请拆分文件。`
    : `「${sourcePath(large)}」超过 4 MB，未读取。单条最多 100 万字。`);
  // Conservatively reserve four bytes for each existing character before reading more files.
  const currentChars = existing.reduce((total, item) => total + characterCount(item.content), 0);
  if (supported.reduce((total, file) => total + file.size, 0) + currentChars * 4 > MAX_BATCH_BYTES) {
    throw new Error('本批文件超过 40 MB 读取上限，请分批选择。');
  }
  const documents: InboxInput[] = [];
  const rejected: { path: string; reason: string }[] = [];
  const warnings: FileWarnings[] = [];
  let chars = currentChars;
  for (const [index, file] of supported.entries()) {
    const path = sourcePath(file);
    const extracting = EXTRACT_EXTENSION.test(file.name);
    onProgress?.({ current: index + 1, total: supported.length, path, extracting });
    let content: string;
    let extractedWarnings: string[] = [];
    try {
      if (extracting) {
        const result = await extractDocument(file);
        content = result.content;
        extractedWarnings = result.warnings;
        if (!content.trim()) throw new Error('没有提取到可用文本。图片或扫描文档需要 OCR，目前不支持。');
      } else content = decodeText(await file.arrayBuffer());
      if (characterCount(content) > MAX_DOCUMENT_CHARS) throw new Error('超过单条 100 万字上限。');
    } catch (error) {
      rejected.push({ path, reason: error instanceof Error ? error.message : '文件读取失败。' });
      continue;
    }
    chars += characterCount(content);
    if (chars > MAX_BATCH_CHARS) throw new Error('本批超过 1000 万字，请分批导入。已有待导入内容保持不变。');
    if (extractedWarnings.length) warnings.push({ path, warnings: extractedWarnings });
    const modified = new Date(file.lastModified);
    documents.push({
      title: file.name.replace(SUPPORTED_EXTENSION, ''),
      content, source_kind: 'file', source_path: path,
      source_modified_at: Number.isFinite(modified.getTime()) ? modified.toISOString() : null,
    });
  }
  return { documents, ignored: files.length - supported.length, rejected, warnings };
}

export async function readJsonl(file: File): Promise<string> {
  if (file.size > MAX_JSONL_CHARS * 4 + 4) throw new Error('JSONL 文件超过 80 MB，未读取。');
  const content = decodeText(await file.arrayBuffer());
  if (characterCount(content) > MAX_JSONL_CHARS) throw new Error('JSONL 最多 2000 万字，请分批导入。');
  return content;
}
