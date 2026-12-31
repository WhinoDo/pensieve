//! Ed25519 signed update manifest & Cloudflare `pensieve-download-manifest/1` mirror -> GitHub
//! Releases update checker.

use std::cmp::Ordering;
use std::collections::HashMap;
use std::env;
use std::future::Future;
use std::pin::Pin;
use std::time::Duration;

use futures_util::StreamExt;
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::updater_bundle::resolve_hot_update_option;
pub use crate::updater_crypto::{
    compute_public_key_id, compute_public_key_id_from_pem, encode_ed25519_spki_pem,
    generate_ed25519_keypair, load_trusted_public_keys, parse_ed25519_spki_pem,
    sign_update_manifest, verify_artifact_sha256, verify_update_manifest, ManifestVerifyOutcome,
    ED25519_SPKI_PREFIX, EMBEDDED_HOT_UPDATE_PUBLIC_PEM, HOT_UPDATE_SCHEMA, MAX_BUNDLE_BYTES,
    TAURI_UPDATE_SCHEMA,
};
pub use crate::updater_policy::{
    compare_versions, is_offline_env, is_trusted_download_url, is_trusted_release_page_url,
    normalize_https_page_url, normalize_mirror_base_url, parse_semver, select_download_asset,
    DownloadAsset, SemverVersion,
};
use crate::updater_policy::{
    normalize_mirror_base_url_with_policy, select_mirror_platform_asset, summarize_release_notes,
};

pub const DOWNLOAD_MANIFEST_SCHEMA: &str = "pensieve-download-manifest/1";
pub const HOT_UPDATE_MANIFEST_NAME: &str = "pensieve-hot-update.json";
pub const UPDATE_MIRROR_CONFIG_NAME: &str = "update-mirror.json";
pub const CURRENT_SHELL_ABI: u64 = 1;

pub const DEFAULT_REPO: &str = "WhinoDo/pensieve";
pub const DEFAULT_API_URL: &str = "https://api.github.com/repos/WhinoDo/pensieve/releases/latest";
pub const DEFAULT_RELEASE_PAGE: &str = "https://github.com/WhinoDo/pensieve/releases/latest";

pub const MAX_MANIFEST_BYTES: usize = 256 * 1024;
pub const MAX_RELEASE_JSON_BYTES: usize = 512 * 1024;

/// Boxed async JSON fetch future returned by [`UpdateHttpFetcher`].
pub type FetchJsonFuture<'a> =
    Pin<Box<dyn Future<Output = Result<(u16, Option<Value>), String>> + Send + 'a>>;

/// Pluggable HTTP JSON fetcher for [`check_for_updates`].
pub trait UpdateHttpFetcher: Send + Sync {
    fn fetch_json<'a>(&'a self, url: &'a str, max_bytes: usize) -> FetchJsonFuture<'a>;
}

/// Production bounded `reqwest` HTTP fetcher for update manifests.
pub struct ReqwestUpdateFetcher {
    client: reqwest::Client,
}

impl ReqwestUpdateFetcher {
    pub fn new(timeout: Duration) -> Result<Self, String> {
        let client = reqwest::Client::builder()
            .timeout(timeout)
            .user_agent(concat!("Pensieve-Desktop/", env!("CARGO_PKG_VERSION")))
            .build()
            .map_err(|e| format!("初始化更新请求客户端失败: {e}"))?;
        Ok(Self { client })
    }
}

impl UpdateHttpFetcher for ReqwestUpdateFetcher {
    fn fetch_json<'a>(&'a self, url: &'a str, max_bytes: usize) -> FetchJsonFuture<'a> {
        Box::pin(async move {
            let resp = self
                .client
                .get(url)
                .header("accept", "application/json")
                .send()
                .await
                .map_err(|_| "暂时无法连接更新服务器".to_owned())?;
            let status = resp.status().as_u16();
            if !(200..300).contains(&status) {
                return Ok((status, None));
            }
            let mut stream = resp.bytes_stream();
            let mut buf = Vec::new();
            while let Some(chunk_res) = stream.next().await {
                let chunk = chunk_res.map_err(|_| "读取更新清单失败".to_owned())?;
                if buf.len().saturating_add(chunk.len()) > max_bytes {
                    return Err("更新元数据过大".to_owned());
                }
                buf.extend_from_slice(&chunk);
            }
            let parsed = serde_json::from_slice::<Value>(&buf)
                .map_err(|_| "更新清单 JSON 格式无效".to_owned())?;
            Ok((status, Some(parsed)))
        })
    }
}

/// Deterministic in-memory mock HTTP map for unit and headless E2E tests.
#[derive(Default)]
pub struct MapUpdateFetcher {
    pub responses: HashMap<String, (u16, Option<Value>)>,
}

impl UpdateHttpFetcher for MapUpdateFetcher {
    fn fetch_json<'a>(&'a self, url: &'a str, _max_bytes: usize) -> FetchJsonFuture<'a> {
        Box::pin(async move { Ok(self.responses.get(url).cloned().unwrap_or((404, None))) })
    }
}

/// Options for [`check_for_updates`].
#[derive(Debug, Clone)]
pub struct UpdateCheckOptions {
    pub current_version: String,
    pub shell_version: Option<String>,
    pub shell_abi: u64,
    pub platform: String,
    pub arch: String,
    pub repo: String,
    pub api_url: String,
    pub mirror_base_url: Option<String>,
    pub mirror_release_page_url: Option<String>,
    pub env_override: Option<HashMap<String, String>>,
    pub allow_loopback_http: bool,
}

impl Default for UpdateCheckOptions {
    fn default() -> Self {
        Self {
            current_version: env!("CARGO_PKG_VERSION").to_owned(),
            shell_version: None,
            shell_abi: CURRENT_SHELL_ABI,
            platform: if cfg!(target_os = "macos") {
                "darwin".to_owned()
            } else if cfg!(target_os = "windows") {
                "win32".to_owned()
            } else {
                env::consts::OS.to_owned()
            },
            arch: if cfg!(target_arch = "aarch64") {
                "arm64".to_owned()
            } else {
                "x64".to_owned()
            },
            repo: DEFAULT_REPO.to_owned(),
            api_url: DEFAULT_API_URL.to_owned(),
            mirror_base_url: None,
            mirror_release_page_url: None,
            env_override: None,
            allow_loopback_http: false,
        }
    }
}

/// Structured result of [`check_for_updates`] matching `clients/desktop/update-checker.js`.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct UpdateCheckResult {
    pub status: String,
    pub current_version: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub latest_version: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tag_name: Option<String>,
    pub release_url: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub download_url: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub asset_name: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub notes: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub update_mode: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub hot_update: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub hot_update_fallback_reason: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub source: Option<String>,
}

impl UpdateCheckResult {
    fn up_to_date(
        current: String,
        latest: String,
        tag: String,
        release_url: String,
        source: &str,
    ) -> Self {
        Self {
            status: "up-to-date".to_owned(),
            current_version: current,
            latest_version: Some(latest),
            tag_name: Some(tag),
            release_url,
            download_url: None,
            asset_name: None,
            notes: None,
            update_mode: None,
            hot_update: None,
            hot_update_fallback_reason: None,
            source: Some(source.to_owned()),
        }
    }
}

/// Checks Cloudflare `pensieve-download-manifest/1` mirror primary -> GitHub Releases fallback.
pub async fn check_for_updates(
    opts: &UpdateCheckOptions,
    fetcher: &dyn UpdateHttpFetcher,
) -> Result<UpdateCheckResult, String> {
    let current =
        parse_semver(&opts.current_version).ok_or_else(|| "无法解析当前应用版本号".to_owned())?;
    let shell_ver = opts
        .shell_version
        .as_deref()
        .and_then(parse_semver)
        .map_or_else(|| current.normalized.clone(), |v| v.normalized);

    let raw_mirror = opts
        .mirror_base_url
        .clone()
        .or_else(|| {
            opts.env_override
                .as_ref()
                .and_then(|m| m.get("PENSIEVE_UPDATE_MIRROR_URL").cloned())
        })
        .or_else(|| env::var("PENSIEVE_UPDATE_MIRROR_URL").ok())
        .unwrap_or_default();
    let mirror_base = normalize_mirror_base_url_with_policy(&raw_mirror, opts.allow_loopback_http);

    let raw_page = opts
        .mirror_release_page_url
        .clone()
        .or_else(|| {
            opts.env_override
                .as_ref()
                .and_then(|m| m.get("PENSIEVE_UPDATE_RELEASE_PAGE_URL").cloned())
        })
        .or_else(|| env::var("PENSIEVE_UPDATE_RELEASE_PAGE_URL").ok())
        .unwrap_or_default();
    let trusted_page = normalize_https_page_url(&raw_page);
    let fallback_page = if trusted_page.is_empty() {
        DEFAULT_RELEASE_PAGE.to_owned()
    } else {
        trusted_page.clone()
    };

    if is_offline_env(opts.env_override.as_ref()) {
        return Ok(UpdateCheckResult {
            status: "offline".to_owned(),
            current_version: current.normalized,
            latest_version: None,
            tag_name: None,
            release_url: fallback_page,
            download_url: None,
            asset_name: None,
            notes: None,
            update_mode: None,
            hot_update: None,
            hot_update_fallback_reason: None,
            source: None,
        });
    }

    let trusted_keys = load_trusted_public_keys(opts.env_override.as_ref());
    let mut mirror_error: Option<String> = None;

    if !mirror_base.is_empty() {
        let m_url = format!("{mirror_base}/latest.json");
        match fetcher.fetch_json(&m_url, MAX_RELEASE_JSON_BYTES).await {
            Ok((status, Some(manifest))) if (200..300).contains(&status) => {
                if manifest.get("schema").and_then(Value::as_str) == Some(DOWNLOAD_MANIFEST_SCHEMA)
                {
                    let tag_raw = manifest
                        .get("tag")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .trim();
                    let ver_raw = manifest
                        .get("version")
                        .and_then(Value::as_str)
                        .filter(|s| !s.trim().is_empty())
                        .unwrap_or(tag_raw);
                    if let Some(latest) = parse_semver(ver_raw) {
                        let resolved_tag = if tag_raw.is_empty() {
                            format!("v{}", latest.normalized)
                        } else {
                            tag_raw.to_owned()
                        };
                        let raw_rel_page = manifest
                            .get("release_page_url")
                            .and_then(Value::as_str)
                            .unwrap_or("");
                        let release_url =
                            if is_trusted_release_page_url(raw_rel_page, &opts.repo, &trusted_page)
                            {
                                raw_rel_page.to_owned()
                            } else {
                                fallback_page.clone()
                            };
                        if compare_versions(&latest.normalized, &current.normalized)
                            .is_none_or(|o| o != Ordering::Greater)
                        {
                            return Ok(UpdateCheckResult::up_to_date(
                                current.normalized,
                                latest.normalized,
                                resolved_tag,
                                release_url,
                                "mirror",
                            ));
                        }
                        let asset = select_mirror_platform_asset(
                            manifest.get("platforms"),
                            &opts.platform,
                            &opts.arch,
                            &opts.repo,
                            &mirror_base,
                            opts.allow_loopback_http,
                        );
                        let rel_base = format!("{mirror_base}/releases/{resolved_tag}");
                        let (update_mode, hot_update, fallback_reason) = resolve_hot_update_option(
                            &[],
                            Some(&rel_base),
                            &latest.normalized,
                            &current.normalized,
                            &shell_ver,
                            opts,
                            &mirror_base,
                            &trusted_keys,
                            fetcher,
                        )
                        .await;
                        let notes = summarize_release_notes(
                            manifest.get("notes").and_then(Value::as_str).unwrap_or(""),
                            420,
                        );
                        return Ok(UpdateCheckResult {
                            status: "available".to_owned(),
                            current_version: current.normalized,
                            latest_version: Some(latest.normalized),
                            tag_name: Some(resolved_tag),
                            release_url,
                            download_url: asset.as_ref().map(|a| a.url.clone()),
                            asset_name: asset.as_ref().map(|a| a.name.clone()),
                            notes: (!notes.is_empty()).then_some(notes),
                            update_mode: Some(update_mode),
                            hot_update,
                            hot_update_fallback_reason: fallback_reason,
                            source: Some("mirror".to_owned()),
                        });
                    }
                    mirror_error = Some("镜像发布版本号格式无效".to_owned());
                } else {
                    mirror_error = Some("镜像更新清单格式无效".to_owned());
                }
            }
            Ok((status, _)) => mirror_error = Some(format!("镜像更新服务器返回 HTTP {status}")),
            Err(e) => mirror_error = Some(e),
        }
    }

    let (status, payload_opt) = fetcher
        .fetch_json(&opts.api_url, MAX_RELEASE_JSON_BYTES)
        .await?;
    if !(200..300).contains(&status) {
        if status == 404 {
            if let Some(m_err) = mirror_error {
                return Err(m_err);
            }
            let cur = current.normalized;
            let tag = format!("v{cur}");
            return Ok(UpdateCheckResult::up_to_date(
                cur.clone(),
                cur,
                tag,
                fallback_page,
                "github",
            ));
        }
        return Err(format!("更新服务器返回 HTTP {status}"));
    }

    let Some(payload) = payload_opt else {
        return Err("更新服务器未返回有效数据".to_owned());
    };
    if payload.get("draft").and_then(Value::as_bool) == Some(true)
        || payload.get("prerelease").and_then(Value::as_bool) == Some(true)
    {
        let cur = current.normalized;
        let tag = format!("v{cur}");
        return Ok(UpdateCheckResult::up_to_date(
            cur.clone(),
            cur,
            tag,
            fallback_page,
            "github",
        ));
    }

    let tag_name = payload
        .get("tag_name")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let latest = parse_semver(tag_name).ok_or_else(|| "发布版本号格式无效".to_owned())?;
    let html_url = payload
        .get("html_url")
        .and_then(Value::as_str)
        .unwrap_or("");
    let release_url = if is_trusted_release_page_url(html_url, &opts.repo, &trusted_page) {
        html_url.to_owned()
    } else {
        fallback_page
    };
    let resolved_tag = if tag_name.is_empty() {
        format!("v{}", latest.normalized)
    } else {
        tag_name.to_owned()
    };

    if compare_versions(&latest.normalized, &current.normalized)
        .is_none_or(|o| o != Ordering::Greater)
    {
        return Ok(UpdateCheckResult::up_to_date(
            current.normalized,
            latest.normalized,
            resolved_tag,
            release_url,
            "github",
        ));
    }

    let assets = payload
        .get("assets")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let asset = select_download_asset(&assets, &opts.platform, &opts.arch, &opts.repo, "", false);
    let (update_mode, hot_update, fallback_reason) = resolve_hot_update_option(
        &assets,
        None,
        &latest.normalized,
        &current.normalized,
        &shell_ver,
        opts,
        "",
        &trusted_keys,
        fetcher,
    )
    .await;
    let notes = summarize_release_notes(
        payload.get("body").and_then(Value::as_str).unwrap_or(""),
        420,
    );

    Ok(UpdateCheckResult {
        status: "available".to_owned(),
        current_version: current.normalized,
        latest_version: Some(latest.normalized),
        tag_name: Some(resolved_tag),
        release_url,
        download_url: asset.as_ref().map(|a| a.url.clone()),
        asset_name: asset.as_ref().map(|a| a.name.clone()),
        notes: (!notes.is_empty()).then_some(notes),
        update_mode: Some(update_mode),
        hot_update,
        hot_update_fallback_reason: fallback_reason,
        source: Some("github".to_owned()),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn embedded_public_pem_parses_and_ed25519_signatures_reject_tampering_and_downgrade() {
        let kid =
            compute_public_key_id_from_pem(EMBEDDED_HOT_UPDATE_PUBLIC_PEM).expect("embedded pem");
        assert_eq!(kid.len(), 16);

        let (sk, gen_kid, gen_pem) = generate_ed25519_keypair();
        let mut env_map = HashMap::new();
        env_map.insert("PENSIEVE_HOT_UPDATE_PUBLIC_KEY".to_owned(), gen_pem);
        env_map.insert(
            "PENSIEVE_HOT_UPDATE_TRUST_ENV_ONLY".to_owned(),
            "1".to_owned(),
        );
        let keys = load_trusted_public_keys(Some(&env_map));
        assert!(keys.contains_key(&gen_kid));

        let unsigned = json!({
            "schema": HOT_UPDATE_SCHEMA,
            "version": "0.2.15",
            "shellAbi": 1,
            "minShellVersion": "0.2.14",
            "bundles": {
                "universal": {
                    "assetName": "Pensieve-HotUpdate-0.2.15-universal.tar.gz",
                    "sha256": "a".repeat(64),
                    "size": 10240,
                    "components": ["frontend", "agent-runtime", "seed"],
                    "minBackendVersion": "0.2.14"
                }
            }
        });
        let signed = sign_update_manifest(&unsigned, &sk).expect("sign");
        assert!(verify_update_manifest(&signed, &keys, Some("0.2.14")).valid);
        assert!(!verify_update_manifest(&signed, &keys, Some("0.2.16")).valid);

        let mut tampered = signed;
        tampered["version"] = json!("0.2.16");
        assert!(!verify_update_manifest(&tampered, &keys, Some("0.2.14")).valid);
    }

    #[test]
    fn tauri_conf_updater_pubkey_decodes_to_exact_embedded_ed25519_public_key() {
        use base64::engine::general_purpose::STANDARD as BASE64_STANDARD;
        use base64::Engine;

        let tauri_conf_raw = include_str!("../tauri.conf.json");
        let tauri_conf: Value =
            serde_json::from_str(tauri_conf_raw).expect("valid tauri.conf.json");
        let pubkey_b64 = tauri_conf["plugins"]["updater"]["pubkey"]
            .as_str()
            .expect("plugins.updater.pubkey string");

        let minisign_bytes = BASE64_STANDARD
            .decode(pubkey_b64.trim())
            .expect("outer minisign pubkey base64");
        let minisign_text =
            std::str::from_utf8(&minisign_bytes).expect("minisign pubkey UTF-8 text");
        let lines: Vec<&str> = minisign_text
            .lines()
            .map(str::trim)
            .filter(|l| !l.is_empty())
            .collect();
        assert_eq!(lines.len(), 2, "expected 2-line minisign public key");
        assert!(
            lines[0].starts_with("untrusted comment:"),
            "unexpected minisign comment line: {}",
            lines[0]
        );

        let payload = BASE64_STANDARD
            .decode(lines[1])
            .expect("42-byte minisign Ed25519 payload base64");
        assert_eq!(
            payload.len(),
            42,
            "minisign Ed25519 payload must be 42 bytes"
        );
        assert_eq!(&payload[..2], b"Ed", "minisign algorithm tag must be 'Ed'");
        assert_eq!(
            &payload[2..10],
            &[0u8; 8],
            "minisign key id must be 8 zero bytes"
        );

        let (expected_vk, _) = parse_ed25519_spki_pem(EMBEDDED_HOT_UPDATE_PUBLIC_PEM)
            .expect("parse embedded SPKI PEM");
        assert_eq!(
            &payload[10..42],
            expected_vk.as_bytes(),
            "tauri.conf.json updater pubkey 32-byte Ed25519 key must match EMBEDDED_HOT_UPDATE_PUBLIC_PEM"
        );
    }
}
