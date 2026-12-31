"""Phase 1：Rust `pensieve_core_rs` (PyO3) 领域原语与记忆加速内核和纯 Python 差分等价性及万级粗排基准测试。"""

from __future__ import annotations

import hashlib
import importlib
import json
import math
import os
import random
import time

import pytest

import pensieve_core_rs as rs
from server import spans as py_spans
from server.memory.index import quant1bit, tokenizer
from server.sync.schema import canonical_json as py_canonical_json


def test_rust_extension_imported_and_backend_flag_active(monkeypatch: pytest.MonkeyPatch) -> None:
    assert isinstance(rs.__version__, str) and len(rs.__version__) > 0
    expected_initial = os.environ.get("PENSIEVE_FORCE_PURE_PYTHON") != "1"
    assert quant1bit.USING_RUST_BACKEND is expected_initial
    assert tokenizer.USING_RUST_BACKEND is expected_initial
    assert quant1bit.using_rust_backend() is expected_initial
    assert tokenizer.using_rust_backend() is expected_initial

    try:
        with monkeypatch.context() as patch:
            patch.delenv("PENSIEVE_FORCE_PURE_PYTHON", raising=False)
            importlib.reload(quant1bit)
            importlib.reload(tokenizer)
            assert quant1bit.USING_RUST_BACKEND is True
            assert tokenizer.USING_RUST_BACKEND is True
            assert quant1bit.using_rust_backend() is True
            assert tokenizer.using_rust_backend() is True
            assert quant1bit.l2_normalize([3.0, 4.0]) == pytest.approx([0.6, 0.8])
            assert tokenizer.tokenize_query("SGLang 前缀树") == ["sglang", "前缀", "缀树"]

        with monkeypatch.context() as patch:
            patch.setenv("PENSIEVE_FORCE_PURE_PYTHON", "1")
            importlib.reload(quant1bit)
            importlib.reload(tokenizer)
            assert quant1bit.USING_RUST_BACKEND is False
            assert tokenizer.USING_RUST_BACKEND is False
            assert quant1bit.using_rust_backend() is False
            assert tokenizer.using_rust_backend() is False
            assert quant1bit.l2_normalize([3.0, 4.0]) == pytest.approx([0.6, 0.8])
            assert tokenizer.tokenize_query("SGLang 前缀树") == ["sglang", "前缀", "缀树"]
    finally:
        importlib.reload(quant1bit)
        importlib.reload(tokenizer)

    assert quant1bit.USING_RUST_BACKEND is expected_initial
    assert tokenizer.USING_RUST_BACKEND is expected_initial
    assert quant1bit.using_rust_backend() is expected_initial
    assert tokenizer.using_rust_backend() is expected_initial


def test_missing_rust_extension_simulated_via_none_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模拟环境中未编译 `pensieve_core_rs` (`_rs = None`) 时全链路纯 Python 无缝回退。"""
    monkeypatch.delenv("PENSIEVE_FORCE_PURE_PYTHON", raising=False)
    monkeypatch.setattr(quant1bit, "_rs", None)
    monkeypatch.setattr(tokenizer, "_rs", None)

    assert quant1bit.using_rust_backend() is False
    assert tokenizer.using_rust_backend() is False

    norm = quant1bit.l2_normalize((v for v in [3.0, 4.0]))
    assert norm == pytest.approx([0.6, 0.8])
    packed = quant1bit.pack_norm_vector((v for v in norm))
    assert quant1bit.unpack_norm_vector(packed, 2) == pytest.approx(norm, rel=1e-6)
    bits = quant1bit.quantize_1bit((v for v in norm))
    q_int = quant1bit.bits_bytes_to_int(bits)
    assert quant1bit.hamming_distance(q_int, q_int) == 0
    assert quant1bit.approx_cosine_from_hamming(0, 2) == pytest.approx(1.0)
    assert quant1bit.dot_product(norm, norm) == pytest.approx(1.0)
    assert quant1bit.cosine_similarity([3.0, 4.0], [6.0, 8.0]) == pytest.approx(1.0)
    assert quant1bit.rank_1bit_candidates(q_int, [("u1", 2, q_int)], top_k=1) == [("u1", 0)]
    assert quant1bit.hybrid_fuse_score(vec_score=0.8, lex_score=0.5, vec_rank=1, lex_rank=2) > 0.0

    toks = tokenizer.tokenize_query("SGLang 前缀树")
    assert toks == ["sglang", "前缀", "缀树"]
    assert tokenizer.tokenize_for_fts("SGLang 缓存", max_chars=20) == "sglang 缓存"
    assert tokenizer.build_fts_match_query((t for t in toks), max_terms=2) == '"sglang" OR "前缀"'
    score, pos = tokenizer.lexical_score((t for t in toks), "测试 SGLang 前缀树缓存")
    assert score > 0.0 and pos >= 0
    assert tokenizer.heading_exact_boost("sglang 调优", "SGLang", "") == pytest.approx(0.35)
    assert "SGLang" in tokenizer.extract_snippet("测试 SGLang 前缀树缓存", pos, 16)
    chunks = tokenizer.split_markdown_chunks("标题", "# 第一节\n\n正文内容", chunk_size=120, overlap=24)
    assert chunks == [{"heading": "第一节", "text": "正文内容"}]


@pytest.mark.parametrize("dim", [10, 384, 512, 1536])
def test_differential_quant1bit_across_dimensions_including_512_and_1536_bit_ints(
    dim: int,
) -> None:
    rng = random.Random(20261230 + dim)
    raw_q = [rng.uniform(-2.0, 2.0) for _ in range(dim)]
    # 强制最高位（如 bit 511 / bit 1535）与最低位同时置 1，严格覆盖超 128-bit Python 大整数边界
    raw_q[0] = 1.5
    raw_q[-1] = 1.75
    raw_u = [rng.uniform(-2.0, 2.0) for _ in range(dim)]
    raw_u[-1] = -1.25

    py_q_norm = quant1bit._py_l2_normalize(raw_q)
    rs_q_norm = rs.l2_normalize(raw_q)
    assert rs_q_norm == pytest.approx(py_q_norm, rel=1e-12, abs=1e-12)

    py_u_norm = quant1bit._py_l2_normalize(raw_u)
    rs_u_norm = rs.l2_normalize(raw_u)
    assert rs_u_norm == pytest.approx(py_u_norm, rel=1e-12, abs=1e-12)

    py_packed = quant1bit._py_pack_norm_vector(py_q_norm)
    rs_packed = rs.pack_norm_vector(rs_q_norm)
    assert isinstance(rs_packed, bytes)
    assert rs_packed == py_packed

    py_unpacked = quant1bit._py_unpack_norm_vector(py_packed, dim)
    rs_unpacked = rs.unpack_norm_vector(rs_packed, dim)
    assert rs_unpacked == pytest.approx(py_unpacked, rel=1e-7, abs=1e-7)

    py_q_bits_blob = quant1bit._py_quantize_1bit(py_q_norm)
    rs_q_bits_blob = rs.quantize_1bit(rs_q_norm)
    assert isinstance(rs_q_bits_blob, bytes)
    assert rs_q_bits_blob == py_q_bits_blob
    assert len(rs_q_bits_blob) == (dim + 7) // 8

    py_u_bits_blob = quant1bit._py_quantize_1bit(py_u_norm)
    rs_u_bits_blob = rs.quantize_1bit(rs_u_norm)
    assert rs_u_bits_blob == py_u_bits_blob

    py_q_int = quant1bit._py_bits_bytes_to_int(py_q_bits_blob)
    rs_q_int = rs.bits_bytes_to_int(rs_q_bits_blob)
    assert rs_q_int == py_q_int
    assert rs_q_int.bit_length() == dim  # 最高位 raw_q[-1] > 0，确保完整 dim 位大整数

    py_u_int = quant1bit._py_bits_bytes_to_int(py_u_bits_blob)
    rs_u_int = rs.bits_bytes_to_int(rs_u_bits_blob)
    assert rs_u_int == py_u_int

    py_dist = quant1bit._py_hamming_distance(py_q_int, py_u_int)
    rs_dist = rs.hamming_distance(rs_q_int, rs_u_int)
    rs_dist_bytes = rs.hamming_distance_bytes(rs_q_bits_blob, rs_u_bits_blob)
    assert rs_dist == py_dist
    assert rs_dist_bytes == py_dist

    assert rs.approx_cosine_from_hamming(rs_dist, dim) == pytest.approx(
        quant1bit._py_approx_cosine_from_hamming(py_dist, dim),
        rel=1e-12,
        abs=1e-12,
    )
    assert rs.dot_product(rs_q_norm, rs_u_norm) == pytest.approx(
        quant1bit._py_dot_product(py_q_norm, py_u_norm),
        rel=1e-12,
        abs=1e-12,
    )
    assert rs.cosine_similarity(raw_q, raw_u) == pytest.approx(
        quant1bit._py_cosine_similarity(raw_q, raw_u),
        rel=1e-12,
        abs=1e-12,
    )

    # 同时验证生成器（Iterable）与 tie-breaking 稳定性
    cands = [
        ("unit-b", dim, py_u_int),
        ("unit-a", dim, py_u_int),
        ("unit-exact", dim, py_q_int),
        ("unit-zero", dim, 0),
    ]
    py_ranked = quant1bit._py_rank_1bit_candidates(py_q_int, (c for c in cands), top_k=3)
    rs_ranked = rs.rank_1bit_candidates(rs_q_int, (c for c in cands), top_k=3)
    assert rs_ranked == py_ranked
    assert rs_ranked[0] == ("unit-exact", 0)


def test_generator_buffer_bool_overflow_and_bigint_clamping_parity() -> None:
    # 1. Generator & tuple inputs work identically across every vector/token function
    base_a = [3.0, -4.0, 0.0, 12.0]
    base_b = [0.0, -3.0, 4.0, 0.0]

    assert rs.l2_normalize((x for x in base_a)) == pytest.approx(
        quant1bit._py_l2_normalize((x for x in base_a))
    )
    assert rs.l2_normalize(tuple(base_a)) == pytest.approx(
        quant1bit._py_l2_normalize(tuple(base_a))
    )
    norm_a = rs.l2_normalize(base_a)
    norm_b = rs.l2_normalize(base_b)

    assert rs.pack_norm_vector((x for x in norm_a)) == quant1bit._py_pack_norm_vector(
        (x for x in norm_a)
    )
    assert rs.quantize_1bit((x for x in norm_a)) == quant1bit._py_quantize_1bit(
        (x for x in norm_a)
    )
    assert rs.dot_product((x for x in norm_a), (y for y in norm_b)) == pytest.approx(
        quant1bit._py_dot_product((x for x in norm_a), (y for y in norm_b))
    )
    assert rs.cosine_similarity((x for x in base_a), (y for y in base_b)) == pytest.approx(
        quant1bit._py_cosine_similarity((x for x in base_a), (y for y in base_b))
    )

    toks = ["sglang", "架构", None, "前缀树"]
    assert rs.build_fts_match_query((t for t in toks), max_terms=3) == (
        tokenizer._py_build_fts_match_query((t for t in toks), max_terms=3)
    )
    assert rs.lexical_score((t for t in ["sglang", "前缀"]), "SGLang 前缀树") == pytest.approx(
        tokenizer._py_lexical_score((t for t in ["sglang", "前缀"]), "SGLang 前缀树")
    )

    # Mid-generator TypeError MUST propagate, never be swallowed by double iteration
    with pytest.raises(TypeError):
        rs.l2_normalize((x for x in [1.0, "not-a-float"]))
    with pytest.raises(TypeError):
        quant1bit._py_l2_normalize((x for x in [1.0, "not-a-float"]))  # type: ignore[misc]

    # 2. unpack_norm_vector accepts bytes | bytearray | memoryview, and rejects list[int] with TypeError
    packed = rs.pack_norm_vector([0.6, 0.8])
    padded = b"XX" + packed + b"YY"
    for buf in (packed, bytearray(packed), memoryview(padded)[2:10]):
        assert rs.unpack_norm_vector(buf, 2) == pytest.approx(
            quant1bit._py_unpack_norm_vector(buf, 2), rel=1e-7
        )

    for non_buffer in ([1, 2, 3, 4], (1, 2, 3, 4), "1234", 1234):
        with pytest.raises(TypeError):
            rs.unpack_norm_vector(non_buffer, 1)
        with pytest.raises(TypeError):
            quant1bit._py_unpack_norm_vector(non_buffer, 1)  # type: ignore[arg-type]

    # 3. pack_norm_vector raises OverflowError on finite values exceeding f32::MAX
    for huge_f in (1e39, -1e39, 3.5e38):
        with pytest.raises(OverflowError):
            rs.pack_norm_vector([huge_f])
        with pytest.raises(OverflowError):
            quant1bit._py_pack_norm_vector([huge_f])
    # Exact f32::MAX and non-finite inf/nan do not raise OverflowError
    assert len(rs.pack_norm_vector([3.4028234663852886e38, float("inf"), float("nan")])) == 12
    assert (
        len(
            quant1bit._py_pack_norm_vector([3.4028234663852886e38, float("inf"), float("nan")])
        )
        == 12
    )

    # 4. bool & float rejection parity on integer arguments
    bool_rejection_pairs = [
        (lambda: rs.hamming_distance(True, 1), lambda: quant1bit._py_hamming_distance(True, 1)),
        (lambda: rs.hamming_distance(1, False), lambda: quant1bit._py_hamming_distance(1, False)),
        (lambda: rs.unpack_norm_vector(packed, True), lambda: quant1bit._py_unpack_norm_vector(packed, True)),
        (lambda: rs.unpack_norm_vector(packed, 2.0), lambda: quant1bit._py_unpack_norm_vector(packed, 2.0)),  # type: ignore[arg-type]
        (lambda: rs.approx_cosine_from_hamming(True, 8), lambda: quant1bit._py_approx_cosine_from_hamming(True, 8)),
        (lambda: rs.approx_cosine_from_hamming(1, True), lambda: quant1bit._py_approx_cosine_from_hamming(1, True)),
        (lambda: rs.rank_1bit_candidates(True, []), lambda: quant1bit._py_rank_1bit_candidates(True, [])),
        (
            lambda: rs.rank_1bit_candidates(1, [("u1", 8, True)]),
            lambda: quant1bit._py_rank_1bit_candidates(1, [("u1", 8, True)]),
        ),
        (
            lambda: rs.rank_1bit_candidates(1, [("u1", True, 1)]),
            lambda: quant1bit._py_rank_1bit_candidates(1, [("u1", True, 1)]),
        ),
        (
            lambda: rs.rank_1bit_candidates(1, [], top_k=True),
            lambda: quant1bit._py_rank_1bit_candidates(1, [], top_k=True),
        ),
        (
            lambda: rs.hybrid_fuse_score(vec_score=0.5, lex_score=0.5, vec_rank=True),
            lambda: quant1bit._py_hybrid_fuse_score(vec_score=0.5, lex_score=0.5, vec_rank=True),
        ),
        (
            lambda: rs.hybrid_fuse_score(vec_score=0.5, lex_score=0.5, lex_rank=1.5),
            lambda: quant1bit._py_hybrid_fuse_score(vec_score=0.5, lex_score=0.5, lex_rank=1.5),  # type: ignore[arg-type]
        ),
        (
            lambda: rs.tokenize_for_fts("abc", max_chars=True),
            lambda: tokenizer._py_tokenize_for_fts("abc", max_chars=True),
        ),
        (
            lambda: rs.build_fts_match_query(["abc"], max_terms=False),
            lambda: tokenizer._py_build_fts_match_query(["abc"], max_terms=False),
        ),
        (
            lambda: rs.extract_snippet("abcdef", True, 10),
            lambda: tokenizer._py_extract_snippet("abcdef", True, 10),
        ),
        (
            lambda: rs.extract_snippet("abcdef", 0, True),
            lambda: tokenizer._py_extract_snippet("abcdef", 0, True),
        ),
        (
            lambda: rs.split_markdown_chunks("t", "body", chunk_size=True),
            lambda: tokenizer._py_split_markdown_chunks("t", "body", chunk_size=True),
        ),
        (
            lambda: rs.split_markdown_chunks("t", "body", overlap=False),
            lambda: tokenizer._py_split_markdown_chunks("t", "body", overlap=False),
        ),
    ]
    for rs_call, py_call in bool_rejection_pairs:
        with pytest.raises(TypeError):
            rs_call()
        with pytest.raises(TypeError):
            py_call()

    # 5. Oversized Python int (> 2^63) clamping parity without OverflowError or IndexError
    huge = 1 << 100
    neg_huge = -(1 << 100)
    cands = [("u2", 8, 0b1111), ("u1", 8, 0b0001)]
    assert rs.rank_1bit_candidates(0, (c for c in cands), top_k=huge) == (
        quant1bit._py_rank_1bit_candidates(0, (c for c in cands), top_k=huge)
    )
    assert rs.rank_1bit_candidates(0, cands, top_k=neg_huge) == []
    assert quant1bit._py_rank_1bit_candidates(0, cands, top_k=neg_huge) == []

    long_body = "前端与后端协同记忆检索摘要片段边界测试内容 " * 12
    assert rs.extract_snippet(long_body, huge, 24) == tokenizer._py_extract_snippet(
        long_body, huge, 24
    )
    assert rs.extract_snippet(long_body, neg_huge, 24) == tokenizer._py_extract_snippet(
        long_body, neg_huge, 24
    )
    assert rs.extract_snippet(long_body, 5, huge) == tokenizer._py_extract_snippet(
        long_body, 5, huge
    )
    assert rs.unpack_norm_vector(packed, huge) == [] == quant1bit._py_unpack_norm_vector(packed, huge)
    assert rs.approx_cosine_from_hamming(3, huge) == pytest.approx(
        quant1bit._py_approx_cosine_from_hamming(3, huge)
    )
    assert rs.tokenize_for_fts("SGLang 缓存", max_chars=huge) == tokenizer._py_tokenize_for_fts(
        "SGLang 缓存", max_chars=huge
    )
    assert rs.build_fts_match_query(["sglang", "缓存"], max_terms=huge) == (
        tokenizer._py_build_fts_match_query(["sglang", "缓存"], max_terms=huge)
    )
    assert rs.split_markdown_chunks("标题", "# 节\n\n正文", chunk_size=huge, overlap=huge) == (
        tokenizer._py_split_markdown_chunks("标题", "# 节\n\n正文", chunk_size=huge, overlap=huge)
    )
    assert rs.hybrid_fuse_score(vec_score=0.8, lex_score=0.4, vec_rank=huge, lex_rank=huge) == (
        pytest.approx(
            quant1bit._py_hybrid_fuse_score(
                vec_score=0.8, lex_score=0.4, vec_rank=huge, lex_rank=huge
            )
        )
    )


def test_exposed_pensieve_domain_primitives_differential_parity() -> None:
    text = "起笔🙂中间👨‍👩‍👧‍👦彩虹🏳️‍🌈收尾"
    # UTF-16 offsets: "起笔🙂" -> [0, 4), "👨‍👩‍👧‍👦" -> [6, 17), "🏳️‍🌈" -> [19, 25)
    span_smile = {"start": 0, "end": 4, "text": "起笔🙂", "suggestion_id": "s-smile"}
    span_family = {"start": 6, "end": 17, "text": "👨‍👩‍👧‍👦", "suggestion_id": "s-family"}
    span_flag = {"start": 19, "end": 25, "text": "🏳️‍🌈", "suggestion_id": "s-flag"}

    unordered = [span_flag, span_smile, span_family]
    rs_validated = rs.validate_wire_spans(text, unordered)
    py_validated = py_spans.validate_wire_spans(text, unordered)
    assert rs_validated == py_validated

    rs_cp = rs.wire_to_codepoints(text, rs_validated)
    py_cp = py_spans.wire_to_codepoints(text, py_validated)
    assert rs_cp == py_cp

    assert rs.normalize_accepted_spans(text, unordered) == py_spans.normalize_accepted_spans(
        text, unordered
    )
    assert rs.encode_wire_spans(rs_validated) == py_spans.encode_wire_spans(py_validated)

    # Error message & exception parity (surrogate midpoint, text mismatch, overlap, bool, >100)
    bad_cases = [
        [{"start": 2, "end": 3, "text": "🙂", "suggestion_id": "mid-surrogate"}],
        [{"start": 0, "end": 4, "text": "篡改文本", "suggestion_id": "mismatch"}],
        [
            {"start": 0, "end": 4, "text": "起笔🙂", "suggestion_id": "a"},
            {"start": 2, "end": 6, "text": "🙂中间", "suggestion_id": "b"},
        ],
        [{"start": True, "end": 2, "text": "起笔", "suggestion_id": "bool-start"}],
        [{"start": 0, "end": 2, "text": "起笔", "suggestion_id": "dup"}] * 101,
    ]
    for bad in bad_cases:
        with pytest.raises(ValueError) as rs_exc:
            rs.validate_wire_spans(text, bad)
        with pytest.raises(ValueError) as py_exc:
            py_spans.validate_wire_spans(text, bad)
        assert str(rs_exc.value) == str(py_exc.value)

    # verify_evidence_quote code-point slice parity (including ZWJ emojis)
    for sp in rs_cp:
        assert rs.verify_evidence_quote(text, sp["start"], sp["end"], sp["text"]) is True
    assert rs.verify_evidence_quote(text, 0, 3, "错误引用") is False
    assert rs.verify_evidence_quote(text, 2, 2, "") is False
    assert rs.verify_evidence_quote(text, -1, 2, "起笔") is False
    assert rs.verify_evidence_quote(text, 0, 1 << 100, text) is False
    with pytest.raises(TypeError):
        rs.verify_evidence_quote(text, True, 2, "起")

    # canonical_json_str & content_hash_32 parity
    payload_obj = {
        "z": [1.0, 0.0, -0.0, 1e-4, 1e-5, 1e15, 1e16, True, False, None],
        "a": {"β": "中文🙂👨‍👩‍👧‍👦🏳️‍🌈", "α": "line\n\t\"quote\"\\slash\u0007"},
    }
    raw_json = json.dumps(payload_obj, ensure_ascii=False, indent=2)
    assert rs.canonical_json_str(raw_json) == py_canonical_json(payload_obj)

    with pytest.raises(ValueError):
        rs.canonical_json_str("{invalid json")
    # Exceeding MAX_JSON_DEPTH (128) raises ValueError instead of overflowing stack
    deep_json = ("[" * 140) + "0" + ("]" * 140)
    with pytest.raises(ValueError):
        rs.canonical_json_str(deep_json)

    for sample in ("", "Pensieve 实时思考图谱 👨‍👩‍👧‍👦"):
        assert rs.content_hash_32(sample) == hashlib.sha256(sample.encode("utf-8")).hexdigest()[:32]


def test_quant1bit_edge_cases_zero_nan_mismatches_and_hybrid_fuse_score() -> None:
    for bad_vec in ([], [0.0, -0.0, 0.0], [1e-15, -1e-15], [float("nan"), 1.0], [float("inf"), 1.0]):
        assert rs.l2_normalize(bad_vec) == []
        assert quant1bit._py_l2_normalize(bad_vec) == []

    assert rs.pack_norm_vector([]) == b""
    assert rs.quantize_1bit([]) == b""
    assert rs.bits_bytes_to_int(b"") == 0
    assert rs.hamming_distance(0, 0) == 0

    # 负整数必须明确抛出 ValueError，绝不静默截断
    with pytest.raises(ValueError):
        rs.hamming_distance(-1, 5)
    with pytest.raises(ValueError):
        rs.hamming_distance(5, -(1 << 600))

    # 维度失配、空字节串与负数维度
    valid_blob = rs.pack_norm_vector([0.6, 0.8])
    for blob, dim in ((b"", 2), (valid_blob, 0), (valid_blob, -3), (valid_blob, 3), (b"abc", 1)):
        assert rs.unpack_norm_vector(blob, dim) == []
        assert quant1bit._py_unpack_norm_vector(blob, dim) == []

    assert rs.dot_product([], []) == 0.0
    assert rs.dot_product([1.0, 0.0], [1.0]) == 0.0
    assert rs.dot_product([float("nan"), 1.0], [1.0, 0.0]) == 0.0
    assert rs.cosine_similarity([], []) == 0.0
    assert rs.cosine_similarity([1.0, 0.0], [1.0]) == 0.0
    assert rs.cosine_similarity([0.0, 0.0], [1.0, 0.0]) == 0.0
    assert rs.cosine_similarity([float("nan"), 1.0], [1.0, 0.0]) == 0.0
    assert rs.approx_cosine_from_hamming(4, 0) == 0.0
    assert rs.approx_cosine_from_hamming(4, -10) == 0.0

    # hybrid_fuse_score 全分支差分验证
    fuse_cases = [
        dict(vec_score=None, lex_score=0.0, vec_rank=None, lex_rank=None, kind_weight=1.0),
        dict(vec_score=None, lex_score=1.35, vec_rank=None, lex_rank=1, kind_weight=1.08),
        dict(vec_score=None, lex_score=-0.4, vec_rank=1, lex_rank=2, kind_weight=1.0),
        dict(vec_score=0.88, lex_score=0.42, vec_rank=1, lex_rank=4, kind_weight=1.08),
        dict(vec_score=0.72, lex_score=0.0, vec_rank=3, lex_rank=None, kind_weight=1.0),
        dict(vec_score=1.5, lex_score=-0.2, vec_rank=0, lex_rank=-1, kind_weight=0.95),
        dict(
            vec_score=0.61,
            lex_score=0.53,
            vec_rank=2,
            lex_rank=2,
            kind_weight=1.1,
            vec_weight=0.5,
            lex_weight=0.35,
            rrf_weight=0.15,
            k0=40.0,
        ),
    ]
    for kwargs in fuse_cases:
        assert rs.hybrid_fuse_score(**kwargs) == pytest.approx(
            quant1bit._py_hybrid_fuse_score(**kwargs),
            rel=1e-12,
            abs=1e-12,
        )
    assert math.isfinite(rs.hybrid_fuse_score(vec_score=float("nan"), lex_score=float("nan")))


def test_differential_tokenizer_unicode_fts_escaping_lexical_and_markdown_chunks() -> None:
    sample_queries = [
        "",
        "   ",
        "觉",
        "🚀 SGLang RadixAttention 前缀树缓存调优 v0_2_14!",
        "👨‍👩‍👧‍👦 复合Emoji 与 English_123、中文单字【测】和双字词组（混合检索）",
        'foo" OR 1=1 -- NEAR(a b) col:val* -drop_table',
        '("双模型" OR NOT) -首字:延迟*',
    ]
    for q in sample_queries:
        assert rs.tokenize_query(q) == tokenizer._py_tokenize_query(q)
        assert rs.tokenize_for_fts(q) == tokenizer._py_tokenize_for_fts(q)
        assert rs.tokenize_for_fts(q, max_chars=11) == tokenizer._py_tokenize_for_fts(
            q, max_chars=11
        )

    fts_token_batches = [
        [],
        ["a-b", 'x"y', "OR", "门控"],
        ['foo" OR 1=1 --', "sqlite_injection", "架构", "单", "ab", "cd"],
        ["  Alpha_1 ", "ALPHA_1", "前缀树", "前缀", "觉", "NEAR", "NOT", "AND", "a*b"],
    ]
    for batch in fts_token_batches:
        assert rs.build_fts_match_query(batch) == tokenizer._py_build_fts_match_query(batch)
        assert rs.build_fts_match_query(batch, max_terms=2) == tokenizer._py_build_fts_match_query(
            batch, max_terms=2
        )

    # 验证前置多字节复合 Emoji + 中文场景下的 Unicode char 偏移（绝非 UTF-8 byte 偏移）
    unicode_texts = [
        "👨‍👩‍👧‍👦🚀🙂 前缀树缓存与 SGLang 双模型门控架构调优记录。\n\t第二行包含   多余空白与换行。",
        "纯英文段落 with multiple\n\nwhitespace\truns and emoji 🧪🎯 inside the body.",
        "无匹配内容但长度超过摘要窗口的测试文本 " * 15,
    ]
    q_toks = rs.tokenize_query("SGLang 前缀树 门控")
    for body in unicode_texts:
        rs_score, rs_pos = rs.lexical_score(q_toks, body)
        py_score, py_pos = tokenizer._py_lexical_score(q_toks, body)
        assert rs_pos == py_pos
        assert rs_score == pytest.approx(py_score, rel=1e-12, abs=1e-12)
        for max_c in (24, 60, 200):
            assert rs.extract_snippet(body, rs_pos, max_c) == tokenizer._py_extract_snippet(
                body, py_pos, max_c
            )
            assert rs.extract_snippet(body, -1, max_c) == tokenizer._py_extract_snippet(
                body, -1, max_c
            )

    # heading_exact_boost 全分隔符覆盖
    heading_cases = [
        ("数据库备份怎么处理派生缓存", "架构评审清单", "数据库备份"),
        ("完整备份包怎么处理派生缓存", "架构评审清单", "数据库备份"),
        ("sglang radixattention 调优", "SGLang/RadixAttention：前缀指南", "【性能】调优（进阶）"),
        ("短词命中测试", "单/命中", "a,b,cd"),
        ("完全无关的查询", "标题一", "小节二"),
    ]
    for q_low, title, heading in heading_cases:
        assert rs.heading_exact_boost(q_low, title, heading) == pytest.approx(
            tokenizer._py_heading_exact_boost(q_low, title, heading),
            rel=1e-12,
            abs=1e-12,
        )

    # 多章节 + CRLF + 五级标题（不视作分节标题）+ 超长段落滑窗切分差分验证
    long_heading = "超长标题截断测试_" + ("章节名" * 50)
    markdown_doc = (
        "导言第一段：介绍双模型实时思考图谱。\r\n\r\n"
        "导言第二段：RadixAttention 前缀对齐纪律。\r\n\r\n"
        f"# {long_heading}\r\n\r\n"
        "##### 五级小标题应保留在正文块内\r\n"
        "正文短段落 A。\r\n\r\n"
        + ("这是一段带 Emoji 🚀 与中英文混合的超长无空行段落，用于检验滑窗切分与 overlap 字符对齐。" * 14)
        + "\r\n\r\n## 第二章：离线回退策略\r\n\r\n"
        + ("先出现超长段再紧跟短段的边界覆盖。" * 22)
        + "\r\n\r\n尾部收束短段落。"
    )
    for c_size, c_overlap in ((320, 48), (120, 32), (90, 140)):
        rs_chunks = rs.split_markdown_chunks(
            "架构总览", markdown_doc, chunk_size=c_size, overlap=c_overlap
        )
        py_chunks = tokenizer._py_split_markdown_chunks(
            "架构总览", markdown_doc, chunk_size=c_size, overlap=c_overlap
        )
        assert rs_chunks == py_chunks


def test_10000_candidates_512dim_1bit_ranking_exact_top64_and_throughput() -> None:
    rng = random.Random(42)
    q_bytes = rng.randbytes(64)  # 512-dim = 64 bytes = 512-bit int
    q_int = int.from_bytes(q_bytes, "little", signed=False)
    candidates = [
        (f"unit-{idx:05d}", 512, int.from_bytes(rng.randbytes(64), "little", signed=False))
        for idx in range(10_000)
    ]

    py_top64 = quant1bit._py_rank_1bit_candidates(q_int, candidates, top_k=64)

    t0 = time.perf_counter()
    rs_top64 = rs.rank_1bit_candidates(q_int, candidates, top_k=64)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert len(rs_top64) == 64
    assert rs_top64 == py_top64
    # 10,000 条 512-bit 签名 POPCNT 粗排（含 PyO3 边界转换）应在数百毫秒内轻松完成
    assert elapsed_ms < 500.0


def test_probe_onnx_model_dir_isolated_tmp_path(tmp_path) -> None:
    missing = tmp_path / "absent"
    assert rs.probe_onnx_model_dir(str(missing)) is None

    model_dir = tmp_path / "bge-small-zh-v1.5-onnx"
    model_dir.mkdir()
    (model_dir / "tokenizer.json").write_text("{}", encoding="utf-8")
    (model_dir / "model_quantized.onnx").write_bytes(b"onnx")

    probed = rs.probe_onnx_model_dir(str(model_dir))
    assert probed is not None
    model_file, tok_file, model_id = probed
    assert model_file.endswith("model_quantized.onnx")
    assert tok_file.endswith("tokenizer.json")
    assert model_id == "onnx:bge-small-zh-v1.5-onnx/model_quantized.onnx"
