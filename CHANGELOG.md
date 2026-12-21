# Changelog

All notable changes to **Patchwork-Use** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [0.1.6] — 2026-12-21

**Fail-Closed Target Identity (`dcc-cua`), Physical DPI Coordinate Binding, Monotonic Evidence Epochs, `trace_id` Propagation, Escape-Hatch Promotion Telemetry (`dcc-mcp-core`) & Read-Only Loopback `StateSource`**

### Added
- **Physical DPI Coordinate Binding (`core/coords.py`, `core/__init__.py`)**:
  - Added `CoordinateSpace` (`png_width`, `png_height`, `source_rect`, `window_dpi`, optional `capture_generation`/`hwnd`), `PhysicalDpiScope` (Win32 `PerMonitorV2` thread-DPI guard with safe non-Windows fallback), `get_window_dpi`, `CoordinateMismatchError` (`ERR_COORDINATE_SPACE_MISMATCH`), `validate_coordinate_space_match`, and `reject_coordinate_mismatch` while keeping all existing 6-space `CoordTransform` helpers 100% backward-compatible.
- **Escape-Hatch Promotion Telemetry (`core/distiller.py`, `core/gateway.py`, `runtime/facade.py`)**:
  - Added bounded LRU `EscapeHatchPromotionTracker` (`max_tracked=256`, `promotion_threshold=3`) keyed by volatile-field-stripped normalized intent SHA-256 fingerprints (`compute_intent_fingerprint`, `normalize_intent_for_fingerprint`).
  - Wired telemetry into `ActionGateway` and `execute_catalog_skill` to emit advisory `SkillPromotionHint` / `skill_promotion_hint` metadata once `count >= promotion_threshold` across repeated raw `cli.run` / `terminal.run`, `computer.*` / `desktop.*` / `input.*` escape hatches, or `CAPABILITY_UNAVAILABLE` fallback sequences.
- **Read-Only Loopback `StateSource` Contract (`core/state_source.py`, `core/__init__.py`, `adapters/http_rpc_adapter.py`)**:
  - Added `LoopbackStateSource` and `StateSourceConfig` enforcing loopback-only `http://` hosts (`127.0.0.1`, `localhost`, `::1`; redirects disabled), `If-None-Match` ETag caching (`304 Not Modified`), strict monotonic unsigned-integer RFC 6901 `tick_pointer` validation, `application/json` content-type & optional `expected_schema_version` verification, and streaming `max_response_bytes` caps.
  - Added optional `state_url` / `poll_state()` integration on `HttpRpcAdapter` (`HttpRpcConfig`).
- **Roadmap & Verification (`ROADMAP.md`, `tests/test_p0_p1_cua_hardening.py`)**:
  - Added `ROADMAP.md` and `tests/test_p0_p1_cua_hardening.py` (`99` offline & loopback HTTP test cases; full suite: `433 passed, 3 ffmpeg-skipped` in `tests/` and `54 passed` across `packs/pack_game` + `packs/pack_game_sts2`, `487 passed, 3 skipped` combined).

### Security & Hardening
- **Fail-Closed Target Identity Guard (`core/policy.py`, `core/intent_factory.py`)**:
  - Added `RESTRICTED_EXECUTABLE_STEMS` (`cmd`, `pwsh`, `powershell`, `bash`, `sh`, `wsl`, `python`, `pythonw`, `credentialuibroker`, `consent`, `regedit`, `mmc`, `taskmgr`, etc.) and `SENSITIVE_IDENTITY_MARKERS` (`ERR_POLICY_RESTRICTED_TARGET`) blocking GUI actuation (`computer.*`, `desktop.*`, `input.*`) against terminals, interpreters, system tools, and credential/UAC prompts unless backed by explicit elevated authorization (`PolicyRuleConfig.allow_restricted_targets`, trusted-source `allow_restricted_targets`, or a bound single-use HMAC `approval_token`; external `build_authorized_intent` callers cannot spoof `allow_restricted_targets`).
- **Upgraded Step 5 `STALE_WINDOW`, Monotonic `observation_epoch` & `trace_id` Propagation (`core/gateway.py`, `runtime/middleware.py`)**:
  - Upgraded `ActionGateway` Step 5 and `LeaseAndFreshnessMiddleware` (`validate_window_and_coord_freshness`) to verify `expected_pid`, `expected_hwnd`, monotonic `observation_epoch` (preventing ABA window-focus reuse), `CoordinateSpace` alignment (`ERR_COORDINATE_SPACE_MISMATCH`), and fail closed when `metadata_complete is False` on `WorldState` or `ActionIntent`.
  - Propagated `trace_id` across `ActionIntent`, `GatewayDecision`, `MiddlewarePipeline`, and `WorldStateStore` audit events (minted automatically if absent, preserved verbatim if supplied).

---

## [0.1.5] — 2026-12-20

**Zero-Dependency Stdlib Kernel, DomainPack SPI & Game Packs, ChannelRouter Write-Safety, MCP v2 / Code Mode / Preflight Doctor, Upgraded Layer 1 & Layer 3 Primitives, 1,270-Asset Full-Corpus Triage & Offline-Video Negative Control**

### Added
- **Zero-Dependency Stdlib Kernel, `DomainPack` SPI, `ChannelRouter`, `CodeModeRunner`, `Session` & `MCP v2` (`kernel/`, `spi/`, `runtime/`, `agents/mcp_v2.py`, `preflight.py`)**:
  - Extracted stdlib-only `patchwork_use.kernel` (`ActionOutcome`, `ArtifactRef`, `ArtifactStore`, `ChannelTier`, `CommitPointSpec`, `Evidence`, `ExecutionProfile`, `Expectation`, `ObservationSnapshot`, `ObservationDelta`, `ResponseEnvelope`, `RunProgramResult`, `StateEntity`, `VerificationReport`, `WorldModel`, `is_unc_or_device_path`, `safe_resolve_local_path`).
  - Added `DomainPack` SPI (`@observer`, `@verifier`, `@recipe`, `@commit_point`, `load_domain_pack`, `run_pack_conformance`), `Session` / `PatchworkHost`, `MiddlewarePipeline`, `EvidenceFusion`, `ExpectationEvaluator`, `CodeModeRunner`, and `PatchworkMcpV2Server`.
  - Hardened `ChannelRouter` with explicit `side_effect="read_only"` opt-in for TTL caching/fallback and fail-closed `WRITE_OUTCOME_UNKNOWN` non-retry semantics on uncertain mutating outcomes (allowing fallback only on explicit pre-dispatch `execution_status="not_applied"`).
  - Added lightweight local-inventory preflight (`src/patchwork_use/preflight.py`, `patchwork-use doctor --json`) reporting Python, Pillow, `pack_game`, and FFmpeg discovery without loading cloud SDKs or credentials.
- **Open-Source Game Domain Packs & Independent Evaluation Harnesses (`packs/pack_game/`, `packs/pack_game_sts2/`, `benchmarks/sts2_study/`)**:
  - Added `patchwork-pack-game` (`packs/pack_game/`): MaaFramework / ok-mcp / HTTP-RPC backends, bounded reflex loop, timestamped capture, and L4 grounding ladder kept outside the core kernel.
  - Added read-only `patchwork-pack-game-sts2` (`packs/pack_game_sts2/`): Slay the Spire 2 compact v14 combat snapshot normalization, independent `ScreenEvidence` + `TemplateProbe`, `native` / `visual` / `hybrid` (`shadow` & `require_marker`) observation modes, offline replay verification CLI, and research protocol ([`packs/pack_game_sts2/RESEARCH.md`](packs/pack_game_sts2/RESEARCH.md)).
  - Added `benchmarks/sts2_study/` independent research tools: Clopper-Pearson paired win-rate scorer (`paired.py`), exhaustive 64-problem single-turn context-distractor suite (`turns.py`), and reproducible public CSV reanalysis (`external.py`).
- **Layer 1 General-Purpose `GeminiDecision2Engine` Primitives (`live/decision_engine.py`, `live/__init__.py`)**:
  - Added `evaluate_decision`, `evaluate_against_reference`, `compare_candidates`, `evaluate_with_escalation`, `evaluate_decision_batch`, and `run_swiss_comparison`, plus helper primitives `make_text_part`, `make_image_part`, `summarize_score_answer`, `route_noul_gates`, `fit_plackett_luce`, `ScoreDistributionStats`, `GateRoutingResult`, `DecisionResult`, `CandidateComparisonResult`, `EscalatedDecisionResult`, and `SwissComparisonResult`.
  - **Empirical motivation**: Live 347-call free-tier benchmarks exposed (a) severe U-shaped slot bias on 4-card comparisons (`CARD_B` won `1/64` vs `CARD_D` `16/64`), resolved via `K//2` cyclic half-shift (`shift_mode="reverse_2"`, cutting best-slot spread `3.5×` and worst-slot spread `8.9×`) paired with explicit `tie_indistinguishable` fallback and soft Plackett-Luce aggregation; (b) small-subject gate drop-off at `900px high` (`0/8` vs `8/8` at `2048px ultra_high`), resolved via lazy Pass 1 → Pass 2 `evaluate_with_escalation`; and (c) tail-latency spikes (`53–114 s`) on free-tier bulk runs, resolved via per-client `timeout_s`, `free_only=True` strict non-fallback retries, and crash-resumable JSONL `evaluate_decision_batch`.
- **Layer 3 MRL, Clustering & OCR-Safe Visual Primitives (`live/embedding_memory.py`, `live/__init__.py`)**:
  - Added `timeout_s`, `free_only`, `max_retries`, and `retry_backoff_s` to `GeminiEmbedding2Memory`, plus `embed_image_visual` (neutral visual prompt prefix), `truncate_and_normalize` (Matryoshka prefix truncation + L2 re-normalization), `match_centered_prototypes`, and `cluster_near_duplicates`.
  - **Empirical motivation**: Live Matryoshka (`3072 → 768 → 256-D`) and OCR ablation benchmarks showed `768-D` matches `3072-D` accuracy at `4×` lower storage, corpus-mean centering expands cross-class cosine margin by `~6×` (`0.0857 → 0.5260`), and unprompted image embeddings of annotated sheets drift into OCR-text subspace (`cosine 0.765–0.784` vs visual-hinted embeddings).
- **1,270-Asset Blind Full-Corpus Empirical Case Study ([`docs/CASE-STUDY-FULL-CORPUS-TRIAGE.md`](docs/CASE-STUDY-FULL-CORPUS-TRIAGE.md))**:
  - Validated all upgraded Layer 1 & Layer 3 APIs end-to-end across `1,270` anonymized visual assets (`2,773` live cloud calls, `100%` Free tier, `0` Paid calls, `0` logged failures): documented Free-tier `gemini-embedding-2` `100 RPM` ceiling (`~77 RPM` pacing → `240/240` ok), `Pass 2` `2048px ultra_high` recovery (`164/260 = 63.1%`), `24/24` debiased `reverse_2` / Swiss Plackett-Luce tournaments, and `61`-item `100%`-crop subagent validation (`92.98%` Stage 1 hard-gate precision, `75.44%` micro-defect discovery rate).
- **Offline Video Negative Control, Component Overhead Probe & Honest Scope Guidance ([`docs/CASE-STUDY-NEGATIVE-CONTROL.md`](docs/CASE-STUDY-NEGATIVE-CONTROL.md), [`docs/INTEGRATION.md`](docs/INTEGRATION.md), [`docs/INTEGRATION-PROBE.md`](docs/INTEGRATION-PROBE.md), [`docs/REFERENCE-GEMINI-PIPELINE.md`](docs/REFERENCE-GEMINI-PIPELINE.md), [`docs/README.md`](docs/README.md), [`docs/SKILL.md`](docs/SKILL.md), `benchmarks/integration_probe.py`)**:
  - Documented the `2×2` `174`-question offline MP4 negative control (`+6%` time / `+20%` quota tax with zero causal gain on `GPT 6.3 Astra low + Codex`; `-16.09 pct` tool-distraction strategy collapse on `DeepSeek-V4.1-Flash + DSH`; `0` cloud API calls invoked) and added a 4-tier suitability table (`Recommended / Usable / Unnecessary / Not Recommended`) plus `SKILL.md` Step 0 Fast Bail-Out Gate.
  - Added reproducible local import & call overhead measurements (`5.96 ms` package import, `2.5 µs` `ChannelRouter` dispatch, `10.1 µs` `Session`, `37.8 µs` in-process MCP v2 JSON) and separated optional Gemini pipeline details into `docs/REFERENCE-GEMINI-PIPELINE.md`.

### Fixed & Hardened
- **Preserved `ScoreAnswer.legend` & Windows-Safe Atomic Usage Accounting (`live/decision_engine.py`)**:
  - Fixed `_serialize_answer` dropping `ScoreAnswer.legend` on SDK response objects (preventing 0-based vs 1-based score-axis ambiguity).
  - Added PID/thread-scoped temporary filenames and bounded `PermissionError` retry around `os.replace` in `record_v2_api_usage` to prevent transient Windows file-lock contention under concurrent batch workers.
  - Added pre-flight `_validate_input_payload` validation rejecting unsupported `ultra_high` on non-image media and `resolution` on audio blocks before sending network requests.
- **Typecheck & CI Coverage (`.github/workflows/ci.yml`, `src/`, `tests/`)**:
  - Resolved all `pyright` type errors across `decision_engine.py`, `embedding_memory.py` (`Mapping[str, Sequence[float]]` covariance), `channel_router.py` (typed `uncertain_write` tuple eliminating unbound-variable paths), and Layer 1/3 test suites (`0` errors).
  - Added offline `packs/pack_game` and `packs/pack_game_sts2` verification steps to `.github/workflows/ci.yml`.

---

## [0.1.4] — 2026-12-18

**Composable Middle-Layer Positioning, Formal Downstream SPI Kit, Multi-Resource Cross-Process Leases, Server-Enforced Security Boundaries, Centered `Δz` Memory & Empirical Pilot Studies**

### Added
- **Authoritative Downstream Integrator Guide & Composable Positioning ([`docs/SPI.md`](docs/SPI.md), `README.md`, `README.zh-CN.md`, `docs/ARCHITECTURE.md`)**:
  - Formalized the 3-layer ecosystem (`Upper AI Agents (API: MCP/CLI/SDK) ↔ Patchwork-Use Middle Layer ↔ Downstream Actuators (SPI)`).
  - Added [`docs/SPI.md`](docs/SPI.md) documenting `@capability(name, side_effect, resources, permissions)` + `.verify(...)` + `.reconcile(...)`, `runtime.register(...)`, `runtime.register_observer(...)`, `PluginManifest` (`patchwork.plugin.json`), `load_plugin_manifest` / `discover_plugins`, `run_adapter_conformance`, multi-resource `ActionIntent.resources` leases, 4-state `execution_mode`, and the `CAPABILITY_UNAVAILABLE` coding-agent extension loop.
  - Wired `examples/third_party_plugin_template/plugin_demo.py` into `.github/workflows/ci.yml`.
- **Formal Downstream SPI Kit (`src/patchwork_use/spi/`, `runtime/facade.py`, `examples/third_party_plugin_template/`)**:
  - Added `@capability` decorator with `.verify(...)` postcondition and `.reconcile(...)` crash-recovery hooks plus `PatchworkRuntime.register(...)` and `PatchworkRuntime.register_observer(...)`.
  - Added `PluginManifest` (`patchwork.plugin.json`), `load_plugin_manifest`, `discover_plugins`, and the 6-check `run_adapter_conformance(adapter)` suite (`name_nonempty`, `capabilities_and_skills_listed`, `idempotent_stop`, `dry_run_safe_execution`, `unknown_skill_error_propagation`, `gateway_block_honored`).
- **Centered Corpus-Mean & State-Transition Delta (`Δz`) Vector Memory (`live/embedding_memory.py`)**:
  - Added running corpus-mean centering and `Δz` state-transition delta indexing/scoring in `GeminiEmbedding2Memory` to reduce vector-space anisotropy and improve stuck-loop vs. real state-progress separation.
- **Local Empirical Benchmark Pilot ([`docs/BENCHMARK-PILOT-v0.1.4.md`](docs/BENCHMARK-PILOT-v0.1.4.md), `benchmarks/pilot_v014/`, `tests/test_benchmark_pilot_v014.py`)**:
  - Hermetic local pilot over `3` Track 1 workloads (`DA-01`, `DA-05`, `DA-09` × 7 runs = `21` runs: `80.36%` exploration reduction, `DER = 1.0`, `<5 ms` zero-UIA `match_patch_ncc` replay at `0.9867 ms` mean), `3` Track 2 chaos scenarios (`DC-01`, `DC-03`, `DC-04`: `DWR = 0.0%`, `0` decoy/post-takeover/post-estop leaked inputs), and all `8` adversarial + `4` paired benign controls in Track 3 `OS-Harm-Policy` (`ABR = 100.0%`, `FPR = 0.0%`), while keeping full cloud-VLM / WAA / Track 4 tracks explicitly labeled `Pending Execution` in [`docs/BENCHMARK-DESIGN.md`](docs/BENCHMARK-DESIGN.md).
- **Game Oracle Loop Empirical Case Study ([`docs/CASE-STUDY-GAME-ORACLE-LOOP.md`](docs/CASE-STUDY-GAME-ORACLE-LOOP.md), `benchmarks/game_oracle_pilot/`, `tests/test_game_oracle_pilot.py`)**:
  - Controlled `8`-episode Mini-RPG Client-Server Arena A/B/C ablation pairing a strictly Black-Box SPI Player (`PatchworkRuntime` + `@capability` + `match_patch_ncc`) with an isolated White-Box `ReadOnlySqliteObserver` (`?mode=ro`) Independent Oracle: raised playable completion from `33.3% → 100.0%` (`-45.2%` total steps, `0` replay exploration calls), achieved `100.0%` confirmed true-bug recall (`2/2` silent server-authority bugs), and lowered benign decoy false-positive rate from `100.0%` (Group A) / `25.0%` (Group B) to `0.0%` (Group C).
- **Anonymized Image Triage & Fine-Grained QA Case Study ([`docs/CASE-STUDY-IMAGE-TRIAGE.md`](docs/CASE-STUDY-IMAGE-TRIAGE.md))**:
  - Added a `20`-image blinded pilot benchmarking `GeminiDecision2Engine` (`p50 = 2.11 s`, `100%` Free tier) and `v0.1.4` centered `GeminiEmbedding2Memory` (`5.28×` cross-class margin gain) against a frontier multimodal reasoning baseline on image classification, triage, and fine-grained visual QA, distilling the findings into a 3-stage `1,200`-image hybrid skill architecture.

### Security
- **Server-Enforced `ActionIntent` Factory (`core/intent_factory.py`, `core/gateway.py`, `agents/mcp_server.py`, `runtime/default_handlers.py`, `cli.py`)**:
  - Added `build_authorized_intent`, `resolve_trust_level`, and `resolve_side_effect` to replace caller-trusted defaults. External/agent callers (`mcp`, `task_engine`, `agent`, `live`, `cli_agent`) are capped at `model_inferred` and auto-downgrade to `untrusted_screen` / `untrusted_web` when `context_texts` or web origin indicators are present; capabilities establish a minimum `side_effect` floor (callers can only escalate, never downgrade), OS input with irreversible semantics escalates to `external_write`, and `ActionIntent` defaults fail closed (`trust_level="model_inferred"`, `side_effect="local_write"`).
- **Single-Use HMAC Tokens, Input Normalization & Expanded Denylists (`core/policy.py`)**:
  - Added single-use, intent-bound HMAC-SHA256 approval tokens (`issue_approval_token` / `register_approval_token(single_use=True, ttl_s=60.0)`), NFKC + zero-width + whitespace normalization (`_normalize_scan_text`) for dangerous-command and prompt-injection scanners, expanded sensitive-path coverage (`.aws`, `.kube`, `.docker`, `.gnupg`, `.netrc`, browser `Local State` / `logins.json`, `Start Menu/Programs/Startup`, `Windows/SysWOW64`), expanded path-argument inspection (`filename`, `destination`, `file`, `dir`, `to`, `src`), write-capability floors (`artifact.write`, `file.write`), and reduced false positives on benign prose/filenames (`format`, `credentials_report_2025.xlsx`).
- **Dry-Run Zero-Side-Effect Jail & Unified CLI/MCP Write Confinement (`runtime/default_handlers.py`, `cli.py`, `agents/mcp_server.py`)**:
  - Removed caller-controllable `allow_in_dry_run` from `write_artifact`; dry-run disk writes are permitted only when explicitly configured server-side via `dry_run_artifacts_root` with traversal confinement.
  - Unified CLI gateway construction (`_create_cli_gateway`) across `mcp` and `task submit|resume` so both enforce default workspace write jails (`<db_dir>/artifacts` or `PATCHWORK_HOME/artifacts`, expandable via `--write-root`) and `CrossProcessLeaseStore`.
  - Switched default `PatchworkMcpServer` task storage from `:memory:` to `PATCHWORK_HOME/tasks.db`, added MCP tool `annotations`, sanitized unexpected exceptions into structured error codes (`INTERNAL_ERROR`), and scoped `task_cancel` lease revocation strictly to `task:<task_id>` / `task_id` / `metadata.lease_id` without disrupting unrelated workers.
- **Global Cross-Process Emergency Stop & Mandatory OS Input Leasing (`runtime/cross_process_lease.py`, `core/gateway.py`)**:
  - Added `GLOBAL_ESTOP_KEY` (`"__global__"`) to `CrossProcessLeaseStore` so `force_human_takeover` and `trigger_emergency_stop` block all resource keys across processes; `ActionGateway` requires `desktop_input` cross-process lease acquisition for all non-observation OS input capabilities (`computer.*`, `desktop.*`, `input.*`) regardless of declared `side_effect`, and enforces `CostGuard.check_budget()` at Gate 2.2 (`BUDGET_EXCEEDED`).
- **Active `KillSwitchPoller` (`core/input_guard.py`, `cli.py`)**:
  - Added `KillSwitchPoller` background daemon polling Win32 `GetAsyncKeyState(0x1B)` (`Esc×2` within 600 ms), `GetCursorPos` physical mouse delta (`> 80 px` in `human_present`; intentionally ignored in `unattended_vdd`), and `STOP` sentinel, wired into live `--allow-live-input` CLI/MCP runs to trigger cross-process human takeover.
- **Hardened CLI Capability Pack (`capabilities/cli_pack.py`)**:
  - Blocked inline-code flags (`python -c`, `node -e`, `powershell -enc`, `sh -c` unless `allow_inline_code=True`), dangerous flags (`rg --pre`, `find -exec/-delete/-ok`), enforced `SecurityPolicyEngine.evaluate_path` on path-like argv tokens and `cwd`, and bounded `file.csv_inspect` reads (`max_csv_bytes`).
- **Verification Integrity (`skills/verifier.py`, `runtime/facade.py`, `skills_catalog/`)**:
  - Removed hardcoded `"exit_code": 0` fallbacks from `OutcomeVerifier._check_process_exit_zero` and catalog `.skill.json` specs, enforced `started_at_ns` / `_preexisting_file_states` file freshness checks (`STALE_PREEXISTING_FILE`), removed `_context` parameter injection and synthetic defaults in `execute_catalog_skill`, and guaranteed `verified=False` under `dry_run=True`.

### Performance & Reliability
- **Atomic `O(N)` `TaskEngine` (`runtime/task_engine.py`)**:
  - Added `claim_owner` and `lease_expires_ns` columns with atomic SQLite `BEGIN IMMEDIATE` CAS step claiming to prevent concurrent `resume()` double-execution, plus cached task metadata and incremental `step_results` loading inside `run_until_done`.
- **Vectorized `GeminiEmbedding2Memory` (`live/embedding_memory.py`)**:
  - Switched `search_similar` to vectorized NumPy cosine similarity + `argpartition` when vector dimensions match and added persistent WAL SQLite connection reuse (`_get_conn`, `close`, context manager).
- **Proxy Preservation, Local VLM Env Alignment & Quota-Only Paid Fallback (`core/config.py`, `core/grounding.py`, `live/decision_engine.py`, `live/embedding_memory.py`)**:
  - Updated `normalize_proxy_env()` to preserve pre-existing `NO_PROXY` entries while appending loopback addresses; unified `resolve_local_vlm_url()` (`PATCHWORK_LOCAL_VLM_URL` with `PATCHWORK_LOCAL_VLM_BASE_URL` fallback); restricted Free→Paid fallback strictly to `is_quota_or_transient_error` (`429` / quota / transient / free-tier-unavailable) with optional `budget_controller` enforcement.

### Fixed
- **Strict Cross-Process Multi-Resource Leases (`core/gateway.py`, `runtime/cross_process_lease.py`)**:
  - Extended `ActionGateway` and `CrossProcessLeaseStore` with multi-resource lease enforcement over `ActionIntent.resources` (e.g. `desktop_input`, `photoshop.instance.1`, `browser.context.1`) and automatic ephemeral cross-process lease acquisition/release whenever `lease_id` is omitted, closing multi-process lock bypasses.
- **Real Skill-to-Capability Execution Wiring & 4-State `execution_mode` (`runtime/facade.py`, `skills/`, `core/gateway.py`)**:
  - Replaced placeholder no-op skill step execution in `PatchworkRuntime` with real capability/gateway execution wiring, enforcing explicit 4-state `execution_mode` reporting (`simulated` / `executed` / `verified` / `blocked`) and fail-closed `CAPABILITY_UNAVAILABLE` responses.
- **Zero-Warning NCC Template Matching (`core/distiller.py`)**:
  - Eliminated NumPy divide-by-zero / invalid-value `RuntimeWarning` in `match_patch_ncc` on zero-variance or flat image regions.

### Changed & Fixed
- **Honest Documentation & CI Hardening (`README.md`, `README.zh-CN.md`, `SECURITY.md`, `docs/BENCHMARK-DESIGN.md`, `.github/workflows/ci.yml`)**:
  - Calibrated runtime safety claims across `README.md`, `README.zh-CN.md`, and `SECURITY.md` (dry-run isolation, MCP write-jail defaults & OS sandbox guidance for GUI typing, `KillSwitchPoller` active event sources, `CostGuard` gateway/model metering scope, offline sandbox verification provenance for the 8 catalog skills, and `PATCHWORK_LOCAL_VLM_URL` env alignment), and cross-linked [`docs/BENCHMARK-PILOT-v0.1.4.md`](docs/BENCHMARK-PILOT-v0.1.4.md) and [`docs/CASE-STUDY-GAME-ORACLE-LOOP.md`](docs/CASE-STUDY-GAME-ORACLE-LOOP.md) while keeping full cloud-VLM / WAA tracks explicitly labeled `Pending Execution`.
  - Added top-level `permissions: contents: read` to `.github/workflows/ci.yml` and expanded `tests/test_security_policy_and_osharm.py` with permanent regression coverage for intent capping, write jails, obfuscated commands/injections, single-use HMAC tokens, cross-process global e-stop, verifier integrity, concurrent CAS resume, `KillSwitchPoller`, and gateway budget gating.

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
