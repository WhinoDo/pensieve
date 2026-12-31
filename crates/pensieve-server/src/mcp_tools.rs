//! Full JSON Schema tool catalog for `/api/agent/v1/mcp/manifest`, matching
//! `crates/pensieve-cli/src/mcp.rs::builtin_mcp_tools()` byte-for-byte.

use serde_json::{json, Value};

use crate::mcp_manifest::APP_RESOURCE_URI;

pub(crate) fn manifest_mcp_tools() -> Vec<Value> {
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
