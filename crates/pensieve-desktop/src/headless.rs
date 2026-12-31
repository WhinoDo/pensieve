//! Headless CLI self-test and NDJSON RPC daemon (`--headless-self-test` & `--headless-daemon`).

use std::collections::HashMap;
use std::env;
use std::io::{self, BufRead, Write};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use base64::engine::general_purpose::STANDARD as BASE64_STANDARD;
use base64::Engine;
use serde_json::{json, Value};

use crate::keychain_config::{
    clear_model_config, get_public_model_config, inspect_legacy_upgrade,
    load_validated_model_config, resolve_user_data_dir, save_model_config, test_model_connection,
    validate_model_config, CredentialVault, FileMockVault, InMemoryVault, ModelConfigInput,
};
use crate::protocol_bridge::{BridgeHttpRequest, DesktopBridgeConfig, DesktopBridgeRuntime};
use crate::updater::{
    check_for_updates, compute_public_key_id_from_pem, load_trusted_public_keys,
    verify_update_manifest, MapUpdateFetcher, ReqwestUpdateFetcher, UpdateCheckOptions,
    EMBEDDED_HOT_UPDATE_PUBLIC_PEM,
};

/// Options controlling headless execution (`--headless-daemon` / `--headless-self-test`).
#[derive(Debug, Clone)]
pub struct HeadlessOptions {
    pub user_data_dir: Option<PathBuf>,
    pub frontend_dist: Option<PathBuf>,
    pub vault_file: Option<PathBuf>,
}

pub(crate) fn default_frontend_dist() -> Option<PathBuf> {
    if let Ok(explicit) = env::var("PENSIEVE_FRONTEND_DIST") {
        let trimmed = explicit.trim();
        if !trimmed.is_empty() {
            let p = PathBuf::from(trimmed);
            if p.exists() {
                return Some(p);
            }
        }
    }
    let repo_dist = PathBuf::from("frontend").join("dist");
    if repo_dist.join("index.html").is_file() {
        return Some(repo_dist);
    }
    if let Ok(exe) = env::current_exe() {
        for anc in exe.ancestors().skip(1).take(6) {
            let cand = anc.join("frontend").join("dist");
            if cand.join("index.html").is_file() {
                return Some(cand);
            }
        }
    }
    None
}

fn build_isolated_vault(vault_file: Option<&Path>) -> Arc<dyn CredentialVault> {
    if let Some(file) = vault_file {
        return Arc::new(FileMockVault::new(file.to_path_buf()));
    }
    if let Ok(env_file) = env::var("PENSIEVE_MOCK_VAULT_FILE") {
        let trimmed = env_file.trim();
        if !trimmed.is_empty() {
            return Arc::new(FileMockVault::new(PathBuf::from(trimmed)));
        }
    }
    Arc::new(InMemoryVault::new())
}

fn parse_cmd_headers(val: Option<&Value>) -> Vec<(String, String)> {
    let Some(v) = val else {
        return Vec::new();
    };
    if let Some(obj) = v.as_object() {
        return obj
            .iter()
            .filter_map(|(k, hv)| hv.as_str().map(|s| (k.clone(), s.to_owned())))
            .collect();
    }
    if let Some(arr) = v.as_array() {
        return arr
            .iter()
            .filter_map(|pair| {
                let items = pair.as_array()?;
                (items.len() == 2)
                    .then(|| Some((items[0].as_str()?.to_owned(), items[1].as_str()?.to_owned())))?
            })
            .collect();
    }
    Vec::new()
}

fn parse_cmd_body(cmd: &Value) -> Result<Vec<u8>, String> {
    let Some(body_val) = cmd.get("body") else {
        return Ok(Vec::new());
    };
    if body_val.is_null() {
        return Ok(Vec::new());
    }
    let is_b64 = cmd
        .get("body_encoding")
        .and_then(Value::as_str)
        .is_some_and(|enc| enc.eq_ignore_ascii_case("base64"));
    if let Some(s) = body_val.as_str() {
        if is_b64 {
            return BASE64_STANDARD
                .decode(s)
                .map_err(|_| "请求体 Base64 解码失败".to_owned());
        }
        return Ok(s.as_bytes().to_vec());
    }
    serde_json::to_vec(body_val).map_err(|e| format!("序列化 JSON 请求体失败: {e}"))
}

fn extract_model_input(cmd: &Value) -> Result<ModelConfigInput, String> {
    let payload = cmd.get("config").unwrap_or(cmd);
    serde_json::from_value::<ModelConfigInput>(payload.clone())
        .map_err(|_| "模型配置字段格式无效".to_owned())
}

async fn handle_check_updates_cmd(cmd_val: &Value) -> Value {
    let mut opts = UpdateCheckOptions::default();
    if let Some(cv) = cmd_val.get("current_version").and_then(Value::as_str) {
        opts.current_version = cv.to_owned();
    }
    if let Some(sv) = cmd_val.get("shell_version").and_then(Value::as_str) {
        opts.shell_version = Some(sv.to_owned());
    }
    if let Some(plat) = cmd_val.get("platform").and_then(Value::as_str) {
        opts.platform = plat.to_owned();
    }
    if let Some(arch) = cmd_val.get("arch").and_then(Value::as_str) {
        opts.arch = arch.to_owned();
    }
    if let Some(mirror) = cmd_val.get("mirror_base_url").and_then(Value::as_str) {
        opts.mirror_base_url = Some(mirror.to_owned());
    }
    if let Some(page) = cmd_val
        .get("mirror_release_page_url")
        .and_then(Value::as_str)
    {
        opts.mirror_release_page_url = Some(page.to_owned());
    }
    if let Some(api) = cmd_val.get("api_url").and_then(Value::as_str) {
        opts.api_url = api.to_owned();
    }
    if let Some(allow_http) = cmd_val.get("allow_loopback_http").and_then(Value::as_bool) {
        opts.allow_loopback_http = allow_http;
    }

    let mut env_override: HashMap<String, String> = HashMap::new();
    if let Ok(off) = env::var("PENSIEVE_OFFLINE") {
        env_override.insert("PENSIEVE_OFFLINE".to_owned(), off);
    }
    if let Some(off_bool) = cmd_val.get("offline").and_then(Value::as_bool) {
        env_override.insert(
            "PENSIEVE_OFFLINE".to_owned(),
            if off_bool { "1" } else { "0" }.to_owned(),
        );
    }
    if let Some(pem) = cmd_val.get("public_key_pem").and_then(Value::as_str) {
        env_override.insert("PENSIEVE_HOT_UPDATE_PUBLIC_KEY".to_owned(), pem.to_owned());
        env_override.insert(
            "PENSIEVE_HOT_UPDATE_TRUST_ENV_ONLY".to_owned(),
            "1".to_owned(),
        );
    }
    if !env_override.is_empty() {
        opts.env_override = Some(env_override);
    }

    let res = if let Some(mock_map) = cmd_val.get("mock_http").and_then(Value::as_object) {
        let mut fetcher = MapUpdateFetcher::default();
        for (u, entry) in mock_map {
            let status = entry
                .get("status")
                .and_then(Value::as_u64)
                .and_then(|n| u16::try_from(n).ok())
                .unwrap_or(200);
            fetcher
                .responses
                .insert(u.clone(), (status, entry.get("body").cloned()));
        }
        check_for_updates(&opts, &fetcher).await
    } else {
        match ReqwestUpdateFetcher::new(Duration::from_secs(8)) {
            Ok(fetcher) => check_for_updates(&opts, &fetcher).await,
            Err(err) => Err(err),
        }
    };
    match res {
        Ok(result) => json!({"ok": true, "result": result}),
        Err(err) => json!({"ok": false, "error": err}),
    }
}

async fn handle_rpc_command(
    cmd_val: &Value,
    runtime: &Arc<DesktopBridgeRuntime>,
    user_data_dir: &Path,
    vault: &Arc<dyn CredentialVault>,
) -> (Value, bool) {
    let cmd_name = cmd_val.get("cmd").and_then(Value::as_str).unwrap_or("");
    let model_cfg_path = user_data_dir.join("model-config.json");

    match cmd_name {
        "shutdown" => {
            runtime.shutdown().await;
            (json!({"ok": true, "shutdown": true}), true)
        }
        "uri_request" => {
            let method = cmd_val
                .get("method")
                .and_then(Value::as_str)
                .unwrap_or("GET")
                .to_owned();
            let uri = cmd_val
                .get("url")
                .or_else(|| cmd_val.get("uri"))
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            let headers = parse_cmd_headers(cmd_val.get("headers"));
            let body = match parse_cmd_body(cmd_val) {
                Ok(b) => b,
                Err(err) => return (json!({"ok": false, "error": err}), false),
            };
            let resp = runtime
                .dispatch(BridgeHttpRequest {
                    method,
                    uri,
                    headers,
                    body,
                })
                .await;
            let mut header_map = serde_json::Map::new();
            for (k, v) in &resp.headers {
                header_map.insert(k.to_ascii_lowercase(), Value::String(v.clone()));
            }
            let body_b64 = BASE64_STANDARD.encode(&resp.body);
            let body_utf8 = String::from_utf8(resp.body.clone()).ok();
            let parsed_json = serde_json::from_slice::<Value>(&resp.body).ok();
            (
                json!({
                    "ok": true,
                    "status": resp.status,
                    "headers": header_map,
                    "header_list": resp.headers,
                    "body_utf8": body_utf8,
                    "body_base64": body_b64,
                    "json": parsed_json,
                }),
                false,
            )
        }
        "save_model_config" => match extract_model_input(cmd_val) {
            Ok(input) => match save_model_config(&model_cfg_path, &input, vault.as_ref()) {
                Ok(meta) => {
                    match load_validated_model_config(&model_cfg_path, vault.as_ref()) {
                        Ok(Some(validated)) => runtime.apply_model_config(&validated),
                        _ => runtime.scrub_model_config(),
                    }
                    (json!({"ok": true, "metadata": meta}), false)
                }
                Err(err) => (json!({"ok": false, "error": err}), false),
            },
            Err(err) => (json!({"ok": false, "error": err}), false),
        },
        "get_model_config" => match get_public_model_config(user_data_dir, vault.as_ref()) {
            Ok(view) => (
                serde_json::to_value(view).unwrap_or_else(|_| json!({"ok": false})),
                false,
            ),
            Err(err) => (json!({"ok": false, "error": err}), false),
        },
        "clear_model_config" => match clear_model_config(&model_cfg_path, vault.as_ref()) {
            Ok(()) => {
                runtime.scrub_model_config();
                (json!({"ok": true}), false)
            }
            Err(err) => (json!({"ok": false, "error": err}), false),
        },
        "test_model_config" => {
            let Ok(input) = extract_model_input(cmd_val) else {
                return (json!({"ok": false, "error": "模型配置字段格式无效"}), false);
            };
            let prev = load_validated_model_config(&model_cfg_path, vault.as_ref())
                .ok()
                .flatten();
            match validate_model_config(&input, prev.as_ref()) {
                Ok(v) => match test_model_connection(&v).await {
                    Ok(()) => (json!({"ok": true}), false),
                    Err(err) => (json!({"ok": false, "error": err}), false),
                },
                Err(err) => (json!({"ok": false, "error": err}), false),
            }
        }
        "inspect_legacy" => {
            let report = inspect_legacy_upgrade(user_data_dir);
            let mut obj = serde_json::to_value(&report)
                .ok()
                .and_then(|v| v.as_object().cloned())
                .unwrap_or_default();
            obj.insert("ok".to_owned(), Value::Bool(true));
            (Value::Object(obj), false)
        }
        "verify_update_manifest" => {
            let manifest = cmd_val.get("manifest").cloned().unwrap_or(Value::Null);
            let current_ver = cmd_val.get("current_version").and_then(Value::as_str);
            let mut env_map = HashMap::new();
            if let Some(pem) = cmd_val.get("public_key_pem").and_then(Value::as_str) {
                env_map.insert("PENSIEVE_HOT_UPDATE_PUBLIC_KEY".to_owned(), pem.to_owned());
            }
            if cmd_val
                .get("trust_env_only")
                .and_then(Value::as_bool)
                .unwrap_or(false)
            {
                env_map.insert(
                    "PENSIEVE_HOT_UPDATE_TRUST_ENV_ONLY".to_owned(),
                    "1".to_owned(),
                );
            }
            let keys = if env_map.is_empty() {
                load_trusted_public_keys(None)
            } else {
                load_trusted_public_keys(Some(&env_map))
            };
            let outcome = verify_update_manifest(&manifest, &keys, current_ver);
            let embedded_kid =
                compute_public_key_id_from_pem(EMBEDDED_HOT_UPDATE_PUBLIC_PEM).unwrap_or_default();
            (
                json!({
                    "ok": true,
                    "valid": outcome.valid,
                    "reason": outcome.reason,
                    "key_id": outcome.key_id,
                    "version": outcome.version,
                    "embedded_key_id": embedded_kid,
                }),
                false,
            )
        }
        "check_updates" => (handle_check_updates_cmd(cmd_val).await, false),
        other => (
            json!({"ok": false, "error": format!("未知命令: {other}")}),
            false,
        ),
    }
}

fn write_stdout_line(val: &Value) -> io::Result<()> {
    let mut out = io::stdout().lock();
    writeln!(out, "{val}")?;
    out.flush()
}

/// Runs a deterministic self-test (`--headless-self-test`) in an ephemeral temp directory.
pub async fn run_headless_self_test(opts: HeadlessOptions) -> anyhow::Result<()> {
    let temp_guard = if opts.user_data_dir.is_none()
        && env::var("PENSIEVE_USER_DATA")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .is_none()
    {
        Some(
            tempfile::Builder::new()
                .prefix("pensieve-selftest-")
                .tempdir()?,
        )
    } else {
        None
    };

    let user_data_dir = match (&opts.user_data_dir, &temp_guard) {
        (Some(explicit), _) => explicit.clone(),
        (None, Some(td)) => td.path().to_path_buf(),
        (None, None) => resolve_user_data_dir(None),
    };
    let mut cfg = DesktopBridgeConfig::new(
        user_data_dir,
        opts.frontend_dist.or_else(default_frontend_dist),
    );
    cfg.auto_sync_lite = false;

    let runtime = DesktopBridgeRuntime::start(cfg).await?;
    let health = runtime
        .dispatch(BridgeHttpRequest {
            method: "GET".to_owned(),
            uri: "pensieve://app/api/health".to_owned(),
            headers: vec![("Origin".to_owned(), "pensieve://app".to_owned())],
            body: Vec::new(),
        })
        .await;
    let agent_port = runtime.agent_port();
    let endpoint_exists = runtime.agent_endpoint_file().is_file();
    runtime.shutdown().await;
    let endpoint_removed = !runtime.agent_endpoint_file().exists();
    let key_id = compute_public_key_id_from_pem(EMBEDDED_HOT_UPDATE_PUBLIC_PEM)
        .map_err(|e| anyhow::anyhow!(e))?;

    if health.status != 200 || !endpoint_exists || !endpoint_removed {
        anyhow::bail!("self-test failed: status={}", health.status);
    }
    write_stdout_line(&json!({
        "ok": true,
        "mode": "headless-self-test",
        "health_status": health.status,
        "agent_port": agent_port,
        "endpoint_cleaned": endpoint_removed,
        "embedded_update_key_id": key_id,
    }))?;
    Ok(())
}

/// Runs the interactive NDJSON stdin/stdout daemon (`--headless-daemon`).
pub async fn run_headless_daemon(opts: HeadlessOptions) -> anyhow::Result<()> {
    let user_data_dir = resolve_user_data_dir(opts.user_data_dir.as_deref());
    let frontend_dist = opts.frontend_dist.or_else(default_frontend_dist);
    let vault = build_isolated_vault(opts.vault_file.as_deref());
    let legacy = inspect_legacy_upgrade(&user_data_dir);

    let model_cfg_path = user_data_dir.join("model-config.json");
    let loaded_model = load_validated_model_config(&model_cfg_path, vault.as_ref())
        .ok()
        .flatten();

    let mut bridge_cfg = DesktopBridgeConfig::new(user_data_dir.clone(), frontend_dist);
    bridge_cfg.model_config = loaded_model;

    let runtime = DesktopBridgeRuntime::start(bridge_cfg).await?;
    let embedded_kid =
        compute_public_key_id_from_pem(EMBEDDED_HOT_UPDATE_PUBLIC_PEM).unwrap_or_default();

    write_stdout_line(&json!({
        "ready": true,
        "agent_port": runtime.agent_port(),
        "agent_endpoint_file": runtime.agent_endpoint_file().to_string_lossy(),
        "user_data_dir": user_data_dir.to_string_lossy(),
        "embedded_update_key_id": embedded_kid,
        "lite_sync_startup": runtime.lite_sync_startup(),
        "legacy": legacy,
    }))?;

    let (line_tx, mut line_rx) = tokio::sync::mpsc::channel::<String>(32);
    std::thread::spawn(move || {
        let stdin = io::stdin();
        for line in stdin.lock().lines() {
            match line {
                Ok(text) => {
                    if line_tx.blocking_send(text).is_err() {
                        break;
                    }
                }
                Err(_) => break,
            }
        }
    });

    while let Some(line) = line_rx.recv().await {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let parsed: Value = match serde_json::from_str(trimmed) {
            Ok(v) => v,
            Err(err) => {
                write_stdout_line(&json!({"ok": false, "error": format!("JSON 解析失败: {err}")}))?;
                continue;
            }
        };
        let (reply, should_exit) =
            handle_rpc_command(&parsed, &runtime, &user_data_dir, &vault).await;
        write_stdout_line(&reply)?;
        if should_exit {
            return Ok(());
        }
    }

    runtime.shutdown().await;
    Ok(())
}
