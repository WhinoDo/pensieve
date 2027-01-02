"""Phase 4 End-to-End Verification Suite for `crates/pensieve-desktop` (Tauri v2 Single-Process Runtime).

Exercises the compiled `pensieve-desktop` binary as a black-box OS process via `--headless-self-test`
and `--headless-daemon` (ZERO GUI windows opened, ZERO macOS Keychain access, 100% isolated temp dirs):

1. In-memory `pensieve://app/*` (and Windows WebView2 `http://pensieve.localhost/*`) `oneshot` bridge:
   - `/api/health`, `/api/diaries/ensure`, `/api/diaries/{id}/draft` with UTF-16 ZWJ family emoji
     (`👨‍👩‍👧‍👦`) span validation (200 on exact UTF-16 boundaries, 422 on surrogate split),
   - `POST /api/thinking/stream` (`PENSIEVE_THINKING_MOCK=1`) SSE frames + `cache-control: no-cache`
     + strict `Content-Security-Policy` header + zero `set-cookie`/`content-encoding`,
   - `/api/login` & `/api/logout` 403 block in local mode,
   - Cross-origin `Origin: https://evil.example` 403 rejection.
2. Static `frontend/dist` serving via `pensieve://app/`:
   - `/` (`index.html`), `/write?date=2026-12-30` SPA fallback, static SVG MIME type,
   - Raw & percent-encoded path traversal (`pensieve://app/../../Cargo.toml`) 403 rejection,
   - Escaping symlink inside `dist` 403 rejection,
   - Unknown `pensieve://app/api/nonexistent` 404 JSON.
3. Concurrent external Agent TCP physical isolation (`127.0.0.1:0` -> `build_agent_only_router`):
   - `<userData>/local/agent-endpoint.json` (`0o600`) & `<userData>/local` (`0o700`),
   - Minting `psv_...` token via `pensieve://app/api/agent-tokens`,
   - `GET http://127.0.0.1:<agent_port>/api/agent/v1/context` with `Bearer psv_...` -> 200,
   - Physical `404 Not Found` on `/api/backup`, `/api/agent-tokens`, `/api/diaries/today`, `/api/login`
     over `<agent_port>`,
   - Automatic `agent-endpoint.json` and internal `sessions` row cleanup on `"shutdown"`.
4. Keychain secret isolation, `:30001` credential non-leakage, & legacy Electron smooth upgrade:
   - Saving primary + `:30001` decision + deep LLM config via isolated file mock vault,
   - Asserting `model-config.json` (`0o600`), `get_model_config`, and `GET /api/backup` contain ZERO
     secret substrings,
   - Asserting `baseUrl` change without re-entering `apiKey` is rejected,
   - Probing live mock LLM + `:30001` decision HTTP servers to prove primary `apiKey` never leaks to `:30001`,
   - Pre-seeding legacy Electron `safeStorage` `model-config.json` (`encryptedKey`) + existing SQLite
     `local/pensieve.db` diaries -> preserves diaries in-place and reports `needs_key_rebind == True`
     while retaining `baseUrl` and `model`.
5. Ed25519 SPKI signed update manifest & Cloudflare mirror verification:
   - Verifying `keyId` of `crates/pensieve-desktop/assets/hot-update-public.pem` byte-for-byte,
   - Generating an Ed25519 keypair, signing a canonical manifest, verifying acceptance,
   - Tampering 1 byte of `version`, `sha256`, and `signature` and asserting rejection,
   - Downgrade rejection (`0.2.13` vs `0.2.14`),
   - Live local loopback HTTP & HTTPS mirror `pensieve-download-manifest/1` check + `PENSIEVE_OFFLINE=1` bypass.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import http.server
import json
import os
from pathlib import Path
import queue
import sqlite3
import subprocess
import tempfile
import threading
from typing import Any, Iterator
import uuid

import httpx
import pytest

from tests.conformance_harness import _terminate_process_cleanly

REPO_ROOT = Path(__file__).resolve().parent.parent
EXPECTED_STRICT_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "font-src 'self' data:; img-src 'self' data: blob:; connect-src 'self'; "
    "object-src 'none'; frame-src 'none'; base-uri 'self'; frame-ancestors 'none'"
)


def _scrubbed_env() -> dict[str, str]:
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PENSIEVE_", "PLUGIN_", "LLM_"))
    }


def _resolve_cargo_target_dir() -> Path:
    raw = os.environ.get("CARGO_TARGET_DIR", "").strip()
    if raw:
        return Path(raw)
    return REPO_ROOT / "target"


def _cargo_build_env(target_dir: Path) -> dict[str, str]:
    env = _scrubbed_env()
    home = env.get("HOME", str(Path.home()))
    env["PATH"] = f"{home}/.cargo/bin:/opt/homebrew/bin:{env.get('PATH', '')}"
    env["CARGO_TARGET_DIR"] = str(target_dir)
    venv_py = REPO_ROOT / ".venv" / "bin" / "python"
    if venv_py.is_file():
        env["PYO3_PYTHON"] = str(venv_py)
    return env


def _latest_desktop_rust_mtime() -> float:
    latest = 0.0
    for f in (REPO_ROOT / "Cargo.toml", REPO_ROOT / "Cargo.lock"):
        if f.is_file():
            latest = max(latest, f.stat().st_mtime)
    for dirpath, _, filenames in os.walk(REPO_ROOT / "crates"):
        for name in filenames:
            if name in {"Cargo.toml", "tauri.conf.json"} or name.endswith(".rs"):
                latest = max(latest, (Path(dirpath) / name).stat().st_mtime)
    return latest


@pytest.fixture(scope="module")
def desktop_binary() -> Path:
    exe_name = "pensieve-desktop.exe" if os.name == "nt" else "pensieve-desktop"
    explicit = os.environ.get("PENSIEVE_DESKTOP_BIN", "").strip()
    if explicit and Path(explicit).is_file():
        return Path(explicit)

    target_dir = _resolve_cargo_target_dir()
    src_mtime = _latest_desktop_rust_mtime()
    for profile in ("release", "debug"):
        cand = target_dir / profile / exe_name
        if cand.is_file() and cand.stat().st_mtime >= src_mtime:
            return cand
    bin_path = target_dir / "debug" / exe_name
    subprocess.run(
        ["cargo", "build", "--bin", "pensieve-desktop"],
        cwd=REPO_ROOT,
        env=_cargo_build_env(target_dir),
        check=True,
    )
    assert bin_path.is_file(), f"Missing compiled binary at {bin_path}"
    return bin_path


def _popen_group_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


class HeadlessDesktopClient:
    def __init__(
        self,
        proc: subprocess.Popen[str],
        handshake: dict[str, Any],
        *,
        line_queue: queue.Queue[str | None],
        drainer_thread: threading.Thread,
        stderr_log_path: Path,
    ) -> None:
        self.proc = proc
        self.handshake = handshake
        self.agent_port: int = int(handshake["agent_port"])
        self.agent_endpoint_file = Path(handshake["agent_endpoint_file"])
        self._line_queue = line_queue
        self.drainer_thread = drainer_thread
        self.stderr_log_path = stderr_log_path

    def read_stderr_log(self) -> str:
        if self.stderr_log_path.is_file():
            return self.stderr_log_path.read_text(encoding="utf-8", errors="replace")
        return ""

    def rpc(self, payload: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
        assert self.proc.stdin is not None
        line_out = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        self.proc.stdin.write(line_out)
        self.proc.stdin.flush()

        try:
            raw_reply = self._line_queue.get(timeout=timeout)
        except queue.Empty as exc:
            raise TimeoutError(
                f"Headless daemon RPC {payload.get('cmd')!r} timed out after {timeout:.1f}s; "
                f"stderr={self.read_stderr_log()}"
            ) from exc
        assert raw_reply, (
            f"Headless daemon closed stdout unexpectedly; stderr={self.read_stderr_log()}"
        )
        return json.loads(raw_reply)

    def uri_request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: Any = None,
    ) -> dict[str, Any]:
        cmd: dict[str, Any] = {
            "cmd": "uri_request",
            "method": method,
            "url": url,
        }
        if headers:
            cmd["headers"] = headers
        if body is not None:
            cmd["body"] = body
        return self.rpc(cmd)


@contextmanager
def running_headless_desktop(
    desktop_bin: Path,
    user_data_dir: Path,
    *,
    vault_file: Path | None = None,
    frontend_dist: Path | None = None,
    extra_env: dict[str, str] | None = None,
    send_shutdown: bool = True,
) -> Iterator[HeadlessDesktopClient]:
    user_data_dir.parent.mkdir(parents=True, exist_ok=True)
    nonce = uuid.uuid4().hex[:8]
    resolved_vault = vault_file or (
        user_data_dir.parent / f".mock-vault-{os.getpid()}-{nonce}.json"
    )
    resolved_dist = frontend_dist or (REPO_ROOT / "frontend" / "dist")
    stderr_log_path = (
        user_data_dir.parent
        / f".headless-stderr-{user_data_dir.name}-{os.getpid()}-{nonce}.log"
    )

    env = _scrubbed_env()
    env["PENSIEVE_USER_DATA"] = str(user_data_dir)
    env["PENSIEVE_MOCK_KEYCHAIN"] = "1"
    env["PENSIEVE_THINKING_MOCK"] = "1"
    env["PENSIEVE_AUTO_SYNC_LITE"] = "0"
    if extra_env:
        env.update(extra_env)

    cmd = [
        str(desktop_bin),
        "--headless-daemon",
        "--user-data",
        str(user_data_dir),
        "--vault-file",
        str(resolved_vault),
        "--frontend-dist",
        str(resolved_dist),
    ]
    with stderr_log_path.open("w", encoding="utf-8") as stderr_handle:
        proc = subprocess.Popen(
            cmd,
            cwd=REPO_ROOT,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_handle,
            text=True,
            encoding="utf-8",
            **_popen_group_kwargs(),
        )
        drainer_thread: threading.Thread | None = None
        client: HeadlessDesktopClient | None = None
        try:
            assert proc.stdout is not None
            line_queue: queue.Queue[str | None] = queue.Queue()

            def _drain_stdout(pipe: Any) -> None:
                try:
                    for line in iter(pipe.readline, ""):
                        line_queue.put(line)
                except ValueError:
                    pass
                finally:
                    line_queue.put(None)

            drainer_thread = threading.Thread(
                target=_drain_stdout,
                args=(proc.stdout,),
                name="pensieve-headless-stdout-drainer",
                daemon=True,
            )
            drainer_thread.start()

            try:
                first_line = line_queue.get(timeout=15.0)
            except queue.Empty as exc:
                err_txt = stderr_log_path.read_text(encoding="utf-8", errors="replace")
                raise TimeoutError(
                    f"Timed out waiting for headless daemon handshake; stderr={err_txt}"
                ) from exc
            assert first_line, (
                "Daemon failed to emit handshake: "
                f"{stderr_log_path.read_text(encoding='utf-8', errors='replace')}"
            )
            handshake = json.loads(first_line)
            assert handshake.get("ready") is True
            client = HeadlessDesktopClient(
                proc,
                handshake,
                line_queue=line_queue,
                drainer_thread=drainer_thread,
                stderr_log_path=stderr_log_path,
            )
            yield client
            if send_shutdown and proc.poll() is None:
                ack = client.rpc({"cmd": "shutdown"})
                assert ack.get("ok") is True and ack.get("shutdown") is True
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()
            rc = proc.wait(timeout=10.0)
            assert rc == 0, f"Non-zero exit {rc}: {client.read_stderr_log()}"
        finally:
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()
            _terminate_process_cleanly(proc)
            if drainer_thread is not None:
                drainer_thread.join(timeout=2.0)
            if proc.stdout is not None and not proc.stdout.closed:
                proc.stdout.close()


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _compute_pem_key_id(pem_text: str) -> str:
    b64_lines = [
        line.strip()
        for line in pem_text.strip().splitlines()
        if line.strip() and not line.strip().startswith("-----")
    ]
    der = base64.b64decode("".join(b64_lines))
    assert len(der) == 44, f"Expected 44-byte Ed25519 SPKI DER, got {len(der)}"
    assert der[:12] == bytes.fromhex("302a300506032b6570032100")
    return hashlib.sha256(der).hexdigest()[:16]


def _generate_node_ed25519_keypair() -> dict[str, str]:
    script = """
const crypto = require('node:crypto');
const { publicKey, privateKey } = crypto.generateKeyPairSync('ed25519');
const der = publicKey.export({ type: 'spki', format: 'der' });
const keyId = crypto.createHash('sha256').update(der).digest('hex').slice(0, 16);
console.log(JSON.stringify({
  keyId,
  publicKeyPem: publicKey.export({ type: 'spki', format: 'pem' }).toString(),
  privateKeyPem: privateKey.export({ type: 'pkcs8', format: 'pem' }).toString(),
}));
"""
    out = subprocess.check_output(
        ["node", "-e", script],
        cwd=REPO_ROOT,
        text=True,
        encoding="utf-8",
        timeout=10.0,
    )
    return json.loads(out.strip())


def _sign_manifest_ed25519(unsigned: dict[str, Any], private_key_pem: str) -> dict[str, Any]:
    script = """
const crypto = require('node:crypto');
function canonicalize(v) {
  if (v === null || typeof v === 'boolean' || typeof v === 'number' || typeof v === 'string') {
    return JSON.stringify(v);
  }
  if (Array.isArray(v)) {
    return '[' + v.map(canonicalize).join(',') + ']';
  }
  const keys = Object.keys(v).filter((k) => v[k] !== undefined).sort();
  return '{' + keys.map((k) => JSON.stringify(k) + ':' + canonicalize(v[k])).join(',') + '}';
}
const input = JSON.parse(process.argv[1]);
const privKey = crypto.createPrivateKey(input.priv);
const pubDer = crypto.createPublicKey(privKey).export({ type: 'spki', format: 'der' });
const keyId = crypto.createHash('sha256').update(pubDer).digest('hex').slice(0, 16);
const payload = {};
for (const [k, v] of Object.entries(input.manifest)) {
  if (k !== 'signature') payload[k] = v;
}
payload.keyId = keyId;
const sig = crypto.sign(null, Buffer.from(canonicalize(payload), 'utf8'), privKey).toString('base64');
console.log(JSON.stringify({ ...payload, signature: sig }));
"""
    payload = json.dumps({"manifest": unsigned, "priv": private_key_pem})
    out = subprocess.check_output(
        ["node", "-e", script, payload],
        cwd=REPO_ROOT,
        text=True,
        encoding="utf-8",
        timeout=10.0,
    )
    return json.loads(out.strip())


def test_headless_self_test_cli_mode(desktop_binary: Path, tmp_path: Path) -> None:
    env = _scrubbed_env()
    env["PENSIEVE_USER_DATA"] = str(tmp_path / "selftest-userdata")
    env["PENSIEVE_MOCK_KEYCHAIN"] = "1"
    res = subprocess.run(
        [str(desktop_binary), "--headless-self-test"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15.0,
        check=True,
    )
    summary = json.loads(res.stdout.strip())
    assert summary["ok"] is True
    assert summary["mode"] == "headless-self-test"
    assert summary["health_status"] == 200
    assert summary["endpoint_cleaned"] is True


def test_in_memory_protocol_bridge_diary_zwj_emoji_sse_and_origin_guards(
    desktop_binary: Path,
    tmp_path: Path,
) -> None:
    user_data = tmp_path / "userdata-bridge"
    with running_headless_desktop(desktop_binary, user_data) as daemon:
        # 1. Health check via pensieve://app, pensieve://localhost, and Windows WebView2 http(s)://pensieve.localhost
        for base, origin in (
            ("pensieve://app", "pensieve://app"),
            ("pensieve://localhost", "pensieve://localhost"),
            ("http://pensieve.localhost", "http://pensieve.localhost"),
            ("https://pensieve.localhost", "https://pensieve.localhost"),
        ):
            health = daemon.uri_request(
                "GET",
                f"{base}/api/health",
                headers={"Origin": origin, "Cookie": "pensieve_session=untrusted"},
            )
            assert health["status"] == 200
            assert health["json"] == {"ok": True, "auth_ready": True}
            assert health["headers"]["content-security-policy"] == EXPECTED_STRICT_CSP
            assert "set-cookie" not in health["headers"]
            assert "content-encoding" not in health["headers"]
            assert "content-length" not in health["headers"]

        # 2. Cross-origin, Sec-Fetch-Site: cross-site, and non-local Referer rejection
        for evil_origin in (
            "https://evil.example",
            "http://pensieve.app",
            "http://localhost:3000",
            "null",
        ):
            rejected = daemon.uri_request(
                "GET",
                "pensieve://app/api/me",
                headers={"Origin": evil_origin},
            )
            assert rejected["status"] == 403

        cross_site_nav = daemon.uri_request(
            "GET",
            "pensieve://app/api/backup",
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert cross_site_nav["status"] == 403

        for bad_referer in (
            "https://evil.example/notes",
            "http://pensieve.app/",
            "https://remote.pensieve.example/write",
            "null",
        ):
            bad_ref_res = daemon.uri_request(
                "GET",
                "pensieve://app/api/backup",
                headers={"Referer": bad_referer},
            )
            assert bad_ref_res["status"] == 403

        for ok_referer in (
            "pensieve://app/write?date=2026-12-30",
            "pensieve://localhost/write",
            "http://pensieve.localhost/inbox",
        ):
            ok_ref_res = daemon.uri_request(
                "GET",
                "pensieve://localhost/api/health",
                headers={"Referer": ok_referer, "Sec-Fetch-Site": "same-origin"},
            )
            assert ok_ref_res["status"] == 200

        # 3. /api/login and /api/logout blocked with 403 in local desktop mode
        login_res = daemon.uri_request(
            "POST",
            "pensieve://app/api/login",
            headers={"content-type": "application/json"},
            body={"password": "any"},
        )
        assert login_res["status"] == 403
        assert login_res["json"] == {"detail": "本地工作区无需登录或退出"}

        logout_res = daemon.uri_request("POST", "pensieve://app/api/logout")
        assert logout_res["status"] == 403
        assert logout_res["json"] == {"detail": "本地工作区无需登录或退出"}

        # 4. Ensure diary + UTF-16 ZWJ emoji spans (`👨‍👩‍👧‍👦` = 11 UTF-16 code units)
        ensured = daemon.uri_request(
            "POST",
            "pensieve://app/api/diaries/ensure",
            headers={"content-type": "application/json"},
            body={"diary_date": "2026-12-30"},
        )
        assert ensured["status"] in (200, 201)
        diary_id = ensured["json"]["id"]
        assert ensured["json"]["draft"]["draft_version"] == 1

        zwj_emoji = "👨‍👩‍👧‍👦"
        assert len(zwj_emoji.encode("utf-16-le")) // 2 == 11
        draft_body = f"家人团聚{zwj_emoji}温暖"
        # "家人团聚" = 4 UTF-16 units -> emoji occupies [4, 15)
        draft_ok = daemon.uri_request(
            "PUT",
            f"pensieve://app/api/diaries/{diary_id}/draft",
            headers={"content-type": "application/json"},
            body={
                "body": draft_body,
                "expected_version": 1,
                "accepted_spans": [
                    {
                        "start": 4,
                        "end": 15,
                        "text": zwj_emoji,
                        "suggestion_id": "zwj-span-1",
                    }
                ],
            },
        )
        assert draft_ok["status"] == 200, draft_ok
        assert draft_ok["json"]["draft_version"] == 2
        assert draft_ok["json"]["body"] == draft_body

        # Splitting inside high/low surrogate at UTF-16 index 5 MUST be rejected with 422
        draft_split_err = daemon.uri_request(
            "PUT",
            f"pensieve://app/api/diaries/{diary_id}/draft",
            headers={"content-type": "application/json"},
            body={
                "body": draft_body,
                "expected_version": 2,
                "accepted_spans": [
                    {
                        "start": 4,
                        "end": 5,
                        "text": "x",
                        "suggestion_id": "bad-surrogate",
                    }
                ],
            },
        )
        assert draft_split_err["status"] == 422

        # 5. POST /api/thinking/stream (PENSIEVE_THINKING_MOCK=1) SSE frames + headers
        sse = daemon.uri_request(
            "POST",
            "pensieve://app/api/thinking/stream",
            headers={
                "Origin": "pensieve://app",
                "content-type": "application/json",
                "accept": "text/event-stream",
                "accept-encoding": "gzip",
            },
            body={
                "diary_id": diary_id,
                "body": "我今天在权衡是否把桌面端彻底迁移到 Tauri v2 单进程架构，因为进程内零端口通信更安全，但需要兼容旧版数据。",
                "cursor_offset": 20,
                "pause_ms": 1200,
                "trigger_kind": "pause",
            },
        )
        assert sse["status"] == 200, sse
        assert "text/event-stream" in sse["headers"]["content-type"]
        assert sse["headers"]["cache-control"] == "no-cache"
        assert sse["headers"]["content-security-policy"] == EXPECTED_STRICT_CSP
        assert "content-encoding" not in sse["headers"]
        sse_text = sse["body_utf8"] or ""
        assert "event: gate" in sse_text
        assert "event: checkpoint" in sse_text
        assert "event: done" in sse_text


def test_static_frontend_dist_spa_fallback_traversal_and_unknown_api_404(
    desktop_binary: Path,
    tmp_path: Path,
) -> None:
    # Build a copy of frontend/dist plus an escaping symlink to test both real Vite dist & symlink defense
    real_dist = REPO_ROOT / "frontend" / "dist"
    assert (real_dist / "index.html").is_file()

    custom_dist = tmp_path / "dist-with-symlink"
    custom_dist.mkdir(parents=True)
    (custom_dist / "index.html").write_bytes((real_dist / "index.html").read_bytes())
    (custom_dist / "favicon.svg").write_bytes((real_dist / "favicon.svg").read_bytes())
    if os.name != "nt":
        os.symlink(REPO_ROOT / "Cargo.toml", custom_dist / "escape-cargo.toml")

    user_data = tmp_path / "userdata-static"
    with running_headless_desktop(
        desktop_binary,
        user_data,
        frontend_dist=custom_dist,
    ) as daemon:
        # 1. Root index.html
        root_res = daemon.uri_request("GET", "pensieve://app/")
        assert root_res["status"] == 200
        assert "text/html" in root_res["headers"]["content-type"]
        assert "<!doctype html>" in (root_res["body_utf8"] or "").lower()
        assert root_res["headers"]["content-security-policy"] == EXPECTED_STRICT_CSP

        # 2. Static SVG MIME
        svg_res = daemon.uri_request("GET", "pensieve://app/favicon.svg")
        assert svg_res["status"] == 200
        assert svg_res["headers"]["content-type"] == "image/svg+xml"
        assert "<svg" in (svg_res["body_utf8"] or "")

        # 3. SPA deep-link fallback `/write?date=2026-12-30` -> 200 index.html
        spa_res = daemon.uri_request("GET", "pensieve://app/write?date=2026-12-30")
        assert spa_res["status"] == 200
        assert "text/html" in spa_res["headers"]["content-type"]
        assert spa_res["body_utf8"] == root_res["body_utf8"]

        # 4. Path traversal & symlink escape rejection
        traversal_urls = [
            "pensieve://app/../../Cargo.toml",
            "pensieve://app/%2e%2e/%2e%2e/Cargo.toml",
            "pensieve://app/assets/../../../Cargo.toml",
            "pensieve://app/foo\\..\\Cargo.toml",
        ]
        if os.name != "nt":
            traversal_urls.append("pensieve://app/escape-cargo.toml")

        for bad_url in traversal_urls:
            bad_res = daemon.uri_request("GET", bad_url)
            assert bad_res["status"] == 403, f"Expected 403 for {bad_url}, got {bad_res}"
            assert "[workspace]" not in (bad_res["body_utf8"] or "")

        # 5. Unknown `/api/nonexistent` returns 404 JSON (never SPA HTML!)
        unknown_api = daemon.uri_request("GET", "pensieve://app/api/nonexistent")
        assert unknown_api["status"] == 404
        assert "application/json" in unknown_api["headers"]["content-type"]
        assert isinstance(unknown_api["json"], dict)
        assert "detail" in unknown_api["json"]


def test_concurrent_external_agent_tcp_physical_isolation_and_shutdown_cleanup(
    desktop_binary: Path,
    tmp_path: Path,
) -> None:
    user_data = tmp_path / "userdata-agent-isolation"
    endpoint_file = user_data / "local" / "agent-endpoint.json"
    db_file = user_data / "local" / "pensieve.db"

    with running_headless_desktop(desktop_binary, user_data) as daemon:
        assert endpoint_file.is_file()
        if os.name != "nt":
            assert (endpoint_file.stat().st_mode & 0o777) == 0o600
            assert ((user_data / "local").stat().st_mode & 0o777) == 0o700

        endpoint_meta = json.loads(endpoint_file.read_text(encoding="utf-8"))
        assert endpoint_meta["host"] == "127.0.0.1"
        assert endpoint_meta["port"] == daemon.agent_port
        assert endpoint_meta["pid"] == daemon.proc.pid
        assert endpoint_meta["mode"] == "desktop"
        assert len(endpoint_meta["manifest_version"]) == 16

        # Mint a psv_ Bearer token via internal pensieve://app/api/agent-tokens
        minted = daemon.uri_request(
            "POST",
            "pensieve://app/api/agent-tokens",
            headers={"content-type": "application/json"},
            body={"label": "phase4-agent-e2e", "scopes": ["read", "write", "ai"]},
        )
        assert minted["status"] == 201, minted
        raw_token = minted["json"]["raw_token"]
        assert raw_token.startswith("psv_")

        # Calling /api/agent/v1/context via pensieve://app WITHOUT Bearer must return 401
        # (proving internal desktop session cookie is stripped on /api/agent/v1/*!)
        no_bearer = daemon.uri_request("GET", "pensieve://app/api/agent/v1/context")
        assert no_bearer["status"] == 401

        with httpx.Client(
            base_url=f"http://127.0.0.1:{daemon.agent_port}",
            timeout=5.0,
            trust_env=False,
        ) as tcp_client:
            # 1. Valid Bearer token against /api/agent/v1/context -> 200
            ctx_resp = tcp_client.get(
                "/api/agent/v1/context",
                headers={"Authorization": f"Bearer {raw_token}"},
            )
            assert ctx_resp.status_code == 200
            assert ctx_resp.json()["ok"] is True

            # 2. Physical 404 isolation on internal management/data routes (even with valid Bearer!)
            auth_headers = {"Authorization": f"Bearer {raw_token}"}
            for forbidden_internal in (
                "/api/backup",
                "/api/agent-tokens",
                "/api/diaries/today",
                "/api/me",
            ):
                r = tcp_client.get(forbidden_internal, headers=auth_headers)
                assert r.status_code == 404, f"Expected physical 404 on {forbidden_internal}, got {r.status_code}"

            r_post = tcp_client.post(
                "/api/agent-tokens",
                headers=auth_headers,
                json={"label": "escalation"},
            )
            assert r_post.status_code == 404

        with sqlite3.connect(db_file) as conn:
            assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1

    # After clean "shutdown": agent-endpoint.json MUST be removed and desktop session deleted!
    assert not endpoint_file.exists(), "agent-endpoint.json must be deleted on clean shutdown"
    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0


def test_keychain_secret_isolation_decision_non_leakage_and_legacy_electron_upgrade(
    desktop_binary: Path,
    tmp_path: Path,
) -> None:
    # Part A: Keychain secret isolation + :30001 non-leakage
    user_data = tmp_path / "userdata-keychain"
    vault_file = tmp_path / "isolated-mock-vault.json"
    primary_secret = "test-primary-token-778899"
    deep_secret = "test-deep-token-112233"

    seen_requests: list[tuple[str, str | None]] = []

    class MockLlmHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            auth = self.headers.get("Authorization")
            seen_requests.append((self.path, auth))
            if self.path.endswith("/chat/completions"):
                payload = json.dumps(
                    {"choices": [{"message": {"role": "assistant", "content": "OK"}}]}
                ).encode("utf-8")
            elif self.path == "/v1/decisions":
                payload = json.dumps({"answers": {"ok": "yes"}}).encode("utf-8")
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    llm_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockLlmHandler)
    llm_port = llm_server.server_address[1]
    llm_thread = threading.Thread(target=llm_server.serve_forever, daemon=True)
    llm_thread.start()

    try:
        with running_headless_desktop(
            desktop_binary,
            user_data,
            vault_file=vault_file,
        ) as daemon:
            save_res = daemon.rpc(
                {
                    "cmd": "save_model_config",
                    "baseUrl": f"http://127.0.0.1:{llm_port}/primary/v1/",
                    "model": "Qwen/Qwen4-35B-A3B",
                    "apiKey": primary_secret,
                    "decisionBaseUrl": f"http://127.0.0.1:{llm_port}/v1",
                    "decisionModel": "Qwen/Qwen3-0.6B",
                    "deepBaseUrl": f"http://127.0.0.1:{llm_port}/deep/v1",
                    "deepModel": "gpt-4.1",
                    "deepApiKey": deep_secret,
                }
            )
            assert save_res["ok"] is True, save_res

            model_cfg_file = user_data / "model-config.json"
            assert model_cfg_file.is_file()
            if os.name != "nt":
                assert (model_cfg_file.stat().st_mode & 0o777) == 0o600

            disk_text = model_cfg_file.read_text(encoding="utf-8")
            assert primary_secret not in disk_text
            assert deep_secret not in disk_text
            disk_json = json.loads(disk_text)
            assert disk_json["schema"] == "pensieve-model-config/2"
            assert disk_json["hasApiKey"] is True
            assert disk_json["hasDecisionApiKey"] is False
            assert disk_json["hasDeepApiKey"] is True
            assert "apiKey" not in disk_json and "encryptedKey" not in disk_json

            # Public view returned to UI must contain ZERO secret substrings
            pub_view = daemon.rpc({"cmd": "get_model_config"})
            pub_raw = json.dumps(pub_view, ensure_ascii=False)
            assert primary_secret not in pub_raw
            assert deep_secret not in pub_raw
            assert pub_view["hasApiKey"] is True
            assert pub_view["needs_key_rebind"] is False

            # Full database backup via pensieve://app/api/backup must contain ZERO secret substrings
            backup_res = daemon.uri_request("GET", "pensieve://app/api/backup")
            assert backup_res["status"] == 200
            backup_text = backup_res["body_utf8"] or ""
            assert primary_secret not in backup_text
            assert deep_secret not in backup_text

            # Changing baseUrl without entering a new apiKey MUST be rejected
            change_url_attempt = daemon.rpc(
                {
                    "cmd": "save_model_config",
                    "baseUrl": "https://attacker.example/v1",
                    "model": "Qwen/Qwen4-35B-A3B",
                }
            )
            assert change_url_attempt["ok"] is False
            assert "重新输入密钥" in change_url_attempt["error"]

            # Live connection probe: verify :30001 /v1/decisions receives NO Authorization header!
            probe_res = daemon.rpc(
                {
                    "cmd": "test_model_config",
                    "baseUrl": f"http://127.0.0.1:{llm_port}/primary/v1",
                    "model": "Qwen/Qwen4-35B-A3B",
                    "decisionBaseUrl": f"http://127.0.0.1:{llm_port}",
                    "decisionModel": "Qwen/Qwen3-0.6B",
                    "deepBaseUrl": f"http://127.0.0.1:{llm_port}/deep/v1",
                    "deepModel": "gpt-4.1",
                }
            )
            assert probe_res["ok"] is True, probe_res
            by_path = dict(seen_requests)
            assert by_path["/primary/v1/chat/completions"] == f"Bearer {primary_secret}"
            assert by_path["/v1/decisions"] is None, "Primary key must NEVER leak to :30001!"
            assert by_path["/deep/v1/chat/completions"] == f"Bearer {deep_secret}"
    finally:
        llm_server.shutdown()
        llm_server.server_close()

    # Part B: Legacy Electron `safeStorage` smooth upgrade with pre-existing SQLite local/pensieve.db
    legacy_user_data = tmp_path / "userdata-legacy-electron"
    legacy_vault = tmp_path / "legacy-vault.json"

    # 1. Seed a real pre-existing SQLite diary in <legacy_user_data>/local/pensieve.db
    with running_headless_desktop(
        desktop_binary,
        legacy_user_data,
        vault_file=legacy_vault,
    ) as seed_daemon:
        ensured = seed_daemon.uri_request(
            "POST",
            "pensieve://app/api/diaries/ensure",
            headers={"content-type": "application/json"},
            body={"diary_date": "2026-12-24"},
        )
        diary_id = ensured["json"]["id"]
        saved = seed_daemon.uri_request(
            "PUT",
            f"pensieve://app/api/diaries/{diary_id}/draft",
            headers={"content-type": "application/json"},
            body={
                "body": "Electron 旧版本地日记数据平滑保留",
                "expected_version": 1,
                "accepted_spans": [],
            },
        )
        assert saved["status"] == 200

    # 2. Pre-seed legacy Electron safeStorage model-config.json
    (legacy_user_data / "model-config.json").write_text(
        json.dumps(
            {
                "baseUrl": "http://127.0.0.1:30000/v1",
                "model": "Qwen/Qwen4-35B-A3B",
                "encryptedKey": "dGVzdA==",
            }
        ),
        encoding="utf-8",
    )

    # 3. Boot Tauri v2 headless daemon over legacy userData
    with running_headless_desktop(
        desktop_binary,
        legacy_user_data,
        vault_file=legacy_vault,
    ) as upgraded_daemon:
        legacy_info = upgraded_daemon.rpc({"cmd": "inspect_legacy"})
        assert legacy_info["ok"] is True
        assert legacy_info["hasExistingDb"] is True
        assert legacy_info["legacyModelConfig"] is True
        assert legacy_info["needs_key_rebind"] is True
        assert legacy_info["baseUrl"] == "http://127.0.0.1:30000/v1"
        assert legacy_info["model"] == "Qwen/Qwen4-35B-A3B"

        model_view = upgraded_daemon.rpc({"cmd": "get_model_config"})
        assert model_view["ok"] is True
        assert model_view["needs_key_rebind"] is True
        assert model_view["baseUrl"] == "http://127.0.0.1:30000/v1"
        assert model_view["model"] == "Qwen/Qwen4-35B-A3B"
        assert model_view["hasApiKey"] is False

        # Existing SQLite diary is 100% preserved in place and readable immediately!
        restored_diary = upgraded_daemon.uri_request(
            "POST",
            "pensieve://app/api/diaries/ensure",
            headers={"content-type": "application/json"},
            body={"diary_date": "2026-12-24"},
        )
        assert restored_diary["status"] in (200, 201)
        assert restored_diary["json"]["created"] is False
        assert restored_diary["json"]["draft"]["body"] == "Electron 旧版本地日记数据平滑保留"


def test_ed25519_signed_update_manifest_and_cloudflare_mirror_verification(
    desktop_binary: Path,
    tmp_path: Path,
) -> None:
    pem_path = REPO_ROOT / "crates" / "pensieve-desktop" / "assets" / "hot-update-public.pem"
    expected_embedded_key_id = _compute_pem_key_id(pem_path.read_text(encoding="utf-8"))

    kp = _generate_node_ed25519_keypair()
    test_key_id = kp["keyId"]
    test_pub_pem = kp["publicKeyPem"]
    test_priv_pem = kp["privateKeyPem"]
    assert _compute_pem_key_id(test_pub_pem) == test_key_id

    unsigned_manifest = {
        "schema": "pensieve-hot-update/1",
        "version": "0.2.15",
        "tagName": "v0.2.15",
        "shellAbi": 1,
        "minShellVersion": "0.2.14",
        "publishedAt": "2026-12-30T12:00:00Z",
        "bundles": {
            "universal": {
                "assetName": "Pensieve-HotUpdate-0.2.15-universal.tar.gz",
                "sha256": "e" * 64,
                "size": 262144,
                "components": ["frontend", "agent-runtime", "seed"],
                "minBackendVersion": "0.2.14",
            }
        },
    }
    signed_manifest = _sign_manifest_ed25519(unsigned_manifest, test_priv_pem)

    user_data = tmp_path / "userdata-updater"
    with running_headless_desktop(desktop_binary, user_data) as daemon:
        # 1. Verify embedded public key ID matches crates/pensieve-desktop/assets/hot-update-public.pem byte-for-byte
        assert daemon.handshake["embedded_update_key_id"] == expected_embedded_key_id

        # 2. Valid Ed25519 signed manifest is accepted
        ok_verify = daemon.rpc(
            {
                "cmd": "verify_update_manifest",
                "manifest": signed_manifest,
                "current_version": "0.2.14",
                "public_key_pem": test_pub_pem,
                "trust_env_only": True,
            }
        )
        assert ok_verify["valid"] is True, ok_verify
        assert ok_verify["key_id"] == test_key_id
        assert ok_verify["embedded_key_id"] == expected_embedded_key_id

        # 3. Tamper 1 byte of version -> rejected
        tampered_version = json.loads(json.dumps(signed_manifest))
        tampered_version["version"] = "0.2.16"
        res_ver = daemon.rpc(
            {
                "cmd": "verify_update_manifest",
                "manifest": tampered_version,
                "current_version": "0.2.14",
                "public_key_pem": test_pub_pem,
                "trust_env_only": True,
            }
        )
        assert res_ver["valid"] is False
        assert res_ver["reason"] == "signature-mismatch"

        # 4. Tamper 1 byte of sha256 -> rejected
        tampered_sha = json.loads(json.dumps(signed_manifest))
        tampered_sha["bundles"]["universal"]["sha256"] = "f" + ("e" * 63)
        res_sha = daemon.rpc(
            {
                "cmd": "verify_update_manifest",
                "manifest": tampered_sha,
                "current_version": "0.2.14",
                "public_key_pem": test_pub_pem,
                "trust_env_only": True,
            }
        )
        assert res_sha["valid"] is False
        assert res_sha["reason"] == "signature-mismatch"

        # 5. Tamper 1 byte of signature -> rejected
        raw_sig = bytearray(base64.b64decode(signed_manifest["signature"]))
        raw_sig[0] ^= 0x01
        tampered_sig = {
            **signed_manifest,
            "signature": base64.b64encode(bytes(raw_sig)).decode("ascii"),
        }
        res_sig = daemon.rpc(
            {
                "cmd": "verify_update_manifest",
                "manifest": tampered_sig,
                "current_version": "0.2.14",
                "public_key_pem": test_pub_pem,
                "trust_env_only": True,
            }
        )
        assert res_sig["valid"] is False
        assert res_sig["reason"] == "signature-mismatch"

        # 6. Downgrade rejection (`0.2.13` vs `0.2.14`)
        downgrade_unsigned = {**unsigned_manifest, "version": "0.2.13", "tagName": "v0.2.13"}
        downgrade_signed = _sign_manifest_ed25519(downgrade_unsigned, test_priv_pem)
        res_downgrade = daemon.rpc(
            {
                "cmd": "verify_update_manifest",
                "manifest": downgrade_signed,
                "current_version": "0.2.14",
                "public_key_pem": test_pub_pem,
                "trust_env_only": True,
            }
        )
        assert res_downgrade["valid"] is False
        assert res_downgrade["reason"] == "downgrade-or-same-version-rejected"

        # 7. HTTPS Cloudflare mirror `pensieve-download-manifest/1` check + live local loopback HTTP mirror
        https_mirror = "https://downloads.pensieve.example"
        https_manifest = {
            "schema": "pensieve-download-manifest/1",
            "product": "Pensieve",
            "version": "0.2.15",
            "tag": "v0.2.15",
            "notes": "Tauri v2 single-process release",
            "platforms": {
                "mac-arm64": {
                    "filename": "Pensieve-0.2.15-arm64.dmg",
                    "url": f"{https_mirror}/releases/v0.2.15/Pensieve-0.2.15-arm64.dmg",
                }
            },
        }
        check_https = daemon.rpc(
            {
                "cmd": "check_updates",
                "current_version": "0.2.14",
                "shell_version": "0.2.14",
                "platform": "darwin",
                "arch": "arm64",
                "mirror_base_url": https_mirror,
                "public_key_pem": test_pub_pem,
                "mock_http": {
                    f"{https_mirror}/latest.json": {"status": 200, "body": https_manifest},
                    f"{https_mirror}/releases/v0.2.15/pensieve-hot-update.json": {
                        "status": 200,
                        "body": signed_manifest,
                    },
                },
            }
        )
        assert check_https["ok"] is True, check_https
        assert check_https["result"]["status"] == "available"
        assert check_https["result"]["source"] == "mirror"
        assert check_https["result"]["latestVersion"] == "0.2.15"
        assert check_https["result"]["updateMode"] == "hot"
        assert (
            check_https["result"]["hotUpdate"]["bundle"]["assetName"]
            == "Pensieve-HotUpdate-0.2.15-universal.tar.gz"
        )

        # Live local HTTP mirror socket check (with allow_loopback_http=True)
        class LocalMirrorHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                port = self.server.server_address[1]
                base = f"http://127.0.0.1:{port}"
                if self.path == "/latest.json":
                    body = json.dumps(
                        {
                            "schema": "pensieve-download-manifest/1",
                            "version": "0.2.15",
                            "tag": "v0.2.15",
                            "platforms": {
                                "mac-arm64": {
                                    "filename": "Pensieve-0.2.15-arm64.dmg",
                                    "url": f"{base}/releases/v0.2.15/Pensieve-0.2.15-arm64.dmg",
                                }
                            },
                        }
                    ).encode("utf-8")
                elif self.path == "/releases/v0.2.15/pensieve-hot-update.json":
                    body = json.dumps(signed_manifest).encode("utf-8")
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        mirror_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), LocalMirrorHandler)
        m_port = mirror_srv.server_address[1]
        threading.Thread(target=mirror_srv.serve_forever, daemon=True).start()
        try:
            live_check = daemon.rpc(
                {
                    "cmd": "check_updates",
                    "current_version": "0.2.14",
                    "shell_version": "0.2.14",
                    "platform": "darwin",
                    "arch": "arm64",
                    "mirror_base_url": f"http://127.0.0.1:{m_port}",
                    "allow_loopback_http": True,
                    "public_key_pem": test_pub_pem,
                }
            )
            assert live_check["ok"] is True, live_check
            assert live_check["result"]["status"] == "available"
            assert live_check["result"]["source"] == "mirror"
            assert live_check["result"]["updateMode"] == "hot"
        finally:
            mirror_srv.shutdown()
            mirror_srv.server_close()

        # 8. PENSIEVE_OFFLINE=1 offline bypass makes zero network calls
        offline_check = daemon.rpc(
            {
                "cmd": "check_updates",
                "current_version": "0.2.14",
                "offline": True,
                "mirror_base_url": "https://unreachable.invalid",
                "api_url": "https://unreachable.invalid/releases/latest",
            }
        )
        assert offline_check["ok"] is True
        assert offline_check["result"]["status"] == "offline"

    # 9. Verify tauri.conf.json plugins.updater.pubkey decodes byte-for-byte to hot-update-public.pem
    tauri_conf = json.loads(
        (REPO_ROOT / "crates" / "pensieve-desktop" / "tauri.conf.json").read_text(encoding="utf-8")
    )
    minisign_lines = [
        ln.strip()
        for ln in base64.b64decode(tauri_conf["plugins"]["updater"]["pubkey"])
        .decode("utf-8")
        .splitlines()
        if ln.strip()
    ]
    assert len(minisign_lines) == 2
    minisign_payload = base64.b64decode(minisign_lines[1])
    assert len(minisign_payload) == 42
    assert minisign_payload[:2] == b"Ed"
    assert minisign_payload[2:10] == b"\x00" * 8
    pem_b64 = "".join(
        ln.strip()
        for ln in pem_path.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("-----")
    )
    spki_der = base64.b64decode(pem_b64)
    assert minisign_payload[10:42] == spki_der[12:44]


def test_live_thinking_runtime_hot_reload_and_clear_scrubs_in_memory_credentials(
    desktop_binary: Path,
    tmp_path: Path,
) -> None:
    user_data = tmp_path / "userdata-live-thinking-scrub"
    vault_file = tmp_path / "vault-live-thinking.json"
    key_v1 = "test-live-v1-998877"
    key_v2 = "test-live-v2-665544"
    observed_auth_headers: list[tuple[str, str | None]] = []

    class LiveSseLlmHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            observed_auth_headers.append((self.path, self.headers.get("Authorization")))
            if self.path.endswith("/v1/decisions"):
                payload = json.dumps(
                    {
                        "answers": {
                            "should_update": "yes",
                            "complexity": "2",
                            "topology": "linear",
                            "thinking_move": "clarify",
                            "need_rag": "no",
                        }
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            op_line = json.dumps(
                {
                    "op": "upsert_node",
                    "id": "live_n1",
                    "kind": "issue",
                    "tag": "热更新生效",
                    "label": "保存密钥后立即切换实时模型客户端",
                },
                ensure_ascii=False,
            )
            chunk = json.dumps(
                {"choices": [{"delta": {"content": op_line + "\n"}}]},
                ensure_ascii=False,
            )
            sse_bytes = f"data: {chunk}\n\ndata: [DONE]\n\n".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse_bytes)))
            self.end_headers()
            self.wfile.write(sse_bytes)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), LiveSseLlmHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    try:
        with running_headless_desktop(
            desktop_binary,
            user_data,
            vault_file=vault_file,
            extra_env={"PENSIEVE_THINKING_MOCK": "0"},
        ) as daemon:
            # 1. Initially unconfigured -> mock mode
            caps_init = daemon.uri_request("GET", "pensieve://app/api/thinking/capabilities")
            assert caps_init["status"] == 200
            assert caps_init["json"]["mock_mode"] is True
            assert caps_init["json"]["runtime_mode"] == "mock"

            # 2. Save model config -> ThinkingRuntime updates in-place immediately (no restart!)
            saved_1 = daemon.rpc(
                {
                    "cmd": "save_model_config",
                    "baseUrl": f"http://127.0.0.1:{port}/v1",
                    "model": "Qwen/Qwen4-35B-A3B",
                    "apiKey": key_v1,
                    "decisionBaseUrl": f"http://127.0.0.1:{port}",
                    "decisionModel": "Qwen/Qwen3-0.6B",
                }
            )
            assert saved_1["ok"] is True, saved_1

            caps_live = daemon.uri_request("GET", "pensieve://app/api/thinking/capabilities")
            assert caps_live["status"] == 200
            assert caps_live["json"]["mock_mode"] is False
            assert caps_live["json"]["runtime_mode"] == "local_sglang"
            assert caps_live["json"]["gate_mode"] == "sglang_decisions"

            ensured = daemon.uri_request(
                "POST",
                "pensieve://app/api/diaries/ensure",
                headers={"content-type": "application/json"},
                body={"diary_date": "2026-12-31"},
            )
            diary_id = ensured["json"]["id"]

            stream_1 = daemon.uri_request(
                "POST",
                "pensieve://app/api/thinking/stream",
                headers={"content-type": "application/json"},
                body={
                    "diary_id": diary_id,
                    "body": "第一轮测试保存模型密钥后无需重启即可立即生效并发起实时推理请求。",
                    "seq": 1,
                },
            )
            assert stream_1["status"] == 200
            assert "热更新生效" in (stream_1["body_utf8"] or "")
            assert ("/v1/chat/completions", f"Bearer {key_v1}") in observed_auth_headers
            assert ("/v1/decisions", None) in observed_auth_headers

            # 3. Rotate key in-place via save_model_config -> immediately transmits key_v2
            observed_auth_headers.clear()
            saved_2 = daemon.rpc(
                {
                    "cmd": "save_model_config",
                    "baseUrl": f"http://127.0.0.1:{port}/v1",
                    "model": "Qwen/Qwen4-35B-A3B",
                    "apiKey": key_v2,
                }
            )
            assert saved_2["ok"] is True, saved_2
            stream_2 = daemon.uri_request(
                "POST",
                "pensieve://app/api/thinking/stream",
                headers={"content-type": "application/json"},
                body={
                    "diary_id": diary_id,
                    "body": "第二轮测试轮换密钥后立即使用新密钥且旧决策网关客户端已被清理。",
                    "seq": 2,
                },
            )
            assert stream_2["status"] == 200
            assert ("/v1/chat/completions", f"Bearer {key_v2}") in observed_auth_headers
            assert all(auth != f"Bearer {key_v1}" for _, auth in observed_auth_headers)

            # 4. clear_model_config MUST immediately scrub ThinkingRuntime in memory!
            observed_auth_headers.clear()
            cleared = daemon.rpc({"cmd": "clear_model_config"})
            assert cleared["ok"] is True

            caps_after_clear = daemon.uri_request("GET", "pensieve://app/api/thinking/capabilities")
            assert caps_after_clear["status"] == 200
            assert caps_after_clear["json"]["mock_mode"] is True
            assert caps_after_clear["json"]["runtime_mode"] == "mock"
            assert caps_after_clear["json"]["deep_api_configured"] is False

            stream_after_clear = daemon.uri_request(
                "POST",
                "pensieve://app/api/thinking/stream",
                headers={"content-type": "application/json"},
                body={
                    "diary_id": diary_id,
                    "body": "清除模型密钥后内存中的客户端必须立即归零，绝不向旧地址继续发送已删除密钥。",
                    "seq": 3,
                },
            )
            assert stream_after_clear["status"] == 200
            assert observed_auth_headers == [], (
                f"Expected ZERO outbound requests after clear_model_config, saw {observed_auth_headers}"
            )

        # Also verify abrupt teardown (`send_shutdown=False`) joins stdout drainer cleanly without reentrant IO errors
        abrupt_client: HeadlessDesktopClient | None = None
        with running_headless_desktop(
            desktop_binary,
            tmp_path / "userdata-abrupt-teardown",
            send_shutdown=False,
        ) as daemon_abrupt:
            abrupt_client = daemon_abrupt
            ping = daemon_abrupt.uri_request("GET", "pensieve://localhost/api/health")
            assert ping["status"] == 200
        assert abrupt_client is not None
        assert not abrupt_client.drainer_thread.is_alive()
        assert abrupt_client.proc.poll() is not None
    finally:
        srv.shutdown()
        srv.server_close()
