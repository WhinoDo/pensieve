//! Exact SGLang `:30001` 0.6B decision gateway schemas (`/v1/decisions`), sidecar RAG filter
//! questions, zero-output deletion reconcile questions, `graph_choice` replay payloads, and
//! offline structural heuristic gate fallback.

use pensieve_domain::{canonical_json, Qwen4Effort};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::profile::{
    compute_text_delta, is_incomplete_trailing_clause, select_reasoning_profile, HardwareTier,
    ThinkingTopology,
};
use crate::prune_reconcile::analyze_body_deletion;

pub const SIDECAR_SNIPPET_MAX_CHARS: usize = 160;
pub const SIDECAR_REL_YES_DESC: &str = "与当前议题、方案或约束直接相关，值得做旁路参考";
pub const SIDECAR_REL_NO_DESC: &str = "无关或参考价值低";
pub const RECONCILE_KEEP_YES_DESC: &str = "当前剩余正文仍实质支撑该卡片内容，应保留";
pub const RECONCILE_KEEP_NO_DESC: &str = "支撑依据已删改且当前剩余正文不再提及，应移除";

pub const GATE_QUESTION_ORDER: [&str; 5] = [
    "should_update",
    "thinking_move",
    "complexity",
    "need_rag",
    "topology",
];

pub const GATE_THINKING_MOVE_OPTIONS: [(&str, &str); 4] = [
    ("framing", "界定核心议题或摆事实约束"),
    ("branching", "展开新的备选方案或路径分叉"),
    ("weighing", "权衡方案的支撑理由或潜在风险代价"),
    ("concluding", "收敛取舍或形成阶段性结论"),
];

pub const GATE_COMPLEXITY_LEVELS: [&str; 5] = [
    "极简短句、闲聊、单一日常记录或顺延补充（1-2张卡即可，无需深度思考）",
    "清晰的单点想法、简单计划或局部事实补充",
    "包含多个备选方案对比或明确优缺点分析",
    "多维约束条件与较复杂的利弊权衡",
    "高度复杂的系统性决策，含多重隐含前提与尖锐价值冲突",
];

pub const GATE_TOPOLOGY_OPTIONS: [(&str, &str); 5] = [
    (
        "concept_hierarchy",
        "概念总分拆解：学习新概念、模块综述、总括+分项列举（如前置知识、架构组成、三大瓶颈）",
    ),
    (
        "causal_derivation",
        "公理/公式推导链：数学定义、符号推导、求导证明、手算算例或源码因果追踪",
    ),
    (
        "tradeoff_decision",
        "多方案权衡：多个竞争备选路径对比、架构选型或明确优缺点取舍",
    ),
    (
        "action_breakdown",
        "目标行动拆解：日常工作进展、开发记录、打算或待办排期（如今天做什么、晚上学什么）",
    ),
    (
        "free_reflection",
        "复盘梳理：日常随笔、会议纪要、经历复盘或个人观点判断",
    ),
];

pub const GATE_ENTRY_MODE_OPTIONS: [(&str, &str); 3] = [
    (
        "daily_plan",
        "日常工作进展、开发记录、打算或待办计划（如今天做什么、晚上学什么）",
    ),
    ("decision", "多方案对比、架构选型或明确的优缺点权衡取舍"),
    ("reflection", "会议纪要、流程梳理、概念思考或经历复盘"),
];

pub const SIDECAR_TAG_OPTIONS: [(&str, &str); 3] = [
    ("similar_case", "相似经历或同类经验"),
    ("view_shift", "与过往观点或偏好发生变化"),
    ("archived_attempt", "曾放弃或归档过的尝试"),
];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct GateQuestionSpec {
    pub id: &'static str,
    pub sglang_type: &'static str,
    pub agentjev_type: &'static str,
    pub question: &'static str,
    pub yes: Option<&'static str>,
    pub no: Option<&'static str>,
    pub options: &'static [(&'static str, &'static str)],
    pub levels: &'static [&'static str],
}

pub const GATE_QUESTION_SPECS: [GateQuestionSpec; 6] = [
    GateQuestionSpec {
        id: "should_update",
        sglang_type: "yes_no",
        agentjev_type: "noul",
        question: "新增或删减文本是否引入了新的完整事实、议题、备选方案、利弊论据、明显转折，或删去了既有论点（若仅为措辞微调、引导词或未写完半句如“包括如何借助”则选 no）？",
        yes: Some("引入了新的完整实质思考内容或删去了既有观点，需要增量更新或对账思考图谱"),
        no: Some("仅措辞微调、引导词停顿或未写完半句，无需更新图谱"),
        options: &[],
        levels: &[],
    },
    GateQuestionSpec {
        id: "thinking_move",
        sglang_type: "choice",
        agentjev_type: "choice",
        question: "识别当前思考推进动作：",
        yes: None,
        no: None,
        options: &GATE_THINKING_MOVE_OPTIONS,
        levels: &[],
    },
    GateQuestionSpec {
        id: "complexity",
        sglang_type: "score",
        agentjev_type: "score",
        question: "这段新增文本的思维推理复杂度有多高？短句和日常随笔选低分，多方案冲突与隐含前提选高分。",
        yes: None,
        no: None,
        options: &[],
        levels: &GATE_COMPLEXITY_LEVELS,
    },
    GateQuestionSpec {
        id: "need_rag",
        sglang_type: "yes_no",
        agentjev_type: "noul",
        question: "当前段落是否涉及个人过往经验、长期约束或需要对照历史资料？",
        yes: Some("需要检索历史日记、复盘经验或已收集资料作旁路参考"),
        no: Some("纯当下新话题，无需检索历史资料"),
        options: &[],
        levels: &[],
    },
    GateQuestionSpec {
        id: "topology",
        sglang_type: "choice",
        agentjev_type: "choice",
        question: "优先根据【本轮新增片段】（无新增时看当前正文）判断最适合表达这段思考的思维拓扑类型：",
        yes: None,
        no: None,
        options: &GATE_TOPOLOGY_OPTIONS,
        levels: &[],
    },
    GateQuestionSpec {
        id: "entry_mode",
        sglang_type: "choice",
        agentjev_type: "choice",
        question: "优先根据【本轮新增片段】（无新增时看当前正文）判断当前这一段的写作场景类型：",
        yes: None,
        no: None,
        options: &GATE_ENTRY_MODE_OPTIONS,
        levels: &[],
    },
];

#[must_use]
pub fn find_gate_question_spec(id: &str) -> Option<&'static GateQuestionSpec> {
    GATE_QUESTION_SPECS.iter().find(|spec| spec.id == id)
}

impl GateQuestionSpec {
    #[must_use]
    pub fn to_sglang_value(&self) -> Value {
        match self.sglang_type {
            "yes_no" => json!({
                "id": self.id, "type": "yes_no", "question": self.question,
                "yes": self.yes.unwrap_or(""), "no": self.no.unwrap_or(""),
            }),
            "choice" => json!({
                "id": self.id, "type": "choice", "question": self.question,
                "options": self.options.iter().map(|(n, d)| json!({"name": n, "description": d})).collect::<Vec<_>>(),
            }),
            "score" => {
                json!({ "id": self.id, "type": "score", "question": self.question, "levels": self.levels })
            }
            _ => Value::Null,
        }
    }
}

#[must_use]
pub fn build_sglang_gate_questions() -> Vec<Value> {
    GATE_QUESTION_ORDER
        .iter()
        .filter_map(|qid| find_gate_question_spec(qid).map(GateQuestionSpec::to_sglang_value))
        .collect()
}

fn tail_chars(text: &str, max_chars: usize) -> String {
    let total = text.chars().count();
    let skip = total.saturating_sub(max_chars);
    text.chars().skip(skip).collect()
}

/// Builds the `:30001/v1/decisions` `input` text for a thinking turn from `(prev_body, curr_body, graph)`,
/// matching `server/thinking_graph.py::DecisionGateClient.evaluate_turn`.
#[must_use]
pub fn build_sglang_gate_turn_input(prev_body: &str, curr_body: &str, graph: &Value) -> String {
    let deletion = analyze_body_deletion(prev_body, curr_body, graph);
    let delta = if deletion.is_significant {
        deletion.added_text.as_str()
    } else {
        compute_text_delta(prev_body, curr_body)
    };
    let graph_summary: String = crate::checkpoint_prefix::canonical_graph_summary(graph)
        .chars()
        .take(600)
        .collect();
    let body_tail = tail_chars(curr_body, 1200);
    if deletion.is_significant {
        let mut parts = vec![
            format!("当前正文全貌（截断）：{body_tail}"),
            format!("本轮删减内容：{}", tail_chars(&deletion.deleted_text, 500)),
        ];
        if !delta.trim().is_empty() {
            parts.push(format!("本轮新增片段：{}", tail_chars(delta, 500)));
        }
        parts.push(format!("已有图谱摘要：{graph_summary}"));
        parts.join("\n")
    } else {
        format!(
            "当前正文全貌（截断）：{body_tail}\n本轮新增片段：{}\n已有图谱摘要：{graph_summary}",
            tail_chars(delta, 500)
        )
    }
}

#[must_use]
pub fn build_sglang_deletion_reconcile_questions(nodes: &[Value]) -> Vec<Value> {
    nodes
        .iter()
        .enumerate()
        .map(|(idx, node)| {
            let kind = node.get("kind").and_then(Value::as_str).unwrap_or("fact");
            let label: String = node.get("label").and_then(Value::as_str).unwrap_or("").trim().chars().take(120).collect();
            let quote: String = node.get("evidence").and_then(|e| e.get("quote")).and_then(Value::as_str).unwrap_or("").trim().chars().take(80).collect();
            let desc = if quote.is_empty() { label } else { format!("{label}（原引用：{quote}）") };
            json!({
                "id": format!("keep_{idx}"),
                "type": "yes_no",
                "question": format!("思考卡片「[{kind}] {desc}」是否仍被【当前剩余正文】实质支撑（若其依据已出现在【本轮删减内容】中且当前剩余正文不再提及，则选 no）？"),
                "yes": RECONCILE_KEEP_YES_DESC,
                "no": RECONCILE_KEEP_NO_DESC,
            })
        })
        .collect()
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SidecarCandidate {
    pub ref_id: String,
    pub source_type: String,
    pub source_id: String,
    pub title: String,
    pub snippet: String,
    pub score: f64,
    pub created_at: String,
}

impl SidecarCandidate {
    #[must_use]
    pub fn new(
        ref_id: impl Into<String>,
        source_type: impl Into<String>,
        source_id: impl Into<String>,
        title: impl Into<String>,
        snippet: impl Into<String>,
        score: f64,
    ) -> Self {
        Self {
            ref_id: ref_id.into(),
            source_type: source_type.into(),
            source_id: source_id.into(),
            title: title.into(),
            snippet: snippet.into(),
            score,
            created_at: String::new(),
        }
    }
}

#[must_use]
pub fn build_sglang_sidecar_questions(candidates: &[SidecarCandidate]) -> Vec<Value> {
    let mut questions = Vec::with_capacity(candidates.len() * 2);
    for (idx, cand) in candidates.iter().enumerate() {
        let snip: String = cand
            .snippet
            .chars()
            .take(SIDECAR_SNIPPET_MAX_CHARS)
            .collect();
        questions.push(json!({
            "id": format!("rel_{idx}"),
            "type": "yes_no",
            "question": format!("历史记录「{}：{snip}」对当前思考是否具备直接参考价值？", cand.title),
            "yes": SIDECAR_REL_YES_DESC,
            "no": SIDECAR_REL_NO_DESC,
        }));
        questions.push(json!({
            "id": format!("tag_{idx}"),
            "type": "choice",
            "question": format!("判断历史记录「{}」与当前思考的关系类型：", cand.title),
            "options": SIDECAR_TAG_OPTIONS.iter().map(|(n, d)| json!({"name": n, "description": d})).collect::<Vec<_>>(),
        }));
    }
    questions
}

#[must_use]
pub fn build_sglang_graph_choice_payload(
    model: &str,
    state_obj: &Value,
    questions: &[Value],
) -> Value {
    let canonical_state = canonical_json(state_obj)
        .unwrap_or_else(|_| serde_json::to_string(state_obj).unwrap_or_default());
    let state_input: String = canonical_state.chars().take(800).collect();

    let normalized_questions: Vec<Value> = questions
        .iter()
        .enumerate()
        .filter_map(|(idx, q)| {
            let obj = q.as_object()?;
            if obj.contains_key("question")
                && (obj.contains_key("options") || obj.contains_key("yes") || obj.contains_key("levels"))
            {
                return Some(q.clone());
            }
            let qtype = obj.get("type").and_then(Value::as_str).unwrap_or("choice");
            let qid = obj.get("id").and_then(Value::as_str).map(str::to_string).unwrap_or_else(|| format!("choice_{idx}"));
            let q_text = obj.get("question").or_else(|| obj.get("instructions")).and_then(Value::as_str).unwrap_or("");
            if qtype == "choice" {
                if let Some(criteria) = obj.get("criteria").and_then(Value::as_object) {
                    let options: Vec<Value> = criteria
                        .iter()
                        .map(|(k, d)| json!({ "name": k, "description": d.as_str().unwrap_or("") }))
                        .collect();
                    return Some(json!({ "id": qid, "type": "choice", "question": q_text, "options": options }));
                }
            }
            Some(q.clone())
        })
        .collect();

    json!({ "model": model, "input": state_input, "questions": normalized_questions })
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HeuristicGateDecision {
    pub should_update: bool,
    pub thinking_move: String,
    pub complexity: i32,
    pub label_mass: f64,
    pub need_rag: bool,
    pub effort: Qwen4Effort,
    pub max_tokens: u32,
    pub topology: ThinkingTopology,
    pub entry_mode: String,
    pub fallback: bool,
}

#[must_use]
pub fn evaluate_heuristic_gate(
    prev_body: &str,
    curr_body: &str,
    graph: &Value,
    tier: HardwareTier,
) -> HeuristicGateDecision {
    let has_nodes = graph
        .get("nodes")
        .and_then(Value::as_array)
        .is_some_and(|a| !a.is_empty());
    let deletion = analyze_body_deletion(prev_body, curr_body, graph);
    let rag_kws = [
        "之前", "以前", "过去", "经验", "习惯", "偏好", "部署", "方案", "架构", "历史", "上次",
        "参考", "复盘", "优化",
    ];

    if has_nodes && deletion.is_significant {
        let added = deletion.added_text.trim();
        let added_chars = added.chars().count();
        let (complexity, need_rag) = if added_chars >= 6 {
            (
                if added_chars > 60 { 3 } else { 2 },
                rag_kws.iter().any(|k| added.contains(k)),
            )
        } else {
            (
                if deletion.net_removed_chars.max(deletion.removed_chars) <= 60 {
                    2
                } else {
                    3
                },
                false,
            )
        };
        let probe = if added.is_empty() { curr_body } else { added };
        let (effort, max_tokens, topology) =
            select_reasoning_profile(complexity, 0.88, tier, probe);
        return HeuristicGateDecision {
            should_update: true,
            thinking_move: "weighing".to_string(),
            complexity,
            label_mass: 0.88,
            need_rag,
            effort,
            max_tokens,
            entry_mode: topology.entry_mode().to_string(),
            topology,
            fallback: true,
        };
    }

    let delta = compute_text_delta(prev_body, curr_body).trim();
    let body_chars = curr_body.trim().chars().count();
    let delta_chars = delta.chars().count();
    let hold_clause = (prev_body.is_empty() && is_incomplete_trailing_clause(curr_body))
        || (!prev_body.is_empty()
            && curr_body.starts_with(prev_body)
            && is_incomplete_trailing_clause(curr_body)
            && !delta.contains(['。', '！', '？', '!', '?', '；', ';', '\n']));

    if body_chars < 6 || (has_nodes && delta_chars < 6) || hold_clause {
        let (effort, max_tokens, topology) = select_reasoning_profile(1, 0.95, tier, curr_body);
        return HeuristicGateDecision {
            should_update: false,
            thinking_move: "framing".to_string(),
            complexity: 1,
            label_mass: 0.95,
            need_rag: false,
            effort,
            max_tokens,
            entry_mode: topology.entry_mode().to_string(),
            topology,
            fallback: true,
        };
    }

    let move_str = if ["方案", "或者", "备选", "路线", "option", "versus", "vs"]
        .iter()
        .any(|k| delta.contains(k))
    {
        "branching"
    } else if [
        "但是", "风险", "缺点", "代价", "优势", "好处", "支撑", "不过", "然而",
    ]
    .iter()
    .any(|k| delta.contains(k))
    {
        "weighing"
    } else if ["结论", "决定", "最终", "综上", "因此", "选择"]
        .iter()
        .any(|k| delta.contains(k))
    {
        "concluding"
    } else {
        "framing"
    };

    let mut complexity = 2;
    if delta_chars > 80 || matches!(move_str, "branching" | "weighing") {
        complexity = 3;
    }
    if delta_chars > 180 || (delta.contains("但是") && delta.contains("方案")) {
        complexity = 5;
    }
    let need_rag = rag_kws.iter().any(|k| curr_body.contains(k)) || body_chars >= 24;
    let mass = if complexity <= 4 { 0.88 } else { 0.76 };
    let probe = if delta_chars >= 8 { delta } else { curr_body };
    let (effort, max_tokens, topology) = select_reasoning_profile(complexity, mass, tier, probe);

    HeuristicGateDecision {
        should_update: true,
        thinking_move: move_str.to_string(),
        complexity,
        label_mass: mass,
        need_rag,
        effort,
        max_tokens,
        entry_mode: topology.entry_mode().to_string(),
        topology,
        fallback: true,
    }
}
