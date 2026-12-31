//! Node-level localized divergence prompts & XGrammar schemas, personal Markdown synthesis,
//! structural camera tour planner, and card-anchored full-context Q&A messages.

use std::collections::{HashMap, HashSet};
use std::fmt;
use std::str::FromStr;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::graph_state::{clean_latex_expression, normalize_graph_state};
use crate::sanitize::slice_chars;
use crate::schema::{build_divergence_ops_json_schema, DIVERGENCE_SCHEMA_NAME};
pub use crate::tour_chat::{build_card_chat_messages, plan_structural_tour_stops};
use crate::ThinkingError;

pub const MAX_DIVERGE_CARDS: usize = 4;
pub const MAX_DIVERGE_CONTEXT_CHARS: usize = 10_000;
pub const MAX_CARD_CHAT_CONTEXT_CHARS: usize = 12_000;

pub const DIVERGENCE_SYSTEM_PROMPT: &str =
    "你是 Pensieve 的深度节点发散助手。用户选中了思考图谱上的一个目标节点，希望围绕它向更深层次、更细颗粒度发散。\n\
     请严格按 JSON Schema 输出 {\"focus_angle\":\"...\",\"ops\":[...]}，禁止输出 Markdown 代码块或额外解释。\n\
     每次严格只生成 2–4 张聚焦的直接子节点（以 d_ 开头，parent_id 严格等于当前目标节点 id）。";

pub const CARD_CHAT_SYSTEM_PROMPT: &str =
    "你是 Pensieve 的卡片锚定全文问答助手。用户在思考图谱上选中了一张具体的语义卡片并向你提问。\n\
     请以当前选中卡片为支点归纳其在全文与思考树中的全局位置，紧扣卡片备注、引文与挂载文献回答，绝不修改卡片或输出 GraphOp JSON。";

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DivergeMode {
    FreePrompt,
    DrillDown,
    Challenge,
    Actionize,
    BroadExplore,
}

impl DivergeMode {
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::FreePrompt => "free_prompt",
            Self::DrillDown => "drill_down",
            Self::Challenge => "challenge",
            Self::Actionize => "actionize",
            Self::BroadExplore => "broad_explore",
        }
    }

    #[must_use]
    pub const fn mode_hint(self) -> &'static str {
        match self {
            Self::FreePrompt => "围绕用户的局部追问或补充笔记，在目标节点下展开紧扣语境的子节点。",
            Self::DrillDown => {
                "向更深层、更细颗粒度拆解目标节点的核心机制、组成要素或文献中的技术细节。"
            }
            Self::Challenge => "审视目标节点的隐含前提、边界条件、反例场景与潜在风险代价。",
            Self::Actionize => "将目标节点拆解为可执行、可验证的具体行动步骤与验收指标。",
            Self::BroadExplore => {
                "跳出局部细节，补充跨领域对照方案、主流流派或值得进一步查证的新方向。"
            }
        }
    }
}

impl fmt::Display for DivergeMode {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for DivergeMode {
    type Err = ThinkingError;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s.trim() {
            "free_prompt" => Ok(Self::FreePrompt),
            "drill_down" => Ok(Self::DrillDown),
            "challenge" => Ok(Self::Challenge),
            "actionize" => Ok(Self::Actionize),
            "broad_explore" => Ok(Self::BroadExplore),
            other => Err(ThinkingError::InvalidDivergeMode(other.to_string())),
        }
    }
}

pub(crate) fn card_kind_cn_label(kind: &str) -> &'static str {
    match kind {
        "issue" => "核心议题",
        "conclusion" => "判断结论",
        "formula" => "数学公式",
        "fact" => "事实约束",
        "action" => "行动计划",
        "option" => "备选方案",
        "pro" => "支撑论据",
        "con" => "潜在顾虑",
        "source" => "参考文献",
        "ghost_question" => "待思考盲点",
        _ => "核心节点",
    }
}

#[must_use]
pub fn extract_node_ancestor_path(
    graph: &Value,
    target_node_id: &str,
    max_hops: usize,
) -> Vec<Value> {
    let state = normalize_graph_state(graph);
    let Some(nodes) = state.get("nodes").and_then(Value::as_array) else {
        return Vec::new();
    };
    let by_id: HashMap<&str, &Value> = nodes
        .iter()
        .filter_map(|n| n.get("id").and_then(Value::as_str).map(|id| (id, n)))
        .collect();
    let mut path = Vec::new();
    let mut seen = HashSet::new();
    let mut cursor = by_id.contains_key(target_node_id).then_some(target_node_id);
    while let Some(cid) = cursor {
        if path.len() >= max_hops || !seen.insert(cid) {
            break;
        }
        let Some(&node) = by_id.get(cid) else { break };
        path.push(node.clone());
        cursor = node
            .get("parent_id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty());
    }
    path.reverse();
    path
}

/// Builds the lean `H1-a` XGrammar `response_format` for node divergence (`minItems=1` floor
/// prevents valid empty `"ops": []` outputs on `Qwen4-35B-A3B`).
#[must_use]
pub fn build_divergence_response_format(max_items: usize) -> Value {
    build_divergence_response_format_with_min(max_items, 1)
}

/// Builds the lean `H1-a` XGrammar `response_format` for node divergence with configurable `minItems`.
#[must_use]
pub fn build_divergence_response_format_with_min(max_items: usize, min_items: usize) -> Value {
    json!({
        "type": "json_schema",
        "json_schema": {
            "name": DIVERGENCE_SCHEMA_NAME,
            "strict": true,
            "schema": build_divergence_ops_json_schema(max_items, min_items),
        }
    })
}

pub fn build_node_divergence_messages(
    graph: &Value,
    target_node_id: &str,
    mode: DivergeMode,
    user_prompt: &str,
    profile_snapshot: Option<&str>,
    reference_summaries: &[Value],
    reference_chunks: &[Value],
) -> Result<Vec<Value>, ThinkingError> {
    let state = normalize_graph_state(graph);
    let ancestor_path = extract_node_ancestor_path(&state, target_node_id, 6);
    let Some(target_node) = ancestor_path.last() else {
        return Err(ThinkingError::TargetNodeNotFound(
            target_node_id.to_string(),
        ));
    };
    let system_content = match profile_snapshot.map(str::trim).filter(|s| !s.is_empty()) {
        Some(prof) => format!(
            "{DIVERGENCE_SYSTEM_PROMPT}\n\n[PERSONAL_PROFILE]\n{}",
            slice_chars(prof, 650)
        ),
        None => DIVERGENCE_SYSTEM_PROMPT.to_string(),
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
        format!(
            "[NODE_DIVERGE mode={} target_id={target_node_id} target_kind={target_kind}]",
            mode.as_str()
        ),
        format!("发散目标：{}", mode.mode_hint()),
        String::new(),
        "【思维祖先路径（根 → 当前目标节点）】".to_string(),
    ];
    for (idx, anc) in ancestor_path.iter().enumerate() {
        let aid = anc.get("id").and_then(Value::as_str).unwrap_or("");
        let akind = anc.get("kind").and_then(Value::as_str).unwrap_or("fact");
        let alabel = anc.get("label").and_then(Value::as_str).unwrap_or("");
        let marker = if aid == target_node_id {
            "★ 当前目标".to_string()
        } else {
            format!("L{}", idx + 1)
        };
        let mut line = format!("- ({marker}) [{aid} | {akind}] {alabel}");
        if let Some(ltx) = anc
            .get("latex")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
        {
            line.push_str(&format!(" | LaTeX: {}", slice_chars(ltx, 160)));
        }
        lines.push(line);
    }
    if let Some(nodes) = state.get("nodes").and_then(Value::as_array) {
        let kids: Vec<&Value> = nodes
            .iter()
            .filter(|n| {
                n.get("parent_id").and_then(Value::as_str) == Some(target_node_id)
                    && n.get("stage").and_then(Value::as_str) != Some("candidate")
            })
            .take(10)
            .collect();
        if !kids.is_empty() {
            lines.push(String::new());
            lines.push("【目标节点已有子节点（勿重复生成）】".to_string());
            for c in kids {
                lines.push(format!(
                    "- [{} | {}] {}",
                    c.get("id").and_then(Value::as_str).unwrap_or(""),
                    c.get("kind").and_then(Value::as_str).unwrap_or("fact"),
                    c.get("label").and_then(Value::as_str).unwrap_or("")
                ));
            }
        }
    }
    if !user_prompt.trim().is_empty() {
        lines.extend([
            String::new(),
            "【用户围绕当前节点的补充输入 / 追问】".to_string(),
            slice_chars(user_prompt.trim(), 1200),
        ]);
    }
    for r in reference_summaries.iter().take(4) {
        lines.push(format!(
            "- doc_id={} 《{}》：{}",
            r.get("doc_id").and_then(Value::as_str).unwrap_or(""),
            r.get("title")
                .and_then(Value::as_str)
                .unwrap_or("未命名文献"),
            slice_chars(
                r.get("summary_text")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim(),
                260
            )
        ));
    }
    for chunk in reference_chunks.iter().take(6) {
        lines.push(format!(
            "[source_doc_id={} | 《{}》 - {}]\n{}",
            chunk.get("doc_id").and_then(Value::as_str).unwrap_or(""),
            chunk.get("doc_title").and_then(Value::as_str).unwrap_or(""),
            chunk.get("heading").and_then(Value::as_str).unwrap_or(""),
            slice_chars(
                chunk
                    .get("chunk_text")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim(),
                900
            )
        ));
    }
    lines.extend([String::new(), format!("请为目标节点 {target_node_id}（{target_label}）生成 2–4 张深入且互不重复的子节点操作。")]);
    let joined = lines.join("\n");
    let user_content = if joined.chars().count() > MAX_DIVERGE_CONTEXT_CHARS {
        format!("{}…", slice_chars(&joined, MAX_DIVERGE_CONTEXT_CHARS - 1))
    } else {
        joined
    };
    Ok(vec![
        json!({ "role": "system", "content": system_content }),
        json!({ "role": "user", "content": user_content }),
    ])
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SynthesizedMarkdown {
    pub markdown: String,
    pub included_node_ids: Vec<String>,
    pub excluded_reference_count: usize,
    pub excluded_candidate_count: usize,
}

#[must_use]
pub fn synthesize_graph_to_markdown(
    graph: &Value,
    include_reference_footnotes: bool,
) -> SynthesizedMarkdown {
    let state = normalize_graph_state(graph);
    let Some(nodes) = state.get("nodes").and_then(Value::as_array) else {
        return SynthesizedMarkdown {
            markdown: String::new(),
            included_node_ids: Vec::new(),
            excluded_reference_count: 0,
            excluded_candidate_count: 0,
        };
    };
    let all_by_id: HashMap<&str, &Value> = nodes
        .iter()
        .filter_map(|n| n.get("id").and_then(Value::as_str).map(|id| (id, n)))
        .collect();
    let mut kept_ids = HashSet::new();
    let mut kept_order = Vec::new();
    let mut excluded_reference_count = 0usize;
    let mut excluded_candidate_count = 0usize;
    let mut reference_titles: Vec<String> = Vec::new();

    for node in nodes {
        let Some(nid) = node
            .get("id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
        else {
            continue;
        };
        let stage = node
            .get("stage")
            .and_then(Value::as_str)
            .unwrap_or("committed");
        let kind = node.get("kind").and_then(Value::as_str).unwrap_or("fact");
        let origin = node.get("origin").and_then(Value::as_str).unwrap_or("body");
        let eligible = node
            .get("personal_eligible")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        if stage == "candidate" {
            excluded_candidate_count += 1;
        } else if kind == "source" {
            excluded_reference_count += 1;
            let lbl = node
                .get("label")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim();
            if !lbl.is_empty() && !reference_titles.iter().any(|x| x == lbl) {
                reference_titles.push(lbl.to_string());
            }
        } else if origin == "reference" && !eligible {
            excluded_reference_count += 1;
        } else if kind != "ghost_question" {
            kept_ids.insert(nid);
            kept_order.push(node);
        }
    }
    if kept_order.is_empty() {
        return SynthesizedMarkdown {
            markdown: String::new(),
            included_node_ids: Vec::new(),
            excluded_reference_count,
            excluded_candidate_count,
        };
    }

    let mut roots: Vec<&Value> = Vec::new();
    let mut children_map: HashMap<&str, Vec<&Value>> = HashMap::new();
    for &node in &kept_order {
        let mut cur = node
            .get("parent_id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty());
        let mut seen = HashSet::new();
        let mut parent = None;
        while let Some(pid) = cur {
            if !seen.insert(pid) {
                break;
            }
            if kept_ids.contains(pid) {
                parent = Some(pid);
                break;
            }
            cur = all_by_id
                .get(pid)
                .and_then(|p| p.get("parent_id"))
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty());
        }
        match parent {
            Some(pid) => children_map.entry(pid).or_default().push(node),
            None => roots.push(node),
        }
    }

    let mut included_node_ids = Vec::new();
    let mut md_lines: Vec<String> = Vec::new();
    let mut visited = HashSet::new();
    fn visit<'a>(
        node: &'a Value,
        depth: usize,
        children: &HashMap<&'a str, Vec<&'a Value>>,
        visited: &mut HashSet<&'a str>,
        included: &mut Vec<String>,
        lines: &mut Vec<String>,
    ) {
        let nid = node.get("id").and_then(Value::as_str).unwrap_or("");
        if nid.is_empty() || !visited.insert(nid) {
            return;
        }
        included.push(nid.to_string());
        let label = node
            .get("label")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let note = node
            .get("note")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let latex = node
            .get("latex")
            .and_then(Value::as_str)
            .map(clean_latex_expression)
            .unwrap_or_default();
        let tag = match node.get("kind").and_then(Value::as_str).unwrap_or("fact") {
            "issue" => "议题",
            "conclusion" => "判断",
            "formula" => "公式",
            "fact" => "事实",
            "action" => "行动",
            "option" => "方案",
            "pro" => "优势",
            "con" => "顾虑",
            _ => "要点",
        };
        if depth == 0 {
            if !lines.is_empty() {
                lines.push(String::new());
            }
            lines.push(format!("## {label}"));
            if !latex.is_empty() {
                lines.push(format!("$$\n{latex}\n$$"));
            }
            if !note.is_empty() {
                lines.push(note.to_string());
            }
        } else {
            let ind = "  ".repeat(depth - 1);
            let bullet = if note.is_empty() {
                format!("{ind}- 【{tag}】{label}")
            } else {
                format!("{ind}- 【{tag}】{label}：{note}")
            };
            lines.push(bullet);
            if !latex.is_empty() {
                lines.push(format!("{ind}  $$\n{ind}  {latex}\n{ind}  $$"));
            }
        }
        for &k in children.get(nid).into_iter().flatten() {
            visit(k, depth + 1, children, visited, included, lines);
        }
    }
    for &r in &roots {
        visit(
            r,
            0,
            &children_map,
            &mut visited,
            &mut included_node_ids,
            &mut md_lines,
        );
    }
    if include_reference_footnotes && !reference_titles.is_empty() {
        md_lines.extend([
            String::new(),
            format!(
                "> 参考出处（不作为个人亲历事实）：{}",
                reference_titles.join("；")
            ),
        ]);
    }
    SynthesizedMarkdown {
        markdown: md_lines.join("\n").trim().to_string(),
        included_node_ids,
        excluded_reference_count,
        excluded_candidate_count,
    }
}
