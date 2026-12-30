<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="clients/desktop/build/icon.png">
    <source media="(prefers-color-scheme: light)" srcset="clients/desktop/build/icon-light.png">
    <img src="clients/desktop/build/icon.png" width="112" alt="Pensieve App Icon">
  </picture>
</p>

<h1 align="center">Pensieve</h1>

<p align="center">
  <strong>A local-first thinking graph workbench that grows alongside your writing</strong><br>
  Write naturally on the left while every pause streams traceable IBIS semantic cards on the right—or open it inside your coding IDE sidebar.
</p>

<p align="center">
  <a href="https://github.com/WhinoDo/pensieve/releases/latest"><strong>Download Desktop</strong></a>
  &nbsp; · &nbsp;
  <a href="#getting-started">Getting Started</a>
  &nbsp; · &nbsp;
  <a href="#what-you-can-do">Features</a>
  &nbsp; · &nbsp;
  <a href="#think-alongside-your-coding-agent">IDE Sidebar MCP App</a>
  &nbsp; · &nbsp;
  <a href="#local-sglang--runtime-modes">Local SGLang</a>
  &nbsp; · &nbsp;
  <a href="CHANGELOG.md">Changelog</a>
  &nbsp; · &nbsp;
  <a href="README.md">简体中文</a>
</p>

<p align="center">macOS (Apple Silicon / Intel) · Windows 10/11 · v0.2.14 · 简体中文 / English · Apache-2.0</p>

https://github.com/user-attachments/assets/f11623d2-5b0d-4c44-a105-18fa3f897e12

<p align="center">
  <sub>75-second real-product demo (1080p with audio): Write-to-Graph · Source Traceability · Multi-Perspective Layouts · Action Wheel · Cross-Board Atlas · Publication Export</sub>
</p>

<details>
<summary>View 75-second demo chapter timestamps</summary>

| Time | Chapter | Highlights |
| --- | --- | --- |
| `00:17` | **Write-to-Graph Stream** | Write naturally on the left as IBIS semantic cards stream onto the canvas on every pause |
| `00:28` | **Source-Span Traceability** | Click any card to highlight its exact Unicode code-point slice in your raw prose |
| `00:35` | **Multi-Perspective Layouts** | Vertical & horizontal layouts, semantic zoom LOD, and the zero-blur 120fps horizon canvas |
| `00:41` | **Action Wheel Divergence** | Summon the radial action wheel on any card to deepen, test counterexamples, or split action steps |
| `00:46` | **Cross-Board Atlas & Inbox** | Multi-board Knowledge Atlas constellation, PDF/doc deep-dive, and zero-VRAM sidecar retrieval |
| `01:03` | **Light Theme & Export** | Instant Dark/Light theme & Radix Tree icon switch, plus `.svg` / `.png` / `.xmind` / `.canvas` / `.mmd` export |

</details>

## Getting Started

**Try it in 10 seconds with zero setup** — Launch the desktop app and click **"Load Sample Thinking Board"** on the empty canvas. Explore checkpoint branching, exact prose highlights, and symbolic formula equivalence without a GPU or API key.

**One-click runtime presets** — Open **Model Settings** and pick **Dual-Model Local SGLang**, **Hybrid (Local + Cloud Deep Exploration)**, or **Single Cloud API Key**. Laptops without a discrete GPU work out-of-the-box with any OpenAI / DeepSeek / Gemini / Zhipu compatible key, encrypted via OS Keychain / DPAPI.

**Everything stays local by default** — Your notes, thinking boards, checkpoints, and inbox excerpts live in local SQLite. Minor updates arrive in-app via Ed25519-signed resource hot updates without reinstalling.

1. **Install** — Download the installer for your platform from [GitHub Releases](https://github.com/WhinoDo/pensieve/releases/latest): `.dmg` for macOS (`arm64` for Apple Silicon, `x64` for Intel) or `Pensieve-Setup-*-x64.exe` for Windows.
2. **Launch** — The desktop app bundles React, FastAPI, SQLite, and the sandboxed Pi runtime. Write offline immediately, or configure a model preset in **Model Settings**.
3. **Write and watch the graph grow** — Draft freely on the left. Each natural pause streams structured issues, conclusions, facts, pros/cons, formulas, and action steps on the right.
4. **Trace and diverge** — Click any card to highlight its exact source sentence in your prose, or summon the radial action wheel to deepen, find counterexamples, or break down steps without mutating your text.
5. **Branch and export** — Scrub the checkpoint timeline to preview diffs and branch losslessly, or export publication-grade `.svg`, high-DPI `.png`, `.dossier.md`, `.xmind`, Obsidian `.canvas`, or `.mmd`.

> [!NOTE]
> Pensieve is distributed as free open-source software without commercial Apple notarization or a paid Windows EV certificate, so OS Gatekeeper / SmartScreen will prompt on **first launch only** (subsequent Ed25519 in-app hot updates will not re-trigger warnings). Verify your download against `SHA256SUMS.txt` attached to each release.

<details>
<summary>macOS / Windows unsigned first-launch guide & SHA-256 verification</summary>

- **Verify SHA-256**:
  - macOS / Linux: `shasum -a 256 -c SHA256SUMS.txt --ignore-missing`
  - Windows PowerShell: `Get-FileHash .\Pensieve-Setup-*-x64.exe -Algorithm SHA256`
- **macOS (*"Apple could not verify…"* or Apple Silicon *"is damaged"*)**:
  - Drag `Pensieve.app` to `/Applications` and run `xattr -cr /Applications/Pensieve.app`, then open normally;
  - Or right-click `Pensieve.app` in **Finder → Applications → Open**, then confirm **Open Anyway** in **System Settings → Privacy & Security**.
- **Windows (SmartScreen *"Windows protected your PC"*)**:
  - Click **More info** → **Run anyway**. Upgrading in place preserves `%APPDATA%\Pensieve\` automatically.
- Full details live in the [Desktop & Client Guide](docs/clients.md).

</details>

## What You Can Do

| Goal | How Pensieve Handles It |
| --- | --- |
| Turn messy prose into structure | Write linearly or in thinking cells; pauses stream IBIS semantic cards with drag-pinned coordinates on a zero-blur 120fps horizon canvas. |
| Verify AI never paraphrased you | Every prose-derived card validates half-open Unicode code-point offsets (`raw.slice(start, end) === quote`) and highlights the exact span on click. |
| Push deeper on one branch | Summon the action wheel on any card to deepen, challenge counterexamples, or generate action steps—protected from prose pruning. |
| Check math derivations | Render inline and block LaTeX formula cards with automatic symbolic algebraic equivalence checks (`≡ Equivalent`) and clean horizontal scrolling. |
| Backtrack without losing ideas | Save reasoning milestones as git-like checkpoints; hover the timeline to diff states and branch losslessly while archiving older paths. |
| Study PDFs & docs with provenance | Drop PDF, DOCX, XLSX, CSV, Markdown, or TXT files into the Inbox, excerpt spans into grounded `source` nodes, and get 0-VRAM sidecar recalls. |
| See connections across boards | Press <kbd>⌘⇧G</kbd> to open the zoom-adaptive **Knowledge Atlas** constellation with isolated-node filtering, focus zoom, and co-citation links. |
| Share or move to other tools | Export multi-compartment vector `.svg`, high-DPI `.png`, `.dossier.md`, `.xmind`, Obsidian `.canvas`, `.opml`, or Mermaid `.mmd`. |
| Match your workspace aesthetics | Switch Dark/Light themes and live **Pensieve Radix Tree** dual-palette app icons (updating Dock, taskbar, and brand mark instantly). |

### Think Alongside Your Coding Agent

With **zero local GPU and zero extra API keys**, Pensieve also runs inside **Claude Code, Codex, and Antigravity** as a native **MCP Apps** (SEP-1865) side-panel thinking board.

> Trace why our retry state machine deadlocks, and lay out the evidence, pitfalls, and fix options on the sidebar board.

Companion lifecycle hooks and a zero-dependency background worker grow cards live as you work (with an in-panel `smart` / `always` / `off` switcher and outline tree folding). When the desktop app is closed, boards persist to an isolated sidecar SQLite store and merge idempotently into your main desktop database on next launch.

<details>
<summary>One-command setup for Antigravity, Codex, and Claude Code</summary>

```bash
# Build the single-file offline MCP App bundle and install into Antigravity
npm run build:mcp-app --prefix frontend
python3 tools/build_plugins.py --install-antigravity

# Or issue a scoped local bearer token in Desktop ("Data -> Agent Access") for Claude Code
claude mcp add pensieve -s user -e PENSIEVE_AGENT_TOKEN=psv_xxx -- python3 "$(pwd)/tools/pensieve_agent.py" mcp
```

See the [External AI Agent & MCP App Guide](docs/agent-integration.md) for permission scopes and tool references.

</details>

## Tips & Shortcuts

| Action | Shortcut |
| --- | --- |
| Search across boards & jump directly to a card | <kbd>⌘K</kbd> (`Ctrl+K` on Windows) |
| Open the cross-board Knowledge Atlas | <kbd>⌘⇧G</kbd> (`Ctrl+Shift+G`) |
| Save a checkpoint immediately | <kbd>⌘⇧S</kbd> (`Ctrl+Shift+S`) |
| Toggle the floating editor pod for fullscreen graph view | <kbd>⌘\</kbd> (`Ctrl+\`) |
| Run the active thinking cell / submit | <kbd>⌘↵</kbd> (`Ctrl+↵`) |
| Spatial canvas navigation, child creation & subtree fold | <kbd>↑</kbd> <kbd>↓</kbd> <kbd>←</kbd> <kbd>→</kbd> · <kbd>Tab</kbd> · <kbd>Space</kbd> |
| Toggle arrow-key Dot Roam traversal | <kbd>⌘⇧E</kbd> (`Ctrl+Shift+E`) |
| Step backward / forward along checkpoints | <kbd>[</kbd> / <kbd>]</kbd> |

While editing a card in the bottom focus bar, <kbd>⌘S</kbd> saves the card (and leaving saves automatically), while <kbd>⌘⇧S</kbd> stays dedicated to saving a full graph checkpoint.

<details>
<summary>How does the personal 0.6B cognitive gateway fine-tuning loop work?</summary>

As you curate cards and weigh IBIS options, Pensieve records soft routing signals locally. Afterward, a tool-less sandboxed Pi Agent extracts candidate facts and judgment cases. Only items with explicit human review **and** separate training authorization export into deterministic, leakage-free AgentJev packages—feeding a `peft`-free pure-PyTorch LoRA trainer for `Qwen3-0.6B` with anchor-set regression gating and `/update_weights_from_disk` hot reload onto `:30001`. See [Personal Routing Dataset & 0.6B Loop Spec](docs/architecture/personal-routing-dataset-loop.md).

</details>

<details>
<summary>Why are sidecar recalls kept out of the main prompt unless pinned?</summary>

Raw prose is the sole source of truth: asynchronous hybrid local retrieval (SQLite FTS/lexical + optional 0-VRAM CPU INT8 ONNX `bge-small-zh-v1.5`) surfaces neutral `📎` badges without injecting unverified hits into `:30000` until you explicitly click `pin-reference`. Likewise, external `source` nodes and unreviewed candidates never silently pollute your personal dataset.

</details>

## Local SGLang & Runtime Modes

Pensieve automatically adapts across three runtime topologies without switching branches:

| Mode | Target Hardware | `:30001` Gate & Cadence |
| --- | --- | --- |
| **`local_sglang`** (Offline Flagship) | AMD W7900D 48GB ROCm / NVIDIA 12GB+ CUDA | Zero-output-token probability gate (`<30ms`) + `:30000` `RadixAttention` checkpoint prefix reuse (`420ms / 1200ms`) |
| **`hybrid`** (Daily Workstation) | Local GPU + optional flagship cloud API | Zero-bill local stream for typing; explicit *Broad Exploration* calls cloud API with offline fallback |
| **`cloud_api`** (Zero-GPU Instant Start) | MacBook / ultrabook with one API key | 0ms short-circuit bypasses `:30001`, switches to `1.2s` token-saving debounce & strips SGLang-only fields |

<details>
<summary>One-command SGLang launch (W7900D 48GB / 12GB CUDA / --mock / Cloud API)</summary>

```bash
# Inspect auto-detected GPU profile & resolved launch commands (no processes spawned)
./scripts/hackathon_start.sh --dry-run

# Zero-GPU mock demo (open http://127.0.0.1:8095/write, default password: pensieve-demo)
./scripts/hackathon_start.sh --mock

# One-command offline dual-model launch (:30001 gate + :30000 main + :8095 Pensieve)
./scripts/hackathon_start.sh

# 12GB consumer NVIDIA profile (Qwen/Qwen3-0.6B + Qwen/Qwen3-4B-FP8)
./scripts/hackathon_start.sh --profile local-12g

# Optional: pre-cache 0-VRAM CPU INT8 ONNX embedding model
.venv/bin/python tools/download_embedding_model.py
```

For single-cloud-key mode from source, copy `.env.example` to `.env`, set `PENSIEVE_AUTH_PASSWORD` and `PENSIEVE_LLM_BASE_URL / MODEL / API_KEY`, leave `PENSIEVE_DECISION_BASE_URL` commented out with `PENSIEVE_OFFLINE=0`, and run `.venv/bin/python -m server.main`. See [scripts/setup_wsl_4070s.sh](scripts/setup_wsl_4070s.sh) and [Build on SGLang 2027 Guide](docs/hackathon/BUILD_ON_SGLANG_2027.md).

</details>

<details>
<summary>Architecture diagram & documentation map</summary>

```mermaid
flowchart LR
  subgraph Client["Desktop & Web Clients (Electron / Browser / MCP App)"]
    UI["React 19 + Strict TypeScript<br/>Free Writing · Thinking Graph (@xyflow/react + Motion) · Knowledge Atlas · Inbox"]
  end

  subgraph Core["Local Service Foundation (FastAPI + SQLite :8095)"]
    API["server/main.py + PensieveModule Plugins<br/>thinking / routing_dataset / writing / review / inbox / export / sync"]
    DB[("Local SQLite<br/>schema v30 · backup v19")]
    RAG["0-VRAM Sidecar Retrieval<br/>SQLite FTS/Lexical + CPU INT8 ONNX bge-small-zh"]
    PI["Sandboxed Pi Agent Runtime<br/>agent-runtime (Zero External Tools)"]
    API --> DB
    API --> RAG
    API --> PI
  end

  subgraph Inference["Dual-Model Local SGLang Stack (Optional Cloud API)"]
    GATE["Decision Gate (:30001)<br/>Qwen3-0.6B · POST /v1/decisions"]
    MAIN["Main Generator (:30000)<br/>Qwen4-35B-A3B / Qwen3-4B-FP8 · RadixAttention"]
    DEEP["Optional Tier-2 Cloud API<br/>Explicit Broad Exploration Only"]
  end

  UI <-->|"HTTP / SSE"| API
  API --> GATE
  API --> MAIN
  API -.-> DEEP
```

- Core references: [Domain Glossary](GLOSSARY.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Changelog](CHANGELOG.md)
- Engineering guides: [Frontend](docs/frontend.md) · [Server Framework](docs/server-framework.md) · [Desktop Client](docs/clients.md) · [Agent & MCP App](docs/agent-integration.md)
- Architecture specs: [Realtime Thinking Graph](docs/architecture/realtime-thinking-graph.md) · [Node Divergence & Literature](docs/architecture/node-divergent-thinking-graph.md) · [Personal Routing Dataset Loop](docs/architecture/personal-routing-dataset-loop.md) · [Self-Hosted Deploy](deploy/README.md)

</details>

## Build & Test from Source

<details>
<summary>Requires Python 3.12+ and Node.js 22.19+</summary>

```bash
git clone https://github.com/WhinoDo/pensieve.git
cd pensieve

python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt

npm ci --prefix agent-runtime --ignore-scripts
npm ci --prefix frontend
npm run build --prefix frontend

# Run or package the Electron desktop client
pip install -r clients/desktop/requirements-build.txt
npm ci --prefix clients/desktop
npm start --prefix clients/desktop
# npm run dist:mac --prefix clients/desktop  /  npm run dist:win --prefix clients/desktop
```

```bash
# Full local verification (runs purely against isolated temporary SQLite databases)
.venv/bin/python -m pytest -q
node tests/test-core.mjs && node tests/test-framework.mjs
npm test --prefix agent-runtime
npm test --prefix clients/desktop
npm run check --prefix frontend && npm test --prefix frontend && npm run build --prefix frontend
```

</details>

## License

Source code is licensed under [Apache License 2.0](LICENSE). Attribution notices are listed in [NOTICE](NOTICE).
