import { useEffect, useMemo, useRef, useState } from 'react';
import { SlidingCapsuleThumb, useSlidingCapsule } from '../../ui/motion';
import { playUiSound } from '../../ui/sound';
import { patchRoutingCase } from './api';
import {
  previewIbisSoftProbabilities,
  type WeighableIssueContext,
} from './routingSampling';
import {
  PREFERENCE_TIER_OPTIONS,
  type PreferenceTier,
  type RoutingCaseItem,
} from './types';
import type { WeighedIssueSelection } from './useThinkingSession';

export interface IbisWeighingStripProps {
  context: WeighableIssueContext;
  savedSelection?: WeighedIssueSelection;
  onCapture: (params: {
    issueNodeId: string;
    selectedOptionId: string;
    confidenceTier: PreferenceTier;
    primaryProb?: number | null;
    rationaleNote?: string | null;
  }) => Promise<RoutingCaseItem | null>;
  onAuthorize?: (issueNodeId: string) => Promise<RoutingCaseItem | null>;
  reducedMotion?: boolean;
  compact?: boolean;
  onClose?: () => void;
}

/**
 * IBIS 多方案两段式「先独立拍板 → 后 0.6B 镜像反思与显式训练授权」条（Phase R3）：
 * - 盲选期绝不提前剧透 0.6B 预判分布，杜绝锚定效应带偏本人独立思考；
 * - 本人拍板锁定后，原地展示本地 :30001 (0.6B) 的个人镜像预判对照（一致 vs 思维突破），并支持一句话理由回写与显式点击训练授权。
 */
export function IbisWeighingStrip({
  context,
  savedSelection,
  onCapture,
  onAuthorize,
  reducedMotion = false,
  compact = false,
  onClose,
}: IbisWeighingStripProps) {
  const [selectedOptionId, setSelectedOptionId] = useState<string>(
    () => savedSelection?.selectedOptionId ?? context.defaultSelectedOptionId,
  );
  const [tier, setTier] = useState<PreferenceTier>(
    () => savedSelection?.confidenceTier ?? 'clear',
  );
  const [rationaleOpen, setRationaleOpen] = useState<boolean>(
    () => Boolean(savedSelection?.rationaleNote),
  );
  const [rationale, setRationale] = useState<string>(
    () => savedSelection?.rationaleNote ?? '',
  );
  const [rationaleComposing, setRationaleComposing] = useState(false);
  const tierCapsule = useSlidingCapsule(tier);
  const [saving, setSaving] = useState(false);
  const [authorizing, setAuthorizing] = useState(false);
  const [localAuthorized, setLocalAuthorized] = useState(false);
  const [savedFeedback, setSavedFeedback] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const userTouchedRef = useRef(false);

  useEffect(() => {
    userTouchedRef.current = false;
    const validIds = new Set(context.options.map((o) => o.optionId));
    if (savedSelection && validIds.has(savedSelection.selectedOptionId)) {
      setSelectedOptionId(savedSelection.selectedOptionId);
      setTier(savedSelection.confidenceTier);
      setRationale(savedSelection.rationaleNote ?? '');
      setRationaleOpen(Boolean(savedSelection.rationaleNote));
    } else {
      setSelectedOptionId(context.defaultSelectedOptionId);
      setTier('clear');
      setRationale('');
      setRationaleOpen(false);
    }
    setLocalAuthorized(false);
    setSavedFeedback(null);
    setError(null);
    // 仅切换议题节点时重置反馈提示，避免点击「暂存待审」后父状态更新把成功反馈清掉
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [context.issueNode.id]);

  // 刷新后若后端 routing-cases 水合晚于拍板条挂载，且用户尚未本地改选，则同步回显已落盘倾向
  useEffect(() => {
    if (!savedSelection || userTouchedRef.current || saving) return;
    const validIds = new Set(context.options.map((o) => o.optionId));
    if (!validIds.has(savedSelection.selectedOptionId)) return;
    setSelectedOptionId(savedSelection.selectedOptionId);
    setTier(savedSelection.confidenceTier);
    if (savedSelection.rationaleNote) {
      setRationale(savedSelection.rationaleNote);
      setRationaleOpen(true);
    }
  }, [
    savedSelection?.caseId,
    savedSelection?.caseVersion,
    savedSelection?.selectedOptionId,
    savedSelection?.confidenceTier,
    savedSelection?.rationaleNote,
    context.options,
    saving,
  ]);

  useEffect(() => {
    const validIds = new Set(context.options.map((o) => o.optionId));
    if (!validIds.has(selectedOptionId)) {
      setSelectedOptionId(context.defaultSelectedOptionId);
    }
  }, [context.options, context.defaultSelectedOptionId, selectedOptionId]);

  const previewProbs = useMemo(
    () =>
      previewIbisSoftProbabilities(
        context.options,
        selectedOptionId,
        tier,
      ),
    [context.options, selectedOptionId, tier],
  );

  const optionLabelById = useMemo(() => {
    const map = new Map<string, string>();
    for (const opt of context.options) {
      map.set(opt.optionId, opt.text);
      map.set(opt.nodeId, opt.text);
    }
    return map;
  }, [context.options]);

  // 仅当当前选择与已拍板保存记录一致时展示 0.6B 镜像对照；用户改选但尚未确认前隐藏旧镜像，严守“先盲选、后对表”
  const isDirtySinceSave =
    Boolean(savedSelection) &&
    (savedSelection?.selectedOptionId !== selectedOptionId ||
      savedSelection?.confidenceTier !== tier);
  const showCommittedMirror = Boolean(savedSelection && !isDirtySinceSave);
  const mirror = showCommittedMirror ? (savedSelection?.mirrorPrediction ?? null) : null;
  const isTrainingAuthorized = Boolean(savedSelection?.trainingAuthorized || localAuthorized);

  const handleSave = async () => {
    if (saving) return;
    userTouchedRef.current = true;
    setSaving(true);
    setError(null);
    setSavedFeedback(null);
    setLocalAuthorized(false);
    try {
      const saved = await onCapture({
        issueNodeId: context.issueNode.id,
        selectedOptionId,
        confidenceTier: tier,
        rationaleNote: rationale.trim() || null,
      });
      if (saved) {
        setSavedFeedback('已暂存待审');
      } else {
        setError('当前处于离线模式或节点未就绪，暂未保存');
      }
    } catch (cause: unknown) {
      setError(cause instanceof Error && cause.message ? cause.message : '暂存方案倾向失败');
    } finally {
      setSaving(false);
    }
  };

  const handleAuthorize = async () => {
    if (authorizing || isTrainingAuthorized || !savedSelection) return;
    setAuthorizing(true);
    setError(null);
    try {
      if (onAuthorize) {
        const updated = await onAuthorize(context.issueNode.id);
        if (updated?.training_authorized) {
          setLocalAuthorized(true);
        }
      } else if (savedSelection.caseId && typeof savedSelection.caseVersion === 'number') {
        const updated = await patchRoutingCase(savedSelection.caseId, {
          expected_case_version: savedSelection.caseVersion,
          action: 'approve',
          training_authorized: true,
        });
        if (updated.training_authorized) {
          setLocalAuthorized(true);
        }
      }
    } catch (cause: unknown) {
      setError(cause instanceof Error && cause.message ? cause.message : '授权训练失败');
    } finally {
      setAuthorizing(false);
    }
  };

  return (
    <section
      className={`tg-weigh-strip${compact ? ' tg-weigh-strip--compact' : ''}`}
      aria-label="IBIS 多方案拍板倾向"
      data-issue-node-id={context.issueNode.id}
    >
      <div className="tg-weigh-head">
        <div className="tg-weigh-title-group">
          <span className="tg-weigh-badge">⚖️ 拍板倾向</span>
          <strong className="tg-weigh-issue-label" title={context.issueNode.label}>
            {context.issueNode.label}
          </strong>
        </div>
        {onClose ? (
          <button
            type="button"
            className="tg-weigh-close"
            aria-label="收起拍板倾向条"
            onClick={onClose}
          >
            ×
          </button>
        ) : null}
      </div>

      <div className="tg-weigh-options" role="radiogroup" aria-label="选择认可方案">
        {context.options.map((opt) => {
          const active = opt.optionId === selectedOptionId;
          const pct = Math.round((previewProbs[opt.optionId] ?? 0) * 100);
          return (
            <button
              key={opt.optionId}
              type="button"
              role="radio"
              aria-checked={active}
              className={`tg-weigh-option${active ? ' is-selected' : ''}`}
              onClick={() => {
                userTouchedRef.current = true;
                setSelectedOptionId(opt.optionId);
                setSavedFeedback(null);
              }}
            >
              <span className="tg-weigh-option-main">
                <span className="tg-weigh-option-text">{opt.text}</span>
                <span className="tg-weigh-option-meta">
                  {opt.proCount > 0 ? `+${opt.proCount}` : ''}
                  {opt.conCount > 0 ? ` -${opt.conCount}` : ''}
                  <strong className="tg-weigh-option-pct">{pct}%</strong>
                </span>
              </span>
              <span className="tg-weigh-bar-track" aria-hidden="true">
                <span
                  className="tg-weigh-bar-fill"
                  style={{ width: `${Math.max(4, pct)}%` }}
                />
              </span>
            </button>
          );
        })}
      </div>

      <div className="tg-weigh-rationale-wrap">
        {rationaleOpen ? (
          <input
            type="text"
            className="tg-weigh-rationale-input"
            aria-label="本次拍板取舍理由"
            maxLength={140}
            value={rationale}
            placeholder="一句话记下为什么选它、放弃了什么（同步写入所选方案备注）…"
            onChange={(e) => {
              userTouchedRef.current = true;
              setRationale(e.target.value);
            }}
            onCompositionStart={() => setRationaleComposing(true)}
            onCompositionEnd={() => setRationaleComposing(false)}
            onKeyDown={(e) => {
              if (e.nativeEvent.isComposing || rationaleComposing) return;
              if (e.key === 'Enter') {
                e.preventDefault();
                void handleSave();
              }
            }}
          />
        ) : (
          <button
            type="button"
            className="tg-weigh-rationale-toggle"
            onClick={() => setRationaleOpen(true)}
          >
            + 记一句取舍理由（留作反思）
          </button>
        )}
      </div>

      <div className="tg-weigh-tier-row">
        <div
          ref={tierCapsule.trackRef}
          className="tg-weigh-tiers"
          role="group"
          aria-label="把握度档位"
          data-slider-ready={tierCapsule.ready ? 'true' : 'false'}
        >
          <SlidingCapsuleThumb
            geometry={tierCapsule.geometry}
            animate={tierCapsule.animate}
            reducedMotion={reducedMotion}
            className="tg-weigh-tier-pill-bg"
          />
          {PREFERENCE_TIER_OPTIONS.map((item) => {
            const active = tier === item.tier;
            return (
              <button
                key={item.tier}
                ref={(el) => tierCapsule.setItemRef(item.tier, el)}
                type="button"
                className={`tg-weigh-tier-pill${active ? ' is-active' : ''}`}
                aria-pressed={active}
                title={`${item.label}（主选 ${item.shortProb}）：${item.hint}`}
                onClick={() => {
                  userTouchedRef.current = true;
                  if (!active) playUiSound('pill');
                  setTier(item.tier);
                  setSavedFeedback(null);
                }}
              >
                <span className="tg-weigh-tier-pill-text">{item.label}</span>
              </button>
            );
          })}
        </div>

        <button
          type="button"
          className="tg-weigh-save-btn"
          disabled={saving}
          onClick={() => void handleSave()}
        >
          {saving ? '暂存中…' : savedSelection && !isDirtySinceSave ? '更新倾向' : '暂存待审'}
        </button>
      </div>

      {showCommittedMirror || savedFeedback ? (
        <div
          className={`tg-weigh-mirror${mirror?.available ? (mirror.aligned ? ' is-aligned' : ' is-diverged') : ''}`}
          data-testid="tg-weigh-mirror"
          role="status"
        >
          <div className="tg-weigh-mirror-copy">
            <span className="tg-weigh-mirror-status">
              ✓ {savedFeedback ?? '已暂存待审'}
            </span>
            {mirror?.available && mirror.predicted_option_id ? (
              <p className="tg-weigh-mirror-detail">
                {mirror.aligned ? (
                  <>
                    🪞 <strong>0.6B 个人镜像</strong>：同样预判「
                    {optionLabelById.get(mirror.predicted_option_id) ?? mirror.predicted_option_id}
                    」（{Math.round((mirror.predicted_prob ?? 0) * 100)}%），与你既有判断习惯一致
                  </>
                ) : (
                  <>
                    ⚡ <strong>思维突破</strong>：0.6B 按过往习惯预判「
                    {optionLabelById.get(mirror.predicted_option_id) ?? mirror.predicted_option_id}
                    」（{Math.round((mirror.predicted_prob ?? 0) * 100)}%），本次你选了「
                    {optionLabelById.get(selectedOptionId) ?? selectedOptionId}」
                  </>
                )}
              </p>
            ) : (
              <p className="tg-weigh-mirror-detail tg-weigh-mirror-detail--muted">
                连接本地 0.6B 决策网关后，拍板后可在此对照个人预判镜像
              </p>
            )}
          </div>

          {savedSelection?.caseId ? (
            isTrainingAuthorized ? (
              <span
                className="tg-weigh-authorized-pill"
                data-testid="tg-weigh-authorized-pill"
              >
                ✓ 已授权训练 0.6B
              </span>
            ) : (
              <button
                type="button"
                className="tg-weigh-authorize-btn"
                data-testid="tg-weigh-authorize-btn"
                disabled={authorizing}
                title="批准本条判断并单独开启训练授权，纳入下次 0.6B 个人小模型微调"
                onClick={() => void handleAuthorize()}
              >
                {authorizing ? '授权中…' : '批准并授权训练 0.6B'}
              </button>
            )
          ) : null}
        </div>
      ) : null}
      {error ? (
        <p className="tg-weigh-feedback tg-weigh-feedback--err" role="alert">
          {error}
        </p>
      ) : null}
    </section>
  );
}
