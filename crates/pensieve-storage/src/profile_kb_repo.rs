//! Personal cognitive profile (`personal_profiles`) repository and `RadixAttention` system block compiler.
//!
//! Knowledge base document modes (`knowledge_kb_repo`), cross-workspace search (`workspace_search_repo`),
//! and reference chunk/binding storage (`reference_repo`) live in dedicated sibling modules.

use std::collections::HashSet;

use pensieve_domain::MOBILE_SYNC_DEFAULT_OWNER;
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};

use crate::error::StorageResult;
pub(crate) use crate::knowledge_kb_repo::find_or_ingest_doc_in_tx;
use crate::migrations::now_utc_iso;
use crate::pool::StorageEngine;
pub use crate::reference_chunks_repo::split_document_chunks_with_offsets;

const MAX_ROLE_CONTEXT_CHARS: usize = 600;
const MAX_SPLITTING_PREFS_CHARS: usize = 600;
const MAX_GLOSSARY_ITEMS: usize = 80;
const MAX_TERM_CHARS: usize = 60;
const MAX_DEFINITION_CHARS: usize = 200;
const MAX_COMPILED_PROFILE_CHARS: usize = 650;

fn clean_multiline(raw: &str, max_chars: usize) -> String {
    raw.replace("\r\n", "\n")
        .lines()
        .map(|l| l.split_whitespace().collect::<Vec<_>>().join(" "))
        .filter(|l| !l.is_empty())
        .collect::<Vec<_>>()
        .join("\n")
        .chars()
        .take(max_chars)
        .collect()
}

fn normalize_glossary(raw: &[Value]) -> Vec<Value> {
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    for item in raw {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let term: String = obj
            .get("term")
            .and_then(Value::as_str)
            .unwrap_or("")
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ")
            .chars()
            .take(MAX_TERM_CHARS)
            .collect();
        if term.is_empty() || !seen.insert(term.to_lowercase()) {
            continue;
        }
        let definition: String = obj
            .get("definition")
            .and_then(Value::as_str)
            .unwrap_or("")
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ")
            .chars()
            .take(MAX_DEFINITION_CHARS)
            .collect();
        out.push(json!({ "term": term, "definition": definition }));
        if out.len() >= MAX_GLOSSARY_ITEMS {
            break;
        }
    }
    out
}

fn load_confirmed_memories_conn(conn: &Connection, owner_id: &str) -> StorageResult<Vec<Value>> {
    let mut stmt = conn.prepare(
        "SELECT id, kind, display_text, payload_json, lineage_json
         FROM dataset_items
         WHERE owner_id = ?1 AND status = 'approved' AND kind IN ('fact', 'preference')
         ORDER BY updated_at DESC, id ASC
         LIMIT 80",
    )?;
    let rows: Vec<(String, String, Option<String>, String, String)> = stmt
        .query_map(params![owner_id], |r| {
            Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?))
        })?
        .collect::<Result<Vec<_>, _>>()?;

    let mut items = Vec::new();
    for (id, kind, display_opt, payload_raw, lineage_raw) in rows {
        let eligible = serde_json::from_str::<Value>(&lineage_raw)
            .ok()
            .and_then(|v| v.get("memory_eligible").and_then(Value::as_bool))
            .unwrap_or(false);
        if !eligible {
            continue;
        }
        let mut text = display_opt
            .unwrap_or_default()
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ");
        if text.is_empty() {
            if let Ok(pv) = serde_json::from_str::<Value>(&payload_raw) {
                text = pv
                    .get("statement")
                    .or_else(|| pv.get("preferred"))
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .split_whitespace()
                    .collect::<Vec<_>>()
                    .join(" ");
            }
        }
        if text.is_empty() {
            continue;
        }
        let clipped: String = text.chars().take(120).collect();
        items.push(json!({ "id": id, "kind": kind, "text": clipped }));
        if items.len() >= 12 {
            break;
        }
    }
    Ok(items)
}

fn read_profile_bundle_conn(conn: &Connection) -> StorageResult<(Value, String)> {
    let owner_id = MOBILE_SYNC_DEFAULT_OWNER;
    let confirmed = load_confirmed_memories_conn(conn, owner_id)?;
    let row_opt = conn
        .query_row(
            "SELECT enabled, role_context, glossary_json, splitting_prefs, auto_merge_memories, updated_at
             FROM personal_profiles WHERE owner_id = ?1 LIMIT 1",
            params![owner_id],
            |r| {
                Ok((
                    r.get::<_, i64>(0)? != 0,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                    r.get::<_, i64>(4)? != 0,
                    r.get::<_, String>(5)?,
                ))
            },
        )
        .optional()?;

    let Some((enabled, role_ctx, glossary_raw, prefs, auto_merge, updated_at)) = row_opt else {
        return Ok((
            json!({
                "owner_id": owner_id,
                "configured": false,
                "enabled": false,
                "role_context": "",
                "glossary": [],
                "splitting_prefs": "",
                "auto_merge_memories": false,
                "updated_at": null,
                "confirmed_memories": confirmed,
                "compiled_preview": "",
            }),
            String::new(),
        ));
    };

    let raw_g = serde_json::from_str::<Vec<Value>>(&glossary_raw).unwrap_or_default();
    let glossary = normalize_glossary(&raw_g);
    let mut compiled = String::new();
    if enabled {
        let mut sections = Vec::new();
        let rc = clean_multiline(&role_ctx, MAX_ROLE_CONTEXT_CHARS);
        if !rc.is_empty() {
            sections.push(format!("角色与工作背景：{rc}"));
        }
        if !glossary.is_empty() {
            let terms: Vec<String> = glossary
                .iter()
                .map(|g| {
                    let t = g.get("term").and_then(Value::as_str).unwrap_or("");
                    let d = g.get("definition").and_then(Value::as_str).unwrap_or("");
                    if d.is_empty() {
                        t.to_owned()
                    } else {
                        format!("{t}（{d}）")
                    }
                })
                .collect();
            sections.push(format!("常用术语表：{}", terms.join("；")));
        }
        let sp = clean_multiline(&prefs, MAX_SPLITTING_PREFS_CHARS);
        if !sp.is_empty() {
            sections.push(format!("拆解角度与粒度偏好：{sp}"));
        }
        if auto_merge && !confirmed.is_empty() {
            let mems: Vec<&str> = confirmed
                .iter()
                .take(8)
                .filter_map(|m| m.get("text").and_then(Value::as_str))
                .collect();
            if !mems.is_empty() {
                sections.push(format!("已确认的长期个人事实与偏好：{}", mems.join("；")));
            }
        }
        compiled = sections.join("\n");
    }

    let preview = if compiled.chars().count() > MAX_COMPILED_PROFILE_CHARS {
        let head: String = compiled
            .chars()
            .take(MAX_COMPILED_PROFILE_CHARS - 1)
            .collect();
        format!("{}…", head.trim_end())
    } else {
        compiled
    };

    Ok((
        json!({
            "owner_id": owner_id,
            "configured": true,
            "enabled": enabled,
            "role_context": role_ctx,
            "glossary": glossary,
            "splitting_prefs": prefs,
            "auto_merge_memories": auto_merge,
            "updated_at": updated_at,
            "confirmed_memories": confirmed,
            "compiled_preview": preview.clone(),
        }),
        preview,
    ))
}

impl StorageEngine {
    /// Reads the personal cognitive profile configuration and compiled `RadixAttention` system block preview.
    pub fn get_personal_profile(&self) -> StorageResult<Value> {
        self.with_reader(|conn| Ok(read_profile_bundle_conn(conn)?.0))
    }

    /// Compiles the active personal cognitive profile block (`""` when unconfigured or disabled).
    pub fn compile_personal_profile_block(&self) -> StorageResult<String> {
        self.with_reader(|conn| Ok(read_profile_bundle_conn(conn)?.1))
    }

    /// Saves or updates the personal cognitive profile (`personal_profiles`).
    pub fn save_personal_profile(
        &self,
        enabled: bool,
        role_context: &str,
        glossary: &[Value],
        splitting_prefs: &str,
        auto_merge_memories: bool,
    ) -> StorageResult<Value> {
        let clean_role = clean_multiline(role_context, MAX_ROLE_CONTEXT_CHARS);
        let clean_prefs = clean_multiline(splitting_prefs, MAX_SPLITTING_PREFS_CHARS);
        let clean_glossary = normalize_glossary(glossary);
        let glossary_json = serde_json::to_string(&clean_glossary)?;
        let updated_at = now_utc_iso();

        self.with_write_tx(|conn| {
            conn.execute(
                "INSERT INTO personal_profiles(
                   owner_id, enabled, role_context, glossary_json,
                   splitting_prefs, auto_merge_memories, updated_at
                 ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)
                 ON CONFLICT(owner_id) DO UPDATE SET
                   enabled = excluded.enabled,
                   role_context = excluded.role_context,
                   glossary_json = excluded.glossary_json,
                   splitting_prefs = excluded.splitting_prefs,
                   auto_merge_memories = excluded.auto_merge_memories,
                   updated_at = excluded.updated_at",
                params![
                    MOBILE_SYNC_DEFAULT_OWNER,
                    i64::from(enabled),
                    clean_role,
                    glossary_json,
                    clean_prefs,
                    i64::from(auto_merge_memories),
                    updated_at
                ],
            )?;
            Ok(read_profile_bundle_conn(conn)?.0)
        })
    }
}
