//! `RadixAttention` immutable `prefix_pinned_rag_json` promotion (`pin_reference_to_checkpoint`)
//! and ancestor [`FrozenCheckpointBlock`] chain loader.

use std::collections::{HashMap, HashSet};

use pensieve_domain::{pin_reference, PinnedReference, RagRelation, UnpinnedRagCandidate};
use pensieve_thinking::{compute_text_delta, FrozenCheckpointBlock};
use rusqlite::{params, Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::checkpoints_repo::{load_checkpoints_ordered_conn, StoredCheckpointRow};
use crate::error::{StorageError, StorageResult};
use crate::migrations::{now_utc_iso, table_exists};
use crate::pool::StorageEngine;

/// Loaded `RadixAttention` ancestor prefix chain and locked session cognitive profile snapshot.
#[derive(Debug, Clone)]
pub struct FrozenPrefixChain {
    pub blocks: Vec<FrozenCheckpointBlock>,
    pub live_pinned_refs: Vec<PinnedReference>,
    pub prev_body: String,
    pub profile_snapshot: Option<String>,
}

/// Wire input for pinning an unconfirmed sidecar reference onto a checkpoint.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PinReferenceInput {
    pub ref_id: String,
    pub source_type: String,
    pub title: String,
    pub snippet: String,
    pub relation: RagRelation,
}

pub(crate) fn parse_stored_pinned_refs(raw_json: &str) -> Vec<PinnedReference> {
    let Ok(Value::Array(items)) = serde_json::from_str::<Value>(raw_json) else {
        return Vec::new();
    };
    let mut out = Vec::new();
    for item in items {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let ref_id = obj
            .get("ref_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if ref_id.is_empty() {
            continue;
        }
        let source_type = obj
            .get("source_type")
            .and_then(Value::as_str)
            .unwrap_or("dataset_item");
        let title = obj.get("title").and_then(Value::as_str).unwrap_or("");
        let snippet = obj.get("snippet").and_then(Value::as_str).unwrap_or("");
        let relation = match obj.get("relation").and_then(Value::as_str) {
            Some("view_shift") => RagRelation::ViewShift,
            Some("archived_attempt") => RagRelation::ArchivedAttempt,
            _ => RagRelation::SimilarCase,
        };
        let pinned_at = obj
            .get("pinned_at")
            .and_then(Value::as_str)
            .filter(|s| !s.trim().is_empty())
            .unwrap_or("1970-01-01T00:00:00Z");
        if let Ok(pinned) = UnpinnedRagCandidate::new(ref_id, source_type, title, snippet, relation)
            .pin("stored-db-pin", pinned_at)
        {
            out.push(pinned);
        }
    }
    out
}

impl StorageEngine {
    /// Explicitly promotes an [`UnpinnedRagCandidate`] to a [`pensieve_domain::PinnedReference`] on `ckpt_id`,
    /// freezing `prefix_pinned_rag_json` so ancestor `RadixAttention` prefix bytes never drift.
    pub fn pin_reference_to_checkpoint(
        &self,
        ckpt_id: &str,
        input: &PinReferenceInput,
        confirmation_token: &str,
    ) -> StorageResult<PinnedReference> {
        let clean_ref_id: String = input.ref_id.trim().chars().take(128).collect();
        let clean_source: String = {
            let s = input.source_type.trim();
            if s.is_empty() {
                "dataset_item".to_owned()
            } else {
                s.chars().take(32).collect()
            }
        };
        let clean_title: String = input.title.trim().chars().take(160).collect();
        let clean_snippet: String = input.snippet.trim().chars().take(400).collect();
        let pinned_at = now_utc_iso();

        let candidate = UnpinnedRagCandidate::new(
            clean_ref_id,
            clean_source,
            clean_title,
            clean_snippet,
            input.relation,
        );
        let pinned = pin_reference(candidate, confirmation_token, &pinned_at)
            .map_err(|e| StorageError::BadRequest(e.to_string()))?;

        let wire_entry = json!({
            "ref_id": pinned.ref_id(),
            "source_type": pinned.source_type(),
            "title": pinned.title(),
            "snippet": pinned.snippet(),
            "relation": pinned.relation(),
            "pinned_at": pinned.pinned_at(),
        });

        self.with_write_tx(|conn| {
            let row_opt = conn
                .query_row(
                    "SELECT pinned_rag_json, prefix_pinned_rag_json
                     FROM thought_checkpoints WHERE ckpt_id = ?1 LIMIT 1",
                    params![ckpt_id],
                    |r| Ok((r.get::<_, String>(0)?, r.get::<_, Option<String>>(1)?)),
                )
                .optional()?;
            let Some((raw_pinned, raw_prefix)) = row_opt else {
                return Err(StorageError::NotFound(format!("检查点 {ckpt_id} 不存在")));
            };
            let frozen_prefix = raw_prefix.unwrap_or_else(|| raw_pinned.clone());
            let mut arr: Vec<Value> = serde_json::from_str(&raw_pinned).unwrap_or_default();
            if let Some(existing) = arr
                .iter_mut()
                .find(|item| item.get("ref_id").and_then(Value::as_str) == Some(pinned.ref_id()))
            {
                *existing = wire_entry;
            } else {
                arr.push(wire_entry);
            }
            let updated_json = serde_json::to_string(&arr)?;
            conn.execute(
                "UPDATE thought_checkpoints
                 SET pinned_rag_json = ?1,
                     prefix_pinned_rag_json = COALESCE(prefix_pinned_rag_json, ?2)
                 WHERE ckpt_id = ?3",
                params![updated_json, frozen_prefix, ckpt_id],
            )?;
            Ok(())
        })?;

        Ok(pinned)
    }

    /// Loads the root-to-leaf [`FrozenCheckpointBlock`] chain (built strictly from `prefix_pinned_rag_json`),
    /// newly pinned [`PinnedReference`]s for `[LIVE_TURN]`, and the locked session `profile_snapshot`.
    pub fn load_frozen_prefix_chain(
        &self,
        parent_ckpt_id: Option<&str>,
        diary_id: &str,
    ) -> StorageResult<FrozenPrefixChain> {
        let empty = || FrozenPrefixChain {
            blocks: Vec::new(),
            live_pinned_refs: Vec::new(),
            prev_body: String::new(),
            profile_snapshot: None,
        };
        let Some(pid) = parent_ckpt_id.map(str::trim).filter(|s| !s.is_empty()) else {
            return Ok(empty());
        };
        self.with_reader(|conn| {
            let mut chain_rows = Vec::new();
            let mut seen = HashSet::new();
            let mut cur = Some(pid.to_owned());
            while let Some(cid) = cur {
                if chain_rows.len() >= 128 || !seen.insert(cid.clone()) {
                    break;
                }
                let row_opt = conn
                    .query_row(
                        "SELECT * FROM thought_checkpoints WHERE ckpt_id = ?1 LIMIT 1",
                        params![cid],
                        StoredCheckpointRow::from_row,
                    )
                    .optional()?;
                let Some(row) = row_opt else { break };
                if row.diary_id != diary_id {
                    return Ok(empty());
                }
                cur = row.parent_ckpt_id.clone();
                chain_rows.push(row);
            }
            chain_rows.reverse();
            if chain_rows.is_empty() {
                return Ok(empty());
            }

            let mut blocks = Vec::with_capacity(chain_rows.len());
            let mut prev_body = String::new();
            let mut profile_snap = None;
            for (idx, row) in chain_rows.iter().enumerate() {
                if profile_snap.is_none() && row.profile_snapshot.is_some() {
                    profile_snap.clone_from(&row.profile_snapshot);
                }
                let delta = compute_text_delta(&prev_body, &row.diary_body_snapshot);
                let graph_val =
                    serde_json::from_str::<Value>(&row.graph_json).unwrap_or_else(|_| json!({}));
                let frozen_raw = row
                    .prefix_pinned_rag_json
                    .as_deref()
                    .unwrap_or(&row.pinned_rag_json);
                let frozen_pins = parse_stored_pinned_refs(frozen_raw);
                blocks.push(FrozenCheckpointBlock::commit(
                    row.ckpt_id.clone(),
                    row.parent_ckpt_id.clone(),
                    idx + 1,
                    delta,
                    &graph_val,
                    &frozen_pins,
                ));
                prev_body.clone_from(&row.diary_body_snapshot);
            }

            let tip = &chain_rows[chain_rows.len() - 1];
            let frozen_ids: HashSet<String> = parse_stored_pinned_refs(
                tip.prefix_pinned_rag_json
                    .as_deref()
                    .unwrap_or(&tip.pinned_rag_json),
            )
            .into_iter()
            .map(|p| p.ref_id().to_owned())
            .collect();
            let live_pins: Vec<PinnedReference> = parse_stored_pinned_refs(&tip.pinned_rag_json)
                .into_iter()
                .filter(|p| !frozen_ids.contains(p.ref_id()))
                .collect();

            Ok(FrozenPrefixChain {
                blocks,
                live_pinned_refs: live_pins,
                prev_body,
                profile_snapshot: profile_snap,
            })
        })
    }

    /// Rolls back `diary_id` to `target_ckpt_id`, archiving descendant/sibling active chains without deleting history.
    pub fn rollback_to_checkpoint(
        &self,
        diary_id: &str,
        target_ckpt_id: &str,
        archive_note: Option<&str>,
    ) -> StorageResult<Value> {
        self.with_write_tx(|conn| {
            let (activated, archived_ids) = activate_checkpoint_branch_in_tx(
                conn,
                diary_id,
                target_ckpt_id,
                false,
                archive_note,
            )?;
            let all = load_checkpoints_ordered_conn(conn, diary_id)?
                .into_iter()
                .map(|r| r.to_json(false))
                .collect::<Vec<_>>();
            Ok(json!({
                "active_checkpoint": activated.to_json(false),
                "archived_ckpt_ids": archived_ids,
                "checkpoints": all,
            }))
        })
    }
}

pub(crate) fn activate_checkpoint_branch_in_tx(
    conn: &Connection,
    diary_id: &str,
    target_ckpt_id: &str,
    allow_pending_conflict_branch: bool,
    archive_note: Option<&str>,
) -> StorageResult<(StoredCheckpointRow, Vec<String>)> {
    let rows = load_checkpoints_ordered_conn(conn, diary_id)?;
    let by_id: HashMap<String, &StoredCheckpointRow> =
        rows.iter().map(|r| (r.ckpt_id.clone(), r)).collect();
    if !by_id.contains_key(target_ckpt_id) {
        return Err(StorageError::NotFound(format!(
            "检查点 {target_ckpt_id} 不存在"
        )));
    }

    let mut keep_active = HashSet::new();
    let mut cursor = Some(target_ckpt_id.to_owned());
    while let Some(cid) = cursor {
        if !keep_active.insert(cid.clone()) {
            break;
        }
        cursor = by_id.get(&cid).and_then(|r| r.parent_ckpt_id.clone());
    }

    if !allow_pending_conflict_branch && table_exists(conn, "lite_sync_conflicts")? {
        let mut c_stmt = conn.prepare(
            "SELECT source_ckpt_id FROM lite_sync_conflicts
             WHERE target_board_id = ?1 AND status = 'open'",
        )?;
        let open_tips: Vec<String> = c_stmt
            .query_map(params![diary_id], |r| r.get::<_, Option<String>>(0))?
            .filter_map(Result::ok)
            .flatten()
            .collect();
        for tip in open_tips {
            if keep_active.contains(&tip) {
                return Err(StorageError::Conflict(
                    "目标检查点位于未解决离线同步冲突的待处理分支，不能通过普通回滚激活".to_owned(),
                ));
            }
        }
        for aid in &keep_active {
            if let Some(r) = by_id.get(aid) {
                if r.status == "archived" && r.branch_name.starts_with("lite-conflict-") {
                    return Err(StorageError::Conflict(
                        "目标检查点位于未解决离线同步冲突的待处理分支，不能通过普通回滚激活"
                            .to_owned(),
                    ));
                }
            }
        }
    }

    let clean_note = archive_note.map(str::trim).filter(|s| !s.is_empty());
    let mut archived_ids = Vec::new();
    for row in &rows {
        if !keep_active.contains(&row.ckpt_id) && row.status == "active" {
            archived_ids.push(row.ckpt_id.clone());
            conn.execute(
                "UPDATE thought_checkpoints
                 SET status = 'archived', archive_note = COALESCE(?1, archive_note)
                 WHERE ckpt_id = ?2",
                params![clean_note, row.ckpt_id],
            )?;
        }
    }
    for aid in &keep_active {
        conn.execute(
            "UPDATE thought_checkpoints SET status = 'active' WHERE ckpt_id = ?1",
            params![aid],
        )?;
    }

    let activated = conn.query_row(
        "SELECT * FROM thought_checkpoints WHERE ckpt_id = ?1 LIMIT 1",
        params![target_ckpt_id],
        StoredCheckpointRow::from_row,
    )?;
    Ok((activated, archived_ids))
}
