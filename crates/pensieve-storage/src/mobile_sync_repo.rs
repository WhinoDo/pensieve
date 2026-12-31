//! Mobile-sync capabilities discovery (`pensieve-mobile-sync/1`) and atomic in-transaction
//! sync entity change recording (`sync_entity_registry`, `sync_entity_details`, `sync_entity_sources`,
//! `sync_changes`, `sync_projection`, `sync_detail_expectations`, `sync_date_generations`, `sync_metadata`).

use pensieve_domain::{
    canonical_json, sha256_hex, MobileSyncLimits, FROZEN_MOBILE_SYNC_LIMITS,
    MOBILE_SYNC_CONTRACT_VERSION, MOBILE_SYNC_DEFAULT_OWNER,
};
use rusqlite::{params, Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use uuid::Uuid;

use crate::error::{StorageError, StorageResult};
use crate::migrations::now_utc_iso;
use crate::pool::{ensure_sync_metadata_baseline, StorageEngine};

/// Inline wire projection byte ceiling (`64 KiB`) from `server/sync/details.py::INLINE_MAX_BYTES`.
const PROJECTION_INLINE_MAX_BYTES: usize = 64 * 1024;

/// Frozen operation features advertised by `/api/mobile-sync/capabilities` (`server/sync/schema.py::FEATURES`).
pub const MOBILE_SYNC_FEATURES: [&str; 11] = [
    "save_draft",
    "capture",
    "judgment_answer",
    "judgment_review",
    "question_answer",
    "candidate_review",
    "item_supersede",
    "item_revoke",
    "diary_withdraw",
    "diary_purge",
    "dataset_export_create",
];

/// Typed representation of `/api/mobile-sync/capabilities`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct MobileSyncCapabilities {
    pub contract_version: String,
    pub server_id: String,
    pub owner_id: String,
    pub epoch: String,
    pub limits: MobileSyncLimits,
    pub features: Vec<String>,
}

fn base64url_no_pad(input: &[u8]) -> String {
    const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    let mut out = String::with_capacity((input.len() * 4).div_ceil(3));
    let mut i = 0;
    while i + 3 <= input.len() {
        let n =
            (u32::from(input[i]) << 16) | (u32::from(input[i + 1]) << 8) | u32::from(input[i + 2]);
        out.push(ALPHABET[((n >> 18) & 0x3f) as usize] as char);
        out.push(ALPHABET[((n >> 12) & 0x3f) as usize] as char);
        out.push(ALPHABET[((n >> 6) & 0x3f) as usize] as char);
        out.push(ALPHABET[(n & 0x3f) as usize] as char);
        i += 3;
    }
    let rem = input.len() - i;
    if rem == 1 {
        let n = u32::from(input[i]) << 16;
        out.push(ALPHABET[((n >> 18) & 0x3f) as usize] as char);
        out.push(ALPHABET[((n >> 12) & 0x3f) as usize] as char);
    } else if rem == 2 {
        let n = (u32::from(input[i]) << 16) | (u32::from(input[i + 1]) << 8);
        out.push(ALPHABET[((n >> 18) & 0x3f) as usize] as char);
        out.push(ALPHABET[((n >> 12) & 0x3f) as usize] as char);
        out.push(ALPHABET[((n >> 6) & 0x3f) as usize] as char);
    }
    out
}

/// Computes an opaque versioned detail reference matching `server/sync/details.py::make_detail_ref`.
pub fn make_detail_ref(
    entity_type: &str,
    entity_id: &str,
    entity_version: i64,
) -> StorageResult<String> {
    let payload = canonical_json(&json!([entity_type, entity_id, entity_version]))?;
    Ok(format!("d.{}", base64url_no_pad(payload.as_bytes())))
}

/// Computes the next monotonic date generation for `(owner_id, diary_date)` (`next_date_generation`).
pub(crate) fn next_date_generation_in_tx(
    conn: &Connection,
    owner_id: &str,
    diary_date: &str,
) -> StorageResult<i64> {
    let existing_gen: Option<i64> = conn
        .query_row(
            "SELECT generation FROM sync_date_generations WHERE owner_id=?1 AND diary_date=?2",
            params![owner_id, diary_date],
            |r| r.get(0),
        )
        .optional()?;
    let tomb_gen: Option<i64> = conn
        .query_row(
            "SELECT MAX(diary_generation) FROM sync_entity_registry
             WHERE owner_id=?1 AND lifecycle='deleted' AND diary_date=?2",
            params![owner_id, diary_date],
            |r| r.get::<_, Option<i64>>(0),
        )
        .optional()?
        .flatten();
    let current = existing_gen.unwrap_or(0).max(tomb_gen.unwrap_or(0));
    Ok(current + 1)
}

pub(crate) fn current_date_generation_in_tx(
    conn: &Connection,
    owner_id: &str,
    diary_date: &str,
) -> StorageResult<i64> {
    let gen_opt: Option<i64> = conn
        .query_row(
            "SELECT generation FROM sync_date_generations WHERE owner_id=?1 AND diary_date=?2",
            params![owner_id, diary_date],
            |r| r.get(0),
        )
        .optional()?;
    Ok(gen_opt.unwrap_or(1))
}

pub(crate) fn current_entity_version_conn(
    conn: &Connection,
    entity_type: &str,
    entity_id: &str,
) -> StorageResult<i64> {
    let ver: Option<i64> = conn
        .query_row(
            "SELECT entity_version FROM sync_entity_registry
             WHERE owner_id=?1 AND entity_type=?2 AND entity_id=?3",
            params![MOBILE_SYNC_DEFAULT_OWNER, entity_type, entity_id],
            |r| r.get(0),
        )
        .optional()?;
    Ok(ver.unwrap_or(0))
}

/// Parameters for recording a single entity upsert into the transaction's sync change group.
pub(crate) struct SyncUpsertRecord<'a> {
    pub entity_type: &'a str,
    pub entity_id: &'a str,
    pub lifecycle: &'a str,
    pub detail: Value,
    pub wire_projection: Value,
    pub sources: &'a [(&'a str, &'a str)],
    pub diary_date: Option<&'a str>,
    pub diary_generation: Option<i64>,
}

/// Per-transaction sync change group ensuring atomic `group_id` / `group_size` accounting
/// across multi-entity writes (`diary` + `draft` + `revision`).
pub(crate) struct SyncTxJournal {
    owner_id: String,
    group_id: String,
    epoch: String,
    seqs: Vec<i64>,
}

impl SyncTxJournal {
    pub fn begin(conn: &Connection) -> StorageResult<Self> {
        ensure_sync_metadata_baseline(conn)?;
        let (owner_id, epoch): (String, String) = conn.query_row(
            "SELECT owner_id, epoch FROM sync_metadata WHERE id = 1",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )?;
        Ok(Self {
            owner_id,
            group_id: format!("grp-{}", Uuid::new_v4().simple()),
            epoch,
            seqs: Vec::new(),
        })
    }

    pub fn next_entity_version(
        &self,
        conn: &Connection,
        entity_type: &str,
        entity_id: &str,
    ) -> StorageResult<i64> {
        let cur: Option<i64> = conn
            .query_row(
                "SELECT entity_version FROM sync_entity_registry
                 WHERE owner_id=?1 AND entity_type=?2 AND entity_id=?3",
                params![self.owner_id, entity_type, entity_id],
                |r| r.get(0),
            )
            .optional()?;
        Ok(cur.unwrap_or(0) + 1)
    }

    pub fn record_upsert(
        &mut self,
        conn: &Connection,
        rec: SyncUpsertRecord<'_>,
    ) -> StorageResult<(i64, i64)> {
        let now = now_utc_iso();
        let reg_row: Option<(i64, Option<i64>)> = conn
            .query_row(
                "SELECT entity_version, diary_generation FROM sync_entity_registry
                 WHERE owner_id=?1 AND entity_type=?2 AND entity_id=?3",
                params![self.owner_id, rec.entity_type, rec.entity_id],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()?;

        let entity_version = reg_row.map(|(v, _)| v).unwrap_or(0) + 1;
        let resolved_generation = match rec.diary_generation {
            Some(g) => Some(g),
            None => match rec.diary_date {
                Some(d) => Some(current_date_generation_in_tx(conn, &self.owner_id, d)?),
                None => reg_row.and_then(|(_, g)| g),
            },
        };

        self.capture_sparse_preimages(conn, rec.entity_type, rec.entity_id, &now)?;

        // 1. Store immutable versioned detail & provenance edges.
        let detail_text = canonical_json(&rec.detail)?;
        let detail_bytes = i64::try_from(detail_text.len()).unwrap_or(i64::MAX);
        let detail_hash = sha256_hex(detail_text.as_bytes());
        conn.execute(
            "INSERT INTO sync_entity_details(
               owner_id, entity_type, entity_id, entity_version, lifecycle,
               detail_json, detail_bytes, detail_hash, captured_at
             ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)
             ON CONFLICT(owner_id, entity_type, entity_id, entity_version) DO UPDATE SET
               lifecycle=excluded.lifecycle,
               detail_json=excluded.detail_json,
               detail_bytes=excluded.detail_bytes,
               detail_hash=excluded.detail_hash,
               captured_at=excluded.captured_at",
            params![
                self.owner_id,
                rec.entity_type,
                rec.entity_id,
                entity_version,
                rec.lifecycle,
                detail_text,
                detail_bytes,
                detail_hash,
                now
            ],
        )?;
        conn.execute(
            "DELETE FROM sync_entity_sources
             WHERE owner_id=?1 AND entity_type=?2 AND entity_id=?3 AND entity_version=?4",
            params![
                self.owner_id,
                rec.entity_type,
                rec.entity_id,
                entity_version
            ],
        )?;
        for &(src_type, src_id) in rec.sources {
            if !src_id.is_empty() {
                conn.execute(
                    "INSERT OR IGNORE INTO sync_entity_sources(
                       owner_id, entity_type, entity_id, entity_version, source_type, source_id
                     ) VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
                    params![
                        self.owner_id,
                        rec.entity_type,
                        rec.entity_id,
                        entity_version,
                        src_type,
                        src_id
                    ],
                )?;
            }
        }

        // 2. Encode wire projection with 64 KiB inline threshold.
        let proj_full = canonical_json(&rec.wire_projection)?;
        let proj_hash = sha256_hex(proj_full.as_bytes());
        let proj_inline = (proj_full.len() <= PROJECTION_INLINE_MAX_BYTES).then_some(proj_full);

        // 3. Upsert registry, append sync_changes, backfill committed_seq, upsert projection & expectations.
        conn.execute(
            "INSERT INTO sync_entity_registry(
               owner_id, entity_type, entity_id, entity_version, lifecycle,
               diary_date, diary_generation, committed_seq, created_at, updated_at, tombstone_json
             ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, NULL, ?8, ?8, NULL)
             ON CONFLICT(owner_id, entity_type, entity_id) DO UPDATE SET
               entity_version=excluded.entity_version,
               lifecycle=excluded.lifecycle,
               diary_date=COALESCE(excluded.diary_date, sync_entity_registry.diary_date),
               diary_generation=COALESCE(excluded.diary_generation, sync_entity_registry.diary_generation),
               committed_seq=NULL,
               updated_at=excluded.updated_at,
               tombstone_json=NULL",
            params![
                self.owner_id,
                rec.entity_type,
                rec.entity_id,
                entity_version,
                rec.lifecycle,
                rec.diary_date,
                resolved_generation,
                now
            ],
        )?;

        conn.execute(
            "INSERT INTO sync_changes(
               owner_id, group_id, group_size, entity_type, entity_id,
               entity_version, operation, lifecycle, projection_json,
               projection_hash, tombstone_json, committed_at
             ) VALUES (?1, ?2, 1, ?3, ?4, ?5, 'upsert', ?6, ?7, ?8, NULL, ?9)",
            params![
                self.owner_id,
                self.group_id,
                rec.entity_type,
                rec.entity_id,
                entity_version,
                rec.lifecycle,
                proj_inline,
                proj_hash,
                now
            ],
        )?;
        let seq = conn.last_insert_rowid();
        self.seqs.push(seq);

        conn.execute(
            "UPDATE sync_entity_registry SET committed_seq=?1, updated_at=?2
             WHERE owner_id=?3 AND entity_type=?4 AND entity_id=?5",
            params![seq, now, self.owner_id, rec.entity_type, rec.entity_id],
        )?;

        conn.execute(
            "INSERT INTO sync_projection(
               owner_id, entity_type, entity_id, entity_version, lifecycle,
               projection_json, projection_hash, committed_seq, updated_at
             ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)
             ON CONFLICT(owner_id, entity_type, entity_id) DO UPDATE SET
               entity_version=excluded.entity_version,
               lifecycle=excluded.lifecycle,
               projection_json=excluded.projection_json,
               projection_hash=excluded.projection_hash,
               committed_seq=excluded.committed_seq,
               updated_at=excluded.updated_at",
            params![
                self.owner_id,
                rec.entity_type,
                rec.entity_id,
                entity_version,
                rec.lifecycle,
                proj_inline,
                proj_hash,
                seq,
                now
            ],
        )?;

        conn.execute(
            "INSERT INTO sync_detail_expectations(
               owner_id, entity_type, entity_id, entity_version, detail_bytes
             ) VALUES (?1, ?2, ?3, ?4, ?5)
             ON CONFLICT(owner_id, entity_type, entity_id) DO UPDATE SET
               entity_version=excluded.entity_version,
               detail_bytes=excluded.detail_bytes",
            params![
                self.owner_id,
                rec.entity_type,
                rec.entity_id,
                entity_version,
                detail_bytes
            ],
        )?;

        if let (Some(d_date), Some(d_gen)) = (rec.diary_date, resolved_generation) {
            conn.execute(
                "INSERT INTO sync_date_generations(owner_id, diary_date, generation, entity_id, updated_at)
                 VALUES (?1, ?2, ?3, ?4, ?5)
                 ON CONFLICT(owner_id, diary_date) DO UPDATE SET
                   generation=MAX(sync_date_generations.generation, excluded.generation),
                   entity_id=excluded.entity_id,
                   updated_at=excluded.updated_at",
                params![self.owner_id, d_date, d_gen, rec.entity_id, now],
            )?;
        }

        Ok((entity_version, seq))
    }

    /// Records a content-free deletion tombstone in `sync_entity_registry` and `sync_changes`,
    /// scrubbing active projections and private `sync_entity_details` for the entity.
    pub fn record_delete(
        &mut self,
        conn: &Connection,
        entity_type: &str,
        entity_id: &str,
        diary_date: Option<&str>,
        diary_generation: Option<i64>,
    ) -> StorageResult<(i64, i64)> {
        let now = now_utc_iso();
        let reg_row: Option<(i64, Option<i64>)> = conn
            .query_row(
                "SELECT entity_version, diary_generation FROM sync_entity_registry
                 WHERE owner_id=?1 AND entity_type=?2 AND entity_id=?3",
                params![self.owner_id, entity_type, entity_id],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()?;

        let entity_version = reg_row.map(|(v, _)| v).unwrap_or(0) + 1;
        let resolved_generation = match diary_generation {
            Some(g) => Some(g),
            None => match diary_date {
                Some(d) => Some(current_date_generation_in_tx(conn, &self.owner_id, d)?),
                None => reg_row.and_then(|(_, g)| g),
            },
        };

        self.capture_sparse_preimages(conn, entity_type, entity_id, &now)?;

        conn.execute(
            "DELETE FROM sync_entity_details WHERE owner_id=?1 AND entity_type=?2 AND entity_id=?3",
            params![self.owner_id, entity_type, entity_id],
        )?;
        conn.execute(
            "DELETE FROM sync_entity_sources WHERE owner_id=?1 AND entity_type=?2 AND entity_id=?3",
            params![self.owner_id, entity_type, entity_id],
        )?;
        conn.execute(
            "DELETE FROM sync_projection WHERE owner_id=?1 AND entity_type=?2 AND entity_id=?3",
            params![self.owner_id, entity_type, entity_id],
        )?;
        conn.execute(
            "DELETE FROM sync_detail_expectations WHERE owner_id=?1 AND entity_type=?2 AND entity_id=?3",
            params![self.owner_id, entity_type, entity_id],
        )?;

        let tombstone_val = json!({
            "entity_type": entity_type,
            "entity_id": entity_id,
            "reason": "deleted",
            "deleted_at": now,
        });
        let tombstone_json = canonical_json(&tombstone_val)?;

        conn.execute(
            "INSERT INTO sync_entity_registry(
               owner_id, entity_type, entity_id, entity_version, lifecycle,
               diary_date, diary_generation, committed_seq, created_at, updated_at, tombstone_json
             ) VALUES (?1, ?2, ?3, ?4, 'deleted', ?5, ?6, NULL, ?7, ?7, ?8)
             ON CONFLICT(owner_id, entity_type, entity_id) DO UPDATE SET
               entity_version=excluded.entity_version,
               lifecycle='deleted',
               diary_date=COALESCE(excluded.diary_date, sync_entity_registry.diary_date),
               diary_generation=COALESCE(excluded.diary_generation, sync_entity_registry.diary_generation),
               committed_seq=NULL,
               updated_at=excluded.updated_at,
               tombstone_json=excluded.tombstone_json",
            params![
                self.owner_id,
                entity_type,
                entity_id,
                entity_version,
                diary_date,
                resolved_generation,
                now,
                tombstone_json
            ],
        )?;

        conn.execute(
            "INSERT INTO sync_changes(
               owner_id, group_id, group_size, entity_type, entity_id,
               entity_version, operation, lifecycle, projection_json,
               projection_hash, tombstone_json, committed_at
             ) VALUES (?1, ?2, 1, ?3, ?4, ?5, 'delete', 'deleted', NULL, NULL, ?6, ?7)",
            params![
                self.owner_id,
                self.group_id,
                entity_type,
                entity_id,
                entity_version,
                tombstone_json,
                now
            ],
        )?;
        let seq = conn.last_insert_rowid();
        self.seqs.push(seq);

        conn.execute(
            "UPDATE sync_entity_registry SET committed_seq=?1, updated_at=?2
             WHERE owner_id=?3 AND entity_type=?4 AND entity_id=?5",
            params![seq, now, self.owner_id, entity_type, entity_id],
        )?;

        Ok((entity_version, seq))
    }

    fn capture_sparse_preimages(
        &self,
        conn: &Connection,
        entity_type: &str,
        entity_id: &str,
        captured_at: &str,
    ) -> StorageResult<()> {
        let mut parent_stmt = conn.prepare(
            "SELECT snapshot_id FROM sync_snapshots
             WHERE owner_id=?1 AND status IN ('open','complete')
               AND expires_at>?2 AND epoch=?3 AND storage_kind='sparse'
             ORDER BY created_at, snapshot_id",
        )?;
        let parents: Vec<String> = parent_stmt
            .query_map(params![self.owner_id, captured_at, self.epoch], |r| {
                r.get::<_, String>(0)
            })?
            .collect::<Result<Vec<_>, _>>()?;
        if parents.is_empty() {
            return Ok(());
        }

        let proj: Option<(i64, Option<String>, Option<String>)> = conn
            .query_row(
                "SELECT entity_version, projection_json, projection_hash
                 FROM sync_projection
                 WHERE owner_id=?1 AND entity_type=?2 AND entity_id=?3",
                params![self.owner_id, entity_type, entity_id],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .optional()?;

        struct PreimageFields {
            kind: &'static str,
            ver: Option<i64>,
            p_json: Option<String>,
            p_hash: Option<String>,
            tomb: Option<String>,
            d_bytes: i64,
        }

        let pre = if let Some((v, pj, ph)) = proj {
            let db_bytes: i64 = conn
                .query_row(
                    "SELECT detail_bytes FROM sync_detail_expectations
                     WHERE owner_id=?1 AND entity_type=?2 AND entity_id=?3",
                    params![self.owner_id, entity_type, entity_id],
                    |r| r.get(0),
                )
                .optional()?
                .unwrap_or(0);
            PreimageFields {
                kind: "active",
                ver: Some(v),
                p_json: pj,
                p_hash: ph,
                tomb: None,
                d_bytes: db_bytes,
            }
        } else {
            let tomb_row: Option<(i64, Option<String>)> = conn
                .query_row(
                    "SELECT entity_version, tombstone_json FROM sync_entity_registry
                     WHERE owner_id=?1 AND entity_type=?2 AND entity_id=?3",
                    params![self.owner_id, entity_type, entity_id],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()?;
            match tomb_row {
                Some((v, Some(tj))) if !tj.is_empty() => PreimageFields {
                    kind: "deleted",
                    ver: Some(v),
                    p_json: None,
                    p_hash: None,
                    tomb: Some(tj),
                    d_bytes: 0,
                },
                _ => PreimageFields {
                    kind: "absent",
                    ver: None,
                    p_json: None,
                    p_hash: None,
                    tomb: None,
                    d_bytes: 0,
                },
            }
        };

        for snapshot_id in parents {
            conn.execute(
                "INSERT INTO sync_snapshot_preimages(
                   snapshot_id, entity_type, entity_id, image_kind, entity_version,
                   projection_json, projection_hash, tombstone_json, detail_bytes, captured_at
                 ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)
                 ON CONFLICT(snapshot_id, entity_type, entity_id) DO NOTHING",
                params![
                    snapshot_id,
                    entity_type,
                    entity_id,
                    pre.kind,
                    pre.ver,
                    pre.p_json,
                    pre.p_hash,
                    pre.tomb,
                    pre.d_bytes,
                    captured_at
                ],
            )?;
        }
        Ok(())
    }

    pub fn flush(self, conn: &Connection) -> StorageResult<()> {
        if let Some(&max_seq) = self.seqs.iter().max() {
            let group_size = i64::try_from(self.seqs.len()).unwrap_or(1);
            conn.execute(
                "UPDATE sync_changes SET group_size=?1 WHERE owner_id=?2 AND group_id=?3",
                params![group_size, self.owner_id, self.group_id],
            )?;
            let now = now_utc_iso();
            conn.execute(
                "UPDATE sync_metadata SET published_seq=MAX(published_seq, ?1), updated_at=?2 WHERE id=1",
                params![max_seq, now],
            )?;
        }
        Ok(())
    }
}

impl StorageEngine {
    /// Returns the frozen `pensieve-mobile-sync/1` capability discovery payload, reading
    /// persistent `server_id`, `owner_id`, and `epoch` from `sync_metadata`.
    pub fn get_capabilities(&self) -> StorageResult<Value> {
        let caps = self.get_capabilities_typed()?;
        Ok(serde_json::to_value(caps)?)
    }

    /// Typed capability discovery accessor matching `/api/mobile-sync/capabilities`.
    pub fn get_capabilities_typed(&self) -> StorageResult<MobileSyncCapabilities> {
        let row_opt: Option<(String, String, String, String)> = self.with_reader(|conn| {
            conn.query_row(
                "SELECT contract_version, server_id, owner_id, epoch FROM sync_metadata WHERE id = 1",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
            )
            .optional()
            .map_err(Into::into)
        })?;

        let (contract_version, server_id, owner_id, epoch) = match row_opt {
            Some(row) => row,
            None => self.with_write_tx(|conn| {
                ensure_sync_metadata_baseline(conn)?;
                conn.query_row(
                    "SELECT contract_version, server_id, owner_id, epoch FROM sync_metadata WHERE id = 1",
                    [],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
                )
                .map_err(Into::into)
            })?,
        };

        if contract_version != MOBILE_SYNC_CONTRACT_VERSION {
            return Err(StorageError::SchemaCompatibility(
                "数据库的同步契约版本不受此程序支持；请使用兼容版本，禁止继续写入".to_owned(),
            ));
        }
        if server_id.is_empty() || owner_id.is_empty() || epoch.is_empty() {
            return Err(StorageError::SchemaCompatibility(
                "同步元信息不完整；请先核对迁移或恢复状态".to_owned(),
            ));
        }

        Ok(MobileSyncCapabilities {
            contract_version,
            server_id,
            owner_id,
            epoch,
            limits: FROZEN_MOBILE_SYNC_LIMITS,
            features: MOBILE_SYNC_FEATURES
                .iter()
                .map(|s| (*s).to_owned())
                .collect(),
        })
    }
}
