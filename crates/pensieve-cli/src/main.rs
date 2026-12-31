//! Standalone zero-Python-dependency MCP stdio server, CLI bridge, and offline Lite Store for Pensieve.

#![forbid(unsafe_code)]

mod client;
mod dispatch;
mod hook;
mod install_mcp;
mod lite_store;
mod mcp;

use base64::engine::general_purpose::STANDARD as BASE64_STD;
use base64::Engine;
use clap::{Parser, Subcommand};
use dispatch::AppRuntime;
use pensieve_io::{ExportFormat, MermaidDirection, MAX_ARCHIVE_BYTES};
use serde_json::{json, Map, Value};
use std::fs;
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::str::FromStr;

#[derive(Debug, Parser)]
#[command(
    name = "pensieve-cli",
    version,
    about = "Pensieve zero-dependency native MCP stdio server, CLI bridge, and offline Lite Store"
)]
struct Cli {
    /// Offline SQLite plugin data directory (defaults to PENSIEVE_PLUGIN_DATA or ~/.pensieve)
    #[arg(long = "data-dir", global = true)]
    data_dir: Option<PathBuf>,

    #[command(subcommand)]
    command: Commands,
}

#[derive(Debug, Subcommand)]
enum Commands {
    /// Start line-delimited JSON-RPC 2.0 MCP server over stdin/stdout
    Mcp,
    /// Fetch current Pensieve runtime context, recent boards, and recent inbox documents
    Context,
    /// Read a thinking board by ID (supports full, outline, or open_blockers view)
    ReadBoard {
        /// Positional board ID
        board_id: Option<String>,
        /// Optional named --board-id flag
        #[arg(long = "board-id")]
        board_id_flag: Option<String>,
        /// View projection: full, outline, or open_blockers
        #[arg(long, default_value = "full")]
        view: String,
    },
    /// Create a new thinking board or append/replace body text on an existing board
    UpsertBoard {
        #[arg(long = "board-id")]
        board_id: Option<String>,
        #[arg(long)]
        title: Option<String>,
        /// Body text; pass `-` to read from stdin
        #[arg(long)]
        body: Option<String>,
        #[arg(long, default_value = "append")]
        mode: String,
        #[arg(long)]
        mood: Option<String>,
        #[arg(long)]
        energy: Option<String>,
    },
    /// Open or incrementally update a thinking board with IBIS card ops
    OpenBoard {
        #[arg(long = "board-id")]
        board_id: Option<String>,
        #[arg(long)]
        title: Option<String>,
        #[arg(long)]
        body: Option<String>,
        #[arg(long = "workspace-root")]
        workspace_root: Option<String>,
        #[arg(long = "replace-graph")]
        replace_graph: bool,
        /// Inline JSON array of graph ops (`[{"op":"upsert_node",...}]`); pass `-` for stdin
        #[arg(long = "ops")]
        ops: Option<String>,
        /// Path to a JSON file containing an array of graph ops
        #[arg(long = "ops-file")]
        ops_file: Option<PathBuf>,
    },
    /// Add a reference or document to the Pensieve inbox (deduplicated by content hash)
    AddInbox {
        #[arg(long)]
        title: String,
        /// Document content; pass `-` to read from stdin
        #[arg(long)]
        content: String,
        #[arg(long = "kb-mode", default_value = "sidecar")]
        kb_mode: String,
        #[arg(long = "source-path")]
        source_path: Option<String>,
    },
    /// Search semantic cards, thinking boards, and inbox documents by keyword
    SearchKnowledge {
        /// Positional search query
        query: Option<String>,
        /// Optional named --query flag
        #[arg(long = "query")]
        query_flag: Option<String>,
        #[arg(long, default_value = "all")]
        scope: String,
        #[arg(long, default_value_t = 20)]
        limit: usize,
    },
    /// Export a thinking board to json, md, dossier, xmind, canvas, opml, mermaid, or svg
    ExportBoard {
        /// Positional board ID
        board_id: Option<String>,
        /// Optional named --board-id flag
        #[arg(long = "board-id")]
        board_id_flag: Option<String>,
        /// Export format: json, md, dossier, xmind, canvas, opml, mermaid, svg
        #[arg(long, short = 'f', default_value = "md")]
        format: String,
        /// Include candidate and ghost_question cards
        #[arg(long = "include-candidates")]
        include_candidates: bool,
        /// Mermaid / SVG layout direction: TD or LR
        #[arg(long, default_value = "TD")]
        direction: String,
        /// SVG theme mode: adaptive, light, or dark
        #[arg(long = "svg-theme", default_value = "adaptive")]
        svg_theme: String,
        /// Optional output file path to write raw exported bytes directly
        #[arg(long, short = 'o')]
        out: Option<PathBuf>,
    },
    /// Import a thinking board from json, md, xmind, canvas, or opml
    ImportBoard {
        /// Positional input file path
        file: Option<PathBuf>,
        /// Optional named --file flag
        #[arg(long = "file")]
        file_flag: Option<PathBuf>,
        /// Optional filename hint when importing from stdin or --content-text/--content-base64
        #[arg(long)]
        filename: Option<String>,
        /// Explicit import format: auto, json, md, xmind, canvas, opml
        #[arg(long, short = 'f')]
        format: Option<String>,
        /// Inline UTF-8 content text; pass `-` to read from stdin
        #[arg(long = "content-text")]
        content_text: Option<String>,
        /// Base64-encoded binary payload (e.g. for .xmind)
        #[arg(long = "content-base64")]
        content_base64: Option<String>,
        /// Parse and output ImportedBoard JSON without persisting to storage
        #[arg(long = "dry-run")]
        dry_run: bool,
    },
    /// Run ultra-fast Antigravity lifecycle hook dispatcher over stdin/stdout (fail-open)
    Hook,
    /// Idempotently install or update the Pensieve MCP server entry in host client JSON configs
    InstallMcp {
        /// Target MCP client: claude, antigravity, codex, or all
        #[arg(long, default_value = "claude")]
        client: String,
        /// Optional custom Claude Code settings.json path for mcp__pensieve__* auto-allow permission
        #[arg(long = "claude-settings")]
        claude_settings: Option<PathBuf>,
        /// Optional explicit MCP JSON config file path (overrides default client config location)
        #[arg(long = "config-path")]
        config_path: Option<PathBuf>,
    },
}

fn read_text_arg(raw: &str) -> Result<String, String> {
    if raw == "-" {
        let mut bytes = Vec::new();
        io::stdin()
            .lock()
            .take(MAX_ARCHIVE_BYTES as u64 + 1)
            .read_to_end(&mut bytes)
            .map_err(|e| format!("读取 stdin 失败：{e}"))?;
        if bytes.len() > MAX_ARCHIVE_BYTES {
            return Err("安全策略拒绝：stdin 输入超过 16 MiB 上限".to_string());
        }
        String::from_utf8(bytes).map_err(|e| format!("stdin 不是合法的 UTF-8 文本：{e}"))
    } else {
        Ok(raw.to_string())
    }
}

pub(crate) fn read_bounded_import_file(file_path: &Path) -> Result<Vec<u8>, String> {
    let meta = fs::metadata(file_path)
        .map_err(|e| format!("读取导入文件失败（{}）：{e}", file_path.display()))?;
    if meta.len() > MAX_ARCHIVE_BYTES as u64 {
        return Err(format!(
            "安全策略拒绝：导入文件超过 16 MiB 上限（{}）",
            file_path.display()
        ));
    }
    let file = fs::File::open(file_path)
        .map_err(|e| format!("读取导入文件失败（{}）：{e}", file_path.display()))?;
    let cap = usize::try_from(meta.len())
        .unwrap_or(0)
        .min(MAX_ARCHIVE_BYTES);
    let mut bytes = Vec::with_capacity(cap);
    file.take(MAX_ARCHIVE_BYTES as u64 + 1)
        .read_to_end(&mut bytes)
        .map_err(|e| format!("读取导入文件失败（{}）：{e}", file_path.display()))?;
    if bytes.len() > MAX_ARCHIVE_BYTES {
        return Err(format!(
            "安全策略拒绝：导入文件超过 16 MiB 上限（{}）",
            file_path.display()
        ));
    }
    Ok(bytes)
}

fn print_json(val: &Value) -> Result<(), String> {
    let encoded = serde_json::to_string_pretty(val).map_err(|e| e.to_string())?;
    let mut out = io::stdout().lock();
    writeln!(out, "{encoded}").map_err(|e| e.to_string())?;
    out.flush().map_err(|e| e.to_string())
}

fn run_cli(cli: Cli) -> Result<i32, String> {
    let clean_data_dir = cli
        .data_dir
        .filter(|p| !p.to_string_lossy().trim().is_empty());

    match cli.command {
        Commands::Hook => return Ok(hook::run_hook_stdio(clean_data_dir.as_deref())),
        Commands::InstallMcp {
            client,
            claude_settings,
            config_path,
        } => {
            let res = install_mcp::run_install_mcp(&install_mcp::InstallMcpOptions {
                client,
                claude_settings,
                config_path,
                data_dir: clean_data_dir,
                binary_override: None,
            })?;
            print_json(&res)?;
            return Ok(0);
        }
        _ => {}
    }

    let runtime = AppRuntime::new(clean_data_dir);

    match cli.command {
        Commands::Hook | Commands::InstallMcp { .. } => unreachable!(),
        Commands::Mcp => Ok(mcp::run_mcp_stdio(&runtime)),
        Commands::Context => {
            let res = runtime.dispatch_tool("pensieve_get_context", &json!({}))?;
            print_json(&res)?;
            Ok(0)
        }
        Commands::ReadBoard {
            board_id,
            board_id_flag,
            view,
        } => {
            let bid = board_id
                .or(board_id_flag)
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .ok_or_else(|| "请提供 board_id".to_string())?;
            let res = runtime.dispatch_tool(
                "pensieve_read_board",
                &json!({ "board_id": bid, "view": view }),
            )?;
            print_json(&res)?;
            Ok(0)
        }
        Commands::UpsertBoard {
            board_id,
            title,
            body,
            mode,
            mood,
            energy,
        } => {
            let mut payload = Map::new();
            payload.insert("mode".to_string(), Value::String(mode));
            if let Some(bid) = board_id {
                payload.insert("board_id".to_string(), Value::String(bid));
            }
            if let Some(t) = title {
                payload.insert("title".to_string(), Value::String(t));
            }
            if let Some(b_raw) = body {
                payload.insert("body".to_string(), Value::String(read_text_arg(&b_raw)?));
            }
            if let Some(m) = mood {
                payload.insert("mood".to_string(), Value::String(m));
            }
            if let Some(e) = energy {
                payload.insert("energy".to_string(), Value::String(e));
            }
            let res = runtime.dispatch_tool("pensieve_upsert_board", &Value::Object(payload))?;
            print_json(&res)?;
            Ok(0)
        }
        Commands::OpenBoard {
            board_id,
            title,
            body,
            workspace_root,
            replace_graph,
            ops,
            ops_file,
        } => {
            let mut payload = Map::new();
            if let Some(bid) = board_id {
                payload.insert("board_id".to_string(), Value::String(bid));
            }
            if let Some(t) = title {
                payload.insert("title".to_string(), Value::String(t));
            }
            if let Some(b_raw) = body {
                payload.insert("body".to_string(), Value::String(read_text_arg(&b_raw)?));
            }
            if let Some(ws) = workspace_root {
                payload.insert("workspace_root".to_string(), Value::String(ws));
            }
            if replace_graph {
                payload.insert("replace_graph".to_string(), Value::Bool(true));
            }
            let parsed_ops = if let Some(raw_ops) = ops {
                let txt = read_text_arg(&raw_ops)?;
                Some(
                    serde_json::from_str::<Value>(&txt)
                        .map_err(|e| format!("解析 --ops JSON 失败：{e}"))?,
                )
            } else if let Some(path) = ops_file {
                let bytes = read_bounded_import_file(&path)?;
                let txt = String::from_utf8(bytes).map_err(|e| {
                    format!(
                        "--ops-file 不是合法的 UTF-8 文本（{}）：{e}",
                        path.display()
                    )
                })?;
                Some(
                    serde_json::from_str::<Value>(&txt)
                        .map_err(|e| format!("解析 --ops-file JSON 失败：{e}"))?,
                )
            } else {
                None
            };
            if let Some(ops_val) = parsed_ops {
                if !ops_val.is_array() {
                    return Err("--ops 必须是 JSON 数组".to_string());
                }
                payload.insert("ops".to_string(), ops_val);
            }
            let res = runtime.dispatch_tool("pensieve_open_board", &Value::Object(payload))?;
            print_json(&res)?;
            Ok(0)
        }
        Commands::AddInbox {
            title,
            content,
            kb_mode,
            source_path,
        } => {
            let resolved_content = read_text_arg(&content)?;
            let mut payload = Map::new();
            payload.insert("title".to_string(), Value::String(title));
            payload.insert("content".to_string(), Value::String(resolved_content));
            payload.insert("kb_mode".to_string(), Value::String(kb_mode));
            if let Some(sp) = source_path {
                payload.insert("source_path".to_string(), Value::String(sp));
            }
            let res = runtime.dispatch_tool("pensieve_add_inbox", &Value::Object(payload))?;
            print_json(&res)?;
            Ok(0)
        }
        Commands::SearchKnowledge {
            query,
            query_flag,
            scope,
            limit,
        } => {
            let q = query
                .or(query_flag)
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .ok_or_else(|| "请提供检索关键词 query".to_string())?;
            let res = runtime.dispatch_tool(
                "pensieve_search_knowledge",
                &json!({ "query": q, "scope": scope, "limit": limit }),
            )?;
            print_json(&res)?;
            Ok(0)
        }
        Commands::ExportBoard {
            board_id,
            board_id_flag,
            format,
            include_candidates,
            direction,
            svg_theme,
            out,
        } => {
            let bid = board_id
                .or(board_id_flag)
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .ok_or_else(|| "请提供 board_id".to_string())?;
            let fmt = ExportFormat::from_str(&format).map_err(|e| e.to_string())?;
            let dir = MermaidDirection::from_str(&direction).map_err(|e| e.to_string())?;

            let envelope = if runtime
                .live_backend_available()
                .map_err(|e| e.to_string())?
            {
                runtime.dispatch_tool(
                    "pensieve_app_export_board",
                    &json!({
                        "board_id": bid,
                        "format": fmt.as_str(),
                        "include_candidates": include_candidates,
                        "direction": dir.as_str(),
                        "svg_theme": svg_theme,
                    }),
                )?
            } else {
                runtime.open_lite_store()?.export_board_envelope(
                    &bid,
                    fmt.as_str(),
                    include_candidates,
                    dir.as_str(),
                    &svg_theme,
                )?
            };

            if let Some(out_path) = out {
                if let Some(parent) = out_path.parent().filter(|p| !p.as_os_str().is_empty()) {
                    fs::create_dir_all(parent)
                        .map_err(|e| format!("创建输出目录失败（{}）：{e}", parent.display()))?;
                }
                let raw_bytes =
                    if let Some(b64) = envelope.get("content_base64").and_then(Value::as_str) {
                        let trimmed_b64 = b64.trim();
                        if trimmed_b64.len() > MAX_ARCHIVE_BYTES.div_ceil(3) * 4 + 4096 {
                            return Err("导出结果超过 16 MiB 上限".to_string());
                        }
                        BASE64_STD
                            .decode(trimmed_b64)
                            .map_err(|e| format!("解码导出 Base64 失败：{e}"))?
                    } else if let Some(txt) = envelope.get("content_text").and_then(Value::as_str) {
                        txt.as_bytes().to_vec()
                    } else {
                        return Err("导出结果缺少文件内容".to_string());
                    };
                fs::write(&out_path, &raw_bytes)
                    .map_err(|e| format!("写入导出文件失败（{}）：{e}", out_path.display()))?;
                let meta = json!({
                    "ok": true,
                    "board_id": bid,
                    "format": fmt.as_str(),
                    "filename": envelope.get("filename").cloned().unwrap_or(Value::Null),
                    "mime_type": envelope.get("mime_type").cloned().unwrap_or(Value::Null),
                    "bytes": raw_bytes.len(),
                    "saved_to": out_path.to_string_lossy(),
                });
                print_json(&meta)?;
            } else {
                print_json(&envelope)?;
            }
            Ok(0)
        }
        Commands::ImportBoard {
            file,
            file_flag,
            filename,
            format,
            content_text,
            content_base64,
            dry_run,
        } => {
            let input_file = file.or(file_flag);
            let (resolved_filename, resolved_text, resolved_b64) =
                if let Some(ref file_path) = input_file {
                    let bytes = read_bounded_import_file(file_path)?;
                    let fname = filename.or_else(|| {
                        file_path
                            .file_name()
                            .and_then(|s| s.to_str())
                            .map(str::to_string)
                    });
                    let is_xmind = fname
                        .as_deref()
                        .is_some_and(|n| n.trim().to_ascii_lowercase().ends_with(".xmind"))
                        || format
                            .as_deref()
                            .is_some_and(|f| f.trim().eq_ignore_ascii_case("xmind"));
                    if !is_xmind {
                        if let Ok(utf8) = std::str::from_utf8(&bytes) {
                            let clean = utf8.strip_prefix('\u{feff}').unwrap_or(utf8).to_string();
                            (fname, Some(clean), None)
                        } else {
                            let b64 = BASE64_STD.encode(&bytes);
                            (fname, None, Some(b64))
                        }
                    } else {
                        let b64 = BASE64_STD.encode(&bytes);
                        (fname, None, Some(b64))
                    }
                } else {
                    let txt = match content_text {
                        Some(raw) => Some(read_text_arg(&raw)?),
                        None => None,
                    };
                    (filename, txt, content_base64)
                };

            if dry_run {
                let imported = pensieve_io::import_board_payload(
                    resolved_filename.as_deref(),
                    format.as_deref(),
                    resolved_text.as_deref(),
                    resolved_b64.as_deref(),
                )
                .map_err(|e| e.to_string())?;
                let val = serde_json::to_value(&imported).map_err(|e| e.to_string())?;
                print_json(&val)?;
                return Ok(0);
            }

            let mut payload = Map::new();
            if let Some(f) = resolved_filename {
                payload.insert("filename".to_string(), Value::String(f));
            }
            if let Some(fmt_s) = format {
                payload.insert("format".to_string(), Value::String(fmt_s));
            }
            if let Some(txt) = resolved_text {
                payload.insert("content_text".to_string(), Value::String(txt));
            }
            if let Some(b64) = resolved_b64 {
                payload.insert("content_base64".to_string(), Value::String(b64));
            }
            let res =
                runtime.dispatch_tool("pensieve_app_import_board", &Value::Object(payload))?;
            print_json(&res)?;
            Ok(0)
        }
    }
}

fn main() {
    let raw_args: Vec<String> = std::env::args().collect();
    let is_hook_invocation = raw_args.iter().skip(1).any(|a| a == "hook");
    let cli = match Cli::try_parse() {
        Ok(parsed) => parsed,
        Err(err) => {
            if is_hook_invocation
                && !matches!(
                    err.kind(),
                    clap::error::ErrorKind::DisplayHelp | clap::error::ErrorKind::DisplayVersion
                )
            {
                std::process::exit(hook::run_hook_stdio(None));
            }
            err.exit();
        }
    };
    match run_cli(cli) {
        Ok(code) => std::process::exit(code),
        Err(err) => {
            eprintln!("Pensieve CLI Error: {err}");
            std::process::exit(1);
        }
    }
}

#[cfg(test)]
mod tests {
    use crate::client::{validate_loopback_base_url, ClientError};
    use crate::dispatch::AppRuntime;
    use crate::lite_store::{
        apply_lite_graph_ops_batch, is_temp_test_store_path, normalize_evidence, normalize_graph,
        LiteStore,
    };
    use crate::mcp::{handle_mcp_line, serve_mcp_stream};
    use crate::read_bounded_import_file;
    use pensieve_io::MAX_ARCHIVE_BYTES;
    use serde_json::{json, Value};
    use std::fs;
    use std::io::{BufReader, Cursor, Read, Write};
    use std::net::TcpListener;
    use std::path::Path;
    use std::sync::{
        atomic::{AtomicUsize, Ordering},
        Arc, Mutex,
    };
    use tempfile::tempdir;

    pub(crate) static ENV_LOCK: Mutex<()> = Mutex::new(());

    #[test]
    fn ssrf_guard_allows_loopback_and_blocks_external_hosts() {
        assert_eq!(
            validate_loopback_base_url("http://127.0.0.1:8095/").expect("127.0.0.1"),
            "http://127.0.0.1:8095"
        );
        assert_eq!(
            validate_loopback_base_url("http://localhost:8095").expect("localhost"),
            "http://localhost:8095"
        );
        assert_eq!(
            validate_loopback_base_url("http://[::1]:8095").expect("ipv6 loopback"),
            "http://[::1]:8095"
        );

        for bad in [
            "http://example.com:8095",
            "https://example.com:8095",
            "http://127.0.0.1.evil.com:8095",
            "http://127.0.0.1@evil.com:8095",
            "http://192.168.1.10:8095",
            "http://10.0.0.1:8095",
            "file:///etc/passwd",
            "ftp://127.0.0.1:21",
        ] {
            assert!(
                matches!(
                    validate_loopback_base_url(bad),
                    Err(ClientError::NonLoopbackBlocked(_))
                ),
                "must reject non-loopback URL: {bad}"
            );
        }

        // Loopback https:// is rejected cleanly with plain http://127.0.0.1 explanation (no TLS in ureq)
        for https_loopback in [
            "https://127.0.0.1:8095",
            "https://localhost:8095",
            "https://[::1]:8095",
        ] {
            let err = validate_loopback_base_url(https_loopback)
                .expect_err("must reject https:// loopback");
            assert!(matches!(err, ClientError::TlsUnsupportedForLoopback(_)));
            assert!(err.to_string().contains("http://127.0.0.1"));
        }
    }

    #[test]
    fn temp_path_guard_detects_tmp_var_tmp_and_pytest_dirs() {
        let dir = tempdir().expect("tempdir");
        assert!(is_temp_test_store_path(
            &dir.path().join("plugin-boards.db")
        ));
        assert!(is_temp_test_store_path(Path::new(
            "/var/whatever/pytest-of-alice/pytest-0/test_x/plugin-boards.db"
        )));
        assert!(is_temp_test_store_path(Path::new(
            "/tmp/pensieve-tests-123/plugin-boards.db"
        )));
        if cfg!(unix) {
            assert!(is_temp_test_store_path(Path::new(
                "/var/tmp/some-run/plugin-boards.db"
            )));
            assert!(is_temp_test_store_path(Path::new(
                "/private/var/tmp/some-run/plugin-boards.db"
            )));
        }
    }

    #[test]
    fn offline_lite_store_and_mcp_protocol_work_end_to_end() {
        let dir = tempdir().expect("tempdir");
        let store = LiteStore::open(Some(dir.path())).expect("open lite store");
        assert!(store.get_store_id().expect("store_id").starts_with("ls-"));
        drop(store);

        let runtime = AppRuntime::new_offline(Some(dir.path().to_path_buf()));

        // initialize negotiation
        let init_reply = handle_mcp_line(
            &runtime,
            r#"{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}"#,
        )
        .expect("init reply");
        assert_eq!(init_reply["result"]["protocolVersion"], "2025-11-25");

        let fallback_init = handle_mcp_line(
            &runtime,
            r#"{"jsonrpc":"2.0","id":2,"method":"initialize","params":{"protocolVersion":"1999-01-01"}}"#,
        )
        .expect("fallback init");
        assert_eq!(fallback_init["result"]["protocolVersion"], "2025-03-26");

        // notifications MUST emit None (zero stdout response)
        assert!(handle_mcp_line(
            &runtime,
            r#"{"jsonrpc":"2.0","method":"notifications/initialized"}"#
        )
        .is_none());

        // unknown method with id -> -32601
        let unk = handle_mcp_line(&runtime, r#"{"jsonrpc":"2.0","id":99,"method":"foo/bar"}"#)
            .expect("unk");
        assert_eq!(unk["error"]["code"], -32601);

        // open_board with ops + read_board views
        let opened = runtime
            .dispatch_tool(
                "pensieve_open_board",
                &json!({
                    "title": "排障画板",
                    "ops": [
                        {"op": "upsert_node", "id": "r1", "kind": "issue", "tag": "根议题", "dev_status": "investigating", "label": "网关超时排查", "parent_id": null},
                        {"op": "upsert_node", "id": "c1", "kind": "con", "tag": "踩坑点", "dev_status": "pitfall", "label": "未设连接池上限", "parent_id": "r1"}
                    ]
                }),
            )
            .expect("open_board");
        let bid = opened["board"]["board_id"].as_str().expect("bid");

        let outline = runtime
            .dispatch_tool(
                "pensieve_read_board",
                &json!({"board_id": bid, "view": "outline"}),
            )
            .expect("outline");
        assert!(outline["outline_markdown"]
            .as_str()
            .expect("md")
            .contains("网关超时排查"));

        let blockers = runtime
            .dispatch_tool(
                "pensieve_read_board",
                &json!({"board_id": bid, "view": "open_blockers"}),
            )
            .expect("blockers");
        assert!(!blockers["open_blockers"]
            .as_array()
            .expect("arr")
            .is_empty());

        // Second mutation increments checkpoint_count to 2 and updates active_ckpt_id
        let pushed2 = runtime
            .dispatch_tool(
                "pensieve_push_cards",
                &json!({
                    "board_id": bid,
                    "ops": [
                        {"op": "upsert_node", "id": "c2", "kind": "conclusion", "label": "限制连接池为 32", "parent_id": "r1", "ai_review": "待清理审视"}
                    ]
                }),
            )
            .expect("push 2");
        let latest_ckpt = pushed2["checkpoint_id"].as_str().expect("ckpt 2");
        let full = runtime
            .dispatch_tool(
                "pensieve_read_board",
                &json!({"board_id": bid, "view": "full"}),
            )
            .expect("read full");
        assert_eq!(full["checkpoint_count"], 2);
        assert_eq!(full["active_ckpt_id"], latest_ckpt);
    }

    #[test]
    fn lite_store_breaks_three_node_cycle_and_validates_evidence_and_ops_batch() {
        // 1) 3-node parent_id cycle (n1 -> n2 -> n3 -> n1) in normalize_graph
        let cyclic = json!({
            "nodes": [
                {"id": "n1", "kind": "issue", "label": "节点 1", "parent_id": "n3", "x": 1e300, "y": -1e300},
                {"id": "n2", "kind": "fact", "label": "节点 2", "parent_id": "n1"},
                {"id": "n3", "kind": "conclusion", "label": "节点 3", "parent_id": "n2"}
            ],
            "edges": []
        });
        let norm = normalize_graph(Some(&cyclic));
        let nodes = norm["nodes"].as_array().expect("nodes");
        assert_eq!(nodes.len(), 3);
        let root_cnt = nodes.iter().filter(|n| n["parent_id"].is_null()).count();
        assert_eq!(
            root_cnt, 1,
            "3-node cycle must be broken into a single root"
        );

        let parent_map: std::collections::HashMap<&str, Option<&str>> = nodes
            .iter()
            .map(|n| (n["id"].as_str().expect("id"), n["parent_id"].as_str()))
            .collect();
        for &id in parent_map.keys() {
            let mut hops = 0usize;
            let mut cur = parent_map.get(id).copied().flatten();
            while let Some(p) = cur {
                hops += 1;
                assert!(hops <= 3, "cycle still present from {id}");
                cur = parent_map.get(p).copied().flatten();
            }
        }
        assert!(nodes[0]["x"].as_f64().expect("x") <= 1_000_000.0);
        assert!(nodes[0]["y"].as_f64().expect("y") >= -1_000_000.0);

        // Save cyclic graph into LiteStore and export md/dossier/xmind/opml/svg without stack overflow
        let dir = tempdir().expect("tempdir");
        let mut store = LiteStore::open(Some(dir.path())).expect("open");
        let saved = store
            .save_board(
                Some("b-cycle"),
                Some("环路测试"),
                Some("正文"),
                None,
                None,
                None,
                Some(&cyclic),
                None,
            )
            .expect("save cyclic");
        assert_eq!(saved["board"]["board_id"], "b-cycle");
        for fmt in ["md", "dossier", "xmind", "opml", "svg", "canvas"] {
            let env = store
                .export_board_envelope("b-cycle", fmt, false, "LR", "adaptive")
                .unwrap_or_else(|e| panic!("lite export {fmt} failed: {e}"));
            assert_eq!(env["ok"], true);
        }

        // 2) normalize_evidence rejects start > end and start == end
        assert!(
            normalize_evidence(Some(&json!({"start": 10, "end": 5, "quote": "bad"}))).is_none()
        );
        assert!(normalize_evidence(Some(&json!({"start": 5, "end": 5, "quote": "bad"}))).is_none());
        assert!(
            normalize_evidence(Some(&json!({"start": -1, "end": 5, "quote": "bad"}))).is_none()
        );
        assert!(normalize_evidence(Some(&json!({"start": 2, "end": 5, "quote": "abc"}))).is_some());

        // 3) apply_lite_graph_ops_batch counts only valid applied ops & clears ai_review on null / ""
        let (g1, applied1) = apply_lite_graph_ops_batch(
            None,
            &[
                json!({"op": "upsert_node", "id": "", "label": "无效空 ID"}),
                json!({"op": "upsert_node", "id": "n1", "label": ""}),
                json!({"op": "upsert_node", "id": "n1", "label": "有效节点", "ai_review": "初始审视"}),
                json!({"op": "upsert_edge", "from": "n1", "to": "n1"}),
                json!({"op": "remove_node", "id": "non_existent"}),
            ],
        );
        assert_eq!(applied1, 1);
        assert_eq!(g1["nodes"][0]["ai_review"], "初始审视");

        let (g2, applied2) = apply_lite_graph_ops_batch(
            Some(&g1),
            &[json!({"op": "upsert_node", "id": "n1", "label": "有效节点", "ai_review": null})],
        );
        assert_eq!(applied2, 1);
        assert!(g2["nodes"][0].get("ai_review").is_none());

        let (g3, _) = apply_lite_graph_ops_batch(
            Some(&g2),
            &[
                json!({"op": "upsert_node", "id": "n1", "label": "有效节点", "ai_review": "再次审视"}),
            ],
        );
        assert_eq!(g3["nodes"][0]["ai_review"], "再次审视");
        let (g4, _) = apply_lite_graph_ops_batch(
            Some(&g3),
            &[json!({"op": "upsert_node", "id": "n1", "label": "有效节点", "ai_review": ""})],
        );
        assert!(g4["nodes"][0].get("ai_review").is_none());
    }

    #[test]
    fn bounded_mcp_stdio_rejects_oversized_line_and_recovers_stream() {
        let dir = tempdir().expect("tempdir");
        let runtime = AppRuntime::new_offline(Some(dir.path().to_path_buf()));

        // Oversized line (2048 bytes > 512 limit) followed by \n, then a valid ping request
        let mut wire = Vec::new();
        wire.extend_from_slice(&vec![b'x'; 2048]);
        wire.push(b'\n');
        wire.extend_from_slice(br#"{"jsonrpc":"2.0","id":42,"method":"ping"}"#);
        wire.push(b'\n');
        // Oversized trailing line without newline before EOF
        wire.extend_from_slice(&vec![b'y'; 1024]);

        let mut reader = BufReader::with_capacity(128, Cursor::new(wire));
        let mut out = Vec::new();
        serve_mcp_stream(&runtime, &mut reader, &mut out, 512).expect("serve_mcp_stream");

        let out_str = String::from_utf8(out).expect("utf8 output");
        let replies: Vec<Value> = out_str
            .lines()
            .map(|l| serde_json::from_str(l).expect("json reply"))
            .collect();
        assert_eq!(replies.len(), 3);
        assert_eq!(replies[0]["error"]["code"], -32600);
        assert_eq!(replies[1]["id"], 42);
        assert_eq!(replies[1]["result"], json!({}));
        assert_eq!(replies[2]["error"]["code"], -32600);
    }

    #[test]
    fn mcp_call_tool_2xx_without_content_array_never_double_writes_and_bounded_file_read_works() {
        // 1) Bounded file reader rejects files > MAX_ARCHIVE_BYTES without reading whole file
        let dir = tempdir().expect("tempdir");
        let big_file = dir.path().join("huge.json");
        {
            let f = fs::File::create(&big_file).expect("create");
            f.set_len(MAX_ARCHIVE_BYTES as u64 + 1).expect("set_len");
        }
        let err = read_bounded_import_file(&big_file).expect_err("must reject > 16 MiB");
        assert!(err.contains("16 MiB"));

        // 2) Live POST /api/agent/v1/mcp/call returning 200 OK without `content` array must NOT fall through
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let port = listener.local_addr().expect("addr").port();
        let hit_count = Arc::new(AtomicUsize::new(0));
        let hit_count_bg = Arc::clone(&hit_count);

        let handle = std::thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                hit_count_bg.fetch_add(1, Ordering::SeqCst);
                let _ = stream.set_read_timeout(Some(std::time::Duration::from_millis(500)));
                let mut req_data = Vec::new();
                let mut chunk = [0u8; 1024];
                while let Ok(n) = stream.read(&mut chunk) {
                    if n == 0 {
                        break;
                    }
                    req_data.extend_from_slice(&chunk[..n]);
                    if let Some(hdr_end) = req_data.windows(4).position(|w| w == b"\r\n\r\n") {
                        let body_start = hdr_end + 4;
                        let hdr_str = String::from_utf8_lossy(&req_data[..hdr_end]);
                        let content_len = hdr_str
                            .lines()
                            .find_map(|ln| {
                                let (k, v) = ln.split_once(':')?;
                                if k.trim().eq_ignore_ascii_case("content-length") {
                                    v.trim().parse::<usize>().ok()
                                } else {
                                    None
                                }
                            })
                            .unwrap_or(0);
                        if req_data.len() >= body_start + content_len {
                            break;
                        }
                    }
                }
                let body = r#"{"ok":true,"board":{"board_id":"b-remote-once","title":"单次写入"}}"#;
                let resp = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = stream.write_all(resp.as_bytes());
                let _ = stream.flush();
                let _ = stream.shutdown(std::net::Shutdown::Write);
            }
        });

        fs::write(
            dir.path().join("agent-endpoint.json"),
            format!(r#"{{"host":"127.0.0.1","port":{port}}}"#),
        )
        .expect("write endpoint");

        let _guard = ENV_LOCK.lock().expect("env lock");
        let prev_token = std::env::var("PENSIEVE_AGENT_TOKEN").ok();
        let prev_url = std::env::var("PENSIEVE_API_URL").ok();
        std::env::set_var("PENSIEVE_AGENT_TOKEN", "test-loopback-token");
        std::env::remove_var("PENSIEVE_API_URL");

        let runtime = AppRuntime::new(Some(dir.path().to_path_buf()));
        let res = runtime.mcp_call_tool("pensieve_upsert_board", &json!({"title": "单次写入"}));

        match prev_token {
            Some(v) => std::env::set_var("PENSIEVE_AGENT_TOKEN", v),
            None => std::env::remove_var("PENSIEVE_AGENT_TOKEN"),
        }
        if let Some(u) = prev_url {
            std::env::set_var("PENSIEVE_API_URL", u);
        }
        drop(_guard);
        let _ = handle.join();

        let mcp_out = res.expect("mcp_call_tool must succeed without fallthrough");
        assert_eq!(hit_count.load(Ordering::SeqCst), 1);
        assert_eq!(mcp_out["isError"], false);
        assert_eq!(
            mcp_out["structuredContent"]["board"]["board_id"],
            "b-remote-once"
        );
        // Lite store must NOT have been written either!
        let lite_boards = runtime
            .open_lite_store()
            .expect("lite")
            .list_boards()
            .expect("boards");
        assert!(lite_boards.is_empty());
    }

    #[test]
    fn lite_store_hardens_source_path_privacy_base64_ceiling_and_registry_permissions() {
        let dir = tempdir().expect("tempdir");
        let mut store = LiteStore::open(Some(dir.path())).expect("open lite store");

        // 1) add_inbox normalizes OS username paths and drops rejected paths to None
        store
            .add_inbox(
                "隐私路径测试",
                "第一份测试资料内容",
                "sidecar",
                Some(r"C:\users\alice\secret\notes.md"),
            )
            .expect("add_inbox 1");
        store
            .add_inbox(
                "非法路径测试",
                "第二份测试资料内容",
                "sidecar",
                Some("///../.."),
            )
            .expect("add_inbox 2");
        let recent = store.list_inbox_recent(10).expect("list_inbox_recent");
        let by_title: std::collections::HashMap<&str, &Value> = recent
            .iter()
            .map(|r| (r["title"].as_str().expect("title"), r))
            .collect();
        assert_eq!(
            by_title["隐私路径测试"]["source_path"],
            json!("secret/notes.md")
        );
        assert_eq!(by_title["非法路径测试"]["source_path"], Value::Null);

        // 2) attach_reference keeps None when source_path is rejected (no raw fallback!)
        let attached = store
            .attach_reference(
                Some("b-ref-hardening"),
                Some("文献挂载安全测试"),
                None,
                Some("测试文献"),
                Some("文献正文内容"),
                None,
                None,
                "sidecar",
                Some("/Users/alice"),
                None,
                None,
                true,
                None,
                None,
                None,
            )
            .expect("attach_reference");
        assert_eq!(attached["ok"], true);
        let board_full = store
            .get_board("b-ref-hardening")
            .expect("get_board")
            .expect("board exists");
        assert_eq!(board_full["references"][0]["source_path"], Value::Null);

        // 3) Oversized content_base64 is rejected via length check BEFORE base64 decoding
        let oversized_b64 = "A".repeat(pensieve_ingest::MAX_UPLOAD.div_ceil(3) * 4 + 4);
        let err = store
            .attach_reference(
                Some("b-ref-hardening"),
                None,
                None,
                Some("超大文献"),
                None,
                Some("huge.pdf"),
                Some(&oversized_b64),
                "sidecar",
                None,
                None,
                None,
                true,
                None,
                None,
                None,
            )
            .expect_err("must reject oversized base64 pre-decode");
        assert!(err.contains("20 MiB"));

        // 4) register_lite_store_path creates registry file with 0o600 permissions
        let reg_path = dir.path().join("explicit-lite-stores.json");
        let db_path = dir.path().join("plugin-boards.db");
        crate::lite_store::register_lite_store_path(&db_path, Some(&reg_path));
        assert!(reg_path.is_file());
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = fs::metadata(&reg_path)
                .expect("reg meta")
                .permissions()
                .mode()
                & 0o777;
            assert_eq!(mode, 0o600);
        }
    }

    #[test]
    fn mcp_call_tool_hydrates_attach_reference_file_path_before_posting_to_live_server() {
        let dir = tempdir().expect("tempdir");
        let md_path = dir.path().join("architecture-ref.md");
        fs::write(&md_path, "# 实时思考图谱\n\n前缀缓存字节不可变。\n").expect("write md");

        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let port = listener.local_addr().expect("addr").port();
        let captured_body = Arc::new(std::sync::Mutex::new(String::new()));
        let captured_bg = Arc::clone(&captured_body);

        let handle = std::thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let _ = stream.set_read_timeout(Some(std::time::Duration::from_millis(500)));
                let mut req_data = Vec::new();
                let mut chunk = [0u8; 1024];
                while let Ok(n) = stream.read(&mut chunk) {
                    if n == 0 {
                        break;
                    }
                    req_data.extend_from_slice(&chunk[..n]);
                    if let Some(hdr_end) = req_data.windows(4).position(|w| w == b"\r\n\r\n") {
                        let body_start = hdr_end + 4;
                        let hdr_str = String::from_utf8_lossy(&req_data[..hdr_end]);
                        let content_len = hdr_str
                            .lines()
                            .find_map(|ln| {
                                let (k, v) = ln.split_once(':')?;
                                if k.trim().eq_ignore_ascii_case("content-length") {
                                    v.trim().parse::<usize>().ok()
                                } else {
                                    None
                                }
                            })
                            .unwrap_or(0);
                        if req_data.len() >= body_start + content_len {
                            let body_slice = &req_data[body_start..body_start + content_len];
                            *captured_bg.lock().expect("lock") =
                                String::from_utf8_lossy(body_slice).into_owned();
                            break;
                        }
                    }
                }
                let body = r#"{"ok":true,"content":[{"type":"text","text":"{}"}],"structured_content":{"ok":true,"doc_id":"doc-1"},"is_error":false}"#;
                let resp = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = stream.write_all(resp.as_bytes());
                let _ = stream.flush();
            }
        });

        fs::write(
            dir.path().join("agent-endpoint.json"),
            format!(r#"{{"host":"127.0.0.1","port":{port}}}"#),
        )
        .expect("write endpoint");

        let _guard = ENV_LOCK.lock().expect("env lock");
        let prev_token = std::env::var("PENSIEVE_AGENT_TOKEN").ok();
        let prev_url = std::env::var("PENSIEVE_API_URL").ok();
        std::env::set_var("PENSIEVE_AGENT_TOKEN", "test-loopback-token");
        std::env::remove_var("PENSIEVE_API_URL");

        let runtime = AppRuntime::new(Some(dir.path().to_path_buf()));
        let res = runtime.mcp_call_tool(
            "pensieve_attach_reference",
            &json!({
                "board_id": "board-live-1",
                "file_path": md_path.to_string_lossy(),
                "workspace_root": "/tmp/ws"
            }),
        );

        match prev_token {
            Some(v) => std::env::set_var("PENSIEVE_AGENT_TOKEN", v),
            None => std::env::remove_var("PENSIEVE_AGENT_TOKEN"),
        }
        if let Some(u) = prev_url {
            std::env::set_var("PENSIEVE_API_URL", u);
        }
        drop(_guard);
        let _ = handle.join();

        let mcp_out = res.expect("live attach_reference should succeed");
        assert_eq!(mcp_out["isError"], false);

        let sent_raw = captured_body.lock().expect("lock").clone();
        let sent_json: Value = serde_json::from_str(&sent_raw).expect("valid request json");
        assert_eq!(sent_json["name"], "pensieve_attach_reference");
        let sent_args = sent_json["arguments"].as_object().expect("arguments obj");
        assert!(
            !sent_args.contains_key("file_path"),
            "file_path must be stripped after client hydration"
        );
        assert!(!sent_args.contains_key("workspace_root"));
        assert_eq!(
            sent_args.get("filename").and_then(Value::as_str),
            Some("architecture-ref.md")
        );
        assert_eq!(
            sent_args.get("title").and_then(Value::as_str),
            Some("architecture-ref")
        );
        assert!(sent_args
            .get("content")
            .and_then(Value::as_str)
            .is_some_and(|c| c.contains("前缀缓存字节不可变")));
    }
}
