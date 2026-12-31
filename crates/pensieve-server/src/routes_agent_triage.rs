//! Bearer-authenticated `/api/agent/v1/thinking/summarize`,
//! `/api/agent/v1/thinking/triage-diagnostic`, and `/api/agent/v1/screenshot` routes.

use std::sync::Arc;

use axum::extract::State;
use axum::http::HeaderMap;
use axum::routing::post;
use axum::{Json, Router};
use chrono::Utc;
use pensieve_io::{render_board_svg, SvgThemeMode};
use pensieve_storage::{BoardUpdatePatch, CreateCheckpointParams};
use pensieve_thinking::{
    apply_graph_ops_batch, normalize_graph_state, parse_diagnostic_to_graph_ops,
    synthesize_graph_to_markdown,
};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::auth::{assert_agent_scopes, authenticate_agent_bearer, AgentTokenRecord};
use crate::error::{ApiError, AppJson};
use crate::state::ServerState;

const MAX_SCREENSHOT_BYTES: usize = 4 * 1024 * 1024;

fn default_true() -> bool {
    true
}
fn default_concise() -> String {
    "concise".to_owned()
}
fn default_window() -> String {
    "window".to_owned()
}
fn default_png() -> String {
    "png".to_owned()
}
fn default_light() -> String {
    "light".to_owned()
}
fn default_vertical() -> String {
    "vertical".to_owned()
}

#[derive(Debug, Clone, Deserialize)]
pub(crate) struct SummarizeBody {
    pub text: Option<String>,
    pub board_id: Option<String>,
    #[serde(default = "default_concise")]
    pub style: String,
    #[serde(default = "default_true")]
    pub include_reference_footnotes: bool,
    pub save_to_board_title: Option<String>,
}

pub(crate) async fn agent_summarize_core(
    state: &ServerState,
    token_rec: &AgentTokenRecord,
    req: SummarizeBody,
) -> Result<Value, ApiError> {
    let has_board_id = req
        .board_id
        .as_deref()
        .is_some_and(|s| !s.trim().is_empty());
    if has_board_id {
        assert_agent_scopes(token_rec, &["ai", "read"])?;
    } else {
        assert_agent_scopes(token_rec, &["ai"])?;
    }
    if !matches!(
        req.style.as_str(),
        "concise" | "detailed" | "action_oriented"
    ) {
        return Err(ApiError::unprocessable("不支持的总结风格"));
    }
    let save_title = req
        .save_to_board_title
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned);
    if save_title.is_some() {
        assert_agent_scopes(token_rec, &["write"])?;
    }

    let storage = Arc::clone(&state.storage);
    tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
        let (bid_opt, title, body_text, graph) = if let Some(bid) = req
            .board_id
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            let b = storage.get_board(bid)?;
            let (tip_opt, _) = storage.get_latest_active_checkpoint(bid)?;
            let g = tip_opt
                .and_then(|t| t.get("graph").cloned())
                .map(|g| normalize_graph_state(&g))
                .unwrap_or_else(|| json!({ "nodes": [], "edges": [] }));
            (
                Some(bid.to_owned()),
                b["title"].as_str().unwrap_or("思考总结").to_owned(),
                req.text
                    .unwrap_or_else(|| b["body"].as_str().unwrap_or("").to_owned()),
                g,
            )
        } else {
            let txt = req.text.unwrap_or_default();
            if txt.trim().is_empty() {
                return Err(ApiError::unprocessable("请提供 text 或 board_id"));
            }
            (
                None,
                "思考总结".to_owned(),
                txt,
                json!({ "nodes": [], "edges": [] }),
            )
        };

        let synth = synthesize_graph_to_markdown(&graph, req.include_reference_footnotes);
        let key_points: Vec<String> = graph
            .get("nodes")
            .and_then(Value::as_array)
            .map(|arr| {
                arr.iter()
                    .filter(|n| {
                        !matches!(
                            n.get("kind").and_then(Value::as_str),
                            Some("ghost_question" | "source")
                        )
                    })
                    .filter_map(|n| n.get("label").and_then(Value::as_str).map(str::to_owned))
                    .take(6)
                    .collect()
            })
            .unwrap_or_default();
        let action_items: Vec<String> = graph
            .get("nodes")
            .and_then(Value::as_array)
            .map(|arr| {
                arr.iter()
                    .filter(|n| n.get("kind").and_then(Value::as_str) == Some("action"))
                    .filter_map(|n| n.get("label").and_then(Value::as_str).map(str::to_owned))
                    .collect()
            })
            .unwrap_or_default();

        let exec_summary = if !key_points.is_empty() {
            key_points
                .iter()
                .take(2)
                .cloned()
                .collect::<Vec<_>>()
                .join("；")
        } else {
            body_text.trim().chars().take(160).collect()
        };
        let markdown = if !synth.markdown.is_empty() {
            synth.markdown.clone()
        } else {
            format!("# {title}\n\n{exec_summary}")
        };
        let saved_board = match save_title {
            Some(ref st) => Some(storage.create_board(Some(st), Some(&markdown))?),
            None => None,
        };

        Ok(json!({
            "ok": true,
            "board_id": bid_opt,
            "style": req.style,
            "title": title,
            "executive_summary": exec_summary,
            "key_points": key_points,
            "action_items": action_items,
            "markdown": markdown,
            "synthesized_markdown": (!synth.markdown.is_empty()).then_some(synth.markdown),
            "excluded_reference_count": synth.excluded_reference_count,
            "excluded_candidate_count": synth.excluded_candidate_count,
            "saved_board": saved_board,
            "meta": {},
        }))
    })
    .await
    .map_err(|_| ApiError::internal("总结画板异常中断"))?
}

async fn post_agent_summarize(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<SummarizeBody>,
) -> Result<Json<Value>, ApiError> {
    let tok = authenticate_agent_bearer(&state, &headers, &["ai"]).await?;
    Ok(Json(agent_summarize_core(&state, &tok, req).await?))
}

#[derive(Debug, Clone, Deserialize)]
pub(crate) struct TriageDiagnosticBody {
    pub raw_text: String,
    pub board_id: Option<String>,
    pub title: Option<String>,
    pub parent_node_id: Option<String>,
    #[serde(default = "default_true")]
    pub recall_pitfalls: bool,
    #[serde(default = "default_true")]
    pub persist: bool,
}

pub(crate) async fn agent_triage_diagnostic_core(
    state: &ServerState,
    token_rec: &AgentTokenRecord,
    req: TriageDiagnosticBody,
) -> Result<Value, ApiError> {
    let has_board_id = req
        .board_id
        .as_deref()
        .is_some_and(|s| !s.trim().is_empty());
    if req.persist && (req.recall_pitfalls || has_board_id) {
        assert_agent_scopes(token_rec, &["read", "write"])?;
    } else {
        assert_agent_scopes(token_rec, &[if req.persist { "write" } else { "read" }])?;
    }
    let can_read_boards = token_rec.scopes.iter().any(|s| s == "read");
    let plan = parse_diagnostic_to_graph_ops(&req.raw_text, req.parent_node_id.as_deref(), None)
        .map_err(|e| ApiError::unprocessable(e.to_string()))?;

    let storage = Arc::clone(&state.storage);
    tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
        let clean_bid = req
            .board_id
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned);
        let (existing_board, parent_ckpt_id, base_graph, board_body) =
            if let Some(ref bid) = clean_bid {
                let b = storage.get_board(bid)?;
                let (tip_opt, _) = storage.get_latest_active_checkpoint(bid)?;
                let pid = tip_opt
                    .as_ref()
                    .and_then(|t| t.get("ckpt_id").and_then(Value::as_str))
                    .map(str::to_owned);
                let g = tip_opt
                    .and_then(|t| t.get("graph").cloned())
                    .map(|g| normalize_graph_state(&g))
                    .unwrap_or_else(|| json!({ "nodes": [], "edges": [] }));
                let bb = b["body"].as_str().unwrap_or("").to_owned();
                (Some(b), pid, g, bb)
            } else {
                (
                    None,
                    None,
                    json!({ "nodes": [], "edges": [] }),
                    String::new(),
                )
            };

        let recalled_hits = if req.recall_pitfalls && !plan.keywords.is_empty() {
            storage.recall_pitfalls(&plan.keywords, clean_bid.as_deref(), 3)?
        } else {
            Vec::new()
        };

        let mut all_ops = plan.ops.clone();
        for (idx, hit) in recalled_hits.iter().enumerate() {
            let hid = format!("{}_pit{idx}", plan.root_node_id);
            all_ops.push(json!({
                "op": "upsert_node",
                "id": hid,
                "kind": "con",
                "tag": "历史踩坑",
                "dev_status": "pitfall",
                "stage": "candidate",
                "origin": "ai_diverged",
                "label": hit.get("label").and_then(Value::as_str).unwrap_or("历史踩坑参考"),
                "parent_id": plan.root_node_id,
                "note": format!("来自画板《{}》", hit.get("board_title").and_then(Value::as_str).unwrap_or("")),
            }));
        }

        let working = apply_graph_ops_batch(&base_graph, &all_ops);
        if !req.persist {
            return Ok(json!({
                "ok": true,
                "mode": "desktop",
                "persisted": false,
                "created": false,
                "diagnostic_kind": plan.diagnostic_kind,
                "summary_title": plan.summary_title,
                "root_node_id": plan.root_node_id,
                "anchors": plan.anchors,
                "keywords": plan.keywords,
                "risk_count": plan.risk_count,
                "recalled_pitfalls": recalled_hits,
                "applied_ops": all_ops.len(),
                "ops": all_ops,
                "board": existing_board,
                "boards": null,
                "checkpoint_id": parent_ckpt_id,
                "graph": working,
            }));
        }

        let created = existing_board.is_none();
        let board = match existing_board {
            Some(b) => {
                if let Some(t) = req.title.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
                    let bid = b["board_id"].as_str().unwrap_or("");
                    storage.update_board(
                        bid,
                        &BoardUpdatePatch {
                            title: Some(t.to_owned()),
                            ..BoardUpdatePatch::default()
                        },
                    )?
                } else {
                    b
                }
            }
            None => {
                let resolved_title = req
                    .title
                    .as_deref()
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .unwrap_or(&plan.summary_title);
                storage.create_board(Some(resolved_title), Some(""))?
            }
        };
        let bid = board["board_id"].as_str().unwrap_or("").to_owned();
        let ckpt = storage.create_checkpoint(&CreateCheckpointParams {
            diary_id: bid.clone(),
            parent_ckpt_id,
            diary_body_snapshot: board_body,
            graph: working.clone(),
            pinned_rag: None,
            branch_name: None,
            metrics: json!({
                "source": "diagnostic_triage",
                "diagnostic_kind": plan.diagnostic_kind,
                "applied_ops": all_ops.len(),
            }),
            profile_snapshot: None,
            trigger_kind: "manual".to_owned(),
            focus_node_id: Some(plan.root_node_id.clone()),
        })?;
        let refreshed = storage.get_board(&bid).unwrap_or(board);
        let boards_list = if can_read_boards {
            storage.list_boards(Some(20))?
        } else {
            vec![refreshed.clone()]
        };

        Ok(json!({
            "ok": true,
            "mode": "desktop",
            "persisted": true,
            "created": created,
            "diagnostic_kind": plan.diagnostic_kind,
            "summary_title": plan.summary_title,
            "root_node_id": plan.root_node_id,
            "anchors": plan.anchors,
            "keywords": plan.keywords,
            "risk_count": plan.risk_count,
            "recalled_pitfalls": recalled_hits,
            "applied_ops": all_ops.len(),
            "ops": all_ops,
            "board": refreshed,
            "boards": boards_list,
            "checkpoint_id": ckpt["ckpt_id"],
            "graph": working,
        }))
    })
    .await
    .map_err(|_| ApiError::internal("诊断拆解异常中断"))?
}

async fn post_agent_triage_diagnostic(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<TriageDiagnosticBody>,
) -> Result<Json<Value>, ApiError> {
    let tok = authenticate_agent_bearer(&state, &headers, &[]).await?;
    Ok(Json(agent_triage_diagnostic_core(&state, &tok, req).await?))
}

#[derive(Debug, Clone, Deserialize)]
pub(crate) struct ScreenshotBody {
    #[serde(default = "default_window")]
    pub target: String,
    pub board_id: Option<String>,
    #[serde(default = "default_png")]
    pub format: String,
    #[serde(default = "default_light")]
    pub theme: String,
    #[serde(default = "default_vertical")]
    pub layout_mode: String,
    #[serde(default)]
    pub include_candidates: bool,
}

pub(crate) async fn agent_screenshot_core(
    state: &ServerState,
    token_rec: &AgentTokenRecord,
    req: ScreenshotBody,
) -> Result<Value, ApiError> {
    if req.target == "window" {
        assert_agent_scopes(token_rec, &["screen"])?;
        if req.format == "svg" {
            return Err(ApiError::unprocessable_detail(json!({
                "code": "invalid_format",
                "message": "实时窗口截屏仅支持 png 或 jpeg；如需矢量图，请传 target='board' 与 format='svg'",
            })));
        }
        return Err(ApiError::new(
            axum::http::StatusCode::SERVICE_UNAVAILABLE,
            json!({
                "code": "screenshot_unavailable",
                "message": "当前非桌面窗口桥接模式；如需画板矢量图，请传 target='board' 与 format='svg'",
            }),
        ));
    }
    if req.target != "board" {
        return Err(ApiError::unprocessable("target 仅支持 window 或 board"));
    }
    assert_agent_scopes(token_rec, &["read"])?;
    let clean_bid = req
        .board_id
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| {
            ApiError::unprocessable_detail(json!({
                "code": "missing_board_id",
                "message": "target='board' 时必须提供 board_id",
            }))
        })?
        .to_owned();
    if req.format != "svg" {
        return Err(ApiError::new(
            axum::http::StatusCode::SERVICE_UNAVAILABLE,
            json!({
                "code": "screenshot_unavailable",
                "message": "纯服务端模式下画板快照支持 format='svg'",
            }),
        ));
    }

    let storage = Arc::clone(&state.storage);
    let theme_str = req.theme.clone();
    let horizontal = req.layout_mode == "horizontal";
    let inc_cand = req.include_candidates;

    tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
        let board = storage.get_board(&clean_bid)?;
        let (tip_opt, _) = storage.get_latest_active_checkpoint(&clean_bid)?;
        let graph = tip_opt
            .and_then(|t| t.get("graph").cloned())
            .map(|g| normalize_graph_state(&g))
            .unwrap_or_else(|| json!({ "nodes": [], "edges": [] }));
        let refs = storage.list_node_references(&clean_bid, None)?;
        let svg_theme = if theme_str == "dark" {
            SvgThemeMode::Dark
        } else {
            SvgThemeMode::Light
        };
        let (svg_markup, width, height) = render_board_svg(
            board["title"].as_str().unwrap_or("思考画板"),
            &graph,
            inc_cand,
            horizontal,
            svg_theme,
            Some(&refs),
        );
        let byte_len = svg_markup.len();
        if byte_len > MAX_SCREENSHOT_BYTES {
            return Err(ApiError::payload_too_large("画板矢量图体积超过 4MB 上限"));
        }
        Ok(json!({
            "ok": true,
            "target": "board",
            "board_id": clean_bid,
            "format": "svg",
            "mime_type": "image/svg+xml",
            "width": width,
            "height": height,
            "bytes": byte_len,
            "route": format!("/write?board={clean_bid}"),
            "theme": theme_str,
            "window_state": null,
            "captured_at": Utc::now().to_rfc3339(),
            "image_base64": null,
            "svg": svg_markup,
        }))
    })
    .await
    .map_err(|_| ApiError::internal("渲染画板矢量图异常中断"))?
}

async fn post_agent_screenshot(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<ScreenshotBody>,
) -> Result<Json<Value>, ApiError> {
    let tok = authenticate_agent_bearer(&state, &headers, &[]).await?;
    Ok(Json(agent_screenshot_core(&state, &tok, req).await?))
}

pub(crate) fn triage_router() -> Router<Arc<ServerState>> {
    Router::new()
        .route("/api/agent/v1/summarize", post(post_agent_summarize))
        .route(
            "/api/agent/v1/thinking/summarize",
            post(post_agent_summarize),
        )
        .route(
            "/api/agent/v1/thinking/triage-diagnostic",
            post(post_agent_triage_diagnostic),
        )
        .route("/api/agent/v1/screenshot", post(post_agent_screenshot))
}
