"""Tests for build-time desktop update mirror configuration generation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools import build_desktop


def test_write_update_mirror_config_defaults_to_empty(tmp_path: Path) -> None:
    out = build_desktop.write_update_mirror_config(tmp_path, env={})
    assert out == tmp_path / "update-mirror.json"
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data == {"mirrorBaseUrl": "", "releasePageUrl": ""}


def test_write_update_mirror_config_normalizes_https_urls(tmp_path: Path) -> None:
    out = build_desktop.write_update_mirror_config(
        tmp_path,
        env={
            "PENSIEVE_UPDATE_MIRROR_URL": "https://downloads.example.test/latest.json",
            "PENSIEVE_UPDATE_RELEASE_PAGE_URL": "https://site.example.test/pensieve.html",
        },
    )
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data == {
        "mirrorBaseUrl": "https://downloads.example.test",
        "releasePageUrl": "https://site.example.test/pensieve.html",
    }


def test_write_update_mirror_config_rejects_non_https_or_credentials(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="https://"):
        build_desktop.write_update_mirror_config(
            tmp_path,
            env={"PENSIEVE_UPDATE_MIRROR_URL": "http://downloads.example.test"},
        )
    with pytest.raises(ValueError, match="https://"):
        build_desktop.write_update_mirror_config(
            tmp_path,
            env={"PENSIEVE_UPDATE_MIRROR_URL": "https://user:pass@downloads.example.test"},
        )
    with pytest.raises(ValueError, match="https://"):
        build_desktop.write_update_mirror_config(
            tmp_path,
            env={"PENSIEVE_UPDATE_RELEASE_PAGE_URL": "javascript:alert(1)"},
        )
