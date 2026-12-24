import { isObject } from '../types/guards.ts';

/** 提取 FastAPI 的字符串或对象型 `{ code, message, ... }` 错误详情文案。 */
export function extractApiErrorDetail(data: unknown): string | null {
  if (!isObject(data) || !('detail' in data)) return null;
  const { detail } = data;
  if (typeof detail === 'string') {
    const trimmed = detail.trim();
    return trimmed || null;
  }
  if (isObject(detail)) {
    if (typeof detail.message === 'string' && detail.message.trim()) {
      return detail.message.trim();
    }
    if (typeof detail.code === 'string' && detail.code.trim()) {
      return detail.code.trim();
    }
  }
  return null;
}
