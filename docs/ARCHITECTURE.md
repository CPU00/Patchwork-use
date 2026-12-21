# Patchwork-Use architecture

## Execution paths

A host can call a single provider directly. MCP v2 exposes a Session that can also be opened from Python through PatchworkHost. Code Mode runs restricted local programs over session capabilities. DomainPack supplies capabilities, observers, recipes and optional snapshots. The [game pack](../packs/pack_game) keeps reflex decisions and backend adapters outside the kernel.

```text
Host (model, scheduling, retention)
  ├─ source media → host decoder or live model
  ├─ standalone component → result
  └─ Python / MCP v2 → Session.act → ActionGateway → ChannelRouter → provider
                         ↑                              ↓
                         └── observer refresh / expectation check on success
```

Direct provider and router calls skip Session checks. Use the gated path for side effects. Session uses kernel state and artifact handles. The durable TaskEngine is separately selected. The [Gemini pipeline](REFERENCE-GEMINI-PIPELINE.md) is optional. See [execution contracts](INTEGRATION.md).

## Integration boundaries

The pipeline below describes one composition. A host may keep its existing media, scheduling, or storage stack and integrate individual capabilities.

| Scope | Runtime responsibility | Host responsibility |
|---|---|---|
| One action | Report execution and verification outcomes, including failures | Decide whether an uncertain outcome warrants reconciliation or another attempt |
| Real-time interaction | Expose selected observations and actions | Own the live connection, latency policy, and media path |
| Unattended work | Provide task persistence and resume through the SQLite TaskEngine when selected | Supervise process restarts and decide which tasks may resume |
| Domain workflows | Expose reusable skills, adapters, and verification | Compile business rules into workflows and set access, retention, and deletion policies |

Distinguish coordination state (such as resource leases), durable task checkpoints, and long-term user history. Selecting one does not imply a need for the others. This division describes ownership, not a guarantee of zero disk writes. Inspect the enabled stores, recorders, and logs before deploying a short-lived session.

## Historical contracts

### Four-Signal Evidence Schema (`patchwork.incident_bundle/v2`)

Whenever an anomaly triggers `MODE_REPAIR`, the Arbitrator snapshots a monotonically aligned `[t_start, t_end]` evidence bundle combining **four independent signals** so downstream engineers or coding agents can triangulate root cause without guessing:

```json
{
  "schema": "patchwork.incident_bundle/v2",
  "incident_id": "inc_20261217_011500_001",
  "session_id": "sess_20261217_010000",
  "timestamp_utc_ms": 1797469500120,
  "window_monotonic_s": [142.30, 162.30],
  "trigger_source": "adapter_on_error | proactive_video | stuck_loop_cosine | telemetry_exception | backend_error",
  "mode_before_incident": "MODE_SKILL | MODE_LIVE",
  "signal_1_video": {
    "clip_path": "clips/clip_007.mp4",
    "keyframe_path": "artifacts/keyframe.png",
    "observer_symptom": "Checkout confirmation modal stayed in loading spinner for 18s",
    "observer_expected": "Receipt banner should appear within 3s",
    "decision_audit": {
      "visual_score": 0.42,
      "transient_error_toast": true,
      "ui_unresponsive_or_stuck": true
    },
    "embedding_cosine_prev": 0.981
  },
  "signal_2_app_logs": {
    "log_slice_path": "artifacts/app_log_slice.log",
    "error_lines": [
      "ERROR [CheckoutController] NullReferenceException while rendering receipt summary"
    ]
  },
  "signal_3_telemetry": {
    "telemetry_slice_path": "artifacts/telemetry_slice.ndjson",
    "exceptions": [
      {
        "type": "NullReferenceException",
        "source": "CheckoutController.RenderReceipt",
        "ts_utc_ms": 1797469498910
      }
    ],
    "rpc_errors": [
      {"endpoint": "POST /api/v1/orders/confirm", "status": 500, "elapsed_ms": 14.2}
    ]
  },
  "signal_4_db_diff": {
    "db_path": "app_state.db",
    "read_mode": "ro",
    "tables_touched": ["orders", "inventory_ledger"],
    "row_deltas": {"orders": "+1", "inventory_ledger": "0"}
  },
  "adapter_context": {
    "adapter_name": "Win32DesktopAdapter",
    "task_name": "CheckoutFlow",
    "failed_step": "WaitReceiptBanner",
    "recent_actions": [
      {"t_ms": 1797469495000, "actor": "skill", "action": "click_norm(500, 720)"}
    ]
  },
  "cost_snapshot": {
    "tier_used": "free",
    "fallback_reason": null,
    "session_usd": 0.0
  }
}
```

---

### Hourglass Runtime Architecture (`v0.1.2`–`v0.1.4`)

`v0.1.2` unifies real-time copilot control and long-horizon unattended execution around a single **Hourglass Narrow Waist** so no subsystem can bypass safety, lease, budget, or audit invariants:

```mermaid
flowchart TB
    subgraph TOP["Upper Brain, Agents & Perception"]
        MCP["PatchworkMcpServer (11 stdio tools) & JSON CLI"]
        ENG["Durable TaskEngine (Mission -> Task -> Step -> Attempt)"]
        PROV["CapabilityRouter (Gemini / OpenAI-Compat / Anthropic)"]
        PERC["AdaptiveFrameRouter (3-way fan-out + burst)<br/>& 3-Channel InterruptionController"]
        SKL["Verified Skill Compiler + 4-Layer MemoryManager<br/>+ 5-Signal MultiSignalStuckDetector"]
    end

    subgraph WAIST["Unified Narrow Waist (core/gateway.py)"]
        GW["ActionGateway (8 Safety Gates + PerceptionConflictGuard)<br/>SecurityPolicyEngine · ControlLease · WorldStateStore · BudgetController"]
    end

    subgraph BOT["Priority-Ordered CapabilityRegistry (P0 -> P6)"]
        P0["P0 API/CLI (CliCapabilityAdapter)"]
        P1["P1 Browser (PlaywrightAdapter)"]
        P2["P2 UIA (DesktopUiaCapabilityAdapter)"]
        P3["P3 Verified Skill (skills_catalog/ & MacroRunner)"]
        P4["P4 CV/OCR & MaaFramework"]
        P5["P5 VLM Grounding (SoMGrid / Multi-Model Pool / Local VLM)"]
        P6["P6 Raw SendInput HAL (Win32SendInputDriver)"]
    end

    TOP --> GW --> BOT
```

### Key `v0.1.2` Subsystems

1. **Unified Narrow Waist (`core/gateway.py`, `core/policy.py`)**:
   - `ActionGateway` mediates every `ActionIntent` and enforces **8 hard gates (Gate 0 `SecurityPolicyEngine` + 7 runtime gates**: active `ControlLease` ownership, non-revoked lease, non-expired deadline, foreground window match against `WorldStateStore`, non-cancelled thread, mode/dry-run gate, and `BudgetController` authorization), paired with `PerceptionConflictGuard` to block blind actuation when UIA/DOM state disagrees with live pixels/OCR.
   - Eliminates the historical split between `SkillAdapter` execution and `gemini-4-live` direct actuation.

2. **Durable Runtime & MCP (`runtime/`, `agents/`, `cli.py`)**:
   - `EventStore` (SQLite WAL append-only event log) + `TaskEngine` (`Mission → Task → Step → Attempt`) persist every checkpoint and classify steps by `SideEffectKind` (`read_only`, `local_write`, `external_write`). On crash-resume, `external_write` steps invoke a `StepReconciler` before retrying so side effects never silently double-execute.
   - `BudgetController` unifies per-tier quotas and USD caps across live, decision, embedding, grounding, and provider router calls.
   - `PatchworkMcpServer` (`patchwork-use mcp`) exposes **11 canonical underscore stdio JSON-RPC 2.0 MCP tools** (`computer_observe`, `computer_inspect`, `computer_execute`, `task_submit`, `task_status`, `task_resume`, `task_cancel`, `skill_list`, `skill_run`, `incident_inspect`, `policy_inspect`; dotted aliases retained for backward compatibility) paired with `CodingAgentDelegate` and JSON CLI subcommands (`patchwork-use task|skill|incident`).

3. **Verified Skill Compiler, 4-Layer Memory & Stuck Detection (`skills/`, `memory/`, `skills_catalog/`)**:
   - Two-phase distillation: `TrajectoryRecorder` captures exploratory steps → `SkillCompiler` synthesizes a parameterized `VerifiedSkill` (`candidate`) → `OutcomeVerifier` checks machine-verifiable pre/postconditions → promotes to `verified` for `$0` replay via `SkillExecutor` with single-step drift self-healing and MaaFramework `.maa.json` export.
   - `MemoryManager` provides Working, Episodic, Semantic (SQLite FTS5), and Procedural layers. `MultiSignalStuckDetector` fuses 5 signals (visual stagnation, repeated actions, failure streaks, oscillation, and timeout/no-progress) into typed `StuckVerdict` classifications.
   - Ships **8 verified skills** in [`skills_catalog/`](../skills_catalog/README.md) (with machine-readable provenance in `skills_catalog/records/*.distillation.json` and [`skills_catalog/DISTILLATION-LOG.md`](../skills_catalog/DISTILLATION-LOG.md)) and runnable examples (`examples/distill_01..03_*.py`, `examples/distill_catalog_suite.py`, `examples/mcp_closed_loop_live_probe.py`).

4. **Provider-Agnostic Routing, Adaptive Perception & Interruption (`providers/`, `perception/`, `capabilities/`)**:
   - `CapabilityRouter` routes `ProviderRequest`s by `ModelCapability` across `GeminiProvider`, `OpenAICompatProvider`, and `AnthropicProvider`, enforcing `PrivacyMode` (`local_only`), HTTP `429` cooldown windows, and strict non-retry on side-effecting calls.
   - `AdaptiveFrameRouter` fans captured frames out to 3 sinks (recorder, fast router, live observer) with a bounded ring buffer and motion-triggered burst sampling.
   - `InterruptionController` separates `stop_speaking`, `stop_thinking`, and `stop_acting` channels across 5 interaction modes (`observe`, `coach`, `copilot`, `autopilot`, `teach`).
   - `CapabilityRegistry` selects the lowest-tier (most deterministic) registered provider from `P0 API/CLI` down to `P6 SendInput`.

### `v0.1.3` Middle-Layer Closure (Default Handlers, Cross-Process Lease & Thin SDK Facade)

`v0.1.3` closes the operational gap between individual runtime primitives and drop-in host integration:

1. **Default Closed-Loop Task Handlers (`bind_default_task_handlers`)**:
   - Wires `TaskEngine ↔ ActionGateway ↔ MCP/CLI` out of the box with default step handlers and `OutcomeVerifier`-backed `StepReconciler`s for `external_write` steps.
   - Ensures tasks submitted over `patchwork-use mcp` or CLI execute through the full 8-gate `ActionGateway` and safely reconcile interrupted side effects across real subprocess restarts (verified end-to-end by `examples/mcp_crash_resume_e2e.py`).
2. **Cross-Process Desktop Control Lease (`CrossProcessLeaseStore`)**:
   - A lightweight SQLite WAL lease table wired into `ActionGateway` and `patchwork-use mcp`.
   - Coordinates exclusive desktop actuation across concurrent stdio MCP clients (`Codex`, `Gemini CLI`, `Claude Code`) using lease TTLs and stale-PID detection so two coding agents can never fight over the same OS cursor, keyboard, or foreground window.
3. **Thin 8-Verb Public Python SDK Facade (`PatchworkRuntime`)**:
   - Exposes a minimal, stable Python surface — `observe`, `inspect`, `execute`, `verify`, `run_skill`, `submit_task`, `resume_task`, and `cancel` — that composes `ActionGateway`, `TaskEngine`, `OutcomeVerifier`, `SkillRegistry`, and `CrossProcessLeaseStore` without requiring callers to wire internal subsystems manually.

### `v0.1.4` Composable Middle-Layer & SPI Closure

`v0.1.4` hardens Patchwork-Use into an extensible 3-layer runtime (`Upper AI Agents ↔ Patchwork-Use Middle Layer ↔ Downstream Actuators`) and resolves the multi-process lease and skill-wiring gaps surfaced in the `v0.1.3` review:

1. **Formal SPI Layer (`patchwork_use.spi` — [SPI.md](SPI.md))**:
   - Exposes `@capability(name, side_effect, resources, permissions)` with `.verify(...)` and `.reconcile(...)` decorators bound via `PatchworkRuntime.register(...)`, paired with `PatchworkRuntime.register_observer(...)` for read-only telemetry hooks.
   - Adds declarative `PluginManifest` (`patchwork.plugin.json`) discovery (`load_plugin_manifest`, `discover_plugins`) and the 6-check `run_adapter_conformance(adapter)` verification suite (`name_nonempty`, `capabilities_and_skills_listed`, `idempotent_stop`, `dry_run_safe_execution`, `unknown_skill_error_propagation`, `gateway_block_honored`).
2. **Strict Cross-Process Multi-Resource Leases (`ActionIntent.resources` & `CrossProcessLeaseStore`)**:
   - Extends `CrossProcessLeaseStore` + `ActionGateway` from a single `desktop_input` lock to per-intent resource sets (`ActionIntent.resources`: e.g. `desktop_input`, `photoshop.instance.1`, `browser.context.1`), allowing disjoint resources to execute in parallel while serializing overlapping resources under SQLite WAL `BEGIN IMMEDIATE` locks.
   - Automatically acquires and releases an ephemeral cross-process lease when `lease_id` is omitted, eliminating silent lock bypasses across concurrent MCP/CLI processes.
3. **4-State `execution_mode` & Real Skill-to-Capability Wiring (`runtime/facade.py`, `core/gateway.py`)**:
   - Replaces stubbed skill step execution with real capability/gateway dispatch and reports an explicit 4-state `execution_mode` (`simulated`, `executed`, `verified`, `blocked`) on outcomes, failing closed with `CAPABILITY_UNAVAILABLE` so coding agents can scaffold missing SPI bindings safely.
4. **Centered `Δz` State-Transition Vector Memory (`live/embedding_memory.py`)**:
   - `GeminiEmbedding2Memory` subtracts the running corpus mean and indexes state-transition deltas (`Δz = z_t - z_{t-1}`) alongside raw clip vectors, reducing embedding anisotropy and improving stuck-loop vs. real progress separation.

### `v0.1.6` Fail-Closed Target Identity, Physical DPI Binding, Promotion Telemetry & Read-Only StateSource

`v0.1.6` hardens desktop GUI safety, spatial grounding fidelity, skill promotion observability, and loopback state polling:

1. **Fail-Closed Target Identity & Upgraded Step 5 Freshness (`core/policy.py`, `core/gateway.py`, `runtime/middleware.py`)**:
   - `SecurityPolicyEngine` enforces `RESTRICTED_EXECUTABLE_STEMS` (`cmd`, `pwsh`, `powershell`, `bash`, `sh`, `wsl`, `python`, `pythonw`, `credentialuibroker`, `consent`, `regedit`, `mmc`, `taskmgr`, etc.) and `SENSITIVE_IDENTITY_MARKERS` (`ERR_POLICY_RESTRICTED_TARGET`), blocking GUI actuation (`computer.*`, `desktop.*`, `input.*`) against restricted targets unless backed by explicit elevated authorization (`allow_restricted_targets` or a bound single-use HMAC `approval_token`).
   - `ActionGateway` Step 5 (`validate_window_and_coord_freshness`, shared with `LeaseAndFreshnessMiddleware`) validates `expected_pid`, `expected_hwnd`, monotonic `observation_epoch`, and fails closed when `metadata_complete is False`. Every `ActionIntent` and `GatewayDecision` propagates `trace_id` (minted if absent, preserved if passed).
2. **Physical DPI Coordinate Binding (`core/coords.py`)**:
   - `CoordinateSpace` (`png_width`, `png_height`, `source_rect`, `window_dpi`) pairs with `PhysicalDpiScope` (`PerMonitorV2` thread guard on Windows with safe non-Windows fallback) and `validate_coordinate_space_match` / `reject_coordinate_mismatch` (`ERR_COORDINATE_SPACE_MISMATCH`) to prevent silent DPI or window-geometry drift.
3. **Escape-Hatch Promotion Telemetry (`core/distiller.py`, `core/gateway.py`, `runtime/facade.py`)**:
   - `EscapeHatchPromotionTracker` maintains a bounded LRU cache (`max_tracked=256`) keyed by normalized intent SHA-256 fingerprints (`compute_intent_fingerprint`) over repeated raw `cli.run` / `computer.*` escape hatches and `CAPABILITY_UNAVAILABLE` fallback sequences, attaching advisory `skill_promotion_hint` metadata once `count >= promotion_threshold` (`3` by default).
4. **Read-Only Loopback `StateSource` (`core/state_source.py`, `adapters/http_rpc_adapter.py`)**:
   - `LoopbackStateSource` enforces `http://` loopback-only hosts (`127.0.0.1`, `localhost`, `::1`; redirects disabled), `If-None-Match` ETag caching (`304 Not Modified`), monotonic RFC 6901 `tick_pointer` checks, `application/json` validation, and streaming `max_response_bytes` caps.
