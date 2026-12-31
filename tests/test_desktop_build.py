import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from tools import build_desktop as build
from tools.build_desktop import validate_target


@pytest.mark.parametrize("system,machine,arch", [
    ("darwin", "arm64", "arm64"),
    ("darwin", "x86_64", "x64"),
    ("win32", "AMD64", "x64"),
    ("win32", "ARM64", "arm64"),
])
def test_build_uses_host_platform_and_architecture(system, machine, arch):
    with patch("tools.build_desktop.sys.platform", system), patch("tools.build_desktop.platform.machine", return_value=machine):
        assert validate_target(None, None) == (system, arch)
        assert validate_target(system, arch) == (system, arch)


@pytest.mark.parametrize("target_platform,target_arch", [("win32", "arm64"), ("darwin", "x64")])
def test_build_rejects_cross_compilation(target_platform, target_arch):
    with patch("tools.build_desktop.sys.platform", "darwin"), patch("tools.build_desktop.platform.machine", return_value="arm64"):
        with pytest.raises(ValueError, match="cross-compiling"):
            validate_target(target_platform, target_arch)


def test_build_rejects_32_bit_python():
    with patch("tools.build_desktop.struct.calcsize", return_value=4):
        with pytest.raises(ValueError, match="x64 or arm64 Python"):
            validate_target(None, None)


@pytest.fixture
def build_repo(tmp_path, monkeypatch):
    for filename in (
        "frontend/src/app.ts", "frontend/public/icon.svg", "frontend/scripts/check.mjs",
        "frontend/index.html", "frontend/package.json", "frontend/package-lock.json", "frontend/vite.config.ts",
        "server/main.py", "requirements.txt", "tools/desktop_entry.py", "tools/build_desktop.py",
        "tools/finetune_decision_gateway.py",
        "tools/pensieve_agent.py",
        "tools/pensieve_lite_store.py",
        "tools/claude-skill/SKILL.md",
        "clients/desktop/requirements-build.txt", "clients/desktop/package-lock.json",
        "agent-runtime/runtime.mjs", "agent-runtime/package.json", "agent-runtime/package-lock.json",
        "seed/demo_cases.json", "seed/life_cases.json",
        "data/seed/gateway_anchor_cases.jsonl",
    ):
        path = tmp_path / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(filename)
    monkeypatch.setattr(build, "ROOT", tmp_path)
    monkeypatch.setattr(build, "DESKTOP", tmp_path / "clients" / "desktop")
    monkeypatch.setattr(build.platform, "platform", lambda: "test-os")
    monkeypatch.setattr(build.subprocess, "check_output", lambda command, **kwargs: f"{command[0]}-22.0.0")
    monkeypatch.setattr(build.importlib.metadata, "distributions", lambda: [])
    built = []

    def fake_build(name, staged, work, npm):
        built.append(name)
        (staged / name).mkdir()
        (staged / name / "content").write_text(f"{name}-{len(built)}")

    monkeypatch.setattr(build, "build_resource", fake_build)
    return tmp_path, built


def run_resources():
    build.build_resources("npm", "node", "darwin", "arm64")


@pytest.mark.parametrize("changed,component", [
    ("frontend/src/app.ts", "frontend"),
    ("frontend/package-lock.json", "frontend"),
    ("frontend/.env.production", "frontend"),
    ("server/main.py", "backend"),
    ("tools/finetune_decision_gateway.py", "backend"),
    ("tools/pensieve_agent.py", "backend"),
    ("tools/pensieve_lite_store.py", "backend"),
    ("tools/claude-skill/SKILL.md", "backend"),
    ("clients/desktop/requirements-build.txt", "backend"),
    ("agent-runtime/package-lock.json", "agent-runtime"),
    ("clients/desktop/package-lock.json", "agent-runtime"),
    ("seed/demo_cases.json", "seed"),
    ("data/seed/gateway_anchor_cases.jsonl", "seed"),
])
def test_resources_reuse_verified_outputs_and_rebuild_only_changed_inputs(build_repo, changed, component):
    root, built = build_repo
    run_resources()
    assert set(built) == {"frontend", "backend", "agent-runtime", "seed"}
    built.clear()
    run_resources()
    assert built == []
    path = root / changed
    old_time = path.stat().st_mtime if path.exists() else 1
    path.write_text("changed")
    os.utime(path, (old_time, old_time))
    run_resources()
    assert built == [component]
    assert not list((build.DESKTOP / ".build").iterdir())


def test_cache_checks_contents_permissions_and_manifest(build_repo):
    _, built = build_repo
    run_resources()
    built.clear()
    output = build.DESKTOP / "resources" / "backend" / "content"
    output.write_text("corrupted")
    run_resources()
    assert built == ["backend"]
    if os.name != "nt":
        built.clear()
        output.chmod(0o755)
        run_resources()
        assert built == ["backend"]
    built.clear()
    (build.DESKTOP / "resources" / ".build-manifest.json").write_text('{"frontend": null}')
    run_resources()
    assert set(built) == {"frontend", "backend", "agent-runtime", "seed"}


def test_runtime_and_platform_versions_invalidate_relevant_resources(build_repo, monkeypatch):
    _, built = build_repo
    run_resources()
    built.clear()
    monkeypatch.setattr(build.subprocess, "check_output", lambda command, **kwargs: f"{command[0]}-23.0.0")
    run_resources()
    assert set(built) == {"frontend", "agent-runtime"}
    built.clear()
    with patch.object(build.sys, "version", "different Python"):
        run_resources()
    assert built == ["backend"]
    built.clear()
    build.build_resources("npm", "node", "win32", "x64")
    assert set(built) == {"frontend", "backend", "agent-runtime"}


def test_build_script_changes_invalidate_all_resources(build_repo):
    root, built = build_repo
    run_resources()
    built.clear()
    (root / "tools" / "build_desktop.py").write_text("new build recipe")
    run_resources()
    assert set(built) == {"frontend", "backend", "agent-runtime", "seed"}


@pytest.mark.parametrize("failure", ["compile", "inputs_changed", "publish"])
def test_failed_build_preserves_previous_resources(build_repo, monkeypatch, failure):
    root, _ = build_repo
    run_resources()
    resources = build.DESKTOP / "resources"
    original = build.tree_hash(resources, resources)
    (root / "tools" / "build_desktop.py").write_text("new recipe")
    original_build, original_rename = build.build_resource, Path.rename

    def changed_build(name, staged, work, npm):
        if failure == "compile" and name == "backend":
            raise subprocess.CalledProcessError(1, "compile")
        original_build(name, staged, work, npm)
        if failure == "inputs_changed" and name == "backend":
            (root / "server" / "main.py").write_text("edited while compiling")

    def failed_rename(path, target):
        if failure == "publish" and path.name == "resources" and path.parent != build.DESKTOP:
            raise OSError("publish failed")
        return original_rename(path, target)

    monkeypatch.setattr(build, "build_resource", changed_build)
    monkeypatch.setattr(Path, "rename", failed_rename)
    with pytest.raises((subprocess.CalledProcessError, ValueError, OSError)):
        run_resources()
    assert build.tree_hash(resources, resources) == original
    assert not list((build.DESKTOP / ".build").iterdir())


def test_failed_publish_and_rollback_keep_recoverable_resources(build_repo, monkeypatch):
    root, _ = build_repo
    run_resources()
    resources = build.DESKTOP / "resources"
    original = build.tree_hash(resources, resources)
    (root / "server" / "main.py").write_text("changed")
    original_rename = Path.rename

    def failed_rename(path, target):
        if target == resources:
            raise OSError("publication and recovery blocked")
        return original_rename(path, target)

    monkeypatch.setattr(Path, "rename", failed_rename)
    with pytest.raises(OSError, match="preserved for recovery"):
        run_resources()
    previous = build.DESKTOP / ".build" / "previous-resources"
    assert build.tree_hash(previous, previous) == original


def symlink(link, target, *, directory=False):
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError:
        pytest.skip("Symlinks are unavailable for this test account")


def test_unsafe_cache_symlink_is_rebuilt_without_touching_target(build_repo, tmp_path):
    root, built = build_repo
    run_resources()
    built.clear()
    outside = root / "private-data"
    outside.write_text("private")
    content = build.DESKTOP / "resources" / "frontend" / "content"
    content.unlink()
    symlink(content, outside)
    run_resources()
    assert built == ["frontend"]
    assert outside.read_text() == "private"
    assert not content.is_symlink()


@pytest.mark.parametrize("name", [".build", "resources"])
def test_build_rejects_symlinked_managed_directory(build_repo, name):
    root, _ = build_repo
    outside = root / "private-data"
    outside.mkdir()
    (outside / "keep").write_text("private")
    symlink(build.DESKTOP / name, outside, directory=True)
    with pytest.raises(ValueError, match="regular build directory"):
        run_resources()
    assert (outside / "keep").read_text() == "private"


def test_build_rejects_symlinked_source(build_repo):
    root, _ = build_repo
    source = root / "frontend" / "src" / "app.ts"
    source.unlink()
    symlink(source, root / "requirements.txt")
    with pytest.raises(ValueError, match="source must not be a symlink"):
        run_resources()
    assert not (build.DESKTOP / "resources").exists()


def test_retention_keeps_two_versions_and_never_recurses_or_removes_unknown_files(tmp_path):
    for version in ("1.9.0", "1.10.0", "1.11.0"):
        for suffix in ("arm64.dmg", "x64.zip", "arm64.dmg.blockmap"):
            (tmp_path / f"Pensieve-{version}-{suffix}").write_text("installer")
        (tmp_path / f"Pensieve-Setup-{version}-x64.exe").write_text("installer")
    protected = [
        "backup.zip", "Pensieve-1.0.0-arm64.exe", "Pensieve-Setup-1.0.0-x64.dmg",
        "Pensieve-1.0.0-beta.1-arm64.zip", "builder-debug.yml",
    ]
    for filename in protected:
        (tmp_path / filename).write_text("keep")
    nested = tmp_path / "windows-1.0.0"
    nested.mkdir()
    (nested / "Pensieve-Setup-1.0.0-x64.exe").write_text("keep")
    app = tmp_path / "mac-arm64" / "Pensieve.app"
    app.mkdir(parents=True)
    removed = build.prune_installers(tmp_path, "1.11.0")
    assert len(removed) == 4
    assert all("-1.9.0-" in name for name in removed)
    assert all((tmp_path / name).exists() for name in protected)
    assert (nested / "Pensieve-Setup-1.0.0-x64.exe").exists()
    assert app.is_dir()
    assert build.prune_installers(tmp_path, "1.11.0") == []


def test_retention_requires_current_installer_and_preserves_symlinks(tmp_path):
    current = tmp_path / "Pensieve-1.3.0-arm64.dmg"
    old = tmp_path / "Pensieve-1.0.0-arm64.dmg"
    old.write_text("old")
    (tmp_path / "Pensieve-1.2.0-arm64.dmg").write_text("recent")
    (tmp_path / "Pensieve-1.3.0-arm64.dmg.blockmap").write_text("metadata only")
    assert build.prune_installers(tmp_path, "1.3.0") == []
    current.write_text("current")
    old.unlink()
    symlink(old, current)
    assert build.prune_installers(tmp_path, "1.3.0") == []
    assert old.is_symlink()


@pytest.mark.parametrize("failure", ["pack", "verify", None])
def test_installers_pruned_only_after_successful_package_verification(build_repo, monkeypatch, failure):
    _, _ = build_repo
    (build.DESKTOP / "package.json").write_text(
        json.dumps({"version": "1.3.0", "description": "可持续决策标注台"}, ensure_ascii=False), encoding="utf-8"
    )
    read_text = Path.read_text
    # Simulate Windows' legacy default encoding even when this regression runs on macOS.
    monkeypatch.setattr(Path, "read_text", lambda path, **kwargs: read_text(path, **({"encoding": "cp1252"} | kwargs)))
    monkeypatch.setattr(build.sys, "argv", ["build_desktop.py", "--dist"])
    monkeypatch.setattr(build, "validate_target", lambda *args: ("darwin", "arm64"))
    monkeypatch.setattr(build.shutil, "which", lambda name: name)
    monkeypatch.setattr(build.subprocess, "check_output", lambda *args, **kwargs: "arm64")
    monkeypatch.setattr(build, "build_resources", lambda *args: None)
    events = []

    def step(name):
        events.append(name)
        if name == failure:
            raise subprocess.CalledProcessError(1, name)

    monkeypatch.setattr(build.subprocess, "run", lambda *args, **kwargs: step("pack"))
    monkeypatch.setattr(build, "verify_package", lambda *args: step("verify"))
    monkeypatch.setattr(build, "prune_installers", lambda *args: events.append("prune"))
    assert build.main() == (0 if failure is None else 1)
    assert events == (["pack", "verify", "prune"] if failure is None
                      else ["pack", "verify"] if failure == "verify" else ["pack"])


def test_thinking_graph_sources_invalidate_only_their_build_components(build_repo):
    root, built = build_repo
    (root / "server" / "thinking_graph.py").write_text("# v1\n")
    (root / "frontend" / "src" / "features" / "thinking").mkdir(parents=True, exist_ok=True)
    (root / "frontend" / "src" / "features" / "thinking" / "ThinkingGraphPane.tsx").write_text("// v1\n")
    run_resources()
    built.clear()

    (root / "server" / "thinking_graph.py").write_text("# v2\n")
    run_resources()
    assert built == ["backend"]
    built.clear()

    (root / "frontend" / "src" / "features" / "thinking" / "ThinkingGraphPane.tsx").write_text("// v2\n")
    run_resources()
    assert built == ["frontend"]


def _resolve_bash_bin() -> str:
    """在 Windows 上避开未安装 WSL 的 System32\\bash.exe stub，优先解析 Git Bash。"""
    import shutil
    import sys

    if sys.platform == "win32":
        candidates: list[Path] = []
        git_bin = shutil.which("git")
        if git_bin:
            git_root = Path(git_bin).resolve().parent.parent
            candidates.extend([git_root / "bin" / "bash.exe", git_root / "usr" / "bin" / "bash.exe"])
        for program_files in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
            if program_files:
                base = Path(program_files) / "Git"
                candidates.extend([base / "bin" / "bash.exe", base / "usr" / "bin" / "bash.exe"])
        for path in candidates:
            if path.is_file():
                return str(path)
    return shutil.which("bash") or "bash"


def test_backend_pyinstaller_bundles_server_contracts_data(tmp_path, monkeypatch):
    """回归验证：PyInstaller 打包后端时必须随包带上 server/contracts（否则打包版因缺少 android-sync-v1.openapi.json 启动即 FileNotFoundError）。"""
    captured: list[list[str]] = []

    def fake_run(command, **kwargs):
        captured.append(list(command))
        dist_dir = Path(command[command.index("--distpath") + 1]) / "pensieve-backend"
        dist_dir.mkdir(parents=True, exist_ok=True)
        (dist_dir / "pensieve-backend").write_text("stub", encoding="utf-8")

    monkeypatch.setattr(build.subprocess, "run", fake_run)
    staged = tmp_path / "staged"
    work = tmp_path / "work"
    staged.mkdir()
    work.mkdir()
    build.build_resource("backend", staged, work, "npm")
    assert len(captured) == 1
    cmd = captured[0]
    assert "--add-data" in cmd
    add_data_arg = cmd[cmd.index("--add-data") + 1]
    assert add_data_arg == f"{build.ROOT / 'server' / 'contracts'}{os.pathsep}server/contracts"


def test_hackathon_start_script_syntax_and_gpu_profiles():
    bash_bin = _resolve_bash_bin()
    primary_script = Path(__file__).resolve().parents[1] / "scripts" / "start_local_sglang.sh"
    script = Path(__file__).resolve().parents[1] / "scripts" / "hackathon_start.sh"
    assert primary_script.is_file()
    assert script.is_file()
    for candidate in (primary_script, script):
        syntax = subprocess.run([bash_bin, "-n", str(candidate)], capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert syntax.returncode == 0, syntax.stderr

    # AMD Radeon PRO W7900D (ROCm, RAM < 36GB): 启用 EAGLE + --ple-offload-backend file，严禁 flashinfer / fp8_e4m3 / --enable-mis
    rocm_env = {
        **os.environ,
        "PENSIEVE_GPU_BACKEND": "rocm",
        "PENSIEVE_AVAIL_RAM_GB": "28",
        "PENSIEVE_THINKING_MOCK": "0",
    }
    rocm_out = subprocess.run([bash_bin, str(script), "--dry-run"], env=rocm_env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert rocm_out.returncode == 0, rocm_out.stderr
    assert "--speculative-algorithm EAGLE" in rocm_out.stdout
    assert "--mem-fraction-static 0.74" in rocm_out.stdout
    assert "--ple-offload-backend file" in rocm_out.stdout
    assert "--mem-fraction-static 0.08" in rocm_out.stdout
    assert "flashinfer" not in rocm_out.stdout
    assert "--qsa-indexer-dtype" not in rocm_out.stdout
    assert "--enable-mis" not in rocm_out.stdout
    assert "--dllm-algorithm" not in rocm_out.stdout

    # NVIDIA CUDA (>96GB VRAM): 保留 fp8_e4m3 + flashinfer + --no-ple-offload-embedding
    cuda_env = {
        **os.environ,
        "PENSIEVE_GPU_BACKEND": "cuda",
        "PENSIEVE_AVAIL_RAM_GB": "64",
        "PENSIEVE_GPU_VRAM_GB": "140",
        "PENSIEVE_THINKING_MOCK": "0",
    }
    cuda_out = subprocess.run([bash_bin, str(script), "--dry-run"], env=cuda_env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert cuda_out.returncode == 0, cuda_out.stderr
    assert "--qsa-indexer-dtype fp8_e4m3" in cuda_out.stdout
    assert "--attention-backend flashinfer" in cuda_out.stdout
    assert "--no-ple-offload-embedding" in cuda_out.stdout
    assert "--ple-offload-backend file" not in cuda_out.stdout
    assert "--host 127.0.0.1" in cuda_out.stdout

    # 1) 显式 --profile local-12g + 跨机监听 PENSIEVE_BIND_HOST=0.0.0.0（RTX 4070 Super 12GB + RAM<36GB）
    local12g_env = {
        **os.environ,
        "PENSIEVE_GPU_BACKEND": "cuda",
        "PENSIEVE_GPU_VRAM_GB": "12",
        "PENSIEVE_AVAIL_RAM_GB": "20",
        "PENSIEVE_BIND_HOST": "0.0.0.0",
        "PENSIEVE_THINKING_MOCK": "0",
    }
    local12g_out = subprocess.run(
        [bash_bin, str(script), "--profile", "local-12g", "--dry-run"],
        env=local12g_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert local12g_out.returncode == 0, local12g_out.stderr
    assert "--model-path Qwen/Qwen3-0.6B" in local12g_out.stdout
    assert "--model-path Qwen/Qwen3-4B-FP8" in local12g_out.stdout
    assert "--mem-fraction-static 0.15" in local12g_out.stdout
    assert "--mem-fraction-static 0.65" in local12g_out.stdout
    assert "--reasoning-parser qwen3" in local12g_out.stdout
    assert "--context-length 16384" in local12g_out.stdout
    assert "--max-running-requests 8" in local12g_out.stdout
    assert local12g_out.stdout.count("--host 0.0.0.0") == 3
    for forbidden in (
        "--qsa-indexer-dtype",
        "fp8_e4m3",
        "--speculative-algorithm",
        "NEXTN",
        "EAGLE",
        "--ple-offload-backend",
        "--no-ple-offload-embedding",
        "--enable-mis",
        "--dllm-algorithm",
    ):
        assert forbidden not in local12g_out.stdout, f"local-12g 不应包含 {forbidden}"

    # 2) 自动探测 CUDA_VRAM_GB <= 16：未传 --profile 时自动切到 local-12g 平替档位
    auto12g_env = {
        **os.environ,
        "PENSIEVE_GPU_BACKEND": "cuda",
        "PENSIEVE_GPU_VRAM_GB": "12",
        "PENSIEVE_AVAIL_RAM_GB": "18",
        "PENSIEVE_THINKING_MOCK": "0",
    }
    auto12g_out = subprocess.run([bash_bin, str(script), "--dry-run"], env=auto12g_env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert auto12g_out.returncode == 0, auto12g_out.stderr
    assert "--model-path Qwen/Qwen3-4B-FP8" in auto12g_out.stdout
    assert "--reasoning-parser qwen3" in auto12g_out.stdout
    assert "--mem-fraction-static 0.15" in auto12g_out.stdout
    assert "--mem-fraction-static 0.65" in auto12g_out.stdout
    assert "--qsa-indexer-dtype" not in auto12g_out.stdout
    assert "--speculative-algorithm" not in auto12g_out.stdout
    assert "--ple-offload-backend" not in auto12g_out.stdout

    # 3) 显式指定 Qwen3 主模型（如 Qwen/Qwen3-8B-AWQ）+ 本地权重 served-model-name：同样禁用 Qwen4 专属参数
    qwen3_main_env = {
        **os.environ,
        "PENSIEVE_GPU_BACKEND": "cuda",
        "PENSIEVE_GPU_VRAM_GB": "24",
        "PENSIEVE_AVAIL_RAM_GB": "24",
        "PENSIEVE_MAIN_MODEL": "/models/Qwen3-8B-AWQ",
        "PENSIEVE_MAIN_SERVED_NAME": "Qwen/Qwen3-8B-AWQ",
        "PENSIEVE_DECISION_MODEL": "/models/Qwen3-0.6B",
        "PENSIEVE_DECISION_SERVED_NAME": "Qwen/Qwen3-0.6B",
        "PENSIEVE_THINKING_MOCK": "0",
    }
    qwen3_out = subprocess.run([bash_bin, str(script), "--dry-run"], env=qwen3_main_env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert qwen3_out.returncode == 0, qwen3_out.stderr
    assert "--served-model-name Qwen/Qwen3-8B-AWQ" in qwen3_out.stdout
    assert "--served-model-name Qwen/Qwen3-0.6B" in qwen3_out.stdout
    assert "--reasoning-parser qwen3" in qwen3_out.stdout
    assert "--context-length 16384" in qwen3_out.stdout
    assert "--qsa-indexer-dtype" not in qwen3_out.stdout
    assert "--speculative-algorithm" not in qwen3_out.stdout
    assert "--ple-offload-backend" not in qwen3_out.stdout
    assert "--no-ple-offload-embedding" not in qwen3_out.stdout

    # 4) WSL2 4070S 一键部署与验收脚本语法及 --dry-run 检查
    wsl_script = Path(__file__).resolve().parents[1] / "scripts" / "setup_wsl_4070s.sh"
    assert wsl_script.is_file()
    wsl_syntax = subprocess.run([bash_bin, "-n", str(wsl_script)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert wsl_syntax.returncode == 0, wsl_syntax.stderr
    wsl_dry = subprocess.run([bash_bin, str(wsl_script), "--dry-run"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert wsl_dry.returncode == 0, wsl_dry.stderr
    assert "--served-model-name Qwen/Qwen3-0.6B" in wsl_dry.stdout
    assert "--served-model-name Qwen/Qwen3-4B-FP8" in wsl_dry.stdout
    assert "--mem-fraction-static 0.15" in wsl_dry.stdout
    assert "--mem-fraction-static 0.62" in wsl_dry.stdout
    assert "--reasoning-parser qwen3" in wsl_dry.stdout
    assert "--qsa-indexer-dtype" not in wsl_dry.stdout
    assert "--ple-offload-backend" not in wsl_dry.stdout

    # 5) M3 回归：--dry-run 日志必须脱敏 --admin-api-key，严禁明文打印密钥
    secret_env = {
        **local12g_env,
        "PENSIEVE_SGLANG_ADMIN_API_KEY": "super-secret-admin-key-12345",
    }
    secret_dry = subprocess.run(
        [bash_bin, str(primary_script), "--profile", "local-12g", "--dry-run"],
        env=secret_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert secret_dry.returncode == 0, secret_dry.stderr
    assert "super-secret-admin-key-12345" not in secret_dry.stdout
    assert "--admin-api-key <REDACTED>" in secret_dry.stdout

    # 6) Colab 48GB+Triton 模拟档位 (colab-w7900d-sim)：在 80GB/96GB 大卡上自动折算 <=48GB 静态显存并禁用 NVIDIA 专属算子
    colab_g4_env = {
        **os.environ,
        "PENSIEVE_GPU_BACKEND": "cuda",
        "PENSIEVE_GPU_VRAM_GB": "96",
        "PENSIEVE_AVAIL_RAM_GB": "120",
        "PENSIEVE_MAIN_MODEL": "/content/models/Qwen4-35B-A3B-INT4",
        "PENSIEVE_MAIN_SERVED_NAME": "Qwen4-35B-A3B",
        "PENSIEVE_DECISION_MODEL": "/content/models/Qwen--Qwen3-0.6B",
        "PENSIEVE_DECISION_SERVED_NAME": "Qwen/Qwen3-0.6B",
        "PENSIEVE_SPEC_ALGO": "NEXTN",
        "PENSIEVE_SPEC_STEPS": "4",
        "PENSIEVE_SPEC_DRAFT_TOKENS": "6",
        "PENSIEVE_PLE_OFFLOAD_BACKEND": "file",
        "PENSIEVE_THINKING_MOCK": "0",
    }
    colab_g4_out = subprocess.run(
        [bash_bin, str(primary_script), "--profile", "colab-w7900d-sim", "--dry-run"],
        env=colab_g4_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert colab_g4_out.returncode == 0, colab_g4_out.stderr
    assert "colab-w7900d-sim" in colab_g4_out.stdout
    # 96GB 卡折算至 48GB：0.08 * 48 / 96 = 0.04；0.74 * 48 / 96 = 0.37
    assert "--mem-fraction-static 0.04" in colab_g4_out.stdout
    assert "--mem-fraction-static 0.37" in colab_g4_out.stdout
    assert "--attention-backend triton" in colab_g4_out.stdout
    assert "--disable-cuda-graph" in colab_g4_out.stdout
    assert "--speculative-algorithm NEXTN" in colab_g4_out.stdout
    assert "--speculative-num-steps 4" in colab_g4_out.stdout
    assert "--speculative-num-draft-tokens 6" in colab_g4_out.stdout
    assert "--ple-offload-backend file" in colab_g4_out.stdout
    for forbidden_sim in ("flashinfer", "--qsa-indexer-dtype", "--no-ple-offload-embedding", "--enable-mis"):
        assert forbidden_sim not in colab_g4_out.stdout, f"colab-w7900d-sim 不应包含 {forbidden_sim}"

    # 7) Colab 48GB+Triton 同场对比 DaisyRose-27B（80GB A100 折算为 0.05 / 0.44 + triton + qwen3 parser，禁用 Qwen4 PLE/投机）
    colab_daisy_env = {
        **os.environ,
        "PENSIEVE_GPU_BACKEND": "cuda",
        "PENSIEVE_GPU_VRAM_GB": "80",
        "PENSIEVE_AVAIL_RAM_GB": "80",
        "PENSIEVE_MAIN_MODEL": "/content/models/RadixArk--DaisyRose-27B",
        "PENSIEVE_MAIN_SERVED_NAME": "RadixArk/DaisyRose-27B",
        "PENSIEVE_THINKING_MOCK": "0",
    }
    colab_daisy_out = subprocess.run(
        [bash_bin, str(primary_script), "--profile", "colab-w7900d-sim", "--dry-run"],
        env=colab_daisy_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert colab_daisy_out.returncode == 0, colab_daisy_out.stderr
    assert "--mem-fraction-static 0.05" in colab_daisy_out.stdout
    assert "--mem-fraction-static 0.44" in colab_daisy_out.stdout
    assert "--attention-backend triton" in colab_daisy_out.stdout
    assert "--disable-cuda-graph" in colab_daisy_out.stdout
    assert "--reasoning-parser qwen3" in colab_daisy_out.stdout
    assert "--speculative-algorithm" not in colab_daisy_out.stdout
    assert "--ple-offload-backend" not in colab_daisy_out.stdout

    # 8) Track A-2：ROCm RDNA3 (gfx1100) 4 个可选环境变量开关（默认零退化，显式开启准确生效且无重复 --attention-backend）
    rocm_default_out = subprocess.run(
        [bash_bin, str(primary_script), "--profile", "rocm-w7900d", "--dry-run"],
        env={**rocm_env},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert rocm_default_out.returncode == 0, rocm_default_out.stderr
    assert "ROCM_ENV:" not in rocm_default_out.stdout
    assert "--attention-backend" not in rocm_default_out.stdout
    assert "--disable-cuda-graph" not in rocm_default_out.stdout

    rocm_knobs_env = {
        **rocm_env,
        "PENSIEVE_ROCM_DISABLE_AITER": "1",
        "PENSIEVE_ROCM_DISABLE_FUSED_MLA": "1",
        "PENSIEVE_ATTENTION_BACKEND": "triton",
        "PENSIEVE_DISABLE_CUDA_GRAPH": "1",
    }
    rocm_knobs_out = subprocess.run(
        [bash_bin, str(primary_script), "--profile", "rocm-w7900d", "--dry-run"],
        env=rocm_knobs_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert rocm_knobs_out.returncode == 0, rocm_knobs_out.stderr
    assert "SGLANG_USE_AITER=0" in rocm_knobs_out.stdout
    assert "AITER_ENABLE=0" in rocm_knobs_out.stdout
    assert "SGLANG_ROCM_FUSED_DECODE_MLA=0" in rocm_knobs_out.stdout
    assert "SGLANG_DISABLE_FUSED_MLA=1" in rocm_knobs_out.stdout
    assert rocm_knobs_out.stdout.count("--attention-backend") == 1
    assert "--attention-backend triton" in rocm_knobs_out.stdout
    assert "--disable-cuda-graph" in rocm_knobs_out.stdout


def test_colab_rehearsal_script_syntax_bundle_privacy_and_dry_runs(tmp_path):
    """回归验证：scripts/colab_rehearsal.sh 语法正确、git archive 打包通过零隐私审计、各阶段 dry-run 参数脱敏且对齐。"""
    import tarfile

    bash_bin = _resolve_bash_bin()
    rehearsal_script = Path(__file__).resolve().parents[1] / "scripts" / "colab_rehearsal.sh"
    assert rehearsal_script.is_file()

    syntax = subprocess.run([bash_bin, "-n", str(rehearsal_script)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert syntax.returncode == 0, syntax.stderr

    bundle_tar = tmp_path / "pensieve-colab.tar.gz"
    bundle_res = subprocess.run(
        [bash_bin, str(rehearsal_script), "bundle", "--output", str(bundle_tar)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert bundle_res.returncode == 0, bundle_res.stderr
    assert bundle_tar.is_file()
    with tarfile.open(bundle_tar, "r:gz") as tf:
        names = tf.getnames()
    assert "scripts/start_local_sglang.sh" in names
    assert "scripts/colab_rehearsal.sh" in names
    assert "seed/thinking_benchmark_replay.jsonl" in names
    assert "data/seed/gateway_anchor_cases.jsonl" in names
    for entry in names:
        assert not entry.startswith(".local/")
        assert entry != ".env"
        assert not entry.endswith(".db")
        assert not entry.endswith("hot-update-private.pem")

    # exec-stage --dry-run 必须对 HF_TOKEN 等敏感环境变量脱敏
    exec_dry = subprocess.run(
        [
            bash_bin,
            str(rehearsal_script),
            "exec-stage",
            "-s",
            "sim-g4",
            "stage-models",
            "--env",
            "HF_TOKEN=hf_secret_token_999",
            "--env",
            "PENSIEVE_MAIN_REPO=Chungulus/Qwen4-35B-A3B-GPTQ-INT4-G128",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert exec_dry.returncode == 0, exec_dry.stderr
    assert "hf_secret_token_999" not in exec_dry.stdout
    assert "HF_TOKEN=<REDACTED>" in exec_dry.stdout

    # vm-bench-3ab 与 vm-tune-3c dry-run 链路验证
    bench_dry = subprocess.run(
        [
            bash_bin,
            str(rehearsal_script),
            "vm-bench-3ab",
            "--main-repo",
            "Chungulus/Qwen4-35B-A3B-GPTQ-INT4-G128",
            "--sgl-eval-task",
            "mmlu",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert bench_dry.returncode == 0, bench_dry.stderr
    assert "colab-w7900d-sim" in bench_dry.stdout
    assert "dry-run-admin-token" not in bench_dry.stdout

    tune_dry = subprocess.run(
        [bash_bin, str(rehearsal_script), "vm-tune-3c", "--steps", "40", "--dry-run"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert tune_dry.returncode == 0, tune_dry.stderr
    assert "finetune_decision_gateway.py" in tune_dry.stdout
    assert "--hot-reload" in tune_dry.stdout


def test_desktop_and_web_icon_suite_formats_and_package_wiring():
    """回归验证：桌面端（macOS .icns / Windows .ico / 1024 PNG / SVG）与网页 Favicon 均为统一 Pensieve 图标格式，无旧项目 L 图标残留。"""
    import struct

    root = Path(__file__).resolve().parents[1]
    desktop_dir = root / "clients" / "desktop"
    build_dir = desktop_dir / "build"
    pkg = json.loads((desktop_dir / "package.json").read_text(encoding="utf-8"))
    assert pkg["build"]["mac"]["icon"] == "build/icon.icns"
    assert pkg["build"]["win"]["icon"] == "build/icon.ico"
    extra_targets = {item["to"]: item["from"] for item in pkg["build"]["extraResources"]}
    assert extra_targets.get("icons/icon.png") == "build/icon.png"
    assert extra_targets.get("icons/icon.ico") == "build/icon.ico"
    assert extra_targets.get("icons/icon.icns") == "build/icon.icns"
    assert extra_targets.get("icons/icon-light.png") == "build/icon-light.png"
    assert extra_targets.get("icons/icon-light.ico") == "build/icon-light.ico"
    assert extra_targets.get("icons/icon-light.icns") == "build/icon-light.icns"

    # 1) 1024x1024 32-bit RGBA PNG masters (dark default + light variant)
    for png_name in ("icon.png", "icon-light.png"):
        png_data = (build_dir / png_name).read_bytes()
        assert png_data[:8] == b"\x89PNG\r\n\x1a\n"
        assert png_data[12:16] == b"IHDR"
        width, height, bit_depth, color_type = struct.unpack(">IIBB", png_data[16:26])
        assert (width, height, bit_depth, color_type) == (1024, 1024, 8, 6)

    # 2) Apple .icns multi-resolution containers (16x16 through 512x512@2x)
    for icns_name in ("icon.icns", "icon-light.icns"):
        icns_bytes = (build_dir / icns_name).read_bytes()
        assert icns_bytes[:4] == b"icns"
        total_len = struct.unpack(">I", icns_bytes[4:8])[0]
        assert total_len == len(icns_bytes)
        offset = 8
        chunk_tags: set[bytes] = set()
        while offset < total_len:
            tag = icns_bytes[offset : offset + 4]
            clen = struct.unpack(">I", icns_bytes[offset + 4 : offset + 8])[0]
            payload = icns_bytes[offset + 8 : offset + clen]
            assert payload[:8] == b"\x89PNG\r\n\x1a\n"
            chunk_tags.add(tag)
            offset += clen
        assert {"icp4", "ic11", "icp5", "ic12", "ic07", "ic13", "ic08", "ic14", "ic09", "ic10"} <= {
            t.decode("ascii") for t in chunk_tags
        }

    # 3) Windows .ico multi-resolution containers (16, 24, 32, 48, 64, 128, 256)
    for ico_name in ("icon.ico", "icon-light.ico"):
        ico_bytes = (build_dir / ico_name).read_bytes()
        reserved, ico_type, count = struct.unpack("<HHH", ico_bytes[:6])
        assert (reserved, ico_type, count) == (0, 1, 7)
        seen_dims: list[int] = []
        for idx in range(count):
            entry = ico_bytes[6 + idx * 16 : 6 + (idx + 1) * 16]
            w_byte, h_byte, _pal, _res, _planes, bpp, size_bytes, data_offset = struct.unpack("<BBBBHHII", entry)
            dim = 256 if w_byte == 0 else w_byte
            assert (256 if h_byte == 0 else h_byte) == dim
            assert bpp == 32
            frame = ico_bytes[data_offset : data_offset + size_bytes]
            assert frame[:8] == b"\x89PNG\r\n\x1a\n"
            seen_dims.append(dim)
        assert seen_dims == [16, 24, 32, 48, 64, 128, 256]

    # 4) Dark + Light Master SVGs, Favicon SVGs, Plugin Logo SVGs, and index.html single-source checks
    from tools import build_icons

    master_svg = (build_dir / "icon.svg").read_text(encoding="utf-8")
    master_light_svg = (build_dir / "icon-light.svg").read_text(encoding="utf-8")
    favicon_svg = (root / "frontend" / "public" / "favicon.svg").read_text(encoding="utf-8")
    favicon_light_svg = (root / "frontend" / "public" / "favicon-light.svg").read_text(encoding="utf-8")
    index_html = (root / "frontend" / "index.html").read_text(encoding="utf-8")
    agy_logo = (root / "plugins" / "antigravity" / "assets" / "logo.svg").read_text(encoding="utf-8")
    codex_logo = (root / "plugins" / "codex" / "assets" / "logo.svg").read_text(encoding="utf-8")
    assert master_svg == build_icons.MASTER_ICON_SVG
    assert master_light_svg == build_icons.MASTER_ICON_LIGHT_SVG
    assert favicon_svg == build_icons.FAVICON_SVG
    assert favicon_light_svg == build_icons.FAVICON_LIGHT_SVG
    assert agy_logo == build_icons.PLUGIN_LOGO_SVG
    assert codex_logo == build_icons.PLUGIN_LOGO_SVG
    for doc in (master_svg, master_light_svg, favicon_svg, favicon_light_svg, agy_logo, codex_logo, index_html):
        assert "#2c55df" not in doc.lower()
        assert "#362d6e" not in doc.lower()
        assert "#4f46e5" not in doc.lower()
    for svg_doc in (master_svg, favicon_svg, agy_logo, codex_logo):
        assert "#2dd4bf" in svg_doc.lower()  # pure solid jade liquid meniscus (dark)
        assert "#fbbf24" in svg_doc.lower()  # warm amber apex node (dark)
    for light_svg in (master_light_svg, favicon_light_svg):
        assert "#0d9488" in light_svg.lower()  # pure solid jade liquid meniscus (light)
        assert "#d97706" in light_svg.lower()  # warm amber apex node (light)
        assert "#fdfbf6" in light_svg.lower()  # warm linen background
    assert "M9 8v16h14v-5h-9V8z" not in favicon_svg

    # 5) Pixel-level non-overlap verification on BOTH dark & light 1024x1024 PNGs along x=512:
    #    Trunk -> clean background gap -> Pure Solid Jade Meniscus -> clean background gap -> Basin
    import zlib as _zlib

    def decode_pixel_at_512(png_raw: bytes, y_row: int) -> tuple[int, int, int, int]:
        idat_chunks: list[bytes] = []
        p_off = 8
        while p_off < len(png_raw):
            c_len = struct.unpack(">I", png_raw[p_off : p_off + 4])[0]
            c_tag = png_raw[p_off + 4 : p_off + 8]
            if c_tag == b"IDAT":
                idat_chunks.append(png_raw[p_off + 8 : p_off + 8 + c_len])
            p_off += 12 + c_len
        raw_scanlines = _zlib.decompress(b"".join(idat_chunks))
        row_stride = 1 + 1024 * 4  # filter_type=0 + RGBA
        assert raw_scanlines[y_row * row_stride] == 0, "expected filter type 0 scanline"
        base = y_row * row_stride + 1 + 512 * 4
        return (
            raw_scanlines[base],
            raw_scanlines[base + 1],
            raw_scanlines[base + 2],
            raw_scanlines[base + 3],
        )

    # Dark icon.png: ivory trunk -> dark gap -> bright jade meniscus -> dark gap -> ivory basin
    dark_png = (build_dir / "icon.png").read_bytes()
    tr_r, tr_g, tr_b, tr_a = decode_pixel_at_512(dark_png, 640)
    g1_r, g1_g, g1_b, g1_a = decode_pixel_at_512(dark_png, 674)
    lq_r, lq_g, lq_b, lq_a = decode_pixel_at_512(dark_png, 700)
    g2_r, g2_g, g2_b, g2_a = decode_pixel_at_512(dark_png, 727)
    bs_r, bs_g, bs_b, bs_a = decode_pixel_at_512(dark_png, 775)
    assert tr_a == 255 and tr_r > 235 and tr_g > 235 and tr_b > 225
    assert g1_a == 255 and g1_r < 35 and g1_g < 40 and g1_b < 40
    assert lq_a == 255 and lq_r < 60 and lq_g > 200 and lq_b > 180
    assert g2_a == 255 and g2_r < 35 and g2_g < 40 and g2_b < 40
    assert bs_a == 255 and bs_r > 225 and bs_g > 225 and bs_b > 215

    # Light icon-light.png: charcoal trunk -> warm linen gap -> pure jade meniscus -> warm linen gap -> charcoal basin
    light_png = (build_dir / "icon-light.png").read_bytes()
    ltr_r, ltr_g, ltr_b, ltr_a = decode_pixel_at_512(light_png, 640)
    lg1_r, lg1_g, lg1_b, lg1_a = decode_pixel_at_512(light_png, 674)
    llq_r, llq_g, llq_b, llq_a = decode_pixel_at_512(light_png, 700)
    lg2_r, lg2_g, lg2_b, lg2_a = decode_pixel_at_512(light_png, 727)
    lbs_r, lbs_g, lbs_b, lbs_a = decode_pixel_at_512(light_png, 775)
    assert ltr_a == 255 and ltr_r < 45 and ltr_g < 50 and ltr_b < 50
    assert lg1_a == 255 and lg1_r > 225 and lg1_g > 218 and lg1_b > 200
    assert llq_a == 255 and llq_r < 35 and llq_g > 135 and llq_b > 120
    assert lg2_a == 255 and lg2_r > 225 and lg2_g > 218 and lg2_b > 200
    assert lbs_a == 255 and lbs_r < 55 and lbs_g < 60 and lbs_b < 60


def test_qwen4_sglang_launch_contracts_ple_parser_and_sm80_qsa():
    """回归验证 SGLang 1.0+ Qwen4-35B-A3B 真机启动契约：
    1. Qwen4 主模型必须携带 --trust-remote-code 与 --reasoning-parser qwen4（启用 Qwen4Tokenizer 与 ReasonerGrammarBackend 分离 </think> 特殊 token）；
    2. <=96GB 显存（含 ROCm W7900D、Colab 40G/80G 模拟档、A100/RTX5090）必须显式附带 --ple-offload-embedding，防止 SGLang memory_hook 在 --ple-offload-backend file 或非 BF16 量化模型下报错/显存溢出；
    3. SM80/SM86/SM89（如 A100 compute_cap=8.0）在 cuda-qwen4 档位自动规避仅支持 SM90+ 的 --qsa-indexer-dtype fp8_e4m3；
    4. 40GB A100 跑 colab-w7900d-sim 时自动校准 :30001 mem_fraction=0.06、:30000 mem_fraction=0.74，预留 >=5GB 显存余量；
    5. local-12g 与 qwen3-compat 平替档保持零污染（不带 --ple-offload-embedding 或 --reasoning-parser qwen4）。
    """
    bash_bin = _resolve_bash_bin()
    script = Path(__file__).resolve().parents[1] / "scripts" / "start_local_sglang.sh"

    # 1) Colab 40GB A100 (SM80) + colab-w7900d-sim
    colab_a100_40g_env = {
        **os.environ,
        "PENSIEVE_GPU_BACKEND": "cuda",
        "PENSIEVE_GPU_VRAM_GB": "40",
        "PENSIEVE_CUDA_COMPUTE_CAP": "8.0",
        "PENSIEVE_AVAIL_RAM_GB": "80",
        "PENSIEVE_MAIN_MODEL": "/content/models/Tech2wild--Qwen4-35B-A3B-W4A16-FP8PLE",
        "PENSIEVE_MAIN_SERVED_NAME": "Qwen4-35B-A3B",
        "PENSIEVE_DECISION_MODEL": "/content/models/Qwen--Qwen3-0.6B",
        "PENSIEVE_DECISION_SERVED_NAME": "Qwen/Qwen3-0.6B",
        "PENSIEVE_THINKING_MOCK": "0",
    }
    sim40 = subprocess.run(
        [bash_bin, str(script), "--profile", "colab-w7900d-sim", "--dry-run"],
        env=colab_a100_40g_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert sim40.returncode == 0, sim40.stderr
    assert "--trust-remote-code" in sim40.stdout
    assert "--reasoning-parser qwen4" in sim40.stdout
    assert "--ple-offload-embedding" in sim40.stdout
    assert "--no-ple-offload-embedding" not in sim40.stdout
    assert "--attention-backend triton" in sim40.stdout
    assert "--mem-fraction-static 0.06" in sim40.stdout
    assert "--mem-fraction-static 0.88" in sim40.stdout
    assert "--qsa-indexer-dtype" not in sim40.stdout

    # 2) ROCm W7900D (RAM < 36GB)：--ple-offload-backend file 必须同时配对 --ple-offload-embedding
    rocm_low_ram_env = {
        **os.environ,
        "PENSIEVE_GPU_BACKEND": "rocm",
        "PENSIEVE_AVAIL_RAM_GB": "28",
        "PENSIEVE_THINKING_MOCK": "0",
    }
    rocm_res = subprocess.run(
        [bash_bin, str(script), "--profile", "rocm-w7900d", "--dry-run"],
        env=rocm_low_ram_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert rocm_res.returncode == 0, rocm_res.stderr
    assert "--trust-remote-code" in rocm_res.stdout
    assert "--reasoning-parser qwen4" in rocm_res.stdout
    assert "--ple-offload-embedding" in rocm_res.stdout
    assert "--ple-offload-backend file" in rocm_res.stdout

    # 3) CUDA A100 80GB (SM80, auto -> cuda-qwen4)：不得注入 SM90+ 专属 --qsa-indexer-dtype fp8_e4m3
    cuda_a100_80g_env = {
        **os.environ,
        "PENSIEVE_GPU_BACKEND": "cuda",
        "PENSIEVE_GPU_VRAM_GB": "80",
        "PENSIEVE_CUDA_COMPUTE_CAP": "8.0",
        "PENSIEVE_AVAIL_RAM_GB": "80",
        "PENSIEVE_THINKING_MOCK": "0",
    }
    cuda80 = subprocess.run(
        [bash_bin, str(script), "--dry-run"],
        env=cuda_a100_80g_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert cuda80.returncode == 0, cuda80.stderr
    assert "--trust-remote-code" in cuda80.stdout
    assert "--reasoning-parser qwen4" in cuda80.stdout
    assert "--ple-offload-embedding" in cuda80.stdout
    assert "--qsa-indexer-dtype fp8_e4m3" not in cuda80.stdout

    # 4) local-12g 保持零污染
    local12_env = {
        **os.environ,
        "PENSIEVE_GPU_BACKEND": "cuda",
        "PENSIEVE_GPU_VRAM_GB": "12",
        "PENSIEVE_CUDA_COMPUTE_CAP": "8.9",
        "PENSIEVE_AVAIL_RAM_GB": "24",
        "PENSIEVE_THINKING_MOCK": "0",
    }
    local12 = subprocess.run(
        [bash_bin, str(script), "--profile", "local-12g", "--dry-run"],
        env=local12_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert local12.returncode == 0, local12.stderr
    assert "--reasoning-parser qwen3" in local12.stdout
    assert "--reasoning-parser qwen4" not in local12.stdout
    assert "--ple-offload-embedding" not in local12.stdout


def test_qwen4_profile_caps_decision_gateway_cuda_graphs_and_enables_metrics(tmp_path):
    """回归验证（40GB A100 真机冷启动超时缺陷修复）：
    当主模型为 Qwen4-35B-A3B（colab-w7900d-sim 或 cuda-qwen4）且 SGLang 1.0+ 支持
    --disable-prefill-cuda-graph 与 --cuda-graph-max-bs-decode 时，:30001 决策网关必须自动携带该两项参数，
    防止 40GB+ 大显存下 :30001 捕获 bs=1..128 + prefill CUDA Graph 耗时 >180s 超时并多占 ~1.5GiB 显存；
    同时 :30000 主模型自动开启 --enable-metrics 暴露 Prometheus 缓存与投机解码指标。
    """
    bash_bin = _resolve_bash_bin()
    script = Path(__file__).resolve().parents[1] / "scripts" / "start_local_sglang.sh"

    fake_py = tmp_path / "fake_sglang_py.sh"
    fake_py.write_text(
        "#!/usr/bin/env bash\n"
        "if [[ \"$*\" == *\"--help\"* ]]; then\n"
        "  echo \"usage: launch_server [--disable-decode-cuda-graph] [--disable-prefill-cuda-graph] [--cuda-graph-max-bs-decode N] [--enable-cache-report] [--enable-metrics] [--enable-strict-thinking] [--admin-api-key K]\"\n"
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_py.chmod(0o755)

    env = {
        **os.environ,
        "PENSIEVE_SGLANG_PYTHON": str(fake_py),
        "PENSIEVE_GPU_BACKEND": "cuda",
        "PENSIEVE_GPU_VRAM_GB": "40",
        "PENSIEVE_CUDA_COMPUTE_CAP": "8.0",
        "PENSIEVE_AVAIL_RAM_GB": "80",
        "PENSIEVE_MAIN_MODEL": "/content/models/Tech2wild--Qwen4-35B-A3B-W4A16-FP8PLE",
        "PENSIEVE_MAIN_SERVED_NAME": "Qwen4-35B-A3B",
        "PENSIEVE_DECISION_MODEL": "/content/models/Qwen--Qwen3-0.6B",
        "PENSIEVE_DECISION_SERVED_NAME": "Qwen/Qwen3-0.6B",
        "PENSIEVE_THINKING_MOCK": "0",
    }
    res = subprocess.run(
        [bash_bin, str(script), "--profile", "colab-w7900d-sim", "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert res.returncode == 0, res.stderr
    dec_line = next(ln for ln in res.stdout.splitlines() if ln.startswith("[DRY-RUN] DECISION_CMD:"))
    main_line = next(ln for ln in res.stdout.splitlines() if ln.startswith("[DRY-RUN] MAIN_CMD:"))
    assert "--disable-prefill-cuda-graph" in dec_line
    assert "--cuda-graph-max-bs-decode 8" in dec_line
    assert "--enable-strict-thinking" not in dec_line
    assert "--enable-metrics" in main_line
    assert "--enable-strict-thinking" in main_line
    # SGLang 1.0+ 已移除 --disable-cuda-graph，必须自动升级为 --disable-decode-cuda-graph + --disable-prefill-cuda-graph
    assert "--disable-cuda-graph" not in main_line
    assert "--disable-decode-cuda-graph" in main_line
    assert "--disable-prefill-cuda-graph" in main_line
    assert "--cuda-graph-max-bs-decode" not in main_line

    # ROCm W7900D H0-d 开关 PENSIEVE_DISABLE_CUDA_GRAPH=1 在 SGLang 1.0+ 下同样必须升级为新双参数
    rocm_sgl1_res = subprocess.run(
        [bash_bin, str(script), "--profile", "rocm-w7900d", "--dry-run"],
        env={
            **os.environ,
            "PENSIEVE_SGLANG_PYTHON": str(fake_py),
            "PENSIEVE_GPU_BACKEND": "rocm",
            "PENSIEVE_AVAIL_RAM_GB": "28",
            "PENSIEVE_DISABLE_CUDA_GRAPH": "1",
            "PENSIEVE_THINKING_MOCK": "0",
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert rocm_sgl1_res.returncode == 0, rocm_sgl1_res.stderr
    rocm_main = next(ln for ln in rocm_sgl1_res.stdout.splitlines() if ln.startswith("[DRY-RUN] MAIN_CMD:"))
    assert "--disable-cuda-graph" not in rocm_main
    assert "--disable-decode-cuda-graph" in rocm_main
    assert "--disable-prefill-cuda-graph" in rocm_main


def test_40gb_qwen4_mem_fraction_calibration_and_minimal_path_node_discovery(tmp_path, monkeypatch):
    """回归验证（40GB A100 Mamba/KV 池启动 OOM 缺陷 + 极简 PATH 下 Pi Runtime Node 探测）：
    1. 40GB 卡（<=42GB）运行 Qwen4-35B-A3B (23.62GB 主权重 + 2.33GB MTP 草稿层 + :30001 3.6GB) 时，
       旧 0.74 静态显存比例仅剩 0.12GB 导致 max_mamba_cache_size=-3 启动崩溃；
       校准后 colab-w7900d-sim 与 cuda-qwen4 在 <=42GB Qwen4 下必须输出 :30001 0.06 / :30000 0.88，
       而 80GB/96GB/140GB 大卡及 Qwen3 兼容档保持原比例零退化。
    2. 当非登录 SSH / 守护进程 PATH 不含 /tools/node/bin 时，resolve_node_bin 必须能回退命中可执行 node。
    """
    bash_bin = _resolve_bash_bin()
    script = Path(__file__).resolve().parents[1] / "scripts" / "start_local_sglang.sh"

    base_40g_env = {
        **os.environ,
        "PENSIEVE_GPU_BACKEND": "cuda",
        "PENSIEVE_GPU_VRAM_GB": "40",
        "PENSIEVE_CUDA_COMPUTE_CAP": "8.0",
        "PENSIEVE_AVAIL_RAM_GB": "80",
        "PENSIEVE_MAIN_MODEL": "/content/models/Tech2wild--Qwen4-35B-A3B-W4A16-FP8PLE",
        "PENSIEVE_MAIN_SERVED_NAME": "Qwen4-35B-A3B",
        "PENSIEVE_DECISION_MODEL": "/content/models/Qwen--Qwen3-0.6B",
        "PENSIEVE_DECISION_SERVED_NAME": "Qwen/Qwen3-0.6B",
        "PENSIEVE_THINKING_MOCK": "0",
    }
    for prof in ("colab-w7900d-sim", "cuda-qwen4"):
        out = subprocess.run(
            [bash_bin, str(script), "--profile", prof, "--dry-run"],
            env=base_40g_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert out.returncode == 0, out.stderr
        dec_line = next(ln for ln in out.stdout.splitlines() if ln.startswith("[DRY-RUN] DECISION_CMD:"))
        main_line = next(ln for ln in out.stdout.splitlines() if ln.startswith("[DRY-RUN] MAIN_CMD:"))
        assert "--mem-fraction-static 0.06" in dec_line, f"{prof} 40GB DECISION_CMD expected 0.06, got: {dec_line}"
        assert "--mem-fraction-static 0.88" in main_line, f"{prof} 40GB MAIN_CMD expected 0.88, got: {main_line}"
        if prof == "colab-w7900d-sim":
            assert "--attention-backend triton" in dec_line, f"colab-w7900d-sim DECISION_CMD must also force triton (avoiding flashinfer ninja JIT): {dec_line}"

    from server import agent_runtime

    fake_node_dir = tmp_path / "colab_tools_node" / "bin"
    fake_node_dir.mkdir(parents=True)
    fake_node = fake_node_dir / "node"
    fake_node.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    fake_node.chmod(0o755)

    monkeypatch.delenv("PENSIEVE_NODE_BIN", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "empty_bin"))
    resolved = agent_runtime.resolve_node_bin(fallback_candidates=(str(fake_node),))
    assert resolved == str(fake_node)


def test_qwen4_fp8_ple_triton_shim_e4m3fn_256_bit_exact_and_arch_gate(tmp_path):
    """回归验证（40GB A100 SM80 与 W7900D RDNA3 gfx1100 真机 FP8 PLE Triton 编译崩溃修复）：
    sglang==1.0.1 的 qwen4_exp._gather_ple_embedding_from_pinned_kernel 硬编码 tl.float8e4nv，
    在 SM80 (A100) 与 RDNA3 (W7900D) 上首次前向即报 CompilationError: type fp8e4nv not supported。
    验证通用 uint8->bf16 解码全部 256 个字节逐位精确、架构门控准确且随 colab_rehearsal 打包分发。
    """
    import struct
    import tarfile
    import types
    from scripts.sglang_compat import ple_fp8_shim

    def ref_e4m3fn_to_bf16_bits(u: int) -> int:
        sign = (u & 0x80) << 8
        exp = (u >> 3) & 0x0F
        mant = u & 0x07
        if exp == 15 and mant == 7:
            return sign | 0x7FC0
        if exp == 0:
            if mant == 0:
                return sign
            val = (mant / 8.0) * (2.0 ** -6)
            f32_bits = struct.unpack(">I", struct.pack(">f", val))[0]
            return sign | ((f32_bits >> 16) & 0x7FFF)
        val = (1.0 + mant / 8.0) * (2.0 ** (exp - 7))
        f32_bits = struct.unpack(">I", struct.pack(">f", val))[0]
        return sign | ((f32_bits >> 16) & 0x7FFF)

    for byte_val in range(256):
        got = ple_fp8_shim.decode_e4m3fn_byte_to_bf16_bits(byte_val)
        exp_bits = ref_e4m3fn_to_bf16_bits(byte_val)
        assert got == exp_bits, f"byte 0x{byte_val:02X}: got 0x{got:04X} != expected 0x{exp_bits:04X}"

    assert ple_fp8_shim.device_needs_fp8e4nv_ple_shim(cuda_cap=(8, 0), hip_version=None, force=False) is True
    assert ple_fp8_shim.device_needs_fp8e4nv_ple_shim(cuda_cap=(8, 6), hip_version=None, force=False) is True
    assert ple_fp8_shim.device_needs_fp8e4nv_ple_shim(cuda_cap=None, hip_version="6.3.42131", force=False) is True
    assert ple_fp8_shim.device_needs_fp8e4nv_ple_shim(cuda_cap=(8, 9), hip_version=None, force=False) is False
    assert ple_fp8_shim.device_needs_fp8e4nv_ple_shim(cuda_cap=(9, 0), hip_version=None, force=False) is False

    sentinel_orig = object()
    sentinel_univ = object()
    fake_mod_sm80 = types.SimpleNamespace(_gather_ple_embedding_from_pinned_kernel=sentinel_orig)
    patched = ple_fp8_shim.patch_qwen4_ple_fp8_kernel_if_needed(
        fake_mod_sm80,
        cuda_cap=(8, 0),
        hip_version=None,
        replacement_kernel=sentinel_univ,
    )
    assert patched is True
    assert fake_mod_sm80._gather_ple_embedding_from_pinned_kernel is sentinel_univ

    fake_mod_sm90 = types.SimpleNamespace(_gather_ple_embedding_from_pinned_kernel=sentinel_orig)
    patched_sm90 = ple_fp8_shim.patch_qwen4_ple_fp8_kernel_if_needed(
        fake_mod_sm90,
        cuda_cap=(9, 0),
        hip_version=None,
        replacement_kernel=sentinel_univ,
    )
    assert patched_sm90 is False
    assert fake_mod_sm90._gather_ple_embedding_from_pinned_kernel is sentinel_orig

    # QSA sparse decode: SM80 无 flash_attn(FA2) 时必须回退至内置 sparse_gqa_packed_decode_triton，避免 FA4 CuTe DSL MLIRError
    called_triton_args: list[tuple] = []

    def fake_sparse_triton(q, k, v, rel_idx, cu_q, cu_k, valid_cnt, scale):
        called_triton_args.append((q, k, v, scale))
        return "TRITON_QSA_OK"

    orig_resolver = lambda: (lambda **_kw: "CUTE_FA4_CRASH")
    fake_qsa_sm80 = types.SimpleNamespace(
        _resolve_flash_attn_varlen_func=orig_resolver,
        sparse_gqa_packed_decode_triton=fake_sparse_triton,
    )
    assert (
        ple_fp8_shim.patch_qwen_sparse_attn_triton_decode_if_needed(
            fake_qsa_sm80,
            cuda_cap=(8, 0),
            has_fa2=False,
            force_triton=False,
        )
        is True
    )
    fake_qsa_sm90 = types.SimpleNamespace(
        _resolve_flash_attn_varlen_func=orig_resolver,
        sparse_gqa_packed_decode_triton=fake_sparse_triton,
    )
    assert (
        ple_fp8_shim.patch_qwen_sparse_attn_triton_decode_if_needed(
            fake_qsa_sm90,
            cuda_cap=(9, 0),
            has_fa2=False,
            force_triton=False,
        )
        is False
    )
    assert (
        ple_fp8_shim.patch_qwen_sparse_attn_triton_decode_if_needed(
            fake_qsa_sm90,
            cuda_cap=(9, 0),
            has_fa2=True,
            force_triton=True,
        )
        is True
    )

    # colab_rehearsal bundle 必须包含 sglang_compat 垫片文件
    bash_bin = _resolve_bash_bin()
    rehearsal_script = Path(__file__).resolve().parents[1] / "scripts" / "colab_rehearsal.sh"
    bundle_tar = tmp_path / "ple-shim-bundle.tar.gz"
    res = subprocess.run(
        [bash_bin, str(rehearsal_script), "bundle", "--output", str(bundle_tar)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert res.returncode == 0, res.stderr
    with tarfile.open(bundle_tar, "r:gz") as tf:
        names = set(tf.getnames())
    assert "scripts/sglang_compat/sitecustomize.py" in names
    assert "scripts/sglang_compat/ple_fp8_shim.py" in names


def test_rust_backend_build_resource_and_fingerprints(build_repo, tmp_path, monkeypatch):
    root, _ = build_repo
    (root / "Cargo.toml").write_text("[workspace]\nmembers = []\n", encoding="utf-8")
    (root / "Cargo.lock").write_text("# lock\n", encoding="utf-8")
    (root / "crates" / "pensieve-server" / "src").mkdir(parents=True, exist_ok=True)
    (root / "crates" / "pensieve-server" / "src" / "main.rs").write_text("fn main() {}\n", encoding="utf-8")
    (root / "tools" / "mcp-app").mkdir(parents=True, exist_ok=True)
    (root / "tools" / "mcp-app" / "pensieve-app.html").write_text("<html></html>\n", encoding="utf-8")

    assert build.normalize_backend(None, {}) == "python"
    assert build.normalize_backend("rust", {}) == "rust"
    assert build.normalize_backend(None, {"PENSIEVE_DESKTOP_BACKEND": "rust"}) == "rust"
    with pytest.raises(ValueError, match="Unsupported desktop backend"):
        build.normalize_backend("go", {})

    monkeypatch.setattr(build.shutil, "which", lambda name: name)
    fp_py = build.resource_fingerprints("npm", "node", "darwin", "arm64", backend="python")
    fp_rs_1 = build.resource_fingerprints("npm", "node", "darwin", "arm64", backend="rust")
    assert fp_py["backend"] != fp_rs_1["backend"]
    assert fp_py["frontend"] == fp_rs_1["frontend"]

    (root / "crates" / "pensieve-server" / "src" / "main.rs").write_text("fn main() { /* v2 */ }\n", encoding="utf-8")
    fp_rs_2 = build.resource_fingerprints("npm", "node", "darwin", "arm64", backend="rust")
    assert fp_rs_2["backend"] != fp_rs_1["backend"]

    captured: list[list[str]] = []

    def fake_cargo_run(command, **kwargs):
        captured.append(list(command))
        rel = root / "target" / "release"
        rel.mkdir(parents=True, exist_ok=True)
        (rel / "pensieve-server").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        (rel / "pensieve-cli").write_text("#!/bin/sh\necho cli\n", encoding="utf-8")

    monkeypatch.setattr(build.subprocess, "run", fake_cargo_run)
    monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
    staged = tmp_path / "staged-rust"
    work = tmp_path / "work-rust"
    staged.mkdir()
    work.mkdir()
    build.build_rust_backend(staged / "backend", target_platform="darwin")

    assert captured == [["cargo", "build", "--release", "-p", "pensieve-server", "-p", "pensieve-cli"]]
    assert (staged / "backend" / "pensieve-server").is_file()
    assert (staged / "backend" / "pensieve-cli").is_file()
    assert (staged / "backend" / "mcp-app" / "pensieve-app.html").is_file()
    assert (staged / "backend" / "claude-skill" / "SKILL.md").is_file()
    meta = json.loads((staged / "backend" / "backend-runtime.json").read_text(encoding="utf-8"))
    assert meta == {
        "runtime": "rust",
        "executable": "pensieve-server",
        "args": ["--desktop-loopback"],
        "cli": "pensieve-cli",
    }





