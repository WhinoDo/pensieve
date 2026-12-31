use crate::common::{
    build_children_index, canvas_color_for_kind, clamp_coord, clean_ai_review_text, clean_latex,
    dev_status_export_label, emoji_to_kind, escape_xml, escape_xml_attr, filter_graph_for_export,
    kind_emoji, kind_tag, md_ai_review_line_marker_re, md_ai_review_quote_re,
    md_note_line_marker_re, now_iso, resolve_node_emoji, resolve_node_tag,
    sanitize_export_filename, split_note_fields_for_export, tag_to_kind, truncate_with_ellipsis,
};
use crate::svg::export_svg;
use crate::types::{
    ExportFormat, ExportOptions, MermaidDirection, ThinkingIoError, MAX_TREE_WALK_DEPTH,
    NATIVE_SCHEMA_VERSION, VALID_CARD_KINDS, VALID_DEV_STATUSES,
};
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};
use std::io::{Cursor, Write};
use uuid::Uuid;
use zip::write::SimpleFileOptions;
use zip::{CompressionMethod, ZipWriter};

fn node_visit_key(idx: usize, nid: &str) -> String {
    if nid.is_empty() {
        format!("#idx:{idx}")
    } else {
        nid.to_string()
    }
}

fn compute_fallback_positions(nodes: &[Map<String, Value>]) -> HashMap<String, (i64, i64)> {
    let (roots, children_map) = build_children_index(nodes);
    let mut positions: HashMap<String, (i64, i64)> = HashMap::new();
    let mut visited: HashSet<String> = HashSet::new();
    let mut cursor_x: i64 = 0;
    let col_gap: i64 = 310;
    let row_gap: i64 = 170;

    #[allow(clippy::too_many_arguments)]
    fn place(
        idx: usize,
        depth: usize,
        nodes: &[Map<String, Value>],
        children_map: &HashMap<String, Vec<usize>>,
        positions: &mut HashMap<String, (i64, i64)>,
        visited: &mut HashSet<String>,
        cursor_x: &mut i64,
        col_gap: i64,
        row_gap: i64,
    ) -> i64 {
        let node = &nodes[idx];
        let nid = node.get("id").and_then(Value::as_str).unwrap_or("");
        if !visited.insert(node_visit_key(idx, nid)) {
            return positions.get(nid).map_or(*cursor_x, |p| p.0);
        }
        let explicit = match (
            node.get("x").and_then(Value::as_f64),
            node.get("y").and_then(Value::as_f64),
        ) {
            (Some(x), Some(y)) if x.is_finite() && y.is_finite() => {
                Some((clamp_coord(x).round() as i64, clamp_coord(y).round() as i64))
            }
            _ => None,
        };
        let children: Vec<usize> = if depth + 1 >= MAX_TREE_WALK_DEPTH {
            Vec::new()
        } else {
            children_map
                .get(nid)
                .into_iter()
                .flatten()
                .copied()
                .filter(|&cidx| {
                    let cid = nodes[cidx].get("id").and_then(Value::as_str).unwrap_or("");
                    !visited.contains(&node_visit_key(cidx, cid))
                })
                .collect()
        };
        let level_y = (depth as i64).saturating_mul(row_gap);
        if children.is_empty() {
            if let Some((ex, ey)) = explicit {
                positions.insert(nid.to_string(), (ex, ey));
                *cursor_x = cursor_x.saturating_add(col_gap);
                return ex;
            }
            let x = *cursor_x;
            *cursor_x = cursor_x.saturating_add(col_gap);
            positions.insert(nid.to_string(), (x, level_y));
            return x;
        }
        let child_xs: Vec<i64> = children
            .into_iter()
            .map(|cidx| {
                place(
                    cidx,
                    depth + 1,
                    nodes,
                    children_map,
                    positions,
                    visited,
                    cursor_x,
                    col_gap,
                    row_gap,
                )
            })
            .collect();
        let sum_x: i128 = child_xs.iter().map(|&v| i128::from(v)).sum();
        let center_x = (sum_x / (child_xs.len() as i128)) as i64;
        let pos = explicit.unwrap_or((center_x, level_y));
        positions.insert(nid.to_string(), pos);
        pos.0
    }

    for r_idx in roots {
        place(
            r_idx,
            0,
            nodes,
            &children_map,
            &mut positions,
            &mut visited,
            &mut cursor_x,
            col_gap,
            row_gap,
        );
    }
    positions
}

pub fn export_native_json(
    board_id: Option<&str>,
    title: &str,
    body: &str,
    graph: &Value,
    mood: Option<&str>,
    energy: Option<&str>,
    include_candidates: bool,
) -> Result<Vec<u8>, ThinkingIoError> {
    let (nodes, tree_edges, ref_edges) = filter_graph_for_export(graph, include_candidates);
    let mut all_edges: Vec<Value> = tree_edges.into_iter().map(Value::Object).collect();
    all_edges.extend(ref_edges.into_iter().map(Value::Object));
    let node_vals: Vec<Value> = nodes.into_iter().map(Value::Object).collect();

    let payload = json!({
        "schema_version": NATIVE_SCHEMA_VERSION,
        "format": "pensieve-board",
        "exported_at": now_iso(),
        "board_id": board_id,
        "title": title,
        "body": body,
        "mood": mood,
        "energy": energy,
        "graph": {
            "nodes": node_vals,
            "edges": all_edges,
        }
    });
    serde_json::to_vec_pretty(&payload)
        .map_err(|e| ThinkingIoError::InvalidPayload(format!("JSON 序列化失败：{e}")))
}

pub fn export_markdown(
    title: &str,
    body: &str,
    graph: &Value,
    include_candidates: bool,
) -> Vec<u8> {
    let (nodes, _, ref_edges) = filter_graph_for_export(graph, include_candidates);
    let (roots, children_map) = build_children_index(&nodes);
    let label_by_id: HashMap<&str, &str> = nodes
        .iter()
        .filter_map(|n| {
            Some((
                n.get("id")?.as_str()?,
                n.get("label").and_then(Value::as_str).unwrap_or(""),
            ))
        })
        .collect();

    let display_title = if title.is_empty() {
        "思考画板"
    } else {
        title
    };
    let mut lines: Vec<String> = vec![format!("# {display_title}"), String::new()];

    fn emit_node(
        idx: usize,
        depth: usize,
        nodes: &[Map<String, Value>],
        children_map: &HashMap<String, Vec<usize>>,
        visited: &mut HashSet<String>,
        lines: &mut Vec<String>,
    ) {
        if depth >= MAX_TREE_WALK_DEPTH {
            return;
        }
        let node = &nodes[idx];
        let nid = node.get("id").and_then(Value::as_str).unwrap_or("");
        if !visited.insert(node_visit_key(idx, nid)) {
            return;
        }
        let kind = node.get("kind").and_then(Value::as_str).unwrap_or("fact");
        let tag = resolve_node_tag(node);
        let emoji = resolve_node_emoji(node);
        let label = node
            .get("label")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let prefix = if emoji.is_empty() {
            format!("[{tag}] ")
        } else {
            format!("{emoji} [{tag}] ")
        };
        let marker = if kind == "action" { "- [ ] " } else { "- " };

        let inferred_kind = if let Some(mk) = tag_to_kind(&tag.to_lowercase()) {
            mk
        } else if let Some(ek) = emoji_to_kind(&emoji) {
            ek
        } else if kind == "action" && depth > 1 {
            "action"
        } else if depth == 0 {
            "issue"
        } else {
            "fact"
        };

        let mut meta_parts = Vec::new();
        if VALID_CARD_KINDS.contains(&kind) && inferred_kind != kind {
            meta_parts.push(format!("kind={kind}"));
        }
        let dev_status = node
            .get("dev_status")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if VALID_DEV_STATUSES.contains(&dev_status) {
            meta_parts.push(format!("dev_status={dev_status}"));
        }
        let meta_comment = if meta_parts.is_empty() {
            String::new()
        } else {
            format!(" <!-- pensieve:{} -->", meta_parts.join(" "))
        };

        if depth <= 1 {
            let heading_level = (depth + 2).min(6);
            lines.push(format!(
                "{} {prefix}{label}{meta_comment}",
                "#".repeat(heading_level)
            ));
        } else {
            let indent = "  ".repeat(depth - 2);
            lines.push(format!("{indent}{marker}{prefix}{label}{meta_comment}"));
        }

        let (note, latex, ai_review) = split_note_fields_for_export(node);
        if !latex.is_empty() {
            let math_indent = if depth > 1 {
                "  ".repeat(depth - 1)
            } else {
                String::new()
            };
            lines.push(format!(
                "{math_indent}$$\n{math_indent}{latex}\n{math_indent}$$"
            ));
        }

        if !note.is_empty() {
            let quote_indent = if depth > 1 {
                "  ".repeat(depth - 1)
            } else {
                String::new()
            };
            for nl in note.lines() {
                let stripped_nl = nl.trim();
                if stripped_nl.is_empty() {
                    lines.push(format!("{quote_indent}>"));
                } else if md_note_line_marker_re().is_match(stripped_nl)
                    || md_ai_review_line_marker_re().is_match(stripped_nl)
                    || md_ai_review_quote_re().is_match(stripped_nl)
                {
                    lines.push(format!(
                        "{quote_indent}> {stripped_nl} <!-- pensieve:note -->"
                    ));
                } else {
                    lines.push(format!("{quote_indent}> {stripped_nl}"));
                }
            }
        }

        if !ai_review.is_empty() {
            let quote_indent = if depth > 1 {
                "  ".repeat(depth - 1)
            } else {
                String::new()
            };
            for (r_idx, rl) in ai_review
                .lines()
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .enumerate()
            {
                if r_idx == 0 {
                    lines.push(format!(
                        "{quote_indent}> 💡 AI 评价：{rl} <!-- pensieve:ai_review -->"
                    ));
                } else {
                    lines.push(format!("{quote_indent}> {rl}"));
                }
            }
        }

        if depth <= 1 {
            lines.push(String::new());
        }

        let kids = if depth + 1 >= MAX_TREE_WALK_DEPTH {
            Vec::new()
        } else {
            children_map.get(nid).cloned().unwrap_or_default()
        };
        for &cidx in &kids {
            emit_node(cidx, depth + 1, nodes, children_map, visited, lines);
        }
        if depth <= 1 && !kids.is_empty() {
            lines.push(String::new());
        }
    }

    let mut visited = HashSet::new();
    for r_idx in roots {
        emit_node(r_idx, 0, &nodes, &children_map, &mut visited, &mut lines);
    }

    if !ref_edges.is_empty() {
        lines.push("## 跨分支关联".to_string());
        lines.push(String::new());
        for e in &ref_edges {
            let src = e.get("from").and_then(Value::as_str).unwrap_or("");
            let dst = e.get("to").and_then(Value::as_str).unwrap_or("");
            let src_label = label_by_id.get(src).copied().unwrap_or(src);
            let dst_label = label_by_id.get(dst).copied().unwrap_or(dst);
            let rel = e
                .get("relation")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .unwrap_or("关联引用");
            lines.push(format!("- {src_label} —({rel})→ {dst_label}"));
        }
        lines.push(String::new());
    }

    if !body.trim().is_empty() {
        lines.push("## 原始正文快照".to_string());
        lines.push(String::new());
        lines.push(body.trim().to_string());
        lines.push(String::new());
    }

    lines.join("\n").into_bytes()
}

fn first_non_empty_note_line(raw: Option<&str>, limit: usize) -> String {
    let Some(txt) = raw else {
        return String::new();
    };
    for line in txt.lines() {
        let s = line.trim();
        if !s.is_empty() {
            return s.chars().take(limit).collect();
        }
    }
    String::new()
}

fn format_inline_code(text: &str) -> String {
    let mut max_run = 0usize;
    let mut cur_run = 0usize;
    for ch in text.chars() {
        if ch == '`' {
            cur_run += 1;
            if cur_run > max_run {
                max_run = cur_run;
            }
        } else {
            cur_run = 0;
        }
    }
    let fence = "`".repeat(max_run + 1);
    if text.starts_with('`')
        || text.ends_with('`')
        || (text.starts_with(' ') && text.ends_with(' '))
    {
        format!("{fence} {text} {fence}")
    } else {
        format!("{fence}{text}{fence}")
    }
}

pub fn export_research_dossier(
    title: &str,
    body: &str,
    graph: &Value,
    references: Option<&[Value]>,
    mood: Option<&str>,
    energy: Option<&str>,
    include_candidates: bool,
) -> Vec<u8> {
    let (nodes, tree_edges, ref_edges) = filter_graph_for_export(graph, include_candidates);
    let (roots, children_map) = build_children_index(&nodes);
    let node_by_id: HashMap<&str, &Map<String, Value>> = nodes
        .iter()
        .filter_map(|n| Some((n.get("id")?.as_str()?, n)))
        .collect();

    let mut downstream: HashMap<String, Vec<String>> = HashMap::new();
    for n in &nodes {
        let nid = n.get("id").and_then(Value::as_str).unwrap_or("");
        let pid = n.get("parent_id").and_then(Value::as_str).unwrap_or("");
        if !pid.is_empty() && node_by_id.contains_key(pid) && pid != nid {
            downstream
                .entry(pid.to_string())
                .or_default()
                .push(nid.to_string());
        }
    }
    for e in tree_edges.iter().chain(ref_edges.iter()) {
        let src = e.get("from").and_then(Value::as_str).unwrap_or("");
        let dst = e.get("to").and_then(Value::as_str).unwrap_or("");
        if node_by_id.contains_key(src) && node_by_id.contains_key(dst) && src != dst {
            downstream
                .entry(src.to_string())
                .or_default()
                .push(dst.to_string());
        }
    }

    let mut open_issue_ids: HashSet<String> = HashSet::new();
    for n in &nodes {
        if n.get("stage").and_then(Value::as_str) == Some("candidate")
            || n.get("kind").and_then(Value::as_str) != Some("issue")
        {
            continue;
        }
        let start_id = n.get("id").and_then(Value::as_str).unwrap_or("");
        let mut visited: HashSet<String> = HashSet::new();
        visited.insert(start_id.to_string());
        let mut stack: Vec<String> = downstream.get(start_id).cloned().unwrap_or_default();
        let mut resolved = false;
        while let Some(curr_id) = stack.pop() {
            if !visited.insert(curr_id.clone()) {
                continue;
            }
            let Some(curr) = node_by_id.get(curr_id.as_str()) else {
                continue;
            };
            let is_cand = curr.get("stage").and_then(Value::as_str) == Some("candidate");
            let k = curr.get("kind").and_then(Value::as_str).unwrap_or("");
            if !is_cand && (k == "conclusion" || k == "action") {
                resolved = true;
                break;
            }
            if let Some(nexts) = downstream.get(&curr_id) {
                for nxt in nexts {
                    if !visited.contains(nxt) {
                        stack.push(nxt.clone());
                    }
                }
            }
        }
        if !resolved {
            open_issue_ids.insert(start_id.to_string());
        }
    }

    let mut footnote_defs: Vec<(String, String)> = Vec::new();
    let mut node_footnotes: HashMap<String, Vec<String>> = HashMap::new();
    let mut ref_fn_by_key: HashMap<(String, String), String> = HashMap::new();
    let mut distinct_ref_docs: HashSet<String> = HashSet::new();
    let mut ref_counter = 0usize;
    let mut ev_counter = 0usize;

    for ref_val in references.unwrap_or(&[]) {
        let Some(robj) = ref_val.as_object() else {
            continue;
        };
        let nid = robj
            .get("node_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if nid.is_empty() || !node_by_id.contains_key(nid) {
            continue;
        }
        let doc_id = robj
            .get("doc_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let raw_t = robj
            .get("title")
            .and_then(Value::as_str)
            .filter(|s| !s.trim().is_empty())
            .unwrap_or(if doc_id.is_empty() {
                "参考文献"
            } else {
                doc_id
            });
        let doc_title = raw_t.split_whitespace().collect::<Vec<_>>().join(" ");
        let quote_raw = robj
            .get("anchor_quote")
            .and_then(Value::as_str)
            .unwrap_or("")
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ");
        let kb_label = match robj
            .get("kb_mode")
            .and_then(Value::as_str)
            .unwrap_or("context")
        {
            "context" => "全局常驻",
            "sidecar" => "按需旁路",
            "off" => "仅存档",
            _ => "资料库",
        };
        let doc_key = if doc_id.is_empty() {
            doc_title.clone()
        } else {
            doc_id.to_string()
        };
        distinct_ref_docs.insert(doc_key.clone());
        let dedup_key = (doc_key, quote_raw.chars().take(160).collect::<String>());
        let fn_id = ref_fn_by_key
            .entry(dedup_key)
            .or_insert_with(|| {
                ref_counter += 1;
                let fid = format!("ref-{ref_counter}");
                let mut desc = format!("**《{doc_title}》**（{kb_label}）");
                if !quote_raw.is_empty() {
                    desc.push_str(&format!(
                        " — 原文摘录：“{}”",
                        truncate_with_ellipsis(&quote_raw, 180)
                    ));
                }
                footnote_defs.push((fid.clone(), desc));
                fid
            })
            .clone();
        let bucket = node_footnotes.entry(nid.to_string()).or_default();
        if !bucket.contains(&fn_id) {
            bucket.push(fn_id);
        }
    }

    for n in &nodes {
        let nid = n.get("id").and_then(Value::as_str).unwrap_or("");
        let kind = n.get("kind").and_then(Value::as_str).unwrap_or("fact");
        if kind == "source" {
            let src_title = n
                .get("label")
                .and_then(Value::as_str)
                .unwrap_or("外部参考文献")
                .split_whitespace()
                .collect::<Vec<_>>()
                .join(" ");
            let doc_k = format!("src:{src_title}");
            distinct_ref_docs.insert(doc_k.clone());
            let note_raw = n.get("note").and_then(Value::as_str).unwrap_or("");
            let dedup_key = (doc_k, note_raw.chars().take(120).collect::<String>());
            let fn_id = ref_fn_by_key
                .entry(dedup_key)
                .or_insert_with(|| {
                    ref_counter += 1;
                    let fid = format!("ref-{ref_counter}");
                    let note_excerpt = note_raw.split_whitespace().collect::<Vec<_>>().join(" ");
                    let mut desc = format!("**《{src_title}》**（文献源节点）");
                    if !note_excerpt.is_empty() {
                        desc.push_str(&format!(
                            " — “{}”",
                            truncate_with_ellipsis(&note_excerpt, 160)
                        ));
                    }
                    footnote_defs.push((fid.clone(), desc));
                    fid
                })
                .clone();
            let bucket = node_footnotes.entry(nid.to_string()).or_default();
            if !bucket.contains(&fn_id) {
                bucket.push(fn_id);
            }
        }

        if let Some(ev) = n.get("evidence").and_then(Value::as_object) {
            if let Some(q) = ev
                .get("quote")
                .and_then(Value::as_str)
                .filter(|s| !s.trim().is_empty())
            {
                let ev_quote = q.split_whitespace().collect::<Vec<_>>().join(" ");
                let src_label = match ev
                    .get("source_type")
                    .and_then(Value::as_str)
                    .unwrap_or("diary_body")
                {
                    "inbox_doc" => "挂载文献切片",
                    "node_note" => "卡片备注切片",
                    _ => "思考原文锚点",
                };
                let span_txt = match (
                    ev.get("start").and_then(Value::as_i64),
                    ev.get("end").and_then(Value::as_i64),
                ) {
                    (Some(s), Some(e)) => format!(" `[{s}..{e})`"),
                    _ => String::new(),
                };
                ev_counter += 1;
                let fid = format!("ev-{ev_counter}");
                footnote_defs.push((
                    fid.clone(),
                    format!(
                        "{src_label}{span_txt} — “{}”",
                        truncate_with_ellipsis(&ev_quote, 180)
                    ),
                ));
                node_footnotes.entry(nid.to_string()).or_default().push(fid);
            }
        }
    }

    let fn_suffix = |nid: &str| -> String {
        match node_footnotes.get(nid) {
            Some(fns) if !fns.is_empty() => {
                let mut s = String::from(" ");
                for fid in fns {
                    s.push_str(&format!("[^{fid}]"));
                }
                s
            }
            _ => String::new(),
        }
    };

    let conclusions: Vec<&Map<String, Value>> = nodes
        .iter()
        .filter(|n| {
            n.get("stage").and_then(Value::as_str) != Some("candidate")
                && n.get("kind").and_then(Value::as_str) == Some("conclusion")
        })
        .collect();
    let formulas: Vec<&Map<String, Value>> = nodes
        .iter()
        .filter(|n| {
            n.get("stage").and_then(Value::as_str) != Some("candidate")
                && !clean_latex(n.get("latex").and_then(Value::as_str)).is_empty()
        })
        .collect();
    let open_issues: Vec<&Map<String, Value>> = nodes
        .iter()
        .filter(|n| open_issue_ids.contains(n.get("id").and_then(Value::as_str).unwrap_or("")))
        .collect();
    let actions: Vec<&Map<String, Value>> = nodes
        .iter()
        .filter(|n| {
            n.get("stage").and_then(Value::as_str) != Some("candidate")
                && n.get("kind").and_then(Value::as_str) == Some("action")
        })
        .collect();
    let pitfalls: Vec<&Map<String, Value>> = nodes
        .iter()
        .filter(|n| {
            let nid = n.get("id").and_then(Value::as_str).unwrap_or("");
            let ds = n.get("dev_status").and_then(Value::as_str).unwrap_or("");
            matches!(ds, "pitfall" | "open" | "investigating") && !open_issue_ids.contains(nid)
        })
        .collect();

    let clean_title = if title.trim().is_empty() {
        "思考画板研究汇编"
    } else {
        title.trim()
    };
    let mut lines: Vec<String> = vec![
        format!("# {clean_title}"),
        String::new(),
        format!(
            "> **Pensieve 研究与排障汇编** · 语义卡片 **{}** 张 · 核心结论 **{}** 条 · 公式推导 **{}** 处 · 待闭环议题 **{}** 项 · 参考文献 **{}** 篇",
            nodes.len(),
            conclusions.len(),
            formulas.len(),
            open_issues.len(),
            distinct_ref_docs.len()
        ),
    ];
    if mood.is_some() || energy.is_some() {
        let mut meta_bits = Vec::new();
        if let Some(m) = mood.filter(|s| !s.is_empty()) {
            meta_bits.push(format!("状态：{m}"));
        }
        if let Some(e) = energy.filter(|s| !s.is_empty()) {
            meta_bits.push(format!("精力：{e}"));
        }
        if !meta_bits.is_empty() {
            lines.push(format!("> {}", meta_bits.join(" · ")));
        }
    }
    lines.push(String::new());

    if !conclusions.is_empty() || !formulas.is_empty() {
        lines.push("## 一、核心结论与公式速览".to_string());
        lines.push(String::new());
        for c_node in &conclusions {
            let cid = c_node.get("id").and_then(Value::as_str).unwrap_or("");
            let tag = resolve_node_tag(c_node);
            let lbl = c_node
                .get("label")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim();
            lines.push(format!("- 💡 **[{tag}]** {lbl}{}", fn_suffix(cid)));
            let c_ltx = clean_latex(c_node.get("latex").and_then(Value::as_str));
            if !c_ltx.is_empty() {
                lines.push("  $$".to_string());
                for fl in c_ltx.lines() {
                    lines.push(format!("  {fl}"));
                }
                lines.push("  $$".to_string());
            }
            let ai_rev = clean_ai_review_text(c_node.get("ai_review").and_then(Value::as_str));
            if !ai_rev.is_empty() {
                lines.push(format!("  > 审视提示：{ai_rev}"));
            }
        }
        for f_node in &formulas {
            if f_node.get("kind").and_then(Value::as_str) == Some("conclusion") {
                continue;
            }
            let fid = f_node.get("id").and_then(Value::as_str).unwrap_or("");
            let f_ltx = clean_latex(f_node.get("latex").and_then(Value::as_str));
            if f_ltx.is_empty() {
                continue;
            }
            let tag = resolve_node_tag(f_node);
            let lbl = f_node
                .get("label")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim();
            lines.push(format!("- ∑ **[{tag}]** {lbl}{}", fn_suffix(fid)));
            lines.push("  $$".to_string());
            for fl in f_ltx.lines() {
                lines.push(format!("  {fl}"));
            }
            lines.push("  $$".to_string());
        }
        lines.push(String::new());
    }

    if !open_issues.is_empty() || !pitfalls.is_empty() || !actions.is_empty() {
        lines.push("## 二、待闭环议题与行动清单".to_string());
        lines.push(String::new());
        for oi in &open_issues {
            let oid = oi.get("id").and_then(Value::as_str).unwrap_or("");
            let lbl = oi.get("label").and_then(Value::as_str).unwrap_or("").trim();
            lines.push(format!("- [ ] ⚠️ **[待闭环议题]** {lbl}{}", fn_suffix(oid)));
        }
        for pf in &pitfalls {
            let pid = pf.get("id").and_then(Value::as_str).unwrap_or("");
            let ds = pf.get("dev_status").and_then(Value::as_str).unwrap_or("");
            let st_badge = dev_status_export_label(ds).unwrap_or("排查项");
            let note_first = first_non_empty_note_line(pf.get("note").and_then(Value::as_str), 80);
            let note_tail = if note_first.is_empty() {
                String::new()
            } else {
                format!("（{}）", format_inline_code(&note_first))
            };
            let lbl = pf.get("label").and_then(Value::as_str).unwrap_or("").trim();
            lines.push(format!(
                "- [ ] **[{st_badge}]** {lbl}{note_tail}{}",
                fn_suffix(pid)
            ));
        }
        for act in &actions {
            let aid = act.get("id").and_then(Value::as_str).unwrap_or("");
            let done = if act.get("dev_status").and_then(Value::as_str) == Some("verified") {
                "[x]"
            } else {
                "[ ]"
            };
            let lbl = act
                .get("label")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim();
            lines.push(format!("- {done} ✅ **[行动]** {lbl}{}", fn_suffix(aid)));
        }
        lines.push(String::new());
    }

    if !roots.is_empty() {
        lines.push("## 三、完整论证与推导脉络".to_string());
        lines.push(String::new());

        #[allow(clippy::too_many_arguments)]
        fn emit_dossier_node(
            idx: usize,
            depth: usize,
            nodes: &[Map<String, Value>],
            children_map: &HashMap<String, Vec<usize>>,
            open_issue_ids: &HashSet<String>,
            fn_suffix: &dyn Fn(&str) -> String,
            visited: &mut HashSet<String>,
            lines: &mut Vec<String>,
        ) {
            if depth >= MAX_TREE_WALK_DEPTH {
                return;
            }
            let node = &nodes[idx];
            let nid = node.get("id").and_then(Value::as_str).unwrap_or("");
            if !visited.insert(node_visit_key(idx, nid)) {
                return;
            }
            let kind = node.get("kind").and_then(Value::as_str).unwrap_or("fact");
            let tag = resolve_node_tag(node);
            let emoji = resolve_node_emoji(node);
            let label = node
                .get("label")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim();
            let dev_st = node
                .get("dev_status")
                .and_then(Value::as_str)
                .and_then(dev_status_export_label)
                .unwrap_or("");
            let open_flag = if open_issue_ids.contains(nid) {
                " · ⚠️ 待闭环"
            } else {
                ""
            };
            let dev_flag = if dev_st.is_empty() {
                String::new()
            } else {
                format!(" · {dev_st}")
            };
            let badge_core = format!("{emoji} [{tag}{dev_flag}{open_flag}]")
                .trim()
                .to_string();

            if depth == 0 {
                lines.push(format!("### {badge_core} {label}{}", fn_suffix(nid)));
            } else {
                let indent = "  ".repeat(depth - 1);
                let marker = if kind == "action" { "- [ ] " } else { "- " };
                lines.push(format!(
                    "{indent}{marker}**{badge_core}** {label}{}",
                    fn_suffix(nid)
                ));
            }

            let indent_inner = "  ".repeat(depth);
            let ltx = clean_latex(node.get("latex").and_then(Value::as_str));
            if !ltx.is_empty() {
                lines.push(format!("{indent_inner}$$"));
                for ml in ltx.lines() {
                    lines.push(format!("{indent_inner}{ml}"));
                }
                lines.push(format!("{indent_inner}$$"));
            }
            if let Some(note) = node
                .get("note")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
            {
                for nl in note.lines() {
                    if !nl.trim().is_empty() {
                        lines.push(format!("{indent_inner}> {}", nl.trim()));
                    }
                }
            }
            let ai_rev = clean_ai_review_text(node.get("ai_review").and_then(Value::as_str));
            if !ai_rev.is_empty() {
                lines.push(format!("{indent_inner}> 💡 审视提示：{ai_rev}"));
            }

            if depth == 0 {
                lines.push(String::new());
            }
            let kids = if depth + 1 >= MAX_TREE_WALK_DEPTH {
                Vec::new()
            } else {
                children_map.get(nid).cloned().unwrap_or_default()
            };
            for &cidx in &kids {
                emit_dossier_node(
                    cidx,
                    depth + 1,
                    nodes,
                    children_map,
                    open_issue_ids,
                    fn_suffix,
                    visited,
                    lines,
                );
            }
            if depth == 0 && !kids.is_empty() {
                lines.push(String::new());
            }
        }

        let mut visited_dossier = HashSet::new();
        for r_idx in roots {
            emit_dossier_node(
                r_idx,
                0,
                &nodes,
                &children_map,
                &open_issue_ids,
                &fn_suffix,
                &mut visited_dossier,
                &mut lines,
            );
        }
    }

    if !ref_edges.is_empty() {
        lines.push("### 跨分支关联与佐证".to_string());
        lines.push(String::new());
        for e in &ref_edges {
            let src = e.get("from").and_then(Value::as_str).unwrap_or("");
            let dst = e.get("to").and_then(Value::as_str).unwrap_or("");
            let (Some(src_n), Some(dst_n)) = (node_by_id.get(src), node_by_id.get(dst)) else {
                continue;
            };
            let rel = e
                .get("relation")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .unwrap_or("关联佐证");
            lines.push(format!(
                "- {} —（*{rel}*）→ {}",
                src_n.get("label").and_then(Value::as_str).unwrap_or(""),
                dst_n.get("label").and_then(Value::as_str).unwrap_or("")
            ));
        }
        lines.push(String::new());
    }

    if !body.trim().is_empty() {
        lines.push("## 四、原始思考正文快照".to_string());
        lines.push(String::new());
        lines.push(body.trim().to_string());
        lines.push(String::new());
    }

    if !footnote_defs.is_empty() {
        let sec_num = if body.trim().is_empty() { "四" } else { "五" };
        lines.push(format!("## {sec_num}、参考文献与原文证据索引"));
        lines.push(String::new());
        for (fid, ftxt) in footnote_defs {
            lines.push(format!("[^{fid}]: {ftxt}"));
        }
        lines.push(String::new());
    }

    lines.join("\n").into_bytes()
}

pub fn export_xmind_bytes(
    title: &str,
    graph: &Value,
    include_candidates: bool,
) -> Result<Vec<u8>, ThinkingIoError> {
    let (nodes, _, ref_edges) = filter_graph_for_export(graph, include_candidates);
    let (roots, children_map) = build_children_index(&nodes);

    fn to_topic(
        idx: usize,
        depth: usize,
        nodes: &[Map<String, Value>],
        children_map: &HashMap<String, Vec<usize>>,
        visited: &mut HashSet<String>,
    ) -> Option<Value> {
        if depth >= MAX_TREE_WALK_DEPTH {
            return None;
        }
        let node = &nodes[idx];
        let nid = node.get("id").and_then(Value::as_str).unwrap_or("");
        if !visited.insert(node_visit_key(idx, nid)) {
            return None;
        }
        let kind = node.get("kind").and_then(Value::as_str).unwrap_or("fact");
        let base_tag = kind_tag(kind);
        let tag = resolve_node_tag(node);
        let emoji = resolve_node_emoji(node);
        let default_emoji = kind_emoji(kind);
        let raw_lbl = node
            .get("label")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .unwrap_or("未命名节点");
        let title_str = if !emoji.is_empty() && emoji != default_emoji {
            format!("{emoji} {raw_lbl}")
        } else {
            raw_lbl.to_string()
        };
        let labels_out = if tag == base_tag {
            vec![Value::String(tag)]
        } else {
            vec![Value::String(tag), Value::String(base_tag.to_string())]
        };

        let mut topic = Map::new();
        topic.insert("id".to_string(), Value::String(nid.to_string()));
        topic.insert("title".to_string(), Value::String(title_str));
        topic.insert("labels".to_string(), Value::Array(labels_out));

        let dev_status = node
            .get("dev_status")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if VALID_DEV_STATUSES.contains(&dev_status) {
            topic.insert(
                "pensieve_dev_status".to_string(),
                Value::String(dev_status.to_string()),
            );
        }

        let (raw_note, raw_latex, ai_review_clean) = split_note_fields_for_export(node);
        let mut note_parts = Vec::new();
        if !raw_latex.is_empty() {
            note_parts.push(format!("公式：$${raw_latex}$$"));
        }
        if !raw_note.is_empty() {
            note_parts.push(raw_note.clone());
        }
        if !ai_review_clean.is_empty() {
            note_parts.push(format!("AI 评价：{ai_review_clean}"));
        }
        if !note_parts.is_empty() {
            topic.insert(
                "notes".to_string(),
                json!({ "plain": { "content": note_parts.join("\n\n") } }),
            );
            topic.insert("pensieve_structured_notes".to_string(), Value::Bool(true));
            if !raw_note.is_empty() {
                topic.insert("pensieve_note".to_string(), Value::String(raw_note));
            }
            if !raw_latex.is_empty() {
                topic.insert("pensieve_latex".to_string(), Value::String(raw_latex));
            }
            if !ai_review_clean.is_empty() {
                topic.insert(
                    "pensieve_ai_review".to_string(),
                    Value::String(ai_review_clean),
                );
            }
        }

        if depth + 1 < MAX_TREE_WALK_DEPTH {
            if let Some(kids) = children_map.get(nid) {
                if !kids.is_empty() {
                    let attached: Vec<Value> = kids
                        .iter()
                        .filter_map(|&cidx| to_topic(cidx, depth + 1, nodes, children_map, visited))
                        .collect();
                    if !attached.is_empty() {
                        topic.insert("children".to_string(), json!({ "attached": attached }));
                    }
                }
            }
        }
        Some(Value::Object(topic))
    }

    let display_title = if title.is_empty() {
        "思考画板"
    } else {
        title
    };
    let mut visited = HashSet::new();
    let mut root_topics: Vec<Value> = roots
        .iter()
        .filter_map(|&ridx| to_topic(ridx, 0, &nodes, &children_map, &mut visited))
        .collect();
    let root_topic = if root_topics.len() == 1 {
        root_topics.remove(0)
    } else {
        let short = &Uuid::new_v4().simple().to_string()[..8];
        json!({
            "id": format!("root_{short}"),
            "title": display_title,
            "pensieve_virtual_root": true,
            "children": { "detached": root_topics }
        })
    };

    let relationships: Vec<Value> = ref_edges
        .iter()
        .enumerate()
        .map(|(idx, e)| {
            let fallback_id = format!("rel_{}", idx + 1);
            let eid = e
                .get("id")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .unwrap_or(&fallback_id);
            json!({
                "id": eid,
                "end1Id": e.get("from").and_then(Value::as_str).unwrap_or(""),
                "end2Id": e.get("to").and_then(Value::as_str).unwrap_or(""),
                "title": e.get("relation").and_then(Value::as_str).filter(|s| !s.is_empty()).unwrap_or("关联引用"),
            })
        })
        .collect();

    let sheet_short = &Uuid::new_v4().simple().to_string()[..8];
    let mut sheet = Map::new();
    sheet.insert(
        "id".to_string(),
        Value::String(format!("sheet_{sheet_short}")),
    );
    sheet.insert(
        "title".to_string(),
        Value::String(display_title.to_string()),
    );
    sheet.insert("rootTopic".to_string(), root_topic);
    if !relationships.is_empty() {
        sheet.insert("relationships".to_string(), Value::Array(relationships));
    }

    let content_bytes = serde_json::to_vec_pretty(&vec![Value::Object(sheet)])
        .map_err(|e| ThinkingIoError::InvalidPayload(format!("XMind JSON 序列化失败：{e}")))?;
    let metadata_bytes = serde_json::to_vec_pretty(&json!({
        "creator": { "name": "Pensieve", "version": "1.0" }
    }))
    .map_err(|e| ThinkingIoError::InvalidPayload(format!("XMind metadata 序列化失败：{e}")))?;
    let manifest_bytes = serde_json::to_vec_pretty(&json!({
        "file-entries": { "content.json": {}, "metadata.json": {} }
    }))
    .map_err(|e| ThinkingIoError::InvalidPayload(format!("XMind manifest 序列化失败：{e}")))?;

    let mut cursor = Cursor::new(Vec::new());
    {
        let mut zw = ZipWriter::new(&mut cursor);
        let opts = SimpleFileOptions::default().compression_method(CompressionMethod::Deflated);
        for (entry_name, bytes) in [
            ("content.json", &content_bytes),
            ("metadata.json", &metadata_bytes),
            ("manifest.json", &manifest_bytes),
        ] {
            zw.start_file(entry_name, opts).map_err(|e| {
                ThinkingIoError::InvalidPayload(format!("创建 XMind ZIP 条目失败：{e}"))
            })?;
            zw.write_all(bytes).map_err(|e| {
                ThinkingIoError::InvalidPayload(format!("写入 XMind ZIP 条目失败：{e}"))
            })?;
        }
        zw.finish()
            .map_err(|e| ThinkingIoError::InvalidPayload(format!("封装 XMind ZIP 失败：{e}")))?;
    }
    Ok(cursor.into_inner())
}

pub fn export_canvas(graph: &Value, include_candidates: bool) -> Result<Vec<u8>, ThinkingIoError> {
    let (nodes, tree_edges, ref_edges) = filter_graph_for_export(graph, include_candidates);
    let positions = compute_fallback_positions(&nodes);

    let mut canvas_nodes = Vec::with_capacity(nodes.len());
    for node in &nodes {
        let nid = node.get("id").and_then(Value::as_str).unwrap_or("");
        let kind = node.get("kind").and_then(Value::as_str).unwrap_or("fact");
        let tag = resolve_node_tag(node);
        let emoji = resolve_node_emoji(node);
        let (raw_note, raw_latex, ai_review_clean) = split_note_fields_for_export(node);
        let lbl = node
            .get("label")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let head = format!("**{emoji} [{tag}]** {lbl}").trim().to_string();
        let mut text_parts = vec![head];
        if !raw_latex.is_empty() {
            text_parts.push(format!("$$\n{raw_latex}\n$$"));
        }
        if !raw_note.is_empty() {
            text_parts.push(raw_note.clone());
        }
        if !ai_review_clean.is_empty() {
            let review_lines: Vec<&str> = ai_review_clean
                .lines()
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .collect();
            if !review_lines.is_empty() {
                let mut quoted = vec![format!("> 💡 AI 评价：{}", review_lines[0])];
                for rl in &review_lines[1..] {
                    quoted.push(format!("> {rl}"));
                }
                text_parts.push(quoted.join("\n"));
            }
        }
        let (x, y) = positions.get(nid).copied().unwrap_or((0, 0));
        let height = if text_parts.len() > 1 { 120 } else { 84 };
        let mut entry = Map::new();
        entry.insert("id".to_string(), Value::String(nid.to_string()));
        entry.insert("type".to_string(), Value::String("text".to_string()));
        entry.insert("x".to_string(), Value::from(x));
        entry.insert("y".to_string(), Value::from(y));
        entry.insert("width".to_string(), Value::from(260));
        entry.insert("height".to_string(), Value::from(height));
        entry.insert("text".to_string(), Value::String(text_parts.join("\n\n")));
        if VALID_CARD_KINDS.contains(&kind) {
            entry.insert("pensieve_kind".to_string(), Value::String(kind.to_string()));
        }
        let dev_status = node
            .get("dev_status")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if VALID_DEV_STATUSES.contains(&dev_status) {
            entry.insert(
                "pensieve_dev_status".to_string(),
                Value::String(dev_status.to_string()),
            );
        }
        if !raw_note.is_empty() || !raw_latex.is_empty() || !ai_review_clean.is_empty() {
            entry.insert("pensieve_structured_notes".to_string(), Value::Bool(true));
            if !raw_note.is_empty() {
                entry.insert("pensieve_note".to_string(), Value::String(raw_note));
            }
            if !raw_latex.is_empty() {
                entry.insert("pensieve_latex".to_string(), Value::String(raw_latex));
            }
            if !ai_review_clean.is_empty() {
                entry.insert(
                    "pensieve_ai_review".to_string(),
                    Value::String(ai_review_clean),
                );
            }
        }
        let color = canvas_color_for_kind(kind);
        if !color.is_empty() {
            entry.insert("color".to_string(), Value::String(color.to_string()));
        }
        canvas_nodes.push(Value::Object(entry));
    }

    let mut canvas_edges = Vec::new();
    for (idx, e) in tree_edges.iter().chain(ref_edges.iter()).enumerate() {
        let fallback_id = format!("e_{}", idx + 1);
        let eid = e
            .get("id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .unwrap_or(&fallback_id);
        let mut eobj = Map::new();
        eobj.insert("id".to_string(), Value::String(eid.to_string()));
        eobj.insert(
            "fromNode".to_string(),
            Value::String(
                e.get("from")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string(),
            ),
        );
        eobj.insert(
            "toNode".to_string(),
            Value::String(
                e.get("to")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string(),
            ),
        );
        eobj.insert("fromSide".to_string(), Value::String("bottom".to_string()));
        eobj.insert("toSide".to_string(), Value::String("top".to_string()));
        let rel = e
            .get("relation")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if !rel.is_empty() {
            eobj.insert("label".to_string(), Value::String(rel.to_string()));
        }
        canvas_edges.push(Value::Object(eobj));
    }

    serde_json::to_vec_pretty(&json!({
        "nodes": canvas_nodes,
        "edges": canvas_edges,
    }))
    .map_err(|e| ThinkingIoError::InvalidPayload(format!("Canvas JSON 序列化失败：{e}")))
}

pub fn export_opml(title: &str, graph: &Value, include_candidates: bool) -> Vec<u8> {
    let (nodes, _, ref_edges) = filter_graph_for_export(graph, include_candidates);
    let (roots, children_map) = build_children_index(&nodes);
    let display_title = if title.is_empty() {
        "思考画板"
    } else {
        title
    };

    let mut xml = String::from("<?xml version='1.0' encoding='utf-8'?>\n");
    xml.push_str("<opml version=\"2.0\"><head><title>");
    xml.push_str(&escape_xml(display_title));
    xml.push_str("</title></head><body>");

    fn emit_outline(
        idx: usize,
        depth: usize,
        nodes: &[Map<String, Value>],
        children_map: &HashMap<String, Vec<usize>>,
        visited: &mut HashSet<String>,
        xml: &mut String,
    ) {
        if depth >= MAX_TREE_WALK_DEPTH {
            return;
        }
        let node = &nodes[idx];
        let nid = node.get("id").and_then(Value::as_str).unwrap_or("");
        if !visited.insert(node_visit_key(idx, nid)) {
            return;
        }
        let kind = node.get("kind").and_then(Value::as_str).unwrap_or("fact");
        let tag = resolve_node_tag(node);
        let emoji = resolve_node_emoji(node);
        let label = node
            .get("label")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let prefix_icon = if emoji.is_empty() {
            String::new()
        } else {
            format!("{emoji} ")
        };
        let text_val = format!("{prefix_icon}[{tag}] {label}");

        xml.push_str(&format!(
            "<outline id=\"{}\" text=\"{}\"",
            escape_xml_attr(nid),
            escape_xml_attr(&text_val)
        ));
        if VALID_CARD_KINDS.contains(&kind) {
            xml.push_str(&format!(" _kind=\"{}\"", escape_xml_attr(kind)));
        }
        let dev_status = node
            .get("dev_status")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if VALID_DEV_STATUSES.contains(&dev_status) {
            xml.push_str(&format!(" _dev_status=\"{}\"", escape_xml_attr(dev_status)));
        }

        let (raw_note, raw_latex, ai_review_clean) = split_note_fields_for_export(node);
        let mut notes = Vec::new();
        if !raw_latex.is_empty() {
            notes.push(format!("公式：$${raw_latex}$$"));
        }
        if !raw_note.is_empty() {
            notes.push(raw_note.clone());
        }
        if !ai_review_clean.is_empty() {
            notes.push(format!("AI 评价：{ai_review_clean}"));
        }
        if !notes.is_empty() {
            xml.push_str(&format!(
                " _note=\"{}\" _pensieve_structured_notes=\"1\"",
                escape_xml_attr(&notes.join("\n\n"))
            ));
            if !raw_note.is_empty() {
                xml.push_str(&format!(" _raw_note=\"{}\"", escape_xml_attr(&raw_note)));
            }
            if !raw_latex.is_empty() {
                xml.push_str(&format!(" _latex=\"{}\"", escape_xml_attr(&raw_latex)));
            }
            if !ai_review_clean.is_empty() {
                xml.push_str(&format!(
                    " _ai_review=\"{}\"",
                    escape_xml_attr(&ai_review_clean)
                ));
            }
        }

        let kids: Vec<usize> = if depth + 1 >= MAX_TREE_WALK_DEPTH {
            Vec::new()
        } else {
            children_map
                .get(nid)
                .into_iter()
                .flatten()
                .copied()
                .filter(|&cidx| {
                    let cid = nodes[cidx].get("id").and_then(Value::as_str).unwrap_or("");
                    !visited.contains(&node_visit_key(cidx, cid))
                })
                .collect()
        };
        if kids.is_empty() {
            xml.push_str(" />");
        } else {
            xml.push('>');
            for cidx in kids {
                emit_outline(cidx, depth + 1, nodes, children_map, visited, xml);
            }
            xml.push_str("</outline>");
        }
    }

    let mut visited = HashSet::new();
    for r_idx in roots {
        emit_outline(r_idx, 0, &nodes, &children_map, &mut visited, &mut xml);
    }

    if !ref_edges.is_empty() {
        let label_by_id: HashMap<&str, &str> = nodes
            .iter()
            .filter_map(|n| {
                Some((
                    n.get("id")?.as_str()?,
                    n.get("label").and_then(Value::as_str).unwrap_or(""),
                ))
            })
            .collect();
        xml.push_str("<outline text=\"跨分支关联\" _pensieve_section=\"reference_links\">");
        for e in &ref_edges {
            let src_id = e.get("from").and_then(Value::as_str).unwrap_or("");
            let dst_id = e.get("to").and_then(Value::as_str).unwrap_or("");
            let rel = e
                .get("relation")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .unwrap_or("关联引用");
            let src_lbl = label_by_id.get(src_id).copied().unwrap_or(src_id);
            let dst_lbl = label_by_id.get(dst_id).copied().unwrap_or(dst_id);
            let text_val = format!("{src_lbl} —({rel})→ {dst_lbl}");
            xml.push_str(&format!(
                "<outline text=\"{}\" _from=\"{}\" _to=\"{}\" _relation=\"{}\" />",
                escape_xml_attr(&text_val),
                escape_xml_attr(src_id),
                escape_xml_attr(dst_id),
                escape_xml_attr(rel),
            ));
        }
        xml.push_str("</outline>");
    }

    xml.push_str("</body></opml>");
    xml.into_bytes()
}

pub fn export_mermaid(
    graph: &Value,
    direction: MermaidDirection,
    include_candidates: bool,
) -> Vec<u8> {
    let (nodes, tree_edges, ref_edges) = filter_graph_for_export(graph, include_candidates);
    let mut safe_id_map: HashMap<String, String> = HashMap::new();
    for (idx, n) in nodes.iter().enumerate() {
        if let Some(nid) = n.get("id").and_then(Value::as_str) {
            safe_id_map.insert(nid.to_string(), format!("N{}", idx + 1));
        }
    }

    let esc = |raw: &str| -> String {
        escape_xml(raw)
            .replace("\r\n", " ")
            .replace(['\r', '\n'], " ")
            .replace('[', "［")
            .replace(']', "］")
    };

    let mut lines: Vec<String> = vec![
        format!("flowchart {}", direction.as_str()),
        "  classDef issue fill:#e0e7ff,stroke:#4f46e5,stroke-width:2px,color:#1e1b4b".to_string(),
        "  classDef conclusion fill:#d1fae5,stroke:#059669,stroke-width:2px,color:#064e3b"
            .to_string(),
        "  classDef formula fill:#f0fdfa,stroke:#0f766e,stroke-width:1.5px,color:#134e4a"
            .to_string(),
        "  classDef fact fill:#f1f5f9,stroke:#64748b,stroke-width:1px,color:#0f172a".to_string(),
        "  classDef action fill:#ede9fe,stroke:#7c3aed,stroke-width:1.5px,color:#2e1065"
            .to_string(),
        "  classDef option fill:#cffafe,stroke:#0891b2,stroke-width:1.5px,color:#164e63"
            .to_string(),
        "  classDef pro fill:#dcfce7,stroke:#16a34a,stroke-width:1.5px,color:#14532d".to_string(),
        "  classDef con fill:#fef3c7,stroke:#d97706,stroke-width:1.5px,color:#78350f".to_string(),
        "  classDef source fill:#e0f2fe,stroke:#0284c7,stroke-width:1.5px,color:#0c4a6e"
            .to_string(),
        "  classDef ghost_question fill:#f8fafc,stroke:#94a3b8,stroke-dasharray: 4 3,color:#475569"
            .to_string(),
    ];

    for node in &nodes {
        let nid = node.get("id").and_then(Value::as_str).unwrap_or("");
        let Some(sid) = safe_id_map.get(nid) else {
            continue;
        };
        let kind = node.get("kind").and_then(Value::as_str).unwrap_or("fact");
        let safe_kind = if VALID_CARD_KINDS.contains(&kind) {
            kind
        } else {
            "fact"
        };
        let tag = resolve_node_tag(node);
        let emoji = resolve_node_emoji(node);
        let prefix = if emoji.is_empty() {
            format!("[{tag}]")
        } else {
            format!("{emoji} [{tag}]")
        };
        let raw_lbl = node
            .get("label")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let label = esc(&format!("{prefix} {raw_lbl}"));
        lines.push(format!("  {sid}[\"{label}\"]:::{safe_kind}"));
    }

    for e in &tree_edges {
        let src_raw = e.get("from").and_then(Value::as_str).unwrap_or("");
        let dst_raw = e.get("to").and_then(Value::as_str).unwrap_or("");
        if let (Some(src), Some(dst)) = (safe_id_map.get(src_raw), safe_id_map.get(dst_raw)) {
            let rel = esc(e
                .get("relation")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim());
            if !rel.is_empty() && rel != "展开" {
                lines.push(format!("  {src} -->|\"{rel}\"| {dst}"));
            } else {
                lines.push(format!("  {src} --> {dst}"));
            }
        }
    }

    for e in &ref_edges {
        let src_raw = e.get("from").and_then(Value::as_str).unwrap_or("");
        let dst_raw = e.get("to").and_then(Value::as_str).unwrap_or("");
        if let (Some(src), Some(dst)) = (safe_id_map.get(src_raw), safe_id_map.get(dst_raw)) {
            let rel = esc(e
                .get("relation")
                .and_then(Value::as_str)
                .filter(|s| !s.trim().is_empty())
                .unwrap_or("引用")
                .trim());
            lines.push(format!("  {src} -.->|\"{rel}\"| {dst}"));
        }
    }

    let mut out = lines.join("\n");
    out.push('\n');
    out.into_bytes()
}

pub fn export_board_payload(
    opts: &ExportOptions<'_>,
) -> Result<(Vec<u8>, &'static str, String), ThinkingIoError> {
    let mime = opts.fmt.mime_type();
    let filename = sanitize_export_filename(opts.title, opts.fmt);
    let data = match opts.fmt {
        ExportFormat::Dossier => export_research_dossier(
            opts.title,
            opts.body,
            opts.graph,
            opts.references,
            opts.mood,
            opts.energy,
            opts.include_candidates,
        ),
        ExportFormat::Json => export_native_json(
            opts.board_id,
            opts.title,
            opts.body,
            opts.graph,
            opts.mood,
            opts.energy,
            opts.include_candidates,
        )?,
        ExportFormat::Md => {
            export_markdown(opts.title, opts.body, opts.graph, opts.include_candidates)
        }
        ExportFormat::Xmind => export_xmind_bytes(opts.title, opts.graph, opts.include_candidates)?,
        ExportFormat::Canvas => export_canvas(opts.graph, opts.include_candidates)?,
        ExportFormat::Opml => export_opml(opts.title, opts.graph, opts.include_candidates),
        ExportFormat::Mermaid => {
            export_mermaid(opts.graph, opts.direction, opts.include_candidates)
        }
        ExportFormat::Svg => export_svg(
            opts.title,
            opts.graph,
            opts.include_candidates,
            opts.direction == MermaidDirection::Lr,
            opts.svg_theme,
            opts.references,
        ),
    };
    Ok((data, mime, filename))
}
