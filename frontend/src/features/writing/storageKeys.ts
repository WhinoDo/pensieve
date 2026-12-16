/**
 * 本地草稿的 localStorage 键构造。
 * 写入方（WritePage / JudgmentPanel）与清理方（MorePage）共用，
 * 避免键格式散落多处、改一处漏一处。
 */

/** 写作草稿键前缀（冲突副本会以 `${writingDraftKey(date)}:conflict:*` 追加）。 */
export const writingDraftKey = (date: string): string => `pensieve-writing-v2:${date}`;

/** 判断整理草稿键。 */
export const judgmentDraftKey = (date: string): string => `pensieve-judgment:${date}`;
