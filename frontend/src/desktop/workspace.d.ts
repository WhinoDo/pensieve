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

declare global {
  interface Window {
    pensieveWorkspace?: {
      setTheme(theme: 'light' | 'dark'): void;
      openModelSettings?: () => void;
      getUpdateState?: () => Promise<DesktopUpdateState | null>;
      checkForUpdates?: () => Promise<DesktopUpdateState | null>;
      applyUpdate?: () => Promise<DesktopApplyUpdateResult>;
      onUpdateState?: (callback: (state: DesktopUpdateState) => void) => () => void;
      onCommand(callback: (command: WorkspaceCommand) => void): () => void;
    };
  }
}
