//! Channel B routing dataset record builders (`wheel_noise_prune`, `wheel_diverge_escalation`,
//! `sidecar_pin`, `sidecar_dismiss`).

use pensieve_domain::sha256_hex;
use pensieve_thinking::gate_questions::{GATE_THINKING_MOVE_OPTIONS, SIDECAR_SNIPPET_MAX_CHARS};
use serde_json::{json, Map, Value};

use crate::error::{StorageError, StorageResult};
use crate::routing_builders::compact_graph_summary;
use crate::routing_validation::{
    build_agentjev_gate_question, build_agentjev_sidecar_rel_question,
    build_agentjev_sidecar_tag_question, build_sidecar_tag_probabilities, clean_text,
    compute_disagreement_score, head_chars, is_personal_eligible_node, resolve_root_issue_id,
    sanitize_generator_model, tail_chars, trim_state_for_budget, validate_body_evidence_spans,
    validate_routing_question_and_gold, MAX_PATH_UTF8_BYTES, VALID_RAG_RELATIONS,
};

struct DivergeSpec {
    canonical_mode: &'static str,
    complexity_answer: i64,
    complexity_probs: [(&'static str, f64); 5],
    thinking_move: &'static str,
}

fn find_diverge_spec(mode: &str) -> Option<DivergeSpec> {
    let high_probs = [
        ("0", 0.02),
        ("1", 0.05),
        ("2", 0.13),
        ("3", 0.32),
        ("4", 0.48),
    ];
    let mid_probs = [
        ("0", 0.03),
        ("1", 0.09),
        ("2", 0.22),
        ("3", 0.46),
        ("4", 0.20),
    ];
    match mode.trim() {
        "challenge" | "diverge_challenge" => Some(DivergeSpec {
            canonical_mode: "challenge",
            complexity_answer: 4,
            complexity_probs: high_probs,
            thinking_move: "weighing",
        }),
        "broad_explore" => Some(DivergeSpec {
            canonical_mode: "broad_explore",
            complexity_answer: 4,
            complexity_probs: high_probs,
            thinking_move: "branching",
        }),
        "drill_down" | "diverge_drill" => Some(DivergeSpec {
            canonical_mode: "drill_down",
            complexity_answer: 3,
            complexity_probs: mid_probs,
            thinking_move: "branching",
        }),
        "actionize" | "diverge_action" => Some(DivergeSpec {
            canonical_mode: "actionize",
            complexity_answer: 3,
            complexity_probs: mid_probs,
            thinking_move: "concluding",
        }),
        _ => None,
    }
}

/// Parameters for building a Channel B-1 `wheel_noise_prune` record.
#[derive(Debug, Clone)]
pub struct WheelNoisePruneRecordParams {
    pub diary_id: String,
    pub node: Value,
    pub raw_body: String,
    pub body_retained: bool,
    pub graph: Option<Value>,
    pub graph_summary: Option<String>,
    pub revision_id: Option<String>,
    pub ckpt_id: Option<String>,
    pub gate_prediction: Option<Value>,
    pub evidence: Option<Vec<Value>>,
    pub generator_model: Option<String>,
    pub issue_node_id: Option<String>,
}

/// Builds a Channel B-1 `thinking_gate` (`wheel_noise_prune`) record, returning `Ok(None)` if body was not retained.
pub fn build_wheel_noise_prune_record(
    params: &WheelNoisePruneRecordParams,
) -> StorageResult<Option<Value>> {
    let clean_diary_id = clean_text(Some(&params.diary_id), 128);
    if clean_diary_id.is_empty() {
        return Err(StorageError::UnprocessableEntity(
            "diary_id 不能为空".to_owned(),
        ));
    }
    if !params.body_retained {
        return Ok(None);
    }
    if !params.node.is_object() {
        return Err(StorageError::UnprocessableEntity(
            "被删除的卡片节点不能为空".to_owned(),
        ));
    }
    if !is_personal_eligible_node(&params.node) {
        return Err(StorageError::UnprocessableEntity(
            "外部文献源节点或未确认候选节点禁止生成删废卡路由样本".to_owned(),
        ));
    }
    let origin_ok = match params.node.get("origin") {
        None | Some(Value::Null) => true,
        Some(Value::String(s)) => s == "body",
        Some(_) => false,
    };
    if !origin_ok {
        return Err(StorageError::UnprocessableEntity(
            "仅 origin == 'body' 的正文实线卡片删除可生成 should_update 负样本".to_owned(),
        ));
    }
    let node_id = clean_text(params.node.get("id").and_then(Value::as_str), 64);
    if node_id.is_empty() {
        return Err(StorageError::UnprocessableEntity(
            "节点 id 不能为空".to_owned(),
        ));
    }

    let mut ev_list = params.evidence.clone().unwrap_or_default();
    if ev_list.is_empty() {
        if let Some(ev) = params.node.get("evidence").filter(|v| v.is_object()) {
            ev_list.push(ev.clone());
        }
    }
    let validated_evidence = validate_body_evidence_spans(Some(&params.raw_body), &ev_list, true)?;
    let primary_quote = validated_evidence[0]
        .get("quote")
        .and_then(Value::as_str)
        .unwrap_or("");
    let quote_hash = sha256_hex(primary_quote.as_bytes())[..16].to_owned();

    let summary = params
        .graph_summary
        .as_deref()
        .filter(|s| !s.trim().is_empty())
        .map_or_else(
            || compact_graph_summary(params.graph.as_ref(), 12),
            |s| clean_text(Some(s), 400),
        );
    let mut state_obj = json!({
        "signal": "wheel_noise_prune",
        "body_excerpt": tail_chars(&params.raw_body, 800),
        "delta_excerpt": head_chars(primary_quote, 300),
        "pruned_card": {
            "kind": params.node.get("kind").and_then(Value::as_str).unwrap_or("fact"),
            "label": clean_text(params.node.get("label").and_then(Value::as_str), 120),
        },
        "graph_summary": summary,
    });
    let questions = json!({
        "should_update": build_agentjev_gate_question("should_update")?,
    });
    let gold = json!({
        "should_update": {
            "answer": false,
            "probabilities": { "false": 0.90, "true": 0.10 },
        }
    });
    state_obj = trim_state_for_budget(&state_obj, &questions, MAX_PATH_UTF8_BYTES)?;
    let dedup_key = format!("prune:{clean_diary_id}:{quote_hash}");
    validate_routing_question_and_gold(&questions, &gold, &dedup_key)?;
    let disagreement =
        compute_disagreement_score(&questions, &gold, params.gate_prediction.as_ref());

    let node_label = clean_text(params.node.get("label").and_then(Value::as_str), 60);
    let title_label = if node_label.is_empty() {
        head_chars(primary_quote, 40)
    } else {
        node_label
    };
    let clean_model = sanitize_generator_model(params.generator_model.as_deref());
    let resolved_parent_id = clean_text(params.node.get("parent_id").and_then(Value::as_str), 64);
    let explicit_issue = clean_text(params.issue_node_id.as_deref(), 64);
    let resolved_issue_id = if explicit_issue.is_empty() {
        resolve_root_issue_id(params.graph.as_ref(), &params.node)
    } else {
        Some(explicit_issue)
    };

    let mut context_meta = Map::new();
    context_meta.insert("quote_hash".to_owned(), Value::String(quote_hash));
    context_meta.insert(
        "quote_preview".to_owned(),
        Value::String(head_chars(primary_quote, 80)),
    );
    if !resolved_parent_id.is_empty() {
        context_meta.insert(
            "parent_node_id".to_owned(),
            Value::String(resolved_parent_id),
        );
    }
    if let Some(iid) = resolved_issue_id {
        context_meta.insert("issue_node_id".to_owned(), Value::String(iid));
    }

    let rev = clean_text(params.revision_id.as_deref(), 128);
    let ckpt = clean_text(params.ckpt_id.as_deref(), 64);

    Ok(Some(json!({
        "diary_id": clean_diary_id,
        "revision_id": if rev.is_empty() { Value::Null } else { Value::String(rev) },
        "ckpt_id": if ckpt.is_empty() { Value::Null } else { Value::String(ckpt) },
        "group_id": format!("diary-{clean_diary_id}"),
        "dedup_key": dedup_key,
        "workflow": "thinking_gate",
        "signal_kind": "wheel_noise_prune",
        "title": head_chars(&format!("删废卡纠偏：{title_label}"), 120),
        "source_node_ids": [node_id],
        "evidence": validated_evidence,
        "state": state_obj,
        "questions": questions,
        "gold": gold,
        "gate_prediction": params.gate_prediction,
        "generator_model": clean_model,
        "context_meta": Value::Object(context_meta),
        "disagreement_score": disagreement,
    })))
}

/// Parameters for building a Channel B-2 `wheel_diverge_escalation` record.
#[derive(Debug, Clone)]
pub struct WheelDivergeEscalationRecordParams {
    pub diary_id: String,
    pub node: Value,
    pub diverge_mode: String,
    pub raw_body: String,
    pub graph: Option<Value>,
    pub graph_summary: Option<String>,
    pub gate_complexity: Option<i64>,
    pub revision_id: Option<String>,
    pub ckpt_id: Option<String>,
    pub gate_prediction: Option<Value>,
    pub evidence: Option<Vec<Value>>,
    pub generator_model: Option<String>,
}

/// Builds a Channel B-2 `thinking_gate` (`wheel_diverge_escalation`) record, returning `Ok(None)`
/// if the gateway already judged high complexity (`> 3`).
pub fn build_wheel_diverge_escalation_record(
    params: &WheelDivergeEscalationRecordParams,
) -> StorageResult<Option<Value>> {
    let clean_diary_id = clean_text(Some(&params.diary_id), 128);
    if clean_diary_id.is_empty() {
        return Err(StorageError::UnprocessableEntity(
            "diary_id 不能为空".to_owned(),
        ));
    }
    if !params.node.is_object() {
        return Err(StorageError::UnprocessableEntity(
            "目标节点不能为空".to_owned(),
        ));
    }
    if !is_personal_eligible_node(&params.node) {
        return Err(StorageError::UnprocessableEntity(
            "外部文献源节点或未确认候选节点禁止生成发散升级路由样本".to_owned(),
        ));
    }
    let node_id = clean_text(params.node.get("id").and_then(Value::as_str), 64);
    if node_id.is_empty() {
        return Err(StorageError::UnprocessableEntity(
            "目标节点 id 不能为空".to_owned(),
        ));
    }
    let Some(spec) = find_diverge_spec(&params.diverge_mode) else {
        return Err(StorageError::UnprocessableEntity(format!(
            "不支持的轮盘发散模式：{:?}",
            params.diverge_mode
        )));
    };

    let effective_complexity = params.gate_complexity.or_else(|| {
        params
            .gate_prediction
            .as_ref()
            .and_then(|gp| gp.get("complexity"))
            .filter(|v| !v.is_boolean())
            .and_then(Value::as_f64)
            .map(|n| {
                #[allow(clippy::cast_possible_truncation)]
                let r = n.round() as i64;
                r
            })
    });
    if effective_complexity.is_some_and(|c| c > 3) {
        return Ok(None);
    }

    let mut ev_list = params.evidence.clone().unwrap_or_default();
    if ev_list.is_empty() {
        if let Some(ev) = params.node.get("evidence").filter(|v| v.is_object()) {
            if matches!(
                ev.get("source_type").and_then(Value::as_str),
                None | Some("diary_body")
            ) {
                ev_list.push(ev.clone());
            }
        }
    }
    let validated_evidence = if ev_list.is_empty() {
        Vec::new()
    } else {
        let body_opt = (!params.raw_body.is_empty()).then_some(params.raw_body.as_str());
        validate_body_evidence_spans(body_opt, &ev_list, false)?
    };

    let mut move_probs = Map::new();
    for (name, _) in GATE_THINKING_MOVE_OPTIONS {
        move_probs.insert(
            name.to_owned(),
            json!(if name == spec.thinking_move {
                0.82
            } else {
                0.06
            }),
        );
    }
    let mut comp_probs = Map::new();
    for (k, v) in spec.complexity_probs {
        comp_probs.insert(k.to_owned(), json!(v));
    }

    let summary = params
        .graph_summary
        .as_deref()
        .filter(|s| !s.trim().is_empty())
        .map_or_else(
            || compact_graph_summary(params.graph.as_ref(), 12),
            |s| clean_text(Some(s), 400),
        );
    let node_label = clean_text(params.node.get("label").and_then(Value::as_str), 120);
    let body_excerpt = if params.raw_body.is_empty() {
        node_label.clone()
    } else {
        tail_chars(&params.raw_body, 800)
    };
    let mut state_obj = json!({
        "signal": "wheel_diverge_escalation",
        "body_excerpt": body_excerpt,
        "target_node": {
            "id": node_id,
            "kind": params.node.get("kind").and_then(Value::as_str).unwrap_or("issue"),
            "label": node_label,
        },
        "graph_summary": summary,
    });
    let questions = json!({
        "complexity": build_agentjev_gate_question("complexity")?,
        "thinking_move": build_agentjev_gate_question("thinking_move")?,
    });
    let gold = json!({
        "complexity": {
            "answer": spec.complexity_answer,
            "probabilities": Value::Object(comp_probs),
        },
        "thinking_move": {
            "answer": spec.thinking_move,
            "probabilities": Value::Object(move_probs),
        },
    });
    state_obj = trim_state_for_budget(&state_obj, &questions, MAX_PATH_UTF8_BYTES)?;
    let dedup_key = format!("esc:{clean_diary_id}:{node_id}:{}", spec.canonical_mode);
    validate_routing_question_and_gold(&questions, &gold, &dedup_key)?;
    let disagreement =
        compute_disagreement_score(&questions, &gold, params.gate_prediction.as_ref());

    let title_tail = if node_label.is_empty() {
        node_id.as_str()
    } else {
        node_label.as_str()
    };
    let parent_id = clean_text(params.node.get("parent_id").and_then(Value::as_str), 64);
    let rev = clean_text(params.revision_id.as_deref(), 128);
    let ckpt = clean_text(params.ckpt_id.as_deref(), 64);

    Ok(Some(json!({
        "diary_id": clean_diary_id,
        "revision_id": if rev.is_empty() { Value::Null } else { Value::String(rev) },
        "ckpt_id": if ckpt.is_empty() { Value::Null } else { Value::String(ckpt) },
        "group_id": format!("diary-{clean_diary_id}"),
        "dedup_key": dedup_key,
        "workflow": "thinking_gate",
        "signal_kind": "wheel_diverge_escalation",
        "title": head_chars(&format!("深挖升级（{}）：{title_tail}", spec.canonical_mode), 120),
        "source_node_ids": [node_id],
        "evidence": validated_evidence,
        "state": state_obj,
        "questions": questions,
        "gold": gold,
        "gate_prediction": params.gate_prediction,
        "generator_model": sanitize_generator_model(params.generator_model.as_deref()),
        "context_meta": {
            "issue_node_id": resolve_root_issue_id(params.graph.as_ref(), &params.node),
            "parent_node_id": if parent_id.is_empty() { Value::Null } else { Value::String(parent_id) },
        },
        "disagreement_score": disagreement,
    })))
}

/// Parameters for building Channel B-3 `sidecar_pin` records (both `sidecar_rag` and `thinking_gate`).
#[derive(Debug, Clone)]
pub struct SidecarPinRecordParams {
    pub diary_id: String,
    pub node_id: String,
    pub ref_id: String,
    pub ref_title: String,
    pub ref_snippet: String,
    pub relation: String,
    pub predicted_relation: Option<String>,
    pub relation_overridden: bool,
    pub query: String,
    pub raw_body: String,
    pub target_node: Option<Value>,
    pub graph: Option<Value>,
    pub graph_summary: Option<String>,
    pub revision_id: Option<String>,
    pub ckpt_id: Option<String>,
    pub gate_prediction: Option<Value>,
    pub evidence: Option<Vec<Value>>,
}

/// Builds both `sidecar_rag (rel+tag)` and `thinking_gate (need_rag)` records for `sidecar_pin`.
pub fn build_sidecar_pin_records(params: &SidecarPinRecordParams) -> StorageResult<Vec<Value>> {
    let clean_diary_id = clean_text(Some(&params.diary_id), 128);
    let clean_node_id = {
        let s = clean_text(Some(&params.node_id), 64);
        if s.is_empty() {
            "canvas".to_owned()
        } else {
            s
        }
    };
    let clean_ref_id = clean_text(Some(&params.ref_id), 128);
    let mut clean_title = clean_text(Some(&params.ref_title), 160);
    let clean_snippet = clean_text(Some(&params.ref_snippet), 400);
    if clean_diary_id.is_empty() || clean_ref_id.is_empty() {
        return Err(StorageError::UnprocessableEntity(
            "diary_id 与 ref_id 不能为空".to_owned(),
        ));
    }
    if clean_title.is_empty() && clean_snippet.is_empty() {
        return Err(StorageError::UnprocessableEntity(
            "旁路参考标题与摘要不能同时为空".to_owned(),
        ));
    }
    if clean_title.is_empty() {
        clean_title = head_chars(&clean_snippet, 40);
    }
    if let Some(ref tn) = params.target_node {
        if !is_personal_eligible_node(tn) {
            return Err(StorageError::UnprocessableEntity(
                "外部文献源节点或未确认候选节点禁止生成旁路引入样本".to_owned(),
            ));
        }
    }

    if let Some(pred) = params.predicted_relation.as_deref() {
        if !VALID_RAG_RELATIONS.contains(&pred) {
            return Err(StorageError::UnprocessableEntity(format!(
                "不支持的预测关系类型：{pred:?}"
            )));
        }
    }
    let is_overridden = params.relation_overridden
        || params
            .predicted_relation
            .as_deref()
            .is_some_and(|pred| VALID_RAG_RELATIONS.contains(&pred) && pred != params.relation);
    let raw_query = if params.query.is_empty() {
        params.raw_body.as_str()
    } else {
        params.query.as_str()
    };
    let effective_query = clean_text(Some(raw_query), 600);
    if effective_query.is_empty() {
        return Err(StorageError::UnprocessableEntity(
            "旁路参考采样需要非空的思考上下文 query 或正文内容".to_owned(),
        ));
    }

    let validated_evidence = match params.evidence.as_deref() {
        Some(ev) if !ev.is_empty() => {
            let body_opt = (!params.raw_body.is_empty()).then_some(params.raw_body.as_str());
            validate_body_evidence_spans(body_opt, ev, false)?
        }
        _ => Vec::new(),
    };
    let summary = params
        .graph_summary
        .as_deref()
        .filter(|s| !s.trim().is_empty())
        .map_or_else(
            || compact_graph_summary(params.graph.as_ref(), 12),
            |s| clean_text(Some(s), 400),
        );

    let rev = clean_text(params.revision_id.as_deref(), 128);
    let ckpt = clean_text(params.ckpt_id.as_deref(), 64);
    let rev_val = if rev.is_empty() {
        Value::Null
    } else {
        Value::String(rev)
    };
    let ckpt_val = if ckpt.is_empty() {
        Value::Null
    } else {
        Value::String(ckpt)
    };

    // 1) sidecar_rag: rel + tag
    let mut rag_state = json!({
        "query": tail_chars(&effective_query, 600),
        "candidate": {
            "ref_id": clean_ref_id,
            "title": clean_title,
            "snippet": head_chars(&clean_snippet, SIDECAR_SNIPPET_MAX_CHARS),
        },
    });
    let rag_questions = json!({
        "rel": build_agentjev_sidecar_rel_question(&clean_title, &clean_snippet),
        "tag": build_agentjev_sidecar_tag_question(&clean_title),
    });
    let tag_probs = build_sidecar_tag_probabilities(&params.relation, is_overridden)?;
    let rag_gold = json!({
        "rel": {
            "answer": true,
            "probabilities": { "false": 0.05, "true": 0.95 },
        },
        "tag": {
            "answer": params.relation,
            "probabilities": tag_probs,
        },
    });
    rag_state = trim_state_for_budget(&rag_state, &rag_questions, MAX_PATH_UTF8_BYTES)?;
    let rag_dedup = format!("pin:{clean_diary_id}:{clean_node_id}:{clean_ref_id}");
    validate_routing_question_and_gold(&rag_questions, &rag_gold, &rag_dedup)?;

    let mut rag_pred = params
        .gate_prediction
        .as_ref()
        .filter(|v| v.is_object())
        .cloned();
    if let Some(ref pred_rel) = params.predicted_relation {
        let should_attach = match rag_pred.as_ref().and_then(Value::as_object) {
            None => true,
            Some(m) => !m.contains_key("relation") && !m.contains_key("tag"),
        };
        if should_attach {
            let mut m = rag_pred
                .as_ref()
                .and_then(Value::as_object)
                .cloned()
                .unwrap_or_default();
            m.insert(
                "predicted_relation".to_owned(),
                Value::String(pred_rel.clone()),
            );
            rag_pred = Some(Value::Object(m));
        }
    }
    let rag_disagreement = compute_disagreement_score(&rag_questions, &rag_gold, rag_pred.as_ref());

    let rag_record = json!({
        "diary_id": clean_diary_id,
        "revision_id": rev_val,
        "ckpt_id": ckpt_val,
        "group_id": format!("diary-{clean_diary_id}"),
        "dedup_key": rag_dedup,
        "workflow": "sidecar_rag",
        "signal_kind": "sidecar_pin",
        "title": head_chars(&format!("引入旁路参考（{}）：{clean_title}", params.relation), 120),
        "source_node_ids": [clean_node_id],
        "evidence": validated_evidence,
        "state": rag_state,
        "questions": rag_questions,
        "gold": rag_gold,
        "gate_prediction": rag_pred,
        "disagreement_score": rag_disagreement,
    });

    // 2) thinking_gate: need_rag
    let body_src = if params.raw_body.is_empty() {
        effective_query.as_str()
    } else {
        params.raw_body.as_str()
    };
    let mut gate_state = json!({
        "signal": "sidecar_pin",
        "body_excerpt": tail_chars(body_src, 800),
        "delta_excerpt": tail_chars(&effective_query, 300),
        "graph_summary": summary,
    });
    let gate_questions = json!({
        "need_rag": build_agentjev_gate_question("need_rag")?,
    });
    let gate_gold = json!({
        "need_rag": {
            "answer": true,
            "probabilities": { "false": 0.06, "true": 0.94 },
        }
    });
    gate_state = trim_state_for_budget(&gate_state, &gate_questions, MAX_PATH_UTF8_BYTES)?;
    let gate_dedup = format!("pin:{clean_diary_id}:{clean_node_id}:{clean_ref_id}:need_rag");
    validate_routing_question_and_gold(&gate_questions, &gate_gold, &gate_dedup)?;
    let gate_disagreement =
        compute_disagreement_score(&gate_questions, &gate_gold, params.gate_prediction.as_ref());

    let gate_record = json!({
        "diary_id": clean_diary_id,
        "revision_id": rev_val,
        "ckpt_id": ckpt_val,
        "group_id": format!("diary-{clean_diary_id}"),
        "dedup_key": gate_dedup,
        "workflow": "thinking_gate",
        "signal_kind": "sidecar_pin",
        "title": head_chars(&format!("确认需要历史参考：{clean_title}"), 120),
        "source_node_ids": [clean_node_id],
        "evidence": validated_evidence,
        "state": gate_state,
        "questions": gate_questions,
        "gold": gate_gold,
        "gate_prediction": params.gate_prediction,
        "disagreement_score": gate_disagreement,
    });

    Ok(vec![rag_record, gate_record])
}

/// Parameters for building a Channel B-4 `sidecar_dismiss` record.
#[derive(Debug, Clone)]
pub struct SidecarDismissRecordParams {
    pub diary_id: String,
    pub node_id: String,
    pub ref_id: String,
    pub ref_title: String,
    pub ref_snippet: String,
    pub query: String,
    pub raw_body: String,
    pub target_node: Option<Value>,
    pub revision_id: Option<String>,
    pub ckpt_id: Option<String>,
    pub gate_prediction: Option<Value>,
    pub evidence: Option<Vec<Value>>,
}

/// Builds a Channel B-4 `sidecar_rag` (`sidecar_dismiss`) hard-negative record (`rel = false`).
pub fn build_sidecar_dismiss_record(params: &SidecarDismissRecordParams) -> StorageResult<Value> {
    let clean_diary_id = clean_text(Some(&params.diary_id), 128);
    let clean_node_id = {
        let s = clean_text(Some(&params.node_id), 64);
        if s.is_empty() {
            "canvas".to_owned()
        } else {
            s
        }
    };
    let clean_ref_id = clean_text(Some(&params.ref_id), 128);
    let mut clean_title = clean_text(Some(&params.ref_title), 160);
    let clean_snippet = clean_text(Some(&params.ref_snippet), 400);
    if clean_diary_id.is_empty() || clean_ref_id.is_empty() {
        return Err(StorageError::UnprocessableEntity(
            "diary_id 与 ref_id 不能为空".to_owned(),
        ));
    }
    if clean_title.is_empty() && clean_snippet.is_empty() {
        return Err(StorageError::UnprocessableEntity(
            "旁路参考标题与摘要不能同时为空".to_owned(),
        ));
    }
    if clean_title.is_empty() {
        clean_title = head_chars(&clean_snippet, 40);
    }
    if let Some(ref tn) = params.target_node {
        if !is_personal_eligible_node(tn) {
            return Err(StorageError::UnprocessableEntity(
                "外部文献源节点或未确认候选节点禁止生成旁路忽略样本".to_owned(),
            ));
        }
    }

    let raw_query = if params.query.is_empty() {
        params.raw_body.as_str()
    } else {
        params.query.as_str()
    };
    let effective_query = clean_text(Some(raw_query), 600);
    if effective_query.is_empty() {
        return Err(StorageError::UnprocessableEntity(
            "旁路忽略采样需要非空的思考上下文 query 或正文内容".to_owned(),
        ));
    }

    let validated_evidence = match params.evidence.as_deref() {
        Some(ev) if !ev.is_empty() => {
            let body_opt = (!params.raw_body.is_empty()).then_some(params.raw_body.as_str());
            validate_body_evidence_spans(body_opt, ev, false)?
        }
        _ => Vec::new(),
    };

    let mut rag_state = json!({
        "query": tail_chars(&effective_query, 600),
        "candidate": {
            "ref_id": clean_ref_id,
            "title": clean_title,
            "snippet": head_chars(&clean_snippet, SIDECAR_SNIPPET_MAX_CHARS),
        },
    });
    let rag_questions = json!({
        "rel": build_agentjev_sidecar_rel_question(&clean_title, &clean_snippet),
    });
    let rag_gold = json!({
        "rel": {
            "answer": false,
            "probabilities": { "false": 0.92, "true": 0.08 },
        }
    });
    rag_state = trim_state_for_budget(&rag_state, &rag_questions, MAX_PATH_UTF8_BYTES)?;
    let dedup_key = format!("dismiss:{clean_diary_id}:{clean_node_id}:{clean_ref_id}");
    validate_routing_question_and_gold(&rag_questions, &rag_gold, &dedup_key)?;
    let disagreement =
        compute_disagreement_score(&rag_questions, &rag_gold, params.gate_prediction.as_ref());

    let rev = clean_text(params.revision_id.as_deref(), 128);
    let ckpt = clean_text(params.ckpt_id.as_deref(), 64);

    Ok(json!({
        "diary_id": clean_diary_id,
        "revision_id": if rev.is_empty() { Value::Null } else { Value::String(rev) },
        "ckpt_id": if ckpt.is_empty() { Value::Null } else { Value::String(ckpt) },
        "group_id": format!("diary-{clean_diary_id}"),
        "dedup_key": dedup_key,
        "workflow": "sidecar_rag",
        "signal_kind": "sidecar_dismiss",
        "title": head_chars(&format!("忽略无关旁路参考：{clean_title}"), 120),
        "source_node_ids": [clean_node_id],
        "evidence": validated_evidence,
        "state": rag_state,
        "questions": rag_questions,
        "gold": rag_gold,
        "gate_prediction": params.gate_prediction,
        "disagreement_score": disagreement,
    }))
}
