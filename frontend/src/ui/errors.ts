/** 统一的错误消息提取：把任意 throw 值收敛成可展示的字符串。 */

/**
 * 把 catch 到的任意值转成展示用文案。
 *
 * 之前这个模式在 App/LabelPage/useLabelStore/JudgmentPanel 等 10 余处内联
 * 重复，改一处漏一处。集中到这里后，各处只需 import。
 *
 * @param friendly 可选的友好兜底文案；给出时不再回传原始 message
 *   （用于不希望把后端/内部错误详情透给用户的场景）。
 */
export function errorMessage(cause: unknown, friendly?: string): string {
  if (friendly) return friendly;
  if (cause instanceof Error && cause.message) return cause.message;
  return String(cause);
}
