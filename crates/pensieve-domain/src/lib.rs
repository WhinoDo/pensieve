//! Core zero-I/O domain primitives, three-coordinate text spans, canonical JSON, and frozen invariants.

#![forbid(unsafe_code)]

pub mod canonical;
pub mod invariants;
pub mod spans;

pub use canonical::{canonical_json, content_hash_32, sha256_hex, CanonicalError, MAX_JSON_DEPTH};
pub use invariants::{
    pin_reference, CardKind, DevStatus, InvariantError, LlmDialect, MobileSyncLimits, NodeOrigin,
    NodeStage, PinnedReference, PrimaryPromptReferences, Qwen4Effort, RagRelation,
    UnpinnedRagCandidate, FROZEN_MOBILE_SYNC_LIMITS, MOBILE_SYNC_CONTRACT_VERSION,
    MOBILE_SYNC_DEFAULT_OWNER,
};
pub use spans::{
    encode_wire_spans, normalize_accepted_spans, slice_by_codepoints, validate_wire_spans,
    verify_evidence_quote, wire_to_codepoints, CodePointRange, CodePointSpan, SpanError,
    TextCoordIndex, Utf16Range, Utf8ByteRange, WireSpan, MAX_ACCEPTED_SPANS,
};
