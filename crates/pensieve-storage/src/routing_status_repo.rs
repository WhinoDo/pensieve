//! Routing dataset row hydration, provenance resolution, `GET /api/thinking/routing-cases`
//! (with `summary_only` scalar fast path), and `GET /api/thinking/gateway-tuning/status`.

use std::collections::{HashMap, HashSet};
use std::env;
use std::sync::OnceLock;

use pensieve_domain::MOBILE_SYNC_DEFAULT_OWNER;
use regex::Regex;
use rusqlite::{params, OptionalExtension, Row};
use serde_json::{json, Value};

use crate::error::{StorageError, StorageResult};
use crate::pool::StorageEngine;
use crate::routing_export_repo::ExportRoutingCasesParams;
use crate::routing_validation::{
    classify_generator_tier, head_chars, sanitize_generator_model, VALID_ROUTING_STATUSES,
    VALID_ROUTING_WORKFLOWS,
};

pub(crate) const ROUTING_CASE_JOINED_SELECT: &str = "
SELECT r.*,
       b.title AS board_title,
       COALESCE(
           d.diary_date,
           CASE
               WHEN b.board_id IS NULL
                AND r.diary_id GLOB 'diary-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
               THEN substr(r.diary_id, 7)
               ELSE NULL
           END
       ) AS matched_diary_date
FROM thinking_routing_cases r
LEFT JOIN thinking_boards b ON b.board_id = r.diary_id
LEFT JOIN diaries d ON (
    d.id = r.diary_id
    OR (
        r.diary_id GLOB 'diary-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
        AND d.diary_date = substr(r.diary_id, 7)
    )
)
";

fn diary_prefixed_date_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^diary-\d{4}-\d{2}-\d{2}$").expect("valid diary date regex"))
}

fn plain_date_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^\d{4}-\d{2}-\d{2}$").expect("valid plain date regex"))
}

fn url_quote_strict(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len() * 2);
    for b in raw.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

/// Resolves human-readable board/diary provenance title and deep-link route.
#[must_use]
pub fn resolve_source_provenance(
    diary_id: &str,
    source_node_ids: &[String],
    board_title: Option<&str>,
    diary_date: Option<&str>,
) -> (Option<String>, Option<String>) {
    let clean_did = diary_id.trim();
    if clean_did.is_empty() {
        return (None, None);
    }
    let focus_node = source_node_ids
        .iter()
        .map(|s| s.trim())
        .find(|s| !s.is_empty() && *s != "canvas");
    let focus_qs = focus_node
        .map(|n| format!("&focus_node={}", url_quote_strict(n)))
        .unwrap_or_default();

    let clean_btitle = board_title.map(str::trim).unwrap_or("");
    if !clean_btitle.is_empty() {
        return (
            Some(format!("画板《{}》", head_chars(clean_btitle, 48))),
            Some(format!(
                "/write?board={}{focus_qs}",
                url_quote_strict(clean_did)
            )),
        );
    }
    let clean_ddate = diary_date.map(str::trim).unwrap_or("");
    if !clean_ddate.is_empty() {
        return (
            Some(format!("日记 {clean_ddate}")),
            Some(format!(
                "/write?date={}{focus_qs}",
                url_quote_strict(clean_ddate)
            )),
        );
    }
    if clean_did.starts_with("board-") {
        let total = clean_did.chars().count();
        let tail: String = clean_did.chars().skip(total.saturating_sub(8)).collect();
        return (
            Some(format!("思考画板 {tail}")),
            Some(format!(
                "/write?board={}{focus_qs}",
                url_quote_strict(clean_did)
            )),
        );
    }
    if diary_prefixed_date_re().is_match(clean_did) {
        let d_str = &clean_did[6..];
        return (
            Some(format!("日记 {d_str}")),
            Some(format!("/write?date={d_str}{focus_qs}")),
        );
    }
    if plain_date_re().is_match(clean_did) {
        return (
            Some(format!("日记 {clean_did}")),
            Some(format!("/write?date={clean_did}{focus_qs}")),
        );
    }
    (None, None)
}

/// Hydrates a full `RoutingCaseItem` JSON object from a joined `thinking_routing_cases` row.
pub(crate) fn row_to_routing_case(row: &Row<'_>) -> rusqlite::Result<Value> {
    let case_id: String = row.get("case_id")?;
    let owner_id: String = row.get("owner_id")?;
    let diary_id: String = row.get("diary_id")?;
    let revision_id: Option<String> = row.get("revision_id")?;
    let ckpt_id: Option<String> = row.get("ckpt_id")?;
    let group_id: String = row.get("group_id")?;
    let dedup_key: String = row.get("dedup_key")?;
    let workflow: String = row.get("workflow")?;
    let signal_kind: String = row.get("signal_kind")?;
    let title: String = row.get("title")?;
    let source_node_ids_raw: String = row.get("source_node_ids_json")?;
    let evidence_raw: String = row.get("evidence_json")?;
    let state_raw: String = row.get("state_json")?;
    let questions_raw: String = row.get("questions_json")?;
    let gold_raw: String = row.get("gold_json")?;
    let gate_pred_raw: Option<String> = row.get("gate_prediction_json")?;
    let generator_model: Option<String> = row.get("generator_model")?;
    let context_meta_raw: String = row
        .get::<_, Option<String>>("context_meta_json")?
        .unwrap_or_else(|| "{}".to_owned());
    let disagreement_score: f64 = row.get("disagreement_score")?;
    let status: String = row.get("status")?;
    let training_authorized: i64 = row.get("training_authorized")?;
    let case_version: i64 = row.get("case_version")?;
    let created_at: String = row.get("created_at")?;
    let updated_at: String = row.get("updated_at")?;
    let board_title: Option<String> = row.get("board_title").ok().flatten();
    let matched_diary_date: Option<String> = row.get("matched_diary_date").ok().flatten();

    let source_node_ids: Vec<String> = serde_json::from_str::<Vec<Value>>(&source_node_ids_raw)
        .unwrap_or_default()
        .into_iter()
        .filter_map(|v| v.as_str().map(str::to_owned))
        .collect();
    let context_meta = serde_json::from_str::<Value>(&context_meta_raw)
        .ok()
        .filter(Value::is_object)
        .unwrap_or_else(|| json!({}));
    let (source_title, source_route) = resolve_source_provenance(
        &diary_id,
        &source_node_ids,
        board_title.as_deref(),
        matched_diary_date.as_deref(),
    );

    let is_noise_prune = signal_kind == "wheel_noise_prune";
    let review_mode = if is_noise_prune {
        "prune_disambiguate"
    } else {
        "standard"
    };
    let default_batch_selected =
        !is_noise_prune && matches!(status.as_str(), "draft" | "needs_review");
    let retract_reason = context_meta
        .get("retract_reason")
        .cloned()
        .unwrap_or(Value::Null);
    let prune_resolution = context_meta
        .get("prune_resolution")
        .cloned()
        .unwrap_or(Value::Null);
    let generator_tier = classify_generator_tier(generator_model.as_deref());

    Ok(json!({
        "case_id": case_id,
        "owner_id": owner_id,
        "diary_id": diary_id,
        "revision_id": revision_id,
        "ckpt_id": ckpt_id,
        "group_id": group_id,
        "dedup_key": dedup_key,
        "workflow": workflow,
        "signal_kind": signal_kind,
        "title": title,
        "source_title": source_title,
        "source_route": source_route,
        "source_node_ids": source_node_ids,
        "evidence": serde_json::from_str::<Value>(&evidence_raw).unwrap_or_else(|_| json!([])),
        "state": serde_json::from_str::<Value>(&state_raw).unwrap_or_else(|_| json!({})),
        "questions": serde_json::from_str::<Value>(&questions_raw).unwrap_or_else(|_| json!({})),
        "gold": serde_json::from_str::<Value>(&gold_raw).unwrap_or_else(|_| json!({})),
        "gate_prediction": gate_pred_raw.and_then(|s| serde_json::from_str::<Value>(&s).ok()),
        "generator_model": generator_model,
        "generator_tier": generator_tier,
        "review_mode": review_mode,
        "default_batch_selected": default_batch_selected,
        "retract_reason": retract_reason,
        "prune_resolution": prune_resolution,
        "context_meta": context_meta,
        "disagreement_score": disagreement_score,
        "status": status,
        "training_authorized": training_authorized != 0,
        "case_version": case_version,
        "created_at": created_at,
        "updated_at": updated_at,
    }))
}

pub(crate) struct LightRoutingRow {
    pub group_id: String,
    pub workflow: String,
    pub signal_kind: String,
    pub status: String,
    pub training_authorized: bool,
    pub disagreement_score: f64,
    pub generator_tier: &'static str,
    pub questions: Value,
}

impl LightRoutingRow {
    pub(crate) fn from_case_value(item: &Value) -> Self {
        let gen_tier = match item.get("generator_tier").and_then(Value::as_str) {
            Some("weak") => "weak",
            Some("strong") => "strong",
            _ => "unknown",
        };
        Self {
            group_id: item
                .get("group_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
            workflow: item
                .get("workflow")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
            signal_kind: item
                .get("signal_kind")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
            status: item
                .get("status")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
            training_authorized: item
                .get("training_authorized")
                .and_then(Value::as_bool)
                .unwrap_or(false),
            disagreement_score: item
                .get("disagreement_score")
                .and_then(Value::as_f64)
                .unwrap_or(0.5),
            generator_tier: gen_tier,
            questions: item.get("questions").cloned().unwrap_or_else(|| json!({})),
        }
    }
}

pub(crate) fn compute_routing_summary(items: &[LightRoutingRow]) -> Value {
    let mut by_status: HashMap<&str, usize> =
        VALID_ROUTING_STATUSES.iter().map(|&s| (s, 0)).collect();
    let mut by_workflow: HashMap<&str, usize> =
        VALID_ROUTING_WORKFLOWS.iter().map(|&w| (w, 0)).collect();
    let mut question_types: HashMap<&str, usize> = [("choice", 0), ("score", 0), ("noul", 0)]
        .into_iter()
        .collect();
    let mut authorized_question_types: HashMap<&str, usize> =
        [("choice", 0), ("score", 0), ("noul", 0)]
            .into_iter()
            .collect();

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
    /// scalar fast path and board/diary provenance hydration.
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
                return Err(StorageError::UnprocessableEntity(format!(
                    "不支持的状态筛选：{st:?}"
                )));
            }
        }
        if let Some(wf) = workflow.map(str::trim).filter(|s| !s.is_empty()) {
            if !VALID_ROUTING_WORKFLOWS.contains(&wf) {
                return Err(StorageError::UnprocessableEntity(format!(
                    "不支持的 workflow 筛选：{wf:?}"
                )));
            }
        }
        let bounded_limit = i64::try_from(limit.clamp(1, 1000)).unwrap_or(200);
        let did_filter = diary_id
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned);
        let st_filter = status
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned);
        let wf_filter = workflow
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned);

        self.with_reader(|conn| {
            if summary_only {
                let mut stmt = conn.prepare(
                    "SELECT r.group_id, r.workflow, r.signal_kind, r.status,
                            r.training_authorized, r.disagreement_score,
                            r.generator_model, r.questions_json
                     FROM thinking_routing_cases r
                     WHERE r.owner_id = ?1
                       AND (?2 IS NULL OR r.diary_id = ?2)
                       AND (?3 IS NULL OR r.status = ?3)
                       AND (?4 IS NULL OR r.workflow = ?4)
                     ORDER BY r.disagreement_score DESC, r.updated_at DESC, r.case_id ASC
                     LIMIT ?5",
                )?;
                let light_items = stmt
                    .query_map(
                        params![
                            MOBILE_SYNC_DEFAULT_OWNER,
                            did_filter,
                            st_filter,
                            wf_filter,
                            bounded_limit
                        ],
                        |r| {
                            let generator_model: Option<String> = r.get(6)?;
                            let qraw: String = r.get(7)?;
                            Ok(LightRoutingRow {
                                group_id: r.get(0)?,
                                workflow: r.get(1)?,
                                signal_kind: r.get(2)?,
                                status: r.get(3)?,
                                training_authorized: r.get::<_, i64>(4)? != 0,
                                disagreement_score: r.get(5)?,
                                generator_tier: classify_generator_tier(generator_model.as_deref()),
                                questions: serde_json::from_str::<Value>(&qraw)
                                    .unwrap_or_else(|_| json!({})),
                            })
                        },
                    )?
                    .collect::<Result<Vec<_>, _>>()?;
                return Ok(json!({
                    "cases": [],
                    "summary": compute_routing_summary(&light_items),
                }));
            }

            let sql = format!(
                "{ROUTING_CASE_JOINED_SELECT}
                 WHERE r.owner_id = ?1
                   AND (?2 IS NULL OR r.diary_id = ?2)
                   AND (?3 IS NULL OR r.status = ?3)
                   AND (?4 IS NULL OR r.workflow = ?4)
                 ORDER BY r.disagreement_score DESC, r.updated_at DESC, r.case_id ASC
                 LIMIT ?5"
            );
            let mut stmt = conn.prepare(&sql)?;
            let cases: Vec<Value> = stmt
                .query_map(
                    params![
                        MOBILE_SYNC_DEFAULT_OWNER,
                        did_filter,
                        st_filter,
                        wf_filter,
                        bounded_limit
                    ],
                    row_to_routing_case,
                )?
                .collect::<Result<Vec<_>, _>>()?;
            let light_items: Vec<LightRoutingRow> =
                cases.iter().map(LightRoutingRow::from_case_value).collect();
            Ok(json!({
                "cases": cases,
                "summary": compute_routing_summary(&light_items),
            }))
        })
    }

    /// Reads a single hydrated routing case by `case_id`.
    pub fn get_routing_case(&self, case_id: &str) -> StorageResult<Option<Value>> {
        let sql = format!(
            "{ROUTING_CASE_JOINED_SELECT} WHERE r.case_id = ?1 AND r.owner_id = ?2 LIMIT 1"
        );
        self.with_reader(|conn| {
            conn.query_row(
                &sql,
                params![case_id, MOBILE_SYNC_DEFAULT_OWNER],
                row_to_routing_case,
            )
            .optional()
            .map_err(Into::into)
        })
    }

    /// Reads 0.6B gateway tuning status (`GET /api/thinking/gateway-tuning/status`) using the same
    /// merged authorized export summary as `POST /api/thinking/routing-cases/export`.
    pub fn get_gateway_tuning_status(&self) -> StorageResult<Value> {
        let merged = self.export_merged_agentjev_cases(&ExportRoutingCasesParams::default())?;
        let manifest = merged.get("manifest").cloned().unwrap_or_else(|| json!({}));
        let qtypes = manifest
            .get("question_types")
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_default();
        let authorized_summary = json!({
            "total_cases": merged["case_count"],
            "total_questions": merged["question_count"],
            "group_count": merged["group_count"],
            "small_sample_mode": manifest.get("small_sample_mode").and_then(Value::as_bool).unwrap_or(true),
            "sources": manifest.get("sources").cloned().unwrap_or_else(|| json!({ "judgment_cases": 0, "routing_cases": 0 })),
            "workflows": manifest.get("workflows").cloned().unwrap_or_else(|| json!({})),
            "question_types": {
                "choice": qtypes.get("choice").and_then(Value::as_u64).unwrap_or(0),
                "score": qtypes.get("score").and_then(Value::as_u64).unwrap_or(0),
                "boolean": qtypes.get("noul").and_then(Value::as_u64).unwrap_or(0),
            },
        });

        let decision_model =
            sanitize_generator_model(env::var("PENSIEVE_DECISION_MODEL").ok().as_deref())
                .unwrap_or_else(|| "Qwen/Qwen3-0.6B".to_owned());
        let decision_configured = env::var("PENSIEVE_DECISION_BASE_URL")
            .ok()
            .is_some_and(|s| !s.trim().is_empty());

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
            "authorized_summary": authorized_summary,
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
