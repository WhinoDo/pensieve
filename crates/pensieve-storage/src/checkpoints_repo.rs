//! Monotonic `thought_checkpoints` tree repository (`create_checkpoint`, `list_checkpoints`,
//! `get_checkpoint`, `rollback_to_checkpoint`).
//!
//! `RadixAttention` `prefix_pinned_rag_json` immutable pin promotion and prefix-chain loading
//! are implemented in [`crate::checkpoints_prefix_repo`].

use pensieve_thinking::normalize_graph_state;
use rusqlite::{params, Connection, OptionalExtension, Row};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use uuid::Uuid;

pub(crate) use crate::checkpoints_prefix_repo::activate_checkpoint_branch_in_tx;
pub use crate::checkpoints_prefix_repo::{FrozenPrefixChain, PinReferenceInput};
use crate::error::{StorageError, StorageResult};
use crate::migrations::now_utc_iso;
use crate::pool::StorageEngine;

const VALID_TRIGGERS: [&str; 4] = ["text_milestone", "node_diverge", "ref_attach", "manual"];

/// Parameters for creating a new checkpoint via [`StorageEngine::create_checkpoint`].
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CreateCheckpointParams {
    pub diary_id: String,
    pub parent_ckpt_id: Option<String>,
    pub diary_body_snapshot: String,
    pub graph: Value,
    pub pinned_rag: Option<Vec<Value>>,
    pub branch_name: Option<String>,
    pub metrics: Value,
    pub profile_snapshot: Option<String>,
    pub trigger_kind: String,
    pub focus_node_id: Option<String>,
}

#[derive(Debug, Clone)]
pub(crate) struct StoredCheckpointRow {
    pub ckpt_id: String,
    pub diary_id: String,
    pub parent_ckpt_id: Option<String>,
    pub branch_name: String,
    pub status: String,
    pub diary_body_snapshot: String,
    pub graph_json: String,
    pub pinned_rag_json: String,
    pub prefix_pinned_rag_json: Option<String>,
    pub archive_note: Option<String>,
    pub metrics_json: String,
    pub profile_snapshot: Option<String>,
    pub trigger_kind: String,
    pub focus_node_id: Option<String>,
    pub logical_seq: i64,
    pub created_at: String,
}

impl StoredCheckpointRow {
    pub(crate) fn from_row(r: &Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            ckpt_id: r.get("ckpt_id")?,
            diary_id: r.get("diary_id")?,
            parent_ckpt_id: r.get("parent_ckpt_id")?,
            branch_name: r.get("branch_name")?,
            status: r.get("status")?,
            diary_body_snapshot: r.get("diary_body_snapshot")?,
            graph_json: r.get("graph_json")?,
            pinned_rag_json: r.get("pinned_rag_json")?,
            prefix_pinned_rag_json: r.get("prefix_pinned_rag_json")?,
            archive_note: r.get("archive_note")?,
            metrics_json: r.get("metrics_json")?,
            profile_snapshot: r.get("profile_snapshot")?,
            trigger_kind: r
                .get::<_, Option<String>>("trigger_kind")?
                .unwrap_or_else(|| "text_milestone".to_owned()),
            focus_node_id: r.get("focus_node_id")?,
            logical_seq: r.get::<_, Option<i64>>("logical_seq")?.unwrap_or(0),
            created_at: r.get("created_at")?,
        })
    }

    pub(crate) fn to_json(&self, summary_only: bool) -> Value {
        let raw_graph =
            serde_json::from_str::<Value>(&self.graph_json).unwrap_or_else(|_| json!({}));
        let graph = normalize_graph_state(&raw_graph);
        let node_count = graph
            .get("nodes")
            .and_then(Value::as_array)
            .map_or(0, Vec::len);
        let edge_count = graph
            .get("edges")
            .and_then(Value::as_array)
            .map_or(0, Vec::len);
        let pinned_rag = serde_json::from_str::<Value>(&self.pinned_rag_json)
            .ok()
            .filter(Value::is_array)
            .unwrap_or_else(|| json!([]));
        let metrics = serde_json::from_str::<Value>(&self.metrics_json)
            .ok()
            .filter(Value::is_object)
            .unwrap_or_else(|| json!({}));
        let preview: String = self.diary_body_snapshot.chars().take(160).collect();

        json!({
            "ckpt_id": self.ckpt_id,
            "diary_id": self.diary_id,
            "parent_ckpt_id": self.parent_ckpt_id,
            "branch_name": self.branch_name,
            "status": self.status,
            "diary_body_snapshot": if summary_only { String::new() } else { self.diary_body_snapshot.clone() },
            "body_preview": preview,
            "graph": if summary_only { json!({ "nodes": [], "edges": [] }) } else { graph },
            "summary_only": summary_only,
            "node_count": node_count,
            "edge_count": edge_count,
            "pinned_rag": pinned_rag,
            "archive_note": self.archive_note,
            "metrics": metrics,
            "profile_snapshot": self.profile_snapshot,
            "trigger_kind": self.trigger_kind,
            "focus_node_id": self.focus_node_id,
            "logical_seq": self.logical_seq,
            "created_at": self.created_at,
        })
    }
}

pub(crate) fn next_checkpoint_logical_seq_conn(
    conn: &Connection,
    diary_id: &str,
    min_seq: i64,
) -> StorageResult<i64> {
    let max_seq: i64 = conn.query_row(
        "SELECT COALESCE(MAX(logical_seq), 0) FROM thought_checkpoints WHERE diary_id = ?1",
        params![diary_id],
        |r| r.get(0),
    )?;
    Ok(max_seq.max(min_seq) + 1)
}

pub(crate) fn select_latest_active_checkpoint_row_conn(
    conn: &Connection,
    diary_id: &str,
) -> StorageResult<Option<StoredCheckpointRow>> {
    conn.query_row(
        "SELECT * FROM thought_checkpoints tc
         WHERE tc.diary_id = ?1 AND tc.status = 'active'
         ORDER BY
           CASE WHEN NOT EXISTS (
             SELECT 1 FROM thought_checkpoints ch
             WHERE ch.diary_id = tc.diary_id
               AND ch.status = 'active'
               AND ch.parent_ckpt_id = tc.ckpt_id
           ) THEN 1 ELSE 0 END DESC,
           tc.logical_seq DESC,
           tc.created_at DESC,
           tc.rowid DESC
         LIMIT 1",
        params![diary_id],
        StoredCheckpointRow::from_row,
    )
    .optional()
    .map_err(Into::into)
}

pub(crate) fn count_active_tip_nodes_conn(
    conn: &Connection,
    diary_id: &str,
) -> StorageResult<(Option<String>, usize)> {
    let Some(tip) = select_latest_active_checkpoint_row_conn(conn, diary_id)? else {
        return Ok((None, 0));
    };
    let graph = serde_json::from_str::<Value>(&tip.graph_json).unwrap_or_else(|_| json!({}));
    let cnt = graph
        .get("nodes")
        .and_then(Value::as_array)
        .map_or(0, Vec::len);
    Ok((Some(tip.ckpt_id), cnt))
}

pub(crate) fn insert_checkpoint_in_tx(
    conn: &Connection,
    req: &CreateCheckpointParams,
) -> StorageResult<Value> {
    let clean_diary = req.diary_id.replace('\0', "").trim().to_owned();
    if clean_diary.is_empty() {
        return Err(StorageError::BadRequest(
            "diary_id 不能为空或包含空字符".to_owned(),
        ));
    }
    let clean_parent = match req.parent_ckpt_id.as_deref() {
        None => None,
        Some(p) if p.contains('\0') => {
            return Err(StorageError::BadRequest("parent_ckpt_id 不合法".to_owned()));
        }
        Some(p) => {
            let t = p.trim();
            (!t.is_empty()).then(|| t.to_owned())
        }
    };

    let trigger = if VALID_TRIGGERS.contains(&req.trigger_kind.as_str()) {
        req.trigger_kind.as_str()
    } else {
        "text_milestone"
    };
    let focus_node = req
        .focus_node_id
        .as_deref()
        .map(|s| s.replace('\0', "").trim().to_owned())
        .filter(|s| !s.is_empty());
    let clean_branch_in = req
        .branch_name
        .as_deref()
        .map(|s| s.replace('\0', "").trim().to_owned())
        .unwrap_or_default();

    let normalized_graph = normalize_graph_state(&req.graph);
    let graph_json = serde_json::to_string(&normalized_graph)?;
    let metrics_obj = if req.metrics.is_object() {
        req.metrics.clone()
    } else {
        json!({})
    };
    let metrics_json = serde_json::to_string(&metrics_obj)?;

    let mut resolved_branch = if clean_branch_in.is_empty() {
        "main".to_owned()
    } else {
        clean_branch_in.clone()
    };
    let mut inherited_pinned = req.pinned_rag.clone().unwrap_or_default();
    let mut resolved_profile = req
        .profile_snapshot
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned);
    let mut parent_logical_seq = 0i64;

    if let Some(ref pid) = clean_parent {
        let parent_opt = conn
            .query_row(
                "SELECT diary_id, branch_name, pinned_rag_json, profile_snapshot, logical_seq
                 FROM thought_checkpoints WHERE ckpt_id = ?1 LIMIT 1",
                params![pid],
                |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                        r.get::<_, Option<String>>(3)?,
                        r.get::<_, Option<i64>>(4)?.unwrap_or(0),
                    ))
                },
            )
            .optional()?;
        let Some((p_diary, p_branch, p_pinned_raw, p_prof, p_seq)) = parent_opt else {
            return Err(StorageError::NotFound(format!("父检查点 {pid} 不存在")));
        };
        if p_diary != clean_diary {
            return Err(StorageError::BadRequest(
                "父检查点不属于当前日记".to_owned(),
            ));
        }
        parent_logical_seq = p_seq;
        if clean_branch_in.is_empty() {
            let sibling_count: i64 = conn.query_row(
                "SELECT COUNT(*) FROM thought_checkpoints WHERE parent_ckpt_id = ?1",
                params![pid],
                |r| r.get(0),
            )?;
            if sibling_count > 0 {
                let distinct_branches: i64 = conn.query_row(
                    "SELECT COUNT(DISTINCT branch_name) FROM thought_checkpoints WHERE diary_id = ?1",
                    params![clean_diary],
                    |r| r.get(0),
                )?;
                resolved_branch = format!("branch-{}", distinct_branches + 1);
            } else {
                resolved_branch = if p_branch.trim().is_empty() {
                    "main".to_owned()
                } else {
                    p_branch
                };
            }
        }
        if req.pinned_rag.is_none() {
            if let Ok(Value::Array(arr)) = serde_json::from_str::<Value>(&p_pinned_raw) {
                inherited_pinned = arr;
            }
        }
        if resolved_profile.is_none() {
            resolved_profile = p_prof;
        }
    } else {
        let prior_active: Option<i64> = conn
            .query_row(
                "SELECT 1 FROM thought_checkpoints WHERE diary_id = ?1 AND status = 'active' LIMIT 1",
                params![clean_diary],
                |r| r.get(0),
            )
            .optional()?;
        if prior_active.is_some() {
            if clean_branch_in.is_empty() {
                let distinct_branches: i64 = conn.query_row(
                    "SELECT COUNT(DISTINCT branch_name) FROM thought_checkpoints WHERE diary_id = ?1",
                    params![clean_diary],
                    |r| r.get(0),
                )?;
                resolved_branch = format!("branch-{}", (distinct_branches + 1).max(2));
            }
            conn.execute(
                "UPDATE thought_checkpoints
                 SET status = 'archived',
                     archive_note = COALESCE(archive_note, '重置或重写前自动归档')
                 WHERE diary_id = ?1 AND status = 'active'",
                params![clean_diary],
            )?;
        }
    }

    let pinned_json = serde_json::to_string(&inherited_pinned)?;
    let logical_seq = next_checkpoint_logical_seq_conn(conn, &clean_diary, parent_logical_seq)?;
    let id_hex = Uuid::new_v4().simple().to_string();
    let ckpt_id = format!("ckpt-{}", &id_hex[..12]);
    let created_at = now_utc_iso();

    conn.execute(
        "INSERT INTO thought_checkpoints(
           ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
           diary_body_snapshot, graph_json, pinned_rag_json, prefix_pinned_rag_json,
           archive_note, metrics_json, profile_snapshot,
           trigger_kind, focus_node_id, logical_seq, created_at
         ) VALUES (?1, ?2, ?3, ?4, 'active', ?5, ?6, ?7, ?8, NULL, ?9, ?10, ?11, ?12, ?13, ?14)",
        params![
            ckpt_id,
            clean_diary,
            clean_parent,
            resolved_branch,
            req.diary_body_snapshot,
            graph_json,
            pinned_json,
            pinned_json,
            metrics_json,
            resolved_profile,
            trigger,
            focus_node,
            logical_seq,
            created_at
        ],
    )?;

    if clean_diary.starts_with("board-") {
        conn.execute(
            "UPDATE thinking_boards SET updated_at = MAX(updated_at, ?1) WHERE board_id = ?2",
            params![created_at, clean_diary],
        )?;
    }

    let row = conn.query_row(
        "SELECT * FROM thought_checkpoints WHERE ckpt_id = ?1 LIMIT 1",
        params![ckpt_id],
        StoredCheckpointRow::from_row,
    )?;
    Ok(row.to_json(false))
}

pub(crate) fn load_checkpoints_ordered_conn(
    conn: &Connection,
    diary_id: &str,
) -> StorageResult<Vec<StoredCheckpointRow>> {
    let mut stmt = conn.prepare(
        "SELECT * FROM thought_checkpoints
         WHERE diary_id = ?1
         ORDER BY
           CASE WHEN logical_seq > 0 THEN 0 ELSE 1 END ASC,
           logical_seq ASC,
           created_at ASC,
           rowid ASC",
    )?;
    let rows = stmt.query_map(params![diary_id], StoredCheckpointRow::from_row)?;
    rows.collect::<Result<Vec<_>, _>>().map_err(Into::into)
}

impl StorageEngine {
    /// Creates a new checkpoint with monotonic `logical_seq` and parent-chain validation.
    pub fn create_checkpoint(&self, req: &CreateCheckpointParams) -> StorageResult<Value> {
        self.with_write_tx(|conn| insert_checkpoint_in_tx(conn, req))
    }

    /// Updates a checkpoint's `graph_json` in place (used for layout-only coordinate locks).
    pub fn update_checkpoint_graph_in_place(
        &self,
        ckpt_id: &str,
        graph: &Value,
    ) -> StorageResult<()> {
        let normalized = normalize_graph_state(graph);
        let graph_json = serde_json::to_string(&normalized)?;
        self.with_write_tx(|conn| {
            conn.execute(
                "UPDATE thought_checkpoints SET graph_json = ?1 WHERE ckpt_id = ?2",
                params![graph_json, ckpt_id],
            )?;
            Ok(())
        })
    }

    /// Lists all checkpoints for `diary_id` ordered monotonically by `logical_seq`.
    ///
    /// Matches `server/thinking_graph.py::list_checkpoints`: when `summary_only` is `true`,
    /// the latest active checkpoint still returns its full `graph` and `diary_body_snapshot`
    /// (`summary_only: false`) while non-active checkpoints return lightweight summaries.
    pub fn list_checkpoints(
        &self,
        diary_id: &str,
        summary_only: bool,
    ) -> StorageResult<Vec<Value>> {
        self.with_reader(|conn| {
            let active_id = if summary_only {
                select_latest_active_checkpoint_row_conn(conn, diary_id)?.map(|r| r.ckpt_id)
            } else {
                None
            };
            let rows = load_checkpoints_ordered_conn(conn, diary_id)?;
            Ok(rows
                .into_iter()
                .map(|r| {
                    let summarize =
                        summary_only && active_id.as_deref() != Some(r.ckpt_id.as_str());
                    r.to_json(summarize)
                })
                .collect())
        })
    }

    /// Reads the latest active checkpoint for `diary_id` together with total checkpoint count.
    pub fn get_latest_active_checkpoint(
        &self,
        diary_id: &str,
    ) -> StorageResult<(Option<Value>, usize)> {
        self.with_reader(|conn| {
            let total_i64: i64 = conn.query_row(
                "SELECT COUNT(*) FROM thought_checkpoints WHERE diary_id = ?1",
                params![diary_id],
                |r| r.get(0),
            )?;
            let tip =
                select_latest_active_checkpoint_row_conn(conn, diary_id)?.map(|r| r.to_json(false));
            Ok((tip, usize::try_from(total_i64).unwrap_or(0)))
        })
    }

    /// Fetches a single checkpoint by `ckpt_id`.
    pub fn get_checkpoint(&self, ckpt_id: &str) -> StorageResult<Option<Value>> {
        self.with_reader(|conn| {
            conn.query_row(
                "SELECT * FROM thought_checkpoints WHERE ckpt_id = ?1 LIMIT 1",
                params![ckpt_id],
                StoredCheckpointRow::from_row,
            )
            .optional()
            .map(|opt| opt.map(|r| r.to_json(false)))
            .map_err(Into::into)
        })
    }
}
