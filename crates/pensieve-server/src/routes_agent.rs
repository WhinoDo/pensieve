//! Cookie-authenticated `/api/agent-tokens` management routes (internal full router ONLY)
//! and Bearer-authenticated `/api/agent/v1/*` core context, board projection, search, inbox,
//! and diary append endpoints.

use std::collections::{HashMap, HashSet};
use std::sync::Arc;

use axum::extract::{DefaultBodyLimit, Path as AxumPath, Query, State};
use axum::http::{HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{delete, get, post};
use axum::{Json, Router};
use chrono::Local;
use pensieve_thinking::{normalize_graph_state, synthesize_graph_to_markdown};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::auth::{
    assert_agent_scopes, authenticate_agent_bearer, require_session, AgentTokenRecord,
};
use crate::error::{ApiError, AppJson};
use crate::routes_agent_ai::ai_router;
use crate::routes_agent_mcp::mcp_router;
use crate::routes_agent_ops::ops_router;
use crate::routes_agent_ref_io::{post_agent_attach_reference, post_agent_board_import};
use crate::routes_agent_triage::triage_router;
use crate::routes_diary_ext::parse_valid_iso_date;
use crate::state::ServerState;

fn default_scopes() -> Vec<String> {
    vec!["read".to_owned(), "write".to_owned(), "ai".to_owned()]
}

fn default_full_view() -> String {
    "full".to_owned()
}

fn default_all_scope() -> String {
    "all".to_owned()
}

fn default_search_limit() -> usize {
    20
}

fn default_sidecar() -> String {
    "sidecar".to_owned()
}

fn build_endpoint_info(state: &ServerState) -> Value {
    let host = if state.config.host.trim().is_empty() {
        "127.0.0.1"
    } else {
        state.config.host.trim()
    };
    let port = state.config.port;
    let base_url = format!("http://{host}:{port}");
    let endpoint_file = state
        .config
        .data_dir
        .join("agent-endpoint.json")
        .to_string_lossy()
        .into_owned();
    json!({
        "host": host,
        "port": port,
        "base_url": base_url,
        "mode": if state.config.desktop_loopback.is_some() { "desktop" } else { "web" },
        "endpoint_file": endpoint_file,
        "bridge_script_path": "pensieve-cli",
        "skill_path": ".agents/skills/pensieve/SKILL.md",
        "python_command": "pensieve-cli",
        "mcp_command_template": "claude mcp add pensieve -e PENSIEVE_AGENT_TOKEN=<TOKEN> -- pensieve-cli mcp",
    })
}

#[derive(Debug, Deserialize)]
struct CreateAgentTokenBody {
    label: String,
    #[serde(default = "default_scopes")]
    scopes: Vec<String>,
}

async fn get_agent_tokens(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let endpoint = build_endpoint_info(&state);
    let storage = Arc::clone(&state.storage);
    let tokens = tokio::task::spawn_blocking(move || storage.list_agent_tokens())
        .await
        .map_err(|_| ApiError::internal("查询 Agent 令牌异常中断"))??;
    Ok(Json(json!({
        "endpoint": endpoint,
        "tokens": tokens,
    })))
}

async fn post_agent_token(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<CreateAgentTokenBody>,
) -> Result<Response, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let endpoint = build_endpoint_info(&state);
    let storage = Arc::clone(&state.storage);
    let created =
        tokio::task::spawn_blocking(move || storage.create_agent_token(&req.label, &req.scopes))
            .await
            .map_err(|_| ApiError::internal("创建 Agent 令牌异常中断"))??;
    let claude_cmd = format!(
        "claude mcp add pensieve -e PENSIEVE_AGENT_TOKEN={} -- pensieve-cli mcp",
        created.raw_token
    );
    Ok((
        StatusCode::CREATED,
        Json(json!({
            "token": created.token,
            "raw_token": created.raw_token,
            "claude_mcp_command": claude_cmd,
            "endpoint": endpoint,
        })),
    )
        .into_response())
}

async fn delete_agent_token(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(token_id): AxumPath<String>,
) -> Result<Json<Value>, ApiError> {
    let _session = require_session(&state, &headers).await?;
    let storage = Arc::clone(&state.storage);
    let revoked_opt = tokio::task::spawn_blocking(move || storage.revoke_agent_token(&token_id))
        .await
        .map_err(|_| ApiError::internal("吊销 Agent 令牌异常中断"))??;
    let Some(token) = revoked_opt else {
        return Err(ApiError::not_found("Agent 令牌不存在"));
    };
    Ok(Json(json!({ "ok": true, "token": token })))
}

async fn get_agent_health() -> Json<Value> {
    Json(json!({
        "ok": true,
        "service": "pensieve-agent-api",
        "version": env!("CARGO_PKG_VERSION"),
    }))
}

pub(crate) async fn agent_get_context_core(
    state: &ServerState,
    token_rec: &AgentTokenRecord,
) -> Result<Value, ApiError> {
    assert_agent_scopes(token_rec, &["read"])?;
    let storage = Arc::clone(&state.storage);
    let today_iso = Local::now().format("%Y-%m-%d").to_string();
    let (today_info, boards, inbox_recent) =
        tokio::task::spawn_blocking(move || -> Result<_, ApiError> {
            let today_payload = storage.get_today(&today_iso)?;
            let today_summary = if today_payload["diary"].is_null() {
                json!({
                    "exists": false,
                    "diary_id": null,
                    "diary_date": today_iso,
                    "withdrawn": false,
                    "draft_version": 0,
                    "body_chars": 0,
                    "preview": "",
                })
            } else {
                let draft_body = today_payload["draft"]["body"].as_str().unwrap_or("");
                let preview: String = draft_body.chars().take(200).collect();
                json!({
                    "exists": true,
                    "diary_id": today_payload["diary"]["id"],
                    "diary_date": today_iso,
                    "withdrawn": today_payload["diary"]["withdrawn"].as_bool().unwrap_or(false),
                    "draft_version": today_payload["draft"]["draft_version"].as_i64().unwrap_or(0),
                    "body_chars": draft_body.chars().count(),
                    "preview": preview,
                })
            };
            let boards = storage.list_boards(Some(20))?;
            let inbox_val = storage.list_inbox(None)?;
            let recent: Vec<Value> = inbox_val
                .get("documents")
                .and_then(Value::as_array)
                .map(|docs| docs.iter().take(15).cloned().collect())
                .unwrap_or_default();
            Ok((today_summary, boards, recent))
        })
        .await
        .map_err(|_| ApiError::internal("Agent 上下文查询任务异常中断"))??;

    let thinking = state.thinking_snapshot();
    Ok(json!({
        "ok": true,
        "token_label": token_rec.label,
        "scopes": token_rec.scopes,
        "capabilities": {
            "runtime_mode": thinking.runtime_mode,
            "dialect": thinking.dialect,
            "gate_mode": thinking.gate_mode,
            "primary_is_local": thinking.primary_is_local,
            "deep_api_configured": thinking.deep_api_configured,
            "mock_mode": thinking.mock_mode,
            "screenshot_supported": false,
            "board_svg_supported": true,
            "dynamic_mcp_supported": true,
        },
        "today": today_info,
        "boards": boards,
        "inbox_recent": inbox_recent,
    }))
}

async fn get_agent_context(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let token_rec = authenticate_agent_bearer(&state, &headers, &["read"]).await?;
    Ok(Json(agent_get_context_core(&state, &token_rec).await?))
}

pub(crate) struct BoardViewProjection {
    pub graph: Value,
    pub outline_markdown: Option<String>,
    pub open_blockers: Option<Vec<Value>>,
}

pub(crate) fn project_board_view(
    graph: &Value,
    view: &str,
) -> Result<BoardViewProjection, ApiError> {
    let normalized = normalize_graph_state(graph);
    match view {
        "full" => Ok(BoardViewProjection {
            graph: normalized,
            outline_markdown: None,
            open_blockers: None,
        }),
        "outline" => {
            let synth = synthesize_graph_to_markdown(&normalized, true);
            Ok(BoardViewProjection {
                graph: json!({ "nodes": [], "edges": [] }),
                outline_markdown: Some(synth.markdown),
                open_blockers: None,
            })
        }
        "open_blockers" => {
            let nodes = normalized
                .get("nodes")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default();
            let by_id: HashMap<String, Value> = nodes
                .iter()
                .filter_map(|n| Some((n.get("id")?.as_str()?.to_owned(), n.clone())))
                .collect();
            let mut keep_ids = HashSet::new();
            let mut blockers = Vec::new();
            for n in &nodes {
                let ds = n.get("dev_status").and_then(Value::as_str).unwrap_or("");
                let kind = n.get("kind").and_then(Value::as_str).unwrap_or("");
                let is_blocker = matches!(ds, "open" | "investigating" | "pitfall")
                    || (ds.is_empty() && matches!(kind, "issue" | "con" | "ghost_question"));
                if !is_blocker {
                    continue;
                }
                if let Some(id) = n.get("id").and_then(Value::as_str) {
                    blockers.push(n.clone());
                    let mut cur = Some(id.to_owned());
                    while let Some(cid) = cur {
                        if !keep_ids.insert(cid.clone()) {
                            break;
                        }
                        cur = by_id
                            .get(&cid)
                            .and_then(|p| p.get("parent_id"))
                            .and_then(Value::as_str)
                            .map(str::to_owned);
                    }
                }
            }
            let kept_nodes: Vec<Value> = nodes
                .into_iter()
                .filter(|n| {
                    n.get("id")
                        .and_then(Value::as_str)
                        .is_some_and(|id| keep_ids.contains(id))
                })
                .collect();
            let kept_edges: Vec<Value> = normalized
                .get("edges")
                .and_then(Value::as_array)
                .into_iter()
                .flatten()
                .filter(|e| {
                    let f = e.get("from").and_then(Value::as_str).unwrap_or("");
                    let t = e.get("to").and_then(Value::as_str).unwrap_or("");
                    keep_ids.contains(f) && keep_ids.contains(t)
                })
                .cloned()
                .collect();
            Ok(BoardViewProjection {
                graph: json!({ "nodes": kept_nodes, "edges": kept_edges }),
                outline_markdown: None,
                open_blockers: Some(blockers),
            })
        }
        other => Err(ApiError::unprocessable(format!("非法 view 参数：{other}"))),
    }
}

#[derive(Debug, Deserialize)]
struct ReadBoardQuery {
    #[serde(default = "default_full_view")]
    view: String,
}

pub(crate) async fn agent_read_board_core(
    state: &ServerState,
    board_id: &str,
    view: &str,
) -> Result<Value, ApiError> {
    if !matches!(view, "full" | "outline" | "open_blockers") {
        return Err(ApiError::unprocessable(format!("非法 view 参数：{view}")));
    }
    let storage = Arc::clone(&state.storage);
    let bid = board_id.trim().to_owned();
    if bid.is_empty() {
        return Err(ApiError::unprocessable("缺少必填参数 board_id"));
    }
    let view_owned = view.to_owned();
    tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
        let board = storage.get_board(&bid)?;
        let (tip_opt, ckpt_cnt) = storage.get_latest_active_checkpoint(&bid)?;
        let active_ckpt_id = tip_opt
            .as_ref()
            .and_then(|t| t.get("ckpt_id").and_then(Value::as_str))
            .map(str::to_owned);
        let raw_graph = tip_opt
            .and_then(|t| t.get("graph").cloned())
            .unwrap_or_else(|| json!({ "nodes": [], "edges": [] }));
        let BoardViewProjection {
            graph: projected_graph,
            outline_markdown: outline_md,
            open_blockers: blockers,
        } = project_board_view(&raw_graph, &view_owned)?;
        let refs = if view_owned == "full" {
            storage.list_node_references(&bid, None)?
        } else {
            Vec::new()
        };
        Ok(json!({
            "ok": true,
            "board": board,
            "active_ckpt_id": active_ckpt_id,
            "checkpoint_count": ckpt_cnt,
            "view": view_owned,
            "outline_markdown": outline_md,
            "open_blockers": blockers,
            "graph": projected_graph,
            "references": refs,
        }))
    })
    .await
    .map_err(|_| ApiError::internal("读取思考画板异常中断"))?
}

async fn get_agent_board(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(board_id): AxumPath<String>,
    Query(q): Query<ReadBoardQuery>,
) -> Result<Json<Value>, ApiError> {
    let _tok = authenticate_agent_bearer(&state, &headers, &["read"]).await?;
    Ok(Json(
        agent_read_board_core(&state, &board_id, &q.view).await?,
    ))
}

#[derive(Debug, Deserialize)]
struct AgentSearchQuery {
    q: String,
    #[serde(default = "default_all_scope")]
    scope: String,
    #[serde(default = "default_search_limit")]
    limit: usize,
}

pub(crate) async fn agent_search_core(
    state: &ServerState,
    q: &str,
    scope: &str,
    limit: usize,
) -> Result<Value, ApiError> {
    let clean_q = q.trim().to_owned();
    if clean_q.is_empty() {
        return Err(ApiError::unprocessable("缺少必填参数 query"));
    }
    if !matches!(
        scope,
        "all" | "cards" | "boards" | "diaries" | "inbox" | "items"
    ) {
        return Err(ApiError::unprocessable(format!("非法 scope 参数：{scope}")));
    }
    let storage = Arc::clone(&state.storage);
    let sc = scope.to_owned();
    let lim = limit.clamp(1, 50);
    tokio::task::spawn_blocking(move || Ok(storage.workspace_search(&clean_q, &sc, lim)?))
        .await
        .map_err(|_| ApiError::internal("Agent 检索异常中断"))?
}

async fn get_agent_search(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    Query(q): Query<AgentSearchQuery>,
) -> Result<Json<Value>, ApiError> {
    let _tok = authenticate_agent_bearer(&state, &headers, &["read"]).await?;
    Ok(Json(
        agent_search_core(&state, &q.q, &q.scope, q.limit).await?,
    ))
}

pub(crate) async fn agent_reference_detail_core(
    state: &ServerState,
    doc_id: &str,
) -> Result<Value, ApiError> {
    let clean_doc = doc_id.trim().to_owned();
    if clean_doc.is_empty() {
        return Err(ApiError::unprocessable("缺少必填参数 doc_id"));
    }
    let storage = Arc::clone(&state.storage);
    let mut detail = tokio::task::spawn_blocking(move || storage.get_reference_detail(&clean_doc))
        .await
        .map_err(|_| ApiError::internal("读取文献详情异常中断"))??;
    if let Some(obj) = detail.as_object_mut() {
        obj.insert("ok".to_owned(), Value::Bool(true));
        obj.insert("mode".to_owned(), Value::String("desktop".to_owned()));
    }
    Ok(detail)
}

async fn get_agent_reference_detail(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(doc_id): AxumPath<String>,
) -> Result<Json<Value>, ApiError> {
    let _tok = authenticate_agent_bearer(&state, &headers, &["read"]).await?;
    Ok(Json(agent_reference_detail_core(&state, &doc_id).await?))
}

#[derive(Debug, Clone, Deserialize)]
pub(crate) struct AddInboxBody {
    pub title: String,
    pub content: String,
    #[serde(default = "default_sidecar")]
    pub kb_mode: String,
    pub source_path: Option<String>,
}

pub(crate) async fn agent_add_inbox_core(
    state: &ServerState,
    req: AddInboxBody,
) -> Result<Value, ApiError> {
    let storage = Arc::clone(&state.storage);
    tokio::task::spawn_blocking(move || {
        Ok(storage.find_or_ingest_document(
            &req.title,
            &req.content,
            "paste",
            req.source_path.as_deref(),
            Some(&req.kb_mode),
            false,
        )?)
    })
    .await
    .map_err(|_| ApiError::internal("入库资料收件箱异常中断"))?
}

async fn post_agent_inbox_add(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<AddInboxBody>,
) -> Result<Json<Value>, ApiError> {
    let _tok = authenticate_agent_bearer(&state, &headers, &["write"]).await?;
    Ok(Json(agent_add_inbox_core(&state, req).await?))
}

#[derive(Debug, Clone, Deserialize)]
pub(crate) struct AppendDiaryBody {
    pub content: String,
    pub diary_date: Option<String>,
    #[serde(default)]
    pub trigger_capture: bool,
    pub idempotency_key: Option<String>,
}

pub(crate) async fn agent_append_diary_core(
    state: &ServerState,
    req: AppendDiaryBody,
) -> Result<Value, ApiError> {
    let diary_date = match req.diary_date.as_deref().filter(|s| !s.trim().is_empty()) {
        Some(raw) => parse_valid_iso_date(raw)
            .ok_or_else(|| ApiError::bad_request(format!("日期非法：{raw}")))?,
        None => Local::now().format("%Y-%m-%d").to_string(),
    };
    let append_text = req.content.trim().to_owned();
    if append_text.is_empty() {
        return Err(ApiError::unprocessable("追加内容不能为空"));
    }
    let clean_idem = match req
        .idempotency_key
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        Some(k) if k.chars().count() > 256 => {
            return Err(ApiError::unprocessable(
                "idempotency_key 长度不得超过 256 个字符",
            ));
        }
        Some(k) => Some(k.to_owned()),
        None => None,
    };
    let trigger_capture = req.trigger_capture;
    let storage = Arc::clone(&state.storage);
    tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
        Ok(storage.append_diary_entry(
            &diary_date,
            &append_text,
            trigger_capture,
            clean_idem.as_deref(),
        )?)
    })
    .await
    .map_err(|_| ApiError::internal("追加日记草稿异常中断"))?
}

async fn post_agent_diary_append(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<AppendDiaryBody>,
) -> Result<Json<Value>, ApiError> {
    let _tok = authenticate_agent_bearer(&state, &headers, &["write"]).await?;
    Ok(Json(agent_append_diary_core(&state, req).await?))
}

/// Cookie-authenticated `/api/agent-tokens` router (mounted **ONLY** on [`crate::build_full_router`]).
pub fn agent_tokens_router() -> Router<Arc<ServerState>> {
    Router::new()
        .route(
            "/api/agent-tokens",
            get(get_agent_tokens).post(post_agent_token),
        )
        .route("/api/agent-tokens/{token_id}", delete(delete_agent_token))
}

/// Bearer-authenticated `/api/agent/v1/*` router shared by [`crate::build_full_router`]
/// and [`crate::build_agent_only_router`].
pub fn agent_v1_router() -> Router<Arc<ServerState>> {
    Router::new()
        .route("/api/agent/v1/health", get(get_agent_health))
        .route("/api/agent/v1/context", get(get_agent_context))
        .route("/api/agent/v1/boards/{board_id}", get(get_agent_board))
        .route(
            "/api/agent/v1/boards/attach-reference",
            post(post_agent_attach_reference).layer(DefaultBodyLimit::max(32 * 1024 * 1024)),
        )
        .route(
            "/api/agent/v1/boards/import",
            post(post_agent_board_import).layer(DefaultBodyLimit::max(32 * 1024 * 1024)),
        )
        .route("/api/agent/v1/search", get(get_agent_search))
        .route(
            "/api/agent/v1/references/{doc_id}",
            get(get_agent_reference_detail),
        )
        .route("/api/agent/v1/inbox/add", post(post_agent_inbox_add))
        .route(
            "/api/agent/v1/diaries/append",
            post(post_agent_diary_append),
        )
        .merge(ops_router())
        .merge(ai_router())
        .merge(triage_router())
        .merge(mcp_router())
}
