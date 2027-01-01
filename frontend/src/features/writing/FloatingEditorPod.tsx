import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
  type RefObject,
} from 'react';
import type { ViewportSafeInsets } from '../thinking/ThinkingGraphPane';
import { isImeKeyEvent, readImeTimestamp } from '../../ui/ime';
import { SlidingCapsuleThumb, useSlidingCapsule } from '../../ui/motion';
import { playUiSound } from '../../ui/sound';

export type FloatingDockMode = 'left' | 'bottom' | 'free';

interface ScreenRect {
  left: number;
  top: number;
  width: number;
  height: number;
}

interface StoredPodLayout {
  dockMode: FloatingDockMode;
  boardDockMode?: FloatingDockMode;
  leftWidth: number;
  editorHeight: number | null;
  tall: boolean;
  freePos: { x: number; y: number } | null;
  boardFreePos?: { x: number; y: number } | null;
  orbPos: { x: number; y: number } | null;
}

const STORAGE_KEY = 'pensieve-floating-editor-v1';
const DEFAULT_LEFT_WIDTH = 400;
const MIN_LEFT_WIDTH = 320;
const MAX_LEFT_WIDTH = 560;
const MIN_EDITOR_HEIGHT = 96;
const DEFAULT_LEFT_HEIGHT = 270;
const DEFAULT_BOTTOM_HEIGHT = 156;
const COLLAPSE_PULL_OVERSHOOT = 38;
const ORB_SIZE = 54;
const ORB_DEFAULT_LEFT = 18;
const ORB_DEFAULT_BOTTOM = 16;
const STAGE_MARGIN = 16;
const BOTTOM_DOCK_CLEARANCE = 54;
const TOP_HUD_CLEARANCE = 64;
const COMPACT_BREAKPOINT = 760;

/** 精确三次贝塞尔求值（单段连续，避免分段关键帧顿挫）。 */
function cubicBezierAt(t: number, p1x: number, p1y: number, p2x: number, p2y: number): number {
  const clamped = Math.max(0, Math.min(1, t));
  if (clamped === 0 || clamped === 1) return clamped;
  // 牛顿法求 x(u) = clamped 对应的参数 u
  let u = clamped;
  for (let i = 0; i < 6; i++) {
    const inv = 1 - u;
    const x = 3 * inv * inv * u * p1x + 3 * inv * u * u * p2x + u * u * u;
    const dx = 3 * inv * inv * p1x + 6 * inv * u * (p2x - p1x) + 3 * u * u * (1 - p2x);
    if (Math.abs(dx) < 1e-6) break;
    u = Math.max(0, Math.min(1, u - (x - clamped) / dx));
  }
  const inv = 1 - u;
  return 3 * inv * inv * u * p1y + 3 * inv * u * u * p2y + u * u * u;
}

function easeOutQuad(t: number): number {
  const c = Math.max(0, Math.min(1, t));
  return 1 - (1 - c) * (1 - c);
}

function easeOutCubic(t: number): number {
  const c = Math.max(0, Math.min(1, t));
  return 1 - Math.pow(1 - c, 3);
}

function clamp01(value: number): number {
  return Math.max(0, Math.min(1, value));
}

function readStoredLayout(): StoredPodLayout {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) {
      return {
        dockMode: 'left',
        boardDockMode: 'bottom',
        leftWidth: DEFAULT_LEFT_WIDTH,
        editorHeight: null,
        tall: false,
        freePos: null,
        boardFreePos: null,
        orbPos: null,
      };
    }
    const parsed = JSON.parse(raw) as Partial<StoredPodLayout>;
    const dockMode: FloatingDockMode =
      parsed.dockMode === 'bottom' || parsed.dockMode === 'free' || parsed.dockMode === 'left'
        ? parsed.dockMode
        : 'left';
    const boardDockRaw: FloatingDockMode =
      parsed.boardDockMode === 'bottom' ||
      parsed.boardDockMode === 'free' ||
      parsed.boardDockMode === 'left'
        ? parsed.boardDockMode
        : 'bottom';
    const leftWidth =
      typeof parsed.leftWidth === 'number' && Number.isFinite(parsed.leftWidth)
        ? Math.min(MAX_LEFT_WIDTH, Math.max(MIN_LEFT_WIDTH, Math.round(parsed.leftWidth)))
        : DEFAULT_LEFT_WIDTH;
    const editorHeight =
      typeof parsed.editorHeight === 'number' &&
      Number.isFinite(parsed.editorHeight) &&
      parsed.editorHeight >= MIN_EDITOR_HEIGHT
        ? Math.round(parsed.editorHeight)
        : null;
    const tall = Boolean(parsed.tall);
    const readPoint = (pt: unknown): { x: number; y: number } | null => {
      if (
        pt &&
        typeof pt === 'object' &&
        'x' in pt &&
        'y' in pt &&
        typeof (pt as { x: unknown }).x === 'number' &&
        typeof (pt as { y: unknown }).y === 'number' &&
        Number.isFinite((pt as { x: number }).x) &&
        Number.isFinite((pt as { y: number }).y)
      ) {
        return {
          x: Math.round((pt as { x: number }).x),
          y: Math.round((pt as { y: number }).y),
        };
      }
      return null;
    };
    const freePos = readPoint(parsed.freePos);
    const boardFreePos = readPoint(parsed.boardFreePos);
    const orbPos = readPoint(parsed.orbPos);
    return {
      dockMode: dockMode === 'free' && !freePos ? 'left' : dockMode,
      boardDockMode: boardDockRaw === 'free' && !boardFreePos ? 'bottom' : boardDockRaw,
      leftWidth,
      editorHeight,
      tall,
      freePos,
      boardFreePos,
      orbPos,
    };
  } catch {
    return {
      dockMode: 'left',
      boardDockMode: 'bottom',
      leftWidth: DEFAULT_LEFT_WIDTH,
      editorHeight: null,
      tall: false,
      freePos: null,
      boardFreePos: null,
      orbPos: null,
    };
  }
}

function saveStoredLayout(layout: StoredPodLayout): void {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(layout));
  } catch {
    // 隐私模式或受限存储下跳过布局记忆，不阻断写作。
  }
}

function clampPosition(
  pos: { x: number; y: number },
  stageWidth: number,
  stageHeight: number,
  podWidth: number,
  podHeight: number,
): { x: number; y: number } {
  const maxX = Math.max(STAGE_MARGIN, stageWidth - podWidth - STAGE_MARGIN);
  const maxY = Math.max(TOP_HUD_CLEARANCE, stageHeight - podHeight - STAGE_MARGIN);
  return {
    x: Math.round(Math.min(maxX, Math.max(STAGE_MARGIN, pos.x))),
    y: Math.round(Math.min(maxY, Math.max(TOP_HUD_CLEARANCE, pos.y))),
  };
}

/** 清理单个元素在物理动画期间写入的临时合成层行内样式。 */
function clearAnimStyles(
  surface: HTMLDivElement | null,
  inner: HTMLDivElement | null,
  orb: HTMLButtonElement | null,
  ripple: HTMLSpanElement | null,
): void {
  if (surface) {
    surface.style.position = '';
    surface.style.left = '';
    surface.style.top = '';
    surface.style.width = '';
    surface.style.height = '';
    surface.style.margin = '';
    surface.style.zIndex = '';
    surface.style.visibility = '';
    surface.style.pointerEvents = '';
    surface.style.transform = '';
    surface.style.transformOrigin = '';
    surface.style.clipPath = '';
    surface.style.opacity = '';
    surface.style.willChange = '';
  }
  if (inner) {
    inner.style.opacity = '';
    inner.style.transform = '';
  }
  if (orb) {
    orb.style.position = '';
    orb.style.left = '';
    orb.style.top = '';
    orb.style.zIndex = '';
    orb.style.visibility = '';
    orb.style.pointerEvents = '';
    orb.style.transform = '';
    orb.style.transformOrigin = '';
    orb.style.opacity = '';
    orb.style.willChange = '';
  }
  if (ripple) {
    ripple.style.opacity = '0';
    ripple.style.transform = 'scale(0.75)';
  }
}

/** 基于起止屏幕坐标计算方位感知二次贝塞尔控制点与飞行时长。 */
function computeArcControl(
  c1x: number,
  c1y: number,
  c2x: number,
  c2y: number,
  direction: 'collapse' | 'expand',
  stageRect: DOMRect,
): { ctrlX: number; ctrlY: number; distance: number; flyMs: number; dirX: number; dirY: number } {
  const dx = c2x - c1x;
  const dy = c2y - c1y;
  const distance = Math.hypot(dx, dy);
  const dirX = distance > 1 ? dx / distance : 0;
  const dirY = distance > 1 ? dy / distance : 1;

  // 飞行时长按跨越距离平滑自适应：近处 230ms，斜跨全屏 380ms
  const flyMs =
    direction === 'collapse'
      ? Math.min(390, Math.max(230, 210 + distance * 0.22))
      : Math.min(350, Math.max(220, 200 + distance * 0.19));

  let ctrlX = (c1x + c2x) / 2;
  let ctrlY = (c1y + c2y) / 2;

  if (Math.abs(dx) > 64) {
    // 任意横向角度（右上/正中/右下/底中）飞向左下角：形成自然轻盈的弧线起落
    const lift = Math.min(92, Math.max(26, distance * 0.16));
    ctrlY -= lift;
    ctrlX += direction === 'collapse' ? dx * 0.1 : -dx * 0.08;
  } else if (Math.abs(dy) > 36) {
    // 近垂直上下收放（居左默认位）：向画布内侧微弧滑落，避免紧贴边缘生硬直坠
    const bow = Math.min(44, Math.max(16, distance * 0.12));
    const stageMidX = stageRect.left + stageRect.width / 2;
    ctrlX += c1x < stageMidX ? bow : -bow;
  }

  ctrlX = Math.max(stageRect.left + 24, Math.min(stageRect.right - 24, ctrlX));
  ctrlY = Math.max(stageRect.top + 24, Math.min(stageRect.bottom - 24, ctrlY));

  return { ctrlX, ctrlY, distance, flyMs, dirX, dirY };
}

export interface FloatingEditorPodProps {
  stageRef: RefObject<HTMLDivElement | null>;
  date: string;
  isToday: boolean;
  boardTitle?: string;
  onBoardTitleChange?: (next: string) => void;
  onBoardTitleCommit?: () => void;
  saveState: string;
  saveStateLabel: string;
  wordCount: number;
  expanded: boolean;
  toggleShortcut: string;
  hasTimeline?: boolean;
  /** 独立思考画板模式：独立记忆专属停靠偏好（默认居底紧凑伴写条），避免打字超字数或切换聚焦时跨屏跳位。 */
  isBoardMode?: boolean;
  /** 节点局部聚焦态：隐藏自由写草稿字数，并将低频停靠/高度控件收纳进轻量布局菜单。 */
  isNodeFocused?: boolean;
  /** 右侧助手轨道（阅读器 / 卡片提问 / 导读）打开时，底置写作舱取消居中 translateX(-50%)。 */
  rightRailActive?: boolean;
  onToggleExpanded: () => void;
  onSafeInsetsChange: (insets: ViewportSafeInsets) => void;
  onDockPresetChange?: () => void;
  headerExtraSlot?: ReactNode;
  stateBarSlot?: ReactNode;
  conflictSlot?: ReactNode;
  children: ReactNode;
}

export function FloatingEditorPod({
  stageRef,
  date,
  isToday,
  boardTitle,
  onBoardTitleChange,
  onBoardTitleCommit,
  saveState,
  saveStateLabel,
  wordCount,
  expanded,
  toggleShortcut,
  hasTimeline = false,
  isBoardMode = false,
  isNodeFocused = false,
  rightRailActive = false,
  onToggleExpanded,
  onSafeInsetsChange,
  onDockPresetChange,
  headerExtraSlot,
  stateBarSlot,
  conflictSlot,
  children,
}: FloatingEditorPodProps) {
  const initialLayout = useMemo(() => readStoredLayout(), []);
  const [diaryDockMode, setDiaryDockMode] = useState<FloatingDockMode>(initialLayout.dockMode);
  const [boardDockMode, setBoardDockMode] = useState<FloatingDockMode>(
    initialLayout.boardDockMode ?? 'bottom',
  );
  const [leftWidth, setLeftWidth] = useState<number>(initialLayout.leftWidth);
  const [editorHeight, setEditorHeight] = useState<number | null>(initialLayout.editorHeight);
  const [tall, setTall] = useState<boolean>(initialLayout.tall);
  const [diaryFreePos, setDiaryFreePos] = useState<{ x: number; y: number } | null>(
    initialLayout.freePos,
  );
  const [boardFreePos, setBoardFreePos] = useState<{ x: number; y: number } | null>(
    initialLayout.boardFreePos ?? null,
  );
  const [orbPos, setOrbPos] = useState<{ x: number; y: number } | null>(initialLayout.orbPos);
  const dockMode = isBoardMode ? boardDockMode : diaryDockMode;
  const freePos = isBoardMode ? boardFreePos : diaryFreePos;
  const setDockMode = useCallback(
    (next: FloatingDockMode) => {
      if (isBoardMode) setBoardDockMode(next);
      else setDiaryDockMode(next);
    },
    [isBoardMode],
  );
  const setFreePos = useCallback(
    (next: { x: number; y: number } | null) => {
      if (isBoardMode) setBoardFreePos(next);
      else setDiaryFreePos(next);
    },
    [isBoardMode],
  );
  const [stageSize, setStageSize] = useState<{ width: number; height: number }>(() => ({
    width: typeof window !== 'undefined' ? window.innerWidth : 1280,
    height: typeof window !== 'undefined' ? window.innerHeight : 800,
  }));
  const [podSize, setPodSize] = useState<{ width: number; height: number }>({
    width: initialLayout.leftWidth,
    height: 360,
  });
  const [dragDelta, setDragDelta] = useState<{ dx: number; dy: number } | null>(null);
  const [orbDragDelta, setOrbDragDelta] = useState<{ dx: number; dy: number } | null>(null);
  const [layoutMenuOpen, setLayoutMenuOpen] = useState(false);
  const layoutMenuRef = useRef<HTMLDivElement>(null);
  const titleComposingRef = useRef(false);
  const titleLastCompEndRef = useRef(0);

  useEffect(() => {
    if (!isNodeFocused || !expanded) {
      setLayoutMenuOpen(false);
    }
  }, [isNodeFocused, expanded]);

  useEffect(() => {
    if (!layoutMenuOpen) return;
    const handlePointerDown = (event: PointerEvent) => {
      const target = event.target as Node | null;
      if (target && layoutMenuRef.current?.contains(target)) return;
      setLayoutMenuOpen(false);
    };
    const handleKeyDown = (event: KeyboardEvent) => {
      if (isImeKeyEvent(event)) return;
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        setLayoutMenuOpen(false);
      }
    };
    window.addEventListener('pointerdown', handlePointerDown);
    window.addEventListener('keydown', handleKeyDown, true);
    return () => {
      window.removeEventListener('pointerdown', handlePointerDown);
      window.removeEventListener('keydown', handleKeyDown, true);
    };
  }, [layoutMenuOpen]);
  const [resizeAxis, setResizeAxis] = useState<'none' | 'x' | 'y' | 'xy'>('none');
  const [collapsePullRatio, setCollapsePullRatio] = useState(0);
  const [collapseArmed, setCollapseArmed] = useState(false);
  const [isMorphing, setIsMorphing] = useState(false);

  const podRef = useRef<HTMLDivElement>(null);
  const surfaceRef = useRef<HTMLDivElement>(null);
  const innerRef = useRef<HTMLDivElement>(null);
  const orbRef = useRef<HTMLButtonElement>(null);
  const rippleRef = useRef<HTMLSpanElement>(null);
  const lastInsetsRef = useRef<ViewportSafeInsets | null>(null);
  const lastSurfaceScreenRectRef = useRef<ScreenRect | null>(null);
  const lastOrbScreenRectRef = useRef<ScreenRect | null>(null);
  const measureOrbScreenRectRef = useRef<() => ScreenRect>(() => ({
    left: ORB_DEFAULT_LEFT,
    top: 600,
    width: ORB_SIZE,
    height: ORB_SIZE,
  }));
  const prevExpandedRef = useRef(expanded);
  const rafRef = useRef<number>(0);
  const orbDraggedRef = useRef(false);
  const expandedRef = useRef(expanded);
  expandedRef.current = expanded;

  const isCompact = stageSize.width <= COMPACT_BREAKPOINT;
  const effectiveDock: FloatingDockMode = isCompact ? 'bottom' : dockMode;

  const maxEditorHeight = useMemo(() => {
    const reserve = effectiveDock === 'bottom' ? 248 : 230;
    return Math.max(MIN_EDITOR_HEIGHT + 120, stageSize.height - reserve);
  }, [effectiveDock, stageSize.height]);

  const effectiveEditorHeight = useMemo(() => {
    if (editorHeight !== null) {
      return Math.min(maxEditorHeight, Math.max(MIN_EDITOR_HEIGHT, editorHeight));
    }
    if (isBoardMode && effectiveDock === 'bottom' && !tall) {
      return 104;
    }
    return null;
  }, [editorHeight, maxEditorHeight, isBoardMode, effectiveDock, tall]);

  useEffect(() => {
    saveStoredLayout({
      dockMode: diaryDockMode,
      boardDockMode,
      leftWidth,
      editorHeight,
      tall,
      freePos: diaryFreePos,
      boardFreePos,
      orbPos,
    });
  }, [diaryDockMode, boardDockMode, leftWidth, editorHeight, tall, diaryFreePos, boardFreePos, orbPos]);

  useEffect(() => {
    const stageEl = stageRef.current;
    if (!stageEl) return;
    const syncStage = () => {
      const rect = stageEl.getBoundingClientRect();
      if (rect.width > 0 && rect.height > 0) {
        setStageSize((prev) =>
          Math.abs(prev.width - rect.width) > 1 || Math.abs(prev.height - rect.height) > 1
            ? { width: Math.round(rect.width), height: Math.round(rect.height) }
            : prev,
        );
      }
    };
    syncStage();
    if (typeof ResizeObserver === 'undefined') {
      window.addEventListener('resize', syncStage);
      return () => window.removeEventListener('resize', syncStage);
    }
    const ro = new ResizeObserver(syncStage);
    ro.observe(stageEl);
    return () => ro.disconnect();
  }, [stageRef]);

  const clampedFreePos = useMemo(() => {
    if (!freePos || isCompact) return null;
    return clampPosition(
      freePos,
      stageSize.width,
      stageSize.height,
      Math.min(leftWidth, Math.max(280, stageSize.width - STAGE_MARGIN * 2)),
      Math.min(podSize.height, Math.max(200, stageSize.height - TOP_HUD_CLEARANCE - STAGE_MARGIN)),
    );
  }, [freePos, isCompact, stageSize.width, stageSize.height, leftWidth, podSize.height]);

  const clampedOrbPos = useMemo(() => {
    if (!orbPos || isCompact) return null;
    return clampPosition(orbPos, stageSize.width, stageSize.height, ORB_SIZE, ORB_SIZE);
  }, [orbPos, isCompact, stageSize.width, stageSize.height]);

  /** 获取当前左下角（或自定义停靠）悬浮球的精确屏幕视口坐标。 */
  const measureOrbScreenRect = useCallback((): ScreenRect => {
    if (orbRef.current && !expandedRef.current) {
      const r = orbRef.current.getBoundingClientRect();
      if (r.width > 20 && r.height > 20) {
        const measured = { left: r.left, top: r.top, width: ORB_SIZE, height: ORB_SIZE };
        lastOrbScreenRectRef.current = measured;
        return measured;
      }
    }
    const stageRect = stageRef.current?.getBoundingClientRect();
    if (stageRect) {
      if (!isCompact && clampedOrbPos) {
        return {
          left: stageRect.left + clampedOrbPos.x,
          top: stageRect.top + clampedOrbPos.y,
          width: ORB_SIZE,
          height: ORB_SIZE,
        };
      }
      const left = isCompact ? 10 : ORB_DEFAULT_LEFT;
      const bottom = isCompact ? 8 : ORB_DEFAULT_BOTTOM;
      return {
        left: stageRect.left + left,
        top: stageRect.top + Math.max(TOP_HUD_CLEARANCE, stageRect.height - bottom - ORB_SIZE),
        width: ORB_SIZE,
        height: ORB_SIZE,
      };
    }
    if (lastOrbScreenRectRef.current) return lastOrbScreenRectRef.current;
    return { left: ORB_DEFAULT_LEFT, top: Math.max(80, window.innerHeight - ORB_DEFAULT_BOTTOM - ORB_SIZE), width: ORB_SIZE, height: ORB_SIZE };
  }, [stageRef, isCompact, clampedOrbPos]);
  measureOrbScreenRectRef.current = measureOrbScreenRect;

  /** 实时捕获展开态面板的精确屏幕视口坐标（保证任何停靠/拖拽角度起飞 0px 偏移）。 */
  const captureSurfaceScreenRect = useCallback((): ScreenRect | null => {
    const surfaceEl = surfaceRef.current;
    if (surfaceEl && expandedRef.current && rafRef.current === 0) {
      const r = surfaceEl.getBoundingClientRect();
      if (r.width > 60 && r.height > 60) {
        const measured = { left: r.left, top: r.top, width: r.width, height: r.height };
        lastSurfaceScreenRectRef.current = measured;
        return measured;
      }
    }
    return lastSurfaceScreenRectRef.current;
  }, []);

  useEffect(() => {
    const surfaceEl = surfaceRef.current;
    if (!surfaceEl || typeof ResizeObserver === 'undefined') return;
    const syncPod = () => {
      if (!expandedRef.current || rafRef.current !== 0) return;
      const rect = surfaceEl.getBoundingClientRect();
      if (rect.width > 60 && rect.height > 60) {
        setPodSize((prev) =>
          Math.abs(prev.width - rect.width) > 2 || Math.abs(prev.height - rect.height) > 2
            ? { width: Math.round(rect.width), height: Math.round(rect.height) }
            : prev,
        );
        lastSurfaceScreenRectRef.current = {
          left: rect.left,
          top: rect.top,
          width: rect.width,
          height: rect.height,
        };
      }
    };
    syncPod();
    const ro = new ResizeObserver(syncPod);
    ro.observe(surfaceEl);
    return () => ro.disconnect();
  }, [expanded, effectiveDock, tall, effectiveEditorHeight, clampedFreePos, leftWidth]);

  // 每次展开位置变化（含拖拽、窗口改变、停靠切换）在绘制后刷新屏幕矩形，确保 ⌘\ 收起同样精确
  useLayoutEffect(() => {
    if (!expanded || rafRef.current !== 0) return;
    const surfaceEl = surfaceRef.current;
    if (!surfaceEl) return;
    const r = surfaceEl.getBoundingClientRect();
    if (r.width > 60 && r.height > 60) {
      lastSurfaceScreenRectRef.current = { left: r.left, top: r.top, width: r.width, height: r.height };
    }
  }, [expanded, effectiveDock, clampedFreePos, leftWidth, effectiveEditorHeight, tall, stageSize]);

  // 核心：单连续 120fps GPU 物理形变引擎（零多段顿挫、零空壳硬切、零 React 交接停顿）
  useLayoutEffect(() => {
    const prev = prevExpandedRef.current;
    prevExpandedRef.current = expanded;
    if (prev === expanded) return;

    if (rafRef.current) {
      cancelAnimationFrame(rafRef.current);
      rafRef.current = 0;
    }

    const surface = surfaceRef.current;
    const inner = innerRef.current;
    const orb = orbRef.current;
    const ripple = rippleRef.current;
    const stageEl = stageRef.current;

    const prefersReduced =
      typeof window !== 'undefined' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    if (prefersReduced || !surface || !orb || !stageEl) {
      clearAnimStyles(surface, inner, orb, ripple);
      setIsMorphing(false);
      return;
    }

    const stageRect = stageEl.getBoundingClientRect();

    if (!expanded) {
      // —— 任意位置面板 → 左下角球形收拢（解析贝塞尔弧线 + GPU clip-path 圆化 + 落地欠阻尼过缩回弹） ——
      const fromRect = lastSurfaceScreenRectRef.current;
      const toRect = measureOrbScreenRectRef.current();
      if (!fromRect || fromRect.width < 60 || fromRect.height < 60) {
        clearAnimStyles(surface, inner, orb, ripple);
        setIsMorphing(false);
        return;
      }

      const c1x = fromRect.left + fromRect.width / 2;
      const c1y = fromRect.top + fromRect.height / 2;
      const c2x = toRect.left + ORB_SIZE / 2;
      const c2y = toRect.top + ORB_SIZE / 2;
      const shortSide = Math.min(fromRect.width, fromRect.height);
      const targetScale = ORB_SIZE / shortSide;
      const halfExcessX = (fromRect.width - shortSide) / 2;
      const halfExcessY = (fromRect.height - shortSide) / 2;

      const { ctrlX, ctrlY, flyMs, dirX, dirY } = computeArcControl(
        c1x,
        c1y,
        c2x,
        c2y,
        'collapse',
        stageRect,
      );
      // 球体在抵达左下角最后 18% 时就带着速度撞入弹性区间，动能无缝转为过度缩小与回弹
      const bounceStartMs = flyMs * 0.84;
      const bounceDurationMs = 520;
      const totalMs = bounceStartMs + bounceDurationMs;

      // 在浏览器首帧 paint 之前，同步将真实面板锁定在原屏幕像素坐标（0px 瞬移！）
      setIsMorphing(true);
      surface.style.position = 'fixed';
      surface.style.left = `${fromRect.left}px`;
      surface.style.top = `${fromRect.top}px`;
      surface.style.width = `${fromRect.width}px`;
      surface.style.height = `${fromRect.height}px`;
      surface.style.margin = '0';
      surface.style.zIndex = '48';
      surface.style.visibility = 'visible';
      surface.style.pointerEvents = 'none';
      surface.style.transformOrigin = '50% 50%';
      surface.style.willChange = 'transform, clip-path, opacity';

      orb.style.position = 'fixed';
      orb.style.left = `${toRect.left}px`;
      orb.style.top = `${toRect.top}px`;
      orb.style.zIndex = '49';
      orb.style.visibility = 'visible';
      orb.style.pointerEvents = 'auto';
      orb.style.transformOrigin = '50% 50%';
      orb.style.opacity = '0';
      orb.style.willChange = 'transform, opacity';

      const startAt = performance.now();

      const applyCollapseFrame = (elapsedMs: number) => {
        const flyRaw = clamp01(elapsedMs / flyMs);
        // 单段连续缓动：起飞柔顺、中段轻快、撞入左下角时保持饱满冲量而非提前刹死
        const u = cubicBezierAt(flyRaw, 0.34, 0.04, 0.22, 1);
        const inv = 1 - u;
        const cx = inv * inv * c1x + 2 * inv * u * ctrlX + u * u * c2x;
        const cy = inv * inv * c1y + 2 * inv * u * ctrlY + u * u * c2y;

        // 落地欠阻尼谐振子：s(τ) = 1 - 0.44 * e^(-6.8τ) * sin(21.5τ)
        // 极值精确：过度缩小至 ~0.71 → 弹性过冲至 ~1.11 → 微阻尼收敛 0.96 → 1.00
        let bounceMain = 1;
        let squashX = 1;
        let squashY = 1;
        if (elapsedMs > bounceStartMs) {
          const tau = (elapsedMs - bounceStartMs) / 1000;
          const wave = Math.exp(-6.8 * tau) * Math.sin(21.5 * tau);
          bounceMain = 1 - 0.44 * wave;
          // 沿入射方位叠加极克制的 5% 惯性微挤压，强化落地触感
          const impactBias = -0.055 * wave;
          squashX = bounceMain * (1 + impactBias * Math.abs(dirX) - impactBias * 0.4 * Math.abs(dirY));
          squashY = bounceMain * (1 + impactBias * Math.abs(dirY) - impactBias * 0.4 * Math.abs(dirX));
        }

        // 1) 真实输入框本体：等比缩向 54px + GPU clip-path 裁成绝对正圆，前 42% 柔和淡出文字
        const clipP = easeOutQuad(flyRaw);
        const scaleP = easeOutCubic(flyRaw);
        const curScale = 1 + (targetScale - 1) * scaleP;
        const clipX = halfExcessX * clipP;
        const clipY = halfExcessY * clipP;
        const roundR = 18 + (shortSide / 2 - 18) * Math.pow(flyRaw, 0.85);
        const surfaceAlpha = flyRaw < 0.62 ? 1 : clamp01(1 - (flyRaw - 0.62) / 0.32);

        if (surfaceAlpha > 0.004) {
          surface.style.visibility = 'visible';
          surface.style.opacity = surfaceAlpha.toFixed(3);
          surface.style.clipPath = `inset(${clipY.toFixed(1)}px ${clipX.toFixed(1)}px ${clipY.toFixed(1)}px ${clipX.toFixed(1)}px round ${roundR.toFixed(1)}px)`;
          surface.style.transform = `translate3d(${(cx - c1x).toFixed(2)}px, ${(cy - c1y).toFixed(2)}px, 0) scale(${(curScale * squashX).toFixed(4)}, ${(curScale * squashY).toFixed(4)})`;
          if (inner) {
            const innerAlpha = clamp01(1 - flyRaw / 0.42);
            inner.style.opacity = innerAlpha.toFixed(3);
            inner.style.transform = `scale(${(1 - (1 - innerAlpha) * 0.06).toFixed(4)})`;
          }
        } else {
          surface.style.visibility = 'hidden';
          surface.style.opacity = '0';
        }

        // 2) 真悬浮球：从 50% 起与飞行中的圆球同心同行融合进场，无停顿直接承接过缩回弹
        const orbAlpha = flyRaw < 0.46 ? 0 : clamp01((flyRaw - 0.46) / 0.36);
        const orbTrackScale = (curScale * shortSide) / ORB_SIZE;
        orb.style.opacity = orbAlpha.toFixed(3);
        orb.style.transform = `translate3d(${(cx - c2x).toFixed(2)}px, ${(cy - c2y).toFixed(2)}px, 0) scale(${(orbTrackScale * squashX).toFixed(4)}, ${(orbTrackScale * squashY).toFixed(4)})`;

        // 3) 过缩回弹外圈紫光细环涟漪
        if (ripple) {
          if (elapsedMs > bounceStartMs + 35) {
            const rp = clamp01((elapsedMs - bounceStartMs - 35) / 420);
            const rScale = 0.72 + easeOutCubic(rp) * 0.98;
            const rAlpha = rp < 0.16 ? (rp / 0.16) * 0.65 : (1 - (rp - 0.16) / 0.84) * 0.65;
            ripple.style.opacity = Math.max(0, rAlpha).toFixed(3);
            ripple.style.transform = `scale(${rScale.toFixed(3)})`;
          } else {
            ripple.style.opacity = '0';
          }
        }
      };

      // 首帧同步落盘，保证 0ms 零闪烁
      applyCollapseFrame(0);

      const tick = (now: number) => {
        const elapsed = now - startAt;
        if (elapsed >= totalMs) {
          rafRef.current = 0;
          clearAnimStyles(surface, inner, orb, ripple);
          setIsMorphing(false);
          return;
        }
        applyCollapseFrame(elapsed);
        rafRef.current = requestAnimationFrame(tick);
      };
      rafRef.current = requestAnimationFrame(tick);
    } else {
      // —— 左下角悬浮球 → 蓄力轻压后沿反向弧线弹射飞回原位置舒展成完整面板 ——
      // 先清除可能的旧动画样式以测量展开目标的真实屏幕位置
      clearAnimStyles(surface, inner, orb, ripple);
      const targetRectRaw = surface.getBoundingClientRect();
      const fromOrb = lastOrbScreenRectRef.current ?? measureOrbScreenRectRef.current();
      if (targetRectRaw.width < 60 || targetRectRaw.height < 60) {
        setIsMorphing(false);
        return;
      }
      const toRect: ScreenRect = {
        left: targetRectRaw.left,
        top: targetRectRaw.top,
        width: targetRectRaw.width,
        height: targetRectRaw.height,
      };
      lastSurfaceScreenRectRef.current = toRect;

      const c1x = fromOrb.left + ORB_SIZE / 2;
      const c1y = fromOrb.top + ORB_SIZE / 2;
      const c2x = toRect.left + toRect.width / 2;
      const c2y = toRect.top + toRect.height / 2;
      const shortSide = Math.min(toRect.width, toRect.height);
      const startScale = ORB_SIZE / shortSide;
      const halfExcessX = (toRect.width - shortSide) / 2;
      const halfExcessY = (toRect.height - shortSide) / 2;

      const { ctrlX, ctrlY, flyMs } = computeArcControl(c1x, c1y, c2x, c2y, 'expand', stageRect);
      const settleMs = 190;
      const totalMs = flyMs + settleMs;

      setIsMorphing(true);
      surface.style.position = 'fixed';
      surface.style.left = `${toRect.left}px`;
      surface.style.top = `${toRect.top}px`;
      surface.style.width = `${toRect.width}px`;
      surface.style.height = `${toRect.height}px`;
      surface.style.margin = '0';
      surface.style.zIndex = '48';
      surface.style.visibility = 'visible';
      surface.style.pointerEvents = 'auto';
      surface.style.transformOrigin = '50% 50%';
      surface.style.willChange = 'transform, clip-path, opacity';

      orb.style.position = 'fixed';
      orb.style.left = `${fromOrb.left}px`;
      orb.style.top = `${fromOrb.top}px`;
      orb.style.zIndex = '49';
      orb.style.visibility = 'visible';
      orb.style.pointerEvents = 'none';
      orb.style.transformOrigin = '50% 50%';
      orb.style.willChange = 'transform, opacity';

      const startAt = performance.now();

      const applyExpandFrame = (elapsedMs: number) => {
        const flyRaw = clamp01(elapsedMs / flyMs);
        const u = cubicBezierAt(flyRaw, 0.22, 1, 0.32, 1);
        const inv = 1 - u;
        const cx = inv * inv * c1x + 2 * inv * u * ctrlX + u * u * c2x;
        const cy = inv * inv * c1y + 2 * inv * u * ctrlY + u * u * c2y;

        // 抵达目标位时叠加极克制的 2.2% 舒展微回弹（有呼吸感，绝不晃眼）
        let settleScale = 1;
        if (elapsedMs > flyMs * 0.8) {
          const tau = (elapsedMs - flyMs * 0.8) / 1000;
          settleScale = 1 + 0.032 * Math.exp(-11 * tau) * Math.sin(19 * tau);
        }

        const expandP = easeOutCubic(flyRaw);
        const curScale = startScale + (1 - startScale) * expandP;
        const clipRemain = 1 - easeOutCubic(Math.max(0, (flyRaw - 0.12) / 0.88));
        const clipX = halfExcessX * clipRemain;
        const clipY = halfExcessY * clipRemain;
        const roundR = 18 + (shortSide / 2 - 18) * Math.pow(clipRemain, 1.15);

        const surfaceAlpha = clamp01((flyRaw - 0.08) / 0.26);
        surface.style.opacity = surfaceAlpha.toFixed(3);
        surface.style.clipPath =
          clipRemain > 0.002
            ? `inset(${clipY.toFixed(1)}px ${clipX.toFixed(1)}px ${clipY.toFixed(1)}px ${clipX.toFixed(1)}px round ${roundR.toFixed(1)}px)`
            : 'none';
        surface.style.transform = `translate3d(${(cx - c2x).toFixed(2)}px, ${(cy - c2y).toFixed(2)}px, 0) scale(${(curScale * settleScale).toFixed(4)})`;

        if (inner) {
          const innerAlpha = clamp01((flyRaw - 0.36) / 0.52);
          inner.style.opacity = innerAlpha.toFixed(3);
          inner.style.transform = `scale(${(0.96 + innerAlpha * 0.04).toFixed(4)})`;
        }

        // 悬浮球跟飞并在前 35% 柔和融解进撑开的面板中
        const orbAlpha = clamp01(1 - flyRaw / 0.34);
        if (orbAlpha > 0.004) {
          orb.style.visibility = 'visible';
          orb.style.opacity = orbAlpha.toFixed(3);
          const orbTrackScale = (curScale * shortSide) / ORB_SIZE;
          orb.style.transform = `translate3d(${(cx - c1x).toFixed(2)}px, ${(cy - c1y).toFixed(2)}px, 0) scale(${orbTrackScale.toFixed(4)})`;
        } else {
          orb.style.visibility = 'hidden';
          orb.style.opacity = '0';
        }
      };

      applyExpandFrame(0);

      const tick = (now: number) => {
        const elapsed = now - startAt;
        if (elapsed >= totalMs) {
          rafRef.current = 0;
          clearAnimStyles(surface, inner, orb, ripple);
          setIsMorphing(false);
          return;
        }
        applyExpandFrame(elapsed);
        rafRef.current = requestAnimationFrame(tick);
      };
      rafRef.current = requestAnimationFrame(tick);
    }

    return () => {
      if (rafRef.current) {
        cancelAnimationFrame(rafRef.current);
        rafRef.current = 0;
      }
      clearAnimStyles(surface, inner, orb, ripple);
    };
  }, [expanded, stageRef]);

  // 动态计算未被悬浮写作舱遮挡的视口安全边距，供 ReactFlow fitView 避让对焦
  useEffect(() => {
    if (dragDelta || resizeAxis !== 'none' || isMorphing) return;
    const baseTop = hasTimeline ? 116 : 76;
    const baseBottom = isCompact ? 64 : 108;
    const next: ViewportSafeInsets = {
      top: baseTop,
      right: 36,
      bottom: baseBottom,
      left: 36,
    };

    if (expanded && !isCompact) {
      if (effectiveDock === 'left') {
        const usableLeft = Math.min(
          Math.round(podSize.width + STAGE_MARGIN + 24),
          Math.max(36, Math.round(stageSize.width - 280)),
        );
        next.left = Math.max(next.left, usableLeft);
      } else if (effectiveDock === 'bottom') {
        const usableBottom = Math.min(
          Math.round(podSize.height + BOTTOM_DOCK_CLEARANCE + 24),
          Math.max(baseBottom, Math.round(stageSize.height - 220)),
        );
        next.bottom = Math.max(next.bottom, usableBottom);
      } else if (effectiveDock === 'free' && clampedFreePos) {
        const centerX = clampedFreePos.x + podSize.width / 2;
        const centerY = clampedFreePos.y + podSize.height / 2;
        if (centerX < stageSize.width * 0.45 && stageSize.width - (clampedFreePos.x + podSize.width) >= 280) {
          next.left = Math.max(next.left, Math.round(clampedFreePos.x + podSize.width + 24));
        } else if (centerX > stageSize.width * 0.55 && clampedFreePos.x >= 280) {
          next.right = Math.max(next.right, Math.round(stageSize.width - clampedFreePos.x + 24));
        } else if (centerY > stageSize.height * 0.52 && clampedFreePos.y >= 220) {
          next.bottom = Math.max(next.bottom, Math.round(stageSize.height - clampedFreePos.y + 24));
        }
      }
    } else if (!expanded) {
      next.bottom = Math.max(next.bottom, 76);
    }

    const prev = lastInsetsRef.current;
    if (
      !prev ||
      prev.top !== next.top ||
      prev.right !== next.right ||
      prev.bottom !== next.bottom ||
      prev.left !== next.left
    ) {
      lastInsetsRef.current = next;
      onSafeInsetsChange(next);
    }
  }, [
    dragDelta,
    resizeAxis,
    isMorphing,
    expanded,
    isCompact,
    effectiveDock,
    hasTimeline,
    podSize.width,
    podSize.height,
    stageSize.width,
    stageSize.height,
    clampedFreePos,
    onSafeInsetsChange,
  ]);

  const handleDragStart = useCallback(
    (event: ReactPointerEvent<HTMLDivElement>) => {
      if (isCompact || !expanded || isMorphing) return;
      const target = event.target as HTMLElement | null;
      if (target?.closest('button, a, input, textarea, select, [role="menu"]')) return;
      const stageEl = stageRef.current;
      const podEl = podRef.current;
      if (!stageEl || !podEl) return;

      event.preventDefault();
      const stageRect = stageEl.getBoundingClientRect();
      const podRect = podEl.getBoundingClientRect();
      const originX = podRect.left - stageRect.left;
      const originY = podRect.top - stageRect.top;
      const startClientX = event.clientX;
      const startClientY = event.clientY;
      let latestDx = 0;
      let latestDy = 0;

      const onMove = (moveEvent: PointerEvent) => {
        latestDx = moveEvent.clientX - startClientX;
        latestDy = moveEvent.clientY - startClientY;
        setDragDelta({ dx: latestDx, dy: latestDy });
      };

      const onUp = () => {
        window.removeEventListener('pointermove', onMove);
        window.removeEventListener('pointerup', onUp);
        setDragDelta(null);
        if (Math.hypot(latestDx, latestDy) >= 4) {
          const nextPos = clampPosition(
            { x: originX + latestDx, y: originY + latestDy },
            stageRect.width,
            stageRect.height,
            podRect.width,
            podRect.height,
          );
          setFreePos(nextPos);
          setDockMode('free');
          lastSurfaceScreenRectRef.current = {
            left: stageRect.left + nextPos.x,
            top: stageRect.top + nextPos.y,
            width: podRect.width,
            height: podRect.height,
          };
        }
      };

      window.addEventListener('pointermove', onMove);
      window.addEventListener('pointerup', onUp);
    },
    [isCompact, expanded, isMorphing, stageRef, setFreePos, setDockMode],
  );

  const measureCurrentEditorHeight = useCallback((): number => {
    const stackOrTextarea = surfaceRef.current?.querySelector<HTMLElement>('.tg-cell-stack, .diary-input');
    if (stackOrTextarea && stackOrTextarea.getBoundingClientRect().height > 0) {
      return Math.round(stackOrTextarea.getBoundingClientRect().height);
    }
    if (effectiveEditorHeight !== null) return effectiveEditorHeight;
    return effectiveDock === 'bottom' ? DEFAULT_BOTTOM_HEIGHT : DEFAULT_LEFT_HEIGHT;
  }, [effectiveEditorHeight, effectiveDock]);

  const handleResizeWidthStart = useCallback(
    (event: ReactPointerEvent<HTMLDivElement>) => {
      if (isCompact || !expanded || effectiveDock === 'bottom' || isMorphing) return;
      event.preventDefault();
      event.stopPropagation();
      const startX = event.clientX;
      const startWidth = leftWidth;
      setResizeAxis('x');

      const onMove = (moveEvent: PointerEvent) => {
        const maxAllowed = Math.min(MAX_LEFT_WIDTH, Math.max(MIN_LEFT_WIDTH, stageSize.width - 120));
        const nextWidth = Math.round(
          Math.min(maxAllowed, Math.max(MIN_LEFT_WIDTH, startWidth + (moveEvent.clientX - startX))),
        );
        setLeftWidth(nextWidth);
      };

      const onUp = () => {
        setResizeAxis('none');
        window.removeEventListener('pointermove', onMove);
        window.removeEventListener('pointerup', onUp);
      };

      window.addEventListener('pointermove', onMove);
      window.addEventListener('pointerup', onUp);
    },
    [isCompact, expanded, effectiveDock, isMorphing, leftWidth, stageSize.width],
  );

  /** 上下高度拉伸（居左/自由拖底边，居底拖顶边）；继续压缩超过阈值可蓄力收拢成球。 */
  const handleResizeVerticalStart = useCallback(
    (direction: 'bottom' | 'top', includeWidth = false) =>
      (event: ReactPointerEvent<HTMLDivElement>) => {
        if (!expanded || isMorphing) return;
        if (includeWidth && (isCompact || effectiveDock === 'bottom')) return;
        event.preventDefault();
        event.stopPropagation();
        const startX = event.clientX;
        const startY = event.clientY;
        const startWidth = leftWidth;
        const startHeight = measureCurrentEditorHeight();
        let armed = false;

        setResizeAxis(includeWidth ? 'xy' : 'y');
        setCollapsePullRatio(0);
        setCollapseArmed(false);

        const onMove = (moveEvent: PointerEvent) => {
          const dy = moveEvent.clientY - startY;
          const signedDelta = direction === 'bottom' ? dy : -dy;
          const rawHeight = startHeight + signedDelta;

          if (rawHeight < MIN_EDITOR_HEIGHT) {
            const overshoot = MIN_EDITOR_HEIGHT - rawHeight;
            const ratio = Math.min(1, overshoot / COLLAPSE_PULL_OVERSHOOT);
            armed = overshoot >= COLLAPSE_PULL_OVERSHOOT;
            setEditorHeight(MIN_EDITOR_HEIGHT);
            setTall(false);
            setCollapsePullRatio(ratio);
            setCollapseArmed(armed);
          } else {
            armed = false;
            setCollapsePullRatio(0);
            setCollapseArmed(false);
            const clampedHeight = Math.round(Math.min(maxEditorHeight, rawHeight));
            setEditorHeight(clampedHeight);
            setTall(clampedHeight >= maxEditorHeight - 28);
          }

          if (includeWidth) {
            const maxAllowed = Math.min(MAX_LEFT_WIDTH, Math.max(MIN_LEFT_WIDTH, stageSize.width - 120));
            const nextWidth = Math.round(
              Math.min(maxAllowed, Math.max(MIN_LEFT_WIDTH, startWidth + (moveEvent.clientX - startX))),
            );
            setLeftWidth(nextWidth);
          }
        };

        const onUp = () => {
          window.removeEventListener('pointermove', onMove);
          window.removeEventListener('pointerup', onUp);
          setResizeAxis('none');
          setCollapsePullRatio(0);
          setCollapseArmed(false);
          if (armed && expandedRef.current) {
            captureSurfaceScreenRect();
            setEditorHeight(Math.max(MIN_EDITOR_HEIGHT + 40, startHeight));
            onToggleExpanded();
          }
        };

        window.addEventListener('pointermove', onMove);
        window.addEventListener('pointerup', onUp);
      },
    [
      expanded,
      isMorphing,
      isCompact,
      effectiveDock,
      leftWidth,
      measureCurrentEditorHeight,
      maxEditorHeight,
      stageSize.width,
      captureSurfaceScreenRect,
      onToggleExpanded,
    ],
  );

  const handleResetHeight = useCallback(() => {
    setEditorHeight(null);
    setTall(false);
  }, []);

  /** 最小化悬浮球支持自由拖拽停靠任意角落；短点则沿弧线飞回原位展开。 */
  const handleOrbPointerDown = useCallback(
    (event: ReactPointerEvent<HTMLButtonElement>) => {
      if (isCompact || expanded || isMorphing || event.button !== 0) return;
      const stageEl = stageRef.current;
      const orbEl = orbRef.current;
      if (!stageEl || !orbEl) return;

      const stageRect = stageEl.getBoundingClientRect();
      const orbRect = orbEl.getBoundingClientRect();
      const originX = orbRect.left - stageRect.left;
      const originY = orbRect.top - stageRect.top;
      const startClientX = event.clientX;
      const startClientY = event.clientY;
      let latestDx = 0;
      let latestDy = 0;
      let moved = false;

      const onMove = (moveEvent: PointerEvent) => {
        latestDx = moveEvent.clientX - startClientX;
        latestDy = moveEvent.clientY - startClientY;
        if (!moved && Math.hypot(latestDx, latestDy) >= 5) {
          moved = true;
          orbDraggedRef.current = true;
        }
        if (moved) {
          setOrbDragDelta({ dx: latestDx, dy: latestDy });
        }
      };

      const onUp = () => {
        window.removeEventListener('pointermove', onMove);
        window.removeEventListener('pointerup', onUp);
        setOrbDragDelta(null);
        if (moved) {
          const nextPos = clampPosition(
            { x: originX + latestDx, y: originY + latestDy },
            stageRect.width,
            stageRect.height,
            ORB_SIZE,
            ORB_SIZE,
          );
          setOrbPos(nextPos);
          lastOrbScreenRectRef.current = {
            left: stageRect.left + nextPos.x,
            top: stageRect.top + nextPos.y,
            width: ORB_SIZE,
            height: ORB_SIZE,
          };
          window.setTimeout(() => {
            orbDraggedRef.current = false;
          }, 0);
        }
      };

      window.addEventListener('pointermove', onMove);
      window.addEventListener('pointerup', onUp);
    },
    [isCompact, expanded, isMorphing, stageRef, setFreePos, setDockMode],
  );

  const switchDock = useCallback(
    (mode: 'left' | 'bottom') => {
      playUiSound('pill');
      setDockMode(mode);
      setFreePos(null);
      setEditorHeight(null);
      if (mode === 'bottom') setTall(false);
      onDockPresetChange?.();
    },
    [onDockPresetChange, setDockMode, setFreePos],
  );

  const toggleTall = useCallback(() => {
    setTall((prev) => {
      const next = !prev;
      setEditorHeight(next ? maxEditorHeight : null);
      return next;
    });
  }, [maxEditorHeight]);

  const podStyle = useMemo<CSSProperties | undefined>(() => {
    const style: CSSProperties = {};
    if (effectiveEditorHeight !== null) {
      (style as Record<string, string>)['--pod-editor-height'] = `${effectiveEditorHeight}px`;
    }
    if (!expanded) {
      if (!isCompact && clampedOrbPos) {
        style.left = `${clampedOrbPos.x}px`;
        style.top = `${clampedOrbPos.y}px`;
        style.bottom = 'auto';
      }
      if (orbDragDelta) {
        style.transform = `translate3d(${orbDragDelta.dx}px, ${orbDragDelta.dy}px, 0)`;
      }
      return style;
    }
    if (isCompact) return style;

    if (effectiveDock === 'left' || effectiveDock === 'free') {
      style.width = `${Math.min(leftWidth, Math.max(280, stageSize.width - STAGE_MARGIN * 2))}px`;
    }
    if (effectiveDock === 'free' && clampedFreePos) {
      style.left = `${clampedFreePos.x}px`;
      style.top = `${clampedFreePos.y}px`;
    }
    if (dragDelta) {
      style.transform =
        effectiveDock === 'bottom' && !rightRailActive
          ? `translate3d(calc(-50% + ${dragDelta.dx}px), ${dragDelta.dy}px, 0)`
          : `translate3d(${dragDelta.dx}px, ${dragDelta.dy}px, 0)`;
    }
    return style;
  }, [
    expanded,
    isCompact,
    effectiveDock,
    rightRailActive,
    leftWidth,
    stageSize.width,
    clampedFreePos,
    clampedOrbPos,
    dragDelta,
    orbDragDelta,
    effectiveEditorHeight,
  ]);

  const shellClassName = [
    'floating-editor-pod',
    expanded ? 'floating-editor-pod--expanded' : 'floating-editor-pod--minimized',
    `floating-editor-pod--dock-${effectiveDock}`,
    tall && expanded && !isCompact ? 'floating-editor-pod--tall' : '',
    isCompact ? 'floating-editor-pod--compact' : '',
    dragDelta || orbDragDelta ? 'is-dragging' : '',
    resizeAxis !== 'none' ? 'is-resizing' : '',
    collapseArmed ? 'is-collapse-armed' : '',
    isMorphing ? 'is-morphing' : '',
  ]
    .filter(Boolean)
    .join(' ');

  const pullStyle: CSSProperties | undefined =
    collapsePullRatio > 0 && !isMorphing
      ? {
          transform: `scale(${(1 - collapsePullRatio * 0.065).toFixed(4)})`,
          borderRadius: `${Math.round(18 + collapsePullRatio * 14)}px`,
        }
      : undefined;

  const orbOnRight = Boolean(
    !isCompact && clampedOrbPos && clampedOrbPos.x + ORB_SIZE / 2 > stageSize.width * 0.56,
  );
  const dockCapsule = useSlidingCapsule(
    effectiveDock === 'left' || effectiveDock === 'bottom' ? effectiveDock : null,
  );

  return (
    <div
      ref={podRef}
      className={shellClassName}
      style={podStyle}
      data-pod-state={expanded ? (tall ? 'tall' : 'normal') : 'minimized'}
      data-dock-mode={effectiveDock}
    >
      {/* 悬浮球常驻 DOM，在收拢/展开 rAF 中与面板同心融解，零挂载闪烁 */}
      <button
        ref={orbRef}
        type="button"
        className={`floating-pod-pill floating-pod-orb${expanded && !isMorphing ? ' is-orb-hidden' : ''}`}
        data-orb-side={orbOnRight ? 'right' : 'left'}
        aria-hidden={expanded}
        tabIndex={expanded ? -1 : 0}
        onPointerDown={handleOrbPointerDown}
        onClick={() => {
          if (orbDraggedRef.current) return;
          measureOrbScreenRect();
          onToggleExpanded();
        }}
        title={`展开输入框（${toggleShortcut}）· 可拖拽移动球体`}
        aria-label={`展开悬浮写作舱（${boardTitle !== undefined ? (boardTitle.trim() || '未命名思考画板') : date}，${wordCount} 字）`}
      >
        <span ref={rippleRef} className="floating-pod-orb-ripple" aria-hidden="true" />
        <span className="floating-pod-orb-core" aria-hidden="true">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
            <path d="M12 20h9" />
            <path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z" />
          </svg>
        </span>
        <span className={`floating-pod-save-dot floating-pod-save-dot--${saveState} floating-pod-orb-dot`} aria-hidden="true" />
        {wordCount > 0 ? (
          <span className="floating-pod-orb-count" aria-hidden="true">
            {wordCount > 999 ? '999+' : wordCount}
          </span>
        ) : null}
        <span className="floating-pod-orb-tooltip">
          <strong className="floating-pod-pill-date">{boardTitle !== undefined ? (boardTitle.trim() || '未命名思考画板') : date}</strong>
          <span className="floating-pod-pill-meta">{wordCount} 字 · {saveStateLabel}</span>
          <span className="floating-pod-pill-cta">
            展开 <kbd>{toggleShortcut}</kbd>
          </span>
        </span>
      </button>

      {/* 真实输入框本体：rAF 期间直接通过 GPU transform + clip-path 揉圆飞行，零空壳硬切 */}
      <div
        ref={surfaceRef}
        className={`floating-pod-surface${!expanded && !isMorphing ? ' is-collapsed' : ''}`}
        aria-hidden={!expanded}
        style={pullStyle}
      >
        <div ref={innerRef} className="floating-pod-inner">
          {/* 居底模式下，顶部边缘可上下拖拽拉高或向下压扁收拢 */}
          {effectiveDock === 'bottom' && !isCompact ? (
            <div
              className="floating-pod-resize-edge floating-pod-resize-edge--top"
              role="separator"
              aria-orientation="horizontal"
              aria-label="上下调整输入框高度"
              title="上下拖拽调整高度，向下压到底可收拢成球（双击重置）"
              data-dragging={resizeAxis === 'y' ? 'true' : 'false'}
              onPointerDown={handleResizeVerticalStart('top', false)}
              onDoubleClick={handleResetHeight}
            />
          ) : null}

          <div
            className={`floating-pod-header${isNodeFocused ? ' floating-pod-header--focused' : ''}`}
            onPointerDown={handleDragStart}
            title={isCompact ? undefined : '拖拽移动悬浮写作舱位置'}
          >
            <div className="floating-pod-title">
              {!isCompact ? (
                <span className="floating-pod-grip" aria-hidden="true">
                  ⋮⋮
                </span>
              ) : null}
              {boardTitle !== undefined && onBoardTitleChange ? (
                <input
                  type="text"
                  className="floating-pod-board-title"
                  aria-label="思考画板标题"
                  placeholder="未命名思考画板"
                  maxLength={120}
                  value={boardTitle}
                  onCompositionStart={() => {
                    titleComposingRef.current = true;
                  }}
                  onCompositionEnd={() => {
                    titleComposingRef.current = false;
                    titleLastCompEndRef.current = readImeTimestamp();
                  }}
                  onChange={(event) => onBoardTitleChange(event.target.value)}
                  onBlur={() => {
                    titleComposingRef.current = false;
                    onBoardTitleCommit?.();
                  }}
                  onKeyDown={(event) => {
                    if (
                      isImeKeyEvent(event, {
                        composing: titleComposingRef.current,
                        lastCompositionEndAt: titleLastCompEndRef.current,
                      })
                    ) {
                      return;
                    }
                    if (event.key === 'Enter') {
                      event.preventDefault();
                      event.currentTarget.blur();
                    }
                  }}
                />
              ) : (
                <strong className={isToday ? 'floating-pod-date' : 'floating-pod-date floating-pod-date--other'}>
                  {date}
                </strong>
              )}
              {!isNodeFocused ? (
                <span className="floating-pod-count">{wordCount} 字</span>
              ) : null}
              {headerExtraSlot}
            </div>

            <div className="floating-pod-controls">
              {!isCompact && isNodeFocused ? (
                <div ref={layoutMenuRef} className="floating-pod-layout-menu">
                  <button
                    type="button"
                    className={`floating-pod-btn floating-pod-layout-trigger${layoutMenuOpen ? ' active' : ''}`}
                    aria-label="调整输入栏布局"
                    aria-haspopup="menu"
                    aria-expanded={layoutMenuOpen}
                    title="调整停靠位置与高度"
                    onClick={() => setLayoutMenuOpen((prev) => !prev)}
                  >
                    布局 ▾
                  </button>
                  {layoutMenuOpen ? (
                    <div
                      className="floating-pod-layout-popover"
                      role="menu"
                      aria-label="输入栏布局选项"
                    >
                      <button
                        type="button"
                        role="menuitemradio"
                        aria-checked={effectiveDock === 'left'}
                        className={`floating-pod-layout-item${effectiveDock === 'left' ? ' is-active' : ''}`}
                        onClick={() => {
                          switchDock('left');
                          setLayoutMenuOpen(false);
                        }}
                      >
                        <span>停靠左侧</span>
                        {effectiveDock === 'left' ? <span className="floating-pod-layout-check" aria-hidden="true">✓</span> : null}
                      </button>
                      <button
                        type="button"
                        role="menuitemradio"
                        aria-checked={effectiveDock === 'bottom'}
                        className={`floating-pod-layout-item${effectiveDock === 'bottom' ? ' is-active' : ''}`}
                        onClick={() => {
                          switchDock('bottom');
                          setLayoutMenuOpen(false);
                        }}
                      >
                        <span>停靠底部</span>
                        {effectiveDock === 'bottom' ? <span className="floating-pod-layout-check" aria-hidden="true">✓</span> : null}
                      </button>
                      {effectiveDock !== 'bottom' ? (
                        <>
                          <div className="floating-pod-layout-sep" role="separator" />
                          <button
                            type="button"
                            role="menuitemcheckbox"
                            aria-checked={tall}
                            className={`floating-pod-layout-item${tall ? ' is-active' : ''}`}
                            onClick={() => {
                              toggleTall();
                              setLayoutMenuOpen(false);
                            }}
                          >
                            <span>{tall ? '恢复标准高度' : '拉高面板'}</span>
                            {tall ? <span className="floating-pod-layout-check" aria-hidden="true">✓</span> : null}
                          </button>
                        </>
                      ) : null}
                    </div>
                  ) : null}
                </div>
              ) : null}
              {!isCompact && !isNodeFocused ? (
                <div
                  ref={dockCapsule.trackRef}
                  className="floating-pod-dock-group"
                  role="group"
                  aria-label="输入框停靠位置"
                  data-slider-ready={dockCapsule.ready ? 'true' : 'false'}
                >
                  <SlidingCapsuleThumb
                    geometry={dockCapsule.geometry}
                    animate={dockCapsule.animate}
                    className="floating-pod-dock-pill"
                  />
                  <button
                    ref={(el) => dockCapsule.setItemRef('left', el)}
                    type="button"
                    className={effectiveDock === 'left' ? 'active' : ''}
                    aria-pressed={effectiveDock === 'left'}
                    title="停靠画布左侧"
                    onClick={() => switchDock('left')}
                  >
                    居左
                  </button>
                  <button
                    ref={(el) => dockCapsule.setItemRef('bottom', el)}
                    type="button"
                    className={effectiveDock === 'bottom' ? 'active' : ''}
                    aria-pressed={effectiveDock === 'bottom'}
                    title="停靠画布底部居中"
                    onClick={() => switchDock('bottom')}
                  >
                    居底
                  </button>
                </div>
              ) : null}
              {!isCompact && !isNodeFocused && effectiveDock !== 'bottom' ? (
                <button
                  type="button"
                  className={`floating-pod-btn${tall ? ' active' : ''}`}
                  aria-pressed={tall}
                  title={tall ? '恢复标准高度' : '拉高写作区'}
                  aria-label={tall ? '恢复标准高度' : '拉高写作区'}
                  onClick={toggleTall}
                >
                  {tall ? '标准' : '加高'}
                </button>
              ) : null}
              <button
                type="button"
                className="floating-pod-btn"
                title={`收拢为悬浮球（${toggleShortcut}）`}
                aria-label="收起悬浮输入框"
                onClick={() => {
                  captureSurfaceScreenRect();
                  onToggleExpanded();
                }}
              >
                收起
              </button>
            </div>
          </div>

          {stateBarSlot}

          {children}

          {conflictSlot}

          {collapseArmed ? (
            <div className="floating-pod-collapse-hint" role="status">
              松手收拢为悬浮球
            </div>
          ) : null}

          {/* 居左/自由/紧凑模式下，底部边缘可上下拖拽调节高度，向上压扁超过阈值即可收拢为悬浮球 */}
          {effectiveDock !== 'bottom' || isCompact ? (
            <div
              className="floating-pod-resize-edge floating-pod-resize-edge--bottom"
              role="separator"
              aria-orientation="horizontal"
              aria-label="上下调整输入框高度"
              title="上下拖拽调整高度，向上压扁可收拢成球（双击重置）"
              data-dragging={resizeAxis === 'y' ? 'true' : 'false'}
              onPointerDown={handleResizeVerticalStart('bottom', false)}
              onDoubleClick={handleResetHeight}
            />
          ) : null}

          {/* 右侧调宽把手 */}
          {!isCompact && effectiveDock !== 'bottom' ? (
            <div
              className="floating-pod-resize-handle"
              role="separator"
              aria-orientation="vertical"
              aria-label="调整悬浮输入框宽度"
              data-dragging={resizeAxis === 'x' ? 'true' : 'false'}
              onPointerDown={handleResizeWidthStart}
            />
          ) : null}

          {/* 右下角双向自由调宽+调高角标 */}
          {!isCompact && effectiveDock !== 'bottom' ? (
            <div
              className="floating-pod-resize-corner"
              aria-label="同时调整输入框宽高"
              title="拖拽同时调整宽高（双击重置高度）"
              data-dragging={resizeAxis === 'xy' ? 'true' : 'false'}
              onPointerDown={handleResizeVerticalStart('bottom', true)}
              onDoubleClick={handleResetHeight}
            />
          ) : null}
        </div>
      </div>
    </div>
  );
}
