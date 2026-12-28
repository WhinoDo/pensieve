import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type FormEvent,
  type RefObject,
} from 'react';
import { AnimatePresence, motion } from 'motion/react';
import { getCardDisplayMeta, normalizeLatexInput, type CardKind, type Point2D, type ThinkingNode } from './types.ts';
import { FormulaRenderer } from './FormulaRenderer.tsx';
import { playUiSound, playWheelHoverSound } from '../../ui/sound.ts';
import {
  ARROW_KEY_ANGLE_DEG,
  clampWheelAnchor,
  computeSubSliceAngles,
  computeTwoTierWheelHit,
  computeWheelSafeBand,
  computeWheelSector,
  formatWheelMenuAriaLabel,
  pickSectorByArrow,
  rimArcPath,
  roundedWedgePath,
  WHEEL_DEADZONE_R,
  WHEEL_HALF_GAP_2_PX,
  WHEEL_HALF_GAP_PX,
  WHEEL_R2_IN,
  WHEEL_R2_LABEL,
  WHEEL_R2_OUT,
  WHEEL_RC2_IN,
  WHEEL_RC2_OUT,
  WHEEL_RC_IN,
  WHEEL_RC_OUT,
  WHEEL_R_IN,
  WHEEL_R_LABEL,
  WHEEL_R_OUT,
  WHEEL_SVG_CENTER,
} from './wheelGeometry.ts';

export type WheelTriggerMode = 'drag' | 'sticky';
export type WheelActionId = 'diverge' | 'reference' | 'add_node' | 'inspect' | 'delete_node';
export type WheelSubActionId =
  | 'delete_only'
  | 'delete_branch'
  | 'diverge_drill'
  | 'diverge_challenge'
  | 'diverge_action'
  | 'diverge_explore'
  | 'diverge_ask'
  | 'add_fact'
  | 'add_conclusion'
  | 'add_formula'
  | 'add_issue'
  | 'add_action'
  | 'add_option'
  | 'add_pro'
  | 'add_con'
  | 'ref_attach'
  | 'ref_open'
  | 'inspect_collapse'
  | 'inspect_pin'
  | 'inspect_open_ref'
  | 'inspect_prefer_option'
  | 'inspect_weigh_issue'
  | 'inspect_insert_body';

export type WheelInnerBehavior = 'direct' | 'default_or_sub' | 'require_sub';

export interface WheelSubActionDescriptor {
  id: WheelSubActionId;
  label: string;
  caption?: string;
  shortHint: string;
  effectDesc?: string;
  icon: string;
  colorVar: string;
  disabled?: boolean;
}

export interface WheelActionDescriptor {
  id: WheelActionId;
  label: string;
  shortHint: string;
  effectDesc?: string;
  icon: string;
  angleDeg: number;
  colorVar: string;
  disabled?: boolean;
  innerBehavior?: WheelInnerBehavior;
  children?: readonly WheelSubActionDescriptor[];
}

export interface WheelPreviewSelection {
  nodeId: string;
  actionId: WheelActionId;
  subActionId: WheelSubActionId | null;
}

export interface WheelOpenRequest {
  node: ThinkingNode;
  clientX: number;
  clientY: number;
  mode: WheelTriggerMode;
  nonce: number;
}

export interface ManualNodeDraft {
  parentNode: ThinkingNode | null;
  anchorX: number;
  anchorY: number;
  initialKind?: CardKind;
}

export interface ManualAddNodeInput {
  parentNodeId: string | null;
  label: string;
  kind: CardKind;
  note?: string;
  latex?: string;
}

// 「稳固缓冲」二阶阻尼弹簧常量（阻尼比 ζ ≈ 0.89，过冲 ≈ 1.6%，刚性同步展开无晃动）
const DISC_OPEN_K = 480;
const DISC_OPEN_C = 38;
const DISC_MASS = 0.9;
const DISC_CLOSE_K = 620;
const DISC_CLOSE_C = 48;
const FOCUS_K = 520;
const FOCUS_C = 40;
const FOCUS_MASS = 0.88;

interface WheelEffectPillItem {
  uid: number;
  pillKey: string;
  icon: string;
  title: string;
  desc: string;
  colorVar: string;
  isDanger: boolean;
}

const MAX_EFFECT_STACK = 3;
const EFFECT_STACK_SETTLE_MS = 950;
const EFFECT_STACK_DEPTH_Y = [0, -11, -20] as const;
const EFFECT_STACK_DEPTH_SCALE = [1, 0.945, 0.89] as const;
const EFFECT_STACK_DEPTH_OPACITY = [1, 0.62, 0.3] as const;

interface ScalarSpring {
  x: number;
  vx: number;
}

interface SliceSpringGroup {
  scale: ScalarSpring;
  popShift: ScalarSpring;
  opacity: ScalarSpring;
}

function makeSliceSpringGroup(): SliceSpringGroup {
  return {
    scale: { x: 1, vx: 0 },
    popShift: { x: 0, vx: 0 },
    opacity: { x: 1, vx: 0 },
  };
}

function stepSpring(
  state: ScalarSpring,
  target: number,
  k: number,
  c: number,
  m: number,
  dt: number,
  reducedMotion: boolean,
): void {
  if (reducedMotion) {
    state.x = target;
    state.vx = 0;
    return;
  }
  const force = -k * (state.x - target) - c * state.vx;
  const acc = force / m;
  state.vx += acc * dt;
  state.x += state.vx * dt;
}

export {
  clampWheelAnchor,
  computeSubSliceAngles,
  computeTwoTierWheelHit,
  computeWheelSector,
  rimArcPath,
  roundedWedgePath,
};

export interface NodeActionWheelProps {
  containerRef: RefObject<HTMLElement | null>;
  request: WheelOpenRequest | null;
  actions: readonly WheelActionDescriptor[];
  reducedMotion: boolean;
  onActiveStateChange?: (open: boolean, targetNodeId: string | null) => void;
  onPreviewChange?: (preview: WheelPreviewSelection | null) => void;
  onTriggerAction: (
    actionId: WheelActionId,
    node: ThinkingNode,
    anchor: Point2D,
    subActionId?: WheelSubActionId,
  ) => void;
}

export function NodeActionWheel({
  containerRef,
  request,
  actions,
  reducedMotion,
  onActiveStateChange,
  onPreviewChange,
  onTriggerAction,
}: NodeActionWheelProps) {
  const rootRef = useRef<HTMLDivElement>(null);
  const plateRef = useRef<HTMLDivElement>(null);
  const bridgeSvgRef = useRef<SVGSVGElement>(null);
  const hubRef = useRef<HTMLButtonElement>(null);
  const pointerDotRef = useRef<HTMLDivElement>(null);
  const sliceLayerRefs = useRef<(HTMLDivElement | null)[]>([]);
  const subLayerRefs = useRef<(HTMLDivElement | null)[]>([]);

  const [isVisible, setIsVisible] = useState(false);
  const [isWheelOpen, setIsWheelOpen] = useState(false);
  const [isStickyUI, setIsStickyUI] = useState(false);
  const [activeIndex, setActiveIndex] = useState(-1);
  const [activeSubIndex, setActiveSubIndex] = useState(-1);
  const [expandedParentIndex, setExpandedParentIndex] = useState(-1);
  const [isRing2Locked, setIsRing2Locked] = useState(false);
  const [effectStageTop, setEffectStageTop] = useState<number | null>(null);
  const [effectStageBottom, setEffectStageBottom] = useState(false);
  const [effectPillStack, setEffectPillStack] = useState<WheelEffectPillItem[]>([]);
  const effectPillUidRef = useRef(0);
  const focusRafRef = useRef<number>(0);
  const lastFocusedBeforeOpenRef = useRef<HTMLElement | null>(null);

  const actionsRef = useRef(actions);
  actionsRef.current = actions;
  const onTriggerRef = useRef(onTriggerAction);
  onTriggerRef.current = onTriggerAction;
  const onStateRef = useRef(onActiveStateChange);
  onStateRef.current = onActiveStateChange;
  const onPreviewRef = useRef(onPreviewChange);
  onPreviewRef.current = onPreviewChange;
  const reducedRef = useRef(reducedMotion);
  reducedRef.current = reducedMotion;

  const runtimeRef = useRef<{
    open: boolean;
    closing: boolean;
    sticky: boolean;
    mode: WheelTriggerMode;
    node: ThinkingNode | null;
    anchorX: number;
    anchorY: number;
    pointerX: number;
    pointerY: number;
    openedAt: number;
    activeIndex: number;
    activeSubIndex: number;
    expandedParentIndex: number;
    subRingOpen: boolean;
    ring2Locked: boolean;
    committingIndex: number;
    committingSubIndex: number;
    suppressClickUntil: number;
    rafId: number;
    lastFrameAt: number;
    discBloom: ScalarSpring;
    discOpacity: ScalarSpring;
    subRingBloom: ScalarSpring;
    subRingOpacity: ScalarSpring;
    slices: SliceSpringGroup[];
    subSlices: SliceSpringGroup[];
    subAngles: number[];
  }>({
    open: false,
    closing: false,
    sticky: false,
    mode: 'drag',
    node: null,
    anchorX: 0,
    anchorY: 0,
    pointerX: 0,
    pointerY: 0,
    openedAt: 0,
    activeIndex: -1,
    activeSubIndex: -1,
    expandedParentIndex: -1,
    subRingOpen: false,
    ring2Locked: false,
    committingIndex: -1,
    committingSubIndex: -1,
    suppressClickUntil: 0,
    rafId: 0,
    lastFrameAt: 0,
    discBloom: { x: 0.56, vx: 0 },
    discOpacity: { x: 0, vx: 0 },
    subRingBloom: { x: 0.84, vx: 0 },
    subRingOpacity: { x: 0, vx: 0 },
    slices: Array.from({ length: 6 }, makeSliceSpringGroup),
    subSlices: Array.from({ length: 4 }, makeSliceSpringGroup),
    subAngles: [],
  });

  const emitPreview = useCallback((pIdx: number, sIdx: number) => {
    const rt = runtimeRef.current;
    if (!rt.open || !rt.node || pIdx < 0) {
      onPreviewRef.current?.(null);
      return;
    }
    const act = actionsRef.current[pIdx];
    if (!act) {
      onPreviewRef.current?.(null);
      return;
    }
    const sub = sIdx >= 0 && act.children ? act.children[sIdx] : undefined;
    onPreviewRef.current?.({
      nodeId: rt.node.id,
      actionId: act.id,
      subActionId: sub?.id ?? null,
    });
  }, []);

  const syncSelection = useCallback(
    (nextPrimaryIdx: number, nextSubIdx: number, nextLocked: boolean) => {
      const rt = runtimeRef.current;
      const acts = actionsRef.current;
      const nextAct = nextPrimaryIdx >= 0 ? acts[nextPrimaryIdx] : undefined;
      const hasSubs = Boolean(nextAct && !nextAct.disabled && nextAct.children && nextAct.children.length > 0);
      const nextExpanded = hasSubs ? nextPrimaryIdx : -1;

      const changed =
        rt.activeIndex !== nextPrimaryIdx ||
        rt.activeSubIndex !== nextSubIdx ||
        rt.ring2Locked !== nextLocked ||
        rt.subRingOpen !== hasSubs ||
        (hasSubs && rt.expandedParentIndex !== nextExpanded);

      if (!changed) return;

      if (hasSubs && rt.expandedParentIndex !== nextExpanded && nextAct?.children) {
        rt.expandedParentIndex = nextExpanded;
        rt.subRingBloom.x = reducedRef.current ? 1 : 0.84;
        rt.subRingBloom.vx = 0;
        rt.subRingOpacity.x = reducedRef.current ? 1 : 0;
        rt.subRingOpacity.vx = 0;
        for (const ss of rt.subSlices) {
          ss.scale.x = 1;
          ss.scale.vx = 0;
          ss.popShift.x = 0;
          ss.popShift.vx = 0;
          ss.opacity.x = 1;
          ss.opacity.vx = 0;
        }
        rt.subAngles = computeSubSliceAngles(nextAct.angleDeg, nextAct.children.length).map(
          (g) => g.angleDeg,
        );
        setExpandedParentIndex(nextExpanded);
      }

      const resolvedNextSub = hasSubs ? nextSubIdx : -1;
      if (
        rt.open &&
        nextPrimaryIdx >= 0 &&
        (rt.activeIndex !== nextPrimaryIdx || rt.activeSubIndex !== resolvedNextSub)
      ) {
        const isDanger = nextAct?.id === 'delete_node';
        const toneIdx = resolvedNextSub >= 0 ? nextPrimaryIdx + resolvedNextSub + 1 : nextPrimaryIdx;
        playWheelHoverSound(toneIdx, isDanger);
      }

      rt.activeIndex = nextPrimaryIdx;
      rt.activeSubIndex = resolvedNextSub;
      rt.ring2Locked = hasSubs ? nextLocked : false;
      rt.subRingOpen = hasSubs;

      setActiveIndex(rt.activeIndex);
      setActiveSubIndex(rt.activeSubIndex);
      setIsRing2Locked(rt.ring2Locked);
      emitPreview(rt.activeIndex, rt.activeSubIndex);
    },
    [emitPreview],
  );

  const ensurePhysicsLoop = useCallback(() => {
    const rt = runtimeRef.current;
    if (rt.rafId) return;
    rt.lastFrameAt = performance.now();

    const tick = (now: number) => {
      const rawDt = Math.min(0.032, Math.max(0.001, (now - rt.lastFrameAt) / 1000));
      rt.lastFrameAt = now;
      const subDt = rawDt / 2;
      const reduced = reducedRef.current;
      const acts = actionsRef.current;

      const dx = rt.pointerX - rt.anchorX;
      const dy = rt.pointerY - rt.anchorY;
      const dist = Math.hypot(dx, dy);
      const ux = dist > 0.5 ? dx / dist : 0;
      const uy = dist > 0.5 ? dy / dist : 0;

      const discTargetScale = rt.open ? 1 : 0.74;
      const discTargetOpacity = rt.open ? 1 : 0;
      const subTargetScale = rt.open && rt.subRingOpen ? 1 : 0.84;
      const subTargetOpacity = rt.open && rt.subRingOpen ? 1 : 0;

      for (let step = 0; step < 2; step += 1) {
        const openCloseK = rt.open ? DISC_OPEN_K : DISC_CLOSE_K;
        const openCloseC = rt.open ? DISC_OPEN_C : DISC_CLOSE_C;
        stepSpring(rt.discBloom, discTargetScale, openCloseK, openCloseC, DISC_MASS, subDt, reduced);
        stepSpring(rt.discOpacity, discTargetOpacity, 520, 44, 0.9, subDt, reduced);
        stepSpring(rt.subRingBloom, subTargetScale, 500, 38, 0.88, subDt, reduced);
        stepSpring(rt.subRingOpacity, subTargetOpacity, 560, 44, 0.88, subDt, reduced);

        const hasSelection = rt.activeIndex >= 0;
        const inSubRing = rt.activeSubIndex >= 0;
        for (let i = 0; i < acts.length; i += 1) {
          const sl = rt.slices[i];
          if (!sl) continue;
          const isSelected = rt.activeIndex === i;
          const isCommitting = rt.closing && rt.committingIndex === i && rt.committingSubIndex < 0;
          const hasSub = Boolean(acts[i]?.children && acts[i]!.children!.length > 0);

          const targetScale = !rt.open
            ? isCommitting
              ? 1.09
              : 0.96
            : isSelected
              ? inSubRing
                ? 1.015
                : 1.055
              : hasSelection
                ? 0.986
                : 1.0;

          const targetPop = !rt.open
            ? isCommitting
              ? 5.5
              : 0
            : isSelected
              ? hasSub
                ? 1.8
                : 3.2
              : 0;

          const targetOpacity = isSelected ? 1.0 : inSubRing ? 0.34 : hasSelection ? 0.56 : 1.0;

          stepSpring(sl.scale, targetScale, FOCUS_K, FOCUS_C, FOCUS_MASS, subDt, reduced);
          stepSpring(sl.popShift, targetPop, FOCUS_K, FOCUS_C, FOCUS_MASS, subDt, reduced);
          stepSpring(sl.opacity, targetOpacity, 460, 40, 0.9, subDt, reduced);
        }

        const subCount = rt.subAngles.length;
        const hasSubSelection = rt.activeSubIndex >= 0;
        for (let k = 0; k < subCount; k += 1) {
          const ss = rt.subSlices[k];
          if (!ss) continue;
          const isSubSelected = rt.activeSubIndex === k;
          const isSubCommitting = rt.closing && rt.committingSubIndex === k;
          const targetScale = !rt.open
            ? isSubCommitting
              ? 1.08
              : 0.95
            : isSubSelected
              ? 1.045
              : hasSubSelection
                ? 0.99
                : 1.0;
          const targetPop = !rt.open
            ? isSubCommitting
              ? 6.0
              : 0
            : isSubSelected
              ? 4.2
              : 0;
          const targetOpacity = isSubSelected ? 1.0 : hasSubSelection ? 0.52 : 0.96;

          stepSpring(ss.scale, targetScale, FOCUS_K, FOCUS_C, FOCUS_MASS, subDt, reduced);
          stepSpring(ss.popShift, targetPop, FOCUS_K, FOCUS_C, FOCUS_MASS, subDt, reduced);
          stepSpring(ss.opacity, targetOpacity, 480, 40, 0.9, subDt, reduced);
        }
      }

      const masterScale = Math.max(0.1, rt.discBloom.x);
      const masterOpacity = Math.max(0, Math.min(1, rt.discOpacity.x));

      if (hubRef.current) {
        hubRef.current.style.transform = `scale(${masterScale.toFixed(3)})`;
        hubRef.current.style.opacity = masterOpacity.toFixed(3);
      }
      if (plateRef.current) {
        plateRef.current.style.transform = `scale(${masterScale.toFixed(3)})`;
        plateRef.current.style.opacity = masterOpacity.toFixed(3);
      }
      if (bridgeSvgRef.current) {
        bridgeSvgRef.current.style.transform = `scale(${masterScale.toFixed(3)})`;
        bridgeSvgRef.current.style.opacity = Math.max(
          0,
          Math.min(1, masterOpacity * rt.subRingOpacity.x),
        ).toFixed(3);
      }
      if (pointerDotRef.current) {
        if (rt.open && dist >= 8) {
          const dotR = 34 * masterScale;
          pointerDotRef.current.style.transform = `translate3d(${(ux * dotR).toFixed(1)}px,${(uy * dotR).toFixed(1)}px,0)`;
          pointerDotRef.current.style.opacity = masterOpacity.toFixed(3);
        } else {
          pointerDotRef.current.style.opacity = '0';
        }
      }

      for (let j = 0; j < acts.length; j += 1) {
        const layerEl = sliceLayerRefs.current[j];
        const sState = rt.slices[j];
        const actItem = acts[j];
        if (!layerEl || !sState || !actItem) continue;
        const rad = (actItem.angleDeg * Math.PI) / 180;
        const tx = Math.cos(rad) * sState.popShift.x;
        const ty = Math.sin(rad) * sState.popShift.x;
        const combinedScale = masterScale * sState.scale.x;
        const sliceOp = Math.max(0, Math.min(1, masterOpacity * sState.opacity.x));

        layerEl.style.transform = `translate3d(${tx.toFixed(2)}px,${ty.toFixed(2)}px,0) scale(${combinedScale.toFixed(3)})`;
        layerEl.style.opacity = sliceOp.toFixed(3);
      }

      const subMasterScale = masterScale * Math.max(0.1, rt.subRingBloom.x);
      const subMasterOpacity = Math.max(0, Math.min(1, masterOpacity * rt.subRingOpacity.x));
      for (let k = 0; k < rt.subAngles.length; k += 1) {
        const subEl = subLayerRefs.current[k];
        const ss = rt.subSlices[k];
        const angleDeg = rt.subAngles[k];
        if (!subEl || !ss || typeof angleDeg !== 'number') continue;
        const rad = (angleDeg * Math.PI) / 180;
        const tx = Math.cos(rad) * ss.popShift.x;
        const ty = Math.sin(rad) * ss.popShift.x;
        const combinedScale = subMasterScale * ss.scale.x;
        const sliceOp = Math.max(0, Math.min(1, subMasterOpacity * ss.opacity.x));

        subEl.style.transform = `translate3d(${tx.toFixed(2)}px,${ty.toFixed(2)}px,0) scale(${combinedScale.toFixed(3)})`;
        subEl.style.opacity = sliceOp.toFixed(3);
      }

      if (!rt.open && masterOpacity < 0.015 && Math.abs(rt.discOpacity.vx) < 0.02) {
        rt.closing = false;
        rt.committingIndex = -1;
        rt.committingSubIndex = -1;
        rt.expandedParentIndex = -1;
        rt.subRingOpen = false;
        rt.subAngles = [];
        rt.rafId = 0;
        if (rootRef.current) {
          rootRef.current.style.transform = 'translate3d(-9999px,-9999px,0)';
        }
        setExpandedParentIndex(-1);
        setIsVisible(false);
        return;
      }

      rt.rafId = requestAnimationFrame(tick);
    };

    rt.rafId = requestAnimationFrame(tick);
  }, []);

  const closeWheel = useCallback(
    (committingIdx = -1, committingSubIdx = -1, restoreFocus = false) => {
      if (focusRafRef.current) {
        cancelAnimationFrame(focusRafRef.current);
        focusRafRef.current = 0;
      }
      const rt = runtimeRef.current;
      if (!rt.open && !rt.closing) return;
      const shouldRestore = restoreFocus && committingIdx < 0 && rt.sticky;
      const prevTrigger = shouldRestore ? lastFocusedBeforeOpenRef.current : null;
      lastFocusedBeforeOpenRef.current = null;
      rt.open = false;
      rt.closing = true;
      rt.sticky = false;
      rt.ring2Locked = false;
      rt.subRingOpen = false;
      rt.committingIndex = committingIdx;
      rt.committingSubIndex = committingSubIdx;
      rt.activeIndex = -1;
      rt.activeSubIndex = -1;
      setIsWheelOpen(false);
      setIsStickyUI(false);
      setActiveIndex(-1);
      setActiveSubIndex(-1);
      setIsRing2Locked(false);
      onPreviewRef.current?.(null);
      onStateRef.current?.(false, null);
      ensurePhysicsLoop();
      if (prevTrigger) {
        requestAnimationFrame(() => {
          if (runtimeRef.current.open || !prevTrigger.isConnected) return;
          const active = document.activeElement;
          if (!active || active === document.body || rootRef.current?.contains(active)) {
            prevTrigger.focus({ preventScroll: true });
          }
        });
      }
    },
    [ensurePhysicsLoop],
  );

  const commitSector = useCallback(
    (primaryIdx: number, subIdx = -1) => {
      const rt = runtimeRef.current;
      const acts = actionsRef.current;
      const targetNode = rt.node;
      if (primaryIdx < 0 || primaryIdx >= acts.length || !targetNode) {
        closeWheel(-1, -1);
        return;
      }
      const chosen = acts[primaryIdx];
      if (!chosen || chosen.disabled) {
        closeWheel(-1, -1);
        return;
      }

      // 高危防误删停留：一级内环若配置 require_sub 且存在子项，松手或点击内环不直接执行，转为驻留展开外环等待二选一
      if (
        subIdx < 0 &&
        chosen.innerBehavior === 'require_sub' &&
        chosen.children &&
        chosen.children.length > 0
      ) {
        rt.mode = 'sticky';
        rt.sticky = true;
        setIsStickyUI(true);
        playUiSound('pill');
        syncSelection(primaryIdx, -1, false);
        if (!reducedRef.current) {
          rt.subRingBloom.vx = 2.8;
        }
        ensurePhysicsLoop();
        return;
      }

      const subChosen =
        subIdx >= 0 && chosen.children && subIdx < chosen.children.length
          ? chosen.children[subIdx]
          : undefined;
      if (subChosen?.disabled) {
        closeWheel(-1, -1);
        return;
      }

      const anchor: Point2D = { x: rt.anchorX, y: rt.anchorY };
      const delegatesOwnSound =
        chosen.id === 'delete_node' ||
        subChosen?.id === 'inspect_insert_body' ||
        subChosen?.id === 'inspect_prefer_option' ||
        subChosen?.id === 'inspect_pin';
      if (!delegatesOwnSound) {
        playUiSound('wheel_confirm');
      }
      closeWheel(primaryIdx, subChosen ? subIdx : -1);
      onTriggerRef.current(chosen.id, targetNode, anchor, subChosen?.id);
    },
    [closeWheel, ensurePhysicsLoop, syncSelection],
  );

  // 响应外部呼出请求
  useEffect(() => {
    if (!request) return;
    const container = containerRef.current;
    if (!container) return;

    const rect = container.getBoundingClientRect();
    const rawX = request.clientX - rect.left;
    const rawY = request.clientY - rect.top;
    const hasAnyOuter = actionsRef.current.some(
      (a) => !a.disabled && Boolean(a.children && a.children.length > 0),
    );
    const headerEl = container.querySelector<HTMLElement>('.tg-header');
    const headerRect = headerEl?.getBoundingClientRect();
    const headerBottom =
      headerRect && headerRect.height > 0 ? headerRect.bottom - rect.top : 0;
    const openBand = computeWheelSafeBand({
      containerWidth: rect.width,
      containerHeight: rect.height,
      headerBottomInContainer: headerBottom,
      hasOuterRing: hasAnyOuter,
    });
    const clamped = clampWheelAnchor(
      rawX,
      rawY,
      rect.width,
      rect.height,
      hasAnyOuter,
      openBand.topInset,
    );
    const resolvedBand = computeWheelSafeBand({
      containerWidth: rect.width,
      containerHeight: rect.height,
      headerBottomInContainer: headerBottom,
      hasOuterRing: hasAnyOuter,
      anchorY: clamped.y,
    });
    setEffectStageTop(resolvedBand.effectStageTop);
    setEffectStageBottom(resolvedBand.flipEffectBottom);

    const rt = runtimeRef.current;
    rt.open = true;
    playUiSound('wheel_open');
    rt.closing = false;
    rt.mode = request.mode;
    rt.sticky = request.mode === 'sticky';
    rt.node = request.node;
    rt.anchorX = clamped.x;
    rt.anchorY = clamped.y;
    rt.pointerX = rawX;
    rt.pointerY = rawY;
    rt.openedAt = performance.now();
    rt.activeIndex = -1;
    rt.activeSubIndex = -1;
    rt.expandedParentIndex = -1;
    rt.subRingOpen = false;
    rt.ring2Locked = false;
    rt.committingIndex = -1;
    rt.committingSubIndex = -1;
    rt.subAngles = [];
    rt.discBloom.x = reducedRef.current ? 1 : 0.56;
    rt.discBloom.vx = 0;
    rt.discOpacity.x = reducedRef.current ? 1 : 0.25;
    rt.discOpacity.vx = 0;
    rt.subRingBloom.x = reducedRef.current ? 1 : 0.84;
    rt.subRingBloom.vx = 0;
    rt.subRingOpacity.x = 0;
    rt.subRingOpacity.vx = 0;
    for (const sl of rt.slices) {
      sl.scale.x = 1;
      sl.scale.vx = 0;
      sl.popShift.x = 0;
      sl.popShift.vx = 0;
      sl.opacity.x = 1;
      sl.opacity.vx = 0;
    }

    if (rootRef.current) {
      rootRef.current.style.transform = `translate3d(${clamped.x.toFixed(1)}px,${clamped.y.toFixed(1)}px,0)`;
    }
    setExpandedParentIndex(-1);
    setActiveIndex(-1);
    setActiveSubIndex(-1);
    setIsRing2Locked(false);
    setIsVisible(true);
    setIsWheelOpen(true);
    setIsStickyUI(request.mode === 'sticky');

    const initHit = computeTwoTierWheelHit(
      rawX - clamped.x,
      rawY - clamped.y,
      actionsRef.current,
      { primaryIndex: -1, subIndex: -1, ring2Locked: false },
      request.mode === 'sticky',
    );
    syncSelection(initHit.primaryIndex, initHit.subIndex, initHit.ring2Locked);
    emitPreview(runtimeRef.current.activeIndex, runtimeRef.current.activeSubIndex);
    onStateRef.current?.(true, request.node.id);
    ensurePhysicsLoop();

    if (focusRafRef.current) {
      cancelAnimationFrame(focusRafRef.current);
      focusRafRef.current = 0;
    }
    if (request.mode === 'sticky') {
      const activeEl = document.activeElement;
      if (activeEl instanceof HTMLElement && !rootRef.current?.contains(activeEl)) {
        lastFocusedBeforeOpenRef.current = activeEl;
      } else {
        lastFocusedBeforeOpenRef.current = null;
      }
      focusRafRef.current = requestAnimationFrame(() => {
        focusRafRef.current = 0;
        if (runtimeRef.current.open && runtimeRef.current.sticky) {
          hubRef.current?.focus({ preventScroll: true });
        }
      });
    } else {
      lastFocusedBeforeOpenRef.current = null;
    }
  }, [request, containerRef, emitPreview, ensurePhysicsLoop, syncSelection]);

  // 全局指针与键盘追踪（capture 隔离 React Flow d3-drag，滑动轮盘时底层卡片纹丝不动）
  useEffect(() => {
    const toLocal = (clientX: number, clientY: number): Point2D => {
      const rect = containerRef.current?.getBoundingClientRect();
      if (!rect) return { x: clientX, y: clientY };
      return { x: clientX - rect.left, y: clientY - rect.top };
    };

    const handlePointerMove = (e: PointerEvent) => {
      const rt = runtimeRef.current;
      if (!rt.open) return;
      if (rt.mode === 'drag') {
        e.stopImmediatePropagation();
      }
      const pt = toLocal(e.clientX, e.clientY);
      rt.pointerX = pt.x;
      rt.pointerY = pt.y;
      const hit = computeTwoTierWheelHit(
        pt.x - rt.anchorX,
        pt.y - rt.anchorY,
        actionsRef.current,
        {
          primaryIndex: rt.activeIndex,
          subIndex: rt.activeSubIndex,
          ring2Locked: rt.ring2Locked,
        },
        rt.sticky,
      );
      syncSelection(hit.primaryIndex, hit.subIndex, hit.ring2Locked);
    };

    const handleMouseMoveCapture = (e: MouseEvent) => {
      const rt = runtimeRef.current;
      if (rt.open && rt.mode === 'drag') {
        e.stopImmediatePropagation();
      }
    };

    const handlePointerDownCapture = (e: PointerEvent) => {
      const rt = runtimeRef.current;
      if (!rt.open || !rt.sticky) return;

      // 若用户直接右键另一张可呼出轮盘的卡片，放行给卡片直接重开轮盘；点在空白处或不可呼出卡片上则干净收起
      if (e.button === 2 || (e.button === 0 && e.ctrlKey)) {
        const summonableCard = (e.target as HTMLElement | null)?.closest(
          '.tg-card:not(.tg-card--candidate):not(.tg-card--ghost_question)',
        );
        if (summonableCard) {
          rt.open = false;
          rt.sticky = false;
          onPreviewRef.current?.(null);
          return;
        }
        e.preventDefault();
        e.stopPropagation();
        closeWheel(-1, -1);
        return;
      }

      const target = e.target as HTMLElement | null;
      if (
        target?.closest('.tg-wheel-slice-btn') ||
        target?.closest('.tg-wheel-sub-btn') ||
        target?.closest('.tg-wheel-hub')
      ) {
        return;
      }

      const pt = toLocal(e.clientX, e.clientY);
      const dx = pt.x - rt.anchorX;
      const dy = pt.y - rt.anchorY;
      const dist = Math.hypot(dx, dy);

      if (e.button === 0) {
        rt.suppressClickUntil = performance.now() + 80;
      }
      e.preventDefault();
      e.stopPropagation();

      if (dist < WHEEL_DEADZONE_R) {
        closeWheel(-1, -1);
        return;
      }

      const hit = computeTwoTierWheelHit(
        dx,
        dy,
        actionsRef.current,
        {
          primaryIndex: rt.activeIndex,
          subIndex: rt.activeSubIndex,
          ring2Locked: rt.ring2Locked,
        },
        true,
      );
      if (hit.primaryIndex >= 0) {
        commitSector(hit.primaryIndex, hit.subIndex);
      } else {
        closeWheel(-1, -1);
      }
    };

    const handlePointerUpCapture = (e: PointerEvent) => {
      const rt = runtimeRef.current;
      if (!rt.open || rt.mode !== 'drag') return;
      e.stopImmediatePropagation();

      const pt = toLocal(e.clientX, e.clientY);
      rt.pointerX = pt.x;
      rt.pointerY = pt.y;

      const elapsed = performance.now() - rt.openedAt;
      const moved = Math.hypot(pt.x - rt.anchorX, pt.y - rt.anchorY);

      // 轻点右键（< 220ms 且位移 < 22px）自动转为驻留点选模式，友好兼容触控板
      if (elapsed < 220 && moved < 22) {
        rt.mode = 'sticky';
        rt.sticky = true;
        setIsStickyUI(true);
        return;
      }

      if (e.button === 0) {
        rt.suppressClickUntil = performance.now() + 80;
      }
      const hit = computeTwoTierWheelHit(
        pt.x - rt.anchorX,
        pt.y - rt.anchorY,
        actionsRef.current,
        {
          primaryIndex: rt.activeIndex,
          subIndex: rt.activeSubIndex,
          ring2Locked: rt.ring2Locked,
        },
        false,
      );
      commitSector(hit.primaryIndex, hit.subIndex);
    };

    const handleClickCapture = (e: MouseEvent) => {
      const rt = runtimeRef.current;
      if (rt.suppressClickUntil > 0) {
        const active = performance.now() <= rt.suppressClickUntil;
        rt.suppressClickUntil = 0;
        if (active) {
          e.preventDefault();
          e.stopPropagation();
        }
      }
    };

    const handleKeyDown = (e: KeyboardEvent) => {
      const rt = runtimeRef.current;
      if (!rt.open) return;
      // 轮盘是最上层浮层：在 window 捕获阶段拦截并停止传播，
      // 防止同一次按键穿透到仍持有焦点的卡片（Enter 打开编辑、Delete 直接删卡）或其他层的 Esc。
      if (e.isComposing) return;
      if (e.key === 'Delete' || e.key === 'Backspace') {
        e.preventDefault();
        e.stopPropagation();
        return;
      }
      if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        if (rt.activeSubIndex >= 0 || rt.ring2Locked) {
          syncSelection(rt.activeIndex, -1, false);
        } else {
          closeWheel(-1, -1, true);
        }
        return;
      }

      const acts = actionsRef.current;
      // 处于外环时，用方向键在外环子项之间切换
      if (rt.activeSubIndex >= 0 && rt.activeIndex >= 0) {
        const subs = acts[rt.activeIndex]?.children;
        if (subs && subs.length > 0) {
          if (e.key === 'ArrowRight' || e.key === 'ArrowDown') {
            e.preventDefault();
            e.stopPropagation();
            syncSelection(rt.activeIndex, (rt.activeSubIndex + 1) % subs.length, true);
            return;
          }
          if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') {
            e.preventDefault();
            e.stopPropagation();
            syncSelection(rt.activeIndex, (rt.activeSubIndex - 1 + subs.length) % subs.length, true);
            return;
          }
        }
      }

      const arrowAngle = ARROW_KEY_ANGLE_DEG[e.key];
      if (typeof arrowAngle === 'number') {
        e.preventDefault();
        e.stopPropagation();
        // 按扇区实际角度匹配方向，而不是按数组下标；同向再按在该方向的候选间轮换
        const mapped = pickSectorByArrow(acts, arrowAngle, rt.activeIndex);
        if (mapped >= 0) {
          rt.mode = 'sticky';
          rt.sticky = true;
          setIsStickyUI(true);
          syncSelection(mapped, -1, false);
        }
        return;
      }
      if ((e.key === 'Enter' || e.key === ' ') && rt.activeIndex >= 0) {
        e.preventDefault();
        e.stopPropagation();
        const cur = acts[rt.activeIndex];
        if (
          rt.activeSubIndex < 0 &&
          cur?.innerBehavior === 'require_sub' &&
          cur.children &&
          cur.children.length > 0
        ) {
          rt.mode = 'sticky';
          rt.sticky = true;
          setIsStickyUI(true);
          syncSelection(rt.activeIndex, 0, true);
          return;
        }
        commitSector(rt.activeIndex, rt.activeSubIndex);
        return;
      }
      if (e.key === 'Enter' || e.key === ' ') {
        // 尚未选中扇区时吞掉确认键，避免穿透到卡片触发编辑；焦点位于中心取消钮时关闭轮盘
        e.preventDefault();
        e.stopPropagation();
        if (document.activeElement === hubRef.current) {
          closeWheel(-1, -1, true);
        }
      }
    };

    window.addEventListener('pointermove', handlePointerMove, true);
    window.addEventListener('mousemove', handleMouseMoveCapture, true);
    window.addEventListener('pointerdown', handlePointerDownCapture, true);
    window.addEventListener('pointerup', handlePointerUpCapture, true);
    window.addEventListener('click', handleClickCapture, true);
    window.addEventListener('keydown', handleKeyDown, true);

    return () => {
      window.removeEventListener('pointermove', handlePointerMove, true);
      window.removeEventListener('mousemove', handleMouseMoveCapture, true);
      window.removeEventListener('pointerdown', handlePointerDownCapture, true);
      window.removeEventListener('pointerup', handlePointerUpCapture, true);
      window.removeEventListener('click', handleClickCapture, true);
      window.removeEventListener('keydown', handleKeyDown, true);
    };
  }, [containerRef, closeWheel, commitSector, syncSelection]);

  useEffect(() => {
    const rt = runtimeRef.current;
    return () => {
      if (rt.rafId) cancelAnimationFrame(rt.rafId);
      if (focusRafRef.current) cancelAnimationFrame(focusRafRef.current);
    };
  }, []);

  const sliceGeometries = useMemo(() => {
    const spanDeg = 360 / Math.max(1, actions.length);
    return actions.map((act) => {
      const rad = (act.angleDeg * Math.PI) / 180;
      return {
        wedgeD: roundedWedgePath(
          WHEEL_R_IN,
          WHEEL_R_OUT,
          act.angleDeg,
          spanDeg,
          WHEEL_HALF_GAP_PX,
          WHEEL_RC_OUT,
          WHEEL_RC_IN,
        ),
        rimD: rimArcPath(WHEEL_R_OUT - 4, act.angleDeg, spanDeg - 16),
        labelX: WHEEL_SVG_CENTER + Math.cos(rad) * WHEEL_R_LABEL,
        labelY: WHEEL_SVG_CENTER + Math.sin(rad) * WHEEL_R_LABEL,
        dotX: Math.cos(rad) * (WHEEL_R_OUT - 7.5),
        dotY: Math.sin(rad) * (WHEEL_R_OUT - 7.5),
      };
    });
  }, [actions]);

  const expandedParent =
    expandedParentIndex >= 0 && expandedParentIndex < actions.length
      ? actions[expandedParentIndex]
      : undefined;

  const subGeometries = useMemo(() => {
    if (!expandedParent?.children || expandedParent.children.length === 0) {
      return { items: [], bridgeD: '' };
    }
    const angles = computeSubSliceAngles(expandedParent.angleDeg, expandedParent.children.length);
    const totalSpan = angles.reduce((acc, g) => acc + g.spanDeg, 0);
    const bridgeD = rimArcPath(
      (WHEEL_R_OUT + WHEEL_R2_IN) / 2,
      expandedParent.angleDeg,
      Math.min(68, Math.max(24, totalSpan - 12)),
    );
    const items = expandedParent.children.map((sub, idx) => {
      const geom = angles[idx] ?? { angleDeg: expandedParent.angleDeg, spanDeg: 40 };
      const rad = (geom.angleDeg * Math.PI) / 180;
      return {
        sub,
        angleDeg: geom.angleDeg,
        wedgeD: roundedWedgePath(
          WHEEL_R2_IN,
          WHEEL_R2_OUT,
          geom.angleDeg,
          geom.spanDeg,
          WHEEL_HALF_GAP_2_PX,
          WHEEL_RC2_OUT,
          WHEEL_RC2_IN,
        ),
        rimD: rimArcPath(WHEEL_R2_OUT - 3.8, geom.angleDeg, geom.spanDeg - 10),
        labelX: WHEEL_SVG_CENTER + Math.cos(rad) * WHEEL_R2_LABEL,
        labelY: WHEEL_SVG_CENTER + Math.sin(rad) * WHEEL_R2_LABEL,
      };
    });
    return { items, bridgeD };
  }, [expandedParent]);

  useEffect(() => {
    runtimeRef.current.subAngles = subGeometries.items.map((item) => item.angleDeg);
  }, [subGeometries]);

  const activeAction = activeIndex >= 0 ? actions[activeIndex] : undefined;
  const activeSubAction =
    activeAction?.children && activeSubIndex >= 0 ? activeAction.children[activeSubIndex] : undefined;
  const hubHighlight = activeSubAction ?? activeAction;
  const isOuterInteractive = isVisible && isStickyUI && Boolean(activeAction?.children?.length);

  const effectPill = useMemo(() => {
    if (!isWheelOpen) return null;
    if (activeSubAction && activeAction) {
      return {
        pillKey: `${activeAction.id}:${activeSubAction.id}`,
        icon: activeSubAction.icon,
        title: activeSubAction.label,
        desc:
          activeSubAction.effectDesc ??
          activeAction.effectDesc ??
          `执行「${activeSubAction.label}」`,
        colorVar: activeSubAction.colorVar,
        isDanger:
          activeAction.id === 'delete_node' && activeSubAction.id === 'delete_branch',
      };
    }
    if (activeAction) {
      return {
        pillKey: `${activeAction.id}:inner`,
        icon: activeAction.icon,
        title: activeAction.label,
        desc: activeAction.effectDesc ?? `执行「${activeAction.label}」`,
        colorVar: activeAction.colorVar,
        isDanger: activeAction.id === 'delete_node',
      };
    }
    return {
      pillKey: 'hub:idle',
      icon: '✦',
      title: '操作轮盘',
      desc: isStickyUI
        ? '移向任意扇区预览具体效果，外环可展开进阶动作，点中心或按 Esc 取消'
        : '滑向任意扇区预览具体效果，向外滑动可展开外环动作，回到中心松手取消',
      colorVar: '--tg-issue',
      isDanger: false,
    };
  }, [isWheelOpen, activeAction, activeSubAction, isStickyUI]);

  useEffect(() => {
    if (!effectPill) {
      setEffectPillStack([]);
      return;
    }
    setEffectPillStack((prev) => {
      if (prev[0] && prev[0].pillKey === effectPill.pillKey) {
        const updatedHead: WheelEffectPillItem = { ...prev[0], ...effectPill };
        return [updatedHead, ...prev.slice(1)];
      }
      effectPillUidRef.current += 1;
      const nextItem: WheelEffectPillItem = {
        uid: effectPillUidRef.current,
        ...effectPill,
      };
      const maxLen = reducedMotion ? 1 : MAX_EFFECT_STACK;
      return [nextItem, ...prev].slice(0, maxLen);
    });
    if (reducedMotion) return;
    const settleTimer = window.setTimeout(() => {
      setEffectPillStack((prev) => (prev.length > 1 ? [prev[0]!] : prev));
    }, EFFECT_STACK_SETTLE_MS);
    return () => window.clearTimeout(settleTimer);
  }, [effectPill, reducedMotion]);

  useEffect(() => {
    if (!isWheelOpen) {
      setEffectStageTop(null);
      setEffectStageBottom(false);
      return;
    }
    const measureTop = () => {
      const containerEl = containerRef.current;
      const headerEl = containerEl?.querySelector<HTMLElement>('.tg-header');
      if (!containerEl) return;
      const containerRect = containerEl.getBoundingClientRect();
      const headerRect = headerEl?.getBoundingClientRect();
      const headerBottom =
        headerRect && headerRect.height > 0 ? headerRect.bottom - containerRect.top : 0;
      const hasAnyOuter = actionsRef.current.some(
        (a) => !a.disabled && Boolean(a.children && a.children.length > 0),
      );
      const rt = runtimeRef.current;
      const band = computeWheelSafeBand({
        containerWidth: containerRect.width,
        containerHeight: containerRect.height,
        headerBottomInContainer: headerBottom,
        hasOuterRing: hasAnyOuter,
        anchorY: rt.open ? rt.anchorY : undefined,
      });
      if (rt.open) {
        const reclamped = clampWheelAnchor(
          rt.anchorX,
          rt.anchorY,
          containerRect.width,
          containerRect.height,
          hasAnyOuter,
          band.topInset,
        );
        if (reclamped.x !== rt.anchorX || reclamped.y !== rt.anchorY) {
          rt.anchorX = reclamped.x;
          rt.anchorY = reclamped.y;
          if (rootRef.current) {
            rootRef.current.style.transform = `translate3d(${reclamped.x.toFixed(1)}px,${reclamped.y.toFixed(1)}px,0)`;
          }
        }
        const finalBand = computeWheelSafeBand({
          containerWidth: containerRect.width,
          containerHeight: containerRect.height,
          headerBottomInContainer: headerBottom,
          hasOuterRing: hasAnyOuter,
          anchorY: rt.anchorY,
        });
        setEffectStageTop(finalBand.effectStageTop);
        setEffectStageBottom(finalBand.flipEffectBottom);
        return;
      }
      setEffectStageTop(band.effectStageTop);
      setEffectStageBottom(band.flipEffectBottom);
    };
    measureTop();
    window.addEventListener('resize', measureTop);
    return () => window.removeEventListener('resize', measureTop);
  }, [isWheelOpen, containerRef]);

  return (
    <>
      <div
        className="tg-wheel-effect-stage"
        style={
          effectStageBottom
            ? { top: 'auto', bottom: '20px' }
            : effectStageTop !== null
              ? { top: `${effectStageTop}px` }
              : undefined
        }
        aria-live="polite"
        aria-atomic="true"
      >
        <div className="tg-wheel-effect-track">
          <AnimatePresence initial={false}>
            {effectPillStack.map((item, depth) => {
              const targetY = EFFECT_STACK_DEPTH_Y[depth] ?? -20;
              const targetScale = EFFECT_STACK_DEPTH_SCALE[depth] ?? 0.89;
              const targetOpacity = EFFECT_STACK_DEPTH_OPACITY[depth] ?? 0.3;
              const isFront = depth === 0;
              return (
                <motion.div
                  key={item.uid}
                  role={isFront ? 'status' : undefined}
                  aria-hidden={isFront ? undefined : true}
                  data-testid={isFront ? 'tg-wheel-effect-pill' : 'tg-wheel-effect-pill-stacked'}
                  data-pill-key={item.pillKey}
                  data-stack-depth={depth}
                  className={`tg-wheel-effect-pill${item.isDanger ? ' is-danger' : ''}${isFront ? ' is-front' : ' is-stacked'}`}
                  style={
                    {
                      '--pill-accent': `var(${item.colorVar})`,
                      zIndex: 30 - depth * 10,
                    } as CSSProperties
                  }
                  initial={
                    reducedMotion
                      ? { opacity: 0 }
                      : { opacity: 0, y: 18, scale: 0.95 }
                  }
                  animate={
                    reducedMotion
                      ? { opacity: isFront ? 1 : 0 }
                      : {
                          opacity: targetOpacity,
                          y: targetY,
                          scale: targetScale,
                        }
                  }
                  exit={
                    reducedMotion
                      ? { opacity: 0, transition: { duration: 0.1 } }
                      : {
                          opacity: 0,
                          y: -30,
                          scale: 0.84,
                          transition: { duration: 0.22, ease: [0.22, 1, 0.36, 1] },
                        }
                  }
                  transition={
                    reducedMotion
                      ? { duration: 0.1 }
                      : {
                          opacity: { duration: 0.18, ease: 'easeOut' },
                          y: { type: 'spring', stiffness: 460, damping: 32, mass: 0.82 },
                          scale: { type: 'spring', stiffness: 460, damping: 32, mass: 0.82 },
                        }
                  }
                >
                  <span className="tg-wheel-effect-badge">
                    <span className="tg-wheel-effect-dot" aria-hidden="true" />
                    <span className="tg-wheel-effect-icon" aria-hidden="true">
                      {item.icon}
                    </span>
                    <strong className="tg-wheel-effect-title">{item.title}</strong>
                  </span>
                  <span className="tg-wheel-effect-sep" aria-hidden="true" />
                  <span className="tg-wheel-effect-desc">{item.desc}</span>
                </motion.div>
              );
            })}
          </AnimatePresence>
        </div>
      </div>

      <div
        ref={rootRef}
        className={`tg-wheel-root${isVisible ? ' is-open' : ''}${isStickyUI ? ' is-sticky' : ''}`}
      role="menu"
      aria-label="节点操作轮盘"
      aria-hidden={!isVisible}
      data-wheel-open={isVisible ? 'true' : 'false'}
      data-wheel-mode={isStickyUI ? 'sticky' : 'drag'}
      data-active-action={activeAction?.id ?? 'none'}
      data-active-sub-action={activeSubAction?.id ?? 'none'}
      data-ring2-locked={isRing2Locked ? 'true' : 'false'}
      style={{ transform: 'translate3d(-9999px,-9999px,0)' }}
      onContextMenu={(e) => e.preventDefault()}
    >
      <div ref={plateRef} className="tg-wheel-plate" aria-hidden="true" />

      <svg
        ref={bridgeSvgRef}
        className="tg-wheel-bridge-svg"
        viewBox="-210 -210 420 420"
        aria-hidden="true"
      >
        {subGeometries.bridgeD && expandedParent ? (
          <path
            className="tg-wheel-bridge-arc"
            d={subGeometries.bridgeD}
            style={{ '--bridge-accent': `var(${expandedParent.colorVar})` } as CSSProperties}
          />
        ) : null}
      </svg>

      {actions.map((act, idx) => {
        const geom = sliceGeometries[idx];
        const isPrimarySelected = activeIndex === idx;
        const isActive = isPrimarySelected && activeSubIndex < 0;
        const isParentLocked = isPrimarySelected && activeSubIndex >= 0;
        const hasSubs = Boolean(!act.disabled && act.children && act.children.length > 0);
        if (!geom) return null;
        return (
          <div
            key={act.id}
            ref={(el) => {
              sliceLayerRefs.current[idx] = el;
            }}
            className={`tg-wheel-slice-layer${isActive ? ' is-active' : ''}${isParentLocked ? ' is-parent-locked' : ''}`}
            data-slice-id={act.id}
            style={{ '--slice-accent': `var(${act.colorVar})` } as CSSProperties}
          >
            <svg className="tg-wheel-slice-svg" viewBox="-210 -210 420 420" aria-hidden="true">
              <path className="tg-wheel-slice-halo" d={geom.wedgeD} />
              <path className="tg-wheel-slice-wedge" d={geom.wedgeD} />
              <path className="tg-wheel-slice-rim" d={geom.rimD} />
              {hasSubs ? (
                <circle
                  className="tg-wheel-has-sub-dot"
                  cx={geom.dotX.toFixed(1)}
                  cy={geom.dotY.toFixed(1)}
                  r="2.6"
                />
              ) : null}
            </svg>
            <button
              type="button"
              role="menuitem"
              tabIndex={isVisible && isStickyUI ? 0 : -1}
              disabled={act.disabled}
              className="tg-wheel-slice-btn"
              data-wheel-action={act.id}
              aria-label={formatWheelMenuAriaLabel(act.label)}
              aria-haspopup={hasSubs ? 'menu' : undefined}
              aria-expanded={hasSubs ? isPrimarySelected : undefined}
              style={{ left: `${geom.labelX.toFixed(1)}px`, top: `${geom.labelY.toFixed(1)}px` }}
              onMouseEnter={() => {
                if (runtimeRef.current.open && runtimeRef.current.sticky && !runtimeRef.current.ring2Locked) {
                  syncSelection(idx, -1, false);
                }
              }}
              onFocus={() => {
                if (runtimeRef.current.open && runtimeRef.current.sticky && !runtimeRef.current.ring2Locked) {
                  syncSelection(idx, -1, false);
                }
              }}
              onClick={(e) => {
                e.stopPropagation();
                if (runtimeRef.current.open) {
                  commitSector(idx, -1);
                }
              }}
            >
              <span className="tg-wheel-slice-icon" aria-hidden="true">
                {act.icon}
              </span>
              <span className="tg-wheel-slice-title">{act.label}</span>
            </button>
          </div>
        );
      })}

      {subGeometries.items.map((item, sIdx) => {
        const isSubActive = activeIndex === expandedParentIndex && activeSubIndex === sIdx;
        return (
          <div
            key={`${expandedParent?.id ?? 'sub'}_${item.sub.id}`}
            ref={(el) => {
              subLayerRefs.current[sIdx] = el;
            }}
            className={`tg-wheel-sub-layer${isSubActive ? ' is-active' : ''}`}
            data-sub-slice-id={item.sub.id}
            style={{ '--slice-accent': `var(${item.sub.colorVar})` } as CSSProperties}
          >
            <svg className="tg-wheel-slice-svg" viewBox="-210 -210 420 420" aria-hidden="true">
              <path className="tg-wheel-slice-halo" d={item.wedgeD} />
              <path className="tg-wheel-slice-wedge" d={item.wedgeD} />
              <path className="tg-wheel-slice-rim" d={item.rimD} />
            </svg>
            <button
              type="button"
              role="menuitem"
              tabIndex={isOuterInteractive ? 0 : -1}
              disabled={item.sub.disabled}
              className={`tg-wheel-sub-btn${isOuterInteractive ? ' is-interactive' : ''}`}
              data-wheel-sub-action={item.sub.id}
              aria-label={formatWheelMenuAriaLabel(item.sub.label, item.sub.caption)}
              style={{ left: `${item.labelX.toFixed(1)}px`, top: `${item.labelY.toFixed(1)}px` }}
              onMouseEnter={() => {
                if (runtimeRef.current.open && runtimeRef.current.sticky && expandedParentIndex >= 0) {
                  syncSelection(expandedParentIndex, sIdx, true);
                }
              }}
              onFocus={() => {
                if (runtimeRef.current.open && runtimeRef.current.sticky && expandedParentIndex >= 0) {
                  syncSelection(expandedParentIndex, sIdx, true);
                }
              }}
              onClick={(e) => {
                e.stopPropagation();
                if (runtimeRef.current.open && expandedParentIndex >= 0) {
                  commitSector(expandedParentIndex, sIdx);
                }
              }}
            >
              <span className="tg-wheel-slice-icon" aria-hidden="true">
                {item.sub.icon}
              </span>
              <span className="tg-wheel-slice-title">{item.sub.label}</span>
              {item.sub.caption ? (
                <span className="tg-wheel-sub-caption">{item.sub.caption}</span>
              ) : null}
            </button>
          </div>
        );
      })}

      <button
        ref={hubRef}
        type="button"
        tabIndex={isVisible && isStickyUI ? 0 : -1}
        className={`tg-wheel-hub${hubHighlight ? ' has-selection' : ' is-cancel-zone'}`}
        style={
          hubHighlight
            ? ({ '--hub-accent': `var(${hubHighlight.colorVar})` } as CSSProperties)
            : undefined
        }
        aria-label="取消操作并关闭轮盘"
        onClick={(e) => {
          e.stopPropagation();
          if (runtimeRef.current.open) {
            closeWheel(-1, -1, true);
          }
        }}
      >
        {hubHighlight ? (
          <span className="tg-wheel-hub-label">{hubHighlight.shortHint}</span>
        ) : (
          <>
            <span className="tg-wheel-hub-cancel-icon" aria-hidden="true">✕</span>
            <span className="tg-wheel-hub-label">取消</span>
          </>
        )}
      </button>

      <div
        ref={pointerDotRef}
        className="tg-wheel-pointer-dot"
        style={
          hubHighlight
            ? ({ background: `var(${hubHighlight.colorVar})` } as CSSProperties)
            : undefined
        }
        aria-hidden="true"
      />
      </div>
    </>
  );
}

const MANUAL_KIND_OPTIONS: { kind: CardKind; label: string }[] = [
  { kind: 'conclusion', label: '判断·结论' },
  { kind: 'formula', label: '数学公式' },
  { kind: 'fact', label: '事实·知识' },
  { kind: 'issue', label: '子问题' },
  { kind: 'option', label: '方案' },
  { kind: 'pro', label: '论据' },
  { kind: 'con', label: '顾虑' },
  { kind: 'action', label: '行动' },
];

const ROOT_MANUAL_KIND_OPTIONS: { kind: CardKind; label: string }[] = [
  { kind: 'issue', label: '核心议题' },
  { kind: 'formula', label: '数学公式' },
  { kind: 'fact', label: '事实·知识' },
  { kind: 'option', label: '方案' },
  { kind: 'action', label: '行动' },
];

export interface ManualNodePopoverProps {
  containerRef: RefObject<HTMLElement | null>;
  draft: ManualNodeDraft | null;
  onClose: () => void;
  onSubmit: (
    input: ManualAddNodeInput,
    options?: { keepOpen?: boolean },
  ) => Promise<unknown> | void;
  hideEmojiIcons?: boolean;
}

export function ManualNodePopover({
  containerRef,
  draft,
  onClose,
  onSubmit,
  hideEmojiIcons = false,
}: ManualNodePopoverProps) {
  const [kind, setKind] = useState<CardKind>('fact');
  const [label, setLabel] = useState('');
  const [note, setNote] = useState('');
  const [latex, setLatex] = useState('');
  const [composing, setComposing] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const submittedCountRef = useRef(0);

  useEffect(() => {
    if (!draft) return;
    submittedCountRef.current = 0;
    setKind(draft.initialKind ?? (draft.parentNode ? 'fact' : 'issue'));
    setLabel('');
    setNote('');
    setLatex('');
    const raf = requestAnimationFrame(() => {
      inputRef.current?.focus();
    });
    return () => cancelAnimationFrame(raf);
  }, [draft]);

  if (!draft) return null;

  const rect = containerRef.current?.getBoundingClientRect();
  const maxW = rect?.width ?? 640;
  const maxH = rect?.height ?? 480;
  const boxW = 308;
  const boxH = kind === 'formula' ? 282 : 184;
  const left = Math.max(12, Math.min(maxW - boxW - 12, draft.anchorX - boxW / 2));
  const top = Math.max(14, Math.min(maxH - boxH - 14, draft.anchorY - 36));
  const parentMeta = draft.parentNode ? getCardDisplayMeta(draft.parentNode) : null;
  const kindOptions = draft.parentNode ? MANUAL_KIND_OPTIONS : ROOT_MANUAL_KIND_OPTIONS;

  const submitCurrent = (keepOpen: boolean) => {
    if (composing) return;
    const clean = label.trim();
    if (!clean) {
      if (!keepOpen && submittedCountRef.current > 0) {
        onClose();
      }
      return;
    }
    const cleanLatex = kind === 'formula' ? normalizeLatexInput(latex) : '';
    submittedCountRef.current += 1;
    void onSubmit(
      {
        parentNodeId: draft.parentNode?.id ?? null,
        kind,
        label: clean,
        note: note.trim() || undefined,
        latex: cleanLatex || undefined,
      },
      { keepOpen },
    );
    if (keepOpen) {
      setLabel('');
      setNote('');
      setLatex('');
      requestAnimationFrame(() => inputRef.current?.focus());
    } else {
      onClose();
    }
  };

  const handleSubmit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    submitCurrent(false);
  };

  return (
    <form
      className="tg-manual-node-popover"
      role="dialog"
      aria-label="手动添加知识节点"
      style={{ left: `${Math.round(left)}px`, top: `${Math.round(top)}px` }}
      onSubmit={handleSubmit}
      onKeyDown={(e) => {
        if (e.nativeEvent.isComposing || composing) return;
        if (e.key === 'Escape') {
          e.preventDefault();
          e.stopPropagation();
          onClose();
          return;
        }
        if (
          e.key === 'Enter' &&
          !e.metaKey &&
          !e.ctrlKey &&
          !e.altKey &&
          (e.shiftKey || e.target instanceof HTMLInputElement)
        ) {
          e.preventDefault();
          e.stopPropagation();
          submitCurrent(e.shiftKey);
        }
      }}
    >
      <div className="tg-manual-node-head">
        <span className="tg-manual-node-title">
          {draft.parentNode && parentMeta ? (
            <>
              <span className="tg-manual-node-title-main">✎ 添加子节点</span>
              <small title={draft.parentNode.label}>
                {!hideEmojiIcons ? `${parentMeta.icon} ` : ''}
                {draft.parentNode.label}
              </small>
            </>
          ) : hideEmojiIcons ? (
            '新建核心议题'
          ) : (
            '🎯 新建核心议题'
          )}
        </span>
        <button
          type="button"
          className="tg-manual-node-close"
          aria-label="关闭浮层"
          onClick={onClose}
        >
          ✕
        </button>
      </div>

      <div className="tg-manual-kind-strip" role="radiogroup" aria-label="知识节点类型">
        {kindOptions.map((opt) => {
          const active = kind === opt.kind;
          return (
            <button
              key={opt.kind}
              type="button"
              role="radio"
              aria-checked={active}
              className={`tg-manual-kind-chip${active ? ' is-active' : ''}`}
              onClick={() => setKind(opt.kind)}
            >
              {opt.label}
            </button>
          );
        })}
      </div>

      <input
        ref={inputRef}
        type="text"
        className="tg-manual-node-input"
        aria-label="知识节点内容"
        maxLength={120}
        value={label}
        placeholder={kind === 'formula' ? '输入公式名称（如「勾股定理」）' : '输入要点、事实或子思考，回车添加'}
        onChange={(e) => setLabel(e.target.value)}
        onCompositionStart={() => setComposing(true)}
        onCompositionEnd={() => setComposing(false)}
      />

      {kind === 'formula' ? (
        <div className="tg-manual-formula-box">
          <input
            type="text"
            className="tg-manual-node-note tg-manual-formula-input"
            aria-label="LaTeX 公式表达式"
            maxLength={600}
            value={latex}
            placeholder="输入 LaTeX（如 a^2 + b^2 = c^2）"
            onChange={(e) => setLatex(e.target.value)}
            onCompositionStart={() => setComposing(true)}
            onCompositionEnd={() => setComposing(false)}
          />
          {latex.trim() ? (
            <div className="tg-manual-formula-preview">
              <FormulaRenderer latex={latex} displayMode compact />
            </div>
          ) : null}
        </div>
      ) : null}

      <input
        type="text"
        className="tg-manual-node-note"
        aria-label="补充备注（可选）"
        maxLength={200}
        value={note}
        placeholder="补充说明或出处备注（可选）"
        onChange={(e) => setNote(e.target.value)}
        onCompositionStart={() => setComposing(true)}
        onCompositionEnd={() => setComposing(false)}
      />

      <div className="tg-manual-node-actions">
        <span className="tg-manual-shortcut-hint" aria-hidden="true">
          ↵ 添加 · ⇧↵ 连加
        </span>
        <button type="button" className="tg-manual-btn-cancel" onClick={onClose}>
          取消
        </button>
        <button type="submit" className="tg-manual-btn-submit" disabled={!label.trim()}>
          添加节点
        </button>
      </div>
    </form>
  );
}
