import { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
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
}

async function copyTextSafe(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // 回退至隐藏 textarea 复制
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    ta.remove();
    return ok;
  } catch {
    return false;
  }
}

export function BoardIoMenu({
  hasNodes,
  busy = false,
  onImportFile,
  onExportFormat,
  onPreviewFormat,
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
  const containerRef = useRef<HTMLDivElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!open) return;
    const handlePointerDown = (event: MouseEvent) => {
      if (containerRef.current && !containerRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false);
    };
    document.addEventListener('mousedown', handlePointerDown);
    document.addEventListener('keydown', handleKeyDown);
    return () => {
      document.removeEventListener('mousedown', handlePointerDown);
      document.removeEventListener('keydown', handleKeyDown);
    };
  }, [open]);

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
        type="button"
        data-testid="board-io-trigger-btn"
        className={`tg-icon-btn${open ? ' is-active' : ''}`}
        disabled={busy || previewLoading}
        aria-haspopup="menu"
        aria-expanded={open}
        title="导入或导出思考画板（研究汇编报告 / Markdown / XMind / Obsidian Canvas / OPML / Mermaid / 自适应 SVG / PNG）"
        onClick={() => setOpen((prev) => !prev)}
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

      {open ? (
        <div
          role="menu"
          data-testid="board-io-popover"
          className="tg-io-popover"
          style={{
            position: 'absolute',
            right: 0,
            top: 'calc(100% + 6px)',
            width: 306,
            zIndex: 60,
            borderRadius: 12,
            padding: 8,
            background: 'var(--color-background-primary, var(--panel, #ffffff))',
            color: 'var(--color-text-primary, var(--ink, #0f172a))',
            border: '1px solid var(--color-border-primary, var(--line, rgba(15,23,42,0.12)))',
            boxShadow: '0 14px 36px rgba(15,23,42,0.2)',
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
                style={{ width: '100%', justifyContent: 'flex-start', padding: '7px 10px' }}
                disabled={busy}
                onClick={() => fileInputRef.current?.click()}
              >
                导入文件（.md / .xmind / .canvas / .opml / .json）
              </button>
              <div
                style={{
                  height: 1,
                  margin: '4px 2px',
                  background: 'var(--color-border-primary, rgba(15,23,42,0.08))',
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
                  padding: '2px 8px 2px',
                  fontSize: 11,
                  opacity: 0.78,
                }}
              >
                <span>导出格式</span>
                <label style={{ display: 'inline-flex', alignItems: 'center', gap: 4, cursor: 'pointer' }}>
                  <input
                    type="checkbox"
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
                <span style={{ opacity: 0.72 }}>SVG 配色</span>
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
                      style={{ padding: '2px 7px', fontSize: 10.5, minHeight: 22 }}
                      onClick={() => setSvgTheme(modeKey)}
                    >
                      {modeLabel}
                    </button>
                  ))}
                </div>
              </div>

              {BOARD_EXPORT_OPTIONS.map((opt) => {
                const disabled = busy || previewLoading || (!hasNodes && opt.format !== 'json');
                const canPreview = Boolean(opt.previewable && onPreviewFormat && hasNodes);
                return (
                  <div
                    key={opt.format}
                    style={{ display: 'flex', alignItems: 'center', gap: 4, width: '100%' }}
                  >
                    <button
                      type="button"
                      role="menuitem"
                      data-testid={`io-export-${opt.format}`}
                      disabled={disabled}
                      className="tg-icon-btn"
                      style={{
                        flex: '1 1 auto',
                        minWidth: 0,
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        padding: '6px 9px',
                        fontSize: 12,
                      }}
                      onClick={() => void handleExport(opt.format)}
                    >
                      <span style={{ fontWeight: opt.format === 'dossier' ? 600 : 500 }}>
                        {opt.label}
                      </span>
                      <span style={{ fontSize: 10.5, opacity: 0.62 }}>{opt.desc}</span>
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
          ) : null}

          {localError ? (
            <div style={{ fontSize: 11.5, color: '#dc2626', padding: '4px 8px' }}>{localError}</div>
          ) : null}
        </div>
      ) : null}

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
                role="dialog"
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
                }}
                onKeyDown={(e) => {
                  if (e.key === 'Escape') {
                    e.preventDefault();
                    setPreview(null);
                  }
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
                      {copied ? '✓ 已复制源码' : '📋 一键复制'}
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
