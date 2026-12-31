//! Authoritative MCP manifest builder, `pensieve-app.html` resource locator,
//! MCP call envelope formatter, and `pensieve_app_save_graph` persistence helper.

use std::env;
use std::fs;
use std::path::PathBuf;
use std::sync::Arc;

use pensieve_domain::{canonical_json, sha256_hex};
use pensieve_storage::{BoardUpdatePatch, CreateCheckpointParams};
use pensieve_thinking::{clean_latex_expression, normalize_graph_state};
use serde_json::{json, Value};

use crate::error::ApiError;
use crate::state::ServerState;

pub const MCP_SERVER_VERSION: &str = "0.3.0";
pub const APP_RESOURCE_URI: &str = "ui://pensieve/board.html";
pub const APP_RESOURCE_MIME: &str = "text/html;profile=mcp-app";

pub(crate) fn locate_mcp_app_html() -> Option<(String, String)> {
    let mut candidates = Vec::new();
    if let Ok(override_path) = env::var("PENSIEVE_APP_HTML") {
        let trimmed = override_path.trim();
        if !trimmed.is_empty() {
            candidates.push(PathBuf::from(trimmed));
        }
    }
    if let Ok(cwd) = env::current_dir() {
        for anc in cwd.ancestors().take(4) {
            candidates.push(anc.join("tools").join("mcp-app").join("pensieve-app.html"));
        }
    }
    if let Ok(exe) = env::current_exe() {
        for anc in exe.ancestors().skip(1).take(5) {
            candidates.push(anc.join("tools").join("mcp-app").join("pensieve-app.html"));
            candidates.push(anc.join("mcp-app").join("pensieve-app.html"));
            candidates.push(anc.join("Resources").join("mcp-app").join("pensieve-app.html"));
            candidates.push(anc.join("resources").join("mcp-app").join("pensieve-app.html"));
        }
    }
    for path in candidates {
        if path.is_file() {
            if let Ok(raw) = fs::read(&path) {
                if let Ok(html) = String::from_utf8(raw.clone()) {
                    if !html.trim().is_empty() {
                        return Some((html, sha256_hex(&raw)));
                    }
                }
            }
        }
    }
    None
}

pub(crate) fn build_manifest_payload() -> Value {
    let tools = crate::mcp_tools::manifest_mcp_tools();
    let resources = vec![json!({
        "uri": APP_RESOURCE_URI,
        "name": "Pensieve 思考画板",
        "description": "IBIS 实时思考图谱交互画布（支持导入导出与对话上下文联动）",
        "mimeType": APP_RESOURCE_MIME,
        "_meta": { "ui": { "prefersBorder": false } },
    })];
    let loaded_html = locate_mcp_app_html();
    let app_sha = loaded_html
        .as_ref()
        .map(|(_, sha)| sha.as_str())
        .unwrap_or("");
    let canon = canonical_json(&json!({
        "server_version": MCP_SERVER_VERSION,
        "tools": tools,
        "resources": resources,
        "app_html_sha256": app_sha,
    }))
    .unwrap_or_default();
    let manifest_version = sha256_hex(canon.as_bytes())[..16].to_owned();
    json!({
        "ok": true,
        "manifest_version": manifest_version,
        "server_version": MCP_SERVER_VERSION,
        "tools": tools,
        "resources": resources,
        "app_html_available": loaded_html.is_some(),
    })
}

pub(crate) fn format_mcp_envelope(tool_name: &str, result: Value) -> Value {
    let is_error = match result.get("completion_reason").and_then(Value::as_str) {
        Some("failed" | "cancelled") => true,
        Some("completed" | "skipped") => result.get("ok").and_then(Value::as_bool) == Some(false),
        Some(other) if !other.is_empty() => true,
        _ => result.get("ok").and_then(Value::as_bool) == Some(false),
    };
    let ok = !is_error;
    if tool_name == "pensieve_capture_screenshot" {
        if let Some(img_b64) = result
            .get("image_base64")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
        {
            let mime = result
                .get("mime_type")
                .and_then(Value::as_str)
                .unwrap_or("image/png")
                .to_owned();
            let img_owned = img_b64.to_owned();
            let mut meta = result.as_object().cloned().unwrap_or_default();
            meta.remove("image_base64");
            let meta_val = Value::Object(meta);
            let txt = serde_json::to_string_pretty(&meta_val).unwrap_or_default();
            return json!({
                "ok": ok,
                "content": [
                    { "type": "image", "data": img_owned, "mimeType": mime },
                    { "type": "text", "text": txt }
                ],
                "structured_content": meta_val,
                "is_error": is_error,
            });
        }
    }
    let txt = serde_json::to_string_pretty(&result).unwrap_or_default();
    json!({
        "ok": ok,
        "content": [{ "type": "text", "text": txt }],
        "structured_content": result,
        "is_error": is_error,
    })
}

pub(crate) async fn save_app_full_graph(
    state: &ServerState,
    args: &Value,
) -> Result<Value, ApiError> {
    let raw_graph = args
        .get("graph")
        .filter(|v| v.is_object())
        .cloned()
        .unwrap_or_else(|| json!({ "nodes": [], "edges": [] }));
    let raw_nodes = raw_graph
        .get("nodes")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let raw_edges = raw_graph
        .get("edges")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    if raw_nodes.len() > 2000 || raw_edges.len() > 4000 {
        return Err(ApiError::unprocessable("画板节点或连线数量超过上限"));
    }
    let bid_opt = args
        .get("board_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned);
    let title_opt = args
        .get("title")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned);
    let body_opt = args.get("body").and_then(Value::as_str).map(str::to_owned);
    let layout_only = args
        .get("layout_only")
        .and_then(Value::as_bool)
        .unwrap_or(false);

    let mut prepared_nodes = Vec::with_capacity(raw_nodes.len());
    for mut nd in raw_nodes {
        let Some(obj) = nd.as_object_mut() else {
            continue;
        };
        if !obj.contains_key("origin") {
            let def_o = if obj.get("kind").and_then(Value::as_str) == Some("source") {
                "reference"
            } else {
                "node_input"
            };
            obj.insert("origin".to_owned(), Value::String(def_o.to_owned()));
        }
        obj.entry("stage".to_owned())
            .or_insert_with(|| Value::String("committed".to_owned()));
        if let Some(ltx) = obj.get("latex").and_then(Value::as_str) {
            let cl = clean_latex_expression(ltx);
            if cl.is_empty() {
                obj.remove("latex");
            } else {
                obj.insert("latex".to_owned(), Value::String(cl));
            }
        }
        prepared_nodes.push(nd);
    }
    let normalized = normalize_graph_state(&json!({
        "nodes": prepared_nodes,
        "edges": raw_edges,
    }));

    let storage = Arc::clone(&state.storage);
    tokio::task::spawn_blocking(move || -> Result<Value, ApiError> {
        let (mut board, created, parent_ckpt_id, next_body) = if let Some(ref bid) = bid_opt {
            let mut b = storage.get_board(bid)?;
            let (tip_opt, _) = storage.get_latest_active_checkpoint(bid)?;
            let pid = tip_opt
                .as_ref()
                .and_then(|t| t.get("ckpt_id").and_then(Value::as_str))
                .map(str::to_owned);
            let nb = body_opt
                .clone()
                .unwrap_or_else(|| b["body"].as_str().unwrap_or("").to_owned());
            if title_opt.is_some() || body_opt.is_some() {
                b = storage.update_board(
                    bid,
                    &BoardUpdatePatch {
                        title: title_opt,
                        body: body_opt,
                        ..BoardUpdatePatch::default()
                    },
                )?;
            }
            (b, false, pid, nb)
        } else {
            let b = storage.create_board(
                Some(title_opt.as_deref().unwrap_or("Agent 思考画板")),
                Some(body_opt.as_deref().unwrap_or("")),
            )?;
            (b, true, None, body_opt.unwrap_or_default())
        };
        let bid = board["board_id"].as_str().unwrap_or("").to_owned();
        let applied_cnt = normalized["nodes"].as_array().map_or(0, Vec::len)
            + normalized["edges"].as_array().map_or(0, Vec::len);

        let ckpt_id = match parent_ckpt_id {
            Some(ref pid) if layout_only && !created => {
                storage.update_checkpoint_graph_in_place(pid, &normalized)?;
                pid.clone()
            }
            other_pid => {
                let ckpt = storage.create_checkpoint(&CreateCheckpointParams {
                    diary_id: bid.clone(),
                    parent_ckpt_id: other_pid,
                    diary_body_snapshot: next_body,
                    graph: normalized.clone(),
                    pinned_rag: None,
                    branch_name: None,
                    metrics: json!({ "source": "pensieve_app_save_graph", "applied_ops": applied_cnt }),
                    profile_snapshot: None,
                    trigger_kind: "manual".to_owned(),
                    focus_node_id: None,
                })?;
                ckpt["ckpt_id"].as_str().unwrap_or("").to_owned()
            }
        };
        board = storage.get_board(&bid).unwrap_or(board);
        Ok(json!({
            "ok": true,
            "created": created,
            "mode": "desktop",
            "board": board,
            "checkpoint_id": ckpt_id,
            "graph": normalized,
            "applied_ops": applied_cnt,
        }))
    })
    .await
    .map_err(|_| ApiError::internal("保存完整图谱异常中断"))?
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn manifest_payload_populates_full_json_schemas_and_strict_additional_properties() {
        let manifest = build_manifest_payload();
        assert_eq!(manifest["ok"], true);
        let tools = manifest["tools"].as_array().expect("tools array");
        assert_eq!(tools.len(), 25);

        let zero_arg_tools = [
            "pensieve_get_context",
            "pensieve_app_list_boards",
            "pensieve_app_get_parallel_status",
        ];

        for tool in tools {
            let name = tool["name"].as_str().expect("tool name");
            let schema = tool["inputSchema"].as_object().expect("inputSchema object");
            assert_eq!(schema.get("type").and_then(Value::as_str), Some("object"));
            assert_eq!(
                schema.get("additionalProperties").and_then(Value::as_bool),
                Some(false),
                "tool {name} must set additionalProperties: false"
            );
            let props = schema
                .get("properties")
                .and_then(Value::as_object)
                .expect("properties object");
            if zero_arg_tools.contains(&name) {
                assert!(props.is_empty(), "{name} should have empty properties");
            } else {
                assert!(
                    !props.is_empty(),
                    "{name} must populate non-empty inputSchema.properties"
                );
            }
            if let Some(req_arr) = schema.get("required").and_then(Value::as_array) {
                assert!(
                    !req_arr.is_empty(),
                    "{name} should omit empty required array to match builtin_mcp_tools"
                );
                for req_field in req_arr {
                    let field = req_field.as_str().expect("required field str");
                    assert!(
                        props.contains_key(field),
                        "tool {name} required field '{field}' missing from properties"
                    );
                }
            }
        }
    }
}
