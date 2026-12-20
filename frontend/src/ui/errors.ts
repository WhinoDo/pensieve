/** 统一的错误消息提取：把任意 throw 值收敛成可展示的字符串。 */

/**
 * 把 catch 到的任意值转成展示用文案。
 *
 * 集中收敛各页面与异步操作的异常错误展示文案。
 *
 * @param friendly 可选的友好兜底文案；给出时不再回传原始 message
 *   （用于不希望把后端/内部错误详情透给用户的场景）。
 */
export function errorMessage(cause: unknown, friendly?: string): string {
  if (friendly) return friendly;
  if (cause instanceof Error && cause.message) return cause.message;
  return String(cause);
}
