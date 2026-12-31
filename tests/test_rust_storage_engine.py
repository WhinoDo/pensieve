"""Cross-language schema & storage parity tests between Python ``server.db.Database``
and the REAL compiled Rust ``pensieve-server`` / ``StorageEngine`` binary
(Migrations 1..30, Backup v19 classifications, bidirectional SQLite reopen, and zero-byte-write prechecks).

Uses strictly isolated ``tmp_path`` SQLite databases without touching any user data.
"""

from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile

import pytest

from server import backup as py_backup
from server import migrations as py_migrations
from server.db import Database
from tests.conformance_harness import (
    _build_isolated_subprocess_env,
    _terminate_process_cleanly,
    allocate_ephemeral_port,
    open_conformance_backend,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _popen_group_kwargs() -> dict[str, object]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def _latest_workspace_rust_mtime() -> float:
    latest = 0.0
    for root_file in (REPO_ROOT / "Cargo.toml", REPO_ROOT / "Cargo.lock"):
        if root_file.is_file():
            latest = max(latest, root_file.stat().st_mtime)
    crates_dir = REPO_ROOT / "crates"
    for dirpath, _, filenames in os.walk(crates_dir):
        for fname in filenames:
            if fname == "Cargo.toml" or fname.endswith(".rs"):
                fpath = Path(dirpath) / fname
                latest = max(latest, fpath.stat().st_mtime)
    return latest


def _resolve_cargo_target_dir(explicit_bin: Path | None) -> Path:
    raw_target = os.environ.get("CARGO_TARGET_DIR", "").strip()
    if raw_target:
        return Path(raw_target)
    if explicit_bin is not None and explicit_bin.parent.name in {"debug", "release"}:
        return explicit_bin.parent.parent
    return REPO_ROOT / "target"


def _scrubbed_cargo_env(target_dir: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PENSIEVE_", "PLUGIN_"))
    }
    home = env.get("HOME", str(Path.home()))
    env["PATH"] = f"{home}/.cargo/bin:/opt/homebrew/bin:{env.get('PATH', '')}"
    env["CARGO_TARGET_DIR"] = str(target_dir)
    return env


@pytest.fixture(scope="module")
def rust_server_bin() -> Path:
    exe_name = "pensieve-server.exe" if os.name == "nt" else "pensieve-server"
    raw_override = os.environ.get("PENSIEVE_SERVER_BIN", "").strip()
    explicit_bin = Path(raw_override) if raw_override else None
    target_dir = _resolve_cargo_target_dir(explicit_bin)
    src_mtime = _latest_workspace_rust_mtime()

    if explicit_bin is None:
        for profile in ("release", "debug"):
            cand = target_dir / profile / exe_name
            if cand.is_file() and cand.stat().st_mtime >= src_mtime:
                return cand

    is_release = explicit_bin is not None and explicit_bin.parent.name == "release"
    server_bin = explicit_bin if explicit_bin is not None else (target_dir / "debug" / exe_name)

    if not server_bin.is_file() or server_bin.stat().st_mtime < src_mtime:
        cmd = ["cargo", "build", "-p", "pensieve-server"]
        if is_release:
            cmd.append("--release")
        subprocess.run(
            cmd,
            cwd=REPO_ROOT,
            env=_scrubbed_cargo_env(target_dir),
            check=True,
            timeout=240,
        )

    assert server_bin.is_file(), f"Missing compiled pensieve-server binary at {server_bin}"
    return server_bin


def _introspect_schema_catalog(conn: sqlite3.Connection) -> dict[str, object]:
    tables = [
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    columns_by_table: dict[str, list[tuple[int, str, str, int, object, int]]] = {}
    indexes_by_table: dict[str, dict[str, tuple[int, int, list[str]]]] = {}
    fks_by_table: dict[str, list[tuple[str, str, str, str]]] = {}

    for tbl in tables:
        columns_by_table[tbl] = [
            (int(r[0]), str(r[1]), str(r[2]).upper(), int(r[3]), r[4], int(r[5]))
            for r in conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()
        ]
        idx_map: dict[str, tuple[int, int, list[str]]] = {}
        for idx_row in conn.execute(f'PRAGMA index_list("{tbl}")').fetchall():
            idx_name = str(idx_row[1])
            if idx_name.startswith("sqlite_autoindex_"):
                continue
            unique = int(idx_row[2])
            partial = int(idx_row[4])
            idx_cols = [
                str(c[2]) for c in conn.execute(f'PRAGMA index_info("{idx_name}")').fetchall()
            ]
            idx_map[idx_name] = (unique, partial, idx_cols)
        indexes_by_table[tbl] = idx_map
        fks_by_table[tbl] = sorted(
            (str(r[2]), str(r[3]), str(r[4]), str(r[6]))
            for r in conn.execute(f'PRAGMA foreign_key_list("{tbl}")').fetchall()
        )

    triggers = sorted(
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
    )
    return {
        "tables": tables,
        "columns": columns_by_table,
        "indexes": indexes_by_table,
        "foreign_keys": fks_by_table,
        "triggers": triggers,
    }


def test_real_rust_storage_engine_and_python_database_bidirectional_schema_parity(
    rust_server_bin: Path,
    tmp_path: Path,
) -> None:
    py_path = tmp_path / "py_created.db"
    py_db = Database(py_path)
    try:
        assert py_db.migrations_applied == list(range(1, 31))
        py_catalog = _introspect_schema_catalog(py_db._conn)
        py_mig_rows = [
            (int(r[0]), str(r[1]))
            for r in py_db._conn.execute(
                "SELECT version, name FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]
        seeded_diary = py_db.insert_diary("2026-10-21", "由 Python Database 创建的日记记录")
        seeded_diary_id = seeded_diary["id"]
    finally:
        py_db.close()

    # 1. Boot REAL compiled Rust `pensieve-server` (`StorageEngine::open`) on a fresh empty path.
    rust_boot_dir = tmp_path / "rust-fresh-boot"
    with open_conformance_backend(
        rust_boot_dir,
        auth_password="schema-parity-secret",
        backend_bin=rust_server_bin,
    ) as rust_srv:
        assert rust_srv.mode == "binary"
        rust_db_path = rust_srv.db_path
        rust_srv.login()
        backup_resp = rust_srv.get("/api/backup")
        assert backup_resp.status_code == 200, backup_resp.text
        rust_empty_backup = backup_resp.json()

    with closing(sqlite3.connect(rust_db_path)) as r_conn:
        rust_catalog = _introspect_schema_catalog(r_conn)
        rust_mig_rows = [
            (int(r[0]), str(r[1]))
            for r in r_conn.execute(
                "SELECT version, name FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]

    expected_py_migs = [(v, name) for v, name, _ in py_migrations.MIGRATIONS]
    assert rust_mig_rows == py_mig_rows == expected_py_migs
    assert rust_catalog["tables"] == py_catalog["tables"]
    assert rust_catalog["columns"] == py_catalog["columns"]
    assert rust_catalog["indexes"] == py_catalog["indexes"]
    assert rust_catalog["foreign_keys"] == py_catalog["foreign_keys"]
    assert rust_catalog["triggers"] == py_catalog["triggers"]

    # Verify backup v19 table classifications directly against real Rust backup & SQLite schema.
    meta_keys = {"format", "version", "schema_version", "created_at", "editorDraft", "checksum"}
    assert meta_keys.issubset(rust_empty_backup.keys())
    assert set(rust_empty_backup.keys()) - meta_keys == set(py_backup.V19_TABLES)
    assert set(rust_catalog["tables"]) == (
        set(py_backup.V19_TABLES)
        | set(py_backup.RUNTIME_TABLES)
        | set(py_backup.DERIVED_CACHE_TABLES)
        | set(py_backup.DERIVED_CACHE_SHADOW_TABLES)
        | set(py_backup.SYSTEM_EXCLUDED_TABLES)
    )

    # 2. Direction A (Rust -> Python): Opening the Rust-created SQLite file in Python `Database`
    #    MUST apply ZERO migrations (`migrations_applied == []`) and pass integrity + backup checks!
    reopened_in_py = Database(rust_db_path)
    try:
        assert reopened_in_py.migrations_applied == []
        assert reopened_in_py._conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert reopened_in_py._conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        py_export_from_rust = reopened_in_py.full_backup()
        assert py_export_from_rust["version"] == 19
    finally:
        reopened_in_py.close()

    # 3. Direction B (Python -> Rust -> Python): Copy Python-created DB into an isolated directory,
    #    boot the REAL Rust `pensieve-server` against it, read the Python diary, then verify zero new migrations!
    py_to_rust_dir = tmp_path / "py-opened-by-rust"
    target_db = py_to_rust_dir / "data" / "conformance.db"
    target_db.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(py_path, target_db)

    with open_conformance_backend(
        py_to_rust_dir,
        auth_password="py-to-rust-secret",
        backend_bin=rust_server_bin,
    ) as rust_on_py:
        rust_on_py.login()
        diaries_resp = rust_on_py.get("/api/diaries")
        assert diaries_resp.status_code == 200, diaries_resp.text
        diaries_list = diaries_resp.json()["diaries"]
        assert len(diaries_list) == 1
        assert diaries_list[0]["id"] == seeded_diary_id
        assert diaries_list[0]["diary_date"] == "2026-10-21"
        assert diaries_list[0]["content"] == "由 Python Database 创建的日记记录"

        exported_on_rust = rust_on_py.get("/api/backup")
        assert exported_on_rust.status_code == 200
        assert len(exported_on_rust.json()["diaries"]) == 1

    reopened_roundtrip = Database(target_db)
    try:
        assert reopened_roundtrip.migrations_applied == []
        assert reopened_roundtrip._conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        reopened_roundtrip.close()


def test_real_rust_binary_rejects_future_migration_and_bad_sync_metadata_with_zero_bytes_written(
    rust_server_bin: Path,
    tmp_path: Path,
) -> None:
    future_db = tmp_path / "future_v31.db"
    with closing(sqlite3.connect(future_db)) as conn:
        conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO schema_migrations(version) VALUES (31)")
        conn.commit()

    bad_sync_db = tmp_path / "bad_sync_meta.db"
    with closing(sqlite3.connect(bad_sync_db)) as conn:
        conn.execute(
            """
            CREATE TABLE sync_metadata (
              id INTEGER PRIMARY KEY,
              contract_version TEXT NOT NULL,
              server_id TEXT NOT NULL,
              owner_id TEXT NOT NULL,
              epoch TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO sync_metadata VALUES (1, 'pensieve-mobile-sync/99', 'srv-1', 'pensieve', 'ep-1')"
        )
        conn.commit()

    for label, candidate_db in (("future_v31", future_db), ("bad_sync_meta", bad_sync_db)):
        before_bytes = candidate_db.read_bytes()
        work_dir = tmp_path / f"run-{label}"
        work_dir.mkdir(parents=True, exist_ok=True)
        port = allocate_ephemeral_port("127.0.0.1")
        env = _build_isolated_subprocess_env(
            host="127.0.0.1",
            port=port,
            db_path=candidate_db,
            data_dir=work_dir / "data",
            work_dir=work_dir,
            auth_password="precheck-pw",
        )
        log_path = work_dir / f"{label}.log"
        with log_path.open("w", encoding="utf-8") as log_handle:
            proc = subprocess.Popen(
                [str(rust_server_bin)],
                cwd=str(work_dir),
                env=env,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                text=True,
                **_popen_group_kwargs(),
            )
            try:
                rc = proc.wait(timeout=10.0)
            finally:
                _terminate_process_cleanly(proc)

        assert rc != 0, f"Expected {label} to fail precheck, but exited 0"
        assert candidate_db.read_bytes() == before_bytes, (
            f"ZERO bytes may be written when rejecting {label}"
        )
        assert not Path(f"{candidate_db}-wal").exists()
        assert not Path(f"{candidate_db}-shm").exists()
