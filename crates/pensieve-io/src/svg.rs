use crate::common::{
    build_children_index, clamp_coord, clean_ai_review_text, clean_latex, dev_status_export_label,
    escape_xml, filter_graph_for_export, resolve_node_emoji, resolve_node_tag, split_graphemes,
};
use crate::svg_math::{plan_svg_math_block, render_svg_math_block, SvgMathBlockPlan};
use crate::types::{SvgThemeMode, MAX_TREE_WALK_DEPTH};
use serde_json::{Map, Value};
use std::collections::{HashMap, HashSet};

const MIN_SVG_CANVAS_DIM: usize = 1;
const MAX_SVG_CANVAS_DIM: usize = 65_535;

const SVG_CARD_WIDTH: f64 = 260.0;
const SVG_CARD_HEIGHT: f64 = 92.0;
const SVG_HEADER_HEIGHT: f64 = 32.0;
const SVG_BODY_PAD_TOP: f64 = 9.0;
const SVG_BODY_PAD_BOTTOM: f64 = 10.0;
const SVG_LABEL_LINE_H: f64 = 18.0;
const SVG_NOTE_LINE_H: f64 = 16.0;
const SVG_NOTE_GAP: f64 = 6.0;
const SVG_TRAY_PAD_TOP: f64 = 8.0;
const SVG_TRAY_PAD_BOTTOM: f64 = 9.0;
const SVG_TRAY_SECTION_GAP: f64 = 7.0;
const SVG_QUOTE_LINE_H: f64 = 15.0;
const SVG_AI_REVIEW_LINE_H: f64 = 15.0;
const SVG_REF_LINE_H: f64 = 16.0;

const SVG_KIND_SPECS: &[(&str, &str, &str, &str, &str, &str)] = &[
    (
        "issue", "#5d50a5", "#eef0fa", "#242048", "#4338ca", "#c4b5fd",
    ),
    (
        "conclusion",
        "#a16207",
        "#fef9e7",
        "#3b2c0a",
        "#854d0e",
        "#fde047",
    ),
    (
        "formula", "#0f766e", "#effcf9", "#133e3b", "#115e59", "#5eead4",
    ),
    (
        "fact", "#3b7a8c", "#f1f6f8", "#1a2f36", "#234e5c", "#7fd3ea",
    ),
    (
        "action", "#2563eb", "#eff5ff", "#17294d", "#1d4ed8", "#93c5fd",
    ),
    (
        "option", "#0d9488", "#eefbf9", "#123b38", "#0f6a61", "#5eead4",
    ),
    ("pro", "#16a34a", "#eefcf3", "#143d24", "#166534", "#86efac"),
    ("con", "#d97706", "#fff8eb", "#422006", "#92400e", "#fcd34d"),
    (
        "source", "#b45309", "#fef6ec", "#40220b", "#92400e", "#fcd34d",
    ),
    (
        "ghost_question",
        "#7c6ec9",
        "#f3f1fb",
        "#262344",
        "#4c3f91",
        "#d8b4fe",
    ),
];

fn kind_colors(
    kind: &str,
) -> (
    &'static str,
    &'static str,
    &'static str,
    &'static str,
    &'static str,
    &'static str,
) {
    for &(k, accent, lf, df, lt, dt) in SVG_KIND_SPECS {
        if k == kind {
            return (k, accent, lf, df, lt, dt);
        }
    }
    (
        "fact", "#3b7a8c", "#f1f6f8", "#1a2f36", "#234e5c", "#7fd3ea",
    )
}

fn is_emoji_grapheme(cluster: &str) -> bool {
    if cluster.is_empty() {
        return false;
    }
    if cluster.contains('\u{200d}') || cluster.contains('\u{fe0f}') || cluster.contains('\u{20e3}')
    {
        return true;
    }
    let mut chars = cluster.chars();
    let Some(first) = chars.next() else {
        return false;
    };
    let first_cp = first as u32;
    if (0x1F1E6..=0x1F1FF).contains(&first_cp) {
        if let Some(second) = chars.next() {
            if (0x1F1E6..=0x1F1FF).contains(&(second as u32)) {
                return true;
            }
        }
    }
    (0x1F000..=0x1FAFF).contains(&first_cp)
        || (0x2600..=0x27BF).contains(&first_cp)
        || (0x2300..=0x23FF).contains(&first_cp)
        || (0x2B50..=0x2B55).contains(&first_cp)
}

fn badge_grapheme_units(cluster: &str) -> f64 {
    if is_emoji_grapheme(cluster) {
        return 2.45;
    }
    let Some(ch) = cluster.chars().next() else {
        return 0.0;
    };
    let cp = ch as u32;
    if cp <= 0x20 {
        return 0.55;
    }
    if cp <= 0x7F {
        if "il1|.,:;!'\"()[]{}".contains(ch) {
            return 0.65;
        }
        if "MWmw".contains(ch) {
            return 1.55;
        }
        if ch.is_ascii_uppercase() {
            return 1.25;
        }
        return 1.0;
    }
    if cp >= 0x1100 {
        return 1.85;
    }
    1.25
}

fn text_grapheme_units(cluster: &str) -> f64 {
    if is_emoji_grapheme(cluster) {
        return 1.85;
    }
    match cluster.chars().next() {
        Some(ch) if (ch as u32) > 127 => 1.85,
        Some(_) => 1.0,
        None => 0.0,
    }
}

fn truncate_graphemes(
    text: &str,
    max_units: f64,
    unit_fn: fn(&str) -> f64,
    ellipsis_units: f64,
) -> String {
    let clusters = split_graphemes(text);
    if clusters.is_empty() {
        return String::new();
    }
    let total: f64 = clusters.iter().map(|g| unit_fn(g)).sum();
    if total <= max_units {
        return text.to_string();
    }
    let budget = max_units - ellipsis_units;
    let mut out = String::new();
    let mut used = 0.0;
    for g in clusters {
        let step = unit_fn(&g);
        if used + step > budget {
            if out.is_empty() {
                return format!("{g}…");
            }
            return format!("{}…", out.trim_end());
        }
        out.push_str(&g);
        used += step;
    }
    format!("{}…", out.trim_end())
}

fn format_svg_badge(badge: &str, dev_label: &str) -> (String, f64) {
    let px_per_unit = 6.0;
    let h_pad_px = 20.0;
    let inner_w = SVG_CARD_WIDTH - 14.0 - 12.0;
    let dev_est_px = if dev_label.is_empty() {
        0.0
    } else {
        split_graphemes(dev_label)
            .iter()
            .map(|g| badge_grapheme_units(g))
            .sum::<f64>()
            * px_per_unit
            * (10.0 / 10.5)
    };
    let max_badge_w = inner_w
        - if dev_label.is_empty() {
            0.0
        } else {
            ((dev_est_px + 10.0) * 10.0).round() / 10.0
        };
    let max_text_units = ((max_badge_w - h_pad_px) / px_per_unit).max(4.0);
    let cleaned = badge.split_whitespace().collect::<Vec<_>>().join(" ");
    let display = truncate_graphemes(&cleaned, max_text_units, badge_grapheme_units, 1.85);
    let est_px = split_graphemes(&display)
        .iter()
        .map(|g| badge_grapheme_units(g))
        .sum::<f64>()
        * px_per_unit;
    let rounded = ((est_px + h_pad_px) * 10.0).round() / 10.0;
    let badge_w = rounded.min(max_badge_w).max(56.0);
    (display, badge_w)
}

fn wrap_svg_text_lines(text: &str, max_units: f64, max_lines: usize) -> Vec<String> {
    let cleaned = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if cleaned.is_empty() {
        return vec![String::new()];
    }
    if max_lines <= 1 {
        return vec![truncate_graphemes(
            &cleaned,
            max_units,
            text_grapheme_units,
            1.5,
        )];
    }
    let clusters = split_graphemes(&cleaned);
    let n = clusters.len();
    let mut lines = Vec::new();
    let mut line_start = 0usize;
    let mut units = 0.0;
    let mut last_break: Option<(usize, f64)> = None;
    let mut idx = 0usize;

    let is_ascii_word = |c: &str| -> bool {
        c.len() == 1
            && c.chars()
                .next()
                .is_some_and(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '_' | '.' | '-'))
    };

    while idx < n {
        let cluster = &clusters[idx];
        let step = text_grapheme_units(cluster);
        if cluster == " " {
            last_break = Some((idx, units));
        }
        if units + step > max_units && idx > line_start {
            let mut split_idx = idx;
            if is_ascii_word(cluster) && is_ascii_word(&clusters[idx - 1]) {
                if let Some((lb_idx, lb_u)) = last_break {
                    if lb_idx > line_start && lb_u >= max_units * 0.55 {
                        split_idx = lb_idx;
                    }
                }
            }
            let line_txt = clusters[line_start..split_idx].concat();
            let line_trimmed = line_txt.trim_end();
            if !line_trimmed.is_empty() {
                lines.push(line_trimmed.to_string());
            }
            let mut next_start = split_idx;
            while next_start < n && clusters[next_start] == " " {
                next_start += 1;
            }
            if lines.len() == max_lines - 1 {
                let rest = clusters[next_start..].concat();
                let rest_trimmed = rest.trim();
                if !rest_trimmed.is_empty() {
                    lines.push(truncate_graphemes(
                        rest_trimmed,
                        max_units,
                        text_grapheme_units,
                        1.5,
                    ));
                }
                return lines;
            }
            line_start = next_start;
            idx = next_start;
            units = 0.0;
            last_break = None;
            continue;
        }
        units += step;
        idx += 1;
    }
    let tail = clusters[line_start..].concat();
    let tail_trimmed = tail.trim();
    if !tail_trimmed.is_empty() {
        lines.push(tail_trimmed.to_string());
    }
    if lines.is_empty() {
        vec![String::new()]
    } else {
        lines
    }
}

fn wrap_svg_multiline(text: &str, max_units: f64, max_total_lines: usize) -> Vec<String> {
    let norm = text.replace("\r\n", "\n").replace('\r', "\n");
    let paragraphs: Vec<&str> = norm.split('\n').collect();
    let mut out = Vec::new();
    for (p_idx, para) in paragraphs.iter().enumerate() {
        if out.len() >= max_total_lines {
            break;
        }
        let remaining = max_total_lines - out.len();
        let raw = para.trim();
        if raw.is_empty() {
            continue;
        }
        let has_more = paragraphs[p_idx + 1..].iter().any(|p| !p.trim().is_empty());
        if remaining == 1 && has_more {
            let clipped = truncate_graphemes(raw, max_units - 1.5, text_grapheme_units, 1.5);
            if clipped.ends_with('…') {
                out.push(clipped);
            } else {
                out.push(format!("{clipped}…"));
            }
            break;
        }
        out.extend(wrap_svg_text_lines(raw, max_units, remaining));
    }
    out
}

struct SvgCardPlan {
    safe_kind: &'static str,
    badge_text: String,
    badge_w: f64,
    dev_label: String,
    label_lines: Vec<String>,
    note_lines: Vec<String>,
    math_plan: Option<SvgMathBlockPlan>,
    quote_lines: Vec<String>,
    ai_lines: Vec<String>,
    ref_lines: Vec<String>,
    has_tray: bool,
    tray_offset_y: f64,
    height: f64,
    is_corner_tick: bool,
}

fn plan_svg_card(
    node: &Map<String, Value>,
    refs_by_node: &HashMap<String, Vec<String>>,
) -> SvgCardPlan {
    let kind = node.get("kind").and_then(Value::as_str).unwrap_or("fact");
    let (safe_kind, _, _, _, _, _) = kind_colors(kind);
    let badge_tag = resolve_node_tag(node);
    let badge_icon = resolve_node_emoji(node);
    let raw_badge = if badge_icon.is_empty() {
        badge_tag
    } else {
        format!("{badge_icon} {badge_tag}")
    };
    let dev_st = node
        .get("dev_status")
        .and_then(Value::as_str)
        .and_then(dev_status_export_label)
        .unwrap_or("")
        .to_string();
    let (badge_text, badge_w) = format_svg_badge(&raw_badge, &dev_st);

    let raw_label = node.get("label").and_then(Value::as_str).unwrap_or("");
    let mut label_lines = wrap_svg_multiline(raw_label, 32.0, 24);
    if label_lines.is_empty() {
        label_lines.push(String::new());
    }

    let raw_note = node
        .get("note")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let note_lines = if raw_note.is_empty() {
        Vec::new()
    } else {
        wrap_svg_multiline(raw_note, 34.0, 20)
    };

    let raw_latex = clean_latex(node.get("latex").and_then(Value::as_str));
    let math_plan = if raw_latex.is_empty() {
        None
    } else {
        plan_svg_math_block(&raw_latex, SVG_CARD_WIDTH - 24.0, 12.2)
    };

    let raw_quote = node
        .get("evidence")
        .and_then(Value::as_object)
        .and_then(|ev| ev.get("quote"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let quote_lines = if !raw_quote.is_empty() && !raw_label.contains(raw_quote) {
        wrap_svg_multiline(&format!("“{raw_quote}”"), 35.0, 10)
    } else {
        Vec::new()
    };

    let raw_ai = clean_ai_review_text(node.get("ai_review").and_then(Value::as_str));
    let ai_lines = if raw_ai.is_empty() {
        Vec::new()
    } else {
        wrap_svg_multiline(&format!("AI 审视：{raw_ai}"), 35.0, 10)
    };

    let mut ref_lines = Vec::new();
    if kind != "source" {
        let nid = node.get("id").and_then(Value::as_str).unwrap_or("");
        if let Some(bound_titles) = refs_by_node.get(nid) {
            for bt in bound_titles.iter().take(6) {
                ref_lines.push(truncate_graphemes(
                    &format!("文献：{}", bt.trim()),
                    34.0,
                    text_grapheme_units,
                    1.5,
                ));
            }
            if bound_titles.len() > 6 {
                ref_lines.push(format!("… 其余 {} 篇文献", bound_titles.len() - 6));
            }
        } else if let Some(arr) = node.get("ref_doc_ids").and_then(Value::as_array) {
            if !arr.is_empty() {
                ref_lines.push(format!("关联文献 · {} 篇", arr.len()));
            }
        }
    }

    let mut body_h = SVG_BODY_PAD_TOP + (label_lines.len() as f64) * SVG_LABEL_LINE_H;
    if !note_lines.is_empty() {
        body_h += SVG_NOTE_GAP + (note_lines.len() as f64) * SVG_NOTE_LINE_H;
    }
    body_h += SVG_BODY_PAD_BOTTOM;

    let mut tray_secs = Vec::new();
    if let Some(ref mp) = math_plan {
        tray_secs.push(mp.height + 2.0);
    }
    if !quote_lines.is_empty() {
        tray_secs.push((quote_lines.len() as f64) * SVG_QUOTE_LINE_H);
    }
    if !ai_lines.is_empty() {
        tray_secs.push((ai_lines.len() as f64) * SVG_AI_REVIEW_LINE_H);
    }
    if !ref_lines.is_empty() {
        tray_secs.push((ref_lines.len() as f64) * SVG_REF_LINE_H);
    }

    let has_tray = !tray_secs.is_empty();
    let tray_h = if has_tray {
        SVG_TRAY_PAD_TOP
            + tray_secs.iter().sum::<f64>()
            + ((tray_secs.len() - 1) as f64) * SVG_TRAY_SECTION_GAP
            + SVG_TRAY_PAD_BOTTOM
    } else {
        0.0
    };
    let tray_offset_y = SVG_HEADER_HEIGHT + body_h;
    let height = SVG_CARD_HEIGHT.max(tray_offset_y + tray_h);
    let is_corner_tick =
        node.get("stage").and_then(Value::as_str) == Some("candidate") || kind == "ghost_question";

    SvgCardPlan {
        safe_kind,
        badge_text,
        badge_w,
        dev_label: dev_st,
        label_lines,
        note_lines,
        math_plan,
        quote_lines,
        ai_lines,
        ref_lines,
        has_tray,
        tray_offset_y,
        height,
        is_corner_tick,
    }
}

fn kind_sort_order(kind: &str) -> usize {
    match kind {
        "issue" => 0,
        "conclusion" => 1,
        "fact" => 2,
        "option" => 3,
        "pro" => 4,
        "con" => 5,
        "formula" => 6,
        "action" => 7,
        "source" => 8,
        "ghost_question" => 9,
        _ => 5,
    }
}

fn svg_visit_key(idx: usize, nid: &str) -> String {
    if nid.is_empty() {
        format!("#idx:{idx}")
    } else {
        nid.to_string()
    }
}

fn compute_svg_positions(
    nodes: &[Map<String, Value>],
    horizontal: bool,
    heights_by_id: &HashMap<String, f64>,
) -> HashMap<String, (f64, f64)> {
    let (roots, mut children_map) = build_children_index(nodes);
    for kids in children_map.values_mut() {
        kids.sort_by_key(|&idx| {
            let k = nodes[idx]
                .get("kind")
                .and_then(Value::as_str)
                .unwrap_or("fact");
            kind_sort_order(k)
        });
    }

    if !horizontal {
        let mut raw_x: HashMap<String, f64> = HashMap::new();
        let mut depth_by_id: HashMap<String, usize> = HashMap::new();
        let mut max_h_by_depth: HashMap<usize, f64> = HashMap::new();
        let mut visited: HashSet<String> = HashSet::new();
        let mut cursor_x = 0.0;
        let col_gap = SVG_CARD_WIDTH + 52.0;

        #[allow(clippy::too_many_arguments)]
        fn place_vx(
            idx: usize,
            depth: usize,
            nodes: &[Map<String, Value>],
            children_map: &HashMap<String, Vec<usize>>,
            heights_by_id: &HashMap<String, f64>,
            raw_x: &mut HashMap<String, f64>,
            depth_by_id: &mut HashMap<String, usize>,
            max_h_by_depth: &mut HashMap<usize, f64>,
            visited: &mut HashSet<String>,
            cursor_x: &mut f64,
            col_gap: f64,
        ) -> f64 {
            let node = &nodes[idx];
            let nid = node.get("id").and_then(Value::as_str).unwrap_or("");
            if !visited.insert(svg_visit_key(idx, nid)) {
                return raw_x.get(nid).copied().unwrap_or(*cursor_x);
            }
            depth_by_id.insert(nid.to_string(), depth);
            let ch = heights_by_id.get(nid).copied().unwrap_or(SVG_CARD_HEIGHT);
            let cur_max = max_h_by_depth.entry(depth).or_insert(SVG_CARD_HEIGHT);
            if ch > *cur_max {
                *cur_max = ch;
            }
            let explicit_x = match (
                node.get("x").and_then(Value::as_f64),
                node.get("y").and_then(Value::as_f64),
            ) {
                (Some(xv), Some(yv)) if xv.is_finite() && yv.is_finite() => Some(clamp_coord(xv)),
                _ => None,
            };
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
                        !visited.contains(&svg_visit_key(cidx, cid))
                    })
                    .collect()
            };
            if kids.is_empty() {
                if let Some(ex) = explicit_x {
                    raw_x.insert(nid.to_string(), ex);
                    *cursor_x += col_gap;
                    return ex;
                }
                let xv = *cursor_x;
                *cursor_x += col_gap;
                raw_x.insert(nid.to_string(), xv);
                return xv;
            }
            let child_xs: Vec<f64> = kids
                .into_iter()
                .map(|cidx| {
                    place_vx(
                        cidx,
                        depth + 1,
                        nodes,
                        children_map,
                        heights_by_id,
                        raw_x,
                        depth_by_id,
                        max_h_by_depth,
                        visited,
                        cursor_x,
                        col_gap,
                    )
                })
                .collect();
            let center_x = child_xs.iter().sum::<f64>() / (child_xs.len() as f64);
            let xv = explicit_x.unwrap_or(center_x);
            raw_x.insert(nid.to_string(), xv);
            xv
        }

        for r_idx in roots {
            place_vx(
                r_idx,
                0,
                nodes,
                &children_map,
                heights_by_id,
                &mut raw_x,
                &mut depth_by_id,
                &mut max_h_by_depth,
                &mut visited,
                &mut cursor_x,
                col_gap,
            );
        }

        let max_depth = depth_by_id.values().copied().max().unwrap_or(0);
        let mut level_y: HashMap<usize, f64> = HashMap::new();
        let mut acc_y = 0.0;
        for lvl in 0..=max_depth {
            level_y.insert(lvl, acc_y);
            acc_y += max_h_by_depth.get(&lvl).copied().unwrap_or(SVG_CARD_HEIGHT) + 64.0;
        }

        let mut out = HashMap::new();
        for node in nodes {
            let nid = node.get("id").and_then(Value::as_str).unwrap_or("");
            if let (Some(xv), Some(yv)) = (
                node.get("x").and_then(Value::as_f64),
                node.get("y").and_then(Value::as_f64),
            ) {
                if xv.is_finite() && yv.is_finite() {
                    out.insert(nid.to_string(), (clamp_coord(xv), clamp_coord(yv)));
                    continue;
                }
            }
            let d = depth_by_id.get(nid).copied().unwrap_or(0);
            out.insert(
                nid.to_string(),
                (
                    clamp_coord(raw_x.get(nid).copied().unwrap_or(0.0)),
                    clamp_coord(level_y.get(&d).copied().unwrap_or(0.0)),
                ),
            );
        }
        return out;
    }

    let mut positions: HashMap<String, (f64, f64)> = HashMap::new();
    let mut visited: HashSet<String> = HashSet::new();
    let col_gap = SVG_CARD_WIDTH + 74.0;
    let row_gap = 28.0;
    let mut cursor_y = 0.0;

    #[allow(clippy::too_many_arguments)]
    fn place_h(
        idx: usize,
        depth: usize,
        nodes: &[Map<String, Value>],
        children_map: &HashMap<String, Vec<usize>>,
        heights_by_id: &HashMap<String, f64>,
        positions: &mut HashMap<String, (f64, f64)>,
        visited: &mut HashSet<String>,
        cursor_y: &mut f64,
        col_gap: f64,
        row_gap: f64,
    ) -> f64 {
        let node = &nodes[idx];
        let nid = node.get("id").and_then(Value::as_str).unwrap_or("");
        let ch = heights_by_id.get(nid).copied().unwrap_or(SVG_CARD_HEIGHT);
        if !visited.insert(svg_visit_key(idx, nid)) {
            return positions.get(nid).map_or(*cursor_y, |p| p.1 + ch / 2.0);
        }
        let explicit = match (
            node.get("x").and_then(Value::as_f64),
            node.get("y").and_then(Value::as_f64),
        ) {
            (Some(xv), Some(yv)) if xv.is_finite() && yv.is_finite() => {
                Some((clamp_coord(xv), clamp_coord(yv)))
            }
            _ => None,
        };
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
                    !visited.contains(&svg_visit_key(cidx, cid))
                })
                .collect()
        };
        if kids.is_empty() {
            if let Some((ex, ey)) = explicit {
                positions.insert(nid.to_string(), (ex, ey));
                *cursor_y += ch + row_gap;
                return ey + ch / 2.0;
            }
            let y = clamp_coord(*cursor_y);
            *cursor_y += ch + row_gap;
            positions.insert(nid.to_string(), (clamp_coord((depth as f64) * col_gap), y));
            return y + ch / 2.0;
        }
        let child_cy: Vec<f64> = kids
            .into_iter()
            .map(|cidx| {
                place_h(
                    cidx,
                    depth + 1,
                    nodes,
                    children_map,
                    heights_by_id,
                    positions,
                    visited,
                    cursor_y,
                    col_gap,
                    row_gap,
                )
            })
            .collect();
        let center_y = child_cy.iter().sum::<f64>() / (child_cy.len() as f64);
        let pos = explicit.unwrap_or((
            clamp_coord((depth as f64) * col_gap),
            clamp_coord(center_y - ch / 2.0),
        ));
        positions.insert(nid.to_string(), pos);
        pos.1 + ch / 2.0
    }

    for r_idx in roots {
        place_h(
            r_idx,
            0,
            nodes,
            &children_map,
            heights_by_id,
            &mut positions,
            &mut visited,
            &mut cursor_y,
            col_gap,
            row_gap,
        );
    }
    positions
}

pub fn render_board_svg(
    title: &str,
    graph: &Value,
    include_candidates: bool,
    horizontal: bool,
    svg_theme: SvgThemeMode,
    references: Option<&[Value]>,
) -> (String, usize, usize) {
    let is_dark_default = svg_theme == SvgThemeMode::Dark;
    let (nodes, tree_edges, ref_edges) = filter_graph_for_export(graph, include_candidates);

    let mut refs_by_node: HashMap<String, Vec<String>> = HashMap::new();
    for ref_val in references.unwrap_or(&[]) {
        let Some(robj) = ref_val.as_object() else {
            continue;
        };
        let rnid = robj
            .get("node_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let rtitle = robj
            .get("title")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if !rnid.is_empty() && !rtitle.is_empty() {
            let bucket = refs_by_node.entry(rnid.to_string()).or_default();
            if !bucket.iter().any(|x| x == rtitle) {
                bucket.push(rtitle.to_string());
            }
        }
    }

    let mut plans_by_id: HashMap<String, SvgCardPlan> = HashMap::new();
    let mut heights_by_id: HashMap<String, f64> = HashMap::new();
    for node in &nodes {
        let nid = node.get("id").and_then(Value::as_str).unwrap_or("");
        let plan = plan_svg_card(node, &refs_by_node);
        heights_by_id.insert(nid.to_string(), plan.height);
        plans_by_id.insert(nid.to_string(), plan);
    }

    let positions = compute_svg_positions(&nodes, horizontal, &heights_by_id);

    let (min_x, min_y, max_x, max_y) = if nodes.is_empty() {
        (0.0, 0.0, SVG_CARD_WIDTH, SVG_CARD_HEIGHT)
    } else {
        let mut lx = f64::INFINITY;
        let mut ly = f64::INFINITY;
        let mut hx = f64::NEG_INFINITY;
        let mut hy = f64::NEG_INFINITY;
        for n in &nodes {
            let nid = n.get("id").and_then(Value::as_str).unwrap_or("");
            let (raw_px, raw_py) = positions.get(nid).copied().unwrap_or((0.0, 0.0));
            let px = clamp_coord(if raw_px.is_finite() { raw_px } else { 0.0 });
            let py = clamp_coord(if raw_py.is_finite() { raw_py } else { 0.0 });
            let ch = heights_by_id.get(nid).copied().unwrap_or(SVG_CARD_HEIGHT);
            lx = lx.min(px);
            ly = ly.min(py);
            hx = hx.max(px + SVG_CARD_WIDTH);
            hy = hy.max(py + ch);
        }
        (lx, ly, hx, hy)
    };

    let pad = 48usize;
    let header_h = 44usize;
    let content_w = (max_x - min_x).max(0.0);
    let content_h = (max_y - min_y).max(0.0);
    let raw_title = if title.trim().is_empty() {
        "思考画板"
    } else {
        title.trim()
    };
    let counter_text = format!("Pensieve · {} 张语义卡片", nodes.len());
    let right_meta_px = (split_graphemes(&counter_text)
        .iter()
        .map(|g| text_grapheme_units(g))
        .sum::<f64>()
        * 6.4)
        .ceil() as usize
        + 28;
    let title_units: f64 = split_graphemes(raw_title)
        .iter()
        .map(|g| text_grapheme_units(g))
        .sum();
    let desired_header_w =
        ((title_units * 9.2).ceil() as usize + 12 + right_meta_px + pad * 2).clamp(480, 600);
    let raw_w = (content_w + (pad * 2) as f64).ceil();
    let bounded_content_w = if raw_w.is_finite() {
        raw_w.clamp(MIN_SVG_CANVAS_DIM as f64, MAX_SVG_CANVAS_DIM as f64) as usize
    } else {
        MAX_SVG_CANVAS_DIM
    };
    let width = desired_header_w
        .max(bounded_content_w)
        .clamp(MIN_SVG_CANVAS_DIM, MAX_SVG_CANVAS_DIM);

    let raw_h = (content_h + (pad * 2 + header_h) as f64).ceil();
    let bounded_content_h = if raw_h.is_finite() {
        raw_h.clamp(MIN_SVG_CANVAS_DIM as f64, MAX_SVG_CANVAS_DIM as f64) as usize
    } else {
        MAX_SVG_CANVAS_DIM
    };
    let height = 240usize
        .max(bounded_content_h)
        .clamp(MIN_SVG_CANVAS_DIM, MAX_SVG_CANVAS_DIM);
    let extra_x = ((width as f64) - (content_w + (pad * 2) as f64)).max(0.0);
    let offset_x = (pad as f64) + extra_x / 2.0 - min_x;
    let offset_y = ((pad + header_h) as f64) - min_y;

    let bg = if is_dark_default {
        "#1d201f"
    } else {
        "#f7f8f6"
    };
    let card_bg = if is_dark_default {
        "#252827"
    } else {
        "#ffffff"
    };
    let header_bg = if is_dark_default {
        "#262a28"
    } else {
        "#fafaf7"
    };
    let tray_bg = if is_dark_default {
        "#1c1f1e"
    } else {
        "#f1f2ee"
    };
    let rule_stroke = if is_dark_default {
        "#343936"
    } else {
        "#e2e4de"
    };
    let border = if is_dark_default {
        "#393e3a"
    } else {
        "#d8dad4"
    };
    let text_main = if is_dark_default {
        "#e4e6e3"
    } else {
        "#303432"
    };
    let text_sub = if is_dark_default {
        "#aeb5af"
    } else {
        "#626963"
    };
    let edge_stroke = if is_dark_default {
        "#78807a"
    } else {
        "#8c938d"
    };

    let mut edge_path_markup = String::new();
    let mut edge_label_markup = String::new();

    for edge in tree_edges.iter().chain(ref_edges.iter()) {
        let src = edge.get("from").and_then(Value::as_str).unwrap_or("");
        let dst = edge.get("to").and_then(Value::as_str).unwrap_or("");
        let (Some(&from_pos), Some(&to_pos)) = (positions.get(src), positions.get(dst)) else {
            continue;
        };
        let fh = heights_by_id.get(src).copied().unwrap_or(SVG_CARD_HEIGHT);
        let th = heights_by_id.get(dst).copied().unwrap_or(SVG_CARD_HEIGHT);
        let is_ref = edge.get("edge_kind").and_then(Value::as_str) == Some("reference_link");

        let (x1, y1, cx1, cy1, cx2, cy2, x2, y2) = if horizontal {
            let sx = from_pos.0 + SVG_CARD_WIDTH;
            let sy = from_pos.1 + fh / 2.0;
            let tx = to_pos.0;
            let ty = to_pos.1 + th / 2.0;
            let mx = (sx + tx) / 2.0;
            (sx, sy, mx, sy, mx, ty, tx, ty)
        } else {
            let sx = from_pos.0 + SVG_CARD_WIDTH / 2.0;
            let sy = if to_pos.1 >= from_pos.1 {
                from_pos.1 + fh
            } else {
                from_pos.1
            };
            let tx = to_pos.0 + SVG_CARD_WIDTH / 2.0;
            let ty = if to_pos.1 >= from_pos.1 {
                to_pos.1
            } else {
                to_pos.1 + th
            };
            let my = (sy + ty) / 2.0;
            (sx, sy, sx, my, tx, my, tx, ty)
        };

        let stroke = if is_ref {
            "#0284c7".to_string()
        } else {
            format!("var(--ps-edge, {edge_stroke})")
        };
        let stroke_w = if is_ref { "1.45" } else { "1.75" };
        let dash = if is_ref {
            " stroke-dasharray=\"5 4\""
        } else {
            ""
        };
        edge_path_markup.push_str(&format!(
            "<path d=\"M {:.1} {:.1} C {:.1} {:.1}, {:.1} {:.1}, {:.1} {:.1}\" fill=\"none\" stroke=\"{stroke}\" stroke-width=\"{stroke_w}\"{dash} stroke-linecap=\"round\" />",
            x1 + offset_x,
            y1 + offset_y,
            cx1 + offset_x,
            cy1 + offset_y,
            cx2 + offset_x,
            cy2 + offset_y,
            x2 + offset_x,
            y2 + offset_y
        ));

        let raw_rel = edge
            .get("relation")
            .and_then(Value::as_str)
            .unwrap_or("")
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ");
        if !raw_rel.is_empty() {
            let relation = truncate_graphemes(&raw_rel, 16.0, text_grapheme_units, 1.5);
            let pill_w = ((split_graphemes(&relation)
                .iter()
                .map(|g| text_grapheme_units(g))
                .sum::<f64>()
                * 5.6
                + 14.0)
                .round() as i64)
                .max(36) as f64;
            let px = 0.125 * x1 + 0.375 * cx1 + 0.375 * cx2 + 0.125 * x2 + offset_x;
            let py = 0.125 * y1 + 0.375 * cy1 + 0.375 * cy2 + 0.125 * y2 + offset_y;
            edge_label_markup.push_str(&format!(
                "<g><rect x=\"{:.1}\" y=\"{:.1}\" width=\"{:.0}\" height=\"18\" rx=\"4\" fill=\"var(--ps-card, {card_bg})\" stroke=\"var(--ps-border, {border})\" stroke-width=\"0.9\" /><text x=\"{:.1}\" y=\"{:.1}\" text-anchor=\"middle\" font-size=\"10\" font-weight=\"500\" fill=\"var(--ps-sub, {text_sub})\">{}</text></g>",
                px - pill_w / 2.0,
                py - 9.0,
                pill_w,
                px,
                py + 3.5,
                escape_xml(&relation)
            ));
        }
    }

    let mut node_markup = String::new();
    for node in &nodes {
        let nid = node.get("id").and_then(Value::as_str).unwrap_or("");
        let Some(plan) = plans_by_id.get(nid) else {
            continue;
        };
        let (px, py) = positions.get(nid).copied().unwrap_or((0.0, 0.0));
        let x = px + offset_x;
        let y = py + offset_y;
        let ch = plan.height;
        let (sk, accent, lf, df, lt, dt) = kind_colors(plan.safe_kind);
        let badge_fill = format!(
            "var(--ps-fill-{sk}, {})",
            if is_dark_default { df } else { lf }
        );
        let kind_txt_fill = format!(
            "var(--ps-text-{sk}, {})",
            if is_dark_default { dt } else { lt }
        );

        let hr = 7.0;
        let hx0 = x + 0.5;
        let hx1 = x + SVG_CARD_WIDTH - 0.5;
        let hy0 = y + 0.5;
        let hy1 = y + SVG_HEADER_HEIGHT;
        let header_path = format!(
            "<path d=\"M {:.1} {:.1} Q {:.1} {:.1} {:.1} {:.1} H {:.1} Q {:.1} {:.1} {:.1} {:.1} V {:.1} H {:.1} Z\" fill=\"var(--ps-header, {header_bg})\" />",
            hx0,
            hy0 + hr,
            hx0,
            hy0,
            hx0 + hr,
            hy0,
            hx1 - hr,
            hx1,
            hy0,
            hx1,
            hy0 + hr,
            hy1,
            hx0
        );
        let dev_pill = if plan.dev_label.is_empty() {
            String::new()
        } else {
            format!(
                "<text x=\"{:.1}\" y=\"{:.1}\" text-anchor=\"end\" font-size=\"10\" font-weight=\"600\" fill=\"var(--ps-sub, {text_sub})\">{}</text>",
                x + SVG_CARD_WIDTH - 12.0,
                y + 21.0,
                escape_xml(&plan.dev_label)
            )
        };

        let mut body_parts = String::new();
        let mut cy = y + SVG_HEADER_HEIGHT + SVG_BODY_PAD_TOP;
        for (idx, line) in plan.label_lines.iter().enumerate() {
            body_parts.push_str(&format!(
                "<text x=\"{:.1}\" y=\"{:.1}\" font-size=\"12.5\" font-weight=\"500\" fill=\"var(--ps-ink, {text_main})\">{}</text>",
                x + 12.0,
                cy + (idx as f64) * SVG_LABEL_LINE_H + 12.5,
                escape_xml(line)
            ));
        }
        cy += (plan.label_lines.len() as f64) * SVG_LABEL_LINE_H;
        if !plan.note_lines.is_empty() {
            cy += SVG_NOTE_GAP;
            for (idx, line) in plan.note_lines.iter().enumerate() {
                body_parts.push_str(&format!(
                    "<text x=\"{:.1}\" y=\"{:.1}\" font-size=\"11\" fill=\"var(--ps-sub, {text_sub})\">{}</text>",
                    x + 12.0,
                    cy + (idx as f64) * SVG_NOTE_LINE_H + 11.5,
                    escape_xml(line)
                ));
            }
        }

        let mut tray_parts = String::new();
        if plan.has_tray {
            let tx0 = x + 0.5;
            let tx1 = x + SVG_CARD_WIDTH - 0.5;
            let ty0 = y + plan.tray_offset_y;
            let ty1 = y + ch - 0.5;
            let tr = 7.0;
            tray_parts.push_str(&format!(
                "<path d=\"M {tx0:.1} {ty0:.1} H {tx1:.1} V {:.1} Q {tx1:.1} {ty1:.1} {:.1} {ty1:.1} H {:.1} Q {tx0:.1} {ty1:.1} {tx0:.1} {:.1} Z\" fill=\"var(--ps-tray, {tray_bg})\" /><line x1=\"{x:.1}\" y1=\"{ty0:.1}\" x2=\"{:.1}\" y2=\"{ty0:.1}\" stroke=\"var(--ps-rule, {rule_stroke})\" stroke-width=\"1\" />",
                ty1 - tr,
                tx1 - tr,
                tx0 + tr,
                ty1 - tr,
                x + SVG_CARD_WIDTH
            ));
            let mut ty = ty0 + SVG_TRAY_PAD_TOP;
            let mut placed = false;

            if let Some(ref mp) = plan.math_plan {
                placed = true;
                tray_parts.push_str(&render_svg_math_block(
                    mp,
                    x + 12.0,
                    ty + 1.0,
                    &kind_txt_fill,
                ));
                ty += mp.height + 2.0;
            }
            if !plan.quote_lines.is_empty() {
                if placed {
                    ty += SVG_TRAY_SECTION_GAP;
                }
                placed = true;
                let qh = (plan.quote_lines.len() as f64) * SVG_QUOTE_LINE_H;
                tray_parts.push_str(&format!(
                    "<rect x=\"{:.1}\" y=\"{:.1}\" width=\"2\" height=\"{:.1}\" rx=\"1\" fill=\"var(--ps-border, {border})\" />",
                    x + 12.0,
                    ty + 1.5,
                    (qh - 3.0).max(10.0)
                ));
                for (idx, ql) in plan.quote_lines.iter().enumerate() {
                    tray_parts.push_str(&format!(
                        "<text x=\"{:.1}\" y=\"{:.1}\" font-size=\"10.5\" fill=\"var(--ps-sub, {text_sub})\">{}</text>",
                        x + 19.0,
                        ty + (idx as f64) * SVG_QUOTE_LINE_H + 11.0,
                        escape_xml(ql)
                    ));
                }
                ty += qh;
            }
            if !plan.ai_lines.is_empty() {
                if placed {
                    ty += SVG_TRAY_SECTION_GAP;
                }
                placed = true;
                let ah = (plan.ai_lines.len() as f64) * SVG_AI_REVIEW_LINE_H;
                tray_parts.push_str(&format!(
                    "<rect x=\"{:.1}\" y=\"{:.1}\" width=\"2\" height=\"{:.1}\" rx=\"1\" fill=\"{accent}\" opacity=\"0.72\" />",
                    x + 12.0,
                    ty + 1.5,
                    (ah - 3.0).max(10.0)
                ));
                for (idx, al) in plan.ai_lines.iter().enumerate() {
                    let bl = ty + (idx as f64) * SVG_AI_REVIEW_LINE_H + 11.0;
                    if idx == 0 {
                        if let Some(rest) = al.strip_prefix("AI 审视：") {
                            tray_parts.push_str(&format!(
                                "<text x=\"{:.1}\" y=\"{bl:.1}\" font-size=\"10.5\" fill=\"var(--ps-sub, {text_sub})\"><tspan font-weight=\"600\" fill=\"{kind_txt_fill}\">AI 审视：</tspan>{}</text>",
                                x + 19.0,
                                escape_xml(rest)
                            ));
                            continue;
                        }
                    }
                    tray_parts.push_str(&format!(
                        "<text x=\"{:.1}\" y=\"{bl:.1}\" font-size=\"10.5\" fill=\"var(--ps-sub, {text_sub})\">{}</text>",
                        x + 19.0,
                        escape_xml(al)
                    ));
                }
                ty += ah;
            }
            if !plan.ref_lines.is_empty() {
                if placed {
                    ty += SVG_TRAY_SECTION_GAP;
                }
                for (idx, rline) in plan.ref_lines.iter().enumerate() {
                    tray_parts.push_str(&format!(
                        "<text x=\"{:.1}\" y=\"{:.1}\" font-size=\"10.5\" font-weight=\"500\" fill=\"{kind_txt_fill}\">{}</text>",
                        x + 12.0,
                        ty + (idx as f64) * SVG_REF_LINE_H + 11.5,
                        escape_xml(rline)
                    ));
                }
            }
        }

        let corner_ticks = if plan.is_corner_tick {
            let tl = 8.0;
            format!(
                "<path d=\"M {:.1} {:.1} V {:.1} H {:.1} M {:.1} {:.1} H {:.1} V {:.1} M {:.1} {:.1} V {:.1} H {:.1} M {:.1} {:.1} H {:.1} V {:.1}\" fill=\"none\" stroke=\"{accent}\" stroke-width=\"1.75\" stroke-linecap=\"square\" />",
                x - 0.5,
                y + tl,
                y - 0.5,
                x + tl,
                x + SVG_CARD_WIDTH - tl,
                y - 0.5,
                x + SVG_CARD_WIDTH + 0.5,
                y + tl,
                x - 0.5,
                y + ch - tl,
                y + ch + 0.5,
                x + tl,
                x + SVG_CARD_WIDTH - tl,
                y + ch + 0.5,
                x + SVG_CARD_WIDTH + 0.5,
                y + ch - tl
            )
        } else {
            String::new()
        };

        let bw = plan.badge_w;
        node_markup.push_str(&format!(
            "<g><rect x=\"{x:.1}\" y=\"{y:.1}\" width=\"{SVG_CARD_WIDTH:.0}\" height=\"{ch:.0}\" rx=\"8\" fill=\"var(--ps-card, {card_bg})\" stroke=\"var(--ps-border, {border})\" stroke-width=\"1\" />{header_path}{tray_parts}<line x1=\"{x:.1}\" y1=\"{:.1}\" x2=\"{:.1}\" y2=\"{:.1}\" stroke=\"var(--ps-rule, {rule_stroke})\" stroke-width=\"1\" /><rect x=\"{:.1}\" y=\"{:.1}\" width=\"4\" height=\"12\" rx=\"1.2\" fill=\"{accent}\" /><rect x=\"{:.1}\" y=\"{:.1}\" width=\"{bw:.1}\" height=\"18\" rx=\"4\" fill=\"{badge_fill}\" /><text x=\"{:.1}\" y=\"{:.1}\" text-anchor=\"middle\" font-size=\"10.5\" font-weight=\"700\" fill=\"{kind_txt_fill}\">{}</text>{dev_pill}{body_parts}{corner_ticks}</g>",
            y + SVG_HEADER_HEIGHT,
            x + SVG_CARD_WIDTH,
            y + SVG_HEADER_HEIGHT,
            x + 7.0,
            y + 10.0,
            x + 14.0,
            y + 7.0,
            x + 14.0 + bw / 2.0,
            y + 20.0,
            escape_xml(&plan.badge_text)
        ));
    }

    let mut light_vars = String::from(
        "--ps-bg:#f7f8f6;--ps-card:#ffffff;--ps-header:#fafaf7;--ps-tray:#f1f2ee;--ps-rule:#e2e4de;--ps-border:#d8dad4;--ps-ink:#303432;--ps-sub:#626963;--ps-edge:#8c938d;",
    );
    let mut dark_vars = String::from(
        "--ps-bg:#1d201f;--ps-card:#252827;--ps-header:#262a28;--ps-tray:#1c1f1e;--ps-rule:#343936;--ps-border:#393e3a;--ps-ink:#e4e6e3;--ps-sub:#aeb5af;--ps-edge:#78807a;",
    );
    for &(k, _, lf, df, lt, dt) in SVG_KIND_SPECS {
        light_vars.push_str(&format!("--ps-fill-{k}:{lf};--ps-text-{k}:{lt};"));
        dark_vars.push_str(&format!("--ps-fill-{k}:{df};--ps-text-{k}:{dt};"));
    }

    let style_block = match svg_theme {
        SvgThemeMode::Adaptive => format!(
            "<style>:root{{{light_vars}}}@media(prefers-color-scheme:dark){{:root{{{dark_vars}}}}}</style>"
        ),
        SvgThemeMode::Dark => format!("<style>:root{{{dark_vars}}}</style>"),
        SvgThemeMode::Light => format!("<style>:root{{{light_vars}}}</style>"),
    };

    let avail_title_px = ((width.saturating_sub(pad * 2 + right_meta_px)) as f64).max(96.0);
    let max_title_units = (avail_title_px / 9.2).max(10.0);
    let clean_title = truncate_graphemes(raw_title, max_title_units, text_grapheme_units, 1.5);

    let svg = format!(
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?><svg xmlns=\"http://www.w3.org/2000/svg\" width=\"{width}\" height=\"{height}\" viewBox=\"0 0 {width} {height}\" data-ps-theme=\"{}\" font-family=\"-apple-system, BlinkMacSystemFont, 'PingFang SC', 'Microsoft YaHei', sans-serif\">{style_block}<rect width=\"{width}\" height=\"{height}\" fill=\"var(--ps-bg, {bg})\" /><text x=\"{pad}\" y=\"{}\" font-size=\"18\" font-weight=\"600\" fill=\"var(--ps-ink, {text_main})\">{}</text><text x=\"{}\" y=\"{}\" text-anchor=\"end\" font-size=\"11.5\" fill=\"var(--ps-sub, {text_sub})\">{}</text>{edge_path_markup}{node_markup}{edge_label_markup}</svg>",
        svg_theme.as_str(),
        pad + 10,
        escape_xml(&clean_title),
        width.saturating_sub(pad),
        pad + 10,
        escape_xml(&counter_text)
    );
    (svg, width, height)
}

pub fn export_svg(
    title: &str,
    graph: &Value,
    include_candidates: bool,
    horizontal: bool,
    svg_theme: SvgThemeMode,
    references: Option<&[Value]>,
) -> Vec<u8> {
    let (svg, _, _) = render_board_svg(
        title,
        graph,
        include_candidates,
        horizontal,
        svg_theme,
        references,
    );
    svg.into_bytes()
}
