"""Build desktop resources and optionally package them on the target OS/CPU."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DESKTOP = ROOT / "clients" / "desktop"
UPDATE_MIRROR_CONFIG_NAME = "update-mirror.json"
BACKEND_RUNTIME_META_NAME = "backend-runtime.json"
SUPPORTED_BACKENDS = ("python", "rust")


def normalize_backend(raw: str | None = None, env: dict[str, str] | None = None) -> str:
    environ = os.environ if env is None else env
    value = (raw if raw is not None else environ.get("PENSIEVE_DESKTOP_BACKEND", "python")).strip().lower()
    if not value:
        return "python"
    if value not in SUPPORTED_BACKENDS:
        raise ValueError(f"Unsupported desktop backend: {raw!r} (expected one of: {', '.join(SUPPORTED_BACKENDS)})")
    return value


def normalize_update_mirror_url(raw: str | None) -> str:
    value = (raw or "").strip()
    if not value or value.lower() in {"none", "off", "false", "0", "disabled"}:
        return ""
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError(f"PENSIEVE_UPDATE_MIRROR_URL must be a clean https:// URL without credentials/query: {raw!r}")
    pathname = parsed.path.rstrip("/")
    if pathname.endswith("/latest.json"):
        pathname = pathname[: -len("/latest.json")]
    return f"{parsed.scheme}://{parsed.netloc}{pathname}"


def normalize_release_page_url(raw: str | None) -> str:
    value = (raw or "").strip()
    if not value:
        return ""
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError(f"PENSIEVE_UPDATE_RELEASE_PAGE_URL must be a clean https:// URL without credentials: {raw!r}")
    return value


def write_update_mirror_config(resources_dir: Path, env: dict[str, str] | None = None) -> Path:
    """Write optional build-time update mirror configuration into staged desktop resources (gitignored)."""
    environ = os.environ if env is None else env
    mirror_base = normalize_update_mirror_url(environ.get("PENSIEVE_UPDATE_MIRROR_URL", ""))
    release_page = normalize_release_page_url(environ.get("PENSIEVE_UPDATE_RELEASE_PAGE_URL", ""))
    payload = {
        "mirrorBaseUrl": mirror_base,
        "releasePageUrl": release_page,
    }
    resources_dir.mkdir(parents=True, exist_ok=True)
    out = resources_dir / UPDATE_MIRROR_CONFIG_NAME
    tmp = resources_dir / f".{UPDATE_MIRROR_CONFIG_NAME}.tmp-{os.getpid()}"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(out)
    return out


def validate_target(target_platform: str | None, target_arch: str | None) -> tuple[str, str]:
    host_arch = {"x86_64": "x64", "amd64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(
        platform.machine().lower()
    )
    if sys.platform not in {"darwin", "win32"} or host_arch is None or struct.calcsize("P") != 8:
        raise ValueError("Desktop builds require macOS or Windows with x64 or arm64 Python.")
    target_platform = target_platform or sys.platform
    target_arch = target_arch or host_arch
    if (target_platform, target_arch) != (sys.platform, host_arch):
        raise ValueError("Build on the target OS with matching Python and Node architecture; cross-compiling is unsupported.")
    return target_platform, target_arch


def directory(path: Path) -> None:
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise ValueError(f"Expected a regular build directory: {path}")


def tree_hash(path: Path, boundary: Path, *, source: bool = False) -> str:
    """Hash names, contents and permissions, without following external symlinks."""
    digest = hashlib.sha256()
    entries = [path, *sorted(path.rglob("*"))] if path.is_dir() and not path.is_symlink() else [path]
    for entry in entries:
        relative = entry.relative_to(path) if entry != path else Path(".")
        if source and ("__pycache__" in relative.parts or entry.suffix in {".pyc", ".pyo"} or entry.name == ".DS_Store"):
            continue
        digest.update(str(relative).replace("\\", "/").encode())
        digest.update(b"\0")
        if entry.is_symlink():
            if source:
                raise ValueError(f"Build source must not be a symlink: {entry}")
            resolved = entry.resolve(strict=True)
            if not resolved.is_relative_to(boundary.resolve()):
                raise ValueError(f"Build input or resource symlink escapes its directory: {entry}")
            digest.update(b"link\0" + os.readlink(entry).encode())
        elif entry.is_file():
            digest.update(f"file\0{entry.stat().st_mode & 0o777}\0".encode())
            with entry.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
        elif entry.is_dir():
            digest.update(b"directory")
        else:
            raise ValueError(f"Missing or unsupported build input: {entry}")
        digest.update(b"\0")
    return digest.hexdigest()


def resource_fingerprints(
    npm: str,
    node: str,
    target_platform: str,
    target_arch: str,
    backend: str = "python",
) -> dict[str, str]:
    backend = normalize_backend(backend)
    tools = {
        "platform": target_platform, "arch": target_arch, "os": platform.platform(),
        "node": subprocess.check_output([node, "--version"], text=True).strip(),
        "npm": subprocess.check_output([npm, "--version"], text=True).strip(),
        # Store only a digest, never environment values (which may include registry credentials).
        "environment": {name: value for name, value in os.environ.items()
                        if name.startswith(("VITE_", "npm_config_", "NPM_CONFIG_"))
                        or name in {"NODE_ENV", "NODE_OPTIONS", "PENSIEVE_MOUNT", "PENSIEVE_API_TARGET"}},
    }
    if backend == "rust":
        cargo_bin = shutil.which("cargo") or "cargo"
        rustc_bin = shutil.which("rustc") or "rustc"
        backend_env = {
            "backend": "rust",
            "platform": target_platform,
            "arch": target_arch,
            "os": platform.platform(),
            "cargo": subprocess.check_output([cargo_bin, "--version"], text=True).strip(),
            "rustc": subprocess.check_output([rustc_bin, "--version"], text=True).strip(),
            "environment": {
                name: os.environ.get(name)
                for name in ("RUSTFLAGS", "CARGO_TARGET_DIR", "CARGO_BUILD_TARGET")
            },
        }
        backend_paths = [
            ROOT / "Cargo.toml",
            ROOT / "Cargo.lock",
            ROOT / "crates",
            *( [ROOT / "tools" / "claude-skill" / "SKILL.md"] if (ROOT / "tools" / "claude-skill" / "SKILL.md").is_file() else [] ),
            *( [ROOT / "tools" / "mcp-app" / "pensieve-app.html"] if (ROOT / "tools" / "mcp-app" / "pensieve-app.html").is_file() else [] ),
        ]
    else:
        backend_env = {
            "platform": target_platform, "arch": target_arch, "os": platform.platform(),
            "python": sys.version, "executable": str(Path(sys.executable).resolve()),
            "packages": sorted((dist.metadata["Name"], dist.version) for dist in importlib.metadata.distributions()),
            "environment": {name: os.environ.get(name) for name in ("PYTHONPATH", "PYTHONHOME", "PYTHONOPTIMIZE")},
        }
        backend_paths = [
            ROOT / "server", ROOT / "requirements.txt", ROOT / "tools" / "desktop_entry.py",
            ROOT / "tools" / "finetune_decision_gateway.py",
            ROOT / "tools" / "pensieve_agent.py",
            ROOT / "tools" / "pensieve_lite_store.py",
            *( [ROOT / "tools" / "pensieve_parallel_worker.py"] if (ROOT / "tools" / "pensieve_parallel_worker.py").is_file() else [] ),
            *( [ROOT / "tools" / "pensieve_hook.py"] if (ROOT / "tools" / "pensieve_hook.py").is_file() else [] ),
            ROOT / "tools" / "claude-skill" / "SKILL.md",
            *( [ROOT / "tools" / "mcp-app" / "pensieve-app.html"] if (ROOT / "tools" / "mcp-app" / "pensieve-app.html").is_file() else [] ),
            DESKTOP / "requirements-build.txt",
        ]
    frontend = ROOT / "frontend"
    inputs = {
        "frontend": ([frontend / name for name in ("src", "public", "scripts", "index.html")]
                     + [path for path in sorted(frontend.iterdir())
                        if path.is_file() and (path.suffix in {".json", ".ts"} or path.name.startswith(".env") or path.name == ".npmrc")], tools),
        "backend": (backend_paths, backend_env),
        "agent-runtime": ([ROOT / "agent-runtime" / name for name in ("runtime.mjs", "package.json", "package-lock.json")]
                          + [DESKTOP / "package-lock.json"], tools),
        "seed": ([ROOT / "seed" / name for name in ("demo_cases.json", "life_cases.json")]
                 + [ROOT / "data" / "seed" / "gateway_anchor_cases.jsonl"], {}),
    }
    result = {}
    for name, (paths, environment) in inputs.items():
        paths.append(ROOT / "tools" / "build_desktop.py")
        data = {"inputs": {str(path.relative_to(ROOT)): tree_hash(path, ROOT, source=True) for path in paths},
                "tools": environment}
        result[name] = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    return result


def build_rust_backend(target: Path, target_platform: str | None = None) -> None:
    """Compile and stage the Rust pensieve-server + pensieve-cli desktop backend."""
    cargo_bin = shutil.which("cargo")
    if not cargo_bin:
        raise ValueError("Install Rust/Cargo before building with --backend rust.")
    effective_platform = target_platform or sys.platform
    ext = ".exe" if effective_platform == "win32" else ""
    subprocess.run(
        [cargo_bin, "build", "--release", "-p", "pensieve-server", "-p", "pensieve-cli"],
        cwd=ROOT,
        check=True,
    )
    cargo_target_dir = Path(os.environ.get("CARGO_TARGET_DIR") or (ROOT / "target"))
    release_dir = cargo_target_dir / "release"
    server_src = release_dir / f"pensieve-server{ext}"
    cli_src = release_dir / f"pensieve-cli{ext}"
    if not server_src.is_file():
        raise ValueError(f"Compiled Rust backend missing: {server_src}")

    target.mkdir(parents=True, exist_ok=True)
    server_dst = target / f"pensieve-server{ext}"
    shutil.copy2(server_src, server_dst)
    if effective_platform != "win32":
        server_dst.chmod(0o755)

    cli_name = f"pensieve-cli{ext}"
    if cli_src.is_file():
        cli_dst = target / cli_name
        shutil.copy2(cli_src, cli_dst)
        if effective_platform != "win32":
            cli_dst.chmod(0o755)

    mcp_html = ROOT / "tools" / "mcp-app" / "pensieve-app.html"
    if mcp_html.is_file():
        mcp_dir = target / "mcp-app"
        mcp_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(mcp_html, mcp_dir / "pensieve-app.html")

    skill_md = ROOT / "tools" / "claude-skill" / "SKILL.md"
    if skill_md.is_file():
        skill_dir = target / "claude-skill"
        skill_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(skill_md, skill_dir / "SKILL.md")

    runtime_meta = {
        "runtime": "rust",
        "executable": f"pensieve-server{ext}",
        "args": ["--desktop-loopback"],
        "cli": cli_name if cli_src.is_file() else None,
    }
    (target / BACKEND_RUNTIME_META_NAME).write_text(
        json.dumps(runtime_meta, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def build_resource(name: str, staged: Path, work: Path, npm: str, *, backend: str = "python") -> None:
    target = staged / name
    if name == "frontend":
        subprocess.run([npm, "ci"], cwd=ROOT / "frontend", check=True)
        subprocess.run([npm, "run", "build"], cwd=ROOT / "frontend", check=True)
        shutil.copytree(ROOT / "frontend" / "dist", target, symlinks=True)
    elif name == "backend":
        if normalize_backend(backend) == "rust":
            build_rust_backend(target)
            return
        extra_mcp_app = (
            ["--add-data", f"{ROOT / 'tools' / 'mcp-app' / 'pensieve-app.html'}{os.pathsep}agent_bridge/mcp-app"]
            if (ROOT / "tools" / "mcp-app" / "pensieve-app.html").is_file()
            else []
        )
        extra_parallel_bridge: list[str] = []
        for bridge_name in ("pensieve_parallel_worker.py", "pensieve_hook.py"):
            bridge_file = ROOT / "tools" / bridge_name
            if bridge_file.is_file():
                extra_parallel_bridge.extend(["--add-data", f"{bridge_file}{os.pathsep}agent_bridge"])
        subprocess.run([
            sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir",
            "--name", "pensieve-backend", "--paths", str(ROOT),
            "--add-data", f"{ROOT / 'server' / 'contracts'}{os.pathsep}server/contracts",
            "--add-data", f"{ROOT / 'tools' / 'pensieve_agent.py'}{os.pathsep}agent_bridge",
            "--add-data", f"{ROOT / 'tools' / 'pensieve_lite_store.py'}{os.pathsep}agent_bridge",
            *extra_parallel_bridge,
            "--add-data", f"{ROOT / 'server' / 'thinking_io.py'}{os.pathsep}agent_bridge",
            "--add-data", f"{ROOT / 'tools' / 'claude-skill' / 'SKILL.md'}{os.pathsep}agent_bridge/claude-skill",
            *extra_mcp_app,
            "--collect-submodules", "uvicorn",
            "--hidden-import", "tools.finetune_decision_gateway",
            "--hidden-import", "tools.pensieve_lite_store",
            "--hidden-import", "tools.pensieve_parallel_worker",
            "--exclude-module", "pytest",
            "--distpath", str(work / "dist"), "--workpath", str(work / "pyinstaller"),
            "--specpath", str(work), str(ROOT / "tools" / "desktop_entry.py"),
        ], cwd=ROOT, check=True)
        shutil.copytree(work / "dist" / "pensieve-backend", target, symlinks=True)
    else:
        target.mkdir()
        # Only explicit public fixtures and runtime source enter the bundle, never private data or .env.
        files = ("demo_cases.json", "life_cases.json") if name == "seed" else ("runtime.mjs", "package.json", "package-lock.json")
        for filename in files:
            shutil.copy2(ROOT / name / filename, target / filename)
        if name == "seed":
            # Explicitly copy the whitelisted public synthetic anchor seed for offline 0.6B gateway tuning.
            shutil.copy2(ROOT / "data" / "seed" / "gateway_anchor_cases.jsonl", target / "gateway_anchor_cases.jsonl")
        if name == "agent-runtime":
            subprocess.run([npm, "ci", "--omit=dev"], cwd=target, check=True)


def build_resources(
    npm: str,
    node: str,
    target_platform: str,
    target_arch: str,
    backend: str = "python",
) -> None:
    backend = normalize_backend(backend)
    work, resources = DESKTOP / ".build", DESKTOP / "resources"
    directory(work)
    directory(resources)
    work.mkdir(exist_ok=True)
    fingerprints = (
        resource_fingerprints(npm, node, target_platform, target_arch)
        if backend == "python"
        else resource_fingerprints(npm, node, target_platform, target_arch, backend=backend)
    )
    try:
        manifest = json.loads((resources / ".build-manifest.json").read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            manifest = {}
    except (OSError, ValueError):
        manifest = {}
    reusable = set()
    for name, fingerprint in fingerprints.items():
        cached = manifest.get(name)
        if isinstance(cached, dict) and cached.get("input") == fingerprint:
            try:
                directory(resources / name)
                if cached.get("output") == tree_hash(resources / name, resources / name):
                    reusable.add(name)
            except (OSError, ValueError):
                pass
    if len(reusable) != len(fingerprints):
        with tempfile.TemporaryDirectory(prefix="resources-", dir=work) as temporary:
            temporary = Path(temporary)
            staged = temporary / "resources"
            staged.mkdir()
            updated = {}
            for name, fingerprint in fingerprints.items():
                if name in reusable:
                    shutil.copytree(resources / name, staged / name, symlinks=True)
                else:
                    print(f"Building desktop resource: {name} (backend={backend})", flush=True)
                    if backend == "python":
                        build_resource(name, staged, temporary, npm)
                    else:
                        build_resource(name, staged, temporary, npm, backend=backend)
                updated[name] = {"input": fingerprint, "output": tree_hash(staged / name, staged / name)}
            current_fps = (
                resource_fingerprints(npm, node, target_platform, target_arch)
                if backend == "python"
                else resource_fingerprints(npm, node, target_platform, target_arch, backend=backend)
            )
            if current_fps != fingerprints:
                raise ValueError("Build inputs changed during compilation; retry after edits finish.")
            (staged / ".build-manifest.json").write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
            previous = work / "previous-resources"
            if previous.exists() or previous.is_symlink():
                raise ValueError(f"Previous build recovery directory already exists: {previous}")
            if resources.exists():
                resources.rename(previous)
            try:
                staged.rename(resources)
            except OSError:
                if previous.exists():
                    try:
                        previous.rename(resources)
                    except OSError as exc:
                        raise OSError(f"Previous resources preserved for recovery: {previous}") from exc
                raise
            if previous.exists():
                shutil.rmtree(previous)
    write_update_mirror_config(resources)
    print(f"Desktop resources ready: {resources} (reused: {', '.join(sorted(reusable)) or 'none'})", flush=True)


def prune_installers(release: Path, current_version: str) -> list[str]:
    """Keep the current and newest other version; never recurse into apps or backups."""
    directory(release)
    if not re.fullmatch(r"\d+\.\d+\.\d+", current_version):
        return []
    pattern = re.compile(r"Pensieve-(?:(\d+\.\d+\.\d+)-(?:arm64|x64)\.(?:dmg|zip)"
                         r"|Setup-(\d+\.\d+\.\d+)-(?:arm64|x64)\.exe)(?:\.blockmap)?")
    artifacts: dict[str, list[Path]] = {}
    for path in release.iterdir():
        match = pattern.fullmatch(path.name)
        if match and path.is_file() and not path.is_symlink():
            artifacts.setdefault(match[1] or match[2], []).append(path)
    if not any(path.suffix != ".blockmap" for path in artifacts.get(current_version, [])):
        return []
    keep = {current_version}
    other = sorted((version for version in artifacts if version != current_version),
                   key=lambda version: tuple(map(int, version.split("."))), reverse=True)
    keep.update(other[:1])
    removed = []
    for version, paths in artifacts.items():
        if version not in keep:
            for path in paths:
                path.unlink()
                removed.append(path.name)
    return removed


def verify_package(target_platform: str, target_arch: str) -> None:
    suffix = "" if target_arch == "x64" else f"-{target_arch}"
    if target_platform == "darwin":
        app = DESKTOP / "release" / f"mac{suffix}" / "Pensieve.app" / "Contents"
        executable = app / "MacOS" / "Pensieve"
        resources = app / "Resources"
    else:
        app = DESKTOP / "release" / f"win{suffix}-unpacked"
        executable = app / "Pensieve.exe"
        resources = app / "resources"
    env = {name: os.environ[name] for name in (
        "PATH", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SystemRoot", "WINDIR", "TMP", "TEMP", "TMPDIR",
    ) if name in os.environ}
    env.update(ELECTRON_RUN_AS_NODE="1", PENSIEVE_RUNTIME_UNDER_TEST=(resources / "agent-runtime" / "runtime.mjs").as_uri())
    # Exercise the shipped dependencies with the shipped Node runtime, using only a local mock provider.
    subprocess.run([str(executable), "--test", str(ROOT / "agent-runtime" / "runtime.test.mjs")],
                   cwd=app, env=env, check=True, timeout=180)
    # When packaged with the Rust backend, verify the bundled server & CLI binaries execute cleanly.
    meta_path = resources / "backend" / BACKEND_RUNTIME_META_NAME
    if meta_path.is_file():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if isinstance(meta, dict) and meta.get("runtime") == "rust":
            server_bin = resources / "backend" / str(meta.get("executable") or "pensieve-server")
            subprocess.run([str(server_bin), "--version"], cwd=app, env=env, check=True, timeout=30)
            cli_name = meta.get("cli")
            if isinstance(cli_name, str) and cli_name:
                cli_bin = resources / "backend" / cli_name
                if cli_bin.is_file():
                    subprocess.run([str(cli_bin), "--version"], cwd=app, env=env, check=True, timeout=30)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", choices=("darwin", "win32"), help="Defaults to the current OS")
    parser.add_argument("--arch", choices=("x64", "arm64"), help="Defaults to the current Python architecture")
    parser.add_argument(
        "--backend",
        choices=SUPPORTED_BACKENDS,
        default=None,
        help="Backend runtime to bundle: python (default, PyInstaller) or rust (pensieve-server + pensieve-cli)",
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--pack", action="store_true", help="Also build an unpacked Electron application")
    action.add_argument("--dist", action="store_true", help="Also build DMG/ZIP or NSIS installers")
    args = parser.parse_args()
    try:
        target_platform, target_arch = validate_target(args.platform, args.arch)
        backend = normalize_backend(args.backend)
    except ValueError as exc:
        parser.error(str(exc))
    npm, node = shutil.which("npm"), shutil.which("node")
    if not npm or not node:
        parser.error("Install Node.js 22.19+ and npm before building.")
    node_arch = subprocess.check_output([node, "-p", "process.arch"], text=True).strip()
    if node_arch != target_arch:
        parser.error(f"Node architecture {node_arch} does not match Python architecture {target_arch}.")
    try:
        if backend == "python":
            build_resources(npm, node, target_platform, target_arch)
        else:
            build_resources(npm, node, target_platform, target_arch, backend)
        if args.pack or args.dist:
            command = [node, str(DESKTOP / "node_modules" / "electron-builder" / "cli.js")]
            command += ["--mac" if target_platform == "darwin" else "--win", f"--{target_arch}", "--publish", "never"]
            if args.pack:
                command.append("--dir")
            subprocess.run(command, cwd=DESKTOP, check=True)
            verify_package(target_platform, target_arch)
            if args.dist:
                version = json.loads((DESKTOP / "package.json").read_text(encoding="utf-8"))["version"]
                removed = prune_installers(DESKTOP / "release", version)
                if removed:
                    print(f"Removed {len(removed)} old installer files; kept two versions.", flush=True)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Desktop build failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
