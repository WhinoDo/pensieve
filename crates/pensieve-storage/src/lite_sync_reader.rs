//! Read-only offline `plugin-boards.db` discovery and snapshot loader using
//! [`crate::pool::ImmutableSourceDb::open_readonly`] (`SQLITE_OPEN_READ_ONLY` + `PRAGMA query_only=ON`).

use std::collections::{HashMap, HashSet};
use std::env;
use std::fs;
use std::path::{Path, PathBuf};

use base64::engine::general_purpose::STANDARD as BASE64_STD;
use base64::Engine;
use pensieve_domain::sha256_hex;
use rusqlite::OptionalExtension;
use serde_json::Value;

use crate::error::StorageResult;
use crate::migrations::{column_exists, table_exists};
use crate::pool::ImmutableSourceDb;

const MAX_LITE_DB_BYTES: u64 = 512 * 1024 * 1024;

#[derive(Debug, Clone)]
pub(crate) struct LiteInboxRow {
    pub doc_id: String,
    pub title: String,
    pub content: String,
    pub kb_mode: String,
    pub source_path: Option<String>,
}

#[derive(Debug, Clone)]
pub(crate) struct LiteRefRow {
    pub ref_id: String,
    pub doc_id: String,
    pub board_id: String,
    pub node_id: String,
    pub role: String,
    pub title: String,
    pub content: String,
    pub filename: Option<String>,
    pub content_base64: Option<String>,
    pub kb_mode: String,
    pub source_path: Option<String>,
    pub anchor_quote: Option<String>,
    pub anchor_start: Option<usize>,
    pub anchor_end: Option<usize>,
}

#[derive(Debug, Clone)]
pub(crate) struct LiteCheckpointRow {
    pub ckpt_id: String,
    pub body_snapshot: String,
    pub graph_json: String,
    pub metrics_json: String,
    pub created_at: String,
}

#[derive(Debug, Clone)]
pub(crate) struct LiteBoardBundle {
    pub board_id: String,
    pub title: String,
    pub body: String,
    pub mood: Option<String>,
    pub energy: Option<String>,
    pub graph_json: String,
    pub content_version: i64,
    pub created_at: String,
    pub updated_at: String,
    pub checkpoints: Vec<LiteCheckpointRow>,
    pub refs: Vec<LiteRefRow>,
}

#[derive(Debug, Clone)]
pub(crate) struct ReadOnlyLiteSnapshot {
    pub store_key: String,
    pub inbox_rows: Vec<LiteInboxRow>,
    pub boards: Vec<LiteBoardBundle>,
}

fn home_dir() -> Option<PathBuf> {
    env::var("HOME")
        .ok()
        .or_else(|| env::var("USERPROFILE").ok())
        .map(|s| s.trim().to_owned())
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
}

fn is_temp_or_test_path(path: &Path) -> bool {
    let has_test_comp = path.components().any(|c| {
        let s = c.as_os_str().to_string_lossy().to_ascii_lowercase();
        s.starts_with("pytest-of-") || s.starts_with("pensieve-tests-")
    });
    if has_test_comp {
        return true;
    }
    let mut roots = vec![env::temp_dir()];
    if cfg!(unix) {
        roots.push(PathBuf::from("/tmp"));
        roots.push(PathBuf::from("/private/tmp"));
        roots.push(PathBuf::from("/var/tmp"));
        roots.push(PathBuf::from("/private/var/tmp"));
    }
    let canon = fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf());
    for root in roots {
        if path.starts_with(&root) || canon.starts_with(&root) {
            return true;
        }
        if let Ok(c_root) = fs::canonicalize(&root) {
            if canon.starts_with(&c_root) {
                return true;
            }
        }
    }
    false
}

fn read_registry_store_paths(reg_path: &Path) -> Vec<PathBuf> {
    let Ok(raw) = fs::read_to_string(reg_path) else {
        return Vec::new();
    };
    let Ok(parsed) = serde_json::from_str::<Value>(&raw) else {
        return Vec::new();
    };
    parsed
        .get("stores")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(|item| item.get("path").and_then(Value::as_str))
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(PathBuf::from)
                .collect()
        })
        .unwrap_or_default()
}

/// Discovers registered offline `plugin-boards.db` files without touching `~/.pensieve/lite-stores.json`
/// when running inside isolated temporary/test directories.
#[must_use]
pub fn discover_lite_store_paths(main_db_path: &Path) -> Vec<PathBuf> {
    let explicit_reg = env::var("PENSIEVE_LITE_REGISTRY_PATH")
        .ok()
        .map(|s| s.trim().to_owned())
        .filter(|s| !s.is_empty());
    let explicit_plugin = env::var("PENSIEVE_PLUGIN_DATA")
        .ok()
        .map(|s| s.trim().to_owned())
        .filter(|s| !s.is_empty());
    let is_explicit = explicit_reg.is_some() || explicit_plugin.is_some();

    let mut candidates = Vec::new();
    if is_explicit {
        if let Some(ref reg) = explicit_reg {
            candidates.extend(read_registry_store_paths(Path::new(reg)));
        }
        if let Some(ref pdir) = explicit_plugin {
            candidates.push(PathBuf::from(pdir).join("plugin-boards.db"));
        }
    } else {
        if env::var("PENSIEVE_SMOKE_TEST").as_deref() == Ok("1") {
            return Vec::new();
        }
        let parent = main_db_path.parent().unwrap_or(main_db_path);
        if is_temp_or_test_path(parent) {
            return Vec::new();
        }
        if let Some(home) = home_dir() {
            for p in read_registry_store_paths(&home.join(".pensieve").join("lite-stores.json")) {
                if !is_temp_or_test_path(&p) {
                    candidates.push(p);
                }
            }
            candidates.push(home.join(".pensieve").join("plugin-boards.db"));
        }
    }

    let mut valid = Vec::new();
    let mut seen = HashSet::new();
    for cand in candidates {
        let Ok(sym_meta) = fs::symlink_metadata(&cand) else {
            continue;
        };
        if sym_meta.file_type().is_symlink() || !sym_meta.is_file() {
            continue;
        }
        if sym_meta.len() == 0 || sym_meta.len() > MAX_LITE_DB_BYTES {
            continue;
        }
        let Ok(canon) = fs::canonicalize(&cand) else {
            continue;
        };
        if !is_explicit && is_temp_or_test_path(&canon) {
            continue;
        }
        if seen.insert(canon.clone()) {
            valid.push(canon);
        }
    }
    valid
}

pub(crate) fn read_lite_store_readonly(store_path: &Path) -> StorageResult<ReadOnlyLiteSnapshot> {
    let ro = ImmutableSourceDb::open_readonly(store_path)?;
    ro.with_conn(|conn| {
        let store_key = if table_exists(conn, "store_meta")? {
            conn.query_row(
                "SELECT value FROM store_meta WHERE key = 'store_id' LIMIT 1",
                [],
                |r| r.get::<_, String>(0),
            )
            .optional()?
            .map(|s| s.trim().to_owned())
            .filter(|s| !s.is_empty())
        } else {
            None
        }
        .unwrap_or_else(|| {
            let digest = sha256_hex(store_path.to_string_lossy().as_bytes());
            format!("store-{}", &digest[..16])
        });

        let mut inbox_rows = Vec::new();
        if table_exists(conn, "inbox_staging")? {
            let mut stmt = conn.prepare(
                "SELECT doc_id, title, content, COALESCE(kb_mode, 'sidecar'), source_path
                 FROM inbox_staging ORDER BY created_at ASC, rowid ASC",
            )?;
            let mapped = stmt.query_map([], |r| {
                Ok(LiteInboxRow {
                    doc_id: r.get(0)?,
                    title: r.get(1)?,
                    content: r.get(2)?,
                    kb_mode: r.get(3)?,
                    source_path: r.get(4)?,
                })
            })?;
            for row in mapped {
                inbox_rows.push(row?);
            }
        }

        let mut refs_by_board: HashMap<String, Vec<LiteRefRow>> = HashMap::new();
        if table_exists(conn, "references_staging")? {
            let mut stmt = conn.prepare(
                "SELECT ref_id, doc_id, board_id, node_id, COALESCE(role, 'source_node'),
                        title, COALESCE(content, ''), filename, content_base64,
                        COALESCE(kb_mode, 'sidecar'), source_path,
                        anchor_quote, anchor_start, anchor_end
                 FROM references_staging ORDER BY created_at ASC, rowid ASC",
            )?;
            let mapped = stmt.query_map([], |r| {
                let a_start = r
                    .get::<_, Option<i64>>(12)?
                    .and_then(|v| usize::try_from(v).ok());
                let a_end = r
                    .get::<_, Option<i64>>(13)?
                    .and_then(|v| usize::try_from(v).ok());
                Ok(LiteRefRow {
                    ref_id: r.get(0)?,
                    doc_id: r.get(1)?,
                    board_id: r.get(2)?,
                    node_id: r.get(3)?,
                    role: r.get(4)?,
                    title: r.get(5)?,
                    content: r.get(6)?,
                    filename: r.get(7)?,
                    content_base64: r.get(8)?,
                    kb_mode: r.get(9)?,
                    source_path: r.get(10)?,
                    anchor_quote: r.get(11)?,
                    anchor_start: a_start,
                    anchor_end: a_end,
                })
            })?;
            for r in mapped {
                let item = r?;
                refs_by_board
                    .entry(item.board_id.clone())
                    .or_default()
                    .push(item);
            }
        }

        let mut ckpts_by_board: HashMap<String, Vec<LiteCheckpointRow>> = HashMap::new();
        if table_exists(conn, "checkpoints")? {
            let has_save_seq = column_exists(conn, "checkpoints", "save_seq")?;
            let order = if has_save_seq {
                "ORDER BY CASE WHEN save_seq > 0 THEN 0 ELSE 1 END ASC, save_seq ASC, rowid ASC"
            } else {
                "ORDER BY created_at ASC, rowid ASC"
            };
            let mut stmt = conn.prepare(&format!(
                "SELECT ckpt_id, board_id, COALESCE(body_snapshot, ''), graph_json,
                        COALESCE(metrics_json, '{{}}'), created_at
                 FROM checkpoints {order}"
            ))?;
            let mapped = stmt.query_map([], |r| {
                Ok((
                    r.get::<_, String>(1)?,
                    LiteCheckpointRow {
                        ckpt_id: r.get(0)?,
                        body_snapshot: r.get(2)?,
                        graph_json: r.get(3)?,
                        metrics_json: r.get(4)?,
                        created_at: r.get(5)?,
                    },
                ))
            })?;
            for r in mapped {
                let (bid, ckpt) = r?;
                ckpts_by_board.entry(bid).or_default().push(ckpt);
            }
        }

        let mut boards = Vec::new();
        if table_exists(conn, "boards")? {
            let has_cv = column_exists(conn, "boards", "content_version")?;
            let cv_expr = if has_cv { "content_version" } else { "1" };
            let mut stmt = conn.prepare(&format!(
                "SELECT board_id, title, COALESCE(body, ''), mood, energy,
                        COALESCE(graph_json, '{{\"nodes\":[],\"edges\":[]}}'),
                        {cv_expr}, created_at, updated_at
                 FROM boards ORDER BY created_at ASC, rowid ASC"
            ))?;
            let mapped = stmt.query_map([], |r| {
                let bid: String = r.get(0)?;
                Ok(LiteBoardBundle {
                    board_id: bid.clone(),
                    title: r.get(1)?,
                    body: r.get(2)?,
                    mood: r.get(3)?,
                    energy: r.get(4)?,
                    graph_json: r.get(5)?,
                    content_version: r.get(6)?,
                    created_at: r.get(7)?,
                    updated_at: r.get(8)?,
                    checkpoints: ckpts_by_board.remove(&bid).unwrap_or_default(),
                    refs: refs_by_board.remove(&bid).unwrap_or_default(),
                })
            })?;
            for b in mapped {
                boards.push(b?);
            }
        }

        Ok(ReadOnlyLiteSnapshot {
            store_key,
            inbox_rows,
            boards,
        })
    })
}

const KNOWN_PLAIN_TEXT_EXTS: &[&str] = &[
    ".md",
    ".markdown",
    ".txt",
    ".tex",
    ".rst",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".log",
];

fn lower_dot_extension(path_like: &str) -> Option<String> {
    Path::new(path_like.trim())
        .extension()
        .and_then(|s| s.to_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(|ext| format!(".{}", ext.to_ascii_lowercase()))
}

pub(crate) fn hydrate_ref_content_outside_tx(r: &mut LiteRefRow) -> Result<(), String> {
    if !r.content.trim().is_empty() {
        return Ok(());
    }
    let Some(ref b64) = r.content_base64 else {
        return Ok(());
    };
    let trimmed = b64.trim();
    if trimmed.is_empty() {
        return Ok(());
    }
    let max_b64_len = pensieve_ingest::MAX_UPLOAD.div_ceil(3) * 4 + 4096;
    if trimmed.len() > max_b64_len {
        return Err(format!("ref {} exceeds 20 MiB base64 limit", r.ref_id));
    }
    let bytes = BASE64_STD
        .decode(trimmed)
        .map_err(|e| format!("ref {} invalid base64: {e}", r.ref_id))?;
    if bytes.is_empty() {
        return Err(format!("ref {} decoded payload is empty", r.ref_id));
    }
    if bytes.len() > pensieve_ingest::MAX_UPLOAD {
        return Err(format!("ref {} exceeds 20 MiB upload limit", r.ref_id));
    }

    let resolved_ext = r
        .filename
        .as_deref()
        .and_then(lower_dot_extension)
        .or_else(|| r.source_path.as_deref().and_then(lower_dot_extension));

    if let Some(ref ext) = resolved_ext {
        if matches!(ext.as_str(), ".pdf" | ".docx" | ".xlsx" | ".csv" | ".tsv") {
            let extracted = match r
                .filename
                .as_deref()
                .and_then(|f| Path::new(f).file_name()?.to_str())
                .filter(|f| !f.trim().is_empty())
            {
                Some(clean_name) => pensieve_ingest::parse_document_by_filename(clean_name, &bytes),
                None => pensieve_ingest::parse_document_by_ext_str(&bytes, ext),
            }
            .map_err(|e| format!("ref {} ({ext}) ingest failed: {e}", r.ref_id))?;
            r.content = extracted.content;
            return Ok(());
        }
        if !KNOWN_PLAIN_TEXT_EXTS.contains(&ext.as_str()) {
            return Err(format!(
                "ref {} unsupported binary extension {ext}",
                r.ref_id
            ));
        }
    }

    if bytes.contains(&0) {
        return Err(format!(
            "ref {} rejected binary NUL byte in plain-text fallback",
            r.ref_id
        ));
    }
    let decoded = String::from_utf8(bytes)
        .map_err(|_| format!("ref {} is not valid UTF-8 text", r.ref_id))?;
    let clean = decoded.strip_prefix('\u{feff}').unwrap_or(&decoded);
    if clean.contains('\0') {
        return Err(format!("ref {} contains NUL character", r.ref_id));
    }
    r.content = clean.to_owned();
    Ok(())
}
