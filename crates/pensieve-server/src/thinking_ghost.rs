//! Deterministic detection and in-place promotion of answered `ghost_question` cards.
//!
//! Matches `server/thinking_graph.py::collect_answered_ghost_spans`,
//! `build_answered_ghost_pre_ops`, and `build_answered_ghost_fallback_child_ops`.

use std::collections::HashSet;

use pensieve_domain::{verify_evidence_quote, TextCoordIndex, Utf8ByteRange};
use pensieve_thinking::is_incomplete_trailing_clause;
use serde_json::{json, Value};

#[derive(Debug, Clone)]
pub(crate) struct AnsweredGhostSpan {
    pub ghost_id: String,
    pub topic_label: String,
    pub parent_id: Option<String>,
    pub line_start_cp: usize,
    pub prefix_end_cp: usize,
    pub prefix_quote: String,
    pub answer_start_cp: usize,
    pub answer_end_cp: usize,
    pub answer_quote: String,
}

fn clean_ghost_topic(raw: &str) -> String {
    let trimmed = raw.trim();
    for prefix in ["待思考：", "待思考:", "追问：", "追问:", "盲点：", "盲点:"] {
        if let Some(rest) = trimmed.strip_prefix(prefix) {
            return rest.trim().to_owned();
        }
    }
    trimmed.to_owned()
}

fn is_substantive_answer(raw: &str) -> bool {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return false;
    }
    let substantive_count = trimmed
        .chars()
        .filter(|c| {
            !c.is_whitespace()
                && !matches!(
                    c,
                    '_' | '＿' | '…' | '—' | '-' | '？' | '?' | '。' | '，' | ',' | '：' | ':'
                )
        })
        .count();
    if substantive_count < 4 {
        return false;
    }
    !is_incomplete_trailing_clause(trimmed)
}

fn classify_answer_kind(answer_text: &str) -> &'static str {
    const CONCLUSION_CUES: [&str; 10] = [
        "判断是",
        "认为",
        "看法是",
        "主张是",
        "结论是",
        "建议是",
        "建议",
        "应当",
        "应该",
        "核心是",
    ];
    const ACTION_CUES: [&str; 8] = [
        "核对", "验证", "计划", "打算", "准备", "先看", "重点", "测试",
    ];
    if CONCLUSION_CUES.iter().any(|k| answer_text.contains(k)) {
        "conclusion"
    } else if ACTION_CUES.iter().any(|k| answer_text.contains(k)) {
        "action"
    } else {
        "fact"
    }
}

fn detect_single_ghost_answer(
    raw_text: &str,
    coord: &TextCoordIndex,
    ghost_node: &Value,
) -> Option<AnsweredGhostSpan> {
    let ghost_id = ghost_node
        .get("id")
        .and_then(Value::as_str)?
        .trim()
        .to_owned();
    if ghost_id.is_empty() {
        return None;
    }
    let raw_label = ghost_node
        .get("label")
        .and_then(Value::as_str)
        .unwrap_or("");
    let topic_label = clean_ghost_topic(raw_label);
    if topic_label.is_empty() {
        return None;
    }
    let parent_id = ghost_node
        .get("parent_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned);

    let skeleton = ghost_node
        .get("insert_skeleton")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())?;
    let trimmed_skel = skeleton.trim_end_matches(['_', '＿', ' ']);
    if trimmed_skel.is_empty() {
        return None;
    }

    // Collect lines with UTF-8 byte bounds and scan from bottom so latest answer wins.
    let mut lines: Vec<(usize, usize, &str)> = Vec::new();
    let mut cursor = 0usize;
    for raw_line in raw_text.split('\n') {
        let end = cursor + raw_line.len();
        lines.push((cursor, end, raw_line));
        cursor = end + 1;
    }

    for &(line_start, line_end, line_text) in lines.iter().rev() {
        let Some(rel_idx) = line_text.find(trimmed_skel) else {
            continue;
        };
        let prefix_abs_start = line_start + rel_idx;
        let prefix_abs_end = prefix_abs_start + trimmed_skel.len();
        if prefix_abs_end > line_end {
            continue;
        }
        let tail = &raw_text[prefix_abs_end..line_end];
        let lead_ws = tail.len() - tail.trim_start().len();
        let ans_trimmed = tail.trim();
        let ans_start_byte = prefix_abs_end + lead_ws;
        let ans_end_byte = ans_start_byte + ans_trimmed.len();

        if !is_substantive_answer(ans_trimmed) {
            return None;
        }
        let prefix_cp = coord
            .utf8_to_codepoints(Utf8ByteRange::new(prefix_abs_start, prefix_abs_end))
            .ok()?;
        let ans_cp = coord
            .utf8_to_codepoints(Utf8ByteRange::new(ans_start_byte, ans_end_byte))
            .ok()?;
        let prefix_quote = raw_text[prefix_abs_start..prefix_abs_end].to_owned();
        let answer_quote = raw_text[ans_start_byte..ans_end_byte].to_owned();
        if !verify_evidence_quote(raw_text, prefix_cp.start, prefix_cp.end, &prefix_quote)
            || !verify_evidence_quote(raw_text, ans_cp.start, ans_cp.end, &answer_quote)
        {
            return None;
        }

        return Some(AnsweredGhostSpan {
            ghost_id,
            topic_label,
            parent_id,
            line_start_cp: prefix_cp.start,
            prefix_end_cp: prefix_cp.end,
            prefix_quote,
            answer_start_cp: ans_cp.start,
            answer_end_cp: ans_cp.end,
            answer_quote,
        });
    }
    None
}

/// Scans `working_graph` for `ghost_question` cards answered in `clean_body` and builds
/// deterministic in-place promotion (`ghost_question` -> `issue`) + answer child ops.
#[must_use]
pub(crate) fn build_answered_ghost_promotion_ops(
    clean_body: &str,
    working_graph: &Value,
) -> Vec<Value> {
    if clean_body.trim().is_empty() {
        return Vec::new();
    }
    let Some(nodes) = working_graph.get("nodes").and_then(Value::as_array) else {
        return Vec::new();
    };
    let coord = TextCoordIndex::new(clean_body);
    let existing_ids: HashSet<String> = nodes
        .iter()
        .filter_map(|n| n.get("id").and_then(Value::as_str).map(str::to_owned))
        .collect();

    let mut ops = Vec::new();
    for node in nodes {
        if node.get("kind").and_then(Value::as_str) != Some("ghost_question") {
            continue;
        }
        let Some(span) = detect_single_ghost_answer(clean_body, &coord, node) else {
            continue;
        };
        let promoted_label: String = span.topic_label.chars().take(240).collect();
        ops.push(json!({
            "op": "upsert_node",
            "id": span.ghost_id,
            "kind": "issue",
            "tag": "子议题",
            "icon": "🧭",
            "label": promoted_label,
            "parent_id": span.parent_id,
            "origin": "body",
            "stage": "committed",
            "evidence": {
                "start": span.line_start_cp,
                "end": span.prefix_end_cp,
                "quote": span.prefix_quote,
                "source_type": "diary_body",
            },
        }));
        if let Some(ref pid) = span.parent_id {
            ops.push(json!({
                "op": "upsert_edge",
                "id": format!("e_{pid}_{}", span.ghost_id),
                "from": pid,
                "to": span.ghost_id,
                "relation": "拆解子问题",
                "edge_kind": "tree",
            }));
        }

        let mut child_id = format!("{}_ans", span.ghost_id);
        let mut suffix = 2usize;
        while existing_ids.contains(&child_id) {
            child_id = format!("{}_ans_{suffix}", span.ghost_id);
            suffix += 1;
        }
        let answer_kind = classify_answer_kind(&span.answer_quote);
        let (ans_tag, ans_icon) = match answer_kind {
            "conclusion" => ("核心主张", "💡"),
            "action" => ("核对计划", "🔧"),
            _ => ("补充回答", "📌"),
        };
        let mut child_node = json!({
            "op": "upsert_node",
            "id": child_id,
            "kind": answer_kind,
            "tag": ans_tag,
            "icon": ans_icon,
            "label": span.answer_quote.trim_end_matches(['。', '！', '？', '!', '?', '；', ';']),
            "parent_id": span.ghost_id,
            "origin": "body",
            "stage": "committed",
            "evidence": {
                "start": span.answer_start_cp,
                "end": span.answer_end_cp,
                "quote": span.answer_quote,
                "source_type": "diary_body",
            },
        });
        if answer_kind == "conclusion" {
            if let Some(map) = child_node.as_object_mut() {
                map.insert(
                    "ai_review".to_owned(),
                    Value::String(
                        "该判断明确了核心主张，建议补充成立前提与边界反例以便后续验证。"
                            .to_owned(),
                    ),
                );
            }
        }
        ops.push(child_node);
        ops.push(json!({
            "op": "upsert_edge",
            "id": format!("e_{}_{child_id}", span.ghost_id),
            "from": span.ghost_id,
            "to": child_id,
            "relation": "回答判断",
            "edge_kind": "tree",
        }));
    }
    ops
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn answered_ghost_promotes_in_place_and_spawns_verified_answer_child() {
        let skeleton = "关于这个方向的边界条件和验证标准，我打算先核对：";
        let body = format!("核心问题：图谱设计。\n\n{skeleton}重点核对首字延迟与显存峰值指标。");
        let graph = json!({
            "nodes": [
                { "id": "n_root", "kind": "issue", "label": "核心问题：图谱设计", "parent_id": null },
                {
                    "id": "g_abc123",
                    "kind": "ghost_question",
                    "label": "待思考：这个方向最容易忽略的边界条件或验证指标是什么？",
                    "parent_id": "n_root",
                    "insert_skeleton": skeleton,
                    "origin": "body",
                    "stage": "committed"
                }
            ],
            "edges": []
        });

        let ops = build_answered_ghost_promotion_ops(&body, &graph);
        assert!(ops.len() >= 4, "expected promote + edge + answer + edge");
        assert_eq!(ops[0]["id"], json!("g_abc123"));
        assert_eq!(ops[0]["kind"], json!("issue"));
        assert_eq!(ops[2]["id"], json!("g_abc123_ans"));
        assert_eq!(ops[2]["parent_id"], json!("g_abc123"));
        assert_eq!(ops[2]["kind"], json!("action"));
        let ev = &ops[2]["evidence"];
        let s = ev["start"].as_u64().expect("start") as usize;
        let e = ev["end"].as_u64().expect("end") as usize;
        let q = ev["quote"].as_str().expect("quote");
        assert!(verify_evidence_quote(&body, s, e, q));
        assert!(q.contains("重点核对首字延迟与显存峰值指标"));
    }

    #[test]
    fn unanswered_or_short_ghost_is_not_promoted() {
        let skeleton = "关于这个方向的边界条件和验证标准，我打算先核对：";
        let body = format!("核心问题：图谱设计。\n\n{skeleton}先看");
        let graph = json!({
            "nodes": [
                {
                    "id": "g_abc123",
                    "kind": "ghost_question",
                    "label": "待思考：边界条件是什么？",
                    "parent_id": "n_root",
                    "insert_skeleton": skeleton
                }
            ],
            "edges": []
        });
        assert!(build_answered_ghost_promotion_ops(&body, &graph).is_empty());
    }
}
