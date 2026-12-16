import './writing-scene.css';
import { useId } from 'react';

/** Decorative light ribbons drawn for the supplied reference; CSS/SVG web glass approximation. */
export function AuroraBackdrop() {
  // 渐变/滤镜 id 加实例前缀，避免组件多实例挂载时全局 id 冲突、url(#…) 引用串扰。
  const uid = useId();
  const spectrumId = `${uid}-ribbon-spectrum`;
  const coreId = `${uid}-ribbon-core`;
  const hazeId = `${uid}-ribbon-haze`;
  const softId = `${uid}-ribbon-soft`;
  return <div className="aurora-scene" aria-hidden="true">
    <svg className="aurora-ribbons" viewBox="0 0 1600 900" preserveAspectRatio="none" focusable="false">
      <defs>
        <linearGradient id={spectrumId} x1="0" y1="0" x2="1" y2="0">
          <stop offset="0" stopColor="#598dff" /><stop offset=".28" stopColor="#a37cff" />
          <stop offset=".6" stopColor="#7260f7" /><stop offset="1" stopColor="#b48bff" />
        </linearGradient>
        <linearGradient id={coreId} x1="0" y1="0" x2="1" y2="0">
          <stop offset="0" stopColor="#77c8ff" /><stop offset=".32" stopColor="#bd8cff" />
          <stop offset=".6" stopColor="#87aeff" /><stop offset="1" stopColor="#a58bff" />
        </linearGradient>
        <filter id={hazeId} x="-40%" y="-100%" width="180%" height="300%"><feGaussianBlur stdDeviation="38" /></filter>
        <filter id={softId} x="-30%" y="-70%" width="160%" height="240%"><feGaussianBlur stdDeviation="13" /></filter>
      </defs>
      <g fill="none" className="aurora-ribbon-flow">
        <path className="ribbon-halo" d="M -240 70 C 110 520 370 570 740 650 S 1290 650 1790 255" stroke={`url(#${spectrumId})`} strokeWidth="180" filter={`url(#${hazeId})`} />
        <path d="M -220 70 C 170 525 375 560 750 650 S 1310 625 1790 260" stroke={`url(#${spectrumId})`} strokeWidth="88" filter={`url(#${softId})`} opacity=".84" />
        <path d="M -180 150 C 200 560 455 590 790 667 S 1340 580 1770 315" stroke={`url(#${coreId})`} strokeWidth="29" filter={`url(#${softId})`} opacity=".9" />
      </g>
      <g fill="none" className="aurora-ribbon-flow aurora-ribbon-flow--lower">
        <path d="M -190 515 C 270 755 485 465 1000 760 S 1450 925 1770 675" stroke={`url(#${spectrumId})`} strokeWidth="115" filter={`url(#${hazeId})`} opacity=".65" />
        <path d="M -130 685 C 265 985 735 595 1240 860" stroke={`url(#${coreId})`} strokeWidth="58" filter={`url(#${hazeId})`} opacity=".46" />
      </g>
    </svg>
    <div className="aurora-dots" />
    <div className="aurora-vignette" />
  </div>;
}
