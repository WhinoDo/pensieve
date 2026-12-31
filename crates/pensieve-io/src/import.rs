use crate::common::{
    apply_explicit_kind, clamp_coord, clean_ai_review_text, clean_io_icon, clean_io_tag,
    clean_latex, dedupe_node_id, detect_import_format, enforce_single_tree_parent,
    extract_note_latex_and_ai_review, has_pensieve_card_prefix, is_non_tree_report, kind_emoji,
    kind_tag, make_edge, make_node, md_ai_review_line_marker_re, md_ai_review_quote_re,
    md_note_line_marker_re, md_ref_edge_line_re, parse_card_prefix_from_text, slice_chars,
    strip_ext, strip_markdown_meta_comment, tag_to_kind, truncate_with_ellipsis,
};
use crate::types::{
    ImportFormat, ImportedBoard, ThinkingIoError, MAX_AI_REVIEW_CHARS, MAX_ARCHIVE_BYTES,
    MAX_ARCHIVE_ENTRIES, MAX_ARCHIVE_UNCOMPRESSED_BYTES, MAX_BODY_CHARS, MAX_EVIDENCE_ID_CHARS,
    MAX_IMPORT_NODES, MAX_NOTE_CHARS, MAX_TREE_WALK_DEPTH, VALID_CARD_KINDS, VALID_DEV_STATUSES,
};
use base64::engine::general_purpose::STANDARD as BASE64_STD;
use base64::Engine;
use quick_xml::events::{BytesStart, Event};
use quick_xml::Reader;
use regex::Regex;
use serde_json::{Map, Value};
use std::collections::{HashMap, HashSet};
use std::io::{Cursor, Read};
use std::str::FromStr;
use std::sync::OnceLock;
use zip::ZipArchive;

const MAX_OPML_ATTRS_PER_TAG: usize = 32;
const MAX_OPML_ATTR_KEY_BYTES: usize = 128;
const MAX_OPML_ATTR_VALUE_BYTES: usize = 128 * 1024;
const MAX_OPML_TAG_ATTR_TOTAL_BYTES: usize = 256 * 1024;
const MAX_OPML_HEAD_TITLE_BYTES: usize = 2048;

fn finite_f64(val: Option<&Value>) -> Option<f64> {
    val.and_then(Value::as_f64)
        .filter(|n| n.is_finite())
        .map(clamp_coord)
}

pub fn import_native_json(
    raw_text: &str,
    fallback_title: &str,
) -> Result<ImportedBoard, ThinkingIoError> {
    let payload: Value = serde_json::from_str(raw_text)
        .map_err(|e| ThinkingIoError::InvalidPayload(format!("JSON 解析失败：{e}")))?;
    let Some(root_obj) = payload.as_object() else {
        return Err(ThinkingIoError::InvalidPayload(
            "原生画板 JSON 顶层必须是对象".to_string(),
        ));
    };

    let graph_raw = root_obj
        .get("graph")
        .and_then(Value::as_object)
        .unwrap_or(root_obj);
    let Some(raw_nodes) = graph_raw.get("nodes").and_then(Value::as_array) else {
        return Err(ThinkingIoError::InvalidPayload(
            "JSON 缺少 nodes 数组".to_string(),
        ));
    };
    let empty_edges = Vec::new();
    let raw_edges = graph_raw
        .get("edges")
        .and_then(Value::as_array)
        .unwrap_or(&empty_edges);

    let raw_title = root_obj
        .get("title")
        .and_then(Value::as_str)
        .filter(|s| !s.trim().is_empty())
        .unwrap_or(fallback_title);
    let title = {
        let t = truncate_with_ellipsis(raw_title, 120);
        if t.is_empty() {
            fallback_title.to_string()
        } else {
            t
        }
    };
    let body = slice_chars(
        root_obj.get("body").and_then(Value::as_str).unwrap_or(""),
        MAX_BODY_CHARS,
    );
    let mood = root_obj
        .get("mood")
        .and_then(Value::as_str)
        .map(|s| slice_chars(s.trim(), 40))
        .filter(|s| !s.is_empty());
    let energy = root_obj
        .get("energy")
        .and_then(Value::as_str)
        .map(|s| slice_chars(s.trim(), 40))
        .filter(|s| !s.is_empty());

    let mut warnings = Vec::new();
    if raw_nodes.len() > MAX_IMPORT_NODES {
        warnings.push(format!("导入节点数超过 {MAX_IMPORT_NODES} 上限，已截断"));
    }

    let mut seen = HashSet::new();
    let mut id_map: HashMap<String, String> = HashMap::new();
    let mut staged: Vec<(Map<String, Value>, Option<String>)> = Vec::new();

    for item in raw_nodes.iter().take(MAX_IMPORT_NODES) {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let orig_id = obj.get("id").and_then(Value::as_str).unwrap_or("");
        let new_id = dedupe_node_id(Some(orig_id), &mut seen, "n");
        if !orig_id.is_empty() {
            id_map.insert(orig_id.to_string(), new_id.clone());
        }
        let kind_raw = obj.get("kind").and_then(Value::as_str).unwrap_or("fact");
        let kind = if VALID_CARD_KINDS.contains(&kind_raw) {
            kind_raw
        } else {
            "fact"
        };
        let label = obj.get("label").and_then(Value::as_str).unwrap_or("");
        let mut raw_origin = obj
            .get("origin")
            .and_then(Value::as_str)
            .unwrap_or("node_input");
        if raw_origin == "body" && body.trim().is_empty() {
            raw_origin = "node_input";
        }
        let raw_stage = obj
            .get("stage")
            .and_then(Value::as_str)
            .unwrap_or("committed");

        let mut node = make_node(
            &new_id,
            kind,
            label,
            None,
            obj.get("tag").and_then(Value::as_str),
            obj.get("icon").and_then(Value::as_str),
            obj.get("note").and_then(Value::as_str),
            obj.get("ai_review").and_then(Value::as_str),
            obj.get("latex").and_then(Value::as_str),
            obj.get("pinned").and_then(Value::as_bool).unwrap_or(false),
            finite_f64(obj.get("x")),
            finite_f64(obj.get("y")),
            raw_origin,
            raw_stage,
            obj.get("dev_status").and_then(Value::as_str),
        );

        if let Some(ev) = obj.get("evidence").and_then(Value::as_object) {
            let start_opt = ev.get("start").and_then(Value::as_i64);
            let end_opt = ev.get("end").and_then(Value::as_i64);
            let quote_opt = ev.get("quote").and_then(Value::as_str);
            if let (Some(start), Some(end), Some(quote)) = (start_opt, end_opt, quote_opt) {
                if start >= 0 && end > start && !quote.is_empty() {
                    let source_type = ev.get("source_type").and_then(Value::as_str);
                    let quote_valid = if source_type == Some("diary_body") && !body.is_empty() {
                        match (usize::try_from(start), usize::try_from(end)) {
                            (Ok(s), Ok(e)) => {
                                pensieve_domain::verify_evidence_quote(&body, s, e, quote)
                            }
                            _ => false,
                        }
                    } else {
                        true
                    };
                    if quote_valid {
                        let mut clean_ev = Map::new();
                        clean_ev.insert("start".to_string(), Value::from(start));
                        clean_ev.insert("end".to_string(), Value::from(end));
                        clean_ev.insert("quote".to_string(), Value::String(quote.to_string()));
                        if let Some(st) = source_type {
                            if matches!(st, "diary_body" | "node_note" | "inbox_doc") {
                                clean_ev.insert(
                                    "source_type".to_string(),
                                    Value::String(st.to_string()),
                                );
                            }
                        }
                        if let Some(sid) = ev
                            .get("source_id")
                            .and_then(Value::as_str)
                            .map(str::trim)
                            .filter(|s| !s.is_empty())
                        {
                            clean_ev.insert(
                                "source_id".to_string(),
                                Value::String(slice_chars(sid, MAX_EVIDENCE_ID_CHARS)),
                            );
                        }
                        if let Some(cid) = ev
                            .get("chunk_id")
                            .and_then(Value::as_str)
                            .map(str::trim)
                            .filter(|s| !s.is_empty())
                        {
                            clean_ev.insert(
                                "chunk_id".to_string(),
                                Value::String(slice_chars(cid, MAX_EVIDENCE_ID_CHARS)),
                            );
                        }
                        node.insert("evidence".to_string(), Value::Object(clean_ev));
                    }
                }
            }
        }
        if let Some(skel) = obj
            .get("insert_skeleton")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            node.insert(
                "insert_skeleton".to_string(),
                Value::String(skel.to_string()),
            );
        }
        if let Some(collapsed) = obj.get("collapsed").and_then(Value::as_bool) {
            node.insert("collapsed".to_string(), Value::Bool(collapsed));
        }
        if let Some(refs) = obj.get("ref_doc_ids").and_then(Value::as_array) {
            let clean_refs: Vec<Value> = refs
                .iter()
                .filter_map(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(|s| Value::String(s.to_string()))
                .collect();
            if !clean_refs.is_empty() {
                node.insert("ref_doc_ids".to_string(), Value::Array(clean_refs));
            }
        }
        let orig_parent = obj
            .get("parent_id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(str::to_string);
        staged.push((node, orig_parent));
    }

    let mut nodes = Vec::with_capacity(staged.len());
    for (mut node, orig_parent) in staged {
        if let Some(pid) = orig_parent.and_then(|p| id_map.get(&p)) {
            node.insert("parent_id".to_string(), Value::String(pid.clone()));
        }
        nodes.push(node);
    }

    let mut edges = Vec::new();
    for item in raw_edges {
        let Some(eobj) = item.as_object() else {
            continue;
        };
        let src_raw = eobj.get("from").and_then(Value::as_str).unwrap_or("");
        let dst_raw = eobj.get("to").and_then(Value::as_str).unwrap_or("");
        if let (Some(src), Some(dst)) = (id_map.get(src_raw), id_map.get(dst_raw)) {
            let rel = eobj
                .get("relation")
                .and_then(Value::as_str)
                .unwrap_or("展开");
            let ek = eobj
                .get("edge_kind")
                .and_then(Value::as_str)
                .unwrap_or("tree");
            let eid = eobj.get("id").and_then(Value::as_str);
            edges.push(make_edge(src, dst, rel, ek, eid));
        }
    }

    Ok(ImportedBoard {
        title,
        body,
        graph: enforce_single_tree_parent(nodes, edges),
        source_format: ImportFormat::Json,
        mood,
        energy,
        suggest_ai_extract: false,
        warnings,
    })
}

pub fn import_markdown(
    raw_text: &str,
    fallback_title: &str,
) -> Result<ImportedBoard, ThinkingIoError> {
    static HEADING_RE: OnceLock<Regex> = OnceLock::new();
    static NEXT_H2_RE: OnceLock<Regex> = OnceLock::new();
    static LIST_RE: OnceLock<Regex> = OnceLock::new();
    static INLINE_MATH_RE: OnceLock<Regex> = OnceLock::new();
    static HR_RE: OnceLock<Regex> = OnceLock::new();
    static QUOTE_RE: OnceLock<Regex> = OnceLock::new();

    let heading_re = HEADING_RE.get_or_init(|| Regex::new(r"^(#{1,6})\s+(.+)$").expect("valid"));
    let next_h2_re = NEXT_H2_RE.get_or_init(|| Regex::new(r"^##\s+(.+)$").expect("valid"));
    let list_re =
        LIST_RE.get_or_init(|| Regex::new(r"^(\s*)(?:[-*+]|\d+[.)])\s+(.+)$").expect("valid"));
    let inline_math_re =
        INLINE_MATH_RE.get_or_init(|| Regex::new(r"^\$\$(.+?)\$\$$").expect("valid"));
    let hr_re = HR_RE.get_or_init(|| Regex::new(r"^(?:---+|\*\*\*+|___+)$").expect("valid"));
    let quote_re = QUOTE_RE.get_or_init(|| Regex::new(r"^>\s*(.*)$").expect("valid"));

    let text = raw_text.replace("\r\n", "\n").replace('\r', "\n");
    let lines: Vec<&str> = text.split('\n').collect();

    let mut nodes: Vec<Map<String, Value>> = Vec::new();
    let mut edges: Vec<Map<String, Value>> = Vec::new();
    let mut seen_ids: HashSet<String> = HashSet::new();
    let mut stack: Vec<(usize, String)> = Vec::new();
    let mut last_node_idx: Option<usize> = None;

    let mut in_code_block = false;
    let mut code_buffer: Vec<&str> = Vec::new();
    let mut in_math_block = false;
    let mut math_buffer: Vec<&str> = Vec::new();
    let mut in_body_snapshot = false;
    let mut saw_body_snapshot = false;
    let mut snapshot_body_lines: Vec<&str> = Vec::new();
    let mut in_ref_section = false;
    let mut ref_edge_specs: Vec<(String, String, String)> = Vec::new();
    let mut in_ai_review_quote = false;
    let mut pending_note_blank_lines: usize = 0;
    let mut inferred_title: Option<String> = None;

    let append_note_line = |nodes_vec: &mut [Map<String, Value>],
                            idx_opt: Option<usize>,
                            pending_blanks: &mut usize,
                            line_text: &str| {
        let Some(idx) = idx_opt else {
            return;
        };
        let existing = nodes_vec[idx]
            .get("note")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let sep = if existing.is_empty() {
            String::new()
        } else {
            "\n".repeat(1 + *pending_blanks)
        };
        *pending_blanks = 0;
        let combined = format!("{existing}{sep}{line_text}");
        nodes_vec[idx].insert(
            "note".to_string(),
            Value::String(truncate_with_ellipsis(&combined, MAX_NOTE_CHARS)),
        );
    };

    for (line_idx, &raw_line) in lines.iter().enumerate() {
        if in_body_snapshot {
            snapshot_body_lines.push(raw_line);
            continue;
        }
        let stripped = raw_line.trim();
        if !in_math_block && stripped.starts_with("```") {
            in_ai_review_quote = false;
            pending_note_blank_lines = 0;
            if in_code_block {
                if let Some(idx) = last_node_idx {
                    if !code_buffer.is_empty() {
                        let block = code_buffer.join("\n");
                        let block = block.trim();
                        let existing = nodes[idx]
                            .get("note")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_string();
                        let next_note = if existing.is_empty() {
                            block.to_string()
                        } else {
                            format!("{existing}\n\n{block}")
                        };
                        nodes[idx].insert(
                            "note".to_string(),
                            Value::String(truncate_with_ellipsis(&next_note, MAX_NOTE_CHARS)),
                        );
                    }
                }
                code_buffer.clear();
                in_code_block = false;
            } else {
                in_code_block = true;
            }
            continue;
        }
        if in_code_block {
            code_buffer.push(raw_line);
            continue;
        }

        if stripped == "$$" {
            in_ai_review_quote = false;
            pending_note_blank_lines = 0;
            if in_math_block {
                if let Some(idx) = last_node_idx {
                    let has_ltx = nodes[idx]
                        .get("latex")
                        .and_then(Value::as_str)
                        .is_some_and(|s| !s.is_empty());
                    if !has_ltx && !math_buffer.is_empty() {
                        let expr = clean_latex(Some(&math_buffer.join("\n")));
                        if !expr.is_empty() {
                            nodes[idx].insert("latex".to_string(), Value::String(expr));
                        }
                    }
                }
                math_buffer.clear();
                in_math_block = false;
            } else {
                in_math_block = true;
            }
            continue;
        }
        if in_math_block {
            math_buffer.push(stripped);
            continue;
        }

        if stripped.is_empty() {
            in_ai_review_quote = false;
            pending_note_blank_lines = 0;
            continue;
        }

        if in_ref_section {
            if !heading_re.is_match(stripped) {
                if let Some(caps) = md_ref_edge_line_re().captures(stripped) {
                    let s1 = caps.get(1).map_or("", |m| m.as_str()).trim().to_string();
                    let rel = caps.get(2).map_or("", |m| m.as_str()).trim().to_string();
                    let s2 = caps.get(3).map_or("", |m| m.as_str()).trim().to_string();
                    ref_edge_specs.push((s1, rel, s2));
                }
                continue;
            }
            in_ref_section = false;
        }

        if let (Some(idx), Some(caps)) = (last_node_idx, inline_math_re.captures(stripped)) {
            let has_ltx = nodes[idx]
                .get("latex")
                .and_then(Value::as_str)
                .is_some_and(|s| !s.is_empty());
            if !has_ltx {
                in_ai_review_quote = false;
                pending_note_blank_lines = 0;
                let expr = clean_latex(caps.get(1).map(|m| m.as_str()));
                if !expr.is_empty() {
                    nodes[idx].insert("latex".to_string(), Value::String(expr));
                }
                continue;
            }
        }

        if hr_re.is_match(stripped) {
            in_ai_review_quote = false;
            pending_note_blank_lines = 0;
            continue;
        }

        if let (Some(idx), Some(caps)) = (last_node_idx, quote_re.captures(stripped)) {
            let qtext = caps.get(1).map_or("", |m| m.as_str()).trim();
            if md_note_line_marker_re().is_match(qtext) {
                let clean_qtext = md_note_line_marker_re()
                    .replace(qtext, "")
                    .trim_end()
                    .to_string();
                append_note_line(
                    &mut nodes,
                    Some(idx),
                    &mut pending_note_blank_lines,
                    &clean_qtext,
                );
                in_ai_review_quote = false;
                continue;
            }
            if md_ai_review_line_marker_re().is_match(qtext) {
                let marked = md_ai_review_line_marker_re()
                    .replace(qtext, "")
                    .trim()
                    .to_string();
                let cleaned_rev = clean_ai_review_text(Some(&marked));
                pending_note_blank_lines = 0;
                if !cleaned_rev.is_empty() {
                    nodes[idx].insert(
                        "ai_review".to_string(),
                        Value::String(truncate_with_ellipsis(&cleaned_rev, MAX_AI_REVIEW_CHARS)),
                    );
                    in_ai_review_quote = true;
                }
                continue;
            }
            if qtext.is_empty() {
                if !in_ai_review_quote && nodes[idx].get("note").is_some() {
                    pending_note_blank_lines += 1;
                }
                continue;
            }
            if let Some(ai_caps) = md_ai_review_quote_re().captures(qtext) {
                let cleaned_rev = clean_ai_review_text(ai_caps.get(1).map(|m| m.as_str()));
                pending_note_blank_lines = 0;
                if !cleaned_rev.is_empty() {
                    nodes[idx].insert(
                        "ai_review".to_string(),
                        Value::String(truncate_with_ellipsis(&cleaned_rev, MAX_AI_REVIEW_CHARS)),
                    );
                    in_ai_review_quote = true;
                }
            } else if in_ai_review_quote {
                let existing = nodes[idx]
                    .get("ai_review")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                let combined = if existing.is_empty() {
                    qtext.to_string()
                } else {
                    format!("{existing}\n{qtext}")
                };
                nodes[idx].insert(
                    "ai_review".to_string(),
                    Value::String(truncate_with_ellipsis(&combined, MAX_AI_REVIEW_CHARS)),
                );
            } else {
                append_note_line(&mut nodes, Some(idx), &mut pending_note_blank_lines, qtext);
            }
            continue;
        }

        in_ai_review_quote = false;
        pending_note_blank_lines = 0;

        if let Some(caps) = heading_re.captures(stripped) {
            let depth = caps.get(1).map_or(1, |m| m.as_str().len());
            let raw_content = caps.get(2).map_or("", |m| m.as_str()).trim();
            if depth == 2 && raw_content == "原始正文快照" {
                in_body_snapshot = true;
                saw_body_snapshot = true;
                continue;
            }
            if depth == 2 && raw_content == "跨分支关联" {
                in_ref_section = true;
                continue;
            }
            let (content, explicit_kind, explicit_dev_status) =
                strip_markdown_meta_comment(raw_content);
            if nodes.is_empty()
                && depth == 1
                && explicit_kind.is_none()
                && explicit_dev_status.is_none()
                && !has_pensieve_card_prefix(&content)
            {
                let next_non_empty = lines[line_idx + 1..]
                    .iter()
                    .map(|ln| ln.trim())
                    .find(|ln| !ln.is_empty())
                    .unwrap_or("");
                if let Some(h2_caps) = next_h2_re.captures(next_non_empty) {
                    if has_pensieve_card_prefix(h2_caps.get(1).map_or("", |m| m.as_str()).trim()) {
                        inferred_title = Some(truncate_with_ellipsis(content.trim(), 120));
                        continue;
                    }
                }
            }
            while stack.last().is_some_and(|(d, _)| *d >= depth)
                || stack.len() >= MAX_TREE_WALK_DEPTH
            {
                stack.pop();
            }
            let parent_id = stack.last().map(|(_, id)| id.clone());
            let default_kind = if parent_id.is_none() { "issue" } else { "fact" };
            let (p_kind, clean_label, p_tag, p_icon) =
                parse_card_prefix_from_text(&content, default_kind);
            let (kind, custom_tag, custom_icon) =
                apply_explicit_kind(&p_kind, p_tag, p_icon, explicit_kind.as_deref());
            if inferred_title.is_none() && depth == 1 {
                inferred_title = Some(truncate_with_ellipsis(&clean_label, 120));
            }
            let nid = dedupe_node_id(None, &mut seen_ids, "m");
            let node = make_node(
                &nid,
                &kind,
                &clean_label,
                parent_id.as_deref(),
                custom_tag.as_deref(),
                custom_icon.as_deref(),
                None,
                None,
                None,
                false,
                None,
                None,
                "node_input",
                "committed",
                explicit_dev_status.as_deref(),
            );
            if let Some(ref pid) = parent_id {
                edges.push(make_edge(pid, &nid, "展开", "tree", None));
            }
            nodes.push(node);
            last_node_idx = Some(nodes.len() - 1);
            stack.push((depth, nid));
            if nodes.len() >= MAX_IMPORT_NODES {
                break;
            }
            continue;
        }

        if let Some(caps) = list_re.captures(raw_line) {
            let indent_raw = caps.get(1).map_or("", |m| m.as_str()).replace('\t', "  ");
            let list_level = (indent_raw.len() / 2).min(MAX_TREE_WALK_DEPTH - 1);
            let depth = 100 + list_level;
            let (content, explicit_kind, explicit_dev_status) =
                strip_markdown_meta_comment(caps.get(2).map_or("", |m| m.as_str()).trim());
            while stack.last().is_some_and(|(d, _)| *d >= depth)
                || stack.len() >= MAX_TREE_WALK_DEPTH
            {
                stack.pop();
            }
            let parent_id = stack.last().map(|(_, id)| id.clone());
            let default_kind = if parent_id.is_none() { "issue" } else { "fact" };
            let (p_kind, clean_label, p_tag, p_icon) =
                parse_card_prefix_from_text(&content, default_kind);
            let (kind, custom_tag, custom_icon) =
                apply_explicit_kind(&p_kind, p_tag, p_icon, explicit_kind.as_deref());
            let nid = dedupe_node_id(None, &mut seen_ids, "m");
            let node = make_node(
                &nid,
                &kind,
                &clean_label,
                parent_id.as_deref(),
                custom_tag.as_deref(),
                custom_icon.as_deref(),
                None,
                None,
                None,
                false,
                None,
                None,
                "node_input",
                "committed",
                explicit_dev_status.as_deref(),
            );
            if let Some(ref pid) = parent_id {
                edges.push(make_edge(pid, &nid, "展开", "tree", None));
            }
            nodes.push(node);
            last_node_idx = Some(nodes.len() - 1);
            stack.push((depth, nid));
            if nodes.len() >= MAX_IMPORT_NODES {
                break;
            }
            continue;
        }

        if let Some(idx) = last_node_idx {
            if !stripped.starts_with('|') {
                let existing = nodes[idx]
                    .get("note")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                if existing.chars().count() < 600 {
                    let combined = if existing.is_empty() {
                        stripped.to_string()
                    } else {
                        format!("{existing}\n{stripped}")
                    };
                    nodes[idx].insert(
                        "note".to_string(),
                        Value::String(truncate_with_ellipsis(&combined, MAX_NOTE_CHARS)),
                    );
                }
            }
        } else if nodes.is_empty() {
            let nid = dedupe_node_id(None, &mut seen_ids, "m");
            let node = make_node(
                &nid,
                "issue",
                &truncate_with_ellipsis(stripped, 120),
                None,
                None,
                None,
                Some(stripped),
                None,
                None,
                false,
                None,
                None,
                "node_input",
                "committed",
                None,
            );
            nodes.push(node);
            last_node_idx = Some(0);
            stack.push((1, nid));
        }
    }

    if nodes.is_empty() {
        return Err(ThinkingIoError::InvalidPayload(
            "Markdown 内容为空，无法生成思考画板节点".to_string(),
        ));
    }

    if !ref_edge_specs.is_empty() {
        let mut id_by_label: HashMap<String, String> = HashMap::new();
        for n in &nodes {
            if let (Some(lbl), Some(nid)) = (
                n.get("label").and_then(Value::as_str),
                n.get("id").and_then(Value::as_str),
            ) {
                id_by_label
                    .entry(lbl.to_string())
                    .or_insert_with(|| nid.to_string());
            }
        }
        for (src_lbl, rel, dst_lbl) in ref_edge_specs {
            if let (Some(src_id), Some(dst_id)) =
                (id_by_label.get(&src_lbl), id_by_label.get(&dst_lbl))
            {
                if src_id != dst_id {
                    edges.push(make_edge(src_id, dst_id, &rel, "reference_link", None));
                }
            }
        }
    }

    let body_out = if saw_body_snapshot {
        slice_chars(snapshot_body_lines.join("\n").trim(), MAX_BODY_CHARS)
    } else {
        slice_chars(&text, MAX_BODY_CHARS)
    };
    let report_source = if saw_body_snapshot {
        body_out.as_str()
    } else {
        text.as_str()
    };

    Ok(ImportedBoard {
        title: inferred_title.unwrap_or_else(|| fallback_title.to_string()),
        suggest_ai_extract: is_non_tree_report(report_source),
        body: body_out,
        graph: enforce_single_tree_parent(nodes, edges),
        source_format: ImportFormat::Md,
        mood: None,
        energy: None,
        warnings: Vec::new(),
    })
}

pub fn import_xmind_bytes(
    raw_bytes: &[u8],
    fallback_title: &str,
) -> Result<ImportedBoard, ThinkingIoError> {
    static HTML_TAG_RE: OnceLock<Regex> = OnceLock::new();

    if raw_bytes.len() > MAX_ARCHIVE_BYTES {
        return Err(ThinkingIoError::SecurityViolation(
            "XMind 文件超过 16 MiB 安全上限".to_string(),
        ));
    }

    let mut archive = ZipArchive::new(Cursor::new(raw_bytes))
        .map_err(|_| ThinkingIoError::InvalidPayload("不是有效的 XMind（ZIP）文件".to_string()))?;

    if archive.len() > MAX_ARCHIVE_ENTRIES {
        return Err(ThinkingIoError::SecurityViolation(
            "XMind 包内条目数超过安全上限".to_string(),
        ));
    }

    let limit = MAX_ARCHIVE_UNCOMPRESSED_BYTES as u64;
    let mut declared_total: u64 = 0;
    let mut actual_total: u64 = 0;
    let mut content_json_bytes: Option<Vec<u8>> = None;

    for idx in 0..archive.len() {
        let entry = archive
            .by_index(idx)
            .map_err(|e| ThinkingIoError::InvalidPayload(format!("读取 XMind 条目失败：{e}")))?;
        declared_total = declared_total.saturating_add(entry.size());
        if declared_total > limit {
            return Err(ThinkingIoError::SecurityViolation(
                "XMind 解压后体积超过 32 MiB 安全上限".to_string(),
            ));
        }
        let name = entry.name().to_string();
        let normalized_name = name.trim_start_matches("./");
        let remaining = limit.saturating_sub(actual_total);
        let mut bounded = entry.take(remaining + 1);
        if name == "content.json" || normalized_name == "content.json" {
            if content_json_bytes.is_some() {
                return Err(ThinkingIoError::SecurityViolation(
                    "XMind 包内存在重复的 content.json 条目".to_string(),
                ));
            }
            let mut buf = Vec::new();
            bounded.read_to_end(&mut buf).map_err(|e| {
                ThinkingIoError::InvalidPayload(format!("解压 XMind content.json 失败：{e}"))
            })?;
            actual_total = actual_total.saturating_add(buf.len() as u64);
            if actual_total > limit {
                return Err(ThinkingIoError::SecurityViolation(
                    "XMind 解压后体积超过 32 MiB 安全上限".to_string(),
                ));
            }
            content_json_bytes = Some(buf);
        } else {
            let mut sink = [0u8; 8192];
            loop {
                let n = bounded.read(&mut sink).map_err(|e| {
                    ThinkingIoError::InvalidPayload(format!("解压 XMind 条目校验失败：{e}"))
                })?;
                if n == 0 {
                    break;
                }
                actual_total = actual_total.saturating_add(n as u64);
                if actual_total > limit {
                    return Err(ThinkingIoError::SecurityViolation(
                        "XMind 解压后体积超过 32 MiB 安全上限".to_string(),
                    ));
                }
            }
        }
    }

    let Some(json_bytes) = content_json_bytes else {
        return Err(ThinkingIoError::InvalidPayload(
            "仅支持 XMind Zen / 2020+ 格式（缺少 content.json）".to_string(),
        ));
    };
    let content_str = std::str::from_utf8(&json_bytes).map_err(|e| {
        ThinkingIoError::InvalidPayload(format!("XMind content.json 非 UTF-8：{e}"))
    })?;
    let content_val: Value = serde_json::from_str(content_str).map_err(|e| {
        ThinkingIoError::InvalidPayload(format!("XMind content.json 解析失败：{e}"))
    })?;

    let sheets: Vec<&Map<String, Value>> = match &content_val {
        Value::Array(arr) => arr.iter().filter_map(Value::as_object).collect(),
        Value::Object(obj) => vec![obj],
        _ => Vec::new(),
    };
    if sheets.is_empty() {
        return Err(ThinkingIoError::InvalidPayload(
            "XMind 文件不包含任何画布（sheet）".to_string(),
        ));
    }

    let html_re = HTML_TAG_RE.get_or_init(|| Regex::new(r"<[^>]+>").expect("valid"));

    let mut nodes: Vec<Map<String, Value>> = Vec::new();
    let mut edges: Vec<Map<String, Value>> = Vec::new();
    let mut seen_ids: HashSet<String> = HashSet::new();
    let mut id_map: HashMap<String, String> = HashMap::new();
    let mut relationships: Vec<&Map<String, Value>> = Vec::new();
    let mut board_title: Option<String> = None;
    let mut warnings = Vec::new();
    let mut hit_node_limit = false;

    #[allow(clippy::too_many_arguments)]
    fn walk_topic(
        topic: &Map<String, Value>,
        parent_id: Option<&str>,
        depth: usize,
        html_re: &Regex,
        nodes: &mut Vec<Map<String, Value>>,
        edges: &mut Vec<Map<String, Value>>,
        seen_ids: &mut HashSet<String>,
        id_map: &mut HashMap<String, String>,
        hit_node_limit: &mut bool,
    ) {
        if nodes.len() >= MAX_IMPORT_NODES {
            *hit_node_limit = true;
            return;
        }
        if depth >= MAX_TREE_WALK_DEPTH {
            return;
        }
        let raw_id = topic.get("id").and_then(Value::as_str).unwrap_or("");
        let nid = dedupe_node_id(Some(raw_id), seen_ids, "x");
        if !raw_id.is_empty() {
            id_map.insert(raw_id.to_string(), nid.clone());
        }

        let raw_title = topic
            .get("title")
            .and_then(Value::as_str)
            .unwrap_or("未命名主题")
            .trim();
        let raw_title = if raw_title.is_empty() {
            "未命名主题"
        } else {
            raw_title
        };
        let str_labels: Vec<String> = topic
            .get("labels")
            .and_then(Value::as_array)
            .map(|arr| {
                arr.iter()
                    .filter_map(Value::as_str)
                    .map(str::to_string)
                    .collect()
            })
            .unwrap_or_default();

        let default_kind = if depth == 0 { "issue" } else { "fact" };
        let mut kind = default_kind.to_string();
        for lbl in &str_labels {
            if let Some(mapped) = tag_to_kind(&lbl.trim().to_lowercase()) {
                kind = mapped.to_string();
                break;
            }
        }
        let has_structured_labels = str_labels
            .iter()
            .any(|x| tag_to_kind(&x.trim().to_lowercase()).is_some());

        let custom_tag_from_labels = |k: &str| -> Option<String> {
            for raw in &str_labels {
                let t = raw.trim();
                if t.is_empty() || tag_to_kind(&t.to_lowercase()).is_some() {
                    continue;
                }
                let cleaned = clean_io_tag(Some(t));
                if !cleaned.is_empty() && cleaned != kind_tag(k) {
                    return Some(cleaned);
                }
            }
            None
        };

        let (clean_label, custom_tag, text_icon) = if has_structured_labels {
            let mut cl = raw_title.to_string();
            let mut ti: Option<String> = None;
            let lead_icon = clean_io_icon(Some(raw_title));
            if !lead_icon.is_empty() && raw_title.starts_with(&lead_icon) {
                let after = &raw_title[lead_icon.len()..];
                if after.chars().next().is_some_and(char::is_whitespace) {
                    let trimmed_after = after.trim();
                    if !trimmed_after.is_empty() {
                        cl = trimmed_after.to_string();
                    }
                    if lead_icon != kind_emoji(&kind) {
                        ti = Some(lead_icon);
                    }
                }
            }
            let ct = custom_tag_from_labels(&kind);
            (cl, ct, ti)
        } else {
            let (pk, cl, tt, ti) = parse_card_prefix_from_text(raw_title, &kind);
            kind = pk;
            let ct = tt.or_else(|| custom_tag_from_labels(&kind));
            (cl, ct, ti)
        };

        let (note, extracted_latex, extracted_ai_review) = if topic
            .get("pensieve_structured_notes")
            .and_then(Value::as_bool)
            == Some(true)
        {
            let nt = topic
                .get("pensieve_note")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_string);
            let ltx = {
                let c = clean_latex(topic.get("pensieve_latex").and_then(Value::as_str));
                if c.is_empty() {
                    None
                } else {
                    Some(c)
                }
            };
            let air = {
                let c =
                    clean_ai_review_text(topic.get("pensieve_ai_review").and_then(Value::as_str));
                if c.is_empty() {
                    None
                } else {
                    Some(c)
                }
            };
            (nt, ltx, air)
        } else {
            let mut raw_note: Option<String> = None;
            if let Some(notes_obj) = topic.get("notes").and_then(Value::as_object) {
                if let Some(content) = notes_obj
                    .get("plain")
                    .and_then(Value::as_object)
                    .and_then(|p| p.get("content"))
                    .and_then(Value::as_str)
                    .filter(|s| !s.is_empty())
                {
                    raw_note = Some(content.to_string());
                } else if let Some(html_content) = notes_obj
                    .get("realHTML")
                    .and_then(Value::as_object)
                    .and_then(|h| h.get("content"))
                    .and_then(Value::as_str)
                {
                    raw_note = Some(html_re.replace_all(html_content, "").to_string());
                }
            }
            extract_note_latex_and_ai_review(raw_note.as_deref())
        };

        let explicit_dev_status = topic
            .get("pensieve_dev_status")
            .and_then(Value::as_str)
            .map(|s| s.trim().to_ascii_lowercase())
            .filter(|s| VALID_DEV_STATUSES.contains(&s.as_str()));

        nodes.push(make_node(
            &nid,
            &kind,
            &clean_label,
            parent_id,
            custom_tag.as_deref(),
            text_icon.as_deref(),
            note.as_deref(),
            extracted_ai_review.as_deref(),
            extracted_latex.as_deref(),
            false,
            None,
            None,
            "node_input",
            "committed",
            explicit_dev_status.as_deref(),
        ));
        if let Some(pid) = parent_id {
            edges.push(make_edge(pid, &nid, "展开", "tree", None));
        }

        if let Some(children) = topic.get("children").and_then(Value::as_object) {
            for group_key in ["attached", "detached"] {
                if let Some(items) = children.get(group_key).and_then(Value::as_array) {
                    for child in items {
                        if let Some(child_obj) = child.as_object() {
                            let child_parent = if group_key == "attached" {
                                Some(nid.as_str())
                            } else {
                                None
                            };
                            let next_depth = if group_key == "attached" {
                                depth + 1
                            } else {
                                depth
                            };
                            walk_topic(
                                child_obj,
                                child_parent,
                                next_depth,
                                html_re,
                                nodes,
                                edges,
                                seen_ids,
                                id_map,
                                hit_node_limit,
                            );
                        }
                    }
                }
            }
        }
    }

    for sheet in sheets {
        if let Some(root) = sheet.get("rootTopic").and_then(Value::as_object) {
            if board_title.is_none() {
                let candidate = sheet
                    .get("title")
                    .and_then(Value::as_str)
                    .filter(|s| !s.trim().is_empty())
                    .or_else(|| {
                        root.get("title")
                            .and_then(Value::as_str)
                            .filter(|s| !s.trim().is_empty())
                    })
                    .unwrap_or(fallback_title);
                board_title = Some(truncate_with_ellipsis(candidate, 120));
            }
            if root.get("pensieve_virtual_root").and_then(Value::as_bool) == Some(true) {
                if let Some(children) = root.get("children").and_then(Value::as_object) {
                    for group_key in ["detached", "attached"] {
                        if let Some(items) = children.get(group_key).and_then(Value::as_array) {
                            for child in items {
                                if let Some(child_obj) = child.as_object() {
                                    walk_topic(
                                        child_obj,
                                        None,
                                        0,
                                        html_re,
                                        &mut nodes,
                                        &mut edges,
                                        &mut seen_ids,
                                        &mut id_map,
                                        &mut hit_node_limit,
                                    );
                                }
                            }
                        }
                    }
                }
            } else {
                walk_topic(
                    root,
                    None,
                    0,
                    html_re,
                    &mut nodes,
                    &mut edges,
                    &mut seen_ids,
                    &mut id_map,
                    &mut hit_node_limit,
                );
            }
        }
        if let Some(rels) = sheet.get("relationships").and_then(Value::as_array) {
            relationships.extend(rels.iter().filter_map(Value::as_object));
        }
    }

    if hit_node_limit {
        warnings.push(format!("XMind 节点数超过 {MAX_IMPORT_NODES} 上限，已截断"));
    }

    for rel in relationships {
        let e1 = rel.get("end1Id").and_then(Value::as_str).unwrap_or("");
        let e2 = rel.get("end2Id").and_then(Value::as_str).unwrap_or("");
        if let (Some(src), Some(dst)) = (id_map.get(e1), id_map.get(e2)) {
            if src != dst {
                let rel_title = rel
                    .get("title")
                    .and_then(Value::as_str)
                    .filter(|s| !s.is_empty())
                    .unwrap_or("关联引用");
                edges.push(make_edge(src, dst, rel_title, "reference_link", None));
            }
        }
    }

    if nodes.is_empty() {
        return Err(ThinkingIoError::InvalidPayload(
            "XMind 中未找到可用主题节点".to_string(),
        ));
    }

    Ok(ImportedBoard {
        title: board_title.unwrap_or_else(|| fallback_title.to_string()),
        body: String::new(),
        graph: enforce_single_tree_parent(nodes, edges),
        source_format: ImportFormat::Xmind,
        mood: None,
        energy: None,
        suggest_ai_extract: false,
        warnings,
    })
}

pub fn import_canvas(
    raw_text: &str,
    fallback_title: &str,
) -> Result<ImportedBoard, ThinkingIoError> {
    static HEAD_STRIP_RE: OnceLock<Regex> = OnceLock::new();
    let head_strip_re = HEAD_STRIP_RE.get_or_init(|| Regex::new(r"^#{1,6}\s+").expect("valid"));

    let payload: Value = serde_json::from_str(raw_text)
        .map_err(|e| ThinkingIoError::InvalidPayload(format!("JSON Canvas 解析失败：{e}")))?;
    let Some(root_obj) = payload.as_object() else {
        return Err(ThinkingIoError::InvalidPayload(
            "Canvas 文件必须包含 nodes 数组".to_string(),
        ));
    };
    let Some(raw_nodes) = root_obj.get("nodes").and_then(Value::as_array) else {
        return Err(ThinkingIoError::InvalidPayload(
            "Canvas 文件必须包含 nodes 数组".to_string(),
        ));
    };
    let empty_edges = Vec::new();
    let raw_edges = root_obj
        .get("edges")
        .and_then(Value::as_array)
        .unwrap_or(&empty_edges);

    let mut seen = HashSet::new();
    let mut id_map: HashMap<String, String> = HashMap::new();
    let mut nodes: Vec<Map<String, Value>> = Vec::new();
    let mut idx_by_id: HashMap<String, usize> = HashMap::new();

    for item in raw_nodes.iter().take(MAX_IMPORT_NODES) {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let orig_id = obj.get("id").and_then(Value::as_str).unwrap_or("");
        let nid = dedupe_node_id(Some(orig_id), &mut seen, "c");
        if !orig_id.is_empty() {
            id_map.insert(orig_id.to_string(), nid.clone());
        }

        let ntype = obj.get("type").and_then(Value::as_str).unwrap_or("text");
        let (raw_content, default_kind) = match ntype {
            "file" => (
                obj.get("file")
                    .and_then(Value::as_str)
                    .unwrap_or("引用文件"),
                "source",
            ),
            "link" => (
                obj.get("url").and_then(Value::as_str).unwrap_or("外部链接"),
                "source",
            ),
            _ => (
                obj.get("text")
                    .and_then(Value::as_str)
                    .unwrap_or("未命名卡片"),
                "fact",
            ),
        };

        let raw_norm = raw_content.replace("\r\n", "\n").replace('\r', "\n");
        let raw_lines: Vec<&str> = raw_norm.split('\n').collect();
        let first_idx = raw_lines.iter().position(|ln| !ln.trim().is_empty());
        let (head_raw, rest_text) = match first_idx {
            None => ("未命名卡片".to_string(), String::new()),
            Some(fi) => (
                raw_lines[fi].trim().to_string(),
                raw_lines[fi + 1..].join("\n"),
            ),
        };
        let head = head_strip_re.replace(&head_raw, "").to_string();

        let (note, extracted_latex, extracted_ai_review) = if obj
            .get("pensieve_structured_notes")
            .and_then(Value::as_bool)
            == Some(true)
        {
            let nt = obj
                .get("pensieve_note")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_string);
            let ltx = {
                let c = clean_latex(obj.get("pensieve_latex").and_then(Value::as_str));
                if c.is_empty() {
                    None
                } else {
                    Some(c)
                }
            };
            let air = {
                let c = clean_ai_review_text(obj.get("pensieve_ai_review").and_then(Value::as_str));
                if c.is_empty() {
                    None
                } else {
                    Some(c)
                }
            };
            (nt, ltx, air)
        } else {
            extract_note_latex_and_ai_review(Some(&rest_text))
        };

        let (p_kind, clean_label, p_tag, p_icon) = parse_card_prefix_from_text(&head, default_kind);
        let explicit_canvas_kind = obj
            .get("pensieve_kind")
            .and_then(Value::as_str)
            .map(|s| s.trim().to_ascii_lowercase())
            .filter(|s| VALID_CARD_KINDS.contains(&s.as_str()));
        let (kind, custom_tag, custom_icon) =
            apply_explicit_kind(&p_kind, p_tag, p_icon, explicit_canvas_kind.as_deref());
        let explicit_dev_status = obj
            .get("pensieve_dev_status")
            .and_then(Value::as_str)
            .map(|s| s.trim().to_ascii_lowercase())
            .filter(|s| VALID_DEV_STATUSES.contains(&s.as_str()));

        let x = finite_f64(obj.get("x"));
        let y = finite_f64(obj.get("y"));
        let node = make_node(
            &nid,
            &kind,
            &clean_label,
            None,
            custom_tag.as_deref(),
            custom_icon.as_deref(),
            note.as_deref(),
            extracted_ai_review.as_deref(),
            extracted_latex.as_deref(),
            x.is_some() && y.is_some(),
            x,
            y,
            "node_input",
            "committed",
            explicit_dev_status.as_deref(),
        );
        idx_by_id.insert(nid, nodes.len());
        nodes.push(node);
    }

    if nodes.is_empty() {
        return Err(ThinkingIoError::InvalidPayload(
            "Canvas 中没有可用节点".to_string(),
        ));
    }

    let mut edges = Vec::new();
    let mut has_parent: HashSet<String> = HashSet::new();
    for item in raw_edges {
        let Some(eobj) = item.as_object() else {
            continue;
        };
        let fn_raw = eobj.get("fromNode").and_then(Value::as_str).unwrap_or("");
        let tn_raw = eobj.get("toNode").and_then(Value::as_str).unwrap_or("");
        let (Some(src), Some(dst)) = (id_map.get(fn_raw), id_map.get(tn_raw)) else {
            continue;
        };
        if src == dst {
            continue;
        }
        let rel_label = eobj.get("label").and_then(Value::as_str).unwrap_or("");
        if has_parent.insert(dst.clone()) {
            if let Some(&nidx) = idx_by_id.get(dst) {
                nodes[nidx].insert("parent_id".to_string(), Value::String(src.clone()));
            }
            let rel = if rel_label.is_empty() {
                "展开"
            } else {
                rel_label
            };
            edges.push(make_edge(src, dst, rel, "tree", None));
        } else {
            let rel = if rel_label.is_empty() {
                "关联引用"
            } else {
                rel_label
            };
            edges.push(make_edge(src, dst, rel, "reference_link", None));
        }
    }

    let mut graph = enforce_single_tree_parent(nodes, edges);
    if let Some(gnodes) = graph.get_mut("nodes").and_then(Value::as_array_mut) {
        for gnode in gnodes {
            if let Some(obj) = gnode.as_object_mut() {
                let no_parent = obj.get("parent_id").is_none_or(Value::is_null);
                let is_fact = obj.get("kind").and_then(Value::as_str) == Some("fact");
                if no_parent && is_fact {
                    obj.insert("kind".to_string(), Value::String("issue".to_string()));
                }
            }
        }
    }

    Ok(ImportedBoard {
        title: fallback_title.to_string(),
        body: String::new(),
        graph,
        source_format: ImportFormat::Canvas,
        mood: None,
        energy: None,
        suggest_ai_extract: false,
        warnings: Vec::new(),
    })
}

#[derive(Debug, Default)]
struct OpmlOutlineNode {
    attrs: HashMap<String, String>,
    children: Vec<OpmlOutlineNode>,
}

fn parse_outline_attrs(
    reader: &Reader<&[u8]>,
    start: &BytesStart<'_>,
) -> Result<HashMap<String, String>, ThinkingIoError> {
    let mut map = HashMap::new();
    let mut attr_count = 0usize;
    let mut total_attr_bytes = 0usize;
    for attr_res in start.attributes() {
        attr_count += 1;
        if attr_count > MAX_OPML_ATTRS_PER_TAG {
            return Err(ThinkingIoError::SecurityViolation(
                "OPML 单节点属性数量超过安全上限".to_string(),
            ));
        }
        let attr = attr_res
            .map_err(|e| ThinkingIoError::InvalidPayload(format!("OPML 属性解析失败：{e}")))?;
        let raw_key = attr.key.as_ref();
        if raw_key.len() > MAX_OPML_ATTR_KEY_BYTES {
            return Err(ThinkingIoError::SecurityViolation(
                "OPML 属性名长度超过安全上限".to_string(),
            ));
        }
        if attr.value.len() > MAX_OPML_ATTR_VALUE_BYTES {
            return Err(ThinkingIoError::SecurityViolation(
                "OPML 单属性值体积超过安全上限".to_string(),
            ));
        }
        total_attr_bytes = total_attr_bytes
            .saturating_add(raw_key.len())
            .saturating_add(attr.value.len());
        if total_attr_bytes > MAX_OPML_TAG_ATTR_TOTAL_BYTES {
            return Err(ThinkingIoError::SecurityViolation(
                "OPML 单节点属性总体积超过安全上限".to_string(),
            ));
        }
        let key = std::str::from_utf8(raw_key)
            .map_err(|e| ThinkingIoError::InvalidPayload(format!("OPML 属性名编码非法：{e}")))?
            .to_string();
        let val = attr
            .decode_and_unescape_value(reader.decoder())
            .map_err(|e| ThinkingIoError::InvalidPayload(format!("OPML 属性转义非法：{e}")))?
            .into_owned();
        map.insert(key, val);
    }
    Ok(map)
}

fn outline_attrs_have_card_text(attrs: &HashMap<String, String>) -> bool {
    if attrs.get("_pensieve_section").map(String::as_str) == Some("reference_links") {
        return false;
    }
    attrs
        .get("text")
        .or_else(|| attrs.get("title"))
        .is_some_and(|s| !s.trim().is_empty())
}

fn contains_ascii_case_insensitive(haystack: &[u8], needle_lower: &[u8]) -> bool {
    if needle_lower.is_empty() || haystack.len() < needle_lower.len() {
        return false;
    }
    haystack
        .windows(needle_lower.len())
        .any(|win| win.eq_ignore_ascii_case(needle_lower))
}

pub fn import_opml(raw_text: &str, fallback_title: &str) -> Result<ImportedBoard, ThinkingIoError> {
    let bytes = raw_text.as_bytes();
    if contains_ascii_case_insensitive(bytes, b"<!doctype")
        || contains_ascii_case_insensitive(bytes, b"<!entity")
    {
        return Err(ThinkingIoError::SecurityViolation(
            "出于安全考虑，拒绝解析包含 DOCTYPE 或 ENTITY 声明的 XML".to_string(),
        ));
    }

    let mut reader = Reader::from_str(raw_text);
    reader.config_mut().trim_text(false);

    let mut in_head = false;
    let mut in_head_title = false;
    let mut head_title_buf = String::new();
    let mut saw_body = false;
    let mut in_body = false;
    let mut outline_stack: Vec<OpmlOutlineNode> = Vec::new();
    let mut root_outlines: Vec<OpmlOutlineNode> = Vec::new();
    let mut card_outline_count = 0usize;
    let mut aux_outline_count = 0usize;
    let mut skipped_outline_depth = 0usize;
    let mut hit_node_limit = false;

    loop {
        let ev = reader
            .read_event()
            .map_err(|e| ThinkingIoError::InvalidPayload(format!("OPML XML 解析失败：{e}")))?;
        match ev {
            Event::DocType(_) => {
                return Err(ThinkingIoError::SecurityViolation(
                    "出于安全考虑，拒绝解析包含 DOCTYPE 或 ENTITY 声明的 XML".to_string(),
                ));
            }
            Event::Start(ref e) => {
                let tag_bytes = e.name();
                let tag = std::str::from_utf8(tag_bytes.as_ref()).unwrap_or("");
                if tag.eq_ignore_ascii_case("head") {
                    in_head = true;
                } else if in_head && tag.eq_ignore_ascii_case("title") {
                    in_head_title = true;
                } else if tag.eq_ignore_ascii_case("body") {
                    saw_body = true;
                    in_body = true;
                } else if in_body && tag.eq_ignore_ascii_case("outline") {
                    if outline_stack.len() + skipped_outline_depth >= MAX_TREE_WALK_DEPTH {
                        return Err(ThinkingIoError::SecurityViolation(
                            "OPML 嵌套层级超过安全上限".to_string(),
                        ));
                    }
                    if skipped_outline_depth > 0 {
                        skipped_outline_depth += 1;
                        continue;
                    }
                    let in_ref_section = outline_stack.iter().any(|n| {
                        n.attrs.get("_pensieve_section").map(String::as_str)
                            == Some("reference_links")
                    });
                    if (!in_ref_section && card_outline_count >= MAX_IMPORT_NODES)
                        || aux_outline_count >= MAX_IMPORT_NODES
                    {
                        if card_outline_count >= MAX_IMPORT_NODES {
                            hit_node_limit = true;
                        }
                        skipped_outline_depth = 1;
                        continue;
                    }
                    let attrs = parse_outline_attrs(&reader, e)?;
                    if in_ref_section || !outline_attrs_have_card_text(&attrs) {
                        aux_outline_count += 1;
                    } else {
                        card_outline_count += 1;
                    }
                    outline_stack.push(OpmlOutlineNode {
                        attrs,
                        children: Vec::new(),
                    });
                }
            }
            Event::Empty(ref e) => {
                let tag_bytes = e.name();
                let tag = std::str::from_utf8(tag_bytes.as_ref()).unwrap_or("");
                if tag.eq_ignore_ascii_case("body") {
                    saw_body = true;
                } else if in_body && tag.eq_ignore_ascii_case("outline") {
                    if outline_stack.len() + skipped_outline_depth >= MAX_TREE_WALK_DEPTH {
                        return Err(ThinkingIoError::SecurityViolation(
                            "OPML 嵌套层级超过安全上限".to_string(),
                        ));
                    }
                    if skipped_outline_depth > 0 {
                        continue;
                    }
                    let in_ref_section = outline_stack.iter().any(|n| {
                        n.attrs.get("_pensieve_section").map(String::as_str)
                            == Some("reference_links")
                    });
                    if (!in_ref_section && card_outline_count >= MAX_IMPORT_NODES)
                        || aux_outline_count >= MAX_IMPORT_NODES
                    {
                        if card_outline_count >= MAX_IMPORT_NODES {
                            hit_node_limit = true;
                        }
                        continue;
                    }
                    let attrs = parse_outline_attrs(&reader, e)?;
                    if in_ref_section {
                        aux_outline_count += 1;
                    } else if outline_attrs_have_card_text(&attrs) {
                        card_outline_count += 1;
                    } else {
                        // Self-closing `<outline />` with empty text cannot have children and produces no card.
                        aux_outline_count += 1;
                        continue;
                    }
                    let leaf = OpmlOutlineNode {
                        attrs,
                        children: Vec::new(),
                    };
                    if let Some(parent) = outline_stack.last_mut() {
                        parent.children.push(leaf);
                    } else {
                        root_outlines.push(leaf);
                    }
                }
            }
            Event::Text(e) if in_head_title => {
                let txt = e.decode().map_err(|err| {
                    ThinkingIoError::InvalidPayload(format!("OPML 标题文本编码错误：{err}"))
                })?;
                if head_title_buf.len() < MAX_OPML_HEAD_TITLE_BYTES {
                    let rem = MAX_OPML_HEAD_TITLE_BYTES - head_title_buf.len();
                    let clipped: String = txt.chars().take(rem).collect();
                    head_title_buf.push_str(&clipped);
                }
            }
            Event::GeneralRef(e) => {
                let entity_name = e.decode().map_err(|err| {
                    ThinkingIoError::InvalidPayload(format!("OPML 实体引用编码错误：{err}"))
                })?;
                let ch = match entity_name.as_ref() {
                    "lt" => "<",
                    "gt" => ">",
                    "amp" => "&",
                    "quot" => "\"",
                    "apos" => "'",
                    other if other.starts_with('#') => {
                        let code = if let Some(hex) = other
                            .strip_prefix("#x")
                            .or_else(|| other.strip_prefix("#X"))
                        {
                            u32::from_str_radix(hex, 16).ok()
                        } else {
                            other.strip_prefix('#').and_then(|d| d.parse::<u32>().ok())
                        };
                        if let Some(ch_val) = code.and_then(char::from_u32) {
                            if in_head_title && head_title_buf.len() < MAX_OPML_HEAD_TITLE_BYTES {
                                head_title_buf.push(ch_val);
                            }
                            continue;
                        }
                        return Err(ThinkingIoError::InvalidPayload(format!(
                            "非法 XML 字符实体：&{other};"
                        )));
                    }
                    other => {
                        return Err(ThinkingIoError::SecurityViolation(format!(
                            "拒绝展开自定义 XML 实体：&{other};"
                        )));
                    }
                };
                if in_head_title && head_title_buf.len() < MAX_OPML_HEAD_TITLE_BYTES {
                    head_title_buf.push_str(ch);
                }
            }
            Event::End(ref e) => {
                let tag_bytes = e.name();
                let tag = std::str::from_utf8(tag_bytes.as_ref()).unwrap_or("");
                if tag.eq_ignore_ascii_case("head") {
                    in_head = false;
                    in_head_title = false;
                } else if tag.eq_ignore_ascii_case("title") {
                    in_head_title = false;
                } else if tag.eq_ignore_ascii_case("body") {
                    in_body = false;
                } else if in_body && tag.eq_ignore_ascii_case("outline") {
                    if skipped_outline_depth > 0 {
                        skipped_outline_depth -= 1;
                    } else if let Some(finished) = outline_stack.pop() {
                        if let Some(parent) = outline_stack.last_mut() {
                            parent.children.push(finished);
                        } else {
                            root_outlines.push(finished);
                        }
                    }
                }
            }
            Event::Eof => break,
            _ => {}
        }
    }

    if !saw_body {
        return Err(ThinkingIoError::InvalidPayload(
            "OPML 缺少 <body> 节点".to_string(),
        ));
    }

    let title = {
        let t = truncate_with_ellipsis(head_title_buf.trim(), 120);
        if t.is_empty() {
            fallback_title.to_string()
        } else {
            t
        }
    };

    let mut nodes: Vec<Map<String, Value>> = Vec::new();
    let mut edges: Vec<Map<String, Value>> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    let mut id_map: HashMap<String, String> = HashMap::new();
    let mut id_ref_edges: Vec<(String, String, String)> = Vec::new();
    let mut label_ref_edges: Vec<(String, String, String)> = Vec::new();

    #[allow(clippy::too_many_arguments)]
    fn walk_outline(
        el: &OpmlOutlineNode,
        parent_id: Option<&str>,
        depth: usize,
        nodes: &mut Vec<Map<String, Value>>,
        edges: &mut Vec<Map<String, Value>>,
        seen: &mut HashSet<String>,
        id_map: &mut HashMap<String, String>,
        id_ref_edges: &mut Vec<(String, String, String)>,
        label_ref_edges: &mut Vec<(String, String, String)>,
    ) {
        if nodes.len() >= MAX_IMPORT_NODES || depth >= MAX_TREE_WALK_DEPTH {
            return;
        }
        if el.attrs.get("_pensieve_section").map(String::as_str) == Some("reference_links") {
            for ref_el in &el.children {
                let src_raw = ref_el.attrs.get("_from").map_or("", String::as_str).trim();
                let dst_raw = ref_el.attrs.get("_to").map_or("", String::as_str).trim();
                let rel_raw = ref_el
                    .attrs
                    .get("_relation")
                    .map_or("关联引用", String::as_str)
                    .trim();
                if !src_raw.is_empty() && !dst_raw.is_empty() {
                    id_ref_edges.push((
                        src_raw.to_string(),
                        dst_raw.to_string(),
                        if rel_raw.is_empty() {
                            "关联引用".to_string()
                        } else {
                            rel_raw.to_string()
                        },
                    ));
                    continue;
                }
                let ref_text = ref_el.attrs.get("text").map_or("", String::as_str).trim();
                let bullet = format!("- {ref_text}");
                if let Some(caps) = md_ref_edge_line_re().captures(&bullet) {
                    let s1 = caps.get(1).map_or("", |m| m.as_str()).trim().to_string();
                    let rel = caps.get(2).map_or("", |m| m.as_str()).trim().to_string();
                    let s2 = caps.get(3).map_or("", |m| m.as_str()).trim().to_string();
                    label_ref_edges.push((s1, s2, rel));
                }
            }
            return;
        }

        let raw_text_attr = el
            .attrs
            .get("text")
            .or_else(|| el.attrs.get("title"))
            .map_or("", String::as_str)
            .trim();
        let note_attr = el
            .attrs
            .get("_note")
            .or_else(|| el.attrs.get("note"))
            .map(|s| s.trim())
            .filter(|s| !s.is_empty());
        let explicit_opml_kind = el
            .attrs
            .get("_kind")
            .or_else(|| el.attrs.get("pensieve_kind"))
            .map(|s| s.trim().to_ascii_lowercase())
            .filter(|s| VALID_CARD_KINDS.contains(&s.as_str()));
        let explicit_dev_status = el
            .attrs
            .get("_dev_status")
            .or_else(|| el.attrs.get("pensieve_dev_status"))
            .map(|s| s.trim().to_ascii_lowercase())
            .filter(|s| VALID_DEV_STATUSES.contains(&s.as_str()));

        let (next_parent, next_depth) = if !raw_text_attr.is_empty() {
            let default_kind = if depth == 0 { "issue" } else { "fact" };
            let (p_kind, clean_label, p_tag, p_icon) =
                parse_card_prefix_from_text(raw_text_attr, default_kind);
            let (kind, custom_tag, custom_icon) =
                apply_explicit_kind(&p_kind, p_tag, p_icon, explicit_opml_kind.as_deref());
            let (note, extracted_latex, extracted_ai_review) = if el
                .attrs
                .get("_pensieve_structured_notes")
                .map(String::as_str)
                == Some("1")
            {
                let nt = el
                    .attrs
                    .get("_raw_note")
                    .map(|s| s.trim())
                    .filter(|s| !s.is_empty())
                    .map(str::to_string);
                let ltx = {
                    let c = clean_latex(el.attrs.get("_latex").map(String::as_str));
                    if c.is_empty() {
                        None
                    } else {
                        Some(c)
                    }
                };
                let air = {
                    let c = clean_ai_review_text(el.attrs.get("_ai_review").map(String::as_str));
                    if c.is_empty() {
                        None
                    } else {
                        Some(c)
                    }
                };
                (nt, ltx, air)
            } else {
                extract_note_latex_and_ai_review(note_attr)
            };

            let orig_id = el.attrs.get("id").map_or("", String::as_str).trim();
            let nid = dedupe_node_id(Some(orig_id), seen, "o");
            if !orig_id.is_empty() {
                id_map.insert(orig_id.to_string(), nid.clone());
            }
            nodes.push(make_node(
                &nid,
                &kind,
                &clean_label,
                parent_id,
                custom_tag.as_deref(),
                custom_icon.as_deref(),
                note.as_deref(),
                extracted_ai_review.as_deref(),
                extracted_latex.as_deref(),
                false,
                None,
                None,
                "node_input",
                "committed",
                explicit_dev_status.as_deref(),
            ));
            if let Some(pid) = parent_id {
                edges.push(make_edge(pid, &nid, "展开", "tree", None));
            }
            (Some(nid), depth + 1)
        } else {
            (parent_id.map(str::to_string), depth)
        };

        for child in &el.children {
            walk_outline(
                child,
                next_parent.as_deref(),
                next_depth,
                nodes,
                edges,
                seen,
                id_map,
                id_ref_edges,
                label_ref_edges,
            );
        }
    }

    for outline in &root_outlines {
        walk_outline(
            outline,
            None,
            0,
            &mut nodes,
            &mut edges,
            &mut seen,
            &mut id_map,
            &mut id_ref_edges,
            &mut label_ref_edges,
        );
    }

    if nodes.is_empty() {
        return Err(ThinkingIoError::InvalidPayload(
            "OPML 中未找到 <outline> 节点".to_string(),
        ));
    }

    for (src_raw, dst_raw, rel) in id_ref_edges {
        if let (Some(src_id), Some(dst_id)) = (id_map.get(&src_raw), id_map.get(&dst_raw)) {
            if src_id != dst_id {
                edges.push(make_edge(src_id, dst_id, &rel, "reference_link", None));
            }
        }
    }
    if !label_ref_edges.is_empty() {
        let mut id_by_label: HashMap<String, String> = HashMap::new();
        for n in &nodes {
            if let (Some(lbl), Some(nid)) = (
                n.get("label").and_then(Value::as_str),
                n.get("id").and_then(Value::as_str),
            ) {
                id_by_label
                    .entry(lbl.to_string())
                    .or_insert_with(|| nid.to_string());
            }
        }
        for (src_lbl, dst_lbl, rel) in label_ref_edges {
            if let (Some(src_id), Some(dst_id)) =
                (id_by_label.get(&src_lbl), id_by_label.get(&dst_lbl))
            {
                if src_id != dst_id {
                    edges.push(make_edge(src_id, dst_id, &rel, "reference_link", None));
                }
            }
        }
    }

    let mut warnings = Vec::new();
    if hit_node_limit {
        warnings.push(format!("OPML 节点数超过 {MAX_IMPORT_NODES} 上限，已截断"));
    }

    Ok(ImportedBoard {
        title,
        body: String::new(),
        graph: enforce_single_tree_parent(nodes, edges),
        source_format: ImportFormat::Opml,
        mood: None,
        energy: None,
        suggest_ai_extract: false,
        warnings,
    })
}

pub fn import_board_payload(
    filename: Option<&str>,
    fmt: Option<&str>,
    content_text: Option<&str>,
    content_base64: Option<&str>,
) -> Result<ImportedBoard, ThinkingIoError> {
    let fallback_title = strip_ext(filename.unwrap_or(""));
    let raw_bytes: Option<Vec<u8>> = match content_base64 {
        Some(b64) if !b64.trim().is_empty() => {
            let trimmed_b64 = b64.trim();
            if trimmed_b64.len() > MAX_ARCHIVE_BYTES.div_ceil(3) * 4 + 4096 {
                return Err(ThinkingIoError::SecurityViolation(
                    "上传文件超过 16 MiB 上限".to_string(),
                ));
            }
            let decoded = BASE64_STD
                .decode(trimmed_b64)
                .map_err(|_| ThinkingIoError::InvalidPayload("Base64 文件内容非法".to_string()))?;
            if decoded.len() > MAX_ARCHIVE_BYTES {
                return Err(ThinkingIoError::SecurityViolation(
                    "上传文件超过 16 MiB 上限".to_string(),
                ));
            }
            Some(decoded)
        }
        _ => None,
    };

    if let Some(txt) = content_text {
        if txt.len() > MAX_ARCHIVE_BYTES {
            return Err(ThinkingIoError::SecurityViolation(
                "上传文本文件超过 16 MiB 上限".to_string(),
            ));
        }
    }
    let clean_content_text = content_text.map(|txt| txt.strip_prefix('\u{feff}').unwrap_or(txt));
    let sniff_text = clean_content_text.or_else(|| {
        raw_bytes
            .as_deref()
            .and_then(|b| std::str::from_utf8(b).ok())
            .map(|s| s.strip_prefix('\u{feff}').unwrap_or(s))
    });

    let resolved_fmt = match fmt.map(str::trim).filter(|s| !s.is_empty()) {
        None => detect_import_format(filename, sniff_text)?,
        Some(f) if f.eq_ignore_ascii_case("auto") => detect_import_format(filename, sniff_text)?,
        Some(f) => ImportFormat::from_str(f)?,
    };

    let resolve_text = || -> Result<&str, ThinkingIoError> {
        if let Some(txt) = clean_content_text {
            Ok(txt)
        } else if let Some(ref bytes) = raw_bytes {
            let utf8 = std::str::from_utf8(bytes).map_err(|_| {
                ThinkingIoError::InvalidPayload("文本文件必须使用 UTF-8 编码".to_string())
            })?;
            Ok(utf8.strip_prefix('\u{feff}').unwrap_or(utf8))
        } else {
            Err(ThinkingIoError::MissingContent(
                "缺少导入文件内容".to_string(),
            ))
        }
    };

    match resolved_fmt {
        ImportFormat::Xmind => {
            let Some(bytes) = raw_bytes else {
                return Err(ThinkingIoError::MissingContent(
                    "XMind 文件必须以二进制 Base64 传入".to_string(),
                ));
            };
            import_xmind_bytes(&bytes, &fallback_title)
        }
        ImportFormat::Json => import_native_json(resolve_text()?, &fallback_title),
        ImportFormat::Md => import_markdown(resolve_text()?, &fallback_title),
        ImportFormat::Canvas => import_canvas(resolve_text()?, &fallback_title),
        ImportFormat::Opml => import_opml(resolve_text()?, &fallback_title),
    }
}
