# Pensieve

[简体中文](README.md) | **English**

**A local-first thinking graph workbench that grows alongside your writing.**

Write freely in the standalone desktop app—or reason through complex plans in the right-hand sidebar of Claude Code, Codex, and Antigravity. Whenever you pause, Pensieve streams structured IBIS **semantic cards** backed by strict Unicode slice verification, **formula cards** checked for symbolic algebraic equivalence, and git-like **checkpoints** for lossless branching and rollback. Everything lives in local SQLite by default, powered offline by a dual-model SGLang stack (`:30001` millisecond zero-output-token gate + `:30000` `RadixAttention` prefix reuse) or out-of-the-box with a single OpenAI-compatible cloud API key—while turning your human-confirmed daily trade-offs into a traceable personal judgment dataset that fine-tunes your own `0.6B` cognitive gateway.

[![License](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
[![Release](https://img.shields.io/badge/Release-v0.2.14-brightgreen.svg)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](pyproject.toml)
[![Node](https://img.shields.io/badge/Node-22.19%2B-339933.svg)](package.json)

### 75-Second Real-Product Demo Video (1080p with Audio)

https://github.com/user-attachments/assets/0e9d989b-a13c-417c-883d-d22fe33320f4

| Timestamp | Chapter | What You Will See |
| :--- | :--- | :--- |
| `00:17` | **Write-to-Graph Realtime Stream** | Write naturally on the left while structured IBIS semantic cards stream onto the canvas on every pause |
| `00:28` | **Source-Span Traceability** | Click any card to highlight its exact Unicode code-point slice in your raw prose |
| `00:35` | **Multi-Perspective Layouts** | Vertical & horizontal layouts, semantic zoom LOD, and the zero-blur 120fps horizon canvas |
| `00:41` | **Action Wheel Divergence** | Summon the radial action wheel on any card to deepen, challenge counterexamples, or break down action steps |
| `00:46` | **Cross-Board Atlas & Knowledge Base** | Multi-board Knowledge Atlas constellation view, inbox PDF/doc deep-dive, and zero-VRAM sidecar retrieval |
| `01:03` | **Light Theme & Publication Export** | Instant Dark/Light theme & dual-palette Radix Tree icon switch, plus publication-grade `.svg` / `.png` / `.xmind` / `.canvas` / `.mmd` export |

### Why Pensieve?

Linear documents flatten branching trade-offs during deep technical or personal reasoning, while manual whiteboards break writing flow with box-drawing bookkeeping. Meanwhile, conventional AI note apps either fire heavyweight LLM requests on every keystroke pause or silently paraphrase your prose until you can no longer tell which thought was originally yours.

Pensieve keeps **your raw prose as the single source of truth** (`raw.slice(start, end) === quote`), uses a tiny `0.6B` zero-output-token gate on `:30001` to filter noise before invoking the main generator on `:30000`, and aligns thought checkpoints with SGLang `RadixAttention` prefix trees so branching reasoning stays fast, verifiable, and 100% local-first.

### Pick Your Entry Point in 30 Seconds

| Surface | Best For | Fastest Way to Start |
| :--- | :--- | :--- |
| **1. Dual-Model Local SGLang (`local_sglang`)** | AMD Radeon PRO W7900D (48GB ROCm) / NVIDIA 12GB+ GPUs & offline hackathon evaluation | Run `./scripts/hackathon_start.sh` (or `--profile local-12g`) for full offline dual-model execution ([Way 1](#way-1-local-dual-model-sglang-offline-reproduction-w7900d-48gb--12gb-nvidia)) |
| **2. Single Cloud API Key (`cloud_api`)** | MacBooks & ultrabooks without a discrete GPU | Paste any single OpenAI / DeepSeek / Gemini / Zhipu API key; `:30001` auto-short-circuits in 0ms with token-saving debounce ([Way 2](#way-2-zero-gpu-single-cloud-api-key-mode)) |
| **3. 30-Second Zero-Config Sample & `--mock`** | Instant UI, checkpoint rollback & formula preview without any GPU or API key | Click **"Load Sample Thinking Board"** on an empty desktop canvas, or run `./scripts/hackathon_start.sh --mock` ([Way 3](#way-3-30-second-zero-config-sample-thinking-board----mock-mode)) |
| **4. IDE Sidebar Thinking Board (MCP App)** | Untangling long debugging chains & architecture trade-offs inside Claude Code / Codex / Antigravity | Reuses the host IDE model with **zero local GPU or extra API key**, then silently merges boards back into local SQLite ([IDE MCP App](#claude-code--codex--antigravity-sidebar-mcp-app)) |

---

## Core Capabilities & Engineering Invariants

- **Realtime IBIS Thinking Graph & Targeted Node Divergence**: Streams unified IBIS semantic cards (`issue` / `conclusion` / `formula` / `fact` / `action` / `option` / `pro` / `con` / `ghost_question` / `source`) rendered at 60fps via `@xyflow/react` + `d3-hierarchy` damped `requestAnimationFrame` interpolation + `Motion v12`. Supports drag-pinned coordinates, subtree folding, cross-branch reference edges, symbolic LaTeX formula equivalence checking, and per-node localized divergence (*Deepen*, *Counterexamples & Boundaries*, *Action Steps*, *Broad Exploration*).
- **Strict Unicode Slice Verification & Origin Isolation**: Every graph node, personal fact/preference candidate, and judgment case extracted from prose is verified against half-open Unicode code-point offsets (`raw.slice(start, end) === quote`). Prose remains the sole source of truth; pruning (`prune.ts`) applies strictly to `origin === 'body'` nodes so node-divergent subtrees and literature `source` nodes are never accidentally wiped, and unreviewed candidates never pollute long-term personal memory.
- **`RadixAttention` Checkpoint Prefix Alignment**: Every reasoning milestone persists to `thought_checkpoints` with timeline hover diffing and one-click lossless branching (archiving older branches cleanly). Main generation prompts append strictly in parent-to-child checkpoint order with byte-immutable solidified blocks to maximize SGLang `RadixAttention` KV cache hits. `Qwen4` `reasoning_effort` routing is strictly typed to `Literal["off", "low", "high", "xhigh"]`.
- **Zero-VRAM Offline Sidecar RAG, Knowledge Atlas & Publication Exports**: Runs hybrid local retrieval asynchronously outside the critical generation path (SQLite FTS/lexical + optional CPU INT8 ONNX `bge-small-zh-v1.5`, 0 GPU VRAM) and surfaces neutral `📎` **sidecar references**. Unpinned sidecar hits are strictly isolated from the `:30000` prompt until explicitly pinned. Explore cross-board connections in the zoom-adaptive **Knowledge Atlas**, attach local PDF/DOCX/XLSX/CSV/MD/TXT references to spawn span-grounded `source` nodes, and export multi-compartment vector `.svg`, high-DPI `.png`, `.dossier.md`, `.xmind`, Obsidian `.canvas`, `.opml`, or `.mmd`.
- **Verifiable Personal Judgment Dataset & `0.6B` Personalization Loop**: Passively records canvas curation actions and soft IBIS routing preferences (`thinking_routing_cases`) during writing. After capture, a sandboxed tool-less Pi Agent extracts structured candidates; only items with explicit human review **and** separate **training authorization** export into deterministic, leakage-free AgentJev packages—feeding a built-in, `peft`-free pure-PyTorch LoRA pipeline that fine-tunes `Qwen3-0.6B` and hot-reloads weights onto `:30001` via `/update_weights_from_disk` with anchor-set regression gating.
- **Single-Trunk Tri-Mode Runtime, Companion Parallel IDE Hooks & Electron Desktop**: Automatically adapts across `local_sglang`, `hybrid`, and `cloud_api` without switching branches; pairs with zero-dependency Antigravity/Codex/Claude Code companion parallel hooks & outline-folding MCP App; and ships as a standalone macOS/Windows Electron desktop app with live Dark/Light **Pensieve Radix Tree** icons, OS `safeStorage` encryption, and Ed25519-signed resource hot updates.

---

## Architecture Overview

```mermaid
flowchart LR
  subgraph Client["Desktop & Web Clients (Electron / Browser / MCP App)"]
    UI["React 19 + Strict TypeScript (Zero any)<br/>Free Writing · Thinking Graph (@xyflow/react + Motion) · Inbox · Review & Export"]
  end

  subgraph Core["Local Service Foundation (FastAPI + SQLite :8095)"]
    API["server/main.py + PensieveModule Plugins<br/>thinking / routing_dataset / writing / diary / review / inbox / export / sync"]
    DB[("Local SQLite<br/>schema v30 · backup v19")]
    RAG["0-VRAM Sidecar Retrieval<br/>SQLite FTS/Lexical + CPU INT8 ONNX bge-small-zh"]
    PI["Sandboxed Pi Agent Runtime<br/>agent-runtime (Zero External Tool Execution)"]
    API --> DB
    API --> RAG
    API --> PI
  end

  subgraph Inference["Dual-Model Local SGLang Stack (Optional Cloud API)"]
    GATE["Decision Gate (:30001)<br/>Qwen3-0.6B · POST /v1/decisions<br/>0 Output Tokens (<30ms target)"]
    MAIN["Main Generator (:30000)<br/>Qwen4-35B-A3B / Qwen3-4B-FP8<br/>Dynamic reasoning_effort · RadixAttention · Streaming NDJSON"]
    DEEP["Optional Tier-2 OpenAI-Compatible API<br/>Triggered Only on Explicit Broad Exploration"]
  end

  UI <-->|"HTTP / SSE (text/event-stream)"| API
  API -->|"Update Gate / Effort Routing / RAG Filter"| GATE
  API -->|"Streaming Incremental Graph Ops & Node Divergence"| MAIN
  API -.->|"Explicit Click · Graceful Offline Fallback"| DEEP
```

---

## Three-Way Quick Start

Prerequisites for running from source: **Python 3.12+** and **Node.js 22.19+** (desktop installers bundle everything and require neither).

### Common Repository Bootstrap

```bash
git clone https://github.com/WhinoDo/pensieve.git
cd pensieve

python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt

npm ci --prefix agent-runtime --ignore-scripts
npm ci --prefix frontend
npm run build --prefix frontend
```

### Runtime Mode Auto-Detection Matrix

Pensieve selects its runtime topology automatically from `PENSIEVE_LLM_BASE_URL`, `:30001` decision endpoint availability, and `PENSIEVE_OFFLINE`:

| Runtime Mode | Target Hardware & Scenario | `:30001` Gate & LoRA Loop | Pause Debounce & Protocol Adaptation |
| :--- | :--- | :--- | :--- |
| **`local_sglang` (Flagship / Offline Default)** | AMD W7900D 48GB ROCm / NVIDIA 12GB+ CUDA; air-gapped writing & hackathon evaluation | Live `:30001` `/v1/decisions` zero-token probability gate + `0.6B` LoRA hot-reload | `420ms / 1200ms` low-latency cadence; preserves `XGrammar` & `Qwen4`/`Qwen3` reasoning effort |
| **`hybrid` (Daily Workstation)** | Local GPU for zero-bill realtime cards + flagship cloud LLM on hard branches | Realtime typing uses local `:30001` gate and logs personal routing dataset | `420ms / 1200ms` local stream; explicit *Broad Exploration* calls `PENSIEVE_DEEP_LLM_*` |
| **`cloud_api` (Zero-GPU Instant Start)** | MacBook / ultrabook with a single OpenAI / DeepSeek / Gemini / Zhipu API key | 0ms short-circuit bypasses `:30001` via local heuristics (still preserves human `gold` soft labels) | Relaxed `1200ms / 2000ms` + 4-char minimum delta; auto-strips `top_k` & caches `json_schema` support |

### Way 1: Local Dual-Model SGLang Offline Reproduction (W7900D 48GB & 12GB NVIDIA)

`scripts/hackathon_start.sh` (which forwards directly to `scripts/start_local_sglang.sh`) enables strict offline mode (`PENSIEVE_OFFLINE=1`, `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`) by default and auto-detects AMD ROCm (`rocm-smi` / `rocminfo` / `/dev/kfd`) or NVIDIA CUDA:

```bash
# 1) Dry-run hardware & argument inspection (prints resolved commands without spawning processes)
./scripts/hackathon_start.sh --dry-run

# 2) One-command offline launch on AMD Radeon PRO W7900D 48GB (or auto-detected GPU)
#    Spawns :30001 (Qwen3-0.6B decision gate) + :30000 (Qwen4-35B-A3B main engine) + :8095 (Pensieve)
./scripts/hackathon_start.sh

# 3) 12GB consumer NVIDIA GPU profile (e.g. RTX 4070 Super: Qwen3-0.6B + Qwen3-4B-FP8)
./scripts/hackathon_start.sh --profile local-12g
```

To point at pre-staged offline weight directories on an evaluation machine:

```bash
export PENSIEVE_MAIN_MODEL="/models/Qwen4-35B-A3B-INT4"
export PENSIEVE_MAIN_SERVED_NAME="Qwen4-35B-A3B"
export PENSIEVE_DECISION_MODEL="/models/Qwen3-0.6B"
export PENSIEVE_DECISION_SERVED_NAME="Qwen/Qwen3-0.6B"
export PENSIEVE_EMBEDDING_MODEL_PATH="/models/bge-small-zh-v1.5-onnx"   # Optional 0-VRAM CPU ONNX
export PENSIEVE_BIND_HOST="0.0.0.0"                                     # Optional LAN access

./scripts/hackathon_start.sh
# Open http://127.0.0.1:8095/write (default demo password: pensieve-demo)
```

> **Optional CPU ONNX embeddings & hybrid cloud fallback**: While online, run `.venv/bin/python tools/download_embedding_model.py` to pre-cache the 0-VRAM CPU INT8 ONNX model (`bge-small-zh-v1.5`); if absent offline, sidecar RAG degrades smoothly to SQLite lexical search with zero errors. For `hybrid` mode, set `PENSIEVE_OFFLINE=0` and configure `PENSIEVE_DEEP_LLM_BASE_URL / MODEL / API_KEY` (see [.env.example](.env.example)). Windows WSL2 + 12GB RTX 4070 Super setup is automated in [scripts/setup_wsl_4070s.sh](scripts/setup_wsl_4070s.sh), and hackathon evaluation details are documented in [docs/hackathon/BUILD_ON_SGLANG_2027.md](docs/hackathon/BUILD_ON_SGLANG_2027.md).

### Way 2: Zero-GPU Single Cloud API Key Mode

Run Pensieve on any laptop with a single OpenAI-compatible endpoint (or choose the **"Cloud API Out-of-the-Box"** one-click preset inside the Electron desktop app's `Model Settings`):

```bash
cp .env.example .env
# Edit .env:
#   1. Set PENSIEVE_AUTH_PASSWORD and your PENSIEVE_LLM_BASE_URL / MODEL / API_KEY (<YOUR_API_KEY>)
#   2. Leave PENSIEVE_DECISION_BASE_URL commented out and set PENSIEVE_OFFLINE=0
# Pensieve auto-switches to cloud_api mode: sanitizes SGLang-only fields, caches json_schema support,
# bypasses :30001 in 0ms, and enables 1.2s token-saving debounce.
set -a && source .env && set +a
.venv/bin/python -m server.main
# Open http://127.0.0.1:8095/write
```

### Way 3: 30-Second Zero-Config Sample Thinking Board & `--mock` Mode

No GPU and no API key handy? You can still explore the full 60fps canvas, checkpoint branching ruler, and symbolic formula cards immediately:

- **In the Desktop App**: Launch Pensieve and click **"Load Sample Thinking Board"** directly on the empty canvas—zero model configuration required.
- **From the Terminal (`--mock` engine)**:

```bash
./scripts/hackathon_start.sh --mock
# Open http://127.0.0.1:8095/write (default demo password: pensieve-demo)
```

---

## Claude Code / Codex / Antigravity Sidebar MCP App

Pensieve implements the **MCP Apps** specification (SEP-1865), letting your host AI coding assistant render and update interactive IBIS **thinking boards** right inside the IDE side panel—with **zero local GPU and zero extra API keys**:

```bash
# Build the single-file offline MCP App bundle and install into Antigravity
npm run build:mcp-app --prefix frontend
python3 tools/build_plugins.py --install-antigravity

# Or issue a scoped local bearer token in Desktop ("Data -> Agent Access") for Claude Code:
claude mcp add pensieve -s user -e PENSIEVE_AGENT_TOKEN=psv_xxx -- python3 "$(pwd)/tools/pensieve_agent.py" mcp
```

- Export any thinking board directly to `.svg`, `.png`, `.xmind`, Obsidian `.canvas`, `.opml`, or Mermaid `.mmd`.
- If the Electron desktop app is closed, the MCP server writes to an isolated sidecar SQLite database and idempotently merges boards into your main local database on next desktop launch. See [External AI Agent & MCP App Integration Guide](docs/agent-integration.md).

---

## Electron Desktop App & Unsigned Installer First-Launch Guide

### Running or Packaging the Desktop Client from Source

```bash
pip install -r clients/desktop/requirements-build.txt
npm ci --prefix clients/desktop

# Start the local-first desktop app in development mode (uses local SQLite automatically)
npm start --prefix clients/desktop

# Build platform installers (outputs to clients/desktop/release/)
npm run dist:mac --prefix clients/desktop   # macOS DMG + ZIP (arm64 / x64)
npm run dist:win --prefix clients/desktop   # Windows NSIS EXE (x64)
```

### macOS & Windows Unsigned Installer First-Launch Guide

Because Pensieve is distributed as a free, open-source project without commercial Apple Developer ID notarization or a paid Windows EV code-signing certificate, macOS Gatekeeper and Windows Defender SmartScreen will prompt on **first launch only** (subsequent in-app Ed25519-signed hot updates will not re-trigger OS warnings).

#### 1. Verify Installer SHA-256 Checksum (Recommended)

Compare your downloaded installer against `SHA256SUMS.txt` attached to every GitHub Release:

```bash
# macOS / Linux Terminal
shasum -a 256 Pensieve-*-arm64.dmg
# Or verify directly against SHA256SUMS.txt in the same folder:
shasum -a 256 -c SHA256SUMS.txt --ignore-missing
```

```powershell
# Windows PowerShell
Get-FileHash .\Pensieve-Setup-*-x64.exe -Algorithm SHA256
```

#### 2. macOS First Launch (Gatekeeper: *"Apple could not verify…"* or *"is damaged and can't be opened"*)

Drag `Pensieve.app` into `/Applications`, then choose either method:

- **Method A — Terminal One-Liner (Fastest, also fixes false *"is damaged"* quarantine prompts on Apple Silicon)**:
  ```bash
  xattr -cr /Applications/Pensieve.app
  ```
  Then double-click `Pensieve.app` normally.
- **Method B — Finder & System Settings (No Terminal)**:
  1. In **Finder → Applications**, **Right-click (or `Control`-click) `Pensieve.app` → Open**.
  2. If macOS still blocks launch (macOS 15 Sequoia+), open **System Settings → Privacy & Security**, scroll to the **Security** section at the bottom, and click **Open Anyway**.

#### 3. Windows First Launch (SmartScreen: *"Windows protected your PC"*)

1. Double-click `Pensieve-Setup-*-x64.exe`. When the blue Windows SmartScreen dialog appears, click **More info**.
2. Confirm the filename matches your verified `Pensieve-Setup-*-x64.exe`, then click **Run anyway** at the bottom right to complete installation.
3. Reinstalling or upgrading over an existing installation automatically preserves your local SQLite data under `%APPDATA%\Pensieve\`.

See [Desktop & Client Architecture Guide](docs/clients.md) for data directory details, `safeStorage` key encryption, and Ed25519 hot-update internals.

---

## Repository Structure

```text
pensieve/
├── server/               # FastAPI + SQLite local core, thinking graph engine, sidecar RAG, migrations & plugins
├── frontend/             # Vite + Strict TypeScript (zero explicit any) + React 19 UI, MCP App & Playwright E2E
├── clients/desktop/      # Electron local-first cross-platform desktop client (macOS / Windows)
├── agent-runtime/        # Sandboxed Pi Agent runtime (zero external tool execution permissions)
├── js/                   # Shared schema v2 validation core (js/core.js) & lightweight signal kernel (js/pensieve/)
├── scripts/              # Dual-model SGLang launchers (start_local_sglang.sh / hackathon_start.sh / setup_wsl_4070s.sh)
├── tools/                # Desktop packager, ONNX model downloader, dataset exporter, LoRA tuner & benchmark tools
├── seed/                 # Synthetic public demo & benchmark replay fixtures (zero personal data)
├── docs/                 # Architecture specs, client & server guides, ADRs, and SGLang hackathon baseline docs
├── deploy/               # Reference systemd + Nginx configs for optional self-hosted sync servers
└── tests/                # Full Python backend, schema migration, backup, sync contract, and Node kernel test suites
```

---

## Development & Verification

```bash
# Python backend test suite (runs purely against isolated temporary SQLite databases)
.venv/bin/python -m pytest -q

# Shared JS core & signal framework unit tests
node tests/test-core.mjs
node tests/test-framework.mjs

# Sandboxed Pi Agent runtime & Electron desktop unit tests
npm test --prefix agent-runtime
npm test --prefix clients/desktop

# Frontend strict TypeScript + zero-any check & production build
npm run check --prefix frontend
npm run build --prefix frontend

# End-to-end Playwright suite (automatically spawns temporary backend & mock LLM)
npm run e2e --prefix frontend
```

---

## Documentation Map

- [Domain Glossary](GLOSSARY.md)
- [Frontend Architecture & OpenAPI Type Generation](docs/frontend.md)
- [Server Micro-Framework & Plugin Guide](docs/server-framework.md)
- [Desktop Client Architecture, Packaging & Hot Updates](docs/clients.md)
- [External AI Agent & IDE Sidebar MCP App Guide](docs/agent-integration.md)
- [Realtime Thinking Graph Architecture Spec](docs/architecture/realtime-thinking-graph.md)
- [Node-Divergent Thinking Graph & Literature Source Spec](docs/architecture/node-divergent-thinking-graph.md)
- [Personal Routing Dataset & 0.6B Cognitive Gateway Fine-Tuning Spec](docs/architecture/personal-routing-dataset-loop.md)
- [Optional Self-Hosted Deployment Reference](deploy/README.md)
- [Contributing & Branch Guidelines](CONTRIBUTING.md) · [Security Policy](SECURITY.md) · [Changelog](CHANGELOG.md)
- [Build on SGLang 2027 Baseline & Offline W7900D Evaluation Guide](docs/hackathon/BUILD_ON_SGLANG_2027.md)

---

## License

Pensieve is open-sourced under the **Apache License 2.0**. See [LICENSE](LICENSE) for full terms.
