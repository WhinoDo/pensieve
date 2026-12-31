//! Read-only routing dataset listing (`GET /api/thinking/routing-cases`) and 0.6B gateway tuning
//! status probing (`GET /api/thinking/gateway-tuning/status`) required by the `/more` Data page.

use std::collections::{HashMap, HashSet};
use std::env;

use pensieve_domain::MOBILE_SYNC_DEFAULT_OWNER;
use rusqlite::params;
use serde_json::{json, Value};

use crate::error::{StorageError, StorageResult};
use crate::judgment_export_repo::load_latest_judgment_rows_conn;
use crate::pool::StorageEngine;

const VALID_ROUTING_STATUSES: &[&str] = &[
    "approved",
    "draft",
    "needs_review",
    "rejected",
    "revoked",
    "source_stale",
];
const VALID_ROUTING_WORKFLOWS: &[&str] = &["graph_choice", "sidecar_rag", "thinking_gate"];

fn classify_generator_tier(model: Option<&str>) -> &'static str {
    let raw = model.unwrap_or("").trim().to_ascii_lowercase();
    if raw.is_empty() {
        return "unknown";
    }
    if raw.contains("0.6b")
        || raw.contains("1.5b")
        || raw.contains("3b")
        || raw.contains("4b")
        || raw.contains("mini")
        || raw.contains("small")
    {
        "weak"
    } else {
        "strong"
    }
}

struct LightRoutingRow {
    group_id: String,
    workflow: String,
    signal_kind: String,
    status: String,
    training_authorized: bool,
    disagreement_score: f64,
    generator_tier: &'static str,
    questions: Value,
}

fn compute_routing_summary(items: &[LightRoutingRow]) -> Value {
    let mut by_status: HashMap<&str, usize> =
        VALID_ROUTING_STATUSES.iter().map(|&s| (s, 0)).collect();
    let mut by_workflow: HashMap<&str, usize> =
        VALID_ROUTING_WORKFLOWS.iter().map(|&w| (w, 0)).collect();
    let mut question_types: HashMap<&str, usize> =
        [("choice", 0), ("score", 0), ("noul", 0)].into_iter().collect();
    let mut authorized_question_types: HashMap<&str, usize> =
        [("choice", 0), ("score", 0), ("noul", 0)].into_iter().collect();

    let mut groups: HashSet<&str> = HashSet::new();
    let mut authorized_groups: HashSet<&str> = HashSet::new();
    let mut authorized_count = 0usize;
    let mut high_disagreement_count = 0usize;
    let mut aligned_count = 0usize;
    let mut noise_prune_pending_count = 0usize;
    let mut weak_generator_count = 0usize;

    for item in items {
        if let Some(c) = by_status.get_mut(item.status.as_str()) {
            *c += 1;
        }
        if let Some(c) = by_workflow.get_mut(item.workflow.as_str()) {
            *c += 1;
        }
        groups.insert(item.group_id.as_str());
        let is_authorized = item.status == "approved" && item.training_authorized;
        if is_authorized {
            authorized_count += 1;
            authorized_groups.insert(item.group_id.as_str());
        }
        if item.disagreement_score >= 0.15 {
            high_disagreement_count += 1;
        } else {
            aligned_count += 1;
        }
        if item.signal_kind == "wheel_noise_prune"
            && matches!(item.status.as_str(), "draft" | "needs_review")
        {
            noise_prune_pending_count += 1;
        }
        if item.generator_tier == "weak" {
            weak_generator_count += 1;
        }
        if let Some(qmap) = item.questions.as_object() {
            for q in qmap.values() {
                if let Some(qt) = q.get("type").and_then(Value::as_str) {
                    if let Some(c) = question_types.get_mut(qt) {
                        *c += 1;
                    }
                    if is_authorized {
                        if let Some(c) = authorized_question_types.get_mut(qt) {
                            *c += 1;
                        }
                    }
                }
            }
        }
    }

    json!({
        "total": items.len(),
        "group_count": groups.len(),
        "authorized_count": authorized_count,
        "authorized_group_count": authorized_groups.len(),
        "high_disagreement_count": high_disagreement_count,
        "aligned_count": aligned_count,
        "noise_prune_pending_count": noise_prune_pending_count,
        "weak_generator_count": weak_generator_count,
        "by_status": by_status,
        "by_workflow": by_workflow,
        "question_types": question_types,
        "authorized_question_types": authorized_question_types,
    })
}

impl StorageEngine {
    /// Lists thinking routing cases (`GET /api/thinking/routing-cases`) with optional `summary_only`
    /// scalar fast path matching `server/routing_dataset.py::list_routing_cases`.
    pub fn list_routing_cases(
        &self,
        diary_id: Option<&str>,
        status: Option<&str>,
        workflow: Option<&str>,
        limit: usize,
        summary_only: bool,
    ) -> StorageResult<Value> {
        if let Some(st) = status.map(str::trim).filter(|s| !s.is_empty()) {
            if !VALID_ROUTING_STATUSES.contains(&st) {
                return Err(StorageError::BadRequest(format!("不支持的状态筛选：{st}")));
            }
        }
        if let Some(wf) = workflow.map(str::trim).filter(|s| !s.is_empty()) {
            if !VALID_ROUTING_WORKFLOWS.contains(&wf) {
                return Err(StorageError::BadRequest(format!(
                    "不支持的 workflow 筛选：{wf}"
                )));
            }
        }
        let bounded_limit = i64::try_from(limit.clamp(1, 1000)).unwrap_or(200);
        let did_filter = diary_id.map(str::trim).filter(|s| !s.is_empty()).map(str::to_owned);
        let st_filter = status.map(str::trim).filter(|s| !s.is_empty()).map(str::to_owned);
        let wf_filter = workflow.map(str::trim).filter(|s| !s.is_empty()).map(str::to_owned);

        self.with_reader(|conn| {
            let mut stmt = conn.prepare(
                "SELECT case_id, diary_id, revision_id, ckpt_id, group_id, dedup_key,
                        workflow, signal_kind, title, source_node_ids_json, evidence_json,
                        state_json, questions_json, gold_json, gate_prediction_json,
                        generator_model, context_meta_json, disagreement_score, status,
                        training_authorized, case_version, created_at, updated_at
                 FROM thinking_routing_cases
                 WHERE owner_id = ?1
                   AND (?2 IS NULL OR diary_id = ?2)
                   AND (?3 IS NULL OR status = ?3)
                   AND (?4 IS NULL OR workflow = ?4)
                 ORDER BY disagreement_score DESC, updated_at DESC, case_id ASC
                 LIMIT ?5",
            )?;

            let mut light_items = Vec::new();
            let mut full_cases = Vec::new();
            let rows = stmt.query_map(
                params![
                    MOBILE_SYNC_DEFAULT_OWNER,
                    did_filter,
                    st_filter,
                    wf_filter,
                    bounded_limit
                ],
                |r| {
                    let group_id: String = r.get(4)?;
                    let wf: String = r.get(6)?;
                    let signal_kind: String = r.get(7)?;
                    let questions_raw: String = r.get(12)?;
                    let generator_model: Option<String> = r.get(15)?;
                    let disagreement_score: f64 = r.get(17)?;
                    let st: String = r.get(18)?;
                    let auth: i64 = r.get(19)?;
                    let questions: Value =
                        serde_json::from_str(&questions_raw).unwrap_or_else(|_| json!({}));

                    let full = if summary_only {
                        None
                    } else {
                        Some(json!({
                            "case_id": r.get::<_, String>(0)?,
                            "diary_id": r.get::<_, String>(1)?,
                            "revision_id": r.get::<_, Option<String>>(2)?,
                            "ckpt_id": r.get::<_, Option<String>>(3)?,
                            "group_id": group_id,
                            "dedup_key": r.get::<_, String>(5)?,
                            "workflow": wf,
                            "signal_kind": signal_kind,
                            "title": r.get::<_, String>(8)?,
                            "source_node_ids": serde_json::from_str::<Value>(&r.get::<_, String>(9)?).unwrap_or_else(|_| json!([])),
                            "evidence": serde_json::from_str::<Value>(&r.get::<_, String>(10)?).unwrap_or_else(|_| json!([])),
                            "state": serde_json::from_str::<Value>(&r.get::<_, String>(11)?).unwrap_or_else(|_| json!({})),
                            "questions": questions,
                            "gold": serde_json::from_str::<Value>(&r.get::<_, String>(13)?).unwrap_or_else(|_| json!({})),
                            "gate_prediction": r.get::<_, Option<String>>(14)?.and_then(|s| serde_json::from_str::<Value>(&s).ok()),
                            "generator_model": generator_model,
                            "generator_tier": classify_generator_tier(generator_model.as_deref()),
                            "context_meta": serde_json::from_str::<Value>(&r.get::<_, String>(16)?).unwrap_or_else(|_| json!({})),
                            "disagreement_score": disagreement_score,
                            "status": st,
                            "training_authorized": auth != 0,
                            "case_version": r.get::<_, i64>(20)?,
                            "created_at": r.get::<_, String>(21)?,
                            "updated_at": r.get::<_, String>(22)?,
                        }))
                    };
                    Ok((
                        LightRoutingRow {
                            group_id,
                            workflow: wf,
                            signal_kind,
                            status: st,
                            training_authorized: auth != 0,
                            disagreement_score,
                            generator_tier: classify_generator_tier(generator_model.as_deref()),
                            questions,
                        },
                        full,
                    ))
                },
            )?;
            for item in rows {
                let (light, full) = item?;
                light_items.push(light);
                if let Some(c) = full {
                    full_cases.push(c);
                }
            }
            let summary = compute_routing_summary(&light_items);
            Ok(json!({
                "cases": if summary_only { Vec::new() } else { full_cases },
                "summary": summary,
            }))
        })
    }

    /// Reads 0.6B gateway tuning status (`GET /api/thinking/gateway-tuning/status`) matching
    /// `server/gateway_tuning.py::get_gateway_tuning_status`.
    pub fn get_gateway_tuning_status(&self) -> StorageResult<Value> {
        let (judgment_count, routing_count, total_questions, group_count, workflows, q_choice, q_score, q_bool) =
            self.with_reader(|conn| {
                let j_rows = load_latest_judgment_rows_conn(conn, MOBILE_SYNC_DEFAULT_OWNER)?;
                let mut groups: HashSet<String> = HashSet::new();
                let mut workflows: HashMap<String, usize> = HashMap::new();
                let mut j_count = 0usize;
                let mut q_choice = 0usize;
                let mut q_score = 0usize;
                let mut q_bool = 0usize;

                for r in &j_rows {
                    let st = r.case.get("status").and_then(Value::as_str).unwrap_or("");
                    let training = r
                        .case
                        .pointer("/usage/training")
                        .and_then(Value::as_bool)
                        .unwrap_or(false);
                    if r.source_state == "current" && st == "approved" && training {
                        j_count += 1;
                        q_choice += 1;
                        groups.insert(r.lineage_group_id.clone());
                        *workflows.entry("personal_choice".to_owned()).or_insert(0) += 1;
                    }
                }

                let mut r_stmt = conn.prepare(
                    "SELECT group_id, workflow, questions_json
                     FROM thinking_routing_cases
                     WHERE owner_id = ?1 AND status = 'approved' AND training_authorized = 1",
                )?;
                let mut r_count = 0usize;
                let r_rows = r_stmt.query_map(params![MOBILE_SYNC_DEFAULT_OWNER], |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                    ))
                })?;
                for row in r_rows {
                    let (gid, wf, qraw) = row?;
                    r_count += 1;
                    groups.insert(gid);
                    *workflows.entry(wf).or_insert(0) += 1;
                    if let Ok(Value::Object(qmap)) = serde_json::from_str::<Value>(&qraw) {
                        for q in qmap.values() {
                            match q.get("type").and_then(Value::as_str) {
                                Some("choice") => q_choice += 1,
                                Some("score") => q_score += 1,
                                Some("noul") => q_bool += 1,
                                _ => {}
                            }
                        }
                    }
                }
                let total_q = q_choice + q_score + q_bool;
                Ok((
                    j_count,
                    r_count,
                    total_q,
                    groups.len(),
                    workflows,
                    q_choice,
                    q_score,
                    q_bool,
                ))
            })?;

        let decision_model = env::var("PENSIEVE_DECISION_MODEL")
            .ok()
            .map(|s| s.trim().to_owned())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| "Qwen/Qwen3-0.6B".to_owned());
        let decision_configured = env::var("PENSIEVE_DECISION_BASE_URL")
            .ok()
            .is_some_and(|s| !s.trim().is_empty());
        let total_cases = judgment_count + routing_count;

        Ok(json!({
            "active_version": "baseline",
            "decision_model": decision_model,
            "decision_endpoint_configured": decision_configured,
            "anchor_seed_ready": false,
            "running": false,
            "can_train": false,
            "min_groups_required": 2,
            "recommended_cases": 200,
            "recommended_groups": 15,
            "authorized_summary": {
                "total_cases": total_cases,
                "total_questions": total_questions,
                "group_count": group_count,
                "small_sample_mode": group_count < 10,
                "sources": {
                    "judgment_cases": judgment_count,
                    "routing_cases": routing_count,
                },
                "workflows": workflows,
                "question_types": {
                    "choice": q_choice,
                    "score": q_score,
                    "boolean": q_bool,
                },
            },
            "hardware": {
                "profile": "cpu",
                "device": "cpu",
                "torch_available": false,
                "transformers_available": false,
                "strategy": "unavailable_in_minimal_bundle",
                "vram_free_gb": Value::Null,
                "recommended_lora_rank": Value::Null,
                "degradation_hint": Value::Null,
            },
            "latest_run": Value::Null,
            "recent_runs": [],
        }))
    }
}
