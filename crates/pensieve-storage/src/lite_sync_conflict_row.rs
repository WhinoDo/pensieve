//! Row serialization and open-conflict upsert helpers for `lite_sync_conflicts`.

use pensieve_domain::{canonical_json, sha256_hex};
use rusqlite::{params, Connection, OptionalExtension, Row};
use serde_json::{json, Value};
use uuid::Uuid;

use crate::checkpoints_repo::select_latest_active_checkpoint_row_conn;
use crate::error::StorageResult;
use crate::lite_sync_digests::{board_content_digest, graph_state_digest};

pub(crate) struct UpsertConflictSpec<'a> {
    pub store_key: &'a str,
    pub source_board_id: &'a str,
    pub target_board_id: &'a str,
    pub source_title: &'a str,
    pub source_body: &'a str,
    pub source_mood: Option<&'a str>,
    pub source_energy: Option<&'a str>,
    pub source_version: i64,
    pub source_digest: &'a str,
    pub source_graph_digest: &'a str,
    pub source_ckpt_id: Option<&'a str>,
    pub desktop_ckpt_id: Option<&'a str>,
    pub desktop_digest: &'a str,
    pub desktop_graph_digest: &'a str,
    pub now: &'a str,
}

pub(crate) fn upsert_open_conflict_in_tx(
    conn: &Connection,
    spec: &UpsertConflictSpec<'_>,
) -> StorageResult<String> {
    let existing_id: Option<String> = conn
        .query_row(
            "SELECT conflict_id FROM lite_sync_conflicts
             WHERE store_key = ?1 AND source_board_id = ?2 AND reason = 'both_modified' AND status = 'open'
             ORDER BY updated_at DESC LIMIT 1",
            params![spec.store_key, spec.source_board_id],
            |r| r.get(0),
        )
        .optional()?;

    if let Some(cid) = existing_id {
        conn.execute(
            "UPDATE lite_sync_conflicts
             SET target_board_id = ?1, source_title = ?2, source_body = ?3,
                 source_mood = ?4, source_energy = ?5, source_version = ?6,
                 source_digest = ?7, source_graph_digest = ?8,
                 source_ckpt_id = COALESCE(?9, source_ckpt_id),
                 desktop_ckpt_id = COALESCE(?10, desktop_ckpt_id),
                 desktop_digest = ?11, desktop_graph_digest = ?12, updated_at = ?13
             WHERE conflict_id = ?14",
            params![
                spec.target_board_id,
                spec.source_title,
                spec.source_body,
                spec.source_mood,
                spec.source_energy,
                spec.source_version.max(0),
                spec.source_digest,
                spec.source_graph_digest,
                spec.source_ckpt_id,
                spec.desktop_ckpt_id,
                spec.desktop_digest,
                spec.desktop_graph_digest,
                spec.now,
                cid
            ],
        )?;
        return Ok(cid);
    }

    let id_hex = Uuid::new_v4().simple().to_string();
    let cid = format!("lsc-{}", &id_hex[..12]);
    conn.execute(
        "INSERT INTO lite_sync_conflicts(
           conflict_id, store_key, source_board_id, target_board_id,
           reason, status, resolution,
           source_title, source_body, source_mood, source_energy,
           source_version, source_digest, source_graph_digest,
           source_ckpt_id, desktop_ckpt_id, desktop_digest, desktop_graph_digest,
           details_json, created_at, updated_at, resolved_at
         ) VALUES (?1, ?2, ?3, ?4, 'both_modified', 'open', NULL,
                   ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, '{}', ?16, ?16, NULL)",
        params![
            cid,
            spec.store_key,
            spec.source_board_id,
            spec.target_board_id,
            spec.source_title,
            spec.source_body,
            spec.source_mood,
            spec.source_energy,
            spec.source_version.max(0),
            spec.source_digest,
            spec.source_graph_digest,
            spec.source_ckpt_id,
            spec.desktop_ckpt_id,
            spec.desktop_digest,
            spec.desktop_graph_digest,
            spec.now
        ],
    )?;
    Ok(cid)
}

pub(crate) fn compute_live_desktop_snapshot(
    conn: &Connection,
    target_board_id: &str,
) -> StorageResult<(bool, String, Option<String>, String, String)> {
    let b_opt = conn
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
    let (exists, d_digest, ckpt_id, g_digest) = if let Some((t, b, m, e)) = b_opt {
        let dd = board_content_digest(&t, &b, m.as_deref(), e.as_deref());
        let tip = select_latest_active_checkpoint_row_conn(conn, target_board_id)?;
        let cid = tip.as_ref().map(|x| x.ckpt_id.clone());
        let gd = tip
            .and_then(|x| serde_json::from_str::<Value>(&x.graph_json).ok())
            .map_or_else(String::new, |g| graph_state_digest(&g));
        (true, dd, cid, gd)
    } else {
        (false, String::new(), None, String::new())
    };
    let tok_canon = canonical_json(&json!({
        "board_exists": exists,
        "desktop_ckpt_id": ckpt_id,
        "desktop_digest": d_digest,
        "desktop_graph_digest": g_digest,
        "target_board_id": target_board_id,
    }))
    .unwrap_or_default();
    let token = format!("dst-{}", &sha256_hex(tok_canon.as_bytes())[..24]);
    Ok((exists, d_digest, ckpt_id, g_digest, token))
}

pub(crate) fn serialize_conflict_row(
    conn: &Connection,
    r: &Row<'_>,
    include_body: bool,
) -> StorageResult<Value> {
    let cid: String = r.get("conflict_id")?;
    let store_key: String = r.get("store_key")?;
    let source_board_id: String = r.get("source_board_id")?;
    let target_board_id: String = r.get("target_board_id")?;
    let reason: String = r.get("reason")?;
    let status: String = r.get("status")?;
    let resolution: Option<String> = r.get("resolution")?;
    let source_title: String = r.get("source_title")?;
    let source_body: String = r.get("source_body")?;
    let source_mood: Option<String> = r.get("source_mood")?;
    let source_energy: Option<String> = r.get("source_energy")?;
    let source_version: i64 = r.get("source_version")?;
    let source_digest: String = r.get("source_digest")?;
    let source_graph_digest: String = r.get("source_graph_digest")?;
    let source_ckpt_id: Option<String> = r.get("source_ckpt_id")?;
    let desktop_ckpt_id: Option<String> = r.get("desktop_ckpt_id")?;
    let desktop_digest: String = r.get("desktop_digest")?;
    let desktop_graph_digest: String = r.get("desktop_graph_digest")?;
    let details_raw: String = r.get("details_json")?;
    let created_at: String = r.get("created_at")?;
    let updated_at: String = r.get("updated_at")?;
    let resolved_at: Option<String> = r.get("resolved_at")?;

    let rev_canon = canonical_json(&json!({
        "conflict_id": cid,
        "details_json": details_raw,
        "reason": reason,
        "source_ckpt_id": source_ckpt_id,
        "source_digest": source_digest,
        "source_graph_digest": source_graph_digest,
        "source_title": source_title,
        "source_version": source_version,
        "status": status,
        "target_board_id": target_board_id,
        "updated_at": updated_at,
    }))
    .unwrap_or_default();
    let conflict_revision = format!("rev-{}", &sha256_hex(rev_canon.as_bytes())[..24]);
    let (_, cur_d_digest, cur_ckpt_id, cur_g_digest, state_tok) =
        compute_live_desktop_snapshot(conn, &target_board_id)?;
    let details = serde_json::from_str::<Value>(&details_raw)
        .ok()
        .filter(Value::is_object)
        .unwrap_or_else(|| json!({}));
    let allowed = if status == "open" {
        if reason == "both_modified" {
            json!(["keep_desktop", "accept_lite", "merged"])
        } else {
            json!(["bind_existing", "keep_separate"])
        }
    } else {
        json!([])
    };

    Ok(json!({
        "conflict_id": cid,
        "conflict_revision": conflict_revision,
        "store_key": store_key,
        "source_board_id": source_board_id,
        "target_board_id": target_board_id,
        "reason": reason,
        "status": status,
        "resolution": resolution,
        "allowed_resolutions": allowed,
        "source_title": source_title,
        "source_body": if include_body { source_body } else { String::new() },
        "source_mood": source_mood,
        "source_energy": source_energy,
        "source_version": source_version,
        "source_digest": source_digest,
        "source_graph_digest": source_graph_digest,
        "source_ckpt_id": source_ckpt_id,
        "desktop_ckpt_id": desktop_ckpt_id,
        "desktop_digest": desktop_digest,
        "desktop_graph_digest": desktop_graph_digest,
        "current_desktop_ckpt_id": cur_ckpt_id,
        "current_desktop_digest": cur_d_digest,
        "current_desktop_graph_digest": cur_g_digest,
        "desktop_state_token": state_tok,
        "details": details,
        "created_at": created_at,
        "updated_at": updated_at,
        "resolved_at": resolved_at,
    }))
}
