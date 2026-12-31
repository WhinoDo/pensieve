"""1-Bit 二值向量签名粗排 + 存储原浮点向量精确重排与混合 RRF 融合。

借鉴 EverOS v1.8 轻量本地检索引擎思路，默认优先委托给 ``pensieve_core_rs``（PyO3 原生安全 Rust 内核），
在未安装扩展模块或显式设置 ``PENSIEVE_FORCE_PURE_PYTHON=1`` 时无缝回退纯 Python 3.12 标准库实现：
1. 对 L2 归一化向量按符号位量化为 1-bit 紧凑签名（512 维仅 64 Bytes，压缩 32 倍）；
2. 粗排阶段用硬件 POPCNT 全库扫描汉明距离；
3. 精排阶段仅对 1-bit Top-K 与 FTS5 Top-K 的并集加载归一化 float32 向量做精确点积与 RRF 融合。
"""

from __future__ import annotations

import array
from collections.abc import Iterable
import heapq
import math
import os
import sys

try:
    import pensieve_core_rs as _rs
except ImportError:
    _rs = None

RRF_K0 = 60.0
_F32_MAX = 3.4028234663852886e38
_MAX_SIGNATURE_BITS = 8 * 1024 * 1024


def _use_rust_backend() -> bool:
    return _rs is not None and os.environ.get("PENSIEVE_FORCE_PURE_PYTHON") != "1"


def using_rust_backend() -> bool:
    """返回当前调用是否启用了 ``pensieve_core_rs`` 原生安全 Rust 后端。"""
    return _use_rust_backend()


USING_RUST_BACKEND: bool = using_rust_backend()


def _require_int(value: object, name: str = "value") -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a non-boolean int, got {type(value).__name__}")
    return value


def _require_real_float(value: object, name: str = "value") -> float:
    if isinstance(value, (str, bytes, bytearray, memoryview)):
        raise TypeError(f"{name} must be real number, not {type(value).__name__}")
    return float(value)


def _extract_floats(vec: Iterable[float]) -> list[float]:
    return [_require_real_float(item) for item in vec]


def _py_l2_normalize(vec: Iterable[float]) -> list[float]:
    """将任意非零有限向量 L2 归一化；零向量、非有限值或空向量返回空列表。"""
    floats = _extract_floats(vec)
    if not floats or not all(math.isfinite(v) for v in floats):
        return []
    norm = math.sqrt(sum(v * v for v in floats))
    if not math.isfinite(norm) or norm <= 1e-12:
        return []
    inv = 1.0 / norm
    return [v * inv for v in floats]


def _py_pack_norm_vector(norm_vec: Iterable[float]) -> bytes:
    """将已 L2 归一化的浮点向量打包为紧凑 float32 BLOB。"""
    floats = _extract_floats(norm_vec)
    for fv in floats:
        if math.isfinite(fv) and abs(fv) > _F32_MAX:
            raise OverflowError("float too large to pack into float32")
    buf = array.array("f", floats)
    return buf.tobytes()


def _py_unpack_norm_vector(blob: bytes | bytearray | memoryview, expected_dim: int) -> list[float]:
    """从 float32 BLOB 解包向量；非 bytes-like 对象抛 ``TypeError``，维度不匹配时返回空列表。"""
    dim = _require_int(expected_dim, "expected_dim")
    with memoryview(blob) as view:
        raw = view.tobytes()
    if dim <= 0 or not raw or len(raw) != dim * 4:
        return []
    buf = array.array("f")
    buf.frombytes(raw)
    if len(buf) != dim:
        return []
    return list(buf)


def _py_quantize_1bit(norm_vec: Iterable[float]) -> bytes:
    """确定性零阈值符号量化：b_i = 1 if v_i > 0 else 0，按小端字节打包。"""
    floats = _extract_floats(norm_vec)
    dim = len(floats)
    if dim == 0:
        return b""
    bits_int = 0
    for idx, val in enumerate(floats):
        if val > 0.0:
            bits_int |= 1 << idx
    byte_len = (dim + 7) // 8
    return bits_int.to_bytes(byte_len, "little", signed=False)


def _py_bits_bytes_to_int(bits_blob: bytes | bytearray | memoryview) -> int:
    """将 1-bit 签名字节串解码为无符号整数以供 POPCNT 汉明距离计算。"""
    with memoryview(bits_blob) as view:
        raw = view.tobytes()
    if not raw:
        return 0
    return int.from_bytes(raw, "little", signed=False)


def _py_hamming_distance(q_bits: int, u_bits: int) -> int:
    """利用 Python 3.12 原生 int.bit_count() 计算两个非布尔非负 1-bit 签名的汉明距离。"""
    qb = _require_int(q_bits, "q_bits")
    ub = _require_int(u_bits, "u_bits")
    if qb < 0 or ub < 0:
        raise ValueError("expected non-negative int")
    if qb.bit_length() > _MAX_SIGNATURE_BITS or ub.bit_length() > _MAX_SIGNATURE_BITS:
        raise ValueError("1-bit signature integer exceeds maximum bit length")
    return (qb ^ ub).bit_count()


def _py_approx_cosine_from_hamming(hamming: int, dim: int) -> float:
    """根据单位球面随机超平面几何关系估计余弦相似度：cos(pi * d_H / d)，钳位至 [0, 1]。"""
    h_val = _require_int(hamming, "hamming")
    d_val = _require_int(dim, "dim")
    if d_val <= 0:
        return 0.0
    clamped_h = min(max(0, h_val), 0xFFFF_FFFF)
    clamped_d = min(d_val, sys.maxsize)
    ratio = max(0.0, min(1.0, float(clamped_h) / float(clamped_d)))
    return max(0.0, min(1.0, math.cos(math.pi * ratio)))


def _py_dot_product(norm_a: Iterable[float], norm_b: Iterable[float]) -> float:
    """对两个已 L2 归一化向量计算余弦相似度，钳位至 [0, 1]。"""
    a_vals = _extract_floats(norm_a)
    b_vals = _extract_floats(norm_b)
    if not a_vals or len(a_vals) != len(b_vals):
        return 0.0
    if not (all(math.isfinite(a) for a in a_vals) and all(math.isfinite(b) for b in b_vals)):
        return 0.0
    score = sum(a * b for a, b in zip(a_vals, b_vals))
    if not math.isfinite(score):
        return 0.0
    return max(0.0, min(1.0, float(score)))


def _py_cosine_similarity(vec_a: Iterable[float], vec_b: Iterable[float]) -> float:
    """通用余弦相似度（自动处理未归一化输入），钳位至 [0.0, 1.0]。"""
    a_vals = _extract_floats(vec_a)
    b_vals = _extract_floats(vec_b)
    if not a_vals or len(a_vals) != len(b_vals):
        return 0.0
    if not (all(math.isfinite(a) for a in a_vals) and all(math.isfinite(b) for b in b_vals)):
        return 0.0
    dot = sum(a * b for a, b in zip(a_vals, b_vals))
    norm_a = math.sqrt(sum(a * a for a in a_vals))
    norm_b = math.sqrt(sum(b * b for b in b_vals))
    if not (math.isfinite(dot) and math.isfinite(norm_a) and math.isfinite(norm_b)):
        return 0.0
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    sim = dot / (norm_a * norm_b)
    if not math.isfinite(sim):
        return 0.0
    return max(0.0, min(1.0, sim))


def _py_rank_1bit_candidates(
    q_bits: int,
    candidates: Iterable[tuple[str, int, int]],
    *,
    top_k: int = 64,
) -> list[tuple[str, int]]:
    """全库 1-bit 汉明距离极速粗排（纯 Python 实现，严格拒绝 bool 参数并安全钳位超大 top_k）。"""
    qb = _require_int(q_bits, "q_bits")
    k_val = _require_int(top_k, "top_k")
    if qb < 0:
        raise ValueError("expected non-negative int")
    if qb.bit_length() > _MAX_SIGNATURE_BITS:
        raise ValueError("1-bit signature integer exceeds maximum bit length")
    cand_iter = iter(candidates)
    if k_val <= 0:
        return []
    effective_k = min(k_val, sys.maxsize)

    def _scored() -> Iterable[tuple[int, str]]:
        for unit_id, raw_dim, u_bits in cand_iter:
            if not isinstance(unit_id, str):
                raise TypeError("unit_id must be str")
            _require_int(raw_dim, "dim")
            yield (_py_hamming_distance(qb, u_bits), unit_id)

    best = heapq.nsmallest(effective_k, _scored())
    return [(unit_id, dist) for dist, unit_id in best]


def _py_hybrid_fuse_score(
    *,
    vec_score: float | None,
    lex_score: float,
    vec_rank: int | None = None,
    lex_rank: int | None = None,
    kind_weight: float = 1.0,
    vec_weight: float = 0.55,
    lex_weight: float = 0.30,
    rrf_weight: float = 0.15,
    k0: float = RRF_K0,
) -> float:
    """混合精排打分：融合精确余弦、归一化词法分与 RRF 倒数秩稳健加权。

    无向量时平滑退化为纯词法得分乘以类型权重。
    """
    vr = min(_require_int(vec_rank, "vec_rank"), sys.maxsize) if vec_rank is not None else None
    lr = min(_require_int(lex_rank, "lex_rank"), sys.maxsize) if lex_rank is not None else None

    lex_f = _require_real_float(lex_score, "lex_score")
    kw_f = _require_real_float(kind_weight, "kind_weight")
    vw_f = _require_real_float(vec_weight, "vec_weight")
    lw_f = _require_real_float(lex_weight, "lex_weight")
    rw_f = _require_real_float(rrf_weight, "rrf_weight")
    k0_f = _require_real_float(k0, "k0")

    safe_lex = lex_f if math.isfinite(lex_f) else 0.0
    safe_kw = kw_f if math.isfinite(kw_f) else 0.0
    if vec_score is None:
        return max(0.0, safe_lex) * safe_kw

    vs_f = _require_real_float(vec_score, "vec_score")
    clamped_vec = max(0.0, min(1.0, vs_f)) if math.isfinite(vs_f) else 0.0
    clamped_lex = max(0.0, min(1.0, safe_lex))
    safe_vw = vw_f if math.isfinite(vw_f) else 0.0
    safe_lw = lw_f if math.isfinite(lw_f) else 0.0
    safe_rw = rw_f if math.isfinite(rw_f) else 0.0
    rrf_signal = 0.0
    if math.isfinite(k0_f) and k0_f > 0.0:
        if vr is not None and vr >= 1:
            rrf_signal += k0_f / (k0_f + float(vr))
        if lr is not None and lr >= 1:
            rrf_signal += k0_f / (k0_f + float(lr))
    # rrf_signal 最大约 2.0（双路均排第 1），归一化到 [0, 1]
    rrf_norm = max(0.0, min(1.0, rrf_signal * 0.5))
    base = safe_vw * clamped_vec + safe_lw * clamped_lex + safe_rw * rrf_norm
    return base * safe_kw


def l2_normalize(vec: Iterable[float]) -> list[float]:
    """将任意非零向量 L2 归一化；零向量或空向量返回空列表。"""
    if _use_rust_backend():
        return _rs.l2_normalize(vec)
    return _py_l2_normalize(vec)


def pack_norm_vector(norm_vec: Iterable[float]) -> bytes:
    """将已 L2 归一化的浮点向量打包为紧凑 float32 BLOB。"""
    if _use_rust_backend():
        return _rs.pack_norm_vector(norm_vec)
    return _py_pack_norm_vector(norm_vec)


def unpack_norm_vector(blob: bytes | bytearray | memoryview, expected_dim: int) -> list[float]:
    """从 float32 BLOB 解包向量；维度不匹配时安全返回空列表。"""
    if _use_rust_backend():
        return _rs.unpack_norm_vector(blob, expected_dim)
    return _py_unpack_norm_vector(blob, expected_dim)


def quantize_1bit(norm_vec: Iterable[float]) -> bytes:
    """确定性零阈值符号量化：b_i = 1 if v_i > 0 else 0，按小端字节打包。"""
    if _use_rust_backend():
        return _rs.quantize_1bit(norm_vec)
    return _py_quantize_1bit(norm_vec)


def bits_bytes_to_int(bits_blob: bytes | bytearray | memoryview) -> int:
    """将 1-bit 签名字节串解码为无符号整数以供 POPCNT 汉明距离计算。"""
    if _use_rust_backend():
        return _rs.bits_bytes_to_int(bits_blob)
    return _py_bits_bytes_to_int(bits_blob)


def hamming_distance(q_bits: int, u_bits: int) -> int:
    """计算两个任意精度非负非布尔 1-bit 签名的汉明距离。"""
    if _use_rust_backend():
        return _rs.hamming_distance(q_bits, u_bits)
    return _py_hamming_distance(q_bits, u_bits)


def approx_cosine_from_hamming(hamming: int, dim: int) -> float:
    """根据单位球面随机超平面几何关系估计余弦相似度：cos(pi * d_H / d)，钳位至 [0, 1]。"""
    if _use_rust_backend():
        return _rs.approx_cosine_from_hamming(hamming, dim)
    return _py_approx_cosine_from_hamming(hamming, dim)


def dot_product(norm_a: Iterable[float], norm_b: Iterable[float]) -> float:
    """对两个已 L2 归一化向量计算余弦相似度，钳位至 [0, 1]。"""
    if _use_rust_backend():
        return _rs.dot_product(norm_a, norm_b)
    return _py_dot_product(norm_a, norm_b)


def cosine_similarity(vec_a: Iterable[float], vec_b: Iterable[float]) -> float:
    """通用余弦相似度（自动处理未归一化输入），钳位至 [0, 1]。"""
    if _use_rust_backend():
        return _rs.cosine_similarity(vec_a, vec_b)
    return _py_cosine_similarity(vec_a, vec_b)


def rank_1bit_candidates(
    q_bits: int,
    candidates: Iterable[tuple[str, int, int]],
    *,
    top_k: int = 64,
) -> list[tuple[str, int]]:
    """全库 1-bit 汉明距离极速粗排。

    Args:
        q_bits: 查询向量的 1-bit 整数签名。
        candidates: ``(unit_id, dim, u_bits_int)`` 迭代器。
        top_k: 返回汉明距离最小的候选上限。

    Returns:
        按 ``(hamming_distance, unit_id)`` 升序排列的 ``(unit_id, hamming_distance)`` 列表。
    """
    if _use_rust_backend():
        return _rs.rank_1bit_candidates(q_bits, candidates, top_k=top_k)
    return _py_rank_1bit_candidates(q_bits, candidates, top_k=top_k)


def hybrid_fuse_score(
    *,
    vec_score: float | None,
    lex_score: float,
    vec_rank: int | None = None,
    lex_rank: int | None = None,
    kind_weight: float = 1.0,
    vec_weight: float = 0.55,
    lex_weight: float = 0.30,
    rrf_weight: float = 0.15,
    k0: float = RRF_K0,
) -> float:
    """混合精排打分：融合精确余弦、归一化词法分与 RRF 倒数秩稳健加权。"""
    if _use_rust_backend():
        return _rs.hybrid_fuse_score(
            vec_score=vec_score,
            lex_score=lex_score,
            vec_rank=vec_rank,
            lex_rank=lex_rank,
            kind_weight=kind_weight,
            vec_weight=vec_weight,
            lex_weight=lex_weight,
            rrf_weight=rrf_weight,
            k0=k0,
        )
    return _py_hybrid_fuse_score(
        vec_score=vec_score,
        lex_score=lex_score,
        vec_rank=vec_rank,
        lex_rank=lex_rank,
        kind_weight=kind_weight,
        vec_weight=vec_weight,
        lex_weight=lex_weight,
        rrf_weight=rrf_weight,
        k0=k0,
    )
