//! Dual-leg Cascade hybrid retrieval (`FTS5` BM25 + `1-Bit POPCNT` Hamming coarse ranking
//! + float32 exact dot-product reranking + Reciprocal Rank Fusion).

use std::cmp::Ordering;
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::str::FromStr;

use pensieve_domain::MOBILE_SYNC_DEFAULT_OWNER;
use pensieve_memory::{
    build_fts_match_query, dot_product, heading_exact_boost, hybrid_fuse_score, l2_normalize,
    lexical_score, quantize_1bit, rank_1bit_candidates_bytes, tokenize_query, unpack_norm_vector,
    TextEmbedder, MAX_FTS_QUERY_TERMS, RRF_K0,
};
use rusqlite::types::Value as SqlValue;
use rusqlite::Connection;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::cascade_repo::{
    cascade_tables_ready_conn, CascadeUnitKind, DEFAULT_CASCADE_LEX_TOP_K,
    DEFAULT_CASCADE_VEC_TOP_K, MAX_EMBED_BATCH_PER_QUERY,
};
use crate::error::StorageResult;
use crate::pool::StorageEngine;

/// Configuration for [`StorageEngine::hybrid_search`] and [`StorageEngine::hybrid_search_with_embedder`].
#[derive(Debug, Clone)]
pub struct HybridSearchOptions {
    pub unit_kinds: Vec<CascadeUnitKind>,
    pub owner_id: Option<String>,
    pub model_id: Option<String>,
    pub query_embedding: Option<Vec<f64>>,
    pub lex_top_k: usize,
    pub vec_top_k: usize,
    pub kind_weights: BTreeMap<CascadeUnitKind, f64>,
    pub include_heading_boost: bool,
    pub min_vec_only_score: f64,
    pub vec_weight: f64,
    pub lex_weight: f64,
    pub rrf_weight: f64,
    pub rrf_k0: f64,
}

impl Default for HybridSearchOptions {
    fn default() -> Self {
        Self {
            unit_kinds: CascadeUnitKind::ALL.to_vec(),
            owner_id: Some(MOBILE_SYNC_DEFAULT_OWNER.to_owned()),
            model_id: None,
            query_embedding: None,
            lex_top_k: DEFAULT_CASCADE_LEX_TOP_K,
            vec_top_k: DEFAULT_CASCADE_VEC_TOP_K,
            kind_weights: BTreeMap::new(),
            include_heading_boost: false,
            min_vec_only_score: 0.15,
            vec_weight: 0.55,
            lex_weight: 0.30,
            rrf_weight: 0.15,
            rrf_k0: RRF_K0,
        }
    }
}

/// Ranked result from [`StorageEngine::hybrid_search`].
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HybridSearchHit {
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
    pub score: f64,
    pub lex_score: f64,
    pub vec_score: Option<f64>,
    pub first_pos: i64,
}

struct StoredCascadeUnit {
    owner_id: String,
    unit_kind: CascadeUnitKind,
    source_id: String,
    source_version: i64,
    chunk_index: i64,
    title: String,
    heading: String,
    body_text: String,
    metadata: Value,
    source_created_at: String,
}

fn query_fts_candidates(
    conn: &Connection,
    match_expr: &str,
    unit_kinds: &[CascadeUnitKind],
    owner_id: Option<&str>,
    top_k: usize,
) -> StorageResult<Vec<String>> {
    if match_expr.is_empty() || unit_kinds.is_empty() || top_k == 0 {
        return Ok(Vec::new());
    }
    let mut sql_vals = Vec::with_capacity(unit_kinds.len() + 3);
    sql_vals.push(SqlValue::Text(match_expr.to_owned()));
    let mut kind_ph = Vec::with_capacity(unit_kinds.len());
    for (idx, k) in unit_kinds.iter().enumerate() {
        kind_ph.push(format!("?{}", idx + 2));
        sql_vals.push(SqlValue::Text(k.as_str().to_owned()));
    }
    let mut next_idx = unit_kinds.len() + 2;
    let owner_clause = if let Some(owner) = owner_id {
        let c = format!("AND owner_id = ?{next_idx}");
        next_idx += 1;
        sql_vals.push(SqlValue::Text(owner.to_owned()));
        c
    } else {
        String::new()
    };
    let limit_ph = format!("?{next_idx}");
    sql_vals.push(SqlValue::Integer(i64::try_from(top_k).unwrap_or(64)));

    let sql = format!(
        "SELECT unit_id FROM memory_cascade_fts
         WHERE memory_cascade_fts MATCH ?1 AND unit_kind IN ({}) {owner_clause}
         ORDER BY bm25(memory_cascade_fts, 0.0, 0.0, 0.0, 2.0, 1.0) ASC
         LIMIT {limit_ph}",
        kind_ph.join(",")
    );
    let mut stmt = conn.prepare(&sql)?;
    let rows = stmt.query_map(rusqlite::params_from_iter(sql_vals), |r| {
        r.get::<_, String>(0)
    })?;
    rows.collect::<Result<Vec<_>, _>>().map_err(Into::into)
}

fn query_1bit_candidates(
    conn: &Connection,
    model_id: &str,
    unit_kinds: &[CascadeUnitKind],
    owner_id: Option<&str>,
) -> StorageResult<Vec<(String, usize, Vec<u8>)>> {
    let mut sql_vals = Vec::with_capacity(unit_kinds.len() + 2);
    sql_vals.push(SqlValue::Text(model_id.to_owned()));
    let mut kind_ph = Vec::with_capacity(unit_kinds.len());
    for (idx, k) in unit_kinds.iter().enumerate() {
        kind_ph.push(format!("?{}", idx + 2));
        sql_vals.push(SqlValue::Text(k.as_str().to_owned()));
    }
    let owner_clause = if let Some(owner) = owner_id {
        let idx = unit_kinds.len() + 2;
        sql_vals.push(SqlValue::Text(owner.to_owned()));
        format!("AND u.owner_id = ?{idx}")
    } else {
        String::new()
    };

    let sql = format!(
        "SELECT v.unit_id, v.dim, v.bits_blob
         FROM memory_cascade_vectors v
         JOIN memory_cascade_units u ON u.unit_id = v.unit_id
         WHERE v.model_id = ?1
           AND u.unit_kind IN ({})
           {owner_clause}
           AND v.content_hash = u.content_hash",
        kind_ph.join(",")
    );
    let mut stmt = conn.prepare(&sql)?;
    let rows = stmt.query_map(rusqlite::params_from_iter(sql_vals), |r| {
        let uid: String = r.get(0)?;
        let dim_i64: i64 = r.get(1)?;
        let bits: Vec<u8> = r.get(2)?;
        Ok((uid, usize::try_from(dim_i64).unwrap_or(0), bits))
    })?;
    rows.collect::<Result<Vec<_>, _>>().map_err(Into::into)
}

fn fetch_cascade_units_by_id(
    conn: &Connection,
    candidate_ids: &[String],
) -> StorageResult<HashMap<String, StoredCascadeUnit>> {
    let mut out = HashMap::with_capacity(candidate_ids.len());
    for chunk in candidate_ids.chunks(200) {
        let placeholders = (1..=chunk.len())
            .map(|i| format!("?{i}"))
            .collect::<Vec<_>>()
            .join(",");
        let sql = format!(
            "SELECT unit_id, owner_id, unit_kind, source_id, source_version, chunk_index,
                    title, heading, body_text, metadata_json, source_created_at
             FROM memory_cascade_units WHERE unit_id IN ({placeholders})"
        );
        let mut stmt = conn.prepare(&sql)?;
        let rows = stmt.query_map(rusqlite::params_from_iter(chunk.iter()), |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, String>(3)?,
                r.get::<_, i64>(4)?,
                r.get::<_, i64>(5)?,
                r.get::<_, String>(6)?,
                r.get::<_, String>(7)?,
                r.get::<_, String>(8)?,
                r.get::<_, String>(9)?,
                r.get::<_, String>(10)?,
            ))
        })?;
        for row in rows {
            let (
                uid,
                owner_id,
                kind_str,
                source_id,
                source_version,
                chunk_index,
                title,
                heading,
                body_text,
                meta_str,
                source_created_at,
            ) = row?;
            let Ok(unit_kind) = CascadeUnitKind::from_str(&kind_str) else {
                continue;
            };
            let metadata = serde_json::from_str::<Value>(&meta_str)
                .ok()
                .filter(Value::is_object)
                .unwrap_or_else(|| json!({}));
            out.insert(
                uid,
                StoredCascadeUnit {
                    owner_id,
                    unit_kind,
                    source_id,
                    source_version,
                    chunk_index,
                    title,
                    heading,
                    body_text,
                    metadata,
                    source_created_at,
                },
            );
        }
    }
    Ok(out)
}

fn fetch_norm_vectors_by_id(
    conn: &Connection,
    model_id: &str,
    candidate_ids: &[String],
) -> StorageResult<Vec<(String, usize, Vec<u8>)>> {
    let mut out = Vec::with_capacity(candidate_ids.len());
    for chunk in candidate_ids.chunks(200) {
        let placeholders = (2..=chunk.len() + 1)
            .map(|i| format!("?{i}"))
            .collect::<Vec<_>>()
            .join(",");
        let sql = format!(
            "SELECT unit_id, dim, norm_vector_blob
             FROM memory_cascade_vectors
             WHERE model_id = ?1 AND unit_id IN ({placeholders})"
        );
        let mut sql_vals = Vec::with_capacity(chunk.len() + 1);
        sql_vals.push(SqlValue::Text(model_id.to_owned()));
        for cid in chunk {
            sql_vals.push(SqlValue::Text(cid.clone()));
        }
        let mut stmt = conn.prepare(&sql)?;
        let rows = stmt.query_map(rusqlite::params_from_iter(sql_vals), |r| {
            let uid: String = r.get(0)?;
            let dim_i64: i64 = r.get(1)?;
            let blob: Vec<u8> = r.get(2)?;
            Ok((uid, usize::try_from(dim_i64).unwrap_or(0), blob))
        })?;
        for row in rows {
            out.push(row?);
        }
    }
    Ok(out)
}

impl StorageEngine {
    /// Lazily populates missing `memory_cascade_vectors` using `embedder`, encodes `query`,
    /// and executes dual-leg FTS5 + 1-Bit POPCNT + float32 + RRF [`StorageEngine::hybrid_search`].
    pub fn hybrid_search_with_embedder(
        &self,
        query: &str,
        options: &HybridSearchOptions,
        embedder: &dyn TextEmbedder,
    ) -> StorageResult<Vec<HybridSearchHit>> {
        let trimmed = query.trim();
        if trimmed.is_empty() || options.unit_kinds.is_empty() {
            return Ok(Vec::new());
        }
        let mut effective = options.clone();
        if embedder.available() {
            let _ = self.ensure_cascade_vectors(
                embedder,
                &options.unit_kinds,
                options.owner_id.as_deref(),
                MAX_EMBED_BATCH_PER_QUERY,
            )?;
            let q_slice: String = trimmed.chars().take(512).collect();
            if let Some(encoded) = embedder.encode(&[q_slice]) {
                if let Some(first) = encoded.into_iter().next() {
                    if !first.is_empty() {
                        effective.model_id = Some(embedder.model_id().to_owned());
                        effective.query_embedding = Some(first);
                    }
                }
            }
        }
        self.hybrid_search(trimmed, &effective)
    }

    /// Dual-leg hybrid retrieval over `memory_cascade_units`, `memory_cascade_fts`, and `memory_cascade_vectors`
    /// executing entirely on a consistent read-only WAL snapshot connection.
    pub fn hybrid_search(
        &self,
        query: &str,
        options: &HybridSearchOptions,
    ) -> StorageResult<Vec<HybridSearchHit>> {
        let normalized_query = query.trim();
        if normalized_query.is_empty() || options.unit_kinds.is_empty() {
            return Ok(Vec::new());
        }

        let query_tokens = tokenize_query(normalized_query);
        let query_lower = normalized_query.to_lowercase();
        let match_expr = build_fts_match_query(&query_tokens, MAX_FTS_QUERY_TERMS);
        let q_norm = options
            .query_embedding
            .as_deref()
            .map(l2_normalize)
            .filter(|v| !v.is_empty());

        self.with_reader(|conn| {
            if !cascade_tables_ready_conn(conn)? {
                return Ok(Vec::new());
            }

            let lex_ids = query_fts_candidates(
                conn,
                &match_expr,
                &options.unit_kinds,
                options.owner_id.as_deref(),
                options.lex_top_k,
            )?;
            let lex_rank_map: HashMap<String, usize> = lex_ids
                .iter()
                .enumerate()
                .map(|(idx, uid)| (uid.clone(), idx + 1))
                .collect();

            let mut vec_coarse_ids = Vec::new();
            if let (Some(ref q_vec), Some(ref model_id)) = (&q_norm, &options.model_id) {
                if options.vec_top_k > 0 {
                    let q_bits = quantize_1bit(q_vec);
                    let bit_candidates = query_1bit_candidates(
                        conn,
                        model_id,
                        &options.unit_kinds,
                        options.owner_id.as_deref(),
                    )?;
                    vec_coarse_ids =
                        rank_1bit_candidates_bytes(&q_bits, &bit_candidates, options.vec_top_k)
                            .into_iter()
                            .map(|(uid, _)| uid)
                            .collect();
                }
            }

            let mut candidate_ids = Vec::with_capacity(lex_ids.len() + vec_coarse_ids.len());
            let mut seen = BTreeSet::new();
            for uid in lex_ids.iter().chain(vec_coarse_ids.iter()) {
                if seen.insert(uid.clone()) {
                    candidate_ids.push(uid.clone());
                }
            }
            if candidate_ids.is_empty() {
                return Ok(Vec::new());
            }

            let unit_map = fetch_cascade_units_by_id(conn, &candidate_ids)?;
            if unit_map.is_empty() {
                return Ok(Vec::new());
            }

            let mut exact_vec_scores: HashMap<String, f64> = HashMap::new();
            let mut vec_rank_map: HashMap<String, usize> = HashMap::new();
            if let (Some(ref q_vec), Some(ref model_id)) = (&q_norm, &options.model_id) {
                for (uid, dim, blob) in fetch_norm_vectors_by_id(conn, model_id, &candidate_ids)? {
                    let unpacked = unpack_norm_vector(&blob, dim);
                    if unpacked.len() == q_vec.len() {
                        exact_vec_scores.insert(uid, dot_product(q_vec, &unpacked));
                    }
                }
                let mut sorted_vec: Vec<(&String, f64)> =
                    exact_vec_scores.iter().map(|(k, &v)| (k, v)).collect();
                sorted_vec.sort_by(|a, b| {
                    b.1.partial_cmp(&a.1)
                        .unwrap_or(Ordering::Equal)
                        .then_with(|| a.0.cmp(b.0))
                });
                for (idx, (uid, _)) in sorted_vec.into_iter().enumerate() {
                    vec_rank_map.insert(uid.clone(), idx + 1);
                }
            }

            let mut hits = Vec::new();
            for uid in &candidate_ids {
                let Some(unit) = unit_map.get(uid) else {
                    continue;
                };
                let searchable = if !unit.heading.is_empty() && unit.heading != unit.title {
                    format!("{}\n{}\n{}", unit.title, unit.heading, unit.body_text)
                } else {
                    format!("{}\n{}", unit.title, unit.body_text)
                };
                let (mut lex_s, first_pos) = lexical_score(&query_tokens, &searchable);
                if options.include_heading_boost {
                    lex_s += heading_exact_boost(&query_lower, &unit.title, &unit.heading);
                }
                let vec_s = exact_vec_scores.get(uid).copied();
                if vec_s.is_none() && lex_s <= 0.0 {
                    continue;
                }

                let kind_weight = options
                    .kind_weights
                    .get(&unit.unit_kind)
                    .copied()
                    .unwrap_or(1.0);
                let final_score = hybrid_fuse_score(
                    vec_s,
                    lex_s,
                    vec_rank_map.get(uid).copied(),
                    lex_rank_map.get(uid).copied(),
                    kind_weight,
                    options.vec_weight,
                    options.lex_weight,
                    options.rrf_weight,
                    options.rrf_k0,
                );
                if vec_s.is_some() && lex_s <= 0.0 && final_score < options.min_vec_only_score {
                    continue;
                }

                hits.push(HybridSearchHit {
                    unit_id: uid.clone(),
                    owner_id: unit.owner_id.clone(),
                    unit_kind: unit.unit_kind,
                    source_id: unit.source_id.clone(),
                    source_version: unit.source_version,
                    chunk_index: unit.chunk_index,
                    title: unit.title.clone(),
                    heading: unit.heading.clone(),
                    body_text: unit.body_text.clone(),
                    metadata: unit.metadata.clone(),
                    source_created_at: unit.source_created_at.clone(),
                    score: final_score,
                    lex_score: lex_s,
                    vec_score: vec_s,
                    first_pos,
                });
            }

            hits.sort_by(|a, b| {
                b.score
                    .partial_cmp(&a.score)
                    .unwrap_or(Ordering::Equal)
                    .then_with(|| b.source_created_at.cmp(&a.source_created_at))
                    .then_with(|| b.unit_id.cmp(&a.unit_id))
            });
            Ok(hits)
        })
    }
}
