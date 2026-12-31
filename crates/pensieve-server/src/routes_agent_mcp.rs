//! Bearer-authenticated `/api/agent/v1/mcp/manifest`, `/api/agent/v1/mcp/resources/board-html`,
//! and unified `/api/agent/v1/mcp/call` dispatcher for `pensieve-cli mcp` <-> `pensieve-server`.

use std::env;
use std::fs;
use std::path::PathBuf;
use std::sync::Arc;

use axum::extract::{DefaultBodyLimit, State};
use axum::http::HeaderMap;
use axum::routing::{get, post};
use axum::{Json, Router};
use chrono::Utc;
use serde::de::DeserializeOwned;
use serde::Deserialize;
use serde_json::{json, Value};
use uuid::Uuid;

use crate::auth::{assert_agent_scopes, authenticate_agent_bearer, AgentTokenRecord};
use crate::error::{ApiError, AppJson};
use crate::mcp_manifest::{
    build_manifest_payload, format_mcp_envelope, locate_mcp_app_html, save_app_full_graph,
    APP_RESOURCE_MIME, APP_RESOURCE_URI,
};
use crate::routes_agent::{
    agent_add_inbox_core, agent_append_diary_core, agent_get_context_core, agent_read_board_core,
    agent_reference_detail_core, agent_search_core, AddInboxBody, AppendDiaryBody,
};
use crate::routes_agent_ai::{
    agent_diverge_card_core, agent_generate_cards_core, DivergeCardBody, GenerateCardsBody,
};
use crate::routes_agent_ops::{
    agent_attach_reference_core, agent_export_board_core, agent_import_board_core,
    agent_push_cards_core, agent_upsert_board_core, AgentAttachReferenceBody, AgentImportBoardBody,
    PushCardsBody,
};
use crate::routes_agent_triage::{
    agent_screenshot_core, agent_summarize_core, agent_triage_diagnostic_core, ScreenshotBody,
    SummarizeBody, TriageDiagnosticBody,
};
use crate::state::ServerState;

fn parse_mcp_args<T: DeserializeOwned>(args: &Value) -> Result<T, ApiError> {
    serde_json::from_value::<T>(args.clone())
        .map_err(|e| ApiError::unprocessable(format!("参数校验失败：{e}")))
}

fn resolve_server_plugin_data_dir() -> PathBuf {
    for key in ["PLUGIN_DATA", "PENSIEVE_PLUGIN_DATA"] {
        if let Ok(val) = env::var(key) {
            let trimmed = val.trim();
            if !trimmed.is_empty() {
                if let Some(rest) = trimmed
                    .strip_prefix("~/")
                    .or_else(|| trimmed.strip_prefix("~\\"))
                {
                    if let Ok(home) = env::var("HOME").or_else(|_| env::var("USERPROFILE")) {
                        return PathBuf::from(home).join(rest);
                    }
                }
                return PathBuf::from(trimmed);
            }
        }
    }
    env::var("HOME")
        .or_else(|_| env::var("USERPROFILE"))
        .map_or_else(|_| PathBuf::from("."), PathBuf::from)
        .join(".pensieve")
}

fn read_parallel_status() -> (String, bool) {
    let env_raw = env::var("PENSIEVE_PARALLEL_MODE")
        .unwrap_or_default()
        .trim()
        .to_ascii_lowercase();
    if matches!(env_raw.as_str(), "smart" | "always" | "off") {
        return (env_raw, true);
    }
    let cfg_path = resolve_server_plugin_data_dir().join("parallel_config.json");
    if let Ok(raw) = fs::read_to_string(cfg_path) {
        if let Ok(val) = serde_json::from_str::<Value>(&raw) {
            if let Some(m) = val.get("mode").and_then(Value::as_str) {
                let lower = m.trim().to_ascii_lowercase();
                if matches!(lower.as_str(), "smart" | "always" | "off") {
                    return (lower, false);
                }
            }
        }
    }
    ("smart".to_owned(), false)
}

fn write_parallel_mode(raw_mode: &str) -> Result<(String, bool), ApiError> {
    let clean = raw_mode.trim().to_ascii_lowercase();
    if !matches!(clean.as_str(), "smart" | "always" | "off") {
        return Err(ApiError::unprocessable(format!("非法并行模式：{raw_mode}")));
    }
    let dir = resolve_server_plugin_data_dir();
    fs::create_dir_all(&dir).map_err(|_| ApiError::internal("创建插件配置目录失败"))?;
    let tmp = dir.join(format!(".parallel_config.{}.tmp", Uuid::new_v4().simple()));
    let bytes = serde_json::to_vec_pretty(&json!({
        "mode": clean,
        "updated_at": Utc::now().to_rfc3339(),
    }))
    .map_err(|_| ApiError::internal("序列化并行配置失败"))?;
    fs::write(&tmp, bytes).map_err(|_| ApiError::internal("写入并行配置失败"))?;
    fs::rename(&tmp, dir.join("parallel_config.json")).map_err(|_| {
        let _ = fs::remove_file(&tmp);
        ApiError::internal("保存并行配置失败")
    })?;
    let env_raw = env::var("PENSIEVE_PARALLEL_MODE")
        .unwrap_or_default()
        .trim()
        .to_ascii_lowercase();
    let env_override = matches!(env_raw.as_str(), "smart" | "always" | "off");
    Ok((clean, env_override))
}

async fn get_mcp_manifest(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let _tok = authenticate_agent_bearer(&state, &headers, &[]).await?;
    Ok(Json(build_manifest_payload()))
}

async fn get_mcp_board_html(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let _tok = authenticate_agent_bearer(&state, &headers, &[]).await?;
    let Some((html, sha256)) = locate_mcp_app_html() else {
        return Err(ApiError::new(
            axum::http::StatusCode::NOT_FOUND,
            json!({
                "code": "mcp_app_html_missing",
                "message": "后端尚未打包 pensieve-app.html",
            }),
        ));
    };
    Ok(Json(json!({
        "ok": true,
        "uri": APP_RESOURCE_URI,
        "mime_type": APP_RESOURCE_MIME,
        "html": html,
        "sha256": sha256,
    })))
}

#[derive(Debug, Deserialize)]
struct McpCallBody {
    name: String,
    #[serde(default)]
    arguments: Value,
}

async fn dispatch_mcp_tool(
    state: Arc<ServerState>,
    tok: &AgentTokenRecord,
    name: &str,
    args: &Value,
) -> Result<Value, ApiError> {
    match name {
        "pensieve_get_context" => agent_get_context_core(&state, tok).await,
        "pensieve_read_board" | "pensieve_app_read_board" => {
            assert_agent_scopes(tok, &["read"])?;
            let bid = args.get("board_id").and_then(Value::as_str).unwrap_or("");
            let view = args.get("view").and_then(Value::as_str).unwrap_or("full");
            let mut res = agent_read_board_core(&state, bid, view).await?;
            if let Some(o) = res.as_object_mut() {
                o.insert("mode".to_owned(), Value::String("desktop".to_owned()));
            }
            Ok(res)
        }
        "pensieve_search_knowledge" | "pensieve_app_search_knowledge" => {
            assert_agent_scopes(tok, &["read"])?;
            let q = args.get("query").and_then(Value::as_str).unwrap_or("");
            let scope = args.get("scope").and_then(Value::as_str).unwrap_or("all");
            let limit = args
                .get("limit")
                .and_then(Value::as_u64)
                .and_then(|n| usize::try_from(n).ok())
                .unwrap_or(20);
            let mut res = agent_search_core(&state, q, scope, limit).await?;
            if let Some(o) = res.as_object_mut() {
                o.insert("ok".to_owned(), Value::Bool(true));
                o.insert("mode".to_owned(), Value::String("desktop".to_owned()));
            }
            Ok(res)
        }
        "pensieve_app_read_reference" => {
            assert_agent_scopes(tok, &["read"])?;
            let doc_id = args.get("doc_id").and_then(Value::as_str).unwrap_or("");
            agent_reference_detail_core(&state, doc_id).await
        }
        "pensieve_open_board" => {
            let bid = args
                .get("board_id")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_owned);
            let ops_opt = match args.get("ops") {
                None | Some(Value::Null) => None,
                Some(Value::Array(a)) => Some(a.clone()),
                Some(_) => return Err(ApiError::unprocessable("ops 必须是数组")),
            };
            let title = args
                .get("title")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_owned);
            let body = args.get("body").and_then(Value::as_str).map(str::to_owned);
            let replace_graph = args
                .get("replace_graph")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            let has_mutation = ops_opt.as_ref().is_some_and(|a| !a.is_empty())
                || replace_graph
                || title.is_some()
                || body.is_some();

            if has_mutation {
                assert_agent_scopes(tok, &["write"])?;
                let mut res = agent_push_cards_core(
                    &state,
                    PushCardsBody {
                        board_id: bid,
                        title,
                        body,
                        ops: ops_opt.unwrap_or_default(),
                        replace_graph,
                    },
                )
                .await?;
                let has_read = tok.scopes.iter().any(|s| s == "read");
                let boards = if has_read {
                    let st = Arc::clone(&state.storage);
                    tokio::task::spawn_blocking(move || st.list_boards(Some(20)))
                        .await
                        .map_err(|_| ApiError::internal("画板列表读取异常中断"))??
                } else {
                    res.get("board").cloned().into_iter().collect::<Vec<_>>()
                };
                if let Some(o) = res.as_object_mut() {
                    o.insert("mode".to_owned(), Value::String("desktop".to_owned()));
                    o.insert("boards".to_owned(), Value::Array(boards));
                }
                return Ok(res);
            }

            assert_agent_scopes(tok, &["read"])?;
            if let Some(ref b) = bid {
                let mut res = agent_read_board_core(&state, b, "full").await?;
                if let Some(o) = res.as_object_mut() {
                    o.insert("mode".to_owned(), Value::String("desktop".to_owned()));
                }
                return Ok(res);
            }
            let st = Arc::clone(&state.storage);
            let boards = tokio::task::spawn_blocking(move || st.list_boards(Some(20)))
                .await
                .map_err(|_| ApiError::internal("画板列表读取异常中断"))??;
            if let Some(first_id) = boards
                .first()
                .and_then(|b| b.get("board_id"))
                .and_then(Value::as_str)
            {
                let mut res = agent_read_board_core(&state, first_id, "full").await?;
                if let Some(o) = res.as_object_mut() {
                    o.insert("mode".to_owned(), Value::String("desktop".to_owned()));
                    o.insert("boards".to_owned(), Value::Array(boards));
                }
                return Ok(res);
            }
            assert_agent_scopes(tok, &["write"])?;
            let mut created =
                agent_upsert_board_core(&state, json!({ "title": "思考画板", "body": "" })).await?;
            if let Some(o) = created.as_object_mut() {
                let b = o.get("board").cloned().unwrap_or(Value::Null);
                o.insert("mode".to_owned(), Value::String("desktop".to_owned()));
                o.insert("boards".to_owned(), json!([b]));
            }
            Ok(created)
        }
        "pensieve_upsert_board" => {
            assert_agent_scopes(tok, &["write"])?;
            agent_upsert_board_core(&state, args.clone()).await
        }
        "pensieve_push_cards" => {
            assert_agent_scopes(tok, &["write"])?;
            let req: PushCardsBody = parse_mcp_args(args)?;
            let mut res = agent_push_cards_core(&state, req).await?;
            if let Some(o) = res.as_object_mut() {
                o.insert("mode".to_owned(), Value::String("desktop".to_owned()));
            }
            Ok(res)
        }
        "pensieve_triage_diagnostic" | "pensieve_app_triage_diagnostic" => {
            let mut req: TriageDiagnosticBody = parse_mcp_args(args)?;
            if name == "pensieve_app_triage_diagnostic" {
                req.persist = true;
            }
            agent_triage_diagnostic_core(&state, tok, req).await
        }
        "pensieve_attach_reference" => {
            assert_agent_scopes(tok, &["write"])?;
            let req: AgentAttachReferenceBody = parse_mcp_args(args)?;
            agent_attach_reference_core(&state, req).await
        }
        "pensieve_add_inbox" | "pensieve_app_save_to_inbox" => {
            assert_agent_scopes(tok, &["write"])?;
            let req: AddInboxBody = parse_mcp_args(args)?;
            let mut res = agent_add_inbox_core(&state, req).await?;
            if name == "pensieve_app_save_to_inbox" {
                if let Some(o) = res.as_object_mut() {
                    o.insert("mode".to_owned(), Value::String("desktop".to_owned()));
                }
            }
            Ok(res)
        }
        "pensieve_append_diary" => {
            assert_agent_scopes(tok, &["write"])?;
            let req: AppendDiaryBody = parse_mcp_args(args)?;
            agent_append_diary_core(&state, req).await
        }
        "pensieve_generate_cards" => {
            let req: GenerateCardsBody = parse_mcp_args(args)?;
            let mut res = agent_generate_cards_core(state, tok, req).await?;
            if let Some(o) = res.as_object_mut() {
                o.insert("mode".to_owned(), Value::String("desktop".to_owned()));
            }
            Ok(res)
        }
        "pensieve_diverge_card" => {
            let req: DivergeCardBody = parse_mcp_args(args)?;
            let mut res = agent_diverge_card_core(state, tok, req).await?;
            if let Some(o) = res.as_object_mut() {
                o.insert("mode".to_owned(), Value::String("desktop".to_owned()));
            }
            Ok(res)
        }
        "pensieve_summarize" => {
            let req: SummarizeBody = parse_mcp_args(args)?;
            agent_summarize_core(&state, tok, req).await
        }
        "pensieve_capture_screenshot" => {
            let req: ScreenshotBody = parse_mcp_args(args)?;
            agent_screenshot_core(&state, tok, req).await
        }
        "pensieve_app_list_boards" => {
            assert_agent_scopes(tok, &["read"])?;
            let st = Arc::clone(&state.storage);
            let boards = tokio::task::spawn_blocking(move || st.list_boards(Some(20)))
                .await
                .map_err(|_| ApiError::internal("画板列表查询异常中断"))??;
            Ok(json!({ "mode": "desktop", "boards": boards }))
        }
        "pensieve_app_save_graph" => {
            assert_agent_scopes(tok, &["write"])?;
            save_app_full_graph(&state, args).await
        }
        "pensieve_app_import_board" => {
            assert_agent_scopes(tok, &["write"])?;
            let req: AgentImportBoardBody = parse_mcp_args(args)?;
            let mut res = agent_import_board_core(&state, req).await?;
            if let Some(o) = res.as_object_mut() {
                o.insert("mode".to_owned(), Value::String("desktop".to_owned()));
            }
            Ok(res)
        }
        "pensieve_app_export_board" => {
            assert_agent_scopes(tok, &["read"])?;
            let bid = args.get("board_id").and_then(Value::as_str).unwrap_or("");
            let fmt = args.get("format").and_then(Value::as_str).unwrap_or("md");
            let inc = args
                .get("include_candidates")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            let dir = args
                .get("direction")
                .and_then(Value::as_str)
                .unwrap_or("TD");
            let theme = args
                .get("svg_theme")
                .and_then(Value::as_str)
                .unwrap_or("adaptive");
            agent_export_board_core(&state, bid, fmt, inc, dir, theme).await
        }
        "pensieve_app_get_parallel_status" => {
            assert_agent_scopes(tok, &["read"])?;
            let (mode, env_override) = read_parallel_status();
            Ok(json!({
                "ok": true,
                "mode": "desktop",
                "parallel_mode": mode,
                "env_override": env_override,
            }))
        }
        "pensieve_app_set_parallel_mode" => {
            assert_agent_scopes(tok, &["write"])?;
            let raw_mode = args.get("mode").and_then(Value::as_str).unwrap_or("");
            let (saved, env_override) = write_parallel_mode(raw_mode)?;
            Ok(json!({
                "ok": true,
                "mode": "desktop",
                "parallel_mode": saved,
                "env_override": env_override,
            }))
        }
        other => Err(ApiError::new(
            axum::http::StatusCode::NOT_FOUND,
            json!({
                "code": "unknown_mcp_tool",
                "message": format!("未知 MCP 工具：{other}"),
            }),
        )),
    }
}

async fn post_mcp_call(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<McpCallBody>,
) -> Result<Json<Value>, ApiError> {
    let tok = authenticate_agent_bearer(&state, &headers, &[]).await?;
    let tool_name = req.name.trim().to_owned();
    if tool_name.is_empty() {
        return Err(ApiError::unprocessable("缺少 MCP 工具名 name"));
    }
    let args = if req.arguments.is_object() {
        req.arguments
    } else {
        json!({})
    };
    let result = dispatch_mcp_tool(state, &tok, &tool_name, &args).await?;
    Ok(Json(format_mcp_envelope(&tool_name, result)))
}

pub(crate) fn mcp_router() -> Router<Arc<ServerState>> {
    Router::new()
        .route("/api/agent/v1/mcp/manifest", get(get_mcp_manifest))
        .route(
            "/api/agent/v1/mcp/resources/board-html",
            get(get_mcp_board_html),
        )
        .route(
            "/api/agent/v1/mcp/call",
            post(post_mcp_call).layer(DefaultBodyLimit::max(32 * 1024 * 1024)),
        )
}
