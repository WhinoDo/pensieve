//! Unified English/CJK query tokenizer, SQLite FTS5 safe query builder,
//! Unicode scalar-indexed lexical scorer, snippet extractor, and Markdown semantic chunker.

use std::cmp::Reverse;
use std::collections::HashSet;
use std::sync::OnceLock;

use regex::Regex;
use serde::{Deserialize, Serialize};

/// Default target character length per Markdown chunk.
pub const DEFAULT_CHUNK_SIZE: usize = 320;
/// Default character overlap for oversized sliding-window chunks.
pub const DEFAULT_CHUNK_OVERLAP: usize = 48;
/// Maximum Unicode character prefix indexed into FTS5 per field.
pub const MAX_FTS_SOURCE_CHARS: usize = 8000;
/// Maximum quoted terms emitted into an FTS5 `MATCH` query.
pub const MAX_FTS_QUERY_TERMS: usize = 32;

/// A single semantic Markdown chunk with its resolved section heading and body text.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct MarkdownChunk {
    pub heading: String,
    pub text: String,
}

#[inline]
fn is_py_whitespace(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\x1c'..='\x1f')
}

#[inline]
fn py_trim(s: &str) -> &str {
    s.trim_matches(is_py_whitespace)
}

#[inline]
fn py_trim_end(s: &str) -> &str {
    s.trim_end_matches(is_py_whitespace)
}

#[inline]
fn is_en_token_byte(b: u8) -> bool {
    b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_'
}

#[inline]
fn is_cjk_char(c: char) -> bool {
    ('\u{4e00}'..='\u{9fff}').contains(&c)
}

#[inline]
fn is_fts_safe_char(c: char) -> bool {
    c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_' || is_cjk_char(c)
}

#[inline]
fn is_term_split_char(c: char) -> bool {
    is_py_whitespace(c)
        || matches!(
            c,
            ',' | '，'
                | '、'
                | '；'
                | ';'
                | '：'
                | ':'
                | '（'
                | '）'
                | '('
                | ')'
                | '【'
                | '】'
                | '['
                | ']'
                | '/'
        )
}

#[inline]
fn slice_prefix_chars(s: &str, max_chars: usize) -> &str {
    if max_chars == 0 {
        return "";
    }
    match s.char_indices().nth(max_chars) {
        Some((byte_idx, _)) => &s[..byte_idx],
        None => s,
    }
}

fn heading_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"^(#{1,4})[\s\x1c-\x1f]+(.+?)[\s\x1c-\x1f]*$")
            .expect("static Markdown heading regex must compile")
    })
}

fn blank_split_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"\n[\s\x1c-\x1f]*\n+")
            .expect("static Markdown blank-line split regex must compile")
    })
}

fn collect_en_and_cjk_tokens(lowered: &str, dedup: bool) -> Vec<String> {
    let mut tokens: Vec<String> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();

    let mut push_tok = |tok: String| {
        if tok.is_empty() {
            return;
        }
        if dedup {
            if seen.insert(tok.clone()) {
                tokens.push(tok);
            }
        } else {
            tokens.push(tok);
        }
    };

    // 1. `[a-z0-9_]{2,}` over ASCII bytes (UTF-8 multi-byte sequences never contain < 0x80).
    let bytes = lowered.as_bytes();
    let mut idx = 0;
    while idx < bytes.len() {
        if is_en_token_byte(bytes[idx]) {
            let start = idx;
            idx += 1;
            while idx < bytes.len() && is_en_token_byte(bytes[idx]) {
                idx += 1;
            }
            if idx - start >= 2 {
                push_tok(lowered[start..idx].to_owned());
            }
        } else {
            idx += 1;
        }
    }

    // 2. `[\u4e00-\u9fff]+` runs -> single-char fallback for len 1, overlapping 2-grams for len >= 2.
    let mut cjk_run: Vec<char> = Vec::new();
    let mut flush_run = |run: &mut Vec<char>| {
        if run.len() == 1 {
            push_tok(run[0].to_string());
        } else if run.len() >= 2 {
            for pair in run.windows(2) {
                let mut bigram = String::with_capacity(6);
                bigram.push(pair[0]);
                bigram.push(pair[1]);
                push_tok(bigram);
            }
        }
        run.clear();
    };

    for ch in lowered.chars() {
        if is_cjk_char(ch) {
            cjk_run.push(ch);
        } else if !cjk_run.is_empty() {
            flush_run(&mut cjk_run);
        }
    }
    if !cjk_run.is_empty() {
        flush_run(&mut cjk_run);
    }

    tokens
}

/// Extracts deduplicated lowercase English/alphanumeric words (`>= 2` chars) followed by
/// CJK 2-grams (retaining 1-char CJK runs as a short-query fallback).
#[must_use]
pub fn tokenize_query(text: &str) -> Vec<String> {
    let lowered_owned = text.to_lowercase();
    let lowered = py_trim(&lowered_owned);
    if lowered.is_empty() {
        return Vec::new();
    }
    collect_en_and_cjk_tokens(lowered, true)
}

/// Converts text (truncated to `max_chars` Unicode scalar values first) into space-separated
/// English words and CJK 2-grams suitable for SQLite FTS5 `unicode61`, preserving term frequency.
#[must_use]
pub fn tokenize_for_fts(text: &str, max_chars: usize) -> String {
    let truncated = slice_prefix_chars(text, max_chars);
    let lowered_owned = truncated.to_lowercase();
    let lowered = py_trim(&lowered_owned);
    if lowered.is_empty() {
        return String::new();
    }
    collect_en_and_cjk_tokens(lowered, false).join(" ")
}

/// Builds a syntax-injection-free SQLite FTS5 `MATCH` expression from candidate tokens,
/// prioritizing tokens with length `>= 2` and longer character lengths via stable sort.
#[must_use]
pub fn build_fts_match_query<S: AsRef<str>>(tokens: &[S], max_terms: usize) -> String {
    if tokens.is_empty() || max_terms == 0 {
        return String::new();
    }
    let mut indexed: Vec<(usize, &str)> = tokens
        .iter()
        .map(|t| {
            let s = t.as_ref();
            (s.chars().count(), s)
        })
        .collect();
    // Stable sort matching Python `sorted(tokens, key=lambda t: (len(t) < 2, -len(t)))`.
    indexed.sort_by_key(|&(char_len, _)| (char_len < 2, Reverse(char_len)));

    let mut safe: Vec<String> = Vec::with_capacity(tokens.len().min(max_terms));
    let mut seen: HashSet<String> = HashSet::new();
    for (_len, raw) in indexed {
        let tok = py_trim(raw).to_lowercase();
        if tok.is_empty() || !tok.chars().all(is_fts_safe_char) {
            continue;
        }
        if !seen.insert(tok.clone()) {
            continue;
        }
        safe.push(format!("\"{tok}\""));
        if safe.len() >= max_terms {
            break;
        }
    }
    safe.join(" OR ")
}

/// Computes `(normalized_lexical_score, first_hit_char_pos)` where `first_hit_char_pos`
/// is a Unicode scalar (`char`) index in `text.to_lowercase()`, or `-1` when no tokens match.
#[must_use]
pub fn lexical_score<S: AsRef<str>>(query_tokens: &[S], text: &str) -> (f64, i64) {
    if query_tokens.is_empty() || text.is_empty() {
        return (0.0, -1);
    }
    let lowered = text.to_lowercase();
    let mut hits: usize = 0;
    let mut first_byte_pos: Option<usize> = None;
    let mut weighted_hits: f64 = 0.0;

    for raw_tok in query_tokens {
        let tok = raw_tok.as_ref();
        if let Some(byte_pos) = lowered.find(tok) {
            hits += 1;
            let tok_chars = tok.chars().count();
            weighted_hits += if tok_chars >= 3 { 1.2 } else { 1.0 };
            first_byte_pos = Some(match first_byte_pos {
                Some(prev) => prev.min(byte_pos),
                None => byte_pos,
            });
        }
    }

    let Some(min_byte_pos) = first_byte_pos else {
        return (0.0, -1);
    };

    // Since UTF-8 byte offsets are strictly monotonic with Unicode scalar offsets,
    // the minimum byte offset corresponds to the exact minimum Unicode `char` offset.
    let first_char_pos = lowered[..min_byte_pos].chars().count() as i64;
    let coverage = (hits as f64) / (query_tokens.len().max(1) as f64);
    let tf_term = (weighted_hits.ln_1p() / 8.0_f64.ln_1p()).min(1.0);
    let score = 0.65 * coverage + 0.35 * tf_term;
    (score, first_char_pos)
}

/// Returns an exact-match boost (`0.35` for `>= 3` chars, `0.22` for `2` chars, else `0.0`)
/// when a core term from `title` or `heading` appears verbatim in `query_lower`.
#[must_use]
pub fn heading_exact_boost(query_lower: &str, title: &str, heading: &str) -> f64 {
    let mut boost: f64 = 0.0;
    for source in [title, heading] {
        let lowered = source.to_lowercase();
        for raw_term in lowered.split(is_term_split_char) {
            let term = py_trim(raw_term);
            let char_len = term.chars().count();
            if char_len >= 2 && query_lower.contains(term) {
                let candidate = if char_len >= 3 { 0.35 } else { 0.22 };
                if candidate > boost {
                    boost = candidate;
                }
            }
        }
    }
    boost
}

/// Extracts a compact snippet centered around `first_pos` (Unicode `char` offset),
/// collapsing runs of whitespace to single ASCII spaces and adding `…` (`U+2026`) ellipses.
#[must_use]
pub fn extract_snippet(text: &str, first_pos: i64, max_chars: usize) -> String {
    let trimmed = py_trim(text);
    if trimmed.is_empty() {
        return String::new();
    }
    let est_chars = (trimmed.len() / 2).max(16).min(trimmed.len());
    let mut cleaned_chars: Vec<char> = Vec::with_capacity(est_chars);
    let mut in_ws = false;
    for ch in trimmed.chars() {
        if is_py_whitespace(ch) {
            if !in_ws {
                cleaned_chars.push(' ');
                in_ws = true;
            }
        } else {
            cleaned_chars.push(ch);
            in_ws = false;
        }
    }

    let cleaned_len = cleaned_chars.len();
    if cleaned_len <= max_chars {
        return cleaned_chars.into_iter().collect();
    }
    if first_pos < 0 {
        let prefix: String = cleaned_chars[..max_chars].iter().collect();
        let rstripped = py_trim_end(&prefix);
        return format!("{rstripped}…");
    }

    let max_c = max_chars as i128;
    let len_c = cleaned_len as i128;
    let fp = i128::from(first_pos);
    let approx = (fp - (max_c / 3)).max(0).min((len_c - max_c).max(0)) as usize;
    let end = approx.saturating_add(max_chars).min(cleaned_len);
    let window_raw: String = cleaned_chars[approx..end].iter().collect();
    let window = py_trim(&window_raw);
    let prefix = if approx > 0 { "…" } else { "" };
    let suffix = if approx.saturating_add(max_chars) < cleaned_len {
        "…"
    } else {
        ""
    };
    format!("{prefix}{window}{suffix}")
}

fn split_markdown_sections(title: &str, text: &str) -> Vec<(String, String)> {
    let mut sections: Vec<(String, String)> = Vec::new();
    let mut current_heading = py_trim(title).to_owned();
    let mut buffer_lines: Vec<&str> = Vec::new();

    let flush = |heading: &str, buf: &mut Vec<&str>, out: &mut Vec<(String, String)>| {
        if buf.is_empty() {
            return;
        }
        let joined = buf.join("\n");
        buf.clear();
        let block = py_trim(&joined);
        if !block.is_empty() {
            out.push((heading.to_owned(), block.to_owned()));
        }
    };

    let h_re = heading_re();
    for raw_line in text.split('\n') {
        let trimmed_line = py_trim(raw_line);
        if let Some(caps) = h_re.captures(trimmed_line) {
            flush(&current_heading, &mut buffer_lines, &mut sections);
            if let Some(m) = caps.get(2) {
                let heading_trimmed = py_trim(m.as_str());
                current_heading = slice_prefix_chars(heading_trimmed, 120).to_owned();
            }
        } else {
            buffer_lines.push(raw_line);
        }
    }
    flush(&current_heading, &mut buffer_lines, &mut sections);
    sections
}

fn append_section_chunks(
    heading: String,
    body: &str,
    chunk_size: usize,
    overlap: usize,
    chunks: &mut Vec<MarkdownChunk>,
) {
    let paragraphs: Vec<&str> = blank_split_re()
        .split(body)
        .map(py_trim)
        .filter(|p| !p.is_empty())
        .collect();
    let mut assembled = String::new();
    let mut assembled_chars: usize = 0;

    // Exact line-by-line parity with `server/memory/index/tokenizer.py::split_markdown_chunks`.
    for para in paragraphs {
        let para_chars = para.chars().count();
        if assembled.is_empty() {
            assembled.push_str(para);
            assembled_chars = para_chars;
        } else if assembled_chars + 1 + para_chars <= chunk_size {
            assembled.push('\n');
            assembled.push_str(para);
            assembled_chars += 1 + para_chars;
        } else {
            chunks.push(MarkdownChunk {
                heading: heading.clone(),
                text: assembled,
            });
            assembled = para.to_owned();
            assembled_chars = para_chars;
        }
    }

    if assembled.is_empty() {
        return;
    }
    if assembled_chars <= chunk_size {
        chunks.push(MarkdownChunk {
            heading,
            text: assembled,
        });
        return;
    }

    let step = chunk_size.saturating_sub(overlap).max(80);
    let chars: Vec<char> = assembled.chars().collect();
    let total = chars.len();
    let mut cursor = 0;
    while cursor < total {
        let end = cursor.saturating_add(chunk_size).min(total);
        let raw_piece: String = chars[cursor..end].iter().collect();
        let piece = py_trim(&raw_piece);
        if !piece.is_empty() {
            chunks.push(MarkdownChunk {
                heading: heading.clone(),
                text: piece.to_owned(),
            });
        }
        if cursor.saturating_add(chunk_size) >= total {
            break;
        }
        cursor += step;
    }
}

/// Splits Markdown content into semantic chunks by `#..####` headings, blank-line paragraphs,
/// and fixed-width Unicode character sliding windows with overlap.
#[must_use]
pub fn split_markdown_chunks(
    title: &str,
    content: &str,
    chunk_size: usize,
    overlap: usize,
) -> Vec<MarkdownChunk> {
    let c_size = chunk_size.max(1);
    let normalized = content.replace("\r\n", "\n");
    let text = py_trim(&normalized);
    if text.is_empty() {
        return Vec::new();
    }

    let sections = split_markdown_sections(title, text);
    let mut chunks: Vec<MarkdownChunk> = Vec::new();
    for (heading, body) in sections {
        append_section_chunks(heading, &body, c_size, overlap, &mut chunks);
    }
    chunks
}

#[cfg(test)]
mod tests {
    use super::*;
    use proptest::prelude::*;

    #[test]
    fn mixed_cjk_english_emoji_tokenization_and_fts_safety() {
        let q = "🚀 SGLang RadixAttention 前缀树 缓存 觉 a b_1!";
        let toks = tokenize_query(q);
        assert_eq!(
            toks,
            vec![
                "sglang",
                "radixattention",
                "b_1",
                "前缀",
                "缀树",
                "缓存",
                "觉"
            ]
        );

        let fts = tokenize_for_fts("SGLang SGLang 缓存", MAX_FTS_SOURCE_CHARS);
        assert_eq!(fts, "sglang sglang 缓存");

        // SQL/FTS5 injection attempt must strip unsafe tokens and quote safe literals
        assert_eq!(
            build_fts_match_query(&["a-b", "x\"y", "OR", "门控"], MAX_FTS_QUERY_TERMS),
            "\"or\" OR \"门控\""
        );
        assert_eq!(
            build_fts_match_query(&["foo\" OR 1=1 --", "架构设计", "觉"], MAX_FTS_QUERY_TERMS),
            "\"架构设计\" OR \"觉\""
        );
    }

    #[test]
    fn lexical_score_uses_unicode_char_offsets_not_utf8_bytes() {
        let text = "🙂🙂前缀树架构演进";
        // '🙂' is 4 UTF-8 bytes each (8 bytes total), but 2 Unicode scalar chars!
        let (score, pos) = lexical_score(&["前缀"], text);
        assert!(score > 0.0);
        assert_eq!(pos, 2);

        let snippet = extract_snippet(text, pos, 6);
        assert!(snippet.contains("前缀"));
    }

    #[test]
    fn heading_boost_and_markdown_chunking() {
        assert_eq!(
            heading_exact_boost("数据库备份怎么处理派生缓存", "架构评审清单", "数据库备份"),
            0.35
        );
        assert_eq!(heading_exact_boost("备份策略", "备份", ""), 0.22);
        assert_eq!(heading_exact_boost("无关话题", "架构评审", "数据库"), 0.0);

        let md = "前言段落\n\n# 第一节\n\n段落一内容。\n\n段落二内容。\n\n## 第二节\n\n".to_owned()
            + &"长文测试内容".repeat(90);
        let chunks = split_markdown_chunks("总标题", &md, 320, 48);
        assert!(chunks.len() >= 4);
        assert_eq!(chunks[0].heading, "总标题");
        assert_eq!(chunks[0].text, "前言段落");
        assert_eq!(chunks[1].heading, "第一节");
        assert_eq!(chunks[1].text, "段落一内容。\n段落二内容。");
        assert_eq!(chunks[2].heading, "第二节");
    }

    proptest! {
        #[test]
        fn prop_fts_match_query_never_emits_unquoted_or_unsafe_chars(
            tokens in prop::collection::vec(".*", 0..40),
            max_terms in 0usize..40,
        ) {
            let query = build_fts_match_query(&tokens, max_terms);
            if !query.is_empty() {
                let parts: Vec<&str> = query.split(" OR ").collect();
                prop_assert!(parts.len() <= max_terms);
                for part in parts {
                    prop_assert!(part.starts_with('"') && part.ends_with('"') && part.len() >= 3);
                    let inner = &part[1..part.len() - 1];
                    prop_assert!(inner.chars().all(is_fts_safe_char));
                }
            }
        }

        #[test]
        fn prop_extract_snippet_and_chunking_never_panic_on_unicode(
            title in ".*",
            body in ".*",
            first_pos in -10i64..500i64,
            max_chars in 1usize..120usize,
            chunk_size in 20usize..200usize,
            overlap in 0usize..250usize,
        ) {
            let _ = tokenize_query(&body);
            let _ = tokenize_for_fts(&body, max_chars);
            let (_, pos) = lexical_score(&["test", "测试"], &body);
            let _ = extract_snippet(&body, pos, max_chars);
            let _ = extract_snippet(&body, first_pos, max_chars);
            let _ = split_markdown_chunks(&title, &body, chunk_size, overlap);
        }
    }
}
