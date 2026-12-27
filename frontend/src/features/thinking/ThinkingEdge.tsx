import { memo, useLayoutEffect, useRef, useState } from 'react';
import {
  EdgeLabelRenderer,
  Position,
  getBezierPath,
  type Edge,
  type EdgeProps,
} from '@xyflow/react';
import { computeThinkingBezierCurve, type CardBorderSide } from './edgeAnchors';
import type { CardKind, EdgeKind, LayoutMode } from './types';

export interface ThinkingEdgeData extends Record<string, unknown> {
  relation: string;
  isGhost: boolean;
  isCandidate?: boolean;
  edgeKind?: EdgeKind;
  isHighlighted: boolean;
  isStreamingTarget?: boolean;
  isPreviewDimmed: boolean;
  isFilterDimmed?: boolean;
  isFoldingOut?: boolean;
  isSpineEdge?: boolean;
  isChosenPath?: boolean;
  isUnselectedBranch?: boolean;
  isSupportMuted?: boolean;
  targetKind?: CardKind;
  layoutMode?: LayoutMode;
  sourceOffsetX?: number;
  sourceOffsetY?: number;
  targetOffsetX?: number;
  targetOffsetY?: number;
  sourceSide?: CardBorderSide;
  targetSide?: CardBorderSide;
  bowApex?: number;
  bornAt?: number;
  reducedMotion: boolean;
  active: boolean;
}

export type ThinkingFlowEdge = Edge<ThinkingEdgeData, 'thinkingEdge'>;

const BORDER_SIDE_TO_POSITION: Record<CardBorderSide, Position> = {
  top: Position.Top,
  bottom: Position.Bottom,
  left: Position.Left,
  right: Position.Right,
};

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
  const isFilterDimmed = Boolean(data?.isFilterDimmed);
  const isAnyDimmed = isPreviewDimmed || isFilterDimmed;
  const isFoldingOut = Boolean(data?.isFoldingOut);
  const isSpineEdge = Boolean(data?.isSpineEdge);
  const isChosenPath = Boolean(data?.isChosenPath);
  const isUnselectedBranch = Boolean(data?.isUnselectedBranch);
  const isSupportMuted = Boolean(data?.isSupportMuted);
  const reducedMotion = Boolean(data?.reducedMotion);
  const active = data?.active !== false;
  const bornAt = data?.bornAt;
  const relation = data?.relation ?? '';
  const targetKind = data?.targetKind ?? 'issue';
  const layoutMode = data?.layoutMode ?? 'vertical';

  const [freshGlow, setFreshGlow] = useState(
    () => typeof bornAt === 'number' && Date.now() - bornAt < 1800,
  );

  const effSourceX = sourceX + (data?.sourceOffsetX ?? 0);
  const effSourceY = sourceY + (data?.sourceOffsetY ?? 0);
  const effTargetX = targetX + (data?.targetOffsetX ?? 0);
  const effTargetY = targetY + (data?.targetOffsetY ?? 0);

  const fallbackPositions =
    layoutMode === 'radial'
      ? resolveRadialPositions(effSourceX, effSourceY, effTargetX, effTargetY)
      : layoutMode === 'horizontal'
        ? { sourcePosition: Position.Right, targetPosition: Position.Left }
        : { sourcePosition: Position.Bottom, targetPosition: Position.Top };

  const effectivePositions = {
    sourcePosition: data?.sourceSide
      ? BORDER_SIDE_TO_POSITION[data.sourceSide]
      : fallbackPositions.sourcePosition,
    targetPosition: data?.targetSide
      ? BORDER_SIDE_TO_POSITION[data.targetSide]
      : fallbackPositions.targetPosition,
  };

  const curvature = layoutMode === 'radial' ? 0.28 : layoutMode === 'horizontal' ? 0.34 : 0.36;
  const POSITION_TO_SIDE: Record<Position, CardBorderSide> = {
    [Position.Top]: 'top',
    [Position.Bottom]: 'bottom',
    [Position.Left]: 'left',
    [Position.Right]: 'right',
  };
  const resolvedSourceSide = data?.sourceSide ?? POSITION_TO_SIDE[fallbackPositions.sourcePosition];
  const resolvedTargetSide = data?.targetSide ?? POSITION_TO_SIDE[fallbackPositions.targetPosition];

  let edgePath: string;
  let labelX: number;
  let labelY: number;
  if (typeof data?.bowApex === 'number' && resolvedSourceSide === resolvedTargetSide) {
    const bowed = computeThinkingBezierCurve({
      sourceX: effSourceX,
      sourceY: effSourceY,
      sourceSide: resolvedSourceSide,
      targetX: effTargetX,
      targetY: effTargetY,
      targetSide: resolvedTargetSide,
      curvature,
      bowApex: data.bowApex,
    });
    edgePath = bowed.svgPath;
    labelX = bowed.labelX;
    labelY = bowed.labelY;
  } else {
    [edgePath, labelX, labelY] = getBezierPath({
      sourceX: effSourceX,
      sourceY: effSourceY,
      sourcePosition: effectivePositions.sourcePosition,
      targetX: effTargetX,
      targetY: effTargetY,
      targetPosition: effectivePositions.targetPosition,
      curvature,
    });
  }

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
    !isAnyDimmed &&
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
        className={`tg-edge-path${isFoldingOut ? ' tg-edge-path--folding' : ''}${isGhost ? ' tg-edge-path--ghost' : ''}${isCandidate ? ' tg-edge-path--candidate' : ''}${isRefLink ? ' tg-edge-path--ref-link' : ''}${isSpineEdge ? ' tg-edge-path--spine' : ' tg-edge-path--support'}${isChosenPath ? ' tg-edge-path--chosen' : ''}${isUnselectedBranch ? ' tg-edge-path--unselected' : ''}${isSupportMuted && !isHighlighted ? ' tg-edge-path--support-muted' : ''}${isHighlighted ? ' tg-edge-path--active' : ''}${isStreamingTarget && !isAnyDimmed ? ` tg-edge-path--streaming tg-edge-path--${targetKind}` : ''}${isPreviewDimmed ? ' tg-edge-path--dimmed' : ''}${isFilterDimmed && !isPreviewDimmed ? ' tg-edge-path--filter-dimmed' : ''}${freshGlow && !reducedMotion && active ? ` tg-edge-path--born tg-edge-path--${targetKind}` : ''}`}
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
      {relation && !isFoldingOut && isHighlighted ? (
        <EdgeLabelRenderer>
          <div
            className={`tg-edge-label${isHighlighted ? ' tg-edge-label--active' : ''}${isAnyDimmed ? ' tg-edge-label--dimmed' : ''}${freshGlow && !reducedMotion && active ? ' tg-edge-label--fresh' : ''}`}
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
