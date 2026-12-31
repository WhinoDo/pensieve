//! Per-board reconciliation helper for [`crate::lite_sync_repo`].

use std::collections::{HashMap, HashSet};

use pensieve_domain::sha256_hex;
use pensieve_thinking::normalize_graph_state;
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};
use uuid::Uuid;

use crate::checkpoints_repo::{
    next_checkpoint_logical_seq_conn, select_latest_active_checkpoint_row_conn,
};
use crate::error::StorageResult;
use crate::lite_sync_conflicts_repo::{upsert_open_conflict_in_tx, UpsertConflictSpec};
use crate::lite_sync_digests::{
    board_content_digest, graph_state_digest, preserve_desktop_ui_fields, rewrite_graph_doc_ids,
};
use crate::lite_sync_reader::{LiteBoardBundle, LiteCheckpointRow};
use crate::profile_kb_repo::find_or_ingest_doc_in_tx;
use crate::reference_repo::{attach_reference_in_tx, AttachReferenceSpec};

#[derive(Default)]
pub(crate) struct LiteMergeCounters {
    pub boards_created: usize,
    pub boards_updated: usize,
    pub checkpoints_imported: usize,
    pub references_imported: usize,
    pub inbox_imported: usize,
    pub ingested_any: bool,
    pub emitted_conflicts: Vec<Value>,
    pub errors: Vec<String>,
}

struct LedgerRow {
    target_board_id: String,
    imported_ckpts: String,
    imported_refs: String,
    observed_ckpts: String,
    observed_refs: String,
    suppressed_ckpts: String,
    suppressed_refs: String,
    last_src_digest: String,
    last_tgt_digest: String,
    last_src_g_digest: String,
    last_tgt_g_digest: String,
    deleted_at: Option<String>,
}

fn parse_id_set(raw: &str) -> HashSet<String> {
    serde_json::from_str::<Vec<String>>(raw)
        .unwrap_or_default()
        .into_iter()
        .filter(|s| !s.trim().is_empty())
        .collect()
}

fn encode_id_set(set: &HashSet<String>) -> String {
    let mut vec: Vec<&String> = set.iter().collect();
    vec.sort();
    serde_json::to_string(&vec).unwrap_or_else(|_| "[]".to_owned())
}

pub(crate) fn merge_single_lite_board_in_tx(
    conn: &Connection,
    store_key: &str,
    b: &LiteBoardBundle,
    doc_map: &mut HashMap<String, String>,
    now: &str,
    counters: &mut LiteMergeCounters,
) -> StorageResult<()> {
    let ledger_opt = conn
        .query_row(
            "SELECT target_board_id, imported_ckpt_ids_json, imported_ref_ids_json,
                    observed_ckpt_ids_json, observed_ref_ids_json,
                    suppressed_ckpt_ids_json, suppressed_ref_ids_json,
                    last_source_digest, last_target_digest,
                    last_source_graph_digest, last_target_graph_digest, deleted_at
             FROM lite_sync_ledger
             WHERE store_key = ?1 AND source_board_id = ?2 LIMIT 1",
            params![store_key, b.board_id],
            |r| {
                Ok(LedgerRow {
                    target_board_id: r.get(0)?,
                    imported_ckpts: r.get(1)?,
                    imported_refs: r.get(2)?,
                    observed_ckpts: r.get(3)?,
                    observed_refs: r.get(4)?,
                    suppressed_ckpts: r.get(5)?,
                    suppressed_refs: r.get(6)?,
                    last_src_digest: r.get(7)?,
                    last_tgt_digest: r.get(8)?,
                    last_src_g_digest: r.get(9)?,
                    last_tgt_g_digest: r.get(10)?,
                    deleted_at: r.get(11)?,
                })
            },
        )
        .optional()?;

    let mut imported_ckpts = HashSet::new();
    let mut imported_refs = HashSet::new();
    let mut observed_ckpts = HashSet::new();
    let mut observed_refs = HashSet::new();
    let mut suppressed_ckpts = HashSet::new();
    let mut suppressed_refs = HashSet::new();
    let mut last_src_digest = String::new();
    let mut last_tgt_digest = String::new();
    let mut last_src_g_digest = String::new();
    let mut last_tgt_g_digest = String::new();

    let target_board_id = if let Some(ref led) = ledger_opt {
        if led.deleted_at.is_some() {
            return Ok(());
        }
        imported_ckpts = parse_id_set(&led.imported_ckpts);
        imported_refs = parse_id_set(&led.imported_refs);
        observed_ckpts = parse_id_set(&led.observed_ckpts);
        observed_refs = parse_id_set(&led.observed_refs);
        suppressed_ckpts = parse_id_set(&led.suppressed_ckpts);
        suppressed_refs = parse_id_set(&led.suppressed_refs);
        last_src_digest.clone_from(&led.last_src_digest);
        last_tgt_digest.clone_from(&led.last_tgt_digest);
        last_src_g_digest.clone_from(&led.last_src_g_digest);
        last_tgt_g_digest.clone_from(&led.last_tgt_g_digest);
        led.target_board_id.clone()
    } else {
        let owned_by_other: Option<i64> = conn
            .query_row(
                "SELECT 1 FROM lite_sync_ledger WHERE target_board_id = ?1 AND store_key <> ?2 LIMIT 1",
                params![b.board_id, store_key],
                |r| r.get(0),
            )
            .optional()?;
        let board_exists: Option<i64> = conn
            .query_row(
                "SELECT 1 FROM thinking_boards WHERE board_id = ?1 LIMIT 1",
                params![b.board_id],
                |r| r.get(0),
            )
            .optional()?;
        if owned_by_other.is_some() || board_exists.is_some() {
            let hex_id = Uuid::new_v4().simple().to_string();
            format!("board-{}", &hex_id[..12])
        } else {
            b.board_id.clone()
        }
    };

    let mut pending_ref_rows = Vec::new();
    for r in &b.refs {
        observed_refs.insert(r.ref_id.clone());
        if imported_refs.contains(&r.ref_id) || suppressed_refs.contains(&r.ref_id) {
            continue;
        }
        let target_doc_opt = if let Some(mapped) = doc_map.get(&r.doc_id) {
            Some(mapped.clone())
        } else if !r.content.trim().is_empty() {
            let mode = if matches!(r.kb_mode.as_str(), "context" | "sidecar" | "off") {
                r.kb_mode.as_str()
            } else {
                "sidecar"
            };
            match find_or_ingest_doc_in_tx(
                conn,
                &r.title,
                &r.content,
                "paste",
                r.source_path.as_deref(),
                Some(mode),
                true,
            ) {
                Ok((ing, added)) => {
                    if added {
                        counters.ingested_any = true;
                    }
                    if let Some(td) = ing.get("doc_id").and_then(Value::as_str) {
                        conn.execute(
                            "INSERT INTO lite_sync_doc_map(store_key, lite_doc_id, target_doc_id, updated_at)
                             VALUES (?1, ?2, ?3, ?4)
                             ON CONFLICT(store_key, lite_doc_id) DO UPDATE SET
                               target_doc_id = excluded.target_doc_id,
                               updated_at = excluded.updated_at",
                            params![store_key, r.doc_id, td, now],
                        )?;
                        doc_map.insert(r.doc_id.clone(), td.to_owned());
                        Some(td.to_owned())
                    } else {
                        counters.errors.push(format!(
                            "lite_ref_ingest_missing_doc_id({}:{}:{})",
                            store_key, b.board_id, r.ref_id
                        ));
                        None
                    }
                }
                Err(err) => {
                    counters.errors.push(format!(
                        "lite_ref_ingest_failed({}:{}:{}): {err}",
                        store_key, b.board_id, r.ref_id
                    ));
                    None
                }
            }
        } else {
            None
        };
        if let Some(tdoc) = target_doc_opt {
            pending_ref_rows.push((r, tdoc));
        }
    }

    let raw_src_tip_graph = b
        .checkpoints
        .last()
        .map(|c| c.graph_json.as_str())
        .unwrap_or(&b.graph_json);
    let parsed_src_tip = match serde_json::from_str::<Value>(raw_src_tip_graph) {
        Ok(v) => v,
        Err(err) => {
            counters.errors.push(format!(
                "lite_board_graph_invalid({}:{}): {err}",
                store_key, b.board_id
            ));
            json!({})
        }
    };
    let rewritten_src_tip = rewrite_graph_doc_ids(conn, &parsed_src_tip, doc_map)?;
    let src_digest =
        board_content_digest(&b.title, &b.body, b.mood.as_deref(), b.energy.as_deref());
    let src_g_digest = graph_state_digest(&rewritten_src_tip);

    let existing_desktop = conn
        .query_row(
            "SELECT title, body, mood, energy FROM thinking_boards WHERE board_id = ?1 LIMIT 1",
            params![target_board_id],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, Option<String>>(2)?,
                    r.get::<_, Option<String>>(3)?,
                ))
            },
        )
        .optional()?;

    let desktop_tip = select_latest_active_checkpoint_row_conn(conn, &target_board_id)?;
    let desktop_graph = desktop_tip
        .as_ref()
        .and_then(|t| serde_json::from_str::<Value>(&t.graph_json).ok())
        .map(|v| normalize_graph_state(&v));

    let desktop_edited = if let Some((ref dt, ref db_body, ref dm, ref de)) = existing_desktop {
        let cur_d_digest = board_content_digest(dt, db_body, dm.as_deref(), de.as_deref());
        let cur_g_digest = desktop_graph
            .as_ref()
            .map_or_else(String::new, graph_state_digest);
        let body_mod = !last_tgt_digest.is_empty() && cur_d_digest != last_tgt_digest;
        let graph_mod = !last_tgt_g_digest.is_empty()
            && !cur_g_digest.is_empty()
            && cur_g_digest != last_tgt_g_digest;
        (body_mod || graph_mod) && !(cur_d_digest == src_digest && cur_g_digest == src_g_digest)
    } else {
        false
    };

    let source_changed = existing_desktop.is_none()
        || src_digest != last_src_digest
        || src_g_digest != last_src_g_digest
        || b.checkpoints
            .iter()
            .any(|c| !imported_ckpts.contains(&c.ckpt_id));

    if !source_changed && pending_ref_rows.is_empty() {
        return Ok(());
    }

    if desktop_edited {
        let (dt, db_body, dm, de) = existing_desktop.unwrap_or_default();
        let cur_d_digest = board_content_digest(&dt, &db_body, dm.as_deref(), de.as_deref());
        let cur_g_digest = desktop_graph
            .as_ref()
            .map_or_else(String::new, graph_state_digest);
        let conflict_ckpt_id = format!(
            "ckpt-lite-{}",
            &sha256_hex(format!("{store_key}:{}:{src_g_digest}", b.board_id).as_bytes())[..12]
        );
        let exists_c: Option<i64> = conn
            .query_row(
                "SELECT 1 FROM thought_checkpoints WHERE ckpt_id = ?1 LIMIT 1",
                params![conflict_ckpt_id],
                |r| r.get(0),
            )
            .optional()?;
        if exists_c.is_none() {
            let lseq = next_checkpoint_logical_seq_conn(conn, &target_board_id, 0)?;
            let g_str = serde_json::to_string(&rewritten_src_tip)?;
            conn.execute(
                "INSERT INTO thought_checkpoints(
                   ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                   diary_body_snapshot, graph_json, pinned_rag_json, prefix_pinned_rag_json,
                   archive_note, metrics_json, profile_snapshot,
                   trigger_kind, focus_node_id, logical_seq, created_at
                 ) VALUES (?1, ?2, ?3, ?4, 'archived', ?5, ?6, '[]', '[]', NULL, ?7, NULL, 'manual', NULL, ?8, ?9)",
                params![
                    conflict_ckpt_id,
                    target_board_id,
                    desktop_tip.as_ref().map(|t| t.ckpt_id.as_str()),
                    format!("lite-conflict-{}", &conflict_ckpt_id[10..16]),
                    b.body,
                    g_str,
                    r#"{"synced_from":"lite_store","conflict_pending":true}"#,
                    lseq,
                    now
                ],
            )?;
            counters.checkpoints_imported += 1;
        }
        let cid = upsert_open_conflict_in_tx(
            conn,
            &UpsertConflictSpec {
                store_key,
                source_board_id: &b.board_id,
                target_board_id: &target_board_id,
                source_title: &b.title,
                source_body: &b.body,
                source_mood: b.mood.as_deref(),
                source_energy: b.energy.as_deref(),
                source_version: b.content_version,
                source_digest: &src_digest,
                source_graph_digest: &src_g_digest,
                source_ckpt_id: Some(&conflict_ckpt_id),
                desktop_ckpt_id: desktop_tip.as_ref().map(|t| t.ckpt_id.as_str()),
                desktop_digest: &cur_d_digest,
                desktop_graph_digest: &cur_g_digest,
                now,
            },
        )?;
        counters.emitted_conflicts.push(json!({
            "conflict_id": cid,
            "store_key": store_key,
            "source_board_id": b.board_id,
            "target_board_id": target_board_id,
            "reason": "both_modified",
        }));
        return Ok(());
    }

    if existing_desktop.is_none() {
        conn.execute(
            "INSERT INTO thinking_boards(
               board_id, title, body, mood, energy, archived_at, created_at, updated_at
             ) VALUES (?1, ?2, ?3, ?4, ?5, NULL, ?6, ?7)",
            params![
                target_board_id,
                b.title,
                b.body,
                b.mood,
                b.energy,
                b.created_at,
                b.updated_at
            ],
        )?;
        counters.boards_created += 1;
    } else if src_digest != last_src_digest {
        conn.execute(
            "UPDATE thinking_boards
             SET title = ?1, body = ?2, mood = ?3, energy = ?4, updated_at = MAX(updated_at, ?5)
             WHERE board_id = ?6",
            params![
                b.title,
                b.body,
                b.mood,
                b.energy,
                b.updated_at,
                target_board_id
            ],
        )?;
        counters.boards_updated += 1;
    }

    let mut parent_tip_id = desktop_tip.as_ref().map(|t| t.ckpt_id.clone());
    let mut latest_applied_graph = desktop_graph;
    let ckpts_to_apply: Vec<LiteCheckpointRow> = if b.checkpoints.is_empty() {
        vec![LiteCheckpointRow {
            ckpt_id: format!(
                "synth-{}",
                &sha256_hex(format!("{store_key}:{}:{src_g_digest}", b.board_id).as_bytes())[..12]
            ),
            body_snapshot: b.body.clone(),
            graph_json: b.graph_json.clone(),
            metrics_json: "{}".to_owned(),
            created_at: b.updated_at.clone(),
        }]
    } else {
        b.checkpoints.clone()
    };

    for lckpt in &ckpts_to_apply {
        observed_ckpts.insert(lckpt.ckpt_id.clone());
        if imported_ckpts.contains(&lckpt.ckpt_id) || suppressed_ckpts.contains(&lckpt.ckpt_id) {
            continue;
        }
        let raw_g = match serde_json::from_str::<Value>(&lckpt.graph_json) {
            Ok(v) => v,
            Err(err) => {
                counters.errors.push(format!(
                    "lite_ckpt_graph_invalid({}:{}:{}): {err}",
                    store_key, b.board_id, lckpt.ckpt_id
                ));
                json!({})
            }
        };
        let rewritten = rewrite_graph_doc_ids(conn, &raw_g, doc_map)?;
        let merged_g = preserve_desktop_ui_fields(&rewritten, latest_applied_graph.as_ref());
        let g_str = serde_json::to_string(&merged_g)?;

        let collision: Option<i64> = conn
            .query_row(
                "SELECT 1 FROM thought_checkpoints WHERE ckpt_id = ?1 LIMIT 1",
                params![lckpt.ckpt_id],
                |r| r.get(0),
            )
            .optional()?;
        let target_ckpt_id = if collision.is_none() {
            lckpt.ckpt_id.clone()
        } else {
            format!(
                "ckpt-ls-{}",
                &sha256_hex(format!("{store_key}:{}", lckpt.ckpt_id).as_bytes())[..12]
            )
        };

        let already_target: Option<i64> = conn
            .query_row(
                "SELECT 1 FROM thought_checkpoints WHERE ckpt_id = ?1 LIMIT 1",
                params![target_ckpt_id],
                |r| r.get(0),
            )
            .optional()?;
        if already_target.is_none() {
            let lseq = next_checkpoint_logical_seq_conn(conn, &target_board_id, 0)?;
            conn.execute(
                "INSERT INTO thought_checkpoints(
                   ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                   diary_body_snapshot, graph_json, pinned_rag_json, prefix_pinned_rag_json,
                   archive_note, metrics_json, profile_snapshot,
                   trigger_kind, focus_node_id, logical_seq, created_at
                 ) VALUES (?1, ?2, ?3, 'main', 'active', ?4, ?5, '[]', '[]', NULL, ?6, NULL, 'manual', NULL, ?7, ?8)",
                params![
                    target_ckpt_id,
                    target_board_id,
                    parent_tip_id,
                    lckpt.body_snapshot,
                    g_str,
                    lckpt.metrics_json,
                    lseq,
                    lckpt.created_at
                ],
            )?;
            counters.checkpoints_imported += 1;
        }
        parent_tip_id = Some(target_ckpt_id);
        latest_applied_graph = Some(merged_g);
        imported_ckpts.insert(lckpt.ckpt_id.clone());
    }

    for (r, tdoc) in pending_ref_rows {
        match attach_reference_in_tx(
            conn,
            &AttachReferenceSpec {
                diary_id: &target_board_id,
                node_id: &r.node_id,
                doc_id: &tdoc,
                role: &r.role,
                anchor_quote: r.anchor_quote.as_deref(),
                anchor_start: r.anchor_start,
                anchor_end: r.anchor_end,
            },
        ) {
            Ok(_) => {
                imported_refs.insert(r.ref_id.clone());
                counters.references_imported += 1;
            }
            Err(err) => {
                counters.errors.push(format!(
                    "lite_ref_attach_failed({}:{}:{}): {err}",
                    store_key, b.board_id, r.ref_id
                ));
            }
        }
    }

    let final_tgt_g_digest = latest_applied_graph
        .as_ref()
        .map_or_else(|| src_g_digest.clone(), graph_state_digest);

    conn.execute(
        "INSERT INTO lite_sync_ledger(
           store_key, source_board_id, target_board_id, last_updated_at,
           imported_ckpt_ids_json, imported_ref_ids_json,
           observed_ckpt_ids_json, observed_ref_ids_json,
           suppressed_ckpt_ids_json, suppressed_ref_ids_json,
           last_source_version, last_source_digest, last_target_digest,
           last_source_graph_digest, last_target_graph_digest,
           deleted_at, updated_at
         ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, NULL, ?16)
         ON CONFLICT(store_key, source_board_id) DO UPDATE SET
           target_board_id = excluded.target_board_id,
           last_updated_at = excluded.last_updated_at,
           imported_ckpt_ids_json = excluded.imported_ckpt_ids_json,
           imported_ref_ids_json = excluded.imported_ref_ids_json,
           observed_ckpt_ids_json = excluded.observed_ckpt_ids_json,
           observed_ref_ids_json = excluded.observed_ref_ids_json,
           last_source_version = excluded.last_source_version,
           last_source_digest = excluded.last_source_digest,
           last_target_digest = excluded.last_target_digest,
           last_source_graph_digest = excluded.last_source_graph_digest,
           last_target_graph_digest = excluded.last_target_graph_digest,
           updated_at = excluded.updated_at",
        params![
            store_key,
            b.board_id,
            target_board_id,
            b.updated_at,
            encode_id_set(&imported_ckpts),
            encode_id_set(&imported_refs),
            encode_id_set(&observed_ckpts),
            encode_id_set(&observed_refs),
            encode_id_set(&suppressed_ckpts),
            encode_id_set(&suppressed_refs),
            b.content_version,
            src_digest,
            src_digest,
            src_g_digest,
            final_tgt_g_digest,
            now
        ],
    )?;
    Ok(())
}
