//! Ultra-fast (<5ms) Antigravity lifecycle hook dispatcher (`pensieve-cli hook`).
//!
//! Strictly fail-open: never panics and always exits with code `0`, emitting
//! `{"decision":"stop"}` on `Stop` events or `{}` on any other malformed/unexpected condition.

use crate::client::{
    candidate_endpoint_files, home_dir, is_loopback_host, percent_encode_segment,
    validate_loopback_base_url,
};
use crate::lite_store::{default_lite_db_path, now_iso, project_board_view};
use regex::Regex;
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::env;
use std::fs::{self, OpenOptions};
use std::io::{self, BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::OnceLock;
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use uuid::Uuid;

pub const MAX_HOOK_STDIN_BYTES: usize = 4 * 1024 * 1024;
pub const POST_TOOL_THROTTLE_SECONDS: f64 = 4.0;
pub const MAX_INJECT_OUTLINE_CHARS: usize = 560;
const DESKTOP_FAST_TIMEOUT_MS: u64 = 200;
const MAX_DESKTOP_FAST_RESPONSE_BYTES: usize = 2 * 1024 * 1024;
const LITE_RO_TIMEOUT_MS: u64 = 50;
const SESSION_DIR_NAME: &str = "parallel_sessions";
const CONFIG_FILE_NAME: &str = "parallel_config.json";
const MAX_SESSION_AGE_SECS: u64 = 14 * 24 * 3600;

const HYDRATED_MCP_ENV_KEYS: &[&str] = &[
    "PENSIEVE_AGENT_TOKEN",
    "PENSIEVE_API_URL",
    "PENSIEVE_ENDPOINT_FILE",
    "PENSIEVE_PLUGIN_DATA",
    "PENSIEVE_PARALLEL_MODE",
    "PENSIEVE_PARALLEL_BOARD",
    "PENSIEVE_PARALLEL_API_URL",
    "PENSIEVE_PARALLEL_MODEL",
    "PENSIEVE_PARALLEL_API_KEY",
];

pub fn expand_tilde(path: &Path) -> PathBuf {
    let raw = path.to_string_lossy();
    if raw == "~" {
        if let Some(home) = home_dir() {
            return home;
        }
    } else if let Some(rest) = raw.strip_prefix("~/").or_else(|| raw.strip_prefix("~\\")) {
        if let Some(home) = home_dir() {
            return home.join(rest);
        }
    }
    path.to_path_buf()
}

fn env_or_hydrated(key: &str, hydrated: &HashMap<String, String>) -> Option<String> {
    if let Ok(val) = env::var(key) {
        let trimmed = val.trim();
        if !trimmed.is_empty() {
            return Some(trimmed.to_string());
        }
    }
    hydrated
        .get(key)
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
}

pub fn hydrate_plugin_mcp_env(explicit_cfg: Option<&Path>) -> HashMap<String, String> {
    let mut candidates = Vec::new();
    if let Some(p) = explicit_cfg {
        candidates.push(p.to_path_buf());
    } else {
        if let Ok(plugin_root) = env::var("PLUGIN_ROOT") {
            let trimmed = plugin_root.trim();
            if !trimmed.is_empty() {
                candidates.push(expand_tilde(Path::new(trimmed)).join("mcp_config.json"));
            }
        }
        if let Ok(exe) = env::current_exe() {
            if let Some(bin_dir) = exe.parent() {
                if let Some(parent) = bin_dir.parent() {
                    candidates.push(parent.join("mcp_config.json"));
                }
            }
        }
    }

    let mut loaded = HashMap::new();
    for cfg in candidates {
        if !cfg.is_file() {
            continue;
        }
        let Ok(raw) = fs::read_to_string(&cfg) else {
            continue;
        };
        let Ok(parsed) = serde_json::from_str::<Value>(&raw) else {
            continue;
        };
        let Some(raw_env) = parsed
            .get("mcpServers")
            .and_then(|m| m.get("pensieve"))
            .and_then(|p| p.get("env"))
            .and_then(Value::as_object)
        else {
            continue;
        };
        for (k, v) in raw_env {
            let Some(val_str) = v.as_str() else {
                continue;
            };
            let key = k.trim();
            let val = val_str.trim();
            if val.is_empty() || !HYDRATED_MCP_ENV_KEYS.contains(&key) {
                continue;
            }
            let already_set = env::var(key).ok().is_some_and(|cur| !cur.trim().is_empty());
            if !already_set {
                loaded.insert(key.to_string(), val.to_string());
            }
        }
        break;
    }
    loaded
}

pub fn resolve_plugin_data_dir(
    explicit: Option<&Path>,
    hydrated: &HashMap<String, String>,
) -> PathBuf {
    if let Some(exp) = explicit {
        let trimmed = exp.to_string_lossy();
        if !trimmed.trim().is_empty() {
            return expand_tilde(Path::new(trimmed.trim()));
        }
    }
    if let Some(pd) = env_or_hydrated("PLUGIN_DATA", hydrated) {
        return expand_tilde(Path::new(&pd));
    }
    if let Some(ppd) = env_or_hydrated("PENSIEVE_PLUGIN_DATA", hydrated) {
        return expand_tilde(Path::new(&ppd));
    }
    home_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join(".pensieve")
}

fn normalize_parallel_mode(raw: &str) -> Option<&'static str> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "off" => Some("off"),
        "always" => Some("always"),
        "smart" | "auto" => Some("smart"),
        _ => None,
    }
}

pub fn resolve_parallel_mode(data_dir: &Path, hydrated: &HashMap<String, String>) -> &'static str {
    for env_key in ["PENSIEVE_PARALLEL_MODE", "PENSIEVE_PARALLEL_BOARD"] {
        if let Some(raw) = env_or_hydrated(env_key, hydrated) {
            if let Some(mode) = normalize_parallel_mode(&raw) {
                return mode;
            }
        }
    }
    let cfg_path = data_dir.join(CONFIG_FILE_NAME);
    if cfg_path.is_file() {
        if let Ok(raw) = fs::read_to_string(&cfg_path) {
            if let Ok(parsed) = serde_json::from_str::<Value>(&raw) {
                if let Some(cfg_mode) = parsed.get("mode").and_then(Value::as_str) {
                    if let Some(mode) = normalize_parallel_mode(cfg_mode) {
                        return mode;
                    }
                }
            }
        }
    }
    "smart"
}

pub fn deterministic_session_board_id(conversation_id: &str) -> String {
    let digest = hex::encode(Sha256::digest(conversation_id.as_bytes()));
    format!("board-ag-{}", &digest[..12])
}

pub fn session_hash(conversation_id: &str) -> String {
    let digest = hex::encode(Sha256::digest(conversation_id.as_bytes()));
    digest[..24].to_string()
}

pub fn session_state_path(data_dir: &Path, conversation_id: &str) -> PathBuf {
    data_dir
        .join(SESSION_DIR_NAME)
        .join(format!("{}.json", session_hash(conversation_id)))
}

fn user_request_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?s)<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>").expect("valid regex")
    })
}

fn meta_block_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?s)<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>|<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>|<SYSTEM_INSTRUCTIONS>.*?</SYSTEM_INSTRUCTIONS>",
        )
        .expect("valid regex")
    })
}

fn trivial_input_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)^(?:你好|您好|hi|hello|hey|ok|okay|好的|好|行|嗯|收到|明白|了解|谢谢|多谢|感谢|继续|开始|好的继续|没问题|可以|同意|批准|proceed|continue|yes|no|y|n|/\w[\w-]*)[!！。.,，~～\s]*$",
        )
        .expect("valid regex")
    })
}

fn tech_signal_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)(?:[?？]|报错|错误|异常|失败|崩溃|排查|调试|卡顿|阻塞|方案|对比|权衡|架构|设计|重构|优化|计划|分析|修复|实现|为什么|怎么|如何|区别|并发|竞态|锁|迁移|测试|性能|缓存|模型|插件|上下文|traceback|error|exception|bug|fix|diff|pytest|vitest|sqlite|api|sql|http|git|\b[\w.-]+\.(?:py|tsx?|jsx?|go|rs|java|kt|swift|cpp|c|h|sql|json|yaml|yml|md)\b)",
        )
        .expect("valid regex")
    })
}

pub fn extract_clean_user_request(raw_text: &str) -> String {
    if let Some(caps) = user_request_re().captures(raw_text) {
        if let Some(m) = caps.get(1) {
            return m.as_str().trim().to_string();
        }
    }
    meta_block_re().replace_all(raw_text, "").trim().to_string()
}

pub fn is_trivial_user_input(raw_text: &str) -> bool {
    let clean = extract_clean_user_request(raw_text);
    if clean.is_empty() {
        return true;
    }
    if trivial_input_re().is_match(&clean) {
        return true;
    }
    let compact_chars = clean.chars().filter(|c| !c.is_whitespace()).count();
    if compact_chars < 12 && !tech_signal_re().is_match(&clean) {
        return true;
    }
    false
}

pub fn is_subagent_conversation(transcript_path: Option<&str>, last_user_input: &str) -> bool {
    if let Ok(flag) = env::var("ANTIGRAVITY_IS_SUBAGENT") {
        if matches!(
            flag.trim().to_ascii_lowercase().as_str(),
            "1" | "true" | "yes"
        ) {
            return true;
        }
    }
    let trimmed = last_user_input.trim_start();
    if trimmed.starts_with("<SUBAGENT_TASK>")
        || trimmed.starts_with("[Subagent]")
        || trimmed.starts_with("Subagent role:")
    {
        return true;
    }
    if let Some(tp) = transcript_path.filter(|s| !s.is_empty()) {
        let p = Path::new(tp);
        if p.is_file() {
            if let Ok(file) = fs::File::open(p) {
                let mut reader = BufReader::new(file.take(8192));
                let mut first_line = String::new();
                if reader.read_line(&mut first_line).is_ok() && !first_line.trim().is_empty() {
                    if let Ok(Value::Object(first)) = serde_json::from_str::<Value>(&first_line) {
                        let source = first
                            .get("source")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .trim()
                            .to_ascii_uppercase();
                        let step_type = first
                            .get("type")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .trim()
                            .to_ascii_uppercase();
                        if step_type == "USER_INPUT"
                            && !source.is_empty()
                            && source != "USER_EXPLICIT"
                        {
                            return true;
                        }
                    }
                }
            }
        }
    }
    false
}

pub fn should_start_parallel_board(
    mode: &str,
    last_user_input: &str,
    transcript_path: Option<&str>,
    has_existing_board: bool,
) -> bool {
    if mode == "off" {
        return false;
    }
    if is_subagent_conversation(transcript_path, last_user_input) {
        return false;
    }
    if has_existing_board {
        return true;
    }
    if mode == "always" {
        return !extract_clean_user_request(last_user_input).is_empty();
    }
    !is_trivial_user_input(last_user_input)
}

fn strip_emoji(text: &str) -> String {
    let filtered: String = text
        .chars()
        .filter(|&c| {
            let cp = c as u32;
            !((0x1F300..=0x1FAFF).contains(&cp)
                || (0x2600..=0x27BF).contains(&cp)
                || matches!(cp, 0xFE0E | 0xFE0F | 0x200D))
        })
        .collect();
    filtered.split_whitespace().collect::<Vec<_>>().join(" ")
}

fn strip_markdown_links_and_formatting(raw: &str) -> String {
    static IMG_RE: OnceLock<Regex> = OnceLock::new();
    static LINK_RE: OnceLock<Regex> = OnceLock::new();
    let img_re = IMG_RE.get_or_init(|| {
        Regex::new(r"!\[([^\]]*)\]\([^()\s]*(?:\([^()\s]*\)[^()\s]*)*\)").expect("valid regex")
    });
    let link_re = LINK_RE.get_or_init(|| {
        Regex::new(r"\[([^\]]+)\]\([^()\s]*(?:\([^()\s]*\)[^()\s]*)*\)").expect("valid regex")
    });
    let s1 = img_re.replace_all(raw, "$1");
    let s2 = link_re.replace_all(&s1, "$1");
    let cleaned = s2.replace(['`', '*'], "");
    strip_emoji(&cleaned)
}

pub fn summarize_title(text: &str) -> String {
    let first_line = text
        .lines()
        .map(str::trim)
        .find(|ln| !ln.is_empty())
        .unwrap_or("");
    let stripped = first_line.trim_start_matches(|c: char| {
        matches!(c, '#' | '>' | '*' | '-' | '.') || c.is_ascii_digit() || c.is_whitespace()
    });
    let clean = strip_markdown_links_and_formatting(stripped);
    if clean.is_empty() {
        return "思考画板".to_string();
    }
    let chars: Vec<char> = clean.chars().collect();
    if chars.len() <= 48 {
        return clean;
    }
    let prefix: String = chars[..47].iter().collect();
    format!(
        "{}…",
        prefix.trim_end_matches(['，', '、', ',', ':', '：', ';', '；', '-', '—', ' '])
    )
}

fn open_exclusive_0600(path: &Path) -> io::Result<fs::File> {
    let mut opts = OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600);
    }
    opts.open(path)
}

pub fn atomic_write_json_0600(path: &Path, payload: &Value) -> io::Result<()> {
    if let Some(parent) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
        fs::create_dir_all(parent)?;
    }
    let mut encoded = serde_json::to_vec_pretty(payload)
        .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
    encoded.push(b'\n');

    let fname = path
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("state.json");
    let rand_hex = &Uuid::new_v4().simple().to_string()[..8];
    let tmp = path.with_file_name(format!(".{fname}.{}.{rand_hex}.tmp", std::process::id()));
    let mut file = open_exclusive_0600(&tmp)?;
    if let Err(err) = file.write_all(&encoded).and_then(|()| file.flush()) {
        let _ = fs::remove_file(&tmp);
        return Err(err);
    }
    drop(file);
    if let Err(err) = fs::rename(&tmp, path) {
        let _ = fs::remove_file(&tmp);
        return Err(err);
    }
    Ok(())
}

fn prune_stale_sessions(sessions_dir: &Path) {
    let Ok(rd) = fs::read_dir(sessions_dir) else {
        return;
    };
    let now = SystemTime::now();
    let mut json_files = Vec::new();
    for entry in rd.flatten() {
        let p = entry.path();
        let Some(name) = p.file_name().and_then(|s| s.to_str()) else {
            continue;
        };
        if name.starts_with(".input-") {
            if let Ok(meta) = entry.metadata() {
                if let Ok(mtime) = meta.modified() {
                    if now.duration_since(mtime).unwrap_or_default() > Duration::from_secs(3600) {
                        let _ = fs::remove_file(&p);
                    }
                }
            }
        } else if Path::new(name)
            .extension()
            .is_some_and(|ext| ext.eq_ignore_ascii_case("json"))
        {
            json_files.push(p);
        }
    }
    if json_files.len() <= 64 {
        return;
    }
    let max_age = Duration::from_secs(MAX_SESSION_AGE_SECS);
    for jp in json_files {
        let is_old = jp
            .metadata()
            .and_then(|m| m.modified())
            .ok()
            .and_then(|mt| now.duration_since(mt).ok())
            .is_some_and(|age| age > max_age);
        if is_old {
            let _ = fs::remove_file(&jp);
            let _ = fs::remove_file(jp.with_extension("lock"));
            let _ = fs::remove_file(jp.with_extension("state.lock"));
            let _ = fs::remove_file(jp.with_extension("pending"));
        }
    }
}

pub fn load_session_state(data_dir: &Path, conversation_id: &str) -> Map<String, Value> {
    let path = session_state_path(data_dir, conversation_id);
    if !path.is_file() {
        return Map::new();
    }
    let Ok(raw) = fs::read_to_string(&path) else {
        return Map::new();
    };
    match serde_json::from_str::<Value>(&raw) {
        Ok(Value::Object(map)) => map,
        _ => Map::new(),
    }
}

pub fn update_session_state<F>(
    data_dir: &Path,
    conversation_id: &str,
    mutator: F,
) -> Map<String, Value>
where
    F: FnOnce(&mut Map<String, Value>),
{
    let path = session_state_path(data_dir, conversation_id);
    let sessions_dir = data_dir.join(SESSION_DIR_NAME);
    let _ = fs::create_dir_all(&sessions_dir);
    let guard_path = sessions_dir.join(format!("{}.rslock", session_hash(conversation_id)));

    let mut acquired = false;
    for _ in 0..20 {
        if open_exclusive_0600(&guard_path).is_ok() {
            acquired = true;
            break;
        }
        let stale = guard_path
            .metadata()
            .and_then(|m| m.modified())
            .ok()
            .and_then(|mt| SystemTime::now().duration_since(mt).ok())
            .is_some_and(|age| age > Duration::from_secs(5));
        if stale {
            let _ = fs::remove_file(&guard_path);
            continue;
        }
        std::thread::sleep(Duration::from_millis(2));
    }

    let mut cur = load_session_state(data_dir, conversation_id);
    mutator(&mut cur);
    cur.insert(
        "conversation_id".to_string(),
        Value::String(conversation_id.to_string()),
    );
    cur.insert("updated_at".to_string(), Value::String(now_iso()));
    if !acquired {
        return cur;
    }
    let _ = atomic_write_json_0600(&path, &Value::Object(cur.clone()));
    prune_stale_sessions(&sessions_dir);
    let _ = fs::remove_file(&guard_path);
    cur
}

fn discover_hook_desktop_url(
    data_dir: &Path,
    hydrated: &HashMap<String, String>,
) -> Option<(String, String)> {
    let token = env_or_hydrated("PENSIEVE_AGENT_TOKEN", hydrated)?;
    if let Some(raw_url) = env_or_hydrated("PENSIEVE_API_URL", hydrated) {
        let validated = validate_loopback_base_url(&raw_url).ok()?;
        return Some((validated, token));
    }
    let mut ep_files = Vec::new();
    if let Some(exp_ep) = env_or_hydrated("PENSIEVE_ENDPOINT_FILE", hydrated) {
        ep_files.push(PathBuf::from(exp_ep));
    }
    for p in candidate_endpoint_files(Some(data_dir)) {
        if !ep_files.contains(&p) {
            ep_files.push(p);
        }
    }
    for path in ep_files {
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
        let url = format!("http://{formatted_host}:{port}");
        if let Ok(validated) = validate_loopback_base_url(&url) {
            return Some((validated, token));
        }
    }
    None
}

fn call_desktop_fast(
    method: &str,
    path: &str,
    payload: Option<&Value>,
    data_dir: &Path,
    hydrated: &HashMap<String, String>,
) -> Option<Value> {
    let (base_url, token) = discover_hook_desktop_url(data_dir, hydrated)?;
    let verified_base = validate_loopback_base_url(&base_url).ok()?;
    let full_url = if path.starts_with('/') {
        format!("{verified_base}{path}")
    } else {
        format!("{verified_base}/{path}")
    };

    let timeout = Duration::from_millis(DESKTOP_FAST_TIMEOUT_MS);
    let agent = ureq::AgentBuilder::new()
        .redirects(0)
        .timeout_connect(timeout)
        .timeout(timeout)
        .build();

    let req = agent
        .request(method, &full_url)
        .set("Authorization", &format!("Bearer {token}"))
        .set("Accept", "application/json");

    let resp = if let Some(body) = payload {
        let encoded = serde_json::to_string(body).ok()?;
        req.set("Content-Type", "application/json")
            .send_string(&encoded)
            .ok()?
    } else {
        req.call().ok()?
    };

    let mut raw_bytes = Vec::new();
    resp.into_reader()
        .take((MAX_DESKTOP_FAST_RESPONSE_BYTES as u64).saturating_add(1))
        .read_to_end(&mut raw_bytes)
        .ok()?;
    if raw_bytes.len() > MAX_DESKTOP_FAST_RESPONSE_BYTES {
        return None;
    }
    serde_json::from_slice::<Value>(&raw_bytes).ok()
}

fn allocate_initial_board(
    data_dir: &Path,
    conversation_id: &str,
    user_input: &str,
    hydrated: &HashMap<String, String>,
) -> (String, bool) {
    let clean_req = extract_clean_user_request(user_input);
    let title = summarize_title(&clean_req);
    if let Some(created) = call_desktop_fast(
        "POST",
        "/api/agent/v1/boards/upsert",
        Some(&json!({ "title": title, "body": "" })),
        data_dir,
        hydrated,
    ) {
        if let Some(bid) = created
            .get("board")
            .and_then(|b| b.get("board_id"))
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            return (bid.to_string(), true);
        }
    }
    (deterministic_session_board_id(conversation_id), false)
}

fn read_board_revision_and_outline(
    data_dir: &Path,
    board_id: &str,
    use_desktop: bool,
    hydrated: &HashMap<String, String>,
) -> (String, String) {
    if use_desktop {
        let path = format!(
            "/api/agent/v1/boards/{}?view=outline",
            percent_encode_segment(board_id)
        );
        let Some(detail) = call_desktop_fast("GET", &path, None, data_dir, hydrated) else {
            return (String::new(), String::new());
        };
        let board_obj = detail.get("board").and_then(Value::as_object);
        let rev = board_obj
            .and_then(|b| b.get("revision_token"))
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .unwrap_or_else(|| {
                let upd = board_obj
                    .and_then(|b| b.get("updated_at"))
                    .and_then(Value::as_str)
                    .unwrap_or("");
                let ckpt = detail
                    .get("active_ckpt_id")
                    .and_then(Value::as_str)
                    .unwrap_or("");
                let fallback = format!("{upd}:{ckpt}");
                if fallback == ":" {
                    String::new()
                } else {
                    fallback
                }
            });
        let mut outline = detail
            .get("outline_markdown")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        if outline.is_empty() {
            if let Some(graph) = detail.get("graph").filter(|g| g.is_object()) {
                if let Ok((_, Some(proj), _)) = project_board_view(graph, "outline") {
                    outline = proj.trim().to_string();
                }
            }
        }
        return (rev, outline);
    }

    let db_path = default_lite_db_path(Some(data_dir));
    if !db_path.is_file() {
        return (String::new(), String::new());
    }
    let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let Ok(conn) = Connection::open_with_flags(&db_path, flags) else {
        return (String::new(), String::new());
    };
    let _ = conn.busy_timeout(Duration::from_millis(LITE_RO_TIMEOUT_MS));

    struct LiteBoardRow {
        raw_graph: Option<String>,
        content_ver: Option<i64>,
        node_count: Option<i64>,
        updated_at: Option<String>,
    }

    let Ok(row) = conn.query_row(
        "SELECT graph_json, content_version, node_count, updated_at FROM boards WHERE board_id = ?1 LIMIT 1",
        [board_id],
        |r| {
            Ok(LiteBoardRow {
                raw_graph: r.get(0)?,
                content_ver: r.get(1)?,
                node_count: r.get(2)?,
                updated_at: r.get(3)?,
            })
        },
    ) else {
        return (String::new(), String::new());
    };
    let Ok(graph) = serde_json::from_str::<Value>(row.raw_graph.as_deref().unwrap_or("{}")) else {
        return (String::new(), String::new());
    };
    if !graph.is_object() {
        return (String::new(), String::new());
    }
    let node_cnt = row.node_count.unwrap_or_else(|| {
        graph
            .get("nodes")
            .and_then(Value::as_array)
            .map_or(0, |a| a.len() as i64)
    });
    let ver = row.content_ver.filter(|&v| v > 0).unwrap_or(1);
    let updated_at = row.updated_at.unwrap_or_default();
    let rev = format!("{updated_at}:v{ver}:{node_cnt}");
    let outline = match project_board_view(&graph, "outline") {
        Ok((_, Some(md), _)) => md.trim().to_string(),
        _ => String::new(),
    };
    (rev, outline)
}

fn locate_worker_script() -> Option<PathBuf> {
    let mut candidates = Vec::new();
    if let Ok(exe) = env::current_exe() {
        if let Some(exe_dir) = exe.parent() {
            candidates.push(exe_dir.join("pensieve_parallel_worker.py"));
            for anc in exe_dir.ancestors().skip(1).take(6) {
                candidates.push(anc.join("tools").join("pensieve_parallel_worker.py"));
            }
        }
    }
    if let Ok(plugin_root) = env::var("PLUGIN_ROOT") {
        let trimmed = plugin_root.trim();
        if !trimmed.is_empty() {
            let root = expand_tilde(Path::new(trimmed));
            candidates.push(root.join("bin").join("pensieve_parallel_worker.py"));
            candidates.push(root.join("tools").join("pensieve_parallel_worker.py"));
        }
    }
    if let Ok(cwd) = env::current_dir() {
        for anc in cwd.ancestors().take(4) {
            candidates.push(anc.join("tools").join("pensieve_parallel_worker.py"));
        }
    }

    candidates.into_iter().find(|p| p.is_file())
}

#[allow(clippy::too_many_arguments)]
fn spawn_detached_worker(
    data_dir: &Path,
    conversation_id: &str,
    board_id: &str,
    stage: &str,
    event_name: &str,
    transcript_path: Option<&str>,
    workspace_root: Option<&str>,
    user_input: &str,
    use_desktop: bool,
    hydrated: &HashMap<String, String>,
) {
    if let Ok(flag) = env::var("PENSIEVE_HOOK_DISABLE_SPAWN") {
        if matches!(flag.trim().to_ascii_lowercase().as_str(), "1" | "true") {
            return;
        }
    }
    let Some(worker_script) = locate_worker_script() else {
        return;
    };

    let mut input_file_path: Option<PathBuf> = None;
    if !user_input.is_empty() {
        let sessions_dir = data_dir.join(SESSION_DIR_NAME);
        if fs::create_dir_all(&sessions_dir).is_ok() {
            let rand_hex = &Uuid::new_v4().simple().to_string()[..12];
            let tmp_in = sessions_dir.join(format!(".input-{}-{rand_hex}.txt", std::process::id()));
            if let Ok(mut fh) = open_exclusive_0600(&tmp_in) {
                if fh.write_all(user_input.as_bytes()).is_ok() && fh.flush().is_ok() {
                    input_file_path = Some(tmp_in);
                } else {
                    let _ = fs::remove_file(&tmp_in);
                }
            }
        }
    }

    let py_bin = env::var("PENSIEVE_PYTHON")
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| {
            if cfg!(windows) {
                "python".to_string()
            } else {
                "python3".to_string()
            }
        });

    let mut cmd = Command::new(py_bin);
    cmd.arg(&worker_script)
        .arg("--data-dir")
        .arg(data_dir)
        .arg("--conversation-id")
        .arg(conversation_id)
        .arg("--board-id")
        .arg(board_id)
        .arg("--stage")
        .arg(stage)
        .arg("--event")
        .arg(event_name)
        .arg("--use-desktop")
        .arg(if use_desktop { "yes" } else { "no" })
        .envs(hydrated)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());

    if let Some(tp) = transcript_path.filter(|s| !s.is_empty()) {
        cmd.arg("--transcript-path").arg(tp);
    }
    if let Some(ws) = workspace_root.filter(|s| !s.is_empty()) {
        cmd.arg("--workspace-root").arg(ws);
    }
    if let Some(ref in_path) = input_file_path {
        cmd.arg("--user-input-file").arg(in_path);
    }

    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        cmd.process_group(0);
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NEW_PROCESS_GROUP: u32 = 0x0000_0200;
        const DETACHED_PROCESS: u32 = 0x0000_0008;
        cmd.creation_flags(CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS);
    }

    if cmd.spawn().is_err() {
        if let Some(in_path) = input_file_path {
            let _ = fs::remove_file(in_path);
        }
    }
}

fn resolve_workspace_root(payload: &Map<String, Value>) -> Option<String> {
    if let Some(arr) = payload.get("workspacePaths").and_then(Value::as_array) {
        for item in arr {
            if let Some(s) = item.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                return Some(s.to_string());
            }
        }
    }
    payload
        .get("cwd")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string)
}

fn is_truthy_json(val: Option<&Value>) -> bool {
    match val {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().is_some_and(|v| v != 0.0),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

fn has_non_empty_error(val: Option<&Value>) -> bool {
    match val {
        None | Some(Value::Null) | Some(Value::Bool(false)) => false,
        Some(Value::Bool(true)) => true,
        Some(Value::String(s)) => !s.trim().is_empty(),
        Some(Value::Number(_)) => true,
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

fn now_epoch_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0.0, |d| d.as_secs_f64())
}

pub fn handle_hook_event(payload: &Map<String, Value>, explicit_data_dir: Option<&Path>) -> Value {
    let event_name = payload
        .get("hookEventName")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if event_name.is_empty() {
        return json!({});
    }

    // Ultra-fast (<5ms) early skips before touching disk or SQLite
    if event_name == "PreInvocation" {
        let inv_gt_zero = payload.get("invocationNum").is_some_and(|v| {
            v.as_i64().is_some_and(|n| n > 0) || v.as_u64().is_some_and(|n| n > 0)
        });
        if inv_gt_zero {
            return json!({ "injectSteps": [], "terminationBehavior": "" });
        }
    } else if event_name == "PostToolUse" {
        let tool_name = payload
            .get("toolCall")
            .and_then(Value::as_object)
            .and_then(|tc| tc.get("name"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if tool_name.starts_with("pensieve_") {
            return json!({});
        }
    } else if event_name == "Stop" {
        let reason = payload
            .get("terminationReason")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let cont = is_truthy_json(payload.get("continuationActive"));
        if cont || !matches!(reason, "" | "NO_TOOL_CALL") {
            return json!({ "decision": "stop" });
        }
    } else {
        return json!({});
    }

    let hydrated = hydrate_plugin_mcp_env(None);
    let resolved_dir = resolve_plugin_data_dir(explicit_data_dir, &hydrated);
    let mode = resolve_parallel_mode(&resolved_dir, &hydrated);
    if mode == "off" {
        return if event_name == "Stop" {
            json!({ "decision": "stop" })
        } else {
            json!({})
        };
    }

    let conv_id = payload
        .get("conversationId")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if conv_id.is_empty() {
        return if event_name == "Stop" {
            json!({ "decision": "stop" })
        } else {
            json!({})
        };
    }

    let transcript_path = payload
        .get("transcriptPath")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string);
    let workspace_root = resolve_workspace_root(payload);
    let last_user_input = payload
        .get("lastUserInput")
        .and_then(Value::as_str)
        .unwrap_or("");
    let state = load_session_state(&resolved_dir, conv_id);

    if event_name == "PreInvocation" {
        let existing_bid = state
            .get("board_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        if !should_start_parallel_board(
            mode,
            last_user_input,
            transcript_path.as_deref(),
            !existing_bid.is_empty(),
        ) {
            return json!({ "injectSteps": [], "terminationBehavior": "" });
        }

        let is_first_init = existing_bid.is_empty();
        let (board_id, use_desktop) = if is_first_init {
            allocate_initial_board(&resolved_dir, conv_id, last_user_input, &hydrated)
        } else {
            let ud = state
                .get("use_desktop")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            (existing_bid, ud)
        };

        let mut inject_steps: Vec<Value> = Vec::new();
        let mut next_pane_opened = state
            .get("pane_opened")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let mut next_injected_rev = state
            .get("last_injected_revision")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let now_ts = now_epoch_secs();

        if !next_pane_opened {
            next_pane_opened = true;
            let ws_hint = match workspace_root.as_deref() {
                Some(ws) => {
                    let encoded_ws =
                        serde_json::to_string(ws).unwrap_or_else(|_| "\"\"".to_string());
                    format!(", \"workspace_root\": {encoded_ws}")
                }
                None => String::new(),
            };
            let msg = format!(
                "[Pensieve 伴随画板已就绪] board_id={board_id}（已在后台并行长卡）。本轮请顺手并排调用一次 pensieve_open_board({{\"board_id\": \"{board_id}\"{ws_hint}}}) 唤起右侧副栏，无需手写大段初始 ops；若后续需要精细改图或挂载文献，直接对该 board_id 增量操作即可。"
            );
            inject_steps.push(json!({ "systemMessage": { "systemMessage": msg } }));
        } else {
            let (rev, outline) =
                read_board_revision_and_outline(&resolved_dir, &board_id, use_desktop, &hydrated);
            if !rev.is_empty() && !outline.is_empty() && rev != next_injected_rev {
                next_injected_rev = rev;
                let total_chars = outline.chars().count();
                let mut compact_outline: String =
                    outline.chars().take(MAX_INJECT_OUTLINE_CHARS).collect();
                if total_chars > MAX_INJECT_OUTLINE_CHARS {
                    compact_outline.push_str("\n...(已截断，完整图谱可调 pensieve_read_board)");
                }
                let msg = format!(
                    "[Pensieve 画板同步更新] board_id={board_id}（供隐式引用参考，无需回复本提示）：\n{compact_outline}"
                );
                inject_steps.push(json!({ "systemMessage": { "systemMessage": msg } }));
            }
        }

        let bid_for_state = board_id.clone();
        let ws_for_state = workspace_root.clone();
        let tp_for_state = transcript_path.clone();
        let rev_for_state = next_injected_rev.clone();
        update_session_state(&resolved_dir, conv_id, move |cur| {
            cur.entry("transcript_byte_offset".to_string())
                .or_insert_with(|| json!(0));
            cur.entry("last_step_index".to_string())
                .or_insert_with(|| json!(-1));
            let cur_bid = cur
                .get("board_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_string();
            cur.insert(
                "board_id".to_string(),
                Value::String(if cur_bid.is_empty() {
                    bid_for_state
                } else {
                    cur_bid
                }),
            );
            let cur_ud = cur
                .get("use_desktop")
                .and_then(Value::as_bool)
                .unwrap_or(use_desktop);
            cur.insert("use_desktop".to_string(), Value::Bool(cur_ud));
            if let Some(ws) = ws_for_state {
                let has_ws = cur
                    .get("workspace_root")
                    .and_then(Value::as_str)
                    .is_some_and(|s| !s.is_empty());
                if !has_ws {
                    cur.insert("workspace_root".to_string(), Value::String(ws));
                }
            }
            if let Some(tp) = tp_for_state {
                cur.insert("transcript_path".to_string(), Value::String(tp));
            }
            let prev_opened = cur
                .get("pane_opened")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            cur.insert(
                "pane_opened".to_string(),
                Value::Bool(prev_opened || next_pane_opened),
            );
            if !rev_for_state.is_empty() {
                cur.insert(
                    "last_injected_revision".to_string(),
                    Value::String(rev_for_state),
                );
            }
            cur.insert("last_worker_trigger_epoch".to_string(), json!(now_ts));
        });

        spawn_detached_worker(
            &resolved_dir,
            conv_id,
            &board_id,
            if is_first_init { "stage1" } else { "stage2" },
            event_name,
            transcript_path.as_deref(),
            workspace_root.as_deref(),
            if is_first_init { last_user_input } else { "" },
            use_desktop,
            &hydrated,
        );
        return json!({
            "injectSteps": inject_steps,
            "terminationBehavior": "",
        });
    }

    if event_name == "PostToolUse" {
        let board_id = state
            .get("board_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        if board_id.is_empty() {
            return json!({});
        }
        let has_error = has_non_empty_error(payload.get("error"));
        let now_ts = now_epoch_secs();
        let last_ts = state
            .get("last_worker_trigger_epoch")
            .and_then(Value::as_f64)
            .unwrap_or(0.0);
        if !has_error && (now_ts - last_ts) < POST_TOOL_THROTTLE_SECONDS {
            return json!({});
        }

        let tp_for_state = transcript_path.clone();
        update_session_state(&resolved_dir, conv_id, move |cur| {
            cur.insert("last_worker_trigger_epoch".to_string(), json!(now_ts));
            if let Some(tp) = tp_for_state {
                cur.insert("transcript_path".to_string(), Value::String(tp));
            }
        });

        let effective_ws = workspace_root.or_else(|| {
            state
                .get("workspace_root")
                .and_then(Value::as_str)
                .map(str::to_string)
        });
        let use_desktop = state
            .get("use_desktop")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        spawn_detached_worker(
            &resolved_dir,
            conv_id,
            &board_id,
            "stage2",
            event_name,
            transcript_path.as_deref(),
            effective_ws.as_deref(),
            "",
            use_desktop,
            &hydrated,
        );
        return json!({});
    }

    if event_name == "Stop" {
        let board_id = state
            .get("board_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        if !board_id.is_empty() {
            let now_ts = now_epoch_secs();
            let tp_for_state = transcript_path.clone();
            update_session_state(&resolved_dir, conv_id, move |cur| {
                cur.insert("last_worker_trigger_epoch".to_string(), json!(now_ts));
                if let Some(tp) = tp_for_state {
                    cur.insert("transcript_path".to_string(), Value::String(tp));
                }
            });

            let effective_ws = workspace_root.or_else(|| {
                state
                    .get("workspace_root")
                    .and_then(Value::as_str)
                    .map(str::to_string)
            });
            let use_desktop = state
                .get("use_desktop")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            spawn_detached_worker(
                &resolved_dir,
                conv_id,
                &board_id,
                "stage2",
                event_name,
                transcript_path.as_deref(),
                effective_ws.as_deref(),
                "",
                use_desktop,
                &hydrated,
            );
        }
        return json!({ "decision": "stop" });
    }

    json!({})
}

fn sniff_is_stop_event(raw_bytes: &[u8]) -> bool {
    static STOP_RE: OnceLock<Regex> = OnceLock::new();
    let head = String::from_utf8_lossy(&raw_bytes[..raw_bytes.len().min(1024)]);
    let re =
        STOP_RE.get_or_init(|| Regex::new(r#""hookEventName"\s*:\s*"Stop""#).expect("valid regex"));
    re.is_match(&head)
}

pub fn write_hook_stdout_and_exit_zero(out: &Value) -> i32 {
    if let Ok(line) = serde_json::to_string(out) {
        let mut stdout = io::stdout().lock();
        let _ = writeln!(stdout, "{line}");
        let _ = stdout.flush();
    } else {
        let mut stdout = io::stdout().lock();
        let _ = writeln!(stdout, "{{}}");
        let _ = stdout.flush();
    }
    0
}

pub fn run_hook_stdio(explicit_data_dir: Option<&Path>) -> i32 {
    let mut raw_bytes = Vec::new();
    let read_ok = io::stdin()
        .lock()
        .take(MAX_HOOK_STDIN_BYTES as u64 + 1)
        .read_to_end(&mut raw_bytes)
        .is_ok();

    if !read_ok || raw_bytes.len() > MAX_HOOK_STDIN_BYTES {
        let fallback = if sniff_is_stop_event(&raw_bytes) {
            json!({ "decision": "stop" })
        } else {
            json!({})
        };
        return write_hook_stdout_and_exit_zero(&fallback);
    }

    let Ok(raw_text) = std::str::from_utf8(&raw_bytes) else {
        let fallback = if sniff_is_stop_event(&raw_bytes) {
            json!({ "decision": "stop" })
        } else {
            json!({})
        };
        return write_hook_stdout_and_exit_zero(&fallback);
    };

    let trimmed = raw_text.trim();
    if trimmed.is_empty() {
        return write_hook_stdout_and_exit_zero(&json!({}));
    }

    let parsed = match serde_json::from_str::<Value>(trimmed) {
        Ok(Value::Object(obj)) => obj,
        Ok(_) => return write_hook_stdout_and_exit_zero(&json!({})),
        Err(_) => {
            let fallback = if sniff_is_stop_event(&raw_bytes) {
                json!({ "decision": "stop" })
            } else {
                json!({})
            };
            return write_hook_stdout_and_exit_zero(&fallback);
        }
    };

    let out = handle_hook_event(&parsed, explicit_data_dir);
    write_hook_stdout_and_exit_zero(&out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::lite_store::LiteStore;
    use tempfile::tempdir;

    #[test]
    fn hook_heuristics_and_lifecycle_match_python_contract() {
        let _guard = crate::tests::ENV_LOCK.lock().expect("env lock");
        assert!(!should_start_parallel_board("smart", "好的", None, false));
        assert!(!should_start_parallel_board(
            "smart", "/compact", None, false
        ));
        assert!(!should_start_parallel_board(
            "off",
            "为什么 SQLite 并发写会报 locked？",
            None,
            false
        ));
        assert!(should_start_parallel_board(
            "smart",
            "为什么 SQLite 并发写会报 locked？",
            None,
            false
        ));
        assert!(should_start_parallel_board("always", "好的", None, false));

        let dir = tempdir().expect("tempdir");
        let conv_id = "conv-rust-hook-unit-01";
        let expected_bid = deterministic_session_board_id(conv_id);
        assert!(expected_bid.starts_with("board-ag-"));
        assert_eq!(expected_bid.len(), "board-ag-".len() + 12);

        // Fast skip on invocationNum > 0
        let skip_inv = handle_hook_event(
            json!({
                "hookEventName": "PreInvocation",
                "conversationId": conv_id,
                "invocationNum": 2,
                "lastUserInput": "排查 SQLite 并发锁竞争问题"
            })
            .as_object()
            .expect("obj"),
            Some(dir.path()),
        );
        assert_eq!(skip_inv["injectSteps"], json!([]));

        // Fast skip on PostToolUse for pensieve_* tools
        let skip_tool = handle_hook_event(
            json!({
                "hookEventName": "PostToolUse",
                "conversationId": conv_id,
                "toolCall": { "name": "pensieve_open_board" }
            })
            .as_object()
            .expect("obj"),
            Some(dir.path()),
        );
        assert_eq!(skip_tool, json!({}));

        // Seed board in LiteStore and verify read_board_revision_and_outline
        let mut store = LiteStore::open(Some(dir.path())).expect("open lite");
        store
            .push_cards(
                Some(expected_bid.as_str()),
                Some("测试画板"),
                None,
                None,
                &[json!({
                    "op": "upsert_node",
                    "id": "p_root",
                    "kind": "issue",
                    "tag": "核心议题",
                    "label": "分析 SQLite 并发锁根因",
                    "parent_id": null
                })],
                false,
            )
            .expect("push_cards");
        drop(store);

        let (rev, outline) =
            read_board_revision_and_outline(dir.path(), &expected_bid, false, &HashMap::new());
        assert!(!rev.is_empty());
        assert!(outline.contains("分析 SQLite 并发锁根因"));

        // Contended `.rslock` must skip overwriting session state instead of writing unlocked
        let lock_conv = "conv-rust-lock-contention";
        update_session_state(dir.path(), lock_conv, |cur| {
            cur.insert(
                "board_id".to_string(),
                Value::String("board-initial-safe".to_string()),
            );
        });
        let sessions_dir = dir.path().join(SESSION_DIR_NAME);
        let guard_path = sessions_dir.join(format!("{}.rslock", session_hash(lock_conv)));
        fs::write(&guard_path, b"held").expect("create active lock");
        update_session_state(dir.path(), lock_conv, |cur| {
            cur.insert(
                "board_id".to_string(),
                Value::String("board-clobbered-unlocked".to_string()),
            );
        });
        let disk_state = load_session_state(dir.path(), lock_conv);
        assert_eq!(
            disk_state.get("board_id").and_then(Value::as_str),
            Some("board-initial-safe"),
            "contended .rslock must never overwrite state file unlocked"
        );
        let _ = fs::remove_file(&guard_path);

        // Oversized HTTP response from desktop fast-probe is bounded via Read::take
        let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let port = listener.local_addr().expect("local addr").port();
        let srv = std::thread::spawn(move || {
            if let Ok((mut sock, _)) = listener.accept() {
                let mut req_buf = [0u8; 1024];
                let _ = sock.read(&mut req_buf);
                let huge_len = MAX_DESKTOP_FAST_RESPONSE_BYTES + 4096;
                let hdr = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {huge_len}\r\nConnection: close\r\n\r\n"
                );
                let _ = sock.write_all(hdr.as_bytes());
                let _ = sock.write_all(&vec![b' '; huge_len]);
                let _ = sock.flush();
            }
        });
        let mut hydrated = HashMap::new();
        hydrated.insert(
            "PENSIEVE_AGENT_TOKEN".to_string(),
            "psv_test_tok".to_string(),
        );
        hydrated.insert(
            "PENSIEVE_API_URL".to_string(),
            format!("http://127.0.0.1:{port}"),
        );
        assert!(
            call_desktop_fast("GET", "/api/agent/v1/context", None, dir.path(), &hydrated)
                .is_none()
        );
        let _ = srv.join();
    }
}
