//! Ed25519 SPKI DER/PEM public key parsing, `key_id = sha256_hex(spki_der)[..16]` computation,
//! canonical JSON manifest signing & verification, and SHA-256 artifact digest verification.

use std::cmp::Ordering;
use std::collections::{HashMap, HashSet};
use std::env;
use std::fs;

use base64::engine::general_purpose::STANDARD as BASE64_STANDARD;
use base64::Engine;
use ed25519_dalek::{Signature, Signer, SigningKey, Verifier, VerifyingKey};
use pensieve_domain::{canonical_json, sha256_hex};
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use subtle::ConstantTimeEq;
use uuid::Uuid;

use crate::updater_policy::{compare_versions, parse_semver};

/// Embedded production Ed25519 SPKI public key (`clients/desktop/hot-update-public.pem`).
pub const EMBEDDED_HOT_UPDATE_PUBLIC_PEM: &str =
    include_str!("../../../clients/desktop/hot-update-public.pem");

/// 12-byte ASN.1 DER SubjectPublicKeyInfo header for RFC 8410 Ed25519 (`OID 1.3.101.112`).
pub const ED25519_SPKI_PREFIX: [u8; 12] = [
    0x30, 0x2a, 0x30, 0x05, 0x06, 0x03, 0x2b, 0x65, 0x70, 0x03, 0x21, 0x00,
];

pub const HOT_UPDATE_SCHEMA: &str = "pensieve-hot-update/1";
pub const TAURI_UPDATE_SCHEMA: &str = "pensieve-tauri-update/1";
pub const MAX_BUNDLE_BYTES: u64 = 350 * 1024 * 1024;
const ALLOWED_COMPONENTS: [&str; 4] = ["frontend", "backend", "agent-runtime", "seed"];

pub(crate) fn is_lower_hex_len(s: &str, expected_len: usize) -> bool {
    s.len() == expected_len && s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

/// Parses a 44-byte Ed25519 ASN.1 SPKI PEM public key into `(VerifyingKey, spki_der_44_bytes)`.
pub fn parse_ed25519_spki_pem(pem: &str) -> Result<(VerifyingKey, [u8; 44]), String> {
    let trimmed = pem.trim();
    let start_tag = "-----BEGIN PUBLIC KEY-----";
    let end_tag = "-----END PUBLIC KEY-----";
    let start = trimmed
        .find(start_tag)
        .ok_or_else(|| "PEM 缺少 BEGIN PUBLIC KEY 头".to_owned())?
        + start_tag.len();
    let end = trimmed[start..]
        .find(end_tag)
        .map(|rel| start + rel)
        .ok_or_else(|| "PEM 缺少 END PUBLIC KEY 尾".to_owned())?;
    let b64_clean: String = trimmed[start..end]
        .chars()
        .filter(|c| !c.is_whitespace())
        .collect();
    let der = BASE64_STANDARD
        .decode(b64_clean)
        .map_err(|_| "SPKI 公钥 Base64 解码失败".to_owned())?;
    if der.len() != 44 || der[..12] != ED25519_SPKI_PREFIX {
        return Err("公钥不是标准的 44 字节 Ed25519 SPKI DER 结构".to_owned());
    }
    let mut spki_arr = [0u8; 44];
    spki_arr.copy_from_slice(&der);
    let mut key_bytes = [0u8; 32];
    key_bytes.copy_from_slice(&der[12..44]);
    let verifying_key =
        VerifyingKey::from_bytes(&key_bytes).map_err(|_| "无效的 Ed25519 公钥曲线点".to_owned())?;
    Ok((verifying_key, spki_arr))
}

/// Computes `key_id = sha256_hex(spki_der)[..16]` identical to `hot-update.js::computePublicKeyId`.
pub fn compute_public_key_id(spki_der: &[u8]) -> Result<String, String> {
    if spki_der.len() != 44 || spki_der[..12] != ED25519_SPKI_PREFIX {
        return Err("无效的 Ed25519 SPKI DER 字节序列".to_owned());
    }
    Ok(sha256_hex(spki_der)[..16].to_owned())
}

/// Computes `key_id` directly from an Ed25519 SPKI PEM string.
pub fn compute_public_key_id_from_pem(pem: &str) -> Result<String, String> {
    let (_, der) = parse_ed25519_spki_pem(pem)?;
    compute_public_key_id(&der)
}

/// Encodes an Ed25519 [`VerifyingKey`] into `(key_id, spki_pem)`.
#[must_use]
pub fn encode_ed25519_spki_pem(verifying_key: &VerifyingKey) -> (String, String) {
    let mut der = [0u8; 44];
    der[..12].copy_from_slice(&ED25519_SPKI_PREFIX);
    der[12..44].copy_from_slice(verifying_key.as_bytes());
    let key_id = sha256_hex(&der)[..16].to_owned();
    let b64 = BASE64_STANDARD.encode(der);
    let pem = format!("-----BEGIN PUBLIC KEY-----\n{b64}\n-----END PUBLIC KEY-----\n");
    (key_id, pem)
}

/// Generates a fresh Ed25519 `(SigningKey, key_id, public_key_spki_pem)`.
#[must_use]
pub fn generate_ed25519_keypair() -> (SigningKey, String, String) {
    let mut secret = [0u8; 32];
    secret[..16].copy_from_slice(Uuid::new_v4().as_bytes());
    secret[16..32].copy_from_slice(Uuid::new_v4().as_bytes());
    let signing_key = SigningKey::from_bytes(&secret);
    let (key_id, pem) = encode_ed25519_spki_pem(&signing_key.verifying_key());
    (signing_key, key_id, pem)
}

/// Loads trusted Ed25519 public keys from `PENSIEVE_HOT_UPDATE_PUBLIC_KEY` and embedded default PEM.
#[must_use]
pub fn load_trusted_public_keys(
    env_override: Option<&HashMap<String, String>>,
) -> HashMap<String, VerifyingKey> {
    let mut keys = HashMap::new();
    let mut insert_pem = |raw: &str| {
        if let Ok((vk, der)) = parse_ed25519_spki_pem(raw) {
            if let Ok(kid) = compute_public_key_id(&der) {
                keys.insert(kid, vk);
            }
        }
    };

    let env_val = match env_override {
        Some(m) => m
            .get("PENSIEVE_HOT_UPDATE_PUBLIC_KEY")
            .cloned()
            .unwrap_or_default(),
        None => env::var("PENSIEVE_HOT_UPDATE_PUBLIC_KEY").unwrap_or_default(),
    };
    let trimmed_env = env_val.trim();
    if !trimmed_env.is_empty() {
        if trimmed_env.contains("BEGIN PUBLIC KEY") {
            insert_pem(trimmed_env);
        } else if let Ok(from_file) = fs::read_to_string(trimmed_env) {
            insert_pem(&from_file);
        }
    }

    let trust_env_only = match env_override {
        Some(m) => m
            .get("PENSIEVE_HOT_UPDATE_TRUST_ENV_ONLY")
            .is_some_and(|v| v.trim() == "1"),
        None => env::var("PENSIEVE_HOT_UPDATE_TRUST_ENV_ONLY")
            .ok()
            .is_some_and(|v| v.trim() == "1"),
    };
    if !trust_env_only {
        insert_pem(EMBEDDED_HOT_UPDATE_PUBLIC_PEM);
    }
    keys
}

fn validate_hot_update_manifest_shape(manifest: &Value) -> Result<(), String> {
    let obj = manifest
        .as_object()
        .ok_or_else(|| "热更新清单格式无效".to_owned())?;
    let schema = obj.get("schema").and_then(Value::as_str).unwrap_or("");
    if schema != HOT_UPDATE_SCHEMA {
        return Err(format!("不支持的热更新清单版本: {schema}"));
    }
    if obj
        .get("version")
        .and_then(Value::as_str)
        .and_then(parse_semver)
        .is_none()
        || obj
            .get("minShellVersion")
            .and_then(Value::as_str)
            .and_then(parse_semver)
            .is_none()
        || obj
            .get("shellAbi")
            .and_then(Value::as_u64)
            .is_none_or(|abi| abi < 1)
    {
        return Err("热更新清单版本或 shellAbi 无效".to_owned());
    }
    let bundles = obj
        .get("bundles")
        .and_then(Value::as_object)
        .filter(|b| !b.is_empty())
        .ok_or_else(|| "热更新清单缺少 bundles".to_owned())?;

    let asset_re = Regex::new(r"\A[A-Za-z0-9._-]+\.tar\.gz\z").map_err(|e| e.to_string())?;
    for (bundle_key, bundle_val) in bundles {
        if !matches!(
            bundle_key.as_str(),
            "universal" | "darwin-arm64" | "darwin-x64" | "win32-arm64" | "win32-x64"
        ) {
            return Err(format!("不支持的热更新目标平台键: {bundle_key}"));
        }
        let b_obj = bundle_val
            .as_object()
            .ok_or_else(|| format!("热更新分包 {bundle_key} 定义无效"))?;
        let asset_name = b_obj.get("assetName").and_then(Value::as_str).unwrap_or("");
        if !asset_re.is_match(asset_name) || asset_name.contains("..") {
            return Err(format!("热更新分包 {bundle_key} 文件名不合法"));
        }
        let sha = b_obj.get("sha256").and_then(Value::as_str).unwrap_or("");
        if !is_lower_hex_len(sha, 64) {
            return Err(format!("热更新分包 {bundle_key} sha256 格式无效"));
        }
        let size = b_obj.get("size").and_then(Value::as_u64).unwrap_or(0);
        if size == 0 || size > MAX_BUNDLE_BYTES {
            return Err(format!("热更新分包 {bundle_key} 文件大小超出安全范围"));
        }
        let comps = b_obj
            .get("components")
            .and_then(Value::as_array)
            .filter(|c| !c.is_empty())
            .ok_or_else(|| format!("热更新分包 {bundle_key} 组件列表为空"))?;
        let mut seen = HashSet::new();
        for comp_val in comps {
            let comp = comp_val.as_str().unwrap_or("");
            if !ALLOWED_COMPONENTS.contains(&comp) || !seen.insert(comp) {
                return Err(format!(
                    "热更新分包 {bundle_key} 包含非法或重复组件: {comp}"
                ));
            }
        }
        if bundle_key == "universal" && seen.contains("backend") {
            return Err("universal 热更新包严禁包含平台相关的 backend 二进制".to_owned());
        }
        if b_obj
            .get("minBackendVersion")
            .and_then(Value::as_str)
            .and_then(parse_semver)
            .is_none()
        {
            return Err(format!(
                "热更新分包 {bundle_key} minBackendVersion 格式无效"
            ));
        }
    }
    Ok(())
}

fn validate_tauri_update_manifest_shape(manifest: &Value) -> Result<(), String> {
    let obj = manifest
        .as_object()
        .ok_or_else(|| "Tauri 更新清单格式无效".to_owned())?;
    if obj
        .get("version")
        .and_then(Value::as_str)
        .and_then(parse_semver)
        .is_none()
    {
        return Err("Tauri 更新清单 version 格式无效".to_owned());
    }
    let platforms = obj
        .get("platforms")
        .and_then(Value::as_object)
        .filter(|p| !p.is_empty())
        .ok_or_else(|| "Tauri 更新清单缺少 platforms".to_owned())?;
    for (target, entry) in platforms {
        let e_obj = entry
            .as_object()
            .ok_or_else(|| format!("Tauri 平台条目 {target} 无效"))?;
        if !e_obj
            .get("url")
            .and_then(Value::as_str)
            .is_some_and(|u| u.starts_with("https://"))
        {
            return Err(format!("Tauri 平台条目 {target} 下载地址必须为 HTTPS"));
        }
        if let Some(sha) = e_obj.get("sha256").and_then(Value::as_str) {
            if !is_lower_hex_len(sha, 64) {
                return Err(format!("Tauri 平台条目 {target} sha256 格式无效"));
            }
        }
    }
    Ok(())
}

/// Outcome of verifying an Ed25519-signed update manifest.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ManifestVerifyOutcome {
    pub valid: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub key_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub version: Option<String>,
}

/// Signs an unsigned update manifest over `pensieve_domain::canonical_json` (with `"signature"` stripped).
pub fn sign_update_manifest(
    unsigned_manifest: &Value,
    signing_key: &SigningKey,
) -> Result<Value, String> {
    let schema = unsigned_manifest
        .get("schema")
        .and_then(Value::as_str)
        .unwrap_or(HOT_UPDATE_SCHEMA);
    if schema == HOT_UPDATE_SCHEMA {
        validate_hot_update_manifest_shape(unsigned_manifest)?;
    } else {
        validate_tauri_update_manifest_shape(unsigned_manifest)?;
    }
    let (key_id, _) = encode_ed25519_spki_pem(&signing_key.verifying_key());
    let mut obj = unsigned_manifest
        .as_object()
        .cloned()
        .ok_or_else(|| "清单必须是 JSON 对象".to_owned())?;
    obj.remove("signature");
    obj.insert("keyId".to_owned(), Value::String(key_id));
    let canonical = canonical_json(&Value::Object(obj.clone())).map_err(|e| e.to_string())?;
    let sig: Signature = signing_key.sign(canonical.as_bytes());
    obj.insert(
        "signature".to_owned(),
        Value::String(BASE64_STANDARD.encode(sig.to_bytes())),
    );
    Ok(Value::Object(obj))
}

/// Verifies an Ed25519-signed manifest and rejects downgrades when `current_version` is supplied.
#[must_use]
pub fn verify_update_manifest(
    manifest: &Value,
    trusted_keys: &HashMap<String, VerifyingKey>,
    current_version: Option<&str>,
) -> ManifestVerifyOutcome {
    let fail =
        |reason: &str, key_id: Option<String>, version: Option<String>| ManifestVerifyOutcome {
            valid: false,
            reason: Some(reason.to_owned()),
            key_id,
            version,
        };
    if trusted_keys.is_empty() {
        return fail("no-trusted-public-key", None, None);
    }
    let schema = manifest
        .get("schema")
        .and_then(Value::as_str)
        .unwrap_or(HOT_UPDATE_SCHEMA);
    let shape = if schema == HOT_UPDATE_SCHEMA {
        validate_hot_update_manifest_shape(manifest)
    } else {
        validate_tauri_update_manifest_shape(manifest)
    };
    if let Err(reason) = shape {
        return fail(&reason, None, None);
    }
    let sig_raw = manifest
        .get("signature")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let key_id = manifest
        .get("keyId")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if sig_raw.is_empty() || !is_lower_hex_len(key_id, 16) {
        return fail("missing-signature-or-key-id", None, None);
    }
    let Some(verifying_key) = trusted_keys.get(key_id) else {
        return fail("untrusted-key-id", Some(key_id.to_owned()), None);
    };
    let Ok(sig_bytes) = BASE64_STANDARD.decode(sig_raw) else {
        return fail("invalid-signature-base64", Some(key_id.to_owned()), None);
    };
    let Ok(signature) = Signature::from_slice(&sig_bytes) else {
        return fail("invalid-signature-length", Some(key_id.to_owned()), None);
    };
    let Some(mut stripped) = manifest.as_object().cloned() else {
        return fail("invalid-manifest", None, None);
    };
    stripped.remove("signature");
    let Ok(canonical) = canonical_json(&Value::Object(stripped)) else {
        return fail("canonical-json-failed", Some(key_id.to_owned()), None);
    };
    if verifying_key
        .verify(canonical.as_bytes(), &signature)
        .is_err()
    {
        return fail("signature-mismatch", Some(key_id.to_owned()), None);
    }

    let manifest_ver = manifest
        .get("version")
        .and_then(Value::as_str)
        .and_then(parse_semver)
        .map(|v| v.normalized)
        .unwrap_or_default();

    if let Some(cur) = current_version.filter(|s| !s.trim().is_empty()) {
        match compare_versions(&manifest_ver, cur) {
            Some(Ordering::Greater) => {}
            Some(_) => {
                return fail(
                    "downgrade-or-same-version-rejected",
                    Some(key_id.to_owned()),
                    Some(manifest_ver),
                );
            }
            None => {
                return fail(
                    "invalid-current-version",
                    Some(key_id.to_owned()),
                    Some(manifest_ver),
                );
            }
        }
    }

    ManifestVerifyOutcome {
        valid: true,
        reason: None,
        key_id: Some(key_id.to_owned()),
        version: Some(manifest_ver),
    }
}

/// Verifies an artifact payload's SHA-256 digest in constant time against a 64-char lowercase hex string.
#[must_use]
pub fn verify_artifact_sha256(bytes: &[u8], expected_sha256_hex: &str) -> bool {
    let trimmed = expected_sha256_hex.trim();
    is_lower_hex_len(trimmed, 64)
        && bool::from(sha256_hex(bytes).as_bytes().ct_eq(trimmed.as_bytes()))
}
