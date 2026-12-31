use crate::client::home_dir;
use base64::engine::general_purpose::STANDARD as BASE64_STD;
use base64::Engine;
use chrono::{SecondsFormat, Utc};
use pensieve_io::{
    break_parent_cycles, clamp_coord, export_board_payload, import_board_payload, render_board_svg,
    ExportFormat, ExportOptions, MermaidDirection, SvgThemeMode, MAX_TREE_WALK_DEPTH,
    VALID_CARD_KINDS, VALID_DEV_STATUSES, VALID_ORIGINS, VALID_STAGES,
};
use regex::Regex;
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::str::FromStr;
use std::sync::OnceLock;
use uuid::Uuid;

const MAX_REGISTERED_STORES: usize = 32;
const MAX_NODE_ID_CHARS: usize = 64;
const MAX_TAG_CHARS: usize = 12;
const MAX_ICON_CHARS: usize = 8;
const MAX_LABEL_CHARS: usize = 240;
const MAX_NOTE_CHARS: usize = 8000;
const MAX_AI_REVIEW_CHARS: usize = 2000;
const MAX_LATEX_CHARS: usize = 600;
const MAX_EDGE_ID_CHARS: usize = 80;
const MAX_EDGE_RELATION_CHARS: usize = 40;
const MAX_EVIDENCE_ID_CHARS: usize = 128;
const MAX_UPLOAD_BASE64_LEN: usize = pensieve_ingest::MAX_UPLOAD.div_ceil(3) * 4;

pub fn now_iso() -> String {
    Utc::now().to_rfc3339_opts(SecondsFormat::Secs, true)
}

fn slice_chars(text: &str, limit: usize) -> String {
    text.chars().take(limit).collect()
}

pub fn default_lite_db_path(data_dir: Option<&Path>) -> PathBuf {
    if let Some(dir) = data_dir {
        return dir.join("plugin-boards.db");
    }
    if let Ok(env_dir) = env::var("PENSIEVE_PLUGIN_DATA") {
        let trimmed = env_dir.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed).join("plugin-boards.db");
        }
    }
    home_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join(".pensieve")
        .join("plugin-boards.db")
}

pub fn default_lite_registry_path() -> (PathBuf, bool) {
    if let Ok(explicit) = env::var("PENSIEVE_LITE_REGISTRY_PATH") {
        let trimmed = explicit.trim();
        if !trimmed.is_empty() {
            return (PathBuf::from(trimmed), true);
        }
    }
    let default_path = home_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join(".pensieve")
        .join("lite-stores.json");
    (default_path, false)
}

fn temp_root_candidates() -> Vec<PathBuf> {
    let mut raw_roots = vec![env::temp_dir()];
    if cfg!(unix) {
        raw_roots.push(PathBuf::from("/tmp"));
        raw_roots.push(PathBuf::from("/private/tmp"));
        raw_roots.push(PathBuf::from("/var/tmp"));
        raw_roots.push(PathBuf::from("/private/var/tmp"));
    }
    let mut out = Vec::new();
    for root in raw_roots {
        if !out.contains(&root) {
            out.push(root.clone());
        }
        if let Ok(canon) = fs::canonicalize(&root) {
            if !out.contains(&canon) {
                out.push(canon);
            }
        }
    }
    out
}

fn has_pytest_or_test_component(path: &Path) -> bool {
    path.components().any(|comp| {
        let s = comp.as_os_str().to_string_lossy().to_ascii_lowercase();
        s.starts_with("pytest-of-") || s.starts_with("pensieve-tests-")
    })
}

pub fn is_temp_test_store_path(path: &Path) -> bool {
    if has_pytest_or_test_component(path) {
        return true;
    }
    let roots = temp_root_candidates();
    for root in &roots {
        if path == root || path.starts_with(root) {
            return true;
        }
    }
    let resolved = fs::canonicalize(path).or_else(|_| {
        path.parent()
            .and_then(|p| fs::canonicalize(p).ok())
            .map(|cp| match path.file_name() {
                Some(name) => cp.join(name),
                None => cp,
            })
            .ok_or_else(|| std::io::Error::new(std::io::ErrorKind::NotFound, "no parent"))
    });
    match resolved {
        Ok(canon) => {
            if has_pytest_or_test_component(&canon) {
                return true;
            }
            roots.iter().any(|r| &canon == r || canon.starts_with(r))
        }
        Err(_) => true,
    }
}

pub fn register_lite_store_path(db_path: &Path, explicit_registry: Option<&Path>) {
    let Ok(resolved_db_path) = fs::canonicalize(db_path) else {
        return;
    };
    let resolved_db_str = resolved_db_path.to_string_lossy().to_string();

    let (reg_file, has_explicit_env) = match explicit_registry {
        Some(p) => (p.to_path_buf(), true),
        None => default_lite_registry_path(),
    };
    let reg_is_temp = has_explicit_env && is_temp_test_store_path(&reg_file);
    let smoke_test = env::var("PENSIEVE_SMOKE_TEST").as_deref() == Ok("1");

    if !reg_is_temp
        && (smoke_test
            || is_temp_test_store_path(db_path)
            || is_temp_test_store_path(&resolved_db_path))
    {
        // Strictly block temporary / pytest / smoke-test stores from polluting ~/.pensieve/lite-stores.json
        return;
    }

    let Some(parent) = reg_file.parent() else {
        return;
    };
    if fs::create_dir_all(parent).is_err() {
        return;
    }

    let mut existing_items: Vec<(String, String)> = Vec::new();
    if reg_file.is_file() {
        if let Ok(raw) = fs::read_to_string(&reg_file) {
            if let Ok(Value::Object(obj)) = serde_json::from_str::<Value>(&raw) {
                if let Some(Value::Array(stores)) = obj.get("stores") {
                    for item in stores {
                        if let Some(sobj) = item.as_object() {
                            let p = sobj
                                .get("path")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .trim();
                            if p.is_empty() {
                                continue;
                            }
                            if !reg_is_temp && is_temp_test_store_path(Path::new(p)) {
                                continue;
                            }
                            let u = sobj
                                .get("updated_at")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .to_string();
                            existing_items.push((p.to_string(), u));
                        }
                    }
                }
            }
        }
    }

    let ts = now_iso();
    let mut merged = vec![json!({ "path": resolved_db_str, "updated_at": ts })];
    let mut seen = HashSet::new();
    seen.insert(resolved_db_str);
    for (p, u) in existing_items {
        if merged.len() >= MAX_REGISTERED_STORES {
            break;
        }
        if seen.insert(p.clone()) {
            merged.push(json!({ "path": p, "updated_at": u }));
        }
    }

    let Ok(mut payload_bytes) = serde_json::to_vec_pretty(&json!({
        "version": 1,
        "stores": merged,
    })) else {
        return;
    };
    payload_bytes.push(b'\n');

    let tmp_name = format!(
        ".{}.{}.{}.tmp",
        reg_file
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("lite-stores.json"),
        std::process::id(),
        &Uuid::new_v4().simple().to_string()[..8]
    );
    let tmp_path = parent.join(tmp_name);
    let mut opts = fs::OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600);
    }
    let write_res = opts.open(&tmp_path).and_then(|mut file| {
        use std::io::Write as _;
        file.write_all(&payload_bytes)?;
        file.flush()
    });
    if write_res.is_err() || fs::rename(&tmp_path, &reg_file).is_err() {
        let _ = fs::remove_file(&tmp_path);
    }
}

fn clean_lite_tag(raw: Option<&str>) -> Option<String> {
    let text = raw?.split_whitespace().collect::<Vec<_>>().join(" ");
    let trimmed = text.trim_matches(|c: char| {
        matches!(
            c,
            ' ' | '['
                | ']'
                | '【'
                | '】'
                | '「'
                | '」'
                | '（'
                | '）'
                | '('
                | ')'
                | ':'
                | '：'
                | '-'
                | '_'
        )
    });
    let filtered: String = trimmed
        .chars()
        .filter(|&ch| ch.is_alphanumeric() || matches!(ch, ' ' | '-' | '/' | '+' | '&' | '·'))
        .collect();
    let cleaned = slice_chars(
        filtered
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ")
            .trim_matches([' ', '-', '/', '+', '&', '·']),
        MAX_TAG_CHARS,
    )
    .trim()
    .to_string();
    if cleaned.is_empty()
        || matches!(
            cleaned.to_lowercase().as_str(),
            "卡片"
                | "节点"
                | "语义卡片"
                | "思考卡片"
                | "内容"
                | "条目"
                | "标签"
                | "card"
                | "node"
                | "tag"
                | "null"
                | "none"
                | "n/a"
        )
    {
        None
    } else {
        Some(cleaned)
    }
}

fn clean_lite_icon(raw: Option<&str>) -> Option<String> {
    let tok = raw?.split_whitespace().next()?;
    if tok.is_empty() || tok.chars().count() > MAX_ICON_CHARS {
        return None;
    }
    if tok
        .chars()
        .any(|c| (0x21..=0x7E).contains(&(c as u32)) || c.is_control())
    {
        return None;
    }
    Some(tok.to_string())
}

fn clean_lite_latex(raw: Option<&str>) -> Option<String> {
    let mut text = raw?.replace("\r\n", "\n").replace('\r', "\n");
    text = text.trim().to_string();
    for _ in 0..2 {
        if text.len() >= 4
            && ((text.starts_with("$$") && text.ends_with("$$"))
                || (text.starts_with("\\[") && text.ends_with("\\]"))
                || (text.starts_with("\\(") && text.ends_with("\\)")))
        {
            text = text[2..text.len() - 2].trim().to_string();
        } else if text.len() >= 2
            && text.starts_with('$')
            && text.ends_with('$')
            && !text.contains('\n')
        {
            text = text[1..text.len() - 1].trim().to_string();
        } else {
            break;
        }
    }
    if text.is_empty() {
        None
    } else {
        Some(slice_chars(&text, MAX_LATEX_CHARS))
    }
}

pub(crate) fn normalize_evidence(raw: Option<&Value>) -> Option<Value> {
    let obj = raw?.as_object()?;
    let start = obj.get("start")?.as_i64()?;
    let end = obj.get("end")?.as_i64()?;
    let quote = obj.get("quote")?.as_str()?;
    if start < 0 || end <= start || quote.is_empty() {
        return None;
    }
    let mut out = Map::new();
    out.insert("start".to_string(), Value::from(start));
    out.insert("end".to_string(), Value::from(end));
    out.insert("quote".to_string(), Value::String(quote.to_string()));
    if let Some(st) = obj.get("source_type").and_then(Value::as_str) {
        if matches!(st, "diary_body" | "node_note" | "inbox_doc") {
            out.insert("source_type".to_string(), Value::String(st.to_string()));
        }
    }
    if let Some(sid) = obj
        .get("source_id")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
    {
        out.insert(
            "source_id".to_string(),
            Value::String(slice_chars(sid, MAX_EVIDENCE_ID_CHARS)),
        );
    }
    if let Some(cid) = obj
        .get("chunk_id")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
    {
        out.insert(
            "chunk_id".to_string(),
            Value::String(slice_chars(cid, MAX_EVIDENCE_ID_CHARS)),
        );
    }
    Some(Value::Object(out))
}

pub fn normalize_graph(graph: Option<&Value>) -> Value {
    let raw_nodes = graph
        .and_then(|g| g.get("nodes"))
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let raw_edges = graph
        .and_then(|g| g.get("edges"))
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();

    let mut node_maps: Vec<Map<String, Value>> = Vec::new();
    let mut node_ids: HashSet<String> = HashSet::new();

    for item in raw_nodes {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let nid = slice_chars(
            obj.get("id").and_then(Value::as_str).unwrap_or("").trim(),
            MAX_NODE_ID_CHARS,
        );
        if nid.is_empty() || !node_ids.insert(nid.clone()) {
            continue;
        }
        let mut node = obj.clone();
        node.insert("id".to_string(), Value::String(nid.clone()));
        let raw_kind = node.get("kind").and_then(Value::as_str).unwrap_or("fact");
        let safe_kind = if VALID_CARD_KINDS.contains(&raw_kind) {
            raw_kind.to_string()
        } else {
            "fact".to_string()
        };
        node.insert("kind".to_string(), Value::String(safe_kind.clone()));

        if node.contains_key("tag") {
            match clean_lite_tag(node.get("tag").and_then(Value::as_str)) {
                Some(t) => {
                    node.insert("tag".to_string(), Value::String(t));
                }
                None => {
                    node.remove("tag");
                }
            }
        }
        if node.contains_key("icon") {
            match clean_lite_icon(node.get("icon").and_then(Value::as_str)) {
                Some(ic) => {
                    node.insert("icon".to_string(), Value::String(ic));
                }
                None => {
                    node.remove("icon");
                }
            }
        }

        let label = node
            .get("label")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(|s| slice_chars(s, MAX_LABEL_CHARS))
            .unwrap_or_else(|| "未命名节点".to_string());
        node.insert("label".to_string(), Value::String(label));

        let raw_origin = node.get("origin").and_then(Value::as_str).unwrap_or("");
        let safe_origin = if VALID_ORIGINS.contains(&raw_origin) {
            raw_origin
        } else if safe_kind == "source" {
            "reference"
        } else {
            "node_input"
        };
        node.insert("origin".to_string(), Value::String(safe_origin.to_string()));

        let raw_stage = node.get("stage").and_then(Value::as_str).unwrap_or("");
        let safe_stage = if VALID_STAGES.contains(&raw_stage) {
            raw_stage
        } else {
            "committed"
        };
        node.insert("stage".to_string(), Value::String(safe_stage.to_string()));

        if node.contains_key("dev_status") {
            let ds = node
                .get("dev_status")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_string();
            if VALID_DEV_STATUSES.contains(&ds.as_str()) {
                node.insert("dev_status".to_string(), Value::String(ds));
            } else {
                node.remove("dev_status");
            }
        }

        let clean_parent = node
            .get("parent_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(|s| slice_chars(s, MAX_NODE_ID_CHARS))
            .filter(|p| p != &nid);
        match clean_parent {
            Some(p) => {
                node.insert("parent_id".to_string(), Value::String(p));
            }
            None => {
                node.insert("parent_id".to_string(), Value::Null);
            }
        }

        if let Some(n) = node
            .get("note")
            .and_then(Value::as_str)
            .map(|s| slice_chars(s, MAX_NOTE_CHARS))
        {
            node.insert("note".to_string(), Value::String(n));
        }
        if node.contains_key("ai_review") {
            match node
                .get("ai_review")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
            {
                Some(ar) => {
                    node.insert(
                        "ai_review".to_string(),
                        Value::String(slice_chars(ar, MAX_AI_REVIEW_CHARS)),
                    );
                }
                None => {
                    node.remove("ai_review");
                }
            }
        }
        if node.contains_key("latex") {
            match clean_lite_latex(node.get("latex").and_then(Value::as_str)) {
                Some(ltx) => {
                    node.insert("latex".to_string(), Value::String(ltx));
                }
                None => {
                    node.remove("latex");
                }
            }
        }
        if node.contains_key("evidence") {
            match normalize_evidence(node.get("evidence")) {
                Some(ev) => {
                    node.insert("evidence".to_string(), ev);
                }
                None => {
                    node.remove("evidence");
                }
            }
        }
        for coord_key in ["x", "y"] {
            if node.contains_key(coord_key) {
                match node
                    .get(coord_key)
                    .and_then(Value::as_f64)
                    .filter(|n| n.is_finite())
                {
                    Some(v) => {
                        node.insert(coord_key.to_string(), json!(clamp_coord(v)));
                    }
                    None => {
                        node.remove(coord_key);
                    }
                }
            }
        }
        node_maps.push(node);
    }
    break_parent_cycles(&mut node_maps, false);
    let nodes: Vec<Value> = node_maps.into_iter().map(Value::Object).collect();

    let mut edges: Vec<Value> = Vec::new();
    let mut seen_edges: HashSet<String> = HashSet::new();
    for item in raw_edges {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let src = slice_chars(
            obj.get("from").and_then(Value::as_str).unwrap_or("").trim(),
            MAX_NODE_ID_CHARS,
        );
        let dst = slice_chars(
            obj.get("to").and_then(Value::as_str).unwrap_or("").trim(),
            MAX_NODE_ID_CHARS,
        );
        if src.is_empty()
            || dst.is_empty()
            || src == dst
            || !node_ids.contains(&src)
            || !node_ids.contains(&dst)
        {
            continue;
        }
        let raw_eid = obj
            .get("id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .unwrap_or_else(|| {
                let short = &Uuid::new_v4().simple().to_string()[..4];
                format!("e_{src}_{dst}_{short}")
            });
        let eid = slice_chars(&raw_eid, MAX_EDGE_ID_CHARS);
        if eid.is_empty() || !seen_edges.insert(eid.clone()) {
            continue;
        }
        let mut edge = obj.clone();
        edge.insert("id".to_string(), Value::String(eid));
        edge.insert("from".to_string(), Value::String(src));
        edge.insert("to".to_string(), Value::String(dst));
        let rel = slice_chars(
            obj.get("relation")
                .and_then(Value::as_str)
                .unwrap_or("展开"),
            MAX_EDGE_RELATION_CHARS,
        );
        edge.insert("relation".to_string(), Value::String(rel));
        let ek = match obj.get("edge_kind").and_then(Value::as_str) {
            Some("reference_link") => "reference_link",
            _ => "tree",
        };
        edge.insert("edge_kind".to_string(), Value::String(ek.to_string()));
        edges.push(Value::Object(edge));
    }

    json!({
        "nodes": nodes,
        "edges": edges,
    })
}

pub fn apply_lite_graph_ops_batch(base_graph: Option<&Value>, ops: &[Value]) -> (Value, usize) {
    let mut state = normalize_graph(base_graph);
    if ops.is_empty() {
        return (state, 0);
    }
    let mut nodes: Vec<Map<String, Value>> = state
        .get_mut("nodes")
        .and_then(Value::as_array_mut)
        .map(|arr| {
            arr.drain(..)
                .filter_map(|v| match v {
                    Value::Object(m) => Some(m),
                    _ => None,
                })
                .collect()
        })
        .unwrap_or_default();
    let mut edges: Vec<Map<String, Value>> = state
        .get_mut("edges")
        .and_then(Value::as_array_mut)
        .map(|arr| {
            arr.drain(..)
                .filter_map(|v| match v {
                    Value::Object(m) => Some(m),
                    _ => None,
                })
                .collect()
        })
        .unwrap_or_default();

    let mut node_idx_by_id: HashMap<String, usize> = nodes
        .iter()
        .enumerate()
        .filter_map(|(i, n)| Some((n.get("id")?.as_str()?.to_string(), i)))
        .collect();
    let mut edge_idx_by_id: HashMap<String, usize> = edges
        .iter()
        .enumerate()
        .filter_map(|(i, e)| Some((e.get("id")?.as_str()?.to_string(), i)))
        .collect();
    let mut tree_edge_pairs: HashSet<(String, String)> = edges
        .iter()
        .filter(|e| e.get("edge_kind").and_then(Value::as_str) != Some("reference_link"))
        .filter_map(|e| {
            Some((
                e.get("from")?.as_str()?.to_string(),
                e.get("to")?.as_str()?.to_string(),
            ))
        })
        .collect();

    let mut applied = 0usize;
    for raw_item in ops {
        let Some(op) = raw_item.as_object() else {
            continue;
        };
        let raw_op = op.get("op").and_then(Value::as_str).unwrap_or("").trim();
        let op_type = match raw_op {
            "upsert_node" | "add_node" | "create_node" | "update_node" => "upsert_node",
            "upsert_edge" | "add_edge" | "create_edge" | "update_edge" => "upsert_edge",
            "remove_node" | "delete_node" => "remove_node",
            "" => {
                if op.get("from").is_some() && op.get("to").is_some() {
                    "upsert_edge"
                } else if op.get("id").is_some()
                    && (op.contains_key("label")
                        || op.contains_key("kind")
                        || op.contains_key("latex")
                        || op.contains_key("note")
                        || op.contains_key("ai_review")
                        || op.contains_key("dev_status")
                        || op.contains_key("tag"))
                {
                    "upsert_node"
                } else {
                    continue;
                }
            }
            other => other,
        };

        if op_type == "upsert_node" {
            let nid = slice_chars(
                op.get("id").and_then(Value::as_str).unwrap_or("").trim(),
                MAX_NODE_ID_CHARS,
            );
            let label = op.get("label").and_then(Value::as_str).unwrap_or("").trim();
            if nid.is_empty() || label.is_empty() {
                continue;
            }
            applied += 1;
            let raw_kind = op.get("kind").and_then(Value::as_str).unwrap_or("fact");
            let kind = if VALID_CARD_KINDS.contains(&raw_kind) {
                raw_kind
            } else {
                "fact"
            };
            let raw_origin = op.get("origin").and_then(Value::as_str).unwrap_or("");
            let origin = if kind == "source" {
                "reference"
            } else if VALID_ORIGINS.contains(&raw_origin) {
                raw_origin
            } else {
                "node_input"
            };
            let raw_stage = op.get("stage").and_then(Value::as_str).unwrap_or("");
            let stage = if VALID_STAGES.contains(&raw_stage) {
                raw_stage
            } else {
                "committed"
            };
            let parent_opt = op
                .get("parent_id")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(|s| slice_chars(s, MAX_NODE_ID_CHARS))
                .filter(|p| p != &nid);

            let mut next_node = Map::new();
            next_node.insert("id".to_string(), Value::String(nid.clone()));
            next_node.insert("kind".to_string(), Value::String(kind.to_string()));
            next_node.insert(
                "label".to_string(),
                Value::String(slice_chars(label, MAX_LABEL_CHARS)),
            );
            next_node.insert(
                "parent_id".to_string(),
                parent_opt
                    .as_ref()
                    .map_or(Value::Null, |p| Value::String(p.clone())),
            );
            next_node.insert("origin".to_string(), Value::String(origin.to_string()));
            next_node.insert("stage".to_string(), Value::String(stage.to_string()));

            let mut cleared_tag = false;
            if op.contains_key("tag") {
                if let Some(t) = clean_lite_tag(op.get("tag").and_then(Value::as_str)) {
                    next_node.insert("tag".to_string(), Value::String(t));
                } else {
                    cleared_tag = true;
                }
            }
            let mut cleared_dev_status = false;
            if op.contains_key("dev_status") {
                let ds = op
                    .get("dev_status")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                if VALID_DEV_STATUSES.contains(&ds) {
                    next_node.insert("dev_status".to_string(), Value::String(ds.to_string()));
                } else {
                    cleared_dev_status = true;
                }
            }
            let mut cleared_icon = false;
            if op.contains_key("icon") {
                if let Some(ic) = clean_lite_icon(op.get("icon").and_then(Value::as_str)) {
                    next_node.insert("icon".to_string(), Value::String(ic));
                } else {
                    cleared_icon = true;
                }
            }
            let mut cleared_note = false;
            if op.contains_key("note") {
                match op.get("note").and_then(Value::as_str) {
                    Some(s) if !s.is_empty() => {
                        next_node.insert(
                            "note".to_string(),
                            Value::String(slice_chars(s, MAX_NOTE_CHARS)),
                        );
                    }
                    _ => cleared_note = true,
                }
            }
            let mut cleared_ai_review = false;
            if op.contains_key("ai_review") {
                match op.get("ai_review").and_then(Value::as_str).map(str::trim) {
                    Some(ar) if !ar.is_empty() => {
                        next_node.insert(
                            "ai_review".to_string(),
                            Value::String(slice_chars(ar, MAX_AI_REVIEW_CHARS)),
                        );
                    }
                    _ => cleared_ai_review = true,
                }
            }
            let mut cleared_latex = false;
            if op.contains_key("latex") {
                if let Some(ltx) = clean_lite_latex(op.get("latex").and_then(Value::as_str)) {
                    next_node.insert("latex".to_string(), Value::String(ltx));
                } else {
                    cleared_latex = true;
                }
            }
            if let Some(refs) = op.get("ref_doc_ids").and_then(Value::as_array) {
                let clean_refs: Vec<Value> = refs
                    .iter()
                    .filter_map(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .map(|s| Value::String(s.to_string()))
                    .collect();
                if !clean_refs.is_empty() {
                    next_node.insert("ref_doc_ids".to_string(), Value::Array(clean_refs));
                }
            }
            if let Some(ev) = normalize_evidence(op.get("evidence")) {
                next_node.insert("evidence".to_string(), ev);
            }
            for bool_k in ["collapsed", "pinned", "personal_eligible"] {
                if let Some(b) = op.get(bool_k).and_then(Value::as_bool) {
                    next_node.insert(bool_k.to_string(), Value::Bool(b));
                }
            }
            if let (Some(xv), Some(yv)) = (
                op.get("x")
                    .and_then(Value::as_f64)
                    .filter(|n| n.is_finite()),
                op.get("y")
                    .and_then(Value::as_f64)
                    .filter(|n| n.is_finite()),
            ) {
                next_node.insert("x".to_string(), json!(clamp_coord(xv)));
                next_node.insert("y".to_string(), json!(clamp_coord(yv)));
            }

            if let Some(&idx) = node_idx_by_id.get(&nid) {
                let mut merged = nodes[idx].clone();
                if next_node.get("pinned").and_then(Value::as_bool) == Some(false)
                    && !next_node.contains_key("x")
                {
                    merged.remove("x");
                    merged.remove("y");
                }
                let kind_changed = merged.get("kind") != next_node.get("kind");
                if cleared_tag || kind_changed {
                    merged.remove("tag");
                }
                if cleared_icon || kind_changed {
                    merged.remove("icon");
                }
                if cleared_note {
                    merged.remove("note");
                }
                if cleared_ai_review {
                    merged.remove("ai_review");
                }
                if cleared_dev_status {
                    merged.remove("dev_status");
                }
                if cleared_latex
                    || (kind_changed && kind != "formula" && !next_node.contains_key("latex"))
                {
                    merged.remove("latex");
                }
                for (k, v) in next_node {
                    merged.insert(k, v);
                }
                nodes[idx] = merged;
            } else {
                node_idx_by_id.insert(nid.clone(), nodes.len());
                nodes.push(next_node);
            }

            if let Some(pid) = parent_opt {
                if tree_edge_pairs.insert((pid.clone(), nid.clone())) {
                    let eid = slice_chars(&format!("e_{pid}_{nid}"), MAX_EDGE_ID_CHARS);
                    let mut auto_edge = Map::new();
                    auto_edge.insert("id".to_string(), Value::String(eid.clone()));
                    auto_edge.insert("from".to_string(), Value::String(pid));
                    auto_edge.insert("to".to_string(), Value::String(nid));
                    auto_edge.insert("relation".to_string(), Value::String("展开".to_string()));
                    auto_edge.insert("edge_kind".to_string(), Value::String("tree".to_string()));
                    if let Some(&eidx) = edge_idx_by_id.get(&eid) {
                        edges[eidx] = auto_edge;
                    } else {
                        edge_idx_by_id.insert(eid, edges.len());
                        edges.push(auto_edge);
                    }
                }
            }
        } else if op_type == "upsert_edge" {
            let src = slice_chars(
                op.get("from").and_then(Value::as_str).unwrap_or("").trim(),
                MAX_NODE_ID_CHARS,
            );
            let dst = slice_chars(
                op.get("to").and_then(Value::as_str).unwrap_or("").trim(),
                MAX_NODE_ID_CHARS,
            );
            if src.is_empty() || dst.is_empty() || src == dst {
                continue;
            }
            applied += 1;
            let raw_eid = op
                .get("id")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_string)
                .unwrap_or_else(|| {
                    let short = &Uuid::new_v4().simple().to_string()[..4];
                    format!("e_{src}_{dst}_{short}")
                });
            let eid = slice_chars(&raw_eid, MAX_EDGE_ID_CHARS);
            let ek = match op.get("edge_kind").and_then(Value::as_str) {
                Some("reference_link") => "reference_link",
                _ => "tree",
            };
            let rel = slice_chars(
                op.get("relation").and_then(Value::as_str).unwrap_or("展开"),
                MAX_EDGE_RELATION_CHARS,
            );
            let mut next_edge = Map::new();
            next_edge.insert("id".to_string(), Value::String(eid.clone()));
            next_edge.insert("from".to_string(), Value::String(src.clone()));
            next_edge.insert("to".to_string(), Value::String(dst.clone()));
            next_edge.insert("relation".to_string(), Value::String(rel));
            next_edge.insert("edge_kind".to_string(), Value::String(ek.to_string()));
            if let Some(&eidx) = edge_idx_by_id.get(&eid) {
                let old = &edges[eidx];
                if old.get("edge_kind").and_then(Value::as_str) != Some("reference_link") {
                    let os = old.get("from").and_then(Value::as_str).unwrap_or("");
                    let od = old.get("to").and_then(Value::as_str).unwrap_or("");
                    tree_edge_pairs.remove(&(os.to_string(), od.to_string()));
                }
                edges[eidx] = next_edge;
            } else {
                edge_idx_by_id.insert(eid, edges.len());
                edges.push(next_edge);
            }
            if ek != "reference_link" {
                tree_edge_pairs.insert((src, dst));
            }
        } else if op_type == "remove_node" {
            let nid = op.get("id").and_then(Value::as_str).unwrap_or("").trim();
            if nid.is_empty() || !node_idx_by_id.contains_key(nid) {
                continue;
            }
            applied += 1;
            let cascade = op.get("cascade").and_then(Value::as_bool).unwrap_or(false);
            let mut removed: HashSet<String> = HashSet::new();
            removed.insert(nid.to_string());
            if cascade {
                let mut children_by_parent: HashMap<String, Vec<String>> = HashMap::new();
                for n in &nodes {
                    if let (Some(pid), Some(cid)) = (
                        n.get("parent_id").and_then(Value::as_str),
                        n.get("id").and_then(Value::as_str),
                    ) {
                        if !pid.is_empty() {
                            children_by_parent
                                .entry(pid.to_string())
                                .or_default()
                                .push(cid.to_string());
                        }
                    }
                }
                let mut stack = vec![nid.to_string()];
                while let Some(cur) = stack.pop() {
                    if let Some(kids) = children_by_parent.get(&cur) {
                        for k in kids {
                            if removed.insert(k.clone()) {
                                stack.push(k.clone());
                            }
                        }
                    }
                }
            }
            nodes.retain(|n| !removed.contains(n.get("id").and_then(Value::as_str).unwrap_or("")));
            for n in &mut nodes {
                let orphan = n
                    .get("parent_id")
                    .and_then(Value::as_str)
                    .is_some_and(|p| removed.contains(p));
                if orphan {
                    n.insert("parent_id".to_string(), Value::Null);
                }
            }
            edges.retain(|e| {
                let s = e.get("from").and_then(Value::as_str).unwrap_or("");
                let d = e.get("to").and_then(Value::as_str).unwrap_or("");
                !removed.contains(s) && !removed.contains(d)
            });
            node_idx_by_id = nodes
                .iter()
                .enumerate()
                .filter_map(|(i, n)| Some((n.get("id")?.as_str()?.to_string(), i)))
                .collect();
            edge_idx_by_id = edges
                .iter()
                .enumerate()
                .filter_map(|(i, e)| Some((e.get("id")?.as_str()?.to_string(), i)))
                .collect();
            tree_edge_pairs = edges
                .iter()
                .filter(|e| e.get("edge_kind").and_then(Value::as_str) != Some("reference_link"))
                .filter_map(|e| {
                    Some((
                        e.get("from")?.as_str()?.to_string(),
                        e.get("to")?.as_str()?.to_string(),
                    ))
                })
                .collect();
        }
    }

    let raw_out = json!({
        "nodes": nodes.into_iter().map(Value::Object).collect::<Vec<_>>(),
        "edges": edges.into_iter().map(Value::Object).collect::<Vec<_>>(),
    });
    (normalize_graph(Some(&raw_out)), applied)
}

pub type ProjectedBoardView = (Value, Option<String>, Option<Vec<Value>>);

pub fn project_board_view(graph: &Value, view: &str) -> Result<ProjectedBoardView, String> {
    if !matches!(view, "full" | "outline" | "open_blockers") {
        return Err(format!("非法 view 参数：{view}"));
    }
    if view == "full" {
        return Ok((graph.clone(), None, None));
    }
    let nodes = graph
        .get("nodes")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let edges = graph
        .get("edges")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();

    let by_id: HashMap<String, &Map<String, Value>> = nodes
        .iter()
        .filter_map(|n| {
            let obj = n.as_object()?;
            Some((obj.get("id")?.as_str()?.to_string(), obj))
        })
        .collect();
    let mut children_map: HashMap<Option<String>, Vec<&Map<String, Value>>> = HashMap::new();
    for n in &nodes {
        let Some(obj) = n.as_object() else {
            continue;
        };
        if obj.get("id").and_then(Value::as_str).is_none() {
            continue;
        }
        let pid = obj
            .get("parent_id")
            .and_then(Value::as_str)
            .filter(|p| by_id.contains_key(*p))
            .map(str::to_string);
        children_map.entry(pid).or_default().push(obj);
    }

    let slim_keys = [
        "id",
        "kind",
        "tag",
        "icon",
        "label",
        "parent_id",
        "stage",
        "dev_status",
        "note",
        "latex",
    ];

    if view == "outline" {
        let mut lines = Vec::new();
        let mut visited = HashSet::new();

        fn walk_outline(
            parent_key: Option<String>,
            depth: usize,
            children_map: &HashMap<Option<String>, Vec<&Map<String, Value>>>,
            visited: &mut HashSet<String>,
            lines: &mut Vec<String>,
        ) {
            if depth >= MAX_TREE_WALK_DEPTH {
                return;
            }
            let Some(kids) = children_map.get(&parent_key) else {
                return;
            };
            for child in kids {
                let cid = child.get("id").and_then(Value::as_str).unwrap_or("");
                if cid.is_empty() || !visited.insert(cid.to_string()) {
                    continue;
                }
                let ds = child
                    .get("dev_status")
                    .and_then(Value::as_str)
                    .map_or(String::new(), |d| format!(" ({d})"));
                let tag = child
                    .get("tag")
                    .and_then(Value::as_str)
                    .or_else(|| child.get("kind").and_then(Value::as_str))
                    .unwrap_or("fact");
                let note_part = child
                    .get("note")
                    .and_then(Value::as_str)
                    .filter(|s| !s.is_empty())
                    .map_or(String::new(), |nt| {
                        format!(" — {}", slice_chars(&nt.replace('\n', " "), 120))
                    });
                let latex_part = child
                    .get("latex")
                    .and_then(Value::as_str)
                    .filter(|s| !s.is_empty())
                    .map_or(String::new(), |ltx| format!(" `$${ltx}$$`"));
                let lbl = child.get("label").and_then(Value::as_str).unwrap_or("");
                lines.push(format!(
                    "{}- [{tag}{ds}] `{cid}` {lbl}{latex_part}{note_part}",
                    "  ".repeat(depth)
                ));
                walk_outline(
                    Some(cid.to_string()),
                    depth + 1,
                    children_map,
                    visited,
                    lines,
                );
            }
        }

        walk_outline(None, 0, &children_map, &mut visited, &mut lines);
        let slim_nodes: Vec<Value> = nodes
            .iter()
            .filter_map(Value::as_object)
            .map(|obj| {
                let mut m = Map::new();
                for k in slim_keys {
                    if let Some(v) = obj.get(k) {
                        if !v.is_null() || k == "parent_id" {
                            m.insert(k.to_string(), v.clone());
                        }
                    }
                }
                Value::Object(m)
            })
            .collect();
        return Ok((
            json!({ "nodes": slim_nodes, "edges": edges }),
            Some(lines.join("\n")),
            None,
        ));
    }

    // open_blockers
    let mut blockers: Vec<Value> = Vec::new();
    let mut blocker_ids: HashSet<String> = HashSet::new();
    let mut included_ids: HashSet<String> = HashSet::new();

    for n in &nodes {
        let Some(obj) = n.as_object() else {
            continue;
        };
        let Some(nid) = obj.get("id").and_then(Value::as_str) else {
            continue;
        };
        let ds = obj.get("dev_status").and_then(Value::as_str);
        let kind = obj.get("kind").and_then(Value::as_str).unwrap_or("");
        let kids = children_map
            .get(&Some(nid.to_string()))
            .cloned()
            .unwrap_or_default();
        let has_verified_resolution = kids.iter().any(|k| {
            matches!(
                k.get("dev_status").and_then(Value::as_str),
                Some("located" | "verified")
            ) || k.get("kind").and_then(Value::as_str) == Some("conclusion")
        });
        let is_open_blocker = matches!(ds, Some("open" | "investigating" | "pitfall"))
            || (ds.is_none()
                && matches!(kind, "ghost_question" | "issue" | "con")
                && !has_verified_resolution);
        if !is_open_blocker {
            continue;
        }
        blocker_ids.insert(nid.to_string());
        included_ids.insert(nid.to_string());
        let mut chain: Vec<String> = Vec::new();
        let mut cur = obj
            .get("parent_id")
            .and_then(Value::as_str)
            .map(str::to_string);
        let mut seen_anc = HashSet::new();
        seen_anc.insert(nid.to_string());
        while let Some(c) = cur {
            if !seen_anc.insert(c.clone()) {
                break;
            }
            let Some(anc) = by_id.get(&c) else {
                break;
            };
            included_ids.insert(c.clone());
            let anc_lbl = anc
                .get("label")
                .and_then(Value::as_str)
                .unwrap_or(&c)
                .to_string();
            chain.push(anc_lbl);
            cur = anc
                .get("parent_id")
                .and_then(Value::as_str)
                .map(str::to_string);
        }
        chain.reverse();
        blockers.push(json!({
            "id": nid,
            "kind": kind,
            "tag": obj.get("tag").cloned().unwrap_or(Value::Null),
            "dev_status": ds.unwrap_or("open"),
            "label": obj.get("label").cloned().unwrap_or(Value::Null),
            "note": obj.get("note").cloned().unwrap_or(Value::Null),
            "ancestor_path": chain,
        }));
    }

    let filtered_nodes: Vec<Value> = nodes
        .iter()
        .filter_map(Value::as_object)
        .filter(|obj| {
            obj.get("id")
                .and_then(Value::as_str)
                .is_some_and(|id| included_ids.contains(id))
        })
        .map(|obj| {
            let nid = obj.get("id").and_then(Value::as_str).unwrap_or("");
            if blocker_ids.contains(nid) {
                Value::Object(obj.clone())
            } else {
                let mut m = Map::new();
                for k in slim_keys {
                    if let Some(v) = obj.get(k) {
                        if !v.is_null() || k == "parent_id" {
                            m.insert(k.to_string(), v.clone());
                        }
                    }
                }
                Value::Object(m)
            }
        })
        .collect();

    let filtered_edges: Vec<Value> = edges
        .into_iter()
        .filter(|e| {
            let src = e.get("from").and_then(Value::as_str).unwrap_or("");
            let dst = e.get("to").and_then(Value::as_str).unwrap_or("");
            included_ids.contains(src) && included_ids.contains(dst)
        })
        .collect();

    Ok((
        json!({ "nodes": filtered_nodes, "edges": filtered_edges }),
        None,
        Some(blockers),
    ))
}

pub struct LiteStore {
    db_path: PathBuf,
    conn: Connection,
}

impl LiteStore {
    pub fn open(data_dir: Option<&Path>) -> Result<Self, String> {
        let db_path = default_lite_db_path(data_dir);
        Self::open_at(&db_path)
    }

    pub fn open_at(db_path: &Path) -> Result<Self, String> {
        if let Some(parent) = db_path.parent() {
            fs::create_dir_all(parent)
                .map_err(|e| format!("创建离线副库目录失败（{}）：{e}", parent.display()))?;
        }
        let conn = Connection::open(db_path)
            .map_err(|e| format!("打开离线 SQLite 副库失败（{}）：{e}", db_path.display()))?;

        conn.execute_batch(
            "
            PRAGMA journal_mode=DELETE;
            PRAGMA busy_timeout=3000;
            PRAGMA synchronous=NORMAL;
            PRAGMA foreign_keys=ON;
            ",
        )
        .map_err(|e| format!("配置 SQLite PRAGMA 失败：{e}"))?;

        let mut store = Self {
            db_path: db_path.to_path_buf(),
            conn,
        };
        store.init_schema()?;
        register_lite_store_path(&store.db_path, None);
        Ok(store)
    }

    fn table_columns(&self, table: &str) -> Result<HashSet<String>, String> {
        let mut stmt = self
            .conn
            .prepare(&format!("PRAGMA table_info({table})"))
            .map_err(|e| e.to_string())?;
        let rows = stmt
            .query_map([], |row| row.get::<_, String>(1))
            .map_err(|e| e.to_string())?;
        let mut cols = HashSet::new();
        for r in rows {
            cols.insert(r.map_err(|e| e.to_string())?);
        }
        Ok(cols)
    }

    fn init_schema(&mut self) -> Result<(), String> {
        let preexisting_tables: HashSet<String> = {
            let mut stmt = self
                .conn
                .prepare("SELECT name FROM sqlite_master WHERE type='table'")
                .map_err(|e| e.to_string())?;
            let rows = stmt
                .query_map([], |row| row.get::<_, String>(0))
                .map_err(|e| e.to_string())?;
            let mut set = HashSet::new();
            for r in rows {
                set.insert(r.map_err(|e| e.to_string())?);
            }
            set
        };
        let had_legacy_tables = preexisting_tables.contains("boards")
            || preexisting_tables.contains("checkpoints")
            || preexisting_tables.contains("references_staging");
        let had_existing_store_id = if preexisting_tables.contains("store_meta") {
            self.conn
                .query_row(
                    "SELECT value FROM store_meta WHERE key = 'store_id' LIMIT 1",
                    [],
                    |r| r.get::<_, String>(0),
                )
                .optional()
                .map_err(|e| e.to_string())?
                .is_some_and(|v| !v.trim().is_empty())
        } else {
            false
        };

        self.conn
            .execute_batch(
                "
                CREATE TABLE IF NOT EXISTS store_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS boards (
                    board_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL DEFAULT '',
                    mood TEXT,
                    energy TEXT,
                    workspace_root TEXT,
                    graph_json TEXT NOT NULL DEFAULT '{\"nodes\":[],\"edges\":[]}',
                    node_count INTEGER DEFAULT NULL,
                    content_version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS checkpoints (
                    ckpt_id TEXT PRIMARY KEY,
                    board_id TEXT NOT NULL,
                    body_snapshot TEXT NOT NULL DEFAULT '',
                    graph_json TEXT NOT NULL,
                    metrics_json TEXT NOT NULL DEFAULT '{}',
                    save_seq INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_lite_ckpts_board ON checkpoints(board_id, created_at);
                CREATE TABLE IF NOT EXISTS references_staging (
                    ref_id TEXT PRIMARY KEY,
                    doc_id TEXT NOT NULL,
                    board_id TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'source_node',
                    title TEXT NOT NULL,
                    content TEXT NOT NULL DEFAULT '',
                    filename TEXT,
                    content_base64 TEXT,
                    kb_mode TEXT NOT NULL DEFAULT 'sidecar',
                    source_path TEXT,
                    anchor_quote TEXT,
                    anchor_start INTEGER,
                    anchor_end INTEGER,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_lite_refs_board ON references_staging(board_id, created_at);
                CREATE TABLE IF NOT EXISTS inbox_staging (
                    doc_id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    kb_mode TEXT NOT NULL DEFAULT 'sidecar',
                    source_path TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_lite_inbox_created ON inbox_staging(created_at DESC);
                ",
            )
            .map_err(|e| format!("初始化离线副库 Schema 失败：{e}"))?;

        let board_cols = self.table_columns("boards")?;
        if !board_cols.contains("content_version") {
            self.conn
                .execute(
                    "ALTER TABLE boards ADD COLUMN content_version INTEGER NOT NULL DEFAULT 1",
                    [],
                )
                .map_err(|e| e.to_string())?;
        }
        if !board_cols.contains("workspace_root") {
            self.conn
                .execute("ALTER TABLE boards ADD COLUMN workspace_root TEXT", [])
                .map_err(|e| e.to_string())?;
        }
        if !board_cols.contains("node_count") {
            self.conn
                .execute(
                    "ALTER TABLE boards ADD COLUMN node_count INTEGER DEFAULT NULL",
                    [],
                )
                .map_err(|e| e.to_string())?;
        }
        let ckpt_cols = self.table_columns("checkpoints")?;
        if !ckpt_cols.contains("save_seq") {
            self.conn
                .execute(
                    "ALTER TABLE checkpoints ADD COLUMN save_seq INTEGER NOT NULL DEFAULT 0",
                    [],
                )
                .map_err(|e| e.to_string())?;
            self.conn
                .execute(
                    "UPDATE checkpoints SET save_seq = rowid WHERE save_seq = 0",
                    [],
                )
                .map_err(|e| e.to_string())?;
        }

        if !had_existing_store_id {
            let store_id = format!("ls-{}", Uuid::new_v4().simple());
            self.conn
                .execute(
                    "INSERT OR REPLACE INTO store_meta(key, value) VALUES ('store_id', ?1)",
                    params![store_id],
                )
                .map_err(|e| e.to_string())?;
            if had_legacy_tables {
                if let Ok(resolved) = fs::canonicalize(&self.db_path) {
                    let hash = Sha256::digest(resolved.to_string_lossy().as_bytes());
                    let legacy_key = format!("store-{}", &hex::encode(hash)[..16]);
                    let _ = self.conn.execute(
                        "INSERT OR IGNORE INTO store_meta(key, value) VALUES ('legacy_store_key', ?1)",
                        params![legacy_key],
                    );
                    let _ = self.conn.execute(
                        "INSERT OR IGNORE INTO store_meta(key, value) VALUES ('legacy_upgraded_at', ?1)",
                        params![now_iso()],
                    );
                }
            }
        }
        Ok(())
    }

    #[cfg(test)]
    pub fn get_store_id(&self) -> Result<String, String> {
        let val: Option<String> = self
            .conn
            .query_row(
                "SELECT value FROM store_meta WHERE key = 'store_id' LIMIT 1",
                [],
                |r| r.get(0),
            )
            .optional()
            .map_err(|e| e.to_string())?;
        Ok(val.unwrap_or_default())
    }

    pub fn list_boards(&self) -> Result<Vec<Value>, String> {
        let mut stmt = self
            .conn
            .prepare(
                "
                SELECT board_id,
                       title,
                       substr(COALESCE(body, ''), 1, 120) AS preview,
                       COALESCE(node_count, 0) AS resolved_node_count,
                       COALESCE(content_version, 1) AS resolved_content_version,
                       created_at,
                       updated_at
                FROM boards
                ORDER BY updated_at DESC, rowid DESC
                ",
            )
            .map_err(|e| e.to_string())?;
        let rows = stmt
            .query_map([], |row| {
                let bid: String = row.get(0)?;
                let title: String = row.get(1)?;
                let preview: String = row.get(2)?;
                let node_count: i64 = row.get(3)?;
                let content_version: i64 = row.get(4)?;
                let created_at: String = row.get(5)?;
                let updated_at: String = row.get(6)?;
                let rev = format!("{updated_at}:v{content_version}:{node_count}");
                Ok(json!({
                    "board_id": bid,
                    "title": title,
                    "preview": preview,
                    "node_count": node_count,
                    "content_version": content_version,
                    "revision_token": rev,
                    "created_at": created_at,
                    "updated_at": updated_at,
                }))
            })
            .map_err(|e| e.to_string())?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r.map_err(|e| e.to_string())?);
        }
        Ok(out)
    }

    pub fn get_board(&self, board_id: &str) -> Result<Option<Value>, String> {
        let row = self
            .conn
            .query_row(
                "SELECT board_id, title, body, mood, energy, workspace_root, graph_json, content_version, created_at, updated_at
                 FROM boards WHERE board_id = ?1 LIMIT 1",
                params![board_id],
                |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                        r.get::<_, Option<String>>(3)?,
                        r.get::<_, Option<String>>(4)?,
                        r.get::<_, Option<String>>(5)?,
                        r.get::<_, String>(6)?,
                        r.get::<_, i64>(7)?,
                        r.get::<_, String>(8)?,
                        r.get::<_, String>(9)?,
                    ))
                },
            )
            .optional()
            .map_err(|e| e.to_string())?;

        let Some((
            bid,
            title,
            body,
            mood,
            energy,
            workspace_root,
            graph_json,
            content_ver,
            created_at,
            updated_at,
        )) = row
        else {
            return Ok(None);
        };

        let parsed_graph = serde_json::from_str::<Value>(&graph_json).ok();
        let graph = normalize_graph(parsed_graph.as_ref());
        let node_cnt = graph
            .get("nodes")
            .and_then(Value::as_array)
            .map_or(0, Vec::len);

        let mut stmt = self
            .conn
            .prepare(
                "SELECT ref_id, doc_id, board_id, node_id, role, title, length(content), kb_mode, source_path, anchor_quote, anchor_start, anchor_end, created_at
                 FROM references_staging WHERE board_id = ?1 ORDER BY created_at ASC, rowid ASC",
            )
            .map_err(|e| e.to_string())?;
        let ref_rows = stmt
            .query_map(params![board_id], |r| {
                Ok(json!({
                    "ref_id": r.get::<_, String>(0)?,
                    "doc_id": r.get::<_, String>(1)?,
                    "board_id": r.get::<_, String>(2)?,
                    "node_id": r.get::<_, String>(3)?,
                    "role": r.get::<_, String>(4)?,
                    "title": r.get::<_, String>(5)?,
                    "chars": r.get::<_, i64>(6)?,
                    "kb_mode": r.get::<_, String>(7)?,
                    "source_path": r.get::<_, Option<String>>(8)?,
                    "anchor_quote": r.get::<_, Option<String>>(9)?,
                    "anchor_start": r.get::<_, Option<i64>>(10)?,
                    "anchor_end": r.get::<_, Option<i64>>(11)?,
                    "created_at": r.get::<_, String>(12)?,
                }))
            })
            .map_err(|e| e.to_string())?;
        let mut references = Vec::new();
        for rr in ref_rows {
            references.push(rr.map_err(|e| e.to_string())?);
        }

        let mut board_map = Map::new();
        board_map.insert("board_id".to_string(), Value::String(bid));
        board_map.insert("title".to_string(), Value::String(title));
        board_map.insert("body".to_string(), Value::String(body));
        board_map.insert("mood".to_string(), mood.map_or(Value::Null, Value::String));
        board_map.insert(
            "energy".to_string(),
            energy.map_or(Value::Null, Value::String),
        );
        if let Some(ws) = workspace_root.filter(|s| !s.trim().is_empty()) {
            board_map.insert("workspace_root".to_string(), Value::String(ws));
        }
        board_map.insert("node_count".to_string(), Value::from(node_cnt));
        board_map.insert("content_version".to_string(), Value::from(content_ver));
        board_map.insert(
            "revision_token".to_string(),
            Value::String(format!("{updated_at}:v{content_ver}:{node_cnt}")),
        );
        board_map.insert("created_at".to_string(), Value::String(created_at));
        board_map.insert("updated_at".to_string(), Value::String(updated_at));

        Ok(Some(json!({
            "board": Value::Object(board_map),
            "graph": graph,
            "references": references,
        })))
    }

    #[allow(clippy::too_many_arguments)]
    pub fn save_board(
        &mut self,
        board_id: Option<&str>,
        title: Option<&str>,
        body: Option<&str>,
        mood: Option<&str>,
        energy: Option<&str>,
        workspace_root: Option<&str>,
        graph: Option<&Value>,
        metrics: Option<&Value>,
    ) -> Result<Value, String> {
        let ts = now_iso();
        let clean_ws = workspace_root
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(|s| slice_chars(s, 1024));

        let tx = self.conn.transaction().map_err(|e| e.to_string())?;
        let existing = if let Some(bid) = board_id.filter(|s| !s.trim().is_empty()) {
            tx.query_row(
                "SELECT board_id, title, body, mood, energy, workspace_root, graph_json, content_version, created_at
                 FROM boards WHERE board_id = ?1 LIMIT 1",
                params![bid],
                |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                        r.get::<_, Option<String>>(3)?,
                        r.get::<_, Option<String>>(4)?,
                        r.get::<_, Option<String>>(5)?,
                        r.get::<_, String>(6)?,
                        r.get::<_, i64>(7)?,
                        r.get::<_, String>(8)?,
                    ))
                },
            )
            .optional()
            .map_err(|e| e.to_string())?
        } else {
            None
        };

        let (
            bid,
            final_title,
            final_body,
            final_mood,
            final_energy,
            final_ws,
            final_graph,
            next_version,
            created_at,
            created,
        ) = if let Some((ebid, etitle, ebody, emood, eenergy, ews, egraph_str, ever, ecreated)) =
            existing
        {
            let ft = title
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(|s| slice_chars(s, 120))
                .unwrap_or(etitle);
            let fb = body.map(|s| slice_chars(s, 50_000)).unwrap_or(ebody);
            let fm = mood.map(str::to_string).or(emood);
            let fe = energy.map(str::to_string).or(eenergy);
            let fws = clean_ws.or(ews);
            let fg = match graph {
                Some(g) => normalize_graph(Some(g)),
                None => {
                    let parsed = serde_json::from_str::<Value>(&egraph_str).ok();
                    normalize_graph(parsed.as_ref())
                }
            };
            let nv = ever.max(1) + 1;
            let nc = fg
                .get("nodes")
                .and_then(Value::as_array)
                .map_or(0, Vec::len) as i64;
            let g_json = serde_json::to_string(&fg).map_err(|e| e.to_string())?;
            tx.execute(
                "UPDATE boards
                 SET title = ?1, body = ?2, mood = ?3, energy = ?4, workspace_root = ?5,
                     graph_json = ?6, node_count = ?7, content_version = ?8, updated_at = ?9
                 WHERE board_id = ?10",
                params![ft, fb, fm, fe, fws, g_json, nc, nv, ts, ebid],
            )
            .map_err(|e| e.to_string())?;
            (ebid, ft, fb, fm, fe, fws, fg, nv, ecreated, false)
        } else {
            let new_bid = board_id
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_string)
                .unwrap_or_else(|| format!("board-{}", &Uuid::new_v4().simple().to_string()[..12]));
            let ft = title
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(|s| slice_chars(s, 120))
                .unwrap_or_else(|| "未命名思考画板".to_string());
            let fb = slice_chars(body.unwrap_or(""), 50_000);
            let fm = mood.map(str::to_string);
            let fe = energy.map(str::to_string);
            let fg = normalize_graph(graph);
            let nc = fg
                .get("nodes")
                .and_then(Value::as_array)
                .map_or(0, Vec::len) as i64;
            let g_json = serde_json::to_string(&fg).map_err(|e| e.to_string())?;
            tx.execute(
                "INSERT INTO boards(board_id, title, body, mood, energy, workspace_root, graph_json, node_count, content_version, created_at, updated_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, 1, ?9, ?10)",
                params![new_bid, ft, fb, fm, fe, clean_ws, g_json, nc, ts, ts],
            )
            .map_err(|e| e.to_string())?;
            (new_bid, ft, fb, fm, fe, clean_ws, fg, 1, ts.clone(), true)
        };

        if let Some(ref ws_val) = final_ws {
            tx.execute(
                "INSERT OR REPLACE INTO store_meta(key, value) VALUES ('last_workspace_root', ?1)",
                params![ws_val],
            )
            .map_err(|e| e.to_string())?;
        }

        let ckpt_id = format!("ckpt-{}", &Uuid::new_v4().simple().to_string()[..12]);
        let max_seq: i64 = tx
            .query_row(
                "SELECT COALESCE(MAX(save_seq), 0) FROM checkpoints WHERE board_id = ?1",
                params![bid],
                |r| r.get(0),
            )
            .map_err(|e| e.to_string())?;
        let next_seq = max_seq + 1;
        let g_str = serde_json::to_string(&final_graph).map_err(|e| e.to_string())?;
        let m_str =
            serde_json::to_string(metrics.unwrap_or(&json!({}))).map_err(|e| e.to_string())?;
        tx.execute(
            "INSERT INTO checkpoints(ckpt_id, board_id, body_snapshot, graph_json, metrics_json, save_seq, created_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
            params![ckpt_id, bid, final_body, g_str, m_str, next_seq, ts],
        )
        .map_err(|e| e.to_string())?;
        tx.commit().map_err(|e| e.to_string())?;

        register_lite_store_path(&self.db_path, None);

        let node_cnt = final_graph
            .get("nodes")
            .and_then(Value::as_array)
            .map_or(0, Vec::len);
        let mut board_obj = Map::new();
        board_obj.insert("board_id".to_string(), Value::String(bid));
        board_obj.insert("title".to_string(), Value::String(final_title));
        board_obj.insert("body".to_string(), Value::String(final_body));
        board_obj.insert(
            "mood".to_string(),
            final_mood.map_or(Value::Null, Value::String),
        );
        board_obj.insert(
            "energy".to_string(),
            final_energy.map_or(Value::Null, Value::String),
        );
        if let Some(ws) = final_ws {
            board_obj.insert("workspace_root".to_string(), Value::String(ws));
        }
        board_obj.insert("node_count".to_string(), Value::from(node_cnt));
        board_obj.insert("content_version".to_string(), Value::from(next_version));
        board_obj.insert(
            "revision_token".to_string(),
            Value::String(format!("{ts}:v{next_version}:{node_cnt}")),
        );
        board_obj.insert("created_at".to_string(), Value::String(created_at));
        board_obj.insert("updated_at".to_string(), Value::String(ts));

        Ok(json!({
            "created": created,
            "board": Value::Object(board_obj),
            "graph": final_graph,
            "checkpoint_id": ckpt_id,
        }))
    }

    pub fn push_cards(
        &mut self,
        board_id: Option<&str>,
        title: Option<&str>,
        body: Option<&str>,
        workspace_root: Option<&str>,
        ops: &[Value],
        replace_graph: bool,
    ) -> Result<Value, String> {
        let existing = match board_id.filter(|s| !s.trim().is_empty()) {
            Some(bid) => self.get_board(bid)?,
            None => None,
        };
        let base_graph = if replace_graph {
            json!({ "nodes": [], "edges": [] })
        } else {
            existing
                .as_ref()
                .and_then(|e| e.get("graph"))
                .cloned()
                .unwrap_or_else(|| json!({ "nodes": [], "edges": [] }))
        };
        let (merged_graph, applied_ops) = apply_lite_graph_ops_batch(Some(&base_graph), ops);
        let metrics = json!({
            "source": "agent_push_cards",
            "topology": "concept_hierarchy",
            "sibling_order": "document_order",
            "applied_ops": applied_ops,
        });
        let saved = self.save_board(
            board_id,
            title,
            body,
            None,
            None,
            workspace_root,
            Some(&merged_graph),
            Some(&metrics),
        )?;
        Ok(json!({
            "ok": true,
            "mode": "lite",
            "created": existing.is_none(),
            "applied_ops": applied_ops,
            "board": saved["board"],
            "graph": saved["graph"],
            "checkpoint_id": saved["checkpoint_id"],
            "boards": self.list_boards()?,
        }))
    }

    pub fn upsert_board(
        &mut self,
        board_id: Option<&str>,
        title: Option<&str>,
        body: Option<&str>,
        mode: &str,
        mood: Option<&str>,
        energy: Option<&str>,
    ) -> Result<Value, String> {
        let existing = match board_id.filter(|s| !s.trim().is_empty()) {
            Some(bid) => self.get_board(bid)?,
            None => None,
        };
        let next_body = match (existing.as_ref(), body) {
            (Some(ex), Some(inc)) if mode != "replace" => {
                let prev = ex
                    .get("board")
                    .and_then(|b| b.get("body"))
                    .and_then(Value::as_str)
                    .unwrap_or("");
                if prev.is_empty() {
                    Some(inc.to_string())
                } else {
                    Some(format!("{prev}\n\n{inc}").trim().to_string())
                }
            }
            (_, Some(inc)) => Some(inc.to_string()),
            (_, None) => None,
        };
        let existing_graph = existing.as_ref().and_then(|e| e.get("graph")).cloned();
        let saved = self.save_board(
            board_id,
            title,
            next_body.as_deref(),
            mood,
            energy,
            None,
            existing_graph.as_ref(),
            None,
        )?;
        Ok(json!({
            "ok": true,
            "mode": mode,
            "runtime_mode": "lite",
            "created": existing.is_none(),
            "board": saved["board"],
            "checkpoint_id": saved["checkpoint_id"],
            "graph": saved["graph"],
        }))
    }

    pub fn read_board(&self, board_id: &str, view: &str) -> Result<Value, String> {
        let Some(found) = self.get_board(board_id)? else {
            return Err(format!("思考画板不存在：{board_id}"));
        };
        let (proj_graph, outline_md, blockers) = project_board_view(&found["graph"], view)?;
        let refs = if view == "full" {
            found["references"].clone()
        } else {
            json!([])
        };
        let checkpoint_count: i64 = self
            .conn
            .query_row(
                "SELECT COUNT(*) FROM checkpoints WHERE board_id = ?1",
                params![board_id],
                |r| r.get(0),
            )
            .map_err(|e| e.to_string())?;
        let active_ckpt_id: Option<String> = self
            .conn
            .query_row(
                "SELECT ckpt_id FROM checkpoints WHERE board_id = ?1 ORDER BY save_seq DESC, created_at DESC, rowid DESC LIMIT 1",
                params![board_id],
                |r| r.get(0),
            )
            .optional()
            .map_err(|e| e.to_string())?;
        Ok(json!({
            "ok": true,
            "mode": "lite",
            "board": found["board"],
            "active_ckpt_id": active_ckpt_id,
            "checkpoint_count": checkpoint_count,
            "view": view,
            "outline_markdown": outline_md,
            "open_blockers": blockers,
            "graph": proj_graph,
            "references": refs,
        }))
    }

    pub fn add_inbox(
        &mut self,
        title: &str,
        content: &str,
        kb_mode: &str,
        source_path: Option<&str>,
    ) -> Result<Value, String> {
        let clean_title = slice_chars(title.trim(), 300);
        let clean_content = content.trim();
        if clean_title.is_empty() {
            return Err("资料标题不能为空".to_string());
        }
        if clean_content.is_empty() {
            return Err("资料正文不能为空".to_string());
        }
        if clean_content.chars().count() > 200_000 {
            return Err("资料正文超过 200,000 字符上限".to_string());
        }
        let clean_kb = match kb_mode {
            "context" | "sidecar" | "off" => kb_mode,
            _ => "sidecar",
        };
        let clean_source = source_path
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .and_then(pensieve_ingest::normalize_safe_source_path)
            .map(|s| slice_chars(&s, 512));

        let digest_hex = hex::encode(Sha256::digest(clean_content.as_bytes()));
        let doc_id = format!("liteinbox-{}", &digest_hex[..12]);
        let ts = now_iso();

        let existing = self
            .conn
            .query_row(
                "SELECT batch_id, kb_mode, created_at FROM inbox_staging WHERE doc_id = ?1 LIMIT 1",
                params![doc_id],
                |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                    ))
                },
            )
            .optional()
            .map_err(|e| e.to_string())?;

        let (batch_id, added, skipped, created_at) = if let Some((ebatch, ekb, ecreated)) = existing
        {
            if ekb != clean_kb {
                self.conn
                    .execute(
                        "UPDATE inbox_staging SET kb_mode = ?1 WHERE doc_id = ?2",
                        params![clean_kb, doc_id],
                    )
                    .map_err(|e| e.to_string())?;
            }
            (ebatch, 0, 1, ecreated)
        } else {
            let b_id = format!("litebatch-{}", &Uuid::new_v4().simple().to_string()[..12]);
            self.conn
                    .execute(
                        "INSERT INTO inbox_staging(doc_id, batch_id, title, content, kb_mode, source_path, created_at)
                         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
                        params![
                            doc_id,
                            b_id,
                            clean_title,
                            clean_content,
                            clean_kb,
                            clean_source,
                            ts
                        ],
                    )
                    .map_err(|e| e.to_string())?;
            (b_id, 1, 0, ts)
        };

        register_lite_store_path(&self.db_path, None);
        Ok(json!({
            "ok": true,
            "mode": "lite",
            "doc_id": doc_id,
            "batch_id": batch_id,
            "added": added,
            "skipped": skipped,
            "kb_mode": clean_kb,
            "title": clean_title,
            "chars": clean_content.chars().count(),
            "created_at": created_at,
        }))
    }

    pub fn list_inbox_recent(&self, limit: usize) -> Result<Vec<Value>, String> {
        let cap = limit.clamp(1, 100) as i64;
        let mut stmt = self
            .conn
            .prepare(
                "SELECT doc_id, batch_id, title, substr(content, 1, 200), length(content), kb_mode, source_path, created_at
                 FROM inbox_staging ORDER BY created_at DESC LIMIT ?1",
            )
            .map_err(|e| e.to_string())?;
        let rows = stmt
            .query_map(params![cap], |r| {
                let did: String = r.get(0)?;
                Ok(json!({
                    "id": did,
                    "doc_id": did,
                    "batch_id": r.get::<_, String>(1)?,
                    "title": r.get::<_, String>(2)?,
                    "preview": r.get::<_, String>(3)?,
                    "chars": r.get::<_, i64>(4)?,
                    "kb_mode": r.get::<_, String>(5)?,
                    "source_path": r.get::<_, Option<String>>(6)?,
                    "created_at": r.get::<_, String>(7)?,
                }))
            })
            .map_err(|e| e.to_string())?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r.map_err(|e| e.to_string())?);
        }
        Ok(out)
    }

    pub fn get_context(&self) -> Result<Value, String> {
        let today = Utc::now().format("%Y-%m-%d").to_string();
        Ok(json!({
            "ok": true,
            "mode": "lite",
            "token_label": "lite-offline",
            "scopes": ["read", "write"],
            "capabilities": {
                "runtime_mode": "lite_offline",
                "gate_mode": "none",
                "primary_is_local": false,
                "deep_api_configured": false,
                "mock_mode": false,
                "screenshot_supported": false,
                "board_svg_supported": true,
                "dynamic_mcp_supported": false,
            },
            "today": {
                "exists": false,
                "diary_id": Value::Null,
                "diary_date": today,
                "withdrawn": false,
                "draft_version": 0,
                "body_chars": 0,
                "preview": "",
            },
            "boards": self.list_boards()?,
            "inbox_recent": self.list_inbox_recent(15)?,
        }))
    }

    pub fn search_knowledge(
        &self,
        query: &str,
        scope: &str,
        limit: usize,
    ) -> Result<Value, String> {
        let clean_q = query.replace('\0', "").trim().to_string();
        if clean_q.is_empty() {
            return Ok(json!({ "ok": true, "mode": "lite", "query": "", "hits": [] }));
        }
        let clean_scope = match scope {
            "cards" | "boards" | "inbox" => scope,
            _ => "all",
        };
        let needle = clean_q.to_lowercase();
        let cap = limit.clamp(1, 50);
        let mut hits: Vec<Value> = Vec::new();

        let mut stmt = self
            .conn
            .prepare(
                "SELECT board_id, title, body, graph_json FROM boards ORDER BY updated_at DESC",
            )
            .map_err(|e| e.to_string())?;
        let board_rows: Vec<(String, String, String, String)> = stmt
            .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)))
            .map_err(|e| e.to_string())?
            .collect::<Result<Vec<_>, _>>()
            .map_err(|e| e.to_string())?;

        if matches!(clean_scope, "all" | "cards") {
            'outer_cards: for (bid, btitle, _, gjson) in &board_rows {
                if let Ok(gval) = serde_json::from_str::<Value>(gjson) {
                    if let Some(nodes) = gval.get("nodes").and_then(Value::as_array) {
                        for nd in nodes {
                            let Some(obj) = nd.as_object() else {
                                continue;
                            };
                            let nid = obj.get("id").and_then(Value::as_str).unwrap_or("");
                            let lbl = obj.get("label").and_then(Value::as_str).unwrap_or("");
                            if nid.is_empty() || lbl.is_empty() {
                                continue;
                            }
                            let tag = obj.get("tag").and_then(Value::as_str).unwrap_or("");
                            let note = obj.get("note").and_then(Value::as_str).unwrap_or("");
                            let latex = obj.get("latex").and_then(Value::as_str).unwrap_or("");
                            let ds = obj.get("dev_status").and_then(Value::as_str).unwrap_or("");
                            let hay = format!("{lbl}\n{tag}\n{note}\n{latex}\n{ds}").to_lowercase();
                            if hay.contains(&needle) {
                                let kind =
                                    obj.get("kind").and_then(Value::as_str).unwrap_or("fact");
                                let badge = if tag.is_empty() { kind } else { tag };
                                let extra = if !latex.is_empty() { latex } else { note };
                                let snippet = if extra.is_empty() {
                                    format!("画板《{btitle}》")
                                } else {
                                    format!("画板《{btitle}》 · {}", slice_chars(extra, 90))
                                };
                                hits.push(json!({
                                    "kind": "card",
                                    "id": format!("{bid}:{nid}"),
                                    "board_id": bid,
                                    "node_id": nid,
                                    "doc_id": Value::Null,
                                    "title": slice_chars(lbl, 140),
                                    "badge": slice_chars(badge, 24),
                                    "card_kind": kind,
                                    "dev_status": if ds.is_empty() { Value::Null } else { Value::String(ds.to_string()) },
                                    "route": format!("/write?board={bid}&focus_node={nid}"),
                                    "snippet": snippet,
                                }));
                                if hits.len() >= cap {
                                    break 'outer_cards;
                                }
                            }
                        }
                    }
                }
            }
        }

        if matches!(clean_scope, "all" | "boards") && hits.len() < cap {
            for (bid, btitle, bbody, _) in &board_rows {
                if hits.len() >= cap {
                    break;
                }
                if btitle.to_lowercase().contains(&needle) || bbody.to_lowercase().contains(&needle)
                {
                    let head = slice_chars(&bbody.replace('\n', " "), 140);
                    hits.push(json!({
                        "kind": "board",
                        "id": bid,
                        "board_id": bid,
                        "node_id": Value::Null,
                        "doc_id": Value::Null,
                        "title": btitle,
                        "badge": "思考画板",
                        "route": format!("/write?board={bid}"),
                        "snippet": if head.is_empty() { "独立思考画板".to_string() } else { head },
                    }));
                }
            }
        }

        if matches!(clean_scope, "all" | "inbox") && hits.len() < cap {
            let mut istmt = self
                .conn
                .prepare(
                    "SELECT doc_id, title, content FROM inbox_staging ORDER BY created_at DESC",
                )
                .map_err(|e| e.to_string())?;
            let irows: Vec<(String, String, String)> = istmt
                .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))
                .map_err(|e| e.to_string())?
                .collect::<Result<Vec<_>, _>>()
                .map_err(|e| e.to_string())?;
            for (did, ititle, icontent) in irows {
                if hits.len() >= cap {
                    break;
                }
                if ititle.to_lowercase().contains(&needle)
                    || icontent.to_lowercase().contains(&needle)
                {
                    hits.push(json!({
                        "kind": "inbox",
                        "id": did,
                        "doc_id": did,
                        "board_id": Value::Null,
                        "node_id": Value::Null,
                        "title": ititle,
                        "badge": "资料库",
                        "route": "/inbox",
                        "snippet": slice_chars(&icontent.replace('\n', " "), 160),
                    }));
                }
            }
            if hits.len() < cap {
                let mut rstmt = self
                    .conn
                    .prepare(
                        "SELECT doc_id, board_id, title, content
                         FROM references_staging
                         WHERE content != ''
                         ORDER BY created_at DESC",
                    )
                    .map_err(|e| e.to_string())?;
                let rrows: Vec<(String, String, String, String)> = rstmt
                    .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)))
                    .map_err(|e| e.to_string())?
                    .collect::<Result<Vec<_>, _>>()
                    .map_err(|e| e.to_string())?;
                let mut seen_docs: HashSet<String> = hits
                    .iter()
                    .filter_map(|h| h.get("doc_id").and_then(Value::as_str).map(str::to_owned))
                    .collect();
                for (did, bid, rtitle, rcontent) in rrows {
                    if hits.len() >= cap {
                        break;
                    }
                    if !seen_docs.contains(&did)
                        && (rtitle.to_lowercase().contains(&needle)
                            || rcontent.to_lowercase().contains(&needle))
                    {
                        seen_docs.insert(did.clone());
                        hits.push(json!({
                            "kind": "inbox",
                            "id": did,
                            "doc_id": did,
                            "board_id": bid,
                            "node_id": Value::Null,
                            "title": rtitle,
                            "badge": "参考文献",
                            "route": format!("/write?board={bid}"),
                            "snippet": slice_chars(&rcontent.replace('\n', " "), 160),
                        }));
                    }
                }
            }
        }

        Ok(json!({
            "ok": true,
            "mode": "lite",
            "query": clean_q,
            "hits": hits,
        }))
    }

    pub fn import_board(
        &mut self,
        filename: Option<&str>,
        fmt: Option<&str>,
        content_text: Option<&str>,
        content_base64: Option<&str>,
        persist: bool,
    ) -> Result<Value, String> {
        let imported = import_board_payload(filename, fmt, content_text, content_base64)
            .map_err(|e| e.to_string())?;
        if !persist {
            return serde_json::to_value(&imported).map_err(|e| e.to_string());
        }
        let metrics = json!({ "import_format": imported.source_format.as_str() });
        let saved = self.save_board(
            None,
            Some(&imported.title),
            Some(&imported.body),
            imported.mood.as_deref(),
            imported.energy.as_deref(),
            None,
            Some(&imported.graph),
            Some(&metrics),
        )?;
        Ok(json!({
            "ok": true,
            "mode": "lite",
            "source_format": imported.source_format.as_str(),
            "suggest_ai_extract": imported.suggest_ai_extract,
            "warnings": imported.warnings,
            "board": saved["board"],
            "graph": saved["graph"],
            "checkpoint_id": saved["checkpoint_id"],
            "boards": self.list_boards()?,
        }))
    }

    pub fn export_board(
        &self,
        board_id: &str,
        fmt_str: &str,
        include_candidates: bool,
        direction_str: &str,
        svg_theme_str: &str,
    ) -> Result<(Vec<u8>, &'static str, String), String> {
        let Some(found) = self.get_board(board_id)? else {
            return Err(format!("思考画板不存在：{board_id}"));
        };
        let fmt = ExportFormat::from_str(fmt_str).map_err(|e| e.to_string())?;
        let direction = MermaidDirection::from_str(direction_str).unwrap_or_default();
        let svg_theme = SvgThemeMode::from_str(svg_theme_str).unwrap_or_default();
        let board = &found["board"];
        let title = board
            .get("title")
            .and_then(Value::as_str)
            .unwrap_or("思考画板");
        let body = board.get("body").and_then(Value::as_str).unwrap_or("");
        let mood = board.get("mood").and_then(Value::as_str);
        let energy = board.get("energy").and_then(Value::as_str);
        let refs_slice = found.get("references").and_then(Value::as_array);

        let mut opts = ExportOptions::new(fmt, title, body, &found["graph"]);
        opts.board_id = Some(board_id);
        opts.mood = mood;
        opts.energy = energy;
        opts.include_candidates = include_candidates;
        opts.direction = direction;
        opts.svg_theme = svg_theme;
        if let Some(arr) = refs_slice {
            opts.references = Some(arr.as_slice());
        }
        export_board_payload(&opts).map_err(|e| e.to_string())
    }

    pub fn capture_board_svg(
        &self,
        board_id: &str,
        include_candidates: bool,
        layout_mode: &str,
        theme: &str,
    ) -> Result<Value, String> {
        let Some(found) = self.get_board(board_id)? else {
            return Err(format!("思考画板不存在：{board_id}"));
        };
        let title = found["board"]
            .get("title")
            .and_then(Value::as_str)
            .unwrap_or("思考画板");
        let horizontal = layout_mode.eq_ignore_ascii_case("horizontal");
        let svg_theme = if theme.eq_ignore_ascii_case("dark") {
            SvgThemeMode::Dark
        } else {
            SvgThemeMode::Light
        };
        let (svg_markup, width, height) = render_board_svg(
            title,
            &found["graph"],
            include_candidates,
            horizontal,
            svg_theme,
            found["references"].as_array().map(Vec::as_slice),
        );
        Ok(json!({
            "ok": true,
            "mode": "lite",
            "target": "board",
            "board_id": board_id,
            "format": "svg",
            "mime_type": "image/svg+xml",
            "width": width,
            "height": height,
            "bytes": svg_markup.len(),
            "route": format!("/write?board={board_id}"),
            "theme": if svg_theme == SvgThemeMode::Dark { "dark" } else { "light" },
            "window_state": Value::Null,
            "captured_at": now_iso(),
            "image_base64": Value::Null,
            "svg": svg_markup,
        }))
    }

    pub fn triage_diagnostic(
        &mut self,
        raw_text: &str,
        board_id: Option<&str>,
        title: Option<&str>,
        parent_node_id: Option<&str>,
        persist: bool,
        workspace_root: Option<&str>,
    ) -> Result<Value, String> {
        static ANCHOR_RE: OnceLock<Regex> = OnceLock::new();
        let text = raw_text.trim();
        if text.is_empty() {
            return Err("待拆解的排障日志或 diff 不能为空".to_string());
        }
        let anchor_re = ANCHOR_RE.get_or_init(|| {
            Regex::new(
                r"([A-Za-z0-9_./-]+\.(?:py|ts|tsx|js|jsx|go|rs|java|sql|json|toml|md)):(\d+)",
            )
            .expect("valid")
        });
        let digest = &hex::encode(Sha256::digest(text.as_bytes()))[..6];
        let root_id = format!("diag_{digest}_root");
        let headline = slice_chars(
            text.lines()
                .map(str::trim)
                .find(|l| !l.is_empty())
                .unwrap_or("异常诊断"),
            120,
        );
        let mut anchors = Vec::new();
        for caps in anchor_re.captures_iter(text).take(6) {
            let p = caps.get(1).map_or("", |m| m.as_str());
            let ln = caps.get(2).and_then(|m| m.as_str().parse::<i64>().ok());
            anchors.push(json!({
                "path": p,
                "line": ln,
                "canonical": match ln {
                    Some(l) => format!("{p}:{l}"),
                    None => p.to_string(),
                }
            }));
        }
        let mut ops = vec![json!({
            "op": "upsert_node",
            "id": root_id,
            "kind": "issue",
            "tag": "异常诊断",
            "dev_status": "open",
            "label": headline,
            "parent_id": parent_node_id,
        })];
        for (idx, anc) in anchors.iter().take(3).enumerate() {
            let can = anc.get("canonical").and_then(Value::as_str).unwrap_or("");
            ops.push(json!({
                "op": "upsert_node",
                "id": format!("diag_{digest}_f{idx}"),
                "kind": "fact",
                "tag": "定位锚点",
                "dev_status": "located",
                "label": format!("源码定位：{can}"),
                "parent_id": root_id,
                "note": can,
            }));
        }

        if !persist {
            let (graph, applied) = apply_lite_graph_ops_batch(None, &ops);
            return Ok(json!({
                "ok": true,
                "mode": "lite",
                "persisted": false,
                "diagnostic_kind": "generic_log",
                "summary_title": format!("排障：{headline}"),
                "root_node_id": root_id,
                "anchors": anchors,
                "applied_ops": applied,
                "ops": ops,
                "graph": graph,
            }));
        }

        let resolved_title = title
            .filter(|s| !s.trim().is_empty())
            .map(str::to_string)
            .unwrap_or_else(|| format!("排障：{}", slice_chars(&headline, 64)));
        let pushed = self.push_cards(
            board_id,
            Some(&resolved_title),
            None,
            workspace_root,
            &ops,
            false,
        )?;
        Ok(json!({
            "ok": true,
            "mode": "lite",
            "persisted": true,
            "created": pushed["created"],
            "diagnostic_kind": "generic_log",
            "summary_title": resolved_title,
            "root_node_id": root_id,
            "anchors": anchors,
            "applied_ops": pushed["applied_ops"],
            "ops": ops,
            "board": pushed["board"],
            "boards": pushed["boards"],
            "checkpoint_id": pushed["checkpoint_id"],
            "graph": pushed["graph"],
        }))
    }

    pub fn export_board_envelope(
        &self,
        board_id: &str,
        fmt_str: &str,
        include_candidates: bool,
        direction_str: &str,
        svg_theme_str: &str,
    ) -> Result<Value, String> {
        let (data, mime, filename) = self.export_board(
            board_id,
            fmt_str,
            include_candidates,
            direction_str,
            svg_theme_str,
        )?;
        let fmt = ExportFormat::from_str(fmt_str).map_err(|e| e.to_string())?;
        let content_text = if fmt == ExportFormat::Xmind {
            Value::Null
        } else {
            Value::String(String::from_utf8_lossy(&data).into_owned())
        };
        Ok(json!({
            "ok": true,
            "mode": "lite",
            "board_id": board_id,
            "format": fmt.as_str(),
            "filename": filename,
            "mime_type": mime,
            "content_base64": BASE64_STD.encode(&data),
            "content_text": content_text,
        }))
    }

    pub fn attach_reference_args(&mut self, args: &Map<String, Value>) -> Result<Value, String> {
        let board_id = args
            .get("board_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty());
        let board_title = args
            .get("board_title")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty());
        let file_path = args
            .get("file_path")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty());
        let title = args
            .get("title")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty());
        let content = args.get("content").and_then(Value::as_str);
        let filename = args
            .get("filename")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty());
        let content_base64 = args
            .get("content_base64")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty());
        let kb_mode = args
            .get("kb_mode")
            .and_then(Value::as_str)
            .map(str::trim)
            .unwrap_or("sidecar");
        let source_path = args
            .get("source_path")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty());
        let node_id = args
            .get("node_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty());
        let parent_node_id = args
            .get("parent_node_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty());
        let create_source_node = args
            .get("create_source_node")
            .and_then(Value::as_bool)
            .unwrap_or(true);
        let anchor_quote = args
            .get("anchor_quote")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty());
        let anchor_start = args.get("anchor_start").and_then(Value::as_i64);
        let anchor_end = args.get("anchor_end").and_then(Value::as_i64);

        self.attach_reference(
            board_id,
            board_title,
            file_path,
            title,
            content,
            filename,
            content_base64,
            kb_mode,
            source_path,
            node_id,
            parent_node_id,
            create_source_node,
            anchor_quote,
            anchor_start,
            anchor_end,
        )
    }

    #[allow(clippy::too_many_arguments)]
    pub fn attach_reference(
        &mut self,
        board_id: Option<&str>,
        board_title: Option<&str>,
        file_path: Option<&str>,
        title: Option<&str>,
        content: Option<&str>,
        filename: Option<&str>,
        content_base64: Option<&str>,
        kb_mode: &str,
        source_path: Option<&str>,
        node_id: Option<&str>,
        parent_node_id: Option<&str>,
        create_source_node: bool,
        anchor_quote: Option<&str>,
        mut anchor_start: Option<i64>,
        mut anchor_end: Option<i64>,
    ) -> Result<Value, String> {
        let clean_kb_mode = match kb_mode {
            "sidecar" | "context" | "off" => kb_mode,
            _ => "sidecar",
        };

        let mut clean_filename = filename
            .and_then(|f| Path::new(f).file_name())
            .and_then(|s| s.to_str())
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned);
        let mut clean_source_path = source_path
            .and_then(pensieve_ingest::normalize_safe_source_path)
            .map(|s| slice_chars(&s, 512));
        let mut file_stem_fallback: Option<String> = None;

        let mut raw_file_bytes: Option<Vec<u8>> = None;
        if let Some(raw_fp) = file_path {
            let expanded = expand_tilde_path(raw_fp);
            if !expanded.is_file() {
                return Err(format!("未找到本地文献文件：{}", expanded.display()));
            }
            let bytes = read_bounded_reference_file(&expanded)?;
            let fname_opt = expanded
                .file_name()
                .and_then(|s| s.to_str())
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_owned);
            file_stem_fallback = expanded
                .file_stem()
                .and_then(|s| s.to_str())
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_owned);
            if clean_filename.is_none() {
                clean_filename.clone_from(&fname_opt);
            }
            if source_path.is_none() && clean_source_path.is_none() {
                clean_source_path =
                    pensieve_ingest::normalize_safe_source_path(&expanded.to_string_lossy())
                        .or_else(|| {
                            fname_opt
                                .as_deref()
                                .and_then(pensieve_ingest::normalize_safe_source_path)
                        })
                        .map(|s| slice_chars(&s, 512));
            }
            raw_file_bytes = Some(bytes);
        }

        let mut resolved_text = content.unwrap_or("").trim().to_owned();
        let mut resolved_b64: Option<String> = None;
        let mut warnings: Vec<String> = Vec::new();

        if resolved_text.is_empty() {
            let candidate_bytes = if let Some(bytes) = raw_file_bytes {
                Some(bytes)
            } else if let Some(b64) = content_base64 {
                let trimmed_b64 = b64.trim();
                if trimmed_b64.is_empty() {
                    return Err("上传的文献内容为空".to_owned());
                }
                if trimmed_b64.len() > MAX_UPLOAD_BASE64_LEN {
                    return Err("文献体积超过 20 MiB 上限".to_owned());
                }
                let decoded = BASE64_STD
                    .decode(trimmed_b64)
                    .map_err(|_| "content_base64 不是有效的 Base64 数据".to_owned())?;
                if decoded.is_empty() {
                    return Err("上传的文献内容为空".to_owned());
                }
                if decoded.len() > pensieve_ingest::MAX_UPLOAD {
                    return Err("文献体积超过 20 MiB 上限".to_owned());
                }
                Some(decoded)
            } else {
                None
            };

            if let Some(bytes) = candidate_bytes {
                let lower_ext = clean_filename
                    .as_deref()
                    .and_then(|n| Path::new(n).extension())
                    .and_then(|s| s.to_str())
                    .map(|s| format!(".{}", s.to_ascii_lowercase()))
                    .unwrap_or_default();

                if matches!(
                    lower_ext.as_str(),
                    ".csv" | ".tsv" | ".xlsx" | ".docx" | ".pdf"
                ) {
                    let fname = clean_filename.as_deref().unwrap_or("document.txt");
                    let extracted = pensieve_ingest::parse_document_by_filename(fname, &bytes)
                        .map_err(|err| err.to_string())?;
                    if extracted.content.trim().is_empty() {
                        return Err("文件中没有可提取的文字".to_owned());
                    }
                    resolved_text = extracted.content;
                    warnings = extracted.warnings;
                } else if matches!(
                    lower_ext.as_str(),
                    ".md" | ".markdown" | ".txt" | ".tex" | ".rst" | ".json"
                ) {
                    let decoded = std::str::from_utf8(&bytes)
                        .map_err(|_| "文本文件不是有效的 UTF-8 编码".to_owned())?;
                    let without_bom = decoded.strip_prefix('\u{feff}').unwrap_or(decoded);
                    if without_bom.contains('\0') || without_bom.trim().is_empty() {
                        return Err("文本文件为空或包含二进制控制字符".to_owned());
                    }
                    resolved_text = without_bom.trim().to_owned();
                } else {
                    if clean_filename.is_none() {
                        return Err(
                            "二进制文献必须提供带扩展名的 filename（如 paper.pdf）".to_owned()
                        );
                    }
                    resolved_b64 = Some(BASE64_STD.encode(&bytes));
                    warnings.push("当前桌面端未运行，二进制文献已安全暂存至离线副库，将在下次桌面端启动时自动沙箱解析并补齐原文分块。".to_owned());
                }
            }
        }

        if resolved_text.is_empty() && resolved_b64.is_none() {
            return Err(
                "请提供文献正文 content 或二进制文件（file_path / content_base64）".to_owned(),
            );
        }
        let text_char_count = resolved_text.chars().count();
        if text_char_count > pensieve_ingest::MAX_CONTENT {
            return Err(format!(
                "文献文本超过 {} 字符上限（当前 {text_char_count} 字符），请拆分后挂载",
                pensieve_ingest::MAX_CONTENT
            ));
        }

        let derived_title = slice_chars(
            title
                .or(file_stem_fallback.as_deref())
                .or_else(|| {
                    clean_filename
                        .as_deref()
                        .and_then(|n| Path::new(n).file_stem())
                        .and_then(|s| s.to_str())
                        .filter(|s| !s.trim().is_empty())
                })
                .unwrap_or("参考文献"),
            300,
        );

        let digest_source = if !resolved_text.is_empty() {
            resolved_text.as_bytes()
        } else {
            resolved_b64.as_deref().unwrap_or("").as_bytes()
        };
        let doc_hash = hex::encode(Sha256::digest(digest_source));
        let doc_id = format!("litedoc-{}", &doc_hash[..12]);

        let existing = match board_id {
            Some(bid) => self.get_board(bid)?,
            None => None,
        };
        let created_board = existing.is_none();
        let mut working_graph = existing
            .as_ref()
            .and_then(|e| e.get("graph"))
            .cloned()
            .unwrap_or_else(|| json!({ "nodes": [], "edges": [] }));

        let clean_parent = parent_node_id.map(|p| slice_chars(p, MAX_NODE_ID_CHARS));
        let clean_node = node_id.map(|n| slice_chars(n, MAX_NODE_ID_CHARS));
        let clean_quote = anchor_quote.map(|q| slice_chars(q, 600));

        let mut ops = Vec::new();
        let (target_node_id, role) = if create_source_node {
            let seed = format!(
                "{doc_id}:{}:{}:{}",
                clean_parent.as_deref().unwrap_or("root"),
                anchor_start.map_or_else(String::new, |v| v.to_string()),
                clean_quote.as_deref().unwrap_or("")
            );
            let nid = clean_node.unwrap_or_else(|| {
                let h = hex::encode(Sha256::digest(seed.as_bytes()));
                format!("src_{}", &h[..8])
            });
            let label = match clean_quote.as_deref() {
                Some(q) => format!("摘录：{}", slice_chars(q, 22)),
                None => slice_chars(&derived_title, 42),
            };
            let summary_note = if !resolved_text.is_empty() {
                slice_chars(&resolved_text, 220).replace('\n', " ")
            } else {
                format!(
                    "待桌面端解析二进制文献：{}",
                    clean_filename.as_deref().unwrap_or(&derived_title)
                )
            };
            let mut node_op = Map::new();
            node_op.insert("op".to_owned(), Value::String("upsert_node".to_owned()));
            node_op.insert("id".to_owned(), Value::String(nid.clone()));
            node_op.insert("kind".to_owned(), Value::String("source".to_owned()));
            node_op.insert("label".to_owned(), Value::String(label));
            node_op.insert(
                "parent_id".to_owned(),
                clean_parent
                    .as_ref()
                    .map_or(Value::Null, |p| Value::String(p.clone())),
            );
            node_op.insert("origin".to_owned(), Value::String("reference".to_owned()));
            node_op.insert("stage".to_owned(), Value::String("committed".to_owned()));
            node_op.insert("ref_doc_ids".to_owned(), json!([doc_id]));
            node_op.insert("note".to_owned(), Value::String(summary_note));

            if !resolved_text.is_empty() {
                if let Some(ref q) = clean_quote {
                    if let Some(byte_pos) = resolved_text.find(q.as_str()) {
                        let cp_start =
                            i64::try_from(resolved_text[..byte_pos].chars().count()).unwrap_or(0);
                        let cp_end = cp_start + i64::try_from(q.chars().count()).unwrap_or(0);
                        anchor_start = Some(cp_start);
                        anchor_end = Some(cp_end);
                        node_op.insert(
                            "evidence".to_owned(),
                            json!({
                                "start": cp_start,
                                "end": cp_end,
                                "quote": q,
                                "source_type": "inbox_doc",
                                "source_id": doc_id,
                            }),
                        );
                    }
                }
            }
            ops.push(Value::Object(node_op));
            if let Some(ref pid) = clean_parent {
                ops.push(json!({
                    "op": "upsert_edge",
                    "id": format!("e_{pid}_{nid}"),
                    "from": pid,
                    "to": nid,
                    "relation": "参考文献",
                    "edge_kind": "tree",
                }));
            }
            let (next_g, _) = apply_lite_graph_ops_batch(Some(&working_graph), &ops);
            working_graph = next_g;
            (nid, "source_node")
        } else {
            let Some(nid) = clean_node else {
                return Err("create_source_node=false 时必须指定已存在的 node_id".to_owned());
            };
            let mut matched = false;
            if let Some(nodes_arr) = working_graph.get_mut("nodes").and_then(Value::as_array_mut) {
                for nd in nodes_arr {
                    if nd.get("id").and_then(Value::as_str) == Some(nid.as_str()) {
                        let mut refs: Vec<Value> = nd
                            .get("ref_doc_ids")
                            .and_then(Value::as_array)
                            .cloned()
                            .unwrap_or_default();
                        if !refs.iter().any(|x| x.as_str() == Some(doc_id.as_str())) {
                            refs.push(Value::String(doc_id.clone()));
                        }
                        if let Some(obj) = nd.as_object_mut() {
                            obj.insert("ref_doc_ids".to_owned(), Value::Array(refs));
                        }
                        matched = true;
                        break;
                    }
                }
            }
            if !matched {
                return Err(format!("目标节点 {nid} 不存在于当前思考画板"));
            }
            (nid, "attached_ref")
        };

        let target_bid = existing
            .as_ref()
            .and_then(|e| e.get("board"))
            .and_then(|b| b.get("board_id"))
            .and_then(Value::as_str)
            .or(board_id);
        let save_title = if created_board {
            Some(slice_chars(board_title.unwrap_or(&derived_title), 120))
        } else {
            board_title.map(|t| slice_chars(t, 120))
        };
        let metrics = json!({
            "source": "agent_attach_reference",
            "doc_id": doc_id,
        });
        let saved = self.save_board(
            target_bid,
            save_title.as_deref(),
            None,
            None,
            None,
            None,
            Some(&working_graph),
            Some(&metrics),
        )?;

        let final_board_id = saved["board"]["board_id"].as_str().unwrap_or("").to_owned();
        let ref_id = format!("literef-{}", &Uuid::new_v4().simple().to_string()[..12]);
        let ts = now_iso();
        let (stored_start, stored_end) = match (anchor_start, anchor_end) {
            (Some(s), Some(e)) => (Some(s), Some(e)),
            _ => (None, None),
        };

        self.conn
            .execute(
                "INSERT INTO references_staging(
                   ref_id, doc_id, board_id, node_id, role, title,
                   content, filename, content_base64, kb_mode, source_path,
                   anchor_quote, anchor_start, anchor_end, created_at
                 ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15)",
                params![
                    ref_id,
                    doc_id,
                    final_board_id,
                    target_node_id,
                    role,
                    derived_title,
                    resolved_text,
                    clean_filename,
                    resolved_b64,
                    clean_kb_mode,
                    clean_source_path,
                    clean_quote,
                    stored_start,
                    stored_end,
                    ts
                ],
            )
            .map_err(|e| e.to_string())?;

        register_lite_store_path(&self.db_path, None);
        let chunks_preview = preview_lite_chunks(&resolved_text, 20);
        let summary_text = slice_chars(&resolved_text, 240);

        Ok(json!({
            "ok": true,
            "mode": "lite",
            "created_board": created_board,
            "board": saved["board"],
            "checkpoint_id": saved["checkpoint_id"],
            "doc_id": doc_id,
            "source_node_id": target_node_id,
            "graph": saved["graph"],
            "ops": ops,
            "reference": {
                "bind_id": ref_id,
                "diary_id": final_board_id,
                "node_id": target_node_id,
                "doc_id": doc_id,
                "role": role,
                "title": derived_title,
                "chars": text_char_count,
                "chunk_count": chunks_preview.len(),
                "summary_text": summary_text,
                "outline": [],
                "anchor_quote": clean_quote,
                "anchor_start": stored_start,
                "anchor_end": stored_end,
                "created_at": ts,
            },
            "chunks_preview": chunks_preview,
            "warnings": warnings,
        }))
    }
}

fn expand_tilde_path(raw: &str) -> PathBuf {
    if raw == "~" {
        return home_dir().unwrap_or_else(|| PathBuf::from(raw));
    }
    if let Some(rest) = raw.strip_prefix("~/").or_else(|| raw.strip_prefix("~\\")) {
        if let Some(home) = home_dir() {
            return home.join(rest);
        }
    }
    PathBuf::from(raw)
}

fn read_bounded_reference_file(path: &Path) -> Result<Vec<u8>, String> {
    use std::io::Read as _;
    let meta = fs::metadata(path).map_err(|e| format!("无法读取文献文件状态：{e}"))?;
    let file_name = path.file_name().and_then(|s| s.to_str()).unwrap_or("file");
    if meta.len() == 0 {
        return Err(format!("文献文件为空：{file_name}"));
    }
    if meta.len() > pensieve_ingest::MAX_UPLOAD as u64 {
        return Err(format!("文献文件超过 20 MiB 上限：{file_name}"));
    }
    let file = fs::File::open(path).map_err(|e| format!("读取文献文件失败：{e}"))?;
    let cap = usize::try_from(meta.len())
        .unwrap_or(0)
        .min(pensieve_ingest::MAX_UPLOAD);
    let mut bytes = Vec::with_capacity(cap);
    file.take(pensieve_ingest::MAX_UPLOAD as u64 + 1)
        .read_to_end(&mut bytes)
        .map_err(|e| format!("读取文献文件失败：{e}"))?;
    if bytes.is_empty() {
        return Err(format!("文献文件为空：{file_name}"));
    }
    if bytes.len() > pensieve_ingest::MAX_UPLOAD {
        return Err(format!("文献文件超过 20 MiB 上限：{file_name}"));
    }
    Ok(bytes)
}

pub fn hydrate_attach_reference_for_live(args: &Map<String, Value>) -> Result<Value, String> {
    let mut hydrated = args.clone();
    if let Some(content_str) = hydrated.get("content").and_then(Value::as_str) {
        if content_str.chars().count() > pensieve_ingest::MAX_CONTENT {
            return Err(format!(
                "文献文本超过 {} 字符上限，请拆分后挂载",
                pensieve_ingest::MAX_CONTENT
            ));
        }
    }
    let Some(raw_fp) = hydrated
        .remove("file_path")
        .and_then(|v| v.as_str().map(str::to_owned))
        .filter(|s| !s.trim().is_empty())
    else {
        return Ok(Value::Object(hydrated));
    };

    let expanded = expand_tilde_path(raw_fp.trim());
    if !expanded.is_file() {
        return Err(format!("未找到本地文献文件：{}", expanded.display()));
    }
    let raw_bytes = read_bounded_reference_file(&expanded)?;
    if let Some(fname) = expanded.file_name().and_then(|s| s.to_str()) {
        hydrated
            .entry("filename".to_owned())
            .or_insert_with(|| Value::String(fname.to_owned()));
        hydrated
            .entry("source_path".to_owned())
            .or_insert_with(|| Value::String(fname.to_owned()));
    }
    let has_title = hydrated
        .get("title")
        .and_then(Value::as_str)
        .is_some_and(|t| !t.trim().is_empty());
    if !has_title {
        if let Some(stem) = expanded.file_stem().and_then(|s| s.to_str()) {
            hydrated.insert("title".to_owned(), Value::String(stem.to_owned()));
        }
    }
    let lower_ext = expanded
        .extension()
        .and_then(|s| s.to_str())
        .map(|s| format!(".{}", s.to_ascii_lowercase()))
        .unwrap_or_default();
    let has_content = hydrated
        .get("content")
        .and_then(Value::as_str)
        .is_some_and(|s| !s.is_empty());
    let has_b64 = hydrated
        .get("content_base64")
        .and_then(Value::as_str)
        .is_some_and(|s| !s.is_empty());
    if matches!(
        lower_ext.as_str(),
        ".md" | ".markdown" | ".txt" | ".tex" | ".rst" | ".json"
    ) && !has_content
    {
        let decoded = std::str::from_utf8(&raw_bytes)
            .map_err(|_| "文本文件不是有效的 UTF-8 编码".to_owned())?;
        let without_bom = decoded.strip_prefix('\u{feff}').unwrap_or(decoded);
        if without_bom.contains('\0') || without_bom.trim().is_empty() {
            return Err("文本文件为空或包含二进制控制字符".to_owned());
        }
        hydrated.insert("content".to_owned(), Value::String(without_bom.to_owned()));
    } else if !has_content && !has_b64 {
        hydrated.insert(
            "content_base64".to_owned(),
            Value::String(BASE64_STD.encode(&raw_bytes)),
        );
    }
    Ok(Value::Object(hydrated))
}

fn preview_lite_chunks(content: &str, max_chunks: usize) -> Vec<Value> {
    if content.trim().is_empty() {
        return Vec::new();
    }
    let chars: Vec<char> = content.chars().collect();
    let step = 300usize;
    let window = 360usize;
    let mut pos = 0usize;
    let mut idx = 0usize;
    let mut chunks = Vec::new();

    while pos < chars.len() && chunks.len() < max_chunks {
        let end = (pos + window).min(chars.len());
        let mut s = pos;
        let mut e = end;
        while s < e && chars[s].is_whitespace() {
            s += 1;
        }
        while e > s && chars[e - 1].is_whitespace() {
            e -= 1;
        }
        if s < e {
            let preview_end = (s + 160).min(e);
            let preview: String = chars[s..preview_end].iter().collect();
            chunks.push(json!({
                "chunk_id": format!("litechunk-{idx}"),
                "chunk_index": idx,
                "heading": "",
                "char_start": s,
                "char_end": e,
                "preview": preview,
            }));
            idx += 1;
        }
        if end >= chars.len() {
            break;
        }
        pos += step;
    }
    chunks
}
