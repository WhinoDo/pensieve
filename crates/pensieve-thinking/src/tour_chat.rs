//! Deterministic structural camera tour planner and card-anchored full-context Q&A messages.

use std::collections::{HashMap, HashSet};

use serde_json::{json, Value};

use crate::divergence_tour::{
    card_kind_cn_label, extract_node_ancestor_path, synthesize_graph_to_markdown,
    CARD_CHAT_SYSTEM_PROMPT, MAX_CARD_CHAT_CONTEXT_CHARS,
};
use crate::graph_state::normalize_graph_state;
use crate::sanitize::slice_chars;
use crate::ThinkingError;

/// Deterministic structural tour planner producing `[overview, milestone...]` camera stops.
#[must_use]
pub fn plan_structural_tour_stops(
    graph: &Value,
    root_node_id: Option<&str>,
    max_milestones: usize,
) -> Vec<Value> {
    let state = normalize_graph_state(graph);
    let Some(all_nodes) = state.get("nodes").and_then(Value::as_array) else {
        return Vec::new();
    };
    let ghost_count = all_nodes
        .iter()
        .filter(|n| n.get("kind").and_then(Value::as_str) == Some("ghost_question"))
        .count();

    let mut solid_nodes: Vec<&Value> = all_nodes
        .iter()
        .filter(|n| {
            n.get("kind").and_then(Value::as_str) != Some("ghost_question")
                && n.get("stage").and_then(Value::as_str) != Some("candidate")
        })
        .collect();
    if solid_nodes.is_empty() {
        solid_nodes = all_nodes
            .iter()
            .filter(|n| n.get("kind").and_then(Value::as_str) != Some("ghost_question"))
            .collect();
    }
    if solid_nodes.is_empty() {
        return Vec::new();
    }

    let by_id: HashMap<&str, &Value> = solid_nodes
        .iter()
        .filter_map(|&n| n.get("id").and_then(Value::as_str).map(|id| (id, n)))
        .collect();
    let mut children_map: HashMap<&str, Vec<&Value>> = HashMap::new();
    let mut roots: Vec<&Value> = Vec::new();
    for &n in &solid_nodes {
        let nid = n.get("id").and_then(Value::as_str).unwrap_or("");
        let pid = n
            .get("parent_id")
            .and_then(Value::as_str)
            .filter(|&p| !p.is_empty() && p != nid && by_id.contains_key(p));
        match pid {
            Some(p) => children_map.entry(p).or_default().push(n),
            None => roots.push(n),
        }
    }

    if let Some(clean_root) = root_node_id
        .map(str::trim)
        .filter(|r| !r.is_empty() && by_id.contains_key(r))
    {
        let mut scoped = Vec::new();
        let mut stack = vec![by_id[clean_root]];
        let mut seen = HashSet::new();
        while let Some(cur) = stack.pop() {
            let cid = cur.get("id").and_then(Value::as_str).unwrap_or("");
            if !seen.insert(cid) {
                continue;
            }
            scoped.push(cur);
            if let Some(kids) = children_map.get(cid) {
                for &k in kids.iter().rev() {
                    stack.push(k);
                }
            }
        }
        solid_nodes = scoped;
        roots = vec![by_id[clean_root]];
    }

    let all_solid_ids: Vec<String> = solid_nodes
        .iter()
        .filter_map(|n| n.get("id").and_then(Value::as_str).map(str::to_string))
        .collect();
    let first_root_id = roots
        .first()
        .and_then(|r| r.get("id").and_then(Value::as_str))
        .unwrap_or(&all_solid_ids[0])
        .to_string();
    let root_titles = roots
        .iter()
        .take(3)
        .map(|r| {
            format!(
                "“{}”",
                slice_chars(r.get("label").and_then(Value::as_str).unwrap_or(""), 24)
            )
        })
        .collect::<Vec<_>>()
        .join("、");
    let ghost_tail = if ghost_count > 0 {
        format!("；末端还留有 {ghost_count} 处待思考追问可供补全。")
    } else {
        "。下面我们按核心议题、关键分叉与收敛结论逐站推进。".to_string()
    };

    let mut stops = vec![json!({
        "kind": "overview",
        "title": "全局脉络总览",
        "primary_node_id": first_root_id,
        "focus_node_ids": all_solid_ids,
        "narration": format!("整幅思考图谱围绕{root_titles}展开，共沉淀 {} 张实线卡片{ghost_tail}", solid_nodes.len()),
    })];

    let cap = max_milestones.max(1);
    let mut covered = HashSet::new();
    let mut push_milestone =
        |primary_id: &str, related: &[&str], title: &str, narration: String| {
            if stops.len() > cap || covered.contains(primary_id) || !by_id.contains_key(primary_id)
            {
                return;
            }
            covered.insert(primary_id.to_string());
            let mut focus = vec![primary_id.to_string()];
            for &rid in related {
                if by_id.contains_key(rid) && !focus.iter().any(|x| x == rid) && focus.len() < 4 {
                    focus.push(rid.to_string());
                }
            }
            stops.push(json!({
                "kind": "milestone",
                "title": slice_chars(title, 22),
                "primary_node_id": primary_id,
                "focus_node_ids": focus,
                "narration": narration,
            }));
        };

    for (idx, &root) in roots.iter().take(2).enumerate() {
        let rid = root.get("id").and_then(Value::as_str).unwrap_or("");
        let rlabel = root.get("label").and_then(Value::as_str).unwrap_or("");
        let kids = children_map.get(rid).cloned().unwrap_or_default();
        let rel_ids: Vec<&str> = kids
            .iter()
            .filter_map(|k| k.get("id").and_then(Value::as_str))
            .take(3)
            .collect();
        let prefix = if roots.len() > 1 {
            format!("主线 {}：", idx + 1)
        } else {
            "核心议题：".to_string()
        };
        push_milestone(
            rid,
            &rel_ids,
            &format!("{prefix}{}", slice_chars(rlabel, 12)),
            format!(
                "这里确立了思考起点“{rlabel}”，向下延伸出 {} 张推演卡片。",
                kids.len()
            ),
        );
    }

    for &node in &solid_nodes {
        let nid = node.get("id").and_then(Value::as_str).unwrap_or("");
        let kids = children_map.get(nid).cloned().unwrap_or_default();
        let opts: Vec<&Value> = kids
            .iter()
            .copied()
            .filter(|c| c.get("kind").and_then(Value::as_str) == Some("option"))
            .collect();
        if opts.len() >= 2 {
            let primary_opt = opts[0].get("id").and_then(Value::as_str).unwrap_or("");
            let mut rel = vec![nid];
            for o in opts.iter().skip(1).take(2) {
                if let Some(oid) = o.get("id").and_then(Value::as_str) {
                    rel.push(oid);
                }
            }
            push_milestone(
                primary_opt,
                &rel,
                "关键方案分叉对比",
                format!(
                    "在“{}”下分化出 {} 条竞争备选路线。",
                    slice_chars(node.get("label").and_then(Value::as_str).unwrap_or(""), 22),
                    opts.len()
                ),
            );
        }
    }

    for target_kind in ["con", "source", "conclusion", "action"] {
        if let Some(&node) = solid_nodes
            .iter()
            .find(|n| n.get("kind").and_then(Value::as_str) == Some(target_kind))
        {
            let nid = node.get("id").and_then(Value::as_str).unwrap_or("");
            let pid = node.get("parent_id").and_then(Value::as_str).unwrap_or("");
            let lbl = node.get("label").and_then(Value::as_str).unwrap_or("");
            let kind_cn = card_kind_cn_label(target_kind);
            push_milestone(
                nid,
                &[pid],
                &format!("{kind_cn}：{}", slice_chars(lbl, 12)),
                format!("聚焦{kind_cn}卡片：“{lbl}”。"),
            );
        }
    }
    stops
}

/// Builds read-only card-anchored full-context Q&A chat messages (`[system, ...history, user]`).
#[allow(clippy::too_many_arguments)]
pub fn build_card_chat_messages(
    graph: &Value,
    target_node_id: &str,
    question: &str,
    body: &str,
    history: &[Value],
    profile_snapshot: Option<&str>,
    reference_summaries: &[Value],
    reference_chunks: &[Value],
) -> Result<Vec<Value>, ThinkingError> {
    let state = normalize_graph_state(graph);
    let ancestor_path = extract_node_ancestor_path(&state, target_node_id, 12);
    let Some(target_node) = ancestor_path.last() else {
        return Err(ThinkingError::TargetNodeNotFound(
            target_node_id.to_string(),
        ));
    };

    let system_content = match profile_snapshot.map(str::trim).filter(|s| !s.is_empty()) {
        Some(prof) => format!(
            "{CARD_CHAT_SYSTEM_PROMPT}\n\n[PERSONAL_PROFILE]\n{}",
            slice_chars(prof, 550)
        ),
        None => CARD_CHAT_SYSTEM_PROMPT.to_string(),
    };

    let target_kind = target_node
        .get("kind")
        .and_then(Value::as_str)
        .unwrap_or("fact");
    let target_label = target_node
        .get("label")
        .and_then(Value::as_str)
        .unwrap_or("");
    let mut lines = vec![
        format!("[CARD_ANCHORED_QA target_id={target_node_id} kind={target_kind}]"),
        String::new(),
        "【当前选中的锚点卡片】".to_string(),
        format!("- 类型：{}", card_kind_cn_label(target_kind)),
        format!("- 卡片内容：{}", target_label.trim()),
    ];
    if let Some(note) = target_node
        .get("note")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        lines.push(format!("- 卡片备注：{note}"));
    }
    lines.push(String::new());
    lines.push("【该卡片在树中的上游推理路径（根 → 当前卡片）】".to_string());
    for (idx, anc) in ancestor_path.iter().enumerate() {
        let aid = anc.get("id").and_then(Value::as_str).unwrap_or("");
        let akind = card_kind_cn_label(anc.get("kind").and_then(Value::as_str).unwrap_or("fact"));
        let alabel = anc
            .get("label")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let tag = if aid == target_node_id {
            "★ 当前卡片".to_string()
        } else {
            format!("第 {} 层", idx + 1)
        };
        lines.push(format!("- ({tag} · {akind}) {alabel}"));
    }

    let synth = synthesize_graph_to_markdown(&state, true);
    lines.push(String::new());
    lines.push("【全文内容（日记/画板正文与图谱全量合流）】".to_string());
    if !body.trim().is_empty() {
        lines.push(slice_chars(body.trim(), 3600));
    } else if !synth.markdown.is_empty() {
        lines.push(slice_chars(&synth.markdown, 4200));
    }

    for r in reference_summaries.iter().take(4) {
        let title = r
            .get("title")
            .and_then(Value::as_str)
            .unwrap_or("未命名文献");
        let sum = r.get("summary_text").and_then(Value::as_str).unwrap_or("");
        lines.push(format!("- 《{title}》：{}", slice_chars(sum.trim(), 220)));
    }
    for c in reference_chunks.iter().take(4) {
        let title = c.get("doc_title").and_then(Value::as_str).unwrap_or("");
        let text = c.get("chunk_text").and_then(Value::as_str).unwrap_or("");
        lines.push(format!("[《{title}》]\n{}", slice_chars(text.trim(), 700)));
    }

    let joined = lines.join("\n");
    let context_block = if joined.chars().count() > MAX_CARD_CHAT_CONTEXT_CHARS {
        format!("{}…", slice_chars(&joined, MAX_CARD_CHAT_CONTEXT_CHARS - 1))
    } else {
        joined
    };

    let mut messages = vec![json!({ "role": "system", "content": system_content })];
    let clean_history: Vec<(String, String)> = history
        .iter()
        .rev()
        .take(10)
        .collect::<Vec<_>>()
        .into_iter()
        .rev()
        .filter_map(|turn| {
            let role = turn.get("role").and_then(Value::as_str)?.trim();
            let content = turn.get("content").and_then(Value::as_str)?.trim();
            (matches!(role, "user" | "assistant") && !content.is_empty())
                .then(|| (role.to_string(), slice_chars(content, 1600)))
        })
        .collect();

    let clean_q = slice_chars(question.trim(), 2000);
    if clean_history.is_empty() {
        messages.push(json!({
            "role": "user",
            "content": format!("{context_block}\n\n【用户围绕该卡片的提问】\n{clean_q}"),
        }));
    } else {
        let mut first_user_inserted = false;
        for (role, content) in clean_history {
            if role == "user" && !first_user_inserted {
                messages.push(json!({
                    "role": "user",
                    "content": format!("{context_block}\n\n【对话历史 - 用户首问】\n{content}"),
                }));
                first_user_inserted = true;
            } else {
                messages.push(json!({ "role": role, "content": content }));
            }
        }
        messages.push(json!({
            "role": "user",
            "content": format!("【用户继续围绕该卡片追问】\n{clean_q}"),
        }));
    }
    Ok(messages)
}
