//! Binary entrypoint for `pensieve-desktop` supporting both native Tauri v2 GUI execution
//! and zero-window `--headless-daemon` / `--headless-self-test` verification modes.

#![forbid(unsafe_code)]
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::path::PathBuf;

use clap::Parser;
use pensieve_desktop::{
    run_headless_daemon, run_headless_self_test, tauri_app::run_tauri_app, HeadlessOptions,
};

#[derive(Debug, Parser)]
#[command(
    name = "pensieve-desktop",
    version,
    about = "Pensieve Tauri v2 single-process native desktop runtime"
)]
struct CliArgs {
    /// Run a quick headless self-test in an isolated temporary directory without opening a GUI window
    #[arg(long = "headless-self-test")]
    headless_self_test: bool,

    /// Run headless NDJSON stdin/stdout RPC daemon without initializing macOS/Windows GUI windows
    #[arg(long = "headless-daemon")]
    headless_daemon: bool,

    /// Override userData directory (also configurable via PENSIEVE_USER_DATA)
    #[arg(long = "user-data")]
    user_data: Option<PathBuf>,

    /// Override frontend Vite dist directory (also configurable via PENSIEVE_FRONTEND_DIST)
    #[arg(long = "frontend-dist")]
    frontend_dist: Option<PathBuf>,

    /// Isolated mock credential vault file (prevents touching OS Keychain during automated tests)
    #[arg(long = "vault-file")]
    vault_file: Option<PathBuf>,
}

fn main() {
    let filtered_args = std::env::args_os()
        .filter(|arg| arg.to_str().is_none_or(|value| !value.starts_with("-psn_")));
    let args = CliArgs::parse_from(filtered_args);

    if args.headless_self_test || args.headless_daemon {
        let opts = HeadlessOptions {
            user_data_dir: args.user_data,
            frontend_dist: args.frontend_dist,
            vault_file: args.vault_file,
        };
        let rt = match tokio::runtime::Builder::new_multi_thread()
            .enable_all()
            .build()
        {
            Ok(r) => r,
            Err(err) => {
                eprintln!("Failed to initialize Tokio runtime: {err}");
                std::process::exit(1);
            }
        };
        let res = if args.headless_self_test {
            rt.block_on(run_headless_self_test(opts))
        } else {
            rt.block_on(run_headless_daemon(opts))
        };
        if let Err(err) = res {
            eprintln!("pensieve-desktop headless failed: {err}");
            std::process::exit(1);
        }
        return;
    }

    if let Err(err) = run_tauri_app(args.user_data, args.frontend_dist, args.vault_file) {
        eprintln!("pensieve-desktop failed: {err}");
        std::process::exit(1);
    }
}
