import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Link } from 'react-router-dom';
import { AnimatePresence, motion } from 'motion/react';
import { useEscapeLayer } from '../../ui/escapeLayer';
import { SlidingCapsuleThumb, useSlidingCapsule } from '../../ui/motion';
import { playUiSound } from '../../ui/sound';
import {
  batchUpdateKnowledgeMode,
  fetchKnowledgeDocuments,
  fetchMemoryRecallPreview,
  fetchPersonalProfile,
  quickAddKnowledge,
  savePersonalProfileApi,
  updateKnowledgeMode,
} from './api';
import {
  compileLiveProfilePreview,
  inspectSidecarProvenance,
  type MemoryRecallPreviewResult,
  type MemorySidecarPreviewItem,
} from './memoryGovernance';
import type {
  ActiveKbItem,
  GlossaryEntry,
  KbMode,
  KnowledgeDocumentItem,
  PersonalProfileRecord,
} from './types';

export interface PersonalProfileDrawerProps {
  open: boolean;
  onClose: () => void;
  hasDiaryText: boolean;
  activeKb: ActiveKbItem[];
  defaultPreviewTopic?: string;
  currentDiaryId?: string | null;
  currentDiaryDate?: string | null;
  reducedMotion?: boolean;
  onProfileSummaryChange?: (summary: { profileEnabled: boolean; contextKbCount: number }) => void;
  onApplyToCurrentDiary?: () => void;
  onOpenSourceDoc?: (docId: string, highlightQuote?: string) => void;
  onSpawnRecalledCandidate?: (item: MemorySidecarPreviewItem) => Promise<void> | void;
}

type DrawerTab = 'profile' | 'knowledge' | 'sandbox';
type KbFilter = 'all' | KbMode;

const KB_MODE_OPTIONS: ReadonlyArray<{ value: KbMode; label: string; title: string }> = [
  {
    value: 'context',
    label: '背景注入',
    title: '按段落检索命中后，自动注入当轮思考尾部辅助理解术语与业务关系',
  },
  {
    value: 'sidecar',
    label: '仅旁路',
    title: '仅作为卡片右上角 📎 旁路参考提示，不自动进入主拆解模型',
  },
  {
    value: 'off',
    label: '停用',
    title: '仅保留原文存档，不参与实时思考检索',
  },
];

function normalizeGlossaryEntries(entries: ReadonlyArray<GlossaryEntry>): GlossaryEntry[] {
  return entries
    .map((item) => ({ term: item.term.trim(), definition: item.definition.trim() }))
    .filter((item) => item.term.length > 0);
}

function isGlossaryEqual(
  a: ReadonlyArray<GlossaryEntry>,
  b: ReadonlyArray<GlossaryEntry>,
): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (a[i]?.term !== b[i]?.term || a[i]?.definition !== b[i]?.definition) {
      return false;
    }
  }
  return true;
}

function KbModeCapsuleSwitch({
  value,
  ariaLabel,
  disabled = false,
  reducedMotion = false,
  onChange,
}: {
  value: KbMode;
  ariaLabel: string;
  disabled?: boolean;
  reducedMotion?: boolean;
  onChange: (mode: KbMode) => void;
}) {
  const capsule = useSlidingCapsule(value);
  return (
    <div
      ref={capsule.trackRef}
      className="tg-kb-mode-group"
      role="group"
      aria-label={ariaLabel}
      data-slider-ready={capsule.ready ? 'true' : 'false'}
    >
      <SlidingCapsuleThumb
        geometry={capsule.geometry}
        animate={capsule.animate}
        reducedMotion={reducedMotion}
        className="tg-kb-mode-pill"
      />
      {KB_MODE_OPTIONS.map((opt) => {
        const selected = value === opt.value;
        return (
          <button
            key={opt.value}
            ref={(el) => capsule.setItemRef(opt.value, el)}
            type="button"
            disabled={disabled}
            aria-pressed={selected}
            className={selected ? 'is-selected' : ''}
            title={opt.title}
            onClick={() => {
              if (!selected && !disabled) {
                playUiSound('pill');
                onChange(opt.value);
              }
            }}
          >
            {opt.label}
          </button>
        );
      })}
    </div>
  );
}

function DrawerSwitchRow({
  title,
  description,
  checked,
  compact = false,
  onChange,
}: {
  title: string;
  description: string;
  checked: boolean;
  compact?: boolean;
  onChange: (next: boolean) => void;
}) {
  return (
    <label className={`tg-drawer-toggle${compact ? ' tg-drawer-toggle--compact' : ''}${checked ? ' is-checked' : ''}`}>
      <span className="tg-drawer-toggle-copy">
        <strong>{title}</strong>
        <small>{description}</small>
      </span>
      <span className="tg-switch-control">
        <input
          type="checkbox"
          role="switch"
          aria-checked={checked}
          checked={checked}
          onChange={(event) => {
            playUiSound('pill');
            onChange(event.target.checked);
          }}
        />
        <span className="tg-switch-track" aria-hidden="true">
          <span className="tg-switch-thumb" />
        </span>
      </span>
    </label>
  );
}

export function PersonalProfileDrawer({
  open,
  onClose,
  hasDiaryText,
  activeKb,
  defaultPreviewTopic = '',
  currentDiaryId = null,
  currentDiaryDate = null,
  reducedMotion = false,
  onProfileSummaryChange,
  onApplyToCurrentDiary,
  onOpenSourceDoc,
  onSpawnRecalledCandidate,
}: PersonalProfileDrawerProps) {
  const [tab, setTab] = useState<DrawerTab>('profile');
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const tabCapsule = useSlidingCapsule(tab);

  // 个人画像表单状态
  const [profileMeta, setProfileMeta] = useState<PersonalProfileRecord | null>(null);
  const [enabled, setEnabled] = useState(true);
  const [roleContext, setRoleContext] = useState('');
  const [glossary, setGlossary] = useState<GlossaryEntry[]>([]);
  const [splittingPrefs, setSplittingPrefs] = useState('');
  const [autoMergeMemories, setAutoMergeMemories] = useState(true);
  const termInputRefs = useRef<Array<HTMLInputElement | null>>([]);
  const pendingFocusTermIndexRef = useRef<number | null>(null);

  // 知识库状态
  const [kbDocs, setKbDocs] = useState<KnowledgeDocumentItem[]>([]);
  const [kbCounts, setKbCounts] = useState<Record<KbMode, number>>({ context: 0, sidecar: 0, off: 0 });
  const [kbFilter, setKbFilter] = useState<KbFilter>('all');
  const [kbSearch, setKbSearch] = useState('');
  const [updatingDocId, setUpdatingDocId] = useState<string | null>(null);
  const [batchUpdatingMode, setBatchUpdatingMode] = useState<KbMode | null>(null);
  const [showQuickAdd, setShowQuickAdd] = useState(false);
  const [quickTitle, setQuickTitle] = useState('');
  const [quickContent, setQuickContent] = useState('');
  const [quickMode, setQuickMode] = useState<KbMode>('context');
  const [addingQuick, setAddingQuick] = useState(false);

  // 召回预演沙盒状态
  const [previewQuery, setPreviewQuery] = useState('');
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewResult, setPreviewResult] = useState<MemoryRecallPreviewResult | null>(null);
  const [spawnedRefIds, setSpawnedRefIds] = useState<ReadonlySet<string>>(() => new Set());
  const [spawningRefId, setSpawningRefId] = useState<string | null>(null);

  const loadAll = useCallback(
    async (signal?: AbortSignal) => {
      setLoading(true);
      setError(null);
      try {
        const [profile, kb] = await Promise.all([
          fetchPersonalProfile(signal),
          fetchKnowledgeDocuments(signal),
        ]);
        if (signal?.aborted) return;
        setProfileMeta(profile);
        setEnabled(profile.configured ? profile.enabled : true);
        setRoleContext(profile.role_context);
        setGlossary(profile.glossary);
        setSplittingPrefs(profile.splitting_prefs);
        setAutoMergeMemories(profile.configured ? profile.auto_merge_memories : true);
        setKbDocs(kb.documents);
        setKbCounts(kb.counts);
        onProfileSummaryChange?.({
          profileEnabled: profile.configured && profile.enabled && Boolean(profile.compiled_preview),
          contextKbCount: kb.counts.context,
        });
      } catch (cause: unknown) {
        if (signal?.aborted) return;
        setError(cause instanceof Error ? cause.message : '读取个人画像与知识库失败');
      } finally {
        if (!signal?.aborted) setLoading(false);
      }
    },
    [onProfileSummaryChange],
  );

  useEffect(() => {
    if (!open) return;
    setNotice(null);
    setError(null);
    if (!previewQuery.trim() && defaultPreviewTopic.trim()) {
      setPreviewQuery(defaultPreviewTopic.trim().slice(0, 160));
    }
    const controller = new AbortController();
    void loadAll(controller.signal);
    return () => controller.abort();
  }, [open, loadAll, defaultPreviewTopic]);

  const liveCompilation = useMemo(
    () =>
      compileLiveProfilePreview({
        enabled,
        roleContext,
        glossary,
        splittingPrefs,
        autoMergeMemories,
        confirmedMemories: profileMeta?.confirmed_memories ?? [],
      }),
    [enabled, roleContext, glossary, splittingPrefs, autoMergeMemories, profileMeta?.confirmed_memories],
  );

  const runRecallPreview = useCallback(
    async (explicitQuery?: string) => {
      const targetQ = (explicitQuery ?? previewQuery).trim();
      if (!targetQ) return;
      setPreviewLoading(true);
      setError(null);
      try {
        const res = await fetchMemoryRecallPreview({
          q: targetQ,
          excludeDiaryId: currentDiaryId,
          excludeDate: currentDiaryDate,
          limit: 6,
        });
        setPreviewResult(res);
      } catch (cause: unknown) {
        setError(cause instanceof Error ? cause.message : '预演记忆召回失败');
      } finally {
        setPreviewLoading(false);
      }
    },
    [previewQuery, currentDiaryId, currentDiaryDate],
  );

  useEffect(() => {
    const idx = pendingFocusTermIndexRef.current;
    if (idx === null) return;
    pendingFocusTermIndexRef.current = null;
    requestAnimationFrame(() => {
      termInputRefs.current[idx]?.focus();
    });
  }, [glossary.length]);

  useEscapeLayer(open, onClose);

  const cleanedGlossary = useMemo(() => normalizeGlossaryEntries(glossary), [glossary]);

  const isDirty = useMemo(() => {
    if (!profileMeta) return false;
    const baseEnabled = profileMeta.configured ? profileMeta.enabled : true;
    const baseAutoMerge = profileMeta.configured ? profileMeta.auto_merge_memories : true;
    const baseGlossary = normalizeGlossaryEntries(profileMeta.glossary);
    return (
      enabled !== baseEnabled ||
      autoMergeMemories !== baseAutoMerge ||
      roleContext.trim() !== profileMeta.role_context.trim() ||
      splittingPrefs.trim() !== profileMeta.splitting_prefs.trim() ||
      !isGlossaryEqual(cleanedGlossary, baseGlossary)
    );
  }, [profileMeta, enabled, autoMergeMemories, roleContext, splittingPrefs, cleanedGlossary]);

  const activeKbDocIds = useMemo(() => new Set(activeKb.map((item) => item.doc_id)), [activeKb]);
  const totalKbCount = kbDocs.length;

  const filteredKbDocs = useMemo(() => {
    const q = kbSearch.trim().toLocaleLowerCase();
    return kbDocs.filter((doc) => {
      if (kbFilter !== 'all' && doc.kb_mode !== kbFilter) return false;
      if (!q) return true;
      return `${doc.title} ${doc.preview}`.toLocaleLowerCase().includes(q);
    });
  }, [kbDocs, kbFilter, kbSearch]);

  const handleAddTerm = useCallback(() => {
    setNotice(null);
    setGlossary((prev) => {
      pendingFocusTermIndexRef.current = prev.length;
      return [...prev, { term: '', definition: '' }];
    });
  }, []);

  const handleChangeTerm = (index: number, field: 'term' | 'definition', value: string) => {
    setNotice(null);
    setGlossary((prev) =>
      prev.map((item, idx) => (idx === index ? { ...item, [field]: value } : item)),
    );
  };

  const handleRemoveTerm = (index: number) => {
    setNotice(null);
    setGlossary((prev) => prev.filter((_, idx) => idx !== index));
  };

  const handleSaveProfile = useCallback(
    async (applyNow: boolean) => {
      if (saving) return;
      // 已保存且未修改，仅用户主动触发“按当前画像重拆”时直接触发重拆，无需重复写库
      if (applyNow && !isDirty && profileMeta?.configured && onApplyToCurrentDiary) {
        onApplyToCurrentDiary();
        setNotice('正在按当前画像重新拆解本篇内容…');
        return;
      }
      setSaving(true);
      setError(null);
      setNotice(null);
      try {
        const saved = await savePersonalProfileApi({
          enabled,
          role_context: roleContext,
          glossary: cleanedGlossary,
          splitting_prefs: splittingPrefs,
          auto_merge_memories: autoMergeMemories,
        });
        setProfileMeta(saved);
        setGlossary(saved.glossary);
        onProfileSummaryChange?.({
          profileEnabled: saved.enabled && Boolean(saved.compiled_preview),
          contextKbCount: kbCounts.context,
        });
        if (applyNow && onApplyToCurrentDiary) {
          onApplyToCurrentDiary();
          setNotice('已保存并开始按新视角重拆本篇…');
        } else {
          setNotice('已保存 · 新会话自动生效');
        }
      } catch (cause: unknown) {
        setError(cause instanceof Error ? cause.message : '保存个人画像失败');
      } finally {
        setSaving(false);
      }
    },
    [
      saving,
      isDirty,
      profileMeta,
      onApplyToCurrentDiary,
      enabled,
      roleContext,
      cleanedGlossary,
      splittingPrefs,
      autoMergeMemories,
      onProfileSummaryChange,
      kbCounts.context,
    ],
  );

  // 抽屉内支持 Cmd/Ctrl+S 快捷保存个人画像，阻止穿透到画布打点
  useEffect(() => {
    if (!open || tab !== 'profile') return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing) return;
      if ((event.metaKey || event.ctrlKey) && !event.shiftKey && event.key.toLowerCase() === 's') {
        event.preventDefault();
        event.stopPropagation();
        if (isDirty && !saving) {
          void handleSaveProfile(false);
        }
      }
    };
    window.addEventListener('keydown', onKeyDown, true);
    return () => window.removeEventListener('keydown', onKeyDown, true);
  }, [open, tab, isDirty, saving, handleSaveProfile]);

  const handleChangeDocMode = async (docId: string, nextMode: KbMode) => {
    setUpdatingDocId(docId);
    setError(null);
    setNotice(null);
    try {
      const updated = await updateKnowledgeMode(docId, nextMode);
      const nextDocs = kbDocs.map((doc) => (doc.id === docId ? updated : doc));
      const nextCounts: Record<KbMode, number> = { context: 0, sidecar: 0, off: 0 };
      for (const doc of nextDocs) {
        nextCounts[doc.kb_mode] += 1;
      }
      setKbDocs(nextDocs);
      setKbCounts(nextCounts);
      onProfileSummaryChange?.({
        profileEnabled: Boolean(profileMeta?.enabled && profileMeta?.compiled_preview),
        contextKbCount: nextCounts.context,
      });
    } catch (cause: unknown) {
      setError(cause instanceof Error ? cause.message : '切换知识库模式失败');
    } finally {
      setUpdatingDocId(null);
    }
  };

  const handleBatchChangeFilteredMode = async (nextMode: KbMode) => {
    const targetIds = filteredKbDocs
      .filter((doc) => doc.kb_mode !== nextMode)
      .map((doc) => doc.id);
    if (targetIds.length === 0 || batchUpdatingMode !== null) return;
    setBatchUpdatingMode(nextMode);
    setError(null);
    setNotice(null);
    try {
      const res = await batchUpdateKnowledgeMode(targetIds, nextMode);
      const updatedMap = new Map(res.documents.map((d) => [d.id, d]));
      const nextDocs = kbDocs.map((doc) => updatedMap.get(doc.id) ?? doc);
      setKbDocs(nextDocs);
      setKbCounts(res.counts);
      const modeName = nextMode === 'context' ? '背景注入' : nextMode === 'sidecar' ? '仅旁路' : '停用';
      setNotice(`✓ 已批量将 ${res.updated} 篇资料设为「${modeName}」`);
      onProfileSummaryChange?.({
        profileEnabled: Boolean(profileMeta?.enabled && profileMeta?.compiled_preview),
        contextKbCount: res.counts.context,
      });
    } catch (cause: unknown) {
      setError(cause instanceof Error ? cause.message : '批量切换知识库模式失败');
    } finally {
      setBatchUpdatingMode(null);
    }
  };

  const handleSpawnCandidate = async (item: MemorySidecarPreviewItem) => {
    if (!onSpawnRecalledCandidate || spawningRefId || spawnedRefIds.has(item.ref_id)) return;
    setSpawningRefId(item.ref_id);
    try {
      await onSpawnRecalledCandidate(item);
      setSpawnedRefIds((prev) => {
        const next = new Set(prev);
        next.add(item.ref_id);
        return next;
      });
    } finally {
      setSpawningRefId(null);
    }
  };

  const handleQuickAdd = async () => {
    if (!quickTitle.trim() || !quickContent.trim()) return;
    setAddingQuick(true);
    setError(null);
    setNotice(null);
    try {
      const res = await quickAddKnowledge({
        title: quickTitle.trim(),
        content: quickContent.trim(),
        kb_mode: quickMode,
      });
      setQuickTitle('');
      setQuickContent('');
      setShowQuickAdd(false);
      setKbFilter('all');
      await loadAll();
      setNotice(
        res.added > 0
          ? `已录入「${res.document?.title ?? ''}」，下一轮思考生效`
          : '资料库已存在相同内容，已同步更新模式',
      );
    } catch (cause: unknown) {
      setError(cause instanceof Error ? cause.message : '新增知识卡片失败');
    } finally {
      setAddingQuick(false);
    }
  };

  const kbBadgeText =
    totalKbCount > 0 ? `${kbCounts.context}/${totalKbCount}` : '0';

  const footerStatusText = error
    ? null
    : notice
      ? notice
      : isDirty
        ? '有未保存改动'
        : profileMeta?.configured
          ? enabled
            ? '已保存 · 新会话自动生效'
            : '已暂停注入'
          : '填写后点击保存生效';

  const footerStatusTone = notice
    ? 'saved'
    : isDirty
      ? 'dirty'
      : profileMeta?.configured && enabled
        ? 'saved'
        : 'muted';

  const drawerNode = (
    <AnimatePresence>
      {open ? (
        <motion.div
          className="tg-drawer-backdrop"
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: reducedMotion ? 0.08 : 0.16 }}
          onClick={onClose}
        >
          <motion.aside
            role="dialog"
            aria-modal="true"
            aria-label="个人画像与知识库配置"
            className="tg-drawer"
            initial={reducedMotion ? { opacity: 0 } : { opacity: 0, x: 24 }}
            animate={{ opacity: 1, x: 0 }}
            exit={reducedMotion ? { opacity: 0 } : { opacity: 0, x: 24 }}
            transition={
              reducedMotion
                ? { duration: 0.1 }
                : { type: 'spring', stiffness: 420, damping: 36 }
            }
            onClick={(event) => event.stopPropagation()}
          >
            <header className="tg-drawer-header">
              <div className="tg-drawer-title-wrap">
                <h3>个人画像 · 知识库</h3>
                <p>让实时拆解理解你的角色语境、常用术语与参考资料</p>
              </div>
              <button
                type="button"
                className="tg-drawer-close-btn"
                aria-label="关闭画像与知识库抽屉"
                title="关闭（Esc）"
                onClick={onClose}
              >
                ×
              </button>
            </header>

            <div className="tg-drawer-nav-bar">
              <div
                ref={tabCapsule.trackRef}
                className="tg-drawer-tabs"
                role="tablist"
                aria-label="画像与知识库切换"
                data-slider-ready={tabCapsule.ready ? 'true' : 'false'}
              >
                <SlidingCapsuleThumb
                  geometry={tabCapsule.geometry}
                  animate={tabCapsule.animate}
                  reducedMotion={reducedMotion}
                  className="tg-drawer-tab-pill"
                />
                <button
                  ref={(el) => tabCapsule.setItemRef('profile', el)}
                  type="button"
                  role="tab"
                  aria-selected={tab === 'profile'}
                  className={tab === 'profile' ? 'is-active' : ''}
                  onClick={() => {
                    if (tab !== 'profile') {
                      playUiSound('pill');
                      setTab('profile');
                    }
                  }}
                >
                  <span>个人画像</span>
                  {profileMeta?.enabled && profileMeta?.compiled_preview ? (
                    <span className="tg-drawer-dot" aria-hidden="true" />
                  ) : null}
                </button>
                <button
                  ref={(el) => tabCapsule.setItemRef('knowledge', el)}
                  type="button"
                  role="tab"
                  aria-selected={tab === 'knowledge'}
                  className={tab === 'knowledge' ? 'is-active' : ''}
                  onClick={() => {
                    if (tab !== 'knowledge') {
                      playUiSound('pill');
                      setTab('knowledge');
                    }
                  }}
                >
                  <span>知识库</span>
                  <span className="tg-drawer-tab-count" title="背景注入数 / 全部文档数">
                    {kbBadgeText}
                  </span>
                </button>
                <button
                  ref={(el) => tabCapsule.setItemRef('sandbox', el)}
                  type="button"
                  role="tab"
                  aria-selected={tab === 'sandbox'}
                  className={tab === 'sandbox' ? 'is-active' : ''}
                  onClick={() => {
                    if (tab !== 'sandbox') {
                      playUiSound('pill');
                      setTab('sandbox');
                      if (!previewResult && (previewQuery.trim() || defaultPreviewTopic.trim())) {
                        const seed = previewQuery.trim() || defaultPreviewTopic.trim().slice(0, 160);
                        if (!previewQuery.trim()) setPreviewQuery(seed);
                        void runRecallPreview(seed);
                      }
                    }
                  }}
                >
                  <span>召回预演</span>
                </button>
              </div>
            </div>

            {activeKb.length > 0 ? (
              <div className="tg-drawer-active-kb" role="status">
                <span className="tg-drawer-active-kb-label">✦ 本轮已引用</span>
                <div className="tg-drawer-active-kb-chips">
                  {activeKb.map((item) => (
                    <span
                      key={`${item.doc_id}-${item.heading}`}
                      className="tg-drawer-active-kb-chip"
                      title={item.snippet}
                    >
                      {item.title}
                      {item.heading && item.heading !== item.title ? ` · ${item.heading}` : ''}
                    </span>
                  ))}
                </div>
              </div>
            ) : null}

            {error ? (
              <p className="tg-drawer-error" role="alert">
                {error}
              </p>
            ) : null}

            <div className="tg-drawer-body">
              {loading && !profileMeta ? (
                <p className="tg-drawer-muted">正在加载配置…</p>
              ) : tab === 'profile' ? (
                <div className="tg-drawer-section">
                  <DrawerSwitchRow
                    title="启用会话固定个人画像"
                    description="锁定在提示词首部，整篇写作命中前缀缓存零额外延迟"
                    checked={enabled}
                    onChange={(next) => {
                      setEnabled(next);
                      setNotice(null);
                    }}
                  />

                  {!enabled ? (
                    <p className="tg-drawer-paused-hint" role="status">
                      当前已暂停注入个人画像；下方内容仍会保留，重新开启后生效。
                    </p>
                  ) : null}

                  <div className={`tg-drawer-profile-fields${enabled ? '' : ' is-paused'}`}>
                    <div className="tg-drawer-field">
                      <div className="tg-drawer-field-head">
                        <label htmlFor="tg-profile-role">角色与工作主线</label>
                        <span className="tg-drawer-char-count">{roleContext.length}/600</span>
                      </div>
                      <textarea
                        id="tg-profile-role"
                        rows={3}
                        maxLength={600}
                        value={roleContext}
                        onChange={(event) => {
                          setRoleContext(event.target.value);
                          setNotice(null);
                        }}
                        placeholder="例如：负责 AI 产品研发与架构落地，日常记录技术选型、需求评审、实验复盘与论文笔记，重点关注延迟、成本与用户体验取舍。"
                      />
                    </div>

                    <div className="tg-drawer-field">
                      <div className="tg-drawer-field-head">
                        <span className="tg-drawer-field-title">
                          常用术语 / 缩写词表
                          {cleanedGlossary.length > 0 ? (
                            <small className="tg-drawer-inline-count">{cleanedGlossary.length}</small>
                          ) : null}
                        </span>
                        <button
                          type="button"
                          className="tg-drawer-btn tg-drawer-btn--ghost tg-drawer-btn--sm"
                          onClick={() => handleAddTerm()}
                        >
                          + 添加术语
                        </button>
                      </div>

                      {glossary.length === 0 ? (
                        <div className="tg-glossary-empty">
                          <p className="tg-drawer-muted">
                            填入容易被模型误读的缩写、代号或特定语境词（如「FDE」「SLO」「灰度放量」），避免拆解时按字面意思理解跑偏。
                          </p>
                        </div>
                      ) : (
                        <div className="tg-glossary-list">
                          {glossary.map((item, idx) => (
                            <div key={idx} className="tg-glossary-row">
                              <input
                                ref={(el) => {
                                  termInputRefs.current[idx] = el;
                                }}
                                type="text"
                                maxLength={60}
                                placeholder="缩写或内部词（如 FDE）"
                                aria-label={`术语 ${idx + 1}`}
                                value={item.term}
                                onChange={(event) =>
                                  handleChangeTerm(idx, 'term', event.target.value)
                                }
                              />
                              <input
                                type="text"
                                maxLength={200}
                                placeholder="含义（如 驻场解决方案工程师，连接交付与产品迭代）"
                                aria-label={`术语含义 ${idx + 1}`}
                                value={item.definition}
                                onChange={(event) =>
                                  handleChangeTerm(idx, 'definition', event.target.value)
                                }
                                onKeyDown={(event) => {
                                  if (event.nativeEvent.isComposing) return;
                                  if (event.key === 'Enter' && idx === glossary.length - 1 && item.term.trim()) {
                                    event.preventDefault();
                                    handleAddTerm();
                                  }
                                }}
                              />
                              <button
                                type="button"
                                className="tg-glossary-remove-btn"
                                aria-label={`删除术语 ${item.term || idx + 1}`}
                                title="删除此术语"
                                onClick={() => handleRemoveTerm(idx)}
                              >
                                ×
                              </button>
                            </div>
                          ))}
                        </div>
                      )}
                    </div>

                    <div className="tg-drawer-field">
                      <div className="tg-drawer-field-head">
                        <label htmlFor="tg-profile-splitting">拆解角度与粒度偏好</label>
                        <span className="tg-drawer-char-count">{splittingPrefs.length}/600</span>
                      </div>
                      <textarea
                        id="tg-profile-splitting"
                        rows={3}
                        maxLength={600}
                        value={splittingPrefs}
                        onChange={(event) => {
                          setSplittingPrefs(event.target.value);
                          setNotice(null);
                        }}
                        placeholder="例如：技术复盘优先按「现象 → 根因假设 → 验证结论 → 下一步行动」拆解；方案对比才拆优缺点，日常笔记保持简洁不过度切碎。"
                      />
                    </div>

                    <DrawerSwitchRow
                      title="自动融合已确认的个人事实与偏好"
                      description={
                        profileMeta && profileMeta.confirmed_memories.length > 0
                          ? `当前可融合 ${profileMeta.confirmed_memories.length} 条已确认长期记忆`
                          : '暂无已确认长期记忆；确认后会自动并入上下文'
                      }
                      checked={autoMergeMemories}
                      compact
                      onChange={(next) => {
                        setAutoMergeMemories(next);
                        setNotice(null);
                      }}
                    />
                  </div>

                  {profileMeta && profileMeta.confirmed_memories.length > 0 ? (
                    <details className="tg-drawer-details">
                      <summary>查看已确认记忆（{profileMeta.confirmed_memories.length} 条）</summary>
                      <ul>
                        {profileMeta.confirmed_memories.map((mem) => (
                          <li key={mem.id}>
                            <span className="tg-mem-kind">{mem.kind === 'fact' ? '事实' : '偏好'}</span>
                            <span>{mem.text}</span>
                          </li>
                        ))}
                      </ul>
                    </details>
                  ) : null}

                  <div className={`tg-profile-budget-bar${liveCompilation.truncated ? ' is-truncated' : ''}`}>
                    <div className="tg-profile-budget-head">
                      <span>
                        {enabled
                          ? liveCompilation.truncated
                            ? `前缀预算超出 ${liveCompilation.rawChars - liveCompilation.budgetMax} 字（保存时自动截断至 ${liveCompilation.budgetMax} 字）`
                            : 'RadixAttention 会话固定前缀预算'
                          : '会话前缀注入已暂停'}
                      </span>
                      <strong>
                        {liveCompilation.usedChars}/{liveCompilation.budgetMax} 字
                      </strong>
                    </div>
                    <div className="tg-profile-budget-track" aria-hidden="true">
                      <span
                        className="tg-profile-budget-fill"
                        style={{ width: `${Math.round(liveCompilation.usageRatio * 100)}%` }}
                      />
                    </div>
                  </div>

                  {liveCompilation.compiled ? (
                    <details className="tg-drawer-details">
                      <summary>查看实时编译前缀预览（{liveCompilation.usedChars} 字）</summary>
                      <pre>{liveCompilation.compiled}</pre>
                    </details>
                  ) : null}
                </div>
              ) : tab === 'knowledge' ? (
                <div className="tg-drawer-section">
                  <div className="tg-kb-toolbar">
                    <button
                      type="button"
                      className={`tg-drawer-btn tg-drawer-btn--sm${showQuickAdd ? ' tg-drawer-btn--active' : ' tg-drawer-btn--soft'}`}
                      onClick={() => setShowQuickAdd((v) => !v)}
                    >
                      {showQuickAdd ? '收起快捷录入' : '+ 快捷录入知识'}
                    </button>
                    <Link to="/inbox" className="tg-drawer-link" onClick={onClose}>
                      批量导入文件 →
                    </Link>
                  </div>

                  {showQuickAdd ? (
                    <div className="tg-kb-quick-form">
                      <input
                        type="text"
                        maxLength={300}
                        placeholder="标题（例如：本地推理延迟预算与压测基线）"
                        aria-label="知识卡片标题"
                        value={quickTitle}
                        onChange={(event) => setQuickTitle(event.target.value)}
                      />
                      <textarea
                        rows={4}
                        placeholder="粘贴项目约定、架构边界、指标口径或常用资料。系统会按段落切块，写到相关话题时按所选模式自动召回。"
                        aria-label="知识卡片内容"
                        value={quickContent}
                        onChange={(event) => setQuickContent(event.target.value)}
                      />
                      <div className="tg-kb-quick-actions">
                        <KbModeCapsuleSwitch
                          value={quickMode}
                          ariaLabel="新知识卡片模式"
                          reducedMotion={reducedMotion}
                          onChange={(mode) => setQuickMode(mode)}
                        />
                        <button
                          type="button"
                          className="tg-drawer-primary tg-drawer-btn--sm"
                          disabled={addingQuick || !quickTitle.trim() || !quickContent.trim()}
                          onClick={() => void handleQuickAdd()}
                        >
                          {addingQuick ? '存入中…' : '存入知识库'}
                        </button>
                      </div>
                    </div>
                  ) : null}

                  <div className="tg-kb-filter-bar" role="group" aria-label="按召回模式筛选文档">
                    {(
                      [
                        { key: 'all', label: '全部', count: totalKbCount },
                        { key: 'context', label: '背景注入', count: kbCounts.context },
                        { key: 'sidecar', label: '仅旁路', count: kbCounts.sidecar },
                        { key: 'off', label: '停用', count: kbCounts.off },
                      ] as const
                    ).map((item) => {
                      const active = kbFilter === item.key;
                      return (
                        <button
                          key={item.key}
                          type="button"
                          className={`tg-kb-filter-chip${active ? ' is-active' : ''}`}
                          aria-pressed={active}
                          onClick={() => setKbFilter(item.key)}
                        >
                          <span>{item.label}</span>
                          <small>{item.count}</small>
                        </button>
                      );
                    })}
                  </div>

                  <p className="tg-kb-mode-legend">
                    <strong>背景注入</strong>：命中后自动辅助拆解 · <strong>仅旁路</strong>：仅在卡片右上角提示 📎
                  </p>

                  {totalKbCount > 3 ? (
                    <input
                      type="search"
                      className="tg-kb-search-input"
                      aria-label="搜索知识库文档"
                      placeholder="按标题或摘要筛选文档…"
                      value={kbSearch}
                      onChange={(event) => setKbSearch(event.target.value)}
                    />
                  ) : null}

                  {totalKbCount > 1 && filteredKbDocs.length > 1 ? (
                    <div className="tg-kb-batch-bar" role="group" aria-label="批量切换当前列表文档召回模式">
                      <span className="tg-kb-batch-label">
                        当前 {filteredKbDocs.length} 篇批量分流：
                      </span>
                      <div className="tg-kb-batch-btns">
                        {KB_MODE_OPTIONS.map((opt) => {
                          const diffCount = filteredKbDocs.filter((d) => d.kb_mode !== opt.value).length;
                          return (
                            <button
                              key={opt.value}
                              type="button"
                              className="tg-kb-batch-btn"
                              disabled={diffCount === 0 || batchUpdatingMode !== null}
                              onClick={() => void handleBatchChangeFilteredMode(opt.value)}
                            >
                              {batchUpdatingMode === opt.value
                                ? '切换中…'
                                : `全设为${opt.label}`}
                            </button>
                          );
                        })}
                      </div>
                    </div>
                  ) : null}

                  {notice && tab === 'knowledge' ? (
                    <p className="tg-drawer-inline-notice" role="status">
                      {notice}
                    </p>
                  ) : null}

                  {totalKbCount === 0 ? (
                    <div className="tg-drawer-empty">
                      <p>还没有导入背景知识文档</p>
                      <p>
                        点击上方「+ 快捷录入知识」，或前往{' '}
                        <Link to="/inbox" onClick={onClose}>
                          资料库
                        </Link>{' '}
                        批量导入 Markdown / PDF / Word / 表格。
                      </p>
                    </div>
                  ) : filteredKbDocs.length === 0 ? (
                    <div className="tg-drawer-empty">
                      <p>当前筛选条件下没有匹配的文档。</p>
                    </div>
                  ) : (
                    <ul className="tg-kb-doc-list">
                      {filteredKbDocs.map((doc) => {
                        const isHitNow = activeKbDocIds.has(doc.id);
                        return (
                          <li
                            key={doc.id}
                            className={`tg-kb-doc-item${isHitNow ? ' is-hit' : ''}`}
                          >
                            <div className="tg-kb-doc-head">
                              <div className="tg-kb-doc-title-row">
                                <strong>{doc.title}</strong>
                                {isHitNow ? (
                                  <span className="tg-kb-hit-badge">本轮命中</span>
                                ) : null}
                              </div>
                              <small>
                                {doc.chunk_count} 段 · {doc.chars.toLocaleString()} 字
                              </small>
                            </div>
                            <p className="tg-kb-doc-preview">{doc.preview}</p>
                            <div className="tg-kb-doc-foot">
                              <KbModeCapsuleSwitch
                                value={doc.kb_mode}
                                ariaLabel={`${doc.title} 的知识库模式`}
                                disabled={updatingDocId === doc.id}
                                reducedMotion={reducedMotion}
                                onChange={(mode) => void handleChangeDocMode(doc.id, mode)}
                              />
                              {onOpenSourceDoc ? (
                                <button
                                  type="button"
                                  className="tg-kb-read-doc-btn"
                                  onClick={() => {
                                    onClose();
                                    onOpenSourceDoc(doc.id);
                                  }}
                                >
                                  📖 原文
                                </button>
                              ) : null}
                            </div>
                          </li>
                        );
                      })}
                    </ul>
                  )}
                </div>
              ) : (
                <div className="tg-drawer-section tg-recall-sandbox">
                  <p className="tg-kb-mode-legend">
                    输入任意思考话题，零副作用实时验证 <strong>当轮背景注入块</strong> 与 <strong>📎 三源旁路长期记忆</strong> 的分流召回结果。
                  </p>
                  <div className="tg-recall-query-row">
                    <input
                      type="search"
                      className="tg-kb-search-input"
                      aria-label="预演记忆召回话题"
                      placeholder="输入思考话题或技术关键词（如 RadixAttention 前缀对齐）…"
                      value={previewQuery}
                      onChange={(event) => setPreviewQuery(event.target.value)}
                      onKeyDown={(event) => {
                        if (event.nativeEvent.isComposing) return;
                        if (event.key === 'Enter' && previewQuery.trim()) {
                          event.preventDefault();
                          void runRecallPreview();
                        }
                      }}
                    />
                    <button
                      type="button"
                      className="tg-drawer-primary tg-drawer-btn--sm"
                      disabled={previewLoading || !previewQuery.trim()}
                      onClick={() => void runRecallPreview()}
                    >
                      {previewLoading ? '检索中…' : '立即预演'}
                    </button>
                  </div>

                  {previewResult ? (
                    <div className="tg-recall-tracks">
                      <div className="tg-recall-track">
                        <div className="tg-recall-track-head">
                          <strong>✦ 当轮背景注入块（LIVE_TURN）</strong>
                          <small>{previewResult.context_chunks.length} 段命中</small>
                        </div>
                        {previewResult.context_chunks.length === 0 ? (
                          <p className="tg-recall-empty">
                            未命中「背景注入」模式的资料段落（仅旁路与已停用资料不会自动进入主提示词）。
                          </p>
                        ) : (
                          <ul className="tg-recall-list">
                            {previewResult.context_chunks.map((chunk, idx) => (
                              <li key={`${chunk.doc_id}-${idx}`} className="tg-recall-card is-context">
                                <div className="tg-recall-card-top">
                                  <span className="tg-recall-badge is-context">背景注入</span>
                                  <small>相关度 {chunk.score.toFixed(2)}</small>
                                </div>
                                <div className="tg-recall-card-title">
                                  {chunk.title}
                                  {chunk.heading && chunk.heading !== chunk.title ? ` · ${chunk.heading}` : ''}
                                </div>
                                <p className="tg-recall-card-snippet">{chunk.snippet}</p>
                                {onOpenSourceDoc ? (
                                  <div className="tg-recall-card-actions">
                                    <button
                                      type="button"
                                      className="tg-kb-read-doc-btn"
                                      onClick={() => {
                                        onClose();
                                        onOpenSourceDoc(chunk.doc_id, chunk.snippet);
                                      }}
                                    >
                                      📖 阅读原文段落
                                    </button>
                                  </div>
                                ) : null}
                              </li>
                            ))}
                          </ul>
                        )}
                      </div>

                      <div className="tg-recall-track">
                        <div className="tg-recall-track-head">
                          <strong>📎 旁路长期记忆候选（未引入不进主链）</strong>
                          <small>{previewResult.sidecar_items.length} 条命中</small>
                        </div>
                        {previewResult.sidecar_items.length === 0 ? (
                          <p className="tg-recall-empty">
                            未命中历史日记、已确认个人条目或旁路资料。
                          </p>
                        ) : (
                          <ul className="tg-recall-list">
                            {previewResult.sidecar_items.map((item) => {
                              const prov = inspectSidecarProvenance({
                                source_type: item.source_type,
                                source_id: item.source_id,
                                snippet: item.snippet,
                                full_excerpt: item.full_excerpt,
                                metadata: {
                                  diary_date: item.diary_date,
                                  kb_mode: item.kb_mode,
                                  heading: item.heading,
                                },
                              });
                              const srcLabel =
                                item.source_type === 'dataset_item'
                                  ? '个人条目'
                                  : item.source_type === 'diary_revision'
                                    ? '历史日记'
                                    : `收集资料${prov.kbModeLabel ? ` · ${prov.kbModeLabel}` : ''}`;
                              const alreadySpawned = spawnedRefIds.has(item.ref_id);
                              return (
                                <li key={item.ref_id} className="tg-recall-card">
                                  <div className="tg-recall-card-top">
                                    <span className="tg-recall-badge">{srcLabel}</span>
                                    <small>相关度 {item.score.toFixed(2)}</small>
                                  </div>
                                  <div className="tg-recall-card-title">
                                    {item.title}
                                    {item.heading && item.heading !== item.title ? ` · ${item.heading}` : ''}
                                  </div>
                                  <p className="tg-recall-card-snippet">{item.full_excerpt}</p>
                                  <div className="tg-recall-card-actions">
                                    {prov.action ? (
                                      prov.action.kind === 'reader' ? (
                                        onOpenSourceDoc ? (
                                          <button
                                            type="button"
                                            className="tg-kb-read-doc-btn"
                                            onClick={() => {
                                              const act = prov.action;
                                              if (act && act.kind === 'reader') {
                                                onClose();
                                                onOpenSourceDoc(act.docId, act.highlightQuote);
                                              }
                                            }}
                                          >
                                            {prov.action.label}
                                          </button>
                                        ) : null
                                      ) : (
                                        <Link
                                          to={prov.action.route}
                                          className="tg-kb-read-doc-btn"
                                          onClick={onClose}
                                        >
                                          {prov.action.label}
                                        </Link>
                                      )
                                    ) : null}
                                    {onSpawnRecalledCandidate ? (
                                      <button
                                        type="button"
                                        className={`tg-recall-spawn-btn${alreadySpawned ? ' is-done' : ''}`}
                                        disabled={alreadySpawned || spawningRefId === item.ref_id}
                                        onClick={() => void handleSpawnCandidate(item)}
                                      >
                                        {alreadySpawned
                                          ? '✓ 已引为候选卡'
                                          : spawningRefId === item.ref_id
                                            ? '引入中…'
                                            : '+ 引为候选卡'}
                                      </button>
                                    ) : null}
                                  </div>
                                </li>
                              );
                            })}
                          </ul>
                        )}
                      </div>
                    </div>
                  ) : (
                    <div className="tg-drawer-empty">
                      <p>点击「立即预演」检视当前话题将触发哪些背景段落与过往长期记忆。</p>
                    </div>
                  )}
                </div>
              )}
            </div>

            {tab === 'profile' ? (
              <footer className="tg-drawer-footer">
                <span className={`tg-drawer-status tg-drawer-status--${footerStatusTone}`} role="status">
                  {footerStatusText ? (
                    <>
                      <i aria-hidden="true" />
                      <span>{footerStatusText}</span>
                    </>
                  ) : null}
                </span>
                <div className="tg-drawer-footer-actions">
                  <button
                    type="button"
                    className="tg-drawer-btn tg-drawer-btn--ghost"
                    disabled={saving || !isDirty}
                    onClick={() => void handleSaveProfile(false)}
                  >
                    {saving ? '保存中…' : '仅保存'}
                  </button>
                  <button
                    type="button"
                    className="tg-drawer-primary"
                    disabled={saving || !hasDiaryText}
                    title={
                      hasDiaryText
                        ? isDirty
                          ? '保存画像并立即按新视角重新拆解本篇正文'
                          : '按当前画像立即重新拆解本篇正文'
                        : '写下正文后可立即重拆'
                    }
                    onClick={() => void handleSaveProfile(true)}
                  >
                    {isDirty || !profileMeta?.configured ? '保存并重拆本篇' : '按当前画像重拆'}
                  </button>
                </div>
              </footer>
            ) : null}
          </motion.aside>
        </motion.div>
      ) : null}
    </AnimatePresence>
  );

  if (typeof document === 'undefined') return drawerNode;
  return createPortal(drawerNode, document.body);
}
