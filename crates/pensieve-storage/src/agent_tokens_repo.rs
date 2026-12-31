//! Local external Agent Bearer token repository (`agent_tokens` table from migration 25).
//!
//! Raw tokens have the format `psv_<43-char URL-safe base64>` (256 bits of CSPRNG entropy) and
//! are returned **only once** at creation time. Only the SHA-256 `token_hash`, 12-char
//! `token_prefix`, and JSON `scopes` array are persisted in SQLite.

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use chrono::{DateTime, Utc};
use pensieve_domain::sha256_hex;
use rusqlite::{params, OptionalExtension, Row};
use serde::{Deserialize, Serialize};
use subtle::ConstantTimeEq;
use uuid::Uuid;

use crate::error::{StorageError, StorageResult};
use crate::migrations::now_utc_iso;
use crate::pool::StorageEngine;

/// Canonical ordered permission scopes allowed on `psv_` Agent Bearer tokens.
pub const VALID_AGENT_SCOPES: [&str; 4] = ["read", "write", "ai", "screen"];

/// Minimum interval (`30s`) between `last_used_at` timestamp updates on token verification.
const TOKEN_TOUCH_INTERVAL_SECS: i64 = 30;

/// Public metadata for an `agent_tokens` record (never contains `token_hash` or `raw_token`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AgentTokenItem {
    pub id: String,
    pub label: String,
    pub token_prefix: String,
    pub scopes: Vec<String>,
    pub created_at: String,
    pub last_used_at: Option<String>,
    pub revoked_at: Option<String>,
}

/// One-time token creation output pairing the stored [`AgentTokenItem`] with `raw_token`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CreatedAgentToken {
    pub token: AgentTokenItem,
    pub raw_token: String,
}

/// Structured failure reason when verifying a Bearer token and its required scopes.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AgentTokenVerifyError {
    /// Token is malformed, unknown, or revoked (`HTTP 401`).
    InvalidOrRevoked,
    /// Token is valid and active, but lacks one or more required scopes (`HTTP 403`).
    ScopeDenied { missing_scopes: Vec<String> },
}

fn generate_psv_raw_token() -> String {
    let mut entropy = [0u8; 32];
    entropy[..16].copy_from_slice(Uuid::new_v4().as_bytes());
    entropy[16..].copy_from_slice(Uuid::new_v4().as_bytes());
    format!("psv_{}", URL_SAFE_NO_PAD.encode(entropy))
}

fn normalize_agent_scopes<S: AsRef<str>>(scopes: &[S]) -> StorageResult<Vec<String>> {
    if scopes.is_empty() {
        return Err(StorageError::UnprocessableEntity(
            "至少需要勾选一项 Agent 令牌权限".to_owned(),
        ));
    }
    let mut granted = Vec::with_capacity(scopes.len());
    for raw in scopes {
        let s = raw.as_ref().trim();
        if !VALID_AGENT_SCOPES.contains(&s) {
            return Err(StorageError::UnprocessableEntity(format!(
                "不支持的 Agent 权限域：{s}"
            )));
        }
        if !granted.iter().any(|g| g == s) {
            granted.push(s.to_owned());
        }
    }
    let ordered: Vec<String> = VALID_AGENT_SCOPES
        .iter()
        .filter(|&&canon| granted.iter().any(|g| g == canon))
        .map(|&s| s.to_owned())
        .collect();
    if ordered.is_empty() {
        return Err(StorageError::UnprocessableEntity(
            "至少需要勾选一项 Agent 令牌权限".to_owned(),
        ));
    }
    Ok(ordered)
}

fn parse_scopes_json(raw: &str) -> Vec<String> {
    serde_json::from_str::<Vec<String>>(raw)
        .unwrap_or_default()
        .into_iter()
        .filter(|s| VALID_AGENT_SCOPES.contains(&s.as_str()))
        .collect()
}

fn row_to_agent_token_item(row: &Row<'_>) -> rusqlite::Result<AgentTokenItem> {
    let scopes_raw: String = row.get(3)?;
    Ok(AgentTokenItem {
        id: row.get(0)?,
        label: row.get(1)?,
        token_prefix: row.get(2)?,
        scopes: parse_scopes_json(&scopes_raw),
        created_at: row.get(4)?,
        last_used_at: row.get(5)?,
        revoked_at: row.get(6)?,
    })
}

fn should_touch_last_used(last_used_at: Option<&str>, now: DateTime<Utc>) -> bool {
    let Some(prev_str) = last_used_at.filter(|s| !s.is_empty()) else {
        return true;
    };
    let Ok(prev_dt) = DateTime::parse_from_rfc3339(prev_str) else {
        return true;
    };
    (now.timestamp() - prev_dt.with_timezone(&Utc).timestamp()) >= TOKEN_TOUCH_INTERVAL_SECS
}

impl StorageEngine {
    /// Mints a new `psv_<random>` Agent token, storing only its SHA-256 `token_hash`,
    /// `token_prefix`, and validated `scopes_json` in `agent_tokens`.
    pub fn create_agent_token<S: AsRef<str>>(
        &self,
        label: &str,
        scopes: &[S],
    ) -> StorageResult<CreatedAgentToken> {
        let clean_label = label.replace('\0', "").trim().to_owned();
        let label_len = clean_label.chars().count();
        if label_len == 0 || label_len > 80 {
            return Err(StorageError::UnprocessableEntity(
                "令牌备注名长度需在 1–80 个字符之间".to_owned(),
            ));
        }
        let normalized_scopes = normalize_agent_scopes(scopes)?;
        let scopes_json = serde_json::to_string(&normalized_scopes)?;

        let id_hex = Uuid::new_v4().simple().to_string();
        let token_id = format!("tok-{}", &id_hex[..12]);
        let raw_token = generate_psv_raw_token();
        let token_prefix: String = raw_token.chars().take(12).collect();
        let token_hash = sha256_hex(raw_token.as_bytes());
        let created_at = now_utc_iso();

        self.with_write_tx(|conn| {
            conn.execute(
                "INSERT INTO agent_tokens(
                   id, label, token_prefix, token_hash, scopes_json, created_at, last_used_at, revoked_at
                 ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, NULL, NULL)",
                params![
                    token_id,
                    clean_label,
                    token_prefix,
                    token_hash,
                    scopes_json,
                    created_at
                ],
            )?;
            Ok(())
        })?;

        Ok(CreatedAgentToken {
            token: AgentTokenItem {
                id: token_id,
                label: clean_label,
                token_prefix,
                scopes: normalized_scopes,
                created_at,
                last_used_at: None,
                revoked_at: None,
            },
            raw_token,
        })
    }

    /// Lists all Agent token metadata records ordered newest-first (never exposing `token_hash`).
    pub fn list_agent_tokens(&self) -> StorageResult<Vec<AgentTokenItem>> {
        self.with_reader(|conn| {
            let mut stmt = conn.prepare(
                "SELECT id, label, token_prefix, scopes_json, created_at, last_used_at, revoked_at
                 FROM agent_tokens
                 ORDER BY created_at DESC, rowid DESC",
            )?;
            let rows = stmt.query_map([], row_to_agent_token_item)?;
            rows.collect::<Result<Vec<_>, _>>().map_err(Into::into)
        })
    }

    /// Verifies a `psv_...` raw Bearer token and checks an optional `required_scope`,
    /// returning `Ok(None)` when invalid, revoked, or missing `required_scope`.
    pub fn verify_agent_token(
        &self,
        raw_token: &str,
        required_scope: Option<&str>,
    ) -> StorageResult<Option<AgentTokenItem>> {
        let single;
        let scopes_slice: &[&str] = match required_scope {
            Some(s) if !s.trim().is_empty() => {
                single = [s];
                &single
            }
            _ => &[],
        };
        match self.verify_agent_token_scopes(raw_token, scopes_slice)? {
            Ok(item) => Ok(Some(item)),
            Err(_) => Ok(None),
        }
    }

    /// Verifies a `psv_...` raw Bearer token in constant time, enforces `required_scopes`,
    /// and throttles `last_used_at` updates to once every 30 seconds.
    pub fn verify_agent_token_scopes(
        &self,
        raw_token: &str,
        required_scopes: &[&str],
    ) -> StorageResult<Result<AgentTokenItem, AgentTokenVerifyError>> {
        let candidate = raw_token.trim();
        if !candidate.starts_with("psv_") || candidate.len() < 16 || candidate.len() > 200 {
            return Ok(Err(AgentTokenVerifyError::InvalidOrRevoked));
        }
        let candidate_hash = sha256_hex(candidate.as_bytes());

        let loaded: Option<(AgentTokenItem, String)> = self.with_reader(|conn| {
            conn.query_row(
                "SELECT id, label, token_prefix, scopes_json, created_at, last_used_at, revoked_at, token_hash
                 FROM agent_tokens
                 WHERE token_hash = ?1
                 LIMIT 1",
                params![candidate_hash],
                |r| {
                    let item = row_to_agent_token_item(r)?;
                    let stored_hash: String = r.get(7)?;
                    Ok((item, stored_hash))
                },
            )
            .optional()
            .map_err(Into::into)
        })?;

        let Some((mut item, stored_hash)) = loaded else {
            return Ok(Err(AgentTokenVerifyError::InvalidOrRevoked));
        };
        let hash_eq = stored_hash
            .as_bytes()
            .ct_eq(candidate_hash.as_bytes())
            .unwrap_u8()
            == 1;
        if !hash_eq || item.revoked_at.is_some() {
            return Ok(Err(AgentTokenVerifyError::InvalidOrRevoked));
        }

        let missing: Vec<String> = required_scopes
            .iter()
            .map(|s| s.trim())
            .filter(|s| !s.is_empty() && !item.scopes.iter().any(|g| g == s))
            .map(str::to_owned)
            .collect();
        if !missing.is_empty() {
            return Ok(Err(AgentTokenVerifyError::ScopeDenied {
                missing_scopes: missing,
            }));
        }

        let now = Utc::now();
        if should_touch_last_used(item.last_used_at.as_deref(), now) {
            let now_str = now.format("%Y-%m-%dT%H:%M:%S%.6f+00:00").to_string();
            let tok_id = item.id.clone();
            let now_clone = now_str.clone();
            let _ = self.with_write_tx(|conn| {
                conn.execute(
                    "UPDATE agent_tokens SET last_used_at = ?1 WHERE id = ?2 AND revoked_at IS NULL",
                    params![now_clone, tok_id],
                )?;
                Ok(())
            });
            item.last_used_at = Some(now_str);
        }

        Ok(Ok(item))
    }

    /// Idempotently revokes an Agent token by `token_id`, returning `None` if `token_id` does not exist.
    pub fn revoke_agent_token(&self, token_id: &str) -> StorageResult<Option<AgentTokenItem>> {
        let clean_id = token_id.trim();
        if clean_id.is_empty() {
            return Ok(None);
        }
        self.with_write_tx(|conn| {
            let existing = conn
                .query_row(
                    "SELECT id, label, token_prefix, scopes_json, created_at, last_used_at, revoked_at
                     FROM agent_tokens WHERE id = ?1 LIMIT 1",
                    params![clean_id],
                    row_to_agent_token_item,
                )
                .optional()?;
            let Some(mut item) = existing else {
                return Ok(None);
            };
            if item.revoked_at.is_none() {
                let ts = now_utc_iso();
                conn.execute(
                    "UPDATE agent_tokens SET revoked_at = ?1 WHERE id = ?2",
                    params![ts, clean_id],
                )?;
                item.revoked_at = Some(ts);
            }
            Ok(Some(item))
        })
    }
}
