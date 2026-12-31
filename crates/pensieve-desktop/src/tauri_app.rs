//! Native Tauri v2 desktop application wiring:
//! - Registers `tauri_plugin_updater`.
//! - Registers asynchronous custom URI scheme `pensieve://app/*` wired to [`DesktopBridgeRuntime`].
//! - Exposes Tauri `#[tauri::command]` IPC handlers for workspace connection, model settings
//!   (backed by [`CredentialVault`]), icon preferences, and Ed25519 update checks.
//! - Builds native macOS/Windows menus (`CmdOrCtrl+U`, `CmdOrCtrl+,`, `CmdOrCtrl+1..4`) and
//!   restores multi-monitor window bounds (`restore_window_bounds_from_json`).

use std::env;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tauri::menu::{MenuBuilder, MenuItemBuilder, PredefinedMenuItem, SubmenuBuilder};
use tauri::{
    AppHandle, Emitter, Manager, PhysicalPosition, PhysicalSize, RunEvent, State, WebviewUrl,
    WebviewWindowBuilder, WindowEvent,
};

use crate::headless::default_frontend_dist;
use crate::keychain_config::{
    clear_model_config, get_public_model_config, inspect_legacy_upgrade,
    load_validated_model_config, resolve_user_data_dir, save_model_config, test_model_connection,
    validate_model_config, CredentialVault, FileMockVault, InMemoryVault, LegacyUpgradeReport,
    ModelConfigInput, OsKeyringVault, PublicModelConfigView,
};
use crate::policy::{normalize_server_url, platform_local_workspace_url, same_app_url};
use crate::protocol_bridge::{DesktopBridgeConfig, DesktopBridgeRuntime};
use crate::updater::{
    check_for_updates, ReqwestUpdateFetcher, UpdateCheckOptions, UpdateCheckResult,
};
use crate::window_state::{
    normalize_last_diary_path, restore_window_bounds_from_json, DesktopConnectionConfig,
    DisplayWorkArea, IconPreference, IconTone, PublicIconPreferenceState, WindowBounds,
    WorkspaceState,
};

const EMBEDDED_ICON_DARK_PNG: &[u8] = include_bytes!("../icons/icon.png");
const EMBEDDED_ICON_LIGHT_PNG: &[u8] = include_bytes!("../icons/icon-light.png");

/// Shared managed state for the running Tauri v2 desktop application.
pub struct DesktopAppState {
    pub user_data_dir: PathBuf,
    pub runtime: Arc<DesktopBridgeRuntime>,
    pub vault: Arc<dyn CredentialVault>,
    pub workspace_state: Mutex<WorkspaceState>,
    pub active_workspace_url: Arc<Mutex<String>>,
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

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WorkspaceSelectionInput {
    pub mode: String,
    #[serde(default)]
    pub server_url: String,
}

#[derive(Debug, Serialize)]
pub struct CommandAck {
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

#[tauri::command]
fn desktop_get_config(state: State<'_, DesktopAppState>) -> DesktopConnectionConfig {
    DesktopConnectionConfig::load(&state.config_path())
}

#[tauri::command]
async fn desktop_switch_workspace(
    app: AppHandle,
    state: State<'_, DesktopAppState>,
    selection: WorkspaceSelectionInput,
) -> Result<CommandAck, String> {
    if !matches!(selection.mode.as_str(), "local" | "remote") {
        return Ok(CommandAck {
            ok: false,
            error: Some("请选择数据位置".to_owned()),
        });
    }

    let mut cfg = DesktopConnectionConfig::load(&state.config_path());
    cfg.mode.clone_from(&selection.mode);
    let target_url = if selection.mode == "remote" {
        let normalized = match normalize_server_url(&selection.server_url) {
            Ok(u) => u,
            Err(err) => {
                return Ok(CommandAck {
                    ok: false,
                    error: Some(err),
                })
            }
        };
        let health_url = format!("{normalized}api/health");
        let client = reqwest::Client::builder()
            .timeout(Duration::from_secs(8))
            .redirect(reqwest::redirect::Policy::none())
            .build()
            .map_err(|e| e.to_string())?;
        let probe = client.get(&health_url).send().await;
        let healthy = match probe {
            Ok(resp) if resp.status().is_success() => resp
                .json::<Value>()
                .await
                .ok()
                .is_some_and(|v| v.get("ok").and_then(Value::as_bool) == Some(true)),
            _ => false,
        };
        if !healthy {
            return Ok(CommandAck {
                ok: false,
                error: Some("无法连接 Pensieve 服务器，请检查地址与网络".to_owned()),
            });
        }
        cfg.server_url.clone_from(&normalized);
        normalized
    } else {
        platform_local_workspace_url().to_owned()
    };

    if let Err(err) = cfg.save(&state.config_path()) {
        return Ok(CommandAck {
            ok: false,
            error: Some(format!("无法保存连接设置: {err}")),
        });
    }

    {
        let mut active_guard = state
            .active_workspace_url
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        active_guard.clone_from(&target_url);
    }

    if let Some(win) = app.get_webview_window("main") {
        if let Ok(parsed) = target_url.parse() {
            let _ = win.navigate(parsed);
        }
        let _ = win.set_title(if selection.mode == "local" {
            "Pensieve · 本机数据"
        } else {
            "Pensieve · 服务器数据"
        });
    }
    Ok(CommandAck {
        ok: true,
        error: None,
    })
}

#[tauri::command]
fn desktop_get_model_config(state: State<'_, DesktopAppState>) -> Value {
    match get_public_model_config(&state.user_data_dir, state.vault.as_ref()) {
        Ok(view) => serde_json::to_value::<PublicModelConfigView>(view)
            .unwrap_or_else(|_| json!({"ok": false, "error": "序列化模型配置失败"})),
        Err(err) => json!({"ok": false, "error": err}),
    }
}

#[tauri::command]
fn desktop_save_model_config(
    state: State<'_, DesktopAppState>,
    config: ModelConfigInput,
) -> CommandAck {
    let model_cfg_path = state.model_config_path();
    match save_model_config(&model_cfg_path, &config, state.vault.as_ref()) {
        Ok(_) => {
            match load_validated_model_config(&model_cfg_path, state.vault.as_ref()) {
                Ok(Some(validated)) => state.runtime.apply_model_config(&validated),
                _ => state.runtime.scrub_model_config(),
            }
            CommandAck {
                ok: true,
                error: None,
            }
        }
        Err(err) => CommandAck {
            ok: false,
            error: Some(err),
        },
    }
}

#[tauri::command]
async fn desktop_test_model_config(
    state: State<'_, DesktopAppState>,
    config: ModelConfigInput,
) -> Result<CommandAck, String> {
    let previous = load_validated_model_config(&state.model_config_path(), state.vault.as_ref())
        .ok()
        .flatten();
    let validated = match validate_model_config(&config, previous.as_ref()) {
        Ok(v) => v,
        Err(err) => {
            return Ok(CommandAck {
                ok: false,
                error: Some(err),
            })
        }
    };
    match test_model_connection(&validated).await {
        Ok(()) => Ok(CommandAck {
            ok: true,
            error: None,
        }),
        Err(err) => Ok(CommandAck {
            ok: false,
            error: Some(err),
        }),
    }
}

#[tauri::command]
fn desktop_clear_model_config(state: State<'_, DesktopAppState>) -> CommandAck {
    match clear_model_config(&state.model_config_path(), state.vault.as_ref()) {
        Ok(()) => {
            state.runtime.scrub_model_config();
            CommandAck {
                ok: true,
                error: None,
            }
        }
        Err(err) => CommandAck {
            ok: false,
            error: Some(err),
        },
    }
}

#[tauri::command]
fn desktop_inspect_legacy_upgrade(state: State<'_, DesktopAppState>) -> LegacyUpgradeReport {
    inspect_legacy_upgrade(&state.user_data_dir)
}

#[tauri::command]
fn desktop_get_icon_preference(state: State<'_, DesktopAppState>) -> PublicIconPreferenceState {
    let ws = state
        .workspace_state
        .lock()
        .unwrap_or_else(|e| e.into_inner());
    ws.public_icon_state(false)
}

fn apply_window_icon_tone(app: &AppHandle, tone: IconTone) {
    let png_bytes = match tone {
        IconTone::Dark => EMBEDDED_ICON_DARK_PNG,
        IconTone::Light => EMBEDDED_ICON_LIGHT_PNG,
    };
    if let Ok(img) = tauri::image::Image::from_bytes(png_bytes) {
        if let Some(win) = app.get_webview_window("main") {
            let _ = win.set_icon(img);
        }
    }
}

#[tauri::command]
fn desktop_set_icon_preference(
    app: AppHandle,
    state: State<'_, DesktopAppState>,
    preference: String,
) -> Option<PublicIconPreferenceState> {
    let parsed = IconPreference::parse_strict(&preference)?;
    let pub_state = {
        let mut ws = state
            .workspace_state
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        ws.icon_preference = Some(match parsed {
            IconPreference::Auto => "auto".to_owned(),
            IconPreference::Dark => "dark".to_owned(),
            IconPreference::Light => "light".to_owned(),
        });
        let _ = ws.save(&state.workspace_state_path());
        ws.public_icon_state(false)
    };
    apply_window_icon_tone(&app, pub_state.resolved);
    let _ = app.emit("pensieve:icon-preference", pub_state);
    Some(pub_state)
}

#[tauri::command]
async fn desktop_check_updates() -> Result<UpdateCheckResult, String> {
    let fetcher = ReqwestUpdateFetcher::new(Duration::from_secs(8))?;
    let opts = UpdateCheckOptions::default();
    check_for_updates(&opts, &fetcher).await
}

fn build_native_menu(app: &AppHandle) -> tauri::Result<tauri::menu::Menu<tauri::Wry>> {
    let nav_write = MenuItemBuilder::with_id("nav_write", "思考图谱")
        .accelerator("CmdOrCtrl+1")
        .build(app)?;
    let nav_answer = MenuItemBuilder::with_id("nav_answer", "核对")
        .accelerator("CmdOrCtrl+2")
        .build(app)?;
    let nav_more = MenuItemBuilder::with_id("nav_more", "备份与数据管理")
        .accelerator("CmdOrCtrl+3")
        .build(app)?;
    let nav_inbox = MenuItemBuilder::with_id("nav_inbox", "资料收件箱与导入")
        .accelerator("CmdOrCtrl+4")
        .build(app)?;
    let cmd_search = MenuItemBuilder::with_id("cmd_search", "搜索日记…")
        .accelerator("CmdOrCtrl+K")
        .build(app)?;
    let cmd_focus = MenuItemBuilder::with_id("cmd_focus", "切换专注模式")
        .accelerator("CmdOrCtrl+Shift+F")
        .build(app)?;
    let open_model = MenuItemBuilder::with_id("open_model_settings", "模型设置…")
        .accelerator("CmdOrCtrl+,")
        .build(app)?;
    let switch_ws = MenuItemBuilder::with_id("switch_workspace", "选择本机或服务器…")
        .accelerator("CmdOrCtrl+U")
        .build(app)?;
    let check_upd = MenuItemBuilder::with_id("check_updates", "检查更新…").build(app)?;
    let sep1 = PredefinedMenuItem::separator(app)?;
    let sep2 = PredefinedMenuItem::separator(app)?;
    let quit_item = PredefinedMenuItem::quit(app, Some("退出 Pensieve"))?;

    let file_submenu = SubmenuBuilder::new(app, "文件")
        .item(&nav_write)
        .item(&nav_answer)
        .item(&nav_more)
        .item(&nav_inbox)
        .item(&cmd_search)
        .item(&cmd_focus)
        .item(&sep1)
        .item(&open_model)
        .item(&switch_ws)
        .item(&check_upd)
        .item(&sep2)
        .item(&quit_item)
        .build()?;

    let edit_submenu = SubmenuBuilder::new(app, "编辑")
        .undo()
        .redo()
        .separator()
        .cut()
        .copy()
        .paste()
        .select_all()
        .build()?;

    let window_submenu = SubmenuBuilder::new(app, "窗口")
        .minimize()
        .maximize()
        .close_window()
        .build()?;

    MenuBuilder::new(app)
        .item(&file_submenu)
        .item(&edit_submenu)
        .item(&window_submenu)
        .build()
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
    let runtime_for_protocol = Arc::clone(&runtime);
    let runtime_for_exit = Arc::clone(&runtime);

    let app_state = DesktopAppState {
        user_data_dir,
        runtime,
        vault,
        workspace_state: Mutex::new(ws_state),
        active_workspace_url: Arc::new(Mutex::new(platform_local_workspace_url().to_owned())),
    };

    let app = tauri::Builder::default()
        .plugin(tauri_plugin_updater::Builder::new().build())
        .manage(app_state)
        .register_asynchronous_uri_scheme_protocol("pensieve", move |_ctx, request, responder| {
            let rt = Arc::clone(&runtime_for_protocol);
            tauri::async_runtime::spawn(async move {
                let response = rt.handle_uri_scheme_request(request).await;
                responder.respond(response);
            });
        })
        .invoke_handler(tauri::generate_handler![
            desktop_get_config,
            desktop_switch_workspace,
            desktop_get_model_config,
            desktop_save_model_config,
            desktop_test_model_config,
            desktop_clear_model_config,
            desktop_inspect_legacy_upgrade,
            desktop_get_icon_preference,
            desktop_set_icon_preference,
            desktop_check_updates,
        ])
        .setup(|app| {
            let handle = app.handle().clone();
            if let Ok(menu) = build_native_menu(&handle) {
                let _ = app.set_menu(menu);
            }
            app.on_menu_event(|app_handle, event| {
                let payload = match event.id().as_ref() {
                    "nav_write" => Some(("pensieve:command", "navigate:write")),
                    "nav_answer" => Some(("pensieve:command", "navigate:answer")),
                    "nav_more" => Some(("pensieve:command", "navigate:more")),
                    "nav_inbox" => Some(("pensieve:command", "navigate:inbox")),
                    "cmd_search" => Some(("pensieve:command", "search")),
                    "cmd_focus" => Some(("pensieve:command", "focus")),
                    "open_model_settings" => Some(("pensieve:open-model-settings", "open")),
                    "switch_workspace" => Some(("pensieve:open-workspace-switcher", "open")),
                    "check_updates" => Some(("pensieve:trigger-update-check", "check")),
                    _ => None,
                };
                if let Some((ev, val)) = payload {
                    let _ = app_handle.emit(ev, val);
                }
            });

            let state = app.state::<DesktopAppState>();
            let conn_cfg = DesktopConnectionConfig::load(&state.config_path());
            let (saved_bounds, maximized, last_diary, icon_tone) = {
                let ws = state
                    .workspace_state
                    .lock()
                    .unwrap_or_else(|e| e.into_inner());
                (
                    ws.bounds.clone(),
                    ws.maximized == Some(true),
                    ws.last_diary.clone(),
                    ws.public_icon_state(false).resolved,
                )
            };

            let displays = collect_monitor_work_areas(&handle);
            let bounds = restore_window_bounds_from_json(saved_bounds.as_ref(), &displays);

            let (webview_url, title, active_base) = if conn_cfg.mode == "remote"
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

            let win = WebviewWindowBuilder::new(app, "main", webview_url)
                .on_navigation(move |url| should_allow_navigation(url.as_str(), &nav_active_base))
                .title(title)
                .position(f64::from(bounds.x), f64::from(bounds.y))
                .inner_size(f64::from(bounds.width), f64::from(bounds.height))
                .min_inner_size(
                    f64::from(bounds.width.min(620)),
                    f64::from(bounds.height.min(480)),
                )
                .maximized(maximized)
                .build()?;

            let save_handle = handle.clone();
            win.on_window_event(move |ev| {
                if matches!(
                    ev,
                    WindowEvent::Moved(_)
                        | WindowEvent::Resized(_)
                        | WindowEvent::CloseRequested { .. }
                ) {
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
            });

            apply_window_icon_tone(&handle, icon_tone);
            Ok(())
        })
        .build(tauri::generate_context!())?;

    app.run(move |_app_handle, event| {
        if matches!(event, RunEvent::Exit) {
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
