//! Native Tauri v2 desktop application bootstrap & managed state wiring.
//!
//! Delegates IPC commands to [`crate::tauri_commands`], native menus to [`crate::tauri_menu`],
//! subwindows to [`crate::subwindows`], and streaming SSE to [`crate::sse_bridge`].

use std::collections::{HashMap, HashSet};
use std::env;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::json;
use tauri::webview::{DownloadEvent, NewWindowResponse};
use tauri::{
    AppHandle, Emitter, Manager, PhysicalPosition, PhysicalSize, RunEvent, Theme, WebviewUrl,
    WebviewWindow, WebviewWindowBuilder, WindowEvent,
};

use crate::headless::default_frontend_dist;
use crate::init_scripts::MAIN_WORKSPACE_INIT_SCRIPT;
use crate::keychain_config::{
    load_validated_model_config, resolve_user_data_dir, CredentialVault, FileMockVault,
    InMemoryVault, OsKeyringVault,
};
use crate::policy::{normalize_server_url, platform_local_workspace_url, same_app_url};
use crate::protocol_bridge::{DesktopBridgeConfig, DesktopBridgeRuntime};
use crate::sse_bridge::SseStreamRegistry;
use crate::subwindows::{
    apply_icon_tone_to_all_windows, open_external_url, resolve_native_window_theme,
    validate_external_url,
};
use crate::tauri_commands::{
    allocate_unique_download_path, is_active_workspace_local, resolve_download_dir,
};
use crate::tauri_menu::{build_native_menu, handle_native_menu_event};
use crate::tauri_smoke::{is_smoke_mode_enabled, spawn_smoke_runner, SmokeSyncState};
use crate::tauri_updates::{spawn_startup_update_check, DesktopUpdateTracker};
use crate::window_state::{
    normalize_last_diary_path, restore_window_bounds_from_json, DesktopConnectionConfig,
    DisplayWorkArea, IconPreference, WindowBounds, WorkspaceState,
};

const BOUNDS_SAVE_DEBOUNCE_MS: u64 = 300;

/// Shared managed state for the running Tauri v2 desktop application.
pub struct DesktopAppState {
    pub user_data_dir: PathBuf,
    pub runtime: Arc<DesktopBridgeRuntime>,
    pub vault: Arc<dyn CredentialVault>,
    pub workspace_state: Mutex<WorkspaceState>,
    pub active_workspace_url: Arc<Mutex<String>>,
    pub sse_streams: Arc<SseStreamRegistry>,
    pub(crate) update_tracker: Mutex<DesktopUpdateTracker>,
    pub(crate) is_quitting: AtomicBool,
    pub(crate) is_switching_workspace: AtomicBool,
    pub(crate) last_fullscreen: AtomicBool,
    bounds_save_abort: Mutex<Option<tauri::async_runtime::JoinHandle<()>>>,
}

/// Checks whether an in-app WebView navigation to `target_url` stays within the active workspace origin boundary.
#[must_use]
pub fn should_allow_navigation(target_url: &str, active_workspace_url: &Mutex<String>) -> bool {
    let active_base = active_workspace_url
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .clone();
    same_app_url(target_url, &active_base)
}

/// Checks whether a WebView download request originates from the active workspace or an in-memory blob/data URL.
#[must_use]
pub fn should_allow_download_url(target_url: &str, active_workspace_url: &Mutex<String>) -> bool {
    let trimmed = target_url.trim();
    let lower = trimmed.to_ascii_lowercase();
    if lower.starts_with("blob:") || lower.starts_with("data:") {
        return true;
    }
    should_allow_navigation(trimmed, active_workspace_url)
}

/// Converts OS physical window/monitor bounds into logical pixels using `scale_factor`.
#[must_use]
pub fn physical_bounds_to_logical(
    pos: (i32, i32),
    size: (u32, u32),
    scale_factor: f64,
) -> WindowBounds {
    let scale = if scale_factor.is_finite() && scale_factor > 0.0 {
        scale_factor
    } else {
        1.0
    };
    let logical_pos = PhysicalPosition::new(pos.0, pos.1).to_logical::<i32>(scale);
    let logical_size = PhysicalSize::new(size.0, size.1).to_logical::<u32>(scale);
    WindowBounds {
        x: logical_pos.x,
        y: logical_pos.y,
        width: logical_size.width.max(1),
        height: logical_size.height.max(1),
    }
}

impl DesktopAppState {
    #[must_use]
    pub fn config_path(&self) -> PathBuf {
        if let Ok(explicit) = env::var("PENSIEVE_CONFIG_PATH") {
            let trimmed = explicit.trim();
            if !trimmed.is_empty() {
                return PathBuf::from(trimmed);
            }
        }
        self.user_data_dir.join("pensieve-config.json")
    }

    #[must_use]
    pub fn workspace_state_path(&self) -> PathBuf {
        self.user_data_dir.join("desktop-state.json")
    }

    #[must_use]
    pub fn model_config_path(&self) -> PathBuf {
        self.user_data_dir.join("model-config.json")
    }

    pub(crate) fn schedule_workspace_state_save(&self, app: &AppHandle, immediate: bool) {
        if let Some(prev) = self
            .bounds_save_abort
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .take()
        {
            prev.abort();
        }
        if immediate {
            let ws = self
                .workspace_state
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .clone();
            let _ = ws.save(&self.workspace_state_path());
            return;
        }
        let handle = app.clone();
        let join = tauri::async_runtime::spawn(async move {
            tokio::time::sleep(Duration::from_millis(BOUNDS_SAVE_DEBOUNCE_MS)).await;
            let st = handle.state::<DesktopAppState>();
            let ws = st
                .workspace_state
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .clone();
            let _ = ws.save(&st.workspace_state_path());
        });
        *self
            .bounds_save_abort
            .lock()
            .unwrap_or_else(|e| e.into_inner()) = Some(join);
    }
}

fn select_runtime_vault(vault_file: Option<PathBuf>) -> Arc<dyn CredentialVault> {
    if let Some(file) = vault_file {
        return Arc::new(FileMockVault::new(file));
    }
    if env::var("PENSIEVE_MOCK_KEYCHAIN")
        .ok()
        .is_some_and(|v| v.trim() == "1")
    {
        return Arc::new(InMemoryVault::new());
    }
    Arc::new(OsKeyringVault::default())
}

fn collect_monitor_work_areas(app: &AppHandle) -> Vec<DisplayWorkArea> {
    let Ok(monitors) = app.available_monitors() else {
        return Vec::new();
    };
    monitors
        .into_iter()
        .map(|m| {
            let pos = m.position();
            let size = m.size();
            let work_area =
                physical_bounds_to_logical((pos.x, pos.y), (size.width, size.height), m.scale_factor());
            DisplayWorkArea { work_area }
        })
        .collect()
}

fn record_main_window_bounds(app: &AppHandle, win: &WebviewWindow, immediate: bool) {
    let minimized = win.is_minimized().unwrap_or(false);
    let fullscreen = win.is_fullscreen().unwrap_or(false);
    if minimized || fullscreen {
        return;
    }
    let maximized = win.is_maximized().unwrap_or(false);
    let st = app.state::<DesktopAppState>();
    {
        let mut ws = st.workspace_state.lock().unwrap_or_else(|e| e.into_inner());
        ws.maximized = Some(maximized);
        if !maximized {
            if let (Ok(pos), Ok(size)) = (win.outer_position(), win.inner_size()) {
                let scale = win.scale_factor().unwrap_or(1.0);
                let logical =
                    physical_bounds_to_logical((pos.x, pos.y), (size.width, size.height), scale);
                ws.bounds = Some(json!({
                    "x": logical.x,
                    "y": logical.y,
                    "width": logical.width,
                    "height": logical.height,
                }));
            }
        }
    }
    st.schedule_workspace_state_save(app, immediate);
}

fn handle_external_or_same_origin(
    url_str: &str,
    active_workspace_url: &Mutex<String>,
) -> bool {
    if should_allow_navigation(url_str, active_workspace_url) {
        return true;
    }
    if let Some(safe_ext) = validate_external_url(url_str) {
        let _ = open_external_url(&safe_ext);
    }
    false
}

/// Ensures the primary `"main"` WebviewWindow exists, is visible, and is focused.
/// Used on initial boot, macOS Dock reopen (`RunEvent::Reopen`), menu navigation recovery,
/// and local <-> remote workspace switches.
pub(crate) fn create_or_show_main_window(
    app: &AppHandle,
    force_recreate: bool,
) -> Result<(), String> {
    if !force_recreate {
        if let Some(existing) = app.get_webview_window("main") {
            let _ = existing.unminimize();
            let _ = existing.show();
            let _ = existing.set_focus();
            return Ok(());
        }
    }

    let state = app.state::<DesktopAppState>();
    let conn_cfg = DesktopConnectionConfig::load(&state.config_path());
    let (saved_bounds, maximized, last_diary, saved_theme, saved_theme_mode) = {
        let ws = state
            .workspace_state
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        (
            ws.bounds.clone(),
            ws.maximized == Some(true),
            ws.last_diary.clone(),
            ws.theme.clone(),
            ws.theme_mode.clone(),
        )
    };

    let displays = collect_monitor_work_areas(app);
    let bounds = restore_window_bounds_from_json(saved_bounds.as_ref(), &displays);

    let (webview_url, title, active_base, is_local_launch) =
        if conn_cfg.mode == "remote" && !conn_cfg.server_url.is_empty() {
            let normalized_remote = normalize_server_url(&conn_cfg.server_url)
                .unwrap_or_else(|_| conn_cfg.server_url.clone());
            let parsed = normalized_remote
                .parse()
                .map_err(|e| format!("远程工作区地址无效: {e}"))?;
            (
                WebviewUrl::External(parsed),
                "Pensieve · 服务器数据",
                normalized_remote,
                false,
            )
        } else {
            let local_base = platform_local_workspace_url();
            let entry_url = match last_diary.as_deref().and_then(normalize_last_diary_path) {
                Some(rel) => format!("{local_base}{rel}"),
                None => local_base.to_owned(),
            };
            let parsed = entry_url
                .parse()
                .map_err(|e| format!("本地工作区地址无效: {e}"))?;
            (
                WebviewUrl::CustomProtocol(parsed),
                "Pensieve · 本机数据",
                local_base.to_owned(),
                true,
            )
        };

    {
        let mut active_guard = state
            .active_workspace_url
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        *active_guard = active_base;
    }

    let nav_active_base = Arc::clone(&state.active_workspace_url);
    let new_win_active_base = Arc::clone(&state.active_workspace_url);
    let new_win_handle = app.clone();
    let dl_active_base = Arc::clone(&state.active_workspace_url);
    let dl_handle = app.clone();
    let dl_destinations: Arc<Mutex<HashMap<String, PathBuf>>> =
        Arc::new(Mutex::new(HashMap::new()));

    let win_builder = WebviewWindowBuilder::new(app, "main", webview_url)
        .initialization_script(MAIN_WORKSPACE_INIT_SCRIPT)
        .disable_drag_drop_handler()
        .on_navigation(move |url| handle_external_or_same_origin(url.as_str(), &nav_active_base))
        .on_new_window(move |url, _features| {
            let url_str = url.as_str();
            if should_allow_navigation(url_str, &new_win_active_base) {
                if let Some(w) = new_win_handle.get_webview_window("main") {
                    let _ = w.navigate(url);
                }
            } else if let Some(safe_ext) = validate_external_url(url_str) {
                let _ = open_external_url(&safe_ext);
            }
            NewWindowResponse::Deny
        })
        .on_download(move |_webview, event| match event {
            DownloadEvent::Requested { url, destination } => {
                let url_str = url.as_str().to_owned();
                if !should_allow_download_url(&url_str, &dl_active_base) {
                    return false;
                }
                let st = dl_handle.state::<DesktopAppState>();
                let dl_dir = resolve_download_dir(&dl_handle, &st);
                let suggested = destination
                    .file_name()
                    .and_then(|s| s.to_str())
                    .unwrap_or("pensieve-export.bin");
                let chosen = allocate_unique_download_path(&dl_dir, suggested);
                *destination = chosen.clone();
                dl_destinations
                    .lock()
                    .unwrap_or_else(|e| e.into_inner())
                    .insert(url_str, chosen);
                true
            }
            DownloadEvent::Finished { url, path, success } => {
                let recorded = dl_destinations
                    .lock()
                    .unwrap_or_else(|e| e.into_inner())
                    .remove(url.as_str());
                let resolved_path = path.or(recorded);
                let filename = resolved_path
                    .as_ref()
                    .and_then(|p| p.file_name())
                    .and_then(|s| s.to_str())
                    .map(str::to_owned);
                let st = dl_handle.state::<DesktopAppState>();
                if is_active_workspace_local(&st) {
                    let _ = dl_handle.emit_to(
                        "main",
                        "pensieve:download-finished",
                        json!({
                            "ok": success,
                            "path": resolved_path.map(|p| p.display().to_string()),
                            "filename": filename,
                        }),
                    );
                }
                true
            }
            _ => true,
        })
        .title(title)
        .position(f64::from(bounds.x), f64::from(bounds.y))
        .inner_size(f64::from(bounds.width), f64::from(bounds.height))
        .min_inner_size(
            f64::from(bounds.width.min(620)),
            f64::from(bounds.height.min(480)),
        )
        .theme(resolve_native_window_theme(
            saved_theme.as_deref(),
            saved_theme_mode.as_deref(),
        ))
        .maximized(maximized);

    #[cfg(target_os = "macos")]
    let win_builder = if is_local_launch {
        win_builder
            .title_bar_style(tauri::TitleBarStyle::Overlay)
            .hidden_title(true)
            .traffic_light_position(tauri::LogicalPosition::new(14.0, 22.0))
    } else {
        win_builder
    };
    #[cfg(not(target_os = "macos"))]
    let _ = is_local_launch;

    let win = win_builder
        .build()
        .map_err(|e| format!("无法创建主工作区窗口: {e}"))?;

    let initial_fs = win.is_fullscreen().unwrap_or(false);
    state.last_fullscreen.store(initial_fs, Ordering::SeqCst);

    let save_handle = app.clone();
    win.on_window_event(move |ev| match ev {
        WindowEvent::Moved(_) | WindowEvent::Resized(_) => {
            if let Some(w) = save_handle.get_webview_window("main") {
                let st = save_handle.state::<DesktopAppState>();
                let is_fs = w.is_fullscreen().unwrap_or(false);
                if st.last_fullscreen.swap(is_fs, Ordering::SeqCst) != is_fs
                    && is_active_workspace_local(&st)
                {
                    let _ = save_handle.emit_to("main", "pensieve:fullscreen-changed", is_fs);
                }
                record_main_window_bounds(&save_handle, &w, false);
            }
        }
        WindowEvent::CloseRequested { api, .. } => {
            let st = save_handle.state::<DesktopAppState>();
            if let Some(w) = save_handle.get_webview_window("main") {
                record_main_window_bounds(&save_handle, &w, true);
                #[cfg(target_os = "macos")]
                if !st.is_quitting.load(Ordering::SeqCst) && !is_smoke_mode_enabled() {
                    api.prevent_close();
                    let _ = w.hide();
                }
                #[cfg(not(target_os = "macos"))]
                let _ = (api, st);
            }
        }
        WindowEvent::ThemeChanged(next_theme) => {
            let st = save_handle.state::<DesktopAppState>();
            let system_dark = *next_theme == Theme::Dark;
            let maybe_icon = {
                let ws = st.workspace_state.lock().unwrap_or_else(|e| e.into_inner());
                (ws.normalized_icon_preference() == IconPreference::Auto)
                    .then(|| ws.public_icon_state(system_dark))
            };
            if let Some(icon_state) = maybe_icon {
                apply_icon_tone_to_all_windows(&save_handle, icon_state.resolved);
                if is_active_workspace_local(&st) {
                    let _ = save_handle.emit_to("main", "pensieve:icon-preference", icon_state);
                }
            }
        }
        _ => {}
    });

    let resolved_initial_icon = {
        let system_dark = win.theme().ok().is_some_and(|t| t == Theme::Dark);
        state
            .workspace_state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .public_icon_state(system_dark)
            .resolved
    };
    apply_icon_tone_to_all_windows(app, resolved_initial_icon);
    let _ = win.set_focus();
    Ok(())
}

fn spawn_graceful_signal_handler(handle: AppHandle) {
    #[cfg(unix)]
    tauri::async_runtime::spawn(async move {
        use tokio::signal::unix::{signal, SignalKind};
        let mut sigterm = signal(SignalKind::terminate()).ok();
        let mut sigint = signal(SignalKind::interrupt()).ok();
        match (sigterm.as_mut(), sigint.as_mut()) {
            (Some(t), Some(i)) => {
                tokio::select! {
                    _ = t.recv() => {}
                    _ = i.recv() => {}
                }
                handle
                    .state::<DesktopAppState>()
                    .is_quitting
                    .store(true, Ordering::SeqCst);
                handle.exit(0);
            }
            (Some(t), None) => {
                let _ = t.recv().await;
                handle
                    .state::<DesktopAppState>()
                    .is_quitting
                    .store(true, Ordering::SeqCst);
                handle.exit(0);
            }
            (None, Some(i)) => {
                let _ = i.recv().await;
                handle
                    .state::<DesktopAppState>()
                    .is_quitting
                    .store(true, Ordering::SeqCst);
                handle.exit(0);
            }
            (None, None) => {}
        }
    });
    #[cfg(not(unix))]
    let _ = handle;
}

/// Boots the full native Tauri v2 desktop application.
pub fn run_tauri_app(
    user_data_override: Option<PathBuf>,
    frontend_dist_override: Option<PathBuf>,
    vault_file_override: Option<PathBuf>,
) -> anyhow::Result<()> {
    let user_data_dir = resolve_user_data_dir(user_data_override.as_deref());
    let frontend_dist = frontend_dist_override.or_else(default_frontend_dist);
    let vault = select_runtime_vault(vault_file_override);

    let model_cfg_path = user_data_dir.join("model-config.json");
    let loaded_model = load_validated_model_config(&model_cfg_path, vault.as_ref())
        .ok()
        .flatten();

    let mut bridge_cfg = DesktopBridgeConfig::new(user_data_dir.clone(), frontend_dist);
    bridge_cfg.model_config = loaded_model;

    let runtime = tauri::async_runtime::block_on(DesktopBridgeRuntime::start(bridge_cfg))?;
    let ws_state = WorkspaceState::load(&user_data_dir.join("desktop-state.json"));
    let sse_streams = Arc::new(SseStreamRegistry::new());
    let runtime_for_protocol = Arc::clone(&runtime);
    let runtime_for_exit = Arc::clone(&runtime);
    let sse_for_exit = Arc::clone(&sse_streams);

    let app_state = DesktopAppState {
        user_data_dir,
        runtime,
        vault,
        workspace_state: Mutex::new(ws_state),
        active_workspace_url: Arc::new(Mutex::new(platform_local_workspace_url().to_owned())),
        sse_streams,
        update_tracker: Mutex::new(DesktopUpdateTracker::default()),
        is_quitting: AtomicBool::new(false),
        is_switching_workspace: AtomicBool::new(false),
        last_fullscreen: AtomicBool::new(false),
        bounds_save_abort: Mutex::new(None),
    };

    let app = tauri::Builder::default()
        .plugin(tauri_plugin_updater::Builder::new().build())
        .manage(app_state)
        .manage(SmokeSyncState::new())
        .register_asynchronous_uri_scheme_protocol("pensieve", move |_ctx, request, responder| {
            let rt = Arc::clone(&runtime_for_protocol);
            tauri::async_runtime::spawn(async move {
                let response = rt.handle_uri_scheme_request(request).await;
                responder.respond(response);
            });
        })
        .invoke_handler(tauri::generate_handler![
            crate::tauri_commands::desktop_sse_stream,
            crate::tauri_commands::desktop_sse_abort,
            crate::tauri_commands::desktop_set_theme,
            crate::tauri_commands::desktop_set_last_diary,
            crate::tauri_commands::desktop_open_external,
            crate::tauri_commands::desktop_save_file,
            crate::tauri_commands::desktop_reveal_file,
            crate::tauri_commands::desktop_is_fullscreen,
            crate::tauri_commands::desktop_close_setup,
            crate::tauri_commands::desktop_get_config,
            crate::tauri_commands::desktop_switch_workspace,
            crate::tauri_commands::desktop_get_model_config,
            crate::tauri_commands::desktop_save_model_config,
            crate::tauri_commands::desktop_test_model_config,
            crate::tauri_commands::desktop_clear_model_config,
            crate::tauri_commands::desktop_close_model_settings,
            crate::tauri_commands::desktop_restart,
            crate::tauri_commands::desktop_inspect_legacy_upgrade,
            crate::tauri_commands::desktop_open_model_settings,
            crate::tauri_commands::desktop_get_icon_preference,
            crate::tauri_commands::desktop_set_icon_preference,
            crate::tauri_commands::desktop_reveal_icon_asset,
            crate::tauri_updates::desktop_get_update_state,
            crate::tauri_updates::desktop_check_updates,
            crate::tauri_updates::desktop_apply_update,
            crate::tauri_smoke::desktop_smoke_report,
        ])
        .setup(|app| {
            let handle = app.handle().clone();
            let state = app.state::<DesktopAppState>();

            let asset_handle = handle.clone();
            let embedded_keys: HashSet<String> = asset_handle
                .asset_resolver()
                .iter()
                .map(|(key, _)| key.trim_start_matches('/').to_owned())
                .collect();
            state
                .runtime
                .set_embedded_asset_resolver(Arc::new(move |rel_path| {
                    let normalized = rel_path.trim_start_matches('/');
                    if !embedded_keys.is_empty() && !embedded_keys.contains(normalized) {
                        return None;
                    }
                    asset_handle
                        .asset_resolver()
                        .get(normalized.to_owned())
                        .map(|asset| (asset.bytes, asset.mime_type))
                }));

            let initial_icon_pref = state
                .workspace_state
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .normalized_icon_preference();
            if let Ok(menu) = build_native_menu(&handle, initial_icon_pref) {
                let _ = app.set_menu(menu);
            }
            app.on_menu_event(|app_handle, event| {
                handle_native_menu_event(app_handle, event.id().as_ref());
            });

            create_or_show_main_window(&handle, false)
                .map_err(|e| -> Box<dyn std::error::Error> { e.into() })?;

            if is_active_workspace_local(&state) && !is_smoke_mode_enabled() {
                spawn_startup_update_check(handle.clone());
            }

            spawn_graceful_signal_handler(handle.clone());
            spawn_smoke_runner(handle);
            Ok(())
        })
        .build(tauri::generate_context!())?;

    app.run(move |app_handle, event| match event {
        RunEvent::ExitRequested { .. } => {
            app_handle
                .state::<DesktopAppState>()
                .is_quitting
                .store(true, Ordering::SeqCst);
        }
        #[cfg(target_os = "macos")]
        RunEvent::Reopen {
            has_visible_windows,
            ..
        } => {
            if !has_visible_windows {
                let _ = create_or_show_main_window(app_handle, false);
            } else if let Some(main_win) = app_handle.get_webview_window("main") {
                if !main_win.is_visible().unwrap_or(true) {
                    let _ = create_or_show_main_window(app_handle, false);
                }
            }
        }
        RunEvent::Exit => {
            app_handle
                .state::<DesktopAppState>()
                .is_quitting
                .store(true, Ordering::SeqCst);
            sse_for_exit.cancel_all();
            tauri::async_runtime::block_on(runtime_for_exit.shutdown());
        }
        _ => {}
    });

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::policy::local_workspace_url_for_os;
    use crate::subwindows::validate_external_url;
    use crate::tauri_commands::{allocate_unique_download_path, sanitize_download_filename};

    #[test]
    fn on_navigation_gate_confines_local_and_remote_workspaces() {
        let active = Mutex::new(local_workspace_url_for_os(true).to_owned());
        assert_eq!(*active.lock().expect("lock"), "pensieve://localhost/");
        assert!(should_allow_navigation(
            "pensieve://localhost/write",
            &active
        ));
        assert!(should_allow_navigation(
            "http://pensieve.localhost/write?date=2026-12-30",
            &active
        ));
        assert!(should_allow_navigation("pensieve://app/write", &active));
        assert!(!should_allow_navigation(
            "https://evil.example/phish",
            &active
        ));
        assert!(!should_allow_navigation(
            "http://pensieve.app/write",
            &active
        ));
        assert!(!should_allow_navigation("file:///etc/passwd", &active));

        *active.lock().expect("lock") = "https://pensieve.example.com/app/".to_owned();
        assert!(should_allow_navigation(
            "https://pensieve.example.com/app/write",
            &active
        ));
        assert!(!should_allow_navigation(
            "pensieve://app/api/backup",
            &active
        ));
        assert!(!should_allow_navigation(
            "pensieve://localhost/api/backup",
            &active
        ));
        assert!(!should_allow_navigation(
            "http://pensieve.localhost/api/backup",
            &active
        ));
        assert!(!should_allow_navigation("https://evil.example/", &active));
    }

    #[test]
    fn default_capability_allows_overlay_titlebar_window_dragging() {
        let raw = include_str!("../capabilities/default.json");
        let parsed: serde_json::Value = serde_json::from_str(raw).expect("valid default.json");
        let perms = parsed
            .get("permissions")
            .and_then(serde_json::Value::as_array)
            .expect("permissions array");
        assert!(
            perms
                .iter()
                .any(|p| p.as_str() == Some("core:window:allow-start-dragging")),
            "overlay titlebar requires core:window:allow-start-dragging"
        );
    }

    #[test]
    fn converts_retina_physical_bounds_to_logical_without_2x_blowup() {
        // 2x Retina display: 2360x1600 physical pixels at (400, 200) -> 1180x800 logical at (200, 100)
        assert_eq!(
            physical_bounds_to_logical((400, 200), (2360, 1600), 2.0),
            WindowBounds {
                x: 200,
                y: 100,
                width: 1180,
                height: 800,
            }
        );
        // Negative X secondary 2x Retina monitor
        assert_eq!(
            physical_bounds_to_logical((-3840, 0), (3840, 2160), 2.0),
            WindowBounds {
                x: -1920,
                y: 0,
                width: 1920,
                height: 1080,
            }
        );
        // Non-positive or NaN scale factor falls back safely to 1.0
        assert_eq!(
            physical_bounds_to_logical((100, 80), (1180, 800), 0.0),
            WindowBounds {
                x: 100,
                y: 80,
                width: 1180,
                height: 800,
            }
        );
    }

    #[test]
    fn download_allowlist_and_filename_sanitization_guard_against_traversal() {
        let active = Mutex::new("pensieve://app/".to_owned());
        assert!(should_allow_download_url(
            "blob:pensieve://app/550e8400-e29b-41d4-a716-446655440000",
            &active
        ));
        assert!(should_allow_download_url("pensieve://app/api/backup", &active));
        assert!(!should_allow_download_url(
            "https://evil.example/payload.dmg",
            &active
        ));

        assert_eq!(sanitize_download_filename("../../etc/passwd"), "passwd");
        assert_eq!(sanitize_download_filename("..."), "pensieve-export.bin");
        assert_eq!(
            sanitize_download_filename("思考画板:2027/01.md"),
            "01.md"
        );
        assert_eq!(
            sanitize_download_filename("Pensieve-Backup.json"),
            "Pensieve-Backup.json"
        );

        let dir = tempfile::tempdir().expect("tempdir");
        let p1 = allocate_unique_download_path(dir.path(), "board.md");
        assert_eq!(p1, dir.path().join("board.md"));
        std::fs::write(&p1, b"first").expect("write");
        let p2 = allocate_unique_download_path(dir.path(), "board.md");
        assert_eq!(p2, dir.path().join("board (1).md"));

        assert_eq!(
            validate_external_url("https://github.com/WhinoDo/pensieve").as_deref(),
            Some("https://github.com/WhinoDo/pensieve")
        );
        assert_eq!(
            validate_external_url("mailto:hi@example.com").as_deref(),
            Some("mailto:hi@example.com")
        );
        assert!(validate_external_url("javascript:alert(1)").is_none());
        assert!(validate_external_url("https://user:pass@example.com").is_none());
    }
}
