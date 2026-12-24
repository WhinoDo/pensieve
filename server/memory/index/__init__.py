"""Pensieve 记忆统一派生索引层（分词、可选 ONNX 编码、1-Bit 量化精排与 Cascade 同步）。"""

from .cascade import CascadeIndexer, CascadeUnit, HybridSearchHit, content_hash, hybrid_search
from .embedder import EmbedderFn, OptionalOnnxEmbedder
from .quant1bit import (
    approx_cosine_from_hamming,
    bits_bytes_to_int,
    cosine_similarity,
    dot_product,
    hamming_distance,
    hybrid_fuse_score,
    l2_normalize,
    pack_norm_vector,
    quantize_1bit,
    rank_1bit_candidates,
    unpack_norm_vector,
)
from .tokenizer import (
    build_fts_match_query,
    extract_snippet,
    heading_exact_boost,
    lexical_score,
    split_markdown_chunks,
    tokenize_for_fts,
    tokenize_query,
)

__all__ = [
    "CascadeIndexer",
    "CascadeUnit",
    "EmbedderFn",
    "HybridSearchHit",
    "OptionalOnnxEmbedder",
    "approx_cosine_from_hamming",
    "bits_bytes_to_int",
    "build_fts_match_query",
    "content_hash",
    "cosine_similarity",
    "dot_product",
    "extract_snippet",
    "hamming_distance",
    "heading_exact_boost",
    "hybrid_fuse_score",
    "hybrid_search",
    "l2_normalize",
    "lexical_score",
    "pack_norm_vector",
    "quantize_1bit",
    "rank_1bit_candidates",
    "split_markdown_chunks",
    "tokenize_for_fts",
    "tokenize_query",
    "unpack_norm_vector",
]
