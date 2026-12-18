import { useEffect, useRef, useState, type ReactNode } from 'react';
import { Link, NavLink, useLocation, useNavigate } from 'react-router-dom';
import { motion } from 'motion/react';
import { apiURL, isApiAvailable } from '../api/base';
import { listDiaries } from '../api/client';
import type { DiarySummary } from '../types/diary';
import type { DesktopUpdateState, WorkspaceCommand } from './workspace';
import { AuroraBackdrop } from '../features/writing/AuroraBackdrop';
import { BrandMark, PILL_SPRING } from '../ui/motion';
import './desktop-workspace.css';

function Icon({ kind }: { kind: 'sidebar' | 'focus' | 'editor' | 'write' | 'answer' | 'inbox' | 'more' | 'file' | 'search' | 'settings' | 'update' }) {
  const paths = {
    sidebar: 'M3 4h18v16H3z M9 4v16',
    focus: 'M8 3H3v5 M16 3h5v5 M3 16v5h5 M21 16v5h-5',
    editor: 'M4 5h16a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1z M7 9h6 M7 13h10 M7 16h7',
    write: 'M6 6a2.5 2.5 0 1 0 0 .01 M18 6a2.5 2.5 0 1 0 0 .01 M12 18a2.5 2.5 0 1 0 0 .01 M8.2 7.4l7.6 0 M7.2 8.2l3.6 7.6 M16.8 8.2l-3.6 7.6',
    answer: 'M9 12l2 2 4-4 M5 5h14a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2z',
    inbox: 'M4 4h16l2 11v5H2v-5z M2 15h6l2 3h4l2-3h6 M12 6v7 M9 10l3 3 3-3',
    more: 'M4 7c0 1.66 3.58 3 8 3s8-1.34 8-3-3.58-3-8-3-8 1.34-8 3z M4 7v10c0 1.66 3.58 3 8 3s8-1.34 8-3V7 M4 12c0 1.66 3.58 3 8 3s8-1.34 8-3',
    file: 'M14 3H5v18h14V8z M14 3v5h5',
    search: 'M21 21l-5-5 M18 10a8 8 0 1 1-16 0a8 8 0 0 1 16 0',
    settings: 'M4 6h9 M17 6h3 M13 6a2 2 0 1 0 4 0a2 2 0 1 0 -4 0 M4 12h3 M11 12h9 M7 12a2 2 0 1 0 4 0a2 2 0 1 0 -4 0 M4 18h11 M19 18h1 M15 18a2 2 0 1 0 4 0a2 2 0 1 0 -4 0',
    update: 'M12 17V5 M7 10l5-5 5 5 M5 20h14',
  };
  return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={paths[kind]} /></svg>;
}

function formatBundleSize(bytes?: number): string {
  if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes <= 0) return '';
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

const SIDEBAR_NAV = [
  { to: '/write', icon: 'write', label: '思考图谱' },
  { to: '/answer', icon: 'answer', label: '核对' },
  { to: '/inbox', icon: 'inbox', label: '资料库' },
  { to: '/more', icon: 'more', label: '数据' },
] as const;

export function DesktopWorkspace({ children, themeButton, focused, onFocusChange, editorExpanded = true, onToggleEditor, diaryRevision, authenticated = true }: {
  children: ReactNode; themeButton: ReactNode; focused: boolean; onFocusChange: (value: boolean) => void;
  editorExpanded?: boolean; onToggleEditor?: () => void; diaryRevision: number; authenticated?: boolean;
}) {
  const location = useLocation();
  const navigate = useNavigate();
  const writing = location.pathname === '/write' || location.pathname === '/';
  const [sidebarOpen, setSidebarOpen] = useState(() => {
    try { return innerWidth > 760 && localStorage.getItem('pensieve-sidebar-open') !== 'false'; }
    catch { return innerWidth > 760; }
  });
  const [diaries, setDiaries] = useState<DiarySummary[]>([]);
  const [pendingReviewCount, setPendingReviewCount] = useState(0);
  const [listState, setListState] = useState<'loading' | 'ready' | 'error'>('loading');
  const [retry, setRetry] = useState(0);
  const [active, setActive] = useState(() => !document.hidden && document.hasFocus());
  const [query, setQuery] = useState('');
  const [selected, setSelected] = useState(0);
  const [updateState, setUpdateState] = useState<DesktopUpdateState | null>(null);
  const sidebar = useRef<HTMLElement>(null);
  const main = useRef<HTMLElement>(null);
  const searchDialog = useRef<HTMLDialogElement>(null);
  const searchInput = useRef<HTMLInputElement>(null);
  const searchOrigin = useRef<HTMLElement | null>(null);
  const sidebarVisible = authenticated && sidebarOpen && !focused;
  const platform = navigator.platform.includes('Mac') ? 'mac' : navigator.platform.includes('Win') ? 'windows' : 'other';
  const date = new URLSearchParams(location.search).get('date') ?? new Date().toLocaleDateString('sv-SE');
  const pageTitle = writing ? date : location.pathname === '/answer' ? '核对' : location.pathname === '/inbox' ? '资料库' : location.pathname === '/more' ? '数据' : '工作区';
  const shortcut = platform === 'mac' ? '⌘' : 'Ctrl+';
  const openModelSettings = window.pensieveWorkspace?.openModelSettings;
  const hasUpdateBridge = Boolean(window.pensieveWorkspace?.checkForUpdates && window.pensieveWorkspace?.applyUpdate);
  const matches = diaries.filter(diary => `${diary.diary_date} ${diary.content_preview}`.toLocaleLowerCase().includes(query.trim().toLocaleLowerCase()));
  const activeIndex = Math.min(selected, Math.max(0, matches.length - 1));

  useEffect(() => {
    const bridge = window.pensieveWorkspace;
    if (!bridge?.getUpdateState) return;
    let cancelled = false;
    void bridge.getUpdateState().then(initial => {
      if (!cancelled && initial) setUpdateState(initial);
    }).catch(() => {});
    const unsubscribe = bridge.onUpdateState?.(next => {
      if (!cancelled) setUpdateState(next);
    });
    return () => {
      cancelled = true;
      unsubscribe?.();
    };
  }, []);

  function handleUpdateClick() {
    const bridge = window.pensieveWorkspace;
    if (!bridge) return;
    const phase = updateState?.phase;
    if (phase === 'checking' || phase === 'downloading' || phase === 'applying') return;
    if ((phase === 'available' || (phase === 'error' && updateState?.latestVersion)) && bridge.applyUpdate) {
      void bridge.applyUpdate().then(res => {
        if (res.state) setUpdateState(res.state);
      }).catch(() => {});
      return;
    }
    if (bridge.checkForUpdates) {
      void bridge.checkForUpdates().then(next => {
        if (next) setUpdateState(next);
      }).catch(() => {});
    }
  }

  const updateBusy = updateState?.phase === 'checking' || updateState?.phase === 'downloading' || updateState?.phase === 'applying';
  const showToolbarUpdatePill = Boolean(
    hasUpdateBridge && updateState &&
    (updateState.phase === 'available' || updateState.phase === 'downloading' || updateState.phase === 'applying' || updateState.phase === 'error'),
  );
  const bundleSizeLabel = formatBundleSize(updateState?.totalBytes);
  const updateTooltip = (() => {
    if (!updateState) return '检查 Pensieve 新版本';
    if (updateState.phase === 'available') {
      const actionDesc = updateState.updateMode === 'hot'
        ? `点击直接应用内热更新至 v${updateState.latestVersion}${bundleSizeLabel ? `（${bundleSizeLabel}）` : ''}，无需重装应用`
        : `点击下载 v${updateState.latestVersion} 安装包覆盖升级`;
      return updateState.notes ? `${actionDesc}\n\n${updateState.notes}` : actionDesc;
    }
    if (updateState.message) return updateState.message;
    if (updateState.hotUpdated) {
      return `当前生效版本 v${updateState.currentVersion}（已热更新，桌面宿主 v${updateState.shellVersion}）· 点击检查更新`;
    }
    return `当前版本 v${updateState.currentVersion} · 点击检查更新`;
  })();

  function openSearch() {
    if (!authenticated) return;
    if (!searchDialog.current?.open) {
      searchOrigin.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      setQuery('');
      setSelected(0);
      setRetry(value => value + 1);
      searchDialog.current?.showModal();
    }
    searchInput.current?.focus();
  }
  function openDiary(diary: DiarySummary) {
    searchDialog.current?.close();
    closeCompactSidebar();
    navigate(`/write?date=${encodeURIComponent(diary.diary_date)}`);
  }

  useEffect(() => {
    const command = (value: WorkspaceCommand) => {
      if (!authenticated) return;
      if (value === 'search') openSearch();
      else if (value === 'focus') {
        if (writing && !searchDialog.current?.open) onFocusChange(!focused);
      } else {
        const routes = { 'navigate:write': '/write', 'navigate:answer': '/answer', 'navigate:more': '/more', 'navigate:inbox': '/inbox' };
        searchDialog.current?.close();
        closeCompactSidebar();
        navigate(routes[value]);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing || event.repeat || event.altKey || !(event.metaKey || event.ctrlKey) || !authenticated) return;
      const key = event.key.toLowerCase();
      if (key === 'k' && !event.shiftKey) { event.preventDefault(); command('search'); }
      if (key === 'f' && event.shiftKey && writing) { event.preventDefault(); command('focus'); }
    };
    const unsubscribe = window.pensieveWorkspace?.onCommand(command);
    window.addEventListener('keydown', onKeyDown);
    return () => { unsubscribe?.(); window.removeEventListener('keydown', onKeyDown); };
  }, [authenticated, focused, writing, onFocusChange, navigate]);

  useEffect(() => {
    if (searchDialog.current?.open) document.getElementById(`desktop-search-result-${activeIndex}`)?.scrollIntoView({ block: 'nearest' });
  }, [activeIndex, query]);

  useEffect(() => {
    const update = () => setActive(!document.hidden && document.hasFocus());
    update();
    document.addEventListener('visibilitychange', update);
    window.addEventListener('focus', update);
    window.addEventListener('blur', update);
    return () => {
      document.removeEventListener('visibilitychange', update);
      window.removeEventListener('focus', update);
      window.removeEventListener('blur', update);
    };
  }, []);

  useEffect(() => {
    const media = matchMedia('(max-width: 760px)');
    const collapse = () => {
      if (!media.matches) return;
      if (sidebar.current?.contains(document.activeElement)) main.current?.focus();
      setSidebarOpen(false);
    };
    media.addEventListener('change', collapse);
    return () => media.removeEventListener('change', collapse);
  }, []);

  useEffect(() => {
    if (!authenticated) return;
    let cancelled = false;
    setListState('loading');
    void listDiaries().then(items => {
      if (cancelled) return;
      setDiaries(items.sort((a, b) => b.diary_date.localeCompare(a.diary_date)));
      setListState('ready');
    }).catch(() => { if (!cancelled) setListState('error'); });
    return () => { cancelled = true; };
  }, [authenticated, location.pathname, location.search, diaryRevision, retry]);

  // 静默拉取待核对数量用于侧栏柔色徽章，不阻塞任何主渲染
  useEffect(() => {
    if (!authenticated || !isApiAvailable()) return;
    const controller = new AbortController();
    void Promise.all([
      fetch(apiURL('/api/questions/next'), { credentials: 'same-origin', signal: controller.signal })
        .then(r => (r.ok ? (r.json() as Promise<{ remaining?: number }>) : null))
        .catch(() => null),
      fetch(apiURL('/api/candidates/pending'), { credentials: 'same-origin', signal: controller.signal })
        .then(r => (r.ok ? (r.json() as Promise<{ candidates?: unknown[] }>) : null))
        .catch(() => null),
    ]).then(([qData, cData]) => {
      if (controller.signal.aborted) return;
      const qCount = typeof qData?.remaining === 'number' ? qData.remaining : 0;
      const cCount = Array.isArray(cData?.candidates) ? cData.candidates.length : 0;
      setPendingReviewCount(qCount + cCount);
    });
    return () => controller.abort();
  }, [authenticated, location.pathname, diaryRevision]);

  function toggleSidebar() {
    const open = !sidebarVisible;
    if (focused) onFocusChange(false);
    setSidebarOpen(open);
    try { localStorage.setItem('pensieve-sidebar-open', String(open)); } catch { /* Layout remains usable without storage. */ }
  }
  function closeCompactSidebar() {
    if (innerWidth > 760) return;
    if (sidebar.current?.contains(document.activeElement)) main.current?.focus();
    setSidebarOpen(false);
  }

  return <div className={`app-layout desktop-workspace${writing ? ' app-layout--writing' : ''}`}
    data-platform={platform} data-focused={focused} data-editor-open={writing && editorExpanded} data-sidebar-open={sidebarVisible} data-active={active}>
    <AuroraBackdrop />
    <header className="desktop-titlebar">
      {authenticated && <button type="button" aria-label={sidebarVisible ? '收起侧栏' : '展开侧栏'} title={sidebarVisible ? '收起侧栏' : '展开侧栏'}
        aria-controls="desktop-sidebar" aria-expanded={sidebarVisible} onClick={toggleSidebar}><Icon kind="sidebar" /></button>}
      <div className="desktop-breadcrumb"><strong>Pensieve</strong><span aria-hidden="true">/</span><span>{authenticated ? pageTitle : '本机工作区'}</span></div>
      <div className="desktop-toolbar-actions">
        {showToolbarUpdatePill && updateState ? (
          <button
            type="button"
            className="desktop-update-pill"
            data-phase={updateState.phase}
            disabled={updateState.phase === 'downloading' || updateState.phase === 'applying'}
            title={updateTooltip}
            onClick={handleUpdateClick}
          >
            <Icon kind="update" />
            <span>
              {updateState.phase === 'available'
                ? (updateState.updateMode === 'hot'
                  ? `热更新 v${updateState.latestVersion}`
                  : `新版 v${updateState.latestVersion} · 下载`)
                : updateState.phase === 'downloading'
                  ? `正在热更新 ${updateState.progressPercent ?? 0}%…`
                  : updateState.phase === 'applying'
                    ? '正在切换服务…'
                    : '更新失败 · 重试'}
            </span>
          </button>
        ) : null}
        {authenticated && <button type="button" aria-label="搜索日记" title={`搜索日记（${shortcut}K）`} aria-keyshortcuts={platform === 'mac' ? 'Meta+K' : 'Control+K'} onClick={openSearch}><Icon kind="search" /></button>}
        {authenticated && writing && onToggleEditor && <button type="button" aria-label={editorExpanded ? '收起悬浮输入框' : '展开悬浮输入框'} title={`${editorExpanded ? '收起悬浮输入框' : '展开悬浮输入框'}（${shortcut}\\）`}
          aria-keyshortcuts={platform === 'mac' ? 'Meta+\\' : 'Control+\\'}
          aria-pressed={editorExpanded} onClick={onToggleEditor}><Icon kind="editor" /></button>}
        {authenticated && writing && <button type="button" aria-label={focused ? '退出专注模式' : '进入专注模式'} title={`${focused ? '退出专注模式' : '进入专注模式'}（${shortcut}Shift+F）`}
          aria-keyshortcuts={platform === 'mac' ? 'Meta+Shift+F' : 'Control+Shift+F'}
          aria-pressed={focused} onClick={() => onFocusChange(!focused)}><Icon kind="focus" /></button>}
        {openModelSettings && <button type="button" aria-label="模型设置" title={`模型设置与 API Key（${shortcut},）`}
          aria-keyshortcuts={platform === 'mac' ? 'Meta+,' : 'Control+,'}
          onClick={() => openModelSettings()}><Icon kind="settings" /></button>}
        {themeButton}
      </div>
    </header>
    <div className="desktop-body">
      <aside ref={sidebar} className="desktop-sidebar" id="desktop-sidebar" aria-label="工作区侧栏" hidden={!sidebarVisible}>
        <div className="desktop-workspace-name">
          <BrandMark size={20} />
          <strong>Pensieve</strong>
          <span>本机</span>
        </div>
        <nav className="desktop-nav" aria-label="主导航" onClick={closeCompactSidebar}>
          {SIDEBAR_NAV.map(item => {
            const isActive = item.to === '/write' ? writing : location.pathname === item.to;
            const badge = item.to === '/answer' && pendingReviewCount > 0 ? pendingReviewCount : 0;
            return (
              <NavLink key={item.to} to={item.to} className={isActive ? 'active' : undefined}>
                {isActive ? (
                  <motion.span
                    layoutId="desktop-nav-pill"
                    className="desktop-nav-pill"
                    transition={PILL_SPRING}
                    aria-hidden="true"
                  />
                ) : null}
                <span className="desktop-nav-inner">
                  <Icon kind={item.icon} />
                  <span>{item.label}</span>
                  {badge > 0 ? <span className="desktop-nav-badge">{badge > 99 ? '99+' : badge}</span> : null}
                </span>
              </NavLink>
            );
          })}
        </nav>
        <section className="desktop-recents" aria-label="最近日记">
          <h2 className="desktop-section-label">
            <span>最近日记</span>
            {listState === 'ready' && diaries.length > 0 ? <small>{diaries.length}</small> : null}
          </h2>
          {listState === 'loading' && <p role="status">正在读取日记…</p>}
          {listState === 'error' && <p role="alert">日记列表读取失败 <button onClick={() => setRetry(value => value + 1)}>重试</button></p>}
          {listState === 'ready' && !diaries.length && <p>写下第一篇日记后，会显示在这里。</p>}
          <ul>{diaries.slice(0, 20).map(diary => {
            const currentDiary = writing && date === diary.diary_date;
            return (
              <li key={diary.id}>
                <Link
                  to={`/write?date=${encodeURIComponent(diary.diary_date)}`}
                  className={`desktop-diary-link${currentDiary ? ' active' : ''}`}
                  aria-current={currentDiary ? 'page' : undefined}
                  title={diary.content_preview || diary.diary_date}
                  onClick={closeCompactSidebar}
                >
                  <Icon kind="file" />
                  <span>{diary.diary_date}</span>
                </Link>
              </li>
            );
          })}</ul>
        </section>
        <div className="desktop-sidebar-footer">
          {openModelSettings ? (
            <button
              type="button"
              className="desktop-sidebar-action"
              onClick={() => openModelSettings()}
              title={`打开模型设置窗口，配置本地 SGLang 或云端 API Key（${shortcut},）`}
            >
              <Icon kind="settings" />
              <span>模型与 API Key</span>
              <kbd>{shortcut},</kbd>
            </button>
          ) : null}
          {hasUpdateBridge ? (
            <button
              type="button"
              className={`desktop-sidebar-action${
                updateState?.phase === 'available'
                  ? ' desktop-sidebar-action--accent'
                  : updateState?.phase === 'error'
                    ? ' desktop-sidebar-action--error'
                    : ''
              }`}
              disabled={updateBusy}
              onClick={handleUpdateClick}
              title={updateTooltip}
            >
              <Icon kind="update" />
              <span>
                {updateState?.phase === 'available'
                  ? (updateState.updateMode === 'hot'
                    ? `立即热更新 v${updateState.latestVersion}`
                    : `下载新版 v${updateState.latestVersion}`)
                  : updateState?.phase === 'checking'
                    ? '正在检查更新…'
                    : updateState?.phase === 'downloading'
                      ? `正在下载 ${updateState.progressPercent ?? 0}%…`
                      : updateState?.phase === 'applying'
                        ? '正在重启本地服务…'
                        : updateState?.phase === 'up-to-date'
                          ? '已是最新版本'
                          : updateState?.phase === 'applied'
                            ? '已完成热更新'
                            : updateState?.phase === 'offline'
                              ? '离线模式'
                              : updateState?.phase === 'error'
                                ? '更新失败 · 点击重试'
                                : '检查更新'}
              </span>
              <kbd>
                {updateState?.phase === 'available' && bundleSizeLabel
                  ? bundleSizeLabel
                  : updateState?.currentVersion
                    ? `v${updateState.currentVersion}`
                    : '更新'}
              </kbd>
            </button>
          ) : null}
          <span className="desktop-status-pill"><i aria-hidden="true" />本机离线可写</span>
          <p>切换连接：文件 → 选择本机或服务器</p>
        </div>
      </aside>
      <main ref={main} tabIndex={-1} className="shell-main desktop-main">{children}</main>
    </div>
    <dialog ref={searchDialog} className="desktop-search" aria-labelledby="desktop-search-title"
      onClose={() => { if (searchOrigin.current?.isConnected) searchOrigin.current.focus(); }}
      onMouseDown={event => { if (event.target === event.currentTarget) searchDialog.current?.close(); }}
      onKeyDown={event => {
        if (event.nativeEvent.isComposing) return;
        if (event.key === 'Escape') { event.preventDefault(); searchDialog.current?.close(); }
        if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
          event.preventDefault();
          if (matches.length) setSelected((activeIndex + (event.key === 'ArrowDown' ? 1 : -1) + matches.length) % matches.length);
        }
        if (event.key === 'Enter' && (event.target === searchInput.current || event.target instanceof HTMLElement && event.target.getAttribute('role') === 'option')) {
          event.preventDefault();
          const diary = matches[activeIndex];
          if (diary && listState === 'ready') openDiary(diary);
        }
        if (event.key === 'Tab') {
          const controls = searchDialog.current?.querySelectorAll<HTMLElement>('input, button:not([tabindex="-1"])');
          const first = controls?.[0];
          const last = controls?.[controls.length - 1];
          if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
          else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
        }
      }}>
      <header className="desktop-search-head">
        <h2 id="desktop-search-title">快速打开日记</h2>
        <button type="button" className="desktop-search-esc" aria-label="关闭日记搜索" onClick={() => searchDialog.current?.close()}>Esc</button>
      </header>
      <div className="desktop-search-input-wrap">
        <label htmlFor="desktop-search-input" className="sr-only">按日期或摘要搜索</label>
        <input ref={searchInput} id="desktop-search-input" type="search" role="combobox" autoComplete="off"
          aria-expanded="true" aria-autocomplete="list" aria-controls="desktop-search-results"
          aria-activedescendant={listState === 'ready' && matches.length ? `desktop-search-result-${activeIndex}` : undefined}
          placeholder="输入日期或关键词…" value={query} onChange={event => { setQuery(event.target.value); setSelected(0); }} />
      </div>
      {listState === 'loading' && <p className="desktop-search-count" role="status">正在读取日记…</p>}
      {listState === 'error' && <p className="desktop-search-count" role="alert">日记列表读取失败 <button onClick={() => setRetry(value => value + 1)}>重试</button></p>}
      {listState === 'ready' && <p className="desktop-search-count" role="status">{matches.length ? `${matches.length} 篇日记 · ↑ ↓ 选择，Enter 打开` : '没有找到匹配的日记'}</p>}
      <ul id="desktop-search-results" role="listbox" aria-label="日记搜索结果">
        {listState === 'ready' && matches.map((diary, index) => <li key={diary.id}>
          <button type="button" role="option" id={`desktop-search-result-${index}`} aria-selected={index === activeIndex} tabIndex={-1}
            onMouseEnter={() => setSelected(index)} onClick={() => openDiary(diary)}>
            <strong>{diary.diary_date}</strong><span>{diary.content_preview || '暂无摘要'}</span>
          </button>
        </li>)}
      </ul>
    </dialog>
  </div>;
}
