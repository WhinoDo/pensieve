//! Cascade unified derived memory index write & maintenance repository
//! (`memory_cascade_units`, `memory_cascade_fts`, `memory_cascade_vectors`).

use std::collections::{BTreeSet, HashMap};
use std::fmt;
use std::str::FromStr;

use pensieve_domain::{canonical_json, content_hash_32, MOBILE_SYNC_DEFAULT_OWNER};
use pensieve_memory::{
    l2_normalize, pack_norm_vector, quantize_1bit, tokenize_for_fts, TextEmbedder,
    MAX_FTS_SOURCE_CHARS,
};
use rusqlite::types::Value as SqlValue;
use rusqlite::{params, Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

pub use crate::cascade_search::{HybridSearchHit, HybridSearchOptions};
use crate::error::{StorageError, StorageResult};
use crate::migrations::{now_utc_iso, table_exists};
use crate::pool::StorageEngine;

pub const DEFAULT_CASCADE_LEX_TOP_K: usize = 64;
pub const DEFAULT_CASCADE_VEC_TOP_K: usize = 64;
pub const MAX_EMBED_BATCH_PER_QUERY: usize = 128;

/// Allowed `unit_kind` discriminator values in `memory_cascade_units`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CascadeUnitKind {
    DatasetItem,
    DiaryChunk,
    InboxChunk,
    MemoryIndex,
}

impl CascadeUnitKind {
    pub const ALL: [Self; 4] = [
        Self::DatasetItem,
        Self::DiaryChunk,
        Self::InboxChunk,
        Self::MemoryIndex,
    ];

    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::DatasetItem => "dataset_item",
            Self::DiaryChunk => "diary_chunk",
            Self::InboxChunk => "inbox_chunk",
            Self::MemoryIndex => "memory_index",
        }
    }
}

impl fmt::Display for CascadeUnitKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for CascadeUnitKind {
    type Err = StorageError;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s {
            "dataset_item" => Ok(Self::DatasetItem),
            "diary_chunk" => Ok(Self::DiaryChunk),
            "inbox_chunk" => Ok(Self::InboxChunk),
            "memory_index" => Ok(Self::MemoryIndex),
            other => Err(StorageError::BadRequest(format!(
                "不支持的 Cascade 单元类型：{other}"
            ))),
        }
    }
}

/// Input unit for [`StorageEngine::upsert_cascade_units`].
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CascadeUnitInput {
    pub unit_id: String,
    pub owner_id: String,
    pub unit_kind: CascadeUnitKind,
    pub source_id: String,
    pub source_version: i64,
    pub chunk_index: i64,
    pub title: String,
    pub heading: String,
    pub body_text: String,
    pub metadata: Value,
    pub source_created_at: String,
    /// Optional pre-computed embedding `(model_id, raw_or_normalized_vector)`.
    pub embedding: Option<(String, Vec<f64>)>,
}

impl CascadeUnitInput {
    #[must_use]
    pub fn new(
        unit_id: impl Into<String>,
        unit_kind: CascadeUnitKind,
        source_id: impl Into<String>,
        title: impl Into<String>,
        heading: impl Into<String>,
        body_text: impl Into<String>,
    ) -> Self {
        Self {
            unit_id: unit_id.into(),
            owner_id: MOBILE_SYNC_DEFAULT_OWNER.to_owned(),
            unit_kind,
            source_id: source_id.into(),
            source_version: 1,
            chunk_index: 0,
            title: title.into(),
            heading: heading.into(),
            body_text: body_text.into(),
            metadata: json!({}),
            source_created_at: String::new(),
            embedding: None,
        }
    }

    #[must_use]
    pub fn with_embedding(mut self, model_id: impl Into<String>, vector: Vec<f64>) -> Self {
        self.embedding = Some((model_id.into(), vector));
        self
    }

    #[must_use]
    pub fn content_hash(&self) -> String {
        content_hash_32(&format!(
            "{}|{}|{}|{}|{}|{}",
            self.unit_kind.as_str(),
            self.source_id,
            self.source_version,
            self.title,
            self.heading,
            self.body_text
        ))
    }

    #[must_use]
    pub fn embed_text(&self) -> String {
        compose_embed_text(&self.title, &self.heading, &self.body_text)
    }
}

/// Statistics returned by [`StorageEngine::upsert_cascade_units`].
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct CascadeUpsertStats {
    pub upserted: usize,
    pub unchanged: usize,
    pub metadata_updated: usize,
    pub vectors_upserted: usize,
}

pub(crate) fn compose_embed_text(title: &str, heading: &str, body: &str) -> String {
    let (t, h, b) = (title.trim(), heading.trim(), body.trim());
    let mut parts = Vec::with_capacity(3);
    if !t.is_empty() {
        parts.push(t);
    }
    if !h.is_empty() && h != t {
        parts.push(h);
    }
    if !b.is_empty() {
        parts.push(b);
    }
    parts.join(" ").chars().take(512).collect()
}

pub(crate) fn cascade_tables_ready_conn(conn: &Connection) -> StorageResult<bool> {
    Ok(table_exists(conn, "memory_cascade_units")?
        && table_exists(conn, "memory_cascade_fts")?
        && table_exists(conn, "memory_cascade_vectors")?)
}

pub(crate) fn delete_cascade_unit_ids_in_tx(
    conn: &Connection,
    unit_ids: &[String],
) -> StorageResult<usize> {
    if unit_ids.is_empty() || !cascade_tables_ready_conn(conn)? {
        return Ok(0);
    }
    let mut removed = 0usize;
    for chunk in unit_ids.chunks(200) {
        let placeholders = (1..=chunk.len())
            .map(|i| format!("?{i}"))
            .collect::<Vec<_>>()
            .join(",");
        let params_iter = || rusqlite::params_from_iter(chunk.iter());
        conn.execute(
            &format!("DELETE FROM memory_cascade_fts WHERE unit_id IN ({placeholders})"),
            params_iter(),
        )?;
        conn.execute(
            &format!("DELETE FROM memory_cascade_vectors WHERE unit_id IN ({placeholders})"),
            params_iter(),
        )?;
        removed += conn.execute(
            &format!("DELETE FROM memory_cascade_units WHERE unit_id IN ({placeholders})"),
            params_iter(),
        )?;
    }
    Ok(removed)
}

pub(crate) fn delete_cascade_sources_in_tx(
    conn: &Connection,
    unit_kind: &str,
    source_ids: &[String],
) -> StorageResult<usize> {
    if source_ids.is_empty() || !cascade_tables_ready_conn(conn)? {
        return Ok(0);
    }
    let mut unit_ids = Vec::new();
    for chunk in source_ids.chunks(200) {
        let placeholders = (2..=chunk.len() + 1)
            .map(|i| format!("?{i}"))
            .collect::<Vec<_>>()
            .join(",");
        let sql = format!(
            "SELECT unit_id FROM memory_cascade_units WHERE unit_kind = ?1 AND source_id IN ({placeholders})"
        );
        let mut sql_vals = Vec::with_capacity(chunk.len() + 1);
        sql_vals.push(SqlValue::Text(unit_kind.to_owned()));
        for sid in chunk {
            sql_vals.push(SqlValue::Text(sid.clone()));
        }
        let mut stmt = conn.prepare(&sql)?;
        let rows = stmt.query_map(rusqlite::params_from_iter(sql_vals), |r| {
            r.get::<_, String>(0)
        })?;
        for uid in rows {
            unit_ids.push(uid?);
        }
    }
    delete_cascade_unit_ids_in_tx(conn, &unit_ids)
}

pub(crate) fn upsert_single_vector_in_tx(
    conn: &Connection,
    unit_id: &str,
    model_id: &str,
    raw_vec: &[f64],
    content_hash: &str,
    now: &str,
) -> StorageResult<bool> {
    let norm = l2_normalize(raw_vec);
    if norm.is_empty() || model_id.trim().is_empty() {
        return Ok(false);
    }
    let dim = i64::try_from(norm.len()).unwrap_or(0);
    if dim <= 0 {
        return Ok(false);
    }
    let bits = quantize_1bit(&norm);
    let norm_blob = pack_norm_vector(&norm);
    conn.execute(
        "INSERT INTO memory_cascade_vectors(
           unit_id, model_id, dim, bits_blob, norm_vector_blob, content_hash, updated_at
         ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)
         ON CONFLICT(unit_id, model_id) DO UPDATE SET
           dim = excluded.dim,
           bits_blob = excluded.bits_blob,
           norm_vector_blob = excluded.norm_vector_blob,
           content_hash = excluded.content_hash,
           updated_at = excluded.updated_at",
        params![unit_id, model_id, dim, bits, norm_blob, content_hash, now],
    )?;
    Ok(true)
}

impl StorageEngine {
    /// Idempotently upserts Cascade memory units, FTS5 tokens, and optional 1-bit + float32 vectors.
    pub fn upsert_cascade_units(
        &self,
        units: &[CascadeUnitInput],
    ) -> StorageResult<CascadeUpsertStats> {
        if units.is_empty() {
            return Ok(CascadeUpsertStats::default());
        }

        self.with_write_tx(|conn| {
            if !cascade_tables_ready_conn(conn)? {
                return Ok(CascadeUpsertStats::default());
            }

            let mut existing_rows: HashMap<String, (String, String, String)> = HashMap::new();
            let all_ids: Vec<&str> = units.iter().map(|u| u.unit_id.as_str()).collect();
            for chunk in all_ids.chunks(200) {
                let placeholders = (1..=chunk.len())
                    .map(|i| format!("?{i}"))
                    .collect::<Vec<_>>()
                    .join(",");
                let sql = format!(
                    "SELECT unit_id, content_hash, metadata_json, source_created_at
                     FROM memory_cascade_units WHERE unit_id IN ({placeholders})"
                );
                let mut stmt = conn.prepare(&sql)?;
                let rows = stmt.query_map(rusqlite::params_from_iter(chunk.iter()), |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                        r.get::<_, String>(3)?,
                    ))
                })?;
                for row in rows {
                    let (uid, ch, meta, created) = row?;
                    existing_rows.insert(uid, (ch, meta, created));
                }
            }

            let now = now_utc_iso();
            let mut stats = CascadeUpsertStats::default();

            for unit in units {
                let hash = unit.content_hash();
                let meta_json = if unit.metadata.is_object() {
                    canonical_json(&unit.metadata)?
                } else {
                    "{}".to_owned()
                };

                if let Some((prev_hash, prev_meta, prev_created)) = existing_rows.get(&unit.unit_id)
                {
                    if *prev_hash == hash {
                        let prev_meta_canon = serde_json::from_str::<Value>(prev_meta)
                            .ok()
                            .filter(Value::is_object)
                            .and_then(|v| canonical_json(&v).ok())
                            .unwrap_or_else(|| prev_meta.clone());
                        let target_created = if unit.source_created_at.is_empty() {
                            if prev_created.is_empty() {
                                &now
                            } else {
                                prev_created.as_str()
                            }
                        } else {
                            unit.source_created_at.as_str()
                        };

                        if prev_meta_canon == meta_json && prev_created == target_created {
                            stats.unchanged += 1;
                        } else {
                            conn.execute(
                                "UPDATE memory_cascade_units
                                 SET metadata_json = ?1, source_created_at = ?2, updated_at = ?3
                                 WHERE unit_id = ?4",
                                params![meta_json, target_created, now, unit.unit_id],
                            )?;
                            stats.metadata_updated += 1;
                        }

                        if let Some((ref model_id, ref vec)) = unit.embedding {
                            if upsert_single_vector_in_tx(
                                conn,
                                &unit.unit_id,
                                model_id,
                                vec,
                                &hash,
                                &now,
                            )? {
                                stats.vectors_upserted += 1;
                            }
                        }
                        continue;
                    }
                }

                let created_at = if unit.source_created_at.is_empty() {
                    &now
                } else {
                    unit.source_created_at.as_str()
                };
                conn.execute(
                    "INSERT INTO memory_cascade_units(
                       unit_id, owner_id, unit_kind, source_id, source_version, chunk_index,
                       title, heading, body_text, metadata_json, content_hash,
                       source_created_at, updated_at
                     ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13)
                     ON CONFLICT(unit_id) DO UPDATE SET
                       owner_id = excluded.owner_id,
                       unit_kind = excluded.unit_kind,
                       source_id = excluded.source_id,
                       source_version = excluded.source_version,
                       chunk_index = excluded.chunk_index,
                       title = excluded.title,
                       heading = excluded.heading,
                       body_text = excluded.body_text,
                       metadata_json = excluded.metadata_json,
                       content_hash = excluded.content_hash,
                       source_created_at = excluded.source_created_at,
                       updated_at = excluded.updated_at",
                    params![
                        unit.unit_id,
                        unit.owner_id,
                        unit.unit_kind.as_str(),
                        unit.source_id,
                        unit.source_version,
                        unit.chunk_index,
                        unit.title,
                        unit.heading,
                        unit.body_text,
                        meta_json,
                        hash,
                        created_at,
                        now
                    ],
                )?;

                conn.execute(
                    "DELETE FROM memory_cascade_fts WHERE unit_id = ?1",
                    params![unit.unit_id],
                )?;
                let title_tokens = tokenize_for_fts(
                    &format!("{} {}", unit.title, unit.heading),
                    MAX_FTS_SOURCE_CHARS,
                );
                let body_tokens = tokenize_for_fts(&unit.body_text, MAX_FTS_SOURCE_CHARS);
                conn.execute(
                    "INSERT INTO memory_cascade_fts(
                       unit_id, owner_id, unit_kind, title_tokens, body_tokens
                     ) VALUES (?1, ?2, ?3, ?4, ?5)",
                    params![
                        unit.unit_id,
                        unit.owner_id,
                        unit.unit_kind.as_str(),
                        title_tokens,
                        body_tokens
                    ],
                )?;

                conn.execute(
                    "DELETE FROM memory_cascade_vectors WHERE unit_id = ?1 AND content_hash <> ?2",
                    params![unit.unit_id, hash],
                )?;

                if let Some((ref model_id, ref vec)) = unit.embedding {
                    if upsert_single_vector_in_tx(conn, &unit.unit_id, model_id, vec, &hash, &now)?
                    {
                        stats.vectors_upserted += 1;
                    }
                }
                stats.upserted += 1;
            }

            Ok(stats)
        })
    }

    /// Deletes Cascade units, FTS5 entries, and vector rows by `unit_id` in child-first order.
    pub fn delete_cascade_units<S: AsRef<str>>(&self, unit_ids: &[S]) -> StorageResult<usize> {
        let mut seen = BTreeSet::new();
        let mut unique = Vec::new();
        for id in unit_ids {
            let s = id.as_ref();
            if !s.is_empty() && seen.insert(s.to_owned()) {
                unique.push(s.to_owned());
            }
        }
        if unique.is_empty() {
            return Ok(0);
        }
        self.with_write_tx(|conn| delete_cascade_unit_ids_in_tx(conn, &unique))
    }

    pub(crate) fn ensure_cascade_vectors(
        &self,
        embedder: &dyn TextEmbedder,
        unit_kinds: &[CascadeUnitKind],
        owner_id: Option<&str>,
        max_encode: usize,
    ) -> StorageResult<usize> {
        if !embedder.available() || unit_kinds.is_empty() || max_encode == 0 {
            return Ok(0);
        }
        let model_id = embedder.model_id().to_owned();

        let missing: Vec<(String, String, String, String, String)> = self.with_reader(|conn| {
            if !cascade_tables_ready_conn(conn)? {
                return Ok(Vec::new());
            }
            let mut sql_vals = vec![SqlValue::Text(model_id.clone())];
            let mut kind_ph = Vec::with_capacity(unit_kinds.len());
            for (idx, k) in unit_kinds.iter().enumerate() {
                kind_ph.push(format!("?{}", idx + 2));
                sql_vals.push(SqlValue::Text(k.as_str().to_owned()));
            }
            let mut next_idx = unit_kinds.len() + 2;
            let owner_clause = if let Some(owner) = owner_id {
                let c = format!("AND u.owner_id = ?{next_idx}");
                next_idx += 1;
                sql_vals.push(SqlValue::Text(owner.to_owned()));
                c
            } else {
                String::new()
            };
            let limit_ph = format!("?{next_idx}");
            sql_vals.push(SqlValue::Integer(i64::try_from(max_encode).unwrap_or(128)));

            let sql = format!(
                "SELECT u.unit_id, u.title, u.heading, u.body_text, u.content_hash
                 FROM memory_cascade_units u
                 LEFT JOIN memory_cascade_vectors v
                   ON v.unit_id = u.unit_id AND v.model_id = ?1
                 WHERE u.unit_kind IN ({})
                   {owner_clause}
                   AND (v.unit_id IS NULL OR v.content_hash <> u.content_hash)
                 ORDER BY u.source_created_at DESC, u.unit_id ASC
                 LIMIT {limit_ph}",
                kind_ph.join(",")
            );
            let mut stmt = conn.prepare(&sql)?;
            let rows = stmt.query_map(rusqlite::params_from_iter(sql_vals), |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                    r.get::<_, String>(4)?,
                ))
            })?;
            rows.collect::<Result<Vec<_>, _>>().map_err(Into::into)
        })?;

        if missing.is_empty() {
            return Ok(0);
        }

        let embed_strings: Vec<String> = missing
            .iter()
            .map(|(_, t, h, b, _)| compose_embed_text(t, h, b))
            .collect();
        let Some(encoded) = embedder.encode(&embed_strings) else {
            return Ok(0);
        };
        if encoded.len() != missing.len() {
            return Ok(0);
        }

        self.with_write_tx(|conn| {
            let now = now_utc_iso();
            let mut written = 0usize;
            for ((uid, _, _, _, ch), vec) in missing.iter().zip(encoded.iter()) {
                let still_same: Option<i64> = conn
                    .query_row(
                        "SELECT 1 FROM memory_cascade_units WHERE unit_id = ?1 AND content_hash = ?2",
                        params![uid, ch],
                        |r| r.get(0),
                    )
                    .optional()?;
                if still_same.is_some()
                    && upsert_single_vector_in_tx(conn, uid, &model_id, vec, ch, &now)?
                {
                    written += 1;
                }
            }
            Ok(written)
        })
    }
}
