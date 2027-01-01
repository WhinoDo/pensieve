/**
 * 统一文件导出与桌面原生落盘通道：
 * - 桌面 Tauri（pensieve://app/）下优先走 Rust IPC `desktop_save_file`，绕过 WKWebView 对 Blob / 自定义协议下载的限制，
 *   并广播 `pensieve:desktop-download-toast` 供工作区展示「已保存 + 在访达中显示」提示；
 * - 浏览器或无原生桥时回退至 `<a download>` + Blob URL（60s 后回收）。
 */

export const DESKTOP_DOWNLOAD_TOAST_EVENT = 'pensieve:desktop-download-toast';
const BLOB_DOWNLOAD_REVOKE_DELAY_MS = 60_000;
const BASE64_CHUNK_SIZE = 0x8000;

export interface DesktopDownloadToastDetail {
  ok: boolean;
  filename: string;
  path?: string;
  error?: string;
}

export interface DownloadFileResult {
  ok: boolean;
  filename: string;
  path?: string;
  error?: string;
}

export function bytesToBase64(bytes: Uint8Array): string {
  if (bytes.length === 0) return '';
  const chunks: string[] = [];
  for (let offset = 0; offset < bytes.length; offset += BASE64_CHUNK_SIZE) {
    const slice = bytes.subarray(offset, offset + BASE64_CHUNK_SIZE);
    let part = '';
    for (let i = 0; i < slice.length; i += 1) {
      part += String.fromCharCode(slice[i]!);
    }
    chunks.push(part);
  }
  return btoa(chunks.join(''));
}

export function extractFilenameFromDisposition(
  header: string | null,
  fallback: string,
): string {
  if (!header) return fallback;
  const starMatch = /filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;\s]+)/i.exec(header);
  if (starMatch?.[1]) {
    try {
      const decoded = decodeURIComponent(starMatch[1].replace(/^["']|["']$/g, '')).trim();
      if (decoded) return decoded;
    } catch {
      // 回退解析普通 filename=
    }
  }
  const plainMatch = /filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;\s]+)/i.exec(header);
  const raw = (plainMatch?.[1] ?? plainMatch?.[2] ?? '').trim();
  return raw || fallback;
}

export function dispatchDesktopDownloadToast(detail: DesktopDownloadToastDetail): void {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(new CustomEvent<DesktopDownloadToastDetail>(DESKTOP_DOWNLOAD_TOAST_EVENT, { detail }));
}

function triggerBrowserBlobDownload(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  anchor.rel = 'noopener';
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), BLOB_DOWNLOAD_REVOKE_DELAY_MS);
}

export async function downloadBlobFile(
  blob: Blob,
  filename: string,
): Promise<DownloadFileResult> {
  const saveFile = typeof window !== 'undefined' ? window.pensieveWorkspace?.saveFile : undefined;
  if (saveFile) {
    try {
      const bytes = new Uint8Array(await blob.arrayBuffer());
      const contentBase64 = bytesToBase64(bytes);
      const res = await saveFile({ filename, contentBase64 });
      const resolvedName = res.filename || filename;
      if (res.ok && res.path) {
        dispatchDesktopDownloadToast({ ok: true, filename: resolvedName, path: res.path });
        return { ok: true, filename: resolvedName, path: res.path };
      }
      const errMsg = res.error || '文件保存失败';
      dispatchDesktopDownloadToast({ ok: false, filename: resolvedName, error: errMsg });
      return { ok: false, filename: resolvedName, error: errMsg };
    } catch (cause: unknown) {
      const errMsg = cause instanceof Error ? cause.message : '文件保存失败';
      dispatchDesktopDownloadToast({ ok: false, filename, error: errMsg });
      return { ok: false, filename, error: errMsg };
    }
  }

  triggerBrowserBlobDownload(blob, filename);
  return { ok: true, filename };
}

export async function downloadApiFile(
  url: string,
  fallbackFilename: string,
): Promise<DownloadFileResult> {
  try {
    const response = await fetch(url, { credentials: 'same-origin' });
    if (!response.ok) {
      const errMsg = `下载失败（HTTP ${response.status}）`;
      dispatchDesktopDownloadToast({ ok: false, filename: fallbackFilename, error: errMsg });
      return { ok: false, filename: fallbackFilename, error: errMsg };
    }
    const resolvedName = extractFilenameFromDisposition(
      response.headers.get('content-disposition'),
      fallbackFilename,
    );
    const blob = await response.blob();
    return await downloadBlobFile(blob, resolvedName);
  } catch (cause: unknown) {
    const errMsg = cause instanceof Error ? cause.message : '下载失败，请检查本地服务连接';
    dispatchDesktopDownloadToast({ ok: false, filename: fallbackFilename, error: errMsg });
    return { ok: false, filename: fallbackFilename, error: errMsg };
  }
}
