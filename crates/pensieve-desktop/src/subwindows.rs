//! Native Tauri v2 subwindow lifecycle (`model-settings`, `setup`), embedded HTML/JS asset
//! hosting under `/__desktop/*` (reusing `clients/desktop/` single-source UI), and static icon
//! asset reveal (`revealIconAsset`).

use std::env;
use std::path::{Path, PathBuf};
use std::process::Command;

use axum::body::Body;
use axum::http::{header, HeaderValue, Method, StatusCode};
use axum::response::{IntoResponse, Response};
use tauri::{AppHandle, Manager, Theme, WebviewUrl, WebviewWindow, WebviewWindowBuilder};
use url::form_urlencoded;

use crate::init_scripts::{MODEL_SETTINGS_INIT_SCRIPT, SETUP_WINDOW_INIT_SCRIPT};
use crate::policy::{is_local_workspace_url, platform_local_workspace_url};
use crate::static_assets::parse_and_validate_local_uri;
use crate::window_state::IconTone;

pub const MODEL_SETTINGS_WINDOW_LABEL: &str = "model-settings";
pub const SETUP_WINDOW_LABEL: &str = "setup";

pub const MODEL_SETTINGS_PATH: &str = "/__desktop/model-settings.html";
pub const SETUP_PATH: &str = "/__desktop/first-run.html";

/// Strict CSP matching `clients/desktop/{model-settings,first-run}.html` meta tags.
pub const SUBWINDOW_STRICT_CSP: &str = "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'";

const EMBEDDED_MODEL_SETTINGS_HTML: &[u8] =
    include_bytes!("../../../clients/desktop/model-settings.html");
const EMBEDDED_MODEL_SETTINGS_JS: &[u8] =
    include_bytes!("../../../clients/desktop/model-settings-window.js");
const EMBEDDED_PROVIDER_PRESETS_JS: &[u8] =
    include_bytes!("../../../clients/desktop/provider-presets.js");
const EMBEDDED_FIRST_RUN_HTML: &[u8] = include_bytes!("../../../clients/desktop/first-run.html");
const EMBEDDED_FIRST_RUN_JS: &[u8] = include_bytes!("../../../clients/desktop/first-run.js");

pub(crate) const EMBEDDED_ICON_DARK_PNG: &[u8] = include_bytes!("../icons/icon.png");
pub(crate) const EMBEDDED_ICON_LIGHT_PNG: &[u8] = include_bytes!("../icons/icon-light.png");

/// Serves one of the allowlisted `/__desktop/*` subwindow assets from compiled-in bytes.
#[must_use]
pub fn serve_subwindow_asset(method: &Method, clean_path: &str) -> Response {
    if !matches!(*method, Method::GET | Method::HEAD) {
        return plain_subwindow_error(StatusCode::METHOD_NOT_ALLOWED, "Method Not Allowed");
    }

    let asset = match clean_path {
        "/__desktop/model-settings.html" => {
            Some((EMBEDDED_MODEL_SETTINGS_HTML, "text/html; charset=utf-8"))
        }
        "/__desktop/model-settings-window.js" => Some((
            EMBEDDED_MODEL_SETTINGS_JS,
            "application/javascript; charset=utf-8",
        )),
        "/__desktop/provider-presets.js" => Some((
            EMBEDDED_PROVIDER_PRESETS_JS,
            "application/javascript; charset=utf-8",
        )),
        "/__desktop/first-run.html" => Some((EMBEDDED_FIRST_RUN_HTML, "text/html; charset=utf-8")),
        "/__desktop/first-run.js" => Some((
            EMBEDDED_FIRST_RUN_JS,
            "application/javascript; charset=utf-8",
        )),
        _ => None,
    };

    let Some((bytes, mime)) = asset else {
        return plain_subwindow_error(StatusCode::NOT_FOUND, "Not found");
    };

    let body = if *method == Method::HEAD {
        Body::empty()
    } else {
        Body::from(bytes)
    };
    (
        StatusCode::OK,
        [
            (header::CONTENT_TYPE, HeaderValue::from_static(mime)),
            (header::CACHE_CONTROL, HeaderValue::from_static("no-store")),
            (
                header::CONTENT_SECURITY_POLICY,
                HeaderValue::from_static(SUBWINDOW_STRICT_CSP),
            ),
        ],
        body,
    )
        .into_response()
}

fn plain_subwindow_error(status: StatusCode, msg: &'static str) -> Response {
    (
        status,
        [
            (
                header::CONTENT_TYPE,
                HeaderValue::from_static("text/plain; charset=utf-8"),
            ),
            (
                header::CONTENT_SECURITY_POLICY,
                HeaderValue::from_static(SUBWINDOW_STRICT_CSP),
            ),
        ],
        msg,
    )
        .into_response()
}

/// Validates that a subwindow navigation remains strictly on its designated `/__desktop/*.html`
/// document under a permitted local workspace origin.
#[must_use]
pub fn should_allow_subwindow_navigation(target_url: &str, expected_page: &str) -> bool {
    if !is_local_workspace_url(target_url) {
        return false;
    }
    matches!(
        parse_and_validate_local_uri(target_url),
        Ok((clean_path, _)) if clean_path == expected_page
    )
}

/// Builds a subwindow custom-protocol URL with safely encoded query parameters.
#[must_use]
pub fn build_subwindow_url(base_url: &str, page_path: &str, params: &[(&str, &str)]) -> String {
    let base = base_url.trim_end_matches('/');
    let rel = page_path.trim_start_matches('/');
    if params.is_empty() {
        return format!("{base}/{rel}");
    }
    let mut serializer = form_urlencoded::Serializer::new(String::new());
    for (k, v) in params {
        serializer.append_pair(k, v);
    }
    format!("{base}/{rel}?{}", serializer.finish())
}

fn node_platform_tag() -> &'static str {
    if cfg!(target_os = "macos") {
        "darwin"
    } else if cfg!(target_os = "windows") {
        "win32"
    } else {
        "linux"
    }
}

/// Resolves a Tauri [`Theme`] override (`None` follows OS appearance when `mode == Some("system")`).
#[must_use]
pub fn resolve_native_window_theme(theme: Option<&str>, mode: Option<&str>) -> Option<Theme> {
    if mode == Some("system") {
        return None;
    }
    match theme {
        Some("dark") => Some(Theme::Dark),
        Some("light") => Some(Theme::Light),
        _ => None,
    }
}

/// Applies the resolved light/dark/system native window appearance to all open windows.
pub fn apply_theme_to_all_windows(app: &AppHandle, theme: Option<&str>, mode: Option<&str>) {
    let target = resolve_native_window_theme(theme, mode);
    for win in app.webview_windows().values() {
        let _ = win.set_theme(target);
    }
}

/// Applies the selected light/dark icon to all currently open desktop windows.
pub fn apply_icon_tone_to_all_windows(app: &AppHandle, tone: IconTone) {
    let png_bytes = match tone {
        IconTone::Dark => EMBEDDED_ICON_DARK_PNG,
        IconTone::Light => EMBEDDED_ICON_LIGHT_PNG,
    };
    for win in app.webview_windows().values() {
        if let Ok(img) = tauri::image::Image::from_bytes(png_bytes) {
            let _ = win.set_icon(img);
        }
    }
}

fn apply_subwindow_icon(win: &WebviewWindow, icon_tone: IconTone) {
    let png_bytes = match icon_tone {
        IconTone::Dark => EMBEDDED_ICON_DARK_PNG,
        IconTone::Light => EMBEDDED_ICON_LIGHT_PNG,
    };
    if let Ok(img) = tauri::image::Image::from_bytes(png_bytes) {
        let _ = win.set_icon(img);
    }
}

/// Opens (or focuses an already open) singleton native `"model-settings"` subwindow.
pub fn open_model_settings_window(
    app: &AppHandle,
    dark: bool,
    theme_mode: Option<&str>,
    icon_tone: IconTone,
) -> Result<(), String> {
    if let Some(existing) = app.get_webview_window(MODEL_SETTINGS_WINDOW_LABEL) {
        let _ = existing.unminimize();
        let _ = existing.show();
        let _ = existing.set_focus();
        return Ok(());
    }

    let theme_str = if dark { "dark" } else { "light" };
    let url_str = build_subwindow_url(
        platform_local_workspace_url(),
        MODEL_SETTINGS_PATH,
        &[("theme", theme_str), ("platform", node_platform_tag())],
    );
    let parsed = url_str
        .parse()
        .map_err(|e| format!("构造模型设置窗口地址失败: {e}"))?;

    let builder = WebviewWindowBuilder::new(
        app,
        MODEL_SETTINGS_WINDOW_LABEL,
        WebviewUrl::CustomProtocol(parsed),
    )
    .title("Pensieve · 模型设置")
    .inner_size(580.0, 740.0)
    .min_inner_size(500.0, 560.0)
    .center()
    .theme(resolve_native_window_theme(Some(theme_str), theme_mode))
    .initialization_script(MODEL_SETTINGS_INIT_SCRIPT)
    .on_navigation(|url| should_allow_subwindow_navigation(url.as_str(), MODEL_SETTINGS_PATH))
    .on_new_window(|_url, _features| tauri::webview::NewWindowResponse::Deny);

    #[cfg(target_os = "macos")]
    let builder = builder
        .title_bar_style(tauri::TitleBarStyle::Overlay)
        .hidden_title(true)
        .traffic_light_position(tauri::LogicalPosition::new(14.0, 22.0));

    let win = builder
        .build()
        .map_err(|e| format!("无法打开模型设置窗口: {e}"))?;

    apply_subwindow_icon(&win, icon_tone);
    let _ = win.set_focus();
    Ok(())
}

/// Opens (or focuses an already open) singleton native `"setup"` workspace switcher subwindow.
pub fn open_setup_window(
    app: &AppHandle,
    error_msg: Option<&str>,
    dark: bool,
    theme_mode: Option<&str>,
    icon_tone: IconTone,
) -> Result<(), String> {
    if let Some(existing) = app.get_webview_window(SETUP_WINDOW_LABEL) {
        let _ = existing.unminimize();
        let _ = existing.show();
        let _ = existing.set_focus();
        return Ok(());
    }

    let theme_str = if dark { "dark" } else { "light" };
    let mut params: Vec<(&str, &str)> = vec![("theme", theme_str)];
    if let Some(err) = error_msg.filter(|s| !s.trim().is_empty()) {
        params.push(("error", err));
    }
    let url_str = build_subwindow_url(platform_local_workspace_url(), SETUP_PATH, &params);
    let parsed = url_str
        .parse()
        .map_err(|e| format!("构造数据位置窗口地址失败: {e}"))?;

    let win =
        WebviewWindowBuilder::new(app, SETUP_WINDOW_LABEL, WebviewUrl::CustomProtocol(parsed))
            .title("Pensieve · 数据位置")
            .inner_size(520.0, 572.0)
            .min_inner_size(440.0, 520.0)
            .center()
            .theme(resolve_native_window_theme(Some(theme_str), theme_mode))
            .initialization_script(SETUP_WINDOW_INIT_SCRIPT)
            .on_navigation(|url| should_allow_subwindow_navigation(url.as_str(), SETUP_PATH))
            .on_new_window(|_url, _features| tauri::webview::NewWindowResponse::Deny)
            .build()
            .map_err(|e| format!("无法打开数据位置窗口: {e}"))?;

    apply_subwindow_icon(&win, icon_tone);
    let _ = win.set_focus();
    Ok(())
}

/// Static icon filename for the compiled OS (`icon[-light].icns` on macOS, `.ico` on Windows, `.png` on Linux).
#[must_use]
pub const fn static_icon_filename(tone: IconTone) -> &'static str {
    if cfg!(target_os = "macos") {
        match tone {
            IconTone::Dark => "icon.icns",
            IconTone::Light => "icon-light.icns",
        }
    } else if cfg!(target_os = "windows") {
        match tone {
            IconTone::Dark => "icon.ico",
            IconTone::Light => "icon-light.ico",
        }
    } else {
        match tone {
            IconTone::Dark => "icon.png",
            IconTone::Light => "icon-light.png",
        }
    }
}

/// Resolves the static icon file path from packaged `resource_dir` or development fallback directories.
#[must_use]
pub fn resolve_static_icon_asset_path(
    tone: IconTone,
    resource_dir: Option<&Path>,
    extra_roots: &[PathBuf],
) -> Option<PathBuf> {
    let filename = static_icon_filename(tone);
    let mut candidates = Vec::new();
    if let Some(res_dir) = resource_dir {
        candidates.push(res_dir.join("icons").join(filename));
        candidates.push(res_dir.join(filename));
    }
    for root in extra_roots {
        candidates.push(root.join("icons").join(filename));
        candidates.push(
            root.join("crates")
                .join("pensieve-desktop")
                .join("icons")
                .join(filename),
        );
        candidates.push(
            root.join("clients")
                .join("desktop")
                .join("build")
                .join(filename),
        );
        candidates.push(root.join(filename));
    }
    candidates.into_iter().find(|p| p.is_file())
}

/// Locates and reveals the requested light/dark static icon asset in Finder / Explorer / file manager.
pub fn reveal_static_icon_asset(app: &AppHandle, tone: IconTone) -> Result<PathBuf, String> {
    let resource_dir = app.path().resource_dir().ok();
    let mut extra_roots = Vec::new();
    if let Ok(cwd) = env::current_dir() {
        extra_roots.push(cwd);
    }
    if let Ok(exe) = env::current_exe() {
        for anc in exe.ancestors().skip(1).take(6) {
            extra_roots.push(anc.to_path_buf());
        }
    }
    let Some(icon_path) =
        resolve_static_icon_asset_path(tone, resource_dir.as_deref(), &extra_roots)
    else {
        return Err("未找到对应的静态图标文件".to_owned());
    };

    if env::var("PENSIEVE_TEST_NO_REVEAL")
        .ok()
        .is_some_and(|v| v.trim() == "1")
    {
        return Ok(icon_path);
    }

    reveal_path_in_os_file_manager(&icon_path)?;
    Ok(icon_path)
}

pub(crate) fn reveal_path_in_os_file_manager(path: &Path) -> Result<(), String> {
    #[cfg(target_os = "macos")]
    {
        Command::new("/usr/bin/open")
            .arg("-R")
            .arg(path)
            .spawn()
            .map_err(|_| "无法在访达中打开目标文件".to_owned())?;
        Ok(())
    }
    #[cfg(target_os = "windows")]
    {
        Command::new("explorer.exe")
            .arg(format!("/select,{}", path.display()))
            .spawn()
            .map_err(|_| "无法在资源管理器中打开目标文件".to_owned())?;
        Ok(())
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        let target = path.parent().unwrap_or(path);
        Command::new("xdg-open")
            .arg(target)
            .spawn()
            .map_err(|_| "无法在文件管理器中打开目标目录".to_owned())?;
        Ok(())
    }
}

/// Opens the local data directory (`<user_data_dir>/local`) in Finder / Explorer / file manager.
pub fn open_local_data_dir(user_data_dir: &Path) -> Result<PathBuf, String> {
    let local_dir = user_data_dir.join("local");
    crate::window_state::ensure_dir_0700(&local_dir)
        .map_err(|_| "无法访问本机数据目录".to_owned())?;
    if env::var("PENSIEVE_TEST_NO_REVEAL")
        .ok()
        .is_some_and(|v| v.trim() == "1")
    {
        return Ok(local_dir);
    }
    #[cfg(target_os = "macos")]
    {
        Command::new("/usr/bin/open")
            .arg(&local_dir)
            .spawn()
            .map_err(|_| "无法在访达中打开本机数据文件夹".to_owned())?;
    }
    #[cfg(target_os = "windows")]
    {
        Command::new("explorer.exe")
            .arg(&local_dir)
            .spawn()
            .map_err(|_| "无法在资源管理器中打开本机数据文件夹".to_owned())?;
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        Command::new("xdg-open")
            .arg(&local_dir)
            .spawn()
            .map_err(|_| "无法在文件管理器中打开本机数据文件夹".to_owned())?;
    }
    Ok(local_dir)
}

/// Validates whether `raw_url` is a safe external link (`http://`, `https://`, or `mailto:` without credentials/controls).
#[must_use]
pub fn validate_external_url(raw_url: &str) -> Option<String> {
    let trimmed = raw_url.trim();
    if trimmed.is_empty()
        || trimmed.len() > 2048
        || trimmed.chars().any(|c| (c as u32) <= 0x1f || c == '\x7f')
    {
        return None;
    }
    let parsed = url::Url::parse(trimmed).ok()?;
    match parsed.scheme() {
        "https" | "http" => {
            if !parsed.username().is_empty()
                || parsed.password().is_some()
                || parsed.host_str().is_none_or(str::is_empty)
            {
                return None;
            }
            Some(parsed.as_str().to_owned())
        }
        "mailto" => {
            let body = parsed.path().trim();
            if body.is_empty() || !body.contains('@') {
                return None;
            }
            Some(parsed.as_str().to_owned())
        }
        _ => None,
    }
}

/// Opens a validated `http://`, `https://`, or `mailto:` URL (without credentials) in the user's system browser / mail client.
pub fn open_external_url(raw_url: &str) -> Result<(), String> {
    let Some(safe_url) = validate_external_url(raw_url) else {
        return Err("仅允许打开无凭据的 HTTP/HTTPS/mailto 外部链接".to_owned());
    };

    if env::var("PENSIEVE_TEST_NO_REVEAL")
        .ok()
        .is_some_and(|v| v.trim() == "1")
    {
        return Ok(());
    }

    #[cfg(target_os = "macos")]
    {
        Command::new("/usr/bin/open")
            .arg(&safe_url)
            .spawn()
            .map_err(|_| "无法打开系统浏览器".to_owned())?;
        Ok(())
    }
    #[cfg(target_os = "windows")]
    {
        Command::new("cmd")
            .args(["/C", "start", "", &safe_url])
            .spawn()
            .map_err(|_| "无法打开系统浏览器".to_owned())?;
        Ok(())
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        Command::new("xdg-open")
            .arg(&safe_url)
            .spawn()
            .map_err(|_| "无法打开系统浏览器".to_owned())?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use tempfile::tempdir;

    #[test]
    fn serves_embedded_subwindow_assets_with_strict_csp_and_rejects_unknown_paths() {
        for (path, expected_mime) in [
            ("/__desktop/model-settings.html", "text/html; charset=utf-8"),
            (
                "/__desktop/model-settings-window.js",
                "application/javascript; charset=utf-8",
            ),
            (
                "/__desktop/provider-presets.js",
                "application/javascript; charset=utf-8",
            ),
            ("/__desktop/first-run.html", "text/html; charset=utf-8"),
            (
                "/__desktop/first-run.js",
                "application/javascript; charset=utf-8",
            ),
        ] {
            let resp = serve_subwindow_asset(&Method::GET, path);
            assert_eq!(resp.status(), StatusCode::OK, "expected 200 for {path}");
            assert_eq!(
                resp.headers()
                    .get(header::CONTENT_TYPE)
                    .and_then(|v| v.to_str().ok()),
                Some(expected_mime)
            );
            assert_eq!(
                resp.headers()
                    .get(header::CONTENT_SECURITY_POLICY)
                    .and_then(|v| v.to_str().ok()),
                Some(SUBWINDOW_STRICT_CSP)
            );
        }

        assert_eq!(
            serve_subwindow_asset(&Method::POST, "/__desktop/model-settings.html").status(),
            StatusCode::METHOD_NOT_ALLOWED
        );
        assert_eq!(
            serve_subwindow_asset(&Method::GET, "/__desktop/secret.js").status(),
            StatusCode::NOT_FOUND
        );
    }

    #[test]
    fn confines_subwindow_navigation_and_builds_safe_urls() {
        let model_url = build_subwindow_url(
            "pensieve://app/",
            MODEL_SETTINGS_PATH,
            &[("theme", "dark"), ("platform", "darwin")],
        );
        assert_eq!(
            model_url,
            "pensieve://app/__desktop/model-settings.html?theme=dark&platform=darwin"
        );
        assert!(should_allow_subwindow_navigation(
            &model_url,
            MODEL_SETTINGS_PATH
        ));
        assert!(should_allow_subwindow_navigation(
            "http://pensieve.localhost/__desktop/model-settings.html?theme=light",
            MODEL_SETTINGS_PATH
        ));
        assert!(!should_allow_subwindow_navigation(
            "pensieve://app/__desktop/first-run.html",
            MODEL_SETTINGS_PATH
        ));
        assert!(!should_allow_subwindow_navigation(
            "https://evil.example/__desktop/model-settings.html",
            MODEL_SETTINGS_PATH
        ));

        let setup_url = build_subwindow_url(
            "pensieve://app/",
            SETUP_PATH,
            &[("error", "连接失败 & 请重试")],
        );
        assert!(should_allow_subwindow_navigation(&setup_url, SETUP_PATH));
        assert!(!should_allow_subwindow_navigation(
            "pensieve://app/write",
            SETUP_PATH
        ));
    }

    #[test]
    fn resolves_static_icon_assets_from_resource_dir_and_dev_fallbacks() {
        let dir = tempdir().expect("tempdir");
        let icons_dir = dir.path().join("icons");
        fs::create_dir_all(&icons_dir).expect("mkdir");
        let dark_file = icons_dir.join(static_icon_filename(IconTone::Dark));
        let light_file = icons_dir.join(static_icon_filename(IconTone::Light));
        fs::write(&dark_file, b"dark").expect("write dark");
        fs::write(&light_file, b"light").expect("write light");

        assert_eq!(
            resolve_static_icon_asset_path(IconTone::Dark, Some(dir.path()), &[]),
            Some(dark_file)
        );
        assert_eq!(
            resolve_static_icon_asset_path(IconTone::Light, Some(dir.path()), &[]),
            Some(light_file)
        );
        assert_eq!(
            resolve_static_icon_asset_path(IconTone::Dark, None, &[dir.path().to_path_buf()]),
            Some(icons_dir.join(static_icon_filename(IconTone::Dark)))
        );
    }
}
