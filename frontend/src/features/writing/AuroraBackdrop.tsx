import './writing-scene.css';
import { useId } from 'react';

/**
 * V1 天际偏振光幕 + V3 冥想银丝（0 SVG 高斯模糊滤镜，满帧 120fps）：
 * - .aurora-horizon-veil：顶部 0%–24% 单色温径向偏振洗墙柔光，向中央思考区自然归零；
 * - .aurora-subsurface-halo：左下外侧安全口袋极低浓度单色底晕，承托银丝起点；
 * - svg.aurora-ribbons：顶部 1.25px 天际偏振切线 + 外侧发丝级冥想银丝弧线。
 */
export function AuroraBackdrop() {
  // 渐变 id 加实例前缀，避免组件多实例挂载时全局 id 冲突、url(#…) 引用串扰。
  const uid = useId();
  const rimId = `${uid}-horizon-rim`;
  const silverPrimaryId = `${uid}-silver-primary`;
  const silverSecondaryId = `${uid}-silver-secondary`;
  return (
    <div className="aurora-scene" aria-hidden="true">
      <div className="aurora-horizon-veil" />
      <div className="aurora-subsurface-halo" />
      <svg className="aurora-ribbons" viewBox="0 0 1600 900" preserveAspectRatio="none" focusable="false">
        <defs>
          <linearGradient id={rimId} x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="var(--aurora-rim-edge)" stopOpacity="0" />
            <stop offset="28%" stopColor="var(--aurora-rim-edge)" stopOpacity="0.58" />
            <stop offset="52%" stopColor="var(--aurora-rim-core)" stopOpacity="0.88" />
            <stop offset="76%" stopColor="var(--aurora-rim-edge)" stopOpacity="0.5" />
            <stop offset="100%" stopColor="var(--aurora-rim-edge)" stopOpacity="0" />
          </linearGradient>
          <linearGradient id={silverPrimaryId} x1="0" y1="1" x2="1" y2="0">
            <stop offset="0%" stopColor="var(--aurora-silver-main)" stopOpacity="0" />
            <stop offset="18%" stopColor="var(--aurora-silver-main)" stopOpacity="0.78" />
            <stop offset="54%" stopColor="var(--aurora-silver-sub)" stopOpacity="0.52" />
            <stop offset="88%" stopColor="var(--aurora-silver-main)" stopOpacity="0" />
          </linearGradient>
          <linearGradient id={silverSecondaryId} x1="0" y1="1" x2="1" y2="0">
            <stop offset="0%" stopColor="var(--aurora-silver-sub)" stopOpacity="0" />
            <stop offset="30%" stopColor="var(--aurora-silver-main)" stopOpacity="0.56" />
            <stop offset="72%" stopColor="var(--aurora-silver-sub)" stopOpacity="0.36" />
            <stop offset="100%" stopColor="var(--aurora-silver-main)" stopOpacity="0" />
          </linearGradient>
        </defs>
        <path
          className="aurora-horizon-arc"
          d="M 90 -6 Q 800 96 1510 -6"
          fill="none"
          stroke={`url(#${rimId})`}
          strokeWidth="1.25"
          vectorEffect="non-scaling-stroke"
        />
        <g fill="none" className="aurora-ribbon-flow">
          <path
            className="aurora-silver-primary"
            d="M -60 818 C 250 760, 390 520, 740 492 S 1265 262, 1660 112"
            stroke={`url(#${silverPrimaryId})`}
            strokeWidth="1.3"
            strokeLinecap="round"
            vectorEffect="non-scaling-stroke"
          />
          <path
            className="aurora-silver-harmonic"
            d="M 24 868 C 330 796, 480 582, 835 546 S 1310 342, 1630 198"
            stroke={`url(#${silverPrimaryId})`}
            strokeWidth="0.75"
            strokeLinecap="round"
            opacity="0.58"
            vectorEffect="non-scaling-stroke"
          />
        </g>
        <g fill="none" className="aurora-ribbon-flow aurora-ribbon-flow--lower">
          <path
            className="aurora-silver-echo"
            d="M 520 912 C 835 790, 1140 690, 1640 520"
            stroke={`url(#${silverSecondaryId})`}
            strokeWidth="0.85"
            strokeLinecap="round"
            opacity="0.62"
            vectorEffect="non-scaling-stroke"
          />
        </g>
      </svg>
      <div className="aurora-dots" />
      <div className="aurora-vignette" />
    </div>
  );
}
