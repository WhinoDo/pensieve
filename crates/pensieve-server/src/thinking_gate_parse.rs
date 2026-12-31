//! Parser for `:30001/v1/decisions` SGLang 0.6B decision gateway responses.
//!
//! Supports both SGLang 1.0 `answers` (object or array) and legacy `decisions` / `results` /
//! `outputs` envelopes, computing real `label_mass` confidence so [`pensieve_llm::select_reasoning_profile`]
//! stays 100% consistent across `event: gate` and `StreamRequest.profile`.

use pensieve_thinking::{compute_text_delta, has_tradeoff_decision_signal, ThinkingTopology};
use serde_json::Value;

#[derive(Debug, Clone, PartialEq)]
pub(crate) struct ParsedSglangGateTurn {
    pub should_update: bool,
    pub complexity_score: u8,
    pub label_mass: f64,
    pub topology: String,
    pub thinking_move: String,
    pub need_rag: bool,
}

fn find_decisions_container(data: &Value) -> Option<&Value> {
    data.get("answers")
        .or_else(|| data.get("decisions"))
        .or_else(|| data.get("results"))
        .or_else(|| data.get("outputs"))
}

fn extract_decision_value<'a>(
    container: &'a Value,
    key: &str,
    index_fallback: Option<usize>,
) -> Option<&'a Value> {
    if let Some(obj) = container.as_object() {
        return obj.get(key);
    }
    if let Some(arr) = container.as_array() {
        for item in arr {
            if let Some(obj) = item.as_object() {
                if obj.get("id").and_then(Value::as_str) == Some(key)
                    || obj.get("name").and_then(Value::as_str) == Some(key)
                {
                    return Some(item);
                }
            }
        }
        if let Some(idx) = index_fallback {
            return arr.get(idx);
        }
    }
    None
}

fn parse_yes_no_value(entry_opt: Option<&Value>, default_val: bool) -> (bool, Option<f64>) {
    let Some(entry) = entry_opt else {
        return (default_val, None);
    };
    if let Some(b) = entry.as_bool() {
        return (b, None);
    }
    if let Some(s) = entry.as_str() {
        let flag = matches!(
            s.trim().to_ascii_lowercase().as_str(),
            "yes" | "true" | "1" | "是"
        );
        return (flag, None);
    }
    let Some(obj) = entry.as_object() else {
        return (default_val, None);
    };
    let conf = obj
        .get("confidence")
        .or_else(|| obj.get("label_mass"))
        .and_then(Value::as_f64)
        .filter(|v| v.is_finite())
        .map(|v| v.clamp(0.0, 1.0));
    if let Some(raw) = obj.get("value").or_else(|| obj.get("answer")) {
        let flag = match raw {
            Value::Bool(b) => *b,
            Value::Number(n) => n.as_f64().is_some_and(|x| x != 0.0),
            Value::String(s) => matches!(
                s.trim().to_ascii_lowercase().as_str(),
                "yes" | "true" | "1" | "是"
            ),
            _ => default_val,
        };
        return (flag, conf);
    }
    if let Some(probs) = obj.get("probabilities").and_then(Value::as_object) {
        let yes_opt = probs
            .get("yes")
            .or_else(|| probs.get("Yes"))
            .and_then(Value::as_f64)
            .filter(|v| v.is_finite());
        let no_opt = probs
            .get("no")
            .or_else(|| probs.get("No"))
            .and_then(Value::as_f64)
            .filter(|v| v.is_finite());
        if yes_opt.is_some() || no_opt.is_some() {
            let yes_p = yes_opt.unwrap_or(0.0);
            let no_p = no_opt.unwrap_or(0.0);
            return (
                yes_p >= no_p,
                conf.or_else(|| Some(yes_p.max(no_p).clamp(0.0, 1.0))),
            );
        }
    }
    (default_val, conf)
}

fn parse_choice_value(entry_opt: Option<&Value>) -> (Option<String>, Option<f64>) {
    let Some(entry) = entry_opt else {
        return (None, None);
    };
    if let Some(s) = entry.as_str() {
        let t = s.trim().to_ascii_lowercase();
        return ((!t.is_empty()).then_some(t), None);
    }
    let Some(obj) = entry.as_object() else {
        return (None, None);
    };
    let explicit_conf = obj
        .get("confidence")
        .or_else(|| obj.get("label_mass"))
        .and_then(Value::as_f64)
        .filter(|v| v.is_finite())
        .map(|v| v.clamp(0.0, 1.0));
    if let Some(s) = obj
        .get("choice")
        .or_else(|| obj.get("value"))
        .or_else(|| obj.get("answer"))
        .and_then(Value::as_str)
    {
        let t = s.trim().to_ascii_lowercase();
        if !t.is_empty() {
            return (Some(t), explicit_conf);
        }
    }
    if let Some(probs) = obj.get("probabilities").and_then(Value::as_object) {
        let mut best: Option<(String, f64)> = None;
        for (k, v) in probs {
            if let Some(p) = v.as_f64().filter(|x| x.is_finite()) {
                if best.as_ref().is_none_or(|(_, bp)| p > *bp) {
                    best = Some((k.trim().to_ascii_lowercase(), p));
                }
            }
        }
        if let Some((choice, top_p)) = best {
            return (
                (!choice.is_empty()).then_some(choice),
                explicit_conf.or_else(|| Some(top_p.clamp(0.0, 1.0))),
            );
        }
    }
    (None, explicit_conf)
}

fn parse_complexity_and_mass(
    entry_opt: Option<&Value>,
    top_data: &Value,
    fallback_confs: &[Option<f64>],
) -> (u8, f64, bool) {
    let mut score_u8 = 2u8;
    let mut mass_opt: Option<f64> = None;
    let mut is_zero_based_score = false;

    if let Some(entry) = entry_opt {
        if let Some(num) = entry.as_f64().filter(|v| v.is_finite()) {
            #[allow(clippy::cast_possible_truncation)]
            let rounded = (num.round() as i32).clamp(1, 5);
            score_u8 = u8::try_from(rounded).unwrap_or(2);
        } else if let Some(s) = entry.as_str().and_then(|s| s.trim().parse::<f64>().ok()) {
            #[allow(clippy::cast_possible_truncation)]
            let rounded = (s.round() as i32).clamp(1, 5);
            score_u8 = u8::try_from(rounded).unwrap_or(2);
        } else if let Some(obj) = entry.as_object() {
            mass_opt = obj
                .get("label_mass")
                .or_else(|| obj.get("confidence"))
                .and_then(Value::as_f64)
                .filter(|v| v.is_finite())
                .map(|v| v.clamp(0.0, 1.0));

            let probs_opt = obj.get("probabilities").and_then(Value::as_object);
            if mass_opt.is_none() {
                if let Some(probs) = probs_opt {
                    let max_p = probs
                        .values()
                        .filter_map(Value::as_f64)
                        .filter(|v| v.is_finite())
                        .fold(0.0_f64, f64::max);
                    if max_p > 0.0 {
                        mass_opt = Some(max_p.clamp(0.0, 1.0));
                    }
                }
            }

            if let Some(raw_v) = obj
                .get("value")
                .or_else(|| obj.get("answer"))
                .filter(|v| !v.is_null())
            {
                let parsed_num = raw_v
                    .as_f64()
                    .or_else(|| raw_v.as_str().and_then(|s| s.trim().parse::<f64>().ok()));
                if let Some(n) = parsed_num.filter(|v| v.is_finite()) {
                    #[allow(clippy::cast_possible_truncation)]
                    let clamped = (n.round() as i32).clamp(1, 5);
                    score_u8 = u8::try_from(clamped).unwrap_or(2);
                }
            } else if let Some(raw_s) = obj
                .get("score")
                .and_then(|v| {
                    v.as_f64()
                        .or_else(|| v.as_str()?.trim().parse::<f64>().ok())
                })
                .filter(|v| v.is_finite())
            {
                let zero_based = obj.get("type").and_then(Value::as_str) == Some("score")
                    || probs_opt.is_some_and(|p| p.contains_key("0"));
                is_zero_based_score = zero_based;
                #[allow(clippy::cast_possible_truncation)]
                let numeric = (raw_s.round() as i32) + i32::from(zero_based);
                score_u8 = u8::try_from(numeric.clamp(1, 5)).unwrap_or(2);
            }
        }
    }

    let resolved_mass = mass_opt
        .or_else(|| {
            top_data
                .get("label_mass")
                .or_else(|| top_data.get("confidence"))
                .and_then(Value::as_f64)
                .filter(|v| v.is_finite())
                .map(|v| v.clamp(0.0, 1.0))
        })
        .or_else(|| {
            let valid: Vec<f64> = fallback_confs.iter().copied().flatten().collect();
            (!valid.is_empty()).then(|| {
                #[allow(clippy::cast_precision_loss)]
                let avg = valid.iter().sum::<f64>() / (valid.len() as f64);
                avg.clamp(0.0, 1.0)
            })
        })
        .unwrap_or(0.90);

    (score_u8, resolved_mass, is_zero_based_score)
}

pub(crate) fn parse_sglang_gate_decisions(
    data: &Value,
    prev_body: &str,
    curr_body: &str,
) -> Option<ParsedSglangGateTurn> {
    let container = find_decisions_container(data)?;
    let is_non_empty = container.as_object().is_some_and(|m| !m.is_empty())
        || container.as_array().is_some_and(|a| !a.is_empty());
    if !is_non_empty {
        return None;
    }

    let q_update = extract_decision_value(container, "should_update", Some(0));
    let q_move = extract_decision_value(container, "thinking_move", Some(1));
    let q_comp = extract_decision_value(container, "complexity", Some(2));
    let q_rag = extract_decision_value(container, "need_rag", Some(3));
    let q_topo = extract_decision_value(container, "topology", None)
        .or_else(|| extract_decision_value(container, "entry_mode", None))
        .or_else(|| extract_decision_value(container, "topology", Some(4)));

    let (should_update, conf_upd) = parse_yes_no_value(q_update, true);
    let (raw_move, conf_move) = parse_choice_value(q_move);
    let thinking_move = match raw_move.as_deref() {
        Some(m @ ("framing" | "branching" | "weighing" | "concluding")) => m.to_owned(),
        _ => "framing".to_owned(),
    };

    let (raw_topo, conf_topo) = parse_choice_value(q_topo);
    let topology = match raw_topo.as_deref() {
        Some(
            t @ ("concept_hierarchy" | "causal_derivation" | "tradeoff_decision"
            | "action_breakdown" | "free_reflection"),
        ) => t.to_owned(),
        Some("daily_plan") => "action_breakdown".to_owned(),
        Some("decision") => "tradeoff_decision".to_owned(),
        Some("reflection") => "free_reflection".to_owned(),
        _ => {
            let delta = compute_text_delta(prev_body, curr_body).trim();
            let probe = if delta.is_empty() { curr_body } else { delta };
            ThinkingTopology::infer_heuristic(probe).as_str().to_owned()
        }
    };

    let (need_rag, conf_rag) = parse_yes_no_value(q_rag, false);
    let (mut complexity_score, label_mass, zero_based) =
        parse_complexity_and_mass(q_comp, data, &[conf_upd, conf_move, conf_topo, conf_rag]);

    // Correct Qwen3-0.6B's mid-tier prior bias on short non-tradeoff turns (`server/thinking_graph.py`):
    // single short clauses (<40 chars) without comparison/tradeoff cues route to fast `effort="off"`.
    let clean_delta = compute_text_delta(prev_body, curr_body).trim();
    if zero_based
        && !clean_delta.is_empty()
        && clean_delta.chars().count() < 40
        && !has_tradeoff_decision_signal(clean_delta)
    {
        complexity_score = complexity_score.min(2);
    }

    Some(ParsedSglangGateTurn {
        should_update,
        complexity_score,
        label_mass,
        topology,
        thinking_move,
        need_rag,
    })
}

#[cfg(test)]
mod tests {
    use pensieve_domain::Qwen4Effort;
    use pensieve_llm::select_reasoning_profile;
    use serde_json::json;

    use super::*;

    #[test]
    fn parses_sglang_decisions_and_reaches_xhigh_on_rocm_w7900d() {
        let payload = json!({
            "answers": {
                "should_update": { "value": "yes", "confidence": 0.94 },
                "thinking_move": { "choice": "weighing", "confidence": 0.81 },
                "complexity": {
                    "type": "score",
                    "score": 4.0,
                    "probabilities": { "0": 0.02, "1": 0.05, "2": 0.18, "3": 0.35, "4": 0.40 }
                },
                "need_rag": { "probabilities": { "yes": 0.88, "no": 0.12 } },
                "topology": { "choice": "tradeoff_decision", "confidence": 0.77 }
            }
        });
        let parsed = parse_sglang_gate_decisions(&payload, "", "权衡多维隐含前提与价值冲突")
            .expect("parsed");
        assert!(parsed.should_update);
        assert_eq!(parsed.complexity_score, 5);
        assert!((parsed.label_mass - 0.40).abs() < 1e-6);
        assert_eq!(parsed.topology, "tradeoff_decision");
        assert_eq!(parsed.thinking_move, "weighing");
        assert!(parsed.need_rag);

        let prof_rocm = select_reasoning_profile(parsed.complexity_score, parsed.label_mass, true);
        assert_eq!(prof_rocm.effort, Qwen4Effort::Xhigh);

        let prof_12g = select_reasoning_profile(parsed.complexity_score, parsed.label_mass, false);
        assert_eq!(prof_12g.effort, Qwen4Effort::High);
    }

    #[test]
    fn empty_or_missing_answers_returns_none_for_heuristic_fallback() {
        assert!(parse_sglang_gate_decisions(&json!({}), "", "测试").is_none());
        assert!(parse_sglang_gate_decisions(&json!({ "answers": {} }), "", "测试").is_none());
    }

    #[test]
    fn clamps_short_non_tradeoff_sglang_score_to_effort_off_while_preserving_tradeoff_turns() {
        let mid_score_payload = json!({
            "answers": {
                "should_update": { "value": "yes", "confidence": 0.96 },
                "thinking_move": { "choice": "framing", "confidence": 0.88 },
                "complexity": {
                    "type": "score",
                    "score": 2.0,
                    "label_mass": 0.9998,
                    "probabilities": { "0": 0.01, "1": 0.15, "2": 0.72, "3": 0.10, "4": 0.02 }
                },
                "need_rag": { "value": "no", "confidence": 0.95 },
                "topology": { "choice": "free_reflection", "confidence": 0.90 }
            }
        });

        let short_casual = parse_sglang_gate_decisions(
            &mid_score_payload,
            "",
            "买了一杯美式咖啡，准备下午写代码。",
        )
        .expect("parsed casual");
        assert_eq!(short_casual.complexity_score, 2);
        assert_eq!(
            select_reasoning_profile(short_casual.complexity_score, short_casual.label_mass, true)
                .effort,
            Qwen4Effort::Off
        );

        let short_tradeoff =
            parse_sglang_gate_decisions(&mid_score_payload, "", "方案A和方案B对比成本风险。")
                .expect("parsed tradeoff");
        assert_eq!(short_tradeoff.complexity_score, 3);
        assert_eq!(
            select_reasoning_profile(
                short_tradeoff.complexity_score,
                short_tradeoff.label_mass,
                true
            )
            .effort,
            Qwen4Effort::Low
        );

        let long_non_tradeoff = parse_sglang_gate_decisions(
            &mid_score_payload,
            "",
            "今天上午整理了整个桌面端离线编译流程，把脚本的依赖隔离、环境检测、以及本地打包产物归档路径全部梳理清楚了。",
        )
        .expect("parsed long");
        assert_eq!(long_non_tradeoff.complexity_score, 3);

        // Explicit JSON `value: null` falls through to `score`, and missing yes/no keys preserve
        // `need_rag = false` instead of flipping `0.0 >= 0.0` to `true`.
        let null_value_payload = json!({
            "answers": {
                "should_update": { "value": "yes", "confidence": 0.92 },
                "thinking_move": { "choice": "weighing", "confidence": 0.85 },
                "complexity": {
                    "type": "score",
                    "value": null,
                    "score": 4.0,
                    "probabilities": { "0": 0.02, "1": 0.05, "2": 0.13, "3": 0.30, "4": 0.50 }
                },
                "need_rag": { "probabilities": { "other": 0.90 } },
                "topology": { "choice": "tradeoff_decision", "confidence": 0.88 }
            }
        });
        let parsed_null = parse_sglang_gate_decisions(
            &null_value_payload,
            "",
            "权衡 SQLite 与 DuckDB 的多维度并发写入与分析性能代价。",
        )
        .expect("parsed null value");
        assert_eq!(parsed_null.complexity_score, 5);
        assert!(!parsed_null.need_rag);
    }
}
