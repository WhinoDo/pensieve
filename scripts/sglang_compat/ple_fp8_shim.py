"""Qwen4 FP8 PLE 跨架构 Triton Gather 兼容垫片。

根因（40GB A100 SM80 真机冷启动捕获）：
`sglang==1.0.1` 的 `sglang.srt.models.qwen4_exp._gather_ple_embedding_from_pinned_kernel`
在 `is_fp8=True`（`ple_embedding_dtype="float8_e4m3fn"`，如官方 FP8 与 W4A16-FP8PLE 权重）时
硬编码 `tl.pointer_type(tl.float8e4nv)`。Triton 编译器仅在 NVIDIA SM89+（Ada/Hopper/Blackwell）
注册 `fp8e4nv` 指针类型，在 NVIDIA Ampere（SM80 A100 / SM86）与 AMD RDNA3（gfx1100 W7900D）上
首次前向即抛出 `triton.compiler.errors.CompilationError: type fp8e4nv not supported in this architecture`。

本模块在不支援 `tl.float8e4nv` 的架构上将该 Kernel 透明替换为基于 `tl.uint8` 逐位精确解码
OCP E4M3FN -> IEEE BF16 的通用 Triton Kernel（全部 256 个字节含 ±0.0、14 个非规格化数、238 个规格化数及 ±NaN
与 `torch.float8_e4m3fn -> torch.bfloat16` 逐比特 100% 一致），SM89+ 原生硬件保持原实现零开销。
"""

from __future__ import annotations

import importlib.util
import logging
import os
import struct
from typing import Any

logger = logging.getLogger(__name__)
_CACHED_TRITON_KERNEL: Any = None


def decode_e4m3fn_byte_to_bf16_bits(raw_byte: int) -> int:
    """纯 Python 参考实现：将单个 E4M3FN (uint8) 字节按与 Triton Kernel 完全同构的位运算转为 BF16 (uint16) 位模式。"""
    raw_u8 = int(raw_byte) & 0xFF
    sign_bf16 = (raw_u8 & 0x80) << 8
    abs_u8 = raw_u8 & 0x7F
    exp = abs_u8 >> 3
    mant = abs_u8 & 0x07
    norm_bits = sign_bf16 | ((exp + 120) << 7) | (mant << 4)
    sub_f32 = float(mant) * (1.0 / 512.0)
    sub_u32 = struct.unpack(">I", struct.pack(">f", sub_f32))[0]
    sub_u16 = ((sub_u32 >> 16) & 0xFFFF) | sign_bf16
    bf16_bits = sub_u16 if exp == 0 else norm_bits
    if abs_u8 == 0x7F:
        bf16_bits = sign_bf16 | 0x7FC0
    return bf16_bits & 0xFFFF


def detect_gpu_runtime_caps() -> tuple[tuple[int, int] | None, str | None]:
    """探测当前 PyTorch 运行时的 (cuda_compute_cap, hip_version)。"""
    try:
        import torch  # type: ignore[import-not-found]
    except Exception:
        return None, None
    hip_ver = getattr(getattr(torch, "version", None), "hip", None)
    if hip_ver:
        return None, str(hip_ver)
    try:
        if torch.cuda.is_available():
            major, minor = torch.cuda.get_device_capability()
            return (int(major), int(minor)), None
    except Exception:
        pass
    return None, None


def device_needs_fp8e4nv_ple_shim(
    *,
    cuda_cap: tuple[int, int] | None = None,
    hip_version: str | None = None,
    force: bool | None = None,
) -> bool:
    """判断当前 GPU 架构是否缺少 Triton `tl.float8e4nv` 支持（如 SM80 A100 或 ROCm RDNA3 W7900D）。"""
    if (os.environ.get("PENSIEVE_DISABLE_PLE_FP8_SHIM") or "").strip().lower() in ("1", "true", "yes", "on"):
        return False
    if force is None:
        force = (os.environ.get("PENSIEVE_FORCE_PLE_FP8_SHIM") or "").strip().lower() in ("1", "true", "yes", "on")
    if force:
        return True
    if cuda_cap is None and hip_version is None:
        cuda_cap, hip_version = detect_gpu_runtime_caps()
    if hip_version:
        # AMD ROCm（含 RDNA3 gfx1100 W7900D 与 CDNA）：Triton ROCm 后端均不支持 NVIDIA 专属 fp8e4nv 类型
        return True
    if cuda_cap is not None:
        return tuple(cuda_cap) < (8, 9)
    return False


def get_universal_ple_gather_kernel() -> Any:
    """惰性构建跨架构 Triton `@triton.jit` PLE Gather Kernel（定义在真实磁盘模块中以兼容 inspect.getsourcelines）。"""
    global _CACHED_TRITON_KERNEL
    if _CACHED_TRITON_KERNEL is not None:
        return _CACHED_TRITON_KERNEL

    import triton  # type: ignore[import-not-found]
    import triton.language as tl  # type: ignore[import-not-found]

    @triton.jit
    def _gather_ple_embedding_from_pinned_universal_kernel(
        weight_ptr,
        ids_ptr,
        output_ptr,
        embedding_dim,
        tp_vocab_start,
        tp_vocab_end,
        is_fp8: tl.constexpr,
        BLOCK_D: tl.constexpr,
    ):
        row_id = tl.program_id(0)
        global_idx = tl.load(ids_ptr + row_id)
        in_range = (global_idx >= tp_vocab_start) & (global_idx < tp_vocab_end)
        local_idx = tl.where(in_range, global_idx - tp_vocab_start, 0)
        offsets = tl.arange(0, BLOCK_D)
        mask = offsets < embedding_dim
        if is_fp8:
            u8_ptr = weight_ptr.to(tl.int64).to(tl.pointer_type(tl.uint8))
            raw_u8 = tl.load(
                u8_ptr + local_idx * embedding_dim + offsets,
                mask=mask,
                other=0,
            ).to(tl.uint16)
            sign_bf16 = (raw_u8 & 0x80) << 8
            abs_u8 = raw_u8 & 0x7F
            exp = abs_u8 >> 3
            mant = abs_u8 & 0x07
            norm_bits = sign_bf16 | ((exp + 120) << 7) | (mant << 4)
            sub_f32 = mant.to(tl.float32) * (1.0 / 512.0)
            sub_u16 = (sub_f32.to(tl.uint32, bitcast=True) >> 16).to(tl.uint16) | sign_bf16
            bf16_bits = tl.where(exp == 0, sub_u16, norm_bits)
            bf16_bits = tl.where(abs_u8 == 0x7F, sign_bf16 | 0x7FC0, bf16_bits)
            values = bf16_bits.to(tl.bfloat16, bitcast=True)
        else:
            bf_ptr = weight_ptr.to(tl.int64).to(tl.pointer_type(tl.bfloat16))
            values = tl.load(
                bf_ptr + local_idx * embedding_dim + offsets,
                mask=mask,
                other=0.0,
            ).to(tl.bfloat16)
        tl.store(
            output_ptr + row_id * embedding_dim + offsets,
            tl.where(in_range, values, 0.0),
            mask=mask,
        )

    _CACHED_TRITON_KERNEL = _gather_ple_embedding_from_pinned_universal_kernel
    return _CACHED_TRITON_KERNEL


def patch_qwen4_ple_fp8_kernel_if_needed(
    qwen4_exp_module: Any,
    *,
    cuda_cap: tuple[int, int] | None = None,
    hip_version: str | None = None,
    force: bool | None = None,
    replacement_kernel: Any = None,
) -> bool:
    """当架构不支持 `tl.float8e4nv` 时，替换 `qwen4_exp._gather_ple_embedding_from_pinned_kernel`。"""
    if not hasattr(qwen4_exp_module, "_gather_ple_embedding_from_pinned_kernel"):
        return False
    if not device_needs_fp8e4nv_ple_shim(cuda_cap=cuda_cap, hip_version=hip_version, force=force):
        return False
    kernel = replacement_kernel if replacement_kernel is not None else get_universal_ple_gather_kernel()
    setattr(qwen4_exp_module, "_gather_ple_embedding_from_pinned_kernel", kernel)
    logger.info(
        "Applied Pensieve Qwen4 FP8 PLE universal uint8->bf16 Triton gather shim (cuda_cap=%s, hip=%s)",
        cuda_cap,
        hip_version,
    )
    return True


def patch_qwen_sparse_attn_triton_decode_if_needed(
    qsa_module: Any,
    *,
    cuda_cap: tuple[int, int] | None = None,
    has_fa2: bool | None = None,
    force_triton: bool | None = None,
) -> bool:
    """修复 SGLang 1.0.1 QwenSparseAttnBackend 在无 flash_attn(FA2) 的 SM80/86/89 GPU 上回退至 FA4 CuTe DSL 报 MLIRError，
    并在 colab-w7900d-sim 模拟档强制对齐 W7900D ROCm 原生 `sparse_gqa_packed_decode_triton` 解码路径。
    """
    if (os.environ.get("PENSIEVE_DISABLE_QSA_TRITON_SHIM") or "").strip().lower() in ("1", "true", "yes", "on"):
        return False
    if not hasattr(qsa_module, "sparse_gqa_packed_decode_triton") or not hasattr(
        qsa_module, "_resolve_flash_attn_varlen_func"
    ):
        return False
    if force_triton is None:
        force_triton = (os.environ.get("PENSIEVE_FORCE_QSA_TRITON_DECODE") or "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
    hip_ver: str | None = None
    if cuda_cap is None:
        cuda_cap, hip_ver = detect_gpu_runtime_caps()
    if hip_ver and not force_triton:
        return False
    if has_fa2 is None:
        has_fa2 = importlib.util.find_spec("flash_attn") is not None

    needs_patch = bool(force_triton or (cuda_cap is not None and tuple(cuda_cap) < (9, 0) and not has_fa2))
    if not needs_patch:
        return False

    triton_fn = getattr(qsa_module, "sparse_gqa_packed_decode_triton")

    def _triton_qsa_varlen_decode(
        q: Any,
        k: Any,
        v: Any,
        cu_seqlens_q: Any,
        cu_seqlens_k: Any,
        max_seqlen_q: int = 1,
        max_seqlen_k: int = 1,
        softmax_scale: float | None = None,
        **_kwargs: Any,
    ) -> Any:
        import torch  # type: ignore[import-not-found]

        batch = int(q.shape[0])
        topk = int(max_seqlen_k)
        valid_counts = (cu_seqlens_k[1:] - cu_seqlens_k[:-1]).to(torch.int32)
        scale = float(softmax_scale) if softmax_scale is not None else (int(q.shape[-1]) ** -0.5)
        relative_indices = torch.arange(topk, dtype=torch.int32, device=q.device).expand(batch, -1)
        relative_indices = relative_indices.masked_fill(relative_indices >= valid_counts[:, None], -1).contiguous()
        return triton_fn(
            q.contiguous(),
            k,
            v,
            relative_indices,
            cu_seqlens_q,
            cu_seqlens_k,
            valid_counts,
            scale,
        )

    def _resolver() -> Any:
        return _triton_qsa_varlen_decode

    setattr(qsa_module, "_resolve_flash_attn_varlen_func", _resolver)
    if hasattr(qsa_module, "_resolve_default_flash_attn_varlen_func"):
        setattr(qsa_module, "_resolve_default_flash_attn_varlen_func", _resolver)
    logger.info(
        "Applied Pensieve QSA sparse_gqa_packed_decode_triton shim (cuda_cap=%s, has_fa2=%s, force=%s)",
        cuda_cap,
        has_fa2,
        force_triton,
    )
    return True
