/**
 * 思考图谱画布缩放控制纯函数与轻量外部状态总线：
 * - 主应用与 MCP 插件共享同一套缩放梯度与边界，避免各处硬编码不一致；
 * - 通过 useSyncExternalStore 仅在整型百分比变化时通知 ZoomControlBar，
 *   确保滚轮/双指缩放期间 ThinkingGraphPane 与 FlowViewport 零重渲染。
 */

export const CANVAS_MIN_ZOOM = 0.12;
export const CANVAS_MAX_ZOOM = 2.0;

/** 点击 +/- 时采用的直观缩放档位阶梯（覆盖 12% 全景概览到 200% 公式精读） */
export const ZOOM_STEPS: readonly number[] = [
  0.12,
  0.25,
  0.33,
  0.5,
  0.67,
  0.75,
  0.9,
  1.0,
  1.1,
  1.25,
  1.5,
  1.75,
  2.0,
];

/** 弹窗内一键直达的常用缩放预设（4×2 对称网格） */
export const ZOOM_PRESETS: readonly number[] = [
  0.25,
  0.5,
  0.75,
  1.0,
  1.25,
  1.5,
  1.75,
  2.0,
];

const STEP_EPSILON = 0.006;

export function clampZoom(
  zoom: number,
  minZoom: number = CANVAS_MIN_ZOOM,
  maxZoom: number = CANVAS_MAX_ZOOM,
): number {
  if (!Number.isFinite(zoom)) return 1.0;
  const bounded = Math.min(maxZoom, Math.max(minZoom, zoom));
  return Math.round(bounded * 10000) / 10000;
}

export function formatZoomPercent(
  zoom: number,
  minZoom: number = CANVAS_MIN_ZOOM,
  maxZoom: number = CANVAS_MAX_ZOOM,
): number {
  return Math.round(clampZoom(zoom, minZoom, maxZoom) * 100);
}

/**
 * 计算下一次放大或缩小的目标倍数：
 * 使用 epsilon 容差避免浮点误差（如 0.9994 误判为小于 1.0）导致点击“放大”原地不动。
 */
export function computeNextZoomLevel(
  currentZoom: number,
  direction: 'in' | 'out',
  steps: readonly number[] = ZOOM_STEPS,
  minZoom: number = CANVAS_MIN_ZOOM,
  maxZoom: number = CANVAS_MAX_ZOOM,
): number {
  const clamped = clampZoom(currentZoom, minZoom, maxZoom);
  if (direction === 'in') {
    for (let i = 0; i < steps.length; i += 1) {
      const candidate = steps[i]!;
      if (candidate > clamped + STEP_EPSILON && candidate <= maxZoom + STEP_EPSILON) {
        return clampZoom(candidate, minZoom, maxZoom);
      }
    }
    return clampZoom(maxZoom, minZoom, maxZoom);
  }

  for (let i = steps.length - 1; i >= 0; i -= 1) {
    const candidate = steps[i]!;
    if (candidate < clamped - STEP_EPSILON && candidate >= minZoom - STEP_EPSILON) {
      return clampZoom(candidate, minZoom, maxZoom);
    }
  }
  return clampZoom(minZoom, minZoom, maxZoom);
}

export interface ZoomViewportActions {
  zoomTo: (zoomLevel: number, options?: { immediate?: boolean }) => void;
  fitView: () => void;
}

export interface ZoomControlBus {
  subscribe: (listener: () => void) => () => void;
  getPercentSnapshot: () => number;
  getZoom: () => number;
  setZoom: (nextZoom: number) => void;
  bindActions: (actions: ZoomViewportActions | null) => void;
  zoomTo: (zoomLevel: number, options?: { immediate?: boolean }) => void;
  stepZoom: (direction: 'in' | 'out') => number;
  fitView: () => void;
}

export function createZoomControlBus(
  initialZoom: number = 1.0,
  minZoom: number = CANVAS_MIN_ZOOM,
  maxZoom: number = CANVAS_MAX_ZOOM,
): ZoomControlBus {
  let currentZoom = clampZoom(initialZoom, minZoom, maxZoom);
  let currentPercent = formatZoomPercent(currentZoom, minZoom, maxZoom);
  let pendingStepTarget: number | null = null;
  let pendingStepUntil = 0;
  let actions: ZoomViewportActions | null = null;
  const listeners = new Set<() => void>();

  const emit = () => {
    listeners.forEach((listener) => listener());
  };

  return {
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    getPercentSnapshot() {
      return currentPercent;
    },
    getZoom() {
      return currentZoom;
    },
    setZoom(nextZoom: number) {
      const clamped = clampZoom(nextZoom, minZoom, maxZoom);
      currentZoom = clamped;
      if (pendingStepTarget !== null && Math.abs(clamped - pendingStepTarget) <= STEP_EPSILON) {
        pendingStepTarget = null;
        pendingStepUntil = 0;
      }
      const nextPercent = formatZoomPercent(clamped, minZoom, maxZoom);
      if (nextPercent !== currentPercent) {
        currentPercent = nextPercent;
        emit();
      }
    },
    bindActions(nextActions: ZoomViewportActions | null) {
      actions = nextActions;
    },
    zoomTo(zoomLevel: number, options?: { immediate?: boolean }) {
      const target = clampZoom(zoomLevel, minZoom, maxZoom);
      pendingStepTarget = null;
      pendingStepUntil = 0;
      actions?.zoomTo(target, options);
    },
    stepZoom(direction: 'in' | 'out') {
      const now = Date.now();
      const baseZoom =
        pendingStepTarget !== null && now < pendingStepUntil
          ? pendingStepTarget
          : currentZoom;
      const target = computeNextZoomLevel(baseZoom, direction, ZOOM_STEPS, minZoom, maxZoom);
      pendingStepTarget = target;
      pendingStepUntil = now + 260;
      actions?.zoomTo(target);
      return target;
    },
    fitView() {
      pendingStepTarget = null;
      pendingStepUntil = 0;
      actions?.fitView();
    },
  };
}
