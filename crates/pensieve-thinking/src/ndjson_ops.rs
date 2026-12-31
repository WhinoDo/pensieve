//! Dual-mode streaming NDJSON / XGrammar `{"ops":[...]}` graph operation parser
//! and real-time [`ClauseContinuationCoalescer`].

use std::collections::{BTreeMap, HashSet};
use std::sync::OnceLock;

use pensieve_domain::{NodeOrigin, NodeStage};
use regex::Regex;
use serde_json::Value;

use crate::coalescer::repair_malformed_json_line;
pub use crate::coalescer::ClauseContinuationCoalescer;
pub use crate::op_validate::parse_and_validate_graph_op_value;
use crate::sanitize::slice_chars;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum StreamMode {
    Auto,
    OpsArray,
    Ndjson,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum OpsProbe {
    Found(usize),
    Ndjson,
    NeedMore,
}

fn find_top_level_ops_array_start(buf: &str) -> OpsProbe {
    let trimmed_start = buf.trim_start();
    if trimmed_start.is_empty() {
        return OpsProbe::NeedMore;
    }
    let mut i = buf.len() - trimmed_start.len();
    if buf[i..].starts_with('`') {
        let rem = &buf[i..];
        if rem.len() < 3 && "```".starts_with(rem) {
            return OpsProbe::NeedMore;
        }
        if rem.starts_with("```") {
            let Some(nl_rel) = rem.find('\n') else {
                return OpsProbe::NeedMore;
            };
            i += nl_rel + 1;
            let after_nl = buf[i..].trim_start();
            if after_nl.is_empty() {
                return OpsProbe::NeedMore;
            }
            i = buf.len() - after_nl.len();
        }
    }
    if !buf[i..].starts_with('{') {
        return OpsProbe::Ndjson;
    }

    let bytes = buf.as_bytes();
    let n = bytes.len();
    let mut depth = 0i32;
    let mut in_string = false;
    let mut escape = false;
    let mut str_start: Option<usize> = None;
    let mut pos = i;

    while pos < n {
        let b = bytes[pos];
        if in_string {
            if escape {
                escape = false;
            } else if b == b'\\' {
                escape = true;
            } else if b == b'"' {
                in_string = false;
                if depth == 1 {
                    if let Some(s_idx) = str_start {
                        let key_text = &buf[s_idx + 1..pos];
                        let mut j = pos + 1;
                        while j < n && bytes[j].is_ascii_whitespace() {
                            j += 1;
                        }
                        if j < n && bytes[j] == b':' {
                            if key_text == "op" {
                                return OpsProbe::Ndjson;
                            }
                            if key_text == "ops" {
                                let mut k = j + 1;
                                while k < n && bytes[k].is_ascii_whitespace() {
                                    k += 1;
                                }
                                if k < n && bytes[k] == b'[' {
                                    return OpsProbe::Found(k + 1);
                                }
                                if k >= n {
                                    return OpsProbe::NeedMore;
                                }
                            }
                        }
                    }
                }
                str_start = None;
            }
        } else if b == b'"' {
            in_string = true;
            str_start = Some(pos);
        } else if b == b'{' {
            depth += 1;
        } else if b == b'}' {
            depth -= 1;
            if depth == 0 {
                return OpsProbe::Ndjson;
            }
        }
        pos += 1;
    }
    OpsProbe::NeedMore
}

fn extract_header_active_topic(prefix_text: &str) -> Option<String> {
    static TOPIC_RE: OnceLock<Regex> = OnceLock::new();
    let re = TOPIC_RE.get_or_init(|| {
        Regex::new(r#""active_topic"\s*:\s*("(?:\\.|[^"\\])*")"#).expect("static regex")
    });
    let quoted = re.captures(prefix_text)?.get(1)?.as_str();
    let decoded: String = serde_json::from_str(quoted).ok()?;
    let trimmed = decoded.trim();
    (!trimmed.is_empty()).then(|| slice_chars(trimmed, 120))
}

/// Incremental streaming parser for NDJSON graph operations and XGrammar `{"ops":[...]}` payloads.
#[derive(Debug, Clone)]
pub struct NdjsonGraphOpParser {
    raw_text: String,
    reference_docs: Option<BTreeMap<String, String>>,
    default_origin: Option<NodeOrigin>,
    default_stage: Option<NodeStage>,
    buffer: String,
    in_think: bool,
    tag_carry: String,
    ghost_ids: HashSet<String>,
    mode: StreamMode,
    active_topic: Option<String>,
    array_done: bool,
    obj_depth: i32,
    in_string: bool,
    escape: bool,
    obj_buf: String,
}

impl Default for NdjsonGraphOpParser {
    fn default() -> Self {
        Self::new(String::new())
    }
}

impl NdjsonGraphOpParser {
    #[must_use]
    pub fn new(raw_text: impl Into<String>) -> Self {
        Self {
            raw_text: raw_text.into(),
            reference_docs: None,
            default_origin: None,
            default_stage: None,
            buffer: String::new(),
            in_think: false,
            tag_carry: String::new(),
            ghost_ids: HashSet::new(),
            mode: StreamMode::Auto,
            active_topic: None,
            array_done: false,
            obj_depth: 0,
            in_string: false,
            escape: false,
            obj_buf: String::new(),
        }
    }

    #[must_use]
    pub fn with_initial_ghost_ids(mut self, ids: impl IntoIterator<Item = String>) -> Self {
        self.ghost_ids = ids.into_iter().collect();
        self
    }

    #[must_use]
    pub fn with_reference_docs(mut self, docs: BTreeMap<String, String>) -> Self {
        self.reference_docs = Some(docs);
        self
    }

    #[must_use]
    pub const fn with_default_origin(mut self, origin: NodeOrigin) -> Self {
        self.default_origin = Some(origin);
        self
    }

    #[must_use]
    pub const fn with_default_stage(mut self, stage: NodeStage) -> Self {
        self.default_stage = Some(stage);
        self
    }

    #[must_use]
    pub fn active_topic(&self) -> Option<&str> {
        self.active_topic.as_deref()
    }

    fn trailing_tag_prefix_len(text: &str, tag: &str) -> usize {
        let max_k = text.len().min(tag.len().saturating_sub(1));
        (1..=max_k)
            .rev()
            .find(|&k| text.is_char_boundary(text.len() - k) && text.ends_with(&tag[..k]))
            .unwrap_or(0)
    }

    fn strip_think_segments(&mut self, chunk: &str) -> String {
        let mut out = String::new();
        let mut cursor = format!("{}{chunk}", self.tag_carry);
        self.tag_carry.clear();
        while !cursor.is_empty() {
            if self.in_think {
                if let Some(end_idx) = cursor.find("</think>") {
                    cursor = cursor[end_idx + "</think>".len()..].to_string();
                    self.in_think = false;
                } else {
                    let keep = Self::trailing_tag_prefix_len(&cursor, "</think>");
                    if keep > 0 {
                        self.tag_carry = cursor[cursor.len() - keep..].to_string();
                    }
                    return out;
                }
            } else if let Some(start_idx) = cursor.find("<think>") {
                out.push_str(&cursor[..start_idx]);
                cursor = cursor[start_idx + "<think>".len()..].to_string();
                self.in_think = true;
            } else {
                let keep = Self::trailing_tag_prefix_len(&cursor, "<think>");
                if keep > 0 {
                    out.push_str(&cursor[..cursor.len() - keep]);
                    self.tag_carry = cursor[cursor.len() - keep..].to_string();
                } else {
                    out.push_str(&cursor);
                }
                break;
            }
        }
        out
    }

    fn parse_line_into_ops(&mut self, raw_line: &str) -> Vec<Value> {
        let mut stripped = raw_line.trim();
        if stripped.is_empty() || stripped.starts_with("```") {
            return Vec::new();
        }
        if let Some(w) = stripped.strip_suffix("```") {
            stripped = w.trim();
        }
        if !(stripped.starts_with('{') && stripped.ends_with('}')) {
            return Vec::new();
        }
        let parsed: Value = match serde_json::from_str(stripped) {
            Ok(v) => v,
            Err(_) => {
                let Ok(v) = serde_json::from_str(&repair_malformed_json_line(stripped)) else {
                    return Vec::new();
                };
                v
            }
        };
        if let Some(ops_arr) = parsed.get("ops").and_then(Value::as_array) {
            if let Some(t) = parsed
                .get("active_topic")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
            {
                self.active_topic = Some(slice_chars(t, 120));
            }
            return ops_arr
                .iter()
                .filter_map(|item| {
                    parse_and_validate_graph_op_value(
                        item,
                        &self.raw_text,
                        &mut self.ghost_ids,
                        self.reference_docs.as_ref(),
                        self.default_origin,
                        self.default_stage,
                    )
                })
                .collect();
        }
        parse_and_validate_graph_op_value(
            &parsed,
            &self.raw_text,
            &mut self.ghost_ids,
            self.reference_docs.as_ref(),
            self.default_origin,
            self.default_stage,
        )
        .into_iter()
        .collect()
    }

    fn consume_ops_array_text(&mut self, text: &str) -> Vec<Value> {
        let mut ops = Vec::new();
        for ch in text.chars() {
            if self.array_done {
                break;
            }
            if self.obj_depth == 0 {
                if ch == '{' {
                    self.obj_depth = 1;
                    self.in_string = false;
                    self.escape = false;
                    self.obj_buf.clear();
                    self.obj_buf.push('{');
                } else if ch == ']' {
                    self.array_done = true;
                }
                continue;
            }
            self.obj_buf.push(ch);
            if self.in_string {
                if self.escape {
                    self.escape = false;
                } else if ch == '\\' {
                    self.escape = true;
                } else if ch == '"' {
                    self.in_string = false;
                }
            } else if ch == '"' {
                self.in_string = true;
            } else if ch == '{' {
                self.obj_depth += 1;
            } else if ch == '}' {
                self.obj_depth -= 1;
                if self.obj_depth == 0 {
                    let raw_obj = std::mem::take(&mut self.obj_buf);
                    ops.extend(self.parse_line_into_ops(&raw_obj));
                }
            }
        }
        ops
    }

    fn consume_ndjson_buffer(&mut self) -> Vec<Value> {
        let mut ops = Vec::new();
        while let Some(nl_idx) = self.buffer.find('\n') {
            let line = self.buffer[..nl_idx].to_string();
            self.buffer.drain(..=nl_idx);
            ops.extend(self.parse_line_into_ops(&line));
        }
        ops
    }

    fn detect_mode_from_buffer(&mut self) -> Vec<Value> {
        match find_top_level_ops_array_start(&self.buffer) {
            OpsProbe::Found(pos) => {
                if let Some(topic) = extract_header_active_topic(&self.buffer[..pos]) {
                    self.active_topic = Some(topic);
                }
                self.mode = StreamMode::OpsArray;
                let rest = self.buffer[pos..].to_string();
                self.buffer.clear();
                self.consume_ops_array_text(&rest)
            }
            OpsProbe::NeedMore if self.buffer.len() < 1600 => Vec::new(),
            OpsProbe::Ndjson | OpsProbe::NeedMore => {
                self.mode = StreamMode::Ndjson;
                self.consume_ndjson_buffer()
            }
        }
    }

    pub fn feed(&mut self, chunk: &str) -> Vec<Value> {
        if chunk.is_empty() {
            return Vec::new();
        }
        let cleaned = self.strip_think_segments(chunk);
        if cleaned.is_empty() {
            return Vec::new();
        }
        if self.mode == StreamMode::OpsArray {
            return self.consume_ops_array_text(&cleaned);
        }
        self.buffer.push_str(&cleaned);
        if self.mode == StreamMode::Auto {
            self.detect_mode_from_buffer()
        } else {
            self.consume_ndjson_buffer()
        }
    }

    pub fn finish(&mut self) -> Vec<Value> {
        if self.in_think {
            self.tag_carry.clear();
            self.buffer.clear();
            return Vec::new();
        }
        let mut ops = Vec::new();
        if !self.tag_carry.is_empty() {
            let carry = std::mem::take(&mut self.tag_carry);
            if self.mode == StreamMode::OpsArray {
                ops.extend(self.consume_ops_array_text(&carry));
            } else {
                self.buffer.push_str(&carry);
                ops.extend(if self.mode == StreamMode::Auto {
                    self.detect_mode_from_buffer()
                } else {
                    self.consume_ndjson_buffer()
                });
            }
        }
        if self.mode == StreamMode::OpsArray {
            self.obj_buf.clear();
            self.obj_depth = 0;
            return ops;
        }
        let tail = std::mem::take(&mut self.buffer);
        if tail.trim().is_empty() {
            return ops;
        }
        if self.mode == StreamMode::Auto {
            if let OpsProbe::Found(_) = find_top_level_ops_array_start(&tail) {
                self.buffer = tail;
                ops.extend(self.detect_mode_from_buffer());
                return ops;
            }
        }
        for line in tail.lines() {
            ops.extend(self.parse_line_into_ops(line));
        }
        ops
    }

    pub fn flush(&mut self) -> Vec<Value> {
        self.finish()
    }
}
