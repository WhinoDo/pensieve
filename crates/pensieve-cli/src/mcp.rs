use crate::dispatch::AppRuntime;
use serde_json::{json, Value};
use std::env;
use std::fs;
use std::io::{self, BufRead, Write};
use std::path::PathBuf;

pub const MCP_SUPPORTED_VERSIONS: &[&str] =
    &["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];

pub const APP_RESOURCE_URI: &str = "ui://pensieve/board.html";
pub const APP_RESOURCE_MIME: &str = "text/html;profile=mcp-app";
pub const MAX_RPC_LINE_BYTES: usize = 16 * 1024 * 1024;

pub fn default_mcp_resources() -> Vec<Value> {
    vec![json!({
        "uri": APP_RESOURCE_URI,
        "name": "Pensieve 思考画板",
        "description": "IBIS 实时思考图谱交互画布（支持导入导出与对话上下文联动）",
        "mimeType": APP_RESOURCE_MIME,
        "_meta": { "ui": { "prefersBorder": false } }
    })]
}

pub fn builtin_mcp_tools() -> Vec<Value> {
    let ro = json!({
        "readOnlyHint": true,
        "destructiveHint": false,
        "idempotentHint": true,
        "openWorldHint": false,
    });
    let safe_write = json!({
        "readOnlyHint": false,
        "destructiveHint": false,
        "idempotentHint": false,
        "openWorldHint": false,
    });
    let idem_write = json!({
        "readOnlyHint": false,
        "destructiveHint": false,
        "idempotentHint": true,
        "openWorldHint": false,
    });
    let ui_pane_meta = json!({
        "ui": { "resourceUri": APP_RESOURCE_URI },
        "com.google.antigravity/ui": {
            "entrypoints": [
                { "type": "aux_pane", "title": "Pensieve 思考画板", "hideFloatingComposer": true },
                { "type": "global", "title": "Pensieve" }
            ]
        }
    });
    let app_only_meta = json!({ "ui": { "visibility": ["app"] } });

    vec![
        json!({
            "name": "pensieve_open_board",
            "title": "Pensieve 思考画板",
            "description": "在右侧副栏打开或实时增量更新 Pensieve 思考画板。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "board_id": { "type": "string" },
                    "title": { "type": "string" },
                    "body": { "type": "string" },
                    "workspace_root": { "type": "string" },
                    "replace_graph": { "type": "boolean" },
                    "ops": { "type": "array", "items": { "type": "object" } }
                },
                "additionalProperties": false
            },
            "annotations": safe_write,
            "_meta": ui_pane_meta,
        }),
        json!({
            "name": "pensieve_push_cards",
            "title": "推送思考图谱卡片",
            "description": "提交结构化 IBIS 语义卡片 ops 新建或增量刷新思考画板。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "board_id": { "type": "string" },
                    "title": { "type": "string" },
                    "body": { "type": "string" },
                    "workspace_root": { "type": "string" },
                    "replace_graph": { "type": "boolean" },
                    "ops": { "type": "array", "items": { "type": "object" } }
                },
                "required": ["ops"],
                "additionalProperties": false
            },
            "annotations": safe_write,
        }),
        json!({
            "name": "pensieve_triage_diagnostic",
            "title": "零模型拆解报错堆栈与 Diff 因果树",
            "description": "零模型将报错堆栈、编译器输出或 git diff 拆解为排障卡片树。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "raw_text": { "type": "string" },
                    "board_id": { "type": "string" },
                    "title": { "type": "string" },
                    "parent_node_id": { "type": "string" },
                    "recall_pitfalls": { "type": "boolean" },
                    "persist": { "type": "boolean" },
                    "workspace_root": { "type": "string" }
                },
                "required": ["raw_text"],
                "additionalProperties": false
            },
            "annotations": safe_write,
        }),
        json!({
            "name": "pensieve_attach_reference",
            "title": "挂载论文或参考文献源节点",
            "description": "将本地文献或收件箱文档挂载到思考画板。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "board_id": { "type": "string" },
                    "board_title": { "type": "string" },
                    "file_path": { "type": "string" },
                    "doc_id": { "type": "string" },
                    "title": { "type": "string" },
                    "content": { "type": "string" },
                    "filename": { "type": "string" },
                    "content_base64": { "type": "string" },
                    "kb_mode": { "type": "string", "enum": ["sidecar", "context", "off"] },
                    "source_path": { "type": "string" },
                    "node_id": { "type": "string" },
                    "parent_node_id": { "type": "string" },
                    "create_source_node": { "type": "boolean" },
                    "anchor_quote": { "type": "string" },
                    "anchor_start": { "type": "integer", "minimum": 0 },
                    "anchor_end": { "type": "integer", "minimum": 1 }
                },
                "additionalProperties": false
            },
            "annotations": safe_write,
        }),
        json!({
            "name": "pensieve_get_context",
            "description": "获取 Pensieve 当前运行状态、近期思考画板列表与资料收件箱最近文档。",
            "inputSchema": { "type": "object", "properties": {}, "additionalProperties": false },
            "annotations": ro,
        }),
        json!({
            "name": "pensieve_read_board",
            "description": "读取指定思考画板的正文、思考图谱与挂载参考文献（支持 full/outline/open_blockers）。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "board_id": { "type": "string" },
                    "view": { "type": "string", "enum": ["full", "outline", "open_blockers"] }
                },
                "required": ["board_id"],
                "additionalProperties": false
            },
            "annotations": ro,
        }),
        json!({
            "name": "pensieve_search_knowledge",
            "description": "按关键词检索语义卡片、思考画板与资料收件箱。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": { "type": "string" },
                    "scope": { "type": "string", "enum": ["all", "cards", "boards", "diaries", "inbox", "items"] },
                    "limit": { "type": "integer", "minimum": 1, "maximum": 50 }
                },
                "required": ["query"],
                "additionalProperties": false
            },
            "annotations": ro,
        }),
        json!({
            "name": "pensieve_upsert_board",
            "description": "新建思考画板，或向已有思考画板追加/替换正文。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "board_id": { "type": "string" },
                    "title": { "type": "string" },
                    "body": { "type": "string" },
                    "mode": { "type": "string", "enum": ["append", "replace"] },
                    "mood": { "type": "string" },
                    "energy": { "type": "string" }
                },
                "additionalProperties": false
            },
            "annotations": safe_write,
        }),
        json!({
            "name": "pensieve_add_inbox",
            "description": "将外部资料去重入库到资料收件箱。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "title": { "type": "string" },
                    "content": { "type": "string" },
                    "kb_mode": { "type": "string", "enum": ["sidecar", "context", "off"] },
                    "source_path": { "type": "string" }
                },
                "required": ["title", "content"],
                "additionalProperties": false
            },
            "annotations": safe_write,
        }),
        json!({
            "name": "pensieve_append_diary",
            "description": "向今日或指定日期的日记草稿末尾追加内容。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "content": { "type": "string" },
                    "diary_date": { "type": "string" },
                    "trigger_capture": { "type": "boolean" },
                    "idempotency_key": { "type": "string" }
                },
                "required": ["content"],
                "additionalProperties": false
            },
            "annotations": safe_write,
        }),
        json!({
            "name": "pensieve_generate_cards",
            "description": "调用思考图谱管线将文本拆解为 IBIS 语义卡片。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "text": { "type": "string" },
                    "board_id": { "type": "string" },
                    "persist_board_id": { "type": "string" },
                    "topology_override": { "type": "string" },
                    "mood": { "type": "string" },
                    "energy": { "type": "string" }
                },
                "additionalProperties": false
            },
            "annotations": safe_write,
        }),
        json!({
            "name": "pensieve_diverge_card",
            "description": "围绕指定语义卡片进行定向发散推演。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "board_id": { "type": "string" },
                    "target_node_id": { "type": "string" },
                    "prompt": { "type": "string" },
                    "body": { "type": "string" },
                    "current_graph": { "type": "object" },
                    "mode": { "type": "string", "enum": ["free_prompt", "drill_down", "challenge", "actionize", "broad_explore"] },
                    "engine_tier": { "type": "string", "enum": ["local", "deep_api", "auto"] },
                    "persist": { "type": "boolean" },
                    "extra_doc_ids": { "type": "array", "items": { "type": "string" } }
                },
                "required": ["target_node_id"],
                "additionalProperties": false
            },
            "annotations": safe_write,
        }),
        json!({
            "name": "pensieve_summarize",
            "description": "对思考画板或自由文本执行结构化总结。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "text": { "type": "string" },
                    "board_id": { "type": "string" },
                    "style": { "type": "string", "enum": ["concise", "detailed", "action_oriented"] },
                    "include_reference_footnotes": { "type": "boolean" },
                    "save_to_board_title": { "type": "string" }
                },
                "additionalProperties": false
            },
            "annotations": safe_write,
        }),
        json!({
            "name": "pensieve_capture_screenshot",
            "title": "Pensieve 截图与画板矢量快照",
            "description": "获取桌面主窗口截图或将指定思考画板渲染为 SVG 矢量图。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "target": { "type": "string", "enum": ["window", "board"] },
                    "board_id": { "type": "string" },
                    "format": { "type": "string", "enum": ["png", "jpeg", "svg"] },
                    "quality": { "type": "integer", "minimum": 50, "maximum": 95 },
                    "max_width": { "type": "integer", "minimum": 400, "maximum": 2560 },
                    "scale": { "type": "integer", "minimum": 1, "maximum": 2 },
                    "theme": { "type": "string", "enum": ["light", "dark"] },
                    "layout_mode": { "type": "string", "enum": ["vertical", "horizontal"] },
                    "include_candidates": { "type": "boolean" }
                },
                "additionalProperties": false
            },
            "annotations": safe_write,
        }),
        json!({
            "name": "pensieve_app_list_boards",
            "description": "App-only: 列出当前思考画板与运行模式。",
            "inputSchema": { "type": "object", "properties": {}, "additionalProperties": false },
            "annotations": ro,
            "_meta": app_only_meta,
        }),
        json!({
            "name": "pensieve_app_read_board",
            "description": "App-only: 读取指定思考画板详情与图谱。",
            "inputSchema": {
                "type": "object",
                "properties": { "board_id": { "type": "string" } },
                "required": ["board_id"],
                "additionalProperties": false
            },
            "annotations": ro,
            "_meta": app_only_meta,
        }),
        json!({
            "name": "pensieve_app_save_graph",
            "description": "App-only: 即时保存画板图谱与坐标锁定。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "board_id": { "type": "string" },
                    "title": { "type": "string" },
                    "body": { "type": "string" },
                    "graph": { "type": "object" },
                    "layout_only": { "type": "boolean" },
                    "base_content_version": { "type": "integer" },
                    "removed_node_ids": { "type": "array", "items": { "type": "string" } },
                    "pin_patches": { "type": "object" }
                },
                "required": ["graph"],
                "additionalProperties": false
            },
            "annotations": idem_write,
            "_meta": app_only_meta,
        }),
        json!({
            "name": "pensieve_app_save_to_inbox",
            "description": "App-only: 沉淀文本至资料收件箱。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "title": { "type": "string" },
                    "content": { "type": "string" },
                    "kb_mode": { "type": "string", "enum": ["sidecar", "context", "off"] },
                    "source_path": { "type": "string" }
                },
                "required": ["title", "content"],
                "additionalProperties": false
            },
            "annotations": safe_write,
            "_meta": app_only_meta,
        }),
        json!({
            "name": "pensieve_app_triage_diagnostic",
            "description": "App-only: 零模型即时拆解报错堆栈或 git diff。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "raw_text": { "type": "string" },
                    "board_id": { "type": "string" },
                    "title": { "type": "string" },
                    "parent_node_id": { "type": "string" },
                    "recall_pitfalls": { "type": "boolean" }
                },
                "required": ["raw_text"],
                "additionalProperties": false
            },
            "annotations": safe_write,
            "_meta": app_only_meta,
        }),
        json!({
            "name": "pensieve_app_import_board",
            "description": "App-only: 导入外部文件生成思考画板。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "filename": { "type": "string" },
                    "format": { "type": "string" },
                    "content_text": { "type": "string" },
                    "content_base64": { "type": "string" }
                },
                "additionalProperties": false
            },
            "annotations": safe_write,
            "_meta": app_only_meta,
        }),
        json!({
            "name": "pensieve_app_export_board",
            "description": "App-only: 将思考画板导出为指定格式。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "board_id": { "type": "string" },
                    "format": { "type": "string" },
                    "include_candidates": { "type": "boolean" },
                    "direction": { "type": "string" },
                    "svg_theme": { "type": "string" }
                },
                "required": ["board_id", "format"],
                "additionalProperties": false
            },
            "annotations": ro,
            "_meta": app_only_meta,
        }),
        json!({
            "name": "pensieve_app_search_knowledge",
            "description": "App-only: 跨工作区检索卡片、画板与收件箱。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": { "type": "string" },
                    "scope": { "type": "string", "enum": ["all", "cards", "boards", "inbox"] },
                    "limit": { "type": "integer", "minimum": 1, "maximum": 50 }
                },
                "required": ["query"],
                "additionalProperties": false
            },
            "annotations": ro,
            "_meta": app_only_meta,
        }),
        json!({
            "name": "pensieve_app_read_reference",
            "description": "App-only: 读取已挂载参考文献分块。",
            "inputSchema": {
                "type": "object",
                "properties": { "doc_id": { "type": "string" } },
                "required": ["doc_id"],
                "additionalProperties": false
            },
            "annotations": ro,
            "_meta": app_only_meta,
        }),
        json!({
            "name": "pensieve_app_get_parallel_status",
            "description": "App-only: 读取伴随并行生长卡片模式。",
            "inputSchema": { "type": "object", "properties": {}, "additionalProperties": false },
            "annotations": ro,
            "_meta": app_only_meta,
        }),
        json!({
            "name": "pensieve_app_set_parallel_mode",
            "description": "App-only: 切换伴随并行生长卡片模式。",
            "inputSchema": {
                "type": "object",
                "properties": { "mode": { "type": "string", "enum": ["smart", "always", "off"] } },
                "required": ["mode"],
                "additionalProperties": false
            },
            "annotations": idem_write,
            "_meta": app_only_meta,
        }),
    ]
}

fn resolve_manifest(runtime: &AppRuntime) -> (Vec<Value>, Vec<Value>) {
    if runtime.live_backend_available().unwrap_or(false) {
        if let Ok(remote) = runtime.call_live("GET", "/api/agent/v1/mcp/manifest", None) {
            if let Some(tools) = remote.get("tools").and_then(Value::as_array) {
                let resources = remote
                    .get("resources")
                    .and_then(Value::as_array)
                    .cloned()
                    .unwrap_or_else(default_mcp_resources);
                return (tools.clone(), resources);
            }
        }
    }
    (builtin_mcp_tools(), default_mcp_resources())
}

fn read_board_html(runtime: &AppRuntime) -> String {
    if runtime.live_backend_available().unwrap_or(false) {
        if let Ok(remote) = runtime.call_live("GET", "/api/agent/v1/mcp/resources/board-html", None)
        {
            if let Some(html) = remote
                .get("html")
                .and_then(Value::as_str)
                .filter(|s| !s.trim().is_empty())
            {
                return html.to_string();
            }
        }
    }

    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Ok(override_path) = env::var("PENSIEVE_APP_HTML") {
        let trimmed = override_path.trim();
        if !trimmed.is_empty() {
            candidates.push(PathBuf::from(trimmed));
        }
    }
    if let Ok(exe) = env::current_exe() {
        if let Some(dir) = exe.parent() {
            candidates.push(dir.join("pensieve-app.html"));
            candidates.push(dir.join("mcp-app").join("pensieve-app.html"));
            for anc in dir.ancestors().skip(1).take(4) {
                candidates.push(anc.join("mcp-app").join("pensieve-app.html"));
                candidates.push(anc.join("tools").join("mcp-app").join("pensieve-app.html"));
            }
        }
    }
    if let Ok(cwd) = env::current_dir() {
        for anc in cwd.ancestors().take(4) {
            candidates.push(anc.join("tools").join("mcp-app").join("pensieve-app.html"));
        }
    }

    for path in candidates {
        if path.is_file() {
            if let Ok(html) = fs::read_to_string(&path) {
                if !html.trim().is_empty() {
                    return html;
                }
            }
        }
    }

    "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\"><title>Pensieve 思考画板</title></head><body><div id=\"app\">Pensieve 思考画板</div></body></html>".to_string()
}

fn write_rpc_line(out: &mut impl Write, message: &Value) -> io::Result<()> {
    let encoded = serde_json::to_string(message)
        .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
    writeln!(out, "{encoded}")?;
    out.flush()
}

fn rpc_error(id: Value, code: i64, message: impl Into<String>) -> Value {
    json!({
        "jsonrpc": "2.0",
        "id": id,
        "error": {
            "code": code,
            "message": message.into(),
        }
    })
}

pub fn negotiate_protocol_version(requested: Option<&str>) -> &'static str {
    if let Some(req) = requested {
        for &supported in MCP_SUPPORTED_VERSIONS {
            if supported == req {
                return supported;
            }
        }
    }
    "2025-03-26"
}

pub fn handle_mcp_line(runtime: &AppRuntime, line: &str) -> Option<Value> {
    let trimmed = line.trim();
    if trimmed.is_empty() {
        return None;
    }
    let msg: Value = match serde_json::from_str(trimmed) {
        Ok(v) => v,
        Err(e) => {
            return Some(rpc_error(
                Value::Null,
                -32700,
                format!("JSON 解析失败：{e}"),
            ));
        }
    };
    let Some(obj) = msg.as_object() else {
        return Some(rpc_error(Value::Null, -32600, "无效的 JSON-RPC 请求"));
    };

    let has_id = obj.contains_key("id");
    let msg_id = obj.get("id").cloned().unwrap_or(Value::Null);
    let method_opt = obj.get("method").and_then(Value::as_str);

    // Client response message (no method, has result or error)
    if method_opt.is_none() && has_id && (obj.contains_key("result") || obj.contains_key("error")) {
        return None;
    }

    // JSON-RPC 2.0 Notification (no "id" key): MUST NOT emit any response on stdout!
    if !has_id {
        return None;
    }

    let Some(method) = method_opt else {
        return Some(rpc_error(msg_id, -32600, "缺少 JSON-RPC method 字段"));
    };
    let params = obj.get("params").and_then(Value::as_object);

    match method {
        "initialize" => {
            let requested = params
                .and_then(|p| p.get("protocolVersion"))
                .and_then(Value::as_str);
            let version = negotiate_protocol_version(requested);
            Some(json!({
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": version,
                    "capabilities": {
                        "tools": { "listChanged": true },
                        "resources": { "listChanged": true }
                    },
                    "serverInfo": {
                        "name": "pensieve-cli",
                        "version": env!("CARGO_PKG_VERSION")
                    }
                }
            }))
        }
        "ping" => Some(json!({
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {}
        })),
        "tools/list" => {
            let (tools, _) = resolve_manifest(runtime);
            Some(json!({
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": { "tools": tools }
            }))
        }
        "resources/list" => {
            let (_, resources) = resolve_manifest(runtime);
            Some(json!({
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": { "resources": resources }
            }))
        }
        "resources/read" => {
            let uri = params
                .and_then(|p| p.get("uri"))
                .and_then(Value::as_str)
                .unwrap_or("");
            if uri != APP_RESOURCE_URI {
                return Some(rpc_error(msg_id, -32002, format!("未找到资源：{uri}")));
            }
            let html = read_board_html(runtime);
            Some(json!({
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "contents": [
                        {
                            "uri": APP_RESOURCE_URI,
                            "mimeType": APP_RESOURCE_MIME,
                            "text": html,
                            "_meta": { "ui": { "prefersBorder": false } }
                        }
                    ]
                }
            }))
        }
        "tools/call" => {
            let tool_name = params
                .and_then(|p| p.get("name"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let empty_obj = json!({});
            let arguments = params
                .and_then(|p| p.get("arguments"))
                .filter(|v| !v.is_null())
                .unwrap_or(&empty_obj);
            match runtime.mcp_call_tool(tool_name, arguments) {
                Ok(call_result) => Some(json!({
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": call_result
                })),
                Err(err_msg) => Some(json!({
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "content": [{ "type": "text", "text": err_msg }],
                        "isError": true
                    }
                })),
            }
        }
        other => Some(rpc_error(msg_id, -32601, format!("不支持的方法：{other}"))),
    }
}

#[derive(Debug, PartialEq, Eq)]
pub enum BoundedLineRead {
    Eof,
    Line(String),
    Oversized,
    InvalidUtf8,
}

pub fn read_bounded_rpc_line<R: BufRead>(
    reader: &mut R,
    max_bytes: usize,
) -> io::Result<BoundedLineRead> {
    let mut buf: Vec<u8> = Vec::new();
    loop {
        let chunk = reader.fill_buf()?;
        if chunk.is_empty() {
            if buf.is_empty() {
                return Ok(BoundedLineRead::Eof);
            }
            if buf.last() == Some(&b'\r') {
                buf.pop();
            }
            return match String::from_utf8(buf) {
                Ok(line) => Ok(BoundedLineRead::Line(line)),
                Err(_) => Ok(BoundedLineRead::InvalidUtf8),
            };
        }

        if let Some(nl_pos) = chunk.iter().position(|&b| b == b'\n') {
            let line_slice = if nl_pos > 0 && chunk[nl_pos - 1] == b'\r' {
                &chunk[..nl_pos - 1]
            } else {
                &chunk[..nl_pos]
            };
            let within_limit = if nl_pos == 0 && buf.last() == Some(&b'\r') {
                buf.pop();
                buf.len() <= max_bytes
            } else {
                buf.len().saturating_add(line_slice.len()) <= max_bytes
            };
            if !within_limit {
                reader.consume(nl_pos + 1);
                return Ok(BoundedLineRead::Oversized);
            }
            buf.extend_from_slice(line_slice);
            reader.consume(nl_pos + 1);
            return match String::from_utf8(buf) {
                Ok(line) => Ok(BoundedLineRead::Line(line)),
                Err(_) => Ok(BoundedLineRead::InvalidUtf8),
            };
        }

        if buf.len().saturating_add(chunk.len()) > max_bytes {
            buf.clear();
            buf.shrink_to_fit();
            let first_len = chunk.len();
            reader.consume(first_len);
            loop {
                let rem = reader.fill_buf()?;
                if rem.is_empty() {
                    return Ok(BoundedLineRead::Oversized);
                }
                if let Some(pos) = rem.iter().position(|&b| b == b'\n') {
                    reader.consume(pos + 1);
                    return Ok(BoundedLineRead::Oversized);
                }
                let rem_len = rem.len();
                reader.consume(rem_len);
            }
        }

        buf.extend_from_slice(chunk);
        let consumed = chunk.len();
        reader.consume(consumed);
    }
}

pub fn serve_mcp_stream<R: BufRead, W: Write>(
    runtime: &AppRuntime,
    reader: &mut R,
    out: &mut W,
    max_line_bytes: usize,
) -> io::Result<()> {
    loop {
        match read_bounded_rpc_line(reader, max_line_bytes)? {
            BoundedLineRead::Eof => return Ok(()),
            BoundedLineRead::Oversized => {
                let err_reply = rpc_error(
                    Value::Null,
                    -32600,
                    format!("JSON-RPC 单行请求超过 {max_line_bytes} 字节上限"),
                );
                write_rpc_line(out, &err_reply)?;
            }
            BoundedLineRead::InvalidUtf8 => {
                let err_reply = rpc_error(
                    Value::Null,
                    -32700,
                    "JSON 解析失败：请求包含非法 UTF-8 字节",
                );
                write_rpc_line(out, &err_reply)?;
            }
            BoundedLineRead::Line(line) => {
                if let Some(reply) = handle_mcp_line(runtime, &line) {
                    write_rpc_line(out, &reply)?;
                }
            }
        }
    }
}

pub fn run_mcp_stdio(runtime: &AppRuntime) -> i32 {
    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut reader = stdin.lock();
    let mut out = stdout.lock();

    match serve_mcp_stream(runtime, &mut reader, &mut out, MAX_RPC_LINE_BYTES) {
        Ok(()) => 0,
        Err(err) if err.kind() == io::ErrorKind::BrokenPipe => 0,
        Err(err) => {
            eprintln!("pensieve-cli mcp stdio error: {err}");
            1
        }
    }
}
