"""Verify Python hot-update packager, privacy-clean PAX archives, and Node Ed25519 signature interop."""

from __future__ import annotations

import base64
import json
import os
import tarfile
from pathlib import Path

import pytest

from tools import hot_update


def _make_sample_resources(root: Path, *, include_backend: bool = True) -> Path:
    res = root / "resources"
    (res / "frontend").mkdir(parents=True)
    (res / "frontend" / "index.html").write_text("<!doctype html><title>Hot 0.2.5</title>", encoding="utf-8")
    (res / "frontend" / ".DS_Store").write_text("noise", encoding="utf-8")

    (res / "agent-runtime" / "node_modules" / "@scope" / "deeply-nested-pkg").mkdir(parents=True)
    (res / "agent-runtime" / "runtime.mjs").write_text("export const version = '0.2.5';\n", encoding="utf-8")
    (res / "agent-runtime" / "node_modules" / "@scope" / "deeply-nested-pkg" / "index.js").write_text(
        "module.exports = 'ok';\n", encoding="utf-8"
    )

    (res / "seed").mkdir(parents=True)
    (res / "seed" / "demo_cases.json").write_text("[]", encoding="utf-8")

    if include_backend:
        (res / "backend" / "_internal").mkdir(parents=True)
        exe_name = "pensieve-backend.exe" if os.name == "nt" else "pensieve-backend"
        exe = res / "backend" / exe_name
        exe.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        if os.name != "nt":
            exe.chmod(0o755)
            lib = res / "backend" / "_internal" / "libpython.3.12.dylib"
            lib.write_text("macho", encoding="utf-8")
            (res / "backend" / "_internal" / "libpython.dylib").symlink_to("libpython.3.12.dylib")
        (res / "backend" / "__pycache__").mkdir()
        (res / "backend" / "__pycache__" / "skip.pyc").write_bytes(b"pyc")
    return res


def test_keygen_bundle_and_ed25519_manifest_verification_roundtrip(tmp_path: Path):
    priv_path = tmp_path / "private.pem"
    pub_path = tmp_path / "public.pem"
    key_id = hot_update.generate_keypair(priv_path, pub_path)
    assert len(key_id) == 16
    assert "BEGIN PRIVATE KEY" in priv_path.read_text(encoding="utf-8")
    assert "BEGIN PUBLIC KEY" in pub_path.read_text(encoding="utf-8")

    with pytest.raises(FileExistsError):
        hot_update.generate_keypair(priv_path, pub_path, force=False)

    res = _make_sample_resources(tmp_path, include_backend=True)
    out_dir = tmp_path / "out"

    uni_archive, uni_part_file, uni_part = hot_update.build_bundle_part(
        version="0.2.5",
        mode="universal",
        out_dir=out_dir,
        min_backend_version="0.2.4",
        resources_dir=res,
    )
    platform_name = "win32" if os.name == "nt" else "darwin"
    full_archive, full_part_file, full_part = hot_update.build_bundle_part(
        version="0.2.5",
        mode="full",
        out_dir=out_dir,
        min_backend_version="0.2.5",
        platform_name=platform_name,
        arch="arm64",
        resources_dir=res,
    )
    assert uni_archive.is_file() and uni_part_file.is_file()
    assert full_archive.is_file() and full_part_file.is_file()

    # Verify archive contains zero host user/group identity leaks and omits .DS_Store / __pycache__
    with tarfile.open(full_archive, "r:gz") as tar:
        names = set(tar.getnames())
        assert "frontend/index.html" in names
        assert "frontend/.DS_Store" not in names
        assert "backend/__pycache__/skip.pyc" not in names
        for member in tar.getmembers():
            assert member.uid == 0 and member.gid == 0
            assert member.uname == "" and member.gname == ""

    # Test base64 env loading as well as file loading
    b64_priv = base64.b64encode(priv_path.read_bytes()).decode("ascii")
    loaded_pem = hot_update.load_private_key_pem(env={"PENSIEVE_HOT_UPDATE_PRIVATE_KEY": b64_priv})
    signed = hot_update.sign_and_verify_manifest(
        version="0.2.5",
        parts=[uni_part, full_part],
        private_key_pem=loaded_pem,
        public_key_path=pub_path,
        min_shell_version="0.2.4",
    )
    assert signed["keyId"] == key_id
    assert set(signed["bundles"].keys()) == {"universal", f"{platform_name}-arm64"}

    # Mismatched public key must fail sign_and_verify_manifest immediately
    other_priv = tmp_path / "other-priv.pem"
    other_pub = tmp_path / "other-pub.pem"
    hot_update.generate_keypair(other_priv, other_pub)
    with pytest.raises(RuntimeError, match="failed verification against bundled public key"):
        hot_update.sign_and_verify_manifest(
            version="0.2.5",
            parts=[uni_part],
            private_key_pem=other_priv.read_text(encoding="utf-8"),
            public_key_path=pub_path,
        )


def test_publish_local_blocks_universal_mode_when_backend_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    priv = tmp_path / "priv.pem"
    pub = tmp_path / "pub.pem"
    hot_update.generate_keypair(priv, pub)
    monkeypatch.setattr(hot_update, "_git_changed_paths", lambda ref: ["frontend/src/App.tsx", "server/plugins/thinking.py"])

    with pytest.raises(RuntimeError, match="Detected backend changes"):
        hot_update.publish_local(
            version="0.2.5",
            mode="universal",
            min_shell_version="0.2.4",
            min_backend_version="0.2.4",
            base_ref="v0.2.4",
            private_key_path=priv,
            notes=None,
            allow_backend_diff=False,
            dry_run=True,
        )
