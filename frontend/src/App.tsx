import { errorMessage } from './ui/errors';
import { lazy, Suspense, useCallback, useEffect, useState, useSyncExternalStore } from 'react';
import { Navigate, NavLink, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { motion, MotionConfig } from 'motion/react';
import { login, logout, me } from './api/client';
import { AuroraBackdrop } from './features/writing/AuroraBackdrop';
import {
  LAST_EDITED_THINKING_EVENT,
  LAST_EDITED_THINKING_ROUTE_KEY,
  readLastEditedThinkingRoute,
  recordLastEditedThinkingRoute,
} from './features/writing/storageKeys';
import { isLocalDesktop } from './api/base';
import { BrandMark, EASE_OUT_EXPO, PILL_SPRING, StageTransition } from './ui/motion';
import { isImeKeyEvent, isPrimaryModifierKey } from './ui/ime';
import { installDesktopIconSync, syncIconWithUiTheme } from './ui/iconPreference';
import {
  installSoundGestureUnlock,
  isSoundEnabled,
  subscribeSoundEnabled,
  toggleSoundEnabled,
} from './ui/sound';
const WritePage = lazy(() => import('./features/writing/WritePage').then(m => ({ default: m.WritePage })));
const WebRecordSwitcher = lazy(() => import('./features/writing/WebRecordSwitcher').then(m => ({ default: m.WebRecordSwitcher })));
const DesktopWorkspace = lazy(() => import('./desktop/DesktopWorkspace').then(m => ({ default: m.DesktopWorkspace })));
const AnswerPage = lazy(() => import('./features/answering/AnswerPage').then(m => ({ default: m.AnswerPage })));
const MorePage = lazy(() => import('./features/data/MorePage').then(m => ({ default: m.MorePage })));
const InboxPage = lazy(() => import('./features/imports/InboxPage').then(m => ({ default: m.InboxPage })));
const KnowledgeAtlasModal = lazy(() =>
  import('./features/thinking/KnowledgeAtlasModal').then(m => ({ default: m.KnowledgeAtlasModal })),
);

type Theme = 'light' | 'dark' | 'system';

/** 主题循环次序：light → dark → system → light。 */
const NEXT_THEME: Record<Theme, Theme> = { light: 'dark', dark: 'system', system: 'light' };

/** 主题图标与中文标签集中一处，避免图标/文案两套映射各自漂移。 */
const THEME_META: Record<Theme, { icon: string; label: string }> = {
  light: { icon: '☀', label: '浅色' },
  dark: { icon: '☾', label: '深色' },
  system: { icon: '◐', label: '跟随系统' },
};

const WEB_NAV_ITEMS = [
  { to: '/write', label: '思考图谱' },
  { to: '/inbox', label: '资料库' },
  { to: '/more', label: '数据' },
] as const;

/** 受限 / 隐私模式下 Storage 访问可能抛错：读取失败按缺失处理。 */
function readStorage(storage: Storage, key: string): string | null {
  try {
    return storage.getItem(key);
  } catch {
    return null;
  }
}

/** 受限 / 隐私模式下 Storage 访问可能抛错：写入失败仅损失记忆能力，不影响功能。 */
function writeStorage(storage: Storage, key: string, value: string): void {
  try {
    storage.setItem(key, value);
  } catch {
    // 无存储可用时忽略。
  }
}

function resolveTheme(theme: Theme): 'light' | 'dark' {
  if (theme === 'system') {
    return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }
  return theme;
}

function useTheme() {
  const [theme, setTheme] = useState<Theme>(() => {
    const stored = readStorage(localStorage, 'pensieve-theme');
    return stored === 'light' || stored === 'dark' || stored === 'system' ? stored : 'system';
  });

  useEffect(() => {
    const apply = () => {
      const resolved = resolveTheme(theme);
      document.documentElement.dataset.theme = resolved;
      syncIconWithUiTheme(resolved);
      if (isLocalDesktop) window.pensieveWorkspace?.setTheme(resolved, theme);
    };
    apply();
    writeStorage(localStorage, 'pensieve-theme', theme);
    if (theme !== 'system') return;
    const media = window.matchMedia('(prefers-color-scheme: dark)');
    media.addEventListener('change', apply);
    return () => media.removeEventListener('change', apply);
  }, [theme]);

  useEffect(() => installDesktopIconSync(), []);

  const cycle = useCallback(() => {
    setTheme((prev) => NEXT_THEME[prev]);
  }, []);

  return { theme, cycle };
}

function LoginGate({ onAuthed }: { onAuthed: () => void }) {
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [submitting, setSubmitting] = useState(false);

  async function handleSubmit(event: React.FormEvent) {
    event.preventDefault();
    setSubmitting(true);
    setError('');
    try {
      await login({ password });
      writeStorage(sessionStorage, 'pensieve-session-known', 'true');
      onAuthed();
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="login-wrap">
      <motion.form
        className="login-card stack"
        initial={{ opacity: 0, y: 8, scale: 0.985 }}
        animate={{ opacity: 1, y: 0, scale: 1 }}
        transition={{ duration: 0.18, ease: EASE_OUT_EXPO }}
        onSubmit={(event) => void handleSubmit(event)}
      >
        <div className="brand">
          <BrandMark size={28} />
          <strong>Pensieve</strong>
          <span className="sub">思考与个人数据</span>
        </div>
        <p className="login-card-desc">输入访问密码，继续在当前设备上写作、核对与管理个人数据。</p>
        <label>
          密码
          <input
            type="password"
            className="ps-input"
            autoComplete="current-password"
            required
            value={password}
            onChange={(event) => setPassword(event.target.value)}
          />
        </label>
        {error ? (
          <p className="ps-banner ps-banner--error" role="alert">{error}</p>
        ) : null}
        <button className="ps-btn ps-btn--primary" type="submit" disabled={submitting}>
          {submitting ? '正在验证…' : '登录'}
        </button>
      </motion.form>
    </div>
  );
}

function SoundButton({ enabled, onToggle }: { enabled: boolean; onToggle: () => void }) {
  const tip = enabled ? '交互音效：温润木质（点击静音）' : '交互音效：已静音（点击开启）';
  return (
    <button
      type="button"
      className="sound-toggle"
      data-muted={enabled ? undefined : 'true'}
      data-tip={tip}
      title={isLocalDesktop ? undefined : tip}
      onClick={onToggle}
      aria-label={enabled ? '交互音效已开启，点击静音' : '交互音效已静音，点击开启'}
    >
      <svg
        viewBox="0 0 24 24"
        width="16"
        height="16"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.65"
        strokeLinecap="round"
        strokeLinejoin="round"
        aria-hidden="true"
      >
        <path d="M11 5L6.5 8.8H3.5v6.4h3L11 19V5z" />
        {enabled ? (
          <>
            <path d="M15.2 8.8a4.8 4.8 0 0 1 0 6.4" />
            <path d="M18.2 6.2a8.5 8.5 0 0 1 0 11.6" />
          </>
        ) : (
          <>
            <path d="M16 9.5l5 5" />
            <path d="M21 9.5l-5 5" />
          </>
        )}
      </svg>
    </button>
  );
}

function ThemeButton({ theme, onCycle }: { theme: Theme; onCycle: () => void }) {
  const meta = THEME_META[theme];
  return (
    <button
      type="button"
      className="theme-toggle"
      onClick={onCycle}
      title={`主题：${meta.label}（点击切换）`}
      aria-label={`当前主题 ${meta.label}，点击切换`}
    >
      {meta.icon}
    </button>
  );
}

export function App() {
  const location = useLocation();
  const navigate = useNavigate();
  const inAtlas = location.pathname === '/atlas';
  const writing = location.pathname === '/write' || location.pathname === '/';
  const showWritingStage = writing || inAtlas;
  const inInbox = location.pathname === '/inbox';
  // 本机 Electron 桌面端由主进程强注单次启动令牌会话，乐观进入工作区并行校验 /api/me，消除首屏串行等待。
  const [authed, setAuthed] = useState<boolean | null>(() => (isLocalDesktop ? true : null));
  const [loggingOut, setLoggingOut] = useState(false);
  const [lastThinkingRoute, setLastThinkingRoute] = useState<string | null>(() =>
    readLastEditedThinkingRoute(),
  );

  useEffect(() => {
    const syncRoute = () => setLastThinkingRoute(readLastEditedThinkingRoute());
    const onStorage = (event: StorageEvent) => {
      if (event.key === null || event.key === LAST_EDITED_THINKING_ROUTE_KEY) {
        syncRoute();
      }
    };
    window.addEventListener(LAST_EDITED_THINKING_EVENT, syncRoute);
    window.addEventListener('storage', onStorage);
    return () => {
      window.removeEventListener(LAST_EDITED_THINKING_EVENT, syncRoute);
      window.removeEventListener('storage', onStorage);
    };
  }, []);
  const { theme, cycle } = useTheme();
  const soundEnabled = useSyncExternalStore(subscribeSoundEnabled, isSoundEnabled, () => true);
  const handleToggleSound = useCallback(() => {
    toggleSoundEnabled();
  }, []);

  useEffect(() => installSoundGestureUnlock(), []);
  const handleLogout = useCallback(async () => {
    if (loggingOut) return;
    setLoggingOut(true);
    try {
      await logout();
    } catch {
      // 网络异常时同样退回本地会话门，保证可立即重新认证。
    } finally {
      writeStorage(sessionStorage, 'pensieve-session-known', 'false');
      setAuthed(false);
      setLoggingOut(false);
    }
  }, [loggingOut]);
  const [focusMode, setFocusMode] = useState(false);
  const [editorExpanded, setEditorExpanded] = useState(true);
  const toggleEditor = useCallback(() => {
    setEditorExpanded((prev) => !prev);
  }, []);
  const [diaryRevision, setDiaryRevision] = useState(0);
  const [inboxOpened, setInboxOpened] = useState(inInbox);
  const diaryReady = useCallback(() => setDiaryRevision(value => value + 1), []);
  const handleCloseAtlas = useCallback(() => {
    navigate(lastThinkingRoute ?? '/write', { replace: true });
  }, [navigate, lastThinkingRoute]);
  const handleAtlasNavigate = useCallback((route: string) => {
    if (route.startsWith('/write')) {
      recordLastEditedThinkingRoute(route.split('&focus_node=')[0] ?? route);
    }
    navigate(route);
  }, [navigate]);
  const soundButton = <SoundButton enabled={soundEnabled} onToggle={handleToggleSound} />;
  const themeButton = <ThemeButton theme={theme} onCycle={cycle} />;

  useEffect(() => {
    if (inInbox) setInboxOpened(true);
  }, [inInbox]);

  useEffect(() => {
    if (!authed || !writing) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || isImeKeyEvent(event) || event.repeat || event.shiftKey) return;
      if (isPrimaryModifierKey(event) && event.key === '\\') {
        event.preventDefault();
        toggleEditor();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [authed, writing, toggleEditor]);

  useEffect(() => {
    let alive = true;
    me()
      .then((ok) => {
        if (alive) {
          setAuthed(ok);
          writeStorage(sessionStorage, 'pensieve-session-known', String(ok));
        }
      })
      .catch(() => {
        if (!alive) return;
        // 认证门宁可关闭：本地会话标记可被用户改写，不能单独当作已登录凭证。
        // 仅在真离线（me 请求根本发不出去）时沿用最近一次验证过的会话。
        const offline = navigator.onLine === false;
        setAuthed(offline && readStorage(sessionStorage, 'pensieve-session-known') === 'true');
      });
    return () => {
      alive = false;
    };
  }, []);

  if (!authed) {
    const gate = authed === null ? <p className="muted center-note">正在检查会话…</p> : <LoginGate onAuthed={() => setAuthed(true)} />;
    return (
      <MotionConfig reducedMotion="user">
        {isLocalDesktop ? (
          <Suspense fallback={gate}>
            <DesktopWorkspace
              authenticated={false}
              soundButton={soundButton}
              themeButton={themeButton}
              focused={false}
              onFocusChange={setFocusMode}
              diaryRevision={diaryRevision}
            >
              {gate}
            </DesktopWorkspace>
          </Suspense>
        ) : (
          gate
        )}
      </MotionConfig>
    );
  }

  const stageKey = showWritingStage ? '/write' : location.pathname;
  const routeParams = inAtlas ? new URLSearchParams(location.search) : null;
  const lastRouteParams =
    inAtlas && lastThinkingRoute ? new URLSearchParams(lastThinkingRoute.split('?')[1] ?? '') : null;
  const atlasActiveBoardId = inAtlas
    ? (routeParams?.get('board') ?? lastRouteParams?.get('board') ?? null)
    : null;
  const atlasActiveDiaryDate =
    inAtlas && !atlasActiveBoardId
      ? (routeParams?.get('date') ?? lastRouteParams?.get('date') ?? null)
      : null;

  const writePageElement = (
    <WritePage
      focusMode={isLocalDesktop && focusMode}
      editorExpanded={editorExpanded}
      onToggleEditor={toggleEditor}
      onSetEditorExpanded={setEditorExpanded}
      onDiaryReady={diaryReady}
    />
  );

  const content = (
    <>
      {/* 保持未确认的资料库草稿在跨页切换或后退时存活于内存 */}
      {inboxOpened && (
        <motion.div
          hidden={!inInbox}
          className="ps-stage"
          initial={false}
          animate={inInbox ? { opacity: 1, y: 0 } : { opacity: 0, y: 4 }}
          transition={{ duration: 0.16, ease: EASE_OUT_EXPO }}
        >
          <Suspense fallback={<p className="center-note muted" role="status">正在加载资料库…</p>}>
            <InboxPage />
          </Suspense>
        </motion.div>
      )}
      {!inInbox && (
        <StageTransition stageKey={stageKey} className={showWritingStage ? 'ps-stage--full' : undefined}>
          <Suspense fallback={<p className="center-note muted" role="status">正在加载页面…</p>}>
            <Routes>
              <Route path="/write" element={writePageElement} />
              <Route path="/atlas" element={writePageElement} />
              <Route path="/answer" element={<AnswerPage />} />
              <Route path="/inbox" element={null} />
              <Route path="/diary" element={<Navigate to="/write" replace />} />
              <Route path="/label" element={<Navigate to="/answer" replace />} />
              <Route path="/label-legacy" element={<Navigate to="/answer" replace />} />
              <Route path="/generate" element={<Navigate to="/write" replace />} />
              <Route path="/more" element={<MorePage diaryRevision={diaryRevision} onDiariesChanged={diaryReady} />} />
              <Route path="*" element={<Navigate to="/write" replace />} />
            </Routes>
          </Suspense>
        </StageTransition>
      )}
      {inAtlas ? (
        <Suspense fallback={null}>
          <KnowledgeAtlasModal
            open={inAtlas}
            activeBoardId={atlasActiveBoardId}
            activeDiaryDate={atlasActiveDiaryDate}
            onClose={handleCloseAtlas}
            onNavigateRoute={handleAtlasNavigate}
          />
        </Suspense>
      ) : null}
    </>
  );

  if (isLocalDesktop) {
    return (
      <MotionConfig reducedMotion="user">
        <Suspense fallback={<p className="center-note muted" role="status">正在加载工作区…</p>}>
          <DesktopWorkspace
            soundButton={soundButton}
            themeButton={themeButton}
            focused={writing && focusMode}
            onFocusChange={setFocusMode}
            editorExpanded={editorExpanded}
            onToggleEditor={toggleEditor}
            diaryRevision={diaryRevision}
            onDiariesChanged={diaryReady}
          >
            {content}
          </DesktopWorkspace>
        </Suspense>
      </MotionConfig>
    );
  }

  return (
    <MotionConfig reducedMotion="user">
      <div className={`app-layout${showWritingStage ? ' app-layout--writing' : ''}`}>
        {showWritingStage && <AuroraBackdrop />}
        <header className="app-header">
          <div className="brand">
            <BrandMark size={24} />
            <strong>Pensieve</strong>
            <span className="sub">思考与个人数据</span>
          </div>
          <nav className="top-tabs" aria-label="主导航">
            {WEB_NAV_ITEMS.map((item) => {
              const active = item.to === '/write' ? writing : location.pathname === item.to;
              const targetTo = item.to === '/write' ? (lastThinkingRoute ?? '/write') : item.to;
              return (
                <NavLink key={item.to} to={targetTo} className={active ? 'active' : undefined}>
                  {active ? (
                    <motion.span
                      layoutId="web-nav-pill"
                      className="top-tabs-pill"
                      transition={PILL_SPRING}
                      aria-hidden="true"
                    />
                  ) : null}
                  <span className="top-tabs-text">{item.label}</span>
                </NavLink>
              );
            })}
          </nav>
          <div className="header-actions">
            <Suspense fallback={null}>
              <WebRecordSwitcher diaryRevision={diaryRevision} />
            </Suspense>
            {soundButton}
            <ThemeButton theme={theme} onCycle={cycle} />
            <button
              type="button"
              className="ps-btn ps-btn--ghost ps-btn--sm"
              disabled={loggingOut}
              title="退出当前会话并返回登录门"
              onClick={() => void handleLogout()}
            >
              {loggingOut ? '退出中…' : '退出'}
            </button>
          </div>
        </header>
        <main className="shell-main">
          {content}
        </main>
      </div>
    </MotionConfig>
  );
}
