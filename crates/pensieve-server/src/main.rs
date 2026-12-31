//! Standalone TCP and `--desktop-loopback` server entrypoint for `pensieve-server`.

#![forbid(unsafe_code)]

use std::fs;
use std::io::{self, BufRead, Write};
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use chrono::Utc;
use clap::Parser;
use pensieve_server::{
    build_agent_only_router, build_full_router, DesktopLoopbackAuth, ServerConfig, ServerState,
};
use pensieve_storage::StorageEngine;
use serde_json::{json, Value};
use tokio::net::TcpListener;
use tokio::sync::oneshot;
use uuid::Uuid;

const DESKTOP_SESSION_TTL_SECONDS: i64 = 36_500 * 86_400;

#[derive(Debug, Parser)]
#[command(
    name = "pensieve-server",
    version,
    about = "Pensieve Rust HTTP/SSE backend"
)]
struct CliArgs {
    /// Bind host (overrides PENSIEVE_HOST; ignored in --desktop-loopback mode which forces 127.0.0.1)
    #[arg(long)]
    host: Option<String>,

    /// Bind port (overrides PENSIEVE_PORT; supports 0 for ephemeral port)
    #[arg(long)]
    port: Option<u16>,

    /// SQLite database path (overrides PENSIEVE_DB)
    #[arg(long)]
    db: Option<PathBuf>,

    /// Runtime data directory (overrides PENSIEVE_DATA_DIR)
    #[arg(long = "data-dir")]
    data_dir: Option<PathBuf>,

    /// Frontend Vite dist directory (overrides PENSIEVE_FRONTEND_DIST)
    #[arg(long = "frontend-dist")]
    frontend_dist: Option<PathBuf>,

    /// Run in private desktop loopback mode: binds 127.0.0.1:0, prints {"port","token"} handshake to stdout, watches stdin for "stop"
    #[arg(long = "desktop-loopback")]
    desktop_loopback: bool,

    /// Physical external Agent-only router mode (mounts only /api/agent/v1/*)
    #[arg(long = "agent-only")]
    agent_only: bool,
}

/// Generates a 43-character URL-safe base64 token (32 OS-CSPRNG random bytes, no padding),
/// matching Python `secrets.token_urlsafe(32)`.
fn generate_43char_token() -> String {
    let mut entropy = [0u8; 32];
    entropy[..16].copy_from_slice(Uuid::new_v4().as_bytes());
    entropy[16..].copy_from_slice(Uuid::new_v4().as_bytes());
    URL_SAFE_NO_PAD.encode(entropy)
}

fn write_agent_endpoint_atomic(path: &Path, port: u16, pid: u32) -> io::Result<()> {
    if let Some(parent) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
        fs::create_dir_all(parent)?;
    }
    let rand_suffix = &Uuid::new_v4().simple().to_string()[..8];
    let file_name = path
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("agent-endpoint.json");
    let tmp_path = path.with_file_name(format!(".{file_name}.{pid}.{rand_suffix}.tmp"));

    let payload = json!({
        "host": "127.0.0.1",
        "port": port,
        "pid": pid,
        "mode": "desktop",
        "started_at": Utc::now().to_rfc3339(),
    });
    let encoded =
        serde_json::to_vec(&payload).map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;

    let write_res = (|| -> io::Result<()> {
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            let mut file = fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(&tmp_path)?;
            file.write_all(&encoded)?;
            file.flush()?;
        }
        #[cfg(not(unix))]
        {
            let mut file = fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&tmp_path)?;
            file.write_all(&encoded)?;
            file.flush()?;
        }
        fs::rename(&tmp_path, path)
    })();

    if write_res.is_err() {
        let _ = fs::remove_file(&tmp_path);
    }
    write_res
}

fn remove_agent_endpoint_if_owned(path: &Path, expected_pid: u32) {
    let Ok(raw) = fs::read_to_string(path) else {
        return;
    };
    let Ok(parsed) = serde_json::from_str::<Value>(&raw) else {
        return;
    };
    if parsed.get("pid").and_then(Value::as_u64) == Some(u64::from(expected_pid)) {
        let _ = fs::remove_file(path);
    }
}

fn spawn_stdin_stop_watcher(stop_tx: oneshot::Sender<()>) {
    std::thread::spawn(move || {
        let stdin = io::stdin();
        let mut handle = stdin.lock();
        let mut line = String::new();
        loop {
            line.clear();
            match handle.read_line(&mut line) {
                Ok(0) | Err(_) => break,
                Ok(_) => {
                    if line.trim() == "stop" {
                        break;
                    }
                }
            }
        }
        let _ = stop_tx.send(());
    });
}

async fn shutdown_signal() {
    let ctrl_c = async {
        let _ = tokio::signal::ctrl_c().await;
    };

    #[cfg(unix)]
    let terminate = async {
        if let Ok(mut sigterm) =
            tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
        {
            sigterm.recv().await;
        }
    };

    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();

    tokio::select! {
        () = ctrl_c => {}
        () = terminate => {}
    }
}

async fn run_desktop_loopback(mut config: ServerConfig) -> Result<(), String> {
    let pid = std::process::id();
    config.host = "127.0.0.1".to_owned();
    config.port = 0;
    config.auth_password = generate_43char_token();

    let storage = Arc::new(
        StorageEngine::open(&config.db_path)
            .map_err(|_| "StorageInitializationError".to_owned())?,
    );
    let session = storage
        .create_session(DESKTOP_SESSION_TTL_SECONDS)
        .map_err(|_| "SessionCreationError".to_owned())?;
    let session_token = session.token;
    let desktop_token = generate_43char_token();

    config.desktop_loopback = Some(DesktopLoopbackAuth {
        token: desktop_token.clone(),
        session_token: session_token.clone(),
    });

    let listener_res = TcpListener::bind("127.0.0.1:0").await;
    let listener = match listener_res {
        Ok(l) => l,
        Err(_) => {
            let _ = storage.delete_session(&session_token);
            return Err("LoopbackBindError".to_owned());
        }
    };
    let port = match listener.local_addr() {
        Ok(addr) => addr.port(),
        Err(_) => {
            let _ = storage.delete_session(&session_token);
            return Err("LocalAddrError".to_owned());
        }
    };

    let endpoint_path = config.data_dir.join("agent-endpoint.json");
    if write_agent_endpoint_atomic(&endpoint_path, port, pid).is_err() {
        let _ = storage.delete_session(&session_token);
        return Err("EndpointFileWriteError".to_owned());
    }

    let state = ServerState::with_storage(config, Arc::clone(&storage));
    let app = build_full_router(state);

    let handshake = json!({
        "port": port,
        "token": desktop_token,
    });
    {
        let mut out = io::stdout().lock();
        if writeln!(out, "{handshake}").is_err() || out.flush().is_err() {
            remove_agent_endpoint_if_owned(&endpoint_path, pid);
            let _ = storage.delete_session(&session_token);
            return Err("HandshakeStdoutError".to_owned());
        }
    }

    let (stop_tx, stop_rx) = oneshot::channel::<()>();
    spawn_stdin_stop_watcher(stop_tx);

    let serve_res = axum::serve(
        listener,
        app.into_make_service_with_connect_info::<SocketAddr>(),
    )
    .with_graceful_shutdown(async move {
        tokio::select! {
            _ = stop_rx => {}
            () = shutdown_signal() => {}
        }
    })
    .await;

    remove_agent_endpoint_if_owned(&endpoint_path, pid);
    let _ = storage.delete_session(&session_token);

    serve_res.map_err(|_| "ServeRuntimeError".to_owned())
}

async fn run_standalone(config: ServerConfig, agent_only: bool) -> anyhow::Result<()> {
    let bind_target = format!("{}:{}", config.host, config.port);
    let state = ServerState::open(config)?;
    let listener = TcpListener::bind(&bind_target).await?;
    let local_addr = listener.local_addr()?;
    eprintln!("pensieve-server listening on http://{local_addr}");

    let app = if agent_only {
        build_agent_only_router(state)
    } else {
        build_full_router(state)
    };

    axum::serve(
        listener,
        app.into_make_service_with_connect_info::<SocketAddr>(),
    )
    .with_graceful_shutdown(shutdown_signal())
    .await?;
    Ok(())
}

#[tokio::main]
async fn main() {
    let cli = CliArgs::parse();
    let mut config = ServerConfig::from_env();
    if let Some(host) = cli.host {
        config.host = host;
    }
    if let Some(port) = cli.port {
        config.port = port;
    }
    if let Some(data_dir) = cli.data_dir {
        config.data_dir = data_dir;
    }
    if let Some(db) = cli.db {
        config.db_path = db;
    } else if std::env::var("PENSIEVE_DB")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .is_none()
    {
        config.db_path = config.data_dir.join("pensieve.db");
    }
    if let Some(dist) = cli.frontend_dist {
        config.frontend_dist = Some(dist);
    }

    if cli.desktop_loopback {
        if let Err(kind) = run_desktop_loopback(config).await {
            eprintln!("Desktop service failed ({kind})");
            std::process::exit(1);
        }
        return;
    }

    if let Err(err) = run_standalone(config, cli.agent_only).await {
        eprintln!("pensieve-server failed: {err}");
        std::process::exit(1);
    }
}
