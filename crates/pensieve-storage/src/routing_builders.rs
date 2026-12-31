//! Channel A routing dataset record builder (`ibis_option_weighing`).
//!
//! Mirrors `server/routing_dataset.py::build_ibis_option_weighing_record` with strict
//! pre-decision state whitelists and multi-source anti-pollution fences.

use std::collections::{BTreeMap, HashSet};

use serde_json::{json, Map, Value};

use crate::error::{StorageError, StorageResult};
use crate::routing_validation::{
    clean_text, compute_disagreement_score, compute_ibis_soft_probabilities, head_chars,
    is_personal_eligible_node, sanitize_generator_model, trim_state_for_budget,
    validate_body_evidence_spans, validate_routing_question_and_gold, GRAPH_CHOICE_INSTRUCTIONS,
    GRAPH_CHOICE_QUESTION_ID, MAX_PATH_UTF8_BYTES,
};

pub use crate::routing_builders_signals::{
    build_sidecar_dismiss_record, build_sidecar_pin_records, build_wheel_diverge_escalation_record,
    build_wheel_noise_prune_record, SidecarDismissRecordParams, SidecarPinRecordParams,
    WheelDivergeEscalationRecordParams, WheelNoisePruneRecordParams,
};

pub(crate) fn compact_graph_summary(graph: Option<&Value>, max_nodes: usize) -> String {
    let Some(nodes) = graph.and_then(|g| g.get("nodes")).and_then(Value::as_array) else {
        return String::new();
    };
    let mut parts = Vec::new();
    for node in nodes {
        if !is_personal_eligible_node(node) {
            continue;
        }
        let label = clean_text(node.get("label").and_then(Value::as_str), 36);
        let kind = node.get("kind").and_then(Value::as_str).unwrap_or("fact");
        if !label.is_empty() {
            parts.push(format!("[{kind}]{label}"));
        }
        if parts.len() >= max_nodes {
            break;
        }
    }
    parts.join("；")
}

/// Parameters for building a Channel-A `ibis_option_weighing` record.
#[derive(Debug, Clone)]
pub struct IbisWeighingRecordParams {
    pub diary_id: String,
    pub issue_node_id: String,
    pub selected_option_id: String,
    pub graph: Option<Value>,
    pub options: Option<Vec<Value>>,
    pub goal: Option<String>,
    pub constraints: Option<Vec<String>>,
    pub energy: Option<String>,
    pub confidence_tier: String,
    pub primary_prob: Option<f64>,
    pub archived_option_ids: Vec<String>,
    pub raw_body: Option<String>,
    pub revision_id: Option<String>,
    pub ckpt_id: Option<String>,
    pub gate_prediction: Option<Value>,
    pub evidence: Option<Vec<Value>>,
    pub generator_model: Option<String>,
}

/// Builds a Channel-A `graph_choice` (`ibis_option_weighing`) record.
pub fn build_ibis_option_weighing_record(
    params: &IbisWeighingRecordParams,
) -> StorageResult<Value> {
    let clean_diary_id = clean_text(Some(&params.diary_id), 128);
    let clean_issue_id = clean_text(Some(&params.issue_node_id), 64);
    if clean_diary_id.is_empty() || clean_issue_id.is_empty() {
        return Err(StorageError::UnprocessableEntity(
            "diary_id 与 issue_node_id 不能为空".to_owned(),
        ));
    }

    let archived_set: HashSet<String> = params
        .archived_option_ids
        .iter()
        .map(|s| s.trim().to_owned())
        .filter(|s| !s.is_empty())
        .collect();
    let mut resolved_goal = clean_text(params.goal.as_deref(), 160);
    let mut resolved_constraints: Vec<String> = params
        .constraints
        .as_deref()
        .unwrap_or(&[])
        .iter()
        .map(|c| clean_text(Some(c), 80))
        .filter(|c| !c.is_empty())
        .take(4)
        .collect();
    let mut resolved_options: Vec<Value> = Vec::new();
    let mut source_node_ids: Vec<String> = vec![clean_issue_id.clone()];
    let mut collected_evidence: Vec<Value> = params.evidence.clone().unwrap_or_default();

    if let Some(nodes) = params
        .graph
        .as_ref()
        .and_then(|g| g.get("nodes"))
        .and_then(Value::as_array)
    {
        let mut by_id: BTreeMap<String, &Value> = BTreeMap::new();
        for n in nodes {
            if let Some(id) = n
                .get("id")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
            {
                by_id.insert(id.to_owned(), n);
            }
        }
        if let Some(issue_node) = by_id.get(&clean_issue_id) {
            if !is_personal_eligible_node(issue_node) {
                return Err(StorageError::UnprocessableEntity(
                    "外部文献源节点或未确认候选节点禁止生成个人方案偏好样本".to_owned(),
                ));
            }
            if resolved_goal.is_empty() {
                resolved_goal = clean_text(issue_node.get("label").and_then(Value::as_str), 160);
            }
            if collected_evidence.is_empty() {
                if let Some(ev) = issue_node.get("evidence").filter(|v| v.is_object()) {
                    if matches!(
                        ev.get("source_type").and_then(Value::as_str),
                        None | Some("diary_body")
                    ) {
                        collected_evidence.push(ev.clone());
                    }
                }
            }
        }

        if resolved_constraints.is_empty() {
            for node in nodes {
                if node.get("kind").and_then(Value::as_str) != Some("fact")
                    || node.get("parent_id").and_then(Value::as_str)
                        != Some(clean_issue_id.as_str())
                    || !is_personal_eligible_node(node)
                {
                    continue;
                }
                let fact_label = clean_text(node.get("label").and_then(Value::as_str), 80);
                if !fact_label.is_empty() && !resolved_constraints.contains(&fact_label) {
                    resolved_constraints.push(fact_label);
                }
                if resolved_constraints.len() >= 4 {
                    break;
                }
            }
        }

        if params.options.is_none() {
            for node in nodes {
                if node.get("kind").and_then(Value::as_str) != Some("option")
                    || node.get("parent_id").and_then(Value::as_str)
                        != Some(clean_issue_id.as_str())
                    || !is_personal_eligible_node(node)
                {
                    continue;
                }
                let Some(opt_node_id) = node
                    .get("id")
                    .and_then(Value::as_str)
                    .filter(|s| !s.is_empty())
                else {
                    continue;
                };
                let mut pros = Vec::new();
                let mut cons = Vec::new();
                let mut pro_count = 0i64;
                let mut con_count = 0i64;
                for child in nodes {
                    if child.get("parent_id").and_then(Value::as_str) != Some(opt_node_id)
                        || !is_personal_eligible_node(child)
                    {
                        continue;
                    }
                    let c_label = clean_text(child.get("label").and_then(Value::as_str), 60);
                    match child.get("kind").and_then(Value::as_str) {
                        Some("pro") => {
                            pro_count += 1;
                            if !c_label.is_empty() && pros.len() < 2 {
                                pros.push(c_label);
                            }
                        }
                        Some("con") => {
                            con_count += 1;
                            if !c_label.is_empty() && cons.len() < 2 {
                                cons.push(c_label);
                            }
                        }
                        _ => {}
                    }
                }
                let option_id = if opt_node_id.starts_with("opt_") {
                    opt_node_id.to_owned()
                } else {
                    format!("opt_{opt_node_id}")
                };
                let archived =
                    archived_set.contains(opt_node_id) || archived_set.contains(&option_id);
                resolved_options.push(json!({
                    "option_id": option_id,
                    "node_id": opt_node_id,
                    "text": clean_text(node.get("label").and_then(Value::as_str), 120),
                    "pros_summary": pros,
                    "cons_summary": cons,
                    "pro_count": pro_count,
                    "con_count": con_count,
                    "archived": archived,
                }));
                if params.evidence.is_none() {
                    if let Some(ev) = node.get("evidence").filter(|v| v.is_object()) {
                        if matches!(
                            ev.get("source_type").and_then(Value::as_str),
                            None | Some("diary_body")
                        ) {
                            collected_evidence.push(ev.clone());
                        }
                    }
                }
            }
        }
    }

    if let Some(ref opts_in) = params.options {
        for opt in opts_in {
            let Some(oobj) = opt.as_object() else {
                return Err(StorageError::UnprocessableEntity(
                    "option 项必须是对象".to_owned(),
                ));
            };
            if (oobj.contains_key("kind")
                || oobj.contains_key("origin")
                || oobj.contains_key("stage")
                || oobj.contains_key("personal_eligible"))
                && !is_personal_eligible_node(opt)
            {
                return Err(StorageError::UnprocessableEntity(
                    "外部文献源节点或未确认候选节点禁止作为个人偏好选项".to_owned(),
                ));
            }
            let oid = clean_text(
                oobj.get("option_id")
                    .or_else(|| oobj.get("id"))
                    .and_then(Value::as_str),
                64,
            );
            let text = clean_text(
                oobj.get("text")
                    .or_else(|| oobj.get("label"))
                    .and_then(Value::as_str),
                120,
            );
            if oid.is_empty() || text.is_empty() {
                return Err(StorageError::UnprocessableEntity(
                    "每个备选方案必须包含非空的 option_id 与 text".to_owned(),
                ));
            }
            let pros: Vec<String> = oobj
                .get("pros_summary")
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(|p| p.as_str().map(|s| clean_text(Some(s), 60)))
                        .filter(|s| !s.is_empty())
                        .take(2)
                        .collect()
                })
                .unwrap_or_default();
            let cons: Vec<String> = oobj
                .get("cons_summary")
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(|c| c.as_str().map(|s| clean_text(Some(s), 60)))
                        .filter(|s| !s.is_empty())
                        .take(2)
                        .collect()
                })
                .unwrap_or_default();
            let node_id = clean_text(
                oobj.get("node_id")
                    .and_then(Value::as_str)
                    .or(Some(oid.as_str())),
                64,
            );
            let pro_count = match oobj.get("pro_count") {
                None | Some(Value::Null) => i64::try_from(pros.len()).unwrap_or(0),
                Some(v) => {
                    let Some(n) = v.as_i64().filter(|&x| x >= 0) else {
                        return Err(StorageError::UnprocessableEntity(
                            "pro_count 必须是非负整数".to_owned(),
                        ));
                    };
                    n
                }
            };
            let con_count = match oobj.get("con_count") {
                None | Some(Value::Null) => i64::try_from(cons.len()).unwrap_or(0),
                Some(v) => {
                    let Some(n) = v.as_i64().filter(|&x| x >= 0) else {
                        return Err(StorageError::UnprocessableEntity(
                            "con_count 必须是非负整数".to_owned(),
                        ));
                    };
                    n
                }
            };
            let archived = oobj
                .get("archived")
                .and_then(Value::as_bool)
                .unwrap_or(false)
                || archived_set.contains(&oid)
                || archived_set.contains(&node_id);
            resolved_options.push(json!({
                "option_id": oid,
                "node_id": node_id,
                "text": text,
                "pros_summary": pros,
                "cons_summary": cons,
                "pro_count": pro_count,
                "con_count": con_count,
                "archived": archived,
            }));
        }
    }

    let option_id_set: HashSet<String> = resolved_options
        .iter()
        .filter_map(|o| {
            o.get("option_id")
                .and_then(Value::as_str)
                .map(str::to_owned)
        })
        .collect();
    let mut normalized_selected = clean_text(Some(&params.selected_option_id), 64);
    if !option_id_set.contains(&normalized_selected) {
        let prefixed = format!("opt_{normalized_selected}");
        if option_id_set.contains(&prefixed) {
            normalized_selected = prefixed;
        } else {
            return Err(StorageError::UnprocessableEntity(format!(
                "选定方案 {:?} 不在已确认个人备选方案中",
                params.selected_option_id
            )));
        }
    }

    if resolved_options.len() < 2 {
        return Err(StorageError::UnprocessableEntity(
            "IBIS 决策子树至少需要 2 个已确认的个人备选方案".to_owned(),
        ));
    }

    if resolved_options.len() > 6 {
        let selected_item = resolved_options
            .iter()
            .find(|o| o.get("option_id").and_then(Value::as_str) == Some(&normalized_selected))
            .cloned();
        let mut others: Vec<Value> = resolved_options
            .into_iter()
            .filter(|o| o.get("option_id").and_then(Value::as_str) != Some(&normalized_selected))
            .collect();
        others.sort_by(|a, b| {
            let sa = a
                .get("pro_count")
                .and_then(Value::as_i64)
                .unwrap_or(0)
                .saturating_add(a.get("con_count").and_then(Value::as_i64).unwrap_or(0));
            let sb = b
                .get("pro_count")
                .and_then(Value::as_i64)
                .unwrap_or(0)
                .saturating_add(b.get("con_count").and_then(Value::as_i64).unwrap_or(0));
            let na = !a.get("archived").and_then(Value::as_bool).unwrap_or(false);
            let nb = !b.get("archived").and_then(Value::as_bool).unwrap_or(false);
            (sb, nb).cmp(&(sa, na))
        });
        let mut trimmed = Vec::with_capacity(6);
        if let Some(sel) = selected_item {
            trimmed.push(sel);
        }
        trimmed.extend(others.into_iter().take(5));
        resolved_options = trimmed;
    }

    let mut seen_texts = HashSet::new();
    for opt in &resolved_options {
        let txt = opt.get("text").and_then(Value::as_str).unwrap_or("");
        if !seen_texts.insert(txt.to_owned()) {
            return Err(StorageError::UnprocessableEntity(
                "备选方案文案存在重复，无法构成合法选择题".to_owned(),
            ));
        }
        let nid = opt
            .get("node_id")
            .or_else(|| opt.get("option_id"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        if !nid.is_empty() && !source_node_ids.contains(&nid) {
            source_node_ids.push(nid);
        }
    }

    let validated_evidence = if collected_evidence.is_empty() {
        Vec::new()
    } else {
        validate_body_evidence_spans(params.raw_body.as_deref(), &collected_evidence, false)?
    };

    let clean_energy = clean_text(params.energy.as_deref(), 40);
    let state_options: Vec<Value> = resolved_options
        .iter()
        .map(|opt| {
            json!({
                "option_id": opt["option_id"],
                "text": opt["text"],
                "pros_summary": opt["pros_summary"],
                "cons_summary": opt["cons_summary"],
            })
        })
        .collect();
    let mut state_obj = json!({
        "task": "predict_endorsed_action",
        "context": {
            "energy": if clean_energy.is_empty() { Value::Null } else { Value::String(clean_energy) },
            "goal": if resolved_goal.is_empty() { "当前议题方案权衡" } else { resolved_goal.as_str() },
            "constraints": resolved_constraints,
        },
        "options": state_options,
    });

    let mut criteria = Map::new();
    for opt in &resolved_options {
        if let (Some(oid), Some(txt)) = (
            opt.get("option_id").and_then(Value::as_str),
            opt.get("text").and_then(Value::as_str),
        ) {
            criteria.insert(oid.to_owned(), Value::String(txt.to_owned()));
        }
    }
    let questions = json!({
        GRAPH_CHOICE_QUESTION_ID: {
            "type": "choice",
            "instructions": GRAPH_CHOICE_INSTRUCTIONS,
            "criteria": criteria,
        }
    });

    let probs = compute_ibis_soft_probabilities(
        &resolved_options,
        &normalized_selected,
        &params.confidence_tier,
        params.primary_prob,
    )?;
    let gold = json!({
        GRAPH_CHOICE_QUESTION_ID: {
            "answer": normalized_selected,
            "probabilities": probs,
        }
    });

    state_obj = trim_state_for_budget(&state_obj, &questions, MAX_PATH_UTF8_BYTES)?;
    let dedup_key = format!("ibis:{clean_diary_id}:{clean_issue_id}");
    validate_routing_question_and_gold(&questions, &gold, &dedup_key)?;
    let disagreement =
        compute_disagreement_score(&questions, &gold, params.gate_prediction.as_ref());
    let first_opt_text = resolved_options[0]
        .get("text")
        .and_then(Value::as_str)
        .unwrap_or("");
    let title_src = if resolved_goal.is_empty() {
        first_opt_text
    } else {
        resolved_goal.as_str()
    };
    let title = head_chars(&format!("方案权衡：{title_src}"), 120);

    let rev = clean_text(params.revision_id.as_deref(), 128);
    let ckpt = clean_text(params.ckpt_id.as_deref(), 64);

    Ok(json!({
        "diary_id": clean_diary_id,
        "revision_id": if rev.is_empty() { Value::Null } else { Value::String(rev) },
        "ckpt_id": if ckpt.is_empty() { Value::Null } else { Value::String(ckpt) },
        "group_id": format!("diary-{clean_diary_id}"),
        "dedup_key": dedup_key,
        "workflow": "graph_choice",
        "signal_kind": "ibis_option_weighing",
        "title": title,
        "source_node_ids": source_node_ids,
        "evidence": validated_evidence,
        "state": state_obj,
        "questions": questions,
        "gold": gold,
        "gate_prediction": params.gate_prediction,
        "generator_model": sanitize_generator_model(params.generator_model.as_deref()),
        "context_meta": { "issue_node_id": clean_issue_id },
        "disagreement_score": disagreement,
    }))
}
