//! Pure-Rust port of `server/inbox.py` validation, SHA-256 deduplication hashing,
//! and privacy-preserving `normalize_safe_source_path`.

use std::sync::OnceLock;

use chrono::{DateTime, FixedOffset};
use pensieve_domain::sha256_hex;
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use thiserror::Error;

use crate::types::{MAX_CONTENT, MAX_DOCUMENTS, MAX_TOTAL_CONTENT};

/// Source origin kind for an immutable inbox document.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SourceKind {
    File,
    Paste,
}

impl SourceKind {
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::File => "file",
            Self::Paste => "paste",
        }
    }
}

/// Validated inbox document preserving exact original spelling of `title`, `content`, and `source_modified_at`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ValidatedInboxDocument {
    pub title: String,
    pub content: String,
    pub source_kind: SourceKind,
    pub source_path: Option<String>,
    pub source_modified_at: Option<String>,
}

/// Validation errors matching `server/inbox.py` `SchemaError` messages byte-for-byte.
#[derive(Debug, Clone, PartialEq, Eq, Error)]
pub enum InboxValidationError {
    #[error("来源时间必须是带时区的 ISO8601 日期时间")]
    TimestampFormatInvalid,
    #[error("来源时间不是有效日期时间")]
    TimestampCalendarInvalid,
    #[error("来源时间必须包含时区")]
    TimestampMissingTimezone,
    #[error("每份资料必须是对象")]
    DocumentNotObject,
    #[error("标题不能为空，且不得超过 300 个字符或包含 NUL")]
    InvalidTitle,
    #[error("正文不能为空")]
    EmptyContent,
    #[error("单份资料正文不得超过 1,000,000 个字符")]
    ContentExceedsLimit,
    #[error("正文不能包含 NUL")]
    ContentContainsNul,
    #[error("来源类型必须是 file 或 paste")]
    InvalidSourceKind,
    #[error("来源路径须为不超过 2048 个字符的非空相对路径")]
    InvalidSourcePathLengthOrEmpty,
    #[error("来源路径仅支持正斜杠相对路径，不能含绝对路径、盘符、空段或 . / ..")]
    UnsafeSourcePath,
    #[error("文件资料必须包含来源相对路径")]
    MissingFileSourcePath,
    #[error("资料包含无效 Unicode 字符")]
    InvalidUnicode,
    #[error("每批最多导入 500 份资料")]
    TooManyDocumentsInBatch,
    #[error("每批正文总计不得超过 10,000,000 个字符")]
    TotalBatchContentExceedsLimit,
    #[error("资料必须是有效的 JSON 数据")]
    InvalidBatchJson,
}

fn timestamp_regex() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        #[allow(clippy::expect_used)]
        Regex::new(
            r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$",
        )
        .expect("static ISO8601 timestamp regex must compile")
    })
}

fn url_scheme_regex() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        #[allow(clippy::expect_used)]
        Regex::new(r"^([A-Za-z][A-Za-z0-9+.-]*)://(.*)$")
            .expect("static URL scheme regex must compile")
    })
}

fn windows_drive_prefix_regex() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        #[allow(clippy::expect_used)]
        Regex::new(r"^/?[A-Za-z]:+/*").expect("static Windows drive regex must compile")
    })
}

fn home_dir_prefix_regex() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        #[allow(clippy::expect_used)]
        Regex::new(r"(?i)^/?(?:Users|home)/[^/]+(?:/|$)")
            .expect("static home prefix regex must compile")
    })
}

/// Validates an explicit ISO-8601 timestamp with timezone offset without altering its stored spelling.
///
/// Mirrors `server/inbox.py::validate_timestamp`.
pub fn validate_timestamp(value: &str) -> Result<DateTime<FixedOffset>, InboxValidationError> {
    if value.len() > 64 || !timestamp_regex().is_match(value) {
        return Err(InboxValidationError::TimestampFormatInvalid);
    }
    // Python's `datetime.fromisoformat` rejects leap seconds `:60`, whereas RFC3339 permits them.
    if value.get(17..19).is_none_or(|sec| sec > "59") {
        return Err(InboxValidationError::TimestampCalendarInvalid);
    }
    DateTime::parse_from_rfc3339(value).map_err(|_| InboxValidationError::TimestampCalendarInvalid)
}

/// Computes the 64-character lowercase hexadecimal SHA-256 hash of UTF-8 document content.
///
/// Mirrors `server/inbox.py::document_hash`.
#[must_use]
pub fn document_hash(content: &str) -> String {
    sha256_hex(content.as_bytes())
}

fn is_bare_os_home_root(segment: &str) -> bool {
    segment.eq_ignore_ascii_case("users") || segment.eq_ignore_ascii_case("home")
}

fn is_windows_drive_segment(segment: &str) -> bool {
    let bytes = segment.as_bytes();
    bytes.len() >= 2 && bytes[0].is_ascii_alphabetic() && bytes[1..].iter().all(|&b| b == b':')
}

/// Normalizes arbitrary external paths or URLs into a backup-safe relative forward-slash path,
/// stripping URL schemes/queries/fragments, `file://localhost/`, Windows drives (`C:` / `/C:/`),
/// and personal OS home prefixes (`(?i)^/?(?:Users|home)/[^/]+/`) in a fail-closed fixed-point
/// loop after collapsing `//` and `.`/`..` segments for open-source privacy.
///
/// Mirrors and hardens `server/inbox.py::normalize_safe_source_path`.
#[must_use]
pub fn normalize_safe_source_path(raw: &str) -> Option<String> {
    let mut text = raw.replace('\0', "");
    text = text.trim().to_string();
    if text.is_empty() {
        return None;
    }

    if let Some(caps) = url_scheme_regex().captures(&text) {
        let scheme = caps.get(1).map_or("", |m| m.as_str());
        let after_scheme = caps.get(2).map_or("", |m| m.as_str());
        let no_query = after_scheme
            .split('?')
            .next()
            .unwrap_or("")
            .split('#')
            .next()
            .unwrap_or("");
        let mut remainder = no_query.replace('\\', "/");
        if scheme.eq_ignore_ascii_case("file") {
            let lower_rem = remainder.to_ascii_lowercase();
            if lower_rem == "localhost" {
                remainder.clear();
            } else if lower_rem.starts_with("localhost/") {
                remainder = remainder["localhost/".len()..].to_string();
            }
        }
        text = remainder;
    } else {
        text = text.replace('\\', "/");
    }

    const MAX_NORMALIZE_ROUNDS: usize = 16;
    let mut current = text;
    let mut converged = false;
    for _ in 0..MAX_NORMALIZE_ROUNDS {
        let collapsed = collapse_relative_segments(&current)?;
        if collapsed.is_empty() || is_bare_os_home_root(&collapsed) {
            return None;
        }
        let no_drive = windows_drive_prefix_regex()
            .replace(&collapsed, "")
            .into_owned();
        if no_drive.is_empty() || is_bare_os_home_root(&no_drive) {
            return None;
        }
        let after_drive = collapse_relative_segments(&no_drive)?;
        if after_drive.is_empty() || is_bare_os_home_root(&after_drive) {
            return None;
        }
        let no_home = home_dir_prefix_regex()
            .replace(&after_drive, "")
            .into_owned();
        if no_home.is_empty() || is_bare_os_home_root(&no_home) {
            return None;
        }
        let next = collapse_relative_segments(&no_home)?;
        if next.is_empty() || is_bare_os_home_root(&next) {
            return None;
        }
        if next == current {
            converged = true;
            break;
        }
        current = next;
    }

    if !converged {
        return None;
    }

    let mut cleaned = current;
    if cleaned.chars().count() > 2048 {
        let truncated: String = cleaned.chars().take(2048).collect();
        cleaned = truncated.trim_end_matches('/').to_string();
    }

    if cleaned.is_empty()
        || is_bare_os_home_root(&cleaned)
        || cleaned.starts_with('/')
        || cleaned.contains('\\')
        || has_windows_drive(&cleaned)
        || windows_drive_prefix_regex().is_match(&cleaned)
        || home_dir_prefix_regex().is_match(&cleaned)
        || cleaned
            .split('/')
            .any(|part| part.is_empty() || part == "." || part == "..")
    {
        return None;
    }
    Some(cleaned)
}

fn collapse_relative_segments(input: &str) -> Option<String> {
    let mut stack: Vec<&str> = Vec::new();
    for raw_part in input.split('/') {
        let part = raw_part.trim();
        if part.is_empty() || part == "." {
            continue;
        }
        if part == ".." {
            match stack.last().copied() {
                None => return None,
                Some(prev) if is_windows_drive_segment(prev) => return None,
                Some(_) => {
                    stack.pop();
                }
            }
        } else {
            stack.push(part);
        }
    }
    if stack.is_empty() {
        return None;
    }
    Some(stack.join("/"))
}

/// Validates a candidate inbox document JSON value while preserving its exact original text fields.
///
/// Mirrors `server/inbox.py::validate_document`.
pub fn validate_document(value: &Value) -> Result<ValidatedInboxDocument, InboxValidationError> {
    let Some(obj) = value.as_object() else {
        return Err(InboxValidationError::DocumentNotObject);
    };

    let Some(title) = obj.get("title").and_then(Value::as_str) else {
        return Err(InboxValidationError::InvalidTitle);
    };
    if title.trim().is_empty() || title.chars().count() > 300 || title.contains('\0') {
        return Err(InboxValidationError::InvalidTitle);
    }

    let Some(content) = obj.get("content").and_then(Value::as_str) else {
        return Err(InboxValidationError::EmptyContent);
    };
    if content.trim().is_empty() {
        return Err(InboxValidationError::EmptyContent);
    }
    if content.chars().count() > MAX_CONTENT {
        return Err(InboxValidationError::ContentExceedsLimit);
    }
    if content.contains('\0') {
        return Err(InboxValidationError::ContentContainsNul);
    }

    let source_kind = match obj.get("source_kind").and_then(Value::as_str) {
        Some("file") => SourceKind::File,
        Some("paste") => SourceKind::Paste,
        _ => return Err(InboxValidationError::InvalidSourceKind),
    };

    let source_path = match obj.get("source_path") {
        None | Some(Value::Null) => {
            if source_kind == SourceKind::File {
                return Err(InboxValidationError::MissingFileSourcePath);
            }
            None
        }
        Some(Value::String(sp)) => {
            validate_relative_source_path(sp)?;
            Some(sp.clone())
        }
        Some(_) => return Err(InboxValidationError::InvalidSourcePathLengthOrEmpty),
    };

    let source_modified_at = match obj.get("source_modified_at") {
        None | Some(Value::Null) => None,
        Some(Value::String(ts)) => {
            let _ = validate_timestamp(ts)?;
            Some(ts.clone())
        }
        Some(_) => return Err(InboxValidationError::TimestampFormatInvalid),
    };

    Ok(ValidatedInboxDocument {
        title: title.to_string(),
        content: content.to_string(),
        source_kind,
        source_path,
        source_modified_at,
    })
}

/// Validates batch document count (`<= MAX_DOCUMENTS`) and cumulative Unicode char budget (`<= MAX_TOTAL_CONTENT`),
/// returning the SHA-256 hex digest of the ASCII-escaped canonical JSON batch (`server/inbox.py::_request_hash`).
pub fn batch_request_hash(documents: &[Value]) -> Result<String, InboxValidationError> {
    if documents.len() > MAX_DOCUMENTS {
        return Err(InboxValidationError::TooManyDocumentsInBatch);
    }
    let total_chars: usize = documents
        .iter()
        .filter_map(Value::as_object)
        .filter_map(|o| o.get("content"))
        .filter_map(Value::as_str)
        .map(|s| s.chars().count())
        .sum();
    if total_chars > MAX_TOTAL_CONTENT {
        return Err(InboxValidationError::TotalBatchContentExceedsLimit);
    }

    let array_val = Value::Array(documents.to_vec());
    let canonical = pensieve_domain::canonical_json(&array_val)
        .map_err(|_| InboxValidationError::InvalidBatchJson)?;
    let ascii_escaped = escape_non_ascii_json(&canonical);
    Ok(sha256_hex(ascii_escaped.as_bytes()))
}

fn validate_relative_source_path(source_path: &str) -> Result<(), InboxValidationError> {
    if source_path.is_empty() || source_path.chars().count() > 2048 || source_path.contains('\0') {
        return Err(InboxValidationError::InvalidSourcePathLengthOrEmpty);
    }
    if source_path.starts_with('/')
        || source_path.contains('\\')
        || has_windows_drive(source_path)
        || source_path
            .split('/')
            .any(|part| part.is_empty() || part == "." || part == "..")
    {
        return Err(InboxValidationError::UnsafeSourcePath);
    }
    Ok(())
}

fn has_windows_drive(path: &str) -> bool {
    let bytes = path.as_bytes();
    if bytes.len() >= 2 && bytes[0].is_ascii_alphabetic() && bytes[1] == b':' {
        return true;
    }
    // UNC path `//host/share`
    path.starts_with("//")
}

/// Converts UTF-8 canonical JSON output into Python `json.dumps(..., ensure_ascii=True)` form.
fn escape_non_ascii_json(canonical_utf8: &str) -> String {
    let mut out = String::with_capacity(canonical_utf8.len());
    for ch in canonical_utf8.chars() {
        if ch.is_ascii() {
            out.push(ch);
        } else {
            let mut buf = [0u16; 2];
            for unit in ch.encode_utf16(&mut buf) {
                use std::fmt::Write as _;
                let _ = write!(out, "\\u{unit:04x}");
            }
        }
    }
    out
}
