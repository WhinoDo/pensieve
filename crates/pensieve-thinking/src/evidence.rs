//! Multi-source Unicode code-point evidence validation (`validate_evidence`).

use std::collections::BTreeMap;

use pensieve_domain::{
    slice_by_codepoints, verify_evidence_quote, CodePointRange, TextCoordIndex, Utf8ByteRange,
};
use pensieve_io::MAX_EVIDENCE_ID_CHARS;
use serde_json::{json, Map, Value};

use crate::graph_state::VALID_EVIDENCE_SOURCE_TYPES;
use crate::sanitize::slice_chars;

fn strip_outer_quotes(s: &str) -> &str {
    let cur = s.trim();
    for (l, r) in [
        ("「", "」"),
        ("“", "”"),
        ("\"", "\""),
        ("《", "》"),
        ("'", "'"),
    ] {
        if cur.len() > l.len() + r.len() && cur.starts_with(l) && cur.ends_with(r) {
            return cur[l.len()..cur.len() - r.len()].trim();
        }
    }
    cur
}

fn locate_quote_in_text(raw_text: &str, quote: &str) -> Option<(usize, usize, String)> {
    let frag = quote.trim();
    if raw_text.is_empty() || frag.is_empty() {
        return None;
    }
    let index = TextCoordIndex::new(raw_text);
    for candidate in [frag, strip_outer_quotes(frag)] {
        if candidate.is_empty() {
            continue;
        }
        if let Some(byte_start) = raw_text.find(candidate) {
            let byte_end = byte_start + candidate.len();
            if let Ok(cp_range) = index.utf8_to_codepoints(Utf8ByteRange::new(byte_start, byte_end))
            {
                if verify_evidence_quote(raw_text, cp_range.start, cp_range.end, candidate) {
                    return Some((cp_range.start, cp_range.end, candidate.to_string()));
                }
            }
        }
    }

    let cand = strip_outer_quotes(frag)
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ");
    if cand.is_empty() {
        return None;
    }
    let mut raw_collapsed = String::with_capacity(raw_text.len());
    let mut byte_to_cp_map: Vec<usize> = Vec::with_capacity(raw_text.len());
    let mut in_ws = false;
    for (cp_idx, ch) in raw_text.chars().enumerate() {
        if ch.is_whitespace() {
            if !raw_collapsed.is_empty() && !in_ws {
                raw_collapsed.push(' ');
                byte_to_cp_map.push(cp_idx);
                in_ws = true;
            }
        } else {
            let start_len = raw_collapsed.len();
            raw_collapsed.push(ch);
            for _ in start_len..raw_collapsed.len() {
                byte_to_cp_map.push(cp_idx);
            }
            in_ws = false;
        }
    }
    let pos = raw_collapsed.find(&cand)?;
    let last_byte = pos + cand.len() - 1;
    let (&cp_start, &cp_last) = (byte_to_cp_map.get(pos)?, byte_to_cp_map.get(last_byte)?);
    let cp_end = cp_last + 1;
    let actual = slice_by_codepoints(raw_text, CodePointRange::new(cp_start, cp_end)).ok()?;
    let crosses_blank =
        actual.lines().skip(1).any(|l| l.trim().is_empty()) || actual.contains("\n\n");
    if !crosses_blank && verify_evidence_quote(raw_text, cp_start, cp_end, actual) {
        Some((cp_start, cp_end, actual.to_string()))
    } else {
        None
    }
}

fn build_evidence_obj(
    start: usize,
    end: usize,
    quote: &str,
    source_type: Option<&str>,
    source_id: Option<&str>,
    chunk_id: Option<&str>,
) -> Value {
    let mut m = Map::new();
    m.insert("start".to_string(), json!(start));
    m.insert("end".to_string(), json!(end));
    m.insert("quote".to_string(), Value::String(quote.to_string()));
    if let Some(st) = source_type {
        m.insert("source_type".to_string(), Value::String(st.to_string()));
    }
    if let Some(sid) = source_id {
        m.insert("source_id".to_string(), Value::String(sid.to_string()));
    }
    if let Some(cid) = chunk_id {
        m.insert("chunk_id".to_string(), Value::String(cid.to_string()));
    }
    Value::Object(m)
}

/// Validates multi-source evidence slices, strictly enforcing Unicode code-point half-open slice
/// equality (`pensieve_domain::verify_evidence_quote`) when `source_type == "diary_body"` (or default)
/// and `body` is provided.
#[must_use]
pub fn validate_evidence(
    body: Option<&str>,
    raw_evidence: &Value,
    reference_docs: Option<&BTreeMap<String, String>>,
) -> Option<Value> {
    if let Some(frag_str) = raw_evidence.as_str() {
        let frag = frag_str.trim();
        if frag.is_empty() {
            return None;
        }
        if let Some(b) = body {
            if let Some((s, e, q)) = locate_quote_in_text(b, frag) {
                return Some(json!({ "start": s, "end": e, "quote": q }));
            }
        }
        if let Some(docs) = reference_docs {
            for (doc_id, doc_text) in docs {
                if let Some((s, e, q)) = locate_quote_in_text(doc_text, frag) {
                    return Some(build_evidence_obj(
                        s,
                        e,
                        &q,
                        Some("inbox_doc"),
                        Some(&slice_chars(doc_id, MAX_EVIDENCE_ID_CHARS)),
                        None,
                    ));
                }
            }
        }
        return None;
    }

    let obj = raw_evidence.as_object()?;
    let quote = obj
        .get("quote")
        .and_then(Value::as_str)
        .filter(|s| !s.trim().is_empty())?;
    let start_opt = obj
        .get("start")
        .and_then(Value::as_u64)
        .and_then(|v| usize::try_from(v).ok());
    let end_opt = obj
        .get("end")
        .and_then(Value::as_u64)
        .and_then(|v| usize::try_from(v).ok());
    let source_type = obj
        .get("source_type")
        .and_then(Value::as_str)
        .filter(|s| VALID_EVIDENCE_SOURCE_TYPES.contains(s));
    let source_id = obj
        .get("source_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(|s| slice_chars(s, MAX_EVIDENCE_ID_CHARS));
    let chunk_id = obj
        .get("chunk_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(|s| slice_chars(s, MAX_EVIDENCE_ID_CHARS));

    if source_type == Some("inbox_doc") {
        if let Some(docs) = reference_docs {
            if let Some(ref sid) = source_id {
                if let Some(doc_text) = docs.get(sid) {
                    if let (Some(s), Some(e)) = (start_opt, end_opt) {
                        if verify_evidence_quote(doc_text, s, e, quote) {
                            return Some(build_evidence_obj(
                                s,
                                e,
                                quote,
                                Some("inbox_doc"),
                                Some(sid),
                                chunk_id.as_deref(),
                            ));
                        }
                    }
                    if let Some((s, e, q)) = locate_quote_in_text(doc_text, quote) {
                        return Some(build_evidence_obj(
                            s,
                            e,
                            &q,
                            Some("inbox_doc"),
                            Some(sid),
                            chunk_id.as_deref(),
                        ));
                    }
                }
            }
            for (doc_id, doc_text) in docs {
                if let Some((s, e, q)) = locate_quote_in_text(doc_text, quote) {
                    return Some(build_evidence_obj(
                        s,
                        e,
                        &q,
                        Some("inbox_doc"),
                        Some(&slice_chars(doc_id, MAX_EVIDENCE_ID_CHARS)),
                        chunk_id.as_deref(),
                    ));
                }
            }
            return None;
        }
        let (s, e) = (start_opt?, end_opt?);
        return (s < e).then(|| {
            build_evidence_obj(
                s,
                e,
                quote,
                Some("inbox_doc"),
                source_id.as_deref(),
                chunk_id.as_deref(),
            )
        });
    }
    if source_type == Some("node_note") {
        let (s, e) = (start_opt?, end_opt?);
        return (s < e).then(|| {
            build_evidence_obj(
                s,
                e,
                quote,
                Some("node_note"),
                source_id.as_deref(),
                chunk_id.as_deref(),
            )
        });
    }

    if let Some(b) = body {
        if let (Some(s), Some(e)) = (start_opt, end_opt) {
            if verify_evidence_quote(b, s, e, quote) {
                return Some(build_evidence_obj(
                    s,
                    e,
                    quote,
                    source_type,
                    source_id.as_deref(),
                    chunk_id.as_deref(),
                ));
            }
        }
        if let Some((s, e, q)) = locate_quote_in_text(b, quote) {
            debug_assert!(verify_evidence_quote(b, s, e, &q));
            return Some(build_evidence_obj(
                s,
                e,
                &q,
                source_type,
                source_id.as_deref(),
                chunk_id.as_deref(),
            ));
        }
        if source_type.is_none() {
            if let Some(docs) = reference_docs {
                for (doc_id, doc_text) in docs {
                    if let Some((s, e, q)) = locate_quote_in_text(doc_text, quote) {
                        return Some(build_evidence_obj(
                            s,
                            e,
                            &q,
                            Some("inbox_doc"),
                            Some(&slice_chars(doc_id, MAX_EVIDENCE_ID_CHARS)),
                            chunk_id.as_deref(),
                        ));
                    }
                }
            }
        }
        return None;
    }
    let (s, e) = (start_opt?, end_opt?);
    (s < e).then(|| {
        build_evidence_obj(
            s,
            e,
            quote,
            source_type,
            source_id.as_deref(),
            chunk_id.as_deref(),
        )
    })
}
