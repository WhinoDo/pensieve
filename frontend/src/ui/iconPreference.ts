/**
 * Pensieve 应用图标深浅配色偏好存储与多端同步（Web Favicon / 顶栏 BrandMark / Electron 桌面端）。
 */

export type IconPreference = 'dark' | 'light' | 'auto';
export type ResolvedIconTone = 'dark' | 'light';

export const ICON_PREFERENCE_STORAGE_KEY = 'pensieve-icon-preference';

const FAVICON_HREF_BY_TONE: Record<ResolvedIconTone, string> = {
  dark: './favicon.svg',
  light: './favicon-light.svg',
};

const THEME_COLOR_BY_TONE: Record<ResolvedIconTone, string> = {
  dark: '#191e1d',
  light: '#f4efe3',
};

export function parseIconPreference(raw: unknown): IconPreference {
  return raw === 'dark' || raw === 'light' || raw === 'auto' ? raw : 'dark';
}

export function resolveIconTone(
  preference: IconPreference,
  uiTheme: 'light' | 'dark',
): ResolvedIconTone {
  if (preference === 'dark' || preference === 'light') return preference;
  return uiTheme;
}

function readStoredPreference(): IconPreference {
  if (typeof localStorage === 'undefined') return 'dark';
  try {
    return parseIconPreference(localStorage.getItem(ICON_PREFERENCE_STORAGE_KEY));
  } catch {
    return 'dark';
  }
}

function writeStoredPreference(value: IconPreference): void {
  if (typeof localStorage === 'undefined') return;
  try {
    localStorage.setItem(ICON_PREFERENCE_STORAGE_KEY, value);
  } catch {
    // 隐私模式或无存储权限时忽略。
  }
}

function detectInitialUiTheme(): 'light' | 'dark' {
  if (typeof document !== 'undefined') {
    const attr = document.documentElement.dataset.theme;
    if (attr === 'light' || attr === 'dark') return attr;
  }
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }
  return 'light';
}

let currentPreference: IconPreference = readStoredPreference();
let currentUiTheme: 'light' | 'dark' = detectInitialUiTheme();
let currentResolvedTone: ResolvedIconTone = resolveIconTone(currentPreference, currentUiTheme);
let preferenceVersion = 0;
const listeners = new Set<() => void>();

function notify(): void {
  for (const listener of listeners) {
    listener();
  }
}

export function applyDocumentIcon(tone: ResolvedIconTone): void {
  if (typeof document === 'undefined') return;
  document.documentElement.dataset.iconTone = tone;
  const favicon = document.querySelector<HTMLLinkElement>('link[rel="icon"]');
  const targetHref = FAVICON_HREF_BY_TONE[tone];
  if (favicon && favicon.getAttribute('href') !== targetHref) {
    favicon.setAttribute('href', targetHref);
  }
  const themeMeta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]');
  const targetColor = THEME_COLOR_BY_TONE[tone];
  if (themeMeta && themeMeta.getAttribute('content') !== targetColor) {
    themeMeta.setAttribute('content', targetColor);
  }
}

export function getIconPreference(): IconPreference {
  return currentPreference;
}

export function getResolvedIconTone(): ResolvedIconTone {
  return currentResolvedTone;
}

export function subscribeIconPreference(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function setIconPreference(
  next: IconPreference,
  options: { syncDesktop?: boolean; persist?: boolean } = {},
): void {
  const normalized = parseIconPreference(next);
  const nextResolved = resolveIconTone(normalized, currentUiTheme);
  const changed = normalized !== currentPreference || nextResolved !== currentResolvedTone;
  preferenceVersion += 1;
  currentPreference = normalized;
  currentResolvedTone = nextResolved;
  if (options.persist !== false) {
    writeStoredPreference(normalized);
  }
  applyDocumentIcon(nextResolved);
  if (options.syncDesktop !== false && typeof window !== 'undefined') {
    void window.pensieveWorkspace?.setIconPreference?.(normalized)?.catch(() => {
      // 桌面图标 IPC 失败时保持渲染态可用，避免未处理 Promise 拒绝。
    });
  }
  if (changed) notify();
}

export function syncIconWithUiTheme(uiTheme: 'light' | 'dark'): void {
  currentUiTheme = uiTheme;
  const nextResolved = resolveIconTone(currentPreference, uiTheme);
  const changed = nextResolved !== currentResolvedTone;
  currentResolvedTone = nextResolved;
  applyDocumentIcon(nextResolved);
  if (changed) notify();
}

export function installDesktopIconSync(): () => void {
  applyDocumentIcon(currentResolvedTone);
  if (typeof window === 'undefined') return () => {};

  const cleanups: Array<() => void> = [];

  const handleStorage = (event: StorageEvent) => {
    if (event.key !== ICON_PREFERENCE_STORAGE_KEY) return;
    setIconPreference(parseIconPreference(event.newValue), { syncDesktop: false, persist: false });
  };
  window.addEventListener('storage', handleStorage);
  cleanups.push(() => window.removeEventListener('storage', handleStorage));

  const workspace = window.pensieveWorkspace;
  if (workspace?.onIconPreference) {
    cleanups.push(
      workspace.onIconPreference((state) => {
        setIconPreference(parseIconPreference(state.preference), { syncDesktop: false });
      }),
    );
  }
  if (workspace?.getIconPreference) {
    let active = true;
    const startVersion = preferenceVersion;
    cleanups.push(() => {
      active = false;
    });
    void workspace
      .getIconPreference()
      .then((state) => {
        if (!active || !state || preferenceVersion !== startVersion) return;
        setIconPreference(parseIconPreference(state.preference), { syncDesktop: false });
      })
      .catch(() => {
        // 桌面偏好读取失败时继续沿用本机缓存，不中断页面。
      });
  }

  return () => {
    for (const dispose of cleanups) dispose();
  };
}
