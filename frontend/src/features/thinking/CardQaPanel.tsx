import { AnimatePresence, motion } from 'motion/react';
import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
} from 'react';
import { useEscapeLayer } from '../../ui/escapeLayer';
import { captureActiveTriggerElement, restoreFocusTarget } from '../../ui/focusTrap';
import {
  CARD_CHAT_MAX_QUESTION_CHARS,
  getCardDisplayMeta,
  truncateCodePoints,
  type CardChatCitation,
  type CardChatMessage,
  type EngineTier,
  type ThinkingCapabilities,
  type ThinkingNode,
} from './types';

export interface CardQaPanelProps {
  open: boolean;
  node: ThinkingNode | null;
  messages: CardChatMessage[];
  streaming: boolean;
  capabilities: ThinkingCapabilities;
  hasTimeline?: boolean;
  tourHudOpen?: boolean;
  reducedMotion?: boolean;
  active?: boolean;
  escapeActive?: boolean;
  returnFocusRef?: RefObject<HTMLElement | null>;
  onSendQuestion: (question: string, engineTier: EngineTier) => void;
  onStopStreaming: () => void;
  onClearHistory: () => void;
  onLocateNode?: (nodeId: string) => void;
  onOpenCitation?: (citation: CardChatCitation, trigger?: HTMLElement | null) => void;
  onDistillCandidate?: (params: {
    messageId: string;
    answer: string;
    question: string;
    citations: CardChatCitation[];
  }) => Promise<void> | void;
  onClose: () => void;
}

const QUICK_PROMPTS: ReadonlyArray<string> = [
  '结合全文总结这张卡片的脉络与核心作用',
  '这张卡片和上下文其他分支有哪些关键取舍？',
  '它隐含了哪些前提假设或潜在盲区？',
];

function renderRichInline(text: string): ReactNode[] {
  const parts = text.split(/(\*\*[^*]+\*\*)/g);
  return parts.map((part, idx) => {
    if (part.startsWith('**') && part.endsWith('**') && part.length > 4) {
      return <strong key={idx}>{part.slice(2, -2)}</strong>;
    }
    return <span key={idx}>{part}</span>;
  });
}

function renderMessageContent(content: string): ReactNode {
  const lines = content.split(/\r?\n/);
  return lines.map((line, idx) => {
    if (!line.trim()) {
      return <div key={idx} className="tg-qa-spacer" aria-hidden="true" />;
    }
    return (
      <p key={idx} className="tg-qa-para">
        {renderRichInline(line)}
      </p>
    );
  });
}

export function CardQaPanel({
  open,
  node,
  messages,
  streaming,
  capabilities,
  hasTimeline = false,
  tourHudOpen = false,
  reducedMotion = false,
  active = true,
  escapeActive,
  returnFocusRef,
  onSendQuestion,
  onStopStreaming,
  onClearHistory,
  onLocateNode,
  onOpenCitation,
  onDistillCandidate,
  onClose,
}: CardQaPanelProps) {
  const [draft, setDraft] = useState('');
  const [composing, setComposing] = useState(false);
  const [useDeepApi, setUseDeepApi] = useState(false);
  const [distilledIds, setDistilledIds] = useState<ReadonlySet<string>>(() => new Set());
  const [distillingId, setDistillingId] = useState<string | null>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const previousFocusRef = useRef<HTMLElement | null>(null);
  const activeRef = useRef(active);
  activeRef.current = active;

  const isOpen = open && Boolean(node);
  useEscapeLayer(escapeActive ?? (isOpen && active), onClose);

  useEffect(() => {
    if (!isOpen) return;
    previousFocusRef.current = returnFocusRef?.current ?? captureActiveTriggerElement();
    return () => {
      restoreFocusTarget(returnFocusRef?.current, previousFocusRef.current);
    };
  }, [isOpen, returnFocusRef]);

  useEffect(() => {
    if (!open || !node) return;
    const raf = requestAnimationFrame(() => {
      if (!activeRef.current) return;
      inputRef.current?.focus();
    });
    return () => cancelAnimationFrame(raf);
  }, [open, node?.id]);

  useEffect(() => {
    if (!open) return;
    const el = listRef.current;
    if (el) {
      el.scrollTop = el.scrollHeight;
    }
  }, [open, messages, streaming]);

  const handleSubmit = useCallback(
    (overrideText?: string) => {
      if (streaming) return;
      const clean = truncateCodePoints((overrideText ?? draft).trim(), CARD_CHAT_MAX_QUESTION_CHARS).trim();
      if (!clean) return;
      const tier: EngineTier = useDeepApi ? 'deep_api' : 'local';
      onSendQuestion(clean, tier);
      if (overrideText === undefined) {
        setDraft('');
      }
    },
    [draft, streaming, useDeepApi, onSendQuestion],
  );

  const handleDistillClick = async (msgIdx: number, msg: CardChatMessage) => {
    if (!onDistillCandidate || distillingId || distilledIds.has(msg.id)) return;
    let prevQuestion = '';
    for (let i = msgIdx - 1; i >= 0; i -= 1) {
      const candidate = messages[i];
      if (candidate && candidate.role === 'user') {
        prevQuestion = candidate.content;
        break;
      }
    }
    setDistillingId(msg.id);
    try {
      await onDistillCandidate({
        messageId: msg.id,
        answer: msg.content,
        question: prevQuestion,
        citations: msg.meta?.citations ?? [],
      });
      setDistilledIds((prev) => {
        const next = new Set(prev);
        next.add(msg.id);
        return next;
      });
    } finally {
      setDistillingId(null);
    }
  };

  const meta = node ? getCardDisplayMeta(node) : null;
  const isCloudPrimary =
    capabilities.runtime_mode === 'cloud_api' || capabilities.primary_is_local === false;

  return (
    <AnimatePresence>
      {open && node && meta ? (
        <motion.aside
          key="tg-card-qa-panel"
          hidden={!active}
          className={`tg-qa-panel${hasTimeline ? ' has-timeline' : ''}${tourHudOpen ? ' is-below-tour' : ''}`}
          role="region"
          aria-label="卡片提问对话"
          data-anchor-node-id={node.id}
          initial={reducedMotion ? { opacity: 0 } : { opacity: 0, x: 18, scale: 0.98 }}
          animate={{ opacity: 1, x: 0, scale: 1 }}
          exit={reducedMotion ? { opacity: 0 } : { opacity: 0, x: 16, scale: 0.98 }}
          transition={
            reducedMotion
              ? { duration: 0.12 }
              : { type: 'spring', stiffness: 360, damping: 32 }
          }
        >
          <header className="tg-qa-header">
            <div className="tg-qa-title-group">
              <strong className="tg-qa-title">💬 卡片提问</strong>
              <span
                className="tg-qa-readonly-pill"
                title="AI 仅结合这张卡片与全文脉络作答，绝不自动修改卡片内容或正文"
              >
                纯对话 · 不改卡
              </span>
            </div>
            <div className="tg-qa-header-actions">
              {messages.length > 0 ? (
                <button
                  type="button"
                  className="tg-qa-icon-btn"
                  title="清空当前卡片的临时对话记录"
                  aria-label="清空当前卡片对话"
                  disabled={streaming}
                  onClick={onClearHistory}
                >
                  清空
                </button>
              ) : null}
              <button
                type="button"
                className="tg-qa-close-btn"
                aria-label="关闭卡片提问"
                title="关闭对话面板（Esc）"
                onClick={onClose}
              >
                ×
              </button>
            </div>
          </header>

          <div className="tg-qa-anchor-card">
            <div className="tg-qa-anchor-head">
              <span className={`tg-qa-anchor-kind tg-card-kind--${node.kind}`}>
                <span aria-hidden="true">{meta.icon}</span>
                <span>{meta.badge}</span>
              </span>
              {onLocateNode ? (
                <button
                  type="button"
                  className="tg-qa-locate-btn"
                  title="将画布镜头移回这张卡片"
                  onClick={() => onLocateNode(node.id)}
                >
                  定位
                </button>
              ) : null}
            </div>
            <p className="tg-qa-anchor-label">{node.label}</p>
            {node.note ? (
              <p className="tg-qa-anchor-note">{node.note}</p>
            ) : null}
          </div>

          <div ref={listRef} className="tg-qa-messages" aria-live="polite">
            {messages.length === 0 ? (
              <div className="tg-qa-empty">
                <p className="tg-qa-empty-hint">
                  AI 会以这张卡片为锚点结合继承文献与整篇脉络作答；引用段落可一键跳读原文核查，洞察可按需转为虚线候选子卡。
                </p>
                <div className="tg-qa-quick-list" role="group" aria-label="快捷提问">
                  {QUICK_PROMPTS.map((q) => (
                    <button
                      key={q}
                      type="button"
                      className="tg-qa-quick-chip"
                      disabled={streaming}
                      onClick={() => handleSubmit(q)}
                    >
                      {q}
                    </button>
                  ))}
                </div>
              </div>
            ) : (
              messages.map((msg, msgIdx) => {
                const citations = msg.meta?.citations ?? [];
                const alreadyDistilled = distilledIds.has(msg.id);
                return (
                  <div
                    key={msg.id}
                    className={`tg-qa-msg tg-qa-msg--${msg.role}${msg.error ? ' is-error' : ''}`}
                  >
                    <div className="tg-qa-msg-bubble">
                      {msg.role === 'user' ? (
                        <p className="tg-qa-para">{msg.content}</p>
                      ) : (
                        <>
                          {msg.content ? (
                            renderMessageContent(msg.content)
                          ) : (
                            <p className="tg-qa-para is-thinking">正在基于全文脉络与文献分块整理回答…</p>
                          )}
                          {msg.streaming ? (
                            <span className="tg-stream-caret" aria-hidden="true" />
                          ) : null}
                        </>
                      )}
                    </div>

                    {msg.role === 'assistant' && !msg.streaming && !msg.error && citations.length > 0 ? (
                      <div className="tg-qa-citations" role="group" aria-label="回答引用的参考文献段落">
                        {citations.map((cit) => {
                          const shortTitle =
                            cit.doc_title.length > 16
                              ? `${cit.doc_title.slice(0, 15)}…`
                              : cit.doc_title;
                          const shortHeading =
                            cit.heading && cit.heading !== cit.doc_title
                              ? ` · ${cit.heading.slice(0, 14)}`
                              : '';
                          return (
                            <button
                              key={`${cit.chunk_id}-${cit.char_start}`}
                              type="button"
                              className="tg-qa-citation-chip"
                              title={`点击打开原文高亮核查（第 ${cit.char_start + 1}–${cit.char_end} 字）：\n${cit.snippet}`}
                              onClick={(e) => onOpenCitation?.(cit, e.currentTarget)}
                            >
                              <span aria-hidden="true">📚</span>
                              <span>
                                《{shortTitle}》{shortHeading} [{cit.char_start + 1}–{cit.char_end}]
                              </span>
                            </button>
                          );
                        })}
                      </div>
                    ) : null}

                    {msg.role === 'assistant' && !msg.streaming && msg.meta ? (
                      <div className="tg-qa-msg-meta">
                        <span>
                          {msg.meta.tierUsed === 'deep_api'
                            ? '🌐 广域深推'
                            : isCloudPrimary
                              ? '☁️ 云端主模型'
                              : '⚡ 本地模型'}
                          {msg.meta.fallback ? '（已自动回退）' : ''}
                        </span>
                        {msg.meta.chunkHits > 0 ? (
                          <span>· 文献 {msg.meta.chunkHits} 段</span>
                        ) : null}
                        {msg.meta.tokPerSec && msg.meta.tokPerSec > 0 ? (
                          <span>· {Math.round(msg.meta.tokPerSec)} tok/s</span>
                        ) : null}
                        {!msg.error && msg.content.trim() && onDistillCandidate ? (
                          <button
                            type="button"
                            className={`tg-qa-distill-btn${alreadyDistilled ? ' is-done' : ''}`}
                            disabled={alreadyDistilled || distillingId === msg.id}
                            title="将本条回答提炼为锚点卡片下方的虚线待确认候选子卡（不改写原卡与日记正文）"
                            onClick={() => void handleDistillClick(msgIdx, msg)}
                          >
                            {alreadyDistilled
                              ? '✓ 已转入候选卡'
                              : distillingId === msg.id
                                ? '提炼中…'
                                : '↘ 转为候选子卡'}
                          </button>
                        ) : null}
                      </div>
                    ) : null}
                  </div>
                );
              })
            )}
          </div>

          <footer className="tg-qa-composer">
            <textarea
              ref={inputRef}
              className="tg-qa-input"
              rows={2}
              maxLength={CARD_CHAT_MAX_QUESTION_CHARS}
              value={draft}
              placeholder="围绕这张卡片向 AI 提问（Enter 发送，Shift+Enter 换行）…"
              aria-label="围绕选中卡片输入问题"
              onChange={(e) => setDraft(e.target.value)}
              onCompositionStart={() => setComposing(true)}
              onCompositionEnd={() => setComposing(false)}
              onKeyDown={(e) => {
                if (e.nativeEvent.isComposing || composing) {
                  if (e.key === 'Escape') e.stopPropagation();
                  return;
                }
                if (e.key === 'Enter' && !e.shiftKey) {
                  e.preventDefault();
                  handleSubmit();
                }
              }}
            />
            <div className="tg-qa-composer-bar">
              <button
                type="button"
                role="switch"
                aria-checked={useDeepApi}
                className={`tg-tier-switch${useDeepApi ? ' is-deep' : ''}`}
                title={
                  capabilities.deep_api_configured
                    ? `切换使用外部广域大模型 API（${capabilities.deep_model ?? '已配置'}）`
                    : '开启深度思考档位（high）'
                }
                onClick={() => setUseDeepApi((prev) => !prev)}
              >
                <span className="tg-tier-switch-dot" aria-hidden="true" />
                <span>
                  {useDeepApi
                    ? capabilities.deep_api_configured
                      ? '🌐 广域深推'
                      : '✦ 深度思考'
                    : '✦ 深度思考'}
                </span>
              </button>

              {streaming ? (
                <button
                  type="button"
                  className="tg-qa-send-btn is-stop"
                  onClick={onStopStreaming}
                >
                  停止
                </button>
              ) : (
                <button
                  type="button"
                  className="tg-qa-send-btn"
                  disabled={!draft.trim()}
                  onClick={() => handleSubmit()}
                >
                  提问
                </button>
              )}
            </div>
          </footer>
        </motion.aside>
      ) : null}
    </AnimatePresence>
  );
}
