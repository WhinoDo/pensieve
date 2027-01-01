//! Bounded CSV and TSV decoding, control-character screening, strict quote validation, and TSV normalization.

use std::borrow::Cow;

use crate::types::{
    write_table_row_with_max_cols, BoundedTextWriter, DocExtension, ExtractResult, ExtractionError,
    MAX_CELLS, MAX_COLUMNS, MAX_CONTENT, MAX_ROWS,
};

pub const DELIMITED_WARNING: &str =
    "已转换为制表符分列文本；引号保留单元格内的换行，不保存原文件。";

#[derive(Debug, Clone, Copy)]
pub(crate) struct DelimitedLimits {
    pub max_rows: usize,
    pub max_columns: usize,
    pub max_cells: usize,
    pub max_content: usize,
}

impl Default for DelimitedLimits {
    fn default() -> Self {
        Self {
            max_rows: MAX_ROWS,
            max_columns: MAX_COLUMNS,
            max_cells: MAX_CELLS,
            max_content: MAX_CONTENT,
        }
    }
}

/// Extracts and normalizes CSV or TSV bytes into tab-delimited UTF-8 text.
pub fn extract_delimited(
    data: &[u8],
    extension: DocExtension,
) -> Result<ExtractResult, ExtractionError> {
    extract_delimited_with_limits(data, extension, DelimitedLimits::default())
}

pub(crate) fn extract_delimited_with_limits(
    data: &[u8],
    extension: DocExtension,
    limits: DelimitedLimits,
) -> Result<ExtractResult, ExtractionError> {
    let delimiter = match extension {
        DocExtension::Csv => b',',
        DocExtension::Tsv => b'\t',
        _ => return Err(ExtractionError::UnsupportedFormat),
    };

    let decoded = decode_table_text(data)?;
    if decoded.contains('\0') {
        return Err(ExtractionError::TableContainsNul);
    }
    if decoded
        .chars()
        .any(|c| ((c as u32) < 32 && !matches!(c, '\t' | '\r' | '\n')) || (c as u32) == 127)
    {
        return Err(ExtractionError::TableContainsControlChars);
    }

    // Rust's `csv` crate intentionally accepts unterminated quotes (`"abc`) and trailing
    // characters after closing quotes (`"a"b,c`) without error. Pre-validate strict Python
    // `csv.reader(..., strict=True)` quoting and per-cell char bounds, and track empty lines.
    validate_strict_csv_quoting(&decoded, delimiter as char, limits.max_content)?;

    let mut output = BoundedTextWriter::with_limit(limits.max_content);
    let mut total_rows = 0usize;
    let mut total_cells = 0usize;
    let mut has_text = false;

    // `csv::ReaderBuilder` skips completely empty lines (`\n` or `\r\n`), whereas Python's
    // `csv.reader` emits `[]` (`"\n"`) for empty lines. Walk top-level physical records or
    // feed records through `csv::ReaderBuilder` while preserving blank records accurately.
    let mut reader = csv::ReaderBuilder::new()
        .delimiter(delimiter)
        .has_headers(false)
        .flexible(true)
        .quoting(true)
        .double_quote(true)
        .comment(None)
        .terminator(csv::Terminator::CRLF)
        .from_reader(decoded.as_bytes());

    let blank_before_records = scan_blank_line_positions(&decoded, delimiter as char);
    let mut record_idx = 0usize;
    let mut record = csv::StringRecord::new();

    while reader
        .read_record(&mut record)
        .map_err(|_| ExtractionError::CorruptTableFormat)?
    {
        if let Some(&blanks) = blank_before_records.get(record_idx) {
            for _ in 0..blanks {
                total_rows += 1;
                if total_rows > limits.max_rows {
                    return Err(ExtractionError::TableRowsOrCellsExceeded);
                }
                write_table_row_with_max_cols::<&str>(&mut output, &[], limits.max_columns)?;
            }
        }
        record_idx += 1;

        total_rows += 1;
        let field_count = record.len();
        total_cells = total_cells.saturating_add(field_count);
        if total_rows > limits.max_rows || total_cells > limits.max_cells {
            return Err(ExtractionError::TableRowsOrCellsExceeded);
        }

        let fields: Vec<&str> = record.iter().collect();
        for &field in &fields {
            if field.chars().count() > limits.max_content {
                return Err(ExtractionError::TableFieldTooLarge);
            }
        }
        let row_has_text = write_table_row_with_max_cols(&mut output, &fields, limits.max_columns)?;
        has_text = has_text || row_has_text;
    }

    // Emit any trailing blank lines after the last non-blank record.
    if let Some(&trailing_blanks) = blank_before_records.get(record_idx) {
        for _ in 0..trailing_blanks {
            total_rows += 1;
            if total_rows > limits.max_rows {
                return Err(ExtractionError::TableRowsOrCellsExceeded);
            }
            write_table_row_with_max_cols::<&str>(&mut output, &[], limits.max_columns)?;
        }
    }

    if !has_text {
        return Err(ExtractionError::EmptyExtractedText);
    }

    Ok(ExtractResult {
        content: output.into_string(),
        warnings: vec![DELIMITED_WARNING.to_string()],
    })
}

/// Decodes UTF-16 LE/BE with BOM (via safe `u16` + `char::decode_utf16`) or UTF-8 (stripping UTF-8 BOM).
pub(crate) fn decode_table_text(data: &[u8]) -> Result<Cow<'_, str>, ExtractionError> {
    if let Some(rest) = data.strip_prefix(b"\xFF\xFE") {
        return decode_utf16_bytes(rest, true).map(Cow::Owned);
    }
    if let Some(rest) = data.strip_prefix(b"\xFE\xFF") {
        return decode_utf16_bytes(rest, false).map(Cow::Owned);
    }
    let text = std::str::from_utf8(data).map_err(|_| ExtractionError::UnrecognizedTableEncoding)?;
    let stripped = text.strip_prefix('\u{feff}').unwrap_or(text);
    Ok(Cow::Borrowed(stripped))
}

pub(crate) fn decode_utf16_bytes(
    bytes: &[u8],
    little_endian: bool,
) -> Result<String, ExtractionError> {
    if !bytes.len().is_multiple_of(2) {
        return Err(ExtractionError::UnrecognizedTableEncoding);
    }
    let (chunks, _) = bytes.as_chunks::<2>();
    let units = chunks.iter().map(|&pair| {
        if little_endian {
            u16::from_le_bytes(pair)
        } else {
            u16::from_be_bytes(pair)
        }
    });
    let mut out = String::with_capacity(bytes.len() / 2);
    for decoded in char::decode_utf16(units) {
        let ch = decoded.map_err(|_| ExtractionError::UnrecognizedTableEncoding)?;
        out.push(ch);
    }
    Ok(out)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum CsvQuoteState {
    StartRecord,
    StartField,
    InField,
    InQuotedField,
    QuoteInQuotedField,
}

/// Validates CPython `_csv` `strict=True` quoting rules and per-field Unicode character cap.
fn validate_strict_csv_quoting(
    text: &str,
    delimiter: char,
    max_field_chars: usize,
) -> Result<(), ExtractionError> {
    let mut state = CsvQuoteState::StartRecord;
    let mut field_chars = 0usize;
    let mut chars = text.chars().peekable();

    while let Some(ch) = chars.next() {
        match state {
            CsvQuoteState::StartRecord => {
                if ch == '\n' {
                    continue;
                }
                if ch == '\r' {
                    if chars.peek() == Some(&'\n') {
                        let _ = chars.next();
                    }
                    continue;
                }
                field_chars = 0;
                if ch == '"' {
                    state = CsvQuoteState::InQuotedField;
                } else if ch == delimiter {
                    state = CsvQuoteState::StartField;
                } else {
                    field_chars = 1;
                    if field_chars > max_field_chars {
                        return Err(ExtractionError::TableFieldTooLarge);
                    }
                    state = CsvQuoteState::InField;
                }
            }
            CsvQuoteState::StartField => {
                field_chars = 0;
                if ch == '\n' {
                    state = CsvQuoteState::StartRecord;
                } else if ch == '\r' {
                    if chars.peek() == Some(&'\n') {
                        let _ = chars.next();
                    }
                    state = CsvQuoteState::StartRecord;
                } else if ch == '"' {
                    state = CsvQuoteState::InQuotedField;
                } else if ch == delimiter {
                    // stay in StartField
                } else {
                    field_chars = 1;
                    if field_chars > max_field_chars {
                        return Err(ExtractionError::TableFieldTooLarge);
                    }
                    state = CsvQuoteState::InField;
                }
            }
            CsvQuoteState::InField => {
                if ch == '\n' {
                    field_chars = 0;
                    state = CsvQuoteState::StartRecord;
                } else if ch == '\r' {
                    if chars.peek() == Some(&'\n') {
                        let _ = chars.next();
                    }
                    field_chars = 0;
                    state = CsvQuoteState::StartRecord;
                } else if ch == delimiter {
                    field_chars = 0;
                    state = CsvQuoteState::StartField;
                } else {
                    field_chars += 1;
                    if field_chars > max_field_chars {
                        return Err(ExtractionError::TableFieldTooLarge);
                    }
                }
            }
            CsvQuoteState::InQuotedField => {
                if ch == '"' {
                    state = CsvQuoteState::QuoteInQuotedField;
                } else {
                    field_chars += 1;
                    if field_chars > max_field_chars {
                        return Err(ExtractionError::TableFieldTooLarge);
                    }
                }
            }
            CsvQuoteState::QuoteInQuotedField => {
                if ch == '"' {
                    field_chars += 1;
                    if field_chars > max_field_chars {
                        return Err(ExtractionError::TableFieldTooLarge);
                    }
                    state = CsvQuoteState::InQuotedField;
                } else if ch == delimiter {
                    field_chars = 0;
                    state = CsvQuoteState::StartField;
                } else if ch == '\n' {
                    field_chars = 0;
                    state = CsvQuoteState::StartRecord;
                } else if ch == '\r' {
                    if chars.peek() == Some(&'\n') {
                        let _ = chars.next();
                    }
                    field_chars = 0;
                    state = CsvQuoteState::StartRecord;
                } else {
                    return Err(ExtractionError::CorruptTableFormat);
                }
            }
        }
    }

    if state == CsvQuoteState::InQuotedField {
        return Err(ExtractionError::CorruptTableFormat);
    }
    Ok(())
}

/// Counts blank records skipped by `csv::ReaderBuilder` before each non-blank record (plus trailing blanks).
fn scan_blank_line_positions(text: &str, _delimiter: char) -> Vec<usize> {
    let mut blanks_before = Vec::new();
    let mut pending_blanks = 0usize;
    let mut in_quotes = false;
    let mut record_has_bytes = false;
    let mut chars = text.chars().peekable();

    while let Some(ch) = chars.next() {
        if in_quotes {
            if ch == '"' {
                if chars.peek() == Some(&'"') {
                    let _ = chars.next();
                } else {
                    in_quotes = false;
                }
            }
            continue;
        }
        match ch {
            '"' => {
                record_has_bytes = true;
                in_quotes = true;
            }
            '\n' => {
                if record_has_bytes {
                    blanks_before.push(pending_blanks);
                    pending_blanks = 0;
                    record_has_bytes = false;
                } else {
                    pending_blanks += 1;
                }
            }
            '\r' => {
                if chars.peek() == Some(&'\n') {
                    let _ = chars.next();
                }
                if record_has_bytes {
                    blanks_before.push(pending_blanks);
                    pending_blanks = 0;
                    record_has_bytes = false;
                } else {
                    pending_blanks += 1;
                }
            }
            _ => {
                record_has_bytes = true;
            }
        }
    }

    if record_has_bytes {
        blanks_before.push(pending_blanks);
        pending_blanks = 0;
    }
    blanks_before.push(pending_blanks);
    blanks_before
}
