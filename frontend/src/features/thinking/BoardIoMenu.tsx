import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { copyTextSafe } from '../../ui/clipboard';
import { isImeKeyEvent } from '../../ui/ime';
import {
  BOARD_EXPORT_OPTIONS,
  BOARD_IMPORT_ACCEPT,
  readBoardImportFile,
  triggerBlobDownload,
  type BoardExportFormat,
  type PreviewableExportFormat,
  type ReadImportFileResult,
  type SvgExportTheme,
} from './boardIo';

export interface ExportPreviewPayload {
  format: PreviewableExportFormat;
  filename: string;
  mimeType: string;
  content: string;
}

export interface BoardIoMenuProps {
  hasNodes: boolean;
  /** 是否存在非候选/非盲点的正式卡片（缺省与 hasNodes 相同，防止仅候选画板导出 0 卡空白图） */
  hasCommittedNodes?: boolean;
  busy?: boolean;
  onImportFile?: (file: ReadImportFileResult) => Promise<void> | void;
  onExportFormat?: (
    format: BoardExportFormat,
    includeCandidates: boolean,
    svgTheme?: SvgExportTheme,
  ) => Promise<void> | void;
  onPreviewFormat?: (
    format: PreviewableExportFormat,
    options: { includeCandidates: boolean; svgTheme: SvgExportTheme },
  ) => Promise<ExportPreviewPayload>;
  hideEmojiIcons?: boolean;
}

export function BoardIoMenu({
  hasNodes,
  hasCommittedNodes,
  busy = false,
  onImportFile,
  onExportFormat,
  onPreviewFormat,
  hideEmojiIcons = true,
}: BoardIoMenuProps) {
  const [open, setOpen] = useState(false);
  const [includeCandidates, setIncludeCandidates] = useState(false);
  const [svgTheme, setSvgTheme] = useState<SvgExportTheme>('adaptive');
  const [localError, setLocalError] = useState<string | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [preview, setPreview] = useState<ExportPreviewPayload | null>(null);
  const [svgViewTab, setSvgViewTab] = useState<'render' | 'source'>('render');
  const [svgBackdrop, setSvgBackdrop] = useState<'light' | 'dark'>('dark');
  const [copied, setCopied] = useState(false);
  const [popoverCoords, setPopoverCoords] = useState<{ top: number; left: number; maxHeight: number } | null>(null);
  const containerRef = useRef<HTMLDivElement | null>(null);
  const triggerBtnRef = useRef<HTMLButtonElement | null>(null);
  const popoverRef = useRef<HTMLDivElement | null>(null);
  const previewDialogRef = useRef<HTMLDivElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const wasMenuOpenRef = useRef(false);
  const restoreMenuFocusRef = useRef(false);
  const wasPreviewOpenRef = useRef(false);

  const updatePopoverPosition = useCallback(() => {
    const trigger = triggerBtnRef.current;
    if (!trigger || typeof window === 'undefined') return;
    const rect = trigger.getBoundingClientRect();
    const vw = window.innerWidth || 1024;
    const vh = window.innerHeight || 768;
    const menuWidth = Math.min(380, Math.max(240, vw - 24));
    const margin = 12;
    const left = Math.max(margin, Math.min(rect.right - menuWidth, vw - menuWidth - margin));
    const top = Math.max(margin, Math.min(rect.bottom + 6, vh - 140));
    const maxHeight = Math.max(180, vh - top - margin);
    setPopoverCoords({ top, left, maxHeight });
  }, []);

  useLayoutEffect(() => {
    if (!open) {
      setPopoverCoords(null);
      return;
    }
    updatePopoverPosition();
    const handleReposition = () => updatePopoverPosition();
    window.addEventListener('resize', handleReposition);
    window.addEventListener('scroll', handleReposition, true);
    return () => {
      window.removeEventListener('resize', handleReposition);
      window.removeEventListener('scroll', handleReposition, true);
    };
  }, [open, updatePopoverPosition]);

  useEffect(() => {
    if (!open) {
      if (wasMenuOpenRef.current) {
        wasMenuOpenRef.current = false;
        if (restoreMenuFocusRef.current) {
          restoreMenuFocusRef.current = false;
          triggerBtnRef.current?.focus({ preventScroll: true });
        }
      }
      return;
    }

    wasMenuOpenRef.current = true;
    const popover = popoverRef.current;
    if (popover && !popover.contains(document.activeElement)) {
      const items = Array.from(
        popover.querySelectorAll<HTMLButtonElement>('[role="menuitem"]:not([disabled])'),
      );
      if (items.length > 0) {
        items[0]?.focus({ preventScroll: true });
      } else {
        popover.focus({ preventScroll: true });
      }
    }

    const handlePointerDown = (event: MouseEvent) => {
      const target = event.target as Node | null;
      if (
        target &&
        !containerRef.current?.contains(target) &&
        !popoverRef.current?.contains(target)
      ) {
        restoreMenuFocusRef.current = false;
        setOpen(false);
      }
    };
    const handleMenuKeyDown = (event: KeyboardEvent) => {
      if (isImeKeyEvent(event)) return;
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        restoreMenuFocusRef.current = true;
        setOpen(false);
        return;
      }
      const activePopover = popoverRef.current;
      if (!activePopover) return;
      const target = event.target as Node | null;
      const inMenuContext =
        (target !== null && activePopover.contains(target)) ||
        activePopover.contains(document.activeElement) ||
        document.activeElement === triggerBtnRef.current;
      if (!inMenuContext) return;
      if (
        event.key !== 'ArrowDown' &&
        event.key !== 'ArrowUp' &&
        event.key !== 'Home' &&
        event.key !== 'End'
      ) {
        return;
      }
      const items = Array.from(
        activePopover.querySelectorAll<HTMLButtonElement>('[role="menuitem"]:not([disabled])'),
      );
      if (items.length === 0) return;
      event.preventDefault();
      event.stopPropagation();
      const currentIndex = items.indexOf(document.activeElement as HTMLButtonElement);
      let nextIndex = 0;
      if (event.key === 'ArrowDown') {
        nextIndex = currentIndex < 0 ? 0 : (currentIndex + 1) % items.length;
      } else if (event.key === 'ArrowUp') {
        nextIndex = currentIndex <= 0 ? items.length - 1 : currentIndex - 1;
      } else if (event.key === 'Home') {
        nextIndex = 0;
      } else {
        nextIndex = items.length - 1;
      }
      items[nextIndex]?.focus({ preventScroll: true });
    };
    document.addEventListener('mousedown', handlePointerDown);
    document.addEventListener('keydown', handleMenuKeyDown, true);
    return () => {
      document.removeEventListener('mousedown', handlePointerDown);
      document.removeEventListener('keydown', handleMenuKeyDown, true);
    };
  }, [open]);

  useEffect(() => {
    if (!preview) {
      if (wasPreviewOpenRef.current) {
        wasPreviewOpenRef.current = false;
        triggerBtnRef.current?.focus({ preventScroll: true });
      }
      return;
    }

    wasPreviewOpenRef.current = true;
    const dialog = previewDialogRef.current;
    if (dialog && !dialog.contains(document.activeElement)) {
      dialog.focus({ preventScroll: true });
    }

    const handlePreviewKeyDown = (event: KeyboardEvent) => {
      if (isImeKeyEvent(event) || event.key !== 'Escape') return;
      event.preventDefault();
      event.stopPropagation();
      setPreview(null);
    };
    document.addEventListener('keydown', handlePreviewKeyDown, true);
    return () => {
      document.removeEventListener('keydown', handlePreviewKeyDown, true);
    };
  }, [preview]);

  const handleCopyPreview = useCallback(async () => {
    if (!preview) return;
    const ok = await copyTextSafe(preview.content);
    if (ok) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    }
  }, [preview]);

  if (!onImportFile && !onExportFormat) return null;

  const handleFileChange = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = '';
    if (!file || !onImportFile) return;
    setLocalError(null);
    try {
      const payload = await readBoardImportFile(file);
      await onImportFile(payload);
      restoreMenuFocusRef.current = true;
      setOpen(false);
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : '导入失败');
    }
  };

  const handleExport = async (format: BoardExportFormat) => {
    if (!onExportFormat) return;
    setLocalError(null);
    try {
      await onExportFormat(format, includeCandidates, svgTheme);
      restoreMenuFocusRef.current = true;
      setOpen(false);
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : '导出失败');
    }
  };

  const handleOpenPreview = async (format: PreviewableExportFormat) => {
    if (!onPreviewFormat || previewLoading) return;
    setLocalError(null);
    setPreviewLoading(true);
    try {
      const res = await onPreviewFormat(format, { includeCandidates, svgTheme });
      setCopied(false);
      setSvgViewTab('render');
      setSvgBackdrop(
        document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light',
      );
      restoreMenuFocusRef.current = false;
      setPreview(res);
      setOpen(false);
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : '生成预览失败');
    } finally {
      setPreviewLoading(false);
    }
  };

  // 为自适应 SVG 预览模拟浅色/深色舞台底色下对应的 CSS 变量效果
  const renderedSvgPreviewHtml = (() => {
    if (!preview || preview.format !== 'svg') return '';
    if (svgTheme !== 'adaptive') return preview.content;
    if (svgBackdrop === 'dark') {
      return preview.content.replace(
        /@media\(prefers-color-scheme:dark\)\{:root\{([^}]+)\}\}/,
        ':root{$1}',
      );
    }
    return preview.content.replace(
      /@media\(prefers-color-scheme:dark\)\{:root\{[^}]+\}\}/,
      '',
    );
  })();

  return (
    <div ref={containerRef} className="tg-io-menu-wrap" style={{ position: 'relative' }}>
      <button
        ref={triggerBtnRef}
        type="button"
        data-testid="board-io-trigger-btn"
        className={`tg-icon-btn${open ? ' is-active' : ''}`}
        disabled={busy || previewLoading}
        aria-haspopup="menu"
        aria-expanded={open}
        title="导入或导出思考画板（研究汇编报告 / Markdown / XMind / Obsidian Canvas / OPML / Mermaid / 自适应 SVG / PNG）"
        onClick={() => {
          if (open) restoreMenuFocusRef.current = false;
          setOpen((prev) => !prev);
        }}
      >
        导入/导出
      </button>

      <input
        ref={fileInputRef}
        type="file"
        accept={BOARD_IMPORT_ACCEPT}
        style={{ display: 'none' }}
        onChange={(e) => void handleFileChange(e)}
      />

      {open && typeof document !== 'undefined'
        ? createPortal(
            <div
              ref={popoverRef}
              role="menu"
              tabIndex={-1}
              data-testid="board-io-popover"
              className="tg-io-popover"
              style={{
                position: 'fixed',
                left: popoverCoords ? `${popoverCoords.left}px` : undefined,
                right: popoverCoords ? undefined : 12,
                top: popoverCoords ? `${popoverCoords.top}px` : 56,
                width: 'min(380px, calc(100vw - 24px))',
                maxHeight: popoverCoords ? `${popoverCoords.maxHeight}px` : 'calc(100dvh - 80px)',
                overflowY: 'auto',
                zIndex: 1250,
                borderRadius: 12,
                padding: 8,
                outline: 'none',
                background: 'var(--ps-surface, var(--tg-surface, var(--panel, #ffffff)))',
                color: 'var(--ink, var(--tg-ink, #20212a))',
                border: '1px solid var(--ps-border, var(--tg-border, var(--line, rgba(15,23,42,0.12))))',
                boxShadow: 'var(--ps-modal-shadow, 0 14px 36px rgba(15,23,42,0.2))',
                display: 'flex',
                flexDirection: 'column',
                gap: 4,
              }}
            >
          {onImportFile ? (
            <>
              <button
                type="button"
                role="menuitem"
                className="tg-icon-btn"
                title="导入文件（.md / .xmind / .canvas / .opml / .json）"
                style={{
                  width: '100%',
                  justifyContent: 'flex-start',
                  padding: '7px 10px',
                  fontSize: 11.5,
                  color: 'var(--ink, var(--tg-ink, #20212a))',
                  whiteSpace: 'nowrap',
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                  textAlign: 'left',
                }}
                disabled={busy}
                onClick={() => fileInputRef.current?.click()}
              >
                导入文件（.md / .xmind / .canvas / .opml / .json）
              </button>
              <div
                style={{
                  height: 1,
                  margin: '4px 2px',
                  background: 'var(--ps-border, var(--tg-border, var(--line, rgba(15,23,42,0.12))))',
                }}
              />
            </>
          ) : null}

          {onExportFormat ? (
            <>
              <div
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  gap: 8,
                  padding: '2px 8px 2px',
                  fontSize: 11,
                  color: 'var(--ink-secondary, var(--tg-ink-secondary, #555568))',
                }}
              >
                <span style={{ whiteSpace: 'nowrap' }}>导出格式</span>
                <label
                  style={{
                    display: 'inline-flex',
                    flexDirection: 'row',
                    alignItems: 'center',
                    gap: 5,
                    flexShrink: 0,
                    cursor: 'pointer',
                    whiteSpace: 'nowrap',
                    color: 'var(--ink-secondary, var(--tg-ink-secondary, #555568))',
                  }}
                >
                  <input
                    type="checkbox"
                    style={{ margin: 0, padding: 0, width: 'auto', flexShrink: 0 }}
                    checked={includeCandidates}
                    onChange={(e) => setIncludeCandidates(e.target.checked)}
                  />
                  含候选/盲点
                </label>
              </div>

              <div
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  padding: '2px 8px 5px',
                  fontSize: 11,
                  gap: 6,
                }}
              >
                <span
                  style={{
                    color: 'var(--ink-secondary, var(--tg-ink-secondary, #555568))',
                    whiteSpace: 'nowrap',
                  }}
                >
                  SVG 配色
                </span>
                <div style={{ display: 'inline-flex', gap: 3 }}>
                  {(
                    [
                      ['adaptive', '自适应'],
                      ['light', '浅色'],
                      ['dark', '深色'],
                    ] as const
                  ).map(([modeKey, modeLabel]) => (
                    <button
                      key={modeKey}
                      type="button"
                      data-testid={`io-svg-theme-${modeKey}`}
                      className={`tg-icon-btn${svgTheme === modeKey ? ' is-active' : ''}`}
                      style={{
                        display: 'inline-flex',
                        alignItems: 'center',
                        justifyContent: 'center',
                        padding: '3px 8px',
                        fontSize: 10.5,
                        lineHeight: 1.2,
                        minHeight: 24,
                        color:
                          svgTheme === modeKey
                            ? undefined
                            : 'var(--ink-secondary, var(--tg-ink-secondary, #555568))',
                      }}
                      onClick={() => setSvgTheme(modeKey)}
                    >
                      {modeLabel}
                    </button>
                  ))}
                </div>
              </div>

              {(() => {
                const effectiveHasNodes = includeCandidates
                  ? hasNodes
                  : (hasCommittedNodes ?? hasNodes);
                return (
                  <>
                    {hasNodes && !effectiveHasNodes ? (
                      <div
                        data-testid="io-candidates-only-hint"
                        style={{
                          fontSize: 10.5,
                          color: 'var(--ink-secondary, var(--tg-ink-secondary, #555568))',
                          padding: '2px 8px 4px',
                          lineHeight: 1.4,
                        }}
                      >
                        当前仅含候选/盲点卡，请勾选上方「含候选/盲点」后再导出或预览。
                      </div>
                    ) : null}
                    {BOARD_EXPORT_OPTIONS.map((opt) => {
                      const disabled =
                        busy || previewLoading || (!effectiveHasNodes && opt.format !== 'json');
                      const canPreview = Boolean(
                        opt.previewable && onPreviewFormat && effectiveHasNodes,
                      );
                      return (
                        <div
                          key={opt.format}
                          style={{
                            display: 'flex',
                            alignItems: 'center',
                            gap: 6,
                            width: '100%',
                            minWidth: 0,
                          }}
                        >
                          <button
                            type="button"
                            role="menuitem"
                            data-testid={`io-export-${opt.format}`}
                            disabled={disabled}
                            title={`${opt.label} — ${opt.desc}`}
                            className="tg-icon-btn"
                            style={{
                              flex: '1 1 auto',
                              minWidth: 0,
                              display: 'flex',
                              alignItems: 'center',
                              justifyContent: 'space-between',
                              gap: 8,
                              padding: '6px 9px',
                              fontSize: 12,
                              color: 'var(--ink, var(--tg-ink, #20212a))',
                              overflow: 'hidden',
                              textAlign: 'left',
                            }}
                            onClick={() => void handleExport(opt.format)}
                          >
                            <span
                              style={{
                                fontWeight: opt.format === 'dossier' ? 600 : 500,
                                flex: '0 1 auto',
                                minWidth: 0,
                                overflow: 'hidden',
                                textOverflow: 'ellipsis',
                                whiteSpace: 'nowrap',
                              }}
                            >
                              {opt.label}
                            </span>
                            <span
                              style={{
                                fontSize: 10.5,
                                color: 'var(--ink-secondary, var(--tg-ink-secondary, #555568))',
                                flex: '0 3 auto',
                                minWidth: 0,
                                overflow: 'hidden',
                                textOverflow: 'ellipsis',
                                whiteSpace: 'nowrap',
                                textAlign: 'right',
                              }}
                            >
                              {opt.desc}
                            </span>
                          </button>
                          {canPreview ? (
                            <button
                              type="button"
                              data-testid={`io-preview-${opt.format}`}
                              disabled={disabled}
                              className="tg-icon-btn"
                              title={`即时预览并一键复制 ${opt.label}`}
                              style={{
                                flex: '0 0 auto',
                                padding: '5px 7px',
                                fontSize: 11,
                                color: 'var(--ink-secondary, var(--tg-ink-secondary, #555568))',
                                whiteSpace: 'nowrap',
                              }}
                              onClick={() =>
                                void handleOpenPreview(opt.format as PreviewableExportFormat)
                              }
                            >
                              预览
                            </button>
                          ) : null}
                        </div>
                      );
                    })}
                  </>
                );
              })()}
            </>
          ) : null}

          {localError ? (
            <div style={{ fontSize: 11.5, color: 'var(--danger, #dc2626)', padding: '4px 8px' }}>
              {localError}
            </div>
          ) : null}
            </div>,
            document.body,
          )
        : null}

      {preview && typeof document !== 'undefined'
        ? createPortal(
            <div
              role="presentation"
              style={{
                position: 'fixed',
                inset: 0,
                zIndex: 1300,
                background: 'rgba(15, 18, 22, 0.58)',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                padding: 20,
              }}
              onMouseDown={(e) => {
                if (e.target === e.currentTarget) setPreview(null);
              }}
            >
              <div
                ref={previewDialogRef}
                role="dialog"
                tabIndex={-1}
                aria-modal="true"
                aria-label="思考图谱导出预览与复制工作台"
                data-testid="board-export-preview-modal"
                style={{
                  width: 'min(980px, 95vw)',
                  height: 'min(760px, 89vh)',
                  borderRadius: 14,
                  background: 'var(--bg, #1e2120)',
                  color: 'var(--ink, #e6e9e6)',
                  border: '1px solid var(--glass-border, rgba(148,163,184,0.28))',
                  boxShadow: '0 24px 64px rgba(0,0,0,0.34)',
                  display: 'flex',
                  flexDirection: 'column',
                  overflow: 'hidden',
                  outline: 'none',
                }}
              >
                <header
                  style={{
                    display: 'flex',
                    flexWrap: 'wrap',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: 10,
                    padding: '12px 16px',
                    borderBottom: '1px solid var(--glass-border, rgba(148,163,184,0.22))',
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', gap: 10, minWidth: 0 }}>
                    <strong style={{ fontSize: 14 }}>{preview.filename}</strong>
                    <span style={{ fontSize: 11.5, opacity: 0.72 }}>
                      {preview.content.split('\n').length} 行 ·{' '}
                      {(new Blob([preview.content]).size / 1024).toFixed(1)} KB
                    </span>
                  </div>

                  <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                    {preview.format === 'svg' ? (
                      <>
                        <button
                          type="button"
                          data-testid="export-preview-svg-tab-render"
                          className={`tg-icon-btn${svgViewTab === 'render' ? ' is-active' : ''}`}
                          style={{ padding: '4px 9px', fontSize: 12 }}
                          onClick={() => setSvgViewTab('render')}
                        >
                          矢量画布
                        </button>
                        <button
                          type="button"
                          data-testid="export-preview-svg-tab-source"
                          className={`tg-icon-btn${svgViewTab === 'source' ? ' is-active' : ''}`}
                          style={{ padding: '4px 9px', fontSize: 12 }}
                          onClick={() => setSvgViewTab('source')}
                        >
                          SVG 源码
                        </button>
                        {svgViewTab === 'render' && svgTheme === 'adaptive' ? (
                          <button
                            type="button"
                            data-testid="export-preview-svg-toggle-backdrop"
                            className="tg-icon-btn"
                            style={{ padding: '4px 9px', fontSize: 12 }}
                            onClick={() =>
                              setSvgBackdrop((prev) => (prev === 'dark' ? 'light' : 'dark'))
                            }
                          >
                            {svgBackdrop === 'dark' ? '☾ 深色底检验' : '☀ 浅色底检验'}
                          </button>
                        ) : null}
                      </>
                    ) : null}
                    <button
                      type="button"
                      data-testid="export-preview-copy-btn"
                      className="tg-icon-btn is-active"
                      style={{ padding: '5px 11px', fontSize: 12, fontWeight: 600 }}
                      onClick={() => void handleCopyPreview()}
                    >
                      {copied ? '✓ 已复制源码' : hideEmojiIcons ? '一键复制' : '📋 一键复制'}
                    </button>
                    <button
                      type="button"
                      data-testid="export-preview-download-btn"
                      className="tg-icon-btn"
                      style={{ padding: '5px 11px', fontSize: 12 }}
                      onClick={() => {
                        triggerBlobDownload(
                          new Blob([preview.content], { type: preview.mimeType }),
                          preview.filename,
                        );
                      }}
                    >
                      ⬇ 下载文件
                    </button>
                    <button
                      type="button"
                      data-testid="export-preview-close-btn"
                      className="tg-icon-btn"
                      style={{ padding: '5px 9px', fontSize: 12 }}
                      onClick={() => setPreview(null)}
                    >
                      Esc 关闭
                    </button>
                  </div>
                </header>

                <div
                  style={{
                    flex: '1 1 auto',
                    minHeight: 0,
                    overflow: 'auto',
                    padding: 16,
                    background:
                      preview.format === 'svg' && svgViewTab === 'render'
                        ? svgBackdrop === 'dark'
                          ? '#0b1120'
                          : '#f1f5f9'
                        : 'transparent',
                  }}
                >
                  {preview.format === 'svg' && svgViewTab === 'render' ? (
                    <div
                      data-testid="export-preview-svg-canvas"
                      style={{
                        display: 'flex',
                        justifyContent: 'center',
                        alignItems: 'flex-start',
                        width: 'max-content',
                        minWidth: '100%',
                        minHeight: '100%',
                      }}
                      dangerouslySetInnerHTML={{ __html: renderedSvgPreviewHtml }}
                    />
                  ) : (
                    <pre
                      data-testid="export-preview-source-code"
                      style={{
                        margin: 0,
                        padding: 14,
                        borderRadius: 10,
                        border: '1px solid var(--glass-border, rgba(148,163,184,0.22))',
                        background: 'rgba(15, 23, 42, 0.08)',
                        fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
                        fontSize: 12.5,
                        lineHeight: 1.55,
                        whiteSpace: 'pre-wrap',
                        wordBreak: 'break-word',
                      }}
                    >
                      {preview.content}
                    </pre>
                  )}
                </div>
              </div>
            </div>,
            document.body,
          )
        : null}
    </div>
  );
}
