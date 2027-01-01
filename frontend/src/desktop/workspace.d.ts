export type WorkspaceCommand = 'search' | 'focus' | 'navigate:write' | 'navigate:answer' | 'navigate:more' | 'navigate:inbox';

export type DesktopUpdatePhase =
  | 'idle'
  | 'checking'
  | 'up-to-date'
  | 'available'
  | 'downloading'
  | 'applying'
  | 'applied'
  | 'offline'
  | 'error';

export interface DesktopUpdateState {
  phase: DesktopUpdatePhase;
  currentVersion: string;
  shellVersion: string;
  hotUpdated: boolean;
  latestVersion?: string;
  updateMode?: 'hot' | 'installer';
  progressPercent?: number;
  downloadedBytes?: number;
  totalBytes?: number;
  notes?: string;
  message?: string;
}

export interface DesktopApplyUpdateResult {
  ok: boolean;
  mode?: 'hot' | 'installer';
  error?: string;
  state: DesktopUpdateState | null;
}

export type DesktopIconPreference = 'auto' | 'dark' | 'light';
export type DesktopIconTone = 'dark' | 'light';

export interface DesktopIconPreferenceState {
  preference: DesktopIconPreference;
  resolved: DesktopIconTone;
}

export interface DesktopSaveFileResult {
  ok: boolean;
  path?: string;
  filename?: string;
  error?: string;
}

export interface DesktopDownloadFinishedEvent {
  ok: boolean;
  path?: string;
  filename?: string;
}

export interface DesktopLegacyUpgradeReport {
  userDataDir: string;
  hasExistingDb: boolean;
  hasWorkspaceState: boolean;
  hasConnectionConfig: boolean;
  legacyModelConfig: boolean;
  needs_key_rebind: boolean;
  baseUrl?: string;
  model?: string;
}

declare global {
  interface Window {
    pensieveWorkspace?: {
      setTheme(theme: 'light' | 'dark', mode?: 'light' | 'dark' | 'system'): void;
      setLastDiary?: (route: string | null) => Promise<boolean>;
      openExternal?: (url: string) => Promise<{ ok: boolean; error?: string }>;
      saveFile?: (options: { filename: string; contentBase64: string }) => Promise<DesktopSaveFileResult>;
      revealFile?: (path: string) => Promise<{ ok: boolean; error?: string }>;
      isFullscreen?: () => Promise<boolean>;
      onFullscreenChange?: (callback: (fullscreen: boolean) => void) => () => void;
      onModelConfigChanged?: (callback: (event: { action: string }) => void) => () => void;
      onDownloadFinished?: (callback: (event: DesktopDownloadFinishedEvent) => void) => () => void;
      inspectLegacyUpgrade?: () => Promise<DesktopLegacyUpgradeReport | null>;
      getIconPreference?: () => Promise<DesktopIconPreferenceState | null>;
      setIconPreference?: (preference: DesktopIconPreference) => Promise<DesktopIconPreferenceState | null>;
      revealIconAsset?: (tone: DesktopIconTone) => Promise<{ ok: boolean; error?: string }>;
      onIconPreference?: (callback: (state: DesktopIconPreferenceState) => void) => () => void;
      openModelSettings?: () => void;
      getUpdateState?: () => Promise<DesktopUpdateState | null>;
      checkForUpdates?: () => Promise<DesktopUpdateState | null>;
      applyUpdate?: () => Promise<DesktopApplyUpdateResult>;
      onUpdateState?: (callback: (state: DesktopUpdateState) => void) => () => void;
      onCommand(callback: (command: WorkspaceCommand) => void): () => void;
    };
  }
}
