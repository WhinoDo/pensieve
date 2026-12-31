//! Streaming `ClauseContinuationCoalescer` and non-XGrammar JSON escape repair helper.

use std::collections::{HashMap, HashSet};
use std::sync::OnceLock;

use pensieve_domain::{slice_by_codepoints, CodePointRange};
use pensieve_io::MAX_EDGE_ID_CHARS;
use regex::Regex;
use serde_json::{json, Value};

use crate::profile::{is_incomplete_clause_text, is_incomplete_trailing_clause};
use crate::sanitize::slice_chars;

pub(crate) fn repair_malformed_json_line(raw: &str) -> String {
    static OFFSET_KEY_RE: OnceLock<Regex> = OnceLock::new();
    let re =
        OFFSET_KEY_RE.get_or_init(|| Regex::new(r#""(start|end):(\d+)""#).expect("static regex"));
    let step1 = re.replace_all(raw, r#""$1":$2"#);

    let mut out = String::with_capacity(step1.len() + 8);
    let chars: Vec<char> = step1.chars().collect();
    let mut in_str = false;
    let mut i = 0usize;
    while i < chars.len() {
        let c = chars[i];
        if !in_str {
            if c == '"' {
                in_str = true;
            }
            out.push(c);
            i += 1;
            continue;
        }
        if c == '"' {
            in_str = false;
            out.push(c);
            i += 1;
            continue;
        }
        if c == '\\' {
            if let Some(&next) = chars.get(i + 1) {
                let valid_json_esc =
                    matches!(next, '"' | '\\' | '/' | 'b' | 'f' | 'n' | 'r' | 't' | 'u');
                let looks_like_latex_macro = matches!(next, 'b' | 'f' | 'n' | 'r' | 't')
                    && chars.get(i + 2).is_some_and(char::is_ascii_alphabetic);
                if !valid_json_esc || looks_like_latex_macro {
                    out.push_str("\\\\");
                    i += 1;
                    continue;
                }
                out.push('\\');
                out.push(next);
                i += 2;
                continue;
            }
            out.push_str("\\\\");
            i += 1;
            continue;
        }
        out.push(c);
        i += 1;
    }
    out
}

/// Coalesces streaming clause continuations so a half-written clause and its completion merge
/// into a single in-place `upsert_node` rather than splitting into sibling fragment cards.
#[derive(Debug, Clone)]
pub struct ClauseContinuationCoalescer {
    raw_text: String,
    id_remap: HashMap<String, String>,
    protected_ids: HashSet<String>,
}

impl ClauseContinuationCoalescer {
    #[must_use]
    pub fn new(raw_text: impl Into<String>) -> Self {
        Self {
            raw_text: raw_text.into(),
            id_remap: HashMap::new(),
            protected_ids: HashSet::new(),
        }
    }

    #[must_use]
    pub fn with_protected_ids(mut self, ids: impl IntoIterator<Item = String>) -> Self {
        self.protected_ids = ids.into_iter().collect();
        self
    }

    /// Smooth clause pause check: returns `true` when `current_text` ends on an unclosed half-clause.
    #[must_use]
    pub fn should_defer_pause(&self, current_text: &str) -> bool {
        is_incomplete_trailing_clause(current_text)
    }

    fn remap(&self, id: &str) -> String {
        let mut cur = id.to_string();
        let mut seen = HashSet::new();
        while let Some(next) = self.id_remap.get(&cur) {
            if !seen.insert(cur.clone()) {
                break;
            }
            cur = next.clone();
        }
        cur
    }

    /// Processes a streaming op against `working_graph`, merging unpunctuated clause extensions
    /// and remapping downstream parent/edge references.
    pub fn process(&mut self, op: &Value, working_graph: &Value) -> Option<Value> {
        let obj = op.as_object()?;
        let op_kind = obj.get("op").and_then(Value::as_str)?;
        if op_kind == "upsert_edge" {
            let src = self.remap(obj.get("from").and_then(Value::as_str).unwrap_or(""));
            let dst = self.remap(obj.get("to").and_then(Value::as_str).unwrap_or(""));
            if src.is_empty() || dst.is_empty() || src == dst {
                return None;
            }
            let mut next = obj.clone();
            next.insert(
                "id".to_string(),
                Value::String(slice_chars(&format!("e_{src}_{dst}"), MAX_EDGE_ID_CHARS)),
            );
            next.insert("from".to_string(), Value::String(src));
            next.insert("to".to_string(), Value::String(dst));
            return Some(Value::Object(next));
        }
        if op_kind == "remove_node" {
            let target = self.remap(obj.get("id").and_then(Value::as_str).unwrap_or(""));
            return (!target.is_empty()).then(|| json!({ "op": "remove_node", "id": target }));
        }
        if op_kind != "upsert_node" {
            return Some(op.clone());
        }

        let mut out = obj.clone();
        if let Some(pid) = out
            .get("parent_id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
        {
            out.insert("parent_id".to_string(), Value::String(self.remap(pid)));
        }
        let kind = out.get("kind").and_then(Value::as_str).unwrap_or("fact");
        if kind == "ghost_question" {
            return Some(Value::Object(out));
        }

        let nid = out
            .get("id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let nodes = working_graph
            .get("nodes")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        if nodes
            .iter()
            .any(|n| n.get("id").and_then(Value::as_str) == Some(nid.as_str()))
        {
            return Some(Value::Object(out));
        }

        if out
            .get("origin")
            .and_then(Value::as_str)
            .is_some_and(|o| o != "body")
        {
            return Some(Value::Object(out));
        }

        let Some(ev_obj) = out.get("evidence") else {
            return Some(Value::Object(out));
        };
        if ev_obj
            .get("source_type")
            .and_then(Value::as_str)
            .is_some_and(|st| st != "diary_body")
        {
            return Some(Value::Object(out));
        }
        let (Some(start), Some(end)) = (
            ev_obj
                .get("start")
                .and_then(Value::as_u64)
                .and_then(|v| usize::try_from(v).ok()),
            ev_obj
                .get("end")
                .and_then(Value::as_u64)
                .and_then(|v| usize::try_from(v).ok()),
        ) else {
            return Some(Value::Object(out));
        };

        let out_parent = out.get("parent_id").and_then(Value::as_str);
        for prev in nodes.iter().rev() {
            let prev_id = prev.get("id").and_then(Value::as_str).unwrap_or("");
            let prev_kind = prev.get("kind").and_then(Value::as_str).unwrap_or("fact");
            let prev_origin = prev.get("origin").and_then(Value::as_str).unwrap_or("body");
            if prev_id.is_empty()
                || self.protected_ids.contains(prev_id)
                || prev_kind == "ghost_question"
                || prev_origin != "body"
                || (prev_kind == "pro" && kind == "con")
                || (prev_kind == "con" && kind == "pro")
                || ((prev_kind == "formula") != (kind == "formula"))
                || prev.get("parent_id").and_then(Value::as_str) != out_parent
            {
                continue;
            }
            let Some(pev) = prev.get("evidence") else {
                continue;
            };
            let (Some(p_start), Some(p_end), Some(p_quote)) = (
                pev.get("start")
                    .and_then(Value::as_u64)
                    .and_then(|v| usize::try_from(v).ok()),
                pev.get("end")
                    .and_then(Value::as_u64)
                    .and_then(|v| usize::try_from(v).ok()),
                pev.get("quote").and_then(Value::as_str),
            ) else {
                continue;
            };
            let adjacent = p_end <= start && start <= p_end + 2;
            let overlaps = p_start.max(start) < p_end.min(end);
            if !(adjacent || overlaps) {
                continue;
            }
            let (merged_start, merged_end) = (p_start.min(start), p_end.max(end));
            let Ok(merged_slice) = slice_by_codepoints(
                &self.raw_text,
                CodePointRange::new(merged_start, merged_end),
            ) else {
                continue;
            };
            if merged_slice.contains([',', '，', '、', '。', '！', '？', '!', '?', '；', ';', '\n'])
                || ["但是", "然而", "不过", "却"]
                    .iter()
                    .any(|c| merged_slice.contains(c))
            {
                continue;
            }
            let prev_short = p_quote.chars().filter(|c| !c.is_whitespace()).count() < 10
                || is_incomplete_clause_text(p_quote);
            if prev_short || overlaps {
                self.id_remap.insert(nid, prev_id.to_string());
                out.insert("id".to_string(), Value::String(prev_id.to_string()));
                out.insert(
                    "evidence".to_string(),
                    json!({
                        "start": merged_start,
                        "end": merged_end,
                        "quote": merged_slice,
                        "source_type": "diary_body",
                    }),
                );
                return Some(Value::Object(out));
            }
        }
        Some(Value::Object(out))
    }
}
