//! Native Tauri v2 subwindow lifecycle (`model-settings`, `setup`), embedded HTML/JS asset
//! hosting under `/__desktop/*` (reusing `clients/desktop/` single-source UI), and static icon
//! asset reveal (`revealIconAsset`).

use std::env;
use std::path::{Path, PathBuf};
use std::process::Command;

use axum::body::Body;
use axum::http::{header, HeaderValue, Method, StatusCode};
use axum::response::{IntoResponse, Response};
use tauri::{AppHandle, Manager, WebviewUrl, WebviewWindowBuilder};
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

/// Opens (or focuses an already open) singleton native `"model-settings"` subwindow.
pub fn open_model_settings_window(
    app: &AppHandle,
    dark: bool,
    icon_tone: IconTone,
) -> Result<(), String> {
    if let Some(existing) = app.get_webview_window(MODEL_SETTINGS_WINDOW_LABEL) {
        let _ = existing.unminimize();
        let _ = existing.show();
        let _ = existing.set_focus();
        return Ok(());
    }

    let url_str = build_subwindow_url(
        platform_local_workspace_url(),
        MODEL_SETTINGS_PATH,
        &[
            ("theme", if dark { "dark" } else { "light" }),
            ("platform", node_platform_tag()),
        ],
    );
    let parsed = url_str
        .parse()
        .map_err(|e| format!("构造模型设置窗口地址失败: {e}"))?;

    let win = WebviewWindowBuilder::new(
        app,
        MODEL_SETTINGS_WINDOW_LABEL,
        WebviewUrl::CustomProtocol(parsed),
    )
    .title("Pensieve · 模型设置")
    .inner_size(580.0, 760.0)
    .min_inner_size(500.0, 560.0)
    .center()
    .initialization_script(MODEL_SETTINGS_INIT_SCRIPT)
    .on_navigation(|url| should_allow_subwindow_navigation(url.as_str(), MODEL_SETTINGS_PATH))
    .build()
    .map_err(|e| format!("无法打开模型设置窗口: {e}"))?;

    let png_bytes = match icon_tone {
        IconTone::Dark => EMBEDDED_ICON_DARK_PNG,
        IconTone::Light => EMBEDDED_ICON_LIGHT_PNG,
    };
    if let Ok(img) = tauri::image::Image::from_bytes(png_bytes) {
        let _ = win.set_icon(img);
    }
    let _ = win.set_focus();
    Ok(())
}

/// Opens (or focuses an already open) singleton native `"setup"` workspace switcher subwindow.
pub fn open_setup_window(
    app: &AppHandle,
    error_msg: Option<&str>,
    icon_tone: IconTone,
) -> Result<(), String> {
    if let Some(existing) = app.get_webview_window(SETUP_WINDOW_LABEL) {
        let _ = existing.unminimize();
        let _ = existing.show();
        let _ = existing.set_focus();
        return Ok(());
    }

    let params: Vec<(&str, &str)> = match error_msg.filter(|s| !s.trim().is_empty()) {
        Some(err) => vec![("error", err)],
        None => Vec::new(),
    };
    let url_str = build_subwindow_url(platform_local_workspace_url(), SETUP_PATH, &params);
    let parsed = url_str
        .parse()
        .map_err(|e| format!("构造数据位置窗口地址失败: {e}"))?;

    let win =
        WebviewWindowBuilder::new(app, SETUP_WINDOW_LABEL, WebviewUrl::CustomProtocol(parsed))
            .title("Pensieve · 数据位置")
            .inner_size(520.0, 610.0)
            .min_inner_size(440.0, 540.0)
            .center()
            .initialization_script(SETUP_WINDOW_INIT_SCRIPT)
            .on_navigation(|url| should_allow_subwindow_navigation(url.as_str(), SETUP_PATH))
            .build()
            .map_err(|e| format!("无法打开数据位置窗口: {e}"))?;

    let png_bytes = match icon_tone {
        IconTone::Dark => EMBEDDED_ICON_DARK_PNG,
        IconTone::Light => EMBEDDED_ICON_LIGHT_PNG,
    };
    if let Ok(img) = tauri::image::Image::from_bytes(png_bytes) {
        let _ = win.set_icon(img);
    }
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

fn reveal_path_in_os_file_manager(path: &Path) -> Result<(), String> {
    #[cfg(target_os = "macos")]
    {
        Command::new("/usr/bin/open")
            .arg("-R")
            .arg(path)
            .spawn()
            .map_err(|_| "无法在访达中打开静态图标文件".to_owned())?;
        Ok(())
    }
    #[cfg(target_os = "windows")]
    {
        Command::new("explorer.exe")
            .arg(format!("/select,{}", path.display()))
            .spawn()
            .map_err(|_| "无法在资源管理器中打开静态图标文件".to_owned())?;
        Ok(())
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        let target = path.parent().unwrap_or(path);
        Command::new("xdg-open")
            .arg(target)
            .spawn()
            .map_err(|_| "无法在文件管理器中打开图标目录".to_owned())?;
        Ok(())
    }
}

/// Opens a validated `http://` or `https://` URL (without credentials) in the user's system browser.
pub fn open_external_url(raw_url: &str) -> Result<(), String> {
    let parsed = url::Url::parse(raw_url.trim()).map_err(|_| "外部链接格式无效".to_owned())?;
    if !matches!(parsed.scheme(), "https" | "http")
        || !parsed.username().is_empty()
        || parsed.password().is_some()
    {
        return Err("仅允许打开无凭据的 HTTP/HTTPS 外部链接".to_owned());
    }

    #[cfg(target_os = "macos")]
    {
        Command::new("/usr/bin/open")
            .arg(parsed.as_str())
            .spawn()
            .map_err(|_| "无法打开系统浏览器".to_owned())?;
        Ok(())
    }
    #[cfg(target_os = "windows")]
    {
        Command::new("cmd")
            .args(["/C", "start", "", parsed.as_str()])
            .spawn()
            .map_err(|_| "无法打开系统浏览器".to_owned())?;
        Ok(())
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        Command::new("xdg-open")
            .arg(parsed.as_str())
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
