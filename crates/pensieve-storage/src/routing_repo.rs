//! Persistence, idempotent upsert, and optimistic-lock review for `thinking_routing_cases`.

use std::collections::HashSet;

use pensieve_domain::{canonical_json, MOBILE_SYNC_DEFAULT_OWNER};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Map, Value};
use uuid::Uuid;

use crate::error::{StorageError, StorageResult};
use crate::migrations::now_utc_iso;
use crate::pool::StorageEngine;
use crate::routing_status_repo::{row_to_routing_case, ROUTING_CASE_JOINED_SELECT};
use crate::routing_validation::{
    build_sidecar_tag_probabilities, compute_disagreement_score, compute_ibis_soft_probabilities,
    routing_case_input_fits, sanitize_generator_model, to_agentjev_case,
    validate_routing_question_and_gold, DEFAULT_DISAGREEMENT_SCORE, GRAPH_CHOICE_QUESTION_ID,
    MAX_PATH_UTF8_BYTES, VALID_ROUTING_WORKFLOWS, VALID_SIGNAL_KINDS,
};

pub use crate::routing_retract_repo::{BatchReviewRoutingCasesParams, RetractNoisePruneParams};

pub(crate) fn conflict_code(code: &str, message: impl Into<String>) -> StorageError {
    StorageError::ConflictDetail(json!({
        "code": code,
        "message": message.into(),
    }))
}

pub(crate) fn diary_is_withdrawn_conn(conn: &Connection, diary_id: &str) -> StorageResult<bool> {
    let withdrawn: Option<i64> = conn
        .query_row(
            "SELECT withdrawn FROM diaries
             WHERE id = ?1
                OR (
                    ?1 GLOB 'diary-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                    AND diary_date = substr(?1, 7)
                )
             LIMIT 1",
            params![diary_id],
            |r| r.get(0),
        )
        .optional()?;
    Ok(withdrawn.is_some_and(|w| w != 0))
}

/// Parameters for `PATCH /api/thinking/routing-cases/{case_id}`.
#[derive(Debug, Clone, Default)]
pub struct UpdateRoutingCaseParams {
    pub expected_case_version: i64,
    pub selected_option_id: Option<String>,
    pub confidence_tier: Option<String>,
    pub primary_prob: Option<f64>,
    pub archived_option_ids: Option<Vec<String>>,
    pub selected_relation: Option<String>,
    pub gold: Option<Value>,
    pub action: Option<String>,
    pub training_authorized: Option<bool>,
    pub prune_resolution: Option<String>,
}

impl StorageEngine {
    /// Checks whether a diary (matched by UUID or `diary-YYYY-MM-DD`) has been withdrawn.
    pub fn is_diary_withdrawn(&self, diary_id: &str) -> StorageResult<bool> {
        self.with_reader(|conn| diary_is_withdrawn_conn(conn, diary_id))
    }

    /// Idempotently upserts a routing case by `(owner_id, dedup_key)` with `training_authorized = 0`.
    pub fn upsert_routing_case(
        &self,
        record: &Value,
        initial_status: &str,
    ) -> StorageResult<Value> {
        if !matches!(initial_status, "draft" | "needs_review") {
            return Err(StorageError::UnprocessableEntity(
                "采集暂存状态只能是 draft 或 needs_review".to_owned(),
            ));
        }
        let diary_id = record
            .get("diary_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        let dedup_key = record
            .get("dedup_key")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        let workflow = record
            .get("workflow")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        let signal_kind = record
            .get("signal_kind")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        let state_obj = record.get("state").cloned().unwrap_or_else(|| json!({}));
        let questions = record
            .get("questions")
            .cloned()
            .unwrap_or_else(|| json!({}));
        let gold = record.get("gold").cloned().unwrap_or_else(|| json!({}));

        if !VALID_ROUTING_WORKFLOWS.contains(&workflow.as_str()) {
            return Err(StorageError::UnprocessableEntity(format!(
                "不支持的 workflow：{workflow:?}"
            )));
        }
        if !VALID_SIGNAL_KINDS.contains(&signal_kind.as_str()) {
            return Err(StorageError::UnprocessableEntity(format!(
                "不支持的 signal_kind：{signal_kind:?}"
            )));
        }
        validate_routing_question_and_gold(&questions, &gold, &dedup_key)?;
        if !routing_case_input_fits(&state_obj, &questions, MAX_PATH_UTF8_BYTES) {
            return Err(StorageError::UnprocessableEntity(
                "training_input_too_long".to_owned(),
            ));
        }
        let group_id = format!("diary-{diary_id}");
        to_agentjev_case(
            &dedup_key, &group_id, &workflow, &state_obj, &questions, &gold,
        )?;

        let title = record
            .get("title")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        let revision_id = record
            .get("revision_id")
            .and_then(Value::as_str)
            .map(str::to_owned);
        let ckpt_id = record
            .get("ckpt_id")
            .and_then(Value::as_str)
            .map(str::to_owned);
        let source_node_ids_json = serde_json::to_string(
            record
                .get("source_node_ids")
                .filter(|v| v.is_array())
                .unwrap_or(&json!([])),
        )?;
        let evidence_json = serde_json::to_string(
            record
                .get("evidence")
                .filter(|v| v.is_array())
                .unwrap_or(&json!([])),
        )?;
        let state_json = canonical_json(&state_obj)?;
        let questions_json = serde_json::to_string(&questions)?;
        let gold_json = serde_json::to_string(&gold)?;
        let gate_prediction_json = record
            .get("gate_prediction")
            .filter(|v| v.is_object())
            .map(serde_json::to_string)
            .transpose()?;
        let generator_model =
            sanitize_generator_model(record.get("generator_model").and_then(Value::as_str));
        let context_meta_json = serde_json::to_string(
            record
                .get("context_meta")
                .filter(|v| v.is_object())
                .unwrap_or(&json!({})),
        )?;
        let disagreement = record
            .get("disagreement_score")
            .and_then(Value::as_f64)
            .unwrap_or(DEFAULT_DISAGREEMENT_SCORE)
            .clamp(0.0, 1.0);
        let now = now_utc_iso();
        let initial_status_owned = initial_status.to_owned();

        self.with_write_tx(|conn| {
            if diary_is_withdrawn_conn(conn, &diary_id)? {
                return Err(conflict_code(
                    "source_changed",
                    "日记已来源撤回，不能继续采集路由样本",
                ));
            }
            let existing: Option<String> = conn
                .query_row(
                    "SELECT case_id FROM thinking_routing_cases WHERE owner_id = ?1 AND dedup_key = ?2",
                    params![MOBILE_SYNC_DEFAULT_OWNER, dedup_key],
                    |r| r.get(0),
                )
                .optional()?;

            let case_id = if let Some(existing_id) = existing {
                conn.execute(
                    "UPDATE thinking_routing_cases
                     SET revision_id = ?1,
                         ckpt_id = ?2,
                         title = ?3,
                         source_node_ids_json = ?4,
                         evidence_json = ?5,
                         state_json = ?6,
                         questions_json = ?7,
                         gold_json = ?8,
                         gate_prediction_json = ?9,
                         generator_model = COALESCE(?10, generator_model),
                         context_meta_json = ?11,
                         disagreement_score = ?12,
                         status = ?13,
                         training_authorized = 0,
                         case_version = case_version + 1,
                         updated_at = ?14
                     WHERE case_id = ?15",
                    params![
                        revision_id,
                        ckpt_id,
                        title,
                        source_node_ids_json,
                        evidence_json,
                        state_json,
                        questions_json,
                        gold_json,
                        gate_prediction_json,
                        generator_model,
                        context_meta_json,
                        disagreement,
                        initial_status_owned,
                        now,
                        existing_id,
                    ],
                )?;
                existing_id
            } else {
                let hex_id = Uuid::new_v4().simple().to_string();
                let new_id = format!("rcase-{}", &hex_id[..16]);
                conn.execute(
                    "INSERT INTO thinking_routing_cases(
                        case_id, owner_id, diary_id, revision_id, ckpt_id, group_id,
                        dedup_key, workflow, signal_kind, title, source_node_ids_json,
                        evidence_json, state_json, questions_json, gold_json,
                        gate_prediction_json, generator_model, context_meta_json,
                        disagreement_score, status, training_authorized, case_version,
                        created_at, updated_at
                    ) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,?14,?15,?16,?17,?18,?19,?20,0,1,?21,?22)",
                    params![
                        new_id,
                        MOBILE_SYNC_DEFAULT_OWNER,
                        diary_id,
                        revision_id,
                        ckpt_id,
                        group_id,
                        dedup_key,
                        workflow,
                        signal_kind,
                        title,
                        source_node_ids_json,
                        evidence_json,
                        state_json,
                        questions_json,
                        gold_json,
                        gate_prediction_json,
                        generator_model,
                        context_meta_json,
                        disagreement,
                        initial_status_owned,
                        now,
                        now,
                    ],
                )?;
                new_id
            };

            let read_sql = format!("{ROUTING_CASE_JOINED_SELECT} WHERE r.case_id = ?1");
            let hydrated = conn.query_row(&read_sql, params![case_id], row_to_routing_case)?;
            Ok(hydrated)
        })
    }

    /// Updates soft probabilities, relation tag, prune resolution, review status, or training
    /// authorization with optimistic lock (`expected_case_version`) enforcement.
    pub fn update_routing_case(
        &self,
        case_id: &str,
        req: &UpdateRoutingCaseParams,
    ) -> StorageResult<Value> {
        if req.expected_case_version < 1 {
            return Err(StorageError::UnprocessableEntity(
                "expected_case_version 必须是 >= 1 的整数".to_owned(),
            ));
        }
        if let Some(ref pr) = req.prune_resolution {
            if !matches!(pr.as_str(), "confirm_no_card" | "bad_model_output") {
                return Err(StorageError::UnprocessableEntity(format!(
                    "不支持的删废卡裁决选项：{pr:?}"
                )));
            }
        }
        let now = now_utc_iso();

        self.with_write_tx(|conn| {
            let row_opt = conn
                .query_row(
                    "SELECT case_version, status, diary_id, workflow, signal_kind,
                            state_json, questions_json, gold_json, gate_prediction_json,
                            context_meta_json, training_authorized
                     FROM thinking_routing_cases
                     WHERE case_id = ?1 AND owner_id = ?2",
                    params![case_id, MOBILE_SYNC_DEFAULT_OWNER],
                    |r| {
                        Ok((
                            r.get::<_, i64>(0)?,
                            r.get::<_, String>(1)?,
                            r.get::<_, String>(2)?,
                            r.get::<_, String>(3)?,
                            r.get::<_, String>(4)?,
                            r.get::<_, String>(5)?,
                            r.get::<_, String>(6)?,
                            r.get::<_, String>(7)?,
                            r.get::<_, Option<String>>(8)?,
                            r.get::<_, Option<String>>(9)?,
                            r.get::<_, i64>(10)?,
                        ))
                    },
                )
                .optional()?;
            let Some((
                cur_ver,
                current_status,
                diary_id,
                workflow,
                signal_kind,
                state_raw,
                questions_raw,
                gold_raw,
                gate_pred_raw,
                meta_raw,
                cur_auth_i64,
            )) = row_opt
            else {
                return Err(StorageError::NotFound(format!("路由案例 {case_id} 不存在")));
            };

            if cur_ver != req.expected_case_version {
                return Err(conflict_code(
                    "case_version_conflict",
                    "此案例已更新，请刷新后再试",
                ));
            }

            let state_obj: Value = serde_json::from_str(&state_raw).unwrap_or_else(|_| json!({}));
            let questions: Value =
                serde_json::from_str(&questions_raw).unwrap_or_else(|_| json!({}));
            let current_gold: Value =
                serde_json::from_str(&gold_raw).unwrap_or_else(|_| json!({}));
            let gate_pred: Option<Value> = gate_pred_raw
                .as_deref()
                .and_then(|s| serde_json::from_str::<Value>(s).ok());
            let mut context_meta: Map<String, Value> = meta_raw
                .as_deref()
                .and_then(|s| serde_json::from_str::<Value>(s).ok())
                .and_then(|v| v.as_object().cloned())
                .unwrap_or_default();

            let mut new_gold = current_gold.clone();
            let mut gold_changed = false;
            let mut action = req.action.clone();
            let mut training_authorized = req.training_authorized;

            if let Some(ref pr) = req.prune_resolution {
                if signal_kind != "wheel_noise_prune" {
                    return Err(StorageError::UnprocessableEntity(
                        "仅 wheel_noise_prune 删废卡样本支持 prune_resolution 二选一裁决".to_owned(),
                    ));
                }
                if pr == "bad_model_output" {
                    if action.as_deref() == Some("approve") || training_authorized == Some(true) {
                        return Err(StorageError::UnprocessableEntity(
                            "标为「只是模型写差了」的删废卡样本不可同时批准或开启训练授权"
                                .to_owned(),
                        ));
                    }
                    action = Some("reject".to_owned());
                    training_authorized = Some(false);
                    context_meta.insert(
                        "prune_resolution".to_owned(),
                        Value::String("bad_model_output".to_owned()),
                    );
                    context_meta.insert(
                        "retract_reason".to_owned(),
                        Value::String("bad_model_output".to_owned()),
                    );
                } else if pr == "confirm_no_card" {
                    context_meta.insert(
                        "prune_resolution".to_owned(),
                        Value::String("confirm_no_card".to_owned()),
                    );
                    context_meta.remove("retract_reason");
                    if action.is_none() {
                        action = Some("approve".to_owned());
                    }
                }
            }

            if req.selected_option_id.is_some()
                || req.confidence_tier.is_some()
                || req.primary_prob.is_some()
            {
                if workflow != "graph_choice" {
                    return Err(StorageError::UnprocessableEntity(
                        "仅 graph_choice 案例支持调整方案倾向滑块".to_owned(),
                    ));
                }
                let archived_set: HashSet<String> = req
                    .archived_option_ids
                    .as_deref()
                    .unwrap_or(&[])
                    .iter()
                    .map(|s| s.trim().to_owned())
                    .filter(|s| !s.is_empty())
                    .collect();
                let state_options: Vec<Value> = state_obj
                    .get("options")
                    .and_then(Value::as_array)
                    .map(|arr| {
                        arr.iter()
                            .filter_map(|opt| {
                                let mut m = opt.as_object()?.clone();
                                let oid = m
                                    .get("option_id")
                                    .and_then(Value::as_str)
                                    .unwrap_or("")
                                    .to_owned();
                                m.insert(
                                    "archived".to_owned(),
                                    Value::Bool(archived_set.contains(&oid)),
                                );
                                Some(Value::Object(m))
                            })
                            .collect()
                    })
                    .unwrap_or_default();
                let chosen = req
                    .selected_option_id
                    .clone()
                    .or_else(|| {
                        current_gold
                            .get(GRAPH_CHOICE_QUESTION_ID)
                            .and_then(|e| e.get("answer"))
                            .and_then(Value::as_str)
                            .map(str::to_owned)
                    })
                    .unwrap_or_default();
                let tier = req.confidence_tier.as_deref().unwrap_or("clear");
                let probs = compute_ibis_soft_probabilities(
                    &state_options,
                    &chosen,
                    tier,
                    req.primary_prob,
                )?;
                new_gold = json!({
                    GRAPH_CHOICE_QUESTION_ID: {
                        "answer": chosen,
                        "probabilities": probs,
                    }
                });
                gold_changed = true;
            }

            if let Some(ref rel) = req.selected_relation {
                let has_tag = questions
                    .as_object()
                    .is_some_and(|m| m.contains_key("tag"));
                if workflow != "sidecar_rag" || !has_tag {
                    return Err(StorageError::UnprocessableEntity(
                        "仅含 tag 题的 sidecar_rag 案例支持修正关系分类".to_owned(),
                    ));
                }
                let probs = build_sidecar_tag_probabilities(rel, true)?;
                if let Some(gobj) = new_gold.as_object_mut() {
                    gobj.insert(
                        "tag".to_owned(),
                        json!({
                            "answer": rel,
                            "probabilities": probs,
                        }),
                    );
                }
                gold_changed = true;
            }

            if let Some(ref explicit_gold) = req.gold {
                new_gold = explicit_gold.clone();
                gold_changed = true;
            }

            validate_routing_question_and_gold(&questions, &new_gold, case_id)?;
            let new_disagreement =
                compute_disagreement_score(&questions, &new_gold, gate_pred.as_ref());

            let mut new_status = current_status.clone();
            let mut new_authorized = cur_auth_i64 != 0;

            match action.as_deref() {
                Some("approve") => {
                    if current_status == "source_stale" || diary_is_withdrawn_conn(conn, &diary_id)?
                    {
                        return Err(conflict_code(
                            "source_changed",
                            "来源日记已撤回或正文失效，无法批准该案例",
                        ));
                    }
                    new_status = "approved".to_owned();
                    new_authorized = training_authorized.unwrap_or(false);
                }
                Some("reject") => {
                    new_status = "rejected".to_owned();
                    new_authorized = false;
                }
                Some("revoke") => {
                    new_status = "revoked".to_owned();
                    new_authorized = false;
                }
                Some(other) => {
                    return Err(StorageError::UnprocessableEntity(format!(
                        "不支持的审核动作：{other:?}"
                    )));
                }
                None => {
                    if gold_changed && current_status == "approved" {
                        new_status = "needs_review".to_owned();
                        new_authorized = false;
                    }
                    if let Some(auth_flag) = training_authorized {
                        if auth_flag {
                            if new_status != "approved" {
                                return Err(conflict_code(
                                    "needs_approval",
                                    "必须先批准案例才可开启训练授权",
                                ));
                            }
                            if diary_is_withdrawn_conn(conn, &diary_id)? {
                                return Err(conflict_code(
                                    "source_changed",
                                    "来源日记已撤回，无法开启训练授权",
                                ));
                            }
                            new_authorized = true;
                        } else {
                            new_authorized = false;
                        }
                    }
                }
            }

            let next_version = req.expected_case_version + 1;
            let new_gold_json = serde_json::to_string(&new_gold)?;
            let new_meta_json = serde_json::to_string(&Value::Object(context_meta))?;

            conn.execute(
                "UPDATE thinking_routing_cases
                 SET gold_json = ?1,
                     context_meta_json = ?2,
                     disagreement_score = ?3,
                     status = ?4,
                     training_authorized = ?5,
                     case_version = ?6,
                     updated_at = ?7
                 WHERE case_id = ?8",
                params![
                    new_gold_json,
                    new_meta_json,
                    new_disagreement,
                    new_status,
                    i64::from(new_authorized),
                    next_version,
                    now,
                    case_id,
                ],
            )?;

            let audit_action = if let Some(ref pr) = req.prune_resolution {
                format!("prune_{pr}")
            } else if let Some(ref act) = action {
                act.clone()
            } else if training_authorized.is_some() {
                "authorize_training".to_owned()
            } else {
                "update_gold".to_owned()
            };
            conn.execute(
                "INSERT INTO review_events(target_type, target_id, action, before_ref, after_ref, actor, created_at)
                 VALUES ('thinking_routing_case', ?1, ?2, ?3, ?4, 'user', ?5)",
                params![
                    case_id,
                    audit_action,
                    req.expected_case_version.to_string(),
                    next_version.to_string(),
                    now,
                ],
            )?;

            let read_sql = format!("{ROUTING_CASE_JOINED_SELECT} WHERE r.case_id = ?1");
            let updated = conn.query_row(&read_sql, params![case_id], row_to_routing_case)?;
            Ok(updated)
        })
    }
}
