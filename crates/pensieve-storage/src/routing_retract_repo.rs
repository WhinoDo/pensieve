//! Batch review/training authorization, 30s noise-prune auto-retraction, and companion
//! checkpoint capture hooks (`pin-reference`, `rollback`) for `thinking_routing_cases`.

use std::collections::{HashMap, HashSet};

use chrono::{DateTime, NaiveDateTime, Utc};
use pensieve_domain::{sha256_hex, MOBILE_SYNC_DEFAULT_OWNER};
use rusqlite::params;
use serde_json::{json, Map, Value};

use crate::error::{StorageError, StorageResult};
use crate::migrations::now_utc_iso;
use crate::pool::StorageEngine;
use crate::routing_repo::conflict_code;
use crate::routing_status_repo::{
    compute_routing_summary, row_to_routing_case, LightRoutingRow, ROUTING_CASE_JOINED_SELECT,
};
use crate::routing_validation::{clean_text, DEFAULT_PRUNE_RETRACT_WINDOW_SECONDS};

fn parse_iso_utc(raw: &str) -> Option<DateTime<Utc>> {
    let cleaned = raw.trim();
    if let Ok(dt) = DateTime::parse_from_rfc3339(cleaned) {
        return Some(dt.with_timezone(&Utc));
    }
    for fmt in ["%Y-%m-%dT%H:%M:%S%.f", "%Y-%m-%dT%H:%M:%S"] {
        if let Ok(ndt) = NaiveDateTime::parse_from_str(cleaned, fmt) {
            return Some(ndt.and_utc());
        }
    }
    None
}

/// Parameters for `POST /api/thinking/routing-cases/batch-review`.
#[derive(Debug, Clone)]
pub struct BatchReviewRoutingCasesParams {
    pub case_ids: Vec<String>,
    pub action: String,
    pub training_authorized: bool,
    pub expected_versions: Option<HashMap<String, i64>>,
    pub include_noise_prune: bool,
}

/// Parameters for `POST /api/thinking/routing-cases/retract-prune`.
#[derive(Debug, Clone)]
pub struct RetractNoisePruneParams {
    pub diary_id: String,
    pub trigger_action: String,
    pub quote: Option<String>,
    pub quote_hash: Option<String>,
    pub node_id: Option<String>,
    pub parent_node_id: Option<String>,
    pub issue_node_id: Option<String>,
    pub window_seconds: i64,
    pub match_diary_window: bool,
    pub now_override: Option<String>,
}

impl Default for RetractNoisePruneParams {
    fn default() -> Self {
        Self {
            diary_id: String::new(),
            trigger_action: "regenerate".to_owned(),
            quote: None,
            quote_hash: None,
            node_id: None,
            parent_node_id: None,
            issue_node_id: None,
            window_seconds: DEFAULT_PRUNE_RETRACT_WINDOW_SECONDS,
            match_diary_window: false,
            now_override: None,
        }
    }
}

impl StorageEngine {
    /// Atomically batch-reviews or updates training authorization on up to 200 routing cases.
    pub fn batch_review_routing_cases(
        &self,
        req: &BatchReviewRoutingCasesParams,
    ) -> StorageResult<Value> {
        if req.case_ids.len() > 200 {
            return Err(StorageError::UnprocessableEntity(
                "单次批量审核最多支持 200 条案例".to_owned(),
            ));
        }
        let mut seen = HashSet::new();
        let mut unique_ids = Vec::new();
        for cid in &req.case_ids {
            let trimmed = cid.trim();
            if !trimmed.is_empty() && seen.insert(trimmed.to_owned()) {
                unique_ids.push(trimmed.to_owned());
            }
        }
        if unique_ids.is_empty() {
            return Err(StorageError::UnprocessableEntity(
                "case_ids 不能为空".to_owned(),
            ));
        }
        if unique_ids.len() > 200 {
            return Err(StorageError::UnprocessableEntity(
                "单次批量审核最多支持 200 条案例".to_owned(),
            ));
        }
        if !matches!(
            req.action.as_str(),
            "approve" | "reject" | "revoke" | "authorize_training" | "revoke_training"
        ) {
            return Err(StorageError::UnprocessableEntity(format!(
                "不支持的批量审核动作：{:?}",
                req.action
            )));
        }

        let now = now_utc_iso();
        let placeholders = (0..unique_ids.len())
            .map(|i| format!("?{}", i + 2))
            .collect::<Vec<_>>()
            .join(",");

        self.with_write_tx(|conn| {
            let preload_sql = format!(
                "SELECT r.case_id, r.case_version, r.status, r.signal_kind,
                        r.context_meta_json, COALESCE(d.withdrawn, 0) AS diary_withdrawn
                 FROM thinking_routing_cases r
                 LEFT JOIN diaries d ON (
                     d.id = r.diary_id
                     OR (
                         r.diary_id GLOB 'diary-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                         AND d.diary_date = substr(r.diary_id, 7)
                     )
                 )
                 WHERE r.owner_id = ?1 AND r.case_id IN ({placeholders})"
            );
            let mut param_values: Vec<rusqlite::types::Value> =
                Vec::with_capacity(unique_ids.len() + 1);
            param_values.push(rusqlite::types::Value::Text(
                MOBILE_SYNC_DEFAULT_OWNER.to_owned(),
            ));
            for cid in &unique_ids {
                param_values.push(rusqlite::types::Value::Text(cid.clone()));
            }
            let mut preload_stmt = conn.prepare(&preload_sql)?;
            let preloaded: HashMap<String, (i64, String, String, String, bool)> = preload_stmt
                .query_map(rusqlite::params_from_iter(param_values.iter()), |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        (
                            r.get::<_, i64>(1)?,
                            r.get::<_, String>(2)?,
                            r.get::<_, String>(3)?,
                            r.get::<_, Option<String>>(4)?
                                .unwrap_or_else(|| "{}".to_owned()),
                            r.get::<_, i64>(5)? != 0,
                        ),
                    ))
                })?
                .collect::<Result<HashMap<_, _>, _>>()?;

            let mut updates: Vec<(String, i64, String, i64, String)> =
                Vec::with_capacity(unique_ids.len());
            let mut audits: Vec<(String, String, String, String)> =
                Vec::with_capacity(unique_ids.len());
            let mut effective_training = false;

            for cid in &unique_ids {
                let Some((cur_ver, cur_status, signal_kind, meta_raw, diary_withdrawn)) =
                    preloaded.get(cid)
                else {
                    return Err(StorageError::NotFound(format!("路由案例 {cid} 不存在")));
                };
                if let Some(ref exp_map) = req.expected_versions {
                    if let Some(&expected) = exp_map.get(cid) {
                        if expected != *cur_ver {
                            return Err(conflict_code(
                                "case_version_conflict",
                                format!("案例 {cid} 版本已变更，请刷新后重试"),
                            ));
                        }
                    }
                }

                let (target_status, row_auth) = match req.action.as_str() {
                    "approve" => {
                        if signal_kind == "wheel_noise_prune" && !req.include_noise_prune {
                            return Err(conflict_code(
                                "noise_prune_requires_explicit_confirm",
                                "删废卡样本默认不参与一键批量批准，请在抽屉单独确认「确实不用出卡」或「只是模型写差了」",
                            ));
                        }
                        if cur_status == "source_stale" || *diary_withdrawn {
                            return Err(conflict_code(
                                "source_changed",
                                format!("案例 {cid} 来源日记已失效或撤回，无法批准"),
                            ));
                        }
                        ("approved".to_owned(), req.training_authorized)
                    }
                    "reject" => ("rejected".to_owned(), false),
                    "revoke" => ("revoked".to_owned(), false),
                    "authorize_training" => {
                        if cur_status != "approved" {
                            return Err(conflict_code(
                                "needs_approval",
                                format!("必须先批准案例 {cid} 才可开启训练授权"),
                            ));
                        }
                        if *diary_withdrawn {
                            return Err(conflict_code(
                                "source_changed",
                                format!("案例 {cid} 来源日记已撤回，无法开启训练授权"),
                            ));
                        }
                        ("approved".to_owned(), true)
                    }
                    _ => (cur_status.clone(), false),
                };

                effective_training = row_auth;
                let mut meta: Map<String, Value> = serde_json::from_str::<Value>(meta_raw)
                    .ok()
                    .and_then(|v| v.as_object().cloned())
                    .unwrap_or_default();
                if signal_kind == "wheel_noise_prune" && req.action == "approve" {
                    meta.insert(
                        "prune_resolution".to_owned(),
                        Value::String("confirm_no_card".to_owned()),
                    );
                    meta.remove("retract_reason");
                }
                let next_ver = cur_ver + 1;
                updates.push((
                    target_status,
                    i64::from(row_auth),
                    serde_json::to_string(&Value::Object(meta))?,
                    next_ver,
                    cid.clone(),
                ));
                audits.push((
                    cid.clone(),
                    format!("batch_{}", req.action),
                    cur_ver.to_string(),
                    next_ver.to_string(),
                ));
            }

            {
                let mut upd_stmt = conn.prepare(
                    "UPDATE thinking_routing_cases
                     SET status = ?1,
                         training_authorized = ?2,
                         context_meta_json = ?3,
                         case_version = ?4,
                         updated_at = ?5
                     WHERE case_id = ?6",
                )?;
                for (st, auth_i, meta_json, next_ver, cid) in updates {
                    upd_stmt.execute(params![st, auth_i, meta_json, next_ver, now, cid])?;
                }
            }
            {
                let mut aud_stmt = conn.prepare(
                    "INSERT INTO review_events(target_type, target_id, action, before_ref, after_ref, actor, created_at)
                     VALUES ('thinking_routing_case', ?1, ?2, ?3, ?4, 'user', ?5)",
                )?;
                for (cid, act, before_v, after_v) in audits {
                    aud_stmt.execute(params![cid, act, before_v, after_v, now])?;
                }
            }

            let refresh_sql = format!(
                "{ROUTING_CASE_JOINED_SELECT} WHERE r.owner_id = ?1 AND r.case_id IN ({placeholders})"
            );
            let mut refresh_stmt = conn.prepare(&refresh_sql)?;
            let refreshed_map: HashMap<String, Value> = refresh_stmt
                .query_map(rusqlite::params_from_iter(param_values.iter()), |r| {
                    let v = row_to_routing_case(r)?;
                    let id = v
                        .get("case_id")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_owned();
                    Ok((id, v))
                })?
                .collect::<Result<HashMap<_, _>, _>>()?;

            let updated_cases: Vec<Value> = unique_ids
                .iter()
                .filter_map(|cid| refreshed_map.get(cid).cloned())
                .collect();
            let light_items: Vec<LightRoutingRow> = updated_cases
                .iter()
                .map(LightRoutingRow::from_case_value)
                .collect();

            Ok(json!({
                "updated_count": updated_cases.len(),
                "action": req.action,
                "training_authorized": effective_training,
                "cases": updated_cases,
                "summary": compute_routing_summary(&light_items),
            }))
        })
    }

    /// 30-second self-retraction for recently captured unreviewed `wheel_noise_prune` drafts.
    pub fn retract_recent_noise_prune_cases(
        &self,
        req: &RetractNoisePruneParams,
    ) -> StorageResult<Value> {
        let clean_diary_id = clean_text(Some(&req.diary_id), 128);
        if clean_diary_id.is_empty() {
            return Err(StorageError::UnprocessableEntity(
                "diary_id 不能为空".to_owned(),
            ));
        }
        let bounded_window = req.window_seconds.clamp(1, 300);
        let now_str = req.now_override.clone().unwrap_or_else(now_utc_iso);
        let now_dt = parse_iso_utc(&now_str).unwrap_or_else(Utc::now);

        let clean_quote = clean_text(req.quote.as_deref(), 400);
        let computed_qhash = req
            .quote_hash
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned)
            .unwrap_or_else(|| {
                if clean_quote.is_empty() {
                    String::new()
                } else {
                    sha256_hex(clean_quote.as_bytes())[..16].to_owned()
                }
            });
        let target_ids: HashSet<String> = [
            req.node_id.as_deref(),
            req.parent_node_id.as_deref(),
            req.issue_node_id.as_deref(),
        ]
        .into_iter()
        .flatten()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .collect();
        let has_explicit_selector =
            !clean_quote.is_empty() || !computed_qhash.is_empty() || !target_ids.is_empty();

        self.with_write_tx(|conn| {
            let mut stmt = conn.prepare(
                "SELECT case_id, case_version, updated_at, context_meta_json, evidence_json, source_node_ids_json
                 FROM thinking_routing_cases
                 WHERE owner_id = ?1
                   AND diary_id = ?2
                   AND signal_kind = 'wheel_noise_prune'
                   AND status IN ('draft', 'needs_review')
                   AND training_authorized = 0
                 ORDER BY updated_at DESC, case_id ASC",
            )?;
            let candidates: Vec<(String, i64, String, String, String, String)> = stmt
                .query_map(params![MOBILE_SYNC_DEFAULT_OWNER, clean_diary_id], |r| {
                    Ok((
                        r.get(0)?,
                        r.get(1)?,
                        r.get(2)?,
                        r.get::<_, Option<String>>(3)?
                            .unwrap_or_else(|| "{}".to_owned()),
                        r.get(4)?,
                        r.get(5)?,
                    ))
                })?
                .collect::<Result<Vec<_>, _>>()?;

            let mut retracted_cases = Vec::new();
            let mut retracted_ids = Vec::new();
            let read_sql = format!("{ROUTING_CASE_JOINED_SELECT} WHERE r.case_id = ?1");

            for (cid, cur_ver, updated_at, meta_raw, ev_raw, src_nodes_raw) in candidates {
                let Some(updated_dt) = parse_iso_utc(&updated_at) else {
                    continue;
                };
                let elapsed = (now_dt - updated_dt).num_milliseconds() as f64 / 1000.0;
                #[allow(clippy::cast_precision_loss)]
                if elapsed < -2.0 || elapsed > (bounded_window as f64) {
                    continue;
                }

                let mut meta: Map<String, Value> = serde_json::from_str::<Value>(&meta_raw)
                    .ok()
                    .and_then(|v| v.as_object().cloned())
                    .unwrap_or_default();
                let ev_list: Vec<Value> =
                    serde_json::from_str::<Vec<Value>>(&ev_raw).unwrap_or_default();
                let source_nodes: HashSet<String> =
                    serde_json::from_str::<Vec<String>>(&src_nodes_raw)
                        .unwrap_or_default()
                        .into_iter()
                        .collect();

                let mut matched = false;
                if req.match_diary_window
                    || (!has_explicit_selector && req.trigger_action == "regenerate")
                {
                    matched = true;
                } else {
                    let row_qhash = meta
                        .get("quote_hash")
                        .and_then(Value::as_str)
                        .unwrap_or("");
                    if !computed_qhash.is_empty() && !row_qhash.is_empty() && computed_qhash == row_qhash
                    {
                        matched = true;
                    }
                    if !matched && clean_quote.chars().count() >= 4 {
                        let mut row_quotes: Vec<String> = ev_list
                            .iter()
                            .filter_map(|ev| ev.get("quote").and_then(Value::as_str).map(str::to_owned))
                            .collect();
                        if let Some(qp) = meta.get("quote_preview").and_then(Value::as_str) {
                            row_quotes.push(qp.to_owned());
                        }
                        for rq in row_quotes {
                            let clean_rq = clean_text(Some(&rq), 400);
                            if clean_rq.chars().count() >= 4
                                && (clean_quote.contains(&clean_rq) || clean_rq.contains(&clean_quote))
                            {
                                matched = true;
                                break;
                            }
                        }
                    }
                    if !matched && !target_ids.is_empty() {
                        let mut row_topic_ids = source_nodes;
                        for mk in ["parent_node_id", "issue_node_id"] {
                            if let Some(mv) = meta
                                .get(mk)
                                .and_then(Value::as_str)
                                .map(str::trim)
                                .filter(|s| !s.is_empty())
                            {
                                row_topic_ids.insert(mv.to_owned());
                            }
                        }
                        if target_ids.intersection(&row_topic_ids).next().is_some() {
                            matched = true;
                        }
                    }
                }

                if !matched {
                    continue;
                }

                meta.insert(
                    "retract_reason".to_owned(),
                    Value::String("auto_retracted_rewrite".to_owned()),
                );
                meta.insert(
                    "retracted_by_action".to_owned(),
                    Value::String(req.trigger_action.clone()),
                );
                meta.insert("retracted_at".to_owned(), Value::String(now_str.clone()));
                let next_ver = cur_ver + 1;
                conn.execute(
                    "UPDATE thinking_routing_cases
                     SET status = 'revoked',
                         training_authorized = 0,
                         context_meta_json = ?1,
                         case_version = ?2,
                         updated_at = ?3
                     WHERE case_id = ?4",
                    params![
                        serde_json::to_string(&Value::Object(meta))?,
                        next_ver,
                        now_str,
                        cid,
                    ],
                )?;
                conn.execute(
                    "INSERT INTO review_events(target_type, target_id, action, before_ref, after_ref, actor, created_at)
                     VALUES ('thinking_routing_case', ?1, 'auto_retract_prune', ?2, ?3, 'system', ?4)",
                    params![cid, cur_ver.to_string(), next_ver.to_string(), now_str],
                )?;
                let refreshed = conn.query_row(&read_sql, params![cid], row_to_routing_case)?;
                retracted_ids.push(cid);
                retracted_cases.push(refreshed);
            }

            Ok(json!({
                "retracted": !retracted_cases.is_empty(),
                "retracted_count": retracted_cases.len(),
                "retracted_case_ids": retracted_ids,
                "cases": retracted_cases,
            }))
        })
    }
}
