//! Native Rust offline Lite-Store reconciliation (`sync_lite_stores_to_db`).
//!
//! Opens registered offline `plugin-boards.db` files **exclusively** via
//! [`crate::pool::ImmutableSourceDb::open_readonly`], merging boards, checkpoints, staged
//! references, and staged inbox docs with `lite_sync_ledger` / `lite_sync_doc_map` idempotency
//! and `lite_sync_conflicts` detection.

use std::collections::HashMap;

use rusqlite::{params, Connection};
use serde_json::{json, Value};

use crate::error::StorageResult;
use crate::lite_sync_board::{merge_single_lite_board_in_tx, LiteMergeCounters};
pub use crate::lite_sync_conflicts_repo::ResolveLiteConflictParams;
pub use crate::lite_sync_reader::discover_lite_store_paths;
use crate::lite_sync_reader::{hydrate_ref_content_outside_tx, read_lite_store_readonly};
use crate::migrations::now_utc_iso;
use crate::pool::StorageEngine;
use crate::profile_kb_repo::find_or_ingest_doc_in_tx;

fn load_store_doc_map_conn(
    conn: &Connection,
    store_key: &str,
) -> StorageResult<HashMap<String, String>> {
    let mut stmt = conn.prepare(
        "SELECT m.lite_doc_id, m.target_doc_id
         FROM lite_sync_doc_map m
         JOIN inbox_documents doc ON doc.id = m.target_doc_id
         JOIN import_batches b ON b.id = doc.batch_id
         WHERE m.store_key = ?1 AND b.undone_at IS NULL",
    )?;
    let rows = stmt.query_map(params![store_key], |r| {
        Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
    })?;
    let mut map = HashMap::new();
    for row in rows {
        let (k, v) = row?;
        map.insert(k, v);
    }
    Ok(map)
}

impl StorageEngine {
    /// Synchronizes all registered offline `plugin-boards.db` Lite stores into this [`StorageEngine`]
    /// using [`crate::pool::ImmutableSourceDb::open_readonly`] (zero WAL mutation on external plugin DBs).
    pub fn sync_lite_stores_to_db(&self) -> StorageResult<Value> {
        let store_paths = discover_lite_store_paths(self.path());
        let mut scanned_stores = 0usize;
        let mut counters = LiteMergeCounters::default();
        let mut errors: Vec<String> = Vec::new();

        for store_path in store_paths {
            let mut snap = match read_lite_store_readonly(&store_path) {
                Ok(s) => {
                    scanned_stores += 1;
                    s
                }
                Err(err) => {
                    errors.push(format!("lite_open_failed({}): {err}", store_path.display()));
                    continue;
                }
            };

            for board in &mut snap.boards {
                for r in &mut board.refs {
                    if let Err(err_msg) = hydrate_ref_content_outside_tx(r) {
                        errors.push(format!(
                            "lite_ref_hydrate_failed({}:{}): {err_msg}",
                            snap.store_key, board.board_id
                        ));
                    }
                }
            }

            let store_res = self.with_write_tx(|conn| {
                let mut doc_map = load_store_doc_map_conn(conn, &snap.store_key)?;
                let now = now_utc_iso();

                for inbox_row in &snap.inbox_rows {
                    if doc_map.contains_key(&inbox_row.doc_id)
                        || inbox_row.title.trim().is_empty()
                        || inbox_row.content.trim().is_empty()
                    {
                        continue;
                    }
                    let mode =
                        if matches!(inbox_row.kb_mode.as_str(), "context" | "sidecar" | "off") {
                            inbox_row.kb_mode.as_str()
                        } else {
                            "sidecar"
                        };
                    match find_or_ingest_doc_in_tx(
                        conn,
                        &inbox_row.title,
                        &inbox_row.content,
                        "paste",
                        inbox_row.source_path.as_deref(),
                        Some(mode),
                        true,
                    ) {
                        Ok((ing, added)) => {
                            if let Some(target_doc) = ing.get("doc_id").and_then(Value::as_str) {
                                conn.execute(
                                    "INSERT INTO lite_sync_doc_map(store_key, lite_doc_id, target_doc_id, updated_at)
                                     VALUES (?1, ?2, ?3, ?4)
                                     ON CONFLICT(store_key, lite_doc_id) DO UPDATE SET
                                       target_doc_id = excluded.target_doc_id,
                                       updated_at = excluded.updated_at",
                                    params![snap.store_key, inbox_row.doc_id, target_doc, now],
                                )?;
                                doc_map.insert(inbox_row.doc_id.clone(), target_doc.to_owned());
                                if added {
                                    counters.inbox_imported += 1;
                                    counters.ingested_any = true;
                                }
                            } else {
                                counters.errors.push(format!(
                                    "lite_inbox_missing_doc_id({}:{})",
                                    snap.store_key, inbox_row.doc_id
                                ));
                            }
                        }
                        Err(err) => {
                            counters.errors.push(format!(
                                "lite_inbox_ingest_failed({}:{}): {err}",
                                snap.store_key, inbox_row.doc_id
                            ));
                        }
                    }
                }

                for b in &snap.boards {
                    conn.execute_batch("SAVEPOINT lite_board_merge_sp")?;
                    match merge_single_lite_board_in_tx(
                        conn,
                        &snap.store_key,
                        b,
                        &mut doc_map,
                        &now,
                        &mut counters,
                    ) {
                        Ok(()) => {
                            conn.execute_batch("RELEASE SAVEPOINT lite_board_merge_sp")?;
                        }
                        Err(err) => {
                            let _ = conn.execute_batch(
                                "ROLLBACK TO SAVEPOINT lite_board_merge_sp; RELEASE SAVEPOINT lite_board_merge_sp",
                            );
                            counters.errors.push(format!(
                                "lite_board_merge_failed({}:{}): {err}",
                                snap.store_key, b.board_id
                            ));
                        }
                    }
                }
                Ok(())
            });

            if let Err(err) = store_res {
                errors.push(format!(
                    "lite_merge_failed({}): {err}",
                    store_path.display()
                ));
            }
        }

        errors.append(&mut counters.errors);

        if counters.ingested_any {
            if let Err(err) = self.sync_inbox_to_cascade() {
                errors.push(format!("lite_cascade_sync_failed: {err}"));
            }
        }
        let open_conflict_count = self.count_open_lite_sync_conflicts()?;

        Ok(json!({
            "ok": true,
            "scanned_stores": scanned_stores,
            "boards_created": counters.boards_created,
            "boards_updated": counters.boards_updated,
            "checkpoints_imported": counters.checkpoints_imported,
            "checkpoints_repaired": 0,
            "references_imported": counters.references_imported,
            "inbox_imported": counters.inbox_imported,
            "open_conflict_count": open_conflict_count,
            "conflicts": counters.emitted_conflicts,
            "errors": errors,
        }))
    }
}
