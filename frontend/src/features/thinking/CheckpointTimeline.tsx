import { AnimatePresence, animate, motion, useMotionValue } from 'motion/react';
import { isImeKeyEvent } from '../../ui/ime';
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
} from 'react';
import {
  TIMELINE_DOT_SIZE_PX,
  TIMELINE_STEP_PITCH_PX,
  buildArchivedBranchesModel,
  computeTimelineScrollLeft,
  createTimelineClickSuppressor,
  formatCheckpointTime,
  resolveActiveChain,
  type CheckpointStepDelta,
  type TimelineClickSuppressor,
} from './checkpointBranches';
import { CheckpointBranchGraph } from './CheckpointBranchGraph';
import { detectRollbackOptionContrast } from './routingSampling';
import {
  EFFORT_LABELS,
  getCheckpointNodeCount,
  type CheckpointRecord,
} from './types';
import { useEscapeLayer } from '../../ui/escapeLayer';
import { SegmentedPill, type SegmentedOption } from '../../ui/motion';
import { playCheckpointTickSound } from '../../ui/sound';
import { computeScrollEdgeState, type ScrollEdgeState } from '../writing/editorScroll';

type ArchiveDrawerView = 'list' | 'graph';

const ARCHIVE_VIEW_OPTIONS: readonly SegmentedOption<ArchiveDrawerView>[] = [
  { value: 'list', label: '分支卡片' },
  { value: 'graph', label: '泳道拓扑图' },
];

export interface ScrubCommitOptions {
  preserveUnsavedDraft?: boolean;
}

export interface CheckpointTimelineProps {
  checkpoints: CheckpointRecord[];
  activeCkptId: string | null;
  previewCkptId: string | null;
  compareTargetCkptId?: string | null;
  currentBody?: string;
  onPreviewChange: (ckptId: string | null) => void;
  onCompareCheckpoint?: (ckptId: string) => void;
  onScrubChange?: (ckptId: string | null) => void;
  onRollback: (targetCkptId: string, archiveNote?: string) => Promise<unknown>;
  onScrubCommit?: (
    targetCkptId: string,
    options?: ScrubCommitOptions,
  ) => Promise<unknown>;
  onSaveCheckpoint?: () => void;
  savingCheckpoint?: boolean;
  canSaveCheckpoint?: boolean;
  rollingBack?: boolean;
  reducedMotion?: boolean;
}

interface ScrubberTrackItem {
  ckpt: CheckpointRecord;
  stepNumber: number;
  kind: 'active' | 'ghost_tail';
}

interface DragDotMetric {
  ckptId: string;
  centerX: number;
}

interface DragSession {
  pointerId: number;
  startX: number;
  initialScrollLeft: number;
  centers: DragDotMetric[];
  startedOnRuler: boolean;
  moved: boolean;
  currentTargetId: string | null;
  currentFloatIndex: number;
}

interface PostScrubArchiveState {
  targetCkptId: string;
  targetStep: number;
  archivedSteps: number;
}

const DOT_SIZE_PX = TIMELINE_DOT_SIZE_PX;
const DOT_RADIUS_PX = DOT_SIZE_PX / 2; // 12px
const STEP_PITCH_PX = TIMELINE_STEP_PITCH_PX; // 38px
const SUB_TICKS_PER_STEP = 4; // 每步 4 等分（间距 9.5px）
const TRACK_PAD_LEFT_PX = 8;
const DOT_DRAG_THRESHOLD_PX = 4;

function renderDeltaBodyLine(
  delta: CheckpointStepDelta,
  forkStep: number | null,
): string {
  if (delta.textDiffKind === 'added' && delta.textSnippet) {
    return `新增正文：「${delta.textSnippet}」`;
  }
  if (delta.textDiffKind === 'modified' && delta.textSnippet) {
    return `调整正文：「${delta.textSnippet}」`;
  }
  if (delta.textDiffKind === 'deleted' && delta.textSnippet) {
    return `删减正文：「${delta.textSnippet}」`;
  }
  const hasGraphChange =
    delta.addedNodeCount > 0 ||
    delta.updatedNodeCount > 0 ||
    delta.removedNodeCount > 0 ||
    delta.reparentedNodeCount > 0 ||
    delta.addedPinnedRefs.length > 0;
  if (hasGraphChange) {
    return '正文未改动（仅图谱操作）';
  }
  return forkStep !== null
    ? `与检查点 #${forkStep} 内容一致（${delta.triggerLabel}）`
    : `${delta.triggerLabel}快照`;
}

function renderDeltaBadges(delta: CheckpointStepDelta) {
  const tags: Array<{
    key: string;
    prefix: string;
    text: string;
    tone: 'added' | 'updated' | 'ref' | 'removed';
  }> = [];
  for (const node of delta.addedNodes.slice(0, 4)) {
    tags.push({
      key: `add-${node.id}`,
      prefix: '+',
      text: node.label,
      tone: 'added',
    });
  }
  for (const node of delta.updatedNodes.slice(0, Math.max(0, 4 - tags.length))) {
    tags.push({
      key: `upd-${node.id}`,
      prefix: '改',
      text: node.label,
      tone: 'updated',
    });
  }
  for (const ref of delta.addedPinnedRefs.slice(0, Math.max(0, 4 - tags.length))) {
    tags.push({
      key: `ref-${ref.ref_id}`,
      prefix: '+引',
      text: ref.title || ref.ref_id,
      tone: 'ref',
    });
  }
  const hiddenCardCount = Math.max(
    0,
    delta.addedNodeCount +
      delta.updatedNodeCount +
      delta.addedPinnedRefs.length -
      tags.length,
  );

  if (
    tags.length === 0 &&
    hiddenCardCount === 0 &&
    delta.removedNodeCount === 0 &&
    delta.reparentedNodeCount === 0
  ) {
    return null;
  }

  return (
    <div className="tg-archived-tags">
      {tags.map((tag) => (
        <span
          key={tag.key}
          className={`tg-archived-tag tg-archived-tag--${tag.tone}`}
          title={`${tag.prefix} ${tag.text}`}
        >
          <strong>{tag.prefix}</strong> {tag.text}
        </span>
      ))}
      {hiddenCardCount > 0 ? (
        <span className="tg-archived-tag">+{hiddenCardCount} 项</span>
      ) : null}
      {delta.reparentedNodeCount > 0 ? (
        <span className="tg-archived-tag tg-archived-tag--updated">
          ⇄{delta.reparentedNodeCount} 重挂
        </span>
      ) : null}
      {delta.removedNodeCount > 0 ? (
        <span className="tg-archived-tag tg-archived-tag--removed">
          −{delta.removedNodeCount} 张旧卡
        </span>
      ) : null}
    </div>
  );
}

export function CheckpointTimeline({
  checkpoints,
  activeCkptId,
  previewCkptId,
  compareTargetCkptId = null,
  currentBody,
  onPreviewChange,
  onCompareCheckpoint,
  onScrubChange,
  onRollback,
  onScrubCommit,
  onSaveCheckpoint,
  savingCheckpoint = false,
  canSaveCheckpoint = true,
  rollingBack = false,
  reducedMotion = false,
}: CheckpointTimelineProps) {
  const [selectedRollbackId, setSelectedRollbackId] = useState<string | null>(null);
  const [archiveNote, setArchiveNote] = useState('');
  const [archiveDrawerOpen, setArchiveDrawerOpen] = useState(false);
  const [archiveDrawerView, setArchiveDrawerView] = useState<ArchiveDrawerView>('list');
  const [hoveredForkCkptId, setHoveredForkCkptId] = useState<string | null>(null);
  const [isScrubbing, setIsScrubbing] = useState(false);
  const [scrubTargetId, setScrubTargetId] = useState<string | null>(null);
  const [optimisticTargetId, setOptimisticTargetId] = useState<string | null>(null);
  const [postScrubArchive, setPostScrubArchive] = useState<PostScrubArchiveState | null>(null);
  const [postScrubNote, setPostScrubNote] = useState('');
  const [archivedScrollEdges, setArchivedScrollEdges] = useState<ScrollEdgeState>({
    hasTopOverflow: false,
    hasBottomOverflow: false,
  });
  const archivedGroupsRef = useRef<HTMLDivElement>(null);

  const arrowX = useMotionValue(DOT_RADIUS_PX);
  const fillWidth = useMotionValue(0);
  const hasInitializedMotionRef = useRef(false);
  const hasAutoScrolledRef = useRef(false);
  const settledIndexRef = useRef(0);
  const isScrubbingRef = useRef(false);

  const trackRef = useRef<HTMLDivElement>(null);
  const dragSessionRef = useRef<DragSession | null>(null);
  const suppressNextClickRef = useRef(false);
  const clickSuppressorRef = useRef<TimelineClickSuppressor | null>(null);
  const getClickSuppressor = useCallback(() => {
    if (!clickSuppressorRef.current) {
      clickSuppressorRef.current = createTimelineClickSuppressor(suppressNextClickRef);
    }
    return clickSuppressorRef.current;
  }, []);
  const cleanupWindowDragRef = useRef<(() => void) | null>(null);

  const onScrubChangeRef = useRef(onScrubChange);
  onScrubChangeRef.current = onScrubChange;
  const onScrubCommitRef = useRef(onScrubCommit);
  onScrubCommitRef.current = onScrubCommit;
  const onRollbackRef = useRef(onRollback);
  onRollbackRef.current = onRollback;
  const onPreviewChangeRef = useRef(onPreviewChange);
  onPreviewChangeRef.current = onPreviewChange;

  const byId = useMemo(
    () => new Map(checkpoints.map((c) => [c.ckpt_id, c])),
    [checkpoints],
  );

  useEffect(() => {
    return () => {
      cleanupWindowDragRef.current?.();
      dragSessionRef.current = null;
      getClickSuppressor().reset();
    };
  }, [getClickSuppressor]);

  // 若选中待回退节点已不在当前列表中（如切换日记），清理选择态
  useEffect(() => {
    if (selectedRollbackId && !byId.has(selectedRollbackId)) {
      setSelectedRollbackId(null);
      onPreviewChange(null);
    }
  }, [selectedRollbackId, byId, onPreviewChange]);

  // 沿 activeCkptId 向上追溯主活动链（根 → 当前活跃节点）
  const activeChain = useMemo<CheckpointRecord[]>(
    () => resolveActiveChain(checkpoints, activeCkptId, byId),
    [checkpoints, activeCkptId, byId],
  );

  // 按父子拓扑树拆分已归档分支，计算每条分支的分叉锚点与相对差异摘要
  const { groups: archivedGroups, forkCountByActiveCkptId } = useMemo(
    () => buildArchivedBranchesModel(checkpoints, activeChain, byId),
    [checkpoints, activeChain, byId],
  );

  const syncArchivedScrollEdges = useCallback(() => {
    const el = archivedGroupsRef.current;
    if (!el) {
      setArchivedScrollEdges((prev) =>
        !prev.hasTopOverflow && !prev.hasBottomOverflow
          ? prev
          : { hasTopOverflow: false, hasBottomOverflow: false },
      );
      return;
    }
    const next = computeScrollEdgeState(el.scrollTop, el.clientHeight, el.scrollHeight);
    setArchivedScrollEdges((prev) =>
      prev.hasTopOverflow === next.hasTopOverflow &&
      prev.hasBottomOverflow === next.hasBottomOverflow
        ? prev
        : next,
    );
  }, []);

  useLayoutEffect(() => {
    if (!archiveDrawerOpen || archiveDrawerView !== 'list') {
      setArchivedScrollEdges((prev) =>
        !prev.hasTopOverflow && !prev.hasBottomOverflow
          ? prev
          : { hasTopOverflow: false, hasBottomOverflow: false },
      );
      return;
    }
    syncArchivedScrollEdges();
    const el = archivedGroupsRef.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(syncArchivedScrollEdges);
    ro.observe(el);
    return () => ro.disconnect();
  }, [archiveDrawerOpen, archiveDrawerView, archivedGroups, syncArchivedScrollEdges]);

  // 未动笔分叉前，最新一条挂在当前末端的后续归档链保留在时间轨道右侧为虚线节点，支持随时向右拉回展开
  const inlineTailGroup = useMemo(
    () => archivedGroups.find((g) => g.isAfterHead && !g.isSubFork) ?? null,
    [archivedGroups],
  );

  const scrubberItems = useMemo<ScrubberTrackItem[]>(() => {
    const list: ScrubberTrackItem[] = activeChain.map((ckpt, idx) => ({
      ckpt,
      stepNumber: idx + 1,
      kind: 'active',
    }));
    if (inlineTailGroup) {
      for (let i = 0; i < inlineTailGroup.items.length; i += 1) {
        const tailCkpt = inlineTailGroup.items[i];
        if (tailCkpt) {
          list.push({
            ckpt: tailCkpt,
            stepNumber: activeChain.length + i + 1,
            kind: 'ghost_tail',
          });
        }
      }
    }
    return list;
  }, [activeChain, inlineTailGroup]);

  const headCkpt = activeChain[activeChain.length - 1] ?? null;
  const activeHeadIndex = Math.max(0, activeChain.length - 1);
  const headDiverged = Boolean(
    headCkpt &&
      currentBody !== undefined &&
      currentBody !== headCkpt.diary_body_snapshot,
  );
  const hasUnsavedNonEmptyDraft = Boolean(
    headDiverged && (currentBody ?? '').trim().length > 0,
  );

  // 当后端回退结果到达后，清理乐观落点锁定
  useEffect(() => {
    if (optimisticTargetId && headCkpt?.ckpt_id === optimisticTargetId) {
      setOptimisticTargetId(null);
    }
  }, [optimisticTargetId, headCkpt?.ckpt_id]);

  // 一旦用户写出新分叉导致当前活跃节点变更，自动收起滑动后的补填备注条
  useEffect(() => {
    if (postScrubArchive && headCkpt?.ckpt_id !== postScrubArchive.targetCkptId) {
      setPostScrubArchive(null);
      setPostScrubNote('');
    }
  }, [postScrubArchive, headCkpt?.ckpt_id]);

  useEffect(() => {
    if (archivedGroups.length === 0 && archiveDrawerOpen) {
      setArchiveDrawerOpen(false);
      setHoveredForkCkptId(null);
    }
  }, [archivedGroups.length, archiveDrawerOpen]);

  // 按 Escape 快捷取消拖动预演、退出回退确认态或收起抽屉（经全局 Esc 层级栈，只在最上层时响应）
  useEscapeLayer(Boolean(isScrubbing || selectedRollbackId || archiveDrawerOpen || postScrubArchive), () => {
    if (dragSessionRef.current || isScrubbing) {
      cleanupWindowDragRef.current?.();
      dragSessionRef.current = null;
      getClickSuppressor().reset();
      setIsScrubbing(false);
      setScrubTargetId(null);
      onScrubChangeRef.current?.(null);
      return;
    }
    if (selectedRollbackId) {
      setSelectedRollbackId(null);
      onPreviewChange(null);
    }
    if (archiveDrawerOpen) {
      setArchiveDrawerOpen(false);
      setHoveredForkCkptId(null);
      onPreviewChange(null);
    }
    if (postScrubArchive) {
      setPostScrubArchive(null);
      setPostScrubNote('');
    }
  });

  const scrubTargetIndex = useMemo(
    () =>
      isScrubbing && scrubTargetId
        ? scrubberItems.findIndex((item) => item.ckpt.ckpt_id === scrubTargetId)
        : -1,
    [isScrubbing, scrubTargetId, scrubberItems],
  );
  const scrubTargetCkpt =
    scrubTargetIndex >= 0 ? (scrubberItems[scrubTargetIndex]?.ckpt ?? null) : null;

  const inspectingId = isScrubbing ? null : (selectedRollbackId ?? previewCkptId);
  const inspectingCkpt = inspectingId ? (byId.get(inspectingId) ?? null) : null;
  const inspectingActiveIndex = inspectingCkpt
    ? activeChain.findIndex((c) => c.ckpt_id === inspectingCkpt.ckpt_id)
    : -1;
  const inspectingGhostIndex =
    inspectingCkpt && inspectingActiveIndex < 0
      ? scrubberItems.findIndex(
          (item) => item.kind === 'ghost_tail' && item.ckpt.ckpt_id === inspectingCkpt.ckpt_id,
        )
      : -1;

  const stepsToArchive =
    inspectingActiveIndex >= 0 ? activeChain.length - 1 - inspectingActiveIndex : 0;
  const stepsToRestoreFromGhost =
    inspectingGhostIndex > activeHeadIndex ? inspectingGhostIndex - activeHeadIndex : 0;
  const canRestoreHead = Boolean(
    inspectingCkpt &&
      headCkpt &&
      inspectingCkpt.ckpt_id === headCkpt.ckpt_id &&
      headDiverged,
  );
  const canRestoreInspecting =
    stepsToArchive > 0 || canRestoreHead || stepsToRestoreFromGhost > 0;
  const showRollbackBar = Boolean(
    !isScrubbing && !archiveDrawerOpen && inspectingCkpt && canRestoreInspecting,
  );

  // 精确计算悬停/拖动回退将收拢的卡片数量
  const cardsToFold = useMemo(() => {
    const target = isScrubbing ? scrubTargetCkpt : inspectingCkpt;
    const foldingSteps = isScrubbing
      ? scrubTargetIndex >= 0 && scrubTargetIndex < activeHeadIndex
        ? activeHeadIndex - scrubTargetIndex
        : 0
      : stepsToArchive;
    if (!target || !headCkpt || foldingSteps <= 0) return 0;
    if (target.summary_only) {
      const headCount = headCkpt.node_count ?? headCkpt.graph.nodes.length;
      const targetCount = target.node_count ?? 0;
      return Math.max(0, headCount - targetCount);
    }
    const kept = new Set(target.graph.nodes.map((n) => n.id));
    return headCkpt.graph.nodes.filter((n) => !kept.has(n.id)).length;
  }, [
    isScrubbing,
    scrubTargetCkpt,
    inspectingCkpt,
    scrubTargetIndex,
    activeHeadIndex,
    stepsToArchive,
    headCkpt,
  ]);

  const rollbackOptionContrast = useMemo(() => {
    if (stepsToArchive > 0) {
      return detectRollbackOptionContrast(inspectingCkpt, headCkpt);
    }
    return null;
  }, [stepsToArchive, inspectingCkpt, headCkpt]);

  const latestScrubContextRef = useRef({
    scrubberItems,
    activeHeadIndex,
    headCkpt,
    hasUnsavedNonEmptyDraft,
  });
  latestScrubContextRef.current = {
    scrubberItems,
    activeHeadIndex,
    headCkpt,
    hasUnsavedNonEmptyDraft,
  };

  const optimisticIndex = optimisticTargetId
    ? scrubberItems.findIndex((item) => item.ckpt.ckpt_id === optimisticTargetId)
    : -1;
  const settledIndex = optimisticIndex >= 0 ? optimisticIndex : activeHeadIndex;
  const maxTrackIndex = Math.max(0, scrubberItems.length - 1);
  settledIndexRef.current = settledIndex;
  isScrubbingRef.current = isScrubbing;

  // 自动滚动时间轴轨道，确保当前活动圆点及外环在新增、回退、刷新或容器缩窄时始终完整可见
  useLayoutEffect(() => {
    const trackEl = trackRef.current;
    if (!trackEl || isScrubbing || scrubberItems.length === 0) return;
    const nextLeft = computeTimelineScrollLeft({
      scrollLeft: trackEl.scrollLeft,
      clientWidth: trackEl.clientWidth,
      scrollWidth: trackEl.scrollWidth,
      targetIndex: settledIndex,
      dotSizePx: DOT_SIZE_PX,
      stepPitchPx: STEP_PITCH_PX,
      trackPadLeftPx: TRACK_PAD_LEFT_PX,
      safeMarginPx: TRACK_PAD_LEFT_PX,
    });
    if (Math.abs(trackEl.scrollLeft - nextLeft) > 0.5) {
      if (!hasAutoScrolledRef.current || reducedMotion || typeof trackEl.scrollTo !== 'function') {
        trackEl.scrollLeft = nextLeft;
      } else {
        trackEl.scrollTo({ left: nextLeft, behavior: 'smooth' });
      }
    }
    hasAutoScrolledRef.current = true;
  }, [isScrubbing, settledIndex, scrubberItems.length, archivedGroups.length, reducedMotion]);

  useEffect(() => {
    const trackEl = trackRef.current;
    if (!trackEl || typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(() => {
      if (isScrubbingRef.current) return;
      const nextLeft = computeTimelineScrollLeft({
        scrollLeft: trackEl.scrollLeft,
        clientWidth: trackEl.clientWidth,
        scrollWidth: trackEl.scrollWidth,
        targetIndex: settledIndexRef.current,
        dotSizePx: DOT_SIZE_PX,
        stepPitchPx: STEP_PITCH_PX,
        trackPadLeftPx: TRACK_PAD_LEFT_PX,
        safeMarginPx: TRACK_PAD_LEFT_PX,
      });
      if (Math.abs(trackEl.scrollLeft - nextLeft) > 0.5) {
        trackEl.scrollLeft = nextLeft;
      }
    });
    ro.observe(trackEl);
    return () => ro.disconnect();
  }, [checkpoints.length]);

  // 非拖动状态下（包括停在两节点中间松手、按 Esc 取消、或新增/回退检查点）：以弹簧曲线弹性吸附至目标节点正中心
  useEffect(() => {
    if (isScrubbing || !checkpoints.length) return;
    const targetX = DOT_RADIUS_PX + STEP_PITCH_PX * settledIndex;
    const targetW = STEP_PITCH_PX * Math.max(0, Math.min(maxTrackIndex, settledIndex));
    if (!hasInitializedMotionRef.current) {
      hasInitializedMotionRef.current = true;
      arrowX.set(targetX);
      fillWidth.set(targetW);
      return;
    }
    const transition = reducedMotion
      ? { duration: 0.1 }
      : { type: 'spring' as const, stiffness: 520, damping: 26, mass: 0.68 };
    const ctrlX =
      Math.abs(arrowX.get() - targetX) > 0.2 ? animate(arrowX, targetX, transition) : null;
    const ctrlW =
      Math.abs(fillWidth.get() - targetW) > 0.2
        ? animate(fillWidth, targetW, transition)
        : null;
    if (!ctrlX) arrowX.set(targetX);
    if (!ctrlW) fillWidth.set(targetW);
    return () => {
      ctrlX?.stop();
      ctrlW?.stop();
    };
  }, [
    isScrubbing,
    settledIndex,
    maxTrackIndex,
    reducedMotion,
    checkpoints.length,
    arrowX,
    fillWidth,
  ]);

  if (!checkpoints.length) return null;

  const canScrubTrack = scrubberItems.length >= 2;

  // 将指针屏幕坐标映射为连续浮点刻度索引（支持停在两个节点中间，松手后按四舍五入弹性吸附至左/右节点）
  const resolveContinuousScrubPosition = (
    clientX: number,
    session: DragSession,
  ): { floatIndex: number; snappedIndex: number; snappedId: string | null } => {
    const trackEl = trackRef.current;
    if (trackEl && trackEl.scrollWidth > trackEl.clientWidth) {
      const trackRect = trackEl.getBoundingClientRect();
      if (clientX < trackRect.left + 20) {
        trackEl.scrollLeft = Math.max(0, trackEl.scrollLeft - 14);
      } else if (clientX > trackRect.right - 20) {
        trackEl.scrollLeft = Math.min(
          trackEl.scrollWidth - trackEl.clientWidth,
          trackEl.scrollLeft + 14,
        );
      }
    }

    const scrollDelta =
      (trackEl?.scrollLeft ?? session.initialScrollLeft) - session.initialScrollLeft;
    const adjX = clientX + scrollDelta;
    const pts = session.centers;
    const first = pts[0];
    const last = pts[pts.length - 1];
    if (!first || !last) {
      return { floatIndex: 0, snappedIndex: 0, snappedId: null };
    }

    let floatIndex = 0;
    if (adjX <= first.centerX) {
      // 左端轻微橡皮筋阻尼（最多越界 0.14 步，松手弹性回弹到 #1）
      const over = (adjX - first.centerX) / STEP_PITCH_PX;
      floatIndex = Math.max(-0.14, over * 0.22);
    } else if (adjX >= last.centerX) {
      const over = (adjX - last.centerX) / STEP_PITCH_PX;
      floatIndex = Math.min(pts.length - 1 + 0.14, pts.length - 1 + over * 0.22);
    } else {
      for (let i = 0; i < pts.length - 1; i += 1) {
        const curr = pts[i];
        const next = pts[i + 1];
        if (curr && next && adjX >= curr.centerX && adjX <= next.centerX) {
          const span = Math.max(1, next.centerX - curr.centerX);
          floatIndex = i + (adjX - curr.centerX) / span;
          break;
        }
      }
    }

    const snappedIndex = Math.max(0, Math.min(pts.length - 1, Math.round(floatIndex)));
    const snappedId = pts[snappedIndex]?.ckptId ?? null;
    return { floatIndex, snappedIndex, snappedId };
  };

  const handleTrackPointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.pointerType === 'mouse' && event.button !== 0) return;
    getClickSuppressor().reset();
    if (!canScrubTrack || rollingBack) return;
    const trackEl = trackRef.current;
    if (!trackEl) return;

    const dotEls = trackEl.querySelectorAll<HTMLElement>('[data-scrub-ckpt-id]');
    const centers: DragDotMetric[] = [];
    dotEls.forEach((el) => {
      const cid = el.dataset.scrubCkptId;
      if (!cid) return;
      const rect = el.getBoundingClientRect();
      centers.push({
        ckptId: cid,
        centerX: rect.left + rect.width / 2,
      });
    });
    if (centers.length < 2) return;

    const targetEl = event.target as HTMLElement | null;
    const startedOnRuler = Boolean(targetEl?.closest('.tg-ckpt-ruler'));

    cleanupWindowDragRef.current?.();
    const session: DragSession = {
      pointerId: event.pointerId,
      startX: event.clientX,
      initialScrollLeft: trackEl.scrollLeft,
      centers,
      startedOnRuler,
      moved: false,
      currentTargetId: headCkpt?.ckpt_id ?? null,
      currentFloatIndex: activeHeadIndex,
    };
    dragSessionRef.current = session;

    const activateAndApplyMove = (clientX: number, moveEvent?: PointerEvent) => {
      const wasMoved = session.moved;
      if (!wasMoved) {
        session.moved = true;
        getClickSuppressor().activate();
        setIsScrubbing(true);
        setArchiveDrawerOpen(false);
        setHoveredForkCkptId(null);
        setSelectedRollbackId(null);
        setPostScrubArchive(null);
        onPreviewChangeRef.current(null);
      }
      moveEvent?.preventDefault();
      const pos = resolveContinuousScrubPosition(clientX, session);
      session.currentFloatIndex = pos.floatIndex;
      arrowX.stop();
      fillWidth.stop();
      arrowX.set(DOT_RADIUS_PX + STEP_PITCH_PX * pos.floatIndex);
      const clampedFloat = Math.max(0, Math.min(session.centers.length - 1, pos.floatIndex));
      fillWidth.set(STEP_PITCH_PX * clampedFloat);
      if (pos.snappedId && (!wasMoved || pos.snappedId !== session.currentTargetId)) {
        const prevTargetId = session.currentTargetId;
        session.currentTargetId = pos.snappedId;
        setScrubTargetId(pos.snappedId);
        onScrubChangeRef.current?.(pos.snappedId);
        if (pos.snappedId !== prevTargetId) {
          const stepIdx = session.centers.findIndex((c) => c.ckptId === pos.snappedId);
          playCheckpointTickSound(Math.max(0, stepIdx), session.centers.length);
        }
      }
    };

    // 直接按在下方刻度条或箭头游标上时：0 死区立即接管连续跟随，即使点在两节点中间也能立刻显示并松手弹性回弹
    if (startedOnRuler) {
      event.preventDefault();
      activateAndApplyMove(event.clientX);
    }

    const onWindowPointerMove = (moveEvent: PointerEvent) => {
      if (moveEvent.pointerId !== session.pointerId) return;
      if (
        !session.moved &&
        Math.abs(moveEvent.clientX - session.startX) < DOT_DRAG_THRESHOLD_PX
      ) {
        return;
      }
      activateAndApplyMove(moveEvent.clientX, moveEvent);
    };

    const finishDrag = (endEvent: PointerEvent, cancelled: boolean) => {
      if (endEvent.pointerId !== session.pointerId) return;
      cleanupWindowDragRef.current?.();
      dragSessionRef.current = null;

      if (!session.moved) return;

      getClickSuppressor().scheduleRelease();

      const committedId = session.currentTargetId;
      // 松手瞬间锁定乐观吸附目标，让下方箭头立刻以弹簧曲线从中间位置弹性收回至左/右最近节点中心
      if (!cancelled && committedId) {
        setOptimisticTargetId(committedId);
      }
      setIsScrubbing(false);
      setScrubTargetId(null);
      onScrubChangeRef.current?.(null);

      if (cancelled || !committedId) {
        setOptimisticTargetId(null);
        return;
      }
      const ctx = latestScrubContextRef.current;
      if (!ctx.headCkpt || committedId === ctx.headCkpt.ckpt_id) {
        setOptimisticTargetId(null);
        return;
      }

      const targetIdx = ctx.scrubberItems.findIndex(
        (item) => item.ckpt.ckpt_id === committedId,
      );
      const archiveSteps =
        targetIdx >= 0 && targetIdx < ctx.activeHeadIndex
          ? ctx.activeHeadIndex - targetIdx
          : 0;
      const preserveDraft = Boolean(
        archiveSteps > 0 && ctx.hasUnsavedNonEmptyDraft,
      );

      const commitPromise = onScrubCommitRef.current
        ? onScrubCommitRef.current(committedId, {
            preserveUnsavedDraft: preserveDraft,
          })
        : onRollbackRef.current(committedId);

      void commitPromise
        .then((res) => {
          if (res && archiveSteps > 0) {
            setPostScrubArchive({
              targetCkptId: committedId,
              targetStep: targetIdx + 1,
              archivedSteps: archiveSteps + (preserveDraft ? 1 : 0),
            });
            setPostScrubNote('');
          }
        })
        .finally(() => {
          setOptimisticTargetId(null);
        });
    };

    const onWindowPointerUp = (upEvent: PointerEvent) => finishDrag(upEvent, false);
    const onWindowPointerCancel = (cancelEvent: PointerEvent) =>
      finishDrag(cancelEvent, true);

    window.addEventListener('pointermove', onWindowPointerMove, { passive: false });
    window.addEventListener('pointerup', onWindowPointerUp);
    window.addEventListener('pointercancel', onWindowPointerCancel);

    cleanupWindowDragRef.current = () => {
      window.removeEventListener('pointermove', onWindowPointerMove);
      window.removeEventListener('pointerup', onWindowPointerUp);
      window.removeEventListener('pointercancel', onWindowPointerCancel);
      cleanupWindowDragRef.current = null;
    };
  };

  const handleConfirmRollback = async () => {
    if (!inspectingCkpt || !canRestoreInspecting || rollingBack) return;
    const note = stepsToArchive > 0 ? (archiveNote.trim() || undefined) : undefined;
    await onRollback(inspectingCkpt.ckpt_id, note);
    setSelectedRollbackId(null);
    setArchiveNote('');
    setPostScrubArchive(null);
    onPreviewChange(null);
  };

  const handleRestoreArchived = async (ckptId: string) => {
    if (rollingBack) return;
    await onRollback(ckptId);
    setArchiveDrawerOpen(false);
    setHoveredForkCkptId(null);
    setSelectedRollbackId(null);
    setPostScrubArchive(null);
    onPreviewChange(null);
  };

  const handleSavePostScrubNote = async () => {
    if (!postScrubArchive || rollingBack) return;
    const note = postScrubNote.trim();
    if (!note) {
      setPostScrubArchive(null);
      return;
    }
    await onRollback(postScrubArchive.targetCkptId, note);
    setPostScrubArchive(null);
    setPostScrubNote('');
  };

  const singleArchived = archivedGroups.length === 1 ? archivedGroups[0] : null;
  const archivedCapsuleLabel = singleArchived
    ? `已归档分支 · ${singleArchived.forkRelationLabel}（${singleArchived.items.length}步）`
    : `已归档分支 · ${archivedGroups.length}条`;
  const archivedCapsuleTitle = singleArchived
    ? `${singleArchived.forkRelationLabel}：${singleArchived.headline}（点击只读对比或切回）`
    : `共 ${archivedGroups.length} 条已归档分支（点击展开对比各分支分叉位置与差异内容）`;

  const activeDisplayIndex =
    isScrubbing && scrubTargetIndex >= 0 ? scrubTargetIndex : settledIndex;
  const clampedDisplayIndex = Math.max(0, Math.min(maxTrackIndex, activeDisplayIndex));
  const rulerStageWidthPx = DOT_SIZE_PX + STEP_PITCH_PX * maxTrackIndex;
  const ghostBarLeftPx = DOT_RADIUS_PX + STEP_PITCH_PX * clampedDisplayIndex;
  const ghostBarWidthPx = Math.max(
    0,
    STEP_PITCH_PX * (maxTrackIndex - clampedDisplayIndex),
  );

  const playheadCkptId = isScrubbing
    ? (scrubTargetId ?? headCkpt?.ckpt_id ?? null)
    : (optimisticTargetId ?? headCkpt?.ckpt_id ?? null);

  const isRestoringZone =
    isScrubbing && scrubTargetIndex > activeHeadIndex;

  const scrubArchiveSteps =
    isScrubbing && scrubTargetIndex >= 0 && scrubTargetIndex < activeHeadIndex
      ? activeHeadIndex - scrubTargetIndex + (hasUnsavedNonEmptyDraft ? 1 : 0)
      : 0;
  const scrubRestoreSteps =
    isScrubbing && scrubTargetIndex > activeHeadIndex
      ? scrubTargetIndex - activeHeadIndex
      : 0;

  const totalSubTicks = maxTrackIndex * SUB_TICKS_PER_STEP;

  return (
    <div
      className={`tg-timeline${isScrubbing ? ' is-scrubbing' : ''}`}
      aria-label="思考检查点时间轴"
      data-scrubbing={isScrubbing ? 'true' : 'false'}
      onMouseLeave={() => {
        if (isScrubbing) return;
        setHoveredForkCkptId(null);
        if (!selectedRollbackId) onPreviewChange(null);
      }}
    >
      <div className="tg-timeline-row">
        <span className="tg-timeline-label">检查点</span>

        <div
          ref={trackRef}
          className={`tg-timeline-track${canScrubTrack ? ' is-draggable' : ''}${isScrubbing ? ' is-dragging' : ''}`}
          onPointerDown={handleTrackPointerDown}
        >
          <div
            className="tg-timeline-stage"
            style={{ width: `${rulerStageWidthPx}px` }}
          >
            {/* 上层：保持原有圆点节点与连接线格式不变 */}
            <div className="tg-ckpt-dots-row" role="list">
              <AnimatePresence initial={false}>
                {scrubberItems.map((item, idx) => {
                  const { ckpt, stepNumber, kind } = item;
                  const isGhostTail = kind === 'ghost_tail';
                  const isHead = !isGhostTail && idx === settledIndex;
                  const isPlayhead = playheadCkptId === ckpt.ckpt_id;
                  const isSelected = selectedRollbackId === ckpt.ckpt_id;
                  const isPreviewed = !isScrubbing && previewCkptId === ckpt.ckpt_id;

                  const isBehindScrubOrPreview = isScrubbing
                    ? scrubTargetIndex >= 0 && idx > scrubTargetIndex
                    : isGhostTail
                      ? !(inspectingGhostIndex >= idx)
                      : !archiveDrawerOpen &&
                        inspectingActiveIndex >= 0 &&
                        idx > inspectingActiveIndex;

                  const isGhostRestoring =
                    isGhostTail &&
                    ((isScrubbing && scrubTargetIndex >= idx) ||
                      (!isScrubbing && inspectingGhostIndex >= idx));

                  const forkCount = !isGhostTail
                    ? (forkCountByActiveCkptId.get(ckpt.ckpt_id) ?? 0)
                    : 0;
                  const isForkHighlighted =
                    !isGhostTail && hoveredForkCkptId === ckpt.ckpt_id;
                  const effortLabel = ckpt.metrics.effort
                    ? EFFORT_LABELS[ckpt.metrics.effort]
                    : '';
                  const forkHint = forkCount > 0 ? ` · 含 ${forkCount} 条已归档分叉` : '';
                  const dragHint =
                    canScrubTrack && isHead ? ' · 可拖动下方刻度箭头实时回退或拉回' : '';

                  return (
                    <motion.div
                      key={ckpt.ckpt_id}
                      layout={reducedMotion ? false : 'position'}
                      className="tg-ckpt-slot"
                      role="listitem"
                      initial={reducedMotion ? { opacity: 0 } : { opacity: 0, scale: 0.72 }}
                      animate={{
                        opacity: isGhostRestoring
                          ? 0.96
                          : isBehindScrubOrPreview
                            ? 0.36
                            : 1,
                        scale: 1,
                      }}
                      exit={reducedMotion ? { opacity: 0 } : { opacity: 0, scale: 0.62, x: -6 }}
                      transition={
                        reducedMotion
                          ? { duration: 0.12 }
                          : { type: 'spring', stiffness: 360, damping: 28 }
                      }
                    >
                      {idx > 0 ? (
                        <span
                          className={`tg-ckpt-connector${isBehindScrubOrPreview && !isGhostRestoring ? ' is-dimmed' : ''}`}
                          aria-hidden="true"
                        />
                      ) : null}

                      {isGhostTail ? (
                        <button
                          type="button"
                          data-scrub-ckpt-id={ckpt.ckpt_id}
                          className={`tg-ckpt-ghost-dot${isPlayhead ? ' is-scrub-target' : ''}${isPreviewed || isGhostRestoring ? ' is-restoring' : ''}`}
                          aria-label={`待恢复归档步 #${stepNumber}（${getCheckpointNodeCount(ckpt)} 张卡片，向右拉动刻度箭头或点击恢复）`}
                          title={`#${stepNumber}（已归档后续步）· ${formatCheckpointTime(ckpt.created_at)} · 向右拉动下方刻度箭头或点击可恢复`}
                          onMouseEnter={() => {
                            if (!isScrubbing && !selectedRollbackId && !archiveDrawerOpen) {
                              onPreviewChange(ckpt.ckpt_id);
                            }
                          }}
                          onFocus={() => {
                            if (!isScrubbing && !selectedRollbackId && !archiveDrawerOpen) {
                              onPreviewChange(ckpt.ckpt_id);
                            }
                          }}
                          onClick={() => {
                            if (getClickSuppressor().consumeIfSuppressed()) return;
                            void handleRestoreArchived(ckpt.ckpt_id);
                          }}
                        >
                          {isPlayhead ? (
                            <motion.span
                              layoutId="tg-ckpt-active-ring"
                              className="tg-ckpt-ring is-scrubbing"
                              transition={
                                reducedMotion
                                  ? { duration: 0.08 }
                                  : { type: 'spring', stiffness: 520, damping: 34 }
                              }
                            />
                          ) : null}
                          <span className="tg-ckpt-num">{stepNumber}</span>
                        </button>
                      ) : (
                        <button
                          type="button"
                          data-scrub-ckpt-id={ckpt.ckpt_id}
                          className={`tg-ckpt-dot${isHead && !isScrubbing ? ' is-head' : ''}${isPlayhead && isScrubbing ? ' is-head is-scrub-target' : ''}${isSelected || isPreviewed ? ' is-preview' : ''}${isForkHighlighted ? ' is-fork-origin' : ''}`}
                          aria-label={`检查点 #${stepNumber}（${getCheckpointNodeCount(ckpt)} 张卡片${forkHint}）`}
                          aria-pressed={isSelected}
                          title={`#${stepNumber} · ${formatCheckpointTime(ckpt.created_at)}${effortLabel ? ` · ${effortLabel}` : ''}${forkHint}${dragHint}`}
                          onMouseEnter={() => {
                            if (!isScrubbing && !selectedRollbackId && !archiveDrawerOpen) {
                              onPreviewChange(isHead && !headDiverged ? null : ckpt.ckpt_id);
                            }
                          }}
                          onFocus={() => {
                            if (!isScrubbing && !selectedRollbackId && !archiveDrawerOpen) {
                              onPreviewChange(isHead && !headDiverged ? null : ckpt.ckpt_id);
                            }
                          }}
                          onClick={() => {
                            if (getClickSuppressor().consumeIfSuppressed()) return;
                            if (archiveDrawerOpen) {
                              setArchiveDrawerOpen(false);
                              setHoveredForkCkptId(null);
                            }
                            setPostScrubArchive(null);
                            if (isHead && !headDiverged) {
                              setSelectedRollbackId(null);
                              onPreviewChange(null);
                              return;
                            }
                            const next = isSelected ? null : ckpt.ckpt_id;
                            if (next) {
                              playCheckpointTickSound(Math.max(0, stepNumber - 1), checkpoints.length);
                            }
                            setSelectedRollbackId(next);
                            onPreviewChange(next);
                          }}
                        >
                          {isPlayhead ? (
                            <motion.span
                              layoutId="tg-ckpt-active-ring"
                              className={`tg-ckpt-ring${isScrubbing ? ' is-scrubbing' : ''}`}
                              transition={
                                reducedMotion
                                  ? { duration: 0.08 }
                                  : { type: 'spring', stiffness: 520, damping: 34 }
                              }
                            />
                          ) : null}
                          {forkCount > 0 ? (
                            <span className="tg-ckpt-fork-pip" aria-hidden="true" />
                          ) : null}
                          <span className="tg-ckpt-num">{stepNumber}</span>
                        </button>
                      )}
                    </motion.div>
                  );
                })}
              </AnimatePresence>
            </div>

            {/* 下层：与上方节点中心逐点对齐的精密刻度条 + 上指箭头游标（停在中间松手弹性收回最近节点） */}
            <div
              className={`tg-ckpt-ruler${canScrubTrack ? ' is-interactive' : ''}`}
              aria-hidden="true"
            >
              {maxTrackIndex > 0 ? (
                <>
                  <span
                    className="tg-ckpt-ruler-base"
                    style={{
                      left: `${DOT_RADIUS_PX}px`,
                      width: `${STEP_PITCH_PX * maxTrackIndex}px`,
                    }}
                  />
                  <motion.span
                    className={`tg-ckpt-ruler-fill${isRestoringZone ? ' is-restore' : ''}`}
                    style={{ left: `${DOT_RADIUS_PX}px`, width: fillWidth }}
                  />
                  {ghostBarWidthPx > 0.5 ? (
                    <span
                      className="tg-ckpt-ruler-ghost-fill"
                      style={{
                        left: `${ghostBarLeftPx}px`,
                        width: `${ghostBarWidthPx}px`,
                      }}
                    />
                  ) : null}
                </>
              ) : null}

              {/* 主刻度（正对每个圆点中心）与 1/4、1/2 次刻度细线 */}
              {Array.from({ length: totalSubTicks + 1 }, (_, tickIdx) => {
                const isMajor = tickIdx % SUB_TICKS_PER_STEP === 0;
                const isMid = !isMajor && tickIdx % 2 === 0;
                const stepPos = tickIdx / SUB_TICKS_PER_STEP;
                const tickX = DOT_RADIUS_PX + (STEP_PITCH_PX / SUB_TICKS_PER_STEP) * tickIdx;
                const isActiveTick = stepPos <= clampedDisplayIndex + 0.01;
                const isTargetMajor =
                  isMajor && clampedDisplayIndex === tickIdx / SUB_TICKS_PER_STEP;

                return (
                  <span
                    key={tickIdx}
                    className={`tg-ckpt-ruler-tick${isMajor ? ' is-major' : isMid ? ' is-mid' : ' is-minor'}${isActiveTick ? ' is-passed' : ' is-folded'}${isTargetMajor ? ' is-target' : ''}`}
                    style={{ left: `${tickX}px` }}
                  />
                );
              })}

              {/* 指向上方节点的箭头游标：MotionValue 零重渲染跟手，停在两节点中间松手时弹簧回弹吸附 */}
              <motion.div
                data-testid="tg-ckpt-ruler-pointer"
                className={`tg-ckpt-ruler-pointer${isScrubbing ? ' is-scrubbing' : ''}${isRestoringZone ? ' is-restore' : ''}`}
                style={{ x: arrowX }}
              >
                <svg
                  width="12"
                  height="12"
                  viewBox="0 0 12 12"
                  fill="none"
                  className="tg-ckpt-ruler-arrow-svg"
                >
                  <path
                    d="M6 0.6L10.6 6.2H7.8V10.6C7.8 11.1 7.4 11.5 6.9 11.5H5.1C4.6 11.5 4.2 11.1 4.2 10.6V6.2H1.4L6 0.6Z"
                    fill="currentColor"
                  />
                </svg>
              </motion.div>
            </div>
          </div>
        </div>

        {/* 统一已归档分支入口胶囊：固定占位、不随悬停增删 */}
        <AnimatePresence initial={false}>
          {archivedGroups.length > 0 ? (
            <motion.button
              key="archived-branches-trigger"
              type="button"
              className={`tg-archived-capsule${archiveDrawerOpen ? ' is-open' : ''}`}
              initial={reducedMotion ? { opacity: 0 } : { opacity: 0, scale: 0.88 }}
              animate={{ opacity: 1, scale: 1 }}
              exit={reducedMotion ? { opacity: 0 } : { opacity: 0, scale: 0.86 }}
              transition={
                reducedMotion
                  ? { duration: 0.12 }
                  : { type: 'spring', stiffness: 340, damping: 30 }
              }
              aria-expanded={archiveDrawerOpen}
              title={archivedCapsuleTitle}
              onClick={() => {
                const nextOpen = !archiveDrawerOpen;
                setArchiveDrawerOpen(nextOpen);
                setHoveredForkCkptId(null);
                setPostScrubArchive(null);
                if (nextOpen) {
                  setSelectedRollbackId(null);
                  onPreviewChange(null);
                }
              }}
            >
              <span>{archivedCapsuleLabel}</span>
            </motion.button>
          ) : null}
        </AnimatePresence>
        {onSaveCheckpoint ? (
          <button
            type="button"
            className="tg-icon-btn tg-timeline-save-btn"
            disabled={savingCheckpoint || rollingBack || !canSaveCheckpoint}
            title="保存当前思考检查点（⌘/Ctrl+Shift+S）"
            aria-label="保存思考检查点"
            onClick={onSaveCheckpoint}
          >
            {savingCheckpoint ? '打点…' : '+ 打点'}
          </button>
        ) : null}
      </div>

      {/* 1) 按住拖动刻度箭头时：实时显示游标位置、将归档/恢复步数与松手弹性吸附提示 */}
      <AnimatePresence>
        {isScrubbing && scrubTargetCkpt ? (
          <motion.div
            key="scrub-live-bar"
            className="tg-rollback-bar tg-scrub-live-bar"
            initial={reducedMotion ? { opacity: 0 } : { opacity: 0, y: -4 }}
            animate={{ opacity: 1, y: 0 }}
            exit={reducedMotion ? { opacity: 0 } : { opacity: 0, y: -4 }}
            transition={{ duration: 0.1, ease: 'easeOut' }}
          >
            <div className="tg-rollback-summary">
              {scrubArchiveSteps > 0 ? (
                <>
                  <div className="tg-rollback-head">
                    <strong>
                      箭头指向 #{scrubTargetIndex + 1}（保留 {getCheckpointNodeCount(scrubTargetCkpt)} 张卡片
                      {cardsToFold > 0 ? ` · 收拢 ${cardsToFold} 张` : ''}）
                    </strong>
                    <span className="tg-archive-preview-pill">
                      松手归档 {scrubArchiveSteps} 步
                    </span>
                  </div>
                  <span>
                    画布与正文正在实时预演该步快照
                    {hasUnsavedNonEmptyDraft ? '（未打点草稿将自动存为末端归档步防丢）' : ''}
                    ；松手自动吸附并归档，按 Esc 取消
                  </span>
                </>
              ) : scrubRestoreSteps > 0 ? (
                <>
                  <div className="tg-rollback-head">
                    <strong>
                      箭头指向 #{scrubTargetIndex + 1}（展开至 {getCheckpointNodeCount(scrubTargetCkpt)} 张卡片）
                    </strong>
                    <span className="tg-archive-preview-pill is-restore">
                      松手恢复 {scrubRestoreSteps} 步
                    </span>
                  </div>
                  <span>松手吸附后即可将右侧已归档的 {scrubRestoreSteps} 步重新展开为当前活跃主线</span>
                </>
              ) : (
                <>
                  <div className="tg-rollback-head">
                    <strong>当前指向 #{activeChain.length}（松手弹性吸附回当前节点）</strong>
                  </div>
                  <span>继续向左拉动刻度箭头可实时回退归档，向右拉动虚线节点可恢复</span>
                </>
              )}
            </div>
          </motion.div>
        ) : null}
      </AnimatePresence>

      {/* 2) 悬停或点击圆点时：独立浮层展示回退预览与折叠步数徽标，零挤压上方圆点坐标 */}
      <AnimatePresence>
        {showRollbackBar && inspectingCkpt ? (
          <motion.div
            key="rollback-bar"
            className="tg-rollback-bar"
            initial={reducedMotion ? { opacity: 0 } : { opacity: 0, y: -4 }}
            animate={{ opacity: 1, y: 0 }}
            exit={reducedMotion ? { opacity: 0 } : { opacity: 0, y: -4 }}
            transition={{ duration: 0.14, ease: 'easeOut' }}
          >
            <div className="tg-rollback-summary">
              {canRestoreHead ? (
                <>
                  <div className="tg-rollback-head">
                    <strong>
                      找回检查点 #{inspectingActiveIndex + 1}（恢复 {getCheckpointNodeCount(inspectingCkpt)} 张卡片与对应正文）
                    </strong>
                  </div>
                  <span>当前正文已删改，可一键回退恢复该检查点状态</span>
                </>
              ) : stepsToRestoreFromGhost > 0 ? (
                <>
                  <div className="tg-rollback-head">
                    <strong>
                      预览待恢复步 #{inspectingGhostIndex + 1}（恢复至 {getCheckpointNodeCount(inspectingCkpt)} 张卡片）
                    </strong>
                    <span className="tg-archive-preview-pill is-restore">
                      可恢复 {stepsToRestoreFromGhost} 步
                    </span>
                  </div>
                  <span>未写出新分叉前，向右拉动下方刻度箭头或直接点击此圆点即可恢复进度</span>
                </>
              ) : (
                <>
                  <div className="tg-rollback-head">
                    <strong>
                      预览 #{inspectingActiveIndex + 1}（保留 {getCheckpointNodeCount(inspectingCkpt)} 张卡片
                      {cardsToFold > 0 ? ` · 收拢 ${cardsToFold} 张` : ''}）
                    </strong>
                    {stepsToArchive > 0 ? (
                      <span className="tg-archive-preview-pill">
                        将折叠 {stepsToArchive} 步
                      </span>
                    ) : null}
                  </div>
                  <span>
                    可拉动下方刻度箭头实时归档，或点击圆点回退分叉
                    {rollbackOptionContrast
                      ? ` · 填写放弃原因后，将自动暂存「${rollbackOptionContrast.issueLabel.slice(0, 14)}」的方案对比样本`
                      : ''}
                  </span>
                </>
              )}
            </div>
            {selectedRollbackId ? (
              <div className="tg-rollback-controls">
                {!canRestoreHead && stepsToArchive > 0 ? (
                  <input
                    type="text"
                    className="tg-rollback-note"
                    aria-label="放弃这条思路的原因（可选）"
                    placeholder="放弃原因（可选）…"
                    maxLength={120}
                    value={archiveNote}
                    onChange={(e) => setArchiveNote(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' && !isImeKeyEvent(e)) {
                        e.preventDefault();
                        void handleConfirmRollback();
                      }
                    }}
                  />
                ) : null}
                {onCompareCheckpoint && !canRestoreHead ? (
                  <button
                    type="button"
                    className={`tg-archived-compare-btn${compareTargetCkptId === inspectingCkpt.ckpt_id ? ' is-active' : ''}`}
                    onClick={() => {
                      onCompareCheckpoint(inspectingCkpt.ckpt_id);
                      setSelectedRollbackId(null);
                      onPreviewChange(null);
                    }}
                  >
                    {compareTargetCkptId === inspectingCkpt.ckpt_id ? '退出对比' : '⇄ 画布对比'}
                  </button>
                ) : null}
                <button
                  type="button"
                  className="tg-rollback-confirm"
                  disabled={rollingBack}
                  onClick={() => void handleConfirmRollback()}
                >
                  {rollingBack
                    ? '回退中…'
                    : canRestoreHead
                      ? '恢复此检查点'
                      : '回退并分叉'}
                </button>
                <button
                  type="button"
                  className="tg-rollback-cancel"
                  onClick={() => {
                    setSelectedRollbackId(null);
                    onPreviewChange(null);
                  }}
                >
                  取消
                </button>
              </div>
            ) : (
              <span className="tg-rollback-tip">
                {canRestoreHead
                  ? '点击圆点一键恢复该检查点'
                  : stepsToRestoreFromGhost > 0
                    ? '向右拉动下方箭头或点击此圆点恢复'
                    : '拉动下方刻度箭头实时归档，或点击圆点填写备注后回退'}
              </span>
            )}
          </motion.div>
        ) : null}
      </AnimatePresence>

      {/* 3) 拖动松手完成归档后：轻量非阻塞条支持可选补填放弃原因或提示可向右拉回 */}
      <AnimatePresence>
        {!isScrubbing && !showRollbackBar && !archiveDrawerOpen && postScrubArchive ? (
          <motion.div
            key="post-scrub-bar"
            className="tg-rollback-bar tg-post-scrub-bar"
            initial={reducedMotion ? { opacity: 0 } : { opacity: 0, y: -4 }}
            animate={{ opacity: 1, y: 0 }}
            exit={reducedMotion ? { opacity: 0 } : { opacity: 0, y: -4 }}
            transition={{ duration: 0.14, ease: 'easeOut' }}
            onMouseEnter={() => {
              if (!selectedRollbackId) onPreviewChange(null);
            }}
          >
            <div className="tg-rollback-summary">
              <div className="tg-rollback-head">
                <strong>
                  已回退至 #{postScrubArchive.targetStep}（后续 {postScrubArchive.archivedSteps} 步已归档）
                </strong>
                <button
                  type="button"
                  className="tg-icon-btn"
                  onClick={() => {
                    setPostScrubArchive(null);
                    setPostScrubNote('');
                  }}
                >
                  收起
                </button>
              </div>
              <span>未写出新分叉前可随时向右拉动刻度箭头恢复；继续输入正文将从此处开辟新分叉</span>
            </div>
            <div className="tg-rollback-controls">
              <input
                type="text"
                className="tg-rollback-note"
                aria-label="补填放弃刚才思路的原因（可选）"
                placeholder="补填原因（可选）…"
                maxLength={120}
                value={postScrubNote}
                onChange={(e) => setPostScrubNote(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !isImeKeyEvent(e)) {
                    e.preventDefault();
                    void handleSavePostScrubNote();
                  }
                }}
              />
              <button
                type="button"
                className="tg-rollback-confirm"
                disabled={rollingBack || !postScrubNote.trim()}
                onClick={() => void handleSavePostScrubNote()}
              >
                保存备注
              </button>
            </div>
          </motion.div>
        ) : null}
      </AnimatePresence>

      {/* 4) 已归档分支对比只读抽屉：清晰区分各分支的分叉来源、核心差异与回切影响 */}
      <AnimatePresence>
        {archiveDrawerOpen && archivedGroups.length > 0 ? (
          <motion.div
            key="archived-branches-drawer"
            className="tg-archived-drawer"
            initial={reducedMotion ? { opacity: 0 } : { opacity: 0, y: -4 }}
            animate={{ opacity: 1, y: 0 }}
            exit={reducedMotion ? { opacity: 0 } : { opacity: 0, y: -4 }}
            transition={{ duration: 0.15, ease: 'easeOut' }}
            role="region"
            aria-label="已归档分支只读视图"
          >
            <div className="tg-archived-drawer-head">
              <div className="tg-archived-drawer-title">
                <strong>
                  已归档分支（共 {archivedGroups.length} 条 · 只读）
                </strong>
                <span>
                  回退时保留的历史思路，不参与当前推理；切回任一步会将当前主线自动归档保留
                </span>
              </div>
              <div className="tg-archived-drawer-controls">
                <SegmentedPill
                  options={ARCHIVE_VIEW_OPTIONS}
                  value={archiveDrawerView}
                  onChange={(next) => {
                    setArchiveDrawerView(next);
                    setHoveredForkCkptId(null);
                    if (!selectedRollbackId) onPreviewChange(null);
                  }}
                  ariaLabel="归档分支展示视图"
                  layoutId="tg-archive-view-pill"
                  size="sm"
                />
                <button
                  type="button"
                  className="tg-icon-btn"
                  onClick={() => {
                    setArchiveDrawerOpen(false);
                    setHoveredForkCkptId(null);
                    onPreviewChange(null);
                  }}
                >
                  收起
                </button>
              </div>
            </div>

            {archiveDrawerView === 'graph' ? (
              <CheckpointBranchGraph
                checkpoints={checkpoints}
                activeChain={activeChain}
                archivedGroups={archivedGroups}
                byId={byId}
                rollingBack={rollingBack}
                reducedMotion={reducedMotion}
                compareTargetCkptId={compareTargetCkptId}
                onPreviewChange={(ckptId) => {
                  if (!selectedRollbackId) onPreviewChange(ckptId);
                }}
                onHoverForkChange={setHoveredForkCkptId}
                onRestoreCheckpoint={(ckptId) => {
                  void handleRestoreArchived(ckptId);
                }}
                onCompareCheckpoint={
                  onCompareCheckpoint
                    ? (ckptId) => {
                        onCompareCheckpoint(ckptId);
                        setArchiveDrawerOpen(false);
                        setHoveredForkCkptId(null);
                        onPreviewChange(null);
                      }
                    : undefined
                }
              />
            ) : (
            <div className="tg-archived-groups-wrap">
            <div
              ref={archivedGroupsRef}
              className="tg-archived-groups"
              data-overflow-top={archivedScrollEdges.hasTopOverflow ? 'true' : 'false'}
              data-overflow-bottom={archivedScrollEdges.hasBottomOverflow ? 'true' : 'false'}
              onScroll={syncArchivedScrollEdges}
            >
              {archivedGroups.map((group, groupIdx) => {
                const singleStep = group.steps.length === 1 ? group.steps[0] : null;
                const tipCkpt = group.items[group.items.length - 1];
                const isForkActive =
                  Boolean(group.activeForkCkptId) &&
                  hoveredForkCkptId === group.activeForkCkptId;

                return (
                  <article
                    key={group.branchKey}
                    className={`tg-archived-branch-card${isForkActive ? ' is-highlighted' : ''}`}
                    onMouseEnter={() => {
                      setHoveredForkCkptId(group.activeForkCkptId);
                      if (!selectedRollbackId && tipCkpt) {
                        onPreviewChange(tipCkpt.ckpt_id);
                      }
                    }}
                    onMouseLeave={() => {
                      setHoveredForkCkptId(null);
                      if (!selectedRollbackId) {
                        onPreviewChange(null);
                      }
                    }}
                  >
                    <div className="tg-archived-branch-head">
                      <span
                        className={`tg-archived-fork-badge${group.isAfterHead ? ' is-after-head' : ''}`}
                      >
                        {group.isAfterHead ? '↳' : '⑂'} {group.forkRelationLabel}
                      </span>
                      <span className="tg-archived-branch-meta">
                        分支 #{archivedGroups.length - groupIdx}
                        {group.createdAtRangeLabel ? ` · ${group.createdAtRangeLabel}` : ''}
                        {` · ${singleStep ? singleStep.delta.triggerLabel : `共 ${group.steps.length} 步`}`}
                      </span>
                      {singleStep ? (
                        <div className="tg-archived-action-group">
                          {onCompareCheckpoint ? (
                            <button
                              type="button"
                              className={`tg-archived-compare-btn${compareTargetCkptId === singleStep.ckpt.ckpt_id ? ' is-active' : ''}`}
                              onClick={() => {
                                onCompareCheckpoint(singleStep.ckpt.ckpt_id);
                                setArchiveDrawerOpen(false);
                                setHoveredForkCkptId(null);
                                onPreviewChange(null);
                              }}
                            >
                              {compareTargetCkptId === singleStep.ckpt.ckpt_id ? '退出对比' : '⇄ 画布对比'}
                            </button>
                          ) : null}
                          <button
                            type="button"
                            className="tg-archived-restore-btn"
                            disabled={rollingBack}
                            onClick={() => void handleRestoreArchived(singleStep.ckpt.ckpt_id)}
                          >
                            切回此步
                          </button>
                        </div>
                      ) : tipCkpt && onCompareCheckpoint ? (
                        <button
                          type="button"
                          className={`tg-archived-compare-btn${compareTargetCkptId === tipCkpt.ckpt_id ? ' is-active' : ''}`}
                          onClick={() => {
                            onCompareCheckpoint(tipCkpt.ckpt_id);
                            setArchiveDrawerOpen(false);
                            setHoveredForkCkptId(null);
                            onPreviewChange(null);
                          }}
                        >
                          {compareTargetCkptId === tipCkpt.ckpt_id ? '退出对比' : '⇄ 对比分支末端'}
                        </button>
                      ) : null}
                    </div>

                    {group.headline !== group.latestNote ? (
                      <strong className="tg-archived-branch-headline">
                        {group.headline}
                      </strong>
                    ) : null}

                    {group.latestNote ? (
                      <p className="tg-archived-note">放弃原因：{group.latestNote}</p>
                    ) : null}

                    {singleStep ? (
                      <div className="tg-archived-single-body">
                        {renderDeltaBadges(singleStep.delta)}
                        <p className="tg-archived-snippet">
                          {renderDeltaBodyLine(singleStep.delta, group.activeForkStep)}
                        </p>
                      </div>
                    ) : (
                      <ul className="tg-archived-list">
                        {group.steps.map((step) => (
                          <li
                            key={step.ckpt.ckpt_id}
                            onMouseEnter={(e) => {
                              e.stopPropagation();
                              setHoveredForkCkptId(group.activeForkCkptId);
                              if (!selectedRollbackId) {
                                onPreviewChange(step.ckpt.ckpt_id);
                              }
                            }}
                          >
                            <div className="tg-archived-item-meta">
                              <span>第 {step.stepNumber} 步</span>
                              <span>{formatCheckpointTime(step.ckpt.created_at)}</span>
                              <span>{step.delta.triggerLabel}</span>
                              <span>共 {getCheckpointNodeCount(step.ckpt)} 张卡</span>
                              <div className="tg-archived-action-group">
                                {onCompareCheckpoint ? (
                                  <button
                                    type="button"
                                    className={`tg-archived-compare-btn${compareTargetCkptId === step.ckpt.ckpt_id ? ' is-active' : ''}`}
                                    onClick={() => {
                                      onCompareCheckpoint(step.ckpt.ckpt_id);
                                      setArchiveDrawerOpen(false);
                                      setHoveredForkCkptId(null);
                                      onPreviewChange(null);
                                    }}
                                  >
                                    {compareTargetCkptId === step.ckpt.ckpt_id ? '退出对比' : '⇄ 对比'}
                                  </button>
                                ) : null}
                                <button
                                  type="button"
                                  className="tg-archived-restore-btn"
                                  disabled={rollingBack}
                                  onClick={() => void handleRestoreArchived(step.ckpt.ckpt_id)}
                                >
                                  切回此步
                                </button>
                              </div>
                            </div>
                            {renderDeltaBadges(step.delta)}
                            <p className="tg-archived-snippet">
                              {renderDeltaBodyLine(
                                step.delta,
                                step.stepNumber === 1 ? group.activeForkStep : null,
                              )}
                            </p>
                          </li>
                        ))}
                      </ul>
                    )}
                  </article>
                );
              })}
            </div>
            {archivedScrollEdges.hasBottomOverflow ? (
              <span className="tg-archived-scroll-hint" aria-hidden="true">
                ↓ 滚动查看更多
              </span>
            ) : null}
            </div>
            )}
          </motion.div>
        ) : null}
      </AnimatePresence>
    </div>
  );
}
