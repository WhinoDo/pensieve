//! Full-backup versioned table catalogs (`v2..=19`), SHA-256 checksum serializer,
//! legacy column default tables, and checkpoint topological ordering.

use std::collections::BTreeSet;

use pensieve_domain::sha256_hex;
use serde_json::{json, Map, Value};

use crate::error::StorageResult;

/// Current full-backup schema version (`19`, corresponding to migration `29`/`30`).
pub const BACKUP_VERSION: i64 = 19;

pub const BACKUP_FORMAT: &str = "pensieve-personal-backup";

pub const RUNTIME_SYNC_TABLES: &[&str] = &[
    "sync_snapshot_items",
    "sync_snapshot_preimages",
    "sync_snapshots",
    "sync_read_keys",
    "sync_log_accounting",
    "sync_gc_candidates",
    "sync_detail_refs",
    "sync_runtime_state",
    "sync_detail_expectations",
    "sync_stage_entity_registry",
    "sync_stage_projection",
    "sync_stage_entity_details",
    "sync_stage_entity_sources",
    "sync_stage_detail_refs",
    "sync_stage_detail_expectations",
    "sync_stage_date_generations",
];

pub const DERIVED_CACHE_TABLES: &[&str] = &[
    "knowledge_chunk_embeddings",
    "memory_cascade_vectors",
    "memory_cascade_fts",
    "memory_cascade_units",
];

pub const DERIVED_CACHE_SHADOW_TABLES: &[&str] = &[
    "memory_cascade_fts_data",
    "memory_cascade_fts_idx",
    "memory_cascade_fts_content",
    "memory_cascade_fts_docsize",
    "memory_cascade_fts_config",
];

pub const SYSTEM_EXCLUDED_TABLES: &[&str] = &["sessions", "agent_tokens", "schema_migrations"];

/// Backup `v2` persistent table list (`14` personal tables + legacy `records`).
pub const V2_TABLES: &[&str] = &[
    "diaries",
    "diary_drafts",
    "diary_revisions",
    "revision_spans",
    "candidates",
    "dataset_items",
    "questions_v2",
    "answers_v2",
    "review_events",
    "jobs",
    "memory_links",
    "memory_index",
    "dataset_exports",
    "generation_runs",
    "records",
];

/// Canonical parent-first backup `v19` persistent business table list (`46` tables).
pub const V19_TABLES: &[&str] = &[
    "diaries",
    "diary_drafts",
    "diary_revisions",
    "revision_spans",
    "source_segments",
    "revision_segments",
    "processing_runs",
    "candidates",
    "dataset_items",
    "questions_v2",
    "answers_v2",
    "review_events",
    "jobs",
    "model_calls",
    "memory_links",
    "memory_index",
    "dataset_exports",
    "generation_runs",
    "records",
    "judgment_case_versions",
    "judgment_dependencies",
    "dataset_split_assignments",
    "judgment_answers",
    "sync_metadata",
    "sync_entity_registry",
    "sync_client_entity_ids",
    "sync_date_generations",
    "sync_projection",
    "sync_changes",
    "sync_operation_receipts",
    "sync_entity_details",
    "sync_entity_sources",
    "import_batches",
    "inbox_documents",
    "thought_checkpoints",
    "personal_profiles",
    "knowledge_document_meta",
    "diary_states",
    "knowledge_document_chunks",
    "thinking_node_references",
    "thinking_routing_cases",
    "thinking_boards",
    "lite_sync_ledger",
    "lite_sync_doc_map",
    "lite_sync_unresolved_refs",
    "lite_sync_conflicts",
];

pub const V3_TABLES: &[&str] = V19_TABLES.split_at(19).0;
pub const V4_TABLES: &[&str] = V19_TABLES.split_at(22).0;
pub const V5_TABLES: &[&str] = V19_TABLES.split_at(23).0;
pub const V6_TABLES: &[&str] = V19_TABLES.split_at(30).0;
pub const V7_TABLES: &[&str] = V19_TABLES.split_at(32).0;
pub const V8_TABLES: &[&str] = V7_TABLES;
pub const V9_TABLES: &[&str] = V19_TABLES.split_at(34).0;
pub const V10_TABLES: &[&str] = V19_TABLES.split_at(35).0;
pub const V11_TABLES: &[&str] = V19_TABLES.split_at(37).0;
pub const V12_TABLES: &[&str] = V19_TABLES.split_at(38).0;
pub const V13_TABLES: &[&str] = V19_TABLES.split_at(40).0;
pub const V14_TABLES: &[&str] = V19_TABLES.split_at(41).0;
pub const V15_TABLES: &[&str] = V19_TABLES.split_at(42).0;
pub const V16_TABLES: &[&str] = V15_TABLES;
pub const V17_TABLES: &[&str] = V19_TABLES.split_at(44).0;
pub const V18_TABLES: &[&str] = V19_TABLES.split_at(45).0;
pub const PERSISTENT_SYNC_TABLES_V6: &[&str] = V19_TABLES.split_at(23).1.split_at(7).0;
pub const PERSISTENT_SYNC_TABLES: &[&str] = V19_TABLES.split_at(23).1.split_at(9).0;

const _: () = assert!(V19_TABLES.len() == 46);

const V2_MISSING_JOB_COLUMNS: &[&str] = &[
    "run_id",
    "step",
    "input_hash",
    "recipe_version",
    "result_json",
    "lease_generation",
    "next_attempt_at",
];

/// Returns the authoritative table list for backup format `version` (`2..=19`).
#[must_use]
pub fn tables_for_backup_version(version: i64) -> Option<&'static [&'static str]> {
    match version {
        2 => Some(V2_TABLES),
        3 => Some(V3_TABLES),
        4 => Some(V4_TABLES),
        5 => Some(V5_TABLES),
        6 => Some(V6_TABLES),
        7 => Some(V7_TABLES),
        8 => Some(V8_TABLES),
        9 => Some(V9_TABLES),
        10 => Some(V10_TABLES),
        11 => Some(V11_TABLES),
        12 => Some(V12_TABLES),
        13 => Some(V13_TABLES),
        14 => Some(V14_TABLES),
        15 => Some(V15_TABLES),
        16 => Some(V16_TABLES),
        17 => Some(V17_TABLES),
        18 => Some(V18_TABLES),
        19 => Some(V19_TABLES),
        _ => None,
    }
}

pub(crate) fn known_schema_tables_set() -> BTreeSet<&'static str> {
    let mut set = BTreeSet::new();
    for group in [
        V19_TABLES,
        RUNTIME_SYNC_TABLES,
        DERIVED_CACHE_TABLES,
        DERIVED_CACHE_SHADOW_TABLES,
        SYSTEM_EXCLUDED_TABLES,
    ] {
        set.extend(group.iter().copied());
    }
    set
}

/// Computes SHA-256 checksum matching Python `json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False)`.
pub fn compute_backup_checksum(value: &Value) -> StorageResult<String> {
    let canonical = pensieve_domain::canonical_json(value)?;
    let mut spaced = String::with_capacity(canonical.len() + canonical.len() / 8);
    let mut in_str = false;
    let mut escaped = false;
    for ch in canonical.chars() {
        if in_str {
            spaced.push(ch);
            if escaped {
                escaped = false;
            } else if ch == '\\' {
                escaped = true;
            } else if ch == '"' {
                in_str = false;
            }
        } else {
            match ch {
                '"' => {
                    in_str = true;
                    spaced.push('"');
                }
                ',' => spaced.push_str(", "),
                ':' => spaced.push_str(": "),
                other => spaced.push(other),
            }
        }
    }
    Ok(sha256_hex(spaced.as_bytes()))
}

pub(crate) fn order_checkpoint_rows(rows: &[Value]) -> Vec<Value> {
    if rows.len() <= 1 {
        return rows.to_vec();
    }
    let by_id: BTreeSet<String> = rows
        .iter()
        .filter_map(|r| r.get("ckpt_id").and_then(Value::as_str).map(str::to_owned))
        .collect();
    let mut ordered = Vec::with_capacity(rows.len());
    let mut emitted = BTreeSet::new();
    let mut remaining: Vec<Value> = rows.to_vec();

    while !remaining.is_empty() {
        let mut progressed = Vec::new();
        let mut next_remaining = Vec::new();
        for row in remaining {
            let parent_id = row.get("parent_ckpt_id").and_then(Value::as_str);
            let ready = match parent_id {
                None => true,
                Some(pid) => emitted.contains(pid) || !by_id.contains(pid),
            };
            if ready {
                if let Some(cid) = row.get("ckpt_id").and_then(Value::as_str) {
                    emitted.insert(cid.to_owned());
                }
                progressed.push(row);
            } else {
                next_remaining.push(row);
            }
        }
        if progressed.is_empty() {
            ordered.extend(next_remaining);
            break;
        }
        ordered.extend(progressed);
        remaining = next_remaining;
    }
    ordered
}

pub(crate) fn build_legacy_defaults(
    table: &str,
    version: i64,
    columns: &BTreeSet<String>,
) -> Map<String, Value> {
    let mut defaults = Map::new();
    let mut put = |k: &str, v: Value| {
        if columns.contains(k) {
            defaults.insert(k.to_owned(), v);
        }
    };

    if version == 2 && table == "jobs" {
        for &col in V2_MISSING_JOB_COLUMNS {
            put(
                col,
                if col == "lease_generation" {
                    json!(0)
                } else {
                    Value::Null
                },
            );
        }
    }
    if version < 7 {
        if table == "sync_metadata" {
            put("read_model_version", json!(0));
            put("published_seq", json!(0));
            put("cursor_floor", json!(0));
            put("ready_at", Value::Null);
        } else if table == "sync_entity_registry" {
            put("tombstone_json", Value::Null);
        }
    }
    if version < 8 && table == "diary_drafts" {
        put("accepted_spans_json", Value::Null);
    }
    if version < 11 && table == "thought_checkpoints" {
        put("profile_snapshot", Value::Null);
    }
    if version < 13 {
        if table == "knowledge_document_meta" {
            put("summary_text", json!(""));
            put("outline_json", json!("[]"));
        } else if table == "thought_checkpoints" {
            put("trigger_kind", json!("text_milestone"));
            put("focus_node_id", Value::Null);
        }
    }
    if version < 16 && (table == "thinking_boards" || table == "diary_states") {
        put("archived_at", Value::Null);
    }
    if version < 17 && table == "thought_checkpoints" {
        put("prefix_pinned_rag_json", Value::Null);
    }
    if version < 18 && table == "lite_sync_ledger" {
        put("observed_ckpt_ids_json", json!("[]"));
        put("observed_ref_ids_json", json!("[]"));
        put("suppressed_ckpt_ids_json", json!("[]"));
        put("suppressed_ref_ids_json", json!("[]"));
        put("last_source_version", json!(0));
        put("last_source_digest", json!(""));
        put("last_target_digest", json!(""));
    }
    if version < 19 {
        if table == "thought_checkpoints" {
            put("logical_seq", json!(0));
        } else if table == "lite_sync_ledger" {
            put("last_source_graph_digest", json!(""));
            put("last_target_graph_digest", json!(""));
        }
    }
    defaults
}
