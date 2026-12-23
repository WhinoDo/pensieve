import { useCallback, useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { AnimatePresence, motion } from 'motion/react';
import { useEscapeLayer } from '../../ui/escapeLayer';
import { SlidingCapsuleThumb, useSlidingCapsule } from '../../ui/motion';
import { playUiSound } from '../../ui/sound';
import {
  fetchKnowledgeDocuments,
  fetchPersonalProfile,
  quickAddKnowledge,
  savePersonalProfileApi,
  updateKnowledgeMode,
} from './api';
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
  reducedMotion?: boolean;
  onProfileSummaryChange?: (summary: { profileEnabled: boolean; contextKbCount: number }) => void;
  onApplyToCurrentDiary?: () => void;
}

type DrawerTab = 'profile' | 'knowledge';

const KB_MODE_OPTIONS: { value: KbMode; label: string; title: string }[] = [
  { value: 'context', label: '背景注入', title: '按段落检索命中后，自动注入当轮思考尾部辅助理解术语与业务关系' },
  { value: 'sidecar', label: '仅旁路', title: '仅作为卡片右上角 📎 旁路参考提示，不自动进入主拆解模型' },
  { value: 'off', label: '停用', title: '仅保留原文存档，不参与实时思考检索' },
];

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

export function PersonalProfileDrawer({
  open,
  onClose,
  hasDiaryText,
  activeKb,
  reducedMotion = false,
  onProfileSummaryChange,
  onApplyToCurrentDiary,
}: PersonalProfileDrawerProps) {
  const [tab, setTab] = useState<DrawerTab>('profile');
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  // 个人画像表单状态
  const [profileMeta, setProfileMeta] = useState<PersonalProfileRecord | null>(null);
  const [enabled, setEnabled] = useState(true);
  const [roleContext, setRoleContext] = useState('');
  const [glossary, setGlossary] = useState<GlossaryEntry[]>([]);
  const [splittingPrefs, setSplittingPrefs] = useState('');
  const [autoMergeMemories, setAutoMergeMemories] = useState(true);

  // 知识库状态
  const [kbDocs, setKbDocs] = useState<KnowledgeDocumentItem[]>([]);
  const [kbCounts, setKbCounts] = useState<Record<KbMode, number>>({ context: 0, sidecar: 0, off: 0 });
  const [updatingDocId, setUpdatingDocId] = useState<string | null>(null);
  const [showQuickAdd, setShowQuickAdd] = useState(false);
  const [quickTitle, setQuickTitle] = useState('');
  const [quickContent, setQuickContent] = useState('');
  const [quickMode, setQuickMode] = useState<KbMode>('context');
  const [addingQuick, setAddingQuick] = useState(false);

  const loadAll = useCallback(async (signal?: AbortSignal) => {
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
  }, [onProfileSummaryChange]);

  useEffect(() => {
    if (!open) return;
    setNotice(null);
    const controller = new AbortController();
    void loadAll(controller.signal);
    return () => controller.abort();
  }, [open, loadAll]);

  useEscapeLayer(open, onClose);

  const handleAddTerm = () => {
    setGlossary((prev) => [...prev, { term: '', definition: '' }]);
  };

  const handleChangeTerm = (index: number, field: 'term' | 'definition', value: string) => {
    setGlossary((prev) =>
      prev.map((item, idx) => (idx === index ? { ...item, [field]: value } : item)),
    );
  };

  const handleRemoveTerm = (index: number) => {
    setGlossary((prev) => prev.filter((_, idx) => idx !== index));
  };

  const handleSaveProfile = async (applyNow: boolean) => {
    setSaving(true);
    setError(null);
    setNotice(null);
    try {
      const cleanedGlossary = glossary
        .map((item) => ({ term: item.term.trim(), definition: item.definition.trim() }))
        .filter((item) => item.term.length > 0);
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
        setNotice('已保存画像，正在按新视角重新拆解当前日记…');
      } else {
        setNotice('个人画像已保存；新会话自动生效（不破坏当前缓存）。');
      }
    } catch (cause: unknown) {
      setError(cause instanceof Error ? cause.message : '保存个人画像失败');
    } finally {
      setSaving(false);
    }
  };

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
      await loadAll();
      setNotice(
        res.added > 0
          ? `已录入知识卡片「${res.document?.title ?? ''}」，下一轮思考自动生效。`
          : '该内容已存在于资料库，已同步更新其知识库模式。',
      );
    } catch (cause: unknown) {
      setError(cause instanceof Error ? cause.message : '新增知识卡片失败');
    } finally {
      setAddingQuick(false);
    }
  };

  return (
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
            initial={reducedMotion ? { opacity: 0 } : { opacity: 0, x: 28 }}
            animate={{ opacity: 1, x: 0 }}
            exit={reducedMotion ? { opacity: 0 } : { opacity: 0, x: 28 }}
            transition={
              reducedMotion
                ? { duration: 0.1 }
                : { type: 'spring', stiffness: 420, damping: 36 }
            }
            onClick={(event) => event.stopPropagation()}
          >
            <header className="tg-drawer-header">
              <div>
                <h3>个人画像 · 知识库</h3>
                <p>让实时拆解听懂你的专业语境、常用术语与拆分角度</p>
              </div>
              <button
                type="button"
                className="tg-icon-btn"
                aria-label="关闭画像与知识库抽屉"
                onClick={onClose}
              >
                ×
              </button>
            </header>

            <div className="tg-drawer-tabs" role="tablist" aria-label="画像与知识库切换">
              <button
                type="button"
                role="tab"
                aria-selected={tab === 'profile'}
                className={tab === 'profile' ? 'is-active' : ''}
                onClick={() => setTab('profile')}
              >
                个人画像
                {profileMeta?.enabled && profileMeta?.compiled_preview ? (
                  <span className="tg-drawer-dot" aria-hidden="true" />
                ) : null}
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={tab === 'knowledge'}
                className={tab === 'knowledge' ? 'is-active' : ''}
                onClick={() => setTab('knowledge')}
              >
                知识库（{kbCounts.context}）
              </button>
            </div>

            {activeKb.length > 0 ? (
              <div className="tg-drawer-active-kb" role="status">
                <strong>本轮已对齐背景知识：</strong>
                <ul>
                  {activeKb.map((item) => (
                    <li key={`${item.doc_id}-${item.heading}`}>
                      <span>{item.title}</span>
                      {item.heading && item.heading !== item.title ? (
                        <small> · {item.heading}</small>
                      ) : null}
                    </li>
                  ))}
                </ul>
              </div>
            ) : null}

            {error ? (
              <p className="tg-drawer-error" role="alert">{error}</p>
            ) : null}
            {notice ? (
              <p className="tg-drawer-notice" role="status">{notice}</p>
            ) : null}

            <div className="tg-drawer-body">
              {loading && !profileMeta ? (
                <p className="tg-drawer-muted">正在加载配置…</p>
              ) : tab === 'profile' ? (
                <div className="tg-drawer-section">
                  <label className="tg-drawer-toggle">
                    <input
                      type="checkbox"
                      checked={enabled}
                      onChange={(event) => setEnabled(event.target.checked)}
                    />
                    <span>
                      <strong>启用会话固定个人画像</strong>
                      <small>锁定在提示词首部，整篇写作命中前缀缓存零额外延迟</small>
                    </span>
                  </label>

                  <label className="tg-drawer-field">
                    <span>角色与工作主线</span>
                    <textarea
                      rows={3}
                      maxLength={600}
                      value={roleContext}
                      onChange={(event) => setRoleContext(event.target.value)}
                      placeholder="例如：负责软件研发全链路（基本设计书 → 概要设计书 → 落地交付），日常重点探索借助 AI 工具提效。"
                    />
                  </label>

                  <div className="tg-drawer-field">
                    <div className="tg-drawer-field-head">
                      <span>常用术语 / 缩写词表</span>
                      <button
                        type="button"
                        className="tg-icon-btn"
                        onClick={handleAddTerm}
                      >
                        + 添加术语
                      </button>
                    </div>
                    {glossary.length === 0 ? (
                      <p className="tg-drawer-muted">
                        填入容易被模型误读的内部术语（如「基本设计书」「概要设计书」），拆解角度会更准。
                      </p>
                    ) : (
                      <div className="tg-glossary-list">
                        {glossary.map((item, idx) => (
                          <div key={idx} className="tg-glossary-row">
                            <input
                              type="text"
                              maxLength={60}
                              placeholder="术语（如 基本设计书）"
                              aria-label={`术语 ${idx + 1}`}
                              value={item.term}
                              onChange={(event) =>
                                handleChangeTerm(idx, 'term', event.target.value)
                              }
                            />
                            <input
                              type="text"
                              maxLength={200}
                              placeholder="含义或上下文（如 外部规格与业务需求顶层设计）"
                              aria-label={`术语含义 ${idx + 1}`}
                              value={item.definition}
                              onChange={(event) =>
                                handleChangeTerm(idx, 'definition', event.target.value)
                              }
                            />
                            <button
                              type="button"
                              className="tg-icon-btn"
                              aria-label={`删除术语 ${item.term || idx + 1}`}
                              onClick={() => handleRemoveTerm(idx)}
                            >
                              ×
                            </button>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>

                  <label className="tg-drawer-field">
                    <span>拆解角度与粒度偏好</span>
                    <textarea
                      rows={3}
                      maxLength={600}
                      value={splittingPrefs}
                      onChange={(event) => setSplittingPrefs(event.target.value)}
                      placeholder="例如：会议记录优先按「核心议题 → 关键转换环节 / 探索方向 → 待明确盲点」拆解，同类要点合在一张卡内，不强行拆出优缺点。"
                    />
                  </label>

                  <label className="tg-drawer-toggle">
                    <input
                      type="checkbox"
                      checked={autoMergeMemories}
                      onChange={(event) => setAutoMergeMemories(event.target.checked)}
                    />
                    <span>
                      <strong>自动融合已确认的个人事实与偏好</strong>
                      <small>
                        当前可融合 {profileMeta?.confirmed_memories.length ?? 0} 条经核对确认的长期记忆
                      </small>
                    </span>
                  </label>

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

                  {profileMeta?.compiled_preview ? (
                    <details className="tg-drawer-details">
                      <summary>查看当前编译前缀预览（{profileMeta.compiled_preview.length} 字）</summary>
                      <pre>{profileMeta.compiled_preview}</pre>
                    </details>
                  ) : null}
                </div>
              ) : (
                <div className="tg-drawer-section">
                  <div className="tg-kb-summary-bar">
                    <span>
                      背景注入 <strong>{kbCounts.context}</strong> · 仅旁路 <strong>{kbCounts.sidecar}</strong> · 停用 <strong>{kbCounts.off}</strong>
                    </span>
                    <Link to="/inbox" className="tg-drawer-link" onClick={onClose}>
                      批量导入文件 →
                    </Link>
                  </div>

                  <div className="tg-kb-quick-bar">
                    <button
                      type="button"
                      className="tg-icon-btn"
                      onClick={() => setShowQuickAdd((v) => !v)}
                    >
                      {showQuickAdd ? '收起快捷录入' : '+ 快捷录入背景知识'}
                    </button>
                  </div>

                  {showQuickAdd ? (
                    <div className="tg-kb-quick-form">
                      <input
                        type="text"
                        maxLength={300}
                        placeholder="标题（例如：研发设计书流转规范）"
                        value={quickTitle}
                        onChange={(event) => setQuickTitle(event.target.value)}
                      />
                      <textarea
                        rows={4}
                        placeholder="粘贴项目文档、工作流约定、领域知识或常用名词说明。系统会按段落切块，命中时自动辅助思考拆解。"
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
                          className="tg-drawer-primary"
                          disabled={addingQuick || !quickTitle.trim() || !quickContent.trim()}
                          onClick={() => void handleQuickAdd()}
                        >
                          {addingQuick ? '保存中…' : '存入知识库'}
                        </button>
                      </div>
                    </div>
                  ) : null}

                  {kbDocs.length === 0 ? (
                    <div className="tg-drawer-empty">
                      <p>还没有导入背景知识文档。</p>
                      <p>
                        点击上方「快捷录入背景知识」，或前往 <Link to="/inbox" onClick={onClose}>资料收件箱</Link> 导入 Markdown / PDF / Word / 表格。
                      </p>
                    </div>
                  ) : (
                    <ul className="tg-kb-doc-list">
                      {kbDocs.map((doc) => (
                        <li key={doc.id} className="tg-kb-doc-item">
                          <div className="tg-kb-doc-head">
                            <strong>{doc.title}</strong>
                            <small>{doc.chunk_count} 段 · {doc.chars.toLocaleString()} 字</small>
                          </div>
                          <p className="tg-kb-doc-preview">{doc.preview}</p>
                          <KbModeCapsuleSwitch
                            value={doc.kb_mode}
                            ariaLabel={`${doc.title} 的知识库模式`}
                            disabled={updatingDocId === doc.id}
                            reducedMotion={reducedMotion}
                            onChange={(mode) => void handleChangeDocMode(doc.id, mode)}
                          />
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              )}
            </div>

            {tab === 'profile' ? (
              <footer className="tg-drawer-footer">
                <button
                  type="button"
                  className="tg-icon-btn"
                  disabled={saving}
                  onClick={() => void handleSaveProfile(false)}
                >
                  {saving ? '保存中…' : '仅保存画像'}
                </button>
                <button
                  type="button"
                  className="tg-drawer-primary"
                  disabled={saving || !hasDiaryText}
                  title={hasDiaryText ? '保存画像并立即按新视角重新拆解本篇正文' : '写下正文后可立即重拆'}
                  onClick={() => void handleSaveProfile(true)}
                >
                  保存并重拆本篇
                </button>
              </footer>
            ) : null}
          </motion.aside>
        </motion.div>
      ) : null}
    </AnimatePresence>
  );
}
