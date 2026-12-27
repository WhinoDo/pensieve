"""个人 0.6B 认知网关微调与热重载进化舱后端服务（Spec S3 / 科目 1C）。

核心红线：
- 本机权重目录与运行日志严格落在 Git 已忽略的 `data/models/personal-gateway/runs.json`
  （或隔离测试目录 `db.path.parent / "models" / "personal-gateway"`），绝不写入 SQLite 或完整备份包；
- 所有 API 响应强制脱敏，严禁泄漏本机绝对文件路径；
- 仅使用经本人审核（status='approved'）且单独开启训练授权（training_authorized=1）的合流样本入训；
- 真实 `torch` 微调通过独立子进程执行，退出时 100% 释放 CUDA/ROCm 上下文与显存，避免在 `:8095` 常驻进程中残留显存。
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .routing_dataset import (
    DEFAULT_OWNER_ID,
    RoutingCaseConflict,
    RoutingCaseError,
    export_merged_agentjev_cases,
    sanitize_generator_model,
    summarize_authorized_merged_cases,
)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ANCHOR_SEED = ROOT / "data" / "seed" / "gateway_anchor_cases.jsonl"

_TUNING_LOCK = threading.Lock()
_RUNNING_STATE: dict[str, Any] = {"running": False, "started_at": None}

_ABS_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\[^\s'\",;\]})]+|/(?:Users|home|root|var|tmp|opt|mnt|srv|etc|private|Volumes)/[^\s'\",;\]})]+)"
)


def sanitize_error_text(text: str | None) -> str:
    """脱敏错误/诊断文本中的本机绝对路径，严禁通过 API 泄漏宿主机目录结构。"""
    if not text:
        return ""
    return _ABS_PATH_RE.sub("<local-path>", str(text)).strip()


def resolve_tuning_root(db: Any) -> Path:
    """解析本地微调运行与权重产物目录（测试库自动隔离到临时库所在目录，不污染工作区 data/）。"""
    override = (os.environ.get("PENSIEVE_GATEWAY_TUNING_DIR") or "").strip()
    if override:
        return Path(override)
    db_path = getattr(db, "path", None)
    if db_path is not None:
        return Path(db_path).resolve().parent / "models" / "personal-gateway"
    return ROOT / "data" / "models" / "personal-gateway"


def resolve_anchor_path() -> Path:
    """解析通用锚定基线集路径，兼容源码开发目录与桌面打包后的 PENSIEVE_SEED_DIR。"""
    override = (os.environ.get("PENSIEVE_GATEWAY_ANCHOR_PATH") or "").strip()
    if override:
        return Path(override)
    if DEFAULT_ANCHOR_SEED.is_file():
        return DEFAULT_ANCHOR_SEED
    seed_dir = (os.environ.get("PENSIEVE_SEED_DIR") or "").strip()
    if seed_dir:
        candidate = Path(seed_dir) / "gateway_anchor_cases.jsonl"
        if candidate.is_file():
            return candidate
    fallback_seed = ROOT / "seed" / "gateway_anchor_cases.jsonl"
    if fallback_seed.is_file():
        return fallback_seed
    return DEFAULT_ANCHOR_SEED


def _sanitize_replay_item(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    return {
        "item_id": str(item.get("item_id") or ""),
        "workflow": item.get("workflow"),
        "question_id": item.get("question_id"),
        "question_type": item.get("question_type"),
        "gold_answer": item.get("gold_answer"),
        "before_predicted": item.get("before_predicted"),
        "before_prob": item.get("before_prob"),
        "after_predicted": item.get("after_predicted"),
        "after_prob": item.get("after_prob"),
        "flipped": bool(item.get("flipped")),
        "aligned_after": bool(item.get("aligned_after")),
    }


def _sanitize_run_for_api(run: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(run, dict):
        return None
    reload_raw = run.get("reload") if isinstance(run.get("reload"), dict) else {}
    gates_raw = run.get("gates") if isinstance(run.get("gates"), dict) else {}
    training_raw = run.get("training") if isinstance(run.get("training"), dict) else {}
    raw_probe_reason = gates_raw.get("probe_reason")
    sanitized_probe_reason = sanitize_error_text(str(raw_probe_reason)) if raw_probe_reason is not None else None
    sanitized_reasons = [sanitize_error_text(str(r)) for r in (gates_raw.get("quality_reasons") or [])]
    replay_items = [
        item
        for item in (_sanitize_replay_item(row) for row in (reload_raw.get("before_after_replay") or []))
        if item is not None
    ]
    return {
        "run_id": str(run.get("run_id") or ""),
        "created_at": str(run.get("created_at") or ""),
        "status": str(run.get("status") or "unknown"),
        "active_version": str(run.get("active_version") or "baseline"),
        "duration_seconds": float(run.get("duration_seconds") or 0.0),
        "backend": str(training_raw.get("backend") or "unknown"),
        "device": str(training_raw.get("device") or "cpu"),
        "num_steps": int(training_raw.get("num_steps") or 0),
        "anchor_mix_ratio": float(training_raw.get("anchor_mix_ratio") or 3.0),
        "temperature_before": float(training_raw.get("temperature_before") or 1.0),
        "temperature_after": float(training_raw.get("temperature_after") or 1.0),
        "personal_dev_ce_before": gates_raw.get("personal_dev_ce_before"),
        "personal_dev_ce_after": gates_raw.get("personal_dev_ce_after"),
        "personal_dev_gain": gates_raw.get("personal_dev_gain"),
        "anchor_dev_ce_before": gates_raw.get("anchor_dev_ce_before"),
        "anchor_dev_ce_after": gates_raw.get("anchor_dev_ce_after"),
        "anchor_dev_drift": gates_raw.get("anchor_dev_drift"),
        "quality_passed": bool(gates_raw.get("quality_passed")),
        "quality_reasons": sanitized_reasons,
        "probe_passed": gates_raw.get("probe_passed"),
        "probe_latency_ms": gates_raw.get("probe_latency_ms"),
        "probe_reason": sanitized_probe_reason,
        "overall_passed": bool(gates_raw.get("overall_passed")),
        "reloaded": bool(reload_raw.get("reloaded")),
        "rollback_performed": bool(reload_raw.get("rollback_performed")),
        "before_after_replay": replay_items,
    }


def _try_import_finetune_module() -> Any | None:
    try:
        from tools import finetune_decision_gateway as ft

        return ft
    except ModuleNotFoundError:
        return None


def _import_finetune_module() -> Any:
    ft = _try_import_finetune_module()
    if ft is None:
        raise RoutingCaseError("当前精简打包环境未内置网关微调引擎（tools.finetune_decision_gateway）")
    return ft


def _load_runs_store_fallback(tuning_root: Path) -> dict[str, Any]:
    runs_file = tuning_root / "runs.json"
    if not runs_file.is_file():
        return {"active_version": "baseline", "base_model": None, "runs": [], "last_rollback": None}
    try:
        data = json.loads(runs_file.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("active_version", "baseline")
            data.setdefault("runs", [])
            return data
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "gateway_tuning_runs_json_corrupt error=%s", type(exc).__name__
        )
    return {"active_version": "baseline", "base_model": None, "runs": [], "last_rollback": None}


def _run_torch_pipeline_in_subprocess(
    *,
    personal_jsonl: Path,
    anchor_path: Path,
    tuning_root: Path,
    base_model_path: str | None,
    num_steps: int,
    anchor_mix_ratio: float,
    max_anchor_drift: float,
    decision_url: str | None,
    decision_model: str,
    decision_api_key: str,
    admin_api_key: str | None,
    hot_reload: bool,
) -> dict[str, Any]:
    """在独立子进程中运行真实 PyTorch 微调，进程退出时 100% 回收 CUDA/ROCm 显存与上下文。"""
    script_path = ROOT / "tools" / "finetune_decision_gateway.py"
    python_bin = (os.environ.get("PENSIEVE_SGLANG_PYTHON") or "").strip() or sys.executable
    with tempfile.TemporaryDirectory(prefix="gw-tune-report-", dir=str(tuning_root)) as tmp_dir:
        report_path = Path(tmp_dir) / "report.json"
        cmd = [
            python_bin,
            str(script_path),
            "--personal-cases",
            str(personal_jsonl),
            "--anchor-cases",
            str(anchor_path),
            "--output-root",
            str(tuning_root),
            "--backend",
            "torch",
            "--steps",
            str(int(num_steps)),
            "--anchor-mix-ratio",
            str(float(anchor_mix_ratio)),
            "--max-anchor-drift",
            str(float(max_anchor_drift)),
            "--decision-model",
            decision_model,
            "--json-out",
            str(report_path),
        ]
        if base_model_path:
            cmd.extend(["--base-model-path", base_model_path])
        if decision_url:
            cmd.extend(["--decision-url", decision_url])
        if hot_reload and decision_url:
            cmd.append("--hot-reload")

        # 密钥仅经子进程环境变量传递，不出现在 argv 中（防 ps 暴露）
        child_env = dict(os.environ)
        child_env["PENSIEVE_DECISION_API_KEY"] = decision_api_key
        if admin_api_key:
            child_env["PENSIEVE_SGLANG_ADMIN_API_KEY"] = admin_api_key
        else:
            child_env.pop("PENSIEVE_SGLANG_ADMIN_API_KEY", None)

        timeout_s = float(os.environ.get("PENSIEVE_GATEWAY_TUNE_TIMEOUT", "1800") or "1800")
        proc = subprocess.run(
            cmd,
            cwd=str(ROOT),
            env=child_env,
            capture_output=True,
            text=True,
            timeout=max(30.0, timeout_s),
        )
        if report_path.is_file():
            try:
                loaded = json.loads(report_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    return loaded
            except Exception as exc:  # noqa: BLE001
                raise RoutingCaseError(
                    sanitize_error_text(f"微调子进程报告解析失败：{exc}")
                ) from exc
        err_tail = (proc.stderr or proc.stdout or "").strip()[-400:]
        raise RoutingCaseError(
            sanitize_error_text(f"网关微调子进程执行失败 (exit={proc.returncode}): {err_tail}")
        )


_HW_CACHE_LOCK = threading.Lock()
_HW_CACHE_STATE: dict[str, Any] = {"expires_at": 0.0, "value": None}


def _cached_detect_hardware_strategy(ft: Any, *, ttl_seconds: float = 15.0) -> dict[str, Any]:
    """短 TTL 缓存硬件/PyTorch 策略探测结果，避免高频状态轮询反复执行动态模块探测与显存查询。"""
    now_mono = time.monotonic()
    with _HW_CACHE_LOCK:
        cached = _HW_CACHE_STATE.get("value")
        if isinstance(cached, dict) and now_mono < float(_HW_CACHE_STATE.get("expires_at") or 0.0):
            return dict(cached)
    probed = ft.detect_hardware_strategy()
    with _HW_CACHE_LOCK:
        _HW_CACHE_STATE["value"] = dict(probed)
        _HW_CACHE_STATE["expires_at"] = now_mono + ttl_seconds
    return dict(probed)


def get_gateway_tuning_status(
    db: Any,
    *,
    owner_id: str = DEFAULT_OWNER_ID,
) -> dict[str, Any]:
    """查询进化舱状态：当前挂载版本、已授权三题型样本覆盖度、硬件策略与最近一次微调指标。"""
    ft = _try_import_finetune_module()
    tuning_root = resolve_tuning_root(db)
    anchor_path = resolve_anchor_path()
    if ft is not None:
        store = ft.load_runs_store(tuning_root)
        hw = _cached_detect_hardware_strategy(ft)
    else:
        store = _load_runs_store_fallback(tuning_root)
        hw = {
            "profile": "cpu",
            "device": "cpu",
            "torch_available": False,
            "transformers_available": False,
            "strategy": "unavailable_in_minimal_bundle",
            "vram_free_gb": None,
        }

    authorized_summary = summarize_authorized_merged_cases(db, owner_id=owner_id)
    decision_model = sanitize_generator_model(
        os.environ.get("PENSIEVE_DECISION_MODEL") or "Qwen/Qwen3-0.6B"
    ) or "Qwen/Qwen3-0.6B"
    decision_configured = bool((os.environ.get("PENSIEVE_DECISION_BASE_URL") or "").strip())

    raw_runs = list(store.get("runs") or [])
    sanitized_runs = [r for r in (_sanitize_run_for_api(item) for item in raw_runs[:10]) if r is not None]
    latest_run = sanitized_runs[0] if sanitized_runs else None

    group_count = int(authorized_summary["group_count"])
    case_count = int(authorized_summary["total_cases"])
    can_train = ft is not None and case_count >= 2 and group_count >= 2 and anchor_path.is_file()

    return {
        "active_version": str(store.get("active_version") or "baseline"),
        "decision_model": decision_model,
        "decision_endpoint_configured": decision_configured,
        "anchor_seed_ready": anchor_path.is_file(),
        "running": bool(_RUNNING_STATE["running"]),
        "can_train": can_train,
        "min_groups_required": 2,
        "recommended_cases": 200,
        "recommended_groups": 15,
        "authorized_summary": authorized_summary,
        "hardware": {
            "profile": str(hw.get("profile") or "cpu"),
            "device": str(hw.get("device") or "cpu"),
            "torch_available": bool(hw.get("torch_available")),
            "transformers_available": bool(hw.get("transformers_available")),
            "strategy": str(hw.get("strategy") or "cpu_or_toy"),
            "vram_free_gb": hw.get("vram_free_gb"),
            "recommended_lora_rank": hw.get("recommended_lora_rank"),
            "degradation_hint": hw.get("degradation_hint"),
        },
        "latest_run": latest_run,
        "recent_runs": sanitized_runs,
    }


def trigger_gateway_tuning_run(
    db: Any,
    *,
    owner_id: str = DEFAULT_OWNER_ID,
    backend: str = "auto",
    num_steps: int = 60,
    anchor_mix_ratio: float = 3.0,
    max_anchor_drift: float = 0.03,
    hot_reload: bool = True,
    decision_url: str | None = None,
    decision_model: str | None = None,
    admin_api_key: str | None = None,
    corrupt_weights: bool = False,
    transport: Any = None,
) -> dict[str, Any]:
    """导出已授权合流样本并执行 3:1 锚定混训、温度校准、双门禁与可选热重载。"""
    ft = _import_finetune_module()
    anchor_path = resolve_anchor_path()
    if not anchor_path.is_file():
        raise RoutingCaseError("缺少免联网通用锚定基线集 gateway_anchor_cases.jsonl")

    if not _TUNING_LOCK.acquire(blocking=False):
        raise RoutingCaseConflict("tuning_in_progress", "已有网关微调或回退任务正在运行，请稍候完成后重试")

    _RUNNING_STATE["running"] = True
    try:
        merged = export_merged_agentjev_cases(db, owner_id=owner_id, include_judgments=True, include_routing=True)
        if merged["case_count"] < 2 or merged["group_count"] < 2:
            raise RoutingCaseError(
                f"已授权且可导出的个人样本不足（当前 {merged['case_count']} 条 / {merged['group_count']} 篇日记组，至少需要 2 篇不同日记的已授权样本）"
            )
        tuning_root = resolve_tuning_root(db)
        staging_dir = tuning_root / "staging"
        staging_dir.mkdir(parents=True, exist_ok=True)
        personal_jsonl = staging_dir / "latest_personal_cases.jsonl"
        personal_jsonl.write_text(str(merged["cases_jsonl"]), encoding="utf-8")

        resolved_url = (decision_url or os.environ.get("PENSIEVE_DECISION_BASE_URL") or "").strip() or None
        resolved_model = (decision_model or os.environ.get("PENSIEVE_DECISION_MODEL") or "Qwen/Qwen3-0.6B").strip()
        resolved_key = (os.environ.get("PENSIEVE_DECISION_API_KEY") or "EMPTY").strip()
        resolved_admin = (admin_api_key or os.environ.get("PENSIEVE_SGLANG_ADMIN_API_KEY") or "").strip() or None
        base_model_path = (os.environ.get("PENSIEVE_DECISION_MODEL_PATH") or "").strip() or None

        hw = ft.detect_hardware_strategy()
        effective_backend = backend
        if effective_backend == "auto":
            if hw.get("torch_available") and hw.get("transformers_available") and ft.is_valid_hf_weight_dir(base_model_path):
                effective_backend = "torch"
            else:
                effective_backend = "toy"

        use_subprocess_isolation = (
            effective_backend == "torch"
            and transport is None
            and not corrupt_weights
            and not getattr(sys, "frozen", False)
            and (ROOT / "tools" / "finetune_decision_gateway.py").is_file()
        )
        if use_subprocess_isolation:
            if not hw.get("torch_available") or not hw.get("transformers_available"):
                raise RoutingCaseError("请求使用 torch 后端，但当前 Python 环境未安装 PyTorch/Transformers")
            if not ft.is_valid_hf_weight_dir(base_model_path):
                raise RoutingCaseError("使用 torch 后端必须配置包含 config.json 与 safetensors 的本地 PENSIEVE_DECISION_MODEL_PATH")
            report = _run_torch_pipeline_in_subprocess(
                personal_jsonl=personal_jsonl,
                anchor_path=anchor_path,
                tuning_root=tuning_root,
                base_model_path=base_model_path,
                num_steps=num_steps,
                anchor_mix_ratio=anchor_mix_ratio,
                max_anchor_drift=max_anchor_drift,
                decision_url=resolved_url,
                decision_model=resolved_model,
                decision_api_key=resolved_key,
                admin_api_key=resolved_admin,
                hot_reload=bool(hot_reload and resolved_url),
            )
        else:
            report = ft.run_finetune_pipeline(
                personal_cases_path=personal_jsonl,
                anchor_cases_path=anchor_path,
                output_root=tuning_root,
                backend=effective_backend,
                base_model_path=base_model_path,
                num_steps=num_steps,
                anchor_mix_ratio=anchor_mix_ratio,
                max_anchor_drift=max_anchor_drift,
                decision_url=resolved_url,
                decision_model=resolved_model,
                decision_api_key=resolved_key,
                admin_api_key=resolved_admin,
                hot_reload=bool(hot_reload and resolved_url),
                corrupt_weights=corrupt_weights,
                transport=transport,
            )

        # 任务已完成，先复位 running=False 再生成响应快照，避免客户端收到 status.running=True
        _RUNNING_STATE["running"] = False
        return {
            "ok": bool(report["gates"]["overall_passed"]),
            "run": _sanitize_run_for_api(report),
            "status": get_gateway_tuning_status(db, owner_id=owner_id),
        }
    finally:
        _RUNNING_STATE["running"] = False
        _TUNING_LOCK.release()


def trigger_gateway_tuning_rollback(
    db: Any,
    *,
    owner_id: str = DEFAULT_OWNER_ID,
    decision_url: str | None = None,
    decision_model: str | None = None,
    admin_api_key: str | None = None,
    transport: Any = None,
) -> dict[str, Any]:
    """将 :30001 网关原子回退至通用基线模型并自检（与微调共享互斥锁防竞态）。"""
    ft = _import_finetune_module()
    if not _TUNING_LOCK.acquire(blocking=False):
        raise RoutingCaseConflict("tuning_in_progress", "已有网关微调或回退任务正在运行，请稍候完成后重试")

    _RUNNING_STATE["running"] = True
    try:
        tuning_root = resolve_tuning_root(db)
        resolved_url = (decision_url or os.environ.get("PENSIEVE_DECISION_BASE_URL") or "").strip()
        resolved_model = (decision_model or os.environ.get("PENSIEVE_DECISION_MODEL") or "Qwen/Qwen3-0.6B").strip()
        resolved_key = (os.environ.get("PENSIEVE_DECISION_API_KEY") or "EMPTY").strip()
        resolved_admin = (admin_api_key or os.environ.get("PENSIEVE_SGLANG_ADMIN_API_KEY") or "").strip() or None
        base_model_path = (os.environ.get("PENSIEVE_DECISION_MODEL_PATH") or "").strip() or None

        if not resolved_url:
            # 本地未连接实时 :30001 端点时仅将活跃版本重置为 baseline
            store = ft.load_runs_store(tuning_root)
            store["active_version"] = "baseline"
            ft._write_runs_store(tuning_root, store)
            _RUNNING_STATE["running"] = False
            return {
                "ok": True,
                "active_version": "baseline",
                "reloaded_remote": False,
                "probe_passed": None,
                "probe_latency_ms": None,
                "reason": "未配置 PENSIEVE_DECISION_BASE_URL，已重置本地活跃版本为 baseline",
                "status": get_gateway_tuning_status(db, owner_id=owner_id),
            }

        result = ft.rollback_decision_gateway(
            output_root=tuning_root,
            decision_url=resolved_url,
            decision_model=resolved_model,
            base_model_path=base_model_path,
            decision_api_key=resolved_key,
            admin_api_key=resolved_admin,
            transport=transport,
        )
        probe = result.get("probe") or {}
        raw_reason = str(probe.get("reason") or result.get("reload", {}).get("detail") or "ok")
        _RUNNING_STATE["running"] = False
        return {
            "ok": bool(result.get("ok")),
            "active_version": str(result.get("active_version") or "unknown"),
            "reloaded_remote": True,
            "probe_passed": probe.get("ok"),
            "probe_latency_ms": probe.get("latency_ms"),
            "reason": sanitize_error_text(raw_reason),
            "status": get_gateway_tuning_status(db, owner_id=owner_id),
        }
    finally:
        _RUNNING_STATE["running"] = False
        _TUNING_LOCK.release()
