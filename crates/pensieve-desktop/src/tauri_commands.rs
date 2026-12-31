//! Tauri v2 `#[tauri::command]` IPC handlers with window-label + local-origin guards,
//! streaming SSE dispatch/abort, model credential vault actions, icon preferences, and updates.

use std::sync::Arc;
use std::time::Duration;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tauri::ipc::Channel;
use tauri::{AppHandle, Emitter, Manager, State, Theme, Webview};

use crate::keychain_config::{
    clear_model_config, get_public_model_config, inspect_legacy_upgrade,
    load_validated_model_config, save_model_config, test_model_connection, validate_model_config,
    LegacyUpgradeReport, ModelConfigInput, PublicModelConfigView,
};
use crate::policy::{is_local_workspace_url, normalize_server_url, platform_local_navigation_url};
use crate::sse_bridge::{
    emit_bridge_response_events, pump_streaming_response, SseChannelEvent, SseStreamRequest,
};
use crate::subwindows::{
    apply_icon_tone_to_all_windows, open_model_settings_window, reveal_static_icon_asset,
    should_allow_subwindow_navigation, MODEL_SETTINGS_PATH, MODEL_SETTINGS_WINDOW_LABEL,
    SETUP_PATH, SETUP_WINDOW_LABEL,
};
use crate::tauri_app::DesktopAppState;
use crate::tauri_menu::build_native_menu;
use crate::window_state::{
    DesktopConnectionConfig, IconPreference, IconTone, PublicIconPreferenceState,
};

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

pub(crate) fn is_trusted_main_local(webview: &Webview) -> bool {
    webview.window().label() == "main"
        && webview
            .url()
            .ok()
            .is_some_and(|url| is_local_workspace_url(url.as_str()))
}

pub(crate) fn is_trusted_subwindow(
    webview: &Webview,
    expected_label: &str,
    expected_page: &str,
) -> bool {
    webview.window().label() == expected_label
        && webview
            .url()
            .ok()
            .is_some_and(|url| should_allow_subwindow_navigation(url.as_str(), expected_page))
}

pub(crate) fn main_window_system_dark(app: &AppHandle) -> bool {
    app.get_webview_window("main")
        .and_then(|w| w.theme().ok())
        .is_some_and(|t| t == Theme::Dark)
}

pub(crate) fn is_active_workspace_local(state: &DesktopAppState) -> bool {
    let active = state
        .active_workspace_url
        .lock()
        .unwrap_or_else(|e| e.into_inner());
    is_local_workspace_url(&active)
}

#[tauri::command]
pub(crate) fn desktop_sse_stream(
    webview: Webview,
    state: State<'_, DesktopAppState>,
    request: SseStreamRequest,
    on_event: Channel<SseChannelEvent>,
) -> Result<(), String> {
    if !is_trusted_main_local(&webview) {
        return Err("流式请求来源不受信任".to_owned());
    }
    let (stream_id, bridge_req) = request.into_bridge_request()?;
    let (gen_id, cancel) = state.sse_streams.register(stream_id.clone());
    let runtime = Arc::clone(&state.runtime);
    let registry = Arc::clone(&state.sse_streams);

    tauri::async_runtime::spawn(async move {
        match runtime.dispatch_streaming(bridge_req).await {
            Ok(resp) => {
                let _ = pump_streaming_response(resp, cancel, |ev| {
                    on_event.send(ev).map_err(|e| e.to_string())
                })
                .await;
            }
            Err(rejected) => {
                emit_bridge_response_events(rejected, |ev| {
                    on_event.send(ev).map_err(|e| e.to_string())
                });
            }
        }
        registry.remove_if_generation(&stream_id, gen_id);
    });
    Ok(())
}

#[tauri::command]
pub(crate) fn desktop_sse_abort(
    webview: Webview,
    state: State<'_, DesktopAppState>,
    stream_id: String,
) -> bool {
    if !is_trusted_main_local(&webview) {
        return false;
    }
    state.sse_streams.abort(stream_id.trim())
}

#[tauri::command]
pub(crate) fn desktop_set_theme(
    app: AppHandle,
    webview: Webview,
    state: State<'_, DesktopAppState>,
    theme: String,
    mode: Option<String>,
) {
    if !is_trusted_main_local(&webview) || !matches!(theme.as_str(), "light" | "dark") {
        return;
    }
    let normalized_mode = match mode.as_deref() {
        Some("light") => "light",
        Some("dark") => "dark",
        Some("system") => "system",
        _ => theme.as_str(),
    };
    let system_dark = main_window_system_dark(&app);
    let auto_icon_state = {
        let mut ws = state
            .workspace_state
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        ws.theme = Some(theme.clone());
        ws.theme_mode = Some(normalized_mode.to_owned());
        let _ = ws.save(&state.workspace_state_path());
        (ws.normalized_icon_preference() == IconPreference::Auto)
            .then(|| ws.public_icon_state(system_dark))
    };
    if let Some(icon_state) = auto_icon_state {
        apply_icon_tone_to_all_windows(&app, icon_state.resolved);
        let _ = app.emit_to("main", "pensieve:icon-preference", icon_state);
    }
    let _ = app.emit_to(
        MODEL_SETTINGS_WINDOW_LABEL,
        "pensieve:theme-changed",
        &theme,
    );
}

#[tauri::command]
pub(crate) fn desktop_get_config(
    webview: Webview,
    state: State<'_, DesktopAppState>,
) -> Result<DesktopConnectionConfig, String> {
    if !is_trusted_subwindow(&webview, SETUP_WINDOW_LABEL, SETUP_PATH) {
        return Err("连接配置读取来源不受信任".to_owned());
    }
    Ok(DesktopConnectionConfig::load(&state.config_path()))
}

#[tauri::command]
pub(crate) async fn desktop_switch_workspace(
    app: AppHandle,
    webview: Webview,
    state: State<'_, DesktopAppState>,
    selection: WorkspaceSelectionInput,
) -> Result<CommandAck, String> {
    if !is_trusted_subwindow(&webview, SETUP_WINDOW_LABEL, SETUP_PATH) {
        return Ok(CommandAck {
            ok: false,
            error: Some("连接请求来源不受信任".to_owned()),
        });
    }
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
        platform_local_navigation_url().to_owned()
    };

    if let Err(err) = cfg.save(&state.config_path()) {
        return Ok(CommandAck {
            ok: false,
            error: Some(format!("无法保存连接设置: {err}")),
        });
    }

    state.sse_streams.cancel_all();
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
        let _ = win.set_focus();
    }
    if let Some(setup_win) = app.get_webview_window(SETUP_WINDOW_LABEL) {
        let _ = setup_win.close();
    }
    Ok(CommandAck {
        ok: true,
        error: None,
    })
}

#[tauri::command]
pub(crate) fn desktop_get_model_config(
    webview: Webview,
    state: State<'_, DesktopAppState>,
) -> Value {
    if !is_trusted_subwindow(&webview, MODEL_SETTINGS_WINDOW_LABEL, MODEL_SETTINGS_PATH) {
        return json!({"ok": false, "error": "设置请求来源不受信任"});
    }
    match get_public_model_config(&state.user_data_dir, state.vault.as_ref()) {
        Ok(view) => serde_json::to_value::<PublicModelConfigView>(view)
            .unwrap_or_else(|_| json!({"ok": false, "error": "序列化模型配置失败"})),
        Err(err) => json!({"ok": false, "error": err}),
    }
}

#[tauri::command]
pub(crate) fn desktop_save_model_config(
    webview: Webview,
    state: State<'_, DesktopAppState>,
    config: ModelConfigInput,
) -> CommandAck {
    if !is_trusted_subwindow(&webview, MODEL_SETTINGS_WINDOW_LABEL, MODEL_SETTINGS_PATH) {
        return CommandAck {
            ok: false,
            error: Some("设置请求来源不受信任".to_owned()),
        };
    }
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
pub(crate) async fn desktop_test_model_config(
    webview: Webview,
    state: State<'_, DesktopAppState>,
    config: ModelConfigInput,
) -> Result<CommandAck, String> {
    if !is_trusted_subwindow(&webview, MODEL_SETTINGS_WINDOW_LABEL, MODEL_SETTINGS_PATH) {
        return Ok(CommandAck {
            ok: false,
            error: Some("设置请求来源不受信任".to_owned()),
        });
    }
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
pub(crate) fn desktop_clear_model_config(
    webview: Webview,
    state: State<'_, DesktopAppState>,
) -> CommandAck {
    if !is_trusted_subwindow(&webview, MODEL_SETTINGS_WINDOW_LABEL, MODEL_SETTINGS_PATH) {
        return CommandAck {
            ok: false,
            error: Some("设置请求来源不受信任".to_owned()),
        };
    }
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
pub(crate) fn desktop_close_model_settings(app: AppHandle, webview: Webview) -> CommandAck {
    if !is_trusted_subwindow(&webview, MODEL_SETTINGS_WINDOW_LABEL, MODEL_SETTINGS_PATH) {
        return CommandAck {
            ok: false,
            error: Some("设置请求来源不受信任".to_owned()),
        };
    }
    if let Some(win) = app.get_webview_window(MODEL_SETTINGS_WINDOW_LABEL) {
        let _ = win.close();
    }
    CommandAck {
        ok: true,
        error: None,
    }
}

#[tauri::command]
pub(crate) async fn desktop_restart(
    app: AppHandle,
    webview: Webview,
    state: State<'_, DesktopAppState>,
) -> Result<CommandAck, String> {
    if !is_trusted_subwindow(&webview, MODEL_SETTINGS_WINDOW_LABEL, MODEL_SETTINGS_PATH) {
        return Ok(CommandAck {
            ok: false,
            error: Some("重启请求来源不受信任".to_owned()),
        });
    }
    state.sse_streams.cancel_all();
    state.runtime.shutdown().await;
    app.restart();
}

#[tauri::command]
pub(crate) fn desktop_inspect_legacy_upgrade(
    webview: Webview,
    state: State<'_, DesktopAppState>,
) -> Result<LegacyUpgradeReport, String> {
    if !is_trusted_main_local(&webview)
        && !is_trusted_subwindow(&webview, MODEL_SETTINGS_WINDOW_LABEL, MODEL_SETTINGS_PATH)
    {
        return Err("升级检测请求来源不受信任".to_owned());
    }
    Ok(inspect_legacy_upgrade(&state.user_data_dir))
}

#[tauri::command]
pub(crate) async fn desktop_open_model_settings(
    app: AppHandle,
    webview: Webview,
    state: State<'_, DesktopAppState>,
) -> Result<CommandAck, String> {
    if !is_trusted_main_local(&webview) {
        return Ok(CommandAck {
            ok: false,
            error: Some("窗口请求来源不受信任".to_owned()),
        });
    }
    Ok(open_model_settings_from_state(&app, &state))
}

pub(crate) fn open_model_settings_from_state(
    app: &AppHandle,
    state: &DesktopAppState,
) -> CommandAck {
    let system_dark = main_window_system_dark(app);
    let (dark, icon_tone) = {
        let ws = state
            .workspace_state
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        let is_dark = match ws.theme.as_deref() {
            Some("dark") => true,
            Some("light") => false,
            _ => system_dark,
        };
        (is_dark, ws.public_icon_state(system_dark).resolved)
    };
    match open_model_settings_window(app, dark, icon_tone) {
        Ok(()) => CommandAck {
            ok: true,
            error: None,
        },
        Err(err) => CommandAck {
            ok: false,
            error: Some(err),
        },
    }
}

pub(crate) fn apply_icon_preference_update(
    app: &AppHandle,
    state: &DesktopAppState,
    parsed: IconPreference,
    notify_renderer: bool,
) -> PublicIconPreferenceState {
    let system_dark = main_window_system_dark(app);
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
        ws.public_icon_state(system_dark)
    };
    apply_icon_tone_to_all_windows(app, pub_state.resolved);
    if let Ok(menu) = build_native_menu(app, pub_state.preference) {
        let _ = app.set_menu(menu);
    }
    if notify_renderer && is_active_workspace_local(state) {
        let _ = app.emit_to("main", "pensieve:icon-preference", pub_state);
    }
    pub_state
}

#[tauri::command]
pub(crate) fn desktop_get_icon_preference(
    app: AppHandle,
    webview: Webview,
    state: State<'_, DesktopAppState>,
) -> Option<PublicIconPreferenceState> {
    if !is_trusted_main_local(&webview) {
        return None;
    }
    let system_dark = main_window_system_dark(&app);
    let ws = state
        .workspace_state
        .lock()
        .unwrap_or_else(|e| e.into_inner());
    Some(ws.public_icon_state(system_dark))
}

#[tauri::command]
pub(crate) fn desktop_set_icon_preference(
    app: AppHandle,
    webview: Webview,
    state: State<'_, DesktopAppState>,
    preference: String,
) -> Option<PublicIconPreferenceState> {
    if !is_trusted_main_local(&webview) {
        return None;
    }
    let parsed = IconPreference::parse_strict(&preference)?;
    Some(apply_icon_preference_update(&app, &state, parsed, true))
}

#[tauri::command]
pub(crate) fn desktop_reveal_icon_asset(
    app: AppHandle,
    webview: Webview,
    tone: String,
) -> CommandAck {
    if !is_trusted_main_local(&webview) {
        return CommandAck {
            ok: false,
            error: Some("图标操作来源不受信任".to_owned()),
        };
    }
    let parsed = match tone.trim() {
        "dark" => IconTone::Dark,
        "light" => IconTone::Light,
        _ => {
            return CommandAck {
                ok: false,
                error: Some("无效的图标风格".to_owned()),
            }
        }
    };
    match reveal_static_icon_asset(&app, parsed) {
        Ok(_) => CommandAck {
            ok: true,
            error: None,
        },
        Err(err) => CommandAck {
            ok: false,
            error: Some(err),
        },
    }
}
