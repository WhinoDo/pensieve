//! Session-authenticated `/api/thinking/routing-cases/*` routes:
//! - `POST /api/thinking/routing-cases/capture`
//! - `POST /api/thinking/routing-cases/retract-prune`
//! - `GET  /api/thinking/routing-cases`
//! - `PATCH /api/thinking/routing-cases/{case_id}`
//! - `POST /api/thinking/routing-cases/batch-review`
//! - `POST /api/thinking/routing-cases/export`

use std::collections::HashMap;
use std::sync::Arc;

use axum::extract::{Path as AxumPath, Query, State};
use axum::http::{header, HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, patch, post};
use axum::{Json, Router};
use pensieve_storage::{
    build_ibis_option_weighing_record, build_merged_export_zip, build_sidecar_dismiss_record,
    build_sidecar_pin_records, build_wheel_diverge_escalation_record,
    build_wheel_noise_prune_record, BatchReviewRoutingCasesParams, ExportRoutingCasesParams,
    IbisWeighingRecordParams, RetractNoisePruneParams, SidecarDismissRecordParams,
    SidecarPinRecordParams, UpdateRoutingCaseParams, WheelDivergeEscalationRecordParams,
    WheelNoisePruneRecordParams, DEFAULT_PRUNE_RETRACT_WINDOW_SECONDS,
};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::auth::require_session;
use crate::error::{ApiError, AppJson};
use crate::routes_routing_mirror::{resolve_generator_model, resolve_ibis_mirror_prediction};
use crate::state::ServerState;

fn default_true() -> bool {
    true
}
fn default_clear() -> String {
    "clear".to_owned()
}
fn default_needs_review() -> String {
    "needs_review".to_owned()
}
fn default_canvas() -> String {
    "canvas".to_owned()
}
fn default_similar_case() -> String {
    "similar_case".to_owned()
}
fn default_regenerate() -> String {
    "regenerate".to_owned()
}
fn default_window_seconds() -> i64 {
    DEFAULT_PRUNE_RETRACT_WINDOW_SECONDS
}
fn default_routing_limit() -> usize {
    200
}
fn default_json_fmt() -> String {
    "json".to_owned()
}

#[derive(Debug, Deserialize)]
#[serde(tag = "signal_kind")]
enum CaptureRoutingCaseBody {
    #[serde(rename = "ibis_option_weighing")]
    IbisOptionWeighing {
        diary_id: String,
        issue_node_id: String,
        selected_option_id: String,
        graph: Option<Value>,
        options: Option<Vec<Value>>,
        goal: Option<String>,
        constraints: Option<Vec<String>>,
        energy: Option<String>,
        #[serde(default = "default_clear")]
        confidence_tier: String,
        primary_prob: Option<f64>,
        #[serde(default)]
        archived_option_ids: Vec<String>,
        raw_body: Option<String>,
        revision_id: Option<String>,
        ckpt_id: Option<String>,
        gate_prediction: Option<Value>,
        evidence: Option<Vec<Value>>,
        generator_model: Option<String>,
        #[serde(default = "default_needs_review")]
        initial_status: String,
    },
    #[serde(rename = "wheel_noise_prune")]
    WheelNoisePrune {
        diary_id: String,
        node: Value,
        raw_body: String,
        #[serde(default = "default_true")]
        body_retained: bool,
        graph: Option<Value>,
        graph_summary: Option<String>,
        issue_node_id: Option<String>,
        generator_model: Option<String>,
        revision_id: Option<String>,
        ckpt_id: Option<String>,
        gate_prediction: Option<Value>,
        evidence: Option<Vec<Value>>,
        #[serde(default = "default_needs_review")]
        initial_status: String,
    },
    #[serde(rename = "wheel_diverge_escalation")]
    WheelDivergeEscalation {
        diary_id: String,
        node: Value,
        diverge_mode: String,
        #[serde(default)]
        raw_body: String,
        graph: Option<Value>,
        graph_summary: Option<String>,
        gate_complexity: Option<i64>,
        generator_model: Option<String>,
        revision_id: Option<String>,
        ckpt_id: Option<String>,
        gate_prediction: Option<Value>,
        evidence: Option<Vec<Value>>,
        #[serde(default = "default_needs_review")]
        initial_status: String,
    },
    #[serde(rename = "sidecar_pin")]
    SidecarPin {
        diary_id: String,
        #[serde(default = "default_canvas")]
        node_id: String,
        ref_id: String,
        #[serde(default)]
        ref_title: String,
        #[serde(default)]
        ref_snippet: String,
        #[serde(default = "default_similar_case")]
        relation: String,
        predicted_relation: Option<String>,
        #[serde(default)]
        relation_overridden: bool,
        #[serde(default)]
        query: String,
        #[serde(default)]
        raw_body: String,
        target_node: Option<Value>,
        graph: Option<Value>,
        graph_summary: Option<String>,
        revision_id: Option<String>,
        ckpt_id: Option<String>,
        gate_prediction: Option<Value>,
        evidence: Option<Vec<Value>>,
        #[serde(default = "default_needs_review")]
        initial_status: String,
    },
    #[serde(rename = "sidecar_dismiss")]
    SidecarDismiss {
        diary_id: String,
        #[serde(default = "default_canvas")]
        node_id: String,
        ref_id: String,
        #[serde(default)]
        ref_title: String,
        #[serde(default)]
        ref_snippet: String,
        #[serde(default)]
        query: String,
        #[serde(default)]
        raw_body: String,
        target_node: Option<Value>,
        revision_id: Option<String>,
        ckpt_id: Option<String>,
        gate_prediction: Option<Value>,
        evidence: Option<Vec<Value>>,
        #[serde(default = "default_needs_review")]
        initial_status: String,
    },
}

async fn post_capture_routing_case(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(body): AppJson<CaptureRoutingCaseBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let thinking = state.thinking_snapshot();

    let mut records: Vec<Value> = Vec::new();
    let mut skipped_reason: Option<&'static str> = None;
    let mut retract_params: Option<RetractNoisePruneParams> = None;
    let mut mirror_prediction: Option<Value> = None;
    let initial_status: String;

    match body {
        CaptureRoutingCaseBody::IbisOptionWeighing {
            diary_id,
            issue_node_id,
            selected_option_id,
            graph,
            options,
            goal,
            constraints,
            energy,
            confidence_tier,
            primary_prob,
            archived_option_ids,
            raw_body,
            revision_id,
            ckpt_id,
            gate_prediction,
            evidence,
            generator_model,
            initial_status: init_st,
        } => {
            if !matches!(init_st.as_str(), "draft" | "needs_review") {
                return Err(ApiError::unprocessable(
                    "initial_status 仅支持 draft 或 needs_review",
                ));
            }
            initial_status = init_st;
            let resolved_model = resolve_generator_model(
                &state,
                &thinking,
                generator_model.as_deref(),
                ckpt_id.as_deref(),
            )
            .await;
            let mut rec = build_ibis_option_weighing_record(&IbisWeighingRecordParams {
                diary_id: diary_id.clone(),
                issue_node_id: issue_node_id.clone(),
                selected_option_id,
                graph,
                options,
                goal,
                constraints,
                energy,
                confidence_tier,
                primary_prob,
                archived_option_ids,
                raw_body,
                revision_id,
                ckpt_id,
                gate_prediction: gate_prediction.clone(),
                evidence,
                generator_model: resolved_model,
            })?;
            mirror_prediction = Some(
                resolve_ibis_mirror_prediction(&thinking, &mut rec, gate_prediction.as_ref()).await,
            );
            records.push(rec);
            retract_params = Some(RetractNoisePruneParams {
                diary_id,
                trigger_action: "ibis_weighing".to_owned(),
                issue_node_id: Some(issue_node_id),
                ..RetractNoisePruneParams::default()
            });
        }
        CaptureRoutingCaseBody::WheelNoisePrune {
            diary_id,
            node,
            raw_body,
            body_retained,
            graph,
            graph_summary,
            issue_node_id,
            generator_model,
            revision_id,
            ckpt_id,
            gate_prediction,
            evidence,
            initial_status: init_st,
        } => {
            if !matches!(init_st.as_str(), "draft" | "needs_review") {
                return Err(ApiError::unprocessable(
                    "initial_status 仅支持 draft 或 needs_review",
                ));
            }
            initial_status = init_st;
            let resolved_model = resolve_generator_model(
                &state,
                &thinking,
                generator_model.as_deref(),
                ckpt_id.as_deref(),
            )
            .await;
            match build_wheel_noise_prune_record(&WheelNoisePruneRecordParams {
                diary_id,
                node,
                raw_body,
                body_retained,
                graph,
                graph_summary,
                revision_id,
                ckpt_id,
                gate_prediction,
                evidence,
                generator_model: resolved_model,
                issue_node_id,
            })? {
                Some(rec) => records.push(rec),
                None => skipped_reason = Some("body_not_retained"),
            }
        }
        CaptureRoutingCaseBody::WheelDivergeEscalation {
            diary_id,
            node,
            diverge_mode,
            raw_body,
            graph,
            graph_summary,
            gate_complexity,
            generator_model,
            revision_id,
            ckpt_id,
            gate_prediction,
            evidence,
            initial_status: init_st,
        } => {
            if !matches!(init_st.as_str(), "draft" | "needs_review") {
                return Err(ApiError::unprocessable(
                    "initial_status 仅支持 draft 或 needs_review",
                ));
            }
            if let Some(gc) = gate_complexity {
                if !(1..=5).contains(&gc) {
                    return Err(ApiError::unprocessable("gate_complexity 需在 1–5 之间"));
                }
            }
            initial_status = init_st;
            let resolved_model = resolve_generator_model(
                &state,
                &thinking,
                generator_model.as_deref(),
                ckpt_id.as_deref(),
            )
            .await;
            let node_id = node.get("id").and_then(Value::as_str).map(str::to_owned);
            let parent_node_id = node
                .get("parent_id")
                .and_then(Value::as_str)
                .map(str::to_owned);
            let quote = node
                .pointer("/evidence/quote")
                .and_then(Value::as_str)
                .map(str::to_owned);
            match build_wheel_diverge_escalation_record(&WheelDivergeEscalationRecordParams {
                diary_id: diary_id.clone(),
                node,
                diverge_mode,
                raw_body,
                graph,
                graph_summary,
                gate_complexity,
                revision_id,
                ckpt_id,
                gate_prediction,
                evidence,
                generator_model: resolved_model,
            })? {
                Some(rec) => records.push(rec),
                None => skipped_reason = Some("already_high_complexity"),
            }
            retract_params = Some(RetractNoisePruneParams {
                diary_id,
                trigger_action: "diverge".to_owned(),
                node_id,
                parent_node_id,
                quote,
                ..RetractNoisePruneParams::default()
            });
        }
        CaptureRoutingCaseBody::SidecarPin {
            diary_id,
            node_id,
            ref_id,
            ref_title,
            ref_snippet,
            relation,
            predicted_relation,
            relation_overridden,
            query,
            raw_body,
            target_node,
            graph,
            graph_summary,
            revision_id,
            ckpt_id,
            gate_prediction,
            evidence,
            initial_status: init_st,
        } => {
            if !matches!(init_st.as_str(), "draft" | "needs_review") {
                return Err(ApiError::unprocessable(
                    "initial_status 仅支持 draft 或 needs_review",
                ));
            }
            initial_status = init_st;
            records = build_sidecar_pin_records(&SidecarPinRecordParams {
                diary_id,
                node_id,
                ref_id,
                ref_title,
                ref_snippet,
                relation,
                predicted_relation,
                relation_overridden,
                query,
                raw_body,
                target_node,
                graph,
                graph_summary,
                revision_id,
                ckpt_id,
                gate_prediction,
                evidence,
            })?;
        }
        CaptureRoutingCaseBody::SidecarDismiss {
            diary_id,
            node_id,
            ref_id,
            ref_title,
            ref_snippet,
            query,
            raw_body,
            target_node,
            revision_id,
            ckpt_id,
            gate_prediction,
            evidence,
            initial_status: init_st,
        } => {
            if !matches!(init_st.as_str(), "draft" | "needs_review") {
                return Err(ApiError::unprocessable(
                    "initial_status 仅支持 draft 或 needs_review",
                ));
            }
            initial_status = init_st;
            let rec = build_sidecar_dismiss_record(&SidecarDismissRecordParams {
                diary_id,
                node_id,
                ref_id,
                ref_title,
                ref_snippet,
                query,
                raw_body,
                target_node,
                revision_id,
                ckpt_id,
                gate_prediction,
                evidence,
            })?;
            records.push(rec);
        }
    }

    let storage = Arc::clone(&state.storage);
    let (saved, retracted_prune_ids) =
        tokio::task::spawn_blocking(move || -> Result<(Vec<Value>, Vec<String>), ApiError> {
            let mut saved_cases = Vec::with_capacity(records.len());
            for rec in &records {
                saved_cases.push(storage.upsert_routing_case(rec, &initial_status)?);
            }
            let mut retracted_ids = Vec::new();
            if let Some(rp) = retract_params {
                if !storage.is_diary_withdrawn(&rp.diary_id)? {
                    let res = storage.retract_recent_noise_prune_cases(&rp)?;
                    if let Some(arr) = res.get("retracted_case_ids").and_then(Value::as_array) {
                        retracted_ids = arr
                            .iter()
                            .filter_map(|v| v.as_str().map(str::to_owned))
                            .collect();
                    }
                }
            }
            Ok((saved_cases, retracted_ids))
        })
        .await
        .map_err(|_| ApiError::internal("暂存路由样本异常中断"))??;

    Ok(Json(json!({
        "captured": !saved.is_empty(),
        "captured_count": saved.len(),
        "skipped_reason": skipped_reason,
        "retracted_prune_ids": retracted_prune_ids,
        "cases": saved,
        "mirror_prediction": mirror_prediction,
    })))
}

#[derive(Debug, Deserialize)]
struct RetractPruneBody {
    diary_id: String,
    #[serde(default = "default_regenerate")]
    trigger_action: String,
    quote: Option<String>,
    quote_hash: Option<String>,
    node_id: Option<String>,
    parent_node_id: Option<String>,
    issue_node_id: Option<String>,
    #[serde(default = "default_window_seconds")]
    window_seconds: i64,
    #[serde(default)]
    match_diary_window: bool,
}

async fn post_retract_prune(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(body): AppJson<RetractPruneBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    if !matches!(
        body.trigger_action.as_str(),
        "manual_create" | "sibling_edit" | "regenerate" | "diverge" | "ibis_weighing"
    ) {
        return Err(ApiError::unprocessable("不支持的 trigger_action"));
    }
    if !(1..=300).contains(&body.window_seconds) {
        return Err(ApiError::unprocessable("window_seconds 需在 1–300 之间"));
    }
    let storage = Arc::clone(&state.storage);
    let out = tokio::task::spawn_blocking(move || {
        storage.retract_recent_noise_prune_cases(&RetractNoisePruneParams {
            diary_id: body.diary_id,
            trigger_action: body.trigger_action,
            quote: body.quote,
            quote_hash: body.quote_hash,
            node_id: body.node_id,
            parent_node_id: body.parent_node_id,
            issue_node_id: body.issue_node_id,
            window_seconds: body.window_seconds,
            match_diary_window: body.match_diary_window,
            now_override: None,
        })
    })
    .await
    .map_err(|_| ApiError::internal("删废卡自抵消异常中断"))??;
    Ok(Json(out))
}

#[derive(Debug, Deserialize)]
struct RoutingCasesQuery {
    diary_id: Option<String>,
    status: Option<String>,
    workflow: Option<String>,
    #[serde(default = "default_routing_limit")]
    limit: usize,
    #[serde(default)]
    summary_only: bool,
}

async fn get_routing_cases(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    Query(q): Query<RoutingCasesQuery>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    if !(1..=1000).contains(&q.limit) {
        return Err(ApiError::unprocessable("limit 需在 1–1000 之间"));
    }
    let storage = Arc::clone(&state.storage);
    let out = tokio::task::spawn_blocking(move || {
        storage.list_routing_cases(
            q.diary_id.as_deref(),
            q.status.as_deref(),
            q.workflow.as_deref(),
            q.limit,
            q.summary_only,
        )
    })
    .await
    .map_err(|_| ApiError::internal("读取路由样本列表异常"))??;
    Ok(Json(out))
}

#[derive(Debug, Deserialize)]
struct PatchRoutingCaseBody {
    expected_case_version: i64,
    selected_option_id: Option<String>,
    confidence_tier: Option<String>,
    primary_prob: Option<f64>,
    archived_option_ids: Option<Vec<String>>,
    selected_relation: Option<String>,
    gold: Option<Value>,
    action: Option<String>,
    training_authorized: Option<bool>,
    prune_resolution: Option<String>,
}

async fn patch_routing_case(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(case_id): AxumPath<String>,
    AppJson(body): AppJson<PatchRoutingCaseBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let out = tokio::task::spawn_blocking(move || {
        storage.update_routing_case(
            &case_id,
            &UpdateRoutingCaseParams {
                expected_case_version: body.expected_case_version,
                selected_option_id: body.selected_option_id,
                confidence_tier: body.confidence_tier,
                primary_prob: body.primary_prob,
                archived_option_ids: body.archived_option_ids,
                selected_relation: body.selected_relation,
                gold: body.gold,
                action: body.action,
                training_authorized: body.training_authorized,
                prune_resolution: body.prune_resolution,
            },
        )
    })
    .await
    .map_err(|_| ApiError::internal("更新路由样本异常中断"))??;
    Ok(Json(out))
}

#[derive(Debug, Deserialize)]
struct BatchReviewBody {
    case_ids: Vec<String>,
    action: String,
    #[serde(default)]
    training_authorized: bool,
    expected_versions: Option<HashMap<String, i64>>,
    #[serde(default)]
    include_noise_prune: bool,
}

async fn post_batch_review(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(body): AppJson<BatchReviewBody>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let out = tokio::task::spawn_blocking(move || {
        storage.batch_review_routing_cases(&BatchReviewRoutingCasesParams {
            case_ids: body.case_ids,
            action: body.action,
            training_authorized: body.training_authorized,
            expected_versions: body.expected_versions,
            include_noise_prune: body.include_noise_prune,
        })
    })
    .await
    .map_err(|_| ApiError::internal("批量审核路由样本异常中断"))??;
    Ok(Json(out))
}

#[derive(Debug, Deserialize)]
struct ExportRoutingCasesBody {
    #[serde(default = "default_true")]
    include_judgments: bool,
    #[serde(default = "default_true")]
    include_routing: bool,
    diary_ids: Option<Vec<String>>,
    workflows: Option<Vec<String>>,
    #[serde(default = "default_json_fmt")]
    response_format: String,
}

async fn post_export_routing_cases(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(body): AppJson<ExportRoutingCasesBody>,
) -> Result<Response, ApiError> {
    let _session = require_session(&state, &headers).await?;
    if !matches!(body.response_format.as_str(), "json" | "zip" | "jsonl") {
        return Err(ApiError::unprocessable(
            "response_format 仅支持 json / zip / jsonl",
        ));
    }
    if let Some(ref wfs) = body.workflows {
        for wf in wfs {
            if !matches!(
                wf.as_str(),
                "personal_choice" | "graph_choice" | "thinking_gate" | "sidecar_rag"
            ) {
                return Err(ApiError::unprocessable(format!("不支持的 workflow：{wf}")));
            }
        }
    }

    let storage = Arc::clone(&state.storage);
    let fmt = body.response_format.clone();
    let result = tokio::task::spawn_blocking(move || {
        storage.export_merged_agentjev_cases(&ExportRoutingCasesParams {
            include_judgments: body.include_judgments,
            include_routing: body.include_routing,
            diary_ids: body.diary_ids,
            workflows: body.workflows,
        })
    })
    .await
    .map_err(|_| ApiError::internal("合流导出路由样本异常中断"))??;

    match fmt.as_str() {
        "zip" => {
            let zip_bytes = build_merged_export_zip(&result)?;
            let mut resp = (StatusCode::OK, zip_bytes).into_response();
            resp.headers_mut().insert(
                header::CONTENT_TYPE,
                HeaderValue::from_static("application/zip"),
            );
            resp.headers_mut().insert(
                header::CONTENT_DISPOSITION,
                HeaderValue::from_static("attachment; filename=\"agentjev_merged_export.zip\""),
            );
            Ok(resp)
        }
        "jsonl" => {
            let jsonl = result
                .get("cases_jsonl")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            let mut resp = (StatusCode::OK, jsonl).into_response();
            resp.headers_mut().insert(
                header::CONTENT_TYPE,
                HeaderValue::from_static("application/jsonl; charset=utf-8"),
            );
            resp.headers_mut().insert(
                header::CONTENT_DISPOSITION,
                HeaderValue::from_static("attachment; filename=\"agentjev_cases.jsonl\""),
            );
            Ok(resp)
        }
        _ => Ok(Json(result).into_response()),
    }
}

pub(crate) fn routing_dataset_router() -> Router<Arc<ServerState>> {
    Router::new()
        .route("/api/thinking/routing-cases", get(get_routing_cases))
        .route(
            "/api/thinking/routing-cases/capture",
            post(post_capture_routing_case),
        )
        .route(
            "/api/thinking/routing-cases/retract-prune",
            post(post_retract_prune),
        )
        .route(
            "/api/thinking/routing-cases/batch-review",
            post(post_batch_review),
        )
        .route(
            "/api/thinking/routing-cases/export",
            post(post_export_routing_cases),
        )
        .route(
            "/api/thinking/routing-cases/{case_id}",
            patch(patch_routing_case),
        )
}
