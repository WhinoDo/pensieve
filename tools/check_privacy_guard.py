"""Zero-dependency repository privacy, secret, and Apache-2.0 license guard for CI and pre-release audits.

Enforces:
1. Canonical verbatim Apache-2.0 `LICENSE` text (so GitHub `licensee` recognizes `Apache-2.0` at 100%)
   plus `NOTICE` attribution file per Apache-2.0 Section 4(d).
2. Tracked filename blacklist (no `.env`, `*.db`, `*.sqlite*`, `.local/`, `.licenses/`, private `.pem`/`.key`/SSH keys).
3. Personal host paths (`/Users/<real>`, `/home/<real>`, `C:\\Users\\<real>`), private Tailscale/CGNAT IPs
   (`100.64.0.0/10` and `fd7a:115c:a1e0::/48`), private RFC1918 LAN IPs, API keys/PATs, and PEM private key blocks—
   using strict structural allowlists for synthetic unit-test fixtures so CI runs with zero false positives and
   zero personal identifiers embedded in the guard rules themselves.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

# Official Apache Software Foundation `https://www.apache.org/licenses/LICENSE-2.0.txt` (LF normalized, 11358 bytes).
CANONICAL_APACHE_2_SHA256 = "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"

ALLOWED_MACOS_USERS: frozenset[str] = frozenset({"demo", "dev", "alice", "private", "runner"})
ALLOWED_LINUX_USERS: frozenset[str] = frozenset({"ubuntu", "runner", "user", "tester", "demo", "dev", "alice"})
ALLOWED_WINDOWS_USERS: frozenset[str] = frozenset({"public", "default", "runneradmin", "demo", "dev", "alice"})

# Allowed CIDR network base addresses and synthetic unit-test fixtures.
ALLOWED_TAILSCALE_IPS: frozenset[str] = frozenset({"100.64.0.0", "100.64.10.20"})
ALLOWED_RFC1918_IPS: frozenset[str] = frozenset(
    {
        "10.0.0.0",
        "10.0.0.1",
        "172.16.0.0",
        "192.168.0.0",
        "192.168.1.50",
    }
)

# Explicit synthetic fake API keys used only in Electron `safeStorage` encryption unit tests.
ALLOWED_SYNTHETIC_SK_KEYS_BY_FILE: dict[str, frozenset[str]] = {
    "clients/desktop/test/model-settings.test.cjs": frozenset(
        f"sk-{suffix}"
        for suffix in (
            "cloud-main-secret",
            "decision-env-key",
            "decision-only-key",
            "deep-secret-999",
            "synthetic-test-key",
        )
    )
}

_MACOS_PATH_RE = re.compile(r"(?i)(?<![A-Z]:)/Users/([A-Za-z0-9._-]+)")
_LINUX_PATH_RE = re.compile(r"/home/([A-Za-z0-9._-]+)")
_WINDOWS_PATH_RE = re.compile(r"(?i)\b[A-Z]:(?:\\\\|\\|/)Users(?:\\\\|\\|/)([A-Za-z0-9._-]+)")
_TAILSCALE_IP_RE = re.compile(r"(?<!\d)100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}(?!\d)")
_TAILSCALE_IPV6_RE = re.compile(r"(?i)\bfd7a:115c:a1e0:[0-9a-f:]+\b")
_RFC1918_IP_RE = re.compile(
    r"(?<!\d\.)(?<!\d)(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(?!\.\d)(?!\d)"
)
_API_TOKEN_RE = re.compile(
    r"\b(?:"
    r"sk-[A-Za-z0-9_-]{14,}"
    r"|(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{35}"
    r"|hf_[A-Za-z0-9]{20,}"
    r"|glpat-[A-Za-z0-9_-]{20,}"
    r"|npm_[A-Za-z0-9]{20,}"
    r"|pypi-[A-Za-z0-9_-]{24,}"
    r"|xox[baprs]-[A-Za-z0-9-]{16,}"
    r")\b"
)
# Linear-time O(N) PEM private key detector (handles multiline, encrypted headers, and JSON-escaped `\n`).
_PEM_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:(?:\r?\n|\\n)+)(?=[A-Za-z0-9+/=])"
    r"[A-Za-z0-9+/=:\r\n\\ ,.-]{24,}-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_FORBIDDEN_FILE_SUFFIXES: tuple[str, ...] = (
    ".db",
    ".db-shm",
    ".db-wal",
    ".sqlite",
    ".sqlite-shm",
    ".sqlite-wal",
    ".sqlite3",
    ".sqlite3-shm",
    ".sqlite3-wal",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
)
_FORBIDDEN_EXACT_FILENAMES: frozenset[str] = frozenset(
    {
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        ".npmrc",
        ".pypirc",
    }
)


def _is_valid_ipv4(ip_text: str) -> bool:
    parts = ip_text.split(".")
    if len(parts) != 4:
        return False
    for part in parts:
        if not part.isdigit():
            return False
        num = int(part)
        if num < 0 or num > 255:
            return False
    return True


def _redact_token_class(tok: str) -> str:
    for prefix in ("github_pat_", "sk_live_", "sk_test_", "rk_live_", "rk_test_", "glpat-", "pypi-", "AIza", "AKIA", "ASIA", "npm_", "hf_", "sk-"):
        if tok.startswith(prefix):
            return f"{prefix}<REDACTED>"
    if len(tok) >= 4 and tok[3] in ("_", "-"):
        return f"{tok[:4]}<REDACTED>"
    return "<REDACTED>"


def list_git_tracked_files(repo_root: Path) -> list[str]:
    out = subprocess.check_output(
        ["git", "-C", str(repo_root), "-c", "core.quotepath=false", "ls-files", "-z"],
        text=True,
        encoding="utf-8",
    )
    return [entry for entry in out.split("\0") if entry]


def verify_apache_license_and_notice(repo_root: Path) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    license_path = repo_root / "LICENSE"
    if not license_path.is_file():
        issues.append(
            {
                "rule": "license_missing",
                "file": "LICENSE",
                "detail": "Root LICENSE file is missing.",
            }
        )
    else:
        normalized = license_path.read_bytes().replace(b"\r\n", b"\n")
        digest = hashlib.sha256(normalized).hexdigest()
        if digest != CANONICAL_APACHE_2_SHA256:
            issues.append(
                {
                    "rule": "license_non_canonical_apache2",
                    "file": "LICENSE",
                    "detail": (
                        f"LICENSE SHA-256 ({digest}) differs from canonical Apache-2.0 text "
                        f"({CANONICAL_APACHE_2_SHA256}); move project copyright attribution into NOTICE."
                    ),
                }
            )

    notice_path = repo_root / "NOTICE"
    if not notice_path.is_file():
        issues.append(
            {
                "rule": "notice_missing",
                "file": "NOTICE",
                "detail": "Root NOTICE file is missing (required to hold copyright attribution outside LICENSE).",
            }
        )
    else:
        notice_text = notice_path.read_text(encoding="utf-8", errors="replace")
        if "Pensieve" not in notice_text or "Copyright" not in notice_text:
            issues.append(
                {
                    "rule": "notice_incomplete",
                    "file": "NOTICE",
                    "detail": "NOTICE must include project name 'Pensieve' and a Copyright attribution line.",
                }
            )
    return issues


def check_forbidden_tracked_path(rel_path: str) -> dict[str, Any] | None:
    norm = rel_path.replace("\\", "/").lstrip("./")
    segments = [seg.lower() for seg in norm.split("/") if seg]
    name = norm.rsplit("/", 1)[-1]
    lower_name = name.lower()

    if any(seg in (".local", ".licenses") for seg in segments[:-1]) or lower_name in (".local", ".licenses"):
        return {
            "rule": "forbidden_tracked_file",
            "file": norm,
            "detail": "Local-only private directory entry must never be tracked by Git.",
        }
    if (lower_name == ".env" or lower_name.startswith(".env.")) and lower_name != ".env.example":
        return {
            "rule": "forbidden_tracked_file",
            "file": norm,
            "detail": "Environment file (.env*) other than .env.example must never be tracked.",
        }
    if lower_name in _FORBIDDEN_EXACT_FILENAMES:
        return {
            "rule": "forbidden_tracked_file",
            "file": norm,
            "detail": f"Credential or SSH key file ({name}) must never be tracked.",
        }
    if lower_name.endswith(".pem") and not lower_name.endswith("public.pem"):
        return {
            "rule": "forbidden_tracked_file",
            "file": norm,
            "detail": f"Non-public PEM file ({name}) must never be tracked (only *public.pem is allowed).",
        }
    if lower_name.endswith(_FORBIDDEN_FILE_SUFFIXES):
        return {
            "rule": "forbidden_tracked_file",
            "file": norm,
            "detail": f"Database or private key file ({name}) must never be tracked.",
        }
    return None


def scan_text_content(rel_path: str, text: str) -> list[dict[str, Any]]:
    norm = rel_path.replace("\\", "/")
    violations: list[dict[str, Any]] = []
    allowed_sk = ALLOWED_SYNTHETIC_SK_KEYS_BY_FILE.get(norm, frozenset())

    for m in _PEM_PRIVATE_KEY_BLOCK_RE.finditer(text):
        line_no = text.count("\n", 0, m.start()) + 1
        violations.append(
            {
                "rule": "pem_private_key_block",
                "file": norm,
                "line": line_no,
                "detail": "Detected embedded PEM PRIVATE KEY material (<REDACTED>).",
            }
        )

    for line_no, line in enumerate(text.splitlines(), start=1):
        for m in _WINDOWS_PATH_RE.finditer(line):
            user = m.group(1)
            if user.lower() not in ALLOWED_WINDOWS_USERS:
                violations.append(
                    {
                        "rule": "windows_personal_path",
                        "file": norm,
                        "line": line_no,
                        "detail": "Non-synthetic Windows personal user path detected (<REDACTED>).",
                    }
                )

        for m in _MACOS_PATH_RE.finditer(line):
            user = m.group(1)
            if user.lower() not in ALLOWED_MACOS_USERS:
                violations.append(
                    {
                        "rule": "macos_personal_path",
                        "file": norm,
                        "line": line_no,
                        "detail": "Non-synthetic macOS personal user path detected (<REDACTED>).",
                    }
                )

        for m in _LINUX_PATH_RE.finditer(line):
            user = m.group(1)
            if user not in ALLOWED_LINUX_USERS:
                violations.append(
                    {
                        "rule": "linux_personal_path",
                        "file": norm,
                        "line": line_no,
                        "detail": "Non-synthetic Linux personal home path detected (<REDACTED>).",
                    }
                )

        for m in _TAILSCALE_IP_RE.finditer(line):
            ip_val = m.group(0)
            if _is_valid_ipv4(ip_val) and ip_val not in ALLOWED_TAILSCALE_IPS:
                violations.append(
                    {
                        "rule": "private_tailscale_ip",
                        "file": norm,
                        "line": line_no,
                        "detail": "Private CGNAT / Tailscale IPv4 address detected (<REDACTED>).",
                    }
                )

        if _TAILSCALE_IPV6_RE.search(line):
            violations.append(
                {
                    "rule": "private_tailscale_ip",
                    "file": norm,
                    "line": line_no,
                    "detail": "Private Tailscale ULA IPv6 address detected (<REDACTED>).",
                }
            )

        for m in _RFC1918_IP_RE.finditer(line):
            ip_val = m.group(0)
            if _is_valid_ipv4(ip_val) and ip_val not in ALLOWED_RFC1918_IPS:
                violations.append(
                    {
                        "rule": "private_lan_ip",
                        "file": norm,
                        "line": line_no,
                        "detail": "Non-fixture private RFC1918 LAN IPv4 address detected (<REDACTED>).",
                    }
                )

        for m in _API_TOKEN_RE.finditer(line):
            tok = m.group(0)
            if tok in allowed_sk:
                continue
            violations.append(
                {
                    "rule": "api_key_or_token",
                    "file": norm,
                    "line": line_no,
                    "detail": f"Potential API key or secret token ({_redact_token_class(tok)}) detected.",
                }
            )

    return violations


def scan_commit_messages(messages: list[str]) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    for idx, msg in enumerate(messages, start=1):
        for item in scan_text_content(f"<git-log#{idx}>", msg):
            violations.append(item)
    return violations


def _decode_text_if_non_binary(raw: bytes) -> str | None:
    if not raw:
        return ""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            return None
    if b"\x00" in raw[:8192]:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def scan_repository(
    repo_root: Path,
    *,
    tracked_files: list[str] | None = None,
    check_license: bool = True,
    check_git_log: bool = False,
) -> dict[str, Any]:
    files = tracked_files if tracked_files is not None else list_git_tracked_files(repo_root)
    violations: list[dict[str, Any]] = []

    if check_license:
        violations.extend(verify_apache_license_and_notice(repo_root))

    scanned_count = 0
    for rel_path in files:
        path_issue = check_forbidden_tracked_path(rel_path)
        if path_issue is not None:
            violations.append(path_issue)
        full_path = repo_root / rel_path
        if not full_path.is_file():
            continue
        scanned_count += 1
        content = _decode_text_if_non_binary(full_path.read_bytes())
        if content is None:
            continue
        violations.extend(scan_text_content(rel_path, content))

    commits_checked = 0
    if check_git_log:
        raw_log = subprocess.check_output(
            ["git", "-C", str(repo_root), "log", "--format=%H %s%n%b%x00"],
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        entries = [chunk.strip() for chunk in raw_log.split("\0") if chunk.strip()]
        commits_checked = len(entries)
        violations.extend(scan_commit_messages(entries))

    return {
        "ok": len(violations) == 0,
        "files_scanned": scanned_count,
        "commits_checked": commits_checked,
        "violations_count": len(violations),
        "violations": violations,
    }


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            reconf(errors="replace")

    parser = argparse.ArgumentParser(
        description="Check repository tracked files, Apache-2.0 LICENSE/NOTICE, and privacy/secret hygiene."
    )
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--check-git-log", action="store_true", help="Also scan git commit history messages.")
    parser.add_argument("--skip-license-check", action="store_true", help="Skip canonical Apache-2.0 LICENSE check.")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON summary.")
    args = parser.parse_args(argv)

    report = scan_repository(
        args.repo_root.resolve(),
        check_license=not args.skip_license_check,
        check_git_log=args.check_git_log,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        if report["ok"]:
            print(
                f"[PASS] Privacy & license guard passed: {report['files_scanned']} tracked files scanned"
                + (f", {report['commits_checked']} commits checked" if args.check_git_log else "")
                + ", 0 violations."
            )
        else:
            print(
                f"[FAIL] Privacy & license guard failed with {report['violations_count']} violation(s):",
                file=sys.stderr,
            )
            for item in report["violations"]:
                loc = f"{item['file']}:{item['line']}" if "line" in item else item["file"]
                print(f"  - [{item['rule']}] {loc} -> {item['detail']}", file=sys.stderr)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
