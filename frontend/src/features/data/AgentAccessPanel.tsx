import { lazy, Suspense, useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { AnimatePresence, motion, useReducedMotion } from 'motion/react';
import { apiURL } from '../../api/base';
import { isObject } from '../../types/guards';
import { copyTextSafe } from '../../ui/clipboard';
import { errorMessage } from '../../ui/errors';
import { isImeKeyEvent } from '../../ui/ime';
import { ConfirmDialog, EASE_OUT_EXPO, SegmentedPill, type SegmentedOption } from '../../ui/motion';
import {
  CONFLICT_REASON_META,
  type LiteSyncConflictItem,
  type ResolveLiteConflictResult,
} from './liteConflictMerge';
import {
  AGENT_CLIENT_LIST,
  AGENT_CLIENT_MAP,
  buildAgentSetupGuide,
  type AgentClientId,
  type AgentEndpointInfo,
  type AgentScope,
  type SetupGuideMode,
} from './agentSetupGuides';

const LiteConflictResolverModal = lazy(() =>
  import('./LiteConflictResolverModal').then((m) => ({
    default: m.LiteConflictResolverModal,
  })),
);

type AgentTokenItem = {
  id: string;
  label: string;
  token_prefix: string;
  scopes: AgentScope[];
  created_at: string;
  last_used_at: string | null;
  revoked_at: string | null;
};

type AgentTokensListResponse = {
  endpoint: AgentEndpointInfo;
  tokens: AgentTokenItem[];
};

type CreateAgentTokenResponse = {
  token: AgentTokenItem;
  raw_token: string;
  claude_mcp_command: string;
  endpoint: AgentEndpointInfo;
};

type LiteSyncSummaryResponse = {
  ok: boolean;
  scanned_stores: number;
  boards_created: number;
  boards_updated: number;
  checkpoints_imported: number;
  references_imported: number;
  inbox_imported?: number;
  open_conflict_count: number;
  errors: string[];
};

type LiteConflictsCountResponse = {
  open_count: number;
};

type LiteConflictsListResponse = {
  conflicts: LiteSyncConflictItem[];
  open_count: number;
};

const SCOPE_OPTIONS: readonly { value: AgentScope; label: string; desc: string }[] = [
  { value: 'read', label: '读取', desc: '上下文、思考画板、图谱与近期收件箱' },
  { value: 'write', label: '写入', desc: '思考画板、资料收件箱与日记草稿追加' },
  { value: 'ai', label: 'AI 推演', desc: '语义卡片生成、节点发散与内容总结' },
  { value: 'screen', label: '窗口截屏', desc: '仅限当前桌面主窗口画面（默认不勾选，纯 Rust 端以画板快照为主，不含模型密钥窗）' },
];

const SCOPE_LABEL_MAP: Record<AgentScope, string> = {
  read: '读取',
  write: '写入',
  ai: 'AI 推演',
  screen: '窗口截屏',
};

const CLIENT_SEGMENT_OPTIONS: readonly SegmentedOption<AgentClientId>[] = AGENT_CLIENT_LIST.map((item) => ({
  value: item.id,
  label: item.label,
}));

const GUIDE_MODE_OPTIONS: readonly SegmentedOption<SetupGuideMode>[] = [
  { value: 'command', label: '接入命令 / 配置' },
  { value: 'prompt', label: '给 Agent 的提示词' },
];

const DEFAULT_TOKEN_LABELS = new Set(AGENT_CLIENT_LIST.map((item) => item.defaultTokenLabel));

function formatTime(raw: string | null): string {
  if (!raw) return '尚未使用';
  const parsed = new Date(raw);
  if (Number.isNaN(parsed.getTime())) return raw;
  return parsed.toLocaleString('zh-CN', { hour12: false });
}

function extractErrorDetail(body: unknown, fallback: string): string {
  if (isObject(body) && 'detail' in body) {
    const detail = body.detail;
    if (typeof detail === 'string' && detail.trim()) return detail;
    if (isObject(detail) && typeof detail.message === 'string' && detail.message.trim()) {
      return detail.message;
    }
  }
  return fallback;
}

async function apiRequest<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(apiURL(url), {
    ...init,
    credentials: 'same-origin',
    headers: {
      ...(init?.body ? { 'Content-Type': 'application/json' } : {}),
      ...(init?.headers ?? {}),
    },
  });
  const text = await res.text();
  let parsed: unknown = null;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = null;
    }
  }
  if (!res.ok) {
    throw new Error(extractErrorDetail(parsed, `请求失败（HTTP ${res.status}）`));
  }
  return parsed as T;
}

function renderInlineCodeText(raw: string) {
  if (!raw.includes('`')) return raw;
  const parts = raw.split(/(`[^`]+`)/g);
  return parts.map((part, idx) => {
    if (part.startsWith('`') && part.endsWith('`') && part.length > 2) {
      return <code key={`code-${idx}`}>{part.slice(1, -1)}</code>;
    }
    return <span key={`txt-${idx}`}>{part}</span>;
  });
}

export function AgentAccessPanel({
  onFeedback,
  onBoardsChanged,
}: {
  onFeedback?: (msg: { text: string; tone: 'info' | 'success' | 'error' }) => void;
  onBoardsChanged?: () => void;
}) {
  const reduced = useReducedMotion();
  const navigate = useNavigate();
  const [endpoint, setEndpoint] = useState<AgentEndpointInfo | null>(null);
  const [tokens, setTokens] = useState<AgentTokenItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [selectedClient, setSelectedClient] = useState<AgentClientId>('claude_code');
  const [guideMode, setGuideMode] = useState<SetupGuideMode>('command');
  const [label, setLabel] = useState<string>(AGENT_CLIENT_MAP.claude_code.defaultTokenLabel);
  const [selectedScopes, setSelectedScopes] = useState<AgentScope[]>(['read', 'write', 'ai']);
  const [newlyCreated, setNewlyCreated] = useState<CreateAgentTokenResponse | null>(null);
  const [revoking, setRevoking] = useState<AgentTokenItem | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [syncingLite, setSyncingLite] = useState(false);
  const [openConflictCount, setOpenConflictCount] = useState<number>(0);
  const [openConflicts, setOpenConflicts] = useState<LiteSyncConflictItem[]>([]);
  const [conflictModalOpen, setConflictModalOpen] = useState(false);
  const [activeConflictId, setActiveConflictId] = useState<string | null>(null);
  const [lastResolvedBoardId, setLastResolvedBoardId] = useState<string | null>(null);
  const [lastSyncSummary, setLastSyncSummary] = useState<LiteSyncSummaryResponse | null>(null);

  const loadOpenConflictsList = useCallback(async () => {
    try {
      const data = await apiRequest<LiteConflictsListResponse>(
        '/api/thinking/lite-conflicts?status=open&include_body=false',
      );
      setOpenConflicts(data.conflicts ?? []);
      setOpenConflictCount(data.open_count ?? 0);
      return data.conflicts ?? [];
    } catch {
      return [];
    }
  }, []);

  const loadTokens = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const [data, conflicts] = await Promise.all([
        apiRequest<AgentTokensListResponse>('/api/agent-tokens'),
        apiRequest<LiteConflictsCountResponse>('/api/thinking/lite-conflicts?counts_only=true').catch(
          () => ({ open_count: 0 }),
        ),
      ]);
      setEndpoint(data.endpoint);
      setTokens(data.tokens);
      const nextCount = conflicts.open_count ?? 0;
      setOpenConflictCount(nextCount);
      if (nextCount > 0) {
        void loadOpenConflictsList();
      } else {
        setOpenConflicts([]);
      }
    } catch (cause) {
      setLoadError(errorMessage(cause));
    } finally {
      setLoading(false);
    }
  }, [loadOpenConflictsList]);

  const handleTriggerLiteSync = useCallback(async () => {
    setSyncingLite(true);
    try {
      const res = await apiRequest<LiteSyncSummaryResponse>('/api/thinking/lite-sync', {
        method: 'POST',
      });
      setLastSyncSummary(res);
      const nextCount = res.open_conflict_count ?? 0;
      setOpenConflictCount(nextCount);
      if (nextCount > 0) {
        await loadOpenConflictsList();
      } else {
        setOpenConflicts([]);
      }
      const totalChanges =
        res.boards_created +
        res.boards_updated +
        res.checkpoints_imported +
        res.references_imported +
        (res.inbox_imported ?? 0);
      if (totalChanges > 0) {
        onBoardsChanged?.();
      }
      onFeedback?.({
        text:
          totalChanges > 0
            ? `已同步插件副库：新增画板 ${res.boards_created}、更新 ${res.boards_updated}、检查点 ${res.checkpoints_imported}、资料 ${res.references_imported + (res.inbox_imported ?? 0)}`
            : `已扫描 ${res.scanned_stores} 个插件副库，当前主库已是最新状态`,
        tone: 'success',
      });
    } catch (cause) {
      onFeedback?.({ text: errorMessage(cause), tone: 'error' });
    } finally {
      setSyncingLite(false);
    }
  }, [loadOpenConflictsList, onBoardsChanged, onFeedback]);

  const handleOpenConflictWorkbench = useCallback(
    async (conflictId?: string) => {
      let currentList = openConflicts;
      if (currentList.length === 0) {
        currentList = await loadOpenConflictsList();
      }
      setActiveConflictId(conflictId ?? currentList[0]?.conflict_id ?? null);
      setConflictModalOpen(true);
    },
    [openConflicts, loadOpenConflictsList],
  );

  const handleConflictResolved = useCallback(
    async (result: ResolveLiteConflictResult) => {
      setLastResolvedBoardId(result.target_board_id);
      onBoardsChanged?.();
      const remaining = await loadOpenConflictsList();
      if (remaining.length === 0) {
        setConflictModalOpen(false);
        setActiveConflictId(null);
      } else {
        setActiveConflictId(remaining[0]?.conflict_id ?? null);
      }
      onFeedback?.({
        text: `已完成冲突合流并更新画板（${result.target_board_id}），账本双端基线已同步推进`,
        tone: 'success',
      });
    },
    [loadOpenConflictsList, onBoardsChanged, onFeedback],
  );

  useEffect(() => {
    void loadTokens();
  }, [loadTokens]);

  const handleCopy = useCallback(
    async (key: string, value: string, successText: string) => {
      const ok = await copyTextSafe(value);
      if (ok) {
        setCopiedKey(key);
        window.setTimeout(() => {
          setCopiedKey((prev) => (prev === key ? null : prev));
        }, 1800);
        onFeedback?.({ text: successText, tone: 'success' });
      } else {
        onFeedback?.({ text: '剪贴板不可用，请手动选中复制', tone: 'error' });
      }
    },
    [onFeedback],
  );

  const handleSelectClient = useCallback((nextClient: AgentClientId) => {
    setSelectedClient(nextClient);
    setLabel((prev) => {
      const trimmed = prev.trim();
      if (!trimmed || DEFAULT_TOKEN_LABELS.has(trimmed)) {
        return AGENT_CLIENT_MAP[nextClient].defaultTokenLabel;
      }
      return prev;
    });
  }, []);

  const toggleScope = (scope: AgentScope) => {
    setSelectedScopes((prev) => {
      if (prev.includes(scope)) {
        return prev.length === 1 ? prev : prev.filter((item) => item !== scope);
      }
      return [...prev, scope];
    });
  };

  const handleCreate = async (event: React.FormEvent) => {
    event.preventDefault();
    const trimmed = label.trim();
    if (!trimmed) {
      onFeedback?.({ text: '请填写令牌备注名（如 Claude Code、Codex、ZCode）', tone: 'error' });
      return;
    }
    setBusy(true);
    try {
      const created = await apiRequest<CreateAgentTokenResponse>('/api/agent-tokens', {
        method: 'POST',
        body: JSON.stringify({ label: trimmed, scopes: selectedScopes }),
      });
      setNewlyCreated(created);
      setEndpoint(created.endpoint);
      await loadTokens();
      onFeedback?.({
        text: `已生成令牌「${created.token.label}」，下方所有客户端命令与提示词已自动填入`,
        tone: 'success',
      });
    } catch (cause) {
      onFeedback?.({ text: errorMessage(cause), tone: 'error' });
    } finally {
      setBusy(false);
    }
  };

  const handleRevoke = async () => {
    if (!revoking) return;
    setBusy(true);
    try {
      await apiRequest(`/api/agent-tokens/${encodeURIComponent(revoking.id)}`, {
        method: 'DELETE',
      });
      if (newlyCreated?.token.id === revoking.id) {
        setNewlyCreated(null);
      }
      onFeedback?.({ text: `已吊销令牌「${revoking.label}」`, tone: 'success' });
      setRevoking(null);
      await loadTokens();
    } catch (cause) {
      onFeedback?.({ text: errorMessage(cause), tone: 'error' });
    } finally {
      setBusy(false);
    }
  };

  const activeClientMeta = AGENT_CLIENT_MAP[selectedClient];
  const effectiveScopes = newlyCreated ? newlyCreated.token.scopes : selectedScopes;

  const setupGuide = useMemo(() => {
    if (!endpoint) return null;
    return buildAgentSetupGuide({
      clientId: selectedClient,
      endpoint,
      rawToken: newlyCreated?.raw_token ?? null,
      scopes: effectiveScopes,
    });
  }, [endpoint, selectedClient, newlyCreated, effectiveScopes]);

  const activeCount = tokens.filter((t) => !t.revoked_at).length;

  return (
    <motion.div
      key="data-agent"
      className="ps-stack"
      initial={reduced ? false : { opacity: 0, y: 5 }}
      animate={{ opacity: 1, y: 0 }}
      exit={reduced ? { opacity: 0 } : { opacity: 0, y: -4 }}
      transition={{ duration: 0.15, ease: EASE_OUT_EXPO }}
    >
      <section className="ps-card ps-stack" aria-labelledby="agent-access-heading">
        <div className="ps-section-head" style={{ marginBottom: 0 }}>
          <div className="ps-focus-tags">
            <h2 id="agent-access-heading">本地 AI Agent 接入（MCP / CLI）</h2>
            <span className="ps-badge">{activeCount} 个有效令牌</span>
          </div>
          {endpoint ? (
            <span className="ps-badge ps-badge--issue">
              {endpoint.mode === 'desktop' ? '桌面端口自动发现' : '本地服务'} · {endpoint.host}:{endpoint.port}
            </span>
          ) : null}
        </div>
        <p className="ps-section-desc" style={{ marginBottom: 0 }}>
          支持 Claude Code、Codex、ZCode、Antigravity 及任意标准 stdio MCP 客户端，仅限本机环回地址（<code>127.0.0.1</code>）通信并支持动态清单热更新。外部 Agent 不会跳过人工核对直接修改个人数据集，模型 API 密钥全程留在本机应用内存。
        </p>

        {loadError ? (
          <div className="ps-banner ps-banner--error" role="alert">
            <span>加载 Agent 接入状态失败：{loadError}</span>
            <button type="button" className="ps-btn ps-btn--sm" onClick={() => void loadTokens()}>
              重试
            </button>
          </div>
        ) : null}

        <form className="ps-card-muted ps-stack" onSubmit={(e) => void handleCreate(e)} style={{ gap: 12 }}>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'flex-end' }}>
            <label className="ps-stack" style={{ gap: 4, flex: '1 1 220px' }}>
              <span style={{ fontSize: 12, fontWeight: 550 }}>令牌备注名</span>
              <input
                type="text"
                className="ps-input"
                maxLength={80}
                value={label}
                onChange={(e) => setLabel(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && isImeKeyEvent(e)) {
                    e.preventDefault();
                  }
                }}
                placeholder="例如：Claude Code、Codex、ZCode"
              />
            </label>
            <button type="submit" className="ps-btn ps-btn--primary ps-btn--sm" disabled={busy}>
              生成新令牌
            </button>
          </div>

          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10 }}>
            {SCOPE_OPTIONS.map((option) => {
              const checked = selectedScopes.includes(option.value);
              return (
                <label
                  key={option.value}
                  style={{
                    display: 'inline-flex',
                    flexDirection: 'row',
                    alignItems: 'center',
                    gap: 6,
                    fontSize: 12.5,
                    cursor: 'pointer',
                  }}
                >
                  <input
                    type="checkbox"
                    checked={checked}
                    onChange={() => toggleScope(option.value)}
                  />
                  <strong>{option.label}</strong>
                  <span style={{ color: 'var(--ps-text-muted)' }}>（{option.desc}）</span>
                </label>
              );
            })}
          </div>
        </form>

        <AnimatePresence initial={false}>
          {newlyCreated ? (
            <motion.div
              key={newlyCreated.token.id}
              className="ps-banner ps-banner--success"
              style={{ flexWrap: 'wrap', gap: 10, justifyContent: 'space-between', alignItems: 'center' }}
              initial={reduced ? false : { opacity: 0, y: 4 }}
              animate={{ opacity: 1, y: 0 }}
              exit={reduced ? { opacity: 0 } : { opacity: 0 }}
              transition={{ duration: 0.15 }}
            >
              <div style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
                <strong>
                  令牌「{newlyCreated.token.label}」已创建（<code>{newlyCreated.token.token_prefix}…</code>，明文仅本次展示）
                </strong>
                <span style={{ fontSize: 12 }}>
                  下方所有客户端的命令、配置文件与 Agent 参考提示词已自动填入真实令牌，切换滑块即可直接复制。
                </span>
              </div>
              <div className="ps-focus-secondary-actions">
                <button
                  type="button"
                  className="ps-btn ps-btn--primary ps-btn--sm"
                  onClick={() => void handleCopy('raw-tok', newlyCreated.raw_token, '已复制令牌明文')}
                >
                  {copiedKey === 'raw-tok' ? '已复制令牌' : '仅复制令牌'}
                </button>
                <button
                  type="button"
                  className="ps-btn ps-btn--ghost ps-btn--sm"
                  onClick={() => setNewlyCreated(null)}
                >
                  已保存，隐藏明文
                </button>
              </div>
            </motion.div>
          ) : null}
        </AnimatePresence>

        {endpoint && setupGuide ? (
          <div className="ps-card-muted ps-stack" style={{ gap: 14 }}>
            <div
              style={{
                display: 'flex',
                flexWrap: 'wrap',
                justifyContent: 'space-between',
                alignItems: 'center',
                gap: 10,
              }}
            >
              <SegmentedPill
                options={CLIENT_SEGMENT_OPTIONS}
                value={selectedClient}
                onChange={handleSelectClient}
                ariaLabel="选择要接入的 Agent 客户端"
                layoutId="agent-client-selector"
                size="sm"
                asTabs
              />
              <SegmentedPill
                options={GUIDE_MODE_OPTIONS}
                value={guideMode}
                onChange={setGuideMode}
                ariaLabel="切换接入命令或 Agent 参考提示词"
                layoutId="agent-guide-mode-selector"
                size="sm"
                asTabs
              />
            </div>

            <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
              <span style={{ fontSize: 12.5, color: 'var(--ps-text-muted)' }}>
                {renderInlineCodeText(activeClientMeta.tagline)}
              </span>
              {setupGuide.hasLiveToken ? (
                <span className="ps-badge ps-badge--issue">已自动填入新令牌明文</span>
              ) : (
                <span className="ps-badge">预览模板 · 上方生成令牌后自动填入</span>
              )}
            </div>

            <AnimatePresence mode="wait" initial={false}>
              {guideMode === 'command' ? (
                <motion.div
                  key={`${selectedClient}-command`}
                  className="ps-stack"
                  style={{ gap: 12 }}
                  initial={reduced ? false : { opacity: 0, y: 4 }}
                  animate={{ opacity: 1, y: 0 }}
                  exit={reduced ? { opacity: 0 } : { opacity: 0, y: -4 }}
                  transition={{ duration: 0.14, ease: EASE_OUT_EXPO }}
                >
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                      <strong style={{ fontSize: 13 }}>{activeClientMeta.primaryTitle}</strong>
                      <button
                        type="button"
                        className="ps-btn ps-btn--primary ps-btn--sm"
                        onClick={() =>
                          void handleCopy(
                            `primary-${selectedClient}`,
                            setupGuide.primarySnippet,
                            `已复制 ${activeClientMeta.label} 接入配置`,
                          )
                        }
                      >
                        {copiedKey === `primary-${selectedClient}` ? '已复制' : activeClientMeta.primaryCopyLabel}
                      </button>
                    </div>
                    <pre
                      style={{
                        margin: 0,
                        padding: '10px 12px',
                        borderRadius: 8,
                        background: 'rgba(15, 23, 42, 0.08)',
                        overflowX: 'auto',
                        fontSize: 12,
                        lineHeight: 1.55,
                      }}
                    >
                      <code>{setupGuide.primarySnippet}</code>
                    </pre>
                    <span style={{ fontSize: 12, color: 'var(--ps-text-muted)' }}>
                      {renderInlineCodeText(activeClientMeta.configHint)}
                    </span>
                  </div>

                  <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                      <strong style={{ fontSize: 12.5 }}>{activeClientMeta.secondaryTitle}</strong>
                      <button
                        type="button"
                        className="ps-btn ps-btn--ghost ps-btn--sm"
                        onClick={() =>
                          void handleCopy(
                            `secondary-${selectedClient}`,
                            setupGuide.secondarySnippet,
                            `已复制 ${activeClientMeta.secondaryTitle}`,
                          )
                        }
                      >
                        {copiedKey === `secondary-${selectedClient}` ? '已复制' : activeClientMeta.secondaryCopyLabel}
                      </button>
                    </div>
                    <pre
                      style={{
                        margin: 0,
                        padding: '9px 12px',
                        borderRadius: 8,
                        background: 'rgba(15, 23, 42, 0.06)',
                        overflowX: 'auto',
                        fontSize: 12,
                        lineHeight: 1.5,
                      }}
                    >
                      <code>{setupGuide.secondarySnippet}</code>
                    </pre>
                  </div>
                </motion.div>
              ) : (
                <motion.div
                  key={`${selectedClient}-prompt`}
                  className="ps-stack"
                  style={{ gap: 8 }}
                  initial={reduced ? false : { opacity: 0, y: 4 }}
                  animate={{ opacity: 1, y: 0 }}
                  exit={reduced ? { opacity: 0 } : { opacity: 0, y: -4 }}
                  transition={{ duration: 0.14, ease: EASE_OUT_EXPO }}
                >
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                    <div style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
                      <strong style={{ fontSize: 13 }}>供 {activeClientMeta.label} 参考的接入与使用提示词</strong>
                      <span style={{ fontSize: 12, color: 'var(--ps-text-muted)' }}>
                        直接发给 Agent 让它完成挂载自检，或写入项目规则 / Skill 指导它正确分流写入与按权限调用截图。
                      </span>
                    </div>
                    <button
                      type="button"
                      className="ps-btn ps-btn--primary ps-btn--sm"
                      onClick={() =>
                        void handleCopy(
                          `prompt-${selectedClient}`,
                          setupGuide.agentPrompt,
                          `已复制 ${activeClientMeta.label} 参考提示词`,
                        )
                      }
                    >
                      {copiedKey === `prompt-${selectedClient}` ? '已复制提示词' : '复制 Agent 提示词'}
                    </button>
                  </div>
                  <pre
                    style={{
                      margin: 0,
                      padding: '12px 14px',
                      borderRadius: 8,
                      background: 'rgba(15, 23, 42, 0.07)',
                      whiteSpace: 'pre-wrap',
                      wordBreak: 'break-word',
                      fontSize: 12,
                      lineHeight: 1.6,
                      maxHeight: 360,
                      overflowY: 'auto',
                    }}
                  >
                    <code>{setupGuide.agentPrompt}</code>
                  </pre>
                </motion.div>
              )}
            </AnimatePresence>

            <p style={{ margin: 0, fontSize: 12, color: 'var(--ps-text-muted)' }}>
              端口发现文件：<code>{endpoint.endpoint_file}</code>（不含令牌明文）
            </p>
          </div>
        ) : null}
      </section>

      <section className="ps-card ps-stack" aria-labelledby="lite-sync-heading">
        <div className="ps-section-head" style={{ marginBottom: 0 }}>
          <div>
            <h2 id="lite-sync-heading">插件离线副库实时回流</h2>
            <p className="ps-section-desc" style={{ marginBottom: 0 }}>
              在未开启桌面端时由 Claude Code、Codex 或 Antigravity 插件暂存的排障画板、参考文献与收件箱沉淀，无需重启桌面端即可在此一键幂等合入主库。
            </p>
          </div>
          <button
            type="button"
            className="ps-btn ps-btn--soft ps-btn--sm"
            disabled={syncingLite}
            onClick={() => void handleTriggerLiteSync()}
          >
            {syncingLite ? '正在同步…' : '立即同步插件副库'}
          </button>
        </div>
        {openConflictCount > 0 ? (
          <div className="ps-stack" style={{ gap: 10 }} data-testid="lite-conflict-alert-panel">
            <div
              className="ps-banner"
              role="status"
              style={{
                margin: 0,
                display: 'flex',
                flexWrap: 'wrap',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 10,
              }}
            >
              <span>
                检测到 <strong>{openConflictCount}</strong> 项双端并发修改或归属待确认冲突（已安全保留桌面版本并将插件离线改动归入待处理分支）。
              </span>
              <button
                type="button"
                className="ps-btn ps-btn--primary ps-btn--sm"
                data-testid="open-lite-conflict-workbench-btn"
                onClick={() => void handleOpenConflictWorkbench()}
              >
                ⚖️ 审阅差异并无损合流
              </button>
            </div>

            {openConflicts.length > 0 ? (
              <div className="ps-conflict-inline-list" style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                {openConflicts.map((item) => (
                  <div
                    key={item.conflict_id}
                    data-testid={`open-conflict-row-${item.conflict_id}`}
                    style={{
                      display: 'flex',
                      flexWrap: 'wrap',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      gap: 10,
                      padding: '10px 12px',
                      borderRadius: 10,
                      border: '1px solid rgba(217, 119, 6, 0.28)',
                      background: 'rgba(245, 158, 11, 0.06)',
                    }}
                  >
                    <div style={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
                      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }}>
                        <strong style={{ fontSize: 13 }}>{item.source_title || item.target_board_id}</strong>
                        <span className="ps-badge ps-badge--issue">
                          {CONFLICT_REASON_META[item.reason]?.badge ?? item.reason}
                        </span>
                        <code style={{ fontSize: 11.5 }}>{item.target_board_id}</code>
                      </div>
                      <span style={{ fontSize: 12, color: 'var(--ps-text-muted)' }}>
                        最近检测：{formatTime(item.updated_at)} · 来源副库：<code>{item.store_key}</code>
                      </span>
                    </div>
                    <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
                      <button
                        type="button"
                        className="ps-btn ps-btn--ghost ps-btn--sm"
                        onClick={() => navigate(`/write?board=${encodeURIComponent(item.target_board_id)}`)}
                      >
                        ↗ 查看当前画板
                      </button>
                      <button
                        type="button"
                        className="ps-btn ps-btn--soft ps-btn--sm"
                        data-testid={`review-conflict-btn-${item.conflict_id}`}
                        onClick={() => void handleOpenConflictWorkbench(item.conflict_id)}
                      >
                        打开逐卡对比
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            ) : null}
          </div>
        ) : null}
        {lastResolvedBoardId && openConflictCount === 0 ? (
          <div
            className="ps-banner ps-banner--success"
            role="status"
            data-testid="lite-conflict-resolved-banner"
            style={{
              margin: 0,
              display: 'flex',
              flexWrap: 'wrap',
              alignItems: 'center',
              justifyContent: 'space-between',
              gap: 10,
            }}
          >
            <span>双端冲突已全部无损合流并同步更新账本基线，后续单端编辑不再重复报冲突。</span>
            <button
              type="button"
              className="ps-btn ps-btn--primary ps-btn--sm"
              data-testid="open-resolved-board-btn"
              onClick={() => navigate(`/write?board=${encodeURIComponent(lastResolvedBoardId)}`)}
            >
              ↗ 打开已合流画板
            </button>
          </div>
        ) : null}
        {openConflictCount === 0 && !lastResolvedBoardId ? (
          <p
            data-testid="lite-conflict-empty-state"
            style={{ margin: 0, fontSize: 12.5, color: 'var(--ps-text-muted)' }}
          >
            当前无待处理同步冲突。离线插件暂存的画板、参考文献与收件箱沉淀可点击右上方「立即同步插件副库」幂等合入主库。
          </p>
        ) : null}
        {lastSyncSummary ? (
          <p style={{ margin: 0, fontSize: 12.5, color: 'var(--ps-text-muted)' }}>
            最近扫描 {lastSyncSummary.scanned_stores} 个副库 · 新建画板 {lastSyncSummary.boards_created} · 更新画板 {lastSyncSummary.boards_updated} · 检查点 {lastSyncSummary.checkpoints_imported} · 沉淀资料 {lastSyncSummary.references_imported + (lastSyncSummary.inbox_imported ?? 0)}
          </p>
        ) : null}
      </section>

      <section className="ps-card ps-stack" aria-labelledby="agent-tokens-list-heading">
        <div className="ps-section-head" style={{ marginBottom: 0 }}>
          <h2 id="agent-tokens-list-heading">已签发令牌</h2>
          <button
            type="button"
            className="ps-btn ps-btn--ghost ps-btn--sm"
            disabled={loading}
            onClick={() => void loadTokens()}
          >
            刷新
          </button>
        </div>

        {loading && tokens.length === 0 ? (
          <p className="ps-section-desc" style={{ marginBottom: 0 }}>正在加载…</p>
        ) : tokens.length === 0 ? (
          <p className="ps-section-desc" style={{ marginBottom: 0 }}>
            尚未签发任何外部 Agent 令牌；未签发时所有 <code>/api/agent/v1/*</code> 接口默认拒绝访问。
          </p>
        ) : (
          <ul className="ps-diary-table">
            {tokens.map((item) => {
              const isRevoked = Boolean(item.revoked_at);
              return (
                <li
                  key={item.id}
                  className="ps-diary-row"
                  style={{ opacity: isRevoked ? 0.6 : 1 }}
                >
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                      <strong>{item.label}</strong>
                      <code>{item.token_prefix}…</code>
                      {isRevoked ? (
                        <span className="ps-badge">已吊销</span>
                      ) : (
                        <span className="ps-badge ps-badge--issue">有效</span>
                      )}
                      {item.scopes.map((scope) => (
                        <span key={scope} className="ps-badge">
                          {SCOPE_LABEL_MAP[scope] ?? scope}
                        </span>
                      ))}
                    </div>
                    <span style={{ fontSize: 12, color: 'var(--ps-text-muted)' }}>
                      创建：{formatTime(item.created_at)} · 最近使用：{formatTime(item.last_used_at)}
                      {isRevoked ? ` · 吊销：${formatTime(item.revoked_at)}` : ''}
                    </span>
                  </div>
                  {!isRevoked ? (
                    <button
                      type="button"
                      className="ps-btn ps-btn--danger ps-btn--sm"
                      disabled={busy}
                      onClick={() => setRevoking(item)}
                    >
                      吊销
                    </button>
                  ) : null}
                </li>
              );
            })}
          </ul>
        )}
      </section>

      <ConfirmDialog
        open={Boolean(revoking)}
        title="吊销外部 Agent 令牌？"
        onClose={() => setRevoking(null)}
      >
        {revoking ? (
          <div className="ps-stack" style={{ gap: 14 }}>
            <p style={{ margin: 0, fontSize: 13.5, lineHeight: 1.6 }}>
              吊销后，使用「<strong>{revoking.label}</strong>」（<code>{revoking.token_prefix}…</code>）的客户端将立即收到 HTTP 401，无法再调用 Pensieve MCP 或 API。已写入的思考画板和资料会保留。
            </p>
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
              <button
                type="button"
                className="ps-btn ps-btn--ghost ps-btn--sm"
                disabled={busy}
                onClick={() => setRevoking(null)}
              >
                取消
              </button>
              <button
                type="button"
                className="ps-btn ps-btn--danger ps-btn--sm"
                disabled={busy}
                onClick={() => void handleRevoke()}
              >
                确认吊销
              </button>
            </div>
          </div>
        ) : null}
      </ConfirmDialog>

      {conflictModalOpen ? (
        <Suspense fallback={null}>
          <LiteConflictResolverModal
            open={conflictModalOpen}
            conflicts={openConflicts}
            initialConflictId={activeConflictId}
            onClose={() => setConflictModalOpen(false)}
            onResolved={(result) => void handleConflictResolved(result)}
            onTriggerSync={handleTriggerLiteSync}
          />
        </Suspense>
      ) : null}
    </motion.div>
  );
}
