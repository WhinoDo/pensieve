//! Workspace URL normalization, local origin isolation, and navigation confinement policies.
//!
//! Achieves 100% behavioral parity with `clients/desktop/policy.js` while also supporting
//! Windows WebView2 custom protocol origin mapping (`http(s)://pensieve.localhost`).

use url::Url;

/// Canonical local workspace entry URL on macOS/Linux WebKit.
pub const LOCAL_WORKSPACE_URL: &str = "pensieve://app/";

/// Canonical local workspace entry URL on Windows WebView2 (mapped by Wry to `http://pensieve.localhost/`).
pub const WINDOWS_LOCAL_WORKSPACE_URL: &str = "pensieve://localhost/";

/// Runtime navigation URL for `WebviewWindow::navigate` on Windows WebView2
/// (Wry's `load_url` bypasses `apply_uri_work_around` and navigates WebView2 directly).
pub const WINDOWS_LOCAL_NAVIGATION_URL: &str = "http://pensieve.localhost/";

/// Exact `Origin` header values permitted to access the in-process local desktop bridge.
pub const PERMITTED_LOCAL_ORIGINS: [&str; 4] = [
    "pensieve://app",
    "pensieve://localhost",
    "http://pensieve.localhost",
    "https://pensieve.localhost",
];

/// Selects the local workspace custom-protocol entry URL for the target OS (`pensieve://localhost/` on Windows,
/// `pensieve://app/` on macOS/Linux).
#[must_use]
pub const fn local_workspace_url_for_os(is_windows: bool) -> &'static str {
    if is_windows {
        WINDOWS_LOCAL_WORKSPACE_URL
    } else {
        LOCAL_WORKSPACE_URL
    }
}

/// Returns the local workspace custom-protocol entry URL for the compiled platform.
#[must_use]
pub const fn platform_local_workspace_url() -> &'static str {
    local_workspace_url_for_os(cfg!(target_os = "windows"))
}

/// Selects the local workspace runtime navigation URL for `WebviewWindow::navigate`
/// (`http://pensieve.localhost/` on Windows WebView2, `pensieve://app/` on macOS/Linux).
#[must_use]
pub const fn local_navigation_url_for_os(is_windows: bool) -> &'static str {
    if is_windows {
        WINDOWS_LOCAL_NAVIGATION_URL
    } else {
        LOCAL_WORKSPACE_URL
    }
}

/// Returns the local workspace runtime navigation URL for the compiled platform.
#[must_use]
pub const fn platform_local_navigation_url() -> &'static str {
    local_navigation_url_for_os(cfg!(target_os = "windows"))
}

/// Returns `true` when `origin` is one of the exact permitted local WebView origins.
#[must_use]
pub fn is_permitted_local_origin(origin: &str) -> bool {
    PERMITTED_LOCAL_ORIGINS.contains(&origin)
}

fn has_non_http_scheme_prefix(value: &str) -> bool {
    if value.contains("://") {
        return true;
    }
    let lower = value.to_ascii_lowercase();
    for forbidden in [
        "file:",
        "data:",
        "javascript:",
        "mailto:",
        "about:",
        "blob:",
        "vbscript:",
        "pensieve:",
    ] {
        if lower.starts_with(forbidden) {
            return true;
        }
    }
    // Distinguish `host:8095/path` (host + numeric port) from `customscheme:payload`.
    if !value.starts_with('[') {
        if let Some((before_colon, after_colon)) = value.split_once(':') {
            let looks_like_scheme = !before_colon.is_empty()
                && !before_colon.contains('.')
                && before_colon
                    .chars()
                    .next()
                    .is_some_and(|c| c.is_ascii_alphabetic())
                && before_colon
                    .chars()
                    .all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.'));
            if looks_like_scheme {
                let port_part = after_colon.split('/').next().unwrap_or("");
                let is_numeric_port =
                    !port_part.is_empty() && port_part.chars().all(|c| c.is_ascii_digit());
                if !is_numeric_port {
                    return true;
                }
            }
        }
    }
    false
}

fn authority_slice(raw_url: &str) -> &str {
    let after_scheme = raw_url.split_once("://").map_or(raw_url, |(_, rest)| rest);
    let end = after_scheme
        .find(['/', '?', '#'])
        .unwrap_or(after_scheme.len());
    &after_scheme[..end]
}

/// Normalizes a remote Pensieve server URL matching `clients/desktop/policy.js::normalizeServerUrl`.
///
/// - Defaults omitted schemes to `https://` while preserving deployment subpaths with a trailing `/`.
/// - Rejects `file:`, `javascript:`, `data:`, `mailto:`, credentials, query strings, and fragments
///   with clear Chinese error messages.
pub fn normalize_server_url(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err("请填写服务器地址".to_owned());
    }

    let lower = trimmed.to_ascii_lowercase();
    let candidate = if lower.starts_with("http://") || lower.starts_with("https://") {
        trimmed.to_owned()
    } else {
        if has_non_http_scheme_prefix(trimmed) {
            return Err("仅支持 HTTP 或 HTTPS 服务器地址".to_owned());
        }
        format!("https://{trimmed}")
    };

    let mut url = Url::parse(&candidate).map_err(|_| "服务器地址格式不正确".to_owned())?;
    let auth = authority_slice(&candidate);
    if !matches!(url.scheme(), "http" | "https")
        || url.host_str().is_none_or(str::is_empty)
        || !url.username().is_empty()
        || url.password().is_some()
        || auth.contains('@')
        || url.query().is_some()
        || url.fragment().is_some()
        || candidate.contains('?')
        || candidate.contains('#')
    {
        return Err("服务器地址不能包含账号、密码、查询参数或锚点".to_owned());
    }

    let clean_path = url.path().trim_end_matches('/');
    let normalized_path = format!("{clean_path}/");
    url.set_path(&normalized_path);
    Ok(url.to_string())
}

/// Returns `true` if `raw` belongs to the local bundled desktop workspace origin
/// (`pensieve://app` or Windows WebView2 `http(s)://pensieve.localhost` without port or credentials).
#[must_use]
pub fn is_local_workspace_url(raw: &str) -> bool {
    let trimmed = raw.trim();
    let Ok(url) = Url::parse(trimmed) else {
        return false;
    };
    let auth = authority_slice(trimmed);
    if !url.username().is_empty()
        || url.password().is_some()
        || url.port().is_some()
        || auth.contains('@')
        || auth.contains(':')
    {
        return false;
    }
    match url.scheme() {
        "pensieve" => matches!(url.host_str(), Some("app" | "localhost")),
        "http" | "https" => url.host_str() == Some("pensieve.localhost"),
        _ => false,
    }
}

/// Checks whether `raw` shares the exact application origin boundary with `base`
/// (`clients/desktop/policy.js::sameAppURL`).
#[must_use]
pub fn same_app_url(raw: &str, base: &str) -> bool {
    if is_local_workspace_url(base) {
        return is_local_workspace_url(raw);
    }
    let (Ok(url), Ok(base_url)) = (Url::parse(raw), Url::parse(base)) else {
        return false;
    };
    let auth = authority_slice(raw);
    matches!(url.scheme(), "http" | "https")
        && matches!(base_url.scheme(), "http" | "https")
        && url.username().is_empty()
        && url.password().is_none()
        && !auth.contains('@')
        && url.scheme() == base_url.scheme()
        && url.host_str() == base_url.host_str()
        && url.port_or_known_default() == base_url.port_or_known_default()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn server_addresses_retain_deployment_paths_and_default_to_https() {
        assert_eq!(
            normalize_server_url(" example.com/pensieve ").expect("https default"),
            "https://example.com/pensieve/"
        );
        assert_eq!(
            normalize_server_url("http://127.0.0.1:8095/").expect("http loopback"),
            "http://127.0.0.1:8095/"
        );
        assert_eq!(
            normalize_server_url("localhost:8095/sub///").expect("host:port default https"),
            "https://localhost:8095/sub/"
        );

        for bad in [
            "",
            "   ",
            "file:///tmp/x",
            "javascript:alert(1)",
            "data:text/html,hi",
            "mailto:user@example.com",
            "ftp://example.com",
            "https://user:secret@example.com",
            "https://@example.com",
            "https://example.com/?token=x",
            "https://example.com?",
            "https://example.com/#x",
            "https://example.com#",
        ] {
            assert!(
                normalize_server_url(bad).is_err(),
                "expected error for {bad}"
            );
        }
    }

    #[test]
    fn navigation_confines_local_app_origin_and_remote_origins() {
        assert_eq!(local_workspace_url_for_os(false), "pensieve://app/");
        assert_eq!(local_workspace_url_for_os(true), "pensieve://localhost/");
        assert_eq!(local_navigation_url_for_os(false), "pensieve://app/");
        assert_eq!(
            local_navigation_url_for_os(true),
            "http://pensieve.localhost/"
        );
        assert!(is_permitted_local_origin("pensieve://app"));
        assert!(is_permitted_local_origin("pensieve://localhost"));
        assert!(is_permitted_local_origin("http://pensieve.localhost"));
        assert!(!is_permitted_local_origin("http://pensieve.app"));

        assert!(is_local_workspace_url("pensieve://app/write"));
        assert!(is_local_workspace_url("pensieve://app"));
        assert!(is_local_workspace_url("pensieve://localhost/write"));
        assert!(is_local_workspace_url("pensieve://localhost"));
        assert!(is_local_workspace_url("http://pensieve.localhost/write"));
        assert!(is_local_workspace_url(
            "https://pensieve.localhost/api/health"
        ));

        for bad in [
            "pensieve://other/",
            "pensieve://app:80/",
            "pensieve://localhost:80/",
            "pensieve://user@app/",
            "pensieve://user@localhost/",
            "http://pensieve.app/",
            "http://pensieve.localhost:8080/",
            "https://app/",
            "file:///tmp/a",
        ] {
            assert!(!is_local_workspace_url(bad), "must reject {bad}");
        }

        assert!(!same_app_url("pensieve://other/", "pensieve://app/"));
        assert!(same_app_url(
            "http://pensieve.localhost/write",
            "pensieve://app/"
        ));
        assert!(same_app_url(
            "http://pensieve.localhost/write",
            "pensieve://localhost/"
        ));
        assert!(same_app_url(
            "pensieve://localhost/write",
            "pensieve://app/"
        ));
        assert!(same_app_url(
            "https://a.test/pensieve/write",
            "https://a.test/pensieve/"
        ));
        assert!(!same_app_url("https://b.test/", "https://a.test/"));
        assert!(!same_app_url(
            "pensieve://app/api/backup",
            "https://a.test/pensieve/"
        ));
        assert!(!same_app_url(
            "pensieve://localhost/api/backup",
            "https://a.test/pensieve/"
        ));
        assert!(!same_app_url(
            "https://user@a.test/pensieve",
            "https://a.test/pensieve/"
        ));
    }
}
