//! Shared runtime configuration, connection-pooled [`StorageEngine`], login rate limiter,
//! dual-model SGLang / Mock thinking runtime, per-stream preemption registry, and SSE broadcast bus.

use std::collections::{HashMap, HashSet};
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, RwLock};
use std::time::{Duration, Instant};

use pensieve_llm::{
    is_local_or_private_url, is_offline_mode, DecisionGateClient, DecisionGateConfig,
    MockThinkingEngine, StreamClientConfig, ThinkingStreamClient, DEFAULT_DECISION_MODEL,
    DEFAULT_LLM_MODEL,
};
use pensieve_memory::embedder::probe_onnx_model_dir;
use pensieve_storage::{StorageEngine, StorageResult};
use pensieve_thinking::HardwareTier;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::sync::{broadcast, Semaphore};
use tokio_util::sync::CancellationToken;

use crate::auth::LoginRateLimit;

/// Private desktop loopback credentials injected when `--desktop-loopback` is active.
#[derive(Debug, Clone)]
pub struct DesktopLoopbackAuth {
    /// 43-character URL-safe base64 token required in `x-pensieve-desktop-token`.
    pub token: String,
    /// Process-owned `sessions.token` injected as `pensieve_session` cookie on valid desktop calls.
    pub session_token: String,
}

/// Configuration for assembling a [`ServerState`] and Axum router tree.
#[derive(Debug, Clone)]
pub struct ServerConfig {
    pub host: String,
    pub port: u16,
    pub db_path: PathBuf,
    pub data_dir: PathBuf,
    pub auth_password: String,
    pub trusted_proxies: HashSet<String>,
    pub cookie_secure: bool,
    pub maintenance: bool,
    pub frontend_dist: Option<PathBuf>,
    pub desktop_loopback: Option<DesktopLoopbackAuth>,
}

impl ServerConfig {
    /// Creates an isolated [`ServerConfig`] for a specific SQLite database path and password.
    #[must_use]
    pub fn for_db(db_path: impl AsRef<Path>, auth_password: impl Into<String>) -> Self {
        let db_buf = db_path.as_ref().to_path_buf();
        let data_dir = db_buf
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .map_or_else(|| PathBuf::from("."), Path::to_path_buf);
        Self {
            host: "127.0.0.1".to_owned(),
            port: 8095,
            db_path: db_buf,
            data_dir,
            auth_password: auth_password.into(),
            trusted_proxies: HashSet::new(),
            cookie_secure: false,
            maintenance: false,
            frontend_dist: None,
            desktop_loopback: None,
        }
    }

    /// Loads [`ServerConfig`] from `PENSIEVE_*` environment variables, matching `server/main.py`
    /// and `server/auth.py::AuthConfig`.
    #[must_use]
    pub fn from_env() -> Self {
        let host = env::var("PENSIEVE_HOST")
            .ok()
            .map(|v| v.trim().to_owned())
            .filter(|v| !v.is_empty())
            .unwrap_or_else(|| "127.0.0.1".to_owned());

        let port = env::var("PENSIEVE_PORT")
            .ok()
            .and_then(|v| v.trim().parse::<u16>().ok())
            .unwrap_or(8095);

        let data_dir = env::var("PENSIEVE_DATA_DIR")
            .ok()
            .map(|v| v.trim().to_owned())
            .filter(|v| !v.is_empty())
            .map_or_else(|| PathBuf::from("data"), PathBuf::from);

        let db_path = env::var("PENSIEVE_DB")
            .ok()
            .map(|v| v.trim().to_owned())
            .filter(|v| !v.is_empty())
            .map_or_else(|| data_dir.join("pensieve.db"), PathBuf::from);

        let auth_password = resolve_auth_password(None, None);
        let trusted_proxies = parse_trusted_proxies(
            env::var("PENSIEVE_TRUSTED_PROXIES")
                .ok()
                .as_deref()
                .unwrap_or(""),
        );
        let cookie_secure = env::var("PENSIEVE_COOKIE_SECURE")
            .ok()
            .is_some_and(|v| !v.is_empty());
        let maintenance = env::var("PENSIEVE_MAINTENANCE")
            .ok()
            .is_some_and(|v| v == "1");
        let frontend_dist = env::var("PENSIEVE_FRONTEND_DIST")
            .ok()
            .map(|v| v.trim().to_owned())
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
            .or_else(default_repo_frontend_dist);

        Self {
            host,
            port,
            db_path,
            data_dir,
            auth_password,
            trusted_proxies,
            cookie_secure,
            maintenance,
            frontend_dist,
            desktop_loopback: None,
        }
    }
}

/// Resolves authentication password matching `server/auth.py::AuthConfig`.
#[must_use]
pub fn resolve_auth_password(password: Option<&str>, password_file: Option<&Path>) -> String {
    if let Some(pw) = password.filter(|s| !s.is_empty()) {
        return pw.to_owned();
    }
    if let Some(file_path) = password_file {
        if let Ok(raw) = fs::read_to_string(file_path) {
            let trimmed = raw.trim();
            if !trimmed.is_empty() {
                return trimmed.to_owned();
            }
        }
    }
    if let Ok(env_pw) = env::var("PENSIEVE_AUTH_PASSWORD") {
        if !env_pw.is_empty() {
            return env_pw;
        }
    }
    if let Ok(env_file) = env::var("PENSIEVE_AUTH_PASSWORD_FILE") {
        let trimmed_path = env_file.trim();
        if !trimmed_path.is_empty() {
            if let Ok(raw) = fs::read_to_string(trimmed_path) {
                let trimmed = raw.trim();
                if !trimmed.is_empty() {
                    return trimmed.to_owned();
                }
            }
        }
    }
    String::new()
}

/// Parses comma-separated `PENSIEVE_TRUSTED_PROXIES` IP/host tokens.
#[must_use]
pub fn parse_trusted_proxies(raw: &str) -> HashSet<String> {
    raw.split(',')
        .map(str::trim)
        .filter(|part| !part.is_empty())
        .map(str::to_owned)
        .collect()
}

fn default_repo_frontend_dist() -> Option<PathBuf> {
    let candidate = PathBuf::from("frontend").join("dist");
    candidate.join("index.html").is_file().then_some(candidate)
}

fn probe_pdfium_plugin_available() -> bool {
    for key in ["PDFIUM_DYNAMIC_LIB_PATH", "PENSIEVE_PDFIUM_PATH"] {
        if let Ok(val) = env::var(key) {
            let trimmed = val.trim();
            if !trimmed.is_empty() && Path::new(trimmed).exists() {
                return true;
            }
        }
    }
    false
}

/// Live SGLang / OpenAI Cloud / deterministic Mock runtime configuration for Phase 3 thinking routes.
#[derive(Debug, Clone)]
pub struct ThinkingRuntime {
    pub runtime_mode: String,
    pub dialect: String,
    pub gate_mode: String,
    pub primary_is_local: bool,
    pub mock_mode: bool,
    pub deep_api_configured: bool,
    pub deep_model: Option<String>,
    pub embedding_available: bool,
    pub embedding_model_id: String,
    pub pdfium_available: bool,
    pub recommended_debounce_ms: u32,
    pub hardware_tier: HardwareTier,
    pub stream_client: Option<ThinkingStreamClient>,
    pub deep_stream_client: Option<ThinkingStreamClient>,
    pub gate_client: Option<DecisionGateClient>,
    pub mock_engine: MockThinkingEngine,
}

impl ThinkingRuntime {
    /// Detects thinking runtime clients and capabilities from `PENSIEVE_*` environment variables.
    ///
    /// Uses live [`ThinkingStreamClient`] / [`DecisionGateClient`] when `PENSIEVE_LLM_BASE_URL`
    /// is configured (and `PENSIEVE_THINKING_MOCK != "1"`), seamlessly using [`MockThinkingEngine`]
    /// when in mock or offline/unconfigured mode.
    #[must_use]
    pub fn from_env() -> Self {
        let force_mock = env::var("PENSIEVE_THINKING_MOCK")
            .ok()
            .is_some_and(|v| matches!(v.trim(), "1" | "true" | "TRUE" | "yes"));
        let mock_delay_ms = env::var("PENSIEVE_THINKING_MOCK_DELAY_MS")
            .ok()
            .and_then(|v| v.trim().parse::<u64>().ok())
            .map_or(0, |ms| ms.min(500));
        let mock_engine = MockThinkingEngine::new(Duration::from_millis(mock_delay_ms));
        let offline = is_offline_mode();

        let (embedding_available, embedding_model_id) = match probe_onnx_model_dir(None) {
            Some((_, _, id)) => (true, id),
            None => (false, "bge-small-zh-v1.5-onnx".to_owned()),
        };
        let pdfium_available = probe_pdfium_plugin_available();

        let tier_env = env::var("PENSIEVE_HARDWARE_TIER").unwrap_or_default();
        let llm_model = env::var("PENSIEVE_LLM_MODEL")
            .ok()
            .map(|s| s.trim().to_owned())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| DEFAULT_LLM_MODEL.to_owned());
        let hardware_tier = if tier_env.trim().eq_ignore_ascii_case("local-12g")
            || llm_model.to_ascii_lowercase().contains("qwen3")
        {
            HardwareTier::Local12g
        } else {
            HardwareTier::RocmW7900d
        };

        let deep_base = env::var("PENSIEVE_DEEP_API_BASE_URL")
            .ok()
            .map(|s| s.trim().to_owned())
            .filter(|s| !s.is_empty());
        let deep_key = env::var("PENSIEVE_DEEP_API_KEY")
            .ok()
            .map(|s| s.trim().to_owned())
            .unwrap_or_default();
        let deep_model_env = env::var("PENSIEVE_DEEP_API_MODEL")
            .ok()
            .map(|s| s.trim().to_owned())
            .filter(|s| !s.is_empty());

        let deep_stream_client = if !force_mock && !offline {
            deep_base.as_deref().and_then(|base| {
                let model = deep_model_env
                    .clone()
                    .unwrap_or_else(|| "gpt-4.1-mini".to_owned());
                ThinkingStreamClient::new(StreamClientConfig {
                    base_url: base.to_owned(),
                    model,
                    api_key: deep_key.clone(),
                    timeout: None,
                    use_structured_output: true,
                })
                .ok()
            })
        } else {
            None
        };

        let llm_base = env::var("PENSIEVE_LLM_BASE_URL")
            .ok()
            .map(|s| s.trim().to_owned())
            .filter(|s| !s.is_empty());
        let llm_key = env::var("PENSIEVE_LLM_API_KEY")
            .ok()
            .map(|s| s.trim().to_owned())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| "EMPTY".to_owned());

        let stream_client = if !force_mock {
            llm_base.as_deref().and_then(|base| {
                if offline && !is_local_or_private_url(base) {
                    return None;
                }
                ThinkingStreamClient::new(StreamClientConfig {
                    base_url: base.to_owned(),
                    model: llm_model.clone(),
                    api_key: llm_key,
                    timeout: None,
                    use_structured_output: true,
                })
                .ok()
            })
        } else {
            None
        };

        let gate_base = env::var("PENSIEVE_DECISION_BASE_URL")
            .ok()
            .map(|s| s.trim().to_owned())
            .filter(|s| !s.is_empty());
        let gate_model = env::var("PENSIEVE_DECISION_MODEL")
            .ok()
            .map(|s| s.trim().to_owned())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| DEFAULT_DECISION_MODEL.to_owned());

        let gate_client = if !force_mock && stream_client.is_some() {
            gate_base.as_deref().and_then(|base| {
                if offline && !is_local_or_private_url(base) {
                    return None;
                }
                DecisionGateClient::new(DecisionGateConfig {
                    base_url: base.to_owned(),
                    model: gate_model,
                    api_key: String::new(),
                    timeout: pensieve_llm::DEFAULT_GATE_TIMEOUT,
                    cooldown: pensieve_llm::DECISION_GATE_COOLDOWN,
                    enabled: true,
                })
                .ok()
            })
        } else {
            None
        };

        if let Some(ref primary) = stream_client {
            let is_local = is_local_or_private_url(primary.base_url());
            let runtime_mode = if is_local {
                "local_sglang".to_owned()
            } else {
                "cloud_api".to_owned()
            };
            let gate_mode = if gate_client.is_some() {
                "sglang_decisions".to_owned()
            } else {
                "heuristic_only".to_owned()
            };
            let deep_model = deep_stream_client.as_ref().map(|c| c.model().to_owned());
            return Self {
                runtime_mode,
                dialect: primary.dialect().as_str().to_owned(),
                gate_mode,
                primary_is_local: is_local,
                mock_mode: false,
                deep_api_configured: deep_stream_client.is_some(),
                deep_model,
                embedding_available,
                embedding_model_id,
                pdfium_available,
                recommended_debounce_ms: if is_local { 420 } else { 780 },
                hardware_tier,
                stream_client: Some(primary.clone()),
                deep_stream_client,
                gate_client,
                mock_engine,
            };
        }

        Self {
            runtime_mode: "mock".to_owned(),
            dialect: "mock".to_owned(),
            gate_mode: "mock".to_owned(),
            primary_is_local: true,
            mock_mode: true,
            deep_api_configured: false,
            deep_model: None,
            embedding_available,
            embedding_model_id,
            pdfium_available,
            recommended_debounce_ms: 240,
            hardware_tier,
            stream_client: None,
            deep_stream_client: None,
            gate_client: None,
            mock_engine,
        }
    }

    /// Returns a clean unconfigured/mock [`ThinkingRuntime`] preserving hardware & ONNX/Pdfium
    /// capability detection while dropping all live HTTP clients and bearer credentials.
    #[must_use]
    pub fn scrubbed(&self) -> Self {
        Self {
            runtime_mode: "mock".to_owned(),
            dialect: "mock".to_owned(),
            gate_mode: "mock".to_owned(),
            primary_is_local: true,
            mock_mode: true,
            deep_api_configured: false,
            deep_model: None,
            embedding_available: self.embedding_available,
            embedding_model_id: self.embedding_model_id.clone(),
            pdfium_available: self.pdfium_available,
            recommended_debounce_ms: 240,
            hardware_tier: self.hardware_tier,
            stream_client: None,
            deep_stream_client: None,
            gate_client: None,
            mock_engine: MockThinkingEngine::new(self.mock_engine.step_delay()),
        }
    }

    /// Serializes `/api/thinking/capabilities` response payload.
    #[must_use]
    pub fn capabilities_json(&self) -> Value {
        json!({
            "runtime_mode": self.runtime_mode,
            "dialect": self.dialect,
            "gate_mode": self.gate_mode,
            "primary_is_local": self.primary_is_local,
            "mock_mode": self.mock_mode,
            "deep_api_configured": self.deep_api_configured,
            "deep_model": self.deep_model,
            "embedding_available": self.embedding_available,
            "onnx_available": self.embedding_available,
            "embedding_model_id": self.embedding_model_id,
            "pdfium_available": self.pdfium_available,
            "hardware_tier": self.hardware_tier.as_str(),
            "recommended_debounce_ms": self.recommended_debounce_ms,
        })
    }
}

/// Server-Sent Event notification broadcast on `/api/events`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ServerEvent {
    pub id: u64,
    pub event: String,
    pub data: String,
}

/// Shared application state injected into Axum routers.
pub struct ServerState {
    pub config: ServerConfig,
    pub storage: Arc<StorageEngine>,
    pub thinking: RwLock<ThinkingRuntime>,
    pub login_limiter: Arc<LoginRateLimit>,
    pub extract_semaphore: Arc<Semaphore>,
    pub event_tx: broadcast::Sender<ServerEvent>,
    pub started_at: Instant,
    pub judgment_batch_instance: String,
    pub(crate) active_streams: Mutex<HashMap<String, (u64, CancellationToken)>>,
}

impl ServerState {
    /// Opens [`StorageEngine`] at `config.db_path` and constructs [`ServerState`].
    pub fn open(config: ServerConfig) -> StorageResult<Arc<Self>> {
        let storage = Arc::new(StorageEngine::open(&config.db_path)?);
        Ok(Self::with_storage(config, storage))
    }

    /// Wraps an already-opened [`StorageEngine`] in [`ServerState`].
    #[must_use]
    pub fn with_storage(config: ServerConfig, storage: Arc<StorageEngine>) -> Arc<Self> {
        Self::with_storage_and_thinking(config, storage, ThinkingRuntime::from_env())
    }

    /// Wraps an already-opened [`StorageEngine`] and custom [`ThinkingRuntime`] in [`ServerState`].
    #[must_use]
    pub fn with_storage_and_thinking(
        config: ServerConfig,
        storage: Arc<StorageEngine>,
        thinking: ThinkingRuntime,
    ) -> Arc<Self> {
        let (event_tx, _) = broadcast::channel(256);
        Arc::new(Self {
            config,
            storage,
            thinking: RwLock::new(thinking),
            login_limiter: Arc::new(LoginRateLimit::default()),
            extract_semaphore: Arc::new(Semaphore::new(1)),
            event_tx,
            started_at: Instant::now(),
            judgment_batch_instance: uuid::Uuid::new_v4().simple().to_string(),
            active_streams: Mutex::new(HashMap::new()),
        })
    }

    /// Returns an atomic snapshot clone of the active [`ThinkingRuntime`].
    #[must_use]
    pub fn thinking_snapshot(&self) -> ThinkingRuntime {
        self.thinking
            .read()
            .unwrap_or_else(|e| e.into_inner())
            .clone()
    }

    /// Atomically updates or scrubs the live in-memory [`ThinkingRuntime`].
    pub fn replace_thinking(&self, next: ThinkingRuntime) {
        let mut guard = self.thinking.write().unwrap_or_else(|e| e.into_inner());
        *guard = next;
    }

    /// Instantly cancels any existing SSE stream registered under `stream_key` and returns
    /// a fresh `(generation, CancellationToken)` pair for the new stream.
    #[must_use]
    pub fn preempt_stream(&self, stream_key: &str) -> (u64, CancellationToken) {
        let new_token = CancellationToken::new();
        let mut map = self
            .active_streams
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        let next_gen = match map.remove(stream_key) {
            Some((prev_gen, prev_tok)) => {
                prev_tok.cancel();
                prev_gen.wrapping_add(1).max(1)
            }
            None => 1,
        };
        map.insert(stream_key.to_owned(), (next_gen, new_token.clone()));
        (next_gen, new_token)
    }

    /// Releases `stream_key` from the active stream map if its generation still matches `generation`.
    pub fn release_stream(&self, stream_key: &str, generation: u64) {
        let mut map = self
            .active_streams
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        if map.get(stream_key).is_some_and(|(g, _)| *g == generation) {
            map.remove(stream_key);
        }
    }

    /// Returns `true` when an authentication password has been configured.
    #[must_use]
    pub fn auth_ready(&self) -> bool {
        !self.config.auth_password.is_empty()
    }

    /// Monotonic uptime in seconds rounded to 1 decimal place (`server/plugins/meta.py`).
    #[must_use]
    pub fn uptime_seconds(&self) -> f64 {
        let secs = self.started_at.elapsed().as_secs_f64();
        (secs * 10.0).round() / 10.0
    }
}
