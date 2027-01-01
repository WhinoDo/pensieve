(function () {
  'use strict';
  if (window.top !== window) return;
  const loc = window.location;
  const proto = String(loc.protocol || '').toLowerCase();
  const host = String(loc.hostname || '').toLowerCase();
  const isLocal =
    ((proto === 'pensieve:' && (host === 'app' || host === 'localhost')) ||
      ((proto === 'http:' || proto === 'https:') && host === 'pensieve.localhost')) &&
    String(loc.port || '') === '';
  if (!isLocal || loc.pathname !== '/__desktop/first-run.html') return;

  function invokeCmd(cmd, payload) {
    return window.__TAURI_INTERNALS__.invoke(cmd, payload || {});
  }

  const desktopApi = Object.freeze({
    getConfig() {
      return invokeCmd('desktop_get_config');
    },
    connect(selection) {
      return invokeCmd('desktop_switch_workspace', { selection });
    },
    closeSetup() {
      return invokeCmd('desktop_close_setup');
    },
  });

  Object.defineProperty(window, 'pensieveDesktop', {
    value: desktopApi,
    writable: false,
    configurable: false,
    enumerable: true,
  });

  try {
    const internals = window.__TAURI_INTERNALS__;
    if (internals && typeof internals.transformCallback === 'function') {
      const handlerId = internals.transformCallback((ev) => {
        const theme = ev && typeof ev === 'object' && 'payload' in ev ? ev.payload : ev;
        if (theme === 'light' || theme === 'dark') {
          document.documentElement.style.colorScheme = theme;
          document.documentElement.dataset.theme = theme;
        }
      }, false);
      void internals.invoke('plugin:event|listen', {
        event: 'pensieve:theme-changed',
        target: { kind: 'Any' },
        handler: handlerId,
      }).catch(() => {});
    }
  } catch { /* ignore */ }
})();
