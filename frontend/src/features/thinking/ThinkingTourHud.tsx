import { AnimatePresence, motion } from 'motion/react';
import { useEscapeLayer } from '../../ui/escapeLayer';
import type { TourMetaPayload, TourStepState } from './types';
import type { TourStatus } from './useThinkingTour';

export interface ThinkingTourHudProps {
  status: TourStatus;
  steps: TourStepState[];
  activeStepIndex: number;
  streamDone: boolean;
  meta: TourMetaPayload | null;
  errorMessage: string | null;
  pausedByUserPan: boolean;
  tokPerSec: number | null;
  fallbackUsed: boolean;
  hasTimeline?: boolean;
  reducedMotion?: boolean;
  active?: boolean;
  escapeActive?: boolean;
  onPrev: () => void;
  onNext: () => void;
  onTogglePlayPause: () => void;
  onJumpToStep: (idx: number) => void;
  onAskPrimaryNode?: (nodeId: string) => void;
  onRetry: () => void;
  onClose: () => void;
}

export function ThinkingTourHud({
  status,
  steps,
  activeStepIndex,
  streamDone,
  meta,
  errorMessage,
  pausedByUserPan,
  tokPerSec,
  fallbackUsed,
  hasTimeline = false,
  reducedMotion = false,
  active = true,
  escapeActive,
  onPrev,
  onNext,
  onTogglePlayPause,
  onJumpToStep,
  onAskPrimaryNode,
  onRetry,
  onClose,
}: ThinkingTourHudProps) {
  const open = status !== 'idle';
  useEscapeLayer(escapeActive ?? (open && active), onClose);

  const activeStep = steps[activeStepIndex] ?? null;
  const isStreamingActiveStep =
    !streamDone && activeStep !== null && activeStepIndex === steps.length - 1;
  const totalExpected = Math.max(steps.length, streamDone ? steps.length : (meta?.planned_steps ?? 0));
  const statusLabel =
    status === 'loading'
      ? '正在分析整棵树…'
      : status === 'playing'
        ? '自动推进中'
        : status === 'paused'
          ? pausedByUserPan
            ? '已随拖动暂停'
            : '已暂停'
          : status === 'completed'
            ? '导读完成'
            : status === 'error'
              ? '导读暂不可用'
              : '';

  const canAskCurrent = Boolean(
    onAskPrimaryNode && activeStep && activeStep.kind === 'milestone' && activeStep.primaryNodeId,
  );

  return (
    <AnimatePresence>
      {open ? (
        <motion.aside
          key="tg-tour-hud"
          hidden={!active}
          className={`tg-tour-hud${hasTimeline ? ' has-timeline' : ''}`}
          role="region"
          aria-label="AI 全局导读讲解"
          data-tour-status={status}
          initial={reducedMotion ? { opacity: 0 } : { opacity: 0, y: -10, scale: 0.98 }}
          animate={{ opacity: 1, y: 0, scale: 1 }}
          exit={reducedMotion ? { opacity: 0 } : { opacity: 0, y: -8, scale: 0.98 }}
          transition={
            reducedMotion
              ? { duration: 0.12 }
              : { type: 'spring', stiffness: 380, damping: 32 }
          }
        >
          <div className="tg-tour-hud-head">
            <div className="tg-tour-hud-title-group">
              <span
                className={`tg-tour-dot tg-tour-dot--${status}`}
                aria-hidden="true"
              />
              <strong className="tg-tour-badge">AI 导读</strong>
              <span className="tg-tour-status-text">{statusLabel}</span>
            </div>

            <div className="tg-tour-head-right">
              {fallbackUsed ? (
                <span className="tg-tour-chip" title="模型不可达或离线时自动启用确定性拓扑导读">
                  拓扑导览
                </span>
              ) : tokPerSec !== null && tokPerSec > 0 ? (
                <span className="tg-tour-metric">{Math.round(tokPerSec)} tok/s</span>
              ) : null}
              {steps.length > 0 ? (
                <span className="tg-tour-step-counter" aria-live="polite">
                  {activeStepIndex + 1}/{Math.max(steps.length, totalExpected)}
                </span>
              ) : null}
              <button
                type="button"
                className="tg-tour-close-btn"
                aria-label="结束 AI 导读"
                title="结束导读（Esc）"
                onClick={onClose}
              >
                ×
              </button>
            </div>
          </div>

          <div className="tg-tour-hud-body" aria-live="polite">
            {status === 'loading' && !activeStep ? (
              <p className="tg-tour-loading">
                正在俯瞰整幅思考图谱结构，提炼核心主线与关键分叉…
              </p>
            ) : status === 'error' ? (
              <div className="tg-tour-error-box">
                <p>{errorMessage ?? 'AI 导读未能启动，请检查模型服务或重试。'}</p>
                <button
                  type="button"
                  className="tg-tour-btn tg-tour-btn--primary"
                  onClick={onRetry}
                >
                  重新生成导读
                </button>
              </div>
            ) : activeStep ? (
              <>
                <div className="tg-tour-stop-title-row">
                  <span className={`tg-tour-kind-pill is-${activeStep.kind}`}>
                    {activeStep.kind === 'overview' ? '全局俯瞰' : '重点推进'}
                  </span>
                  <h3 className="tg-tour-stop-title">{activeStep.title}</h3>
                </div>
                <p className="tg-tour-narration">
                  {activeStep.narration || '正在组织这一站的讲解…'}
                  {isStreamingActiveStep ? (
                    <span className="tg-stream-caret" aria-hidden="true" />
                  ) : null}
                </p>
              </>
            ) : null}
          </div>

          {steps.length > 0 ? (
            <div className="tg-tour-hud-footer">
              <div className="tg-tour-dots" role="tablist" aria-label="导读站点进度">
                {steps.map((step, idx) => {
                  const isActive = idx === activeStepIndex;
                  return (
                    <button
                      key={step.stepIndex}
                      type="button"
                      role="tab"
                      aria-selected={isActive}
                      aria-label={`跳转到第 ${idx + 1} 站：${step.title}`}
                      title={`${idx + 1}. ${step.title}`}
                      className={`tg-tour-step-dot${isActive ? ' is-active' : ''}${step.kind === 'overview' ? ' is-overview' : ''}`}
                      onClick={() => onJumpToStep(idx)}
                    />
                  );
                })}
              </div>

              <div className="tg-tour-controls">
                <button
                  type="button"
                  className="tg-tour-btn"
                  disabled={activeStepIndex <= 0}
                  aria-label="上一站"
                  onClick={onPrev}
                >
                  ‹ 上一步
                </button>
                <button
                  type="button"
                  className="tg-tour-btn tg-tour-btn--primary"
                  aria-label={
                    status === 'playing'
                      ? '暂停自动推进'
                      : status === 'completed'
                        ? '重新播放导读'
                        : '继续自动推进'
                  }
                  onClick={onTogglePlayPause}
                >
                  {status === 'playing' ? '暂停' : status === 'completed' ? '重播' : '继续'}
                </button>
                <button
                  type="button"
                  className="tg-tour-btn"
                  disabled={activeStepIndex + 1 >= steps.length && !streamDone}
                  aria-label="下一站"
                  onClick={onNext}
                >
                  {activeStepIndex + 1 >= steps.length && streamDone ? '完成' : '下一步 ›'}
                </button>
                {canAskCurrent ? (
                  <button
                    type="button"
                    className="tg-tour-btn tg-tour-btn--ask"
                    title="基于当前重点卡片向 AI 提问并总结全文（纯对话不改卡）"
                    aria-label="对当前重点卡片提问"
                    onClick={() => {
                      if (activeStep) onAskPrimaryNode?.(activeStep.primaryNodeId);
                    }}
                  >
                    💬 提问
                  </button>
                ) : null}
              </div>
            </div>
          ) : null}
        </motion.aside>
      ) : null}
    </AnimatePresence>
  );
}
