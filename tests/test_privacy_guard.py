"""Unit and repository-wide regression tests for privacy/secret hygiene guard and canonical Apache-2.0 LICENSE."""

from __future__ import annotations

import hashlib
import subprocess
import time
from pathlib import Path

from tools.check_privacy_guard import (
    CANONICAL_APACHE_2_SHA256,
    list_git_tracked_files,
    scan_commit_messages,
    scan_repository,
    scan_text_content,
    verify_apache_license_and_notice,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_canonical_apache_license_and_notice_exist() -> None:
    issues = verify_apache_license_and_notice(REPO_ROOT)
    assert issues == [], f"LICENSE/NOTICE validation failed: {issues}"

    raw_lf = (REPO_ROOT / "LICENSE").read_bytes().replace(b"\r\n", b"\n")
    assert hashlib.sha256(raw_lf).hexdigest() == CANONICAL_APACHE_2_SHA256
    notice_text = (REPO_ROOT / "NOTICE").read_text(encoding="utf-8")
    assert "Pensieve" in notice_text
    assert "Copyright 2026 Pensieve Contributors" in notice_text


def test_live_repository_passes_privacy_guard_with_zero_false_positives() -> None:
    report = scan_repository(REPO_ROOT, check_git_log=True)
    assert report["files_scanned"] >= 500
    assert report["violations"] == [], f"Unexpected privacy guard violations: {report['violations']}"


def test_verify_apache_license_handles_crlf_and_catches_tampering(tmp_path: Path) -> None:
    canonical = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    # Windows CRLF checkout of verbatim Apache-2.0 must pass cleanly
    (tmp_path / "LICENSE").write_bytes(canonical.replace("\n", "\r\n").encode("utf-8"))
    (tmp_path / "NOTICE").write_text("Pensieve\nCopyright 2026 Pensieve Contributors\n", encoding="utf-8")
    assert verify_apache_license_and_notice(tmp_path) == []

    # Modified appendix or missing NOTICE must fail
    tampered = canonical.replace(
        "Copyright [yyyy] [name of copyright owner]",
        "Copyright 2026 Custom Owner",
    )
    (tmp_path / "LICENSE").write_text(tampered, encoding="utf-8")
    (tmp_path / "NOTICE").unlink()
    issues = verify_apache_license_and_notice(tmp_path)
    assert any(item["rule"] == "license_non_canonical_apache2" for item in issues)
    assert any(item["rule"] == "notice_missing" for item in issues)


def test_privacy_guard_blocks_forbidden_filenames_secrets_and_redacts_details(tmp_path: Path) -> None:
    # Construct synthetic secret tokens dynamically so this test file itself stays 100% clean.
    fake_openai = "sk-" + "proj_RealLookingSecretToken987654"
    fake_allowlisted_elsewhere = "sk-" + "cloud-main-secret"
    fake_gh = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"
    fake_aws = "ASIA" + "IOSFODNN7EXAMPLE"
    fake_tailscale = ".".join(["100", "91", "42", "17"])
    fake_lan = ".".join(["192", "168", "31", "88"])
    fake_macos_path = "/" + "users" + "/" + "realperson_dev/Desktop/secret"
    fake_linux_path = "/" + "home" + "/" + "realperson_linux/.ssh/id_ed25519"
    fake_win_escaped = "C:\\\\" + "Users" + "\\\\realperson_win\\\\AppData"
    fake_pem = (
        "-----BEGIN " + "PRIVATE KEY-----\n"
        "MC4CAQAwBQYDK2VwBCIEIFakePrivateKeyMaterialBase64Payload12345678\n"
        "-----END " + "PRIVATE KEY-----"
    )

    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (tmp_path / ".env.example").write_text("SECRET=placeholder\n", encoding="utf-8")
    (tmp_path / "leak.sqlite-wal").write_bytes(b"SQLite format 3\x00")
    (tmp_path / "nested" / ".local").mkdir(parents=True)
    (tmp_path / "nested" / ".local" / "notes.md").write_text("private", encoding="utf-8")
    (tmp_path / "cert.pem").write_text("priv", encoding="utf-8")
    (tmp_path / "hot-update-public.pem").write_text("pub", encoding="utf-8")
    (tmp_path / "sample.py").write_text(
        "\n".join(
            [
                f"K1 = '{fake_openai}'",
                f"K_WRONG_FILE = '{fake_allowlisted_elsewhere}'",
                f"K2 = '{fake_gh}'",
                f"K3 = '{fake_aws}'",
                f"TS = 'http://{fake_tailscale}:30000'",
                f"LAN = '.{fake_lan}'",
                f"P1 = '{fake_macos_path}'",
                f"P2 = '{fake_linux_path}'",
                f'P3 = "{fake_win_escaped}"',
                fake_pem,
                "OK_PATH = '/Users/demo/project'",
                "OK_LINUX = '/home/tester/work'",
                "OK_CIDR = '100.64.0.0/10'",
                "OK_FIXTURE_TS = '100.64.10.20'",
                "OK_FIXTURE_LAN = '192.168.1.50'",
            ]
        ),
        encoding="utf-8",
    )

    tracked = [
        ".env",
        ".env.example",
        "leak.sqlite-wal",
        "nested/.local/notes.md",
        "cert.pem",
        "hot-update-public.pem",
        "sample.py",
    ]
    report = scan_repository(tmp_path, tracked_files=tracked, check_license=False, check_git_log=False)
    rules_hit = {v["rule"] for v in report["violations"]}

    assert "forbidden_tracked_file" in rules_hit
    assert "api_key_or_token" in rules_hit
    assert "private_tailscale_ip" in rules_hit
    assert "private_lan_ip" in rules_hit
    assert "macos_personal_path" in rules_hit
    assert "linux_personal_path" in rules_hit
    assert "windows_personal_path" in rules_hit
    assert "pem_private_key_block" in rules_hit

    # Verify matched secrets/paths/IPs are redacted and never leaked into violation details
    serialized_details = " ".join(v["detail"] for v in report["violations"])
    assert "RealLookingSecretToken987654" not in serialized_details
    assert "realperson_dev" not in serialized_details
    assert fake_tailscale not in serialized_details
    assert fake_lan not in serialized_details

    flagged_files = {v["file"] for v in report["violations"]}
    assert ".env.example" not in flagged_files
    assert "hot-update-public.pem" not in flagged_files
    assert "nested/.local/notes.md" in flagged_files
    assert "cert.pem" in flagged_files


def test_non_ascii_tracked_filenames_and_linear_time_pem_regex(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    non_ascii_key = tmp_path / "私密笔记.key"
    non_ascii_key.write_text("secret", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "私密笔记.key"], check=True)

    tracked = list_git_tracked_files(tmp_path)
    assert "私密笔记.key" in tracked
    rep = scan_repository(tmp_path, check_license=False, check_git_log=False)
    assert any(v["file"] == "私密笔记.key" and v["rule"] == "forbidden_tracked_file" for v in rep["violations"])

    # Verify linear-time O(N) behavior on unclosed PEM header followed by 20,000 newlines
    adversarial = "-----BEGIN " + "PRIVATE KEY-----" + ("\n" * 20000)
    t0 = time.perf_counter()
    assert scan_text_content("adv.txt", adversarial) == []
    assert (time.perf_counter() - t0) < 0.1


def test_commit_message_scanner_catches_leaks() -> None:
    clean_msgs = [
        "abc1234 feat(bench): upgrade 56-case thinking replay suite",
        "def5678 docs: update /Users/demo synthetic example",
    ]
    assert scan_commit_messages(clean_msgs) == []

    leaky_ip = ".".join(["100", "88", "12", "34"])
    leaky_path = "/" + "Users" + "/" + "someone_real/project"
    dirty_msgs = [f"bad0001 fix: debug endpoint {leaky_ip} at {leaky_path}"]
    violations = scan_commit_messages(dirty_msgs)
    rules = {v["rule"] for v in violations}
    assert "private_tailscale_ip" in rules
    assert "macos_personal_path" in rules
