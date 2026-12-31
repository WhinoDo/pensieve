//! Generator model attribution and 0.6B IBIS option-weighing mirror prediction helpers
//! (`:30001 /v1/decisions` live probe + deterministic mock prior).

use std::collections::{BTreeMap, HashMap};
use std::sync::Arc;
use std::time::Duration;

use pensieve_llm::{build_graph_choice_request, parse_choice_probabilities, GateOutcome};
use pensieve_storage::{
    compute_disagreement_score, sanitize_generator_model, GRAPH_CHOICE_QUESTION_ID,
};
use serde_json::{json, Map, Value};
use tokio_util::sync::CancellationToken;

use crate::state::{ServerState, ThinkingRuntime};

fn round_4(val: f64) -> f64 {
    (val * 10_000.0).round() / 10_000.0
}

fn round_6(val: f64) -> f64 {
    (val * 1_000_000.0).round() / 1_000_000.0
}

pub(crate) async fn resolve_generator_model(
    state: &Arc<ServerState>,
    thinking: &ThinkingRuntime,
    explicit_model: Option<&str>,
    ckpt_id: Option<&str>,
) -> Option<String> {
    if let Some(clean) = sanitize_generator_model(explicit_model) {
        return Some(clean);
    }
    if let Some(cid) = ckpt_id.map(str::trim).filter(|s| !s.is_empty()) {
        let storage = Arc::clone(&state.storage);
        let cid_owned = cid.to_owned();
        if let Ok(Ok(Some(ckpt))) =
            tokio::task::spawn_blocking(move || storage.get_checkpoint(&cid_owned)).await
        {
            if let Some(m) = ckpt
                .pointer("/metrics/generator_model")
                .and_then(Value::as_str)
            {
                if let Some(clean) = sanitize_generator_model(Some(m)) {
                    return Some(clean);
                }
            }
        }
    }
    if let Some(ref client) = thinking.stream_client {
        if let Some(clean) = sanitize_generator_model(Some(client.model())) {
            return Some(clean);
        }
    }
    if thinking.mock_mode {
        return Some("mock".to_owned());
    }
    None
}

fn ordered_graph_choice_option_keys(rec: &Value) -> Vec<String> {
    let mut keys = Vec::new();
    if let Some(opts) = rec.pointer("/state/options").and_then(Value::as_array) {
        for item in opts {
            if let Some(oid) = item.get("option_id").and_then(Value::as_str) {
                if !oid.is_empty() && !keys.iter().any(|k| k == oid) {
                    keys.push(oid.to_owned());
                }
            }
        }
    }
    if let Some(criteria) = rec
        .pointer(&format!("/questions/{GRAPH_CHOICE_QUESTION_ID}/criteria"))
        .and_then(Value::as_object)
    {
        for k in criteria.keys() {
            if !keys.iter().any(|existing| existing == k) {
                keys.push(k.clone());
            }
        }
    }
    keys
}

fn extract_decision_entry_for_qid<'a>(data: &'a Value, qid: &str) -> Option<&'a Value> {
    let container = data
        .get("answers")
        .or_else(|| data.get("decisions"))
        .or_else(|| data.get("results"))
        .or_else(|| data.get("outputs"))?;
    if let Some(obj) = container.as_object() {
        return obj.get(qid);
    }
    if let Some(arr) = container.as_array() {
        for item in arr {
            if let Some(obj) = item.as_object() {
                if obj.get("id").and_then(Value::as_str) == Some(qid)
                    || obj.get("name").and_then(Value::as_str) == Some(qid)
                {
                    return Some(item);
                }
            }
        }
        return arr.first();
    }
    None
}

fn predict_mock_graph_choice(
    state_obj: &Value,
    option_keys: &[String],
) -> Option<(String, f64, BTreeMap<String, f64>, f64)> {
    if option_keys.len() < 2 {
        return None;
    }
    let mut opts_meta: HashMap<&str, &Value> = HashMap::new();
    if let Some(arr) = state_obj.get("options").and_then(Value::as_array) {
        for item in arr {
            if let Some(oid) = item.get("option_id").and_then(Value::as_str) {
                opts_meta.insert(oid, item);
            }
        }
    }
    let mut logits: Vec<(String, f64)> = Vec::with_capacity(option_keys.len());
    let mut max_l = f64::NEG_INFINITY;
    for (idx, oid) in option_keys.iter().enumerate() {
        let meta = opts_meta.get(oid.as_str()).copied();
        let pros = meta
            .and_then(|m| m.get("pros_summary"))
            .and_then(Value::as_array)
            .map_or(0usize, Vec::len);
        let cons = meta
            .and_then(|m| m.get("cons_summary"))
            .and_then(Value::as_array)
            .map_or(0usize, Vec::len);
        #[allow(clippy::cast_precision_loss)]
        let bias = if idx == 0 { 0.34 } else { -0.06 * (idx as f64) };
        #[allow(clippy::cast_precision_loss)]
        let logit = 0.42 * (pros as f64 - cons as f64) + bias;
        max_l = max_l.max(logit);
        logits.push((oid.clone(), logit));
    }
    let exps: Vec<(String, f64)> = logits
        .into_iter()
        .map(|(k, l)| (k, (l - max_l).exp()))
        .collect();
    let total: f64 = exps.iter().map(|(_, e)| *e).sum();
    let denom = if total > 0.0 { total } else { 1.0 };
    let mut probs = BTreeMap::new();
    let mut best_oid = option_keys[0].clone();
    let mut best_prob = f64::NEG_INFINITY;
    for (k, e) in exps {
        let p = round_6(e / denom);
        if p > best_prob {
            best_prob = p;
            best_oid.clone_from(&k);
        }
        probs.insert(k, p);
    }
    Some((best_oid, round_4(best_prob), probs, 4.2))
}

pub(crate) async fn resolve_ibis_mirror_prediction(
    thinking: &ThinkingRuntime,
    rec: &mut Value,
    client_gate_prediction: Option<&Value>,
) -> Value {
    let gold_entry = rec
        .pointer(&format!("/gold/{GRAPH_CHOICE_QUESTION_ID}"))
        .cloned()
        .unwrap_or_else(|| json!({}));
    let selected_ans = gold_entry
        .get("answer")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    let selected_prob = gold_entry
        .pointer(&format!("/probabilities/{selected_ans}"))
        .and_then(Value::as_f64)
        .map(round_4);
    let option_keys = ordered_graph_choice_option_keys(rec);

    // 1) Reuse non-fallback client-provided probability distribution if present.
    if let Some(cgp) = client_gate_prediction.and_then(Value::as_object) {
        if cgp.get("fallback").and_then(Value::as_bool) != Some(true) {
            if let Some(raw_entry) = cgp.get(GRAPH_CHOICE_QUESTION_ID) {
                let raw_probs = raw_entry
                    .get("probabilities")
                    .and_then(Value::as_object)
                    .or_else(|| raw_entry.as_object());
                if let Some(pmap) = raw_probs {
                    if !option_keys.is_empty() {
                        let mut valid: BTreeMap<String, f64> = BTreeMap::new();
                        let mut total = 0.0f64;
                        for k in &option_keys {
                            if let Some(v) = pmap
                                .get(k)
                                .filter(|x| !x.is_boolean())
                                .and_then(Value::as_f64)
                            {
                                if v.is_finite() && v >= 0.0 {
                                    valid.insert(k.clone(), v);
                                    total += v;
                                }
                            }
                        }
                        if valid.len() == option_keys.len() && total > 0.0 {
                            let mut norm = BTreeMap::new();
                            let mut pred_oid = option_keys[0].clone();
                            let mut best_p = f64::NEG_INFINITY;
                            for k in &option_keys {
                                let p = valid[k] / total;
                                if p > best_p {
                                    best_p = p;
                                    pred_oid.clone_from(k);
                                }
                                norm.insert(k.clone(), round_4(p));
                            }
                            let disagreement = rec
                                .get("disagreement_score")
                                .and_then(Value::as_f64)
                                .unwrap_or(0.5);
                            return json!({
                                "available": true,
                                "source": "client_provided",
                                "question_id": GRAPH_CHOICE_QUESTION_ID,
                                "predicted_option_id": pred_oid,
                                "predicted_prob": round_4(best_p),
                                "selected_option_id": (!selected_ans.is_empty()).then_some(selected_ans.as_str()),
                                "selected_prob": selected_prob,
                                "probabilities": norm,
                                "aligned": pred_oid == selected_ans,
                                "disagreement_score": disagreement,
                                "gate_ms": Value::Null,
                            });
                        }
                    }
                }
            }
        }
    }

    struct ProbedMirror {
        pred_oid: String,
        pred_prob: f64,
        probs_map: BTreeMap<String, f64>,
        gate_ms: f64,
        source: &'static str,
    }

    // 2) Probe local `:30001 /v1/decisions` or deterministic mock prior.
    let probed: Option<ProbedMirror> = if thinking.mock_mode {
        let state_obj = rec.get("state").cloned().unwrap_or_else(|| json!({}));
        predict_mock_graph_choice(&state_obj, &option_keys).map(
            |(pred_oid, pred_prob, probs_map, gate_ms)| ProbedMirror {
                pred_oid,
                pred_prob,
                probs_map,
                gate_ms,
                source: "mock",
            },
        )
    } else if let Some(ref gate_client) = thinking.gate_client {
        let state_obj = rec.get("state").cloned().unwrap_or_else(|| json!({}));
        let qspec = rec
            .pointer(&format!("/questions/{GRAPH_CHOICE_QUESTION_ID}"))
            .cloned()
            .unwrap_or_else(|| json!({}));
        let instructions = qspec
            .get("instructions")
            .and_then(Value::as_str)
            .unwrap_or("");
        let criteria = qspec
            .get("criteria")
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_default();
        let options_vec: Vec<(String, String)> = option_keys
            .iter()
            .filter_map(|k| {
                criteria
                    .get(k)
                    .and_then(Value::as_str)
                    .map(|desc| (k.clone(), desc.to_owned()))
            })
            .collect();
        if let Ok(gate_req) = build_graph_choice_request(
            gate_client.model(),
            &state_obj,
            GRAPH_CHOICE_QUESTION_ID,
            instructions,
            &options_vec,
        ) {
            let cancel = CancellationToken::new();
            let outcome = tokio::time::timeout(
                Duration::from_millis(1500),
                gate_client.evaluate_request(&gate_req, &cancel),
            )
            .await;
            if let Ok(Ok(GateOutcome::Decisions { data, gate_ms })) = outcome {
                if let Some(entry) = extract_decision_entry_for_qid(&data, GRAPH_CHOICE_QUESTION_ID)
                {
                    if let Some(norm) = parse_choice_probabilities(entry, &option_keys) {
                        let mut pred_oid = option_keys[0].clone();
                        let mut best_p = f64::NEG_INFINITY;
                        let mut rounded = BTreeMap::new();
                        for k in &option_keys {
                            let p = norm.get(k).copied().unwrap_or(0.0);
                            if p > best_p {
                                best_p = p;
                                pred_oid.clone_from(k);
                            }
                            rounded.insert(k.clone(), round_6(p));
                        }
                        Some(ProbedMirror {
                            pred_oid,
                            pred_prob: round_4(best_p),
                            probs_map: rounded,
                            gate_ms: (gate_ms * 100.0).round() / 100.0,
                            source: "sglang_decisions",
                        })
                    } else {
                        None
                    }
                } else {
                    None
                }
            } else {
                None
            }
        } else {
            None
        }
    } else {
        None
    };

    if let Some(ProbedMirror {
        pred_oid,
        pred_prob,
        probs_map,
        gate_ms,
        source,
    }) = probed
    {
        let mut merged_gp: Map<String, Value> = client_gate_prediction
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_default();
        merged_gp.insert(
            GRAPH_CHOICE_QUESTION_ID.to_owned(),
            json!({ "probabilities": probs_map }),
        );
        merged_gp.insert("choice_source".to_owned(), Value::String(source.to_owned()));
        merged_gp.insert("choice_gate_ms".to_owned(), json!(gate_ms));
        merged_gp.insert("fallback".to_owned(), Value::Bool(false));
        let merged_gp_val = Value::Object(merged_gp);

        let new_disagreement = compute_disagreement_score(
            rec.get("questions").unwrap_or(&json!({})),
            rec.get("gold").unwrap_or(&json!({})),
            Some(&merged_gp_val),
        );
        if let Some(obj) = rec.as_object_mut() {
            obj.insert("gate_prediction".to_owned(), merged_gp_val);
            obj.insert("disagreement_score".to_owned(), json!(new_disagreement));
        }

        let display_probs: BTreeMap<String, f64> = option_keys
            .iter()
            .map(|k| (k.clone(), round_4(probs_map.get(k).copied().unwrap_or(0.0))))
            .collect();
        return json!({
            "available": true,
            "source": source,
            "question_id": GRAPH_CHOICE_QUESTION_ID,
            "predicted_option_id": pred_oid,
            "predicted_prob": pred_prob,
            "selected_option_id": (!selected_ans.is_empty()).then_some(selected_ans.as_str()),
            "selected_prob": selected_prob,
            "probabilities": display_probs,
            "aligned": pred_oid == selected_ans,
            "disagreement_score": new_disagreement,
            "gate_ms": gate_ms,
        });
    }

    let disagreement = rec
        .get("disagreement_score")
        .and_then(Value::as_f64)
        .unwrap_or(0.5);
    json!({
        "available": false,
        "source": "unavailable",
        "question_id": GRAPH_CHOICE_QUESTION_ID,
        "predicted_option_id": Value::Null,
        "predicted_prob": Value::Null,
        "selected_option_id": (!selected_ans.is_empty()).then_some(selected_ans.as_str()),
        "selected_prob": selected_prob,
        "probabilities": {},
        "aligned": Value::Null,
        "disagreement_score": disagreement,
        "gate_ms": Value::Null,
    })
}
