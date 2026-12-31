//! Pluggable credential vaults (`OsKeyringVault`, `InMemoryVault`, `FileMockVault`),
//! userData directory resolution, and bounded 1 MiB connection tester (`test_model_connection`).

use std::collections::HashMap;
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::Duration;

use futures_util::StreamExt;
use reqwest::redirect::Policy;
use serde_json::{json, Value};

use crate::keychain_config::{ValidatedModelConfig, KEYRING_SERVICE_DEFAULT};
use crate::window_state::write_bytes_atomic_0600;

const MAX_RESPONSE_BYTES: usize = 1024 * 1024;
const PROBE_TIMEOUT: Duration = Duration::from_secs(15);

/// Pluggable credential storage abstraction isolating OS Keychain from automated tests.
pub trait CredentialVault: Send + Sync {
    fn get_secret(&self, account: &str) -> Result<Option<String>, String>;
    fn set_secret(&self, account: &str, secret: &str) -> Result<(), String>;
    fn delete_secret(&self, account: &str) -> Result<(), String>;
}

/// Production native OS credential store (macOS Keychain / Windows Credential Manager).
pub struct OsKeyringVault {
    service: String,
}

impl Default for OsKeyringVault {
    fn default() -> Self {
        Self::new(KEYRING_SERVICE_DEFAULT)
    }
}

impl OsKeyringVault {
    #[must_use]
    pub fn new(service: impl Into<String>) -> Self {
        Self {
            service: service.into(),
        }
    }
}

impl CredentialVault for OsKeyringVault {
    fn get_secret(&self, account: &str) -> Result<Option<String>, String> {
        let entry = keyring::Entry::new(&self.service, account)
            .map_err(|_| "系统密钥链初始化失败".to_owned())?;
        match entry.get_password() {
            Ok(secret) => Ok(Some(secret)),
            Err(keyring::Error::NoEntry) => Ok(None),
            Err(_) => Err("无法读取系统密钥链中的模型密钥，请重新填写并保存".to_owned()),
        }
    }

    fn set_secret(&self, account: &str, secret: &str) -> Result<(), String> {
        let entry = keyring::Entry::new(&self.service, account)
            .map_err(|_| "系统密钥链初始化失败".to_owned())?;
        entry
            .set_password(secret)
            .map_err(|_| "系统无法加密保存密钥，设置未保存".to_owned())
    }

    fn delete_secret(&self, account: &str) -> Result<(), String> {
        let entry = keyring::Entry::new(&self.service, account)
            .map_err(|_| "系统密钥链初始化失败".to_owned())?;
        match entry.delete_credential() {
            Ok(()) | Err(keyring::Error::NoEntry) => Ok(()),
            Err(_) => Err("无法清理系统密钥链中的旧密钥".to_owned()),
        }
    }
}

/// Ephemeral in-memory vault for unit tests (zero interaction with OS Keychain).
#[derive(Default)]
pub struct InMemoryVault {
    entries: Mutex<HashMap<String, String>>,
}

impl InMemoryVault {
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }
}

impl CredentialVault for InMemoryVault {
    fn get_secret(&self, account: &str) -> Result<Option<String>, String> {
        let guard = self
            .entries
            .lock()
            .map_err(|_| "vault poisoned".to_owned())?;
        Ok(guard.get(account).cloned())
    }

    fn set_secret(&self, account: &str, secret: &str) -> Result<(), String> {
        let mut guard = self
            .entries
            .lock()
            .map_err(|_| "vault poisoned".to_owned())?;
        guard.insert(account.to_owned(), secret.to_owned());
        Ok(())
    }

    fn delete_secret(&self, account: &str) -> Result<(), String> {
        let mut guard = self
            .entries
            .lock()
            .map_err(|_| "vault poisoned".to_owned())?;
        guard.remove(account);
        Ok(())
    }
}

/// File-backed isolated mock vault (`--vault-file <tmp>`) for subprocess E2E tests across restarts.
pub struct FileMockVault {
    path: PathBuf,
    lock: Mutex<()>,
}

impl FileMockVault {
    #[must_use]
    pub fn new(path: impl Into<PathBuf>) -> Self {
        Self {
            path: path.into(),
            lock: Mutex::new(()),
        }
    }

    fn read_map(&self) -> Result<HashMap<String, String>, String> {
        if !self.path.exists() {
            return Ok(HashMap::new());
        }
        let raw = fs::read_to_string(&self.path).map_err(|_| "无法读取测试密钥库".to_owned())?;
        serde_json::from_str(&raw).map_err(|_| "测试密钥库格式损坏".to_owned())
    }

    fn write_map(&self, map: &HashMap<String, String>) -> Result<(), String> {
        let bytes = serde_json::to_vec(map).map_err(|_| "序列化测试密钥库失败".to_owned())?;
        write_bytes_atomic_0600(&self.path, &bytes).map_err(|_| "写入测试密钥库失败".to_owned())
    }
}

impl CredentialVault for FileMockVault {
    fn get_secret(&self, account: &str) -> Result<Option<String>, String> {
        let _g = self.lock.lock().map_err(|_| "vault poisoned".to_owned())?;
        Ok(self.read_map()?.get(account).cloned())
    }

    fn set_secret(&self, account: &str, secret: &str) -> Result<(), String> {
        let _g = self.lock.lock().map_err(|_| "vault poisoned".to_owned())?;
        let mut map = self.read_map()?;
        map.insert(account.to_owned(), secret.to_owned());
        self.write_map(&map)
    }

    fn delete_secret(&self, account: &str) -> Result<(), String> {
        let _g = self.lock.lock().map_err(|_| "vault poisoned".to_owned())?;
        let mut map = self.read_map()?;
        map.remove(account);
        self.write_map(&map)
    }
}

/// Resolves the canonical `Pensieve` userData directory matching Electron's default paths
/// (`~/Library/Application Support/Pensieve` on macOS, `%APPDATA%\Pensieve` on Windows).
#[must_use]
pub fn resolve_user_data_dir(explicit_override: Option<&Path>) -> PathBuf {
    if let Some(p) = explicit_override {
        return p.to_path_buf();
    }
    if let Ok(env_dir) = env::var("PENSIEVE_USER_DATA") {
        let trimmed = env_dir.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed);
        }
    }
    if cfg!(target_os = "macos") {
        if let Ok(home) = env::var("HOME") {
            if !home.trim().is_empty() {
                return PathBuf::from(home)
                    .join("Library")
                    .join("Application Support")
                    .join("Pensieve");
            }
        }
    } else if cfg!(target_os = "windows") {
        if let Ok(appdata) = env::var("APPDATA") {
            if !appdata.trim().is_empty() {
                return PathBuf::from(appdata).join("Pensieve");
            }
        }
        if let Ok(profile) = env::var("USERPROFILE") {
            if !profile.trim().is_empty() {
                return PathBuf::from(profile)
                    .join("AppData")
                    .join("Roaming")
                    .join("Pensieve");
            }
        }
    } else {
        if let Ok(xdg) = env::var("XDG_DATA_HOME") {
            if !xdg.trim().is_empty() {
                return PathBuf::from(xdg).join("Pensieve");
            }
        }
        if let Ok(home) = env::var("HOME") {
            if !home.trim().is_empty() {
                return PathBuf::from(home)
                    .join(".local")
                    .join("share")
                    .join("Pensieve");
            }
        }
    }
    PathBuf::from("local-user-data")
}

async fn read_bounded_json(resp: reqwest::Response, err_msg: &str) -> Result<Value, String> {
    let mut stream = resp.bytes_stream();
    let mut buf = Vec::new();
    while let Some(chunk_res) = stream.next().await {
        let chunk = chunk_res.map_err(|_| err_msg.to_owned())?;
        if buf.len().saturating_add(chunk.len()) > MAX_RESPONSE_BYTES {
            return Err(err_msg.to_owned());
        }
        buf.extend_from_slice(&chunk);
    }
    serde_json::from_slice(&buf).map_err(|_| err_msg.to_owned())
}

fn has_valid_chat_choice(val: &Value) -> bool {
    val.get("choices")
        .and_then(Value::as_array)
        .and_then(|arr| arr.first())
        .and_then(|first| first.get("message"))
        .is_some_and(Value::is_object)
}

/// Probes `<baseUrl>/chat/completions`, optional `<decisionBaseUrl>/v1/decisions`
/// (sending Bearer ONLY when `decisionApiKey` is set!), and optional `<deepBaseUrl>/chat/completions`.
pub async fn test_model_connection(config: &ValidatedModelConfig) -> Result<(), String> {
    let client = reqwest::Client::builder()
        .redirect(Policy::none())
        .timeout(PROBE_TIMEOUT)
        .build()
        .map_err(|_| "初始化网络检测客户端失败".to_owned())?;

    let primary_resp = client
        .post(format!("{}/chat/completions", config.base_url))
        .header("content-type", "application/json")
        .header("authorization", format!("Bearer {}", config.api_key))
        .json(&json!({
            "model": config.model,
            "messages": [{"role": "user", "content": "Reply with OK."}],
            "max_tokens": 16,
            "stream": false,
        }))
        .send()
        .await
        .map_err(|_| "连接失败或超时，请检查 API 地址与网络".to_owned())?;

    if primary_resp.status().is_redirection() {
        return Err("连接失败或超时，请检查 API 地址与网络".to_owned());
    }
    if !primary_resp.status().is_success() {
        let code = primary_resp.status().as_u16();
        if matches!(code, 401 | 403) {
            return Err("认证失败，请检查密钥及模型权限".to_owned());
        }
        return Err(format!("模型接口返回 HTTP {code}，请检查地址和模型名称"));
    }
    let primary_json = read_bounded_json(
        primary_resp,
        "接口未返回有效的对话结果，请检查 API 地址和模型兼容性",
    )
    .await?;
    if !has_valid_chat_choice(&primary_json) {
        return Err("接口未返回有效的对话结果，请检查 API 地址和模型兼容性".to_owned());
    }

    if let Some(ref dec_base) = config.decision_base_url {
        let mut req = client
            .post(format!("{dec_base}/v1/decisions"))
            .header("content-type", "application/json")
            .json(&json!({
                "model": config.decision_model.as_deref().unwrap_or("Qwen/Qwen3-0.6B"),
                "input": "ping",
                "questions": [{"id": "ok", "type": "yes_no", "question": "Is this reachable?"}],
            }));
        if let Some(ref dec_key) = config.decision_api_key.as_ref().filter(|k| !k.is_empty()) {
            req = req.header("authorization", format!("Bearer {dec_key}"));
        }
        let dec_resp = req
            .send()
            .await
            .map_err(|_| "决策端点连接失败或超时，请检查 :30001 地址与服务状态".to_owned())?;
        if dec_resp.status().is_redirection() {
            return Err("决策端点连接失败或超时，请检查 :30001 地址与服务状态".to_owned());
        }
        if !dec_resp.status().is_success() {
            let code = dec_resp.status().as_u16();
            if matches!(code, 401 | 403) {
                return Err("决策端点认证失败，请检查密钥及权限".to_owned());
            }
            return Err(format!(
                "决策端点返回 HTTP {code}，请检查 /v1/decisions 地址和模型名称"
            ));
        }
        let dec_json = read_bounded_json(
            dec_resp,
            "决策端点未返回有效的 /v1/decisions 结构，请检查 SGLang 服务",
        )
        .await?;
        let has_decisions = ["answers", "decisions", "results", "outputs"]
            .iter()
            .any(|k| {
                dec_json
                    .get(*k)
                    .is_some_and(|v| v.is_object() || v.is_array())
            });
        if !has_decisions {
            return Err("决策端点未返回有效的 /v1/decisions 结构，请检查 SGLang 服务".to_owned());
        }
    }

    if let (Some(ref deep_base), Some(ref deep_model), Some(ref deep_key)) = (
        &config.deep_base_url,
        &config.deep_model,
        &config.deep_api_key,
    ) {
        let deep_resp = client
            .post(format!("{deep_base}/chat/completions"))
            .header("content-type", "application/json")
            .header("authorization", format!("Bearer {deep_key}"))
            .json(&json!({
                "model": deep_model,
                "messages": [{"role": "user", "content": "Reply with OK."}],
                "max_tokens": 16,
                "stream": false,
            }))
            .send()
            .await
            .map_err(|_| "广域大模型接口连接失败或超时，请检查地址与网络".to_owned())?;
        if deep_resp.status().is_redirection() {
            return Err("广域大模型接口连接失败或超时，请检查地址与网络".to_owned());
        }
        if !deep_resp.status().is_success() {
            let code = deep_resp.status().as_u16();
            if matches!(code, 401 | 403) {
                return Err("广域大模型接口认证失败，请检查密钥及模型权限".to_owned());
            }
            return Err(format!(
                "广域大模型接口返回 HTTP {code}，请检查地址和模型名称"
            ));
        }
        let deep_json = read_bounded_json(
            deep_resp,
            "广域大模型接口未返回有效的对话结果，请检查兼容性",
        )
        .await?;
        if !has_valid_chat_choice(&deep_json) {
            return Err("广域大模型接口未返回有效的对话结果，请检查兼容性".to_owned());
        }
    }
    Ok(())
}
