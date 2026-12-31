//! Core Diary & Writing HTTP routes (`/api/diaries/today`, `/api/diaries`,
//! `/api/diaries/{diary_id}`, `/api/diaries/ensure`, `/api/diaries/{diary_id}/draft`,
//! and `/api/diaries/{diary_id}/submit`).

use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;

use axum::extract::{Path as AxumPath, Query, State};
use axum::http::{HeaderMap, StatusCode};
use axum::routing::{get, post, put};
use axum::{Json, Router};
use chrono::Local;
use pensieve_domain::{SpanError, WireSpan};
use pensieve_storage::StorageEngine;
use serde::Deserialize;
use serde_json::{json, Value};

use crate::auth::require_session;
use crate::error::{ApiError, AppJson};
use crate::routes_diary_ext::{
    check_template_submittable, get_revision_detail, list_revisions, parse_valid_iso_date,
    purge_diary, update_diary_state, withdraw_diary,
};
use crate::state::{ServerEvent, ServerState};

static NEXT_EVENT_ID: AtomicU64 = AtomicU64::new(1);

#[derive(Debug, Default, Deserialize)]
struct TodayQuery {
    diary_date: Option<String>,
}

#[derive(Debug, Default, Deserialize)]
struct EnsureDiaryBody {
    diary_date: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
struct RawWireSpan {
    start: i64,
    end: i64,
    text: String,
    suggestion_id: String,
}

impl RawWireSpan {
    fn into_wire_span(self) -> Result<WireSpan, ApiError> {
        let Ok(start) = usize::try_from(self.start) else {
            return Err(ApiError::unprocessable(SpanError::InvalidRange.to_string()));
        };
        let Ok(end) = usize::try_from(self.end) else {
            return Err(ApiError::unprocessable(SpanError::InvalidRange.to_string()));
        };
        if self.text.chars().count() > 1000 || self.suggestion_id.chars().count() > 64 {
            return Err(ApiError::unprocessable(SpanError::InvalidRange.to_string()));
        }
        Ok(WireSpan::new(start, end, self.text, self.suggestion_id))
    }
}

#[derive(Debug, Deserialize)]
struct SaveDraftBody {
    body: String,
    expected_version: Option<i64>,
    device_id: Option<String>,
    accepted_spans: Option<Vec<RawWireSpan>>,
}

fn default_capture_mode() -> String {
    "template".to_owned()
}

#[derive(Debug, Deserialize)]
struct SubmitDiaryBody {
    body: Option<String>,
    expected_version: Option<i64>,
    #[serde(default = "default_capture_mode")]
    capture_mode: String,
    #[serde(default)]
    accepted_spans: Vec<RawWireSpan>,
}

pub(crate) fn read_sync_head_blocking(storage: &StorageEngine) -> Option<(String, i64)> {
    let caps = storage.get_capabilities_typed().ok()?;
    let head_seq: i64 = storage
        .with_reader(|conn| {
            conn.query_row(
                "SELECT published_seq FROM sync_metadata WHERE id = 1",
                [],
                |r| r.get(0),
            )
            .map_err(Into::into)
        })
        .unwrap_or(0);
    Some((caps.epoch, head_seq))
}

pub(crate) fn spawn_offline_extract_worker(state: Arc<ServerState>, job_id: String) {
    tokio::spawn(async move {
        tokio::time::sleep(std::time::Duration::from_millis(30)).await;
        let storage = Arc::clone(&state.storage);
        let jid = job_id.clone();
        if let Ok(Ok(Some(done_job))) =
            tokio::task::spawn_blocking(move || storage.complete_extract_job_offline(&jid)).await
        {
            let ev_id = NEXT_EVENT_ID.fetch_add(1, Ordering::Relaxed);
            let _ = state.event_tx.send(ServerEvent {
                id: ev_id,
                event: "job".to_owned(),
                data: json!({
                    "event_id": format!("evt-{ev_id}"),
                    "job_id": done_job.get("id").cloned().unwrap_or(Value::String(job_id)),
                    "kind": done_job.get("kind").cloned().unwrap_or_else(|| json!("extract")),
                    "status": done_job.get("status").cloned().unwrap_or_else(|| json!("succeeded")),
                    "revision_id": done_job.get("input_ref").cloned().unwrap_or(Value::Null),
                    "error_code": Value::Null,
                    "created_at": done_job.get("updated_at").cloned().unwrap_or_else(|| json!("")),
                })
                .to_string(),
            });
        }
    });
}

pub(crate) fn broadcast_sync_changed(state: &ServerState, sync_head: Option<(String, i64)>) {
    if let Some((epoch, head_seq)) = sync_head {
        let id = NEXT_EVENT_ID.fetch_add(1, Ordering::Relaxed);
        let _ = state.event_tx.send(ServerEvent {
            id,
            event: "sync_changed".to_owned(),
            data: json!({
                "epoch": epoch,
                "head_seq": head_seq,
            })
            .to_string(),
        });
    }
}

async fn get_today_diary(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    Query(query): Query<TodayQuery>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let today = match query.diary_date.as_deref() {
        Some(raw) => parse_valid_iso_date(raw).ok_or_else(|| ApiError::bad_request("日期无效"))?,
        None => Local::now().format("%Y-%m-%d").to_string(),
    };

    let storage = Arc::clone(&state.storage);
    let mut payload = tokio::task::spawn_blocking(move || storage.get_today(&today))
        .await
        .map_err(|_| ApiError::internal("读取今日日记任务异常中断"))??;
    if payload.get("diary").is_some_and(Value::is_null) {
        if let Some(obj) = payload.as_object_mut() {
            obj.insert("draft".to_owned(), Value::Null);
        }
    }
    Ok(Json(payload))
}

async fn list_diaries(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let diaries = tokio::task::spawn_blocking(move || storage.list_diaries())
        .await
        .map_err(|_| ApiError::internal("读取日记列表任务异常中断"))??;
    Ok(Json(json!({ "diaries": diaries })))
}

async fn get_diary(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(diary_id): AxumPath<String>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let diary = tokio::task::spawn_blocking(move || storage.get_diary(&diary_id))
        .await
        .map_err(|_| ApiError::internal("读取日记详情任务异常中断"))??
        .ok_or_else(|| ApiError::not_found("日记不存在"))?;
    Ok(Json(diary))
}

async fn ensure_diary(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(body): AppJson<EnsureDiaryBody>,
) -> Result<(StatusCode, Json<Value>), ApiError> {
    let _session = require_session(&state, &headers).await?;
    let diary_date = match body.diary_date.as_deref() {
        Some(raw) => parse_valid_iso_date(raw)
            .ok_or_else(|| ApiError::bad_request(format!("日期非法：{raw}")))?,
        None => Local::now().format("%Y-%m-%d").to_string(),
    };

    let storage = Arc::clone(&state.storage);
    let (mut result, sync_head) = tokio::task::spawn_blocking(move || -> Result<_, ApiError> {
        let (res, created) = storage.ensure_diary(&diary_date)?;
        let head = if created {
            read_sync_head_blocking(&storage)
        } else {
            None
        };
        Ok((res, head))
    })
    .await
    .map_err(|_| ApiError::internal("创建日记任务异常中断"))??;

    if let Some(obj) = result.as_object_mut() {
        let mut pure_diary = obj.clone();
        pure_diary.remove("draft");
        pure_diary.remove("created");
        obj.insert("diary".to_owned(), Value::Object(pure_diary));
    }
    broadcast_sync_changed(&state, sync_head);
    Ok((StatusCode::CREATED, Json(result)))
}

async fn save_draft(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(diary_id): AxumPath<String>,
    AppJson(body): AppJson<SaveDraftBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    if let Some(expected_ver) = body.expected_version {
        if expected_ver < 0 {
            return Err(ApiError::unprocessable("expected_version 需是非负整数"));
        }
    }
    if let Some(ref dev) = body.device_id {
        if dev.chars().count() > 64 {
            return Err(ApiError::unprocessable("device_id 超过 64 字符上限"));
        }
    }
    let parsed_wire_spans: Option<Vec<WireSpan>> = match body.accepted_spans {
        Some(raw_spans) => {
            if raw_spans.len() > pensieve_domain::MAX_ACCEPTED_SPANS {
                return Err(ApiError::unprocessable(SpanError::TooManySpans.to_string()));
            }
            let mut converted = Vec::with_capacity(raw_spans.len());
            for item in raw_spans {
                converted.push(item.into_wire_span()?);
            }
            Some(converted)
        }
        None => None,
    };

    let storage = Arc::clone(&state.storage);
    let SaveDraftBody {
        body: draft_body,
        expected_version,
        device_id,
        ..
    } = body;

    let (saved, sync_head) = tokio::task::spawn_blocking(move || -> Result<_, ApiError> {
        if storage.get_diary(&diary_id)?.is_none() {
            return Err(ApiError::not_found("日记不存在"));
        }
        let existing_draft = storage.get_draft(&diary_id)?;
        let current_version = existing_draft
            .as_ref()
            .and_then(|d| d.get("draft_version"))
            .and_then(Value::as_i64)
            .unwrap_or(0);

        let Some(expected_ver) = expected_version else {
            return Err(ApiError::bad_request_detail(json!({
                "code": "version_required",
                "message": "保存草稿需要 expected_version，请升级客户端或先 GET /api/diaries/today",
                "current_version": current_version,
            })));
        };

        let wire_spans = match parsed_wire_spans {
            Some(spans) => spans,
            None => {
                let same_body = existing_draft
                    .as_ref()
                    .and_then(|d| d.get("body"))
                    .and_then(Value::as_str)
                    .is_some_and(|prev| prev == draft_body);
                if same_body {
                    existing_draft
                        .and_then(|d| d.get("accepted_spans").cloned())
                        .and_then(|v| serde_json::from_value::<Vec<WireSpan>>(v).ok())
                        .unwrap_or_default()
                } else {
                    Vec::new()
                }
            }
        };

        let res = storage.save_draft_with_device(
            &diary_id,
            &draft_body,
            Some(expected_ver),
            &wire_spans,
            device_id.as_deref(),
        )?;
        let head = read_sync_head_blocking(&storage);
        Ok((res, head))
    })
    .await
    .map_err(|_| ApiError::internal("保存草稿任务异常中断"))??;

    broadcast_sync_changed(&state, sync_head);
    Ok(Json(saved))
}

async fn submit_diary(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(diary_id): AxumPath<String>,
    AppJson(body): AppJson<SubmitDiaryBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    if body.accepted_spans.len() > pensieve_domain::MAX_ACCEPTED_SPANS {
        return Err(ApiError::unprocessable(SpanError::TooManySpans.to_string()));
    }
    let mut wire_spans = Vec::with_capacity(body.accepted_spans.len());
    for item in body.accepted_spans {
        wire_spans.push(item.into_wire_span()?);
    }

    let storage = Arc::clone(&state.storage);
    let SubmitDiaryBody {
        body: explicit_body,
        expected_version,
        capture_mode,
        ..
    } = body;

    let (submitted, sync_head) = tokio::task::spawn_blocking(move || -> Result<_, ApiError> {
        let Some(diary) = storage.get_diary(&diary_id)? else {
            return Err(ApiError::not_found("日记不存在"));
        };
        let current_draft = storage.get_draft(&diary_id)?;
        let current_version = current_draft
            .as_ref()
            .and_then(|d| d.get("draft_version"))
            .and_then(Value::as_i64)
            .unwrap_or(0);

        let Some(expected_ver) = expected_version else {
            return Err(ApiError::bad_request_detail(json!({
                "code": "version_required",
                "message": "提交需要 expected_version（当前草稿版本），或改用 /capture",
                "current_version": current_version,
            })));
        };
        if expected_ver != current_version {
            return Err(ApiError::conflict_detail(json!({
                "code": "version_conflict",
                "message": "另一台设备更新了这篇日记",
                "server_draft": current_draft,
            })));
        }

        let resolved_text = match explicit_body {
            Some(t) => t,
            None => current_draft
                .as_ref()
                .and_then(|d| d.get("body"))
                .and_then(Value::as_str)
                .or_else(|| diary.get("content").and_then(Value::as_str))
                .unwrap_or("")
                .to_owned(),
        };

        match capture_mode.as_str() {
            "freeform" => {
                if resolved_text.trim().is_empty() {
                    return Err(ApiError::unprocessable_detail(json!({
                        "message": "正文不能为空",
                        "problems": ["请先写下一点想法或记录"],
                    })));
                }
            }
            "template" => {
                let (ok, problems) = check_template_submittable(&resolved_text);
                if !ok {
                    return Err(ApiError::unprocessable_detail(json!({
                        "message": "文档结构未就绪",
                        "problems": problems,
                    })));
                }
            }
            _ => {
                return Err(ApiError::unprocessable(
                    "capture_mode 仅支持 template 或 freeform",
                ));
            }
        }

        let res =
            storage.submit_revision(&diary_id, &resolved_text, Some(expected_ver), &wire_spans)?;
        let head = read_sync_head_blocking(&storage);
        Ok((res, head))
    })
    .await
    .map_err(|_| ApiError::internal("提交日记修订任务异常中断"))??;

    broadcast_sync_changed(&state, sync_head);
    if state.thinking_snapshot().mock_mode {
        if let (Some(jid), Some("queued")) = (
            submitted.get("job_id").and_then(Value::as_str),
            submitted.get("job_status").and_then(Value::as_str),
        ) {
            spawn_offline_extract_worker(Arc::clone(&state), jid.to_owned());
        }
    }
    Ok(Json(submitted))
}

/// Mounts `/api/diaries/*` routes.
pub fn router() -> Router<Arc<ServerState>> {
    Router::new()
        .route("/api/diaries/today", get(get_today_diary))
        .route("/api/diaries/ensure", post(ensure_diary))
        .route("/api/diaries", get(list_diaries))
        .route("/api/diaries/{diary_id}", get(get_diary))
        .route("/api/diaries/{diary_id}/draft", put(save_draft))
        .route("/api/diaries/{diary_id}/submit", post(submit_diary))
        .route("/api/diaries/{diary_id}/withdraw", post(withdraw_diary))
        .route("/api/diaries/{diary_id}/purge", post(purge_diary))
        .route("/api/diaries/{diary_id}/state", put(update_diary_state))
        .route("/api/diaries/{diary_id}/revisions", get(list_revisions))
        .route(
            "/api/diaries/{diary_id}/revisions/{revision_id}",
            get(get_revision_detail),
        )
}
