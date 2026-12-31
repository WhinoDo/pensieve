//! Compiled-in WebView initialization scripts injected into Tauri v2 windows:
//! 1. [`MAIN_WORKSPACE_INIT_SCRIPT`]: local-origin-gated zero-buffering SSE `fetch` & `EventSource`
//!    interceptor (`desktop_sse_stream` / `desktop_sse_abort`) plus the complete
//!    `window.pensieveWorkspace` compatibility bridge (never exposed on remote server origins).
//! 2. [`MODEL_SETTINGS_INIT_SCRIPT`]: thin `window.pensieveDesktop` bridge strictly scoped to
//!    `/__desktop/model-settings.html`.
//! 3. [`SETUP_WINDOW_INIT_SCRIPT`]: thin `window.pensieveDesktop` bridge strictly scoped to
//!    `/__desktop/first-run.html`.

/// Injected into the `"main"` WebviewWindow via `WebviewWindowBuilder::initialization_script`.
pub const MAIN_WORKSPACE_INIT_SCRIPT: &str = include_str!("js/workspace_bridge.js");

/// Injected exclusively into the `"model-settings"` native subwindow.
pub const MODEL_SETTINGS_INIT_SCRIPT: &str = include_str!("js/model_settings_bridge.js");

/// Injected exclusively into the `"setup"` native subwindow (`/__desktop/first-run.html`).
pub const SETUP_WINDOW_INIT_SCRIPT: &str = include_str!("js/setup_bridge.js");

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn workspace_bridge_exposes_all_eleven_electron_parity_methods_with_origin_guard() {
        for method in [
            "setTheme(",
            "getIconPreference(",
            "setIconPreference(",
            "revealIconAsset(",
            "onIconPreference(",
            "openModelSettings(",
            "getUpdateState(",
            "checkForUpdates(",
            "applyUpdate(",
            "onUpdateState(",
            "onCommand(",
        ] {
            assert!(
                MAIN_WORKSPACE_INIT_SCRIPT.contains(method),
                "missing workspace method {method}"
            );
        }
        assert!(MAIN_WORKSPACE_INIT_SCRIPT.contains("if (!isLocalDesktopOrigin(loc)) return;"));
        assert!(MAIN_WORKSPACE_INIT_SCRIPT.contains("desktop_sse_stream"));
        assert!(MAIN_WORKSPACE_INIT_SCRIPT.contains("desktop_sse_abort"));
        assert!(MAIN_WORKSPACE_INIT_SCRIPT.contains("PensieveTauriEventSource"));
    }

    #[test]
    fn subwindow_bridges_are_strictly_scoped_to_their_own_pages() {
        assert!(MODEL_SETTINGS_INIT_SCRIPT
            .contains("loc.pathname !== '/__desktop/model-settings.html'"));
        assert!(MODEL_SETTINGS_INIT_SCRIPT.contains("desktop_get_model_config"));
        assert!(MODEL_SETTINGS_INIT_SCRIPT.contains("desktop_save_model_config"));
        assert!(MODEL_SETTINGS_INIT_SCRIPT.contains("desktop_test_model_config"));
        assert!(MODEL_SETTINGS_INIT_SCRIPT.contains("desktop_clear_model_config"));
        assert!(MODEL_SETTINGS_INIT_SCRIPT.contains("desktop_close_model_settings"));
        assert!(MODEL_SETTINGS_INIT_SCRIPT.contains("desktop_restart"));
        assert!(!MODEL_SETTINGS_INIT_SCRIPT.contains("pensieveWorkspace"));

        assert!(SETUP_WINDOW_INIT_SCRIPT.contains("loc.pathname !== '/__desktop/first-run.html'"));
        assert!(SETUP_WINDOW_INIT_SCRIPT.contains("desktop_get_config"));
        assert!(SETUP_WINDOW_INIT_SCRIPT.contains("desktop_switch_workspace"));
        assert!(!SETUP_WINDOW_INIT_SCRIPT.contains("desktop_save_model_config"));
        assert!(!SETUP_WINDOW_INIT_SCRIPT.contains("pensieveWorkspace"));
    }
}
