"""SGLang 子进程启动钩子（通过 PYTHONPATH=scripts/sglang_compat 注入 :30000 及其 spawn 子进程）。

零提前导入开销：启动期不加载 torch / triton / sglang，仅注册针对 `sglang.srt.models.qwen4_exp`
的后置导入监听器，并在串联完系统原有 `sitecustomize`（如存在）后返回。
"""

from __future__ import annotations

import importlib.abc
import importlib.machinery
import importlib.util
import os
import sys
from pathlib import Path
from typing import Any

_THIS_DIR = str(Path(__file__).resolve().parent)
_TARGET_MODS = frozenset(
    {
        "sglang.srt.models.qwen4_exp",
        "sglang.srt.layers.attention.qwen_sparse_attn_backend",
    }
)


def _chain_downstream_sitecustomize() -> None:
    """若系统环境自身包含下游 sitecustomize.py，继续按序加载，避免遮蔽系统初始化逻辑。"""
    remaining = [p for p in sys.path if os.path.abspath(p or ".") != _THIS_DIR]
    spec = importlib.machinery.PathFinder.find_spec("sitecustomize", remaining)
    if spec is not None and spec.loader is not None and spec.origin != __file__:
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)


class _Qwen4ExpPostImportLoader(importlib.abc.Loader):
    def __init__(self, wrapped: importlib.abc.Loader) -> None:
        self._wrapped = wrapped

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> Any:
        if hasattr(self._wrapped, "create_module"):
            return self._wrapped.create_module(spec)
        return None

    def exec_module(self, module: Any) -> None:
        self._wrapped.exec_module(module)
        try:
            if _THIS_DIR not in sys.path:
                sys.path.insert(0, _THIS_DIR)
            import ple_fp8_shim  # type: ignore[import-not-found]

            mod_name = getattr(module, "__name__", "")
            if mod_name == "sglang.srt.models.qwen4_exp":
                ple_fp8_shim.patch_qwen4_ple_fp8_kernel_if_needed(module)
            elif mod_name == "sglang.srt.layers.attention.qwen_sparse_attn_backend":
                ple_fp8_shim.patch_qwen_sparse_attn_triton_decode_if_needed(module)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"[pensieve-sglang-compat] warning: failed to patch {getattr(module, '__name__', '?')}: {exc}\n")


class _Qwen4ExpMetaFinder(importlib.abc.MetaPathFinder):
    def __init__(self) -> None:
        self._active = False

    def find_spec(
        self,
        fullname: str,
        path: Any,
        target: Any = None,
    ) -> importlib.machinery.ModuleSpec | None:
        if fullname not in _TARGET_MODS or self._active:
            return None
        self._active = True
        try:
            spec = importlib.util.find_spec(fullname)
        finally:
            self._active = False
        if spec is not None and spec.loader is not None and not isinstance(spec.loader, _Qwen4ExpPostImportLoader):
            spec.loader = _Qwen4ExpPostImportLoader(spec.loader)
        return spec


_chain_downstream_sitecustomize()
if not any(type(f).__name__ == "_Qwen4ExpMetaFinder" for f in sys.meta_path):
    sys.meta_path.insert(0, _Qwen4ExpMetaFinder())
