# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-16

Initial open-source release of **Pensieve** — a local-first real-time thinking graph and verifiable personal judgment dataset workstation, also serving as the pre-competition open-source baseline (`v0.1.0`) for the "Build on SGLang" Hackathon.

### Added

- **Real-Time Thinking Graph & Divergent Node Exploration**
  - Unified IBIS semantic card graph (`issue`, `fact`, `option`, `pro`, `con`, `ghost_question`, `source`) rendered with `@xyflow/react`, `d3-hierarchy` spring-damped positioning, and `Motion v12` micro-interactions.
  - Streaming NDJSON Graph Ops over SSE (`POST /api/thinking/stream`) with graceful preemption on continued typing, IME (`isComposing`) protection, and pinned-coordinate anchoring.
  - Arbitrary node divergent exploration (`POST /api/thinking/diverge`, `POST /api/thinking/nodes/adopt`, `POST /api/thinking/synthesize`) supporting drill-down, counterexamples, action breakdown, and optional broad exploration.
- **Dual-Model SGLang Orchestration & Prefix-Cache Alignment**
  - Millisecond zero-output-token gating via SGLang `/v1/decisions` (`:30001`, e.g., `Qwen/Qwen3-0.6B`) for update filtering, thinking-move classification, complexity scoring, and sidecar RAG routing.
  - Dynamic `reasoning_effort` routing (`off` / `low` / `high` / `xhigh`) to the primary generation engine (`:30000`, e.g., `Qwen4-35B-A3B` or 12GB `Qwen/Qwen3-4B-FP8`) with Checkpoint-tree prompt prefix alignment for `RadixAttention` cache reuse.
  - One-click local SGLang launcher (`scripts/start_local_sglang.sh` with `scripts/hackathon_start.sh` compatibility entrypoint) supporting AMD ROCm (W7900D 48GB), NVIDIA CUDA, 12GB lightweight profile (`--profile local-12g`), and GPU-free `--mock` demo mode.
- **Thought Checkpoints & Non-Destructive Branch Rollback**
  - Persistent `thought_checkpoints` branching timeline (`GET/POST /api/thinking/checkpoints`, `POST /api/thinking/rollback`) with hover diff preview and archived branch folding.
- **Sidecar Offline RAG & Node-Level Document References**
  - Zero-VRAM local retrieval (`server/memory/sidecar_rag.py`, `server/memory/reference_store.py`) combining SQLite FTS/lexical matching and optional CPU INT8 ONNX Chinese embeddings (`bge-small-zh-v1.5`, downloadable via `tools/download_embedding_model.py`).
  - Node-level document attachment (`POST /api/thinking/references/attach`, `GET /api/thinking/references/{doc_id}`), side-panel reader, text-selection sub-source creation, and explicit user-approved reference pinning (`POST /api/thinking/pin-reference`).
- **Verifiable Personal Judgment Dataset & Training Export**
  - Freeform daily writing with immutable revisions, Unicode code-point evidence slice verification, Pi Agent extraction (`agent-runtime/`), human-in-the-loop review, and explicit per-item training authorization.
  - Multi-format local document inbox (Markdown, TXT, CSV, TSV, XLSX, DOCX, text PDF) with preview, deduplication, and batch undo.
  - Deterministic split snapshots and export pipelines (`personal-jsonl`, `fact-qa-jsonl`, `decision-v2`, AgentJev router training packages via `tools/export_agentjev.py` and `tools/prepare_pensieve_data.py`).
  - Versioned SQLite schema migrations (`1`–`21`) and full backup/empty-database restore (`v2`–`v13`).
- **Local-First Electron Desktop Client & Open-Source Tooling**
  - Cross-platform Electron desktop application (`clients/desktop/`) bundling React frontend, FastAPI + SQLite backend, and Node Pi runtime with `safeStorage`-encrypted model settings and macOS/Windows packaging workflows (`.github/workflows/desktop.yml`).
  - Apache-2.0 license, `CONTRIBUTING.md`, `SECURITY.md`, `.env.example`, self-hosting reference (`deploy/README.md`), and hackathon baseline guide (`docs/hackathon/BUILD_ON_SGLANG_2027.md`).
