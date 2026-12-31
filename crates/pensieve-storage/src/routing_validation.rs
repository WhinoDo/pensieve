//! Pure validation, soft-label probability math, disagreement scoring, AgentJev
//! case encoding, and multi-source anti-pollution guards for thinking routing datasets.
//!
//! Mirrors `server/routing_dataset.py` and `server/agentjev.py` with exact semantic parity.

use std::collections::{BTreeMap, HashSet};
use std::sync::OnceLock;

use pensieve_domain::canonical_json;
use pensieve_thinking::gate_questions::{
    find_gate_question_spec, SIDECAR_SNIPPET_MAX_CHARS, SIDECAR_TAG_OPTIONS,
};
use regex::Regex;
use serde_json::{json, Map, Value};

use crate::error::{StorageError, StorageResult};

pub const DEFAULT_OWNER_ID: &str = "pensieve";
pub const MAX_PATH_UTF8_BYTES: usize = 2048;
pub const MAX_SCORE_LEVELS: usize = 10;
pub const DEFAULT_DISAGREEMENT_SCORE: f64 = 0.50;
pub const DEFAULT_PRUNE_RETRACT_WINDOW_SECONDS: i64 = 30;
pub const ROUTING_EXPORT_RECIPE: &str = "routing-merged-export/1";
pub const GRAPH_CHOICE_QUESTION_ID: &str = "endorsed_option";
pub const GRAPH_CHOICE_INSTRUCTIONS: &str =
    "predict_endorsed_action: 结合当前议题目标与约束，现在回看你更认可哪个方案？";

pub const VALID_ROUTING_WORKFLOWS: [&str; 3] = ["graph_choice", "sidecar_rag", "thinking_gate"];
pub const VALID_SIGNAL_KINDS: [&str; 5] = [
    "ibis_option_weighing",
    "wheel_diverge_escalation",
    "wheel_noise_prune",
    "sidecar_pin",
    "sidecar_dismiss",
];
pub const VALID_ROUTING_STATUSES: [&str; 6] = [
    "approved",
    "draft",
    "needs_review",
    "rejected",
    "revoked",
    "source_stale",
];
pub const VALID_PREFERENCE_TIERS: [&str; 4] = ["close_call", "slight", "clear", "decisive"];
pub const VALID_RAG_RELATIONS: [&str; 3] = ["similar_case", "view_shift", "archived_attempt"];

const WEAK_MODEL_HINTS: [&str; 6] = ["mock", "mini", "small", "nano", "tiny", "flash-lite"];

fn model_size_regex() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?:^|[^0-9])(\d+(?:\.\d+)?)\s*[bB](?:[^a-zA-Z0-9]|$)")
            .expect("valid model size regex")
    })
}

pub(crate) fn round_digits(val: f64, digits: i32) -> f64 {
    let factor = 10_f64.powi(digits);
    (val * factor).round() / factor
}

/// Collapses ASCII/Unicode whitespace, strips NUL bytes, and truncates by Unicode code points.
#[must_use]
pub fn clean_text(raw: Option<&str>, max_len: usize) -> String {
    let Some(s) = raw else {
        return String::new();
    };
    let no_nul = s.replace('\0', "");
    let collapsed = no_nul.split_whitespace().collect::<Vec<_>>().join(" ");
    collapsed
        .chars()
        .take(max_len)
        .collect::<String>()
        .trim()
        .to_owned()
}

/// Takes the last `max_chars` Unicode scalar values from `raw`.
#[must_use]
pub(crate) fn tail_chars(raw: &str, max_chars: usize) -> String {
    let total = raw.chars().count();
    let skip = total.saturating_sub(max_chars);
    raw.chars().skip(skip).collect()
}

/// Takes the first `max_chars` Unicode scalar values from `raw`.
#[must_use]
pub(crate) fn head_chars(raw: &str, max_chars: usize) -> String {
    raw.chars().take(max_chars).collect()
}

/// Strips local filesystem paths and control characters from generator model identifiers.
#[must_use]
pub fn sanitize_generator_model(raw: Option<&str>) -> Option<String> {
    let s = raw?;
    let mut cleaned = s.replace('\0', "").trim().to_owned();
    if cleaned.is_empty() {
        return None;
    }
    let slash_count = cleaned.chars().filter(|&c| c == '/').count();
    let looks_like_path = cleaned.contains('\\')
        || cleaned.contains(':')
        || cleaned.contains("..")
        || cleaned.starts_with('/')
        || cleaned.starts_with('~')
        || cleaned.starts_with('.')
        || slash_count > 1;
    if looks_like_path {
        let last = cleaned
            .split(['/', '\\'])
            .map(str::trim)
            .rfind(|seg| !seg.is_empty() && *seg != "." && *seg != "..")
            .unwrap_or("");
        cleaned = last.to_owned();
    }
    let stripped = cleaned.trim_start_matches(['.', '/', '~']).trim();
    if stripped.is_empty() {
        return None;
    }
    Some(head_chars(stripped, 120))
}

/// Classifies generator model parameter scale into `"weak"`, `"strong"`, or `"unknown"`.
#[must_use]
pub fn classify_generator_tier(model_name: Option<&str>) -> &'static str {
    let Some(clean) = sanitize_generator_model(model_name) else {
        return "unknown";
    };
    let mut max_b: Option<f64> = None;
    for cap in model_size_regex().captures_iter(&clean) {
        if let Some(m) = cap.get(1) {
            if let Ok(num) = m.as_str().parse::<f64>() {
                max_b = Some(max_b.map_or(num, |prev| prev.max(num)));
            }
        }
    }
    if let Some(b) = max_b {
        if b <= 14.0 {
            return "weak";
        }
        if b >= 20.0 {
            return "strong";
        }
        return "unknown";
    }
    let lowered = clean.to_ascii_lowercase();
    if WEAK_MODEL_HINTS.iter().any(|hint| lowered.contains(hint)) {
        return "weak";
    }
    "unknown"
}

/// Multi-source anti-pollution fence: only committed personal thinking nodes may enter datasets.
#[must_use]
pub fn is_personal_eligible_node(node: &Value) -> bool {
    let Some(obj) = node.as_object() else {
        return false;
    };
    if matches!(
        obj.get("kind").and_then(Value::as_str),
        Some("source" | "ghost_question")
    ) {
        return false;
    }
    if let Some(stage) = obj.get("stage").filter(|v| !v.is_null()) {
        if stage.as_str() != Some("committed") {
            return false;
        }
    }
    if obj.get("personal_eligible").and_then(Value::as_bool) == Some(false) {
        return false;
    }
    let origin = obj.get("origin").and_then(Value::as_str).unwrap_or("body");
    if origin == "reference" && obj.get("personal_eligible").and_then(Value::as_bool) != Some(true)
    {
        return false;
    }
    true
}

/// Walks parent pointers in `graph` to locate the enclosing `issue` node ID.
#[must_use]
pub fn resolve_root_issue_id(graph: Option<&Value>, node: &Value) -> Option<String> {
    if node.get("kind").and_then(Value::as_str) == Some("issue") {
        if let Some(id) = node
            .get("id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            return Some(id.to_owned());
        }
    }
    let parent_id = node
        .get("parent_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())?
        .to_owned();
    let Some(nodes) = graph.and_then(|g| g.get("nodes")).and_then(Value::as_array) else {
        return Some(parent_id);
    };
    let mut by_id: BTreeMap<String, &Value> = BTreeMap::new();
    for item in nodes {
        if let Some(id) = item
            .get("id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
        {
            by_id.insert(id.to_owned(), item);
        }
    }
    let mut cursor = Some(parent_id.clone());
    let mut seen: HashSet<String> = HashSet::new();
    let mut last_valid = parent_id;
    while let Some(cur) = cursor {
        if !seen.insert(cur.clone()) {
            break;
        }
        let Some(cur_node) = by_id.get(&cur) else {
            break;
        };
        last_valid.clone_from(&cur);
        if cur_node.get("kind").and_then(Value::as_str) == Some("issue") {
            return Some(cur);
        }
        cursor = cur_node
            .get("parent_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned);
    }
    Some(last_valid)
}

fn json_strict_usize(val: Option<&Value>) -> Option<usize> {
    let v = val?;
    if v.is_boolean() || v.is_f64() && v.as_i64().is_none() {
        return None;
    }
    let n = v.as_i64()?;
    usize::try_from(n).ok()
}

/// Validates diary body evidence spans using exact Unicode code-point half-open slicing.
pub fn validate_body_evidence_spans(
    raw_body: Option<&str>,
    evidence: &[Value],
    require_non_empty: bool,
) -> StorageResult<Vec<Value>> {
    let raw_chars: Option<Vec<char>> = raw_body.map(|b| b.chars().collect());
    let mut normalized = Vec::with_capacity(evidence.len());
    let mut body_ev_count = 0usize;

    for item in evidence {
        let Some(obj) = item.as_object() else {
            return Err(StorageError::UnprocessableEntity(
                "证据条目必须是对象".to_owned(),
            ));
        };
        let source_type = obj.get("source_type").and_then(Value::as_str);
        let quote = obj.get("quote").and_then(Value::as_str).unwrap_or("");
        if quote.trim().is_empty() {
            return Err(StorageError::UnprocessableEntity(
                "证据原文 quote 不能为空".to_owned(),
            ));
        }
        let quote_len = quote.chars().count();

        if matches!(source_type, None | Some("diary_body")) {
            let (Some(start), Some(end)) = (
                json_strict_usize(obj.get("start")),
                json_strict_usize(obj.get("end")),
            ) else {
                return Err(StorageError::UnprocessableEntity(
                    "正文证据起止偏移必须是合法的非负整数半开区间".to_owned(),
                ));
            };
            if end <= start {
                return Err(StorageError::UnprocessableEntity(
                    "正文证据起止偏移必须是合法的非负整数半开区间".to_owned(),
                ));
            }
            if quote_len != end - start {
                return Err(StorageError::UnprocessableEntity(
                    "正文证据偏移区间长度与 quote 的 Unicode 字符数不一致".to_owned(),
                ));
            }
            if let Some(ref chars) = raw_chars {
                if end > chars.len() || chars[start..end].iter().collect::<String>() != quote {
                    return Err(StorageError::UnprocessableEntity(
                        "正文证据切片与日记原文不匹配（raw[start:end] != quote）".to_owned(),
                    ));
                }
            }
            body_ev_count += 1;
            normalized.push(json!({
                "start": start,
                "end": end,
                "quote": quote,
                "source_type": "diary_body",
            }));
        } else {
            let mut entry = Map::new();
            entry.insert("quote".to_owned(), Value::String(quote.to_owned()));
            entry.insert(
                "source_type".to_owned(),
                Value::String(source_type.unwrap_or("unknown").to_owned()),
            );
            if let Some(sid) = obj
                .get("source_id")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
            {
                entry.insert("source_id".to_owned(), Value::String(sid.to_owned()));
            }
            if obj.get("start").is_some_and(|v| !v.is_null())
                || obj.get("end").is_some_and(|v| !v.is_null())
            {
                let (Some(start), Some(end)) = (
                    json_strict_usize(obj.get("start")),
                    json_strict_usize(obj.get("end")),
                ) else {
                    return Err(StorageError::UnprocessableEntity(
                        "证据偏移必须是合法的半开区间".to_owned(),
                    ));
                };
                if end <= start {
                    return Err(StorageError::UnprocessableEntity(
                        "证据偏移必须是合法的半开区间".to_owned(),
                    ));
                }
                if quote_len != end - start {
                    return Err(StorageError::UnprocessableEntity(
                        "证据偏移区间长度与 quote 长度不一致".to_owned(),
                    ));
                }
                entry.insert("start".to_owned(), json!(start));
                entry.insert("end".to_owned(), json!(end));
            }
            normalized.push(Value::Object(entry));
        }
    }

    if require_non_empty && body_ev_count == 0 {
        return Err(StorageError::UnprocessableEntity(
            "缺少有效的日记正文证据切片".to_owned(),
        ));
    }
    Ok(normalized)
}

/// Builds an AgentJev question schema from shared `:30001` gate constants.
pub fn build_agentjev_gate_question(question_id: &str) -> StorageResult<Value> {
    let Some(spec) = find_gate_question_spec(question_id) else {
        return Err(StorageError::UnprocessableEntity(format!(
            "未知的思考网关问题标识：{question_id}"
        )));
    };
    match spec.agentjev_type {
        "noul" => Ok(json!({
            "type": "noul",
            "instructions": spec.question,
        })),
        "choice" => {
            let mut criteria = Map::new();
            for (name, desc) in spec.options {
                criteria.insert((*name).to_owned(), Value::String((*desc).to_owned()));
            }
            Ok(json!({
                "type": "choice",
                "instructions": spec.question,
                "criteria": criteria,
            }))
        }
        "score" => Ok(json!({
            "type": "score",
            "instructions": spec.question,
            "criteria": spec.levels,
        })),
        other => Err(StorageError::UnprocessableEntity(format!(
            "不支持的门控问题类型：{other}"
        ))),
    }
}

/// Builds the AgentJev `rel` (`noul`) question for sidecar RAG training parity.
#[must_use]
pub fn build_agentjev_sidecar_rel_question(title: &str, snippet: &str) -> Value {
    let clipped = head_chars(snippet, SIDECAR_SNIPPET_MAX_CHARS);
    json!({
        "type": "noul",
        "instructions": format!("历史记录「{title}：{clipped}」对当前思考是否具备直接参考价值？"),
    })
}

/// Builds the AgentJev `tag` (`choice`) question for sidecar RAG training parity.
#[must_use]
pub fn build_agentjev_sidecar_tag_question(title: &str) -> Value {
    let mut criteria = Map::new();
    for (name, desc) in SIDECAR_TAG_OPTIONS {
        criteria.insert(name.to_owned(), Value::String(desc.to_owned()));
    }
    json!({
        "type": "choice",
        "instructions": format!("判断历史记录「{title}」与当前思考的关系类型："),
        "criteria": criteria,
    })
}

/// Returns the valid probability keys for an AgentJev question (`choice` / `score` / `noul`).
pub fn routing_question_keys(question: &Value) -> StorageResult<Vec<String>> {
    let Some(obj) = question.as_object() else {
        return Err(StorageError::UnprocessableEntity(
            "问题定义必须是对象".to_owned(),
        ));
    };
    let unknown: Vec<&str> = obj
        .keys()
        .map(String::as_str)
        .filter(|k| !matches!(*k, "type" | "instructions" | "criteria"))
        .collect();
    if !unknown.is_empty() {
        return Err(StorageError::UnprocessableEntity(format!(
            "问题包含不支持的字段：{unknown:?}"
        )));
    }
    let instructions = obj
        .get("instructions")
        .and_then(Value::as_str)
        .unwrap_or("");
    if instructions.trim().is_empty() {
        return Err(StorageError::UnprocessableEntity(
            "问题说明 instructions 不能为空".to_owned(),
        ));
    }
    let qtype = obj.get("type").and_then(Value::as_str).unwrap_or("");
    let criteria = obj.get("criteria");
    match qtype {
        "choice" => {
            let Some(cmap) = criteria.and_then(Value::as_object) else {
                return Err(StorageError::UnprocessableEntity(
                    "选择题至少需要两个选项".to_owned(),
                ));
            };
            if cmap.len() < 2 {
                return Err(StorageError::UnprocessableEntity(
                    "选择题至少需要两个选项".to_owned(),
                ));
            }
            let mut seen_labels = HashSet::new();
            let mut keys = Vec::with_capacity(cmap.len());
            for (k, v) in cmap {
                if k.trim().is_empty() {
                    return Err(StorageError::UnprocessableEntity(
                        "选项键不能为空".to_owned(),
                    ));
                }
                let Some(label) = v.as_str().filter(|s| !s.trim().is_empty()) else {
                    return Err(StorageError::UnprocessableEntity(
                        "选项描述不能为空".to_owned(),
                    ));
                };
                if !seen_labels.insert(label.to_owned()) {
                    return Err(StorageError::UnprocessableEntity(format!(
                        "选择题存在重复的选项描述：{label}"
                    )));
                }
                keys.push(k.clone());
            }
            Ok(keys)
        }
        "score" => {
            let Some(levels) = criteria.and_then(Value::as_array) else {
                return Err(StorageError::UnprocessableEntity(format!(
                    "评分题需要 2–{MAX_SCORE_LEVELS} 个有序档位"
                )));
            };
            if !(2..=MAX_SCORE_LEVELS).contains(&levels.len()) {
                return Err(StorageError::UnprocessableEntity(format!(
                    "评分题需要 2–{MAX_SCORE_LEVELS} 个有序档位"
                )));
            }
            let mut seen_levels = HashSet::new();
            for item in levels {
                let Some(label) = item.as_str().filter(|s| !s.trim().is_empty()) else {
                    return Err(StorageError::UnprocessableEntity(
                        "评分档位描述不能为空".to_owned(),
                    ));
                };
                if !seen_levels.insert(label.to_owned()) {
                    return Err(StorageError::UnprocessableEntity(format!(
                        "评分题存在重复档位描述：{label}"
                    )));
                }
            }
            Ok((0..levels.len()).map(|i| i.to_string()).collect())
        }
        "noul" => {
            let invalid_criteria = match criteria {
                None | Some(Value::Null) => false,
                Some(Value::Array(a)) => !a.is_empty(),
                Some(Value::Object(m)) => !m.is_empty(),
                Some(_) => true,
            };
            if invalid_criteria {
                return Err(StorageError::UnprocessableEntity(
                    "是非题（noul）不应携带 criteria".to_owned(),
                ));
            }
            Ok(vec!["false".to_owned(), "true".to_owned()])
        }
        other => Err(StorageError::UnprocessableEntity(format!(
            "不支持的问题类型：{other:?}"
        ))),
    }
}

/// Strictly validates AgentJev `questions` and soft-probability `gold` maps.
pub fn validate_routing_question_and_gold(
    questions: &Value,
    gold: &Value,
    row_id: &str,
) -> StorageResult<()> {
    let Some(qmap) = questions.as_object() else {
        return Err(StorageError::UnprocessableEntity(format!(
            "{row_id} 至少需要一个问题"
        )));
    };
    if qmap.is_empty() {
        return Err(StorageError::UnprocessableEntity(format!(
            "{row_id} 至少需要一个问题"
        )));
    }
    let Some(gmap) = gold.as_object() else {
        return Err(StorageError::UnprocessableEntity(format!(
            "{row_id} 的 gold 必须是对象"
        )));
    };
    let q_keys: HashSet<&str> = qmap.keys().map(String::as_str).collect();
    let g_keys: HashSet<&str> = gmap.keys().map(String::as_str).collect();
    if q_keys != g_keys {
        return Err(StorageError::UnprocessableEntity(format!(
            "{row_id} 的 gold 题号集合与 questions 不一致"
        )));
    }

    for (qid, question) in qmap {
        if qid.trim().is_empty() {
            return Err(StorageError::UnprocessableEntity(format!(
                "{row_id} 存在空问题标识"
            )));
        }
        let keys = routing_question_keys(question)?;
        let Some(entry) = gmap.get(qid).and_then(Value::as_object) else {
            return Err(StorageError::UnprocessableEntity(format!(
                "{row_id}:{qid} 的答案必须是对象"
            )));
        };
        let Some(answer) = entry.get("answer") else {
            return Err(StorageError::UnprocessableEntity(format!(
                "{row_id}:{qid} 缺少 answer 或 probabilities"
            )));
        };
        let Some(probs) = entry.get("probabilities").and_then(Value::as_object) else {
            return Err(StorageError::UnprocessableEntity(format!(
                "{row_id}:{qid} 的 probabilities 必须是对象"
            )));
        };
        let expected_set: HashSet<&str> = keys.iter().map(String::as_str).collect();
        let actual_set: HashSet<&str> = probs.keys().map(String::as_str).collect();
        if expected_set != actual_set || probs.len() != keys.len() {
            return Err(StorageError::UnprocessableEntity(format!(
                "{row_id}:{qid} 的概率键集合不匹配"
            )));
        }
        let mut values = Vec::with_capacity(keys.len());
        let mut sum = 0.0f64;
        for k in &keys {
            let Some(raw_v) = probs.get(k) else {
                return Err(StorageError::UnprocessableEntity(format!(
                    "{row_id}:{qid} 的概率键集合不匹配"
                )));
            };
            if raw_v.is_boolean() {
                return Err(StorageError::UnprocessableEntity(format!(
                    "{row_id}:{qid} 的概率必须是 0 到 1 的有限数值"
                )));
            }
            let Some(num) = raw_v.as_f64() else {
                return Err(StorageError::UnprocessableEntity(format!(
                    "{row_id}:{qid} 的概率必须是 0 到 1 的有限数值"
                )));
            };
            if !num.is_finite() || !(0.0..=1.0).contains(&num) {
                return Err(StorageError::UnprocessableEntity(format!(
                    "{row_id}:{qid} 的概率必须在 [0, 1] 范围内"
                )));
            }
            values.push(num);
            sum += num;
        }
        if (sum - 1.0).abs() > 1e-6 {
            return Err(StorageError::UnprocessableEntity(format!(
                "{row_id}:{qid} 的概率总和必须为 1"
            )));
        }
        let max_val = values.iter().copied().fold(f64::NEG_INFINITY, f64::max);
        let max_indices: Vec<usize> = values
            .iter()
            .enumerate()
            .filter_map(|(i, &v)| (v == max_val).then_some(i))
            .collect();
        if max_indices.len() != 1 {
            return Err(StorageError::UnprocessableEntity(format!(
                "{row_id}:{qid} 的最大概率键必须唯一"
            )));
        }
        let best_key = &keys[max_indices[0]];
        match question.get("type").and_then(Value::as_str).unwrap_or("") {
            "choice" if answer.as_str() != Some(best_key.as_str()) => {
                return Err(StorageError::UnprocessableEntity(format!(
                    "{row_id}:{qid} 的 choice answer 与唯一最大概率键不一致"
                )));
            }
            "score" => {
                let expected_idx = best_key.parse::<i64>().unwrap_or(-1);
                let ok = !answer.is_boolean()
                    && answer.as_i64() == Some(expected_idx)
                    && answer.as_f64().is_none_or(|f| (f - f.trunc()).abs() == 0.0);
                if !ok {
                    return Err(StorageError::UnprocessableEntity(format!(
                        "{row_id}:{qid} 的 score answer 与唯一最大概率键不一致"
                    )));
                }
            }
            "noul" => {
                let expected_bool = best_key == "true";
                if answer.as_bool() != Some(expected_bool) {
                    return Err(StorageError::UnprocessableEntity(format!(
                        "{row_id}:{qid} 的 noul answer 与唯一最大概率键不一致"
                    )));
                }
            }
            _ => {}
        }
    }
    Ok(())
}

/// Converts a validated case into an AgentJev training row matching `server/agentjev.py::to_agentjev_case`.
pub fn to_agentjev_case(
    id: &str,
    group_id: &str,
    workflow: &str,
    state: &Value,
    questions: &Value,
    gold: &Value,
) -> StorageResult<Value> {
    let Some(qmap) = questions.as_object() else {
        return Err(StorageError::UnprocessableEntity(format!(
            "{id} 的 questions 必须是对象"
        )));
    };
    let mut cleaned = Map::new();
    for (qid, question) in qmap {
        let Some(qobj) = question.as_object() else {
            return Err(StorageError::UnprocessableEntity(format!(
                "{id} 的问题 {qid} 必须是对象"
            )));
        };
        let qtype = qobj.get("type").and_then(Value::as_str).unwrap_or("");
        if qtype == "score" {
            let levels = qobj
                .get("criteria")
                .and_then(Value::as_array)
                .map_or(&[][..], Vec::as_slice);
            if !(2..=MAX_SCORE_LEVELS).contains(&levels.len()) {
                return Err(StorageError::UnprocessableEntity(format!(
                    "{id} 的问题 {qid} 评分档位需要 2–{MAX_SCORE_LEVELS} 个（当前 {}）",
                    levels.len()
                )));
            }
            let mut seen = HashSet::new();
            for lv in levels {
                let s = lv.as_str().map_or_else(|| lv.to_string(), str::to_owned);
                if !seen.insert(s.clone()) {
                    return Err(StorageError::UnprocessableEntity(format!(
                        "{id} 的问题 {qid} 存在重复的候选描述：{s}，上游训练会拒绝"
                    )));
                }
            }
        } else if qtype == "choice" {
            if let Some(cmap) = qobj.get("criteria").and_then(Value::as_object) {
                let mut seen = HashSet::new();
                for v in cmap.values() {
                    let s = v.as_str().map_or_else(|| v.to_string(), str::to_owned);
                    if !seen.insert(s.clone()) {
                        return Err(StorageError::UnprocessableEntity(format!(
                            "{id} 的问题 {qid} 存在重复的候选描述：{s}，上游训练会拒绝"
                        )));
                    }
                }
            }
        }
        let mut q_clean = qobj.clone();
        if qtype == "noul" {
            let empty_crit = match q_clean.get("criteria") {
                None | Some(Value::Null) => true,
                Some(Value::Array(a)) => a.is_empty(),
                Some(Value::Object(m)) => m.is_empty(),
                _ => false,
            };
            if empty_crit {
                q_clean.remove("criteria");
            }
        }
        cleaned.insert(qid.clone(), Value::Object(q_clean));
    }

    let state_json = canonical_json(state)?;
    let questions_json = serde_json::to_string(&Value::Object(cleaned))?;
    let gold_json = serde_json::to_string(gold)?;
    Ok(json!({
        "id": id,
        "group_id": group_id,
        "workflow": workflow,
        "state": state_json,
        "questions": questions_json,
        "gold": gold_json,
    }))
}

pub(crate) use crate::routing_scoring::state_hash;
pub use crate::routing_scoring::{
    build_sidecar_tag_probabilities, compute_disagreement_score, compute_ibis_soft_probabilities,
    routing_case_input_fits, trim_state_for_budget,
};
