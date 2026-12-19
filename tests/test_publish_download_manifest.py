"""Tests for desktop download manifest generation and Cloudflare R2 S3 SigV4 upload."""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
from pathlib import Path

import pytest

from tools.publish_download_manifest import (
    MANIFEST_SCHEMA,
    build_download_manifest,
    collect_upload_plan,
    main,
    parse_sha256sums,
    put_file_to_r2,
    resolve_r2_endpoint,
    sign_s3_put_headers,
)


def _create_fake_release_dir(tmp_path: Path, version: str = "0.2.4") -> tuple[Path, dict[str, str]]:
    assets_dir = tmp_path / "release"
    assets_dir.mkdir()
    files = {
        f"Pensieve-{version}-arm64.dmg": b"fake-mac-arm64-dmg-payload",
        f"Pensieve-{version}-arm64.zip": b"fake-mac-arm64-zip-payload",
        f"Pensieve-{version}-x64.dmg": b"fake-mac-x64-dmg-payload",
        f"Pensieve-{version}-x64.zip": b"fake-mac-x64-zip-payload",
        f"Pensieve-Setup-{version}-x64.exe": b"fake-win-x64-exe-payload",
    }
    digests: dict[str, str] = {}
    sum_lines: list[str] = []
    for name, content in files.items():
        fpath = assets_dir / name
        fpath.write_bytes(content)
        digest = hashlib.sha256(content).hexdigest()
        digests[name] = digest
        sum_lines.append(f"{digest}  {name}")
    (assets_dir / "SHA256SUMS.txt").write_text("\n".join(sum_lines) + "\n", encoding="utf-8")
    return assets_dir, digests


def test_build_manifest_with_r2_mirror_and_github_fallback(tmp_path: Path) -> None:
    assets_dir, digests = _create_fake_release_dir(tmp_path, "0.2.4")
    manifest = build_download_manifest(
        version="v0.2.4",
        assets_dir=assets_dir,
        repo="WhinoDo/pensieve",
        public_base_url="https://downloads.example.com/",
        published_at="2026-12-18T02:53:30Z",
    )

    assert manifest["schema"] == MANIFEST_SCHEMA
    assert manifest["version"] == "0.2.4"
    assert manifest["tag"] == "v0.2.4"
    assert manifest["mirror_active"] is True
    assert manifest["checksums_url"] == "https://downloads.example.com/releases/v0.2.4/SHA256SUMS.txt"
    assert (
        manifest["fallback_checksums_url"]
        == "https://github.com/WhinoDo/pensieve/releases/download/v0.2.4/SHA256SUMS.txt"
    )

    mac_arm = manifest["platforms"]["mac-arm64"]
    assert mac_arm["url"] == "https://downloads.example.com/releases/v0.2.4/Pensieve-0.2.4-arm64.dmg"
    assert (
        mac_arm["fallback_url"]
        == "https://github.com/WhinoDo/pensieve/releases/download/v0.2.4/Pensieve-0.2.4-arm64.dmg"
    )
    assert mac_arm["sha256"] == digests["Pensieve-0.2.4-arm64.dmg"]
    assert mac_arm["zip_url"] == "https://downloads.example.com/releases/v0.2.4/Pensieve-0.2.4-arm64.zip"

    win = manifest["platforms"]["win-x64"]
    assert win["url"] == "https://downloads.example.com/releases/v0.2.4/Pensieve-Setup-0.2.4-x64.exe"
    assert win["sha256"] == digests["Pensieve-Setup-0.2.4-x64.exe"]


def test_build_manifest_without_mirror_uses_github_urls(tmp_path: Path) -> None:
    assets_dir, _ = _create_fake_release_dir(tmp_path, "0.2.4")
    manifest = build_download_manifest(
        version="0.2.4",
        assets_dir=assets_dir,
        repo="WhinoDo/pensieve",
        public_base_url="",
    )
    assert manifest["mirror_active"] is False
    win = manifest["platforms"]["win-x64"]
    assert win["url"] == win["fallback_url"]
    assert win["url"].startswith("https://github.com/WhinoDo/pensieve/releases/download/v0.2.4/")


def test_build_manifest_rejects_tampered_binary_digest(tmp_path: Path) -> None:
    assets_dir, _ = _create_fake_release_dir(tmp_path, "0.2.4")
    (assets_dir / "Pensieve-Setup-0.2.4-x64.exe").write_bytes(b"corrupted-payload")

    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        build_download_manifest(version="0.2.4", assets_dir=assets_dir)


def test_parse_sha256sums_rejects_path_traversal() -> None:
    bad_line = f"{'a' * 64}  ../secret.exe\n"
    with pytest.raises(ValueError, match="Unsafe filename"):
        parse_sha256sums(bad_line)


def test_sign_s3_put_headers_and_streaming_upload(tmp_path: Path) -> None:
    assets_dir, _ = _create_fake_release_dir(tmp_path, "0.2.4")
    out_json = tmp_path / "pensieve-latest.json"
    rc = main(
        [
            "build-manifest",
            "--version",
            "0.2.4",
            "--assets-dir",
            str(assets_dir),
            "--public-base-url",
            "https://downloads.example.com",
            "--out",
            str(out_json),
        ]
    )
    assert rc == 0
    manifest = json.loads(out_json.read_text(encoding="utf-8"))
    plan = collect_upload_plan(manifest=manifest, assets_dir=assets_dir, manifest_path=out_json)
    keys = [item["key"] for item in plan]
    assert "releases/v0.2.4/Pensieve-0.2.4-arm64.dmg" in keys
    assert "releases/v0.2.4/Pensieve-Setup-0.2.4-x64.exe" in keys
    assert "releases/v0.2.4/SHA256SUMS.txt" in keys
    assert "releases/v0.2.4/latest.json" in keys
    assert keys[-1] == "latest.json"

    fixed_now = dt.datetime(2026, 12, 18, 8, 0, 0, tzinfo=dt.timezone.utc)
    payload = out_json.read_bytes()
    payload_sha = hashlib.sha256(payload).hexdigest()
    uri, headers = sign_s3_put_headers(
        method="PUT",
        host="0123456789abcdef0123456789abcdef.r2.cloudflarestorage.com",
        bucket="pensieve-downloads",
        object_key="latest.json",
        payload_sha256=payload_sha,
        content_length=len(payload),
        content_type="application/json; charset=utf-8",
        cache_control="public, max-age=60, s-maxage=60",
        access_key_id="AKIAEXAMPLE",
        secret_access_key="secret-key-example",
        now=fixed_now,
    )
    assert uri == "/pensieve-downloads/latest.json"
    assert headers["x-amz-date"] == "20261218T080000Z"
    assert headers["Authorization"].startswith(
        "AWS4-HMAC-SHA256 Credential=AKIAEXAMPLE/20261218/auto/s3/aws4_request,"
    )

    calls: list[dict[str, object]] = []
    statuses = [503, 200]

    class FakeResponse:
        def __init__(self, status: int, body: bytes = b"") -> None:
            self.status = status
            self._buf = io.BytesIO(body)

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

    class FakeConnection:
        def __init__(self, host: str, timeout: float = 120.0) -> None:
            self.host = host
            self.timeout = timeout
            self.method = ""
            self.uri = ""
            self.headers: dict[str, str] = {}
            self.body = bytearray()
            self.closed = False

        def putrequest(self, method: str, uri: str, **_kwargs: object) -> None:
            self.method = method
            self.uri = uri

        def putheader(self, key: str, val: str) -> None:
            self.headers[key] = val

        def endheaders(self) -> None:
            return

        def send(self, chunk: bytes) -> None:
            self.body.extend(chunk)

        def getresponse(self) -> FakeResponse:
            status = statuses.pop(0)
            calls.append(
                {
                    "host": self.host,
                    "method": self.method,
                    "uri": self.uri,
                    "headers": dict(self.headers),
                    "body": bytes(self.body),
                    "status": status,
                }
            )
            return FakeResponse(status, b"transient" if status >= 500 else b"")

        def close(self) -> None:
            self.closed = True

    put_file_to_r2(
        endpoint_url="https://0123456789abcdef0123456789abcdef.r2.cloudflarestorage.com",
        bucket="pensieve-downloads",
        object_key="latest.json",
        file_path=out_json,
        payload_sha256=payload_sha,
        cache_control="public, max-age=60, s-maxage=60",
        access_key_id="AKIAEXAMPLE",
        secret_access_key="secret-key-example",
        connection_factory=FakeConnection,
    )

    assert len(calls) == 2
    last = calls[-1]
    assert last["method"] == "PUT"
    assert last["uri"] == "/pensieve-downloads/latest.json"
    assert last["body"] == payload
    headers_sent = last["headers"]
    assert isinstance(headers_sent, dict)
    assert headers_sent["x-amz-content-sha256"] == payload_sha
    assert "AWS4-HMAC-SHA256" in headers_sent["Authorization"]


def test_resolve_r2_endpoint_validates_account_id() -> None:
    assert (
        resolve_r2_endpoint("0123456789ABCDEF0123456789ABCDEF", None)
        == "https://0123456789abcdef0123456789abcdef.r2.cloudflarestorage.com"
    )
    with pytest.raises(ValueError, match="valid Cloudflare hexadecimal account ID"):
        resolve_r2_endpoint("not-an-account-id!", None)
