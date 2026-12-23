import { useEffect, useMemo, useState } from 'react';
import { SlidingCapsuleThumb, useSlidingCapsule } from '../../ui/motion';
import { playUiSound } from '../../ui/sound';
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
  }) => Promise<RoutingCaseItem | null>;
  reducedMotion?: boolean;
  compact?: boolean;
  onClose?: () => void;
}

/**
 * IBIS 多方案 4 档软倾向拍板条（Spec §4.1 & §7.2）：
 * - 仅在已确认个人 issue 下存在 >= 2 个已确认个人 option 时渲染（外部 source / candidate 严格隔离）；
 * - 4 档胶囊滑块（难分高下 / 略微倾向 / 明确倾向 / 果断拍板）使用 Motion layoutId 并尊重 reducedMotion；
 * - 一键暂存进本篇待审池，不弹窗遮挡画布，绝不静默授权训练。
 */
export function IbisWeighingStrip({
  context,
  savedSelection,
  onCapture,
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
  const tierCapsule = useSlidingCapsule(tier);
  const [saving, setSaving] = useState(false);
  const [savedFeedback, setSavedFeedback] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const validIds = new Set(context.options.map((o) => o.optionId));
    if (savedSelection && validIds.has(savedSelection.selectedOptionId)) {
      setSelectedOptionId(savedSelection.selectedOptionId);
      setTier(savedSelection.confidenceTier);
    } else {
      setSelectedOptionId(context.defaultSelectedOptionId);
      setTier('clear');
    }
    setSavedFeedback(null);
    setError(null);
    // 仅切换议题节点时重置反馈提示，避免点击「暂存待审」后父状态更新把成功反馈清掉
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [context.issueNode.id]);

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

  const handleSave = async () => {
    if (saving) return;
    setSaving(true);
    setError(null);
    setSavedFeedback(null);
    try {
      const saved = await onCapture({
        issueNodeId: context.issueNode.id,
        selectedOptionId,
        confidenceTier: tier,
      });
      if (saved) {
        setSavedFeedback('已暂存待审 · 可在右下角校准抽屉确认与授权');
      } else {
        setError('当前处于离线模式或节点未就绪，暂未保存');
      }
    } catch (cause: unknown) {
      setError(cause instanceof Error && cause.message ? cause.message : '暂存方案倾向失败');
    } finally {
      setSaving(false);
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
          {saving ? '暂存中…' : savedSelection ? '更新倾向' : '暂存待审'}
        </button>
      </div>

      {savedFeedback ? (
        <p className="tg-weigh-feedback tg-weigh-feedback--ok" role="status">
          ✓ {savedFeedback}
        </p>
      ) : null}
      {error ? (
        <p className="tg-weigh-feedback tg-weigh-feedback--err" role="alert">
          {error}
        </p>
      ) : null}
    </section>
  );
}
