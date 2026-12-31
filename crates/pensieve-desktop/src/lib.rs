//! Pensieve Tauri v2 single-process desktop runtime (`crates/pensieve-desktop`).

#![forbid(unsafe_code)]

mod bridge_helpers;
pub mod headless;
pub mod init_scripts;
pub mod keychain_config;
mod keychain_vault;
pub mod policy;
pub mod protocol_bridge;
pub mod sse_bridge;
pub mod static_assets;
pub mod subwindows;
pub mod tauri_app;
mod tauri_commands;
mod tauri_menu;
mod tauri_smoke;
mod tauri_updates;
pub mod updater;
mod updater_bundle;
mod updater_crypto;
mod updater_policy;
pub mod window_state;
mod workspace_files;

pub use headless::{run_headless_daemon, run_headless_self_test, HeadlessOptions};
pub use keychain_config::{
    clear_model_config, get_public_model_config, inspect_legacy_upgrade,
    load_validated_model_config, resolve_user_data_dir, save_model_config, test_model_connection,
    validate_model_config, CredentialVault, FileMockVault, InMemoryVault, LegacyUpgradeReport,
    ModelConfigInput, OsKeyringVault, PublicModelConfigView, StoredModelMetadata,
    ValidatedModelConfig, MODEL_CONFIG_SCHEMA_V2,
};
pub use policy::{
    is_local_workspace_url, is_permitted_local_origin, local_workspace_url_for_os,
    normalize_server_url, platform_local_workspace_url, same_app_url, LOCAL_WORKSPACE_URL,
    PERMITTED_LOCAL_ORIGINS, WINDOWS_LOCAL_WORKSPACE_URL,
};
pub use protocol_bridge::{
    BridgeHttpRequest, BridgeHttpResponse, DesktopBridgeConfig, DesktopBridgeRuntime,
    LiteSyncStartupSummary,
};
pub use static_assets::{
    guess_static_mime, parse_and_validate_local_uri, serve_static_asset, STRICT_DESKTOP_CSP,
};
pub use updater::{
    check_for_updates, compare_versions, compute_public_key_id, compute_public_key_id_from_pem,
    encode_ed25519_spki_pem, generate_ed25519_keypair, is_offline_env, is_trusted_download_url,
    is_trusted_release_page_url, load_trusted_public_keys, normalize_https_page_url,
    normalize_mirror_base_url, parse_ed25519_spki_pem, parse_semver, select_download_asset,
    sign_update_manifest, verify_artifact_sha256, verify_update_manifest, DownloadAsset,
    ManifestVerifyOutcome, MapUpdateFetcher, ReqwestUpdateFetcher, SemverVersion,
    UpdateCheckOptions, UpdateCheckResult, UpdateHttpFetcher, EMBEDDED_HOT_UPDATE_PUBLIC_PEM,
};
pub use window_state::{
    ensure_dir_0700, normalize_last_diary_path, parse_bounds_value, resolve_icon_tone,
    restore_window_bounds, restore_window_bounds_from_json, write_bytes_atomic_0600,
    DesktopConnectionConfig, DisplayWorkArea, IconPreference, IconTone, PublicIconPreferenceState,
    WindowBounds, WorkspaceState,
};
