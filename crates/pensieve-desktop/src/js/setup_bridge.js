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
  });

  Object.defineProperty(window, 'pensieveDesktop', {
    value: desktopApi,
    writable: false,
    configurable: false,
    enumerable: true,
  });
})();
