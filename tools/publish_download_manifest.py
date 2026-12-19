"""Build public desktop download manifests and optionally sync release installers to Cloudflare R2."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import hmac
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any

MANIFEST_SCHEMA = "pensieve-download-manifest/1"
DEFAULT_REPO = "WhinoDo/pensieve"
DEFAULT_KEY_PREFIX = "releases"
CHUNK_BYTES = 1024 * 1024

SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

CONTENT_TYPES = {
    ".dmg": "application/x-apple-diskimage",
    ".zip": "application/zip",
    ".exe": "application/vnd.microsoft.portable-executable",
    ".json": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}


def normalize_version(raw: str) -> tuple[str, str]:
    cleaned = raw.strip()
    version = cleaned[1:] if cleaned.lower().startswith("v") else cleaned
    if not SEMVER_RE.match(version):
        raise ValueError(f"Invalid semantic version: {raw!r}")
    return version, f"v{version}"


def normalize_base_url(raw: str | None) -> str:
    value = (raw or "").strip().rstrip("/")
    if not value:
        return ""
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in {"https", "http"} or not parsed.netloc:
        raise ValueError(f"Invalid public base URL: {raw!r}")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Public base URL must not contain credentials, query, or fragment")
    return value


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def parse_sha256sums(text: str) -> dict[str, str]:
    digests: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            raise ValueError(f"Malformed SHA256SUMS line: {raw_line!r}")
        digest, name = parts[0].lower(), parts[1].lstrip("*").strip()
        if "/" in name or "\\" in name or not name:
            raise ValueError(f"Unsafe filename in SHA256SUMS: {name!r}")
        if not SHA256_HEX_RE.match(digest):
            raise ValueError(f"Invalid SHA-256 hex digest for {name!r}: {digest!r}")
        digests[name] = digest
    return digests


def resolve_asset_meta(
    filename: str,
    assets_dir: Path,
    recorded_digests: dict[str, str],
    *,
    verify_bytes: bool = True,
) -> dict[str, Any] | None:
    file_path = assets_dir / filename
    if not file_path.is_file():
        return None
    size_bytes = file_path.stat().st_size
    if size_bytes <= 0:
        raise ValueError(f"Installer artifact is empty: {file_path}")
    actual_digest = sha256_file(file_path) if verify_bytes or filename not in recorded_digests else recorded_digests[filename]
    expected_digest = recorded_digests.get(filename)
    if expected_digest and verify_bytes and actual_digest != expected_digest:
        raise ValueError(
            f"SHA-256 mismatch for {filename}: expected {expected_digest}, got {actual_digest}"
        )
    return {
        "filename": filename,
        "size_bytes": size_bytes,
        "sha256": expected_digest or actual_digest,
    }


def build_download_manifest(
    *,
    version: str,
    assets_dir: Path,
    repo: str = DEFAULT_REPO,
    public_base_url: str | None = None,
    key_prefix: str = DEFAULT_KEY_PREFIX,
    published_at: str | None = None,
    verify_bytes: bool = True,
) -> dict[str, Any]:
    ver, tag = normalize_version(version)
    base_url = normalize_base_url(public_base_url)
    prefix = key_prefix.strip("/")
    gh_download_base = f"https://github.com/{repo}/releases/download/{tag}"

    def make_urls(filename: str) -> tuple[str, str]:
        fallback = f"{gh_download_base}/{filename}"
        if not base_url:
            return fallback, fallback
        rel = f"{prefix}/{tag}/{filename}" if prefix else f"{tag}/{filename}"
        return f"{base_url}/{rel}", fallback

    sums_path = assets_dir / "SHA256SUMS.txt"
    recorded = parse_sha256sums(sums_path.read_text(encoding="utf-8")) if sums_path.is_file() else {}

    specs = [
        (
            "mac-arm64",
            "macOS (Apple Silicon · M1–M4)",
            "macos",
            "arm64",
            f"Pensieve-{ver}-arm64.dmg",
            f"Pensieve-{ver}-arm64.zip",
        ),
        (
            "mac-x64",
            "macOS (Intel 芯片)",
            "macos",
            "x64",
            f"Pensieve-{ver}-x64.dmg",
            f"Pensieve-{ver}-x64.zip",
        ),
        (
            "win-x64",
            "Windows 10 / 11 (64 位)",
            "windows",
            "x64",
            f"Pensieve-Setup-{ver}-x64.exe",
            None,
        ),
    ]

    platforms: dict[str, Any] = {}
    for key, label, os_name, arch, primary_name, zip_name in specs:
        primary = resolve_asset_meta(primary_name, assets_dir, recorded, verify_bytes=verify_bytes)
        if primary is None:
            raise FileNotFoundError(f"Missing required installer in {assets_dir}: {primary_name}")
        primary_url, fallback_url = make_urls(primary_name)
        entry: dict[str, Any] = {
            "label": label,
            "os": os_name,
            "arch": arch,
            "filename": primary["filename"],
            "size_bytes": primary["size_bytes"],
            "sha256": primary["sha256"],
            "url": primary_url,
            "fallback_url": fallback_url,
        }
        if zip_name:
            zip_meta = resolve_asset_meta(zip_name, assets_dir, recorded, verify_bytes=verify_bytes)
            if zip_meta is not None:
                zip_url, zip_fallback = make_urls(zip_name)
                entry.update(
                    {
                        "zip_filename": zip_meta["filename"],
                        "zip_size_bytes": zip_meta["size_bytes"],
                        "zip_sha256": zip_meta["sha256"],
                        "zip_url": zip_url,
                        "zip_fallback_url": zip_fallback,
                    }
                )
        platforms[key] = entry

    checksums_url, fallback_checksums_url = make_urls("SHA256SUMS.txt")
    timestamp = published_at or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    return {
        "schema": MANIFEST_SCHEMA,
        "product": "Pensieve",
        "version": ver,
        "tag": tag,
        "published_at": timestamp,
        "mirror_active": bool(base_url),
        "platforms": platforms,
        "checksums_url": checksums_url,
        "fallback_checksums_url": fallback_checksums_url,
        "release_page_url": f"https://github.com/{repo}/releases/tag/{tag}",
    }


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def sign_s3_put_headers(
    *,
    method: str,
    host: str,
    bucket: str,
    object_key: str,
    payload_sha256: str,
    content_length: int,
    content_type: str,
    cache_control: str,
    access_key_id: str,
    secret_access_key: str,
    region: str = "auto",
    now: dt.datetime | None = None,
) -> tuple[str, dict[str, str]]:
    if not SHA256_HEX_RE.match(payload_sha256):
        raise ValueError(f"Invalid payload SHA-256: {payload_sha256!r}")
    ts = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    amz_date = ts.strftime("%Y%m%dT%H%M%SZ")
    datestamp = ts.strftime("%Y%m%d")

    clean_key = object_key.lstrip("/")
    encoded_bucket = urllib.parse.quote(bucket, safe="-_.~")
    encoded_key = "/".join(urllib.parse.quote(part, safe="-_.~") for part in clean_key.split("/"))
    canonical_uri = f"/{encoded_bucket}/{encoded_key}"

    headers_to_sign = {
        "cache-control": cache_control,
        "content-length": str(content_length),
        "content-type": content_type,
        "host": host,
        "x-amz-content-sha256": payload_sha256,
        "x-amz-date": amz_date,
    }
    sorted_names = sorted(headers_to_sign)
    canonical_headers = "".join(f"{name}:{headers_to_sign[name]}\n" for name in sorted_names)
    signed_headers = ";".join(sorted_names)

    canonical_request = "\n".join(
        [
            method.upper(),
            canonical_uri,
            "",
            canonical_headers,
            signed_headers,
            payload_sha256,
        ]
    )
    credential_scope = f"{datestamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )

    k_date = _hmac_sha256(f"AWS4{secret_access_key}".encode("utf-8"), datestamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, "s3")
    k_signing = _hmac_sha256(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    authorization = (
        f"AWS4-HMAC-SHA256 Credential={access_key_id}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    request_headers = {
        "Authorization": authorization,
        "Cache-Control": cache_control,
        "Content-Length": str(content_length),
        "Content-Type": content_type,
        "Host": host,
        "x-amz-content-sha256": payload_sha256,
        "x-amz-date": amz_date,
    }
    return canonical_uri, request_headers


def infer_content_type(filename: str) -> str:
    lower = filename.lower()
    for suffix, mime in CONTENT_TYPES.items():
        if lower.endswith(suffix):
            return mime
    return "application/octet-stream"


def put_file_to_r2(
    *,
    endpoint_url: str,
    bucket: str,
    object_key: str,
    file_path: Path,
    payload_sha256: str,
    cache_control: str,
    access_key_id: str,
    secret_access_key: str,
    timeout: float = 120.0,
    max_attempts: int = 3,
    connection_factory: Any = None,
) -> None:
    parsed = urllib.parse.urlparse(endpoint_url)
    if parsed.scheme not in {"https", "http"} or not parsed.netloc:
        raise ValueError(f"Invalid R2 endpoint URL: {endpoint_url!r}")
    content_length = file_path.stat().st_size
    content_type = infer_content_type(file_path.name)

    for attempt in range(1, max_attempts + 1):
        uri, headers = sign_s3_put_headers(
            method="PUT",
            host=parsed.netloc,
            bucket=bucket,
            object_key=object_key,
            payload_sha256=payload_sha256,
            content_length=content_length,
            content_type=content_type,
            cache_control=cache_control,
            access_key_id=access_key_id,
            secret_access_key=secret_access_key,
        )
        if connection_factory is not None:
            conn = connection_factory(parsed.netloc, timeout=timeout)
        else:
            conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
            conn = conn_cls(parsed.netloc, timeout=timeout)
        try:
            conn.putrequest("PUT", uri, skip_host=True, skip_accept_encoding=True)
            for key, val in headers.items():
                conn.putheader(key, val)
            conn.endheaders()
            with file_path.open("rb") as stream:
                while True:
                    chunk = stream.read(CHUNK_BYTES)
                    if not chunk:
                        break
                    conn.send(chunk)
            resp = conn.getresponse()
            body = resp.read(4096)
            if 200 <= resp.status < 300:
                return
            detail = body.decode("utf-8", errors="replace").strip()
            if resp.status >= 500 and attempt < max_attempts:
                time.sleep(0.05 if connection_factory is not None else 2 * attempt)
                continue
            raise RuntimeError(f"R2 PUT {object_key} failed with HTTP {resp.status}: {detail[:240]}")
        except OSError:
            if attempt >= max_attempts:
                raise
            time.sleep(2 * attempt)
        finally:
            conn.close()


def collect_upload_plan(
    *,
    manifest: dict[str, Any],
    assets_dir: Path,
    manifest_path: Path,
    key_prefix: str = DEFAULT_KEY_PREFIX,
) -> list[dict[str, Any]]:
    tag = manifest["tag"]
    prefix = key_prefix.strip("/")
    rel_base = f"{prefix}/{tag}" if prefix else tag

    seen_files: set[str] = set()
    plan: list[dict[str, Any]] = []

    for entry in manifest["platforms"].values():
        for field_name, sha_field in (("filename", "sha256"), ("zip_filename", "zip_sha256")):
            fname = entry.get(field_name)
            if fname and fname not in seen_files:
                seen_files.add(fname)
                fpath = assets_dir / fname
                plan.append(
                    {
                        "key": f"{rel_base}/{fname}",
                        "path": fpath,
                        "sha256": entry[sha_field],
                        "size_bytes": fpath.stat().st_size,
                        "cache_control": "public, max-age=31536000, immutable",
                    }
                )

    sums_path = assets_dir / "SHA256SUMS.txt"
    if sums_path.is_file():
        plan.append(
            {
                "key": f"{rel_base}/SHA256SUMS.txt",
                "path": sums_path,
                "sha256": sha256_file(sums_path),
                "size_bytes": sums_path.stat().st_size,
                "cache_control": "public, max-age=31536000, immutable",
            }
        )

    manifest_sha = sha256_file(manifest_path)
    manifest_size = manifest_path.stat().st_size
    plan.append(
        {
            "key": f"{rel_base}/latest.json",
            "path": manifest_path,
            "sha256": manifest_sha,
            "size_bytes": manifest_size,
            "cache_control": "public, max-age=300, s-maxage=300",
        }
    )
    plan.append(
        {
            "key": "latest.json",
            "path": manifest_path,
            "sha256": manifest_sha,
            "size_bytes": manifest_size,
            "cache_control": "public, max-age=60, s-maxage=60",
        }
    )
    return plan


def resolve_r2_endpoint(account_id: str | None, endpoint_url: str | None) -> str:
    if endpoint_url and endpoint_url.strip():
        return endpoint_url.strip().rstrip("/")
    acct = (account_id or "").strip()
    if not acct:
        raise ValueError("Missing R2_ACCOUNT_ID (or --endpoint-url / R2_ENDPOINT_URL)")
    if not re.match(r"^[0-9a-fA-F]{16,64}$", acct):
        raise ValueError("R2_ACCOUNT_ID must be a valid Cloudflare hexadecimal account ID")
    return f"https://{acct.lower()}.r2.cloudflarestorage.com"


def execute_upload_plan(
    plan: list[dict[str, Any]],
    *,
    endpoint_url: str,
    bucket: str,
    access_key_id: str,
    secret_access_key: str,
    dry_run: bool = False,
) -> None:
    for item in plan:
        mb = item["size_bytes"] / (1024 * 1024)
        mode = "[dry-run]" if dry_run else "[upload]"
        print(f"{mode} s3://{bucket}/{item['key']} ({mb:.2f} MiB, sha256={item['sha256'][:12]}...)")
        if not dry_run:
            put_file_to_r2(
                endpoint_url=endpoint_url,
                bucket=bucket,
                object_key=item["key"],
                file_path=item["path"],
                payload_sha256=item["sha256"],
                cache_control=item["cache_control"],
                access_key_id=access_key_id,
                secret_access_key=secret_access_key,
            )


def cmd_build_manifest(args: argparse.Namespace) -> int:
    assets_dir = Path(args.assets_dir).resolve()
    manifest = build_download_manifest(
        version=args.version,
        assets_dir=assets_dir,
        repo=args.repo,
        public_base_url=args.public_base_url,
        key_prefix=args.key_prefix,
        published_at=args.published_at,
    )
    out_path = Path(args.out).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote download manifest for {manifest['tag']} -> {out_path}")
    return 0


def cmd_upload_r2(args: argparse.Namespace) -> int:
    assets_dir = Path(args.assets_dir).resolve()
    manifest = build_download_manifest(
        version=args.version,
        assets_dir=assets_dir,
        repo=args.repo,
        public_base_url=args.public_base_url,
        key_prefix=args.key_prefix,
        published_at=args.published_at,
    )
    manifest_out = Path(args.out).resolve()
    manifest_out.parent.mkdir(parents=True, exist_ok=True)
    manifest_out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    bucket = (args.bucket or "").strip()
    if not bucket:
        raise ValueError("Missing R2 bucket name (--bucket or R2_BUCKET_NAME)")

    plan = collect_upload_plan(
        manifest=manifest,
        assets_dir=assets_dir,
        manifest_path=manifest_out,
        key_prefix=args.key_prefix,
    )
    if args.dry_run:
        execute_upload_plan(
            plan,
            endpoint_url="https://dry-run.invalid",
            bucket=bucket,
            access_key_id="dry-run",
            secret_access_key="dry-run",
            dry_run=True,
        )
        return 0

    endpoint = resolve_r2_endpoint(args.account_id, args.endpoint_url)
    access_key = (args.access_key_id or "").strip()
    secret_key = (args.secret_access_key or "").strip()
    if not access_key or not secret_key:
        raise ValueError("Missing R2_ACCESS_KEY_ID or R2_SECRET_ACCESS_KEY")

    execute_upload_plan(
        plan,
        endpoint_url=endpoint,
        bucket=bucket,
        access_key_id=access_key,
        secret_access_key=secret_key,
        dry_run=False,
    )
    print(f"Synced {len(plan)} objects for {manifest['tag']} to R2 bucket {bucket!r}.")
    return 0


def cmd_sync_github_release(args: argparse.Namespace) -> int:
    ver, tag = normalize_version(args.tag)
    gh = shutil.which("gh")
    if not gh:
        raise RuntimeError("GitHub CLI ('gh') is required for sync-github-release")

    with tempfile.TemporaryDirectory(prefix=f"pensieve-r2-{ver}-") as tmp:
        tmp_dir = Path(tmp)
        patterns = [
            f"Pensieve-{ver}-arm64.dmg",
            f"Pensieve-{ver}-arm64.zip",
            f"Pensieve-{ver}-x64.dmg",
            f"Pensieve-{ver}-x64.zip",
            f"Pensieve-Setup-{ver}-x64.exe",
            "SHA256SUMS.txt",
        ]
        cmd = [gh, "release", "download", tag, "--repo", args.repo, "--dir", str(tmp_dir)]
        for pat in patterns:
            cmd.extend(["--pattern", pat])
        print(f"Downloading GitHub Release {tag} assets from {args.repo}...")
        subprocess.run(cmd, check=True)

        out_manifest = Path(args.out).resolve() if args.out else (tmp_dir / "pensieve-latest.json")
        upload_ns = argparse.Namespace(
            version=ver,
            assets_dir=str(tmp_dir),
            repo=args.repo,
            public_base_url=args.public_base_url,
            key_prefix=args.key_prefix,
            published_at=args.published_at,
            out=str(out_manifest),
            bucket=args.bucket,
            account_id=args.account_id,
            endpoint_url=args.endpoint_url,
            access_key_id=args.access_key_id,
            secret_access_key=args.secret_access_key,
            dry_run=args.dry_run,
        )
        return cmd_upload_r2(upload_ns)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common_manifest_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY") or DEFAULT_REPO)
        p.add_argument("--public-base-url", default=os.environ.get("R2_PUBLIC_BASE_URL", ""))
        p.add_argument("--key-prefix", default=os.environ.get("R2_KEY_PREFIX", DEFAULT_KEY_PREFIX))
        p.add_argument("--published-at", default=None)

    def add_r2_auth_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--bucket", default=os.environ.get("R2_BUCKET_NAME", ""))
        p.add_argument("--account-id", default=os.environ.get("R2_ACCOUNT_ID", ""))
        p.add_argument("--endpoint-url", default=os.environ.get("R2_ENDPOINT_URL", ""))
        p.add_argument("--access-key-id", default=os.environ.get("R2_ACCESS_KEY_ID", ""))
        p.add_argument("--secret-access-key", default=os.environ.get("R2_SECRET_ACCESS_KEY", ""))
        p.add_argument("--dry-run", action="store_true")

    p_build = sub.add_parser("build-manifest", help="Generate pensieve-latest.json from release installers")
    p_build.add_argument("--version", required=True)
    p_build.add_argument("--assets-dir", required=True)
    p_build.add_argument("--out", default="pensieve-latest.json")
    add_common_manifest_args(p_build)
    p_build.set_defaults(func=cmd_build_manifest)

    p_upload = sub.add_parser("upload-r2", help="Build manifest and upload installers + latest.json to Cloudflare R2")
    p_upload.add_argument("--version", required=True)
    p_upload.add_argument("--assets-dir", required=True)
    p_upload.add_argument("--out", default="pensieve-latest.json")
    add_common_manifest_args(p_upload)
    add_r2_auth_args(p_upload)
    p_upload.set_defaults(func=cmd_upload_r2)

    p_sync = sub.add_parser("sync-github-release", help="Download an existing GitHub Release tag and mirror it to R2")
    p_sync.add_argument("--tag", required=True, help="Release tag, e.g. v0.2.4")
    p_sync.add_argument("--out", default="", help="Optional local path to also save generated latest.json")
    add_common_manifest_args(p_sync)
    add_r2_auth_args(p_sync)
    p_sync.set_defaults(func=cmd_sync_github_release)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
