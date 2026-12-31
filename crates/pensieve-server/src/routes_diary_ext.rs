//! Auxiliary diary routes & template validation (`check_template_submittable`,
//! `/api/diaries/{diary_id}/revisions`, `/api/diaries/{diary_id}/revisions/{revision_id}`,
//! and `/api/diaries/{diary_id}/state`).

use std::sync::Arc;

use axum::extract::{Path as AxumPath, State};
use axum::http::HeaderMap;
use axum::Json;
use chrono::NaiveDate;
use serde::Deserialize;
use serde_json::{json, Value};

use crate::auth::require_session;
use crate::error::{ApiError, AppJson};
use crate::routes_diary::{broadcast_sync_changed, read_sync_head_blocking};
use crate::state::ServerState;

/// Parses a strict `YYYY-MM-DD` calendar date string.
#[must_use]
pub(crate) fn parse_valid_iso_date(raw: &str) -> Option<String> {
    if raw.len() != 10 {
        return None;
    }
    NaiveDate::parse_from_str(raw, "%Y-%m-%d")
        .ok()
        .map(|d| d.format("%Y-%m-%d").to_string())
}

/// Validates required blocks (`【开头】`, `【状态】`, `【内容】`), valid `日期`, and non-empty `【内容】`
/// matching `server/template.py::is_submittable`.
#[must_use]
pub(crate) fn check_template_submittable(text: &str) -> (bool, Vec<String>) {
    if text.trim().is_empty() {
        return (
            false,
            vec![
                "内容为空".to_owned(),
                "缺少有效日期".to_owned(),
                "缺少实际内容".to_owned(),
            ],
        );
    }

    let mut blocks: Vec<(String, Vec<String>)> = Vec::new();
    for raw_line in text.lines() {
        let trimmed = raw_line.trim();
        let header_opt = if let Some(inner) = trimmed
            .strip_prefix('【')
            .and_then(|s| s.strip_suffix('】'))
        {
            Some(inner.trim())
        } else if let Some(md) = trimmed.strip_prefix('#') {
            let without_hashes = md.trim_start_matches('#');
            without_hashes
                .starts_with([' ', '\t'])
                .then(|| without_hashes.trim())
        } else {
            None
        };

        if let Some(h) = header_opt.filter(|s| !s.is_empty()) {
            let canonical = match h.to_ascii_lowercase().as_str() {
                "开头" | "header" | "start" => "开头".to_owned(),
                "状态" | "status" | "state" => "状态".to_owned(),
                "内容" | "content" | "body" => "内容".to_owned(),
                _ => h.to_owned(),
            };
            blocks.push((canonical, Vec::new()));
        } else if let Some((_, lines)) = blocks.last_mut() {
            lines.push(raw_line.to_owned());
        }
    }

    if blocks.is_empty() {
        return (
            false,
            vec!["缺少【开头】【状态】【内容】分块标题".to_owned()],
        );
    }

    let mut problems = Vec::new();
    let mut has_start = false;
    let mut has_status = false;
    let mut has_content = false;
    let mut parsed_date: Option<String> = None;
    let mut content_body = String::new();

    for (name, body_lines) in &blocks {
        match name.as_str() {
            "开头" => {
                has_start = true;
                for ln in body_lines {
                    let s = ln.trim();
                    if let Some((k, v)) = s.split_once('：').or_else(|| s.split_once(':')) {
                        let key = k.trim().to_ascii_lowercase();
                        if matches!(key.as_str(), "日期" | "date") {
                            let val = v.trim();
                            if !val.is_empty() {
                                match parse_valid_iso_date(val) {
                                    Some(valid_d) => parsed_date = Some(valid_d),
                                    None => problems.push("日期格式需是 YYYY-MM-DD".to_owned()),
                                }
                            }
                        }
                    }
                }
            }
            "状态" => has_status = true,
            "内容" => {
                has_content = true;
                content_body = body_lines.join("\n");
            }
            _ => {}
        }
    }

    let mut missing = Vec::new();
    if !has_start {
        missing.push("【开头】");
    }
    if !has_status {
        missing.push("【状态】");
    }
    if !has_content {
        missing.push("【内容】");
    }
    if !missing.is_empty() {
        problems.push(format!("缺少分块：{}", missing.join("、")));
        return (false, problems);
    }
    if parsed_date.is_none() {
        problems.push("缺少有效日期".to_owned());
    }
    if content_body.trim().is_empty() {
        problems.push("【内容】为空，正式整理需要实际文本".to_owned());
        problems.push("缺少实际内容".to_owned());
    }

    let ok = parsed_date.is_some() && !content_body.trim().is_empty();
    (ok, problems)
}

pub(crate) async fn list_revisions(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(diary_id): AxumPath<String>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let revisions = tokio::task::spawn_blocking(move || -> Result<Vec<Value>, ApiError> {
        if storage.get_diary(&diary_id)?.is_none() {
            return Err(ApiError::not_found("日记不存在"));
        }
        let rows = storage.with_reader(|conn| {
            let mut stmt = conn.prepare(
                "SELECT id, diary_id, revision_no, raw_text, body_hash, template_version, template_date, submitted_at
                 FROM diary_revisions WHERE diary_id = ?1 ORDER BY revision_no DESC",
            )?;
            let mapped = stmt
                .query_map([&diary_id], |r| {
                    Ok(json!({
                        "id": r.get::<_, String>(0)?,
                        "diary_id": r.get::<_, String>(1)?,
                        "revision_no": r.get::<_, i64>(2)?,
                        "raw_text": r.get::<_, String>(3)?,
                        "body_hash": r.get::<_, String>(4)?,
                        "template_version": r.get::<_, String>(5)?,
                        "template_date": r.get::<_, Option<String>>(6)?,
                        "submitted_at": r.get::<_, String>(7)?,
                    }))
                })?
                .collect::<Result<Vec<_>, _>>()?;
            Ok(mapped)
        })?;
        Ok(rows)
    })
    .await
    .map_err(|_| ApiError::internal("读取修订历史任务异常中断"))??;
    Ok(Json(json!({ "revisions": revisions })))
}

pub(crate) async fn get_revision_detail(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath((diary_id, revision_id)): AxumPath<(String, String)>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let rev_opt: Option<Value> =
        tokio::task::spawn_blocking(move || -> Result<Option<Value>, ApiError> {
            if storage.get_diary(&diary_id)?.is_none() {
                return Err(ApiError::not_found("日记不存在"));
            }
            let detail = storage.with_reader(|conn| {
                let mut rev_stmt = conn.prepare(
                    "SELECT id, diary_id, revision_no, raw_text, body_hash, template_version, template_date, submitted_at
                     FROM diary_revisions WHERE id = ?1 AND diary_id = ?2",
                )?;
                let mut rev_rows = rev_stmt.query([&revision_id, &diary_id])?;
                let Some(r) = rev_rows.next()? else {
                    return Ok(None);
                };
                let mut rev = json!({
                    "id": r.get::<_, String>(0)?,
                    "diary_id": r.get::<_, String>(1)?,
                    "revision_no": r.get::<_, i64>(2)?,
                    "raw_text": r.get::<_, String>(3)?,
                    "body_hash": r.get::<_, String>(4)?,
                    "template_version": r.get::<_, String>(5)?,
                    "template_date": r.get::<_, Option<String>>(6)?,
                    "submitted_at": r.get::<_, String>(7)?,
                });
                let mut span_stmt = conn.prepare(
                    "SELECT range_start, range_end, origin, suggestion_id, text
                     FROM revision_spans WHERE revision_id = ?1 ORDER BY range_start ASC",
                )?;
                let spans: Vec<Value> = span_stmt
                    .query_map([&revision_id], |sr| {
                        Ok(json!({
                            "range_start": sr.get::<_, i64>(0)?,
                            "range_end": sr.get::<_, i64>(1)?,
                            "origin": sr.get::<_, String>(2)?,
                            "suggestion_id": sr.get::<_, String>(3)?,
                            "text": sr.get::<_, String>(4)?,
                        }))
                    })?
                    .collect::<Result<Vec<_>, _>>()?;
                if let Some(obj) = rev.as_object_mut() {
                    obj.insert("accepted_spans".to_owned(), Value::Array(spans));
                }
                Ok(Some(rev))
            })?;
            Ok(detail)
        })
        .await
        .map_err(|_| ApiError::internal("读取修订详情任务异常中断"))??;

    let revision = rev_opt.ok_or_else(|| ApiError::not_found("修订版本不存在"))?;
    Ok(Json(json!({ "revision": revision })))
}

pub(crate) async fn update_diary_state(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(diary_id): AxumPath<String>,
    AppJson(raw_body): AppJson<Value>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let Some(obj) = raw_body.as_object() else {
        return Err(ApiError::bad_request("请求体必须是 JSON 对象"));
    };

    let clean_field = |key: &str| -> Result<(bool, Option<String>), ApiError> {
        match obj.get(key) {
            None => Ok((false, None)),
            Some(Value::Null) => Ok((true, None)),
            Some(Value::String(s)) => {
                let cleaned = s.replace('\0', "");
                if cleaned.chars().count() > 40 {
                    return Err(ApiError::unprocessable(format!("{key} 超过 40 字符上限")));
                }
                Ok((
                    true,
                    (!cleaned.trim().is_empty()).then(|| cleaned.trim().to_owned()),
                ))
            }
            Some(_) => Err(ApiError::unprocessable(format!(
                "{key} 必须是字符串或 null"
            ))),
        }
    };

    let (upd_mood, mood_val) = clean_field("mood")?;
    let (upd_energy, energy_val) = clean_field("energy")?;
    let (upd_arch, arch_flag) = match obj.get("archived") {
        None => (false, None),
        Some(Value::Null) => (true, Some(false)),
        Some(Value::Bool(b)) => (true, Some(*b)),
        Some(_) => {
            return Err(ApiError::unprocessable("archived 必须是布尔值或 null"));
        }
    };

    let storage = Arc::clone(&state.storage);
    let updated = tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
        if storage.get_diary(&diary_id)?.is_none() {
            return Err(ApiError::not_found("日记不存在"));
        }
        let now = chrono::Utc::now()
            .format("%Y-%m-%dT%H:%M:%S%.6f+00:00")
            .to_string();
        let val = storage.with_write_tx(|conn| {
            let cur: Option<(Option<String>, Option<String>, Option<String>)> = {
                let mut stmt = conn.prepare(
                    "SELECT mood, energy, archived_at FROM diary_states WHERE diary_id = ?1",
                )?;
                let mut rows = stmt.query([&diary_id])?;
                match rows.next()? {
                    Some(r) => Ok::<_, pensieve_storage::StorageError>(Some((
                        r.get(0)?,
                        r.get(1)?,
                        r.get(2)?,
                    ))),
                    None => Ok(None),
                }?
            };
            let (prev_m, prev_e, prev_a) = cur.unwrap_or((None, None, None));
            let next_m = if upd_mood { mood_val } else { prev_m };
            let next_e = if upd_energy { energy_val } else { prev_e };
            let next_a = if upd_arch {
                if arch_flag == Some(true) {
                    prev_a.or_else(|| Some(now.clone()))
                } else {
                    None
                }
            } else {
                prev_a
            };

            if next_m.is_none() && next_e.is_none() && next_a.is_none() {
                conn.execute("DELETE FROM diary_states WHERE diary_id = ?1", [&diary_id])?;
                Ok(json!({
                    "diary_id": diary_id,
                    "mood": null,
                    "energy": null,
                    "archived_at": null,
                    "updated_at": null,
                }))
            } else {
                conn.execute(
                    "INSERT INTO diary_states(diary_id, mood, energy, archived_at, updated_at)
                     VALUES (?1, ?2, ?3, ?4, ?5)
                     ON CONFLICT(diary_id) DO UPDATE SET
                       mood=excluded.mood,
                       energy=excluded.energy,
                       archived_at=excluded.archived_at,
                       updated_at=excluded.updated_at",
                    (&diary_id, &next_m, &next_e, &next_a, &now),
                )?;
                Ok(json!({
                    "diary_id": diary_id,
                    "mood": next_m,
                    "energy": next_e,
                    "archived_at": next_a,
                    "updated_at": now,
                }))
            }
        })?;
        Ok(val)
    })
    .await
    .map_err(|_| ApiError::internal("更新日记状态任务异常中断"))??;

    Ok(Json(updated))
}

#[derive(Debug, Default, Deserialize)]
pub(crate) struct WithdrawDiaryBody {
    reason: Option<String>,
    expected_version: Option<i64>,
}

fn default_purge_scope() -> String {
    "all".to_owned()
}

#[derive(Debug, Deserialize)]
pub(crate) struct PurgeDiaryBody {
    #[serde(default = "default_purge_scope")]
    scope: String,
    #[serde(default)]
    confirm: bool,
    expected_version: Option<i64>,
}

pub(crate) async fn withdraw_diary(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(diary_id): AxumPath<String>,
    AppJson(body): AppJson<WithdrawDiaryBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    if let Some(exp) = body.expected_version {
        if exp < 0 {
            return Err(ApiError::unprocessable("expected_version 需是非负整数"));
        }
    }
    if let Some(ref reason) = body.reason {
        if reason.chars().count() > 500 {
            return Err(ApiError::unprocessable("reason 超过 500 字符上限"));
        }
    }

    let storage = Arc::clone(&state.storage);
    let (outcome, sync_head) = tokio::task::spawn_blocking(move || -> Result<_, ApiError> {
        let res = storage.withdraw_diary(&diary_id, body.expected_version, body.reason.as_deref())?;
        let head = read_sync_head_blocking(&storage);
        Ok((res, head))
    })
    .await
    .map_err(|_| ApiError::internal("撤回日记任务异常中断"))??;

    broadcast_sync_changed(&state, sync_head);
    Ok(Json(json!({
        "ok": true,
        "diary_id": outcome["diary_id"],
        "affected_items": outcome["affected_items"],
    })))
}

pub(crate) async fn purge_diary(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(diary_id): AxumPath<String>,
    AppJson(body): AppJson<PurgeDiaryBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    if let Some(exp) = body.expected_version {
        if exp < 0 {
            return Err(ApiError::unprocessable("expected_version 需是非负整数"));
        }
    }
    if !matches!(body.scope.as_str(), "all" | "content_only" | "with_derived") {
        return Err(ApiError::unprocessable(
            "scope 仅支持 all、content_only 或 with_derived",
        ));
    }

    let storage = Arc::clone(&state.storage);
    let (outcome, sync_head) = tokio::task::spawn_blocking(move || -> Result<_, ApiError> {
        let res = storage.purge_diary(&diary_id, body.expected_version, body.confirm, &body.scope)?;
        let head = read_sync_head_blocking(&storage);
        Ok((res, head))
    })
    .await
    .map_err(|_| ApiError::internal("清除日记任务异常中断"))??;

    broadcast_sync_changed(&state, sync_head);
    Ok(Json(json!({
        "ok": true,
        "scope": outcome["scope"],
        "affected_items": outcome["affected_items"],
    })))
}
