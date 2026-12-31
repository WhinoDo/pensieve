"""Black-box backend conformance test suite for Pensieve's Rust rewrite (Phase 0).

All tests operate strictly over the HTTP surface via ``tests/conformance_harness.py`` using
isolated ``tmp_path`` storage — never touching ``local/pensieve.db``, ``data/pensieve.db``,
``.env``, or ``~/.pensieve/lite-stores.json``.
"""

from __future__ import annotations

import functools
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

import pytest

from server.sync.schema import CONTRACT_VERSION, DEFAULT_OWNER, FEATURES, LIMITS
from tests.conformance_harness import (
    ConformanceBackend,
    _build_isolated_subprocess_env,
    open_conformance_backend,
    utf16_wire_span,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")

FROZEN_EXPECTED_LIMITS: dict[str, int] = {
    "body_max_code_points": 50_000,
    "accepted_spans_max": 100,
    "operations_per_request": 1,
    "snapshot_page_max_items": 200,
    "snapshot_page_max_bytes": 524_288,
    "projection_inline_max_bytes": 65_536,
    "detail_chunk_max_bytes": 262_144,
    "detail_total_max_bytes": 8_388_608,
    "snapshot_ttl_seconds": 1800,
    "snapshots_concurrent_max": 2,
    "changes_page_max_items": 200,
    "changes_page_max_bytes": 524_288,
}


def _external_backend_configured() -> bool:
    return bool(
        os.environ.get("PENSIEVE_BACKEND_BIN", "").strip()
        or os.environ.get("PENSIEVE_BACKEND_URL", "").strip()
    )


def skip_when_external_backend(fn):
    """Decorates ``inprocess``-only tests so they skip cleanly when external backend env vars are set."""
    marked = pytest.mark.skipif(
        _external_backend_configured(),
        reason="inprocess-only test skipped when PENSIEVE_BACKEND_BIN or PENSIEVE_BACKEND_URL is set",
    )(fn)

    @functools.wraps(marked)
    def _wrapped(*args, **kwargs):
        if _external_backend_configured():
            pytest.skip(
                "inprocess-only test skipped when PENSIEVE_BACKEND_BIN or PENSIEVE_BACKEND_URL is set"
            )
        return marked(*args, **kwargs)

    return _wrapped


@pytest.fixture()
def backend(tmp_path: Path):
    with open_conformance_backend(tmp_path, auth_password="phase0-secret") as session:
        yield session


def _assert_core_http_conformance(session: ConformanceBackend, *, diary_date: str) -> None:
    """Runs core black-box HTTP assertions independent of backend implementation language."""
    # 1. Public health & meta endpoints
    health = session.get("/api/health")
    assert health.status_code == 200, health.text
    assert health.json() == {"ok": True, "auth_ready": True}
    assert health.headers.get("access-control-allow-origin") == "*"

    meta = session.get("/api/meta")
    assert meta.status_code == 200, meta.text
    meta_body = meta.json()
    assert meta_body["name"] == "Pensieve"
    assert isinstance(meta_body["version"], str) and _SEMVER_RE.match(meta_body["version"])
    assert {"meta", "diary", "writing", "mobile_sync"}.issubset(set(meta_body["plugins"]))
    assert isinstance(meta_body["uptime_seconds"], (int, float)) and meta_body["uptime_seconds"] >= 0

    # 2. 401 unauthorized boundary before login
    unauth = session.unauthenticated_client()
    assert unauth.get("/api/me").status_code == 401
    sync_unauth = unauth.get("/api/mobile-sync/capabilities")
    assert sync_unauth.status_code == 401
    assert sync_unauth.json()["code"] == "auth_required"
    assert sync_unauth.json()["retryable"] is False

    # 3. Login & authenticated session verification
    bad_login = session.post("/api/login", json={"password": "wrong-password"})
    assert bad_login.status_code == 401
    login_resp = session.login()
    assert login_resp.json()["ok"] is True
    assert isinstance(login_resp.json().get("expires_at"), str)
    assert session.get("/api/me").json() == {"ok": True, "user": "pensieve"}
    # Sibling unauthenticated client remains 401
    assert unauth.get("/api/me").status_code == 401

    # 4. Diary ensure + UTF-16 emoji/ZWJ accepted_spans roundtrip + 422 + 409
    ensured = session.post("/api/diaries/ensure", json={"diary_date": diary_date})
    assert ensured.status_code == 201, ensured.text
    diary = ensured.json()
    assert diary["created"] is True
    assert diary["draft"]["accepted_spans"] == []
    diary_id = diary["id"]
    v1 = diary["draft"]["draft_version"]

    ensured_again = session.post("/api/diaries/ensure", json={"diary_date": diary_date})
    assert ensured_again.status_code == 201
    assert ensured_again.json()["id"] == diary_id
    assert ensured_again.json()["created"] is False

    body = "起笔🙂中间👨‍👩‍👧‍👦彩虹🏳️‍🌈收尾"
    idx_smile = body.index("起笔🙂")
    span_smile = utf16_wire_span(body, idx_smile, idx_smile + 3, "sug-smile")
    idx_family = body.index("👨‍👩‍👧‍👦")
    span_family = utf16_wire_span(body, idx_family, idx_family + len("👨‍👩‍👧‍👦"), "sug-family")
    idx_flag = body.index("🏳️‍🌈")
    span_flag = utf16_wire_span(body, idx_flag, idx_flag + len("🏳️‍🌈"), "sug-flag")

    # Verify UTF-16 widths differ from code-point widths for surrogate-pair & ZWJ emojis
    assert span_smile["end"] - span_smile["start"] == 4  # 2 CJK + 2 UTF-16 surrogate units
    assert span_family["end"] - span_family["start"] == 11  # 4*2 surrogates + 3*1 ZWJ
    assert span_flag["end"] - span_flag["start"] == 6  # 2 + 1 (VS16) + 1 (ZWJ) + 2

    # Submit spans out-of-order; server must validate and persist sorted UTF-16 wire spans
    saved = session.put(
        f"/api/diaries/{diary_id}/draft",
        json={
            "body": body,
            "expected_version": v1,
            "accepted_spans": [span_flag, span_smile, span_family],
        },
    )
    assert saved.status_code == 200, saved.text
    saved_draft = saved.json()
    v2 = saved_draft["draft_version"]
    assert v2 == v1 + 1
    expected_sorted_spans = [span_smile, span_family, span_flag]
    assert saved_draft["accepted_spans"] == expected_sorted_spans

    today = session.get("/api/diaries/today", params={"diary_date": diary_date})
    assert today.status_code == 200
    assert today.json()["draft"]["body"] == body
    assert today.json()["draft"]["accepted_spans"] == expected_sorted_spans

    # 422 rejection: surrogate midpoint inside 🙂 (UTF-16 offsets 2..4 -> midpoint 3)
    surrogate_split = session.put(
        f"/api/diaries/{diary_id}/draft",
        json={
            "body": body,
            "expected_version": v2,
            "accepted_spans": [
                {"start": 2, "end": 3, "text": "🙂", "suggestion_id": "bad-surrogate"}
            ],
        },
    )
    assert surrogate_split.status_code == 422, surrogate_split.text
    assert "补全来源范围无效" in surrogate_split.json()["detail"]

    # 422 rejection: surrogate midpoint inside ZWJ 👨‍👩‍👧‍👦
    zwj_surrogate_split = session.put(
        f"/api/diaries/{diary_id}/draft",
        json={
            "body": body,
            "expected_version": v2,
            "accepted_spans": [
                {
                    "start": span_family["start"],
                    "end": span_family["start"] + 1,
                    "text": "👨",
                    "suggestion_id": "bad-zwj-mid",
                }
            ],
        },
    )
    assert zwj_surrogate_split.status_code == 422, zwj_surrogate_split.text

    # 422 rejection: overlapping UTF-16 spans
    overlapping = session.put(
        f"/api/diaries/{diary_id}/draft",
        json={
            "body": body,
            "expected_version": v2,
            "accepted_spans": [
                utf16_wire_span(body, 0, 3, "s1"),
                utf16_wire_span(body, 2, 4, "s2"),
            ],
        },
    )
    assert overlapping.status_code == 422, overlapping.text
    assert "重叠" in overlapping.json()["detail"]

    # 409 conflict on stale expected_version
    conflict = session.put(
        f"/api/diaries/{diary_id}/draft",
        json={
            "body": "过期版本覆盖尝试",
            "expected_version": v1,
            "accepted_spans": [],
        },
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["detail"]["server_draft"]["draft_version"] == v2

    # Confirmed draft MUST remain intact after 422 and 409 rejections
    after_rejections = session.get("/api/diaries/today", params={"diary_date": diary_date}).json()
    assert after_rejections["draft"]["draft_version"] == v2
    assert after_rejections["draft"]["body"] == body
    assert after_rejections["draft"]["accepted_spans"] == expected_sorted_spans

    # 5. Frozen mobile-sync capabilities contract
    caps_resp = session.get("/api/mobile-sync/capabilities")
    assert caps_resp.status_code == 200, caps_resp.text
    caps = caps_resp.json()
    assert caps["contract_version"] == "pensieve-mobile-sync/1" == CONTRACT_VERSION
    assert caps["owner_id"] == DEFAULT_OWNER == "pensieve"
    assert isinstance(caps["server_id"], str) and caps["server_id"]
    assert isinstance(caps["epoch"], str) and caps["epoch"]
    assert caps["limits"] == FROZEN_EXPECTED_LIMITS == LIMITS
    assert caps["features"] == list(FEATURES)


def test_health_and_meta_contract(backend: ConformanceBackend) -> None:
    health = backend.get("/api/health")
    assert health.status_code == 200
    assert health.json() == {"ok": True, "auth_ready": True}
    assert health.headers.get("access-control-allow-origin") == "*"

    meta = backend.get("/api/meta")
    assert meta.status_code == 200
    payload = meta.json()
    assert payload["name"] == "Pensieve"
    assert isinstance(payload["version"], str) and _SEMVER_RE.match(payload["version"])
    assert "mobile_sync" in payload["plugins"]
    assert payload["uptime_seconds"] >= 0


def test_auth_login_logout_and_401_boundary(backend: ConformanceBackend) -> None:
    assert backend.get("/api/me").status_code == 401
    assert backend.get("/api/diaries/today").status_code == 401
    assert backend.post("/api/diaries/ensure", json={"diary_date": "2026-10-18"}).status_code == 401

    unauth_caps = backend.get("/api/mobile-sync/capabilities")
    assert unauth_caps.status_code == 401
    assert unauth_caps.json() == {
        "code": "auth_required",
        "message": "未登录，请先登录后再同步",
        "retryable": False,
    }

    wrong = backend.post("/api/login", json={"password": "wrong"})
    assert wrong.status_code == 401

    backend.login()
    assert backend.get("/api/me").json() == {"ok": True, "user": "pensieve"}

    logout = backend.post("/api/logout")
    assert logout.status_code == 200
    assert logout.json() == {"ok": True}
    assert backend.get("/api/me").status_code == 401


@skip_when_external_backend
def test_diary_draft_utf16_spans_422_and_409_inprocess(backend: ConformanceBackend) -> None:
    assert backend.mode == "inprocess"
    _assert_core_http_conformance(backend, diary_date="2026-10-18")


def test_frozen_mobile_sync_capabilities_contract(backend: ConformanceBackend) -> None:
    backend.login()
    first = backend.get("/api/mobile-sync/capabilities")
    assert first.status_code == 200
    first_json = first.json()

    assert set(first_json.keys()) == {
        "contract_version",
        "server_id",
        "owner_id",
        "epoch",
        "limits",
        "features",
    }
    assert first_json["contract_version"] == "pensieve-mobile-sync/1"
    assert first_json["owner_id"] == "pensieve"
    assert first_json["limits"] == FROZEN_EXPECTED_LIMITS
    assert first_json["features"] == list(FEATURES)

    second_json = backend.get("/api/mobile-sync/capabilities").json()
    assert second_json["server_id"] == first_json["server_id"]
    assert second_json["epoch"] == first_json["epoch"]


def test_harness_lazy_import_env_scrubbing_and_utf16_span_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. utf16_wire_span validates 0 <= cp_start <= cp_end <= len(full_text) and rejects bool
    with pytest.raises(ValueError):
        utf16_wire_span("hello", -1, 2)
    with pytest.raises(ValueError):
        utf16_wire_span("hello", 3, 2)
    with pytest.raises(ValueError):
        utf16_wire_span("hello", 0, 6)
    with pytest.raises(TypeError):
        utf16_wire_span("hello", True, 2)

    # 2. _build_isolated_subprocess_env strips ambient MCP/auth variables
    for k in (
        "PENSIEVE_AUTH_PASSWORD_FILE",
        "PENSIEVE_COOKIE_SECURE",
        "PENSIEVE_MAINTENANCE",
        "PENSIEVE_AGENT_TOKEN",
        "PENSIEVE_API_URL",
        "PENSIEVE_ENDPOINT_FILE",
    ):
        monkeypatch.setenv(k, "leaked-ambient-value")
    isolated = _build_isolated_subprocess_env(
        host="127.0.0.1",
        port=18095,
        db_path=tmp_path / "db.sqlite",
        data_dir=tmp_path / "data",
        work_dir=tmp_path,
        auth_password="pw",
    )
    for k in (
        "PENSIEVE_AUTH_PASSWORD_FILE",
        "PENSIEVE_COOKIE_SECURE",
        "PENSIEVE_MAINTENANCE",
        "PENSIEVE_AGENT_TOKEN",
        "PENSIEVE_API_URL",
        "PENSIEVE_ENDPOINT_FILE",
    ):
        assert k not in isolated

    # 3. Importing tests.conformance_harness outside pytest MUST NOT import server.main
    probe_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("PENSIEVE_")
    }
    existing_py_path = probe_env.get("PYTHONPATH", "")
    probe_env["PYTHONPATH"] = (
        f"{REPO_ROOT}{os.pathsep}{existing_py_path}" if existing_py_path else str(REPO_ROOT)
    )
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, tests.conformance_harness; "
            "assert 'server.main' not in sys.modules, 'server.main imported eagerly!'; "
            "assert 'server.paths' not in sys.modules, 'server.paths imported eagerly!'",
        ],
        env=probe_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
    )
    assert probe.returncode == 0, probe.stderr


def _write_cross_platform_backend_wrapper(tmp_path: Path) -> Path:
    if os.name == "nt":
        wrapper_script = tmp_path / "run_uvicorn_backend.cmd"
        wrapper_script.write_text(
            "@echo off\r\n"
            "if defined PYTHONPATH (\r\n"
            f'    set "PYTHONPATH={REPO_ROOT};%PYTHONPATH%"\r\n'
            ") else (\r\n"
            f'    set "PYTHONPATH={REPO_ROOT}"\r\n'
            ")\r\n"
            f'"{sys.executable}" -m server.main %*\r\n',
            encoding="utf-8",
        )
        return wrapper_script

    wrapper_script = tmp_path / "run_uvicorn_backend.py"
    wrapper_script.write_text(
        "#!/usr/bin/env python3\n"
        "import os\n"
        "import sys\n"
        f"repo = {str(REPO_ROOT)!r}\n"
        f"target_py = {str(sys.executable)!r}\n"
        "existing = os.environ.get('PYTHONPATH', '')\n"
        "os.environ['PYTHONPATH'] = f'{repo}{os.pathsep}{existing}' if existing else repo\n"
        "os.execv(target_py, [target_py, '-m', 'server.main', *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    wrapper_script.chmod(
        wrapper_script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    )
    return wrapper_script


def test_subprocess_binary_and_live_url_driver_self_test(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Self-tests ``PENSIEVE_BACKEND_BIN`` and ``PENSIEVE_BACKEND_URL`` driver paths end-to-end."""
    wrapper_script = _write_cross_platform_backend_wrapper(tmp_path)

    monkeypatch.setenv("PENSIEVE_BACKEND_BIN", str(wrapper_script))
    monkeypatch.delenv("PENSIEVE_BACKEND_URL", raising=False)

    bin_work_dir = tmp_path / "binary-harness-run"
    with open_conformance_backend(bin_work_dir, auth_password="ext-bin-password") as bin_session:
        assert bin_session.mode == "binary"
        assert bin_session.process is not None
        assert bin_session.process.poll() is None
        assert bin_session.base_url.startswith("http://127.0.0.1:")

        _assert_core_http_conformance(bin_session, diary_date="2026-10-20")
        assert bin_session.db_path.exists()

        # Also exercise Mode 3 (`PENSIEVE_BACKEND_URL`) attaching to the live subprocess URL.
        monkeypatch.delenv("PENSIEVE_BACKEND_BIN", raising=False)
        monkeypatch.setenv("PENSIEVE_BACKEND_URL", bin_session.base_url)

        url_work_dir = tmp_path / "live-url-harness-run"
        with open_conformance_backend(
            url_work_dir, auth_password="ext-bin-password"
        ) as url_session:
            assert url_session.mode == "live_url"
            assert url_session.process is None
            url_session.login()
            caps = url_session.get("/api/mobile-sync/capabilities")
            assert caps.status_code == 200
            assert caps.json()["contract_version"] == "pensieve-mobile-sync/1"
            assert caps.json()["limits"] == FROZEN_EXPECTED_LIMITS

        spawned_proc = bin_session.process

    # Teardown MUST terminate the external server subprocess cleanly.
    assert spawned_proc.poll() is not None
