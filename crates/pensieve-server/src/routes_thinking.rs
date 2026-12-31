//! Session-authenticated `/api/thinking/*` routes for capabilities, standalone boards CRUD,
//! multi-format board import/export, and subtree splitting.

use std::str::FromStr;
use std::sync::Arc;

use axum::body::Bytes;
use axum::extract::{DefaultBodyLimit, Path as AxumPath, Query, State};
use axum::http::{header, HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use pensieve_io::{
    export_board_payload, import_board_payload, ExportFormat, ExportOptions, MermaidDirection,
    SvgThemeMode,
};
use pensieve_storage::{BoardUpdatePatch, CreateCheckpointParams};
use pensieve_thinking::normalize_graph_state;
use serde::Deserialize;
use serde_json::{json, Value};

use crate::auth::require_session;
use crate::error::{ApiError, AppJson};
use crate::routes_thinking_ckpts::checkpoints_router;
use crate::routes_thinking_kb::kb_router;
use crate::routes_thinking_refs_lite::refs_and_lite_router;
use crate::routes_thinking_sse::sse_router;
use crate::state::ServerState;

fn percent_encode_filename(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len() * 2);
    for b in raw.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

fn default_true() -> bool {
    true
}
fn default_auto() -> String {
    "auto".to_owned()
}
fn default_deterministic() -> String {
    "deterministic".to_owned()
}
fn default_dossier() -> String {
    "dossier".to_owned()
}
fn default_md() -> String {
    "md".to_owned()
}
fn default_td() -> String {
    "TD".to_owned()
}
fn default_adaptive() -> String {
    "adaptive".to_owned()
}
fn default_board_title() -> String {
    "思考画板".to_owned()
}
fn default_empty_graph() -> Value {
    json!({ "nodes": [], "edges": [] })
}

async fn get_capabilities(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    Ok(Json(state.thinking_snapshot().capabilities_json()))
}

#[derive(Debug, Default, Deserialize)]
struct CreateBoardBody {
    title: Option<String>,
    body: Option<String>,
}

async fn list_boards(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let boards = tokio::task::spawn_blocking(move || storage.list_boards(None))
        .await
        .map_err(|_| ApiError::internal("画板列表查询异常中断"))??;
    Ok(Json(json!({ "boards": boards })))
}

async fn create_board(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    raw_bytes: Bytes,
) -> Result<Response, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let payload = if raw_bytes.iter().all(u8::is_ascii_whitespace) {
        CreateBoardBody::default()
    } else {
        serde_json::from_slice::<CreateBoardBody>(&raw_bytes)
            .map_err(|e| ApiError::unprocessable(e.to_string()))?
    };
    let storage = Arc::clone(&state.storage);
    let board = tokio::task::spawn_blocking(move || {
        storage.create_board(payload.title.as_deref(), payload.body.as_deref())
    })
    .await
    .map_err(|_| ApiError::internal("创建画板异常中断"))??;
    Ok((StatusCode::CREATED, Json(board)).into_response())
}

async fn get_board_detail(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(board_id): AxumPath<String>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let board = tokio::task::spawn_blocking(move || storage.get_board(&board_id))
        .await
        .map_err(|_| ApiError::internal("读取画板异常中断"))??;
    Ok(Json(board))
}

async fn update_board(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(board_id): AxumPath<String>,
    AppJson(raw_body): AppJson<Value>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let Some(obj) = raw_body.as_object() else {
        return Err(ApiError::unprocessable("请求体必须是 JSON 对象"));
    };
    let patch = BoardUpdatePatch {
        title: obj.get("title").and_then(Value::as_str).map(str::to_owned),
        body: obj.get("body").and_then(Value::as_str).map(str::to_owned),
        mood: obj.get("mood").and_then(Value::as_str).map(str::to_owned),
        update_mood: obj.contains_key("mood"),
        energy: obj.get("energy").and_then(Value::as_str).map(str::to_owned),
        update_energy: obj.contains_key("energy"),
        archived: obj.get("archived").and_then(Value::as_bool),
        update_archived: obj.contains_key("archived"),
    };
    let storage = Arc::clone(&state.storage);
    let updated = tokio::task::spawn_blocking(move || storage.update_board(&board_id, &patch))
        .await
        .map_err(|_| ApiError::internal("更新画板异常中断"))??;
    Ok(Json(updated))
}

async fn delete_board(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(board_id): AxumPath<String>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let bid_clone = board_id.clone();
    tokio::task::spawn_blocking(move || storage.delete_board(&bid_clone))
        .await
        .map_err(|_| ApiError::internal("删除画板异常中断"))??;
    Ok(Json(json!({ "board_id": board_id, "deleted": true })))
}

#[derive(Debug, Deserialize)]
struct ImportBoardBody {
    filename: Option<String>,
    #[serde(default = "default_auto")]
    format: String,
    content_text: Option<String>,
    content_base64: Option<String>,
    title_override: Option<String>,
    #[serde(default = "default_deterministic")]
    import_mode: String,
}

async fn import_board(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<ImportBoardBody>,
) -> Result<Response, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let out = tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
        let imported = import_board_payload(
            req.filename.as_deref(),
            Some(&req.format),
            req.content_text.as_deref(),
            req.content_base64.as_deref(),
        )
        .map_err(|e| ApiError::unprocessable(e.to_string()))?;
        let final_title = req
            .title_override
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or(&imported.title)
            .to_owned();
        let mut final_body = imported.body.clone();
        if req.import_mode == "ai_extract" && final_body.trim().is_empty() {
            if let Some(nodes) = imported.graph.get("nodes").and_then(Value::as_array) {
                final_body = nodes
                    .iter()
                    .filter_map(|n| n.get("label").and_then(Value::as_str))
                    .collect::<Vec<_>>()
                    .join("\n");
            }
        }
        let initial_graph = if req.import_mode == "ai_extract" {
            default_empty_graph()
        } else {
            imported.graph.clone()
        };
        let mut board = storage.create_board(Some(&final_title), Some(&final_body))?;
        let bid = board["board_id"].as_str().unwrap_or("").to_owned();
        if imported.mood.is_some() || imported.energy.is_some() {
            board = storage.update_board(
                &bid,
                &BoardUpdatePatch {
                    mood: imported.mood.clone(),
                    update_mood: imported.mood.is_some(),
                    energy: imported.energy.clone(),
                    update_energy: imported.energy.is_some(),
                    ..BoardUpdatePatch::default()
                },
            )?;
        }
        let ckpt = storage.create_checkpoint(&CreateCheckpointParams {
            diary_id: bid.clone(),
            parent_ckpt_id: None,
            diary_body_snapshot: final_body,
            graph: initial_graph.clone(),
            pinned_rag: None,
            branch_name: None,
            metrics: json!({
                "import_format": imported.source_format.as_str(),
                "import_mode": req.import_mode,
            }),
            profile_snapshot: None,
            trigger_kind: "manual".to_owned(),
            focus_node_id: None,
        })?;
        let refreshed = storage.get_board(&bid).unwrap_or(board);
        Ok(json!({
            "board": refreshed,
            "checkpoint_id": ckpt["ckpt_id"],
            "source_format": imported.source_format.as_str(),
            "node_count": initial_graph.get("nodes").and_then(Value::as_array).map_or(0, Vec::len),
            "edge_count": initial_graph.get("edges").and_then(Value::as_array).map_or(0, Vec::len),
            "suggest_ai_extract": imported.suggest_ai_extract,
            "warnings": imported.warnings,
        }))
    })
    .await
    .map_err(|_| ApiError::internal("导入画板异常中断"))??;
    Ok((StatusCode::CREATED, Json(out)).into_response())
}

#[derive(Debug, Deserialize)]
struct ExportBoardQuery {
    #[serde(default = "default_md")]
    format: String,
    #[serde(default)]
    include_candidates: bool,
    #[serde(default = "default_td")]
    direction: String,
    #[serde(default = "default_adaptive")]
    svg_theme: String,
}

fn build_export_attachment_response(data: Vec<u8>, mime: &'static str, filename: &str) -> Response {
    let ext = filename.rsplit('.').next().unwrap_or("dat");
    let disp = format!(
        "attachment; filename=\"board.{ext}\"; filename*=UTF-8''{}",
        percent_encode_filename(filename)
    );
    let mut resp = (StatusCode::OK, data).into_response();
    resp.headers_mut()
        .insert(header::CONTENT_TYPE, HeaderValue::from_static(mime));
    if let Ok(hv) = HeaderValue::from_str(&disp) {
        resp.headers_mut().insert(header::CONTENT_DISPOSITION, hv);
    }
    resp
}

async fn export_board_by_id(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(board_id): AxumPath<String>,
    Query(q): Query<ExportBoardQuery>,
) -> Result<Response, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let fmt =
        ExportFormat::from_str(&q.format).map_err(|e| ApiError::bad_request(e.to_string()))?;
    let dir = MermaidDirection::from_str(&q.direction)
        .map_err(|e| ApiError::bad_request(e.to_string()))?;
    let theme =
        SvgThemeMode::from_str(&q.svg_theme).map_err(|e| ApiError::bad_request(e.to_string()))?;
    let storage = Arc::clone(&state.storage);
    let (data, mime, filename) = tokio::task::spawn_blocking(move || -> Result<_, ApiError> {
        let board = storage.get_board(&board_id)?;
        let (tip_opt, _) = storage.get_latest_active_checkpoint(&board_id)?;
        let graph = tip_opt
            .and_then(|t| t.get("graph").cloned())
            .map(|g| normalize_graph_state(&g))
            .unwrap_or_else(default_empty_graph);
        let refs = if matches!(fmt, ExportFormat::Dossier | ExportFormat::Svg) {
            Some(storage.list_node_references(&board_id, None)?)
        } else {
            None
        };
        let opts = ExportOptions {
            fmt,
            board_id: Some(&board_id),
            title: board["title"].as_str().unwrap_or("思考画板"),
            body: board["body"].as_str().unwrap_or(""),
            graph: &graph,
            mood: board["mood"].as_str(),
            energy: board["energy"].as_str(),
            include_candidates: q.include_candidates || fmt == ExportFormat::Json,
            direction: dir,
            references: refs.as_deref(),
            svg_theme: theme,
        };
        export_board_payload(&opts).map_err(|e| ApiError::bad_request(e.to_string()))
    })
    .await
    .map_err(|_| ApiError::internal("导出画板异常中断"))??;
    Ok(build_export_attachment_response(data, mime, &filename))
}

#[derive(Debug, Deserialize)]
struct LiveExportBody {
    #[serde(default = "default_dossier")]
    format: String,
    diary_id: Option<String>,
    #[serde(default = "default_board_title")]
    title: String,
    #[serde(default)]
    body: String,
    #[serde(default = "default_empty_graph")]
    graph: Value,
    mood: Option<String>,
    energy: Option<String>,
    #[serde(default)]
    include_candidates: bool,
    #[serde(default = "default_td")]
    direction: String,
    #[serde(default = "default_adaptive")]
    svg_theme: String,
}

async fn export_live_graph(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<LiveExportBody>,
) -> Result<Response, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let fmt =
        ExportFormat::from_str(&req.format).map_err(|e| ApiError::bad_request(e.to_string()))?;
    let dir = MermaidDirection::from_str(&req.direction)
        .map_err(|e| ApiError::bad_request(e.to_string()))?;
    let theme =
        SvgThemeMode::from_str(&req.svg_theme).map_err(|e| ApiError::bad_request(e.to_string()))?;
    let storage = Arc::clone(&state.storage);
    let (data, mime, filename) = tokio::task::spawn_blocking(move || -> Result<_, ApiError> {
        let normalized = normalize_graph_state(&req.graph);
        let refs = match req.diary_id.as_deref() {
            Some(did)
                if !did.is_empty() && matches!(fmt, ExportFormat::Dossier | ExportFormat::Svg) =>
            {
                Some(storage.list_node_references(did, None)?)
            }
            _ => None,
        };
        let opts = ExportOptions {
            fmt,
            board_id: req.diary_id.as_deref(),
            title: &req.title,
            body: &req.body,
            graph: &normalized,
            mood: req.mood.as_deref(),
            energy: req.energy.as_deref(),
            include_candidates: req.include_candidates || fmt == ExportFormat::Json,
            direction: dir,
            references: refs.as_deref(),
            svg_theme: theme,
        };
        export_board_payload(&opts).map_err(|e| ApiError::bad_request(e.to_string()))
    })
    .await
    .map_err(|_| ApiError::internal("实时导出异常中断"))??;
    Ok(build_export_attachment_response(data, mime, &filename))
}

#[derive(Debug, Deserialize)]
struct SplitSubtreeBody {
    source_diary_id: String,
    root_node_id: String,
    ckpt_id: Option<String>,
    title: Option<String>,
    #[serde(default = "default_true")]
    replace_with_portal: bool,
}

async fn split_subtree(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<SplitSubtreeBody>,
) -> Result<Response, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let out = tokio::task::spawn_blocking(move || {
        storage.split_subtree_to_board(
            &req.source_diary_id,
            &req.root_node_id,
            req.ckpt_id.as_deref(),
            req.title.as_deref(),
            req.replace_with_portal,
        )
    })
    .await
    .map_err(|_| ApiError::internal("拆分专题子画板异常中断"))??;
    Ok((StatusCode::CREATED, Json(out)).into_response())
}

#[derive(Debug, Deserialize)]
struct AtlasQuery {
    #[serde(default)]
    include_archived: bool,
    #[serde(default = "default_true")]
    include_diaries: bool,
    #[serde(default = "default_atlas_limit")]
    limit: usize,
}

fn default_atlas_limit() -> usize {
    120
}

async fn get_workspace_atlas(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    Query(q): Query<AtlasQuery>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let atlas = tokio::task::spawn_blocking(move || {
        storage.build_workspace_knowledge_atlas(q.include_archived, q.include_diaries, q.limit)
    })
    .await
    .map_err(|_| ApiError::internal("构建跨画板知识谱系异常中断"))??;
    Ok(Json(atlas))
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

fn default_routing_limit() -> usize {
    200
}

async fn list_routing_cases(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    Query(q): Query<RoutingCasesQuery>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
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

async fn get_gateway_tuning_status(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let out = tokio::task::spawn_blocking(move || storage.get_gateway_tuning_status())
        .await
        .map_err(|_| ApiError::internal("读取认知网关状态异常"))??;
    Ok(Json(out))
}

/// Complete `/api/thinking/*` router combining boards, checkpoints, profile/KB, Lite-sync, and SSE streams.
pub fn router() -> Router<Arc<ServerState>> {
    Router::new()
        .route("/api/thinking/capabilities", get(get_capabilities))
        .route("/api/thinking/atlas", get(get_workspace_atlas))
        .route("/api/thinking/routing-cases", get(list_routing_cases))
        .route(
            "/api/thinking/gateway-tuning/status",
            get(get_gateway_tuning_status),
        )
        .route("/api/thinking/boards", get(list_boards).post(create_board))
        .route(
            "/api/thinking/boards/{board_id}",
            get(get_board_detail).put(update_board).delete(delete_board),
        )
        .route(
            "/api/thinking/boards/import",
            post(import_board).layer(DefaultBodyLimit::max(32 * 1024 * 1024)),
        )
        .route(
            "/api/thinking/boards/{board_id}/export",
            get(export_board_by_id),
        )
        .route("/api/thinking/export", post(export_live_graph))
        .route("/api/thinking/boards/split-subtree", post(split_subtree))
        .merge(checkpoints_router())
        .merge(kb_router())
        .merge(refs_and_lite_router())
        .merge(sse_router())
}
