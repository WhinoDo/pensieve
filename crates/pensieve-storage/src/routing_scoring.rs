//! Budget trimming, IBIS soft-label water-filling probabilities, sidecar tag weights,
//! and L1 disagreement scoring for thinking routing datasets.

use std::collections::{BTreeMap, HashSet};

use pensieve_domain::{canonical_json, sha256_hex};
use pensieve_thinking::gate_questions::SIDECAR_TAG_OPTIONS;
use serde_json::{json, Map, Value};

use crate::error::{StorageError, StorageResult};
use crate::routing_validation::{
    head_chars, round_digits, routing_question_keys, DEFAULT_DISAGREEMENT_SCORE,
    VALID_RAG_RELATIONS,
};

fn question_candidates(question: &Value) -> Vec<String> {
    match question.get("type").and_then(Value::as_str).unwrap_or("") {
        "choice" => question
            .get("criteria")
            .and_then(Value::as_object)
            .map(|m| {
                m.values()
                    .map(|v| v.as_str().map_or_else(|| v.to_string(), str::to_owned))
                    .collect()
            })
            .unwrap_or_default(),
        "score" => question
            .get("criteria")
            .and_then(Value::as_array)
            .map(|a| {
                a.iter()
                    .map(|v| v.as_str().map_or_else(|| v.to_string(), str::to_owned))
                    .collect()
            })
            .unwrap_or_default(),
        "noul" => vec!["false".to_owned(), "true".to_owned()],
        _ => Vec::new(),
    }
}

/// Checks that every `[STATE]/[QUESTION]/[CANDIDATE]` path is strictly <= `max_bytes` UTF-8 bytes.
#[must_use]
pub fn routing_case_input_fits(state_obj: &Value, questions: &Value, max_bytes: usize) -> bool {
    let Ok(state_text) = canonical_json(state_obj) else {
        return false;
    };
    let Some(qmap) = questions.as_object() else {
        return true;
    };
    for question in qmap.values() {
        let instructions = question
            .get("instructions")
            .and_then(Value::as_str)
            .unwrap_or("");
        for candidate in question_candidates(question) {
            let path_text =
                format!("[STATE] {state_text}\n[QUESTION] {instructions}\n[CANDIDATE] {candidate}");
            if path_text.len() > max_bytes {
                return false;
            }
        }
    }
    true
}

/// Deterministically shrinks text fields inside `state_obj` until all candidate paths fit 2048 bytes.
pub fn trim_state_for_budget(
    state_obj: &Value,
    questions: &Value,
    max_bytes: usize,
) -> StorageResult<Value> {
    if routing_case_input_fits(state_obj, questions, max_bytes) {
        return Ok(state_obj.clone());
    }
    let mut working = state_obj.clone();
    for ratio in [0.75_f64, 0.55, 0.40, 0.28, 0.18, 0.10] {
        if let Some(obj) = working.as_object_mut() {
            for key in [
                "body_excerpt",
                "delta_excerpt",
                "graph_summary",
                "query",
                "deleted_excerpt",
            ] {
                if let Some(s) = obj.get(key).and_then(Value::as_str).map(str::to_owned) {
                    let clen = s.chars().count();
                    if clen > 24 {
                        #[allow(
                            clippy::cast_possible_truncation,
                            clippy::cast_sign_loss,
                            clippy::cast_precision_loss
                        )]
                        let target = ((clen as f64) * ratio).floor() as usize;
                        let clipped = head_chars(&s, target.max(24)).trim().to_owned();
                        obj.insert(key.to_owned(), Value::String(clipped));
                    }
                }
            }
            if let Some(cand) = obj.get_mut("candidate").and_then(Value::as_object_mut) {
                if let Some(s) = cand
                    .get("snippet")
                    .and_then(Value::as_str)
                    .map(str::to_owned)
                {
                    let clen = s.chars().count();
                    if clen > 24 {
                        #[allow(
                            clippy::cast_possible_truncation,
                            clippy::cast_sign_loss,
                            clippy::cast_precision_loss
                        )]
                        let target = ((clen as f64) * ratio).floor() as usize;
                        let clipped = head_chars(&s, target.max(24)).trim().to_owned();
                        cand.insert("snippet".to_owned(), Value::String(clipped));
                    }
                }
            }
            if let Some(ctx) = obj.get_mut("context").and_then(Value::as_object_mut) {
                if let Some(g) = ctx.get("goal").and_then(Value::as_str).map(str::to_owned) {
                    let clen = g.chars().count();
                    if clen > 24 {
                        #[allow(
                            clippy::cast_possible_truncation,
                            clippy::cast_sign_loss,
                            clippy::cast_precision_loss
                        )]
                        let target = ((clen as f64) * ratio).floor() as usize;
                        let clipped = head_chars(&g, target.max(24)).trim().to_owned();
                        ctx.insert("goal".to_owned(), Value::String(clipped));
                    }
                }
                if let Some(arr) = ctx.get("constraints").and_then(Value::as_array) {
                    let next: Vec<Value> = arr
                        .iter()
                        .take(4)
                        .filter_map(|item| {
                            let s = item.as_str()?;
                            let clen = s.chars().count();
                            #[allow(
                                clippy::cast_possible_truncation,
                                clippy::cast_sign_loss,
                                clippy::cast_precision_loss
                            )]
                            let target = ((clen as f64) * ratio).floor() as usize;
                            let clipped = head_chars(s, target.max(16)).trim().to_owned();
                            (!clipped.is_empty()).then_some(Value::String(clipped))
                        })
                        .collect();
                    ctx.insert("constraints".to_owned(), Value::Array(next));
                }
            }
            if let Some(opts) = obj.get_mut("options").and_then(Value::as_array_mut) {
                for opt in opts {
                    let Some(oobj) = opt.as_object_mut() else {
                        continue;
                    };
                    for list_key in ["pros_summary", "cons_summary"] {
                        if let Some(arr) = oobj.get(list_key).and_then(Value::as_array) {
                            let next: Vec<Value> = arr
                                .iter()
                                .take(2)
                                .filter_map(|item| {
                                    let s = item.as_str()?;
                                    let clen = s.chars().count();
                                    #[allow(
                                        clippy::cast_possible_truncation,
                                        clippy::cast_sign_loss,
                                        clippy::cast_precision_loss
                                    )]
                                    let target = ((clen as f64) * ratio).floor() as usize;
                                    let clipped = head_chars(s, target.max(12)).trim().to_owned();
                                    (!clipped.is_empty()).then_some(Value::String(clipped))
                                })
                                .collect();
                            oobj.insert(list_key.to_owned(), Value::Array(next));
                        }
                    }
                }
            }
        }
        if routing_case_input_fits(&working, questions, max_bytes) {
            return Ok(working);
        }
    }

    if let Some(obj) = working.as_object_mut() {
        if let Some(ctx) = obj.get_mut("context").and_then(Value::as_object_mut) {
            if let Some(arr) = ctx.get("constraints").and_then(Value::as_array) {
                let next: Vec<Value> = arr
                    .iter()
                    .take(2)
                    .map(|item| Value::String(head_chars(item.as_str().unwrap_or(""), 28)))
                    .collect();
                ctx.insert("constraints".to_owned(), Value::Array(next));
            }
        }
        if let Some(opts) = obj.get_mut("options").and_then(Value::as_array_mut) {
            for opt in opts {
                if let Some(oobj) = opt.as_object_mut() {
                    oobj.insert("pros_summary".to_owned(), json!([]));
                    oobj.insert("cons_summary".to_owned(), json!([]));
                }
            }
        }
    }
    if routing_case_input_fits(&working, questions, max_bytes) {
        return Ok(working);
    }
    Err(StorageError::UnprocessableEntity(
        "training_input_too_long".to_owned(),
    ))
}

pub(crate) fn normalize_rounded_probabilities(
    probs: &BTreeMap<String, f64>,
    best_key: &str,
    digits: i32,
) -> BTreeMap<String, f64> {
    let mut rounded: BTreeMap<String, f64> = probs
        .iter()
        .map(|(k, &v)| (k.clone(), round_digits(v, digits)))
        .collect();
    let other_sum: f64 = rounded
        .iter()
        .filter(|(k, _)| k.as_str() != best_key)
        .map(|(_, &v)| v)
        .sum();
    rounded.insert(best_key.to_owned(), round_digits(1.0 - other_sum, digits));
    rounded
}

/// Computes Channel-A normalized IBIS soft-preference probabilities with water-filling cap.
pub fn compute_ibis_soft_probabilities(
    options: &[Value],
    selected_option_id: &str,
    confidence_tier: &str,
    primary_prob: Option<f64>,
) -> StorageResult<BTreeMap<String, f64>> {
    if options.len() < 2 {
        return Err(StorageError::UnprocessableEntity(
            "IBIS 方案权衡至少需要 2 个备选方案".to_owned(),
        ));
    }
    let mut option_ids = Vec::with_capacity(options.len());
    let mut unique_ids = HashSet::new();
    for opt in options {
        let oid = opt
            .get("option_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        if !unique_ids.insert(oid.clone()) {
            return Err(StorageError::UnprocessableEntity(
                "备选方案 option_id 存在重复".to_owned(),
            ));
        }
        option_ids.push(oid);
    }
    if !unique_ids.contains(selected_option_id) {
        return Err(StorageError::UnprocessableEntity(format!(
            "选定的方案 {selected_option_id:?} 不在备选列表中"
        )));
    }

    let k = options.len();
    #[allow(clippy::cast_precision_loss)]
    let inv_k = 1.0 / (k as f64);
    let alpha = if let Some(p) = primary_prob {
        if !p.is_finite() {
            return Err(StorageError::UnprocessableEntity(
                "主选概率质量 primary_prob 必须是有限数值".to_owned(),
            ));
        }
        let min_alpha = round_digits(inv_k + 0.02, 4).max(0.36);
        if !(min_alpha..=0.99).contains(&p) {
            return Err(StorageError::UnprocessableEntity(format!(
                "主选概率质量需位于 [{min_alpha}, 0.99] 区间内"
            )));
        }
        p
    } else {
        match confidence_tier {
            "close_call" => 0.52_f64.max(inv_k + 0.04),
            "slight" => 0.70,
            "clear" => 0.85,
            "decisive" => 0.95,
            other => {
                return Err(StorageError::UnprocessableEntity(format!(
                    "不支持的把握度档位：{other:?}"
                )));
            }
        }
    };

    let mut logits: BTreeMap<String, f64> = BTreeMap::new();
    for opt in options {
        let oid = opt
            .get("option_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        if oid == selected_option_id {
            continue;
        }
        let n_pro = opt
            .get("pro_count")
            .and_then(Value::as_i64)
            .unwrap_or_else(|| {
                i64::try_from(
                    opt.get("pros_summary")
                        .and_then(Value::as_array)
                        .map_or(0, Vec::len),
                )
                .unwrap_or(0)
            });
        let n_con = opt
            .get("con_count")
            .and_then(Value::as_i64)
            .unwrap_or_else(|| {
                i64::try_from(
                    opt.get("cons_summary")
                        .and_then(Value::as_array)
                        .map_or(0, Vec::len),
                )
                .unwrap_or(0)
            });
        let is_archived = i64::from(
            opt.get("archived")
                .and_then(Value::as_bool)
                .unwrap_or(false),
        );
        #[allow(clippy::cast_precision_loss)]
        let score = 0.35 * (n_pro.saturating_sub(n_con).saturating_sub(is_archived) as f64);
        logits.insert(oid, score);
    }

    let max_logit = logits.values().copied().fold(f64::NEG_INFINITY, f64::max);
    let weights: BTreeMap<String, f64> = logits
        .iter()
        .map(|(oid, &score)| (oid.clone(), (score - max_logit).exp()))
        .collect();

    let cap = alpha - 0.01;
    let mut remaining_mass = 1.0 - alpha;
    let mut assigned: BTreeMap<String, f64> = BTreeMap::new();
    let mut free_ids: Vec<String> = logits.keys().cloned().collect();

    while !free_ids.is_empty() {
        let total_weight: f64 = free_ids.iter().map(|oid| weights[oid]).sum();
        let proposals: Vec<(String, f64)> = free_ids
            .iter()
            .map(|oid| (oid.clone(), remaining_mass * (weights[oid] / total_weight)))
            .collect();
        if k < 3 {
            for (oid, val) in proposals {
                assigned.insert(oid, val);
            }
            break;
        }
        let over: Vec<String> = proposals
            .iter()
            .filter_map(|(oid, val)| (*val >= cap).then_some(oid.clone()))
            .collect();
        if over.is_empty() {
            for (oid, val) in proposals {
                assigned.insert(oid, val);
            }
            break;
        }
        for oid in &over {
            assigned.insert(oid.clone(), cap);
            remaining_mass -= cap;
        }
        free_ids.retain(|oid| !assigned.contains_key(oid));
    }

    let mut raw_probs = BTreeMap::new();
    for oid in &option_ids {
        let val = if oid == selected_option_id {
            alpha
        } else {
            assigned.get(oid).copied().unwrap_or(0.0)
        };
        raw_probs.insert(oid.clone(), val);
    }
    let result = normalize_rounded_probabilities(&raw_probs, selected_option_id, 6);
    let runner_up = result
        .iter()
        .filter(|(oid, _)| oid.as_str() != selected_option_id)
        .map(|(_, &v)| v)
        .fold(f64::NEG_INFINITY, f64::max);
    if result.get(selected_option_id).copied().unwrap_or(0.0) <= runner_up {
        return Err(StorageError::UnprocessableEntity(
            "软概率计算未能保证主选方案为唯一最大值".to_owned(),
        ));
    }
    Ok(result)
}

/// Builds sidecar `tag` soft probability map (`0.92` when overridden, `0.88` default).
pub fn build_sidecar_tag_probabilities(
    relation: &str,
    overridden: bool,
) -> StorageResult<BTreeMap<String, f64>> {
    if !VALID_RAG_RELATIONS.contains(&relation) {
        return Err(StorageError::UnprocessableEntity(format!(
            "不支持的旁路参考关系类型：{relation:?}"
        )));
    }
    let primary = if overridden { 0.92 } else { 0.88 };
    #[allow(clippy::cast_precision_loss)]
    let other = round_digits(
        (1.0 - primary) / ((SIDECAR_TAG_OPTIONS.len() - 1) as f64),
        6,
    );
    let mut probs = BTreeMap::new();
    for (name, _) in SIDECAR_TAG_OPTIONS {
        probs.insert(
            name.to_owned(),
            if name == relation { primary } else { other },
        );
    }
    Ok(normalize_rounded_probabilities(&probs, relation, 6))
}

fn extract_predicted_distribution(
    qid: &str,
    question: &Value,
    gate_prediction: &Map<String, Value>,
) -> Option<BTreeMap<String, f64>> {
    let keys = routing_question_keys(question).ok()?;
    let qtype = question.get("type").and_then(Value::as_str).unwrap_or("");

    let mut raw_entry = gate_prediction.get(qid);
    if let Some(obj) = raw_entry.and_then(Value::as_object) {
        if let Some(p) = obj.get("probabilities").filter(|v| v.is_object()) {
            raw_entry = Some(p);
        }
    }

    if let Some(pmap) = raw_entry.and_then(Value::as_object) {
        let mut mapped = BTreeMap::new();
        let mut total = 0.0f64;
        for k in &keys {
            let mut val = pmap.get(k);
            if val.is_none() && qtype == "noul" {
                let (alt_lo, alt_hi) = if k == "true" {
                    ("yes", "Yes")
                } else {
                    ("no", "No")
                };
                val = pmap.get(alt_lo).or_else(|| pmap.get(alt_hi));
            }
            if let Some(v) = val.filter(|x| !x.is_boolean()).and_then(Value::as_f64) {
                if v.is_finite() {
                    let clamped = v.max(0.0);
                    mapped.insert(k.clone(), clamped);
                    total += clamped;
                }
            }
        }
        if mapped.len() == keys.len() && total > 0.0 {
            for val in mapped.values_mut() {
                *val /= total;
            }
            return Some(mapped);
        }
    }

    match qtype {
        "noul" => {
            if qid == "rel" {
                if let Some(c) = gate_prediction
                    .get("confidence")
                    .filter(|v| !v.is_boolean())
                    .and_then(Value::as_f64)
                {
                    let conf = c.clamp(0.0, 1.0);
                    return Some(BTreeMap::from([
                        ("true".to_owned(), conf),
                        ("false".to_owned(), 1.0 - conf),
                    ]));
                }
            }
            if let Some(flag) = raw_entry.and_then(Value::as_bool) {
                let conf = gate_prediction
                    .get("confidence")
                    .or_else(|| gate_prediction.get("label_mass"))
                    .filter(|v| !v.is_boolean())
                    .and_then(Value::as_f64)
                    .unwrap_or(0.85)
                    .clamp(0.5, 1.0);
                return Some(if flag {
                    BTreeMap::from([("true".to_owned(), conf), ("false".to_owned(), 1.0 - conf)])
                } else {
                    BTreeMap::from([("false".to_owned(), conf), ("true".to_owned(), 1.0 - conf)])
                });
            }
            None
        }
        "score" => {
            let raw_score = raw_entry.or_else(|| {
                (qid == "complexity")
                    .then(|| gate_prediction.get("complexity"))
                    .flatten()
            });
            let score = raw_score
                .filter(|v| !v.is_boolean())
                .and_then(Value::as_f64)?;
            let zero_based = gate_prediction
                .get("zero_based")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            #[allow(clippy::cast_possible_truncation)]
            let raw_idx = (score.round() as i64).saturating_sub(i64::from(!zero_based));
            let max_idx = i64::try_from(keys.len().saturating_sub(1)).unwrap_or(0);
            let idx = raw_idx.clamp(0, max_idx);
            let idx_str = idx.to_string();
            #[allow(clippy::cast_precision_loss)]
            let min_mass = 1.0 / (keys.len().max(1) as f64);
            let mass = gate_prediction
                .get("label_mass")
                .or_else(|| gate_prediction.get("confidence"))
                .filter(|v| !v.is_boolean())
                .and_then(Value::as_f64)
                .unwrap_or(0.80)
                .clamp(min_mass, 1.0);
            #[allow(clippy::cast_precision_loss)]
            let other = (1.0 - mass) / ((keys.len().saturating_sub(1)).max(1) as f64);
            Some(
                keys.into_iter()
                    .map(|k| {
                        let v = if k == idx_str { mass } else { other };
                        (k, v)
                    })
                    .collect(),
            )
        }
        "choice" => {
            let predicted_key = raw_entry
                .and_then(Value::as_str)
                .filter(|s| keys.iter().any(|k| k == s))
                .or_else(|| {
                    (qid == "tag")
                        .then(|| {
                            gate_prediction
                                .get("relation")
                                .or_else(|| gate_prediction.get("predicted_relation"))
                                .and_then(Value::as_str)
                                .filter(|s| keys.iter().any(|k| k == s))
                        })
                        .flatten()
                })?;
            #[allow(clippy::cast_precision_loss)]
            let min_conf = 1.0 / (keys.len().max(1) as f64);
            let conf = gate_prediction
                .get("tag_confidence")
                .or_else(|| gate_prediction.get("confidence"))
                .filter(|v| !v.is_boolean())
                .and_then(Value::as_f64)
                .unwrap_or(0.80)
                .clamp(min_conf, 1.0);
            #[allow(clippy::cast_precision_loss)]
            let other = (1.0 - conf) / ((keys.len().saturating_sub(1)).max(1) as f64);
            Some(
                keys.into_iter()
                    .map(|k| {
                        let v = if k == predicted_key { conf } else { other };
                        (k, v)
                    })
                    .collect(),
            )
        }
        _ => None,
    }
}

/// Computes `d(p, p_hat) = 0.5 * sum |p_k - p_hat_k|` across questions (max over questions).
#[must_use]
pub fn compute_disagreement_score(
    questions: &Value,
    gold: &Value,
    gate_prediction: Option<&Value>,
) -> f64 {
    let Some(gp) = gate_prediction.and_then(Value::as_object) else {
        return DEFAULT_DISAGREEMENT_SCORE;
    };
    if gp.is_empty() || gp.get("fallback").and_then(Value::as_bool) == Some(true) {
        return DEFAULT_DISAGREEMENT_SCORE;
    }
    let (Some(qmap), Some(gmap)) = (questions.as_object(), gold.as_object()) else {
        return DEFAULT_DISAGREEMENT_SCORE;
    };
    let mut scores = Vec::new();
    for (qid, question) in qmap {
        let Some(p_map) = gmap
            .get(qid)
            .and_then(|g| g.get("probabilities"))
            .and_then(Value::as_object)
        else {
            continue;
        };
        let Some(p_hat) = extract_predicted_distribution(qid, question, gp) else {
            continue;
        };
        let l1_half = 0.5
            * p_hat
                .iter()
                .map(|(k, &ph)| {
                    let p_val = p_map.get(k).and_then(Value::as_f64).unwrap_or(0.0);
                    (p_val - ph).abs()
                })
                .sum::<f64>();
        scores.push(l1_half.clamp(0.0, 1.0));
    }
    if scores.is_empty() {
        return DEFAULT_DISAGREEMENT_SCORE;
    }
    let max_score = scores.into_iter().fold(0.0_f64, f64::max);
    round_digits(max_score, 4)
}

pub(crate) fn state_hash(state_obj: &Value) -> StorageResult<String> {
    let text = canonical_json(state_obj)?;
    Ok(sha256_hex(text.as_bytes()))
}
