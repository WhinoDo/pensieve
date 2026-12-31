use crate::client::{
    call_live_api, discover_configured_base_url, percent_encode_segment, read_agent_token,
    ClientError,
};
use crate::lite_store::LiteStore;
use pensieve_io::MermaidDirection;
use serde_json::{json, Map, Value};
use std::path::{Path, PathBuf};
use std::str::FromStr;

#[derive(Debug, Clone, Default)]
pub struct AppRuntime {
    pub data_dir: Option<PathBuf>,
    pub force_offline: bool,
}

impl AppRuntime {
    pub fn new(data_dir: Option<PathBuf>) -> Self {
        Self {
            data_dir,
            force_offline: false,
        }
    }

    #[cfg(test)]
    pub fn new_offline(data_dir: Option<PathBuf>) -> Self {
        Self {
            data_dir,
            force_offline: true,
        }
    }

    pub fn data_dir_path(&self) -> Option<&Path> {
        self.data_dir.as_deref()
    }

    pub fn open_lite_store(&self) -> Result<LiteStore, String> {
        LiteStore::open(self.data_dir_path())
    }

    /// Checks whether a live desktop/web backend is configured (token + endpoint/URL).
    /// Immediately surfaces `NonLoopbackBlocked` if `PENSIEVE_API_URL` violates SSRF loopback rules!
    pub fn live_backend_available(&self) -> Result<bool, ClientError> {
        if self.force_offline {
            return Ok(false);
        }
        if read_agent_token().is_none() {
            return Ok(false);
        }
        let discovered = discover_configured_base_url(self.data_dir_path())?;
        Ok(discovered.is_some())
    }

    pub fn call_live(
        &self,
        method: &str,
        path: &str,
        payload: Option<&Value>,
    ) -> Result<Value, ClientError> {
        call_live_api(method, path, payload, self.data_dir_path())
    }

    fn should_fallback_to_lite(&self, err: &ClientError) -> bool {
        match err {
            ClientError::NonLoopbackBlocked(_) | ClientError::TlsUnsupportedForLoopback(_) => false,
            ClientError::MissingToken
            | ClientError::NotConfigured
            | ClientError::Transport { .. } => true,
            ClientError::HttpStatus { status: 401, .. } if self.data_dir.is_some() => true,
            _ => false,
        }
    }

    pub fn is_tool_result_error(result: &Value) -> bool {
        let Some(obj) = result.as_object() else {
            return false;
        };
        if let Some(reason) = obj.get("completion_reason").and_then(Value::as_str) {
            if !reason.is_empty() {
                return match reason {
                    "failed" | "cancelled" => true,
                    "completed" | "skipped" => {
                        obj.get("ok").and_then(Value::as_bool) == Some(false)
                    }
                    _ => true,
                };
            }
        }
        obj.get("ok").and_then(Value::as_bool) == Some(false)
    }

    pub fn build_mcp_tool_result(tool_name: &str, result: Value) -> Value {
        let is_error = Self::is_tool_result_error(&result);
        if tool_name == "pensieve_capture_screenshot" {
            if let Some(img_b64) = result
                .get("image_base64")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
            {
                let mime_type = result
                    .get("mime_type")
                    .and_then(Value::as_str)
                    .unwrap_or("image/png")
                    .to_string();
                let img_owned = img_b64.to_string();
                let mut meta = result.as_object().cloned().unwrap_or_default();
                meta.remove("image_base64");
                let meta_val = Value::Object(meta);
                let text = serde_json::to_string_pretty(&meta_val).unwrap_or_default();
                return json!({
                    "content": [
                        { "type": "image", "data": img_owned, "mimeType": mime_type },
                        { "type": "text", "text": text }
                    ],
                    "structuredContent": meta_val,
                    "isError": is_error,
                });
            }
        }
        let text = serde_json::to_string_pretty(&result).unwrap_or_default();
        json!({
            "content": [{ "type": "text", "text": text }],
            "structuredContent": result,
            "isError": is_error,
        })
    }

    pub fn mcp_call_tool(&self, name: &str, arguments: &Value) -> Result<Value, String> {
        if !arguments.is_object() {
            return Err("工具参数必须是 JSON 对象".to_string());
        }
        if self.live_backend_available().map_err(|e| e.to_string())? {
            let mut forwarded = arguments.as_object().cloned().unwrap_or_default();
            forwarded.remove("workspace_root");
            let effective_args = if name == "pensieve_attach_reference" {
                crate::lite_store::hydrate_attach_reference_for_live(&forwarded)?
            } else {
                Value::Object(forwarded)
            };
            let req_body = json!({
                "name": name,
                "arguments": effective_args,
            });
            match self.call_live("POST", "/api/agent/v1/mcp/call", Some(&req_body)) {
                Ok(remote) => {
                    if let Some(content) = remote.get("content").and_then(Value::as_array) {
                        let structured = remote
                            .get("structured_content")
                            .or_else(|| remote.get("structuredContent"))
                            .cloned();
                        let is_error = remote
                            .get("is_error")
                            .or_else(|| remote.get("isError"))
                            .and_then(Value::as_bool)
                            .unwrap_or(false)
                            || remote.get("ok").and_then(Value::as_bool) == Some(false)
                            || structured.as_ref().is_some_and(Self::is_tool_result_error);
                        let mut out = Map::new();
                        out.insert("content".to_string(), Value::Array(content.clone()));
                        out.insert("isError".to_string(), Value::Bool(is_error));
                        if let Some(st) = structured {
                            out.insert("structuredContent".to_string(), st);
                        }
                        return Ok(Value::Object(out));
                    }
                    return Ok(Self::build_mcp_tool_result(name, remote));
                }
                Err(err) => {
                    let is_missing_unified_endpoint = matches!(
                        &err,
                        ClientError::HttpStatus { status: 404, code, .. }
                            if code.as_deref() != Some("unknown_mcp_tool")
                    );
                    if !is_missing_unified_endpoint && !self.should_fallback_to_lite(&err) {
                        return Err(err.to_string());
                    }
                }
            }
        }
        let result = self.dispatch_tool(name, arguments)?;
        Ok(Self::build_mcp_tool_result(name, result))
    }

    pub fn dispatch_tool(&self, name: &str, arguments: &Value) -> Result<Value, String> {
        let Some(args) = arguments.as_object() else {
            return Err("工具参数必须是 JSON 对象".to_string());
        };
        let use_live = self.live_backend_available().map_err(|e| e.to_string())?;

        match name {
            "pensieve_get_context" => {
                if use_live {
                    match self.call_live("GET", "/api/agent/v1/context", None) {
                        Ok(res) => return Ok(res),
                        Err(err) if self.should_fallback_to_lite(&err) => {}
                        Err(err) => return Err(err.to_string()),
                    }
                }
                self.open_lite_store()?.get_context()
            }
            "pensieve_read_board" | "pensieve_app_read_board" => {
                let board_id = args
                    .get("board_id")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                if board_id.is_empty() {
                    return Err("缺少必填参数 board_id".to_string());
                }
                let view = args
                    .get("view")
                    .and_then(Value::as_str)
                    .unwrap_or("full")
                    .trim();
                if use_live {
                    let path = format!(
                        "/api/agent/v1/boards/{}?view={}",
                        percent_encode_segment(board_id),
                        percent_encode_segment(view)
                    );
                    match self.call_live("GET", &path, None) {
                        Ok(res) => return Ok(res),
                        Err(err) if self.should_fallback_to_lite(&err) => {}
                        Err(err) => return Err(err.to_string()),
                    }
                }
                self.open_lite_store()?.read_board(board_id, view)
            }
            "pensieve_app_list_boards" => {
                if use_live {
                    match self.call_live("GET", "/api/agent/v1/context", None) {
                        Ok(ctx) => {
                            let boards = ctx
                                .get("recent_boards")
                                .or_else(|| ctx.get("boards"))
                                .cloned()
                                .unwrap_or_else(|| json!([]));
                            return Ok(json!({ "mode": "desktop", "boards": boards }));
                        }
                        Err(err) if self.should_fallback_to_lite(&err) => {}
                        Err(err) => return Err(err.to_string()),
                    }
                }
                let boards = self.open_lite_store()?.list_boards()?;
                Ok(json!({ "mode": "lite", "boards": boards }))
            }
            "pensieve_upsert_board" => {
                if use_live {
                    match self.call_live("POST", "/api/agent/v1/boards/upsert", Some(arguments)) {
                        Ok(mut res) => {
                            if let Some(obj) = res.as_object_mut() {
                                if !obj.contains_key("graph") {
                                    obj.insert(
                                        "graph".to_string(),
                                        json!({ "nodes": [], "edges": [] }),
                                    );
                                }
                            }
                            return Ok(res);
                        }
                        Err(err) if self.should_fallback_to_lite(&err) => {}
                        Err(err) => return Err(err.to_string()),
                    }
                }
                let bid = args
                    .get("board_id")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty());
                let title = args
                    .get("title")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty());
                let body = args.get("body").and_then(Value::as_str);
                let mode = args
                    .get("mode")
                    .and_then(Value::as_str)
                    .unwrap_or("append")
                    .trim();
                let mood = args.get("mood").and_then(Value::as_str);
                let energy = args.get("energy").and_then(Value::as_str);
                self.open_lite_store()?
                    .upsert_board(bid, title, body, mode, mood, energy)
            }
            "pensieve_open_board" => {
                let bid = args
                    .get("board_id")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty());
                let title = args
                    .get("title")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty());
                let body = args.get("body").and_then(Value::as_str);
                let ws = args
                    .get("workspace_root")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty());
                let replace_graph = args
                    .get("replace_graph")
                    .and_then(Value::as_bool)
                    .unwrap_or(false);
                let ops_opt = match args.get("ops") {
                    None | Some(Value::Null) => None,
                    Some(Value::Array(arr)) => Some(arr.as_slice()),
                    Some(_) => return Err("ops 必须是数组".to_string()),
                };
                let has_mutation = ops_opt.is_some_and(|o| !o.is_empty())
                    || replace_graph
                    || title.is_some()
                    || body.is_some();

                if use_live {
                    if has_mutation {
                        let mut push_args = Map::new();
                        push_args.insert(
                            "ops".to_string(),
                            Value::Array(ops_opt.unwrap_or(&[]).to_vec()),
                        );
                        if let Some(b) = bid {
                            push_args.insert("board_id".to_string(), Value::String(b.to_string()));
                        }
                        if let Some(t) = title {
                            push_args.insert("title".to_string(), Value::String(t.to_string()));
                        }
                        if let Some(btxt) = body {
                            push_args.insert("body".to_string(), Value::String(btxt.to_string()));
                        }
                        if replace_graph {
                            push_args.insert("replace_graph".to_string(), Value::Bool(true));
                        }
                        let payload = Value::Object(push_args);
                        match self.call_live(
                            "POST",
                            "/api/agent/v1/boards/push-cards",
                            Some(&payload),
                        ) {
                            Ok(mut res) => {
                                if let Some(obj) = res.as_object_mut() {
                                    obj.insert(
                                        "mode".to_string(),
                                        Value::String("desktop".to_string()),
                                    );
                                }
                                return Ok(res);
                            }
                            Err(err) if self.should_fallback_to_lite(&err) => {}
                            Err(err) => return Err(err.to_string()),
                        }
                    } else if let Some(b) = bid {
                        let path = format!("/api/agent/v1/boards/{}", percent_encode_segment(b));
                        match self.call_live("GET", &path, None) {
                            Ok(mut res) => {
                                if let Some(obj) = res.as_object_mut() {
                                    obj.insert(
                                        "mode".to_string(),
                                        Value::String("desktop".to_string()),
                                    );
                                }
                                return Ok(res);
                            }
                            Err(err) if self.should_fallback_to_lite(&err) => {}
                            Err(err) => return Err(err.to_string()),
                        }
                    } else {
                        match self.call_live("GET", "/api/agent/v1/context", None) {
                            Ok(ctx) => {
                                let first_bid = ctx
                                    .get("recent_boards")
                                    .or_else(|| ctx.get("boards"))
                                    .and_then(Value::as_array)
                                    .and_then(|arr| arr.first())
                                    .and_then(|b| b.get("board_id"))
                                    .and_then(Value::as_str);
                                if let Some(fbid) = first_bid {
                                    let path = format!(
                                        "/api/agent/v1/boards/{}",
                                        percent_encode_segment(fbid)
                                    );
                                    if let Ok(mut detail) = self.call_live("GET", &path, None) {
                                        if let Some(obj) = detail.as_object_mut() {
                                            obj.insert(
                                                "mode".to_string(),
                                                Value::String("desktop".to_string()),
                                            );
                                        }
                                        return Ok(detail);
                                    }
                                }
                                let create_req = json!({ "title": "思考画板", "body": "" });
                                let mut created = self
                                    .call_live(
                                        "POST",
                                        "/api/agent/v1/boards/upsert",
                                        Some(&create_req),
                                    )
                                    .map_err(|e| e.to_string())?;
                                if let Some(obj) = created.as_object_mut() {
                                    obj.insert(
                                        "mode".to_string(),
                                        Value::String("desktop".to_string()),
                                    );
                                    obj.entry("graph".to_string())
                                        .or_insert_with(|| json!({ "nodes": [], "edges": [] }));
                                }
                                return Ok(created);
                            }
                            Err(err) if self.should_fallback_to_lite(&err) => {}
                            Err(err) => return Err(err.to_string()),
                        }
                    }
                }

                let mut store = self.open_lite_store()?;
                if has_mutation {
                    return store.push_cards(
                        bid,
                        title,
                        body,
                        ws,
                        ops_opt.unwrap_or(&[]),
                        replace_graph,
                    );
                }
                if let Some(b) = bid {
                    if let Some(found) = store.get_board(b)? {
                        return Ok(json!({
                            "ok": true,
                            "mode": "lite",
                            "board": found["board"],
                            "graph": found["graph"],
                            "references": found["references"],
                            "boards": store.list_boards()?,
                        }));
                    }
                    return Err(format!("思考画板不存在：{b}"));
                }
                let boards = store.list_boards()?;
                if let Some(first_id) = boards
                    .first()
                    .and_then(|b| b.get("board_id"))
                    .and_then(Value::as_str)
                {
                    if let Some(found) = store.get_board(first_id)? {
                        return Ok(json!({
                            "ok": true,
                            "mode": "lite",
                            "board": found["board"],
                            "graph": found["graph"],
                            "references": found["references"],
                            "boards": boards,
                        }));
                    }
                }
                let saved = store.save_board(
                    None,
                    Some("思考画板"),
                    Some(""),
                    None,
                    None,
                    ws,
                    None,
                    None,
                )?;
                Ok(json!({
                    "ok": true,
                    "mode": "lite",
                    "board": saved["board"],
                    "graph": saved["graph"],
                    "checkpoint_id": saved["checkpoint_id"],
                    "boards": store.list_boards()?,
                }))
            }
            "pensieve_push_cards" => {
                let Some(ops) = args.get("ops").and_then(Value::as_array) else {
                    return Err("ops 必须是数组".to_string());
                };
                if use_live {
                    let mut forwarded = args.clone();
                    forwarded.remove("workspace_root");
                    let payload = Value::Object(forwarded);
                    match self.call_live("POST", "/api/agent/v1/boards/push-cards", Some(&payload))
                    {
                        Ok(mut res) => {
                            if let Some(obj) = res.as_object_mut() {
                                obj.insert(
                                    "mode".to_string(),
                                    Value::String("desktop".to_string()),
                                );
                            }
                            return Ok(res);
                        }
                        Err(err) if self.should_fallback_to_lite(&err) => {}
                        Err(err) => return Err(err.to_string()),
                    }
                }
                let bid = args
                    .get("board_id")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty());
                let title = args
                    .get("title")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty());
                let body = args.get("body").and_then(Value::as_str);
                let ws = args
                    .get("workspace_root")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty());
                let replace_graph = args
                    .get("replace_graph")
                    .and_then(Value::as_bool)
                    .unwrap_or(false);
                self.open_lite_store()?
                    .push_cards(bid, title, body, ws, ops, replace_graph)
            }
            "pensieve_add_inbox" | "pensieve_app_save_to_inbox" => {
                if use_live {
                    match self.call_live("POST", "/api/agent/v1/inbox/add", Some(arguments)) {
                        Ok(res) => return Ok(res),
                        Err(err) if self.should_fallback_to_lite(&err) => {}
                        Err(err) => return Err(err.to_string()),
                    }
                }
                let title = args.get("title").and_then(Value::as_str).unwrap_or("");
                let content = args.get("content").and_then(Value::as_str).unwrap_or("");
                let kb_mode = args
                    .get("kb_mode")
                    .and_then(Value::as_str)
                    .unwrap_or("sidecar");
                let source_path = args.get("source_path").and_then(Value::as_str);
                self.open_lite_store()?
                    .add_inbox(title, content, kb_mode, source_path)
            }
            "pensieve_search_knowledge" | "pensieve_app_search_knowledge" => {
                let q = args
                    .get("query")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                if q.is_empty() {
                    return Err("缺少必填参数 query".to_string());
                }
                let scope = args
                    .get("scope")
                    .and_then(Value::as_str)
                    .unwrap_or("all")
                    .trim();
                let limit = args
                    .get("limit")
                    .and_then(Value::as_u64)
                    .map_or(20usize, |n| (n as usize).clamp(1, 50));
                if use_live {
                    let path = format!(
                        "/api/agent/v1/search?q={}&scope={}&limit={limit}",
                        percent_encode_segment(q),
                        percent_encode_segment(scope)
                    );
                    match self.call_live("GET", &path, None) {
                        Ok(mut res) => {
                            if let Some(obj) = res.as_object_mut() {
                                obj.insert("ok".to_string(), Value::Bool(true));
                                obj.insert(
                                    "mode".to_string(),
                                    Value::String("desktop".to_string()),
                                );
                            }
                            return Ok(res);
                        }
                        Err(err) if self.should_fallback_to_lite(&err) => {}
                        Err(err) => return Err(err.to_string()),
                    }
                }
                self.open_lite_store()?.search_knowledge(q, scope, limit)
            }
            "pensieve_app_import_board" => {
                if use_live {
                    match self.call_live("POST", "/api/agent/v1/boards/import", Some(arguments)) {
                        Ok(mut res) => {
                            if let Some(obj) = res.as_object_mut() {
                                obj.insert(
                                    "mode".to_string(),
                                    Value::String("desktop".to_string()),
                                );
                            }
                            return Ok(res);
                        }
                        Err(err) if self.should_fallback_to_lite(&err) => {}
                        Err(err) => return Err(err.to_string()),
                    }
                }
                self.open_lite_store()?.import_board(
                    args.get("filename").and_then(Value::as_str),
                    args.get("format").and_then(Value::as_str),
                    args.get("content_text").and_then(Value::as_str),
                    args.get("content_base64").and_then(Value::as_str),
                    true,
                )
            }
            "pensieve_app_export_board" => {
                let bid = args
                    .get("board_id")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                if bid.is_empty() {
                    return Err("缺少必填参数 board_id".to_string());
                }
                let fmt = args
                    .get("format")
                    .and_then(Value::as_str)
                    .unwrap_or("md")
                    .trim();
                let include_candidates = args
                    .get("include_candidates")
                    .and_then(Value::as_bool)
                    .unwrap_or(false);
                let raw_direction = args
                    .get("direction")
                    .and_then(Value::as_str)
                    .unwrap_or("TD")
                    .trim();
                let direction = MermaidDirection::from_str(raw_direction)
                    .map_err(|e| e.to_string())?
                    .as_str();
                let svg_theme = args
                    .get("svg_theme")
                    .and_then(Value::as_str)
                    .unwrap_or("adaptive")
                    .trim();
                if use_live {
                    let path = format!(
                        "/api/agent/v1/boards/{}/export?format={}&include_candidates={}&direction={}&svg_theme={}",
                        percent_encode_segment(bid),
                        percent_encode_segment(fmt),
                        if include_candidates { "true" } else { "false" },
                        percent_encode_segment(direction),
                        percent_encode_segment(svg_theme)
                    );
                    match self.call_live("GET", &path, None) {
                        Ok(res) => return Ok(res),
                        Err(err) if self.should_fallback_to_lite(&err) => {}
                        Err(err) => return Err(err.to_string()),
                    }
                }
                self.open_lite_store()?.export_board_envelope(
                    bid,
                    fmt,
                    include_candidates,
                    direction,
                    svg_theme,
                )
            }
            "pensieve_capture_screenshot" => {
                let target = args
                    .get("target")
                    .and_then(Value::as_str)
                    .unwrap_or("window")
                    .trim();
                let fmt = args
                    .get("format")
                    .and_then(Value::as_str)
                    .unwrap_or("png")
                    .trim();
                if use_live {
                    match self.call_live("POST", "/api/agent/v1/screenshot", Some(arguments)) {
                        Ok(res) => return Ok(res),
                        Err(err)
                            if target.eq_ignore_ascii_case("board")
                                && fmt.eq_ignore_ascii_case("svg")
                                && self.should_fallback_to_lite(&err) => {}
                        Err(err) => return Err(err.to_string()),
                    }
                }
                if target.eq_ignore_ascii_case("board") && fmt.eq_ignore_ascii_case("svg") {
                    let bid = args
                        .get("board_id")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .trim();
                    if bid.is_empty() {
                        return Err("target='board' 时必须提供 board_id".to_string());
                    }
                    let include_candidates = args
                        .get("include_candidates")
                        .and_then(Value::as_bool)
                        .unwrap_or(false);
                    let layout_mode = args
                        .get("layout_mode")
                        .and_then(Value::as_str)
                        .unwrap_or("vertical");
                    let theme = args.get("theme").and_then(Value::as_str).unwrap_or("light");
                    return self.open_lite_store()?.capture_board_svg(
                        bid,
                        include_candidates,
                        layout_mode,
                        theme,
                    );
                }
                Err("当前离线模式下仅支持 target='board' + format='svg' 矢量快照".to_string())
            }
            "pensieve_triage_diagnostic" | "pensieve_app_triage_diagnostic" => {
                let raw_text = args
                    .get("raw_text")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                if raw_text.is_empty() {
                    return Err("缺少必填参数 raw_text".to_string());
                }
                if use_live {
                    match self.call_live(
                        "POST",
                        "/api/agent/v1/thinking/triage-diagnostic",
                        Some(arguments),
                    ) {
                        Ok(res) => return Ok(res),
                        Err(err) if self.should_fallback_to_lite(&err) => {}
                        Err(err) => return Err(err.to_string()),
                    }
                }
                let persist = if name == "pensieve_app_triage_diagnostic" {
                    true
                } else {
                    args.get("persist").and_then(Value::as_bool).unwrap_or(true)
                };
                self.open_lite_store()?.triage_diagnostic(
                    raw_text,
                    args.get("board_id").and_then(Value::as_str),
                    args.get("title").and_then(Value::as_str),
                    args.get("parent_node_id").and_then(Value::as_str),
                    persist,
                    args.get("workspace_root").and_then(Value::as_str),
                )
            }
            "pensieve_app_save_graph" => {
                let graph = args
                    .get("graph")
                    .filter(|g| g.is_object())
                    .cloned()
                    .unwrap_or_else(|| json!({ "nodes": [], "edges": [] }));
                let bid = args
                    .get("board_id")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty());
                let title = args
                    .get("title")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty());
                let body = args.get("body").and_then(Value::as_str);
                let mut store = self.open_lite_store()?;
                let saved =
                    store.save_board(bid, title, body, None, None, None, Some(&graph), None)?;
                Ok(json!({
                    "ok": true,
                    "mode": "lite",
                    "board": saved["board"],
                    "graph": saved["graph"],
                    "checkpoint_id": saved["checkpoint_id"],
                    "boards": store.list_boards()?,
                }))
            }
            "pensieve_append_diary" => self
                .call_live("POST", "/api/agent/v1/diaries/append", Some(arguments))
                .map_err(|e| e.to_string()),
            "pensieve_generate_cards" => self
                .call_live(
                    "POST",
                    "/api/agent/v1/thinking/generate-cards",
                    Some(arguments),
                )
                .map_err(|e| e.to_string()),
            "pensieve_diverge_card" => self
                .call_live(
                    "POST",
                    "/api/agent/v1/thinking/diverge-card",
                    Some(arguments),
                )
                .map_err(|e| e.to_string()),
            "pensieve_summarize" => self
                .call_live("POST", "/api/agent/v1/thinking/summarize", Some(arguments))
                .map_err(|e| e.to_string()),
            "pensieve_attach_reference" => {
                if use_live {
                    let hydrated = crate::lite_store::hydrate_attach_reference_for_live(args)?;
                    match self.call_live("POST", "/api/agent/v1/references/attach", Some(&hydrated))
                    {
                        Ok(mut res) => {
                            if let Some(obj) = res.as_object_mut() {
                                obj.insert(
                                    "mode".to_string(),
                                    Value::String("desktop".to_string()),
                                );
                            }
                            return Ok(res);
                        }
                        Err(err) if self.should_fallback_to_lite(&err) => {}
                        Err(err) => return Err(err.to_string()),
                    }
                }
                self.open_lite_store()?.attach_reference_args(args)
            }
            "pensieve_app_read_reference" => {
                let doc_id = args
                    .get("doc_id")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                if doc_id.is_empty() {
                    return Err("缺少必填参数 doc_id".to_string());
                }
                if use_live {
                    let path = format!(
                        "/api/agent/v1/references/{}",
                        percent_encode_segment(doc_id)
                    );
                    return self
                        .call_live("GET", &path, None)
                        .map_err(|e| e.to_string());
                }
                Err("离线模式暂不支持读取外部文献详情".to_string())
            }
            "pensieve_app_get_parallel_status" => {
                let hydrated = crate::hook::hydrate_plugin_mcp_env(None);
                let data_dir =
                    crate::hook::resolve_plugin_data_dir(self.data_dir_path(), &hydrated);
                let mode = crate::hook::resolve_parallel_mode(&data_dir, &hydrated);
                let env_override = std::env::var("PENSIEVE_PARALLEL_MODE")
                    .ok()
                    .is_some_and(|v| {
                        matches!(
                            v.trim().to_ascii_lowercase().as_str(),
                            "smart" | "always" | "off"
                        )
                    });
                Ok(json!({
                    "ok": true,
                    "parallel_mode": mode,
                    "env_override": env_override,
                }))
            }
            "pensieve_app_set_parallel_mode" => {
                let raw_mode = args
                    .get("mode")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_ascii_lowercase();
                if !matches!(raw_mode.as_str(), "smart" | "always" | "off") {
                    return Err(format!("非法并行模式：{raw_mode}"));
                }
                let hydrated = crate::hook::hydrate_plugin_mcp_env(None);
                let data_dir =
                    crate::hook::resolve_plugin_data_dir(self.data_dir_path(), &hydrated);
                std::fs::create_dir_all(&data_dir)
                    .map_err(|e| format!("创建插件配置目录失败：{e}"))?;
                let payload = serde_json::to_vec_pretty(&json!({
                    "mode": raw_mode,
                    "updated_at": crate::lite_store::now_iso(),
                }))
                .map_err(|e| e.to_string())?;
                std::fs::write(data_dir.join("parallel_config.json"), payload)
                    .map_err(|e| format!("保存并行配置失败：{e}"))?;
                let env_override = std::env::var("PENSIEVE_PARALLEL_MODE")
                    .ok()
                    .is_some_and(|v| {
                        matches!(
                            v.trim().to_ascii_lowercase().as_str(),
                            "smart" | "always" | "off"
                        )
                    });
                Ok(json!({
                    "ok": true,
                    "parallel_mode": raw_mode,
                    "env_override": env_override,
                }))
            }
            other => Err(format!("未知工具：{other}")),
        }
    }
}
