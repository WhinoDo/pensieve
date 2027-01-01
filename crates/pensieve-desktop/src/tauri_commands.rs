//! Tauri v2 `#[tauri::command]` IPC handlers with window-label + local-origin guards,
//! streaming SSE dispatch/abort, model credential vault actions, icon preferences, and updates.

use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::Duration;

use base64::engine::general_purpose::STANDARD as BASE64_STANDARD;
use base64::Engine;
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
    apply_icon_tone_to_all_windows, apply_theme_to_all_windows, open_external_url,
    open_model_settings_window, reveal_path_in_os_file_manager, reveal_static_icon_asset,
    should_allow_subwindow_navigation, MODEL_SETTINGS_PATH, MODEL_SETTINGS_WINDOW_LABEL,
    SETUP_PATH, SETUP_WINDOW_LABEL,
};
use crate::tauri_app::{create_or_show_main_window, DesktopAppState};
use crate::tauri_menu::build_native_menu;
use crate::window_state::{
    normalize_last_diary_path, DesktopConnectionConfig, IconPreference, IconTone,
    PublicIconPreferenceState,
};

const MAX_SAVE_FILE_BYTES: usize = 64 * 1024 * 1024;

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

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SaveFileAck {
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub path: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub filename: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

/// Sanitizes an untrusted export filename into a single safe basename with no path traversal.
#[must_use]
pub fn sanitize_download_filename(raw: &str) -> String {
    let trimmed = raw.trim();
    let base = trimmed
        .rsplit(['/', '\\'])
        .next()
        .unwrap_or("")
        .trim()
        .trim_matches('.');
    let cleaned: String = base
        .chars()
        .map(|c| {
            if (c as u32) <= 0x1f
                || matches!(c, '\x7f' | ':' | '*' | '?' | '"' | '<' | '>' | '|' | '/' | '\\')
            {
                '_'
            } else {
                c
            }
        })
        .take(180)
        .collect();
    let cleaned = cleaned.trim().trim_matches('.');
    if cleaned.is_empty() || cleaned == "." || cleaned == ".." {
        "pensieve-export.bin".to_owned()
    } else {
        cleaned.to_owned()
    }
}

/// Picks a non-colliding path inside `dir` (appending ` (1)`, ` (2)`, ... if the file already exists).
#[must_use]
pub fn allocate_unique_download_path(dir: &Path, raw_filename: &str) -> PathBuf {
    let clean = sanitize_download_filename(raw_filename);
    let mut candidate = dir.join(&clean);
    if !candidate.exists() {
        return candidate;
    }
    let (stem, ext) = match clean.rfind('.') {
        Some(idx) if idx > 0 => (&clean[..idx], &clean[idx..]),
        _ => (clean.as_str(), ""),
    };
    for counter in 1..10_000u32 {
        candidate = dir.join(format!("{stem} ({counter}){ext}"));
        if !candidate.exists() {
            return candidate;
        }
    }
    dir.join(format!("{stem}-{}{ext}", uuid::Uuid::new_v4().simple()))
}

pub(crate) fn resolve_download_dir(app: &AppHandle, state: &DesktopAppState) -> PathBuf {
    let dir = if crate::tauri_smoke::is_smoke_mode_enabled() {
        state.user_data_dir.join("downloads")
    } else {
        app.path()
            .download_dir()
            .unwrap_or_else(|_| state.user_data_dir.join("downloads"))
    };
    let _ = fs::create_dir_all(&dir);
    dir
}

pub(crate) fn resolve_workspace_theme_for_subwindow(
    app: &AppHandle,
    state: &DesktopAppState,
) -> (bool, Option<String>, IconTone) {
    let system_dark = main_window_system_dark(app);
    let ws = state
        .workspace_state
        .lock()
        .unwrap_or_else(|e| e.into_inner());
    let is_dark = match ws.theme.as_deref() {
        Some("dark") => true,
        Some("light") => false,
        _ => system_dark,
    };
    let mode = ws.theme_mode.clone();
    let tone = ws.public_icon_state(system_dark).resolved;
    (is_dark, mode, tone)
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
    apply_theme_to_all_windows(&app, Some(&theme), Some(normalized_mode));
    if let Some(icon_state) = auto_icon_state {
        apply_icon_tone_to_all_windows(&app, icon_state.resolved);
        let _ = app.emit_to("main", "pensieve:icon-preference", icon_state);
    }
    let sync_js = format!(
        "document.documentElement.style.colorScheme = '{theme}'; document.documentElement.dataset.theme = '{theme}';"
    );
    for label in [MODEL_SETTINGS_WINDOW_LABEL, SETUP_WINDOW_LABEL] {
        let _ = app.emit_to(label, "pensieve:theme-changed", &theme);
        if let Some(sub) = app.get_webview_window(label) {
            let _ = sub.eval(&sync_js);
        }
    }
}

#[tauri::command]
pub(crate) fn desktop_set_last_diary(
    webview: Webview,
    state: State<'_, DesktopAppState>,
    route: Option<String>,
) -> bool {
    if !is_trusted_main_local(&webview) {
        return false;
    }
    let normalized = match route {
        None => None,
        Some(raw) if raw.trim().is_empty() => None,
        Some(raw) => {
            let Some(clean) = normalize_last_diary_path(raw.trim()) else {
                return false;
            };
            Some(clean)
        }
    };
    let mut ws = state
        .workspace_state
        .lock()
        .unwrap_or_else(|e| e.into_inner());
    if ws.last_diary == normalized {
        return true;
    }
    ws.last_diary = normalized;
    ws.save(&state.workspace_state_path()).is_ok()
}

#[tauri::command]
pub(crate) fn desktop_open_external(webview: Webview, url: String) -> CommandAck {
    if !is_trusted_main_local(&webview) {
        return CommandAck {
            ok: false,
            error: Some("外部链接请求来源不受信任".to_owned()),
        };
    }
    match open_external_url(&url) {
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

#[tauri::command]
pub(crate) fn desktop_save_file(
    app: AppHandle,
    webview: Webview,
    state: State<'_, DesktopAppState>,
    filename: String,
    content_base64: String,
) -> SaveFileAck {
    if !is_trusted_main_local(&webview) {
        return SaveFileAck {
            ok: false,
            path: None,
            filename: None,
            error: Some("文件导出请求来源不受信任".to_owned()),
        };
    }
    let approx_bytes = content_base64.len() / 4 * 3;
    if approx_bytes > MAX_SAVE_FILE_BYTES {
        return SaveFileAck {
            ok: false,
            path: None,
            filename: None,
            error: Some("导出文件体积超过 64 MiB 上限".to_owned()),
        };
    }
    let Ok(bytes) = BASE64_STANDARD.decode(content_base64.as_bytes()) else {
        return SaveFileAck {
            ok: false,
            path: None,
            filename: None,
            error: Some("导出内容编码无效".to_owned()),
        };
    };
    if bytes.len() > MAX_SAVE_FILE_BYTES {
        return SaveFileAck {
            ok: false,
            path: None,
            filename: None,
            error: Some("导出文件体积超过 64 MiB 上限".to_owned()),
        };
    }
    let dir = resolve_download_dir(&app, &state);
    let dest = allocate_unique_download_path(&dir, &filename);
    if let Err(err) = fs::write(&dest, &bytes) {
        return SaveFileAck {
            ok: false,
            path: None,
            filename: None,
            error: Some(format!("写入下载目录失败: {err}")),
        };
    }
    let saved_name = dest
        .file_name()
        .and_then(|s| s.to_str())
        .map(str::to_owned);
    SaveFileAck {
        ok: true,
        path: Some(dest.display().to_string()),
        filename: saved_name,
        error: None,
    }
}

#[tauri::command]
pub(crate) fn desktop_reveal_file(
    app: AppHandle,
    webview: Webview,
    state: State<'_, DesktopAppState>,
    path: String,
) -> CommandAck {
    if !is_trusted_main_local(&webview) {
        return CommandAck {
            ok: false,
            error: Some("文件定位请求来源不受信任".to_owned()),
        };
    }
    let Ok(canon) = fs::canonicalize(path.trim()) else {
        return CommandAck {
            ok: false,
            error: Some("未找到已导出的文件".to_owned()),
        };
    };
    if !canon.is_file() {
        return CommandAck {
            ok: false,
            error: Some("目标路径不是普通文件".to_owned()),
        };
    }
    let allowed_roots = [
        fs::canonicalize(resolve_download_dir(&app, &state)).ok(),
        fs::canonicalize(&state.user_data_dir).ok(),
    ];
    let allowed = allowed_roots
        .iter()
        .flatten()
        .any(|root| canon.starts_with(root));
    if !allowed {
        return CommandAck {
            ok: false,
            error: Some("仅允许定位下载目录或本机数据目录中的文件".to_owned()),
        };
    }
    match reveal_path_in_os_file_manager(&canon) {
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

#[tauri::command]
pub(crate) fn desktop_is_fullscreen(app: AppHandle, webview: Webview) -> bool {
    if !is_trusted_main_local(&webview) {
        return false;
    }
    app.get_webview_window("main")
        .and_then(|w| w.is_fullscreen().ok())
        .unwrap_or(false)
}

#[tauri::command]
pub(crate) fn desktop_close_setup(app: AppHandle, webview: Webview) -> CommandAck {
    if !is_trusted_subwindow(&webview, SETUP_WINDOW_LABEL, SETUP_PATH) {
        return CommandAck {
            ok: false,
            error: Some("窗口请求来源不受信任".to_owned()),
        };
    }
    if let Some(win) = app.get_webview_window(SETUP_WINDOW_LABEL) {
        let _ = win.close();
    }
    CommandAck {
        ok: true,
        error: None,
    }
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

    if state
        .is_switching_workspace
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        return Ok(CommandAck {
            ok: false,
            error: Some("正在切换工作区，请稍候".to_owned()),
        });
    }

    let result = async {
        let prev_is_local = is_active_workspace_local(&state);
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

        let next_is_local = selection.mode == "local";
        let main_missing = app.get_webview_window("main").is_none();
        if prev_is_local != next_is_local || main_missing {
            if let Some(old_win) = app.get_webview_window("main") {
                let _ = old_win.destroy();
                let deadline = tokio::time::Instant::now() + Duration::from_millis(1200);
                while app.get_webview_window("main").is_some()
                    && tokio::time::Instant::now() < deadline
                {
                    tokio::time::sleep(Duration::from_millis(25)).await;
                }
            }
            if let Err(err) = create_or_show_main_window(&app, true) {
                return Ok(CommandAck {
                    ok: false,
                    error: Some(err),
                });
            }
        } else if let Some(win) = app.get_webview_window("main") {
            let nav_target = if next_is_local {
                let last_diary = state
                    .workspace_state
                    .lock()
                    .unwrap_or_else(|e| e.into_inner())
                    .last_diary
                    .clone();
                match last_diary.as_deref().and_then(normalize_last_diary_path) {
                    Some(rel) => format!("{target_url}{rel}"),
                    None => target_url.clone(),
                }
            } else {
                target_url.clone()
            };
            if let Ok(parsed) = nav_target.parse() {
                let _ = win.navigate(parsed);
            }
            let _ = win.set_title(if next_is_local {
                "Pensieve · 本机数据"
            } else {
                "Pensieve · 服务器数据"
            });
            let _ = win.unminimize();
            let _ = win.show();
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
    .await;

    state.is_switching_workspace.store(false, Ordering::SeqCst);
    result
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
    app: AppHandle,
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
            if is_active_workspace_local(&state) {
                let _ = app.emit_to("main", "pensieve:model-config-changed", json!({ "action": "saved" }));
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
    app: AppHandle,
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
            if is_active_workspace_local(&state) {
                let _ = app.emit_to("main", "pensieve:model-config-changed", json!({ "action": "cleared" }));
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
    state.is_quitting.store(true, Ordering::SeqCst);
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
    let (dark, theme_mode, icon_tone) = resolve_workspace_theme_for_subwindow(app, state);
    match open_model_settings_window(app, dark, theme_mode.as_deref(), icon_tone) {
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
    Some(apply_icon_preference_update(&app, &state, parsed, false))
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
