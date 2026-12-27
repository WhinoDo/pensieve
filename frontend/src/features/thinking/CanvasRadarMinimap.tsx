import {
  memo,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
  type RefObject,
} from 'react';
import { useReactFlow, useViewportStore } from '@xyflow/react';
import {
  CARD_HEIGHT,
  CARD_WIDTH,
  RADAR_H,
  RADAR_MIN_NODES,
  RADAR_W,
} from './layout';
import type { ThinkingFlowNode } from './ThinkingCardNode';
import type { ThinkingFlowEdge } from './ThinkingEdge';
import type { CardKind, NodeSize, Point2D, ThinkingNode } from './types';

const RADAR_PAD = 10;

const KIND_RADAR_HEX: Record<CardKind, string> = {
  issue: '#d97706',
  conclusion: '#059669',
  formula: '#7c3aed',
  fact: '#2563eb',
  action: '#0d9488',
  option: '#4f46e5',
  pro: '#16a34a',
  con: '#dc2626',
  ghost_question: '#8b5cf6',
  source: '#0284c7',
};

export interface CanvasRadarMinimapProps {
  nodes: readonly ThinkingNode[];
  positions: Record<string, Point2D>;
  measuredSizes: Record<string, NodeSize>;
  selectedNodeId: string | null;
  highlightedIds?: ReadonlySet<string>;
  canvasWrapRef: RefObject<HTMLDivElement | null>;
  collapsed?: boolean;
  onCollapsedChange?: (collapsed: boolean) => void;
}

export const CanvasRadarMinimap = memo(function CanvasRadarMinimap({
  nodes,
  positions,
  measuredSizes,
  selectedNodeId,
  highlightedIds,
  canvasWrapRef,
  collapsed: controlledCollapsed,
  onCollapsedChange,
}: CanvasRadarMinimapProps) {
  const [internalCollapsed, setInternalCollapsed] = useState(false);
  const collapsed = controlledCollapsed ?? internalCollapsed;
  const setCollapsed = useCallback(
    (next: boolean) => {
      if (onCollapsedChange) onCollapsedChange(next);
      else setInternalCollapsed(next);
    },
    [onCollapsedChange],
  );
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const draggingRef = useRef(false);
  const transform = useViewportStore((s) => s.transform);
  const { setViewport } = useReactFlow<ThinkingFlowNode, ThinkingFlowEdge>();

  const worldBounds = useMemo(() => {
    if (nodes.length === 0) {
      return { minX: -200, minY: -200, maxX: 400, maxY: 400, spanX: 600, spanY: 600, scale: 0.1, offsetX: 0, offsetY: 0 };
    }
    let minX = Number.POSITIVE_INFINITY;
    let minY = Number.POSITIVE_INFINITY;
    let maxX = Number.NEGATIVE_INFINITY;
    let maxY = Number.NEGATIVE_INFINITY;
    for (const n of nodes) {
      const pos = positions[n.id];
      if (!pos) continue;
      const sz = measuredSizes[n.id];
      const w = sz?.width || CARD_WIDTH;
      const h = sz?.height || CARD_HEIGHT;
      if (pos.x < minX) minX = pos.x;
      if (pos.y < minY) minY = pos.y;
      if (pos.x + w > maxX) maxX = pos.x + w;
      if (pos.y + h > maxY) maxY = pos.y + h;
    }
    if (!Number.isFinite(minX)) {
      minX = -200;
      minY = -200;
      maxX = 400;
      maxY = 400;
    }
    const margin = 120;
    minX -= margin;
    minY -= margin;
    maxX += margin;
    maxY += margin;
    const spanX = Math.max(400, maxX - minX);
    const spanY = Math.max(300, maxY - minY);
    const innerW = RADAR_W - RADAR_PAD * 2;
    const innerH = RADAR_H - RADAR_PAD * 2;
    const scale = Math.min(innerW / spanX, innerH / spanY);
    const offsetX = RADAR_PAD + (innerW - spanX * scale) * 0.5;
    const offsetY = RADAR_PAD + (innerH - spanY * scale) * 0.5;
    return { minX, minY, maxX, maxY, spanX, spanY, scale, offsetX, offsetY };
  }, [nodes, positions, measuredSizes]);

  useEffect(() => {
    if (collapsed) return;
    const canvas = canvasRef.current;
    if (!canvas) return;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const targetW = Math.round(RADAR_W * dpr);
    const targetH = Math.round(RADAR_H * dpr);
    if (canvas.width !== targetW || canvas.height !== targetH) {
      canvas.width = targetW;
      canvas.height = targetH;
    }
    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, RADAR_W, RADAR_H);

    const { minX, minY, scale, offsetX, offsetY } = worldBounds;

    // 绘制全部语义卡片缩略色块
    for (const n of nodes) {
      const pos = positions[n.id];
      if (!pos) continue;
      const sz = measuredSizes[n.id];
      const rx = offsetX + (pos.x - minX) * scale;
      const ry = offsetY + (pos.y - minY) * scale;
      const rw = Math.max(3.2, (sz?.width || CARD_WIDTH) * scale);
      const rh = Math.max(2.2, (sz?.height || CARD_HEIGHT) * scale);
      const isSel = selectedNodeId === n.id;
      const isHi = Boolean(highlightedIds?.has(n.id));
      ctx.fillStyle = KIND_RADAR_HEX[n.kind] ?? '#64748b';
      ctx.globalAlpha = isSel || isHi ? 1 : highlightedIds && highlightedIds.size > 0 ? 0.24 : 0.76;
      ctx.beginPath();
      ctx.roundRect(rx, ry, rw, rh, 1.5);
      ctx.fill();
      if (isSel) {
        ctx.strokeStyle = '#ffffff';
        ctx.lineWidth = 1.4;
        ctx.stroke();
      }
    }

    // 绘制当前屏幕视口框
    const wrap = canvasWrapRef.current;
    const vw = wrap?.clientWidth || 960;
    const vh = wrap?.clientHeight || 640;
    const [tx, ty, zoom] = transform;
    const safeZoom = Math.max(0.05, zoom);
    const worldLeft = -tx / safeZoom;
    const worldTop = -ty / safeZoom;
    const worldW = vw / safeZoom;
    const worldH = vh / safeZoom;

    const vx = Math.max(1, offsetX + (worldLeft - minX) * scale);
    const vy = Math.max(1, offsetY + (worldTop - minY) * scale);
    const vrw = Math.min(RADAR_W - vx - 1, Math.max(10, worldW * scale));
    const vrh = Math.min(RADAR_H - vy - 1, Math.max(8, worldH * scale));

    ctx.globalAlpha = 1;
    ctx.fillStyle = 'rgba(59, 130, 246, 0.10)';
    ctx.strokeStyle = 'rgba(59, 130, 246, 0.82)';
    ctx.lineWidth = 1.3;
    ctx.beginPath();
    ctx.roundRect(vx, vy, vrw, vrh, 3);
    ctx.fill();
    ctx.stroke();

    ctx.restore();
  }, [collapsed, nodes, positions, measuredSizes, selectedNodeId, highlightedIds, transform, worldBounds, canvasWrapRef]);

  const jumpToRadarClientPoint = useCallback(
    (clientX: number, clientY: number, animate: boolean) => {
      const canvas = canvasRef.current;
      const wrap = canvasWrapRef.current;
      if (!canvas || !wrap) return;
      const rect = canvas.getBoundingClientRect();
      const localX = clientX - rect.left;
      const localY = clientY - rect.top;
      const { minX, minY, scale, offsetX, offsetY } = worldBounds;
      if (scale <= 0) return;
      const worldCenterX = minX + (localX - offsetX) / scale;
      const worldCenterY = minY + (localY - offsetY) / scale;
      const zoom = Math.max(0.08, transform[2]);
      const nextX = wrap.clientWidth * 0.5 - worldCenterX * zoom;
      const nextY = wrap.clientHeight * 0.5 - worldCenterY * zoom;
      void setViewport({ x: nextX, y: nextY, zoom }, animate ? { duration: 160 } : undefined);
    },
    [worldBounds, transform, setViewport, canvasWrapRef],
  );

  const handlePointerDown = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    event.stopPropagation();
    draggingRef.current = true;
    event.currentTarget.setPointerCapture(event.pointerId);
    jumpToRadarClientPoint(event.clientX, event.clientY, true);
  };

  const handlePointerMove = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    if (!draggingRef.current) return;
    event.stopPropagation();
    jumpToRadarClientPoint(event.clientX, event.clientY, false);
  };

  const handlePointerUp = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    if (!draggingRef.current) return;
    draggingRef.current = false;
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
  };

  if (nodes.length < RADAR_MIN_NODES) return null;

  if (collapsed) {
    return (
      <button
        type="button"
        className="tg-radar-toggle-pill"
        data-testid="tg-radar-expand-btn"
        title="展开全局缩略雷达图"
        onClick={() => setCollapsed(false)}
      >
        ⊞ 雷达 ({nodes.length})
      </button>
    );
  }

  return (
    <div className="tg-radar-minimap" data-testid="tg-radar-minimap">
      <div className="tg-radar-header">
        <span>全景雷达 · {nodes.length}</span>
        <button
          type="button"
          className="tg-radar-close"
          title="收起缩略雷达图"
          aria-label="收起缩略雷达图"
          onClick={() => setCollapsed(true)}
        >
          –
        </button>
      </div>
      <canvas
        ref={canvasRef}
        className="tg-radar-canvas"
        style={{ width: RADAR_W, height: RADAR_H }}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerUp}
        onPointerCancel={handlePointerUp}
      />
    </div>
  );
});
