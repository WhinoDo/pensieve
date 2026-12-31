//! Shared `:30001/v1/decisions` question builders, CLI purity validator, and probability parsers.

use std::collections::BTreeMap;

use pensieve_domain::canonical_json;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::error::LlmError;
use crate::gate_client::DecisionGatewayRequest;

/// CLI flags strictly prohibited on the `:30001` decision gateway (`AGENTS.md` §2.1).
pub const FORBIDDEN_GATEWAY_CLI_FLAGS: [&str; 3] =
    ["--enable-mis", "--dllm-algorithm", "--chat-template"];

/// Validates that a `:30001` launcher command-line slice contains zero prohibited flags.
pub fn validate_gateway_cli_flags(args: &[&str]) -> Result<(), LlmError> {
    for arg in args {
        let trimmed = arg.trim();
        for forbidden in FORBIDDEN_GATEWAY_CLI_FLAGS {
            if trimmed == forbidden || trimmed.starts_with(&format!("{forbidden}=")) {
                return Err(LlmError::InvalidPayload(format!(
                    "forbidden :30001 decision gateway CLI flag: {forbidden}"
                )));
            }
        }
    }
    Ok(())
}

/// Option item inside a [`DecisionQuestion::Choice`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DecisionChoiceOption {
    pub name: String,
    pub description: String,
}

/// Typed SGLang `/v1/decisions` question definition (`yes_no`, `choice`, `score`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum DecisionQuestion {
    YesNo {
        id: String,
        question: String,
        yes: String,
        no: String,
    },
    Choice {
        id: String,
        question: String,
        options: Vec<DecisionChoiceOption>,
    },
    Score {
        id: String,
        question: String,
        levels: Vec<String>,
    },
}

/// Normalized option probability prediction for `graph_choice` probes.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ChoicePrediction {
    pub question_id: String,
    pub predicted_option_id: String,
    pub predicted_prob: f64,
    pub probabilities: BTreeMap<String, f64>,
    pub gate_ms: f64,
}

/// Builds the 5 standard turn-routing questions (`should_update`, `thinking_move`, `complexity`,
/// `need_rag`, `topology`) shared between online `:30001` inference and offline AgentJev training.
#[must_use]
pub fn build_standard_gate_questions() -> Vec<DecisionQuestion> {
    vec![
        DecisionQuestion::YesNo {
            id: "should_update".to_owned(),
            question: "新增或删减文本是否引入了新的完整事实、议题、备选方案、利弊论据、明显转折，或删去了既有论点（若仅为措辞微调、引导词或未写完半句如“包括如何借助”则选 no）？".to_owned(),
            yes: "引入了新的完整实质思考内容或删去了既有观点，需要增量更新或对账思考图谱".to_owned(),
            no: "仅措辞微调、引导词停顿或未写完半句，无需更新图谱".to_owned(),
        },
        DecisionQuestion::Choice {
            id: "thinking_move".to_owned(),
            question: "识别当前思考推进动作：".to_owned(),
            options: vec![
                DecisionChoiceOption {
                    name: "framing".to_owned(),
                    description: "界定核心议题或摆事实约束".to_owned(),
                },
                DecisionChoiceOption {
                    name: "branching".to_owned(),
                    description: "展开新的备选方案或路径分叉".to_owned(),
                },
                DecisionChoiceOption {
                    name: "weighing".to_owned(),
                    description: "权衡方案的支撑理由或潜在风险代价".to_owned(),
                },
                DecisionChoiceOption {
                    name: "concluding".to_owned(),
                    description: "收敛取舍或形成阶段性结论".to_owned(),
                },
            ],
        },
        DecisionQuestion::Score {
            id: "complexity".to_owned(),
            question: "这段新增文本的思维推理复杂度有多高？短句和日常随笔选低分，多方案冲突与隐含前提选高分。".to_owned(),
            levels: vec![
                "极简短句、闲聊、单一日常记录或顺延补充（1-2张卡即可，无需深度思考）".to_owned(),
                "清晰的单点想法、简单计划或局部事实补充".to_owned(),
                "包含多个备选方案对比或明确优缺点分析".to_owned(),
                "多维约束条件与较复杂的利弊权衡".to_owned(),
                "高度复杂的系统性决策，含多重隐含前提与尖锐价值冲突".to_owned(),
            ],
        },
        DecisionQuestion::YesNo {
            id: "need_rag".to_owned(),
            question: "当前段落是否涉及个人过往经验、长期约束或需要对照历史资料？".to_owned(),
            yes: "需要检索历史日记、复盘经验或已收集资料作旁路参考".to_owned(),
            no: "纯当下新话题，无需检索历史资料".to_owned(),
        },
        DecisionQuestion::Choice {
            id: "topology".to_owned(),
            question: "优先根据【本轮新增片段】（无新增时看当前正文）判断最适合表达这段思考的思维拓扑类型：".to_owned(),
            options: vec![
                DecisionChoiceOption {
                    name: "concept_hierarchy".to_owned(),
                    description: "概念总分拆解：学习新概念、模块综述、总括+分项列举（如前置知识、架构组成、三大瓶颈）".to_owned(),
                },
                DecisionChoiceOption {
                    name: "causal_derivation".to_owned(),
                    description: "公理/公式推导链：数学定义、符号推导、求导证明、手算算例或源码因果追踪".to_owned(),
                },
                DecisionChoiceOption {
                    name: "tradeoff_decision".to_owned(),
                    description: "多方案权衡：多个竞争备选路径对比、架构选型或明确优缺点取舍".to_owned(),
                },
                DecisionChoiceOption {
                    name: "action_breakdown".to_owned(),
                    description: "目标行动拆解：日常工作进展、开发记录、打算或待办排期（如今天做什么、晚上学什么）".to_owned(),
                },
                DecisionChoiceOption {
                    name: "free_reflection".to_owned(),
                    description: "复盘梳理：日常随笔、会议纪要、经历复盘或个人观点判断".to_owned(),
                },
            ],
        },
    ]
}

/// Builds a canonical `graph_choice` [`DecisionGatewayRequest`] using sorted-key canonical JSON
/// truncated to 800 Unicode code points (`thinking_graph.py::build_sglang_graph_choice_payload`).
pub fn build_graph_choice_request(
    model: &str,
    state_obj: &Value,
    question_id: &str,
    instructions: &str,
    options: &[(String, String)],
) -> Result<DecisionGatewayRequest, LlmError> {
    if !state_obj.is_object() || options.len() < 2 {
        return Err(LlmError::InvalidPayload(
            "graph_choice requires a state object and at least 2 options".to_owned(),
        ));
    }
    let canonical_state = canonical_json(state_obj)
        .map_err(|e| LlmError::InvalidPayload(format!("canonical state error: {e}")))?;
    let truncated_state: String = canonical_state.chars().take(800).collect();
    let question = json!({
        "id": question_id,
        "type": "choice",
        "question": instructions,
        "options": options
            .iter()
            .map(|(name, desc)| json!({ "name": name, "description": desc }))
            .collect::<Vec<_>>(),
    });
    Ok(DecisionGatewayRequest {
        model: model.to_owned(),
        input: truncated_state,
        questions: vec![question],
    })
}

/// Normalizes choice probabilities from a `:30001/v1/decisions` choice entry.
#[must_use]
pub fn parse_choice_probabilities(
    entry: &Value,
    option_keys: &[String],
) -> Option<BTreeMap<String, f64>> {
    if option_keys.len() < 2 {
        return None;
    }
    let obj = entry.as_object()?;
    if let Some(raw_probs) = obj.get("probabilities").and_then(Value::as_object) {
        let mut mapped = BTreeMap::new();
        let mut total = 0.0f64;
        for key in option_keys {
            if let Some(v) = raw_probs.get(key).and_then(Value::as_f64) {
                if v.is_finite() && v >= 0.0 {
                    mapped.insert(key.clone(), v);
                    total += v;
                }
            }
        }
        if mapped.len() == option_keys.len() && total > 0.0 {
            for val in mapped.values_mut() {
                *val /= total;
            }
            return Some(mapped);
        }
    }
    let raw_choice = obj
        .get("choice")
        .or_else(|| obj.get("value"))
        .or_else(|| obj.get("answer"))
        .and_then(Value::as_str)?
        .trim();
    if !option_keys.iter().any(|k| k == raw_choice) {
        return None;
    }
    let raw_conf = obj
        .get("confidence")
        .or_else(|| obj.get("label_mass"))
        .and_then(Value::as_f64)
        .unwrap_or(0.78);
    #[allow(clippy::cast_precision_loss)]
    let min_conf = 1.0 / (option_keys.len() as f64) + 0.02;
    let conf = raw_conf.clamp(min_conf, 0.98);
    #[allow(clippy::cast_precision_loss)]
    let other = (1.0 - conf) / ((option_keys.len() - 1).max(1) as f64);
    let mut dist = BTreeMap::new();
    for key in option_keys {
        dist.insert(key.clone(), if key == raw_choice { conf } else { other });
    }
    Some(dist)
}
