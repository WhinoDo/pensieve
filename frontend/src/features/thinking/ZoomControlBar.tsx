import {
  memo,
  useCallback,
  useEffect,
  useRef,
  useState,
  useSyncExternalStore,
  type CSSProperties,
  type MouseEvent as ReactMouseEvent,
} from 'react';
import { useEscapeLayer } from '../../ui/escapeLayer';
import { playUiSound } from '../../ui/sound';
import {
  CANVAS_MAX_ZOOM,
  CANVAS_MIN_ZOOM,
  ZOOM_PRESETS,
  type ZoomControlBus,
} from './zoomControl';

export interface ZoomControlBarProps {
  bus: ZoomControlBus;
  minZoom?: number;
  maxZoom?: number;
  className?: string;
  onMenuOpenChange?: (open: boolean) => void;
}

const MIN_PERCENT_FALLBACK = Math.round(CANVAS_MIN_ZOOM * 100);
const MAX_PERCENT_FALLBACK = Math.round(CANVAS_MAX_ZOOM * 100);

function ZoomControlBarComponent({
  bus,
  minZoom = CANVAS_MIN_ZOOM,
  maxZoom = CANVAS_MAX_ZOOM,
  className,
  onMenuOpenChange,
}: ZoomControlBarProps) {
  const zoomPercent = useSyncExternalStore(
    bus.subscribe,
    bus.getPercentSnapshot,
    bus.getPercentSnapshot,
  );
  const [menuOpen, setMenuOpen] = useState(false);
  const wrapRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    onMenuOpenChange?.(menuOpen);
    return () => {
      if (menuOpen) onMenuOpenChange?.(false);
    };
  }, [menuOpen, onMenuOpenChange]);

  const minPercent = Math.round(minZoom * 100);
  const maxPercent = Math.round(maxZoom * 100);
  const atMin = zoomPercent <= minPercent;
  const atMax = zoomPercent >= maxPercent;

  const closeMenu = useCallback(() => {
    setMenuOpen(false);
  }, []);

  useEscapeLayer(menuOpen, closeMenu);

  useEffect(() => {
    if (!menuOpen) return;
    const handlePointerDown = (event: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(event.target as Node)) {
        setMenuOpen(false);
      }
    };
    document.addEventListener('mousedown', handlePointerDown);
    return () => {
      document.removeEventListener('mousedown', handlePointerDown);
    };
  }, [menuOpen]);

  const stopCanvasPropagation = useCallback((event: ReactMouseEvent) => {
    event.stopPropagation();
  }, []);

  const handleZoomOut = useCallback(() => {
    if (atMin) return;
    playUiSound('pill');
    bus.stepZoom('out');
  }, [atMin, bus]);

  const handleZoomIn = useCallback(() => {
    if (atMax) return;
    playUiSound('pill');
    bus.stepZoom('in');
  }, [atMax, bus]);

  const handleSelectPreset = useCallback(
    (level: number) => {
      playUiSound('pill');
      bus.zoomTo(level);
      setMenuOpen(false);
    },
    [bus],
  );

  const handleFitView = useCallback(() => {
    playUiSound('pill');
    bus.fitView();
    setMenuOpen(false);
  }, [bus]);

  const sliderRatio =
    maxPercent > minPercent
      ? Math.max(0, Math.min(1, (zoomPercent - minPercent) / (maxPercent - minPercent)))
      : 0;

  const sliderStyle = {
    '--tg-zoom-ratio': `${Math.round(sliderRatio * 1000) / 10}%`,
  } as CSSProperties;

  return (
    <div
      ref={wrapRef}
      className={`tg-zoom-control${menuOpen ? ' is-open' : ''}${className ? ` ${className}` : ''}`}
      data-testid="tg-zoom-control"
      role="group"
      aria-label="画布缩放控制"
      onDoubleClick={stopCanvasPropagation}
    >
      {menuOpen ? (
        <div
          className="tg-zoom-popover"
          role="dialog"
          aria-label="选择缩放倍数"
        >
          <div className="tg-zoom-popover-head">
            <span className="tg-zoom-popover-title">缩放倍数</span>
            <span className="tg-zoom-popover-value">{zoomPercent}%</span>
          </div>

          <div className="tg-zoom-slider-row">
            <input
              type="range"
              className="tg-zoom-slider"
              aria-label="拖动调节缩放倍数"
              min={minPercent || MIN_PERCENT_FALLBACK}
              max={maxPercent || MAX_PERCENT_FALLBACK}
              step={1}
              value={zoomPercent}
              style={sliderStyle}
              onChange={(event) => {
                const nextPct = Number(event.target.value);
                if (Number.isFinite(nextPct)) {
                  bus.zoomTo(nextPct / 100, { immediate: true });
                }
              }}
            />
          </div>

          <div className="tg-zoom-presets" role="group" aria-label="快捷缩放比例">
            {ZOOM_PRESETS.filter((p) => p >= minZoom - 0.001 && p <= maxZoom + 0.001).map(
              (preset) => {
                const pct = Math.round(preset * 100);
                const isActive = Math.abs(zoomPercent - pct) <= 1;
                return (
                  <button
                    key={pct}
                    type="button"
                    className={`tg-zoom-preset-btn${isActive ? ' is-active' : ''}`}
                    aria-pressed={isActive}
                    onClick={() => handleSelectPreset(preset)}
                  >
                    {pct}%
                  </button>
                );
              },
            )}
          </div>

          <button
            type="button"
            className="tg-zoom-fit-menu-btn"
            onClick={handleFitView}
          >
            适配全部卡片
          </button>
        </div>
      ) : null}

      <button
        type="button"
        className="tg-zoom-btn"
        disabled={atMin}
        aria-label="缩小画布"
        title="缩小画布"
        onClick={handleZoomOut}
      >
        <svg viewBox="0 0 14 14" width="12" height="12" aria-hidden="true">
          <path d="M3 7h8" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
        </svg>
      </button>

      <button
        type="button"
        className={`tg-zoom-readout${menuOpen ? ' is-open' : ''}`}
        aria-label={`当前缩放 ${zoomPercent}%，点击调整缩放倍数`}
        aria-haspopup="dialog"
        aria-expanded={menuOpen}
        title="点击调节缩放滑块或选择快捷倍数"
        onClick={() => setMenuOpen((prev) => !prev)}
      >
        <span>{zoomPercent}%</span>
      </button>

      <button
        type="button"
        className="tg-zoom-btn"
        disabled={atMax}
        aria-label="放大画布"
        title="放大画布"
        onClick={handleZoomIn}
      >
        <svg viewBox="0 0 14 14" width="12" height="12" aria-hidden="true">
          <path
            d="M7 3v8M3 7h8"
            stroke="currentColor"
            strokeWidth="1.5"
            strokeLinecap="round"
          />
        </svg>
      </button>

      <span className="tg-zoom-divider" aria-hidden="true" />

      <button
        type="button"
        className="tg-zoom-btn"
        aria-label="适配全部卡片视野"
        title="适配全部卡片视野"
        onClick={handleFitView}
      >
        <svg viewBox="0 0 14 14" width="12" height="12" aria-hidden="true">
          <path
            d="M2.25 5.25V3a.75.75 0 0 1 .75-.75h2.25M8.75 2.25H11a.75.75 0 0 1 .75.75v2.25M11.75 8.75V11a.75.75 0 0 1-.75.75H8.75M5.25 11.75H3a.75.75 0 0 1-.75-.75V8.75"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.4"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      </button>
    </div>
  );
}

export const ZoomControlBar = memo(ZoomControlBarComponent);
