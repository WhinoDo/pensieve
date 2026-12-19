import { Link } from 'react-router-dom';
import { motion } from 'motion/react';
import { EASE_OUT_EXPO } from '../ui/motion';

export type SidebarRecordKind = 'board' | 'diary';

type RowIconKind = 'mindmap' | 'file' | 'archive' | 'unarchive' | 'trash' | 'close';

function RowIcon({ kind }: { kind: RowIconKind }) {
  const paths: Record<RowIconKind, string> = {
    mindmap:
      'M5.5 12a2 2 0 1 0 0 .01 M18.5 6.5a2 2 0 1 0 0 .01 M18.5 17.5a2 2 0 1 0 0 .01 M7.4 11.2l9.2-4 M7.4 12.8l9.2 4',
    file: 'M14 3H5v18h14V8z M14 3v5h5',
    archive: 'M3 4h18v4H3z M5 8v11a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V8 M10 12h4',
    unarchive: 'M3 4h18v4H3z M5 8v11a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V8 M12 16v-5 M9.5 13.5L12 11l2.5 2.5',
    trash: 'M4 7h16 M9 7V4h6v3 M7 7l1 13h8l1-13',
    close: 'M7 7l10 10 M17 7L7 17',
  };
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.55"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d={paths[kind]} />
    </svg>
  );
}

export interface SidebarRecordRowProps {
  kind: SidebarRecordKind;
  to: string;
  title: string;
  tooltip: string;
  active: boolean;
  archived?: boolean;
  /** 静止态在尾部槽位展示的数值或弱状态徽章（如节点数 5 或“已撤回”）。 */
  badgeText?: string | null;
  badgeAriaLabel?: string;
  badgeTone?: 'neutral' | 'muted';
  /** 独立画布行内二次确认态；日记走模态弹窗分级确认。 */
  confirmingDelete?: boolean;
  busy?: boolean;
  archiveAriaLabel: string;
  archiveTitle: string;
  deleteAriaLabel: string;
  deleteTitle: string;
  confirmDeleteAriaLabel?: string;
  onNavigate?: () => void;
  onToggleArchive: () => void;
  onRequestDelete: () => void;
  onConfirmDelete?: () => void;
  onCancelConfirmDelete?: () => void;
}

/**
 * 侧栏一体化记录行组件（借鉴 shadcn SidebarMenuItem + MenuBadge/MenuAction 与 TUFFUI 折叠退场）：
 * - 外层 `.desktop-record-shell` 统一接管整行圆角、悬停底色、激活紫底与二次确认警示框，消除链接与操作按钮间的背景断裂；
 * - 右侧 `.desktop-record-trailing` 采用 1×1 Grid 同槽位叠放，静止态显示数字/状态徽章，悬停或键盘聚焦态原位切换为「归档 + 删除」操作组，不遮挡标题或数字。
 */
export function SidebarRecordRow({
  kind,
  to,
  title,
  tooltip,
  active,
  archived = false,
  badgeText = null,
  badgeAriaLabel,
  badgeTone = 'neutral',
  confirmingDelete = false,
  busy = false,
  archiveAriaLabel,
  archiveTitle,
  deleteAriaLabel,
  deleteTitle,
  confirmDeleteAriaLabel,
  onNavigate,
  onToggleArchive,
  onRequestDelete,
  onConfirmDelete,
  onCancelConfirmDelete,
}: SidebarRecordRowProps) {
  return (
    <motion.li
      initial={{ opacity: 0, height: 0 }}
      animate={{ opacity: 1, height: 'auto' }}
      exit={{ opacity: 0, height: 0 }}
      transition={{ duration: 0.16, ease: EASE_OUT_EXPO }}
      className="desktop-record-item"
      data-kind={kind}
      data-active={active || undefined}
      data-archived={archived || undefined}
      data-confirming={confirmingDelete || undefined}
      onKeyDown={(event) => {
        if (confirmingDelete && event.key === 'Escape') {
          event.preventDefault();
          event.stopPropagation();
          onCancelConfirmDelete?.();
        }
      }}
    >
      <div className="desktop-record-shell">
        <Link
          to={to}
          className={`desktop-diary-link desktop-record-link${active ? ' active' : ''}`}
          aria-current={active ? 'page' : undefined}
          title={tooltip}
          onClick={onNavigate}
        >
          <RowIcon kind={kind === 'board' ? 'mindmap' : 'file'} />
          <span className="desktop-record-title">{title}</span>
        </Link>

        <div className="desktop-record-trailing">
          {confirmingDelete ? (
            <div className="desktop-record-confirm-group" role="group" aria-label="确认删除操作">
              <button
                type="button"
                className="desktop-record-confirm-btn"
                disabled={busy}
                aria-label={confirmDeleteAriaLabel ?? deleteAriaLabel}
                data-tip="再次点击确认删除"
                onClick={(event) => {
                  event.preventDefault();
                  event.stopPropagation();
                  onConfirmDelete?.();
                }}
              >
                确认
              </button>
              <button
                type="button"
                className="desktop-record-cancel-btn"
                disabled={busy}
                aria-label="取消删除"
                data-tip="取消删除（Esc）"
                onClick={(event) => {
                  event.preventDefault();
                  event.stopPropagation();
                  onCancelConfirmDelete?.();
                }}
              >
                <RowIcon kind="close" />
              </button>
            </div>
          ) : (
            <>
              {badgeText ? (
                <span
                  className={`desktop-record-badge${badgeTone === 'muted' ? ' desktop-record-badge--muted' : ''}`}
                  aria-label={badgeAriaLabel}
                >
                  {badgeText}
                </span>
              ) : null}
              <div className="desktop-record-actions">
                <button
                  type="button"
                  className="desktop-record-action-btn"
                  disabled={busy}
                  aria-label={archiveAriaLabel}
                  data-tip={archiveTitle}
                  onClick={(event) => {
                    event.preventDefault();
                    event.stopPropagation();
                    onToggleArchive();
                  }}
                >
                  <RowIcon kind={archived ? 'unarchive' : 'archive'} />
                  <span className="desktop-record-action-label" aria-hidden="true">
                    {archived ? '恢复' : '归档'}
                  </span>
                </button>
                <button
                  type="button"
                  className="desktop-record-action-btn desktop-record-action-btn--danger"
                  disabled={busy}
                  aria-label={deleteAriaLabel}
                  data-tip={deleteTitle}
                  onClick={(event) => {
                    event.preventDefault();
                    event.stopPropagation();
                    onRequestDelete();
                  }}
                >
                  <RowIcon kind="trash" />
                  <span className="desktop-record-action-label" aria-hidden="true">
                    删除
                  </span>
                </button>
              </div>
            </>
          )}
        </div>
      </div>
    </motion.li>
  );
}
