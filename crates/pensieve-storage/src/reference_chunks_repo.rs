//! Exact Unicode code-point offset chunk splitter (`split_document_chunks_with_offsets`)
//! and `knowledge_document_chunks` indexing helper.

use pensieve_domain::verify_evidence_quote;
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};

use crate::error::{StorageError, StorageResult};
use crate::migrations::now_utc_iso;

const REF_CHUNK_TARGET_CHARS: usize = 360;
const REF_CHUNK_OVERLAP_CHARS: usize = 60;
const MAX_SUMMARY_CHARS: usize = 320;
const MAX_OUTLINE_ITEMS: usize = 24;

pub(crate) fn build_cp_byte_table(text: &str) -> Vec<usize> {
    let mut table: Vec<usize> = text.char_indices().map(|(b, _)| b).collect();
    table.push(text.len());
    table
}

fn trim_cp_span(
    text: &str,
    cp_bytes: &[usize],
    mut s: usize,
    mut e: usize,
) -> Option<(usize, usize)> {
    while s < e {
        let ch = text[cp_bytes[s]..cp_bytes[s + 1]].chars().next()?;
        if ch.is_whitespace() {
            s += 1;
        } else {
            break;
        }
    }
    while e > s {
        let ch = text[cp_bytes[e - 1]..cp_bytes[e]].chars().next()?;
        if ch.is_whitespace() {
            e -= 1;
        } else {
            break;
        }
    }
    (s < e).then_some((s, e))
}

/// Splits `content` into exact Unicode code-point offset chunks (`content[char_start..char_end] == chunk_text`),
/// outline headings, and a compact summary (`<= 320` chars).
#[must_use]
pub fn split_document_chunks_with_offsets(
    title: &str,
    content: &str,
) -> (Vec<Value>, Vec<Value>, String) {
    if content.trim().is_empty() {
        return (Vec::new(), Vec::new(), String::new());
    }
    let cp_bytes = build_cp_byte_table(content);
    let total_cp = cp_bytes.len() - 1;
    let default_heading: String = title.trim().chars().take(120).collect();
    let mut current_heading = default_heading.clone();
    let mut outline: Vec<Value> = Vec::new();
    let mut paragraphs: Vec<(String, usize, usize)> = Vec::new();
    let mut para_start: Option<usize> = None;
    let mut para_end = 0usize;

    let flush_para = |p_start: &mut Option<usize>,
                      p_end: usize,
                      heading: &str,
                      out: &mut Vec<(String, usize, usize)>| {
        if let Some(ps) = p_start.take() {
            if let Some((ts, te)) = trim_cp_span(content, &cp_bytes, ps, p_end) {
                out.push((heading.to_owned(), ts, te));
            }
        }
    };

    let mut cursor_cp = 0usize;
    while cursor_cp < total_cp {
        let line_start_cp = cursor_cp;
        while cursor_cp < total_cp {
            let ch_slice = &content[cp_bytes[cursor_cp]..cp_bytes[cursor_cp + 1]];
            cursor_cp += 1;
            if ch_slice == "\n" {
                break;
            }
        }
        let line_end_cp = cursor_cp;
        let line_str = &content[cp_bytes[line_start_cp]..cp_bytes[line_end_cp]];
        let line_no_nl = line_str.trim_end_matches(['\r', '\n']);
        if line_no_nl.trim().is_empty() {
            flush_para(&mut para_start, para_end, &current_heading, &mut paragraphs);
            continue;
        }
        let trimmed_lead = line_no_nl.trim_start_matches([' ', '\t']);
        let hashes = trimmed_lead.chars().take_while(|&c| c == '#').count();
        if (1..=4).contains(&hashes) {
            let after_hashes = &trimmed_lead[hashes..];
            if after_hashes.starts_with([' ', '\t']) && !after_hashes.trim().is_empty() {
                flush_para(&mut para_start, para_end, &current_heading, &mut paragraphs);
                let h_txt: String = after_hashes.trim().chars().take(120).collect();
                current_heading = if h_txt.is_empty() {
                    default_heading.clone()
                } else {
                    h_txt
                };
                if outline.len() < MAX_OUTLINE_ITEMS {
                    outline.push(json!({
                        "level": hashes,
                        "heading": current_heading,
                        "char_start": line_start_cp,
                    }));
                }
                continue;
            }
        }
        if para_start.is_none() {
            para_start = Some(line_start_cp);
        }
        para_end = line_end_cp;
    }
    flush_para(&mut para_start, para_end, &current_heading, &mut paragraphs);

    if paragraphs.is_empty() {
        if let Some((ts, te)) = trim_cp_span(content, &cp_bytes, 0, total_cp) {
            paragraphs.push((current_heading, ts, te));
        }
    }

    let mut chunks: Vec<Value> = Vec::new();
    let step = REF_CHUNK_TARGET_CHARS
        .saturating_sub(REF_CHUNK_OVERLAP_CHARS)
        .max(80);
    let mut emit_span = |heading: &str, start_cp: usize, end_cp: usize| {
        let Some((s, e)) = trim_cp_span(content, &cp_bytes, start_cp, end_cp) else {
            return;
        };
        if e - s <= REF_CHUNK_TARGET_CHARS {
            let slice = &content[cp_bytes[s]..cp_bytes[e]];
            debug_assert!(verify_evidence_quote(content, s, e, slice));
            chunks.push(json!({
                "chunk_index": chunks.len(),
                "heading": heading,
                "char_start": s,
                "char_end": e,
                "chunk_text": slice,
            }));
            return;
        }
        let mut cur = s;
        while cur < e {
            let win_end = (cur + REF_CHUNK_TARGET_CHARS).min(e);
            if let Some((sub_s, sub_e)) = trim_cp_span(content, &cp_bytes, cur, win_end) {
                let slice = &content[cp_bytes[sub_s]..cp_bytes[sub_e]];
                debug_assert!(verify_evidence_quote(content, sub_s, sub_e, slice));
                chunks.push(json!({
                    "chunk_index": chunks.len(),
                    "heading": heading,
                    "char_start": sub_s,
                    "char_end": sub_e,
                    "chunk_text": slice,
                }));
            }
            if win_end >= e {
                break;
            }
            cur += step;
        }
    };

    let mut group_opt: Option<(String, usize, usize)> = None;
    for (h, ps, pe) in paragraphs {
        match group_opt {
            None => group_opt = Some((h, ps, pe)),
            Some((ref gh, gs, _)) if *gh == h && pe - gs <= REF_CHUNK_TARGET_CHARS => {
                group_opt = Some((h, gs, pe));
            }
            Some((gh, gs, ge)) => {
                emit_span(&gh, gs, ge);
                group_opt = Some((h, ps, pe));
            }
        }
    }
    if let Some((gh, gs, ge)) = group_opt {
        emit_span(&gh, gs, ge);
    }

    let mut summary_parts = Vec::new();
    if !outline.is_empty() {
        let hs: Vec<&str> = outline
            .iter()
            .take(6)
            .filter_map(|o| o.get("heading").and_then(Value::as_str))
            .collect();
        if !hs.is_empty() {
            summary_parts.push(format!("章节：{}", hs.join(" / ")));
        }
    }
    if let Some(first_txt) = chunks
        .first()
        .and_then(|c| c.get("chunk_text").and_then(Value::as_str))
    {
        let lead: String = first_txt
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ")
            .chars()
            .take(220)
            .collect();
        if !lead.is_empty() {
            summary_parts.push(lead);
        }
    }
    let raw_summary = summary_parts.join("；");
    let summary = if raw_summary.chars().count() > MAX_SUMMARY_CHARS {
        let head: String = raw_summary.chars().take(MAX_SUMMARY_CHARS - 1).collect();
        format!("{}…", head.trim_end())
    } else {
        raw_summary
    };
    (chunks, outline, summary)
}

pub(crate) fn index_reference_document_in_tx(
    conn: &Connection,
    doc_id: &str,
) -> StorageResult<(String, String, usize, String, Vec<Value>)> {
    let doc_opt = conn
        .query_row(
            "SELECT doc.title, doc.content, COALESCE(meta.kb_mode, 'context'),
                    COALESCE(meta.summary_text, ''), COALESCE(meta.outline_json, '[]'),
                    (SELECT COUNT(*) FROM knowledge_document_chunks c WHERE c.doc_id = doc.id)
             FROM inbox_documents doc
             JOIN import_batches b ON b.id = doc.batch_id
             LEFT JOIN knowledge_document_meta meta ON meta.doc_id = doc.id
             WHERE doc.id = ?1 AND b.undone_at IS NULL
             LIMIT 1",
            params![doc_id],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                    r.get::<_, String>(4)?,
                    r.get::<_, i64>(5)?,
                ))
            },
        )
        .optional()?;

    let Some((raw_title, content, kb_mode, ex_summary, ex_outline_raw, ex_cnt)) = doc_opt else {
        return Err(StorageError::NotFound(
            "目标参考文献不存在或所属导入批次已撤销".to_owned(),
        ));
    };
    let title = if raw_title.trim().is_empty() {
        "未命名文献".to_owned()
    } else {
        raw_title.trim().to_owned()
    };

    if ex_cnt > 0 {
        let outline = serde_json::from_str::<Vec<Value>>(&ex_outline_raw).unwrap_or_default();
        return Ok((
            title,
            content,
            usize::try_from(ex_cnt).unwrap_or(0),
            ex_summary,
            outline,
        ));
    }

    let (chunks, outline, summary) = split_document_chunks_with_offsets(&title, &content);
    let now = now_utc_iso();
    let outline_json = serde_json::to_string(&outline)?;
    conn.execute(
        "INSERT INTO knowledge_document_meta(doc_id, kb_mode, summary_text, outline_json, updated_at)
         VALUES (?1, ?2, ?3, ?4, ?5)
         ON CONFLICT(doc_id) DO UPDATE SET
           summary_text = excluded.summary_text,
           outline_json = excluded.outline_json,
           updated_at = excluded.updated_at",
        params![doc_id, kb_mode, summary, outline_json, now],
    )?;
    conn.execute(
        "DELETE FROM knowledge_document_chunks WHERE doc_id = ?1",
        params![doc_id],
    )?;
    let doc_prefix: String = doc_id.chars().take(16).collect();
    for (idx, chunk) in chunks.iter().enumerate() {
        let chunk_id = format!("chk-{doc_prefix}-{idx}");
        let heading = chunk.get("heading").and_then(Value::as_str).unwrap_or("");
        let cs = chunk
            .get("char_start")
            .and_then(Value::as_u64)
            .and_then(|v| i64::try_from(v).ok())
            .unwrap_or(0);
        let ce = chunk
            .get("char_end")
            .and_then(Value::as_u64)
            .and_then(|v| i64::try_from(v).ok())
            .unwrap_or(1);
        let ctext = chunk
            .get("chunk_text")
            .and_then(Value::as_str)
            .unwrap_or("");
        conn.execute(
            "INSERT INTO knowledge_document_chunks(
               chunk_id, doc_id, chunk_index, heading, char_start, char_end, chunk_text, created_at
             ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
            params![
                chunk_id,
                doc_id,
                i64::try_from(idx).unwrap_or(0),
                heading,
                cs,
                ce,
                ctext,
                now
            ],
        )?;
    }
    Ok((title, content, chunks.len(), summary, outline))
}
