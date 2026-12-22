import { useEffect, useRef, useState } from 'react';
import {
  BOARD_EXPORT_OPTIONS,
  BOARD_IMPORT_ACCEPT,
  readBoardImportFile,
  type BoardExportFormat,
  type ReadImportFileResult,
} from './boardIo';

export interface BoardIoMenuProps {
  hasNodes: boolean;
  busy?: boolean;
  onImportFile?: (file: ReadImportFileResult) => Promise<void> | void;
  onExportFormat?: (format: BoardExportFormat, includeCandidates: boolean) => Promise<void> | void;
}

export function BoardIoMenu({
  hasNodes,
  busy = false,
  onImportFile,
  onExportFormat,
}: BoardIoMenuProps) {
  const [open, setOpen] = useState(false);
  const [includeCandidates, setIncludeCandidates] = useState(false);
  const [localError, setLocalError] = useState<string | null>(null);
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
      await onExportFormat(format, includeCandidates);
      setOpen(false);
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : '导出失败');
    }
  };

  return (
    <div ref={containerRef} className="tg-io-menu-wrap" style={{ position: 'relative' }}>
      <button
        type="button"
        className={`tg-icon-btn${open ? ' is-active' : ''}`}
        disabled={busy}
        aria-haspopup="menu"
        aria-expanded={open}
        title="导入或导出思考画板（Markdown / XMind / Obsidian Canvas / OPML / Mermaid / SVG / PNG）"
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
          className="tg-io-popover"
          style={{
            position: 'absolute',
            right: 0,
            top: 'calc(100% + 6px)',
            width: 248,
            zIndex: 60,
            borderRadius: 12,
            padding: 8,
            background: 'var(--color-background-primary, var(--panel, #ffffff))',
            color: 'var(--color-text-primary, var(--ink, #0f172a))',
            border: '1px solid var(--color-border-primary, var(--line, rgba(15,23,42,0.12)))',
            boxShadow: '0 12px 32px rgba(15,23,42,0.16)',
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
                  padding: '2px 8px 4px',
                  fontSize: 11,
                  opacity: 0.72,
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
              {BOARD_EXPORT_OPTIONS.map((opt) => (
                <button
                  key={opt.format}
                  type="button"
                  role="menuitem"
                  disabled={busy || (!hasNodes && opt.format !== 'json')}
                  className="tg-icon-btn"
                  style={{
                    width: '100%',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    padding: '6px 10px',
                    fontSize: 12,
                  }}
                  onClick={() => void handleExport(opt.format)}
                >
                  <span>{opt.label}</span>
                  <span style={{ fontSize: 10.5, opacity: 0.62 }}>{opt.desc}</span>
                </button>
              ))}
            </>
          ) : null}

          {localError ? (
            <div style={{ fontSize: 11.5, color: '#dc2626', padding: '4px 8px' }}>{localError}</div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
