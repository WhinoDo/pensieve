//! Companion checkpoint capture hooks (`pin-reference`, `rollback`) for `thinking_routing_cases`.

use std::collections::{HashMap, HashSet};

use serde_json::{json, Value};

use crate::error::StorageResult;
use crate::pool::StorageEngine;
use crate::routing_builders::{
    build_ibis_option_weighing_record, build_sidecar_pin_records, IbisWeighingRecordParams,
    SidecarPinRecordParams,
};
use crate::routing_validation::{clean_text, is_personal_eligible_node};

impl StorageEngine {
    /// Companion hook invoked by `POST /api/thinking/pin-reference` (never blocks main pin flow).
    pub fn capture_sidecar_pin_from_checkpoint(
        &self,
        checkpoint: &Value,
        reference: &Value,
        node_id: Option<&str>,
        predicted_relation: Option<&str>,
        gate_prediction: Option<&Value>,
    ) -> StorageResult<Vec<Value>> {
        let diary_id = checkpoint
            .get("diary_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_owned();
        let ckpt_id = checkpoint
            .get("ckpt_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned);
        let body = checkpoint
            .get("diary_body_snapshot")
            .and_then(Value::as_str)
            .unwrap_or("");
        if body.trim().is_empty() || diary_id.is_empty() {
            return Ok(Vec::new());
        }
        let graph = checkpoint
            .get("graph")
            .filter(|v| v.is_object())
            .cloned()
            .unwrap_or_else(|| json!({}));
        let nodes = graph
            .get("nodes")
            .and_then(Value::as_array)
            .map_or(&[][..], Vec::as_slice);

        let explicit_node_id = clean_text(node_id, 64);
        let mut resolved_node_id = if !explicit_node_id.is_empty() {
            explicit_node_id.clone()
        } else {
            clean_text(checkpoint.get("focus_node_id").and_then(Value::as_str), 64)
        };
        let mut target_node: Option<Value> = if !resolved_node_id.is_empty() {
            nodes
                .iter()
                .find(|n| n.get("id").and_then(Value::as_str) == Some(resolved_node_id.as_str()))
                .cloned()
        } else {
            None
        };
        if target_node.is_none() && explicit_node_id.is_empty() {
            for n in nodes.iter().rev() {
                if is_personal_eligible_node(n) {
                    resolved_node_id = n
                        .get("id")
                        .and_then(Value::as_str)
                        .unwrap_or("canvas")
                        .to_owned();
                    target_node = Some(n.clone());
                    break;
                }
            }
        }
        if let Some(ref tn) = target_node {
            if !is_personal_eligible_node(tn) {
                return Ok(Vec::new());
            }
        }
        if resolved_node_id.is_empty() {
            resolved_node_id = "canvas".to_owned();
        }

        let records = build_sidecar_pin_records(&SidecarPinRecordParams {
            diary_id,
            node_id: resolved_node_id,
            ref_id: reference["ref_id"].as_str().unwrap_or("").to_owned(),
            ref_title: reference["title"].as_str().unwrap_or("").to_owned(),
            ref_snippet: reference["snippet"].as_str().unwrap_or("").to_owned(),
            relation: reference["relation"]
                .as_str()
                .unwrap_or("similar_case")
                .to_owned(),
            predicted_relation: predicted_relation.map(str::to_owned),
            relation_overridden: false,
            query: body.to_owned(),
            raw_body: body.to_owned(),
            target_node,
            graph: Some(graph),
            graph_summary: None,
            revision_id: None,
            ckpt_id,
            gate_prediction: gate_prediction.cloned(),
            evidence: None,
        })?;
        let mut out = Vec::with_capacity(records.len());
        for rec in records {
            out.push(self.upsert_routing_case(&rec, "needs_review")?);
        }
        Ok(out)
    }

    /// Companion hook invoked by `POST /api/thinking/rollback` when `archive_note` is provided.
    pub fn capture_rollback_option_weighing(
        &self,
        diary_id: &str,
        active_checkpoint: &Value,
        archived_ckpt_ids: &[String],
        checkpoints: &[Value],
        archive_note: Option<&str>,
    ) -> StorageResult<Vec<Value>> {
        if archive_note.is_none_or(|n| n.trim().is_empty()) || archived_ckpt_ids.is_empty() {
            return Ok(Vec::new());
        }
        let active_nodes: Vec<&Value> = active_checkpoint
            .pointer("/graph/nodes")
            .and_then(Value::as_array)
            .map(|a| a.iter().filter(|n| is_personal_eligible_node(n)).collect())
            .unwrap_or_default();
        if active_nodes.is_empty() {
            return Ok(Vec::new());
        }
        let archived_set: HashSet<&str> = archived_ckpt_ids.iter().map(String::as_str).collect();
        let Some(latest_archived) = checkpoints.iter().rev().find(|c| {
            c.get("ckpt_id")
                .and_then(Value::as_str)
                .is_some_and(|id| archived_set.contains(id))
        }) else {
            return Ok(Vec::new());
        };
        let archived_nodes: Vec<&Value> = latest_archived
            .pointer("/graph/nodes")
            .and_then(Value::as_array)
            .map(|a| a.iter().filter(|n| is_personal_eligible_node(n)).collect())
            .unwrap_or_default();
        if archived_nodes.is_empty() {
            return Ok(Vec::new());
        }

        let collect_issues =
            |nodes: &[&Value]| -> HashMap<String, (Value, Vec<Value>, Vec<String>)> {
                let mut issues: HashMap<String, (Value, Vec<Value>, Vec<String>)> = HashMap::new();
                for n in nodes {
                    if n.get("kind").and_then(Value::as_str) == Some("issue") {
                        if let Some(id) = n
                            .get("id")
                            .and_then(Value::as_str)
                            .filter(|s| !s.is_empty())
                        {
                            issues.insert(id.to_owned(), ((*n).clone(), Vec::new(), Vec::new()));
                        }
                    }
                }
                for n in nodes {
                    let pid = n.get("parent_id").and_then(Value::as_str).unwrap_or("");
                    let Some((_, opts, facts)) = issues.get_mut(pid) else {
                        continue;
                    };
                    match n.get("kind").and_then(Value::as_str) {
                        Some("fact") => {
                            let lbl = clean_text(n.get("label").and_then(Value::as_str), 80);
                            if !lbl.is_empty() {
                                facts.push(lbl);
                            }
                        }
                        Some("option") => {
                            let Some(oid) = n
                                .get("id")
                                .and_then(Value::as_str)
                                .filter(|s| !s.is_empty())
                            else {
                                continue;
                            };
                            let pros: Vec<String> = nodes
                                .iter()
                                .filter(|c| {
                                    c.get("parent_id").and_then(Value::as_str) == Some(oid)
                                        && c.get("kind").and_then(Value::as_str) == Some("pro")
                                })
                                .map(|c| clean_text(c.get("label").and_then(Value::as_str), 60))
                                .filter(|s| !s.is_empty())
                                .collect();
                            let cons: Vec<String> = nodes
                                .iter()
                                .filter(|c| {
                                    c.get("parent_id").and_then(Value::as_str) == Some(oid)
                                        && c.get("kind").and_then(Value::as_str) == Some("con")
                                })
                                .map(|c| clean_text(c.get("label").and_then(Value::as_str), 60))
                                .filter(|s| !s.is_empty())
                                .collect();
                            let option_id = if oid.starts_with("opt_") {
                                oid.to_owned()
                            } else {
                                format!("opt_{oid}")
                            };
                            opts.push(json!({
                                "option_id": option_id,
                                "node_id": oid,
                                "text": clean_text(n.get("label").and_then(Value::as_str), 120),
                                "pros_summary": pros.iter().take(2).cloned().collect::<Vec<_>>(),
                                "cons_summary": cons.iter().take(2).cloned().collect::<Vec<_>>(),
                                "pro_count": pros.len(),
                                "con_count": cons.len(),
                            }));
                        }
                        _ => {}
                    }
                }
                issues
            };

        let active_issues = collect_issues(&active_nodes);
        let archived_issues = collect_issues(&archived_nodes);
        let mut captured = Vec::new();
        let active_ckpt_id = active_checkpoint
            .get("ckpt_id")
            .and_then(Value::as_str)
            .map(str::to_owned);

        for (issue_id, (issue_node, active_opts, active_facts)) in active_issues {
            let Some((_, archived_opts, archived_facts)) = archived_issues.get(&issue_id) else {
                continue;
            };
            let active_list: Vec<Value> = active_opts
                .into_iter()
                .filter(|o| {
                    !o.get("text")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .is_empty()
                })
                .map(|mut o| {
                    if let Some(m) = o.as_object_mut() {
                        m.insert("archived".to_owned(), Value::Bool(false));
                    }
                    o
                })
                .collect();
            let active_texts: HashSet<String> = active_list
                .iter()
                .filter_map(|o| o.get("text").and_then(Value::as_str).map(str::to_owned))
                .collect();
            let archived_only: Vec<Value> = archived_opts
                .iter()
                .filter(|o| {
                    let t = o.get("text").and_then(Value::as_str).unwrap_or("");
                    !t.is_empty() && !active_texts.contains(t)
                })
                .cloned()
                .map(|mut o| {
                    if let Some(m) = o.as_object_mut() {
                        m.insert("archived".to_owned(), Value::Bool(true));
                    }
                    o
                })
                .collect();
            if active_list.is_empty() || archived_only.is_empty() {
                continue;
            }
            let selected_oid = active_list[0]["option_id"]
                .as_str()
                .unwrap_or("")
                .to_owned();
            let mut combined = Vec::new();
            let mut seen_ids = HashSet::new();
            for mut item in active_list.into_iter().chain(archived_only) {
                let mut oid = item["option_id"].as_str().unwrap_or("").to_owned();
                if !seen_ids.insert(oid.clone()) {
                    oid = format!("{oid}_arch");
                    if let Some(m) = item.as_object_mut() {
                        m.insert("option_id".to_owned(), Value::String(oid.clone()));
                    }
                    seen_ids.insert(oid);
                }
                combined.push(item);
            }
            if combined.len() < 2 {
                continue;
            }
            let goal = clean_text(issue_node.get("label").and_then(Value::as_str), 160);
            let mut constraints = Vec::new();
            for f in active_facts
                .into_iter()
                .chain(archived_facts.iter().cloned())
            {
                if !constraints.contains(&f) {
                    constraints.push(f);
                }
                if constraints.len() >= 4 {
                    break;
                }
            }
            let rec = build_ibis_option_weighing_record(&IbisWeighingRecordParams {
                diary_id: diary_id.to_owned(),
                issue_node_id: issue_id,
                selected_option_id: selected_oid,
                graph: None,
                options: Some(combined),
                goal: Some(goal),
                constraints: Some(constraints),
                energy: None,
                confidence_tier: "decisive".to_owned(),
                primary_prob: None,
                archived_option_ids: Vec::new(),
                raw_body: None,
                revision_id: None,
                ckpt_id: active_ckpt_id.clone(),
                gate_prediction: None,
                evidence: None,
                generator_model: None,
            })?;
            captured.push(self.upsert_routing_case(&rec, "needs_review")?);
        }
        Ok(captured)
    }
}
