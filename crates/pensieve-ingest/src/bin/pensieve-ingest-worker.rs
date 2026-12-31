//! Disposable pure-Rust CLI worker for bounded document extraction & Python differential parity tests.
//!
//! Supports both `server/inbox_extract.py::worker_main` 2-arg invocation (`<file_path> <extension>`)
//! and structured subcommands (`validate-filename`, `normalize-path`, `validate-doc`, `batch-hash`).

#![forbid(unsafe_code)]

use std::fs::File;
use std::io::{self, Read, Write};

use pensieve_ingest::{
    batch_request_hash, document_hash, normalize_safe_source_path, parse_document_by_ext_str,
    validate_document, validate_filename, validate_timestamp, InboxValidationError, MAX_UPLOAD,
};
use serde_json::{json, Value};

const MAX_VALIDATE_DOC_STDIN_BYTES: usize = MAX_UPLOAD;
const MAX_BATCH_STDIN_BYTES: usize = 128 * 1024 * 1024;

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let payload = dispatch(&args);
    let encoded = serde_json::to_vec(&payload)
        .unwrap_or_else(|_| r#"{"error":"文件解析未返回有效结果"}"#.as_bytes().to_vec());
    let _ = io::stdout().write_all(&encoded);
}

fn read_stdin_bounded(max_bytes: usize) -> Result<Option<Vec<u8>>, ()> {
    let mut raw = Vec::new();
    io::stdin()
        .lock()
        .take((max_bytes as u64).saturating_add(1))
        .read_to_end(&mut raw)
        .map_err(|_| ())?;
    if raw.len() > max_bytes {
        return Ok(None);
    }
    Ok(Some(raw))
}

fn dispatch(args: &[String]) -> Value {
    match args.first().map(String::as_str) {
        Some("--validate-filename") if args.len() == 2 => match validate_filename(&args[1]) {
            Ok(ext) => json!({ "extension": ext.as_str() }),
            Err(err) => json!({ "error": err.to_string() }),
        },
        Some("--normalize-path") if args.len() == 2 => {
            json!({ "normalized": normalize_safe_source_path(&args[1]) })
        }
        Some("--validate-timestamp") if args.len() == 2 => match validate_timestamp(&args[1]) {
            Ok(dt) => json!({ "ok": true, "rfc3339": dt.to_rfc3339() }),
            Err(err) => json!({ "error": err.to_string() }),
        },
        Some("--doc-hash") if args.len() == 2 => {
            json!({ "hash": document_hash(&args[1]) })
        }
        Some("--validate-doc-stdin") if args.len() == 1 => {
            let raw = match read_stdin_bounded(MAX_VALIDATE_DOC_STDIN_BYTES) {
                Ok(Some(bytes)) => bytes,
                Ok(None) => {
                    return json!({ "error": InboxValidationError::ContentExceedsLimit.to_string() });
                }
                Err(()) => return json!({ "error": "无法读取标准输入" }),
            };
            let Ok(val) = serde_json::from_slice::<Value>(&raw) else {
                return json!({ "error": "资料必须是有效的 JSON 数据" });
            };
            match validate_document(&val) {
                Ok(doc) => json!({
                    "document": {
                        "title": doc.title,
                        "content": doc.content,
                        "source_kind": doc.source_kind.as_str(),
                        "source_path": doc.source_path,
                        "source_modified_at": doc.source_modified_at,
                    },
                    "content_hash": document_hash(&doc.content),
                }),
                Err(err) => json!({ "error": err.to_string() }),
            }
        }
        Some("--batch-hash-stdin") if args.len() == 1 => {
            let raw = match read_stdin_bounded(MAX_BATCH_STDIN_BYTES) {
                Ok(Some(bytes)) => bytes,
                Ok(None) => {
                    return json!({
                        "error": InboxValidationError::TotalBatchContentExceedsLimit.to_string()
                    });
                }
                Err(()) => return json!({ "error": "无法读取标准输入" }),
            };
            let Ok(Value::Array(docs)) = serde_json::from_slice::<Value>(&raw) else {
                return json!({ "error": "每批最多导入 500 份资料" });
            };
            match batch_request_hash(&docs) {
                Ok(hash) => json!({ "content_hash": hash }),
                Err(err) => json!({ "error": err.to_string() }),
            }
        }
        _ if args.len() == 2 => {
            let path = &args[0];
            let ext = &args[1];
            let Ok(file) = File::open(path) else {
                return json!({ "error": "文件读取或解析失败" });
            };
            let mut data = Vec::new();
            if file
                .take((MAX_UPLOAD + 1) as u64)
                .read_to_end(&mut data)
                .is_err()
            {
                return json!({ "error": "文件读取或解析失败" });
            }
            match parse_document_by_ext_str(&data, ext) {
                Ok(res) => json!({
                    "content": res.content,
                    "warnings": res.warnings,
                }),
                Err(err) => json!({ "error": err.to_string() }),
            }
        }
        _ => json!({ "error": "无效的文件解析请求" }),
    }
}
