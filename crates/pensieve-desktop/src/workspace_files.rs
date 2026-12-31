//! Atomic `0o600` file persistence for `desktop-state.json` and `pensieve-config.json`.

use std::collections::BTreeMap;
use std::fs;
use std::io::{self, Write};
use std::path::Path;

use serde::{Deserialize, Serialize};
use serde_json::Value;
use uuid::Uuid;

use crate::policy::normalize_server_url;
use crate::window_state::{resolve_icon_tone, IconPreference, PublicIconPreferenceState};

/// Persisted `desktop-state.json` layout & theme preferences (100% compatible with Electron).
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WorkspaceState {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bounds: Option<Value>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub maximized: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub last_diary: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub theme: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub theme_mode: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub icon_preference: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub skipped_update_version: Option<String>,
    #[serde(flatten)]
    pub extra: BTreeMap<String, Value>,
}

impl WorkspaceState {
    /// Loads `desktop-state.json` or falls back to clean defaults if missing or damaged.
    #[must_use]
    pub fn load(path: &Path) -> Self {
        let Ok(raw) = fs::read_to_string(path) else {
            return Self::default();
        };
        let Ok(val) = serde_json::from_str::<Value>(&raw) else {
            return Self::default();
        };
        if !val.is_object() {
            return Self::default();
        }
        serde_json::from_value(val).unwrap_or_default()
    }

    /// Saves `desktop-state.json` atomically with `0o600` permissions.
    pub fn save(&self, path: &Path) -> io::Result<()> {
        let bytes =
            serde_json::to_vec(self).map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
        write_bytes_atomic_0600(path, &bytes)
    }

    #[must_use]
    pub fn normalized_icon_preference(&self) -> IconPreference {
        IconPreference::from_str_lossy(self.icon_preference.as_deref())
    }

    #[must_use]
    pub fn public_icon_state(&self, system_dark: bool) -> PublicIconPreferenceState {
        let preference = self.normalized_icon_preference();
        let resolved = resolve_icon_tone(
            preference,
            self.theme.as_deref(),
            self.theme_mode.as_deref(),
            system_dark,
        );
        PublicIconPreferenceState {
            preference,
            resolved,
        }
    }
}

/// Persisted `pensieve-config.json` connection mode (`local` vs `remote`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DesktopConnectionConfig {
    pub mode: String,
    pub server_url: String,
}

impl Default for DesktopConnectionConfig {
    fn default() -> Self {
        Self {
            mode: "local".to_owned(),
            server_url: String::new(),
        }
    }
}

impl DesktopConnectionConfig {
    /// Loads `pensieve-config.json` matching `clients/desktop/main.js::loadConfig`.
    #[must_use]
    pub fn load(path: &Path) -> Self {
        let Ok(raw) = fs::read_to_string(path) else {
            return Self::default();
        };
        let Ok(val) = serde_json::from_str::<Value>(&raw) else {
            return Self::default();
        };
        let raw_mode = val.get("mode").and_then(Value::as_str).unwrap_or("");
        let raw_server = val.get("serverUrl").and_then(Value::as_str).unwrap_or("");
        let normalized_url = if raw_server.trim().is_empty() {
            String::new()
        } else {
            match normalize_server_url(raw_server) {
                Ok(u) => u,
                Err(_) => return Self::default(),
            }
        };
        let mode = if raw_mode == "local" || normalized_url.is_empty() {
            "local".to_owned()
        } else {
            "remote".to_owned()
        };
        Self {
            mode,
            server_url: normalized_url,
        }
    }

    /// Saves `pensieve-config.json` atomically with `0o600` permissions.
    pub fn save(&self, path: &Path) -> io::Result<()> {
        let bytes = serde_json::to_vec_pretty(self)
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
        write_bytes_atomic_0600(path, &bytes)
    }
}

/// Ensures `dir` exists and sets `0o700` permissions on Unix.
pub fn ensure_dir_0700(dir: &Path) -> io::Result<()> {
    fs::create_dir_all(dir)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(dir, fs::Permissions::from_mode(0o700))?;
    }
    Ok(())
}

/// Writes `bytes` to `path` atomically via a sibling temporary file created with `0o600` permissions.
pub fn write_bytes_atomic_0600(path: &Path, bytes: &[u8]) -> io::Result<()> {
    if let Some(parent) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
        ensure_dir_0700(parent)?;
    }
    let pid = std::process::id();
    let nonce = Uuid::new_v4().simple();
    let file_name = path
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("state.json");
    let tmp_path = path.with_file_name(format!(".{file_name}.{pid}.{nonce}.tmp"));

    let res = (|| -> io::Result<()> {
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            let mut file = fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(&tmp_path)?;
            file.write_all(bytes)?;
            file.flush()?;
        }
        #[cfg(not(unix))]
        {
            let mut file = fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&tmp_path)?;
            file.write_all(bytes)?;
            file.flush()?;
        }
        fs::rename(&tmp_path, path)?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(path, fs::Permissions::from_mode(0o600))?;
        }
        Ok(())
    })();

    if res.is_err() {
        let _ = fs::remove_file(&tmp_path);
    }
    res
}
