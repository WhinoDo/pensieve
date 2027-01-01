//! Desktop update state tracker and Tauri IPC update commands aligned with
//! `frontend/src/desktop/workspace.d.ts`.

use std::collections::HashMap;
use std::env;
use std::fs;
use std::path::Path;
use std::time::Duration;

use serde::{Deserialize, Serialize};
use serde_json::Value;
use tauri::{AppHandle, Emitter, Manager, State, Webview};

use crate::subwindows::open_external_url;
use crate::tauri_app::DesktopAppState;
use crate::tauri_commands::{is_active_workspace_local, is_trusted_main_local};
use crate::updater::{
    check_for_updates, is_offline_env, normalize_https_page_url, normalize_mirror_base_url,
    ReqwestUpdateFetcher, UpdateCheckOptions, UpdateCheckResult, UPDATE_MIRROR_CONFIG_NAME,
};

const APP_VERSION: &str = env!("CARGO_PKG_VERSION");
const COMPILED_UPDATE_MIRROR_URL: Option<&str> = option_env!("PENSIEVE_UPDATE_MIRROR_URL");
const COMPILED_UPDATE_RELEASE_PAGE_URL: Option<&str> =
    option_env!("PENSIEVE_UPDATE_RELEASE_PAGE_URL");

/// Public update status snapshot aligned with `frontend/src/desktop/workspace.d.ts`.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DesktopUpdateState {
    pub phase: String,
    pub current_version: String,
    pub shell_version: String,
    pub hot_updated: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub latest_version: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub update_mode: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub progress_percent: Option<u8>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub downloaded_bytes: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub total_bytes: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub notes: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub message: Option<String>,
}

impl Default for DesktopUpdateState {
    fn default() -> Self {
        Self {
            phase: "idle".to_owned(),
            current_version: APP_VERSION.to_owned(),
            shell_version: APP_VERSION.to_owned(),
            hot_updated: false,
            latest_version: None,
            update_mode: None,
            progress_percent: None,
            downloaded_bytes: None,
            total_bytes: None,
            notes: None,
            message: None,
        }
    }
}

/// Apply-update response aligned with `window.pensieveWorkspace.applyUpdate`.
#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct DesktopApplyUpdateResult {
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub mode: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    pub state: DesktopUpdateState,
}

#[derive(Default)]
pub(crate) struct DesktopUpdateTracker {
    pub state: DesktopUpdateState,
    pub pending_result: Option<UpdateCheckResult>,
}

pub(crate) fn update_state_from_check_result(res: &UpdateCheckResult) -> DesktopUpdateState {
    let mut next = DesktopUpdateState {
        current_version: res.current_version.clone(),
        shell_version: APP_VERSION.to_owned(),
        hot_updated: false,
        latest_version: res.latest_version.clone(),
        notes: res.notes.clone(),
        ..DesktopUpdateState::default()
    };
    match res.status.as_str() {
        "offline" => {
            next.phase = "offline".to_owned();
            next.message = Some("当前处于离线模式".to_owned());
        }
        "up-to-date" => {
            next.phase = "up-to-date".to_owned();
            next.message = Some(format!("当前已是最新版本（v{}）", res.current_version));
        }
        "available" => {
            next.phase = "available".to_owned();
            // Pure-Rust Tauri v2 single binary upgrades via installer packages rather than Electron JS hot bundles.
            next.update_mode = Some("installer".to_owned());
            let ver = res.latest_version.as_deref().unwrap_or("");
            next.message = Some(format!("发现新版本 v{ver}，可下载安装包升级"));
        }
        _ => {
            next.phase = "idle".to_owned();
        }
    }
    next
}

fn publish_update_state(
    app: &AppHandle,
    state: &DesktopAppState,
    next: DesktopUpdateState,
) -> DesktopUpdateState {
    {
        let mut tracker = state
            .update_tracker
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        tracker.state = next.clone();
    }
    if is_active_workspace_local(state) {
        let _ = app.emit_to("main", "pensieve:update-state", &next);
    }
    next
}

fn is_disabled_mirror_token(raw: &str) -> bool {
    matches!(
        raw.trim().to_ascii_lowercase().as_str(),
        "none" | "off" | "false" | "0" | "disabled"
    )
}

/// Resolves `(mirror_base_url, release_page_url)` honoring:
/// 1) Runtime env override (`PENSIEVE_UPDATE_MIRROR_URL`, including `"off"` to disable),
/// 2) Optional bundled `<resource_dir>/update-mirror.json`,
/// 3) Compile-time `option_env!` secrets injected during CI release builds.
pub(crate) fn resolve_runtime_update_mirror(
    resource_dir: Option<&Path>,
    env_override: Option<&HashMap<String, String>>,
    compiled_mirror: Option<&str>,
    compiled_page: Option<&str>,
) -> (Option<String>, Option<String>) {
    let read_env = |key: &str| -> String {
        match env_override {
            Some(map) => map.get(key).cloned().unwrap_or_default(),
            None => env::var(key).unwrap_or_default(),
        }
    };

    let env_page_norm = normalize_https_page_url(&read_env("PENSIEVE_UPDATE_RELEASE_PAGE_URL"));
    let compiled_page_norm = compiled_page
        .map(normalize_https_page_url)
        .unwrap_or_default();

    let env_mirror_raw = read_env("PENSIEVE_UPDATE_MIRROR_URL");
    let env_mirror_trimmed = env_mirror_raw.trim();
    if !env_mirror_trimmed.is_empty() {
        if is_disabled_mirror_token(env_mirror_trimmed) {
            return (Some("off".to_owned()), None);
        }
        let norm = normalize_mirror_base_url(env_mirror_trimmed);
        let page = if !env_page_norm.is_empty() {
            Some(env_page_norm)
        } else if !compiled_page_norm.is_empty() {
            Some(compiled_page_norm)
        } else {
            None
        };
        return ((!norm.is_empty()).then_some(norm), page);
    }

    if let Some(dir) = resource_dir {
        let cfg_path = dir.join(UPDATE_MIRROR_CONFIG_NAME);
        if let Ok(raw) = fs::read_to_string(&cfg_path) {
            if let Ok(val) = serde_json::from_str::<Value>(&raw) {
                if let Some(obj) = val.as_object() {
                    let base = obj
                        .get("mirrorBaseUrl")
                        .and_then(Value::as_str)
                        .map(normalize_mirror_base_url)
                        .unwrap_or_default();
                    let file_page = obj
                        .get("releasePageUrl")
                        .and_then(Value::as_str)
                        .map(normalize_https_page_url)
                        .unwrap_or_default();
                    if !base.is_empty() {
                        let page = if !env_page_norm.is_empty() {
                            Some(env_page_norm)
                        } else if !file_page.is_empty() {
                            Some(file_page)
                        } else if !compiled_page_norm.is_empty() {
                            Some(compiled_page_norm)
                        } else {
                            None
                        };
                        return (Some(base), page);
                    }
                }
            }
        }
    }

    let compiled_mirror_norm = compiled_mirror
        .map(normalize_mirror_base_url)
        .unwrap_or_default();
    let page = if !env_page_norm.is_empty() {
        Some(env_page_norm)
    } else if !compiled_page_norm.is_empty() {
        Some(compiled_page_norm)
    } else {
        None
    };
    (
        (!compiled_mirror_norm.is_empty()).then_some(compiled_mirror_norm),
        page,
    )
}

fn build_runtime_update_check_options(app: &AppHandle) -> UpdateCheckOptions {
    let resource_dir = app.path().resource_dir().ok();
    let (mirror_base_url, mirror_release_page_url) = resolve_runtime_update_mirror(
        resource_dir.as_deref(),
        None,
        COMPILED_UPDATE_MIRROR_URL,
        COMPILED_UPDATE_RELEASE_PAGE_URL,
    );
    UpdateCheckOptions {
        mirror_base_url,
        mirror_release_page_url,
        ..UpdateCheckOptions::default()
    }
}

pub(crate) fn spawn_startup_update_check(app: AppHandle) {
    let disabled = env::var("PENSIEVE_DISABLE_UPDATE_CHECK")
        .ok()
        .is_some_and(|v| v.trim() == "1");
    if disabled || is_offline_env(None) {
        return;
    }
    tauri::async_runtime::spawn(async move {
        tokio::time::sleep(Duration::from_secs(4)).await;
        let state = app.state::<DesktopAppState>();
        if !is_active_workspace_local(&state) {
            return;
        }
        let _ = run_desktop_update_check(&app, &state).await;
    });
}

pub(crate) async fn run_desktop_update_check(
    app: &AppHandle,
    state: &DesktopAppState,
) -> DesktopUpdateState {
    let checking = DesktopUpdateState {
        phase: "checking".to_owned(),
        message: Some("正在检查新版本…".to_owned()),
        ..DesktopUpdateState::default()
    };
    publish_update_state(app, state, checking);

    let result = match ReqwestUpdateFetcher::new(Duration::from_secs(8)) {
        Ok(fetcher) => {
            let opts = build_runtime_update_check_options(app);
            check_for_updates(&opts, &fetcher).await
        }
        Err(err) => Err(err),
    };

    match result {
        Ok(check_res) => {
            let next_state = update_state_from_check_result(&check_res);
            {
                let mut tracker = state
                    .update_tracker
                    .lock()
                    .unwrap_or_else(|e| e.into_inner());
                tracker.pending_result = (check_res.status == "available").then_some(check_res);
                tracker.state = next_state.clone();
            }
            if is_active_workspace_local(state) {
                let _ = app.emit_to("main", "pensieve:update-state", &next_state);
            }
            next_state
        }
        Err(err) => {
            let fail = DesktopUpdateState {
                phase: "error".to_owned(),
                message: Some(err),
                ..DesktopUpdateState::default()
            };
            publish_update_state(app, state, fail)
        }
    }
}

#[tauri::command]
pub(crate) fn desktop_get_update_state(
    webview: Webview,
    state: State<'_, DesktopAppState>,
) -> Option<DesktopUpdateState> {
    if !is_trusted_main_local(&webview) {
        return None;
    }
    let tracker = state
        .update_tracker
        .lock()
        .unwrap_or_else(|e| e.into_inner());
    Some(tracker.state.clone())
}

#[tauri::command]
pub(crate) async fn desktop_check_updates(
    app: AppHandle,
    webview: Webview,
    state: State<'_, DesktopAppState>,
) -> Result<DesktopUpdateState, String> {
    if !is_trusted_main_local(&webview) {
        return Err("更新请求来源不受信任".to_owned());
    }
    Ok(run_desktop_update_check(&app, &state).await)
}

#[tauri::command]
pub(crate) async fn desktop_apply_update(
    app: AppHandle,
    webview: Webview,
    state: State<'_, DesktopAppState>,
) -> Result<DesktopApplyUpdateResult, String> {
    if !is_trusted_main_local(&webview) {
        let cur = state
            .update_tracker
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .state
            .clone();
        return Ok(DesktopApplyUpdateResult {
            ok: false,
            mode: None,
            error: Some("更新请求来源不受信任".to_owned()),
            state: cur,
        });
    }

    let mut pending = state
        .update_tracker
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .pending_result
        .clone();
    if pending.is_none() {
        let checked = run_desktop_update_check(&app, &state).await;
        pending = state
            .update_tracker
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .pending_result
            .clone();
        if pending.is_none() {
            return Ok(DesktopApplyUpdateResult {
                ok: checked.phase != "error",
                mode: None,
                error: (checked.phase == "error").then(|| {
                    checked
                        .message
                        .clone()
                        .unwrap_or_else(|| "检查更新失败".to_owned())
                }),
                state: checked,
            });
        }
    }

    let target = pending.expect("checked above");
    let open_target = target
        .download_url
        .as_deref()
        .unwrap_or(target.release_url.as_str());
    let cur_state = state
        .update_tracker
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .state
        .clone();
    match open_external_url(open_target) {
        Ok(()) => Ok(DesktopApplyUpdateResult {
            ok: true,
            mode: Some("installer".to_owned()),
            error: None,
            state: cur_state,
        }),
        Err(err) => Ok(DesktopApplyUpdateResult {
            ok: false,
            mode: Some("installer".to_owned()),
            error: Some(err),
            state: cur_state,
        }),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn update_state_mapping_covers_offline_up_to_date_and_available() {
        let offline = update_state_from_check_result(&UpdateCheckResult {
            status: "offline".to_owned(),
            current_version: "0.2.14".to_owned(),
            latest_version: None,
            tag_name: None,
            release_url: "https://github.com/WhinoDo/pensieve/releases/latest".to_owned(),
            download_url: None,
            asset_name: None,
            notes: None,
            update_mode: None,
            hot_update: None,
            hot_update_fallback_reason: None,
            source: None,
        });
        assert_eq!(offline.phase, "offline");
        assert_eq!(offline.current_version, "0.2.14");

        let avail = update_state_from_check_result(&UpdateCheckResult {
            status: "available".to_owned(),
            current_version: "0.2.14".to_owned(),
            latest_version: Some("0.2.15".to_owned()),
            tag_name: Some("v0.2.15".to_owned()),
            release_url: "https://github.com/WhinoDo/pensieve/releases/tag/v0.2.15".to_owned(),
            download_url: Some(
                "https://github.com/WhinoDo/pensieve/releases/download/v0.2.15/Pensieve.dmg"
                    .to_owned(),
            ),
            asset_name: Some("Pensieve.dmg".to_owned()),
            notes: Some("Release notes".to_owned()),
            update_mode: Some("installer".to_owned()),
            hot_update: None,
            hot_update_fallback_reason: None,
            source: Some("github".to_owned()),
        });
        assert_eq!(avail.phase, "available");
        assert_eq!(avail.latest_version.as_deref(), Some("0.2.15"));
        assert_eq!(avail.update_mode.as_deref(), Some("installer"));
    }

    #[test]
    fn runtime_update_mirror_resolves_env_override_file_and_compiled_defaults() {
        let dir = tempfile::tempdir().expect("tempdir");
        let empty_env = HashMap::new();

        // 1. Compiled fallback works when HTTPS and rejects HTTP
        let (m, p) = resolve_runtime_update_mirror(
            Some(dir.path()),
            Some(&empty_env),
            Some("https://mirror.example.test/latest.json"),
            Some("https://site.example.test/pensieve.html"),
        );
        assert_eq!(m.as_deref(), Some("https://mirror.example.test"));
        assert_eq!(
            p.as_deref(),
            Some("https://site.example.test/pensieve.html")
        );

        let (m_http, _) = resolve_runtime_update_mirror(
            Some(dir.path()),
            Some(&empty_env),
            Some("http://insecure.example.test"),
            None,
        );
        assert!(m_http.is_none());

        // 2. Bundled update-mirror.json overrides compiled default
        fs::write(
            dir.path().join(UPDATE_MIRROR_CONFIG_NAME),
            r#"{"mirrorBaseUrl":"https://file-mirror.example.test/","releasePageUrl":"https://file-site.example.test/dl"}"#,
        )
        .expect("write mirror config");
        let (m_file, p_file) = resolve_runtime_update_mirror(
            Some(dir.path()),
            Some(&empty_env),
            Some("https://mirror.example.test"),
            Some("https://site.example.test/pensieve.html"),
        );
        assert_eq!(m_file.as_deref(), Some("https://file-mirror.example.test"));
        assert_eq!(p_file.as_deref(), Some("https://file-site.example.test/dl"));

        // 3. Runtime env PENSIEVE_UPDATE_MIRROR_URL=off disables both file and compiled mirror
        let mut off_env = HashMap::new();
        off_env.insert("PENSIEVE_UPDATE_MIRROR_URL".to_owned(), "off".to_owned());
        let (m_off, p_off) = resolve_runtime_update_mirror(
            Some(dir.path()),
            Some(&off_env),
            Some("https://mirror.example.test"),
            Some("https://site.example.test/pensieve.html"),
        );
        assert_eq!(m_off.as_deref(), Some("off"));
        assert!(p_off.is_none());
    }
}
