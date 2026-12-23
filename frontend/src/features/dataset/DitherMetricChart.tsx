import { useReducedMotion } from 'motion/react';
import { useEffect, useMemo, useRef, useState, type PointerEvent as ReactPointerEvent } from 'react';
import { SlidingCapsuleThumb, useSlidingCapsule } from '../../ui/motion';
import { playUiSound } from '../../ui/sound';
import type { GatewayTuningRunSummary, RoutingCaseItem } from '../thinking/types';

export interface DitherMetricChartProps {
  cases: RoutingCaseItem[];
  recentRuns?: GatewayTuningRunSummary[];
  authorizedCount: number;
}

type RangeDays = 7 | 14 | 30;
type ChartMetricMode = 'cases' | 'runs';

const RANGE_OPTIONS: readonly { days: RangeDays; label: string }[] = [
  { days: 7, label: '7D' },
  { days: 14, label: '14D' },
  { days: 30, label: '30D' },
];

interface ChartPoint {
  label: string;
  value: number;
  detail: string;
}

function clamp(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, value));
}

function smoothstep(min: number, max: number, value: number): number {
  const x = clamp((value - min) / Math.max(1e-6, max - min), 0, 1);
  return x * x * (3 - 2 * x);
}

function toDayKey(date: Date): string {
  const y = date.getFullYear();
  const m = String(date.getMonth() + 1).padStart(2, '0');
  const d = String(date.getDate()).padStart(2, '0');
  return `${y}-${m}-${d}`;
}

function formatShortDay(date: Date): string {
  return `${date.getMonth() + 1}/${date.getDate()}`;
}

function buildCaseSeries(cases: RoutingCaseItem[], days: RangeDays): ChartPoint[] {
  const today = new Date();
  today.setHours(0, 0, 0, 0);

  const start = new Date(today);
  start.setDate(start.getDate() - (days - 1));
  const startKey = toDayKey(start);

  let baselineBeforeWindow = 0;
  const dailyAdded = new Map<string, { total: number; auth: number }>();

  for (const item of cases) {
    const parsed = new Date(item.created_at);
    if (Number.isNaN(parsed.getTime())) continue;
    const key = toDayKey(parsed);
    if (key < startKey) {
      baselineBeforeWindow += 1;
      continue;
    }
    const bucket = dailyAdded.get(key) ?? { total: 0, auth: 0 };
    bucket.total += 1;
    if (item.status === 'approved' && item.training_authorized) {
      bucket.auth += 1;
    }
    dailyAdded.set(key, bucket);
  }

  const points: ChartPoint[] = [];
  let cumulative = baselineBeforeWindow;
  for (let i = 0; i < days; i += 1) {
    const d = new Date(start);
    d.setDate(start.getDate() + i);
    const key = toDayKey(d);
    const bucket = dailyAdded.get(key) ?? { total: 0, auth: 0 };
    cumulative += bucket.total;
    const label = formatShortDay(d);
    const detail =
      bucket.total > 0
        ? `${label} · 累计 ${cumulative} 条（当日 +${bucket.total}${bucket.auth > 0 ? `，授权 ${bucket.auth}` : ''}）`
        : `${label} · 累计 ${cumulative} 条`;
    points.push({ label, value: cumulative, detail });
  }
  return points;
}

function buildRunSeries(runs: GatewayTuningRunSummary[]): ChartPoint[] {
  const ordered = [...runs].reverse();
  return ordered.map((run, idx) => {
    const afterCe = run.personal_dev_ce_after;
    const beforeCe = run.personal_dev_ce_before;
    const score =
      afterCe !== null && Number.isFinite(afterCe)
        ? Math.max(5, Math.round(Math.exp(-Math.max(0, afterCe)) * 100))
        : run.overall_passed
          ? 80
          : 35;
    const ceText =
      beforeCe !== null && afterCe !== null
        ? `CE ${beforeCe.toFixed(3)} → ${afterCe.toFixed(3)}`
        : run.status;
    return {
      label: `#${idx + 1}`,
      value: score,
      detail: `${run.run_id.slice(-8)} · 校准分 ${score}（${ceText}）`,
    };
  });
}

/**
 * 60fps Canvas 像素抖动趋势图（参考 DAT-AMICRO-0003，纯 Canvas 2D + Pensieve 深浅双主题自适应）：
 * - 100% 由真实路由样本与微调运行记录驱动，空数据时渲染低噪点阵基线，绝不造假数据；
 * - 监听 data-theme 属性实时同步画布色板，不可见 / 失焦 / prefers-reduced-motion 自动停帧省电。
 */
export function DitherMetricChart({
  cases,
  recentRuns = [],
  authorizedCount,
}: DitherMetricChartProps) {
  const prefersReducedMotion = useReducedMotion();
  const reducedMotion = Boolean(prefersReducedMotion);

  const canShowRuns = recentRuns.length >= 2;
  const [metricMode, setMetricMode] = useState<ChartMetricMode>('cases');
  const [rangeDays, setRangeDays] = useState<RangeDays>(14);
  const [scrubIndex, setScrubIndex] = useState<number | null>(null);
  const [scrubPos, setScrubPos] = useState<{ x: number; y: number } | null>(null);

  const effectiveMode: ChartMetricMode = metricMode === 'runs' && canShowRuns ? 'runs' : 'cases';
  const metricCapsule = useSlidingCapsule(effectiveMode);
  const rangeCapsule = useSlidingCapsule(String(rangeDays));

  const points = useMemo<ChartPoint[]>(
    () =>
      effectiveMode === 'runs'
        ? buildRunSeries(recentRuns)
        : buildCaseSeries(cases, rangeDays),
    [effectiveMode, recentRuns, cases, rangeDays],
  );

  const values = useMemo(() => points.map((p) => p.value), [points]);
  const maxVal = useMemo(() => Math.max(1, ...values), [values]);
  const hasRealData = useMemo(() => values.some((v) => v > 0), [values]);

  const wrapperRef = useRef<HTMLDivElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const sizeRef = useRef({ w: 0, h: 0, dpr: 1 });
  const isVisibleRef = useRef(true);
  const pointerRef = useRef({ x: -100, y: -100, active: false });
  const timeRef = useRef(0);
  const fromDataRef = useRef<number[]>(values);
  const fromMaxRef = useRef<number>(maxVal);
  const targetDataRef = useRef<number[]>(values);
  const targetMaxRef = useRef<number>(maxVal);
  const morphStartRef = useRef<number>(0);
  const colorsRef = useRef({ primary: '#5d50a5', grid: '#dedfda' });

  const syncThemeColors = () => {
    const cs = getComputedStyle(document.documentElement);
    const primary =
      cs.getPropertyValue('--ps-issue').trim() ||
      cs.getPropertyValue('--accent').trim() ||
      '#5d50a5';
    const grid = cs.getPropertyValue('--ps-border').trim() || '#dedfda';
    colorsRef.current = { primary, grid };
  };

  useEffect(() => {
    const prev = targetDataRef.current;
    fromMaxRef.current = targetMaxRef.current;
    targetDataRef.current = values;
    targetMaxRef.current = maxVal;

    if (prev.length !== values.length && prev.length > 0) {
      fromDataRef.current = values.map((_, i) => {
        const t = values.length > 1 ? i / (values.length - 1) : 0;
        const idx = Math.round(t * (prev.length - 1));
        return prev[idx] ?? 0;
      });
    } else {
      fromDataRef.current = prev.length === values.length ? [...prev] : [...values];
    }
    morphStartRef.current = performance.now();
  }, [values, maxVal]);

  useEffect(() => {
    const wrapper = wrapperRef.current;
    const canvas = canvasRef.current;
    if (!wrapper || !canvas) return;

    syncThemeColors();

    const resize = () => {
      const rect = wrapper.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return;
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      sizeRef.current = { w: rect.width, h: rect.height, dpr };
      canvas.width = Math.round(rect.width * dpr);
      canvas.height = Math.round(rect.height * dpr);
    };

    const drawFrame = () => {
      const { w, h, dpr } = sizeRef.current;
      if (w <= 0 || h <= 0) return;
      const ctx = canvas.getContext('2d');
      if (!ctx) return;

      if (!reducedMotion) {
        timeRef.current += 0.032;
      }

      let prog = 1;
      if (!reducedMotion && morphStartRef.current > 0) {
        prog = Math.min(1, (performance.now() - morphStartRef.current) / 420);
      }

      const targetVals = targetDataRef.current;
      const fromVals = fromDataRef.current;
      const curMax = Math.max(
        1,
        fromMaxRef.current + (targetMaxRef.current - fromMaxRef.current) * prog,
      );
      const curData = targetVals.map((v, i) => {
        const startV = fromVals[i] ?? v;
        return startV + (v - startV) * prog;
      });

      ctx.save();
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.scale(dpr, dpr);

      const cell = Math.max(5, Math.round(w / 84));
      const headroom = 0.18 * h;
      const plotH = h - headroom;
      const px = pointerRef.current.x;
      const py = pointerRef.current.y;
      const activePointer = pointerRef.current.active;
      const t2 = timeRef.current;
      const { primary, grid } = colorsRef.current;

      for (let x = 0; x < w; x += cell) {
        const normX = w > 0 ? x / w : 0;
        const exactIdx = normX * Math.max(0, curData.length - 1);
        const i0 = Math.floor(exactIdx);
        const i1 = Math.min(i0 + 1, Math.max(0, curData.length - 1));
        const frac = exactIdx - i0;
        const v0 = curData[i0] ?? 0;
        const v1 = curData[i1] ?? v0;
        const val = v0 + (v1 - v0) * frac;
        const curveY = h - plotH * (val / curMax);

        for (let y = h - cell; y >= 0; y -= cell) {
          ctx.fillStyle = grid;
          ctx.globalAlpha = 0.28;
          ctx.fillRect(x + 1, y + 1, cell - 2, cell - 2);

          if (!hasRealData || y < curveY) continue;

          let glow = 0;
          if (activePointer && !reducedMotion) {
            const dx = x - px;
            const dy = y - py;
            glow = 1 - smoothstep(0, h * 0.4, Math.sqrt(dx * dx + dy * dy));
          }
          const shimmer = reducedMotion ? 0 : Math.sin(y * 0.12 - t2 * 2) * 0.07;
          const depthRatio = 1 - (y - curveY) / Math.max(h - curveY, 1);
          const sz = cell * (0.56 + depthRatio * 0.18 + shimmer + glow * 0.26);
          const offset = (cell - sz) / 2;

          ctx.fillStyle = primary;
          ctx.globalAlpha = clamp(0.32 + depthRatio * 0.44 + glow * 0.32, 0.18, 0.96);
          ctx.fillRect(x + offset, y + offset, sz, sz);
        }
      }

      ctx.restore();
    };

    resize();
    drawFrame();

    let rafId: number | null = null;
    const loop = () => {
      if (reducedMotion || !isVisibleRef.current || document.hidden) {
        rafId = null;
        return;
      }
      drawFrame();
      rafId = requestAnimationFrame(loop);
    };

    const ensureRunning = () => {
      if (reducedMotion) {
        drawFrame();
        return;
      }
      if (rafId === null && isVisibleRef.current && !document.hidden) {
        rafId = requestAnimationFrame(loop);
      }
    };

    ensureRunning();

    const ro = new ResizeObserver(() => {
      resize();
      drawFrame();
    });
    ro.observe(wrapper);

    const io = new IntersectionObserver(
      (entries) => {
        isVisibleRef.current = Boolean(entries[0]?.isIntersecting);
        if (isVisibleRef.current) ensureRunning();
      },
      { threshold: 0.05 },
    );
    io.observe(wrapper);

    const mo = new MutationObserver(() => {
      syncThemeColors();
      drawFrame();
    });
    mo.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ['data-theme'],
    });

    const onVisibility = () => {
      if (!document.hidden) ensureRunning();
    };
    document.addEventListener('visibilitychange', onVisibility);

    return () => {
      if (rafId !== null) cancelAnimationFrame(rafId);
      ro.disconnect();
      io.disconnect();
      mo.disconnect();
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [reducedMotion, hasRealData, points]);

  const handlePointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    const wrapper = wrapperRef.current;
    if (!wrapper || points.length === 0) return;
    const rect = wrapper.getBoundingClientRect();
    const x = clamp(event.clientX - rect.left, 0, rect.width);
    const y = clamp(event.clientY - rect.top, 0, rect.height);
    pointerRef.current = { x, y, active: true };

    const idx = Math.round((x / Math.max(1, rect.width)) * (points.length - 1));
    const pt = points[idx];
    if (!pt) return;
    const actualX = points.length > 1 ? (idx / (points.length - 1)) * rect.width : rect.width / 2;
    const curveY = rect.height - rect.height * 0.82 * (pt.value / maxVal);
    setScrubIndex(idx);
    setScrubPos({ x: actualX, y: curveY });
  };

  const handlePointerLeave = () => {
    pointerRef.current.active = false;
    setScrubIndex(null);
    setScrubPos(null);
  };

  const activePoint = scrubIndex !== null ? (points[scrubIndex] ?? null) : null;
  const xTicks = useMemo(() => {
    if (points.length <= 4) return points.map((p) => p.label);
    return [
      points[0]?.label ?? '',
      points[Math.floor(points.length * 0.33)]?.label ?? '',
      points[Math.floor(points.length * 0.66)]?.label ?? '',
      points[points.length - 1]?.label ?? '',
    ];
  }, [points]);

  return (
    <div className="ps-dither-card" aria-label="认知样本与微调趋势图">
      <div className="ps-dither-head">
        <div className="ps-dither-summary">
          <div className="ps-dither-value-row">
            <strong className="ps-dither-big-num">
              {effectiveMode === 'runs'
                ? `${recentRuns.length} 次微调`
                : `${cases.length} 条样本`}
            </strong>
            <span className="ps-badge ps-badge--pro">已授权 {authorizedCount} 条</span>
          </div>
          <span className="ps-dither-sub">
            {effectiveMode === 'runs'
              ? '历史微调收敛质量趋势（悬停查看各轮 Dev CE 变化）'
              : `近 ${rangeDays} 天认知路由样本累计趋势（悬停可逐日擦洗核查）`}
          </span>
        </div>

        <div className="ps-dither-controls">
          {canShowRuns ? (
            <div
              ref={metricCapsule.trackRef}
              className="ps-dither-pill-group"
              role="group"
              aria-label="切换趋势指标"
              data-slider-ready={metricCapsule.ready ? 'true' : 'false'}
            >
              <SlidingCapsuleThumb
                geometry={metricCapsule.geometry}
                animate={metricCapsule.animate}
                reducedMotion={reducedMotion}
                className="ps-dither-pill-indicator"
              />
              <button
                ref={(el) => metricCapsule.setItemRef('cases', el)}
                type="button"
                aria-pressed={effectiveMode === 'cases'}
                className={`ps-dither-pill${effectiveMode === 'cases' ? ' is-active' : ''}`}
                onClick={() => {
                  if (effectiveMode !== 'cases') playUiSound('pill');
                  setMetricMode('cases');
                }}
              >
                样本
              </button>
              <button
                ref={(el) => metricCapsule.setItemRef('runs', el)}
                type="button"
                aria-pressed={effectiveMode === 'runs'}
                className={`ps-dither-pill${effectiveMode === 'runs' ? ' is-active' : ''}`}
                onClick={() => {
                  if (effectiveMode !== 'runs') playUiSound('pill');
                  setMetricMode('runs');
                }}
              >
                微调
              </button>
            </div>
          ) : null}

          {effectiveMode === 'cases' ? (
            <div
              ref={rangeCapsule.trackRef}
              className="ps-dither-pill-group"
              role="group"
              aria-label="趋势时间范围"
              data-slider-ready={rangeCapsule.ready ? 'true' : 'false'}
            >
              <SlidingCapsuleThumb
                geometry={rangeCapsule.geometry}
                animate={rangeCapsule.animate}
                reducedMotion={reducedMotion}
                className="ps-dither-pill-indicator"
              />
              {RANGE_OPTIONS.map((opt) => (
                <button
                  key={opt.days}
                  ref={(el) => rangeCapsule.setItemRef(String(opt.days), el)}
                  type="button"
                  aria-pressed={rangeDays === opt.days}
                  className={`ps-dither-pill${rangeDays === opt.days ? ' is-active' : ''}`}
                  onClick={() => {
                    if (rangeDays !== opt.days) playUiSound('pill');
                    setRangeDays(opt.days);
                  }}
                >
                  {opt.label}
                </button>
              ))}
            </div>
          ) : null}
        </div>
      </div>

      <div
        ref={wrapperRef}
        className="ps-dither-stage"
        onPointerMove={handlePointerMove}
        onPointerLeave={handlePointerLeave}
      >
        <canvas ref={canvasRef} className="ps-dither-canvas" aria-hidden="true" />

        {!hasRealData ? (
          <div className="ps-dither-empty">
            暂无可绘样本；在思考图谱拍板权衡或确认路由样本后，此处将实时点亮趋势矩阵。
          </div>
        ) : null}

        {hasRealData && scrubPos && activePoint ? (
          <>
            <span
              className="ps-dither-crosshair"
              style={{ left: `${scrubPos.x}px` }}
              aria-hidden="true"
            />
            <span
              className="ps-dither-dot"
              style={{ left: `${scrubPos.x}px`, top: `${scrubPos.y}px` }}
              aria-hidden="true"
            />
            <div
              className="ps-dither-tooltip"
              style={{
                left: `${clamp(
                  scrubPos.x > sizeRef.current.w * 0.58 ? scrubPos.x - 190 : scrubPos.x + 10,
                  8,
                  Math.max(8, sizeRef.current.w - 200),
                )}px`,
              }}
            >
              {activePoint.detail}
            </div>
          </>
        ) : null}
      </div>

      <div className="ps-dither-xlabels" aria-hidden="true">
        {xTicks.map((label, idx) => (
          <span key={`${label}-${idx}`}>{label}</span>
        ))}
      </div>
    </div>
  );
}
