//! Idempotent MCP server configuration installer (`pensieve-cli install-mcp`).
//!
//! Safely merges the `"pensieve"` MCP server entry into target host JSON config files
//! using atomic `0o600` temp-file replacement without clobbering sibling servers or tokens.

use crate::client::home_dir;
use crate::hook::{atomic_write_json_0600, expand_tilde};
use serde_json::{json, Map, Value};
use std::env;
use std::fs;
use std::path::{Path, PathBuf};

const CLAUDE_MCP_ALLOW_RULE: &str = "mcp__pensieve__*";

#[derive(Debug, Clone)]
pub struct InstallMcpOptions {
    pub client: String,
    pub claude_settings: Option<PathBuf>,
    pub config_path: Option<PathBuf>,
    pub data_dir: Option<PathBuf>,
    pub binary_override: Option<PathBuf>,
}

fn resolve_cli_binary_path(override_bin: Option<&Path>) -> Result<PathBuf, String> {
    if let Some(p) = override_bin {
        return Ok(expand_tilde(p));
    }
    let exe = env::current_exe().map_err(|e| format!("无法解析当前可执行文件路径：{e}"))?;
    Ok(fs::canonicalize(&exe).unwrap_or(exe))
}

fn load_existing_json_object(path: &Path) -> Result<(Map<String, Value>, Option<String>), String> {
    if !path.exists() {
        return Ok((Map::new(), None));
    }
    if !path.is_file() {
        return Err(format!("目标配置路径不是普通文件：{}", path.display()));
    }
    let raw = fs::read_to_string(path)
        .map_err(|e| format!("读取配置文件失败（{}）：{e}", path.display()))?;
    if raw.trim().is_empty() {
        return Ok((Map::new(), Some(raw)));
    }
    let parsed: Value = serde_json::from_str(&raw)
        .map_err(|e| format!("解析配置文件 JSON 失败（{}）：{e}", path.display()))?;
    let Value::Object(obj) = parsed else {
        return Err(format!("配置文件顶层必须是 JSON 对象：{}", path.display()));
    };
    Ok((obj, Some(raw)))
}

fn ensure_mode_0600(path: &Path) {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if let Ok(meta) = fs::metadata(path) {
            let mut perms = meta.permissions();
            if perms.mode() & 0o777 != 0o600 {
                perms.set_mode(0o600);
                let _ = fs::set_permissions(path, perms);
            }
        }
    }
    #[cfg(not(unix))]
    {
        let _ = path;
    }
}

fn write_object_if_changed_0600(
    path: &Path,
    next_obj: Map<String, Value>,
    existing_raw: Option<&str>,
) -> Result<bool, String> {
    let next_val = Value::Object(next_obj);
    let mut rendered =
        serde_json::to_string_pretty(&next_val).map_err(|e| format!("序列化 JSON 失败：{e}"))?;
    rendered.push('\n');

    if let Some(prev) = existing_raw {
        if prev == rendered {
            ensure_mode_0600(path);
            return Ok(false);
        }
    }

    atomic_write_json_0600(path, &next_val)
        .map_err(|e| format!("原子写入配置文件失败（{}）：{e}", path.display()))?;
    ensure_mode_0600(path);
    Ok(true)
}

fn merge_pensieve_mcp_entry(
    config_path: &Path,
    client_label: &str,
    command_str: &str,
    args: &[String],
) -> Result<Value, String> {
    let (mut root, existing_raw) = load_existing_json_object(config_path)?;

    let servers_val = root
        .entry("mcpServers".to_string())
        .or_insert_with(|| Value::Object(Map::new()));
    if servers_val.is_null() {
        *servers_val = Value::Object(Map::new());
    }
    let Some(servers_obj) = servers_val.as_object_mut() else {
        return Err(format!(
            "配置文件中的 mcpServers 必须是 JSON 对象：{}",
            config_path.display()
        ));
    };

    let mut pensieve_entry = servers_obj
        .get("pensieve")
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    pensieve_entry.insert(
        "command".to_string(),
        Value::String(command_str.to_string()),
    );
    pensieve_entry.insert(
        "args".to_string(),
        Value::Array(args.iter().cloned().map(Value::String).collect()),
    );
    servers_obj.insert("pensieve".to_string(), Value::Object(pensieve_entry));

    let changed = write_object_if_changed_0600(config_path, root, existing_raw.as_deref())?;
    Ok(json!({
        "client": client_label,
        "config_path": config_path.to_string_lossy(),
        "command": command_str,
        "args": args,
        "changed": changed,
        "already_configured": !changed,
    }))
}

fn configure_claude_permissions(settings_path: &Path) -> Result<Value, String> {
    let (mut root, existing_raw) = load_existing_json_object(settings_path)?;

    let perms_val = root
        .entry("permissions".to_string())
        .or_insert_with(|| Value::Object(Map::new()));
    if !perms_val.is_object() {
        *perms_val = Value::Object(Map::new());
    }
    let perms_obj = perms_val
        .as_object_mut()
        .ok_or("permissions 对象初始化失败")?;
    let allow_val = perms_obj
        .entry("allow".to_string())
        .or_insert_with(|| Value::Array(Vec::new()));
    if !allow_val.is_array() {
        *allow_val = Value::Array(Vec::new());
    }
    let allow_arr = allow_val.as_array_mut().ok_or("allow 数组初始化失败")?;

    let already_present = allow_arr
        .iter()
        .any(|v| v.as_str() == Some(CLAUDE_MCP_ALLOW_RULE));
    if !already_present {
        allow_arr.push(Value::String(CLAUDE_MCP_ALLOW_RULE.to_string()));
    }

    let changed = if already_present && existing_raw.is_some() {
        ensure_mode_0600(settings_path);
        false
    } else {
        write_object_if_changed_0600(settings_path, root, existing_raw.as_deref())?
    };

    Ok(json!({
        "client": "claude",
        "path": settings_path.to_string_lossy(),
        "rule": CLAUDE_MCP_ALLOW_RULE,
        "added": changed,
        "already_present": !changed,
    }))
}

pub fn run_install_mcp(opts: &InstallMcpOptions) -> Result<Value, String> {
    let normalized_client = opts.client.trim().to_ascii_lowercase();
    if !matches!(
        normalized_client.as_str(),
        "claude" | "antigravity" | "codex" | "all"
    ) {
        return Err(format!(
            "非法 --client 参数：{:?}（仅支持 claude、antigravity、codex、all）",
            opts.client
        ));
    }

    let bin_path = resolve_cli_binary_path(opts.binary_override.as_deref())?;
    let command_str = bin_path.to_string_lossy().to_string();

    let mut args = vec!["mcp".to_string()];
    if let Some(ref dir) = opts.data_dir {
        let trimmed = dir.to_string_lossy();
        if !trimmed.trim().is_empty() {
            let expanded = expand_tilde(Path::new(trimmed.trim()));
            args.push("--data-dir".to_string());
            args.push(expanded.to_string_lossy().to_string());
        }
    }

    let targets: Vec<(&str, PathBuf)> = if let Some(ref explicit_cfg) = opts.config_path {
        let label = match normalized_client.as_str() {
            "antigravity" => "antigravity",
            "codex" => "codex",
            "all" => "all",
            _ => "claude",
        };
        vec![(label, expand_tilde(explicit_cfg))]
    } else {
        let home = home_dir().ok_or_else(|| "无法解析用户主目录 HOME".to_string())?;
        match normalized_client.as_str() {
            "claude" => vec![("claude", home.join(".claude.json"))],
            "antigravity" => vec![(
                "antigravity",
                home.join(".gemini")
                    .join("antigravity")
                    .join("mcp_config.json"),
            )],
            "codex" => vec![("codex", home.join(".codex").join("mcp_config.json"))],
            "all" => vec![
                ("claude", home.join(".claude.json")),
                (
                    "antigravity",
                    home.join(".gemini")
                        .join("antigravity")
                        .join("mcp_config.json"),
                ),
                ("codex", home.join(".codex").join("mcp_config.json")),
            ],
            _ => unreachable!(),
        }
    };

    let mut target_reports = Vec::with_capacity(targets.len());
    let mut any_changed = false;
    for (label, path) in &targets {
        let rep = merge_pensieve_mcp_entry(path, label, &command_str, &args)?;
        if rep.get("changed").and_then(Value::as_bool) == Some(true) {
            any_changed = true;
        }
        target_reports.push(rep);
    }

    let claude_perms = if let Some(ref explicit_settings) = opts.claude_settings {
        let expanded = expand_tilde(explicit_settings);
        Some(configure_claude_permissions(&expanded)?)
    } else if opts.config_path.is_none() && matches!(normalized_client.as_str(), "claude" | "all") {
        if let Some(home) = home_dir() {
            let default_settings = home.join(".claude").join("settings.json");
            Some(configure_claude_permissions(&default_settings)?)
        } else {
            None
        }
    } else {
        None
    };

    let primary_path = targets
        .first()
        .map(|(_, p)| p.to_string_lossy().to_string())
        .unwrap_or_default();

    let mut out = Map::new();
    out.insert("ok".to_string(), Value::Bool(true));
    out.insert("client".to_string(), Value::String(normalized_client));
    out.insert("command".to_string(), Value::String(command_str.clone()));
    out.insert("binary".to_string(), Value::String(command_str));
    out.insert(
        "args".to_string(),
        Value::Array(args.into_iter().map(Value::String).collect()),
    );
    out.insert("config_path".to_string(), Value::String(primary_path));
    out.insert("changed".to_string(), Value::Bool(any_changed));
    out.insert("targets".to_string(), Value::Array(target_reports));
    if let Some(perms) = claude_perms {
        out.insert("claude_permissions".to_string(), perms);
    }
    Ok(Value::Object(out))
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    #[test]
    fn install_mcp_is_idempotent_and_preserves_existing_servers_and_env() {
        let dir = tempdir().expect("tempdir");
        let cfg_path = dir.path().join("mcp_config.json");
        let settings_path = dir.path().join("settings.json");
        let fake_bin = dir.path().join("pensieve-cli");

        fs::write(
            &cfg_path,
            serde_json::to_string_pretty(&json!({
                "mcpServers": {
                    "other": { "command": "node", "args": ["srv.js"] },
                    "pensieve": {
                        "command": "python3",
                        "args": ["old.py", "mcp"],
                        "env": { "PENSIEVE_AGENT_TOKEN": "psv_keep" }
                    }
                }
            }))
            .expect("serialize"),
        )
        .expect("write initial");

        let opts = InstallMcpOptions {
            client: "claude".to_string(),
            claude_settings: Some(settings_path.clone()),
            config_path: Some(cfg_path.clone()),
            data_dir: Some(dir.path().join("data")),
            binary_override: Some(fake_bin.clone()),
        };

        let res1 = run_install_mcp(&opts).expect("first install");
        assert_eq!(res1["ok"], true);
        assert_eq!(res1["changed"], true);

        let res2 = run_install_mcp(&opts).expect("second install");
        assert_eq!(res2["ok"], true);
        assert_eq!(res2["changed"], false);
        assert_eq!(res2["claude_permissions"]["already_present"], true);

        let saved: Value =
            serde_json::from_str(&fs::read_to_string(&cfg_path).expect("read")).expect("parse");
        assert_eq!(saved["mcpServers"]["other"]["command"], "node");
        assert_eq!(
            saved["mcpServers"]["pensieve"]["command"],
            fake_bin.to_string_lossy().as_ref()
        );
        assert_eq!(
            saved["mcpServers"]["pensieve"]["env"]["PENSIEVE_AGENT_TOKEN"],
            "psv_keep"
        );
        assert_eq!(saved["mcpServers"]["pensieve"]["args"][0], "mcp");
    }
}
