//! Hybrid memory indexing kernels: 1-bit POPCNT vector quantization, float32 reranking,
//! RRF fusion, CJK/EN FTS tokenizer, and optional ONNX embedder abstraction.

#![forbid(unsafe_code)]

pub mod embedder;
pub mod quant1bit;
pub mod tokenizer;

pub use embedder::{probe_onnx_model_dir, NoopEmbedder, TextEmbedder};
pub use quant1bit::{
    approx_cosine_from_hamming, cosine_similarity, dot_product, hamming_distance_bytes,
    hybrid_fuse_score, l2_normalize, pack_norm_vector, quantize_1bit, rank_1bit_candidates_bytes,
    unpack_norm_vector, RRF_K0,
};
pub use tokenizer::{
    build_fts_match_query, extract_snippet, heading_exact_boost, lexical_score,
    split_markdown_chunks, tokenize_for_fts, tokenize_query, MarkdownChunk, DEFAULT_CHUNK_OVERLAP,
    DEFAULT_CHUNK_SIZE, MAX_FTS_QUERY_TERMS, MAX_FTS_SOURCE_CHARS,
};
