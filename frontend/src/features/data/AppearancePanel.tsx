import { useRef, useSyncExternalStore, type KeyboardEvent } from 'react';
import { motion, useReducedMotion } from 'motion/react';
import { isLocalDesktop } from '../../api/base';
import {
  getIconPreference,
  getResolvedIconTone,
  setIconPreference,
  subscribeIconPreference,
  type IconPreference,
  type ResolvedIconTone,
} from '../../ui/iconPreference';
import { BrandMark, EASE_OUT_EXPO } from '../../ui/motion';

type FeedbackHandler = (feedback: { text: string; tone: 'info' | 'success' | 'error' } | null) => void;

const ICON_OPTIONS: readonly {
  value: IconPreference;
  title: string;
  subtitle: string;
  desc: string;
}[] = [
  {
    value: 'dark',
    title: '深色 · 曜石青玉',
    subtitle: '默认推荐',
    desc: '暖黑曜石底搭配象牙树干、纯实色青玉液面与琥珀顶冠节点，深浅桌面均沉稳醒目。',
  },
  {
    value: 'light',
    title: '浅色 · 暖亚麻墨玉',
    subtitle: '纸墨反差',
    desc: '暖亚麻纸底搭配墨玉树干与青玉液面，在普遍偏暗的 Dock 与任务栏中一眼跳出。',
  },
  {
    value: 'auto',
    title: '跟随界面主题',
    subtitle: '自动切换',
    desc: '随 Pensieve 浅色 / 深色界面主题自动切换对应图标，保持内外视觉同调。',
  },
];

function isMacClient(): boolean {
  if (typeof navigator === 'undefined') return false;
  return /mac/i.test(navigator.platform || navigator.userAgent);
}

export function AppearancePanel({ onFeedback }: { onFeedback?: FeedbackHandler }) {
  const reduced = useReducedMotion();
  const preference = useSyncExternalStore<IconPreference>(
    subscribeIconPreference,
    getIconPreference,
    () => 'dark',
  );
  const resolvedTone = useSyncExternalStore<ResolvedIconTone>(
    subscribeIconPreference,
    getResolvedIconTone,
    () => 'dark',
  );
  const radioRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const mac = isMacClient();
  const staticExt = mac ? '.icns' : '.ico';
  const revealVerb = mac ? '在访达中显示' : '在文件夹中显示';

  const handleRadioKeyDown = (index: number, event: KeyboardEvent<HTMLButtonElement>) => {
    let delta = 0;
    if (event.key === 'ArrowRight' || event.key === 'ArrowDown') delta = 1;
    else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') delta = -1;
    else return;
    event.preventDefault();
    const nextIdx = (index + delta + ICON_OPTIONS.length) % ICON_OPTIONS.length;
    const nextOpt = ICON_OPTIONS[nextIdx];
    if (!nextOpt) return;
    handleSelect(nextOpt.value);
    radioRefs.current[nextIdx]?.focus();
  };

  const handleSelect = (next: IconPreference) => {
    setIconPreference(next);
    const label =
      next === 'dark'
        ? '深色（曜石青玉）'
        : next === 'light'
          ? '浅色（暖亚麻墨玉）'
          : '跟随界面主题';
    onFeedback?.({
      text: isLocalDesktop
        ? mac
          ? `应用图标已切换为「${label}」，应用内顶栏徽标已即时刷新（如需替换访达与程序坞图标，请点击下方「在访达中显示」手动替换 ${staticExt}）。`
          : `应用图标已切换为「${label}」，运行中的系统图标与顶栏徽标已即时刷新。`
        : `应用图标已切换为「${label}」，顶栏徽标与浏览器标签页图标已即时刷新。`,
      tone: 'success',
    });
  };

  const handleReveal = async (tone: ResolvedIconTone) => {
    const reveal = window.pensieveWorkspace?.revealIconAsset;
    if (!reveal) return;
    try {
      const res = await reveal(tone);
      if (res.ok) {
        onFeedback?.({
          text: `已定位${tone === 'light' ? '浅色' : '深色'}图标文件（${staticExt}），可按需拖入系统「显示简介」或快捷方式属性替换。`,
          tone: 'info',
        });
      } else {
        onFeedback?.({
          text: res.error || '未能定位静态图标文件',
          tone: 'error',
        });
      }
    } catch {
      onFeedback?.({ text: '未能打开静态图标所在目录', tone: 'error' });
    }
  };

  return (
    <motion.div
      className="ps-stack"
      initial={reduced ? false : { opacity: 0, y: 5 }}
      animate={{ opacity: 1, y: 0 }}
      exit={reduced ? { opacity: 0 } : { opacity: 0, y: -4 }}
      transition={{ duration: 0.15, ease: EASE_OUT_EXPO }}
    >
      <section className="ps-card ps-stack" aria-labelledby="appearance-icon-heading">
        <div className="ps-section-head" style={{ marginBottom: 0 }}>
          <div className="ps-focus-tags">
            <h2 id="appearance-icon-heading">应用图标颜色</h2>
            <span className="ps-badge ps-badge--option">
              当前生效：{resolvedTone === 'light' ? '浅色 · 暖亚麻墨玉' : '深色 · 曜石青玉'}
            </span>
          </div>
        </div>
        <p className="ps-section-desc" style={{ marginBottom: 0 }}>
          在深色曜石与浅色暖亚麻两款「盆中思绪树」图标之间随时切换，立即同步至应用内顶栏徽标
          {isLocalDesktop
            ? mac
              ? '；macOS 程序坞与访达图标受系统应用包签名保护，可通过下方按钮定位对应 .icns 手动替换'
              : '以及运行中的系统任务栏图标'
            : '与浏览器标签页图标'}
          。
        </p>

        <div className="ps-icon-picker-grid" role="radiogroup" aria-label="选择应用图标风格">
          {ICON_OPTIONS.map((opt, index) => {
            const active = preference === opt.value;
            return (
              <button
                key={opt.value}
                ref={(el) => {
                  radioRefs.current[index] = el;
                }}
                type="button"
                role="radio"
                aria-checked={active}
                tabIndex={active ? 0 : -1}
                className={`ps-icon-choice${active ? ' is-active' : ''}`}
                onClick={() => handleSelect(opt.value)}
                onKeyDown={(event) => handleRadioKeyDown(index, event)}
              >
                <div className="ps-icon-choice-preview" aria-hidden="true">
                  {opt.value === 'auto' ? (
                    <span className="ps-icon-choice-dual">
                      <BrandMark size={38} tone="dark" />
                      <BrandMark size={38} tone="light" />
                    </span>
                  ) : (
                    <BrandMark size={52} tone={opt.value} />
                  )}
                </div>
                <div className="ps-icon-choice-body">
                  <div className="ps-icon-choice-head">
                    <strong>{opt.title}</strong>
                    <span className={`ps-badge${active ? ' ps-badge--issue' : ''}`}>
                      {active ? '已启用' : opt.subtitle}
                    </span>
                  </div>
                  <p>{opt.desc}</p>
                </div>
              </button>
            );
          })}
        </div>

        {isLocalDesktop && window.pensieveWorkspace?.revealIconAsset ? (
          <div className="ps-card-muted ps-icon-static-strip">
            <div className="ps-icon-static-copy">
              <strong>静态文件图标（未运行时）</strong>
              <p>
                受系统签名完整性保护，未运行时 Finder / 桌面快捷方式仍读取安装包默认图标；如需永久替换，可直接打开内置的{' '}
                <code>{staticExt}</code> 图标文件手动应用。
              </p>
            </div>
            <div className="ps-focus-secondary-actions" style={{ flexShrink: 0 }}>
              <button
                type="button"
                className="ps-btn ps-btn--sm"
                onClick={() => void handleReveal('light')}
              >
                {revealVerb}浅色 ({staticExt})
              </button>
              <button
                type="button"
                className="ps-btn ps-btn--ghost ps-btn--sm"
                onClick={() => void handleReveal('dark')}
              >
                {revealVerb}深色 ({staticExt})
              </button>
            </div>
          </div>
        ) : null}
      </section>
    </motion.div>
  );
}
