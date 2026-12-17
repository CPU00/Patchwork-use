# Patchwork-Use `v0.1.2` Architecture Review Retrospective

> **Brutally honest audit of `v0.1.2` against the dual architectural reviews — *Astra Low* (real-time interactive copilot) and *Astra Ultra* (long-horizon unattended runtime & MCP) — separating what is genuinely shipped & tested from what is still mocked, partial, or intentionally deferred.**

---

## 1. Executive Summary

`v0.1.2` closes the core architectural gaps identified across both reviews by converging Patchwork-Use onto an **Hourglass Computer-Use Runtime**:

- **Static & Unit Verification Baseline**: `pyright` (`0 errors, 0 warnings`) and `pytest` (`159 passed, 3 skipped` — the 3 skips are opt-in live-API / external `ffmpeg` tests).
- **What IS genuinely solved**: All 6 P0 reliability bugs, the unified `ActionGateway` narrow waist (8 hard gates incl. Gate 0 `SecurityPolicyEngine` + `PerceptionConflictGuard` + `ControlLease` + `WorldStateStore`), durable SQLite WAL `EventStore` + `TaskEngine` with `external_write` reconciliation, unified `BudgetController`, 11-tool canonical underscore stdio JSON-RPC 2.0 `PatchworkMcpServer` + JSON CLI + `CodingAgentDelegate`, Verified Skill Compiler (`OutcomeVerifier`, single-step drift self-healing, 8 bundled catalog skills + `.maa.json` exports + provenance records, runnable distillation & live MCP examples), 4-layer `MemoryManager` + 5-signal `MultiSignalStuckDetector`, vendor-agnostic `CapabilityRouter`, `AdaptiveFrameRouter`, 3-channel `InterruptionController`, and `CapabilityRegistry` (`P0 → P6`) with CLI & UIA packs.
- **What is NOT yet proven**: Every new `v0.1.1`–`v0.1.2` test runs **offline against deterministic mocks/fakes**. We have **not** yet executed a 24-hour unattended live desktop soak, real duplex microphone/speaker AEC audio streaming, live `pywinauto` UIA event-subscription load testing, or an end-to-end LLM Planner/Replanner loop driving `TaskEngine` on production desktop apps.

---

## 2. Point-by-Point Scorecard (Astra Low & Astra Ultra)

| # | Review Source | Finding / Recommendation | Status | Concrete Code & Test Evidence | Honest Caveat / Remaining Gap |
|---|---|---|---|---|---|
| 1 | Both | **Fix all 6 P0 reliability bugs** (dual execution bypass, stale foreground window clicks, expired action deadlines, revoked lease races, uncancelled background threads, unchecked side-effect retries) | `SHIPPED & VERIFIED` | `src/patchwork_use/core/gateway.py`, `src/patchwork_use/core/arbitrator.py`, `tests/test_v011_gateway_and_fault_injection.py` (8 fault-injection tests) | Verified under deterministic fault injection; real OS focus-stealing races under high CPU load still need live soak testing. |
| 2 | Both | **Unified Narrow Waist**: `ActionGateway` + `ControlLease` + `WorldStateStore` mediating all actuators | `SHIPPED & VERIFIED` | `src/patchwork_use/core/gateway.py` & `core/policy.py` (**8 hard gates incl. Gate 0 `SecurityPolicyEngine` + `PerceptionConflictGuard`**), wired into adapters, CLI, and MCP; `tests/test_v011_gateway_and_fault_injection.py` | Complete in-process contract; cross-process OS-level input locking (preventing third-party automation tools outside Patchwork-Use) is out of scope. |
| 3 | Astra Ultra | **Durable SQLite WAL `TaskEngine` (`Mission → Task → Step → Attempt`) + `EventStore` + `external_write` crash-resume reconciliation** | `SHIPPED & VERIFIED` | `src/patchwork_use/runtime/event_store.py`, `src/patchwork_use/runtime/task_engine.py`, `src/patchwork_use/runtime/budget.py`; `tests/test_v020_runtime_and_budget.py` (6 tests) | Crash-resume & reconciliation verified with simulated crashes; no multi-hour power-loss / real OS process-kill soak yet. |
| 4 | Astra Ultra | **Unified `BudgetController`** (single source of truth across Free/Paid quotas & USD caps) | `SHIPPED & VERIFIED` | `src/patchwork_use/runtime/budget.py`, integrated with `ActionGateway` & `CapabilityRouter`; `tests/test_v020_runtime_and_budget.py` | Token/USD accounting verified offline; live vendor billing reconciliation (comparing estimated vs. invoice usage) is not automated. |
| 5 | Astra Ultra | **11-tool canonical underscore stdio JSON-RPC 2.0 MCP Server + JSON CLI + `CodingAgentDelegate`** | `SHIPPED & VERIFIED` | `src/patchwork_use/agents/mcp_server.py`, `src/patchwork_use/agents/delegation.py`, `src/patchwork_use/cli.py`; `tests/test_v020_mcp_and_cli.py`, live verified with **Gemini CLI 0.73.0** & **Codex CLI 0.177.3** | Protocol framing, all 11 canonical underscore tools (plus dotted aliases), and CLI subcommands (`task`, `skill`, `incident`, `mcp`) verified; not yet stress-tested over multi-hour IDE MCP client reconnects. |
| 6 | Both | **Verified Skill Compiler (`Explore → Candidate → OutcomeVerifier → Verified → $0 Replay → Single-Step Self-Healing`) + Bundled Catalog + Examples** | `SHIPPED & VERIFIED` | `src/patchwork_use/skills/{schema,verifier,compiler}.py`, `skills_catalog/` (8 `.skill.json` + 8 `.maa.json` + `records/*.distillation.json` + `DISTILLATION-LOG.md`), `examples/distill_01..03_*.py`, `examples/distill_catalog_suite.py`; `tests/test_v030_skill_compiler.py`, `tests/test_v030_catalog_and_examples.py` | Full lifecycle, drift self-healing, provenance records, and MaaFramework v2 export verified offline; real-world UI layout drift across OS/browser version upgrades needs live benchmark runs. |
| 7 | Astra Ultra | **4-Layer `MemoryManager` (Working, Episodic, Semantic FTS5, Procedural) + 5-Signal `MultiSignalStuckDetector`** | `SHIPPED & VERIFIED` | `src/patchwork_use/memory/store.py`, `src/patchwork_use/memory/stuck_detector.py`; `tests/test_v030_memory_and_stuck.py` (7 tests) | FTS5 retrieval and 5-signal stuck classification verified offline; long-term memory pruning/decay policies over thousands of episodes are basic. |
| 8 | Both | **Vendor-Agnostic `CapabilityRouter`** (Gemini Free/Paid + OpenAI-Compat local/cloud + Anthropic, `local_only` privacy mode, 429 cooldown, side-effect non-retry) | `SHIPPED & VERIFIED` | `src/patchwork_use/providers/{base,gemini_provider,openai_compat_provider,anthropic_provider,router}.py`; `tests/test_v040_providers.py` (10 tests) | Routing, failover, privacy enforcement, and non-retry semantics verified with mock transports; live Anthropic & OpenAI-compat latency benchmarks are not yet recorded. |
| 9 | Astra Low | **`AdaptiveFrameRouter` (3-way fan-out + ring buffer + burst) & 3-Channel `InterruptionController` (`stop_speaking`/`stop_thinking`/`stop_acting` + 5 modes)** | `SHIPPED & VERIFIED` | `src/patchwork_use/perception/{frame_router,interruption}.py`; `tests/test_v040_perception_and_capabilities.py` (12 tests) | Frame fan-out, burst throttling, and 3-channel stop hooks verified in-memory; see item #12 for live audio I/O status. |
| 10 | Both | **Priority-Ordered `CapabilityRegistry` (`P0 API/CLI → P6 SendInput`) + `CliCapabilityAdapter` & `DesktopUiaCapabilityAdapter`** | `SHIPPED & VERIFIED` | `src/patchwork_use/capabilities/{registry,cli_pack,desktop_uia_pack}.py`; `tests/test_v040_perception_and_capabilities.py` | Priority selection and dry-run/mocked UIA & CLI packs verified; see item #13 for live UIA load caveat. |
| 11 | Astra Ultra | **Live 24-Hour Soak & Real-App Benchmark Harness** (OSWorld / live Windows desktop apps) | `PARTIALLY SHIPPED` | Offline fault-injection & distillation suites pass (`159 passed`), `patchwork-use selftest` and `examples/distill_01..03_*.py` run cleanly | **Honest gap**: Zero 24-hour unattended live OS runs have been executed against `v0.1.2` yet. Offline mocks cannot prove real driver stability, memory leak freedom over 24h, or live API flakiness. |
| 12 | Astra Low | **Full-Duplex Voice / Audio Copilot I/O** (PortAudio capture/playback, Silero VAD, acoustic echo cancellation) | `PARTIALLY SHIPPED` | `InterruptionController` provides `stop_speaking` / `stop_thinking` / `stop_acting` callbacks and `observe`/`coach`/`copilot`/`autopilot`/`teach` modes | **Honest gap**: Control hooks exist, but real microphone/speaker audio streams, local VAD, and AEC are **not** wired yet. |
| 13 | Astra Low | **Live `pywinauto` / UIA Event Subscriptions Under Load** | `PARTIALLY SHIPPED` | `DesktopUiaCapabilityAdapter` and `UiaProviderProtocol` (`src/patchwork_use/capabilities/desktop_uia_pack.py`) | **Honest gap**: Protocol & mock-tested adapter shipped, but live COM/UIA event subscriptions (`AddFocusChangedEventHandler`, STA thread marshaling under heavy Win32 UI churn) are not yet hardened. |
| 14 | Astra Ultra | **Autonomous Multi-Step LLM Planner / Replanner Loop Wired into `TaskEngine`** | `PARTIALLY SHIPPED` | `TaskEngine` (`runtime/task_engine.py`), `CapabilityRouter` (`providers/router.py`), and `MemoryManager` (`memory/store.py`) each exist cleanly | **Honest gap**: `TaskEngine` currently executes caller-supplied `TaskSpec` steps; a closed-loop LLM Planner/Replanner that dynamically synthesizes and mutates `TaskSpec` DAGs mid-flight is not yet wired. |
| 15 | Astra Low | **Tauri 2 + React Desktop HUD / Ghost Cursor Overlay** | `INTENTIONALLY DEFERRED` | — | Deferred to avoid premature desktop UI bloat and cross-toolchain maintenance before the core runtime proves 24h live stability. |
| 16 | Astra Low | **WebRTC / LiveKit Remote Screen & Audio Streaming** | `INTENTIONALLY DEFERRED` | — | Deferred; local capture + Gemini Live WebSocket covers primary single-host workflows without signaling-server complexity. |
| 17 | Astra Low | **Rust + PyO3 Capture & Input Daemon** | `INTENTIONALLY DEFERRED` | — | Deferred; Python `Win32SendInputDriver` + `ffmpeg` + `AdaptiveFrameRouter` is sufficient until live profiling proves Python capture is a bottleneck. |
| 18 | Astra Ultra | **Multi-Host Distributed Cluster (NATS / Temporal)** | `INTENTIONALLY DEFERRED` | — | Deferred; single-node SQLite WAL `EventStore` + `TaskEngine` delivers crash-durable execution with zero infrastructure overhead. |

---

## 3. What Offline Tests Prove — And What They Do NOT Prove

It is critical not to confuse **`159 passed` offline tests** with production readiness:

1. **What IS proven**:
   - Type safety (`pyright` 0 errors, 0 warnings across `src/` and `tests/`).
   - State-machine invariants, 8-gate `ActionGateway` enforcement (`SecurityPolicyEngine` Gate 0 + 7 runtime gates + `PerceptionConflictGuard`), lease revocation, deadline expiry, SQLite WAL crash-resume reconciliation, FTS5 memory queries, 5-signal stuck detection, MCP JSON-RPC 2.0 framing, provider failover/cooldown/privacy rules, and skill compilation/self-healing logic.
2. **What is NOT yet proven**:
   - **24-hour live memory & handle stability** (Win32 `HWND`/GDI/COM handles, `ffmpeg` pipe restarts, WebSocket `GoAway` reconnects over many hours).
   - **Real-world visual & UIA variance** (DPI scaling changes mid-session, UAC prompts, Electron/WPF accessibility quirks, transient network drops).
   - **End-to-end LLM planning quality** (how often a live Planner/Replanner loop succeeds on multi-app tasks without human intervention).

---

## 4. Prioritized `v0.2.0` Next-Step Tracks

To close the gap between a clean, well-tested runtime and a battle-hardened production system, `v0.2.0` should execute strictly in these **3 concrete tracks**:

### Track 1 (P0): Live Desktop Soak & Real-App Benchmark Harness
- Build an opt-in live benchmark runner (`benchmarks/`) exercising the 8 `skills_catalog/` skills plus real Windows desktop & browser apps over multi-hour runs.
- Measure real failure modes: `HWND` churn, `ffmpeg` pipe recovery, `GoAway` WebSocket resumption, SQLite WAL growth, and RAM/handle drift over 24 hours.
- Wire real `pywinauto`/COM UIA event subscriptions on a dedicated STA worker thread with timeout guards so UIA hangs can never freeze `WorldStateStore`.

### Track 2 (P1): Closed-Loop LLM Planner / Replanner on `TaskEngine`
- Wire `CapabilityRouter` + `MemoryManager` + `SkillRegistry` into a `TaskPlanner` that decomposes natural-language goals into `TaskSpec` DAGs, prefers `P0 → P3` capabilities and existing verified skills first, and dynamically replans on `StepVerifier` failure or `MultiSignalStuckDetector` escalation.
- Automatically invoke `SkillCompiler` after successful exploratory tasks so repeated user goals progressively drop toward `$0` deterministic replay.

### Track 3 (P2): Real-Time Duplex Audio Copilot Pipeline (Optional Extra)
- Add an optional `audio` extra (`sounddevice`/PortAudio + Silero VAD + lightweight AEC) wired directly into `InterruptionController` (`stop_speaking` on barge-in, `stop_acting` on voice kill-command) and `gemini-4-live` PCM streaming.
- Keep it strictly optional (`pip install -e ".[audio]"`) so headless and unattended deployments remain zero-audio-dependency.

---

## 5. Post-Release Hardening Summary (`v0.1.2+`)

Following the initial `v0.1.2` snapshot, four targeted engineering additions closed remaining documentation and grounding bottlenecks without inflating runtime surface area:

- **Multi-Tier L4 Grounding Ladder**: Added Tier 4b `SoMGridGrounder` (`gemini-decision-2` 10K RPD / `gemini-4-live` UNLIMITED RPD via SoM box choice & 2-pass `4×4` grid zoom), Tier 5a `CapabilityRouter` multi-model free pooling (`gemini-robotics-er-2-preview` → `gemini-4-hydrogen` → OpenAI-compat VLMs), Tier 6 local `Deixis`, and opt-in low-frequency `CliAgentProvider` (`tier="fallback"`).
- **8 Verified Skills with Machine-Readable Provenance**: Expanded `skills_catalog/` to 8 parameterized skills (`.skill.json` + `.maa.json`) backed by `skills_catalog/records/*.distillation.json` and `skills_catalog/DISTILLATION-LOG.md`.
- **Automated Doc-Drift & Link-Integrity Gate**: Added `scripts/check_docs_drift.py` and `tests/test_docs_drift.py` to enforce version parity, relative markdown link integrity, code-vs-doc counts (11 MCP tools, 8 skills), and zero stale-count regressions in CI.
- **Community & Governance Infrastructure**: Added `CONTRIBUTING.md`, `SECURITY.md`, `CODE_OF_CONDUCT.md`, `.github/PULL_REQUEST_TEMPLATE.md`, and `.github/workflows/ci.yml`.
