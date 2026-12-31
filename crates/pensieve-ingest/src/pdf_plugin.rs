//! Optional zero-`unsafe` external Pdfium helper discovery and scrubbed, timeout-bounded subprocess delegation.

use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::mpsc::{self, RecvTimeoutError};
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};

use crate::pdf::PDF_WARNING_BASE;
use crate::types::{BoundedTextWriter, ExtractResult, ExtractionError, MAX_OUTPUT, MAX_SECONDS};

pub const PDFIUM_HELPER_ENV: &str = "PENSIEVE_PDFIUM_HELPER_BIN";

/// Discovery origin for an optional external signed Pdfium helper binary.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PdfiumDiscoverySource {
    EnvVar,
    DataDirPlugin,
}

/// Safe zero-`unsafe` discovery status of an optional external Pdfium helper binary.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub enum PdfiumPluginStatus {
    /// Default pure-Rust engine is active; no external Pdfium helper configured or installed.
    NotInstalled,
    /// Verified executable helper file ready for optional subprocess delegation.
    Available {
        helper_path: PathBuf,
        source: PdfiumDiscoverySource,
    },
    /// A candidate path was configured or present on disk, but failed validation.
    Invalid {
        candidate_path: PathBuf,
        reason: String,
    },
}

/// Probes `PENSIEVE_PDFIUM_HELPER_BIN` or `<data_dir>/plugins/pdfium/` for an optional external
/// Pdfium helper executable using 100% safe `std::fs` metadata checks (zero `unsafe` / FFI).
#[must_use]
pub fn probe_pdfium_plugin(data_dir: Option<&Path>) -> PdfiumPluginStatus {
    if let Some(raw_env) = std::env::var_os(PDFIUM_HELPER_ENV) {
        if !raw_env.is_empty() {
            let candidate = PathBuf::from(raw_env);
            return validate_helper_candidate(candidate, PdfiumDiscoverySource::EnvVar);
        }
    }

    let Some(base_dir) = data_dir else {
        return PdfiumPluginStatus::NotInstalled;
    };

    let helper_name = if cfg!(windows) {
        "pensieve-pdfium-helper.exe"
    } else {
        "pensieve-pdfium-helper"
    };
    let candidate = base_dir.join("plugins").join("pdfium").join(helper_name);
    if !candidate.exists() {
        return PdfiumPluginStatus::NotInstalled;
    }
    validate_helper_candidate(candidate, PdfiumDiscoverySource::DataDirPlugin)
}

fn validate_helper_candidate(
    candidate_path: PathBuf,
    source: PdfiumDiscoverySource,
) -> PdfiumPluginStatus {
    let metadata = match std::fs::metadata(&candidate_path) {
        Ok(meta) => meta,
        Err(err) => {
            return PdfiumPluginStatus::Invalid {
                candidate_path,
                reason: format!("helper path unreadable: {err}"),
            };
        }
    };
    if !metadata.is_file() {
        return PdfiumPluginStatus::Invalid {
            candidate_path,
            reason: "helper path is not a regular file".to_string(),
        };
    }

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if metadata.permissions().mode() & 0o111 == 0 {
            return PdfiumPluginStatus::Invalid {
                candidate_path,
                reason: "helper binary lacks executable permission bits".to_string(),
            };
        }
    }

    PdfiumPluginStatus::Available {
        helper_path: candidate_path,
        source,
    }
}

struct ScopedTempPdf {
    path: PathBuf,
}

impl ScopedTempPdf {
    fn create(data: &[u8]) -> Result<Self, ExtractionError> {
        let filename = format!("pensieve-pdfium-{}.pdf", uuid::Uuid::new_v4());
        let path = std::env::temp_dir().join(filename);
        let mut opts = std::fs::OpenOptions::new();
        opts.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            opts.mode(0o600);
        }
        let mut file = opts
            .open(&path)
            .map_err(|_| ExtractionError::CorruptOrUnreadableFile)?;
        let guard = Self { path };
        file.write_all(data)
            .and_then(|()| file.flush())
            .map_err(|_| ExtractionError::CorruptOrUnreadableFile)?;
        Ok(guard)
    }
}

impl Drop for ScopedTempPdf {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.path);
    }
}

/// Delegates PDF extraction to an external signed Pdfium helper binary in a scrubbed environment,
/// enforcing `MAX_SECONDS` (20s) wall-clock timeout and `MAX_OUTPUT` stdout cap.
pub fn extract_pdf_via_helper(
    helper_path: &Path,
    data: &[u8],
) -> Result<ExtractResult, ExtractionError> {
    extract_pdf_via_helper_with_limits(
        helper_path,
        data,
        Duration::from_secs(MAX_SECONDS),
        MAX_OUTPUT,
    )
}

pub(crate) fn extract_pdf_via_helper_with_limits(
    helper_path: &Path,
    data: &[u8],
    timeout: Duration,
    max_output: usize,
) -> Result<ExtractResult, ExtractionError> {
    let temp = ScopedTempPdf::create(data)?;

    let mut cmd = Command::new(helper_path);
    cmd.arg(&temp.path)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .env_clear();

    for (key, val) in std::env::vars_os() {
        let key_lossy = key.to_string_lossy();
        let allow = matches!(
            key_lossy.as_ref(),
            "PATH"
                | "SYSTEMROOT"
                | "SystemRoot"
                | "WINDIR"
                | "TEMP"
                | "TMP"
                | "TMPDIR"
                | "HOME"
                | "LANG"
                | "LD_LIBRARY_PATH"
                | "DYLD_LIBRARY_PATH"
        ) || key_lossy.starts_with("LC_");
        if allow {
            cmd.env(key, val);
        }
    }

    let mut child = cmd
        .spawn()
        .map_err(|_| ExtractionError::CorruptOrUnreadableFile)?;

    let (stdout_buf, status) = read_bounded_child_with_timeout(&mut child, timeout, max_output)?;
    if !status.success() && stdout_buf.is_empty() {
        return Err(ExtractionError::CorruptOrUnreadableFile);
    }

    let payload: serde_json::Value = serde_json::from_slice(&stdout_buf)
        .map_err(|_| ExtractionError::CorruptOrUnreadableFile)?;
    if let Some(err_msg) = payload.get("error").and_then(serde_json::Value::as_str) {
        return Err(ExtractionError::Custom(err_msg.to_string()));
    }
    let content = payload
        .get("content")
        .and_then(serde_json::Value::as_str)
        .ok_or(ExtractionError::CorruptOrUnreadableFile)?;
    if content.contains('\0') {
        return Err(ExtractionError::ExtractedTextContainsNul);
    }
    let mut bounded = BoundedTextWriter::new();
    bounded.write_str(content)?;
    let warnings = payload
        .get("warnings")
        .and_then(serde_json::Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(serde_json::Value::as_str)
                .map(ToString::to_string)
                .collect()
        })
        .unwrap_or_else(|| vec![PDF_WARNING_BASE.to_string()]);

    Ok(ExtractResult {
        content: bounded.into_string(),
        warnings,
    })
}

fn kill_and_reap(child: &mut Child) {
    let _ = child.kill();
    let _ = child.wait();
}

fn wait_until_deadline(
    child: &mut Child,
    deadline: Instant,
) -> Result<ExitStatus, ExtractionError> {
    loop {
        match child.try_wait() {
            Ok(Some(status)) => return Ok(status),
            Ok(None) => {
                let now = Instant::now();
                if now >= deadline {
                    kill_and_reap(child);
                    return Err(ExtractionError::ParseTimeout);
                }
                let sleep_dur = (deadline - now).min(Duration::from_millis(10));
                std::thread::sleep(sleep_dur);
            }
            Err(_) => {
                kill_and_reap(child);
                return Err(ExtractionError::CorruptOrUnreadableFile);
            }
        }
    }
}

fn read_bounded_child_with_timeout(
    child: &mut Child,
    timeout: Duration,
    max_output: usize,
) -> Result<(Vec<u8>, ExitStatus), ExtractionError> {
    let deadline = Instant::now() + timeout;
    let Some(out) = child.stdout.take() else {
        let status = wait_until_deadline(child, deadline)?;
        return Ok((Vec::new(), status));
    };

    let (tx, rx) = mpsc::channel();
    let read_cap = (max_output as u64).saturating_add(1);
    std::thread::spawn(move || {
        let mut buf = Vec::new();
        let res = out.take(read_cap).read_to_end(&mut buf);
        let _ = tx.send(res.map(|_| buf));
    });

    let stdout_buf = loop {
        let now = Instant::now();
        if now >= deadline {
            kill_and_reap(child);
            return Err(ExtractionError::ParseTimeout);
        }
        let step = (deadline - now).min(Duration::from_millis(25));
        match rx.recv_timeout(step) {
            Ok(Ok(buf)) => {
                if buf.len() > max_output {
                    kill_and_reap(child);
                    return Err(ExtractionError::OutputTooLarge);
                }
                break buf;
            }
            Ok(Err(_)) | Err(RecvTimeoutError::Disconnected) => {
                kill_and_reap(child);
                return Err(ExtractionError::CorruptOrUnreadableFile);
            }
            Err(RecvTimeoutError::Timeout) => {}
        }
    };

    let status = wait_until_deadline(child, deadline)?;
    Ok((stdout_buf, status))
}
