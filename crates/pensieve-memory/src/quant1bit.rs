//! 1-bit binary vector quantization, hardware POPCNT Hamming distance,
//! float32 normalized vector packing, and hybrid RRF score fusion.

use std::collections::BinaryHeap;

/// Default Reciprocal Rank Fusion smoothing constant (`k0 = 60.0`).
pub const RRF_K0: f64 = 60.0;

/// L2-normalizes a non-zero finite vector; returns an empty vector if `vec` is empty,
/// contains non-finite values, or has L2 norm `<= 1e-12`.
#[must_use]
pub fn l2_normalize(vec: &[f64]) -> Vec<f64> {
    if vec.is_empty() || !vec.iter().all(|v| v.is_finite()) {
        return Vec::new();
    }
    let sum_sq: f64 = vec.iter().map(|v| v * v).sum();
    let norm = sum_sq.sqrt();
    if !norm.is_finite() || norm <= 1e-12 {
        return Vec::new();
    }
    let inv = 1.0 / norm;
    vec.iter().map(|v| v * inv).collect()
}

/// Packs a normalized floating-point vector into compact little-endian `f32` bytes,
/// matching Python `array.array("f", ...).tobytes()` on little-endian platforms.
#[must_use]
pub fn pack_norm_vector(norm_vec: &[f64]) -> Vec<u8> {
    let mut out = Vec::with_capacity(norm_vec.len().saturating_mul(4));
    for &v in norm_vec {
        out.extend_from_slice(&(v as f32).to_le_bytes());
    }
    out
}

/// Unpacks a little-endian `f32` byte blob into `Vec<f64>`; returns an empty vector
/// if `expected_dim == 0` or `blob.len() != expected_dim * 4`.
#[must_use]
pub fn unpack_norm_vector(blob: &[u8], expected_dim: usize) -> Vec<f64> {
    if expected_dim == 0 || expected_dim.checked_mul(4) != Some(blob.len()) {
        return Vec::new();
    }
    let mut out = Vec::with_capacity(expected_dim);
    for chunk in blob.chunks_exact(4) {
        let bytes = [chunk[0], chunk[1], chunk[2], chunk[3]];
        out.push(f64::from(f32::from_le_bytes(bytes)));
    }
    out
}

/// Deterministic zero-threshold sign quantization (`b_i = 1` iff `v_i > 0.0`),
/// packed into `(dim + 7) / 8` little-endian bytes.
#[must_use]
pub fn quantize_1bit(norm_vec: &[f64]) -> Vec<u8> {
    let dim = norm_vec.len();
    if dim == 0 {
        return Vec::new();
    }
    let byte_len = dim.div_ceil(8);
    let mut out = vec![0u8; byte_len];
    for (idx, &val) in norm_vec.iter().enumerate() {
        if val > 0.0 {
            out[idx / 8] |= 1u8 << (idx % 8);
        }
    }
    out
}

/// Hardware POPCNT Hamming distance over arbitrary-length little-endian unsigned byte slices.
///
/// Processes common 8-byte blocks via `u64` XOR + `count_ones()`, remaining overlapping
/// bytes via `u8` XOR + `count_ones()`, and trailing bytes of the longer slice via
/// `count_ones()` so arbitrary-length unsigned little-endian integers match Python
/// `(q_int ^ u_int).bit_count()` identically.
#[must_use]
pub fn hamming_distance_bytes(q_bytes: &[u8], u_bytes: &[u8]) -> u32 {
    let common_len = q_bytes.len().min(u_bytes.len());
    let chunk_bytes = (common_len / 8) * 8;
    let mut dist: u32 = 0;

    let q_chunks = q_bytes[..chunk_bytes].chunks_exact(8);
    let u_chunks = u_bytes[..chunk_bytes].chunks_exact(8);
    for (qc, uc) in q_chunks.zip(u_chunks) {
        let a = u64::from_le_bytes([qc[0], qc[1], qc[2], qc[3], qc[4], qc[5], qc[6], qc[7]]);
        let b = u64::from_le_bytes([uc[0], uc[1], uc[2], uc[3], uc[4], uc[5], uc[6], uc[7]]);
        dist = dist.saturating_add((a ^ b).count_ones());
    }

    for idx in chunk_bytes..common_len {
        dist = dist.saturating_add((q_bytes[idx] ^ u_bytes[idx]).count_ones());
    }

    if q_bytes.len() > common_len {
        for &b in &q_bytes[common_len..] {
            dist = dist.saturating_add(b.count_ones());
        }
    } else if u_bytes.len() > common_len {
        for &b in &u_bytes[common_len..] {
            dist = dist.saturating_add(b.count_ones());
        }
    }

    dist
}

/// Estimates cosine similarity from Hamming distance on the unit hypersphere:
/// `cos(pi * clamp(hamming / dim, 0, 1))`, clamped to `[0.0, 1.0]`.
#[must_use]
pub fn approx_cosine_from_hamming(hamming: u32, dim: usize) -> f64 {
    if dim == 0 {
        0.0
    } else {
        (std::f64::consts::PI * (f64::from(hamming) / dim as f64).clamp(0.0, 1.0))
            .cos()
            .clamp(0.0, 1.0)
    }
}

/// Computes dot product of two L2-normalized vectors, clamped to `[0.0, 1.0]`.
/// Returns `0.0` on empty slices, length mismatch, or non-finite elements.
#[must_use]
pub fn dot_product(norm_a: &[f64], norm_b: &[f64]) -> f64 {
    if norm_a.is_empty() || norm_a.len() != norm_b.len() {
        return 0.0;
    }
    if !norm_a.iter().all(|v| v.is_finite()) || !norm_b.iter().all(|v| v.is_finite()) {
        return 0.0;
    }
    let score: f64 = norm_a.iter().zip(norm_b.iter()).map(|(a, b)| a * b).sum();
    if !score.is_finite() {
        return 0.0;
    }
    score.clamp(0.0, 1.0)
}

/// Computes cosine similarity for arbitrary vectors, clamped to `[0.0, 1.0]`.
/// Returns `0.0` on empty slices, length mismatch, zero/near-zero norm, or non-finite inputs.
#[must_use]
pub fn cosine_similarity(vec_a: &[f64], vec_b: &[f64]) -> f64 {
    if vec_a.is_empty() || vec_a.len() != vec_b.len() {
        return 0.0;
    }
    if !vec_a.iter().all(|v| v.is_finite()) || !vec_b.iter().all(|v| v.is_finite()) {
        return 0.0;
    }
    let dot: f64 = vec_a.iter().zip(vec_b.iter()).map(|(a, b)| a * b).sum();
    let norm_a = vec_a.iter().map(|a| a * a).sum::<f64>().sqrt();
    let norm_b = vec_b.iter().map(|b| b * b).sum::<f64>().sqrt();
    if !dot.is_finite()
        || !norm_a.is_finite()
        || !norm_b.is_finite()
        || norm_a <= 1e-12
        || norm_b <= 1e-12
    {
        return 0.0;
    }
    let sim = dot / (norm_a * norm_b);
    if !sim.is_finite() {
        return 0.0;
    }
    sim.clamp(0.0, 1.0)
}

/// Coarse-ranks 1-bit vector candidates by Hamming distance, returning up to `top_k`
/// `(unit_id, hamming_distance)` pairs sorted ascending by `(hamming_distance, unit_id)`.
#[must_use]
pub fn rank_1bit_candidates_bytes(
    q_bytes: &[u8],
    candidates: &[(String, usize, Vec<u8>)],
    top_k: usize,
) -> Vec<(String, u32)> {
    if top_k == 0 || candidates.is_empty() {
        return Vec::new();
    }
    let cap = top_k.min(candidates.len());
    let mut heap: BinaryHeap<(u32, &str)> = BinaryHeap::with_capacity(cap);
    for (unit_id, _dim, u_bytes) in candidates {
        let dist = hamming_distance_bytes(q_bytes, u_bytes);
        let entry = (dist, unit_id.as_str());
        if heap.len() < top_k {
            heap.push(entry);
        } else if let Some(&worst) = heap.peek() {
            if entry < worst {
                heap.pop();
                heap.push(entry);
            }
        }
    }
    heap.into_sorted_vec()
        .into_iter()
        .map(|(dist, id)| (id.to_owned(), dist))
        .collect()
}

/// Hybrid reranking score combining exact vector cosine, normalized lexical score,
/// and Reciprocal Rank Fusion (RRF), scaled by `kind_weight`.
///
/// Degrades smoothly to `max(0.0, lex_score) * kind_weight` when `vec_score` is `None`.
// 9 parameters match `server/memory/index/quant1bit.py::hybrid_fuse_score` signature 1:1.
#[must_use]
#[allow(clippy::too_many_arguments)]
pub fn hybrid_fuse_score(
    vec_score: Option<f64>,
    lex_score: f64,
    vec_rank: Option<usize>,
    lex_rank: Option<usize>,
    kind_weight: f64,
    vec_weight: f64,
    lex_weight: f64,
    rrf_weight: f64,
    k0: f64,
) -> f64 {
    let safe_lex = if lex_score.is_finite() {
        lex_score
    } else {
        0.0
    };
    let safe_kind_weight = if kind_weight.is_finite() {
        kind_weight
    } else {
        0.0
    };
    let Some(vs) = vec_score else {
        return safe_lex.max(0.0) * safe_kind_weight;
    };

    let clamped_vec = if vs.is_finite() {
        vs.clamp(0.0, 1.0)
    } else {
        0.0
    };
    let clamped_lex = safe_lex.clamp(0.0, 1.0);
    let safe_vw = if vec_weight.is_finite() {
        vec_weight
    } else {
        0.0
    };
    let safe_lw = if lex_weight.is_finite() {
        lex_weight
    } else {
        0.0
    };
    let safe_rw = if rrf_weight.is_finite() {
        rrf_weight
    } else {
        0.0
    };

    let mut rrf_signal = 0.0;
    if k0.is_finite() && k0 > 0.0 {
        if let Some(vr) = vec_rank {
            if vr >= 1 {
                rrf_signal += k0 / (k0 + vr as f64);
            }
        }
        if let Some(lr) = lex_rank {
            if lr >= 1 {
                rrf_signal += k0 / (k0 + lr as f64);
            }
        }
    }
    let rrf_norm = (rrf_signal * 0.5).clamp(0.0, 1.0);
    let base = safe_vw * clamped_vec + safe_lw * clamped_lex + safe_rw * rrf_norm;
    base * safe_kind_weight
}

#[cfg(test)]
mod tests {
    use super::*;
    use proptest::prelude::*;

    #[test]
    fn roundtrip_1bit_and_hamming_ordering() {
        let q = l2_normalize(&[1.0, 0.8, -0.6, -0.4, 0.5, -0.9, 0.3, 0.7, -0.2, 0.4]);
        let near = l2_normalize(&[0.9, 0.7, -0.5, -0.3, 0.6, -0.8, 0.2, 0.6, -0.1, 0.5]);
        let opp_raw: Vec<f64> = q.iter().map(|v| -v).collect();
        let opp = l2_normalize(&opp_raw);

        let q_bytes = quantize_1bit(&q);
        let near_bytes = quantize_1bit(&near);
        let opp_bytes = quantize_1bit(&opp);
        assert_eq!(q_bytes.len(), 2);

        let d_near = hamming_distance_bytes(&q_bytes, &near_bytes);
        let d_opp = hamming_distance_bytes(&q_bytes, &opp_bytes);
        assert_eq!(d_near, 0);
        assert_eq!(d_opp, 10);
        assert!((approx_cosine_from_hamming(d_near, q.len()) - 1.0).abs() < 1e-12);
        assert!((approx_cosine_from_hamming(d_opp, q.len()) - 0.0).abs() < 1e-12);

        let candidates = vec![
            ("opp".to_string(), q.len(), opp_bytes),
            ("near".to_string(), q.len(), near_bytes),
        ];
        assert_eq!(
            rank_1bit_candidates_bytes(&q_bytes, &candidates, 1),
            vec![("near".to_string(), 0)]
        );
    }

    #[test]
    fn handles_zero_nan_empty_and_mismatched_lengths() {
        assert!(l2_normalize(&[]).is_empty());
        assert!(l2_normalize(&[0.0, 0.0, -0.0]).is_empty());
        assert!(l2_normalize(&[1e-15, -1e-15]).is_empty());
        assert!(l2_normalize(&[f64::NAN, 1.0]).is_empty());
        assert!(l2_normalize(&[f64::INFINITY, 1.0]).is_empty());

        assert!(unpack_norm_vector(&[], 4).is_empty());
        assert!(unpack_norm_vector(&[0u8; 8], 0).is_empty());
        assert!(unpack_norm_vector(&[0u8; 7], 2).is_empty());

        assert_eq!(dot_product(&[], &[]), 0.0);
        assert_eq!(dot_product(&[1.0, 0.0], &[1.0]), 0.0);
        assert_eq!(dot_product(&[f64::NAN, 1.0], &[1.0, 0.0]), 0.0);
        assert_eq!(cosine_similarity(&[0.0, 0.0], &[1.0, 0.0]), 0.0);
        assert_eq!(cosine_similarity(&[f64::NAN, 1.0], &[1.0, 0.0]), 0.0);
        assert_eq!(approx_cosine_from_hamming(5, 0), 0.0);
    }

    #[test]
    fn hamming_distance_handles_unequal_byte_lengths_and_trailing_zeros() {
        // 0x0103 vs 0x0001 -> xor is 0x0102 -> 2 set bits
        assert_eq!(hamming_distance_bytes(&[0x03, 0x01], &[0x01]), 2);
        assert_eq!(hamming_distance_bytes(&[0x01], &[0x03, 0x01]), 2);
        // Trailing zero bytes do not change unsigned integer value
        let a = vec![0xAA; 19];
        let mut a_padded = a.clone();
        a_padded.extend_from_slice(&[0x00; 13]);
        assert_eq!(hamming_distance_bytes(&a, &a_padded), 0);
    }

    #[test]
    fn hybrid_fuse_score_matches_expected_branches() {
        let lex_only = hybrid_fuse_score(None, 1.25, None, Some(1), 1.08, 0.55, 0.30, 0.15, RRF_K0);
        assert!((lex_only - 1.25 * 1.08).abs() < 1e-12);

        let neg_lex = hybrid_fuse_score(None, -0.5, None, None, 1.0, 0.55, 0.30, 0.15, RRF_K0);
        assert_eq!(neg_lex, 0.0);

        let fused = hybrid_fuse_score(
            Some(0.8),
            0.6,
            Some(1),
            Some(2),
            1.08,
            0.55,
            0.30,
            0.15,
            60.0,
        );
        let rrf_sig: f64 = 60.0 / 61.0 + 60.0 / 62.0;
        let expected = (0.55 * 0.8 + 0.30 * 0.6 + 0.15 * (rrf_sig * 0.5).min(1.0)) * 1.08;
        assert!((fused - expected).abs() < 1e-12);
    }

    proptest! {
        #[test]
        fn prop_pack_unpack_roundtrip(vals in prop::collection::vec(-1000.0f64..1000.0f64, 1..256)) {
            let norm = l2_normalize(&vals);
            if !norm.is_empty() {
                let norm_sq: f64 = norm.iter().map(|v| v * v).sum();
                prop_assert!((norm_sq - 1.0).abs() < 1e-9);
                let blob = pack_norm_vector(&norm);
                prop_assert_eq!(blob.len(), norm.len() * 4);
                let unpacked = unpack_norm_vector(&blob, norm.len());
                prop_assert_eq!(unpacked.len(), norm.len());
                for (a, b) in norm.iter().zip(unpacked.iter()) {
                    prop_assert!((a - b).abs() < 1e-6);
                }
            }
        }

        #[test]
        fn prop_hamming_matches_naive_bit_xor(
            a in prop::collection::vec(any::<u8>(), 0..200),
            b in prop::collection::vec(any::<u8>(), 0..200),
        ) {
            let max_len = a.len().max(b.len());
            let mut expected: u32 = 0;
            for i in 0..max_len {
                let ba = a.get(i).copied().unwrap_or(0);
                let bb = b.get(i).copied().unwrap_or(0);
                expected += (ba ^ bb).count_ones();
            }
            prop_assert_eq!(hamming_distance_bytes(&a, &b), expected);
            prop_assert_eq!(hamming_distance_bytes(&b, &a), expected);
        }

        #[test]
        fn prop_rank_1bit_matches_full_sort(
            q in prop::collection::vec(any::<u8>(), 0..72),
            items in prop::collection::vec(("[a-z0-9]{1,6}", prop::collection::vec(any::<u8>(), 0..72)), 0..80),
            top_k in 0usize..25,
        ) {
            let candidates: Vec<(String, usize, Vec<u8>)> = items
                .into_iter()
                .map(|(id, bytes)| {
                    let dim = bytes.len() * 8;
                    (id, dim, bytes)
                })
                .collect();
            let got = rank_1bit_candidates_bytes(&q, &candidates, top_k);

            let mut all: Vec<(u32, String)> = candidates
                .iter()
                .map(|(id, _, bytes)| (hamming_distance_bytes(&q, bytes), id.clone()))
                .collect();
            all.sort();
            all.truncate(top_k);
            let expected: Vec<(String, u32)> = all.into_iter().map(|(d, id)| (id, d)).collect();
            prop_assert_eq!(got, expected);
        }
    }
}
