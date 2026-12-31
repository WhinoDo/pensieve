//! Standalone `thinking_boards` CRUD repository (`create_board`, `list_boards`, `get_board`,
//! `update_board`, `delete_board`).
//!
//! Subtree splitting (`split_subtree_to_board`) and `thought_checkpoints` management are
//! delegated to [`crate::subtree_split_repo`] and [`crate::checkpoints_repo`].

use rusqlite::{params, Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use uuid::Uuid;

use crate::checkpoints_repo::count_active_tip_nodes_conn;
pub use crate::checkpoints_repo::{CreateCheckpointParams, PinReferenceInput};
use crate::error::{StorageError, StorageResult};
use crate::migrations::{column_exists, now_utc_iso, table_exists};
use crate::pool::StorageEngine;

pub const DEFAULT_BOARD_TITLE: &str = "未命名思考画板";
pub const MAX_BOARD_TITLE_CHARS: usize = 120;
pub const MAX_BOARD_BODY_CHARS: usize = 50_000;
pub const MAX_BOARD_MOOD_CHARS: usize = 40;

/// Partial update specification for [`StorageEngine::update_board`].
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct BoardUpdatePatch {
    pub title: Option<String>,
    pub body: Option<String>,
    pub mood: Option<String>,
    pub update_mood: bool,
    pub energy: Option<String>,
    pub update_energy: bool,
    pub archived: Option<bool>,
    pub update_archived: bool,
}

pub(crate) fn normalize_board_title(raw: Option<&str>) -> StorageResult<String> {
    let Some(s) = raw else {
        return Ok(DEFAULT_BOARD_TITLE.to_owned());
    };
    if s.contains('\0') {
        return Err(StorageError::BadRequest(
            "画板标题不能包含空字符".to_owned(),
        ));
    }
    let trimmed = s.trim();
    if trimmed.is_empty() {
        return Ok(DEFAULT_BOARD_TITLE.to_owned());
    }
    Ok(trimmed.chars().take(MAX_BOARD_TITLE_CHARS).collect())
}

pub(crate) fn normalize_board_body(raw: Option<&str>) -> StorageResult<String> {
    let Some(s) = raw else {
        return Ok(String::new());
    };
    if s.contains('\0') {
        return Err(StorageError::BadRequest(
            "画板正文不能包含空字符".to_owned(),
        ));
    }
    if s.chars().count() > MAX_BOARD_BODY_CHARS {
        return Err(StorageError::BadRequest(
            "画板正文超过 50,000 字符上限".to_owned(),
        ));
    }
    Ok(s.to_owned())
}

pub(crate) fn normalize_optional_tag(raw: Option<&str>) -> StorageResult<Option<String>> {
    let Some(s) = raw else {
        return Ok(None);
    };
    if s.contains('\0') {
        return Err(StorageError::BadRequest("状态标签包含非法字符".to_owned()));
    }
    let trimmed = s.trim();
    if trimmed.is_empty() {
        return Ok(None);
    }
    Ok(Some(trimmed.chars().take(MAX_BOARD_MOOD_CHARS).collect()))
}

pub(crate) fn board_preview(body: &str) -> String {
    body.chars()
        .take(512)
        .collect::<String>()
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .chars()
        .take(140)
        .collect()
}

pub(crate) fn load_board_detail_conn(conn: &Connection, board_id: &str) -> StorageResult<Value> {
    let clean_id = board_id.trim();
    if clean_id.is_empty() {
        return Err(StorageError::NotFound("思考画板不存在".to_owned()));
    }
    let row_opt = conn
        .query_row(
            "SELECT board_id, title, body, mood, energy, archived_at, created_at, updated_at
             FROM thinking_boards WHERE board_id = ?1 LIMIT 1",
            params![clean_id],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, Option<String>>(3)?,
                    r.get::<_, Option<String>>(4)?,
                    r.get::<_, Option<String>>(5)?,
                    r.get::<_, String>(6)?,
                    r.get::<_, String>(7)?,
                ))
            },
        )
        .optional()?;

    let Some((bid, title, body, mood, energy, archived_at, created_at, updated_at)) = row_opt
    else {
        return Err(StorageError::NotFound(format!(
            "思考画板 {clean_id} 不存在"
        )));
    };
    let (tip_id, node_count) = count_active_tip_nodes_conn(conn, &bid)?;
    let resolved_title = if title.trim().is_empty() {
        DEFAULT_BOARD_TITLE.to_owned()
    } else {
        title
    };
    Ok(json!({
        "board_id": bid,
        "title": resolved_title,
        "preview": board_preview(&body),
        "body": body,
        "mood": mood,
        "energy": energy,
        "node_count": node_count,
        "active_ckpt_id": tip_id,
        "archived_at": archived_at,
        "created_at": created_at,
        "updated_at": updated_at,
    }))
}

impl StorageEngine {
    /// Creates a new standalone thinking board (`board-<12hex>`).
    pub fn create_board(&self, title: Option<&str>, body: Option<&str>) -> StorageResult<Value> {
        let clean_title = normalize_board_title(title)?;
        let clean_body = normalize_board_body(body)?;
        let id_hex = Uuid::new_v4().simple().to_string();
        let board_id = format!("board-{}", &id_hex[..12]);
        let ts = now_utc_iso();

        self.with_write_tx(|conn| {
            conn.execute(
                "INSERT INTO thinking_boards(
                   board_id, title, body, mood, energy, archived_at, created_at, updated_at
                 ) VALUES (?1, ?2, ?3, NULL, NULL, NULL, ?4, ?5)",
                params![board_id, clean_title, clean_body, ts, ts],
            )?;
            load_board_detail_conn(conn, &board_id)
        })
    }

    /// Lists standalone thinking boards ordered by `updated_at DESC` with active tip `node_count`.
    pub fn list_boards(&self, limit: Option<usize>) -> StorageResult<Vec<Value>> {
        self.with_reader(|conn| {
            let mut sql = String::from(
                "SELECT board_id, title, substr(body, 1, 512), archived_at, created_at, updated_at
                 FROM thinking_boards
                 ORDER BY updated_at DESC, rowid DESC",
            );
            if let Some(lim) = limit {
                sql.push_str(&format!(" LIMIT {}", lim.min(1000)));
            }
            let mut stmt = conn.prepare(&sql)?;
            let raw_rows: Vec<(String, String, String, Option<String>, String, String)> = stmt
                .query_map([], |r| {
                    Ok((
                        r.get(0)?,
                        r.get(1)?,
                        r.get(2)?,
                        r.get(3)?,
                        r.get(4)?,
                        r.get(5)?,
                    ))
                })?
                .collect::<Result<Vec<_>, _>>()?;

            let mut out = Vec::with_capacity(raw_rows.len());
            for (bid, title, body_head, archived_at, created_at, updated_at) in raw_rows {
                let (tip_id, node_cnt) = count_active_tip_nodes_conn(conn, &bid)?;
                let resolved_title = if title.trim().is_empty() {
                    DEFAULT_BOARD_TITLE.to_owned()
                } else {
                    title
                };
                let rev_tok = format!(
                    "{updated_at}:{}:{node_cnt}",
                    tip_id.as_deref().unwrap_or("")
                );
                out.push(json!({
                    "board_id": bid,
                    "title": resolved_title,
                    "preview": board_preview(&body_head),
                    "node_count": node_cnt,
                    "active_ckpt_id": tip_id,
                    "revision_token": rev_tok,
                    "archived_at": archived_at,
                    "created_at": created_at,
                    "updated_at": updated_at,
                }));
            }
            Ok(out)
        })
    }

    /// Reads full detail of a single thinking board (`404` if missing).
    pub fn get_board(&self, board_id: &str) -> StorageResult<Value> {
        self.with_reader(|conn| load_board_detail_conn(conn, board_id))
    }

    /// Applies partial updates to a thinking board.
    pub fn update_board(&self, board_id: &str, patch: &BoardUpdatePatch) -> StorageResult<Value> {
        let clean_id = board_id.trim();
        if clean_id.is_empty() {
            return Err(StorageError::NotFound("思考画板不存在".to_owned()));
        }
        self.with_write_tx(|conn| {
            let existing = conn
                .query_row(
                    "SELECT title, body, mood, energy, archived_at, updated_at
                     FROM thinking_boards WHERE board_id = ?1 LIMIT 1",
                    params![clean_id],
                    |r| {
                        Ok((
                            r.get::<_, String>(0)?,
                            r.get::<_, String>(1)?,
                            r.get::<_, Option<String>>(2)?,
                            r.get::<_, Option<String>>(3)?,
                            r.get::<_, Option<String>>(4)?,
                            r.get::<_, String>(5)?,
                        ))
                    },
                )
                .optional()?;
            let Some((cur_title, cur_body, cur_mood, cur_energy, cur_archived, cur_updated)) =
                existing
            else {
                return Err(StorageError::NotFound(format!(
                    "思考画板 {clean_id} 不存在"
                )));
            };

            let next_title = match patch.title.as_deref() {
                Some(t) => normalize_board_title(Some(t))?,
                None if cur_title.trim().is_empty() => DEFAULT_BOARD_TITLE.to_owned(),
                None => cur_title,
            };
            let next_body = match patch.body.as_deref() {
                Some(b) => normalize_board_body(Some(b))?,
                None => cur_body,
            };
            let next_mood = if patch.update_mood {
                normalize_optional_tag(patch.mood.as_deref())?
            } else {
                cur_mood
            };
            let next_energy = if patch.update_energy {
                normalize_optional_tag(patch.energy.as_deref())?
            } else {
                cur_energy
            };
            let ts = now_utc_iso();
            let next_archived = if patch.update_archived {
                if patch.archived.unwrap_or(false) {
                    Some(cur_archived.unwrap_or_else(|| ts.clone()))
                } else {
                    None
                }
            } else {
                cur_archived
            };
            let content_touched = patch.title.is_some()
                || patch.body.is_some()
                || patch.update_mood
                || patch.update_energy;
            let next_updated = if content_touched { ts } else { cur_updated };

            conn.execute(
                "UPDATE thinking_boards
                 SET title = ?1, body = ?2, mood = ?3, energy = ?4, archived_at = ?5, updated_at = ?6
                 WHERE board_id = ?7",
                params![
                    next_title,
                    next_body,
                    next_mood,
                    next_energy,
                    next_archived,
                    next_updated,
                    clean_id
                ],
            )?;
            load_board_detail_conn(conn, clean_id)
        })
    }

    /// Atomically sets an auto-derived board title ONLY when the board is still untitled
    /// (`NULL`, empty, or [`DEFAULT_BOARD_TITLE`]); never overwrites a user-edited title.
    pub fn auto_title_board_if_untitled(
        &self,
        board_id: &str,
        suggested_title: &str,
    ) -> StorageResult<Option<String>> {
        let clean_id = board_id.trim();
        if !clean_id.starts_with("board-") {
            return Ok(None);
        }
        let clean_title: String = suggested_title
            .replace('\0', "")
            .trim()
            .chars()
            .take(MAX_BOARD_TITLE_CHARS)
            .collect();
        let clean_title = clean_title.trim();
        if clean_title.is_empty() || clean_title == DEFAULT_BOARD_TITLE {
            return Ok(None);
        }
        let ts = now_utc_iso();
        let updated = self.with_write_tx(|conn| {
            let rows = conn.execute(
                "UPDATE thinking_boards
                 SET title = ?1, updated_at = ?2
                 WHERE board_id = ?3
                   AND (title IS NULL OR trim(title) = '' OR title = ?4)",
                params![clean_title, ts, clean_id, DEFAULT_BOARD_TITLE],
            )?;
            Ok(rows > 0)
        })?;
        Ok(updated.then(|| clean_title.to_owned()))
    }

    /// Deletes a thinking board together with its checkpoints, node references, and routing cases.
    pub fn delete_board(&self, board_id: &str) -> StorageResult<bool> {
        let clean_id = board_id.trim();
        if clean_id.is_empty() {
            return Err(StorageError::NotFound("思考画板不存在".to_owned()));
        }
        self.with_write_tx(|conn| {
            let exists: Option<i64> = conn
                .query_row(
                    "SELECT 1 FROM thinking_boards WHERE board_id = ?1 LIMIT 1",
                    params![clean_id],
                    |r| r.get(0),
                )
                .optional()?;
            if exists.is_none() {
                return Err(StorageError::NotFound(format!(
                    "思考画板 {clean_id} 不存在"
                )));
            }
            conn.execute(
                "UPDATE thought_checkpoints SET parent_ckpt_id = NULL WHERE diary_id = ?1",
                params![clean_id],
            )?;
            conn.execute(
                "DELETE FROM thought_checkpoints WHERE diary_id = ?1",
                params![clean_id],
            )?;
            conn.execute(
                "DELETE FROM thinking_node_references WHERE diary_id = ?1",
                params![clean_id],
            )?;
            conn.execute(
                "DELETE FROM thinking_routing_cases WHERE diary_id = ?1",
                params![clean_id],
            )?;
            conn.execute(
                "DELETE FROM thinking_boards WHERE board_id = ?1",
                params![clean_id],
            )?;

            if table_exists(conn, "lite_sync_ledger")? {
                let ts = now_utc_iso();
                if column_exists(conn, "lite_sync_ledger", "suppressed_ckpt_ids_json")? {
                    conn.execute(
                        "UPDATE lite_sync_ledger
                         SET deleted_at = COALESCE(deleted_at, ?1),
                             suppressed_ckpt_ids_json = observed_ckpt_ids_json,
                             suppressed_ref_ids_json = observed_ref_ids_json,
                             updated_at = ?1
                         WHERE target_board_id = ?2",
                        params![ts, clean_id],
                    )?;
                } else {
                    conn.execute(
                        "UPDATE lite_sync_ledger
                         SET deleted_at = COALESCE(deleted_at, ?1), updated_at = ?1
                         WHERE target_board_id = ?2",
                        params![ts, clean_id],
                    )?;
                }
            }
            if table_exists(conn, "lite_sync_conflicts")? {
                let ts = now_utc_iso();
                conn.execute(
                    "UPDATE lite_sync_conflicts
                     SET status = 'resolved', resolution = 'keep_desktop', resolved_at = ?1, updated_at = ?1
                     WHERE target_board_id = ?2 AND status = 'open'",
                    params![ts, clean_id],
                )?;
            }
            Ok(true)
        })
    }
}
