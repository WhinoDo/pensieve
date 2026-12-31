//! Canonical JSON serialization and deterministic SHA-256 hashing.
//!
//! Matches Python's `json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))`
//! byte-for-byte for frozen `pensieve-mobile-sync/1` request, projection, and detail hashes.

use std::fmt::Write as _;

use serde_json::{Number, Value};
use sha2::{Digest, Sha256};

/// Maximum nesting depth permitted during canonical JSON serialization.
pub const MAX_JSON_DEPTH: usize = 128;

/// Errors produced during canonical JSON serialization.
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
pub enum CanonicalError {
    /// Non-finite (`NaN`, `Infinity`, `-Infinity`) or unrepresentable JSON number.
    #[error("non-finite JSON number cannot be canonically encoded: {0}")]
    NonFiniteNumber(String),
    /// JSON value nesting depth exceeded [`MAX_JSON_DEPTH`].
    #[error("JSON nesting depth exceeds maximum allowed depth of {max_depth}")]
    MaxDepthExceeded { max_depth: usize },
}

/// Serializes a [`serde_json::Value`] into Pensieve's canonical JSON form.
///
/// Rules (matching `server/sync/schema.py::canonical_json`):
/// - Object keys are recursively sorted in lexicographical Unicode scalar order.
/// - Compact `,` and `:` separators with zero extraneous whitespace.
/// - Raw UTF-8 is preserved for non-ASCII characters (`ensure_ascii=False`),
///   while `"` (`\"`), `\` (`\\`), `\b`, `\f`, `\n`, `\r`, `\t`, and other ASCII
///   control characters `U+0000..=U+001F` (`\u00xx`) are properly escaped.
/// - Rejects trees nested deeper than [`MAX_JSON_DEPTH`] with [`CanonicalError::MaxDepthExceeded`].
pub fn canonical_json(value: &Value) -> Result<String, CanonicalError> {
    let mut out = String::new();
    write_canonical_value(value, &mut out, 0)?;
    Ok(out)
}

/// Computes the lowercase 64-character hexadecimal SHA-256 digest of `bytes`.
#[must_use]
pub fn sha256_hex(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    hex::encode(digest)
}

/// Computes the first 32 lowercase hexadecimal characters of `SHA-256(text.as_bytes())`.
///
/// Matches `hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]` used across
/// Pensieve's memory and cascade indexing layers.
#[must_use]
pub fn content_hash_32(text: &str) -> String {
    let digest = Sha256::digest(text.as_bytes());
    hex::encode(&digest[..16])
}

pub(crate) fn write_canonical_string(value: &str, out: &mut String) {
    out.push('"');
    for ch in value.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\x08' => out.push_str("\\b"),
            '\x0c' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

fn write_canonical_value(
    value: &Value,
    out: &mut String,
    depth: usize,
) -> Result<(), CanonicalError> {
    if depth > MAX_JSON_DEPTH {
        return Err(CanonicalError::MaxDepthExceeded {
            max_depth: MAX_JSON_DEPTH,
        });
    }
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(true) => out.push_str("true"),
        Value::Bool(false) => out.push_str("false"),
        Value::Number(num) => write_canonical_number(num, out)?,
        Value::String(s) => write_canonical_string(s, out),
        Value::Array(items) => {
            out.push('[');
            for (idx, item) in items.iter().enumerate() {
                if idx > 0 {
                    out.push(',');
                }
                write_canonical_value(item, out, depth + 1)?;
            }
            out.push(']');
        }
        Value::Object(map) => {
            let mut entries: Vec<(&String, &Value)> = map.iter().collect();
            entries.sort_by_key(|(k1, _)| *k1);
            out.push('{');
            for (idx, (key, val)) in entries.into_iter().enumerate() {
                if idx > 0 {
                    out.push(',');
                }
                write_canonical_string(key, out);
                out.push(':');
                write_canonical_value(val, out, depth + 1)?;
            }
            out.push('}');
        }
    }
    Ok(())
}

fn write_canonical_number(num: &Number, out: &mut String) -> Result<(), CanonicalError> {
    if let Some(i) = num.as_i64() {
        let _ = write!(out, "{i}");
        return Ok(());
    }
    if let Some(u) = num.as_u64() {
        let _ = write!(out, "{u}");
        return Ok(());
    }
    let Some(f) = num.as_f64() else {
        return Err(CanonicalError::NonFiniteNumber(num.to_string()));
    };
    if !f.is_finite() {
        return Err(CanonicalError::NonFiniteNumber(num.to_string()));
    }
    if f == 0.0 {
        if f.is_sign_negative() {
            out.push_str("-0.0");
        } else {
            out.push_str("0.0");
        }
        return Ok(());
    }
    // Convert shortest round-trip decimal representation into Python's
    // `PyOS_double_to_string(..., 'r', 0, Py_DTSF_ADD_DOT_0)` convention:
    // fixed-point for `-4 <= sci_exp < 16`, exponential `e+XX`/`e-XX` otherwise.
    let raw = num.to_string();
    write_python_float_from_shortest_decimal(&raw, f.is_sign_negative(), out);
    Ok(())
}

fn write_python_float_from_shortest_decimal(raw: &str, negative: bool, out: &mut String) {
    let unsigned = raw.strip_prefix('-').unwrap_or(raw);
    let (mantissa, exp_str) = match unsigned.split_once(['e', 'E']) {
        Some((m, e)) => (m, Some(e)),
        None => (unsigned, None),
    };
    let base_exp: i32 = exp_str.and_then(|e| e.parse::<i32>().ok()).unwrap_or(0);
    let (int_part, frac_part) = match mantissa.split_once('.') {
        Some((i, f)) => (i, f),
        None => (mantissa, ""),
    };

    let mut all_digits = String::with_capacity(int_part.len() + frac_part.len());
    all_digits.push_str(int_part);
    all_digits.push_str(frac_part);

    let mut dec_pt: i32 = i32::try_from(int_part.len()).unwrap_or(0) + base_exp;
    let trimmed_start = all_digits.trim_start_matches('0');
    let leading_zeros = all_digits.len() - trimmed_start.len();
    dec_pt -= i32::try_from(leading_zeros).unwrap_or(0);
    let digits = trimmed_start.trim_end_matches('0');

    if digits.is_empty() {
        if negative {
            out.push('-');
        }
        out.push_str("0.0");
        return;
    }

    let sci_exp = dec_pt - 1;
    if negative {
        out.push('-');
    }

    if (-4..16).contains(&sci_exp) {
        let digits_len_i32 = i32::try_from(digits.len()).unwrap_or(0);
        if dec_pt <= 0 {
            out.push_str("0.");
            for _ in 0..(-dec_pt) {
                out.push('0');
            }
            out.push_str(digits);
        } else if dec_pt >= digits_len_i32 {
            out.push_str(digits);
            for _ in 0..(dec_pt - digits_len_i32) {
                out.push('0');
            }
            out.push_str(".0");
        } else {
            let split_at = usize::try_from(dec_pt).unwrap_or(0);
            out.push_str(&digits[..split_at]);
            out.push('.');
            out.push_str(&digits[split_at..]);
        }
    } else {
        let mut chars = digits.chars();
        if let Some(first) = chars.next() {
            out.push(first);
            let rest = chars.as_str();
            if !rest.is_empty() {
                out.push('.');
                out.push_str(rest);
            }
            let _ = write!(out, "e{sci_exp:+03}");
        }
    }
}

#[cfg(test)]
mod tests {
    use proptest::prelude::*;
    use serde_json::json;

    use super::*;

    #[test]
    fn canonical_json_sorts_nested_keys_and_preserves_utf8() {
        let val = json!({
            "z": 1,
            "a": {
                "β": "中文🙂👨‍👩‍👧‍👦🏳️‍🌈",
                "α": [true, false, null, "a/b"]
            },
            "m": "line1\nline2\t\"quote\"\\slash\u{0000}\u{0007}\u{0008}\u{000b}\u{000c}\r\u{001f}"
        });
        let encoded = canonical_json(&val).expect("canonical json should succeed");
        assert_eq!(
            encoded,
            r#"{"a":{"α":[true,false,null,"a/b"],"β":"中文🙂👨‍👩‍👧‍👦🏳️‍🌈"},"m":"line1\nline2\t\"quote\"\\slash\u0000\u0007\b\u000b\f\r\u001f","z":1}"#
        );
    }

    #[test]
    fn canonical_json_matches_frozen_mobile_sync_request_hash_vector() {
        // Frozen vector from `tests/fixtures/android/sync-contract.json` (`same_key_retry`).
        let op = json!({
            "op_id": "op-2f4c9a1b-6d3e-4a70-9c5b-1e8f2a7d4b90",
            "type": "save_draft",
            "entity_id": "d-2026-10-16",
            "expected_version": 7,
            "client_entity_id": null,
            "diary_date": null,
            "diary_generation": null,
            "payload": {
                "body": "今天的记录",
                "accepted_spans": [],
                "device_id": "android-native-beta-1"
            },
            "depends_on": []
        });
        let canonical = canonical_json(&op).expect("canonical op json");
        let digest = sha256_hex(canonical.as_bytes());
        assert_eq!(
            digest,
            "87a10884d77960fe65887e8b81512f5455d6812c01062ce5a34923c52fc3ad50"
        );
    }

    #[test]
    fn canonical_json_formats_floats_like_python_json_dumps() {
        let cases = [
            (json!(0), "0"),
            (json!(-42), "-42"),
            (json!(0.0), "0.0"),
            (json!(-0.0), "-0.0"),
            (json!(1.0), "1.0"),
            (json!(0.5), "0.5"),
            (json!(1e-4), "0.0001"),
            (json!(1e-5), "1e-05"),
            (json!(1e15), "1000000000000000.0"),
            (json!(1e16), "1e+16"),
        ];
        for (val, expected) in cases {
            assert_eq!(canonical_json(&val).expect("number canonical"), expected);
        }
    }

    #[test]
    fn sha256_and_content_hash_32_are_consistent() {
        let empty_sha = sha256_hex(b"");
        assert_eq!(
            empty_sha,
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(content_hash_32(""), &empty_sha[..32]);
        assert_eq!(content_hash_32("").len(), 32);

        let sample = "Pensieve 实时思考图谱 👨‍👩‍👧‍👦";
        let full = sha256_hex(sample.as_bytes());
        assert_eq!(content_hash_32(sample), &full[..32]);
    }

    #[test]
    fn canonical_json_enforces_max_recursion_depth_guard() {
        let mut ok_val = Value::Null;
        for _ in 0..MAX_JSON_DEPTH {
            ok_val = Value::Array(vec![ok_val]);
        }
        assert!(canonical_json(&ok_val).is_ok());

        let too_deep_arr = Value::Array(vec![ok_val]);
        assert_eq!(
            canonical_json(&too_deep_arr),
            Err(CanonicalError::MaxDepthExceeded {
                max_depth: MAX_JSON_DEPTH
            })
        );

        let mut too_deep_obj = Value::Null;
        for _ in 0..=MAX_JSON_DEPTH {
            let mut map = serde_json::Map::new();
            map.insert("k".to_owned(), too_deep_obj);
            too_deep_obj = Value::Object(map);
        }
        assert_eq!(
            canonical_json(&too_deep_obj),
            Err(CanonicalError::MaxDepthExceeded {
                max_depth: MAX_JSON_DEPTH
            })
        );
    }

    fn arb_json_value() -> impl Strategy<Value = Value> {
        let leaf = prop_oneof![
            Just(Value::Null),
            any::<bool>().prop_map(Value::Bool),
            any::<i64>().prop_map(|n| Value::Number(Number::from(n))),
            any::<String>().prop_map(Value::String),
        ];
        leaf.prop_recursive(4, 64, 8, |inner| {
            prop_oneof![
                prop::collection::vec(inner.clone(), 0..8).prop_map(Value::Array),
                prop::collection::btree_map(any::<String>(), inner, 0..8)
                    .prop_map(|m| Value::Object(m.into_iter().collect())),
            ]
        })
    }

    proptest! {
        #[test]
        fn prop_canonical_json_roundtrips_and_is_idempotent(val in arb_json_value()) {
            let first = canonical_json(&val).expect("canonical_json must succeed for finite AST");
            let reparsed: Value = serde_json::from_str(&first).expect("output must be valid JSON");
            prop_assert_eq!(&reparsed, &val);
            let second = canonical_json(&reparsed).expect("second canonical_json");
            prop_assert_eq!(first, second);
        }

        #[test]
        fn prop_content_hash_32_is_prefix_of_sha256(s in ".*") {
            let h32 = content_hash_32(&s);
            let h64 = sha256_hex(s.as_bytes());
            prop_assert_eq!(h32.len(), 32);
            prop_assert_eq!(h64.len(), 64);
            prop_assert_eq!(h32.as_str(), &h64[..32]);
        }
    }
}
