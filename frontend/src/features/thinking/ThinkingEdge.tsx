import { memo, useLayoutEffect, useRef, useState } from 'react';
import {
  EdgeLabelRenderer,
  Position,
  getBezierPath,
  type Edge,
  type EdgeProps,
} from '@xyflow/react';
import type { CardKind, EdgeKind, LayoutMode } from './types';

export interface ThinkingEdgeData extends Record<string, unknown> {
  relation: string;
  isGhost: boolean;
  isCandidate?: boolean;
  edgeKind?: EdgeKind;
  isHighlighted: boolean;
  isStreamingTarget?: boolean;
  isPreviewDimmed: boolean;
  isFoldingOut?: boolean;
  targetKind?: CardKind;
  layoutMode?: LayoutMode;
  bornAt?: number;
  reducedMotion: boolean;
  active: boolean;
}

export type ThinkingFlowEdge = Edge<ThinkingEdgeData, 'thinkingEdge'>;

const REDUNDANT_TREE_RELATIONS = new Set([
  'leads_to',
  'option',
  'pro',
  'con',
  'fact',
  'action',
  'issue',
  '选项',
  '备选方案',
  '方案',
  '优势',
  '支撑论据',
  '论据',
  '风险',
  '潜在顾虑',
  '顾虑',
  '行动',
  '行动计划',
  '计划',
  '事实',
  '事实约束',
  '子问题',
  '追问',
  '拆解',
  '延伸',
]);

function resolveRadialPositions(
  sourceX: number,
  sourceY: number,
  targetX: number,
  targetY: number,
): { sourcePosition: Position; targetPosition: Position } {
  const dx = targetX - sourceX;
  const dy = targetY - sourceY;
  if (Math.abs(dx) >= Math.abs(dy)) {
    return dx >= 0
      ? { sourcePosition: Position.Right, targetPosition: Position.Left }
      : { sourcePosition: Position.Left, targetPosition: Position.Right };
  }
  return dy >= 0
    ? { sourcePosition: Position.Bottom, targetPosition: Position.Top }
    : { sourcePosition: Position.Top, targetPosition: Position.Bottom };
}

function ThinkingEdgeComponent({
  id,
  sourceX,
  sourceY,
  targetX,
  targetY,
  data,
}: EdgeProps<ThinkingFlowEdge>) {
  const pathRef = useRef<SVGPathElement>(null);
  const animatedOnceRef = useRef(false);

  const isGhost = Boolean(data?.isGhost);
  const isCandidate = Boolean(data?.isCandidate);
  const isRefLink = data?.edgeKind === 'reference_link';
  const isHighlighted = Boolean(data?.isHighlighted);
  const isStreamingTarget = Boolean(data?.isStreamingTarget);
  const isPreviewDimmed = Boolean(data?.isPreviewDimmed);
  const isFoldingOut = Boolean(data?.isFoldingOut);
  const reducedMotion = Boolean(data?.reducedMotion);
  const active = data?.active !== false;
  const bornAt = data?.bornAt;
  const relation = data?.relation ?? '';
  const targetKind = data?.targetKind ?? 'issue';
  const layoutMode = data?.layoutMode ?? 'vertical';

  const [freshGlow, setFreshGlow] = useState(
    () => typeof bornAt === 'number' && Date.now() - bornAt < 1800,
  );

  const effectivePositions =
    layoutMode === 'radial'
      ? resolveRadialPositions(sourceX, sourceY, targetX, targetY)
      : layoutMode === 'horizontal'
        ? { sourcePosition: Position.Right, targetPosition: Position.Left }
        : { sourcePosition: Position.Bottom, targetPosition: Position.Top };

  const [edgePath, labelX, labelY] = getBezierPath({
    sourceX,
    sourceY,
    sourcePosition: effectivePositions.sourcePosition,
    targetX,
    targetY,
    targetPosition: effectivePositions.targetPosition,
    curvature: layoutMode === 'radial' ? 0.28 : layoutMode === 'horizontal' ? 0.34 : 0.36,
  });

  // 连线先导生长动效（Spec §4.2 Scene #2）：
  // 临时施加 pathLength="1" 让 stroke-dashoffset: 1 → 0 即使在子节点 rAF 弹簧拉长期间也零虚线断层，
  // 180ms 收尾后立即移除 pathLength，使预览虚线态保持精准像素步长。
  useLayoutEffect(() => {
    const pathEl = pathRef.current;
    if (!pathEl || animatedOnceRef.current) return;
    animatedOnceRef.current = true;

    const isFresh = typeof bornAt === 'number' && Date.now() - bornAt < 1800;
    if (!isFresh || reducedMotion || !active) {
      setFreshGlow(false);
      return;
    }

    const glowTimer = window.setTimeout(() => setFreshGlow(false), 540);

    if (isGhost || isCandidate || isRefLink) {
      const ghostAnim = pathEl.animate(
        [{ opacity: 0 }, { opacity: 1 }],
        {
          duration: 200,
          easing: 'ease-out',
          fill: 'none',
        },
      );
      return () => {
        window.clearTimeout(glowTimer);
        ghostAnim.cancel();
      };
    }

    pathEl.setAttribute('pathLength', '1');
    const anim = pathEl.animate(
      [
        { strokeDasharray: '1 1', strokeDashoffset: 1, opacity: 0.25 },
        { strokeDasharray: '1 1', strokeDashoffset: 0, opacity: 1 },
      ],
      {
        duration: 180,
        easing: 'cubic-bezier(0.22, 1, 0.36, 1)',
        fill: 'none',
      },
    );
    const cleanupPathLength = () => {
      pathEl.removeAttribute('pathLength');
    };
    anim.onfinish = cleanupPathLength;
    anim.oncancel = cleanupPathLength;
    return () => {
      window.clearTimeout(glowTimer);
      anim.cancel();
      cleanupPathLength();
    };
  }, [bornAt, reducedMotion, active, isGhost]);

  const canAnimatePulse =
    !reducedMotion &&
    active &&
    !isFoldingOut &&
    !isPreviewDimmed &&
    !isGhost &&
    !isCandidate &&
    !isRefLink &&
    (isHighlighted || isStreamingTarget || freshGlow) &&
    Boolean(id && !/[\s#]/.test(id));
  const pulseDuration = isStreamingTarget ? '1.35s' : '2.15s';

  return (
    <>
      <path
        id={id}
        ref={pathRef}
        d={edgePath}
        fill="none"
        className={`tg-edge-path${isFoldingOut ? ' tg-edge-path--folding' : ''}${isGhost ? ' tg-edge-path--ghost' : ''}${isCandidate ? ' tg-edge-path--candidate' : ''}${isRefLink ? ' tg-edge-path--ref-link' : ''}${isHighlighted ? ' tg-edge-path--active' : ''}${isStreamingTarget && !isPreviewDimmed ? ` tg-edge-path--streaming tg-edge-path--${targetKind}` : ''}${isPreviewDimmed ? ' tg-edge-path--dimmed' : ''}${freshGlow && !reducedMotion && active ? ` tg-edge-path--born tg-edge-path--${targetKind}` : ''}`}
      />
      {canAnimatePulse ? (
        <g
          className={`tg-edge-pulse tg-edge-pulse--${targetKind}`}
          aria-hidden="true"
        >
          <circle r="5.5" className="tg-edge-pulse-halo">
            <animateMotion dur={pulseDuration} repeatCount="indefinite" rotate="auto">
              <mpath href={`#${id}`} />
            </animateMotion>
          </circle>
          <circle r="2.75" className="tg-edge-pulse-core">
            <animateMotion dur={pulseDuration} repeatCount="indefinite" rotate="auto">
              <mpath href={`#${id}`} />
            </animateMotion>
          </circle>
        </g>
      ) : null}
      {relation &&
      !isFoldingOut &&
      (isRefLink || isHighlighted || !REDUNDANT_TREE_RELATIONS.has(relation.trim())) ? (
        <EdgeLabelRenderer>
          <div
            className={`tg-edge-label${isHighlighted ? ' tg-edge-label--active' : ''}${isPreviewDimmed ? ' tg-edge-label--dimmed' : ''}${freshGlow && !reducedMotion && active ? ' tg-edge-label--fresh' : ''}`}
            style={{
              transform: `translate(-50%, -50%) translate(${labelX}px, ${labelY}px)`,
            }}
          >
            {relation}
          </div>
        </EdgeLabelRenderer>
      ) : null}
    </>
  );
}

export const ThinkingEdge = memo(ThinkingEdgeComponent);
