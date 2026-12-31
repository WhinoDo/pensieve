//! Bearer-authenticated `/api/agent/v1/boards/import`, `/api/agent/v1/boards/{board_id}/export`,
//! and `/api/agent/v1/references/attach` routes.

use std::path::Path;
use std::str::FromStr;
use std::sync::Arc;

use axum::extract::{DefaultBodyLimit, Path as AxumPath, Query, State};
use axum::http::HeaderMap;
use axum::routing::{get, post};
use axum::{Json, Router};
use base64::engine::general_purpose::STANDARD as BASE64_STD;
use base64::Engine;
use pensieve_domain::sha256_hex;
use pensieve_io::{
    export_board_payload, import_board_payload, ExportFormat, ExportOptions, MermaidDirection,
    SvgThemeMode, MAX_ARCHIVE_BYTES,
};
use pensieve_storage::CreateCheckpointParams;
use pensieve_thinking::{apply_graph_ops_batch, normalize_graph_state};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::auth::authenticate_agent_bearer;
use crate::error::{ApiError, AppJson};
use crate::state::ServerState;

fn default_auto() -> String {
    "auto".to_owned()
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
fn default_sidecar() -> String {
    "sidecar".to_owned()
}
fn default_true() -> bool {
    true
}

#[derive(Debug, Clone, Deserialize)]
pub(crate) struct AgentImportBoardBody {
    pub filename: Option<String>,
    #[serde(default = "default_auto")]
    pub format: String,
    pub content_text: Option<String>,
    pub content_base64: Option<String>,
    pub title_override: Option<String>,
}

pub(crate) async fn agent_import_board_core(
    state: &ServerState,
    req: AgentImportBoardBody,
) -> Result<Value, ApiError> {
    if let Some(ref b64) = req.content_base64 {
        if b64.trim().len() > MAX_ARCHIVE_BYTES.div_ceil(3) * 4 + 4096 {
            return Err(ApiError::payload_too_large("上传文件超过 16 MiB 上限"));
        }
    }
    let storage = Arc::clone(&state.storage);
    tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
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
            .unwrap_or(&imported.title);
        let board = storage.create_board(Some(final_title), Some(&imported.body))?;
        let bid = board["board_id"].as_str().unwrap_or("").to_owned();
        let ckpt = storage.create_checkpoint(&CreateCheckpointParams {
            diary_id: bid.clone(),
            parent_ckpt_id: None,
            diary_body_snapshot: imported.body.clone(),
            graph: imported.graph.clone(),
            pinned_rag: None,
            branch_name: None,
            metrics: json!({
                "import_format": imported.source_format.as_str(),
                "source": "agent_import",
            }),
            profile_snapshot: None,
            trigger_kind: "manual".to_owned(),
            focus_node_id: None,
        })?;
        let refreshed = storage.get_board(&bid).unwrap_or(board);
        Ok(json!({
            "ok": true,
            "board": refreshed,
            "checkpoint_id": ckpt["ckpt_id"],
            "source_format": imported.source_format.as_str(),
            "graph": imported.graph,
            "suggest_ai_extract": imported.suggest_ai_extract,
        }))
    })
    .await
    .map_err(|_| ApiError::internal("Agent 导入画板异常中断"))?
}

pub(crate) async fn post_agent_board_import(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<AgentImportBoardBody>,
) -> Result<Json<Value>, ApiError> {
    let _tok = authenticate_agent_bearer(&state, &headers, &["write"]).await?;
    Ok(Json(agent_import_board_core(&state, req).await?))
}

#[derive(Debug, Deserialize)]
struct AgentExportQuery {
    #[serde(default = "default_md")]
    format: String,
    #[serde(default)]
    include_candidates: bool,
    #[serde(default = "default_td")]
    direction: String,
    #[serde(default = "default_adaptive")]
    svg_theme: String,
}

pub(crate) async fn agent_export_board_core(
    state: &ServerState,
    board_id: &str,
    format_str: &str,
    include_candidates: bool,
    direction_str: &str,
    svg_theme_str: &str,
) -> Result<Value, ApiError> {
    let fmt =
        ExportFormat::from_str(format_str).map_err(|e| ApiError::bad_request(e.to_string()))?;
    let dir = MermaidDirection::from_str(direction_str)
        .map_err(|e| ApiError::bad_request(e.to_string()))?;
    let theme =
        SvgThemeMode::from_str(svg_theme_str).map_err(|e| ApiError::bad_request(e.to_string()))?;
    let bid = board_id.trim().to_owned();
    let storage = Arc::clone(&state.storage);
    tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
        let board = storage.get_board(&bid)?;
        let (tip_opt, _) = storage.get_latest_active_checkpoint(&bid)?;
        let graph = tip_opt
            .and_then(|t| t.get("graph").cloned())
            .map(|g| normalize_graph_state(&g))
            .unwrap_or_else(|| json!({ "nodes": [], "edges": [] }));
        let refs = if fmt == ExportFormat::Dossier {
            Some(storage.list_node_references(&bid, None)?)
        } else {
            None
        };
        let opts = ExportOptions {
            fmt,
            board_id: Some(&bid),
            title: board["title"].as_str().unwrap_or("思考画板"),
            body: board["body"].as_str().unwrap_or(""),
            graph: &graph,
            mood: board["mood"].as_str(),
            energy: board["energy"].as_str(),
            include_candidates: include_candidates || fmt == ExportFormat::Json,
            direction: dir,
            references: refs.as_deref(),
            svg_theme: theme,
        };
        let (data, mime, filename) =
            export_board_payload(&opts).map_err(|e| ApiError::bad_request(e.to_string()))?;
        let text_val = (fmt != ExportFormat::Xmind)
            .then(|| String::from_utf8(data.clone()).ok())
            .flatten();
        Ok(json!({
            "ok": true,
            "board_id": bid,
            "format": fmt.as_str(),
            "filename": filename,
            "mime_type": mime,
            "content_base64": BASE64_STD.encode(&data),
            "content_text": text_val,
        }))
    })
    .await
    .map_err(|_| ApiError::internal("Agent 导出画板异常中断"))?
}

async fn get_agent_board_export(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AxumPath(board_id): AxumPath<String>,
    Query(q): Query<AgentExportQuery>,
) -> Result<Json<Value>, ApiError> {
    let _tok = authenticate_agent_bearer(&state, &headers, &["read"]).await?;
    Ok(Json(
        agent_export_board_core(
            &state,
            &board_id,
            &q.format,
            q.include_candidates,
            &q.direction,
            &q.svg_theme,
        )
        .await?,
    ))
}

#[derive(Debug, Clone, Deserialize)]
pub(crate) struct AgentAttachReferenceBody {
    pub board_id: Option<String>,
    pub board_title: Option<String>,
    pub doc_id: Option<String>,
    pub title: Option<String>,
    pub content: Option<String>,
    pub filename: Option<String>,
    pub content_base64: Option<String>,
    #[serde(default = "default_sidecar")]
    pub kb_mode: String,
    pub source_path: Option<String>,
    pub node_id: Option<String>,
    pub parent_node_id: Option<String>,
    #[serde(default = "default_true")]
    pub create_source_node: bool,
    pub anchor_quote: Option<String>,
    pub anchor_start: Option<usize>,
    pub anchor_end: Option<usize>,
}

pub(crate) async fn agent_attach_reference_core(
    state: &ServerState,
    req: AgentAttachReferenceBody,
) -> Result<Value, ApiError> {
    let clean_doc_id = req
        .doc_id
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned);
    let clean_board_id = req
        .board_id
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned);
    let clean_parent = req
        .parent_node_id
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned);
    let clean_node = req
        .node_id
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned);
    let clean_filename = req
        .filename
        .as_deref()
        .and_then(|f| Path::new(f).file_name()?.to_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned);

    if !req.create_source_node {
        let tgt = clean_node
            .as_deref()
            .or(clean_parent.as_deref())
            .unwrap_or("");
        if tgt.is_empty() {
            return Err(ApiError::unprocessable(
                "create_source_node=false 时必须指定已存在的 node_id",
            ));
        }
        if clean_board_id.is_none() {
            return Err(ApiError::not_found(format!(
                "目标节点 {tgt} 不存在于新建空白思考画板"
            )));
        }
    } else if clean_board_id.is_none() && clean_parent.is_some() {
        return Err(ApiError::not_found("父节点不存在于新建空白思考画板"));
    }

    let mut warnings = Vec::new();
    let (extracted_text, derived_title) = if clean_doc_id.is_some() {
        (String::new(), "参考文献".to_owned())
    } else {
        let mut txt = req.content.as_deref().unwrap_or("").trim().to_owned();
        if txt.is_empty() {
            if let Some(ref b64) = req.content_base64 {
                let trimmed_b64 = b64.trim();
                if trimmed_b64.len() > pensieve_ingest::MAX_UPLOAD.div_ceil(3) * 4 + 4096 {
                    return Err(ApiError::payload_too_large("文献文件超过 20 MiB 上限"));
                }
                let raw_bytes = BASE64_STD.decode(trimmed_b64).map_err(|_| {
                    ApiError::unprocessable("content_base64 不是合法的 Base64 数据")
                })?;
                if raw_bytes.is_empty() {
                    return Err(ApiError::unprocessable("上传的文献文件为空"));
                }
                if raw_bytes.len() > pensieve_ingest::MAX_UPLOAD {
                    return Err(ApiError::payload_too_large("文献文件超过 20 MiB 上限"));
                }
                let fname = clean_filename.as_deref().ok_or_else(|| {
                    ApiError::unprocessable("上传 content_base64 时必须提供带扩展名的 filename")
                })?;
                let parsed = pensieve_ingest::parse_document_by_filename(fname, &raw_bytes)
                    .map_err(|e| ApiError::unprocessable(e.to_string()))?;
                txt = parsed.content.trim().to_owned();
                warnings = parsed.warnings;
            }
        }
        if txt.is_empty() {
            return Err(ApiError::unprocessable(
                "请提供已有 doc_id、文献正文 content，或二进制文件（filename + content_base64）",
            ));
        }
        let stem = clean_filename
            .as_deref()
            .and_then(|f| Path::new(f).file_stem()?.to_str())
            .unwrap_or("");
        let dt = req
            .title
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .or_else(|| (!stem.is_empty()).then_some(stem))
            .unwrap_or("参考文献")
            .chars()
            .take(300)
            .collect::<String>();
        (txt, dt)
    };

    let storage = Arc::clone(&state.storage);
    tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
        let (mut board, created_board, parent_ckpt_id, mut working, board_body) =
            if let Some(ref bid) = clean_board_id {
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
                (Some(b), false, pid, g, bb)
            } else {
                (
                    None,
                    true,
                    None,
                    json!({ "nodes": [], "edges": [] }),
                    String::new(),
                )
            };

        let existing_ids: Vec<String> = working
            .get("nodes")
            .and_then(Value::as_array)
            .map(|a| {
                a.iter()
                    .filter_map(|n| n.get("id").and_then(Value::as_str).map(str::to_owned))
                    .collect()
            })
            .unwrap_or_default();
        if req.create_source_node {
            if let Some(ref pid) = clean_parent {
                if !existing_ids.iter().any(|x| x == pid) {
                    return Err(ApiError::not_found(format!(
                        "父节点 {pid} 不存在于当前思考画板"
                    )));
                }
            }
        } else {
            let tgt = clean_node
                .as_deref()
                .or(clean_parent.as_deref())
                .unwrap_or("");
            if !existing_ids.iter().any(|x| x == tgt) {
                return Err(ApiError::not_found(format!(
                    "目标节点 {tgt} 不存在于当前思考画板"
                )));
            }
        }

        let resolved_doc_id = if let Some(did) = clean_doc_id {
            let _ = storage.get_reference_detail(&did)?;
            did
        } else {
            let ing = storage.find_or_ingest_document(
                &derived_title,
                &extracted_text,
                "paste",
                req.source_path.as_deref().or(clean_filename.as_deref()),
                Some(&req.kb_mode),
                true,
            )?;
            ing["doc_id"]
                .as_str()
                .ok_or_else(|| ApiError::internal("参考文献入库失败"))?
                .to_owned()
        };

        if board.is_none() {
            let btitle = req
                .board_title
                .as_deref()
                .filter(|s| !s.trim().is_empty())
                .unwrap_or(&derived_title);
            board = Some(storage.create_board(Some(btitle), Some(""))?);
        }
        let b_val = board.ok_or_else(|| ApiError::internal("画板创建失败"))?;
        let bid = b_val["board_id"].as_str().unwrap_or("").to_owned();

        let mut ops = Vec::new();
        let (source_node_id, bound) = if req.create_source_node {
            let seed = format!(
                "{resolved_doc_id}:{}:{}:{}",
                clean_parent.as_deref().unwrap_or("root"),
                req.anchor_start.unwrap_or(0),
                req.anchor_quote.as_deref().unwrap_or("")
            );
            let snid =
                clean_node.unwrap_or_else(|| format!("src_{}", &sha256_hex(seed.as_bytes())[..8]));
            let b = storage.attach_reference_to_node(
                &bid,
                &snid,
                &resolved_doc_id,
                "source_node",
                req.anchor_quote.as_deref(),
                req.anchor_start,
                req.anchor_end,
            )?;
            let label = match b.get("anchor_quote").and_then(Value::as_str) {
                Some(aq) if !aq.is_empty() => {
                    format!("摘录：{}", aq.chars().take(22).collect::<String>())
                }
                _ => b["title"]
                    .as_str()
                    .unwrap_or("参考文献")
                    .chars()
                    .take(42)
                    .collect(),
            };
            let note_str: String = b["summary_text"]
                .as_str()
                .unwrap_or("")
                .chars()
                .take(220)
                .collect();
            let mut nop = json!({
                "op": "upsert_node",
                "id": snid,
                "kind": "source",
                "label": label,
                "parent_id": clean_parent,
                "origin": "reference",
                "stage": "committed",
                "ref_doc_ids": [resolved_doc_id],
                "note": note_str,
            });
            if let (Some(aq), Some(s), Some(e)) = (
                b.get("anchor_quote").and_then(Value::as_str),
                b.get("anchor_start").and_then(Value::as_i64),
                b.get("anchor_end").and_then(Value::as_i64),
            ) {
                if let Some(obj) = nop.as_object_mut() {
                    obj.insert(
                        "evidence".to_owned(),
                        json!({
                            "start": s,
                            "end": e,
                            "quote": aq,
                            "source_type": "inbox_doc",
                            "source_id": resolved_doc_id,
                        }),
                    );
                }
            }
            ops.push(nop);
            if let Some(ref pid) = clean_parent {
                ops.push(json!({
                    "op": "upsert_edge",
                    "id": format!("e_{pid}_{snid}"),
                    "from": pid,
                    "to": snid,
                    "relation": "参考文献",
                    "edge_kind": "tree",
                }));
            }
            working = apply_graph_ops_batch(&working, &ops);
            (snid, b)
        } else {
            let tgt = clean_node.or(clean_parent).unwrap_or_default();
            let b = storage.attach_reference_to_node(
                &bid,
                &tgt,
                &resolved_doc_id,
                "attached_ref",
                req.anchor_quote.as_deref(),
                req.anchor_start,
                req.anchor_end,
            )?;
            (tgt, b)
        };

        let ckpt = storage.create_checkpoint(&CreateCheckpointParams {
            diary_id: bid.clone(),
            parent_ckpt_id,
            diary_body_snapshot: board_body,
            graph: working.clone(),
            pinned_rag: None,
            branch_name: None,
            metrics: json!({ "source": "agent_attach_reference", "doc_id": resolved_doc_id }),
            profile_snapshot: None,
            trigger_kind: "ref_attach".to_owned(),
            focus_node_id: Some(source_node_id.clone()),
        })?;
        let refreshed_board = storage.get_board(&bid).unwrap_or(b_val);
        let detail = storage.get_reference_detail(&resolved_doc_id)?;
        let chunks_preview: Vec<Value> = detail
            .get("chunks")
            .and_then(Value::as_array)
            .map(|arr| {
                arr.iter()
                    .take(24)
                    .map(|c| {
                        let p: String = c["chunk_text"]
                            .as_str()
                            .unwrap_or("")
                            .chars()
                            .take(200)
                            .collect();
                        json!({
                            "chunk_id": c["chunk_id"],
                            "chunk_index": c["chunk_index"],
                            "heading": c["heading"],
                            "char_start": c["char_start"],
                            "char_end": c["char_end"],
                            "preview": p,
                        })
                    })
                    .collect()
            })
            .unwrap_or_default();

        Ok(json!({
            "ok": true,
            "mode": "desktop",
            "created_board": created_board,
            "board": refreshed_board,
            "checkpoint_id": ckpt["ckpt_id"],
            "doc_id": resolved_doc_id,
            "source_node_id": source_node_id,
            "graph": working,
            "ops": ops,
            "reference": bound,
            "chunks_preview": chunks_preview,
            "warnings": warnings,
        }))
    })
    .await
    .map_err(|_| ApiError::internal("Agent 挂载文献异常中断"))?
}

pub(crate) async fn post_agent_attach_reference(
    State(state): State<Arc<ServerState>>,
    headers: HeaderMap,
    AppJson(req): AppJson<AgentAttachReferenceBody>,
) -> Result<Json<Value>, ApiError> {
    let _tok = authenticate_agent_bearer(&state, &headers, &["write"]).await?;
    Ok(Json(agent_attach_reference_core(&state, req).await?))
}

pub(crate) fn ref_io_router() -> Router<Arc<ServerState>> {
    Router::new()
        .route(
            "/api/agent/v1/boards/{board_id}/export",
            get(get_agent_board_export),
        )
        .route(
            "/api/agent/v1/references/attach",
            post(post_agent_attach_reference).layer(DefaultBodyLimit::max(32 * 1024 * 1024)),
        )
}
