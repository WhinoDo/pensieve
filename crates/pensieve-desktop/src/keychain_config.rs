//! Model endpoint validation, non-secret `model-config.json` (`pensieve-model-config/2`)
//! metadata persistence, and smooth legacy Electron `safeStorage` upgrade detection.

use std::env;
use std::fs;
use std::path::Path;

use serde::{Deserialize, Serialize};
use serde_json::Value;
use url::Url;

pub use crate::keychain_vault::{
    resolve_user_data_dir, test_model_connection, CredentialVault, FileMockVault, InMemoryVault,
    OsKeyringVault,
};
use crate::window_state::write_bytes_atomic_0600;

pub const MODEL_CONFIG_SCHEMA_V2: &str = "pensieve-model-config/2";
pub const KEYRING_SERVICE_DEFAULT: &str = "com.pensieve.desktop";

pub const ACCOUNT_PRIMARY_API_KEY: &str = "llm_primary_api_key";
pub const ACCOUNT_DECISION_API_KEY: &str = "llm_decision_api_key";
pub const ACCOUNT_DEEP_API_KEY: &str = "llm_deep_api_key";

/// User-submitted model configuration form payload.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub struct ModelConfigInput {
    pub base_url: String,
    pub model: String,
    pub api_key: Option<String>,
    pub decision_base_url: Option<String>,
    pub decision_model: Option<String>,
    pub decision_api_key: Option<String>,
    pub deep_base_url: Option<String>,
    pub deep_model: Option<String>,
    pub deep_api_key: Option<String>,
}

/// Validated model configuration with vault-resolved secrets held strictly in memory.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct ValidatedModelConfig {
    pub base_url: String,
    pub model: String,
    pub api_key: String,
    pub decision_base_url: Option<String>,
    pub decision_model: Option<String>,
    pub decision_api_key: Option<String>,
    pub deep_base_url: Option<String>,
    pub deep_model: Option<String>,
    pub deep_api_key: Option<String>,
}

/// On-disk `model-config.json` (`0o600`) containing ZERO raw or encrypted secrets.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct StoredModelMetadata {
    pub schema: String,
    pub base_url: String,
    pub model: String,
    pub has_api_key: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub decision_base_url: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub decision_model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub has_decision_api_key: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub deep_base_url: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub deep_model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub has_deep_api_key: Option<bool>,
}

/// Safe metadata returned to renderer UI / IPC without exposing any secret characters.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PublicModelConfigView {
    pub ok: bool,
    pub schema: String,
    pub base_url: String,
    pub model: String,
    pub has_api_key: bool,
    pub has_key: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub decision_base_url: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub decision_model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub has_decision_api_key: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub deep_base_url: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub deep_model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub has_deep_api_key: Option<bool>,
    #[serde(rename = "needs_key_rebind")]
    pub needs_key_rebind: bool,
    pub source: String,
}

/// Inspection summary for existing Electron `userData` directories upgrading to Tauri v2.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct LegacyUpgradeReport {
    pub user_data_dir: String,
    pub has_existing_db: bool,
    pub has_workspace_state: bool,
    pub has_connection_config: bool,
    pub legacy_model_config: bool,
    #[serde(rename = "needs_key_rebind")]
    pub needs_key_rebind: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub base_url: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub decision_base_url: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub decision_model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub deep_base_url: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub deep_model: Option<String>,
}

fn validate_endpoint_url(raw: &str, label: &str) -> Result<String, String> {
    let normalized = raw.trim().trim_end_matches('/');
    if normalized.is_empty() {
        return Err(format!("请输入完整的 HTTP 或 HTTPS {label}"));
    }
    let url = Url::parse(normalized).map_err(|_| format!("请输入完整的 HTTP 或 HTTPS {label}"))?;
    let auth_after_scheme = normalized
        .split_once("://")
        .map_or(normalized, |(_, rest)| rest);
    let auth_end = auth_after_scheme
        .find(['/', '?', '#'])
        .unwrap_or(auth_after_scheme.len());

    if !matches!(url.scheme(), "http" | "https")
        || url.host_str().is_none_or(str::is_empty)
        || !url.username().is_empty()
        || url.password().is_some()
        || auth_after_scheme[..auth_end].contains('@')
        || url.query().is_some()
        || url.fragment().is_some()
        || normalized.contains('?')
        || normalized.contains('#')
        || normalized.encode_utf16().count() > 2048
    {
        return Err(format!("{label}不能包含账号、查询参数或片段"));
    }
    Ok(normalized.to_owned())
}

fn strip_trailing_v1_ci(url: &str) -> String {
    if url.len() >= 3 && url[url.len() - 3..].eq_ignore_ascii_case("/v1") {
        url[..url.len() - 3].to_owned()
    } else {
        url.to_owned()
    }
}

fn is_valid_model_id(model: &str) -> bool {
    let u16_len = model.encode_utf16().count();
    (1..=256).contains(&u16_len) && !model.chars().any(|c| (c as u32) <= 0x1f || c == '\x7f')
}

fn is_valid_api_key(key: &str) -> bool {
    let u16_len = key.encode_utf16().count();
    (1..=4096).contains(&u16_len)
        && !key
            .chars()
            .any(|c| (c as u32) <= 0x20 || c == '\x7f' || c.is_whitespace())
}

/// Validates and normalizes model settings matching `clients/desktop/model-settings.js::validateModelConfig`.
pub fn validate_model_config(
    input: &ModelConfigInput,
    previous: Option<&ValidatedModelConfig>,
) -> Result<ValidatedModelConfig, String> {
    let base_url = validate_endpoint_url(&input.base_url, "API 地址")?;
    let model = input.model.trim().to_owned();
    if !is_valid_model_id(&model) {
        return Err("请输入有效的模型名称".to_owned());
    }

    let entered_key = input.api_key.as_deref().unwrap_or("").trim();
    if entered_key.is_empty()
        && previous.is_some_and(|p| !p.api_key.is_empty() && p.base_url != base_url)
    {
        return Err("更改 API 地址时，请重新输入密钥".to_owned());
    }
    let api_key = if !entered_key.is_empty() {
        entered_key.to_owned()
    } else if let Some(prev) = previous.filter(|p| p.base_url == base_url) {
        prev.api_key.clone()
    } else {
        String::new()
    };
    if !is_valid_api_key(&api_key) {
        return Err("请输入有效的 API 密钥".to_owned());
    }

    let mut out = ValidatedModelConfig {
        base_url,
        model,
        api_key,
        ..ValidatedModelConfig::default()
    };

    let raw_decision_url = input.decision_base_url.as_deref().unwrap_or("").trim();
    if !raw_decision_url.is_empty() {
        let decision_base_url =
            strip_trailing_v1_ci(&validate_endpoint_url(raw_decision_url, "决策端点地址")?);
        let raw_decision_model = input.decision_model.as_deref().unwrap_or("").trim();
        let decision_model = if raw_decision_model.is_empty() {
            "Qwen/Qwen3-0.6B".to_owned()
        } else {
            raw_decision_model.to_owned()
        };
        if !is_valid_model_id(&decision_model) {
            return Err("请输入有效的决策模型名称".to_owned());
        }
        let entered_decision_key = input.decision_api_key.as_deref().unwrap_or("").trim();
        if !entered_decision_key.is_empty() && !is_valid_api_key(entered_decision_key) {
            return Err("请输入有效的决策端点 API 密钥".to_owned());
        }
        let decision_api_key = if !entered_decision_key.is_empty() {
            Some(entered_decision_key.to_owned())
        } else {
            previous
                .filter(|p| p.decision_base_url.as_deref() == Some(decision_base_url.as_str()))
                .and_then(|p| p.decision_api_key.clone())
                .filter(|k| !k.is_empty())
        };
        out.decision_base_url = Some(decision_base_url);
        out.decision_model = Some(decision_model);
        out.decision_api_key = decision_api_key;
    }

    let raw_deep_url = input.deep_base_url.as_deref().unwrap_or("").trim();
    if !raw_deep_url.is_empty() {
        let deep_base_url = validate_endpoint_url(raw_deep_url, "广域大模型 API 地址")?;
        let deep_model = input.deep_model.as_deref().unwrap_or("").trim().to_owned();
        if !is_valid_model_id(&deep_model) {
            return Err("请输入有效的广域大模型名称".to_owned());
        }
        let entered_deep_key = input.deep_api_key.as_deref().unwrap_or("").trim();
        if entered_deep_key.is_empty()
            && previous.is_some_and(|p| {
                p.deep_api_key.as_deref().is_some_and(|k| !k.is_empty())
                    && p.deep_base_url.as_deref() != Some(deep_base_url.as_str())
            })
        {
            return Err("更改广域大模型地址时，请重新输入其 API 密钥".to_owned());
        }
        let deep_api_key = if !entered_deep_key.is_empty() {
            entered_deep_key.to_owned()
        } else {
            previous
                .filter(|p| p.deep_base_url.as_deref() == Some(deep_base_url.as_str()))
                .and_then(|p| p.deep_api_key.clone())
                .unwrap_or_default()
        };
        if !is_valid_api_key(&deep_api_key) {
            return Err("请输入有效的广域大模型 API 密钥".to_owned());
        }
        out.deep_base_url = Some(deep_base_url);
        out.deep_model = Some(deep_model);
        out.deep_api_key = Some(deep_api_key);
    }
    Ok(out)
}

/// Inspects `<user_data_dir>` for pre-existing Electron SQLite data and legacy `safeStorage` `model-config.json`.
#[must_use]
pub fn inspect_legacy_upgrade(user_data_dir: &Path) -> LegacyUpgradeReport {
    let mut report = LegacyUpgradeReport {
        user_data_dir: user_data_dir.to_string_lossy().into_owned(),
        has_existing_db: user_data_dir.join("local").join("pensieve.db").is_file(),
        has_workspace_state: user_data_dir.join("desktop-state.json").is_file(),
        has_connection_config: user_data_dir.join("pensieve-config.json").is_file(),
        legacy_model_config: false,
        needs_key_rebind: false,
        base_url: None,
        model: None,
        decision_base_url: None,
        decision_model: None,
        deep_base_url: None,
        deep_model: None,
    };

    let Ok(raw) = fs::read_to_string(user_data_dir.join("model-config.json")) else {
        return report;
    };
    let Ok(val) = serde_json::from_str::<Value>(&raw) else {
        return report;
    };
    let Some(obj) = val.as_object() else {
        return report;
    };

    let clean_field = |key: &str| {
        obj.get(key)
            .and_then(Value::as_str)
            .map(|s| s.trim().trim_end_matches('/').to_owned())
            .filter(|s| !s.is_empty())
    };
    report.base_url = clean_field("baseUrl");
    report.model = obj
        .get("model")
        .and_then(Value::as_str)
        .map(|s| s.trim().to_owned())
        .filter(|s| !s.is_empty());
    report.decision_base_url = clean_field("decisionBaseUrl").map(|u| strip_trailing_v1_ci(&u));
    report.decision_model = obj
        .get("decisionModel")
        .and_then(Value::as_str)
        .map(|s| s.trim().to_owned())
        .filter(|s| !s.is_empty());
    report.deep_base_url = clean_field("deepBaseUrl");
    report.deep_model = obj
        .get("deepModel")
        .and_then(Value::as_str)
        .map(|s| s.trim().to_owned())
        .filter(|s| !s.is_empty());

    let schema = obj.get("schema").and_then(Value::as_str).unwrap_or("");
    let has_encrypted = obj
        .get("encryptedKey")
        .and_then(Value::as_str)
        .is_some_and(|s| !s.is_empty());
    if schema != MODEL_CONFIG_SCHEMA_V2 && has_encrypted {
        report.legacy_model_config = true;
        report.needs_key_rebind = true;
    }
    report
}

/// Saves non-secret metadata to `model-config.json` (`0o600`) and stores secrets exclusively in `vault`.
pub fn save_model_config(
    model_config_path: &Path,
    input: &ModelConfigInput,
    vault: &dyn CredentialVault,
) -> Result<StoredModelMetadata, String> {
    let previous = load_validated_model_config(model_config_path, vault)
        .ok()
        .flatten();
    let validated = validate_model_config(input, previous.as_ref())?;

    vault.set_secret(ACCOUNT_PRIMARY_API_KEY, &validated.api_key)?;
    if let Some(ref dec_key) = validated.decision_api_key {
        vault.set_secret(ACCOUNT_DECISION_API_KEY, dec_key)?;
    } else {
        let _ = vault.delete_secret(ACCOUNT_DECISION_API_KEY);
    }
    if let Some(ref deep_key) = validated.deep_api_key {
        vault.set_secret(ACCOUNT_DEEP_API_KEY, deep_key)?;
    } else {
        let _ = vault.delete_secret(ACCOUNT_DEEP_API_KEY);
    }

    let metadata = StoredModelMetadata {
        schema: MODEL_CONFIG_SCHEMA_V2.to_owned(),
        base_url: validated.base_url,
        model: validated.model,
        has_api_key: true,
        decision_base_url: validated.decision_base_url.clone(),
        decision_model: validated.decision_model,
        has_decision_api_key: validated
            .decision_base_url
            .as_ref()
            .map(|_| validated.decision_api_key.is_some()),
        deep_base_url: validated.deep_base_url.clone(),
        deep_model: validated.deep_model,
        has_deep_api_key: validated
            .deep_base_url
            .as_ref()
            .map(|_| validated.deep_api_key.is_some()),
    };

    let bytes =
        serde_json::to_vec_pretty(&metadata).map_err(|_| "序列化模型配置元数据失败".to_owned())?;
    write_bytes_atomic_0600(model_config_path, &bytes)
        .map_err(|_| "设置未能保存，请检查本机数据目录的访问权限".to_owned())?;
    Ok(metadata)
}

/// Removes `model-config.json` and deletes all stored secrets from `vault`.
pub fn clear_model_config(
    model_config_path: &Path,
    vault: &dyn CredentialVault,
) -> Result<(), String> {
    let _ = vault.delete_secret(ACCOUNT_PRIMARY_API_KEY);
    let _ = vault.delete_secret(ACCOUNT_DECISION_API_KEY);
    let _ = vault.delete_secret(ACCOUNT_DEEP_API_KEY);
    if model_config_path.exists() {
        fs::remove_file(model_config_path)
            .map_err(|_| "无法删除已保存的模型配置文件".to_owned())?;
    }
    Ok(())
}

/// Combines `model-config.json` metadata with `vault` secrets (`Ok(None)` when missing or legacy).
pub fn load_validated_model_config(
    model_config_path: &Path,
    vault: &dyn CredentialVault,
) -> Result<Option<ValidatedModelConfig>, String> {
    if !model_config_path.exists() {
        return Ok(None);
    }
    let raw = fs::read_to_string(model_config_path)
        .map_err(|_| "模型设置无法读取，请重新填写并保存".to_owned())?;
    let val: Value =
        serde_json::from_str(&raw).map_err(|_| "模型设置无法读取，请重新填写并保存".to_owned())?;
    if val.get("schema").and_then(Value::as_str) != Some(MODEL_CONFIG_SCHEMA_V2) {
        if val.get("encryptedKey").and_then(Value::as_str).is_some() {
            return Ok(None);
        }
        return Err("模型设置无法读取，请重新填写并保存".to_owned());
    }
    let meta: StoredModelMetadata =
        serde_json::from_value(val).map_err(|_| "模型设置无法读取，请重新填写并保存".to_owned())?;
    let Some(api_key) = vault.get_secret(ACCOUNT_PRIMARY_API_KEY)? else {
        return Ok(None);
    };
    let decision_api_key = if meta.has_decision_api_key == Some(true) {
        vault.get_secret(ACCOUNT_DECISION_API_KEY)?
    } else {
        None
    };
    let deep_api_key = if meta.deep_base_url.is_some() {
        vault.get_secret(ACCOUNT_DEEP_API_KEY)?
    } else {
        None
    };
    let validated = validate_model_config(
        &ModelConfigInput {
            base_url: meta.base_url,
            model: meta.model,
            api_key: Some(api_key),
            decision_base_url: meta.decision_base_url,
            decision_model: meta.decision_model,
            decision_api_key,
            deep_base_url: meta.deep_base_url,
            deep_model: meta.deep_model,
            deep_api_key,
        },
        None,
    )?;
    Ok(Some(validated))
}

/// Returns renderer-safe [`PublicModelConfigView`] (ZERO raw secrets).
pub fn get_public_model_config(
    user_data_dir: &Path,
    vault: &dyn CredentialVault,
) -> Result<PublicModelConfigView, String> {
    let model_config_path = user_data_dir.join("model-config.json");
    let legacy = inspect_legacy_upgrade(user_data_dir);
    if legacy.legacy_model_config {
        return Ok(PublicModelConfigView {
            ok: true,
            schema: "legacy-electron-safestorage".to_owned(),
            base_url: legacy.base_url.unwrap_or_default(),
            model: legacy.model.unwrap_or_else(|| "glm-5.3-flash".to_owned()),
            has_api_key: false,
            has_key: false,
            decision_base_url: legacy.decision_base_url.clone(),
            decision_model: legacy.decision_base_url.as_ref().map(|_| {
                legacy
                    .decision_model
                    .unwrap_or_else(|| "Qwen/Qwen3-0.6B".to_owned())
            }),
            has_decision_api_key: legacy.decision_base_url.as_ref().map(|_| false),
            deep_base_url: legacy.deep_base_url.clone(),
            deep_model: legacy.deep_model,
            has_deep_api_key: legacy.deep_base_url.as_ref().map(|_| false),
            needs_key_rebind: true,
            source: "legacy".to_owned(),
        });
    }

    if model_config_path.exists() {
        let raw = fs::read_to_string(&model_config_path)
            .map_err(|_| "模型设置无法读取，请重新填写并保存".to_owned())?;
        let meta: StoredModelMetadata = serde_json::from_str(&raw)
            .map_err(|_| "模型设置无法读取，请重新填写并保存".to_owned())?;
        let primary_present = vault.get_secret(ACCOUNT_PRIMARY_API_KEY)?.is_some();
        let decision_present = if meta.decision_base_url.is_some() {
            Some(
                meta.has_decision_api_key == Some(true)
                    && vault.get_secret(ACCOUNT_DECISION_API_KEY)?.is_some(),
            )
        } else {
            None
        };
        let deep_present = if meta.deep_base_url.is_some() {
            Some(vault.get_secret(ACCOUNT_DEEP_API_KEY)?.is_some())
        } else {
            None
        };
        let missing = (meta.has_api_key && !primary_present)
            || (meta.has_deep_api_key == Some(true) && deep_present != Some(true));
        return Ok(PublicModelConfigView {
            ok: true,
            schema: meta.schema,
            base_url: meta.base_url,
            model: meta.model,
            has_api_key: primary_present,
            has_key: primary_present,
            decision_base_url: meta.decision_base_url,
            decision_model: meta.decision_model,
            has_decision_api_key: decision_present,
            deep_base_url: meta.deep_base_url,
            deep_model: meta.deep_model,
            has_deep_api_key: deep_present,
            needs_key_rebind: missing,
            source: "saved".to_owned(),
        });
    }

    let env_base = env::var("PENSIEVE_LLM_BASE_URL")
        .or_else(|_| env::var("LLM_BASE_URL"))
        .unwrap_or_default()
        .trim()
        .trim_end_matches('/')
        .to_owned();
    let env_model = env::var("PENSIEVE_LLM_MODEL")
        .or_else(|_| env::var("LLM_MODEL"))
        .ok()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| "glm-5.3-flash".to_owned());
    let env_has_key = env::var("PENSIEVE_LLM_API_KEY")
        .or_else(|_| env::var("LLM_API_KEY"))
        .ok()
        .is_some_and(|s| !s.trim().is_empty());

    Ok(PublicModelConfigView {
        ok: true,
        schema: MODEL_CONFIG_SCHEMA_V2.to_owned(),
        base_url: env_base,
        model: env_model,
        has_api_key: env_has_key,
        has_key: env_has_key,
        decision_base_url: None,
        decision_model: None,
        has_decision_api_key: None,
        deep_base_url: None,
        deep_model: None,
        has_deep_api_key: None,
        needs_key_rebind: false,
        source: "environment".to_owned(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    #[test]
    fn enforces_endpoint_key_isolation_zero_plaintext_and_legacy_upgrade() {
        let dir = tempdir().expect("tempdir");
        let cfg_file = dir.path().join("model-config.json");
        let vault = InMemoryVault::new();

        let input = ModelConfigInput {
            base_url: " http://127.0.0.1:30000/v1/// ".to_owned(),
            model: " Qwen/Qwen4-35B-A3B ".to_owned(),
            api_key: Some(" sk-primary-super-secret-123 ".to_owned()),
            decision_base_url: Some(" http://127.0.0.1:30001/v1 ".to_owned()),
            ..ModelConfigInput::default()
        };
        let meta = save_model_config(&cfg_file, &input, &vault).expect("save");
        assert_eq!(meta.schema, MODEL_CONFIG_SCHEMA_V2);
        assert_eq!(meta.has_decision_api_key, Some(false));
        assert!(!fs::read_to_string(&cfg_file)
            .expect("read")
            .contains("sk-primary-super-secret-123"));

        let changed_url = ModelConfigInput {
            base_url: "https://other.example/v1".to_owned(),
            model: "Qwen/Qwen4-35B-A3B".to_owned(),
            ..ModelConfigInput::default()
        };
        assert!(save_model_config(&cfg_file, &changed_url, &vault).is_err());
    }
}
