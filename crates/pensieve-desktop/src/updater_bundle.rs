//! Hot-update bundle eligibility selection and Ed25519 manifest fetch helper.

use std::cmp::Ordering;
use std::collections::HashMap;

use ed25519_dalek::VerifyingKey;
use serde_json::{json, Value};

use crate::updater::{
    UpdateCheckOptions, UpdateHttpFetcher, HOT_UPDATE_MANIFEST_NAME, MAX_MANIFEST_BYTES,
};
use crate::updater_crypto::verify_update_manifest;
use crate::updater_policy::{compare_versions, is_trusted_download_url_with_policy};

pub(crate) fn select_eligible_hot_bundle(
    manifest: &Value,
    assets: &[Value],
    expected_version: &str,
    shell_version: &str,
    current_version: &str,
    opts: &UpdateCheckOptions,
    mirror_base_url: &str,
) -> Result<Value, String> {
    let m_ver = manifest
        .get("version")
        .and_then(Value::as_str)
        .unwrap_or("");
    if compare_versions(m_ver, expected_version) != Some(Ordering::Equal) {
        return Err("version-mismatch".to_owned());
    }
    if compare_versions(m_ver, current_version) != Some(Ordering::Greater) {
        return Err("already-up-to-date".to_owned());
    }
    if manifest.get("shellAbi").and_then(Value::as_u64) != Some(opts.shell_abi) {
        return Err("shell-abi-incompatible".to_owned());
    }
    let min_shell = manifest
        .get("minShellVersion")
        .and_then(Value::as_str)
        .unwrap_or("");
    if compare_versions(shell_version, min_shell).is_none_or(|o| o == Ordering::Less) {
        return Err("shell-upgrade-required".to_owned());
    }

    let mut valid_assets = HashMap::new();
    for item in assets {
        if let (Some(name), Some(url)) = (
            item.get("name").and_then(Value::as_str),
            item.get("browser_download_url").and_then(Value::as_str),
        ) {
            if is_trusted_download_url_with_policy(
                url,
                &opts.repo,
                mirror_base_url,
                opts.allow_loopback_http,
            ) {
                valid_assets.insert(name.to_owned(), url.to_owned());
            }
        }
    }

    let bundles = manifest
        .get("bundles")
        .and_then(Value::as_object)
        .ok_or_else(|| "missing-bundles".to_owned())?;
    let norm_plat = match opts.platform.as_str() {
        "macos" => "darwin",
        "windows" => "win32",
        other => other,
    };
    let norm_arch = if opts.arch == "aarch64" {
        "arm64"
    } else {
        opts.arch.as_str()
    };
    let platform_key = format!("{norm_plat}-{norm_arch}");

    let mut candidates = Vec::new();
    if let Some(univ) = bundles.get("universal") {
        candidates.push(("universal", univ));
    }
    if let Some(plat_b) = bundles.get(&platform_key) {
        candidates.push((platform_key.as_str(), plat_b));
    }

    for (b_key, b_val) in candidates {
        let asset_name = b_val.get("assetName").and_then(Value::as_str).unwrap_or("");
        let Some(download_url) = valid_assets.get(asset_name) else {
            continue;
        };
        let comps = b_val
            .get("components")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        if !comps.iter().any(|c| c.as_str() == Some("backend")) {
            let min_backend = b_val
                .get("minBackendVersion")
                .and_then(Value::as_str)
                .unwrap_or("");
            if compare_versions(shell_version, min_backend).is_none_or(|o| o == Ordering::Less) {
                continue;
            }
        }
        return Ok(json!({
            "key": b_key,
            "assetName": asset_name,
            "downloadUrl": download_url,
            "sha256": b_val.get("sha256"),
            "size": b_val.get("size"),
            "components": comps,
            "minBackendVersion": b_val.get("minBackendVersion"),
        }));
    }
    Err("no-compatible-bundle-asset".to_owned())
}

#[allow(clippy::too_many_arguments)]
pub(crate) async fn resolve_hot_update_option(
    assets: &[Value],
    mirror_release_base_url: Option<&str>,
    latest_version: &str,
    current_version: &str,
    shell_version: &str,
    opts: &UpdateCheckOptions,
    mirror_base_url: &str,
    trusted_keys: &HashMap<String, VerifyingKey>,
    fetcher: &dyn UpdateHttpFetcher,
) -> (String, Option<Value>, Option<String>) {
    let mut manifest_url = assets.iter().find_map(|item| {
        let (name, url) = (
            item.get("name")?.as_str()?,
            item.get("browser_download_url")?.as_str()?,
        );
        (name == HOT_UPDATE_MANIFEST_NAME
            && is_trusted_download_url_with_policy(
                url,
                &opts.repo,
                mirror_base_url,
                opts.allow_loopback_http,
            ))
        .then(|| url.to_owned())
    });

    if manifest_url.is_none() {
        if let Some(rel_base) = mirror_release_base_url {
            let cand = format!("{rel_base}/{HOT_UPDATE_MANIFEST_NAME}");
            if is_trusted_download_url_with_policy(
                &cand,
                &opts.repo,
                mirror_base_url,
                opts.allow_loopback_http,
            ) {
                manifest_url = Some(cand);
            }
        }
    }

    let Some(m_url) = manifest_url else {
        return (
            "installer".to_owned(),
            None,
            Some("no-manifest-asset".to_owned()),
        );
    };
    if trusted_keys.is_empty() {
        return (
            "installer".to_owned(),
            None,
            Some("no-trusted-public-key".to_owned()),
        );
    }

    let (status, raw_opt) = match fetcher.fetch_json(&m_url, MAX_MANIFEST_BYTES).await {
        Ok(res) => res,
        Err(e) => return ("installer".to_owned(), None, Some(e)),
    };
    let Some(raw_manifest) = raw_opt.filter(|_| (200..300).contains(&status)) else {
        return (
            "installer".to_owned(),
            None,
            Some(format!("manifest-http-{status}")),
        );
    };

    let verified = verify_update_manifest(&raw_manifest, trusted_keys, Some(current_version));
    if !verified.valid {
        return ("installer".to_owned(), None, verified.reason);
    }

    let mut effective_assets = assets.to_vec();
    if let (Some(rel_base), Some(bundles)) = (
        mirror_release_base_url,
        raw_manifest.get("bundles").and_then(Value::as_object),
    ) {
        for b_val in bundles.values() {
            if let Some(asset_name) = b_val.get("assetName").and_then(Value::as_str) {
                let cand = format!("{rel_base}/{asset_name}");
                if is_trusted_download_url_with_policy(
                    &cand,
                    &opts.repo,
                    mirror_base_url,
                    opts.allow_loopback_http,
                ) {
                    effective_assets
                        .push(json!({"name": asset_name, "browser_download_url": cand}));
                }
            }
        }
    }

    match select_eligible_hot_bundle(
        &raw_manifest,
        &effective_assets,
        latest_version,
        shell_version,
        current_version,
        opts,
        mirror_base_url,
    ) {
        Ok(bundle) => (
            "hot".to_owned(),
            Some(json!({ "manifest": raw_manifest, "bundle": bundle })),
            None,
        ),
        Err(reason) => ("installer".to_owned(), None, Some(reason)),
    }
}
