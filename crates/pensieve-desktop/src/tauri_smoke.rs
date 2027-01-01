//! Opt-in packaged GUI smoke verification (`PENSIEVE_SMOKE=1` + `PENSIEVE_MOCK_KEYCHAIN=1`).
//!
//! Runs a deterministic, compiled-in WKWebView verification flow against the real packaged binary
//! (workspace bridge, zero-buffering incremental SSE streaming, AbortSignal preemption, EventSource,
//! native `model-settings` & `setup` subwindows, mock vault save/test/clear, icon/theme toggle) and
//! emits a single `PENSIEVE_TAURI_SMOKE_RESULT <json>` line before exiting cleanly.

use std::env;
use std::sync::Mutex;
use std::time::Duration;

use serde_json::{json, Value};
use tauri::{AppHandle, Manager, State};
use tokio::sync::oneshot;
use url::Url;

use crate::subwindows::{open_setup_window, MODEL_SETTINGS_WINDOW_LABEL, SETUP_WINDOW_LABEL};
use crate::tauri_app::{create_or_show_main_window, DesktopAppState};
use crate::tauri_commands::resolve_workspace_theme_for_subwindow;
use crate::tauri_menu::handle_native_menu_event;

/// Returns `true` only when BOTH `PENSIEVE_SMOKE=1` and `PENSIEVE_MOCK_KEYCHAIN=1` are set.
#[must_use]
pub(crate) fn is_smoke_mode_enabled() -> bool {
    env::var("PENSIEVE_SMOKE")
        .ok()
        .is_some_and(|v| v.trim() == "1")
        && env::var("PENSIEVE_MOCK_KEYCHAIN")
            .ok()
            .is_some_and(|v| v.trim() == "1")
}

fn validated_loopback_llm_url() -> Option<String> {
    let raw = env::var("PENSIEVE_SMOKE_LLM_URL").ok()?;
    let parsed = Url::parse(raw.trim()).ok()?;
    if parsed.scheme() == "http" && parsed.host_str() == Some("127.0.0.1") {
        Some(parsed.as_str().trim_end_matches('/').to_owned())
    } else {
        None
    }
}

pub(crate) struct SmokeSyncState {
    pending: Mutex<Option<oneshot::Sender<Value>>>,
}

impl SmokeSyncState {
    #[must_use]
    pub fn new() -> Self {
        Self {
            pending: Mutex::new(None),
        }
    }

    pub fn arm(&self) -> oneshot::Receiver<Value> {
        let (tx, rx) = oneshot::channel();
        *self.pending.lock().unwrap_or_else(|e| e.into_inner()) = Some(tx);
        rx
    }

    pub fn deliver(&self, payload: Value) {
        if let Some(tx) = self
            .pending
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .take()
        {
            let _ = tx.send(payload);
        }
    }
}

#[tauri::command]
pub(crate) fn desktop_smoke_report(smoke: State<'_, SmokeSyncState>, payload: Value) {
    if !is_smoke_mode_enabled() {
        return;
    }
    smoke.deliver(payload);
}

async fn eval_and_wait(
    app: &AppHandle,
    window_label: &str,
    script: &str,
    timeout_secs: u64,
) -> Result<Value, String> {
    let smoke = app.state::<SmokeSyncState>();
    let rx = smoke.arm();
    let win = app
        .get_webview_window(window_label)
        .ok_or_else(|| format!("window '{window_label}' not found"))?;
    win.eval(script)
        .map_err(|e| format!("eval on '{window_label}' failed: {e}"))?;
    tokio::time::timeout(Duration::from_secs(timeout_secs), rx)
        .await
        .map_err(|_| format!("timeout waiting for '{window_label}' smoke step"))?
        .map_err(|_| format!("smoke channel dropped for '{window_label}'"))
}

async fn wait_for_window(app: &AppHandle, label: &str, timeout_ms: u64) -> Result<(), String> {
    let deadline = tokio::time::Instant::now() + Duration::from_millis(timeout_ms);
    while tokio::time::Instant::now() < deadline {
        if app.get_webview_window(label).is_some() {
            return Ok(());
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    Err(format!("window '{label}' did not open in {timeout_ms}ms"))
}

async fn wait_for_window_closed(
    app: &AppHandle,
    label: &str,
    timeout_ms: u64,
) -> Result<(), String> {
    let deadline = tokio::time::Instant::now() + Duration::from_millis(timeout_ms);
    while tokio::time::Instant::now() < deadline {
        if app.get_webview_window(label).is_none() {
            return Ok(());
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    Err(format!("window '{label}' did not close in {timeout_ms}ms"))
}

pub(crate) fn spawn_smoke_runner(app: AppHandle) {
    if !is_smoke_mode_enabled() {
        return;
    }
    tauri::async_runtime::spawn(async move {
        let outcome = run_smoke_sequence(&app).await;
        match outcome {
            Ok(report) => {
                println!("PENSIEVE_TAURI_SMOKE_RESULT {report}");
                app.exit(0);
            }
            Err(err) => {
                println!(
                    "PENSIEVE_TAURI_SMOKE_RESULT {}",
                    json!({ "ok": false, "error": err })
                );
                app.exit(1);
            }
        }
    });
}

async fn run_smoke_sequence(app: &AppHandle) -> Result<Value, String> {
    // 1. Wait for React SPA & window.pensieveWorkspace in "main"
    let main_ready = eval_and_wait(
        app,
        "main",
        r#"(async () => {
          const deadline = Date.now() + 12000;
          let reactMounted = false;
          while (Date.now() < deadline) {
            const root = document.getElementById('root');
            if (
              root &&
              root.childElementCount > 0 &&
              !root.querySelector('noscript') &&
              document.querySelector('.desktop-workspace, .app-layout, .login-wrap') &&
              window.pensieveWorkspace
            ) {
              reactMounted = true;
              break;
            }
            await new Promise(r => setTimeout(r, 80));
          }
          const health = await fetch('/api/health').then(r => r.json());
          const me = await fetch('/api/me').then(r => r.json());
          const keys = window.pensieveWorkspace ? Object.keys(window.pensieveWorkspace).sort() : [];
          const icon0 = await window.pensieveWorkspace.getIconPreference();
          const iconLight = await window.pensieveWorkspace.setIconPreference('light');
          const iconAuto = await window.pensieveWorkspace.setIconPreference('auto');
          window.pensieveWorkspace.setTheme('dark', 'dark');
          await new Promise(r => setTimeout(r, 120));
          const iconAfterDark = await window.pensieveWorkspace.getIconPreference();
          const revealRes = await window.pensieveWorkspace.revealIconAsset('light');
          const upd = await window.pensieveWorkspace.getUpdateState();
          let receivedCmd = null;
          const unsubCmd = window.pensieveWorkspace.onCommand(c => { receivedCmd = c; });
          window.__pensieveSmokeCmd = () => { unsubCmd(); return receivedCmd; };
          const titlebarDragRegion = document.querySelector('.desktop-titlebar')?.getAttribute('data-tauri-drag-region') ?? null;
          window.pensieveWorkspace.openModelSettings();
          await window.__TAURI_INTERNALS__.invoke('desktop_smoke_report', {
            payload: {
              href: location.href,
              reactMounted,
              titlebarDragRegion,
              health,
              me,
              workspaceKeys: keys,
              icon0,
              iconLight,
              iconAuto,
              iconAfterDark,
              revealRes,
              upd,
            }
          });
        })().catch(err => window.__TAURI_INTERNALS__.invoke('desktop_smoke_report', { payload: { error: String(err) } }));"#,
        15,
    )
    .await?;
    if main_ready.get("reactMounted").and_then(Value::as_bool) != Some(true) {
        return Err(format!(
            "React SPA did not mount in main window: {main_ready}"
        ));
    }
    if main_ready.get("titlebarDragRegion").and_then(Value::as_str) != Some("deep") {
        return Err(format!(
            "Desktop titlebar missing data-tauri-drag-region=\"deep\": {main_ready}"
        ));
    }

    // Trigger a native menu command and check main received it
    handle_native_menu_event(app, "cmd_focus");
    tokio::time::sleep(Duration::from_millis(120)).await;
    let menu_cmd = eval_and_wait(
        app,
        "main",
        r#"(async () => {
          const cmd = typeof window.__pensieveSmokeCmd === 'function' ? window.__pensieveSmokeCmd() : null;
          await window.__TAURI_INTERNALS__.invoke('desktop_smoke_report', { payload: { cmd } });
        })();"#,
        5,
    )
    .await?;

    // 2. Verify "model-settings" subwindow opened, test connection, save to mock vault, close
    wait_for_window(app, MODEL_SETTINGS_WINDOW_LABEL, 5000).await?;
    let llm_url_json = serde_json::to_string(&validated_loopback_llm_url().unwrap_or_default())
        .unwrap_or_else(|_| "\"\"".to_owned());
    let model_script = format!(
        r#"(async () => {{
          const deadline = Date.now() + 8000;
          while (Date.now() < deadline) {{
            if (window.pensieveDesktop && document.getElementById('base-url') && window.pensieveProviderPresets) break;
            await new Promise(r => setTimeout(r, 60));
          }}
          const llmUrl = {llm_url_json};
          const initial = await window.pensieveDesktop.getModelConfig();
          const presetCount = window.pensieveProviderPresets ? window.pensieveProviderPresets.PROVIDER_PRESETS.length : 0;
          let testRes = null;
          let saveRes = null;
          if (llmUrl) {{
            const cfg = {{ baseUrl: llmUrl, model: 'mock-slow-sse', apiKey: 'smoke-secret-key-999' }};
            testRes = await window.pensieveDesktop.testModelConfig(cfg);
            saveRes = await window.pensieveDesktop.saveModelConfig(cfg);
          }}
          const afterSave = await window.pensieveDesktop.getModelConfig();
          await window.__TAURI_INTERNALS__.invoke('desktop_smoke_report', {{
            payload: {{
              title: document.title,
              pathname: location.pathname,
              presetCount,
              initial,
              testRes,
              saveRes,
              afterSave,
            }}
          }});
          await window.pensieveDesktop.closeModelSettings();
        }})().catch(err => window.__TAURI_INTERNALS__.invoke('desktop_smoke_report', {{ payload: {{ error: String(err) }} }}));"#
    );
    let model_report = eval_and_wait(app, MODEL_SETTINGS_WINDOW_LABEL, &model_script, 15).await?;
    wait_for_window_closed(app, MODEL_SETTINGS_WINDOW_LABEL, 5000).await?;

    // 3. Real incremental SSE streaming + AbortSignal preemption + EventSource in "main" WKWebView
    let sse_report = eval_and_wait(
        app,
        "main",
        r#"(async () => {
          const ensured = await fetch('/api/diaries/ensure', {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ diary_date: '2026-12-31' }),
          }).then(r => r.json());
          const diaryId = ensured.id;

          // A. Incremental streaming timing test
          const t0 = performance.now();
          const resp = await fetch('/api/thinking/stream', {
            method: 'POST',
            headers: { 'content-type': 'application/json', accept: 'text/event-stream' },
            body: JSON.stringify({
              diary_id: diaryId,
              body: '正在实机验证 Tauri v2 零缓冲逐 token SSE 思考图谱流式输出与实时抢占取消能力。',
              prev_body: '',
              current_graph: { nodes: [], edges: [] },
              seq: 1,
            }),
          });
          const reader = resp.body.getReader();
          const decoder = new TextDecoder('utf-8');
          const arrivals = [];
          let fullText = '';
          while (true) {
            const { done, value } = await reader.read();
            if (done) break;
            const text = decoder.decode(value, { stream: true });
            fullText += text;
            arrivals.push({ tMs: Math.round(performance.now() - t0), len: value.byteLength, preview: text.slice(0, 60) });
          }
          fullText += decoder.decode();
          const totalMs = Math.round(performance.now() - t0);

          // B. AbortSignal preemption test
          const ac = new AbortController();
          const abortT0 = performance.now();
          let abortErrorName = null;
          let abortChunkCount = 0;
          try {
            const resp2 = await fetch('/api/thinking/stream', {
              method: 'POST',
              headers: { 'content-type': 'application/json', accept: 'text/event-stream' },
              body: JSON.stringify({
                diary_id: diaryId,
                body: '第二轮输入触发流式思考图谱，然后在首个数据块到达后立刻通过 AbortSignal 抢占取消。',
                prev_body: '',
                current_graph: { nodes: [], edges: [] },
                seq: 2,
              }),
              signal: ac.signal,
            });
            const r2 = resp2.body.getReader();
            while (true) {
              const { done } = await r2.read();
              if (done) break;
              abortChunkCount += 1;
              if (abortChunkCount === 1) ac.abort();
            }
          } catch (err) {
            abortErrorName = err && err.name ? err.name : String(err);
          }
          const abortElapsedMs = Math.round(performance.now() - abortT0);

          // C. EventSource('/api/events') live open & close
          const esState = await new Promise((resolve) => {
            const es = new EventSource('/api/events', { withCredentials: true });
            const timer = setTimeout(() => { es.close(); resolve({ opened: false, readyState: es.readyState }); }, 4000);
            es.addEventListener('open', () => {
              clearTimeout(timer);
              const openState = es.readyState;
              es.close();
              resolve({ opened: true, openState, closedState: es.readyState });
            });
          });

          await window.__TAURI_INTERNALS__.invoke('desktop_smoke_report', {
            payload: {
              status: resp.status,
              contentType: resp.headers.get('content-type'),
              arrivals,
              totalMs,
              hasGraphOp: fullText.includes('event: graph_op'),
              hasDone: fullText.includes('event: done'),
              abortErrorName,
              abortChunkCount,
              abortElapsedMs,
              esState,
            }
          });
        })().catch(err => window.__TAURI_INTERNALS__.invoke('desktop_smoke_report', { payload: { error: String(err) } }));"#,
        20,
    )
    .await?;

    // 4. Open "setup" subwindow and verify first-run.html + getConfig()
    {
        let st = app.state::<DesktopAppState>();
        let (dark, theme_mode, tone) = resolve_workspace_theme_for_subwindow(app, &st);
        open_setup_window(app, None, dark, theme_mode.as_deref(), tone)?;
    }
    wait_for_window(app, SETUP_WINDOW_LABEL, 5000).await?;
    let setup_report = eval_and_wait(
        app,
        SETUP_WINDOW_LABEL,
        r#"(async () => {
          const deadline = Date.now() + 6000;
          while (Date.now() < deadline) {
            if (window.pensieveDesktop && document.getElementById('local')) break;
            await new Promise(r => setTimeout(r, 60));
          }
          const cfg = await window.pensieveDesktop.getConfig();
          await window.__TAURI_INTERNALS__.invoke('desktop_smoke_report', {
            payload: { title: document.title, pathname: location.pathname, cfg }
          });
        })().catch(err => window.__TAURI_INTERNALS__.invoke('desktop_smoke_report', { payload: { error: String(err) } }));"#,
        10,
    )
    .await?;
    if let Some(w) = app.get_webview_window(SETUP_WINDOW_LABEL) {
        let _ = w.close();
    }
    wait_for_window_closed(app, SETUP_WINDOW_LABEL, 5000).await?;

    // 5. Reopen model-settings (proving recycle after close), verify live theme sync while open, and clear vault
    handle_native_menu_event(app, "open_model_settings");
    wait_for_window(app, MODEL_SETTINGS_WINDOW_LABEL, 5000).await?;
    let _ = eval_and_wait(
        app,
        MODEL_SETTINGS_WINDOW_LABEL,
        r#"(async () => {
          const deadline = Date.now() + 5000;
          while (Date.now() < deadline) {
            if (window.pensieveDesktop && document.getElementById('base-url')) break;
            await new Promise(r => setTimeout(r, 50));
          }
          await window.__TAURI_INTERNALS__.invoke('desktop_smoke_report', { payload: { ready: true } });
        })();"#,
        8,
    )
    .await?;
    let _ = eval_and_wait(
        app,
        "main",
        r#"(async () => {
          const btn = document.querySelector('.theme-toggle');
          for (let i = 0; i < 4 && document.documentElement.dataset.theme !== 'light'; i++) {
            btn?.click();
            await new Promise(r => setTimeout(r, 120));
          }
          await window.__TAURI_INTERNALS__.invoke('desktop_smoke_report', {
            payload: { mainTheme: document.documentElement.dataset.theme || null }
          });
        })();"#,
        5,
    )
    .await?;
    let theme_light_sync = eval_and_wait(
        app,
        MODEL_SETTINGS_WINDOW_LABEL,
        r#"(async () => {
          const deadline = Date.now() + 2000;
          while (Date.now() < deadline && document.documentElement.dataset.theme !== 'light') {
            await new Promise(r => setTimeout(r, 40));
          }
          await window.__TAURI_INTERNALS__.invoke('desktop_smoke_report', {
            payload: { datasetTheme: document.documentElement.dataset.theme || null }
          });
        })();"#,
        5,
    )
    .await?;
    let _ = eval_and_wait(
        app,
        "main",
        r#"(async () => {
          const btn = document.querySelector('.theme-toggle');
          for (let i = 0; i < 4 && document.documentElement.dataset.theme !== 'dark'; i++) {
            btn?.click();
            await new Promise(r => setTimeout(r, 120));
          }
          await window.__TAURI_INTERNALS__.invoke('desktop_smoke_report', {
            payload: { mainTheme: document.documentElement.dataset.theme || null }
          });
        })();"#,
        5,
    )
    .await?;
    let clear_report = eval_and_wait(
        app,
        MODEL_SETTINGS_WINDOW_LABEL,
        r#"(async () => {
          const deadline = Date.now() + 6000;
          while (Date.now() < deadline) {
            if (window.pensieveDesktop && document.documentElement.dataset.theme === 'dark') break;
            await new Promise(r => setTimeout(r, 50));
          }
          const datasetThemeAfterDark = document.documentElement.dataset.theme || null;
          const cleared = await window.pensieveDesktop.clearModelConfig();
          const afterClear = await window.pensieveDesktop.getModelConfig();
          await window.__TAURI_INTERNALS__.invoke('desktop_smoke_report', {
            payload: { datasetThemeAfterDark, cleared, afterClear }
          });
          await window.pensieveDesktop.closeModelSettings();
        })().catch(err => window.__TAURI_INTERNALS__.invoke('desktop_smoke_report', { payload: { error: String(err) } }));"#,
        10,
    )
    .await?;
    wait_for_window_closed(app, MODEL_SETTINGS_WINDOW_LABEL, 5000).await?;

    // 6. Narrow window (720x800 <= 760px) topbar zero-occlusion + focus mode + export duplicate save + lastDiary
    if let Some(main_win) = app.get_webview_window("main") {
        let _ = main_win.set_size(tauri::LogicalSize::new(720.0, 800.0));
        tokio::time::sleep(Duration::from_millis(180)).await;
    }
    let narrow_and_export = eval_and_wait(
        app,
        "main",
        r#"(async () => {
          const header = document.querySelector('.desktop-titlebar');
          const headerRect = header ? header.getBoundingClientRect() : null;
          const buttons = Array.from(document.querySelectorAll('.desktop-titlebar button'))
            .filter((b) => {
              const r = b.getBoundingClientRect();
              return r.width > 0 && r.height > 0;
            });
          const occluded = [];
          for (const b of buttons) {
            const r = b.getBoundingClientRect();
            const cx = r.left + r.width / 2;
            const cy = r.top + r.height / 2;
            const hit = document.elementFromPoint(cx, cy);
            const okHit = Boolean(hit && (hit === b || b.contains(hit)));
            const inBounds = headerRect ? (r.left >= headerRect.left - 1 && r.right <= headerRect.right + 1) : true;
            if (!okHit || !inBounds) {
              occluded.push({
                label: b.getAttribute('aria-label') || b.textContent?.trim() || '',
                okHit,
                inBounds,
                rect: { left: Math.round(r.left), right: Math.round(r.right), w: Math.round(r.width) },
              });
            }
          }
          const hOverflow = Math.max(0, document.documentElement.scrollWidth - window.innerWidth);
          const isFs = await window.pensieveWorkspace.isFullscreen();
          const b64 = btoa('# D11 Desktop Export Test\n');
          const save1 = await window.pensieveWorkspace.saveFile({ filename: 'd11-export.md', contentBase64: b64 });
          const save2 = await window.pensieveWorkspace.saveFile({ filename: 'd11-export.md', contentBase64: b64 });
          // Test export popover cancel via Escape if present on page
          let exportCancelOk = true;
          const expBtn = Array.from(document.querySelectorAll('button')).find((b) => (b.textContent || '').includes('导入/导出'));
          if (expBtn) {
            expBtn.click();
            await new Promise(r => setTimeout(r, 150));
            const openBefore = Boolean(document.querySelector('[data-testid="board-io-popover"]'));
            document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
            await new Promise(r => setTimeout(r, 150));
            const openAfter = Boolean(document.querySelector('[data-testid="board-io-popover"]'));
            exportCancelOk = openBefore && !openAfter;
          }
          window.pensieveWorkspace.setLastDiary('write?date=2026-12-31');
          await new Promise(r => setTimeout(r, 120));
          await window.__TAURI_INTERNALS__.invoke('desktop_smoke_report', {
            payload: {
              viewportWidth: window.innerWidth,
              topbarButtonCount: buttons.length,
              occluded,
              hOverflow,
              isFs,
              save1,
              save2,
              exportCancelOk,
            }
          });
        })().catch(err => window.__TAURI_INTERNALS__.invoke('desktop_smoke_report', { payload: { error: String(err) } }));"#,
        10,
    )
    .await?;

    // Restore normal size and verify macOS Cmd+W hide -> Reopen restore
    let mut hide_reopen_ok = false;
    if let Some(main_win) = app.get_webview_window("main") {
        let _ = main_win.set_size(tauri::LogicalSize::new(1180.0, 800.0));
        let _ = main_win.hide();
        tokio::time::sleep(Duration::from_millis(120)).await;
        let hidden = !main_win.is_visible().unwrap_or(true);
        let _ = create_or_show_main_window(app, false);
        tokio::time::sleep(Duration::from_millis(120)).await;
        let visible_again = main_win.is_visible().unwrap_or(false);
        hide_reopen_ok = hidden && visible_again;
    }

    // Reopen setup subwindow a second time to verify repeated open/close lifecycle
    {
        let st = app.state::<DesktopAppState>();
        let (dark, theme_mode, tone) = resolve_workspace_theme_for_subwindow(app, &st);
        open_setup_window(app, None, dark, theme_mode.as_deref(), tone)?;
    }
    wait_for_window(app, SETUP_WINDOW_LABEL, 5000).await?;
    if let Some(w) = app.get_webview_window(SETUP_WINDOW_LABEL) {
        let _ = w.close();
    }
    wait_for_window_closed(app, SETUP_WINDOW_LABEL, 5000).await?;

    tokio::time::sleep(Duration::from_millis(100)).await;
    let st = app.state::<DesktopAppState>();
    let active_sse_after = st.sse_streams.active_count();

    Ok(json!({
        "ok": true,
        "main": main_ready,
        "menu_cmd": menu_cmd,
        "model_settings": model_report,
        "sse": sse_report,
        "setup": setup_report,
        "theme_light_sync": theme_light_sync,
        "clear": clear_report,
        "narrow_and_export": narrow_and_export,
        "hide_reopen_ok": hide_reopen_ok,
        "active_sse_after": active_sse_after,
    }))
}
