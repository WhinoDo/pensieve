(function () {
  'use strict';
  if (window.top !== window) return;

  function isLocalDesktopOrigin(urlLike) {
    if (!urlLike) return false;
    const proto = String(urlLike.protocol || '').toLowerCase();
    const host = String(urlLike.hostname || '').toLowerCase();
    const port = String(urlLike.port || '');
    if (port !== '') return false;
    if (proto === 'pensieve:') return host === 'app' || host === 'localhost';
    return (proto === 'http:' || proto === 'https:') && host === 'pensieve.localhost';
  }

  const loc = window.location;
  if (!isLocalDesktopOrigin(loc)) return;
  if (window.__pensieveTauriWorkspaceBridgeInstalled) return;
  window.__pensieveTauriWorkspaceBridgeInstalled = true;

  const nativeFetch = window.fetch.bind(window);
  const NativeEventSource = window.EventSource;

  const SSE_PATHS = new Set([
    '/api/events',
    '/api/thinking/stream',
    '/api/thinking/diverge',
    '/api/thinking/card-chat',
    '/api/thinking/tour',
  ]);

  const ALLOWED_PHASES = new Set([
    'idle', 'checking', 'up-to-date', 'available', 'downloading', 'applying', 'applied', 'offline', 'error',
  ]);
  const ALLOWED_ICON_PREFERENCES = new Set(['auto', 'dark', 'light']);
  const ALLOWED_ICON_TONES = new Set(['dark', 'light']);
  const ALLOWED_THEME_MODES = new Set(['light', 'dark', 'system']);
  const ALLOWED_COMMANDS = new Set([
    'search', 'focus', 'navigate:write', 'navigate:answer', 'navigate:more', 'navigate:inbox',
  ]);

  function getInternals() {
    const internals = window.__TAURI_INTERNALS__;
    if (!internals || typeof internals.invoke !== 'function') {
      throw new Error('Tauri IPC bridge unavailable');
    }
    return internals;
  }

  function invokeCmd(cmd, payload) {
    return getInternals().invoke(cmd, payload || {});
  }

  function createChannel(onMessage) {
    const internals = getInternals();
    let nextIndex = 0;
    const pending = Object.create(null);
    let endIndex;
    const deliver = (msg) => {
      try {
        if (typeof onMessage === 'function') onMessage(msg);
      } catch (err) {
        queueMicrotask(() => { throw err; });
      }
    };
    const id = internals.transformCallback((envelope) => {
      if (!envelope || typeof envelope !== 'object') return;
      const idx = envelope.index;
      if ('end' in envelope) {
        if (idx === nextIndex) {
          internals.unregisterCallback(id);
        } else {
          endIndex = idx;
        }
        return;
      }
      const msg = envelope.message;
      if (idx === nextIndex) {
        deliver(msg);
        nextIndex += 1;
        while (nextIndex in pending) {
          const buffered = pending[nextIndex];
          delete pending[nextIndex];
          deliver(buffered);
          nextIndex += 1;
        }
        if (nextIndex === endIndex) {
          internals.unregisterCallback(id);
        }
      } else {
        pending[idx] = msg;
      }
    }, false);
    return {
      id,
      __TAURI_TO_IPC_KEY__() {
        return '__CHANNEL__:' + id;
      },
      toJSON() {
        return '__CHANNEL__:' + id;
      },
    };
  }

  function listenEvent(eventName, callback) {
    if (typeof callback !== 'function') return () => {};
    let internals;
    try {
      internals = getInternals();
    } catch {
      return () => {};
    }
    let active = true;
    let registeredId = null;
    const handlerId = internals.transformCallback((ev) => {
      if (!active) return;
      const payload = ev && typeof ev === 'object' && 'payload' in ev ? ev.payload : ev;
      callback(payload);
    }, false);

    internals.invoke('plugin:event|listen', {
      event: eventName,
      target: { kind: 'Any' },
      handler: handlerId,
    }).then((eventId) => {
      if (!active) {
        if (window.__TAURI_EVENT_PLUGIN_INTERNALS__) {
          window.__TAURI_EVENT_PLUGIN_INTERNALS__.unregisterListener(eventName, eventId);
        }
        internals.unregisterCallback(handlerId);
        void internals.invoke('plugin:event|unlisten', { event: eventName, eventId }).catch(() => {});
        return;
      }
      registeredId = eventId;
    }).catch(() => {
      internals.unregisterCallback(handlerId);
    });

    return () => {
      if (!active) return;
      active = false;
      internals.unregisterCallback(handlerId);
      if (registeredId !== null) {
        const eid = registeredId;
        registeredId = null;
        if (window.__TAURI_EVENT_PLUGIN_INTERNALS__) {
          window.__TAURI_EVENT_PLUGIN_INTERNALS__.unregisterListener(eventName, eid);
        }
        void internals.invoke('plugin:event|unlisten', { event: eventName, eventId: eid }).catch(() => {});
      }
    };
  }

  let fallbackStreamSeq = 0;
  function nextStreamId() {
    if (window.crypto && typeof window.crypto.randomUUID === 'function') {
      return window.crypto.randomUUID();
    }
    fallbackStreamSeq += 1;
    return 'sse-' + Date.now() + '-' + fallbackStreamSeq;
  }

  function makeAbortError() {
    try {
      return new DOMException('The operation was aborted.', 'AbortError');
    } catch {
      const err = new Error('The operation was aborted.');
      err.name = 'AbortError';
      return err;
    }
  }

  function decodeBase64(b64) {
    const bin = window.atob(b64);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) {
      out[i] = bin.charCodeAt(i);
    }
    return out;
  }

  function encodeBase64(bytes) {
    let bin = '';
    const step = 8192;
    for (let i = 0; i < bytes.length; i += step) {
      const slice = bytes.subarray(i, i + step);
      bin += String.fromCharCode.apply(null, slice);
    }
    return window.btoa(bin);
  }

  function resolveLocalSseUrl(rawUrl) {
    let parsed;
    try {
      parsed = new URL(rawUrl, window.location.href);
    } catch {
      return null;
    }
    if (!isLocalDesktopOrigin(parsed)) return null;
    const sameHost =
      parsed.protocol.toLowerCase() === loc.protocol.toLowerCase() &&
      parsed.hostname.toLowerCase() === loc.hostname.toLowerCase() &&
      (parsed.port || '') === (loc.port || '');
    if (!sameHost) return null;
    let pathname = parsed.pathname || '/';
    if (pathname.length > 1 && pathname.endsWith('/')) pathname = pathname.slice(0, -1);
    if (!SSE_PATHS.has(pathname)) return null;
    return parsed;
  }

  async function extractBodyPayload(input, init) {
    const hasInitBody = init && Object.prototype.hasOwnProperty.call(init, 'body') && init.body != null;
    const rawBody = hasInitBody ? init.body : (input instanceof Request ? input.clone() : null);
    if (rawBody == null) return {};
    if (typeof rawBody === 'string') return { body: rawBody };
    if (rawBody instanceof URLSearchParams) return { body: rawBody.toString() };
    if (rawBody instanceof ArrayBuffer) return { bodyBase64: encodeBase64(new Uint8Array(rawBody)) };
    if (ArrayBuffer.isView(rawBody)) {
      return { bodyBase64: encodeBase64(new Uint8Array(rawBody.buffer, rawBody.byteOffset, rawBody.byteLength)) };
    }
    if (typeof Blob !== 'undefined' && rawBody instanceof Blob) {
      return { bodyBase64: encodeBase64(new Uint8Array(await rawBody.arrayBuffer())) };
    }
    if (rawBody instanceof Request) {
      const method = String(rawBody.method || 'GET').toUpperCase();
      if (method === 'GET' || method === 'HEAD') return {};
      const buf = await rawBody.arrayBuffer();
      if (!buf.byteLength) return {};
      return { bodyBase64: encodeBase64(new Uint8Array(buf)) };
    }
    return { body: String(rawBody) };
  }

  function mergeHeaders(input, init) {
    const merged = new Headers(input instanceof Request ? input.headers : undefined);
    if (init && init.headers) {
      new Headers(init.headers).forEach((value, key) => merged.set(key, value));
    }
    const list = [];
    merged.forEach((value, key) => list.push([key, value]));
    return list;
  }

  window.fetch = function pensieveTauriFetch(input, init) {
    const rawUrl = typeof input === 'string'
      ? input
      : input instanceof URL
        ? input.href
        : input instanceof Request
          ? input.url
          : String(input);
    const parsed = resolveLocalSseUrl(rawUrl);
    if (!parsed) {
      return nativeFetch(input, init);
    }

    const method = String(
      (init && init.method) || (input instanceof Request ? input.method : 'GET'),
    ).toUpperCase();
    const signal = (init && init.signal) || (input instanceof Request ? input.signal : undefined);

    if (signal && signal.aborted) {
      return Promise.reject(makeAbortError());
    }

    const streamId = nextStreamId();
    const headersList = mergeHeaders(input, init);

    return new Promise((resolveResponse, rejectResponse) => {
      let responseSettled = false;
      let streamFinished = false;
      let abortRequested = false;
      let controller = null;

      const detachAbort = () => {
        if (signal) signal.removeEventListener('abort', onSignalAbort);
      };

      const finishError = (err) => {
        if (streamFinished) return;
        streamFinished = true;
        detachAbort();
        if (!responseSettled) {
          responseSettled = true;
          rejectResponse(err);
        }
        if (controller) {
          try { controller.error(err); } catch { /* already closed */ }
        }
      };

      const finishClose = () => {
        if (streamFinished) return;
        streamFinished = true;
        detachAbort();
        if (controller) {
          try { controller.close(); } catch { /* already closed */ }
        }
      };

      const triggerRustAbort = () => {
        if (abortRequested) return;
        abortRequested = true;
        void invokeCmd('desktop_sse_abort', { streamId }).catch(() => {});
      };

      const onSignalAbort = () => {
        triggerRustAbort();
        finishError(makeAbortError());
      };

      if (signal) {
        signal.addEventListener('abort', onSignalAbort, { once: true });
      }

      const readable = new ReadableStream({
        start(c) {
          controller = c;
        },
        cancel() {
          triggerRustAbort();
          streamFinished = true;
          detachAbort();
        },
      });

      const channel = createChannel((msg) => {
        if (!msg || typeof msg !== 'object') return;
        switch (msg.event) {
          case 'start': {
            if (streamFinished || responseSettled) return;
            responseSettled = true;
            const status = typeof msg.status === 'number' ? msg.status : 200;
            const respHeaders = new Headers();
            if (Array.isArray(msg.headers)) {
              for (const pair of msg.headers) {
                if (Array.isArray(pair) && pair.length === 2) {
                  try { respHeaders.append(String(pair[0]), String(pair[1])); } catch { /* skip */ }
                }
              }
            }
            const nullBody = status === 204 || status === 205 || status === 304;
            resolveResponse(new Response(nullBody ? null : readable, { status, headers: respHeaders }));
            break;
          }
          case 'chunk': {
            if (streamFinished || !controller || typeof msg.dataBase64 !== 'string') return;
            try {
              controller.enqueue(decodeBase64(msg.dataBase64));
            } catch (err) {
              triggerRustAbort();
              finishError(err);
            }
            break;
          }
          case 'end': {
            if (!responseSettled) {
              responseSettled = true;
              resolveResponse(new Response(readable, { status: 200 }));
            }
            finishClose();
            break;
          }
          case 'aborted': {
            finishError(makeAbortError());
            break;
          }
          case 'error': {
            finishError(new Error(typeof msg.message === 'string' ? msg.message : '流式请求失败'));
            break;
          }
          default:
            break;
        }
      });

      void extractBodyPayload(input, init)
        .then((bodyPayload) => {
          if (streamFinished) return;
          return invokeCmd('desktop_sse_stream', {
            request: {
              streamId,
              method,
              uri: parsed.href,
              headers: headersList,
              ...bodyPayload,
            },
            onEvent: channel,
          }).then(() => {
            // Guard against AbortSignal firing while invokeCmd was in flight before Rust registered streamId.
            if (streamFinished || abortRequested) {
              void invokeCmd('desktop_sse_abort', { streamId }).catch(() => {});
            }
          });
        })
        .catch((err) => {
          finishError(err instanceof Error ? err : new Error(String(err || '流式请求启动失败')));
        });
    });
  };

  class PensieveTauriEventSource extends EventTarget {
    constructor(url, init) {
      const parsed = resolveLocalSseUrl(String(url));
      if (!parsed && typeof NativeEventSource === 'function') {
        return new NativeEventSource(url, init);
      }
      super();
      this.CONNECTING = 0;
      this.OPEN = 1;
      this.CLOSED = 2;
      this.url = parsed ? parsed.href : String(url);
      this.withCredentials = Boolean(init && init.withCredentials);
      this.readyState = 0;
      this.onopen = null;
      this.onmessage = null;
      this.onerror = null;
      this._closed = false;
      this._streamId = null;
      this._retryMs = 3000;
      this._reconnectTimer = null;
      this._lastEventId = '';
      this._connect();
    }

    _dispatchTyped(type, ev) {
      this.dispatchEvent(ev);
      const handler = type === 'open' ? this.onopen : type === 'message' ? this.onmessage : type === 'error' ? this.onerror : null;
      if (typeof handler === 'function') {
        try { handler.call(this, ev); } catch (err) { queueMicrotask(() => { throw err; }); }
      }
    }

    _scheduleReconnect() {
      if (this._closed || this._reconnectTimer !== null) return;
      this.readyState = 0;
      this._dispatchTyped('error', new Event('error'));
      this._reconnectTimer = window.setTimeout(() => {
        this._reconnectTimer = null;
        if (!this._closed) this._connect();
      }, this._retryMs);
    }

    _connect() {
      if (this._closed) return;
      const streamId = nextStreamId();
      this._streamId = streamId;
      const decoder = new TextDecoder('utf-8');
      let lineBuf = '';
      let eventType = '';
      let dataLines = [];
      let pendingId = null;

      const flushEvent = () => {
        if (!dataLines.length) {
          eventType = '';
          pendingId = null;
          return;
        }
        if (pendingId !== null) this._lastEventId = pendingId;
        const type = eventType || 'message';
        const data = dataLines.join('\n');
        eventType = '';
        dataLines = [];
        pendingId = null;
        const msgEv = new MessageEvent(type, {
          data,
          lastEventId: this._lastEventId,
          origin: loc.origin,
        });
        this._dispatchTyped(type, msgEv);
      };

      const processText = (text) => {
        lineBuf += text;
        const lines = lineBuf.split(/\r\n|\r|\n/);
        lineBuf = lines.pop() ?? '';
        for (const line of lines) {
          if (line === '') {
            flushEvent();
            continue;
          }
          if (line.startsWith(':')) continue;
          const colon = line.indexOf(':');
          const field = colon === -1 ? line : line.slice(0, colon);
          let val = colon === -1 ? '' : line.slice(colon + 1);
          if (val.startsWith(' ')) val = val.slice(1);
          if (field === 'event') eventType = val;
          else if (field === 'data') dataLines.push(val);
          else if (field === 'id' && !val.includes('\0')) pendingId = val;
          else if (field === 'retry' && /^\d+$/.test(val)) this._retryMs = Math.max(500, Number(val));
        }
      };

      const headers = [['accept', 'text/event-stream']];
      if (this._lastEventId) headers.push(['last-event-id', this._lastEventId]);

      const channel = createChannel((msg) => {
        if (this._closed || this._streamId !== streamId || !msg || typeof msg !== 'object') return;
        switch (msg.event) {
          case 'start':
            if (typeof msg.status === 'number' && msg.status >= 200 && msg.status < 300) {
              this.readyState = 1;
              this._dispatchTyped('open', new Event('open'));
            } else {
              this._scheduleReconnect();
            }
            break;
          case 'chunk':
            if (typeof msg.dataBase64 === 'string') {
              processText(decoder.decode(decodeBase64(msg.dataBase64), { stream: true }));
            }
            break;
          case 'end':
          case 'aborted':
          case 'error':
            processText(decoder.decode());
            flushEvent();
            this._scheduleReconnect();
            break;
          default:
            break;
        }
      });

      void invokeCmd('desktop_sse_stream', {
        request: {
          streamId,
          method: 'GET',
          uri: this.url,
          headers,
        },
        onEvent: channel,
      }).catch(() => {
        if (!this._closed && this._streamId === streamId) this._scheduleReconnect();
      });
    }

    close() {
      if (this._closed) return;
      this._closed = true;
      this.readyState = 2;
      if (this._reconnectTimer !== null) {
        window.clearTimeout(this._reconnectTimer);
        this._reconnectTimer = null;
      }
      if (this._streamId) {
        const sid = this._streamId;
        this._streamId = null;
        void invokeCmd('desktop_sse_abort', { streamId: sid }).catch(() => {});
      }
    }
  }
  PensieveTauriEventSource.CONNECTING = 0;
  PensieveTauriEventSource.OPEN = 1;
  PensieveTauriEventSource.CLOSED = 2;
  window.EventSource = PensieveTauriEventSource;

  function sanitizeUpdateState(raw) {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
    const phase = ALLOWED_PHASES.has(raw.phase) ? raw.phase : 'idle';
    const clean = {
      phase,
      currentVersion: typeof raw.currentVersion === 'string' ? raw.currentVersion : '',
      shellVersion: typeof raw.shellVersion === 'string' ? raw.shellVersion : '',
      hotUpdated: raw.hotUpdated === true,
    };
    if (typeof raw.latestVersion === 'string' && raw.latestVersion) clean.latestVersion = raw.latestVersion;
    if (raw.updateMode === 'hot' || raw.updateMode === 'installer') clean.updateMode = raw.updateMode;
    if (typeof raw.progressPercent === 'number' && Number.isFinite(raw.progressPercent)) {
      clean.progressPercent = Math.max(0, Math.min(100, Math.round(raw.progressPercent)));
    }
    if (typeof raw.downloadedBytes === 'number' && Number.isFinite(raw.downloadedBytes)) {
      clean.downloadedBytes = raw.downloadedBytes;
    }
    if (typeof raw.totalBytes === 'number' && Number.isFinite(raw.totalBytes)) {
      clean.totalBytes = raw.totalBytes;
    }
    if (typeof raw.notes === 'string' && raw.notes) clean.notes = raw.notes;
    if (typeof raw.message === 'string' && raw.message) clean.message = raw.message;
    return clean;
  }

  function sanitizeIconPreferenceState(raw) {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
    if (!ALLOWED_ICON_PREFERENCES.has(raw.preference) || !ALLOWED_ICON_TONES.has(raw.resolved)) return null;
    return { preference: raw.preference, resolved: raw.resolved };
  }

  const workspaceApi = Object.freeze({
    setTheme(theme, mode) {
      if (theme !== 'light' && theme !== 'dark') return;
      const payload = ALLOWED_THEME_MODES.has(mode) ? { theme, mode } : { theme };
      void invokeCmd('desktop_set_theme', payload).catch(() => {});
    },
    setLastDiary(route) {
      const normalized = typeof route === 'string' ? route.trim() : null;
      return invokeCmd('desktop_set_last_diary', { route: normalized })
        .then((ok) => Boolean(ok))
        .catch(() => false);
    },
    openExternal(url) {
      if (typeof url !== 'string' || !url.trim()) {
        return Promise.resolve({ ok: false, error: '外部链接无效' });
      }
      return invokeCmd('desktop_open_external', { url: url.trim() }).then((res) => ({
        ok: Boolean(res && res.ok),
        error: res && typeof res.error === 'string' ? res.error : undefined,
      }));
    },
    saveFile(options) {
      if (!options || typeof options !== 'object') {
        return Promise.resolve({ ok: false, error: '导出参数无效' });
      }
      const filename = typeof options.filename === 'string' ? options.filename : '';
      const contentBase64 = typeof options.contentBase64 === 'string' ? options.contentBase64 : '';
      if (!filename || !contentBase64) {
        return Promise.resolve({ ok: false, error: '导出文件名或内容为空' });
      }
      return invokeCmd('desktop_save_file', { filename, contentBase64 }).then((res) => ({
        ok: Boolean(res && res.ok),
        path: res && typeof res.path === 'string' ? res.path : undefined,
        filename: res && typeof res.filename === 'string' ? res.filename : undefined,
        error: res && typeof res.error === 'string' ? res.error : undefined,
      }));
    },
    revealFile(path) {
      if (typeof path !== 'string' || !path.trim()) {
        return Promise.resolve({ ok: false, error: '文件路径无效' });
      }
      return invokeCmd('desktop_reveal_file', { path: path.trim() }).then((res) => ({
        ok: Boolean(res && res.ok),
        error: res && typeof res.error === 'string' ? res.error : undefined,
      }));
    },
    isFullscreen() {
      return invokeCmd('desktop_is_fullscreen').then((v) => Boolean(v)).catch(() => false);
    },
    onFullscreenChange(callback) {
      return listenEvent('pensieve:fullscreen-changed', (raw) => {
        callback(Boolean(raw));
      });
    },
    onModelConfigChanged(callback) {
      return listenEvent('pensieve:model-config-changed', (raw) => {
        const action = raw && typeof raw === 'object' && typeof raw.action === 'string' ? raw.action : 'updated';
        callback({ action });
      });
    },
    onDownloadFinished(callback) {
      return listenEvent('pensieve:download-finished', (raw) => {
        if (!raw || typeof raw !== 'object') return;
        callback({
          ok: Boolean(raw.ok),
          path: typeof raw.path === 'string' ? raw.path : undefined,
          filename: typeof raw.filename === 'string' ? raw.filename : undefined,
        });
      });
    },
    inspectLegacyUpgrade() {
      return invokeCmd('desktop_inspect_legacy_upgrade').catch(() => null);
    },
    getIconPreference() {
      return invokeCmd('desktop_get_icon_preference').then(sanitizeIconPreferenceState);
    },
    setIconPreference(preference) {
      if (!ALLOWED_ICON_PREFERENCES.has(preference)) return Promise.resolve(null);
      return invokeCmd('desktop_set_icon_preference', { preference }).then(sanitizeIconPreferenceState);
    },
    revealIconAsset(tone) {
      if (!ALLOWED_ICON_TONES.has(tone)) {
        return Promise.resolve({ ok: false, error: '无效的图标风格' });
      }
      return invokeCmd('desktop_reveal_icon_asset', { tone }).then((res) => ({
        ok: Boolean(res && res.ok),
        error: res && typeof res.error === 'string' ? res.error : undefined,
      }));
    },
    onIconPreference(callback) {
      return listenEvent('pensieve:icon-preference', (raw) => {
        const clean = sanitizeIconPreferenceState(raw);
        if (clean) callback(clean);
      });
    },
    openModelSettings() {
      void invokeCmd('desktop_open_model_settings').catch(() => {});
    },
    getUpdateState() {
      return invokeCmd('desktop_get_update_state').then(sanitizeUpdateState);
    },
    checkForUpdates() {
      return invokeCmd('desktop_check_updates').then(sanitizeUpdateState);
    },
    applyUpdate() {
      return invokeCmd('desktop_apply_update').then((res) => ({
        ok: Boolean(res && res.ok),
        mode: res && (res.mode === 'hot' || res.mode === 'installer') ? res.mode : undefined,
        error: res && typeof res.error === 'string' ? res.error : undefined,
        state: sanitizeUpdateState(res && res.state),
      }));
    },
    onUpdateState(callback) {
      return listenEvent('pensieve:update-state', (raw) => {
        const clean = sanitizeUpdateState(raw);
        if (clean) callback(clean);
      });
    },
    onCommand(callback) {
      return listenEvent('pensieve:command', (command) => {
        if (typeof command === 'string' && ALLOWED_COMMANDS.has(command)) {
          callback(command);
        }
      });
    },
  });

  Object.defineProperty(window, 'pensieveWorkspace', {
    value: workspaceApi,
    writable: false,
    configurable: false,
    enumerable: true,
  });
})();
