//! Three-coordinate text span system: UTF-16 code units, Unicode code points (`char`), and UTF-8 bytes.
//!
//! Browser and Android/Kotlin clients represent `accepted_spans` as half-open UTF-16 code-unit
//! ranges, whereas `revision_spans` and thinking-graph `evidence` slices use half-open Unicode
//! code-point ranges, and Rust `&str` slices operate on UTF-8 byte offsets.
//!
//! This module implements exact parity with `server/spans.py`, including single-pass `O(N)`
//! bidirectional indexing and strict surrogate-pair midpoint rejection.

use std::fmt::Write as _;

use serde::{Deserialize, Serialize};

use crate::canonical::write_canonical_string;

/// Maximum number of accepted completion spans permitted on a single draft or submission.
pub const MAX_ACCEPTED_SPANS: usize = 100;

/// Half-open UTF-16 code-unit interval `[start, end)`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct Utf16Range {
    pub start: usize,
    pub end: usize,
}

impl Utf16Range {
    #[must_use]
    pub const fn new(start: usize, end: usize) -> Self {
        Self { start, end }
    }

    #[must_use]
    pub const fn is_empty(self) -> bool {
        self.start >= self.end
    }

    #[must_use]
    pub const fn len(self) -> usize {
        self.end.saturating_sub(self.start)
    }
}

/// Half-open Unicode scalar value (`char` / code point) interval `[start, end)`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct CodePointRange {
    pub start: usize,
    pub end: usize,
}

impl CodePointRange {
    #[must_use]
    pub const fn new(start: usize, end: usize) -> Self {
        Self { start, end }
    }

    #[must_use]
    pub const fn is_empty(self) -> bool {
        self.start >= self.end
    }

    #[must_use]
    pub const fn len(self) -> usize {
        self.end.saturating_sub(self.start)
    }
}

/// Half-open UTF-8 byte interval `[start, end)`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct Utf8ByteRange {
    pub start: usize,
    pub end: usize,
}

impl Utf8ByteRange {
    #[must_use]
    pub const fn new(start: usize, end: usize) -> Self {
        Self { start, end }
    }

    #[must_use]
    pub const fn is_empty(self) -> bool {
        self.start >= self.end
    }

    #[must_use]
    pub const fn len(self) -> usize {
        self.end.saturating_sub(self.start)
    }
}

/// Accepted completion span in wire coordinates (UTF-16 code units).
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct WireSpan {
    pub start: usize,
    pub end: usize,
    pub text: String,
    pub suggestion_id: String,
}

impl WireSpan {
    #[must_use]
    pub fn new(
        start: usize,
        end: usize,
        text: impl Into<String>,
        suggestion_id: impl Into<String>,
    ) -> Self {
        Self {
            start,
            end,
            text: text.into(),
            suggestion_id: suggestion_id.into(),
        }
    }

    #[must_use]
    pub const fn range(&self) -> Utf16Range {
        Utf16Range {
            start: self.start,
            end: self.end,
        }
    }
}

/// Accepted completion span converted to Unicode code-point coordinates (`revision_spans`).
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct CodePointSpan {
    pub start: usize,
    pub end: usize,
    pub text: String,
    pub suggestion_id: String,
}

impl CodePointSpan {
    #[must_use]
    pub fn new(
        start: usize,
        end: usize,
        text: impl Into<String>,
        suggestion_id: impl Into<String>,
    ) -> Self {
        Self {
            start,
            end,
            text: text.into(),
            suggestion_id: suggestion_id.into(),
        }
    }

    #[must_use]
    pub const fn range(&self) -> CodePointRange {
        CodePointRange {
            start: self.start,
            end: self.end,
        }
    }
}

/// Domain validation errors for text span coordinates, matching `server/spans.py` verbatim.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, thiserror::Error)]
pub enum SpanError {
    /// Out-of-bounds, empty/inverted range (`start >= end`), or UTF-16 surrogate-pair midpoint.
    #[error("补全来源范围无效")]
    InvalidRange,
    /// Span count exceeds [`MAX_ACCEPTED_SPANS`] (`> 100`).
    #[error("补全来源数量超过上限")]
    TooManySpans,
    /// Selected slice in `text` does not match `span.text`.
    #[error("补全文本已变化，请刷新来源标记")]
    TextMismatch,
    /// Two sorted spans overlap (`span.start < previous_end`).
    #[error("补全来源范围无效或重叠")]
    Overlap,
}

/// Precomputed single-pass `O(N)` bidirectional coordinate index over `&'a str`.
///
/// Maps between UTF-16 code-unit offsets, Unicode code-point offsets (`char`), and UTF-8 byte
/// offsets in `O(1)` lookup time. Low surrogates of 2-unit UTF-16 characters and continuation
/// bytes of multi-byte UTF-8 characters are recorded as `None` so mid-character cuts are
/// deterministically rejected with [`SpanError::InvalidRange`].
#[derive(Debug, Clone)]
pub struct TextCoordIndex<'a> {
    text: &'a str,
    cp_to_byte: Vec<usize>,
    cp_to_utf16: Vec<usize>,
    utf16_to_cp: Vec<Option<usize>>,
    byte_to_cp: Vec<Option<usize>>,
}

impl<'a> TextCoordIndex<'a> {
    /// Scans `text` once (`O(N)`) to build bidirectional UTF-16 / code-point / UTF-8 tables.
    #[must_use]
    pub fn new(text: &'a str) -> Self {
        let byte_len = text.len();
        let est_chars = (byte_len / 2).max(16) + 1;
        let mut cp_to_byte = Vec::with_capacity(est_chars);
        let mut cp_to_utf16 = Vec::with_capacity(est_chars);
        let mut utf16_to_cp = Vec::with_capacity(est_chars);
        let mut byte_to_cp = Vec::with_capacity(byte_len + 1);

        let mut cp_idx = 0usize;
        let mut utf16_idx = 0usize;

        for (byte_pos, ch) in text.char_indices() {
            cp_to_byte.push(byte_pos);
            cp_to_utf16.push(utf16_idx);

            let utf16_width = ch.len_utf16();
            utf16_to_cp.push(Some(cp_idx));
            if utf16_width == 2 {
                // Low surrogate code unit: never a legal scalar boundary.
                utf16_to_cp.push(None);
            }

            let utf8_width = ch.len_utf8();
            byte_to_cp.push(Some(cp_idx));
            for _ in 1..utf8_width {
                byte_to_cp.push(None);
            }

            cp_idx += 1;
            utf16_idx += utf16_width;
        }

        // Terminal boundary at end-of-string.
        cp_to_byte.push(byte_len);
        cp_to_utf16.push(utf16_idx);
        utf16_to_cp.push(Some(cp_idx));
        byte_to_cp.push(Some(cp_idx));

        Self {
            text,
            cp_to_byte,
            cp_to_utf16,
            utf16_to_cp,
            byte_to_cp,
        }
    }

    /// Underlying UTF-8 string slice.
    #[must_use]
    pub const fn text(&self) -> &'a str {
        self.text
    }

    /// Total length in UTF-8 bytes.
    #[must_use]
    pub const fn utf8_len(&self) -> usize {
        self.text.len()
    }

    /// Total length in UTF-16 code units.
    #[must_use]
    pub fn utf16_len(&self) -> usize {
        self.utf16_to_cp.len().saturating_sub(1)
    }

    /// Total length in Unicode code points (`char`s).
    #[must_use]
    pub fn codepoint_len(&self) -> usize {
        self.cp_to_byte.len().saturating_sub(1)
    }

    /// Returns `true` iff `utf16_offset` is in bounds and not inside a UTF-16 surrogate pair.
    #[must_use]
    pub fn is_valid_utf16_boundary(&self, utf16_offset: usize) -> bool {
        self.utf16_to_cp
            .get(utf16_offset)
            .copied()
            .flatten()
            .is_some()
    }

    /// Converts a UTF-16 code-unit offset to a Unicode code-point offset.
    pub fn utf16_offset_to_codepoint(&self, utf16_offset: usize) -> Result<usize, SpanError> {
        self.utf16_to_cp
            .get(utf16_offset)
            .copied()
            .flatten()
            .ok_or(SpanError::InvalidRange)
    }

    /// Converts a UTF-16 code-unit offset to a UTF-8 byte offset.
    pub fn utf16_offset_to_utf8(&self, utf16_offset: usize) -> Result<usize, SpanError> {
        let cp = self.utf16_offset_to_codepoint(utf16_offset)?;
        self.codepoint_to_utf8_offset(cp)
    }

    /// Converts a Unicode code-point offset to a UTF-16 code-unit offset.
    pub fn codepoint_to_utf16_offset(&self, cp_offset: usize) -> Result<usize, SpanError> {
        self.cp_to_utf16
            .get(cp_offset)
            .copied()
            .ok_or(SpanError::InvalidRange)
    }

    /// Converts a Unicode code-point offset to a UTF-8 byte offset.
    pub fn codepoint_to_utf8_offset(&self, cp_offset: usize) -> Result<usize, SpanError> {
        self.cp_to_byte
            .get(cp_offset)
            .copied()
            .ok_or(SpanError::InvalidRange)
    }

    /// Converts a UTF-8 byte offset to a Unicode code-point offset.
    pub fn utf8_offset_to_codepoint(&self, byte_offset: usize) -> Result<usize, SpanError> {
        self.byte_to_cp
            .get(byte_offset)
            .copied()
            .flatten()
            .ok_or(SpanError::InvalidRange)
    }

    /// Converts a UTF-8 byte offset to a UTF-16 code-unit offset.
    pub fn utf8_offset_to_utf16_offset(&self, byte_offset: usize) -> Result<usize, SpanError> {
        let cp = self.utf8_offset_to_codepoint(byte_offset)?;
        self.codepoint_to_utf16_offset(cp)
    }

    /// Converts a half-open [`Utf16Range`] to a [`CodePointRange`], rejecting surrogate splits.
    pub fn utf16_to_codepoints(&self, range: Utf16Range) -> Result<CodePointRange, SpanError> {
        if range.start > range.end {
            return Err(SpanError::InvalidRange);
        }
        let start = self.utf16_offset_to_codepoint(range.start)?;
        let end = self.utf16_offset_to_codepoint(range.end)?;
        Ok(CodePointRange { start, end })
    }

    /// Converts a half-open [`Utf16Range`] to a [`Utf8ByteRange`], rejecting surrogate splits.
    pub fn utf16_to_utf8(&self, range: Utf16Range) -> Result<Utf8ByteRange, SpanError> {
        let cp_range = self.utf16_to_codepoints(range)?;
        self.codepoints_to_utf8(cp_range)
    }

    /// Converts a half-open [`CodePointRange`] to a [`Utf16Range`].
    pub fn codepoints_to_utf16(&self, range: CodePointRange) -> Result<Utf16Range, SpanError> {
        if range.start > range.end {
            return Err(SpanError::InvalidRange);
        }
        let start = self.codepoint_to_utf16_offset(range.start)?;
        let end = self.codepoint_to_utf16_offset(range.end)?;
        Ok(Utf16Range { start, end })
    }

    /// Converts a half-open [`CodePointRange`] to a [`Utf8ByteRange`].
    pub fn codepoints_to_utf8(&self, range: CodePointRange) -> Result<Utf8ByteRange, SpanError> {
        if range.start > range.end {
            return Err(SpanError::InvalidRange);
        }
        let start = self.codepoint_to_utf8_offset(range.start)?;
        let end = self.codepoint_to_utf8_offset(range.end)?;
        Ok(Utf8ByteRange { start, end })
    }

    /// Converts a half-open [`Utf8ByteRange`] to a [`CodePointRange`].
    pub fn utf8_to_codepoints(&self, range: Utf8ByteRange) -> Result<CodePointRange, SpanError> {
        if range.start > range.end {
            return Err(SpanError::InvalidRange);
        }
        let start = self.utf8_offset_to_codepoint(range.start)?;
        let end = self.utf8_offset_to_codepoint(range.end)?;
        Ok(CodePointRange { start, end })
    }

    /// Converts a half-open [`Utf8ByteRange`] to a [`Utf16Range`].
    pub fn utf8_to_utf16(&self, range: Utf8ByteRange) -> Result<Utf16Range, SpanError> {
        let cp_range = self.utf8_to_codepoints(range)?;
        self.codepoints_to_utf16(cp_range)
    }

    /// Slices the underlying string by a half-open [`Utf16Range`], rejecting surrogate splits.
    pub fn slice_utf16(&self, range: Utf16Range) -> Result<&'a str, SpanError> {
        let byte_range = self.utf16_to_utf8(range)?;
        self.text
            .get(byte_range.start..byte_range.end)
            .ok_or(SpanError::InvalidRange)
    }

    /// Slices the underlying string by a half-open [`CodePointRange`].
    pub fn slice_codepoints(&self, range: CodePointRange) -> Result<&'a str, SpanError> {
        let byte_range = self.codepoints_to_utf8(range)?;
        self.text
            .get(byte_range.start..byte_range.end)
            .ok_or(SpanError::InvalidRange)
    }

    /// Slices the underlying string by a half-open [`Utf8ByteRange`].
    pub fn slice_utf8(&self, range: Utf8ByteRange) -> Result<&'a str, SpanError> {
        if range.start > range.end {
            return Err(SpanError::InvalidRange);
        }
        self.text
            .get(range.start..range.end)
            .ok_or(SpanError::InvalidRange)
    }
}

fn validate_wire_spans_with_index(
    index: &TextCoordIndex<'_>,
    spans: &[WireSpan],
) -> Result<Vec<WireSpan>, SpanError> {
    if spans.len() > MAX_ACCEPTED_SPANS {
        return Err(SpanError::TooManySpans);
    }
    let total = index.utf16_len();
    let mut parsed = Vec::with_capacity(spans.len());

    for item in spans {
        if item.start >= item.end || item.end > total {
            return Err(SpanError::InvalidRange);
        }
        let selection = index.slice_utf16(item.range())?;
        if selection != item.text {
            return Err(SpanError::TextMismatch);
        }
        parsed.push(WireSpan {
            start: item.start,
            end: item.end,
            text: selection.to_owned(),
            suggestion_id: item.suggestion_id.clone(),
        });
    }

    parsed.sort_by_key(|span| span.start);
    let mut previous_end = 0usize;
    for span in &parsed {
        if span.start < previous_end {
            return Err(SpanError::Overlap);
        }
        previous_end = span.end;
    }

    Ok(parsed)
}

fn wire_to_codepoints_with_index(
    index: &TextCoordIndex<'_>,
    wire_spans: &[WireSpan],
) -> Result<Vec<CodePointSpan>, SpanError> {
    if wire_spans.is_empty() {
        return Ok(Vec::new());
    }
    let total = index.utf16_len();
    let mut converted = Vec::with_capacity(wire_spans.len());

    for span in wire_spans {
        if span.start >= span.end || span.end > total {
            return Err(SpanError::InvalidRange);
        }
        let cp_range = index.utf16_to_codepoints(span.range())?;
        let selection = index.slice_codepoints(cp_range)?;
        converted.push(CodePointSpan {
            start: cp_range.start,
            end: cp_range.end,
            text: selection.to_owned(),
            suggestion_id: span.suggestion_id.clone(),
        });
    }

    Ok(converted)
}

/// Validates wire UTF-16 spans against `text` and returns a canonical copy sorted by `start`.
///
/// Mirrors `server/spans.py::validate_wire_spans`:
/// 1. Rejects `spans.len() > MAX_ACCEPTED_SPANS` with [`SpanError::TooManySpans`].
/// 2. Rejects empty (`start >= end`), out-of-bounds (`end > utf16_len`), or surrogate-midpoint
///    ranges with [`SpanError::InvalidRange`].
/// 3. Rejects slices not matching `span.text` verbatim with [`SpanError::TextMismatch`].
/// 4. Sorts stably by `start` and rejects overlapping ranges (`start < prev_end`) with
///    [`SpanError::Overlap`].
pub fn validate_wire_spans(text: &str, spans: &[WireSpan]) -> Result<Vec<WireSpan>, SpanError> {
    if spans.len() > MAX_ACCEPTED_SPANS {
        return Err(SpanError::TooManySpans);
    }
    if spans.is_empty() {
        return Ok(Vec::new());
    }
    let index = TextCoordIndex::new(text);
    validate_wire_spans_with_index(&index, spans)
}

/// Converts wire UTF-16 spans into Unicode code-point spans (`revision_spans` representation).
///
/// Mirrors `server/spans.py::wire_to_codepoints`.
pub fn wire_to_codepoints(
    text: &str,
    wire_spans: &[WireSpan],
) -> Result<Vec<CodePointSpan>, SpanError> {
    if wire_spans.is_empty() {
        return Ok(Vec::new());
    }
    let index = TextCoordIndex::new(text);
    wire_to_codepoints_with_index(&index, wire_spans)
}

/// Validates wire UTF-16 spans and converts them into sorted Unicode code-point spans in one pass.
///
/// Mirrors `server/spans.py::normalize_accepted_spans`.
pub fn normalize_accepted_spans(
    text: &str,
    spans: &[WireSpan],
) -> Result<Vec<CodePointSpan>, SpanError> {
    if spans.len() > MAX_ACCEPTED_SPANS {
        return Err(SpanError::TooManySpans);
    }
    if spans.is_empty() {
        return Ok(Vec::new());
    }
    let index = TextCoordIndex::new(text);
    let validated = validate_wire_spans_with_index(&index, spans)?;
    wire_to_codepoints_with_index(&index, &validated)
}

/// Slices `text` by a half-open Unicode code-point interval `[range.start, range.end)` in `O(end)`
/// time and `O(1)` extra space.
pub fn slice_by_codepoints(text: &str, range: CodePointRange) -> Result<&str, SpanError> {
    if range.start > range.end {
        return Err(SpanError::InvalidRange);
    }
    let mut start_byte: Option<usize> = (range.start == 0).then_some(0);
    let mut end_byte: Option<usize> = (range.end == 0).then_some(0);
    if let (Some(sb), Some(eb)) = (start_byte, end_byte) {
        return text.get(sb..eb).ok_or(SpanError::InvalidRange);
    }

    let mut cp_count = 0usize;
    for (byte_idx, ch) in text.char_indices() {
        if cp_count == range.start {
            start_byte = Some(byte_idx);
        }
        if cp_count == range.end {
            end_byte = Some(byte_idx);
            break;
        }
        cp_count += 1;
        let after_byte = byte_idx + ch.len_utf8();
        if cp_count == range.start {
            start_byte = Some(after_byte);
        }
        if cp_count == range.end {
            end_byte = Some(after_byte);
            break;
        }
    }

    match (start_byte, end_byte) {
        (Some(sb), Some(eb)) => text.get(sb..eb).ok_or(SpanError::InvalidRange),
        _ => Err(SpanError::InvalidRange),
    }
}

/// Verifies that the half-open Unicode code-point slice `raw[start..end]` is non-empty and equals
/// `quote` verbatim (`AGENTS.md` §2.1 evidence invariant).
#[must_use]
pub fn verify_evidence_quote(raw: &str, start: usize, end: usize, quote: &str) -> bool {
    if start >= end || quote.is_empty() {
        return false;
    }
    matches!(
        slice_by_codepoints(raw, CodePointRange { start, end }),
        Ok(actual) if actual == quote
    )
}

/// Encodes wire spans into canonical compact JSON matching
/// `json.dumps(spans, ensure_ascii=False, sort_keys=True, separators=(",", ":"))`.
#[must_use]
pub fn encode_wire_spans(spans: &[WireSpan]) -> String {
    let mut out = String::with_capacity(2 + spans.len().saturating_mul(64));
    out.push('[');
    for (idx, span) in spans.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        let _ = write!(
            out,
            "{{\"end\":{},\"start\":{},\"suggestion_id\":",
            span.end, span.start
        );
        write_canonical_string(&span.suggestion_id, &mut out);
        out.push_str(",\"text\":");
        write_canonical_string(&span.text, &mut out);
        out.push('}');
    }
    out.push(']');
    out
}

#[cfg(test)]
mod tests {
    use proptest::prelude::*;

    use super::*;
    use crate::canonical::canonical_json;

    #[test]
    fn exact_chinese_error_messages_match_python_spans_module() {
        assert_eq!(SpanError::InvalidRange.to_string(), "补全来源范围无效");
        assert_eq!(SpanError::TooManySpans.to_string(), "补全来源数量超过上限");
        assert_eq!(
            SpanError::TextMismatch.to_string(),
            "补全文本已变化，请刷新来源标记"
        );
        assert_eq!(SpanError::Overlap.to_string(), "补全来源范围无效或重叠");
    }

    #[test]
    fn text_coord_index_handles_ascii_cjk_surrogate_and_zwj_emojis() {
        // "A甲🙂👨‍👩‍👧‍👦🏳️‍🌈Z"
        // 'A'          : cp 0..1, u16 0..1,   u8 0..1
        // '甲'         : cp 1..2, u16 1..2,   u8 1..4
        // '🙂'         : cp 2..3, u16 2..4,   u8 4..8   (u16=3 is surrogate midpoint)
        // "👨‍👩‍👧‍👦"     : cp 3..10 (7 cps), u16 4..15 (11 units), u8 8..33 (25 bytes)
        // "🏳️‍🌈"       : cp 10..14 (4 cps), u16 15..21 (6 units), u8 33..47 (14 bytes)
        // 'Z'          : cp 14..15, u16 21..22, u8 47..48
        let text = "A甲🙂👨‍👩‍👧‍👦🏳️‍🌈Z";
        let idx = TextCoordIndex::new(text);

        assert_eq!(idx.codepoint_len(), 15);
        assert_eq!(idx.utf16_len(), 22);
        assert_eq!(idx.utf8_len(), 48);

        assert_eq!(idx.slice_utf16(Utf16Range::new(2, 4)), Ok("🙂"));
        assert_eq!(
            idx.utf16_to_codepoints(Utf16Range::new(2, 4)),
            Ok(CodePointRange::new(2, 3))
        );
        assert_eq!(idx.slice_utf16(Utf16Range::new(4, 15)), Ok("👨‍👩‍👧‍👦"));
        assert_eq!(
            idx.utf16_to_codepoints(Utf16Range::new(4, 15)),
            Ok(CodePointRange::new(3, 10))
        );
        assert_eq!(idx.slice_utf16(Utf16Range::new(15, 21)), Ok("🏳️‍🌈"));
        assert_eq!(
            idx.utf16_to_codepoints(Utf16Range::new(15, 21)),
            Ok(CodePointRange::new(10, 14))
        );

        assert_eq!(idx.slice_utf8(Utf8ByteRange::new(1, 4)), Ok("甲"));
        assert_eq!(
            idx.slice_utf8(Utf8ByteRange::new(2, 4)),
            Err(SpanError::InvalidRange)
        );
        assert_eq!(
            idx.slice_utf8(Utf8ByteRange::new(4, 2)),
            Err(SpanError::InvalidRange)
        );
        assert_eq!(
            idx.slice_utf8(Utf8ByteRange::new(0, 99)),
            Err(SpanError::InvalidRange)
        );

        // Surrogate midpoints inside 🙂 (3), 👨‍👩‍👧‍👦 (5, 8, 11, 14), and 🏳️‍🌈 (16, 20) MUST fail.
        for bad_u16 in [3usize, 5, 8, 11, 14, 16, 20] {
            assert!(!idx.is_valid_utf16_boundary(bad_u16));
            assert_eq!(
                idx.utf16_offset_to_codepoint(bad_u16),
                Err(SpanError::InvalidRange)
            );
            assert_eq!(
                idx.slice_utf16(Utf16Range::new(0, bad_u16)),
                Err(SpanError::InvalidRange)
            );
            assert_eq!(
                idx.slice_utf16(Utf16Range::new(bad_u16, 22)),
                Err(SpanError::InvalidRange)
            );
        }
    }

    #[test]
    fn validate_and_normalize_accepted_spans_sorts_and_converts() {
        let text = "辅助🙂手写👨‍👩‍👧‍👦结尾";
        // '辅'(0..1), '助'(1..2), '🙂'(u16 2..4, cp 2..3), '手'(u16 4..5, cp 3..4),
        // '写'(u16 5..6, cp 4..5), '👨‍👩‍👧‍👦'(u16 6..17, cp 5..12), '结'(u16 17..18, cp 12..13), '尾'(u16 18..19, cp 13..14)
        let span_second = WireSpan::new(6, 17, "👨‍👩‍👧‍👦", "sug-family");
        let span_first = WireSpan::new(0, 4, "辅助🙂", "sug-smile");

        // Passed out-of-order: validate_wire_spans sorts by start.
        let validated = validate_wire_spans(text, &[span_second.clone(), span_first.clone()])
            .expect("valid non-overlapping spans");
        assert_eq!(validated, vec![span_first.clone(), span_second.clone()]);

        // Touching half-open boundary [0, 4) and [4, 6) is allowed (not overlapping).
        let span_touching = WireSpan::new(4, 6, "手写", "sug-mid");
        let normalized = normalize_accepted_spans(text, &[span_second, span_touching, span_first])
            .expect("touching spans should normalize");
        assert_eq!(
            normalized,
            vec![
                CodePointSpan::new(0, 3, "辅助🙂", "sug-smile"),
                CodePointSpan::new(3, 5, "手写", "sug-mid"),
                CodePointSpan::new(5, 12, "👨‍👩‍👧‍👦", "sug-family"),
            ]
        );
    }

    #[test]
    fn validate_wire_spans_rejects_surrogate_split_mismatch_overlap_and_limit() {
        let text = "甲🙂乙";

        // Surrogate midpoint end (2..3 splits '🙂' at u16 1..3)
        let err = validate_wire_spans(text, &[WireSpan::new(1, 2, "🙂", "s")])
            .expect_err("surrogate split end must fail");
        assert_eq!(err, SpanError::InvalidRange);
        assert_eq!(err.to_string(), "补全来源范围无效");

        // Surrogate midpoint start
        let err = validate_wire_spans(text, &[WireSpan::new(2, 3, "🙂", "s")])
            .expect_err("surrogate split start must fail");
        assert_eq!(err, SpanError::InvalidRange);

        // Empty range (start == end) and empty text with non-empty span
        assert_eq!(
            validate_wire_spans(text, &[WireSpan::new(1, 1, "", "s")]),
            Err(SpanError::InvalidRange)
        );
        assert_eq!(validate_wire_spans("", &[]), Ok(vec![]));
        assert_eq!(
            validate_wire_spans("", &[WireSpan::new(0, 1, "a", "s")]),
            Err(SpanError::InvalidRange)
        );

        // Out of bounds
        assert_eq!(
            validate_wire_spans(text, &[WireSpan::new(0, 5, text, "s")]),
            Err(SpanError::InvalidRange)
        );

        // Text mismatch
        let err = validate_wire_spans(text, &[WireSpan::new(0, 1, "乙", "s")])
            .expect_err("mismatched text must fail");
        assert_eq!(err, SpanError::TextMismatch);
        assert_eq!(err.to_string(), "补全文本已变化，请刷新来源标记");

        // Overlap after sorting
        let overlap = [
            WireSpan::new(1, 3, "bc", "s2"),
            WireSpan::new(0, 2, "ab", "s1"),
        ];
        let err = validate_wire_spans("abcd", &overlap).expect_err("overlap must fail");
        assert_eq!(err, SpanError::Overlap);
        assert_eq!(err.to_string(), "补全来源范围无效或重叠");

        // Exceeds MAX_ACCEPTED_SPANS (101 spans)
        let too_many: Vec<WireSpan> = (0..=MAX_ACCEPTED_SPANS)
            .map(|_| WireSpan::new(0, 1, "甲", "s"))
            .collect();
        let err = validate_wire_spans(text, &too_many).expect_err(">100 spans must fail");
        assert_eq!(err, SpanError::TooManySpans);
        assert_eq!(err.to_string(), "补全来源数量超过上限");
    }

    #[test]
    fn verify_evidence_quote_and_slice_by_codepoints() {
        let raw = "思考👨‍👩‍👧‍👦图谱🏳️‍🌈证据";
        assert_eq!(
            slice_by_codepoints(raw, CodePointRange::new(0, 2)),
            Ok("思考")
        );
        assert_eq!(
            slice_by_codepoints(raw, CodePointRange::new(2, 9)),
            Ok("👨‍👩‍👧‍👦")
        );
        assert_eq!(
            slice_by_codepoints(raw, CodePointRange::new(11, 15)),
            Ok("🏳️‍🌈")
        );
        assert_eq!(slice_by_codepoints(raw, CodePointRange::new(2, 2)), Ok(""));
        assert_eq!(
            slice_by_codepoints(raw, CodePointRange::new(5, 4)),
            Err(SpanError::InvalidRange)
        );
        assert_eq!(
            slice_by_codepoints(raw, CodePointRange::new(0, 18)),
            Err(SpanError::InvalidRange)
        );

        assert!(verify_evidence_quote(raw, 2, 9, "👨‍👩‍👧‍👦"));
        assert!(verify_evidence_quote(raw, 11, 15, "🏳️‍🌈"));
        // Empty quote / empty range must return false
        assert!(!verify_evidence_quote(raw, 2, 2, ""));
        assert!(!verify_evidence_quote(raw, 2, 9, "🏳️‍🌈"));
        assert!(!verify_evidence_quote(raw, 0, 99, "思考"));
    }

    #[test]
    fn encode_wire_spans_outputs_sorted_key_canonical_json() {
        let spans = vec![WireSpan::new(0, 4, "辅助🙂", "sug-\"1\"")];
        let encoded = encode_wire_spans(&spans);
        assert_eq!(
            encoded,
            r#"[{"end":4,"start":0,"suggestion_id":"sug-\"1\"","text":"辅助🙂"}]"#
        );
        let value = serde_json::to_value(&spans).expect("to_value");
        assert_eq!(
            encoded,
            canonical_json(&value).expect("canonical_json parity")
        );
    }

    proptest! {
        #[test]
        fn prop_three_coordinate_bijection_and_surrogate_rejection(s in ".*") {
            let idx = TextCoordIndex::new(&s);
            let chars: Vec<char> = s.chars().collect();
            let utf16_units: Vec<u16> = s.encode_utf16().collect();

            prop_assert_eq!(idx.codepoint_len(), chars.len());
            prop_assert_eq!(idx.utf16_len(), utf16_units.len());
            prop_assert_eq!(idx.utf8_len(), s.len());

            // Every valid code point offset maps cleanly across UTF-16 and UTF-8 and back.
            for cp in 0..=chars.len() {
                let u16_off = idx.codepoint_to_utf16_offset(cp).expect("cp->u16");
                let u8_off = idx.codepoint_to_utf8_offset(cp).expect("cp->u8");
                prop_assert_eq!(idx.utf16_offset_to_codepoint(u16_off), Ok(cp));
                prop_assert_eq!(idx.utf8_offset_to_codepoint(u8_off), Ok(cp));
                prop_assert_eq!(idx.utf16_offset_to_utf8(u16_off), Ok(u8_off));
                prop_assert_eq!(idx.utf8_offset_to_utf16_offset(u8_off), Ok(u16_off));
            }

            // Every UTF-16 low surrogate position (0xDC00..=0xDFFF) MUST be rejected.
            for (u16_pos, &unit) in utf16_units.iter().enumerate() {
                if (0xDC00..=0xDFFF).contains(&unit) {
                    prop_assert_eq!(
                        idx.utf16_offset_to_codepoint(u16_pos),
                        Err(SpanError::InvalidRange)
                    );
                } else {
                    prop_assert!(idx.utf16_offset_to_codepoint(u16_pos).is_ok());
                }
            }
        }

        #[test]
        fn prop_valid_non_overlapping_spans_roundtrip_to_codepoints(
            s in ".{1,60}",
            raw_cuts in prop::collection::btree_set(0usize..61, 2..12),
        ) {
            let idx = TextCoordIndex::new(&s);
            let cp_len = idx.codepoint_len();
            let cuts: Vec<usize> = raw_cuts.into_iter().filter(|&c| c <= cp_len).collect();
            if cuts.len() >= 2 {
                let mut wire_spans = Vec::new();
                for pair in cuts.windows(2) {
                    let (cp_s, cp_e) = (pair[0], pair[1]);
                    if cp_s < cp_e {
                        let u16_range = idx
                            .codepoints_to_utf16(CodePointRange::new(cp_s, cp_e))
                            .expect("valid cp range");
                        let sub = slice_by_codepoints(&s, CodePointRange::new(cp_s, cp_e))
                            .expect("slice_by_codepoints");
                        prop_assert!(verify_evidence_quote(&s, cp_s, cp_e, sub));
                        wire_spans.push(WireSpan::new(
                            u16_range.start,
                            u16_range.end,
                            sub,
                            format!("sug-{cp_s}-{cp_e}"),
                        ));
                    }
                }
                // Reverse input order to exercise sorting in `normalize_accepted_spans`.
                let mut reversed = wire_spans.clone();
                reversed.reverse();
                let cp_spans = normalize_accepted_spans(&s, &reversed)
                    .expect("disjoint valid spans must normalize");
                prop_assert_eq!(cp_spans.len(), wire_spans.len());
                for (w, c) in wire_spans.iter().zip(cp_spans.iter()) {
                    prop_assert_eq!(&w.text, &c.text);
                    prop_assert!(verify_evidence_quote(&s, c.start, c.end, &c.text));
                }

                let encoded = encode_wire_spans(&wire_spans);
                let as_val = serde_json::to_value(&wire_spans).expect("to_value");
                prop_assert_eq!(encoded, canonical_json(&as_val).expect("canonical"));
            }
        }
    }
}
