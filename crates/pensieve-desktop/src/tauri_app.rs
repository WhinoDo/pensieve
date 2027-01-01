//! Native Tauri v2 desktop application bootstrap & managed state wiring.
//!
//! Delegates IPC commands to [`crate::tauri_commands`], native menus to [`crate::tauri_menu`],
//! subwindows to [`crate::subwindows`], and streaming SSE to [`crate::sse_bridge`].

use std::env;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};

use serde_json::json;
use tauri::{
    AppHandle, Emitter, Manager, PhysicalPosition, PhysicalSize, RunEvent, Theme, WebviewUrl,
    WebviewWindowBuilder, WindowEvent,
};

use crate::headless::default_frontend_dist;
use crate::init_scripts::MAIN_WORKSPACE_INIT_SCRIPT;
use crate::keychain_config::{
    inspect_legacy_upgrade, load_validated_model_config, resolve_user_data_dir, CredentialVault,
    FileMockVault, InMemoryVault, OsKeyringVault,
};
use crate::policy::{normalize_server_url, platform_local_workspace_url, same_app_url};
use crate::protocol_bridge::{DesktopBridgeConfig, DesktopBridgeRuntime};
use crate::sse_bridge::SseStreamRegistry;
use crate::subwindows::{apply_icon_tone_to_all_windows, open_model_settings_window};
use crate::tauri_commands::is_active_workspace_local;
use crate::tauri_menu::{build_native_menu, handle_native_menu_event};
use crate::tauri_smoke::{is_smoke_mode_enabled, spawn_smoke_runner, SmokeSyncState};
use crate::tauri_updates::{spawn_startup_update_check, DesktopUpdateTracker};
use crate::window_state::{
    normalize_last_diary_path, restore_window_bounds_from_json, DesktopConnectionConfig,
    DisplayWorkArea, IconPreference, WindowBounds, WorkspaceState,
};

/// Shared managed state for the running Tauri v2 desktop application.
pub struct DesktopAppState {
    pub user_data_dir: PathBuf,
    pub runtime: Arc<DesktopBridgeRuntime>,
    pub vault: Arc<dyn CredentialVault>,
    pub workspace_state: Mutex<WorkspaceState>,
    pub active_workspace_url: Arc<Mutex<String>>,
    pub sse_streams: Arc<SseStreamRegistry>,
    pub(crate) update_tracker: Mutex<DesktopUpdateTracker>,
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
            DisplayWorkArea {
                work_area: WindowBounds {
                    x: pos.x,
                    y: pos.y,
                    width: size.width,
                    height: size.height,
                },
            }
        })
        .collect()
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
                handle.exit(0);
            }
            (Some(t), None) => {
                let _ = t.recv().await;
                handle.exit(0);
            }
            (None, Some(i)) => {
                let _ = i.recv().await;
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
            state
                .runtime
                .set_embedded_asset_resolver(Arc::new(move |rel_path| {
                    asset_handle
                        .asset_resolver()
                        .get(rel_path.to_owned())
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

            let conn_cfg = DesktopConnectionConfig::load(&state.config_path());
            let (saved_bounds, maximized, last_diary) = {
                let ws = state
                    .workspace_state
                    .lock()
                    .unwrap_or_else(|e| e.into_inner());
                (
                    ws.bounds.clone(),
                    ws.maximized == Some(true),
                    ws.last_diary.clone(),
                )
            };

            let displays = collect_monitor_work_areas(&handle);
            let bounds = restore_window_bounds_from_json(saved_bounds.as_ref(), &displays);

            let (webview_url, title, active_base, is_local_launch) = if conn_cfg.mode == "remote"
                && !conn_cfg.server_url.is_empty()
            {
                let normalized_remote = normalize_server_url(&conn_cfg.server_url)
                    .unwrap_or_else(|_| conn_cfg.server_url.clone());
                let parsed = normalized_remote
                    .parse()
                    .map_err(|e| Box::new(e) as Box<dyn std::error::Error>)?;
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
                    .map_err(|e| Box::new(e) as Box<dyn std::error::Error>)?;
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

            let win_builder = WebviewWindowBuilder::new(app, "main", webview_url)
                .initialization_script(MAIN_WORKSPACE_INIT_SCRIPT)
                .on_navigation(move |url| should_allow_navigation(url.as_str(), &nav_active_base))
                .title(title)
                .position(f64::from(bounds.x), f64::from(bounds.y))
                .inner_size(f64::from(bounds.width), f64::from(bounds.height))
                .min_inner_size(
                    f64::from(bounds.width.min(620)),
                    f64::from(bounds.height.min(480)),
                )
                .maximized(maximized);

            #[cfg(target_os = "macos")]
            let win_builder = if is_local_launch {
                win_builder
                    .title_bar_style(tauri::TitleBarStyle::Overlay)
                    .hidden_title(true)
            } else {
                win_builder
            };

            let win = win_builder.build()?;

            let save_handle = handle.clone();
            win.on_window_event(move |ev| match ev {
                WindowEvent::Moved(_)
                | WindowEvent::Resized(_)
                | WindowEvent::CloseRequested { .. } => {
                    if let Some(w) = save_handle.get_webview_window("main") {
                        if let (Ok(pos), Ok(size)) = (
                            w.outer_position()
                                .or_else(|_| Ok::<_, tauri::Error>(PhysicalPosition::new(0, 0))),
                            w.inner_size()
                                .or_else(|_| Ok::<_, tauri::Error>(PhysicalSize::new(1180, 800))),
                        ) {
                            let st = save_handle.state::<DesktopAppState>();
                            let mut ws =
                                st.workspace_state.lock().unwrap_or_else(|e| e.into_inner());
                            ws.bounds = Some(json!({
                                "x": pos.x,
                                "y": pos.y,
                                "width": size.width,
                                "height": size.height,
                            }));
                            ws.maximized = w.is_maximized().ok();
                            let _ = ws.save(&st.workspace_state_path());
                        }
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
                            let _ =
                                save_handle.emit_to("main", "pensieve:icon-preference", icon_state);
                        }
                    }
                }
                _ => {}
            });

            let (resolved_initial_icon, initial_dark) = {
                let system_dark = win.theme().ok().is_some_and(|t| t == Theme::Dark);
                let ws = state
                    .workspace_state
                    .lock()
                    .unwrap_or_else(|e| e.into_inner());
                let dark = match ws.theme.as_deref() {
                    Some("dark") => true,
                    Some("light") => false,
                    _ => system_dark,
                };
                (ws.public_icon_state(system_dark).resolved, dark)
            };
            apply_icon_tone_to_all_windows(&handle, resolved_initial_icon);

            if is_local_launch && !is_smoke_mode_enabled() {
                spawn_startup_update_check(handle.clone());
                let legacy_report = inspect_legacy_upgrade(&state.user_data_dir);
                if legacy_report.needs_key_rebind {
                    let legacy_handle = handle.clone();
                    tauri::async_runtime::spawn(async move {
                        tokio::time::sleep(std::time::Duration::from_millis(600)).await;
                        let _ = open_model_settings_window(
                            &legacy_handle,
                            initial_dark,
                            resolved_initial_icon,
                        );
                    });
                }
            }

            spawn_graceful_signal_handler(handle.clone());
            spawn_smoke_runner(handle);
            Ok(())
        })
        .build(tauri::generate_context!())?;

    app.run(move |_app_handle, event| {
        if matches!(event, RunEvent::Exit) {
            sse_for_exit.cancel_all();
            tauri::async_runtime::block_on(runtime_for_exit.shutdown());
        }
    });

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::policy::local_workspace_url_for_os;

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
}
