//! Static `frontend/dist` asset serving for `pensieve://app/*` with pre-normalization
//! path-traversal rejection, symlink-escape blocking, accurate MIME types, SPA deep-link
//! fallback, and strict `Content-Security-Policy` header enforcement.

use std::path::{Path, PathBuf};

use axum::body::Body;
use axum::http::{header, HeaderValue, Method, StatusCode};
use axum::response::{IntoResponse, Response};

/// Exact strict Content-Security-Policy matching `clients/desktop/local-service.js:116`.
pub const STRICT_DESKTOP_CSP: &str = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self' data:; img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; frame-src 'none'; base-uri 'self'; frame-ancestors 'none'";

fn percent_decode(raw: &str) -> Result<String, StatusCode> {
    let bytes = raw.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut idx = 0;
    while idx < bytes.len() {
        if bytes[idx] == b'%' {
            if idx + 2 >= bytes.len() {
                return Err(StatusCode::BAD_REQUEST);
            }
            let hi = (bytes[idx + 1] as char)
                .to_digit(16)
                .ok_or(StatusCode::BAD_REQUEST)?;
            let lo = (bytes[idx + 2] as char)
                .to_digit(16)
                .ok_or(StatusCode::BAD_REQUEST)?;
            let decoded = u8::try_from((hi << 4) | lo).map_err(|_| StatusCode::BAD_REQUEST)?;
            if decoded == 0 {
                return Err(StatusCode::FORBIDDEN);
            }
            out.push(decoded);
            idx += 3;
        } else {
            if bytes[idx] == 0 {
                return Err(StatusCode::FORBIDDEN);
            }
            out.push(bytes[idx]);
            idx += 1;
        }
    }
    String::from_utf8(out).map_err(|_| StatusCode::BAD_REQUEST)
}

fn strip_supported_local_origin(raw_uri: &str) -> Option<&str> {
    let trimmed = raw_uri.trim();
    for prefix in [
        "pensieve://app",
        "pensieve://localhost",
        "http://pensieve.localhost",
        "https://pensieve.localhost",
    ] {
        if trimmed.len() >= prefix.len() && trimmed[..prefix.len()].eq_ignore_ascii_case(prefix) {
            let rest = &trimmed[prefix.len()..];
            if rest.is_empty() || rest.starts_with(['/', '?', '#']) {
                return Some(rest);
            }
        }
    }
    None
}

/// Parses and validates a raw `pensieve://app/*` (or `http(s)://pensieve.localhost/*`) URI
/// **before** any WHATWG dot-segment collapsing so path-traversal attempts like
/// `pensieve://app/../../Cargo.toml` or `pensieve://app/%2e%2e/Cargo.toml` are strictly rejected
/// with `403 Forbidden`.
pub fn parse_and_validate_local_uri(raw_uri: &str) -> Result<(String, Option<String>), StatusCode> {
    let Some(after_origin) = strip_supported_local_origin(raw_uri) else {
        return Err(StatusCode::NOT_FOUND);
    };

    let without_fragment = after_origin
        .split_once('#')
        .map_or(after_origin, |(before, _)| before);
    let (raw_path, raw_query) = match without_fragment.split_once('?') {
        Some((p, q)) => (p, (!q.is_empty()).then(|| q.to_owned())),
        None => (without_fragment, None),
    };

    if raw_path.contains(['\0', '\\']) {
        return Err(StatusCode::FORBIDDEN);
    }
    for seg in raw_path.split('/') {
        if seg == ".." {
            return Err(StatusCode::FORBIDDEN);
        }
    }

    let decoded = percent_decode(raw_path)?;
    if decoded.contains(['\0', '\\']) {
        return Err(StatusCode::FORBIDDEN);
    }

    let trailing_slash = raw_path.ends_with('/') && raw_path.len() > 1;
    let mut clean_segments: Vec<&str> = Vec::new();
    for seg in decoded.split('/') {
        if seg == ".." {
            return Err(StatusCode::FORBIDDEN);
        }
        if seg.is_empty() || seg == "." {
            continue;
        }
        clean_segments.push(seg);
    }

    let clean_path = if clean_segments.is_empty() {
        "/".to_owned()
    } else if trailing_slash {
        format!("/{}/", clean_segments.join("/"))
    } else {
        format!("/{}", clean_segments.join("/"))
    };

    Ok((clean_path, raw_query))
}

/// Maps static asset file extensions to accurate MIME types.
#[must_use]
pub fn guess_static_mime(path: &Path) -> &'static str {
    match path
        .extension()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_ascii_lowercase()
        .as_str()
    {
        "html" => "text/html; charset=utf-8",
        "js" | "mjs" => "application/javascript; charset=utf-8",
        "css" => "text/css; charset=utf-8",
        "svg" => "image/svg+xml",
        "png" => "image/png",
        "ico" => "image/x-icon",
        "woff2" => "font/woff2",
        "woff" => "font/woff",
        "json" | "map" => "application/json; charset=utf-8",
        "wasm" => "application/wasm",
        "jpg" | "jpeg" => "image/jpeg",
        "webp" => "image/webp",
        "txt" => "text/plain; charset=utf-8",
        _ => "application/octet-stream",
    }
}

pub(crate) fn apply_desktop_csp(resp: &mut Response) {
    resp.headers_mut().insert(
        header::CONTENT_SECURITY_POLICY,
        HeaderValue::from_static(STRICT_DESKTOP_CSP),
    );
}

fn plain_status_response(status: StatusCode, msg: &'static str) -> Response {
    let mut resp = (
        status,
        [(
            header::CONTENT_TYPE,
            HeaderValue::from_static("text/plain; charset=utf-8"),
        )],
        msg,
    )
        .into_response();
    apply_desktop_csp(&mut resp);
    resp
}

/// Embedded asset lookup callback backed by Tauri's compiled `AssetResolver` for packaged builds.
pub type EmbeddedAssetLookup = dyn Fn(&str) -> Option<(Vec<u8>, String)> + Send + Sync;

fn build_embedded_response(
    method: &Method,
    bytes: Vec<u8>,
    mime: &str,
    cache: &'static str,
) -> Response {
    let body = if *method == Method::HEAD {
        Body::empty()
    } else {
        Body::from(bytes)
    };
    let content_type = HeaderValue::from_str(mime)
        .unwrap_or_else(|_| HeaderValue::from_static("application/octet-stream"));
    let mut resp = (
        StatusCode::OK,
        [
            (header::CONTENT_TYPE, content_type),
            (header::CACHE_CONTROL, HeaderValue::from_static(cache)),
        ],
        body,
    )
        .into_response();
    apply_desktop_csp(&mut resp);
    resp
}

fn serve_embedded_static_asset(
    embedded: &EmbeddedAssetLookup,
    method: &Method,
    clean_path: &str,
) -> Response {
    let rel = clean_path.trim_start_matches('/');
    if !rel.is_empty() {
        for seg in rel.split('/').filter(|s| !s.is_empty()) {
            if seg == "." || seg == ".." || seg.contains(['\\', '\0', ':']) {
                return plain_status_response(StatusCode::FORBIDDEN, "Forbidden");
            }
        }
        if let Some((bytes, resolver_mime)) = embedded(rel) {
            let guessed = guess_static_mime(Path::new(rel));
            let is_html_fallback = guessed == "application/octet-stream"
                && resolver_mime
                    .trim()
                    .to_ascii_lowercase()
                    .starts_with("text/html");
            let mime = if is_html_fallback {
                "text/html; charset=utf-8"
            } else {
                guessed
            };
            let cache = if is_html_fallback {
                "no-cache"
            } else if rel.starts_with("assets/") {
                "max-age=31536000, immutable"
            } else {
                "max-age=3600"
            };
            return build_embedded_response(method, bytes, mime, cache);
        }
    }

    if let Some((html_bytes, _)) = embedded("index.html") {
        return build_embedded_response(method, html_bytes, "text/html; charset=utf-8", "no-cache");
    }
    plain_status_response(StatusCode::SERVICE_UNAVAILABLE, "前端入口 index.html 缺失")
}

/// Serves a static file from `frontend_dist` (or embedded Tauri assets when packaged) or falls back
/// to `index.html` for clean SPA routes, rejecting escaping symlinks with `403 Forbidden`.
pub async fn serve_static_asset_with_fallback(
    frontend_dist: Option<&Path>,
    embedded: Option<&EmbeddedAssetLookup>,
    method: &Method,
    clean_path: &str,
) -> Response {
    if !matches!(*method, Method::GET | Method::HEAD) {
        return plain_status_response(StatusCode::METHOD_NOT_ALLOWED, "Method Not Allowed");
    }

    if frontend_dist.is_none() {
        if let Some(lookup) = embedded {
            return serve_embedded_static_asset(lookup, method, clean_path);
        }
    }

    serve_static_asset(frontend_dist, method, clean_path).await
}

/// Serves a static file from `frontend_dist` or falls back to `index.html` for clean SPA routes,
/// rejecting escaping symlinks with `403 Forbidden`.
pub async fn serve_static_asset(
    frontend_dist: Option<&Path>,
    method: &Method,
    clean_path: &str,
) -> Response {
    if !matches!(*method, Method::GET | Method::HEAD) {
        return plain_status_response(StatusCode::METHOD_NOT_ALLOWED, "Method Not Allowed");
    }

    let Some(dist_dir) = frontend_dist else {
        return plain_status_response(
            StatusCode::SERVICE_UNAVAILABLE,
            "前端构建产物缺失：cd frontend && npm install && npm run build",
        );
    };

    let Ok(canon_dist) = tokio::fs::canonicalize(dist_dir).await else {
        return plain_status_response(StatusCode::SERVICE_UNAVAILABLE, "前端构建产物目录不可访问");
    };

    let rel = clean_path.trim_start_matches('/');
    if !rel.is_empty() {
        let mut cursor = canon_dist.clone();
        for seg in rel.split('/').filter(|s| !s.is_empty()) {
            if seg == "." || seg == ".." || seg.contains(['\\', '\0', ':']) {
                return plain_status_response(StatusCode::FORBIDDEN, "Forbidden");
            }
            cursor.push(seg);
            if let Ok(sym_meta) = tokio::fs::symlink_metadata(&cursor).await {
                if sym_meta.file_type().is_symlink() {
                    match tokio::fs::canonicalize(&cursor).await {
                        Ok(resolved) if resolved.starts_with(&canon_dist) => {}
                        _ => return plain_status_response(StatusCode::FORBIDDEN, "Forbidden"),
                    }
                }
            }
        }

        if let Ok(canon_cand) = tokio::fs::canonicalize(&cursor).await {
            if !canon_cand.starts_with(&canon_dist) {
                return plain_status_response(StatusCode::FORBIDDEN, "Forbidden");
            }
            let is_file = tokio::fs::metadata(&canon_cand)
                .await
                .is_ok_and(|m| m.is_file());
            if is_file {
                let Ok(bytes) = tokio::fs::read(&canon_cand).await else {
                    return plain_status_response(
                        StatusCode::INTERNAL_SERVER_ERROR,
                        "读取静态资源失败",
                    );
                };
                let mime = guess_static_mime(&canon_cand);
                let cache = if rel.starts_with("assets/") {
                    "max-age=31536000, immutable"
                } else {
                    "max-age=3600"
                };
                let body = if *method == Method::HEAD {
                    Body::empty()
                } else {
                    Body::from(bytes)
                };
                let mut resp = (
                    StatusCode::OK,
                    [
                        (header::CONTENT_TYPE, HeaderValue::from_static(mime)),
                        (header::CACHE_CONTROL, HeaderValue::from_static(cache)),
                    ],
                    body,
                )
                    .into_response();
                apply_desktop_csp(&mut resp);
                return resp;
            }
        }
    }

    // SPA deep-link fallback -> index.html
    let index_path: PathBuf = canon_dist.join("index.html");
    if let Ok(sym_meta) = tokio::fs::symlink_metadata(&index_path).await {
        if sym_meta.file_type().is_symlink() {
            match tokio::fs::canonicalize(&index_path).await {
                Ok(resolved) if resolved.starts_with(&canon_dist) => {}
                _ => return plain_status_response(StatusCode::FORBIDDEN, "Forbidden"),
            }
        }
    }
    let Ok(canon_index) = tokio::fs::canonicalize(&index_path).await else {
        return plain_status_response(StatusCode::SERVICE_UNAVAILABLE, "前端入口 index.html 缺失");
    };
    if !canon_index.starts_with(&canon_dist) {
        return plain_status_response(StatusCode::FORBIDDEN, "Forbidden");
    }
    let Ok(html_bytes) = tokio::fs::read(&canon_index).await else {
        return plain_status_response(StatusCode::INTERNAL_SERVER_ERROR, "读取前端入口失败");
    };
    let body = if *method == Method::HEAD {
        Body::empty()
    } else {
        Body::from(html_bytes)
    };
    let mut resp = (
        StatusCode::OK,
        [
            (
                header::CONTENT_TYPE,
                HeaderValue::from_static("text/html; charset=utf-8"),
            ),
            (header::CACHE_CONTROL, HeaderValue::from_static("no-cache")),
        ],
        body,
    )
        .into_response();
    apply_desktop_csp(&mut resp);
    resp
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_raw_and_encoded_path_traversal_before_normalization() {
        for bad in [
            "pensieve://app/../../Cargo.toml",
            "pensieve://app/../Cargo.toml",
            "pensieve://app/assets/../../Cargo.toml",
            "pensieve://app/%2e%2e/%2e%2e/Cargo.toml",
            "pensieve://app/foo\\bar",
            "pensieve://app/foo%00bar",
            "pensieve://localhost/../../Cargo.toml",
            "pensieve://localhost/%2e%2e/Cargo.toml",
        ] {
            assert_eq!(
                parse_and_validate_local_uri(bad),
                Err(StatusCode::FORBIDDEN),
                "expected 403 for {bad}"
            );
        }
        assert_eq!(
            parse_and_validate_local_uri("pensieve://other/api/health"),
            Err(StatusCode::NOT_FOUND)
        );
        assert_eq!(
            parse_and_validate_local_uri("pensieve://app/write?date=2026-12-30"),
            Ok(("/write".to_owned(), Some("date=2026-12-30".to_owned())))
        );
        assert_eq!(
            parse_and_validate_local_uri("pensieve://localhost/write?date=2026-12-30"),
            Ok(("/write".to_owned(), Some("date=2026-12-30".to_owned())))
        );
        assert_eq!(
            parse_and_validate_local_uri("pensieve://localhost"),
            Ok(("/".to_owned(), None))
        );
    }

    #[tokio::test]
    async fn embedded_spa_deep_link_never_serves_octet_stream_even_with_tauri_fallback_resolver() {
        const HTML: &[u8] = b"<!doctype html><div id=\"root\"></div>";

        // Case 1: Resolver mimics raw Tauri AssetResolver::get, which internally falls back to
        // `index.html` with `text/html` when asked for extensionless SPA routes like `"write"`.
        let tauri_fallback_resolver = |rel: &str| match rel {
            "assets/index.js" => Some((
                b"console.log(1);".to_vec(),
                "application/javascript".to_owned(),
            )),
            _ => Some((HTML.to_vec(), "text/html".to_owned())),
        };

        let write_resp = serve_static_asset_with_fallback(
            None,
            Some(&tauri_fallback_resolver),
            &Method::GET,
            "/write",
        )
        .await;
        assert_eq!(write_resp.status(), StatusCode::OK);
        assert_eq!(
            write_resp
                .headers()
                .get(header::CONTENT_TYPE)
                .and_then(|v| v.to_str().ok()),
            Some("text/html; charset=utf-8")
        );
        assert_eq!(
            write_resp
                .headers()
                .get(header::CACHE_CONTROL)
                .and_then(|v| v.to_str().ok()),
            Some("no-cache")
        );

        let js_resp = serve_static_asset_with_fallback(
            None,
            Some(&tauri_fallback_resolver),
            &Method::GET,
            "/assets/index.js",
        )
        .await;
        assert_eq!(js_resp.status(), StatusCode::OK);
        assert_eq!(
            js_resp
                .headers()
                .get(header::CONTENT_TYPE)
                .and_then(|v| v.to_str().ok()),
            Some("application/javascript; charset=utf-8")
        );
        assert_eq!(
            js_resp
                .headers()
                .get(header::CACHE_CONTROL)
                .and_then(|v| v.to_str().ok()),
            Some("max-age=31536000, immutable")
        );

        // Case 2: Exact-key resolver returns None for `/write`, hitting explicit index.html fallback.
        let exact_resolver = |rel: &str| match rel {
            "index.html" => Some((HTML.to_vec(), "text/html".to_owned())),
            _ => None,
        };
        let exact_resp =
            serve_static_asset_with_fallback(None, Some(&exact_resolver), &Method::GET, "/write")
                .await;
        assert_eq!(exact_resp.status(), StatusCode::OK);
        assert_eq!(
            exact_resp
                .headers()
                .get(header::CONTENT_TYPE)
                .and_then(|v| v.to_str().ok()),
            Some("text/html; charset=utf-8")
        );
        assert_eq!(
            exact_resp
                .headers()
                .get(header::CACHE_CONTROL)
                .and_then(|v| v.to_str().ok()),
            Some("no-cache")
        );
    }
}
