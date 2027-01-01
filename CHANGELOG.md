# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.3.1] - 2027-01-01

### Fixed

- **macOS Tauri v2 + WKWebView Packaged Launch, Deep Links & Window Lifecycle (`crates/pensieve-desktop/src/{static_assets.rs,tauri_app.rs,tauri_commands.rs,tauri_menu.rs,subwindows.rs}`, `capabilities/default.json`)**:
  - Fixed packaged SPA deep-link routes (`lastDiary` restoration) returning `application/octet-stream` blank screens by serving `index.html` cleanly for SPA routes and persisting `lastDiary` across restarts.
  - Enabled native overlay titlebar dragging (`core:window:allow-start-dragging` + `data-tauri-drag-region="deep"`), vertically centered macOS traffic lights (`y=22`), removed the startup auto-popup of Model Settings on fresh launches, and dynamically collapsed the 92px traffic-light gutter in macOS fullscreen mode.
  - Converted macOS Retina physical window/monitor bounds to logical pixels (`physical_bounds_to_logical`) with 300ms debounced persistence, eliminating 2x window enlargement across restarts.
  - Preserved native macOS window lifecycle (`⌘W`/red-close hides main window instead of leaving a dead windowless process; Dock click / `RunEvent::Reopen` and menu actions immediately re-open the main window) and restored the standard localized five-menu macOS menu bar (`Pensieve` / `文件` / `编辑` / `视图` / `窗口`) with "打开本机数据文件夹".
- **WKWebView File Exports, Drag-and-Drop Imports, Clipboard & External Links (`frontend/src/ui/{desktopDownload.ts,clipboard.ts}`, `frontend/src/features/**`)**:
  - Added `.on_download(...)`, `desktop_save_file`, `desktop_reveal_file`, and a unified `desktopDownload.ts` channel so all board exports (`.dossier.md`/`.md`/`.xmind`/`.canvas`/`.opml`/`.mmd`/`.json`/`.svg`/`.png`), full backups, and dataset exports reliably land in the OS Downloads folder with a non-blocking "Show in Finder" toast.
  - Disabled Tauri's intercepting drag-drop handler (`.disable_drag_drop_handler()`), converted binary uploads to `ArrayBuffer`, guarded accidental out-of-zone drops, and broadened macOS `NSOpenPanel` `accept` filters.
  - Routed external `http`/`https`/`mailto:` links to the default system browser from both Rust (`on_navigation`/`on_new_window`) and `StructuredDocumentView`, and unified safe clipboard copying (`copyTextSafe`) with truthful feedback across the workspace and MCP App.
- **Native Subwindows, Agent CLI Snippets, Shortcuts, IME & Narrow-Viewport UX (`clients/desktop/{model-settings,first-run}.*`, `frontend/src/ui/ime.ts`, `frontend/src/features/**`)**:
  - Integrated `model-settings` into a single macOS Overlay header (no duplicate `×` or 1px border), synced light/dark themes and live model capability updates to all windows (`pensieve:theme-changed` / `pensieve:model-config-changed`), upgraded `setup` height/theme tokens with `Esc` close, fixed `hybrid` runtime mode detection, and converged pure-Rust update checks to `"installer"`.
  - Fixed duplicated standalone Rust binary commands (`pensieve-cli pensieve-cli`) in Agent MCP setup guides and restored horizontal alignment for scope checkboxes.
  - Portaled `BoardIoMenu` and `ThinkingGraphPane` popovers to `document.body`, cleared narrow-viewport (`<=760px`) `.tg-header` click interception from `.thinking-stage-foreground`, eliminated false scroll hints in empty narrow cells, isolated macOS `⌘` from `Ctrl` and MathLive `g` keys, hardened macOS WKWebView IME composition-end grace windows, fixed the SSE pre-register abort race, locked `.desktop-main` behind drawers, and unified `-webkit-*` CSS rules.

## [0.3.0] - 2026-12-31

### Added

- **Pure-Rust Tauri v2 Single-Process Desktop Runtime (`crates/pensieve-desktop`, `crates/pensieve-server`, `crates/pensieve-storage`, `crates/pensieve-thinking`, `crates/pensieve-llm`, `crates/pensieve-ingest`, `crates/pensieve-io`, `crates/pensieve-memory`, `crates/pensieve-domain`, `crates/pensieve-cli`)**:
  - Replaced the ~177 MB Electron + PyInstaller desktop packaging pipeline with a ~14 MB pure-Rust Tauri v2 single-process native runtime (`#![forbid(unsafe_code)]`), cutting installer size by >90% and eliminating bundled Python/Chromium runtime overhead across macOS (Apple Silicon / Intel) and Windows x64.
  - Served the React SPA and internal `/api/*` surface in-process over Tauri's custom protocol (`pensieve://app` on macOS/Linux, `http://pensieve.localhost` on Windows WebView2) with strict origin/CSP confinement, while physically isolating the external MCP Agent TCP port (`127.0.0.1:0`) strictly to `/api/agent/v1/*`.
  - Implemented zero-buffering incremental SSE streaming over Tauri v2 native IPC (`tauri::ipc::Channel` + `CancellationToken` registry) with `AbortSignal` preemption for `/api/events` and `/api/thinking/{stream,diverge,card-chat,tour}`, requiring zero changes to frontend streaming logic.
  - Wired the full `window.pensieveWorkspace` bridge, native macOS/Windows menus, singleton native `model-settings` and `setup` subwindows, OS-native keychain secret storage (`OsKeyringVault` with zero plaintext on disk), light/dark dual-palette app icon switching & `revealIconAsset`, and mirror-backed update checks.
- **Full Rust Parity for Routing Dataset Governance & Companion Sampling Hooks (`crates/pensieve-storage/src/routing_*.rs`, `crates/pensieve-server/src/routes_routing_{dataset,mirror}.rs`)**:
  - Implemented all routing-case write, review, retraction, and AgentJev export routes (`POST /api/thinking/routing-cases/{capture,retract-prune,batch-review,export}`, `PATCH /{case_id}`, full hydration & 0.6B IBIS mirror prediction) plus companion hooks in `pin-reference`, `rollback`, `nodes/adopt`, `thinking_engine`, and `thinking_diverge`, reaching 132/132 (21/21 spec files) Playwright E2E green against `pensieve-server`.
- **Tri-Platform Pure-Rust Tauri v2 Release CI & Workspace CI (`.github/workflows/desktop.yml`, `.github/workflows/ci.yml`)**:
  - Updated GitHub Actions desktop packaging to compile, self-test, and run `tests/test_rust_phase4_desktop.py` against the packaged pure-Rust release binaries on `macos-15` (arm64), `macos-15-intel` (x64), and `windows-2025` (x64), publishing canonical `.dmg`/`.zip`/`.exe` installers, `SHA256SUMS.txt`, and `pensieve-latest.json`.

### Changed

- **Unified Visual Polish & Emoji-Free Semantic UI (`frontend/src/**`, `tools/mcp-app/pensieve-app.html`)**:
  - Refined semantic badges, toolbar buttons, action-wheel triggers, and MCP App headers across light and dark themes for consistent WCAG AA contrast and cleaner typography without decorative emoji clutter.
- **Smooth Upgrade Path from `v0.2.x` Electron Builds (`crates/pensieve-desktop/src/{keychain_config.rs,tauri_app.rs}`, `clients/desktop/model-settings-window.js`)**:
  - Preserves existing SQLite databases (`local/pensieve.db`), workspace state, and saved model endpoints in-place; detects legacy Electron `safeStorage` `model-config.json` automatically on first launch and opens Model Settings with a clear one-time prompt to re-enter the API key into the OS-native keychain.

## [0.2.14] - 2026-12-30

### Added

- **Publication-Grade SVG & High-DPI PNG Board Export (`frontend/src/features/thinking/boardSvg*.ts`, `BoardIoMenu.tsx`, `server/thinking_io.py`, `clients/desktop/local-service.js`)**:
  - Modularized the frontend SVG/PNG export pipeline (`boardSvgMath.ts`, `boardSvgEdges.ts`, `boardSvgText.ts`, `boardSvgExport.ts`) and synchronized the backend SVG renderer so exported boards preserve dynamic multi-compartment cards (notes, AI reviews, verbatim quotes, reference citations, and vector math formulas), center narrow boards cleanly, avoid horizontal edge-pill card overlap, and report PNG scale feedback on oversized graphs.
  - Updated the Electron local proxy CSP (`font-src 'self' data:; img-src 'self' data: blob:`) so high-DPI PNG rasterization and embedded fonts render reliably inside the desktop shell.
- **IDE Companion Parallel Thinking Board Hook, Background Worker & MCP App Folding (`tools/pensieve_hook.py`, `tools/pensieve_parallel_worker.py`, `frontend/src/mcp-app/`, `plugins/{antigravity,codex}`)**:
  - Added ultra-fast lifecycle hooks (`PreInvocation` / `PostToolUse` / `Stop`) and a zero-dependency companion worker with 3-tier adaptive routing (desktop main service, local loopback model, or offline zero-LLM diagnostic triage), lease locks, and delta outline injection.
  - Added MCP App outline branch/card folding (`outlineFolding.ts`), in-panel companion parallel mode switching (`smart` / `always` / `off` via `pensieve_app_get_parallel_status` and `pensieve_app_set_parallel_mode` across both offline bridge and desktop `/api/agent/v1/mcp/call`), concise conclusion-first card prompts, and bundled parallel bridge assets inside PyInstaller desktop builds (`tools/build_desktop.py`).
- **Knowledge Atlas Large-Graph Scalability (`KnowledgeAtlasModal.tsx`, `knowledgeAtlasLayout.ts`, `knowledge-atlas.css`)**:
  - Added zoom-adaptive label culling, isolated-node hiding, dynamic maximum zoom, focus-to-selected-node centering, and prioritized hover/selection z-ordering for dense multi-board atlases.

### Changed

- **Zero-Blur 120fps Writing Backdrop & Semantic Card Visual Polish (`AuroraBackdrop.tsx`, `ThinkingCardNode.tsx`, `ThinkingEdge.tsx`, `dotRoam.ts`, `WritePage.tsx`)**:
  - Replaced heavy SVG Gaussian blur ribbons with a zero-blur Horizon Optical Veil and silver filaments (`AuroraBackdrop.tsx`), refined semantic card corner radius (`8px`, synchronized with `dotRoam.ts`), added concise semantic spec codes (`ISS`/`DEC`/`EQ`/…), and guarded the empty-prose residual banner against firing on initially empty boards.
- **Desktop Shell Upgrade (`hotUpdate.minShellVersion = 0.2.14`)**:
  - Raised `hotUpdate.minShellVersion` to `0.2.14` because `clients/desktop/local-service.js` updates the Electron local proxy Content-Security-Policy for desktop PNG/font rendering; existing installations will be guided to install the full `v0.2.14` package cleanly while preserving local SQLite data and OS-encrypted keys.

### Fixed

- **AnyIO 4.17+ Thread Cancellation & Desktop MCP Parallel Tool Dispatch (`server/plugins/agent_api.py`, `tools/build_desktop.py`)**:
  - Passed `abandon_on_cancel=True` to `anyio.to_thread.run_sync` for `pensieve_summarize` so cancelling an in-flight summary immediately sets the cancellation event and prevents orphan board writes under AnyIO >= 4.17.
  - Wired `pensieve_app_get_parallel_status` and `pensieve_app_set_parallel_mode` into `agent_mcp_call` with read/write scope checks and 422 validation.
- **Diagnostic Pitfall Recall Noise & Lite Store Test Isolation (`server/thinking_graph.py`, `server/lite_sync.py`, `tools/pensieve_lite_store.py`, `tests/conftest.py`)**:
  - Filtered noisy diagnostic card fragments and required specific keyword matches in `recall_desktop_pitfalls`.
  - Isolated temporary pytest/sandbox paths (`_is_temp_test_path`, `PENSIEVE_LITE_REGISTRY_PATH`) so test runs never register into or scan a developer's live `~/.pensieve` plugin board registry.

## [0.2.13] - 2026-12-30 (Skipped Tag — Superseded by v0.2.14)

- Internal release tag superseded by `v0.2.14` after wiring `pensieve_app_get_parallel_status` / `pensieve_app_set_parallel_mode` into desktop `agent_mcp_call` and setting `abandon_on_cancel=True` on `pensieve_summarize` for AnyIO >= 4.17 compatibility.

## [0.2.12] - 2026-12-29

### Added

- **Redesigned "Pensieve Radix Tree" Dual-Palette App Icon & Live Switcher (`tools/build_icons.py`, `clients/desktop/`, `frontend/src/ui/iconPreference.ts`, `AppearancePanel.tsx`)**:
  - Replaced the legacy purple trident mark with a sculpted **Pensieve Radix Tree** emblem across desktop (`.icns`, `.ico`, 1024px `.png`, `.svg`), web favicon, topbar `BrandMark`, and Antigravity / Codex MCP plugin logos—featuring a G1-smooth shallow Pensieve basin, a pure solid jade liquid meniscus isolated by symmetric negative-space channels (verified at pixel level for zero overlap), a tapered tree trunk with seamless branch color transition, and a breakthrough amber crown node.
  - Added dual dark (**Warm Obsidian & Jade**) and light (**Warm Linen & Ink**) icon palettes generated deterministically from a single pure-Python SDF geometry source, bundled together inside desktop installers.
  - Added user-selectable **Dark / Light / Follow UI Theme** icon switching in **Data → Appearance** (`AppearancePanel.tsx`) and the native desktop menu (**File → App Icon**), with real-time macOS Dock (`app.dock.setIcon`), Windows taskbar/window (`win.setIcon`), topbar `BrandMark`, and browser favicon updates, plus quick reveal buttons to open bundled `.icns` / `.ico` files for optional static Finder/shortcut replacement.

### Changed

- **Desktop Shell Upgrade (`hotUpdate.minShellVersion = 0.2.12`)**:
  - Raised `hotUpdate.minShellVersion` to `0.2.12` because this release updates the Electron desktop shell, native menu/IPC icon switcher, and bundled icon assets; existing installations will be guided to install the full `v0.2.12` package cleanly while preserving local SQLite data and OS-encrypted model settings.

## [0.2.11] - 2026-12-28

### Fixed

- **Graph Pruning, 20-Second Tombstone Recovery & Non-Body Subtree Protection (`frontend/src/features/thinking/prune.ts`, `thinkingCells.ts`, `useThinkingSession.ts`)**:
  - Restored full parent-child hierarchies and outgoing edges when cutting and pasting a shared-quote sentence back within 20 seconds (`reparentedChildren` tracking).
  - Tightened short/medium quote retention (`>= 75%` contiguous coverage) with transient `detached_evidence_quote` tracking so inverted/deleted prose no longer leaves unprunable ghost cards, and persisted cleared-canvas checkpoints while scrubbing stale `diary_body` offsets from protected non-body cards.
  - Preserved shared ancestor nodes when clearing a cell that still hosts protected `node_input` / `ai_diverged` children (`来源正文已清空（保留以承接下方子卡片）`), preventing child subtrees from flattening into orphan roots.
- **Persistent Weighing Hydration, Reversal Visual States & Coordinated Clause Fidelity (`routingSampling.ts`, `IbisWeighingStrip.tsx`, `ThinkingCardNode.tsx`, `server/thinking_graph.py`, `server/thinking_service.py`)**:
  - Hydrated saved `ibis_option_weighing` selections and rationale notes from backend `routing-cases` across page reloads.
  - Added explicit `.tg-card--overturned` styling (muted dashed border + strikethrough label) for superseded conclusions after 180° decision reversals, blocked mis-parenting winning conclusions under rejected options, added live-text rebuild recovery when clearing duplicated first cells, and preserved explicit binary alternatives, multi-measure remediation items, and `且`-joined metric facts.
- **Formula Anti-Hallucination Guards, Underscore Wrapping & Editor Sync (`server/thinking_graph.py`, `FormulaFieldEditor.tsx`, `NodeFocusBar.tsx`, `ThinkingCardNode.tsx`, `thinking-graph.css`)**:
  - Guarded against degenerate/looping and hallucinated LaTeX outputs, restored bare `le`/`ge`/`ne` relation commands, auto-wrapped multi-word underscore identifiers so they render cleanly instead of malformed subscripts, and added inner horizontal scrollbars with overflow hints (`›`) for long formulas inside compact cards.
  - Surfaced explicit syntax-error alerts for malformed macros (such as `E = \fr`) in `FormulaFieldEditor` and immediately synced `NodeFocusBar` out of formula mode when saving an emptied formula card as `fact`.
- **Ghost Titles, Action Wheel Sync & Dark-Mode Polish (`server/thinking_graph.py`, `NodeFocusBar.tsx`, `WritePage.tsx`, `NodeActionWheel.tsx`, `thinking-graph.css`)**:
  - Cleaned copied `insert_skeleton` wrappers (including trailing colons) out of `ghost_question` card titles while preserving the full insertion prompt.
  - Synced `NodeFocusBar` diverge mode pills when launching divergence from `NodeActionWheel`, tightened `.tg-residual-banner button` height (`26px`), and raised dark-mode inactive wheel slice opacity for clear legibility.
- **In-App Ed25519 Hot-Update Compatibility**:
  - Kept `hotUpdate.minShellVersion` at `0.2.9` because the Electron desktop shell is unchanged; existing `v0.2.9` / `v0.2.10` installations can apply `v0.2.11` in-app without reinstalling while fresh installs receive updated `v0.2.11` installers.

## [0.2.10] - 2026-12-27

### Added

- **MCP App Single-Call Streaming & IDE Plugin Rules (`frontend/src/mcp-app/`, `server/mcp_registry.py`, `plugins/{antigravity,codex}`)**:
  - Upgraded `pensieve_open_board` to accept `ops`, `title`, `body`, `workspace_root`, and `replace_graph` directly for one-step progressive streaming card rendering (`ontoolinputpartial` / `streamingOps.ts`), added MCP tool capability `annotations`, refined `420px` narrow-sidebar clearance, and synced refreshed Antigravity & Codex plugin bundles and workspace rules.
- **Shared Structured Document Renderer & Accessibility Primitives (`frontend/src/ui/`)**:
  - Added `StructuredDocumentView.tsx` (Markdown, fenced code blocks, and KaTeX math rendering) for `/inbox` and `ReferenceReaderDrawer`, along with ref-counted `bodyScrollLock.ts`, multi-layer `focusTrap.ts`, and streaming hover spotlight stabilization (`cardHover.ts`).
- **Qwen4-35B Cross-Architecture SGLang Compatibility & Low-VRAM Tuning Guards (`scripts/sglang_compat/`, `scripts/start_local_sglang.sh`, `tools/finetune_decision_gateway.py`)**:
  - Added a bit-exact universal E4M3FN→BF16 Triton PLE FP8 gather shim (`ple_fp8_shim.py`, `sitecustomize.py`) and SM80 QSA Triton decode fallback for SGLang 1.0+ on Ampere/RDNA3, `cuda-qwen4` launch profile, Qwen4 thinking-budget & timeout calibration (`QWEN4_STREAM_TIMEOUT` / `QWEN4_EXTRACT_TIMEOUT`), and low-VRAM CPU-fallback protection with recommended LoRA rank hints.
- **English Documentation, GPU-Free Full CI & Privacy Guard**:
  - Added `README_EN.md`, unsigned macOS/Windows first-launch guides (`docs/clients.md`), verbatim Apache-2.0 `LICENSE` + `NOTICE`, `.github/workflows/ci.yml`, `tools/check_privacy_guard.py`, and upgraded the 56-case thinking replay benchmark suite.

### Fixed

- **Real-Time Thinking Graph & Multi-Root Forest Hardening (150+ TDD-Verified Extreme QA Fixes)**:
  - Hardened `ClauseContinuationCoalescer` with `pro`/`con` polarity-flip and transition-conjunction guards, fixed overlap-prefix ghost-card retention and SLA upper-bound constraint polarity, and improved grounded fallback `conclusion` + `ai_review` generation.
  - Restored degraded Unicode/slash formulas back to valid LaTeX, sanitized truncated/malformed macros (preventing raw `#cc0000` KaTeX errors), separated search-filter dimming from timeline archival preview states, and added 2D grid wrapping for multi-root forests.
  - Protected IME `isComposing` sessions during thinking-cell / full-text mode switches, filtered pure-emoji/whitespace edit triggers, re-anchored `diary_body_snapshot` offsets after empty-cell deletion, and improved 8–10 card viewport fit around the floating editor pod.
  - Preserved `[P0]`/`[P1]` prefixes, leading emojis, `latex`, `ai_review`, `dev_status`, `reference_link`, and multi-root structure across all 7 board import/export formats (`.md`/`.xmind`/`.canvas`/`.opml`/`.mmd`/`.dossier.md`/`.svg`).
- **Five Core Workbenches Visual & Contrast Fixes**:
  - Fixed `/atlas` direct-route auto-open, KaTeX rendering in the atlas inspector, and co-citation edge overlap; upgraded dark-theme contrast in `LiteConflictResolverModal` (`>13:1`) and tightened empty-state & keyboard navigation across `/inbox`, `/more` routing calibration, and MCP side-panel views.
- **In-App Ed25519 Hot-Update Compatibility**:
  - Kept `hotUpdate.minShellVersion` at `0.2.9` because the Electron shell is unchanged since `v0.2.9`, allowing existing `v0.2.9` desktop installs to hot-update in-app while fresh installs and earlier versions receive full tri-platform `v0.2.10` installers.

## [0.2.9] - 2026-12-26

### Added

- **Zero-Config Cold-Start Sample Showcase Board & Direct Model Setup Shortcuts**:
  - Added a one-click empty-canvas **「✨ 载入示例推演画板」** action (`sampleBoard.ts`, `ThinkingGraphPane.tsx`, `WritePage.tsx`) that creates an isolated standalone thinking board with two prefix-aligned checkpoints, Unicode code-point verified evidence spans, and an algebraically equivalent LaTeX formula pair (`≡ 恒等`) without requiring any configured model or writing to daily diaries.
  - Added inline **「🔑 配置推理模型」** entry points on the desktop empty canvas and connection error banner, target-keyed cross-route flash notifications across `<Editor>` remounts, and refreshed `README.md` with an above-the-fold hero demo preview and three-way quick start (Desktop / IDE Side-Panel MCP App / Local SGLang).
- **Thinking Graph Cognitive Navigation, Judgment Spine, Edge Portals & Publication Exports**:
  - Added judgment spine focus (`⚖️ 判断主干`), `0.6B` mirror reflection strip, adaptive semantic card tags/icons, branch diff HUD (`BranchDiffHud.tsx`), cognitive search & depth folding navigator (`CanvasCognitiveNavigator.tsx`), long-edge ancestor portals with press-and-hold peek (`EdgePortalOverlay.tsx`), zoom control bar, progressive `视图与实验` menu, and publication-grade research dossier (`.dossier.md`) & adaptive dark/light vector `.svg` exports.
- **MCP App Zero-LLM Diagnostic Triage, Context Pill Bridge & Lite Conflict Resolver**:
  - Upgraded the side-panel MCP App (`frontend/src/mcp-app/`, `plugins/{antigravity,codex}`) with a zero-LLM Python traceback and Git diff diagnostic triage workbench (auto-surfacing historical pitfall hints), staged context pill bridge, workspace anchor jump, and visual Lite dual-device sync conflict resolution (`LiteConflictResolverModal.tsx`).
- **Desktop Encrypted Decision Gateway Key & Server Performance Hardening**:
  - Added optional OS `safeStorage`-encrypted decision gateway API key (`PENSIEVE_DECISION_API_KEY`) support in Electron desktop model settings (`clients/desktop/main.js`, `model-settings.js`, `local-service.js`) and bumped `hotUpdate.minShellVersion` to `0.2.9`.
  - Landed 4-round backend architecture review hardening (`server/thinking_service.py`, `server/memory/index/` cascading recall), composite SQLite indexes, bounded LRU graph caches, and SSE-safe GZip compression (`_SSESafeGZipMiddleware`).

### Fixed

- **Cross-Platform CI & Windows Release Portability**:
  - Pinned deterministic HTTP error status descriptions in `server/plugins/mobile_sync_contract.py` across Python 3.12 and Python 3.13/3.14 (`422: "Unprocessable Entity"`), installed `agent-runtime` dependencies ahead of release CI verification, and hardened Windows SQLite handle closing, UTF-8 fixture reads, and MSYS `tar` stdin redirection (`colab_rehearsal.sh`).
- **Layout Isolation & XMind Round-Trip Fidelity**:
  - Prevented full-header vertical squeeze on narrow stages, isolated long-formula horizontal scroll from card drag gestures, and preserved bracketed card titles across `.xmind` import/export round-trips.

## [0.2.8] - 2026-12-26 (Skipped Tag — Superseded by v0.2.9)

- Internal release tag superseded by `v0.2.9` after closing the module-level FastAPI SQLite handle in `tools/evaluate_personal.py` on Windows.

## [0.2.7] - 2026-12-26 (Skipped Tag — Superseded by v0.2.9)

- Internal release tag superseded by `v0.2.9` after resolving Python 3.14 OpenAPI status-phrase drift and Windows CI file-lock portability checks.

## [0.2.6] - 2026-12-23

### Added

- **Multi-Topology Thinking Graph, Dot-Roam Navigation & Canvas Physics**:
  - Upgraded the real-time thinking graph with multi-topology layout switching (vertical, horizontal, radial constellation), non-overlapping edge anchor spacing (`edgeAnchors.ts`), 120fps analytical spring physics, keyboard dot-roam spatial navigation (`DotRoamOverlay.tsx`, `dotRoam.ts`), and progressive canvas HUD with tour mode.
  - Added `conclusion` semantic cards, inline card editing, interactive formula cards (`FormulaFieldEditor.tsx` with MathLive/KaTeX & Compute Engine), card Q&A, board import/export (`.md`/`.xmind`/`.canvas`/`.opml`/`.mmd`), and Jupyter-style thinking cells with instant clear pruning and subtle UI sound feedback.
- **Local Agent API, MCP App & Desktop Capture Bridge**:
  - Added SQLite migration `25` (`agent_tokens` runtime table), `/api/agent/v1/*` local Agent API, interactive Pensieve MCP App (`tools/mcp-app/pensieve-app.html`), IDE plugin builder (`tools/build_plugins.py`), and Electron desktop capture bridge (`clients/desktop/capture-bridge.js`).
- **Unified Pensieve Desktop Icon Suite & Public Mirror Update Support**:
  - Shipped unified Pensieve `.icns` / `.ico` / `.png` / `.svg` desktop and web icons and refined startup/settings windows.
  - Added optional build-time public update mirror support (`update-mirror.json` / `PENSIEVE_UPDATE_MIRROR_URL`) in `clients/desktop/update-checker.js` and `tools/build_desktop.py`, supporting both direct installer downloads and Ed25519-signed resource hot updates with automatic GitHub Releases fallback.
  - Bumped `hotUpdate.minShellVersion` to `0.2.6` because this release upgrades Electron shell icons, capture bridge, and mirror update support; existing `v0.2.4` and earlier users can install `v0.2.6` directly over their previous app while preserving all local SQLite data and OS-encrypted model settings.

### Fixed

- **UI Safety & Desktop Smoke Stability**:
  - Hardened keyboard safety, deletion undo, `Escape` layering, and 60fps canvas rendering.
  - Hardened sidebar archive/delete interactions in `clients/desktop/test/smoke.cjs` to wait for in-flight row mutations (`disabled={busy}`) before clicking, preventing macOS arm64 CI timeout flakes.

## [0.2.5] - 2026-12-19

### Added

- **Standalone Thinking Mind-Map Boards (`thinking_boards`) & Unified Record Archiving**:
  - Added SQLite migrations `23`–`24` (`thinking_boards` table and `archived_at` metadata on `thinking_boards` and `diary_states`) and upgraded full backup format to `v16` while keeping `v2`–`v15` restore compatibility.
  - Added `/api/thinking/boards` CRUD endpoints and unified sidebar record rows (`SidebarRecordRow.tsx`), letting users create multiple standalone mind-map boards alongside daily diaries, return to the last edited board or diary, archive/restore entries from the sidebar or `MorePage`, and keep diary deletion cascades clean across checkpoints, node references, and routing cases.
- **Thinking Graph & Workspace UI Upgrades**:
  - Added SVG pulse edges and focused `NodeToolbar` quick actions (`ThinkingEdge.tsx`, `ThinkingCardNode.tsx`).
  - Added a multi-lane `CheckpointBranchGraph` view inside the archive drawer (`CheckpointBranchGraph.tsx`, `checkpointBranches.ts`).
  - Upgraded sidecar RAG cards and reader drawer navigation (`SidecarReferencePopover.tsx`, `ReferenceReaderDrawer.tsx`).
  - Refined `NodeFocusBar` into a grouped floating toolbar with runtime engine presence badges and added 60fps `DitherMetricChart` with desktop `SecureInput` polish.
- **Frameless Model Settings Window & Board Route Persistence**:
  - Redesigned the desktop model settings popup as a frameless work-area-centered window with explicit close/`Esc` support (`pensieve:close-model-settings` trusted IPC) and persisted `write?board=` routes in desktop workspace state.
  - Bumped `hotUpdate.minShellVersion` to `0.2.5` so existing `v0.2.4` desktop shells are guided to install the full `v0.2.5` release rather than applying a shell-incompatible hot update.
- **Public Download Manifest & Optional Cloudflare R2 Mirror Workflow**:
  - Added `tools/publish_download_manifest.py` and tests to build `pensieve-latest.json` download manifests and optionally mirror GitHub Release installers to Cloudflare R2 (plus `sync_existing_tag` workflow dispatch support in `.github/workflows/desktop.yml`).

## [0.2.4] - 2026-12-18

### Added

- **Checkpoint Ruler-Arrow Timeline Scrubber & Fork-Aware Archived Branch Comparison**:
  - Added a precision graduated tick-mark ruler and upward pointer arrow directly beneath the circular checkpoint nodes (`CheckpointTimeline.tsx`): drag continuously at 60/120fps (`MotionValue`) to live-preview historical graph and read-only diary snapshots with zero database writes during drag; stopping mid-way between two nodes elastically springs back to the nearest left/right node center on release.
  - Preserved recently folded tail checkpoints as inline dashed ghost steps (`.tg-ckpt-ghost-dot`) that can be dragged right to un-archive before diverging, automatically snapshotted unsaved editor drafts before leftward rollback, and supported post-scrub optional abandon notes (`rollback_to_checkpoint`).
  - Replaced flat `branch_name` buckets with tree-accurate archived branch lineage and parent-relative delta summaries (`checkpointBranches.ts`), showing exact fork anchors (`自 #k 分叉` / `#N 后续归档`), fork pips on timeline dots, and only newly added/updated cards and body diffs instead of repeating root cards.
- **Ed25519-Signed Desktop Resource Hot-Update Engine & CI Publishing**:
  - Built an Ed25519 signature + SHA-256 verified resource hot-update runtime (`clients/desktop/hot-update.js`, `tools/hot_update.py`) supporting one-click in-app updates, `universal` frontend bundles and `full` platform bundles, `minShellVersion` / `shellAbi` compatibility guards, and automatic startup rollback on health-check failure.
  - Extended `.github/workflows/desktop.yml` to build, sign (`pensieve-hot-update.json`), and publish resource hot-update bundles alongside tri-platform macOS (`arm64`/`x64`) and Windows (`x64`) installers on `v*` tags.
- **Per-Kind Candidate Card Actions & Adaptive Radial Action Wheel**:
  - Differentiated candidate card actions, radial wheel presets, focus bar defaults, and `(target_kind, mode)` divergence prompts by IBIS card kind (`cardActions.ts`, `NodeActionWheel.tsx`, `server/thinking_graph.py`) while enforcing personal-dataset isolation for unpromoted external references.

### Fixed

- **Zero-Displacement Checkpoint Hover Preview**: Moved the dynamic `将折叠 N 步` badge and rollback preview / archived drawer into out-of-flow floating popovers beneath a single-line `.tg-timeline-row`, eliminating horizontal leftward shifting of checkpoint nodes on hover.

## [0.2.3] - 2026-12-17

First published tri-platform desktop release bundling all `v0.2.0`–`v0.2.2` features:
- **Cloud OpenAI-Compatible API & Local Proxy Support**: Automatic dialect routing (`qwen4_sglang` / `qwen3_sglang` / `openai_cloud`), `json_schema` 3-tier capability caching, `:30001` zero-latency short-circuit in cloud mode, adaptive `1.2s / 2.0s` debounce, and hardened node divergence streaming.
- **Visible「模型与 API Key」Entry Points & 15 Built-In Provider Presets**: Sidebar footer button + top-bar settings button, 15 curated official/local endpoints (DeepSeek, DashScope, Volcengine Ark, Zhipu GLM, Moonshot, MiniMax, SiliconFlow, OpenAI, Google Gemini, Anthropic Claude, xAI Grok, OpenRouter, SGLang, Ollama, LM Studio), non-`/v1` official endpoint compatibility, and Pensieve frosted-glass model settings sheet.
- **Signature-Free Update Notifications**: Silent startup version check (strictly skipped under `PENSIEVE_OFFLINE=1`) plus `文件 -> 检查更新…` menu item matching macOS `arm64`/`x64` and Windows `x64` GitHub Release installers.

### Fixed

- **Windows Smoke Test Background Thinking Request Isolation**: Filtered `modelFixture` assertions in `clients/desktop/test/smoke.cjs` to the explicit `"Reply with OK."` connection probes (while verifying the decrypted key is re-sent after restart) so legitimate post-restart real-time thinking-graph requests on slower Windows runners no longer cause a false count mismatch.

## [0.2.2] - 2026-12-17

Includes all `v0.2.0`–`v0.2.1` desktop highlights (cloud OpenAI-compatible API dual-track routing, 15 built-in provider presets, visible「模型与 API Key」entry points, frosted-glass model settings sheet, non-`/v1` official endpoint fix, and signature-free desktop update notifications).

### Fixed

- **Windows CI UTF-8 Script Output Decoding**: Passed `encoding="utf-8", errors="replace"` to Git Bash `subprocess.run` invocations in `tests/test_desktop_build.py` so Chinese stdout from `start_local_sglang.sh --dry-run` no longer fails under Windows `cp1252`.
- **Direct GitHub Release Uploads for Tri-Platform Tags**: Updated `.github/workflows/desktop.yml` (`prepare-release` → `build` → `publish-release`) to upload `.exe`/`.dmg`/`.zip` installers and per-platform checksums directly to a Draft GitHub Release on `v*` tags via `gh release upload --clobber`, avoiding GitHub Actions artifact storage quota failures while keeping `SHA256SUMS.txt` consolidation.
- **Model Settings Smoke Race Guard**: Waited for initial IPC hydration (`!test.disabled`) in `clients/desktop/test/smoke.cjs` before selecting a provider preset so slower CI runners cannot race initial form population.

## [0.2.1] - 2026-12-17

### Added

- **Visible Desktop Entry Points & 15 Built-In Provider Presets**:
  - Added visible **「模型与 API Key」** sidebar footer button and top-bar settings icon button in the Electron workspace (`openModelSettings` narrow IPC with strict `pensieve://app/` main-frame verification, keeping renderer zero-credential isolation).
  - Curated 15 official OpenAI-compatible provider & local gateway presets (`clients/desktop/provider-presets.js`) covering DeepSeek, DashScope (Qwen), Volcengine Ark (Doubao), Zhipu GLM, Moonshot (Kimi), MiniMax, SiliconFlow, OpenAI, Google Gemini, Anthropic Claude, xAI Grok, OpenRouter, local SGLang, Ollama, and LM Studio — pick a provider, optionally tap a recommended model chip, paste your API key, and go.
- **Frosted-Glass Model Settings Sheet**:
  - Redesigned the model settings window to match Pensieve's warm graphite/linen-white single-layer frosted-glass palette, with native macOS `under-window` vibrancy, live runtime mode badge, API key visibility toggle, semantic status feedback, and auto-collapsing optional advanced sections (`:30001` gate & deep API).

### Fixed

- **Non-`/v1` Official OpenAI-Compatible Endpoints**: Stopped `ThinkingStreamClient` from unconditionally appending `/v1` when a base URL already has an API path (fixing 404s on Volcengine Ark `/api/v3`, Zhipu `/api/paas/v4`, and Google Gemini `/v1beta/openai`).
- **Tri-Platform Desktop Packaging CI**:
  - Bundled `server/contracts/` via PyInstaller `--add-data` in `tools/build_desktop.py` so packaged macOS/Windows `pensieve-backend` binaries find `android-sync-v1.openapi.json` on startup.
  - Resolved Git Bash on Windows in `tests/test_desktop_build.py` (avoiding the unconfigured WSL `System32\bash.exe` stub) and enforced LF endings for `*.sh` in `.gitattributes`.

## [0.2.0] - 2026-12-17

### Added

- **Dual-Track Cloud OpenAI-Compatible API Support, Local Proxy Compatibility & Adaptive Debounce**
  - Automatic endpoint dialect routing (`qwen4_sglang` / `qwen3_sglang` / `openai_cloud`): local SGLang keeps Qwen4/Qwen3 parameters and XGrammar byte-identical, while public commercial APIs and local multi-model proxy gateways (e.g., LiteLLM, One-API, OpenRouter) automatically strip non-standard `top_k`, `presence_penalty`, and `off`/`xhigh` effort flags.
  - Process-level `json_schema` capability memory with 3-tier `400`/`422` fallback across both main graph streaming and node divergence (eliminating repeated 2-RTT penalties on providers without complex `oneOf` Schema support).
  - Hardened node divergence compatibility for external models: explicit `"op":"upsert_node"` schema examples in `DIVERGENCE_SYSTEM_PROMPT`, op-alias normalization (`add_node` / `create_node`), streaming Markdown ```` ```json ```` fence skipping, minimum `2048`-token output budget to avoid reasoning truncation, and explicit SSE error reporting when zero valid cards are produced.
  - Zero-latency `:30001` decision gate short-circuit in pure cloud API mode, 30s connect-failure cooldown for single-port local setups, and `PENSIEVE_OFFLINE=1` hard offline lock.
  - Extended `GET /api/thinking/capabilities` with `runtime_mode` / `gate_mode` / `primary_is_local` / `recommended_debounce_ms`, widening frontend typing debounce to `1200ms / 2000ms` (with 4-char incremental throttling) on cloud primary endpoints while keeping `420ms / 1200ms` locally, and switching the top telemetry bar and node focus bar to cloud-aware labels instead of hardcoded `0.6B`.
  - Three CSP-safe quick mode presets (`Local SGLang Dual-Model`, `Hybrid`, `Cloud API Out-of-the-Box`) and explicit stale optional-endpoint env clearing in the Electron desktop client.
- **Desktop Update Notifications & Automated Tri-Platform GitHub Releases**
  - Signature-free desktop update checker (`clients/desktop/update-checker.js`): silent startup check (strictly skipped under `PENSIEVE_OFFLINE=1` and smoke runs) plus `File -> 检查更新…` menu item, matching macOS `arm64`/`x64` `.dmg` and Windows `x64` `.exe` assets from GitHub Releases with strict HTTPS host validation.
  - Automated `v*` tag release pipeline in `.github/workflows/desktop.yml` building macOS `arm64`, macOS `x64`, and Windows `x64` installers, running smoke tests, generating consolidated `SHA256SUMS.txt`, and publishing directly to GitHub Releases.
- **Companion Routing Dataset Loop (Spec S1/S2) & `0.6B` Gateway Evolution Pod (Spec S3)**
  - SQLite migration `22` (`thinking_routing_cases`) and backup format `v14` (preserving `v2`–`v13` restore compatibility), capturing human-verified soft-label preferences and merging with authorized `JudgmentCase` records into AgentJev training bundles.
  - Built-in zero-`peft` PyTorch LoRA fine-tuning + `merge_and_unload` safetensors export (`tools/finetune_decision_gateway.py`), 240-case public synthetic anchor seed (`data/seed/gateway_anchor_cases.jsonl`), and `:30001` hot-reload orchestration (`server/gateway_tuning.py`).
  - Hardened WSL2 12GB (`RTX 4070 Super`) offline extraction (`PENSIEVE_OFFLINE=1`), 40-turn replay benchmark (`tools/benchmark_thinking_sglang.py`), and PyTorch Profiler trace analyzer (`scripts/benchmark_sglang_profile.sh`).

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
