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
  if (!isLocal || loc.pathname !== '/__desktop/model-settings.html') return;

  function invokeCmd(cmd, payload) {
    return window.__TAURI_INTERNALS__.invoke(cmd, payload || {});
  }

  function normalizeModelView(raw) {
    if (!raw || typeof raw !== 'object') return { ok: false, error: '无法读取模型配置' };
    return {
      ...raw,
      hasKey: Boolean(raw.hasKey ?? raw.hasApiKey),
      hasDecisionKey: Boolean(raw.hasDecisionKey ?? raw.hasDecisionApiKey),
      hasDeepKey: Boolean(raw.hasDeepKey ?? raw.hasDeepApiKey),
    };
  }

  const desktopApi = Object.freeze({
    getModelConfig() {
      return invokeCmd('desktop_get_model_config').then(normalizeModelView);
    },
    saveModelConfig(value) {
      return invokeCmd('desktop_save_model_config', { config: value });
    },
    testModelConfig(value) {
      return invokeCmd('desktop_test_model_config', { config: value });
    },
    clearModelConfig() {
      return invokeCmd('desktop_clear_model_config');
    },
    closeModelSettings() {
      return invokeCmd('desktop_close_model_settings');
    },
    restart() {
      return invokeCmd('desktop_restart');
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
