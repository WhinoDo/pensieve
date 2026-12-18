"""Build, sign, verify, and publish Pensieve desktop resource hot-update bundles."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
DESKTOP = ROOT / "clients" / "desktop"
HOT_UPDATE_JS = DESKTOP / "hot-update.js"
DEFAULT_PUBLIC_KEY_PATH = DESKTOP / "hot-update-public.pem"
DEFAULT_PRIVATE_KEY_PATH = ROOT / ".local" / "hot-update-private.pem"

ALL_COMPONENTS = ("frontend", "backend", "agent-runtime", "seed")
UNIVERSAL_COMPONENTS = ("frontend", "agent-runtime", "seed")
IGNORED_NAMES = {"__pycache__", ".DS_Store"}
IGNORED_SUFFIXES = {".pyc", ".pyo"}


def _clean_version(raw: str) -> str:
    cleaned = raw.strip().lstrip("vV")
    parts = cleaned.split("-", 1)[0].split("+")[0].split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        raise ValueError(f"Invalid semantic version: {raw!r}")
    return cleaned


def _desktop_package_meta() -> dict:
    return json.loads((DESKTOP / "package.json").read_text(encoding="utf-8"))


def _default_hot_update_policy(target_version: str) -> tuple[int, str]:
    pkg = _desktop_package_meta()
    policy = pkg.get("hotUpdate") if isinstance(pkg.get("hotUpdate"), dict) else {}
    shell_abi = int(policy.get("shellAbi", 1))
    min_shell = str(policy.get("minShellVersion") or pkg.get("version") or target_version)
    return shell_abi, _clean_version(min_shell)


def _find_node() -> str:
    node = shutil.which("node")
    if not node:
        raise RuntimeError("Node.js 22+ is required to sign and verify hot-update manifests.")
    return node


def _run_node_helper(script: str, payload: dict) -> dict:
    node = _find_node()
    proc = subprocess.run(
        [node, "-e", script],
        cwd=DESKTOP,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "Node helper failed").strip()
        raise RuntimeError(detail)
    return json.loads(proc.stdout)


def generate_keypair(
    private_key_path: Path = DEFAULT_PRIVATE_KEY_PATH,
    public_key_path: Path = DEFAULT_PUBLIC_KEY_PATH,
    *,
    force: bool = False,
) -> str:
    if private_key_path.exists() and not force:
        raise FileExistsError(
            f"Private key already exists at {private_key_path}. Pass --force only if you intend to rotate keys."
        )
    result = _run_node_helper(
        """
        const fs = require('node:fs');
        const { generateHotUpdateKeyPair } = require('./hot-update');
        const kp = generateHotUpdateKeyPair();
        process.stdout.write(JSON.stringify(kp));
        """,
        {},
    )
    private_key_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(private_key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(result["privateKeyPem"])
    if os.name != "nt":
        os.chmod(private_key_path, 0o600)

    public_key_path.parent.mkdir(parents=True, exist_ok=True)
    public_key_path.write_text(result["publicKeyPem"], encoding="utf-8")
    return str(result["keyId"])


def load_private_key_pem(private_key_path: Path | None = None, env: dict[str, str] | None = None) -> str:
    environ = os.environ if env is None else env
    raw_env = environ.get("PENSIEVE_HOT_UPDATE_PRIVATE_KEY", "").strip()
    if raw_env:
        if "BEGIN PRIVATE KEY" in raw_env:
            return raw_env + ("\n" if not raw_env.endswith("\n") else "")
        decoded = base64.b64decode(raw_env).decode("utf-8").strip()
        if "BEGIN PRIVATE KEY" in decoded:
            return decoded + "\n"
        raise ValueError("PENSIEVE_HOT_UPDATE_PRIVATE_KEY does not contain a valid PKCS#8 PEM key.")

    candidate = private_key_path or DEFAULT_PRIVATE_KEY_PATH
    if not candidate.is_file():
        raise FileNotFoundError(
            f"Hot-update private key not found at {candidate}. Run `python tools/hot_update.py keygen` first "
            "or set PENSIEVE_HOT_UPDATE_PRIVATE_KEY."
        )
    return candidate.read_text(encoding="utf-8")


def _should_skip(entry: Path, root: Path) -> bool:
    rel = entry.relative_to(root)
    return any(part in IGNORED_NAMES for part in rel.parts) or entry.suffix in IGNORED_SUFFIXES


def create_hot_update_archive(
    resources_dir: Path,
    components: tuple[str, ...] | list[str],
    out_archive: Path,
    *,
    verify_extract: bool = True,
    platform_name: str | None = None,
) -> tuple[str, int]:
    """Pack selected resource components into a deterministic, privacy-clean PAX .tar.gz."""
    if not resources_dir.is_dir() or resources_dir.is_symlink():
        raise ValueError(f"Expected regular resources directory: {resources_dir}")

    out_archive.parent.mkdir(parents=True, exist_ok=True)
    tmp_archive = out_archive.with_suffix(f".tmp-{os.getpid()}.tar.gz")
    try:
        with tmp_archive.open("wb") as raw_stream:
            import gzip

            with gzip.GzipFile(filename="", mode="wb", fileobj=raw_stream, compresslevel=6, mtime=0) as gz_stream:
                with tarfile.open(mode="w", fileobj=gz_stream, format=tarfile.PAX_FORMAT) as tar:
                    for comp in components:
                        if comp not in ALL_COMPONENTS:
                            raise ValueError(f"Unsupported hot-update component: {comp}")
                        comp_root = resources_dir / comp
                        if not comp_root.is_dir() or comp_root.is_symlink():
                            raise ValueError(f"Missing or symlinked component directory: {comp_root}")
                        comp_resolved = comp_root.resolve(strict=True)

                        entries = [comp_root, *sorted(comp_root.rglob("*"))]
                        for entry in entries:
                            if entry != comp_root and _should_skip(entry, comp_root):
                                continue
                            rel_in_comp = Path(".") if entry == comp_root else entry.relative_to(comp_root)
                            arcname = comp if entry == comp_root else f"{comp}/{rel_in_comp.as_posix()}"

                            info = tarfile.TarInfo(name=arcname)
                            info.uid = 0
                            info.gid = 0
                            info.uname = ""
                            info.gname = ""
                            info.mtime = 0

                            st = entry.lstat()
                            if stat.S_ISLNK(st.st_mode):
                                link_target = os.readlink(entry)
                                if os.path.isabs(link_target):
                                    raise ValueError(f"Absolute symlink forbidden in hot-update bundle: {entry}")
                                resolved = entry.resolve(strict=True)
                                if not resolved.is_relative_to(comp_resolved):
                                    raise ValueError(f"Symlink escapes component boundary: {entry} -> {link_target}")
                                info.type = tarfile.SYMTYPE
                                info.linkname = link_target.replace("\\", "/")
                                info.mode = 0o777
                                info.size = 0
                                tar.addfile(info)
                            elif stat.S_ISDIR(st.st_mode):
                                info.type = tarfile.DIRTYPE
                                info.mode = 0o755
                                info.size = 0
                                tar.addfile(info)
                            elif stat.S_ISREG(st.st_mode):
                                info.type = tarfile.REGTYPE
                                is_exec = bool(st.st_mode & 0o111) or entry.suffix.lower() == ".exe"
                                info.mode = 0o755 if is_exec else 0o644
                                info.size = st.st_size
                                with entry.open("rb") as file_obj:
                                    tar.addfile(info, file_obj)
                            else:
                                raise ValueError(f"Unsupported special file in resources: {entry}")

        if verify_extract:
            with tempfile.TemporaryDirectory(prefix="pensieve-hot-verify-") as check_dir:
                _run_node_helper(
                    """
                    const fs = require('node:fs');
                    const { extractTarGzArchive } = require('./hot-update');
                    const input = JSON.parse(fs.readFileSync(0, 'utf8'));
                    extractTarGzArchive(input.archive, input.dest, {
                      expectedComponents: input.components,
                      platform: input.platform,
                    }).then(() => {
                      process.stdout.write(JSON.stringify({ ok: true }));
                    }).catch(err => {
                      process.stderr.write(String(err && err.message ? err.message : err));
                      process.exit(1);
                    });
                    """,
                    {
                        "archive": str(tmp_archive),
                        "dest": check_dir,
                        "components": list(components),
                        "platform": platform_name or sys.platform,
                    },
                )

        with tmp_archive.open("rb") as stream:
            sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
        size = tmp_archive.stat().st_size
        tmp_archive.replace(out_archive)
        return sha256, size
    finally:
        if tmp_archive.exists():
            tmp_archive.unlink()


def prepare_universal_resources(staged_root: Path) -> Path:
    from tools import build_desktop

    npm = shutil.which("npm")
    if not npm:
        raise RuntimeError("npm is required to build universal frontend/agent-runtime resources.")
    resources = staged_root / "resources"
    work = staged_root / "work"
    resources.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    for name in UNIVERSAL_COMPONENTS:
        print(f"Building universal hot-update resource: {name}", flush=True)
        build_desktop.build_resource(name, resources, work, npm)
    return resources


def build_bundle_part(
    *,
    version: str,
    mode: str,
    out_dir: Path,
    min_backend_version: str,
    platform_name: str | None = None,
    arch: str | None = None,
    resources_dir: Path | None = None,
    skip_build: bool = False,
) -> tuple[Path, Path, dict]:
    clean_ver = _clean_version(version)
    clean_min_backend = _clean_version(min_backend_version)
    out_dir.mkdir(parents=True, exist_ok=True)

    if mode == "universal":
        bundle_key = "universal"
        components = list(UNIVERSAL_COMPONENTS)
        asset_name = f"Pensieve-HotUpdate-{clean_ver}-universal.tar.gz"
        archive_path = out_dir / asset_name
        if resources_dir is not None:
            sha256, size = create_hot_update_archive(resources_dir, components, archive_path)
        elif skip_build and all((DESKTOP / "resources" / c).is_dir() for c in components):
            sha256, size = create_hot_update_archive(DESKTOP / "resources", components, archive_path)
        else:
            with tempfile.TemporaryDirectory(prefix="pensieve-universal-") as tmp:
                staged_res = prepare_universal_resources(Path(tmp))
                sha256, size = create_hot_update_archive(staged_res, components, archive_path)
    elif mode == "full":
        from tools import build_desktop

        if resources_dir is not None:
            if not platform_name or not arch:
                raise ValueError("--platform and --arch are required when --resources-dir is specified in full mode.")
            target_platform, target_arch = platform_name, arch
            source_res = resources_dir
        else:
            target_platform, target_arch = build_desktop.validate_target(platform_name, arch)
            if not skip_build:
                npm, node = shutil.which("npm"), shutil.which("node")
                if not npm or not node:
                    raise RuntimeError("Node.js 22+ and npm are required to build full desktop resources.")
                build_desktop.build_resources(npm, node, target_platform, target_arch)
            source_res = DESKTOP / "resources"
        bundle_key = f"{target_platform}-{target_arch}"
        components = list(ALL_COMPONENTS)
        asset_name = f"Pensieve-HotUpdate-{clean_ver}-{bundle_key}.tar.gz"
        archive_path = out_dir / asset_name
        sha256, size = create_hot_update_archive(
            source_res,
            components,
            archive_path,
            platform_name=target_platform,
        )
    else:
        raise ValueError(f"Unsupported bundle mode: {mode}")

    bundle_entry = {
        "assetName": asset_name,
        "sha256": sha256,
        "size": size,
        "components": components,
        "minBackendVersion": clean_min_backend,
    }
    part_payload = {"bundleKey": bundle_key, "version": clean_ver, "bundle": bundle_entry}
    part_path = out_dir / f"hot-update-part-{bundle_key}.json"
    part_path.write_text(json.dumps(part_payload, indent=2) + "\n", encoding="utf-8")
    return archive_path, part_path, part_payload


def sign_and_verify_manifest(
    *,
    version: str,
    parts: list[dict],
    private_key_pem: str,
    public_key_path: Path = DEFAULT_PUBLIC_KEY_PATH,
    shell_abi: int | None = None,
    min_shell_version: str | None = None,
    published_at: str | None = None,
) -> dict:
    clean_ver = _clean_version(version)
    default_abi, default_min_shell = _default_hot_update_policy(clean_ver)
    resolved_abi = shell_abi if shell_abi is not None else default_abi
    resolved_min_shell = _clean_version(min_shell_version) if min_shell_version else default_min_shell

    bundles: dict[str, dict] = {}
    for part in parts:
        part_ver = _clean_version(str(part.get("version", "")))
        if part_ver != clean_ver:
            raise ValueError(f"Bundle part version {part_ver} does not match manifest version {clean_ver}.")
        key = str(part["bundleKey"])
        if key in bundles:
            raise ValueError(f"Duplicate hot-update bundle key: {key}")
        bundles[key] = part["bundle"]

    unsigned = {
        "schema": "pensieve-hot-update/1",
        "version": clean_ver,
        "tagName": f"v{clean_ver}",
        "shellAbi": resolved_abi,
        "minShellVersion": resolved_min_shell,
        "publishedAt": published_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "bundles": bundles,
    }
    public_pem = public_key_path.read_text(encoding="utf-8") if public_key_path.is_file() else ""
    result = _run_node_helper(
        """
        const fs = require('node:fs');
        const {
          signHotUpdateManifest,
          verifyHotUpdateManifest,
          loadTrustedPublicKeys,
        } = require('./hot-update');
        const input = JSON.parse(fs.readFileSync(0, 'utf8'));
        const signed = signHotUpdateManifest(input.unsigned, input.privateKeyPem);
        if (input.publicKeyPem) {
          const keys = loadTrustedPublicKeys({
            env: {
              PENSIEVE_HOT_UPDATE_PUBLIC_KEY: input.publicKeyPem,
              PENSIEVE_HOT_UPDATE_TRUST_ENV_ONLY: '1',
            },
          });
          const check = verifyHotUpdateManifest(signed, keys);
          if (!check.valid) {
            throw new Error(`Signed manifest failed verification against bundled public key (${check.reason}). Ensure your private key matches clients/desktop/hot-update-public.pem.`);
          }
        }
        process.stdout.write(JSON.stringify({ signed }));
        """,
        {
            "unsigned": unsigned,
            "privateKeyPem": private_key_pem,
            "publicKeyPem": public_pem,
        },
    )
    return result["signed"]


def _latest_git_tag() -> str | None:
    proc = subprocess.run(
        ["git", "describe", "--tags", "--abbrev=0", "--match", "v*"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    tag = proc.stdout.strip()
    return tag if proc.returncode == 0 and tag else None


def _git_changed_paths(base_ref: str) -> list[str]:
    proc = subprocess.run(
        ["git", "diff", "--name-only", base_ref],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def publish_local(
    *,
    version: str,
    mode: str,
    min_shell_version: str | None,
    min_backend_version: str | None,
    base_ref: str | None,
    private_key_path: Path | None,
    notes: str | None,
    allow_backend_diff: bool,
    dry_run: bool,
) -> int:
    clean_ver = _clean_version(version)
    tag = f"v{clean_ver}"
    pkg = _desktop_package_meta()
    pkg_ver = _clean_version(str(pkg.get("version", "0.2.3")))
    _, default_min_shell = _default_hot_update_policy(clean_ver)
    resolved_min_shell = _clean_version(min_shell_version) if min_shell_version else default_min_shell
    resolved_min_backend = (
        _clean_version(min_backend_version)
        if min_backend_version
        else (clean_ver if mode == "full" else pkg_ver)
    )

    ref = base_ref or _latest_git_tag()
    if ref and mode == "universal" and not allow_backend_diff:
        changed = _git_changed_paths(ref)
        backend_changes = [
            p for p in changed
            if p.startswith("server/") or p in {"requirements.txt", "tools/desktop_entry.py", "tools/finetune_decision_gateway.py"}
        ]
        if backend_changes:
            raise RuntimeError(
                f"Detected backend changes since {ref} ({', '.join(backend_changes[:4])}). "
                "A universal bundle does not carry compiled Python backend binaries. "
                "Push a Git tag (`v*`) to let GitHub Actions build all platforms, use `--mode full` for your host OS, "
                "or pass `--allow-backend-diff` if the frontend remains backwards-compatible."
            )

    private_pem = load_private_key_pem(private_key_path)
    out_dir = DESKTOP / "release" / f"hot-update-{clean_ver}"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    archive_path, _, part_payload = build_bundle_part(
        version=clean_ver,
        mode=mode,
        out_dir=out_dir,
        min_backend_version=resolved_min_backend,
    )
    manifest = sign_and_verify_manifest(
        version=clean_ver,
        parts=[part_payload],
        private_key_pem=private_pem,
        min_shell_version=resolved_min_shell,
    )
    manifest_path = out_dir / "pensieve-hot-update.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    manifest_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    bundle_info = part_payload["bundle"]
    sums_path = out_dir / "SHA256SUMS-hot-update.txt"
    sums_path.write_text(
        f"{bundle_info['sha256']}  {bundle_info['assetName']}\n"
        f"{manifest_sha}  {manifest_path.name}\n",
        encoding="utf-8",
    )

    size_mb = bundle_info["size"] / (1024 * 1024)
    print(f"Prepared signed hot-update {tag} ({part_payload['bundleKey']}, {size_mb:.2f} MiB):", flush=True)
    print(f"  Archive : {archive_path}", flush=True)
    print(f"  Manifest: {manifest_path} (keyId={manifest['keyId']}, minShell={manifest['minShellVersion']})", flush=True)

    if dry_run:
        print(f"[dry-run] Skipping GitHub Release upload for {tag}.", flush=True)
        return 0

    gh = shutil.which("gh")
    if not gh:
        raise RuntimeError("GitHub CLI (`gh`) is required for `publish-local`. Install `gh` and run `gh auth login`.")

    view_proc = subprocess.run([gh, "release", "view", tag], cwd=ROOT, capture_output=True, text=True)
    release_notes = notes or (
        f"Pensieve {tag} 资源热更新包（`{part_payload['bundleKey']}`）。\n\n"
        f"- 兼容桌面宿主版本：`>= v{manifest['minShellVersion']}`\n"
        "- 已安装客户端可在工作区页面直接点击「热更新」按钮一键完成升级，本地日记数据库与加密模型密钥自动保留。"
    )
    if view_proc.returncode == 0:
        subprocess.run(
            [gh, "release", "upload", tag, str(archive_path), str(manifest_path), "--clobber"],
            cwd=ROOT,
            check=True,
        )
        subprocess.run([gh, "release", "edit", tag, "--draft=false", "--latest"], cwd=ROOT, check=True)
    else:
        subprocess.run(
            [
                gh, "release", "create", tag,
                str(archive_path), str(manifest_path),
                "--title", f"Pensieve {tag}",
                "--notes", release_notes,
                "--latest",
            ],
            cwd=ROOT,
            check=True,
        )
    print(f"Published hot-update {tag} to GitHub Releases.", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_keygen = sub.add_parser("keygen", help="Generate Ed25519 hot-update key pair (.local private + desktop public)")
    p_keygen.add_argument("--private-key", type=Path, default=DEFAULT_PRIVATE_KEY_PATH)
    p_keygen.add_argument("--public-key", type=Path, default=DEFAULT_PUBLIC_KEY_PATH)
    p_keygen.add_argument("--force", action="store_true", help="Overwrite existing key pair")

    p_bundle = sub.add_parser("bundle", help="Build a hot-update .tar.gz archive and metadata part")
    p_bundle.add_argument("--version", required=True)
    p_bundle.add_argument("--mode", choices=("universal", "full"), default="universal")
    p_bundle.add_argument("--min-backend-version", help="Defaults to current version for full or package.json version for universal")
    p_bundle.add_argument("--platform", choices=("darwin", "win32"))
    p_bundle.add_argument("--arch", choices=("arm64", "x64"))
    p_bundle.add_argument("--resources-dir", type=Path)
    p_bundle.add_argument("--out-dir", type=Path, default=DESKTOP / "release")
    p_bundle.add_argument("--skip-build", action="store_true", help="Pack already built clients/desktop/resources")

    p_sign = sub.add_parser("sign-manifest", help="Merge bundle part JSONs and sign pensieve-hot-update.json")
    p_sign.add_argument("--version", required=True)
    p_sign.add_argument("--part", type=Path, action="append", required=True, help="Path to hot-update-part-*.json")
    p_sign.add_argument("--out", type=Path, default=DESKTOP / "release" / "pensieve-hot-update.json")
    p_sign.add_argument("--private-key", type=Path)
    p_sign.add_argument("--public-key", type=Path, default=DEFAULT_PUBLIC_KEY_PATH)
    p_sign.add_argument("--min-shell-version")
    p_sign.add_argument("--shell-abi", type=int)

    p_pub = sub.add_parser("publish-local", help="Build, sign, and push a hot-update directly from your local machine")
    p_pub.add_argument("--version", required=True, help="Target release version, e.g. 0.2.5")
    p_pub.add_argument("--mode", choices=("universal", "full"), default="universal")
    p_pub.add_argument("--min-shell-version")
    p_pub.add_argument("--min-backend-version")
    p_pub.add_argument("--base-ref", help="Git tag/ref to diff for backend safety check")
    p_pub.add_argument("--private-key", type=Path)
    p_pub.add_argument("--notes", help="Optional release notes text")
    p_pub.add_argument("--allow-backend-diff", action="store_true")
    p_pub.add_argument("--dry-run", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "keygen":
            key_id = generate_keypair(args.private_key, args.public_key, force=args.force)
            print(f"Generated Ed25519 hot-update key pair (keyId={key_id}).", flush=True)
            print(f"  Public key (tracked)   : {args.public_key}", flush=True)
            print(f"  Private key (gitignored): {args.private_key}", flush=True)
            print("To enable automatic signing in GitHub Actions, run:", flush=True)
            print("  gh secret set PENSIEVE_HOT_UPDATE_PRIVATE_KEY < .local/hot-update-private.pem", flush=True)
            return 0

        if args.command == "bundle":
            clean_ver = _clean_version(args.version)
            pkg_ver = _clean_version(str(_desktop_package_meta().get("version", clean_ver)))
            min_backend = args.min_backend_version or (clean_ver if args.mode == "full" else pkg_ver)
            archive_path, part_path, _ = build_bundle_part(
                version=clean_ver,
                mode=args.mode,
                out_dir=args.out_dir,
                min_backend_version=min_backend,
                platform_name=args.platform,
                arch=args.arch,
                resources_dir=args.resources_dir,
                skip_build=args.skip_build,
            )
            print(f"Built hot-update archive: {archive_path}", flush=True)
            print(f"Wrote bundle part JSON  : {part_path}", flush=True)
            return 0

        if args.command == "sign-manifest":
            parts = [json.loads(path.read_text(encoding="utf-8")) for path in args.part]
            private_pem = load_private_key_pem(args.private_key)
            signed = sign_and_verify_manifest(
                version=args.version,
                parts=parts,
                private_key_pem=private_pem,
                public_key_path=args.public_key,
                shell_abi=args.shell_abi,
                min_shell_version=args.min_shell_version,
            )
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(signed, indent=2) + "\n", encoding="utf-8")
            print(f"Signed and verified manifest: {args.out} (keyId={signed['keyId']})", flush=True)
            return 0

        if args.command == "publish-local":
            return publish_local(
                version=args.version,
                mode=args.mode,
                min_shell_version=args.min_shell_version,
                min_backend_version=args.min_backend_version,
                base_ref=args.base_ref,
                private_key_path=args.private_key,
                notes=args.notes,
                allow_backend_diff=args.allow_backend_diff,
                dry_run=args.dry_run,
            )
    except Exception as exc:
        print(f"Hot-update error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
