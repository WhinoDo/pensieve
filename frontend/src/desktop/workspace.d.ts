export type WorkspaceCommand = 'search' | 'focus' | 'navigate:write' | 'navigate:answer' | 'navigate:more' | 'navigate:inbox';

declare global {
  interface Window {
    pensieveWorkspace?: {
      setTheme(theme: 'light' | 'dark'): void;
      openModelSettings?: () => void;
      onCommand(callback: (command: WorkspaceCommand) => void): () => void;
    };
  }
}
