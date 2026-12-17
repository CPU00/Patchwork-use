# Changelog

All notable changes to **Patchwork-Use** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [0.1.3] — 2026-12-17

**Multi-Model L4 Grounding Ladder, Closed-Loop Task/Crash-Resume Runtime, Cross-Process Desktop Lease, Thin 8-Verb Python SDK & Community Hygiene**

### Added
- **Multi-Model L4 Grounding Ladder (`core/grounding.py`, `providers/`)**:
  - `SoMGridGrounder` breaking the single-model 20 RPD spatial-grounding ceiling via Set-of-Marks (SoM) labeled box selection and 2-pass `4×4` grid zoom backed by `gemini-decision-2` (10K RPD free) and `gemini-4-live` (UNLIMITED RPD free).
  - Wired `CapabilityRouter` directly into `AutoCoordinateResolver` with a quota-aware per-model RPD pool cascading across `gemini-robotics-er-2-preview` → `gemini-4-hydrogen` → `gemini-2.5-flash` → `OpenAICompatProvider`, plus opt-in low-frequency `CliAgentProvider` (`tier="fallback"`).
- **End-to-End Runtime Closure (`runtime/`, `agents/`, `cli.py`)**:
  - Added `bind_default_task_handlers` wiring `TaskEngine ↔ ActionGateway ↔ MCP/CLI` out of the box with `OutcomeVerifier`-backed `external_write` reconcilers.
  - Added `examples/mcp_crash_resume_e2e.py` exercising real subprocess crash-resume reconciliation over stdio MCP (wired into CI).
- **Lightweight Cross-Process Desktop Control Lease (`core/gateway.py`, `agents/mcp_server.py`)**:
  - Added SQLite WAL-backed `CrossProcessLeaseStore` wired into `ActionGateway` and `patchwork-use mcp` to prevent cursor/keyboard/window contention across concurrent stdio MCP clients (`Codex`, `Gemini CLI`, `Claude Code`).
- **Thin Stable Public SDK Facade (`PatchworkRuntime`)**:
  - Added the 8-verb public Python facade (`observe`, `inspect`, `execute`, `verify`, `run_skill`, `submit_task`, `resume_task`, `cancel`) providing a clean, stable entry point over the Hourglass Runtime.
- **Automated Documentation Drift Gate & Open-Source Community Infrastructure**:
  - Added `scripts/check_docs_drift.py` and `tests/test_docs_drift.py` enforcing version parity, relative markdown link integrity, active-doc drift hygiene, MCP tool/skill count parity, and zero-leak checks.
  - Added `.github/workflows/ci.yml` (cross-OS Ubuntu/Windows × Python 3.12/3.13 matrix), GitHub Issue Forms, `.github/PULL_REQUEST_TEMPLATE.md`, `CONTRIBUTING.md`, `SECURITY.md`, and `CODE_OF_CONDUCT.md`.

### Changed & Fixed
- **Positioning Upgrade & Hypothesis Calibration (`README.md`, `README.zh-CN.md`, `docs/LANDSCAPE-AND-POSITIONING.md`)**:
  - Upgraded bilingual `README` hero positioning to a general-purpose AI agent computer-use runtime (`Explore → Distill → Verify → Replay (+ Recovery)`) and framed the 4-model Gemini Free-First stack as the default free-first backend profile rather than vendor lock-in.
  - Calibrated unbenchmarked quantitative and uniqueness claims (such as `80%–95%` cost reduction and `$0` replay targets) as architectural targets / pre-registered hypotheses pending empirical validation in `PatchworkBench v1` (`v0.2.0`).
- **Documentation Drift Remediation**:
  - Reconciled stale tool counts, skill counts, and outdated architecture descriptions across `docs/ARCHITECTURE.md`, `docs/SKILL.md`, `docs/LANDSCAPE-AND-POSITIONING.md`, `docs/REVIEW-RETROSPECTIVE-v0.1.2.md`, and `docs/RFC-001-ACTUATION-FABRIC.md`.

---

## [0.1.2] — 2026-12-17

**Hourglass Computer-Use Runtime, Code-Enforced Security Firewall, CLI-Verified MCP, 8 Distilled Skills with Provenance, Landscape & Pending Benchmark Blueprint**

### Added
- **Durable Runtime & Unified Budget (`runtime/event_store.py`, `runtime/task_engine.py`, `runtime/budget.py`)**:
  - SQLite WAL `EventStore` and `TaskEngine` (`Mission -> Task -> Step -> Attempt`) with crash-resume `external_write` reconciliation (`StepReconciler`) so interrupted side-effecting steps never silently double-execute.
  - Unified `BudgetController` coordinating Free/Paid tier quotas and USD circuit breakers across all layers and subsystems.
- **CLI-Verified Stdio MCP Server & Agent Delegation (`agents/mcp_server.py`, `agents/delegation.py`, `cli.py`)**:
  - Zero-dependency stdio JSON-RPC 2.0 `PatchworkMcpServer` (`patchwork-use mcp`) with MCP protocol version negotiation (`2024-11-05`..`2025-11-25`), `resources/list`, `prompts/list`, and UTF-8 Windows stdio hardening.
  - **11 canonical underscore tools** complying with `^[a-zA-Z0-9_-]{1,64}$`: `computer_observe`, `computer_inspect`, `computer_execute`, `task_submit`, `task_status`, `task_resume`, `task_cancel`, `skill_list`, `skill_run`, `incident_inspect`, `policy_inspect` — plus backward-compatible dotted aliases.
  - Live CLI integration verified with `gemini` (`0.73.0`) and `codex` (`0.177.3`), plus end-to-end probe script `examples/mcp_closed_loop_live_probe.py`.
- **Code-Enforced Security Policy & Perception-Fusion Guard (`core/policy.py`)**:
  - `SecurityPolicyEngine` wired as **Gate 0** inside both `ActionGateway` and `CliCapabilityAdapter`, enforcing 5 `OS-Harm`-grounded rules in code: workspace path boundary confinement, sensitive credential/system path denylist, dangerous shell command denylist, untrusted-source taint blocking for `external_write`/`shell_exec`/`credential_access`, and prompt-injection sanitization.
  - `PerceptionConflictGuard` detecting UIA/DOM vs. pixel/OCR conflicts before blind actuation.
- **Verified Skill Compiler, 4-Layer Memory & 8 Bundled Distilled Skills (`skills/`, `memory/`, `skills_catalog/`)**:
  - `VerifiedSkill`, 9-kind programmatic `OutcomeVerifier`, `SkillCompiler`, and `SkillExecutor` with single-step UI-drift self-healing and bidirectional MaaFramework Pipeline v2 export.
  - 4-layer `MemoryManager` (Working + Episodic + Semantic FTS5 + Procedural) and 5-signal `MultiSignalStuckDetector`.
  - **8 bundled verified skills** in `skills_catalog/` (`.skill.json` + `.maa.json`): `desktop_save_as_document`, `browser_web_form_and_export`, `windows_app_launch_and_healthcheck`, `git_ci_build_verify_loop`, `excel_csv_table_cleanup_and_export`, `browser_download_and_pdf_archive`, `ide_search_replace_and_run_tests`, and `desktop_batch_screenshot_and_archive`.
  - Machine-readable distillation provenance records (`skills_catalog/records/*.distillation.json`), human-readable [`skills_catalog/DISTILLATION-LOG.md`](skills_catalog/DISTILLATION-LOG.md), and offline deterministic sandbox suite `examples/distill_catalog_suite.py`.
- **Provider-Agnostic Routing, Real-Time Perception & Capabilities (`providers/`, `perception/`, `capabilities/`)**:
  - `CapabilityRouter` across Gemini Free/Paid, OpenAI-compatible local/cloud endpoints, and Anthropic (`local_only` privacy mode, HTTP `429` cooldown, strict side-effect non-retry).
  - `AdaptiveFrameRouter` (3-way fan-out + ring buffer + burst sampling) and 3-channel `InterruptionController` (`stop_speaking` / `stop_thinking` / `stop_acting`) across 5 `InteractionMode`s (`observe`, `coach`, `copilot`, `autopilot`, `teach`).
  - Priority-ordered `CapabilityRegistry` (`P0..P6`) with built-in `CliCapabilityAdapter` and `DesktopUiaCapabilityAdapter`.
- **Positioning, Retrospective & Pending Benchmark Blueprint (`docs/`)**:
  - Added [`docs/LANDSCAPE-AND-POSITIONING.md`](docs/LANDSCAPE-AND-POSITIONING.md) and [`docs/REVIEW-RETROSPECTIVE-v0.1.2.md`](docs/REVIEW-RETROSPECTIVE-v0.1.2.md).
  - Added [`docs/BENCHMARK-DESIGN.md`](docs/BENCHMARK-DESIGN.md) (`PatchworkBench v1`, explicitly marked **Pending Execution / 待实测** — specification only, 0 live benchmark runs executed yet).

---

## [0.1.1] — 2026-12-17

**Unified Narrow Waist & Fault-Injection Hardening**

### Added
- **Unified Narrow Waist (`core/gateway.py`)**: Introduced `ActionGateway`, `ControlLease`, `LeaseManager`, `WorldStateStore`, `ActionIntent`, and `GatewayDecision` to eliminate dual execution paths and route all actuation through a single gated chokepoint.

### Fixed
- Resolved 6 P0 reliability defects surfaced during architecture review:
  1. Orchestrator `dry_run` bypass and all-failed false-pass reporting.
  2. `MacroRunner` silently swallowing action failures and unknown action types.
  3. `decision_engine` missing action outcome tracking.
  4. `MODE_REPAIR` `_active_incident_id` verdict fencing to reject stale or mismatched repair verdicts.
  5. `GroundingCascade.confirm_and_promote(verified=True)` requiring explicit post-action verification before anchor promotion.
  6. Non-abstract `SkillAdapter.invoke_autofight` default implementation and explicit `capabilities()` contract.

---

## [0.1.0] — 2026-12-17

**Initial Release**

### Added
- **5-Layer Heterogeneous Multimodal Core**:
  - Layer 0 (`ffmpeg` hardware/software H.264 rolling 720p@5fps capture + DPI-aware HWND capture), Layer 1 (`gemini-decision-2` warm typed router & 1-prefill batch video QA), Layer 2 (`gemini-4-live` persistent Proactive Video WebSocket), Layer 3 (`gemini-embedding-2` 768-D MRL video memory in SQLite), and Layer 4 (`gemini-robotics-er-2-preview` surgical spatial grounding + OpenAI-compatible local VLM fallback).
  - Free-first -> Paid automatic fallback, `CostGuard` hard USD circuit breakers (`$2.00/session`, `$10.00/day`), `KillSwitchMonitor` (`Escx2` / mouse override), `InputMutex`, 4-state Arbitrator FSM, and `patchwork.incident_bundle/v2` evidence schema.
- **Layer-5 Actuation Fabric**:
  - `core/coords.py` 6-space geometry engine (`VirtualDesktopPx` -> `RelativeAnchor`), `core/distiller.py` `LearnedAnchorCache` (`$0`, `<5 ms` FFT NCC replay), 7-tier `AutoCoordinateResolver`, modern Win32 `SendInput` HAL, bidirectional `MaaFramework` Pipeline v2 bridge, zero-dependency `MacroGraph` engine, and `PlaywrightAdapter`.
