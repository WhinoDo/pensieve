//! Listing and atomic resolution for `lite_sync_conflicts` (`migration 29`).

use rusqlite::params;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::checkpoints_repo::{
    activate_checkpoint_branch_in_tx, insert_checkpoint_in_tx,
    select_latest_active_checkpoint_row_conn, CreateCheckpointParams,
};
use crate::error::{StorageError, StorageResult};
pub(crate) use crate::lite_sync_conflict_row::{
    compute_live_desktop_snapshot, serialize_conflict_row, upsert_open_conflict_in_tx,
    UpsertConflictSpec,
};
pub use crate::lite_sync_digests::{board_content_digest, graph_state_digest};
use crate::lite_sync_preview::preserve_desktop_ui_fields;
use crate::migrations::{now_utc_iso, table_exists};
use crate::pool::StorageEngine;
use crate::thinking_boards_repo::{
    normalize_board_body, normalize_board_title, normalize_optional_tag,
};

/// Request parameters for [`StorageEngine::resolve_lite_sync_conflict`].
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct ResolveLiteConflictParams {
    pub resolution: String,
    pub expected_conflict_revision: Option<String>,
    pub expected_desktop_state_token: Option<String>,
    pub expected_desktop_digest: Option<String>,
    pub expected_desktop_ckpt_id: Option<String>,
    pub expected_desktop_graph_digest: Option<String>,
    pub title: Option<String>,
    pub body: Option<String>,
    pub mood: Option<String>,
    pub energy: Option<String>,
    pub graph: Option<Value>,
}

impl StorageEngine {
    /// Counts open offline Lite-sync conflicts.
    pub fn count_open_lite_sync_conflicts(&self) -> StorageResult<usize> {
        self.with_reader(|conn| {
            if !table_exists(conn, "lite_sync_conflicts")? {
                return Ok(0);
            }
            let cnt: i64 = conn.query_row(
                "SELECT COUNT(*) FROM lite_sync_conflicts WHERE status = 'open'",
                [],
                |r| r.get(0),
            )?;
            Ok(usize::try_from(cnt).unwrap_or(0))
        })
    }

    /// Lists offline Lite-sync conflicts (`open`, `resolved`, or `all`).
    pub fn list_lite_sync_conflicts(
        &self,
        status: &str,
        board_id: Option<&str>,
        limit: Option<usize>,
        offset: usize,
        include_body: bool,
    ) -> StorageResult<Value> {
        self.with_reader(|conn| {
            if !table_exists(conn, "lite_sync_conflicts")? {
                return Ok(json!({
                    "conflicts": [],
                    "open_count": 0,
                    "duplicate_candidates": [],
                }));
            }
            let open_cnt: i64 = conn.query_row(
                "SELECT COUNT(*) FROM lite_sync_conflicts WHERE status = 'open'",
                [],
                |r| r.get(0),
            )?;

            let mut sql = String::from("SELECT * FROM lite_sync_conflicts WHERE 1=1");
            let mut sql_vals: Vec<rusqlite::types::Value> = Vec::new();
            let mut idx = 1usize;
            if status != "all" {
                sql.push_str(&format!(" AND status = ?{idx}"));
                sql_vals.push(rusqlite::types::Value::Text(status.to_owned()));
                idx += 1;
            }
            if let Some(bid) = board_id.map(str::trim).filter(|s| !s.is_empty()) {
                sql.push_str(&format!(" AND target_board_id = ?{idx}"));
                sql_vals.push(rusqlite::types::Value::Text(bid.to_owned()));
            }
            sql.push_str(" ORDER BY updated_at DESC, rowid DESC");
            if let Some(lim) = limit {
                sql.push_str(&format!(" LIMIT {} OFFSET {}", lim.min(500), offset));
            } else if offset > 0 {
                sql.push_str(&format!(" LIMIT -1 OFFSET {offset}"));
            }

            let mut stmt = conn.prepare(&sql)?;
            let mut rows = stmt.query(rusqlite::params_from_iter(sql_vals))?;
            let mut items = Vec::new();
            while let Some(r) = rows.next()? {
                items.push(serialize_conflict_row(conn, r, include_body)?);
            }
            Ok(json!({
                "conflicts": items,
                "open_count": open_cnt,
                "duplicate_candidates": [],
            }))
        })
    }

    /// Atomically resolves an open `lite_sync_conflicts` record (`keep_desktop`, `accept_lite`, `merged`).
    pub fn resolve_lite_sync_conflict(
        &self,
        conflict_id: &str,
        req: &ResolveLiteConflictParams,
    ) -> StorageResult<Value> {
        let clean_cid = conflict_id.trim();
        if clean_cid.is_empty() {
            return Err(StorageError::NotFound("离线同步冲突不存在".to_owned()));
        }
        if !matches!(
            req.resolution.as_str(),
            "keep_desktop" | "accept_lite" | "merged" | "bind_existing" | "keep_separate"
        ) {
            return Err(StorageError::Conflict(format!(
                "不支持的冲突解决策略：{}",
                req.resolution
            )));
        }

        self.with_write_tx(|conn| {
            let current = {
                let mut stmt = conn.prepare(
                    "SELECT * FROM lite_sync_conflicts WHERE conflict_id = ?1 LIMIT 1",
                )?;
                let mut rows = stmt.query(params![clean_cid])?;
                let Some(r) = rows.next()? else {
                    return Err(StorageError::NotFound(format!(
                        "离线同步冲突 {clean_cid} 不存在"
                    )));
                };
                serialize_conflict_row(conn, r, true)?
            };

            if current.get("status").and_then(Value::as_str) != Some("open") {
                return Err(StorageError::Conflict("该冲突已解决，请勿重复提交".to_owned()));
            }
            if let Some(ref exp_rev) = req.expected_conflict_revision {
                if current.get("conflict_revision").and_then(Value::as_str) != Some(exp_rev.as_str())
                {
                    return Err(StorageError::Conflict(
                        "冲突内容已更新，请刷新后重新确认".to_owned(),
                    ));
                }
            }
            if let Some(ref exp_tok) = req.expected_desktop_state_token {
                if current.get("desktop_state_token").and_then(Value::as_str)
                    != Some(exp_tok.as_str())
                {
                    return Err(StorageError::Conflict(
                        "桌面画板在解决前已被修改，请刷新后重试".to_owned(),
                    ));
                }
            }
            if let Some(ref exp_dig) = req.expected_desktop_digest {
                if current
                    .get("current_desktop_digest")
                    .and_then(Value::as_str)
                    != Some(exp_dig.as_str())
                {
                    return Err(StorageError::Conflict(
                        "桌面正文摘要不匹配，请刷新后重试".to_owned(),
                    ));
                }
            }
            if let Some(ref exp_gdig) = req.expected_desktop_graph_digest {
                if current
                    .get("current_desktop_graph_digest")
                    .and_then(Value::as_str)
                    != Some(exp_gdig.as_str())
                {
                    return Err(StorageError::Conflict(
                        "桌面图谱摘要不匹配，请刷新后重试".to_owned(),
                    ));
                }
            }

            let store_key = current
                .get("store_key")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            let source_board_id = current
                .get("source_board_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            let target_board_id = current
                .get("target_board_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            let ts = now_utc_iso();

            let mut active_ckpt_id = current
                .get("current_desktop_ckpt_id")
                .and_then(Value::as_str)
                .map(str::to_owned);

            match req.resolution.as_str() {
                "accept_lite" => {
                    let s_title =
                        normalize_board_title(current.get("source_title").and_then(Value::as_str))?;
                    let s_body =
                        normalize_board_body(current.get("source_body").and_then(Value::as_str))?;
                    let s_mood =
                        normalize_optional_tag(current.get("source_mood").and_then(Value::as_str))?;
                    let s_energy = normalize_optional_tag(
                        current.get("source_energy").and_then(Value::as_str),
                    )?;
                    conn.execute(
                        "UPDATE thinking_boards
                         SET title = ?1, body = ?2, mood = ?3, energy = ?4, updated_at = ?5
                         WHERE board_id = ?6",
                        params![s_title, s_body, s_mood, s_energy, ts, target_board_id],
                    )?;
                    if let Some(src_cid) = current.get("source_ckpt_id").and_then(Value::as_str) {
                        let (activated, _) = activate_checkpoint_branch_in_tx(
                            conn,
                            &target_board_id,
                            src_cid,
                            true,
                            None,
                        )?;
                        active_ckpt_id = Some(activated.ckpt_id);
                    }
                }
                "merged" => {
                    let m_title = normalize_board_title(
                        req.title
                            .as_deref()
                            .or_else(|| current.get("source_title").and_then(Value::as_str)),
                    )?;
                    let m_body = normalize_board_body(
                        req.body
                            .as_deref()
                            .or_else(|| current.get("source_body").and_then(Value::as_str)),
                    )?;
                    let m_mood = normalize_optional_tag(req.mood.as_deref())?;
                    let m_energy = normalize_optional_tag(req.energy.as_deref())?;
                    conn.execute(
                        "UPDATE thinking_boards
                         SET title = ?1, body = ?2, mood = ?3, energy = ?4, updated_at = ?5
                         WHERE board_id = ?6",
                        params![m_title, m_body, m_mood, m_energy, ts, target_board_id],
                    )?;
                    let raw_merged_graph = req
                        .graph
                        .clone()
                        .unwrap_or_else(|| json!({ "nodes": [], "edges": [] }));
                    let desktop_graph = select_latest_active_checkpoint_row_conn(conn, &target_board_id)?
                        .and_then(|row| serde_json::from_str::<Value>(&row.graph_json).ok())
                        .unwrap_or_else(|| json!({ "nodes": [], "edges": [] }));
                    let merged_graph = preserve_desktop_ui_fields(&raw_merged_graph, &desktop_graph);
                    let created = insert_checkpoint_in_tx(
                        conn,
                        &CreateCheckpointParams {
                            diary_id: target_board_id.clone(),
                            parent_ckpt_id: active_ckpt_id,
                            diary_body_snapshot: m_body,
                            graph: merged_graph,
                            pinned_rag: None,
                            branch_name: None,
                            metrics: json!({ "source": "lite_conflict_merged", "conflict_id": clean_cid }),
                            profile_snapshot: None,
                            trigger_kind: "manual".to_owned(),
                            focus_node_id: None,
                        },
                    )?;
                    active_ckpt_id = created
                        .get("ckpt_id")
                        .and_then(Value::as_str)
                        .map(str::to_owned);
                }
                _ => {}
            }

            let (_, final_d_digest, final_ckpt, final_g_digest, _) =
                compute_live_desktop_snapshot(conn, &target_board_id)?;
            if final_ckpt.is_some() {
                active_ckpt_id = final_ckpt;
            }
            let src_digest = current
                .get("source_digest")
                .and_then(Value::as_str)
                .unwrap_or("");
            let src_g_digest = current
                .get("source_graph_digest")
                .and_then(Value::as_str)
                .unwrap_or("");
            conn.execute(
                "UPDATE lite_sync_ledger
                 SET last_source_digest = ?1, last_source_graph_digest = ?2,
                     last_target_digest = ?3, last_target_graph_digest = ?4, updated_at = ?5
                 WHERE store_key = ?6 AND source_board_id = ?7",
                params![
                    src_digest,
                    src_g_digest,
                    final_d_digest,
                    final_g_digest,
                    ts,
                    store_key,
                    source_board_id
                ],
            )?;
            conn.execute(
                "UPDATE lite_sync_conflicts
                 SET status = 'resolved', resolution = ?1, resolved_at = ?2, updated_at = ?2
                 WHERE conflict_id = ?3",
                params![req.resolution, ts, clean_cid],
            )?;

            let resolved_item = {
                let mut stmt = conn.prepare(
                    "SELECT * FROM lite_sync_conflicts WHERE conflict_id = ?1 LIMIT 1",
                )?;
                let mut rows = stmt.query(params![clean_cid])?;
                let r = rows
                    .next()?
                    .ok_or_else(|| StorageError::NotFound("冲突记录读取失败".to_owned()))?;
                serialize_conflict_row(conn, r, true)?
            };

            Ok(json!({
                "conflict": resolved_item,
                "target_board_id": target_board_id,
                "active_ckpt_id": active_ckpt_id,
            }))
        })
    }
}
