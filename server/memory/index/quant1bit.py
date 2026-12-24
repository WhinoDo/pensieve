"""1-Bit 二值向量签名粗排 + 存储原浮点向量精确重排与混合 RRF 融合。

借鉴 EverOS v1.8 轻量本地检索引擎思路，纯 Python 3.12 标准库实现（零 LanceDB/PyArrow 依赖）：
1. 对 L2 归一化向量按符号位量化为 1-bit 紧凑签名（512 维仅 64 Bytes，压缩 32 倍）；
2. 粗排阶段用 Python ``int.bit_count()``（底层单条 CPU POPCNT 指令）全库扫描汉明距离；
3. 精排阶段仅对 1-bit Top-K 与 FTS5 Top-K 的并集加载归一化 float32 向量做精确点积与 RRF 融合。
"""

from __future__ import annotations

import array
import heapq
import math
from typing import Iterable

RRF_K0 = 60.0


def l2_normalize(vec: list[float]) -> list[float]:
    """将任意非零向量 L2 归一化；零向量或空向量返回空列表。"""
    if not vec:
        return []
    floats = [float(v) for v in vec]
    norm = math.sqrt(sum(v * v for v in floats))
    if norm <= 1e-12:
        return []
    inv = 1.0 / norm
    return [v * inv for v in floats]


def pack_norm_vector(norm_vec: list[float]) -> bytes:
    """将已 L2 归一化的浮点向量打包为紧凑 float32 BLOB。"""
    buf = array.array("f", (float(v) for v in norm_vec))
    return buf.tobytes()


def unpack_norm_vector(blob: bytes, expected_dim: int) -> list[float]:
    """从 float32 BLOB 解包向量；维度不匹配时安全返回空列表。"""
    if expected_dim <= 0 or not blob:
        return []
    buf = array.array("f")
    buf.frombytes(blob)
    if len(buf) != expected_dim:
        return []
    return list(buf)


def quantize_1bit(norm_vec: list[float]) -> bytes:
    """确定性零阈值符号量化：b_i = 1 if v_i > 0 else 0，按小端字节打包。"""
    dim = len(norm_vec)
    if dim == 0:
        return b""
    bits_int = 0
    for idx, val in enumerate(norm_vec):
        if val > 0.0:
            bits_int |= 1 << idx
    byte_len = (dim + 7) // 8
    return bits_int.to_bytes(byte_len, "little", signed=False)


def bits_bytes_to_int(bits_blob: bytes) -> int:
    """将 1-bit 签名字节串解码为无符号整数以供 POPCNT 汉明距离计算。"""
    if not bits_blob:
        return 0
    return int.from_bytes(bits_blob, "little", signed=False)


def hamming_distance(q_bits: int, u_bits: int) -> int:
    """利用 Python 3.12 原生 int.bit_count() 计算两个 1-bit 签名的汉明距离。"""
    return (q_bits ^ u_bits).bit_count()


def approx_cosine_from_hamming(hamming: int, dim: int) -> float:
    """根据单位球面随机超平面几何关系估计余弦相似度：cos(pi * d_H / d)，钳位至 [0, 1]。"""
    if dim <= 0:
        return 0.0
    ratio = max(0.0, min(1.0, float(hamming) / float(dim)))
    return max(0.0, min(1.0, math.cos(math.pi * ratio)))


def dot_product(norm_a: list[float], norm_b: list[float]) -> float:
    """对两个已 L2 归一化向量计算余弦相似度，钳位至 [0.0, 1.0]。"""
    if not norm_a or len(norm_a) != len(norm_b):
        return 0.0
    score = sum(a * b for a, b in zip(norm_a, norm_b))
    return max(0.0, min(1.0, float(score)))


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """通用余弦相似度（自动处理未归一化输入），钳位至 [0.0, 1.0]。"""
    if not vec_a or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    return max(0.0, min(1.0, dot / (norm_a * norm_b)))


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
    if top_k <= 0:
        return []
    scored = ((hamming_distance(q_bits, u_bits), unit_id) for unit_id, _dim, u_bits in candidates)
    best = heapq.nsmallest(top_k, scored)
    return [(unit_id, dist) for dist, unit_id in best]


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
    """混合精排打分：融合精确余弦、归一化词法分与 RRF 倒数秩稳健加权。

    无向量时平滑退化为纯词法得分乘以类型权重。
    """
    if vec_score is None:
        return max(0.0, float(lex_score)) * kind_weight

    clamped_vec = max(0.0, min(1.0, float(vec_score)))
    clamped_lex = max(0.0, min(1.0, float(lex_score)))
    rrf_signal = 0.0
    if vec_rank is not None and vec_rank >= 1:
        rrf_signal += k0 / (k0 + float(vec_rank))
    if lex_rank is not None and lex_rank >= 1:
        rrf_signal += k0 / (k0 + float(lex_rank))
    # rrf_signal 最大约 2.0（双路均排第 1），归一化到 [0, 1]
    rrf_norm = min(1.0, rrf_signal * 0.5)
    base = vec_weight * clamped_vec + lex_weight * clamped_lex + rrf_weight * rrf_norm
    return base * kind_weight
