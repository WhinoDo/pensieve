//! Session token persistence (`sessions` table: create, validate with automatic expiry cleanup, delete).

use chrono::{DateTime, Duration, Utc};
use rusqlite::{params, OptionalExtension};
use serde::{Deserialize, Serialize};
use uuid::Uuid;

use crate::error::StorageResult;
use crate::pool::StorageEngine;

/// Persisted user authentication session row.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SessionRecord {
    pub token: String,
    pub created_at: String,
    pub expires_at: String,
}

fn is_expired(expires_at: &str, now: DateTime<Utc>) -> bool {
    if let Ok(parsed) = DateTime::parse_from_rfc3339(expires_at) {
        parsed.with_timezone(&Utc) <= now
    } else {
        let now_str = now.format("%Y-%m-%dT%H:%M:%S%.6f+00:00").to_string();
        expires_at <= now_str.as_str()
    }
}

impl StorageEngine {
    /// Creates a new session token with `ttl_seconds` lifetime and persists it to `sessions`.
    pub fn create_session(&self, ttl_seconds: i64) -> StorageResult<SessionRecord> {
        let token = Uuid::new_v4().simple().to_string();
        let created = Utc::now();
        let expires = created + Duration::seconds(ttl_seconds);
        let created_at = created.format("%Y-%m-%dT%H:%M:%S%.6f+00:00").to_string();
        let expires_at = expires.format("%Y-%m-%dT%H:%M:%S%.6f+00:00").to_string();

        self.with_write_tx(|conn| {
            conn.execute(
                "INSERT INTO sessions(token, created_at, expires_at) VALUES (?1, ?2, ?3)",
                params![token, created_at, expires_at],
            )?;
            Ok(())
        })?;

        Ok(SessionRecord {
            token,
            created_at,
            expires_at,
        })
    }

    /// Validates `token` against `sessions` using the read-only snapshot pool.
    ///
    /// If an expired session row is found, it is deleted on the writer connection and `Ok(false)` is returned.
    pub fn validate_session(&self, token: &str) -> StorageResult<bool> {
        if token.is_empty() {
            return Ok(false);
        }
        let expires_opt: Option<String> = self.with_reader(|conn| {
            conn.query_row(
                "SELECT expires_at FROM sessions WHERE token = ?1",
                params![token],
                |row| row.get(0),
            )
            .optional()
            .map_err(Into::into)
        })?;

        let Some(expires_at) = expires_opt else {
            return Ok(false);
        };

        if is_expired(&expires_at, Utc::now()) {
            let _ = self.delete_session(token)?;
            return Ok(false);
        }

        Ok(true)
    }

    /// Deletes a session token from `sessions`, returning `true` if a row was removed.
    pub fn delete_session(&self, token: &str) -> StorageResult<bool> {
        if token.is_empty() {
            return Ok(false);
        }
        self.with_write_tx(|conn| {
            let removed = conn.execute("DELETE FROM sessions WHERE token = ?1", params![token])?;
            Ok(removed > 0)
        })
    }
}
