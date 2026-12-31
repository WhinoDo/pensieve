use serde_json::Value;
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

const HTTP_TIMEOUT_SECS: u64 = 30;

#[derive(Debug, thiserror::Error)]
pub enum ClientError {
    #[error("安全拦截：拒绝向非本机回环地址发送鉴权请求（{0}）")]
    NonLoopbackBlocked(String),
    #[error("本地回环 IPC 仅支持明文 http://127.0.0.1（当前未启用 TLS，拒绝 https://：{0}）")]
    TlsUnsupportedForLoopback(String),
    #[error("未设置环境变量 PENSIEVE_AGENT_TOKEN")]
    MissingToken,
    #[error("未发现正在运行的 Pensieve 桌面端或本地服务")]
    NotConfigured,
    #[error("HTTP {status}: {message}")]
    HttpStatus {
        status: u16,
        code: Option<String>,
        message: String,
    },
    #[error("无法连接到 Pensieve 本地服务（{url}）：{reason}")]
    Transport { url: String, reason: String },
    #[error("Pensieve 返回了非法 JSON 响应：{0}")]
    InvalidResponse(String),
}

pub fn is_loopback_host(host: &str) -> bool {
    matches!(
        host.trim().to_ascii_lowercase().as_str(),
        "127.0.0.1" | "localhost" | "::1"
    )
}

/// Strictly validates that `raw_url` uses plain loopback `http://` (rejecting `https://` cleanly
/// because `ureq` is compiled without TLS for local IPC), contains no userinfo (`@`),
/// no path/query/fragment ambiguity in authority, and targets `127.0.0.1`, `localhost`, or `::1`.
pub fn validate_loopback_base_url(raw_url: &str) -> Result<String, ClientError> {
    let trimmed = raw_url.trim().trim_end_matches('/');
    let (scheme, rest) = if let Some(r) = trimmed.strip_prefix("http://") {
        ("http", r)
    } else if let Some(r) = trimmed.strip_prefix("https://") {
        ("https", r)
    } else {
        return Err(ClientError::NonLoopbackBlocked(trimmed.to_string()));
    };

    if rest.is_empty()
        || rest.contains('@')
        || rest.contains('\\')
        || rest.contains('?')
        || rest.contains('#')
        || rest.chars().any(char::is_whitespace)
    {
        return Err(ClientError::NonLoopbackBlocked(trimmed.to_string()));
    }

    let authority = rest.split('/').next().unwrap_or("");
    let path_tail = &rest[authority.len()..];
    if !path_tail.is_empty() {
        return Err(ClientError::NonLoopbackBlocked(trimmed.to_string()));
    }

    let (host, port_opt) = if let Some(after_bracket) = authority.strip_prefix('[') {
        let Some((ipv6_host, after_close)) = after_bracket.split_once(']') else {
            return Err(ClientError::NonLoopbackBlocked(trimmed.to_string()));
        };
        if after_close.is_empty() {
            (ipv6_host, None)
        } else if let Some(port_str) = after_close.strip_prefix(':') {
            let port = port_str
                .parse::<u16>()
                .ok()
                .filter(|&p| p > 0)
                .ok_or_else(|| ClientError::NonLoopbackBlocked(trimmed.to_string()))?;
            (ipv6_host, Some(port))
        } else {
            return Err(ClientError::NonLoopbackBlocked(trimmed.to_string()));
        }
    } else if let Some((h, port_str)) = authority.rsplit_once(':') {
        if h.contains(':') {
            return Err(ClientError::NonLoopbackBlocked(trimmed.to_string()));
        }
        let port = port_str
            .parse::<u16>()
            .ok()
            .filter(|&p| p > 0)
            .ok_or_else(|| ClientError::NonLoopbackBlocked(trimmed.to_string()))?;
        (h, Some(port))
    } else {
        (authority, None)
    };

    if !is_loopback_host(host) {
        return Err(ClientError::NonLoopbackBlocked(trimmed.to_string()));
    }
    if scheme == "https" {
        return Err(ClientError::TlsUnsupportedForLoopback(trimmed.to_string()));
    }

    let formatted_host = if host.contains(':') {
        format!("[{}]", host.to_ascii_lowercase())
    } else {
        host.to_ascii_lowercase()
    };
    let normalized = match port_opt {
        Some(p) => format!("{scheme}://{formatted_host}:{p}"),
        None => format!("{scheme}://{formatted_host}"),
    };
    Ok(normalized)
}

pub fn home_dir() -> Option<PathBuf> {
    if let Ok(h) = env::var("HOME") {
        let trimmed = h.trim();
        if !trimmed.is_empty() {
            return Some(PathBuf::from(trimmed));
        }
    }
    if let Ok(up) = env::var("USERPROFILE") {
        let trimmed = up.trim();
        if !trimmed.is_empty() {
            return Some(PathBuf::from(trimmed));
        }
    }
    None
}

pub fn candidate_endpoint_files(data_dir: Option<&Path>) -> Vec<PathBuf> {
    let mut candidates = Vec::new();
    if let Ok(explicit) = env::var("PENSIEVE_ENDPOINT_FILE") {
        let trimmed = explicit.trim();
        if !trimmed.is_empty() {
            candidates.push(PathBuf::from(trimmed));
        }
    }
    if let Some(dir) = data_dir {
        candidates.push(dir.join("agent-endpoint.json"));
    } else if let Ok(plugin_data) = env::var("PENSIEVE_PLUGIN_DATA") {
        let trimmed = plugin_data.trim();
        if !trimmed.is_empty() {
            candidates.push(PathBuf::from(trimmed).join("agent-endpoint.json"));
        }
    }

    if let Ok(exe) = env::current_exe() {
        if let Some(parent) = exe.parent() {
            if parent.file_name().and_then(|s| s.to_str()) == Some("bin") {
                if let Some(grand) = parent.parent() {
                    candidates.push(grand.join("agent-endpoint.json"));
                }
            }
        }
    }

    if cfg!(target_os = "macos") {
        if let Some(home) = home_dir() {
            candidates.push(
                home.join("Library")
                    .join("Application Support")
                    .join("Pensieve")
                    .join("local")
                    .join("agent-endpoint.json"),
            );
        }
    } else if cfg!(target_os = "windows") {
        if let Ok(appdata) = env::var("APPDATA") {
            let trimmed = appdata.trim();
            if !trimmed.is_empty() {
                candidates.push(
                    PathBuf::from(trimmed)
                        .join("Pensieve")
                        .join("local")
                        .join("agent-endpoint.json"),
                );
            }
        }
    } else {
        let base = env::var("XDG_DATA_HOME")
            .ok()
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .map(PathBuf::from)
            .or_else(|| home_dir().map(|h| h.join(".local").join("share")));
        if let Some(b) = base {
            candidates.push(b.join("Pensieve").join("local").join("agent-endpoint.json"));
        }
    }

    let mut deduped = Vec::new();
    for p in candidates {
        if !deduped.contains(&p) {
            deduped.push(p);
        }
    }
    deduped
}

pub fn read_agent_token() -> Option<String> {
    env::var("PENSIEVE_AGENT_TOKEN")
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
}

pub fn discover_configured_base_url(
    data_dir: Option<&Path>,
) -> Result<Option<(String, String)>, ClientError> {
    if let Ok(raw_env_url) = env::var("PENSIEVE_API_URL") {
        let trimmed = raw_env_url.trim();
        if !trimmed.is_empty() {
            let validated = validate_loopback_base_url(trimmed)?;
            return Ok(Some((validated, "env:PENSIEVE_API_URL".to_string())));
        }
    }

    for path in candidate_endpoint_files(data_dir) {
        if !path.is_file() {
            continue;
        }
        let Ok(raw_text) = fs::read_to_string(&path) else {
            continue;
        };
        let Ok(parsed) = serde_json::from_str::<Value>(&raw_text) else {
            continue;
        };
        let host = parsed
            .get("host")
            .and_then(Value::as_str)
            .unwrap_or("127.0.0.1")
            .trim();
        let port = parsed
            .get("port")
            .and_then(Value::as_u64)
            .and_then(|p| u16::try_from(p).ok())
            .unwrap_or(0);
        if port == 0 || !is_loopback_host(host) {
            continue;
        }
        let formatted_host = if host.contains(':') {
            format!("[{host}]")
        } else {
            host.to_string()
        };
        let candidate_url = format!("http://{formatted_host}:{port}");
        let validated = validate_loopback_base_url(&candidate_url)?;
        return Ok(Some((
            validated,
            format!("endpoint_file:{}", path.display()),
        )));
    }

    Ok(None)
}

fn extract_error_code_and_message(status: u16, raw_body: &str) -> (Option<String>, String) {
    let mut code = None;
    let mut detail = raw_body.trim().to_string();
    if let Ok(Value::Object(obj)) = serde_json::from_str::<Value>(raw_body) {
        if let Some(c) = obj.get("code").and_then(Value::as_str) {
            code = Some(c.to_string());
        }
        if let Some(d) = obj.get("detail") {
            match d {
                Value::Object(inner) => {
                    if let Some(c) = inner.get("code").and_then(Value::as_str) {
                        code = Some(c.to_string());
                    }
                    if let Some(m) = inner
                        .get("message")
                        .and_then(Value::as_str)
                        .or_else(|| inner.get("code").and_then(Value::as_str))
                    {
                        detail = m.to_string();
                    }
                }
                Value::String(s) => {
                    detail = s.clone();
                }
                other => {
                    detail = other.to_string();
                }
            }
        }
    }
    let msg = if detail.is_empty() {
        format!("HTTP {status}")
    } else {
        detail
    };
    (code, msg)
}

pub fn call_live_api(
    method: &str,
    path: &str,
    payload: Option<&Value>,
    data_dir: Option<&Path>,
) -> Result<Value, ClientError> {
    let token = read_agent_token().ok_or(ClientError::MissingToken)?;
    let (base_url, _source) =
        discover_configured_base_url(data_dir)?.ok_or(ClientError::NotConfigured)?;

    // SECURITY GUARD: Re-validate loopback host immediately before attaching Bearer token!
    let verified_base = validate_loopback_base_url(&base_url)?;
    let normalized_path = if path.starts_with('/') {
        path.to_string()
    } else {
        format!("/{path}")
    };
    let full_url = format!("{verified_base}{normalized_path}");

    let agent = ureq::AgentBuilder::new()
        .redirects(0)
        .timeout(Duration::from_secs(HTTP_TIMEOUT_SECS))
        .build();

    let req = agent
        .request(&method.to_ascii_uppercase(), &full_url)
        .set("Authorization", &format!("Bearer {token}"))
        .set("Accept", "application/json");

    let response_res = if let Some(body) = payload {
        let encoded =
            serde_json::to_string(body).map_err(|e| ClientError::InvalidResponse(e.to_string()))?;
        req.set("Content-Type", "application/json")
            .send_string(&encoded)
    } else {
        req.call()
    };

    let resp = match response_res {
        Ok(r) => r,
        Err(ureq::Error::Status(status, err_resp)) => {
            let err_body = err_resp.into_string().unwrap_or_default();
            let (code, message) = extract_error_code_and_message(status, &err_body);
            return Err(ClientError::HttpStatus {
                status,
                code,
                message,
            });
        }
        Err(ureq::Error::Transport(tr)) => {
            return Err(ClientError::Transport {
                url: full_url,
                reason: tr.to_string(),
            });
        }
    };

    let raw = resp
        .into_string()
        .map_err(|e| ClientError::InvalidResponse(e.to_string()))?;
    let parsed: Value =
        serde_json::from_str(&raw).map_err(|e| ClientError::InvalidResponse(e.to_string()))?;
    if parsed.is_object() {
        Ok(parsed)
    } else {
        Ok(serde_json::json!({ "result": parsed }))
    }
}

pub fn percent_encode_segment(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    for byte in raw.bytes() {
        let is_unreserved =
            byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_' | b'.' | b'~');
        if is_unreserved {
            out.push(byte as char);
        } else {
            out.push_str(&format!("%{byte:02X}"));
        }
    }
    out
}
