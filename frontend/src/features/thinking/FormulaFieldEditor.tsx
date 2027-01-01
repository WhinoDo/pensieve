import { useEffect, useRef, useState } from 'react';
import type { MathfieldElement } from 'mathlive';
import { SlidingCapsuleThumb, useSlidingCapsule } from '../../ui/motion';
import { playUiSound } from '../../ui/sound';
import { FormulaRenderer } from './FormulaRenderer';
import { MAX_LATEX_LENGTH, normalizeLatexInput } from './types';

type MathLiveModule = typeof import('mathlive');

let cachedMathLivePromise: Promise<MathLiveModule> | null = null;

function getVirtualKeyboard() {
  return typeof window !== 'undefined' ? window.mathVirtualKeyboard : undefined;
}

function loadMathLive(): Promise<MathLiveModule> {
  if (!cachedMathLivePromise) {
    cachedMathLivePromise = import('mathlive')
      .then((mod) => {
        // 复用 katex/dist/katex.min.css 已随 Vite 离线打包的 KaTeX_*.woff2 字体，避免相对路径 404
        mod.MathfieldElement.fontsDirectory = null;
        mod.MathfieldElement.soundsDirectory = null;
        return mod;
      })
      .catch((err) => {
        cachedMathLivePromise = null;
        throw err;
      });
  }
  return cachedMathLivePromise;
}

export interface FormulaFieldEditorProps {
  value: string;
  onChange: (nextLatex: string) => void;
  onSaveShortcut?: () => void;
  onComposingChange?: (composing: boolean) => void;
  disabled?: boolean;
  placeholder?: string;
}

/**
 * 单实例按需懒加载的公式编辑器（仅在选中/编辑公式卡片时挂载）：
 * - 可视化模式：动态加载 MathLive <math-field>（支持分式/根号/上下标填空与虚拟键盘）；
 * - 源码模式：等宽 LaTeX 源码框 + KaTeX 实时预览，加载失败时自动回退到此模式。
 */
export function FormulaFieldEditor({
  value,
  onChange,
  onSaveShortcut,
  onComposingChange,
  disabled = false,
  placeholder = '例如 \\frac{QK^T}{\\sqrt{d_k}}',
}: FormulaFieldEditorProps) {
  const [editorMode, setEditorMode] = useState<'visual' | 'source'>('visual');
  const [mathLiveStatus, setMathLiveStatus] = useState<'loading' | 'ready' | 'failed'>('loading');
  const [keyboardVisible, setKeyboardVisible] = useState(false);
  const modeCapsule = useSlidingCapsule(editorMode);

  const hostRef = useRef<HTMLDivElement>(null);
  const mfRef = useRef<MathfieldElement | null>(null);
  const modRef = useRef<MathLiveModule | null>(null);
  const onChangeRef = useRef(onChange);
  const onSaveRef = useRef(onSaveShortcut);
  const onComposingRef = useRef(onComposingChange);
  const latestValueRef = useRef(value);

  onChangeRef.current = onChange;
  onSaveRef.current = onSaveShortcut;
  onComposingRef.current = onComposingChange;
  latestValueRef.current = value;

  useEffect(() => {
    if (editorMode !== 'visual') {
      const kbd = getVirtualKeyboard();
      if (kbd?.visible) {
        kbd.hide();
      }
      setKeyboardVisible(false);
      return;
    }

    let disposed = false;
    let mountedEl: MathfieldElement | null = null;
    let cleanupListeners: (() => void) | null = null;

    setMathLiveStatus(modRef.current ? 'ready' : 'loading');

    loadMathLive()
      .then((mod) => {
        if (disposed) return;
        modRef.current = mod;
        const host = hostRef.current;
        if (!host) return;
        host.innerHTML = '';

        const el = document.createElement('math-field') as MathfieldElement;
        el.className = 'tg-formula-mathfield';
        el.setAttribute('aria-label', '可视化公式编辑器');
        el.mathVirtualKeyboardPolicy = 'manual';
        el.smartMode = false;
        el.readOnly = disabled;
        el.placeholder = placeholder;
        el.value = latestValueRef.current;

        const handleInput = () => {
          const next = el.getValue('latex-unstyled');
          onChangeRef.current(next);
        };
        const handleKeyDown = (event: KeyboardEvent) => {
          if (event.isComposing) return;
          if ((event.metaKey || event.ctrlKey) && !event.shiftKey && event.key.toLowerCase() === 's') {
            event.preventDefault();
            event.stopPropagation();
            onSaveRef.current?.();
            return;
          }
          if (event.key === 'Escape') {
            const kbd = getVirtualKeyboard();
            if (kbd?.visible) {
              event.preventDefault();
              event.stopPropagation();
              kbd.hide();
              setKeyboardVisible(false);
            }
            return;
          }
          // 阻止画布快捷键（如单键 g 光点漫游、删除、空格、方向键）抢占公式编辑
          if (
            event.key === 'Backspace' ||
            event.key === 'Delete' ||
            event.key === 'ArrowLeft' ||
            event.key === 'ArrowRight' ||
            event.key === 'ArrowUp' ||
            event.key === 'ArrowDown' ||
            event.key === ' ' ||
            (event.key.length === 1 && !event.metaKey && !event.ctrlKey && !event.altKey)
          ) {
            event.stopPropagation();
          }
        };
        const handleCompStart = () => onComposingRef.current?.(true);
        const handleCompEnd = () => onComposingRef.current?.(false);
        const handleGeomChange = () => {
          setKeyboardVisible(Boolean(getVirtualKeyboard()?.visible));
        };

        const kbd = getVirtualKeyboard();
        el.addEventListener('input', handleInput);
        el.addEventListener('keydown', handleKeyDown);
        el.addEventListener('compositionstart', handleCompStart);
        el.addEventListener('compositionend', handleCompEnd);
        kbd?.addEventListener('geometrychange', handleGeomChange);

        cleanupListeners = () => {
          el.removeEventListener('input', handleInput);
          el.removeEventListener('keydown', handleKeyDown);
          el.removeEventListener('compositionstart', handleCompStart);
          el.removeEventListener('compositionend', handleCompEnd);
          const curKbd = getVirtualKeyboard();
          curKbd?.removeEventListener('geometrychange', handleGeomChange);
          if (curKbd?.visible) {
            curKbd.hide();
          }
        };

        host.appendChild(el);
        mountedEl = el;
        mfRef.current = el;
        setMathLiveStatus('ready');
      })
      .catch(() => {
        if (disposed) return;
        setMathLiveStatus('failed');
        setEditorMode('source');
      });

    return () => {
      disposed = true;
      cleanupListeners?.();
      if (mountedEl && mountedEl.parentElement) {
        mountedEl.parentElement.removeChild(mountedEl);
      }
      if (mfRef.current === mountedEl) {
        mfRef.current = null;
      }
      onComposingRef.current?.(false);
    };
  }, [editorMode, disabled, placeholder]);

  // 外部切换卡片或还原草稿时同步 <math-field> 值
  useEffect(() => {
    const mf = mfRef.current;
    if (!mf) return;
    if (mf.getValue('latex-unstyled') !== value) {
      mf.setValue(value, { silenceNotifications: true });
    }
  }, [value]);

  const toggleVirtualKeyboard = () => {
    const kbd = getVirtualKeyboard();
    const mf = mfRef.current;
    if (!kbd || !mf) return;
    if (kbd.visible) {
      kbd.hide();
      setKeyboardVisible(false);
    } else {
      mf.focus();
      kbd.show();
      setKeyboardVisible(true);
    }
  };

  const normalizedPreview = normalizeLatexInput(value);
  const hasInvalidLatex = Boolean(value.trim()) && !normalizedPreview;

  return (
    <div className="tg-formula-editor nodrag">
      <div className="tg-formula-editor-head">
        <span className="tg-formula-editor-title">LaTeX 公式</span>
        <div className="tg-formula-editor-controls">
          {editorMode === 'visual' && mathLiveStatus === 'ready' && !disabled ? (
            <button
              type="button"
              className={`tg-formula-editor-btn${keyboardVisible ? ' is-active' : ''}`}
              aria-pressed={keyboardVisible}
              title="展开或收起可视化数学符号键盘"
              onClick={toggleVirtualKeyboard}
            >
              ⌨ 键盘
            </button>
          ) : null}
          <div
            ref={modeCapsule.trackRef}
            className="tg-formula-mode-switch"
            role="tablist"
            aria-label="公式编辑模式"
            data-slider-ready={modeCapsule.ready ? 'true' : 'false'}
          >
            <SlidingCapsuleThumb
              geometry={modeCapsule.geometry}
              animate={modeCapsule.animate}
              className="tg-formula-mode-pill"
            />
            <button
              ref={(el) => modeCapsule.setItemRef('visual', el)}
              type="button"
              role="tab"
              aria-selected={editorMode === 'visual'}
              className={editorMode === 'visual' ? 'is-active' : undefined}
              disabled={mathLiveStatus === 'failed'}
              onClick={() => {
                if (editorMode !== 'visual') playUiSound('pill');
                setEditorMode('visual');
              }}
            >
              可视化
            </button>
            <button
              ref={(el) => modeCapsule.setItemRef('source', el)}
              type="button"
              role="tab"
              aria-selected={editorMode === 'source'}
              className={editorMode === 'source' ? 'is-active' : undefined}
              onClick={() => {
                if (editorMode !== 'source') playUiSound('pill');
                setEditorMode('source');
              }}
            >
              源码
            </button>
          </div>
        </div>
      </div>

      {editorMode === 'visual' ? (
        <div className="tg-formula-mathfield-shell">
          {mathLiveStatus === 'loading' ? (
            <div className="tg-formula-mathfield-loading">
              <FormulaRenderer latex={normalizedPreview} displayMode={false} placeholder="正在加载可视化公式编辑器…" />
            </div>
          ) : null}
          <div
            ref={hostRef}
            className="tg-formula-mathfield-host"
            hidden={mathLiveStatus !== 'ready'}
          />
        </div>
      ) : (
        <div className="tg-formula-source-wrap">
          <textarea
            className="tg-formula-source-input"
            aria-label="LaTeX 公式源码"
            rows={2}
            maxLength={MAX_LATEX_LENGTH}
            value={value}
            disabled={disabled}
            placeholder={placeholder}
            onChange={(e) => onChange(e.target.value)}
            onCompositionStart={() => onComposingChange?.(true)}
            onCompositionEnd={() => onComposingChange?.(false)}
          />
          <div className="tg-formula-source-preview">
            {hasInvalidLatex ? (
              <p className="tg-formula-source-error" role="alert">
                公式语法不完整或含未知宏，请检查反斜杠与花括号
              </p>
            ) : (
              <FormulaRenderer
                latex={normalizedPreview}
                displayMode
                placeholder="输入 LaTeX 后在此实时预览"
              />
            )}
          </div>
        </div>
      )}
    </div>
  );
}
