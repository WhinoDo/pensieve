//! Concurrent background sidecar RAG retrieval decoupled from primary `:30000` streaming latency.
//!
//! Enforces `AGENTS.md` §2.1: unpinned hits are emitted strictly as `event: rag_hint`
//! (`pinned: false`) and NEVER enter primary model prompts.

use std::collections::HashSet;
use std::sync::Arc;
use std::time::Duration;

use chrono::Utc;
use pensieve_domain::{RagRelation, UnpinnedRagCandidate};
use pensieve_storage::StorageEngine;
use serde_json::{json, Value};
use tokio::sync::mpsc;
use tokio::task::JoinHandle;
use tokio_util::sync::CancellationToken;

use crate::thinking_engine::ThinkingSseEvent;

/// Total monotonic time budget for draining nearly-ready sidecar hints before emitting `done`.
pub(crate) const SIDECAR_DRAIN_BUDGET: Duration = Duration::from_millis(350);

fn collect_unpinned_sidecar_candidates(
    storage: &StorageEngine,
    query_text: &str,
    diary_id: &str,
    already_pinned_ids: &HashSet<String>,
) -> Vec<UnpinnedRagCandidate> {
    let probe: String = query_text
        .trim()
        .chars()
        .rev()
        .take(160)
        .collect::<String>()
        .chars()
        .rev()
        .collect();
    if probe.trim().is_empty() {
        return Vec::new();
    }
    let off_doc_ids: HashSet<String> = storage
        .with_reader(|conn| {
            let mut stmt = conn
                .prepare("SELECT doc_id FROM knowledge_document_meta WHERE kb_mode = 'off'")?;
            let rows = stmt
                .query_map([], |r| r.get::<_, String>(0))?
                .collect::<Result<HashSet<_>, _>>()?;
            Ok(rows)
        })
        .unwrap_or_default();
    let Ok(search_val) = storage.workspace_search(&probe, "inbox", 6) else {
        return Vec::new();
    };
    let mut out = Vec::new();
    for hit in search_val
        .get("hits")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
    {
        if hit.get("board_id").and_then(Value::as_str) == Some(diary_id) {
            continue;
        }
        let Some(id) = hit
            .get("id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
        else {
            continue;
        };
        if off_doc_ids.contains(id) {
            continue;
        }
        let ref_id = format!("inbox:{id}");
        if already_pinned_ids.contains(&ref_id) || already_pinned_ids.contains(id) {
            continue;
        }
        let title = hit
            .get("title")
            .and_then(Value::as_str)
            .unwrap_or("资料参考");
        let snippet = hit.get("snippet").and_then(Value::as_str).unwrap_or("");
        out.push(UnpinnedRagCandidate::new(
            ref_id,
            "inbox_document",
            title,
            snippet,
            RagRelation::SimilarCase,
        ));
        if out.len() >= 2 {
            break;
        }
    }
    out
}

/// Background sidecar retrieval task that aborts cleanly on drop/cancellation so unpinned RAG
/// never blocks primary `:30000` TTFT or leaks tasks on stream preemption.
pub(crate) struct SidecarRagTask {
    rx: mpsc::Receiver<UnpinnedRagCandidate>,
    handle: Option<JoinHandle<()>>,
    finished: bool,
}

impl SidecarRagTask {
    pub(crate) fn spawn(
        storage: Arc<StorageEngine>,
        query_text: String,
        diary_id: String,
        pinned_ids: HashSet<String>,
    ) -> Self {
        let (tx, rx) = mpsc::channel(8);
        let handle = tokio::spawn(async move {
            let hits = tokio::task::spawn_blocking(move || {
                collect_unpinned_sidecar_candidates(&storage, &query_text, &diary_id, &pinned_ids)
            })
            .await
            .unwrap_or_default();
            for cand in hits {
                if tx.send(cand).await.is_err() {
                    break;
                }
            }
        });
        Self {
            rx,
            handle: Some(handle),
            finished: false,
        }
    }

    pub(crate) const fn is_finished(&self) -> bool {
        self.finished
    }

    pub(crate) async fn recv_next(&mut self) -> Option<UnpinnedRagCandidate> {
        if self.finished {
            return None;
        }
        let item = self.rx.recv().await;
        if item.is_none() {
            self.finished = true;
        }
        item
    }

    pub(crate) fn to_sse_event(seq: u64, cand: UnpinnedRagCandidate) -> ThinkingSseEvent {
        let source_id = cand
            .ref_id
            .split_once(':')
            .map_or(cand.ref_id.as_str(), |(_, id)| id)
            .to_owned();
        ThinkingSseEvent {
            event: "rag_hint",
            data: json!({
                "seq": seq,
                "hint": {
                    "ref_id": cand.ref_id,
                    "source_type": cand.source_type,
                    "source_id": source_id,
                    "title": cand.title,
                    "snippet": cand.snippet,
                    "relation": cand.relation,
                    "confidence": 0.78,
                    "target_node_id": Value::Null,
                    "created_at": Utc::now().to_rfc3339(),
                    "pinned": false,
                    "metadata": {},
                },
            }),
        }
    }

    /// Drains any remaining nearly-ready hints within `budget` (monotonic total deadline).
    /// Returns `false` if cancelled or the SSE receiver disconnected.
    pub(crate) async fn drain_bounded_to_sse(
        &mut self,
        seq: u64,
        tx: &mpsc::Sender<ThinkingSseEvent>,
        cancel: &CancellationToken,
        budget: Duration,
    ) -> bool {
        if self.finished {
            return true;
        }
        let deadline = tokio::time::Instant::now() + budget;
        while !self.finished {
            let next = tokio::select! {
                biased;
                () = cancel.cancelled() => return false,
                () = tokio::time::sleep_until(deadline) => break,
                item = self.recv_next() => item,
            };
            let Some(cand) = next else {
                break;
            };
            if tx.send(Self::to_sse_event(seq, cand)).await.is_err() {
                return false;
            }
        }
        true
    }
}

impl Drop for SidecarRagTask {
    fn drop(&mut self) {
        if let Some(h) = self.handle.take() {
            h.abort();
        }
    }
}
