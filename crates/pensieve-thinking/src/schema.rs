//! Lean `H1-a` XGrammar JSON Schema builders for primary thinking streams (`thinking_graph_ops` /
//! `thinking_graph_ops_reconcile`) and localized node divergence (`thinking_node_divergence_ops`).
//!
//! Design notes (verified on 40GB A100 `Qwen4-35B-A3B` 248K vocab):
//! - Fixed schema names (`thinking_graph_ops` / `thinking_graph_ops_reconcile`) maximize SGLang
//!   XGrammar FSM cache hit rate across turns.
//! - Large-span `maxLength` constraints on free-text string fields (`label`, `quote`, `ai_review`,
//!   `latex`, `insert_skeleton`, `note`, `active_topic`, `focus_angle`) are intentionally omitted
//!   from the grammar (`H1-a` lean schema: `-37%` TTFT P95 / `-44.6%` scheduler wall time on 248K
//!   vocab); character-length clamping is enforced deterministically in `op_validate.rs`.

use serde_json::{json, Value};

/// Fixed SGLang XGrammar schema name for regular thinking stream turns.
pub const THINKING_SCHEMA_NAME_NORMAL: &str = "thinking_graph_ops";
/// Fixed SGLang XGrammar schema name for deletion-reconciliation turns (`allow_remove=true`).
pub const THINKING_SCHEMA_NAME_RECONCILE: &str = "thinking_graph_ops_reconcile";
/// Fixed SGLang XGrammar schema name for localized node divergence turns.
pub const DIVERGENCE_SCHEMA_NAME: &str = "thinking_node_divergence_ops";

fn quote_field_schema(allow_remove: bool) -> Value {
    if allow_remove {
        json!({ "type": ["string", "null"] })
    } else {
        json!({ "type": "string", "minLength": 1 })
    }
}

/// Builds the lean `H1-a` JSON Schema for primary thinking stream `{"topology",..., "ops":[...]}`
/// outputs, matching `server/thinking_graph.py::build_thinking_ops_json_schema`.
#[must_use]
pub fn build_thinking_ops_json_schema(allow_remove: bool) -> Value {
    let quote_s = quote_field_schema(allow_remove);

    let mut op_variants = vec![
        json!({
            "type": "object",
            "properties": {
                "op": { "const": "upsert_node" },
                "id": { "type": "string", "minLength": 1 },
                "kind": { "enum": ["issue", "fact", "action", "option", "pro", "con"] },
                "tag": { "type": "string", "minLength": 1 },
                "icon": { "type": "string", "minLength": 1 },
                "label": { "type": "string", "minLength": 1 },
                "parent_id": { "type": ["string", "null"] },
                "quote": quote_s,
            },
            "required": ["op", "id", "kind", "tag", "icon", "label", "parent_id", "quote"],
            "additionalProperties": false,
        }),
        json!({
            "type": "object",
            "properties": {
                "op": { "const": "upsert_node" },
                "id": { "type": "string", "minLength": 1 },
                "kind": { "const": "conclusion" },
                "tag": { "type": "string", "minLength": 1 },
                "icon": { "type": "string", "minLength": 1 },
                "label": { "type": "string", "minLength": 1 },
                "parent_id": { "type": ["string", "null"] },
                "quote": quote_s,
                "ai_review": { "type": "string", "minLength": 1 },
            },
            "required": ["op", "id", "kind", "tag", "icon", "label", "parent_id", "quote", "ai_review"],
            "additionalProperties": false,
        }),
        json!({
            "type": "object",
            "properties": {
                "op": { "const": "upsert_node" },
                "id": { "type": "string", "minLength": 1 },
                "kind": { "const": "formula" },
                "tag": { "type": "string", "minLength": 1 },
                "icon": { "type": "string", "minLength": 1 },
                "label": { "type": "string", "minLength": 1 },
                "parent_id": { "type": ["string", "null"] },
                "quote": quote_s,
                "latex": { "type": "string", "minLength": 1 },
            },
            "required": ["op", "id", "kind", "tag", "icon", "label", "parent_id", "quote", "latex"],
            "additionalProperties": false,
        }),
        json!({
            "type": "object",
            "properties": {
                "op": { "const": "upsert_node" },
                "id": { "type": "string", "minLength": 1 },
                "kind": { "const": "ghost_question" },
                "tag": { "type": "string", "minLength": 1 },
                "icon": { "type": "string", "minLength": 1 },
                "label": { "type": "string", "minLength": 1 },
                "parent_id": { "type": ["string", "null"] },
                "insert_skeleton": { "type": "string", "minLength": 1 },
            },
            "required": ["op", "id", "kind", "tag", "icon", "label", "parent_id", "insert_skeleton"],
            "additionalProperties": false,
        }),
        json!({
            "type": "object",
            "properties": {
                "op": { "const": "upsert_edge" },
                "id": { "type": "string", "minLength": 1 },
                "from": { "type": "string", "minLength": 1 },
                "to": { "type": "string", "minLength": 1 },
                "relation": { "type": "string" },
            },
            "required": ["op", "id", "from", "to", "relation"],
            "additionalProperties": false,
        }),
    ];

    if allow_remove {
        op_variants.push(json!({
            "type": "object",
            "properties": {
                "op": { "const": "remove_node" },
                "id": { "type": "string", "minLength": 1 },
            },
            "required": ["op", "id"],
            "additionalProperties": false,
        }));
    }

    json!({
        "type": "object",
        "properties": {
            "topology": {
                "enum": [
                    "concept_hierarchy",
                    "causal_derivation",
                    "tradeoff_decision",
                    "action_breakdown",
                    "free_reflection",
                ]
            },
            "anchor_parent_id": { "type": ["string", "null"] },
            "active_topic": { "type": "string" },
            "is_new_topic": { "type": "boolean" },
            "ops": {
                "type": "array",
                "maxItems": 12,
                "items": { "oneOf": op_variants },
            },
        },
        "required": ["topology", "anchor_parent_id", "active_topic", "is_new_topic", "ops"],
        "additionalProperties": false,
    })
}

/// Returns the OpenAI/SGLang-compatible XGrammar `response_format` envelope for primary thinking
/// turns (`thinking_graph_ops` or `thinking_graph_ops_reconcile`).
#[must_use]
pub fn build_thinking_response_format(allow_remove: bool) -> Value {
    let name = if allow_remove {
        THINKING_SCHEMA_NAME_RECONCILE
    } else {
        THINKING_SCHEMA_NAME_NORMAL
    };
    json!({
        "type": "json_schema",
        "json_schema": {
            "name": name,
            "strict": true,
            "schema": build_thinking_ops_json_schema(allow_remove),
        }
    })
}

/// Builds the lean `H1-a` XGrammar JSON Schema for localized node divergence with explicit
/// `minItems` floor to prevent valid empty `"ops": []` responses.
#[must_use]
pub fn build_divergence_ops_json_schema(max_items: usize, min_items: usize) -> Value {
    let max_cap = max_items.max(1);
    let min_cap = min_items.min(max_cap);
    let node_s = json!({
        "type": "object",
        "properties": {
            "op": { "const": "upsert_node" },
            "id": { "type": "string", "minLength": 1 },
            "kind": { "enum": ["issue", "conclusion", "formula", "fact", "action", "option", "pro", "con"] },
            "tag": { "type": "string", "minLength": 1 },
            "icon": { "type": "string", "minLength": 1 },
            "label": { "type": "string", "minLength": 1 },
            "parent_id": { "type": "string", "minLength": 1 },
            "note": { "type": ["string", "null"] },
            "ai_review": { "type": ["string", "null"] },
            "latex": { "type": ["string", "null"] },
            "quote": { "type": ["string", "null"] },
            "source_doc_id": { "type": ["string", "null"] },
        },
        "required": ["op", "id", "kind", "tag", "icon", "label", "parent_id"],
        "additionalProperties": false,
    });
    let edge_s = json!({
        "type": "object",
        "properties": {
            "op": { "const": "upsert_edge" },
            "id": { "type": "string", "minLength": 1 },
            "from": { "type": "string", "minLength": 1 },
            "to": { "type": "string", "minLength": 1 },
            "relation": { "type": "string" },
            "edge_kind": { "enum": ["tree", "reference_link"] },
        },
        "required": ["op", "id", "from", "to", "relation"],
        "additionalProperties": false,
    });
    json!({
        "type": "object",
        "properties": {
            "focus_angle": { "type": "string", "minLength": 1 },
            "ops": {
                "type": "array",
                "minItems": min_cap,
                "maxItems": max_cap,
                "items": { "oneOf": [node_s, edge_s] },
            },
        },
        "required": ["focus_angle", "ops"],
        "additionalProperties": false,
    })
}
