//! Pure-Rust offline-safe ONNX embedding model discovery and embedder trait.
//!
//! Never performs network I/O and never panics when weights or directories are absent,
//! enabling deterministic lexical fallback in offline environments.

use std::env;
use std::path::{Path, PathBuf};

/// Relative workspace candidate path for the local CPU ONNX embedding model.
pub const DEFAULT_RELATIVE_MODEL_DIR: &str = "data/models/bge-small-zh-v1.5-onnx";

/// Supported ONNX weight filenames in priority order (matching `server/memory/index/embedder.py`).
pub const ONNX_MODEL_CANDIDATES: [&str; 4] = [
    "model_quantized.onnx",
    "model.onnx",
    "onnx/model_quantized.onnx",
    "onnx/model.onnx",
];

/// Offline-safe text embedding abstraction.
pub trait TextEmbedder: Send + Sync {
    /// Whether this embedder is ready to encode text into dense vectors.
    fn available(&self) -> bool;

    /// Canonical model identifier used to namespace vector cache entries (or `"none"`).
    fn model_id(&self) -> &str;

    /// Encodes a non-empty batch of texts into float vectors, returning `None` when unavailable.
    fn encode(&self, texts: &[String]) -> Option<Vec<Vec<f64>>>;
}

/// Offline fallback embedder that cleanly signals lexical-only retrieval mode.
#[derive(Debug, Clone, Copy, Default)]
pub struct NoopEmbedder;

impl TextEmbedder for NoopEmbedder {
    fn available(&self) -> bool {
        false
    }

    fn model_id(&self) -> &str {
        "none"
    }

    fn encode(&self, _texts: &[String]) -> Option<Vec<Vec<f64>>> {
        None
    }
}

/// Resolves `(model_onnx_path, tokenizer_json_path)` from either a directory or a direct `.onnx` file path.
#[must_use]
pub fn resolve_onnx_files(path: &Path) -> Option<(PathBuf, PathBuf)> {
    if path.is_file() {
        let direct_tok = path.parent().map(|p| p.join("tokenizer.json"))?;
        if direct_tok.is_file() {
            return Some((path.to_path_buf(), direct_tok));
        }
        let parent_tok = path
            .parent()
            .and_then(Path::parent)
            .map(|p| p.join("tokenizer.json"))?;
        if parent_tok.is_file() {
            return Some((path.to_path_buf(), parent_tok));
        }
        return None;
    }

    if !path.is_dir() {
        return None;
    }
    let tok = path.join("tokenizer.json");
    if !tok.is_file() {
        return None;
    }
    for rel in ONNX_MODEL_CANDIDATES {
        let candidate = path.join(rel);
        if candidate.is_file() {
            return Some((candidate, tok));
        }
    }
    None
}

/// Formats the canonical ONNX model identifier `onnx:<parent_name>/<file_name>`,
/// matching Python `f"onnx:{model_file.parent.name}/{model_file.name}"`.
#[must_use]
pub fn format_onnx_model_id(model_file: &Path) -> String {
    let parent_name = model_file
        .parent()
        .and_then(Path::file_name)
        .and_then(|s| s.to_str())
        .unwrap_or("");
    let file_name = model_file
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("model.onnx");
    format!("onnx:{parent_name}/{file_name}")
}

fn default_candidate_dirs() -> Vec<PathBuf> {
    let mut dirs = vec![PathBuf::from(DEFAULT_RELATIVE_MODEL_DIR)];
    if let Some(home) = env::var_os("HOME").or_else(|| env::var_os("USERPROFILE")) {
        if !home.is_empty() {
            dirs.push(
                PathBuf::from(home)
                    .join("models")
                    .join("pensieve-sglang")
                    .join("bge-small-zh-v1.5-onnx"),
            );
        }
    }
    dirs
}

/// Probes local filesystem for a valid `(model.onnx, tokenizer.json, model_id)` tuple.
///
/// Resolution order:
/// 1. Explicit `model_path` argument if `Some` and non-empty.
/// 2. `PENSIEVE_EMBEDDING_MODEL_PATH` environment variable if set and non-empty.
/// 3. Default offline candidate directories (`data/models/bge-small-zh-v1.5-onnx` and
///    `~/models/pensieve-sglang/bge-small-zh-v1.5-onnx`).
///
/// Returns `None` gracefully when absent without panicking or performing any network I/O.
#[must_use]
pub fn probe_onnx_model_dir(model_path: Option<&Path>) -> Option<(PathBuf, PathBuf, String)> {
    let pair = if let Some(explicit) = model_path.filter(|p| !p.as_os_str().is_empty()) {
        resolve_onnx_files(explicit)
    } else if let Some(env_path) =
        env::var_os("PENSIEVE_EMBEDDING_MODEL_PATH").filter(|v| !v.is_empty())
    {
        resolve_onnx_files(Path::new(&env_path))
    } else {
        default_candidate_dirs()
            .iter()
            .find_map(|dir| resolve_onnx_files(dir))
    }?;

    let (model_file, tokenizer_file) = pair;
    let model_id = format_onnx_model_id(&model_file);
    Some((model_file, tokenizer_file, model_id))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use tempfile::TempDir;

    #[test]
    fn noop_embedder_is_offline_safe() {
        let noop = NoopEmbedder;
        assert!(!noop.available());
        assert_eq!(noop.model_id(), "none");
        assert!(noop.encode(&["hello".to_owned()]).is_none());
    }

    #[test]
    fn probe_returns_none_when_missing_or_incomplete() {
        let tmp = TempDir::new().expect("tempdir");
        let missing = tmp.path().join("nonexistent-model-dir");
        assert!(probe_onnx_model_dir(Some(&missing)).is_none());

        // Directory with model.onnx but missing tokenizer.json must return None
        let incomplete = tmp.path().join("incomplete-onnx");
        fs::create_dir_all(&incomplete).expect("mkdir");
        fs::write(incomplete.join("model.onnx"), b"fake").expect("write");
        assert!(probe_onnx_model_dir(Some(&incomplete)).is_none());
    }

    #[test]
    fn probe_prefers_quantized_and_supports_nested_onnx_subdir_and_file_path() {
        let tmp = TempDir::new().expect("tempdir");

        // Case 1: both model_quantized.onnx and model.onnx exist -> prefers model_quantized.onnx
        let dir1 = tmp.path().join("bge-small-zh-v1.5-onnx");
        fs::create_dir_all(&dir1).expect("mkdir");
        fs::write(dir1.join("tokenizer.json"), b"{}").expect("write tok");
        fs::write(dir1.join("model.onnx"), b"fp32").expect("write fp32");
        fs::write(dir1.join("model_quantized.onnx"), b"int8").expect("write int8");

        let (m1, t1, id1) = probe_onnx_model_dir(Some(&dir1)).expect("resolved dir1");
        assert_eq!(m1, dir1.join("model_quantized.onnx"));
        assert_eq!(t1, dir1.join("tokenizer.json"));
        assert_eq!(id1, "onnx:bge-small-zh-v1.5-onnx/model_quantized.onnx");

        // Case 2: nested onnx/model.onnx with root tokenizer.json
        let dir2 = tmp.path().join("nested-bge");
        fs::create_dir_all(dir2.join("onnx")).expect("mkdir onnx");
        fs::write(dir2.join("tokenizer.json"), b"{}").expect("write tok");
        let nested_model = dir2.join("onnx").join("model.onnx");
        fs::write(&nested_model, b"fp32").expect("write nested");

        let (m2, t2, id2) = probe_onnx_model_dir(Some(&dir2)).expect("resolved dir2");
        assert_eq!(m2, nested_model);
        assert_eq!(t2, dir2.join("tokenizer.json"));
        assert_eq!(id2, "onnx:onnx/model.onnx");

        // Direct file path also resolves parent.parent/tokenizer.json
        let (m3, t3, id3) = probe_onnx_model_dir(Some(&nested_model)).expect("resolved file");
        assert_eq!(m3, nested_model);
        assert_eq!(t3, dir2.join("tokenizer.json"));
        assert_eq!(id3, "onnx:onnx/model.onnx");
    }
}
