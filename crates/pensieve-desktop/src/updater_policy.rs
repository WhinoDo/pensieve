//! SemVer comparison, offline mode detection, Cloudflare mirror URL normalization,
//! and trusted GitHub/mirror download asset selection policies.

use std::cmp::Ordering;
use std::collections::HashMap;
use std::env;
use std::path::Path;

use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use url::Url;

/// Parsed Semantic Version (`major.minor.patch` + optional `prerelease`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SemverVersion {
    pub major: u64,
    pub minor: u64,
    pub patch: u64,
    pub prerelease: String,
    pub normalized: String,
}

/// Parses a SemVer string (stripping optional leading `v`/`V`) matching `update-checker.js::parseSemver`.
#[must_use]
pub fn parse_semver(raw: &str) -> Option<SemverVersion> {
    let trimmed = raw.trim();
    let cleaned = trimmed
        .strip_prefix('v')
        .or_else(|| trimmed.strip_prefix('V'))
        .unwrap_or(trimmed);
    let re =
        Regex::new(r"\A(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?\z").ok()?;
    let caps = re.captures(cleaned)?;
    let (major, minor, patch): (u64, u64, u64) = (
        caps.get(1)?.as_str().parse().ok()?,
        caps.get(2)?.as_str().parse().ok()?,
        caps.get(3)?.as_str().parse().ok()?,
    );
    let prerelease = caps
        .get(4)
        .map_or_else(String::new, |m| m.as_str().to_owned());
    let normalized = if prerelease.is_empty() {
        format!("{major}.{minor}.{patch}")
    } else {
        format!("{major}.{minor}.{patch}-{prerelease}")
    };
    Some(SemverVersion {
        major,
        minor,
        patch,
        prerelease,
        normalized,
    })
}

/// Compares two SemVer strings (`Some(Ordering::Greater)` if `a > b`, `None` if malformed).
#[must_use]
pub fn compare_versions(a: &str, b: &str) -> Option<Ordering> {
    let pa = parse_semver(a)?;
    let pb = parse_semver(b)?;
    match pa
        .major
        .cmp(&pb.major)
        .then(pa.minor.cmp(&pb.minor))
        .then(pa.patch.cmp(&pb.patch))
    {
        Ordering::Equal => {}
        non_eq => return Some(non_eq),
    }
    if pa.prerelease == pb.prerelease {
        return Some(Ordering::Equal);
    }
    if pa.prerelease.is_empty() {
        return Some(Ordering::Greater);
    }
    if pb.prerelease.is_empty() {
        return Some(Ordering::Less);
    }
    Some(pa.prerelease.cmp(&pb.prerelease))
}

/// Returns `true` when `PENSIEVE_OFFLINE` is `1`, `true`, `yes`, or `on`.
#[must_use]
pub fn is_offline_env(env_override: Option<&HashMap<String, String>>) -> bool {
    let raw = match env_override {
        Some(map) => map.get("PENSIEVE_OFFLINE").cloned().unwrap_or_default(),
        None => env::var("PENSIEVE_OFFLINE").unwrap_or_default(),
    };
    matches!(
        raw.trim().to_ascii_lowercase().as_str(),
        "1" | "true" | "yes" | "on"
    )
}

fn is_disabled_mirror_token(raw: &str) -> bool {
    matches!(
        raw.trim().to_ascii_lowercase().as_str(),
        "none" | "off" | "false" | "0" | "disabled"
    )
}

pub(crate) fn normalize_mirror_base_url_with_policy(
    raw: &str,
    allow_loopback_http: bool,
) -> String {
    let trimmed = raw.trim();
    if trimmed.is_empty() || is_disabled_mirror_token(trimmed) {
        return String::new();
    }
    let Ok(url) = Url::parse(trimmed) else {
        return String::new();
    };
    let scheme_ok = url.scheme() == "https"
        || (allow_loopback_http
            && url.scheme() == "http"
            && matches!(url.host_str(), Some("127.0.0.1" | "localhost")));
    if !scheme_ok
        || !url.username().is_empty()
        || url.password().is_some()
        || url.query().is_some()
        || url.fragment().is_some()
        || trimmed.contains('?')
        || trimmed.contains('#')
    {
        return String::new();
    }
    let origin = url.origin().ascii_serialization();
    let mut pathname = url.path().trim_end_matches('/').to_owned();
    if let Some(stripped) = pathname.strip_suffix("/latest.json") {
        pathname = stripped.to_owned();
    }
    format!("{origin}{pathname}")
}

/// Normalizes an HTTPS Cloudflare update mirror base URL (`update-checker.js::normalizeMirrorBaseUrl`).
#[must_use]
pub fn normalize_mirror_base_url(raw: &str) -> String {
    normalize_mirror_base_url_with_policy(raw, false)
}

/// Normalizes an HTTPS release page URL (`update-checker.js::normalizeHttpsPageUrl`).
#[must_use]
pub fn normalize_https_page_url(raw: &str) -> String {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return String::new();
    }
    let Ok(url) = Url::parse(trimmed) else {
        return String::new();
    };
    if url.scheme() != "https" || !url.username().is_empty() || url.password().is_some() {
        return String::new();
    }
    url.to_string()
}

/// Validates whether `raw` is a trusted release page URL.
#[must_use]
pub fn is_trusted_release_page_url(raw: &str, repo: &str, trusted_release_page_url: &str) -> bool {
    let Ok(url) = Url::parse(raw.trim()) else {
        return false;
    };
    if url.scheme() != "https" || !url.username().is_empty() || url.password().is_some() {
        return false;
    }
    if url
        .host_str()
        .is_some_and(|h| h.eq_ignore_ascii_case("github.com"))
    {
        let prefix = format!("/{}/releases", repo.to_ascii_lowercase());
        return url.path().to_ascii_lowercase().starts_with(&prefix);
    }
    let clean_trusted = normalize_https_page_url(trusted_release_page_url);
    if !clean_trusted.is_empty() {
        if let Ok(t_url) = Url::parse(&clean_trusted) {
            return url.origin() == t_url.origin();
        }
    }
    false
}

pub(crate) fn is_trusted_download_url_with_policy(
    raw: &str,
    repo: &str,
    mirror_base_url: &str,
    allow_loopback_http: bool,
) -> bool {
    let Ok(url) = Url::parse(raw.trim()) else {
        return false;
    };
    if !url.username().is_empty() || url.password().is_some() {
        return false;
    }
    let host = url.host_str().unwrap_or("").to_ascii_lowercase();
    if url.scheme() == "https"
        && matches!(
            host.as_str(),
            "github.com" | "objects.githubusercontent.com" | "release-assets.githubusercontent.com"
        )
    {
        if host == "github.com" {
            let expected = format!("/{}/releases/download/", repo.to_ascii_lowercase());
            return url.path().to_ascii_lowercase().starts_with(&expected)
                && !url.path().contains("..");
        }
        return !url.path().contains("..");
    }

    let clean_mirror = normalize_mirror_base_url_with_policy(mirror_base_url, allow_loopback_http);
    if !clean_mirror.is_empty() {
        if let Ok(m_url) = Url::parse(&clean_mirror) {
            if url.origin() != m_url.origin() {
                return false;
            }
            let base_path = m_url.path().trim_end_matches('/');
            let expected_prefix = format!("{base_path}/releases/");
            return url.path().starts_with(&expected_prefix) && !url.path().contains("..");
        }
    }
    false
}

/// Validates whether `raw` is a trusted HTTPS asset download URL (`github.com/<repo>/releases/download/*`,
/// GitHub release asset CDNs, or `<https_mirror>/releases/*` without `..`).
#[must_use]
pub fn is_trusted_download_url(raw: &str, repo: &str, mirror_base_url: &str) -> bool {
    is_trusted_download_url_with_policy(raw, repo, mirror_base_url, false)
}

/// Matched platform download asset `(name, url)`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DownloadAsset {
    pub name: String,
    pub url: String,
}

fn has_ext_ci(name: &str, expected: &str) -> bool {
    Path::new(name)
        .extension()
        .is_some_and(|ext| ext.eq_ignore_ascii_case(expected))
}

/// Selects the matching macOS (`.dmg`/`.zip`) or Windows (`.exe`) installer asset.
#[must_use]
pub fn select_download_asset(
    assets: &[Value],
    platform: &str,
    arch: &str,
    repo: &str,
    mirror_base_url: &str,
    allow_loopback_http: bool,
) -> Option<DownloadAsset> {
    let valid: Vec<(&str, &str)> = assets
        .iter()
        .filter_map(|item| {
            let name = item.get("name")?.as_str()?;
            let url = item.get("browser_download_url")?.as_str()?;
            is_trusted_download_url_with_policy(url, repo, mirror_base_url, allow_loopback_http)
                .then_some((name, url))
        })
        .collect();
    if valid.is_empty() {
        return None;
    }

    let pick = |pred: &dyn Fn(&str) -> bool| -> Option<DownloadAsset> {
        valid
            .iter()
            .find(|(name, _)| pred(&name.to_ascii_lowercase()))
            .map(|(n, u)| DownloadAsset {
                name: (*n).to_owned(),
                url: (*u).to_owned(),
            })
    };
    let target_arch = if matches!(arch, "arm64" | "aarch64") {
        "arm64"
    } else {
        "x64"
    };

    match platform {
        "darwin" | "macos" => pick(&|n| has_ext_ci(n, "dmg") && n.contains(target_arch))
            .or_else(|| pick(&|n| has_ext_ci(n, "zip") && n.contains(target_arch))),
        "win32" | "windows" => pick(&|n| has_ext_ci(n, "exe") && n.contains(target_arch))
            .or_else(|| pick(&|n| has_ext_ci(n, "exe") && n.contains("x64")))
            .or_else(|| pick(&|n| has_ext_ci(n, "exe"))),
        _ => None,
    }
}

pub(crate) fn select_mirror_platform_asset(
    platforms: Option<&Value>,
    platform: &str,
    arch: &str,
    repo: &str,
    mirror_base_url: &str,
    allow_loopback_http: bool,
) -> Option<DownloadAsset> {
    let key = match platform {
        "darwin" | "macos" if matches!(arch, "arm64" | "aarch64") => "mac-arm64",
        "darwin" | "macos" => "mac-x64",
        "win32" | "windows" => "win-x64",
        _ => return None,
    };
    let entry = platforms?.get(key)?.as_object()?;
    for (name_opt, url_opt) in [
        (entry.get("filename"), entry.get("url")),
        (entry.get("filename"), entry.get("fallback_url")),
        (entry.get("zip_filename"), entry.get("zip_url")),
        (entry.get("zip_filename"), entry.get("zip_fallback_url")),
    ] {
        let Some(name) = name_opt.and_then(Value::as_str).filter(|s| !s.is_empty()) else {
            continue;
        };
        let Some(url) = url_opt.and_then(Value::as_str).filter(|s| !s.is_empty()) else {
            continue;
        };
        if is_trusted_download_url_with_policy(url, repo, mirror_base_url, allow_loopback_http) {
            return Some(DownloadAsset {
                name: name.to_owned(),
                url: url.to_owned(),
            });
        }
    }
    None
}

pub(crate) fn summarize_release_notes(raw: &str, max_chars: usize) -> String {
    let normalized = raw.replace("\r\n", "\n").replace('\r', "\n");
    let cleaned: String = normalized
        .chars()
        .filter(|&c| {
            let cp = c as u32;
            cp == 0x09 || cp == 0x0a || (cp >= 0x20 && cp != 0x7f)
        })
        .collect();
    let trimmed = cleaned.trim();
    if trimmed.is_empty() || trimmed.chars().count() <= max_chars {
        return trimmed.to_owned();
    }
    let prefix: String = trimmed.chars().take(max_chars.saturating_sub(1)).collect();
    format!("{}…", prefix.trim_end())
}
